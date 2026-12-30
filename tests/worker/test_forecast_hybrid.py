"""混合推演只发布近景行和同版的项目摘要。"""
import os
import time
from contextlib import ExitStack
from unittest.mock import patch

from labmon import plan_view
from labmon.worker import common, forecast as fc, pure
from labmon.worker.forecast import solvers
from labmon.worker.forecast.protocol import Budget, FrozenIR
from labmon.worker.forecast.solvers.hybrid import _Tail
from tests.sizes import MediumTest, SmallTest
from tests.test_plan_view import entry
from tools import forecast_bench as bench


def lane(project, n, *, minutes=1, mode="gpu", joint=None, par=8) -> dict:
    names = ["%s%d" % (project, i) for i in range(n)]
    return dict(project=project, root="r", queue="q", joint=joint, par=par, jobs=names, util=40,
                admission=dict.fromkeys(names, minutes), modes=dict.fromkeys(names, mode),
                requirements=dict.fromkeys(names, (1, 10)), known_short=True, deps={})


def workload(a, b=(), *, cards=2, pools=("a", "b"), limits=(8, 2)):
    states = bench.synthetic(4)
    for st, todo, pool, limit in zip(states, (a, b), pools, limits):
        st.update(todo=todo, shared_room=dict(cards=[[i, 40960, 40960, ""] for i in range(cards)],
                                             nrun=0, ng=cards, jobs=[], max_job_min=limit,
                                             owners={q["project"]: q["project"] for q in a + list(b)}))
        st["share"].update(pool=pool, local_cuse={})
    return bench.workload(states)[0]


def summary(source, near=1):
    return bench.solve(source, near=near)[0]["plan"]["aggregate"]


class HybridTest(SmallTest):
    def test_small_exact_and_fallback(self):
        src = workload([lane("p", 20)])
        small, _ = bench.solve(src)
        self.assertNotIn("aggregate", small["plan"])
        meta = small["plan_meta"]
        self.assertTrue(meta["complete"] and meta["precision"]["near_complete"])
        self.assertEqual(meta["exact_until"], meta["horizon_end"])
        for name in ("indexed_des", "exact_des"):
            with patch.dict(os.environ, LABMON_FORECAST_SOLVER=name):
                result = solvers.solve_selected(FrozenIR(src), Budget(time.monotonic()))
                self.assertEqual(result.diagnostics.actual_solver, name)
                self.assertEqual(result.publication, small)

    def test_one_pool_slots_and_exclusive(self):
        def duration(mode):
            src = workload([lane("p", 480, mode=mode)], pools=("a", "a"))
            agg = summary(src)
            self.assertEqual(agg["overflow"], 0)
            self.assertEqual(agg["projects"]["p"]["total"], 480)
            return agg["projects"]["p"]["eta"] - src.as_of
        self.assertLess(duration("none"), duration("gpu"))
        self.assertLess(duration("gpu"), duration("host"))

    def test_pool_limits_and_per_host(self):
        q = lane("p", 460, minutes=4, joint="shared")
        q["admission"].update(p98=1, p99=9)
        q["requirements"]["p98"] = (1, 15)
        src = workload([q])
        agg = summary(src)
        self.assertEqual(agg["overflow"], 1)
        self.assertIsNone(agg["projects"]["p"]["eta"])
        self.assertLessEqual(sum(x[3] for x in agg["buckets"] if x[1] == "b"), 1)
        del q["jobs"][99]
        src = workload([q])
        self.assertEqual(summary(src)["overflow"], 0)
        self.assertLess(bench.solve(src)[0]["plan_meta"]["exact_until"], src.as_of + common.FORECAST_S)

    def test_joint_batch_shares_capacity_and_honors_quota(self):
        q = lane("p", 480, joint="shared")
        src = workload([q])
        both = summary(src)
        self.assertEqual({row[1] for row in both["buckets"]}, {"a", "b"})
        self.assertEqual(both["projects"]["p"]["eta"], src.as_of + 120 * 60)
        q["per_host"] = 1
        self.assertEqual(summary(workload([q]))["projects"]["p"]["eta"], src.as_of + 240 * 60)

    def test_serial_unknown_dependency_keeps_order(self):
        q = lane("p", 500, par=1)
        q["deps"]["p5"] = [["other", "unknown", True]]
        agg = summary(workload([q]))
        self.assertEqual(agg["overflow"], 495)
        self.assertIsNone(agg["projects"]["p"]["eta"])

    def test_cross_pool_dependency_and_failure(self):
        p = lane("p", 420)
        q = lane("q", 2)
        q["deps"] = {"q0": [["p", "p419"]], "q1": [["p", "failed", True]]}
        src = workload([p], [q])
        src.dependencies = dict(src.dependencies, dead={("p", "failed")})
        rows = summary(src)["projects"]
        self.assertEqual(rows["q"]["eta"], rows["p"]["eta"] + 60)
        q["deps"]["q1"][0][2] = False
        src = workload([p], [q])
        src.dependencies = dict(src.dependencies, dead={("p", "failed")})
        self.assertEqual(summary(src)["projects"]["q"]["overflow"], 1)

    def test_previous_edge_and_large_queue_fallback(self):
        src = workload([lane("p", 420)])
        ir = FrozenIR(src)
        current = solvers.solve_selected(ir, Budget(time.monotonic(), marks={"prev_horizon": 900}), "hybrid_fluid")
        self.assertEqual(current.publication["plan_meta"]["exact_until"], src.as_of + 900)
        self.assertNotIn("tail", current.diagnostics.counters)
        for name in ("indexed_des", "exact_des"):
            with patch.dict(os.environ, LABMON_FORECAST_SOLVER=name):
                result = solvers.solve_selected(ir, Budget(time.monotonic()))
                self.assertEqual(result.diagnostics.actual_solver, name)
                self.assertNotIn("aggregate", result.publication["plan"])
                self.assertTrue(result.publication["plan_meta"]["complete"])
                self.assertEqual(len(result.publication["starts"]), 420)

    def test_cutoff_and_version(self):
        src = workload([lane("p", 450)])
        with patch.object(common, "FORECAST_S", 600):
            a, _ = bench.solve(src, near=60)
            b, _ = bench.solve(src, near=180)
        self.assertNotEqual(a["plan_meta"]["plan_version"], b["plan_meta"]["plan_version"])
        self.assertFalse(a["plan_meta"]["aggregate_complete"])
        self.assertIsNone(a["plan"]["aggregate"]["projects"]["p"]["eta"])
        self.assertGreater(a["plan"]["aggregate"]["overflow"], 400)
        self.assertEqual(a["plan_meta"]["exact_until"], src.as_of + 60)

    def test_competing_books(self):
        a, b = lane("p", 800), lane("q", 800)
        src = workload([a, b], cards=1)
        src.policy = dict(src.policy, pw={"p": 3})
        rows = summary(src)["projects"]
        self.assertLess(rows["p"]["eta"], rows["q"]["eta"])
        src.fair_share = dict(src.fair_share, cuse={"p": 100})
        changed = summary(src)["projects"]
        self.assertLess(changed["q"]["eta"], changed["p"]["eta"])

    def test_shared_fairness_sees_peer_book(self):
        src = workload([lane("p", 600), lane("q", 600)], cards=1)
        scope = dict(pools=["a", "b"], revision=1)
        src.policy = dict(src.policy, fair_scope=scope, pw={"p": 3})
        peer = src.fair_share["extra"]["pools"]["b"]
        before = summary(src)["projects"]
        self.assertLess(before["p"]["eta"], before["q"]["eta"])
        peer = dict(peer, pol=dict(peer["pol"], fair_scope=scope), cuse={"p": 100})
        extra = dict(src.fair_share["extra"], pools={"b": peer})
        src.fair_share = dict(src.fair_share, extra=extra)
        rows = summary(src)["projects"]
        self.assertLess(rows["q"]["eta"], rows["p"]["eta"])

    def test_conflict_drops_summary_and_precision(self):
        entries: dict = {h: entry(h, i, [("first", 60), ("second", 65)]) for i, h in enumerate(("node-a", "node-b"))}
        st = entries["node-b"]["status"]
        st["plan_meta"].update(complete=False, stale_reason="partial", aggregate_complete=True)
        st["plan"]["aggregate"] = dict(projects={}, buckets=[], overflow=0)
        view = plan_view.by_host(entries)["node-b"]["status"]
        self.assertEqual(view["plan_meta"]["stale_reason"], "conflict")
        self.assertNotIn("aggregate", view["plan"])
        self.assertFalse(view["plan_meta"]["aggregate_complete"])
        self.assertIn("aggregate", st["plan"])

    def test_winner_only_and_no_double_count(self):
        a = entry("node-a", 1, [("first", 60)])
        b = entry("node-b", 2, [("first", 90)])
        entries: dict = {e["id"]: e for e in (a, b)}
        before = plan_view.QueueRows(entries).counts(set(entries), {"pool"})
        for st in (item["status"] for item in entries.values()):
            st["plan_meta"].update(complete=False, stale_reason="partial", aggregate_complete=True)
            st["plan"]["aggregate"] = dict(projects={"proj": dict(total=3)}, buckets=[], overflow=0)
        view = plan_view.by_host(entries)
        selected = {h: e["status"] for h, e in view.items()}
        self.assertNotIn("aggregate", selected["node-a"]["plan"])
        self.assertIn("aggregate", selected["node-b"]["plan"])
        self.assertIsNone(plan_view.protocol._conflict(selected, {}))
        self.assertEqual(plan_view.QueueRows(view).counts(set(entries), {"pool"}), before)
        self.assertFalse(selected["node-b"]["plan_meta"]["complete"])


class HybridReplayTest(MediumTest):
    def test_partial_batches_share_host(self):
        src = workload([dict(lane(p, 420), per_host=1) for p in ("p", "q")])
        expected, _, _ = bench.reference(src)
        self.assertEqual(expected, dict.fromkeys(("p", "q"), src.as_of + 25200))
        self.assertEqual(bench.eta(bench.solve(src)[0]), expected)

    def test_interleaved_rows_share_host_at_par_limit(self):
        queues = [lane(p, 420, par=2) for p in ("p", "q")]
        for q in queues:
            q["admission"].update(dict.fromkeys(q["jobs"][1::2], 2))
        src = workload(queues, cards=4)
        expected, _, _ = bench.reference(src)
        self.assertEqual(expected, dict.fromkeys(("p", "q"), src.as_of + 18960))
        self.assertEqual(bench.eta(bench.solve(src)[0]), expected)

    @staticmethod
    def _trace(src, project):
        events = []
        emit = _Tail._emit

        def record(tail, h, book, c, probe, t, n, share):
            placed = emit(tail, h, book, c, probe, t, n, share)
            if placed and c["project"] == project:
                events.append((c["name"], t, len(c["s"]["run"])))
            return placed

        with patch.object(_Tail, "_emit", record):
            return bench.eta(bench.solve(src)[0]), events

    def test_long_row_between_equal_batches(self):
        q = lane("p", 421, par=2)
        q["admission"]["p210"] = 300
        src = workload([q], limits=(1000, 2))
        exact, _ = bench.solve(src, "indexed_des", soft=-1)
        start = dict(bench._future_jobs(exact["plan"]))["p", "p210"]["t0"]
        self.assertEqual(start, src.as_of + 6300)
        actual, events = self._trace(src, "p")
        starts = [t for name, t, _ in events if name == "p210"]
        self.assertEqual(starts, [start])
        self.assertEqual(actual["p"], exact["ends"]["p", "p210"])

    def test_private_gpar_counts_running(self):
        src = workload([lane("p", 420)], cards=4, limits=(1000, 2))
        private = workload([lane("q", 10, minutes=10)], cards=4)
        q = dict(next(iter(private.queues[1].values())), shared=None, gpar=1, gpar_until=src.as_of + 100000)
        _, shared, meta, extra, info, *rest = src.queues
        src.queues = ([q], shared, meta, extra, {**info, q["key"]: dict(project="q", kind="queue")}, *rest)
        exact, _ = bench.solve(src, "indexed_des", soft=-1)
        end = max(t for (p, _), t in exact["ends"].items() if p == "q")
        self.assertEqual(end, src.as_of + 6000)
        actual, events = self._trace(src, "q")
        self.assertEqual(actual["q"], end)
        self.assertEqual([t - src.as_of for _, t, _ in events], list(range(600, 6000, 600)))
        self.assertEqual(max(n for _, _, n in events), 1)

    def test_prefix_and_dispatch_isolation(self):
        source, _ = bench.workload(bench.scale_states(4000))

        def trace(name):
            events = dict(launch=[], ps=[], reservation=[])
            with ExitStack() as stack:
                bench.instrument(fc, stack, events)
                result, _ = bench.solve(source, name, 300)
            return events, result
        expected, base = trace("indexed_des")
        actual, full = trace("hybrid_fluid")
        self.assertEqual(actual, expected)
        self.assertTrue(actual["launch"] and actual["ps"])
        self.assertEqual(base["plan"]["lanes"], full["plan"]["lanes"])
        for field in ("starts", "ends", "gang_eta", "plan_index", "plan_peers", "shv", "shq"):
            self.assertEqual(full[field], base[field])
        self.assertEqual(pure.forecast_ends(full), pure.forecast_ends(base))
        meta = full["plan_meta"]
        self.assertFalse(meta["complete"])
        self.assertTrue(meta["aggregate_complete"])
        self.assertNotEqual(meta["plan_version"], base["plan_meta"]["plan_version"])
        self.assertLess(len(full["starts"]), 4000)
        totals = full["plan"]["aggregate"]
        self.assertEqual(sum(p["total"] for p in totals["projects"].values()), 4000)
        self.assertEqual(sum(b[-1] for b in totals["buckets"]) + len(full["starts"]), 4000)
        self.assertEqual(set(totals), {"schema", "step_s", "projects", "buckets", "overflow"})
        self.assertEqual(sum(bench.audit(source, 300, full).values()), 0)

    def test_jitter_and_size(self):
        states = bench.scale_states(10000)
        source, _ = bench.workload(states)
        result, elapsed = bench.solve(source)
        self.assertLess(elapsed, 3000)
        self.assertEqual(len(bench.eta(result)), 8)
        for delta in bench.jitter(states, result, 300).values():
            self.assertFalse(any(delta[k] for k in (*bench._METRICS[:-1], "missing")))
            self.assertLessEqual(delta["eta_pct"], 2)
        source, _ = bench.workload(bench.scale_states(100000))
        result, _ = bench.solve(source)
        self.assertEqual(len(bench.eta(result)), 8)
        self.assertLessEqual(bench.payload_size(result), 256 * 1024)
