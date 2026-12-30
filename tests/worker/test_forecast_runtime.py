"""推演整版发布、采样副本与重置。"""
from copy import copy
from types import SimpleNamespace
from unittest.mock import patch

from tests.sizes import SmallTest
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
        result = dict(plan_meta=meta, plan=dict(t=now + 60, lanes=[]))
        for key in (w.plan_key, dict(w.plan_key, live_ram=12345)):
            frames = iter([(1, 0, result, dict(partial=True)), None])
            rt.process = SimpleNamespace(request=None, poll=lambda: next(frames), close=lambda: None)
            rt.pending = (SimpleNamespace(key=key), {}, 1)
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
