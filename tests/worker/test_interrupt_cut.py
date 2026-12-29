"""租约中断只给同变体的截止准入提供实跑下界。"""
from pathlib import Path

from tests.fixtures import usage_row
from tests.sizes import MediumTest, SmallTest
from tests.worker.helpers import UnitBase
from tests.worker.test_backlog import T, view


class InterruptCutTest(UnitBase, SmallTest):
    def setUp(self):
        super().setUp()
        self.hosts.freeze(T)
        self.cards(40000)
        self.w.gp_ok = True
        self.cmd = "true # ram=2 vram=2 tag=batch est_min=170"
        self.name = "run_a_250_s2"
        self.q, = self.hosts.queues({"q": [self.name + "|" + self.cmd]}, "p")
        self.job = self.m.queue_req(self.q, self.m.job_of(self.name, self.cmd))
        self.ok = usage_row("run_a_250_s0", "p", T-32280, T-30000, gpu="A", tag="batch", est_min=170)
        self.stop = usage_row(self.name, "p", T-25300, T-100, gpu="A", tag="batch", est_min=170,
                              stop_reason="lease_stop", requeued=True, prog_min=500)
        self.w.hist = self.m.HistRows([self.ok, self.stop])

    def check_window(self, minutes, allowed, target="lease"):
        w, m = self.w, self.m
        w.ovr = [dict(kind="deadline", target=target, at=T + minutes * 60)]
        w.queue_durs([self.q])
        r = w.prep(dict(self.job), T, {})
        self.assertEqual(r["held"] is None, allowed)
        if not allowed:
            self.assertEqual(r["held"][0], "deadline")
            self.assertIn("前跑不完" if target else "没有估时", r["held"][1])
        w.write_status([self.q], [], {}, m.POLICY, {}, T)
        st, why = m.fit_status(w.p, w.host, T)
        self.assertIsNone(why)
        self.assertEqual(self.name in st["queues"][0]["dur"], r["dur"] is not None)
        fit = m.FitHost(w.host, st, w.hist, {}, resets=w.hist_resets)
        args = fit.req(self.q, self.name, self.cmd, "p")
        say, why = fit.open(*args, T)
        self.assertEqual(bool(say), allowed, why)
        if not allowed:
            self.assertEqual(why, r["held"][1])
        spec = w.job_spec(self.name, r, r["est"], r["dur"], w.dur_k(r), r["cut"])
        snap = w.snapshot({}, now=T)
        cut = w.cutoff()
        launched = []
        w.place(r, dict(snap, cut=cut), launch=lambda job, cards: launched.append(job["name"]))
        self.assertEqual(launched, [self.name] if allowed else [])
        lane = dict(key=self.q["key"], kind="queue", project="p", since=T, jobs=[spec],
                    par=1, run=[], hosts=["t", "u"], allowed=None)
        single = m.simulate(T, snap, [lane], set(), cut=cut)
        views = {h: dict(view((0, 40), cut=(minutes, cut[1])), model="A") for h in lane["hosts"]}
        shared = m.backlog_sched(T, [lane], views)
        for out, stuck in (single, shared):
            self.assertEqual(bool(out), allowed, stuck)
            if not allowed:
                self.assertIn("截止前跑不完", stuck[lane["key"]])
            elif r["dur"] is not None:
                self.assertAlmostEqual((out[0]["t1"] - out[0]["t0"]) / 60, r["dur"])
        return r

    def test_lease_deadline_and_retry(self):
        for minutes, allowed in ((324, False), (600, True), (419, False), (420, True)):
            with self.subTest(minutes=minutes):
                r = self.check_window(minutes, allowed)
                self.assertEqual((r["dur"], r["cut"], r["admit_min"]), (38, 420, 170))

    def test_precise_variant(self):
        for change in (dict(name="run_b_70_s2"), dict(tag="other"), dict(project="other")):
            self.w.hist.reset([self.ok, dict(self.stop, **change)])
            self.assertLess(self.check_window(324, True)["cut"], 324)
        for tag in ("batch", None):
            row = dict(self.stop, tag=tag, name="run_a_250_seed1")
            req = dict(self.job, tag=tag)
            self.assertEqual(self.m.duration([row], req)["cut"], 420)
            self.assertEqual(self.m.duration([row], dict(req, name="run_b_70_seed1"))["cut"], 255)

    def test_floor_alone_is_not_an_eta(self):
        self.w.hist.reset([self.stop])
        self.cmd = "true # ram=2 vram=2 tag=batch"
        self.q, = self.hosts.queues({"unknown": [self.name + "|" + self.cmd]}, "p")
        self.job = self.m.queue_req(self.q, self.m.job_of(self.name, self.cmd))
        for window, allowed, target in ((324, False, "lease"), (600, True, "lease"), (600, False, None)):
            r = self.check_window(window, allowed, target)
            self.assertEqual((r["dur"], r["cut"], r["admit_min"]), (None, 420, None))

    def test_untrusted_and_short_runs(self):
        base = self.m.duration([self.ok], self.job)
        old = dict(self.stop, rc=None)
        del old["stop_reason"]
        invalid = [old] + [dict(old, stop_reason=k) for k in ("kill", "timeout", "oom", "unknown")]
        invalid += [dict(self.stop, **{k: v}) for k, v in (
            ("fenced", True), ("void", True), ("oom", "ram"), ("oom", "vram"), ("project", None),
            ("name", None), ("min", 0), ("min", -1), ("min", True), ("min", float("inf")), ("min", float("nan")))]
        for row in invalid + [dict(self.stop, min=40)]:
            self.assertEqual(self.m.duration([self.ok, row], self.job), base)
        hold = dict(self.job, name="hold_x")
        self.assertEqual(self.m.duration([dict(self.stop, name="hold_x")], hold), self.m.duration([], hold))

    def test_success_and_resets(self):
        w = self.w
        self.check_window(324, False)
        rule = dict(project="p", name=self.name, tag="batch", t=T-99)
        for reset, allowed in ((rule, False), (dict(rule, dur=True, t=T-100), False), (dict(rule, dur=True), True)):
            w.hist_resets = [reset]
            self.check_window(324, allowed)
        w.hist_resets = []
        w.hist.add([dict(self.ok, name="run_b_70_s1", t1=T)])
        self.check_window(324, False)
        w.hist.add([dict(self.ok, t1=T)])
        self.check_window(324, True)
        w.hist.add([dict(self.stop, t1=T)])
        self.check_window(324, True)
        w.hist.reset([dict(self.ok, t1=T), self.stop])
        self.check_window(324, True)

    def test_forecast_refreshes_with_same_tag_and_unchanged_eta(self):
        w = self.w
        Path(self.q["state"]).mkdir(parents=True, exist_ok=True)
        w.ovr = [dict(kind="deadline", at=T + 324 * 60)]
        w.hist.reset([self.ok])
        for row, expected in ((None, T), (self.stop, None), (dict(self.ok, t1=T), T)):
            if row:
                w.hist.add([row])
            w.queue_durs([self.q])
            r = w.prep(dict(self.job), T, {})
            self.assertEqual(r["dur"], 38)
            w.forecast([self.q], [r], {}, T, self.m.POLICY)
            self.assertEqual(w.starts.get((self.q["key"], self.name)), expected)

    def test_slot_cut_invalidates_plan_even_when_it_fits_now(self):
        w = self.w
        w.ovr = [dict(kind="deadline", at=T + 600 * 60)]
        w.hist.reset([self.ok])
        keys = []
        for row, expected in ((None, 45.6), (self.stop, 420)):
            if row:
                w.hist.add([row])
            r = self.req(name=self.name, tag="batch", ngpu=1, est_min=170, vram=2, ram=2)
            self.assertIsNone(r["held"])
            self.assertEqual((r["dur"], r["cut"]), (38, expected))
            w.forecast([], [r], {}, T, self.m.POLICY)
            keys.append(w.plan_key)
        self.assertNotEqual(keys[0]["wait"], keys[1]["wait"])

    def test_eta_and_pool_limit(self):
        m = self.m
        row = dict(self.stop, min=500, requeued=False)
        for rows in ([self.ok], [self.ok, row]):
            ix = m.hist_index(rows, dur=True)
            self.assertEqual(ix.ok["p"], [self.ok])
            d = m.duration(rows, self.job)
            self.assertEqual((d["min"], d["admit_min"], m.pure.admit_minutes(ix.admit, self.job)), (38, 170, 170))
            self.assertIsNone(m.pure.job_block(dict(max_job_min=180), dict(self.job, admit_min=d["admit_min"])))
        self.assertEqual(d["cut"], 500)

    def test_model_speed_and_cache(self):
        rows = self.w.hist
        dk = self.w.dur_k(self.job)
        self.assertEqual(dk(1, "A")["cut"], 420)
        self.assertLess(dk(1, "B")["cut"], 210)
        rows.add([dict(self.ok, name=n, gpu=g, min=minutes, cards=1, t1=T)
                  for n in ("ref_a", "ref_b") for g, minutes in (("A", 60), ("B", 30))])
        dk = self.w.dur_k(self.job)
        self.assertEqual(dk(1, "B")["cut"], 210)
        self.assertEqual(dk(1, "A")["cut"], 420)

    def test_sharing_does_not_scale_elapsed_minutes(self):
        r = self.check_window(600, True)
        x = dict(self.w.as_job(r), util=90, durk=self.w.dur_k(r))
        snap = self.w.snapshot({}, now=T)
        snap["jobs"].append(dict(gpus=["GPU-a"], hold=False, util=90))
        d, cut = self.m.forecast._dur_cut_on(x, snap, snap["cards"])
        self.assertAlmostEqual(d, 38 * 1.8)
        self.assertEqual(cut, 420)
        f = self.m.forecast
        packed = f._pack_priv([dict(key="q", project="p", since=T, jobs=[x])], model="A")
        host = self.m._RoomHost(view((0, 40)))
        peer = f._unpack_priv("t", packed, host, T)[0]["_chunks"][0][1]
        self.assertEqual(f._dur_cut_on(peer, snap, snap["cards"]), (d, cut))


class InterruptIndexTest(UnitBase, MediumTest):
    def test_incremental_window_without_rescan(self):
        class Rows(self.m.HistRows):
            scans = 0

            def __iter__(self):
                self.scans += 1
                return super().__iter__()

        r = dict(project="p", name="step", est_min=10)
        stop = dict(r, min=500, stop_reason="lease_stop", requeued=True, t1=20000)
        rows = Rows(dict(stop, project="other", t1=i) for i in range(20000))
        self.w.hist = rows
        ix = self.m.hist_index(rows, dur=True)
        scans = rows.scans
        dk = self.w.dur_k(r)
        self.assertEqual(dk(1)["cut"], 15)
        rows.add([stop])
        self.assertEqual(self.w.dur_k(r)(1)["cut"], 500)
        rows.add([dict(stop, min=30+i, t1=20001+i) for i in reversed(range(self.m.HIST_N))])
        rows.add([dict(stop, t1=19999)])
        for _ in range(100):
            self.assertEqual(self.m.duration(rows, r)["cut"], 29 + self.m.HIST_N)
        self.assertIs(self.m.hist_index(rows, dur=True), ix)
        self.assertEqual(len(ix.interrupts[self.m.common.hist_key(r, "tag_name")]), self.m.HIST_N)
        self.assertEqual(rows.scans, scans)
