"""主机维护的所有权、风险与状态转移。"""
from unittest import mock

from tests import fixtures
from tests.sizes import SmallTest, MediumTest
from labmon import config, health, hostcheck, maint
from labmon.worker import common


class Ownership(MediumTest):
    def setUp(self):
        fixtures.isolated(self)
        self.enterContext(mock.patch.object(maint, "log_events"))

    def test_manual_before_and_after(self):
        maint.start(9000, "管理员", 100)
        maint.start(8000, "hostmaint", 110, owner="a")
        maint.stop("hostmaint", 120, expected_owner="a")
        self.assertEqual(maint.until(120), 9000)
        with self.assertRaises(config.ConfigError):
            maint.start(10000, "hostmaint", 120, owner="a")
        maint.stop("管理员", 130)
        maint.start(8000, "hostmaint", 140, owner="a")
        with self.assertRaises(config.ConfigError):
            maint.start(7000, "hostmaint", 141, owner="b")
        maint.start(7000, "管理员", 150)
        maint.stop("hostmaint", 160, expected_owner="a")
        self.assertEqual(maint.until(160), 7000)


class Risk(SmallTest):
    def test_pending(self):
        st = {}
        for win, expected in (({}, None), ({"reboot_wu": False}, None),
                              ({"reboot_wu": False, "reboot_cbs": False}, False),
                              ({"reboot_wu": True, "reboot_cbs": False}, True), ({"error": "拒绝"}, None)):
            hostcheck.sample(st, 100, win, {}, None)
            self.assertIs(hostcheck.risk(st, 100)["reboot_pending"], expected)
            self.assertIsNone(hostcheck.risk(st, 1000)["reboot_pending"])

    def test_names(self):
        o = {"target": "maint-001", "kind": "drain"}
        self.assertIn("维护", common.ovr_text(o))
        self.assertIn("维护", common.deadline_name(o))
        self.assertEqual(common.deadline_name({}), "续租截止")


class ActiveProjects(SmallTest):
    def test_pool_and_offline_sources(self):
        host = dict(id="a", pool_id="lab", status=None)
        snap = dict(hosts=[host, dict(id="b", status=fixtures.fake_status(shared_lists=[
            dict(pool="lab", project="shared"), dict(pool="other", project="other"),
            dict(pool="lab", project="empty", empty=True)]))],
            host_active_projects={"a": ["cached"]},
            regs=[dict(host="a", queues=[dict(project="local"), dict(project="sleep", sleeping=True)]),
                  dict(host="pool:lab", queues=[dict(project="registered")]),
                  dict(pool_id="lab", queues=[dict(project="queued")])],
            projects=[dict(id="lane", lanes=[dict(host="pool:lab", unfinished=1)]),
                      dict(id="done", lanes=[dict(host="a", run=1, returned=True)])])
        expected = {"shared", "local", "registered", "queued", "lane"}
        self.assertEqual(health.active_host_projects("a", snap), expected | {"cached"})
        host["status"] = fixtures.fake_status(waiting=[fixtures.waiting_job("job", "live")])
        self.assertEqual(health.active_host_projects("a", snap), expected | {"live"})


class Transitions(SmallTest):
    def setUp(self):
        from labmon import hostmaint
        self.hm = hostmaint
        self.e = dict(id="a", state="executing", started=1000, window_end=1100, holding=True, failures=0,
                      old_boot=900, machine="win", dashboard=True, ticket_id="abc", expires_at=1300, action="install_and_reboot")
        self.r = dict(nonce="abc", phase="completed", old_boot=900, new_boot=1150, finished_at=1200, reboot_required=True, pause_verified=True, pause_until=50000)
        self.w = dict(name="win", boot=1150, win_ok=True, win_sample_at=1220, reboot_pending=False, pause_until=50000)
        self.o = dict(own={"drain": {"until": None}}, fresh=True, clear=True, at=1230, stamp=1230, receipt=self.r,
                      win=self.w, bound=True, covered=True)

    def test_end_and_reboot(self):
        for patch in ({"boot": 900}, {"boot": 901, "boot_source": "uptime"}, {"reboot_pending": None},
                      {"reboot_pending": True}, {"win_sample_at": 999}, {"name": "different"}, {"win_ok": False}):
            e, action = self.hm.step(self.e, dict(self.o, win={**self.w, **patch}), 1250)
            self.assertIsNone(action, patch)
            self.assertNotIn("release", e)
        for patch in ({"bound": False}, {"fresh": False}, {"at": 1100}, {"clear": False}, {"foreign": True},
                      {"receipt": dict(self.r, phase="installing")}, {"receipt": dict(self.r, nonce="stale")}):
            self.assertIsNone(self.hm.step(self.e, {**self.o, **patch}, 1250)[1])
        self.assertEqual(self.hm.step(self.e, self.o, 1250)[0]["release"], "success")
        self.assertNotIn("release", self.e)

    def test_dashboard_timeout(self):
        self.assertEqual(self.hm.DASHBOARD_MAINT_S, 2700)
        self.assertGreater(self.hm.DASHBOARD_MAINT_S, self.hm.WATCHDOG_WAIT_S + 300)
        deadline = self.e["started"] + self.hm.DASHBOARD_MAINT_S
        self.r.update(phase="installing")
        for fresh, error in ((True, "verification_timeout"), (False, "worker_offline")):
            obs = dict(self.o, fresh=fresh)
            e, _ = self.hm.step(self.e, obs, deadline - 1)
            self.assertEqual(e["failures"], 0)
            e, _ = self.hm.step(e, obs, deadline)
            self.assertEqual((e["failures"], e["last_error"]), (1, error))

    def test_window_overrun(self):
        self.r.update(phase="installing")
        e, act = self.hm.step(self.e, self.o, 1250)
        self.assertIsNone(act)
        self.assertIn("超时", self.hm._summary(self.e, e))
        self.assertIsNone(self.hm._summary(e, self.hm.step(e, self.o, 1300)[0]))
        self.assertEqual(e["failures"], 0)

    def test_no_receipt_after_crash(self):
        e = self.e
        for t in (1250, 1300, 1450, 12000):
            e, intent = self.hm.step(e, dict(self.o, receipt={}), t)
            self.assertIsNone(intent)
            self.assertFalse(self.hm._can_finish(e))
            self.assertNotIn("release", e)
        self.assertEqual((e["failures"], e["last_error"]), (1, "receipt_unknown"))
        self.assertEqual(self.hm.step(e, self.o, 12100)[0]["release"], "failed")

    def test_no_reboot(self):
        self.r.update(reboot_required=False)
        self.w.update(boot=900)
        self.assertEqual(self.hm.step(self.e, self.o, 1250)[0]["release"], "success")
        self.r.update(pause_verified=False)
        e = self.hm.step(self.e, self.o, 1250)[0]
        self.assertEqual((e["release"], e["last_error"]), ("failed", "pause_unverified"))

    def test_windows_and_triggers(self):
        import datetime
        t = datetime.datetime(2026, 12, 31, 23, 0).timestamp()
        start, end = self.hm.window("22:00-02:00", t)
        self.assertEqual((start, end), (t - 3600, t + 10800))
        self.assertEqual(self.hm.window("22:00-02:00", t + 7200), (start, end))
        h = dict(maint_dashboard=True, maint_auto=True, maint_before_days=5)
        for days, want in ((6, False), (5, True), (0, True), (-1, True)):
            w = dict(win_ok=True, pause_until=t + days * 86400)
            self.assertEqual(bool(self.hm.trigger(h, w, t)), want)
            self.assertIsNone(self.hm.trigger(dict(h, maint_auto=False), w, t))
            self.assertIsNone(self.hm.trigger(h, dict(w, win_ok=False), t))
        u = dict(list=[dict(id="update", driver=False, sec=True)], at=t)
        w = dict(win_ok=True, updates=u)
        self.assertIsNone(self.hm.trigger(h, w, t))
        h.update(maint_security=True)
        self.assertEqual(self.hm.trigger(h, w, t)[0], "security_update")
        self.assertIsNone(self.hm.trigger(h, w, t + hostcheck.TASK_FRESH_S))
        u["err"] = "读取失败"
        self.assertIsNone(self.hm.trigger(h, w, t))

    def test_watchdog_buffer_and_persistent_echo(self):
        e = dict(self.e, state="watchdog_wait", watchdog_ready_at=1360, window_end=3600, drain_at=500, sample=700)
        self.assertIsNone(self.hm.step(e, self.o, 1359)[1])
        self.assertEqual(self.hm.step(e, self.o, 1360)[1], "issue")
        self.o["own"]["drain"]["until"] = 3600
        self.assertEqual(self.hm.step(e, self.o, 1360)[1], "hold")
        self.assertEqual(self.hm.step(e, self.o, 3600)[0]["release"], "defer")

    def test_count_once_and_breaker(self):
        self.r.update(phase="failed", error="install_failed")
        for n, state in enumerate(("failed", "blocked")):
            e = dict(self.e, failures=n)
            for _ in range(5):
                e, act = self.hm.step(e, self.o, 1500)
                self.assertIsNone(act)
                self.assertEqual((e["state"], e["failures"]), (state, n + 1))
                self.assertIsNone(self.hm._summary(e, e))

    def test_external_gpu_and_sample_quality(self):
        st = fixtures.fake_status(t=990)
        card = dict(uuid="u", i=0)
        st["info"]["gpus"] = [card]
        for change in (dict(room={"unacct": ["u"]}), dict(info={"gpus": [dict(card, unacct_busy=True)]}),
                       dict(info={"gpus": [card], "gpus_stale": True}), dict(gpu_procs_ok=False), {}):
            with self.subTest(change=change):
                sample = dict(st, gpu_procs_ok=True) | change
                if not change:
                    sample.pop("gpu_procs_ok")
                self.assertFalse(self.hm.observe({"id": "h", "status": sample}, {}, 1000)["clear"])
        self.assertTrue(self.hm.observe({"id": "h", "status": dict(st, gpu_procs_ok=True)}, {}, 1000)["clear"])

    def test_unsafe_load(self):
        for extra in (dict(running=[{"name": "gpu", "gpus": [2, 3]}]), dict(running=[{"name": "cpu", "gpus": []}]),
                      dict(running=[{"name": "slot", "kind": "slot"}]), dict(external=[{}]),
                      dict(gpu_procs=[{"owner": "other"}]), dict(gpu_procs=[{}]), dict(t=100)):
            host = {"id": "h", "status": fixtures.fake_status(**{"t": 990, **extra})}
            self.assertFalse(self.hm.observe(host, {}, 1000)["clear"])
        h = {"id": "h", "status": fixtures.fake_status(t=1990, gpu_procs=[{"ka": True}]), "clock_skew": 1000}
        self.assertTrue(self.hm.observe(h, {}, 1000)["clear"])
        self.assertFalse(self.hm.observe(dict(h, stopped="停用"), {}, 1000)["clear"])

    def test_night(self):
        st = {}
        with mock.patch.object(hostcheck, "daytime", return_value=False):
            for t, flag, want in [(100, True, 1), (200, True, 0), (300, False, 0), (400, True, 1)]:
                hostcheck.sample(st, t, {"reboot_wu": flag, "reboot_cbs": False}, {}, None)
                warn = dict(hostcheck.judge(st, t), updates="普通更新")
                self.assertFalse(hostcheck.due(st, warn, t, t + 10))
                self.assertEqual(len(hostcheck.due(st, warn, t)), want)

    def test_deadline(self):
        from labmon.worker.pure import cutoff, cut_block
        c = cutoff([dict(kind="deadline", target=k, at=v) for k, v in (("borrow", 180), ("lease", 300), ("maint-a", 120))])
        self.assertEqual(c, (120, False))
        self.assertFalse(cut_block(60, c, 1))
        self.assertTrue(cut_block(60, c, None))
        self.assertTrue(cut_block(61, c, 1))
