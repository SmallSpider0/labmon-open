"""权限投影与对象写守卫。内存 HTTP 请求经过真实路由、登记与缓存。"""
import json
import threading
import time
import tomllib
from types import SimpleNamespace
from unittest import mock

from labmon import colabpool as CP, config, overview, pool, projects, projsync, records, serve, state, users
from tests import fixtures
from tests.sizes import MediumTest


class AuthScopeTest(MediumTest):
    def setUp(self):
        self.tmp = fixtures.isolated(self, lan="off", primary=True)
        self.admin = fixtures.make_token("ops", "admin", ("admin", "deploy", "project", "read"))
        self.member = fixtures.make_token("reader", "user", ("project", "read"))
        self.maker = fixtures.make_token("maker", "user", ("project", "read"))
        config.hosts_file().write_text(
            '[[hosts]]\nid = "public"\nssh = "public.example"\nusers = ["reader"]\n'
            '[[hosts]]\nid = "private"\nstandalone = true\nowner = "maker"\nshare = "private"\nssh = "private.example"\n'
            '[pools.team]\nowner = "maker"\nhosts = ["public"]\nmembers = ["maker"]\n')
        self.now = time.time()
        for pid, owner in (("daily", "ops"), ("hidden", "maker"), ("lab", None)):
            projects.put_config(pid, f'id = "{pid}"\n', owner=owner)
        CP.ensure_pool("maker")
        self.project = serve.Project("hidden")
        self.board = SimpleNamespace(projects={"hidden": self.project}, shutdown_ev=threading.Event(),
                                     min_client_commit=None, ephemeral_urls=[], secure=False, sync=self.project.wake.set)
        hosts = [overview._host_entry(h, None, "离线", True, None, state.state_dir(), self.now)
                 for h in config.user_hosts()]
        self.snap = dict(hosts=hosts, generated=self.now, projects=[{"id": p} for p in projects.registered()],
                         pool={"pools": [{"id": "team", "queue": {"items": []}}]})
        state.save_json(state.state_dir() / "snapshot.json", self.snap)

    def request(self, path, token=None, body=None, code=200, method=None):
        status, _, raw = fixtures.memory_request(path, token or self.admin, body=body, board=self.board, method=method)
        self.assertEqual(status, code, (path, raw[:300]))
        return json.loads(raw)

    def test_overview_and_index_cache(self):
        for suffix in ("", "?scope=all", "?scope=default", "?scope=all"):
            full = suffix == "?scope=all"
            data = self.request("/overview.json" + suffix)
            self.assertEqual(data["scope"], "all" if full else "default")
            index = self.request("/api/projects" + suffix)["data"]
            for rows in (data["projects"], index):
                self.assertEqual({p["id"] for p in rows}, {"daily", "lab"} | ({"hidden"} if full else set()))
            for view in (data, self.request("/api/hosts" + suffix)):
                self.assertEqual("private" in [h["id"] for h in view["hosts"]], full)
                self.assertEqual("colab:maker" in [p["pool_id"] for p in view.get("colab_pools", [])], full)
            self.assertEqual(bool((data.get("pool") or {}).get("pools")), full)
            if full:
                for row in [next(p for p in index if p["id"] == "hidden"), data["pool"]["pools"][0],
                            next(h for h in data["hosts"] if h["id"] == "private")]:
                    self.assertEqual((row["owner"], row["readonly"], row["can_manage"]), ("maker", True, False))
                self.assertTrue(all(p["can_manage"] for p in index if p["id"] != "hidden"))

    def _timeline(self, hid):
        from tests.pages.snapshots import timeline_history
        raw = timeline_history(self.now, "hidden")
        raw["usage"][0]["queue"] = "token=demo-value"
        raw["usage"].append(dict(raw["usage"][1], project="daily", name="outside"))
        cfg = next(h for h in config.user_hosts() if h["id"] == hid)
        host = overview._host_entry(cfg, raw, None, False, None, state.state_dir(), self.now)
        overview._annotate(host, cfg, self.snap["projects"], {}, {}, self.now)
        self.assertTrue(host["worker_slow"])
        self.snap["hosts"] = [host]
        self.snap["occ"] = overview.occupancy([host], [], self.now - overview.KEEP_S, now=self.now)
        state.save_json(state.state_dir() / "snapshot.json", self.snap)

    def test_project_history_scope_and_window(self):
        self._timeline("private")
        path = "/api/overview/occ.json?project=hidden"
        self.assertNotIn("private", self.request("/api/overview/occ.json?days=30")["occ"])
        for suffix in ("", "&scope=all"):
            data = self.request(path + "&days=99" + suffix)
            self.assertEqual((data["days"], data["readonly"], data["can_manage"]), (30, True, False))
            self.assertNotIn("demo-value", str(data))
            rows = data["occ"]["private"]
            self.assertEqual({r["n"] for r in rows}, {"old-30", "old-12", "old-3", "active"})
            self.assertTrue(all(r["p"] == "hidden" and r["g"] == [0] for r in rows))
            self.request(path + "&days=99" + suffix, self.member, code=403)
        own = self.request(path + "&days=12", self.maker)
        self.assertFalse(own["readonly"])
        by_name = {r["n"]: r for r in own["occ"]["private"]}
        self.assertEqual(set(by_name), {"old-12", "old-3", "active"})
        old = by_name["old-12"]
        self.assertEqual((old["root"], old["queue"], old["lane"], old["st"]), ("/tmp/demo", "old.txt", None, "done"))
        run = by_name["active"]
        self.assertEqual((run["t1"], run["stale_at"], run["st"]), (self.now, self.now - 3600, "run"))
        self.assertEqual([r["n"] for r in self.request(path)["occ"]["private"]], ["old-3", "active"])
        self.request(path + "&plan_only=1", code=400)
        self.request("/api/overview/occ.json?project=missing", code=404)

    def test_stale_status_with_clock_skew(self):
        from tests.pages.snapshots import timeline_history
        st = timeline_history(self.now)["status"]
        st["t"] += 90
        job = st["running"][0]
        job.update(t0=job["t0"] + 90, est_min=240)
        host = dict(id="public", status=st, clock_skew=90)
        row, = overview.occupancy([host], [], self.now, now=self.now)["public"]
        self.assertEqual((row["stale_at"], row["t1"]), (self.now - 3600, self.now + 3600))
        st["t"] = self.now + 90
        row, = overview.occupancy([host], [], self.now, now=self.now)["public"]
        self.assertNotIn("stale_at", row)

    def test_overview_history_and_stale_projection(self):
        self._timeline("public")
        path = "/api/overview/occ.json"
        for query, count in (("", 2), ("?days=30", 5)):
            data = self.request(path + query, self.member)
            rows = data["occ"]["public"]
            self.assertEqual(len(rows), count)
            self.assertTrue(all(r["other"] and r["p"] is None and "root" not in r for r in rows))
            run, = [r for r in rows if r["st"] == "run"]
            self.assertEqual((run["t1"], run["stale_at"]), (self.now, self.now - 3600))
        path += "?days=30&project=daily"
        self.assertEqual([r["n"] for r in self.request(path)["occ"]["public"]], ["outside"])
        overview._keep_usage(state.state_dir(), "public", [dict(name="extra", project="daily", rc="0",
                             t0=self.now - 900000, t1=self.now - 899000)], self.now, {})
        self.assertEqual({r["n"] for r in self.request(path)["occ"]["public"]}, {"outside", "extra"})

    def test_project_read_and_records(self):
        state.save_json(self.project.out / "snapshot.json", dict(
            id="hidden", generated=self.now, hosts=[{"id": "private"}, {"id": "colab:maker", "colab_pool": "colab:maker"}],
            lanes=[{"id": h, "host": h} for h in ("private", "colab:maker")], jobs=[],
            error="Bearer demo-value", nested={"api_token": "demo-value", "webhook": "demo-value"}))
        records.log_events([dict(kind="interrupt", project="hidden", host="private", msg="task-one token=demo-value"),
                            dict(kind="done", project="daily", host="public", msg="task-two")], t=self.now)
        page = self.request("/p/hidden/snapshot.json")
        self.assertEqual({ln["host"] for ln in page["lanes"]}, {"private", "colab:maker"})
        self.assertEqual((page["owner"], page["readonly"], page["can_manage"]), ("maker", True, False))
        self.assertNotIn("demo-value", str(page))
        timeline = self.request("/p/hidden/events.json")
        self.assertIn("task-one", str(timeline))
        self.assertNotIn("demo-value", str(timeline))
        for query in ("", "scope=all", "project=hidden", "host=private", "scope=default"):
            data = self.request("/records.json?cats=1&" + query)
            self.assertEqual("task-one" in str(data), query not in ("", "scope=default"))
            self.assertEqual("task-two" in str(data), query in ("", "scope=default", "scope=all"))
            self.assertNotIn("demo-value", str(data))

    def test_member_cannot_expand(self):
        for path in ("/overview.json", "/api/hosts", "/api/projects", "/api/colab/pools"):
            data = self.request(path + "?scope=all", self.member)
            for hidden in ("hidden", "colab:maker", '"team"', '"id": "private"'):
                self.assertNotIn(hidden, json.dumps(data))
        for path in ("/p/hidden/snapshot.json", "/p/hidden/events.json", "/api/queue/ls?project=hidden",
                     "/api/colab/pools/colab:maker"):
            self.request(path + ("&" if "?" in path else "?") + "scope=all", self.member, code=403)

        self.request("/api/host/private/series.json?scope=all", self.member, code=404)

    def test_private_queue_read_only(self):
        actor = users.Ident("maker", "user", frozenset({"read", "project"}), "token", "")
        CP.queue_new(actor, "hidden", "colab:maker", "jobs.txt")
        CP.queue_add(actor, "hidden", "colab:maker", "jobs.txt", ["queued | echo sample-task"])
        path = "/api/queue/ls?project=hidden&host=colab:maker"
        self.request(path + "&scope=all", self.member, code=403)
        self.assertIn("queued", str(self.request(path)))
        self.request("/api/queue/add?scope=all", body=dict(project="daily", host="colab:maker",
                     jobs="jobs.txt", lines=["extra | echo extra"]), code=403)

    def test_pool_owner_claim_and_weight(self):
        config.save_pool("team", hosts=["public"], members=[], member_weights={"maker": 3, "ops": 2})
        pm = config.pools()
        cfg = pm["team"]
        actor = projects._scope_actor("hidden")
        self.assertTrue(users.can_manage_pool(actor, cfg))
        self.assertTrue(pool.member(actor, "team", pm))
        self.assertNotIn("maker", cfg["members"])
        self.assertIsNone(pool.member_block("team", "hidden", pm))
        self.assertEqual(pool.member_block("team", "daily", pm), pool.POOL_NOT_MEMBER)
        regs = [{"host": cfg["host_id"], "queues": [{"shared": "team", "project": p} for p in ("hidden", "daily", "lab")]}]
        host = next(h for h in config.user_hosts() if h["id"] == "public")
        self.assertEqual(pool.claim_sources(host, pm, regs), [{"pool": "team", "projects": ["hidden"]}])
        borrowed = {"id": "borrowed", "borrow": {"for": ["hidden", "daily"]}, "worker_home": cfg["worker_home"]}
        sources = pool.claim_sources(borrowed, pm, regs, caps=[pool.CLAIM_CAP], scope=lambda _: {"borrowed_hosts": ["borrowed"]})
        self.assertEqual(sources, [{"pool": "team", "projects": ["hidden"]}])
        self.assertEqual(projects.compute_scope("hidden")["pools"], ["team"])
        self.assertEqual(projects.compute_scope("daily")["pools"], [])
        self.assertEqual(projects.compute_scope("lab")["pools"], [])
        _, for_host = overview._to_worker([], self.now, {}, dict(self.snap, regs=regs), pool_map=pm)
        sched = for_host(host)["sched.json"]
        self.assertEqual(sched["claim"], [{"pool": "team", "projects": ["hidden"]}])
        self.assertEqual(list(sched["person_weight"].values()), [3])
        self.assertEqual(cfg["member_weights"], {"maker": 3})
        self.assertEqual([(r["user"], r["weight"]) for r in pool.pool_shares(cfg)], [("maker", 3)])

    def test_config_sync_original(self):
        path = "/api/project/hidden/config"
        text = 'id = "hidden"\ntitle = "token=baseline"\n'
        projects.put_config("hidden", text, base=projects.get_config("hidden")["ver"])
        status, headers, raw = fixtures.memory_request(path, self.maker, board=self.board)
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(data["text"], text)
        self.assertEqual(tomllib.loads(data["text"])["title"], "token=baseline")
        self.assertEqual(data["ver"], projects.ver_of(data["text"]))
        self.assertEqual(headers["ETag"], f'"{data["ver"]}"')
        local = self.tmp / "monitor.toml"
        local.write_text('id = "hidden"\n')
        with mock.patch.object(projsync.client, "call", return_value=data):
            projsync.pull(local)
        self.assertEqual(local.read_text(), text)
        self.assertEqual(projsync.base_of(local, "hidden"), data["ver"])
        for token in (self.member, self.admin):
            denied = self.request(path + "?scope=all", token, code=403)
            self.assertNotIn("baseline", str(denied))

    def test_pool_drilldown(self):
        base = "/api/colab/pools/colab:maker"
        for suffix in ("", "/ledger", "/host", "/timeline", "/queue", "/series"):
            self.request(base + suffix, code=403)
            self.request(base + suffix + "?scope=all", self.member, code=403)
            data = self.request(base + suffix + "?scope=all")
            if not suffix:
                self.assertTrue(data["pool"]["readonly"])
                self.assertFalse(data["pool"]["is_owner"])
                self.assertEqual(data["pool"]["role"], "observer")
        for view in ("queue", "series"):
            route = f"/api/pool/team/{view}.json"
            self.request(route, code=404)
            self.request(route + "?scope=all", self.member, code=404)
            self.request(route + "?scope=all")

    def test_admin_reminder(self):
        self.request("/api/admin/tell", body={"project": "hidden", "msg": "请检查任务"})

    def test_forbidden_mutations(self):
        for path in ("project/archive", "project/restore", "project/delete", "project/compute", "project/config",
                     "sched/pause", "sched/resume", "sched/focus", "sched/weight",
                     "api/ephemeral/register", "api/ephemeral/push", "api/ephemeral/cleanup", "api/wait",
                     "api/override/pause", "api/override/resume", "api/override/crash-hold/release",
                     "api/queue/kill", "api/queue/add", "api/queue/new", "api/queue/par", "api/queue/rm",
                     "api/queue/move", "api/queue/retry", "p/hidden/collect", "api/project/hidden/ack-no-work"):
            self.request("/" + path + "?scope=all", body={"project": "hidden", "target": "hidden"}, code=403)
        for path in ("worker/start", "worker/stop", "worker/limit", "worker/clean", "worker/reset-hist",
                     "host/return", "host/restore", "override/drain", "override/undrain",
                     "hosts/external/private/key", "hosts/external/private/token", "users/hosts"):
            self.request("/api/" + path, body={"id": "private", "host": "private", "hosts": ["private"], "target": "private", "project": "daily", "tag": "test"}, code=403)
        self.request("/api/host/maint/start", body={"id": "private"}, code=403)
        for path in ("config", "drive", "members/add", "members/remove", "members/retry-share", "members/withdraw",
                     "public-policy", "sync", "provider/token", "adopt", "manual/stop", "cards/release",
                     "grab/settings", "grab/pause", "grab/resume", "grab/cancel", "grab/reconcile", "grab/try_now"):
            self.request("/api/colab/pools/colab:maker/" + path + "?scope=all", body={}, code=403)
        for action in ("save", "remove"):
            self.request("/api/pools/" + action, body={"id": "team", "hosts": ["public"]}, code=403)

    def test_host_and_project_writes(self):
        for verb in ("DELETE", "PATCH", "PUT"):
            self.request("/api/hosts/external/private?scope=all", method=verb, body={}, code=403)
        self.request("/api/project/hidden/config?scope=all", method="PUT", body={}, code=403)
        for target in ("private", "pool:team", "colab:maker"):
            for action in ("pause", "resume"):
                self.request("/api/override/target-" + action, body={"target": target}, code=403)
        for path in ("hosts", "hosts/external", "fleet/register", "fleet/adopt"):
            self.request("/api/" + path, body={"id": "private", "job_id": 1}, code=403)

    def test_public_host_cannot_change_private_pool_weights(self):
        body = {"id": "fresh", "weight_pool": "team", "member_weights": {"maker": 3}}
        self.request("/api/hosts/external", body=body, code=403)
        self.assertEqual(config.pools()["team"]["member_weights"], {})

    def test_archive_checks_registration_host_before_cleanup(self):
        snap = dict(self.snap, regs=[{"host": "private", "queues": [
            {"project": "daily", "root": "/sample", "jobs": "jobs.txt"}]}])
        actor = users.Ident("ops", "admin", frozenset({"admin"}), "token", "")
        with self.assertRaises(users.Denied) as denied:
            projects.archive("daily", dict(generated=self.now, no_work_since=self.now - 100, lanes=[]), snap, who=actor)
        self.assertEqual(denied.exception.code, 403)
        self.assertNotIn("daily", projects.archived())

    def test_lifecycle(self):
        self.request("/project/owner", body={"project": "hidden", "owner": "reader"})
        self.assertEqual(projects.owner("hidden"), "reader")
        self.request("/project/owner", self.member, {"project": "hidden", "owner": "ops"}, code=403)
        projects.archive("hidden", dict(generated=self.now, no_work_since=self.now - 100, lanes=[]), self.snap)
        entry = next(p for p in self.request("/api/projects?scope=all")["data"] if p["id"] == "hidden")
        self.assertTrue(entry["archived"] and entry["readonly"])
        self.board.projects.clear()
        self.board.leaving = self.board.bad = {}
        self.board.held = set()
        self.board.lock = threading.Lock()
        self.board.overview = serve.Overview([])
        self.board.sync = self.board.overview.wake.set
        self.board.delete_project = serve.Server.delete_project.__get__(self.board)
        self.request("/project/delete", body=dict(project="hidden", revision=entry["revision"]))
        self.assertNotIn("hidden", projects.registered())

    def test_observation_does_not_mutate_secrets(self):
        raw = {"password": "demo-value", "provider_state": {"grab": {"tasks": [{"cmd": "demo-value"}]}},
               "ssh_private_key": "demo-value", "oauth": {"refresh_token": "demo-value", "client_secret": "demo-value"},
               "msg": "-----BEGIN OPENSSH PRIVATE KEY-----\ndemo-value\n-----END OPENSSH PRIVATE KEY-----",
               "log": ["Authorization: Bearer demo-value", "ok", "webhook=https://demo-value.example"]}
        clean = users.observation(raw)
        self.assertNotIn("demo-value", str(clean))
        self.assertEqual(raw["password"], "demo-value")
        self.assertIn("ok", clean["log"])
