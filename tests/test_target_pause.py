"""管理员目标暂停。真实路由、配置、下发与 worker 时钟，全程离线且不监听端口。"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from labmon import __main__ as cli, api, caps, config, lease, overview, pool, projects, serve, state, users
from tests import fixtures
from tests.sizes import SmallTest
from tests.worker.helpers import gpu_info


class TargetPauseTest(SmallTest):
    def setUp(self):
        d = fixtures.isolated(self, reset_overview=True, fake_gpus="")
        self.hs = fixtures.Hosts(d)
        self.addCleanup(self.hs.close)
        self.now = int(self.hs.now())
        self.hs.freeze(self.now)
        self.m = self.hs.m
        self.headers = {"Authorization": "Bearer " + fixtures.make_token()}
        self.admin = users.check(self.headers, "admin")
        self.member = {"Authorization": "Bearer " + fixtures.make_token("alice", "user", ("project",))}
        self.user = users.check(self.member, "project")
        fixtures.touch_changed(config.hosts_file(), "".join(
            f'[[hosts]]\nid = "{hid}"\nssh = "demo@192.0.2.{i}"\nshare_host = true\n'
            for i, hid in enumerate(("h1", "h2", "solo"), 1)
        ) + 'standalone = true\nusers = ["*"]\n[pools.lab]\nhosts = ["h1", "h2"]\nmembers = ["alice"]\n')
        self.hosts = {h["id"]: h for h in config.active_hosts()}

    def post(self, target, action="pause", *, headers=None, entry="lan", **fields):
        """只替代套接字读写，不替代鉴权、路由或业务处理。"""
        h = object.__new__(serve.Handler)
        h.command, h.headers = "POST", headers or self.headers
        h.server = SimpleNamespace(entry=entry, board=SimpleNamespace(min_client_commit=None, overview=mock.Mock()))
        h._body = lambda: dict(fields, target=target)
        h._json = mock.Mock()
        act = "override/target-" + action
        who = h._allow("/api/" + act)
        if who:
            with mock.patch.object(serve, "log"):
                h._api(act, who)
        return h._json.call_args.args

    def worker(self, hid):
        sw, pm, fcfg, _ = overview._build_sched_ctx([], self.hs.now())
        _, put = overview._to_worker([], self.hs.now(), sw, pool_map=pm, fcfg=fcfg)
        self.hs.sched(hid, put(self.hosts[hid])["sched.json"])
        w = self.hs.worker(hid)
        w.gp_ok = True
        w.info = gpu_info(hid, 1)
        w.ovr = w.load_overrides()
        return w

    def slot(self, w, pid):
        now = self.hs.now()
        r = self.m.new_req("slot", "slot:1", pid, "job", id="1", pid=1, ngpu=0, t=now, est_min=1)
        return w.prep(r, now, {})

    def test_pool_and_host_intersection_expiry_and_manual_resume(self):
        end = self.now + 305
        self.assertEqual(self.post("pool", until=end, reason="巡检")[0], 200)
        for hid in ("h1", "h2"):
            w = self.worker(hid)
            self.assertEqual(self.slot(w, "cold")["held"][0], "pool_pause")
            self.assertIn("算力池已由管理员暂停放行至 ", self.slot(w, "new")["held"][1])
        self.assertIsNone(self.slot(self.worker("solo"), "new")["held"])
        self.assertEqual(self.post("h1")[0], 200)
        self.assertEqual(self.post("solo", until=end)[0], 200)
        self.assertEqual(self.slot(self.worker("solo"), "new")["held"][0], "pool_pause")
        self.assertEqual(self.post("solo", "resume")[0], 200)
        self.assertIsNone(self.slot(self.worker("solo"), "new")["held"])
        self.hs.advance(305)
        self.assertFalse(w.load_overrides())
        self.assertEqual(len(config.expire_sched(end)), 1)
        self.assertEqual(set(config.pause_by()), {"target:h1"})
        self.assertIsNone(self.slot(self.worker("h2"), "new")["held"])
        self.assertIn("主机已由管理员暂停放行", self.slot(self.worker("h1"), "new")["held"][1])
        self.assertEqual(self.post("h1", "resume")[0], 200)
        self.assertNotIn("target_pause", config.sched())
        self.assertFalse(config.pause_by())

    def test_permissions_and_invalid_inputs(self):
        self.assertEqual(self.post("pool:lab", reason="维护")[0], 200)
        saved = config.hosts_file().read_bytes()
        for action in ("pause", "resume"):
            self.assertEqual(self.post("pool:lab", action, headers=self.member)[0], 403)
            self.assertEqual(self.post("solo", action, headers=self.member)[0], 403)
            self.assertEqual(self.post("h1", action, entry="public")[0], 404)
            with self.assertRaises(users.Denied) as denied:
                api.target_override(self.user, "h1", action == "pause", None, [], "")
            self.assertEqual(denied.exception.code, 403)
        for bad in (dict(until=1), dict(until=1e30), dict(until=float("nan")), dict(allow_projects=["missing"]),
                    dict(allow_projects="wrong"), dict(now=True), dict(reason=["oops"])):
            self.assertEqual(self.post("pool:lab", **bad)[0], 400)
        self.assertEqual(self.post("unknown")[0], 400)
        self.assertEqual(self.post("pool:lab", "resume", reason="")[0], 400)
        lease.set_marker(False, "隔离备用")
        with self.assertRaises(config.ConfigError):
            api.target_override(self.admin, "pool:lab", False, None, [], "")
        self.assertEqual(config.hosts_file().read_bytes(), saved)

    def test_allowlist_projection_and_project_pause(self):
        projects.put_config("mine", 'id = "mine"\n', owner="alice")
        projects.put_config("hidden-demo", 'id = "hidden-demo"\n', owner="boss")
        self.assertEqual(self.post("pool:lab", reason="巡检 } #", allow_projects=["hidden-demo"])[0], 200)
        self.assertEqual(self.post("pool:lab", reason="巡检", allow_projects=["hidden-demo", "mine"])[0], 200)
        w = self.worker("h1")
        self.assertIsNone(self.slot(w, "mine")["held"])
        self.assertIsNone(self.slot(w, "hidden-demo")["held"])
        self.assertTrue(self.slot(w, "new")["held"])
        config.set_sched_ovr("pause", "mine", True, by="alice")
        self.assertEqual(self.slot(self.worker("h2"), "mine")["held"][0], "pause")
        config.set_sched_ovr("pause", "mine", False)
        self.assertEqual(self.post("h1")[0], 200)
        self.assertTrue(self.slot(self.worker("h1"), "mine")["held"])
        self.assertIsNone(self.slot(self.worker("h2"), "mine")["held"])
        self.assertEqual(self.post("h1", "resume")[0], 200)
        st = fixtures.fake_status(overrides=w.ovr, t=self.now, host="h1")
        e = fixtures.host_entry(self.hosts["h1"], st, now=self.now, pool_map=config.pools())
        self.assertEqual(caps.caps_of_entry(e), caps.host_caps(self.hosts["h1"]))
        raw = {"status": st, "events": [], "usage": [], "host_time": self.now}
        gathered = ({"h1": self.hosts["h1"]}, {}, {"ok": True, "since": None}, {"h1": (raw, None)})
        with mock.patch.object(overview, "_gather_hosts", return_value=gathered):
            snap = overview.collect([], use_ssh=False, write_html=False)
        state.save_json(projects.out_dir("mine") / "snapshot.json", {"hosts": [{"id": "pool:lab", "pool": True, "ok": True}]})
        for lite in (False, True):
            view = users.view(self.user, snap, lite=lite)
            self.assertNotIn("hidden-demo", json.dumps(view))
            result = api.status("mine", view, now=self.now, viewer="alice")
            self.assertNotIn("hidden-demo", json.dumps(result))
            self.assertEqual(result["data"]["target_pause"], view["target_pause"])
            self.assertIn("本项目在放行名单中", result["out"])
            for rule in (view["target_pause"]["pool:lab"], view["hosts"][0]["status"]["overrides"][0]):
                self.assertTrue(rule["allowed_for_me"])
                self.assertEqual(rule["allow_projects"], ["mine"])
                self.assertEqual(rule["reason"], "巡检")
                self.assertIsNone(rule["by"])
        self.assertEqual(users.view(self.admin, snap)["target_pause"]["pool:lab"]["by"], "boss")
        self.assertIn("hidden-demo", w.ovr[0]["allow_projects"])

    def test_renew_deadline_slot_and_shared_queue(self):
        at, end = self.now + 10, self.now + 7200
        sw, pm, fcfg, _ = overview._build_sched_ctx([], self.now)
        snap = {"hosts": [{"id": "h1", "renew": {"forecast_window": [at, end]}}]}
        _, put = overview._to_worker([], self.now, sw, snap, pool_map=pm, fcfg=fcfg)
        w = self.worker("h1")
        self.hs.sched("h1", put(self.hosts["h1"])["sched.json"])
        w.ovr = [{"kind": "deadline", "at": at, "until": end + 43200}]
        r = self.slot(w, "cold")
        self.assertEqual(r["held"][0], "deadline")
        w.forecast([], [r], {}, self.now, w.policy())
        self.assertEqual(w.starts[(r["key"], r["name"])], end)
        self.hs.share("pool:lab", "cold", ["row1|true # gpus=1 est_min=1", "row2|true # gpus=1 est_min=1"])
        queues = w.registry()
        _, reqs = w.requests(queues, False)
        w.queue_durs(queues)
        w.dep_state(queues, self.now, reqs)
        for req in reqs:
            w.prep(req, self.now, {})
        w.forecast(queues, reqs, {}, self.now, w.policy())
        lane = w.plan["lanes"][0]
        self.assertFalse(lane.get("stuck"))
        self.assertEqual(lane["jobs"][0]["t0"], end)
        self.assertNotIn("host_cut", [r["k"] for r in lane.get("eta_reasons", [])])
        self.assertEqual(w.override_hit(reqs[0])[0], "deadline")
        reqs[0]["why"] = reqs[0]["held"][1]
        w.write_status(queues, reqs, {}, w.policy(), {}, self.now)
        st = json.loads(Path(w.p.status).read_text(encoding="utf-8"))
        entry = fixtures.host_entry(self.hosts["h1"], st, now=self.now, pool_map=config.pools())
        overview._annotate(entry, self.hosts["h1"], [], {}, {}, self.now)
        entry.update(snap["hosts"][0])
        overview.strip_renew_stuck([entry])
        items = pool.pool_queue_all("lab", config.pools()["lab"], {"hosts": [entry], "generated": self.now})
        self.assertEqual(len(items), 2)
        for item in items:
            self.assertNotEqual(item["state"], "lease")
            self.assertGreaterEqual(item["start"], end)

    def test_forecast_slot_and_shared_queue(self):
        end = self.now + 301
        self.assertEqual(self.post("pool:lab", until=end)[0], 200)
        self.assertEqual(self.post("h1", until=end + 100)[0], 200)
        w = self.worker("h1")
        r = self.slot(w, "cold")
        w.forecast([], [r], {}, self.now, w.policy())
        self.assertEqual(w.starts[(r["key"], r["name"])], end + 100)
        self.hs.share("pool:lab", "cold", ["test1|true # gpus=1 est_min=1", "test2|true # gpus=1 est_min=1"])
        queues = w.registry()
        _, reqs = w.requests(queues, False)
        w.queue_durs(queues)
        w.dep_state(queues, self.now, reqs)
        for req in reqs:
            w.prep(req, self.now, {})
        self.assertEqual(reqs[0]["held"][0], "pool_pause")
        self.assertEqual(w.todo[0]["held"], "pool_pause")
        with mock.patch.object(self.m.forecast, "backlog_sched", wraps=self.m.backlog_sched) as solve:
            w.forecast(queues, reqs, {}, self.now, w.policy())
        self.assertEqual(w.plan["lanes"][0]["jobs"][0]["t0"], end + 100)
        reqs[0]["why"] = reqs[0]["held"][1]
        w.write_status(queues, reqs, {}, w.policy(), {}, self.now)
        st = json.loads(Path(w.p.status).read_text(encoding="utf-8"))
        entry = fixtures.host_entry(self.hosts["h1"], st, now=self.now, pool_map=config.pools())
        overview._annotate(entry, self.hosts["h1"], [], {}, {}, self.now)
        items = pool.pool_queue_all("lab", config.pools()["lab"], {"hosts": [entry], "generated": self.now})
        self.assertEqual(len(items), 2)
        for item in items:
            self.assertIn("主机已由管理员暂停放行至 ", item["why"])
            self.assertGreaterEqual(item["start"], end + 100)
        lists, views = solve.call_args.kwargs["lists"], solve.call_args.kwargs["views"]
        peer = self.worker("h2")
        views["h2"] = self.m.shared_room(peer.snapshot({}), [], self.now)
        lists[0]["hosts"].append("h2")
        rows, _ = self.m.backlog_sched(self.now, lists, views)
        self.assertEqual((rows[0]["host"], rows[0]["t0"]), ("h2", end))
        self.post("pool:lab", "resume")
        views["h2"] = self.m.shared_room(self.worker("h2").snapshot({}), [], self.now)
        rows, _ = self.m.backlog_sched(self.now, lists, views)
        self.assertEqual(rows[0]["t0"], self.now)

    def test_indefinite_admission_and_status(self):
        self.assertEqual(self.post("pool:lab", reason="巡检")[0], 200)
        w = self.worker("h1")
        with mock.patch.object(w, "stop_job") as stop:
            w.running["old"] = {"project": "cold", "name": "old"}
            w.load_overrides()
            stop.assert_not_called()
            w.running.clear()
        r = self.slot(w, "cold")
        s = w.snapshot({})
        got, why, _ = self.m.place(w.as_job(r), s, self.now)
        self.assertIsNone(got)
        self.assertEqual(s["code"], "pool_pause")
        with mock.patch.object(w, "keepalive") as keep, mock.patch.object(self.m.measure, "query_gpus", return_value=[]):
            w.gpu_state([dict(r, ngpu=1)], self.now)
            keep.assert_called_once_with(False)
        self.assertEqual(why, r["held"][1])
        r["why"] = why
        w.forecast([], [r], {}, self.now, w.policy())
        self.assertNotIn((r["key"], r["name"]), w.starts)
        w.write_status([], [r], {}, w.policy(), {}, self.now)
        st = json.loads(Path(w.p.status).read_text(encoding="utf-8"))
        self.assertEqual(st["overrides"], w.ovr)
        self.assertEqual(st["waiting"][0]["held"], "pool_pause")
        self.assertIn("算力池已由管理员暂停放行", st["waiting"][0]["why"])

    def test_claim_only_and_private_reason(self):
        projects.put_config("hidden-demo", 'id = "hidden-demo"\n', owner="boss")
        self.assertEqual(self.post("pool:lab", reason="等待 hidden-demo", allow_projects=["hidden-demo"])[0], 200)
        sh = config.sched()
        overview._worker_pauses(sh, "solo", [{"pool": "lab"}], {"mine"})
        self.assertNotIn("hidden-demo", json.dumps(sh))
        self.hs.sched("solo", sh)
        w = self.hs.worker("solo")
        w.ovr = w.load_overrides()
        self.assertEqual(w.ovr[0]["claim_only"], "lab")
        self.assertEqual(w.override_hit({"project": "mine", "q": {"shared": "lab"}})[0], "pool_pause")
        self.assertIsNone(w.override_hit({"project": "mine", "q": {"shared": "elsewhere"}}))
        self.assertIsNone(w.override_hit({"project": "mine"}))
        rule = users._clean_overrides(self.worker("h2").ovr, {"mine"}, {"lab"})[0]
        self.assertFalse(rule["allowed_for_me"])
        self.assertNotIn("hidden-demo", json.dumps(rule))
        self.assertFalse(users._clean_overrides(w.ovr, {"mine"}, set()))

    def test_no_false_stuck_for_indefinite_pause(self):
        from tests.test_paused_stuck import PAUSED_WHY, _host, _lane
        projects.put_config("mine", 'id = "mine"\n', owner="alice")
        self.post("pool:lab", allow_projects=["mine"])
        lanes = [_lane(p, "jobs/q", PAUSED_WHY, shared="lab") for p in ("cold", "mine")]
        hosts = [_host(h, pool_id="lab", lanes=lanes, overrides=self.worker(h).ovr) for h in ("h1", "h2")]
        clean, _ = overview.strip_paused_stuck(hosts)
        self.assertIsNone(clean[0]["status"]["plan"]["lanes"][0]["stuck"])
        self.assertEqual(clean[0]["status"]["plan"]["lanes"][1]["stuck"], PAUSED_WHY)
        hosts[1]["status"]["overrides"] = []
        self.assertEqual(overview.strip_paused_stuck(hosts)[0], hosts)

    def test_membership_changes_and_new_projects(self):
        config.save_pool("lab", hosts=["h1"], snap={})
        self.assertEqual(self.post("pool:lab")[0], 200)
        self.assertIsNone(self.slot(self.worker("h2"), "cold")["held"])
        projects.put_config("new", 'id = "new"\n', owner="alice")
        config.save_pool("lab", hosts=["h2"], snap={})
        self.assertEqual(self.slot(self.worker("h2"), "new")["held"][0], "pool_pause")
        self.assertIsNone(self.slot(self.worker("h1"), "new")["held"])

    def test_delete_and_same_name_project(self):
        self.post("solo")
        self.post("pool:lab")
        config.set_sched_ovr("pause", "solo", True, by="alice")
        config.set_sched_ovr("pause", "solo", False)
        self.assertEqual(config.pause_by()["target:solo"], "boss")
        self.assertEqual(self.slot(self.worker("solo"), "solo")["held"][0], "pool_pause")
        config.remove_host("solo", "移除独立机")
        self.assertEqual(set(config.sched()["target_pause"]), {"pool:lab"})
        config.remove_pool("lab", snap={})
        self.assertNotIn("target_pause", config.sched())
        self.assertFalse(config.pause_by())

    def test_cli(self):
        with mock.patch.object(cli.client, "run", return_value=0) as run:
            cli.main(["pool", "pause", "pool:lab", "--allow", "x,y", "--minutes", "5", "--reason", "巡检"])
            self.assertEqual(run.call_args.args[:2], ("POST", "/api/override/target-pause"))
            self.assertEqual(run.call_args.args[2]["allow_projects"], ["x", "y"])
            self.assertTrue(run.call_args.kwargs["admin"])
            cli.main(["pool", "pause", "solo", "--until", str(self.now + 720)])
            self.assertEqual(run.call_args.args[2]["until"], self.now + 720)
            cli.main(["pool", "resume", "solo"])
            self.assertEqual(run.call_args.args, ("POST", "/api/override/target-resume", {"target": "solo"}))
            cli.main(["pause", "mine"])
            self.assertEqual(run.call_args.args[1], "/api/override/pause")
