"""显式异步采集与部署的同步契约，全部使用临时看板。"""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from labmon import projects as PJ, serve as S
from labmon.state import state_dir, write_atomic
from tests import fixtures
from tests.sizes import MediumTest
from tests.test_serve_routes import _http_req, _post_json


class AsyncCollectTest(MediumTest):
    def setUp(self):
        super().setUp()
        fixtures.isolated(self, primary=True)
        self.board = fixtures.board(self)
        self.port = self.board.server_address[1]
        self.admin = fixtures.make_token(scopes=("deploy",))
        self.owner = fixtures.make_token("alice", "user", ("project",))
        self.other = fixtures.make_token("bob", "user", ("project",))
        PJ.put_config("demo", 'id = "demo"\ntitle = "示例"\n', owner="alice", ops=True)
        self.board.sync()
        self.proj = self.board.projects["demo"]
        self.ov = self.board.overview
        self.ends = [("/collect", self.ov, self.admin), ("/p/demo/collect", self.proj, self.owner)]

    def request(self, path, token, code, *, post=False):
        fn = _post_json if post else _http_req
        status, headers, raw = fn(self.port, path, tok=token)
        self.assertEqual(status, code, path)
        self.assertEqual(headers["cache-control"], "no-store")
        return json.loads(raw)

    def submit(self, path, token, extra=""):
        data = self.request(path + "?async=1" + extra, token, 202, post=True)
        self.assertTrue(data["accepted"])
        self.assertNotIn("hosts", data)
        url = f'{path}/status.json?target_run={data["target_run"]}&generation={data["generation"]}'
        return data, url

    def start(self, collector):
        thread = threading.Thread(target=collector.loop, daemon=True)

        def stop():
            with collector.cond:
                collector.stop = True
                collector.wake.set()
            thread.join(3)
            self.assertFalse(thread.is_alive())

        self.addCleanup(stop)
        thread.start()

    def wait_done(self, collector, target):
        with collector.cond:
            self.assertTrue(collector.cond.wait_for(lambda: collector.runs >= target, 3))

    def test_async_pending_fresh_and_cached(self):
        for path, c, token in self.ends:
            entered, release = threading.Event(), threading.Event()

            def once(entered=entered, release=release):
                entered.set()
                release.wait(5)

            c.once = once
            self.start(c)
            self.addCleanup(release.set)
            self.assertTrue(entered.wait(3))
            current, url = self.submit(path, token)
            self.assertEqual((current["target_run"], current["done_run"], current["collecting"]), (1, 0, True))
            self.assertEqual(self.request(url, token, 200)["state"], "collecting")
            fresh, next_url = self.submit(path, token, "&fresh=1")
            self.assertEqual(fresh["target_run"], 2)
            c.wake_dirty()
            self.assertEqual(self.submit(path, token)[1], next_url)
            release.set()
            self.wait_done(c, 2)
            for query in (url, next_url):
                done = self.request(query, token, 200)
                self.assertEqual((done["state"], done["done_run"], done["collecting"]), ("done", 2, False))
                self.assertGreater(done["finished_at"], 0)
            cached, cached_url = self.submit(path, token)
            self.assertTrue(cached["cached"])
            self.assertEqual((cached["state"], cached_url), ("done", next_url))
            future = next_url.replace("target_run=2", "target_run=3")
            self.assertEqual(self.request(future, token, 200)["state"], "error")

    def test_error_is_safe_and_survives_later_success(self):
        self.enterContext(mock.patch.object(S, "start_migrate"))
        self.enterContext(mock.patch.object(S, "trouble"))
        for path, c, token in self.ends:
            mod = S.C if c is self.proj else S.O
            with mock.patch.object(mod, "collect", side_effect=ValueError("/private/demo SECRET")):
                self.start(c)
                self.wait_done(c, 1)
            failed, url = self.submit(path, token)
            self.assertEqual(failed["state"], "error")
            self.assertNotIn("SECRET", str(failed))
            c.once = lambda: None
            _, next_url = self.submit(path, token, "&fresh")
            self.wait_done(c, 2)
            result = self.request(url, token, 200)
            self.assertEqual((result["state"], result["done_run"]), ("error", 2))
            self.assertTrue(result["error"])
            self.assertNotIn("/private", str(result))
            self.assertEqual(self.request(next_url, token, 200)["state"], "done")

    def test_standby_revocation_and_removal(self):
        for path, c, token in self.ends:
            with mock.patch.object(c, "collect_now", return_value=None) as sync:
                _, url = self.submit(path, token)
                sync.assert_not_called()
            S.LS.set_marker(False, "测试切换")
            for suffix in ("", "?fresh", "?async=1"):
                self.assertTrue(self.request(path + suffix, token, 409, post=True)["standby"])
            self.assertTrue(self.request(url, token, 409)["standby"])
            S.LS.set_marker(True, "测试恢复")
        PJ.set_owner("demo", "bob", "测试")
        self.request(url, self.owner, 403)
        self.board.projects.pop("demo")
        self.assertEqual(self.request(url, self.other, 404)["state"], "removed")
        self.board.sync()
        self.assertEqual(self.request(url, self.other, 404)["state"], "removed")

    def test_auth_and_query_validation(self):
        for path, c, token in self.ends:
            for denied, code in ((None, 401), (self.other, 403), (fixtures.make_token(scopes=("read",)), 403)):
                self.request(path + "?async=1", denied, code, post=True)
                self.request(path + "/status.json", denied, code)
            self.assertFalse(c.wake.is_set())
            for qs in ("", "?target_run=bad", "?target_run=0&generation=x"):
                self.request(path + "/status.json" + qs, token, 400)

    def test_project_success_refreshes_real_snapshot(self):
        # 空主机配置走 Project.once → collect.collect → 实际快照与 HTTP 条件读取。
        self.start(self.proj)
        self.wait_done(self.proj, 1)
        data, url = self.submit("/p/demo/collect", self.owner, "&fresh=1")
        self.wait_done(self.proj, data["target_run"])
        self.assertEqual(self.request(url, self.owner, 200)["state"], "done")
        key = "/p/demo/snapshot.json"
        code, headers, body = _http_req(self.port, key, tok=self.owner)
        self.assertEqual(code, 200)
        got = json.loads(body)
        base = {**self.proj.snapshot(), "announcements": [], "escalations": [],
                "owner": "alice", "can_manage": True, "readonly": False}
        self.assertIsInstance(got.get("content_rev"), str)
        self.assertTrue(got["content_rev"])
        self.assertEqual({k: v for k, v in got.items() if k != "content_rev"},
                         {k: v for k, v in base.items() if k != "content_rev"})
        code, _, body = _http_req(self.port, key, tok=self.owner, headers={"If-None-Match": headers["etag"]})
        self.assertEqual((code, body), (304, b""))

    def test_default_post_waits_for_running_round(self):
        for path, c, token in self.ends:
            entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
            out = state_dir() if c is self.ov else self.proj.out

            def once(entered=entered, release=release, out=out):
                entered.set()
                release.wait(5)
                write_atomic(out / "snapshot.json", json.dumps({"generated": 7, "hosts": [], "projects": []}))

            c.once = once
            self.start(c)
            self.assertTrue(entered.wait(3))
            wait_for = c.cond.wait_for

            def wait(*args, waiting=waiting, wait_for=wait_for):
                waiting.set()
                return wait_for(*args)

            with mock.patch.object(c.cond, "wait_for", wait), ThreadPoolExecutor(1) as pool:
                response = pool.submit(self.request, path, token, 200, post=True)
                try:
                    self.assertTrue(waiting.wait(3))
                    self.assertFalse(response.done())
                finally:
                    release.set()
                self.assertEqual(response.result()["generated"], 7)
            self.assertEqual(c.started, 1)
            self.assertTrue(self.request(path, token, 200, post=True)["cached"])

    def test_sync_snapshots_and_timeout(self):
        for path, c, token in self.ends:
            out = state_dir() if c is self.ov else self.proj.out
            write_atomic(out / "snapshot.json", json.dumps({"id": "demo", "generated": 123, "hosts": [], "projects": []}))
            for query in ("", "?async=0", "?fresh", "?fresh=1"):
                fresh = "fresh" in query
                with mock.patch.object(c, "collect_now", side_effect=["done", None]) as sync:
                    snap = self.request(path + query, token, 200, post=True)
                    self.assertEqual(snap["generated"], 123)
                    self.assertNotIn("accepted", snap)
                    err = self.request(path + query, token, 504, post=True)
                    self.assertIn("后台仍在采集中", err["error"])
                    wait = S.COLLECT_FRESH_LAN_TIMEOUT if fresh else S.COLLECT_HTTP_TIMEOUT
                    self.assertEqual(sync.call_args_list, [mock.call(timeout=wait, fresh=fresh)] * 2)

    def test_deploy_bare_fresh_waits_for_next_round(self):
        entered, release = threading.Event(), threading.Event()

        def once():
            entered.set()
            release.wait(5)
            write_atomic(state_dir() / "snapshot.json", json.dumps({"generated": self.ov.started, "hosts": [], "projects": []}))

        self.ov.once = once
        self.start(self.ov)
        self.assertTrue(entered.wait(3))
        with ThreadPoolExecutor(1) as pool:
            response = pool.submit(self.request, "/collect?fresh", self.admin, 200, post=True)
            try:
                self.assertTrue(self.ov.wake.wait(3))
                self.assertFalse(response.done())
            finally:
                release.set()
            self.assertEqual(response.result()["generated"], 2)

    def test_failed_error_handler_and_reload_still_finish_round(self):
        c = self.proj
        with mock.patch.object(S.C, "collect", side_effect=ValueError("模拟错误")), \
                mock.patch.object(S, "trouble", side_effect=OSError("模拟内部详情")) as trouble:
            self.start(c)
            self.wait_done(c, 1)
            trouble.assert_called_once()
        failed, first = self.submit("/p/demo/collect", self.owner)
        self.assertEqual(failed["state"], "error")
        with mock.patch.object(c, "_reload", side_effect=OSError("模拟内部详情")):
            _, second = self.submit("/p/demo/collect", self.owner, "&fresh")
            self.wait_done(c, 2)
        c.once = lambda: None
        _, third = self.submit("/p/demo/collect", self.owner, "&fresh")
        self.wait_done(c, 3)
        for url in (first, second):
            result = self.request(url, self.owner, 200)
            self.assertEqual((result["state"], result["collecting"]), ("error", False))
            self.assertNotIn("模拟", result["error"])
        self.assertEqual(self.request(third, self.owner, 200)["state"], "done")

    def test_corrupt_lease_public_message_only_for_async(self):
        home = "/example/worker"
        with mock.patch("labmon.service.log"), mock.patch("labmon.service.notify"):
            S.LS.decide({home: [{"bad": "模拟损坏片段"}]}, [home])
        self.assertIn(home, S.LS.text())
        for path, c, token in self.ends:
            status = f"{path}/status.json?generation={c.generation}&target_run=1"
            for url, post in ((path + "?async=1&fresh", True), (status, False)):
                self.assertEqual(self.request(url, token, 409, post=post),
                                 {"standby": True, "error": "当前为备用看板，暂不可采集"})
            self.assertEqual(self.request(path, token, 409, post=True)["error"], S.LS.text())

    def test_revocation_before_acceptance_and_after_status_read(self):
        for path, c, token in self.ends:
            name = "boss" if c is self.ov else "alice"

            def revoke_before_submit(handler, path):
                S.U.revoke(name, "测试")
                return c

            with mock.patch.object(S.Handler, "_collect_source", revoke_before_submit):
                self.request(path + "?async=1", token, 401, post=True)
            self.assertFalse(c.wake.is_set())
            renewed = fixtures.make_token(name, "admin" if c is self.ov else "user", ("project",))
            _, url = self.submit(path, renewed)
            read = c.collect_status

            def revoke_after_read(*args):
                result = read(*args)
                S.U.revoke(name, "测试")
                return result

            with mock.patch.object(c, "collect_status", revoke_after_read):
                self.request(url, renewed, 401)

    def test_owner_changes_during_submit_and_status(self):
        path = "/p/demo/collect"

        def transfer(handler, path):
            PJ.set_owner("demo", "bob", "测试")
            return self.proj

        with mock.patch.object(S.Handler, "_collect_source", transfer):
            self.request(path + "?async=1", self.owner, 403, post=True)
        self.assertFalse(self.proj.wake.is_set())
        _, url = self.submit(path, self.other)
        read = self.proj.collect_status

        def transfer_after_read(*args):
            result = read(*args)
            PJ.set_owner("demo", "alice", "测试")
            return result

        with mock.patch.object(self.proj, "collect_status", transfer_after_read):
            self.request(url, self.other, 403)

    def test_archive_before_sync_restore_and_recreate(self):
        path = "/p/demo/collect"
        for restore in (True, False):
            c = self.board.projects["demo"]
            _, url = self.submit(path, self.owner)
            c.wake.clear()
            now = time.time()
            PJ.archive("demo", {"generated": now, "no_work_since": now}, {"generated": now})
            for action, post in ((path + "?async=1", True), (url, False)):
                self.assertEqual(self.request(action, self.owner, 404, post=post)["state"], "removed")
            self.assertFalse(c.wake.is_set())
            self.board.sync()
            self.assertEqual(c.collect_async(True)["state"], "removed")
            if restore:
                PJ.restore("demo")
            else:
                self.board.delete_project("demo", PJ.archived()["demo"]["revision"], "测试")
                PJ.put_config("demo", 'id = "demo"\n', owner="alice", ops=True)
            self.board.sync()
            self.assertEqual(self.request(url, self.owner, 404)["state"], "removed")
            self.assertNotEqual(self.submit(path, self.owner)[0]["generation"], c.generation)

    def test_stopped_or_replaced_collector_rejects_inflight_requests(self):
        path = "/p/demo/collect"
        _, url = self.submit(path, self.owner)
        self.proj.wake.clear()
        with self.proj.cond:
            self.proj.stop = True
        self.assertEqual(self.request(path + "?async=1", self.owner, 404, post=True)["state"], "removed")
        self.assertFalse(self.proj.wake.is_set())
        self.proj.resume()
        read = self.proj.collect_status

        def replace_after_read(*args):
            result = read(*args)
            self.board.projects["demo"] = S.Project("demo")
            return result

        with mock.patch.object(self.proj, "collect_status", replace_after_read):
            self.assertEqual(self.request(url, self.owner, 404)["state"], "removed")
        with mock.patch.object(S.Handler, "_collect_source", return_value=self.proj):
            self.assertEqual(self.request(path + "?async=1", self.owner, 404, post=True)["state"], "removed")
        self.assertFalse(self.proj.wake.is_set())
        self.assertFalse(self.board.projects["demo"].wake.is_set())

    def test_minimum_client_policy_matches_submission(self):
        self.board.min_client_commit = "a" * 40
        headers = {S.CLIENT_HEADER: "b" * 40}
        with mock.patch.object(S.DI, "client_status", return_value="below_minimum"):
            for path, c, token in self.ends:
                want = c is self.ov
                code, _, _ = _post_json(self.port, path + "?async=1", tok=token, headers=headers)
                self.assertEqual(code, 202 if want else S.CL.CLIENT_OUTDATED)
                status = f"{path}/status.json?generation={c.generation}&target_run=1"
                code, _, _ = _http_req(self.port, status, tok=token, headers=headers)
                self.assertEqual(code, 200 if want else S.CL.CLIENT_OUTDATED)

    def test_65_rounds_evict_only_oldest(self):
        c = self.ov
        c.once = lambda: None
        self.start(c)
        self.wait_done(c, 1)
        _, first = self.submit("/collect", self.admin)
        _, second = self.submit("/collect", self.admin, "&fresh")
        self.wait_done(c, 2)
        for _ in range(63):
            self.assertEqual(c.collect_now(timeout=3, fresh=True), "done")
        self.assertEqual(c.runs, 65)
        self.assertEqual(self.request(first, self.admin, 200)["state"], "error")
        self.assertEqual(self.request(second, self.admin, 200)["state"], "done")

    def test_invalid_oversized_and_duplicate_status_parameters(self):
        for path, c, token in self.ends:
            base = path + "/status.json?"
            for run in ("", "-1", "0", "01", "1.0", "+1", "%EF%BC%91", "9" * 5000, "1&target_run=1", "1&target_run="):
                self.request(base + f"generation={c.generation}&target_run={run}", token, 400)
            for generation in ("", "x" * 16, "a" * 5000, c.generation + "&generation=" + c.generation, c.generation + "&generation="):
                self.request(base + "target_run=1&generation=" + generation, token, 400)
            self.assertFalse(c.wake.is_set())
