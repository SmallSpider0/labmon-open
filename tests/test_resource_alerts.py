"""资源停放和采集巡检。只消费隔离目录中的合成样本。"""
from unittest import mock

from labmon import hostmaint, overview as O, serve, state, util
from tests import fixtures
from tests.sizes import MediumTest


class ResourceAlertTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self, lan="on", primary=True, reset_overview=True)
        self.base = 1800000000
        self.hosts = [{"id": "node-a", "worker": "auto", "standalone": True, "shared": []}]
        self.secret = "/synthetic/private"
        self.wait = [fixtures.waiting_job("work", "example", why=self.secret)]
        self.gpu = [{"uuid": "GPU-test", "i": 0, "name": "GPU"}]

    def sample(self, dt, *, error=None, stopped=None, usage=(), skew=0, info=None, deliver=True, **fields):
        t = self.base + dt
        entries = []
        for h in self.hosts:
            st = fixtures.fake_status(t=t + skew, host=h["id"], **fields)
            st["info"].update(started=self.base + skew - 600)
            st["info"].update(info or {})
            raw = {"status": st, "clock": t + skew, "worker_alive": True, "stopped": stopped, "usage": usage}
            e = O._host_entry(h, None if error else raw, error, False, None, state.state_dir(), t, pool_map={})
            O._annotate(e, h, [], {}, {}, t)
            entries.append(e)
        groups, self.personal = {}, {}
        O.health(entries, {h["id"]: h for h in self.hosts}, t, fleet_ids=set(), groups=groups, user_groups=self.personal)
        msgs = groups.get("fleet_ops", [])
        self.assertNotIn(self.secret, str([msgs, self.personal]))
        if deliver:
            for msg in msgs:
                if msg.sent:
                    msg.sent(["admin"])
        return msgs

    def test_tmp_gate(self):
        fields = dict(waiting=self.wait, disk_gate={"on": True, "tmp": True, "why": self.secret})
        self.assertFalse(self.sample(0, **fields))
        msg = str(self.sample(600, **fields))
        self.assertIn("本地临时盘", msg)
        self.assertNotIn("工作盘", msg)

    def test_gates_and_gpu(self):
        bad = dict(waiting=self.wait, gate={"on": True}, disk_gate={"on": True, "why": self.secret},
                   info={"gpus_stale": True, "gpus": self.gpu})
        for t in (0, 599):
            self.assertFalse(self.sample(t, **bad))
        first = self.sample(600, **bad)
        self.assertEqual(len(first), 3)
        for title in ("内存闸门", "本地工作盘", "GPU 采样"):
            self.assertIn(title, str(first))
        self.assertFalse(self.sample(3599, **bad))
        urgent = self.sample(3600, **bad)
        self.assertEqual(len(urgent), 3)
        self.assertTrue(all("升级" in m for m in urgent))
        self.assertFalse(self.sample(3800, **bad))
        good = {"gpus": self.gpu}
        self.assertFalse(self.sample(3900, info=good))
        self.assertFalse(self.sample(3900, info=good))
        self.assertFalse(self.sample(4000, error="合成失联"))
        self.assertFalse(self.sample(4100, info=good))
        recovered = self.sample(4200, info=good)
        self.assertEqual(len(recovered), 3)
        self.assertTrue(all(m.only == ("admin",) and "恢复" in m for m in recovered))
        for t in (4300, 8000):
            self.assertFalse(self.sample(t, **bad))

    def test_no_queue_or_gpu_and_interrupted_samples(self):
        bad = dict(gate={"on": True}, disk_gate={"on": True}, info={"gpus_stale": True})
        for t in (0, 600, 3600):
            self.assertFalse(self.sample(t, **bad))
        bad.update(waiting=self.wait)
        self.assertFalse(self.sample(3700, **bad))
        self.assertFalse(self.sample(4200, error="SSH", **bad))
        self.assertFalse(self.sample(4300, **bad))
        self.assertFalse(self.sample(4900, stopped="manual:1", **bad))
        with mock.patch.object(O, "maintenance_hosts", return_value={"node-a"}):
            for t in (5000, 5700):
                self.assertFalse(self.sample(t, **bad))
        self.assertFalse(self.sample(5800, **bad))
        with mock.patch.object(O.LS, "primary", return_value=False):
            self.assertFalse(self.sample(6400, **bad))

    def test_idle_keepalive_and_cpu_work_do_not_alert(self):
        stuck = {"stuck": {"t0": self.base, "n": 3}}
        self.assertFalse(self.sample(1000, keepalive=stuck))
        self.assertFalse(self.sample(1900, keepalive=stuck, waiting=[dict(self.wait[0], gpu_n=0)]))
        self.assertFalse(self.sample(1950, keepalive=stuck, waiting=self.wait))
        self.assertIn("保活", self.sample(2200, keepalive=stuck, waiting=self.wait)[0])

    def test_keepalive_worker_clock_and_private_batch(self):
        self.hosts += [dict(self.hosts[0], id="node-b"), dict(self.hosts[0], id="node-p", owner="owner")]
        bad = dict(waiting=self.wait, keepalive={"stuck": {"t0": self.base + 7200, "n": 3, "why": self.secret}}, skew=7200)
        self.assertFalse(self.sample(299, **bad))
        first = self.sample(300, **bad)
        self.assertEqual(len(first), 1)
        self.assertIn("保活", first[0])
        self.assertIn("2 台", first[0])
        self.assertNotIn("node-p", first[0])
        personal = self.personal["host_lease"]["owner"][0]
        self.assertIn("node-p", personal)
        self.assertNotIn("node-a", personal)
        personal.sent(["owner"])
        self.assertFalse(self.sample(1799, **bad))
        self.assertIn("升级", self.sample(1800, **bad)[0])
        self.assertFalse(self.sample(1900))
        self.assertIn("恢复", self.sample(2000)[0])
        self.assertEqual(self.personal["host_lease"]["owner"][0].only, ("owner",))

    def test_oom_window_baseline_reset_and_recovery(self):
        def sample(dt, n):
            return self.sample(dt, info={"mem": {"oom_kill": n, "failcnt": 900}})

        for dt, n in ((0, 100), (60, 101), (70, 0), (100, 1), (1800, 1), (1901, 2)):
            self.assertFalse(sample(dt, n))
        msg = sample(2000, 3)
        self.assertEqual(len(msg), 1)
        self.assertIn("OOM", msg[0])
        self.assertIn("2 次", msg[0])
        for dt in (2100, 3800, 3901):
            self.assertFalse(sample(dt, 5))
        self.assertIn("恢复", sample(3960, 5)[0])
        self.assertFalse(sample(4000, 7))

    def test_one_oom_multiple_interruptions(self):
        rows = [fixtures.usage_row(n, "demo", self.base, self.base + 60, root=self.secret, rc="137", oom="ram")
                for n in ("a", "b")]
        self.assertFalse(self.sample(60, usage=[rows[0], rows[0], dict(rows[1], proxy=True), dict(rows[1], oom="vram")]))
        msgs = self.sample(120, usage=rows)
        self.assertEqual(len(msgs), 1)
        self.assertIn("2 个任务", msgs[0])
        self.assertFalse(self.sample(180, usage=rows))
        self.assertFalse(self.sample(240))
        self.assertFalse(self.sample(300))
        self.assertFalse(self.sample(1861))
        self.assertIn("恢复", self.sample(1920)[0])
        self.assertNotIn(self.secret, (state.state_dir() / "health.json").read_text())


class CollectionAlertTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self, lan="on", primary=True, reset_overview=True)
        self.base = 1800000000

    def test_disk_error(self):
        def sample(dt, failed=True):
            groups = {}
            with mock.patch.object(O.DK, "update", return_value=({"df": {}}, []),
                                   side_effect=ValueError("/synthetic/private") if failed else None):
                notices = O._notices([], {}, self.base + dt, groups=groups)[0]
            self.assertEqual(notices, groups["fleet_ops"])
            self.assertNotIn("private", str(notices))
            return notices

        self.assertFalse(sample(0))
        self.assertFalse(sample(899))
        with mock.patch.object(O.LS, "primary", return_value=False):
            self.assertFalse(sample(900))
        msg = sample(960)[0]
        self.assertIn("共享盘", msg)
        msg.sent(["admin"])
        self.assertFalse(sample(1020))
        self.assertFalse(sample(1080, False))
        recovery = sample(1140, False)[0]
        self.assertIn("恢复", recovery)
        self.assertEqual(recovery.only, ("admin",))

    def test_disk_offline_and_missing_receipt(self):
        with mock.patch.object(O.DK, "update", return_value=({"error": "/synthetic/private"}, [])) as disk:
            for dt, online in ((0, True), (900, False), (960, True), (1859, True)):
                self.assertFalse(O._notices([], {}, self.base + dt, groups={}, lan_ok=online)[0])
            msg, = O._notices([], {}, self.base + 1860, groups={})[0]
            self.assertNotIn("private", msg)
            disk.return_value = ({"df": {}}, [])
            for dt in (1920, 1980):
                self.assertFalse(O._notices([], {}, self.base + dt, groups={})[0])

    def test_collector_loop_distinguishes_errors_and_success(self):
        overview = serve.Overview([])

        def run(error):
            def once():
                overview.stop = True
                return error

            overview.stop = False
            with mock.patch.object(overview, "once", side_effect=once):
                overview.loop()
            return overview.last_end

        first = run(None)
        failure = run("采集异常")
        self.assertEqual(overview.progress.completed, (first, failure))
        final = run(None)
        self.assertEqual(overview.progress.completed, (final, failure))

    def test_maintenance_with_groups(self):
        with mock.patch.object(hostmaint, "tick", side_effect=ValueError("/synthetic/private")):
            snap = O.collect(use_ssh=False, write_html=False)
        groups = snap["notice_groups"]
        self.assertIn("fleet_ops", groups)
        msg, = groups["service"]
        self.assertIn(msg, snap["notices"])
        self.assertNotIn("private", msg)
        with mock.patch.object(O, "collect", return_value=snap), mock.patch.object(serve, "start_migrate"), \
                mock.patch.object(serve, "notify") as send:
            self.assertIsNone(serve.Overview([]).once())
        send.assert_any_call([msg], cat="service", to=None)

    def test_collectors_stale_cold_start_and_recovery(self):
        with util.freeze_clock(self.base):
            serve.PJ.put_config("demo", 'id = "demo"\ninterval = 120\n[alerts]\nstale_min = 8\n', ops=True)
            project = serve.Project("demo")
            overview, fleet = serve.Overview([project]), serve.Fleet()
        send = self.enterContext(mock.patch.object(serve, "notify"))
        self.enterContext(mock.patch.object(serve.F, "conf", return_value={"servers": [{"id": "sample"}]}))

        def tick(dt):
            send.reset_mock()
            serve.collection_tick(overview, fleet, self.base + dt)
            if send.called:
                send.assert_called_once()
                self.assertEqual(send.call_args.kwargs["cat"], "service")
                msg, = send.call_args.args[0]
                if msg.sent:
                    msg.sent(["admin"])
                return msg

        for dt in (0, 300, 900, 1259):
            overview.progress.finish(self.base + dt, False)
            fleet.progress.finish(self.base + dt, False)
            self.assertIsNone(tick(dt))
        msg = tick(1260)
        self.assertIn("工作台", msg)
        self.assertIn("组内", msg)
        self.assertNotIn("demo", msg)
        self.assertIsNone(tick(1439))
        self.assertIn("项目 demo", tick(1440))
        for item in (project, overview, fleet):
            item.progress.finish(self.base + 1500, True)
        self.assertIsNone(tick(1500))
        self.assertIsNone(tick(1510))
        for item in (project, overview, fleet):
            item.progress.finish(self.base + 1520, False)
            item.progress.finish(self.base + 1530, True)
        self.assertIsNone(tick(1540))
        for item in (project, overview, fleet):
            item.progress.finish(self.base + 1600, True)
        recovered = tick(1600)
        self.assertIn("恢复", recovered)
        self.assertEqual(recovered.only, ("admin",))
        self.assertIsNone(tick(1660))

    def test_standby_offline_and_stopped_collectors(self):
        with util.freeze_clock(self.base):
            overview, fleet = serve.Overview([]), serve.Fleet()
        with mock.patch.object(serve, "notify") as send, mock.patch.object(serve.F, "conf", return_value=None):
            with mock.patch.object(serve.LS, "primary", return_value=False):
                serve.collection_tick(overview, fleet, self.base + 2000)
            with mock.patch.object(serve.L, "check", return_value={"ok": False}):
                serve.collection_tick(overview, fleet, self.base + 3000)
            serve.collection_tick(overview, fleet, self.base + 3060)
            overview.stop = True
            serve.collection_tick(overview, fleet, self.base + 4800)
            send.assert_not_called()
