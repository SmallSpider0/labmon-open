"""联合推演离线回归。沿用真实容量快照、清单窗口与发布协议。"""
import time

from labmon import plan_view, worker
from labmon.worker import forecast_input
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


class JointForecastTest(SmallTest):
    def solve(self, lanes, views=None, a=None, b=None, **kw):
        views = views or {h: view((0, 40)) for h in "ab"}
        a = a or ledger(policy("A"))
        b = b or ledger(policy("B"))
        return worker.backlog_sched(T, lanes, views, host_pool={"a": "A", "b": "B"}, pools={"B": b}, **a, **kw)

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
    def test_replica_index(self):
        todo = [dict(project=f"p{i % 16}", joint=str(i), generation=1, root="/demo", queue=f"{i}.txt",
                     shared="domain", jobs=[str(n) for n in range(64)]) for i in range(128)]
        entries = {str(i): dict(status=dict(todo=todo)) for i in range(32)}
        start = time.process_time()
        rows = plan_view.QueueRows(entries)
        elapsed = time.process_time() - start
        self.assertEqual(len(rows.pending), 8192)
        self.assertEqual(sum(len(r["hosts"]) for r in rows.pending.values()), 262144)
        self.assertLess(elapsed, 3)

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
