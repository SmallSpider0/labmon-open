"""按实际发布的联合计划统计换位，剔除已启动任务。"""
from unittest.mock import patch

from tests.sizes import SmallTest
from tests.worker.helpers import UnitBase
from tools.forecast_bench import swaps


class ChurnTest(UnitBase, SmallTest):
    def test_published_peer_rows_and_cache_hit(self):
        w, rt, pv = self.w, self.m.forecast.runtime, self.m.plan_view
        self.cards(40000, 40000)
        t = self.hosts.now()
        solve = rt.solve_selected
        index = [[dict(project="p", queue="q", root="r"), ["a", "b", "c"]]]
        view = dict(priv_key=pv.digest(index))
        peer = dict(plan_index=index, t=t, shared_room=view, plan=dict(t=t, lanes=[]))
        w.peer_st["b"] = peer

        def joint(ir, budget):
            result = solve(ir, budget)
            now = ir.source.as_of
            rows = {(0, i): dict(t0=t + 600 + i * 60, t1=t + 630 + i * 60, gpus=[0]) for i in range(3)}
            if now > t:
                rows[0, 0], rows[0, 1] = rows[0, 1], rows[0, 0]
                rows[0, 2].update(gpus=[1])
            result.publication.update(plan_peers={"b": pv.pack_peer(view, rows)},
                                      plan_meta=pv.metadata(w.host, w.host, {w.host: now, "b": t}, now, 0))
            return result

        with patch.object(rt, "solve_selected", joint):
            w.forecast([], [], {}, t, self.m.POLICY)
            self.assertEqual(w.forecast_diag["jobs"], 3)
            self.assertFalse(w.plan["lanes"])
            later = t + self.m.FORECAST_EVERY + 1
            w.forecast([], [], {}, later, self.m.POLICY)
            diag = w.forecast_diag
            self.assertEqual((diag["moved_gpu"], diag["order_flips"]), (1, 1))
            self.assertEqual((diag["max_dt0_s"], diag["max_dt1_s"]), (60, 60))
            w.forecast([], [], {}, later, self.m.POLICY)
            self.assertEqual(w.forecast_diag["reason"], "hit")
            self.assertEqual(w.forecast_diag["moved_gpu"], 1)

    def test_published_cross_host_and_tail(self):
        w, rt = self.w, self.m.forecast.runtime
        self.cards(40000)
        t = self.hosts.now()
        solve = rt.solve_selected

        def joint(ir, budget):
            result = solve(ir, budget)
            swap = ir.source.as_of != t
            hosts = ("b", w.host) if swap else (w.host, "b")
            jobs = [dict(name=str(i), t0=t + 500, t1=t + 520, gpus=[0], host=h)
                    for i, h in enumerate(hosts)]
            jobs.append(dict(name="new" if swap else "old", t0=t + 600, t1=t + 610, gpus=[0]))
            result.publication["plan"]["lanes"] = [dict(project="p", jobs=jobs)]
            return result

        with patch.object(rt, "solve_selected", joint):
            w.forecast([], [], {}, t, self.m.POLICY)
            self.assertEqual(w.forecast_diag["tail_churn"], 0)
            w.forecast([], [], {}, t + self.m.FORECAST_EVERY + 1, self.m.POLICY)
            diag = w._forecast_runtime.status(w)["forecast_diag"]
            self.assertEqual((diag["moved_host"], diag["moved_gpu"], diag["tail_churn"]), (2, 0, 2))
            self.assertEqual(diag["first_diverge"], dict(kind="moved_host", index=0))

    def test_drift_excludes_running_and_counts_strict_pairs(self):
        def plan(*jobs):
            return dict(lanes=[dict(project="p", jobs=jobs)])

        def job(name, time, host="a", run=False):
            return dict(name=name, host=host, gpus=[0], t0=time, t1=time + 3, run=run)

        before = plan(job("a", 1), job("b", 1), job("c", 3), job("d", 4), job("e", 5), job("f", 6))
        after = plan(job("a", 4), job("b", 3), job("c", 1), job("d", 2, "b"), job("e", 5, run=True), job("g", 6))
        drift = self.m.forecast._plan_drift(before, after, "a")
        self.assertEqual((drift["moved_host"], drift["moved_gpu"], drift["order_flips"]), (1, 0, 2))
        self.assertEqual((drift["tail_churn"], drift["common_jobs"]), (2, 4))
        self.assertEqual(drift["first_diverge"], dict(kind="time_only", index=2))
        self.assertEqual(swaps(), dict(gpu=2, host=2, flips=1))


class RoleDriftTest(SmallTest):
    def setUp(self):
        from labmon.worker.forecast import ForecastMixin, ForecastRuntime
        self.w = ForecastMixin()
        self.w.host, self.w.todo = "b", []
        self.rt = self.w._forecast_runtime = ForecastRuntime()

    def publish(self, planner, swap, private=0):
        from labmon.worker import plan_view
        t = 1000 + int(swap)
        versions = {"a": t, "b": t}

        def state(host, project, count):
            jobs = []
            for i in range(count):
                start = 2000 + 10 * (count - i if swap else i)
                target = "b" if host == "a" and swap and i % 4 == 3 else host
                jobs.append(dict(name=str(i), host=target, gpus=[int(swap and i % 4 == 2)], t0=start, t1=start + 5))
            lanes = [dict(project=project, jobs=jobs)] if jobs else []
            return dict(t=t, plan=dict(t=t, lanes=lanes), shv={},
                        plan_meta=plan_view.metadata(host, planner, versions, t, 0))

        self.w.peer_st = {"a": state("a", "p", 40)}
        result = state("b", "q", private)
        occ, drift = self.rt._changes(self.w, result, {}, False, {})
        self.rt.publish(result, drift, occ, None)
        return drift

    def test_follower_excludes_leader_projection(self):
        self.publish("a", False)
        d = self.publish("a", True)
        self.assertEqual((d["jobs"], d["moved_host"], d["moved_gpu"], d["order_flips"]), (0, 0, 0, 0))

    def test_follower_keeps_private_drift(self):
        self.publish("a", False, 3)
        d = self.publish("a", True, 3)
        self.assertEqual((d["jobs"], d["common_jobs"], d["moved_gpu"], d["order_flips"]), (3, 3, 1, 1))

    def test_role_change_resets_drift(self):
        self.publish("b", False, 3)
        for planner, swap, count in (("a", True, 4), ("b", False, 3)):
            d = self.publish(planner, swap, count)
            self.assertEqual((d["jobs"], d["common_jobs"], d["tail_churn"]), (count, 0, 0))
            self.assertIsNone(d["first_diverge"])
        self.w.plan_meta = None
        d = self.publish("b", True, 4)
        self.assertEqual((d["common_jobs"], d["tail_churn"]), (0, 0))
