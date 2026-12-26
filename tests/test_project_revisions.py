"""项目采集、实时投影和版本复核，使用内存 HTTP 请求。"""
import json
from threading import Event
from types import SimpleNamespace
from unittest import mock

from labmon import announcements, colabpool, collect, projects, serve, state, users, util
from tests import fixtures
from tests.pages import snapshots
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

    def read(self, token, suffix="snapshot.json"):
        code, _, body = self.request(token, suffix)
        self.assertEqual(code, 200)
        return json.loads(body)

    def test_lite_size_and_group_totals(self):
        for make, count in ((snapshots.project_scale, 1942), (snapshots.project_legacy_done, 5000)):
            with self.subTest(count=count):
                snap = dict(make(), id="demo")
                collect.project_revisions(snap)
                state.save_json(self.path, snap)
                disk = self.path.read_bytes()
                full = self.request(self.owner)[2]
                view = json.loads(full)
                light = self.request(self.owner, "snapshot.json?lite=1")[2]
                self.assertLessEqual(len(light) * 2, len(full))
                lite = json.loads(light)
                self.assertTrue(lite["lite"])
                meta = lite["lite_meta"]
                self.assertEqual(meta["jobs_total"], count)
                self.assertEqual(meta["jobs_included"], len(lite["jobs"]))
                self.assertEqual(meta["jobs_omitted"], count - len(lite["jobs"]))
                self.assertTrue(meta["history_omitted"])
                self.assertEqual(lite["jobs"], [j for j in view["jobs"] if j["status"] != "done"
                                                or j["end_ts"] >= view["generated"] - 48 * 3600])
                self.assertEqual(len(lite["groups"]), len(view["groups"]))
                for g in lite["groups"]:
                    jobs = [j for j in view["jobs"] if j.get("group") == g["id"]]
                    self.assertEqual(g["fin_ts"], max((j.get("end_ts") or 0 for j in jobs), default=0))
                    self.assertEqual(g["total"], len(jobs))
                    self.assertEqual(g["done"], sum(j["status"] == "done" for j in jobs))
                for k in ("history", "util_hourly", "cpu_hourly"):
                    self.assertFalse(lite.get(k))
                for k in ("hosts", "lanes", "generated", "content_rev", "revisions", "announcements", "attempts"):
                    self.assertEqual(lite[k], view[k])
                self.assertEqual(len(view["jobs"]), count)
                self.assertEqual(self.request(self.owner)[2], full)
                self.assertEqual(self.path.read_bytes(), disk)

    def test_window_deps_hold_and_original_view(self):
        view = dict(id="demo", generated=200, groups=[dict(id="g")], lanes=[dict(id="a"), dict(id="b")],
                    jobs=[dict(id="dep", lane="a", status="done", end_ts=1, cmd="长命令"),
                          dict(id="other", lane="a", status="done", end_ts=2),
                          dict(id="edge", lane="a", status="done", end_ts=100, group="g"),
                          dict(id="next", lane="a", status="unknown", group="g", end_ts=101,
                               deps=[["demo", "dep", "any"], ["outside", "other"]]),
                          dict(id="hold", lane="a", status="queued", hold=True)])
        original = json.dumps(view)
        lite = serve.project_lite_projection(view, window_s=100)
        self.assertEqual(json.dumps(view), original)
        self.assertEqual([j["id"] for j in lite["jobs"]], ["dep", "edge", "next", "hold"])
        self.assertNotIn("cmd", lite["jobs"][0])
        self.assertEqual(lite["groups"][0]["fin_ts"], 101)
        meta = lite["lite_meta"]
        self.assertEqual(meta["timeline_since"], 100)
        self.assertFalse(meta["history_omitted"])
        self.assertEqual(meta["kpi_jobs"]["total"], 4)
        self.assertEqual(meta["lane_job_counts"], {"a": dict(total=5, done=3, active=2), "b": dict(total=0, done=0, active=0)})

    def test_heartbeat_moves_window_without_changing_job_version(self):
        end = 1000
        snap = dict(id="demo", generated=end + 48 * 3600, history_step=240, history=[],
                    jobs=[dict(id="edge", lane="a", status="done", end_ts=end)])
        collect.project_revisions(snap)
        state.save_json(self.path, snap)
        path = "snapshot.json?lite=1"
        _, headers, body = self.request(self.owner, path)
        first = json.loads(body)
        self.assertEqual(first["jobs"], snap["jobs"])
        self.assertEqual(first["history_step"], 240)
        state.save_json(self.path, dict(snap, generated=snap["generated"] + 1))
        code, _, body = self.request(self.owner, path, etag=headers["ETag"])
        self.assertEqual(code, 200)
        later = json.loads(body)
        self.assertEqual(later["revisions"], first["revisions"])
        self.assertEqual(later["content_rev"], first["content_rev"])
        self.assertEqual(later["jobs"], [])
        self.assertEqual(self.read(self.owner, "jobs.json")["items"], snap["jobs"])
        self.assertEqual(self.read(self.owner)["jobs"], snap["jobs"])
        shell = self.request(self.owner, "")[2]
        self.assertIn(b'"lite":true', shell)
        self.assertNotIn(b'"id":"edge"', shell)

    def test_query_jobs_and_focus(self):
        jobs = [dict(id="same", lane="a", status="running", group="g"),
                dict(id="first", lane="b", status="failed", fail_reason="OOM", group="g"),
                dict(id="same", lane="b", status="queued", cmd="Run Test", group="h"),
                dict(id="last", lane="b", status="done", group="g", end_ts=50)]
        state.save_json(self.path, dict(id="demo", generated=100, jobs=jobs))
        view = self.read(self.owner)

        def query(q):
            return self.read(self.owner, "jobs.json?" + q)

        self.assertEqual(query("")["limit"], 12)
        self.assertEqual(query("lane=b&status=active&group=g&q=ooM")["items"], jobs[1:2])
        self.assertEqual(query("q=TEST")["items"], jobs[2:3])
        self.assertEqual(query("status=done&q=Las")["items"], jobs[-1:])
        self.assertEqual(query("offset=1&limit=1")["items"], jobs[1:2])
        self.assertEqual(query("offset=20")["items"], [])
        page = query("focus_lane=b&focus_id=same&limit=2&rev=old")
        self.assertEqual((page["total"], page["focus_index"], page["offset"]), (4, 2, 2))
        self.assertEqual(page["items"], jobs[2:])
        self.assertFalse(page["has_more"])
        self.assertTrue(page["rev_mismatch"])
        self.assertEqual(page["jobs_rev"], view["revisions"]["jobs"])
        self.assertEqual(page["content_rev"], view["content_rev"])
        self.assertFalse(query("rev=" + page["jobs_rev"])["rev_mismatch"])
        page = query("lane=a&focus_lane=b&focus_id=same")
        self.assertIsNone(page["focus_index"])
        self.assertEqual(page["items"], jobs[:1])
        for bad in ("offset=-1", "limit=0", "limit=201", "limit=", "offset=1.2", "limit=1&limit=2",
                    "focus_lane=a", "focus_id=same", "status=bad"):
            self.assertEqual(self.request(self.owner, "jobs.json?" + bad)[0], 400, bad)

    def test_partition_etags_and_access(self):
        snap = dict(snapshots.project(), id="demo", history_step=240)
        collect.project_revisions(snap)
        state.save_json(self.path, snap)
        view = self.read(self.owner)
        for path in ("snapshot.json?lite=1", "jobs.json", "resources.json"):
            code, headers, body = self.request(self.owner, path)
            self.assertEqual(code, 200)
            tag = headers["ETag"]
            self.assertEqual(self.request(None, path, etag=tag)[0], 401)
            self.assertEqual(self.request(self.member, path, etag=tag)[0], 403)
            self.assertEqual(self.request(self.admin, path, etag=tag)[0], 200)
            self.assertEqual(self.request(self.owner, path, etag=tag)[0], 304)
        _, headers, body = self.request(self.owner, "resources.json")
        tag, data = headers["ETag"], json.loads(body)
        self.assertTrue(tag.startswith('W/"'))
        gzip = {"Accept-Encoding": "gzip"}
        self.assertEqual(self.request(self.owner, "resources.json", headers=gzip, etag=tag)[0], 304)
        for key in ("history", "history_step", "util_hourly", "cpu_hourly", "generated", "content_rev"):
            self.assertEqual(data[key], view[key])
        self.assertEqual(data["resources_rev"], view["revisions"]["resources"])
        self.assertEqual([h["id"] for h in data["hosts"]], [h["id"] for h in view["hosts"]])
        snap["generated"] += 100
        snap["jobs"][0]["id"] = "changed"
        collect.project_revisions(snap)
        state.save_json(self.path, snap)
        self.assertEqual(self.request(self.owner, "resources.json", etag=tag)[0], 304)
        self.assertEqual(self.read(self.owner, "resources.json")["generated"], snap["generated"])
        snap["history"].append(dict(host="sample", t=snap["generated"]))
        collect.project_revisions(snap)
        state.save_json(self.path, snap)
        self.assertEqual(self.request(self.owner, "resources.json", etag=tag)[0], 200)

    def test_page_generation_and_bounded_cache(self):
        snap = dict(snapshots.project_many(), id="demo")
        state.save_json(self.path, snap)
        first = self.read(self.owner, "jobs.json")
        self.assertTrue(first["has_more"])
        rev = first["jobs_rev"]
        path = "jobs.json?offset=12&rev=" + rev
        second = self.read(self.owner, path)
        self.assertEqual(self.read(self.owner, "jobs.json?limit=24")["items"], first["items"] + second["items"])
        self.assertFalse(second["rev_mismatch"])
        snap["jobs"].pop()
        state.save_json(self.path, snap)
        latest = self.read(self.owner, path)
        self.assertTrue(latest["rev_mismatch"])
        self.assertNotEqual(rev, latest["jobs_rev"])
        self.assertEqual(latest["jobs_rev"], self.read(self.owner, "snapshot.json?lite=1")["revisions"]["jobs"])
        self.assertEqual(sum(k[0] == str(self.path) for k in serve._PROJ_SNAP_CACHE), 2)

    def test_unrelated_overview_does_not_rebuild(self):
        state.save_json(self.path, dict(id="demo", generated=10))
        paths = ("snapshot.json", "snapshot.json?lite=1", "jobs.json", "resources.json")
        tags = {path: self.request(self.admin, path)[1]["ETag"] for path in paths}
        with mock.patch.object(serve, "_project_projection", wraps=serve._project_projection) as build:
            for i in range(10):
                state.save_json(state.state_dir() / "snapshot.json", dict(generated=i, projects=[dict(id="other", title=str(i))]))
                for path in paths:
                    self.assertEqual(self.request(self.admin, path, etag=tags[path])[0], 304)
            build.assert_not_called()
            projects.set_owner("demo", "boss", "boss")
            self.assertEqual(self.request(self.owner)[0], 403)
            self.assertEqual(self.request(self.admin, etag=tags["snapshot.json"])[0], 200)
            self.assertEqual(build.call_count, 1)
            colabpool.ensure_pool("boss")
            self.read(self.admin)
            self.assertEqual(build.call_count, 2)
            who = users.check({"Authorization": "Bearer " + self.admin}, "admin")
            announcements.change(who, "add", dict(body="测试公告"))
            self.assertEqual(self.read(self.admin)["announcements"][0]["body"], "测试公告")
            self.assertEqual(build.call_count, 3)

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
            for suffix in ("", "index.html", "snapshot.json", "snapshot.json?lite=1", "jobs.json", "resources.json"):
                code, headers, body = self.request(self.owner, suffix)
                self.assertEqual(code, 503)
                self.assertNotIn(b"private", body)
                self.assertEqual(headers["Cache-Control"], "no-store")
                if suffix in ("", "index.html"):
                    self.assertIn(b"ME", body)
                    self.assertIn(b"alice", body)
                    self.assertNotIn(self.owner.encode(), body)
        state.save_json(self.path, dict(id="demo", title="private"))
        with mock.patch.object(colabpool, "filter_project_snapshot_for_viewer", side_effect=ValueError):
            for suffix in ("", "snapshot.json", "snapshot.json?lite=1", "jobs.json", "resources.json"):
                code, _, body = self.request(self.owner, suffix)
                self.assertEqual(code, 503)
                self.assertNotIn(b"private", body)
        self.assertEqual(offline.read_text(), "offline-private")

    def test_visibility_and_pool_revocation(self):
        pool = "colab:bob"
        colabpool.ensure_pool("bob")
        fixtures.join_colab_pool(pool, "alice", who="bob")
        from labmon.colab_pool.views import _build_pool_host_entry
        snap = dict(id="demo", generated=10, hosts=[_build_pool_host_entry(pool, pool, 10)],
                    lanes=[dict(host=pool, id="q", type="colab_pool")],
                    jobs=[dict(lane="q", id="private-job", status="queued")],
                    history=[dict(host=pool, t=10)], util_hourly={pool: [[10, 20]]}, cpu_hourly={pool: [[10, 30]]})
        collect.project_revisions(snap)
        state.save_json(self.path, snap)
        self.assertEqual(self.request(self.member)[0], 403)
        owner = self.read(self.owner)
        admin = self.read(self.admin)
        self.assertTrue(owner["jobs"])
        self.assertEqual(admin["jobs"], owner["jobs"])
        self.assertTrue(admin["readonly"])
        self.assertFalse(admin["can_manage"])
        snap["jobs"][0]["status"] = "running"
        collect.project_revisions(snap)
        state.save_json(self.path, snap)
        updated = self.read(self.admin)
        self.assertNotEqual(admin["content_rev"], updated["content_rev"])
        self.assertNotEqual(owner["content_rev"], admin["content_rev"])
        self.assertIn(b"private-job", self.request(self.owner, "")[2])
        paths = ("snapshot.json?lite=1", "jobs.json", "resources.json")
        tags = {}
        for path in paths:
            _, headers, body = self.request(self.owner, path)
            tags[path] = headers["ETag"]
            self.assertIn(pool.encode() if path == "resources.json" else b"private-job", body)
            self.assertIn(pool.encode() if path == "resources.json" else b"private-job", self.request(self.admin, path)[2])
        colabpool.remove_member(pool, "alice", who="bob")
        for path in paths:
            code, _, body = self.request(self.owner, path, etag=tags[path])
            self.assertEqual(code, 200)
            self.assertNotIn(pool.encode(), body)
            self.assertNotIn(b"private-job", body)
        revoked = self.read(self.owner)
        self.assertFalse(revoked["jobs"])
        self.assertNotEqual(owner["content_rev"], revoked["content_rev"])
        self.assertNotIn(b"private-job", self.request(self.owner, "")[2])
        self.assertEqual(updated["content_rev"], self.read(self.admin)["content_rev"])
        self.assertEqual(self.proj.snapshot(), snap)
        projects.set_owner("demo", None, "boss")
        self.assertEqual(self.request(self.owner)[0], 403)
        unowned = self.read(self.admin)
        self.assertEqual(unowned["jobs"], updated["jobs"])
        self.assertTrue(unowned["can_manage"])
        self.assertNotEqual(updated["content_rev"], unowned["content_rev"])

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

    def test_online_shell_uses_lite_projection_while_offline_keeps_full(self):
        for make, count, old_id in (
            (snapshots.project_scale, 1942, None),
            (snapshots.project_legacy_done, 5000, None),
        ):
            with self.subTest(count=count):
                snap = dict(make(), id="demo")
                old_done = next(j["id"] for j in snap["jobs"] if j["status"] == "done" and j["end_ts"] < snap["generated"] - 48 * 3600)
                old_id = old_id or old_done
                collect.project_revisions(snap)
                state.save_json(self.path, snap)
                collect.write_page("page.html", snap, self.proj.out / "index.html", title=snap.get("title") or "demo")
                offline_html = (self.proj.out / "index.html").read_text(encoding="utf-8")
                self.assertNotIn('"lite":true', offline_html)
                self.assertIn(old_id, offline_html)
                self.assertIn('"history":', offline_html)
                self.assertRegex(offline_html, r'"history"\s*:\s*\[\s*\{')
                code, headers, shell_bytes = self.request(self.owner, "")
                self.assertEqual(code, 200)
                shell = shell_bytes.decode("utf-8")
                self.assertIn('"lite":true', shell)
                self.assertNotIn(f'"{old_id}"', shell)
                self.assertNotIn('"history":[{', shell)
                self.assertNotIn('"util_hourly":{"', shell)
                self.assertEqual(self.request(self.owner, "", etag=headers["ETag"])[0], 304)
                lite_bytes = self.request(self.owner, "snapshot.json?lite=1")[2]
                self.assertIn(lite_bytes.decode("utf-8").replace("<", r"\u003c"), shell)
                full_bytes = self.request(self.owner, "snapshot.json")[2]
                self.assertLess(len(lite_bytes) * 2, len(full_bytes))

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
