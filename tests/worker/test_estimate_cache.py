"""合成清单反复换峰值与历史，核对常驻索引和冷启动的结果。"""
import gc
import sys
import tracemalloc
from unittest.mock import patch

from tests.sizes import MediumTest
from tests.worker.helpers import UnitBase


def _memory():
    import resource
    gc.collect()
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return tracemalloc.get_traced_memory()[0], peak if sys.platform == "darwin" else peak * 1024


class EstimateCacheTest(UnitBase, MediumTest):
    def setUp(self):
        super().setUp()
        self.s = self.m.sched
        self.hist = self.w.hist = self.m.common.HistRows()
        self.ix = self.s.hist_index(self.hist)
        self.job = dict(project="p", name="train_s1", tag="a", cpus=16)

    def cold(self, job, live):
        with patch.object(self.s, "_HIDX", {}):
            return self.s.estimate(list(self.hist), job, live)

    def test_live_rounds(self):
        w = self.w
        q, = self.hosts.queues({"q": ["train_s1|true # cpus=16 tag=a"]}, "p")
        job = dict(self.job, root=q["root"], queue=q["jobs"], ram=0, vram=0)
        use = dict(pk0=1, t=self.m.common.CPU_LIVE_SHRINK_S + 2, pks=[[1, 1]])
        run = dict(job, name="train_s2", est=dict(cpus=16), use=use)
        w.peer_st = {"b": dict(running=[run], room=dict(cpu_cap=32))}
        if not tracemalloc.is_tracing():
            tracemalloc.start()
            self.addCleanup(tracemalloc.stop)
        for i in range(220):
            use["cores_peak"] = 1 + i % 7 + i / 1000
            w.queue_durs([q])
            live = self.s.live_cpu_rows([run], 32)
            expected = self.cold(job, live)
            self.assertIn("cpus_set", expected)
            self.assertEqual(w.qest[q["key"]][job["name"]], expected)
            self.assertEqual(self.s.estimate(self.hist, job, live), expected)
            self.assertIs(self.ix, self.s.hist_index(self.hist))
            self.assertEqual(len(self.ix.est), 1)
            if i == 19 and sys.platform != "win32":
                heap, rss = _memory()
        self.assertFalse(hasattr(self.ix, "est_dep"))
        if sys.platform != "win32":
            end_heap, end_rss = _memory()
            self.assertLess(end_heap - heap, 128 * 1024)
            self.assertLess(end_rss - rss, 16 * 1024 ** 2)

    def test_history_versions(self):
        for i in range(100):
            self.hist.add([dict(self.job, rc="0", t1=i + 1, ram_peak=i + 1, min=10)])
            result = self.s.estimate(self.hist, self.job)
            self.assertEqual(result, self.cold(self.job, []))
            self.assertEqual(result["ram"], round(1.1 * (i + 1), 2))
            self.assertIs(self.ix, self.s.hist_index(self.hist))
            self.assertEqual(len(self.ix.est), 1)
            self.assertEqual(next(iter(self.ix.est.values()))[0][0], self.hist.v)
            self.assertFalse(hasattr(self.ix, "est_dep"))

    def test_cpu_scope_and_versions(self):
        sample = dict(self.job, name="train_seed2", cores_peak=2, give=16)
        other = [dict(sample, project="q"), dict(sample, name="eval"), dict(sample, tag="b")]
        for job, live, shrinks in (
            (self.job, other, False), (self.job, [sample], True),
            (self.job, [dict(sample, cores_peak=5)], True),
            (self.job, [dict(sample, give=4)], False), (self.job, [], False),
            (dict(self.job, tag=None), [other[-1]], True),
            (dict(self.job, cpus=None), [sample], False),
        ):
            result = self.s.estimate(self.hist, job, live)
            self.assertEqual(result, self.cold(job, live))
            self.assertEqual("cpus_set" in result, shrinks)
            result.clear()
            with patch.object(self.s, "_resource_history", side_effect=AssertionError("无关样本触发重算")):
                again = self.s.estimate(self.hist, job, live + other[:2])
                self.assertIn("cpus", again)
        self.assertEqual(len(self.ix.est), 3)

    def test_capacity_on_write_and_reuse(self):
        w = self.w
        with patch.object(self.m.common, "DURK_MAX", 4):
            w.queue_durs([])
            for i in range(25):
                w.dur_k(dict(self.job, name=str(i)))(1)
                self.assertLessEqual(len(w.durk), 4)
                w.queue_durs([])
            cache = w.durk
            self.cards(40000)
            w.forecast([], [], {}, self.hosts.now(), self.m.POLICY)
            self.assertIs(w.durk, cache)
        with patch.object(self.s, "_EST_MAX", 4):
            for i in range(25):
                self.s.estimate(self.hist, dict(self.job, name=str(i)))
                self.assertLessEqual(len(self.ix.est), 4)
            self.assertEqual([k[2] for k in self.ix.est], ["21", "22", "23", "24"])

    def test_durk_shares_cache_across_seeds(self):
        w = self.w
        w.queue_durs([])
        for i in range(20):
            w.dur_k(dict(self.job, name=f"train_seed{i}"))(1)
        self.assertEqual(len(w.durk), 1)
