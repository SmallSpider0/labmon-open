"""合成公共池与真实 HTTP 鉴权、SQLite、远端打包模块。所有清单均在隔离临时盘。"""
import io
import json
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from labmon import __main__ as cli, caps, client, config, lease, link, maintenance as ma, overview
from labmon import projects, records, serve, service, state, store, users, util, waits, workerctl
from labmon.worker import ops, queue
from tests import fixtures
from tests.sizes import LargeTest, SmallTest


class MaintenanceFixture:
    def setUp(self):
        self.tmp = fixtures.isolated(self, lan="off", primary=True).resolve()
        self.admin = fixtures.make_token("operator")
        self.owner = fixtures.make_token("u1", "user", ("project", "read"))
        self.other = fixtures.make_token("u2", "user", ("project", "read"))
        self.home = self.tmp / "disk"
        self.root = self.tmp / "u1/projects/demo"
        self.root.mkdir(parents=True)
        self.jobs = self.root / "jobs.txt"
        self.jobs.write_text("task | true\nnext | true\n")
        self.st = self.root / "results/_queue"
        self.st.mkdir(parents=True)
        self.marker = self.st / "task.failed"
        self.marker.touch()
        (self.st / "next.failed").touch()
        self.home.mkdir()
        (self.home / "worker").symlink_to(Path(ops.__file__).parent, target_is_directory=True)
        state.save_json(self.home / lease.FILE, dict(holder=lease.ident(), renew=int(util.now()), ttl=lease.TTL))
        config.hosts_file().write_text(
            f'[[hosts]]\nid="nodeA"\nshare_host=true\nssh="node.invalid"\npython="{sys.executable}"\n'
            f'worker_home="{self.home}"\ndata_root="{self.tmp}"\n'
            f'[pools.A]\nhosts=["nodeA"]\nmembers=["u1","u2"]\nuser_root_prefix="{self.tmp}/{{user}}"\n')
        projects.put_config("demo", 'id="demo"\n', owner="u1")
        projects.set_compute("demo", ["pool:A"], "u1")
        self.initial = records.told()
        self.project = serve.Project("demo")
        self.board = SimpleNamespace(projects={"demo": self.project}, sync=self.project.wake.set,
                                     min_client_commit=None, secure=False, shutdown_ev=threading.Event(), ephemeral_urls=[])
        self.reg = dict(root=str(self.root), jobs=self.jobs.name, project="demo")
        self.path = self.home / "hosts/pool:A/shared" / (queue.qslug(str(self.root), self.jobs.name) + ".json")
        state.save_json(self.path, self.reg)
        self.target = dict(self.reg, action="retry", host="pool:A", job="task")
        self.snapshot()
        self.remote = self.enterContext(mock.patch.object(workerctl, "ssh", side_effect=self.local_ssh))
        self.push = self.enterContext(mock.patch.object(service, "notify"))
        self.enterContext(mock.patch.object(ma, "_previews", ma.OrderedDict()))

    def notices(self):
        return [e for e in records.told() if e not in self.initial]

    def snapshot(self):
        h, = config.active_hosts()
        entry = overview._host_entry(h, None, "离线", True, None, state.state_dir(), util.now())
        self.assertEqual(caps.supports(caps.caps_of_entry(entry), "maintenance_retry"),
                         caps.supports(caps.host_caps(h), "maintenance_retry"))
        self.snap: dict = dict(hosts=[entry], generated=util.now(), projects=[dict(id="demo")],
                         regs=[dict(host="pool:A", home=str(self.home), queues=[dict(self.reg, shared="A")])])
        state.save_json(state.state_dir() / "snapshot.json", self.snap)

    @staticmethod
    def local_ssh(h, cmd, stdin="", timeout=None):
        p = subprocess.run(cmd, shell=True, input=stdin, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout + p.stderr

    def request(self, path, body=None, code=200, token=None, **kw):
        status, headers, data = fixtures.memory_request(path, token or self.admin, body=body, board=self.board, **kw)
        self.assertEqual(status, code, (path, data[:300]))
        if path.startswith("/api/maintenance/"):
            self.assertEqual(headers["Cache-Control"], "private, no-store")
        return json.loads(data)

    def preview(self, code=200):
        return self.request("/api/maintenance/preview", self.target, code)

    def confirm(self):
        return dict(preview_id=self.preview()["preview_id"], operation_id="operation-a", confirmed=True, reason="磁盘故障已修复")

    def retry(self, body, code=200, **kw):
        return self.request("/api/maintenance/retry", body, code, **kw)


class MaintenanceTest(MaintenanceFixture, LargeTest):
    def test_retry_once(self):
        body = self.confirm()
        with mock.patch.object(waits, "reset_retried", wraps=waits.reset_retried) as reset:
            reply = self.retry(body)
            reset.assert_called_once()
        self.assertEqual(reply["result"], "succeeded")
        self.assertEqual(reply["retried"], ["task"])
        self.assertFalse(self.marker.exists())
        self.assertTrue((self.st / "next.failed").exists())
        self.assertEqual(self.retry(body), reply)
        self.assertEqual(self.request("/api/maintenance/operations/operation-a"), reply)
        self.assertEqual(self.retry(dict(body, reason="另一个原因"), 409)["error_code"], "operation_conflict")
        self.assertEqual(self.remote.call_count, 2)
        self.push.assert_called_once()
        self.assertEqual(self.push.call_args.kwargs["to"], ["u1"])
        self.assertEqual(self.push.call_args.kwargs["cat"], "project_alert")
        self.assertIn(body["reason"], self.push.call_args.args[0][0])
        self.assertTrue(self.project.wake.is_set())
        wake, = self.notices()
        self.assertFalse(wake["quiet"])
        self.assertEqual(wake["projects"], ["demo"])
        self.assertEqual(wake["what"], "maintenance")

    def test_routes(self):
        token = fixtures.make_token("operator", scopes=("project",))
        for path, body in (("preview", self.target), ("retry", {}), ("kill", {}), ("operations/operation-a", None)):
            path = "/api/maintenance/" + path
            self.request(path, body, 404, entry="public")
            self.request(path, body, 403, token=token)
            self.request(path, body, 403, token=self.owner)
            with mock.patch.object(lease, "primary", return_value=False):
                self.request(path, body, 409)
        ordinary = dict(self.reg, host="pool:A", names=["task"])
        self.request("/api/queue/retry", ordinary, 403)
        for k in ma.RESERVED:
            self.request("/api/queue/retry", {**ordinary, k: True}, 400, token=self.owner)
        self.request("/api/queue/ls?project=demo&preview_id=x", code=400)
        self.remote.assert_not_called()

    def test_me_and_minimum_client(self):
        self.assertTrue(self.request("/api/me?primary=1")["maintenance_retry"])
        self.assertFalse(self.request("/api/me", entry="public")["maintenance_retry"])
        self.assertFalse(self.request("/api/me", token=self.owner)["maintenance_retry"])
        self.board.min_client_commit = "minimum"
        with mock.patch.object(serve.DI, "client_status", return_value="below_minimum"):
            for path, body in (("preview", self.target), ("retry", {}), ("kill", {}), ("operations/operation-a", None)):
                self.request("/api/maintenance/" + path, body, serve.CL.CLIENT_OUTDATED, headers={serve.CLIENT_HEADER: "old"})
        self.remote.assert_not_called()

    def test_schema(self):
        for action in ("add", "rm", "move", "new", "pause", "retry_force"):
            self.request("/api/maintenance/preview", dict(self.target, action=action), 400)
        for bad in (dict(job=["task"]), dict(job="a,b"), dict(names=[]), dict(owner="u1"), dict(force=False), dict(all_failed=True)):
            self.request("/api/maintenance/preview", {**self.target, **bad}, 400)
        self.retry(b'{"confirmed":false,"confirmed":true}', 400)
        self.retry({"reason": "x" * 8192}, 413)
        self.remote.assert_not_called()
        body = self.confirm()
        self.retry({k: v for k, v in body.items() if k != "reason"}, 400)
        for bad in (dict(confirmed=1), dict(confirmed=False), dict(force=False), dict(all_failed=True), dict(job="next")):
            self.retry({**body, **bad}, 400)
        for reason in ("", "   ", "太短", "文" * 201, "说明\n换行", "说明\x00控制", "凭据 token=示意", "Bearer example"):
            self.retry(dict(body, reason=reason), 400)
        self.retry(b'{"confirmed":false,' + json.dumps(body).encode()[1:], 400)
        self.assertEqual(self.remote.call_count, 1)

    def test_only_failed(self):
        for name, text in (("task.verify", ""), ("task.done", ""), ("current", "task 42"),
                           ("current", "task 0 - - nodeA a1 t0 A 1 pending")):
            (self.st / name).write_text(text)
            self.preview(409)
            (self.st / name).unlink()
        self.marker.unlink()
        self.preview(409)
        self.push.assert_not_called()

    def test_stale_remote(self):
        for n, change in enumerate((lambda: self.jobs.write_text("task | false\n"), self.marker.unlink,
                                    lambda: state.save_json(self.path, dict(self.reg, added_t=123)))):
            body = self.confirm()
            change()
            if not self.marker.exists():
                self.marker.touch()
            result = self.retry(dict(body, operation_id=f"operation-{n}"), 409)
            self.assertEqual(result["result"], "rejected")
            self.assertTrue(self.marker.exists())
        self.push.assert_not_called()
        self.assertFalse(self.notices())

    def test_preview_identity_and_expiry(self):
        body = self.confirm()
        self.retry(body, 409, token=fixtures.make_token("operator"))
        with mock.patch.object(util, "now", return_value=util.now() + ma.TTL + 1):
            self.retry(body, 409)
        projects.set_owner("demo", "u2", "operator")
        self.retry(body, 409)
        self.assertEqual(self.remote.call_count, 1)
        reply = self.request("/api/maintenance/operations/operation-a")
        self.assertEqual(reply["result"], "rejected")
        self.assertEqual(self.retry(body, 409), reply)
        self.push.assert_not_called()

    def test_owner_and_admin_race(self):
        from concurrent.futures import ThreadPoolExecutor
        body = self.confirm()
        barrier = threading.Barrier(2)
        def submit(path, data, token):
            barrier.wait(timeout=5)
            return fixtures.memory_request(path, token, body=data, board=self.board)[0]
        with ThreadPoolExecutor(2) as pool:
            a = pool.submit(submit, "/api/maintenance/retry", body, self.admin)
            b = pool.submit(submit, "/api/queue/retry", dict(self.reg, host="pool:A", names=["task"]), self.owner)
        self.assertEqual(sorted([a.result(), b.result()]), [200, 409])
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.push.call_count, int(a.result() == 200))

    def test_different_preview_cannot_retry_new_failure(self):
        stale = self.confirm()
        body = self.confirm()
        self.retry(body)
        self.marker.touch()
        self.retry(dict(stale, operation_id="operation-b"), 409)
        self.assertTrue(self.marker.exists())
        self.push.assert_called_once()

    def test_preview_limit_and_admin_root(self):
        with mock.patch.object(ma.QC, "retry_registered", return_value={"failure_version": "a" * 64}):
            first = self.confirm()
            with mock.patch.object(ma, "_prepare", return_value=({}, {}, {}, "same")):
                for _ in range(256):
                    self.preview()
            self.assertEqual(len(ma._previews), 256)
            self.retry(first, 409)
        original = config.hosts_file().read_text()
        config.hosts_file().write_text(original.replace("{user}", "operator"))
        self.preview(403)
        self.remote.assert_not_called()

    def test_audit_unavailable(self):
        body = self.confirm()
        self.remote.reset_mock()
        with mock.patch.object(store, "write_transaction", side_effect=sqlite3.OperationalError()):
            self.assertEqual(self.retry(body, 503)["error_code"], "audit_unavailable")
        self.remote.assert_not_called()
        self.push.assert_not_called()
        self.assertTrue(self.marker.exists())

    def test_unknown_never_replayed(self):
        body = self.confirm()
        self.remote.reset_mock()
        self.remote.side_effect = None
        self.remote.return_value = (255, "")
        reply = self.retry(body, 502)
        self.assertEqual(reply["result"], "unknown")
        self.assertTrue(reply["maybe"])
        self.assertEqual(self.retry(body, 502), reply)
        self.remote.assert_called_once()
        self.push.assert_called_once()
        self.assertEqual(self.push.call_args.kwargs["to"], ["u1"])
        self.assertIn("结果不明", self.notices()[0]["msg"])

    def test_wait_delivery_retry(self):
        body = self.confirm()
        self.push.side_effect = [OSError(), None]
        self.assertEqual(self.retry(body)["notification"], "failed")
        with mock.patch.object(util, "now", return_value=util.now() + 180):
            ma.recover()
        self.assertEqual(self.push.call_count, 2)
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(self.remote.call_count, 2)

    def test_old_remote(self):
        self.remote.side_effect = None
        self.remote.return_value = (0, '{"need_bundle":true}')
        self.preview(409)
        self.remote.assert_called_once()

    def test_records_and_wake(self):
        path = "/p/demo/events.json"
        before = self.request(path, token=self.owner)
        self.assertFalse(before.get("global_events"))
        reply = self.retry(self.confirm())
        wake = self.notices()
        self.snap["wake"] = wake
        state.save_json(state.state_dir() / "snapshot.json", self.snap)
        self.assertTrue(waits._wake_entries("demo", set()))
        self.assertFalse(waits._wake_entries("different", set()))
        self.assertNotIn(reply["reason"], str(serve.proj_events(self.project)))
        for first in (self.owner, self.admin):
            for token in (first, self.admin, self.owner):
                row, = self.request(path, token=token)["global_events"]
                self.assertEqual(row["kind"], "project_maintenance")
                self.assertNotIn("owner_uid", row)
                for k in ("actor", "owner", "operation_id", "action", "project", "queue", "job", "reason", "result", "before", "after"):
                    self.assertEqual(row[k], reply[k])
            self.request(path, code=403, token=self.other)
        for first, second in ((self.admin, self.other), (self.other, self.admin)):
            for token in (first, second, self.owner):
                page = self.request("/records.json?project=demo&cats=1", token=token)
                self.assertEqual(reply["reason"] in str(page), token != self.other)
        projects.set_owner("demo", "u2", "operator")
        self.assertFalse(waits._wake_entries("demo", set()))
        self.assertNotIn(reply["reason"], str(self.request(path, token=self.other)))
        self.assertNotIn(reply["reason"], str(self.request("/records.json?project=demo", token=self.other)))

    def test_private_resources_and_hidden_consumers(self):
        original = config.hosts_file().read_text()
        config.hosts_file().write_text(original.replace('[pools.A]', '[pools.A]\nowner="u1"'))
        self.preview(403)
        config.hosts_file().write_text(original)
        h, = config.active_hosts()
        for extra in (dict(member_auto=True), dict(borrow={"for": ["demo"]}), dict(transport="agent"),
                      dict(standalone=True, owner="u1", users=["operator"])):
            self.assertFalse(caps.supports(caps.host_caps({**h, **extra}), "maintenance_retry")[0])
        with mock.patch.object(workerctl, "via_candidates", return_value=[dict(h, id="different")]):
            self.preview(403)
        self.snap["hosts"].append({"id": "retired", "status": {"shared_pool": "A"}})
        state.save_json(state.state_dir() / "snapshot.json", self.snap)
        self.preview(403)
        self.remote.assert_not_called()

    def test_result_and_event_recover_together(self):
        body = self.confirm()
        append = store.append_events
        def fail_once(rows, **kw):
            if rows and rows[0]["kind"] == "project_maintenance":
                write.side_effect = append
                raise sqlite3.OperationalError()
            return append(rows, **kw)
        with mock.patch.object(store, "append_events", side_effect=fail_once) as write:
            reply = self.retry(body)
        self.assertNotIn("audit_warning", reply)
        self.assertEqual(self.request("/api/maintenance/operations/operation-a"), reply)
        event, = self.request("/p/demo/events.json", token=self.owner)["global_events"]
        self.assertEqual(event["operation_id"], reply["operation_id"])
        self.push.assert_called_once()
        self.assertEqual(self.remote.call_count, 2)

    def test_recovery_and_uid(self):
        body = self.confirm()
        original = store.save_maintenance
        def interrupt(row, **kw):
            if kw.get("reserve"):
                return original(row, **kw)
            raise sqlite3.OperationalError()
        with mock.patch.object(store, "save_maintenance", side_effect=interrupt):
            self.assertIn("audit_warning", self.retry(body))
        self.remote.reset_mock()
        self.push.reset_mock()
        with users._edit() as data:
            data["users"]["u1"]["uid"] = "replacement"
        with mock.patch.object(util, "now", return_value=util.now() + 180):
            ma.recover()
        self.assertEqual(self.request("/api/maintenance/operations/operation-a")["result"], "unknown")
        self.remote.assert_not_called()
        self.push.assert_not_called()
        self.assertNotIn(body["reason"], str(self.request("/records.json?project=demo", token=self.owner)))

    def test_real_path_and_lease(self):
        for field in ("QUEUE_STATE", "QUEUE_LOGS"):
            (self.root / "jobs.env").write_text(f"{field}={self.tmp}/operator\n")
            self.preview(403)
        (self.root / "jobs.env").unlink()
        body = self.confirm()
        state.save_json(self.home / lease.FILE, dict(holder="another", renew=int(util.now()), ttl=lease.TTL))
        self.retry(body, 409)
        self.assertTrue(self.marker.exists())
        self.push.assert_not_called()

    def test_old_etag_and_same_name(self):
        self.retry(self.confirm())
        path = "/p/demo/events.json"
        _, headers, data = fixtures.memory_request(path, self.owner, board=self.board)
        self.assertIn("磁盘故障", data.decode())
        with users._edit() as d:
            d["users"]["u1"]["uid"] = "replacement"
        page = self.request(path, token=self.owner, etag=headers["ETag"])
        self.assertNotIn("磁盘故障", str(page))

    def test_public_standalone_requires_remote_lease(self):
        text = config.hosts_file().read_text().split("[pools.A]")[0].replace("share_host=true", "standalone=true")
        config.hosts_file().write_text(text + f'users=["u1"]\nuser_root_prefix="{self.tmp}/{{user}}"\n')
        projects.set_compute("demo", ["nodeA"], "u1")
        self.snapshot()
        self.target["host"] = "nodeA"
        self.snap["regs"] = [dict(host="nodeA", home=str(self.home), standalone=True, queues=[self.reg])]
        state.save_json(state.state_dir() / "snapshot.json", self.snap)
        state.save_json(self.home / "hosts/nodeA/queues" / self.path.name, self.reg)
        self.assertTrue(self.preview()["eligible"])
        (self.home / lease.FILE).unlink()
        self.preview(409)

    def test_normal_domain_and_single_host(self):
        for host in ("domain", "nodeA"):
            text = config.hosts_file().read_text().split("[pools.A]")[0]
            if "user_root_prefix" not in text:
                text += f'users=["u1"]\nuser_root_prefix="{self.tmp}/{{user}}"\n'
            config.hosts_file().write_text(text)
            projects.set_compute("demo", ["nodeA"], "u1")
            self.snapshot()
            self.assertIn("nodeA", projects.compute_scope("demo")["static_hosts"])
            self.target["host"] = host
            reg = dict(self.reg, shared="domain") if host == "domain" else self.reg
            self.snap["regs"] = [dict(host=host, home=str(self.home), queues=[reg])]
            state.save_json(state.state_dir() / "snapshot.json", self.snap)
            dest = self.home / "hosts" / host / ("shared" if host == "domain" else "queues") / self.path.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            self.path.rename(dest)
            self.path = dest
            self.assertTrue(self.preview()["eligible"])


class MaintenanceCliTest(SmallTest):
    def setUp(self):
        self.args = ["retry", "pool:A", "jobs.txt", "--project", "demo", "--root", "/example",
                     "--job", "task", "--as-maintainer", "--admin-reason", "故障已排除"]
        self.stdin = self.enterContext(mock.patch.object(sys, "stdin", io.StringIO()))
        self.enterContext(mock.patch.object(sys, "stderr", io.StringIO()))
        self.out = self.enterContext(mock.patch.object(sys, "stdout", io.StringIO()))
        self.enterContext(mock.patch.object(client, "servers", return_value=[
            {"url": "https://public.invalid"}, {"url": "https://board.lan"}]))
        self.call = self.enterContext(mock.patch.object(client, "call", side_effect=self.fake))

    def fake(self, method, path, body: dict | None = None, **kw):
        body = body or {}
        self.assertEqual(kw["only"], "https://board.lan")
        self.assertTrue(kw["admin"])
        if path.startswith("/api/me"):
            return dict(entry="lan", maintenance_retry=True)
        if path.endswith("/preview"):
            self.assertEqual(set(body), ma.PREVIEW)
            return dict(body, ok=True, actor="operator", preview_id="preview-a", effect="重新排队", owner="u1", eligible=True, status="failed", queue=body["jobs"])
        if path.endswith("/retry"):
            return dict(operation_id=body["operation_id"], actor="operator", owner="u1", host="pool:A", action="retry",
                        maybe=False, result="succeeded", ok=True, job="task", project="demo",
                        queue="jobs.txt", retried=["task"], retry_seq=1, state_id="a"*24)
        return dict(operation_id=path.split("/")[-1], result="unknown")

    def test_noninteractive_and_status(self):
        with self.assertRaises(SystemExit):
            cli.cmd_queue(self.args)
        self.call.assert_not_called()
        self.assertEqual(cli.cmd_queue([*self.args, "--confirm-maintenance", "--json"]), 0)
        oid = json.loads(self.out.getvalue())["operation_id"]
        self.assertEqual(cli.cmd_maintenance(["status", oid, "--json"]), 0)
        self.assertEqual(self.call.call_args.args, ("GET", "/api/maintenance/operations/" + oid))

    def test_incomplete_result_does_not_resubmit(self):
        def bad(method, path, body=None, **kw):
            r = self.fake(method, path, body, **kw)
            if path.endswith("/retry"):
                r.pop("state_id")
            return r
        self.call.side_effect = bad
        self.assertEqual(cli.cmd_queue([*self.args, "--confirm-maintenance", "--json"]), 3)
        self.assertEqual(self.call.call_count, 3)
        self.assertIn("operation_id", json.loads(self.out.getvalue()))

    def test_interactive_cancel_and_no_upgrade(self):
        with mock.patch.object(self.stdin, "isatty", return_value=True):
            self.assertEqual(cli.cmd_queue(self.args), 1)
        self.assertEqual(self.call.call_count, 2)
        self.call.reset_mock()
        self.call.side_effect = client.Failed(403, "无权限")
        self.assertEqual(cli.cmd_queue(self.args[:-3]), 3)
        self.call.assert_called_once()
        self.assertFalse(self.call.call_args.kwargs.get("admin"))

    @mock.patch.object(client.dist, "version", return_value="test")
    def test_duplicate_reply(self, _version):
        for path in ("/api/maintenance/retry", "/api/maintenance/kill", "/api/maintenance/preview", "/api/maintenance/operations/operation-a"):
            with self.assertRaises(ValueError):
                link.unique_reply_fields([("ok", True), ("ok", False)])
            op = mock.MagicMock()
            reply = op.open.return_value.__enter__.return_value
            reply.status, reply.headers = 200, {}
            reply.read.return_value = b'{"ok":true,"ok":false}'
            self.assertIsNone(client._once({"url": "https://board.lan", "ctx": None}, "POST", path, {}, {}, 1, op)[1])
