"""项目采集、实时投影和版本复核，使用内存 HTTP 请求。"""
import json
from threading import Event
from types import SimpleNamespace
from unittest import mock

from labmon import announcements, colabpool, collect, projects, serve, state, users, util
from tests import fixtures
from tests.sizes import SmallTest


class ProjectRevisionsTest(SmallTest):
    def setUp(self):
        fixtures.isolated(self, reset_overview=True, fake_gpus="")
        self.admin = fixtures.make_token()
        self.owner = fixtures.make_token("alice", "user", ("project",))
        self.member = fixtures.make_token("bob", "user", ("read",))
        projects.put_config("demo", 'id = "demo"\ntitle = "示例"\n', owner="alice")
        self.proj = serve.Project("demo")
        self.path = self.proj.out / "snapshot.json"
        self.board = SimpleNamespace(projects={"demo": self.proj}, shutdown_ev=Event(),
                                     min_client_commit=None, ephemeral_urls=[], secure=False)

    def request(self, token, suffix="snapshot.json", **kw):
        return fixtures.memory_request("/p/demo/" + suffix, token, board=self.board, **kw)

    def read(self, token):
        code, _, body = self.request(token)
        self.assertEqual(code, 200)
        return json.loads(body)

    def test_collection_and_sections(self):
        snap = collect.collect(self.proj.cfg, self.proj.out, use_ssh=False)
        self.assertEqual(self.proj.snapshot()["content_rev"], snap["content_rev"])
        self.assertIn(snap["content_rev"], (self.proj.out / "index.html").read_text())
        first = self.read(self.owner)
        heartbeat = dict(snap, generated=snap["generated"] + 1)
        collect.project_revisions(heartbeat)
        self.assertEqual(snap["revisions"], heartbeat["revisions"])
        self.assertEqual(snap["content_rev"], heartbeat["content_rev"])
        following = collect.build(self.proj.cfg, {}, self.proj.out, t=snap["generated"] + 60)
        collect.project_revisions(following)
        state.save_json(self.path, following)
        self.assertEqual(snap["content_rev"], following["content_rev"])
        later = self.read(self.owner)
        self.assertNotEqual(first["generated"], later["generated"])
        self.assertEqual(first["revisions"], later["revisions"])
        self.assertEqual(first["content_rev"], later["content_rev"])

        def publish(status, history):
            data = dict(snap, jobs=[dict(id="j", status=status)], history=history)
            collect.project_revisions(data)
            state.save_json(self.path, data)
            return self.read(self.owner)

        queued = publish("queued", [])
        running = publish("running", [])
        for part in ("jobs", "summary", "timeline"):
            self.assertNotEqual(queued["revisions"][part], running["revisions"][part])
        self.assertNotEqual(queued["content_rev"], running["content_rev"])
        sampled = publish("running", [{"host": "h", "t": 10}])
        self.assertNotEqual(running["content_rev"], sampled["content_rev"])
        self.assertNotEqual(running["revisions"]["resources"], sampled["revisions"]["resources"])
        self.assertEqual(running["revisions"]["jobs"], sampled["revisions"]["jobs"])

    def test_unavailable_never_serves_offline_bytes(self):
        offline = self.proj.out / "index.html"
        offline.write_text("offline-private")
        for raw in (None, '{"bad":"private"', '["private"]', '{}'):
            if raw:
                self.path.write_text(raw)
            for suffix in ("", "index.html", "snapshot.json"):
                code, headers, body = self.request(self.owner, suffix)
                self.assertEqual(code, 503)
                self.assertNotIn(b"private", body)
                self.assertEqual(headers["Cache-Control"], "no-store")
                if suffix != "snapshot.json":
                    self.assertIn(b"ME", body)
                    self.assertIn(b"alice", body)
                    self.assertNotIn(self.owner.encode(), body)
        state.save_json(self.path, dict(id="demo", title="private"))
        with mock.patch.object(colabpool, "filter_project_snapshot_for_viewer", side_effect=ValueError):
            for suffix in ("", "snapshot.json"):
                code, _, body = self.request(self.owner, suffix)
                self.assertEqual(code, 503)
                self.assertNotIn(b"private", body)
        self.assertEqual(offline.read_text(), "offline-private")

    def test_visibility_and_pool_revocation(self):
        pool = "colab:bob"
        colabpool.ensure_pool("bob")
        fixtures.join_colab_pool(pool, "alice", who="bob")
        snap = dict(id="demo", generated=10, hosts=[dict(id=pool, colab_pool=pool)],
                    lanes=[dict(host=pool, id="q", type="colab_pool")],
                    jobs=[dict(lane="q", id="private-job", status="queued")],
                    history=[dict(host=pool, t=10)], util_hourly={pool: [[10, 20]]}, cpu_hourly={pool: [[10, 30]]})
        collect.project_revisions(snap)
        state.save_json(self.path, snap)
        self.assertEqual(self.request(self.member)[0], 403)
        owner = self.read(self.owner)
        admin = self.read(self.admin)
        self.assertTrue(owner["jobs"])
        self.assertFalse(admin["jobs"])
        self.assertNotIn(pool, json.dumps(admin))
        snap["jobs"][0]["status"] = "running"
        collect.project_revisions(snap)
        state.save_json(self.path, snap)
        self.assertEqual(admin["content_rev"], self.read(self.admin)["content_rev"])
        self.assertNotEqual(owner["content_rev"], admin["content_rev"])
        self.assertIn(b"private-job", self.request(self.owner, "")[2])
        colabpool.remove_member(pool, "alice", who="bob")
        revoked = self.read(self.owner)
        self.assertFalse(revoked["jobs"])
        self.assertNotEqual(owner["content_rev"], revoked["content_rev"])
        self.assertNotIn(b"private-job", self.request(self.owner, "")[2])
        self.assertEqual(admin["content_rev"], self.read(self.admin)["content_rev"])
        self.assertEqual(self.proj.snapshot(), snap)
        projects.set_owner("demo", None, "boss")
        self.assertEqual(self.request(self.owner)[0], 403)
        unowned = self.read(self.admin)
        self.assertFalse(unowned["jobs"])
        self.assertNotEqual(admin["content_rev"], unowned["content_rev"])

    def test_announcement_window(self):
        state.save_json(self.path, dict(id="demo", generated=10))
        who = users.check({"Authorization": "Bearer " + self.admin}, "admin")
        now = int(util.now())
        with util.freeze_clock(now) as clock:
            before = self.read(self.owner)
            announcements.change(who, "add", dict(body="维护", starts_at=now+10, ends_at=now+20))
            self.assertEqual(before, self.read(self.owner))
            clock.advance(10)
            active = self.read(self.owner)
            self.assertNotEqual(before["content_rev"], active["content_rev"])
            self.assertEqual(before["revisions"]["jobs"], active["revisions"]["jobs"])
            self.assertEqual(active["announcements"][0]["body"], "维护")
            clock.advance(10)
            self.assertEqual(before, self.read(self.owner))

    def test_midflight_revoke(self):
        state.save_json(self.path, dict(id="demo", generated=10, title="private"))
        project = colabpool.filter_project_snapshot_for_viewer

        def revoke(snap, who):
            view = project(snap, who)
            users.revoke(who.name, "boss")
            return view

        with mock.patch.object(colabpool, "filter_project_snapshot_for_viewer", revoke):
            code, _, body = self.request(self.owner)
        self.assertEqual(code, 401)
        self.assertNotIn(b"private", body)

    def test_cached_projection_reuses_sections_and_html(self):
        snap = dict(id="demo", generated=10, hosts=[], jobs=[dict(id="j", status="done")], lanes=[])
        collect.project_revisions(snap)
        state.save_json(self.path, snap)
        with mock.patch.object(collect, "_project_hash", wraps=collect._project_hash) as digest:
            _, headers, body = self.request(self.owner)
            view = json.loads(body)
            self.assertEqual(view["revisions"], snap["revisions"])
            self.assertEqual(digest.call_count, 1)
            self.assertIn(view["content_rev"].encode(), self.request(self.owner, "")[2])
            self.assertEqual(self.request(self.owner, etag=headers["ETag"])[0], 304)
            self.assertEqual(digest.call_count, 1)
        state.save_json(self.path, dict(snap, generated=11))
        code, _, body = self.request(self.owner, etag=headers["ETag"])
        self.assertEqual(code, 200)
        self.assertEqual(view["content_rev"], json.loads(body)["content_rev"])

    def test_midflight_demotion_refreshes_page_identity(self):
        fixtures.add_account("second", "admin")
        projects.set_owner("demo", "boss", "second")
        state.save_json(self.path, dict(id="demo", generated=10))
        original = announcements.announcements_view
        roles = []

        def demote(who, now):
            view = original(who, now)
            roles.append(who.role)
            if len(roles) == 1:
                users.set_role(who.name, "user", "second")
            return view

        with mock.patch.object(announcements, "announcements_view", demote):
            code, _, page = self.request(self.admin, "")
        self.assertEqual(roles, ["admin", "user"])
        self.assertEqual(code, 200)
        self.assertIn(b'"role": "user"', page)
        self.assertNotIn(b"announcements_all", page)

    def test_announcement_starts_during_build(self):
        state.save_json(self.path, dict(id="demo", generated=10))
        now = int(util.now())
        clock = self.enterContext(util.freeze_clock(now))
        who = users.check({"Authorization": "Bearer " + self.admin}, "admin")
        announcements.change(who, "add", dict(body="提示", starts_at=now+10))
        original = announcements.announcements_view

        def advance(who, ts):
            view = original(who, ts)
            clock.advance(10)
            return view

        with mock.patch.object(announcements, "announcements_view", advance):
            first = self.read(self.owner)
        self.assertEqual(first["announcements"][0]["body"], "提示")
        self.assertEqual(first, self.read(self.owner))
