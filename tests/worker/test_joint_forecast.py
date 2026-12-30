"""联合推演离线回归。沿用真实容量快照、清单窗口与发布协议。"""
import time

from labmon import plan_view, worker
from labmon.worker import sched
from labmon.worker.forecast import input as forecast_input, pool as forecast_pool
from tests.fixtures import usage_row
from tests.worker.helpers import UnitBase
from tests.sizes import LargeTest, MediumTest, SmallTest
from tests.worker.test_backlog import T, row, view


def task(name, **kw):
    return dict(row(name, 10, vram=4, excl="gpu"), vram_floor=4, **kw)


def lane(key, project, jobs, hosts=("a", "b"), par=1):
    return dict(key=key, joint=key, shared="domain", project=project, jobs=jobs, run=[], hosts=hosts, par=par, since=T)


def policy(pid, **kw):
    return dict(worker.POLICY, pool=pid, own={"p": "u", "q": "v"}, **kw)


def ledger(pol, use=None):
    return dict(pol=pol, use=use or {}, cuse=use or {}, peer_runs=[], peer_wait=[])


class PoolAdvanceTest(SmallTest):
    def assert_usage(self, acc, t, rows):
        expected = sched.usage(rows, t, acc.hl)
        actual = acc.value(t)
        self.assertEqual(set(actual), set(expected))
        for project, amount in expected.items():
            self.assertAlmostEqual(actual[project], amount, places=10)

    def test_interval_boundaries_and_contention_switch(self):
        peers = [("p", 2, T - 30, T + 60), ("q", 1, T + 90, None)]
        for cuse in ({}, None):
            book = forecast_pool._PoolLedger(T, policy("A"), {}, cuse, peers, [])
            job = {}
            book.add_sim(job, "s", 0.5, T, T + 150)
            active = book.active_sim
            book.advance(T, T + 60, True)
            self.assertEqual(book.active_peer, peers[1:])
            self.assertIs(book.active_sim, active)
            self.assertIs(active[0], job["_asim"])
            self.assert_usage(book.sim_uacc, T + 60, peers[:1])
            first = [("p", 2, T, T + 60), ("s", 0.5, T, T + 60)]
            if cuse is not None:
                self.assert_usage(book.sim_cacc, T + 60, first)
            book.advance(T + 60, T + 120, False)
            book.advance(T + 120, T + 180, True)
            self.assertFalse(active)
            self.assertEqual(book.active_peer, peers[1:])
            self.assert_usage(book.sim_uacc, T + 180, peers[:1] + [("s", 0.5, T, T + 150)])
            if cuse is None:
                self.assertIsNone(book.sim_cacc)
            else:
                self.assert_usage(book.sim_cacc, T + 180, first + [("q", 1, T + 120, T + 180), ("s", 0.5, T + 120, T + 150)])

    def test_fluid_handoff_and_live_references(self):
        q = dict(lane("x", "p", [task(str(i)) for i in range(3)], hosts=["a"]), joint=None)
        peer = ("q", 1, T, T + 1500)
        v = dict(view((0, 40)), job_util={"0": 60}, ps_d0={"0": 600}, nrun=0)
        v["jobs"] = [[T + 1500, T + 2100, "future", [0], [4096], 1, 0, 1, None, None, 0, 0]]
        runner = forecast_pool._BacklogRunner(T, [q], {"a": view((0, 40)), "b": v}, cuse={}, peer_runs=[peer])
        events = []
        runner._tick(T, events.append)
        book, host, state = runner.local, runner.H["a"], runner.st[0]
        self.assertIs(host.jobs[0]["_asim"], book.active_sim[0])
        self.assertFalse(book.prev_contended)
        jump = T + 1500
        slots = {"s": [(T + 600, 600, host.S["cards"])]}
        emitted = worker.fluid_emit_host(jump, slots, {"x": ("s", 600)}, {"x": 2}, {"x": 1})
        domains = {"a": {"s": (None, None, {"cards": 1})}}
        runner._fluid_commit_bl(T, jump, True, {"x": (None, "s")}, {"x": state}, domains, {("a", 0): emitted}, 2, events.append)
        runner._tick_advance(jump, events.append)
        self.assertIn("_ps", runner.H["b"].own[0])
        self.assert_usage(book.sim_uacc, jump, [peer, ("p", 1, T, T + 1200)])
        self.assert_usage(book.sim_cacc, jump, [peer, ("p", 1, T, jump)])
        job, = host.jobs
        self.assertIs(job["_asim"], book.active_sim[0])
        self.assertIs(job["_run_ref"], state["run"][0])
        end = T + 1900
        runner._make_ps_updater("a", host, events.append)(job, end, None)
        self.assertEqual((book.active_sim[0][3], state["run"][0][2], runner.out[-1]["t1"]), (end, end, end))
        runner._tick_advance(end, events.append)
        self.assertFalse(book.active_sim or book.active_peer or host.jobs)
        self.assertEqual(state["run"], [job["_run_ref"]])
        for acc in (book.sim_cacc, book.sim_uacc):
            self.assert_usage(acc, end, [peer, ("p", 1, T, end)])

    def test_ps_tail_reclaim_and_simultaneous_completion(self):
        v = dict(view((0, 40)), job_util={"0": 60}, ps_d0={"0": 500}, nrun=0,
                 reclaim={"0": [[T + 500, "vram", 0, 120]]})
        v["jobs"] = [[T + 120, T + 620, "own", [0], [4096], 1, 0, 1, None, None, 0, 0]]
        q = lane("x", "p", [dict(row("shared", 640 / 60), util=60), task("next")], hosts=["a"])
        runner = forecast_pool._BacklogRunner(T, [q], {"a": v})
        events = []
        runner._tick(T, events.append)
        host = runner.H["a"]
        shared, = host.jobs
        own, = host.own
        events.clear()
        runner._tick_advance(T + 120, events.append)
        # 拼卡后先修正原机结束和尾段释放，再修正共享任务。
        self.assertEqual(events, [T + 720, T + 600, T + 744])
        self.assertEqual(own["reclaim"][0][0], T + 600)
        runner._tick_advance(T + 600, events.append)
        self.assertEqual(own["vrel"], T + 600)
        self.assertEqual(shared["_asim"][3], own["t1"])
        self.assertEqual(events[-1], T + 720)
        runner._tick(T + 720, events.append)
        self.assertEqual(runner.out[-1]["t0"], T + 720)
        self.assertEqual(runner.out[-1]["after"], [["p", "shared"]])

    def test_capacity_recovery_on_first_and_later_ticks(self):
        for at in (T, T + 60):
            v = dict(view((0, 40), cut=(0, False)), renew_resume=at, ext_reg=[at, [[0, 40960, 40960, 1]], 0, 0, 0])
            v["cards"][0][2:] = [0, "uet"]
            runner = forecast_pool._BacklogRunner(T, [], {"a": v})
            host = runner.H["a"]
            runner.rmemo["a"] = {0: True}
            runner._tick_advance(T, self.fail)
            if at > T:
                self.assertTrue(host.S["cut"] and host.S["ext_busy"])
                runner._tick_advance(at, self.fail)
            self.assertIsNone(host.S["cut"])
            self.assertIsNone(host.renew_resume)
            self.assertIsNone(host.ext_t)
            self.assertFalse(host.S["ext_busy"] or host.S["ext_theirs"] or runner.rmemo)
            self.assertEqual(host.S["cards"][0]["free"], 40960)

    def test_joint_or_multiple_pools_force_exact_ticks(self):
        views = {"a": view((0, 40)), "b": view((0, 40))}
        q = lane("x", "p", [task("one"), task("two")])
        for joint, multi in ((True, False), (False, True), (False, False)):
            extra = dict(host_pool={"a": "A", "b": "B"}, pools={"B": ledger(policy("B"))}) if multi else {}
            runner = forecast_pool._BacklogRunner(T, [dict(q, joint="x" if joint else None)], views, pol=policy("A"), **extra)
            self.assertEqual(runner.exact, joint or multi)
            if runner.exact:
                runner._try_fluid_bl = lambda *args: self.fail("精确推演不应尝试流体跳步")
                self.assertTrue(runner._tick(T, [].append))


class JointForecastTest(SmallTest):
    def solve(self, lanes, views=None, a=None, b=None, **kw):
        views = views or {h: view((0, 40)) for h in "ab"}
        a = a or ledger(policy("A"))
        b = b or ledger(policy("B"))
        return worker.backlog_sched(T, lanes, views, host_pool={"a": "A", "b": "B"}, pools={"B": b}, **a, **kw)

    def test_move_and_frozen_execution_pool(self):
        q = lane("lane", "p", [dict(task("job_s1"), admit_min=10)], par=2)
        q.update(host_pools={"a": "A", "b": "B"}, moves={"job_s1": {"from_pool": "A"}})
        for limit, want in ((None, "a"), (120, "b")):
            self.assertEqual(self.solve([q], a=ledger(policy("A", max_job_min=limit)))[0][0]["host"], want)
        self.assertIsNone(worker.backlog_next(T, q, view((0, 40)), host="a"))
        q.update(hosts=["a"], moves={}, run=[("p", "job_s0", T + 600)], run_pools={"job_s0": "A"})
        for host in ("draining", "b", "revoked"):
            q["run_hosts"] = [host]
            out, _ = self.solve([q], a=ledger(policy("A", max_job_min=30)))
            self.assertEqual(out[0]["t0"], T + 600)
        probe = dict(q, ext=q["run"], per_host=1)
        room = dict(view((0, 40)), max_job_min=30)
        self.assertEqual(worker.backlog_next(T, probe, room, host="a"), T + 600)
        self.assertEqual(worker.backlog_next(T, probe, room, host="b"), T)
        q.update(hosts=["b"], run_hosts=["b"])
        self.assertEqual(self.solve([q], b=ledger(policy("B", max_job_min=30)))[0][0]["t0"], T)

    def test_private_canary_refills_after_blocked_rows(self):
        jobs = [dict(task(n), admit_min=10, canary_pool=True) for n in ("job_s1", "job_s2", "other")]
        private = dict(key="local", project="p", par=2, jobs=jobs, since=T)
        v = dict(view((10, 40), (1, 40)), nrun=2, max_job_min=30,
                 priv=forecast_pool._pack_priv([private], {"local": [0]}))
        v["jobs"][0][2] = "job_s0"
        q = lane("queue", "q", [task("shared")], hosts=["b"])
        result = {}
        self.solve([q], views={"a": v, "b": view((0, 40))}, priv_host="a", priv_out=result)
        self.assertEqual(result[0, 2]["t0"], T + 60)
        self.assertGreaterEqual(result[0, 0]["t0"], T + 600)
        self.assertGreaterEqual(result[0, 1]["t0"], result[0, 0]["t1"])

    def test_group_weights_and_single_charge(self):
        scope = dict(pools=["A", "B"], hosts={"A": ["a"], "B": ["b"]}, revision="v1")
        a = ledger(policy("A", pw={"u": 2}, fair_scope=scope), {"p": 5, "q": 1})
        b = ledger(policy("B", fair_scope=scope), {"p": 1, "q": 3})
        jobs = [lane(p, p, [task(p + str(i)) for i in range(3)], par=2) for p in ("p", "q")]
        out, stuck = self.solve(jobs, a=a, b=b)
        self.assertFalse(stuck)
        self.assertEqual([(j["host"], j["project"]) for j in out[:2]], [("a", "p"), ("b", "q")])
        runner = forecast_pool._BacklogRunner(T, jobs, {h: view((0, 40)) for h in "ab"},
                                              host_pool={"a": "A", "b": "B"}, pools={"B": b}, **a)
        runner._tick(T, [].append)
        shares = runner._shares(T, runner._partition([]))
        self.assertIs(shares[runner.local][0], shares[runner.books["B"]][0])
        self.assertEqual(sum(len(book.active_sim) for book in runner.books.values()), 2)
        self.assertAlmostEqual(sum(shares[runner.local][0].values()), 10 + 2 / 6)

    def test_window_and_external_claim(self):
        jobs = [task(str(i)) for i in range(10)]
        for par, periods in ((1, 10), (2, 5)):
            q = lane("batch", "p", jobs, par=par)
            out, stuck = self.solve([q])
            self.assertFalse(stuck)
            self.assertEqual([r["t0"] for r in out], [T + i // par * 600 for i in range(10)])
            self.assertEqual(max(r["t1"] for r in out), T + periods * 600)
            self.assertEqual(len({r["name"] for r in out}), 10)
        q = lane("batch", "p", jobs)
        q.update(run=[("p", "live", T + 300)], run_hosts=["b"])
        self.assertEqual(self.solve([q])[0][0]["t0"], T + 300)
        q["run"] = [("p", "unconfirmed", None)]
        self.assertFalse(self.solve([q])[0])

    def test_heterogeneous_floor_and_dependency(self):
        views = {"a": view((0, 11)), "b": view((0, 48), (0, 48))}
        jobs = [task("pair", ngpu=2), dict(task("large"), vram_floor=30, src="历史"),
                task("eval", deps=["pair"])]
        out, stuck = self.solve([lane("batch", "p", jobs, par=3)], views)
        self.assertFalse(stuck)
        by = {j["name"]: j for j in out}
        self.assertEqual([by[n]["host"] for n in ("pair", "large")], ["b", "b"])
        self.assertEqual(len(by["pair"]["gpus"]), 2)
        self.assertEqual((by["eval"]["host"], by["eval"]["t0"]), ("a", by["pair"]["t1"]))

    def test_priority_weights_and_separate_charges(self):
        jobs = [lane(p, p, [task(p + str(i)) for i in range(3)], par=2) for p in ("p", "q")]
        use = {"p": 1, "q": 2}
        a = ledger(policy("A", pw={"u": 2}), use)
        for pol in (policy("B", owner_projects=["q"]), policy("B", pw={"v": 5})):
            out, stuck = self.solve(jobs, a=a, b=ledger(pol, use))
            self.assertFalse(stuck)
            self.assertEqual([(j["host"], j["project"]) for j in out[:2]], [("a", "p"), ("b", "q")])
            self.assertEqual(len({j["name"] for j in out}), 6)
        self.assertEqual(use, {"p": 1, "q": 2})

    def test_private_and_shared_compete(self):
        private = dict(lane("local", "q", [task("private")]), kind="queue", allowed=None)
        priv = worker.forecast._pack_priv([private])
        views = {"a": view((0, 40)), "b": dict(view((0, 40)), priv=priv, nrun=0)}
        po = {}
        out, stuck = self.solve([lane("batch", "p", [task("x"), task("y")], par=2)], views,
                                b=ledger(policy("B", owner_projects=["q"])), priv_host="b", priv_out=po)
        self.assertFalse(stuck)
        self.assertEqual((po[0, 0]["t0"], po[0, 0]["t1"]), (T, T + 600))
        self.assertEqual((out[0]["host"], out[1]["t0"]), ("a", T + 600))

    def test_graph_by_registration(self):
        sts = {h: dict(caps=list(worker.CAPS), joint_scope={r: "p" for r in rs}) for h, rs in
               (("a", "x"), ("b", "xy"), ("c", "y"), ("d", "z"))}
        fc, _, comps = worker.comp_fc(sts)
        self.assertEqual([hs for _, hs in comps], [["a", "b", "c"], ["d"]])
        self.assertEqual(fc["joint/x"], fc["joint/y"])
        self.assertEqual(fc["joint/z"], "d")

    def test_dependency_crosses_lanes_and_real_run(self):
        first = lane("x", "p", [task("producer")], hosts=["b"])
        second = lane("y", "q", [task("consumer", deps=["p/producer"])], hosts=["a"])
        first.update(run=[("p", "live", T + 300)], run_hosts=["b"])
        out, stuck = self.solve([second, first], ends={("p", "producer"): T + 10})
        self.assertFalse(stuck)
        self.assertEqual([(j["host"], j["t0"]) for j in out], [("b", T + 300), ("a", T + 900)])

    def test_independent_incremental_usage(self):
        # 两池从相同账本出发。如果一次派发记进了两池，第二台会错误地选 q。
        qs = [lane(p, p, [task(p + str(i)) for i in range(2)], par=2) for p in ("p", "q")]
        qs[1]["wait_pools"] = {"q0": "A", "q1": "B"}
        out, _ = self.solve(qs)
        self.assertEqual([r["project"] for r in out], ["p", "p", "q", "q"])
        self.assertEqual([r["t0"] for r in out], [T, T, T + 600, T + 600])


class JointPolicyTest(UnitBase, MediumTest):
    def test_borrowed_bridge_both_leaders(self):
        def state(pid, scope):
            share = dict(pool=pid, owner_projects=["q"] if pid == "B" else [], person_weight={"u": 2} if pid == "A" else {})
            return dict(shared_scope=scope, shared_pools=list(scope), caps=list(worker.CAPS), share=share)
        sts = {"a": state("A", {"A": None}), "b": state("B", {"B": None}), "aid": state(None, {"A": ["p"], "B": ["p"]})}
        queues = [dict(lane(h + p, p, [task(p)], hosts=[h, "aid"]), joint=None, shared=h.upper()) for h in "ab" for p in "pq"]
        peers = {q["key"]: dict.fromkeys(q["hosts"]) for q in queues}
        for leader in "ab":
            w = self.hosts.worker(leader)
            for h in "ab":
                sts[h]["shared_lists"] = [dict(pool=h.upper(), next=T if h == leader else T + 3600)]
            fc, _, comps = worker.comp_fc(sts)
            self.assertEqual(comps, [(["A", "B"], ["a", "aid", "b"])])
            self.assertEqual(set(fc.values()), {leader})
            w.peer_st = {h: st for h, st in sts.items() if h != leader}
            w.hist = [usage_row("past", "q", T - 3601, T - 1, cards=n, pool=pid) for pid, n in (("A", 2), ("B", 4))]
            pol = policy(leader.upper(), pool_hosts=[leader], owner_projects=sts[leader]["share"]["owner_projects"],
                         pw=sts[leader]["share"]["person_weight"])
            _, use, cuse = w.share_parts(T, pol)
            extra = forecast_input._backlog_share(w, T, pol, peers)
            assert extra is not None
            other = extra["pools"]["B" if leader == "a" else "A"]
            self.assertAlmostEqual(other["use"]["q"] / use["q"], 2 if leader == "a" else 0.5)
            self.assertEqual(other["cuse"], other["use"])
            self.assertEqual(other["pol"]["pw"], {} if leader == "a" else {"u": 2})
            out, stuck = worker.backlog_sched(T, queues, {h: view((0, 48)) for h in "ab"}, pol=pol, use=use, cuse=cuse, **extra)
            self.assertFalse(stuck)
            self.assertEqual({h: [r["name"] for r in out if r["host"] == h] for h in "ab"}, {"a": ["p", "q"], "b": ["q", "p"]})


class JointScaleTest(LargeTest):
    @staticmethod
    def stagger(n, m, k):
        hosts = {f"h{i:02}": "AB"[i % 2] for i in range(k)}
        views = {h: view((0, 48), (0, 48)) for h in hosts}
        lists = [lane(str(i), f"p{i % 12}", [task(f"x{i}_{j}", dur=10 + ((i * 17 + j * 13) % 97) / 60)
                                            for j in range(m)], hosts=list(hosts)) for i in range(n)]
        return lists, views, dict(host_pool=hosts, pools={"B": ledger(policy("B"))}, **ledger(policy("A")))

    def test_staggered_scale(self):
        for n, m, k, limit in ((300, 10, 4, 2), (300, 10, 16, 2), (500, 20, 16, 5)):
            lists, views, kw = self.stagger(n, m, k)
            start = time.process_time()
            out, stuck = forecast_pool.backlog_sched(T, lists, views, reasons={}, **kw)
            self.assertLessEqual(time.process_time() - start, self.perf_limit(limit))
            self.assertFalse(stuck)
            self.assertEqual(len(out), n * m)
            self.assertEqual({r["name"] for r in out}, {j["name"] for q in lists for j in q["jobs"]})
            self.assertGreater(len({r["t1"] for r in out}), n * m * 0.9)

    def test_indexed_matches_full_search(self):
        lists, views, kw = self.stagger(39, 5, 4)
        for i, q in enumerate(lists):
            q.update(since=T - i, wait_pools={j["name"]: "AB"[i % 2] for j in q["jobs"]})
        for i, b in enumerate((kw, kw["pools"]["B"])):
            b["pol"].update(own={f"p{j}": f"u{j % 6}" for j in range(12)}, owner_projects=[f"p{i}"])
        def solve(indexed):
            why = {}
            runner = forecast_pool._BacklogRunner(T, lists, views, reasons=why, **kw)
            self.assertTrue(runner.indexed)
            runner.indexed = indexed
            return runner.run(), why
        self.assertEqual(solve(True), solve(False))

    def test_replica_index(self):
        todo = [dict(project=f"p{i % 16}", joint=str(i), generation=1, root="/demo", queue=f"{i}.txt",
                     shared="domain", jobs=[str(n) for n in range(64)]) for i in range(128)]
        entries = {str(i): dict(status=dict(todo=todo)) for i in range(32)}
        start = time.process_time()
        rows = plan_view.QueueRows(entries)
        elapsed = time.process_time() - start
        self.assertEqual(len(rows.pending), 8192)
        self.assertEqual(sum(len(r["hosts"]) for r in rows.pending.values()), 262144)
        self.assertLess(elapsed, self.perf_limit(3))

    def test_scale(self):
        hosts = {f"h{i:02}": str(i % 4) for i in range(32)}
        views = {h: view((0, 48)) for h in hosts}
        policies = {k: ledger(dict(policy(k), own={f'p{i}': f'u{i}' for i in range(16)})) for k in sorted(set(hosts.values()))}
        for n in (400, 1600, 8192):
            lists = [lane(str(i), f"p{i // 64 % 16}", [task(str(j), deps=[str(j-d) if j-d >= i else f"base{d}" for d in (4, 5)])
                                                 for j in range(i, min(i + 64, n))],
                          hosts=list(hosts), par=4) for i in range(0, n, 64)]
            ends = {(q["project"], n): 0 for q in lists for n in ("base4", "base5")}
            start = time.process_time()
            out, stuck = worker.backlog_sched(T, lists, views, ends=ends, host_pool=hosts,
                                              pools={k: v for k, v in policies.items() if k != "0"}, **policies["0"])
            elapsed = time.process_time() - start
            self.assertFalse(stuck)
            self.assertEqual(len(out), n)
            self.assertEqual(len({(r["host"], r["t0"]) for r in out}), n)
            self.assertLess(elapsed, worker.common.FORECAST_BUDGET_S)


class PlanStabilityTest(SmallTest):
    def test_private_tie_after_fair_share_and_exact_since(self):
        # 加上私有车道后，分别覆盖普通排序和超过 16 行的项目首选快路径。
        for count in (1, 16):
            for project, delay, usage, private_first in (
                    ("p", 0, {}, True), ("p", 0.01, {}, False), ("q", 0, {"q": 1}, False)):
                with self.subTest(count=count, project=project, delay=delay):
                    private = dict(lane("local", project, [task("local")]), since=T - 0.25 + delay)
                    room = dict(view((0, 40)), priv=worker.forecast._pack_priv([private]), nrun=0)
                    lanes = [dict(lane(str(i), "p", [task(str(i))], hosts=("a",)), since=T - 0.25)
                             for i in range(count)]
                    out, stuck = worker.backlog_sched(T, lanes, {"a": room}, pol=policy("A"), use=usage)
                    self.assertFalse(stuck)
                    self.assertEqual((out[0]["name"], out[0]["t0"]), ("0", T + 600 if private_first else T))

    def test_mixed_hosts_keep_previous_placement(self):
        lanes = [lane(k, "p", [task(k, ngpu=2)]) for k in ("x", "y")]
        free = (0, 40)
        rooms = {"a": view(free, free), "b": view(free, free, free, free)}
        initial = dict(rooms, a=view((1, 40), free), b=view(free, free, (2, 40), (2, 40)))
        first, _ = worker.backlog_sched(T, lanes, initial)
        prev = {("p", j["name"]): (j["host"], tuple(j["gpus"]), j["t0"]) for j in first}
        self.assertEqual((prev["p", "x"][0], prev["p", "y"][0]), ("b", "a"))
        second, _ = worker.backlog_sched(T + 37, lanes[::-1], rooms, prev_place=prev)
        self.assertEqual([(j["name"], j["host"], j["gpus"]) for j in second],
                         [(j["name"], j["host"], j["gpus"]) for j in first])

    def test_prior_host_respects_limits_pool_and_completion_gain(self):
        prev = {("p", "x"): ("b", (3,), T)}
        free = (0, 40)
        rooms = {"a": dict(view(free, free), model="a"), "b": dict(view(free, free, free, (0, 36)), model="b")}
        for duration, limit, priority, expected in ((11, 20, False, "b"), (12, 20, False, "a"),
                                                    (10, 5, False, "a"), (10, 20, True, "a")):
            def estimate(k, model=None):
                return {"min": duration if model == "b" else 10, "cut": 15}
            estimate._has_model = True
            q = lane("q", "p", [task("x", durk=estimate, admit_min=10)])
            b = policy("B", max_job_min=limit, admin_prio=priority)
            out, _ = worker.backlog_sched(T, [q], rooms, prev_place=prev, host_pool={"a": "A", "b": "B"},
                                          pol=policy("A", admin_prio=False), pools={"B": ledger(b)})
            self.assertEqual(out[0]["host"], expected)
            if expected == "b":
                self.assertEqual(out[0]["gpus"], [3])

    def test_preference_cannot_override_quota_or_barrier(self):
        rooms = {"a": view(*[(0, 40)] * 2), "b": view(*[(0, 40)] * 4)}
        q = dict(lane("k", "p", [task("x")], par=2), per_host=1,
                 run=[("p", "running", T + 600)], run_hosts=["b"])
        prev = {("p", "x"): ("b", (3,), T)}
        out, _ = worker.backlog_sched(T, [q], rooms, prev_place=prev)
        self.assertEqual(out[0]["host"], "a")
        q.update(run=[], run_hosts=[])
        runner = forecast_pool._BacklogRunner(T, [q], rooms, prev_place=prev)
        s = runner.st[0]
        x = runner._cand_job(s, q["jobs"][0], T)
        got = runner._fit(s, x, T, s["sk"][0], barriers={"b": (T + 30, "other", "lane")},
                          pref=runner._preference(s, x, T))
        self.assertEqual(got[0], "a")

    def test_large_window_ties_use_the_same_identity(self):
        lanes = [lane(str(i), "p", [task(str(i))]) for i in reversed(range(20))]
        rooms = {"a": view((0, 40)), "b": view((0, 40))}
        for indexed in (False, True):
            runner = forecast_pool._BacklogRunner(T, lanes, rooms)
            self.assertTrue(runner.indexed)
            runner.indexed = indexed
            out, _ = runner.run()
            self.assertEqual([j["name"] for j in out[:2]], ["0", "1"])

    def test_forecast_fair_ties_and_live_precision(self):
        p, q = [dict(project=k, lkey=k, since=T, i=0) for k in "pq"]
        def order(reqs, delta, forecast):
            ranked = sched.candidate_order(reqs, set(), policy("A"), {"p": 1.003 + delta, "q": 1.003},
                                           forecast=forecast)
            return [r for r, _ in ranked]
        for delta in (0, 0.004, -0.004):
            self.assertEqual(order([q, p], delta, True), [p, q])
        self.assertEqual(order([p, q], 0.006, True), [q, p])
        self.assertEqual(order([p, q], 0.00001, False), [q, p])
        self.assertEqual(order([q, p], 0, False), [q, p])
        later = dict(p, i=1)
        self.assertEqual(order([later, p], 0, True), [p, later])


class SpilloverTest(SmallTest):
    @staticmethod
    def runner(lanes, a, b, *, cut_a=None, **kw):
        return forecast_pool._BacklogRunner(
            T, lanes, {"a": view(*a, cut=cut_a), "b": view(*b)}, pol=policy("A", admin_prio=False),
            pools={"B": ledger(policy("B", admin_prio=True, owner_projects=["q"]))},
            host_pool={"a": "A", "b": "B"}, **kw)

    def test_limit_with_shared_usage_and_preference(self):
        scope = dict(pools=["A", "B"], hosts={"A": ["a"], "B": ["b"]}, revision="v1")
        for project, minutes, want in (("p", 10, "a"), ("p", 11, "b"), ("q", 10, "b")):
            jobs = [lane("k", project, [task("x", admit_min=minutes)])]
            a = policy("A", admin_prio=False, fair_scope=scope, max_job_min=10)
            b = policy("B", admin_prio=True, owner_projects=["q"], fair_scope=scope, max_job_min=20)
            runner = forecast_pool._BacklogRunner(
                T, jobs, {h: view((0, 40)) for h in "ab"}, pol=a,
                pools={"B": ledger(b)}, host_pool={"a": "A", "b": "B"})
            runner._tick(T, [].append)
            self.assertEqual([(j["host"], j["t0"]) for j in runner.out], [(want, T)])
            shares = runner._shares(T, runner._partition([]))
            self.assertIs(shares[runner.local][0], shares[runner.books["B"]][0])
            self.assertEqual(sum(len(book.active_sim) for book in runner.books.values()), 1)

    def test_both_orders_and_sticky_position(self):
        for projects in ("pqp", "qpq"):
            lanes = [lane(str(i), p, [task(str(i))]) for i, p in enumerate(projects)]
            runner = self.runner(lanes, [(0, 40)], [(0, 40)], live_ram={"p": 1})
            for s, p in zip(runner.st, projects):
                x = runner._cand_job(s, s["L"]["jobs"][0], T)
                got = runner._fit(s, x, T, s["sk"][0])
                want, old = ("a", "b") if p == "p" else ("b", "a")
                self.assertEqual(got[0], want)
                self.assertEqual(runner._prefer_place(x, T, got, (old, (0,), T + 60), False, joint=True)[0], want)
            self.assertEqual(len(runner.host_order), 2)

    def test_preference_before_packing_and_instant_fallback(self):
        free = [(0, 40)]
        for p, a, b, want in (("p", free * 4, free, "a"), ("q", free, free * 4, "b"),
                              ("p", [(5, 40)], free, "b"), ("q", free, [(5, 40)], "a"),
                              ("p", [(0, 2)], free, "b"), ("q", free, [(0, 2)], "a")):
            runner = self.runner([lane("k", p, [task("x")])], a, b)
            runner._tick(T, [].append)
            self.assertEqual([(j["host"], j["t0"]) for j in runner.out], [(want, T)])

    def test_reservation_and_direct_spill(self):
        free, soon = (0, 40), (1, 40)
        for a, b, want in (([(9, 40), free], [soon, free], "a"),
                           ([(None, 40), free], [soon, free], "a"),
                           ([free], [soon, free], "b"),
                           ([(9, 40), free], [free, free], None)):
            runner = self.runner([lane("k", "p", [task("pair", ngpu=2)])], a, b)
            runner._tick(T, [].append)
            if want:
                self.assertEqual(runner.prev_hold[("k", 0)], [want])
                self.assertEqual([h for h, v in runner.H.items() if v.reserved], [want])
            else:
                self.assertEqual([(j["host"], j["t0"]) for j in runner.out], [("b", T)])

    def test_reserve_priority_pool_when_regular_misses_cut(self):
        lanes = [lane("k", "p", [task("pair", ngpu=2)]),
                 lane("z", "p", [task("fill", dur=30, cut=36)], hosts=("b",))]
        free = (0, 40)
        runner = self.runner(lanes, [(15, 40), free], [(1, 40), free], cut_a=(20, False))
        out, _ = runner.run()
        jobs = {j["name"]: j for j in out}
        self.assertEqual((jobs["pair"]["host"], jobs["pair"]["t0"]), ("b", T + 60))
        self.assertEqual(jobs["fill"]["t0"], jobs["pair"]["t1"])

    def test_no_joint_reservation_when_only_candidate_misses_cut(self):
        lanes = [lane("k", "p", [task("pair", ngpu=2)])]
        runner = self.runner(lanes, [(15, 40), (0, 40)], [(0, 40)], cut_a=(20, False))
        runner._tick(T, [].append)
        self.assertNotIn(("k", 0), runner.prev_hold)
        self.assertFalse(runner.H["a"].reserved)

    def test_joint_tail_exact_and_non_joint_unchanged(self):
        for joint, want in (("k", "a"), (None, "b")):
            jobs = [task(str(i)) for i in range(140)]
            runner = self.runner([dict(lane("k", "p", jobs), joint=joint)], [(0, 40)] * 2, [(0, 40)])
            runner._try_fluid_bl = lambda *args: self.fail("联合推演不能跳步")
            for i in range(len(jobs)):
                runner._tick(T + i * 600, [].append)
            self.assertEqual([j["host"] for j in runner.out], [want] * len(jobs))

    def test_scope_and_rank_contract(self):
        priority = dict(pool="B", admin_prio=True, owner_projects=["p", "q"])
        standard = dict(pool="A", admin_prio=False)
        for project in ("p", "q", "r"):
            def rank(pol, joint=True):
                return worker.host_fit_rank(4, 1, joint=joint, project=project, pol=pol)
            self.assertEqual(rank(priority), (-1 if project in ("p", "q") else 1, (0, 4)))
            self.assertEqual(rank(standard), (0, (0, 4)))
            self.assertEqual(rank(priority, False), rank(standard))
            self.assertEqual(rank(dict(owner_projects=["p"])), rank(standard))
            self.assertEqual(rank(dict(standard, pw={"u": 1})), rank(standard))
        self.assertEqual(worker.card_fit_rank(1, 2), (1, 1))
        self.assertEqual(worker.host_fit_rank(1, 0, pol=priority, project="p", joint=True), (-1, (0, 0)))
        counts = {"a": 4, "b": 2, "c": 2, "d": 1}
        policies = {"a": standard, "b": priority, "c": standard, "d": priority}
        for joint, order in ((False, "bca"), (True, "cab")):
            ordered = sched.eligible_hosts(list(counts), 2, counts.get, policy=policies.get,
                                           project="r", joint=joint, repair=lambda h: h == "b")
            self.assertEqual(ordered, list(order))
