"""显存偏高只提醒，不改变准入与记账。"""
import json
from pathlib import Path

from labmon.worker import measure, pure, queue, sched
from tests.fixtures import usage_row
from tests.sizes import SmallTest, MediumTest
from tests.worker.helpers import UnitBase


def _job(hint=24, peak=2, now=7200):
    j = queue.new_req("queue", "k", "p", "a", vram=hint, tag="t")
    mb = peak * 1024
    j.update(gpus=["GPU-a"], est=sched.estimate([], j), pid=1, t0=now - 4000,
             use=dict(t=now, vram=mb, vram_by={"GPU-a": mb}, vram_card_peak=mb, vram_peak=mb,
                      vram_pk0=now - 3600, vram_peak_t=now - 1800, vram_peak_ref=peak))
    return j


class VramHighTest(SmallTest):
    def test_thresholds_and_evidence(self):
        for hint, peak, expect in [(36, 1.5, True), (24, 8, True), (24, 12, False), (12, 5, False),
                                   (8, 1, False), (15, 6, True), (10, 2, True)]:
            with self.subTest(hint=hint, peak=peak):
                fit = sched.vram_fit(_job(hint, peak), 7200)
                self.assertEqual(fit, {"peak": peak, "vram": hint} if expect else None)
        j = _job()
        for changes in [dict(ngpu=2), dict(excl="gpu"), dict(excl="host"), dict(hold=True), dict(ext=True),
                        dict(kind="slot"), dict(vram=None), dict(vrel=1), dict(gpus=["mps-0"])]:
            self.assertIsNone(sched.vram_fit(dict(j, **changes), 7200), changes)
        for changes in [dict(vram_pk0=3601), dict(vram_peak_t=5401), dict(vram_estimated=True),
                        dict(vram=None), dict(sus_on=True), dict(vram_peak=12 * 1024)]:
            self.assertIsNone(sched.vram_fit(dict(j, use=dict(j["use"], **changes)), 7200), changes)

    def test_history_reset_oom_and_joint_floor(self):
        j = _job()
        row = usage_row("a", "p", 100, 500, tag="t", gpus=["a", "b"], vram_card_peak=30 * 1024, vram_peak=32 * 1024)
        self.assertIsNone(sched.vram_fit(j, 7200, hist=[row]))
        self.assertIsNone(sched.vram_fit(j, 7200, hist=[dict(row, name="b")]))
        self.assertIsNotNone(sched.vram_fit(j, 7200, hist=[dict(row, tag="other", name="b")]))
        reset = [dict(project="p", tag="t", t=501)]
        self.assertIsNotNone(sched.vram_fit(j, 7200, hist=[row], resets=reset))
        oom = dict(row, rc="1", oom="vram", est={"vram": 4}, vram_peak=2048, vram_card_peak=2048)
        self.assertIsNone(sched.vram_fit(j, 7200, hist=[oom]))
        low = dict(row, vram_card_peak=4096, vram_peak=4096, t1=600)
        hist = [oom, low]
        j["est"] = sched.estimate(hist, j)
        self.assertIsNone(sched.vram_fit(j, 7200, hist=hist))
        j["q"] = {"joint": True}
        self.assertEqual(sched.vram_fit(j, 7200, hist=hist), {"peak": 4, "vram": 24})
        spec = pure.job_spec({}, j["name"], j, j["est"], 60)
        self.assertEqual(spec["vram_floor"], 24)
        self.assertEqual(sched.card_need(spec, {"total": 40960}), sched.need_mb(24))
        j["est"] = sched.estimate([row], j)
        self.assertIsNone(sched.vram_fit(j, 7200))

    def test_solo_util_is_optional(self):
        j = _job()
        for util, others, expected in [(0, [], True), (19, [], True), (20, [], False), (5, ["b"], False), (None, [], False)]:
            j["use"].update(util_mean=util, with_gpu=others)
            self.assertEqual("util_mean" in sched.vram_fit(j, 7200), expected)


class VramSampleTest(UnitBase, MediumTest):
    def test_measure_breaks_and_peak_steps(self):
        j = _job()
        j["use"] = measure.resume_use(j, j["t0"], 7200)
        u = j["use"]
        self.assertNotIn("vram_pk0", u)

        def sample(t, peak, state="R", **kw):
            gp = [{"_j": j, "uuid": "GPU-a", "mb": peak * 1024, "owner": "job"}]
            self.w.measure(j, [1], {1: dict(ticks=0, state=state)}, gp, {}, {}, [j], t, batch=True, **kw)

        sample(7300, 2)
        sample(7310, 2.5)
        self.assertEqual((u["vram_pk0"], u["vram_peak_t"]), (7300, 7300))
        sample(7320, 6)
        sample(7330, 6.55)
        self.assertEqual((u["vram_peak_ref"], u["vram_peak_t"]), (6, 7320))
        sample(7340, 6.7)
        self.assertEqual((u["vram_pk0"], u["vram_peak_t"]), (7300, 7340))
        for kw in [dict(state="T"), dict(gp_ok=False), dict(unacct={"GPU-a": {"deduct": 100}}), dict(mps_cards={"GPU-a"})]:
            sample(u["t"] + 10, 2, **kw)
            self.assertNotIn("vram_pk0", u)
            sample(u["t"] + 10, 2)
            self.assertEqual(u["vram_peak_t"], u["t"])
        sample(12000, 2)
        self.assertEqual(u["vram_pk0"], 12000)
        self.assertIsNone(sched.vram_fit(j, 12000))

    def test_estimated_history_excluded_only_from_advice(self):
        now = self.hosts.now()
        j = _job(peak=30, now=now)
        j["use"]["vram_estimated"] = True
        row = self.w.usage_rec(j, "0", None, False, now=now, live=1)
        self.assertTrue(row["vram_estimated"])
        self.assertEqual(self.m.estimate([row], j)["vram"], 33)
        self.assertEqual(sched.vram_fit(_job(), 7200, hist=[row])["peak"], 2)

    def test_snapshot_does_not_change_admission(self):
        now = self.hosts.now()
        w = self.w
        self.cards(38000)
        w.gp_ok = True
        j = _job(now=now)
        r = self.req(ngpu=1, vram=20)
        self.assertIsNotNone(self.m.place(w.as_job(r, now), w.snapshot({}, now=now), now)[0])
        w.running = {"k": j}

        def decisions():
            x = w.as_job(r, now)
            return (w.acct(j, now=now), self.m.estimate(w.hist, j),
                    self.m.place(x, w.snapshot({}, now=now), now))

        before = decisions()
        self.assertEqual(before[0]["vram"], {"GPU-a": 24 * 1024})
        self.assertIsNone(before[2][0])
        w.write_status([], [], {}, self.m.POLICY, {}, now)
        run = json.loads(Path(w.p.status).read_text())["running"][0]
        self.assertEqual(run["vram_fit"], {"by": "tag", "cls": "t", "peak": 2, "vram": 24})
        self.assertEqual(decisions(), before)
        w.info["gpus_stale"] = True
        w.ram_hints(now)
        self.assertIsNone(j["vram_fit"])
