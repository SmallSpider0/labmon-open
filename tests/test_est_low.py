"""运行中估时提醒只使用本项目本轮清单和有效运行时间。"""
from labmon import collect as C
from tests.sizes import SmallTest


class EstLowTest(SmallTest):
    def setUp(self):
        self.lane = dict(id="q", host="pool:x", shared="x", root="/work", queue="a.txt")
        self.run = dict(id="a_s1", lane="q", status="running", est_min=170, elapsed_min=255, dur_min=600)
        self.next = dict(id="a_s2", lane="q", status="queued", est_min=170)

    def alerts(self, *jobs, lanes=None):
        snap = dict(lanes=lanes or [self.lane], jobs=list(jobs), alerts=[])
        C._est_low_alerts(snap)
        return snap["alerts"]

    def test_thresholds(self):
        for est, elapsed, queued, expected in (
            (170, 254, True, 0), (170, 255, True, 1), (170, 255, False, 0),
            (170, 339, False, 0), (170, 340, False, 1), (10, 25, True, 0),
            (10, 69, True, 0), (10, 70, True, 1), (10, 129, False, 0), (10, 130, False, 1),
        ):
            with self.subTest(est=est, elapsed=elapsed, queued=queued):
                jobs = [dict(self.run, est_min=est, elapsed_min=elapsed)]
                if queued:
                    jobs.append(dict(self.next, est_min=est))
                self.assertEqual(len(self.alerts(*jobs)), expected)
        for est in (None, True, 0, -1, float("inf"), float("nan")):
            self.assertFalse(self.alerts(dict(self.run, est_min=est), self.next))

    def test_only_pending_family(self):
        for changes in (dict(id="b_s2"), dict(verify=True), dict(frozen=True), dict(hold=True),
                        dict(status="done"), dict(status="failed"), dict(est_min=255), dict(est_min=500)):
            self.assertFalse(self.alerts(self.run, dict(self.next, **changes)), changes)
        for changes in (dict(hold=True), dict(suspended=True), dict(paused=True), dict(phase="staging"), dict(frozen=True)):
            self.assertFalse(self.alerts(dict(self.run, elapsed_min=400, **changes), self.next), changes)
        other = dict(self.lane, id="r", queue="b.txt")
        self.assertFalse(self.alerts(self.run, dict(self.next, lane="r"), lanes=[self.lane, other]))

    def test_shared_scope_unique_and_stable(self):
        alias = dict(self.lane, id="r", queue="./a.txt")
        item, = self.alerts(self.run, self.next, dict(self.run, lane="r"), dict(self.next, lane="r"), lanes=[self.lane, alias])
        self.assertEqual(item["to"], "agent")
        self.assertFalse(C.user_alerts([item]))
        self.assertIn("1 条", item["msg"])
        self.assertIn("est_min=170", item["msg"])
        self.assertIn("255 分钟", item["msg"])
        later, = self.alerts(self.run, dict(self.run, id="a_s3", elapsed_min=300),
                             self.next, dict(self.next, id="a_rep4", est_min=270))
        self.assertIn("2 条", later["msg"])
        severe, = self.alerts(dict(self.run, elapsed_min=340), dict(self.run, id="a_s3", est_min=250, elapsed_min=380))
        self.assertIn("复核", severe["msg"])
        self.assertEqual(item["key"], later["key"])
        self.assertEqual(item["key"], severe["key"])

    def test_parse_tags_and_subtract_suspension(self):
        work = dict(prog={}, segs={}, multi=set(), susp={}, ratios={})
        start = 100000
        cur = dict(name="a_s1", alive=True, t0=start, stopped=True, log_mtime=start + 254 * 60)
        raw = dict(current=[cur], jobs=[dict(name="a_s1", cmd="true # tag=x", est_min=170),
                                      dict(name="a_s2", cmd="true # tag=y"), dict(name="a_s3", cmd="true # tag=x")])
        for minute, stopped, expected in ((354, True, 254), (354, False, 254), (355, False, 255)):
            cur["stopped"] = stopped
            t = start + minute * 60
            _, jobs = C.parse_gpu_queue(raw, t)
            for job in jobs:
                job.update(lane="q", group=None, hold=False)
                C._job_times(job, "q", "p", {"log_silent_min": 0}, work, [], t, "车道")
            self.assertEqual(jobs[0]["elapsed_min"], expected)
            items = self.alerts(*jobs)
            if expected == 254:
                self.assertFalse(items)
            else:
                self.assertIn("1 条", items[0]["msg"])
                self.assertIn("tag:x", items[0]["key"])
