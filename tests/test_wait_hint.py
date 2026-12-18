"""长排队提示只读取合成快照。"""
from unittest import mock

from labmon import collect, overview, projects, service, wait_hint as H
from tests.fixtures import isolated
from tests.sizes import MediumTest


class WaitHintTest(MediumTest):
    def setUp(self):
        self.tmp = isolated(self)
        self.job = dict(name="train", kind="queue", project="p", gpu_n=2, vram=8, since=1, start=30000)
        self.a = dict(waiting=[self.job], running=[dict(project="other", name="busy", gpus=["x", "y"])],
                      external=[], info={"gpus": [dict(uuid="x", i=0), dict(uuid="y", i=1)]})
        self.b = dict(waiting=[], running=[], external=[], info={"gpus": [
            dict(uuid="a", i=0, total=16384), dict(uuid="b", i=1, total=9216)]})
        self.pm = {}
        self.scope = dict(hosts={"a", "b"}, static_hosts=["a", "b"], borrowed_hosts=[], pools=[])
        self.history = H.History()

    def tick(self, t):
        hosts = [dict(id=k, worker_up=True, status=s) for k, s in (("a", self.a), ("b", self.b))]
        hosts[1].update(getattr(self, "flags", {}))
        self.history, hint = H.observe("p", dict(generated=t, hosts=hosts), self.scope, self.pm, self.history, t)
        return hint

    def sample(self):
        for t in (3000, 3150, 3299):
            self.assertIsNone(self.tick(t))
        return self.tick(3300)

    def test_cooldown(self):
        with mock.patch.object(service, "notify") as notify, mock.patch.object(collect, "alert") as alert:
            self.assertEqual(self.sample(), "提示：a 预计还需等约 7.4 小时；b 已连续空闲 5 分钟（单机可用 2 卡，单卡最大剩 16 GiB）。若环境与数据就绪，可自行评估是否改投。")
            for t in range(3300, 10500, 100):
                self.assertIsNone(self.tick(t))
            self.assertIsNotNone(self.tick(10500))
            notify.assert_not_called()
            alert.assert_not_called()

    def test_maintenance_finished(self):
        from labmon import hostmaint
        for stage in ("scheduled", "draining", "foreign", "idle"):
            with self.subTest(stage=stage):
                self.history = H.History()
                self.flags = dict(maintenance=hostmaint.view("b", 3000, entry=dict(state=stage)))
                self.assertEqual(self.sample() is not None, stage == "idle")

    def test_ineligible(self):
        for change in (dict(start=10200), dict(gpu_n=3), dict(vram=9), dict(kind="slot"),
                       dict(project="other"), dict(held="pause"), dict(dep="wait")):
            with self.subTest(change=change), mock.patch.dict(self.job, change):
                self.assertIsNone(self.sample())
        for self.flags in (dict(worker_up=False), dict(maintenance=True), dict(lan_off=True)):
            self.assertIsNone(self.sample())
        self.flags = {}
        self.b["overrides"] = [dict(kind="drain")]
        self.assertIsNone(self.sample())

    def test_vram_margin_per_card(self):
        for total in (8192, 9215, 9216):
            with self.subTest(total=total):
                self.history = H.History()
                self.b["info"]["gpus"][1]["total"] = total
                self.assertEqual(self.sample() is not None, total == 9216)

    def test_borrowed_source_and_alternative(self):
        for borrowed in ("a", "b"):
            with self.subTest(borrowed=borrowed), mock.patch.object(projects, "compute", return_value=["a", "b"]):
                cfg = [dict(id=k, worker="auto", borrow={"for": ["p"]} if k == borrowed else None) for k in ("a", "b")]
                self.scope = projects.compute_scope("p", hosts=cfg, pool_map={})
                self.assertEqual(self.scope["borrowed_hosts"], [borrowed])
                self.history = H.History()
                self.assertIsNotNone(self.sample())

    def test_running_list_identity(self):
        self.job.update(root="/data/p", queue="jobs/train.txt")
        running = dict(self.job, queue="jobs/other.txt")
        self.a["running"].append(running)
        self.assertIsNotNone(self.sample())
        running["queue"] = "/data/p/jobs/./train.txt"
        self.history = H.History()
        self.assertIsNone(self.sample())

    def test_no_eta(self):
        self.job.update(start=None, since=1500)
        self.assertIsNone(self.sample())
        self.assertIsNotNone(self.tick(3301))
        self.a["running"] = []
        self.history.sent.clear()
        self.assertIsNone(self.tick(3400))

    def test_reset(self):
        for t in (3000, 3150):
            self.assertIsNone(self.tick(t))
        self.b["room"] = {"gpus": {"b": 4096}}
        self.assertIsNone(self.tick(3200))
        self.b.pop("room")
        self.assertIsNone(self.tick(3300))
        self.a["running"] = [self.job]
        self.assertIsNone(self.tick(3400))
        self.assertFalse(self.history.idle)

    def test_scope_and_pool(self):
        cfg = [dict(id=k, worker="auto") for k in ("a", "b")]
        self.pm = {"blue": dict(id="blue", hosts=["b"], active_hosts=["b"], exclusive=True, members=["*"], host_id="pool:blue")}
        self.b["shared_pools"] = ["blue"]
        with mock.patch.object(projects, "compute", return_value=["a"]):
            self.scope = projects.compute_scope("p", hosts=cfg, pool_map=self.pm)
            self.assertIsNone(self.sample())
        with mock.patch.object(projects, "compute", return_value=["a", "pool:blue"]):
            self.scope = projects.compute_scope("p", hosts=cfg, pool_map=self.pm)
            self.assertIn("pool:blue", self.sample())

    def test_unknown_memory_and_stale_snapshot(self):
        self.b["info"]["gpus"][1].pop("total")
        self.assertIsNone(self.sample())
        self.job.update(vram=0, est={"vram": 20})
        self.assertIsNotNone(self.sample())
        self.history.sent.clear()
        self.assertIsNone(self.tick(3800))

    def test_pool_never_combines_hosts(self):
        self.scope.update(hosts={"a", "b", "c"}, static_hosts=["a"], pools=["blue"], pool_hosts=["b", "c"])
        self.pm = {"blue": {"active_hosts": ["b", "c"]}}
        self.b.update(shared_pools=["blue"], running=[dict(project="other", name="busy", gpus=["a"])])
        for t in (3000, 3150, 3300):
            hosts = [dict(id=k, worker_up=True, status=s) for k, s in (("a", self.a), ("b", self.b), ("c", self.b))]
            self.history, hint = H.observe("p", dict(generated=t, hosts=hosts), self.scope, self.pm, self.history, t)
            self.assertIsNone(hint)

    def test_worker_snapshot(self):
        cfg = dict(id="b", worker="auto")
        raw = dict(status=dict(self.b, t=3000), clock=3000)
        e = overview._host_entry(cfg, raw, None, False, None, self.tmp, 3000, pool_map={})
        overview._annotate(e, cfg, [], {}, {}, 3000)
        self.assertEqual(H._capacities("p", {"b": e}, self.scope, {}, 3000)["b", "b"], (2, [16384, 9216]))

    def test_wait_response_without_socket(self):
        from labmon import serve, users
        who = users.Ident("user", "user", frozenset(), "token", "test")
        self.scope.update(static_hosts=["a"], borrowed_hosts=["b"])
        handler = mock.Mock(headers={})
        handler._client_version.return_value = (None, None)
        handler._board_urls_info.return_value = dict(lan="", public="", public_exact=False)
        result = dict(new={}, jobs=[], watch=None, done=False)
        cfg = [dict(id=k, worker="auto") for k in ("a", "b")]
        snap = dict(hosts=[dict(id="a", worker_up=True, status=self.a), dict(id="b", worker_up=True, status=self.b)])
        with mock.patch.dict(H._history, {}, clear=True), mock.patch.object(H.state, "snapshot", return_value=snap), \
             mock.patch.object(H.config, "active_hosts", return_value=cfg), mock.patch.object(H.config, "pools", return_value={}), \
             mock.patch.object(projects, "compute_scope", return_value=self.scope), mock.patch.object(serve.WT, "wait", return_value=result), \
             mock.patch.object(serve.A, "announcement_fields", return_value={}), mock.patch.object(service, "notify") as notify, \
             mock.patch.object(collect, "alert") as alert:
            now = H.util.now()
            snap["generated"] = now
            with mock.patch.object(H.users, "can_host_project", side_effect=lambda who, h, pid: h["id"] != "b"), \
                 mock.patch.dict(self.scope):
                self.assertIsNone(H.poll("p", who))
                self.assertFalse(H._history["p"].idle)
            self.job["start"] = now + 10000
            for age in (300, 150, 0):
                snap["generated"] = now - age
                with H.util.freeze_clock(now - age):
                    serve.Handler._api_wait(handler, "wait", {"project": "p"}, who)
                response = handler._json.call_args.args[1]
                self.assertEqual(response["new"], {})
                self.assertEqual("alt_hint" in response, age == 0)
            notify.assert_not_called()
            alert.assert_not_called()
