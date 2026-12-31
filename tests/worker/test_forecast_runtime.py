"""推演整版发布、采样副本与重置。"""
import time
from copy import copy
from types import SimpleNamespace
from unittest.mock import patch

from labmon.worker.forecast import process, runtime
from tests.sizes import MediumTest, SmallTest
from tests.worker.helpers import UnitBase


class RuntimeTest(UnitBase, SmallTest):
    def test_publish_is_atomic(self):
        w = self.w
        self.cards(40000)
        now = self.hosts.now()
        r = self.req(ngpu=1, vram=8, est_min=10)
        w.forecast([], [r], {}, now, self.m.POLICY)
        rt = w._forecast_runtime
        before = rt.published
        self.assertTrue(before["occ"][0])
        self.assertIs(before["plan"], w.plan)
        self.assertIs(rt.status(w)["plan"], w.plan)
        with patch.object(w, "_diagnose", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                w.forecast([], [], {}, now + self.m.FORECAST_EVERY, self.m.POLICY)
        self.assertIs(rt.published, before)
        w.forecast([], [], {}, now + self.m.FORECAST_EVERY, self.m.POLICY)
        self.assertIsNot(rt.published, before)
        self.assertFalse(w.starts)
        self.assertTrue(before["starts"])

    def test_partial_refresh_cannot_replace_full_tail(self):
        w = self.w
        self.cards(40000)
        now = self.hosts.now()
        w.forecast([], [self.req(ngpu=1, vram=8, est_min=10)], {}, now, self.m.POLICY)
        rt = w._forecast_runtime
        previous = rt.published
        meta = dict(w.plan_meta, aggregate_complete=False, complete=False, stale_reason="partial")
        result = dict(plan_meta=meta, plan=dict(t=now + 60, lanes=[]), starts={}, plan_key={}, shv={}, plan_peers={})
        for key in (w.plan_key, dict(w.plan_key, live_ram=12345)):
            t = time.monotonic()
            frames = iter([(1, 0, result.copy(), dict(partial=True, final=False, start=t, passes=1)), None])
            rt.process = SimpleNamespace(request=None, submit=lambda _: 1, poll=lambda: next(frames), close=lambda: None)
            src = SimpleNamespace(key=key, as_of=now + 60, next_anchors={}, peer_versions=(), policy={}, reuse="")
            rt._dispatch(w, src, dict(start=t, solve=t), {})
            self.assertFalse(rt.poll(w))
            self.assertFalse(rt.poll(w))
            self.assertIsNone(rt.pending)
            self.assertIs(rt.published, previous)
            self.assertIs(rt.status(w)["plan"], w.plan)

    def test_reset_and_property_isolation(self):
        w = self.w
        rt = w._forecast_runtime
        pristine = self.m.forecast.ForecastRuntime()
        self.assertIsNot(pristine.published["starts"], w.starts)
        w.plan_key = {"key": 1}
        w.plan_peers = {"b": {}}
        w.gang_eta = {"job": 42}
        self.assertNotIn("plan_key", vars(w))
        sample = copy(w)
        self.assertIsNot(sample._forecast_runtime, rt)
        sample.plan_key = None
        self.assertEqual(w.plan_key, {"key": 1})
        self.assertIs(w.gang_eta, rt.published["gang_eta"])
        rt.reset()
        self.assertEqual(rt.published, pristine.published)
        self.assertIsNone(rt.occ)
        self.assertEqual(sample.plan_peers, {"b": {}})


class PendingTest(MediumTest):
    def setUp(self):
        self.w = runtime.ForecastMixin()
        self.w.host, self.w.peer_st, self.w.todo = "a", {}, []
        self.rt = self.w._forecast_runtime = runtime.ForecastRuntime()
        # 手动交付帧，保留真实序号、单槽覆盖和收割逻辑。
        with patch.object(process.ForecastProcess, "_supervise", return_value=None):
            self.proc = self.rt.process = process.ForecastProcess()
            self.proc.thread.join()
        self.addCleanup(self.rt.close)
        self.key = dict(live_ram=1, todo=("x",), shared=self.shared(1), dep_idx=(), job_limits=(), fit=True)
        self.dispatch(0)
        self.ready(1)
        self.assertTrue(self.rt.poll(self.w, self.now))

    @staticmethod
    def shared(attempt):
        claims = (("x", "b", attempt, False, True, True, 0),) if attempt else ()
        return (("q", "a", None, claims, ()),)

    def dispatch(self, offset, **changes):
        self.now = 1000 + offset
        key = dict(self.key, **changes)
        src = SimpleNamespace(as_of=self.now, key=key, next_anchors={}, peer_versions=(), policy={}, reuse="")
        t = time.monotonic()
        self.assertTrue(self.rt._dispatch(self.w, src, dict(start=t, solve=t, key=key), {}))

    def ready(self, hours, stage=None):
        fc, _, serial = self.rt.pending
        t = fc.as_of
        meta = dict(planner_host="a", input_versions={"a": t}, computed_at=t, exact_until=t + hours * 3600,
                    aggregate_complete=True, complete=False, stale_reason="partial")
        plan = dict(t=t, lanes=[], aggregate=dict(overflow=1))
        data = dict(plan=plan, plan_meta=meta, starts={"x": t}, plan_key={}, shv={})
        stats = dict(partial=True, final=False, passes=1, start=time.monotonic())
        self.proc._accept((serial, stage or (1 if hours == 1 else 2), data, stats))

    def finish(self):
        self.proc._accept((self.proc.serial, None, None, None))
        self.assertFalse(self.rt.poll(self.w, self.now))
        self.assertIsNone(self.rt.pending)

    def test_stage_clock_is_local_and_wait_is_separate(self):
        _, marks, _ = self.rt.pending
        marks.update(start=100, sample=100.01, main=100.03, solve=100.07)
        for stage, (origin, wait) in enumerate(((9000, 5.3), (1, 9), (50000, 17)), 2):
            self.ready(12, stage)
            _, _, result, stats = self.proc.output
            result["plan_meta"]["exact_until"] += stage
            stats.update(start=origin, eta_hi=origin + .2, par_hints=origin + .23,
                         done=origin + .24, solve_s=.244, tail_s=.05, next_s=.01)
            received = marks["solve"] + wait + .244
            with patch.object(runtime, "_time") as clock:
                clock.monotonic.side_effect = [received, received + .003]
                self.assertTrue(self.rt.poll(self.w, self.now))
            diag = self.w.forecast_diag
            for key, value in dict(collect=10, key=20, main=240, expand=40, tail=50, next=10,
                                   eta_hi=30, par_hints=10, publish=7, **{"async": wait * 1000}).items():
                self.assertEqual(diag[key + "_ms"], value, key)
            total = sum(diag[k + "_ms"] for k in "collect key main eta_hi par_hints publish async".split())
            self.assertEqual(diag["elapsed_ms"], total)
            self.assertEqual(total, round((received + .003 - 100) * 1000))

    def test_soft_change_keeps_pending_refinement(self):
        prior = self.rt.pending
        self.dispatch(61, live_ram=2)
        self.assertIs(self.rt.pending, prior)
        self.assertEqual(self.proc.serial, self.rt.accepted)

    def test_estimate_drift_keeps_pending_refinement(self):
        import json
        room = lambda rc: (("q", "a", None, (), (("b", True, json.dumps(dict(cards=[], jobs=[], run_clocks=rc))),)),)
        self.key.update(eta=(("r1", ("a", 1), (True, False, True), 2000),),
                        durs=((1, 1, 1, 1), "G1", (("q", 1),), 1, ((("p", "j"), (("j1", 10, "G1"),)),), (), (), ()),
                        shared=room({"0": {"natural_t1": 3000}}))
        self.finish()
        self.w.plan_key = None
        self.dispatch(10)
        self.ready(1)
        self.assertTrue(self.rt.poll(self.w, self.now))
        prior, serial = self.rt.pending, self.proc.serial
        self.dispatch(25, eta=(("r1", ("a", 1), (False, True, True), 2600),),
                      durs=((2, 2, 2, 2), "G1", (("q", 1),), 1, ((("p", "j"), (("j1", 20, "G1"), ("j2", 15, "G1"))),), (), (), ()),
                      shared=room({"0": {"natural_t1": 3600}}))
        self.assertIs(self.rt.pending, prior)
        self.assertEqual(self.proc.serial, serial)
        self.ready(12)
        self.assertTrue(self.rt.poll(self.w, self.now))
        self.assertEqual(self.w.plan_meta["exact_until"], 1010 + 43200)
        self.dispatch(30, durs=((2, 2, 2, 2), "G1", (("q", 2),), 1, (), (), (), ()))
        self.assertEqual(self.proc.serial, serial)
        self.assertIsNotNone(self.rt.deferred)

    def test_soft_change_polls_ready_frame(self):
        self.ready(12)
        self.dispatch(61, live_ram=2)
        self.assertEqual(self.proc.serial, 1)
        self.assertEqual(self.w.plan_meta["exact_until"], 1000 + 43200)
        self.assertIsNone(self.proc.output)

    def test_soft_refresh_cannot_shorten_exact_window(self):
        self.ready(12)
        self.assertTrue(self.rt.poll(self.w, self.now))
        old = self.rt.published
        # 上次请求已结束，软变化可以重投，但不能缩窗。
        self.finish()
        self.dispatch(61, live_ram=2)
        self.ready(1)
        self.assertFalse(self.rt.poll(self.w, self.now))
        self.assertIs(self.rt.published, old)
        self.w.plan_meta.pop("computed_at")
        self.finish()
        self.dispatch(62, live_ram=3)
        self.ready(1)
        self.assertTrue(self.rt.poll(self.w, self.now))

    def test_hard_change_preempts_refinement(self):
        changes = (dict(job_limits=(1,)), dict(gate=True), dict(disk_gate=True), dict(overrides="pause"),
                   dict(topology=("p",)), dict(limits=(5,)))
        for i, change in enumerate(changes):
            with self.subTest(change=change):
                self.ready(12)
                self.assertTrue(self.rt.poll(self.w, self.now))
                serial = self.proc.serial
                self.dispatch(2 * i + 1, **change)
                self.assertEqual(self.proc.serial, serial + 1)
                self.ready(1)
                self.assertTrue(self.rt.poll(self.w, self.now))
                self.assertEqual(self.w.plan_meta["exact_until"], 1001 + 2 * i + 3600)
                self.dispatch(2 * i + 2)

    def test_periodic_refresh_is_bounded(self):
        self.ready(12)
        self.assertTrue(self.rt.poll(self.w, self.now))
        self.dispatch(119, live_ram=2)
        self.assertEqual(self.proc.serial, 1)
        self.dispatch(120)
        self.assertEqual(self.proc.serial, 2)
        self.ready(1)
        # 首档到达时旧版已满 120 秒，立即换版，无须等耗尽。
        self.assertTrue(self.rt.poll(self.w, 1120))
        self.assertEqual(self.w.forecast_diag["decision"], "expired")
        self.finish()
        self.dispatch(120, live_ram=2)
        self.ready(1)
        self.assertTrue(self.rt.poll(self.w, self.now))
        self.proc._accept((self.proc.serial, None, None, "exhausted"))
        self.assertFalse(self.rt.poll(self.w, self.now))
        self.assertEqual(self.w.plan_meta["exact_until"], 1120 + 3600)
