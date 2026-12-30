"""隔离的 HTTP、快照、单次 SSH 回执、清单与审计闭环。"""
import io
import json
import sys
from unittest import mock

from labmon import __main__ as cli, caps, client, config, lease, maintenance as ma, overview
from labmon import projects, records, state, store, users, util, waits, workerctl
from labmon.worker import ops, osutil, queue
from tests import fixtures
from tests.sizes import MediumTest
from tests.test_project_maintenance import MaintenanceFixture


KILL = "/api/maintenance/kill"
PREVIEW = "/api/maintenance/preview"
STATUS = "/api/maintenance/operations/operation-a"


class MaintenanceKillTest(MaintenanceFixture, MediumTest):
    def setUp(self):
        super().setUp()
        self.marker.unlink()
        self.target["action"] = "kill"
        self.job = fixtures.running_job("task", "demo", pid=1234, root=str(self.root), queue="jobs.txt", shared="A", attempt=3)
        self.kills = self.home / "hosts/nodeA/kills.json"
        self.current = self.st / "current"
        self.current.write_text(queue.cur_line("task", 1234, self.job["t0"] - 2, "nodeA", 3) + "\n")
        self.running()

    def running(self):
        h, = config.active_hosts()
        st = fixtures.fake_status(host="nodeA", running=[self.job], shared_pools=["A"])
        entry = overview._host_entry(h, dict(status=st), None, False, None, state.state_dir(), util.now())
        overview._annotate(entry, h, [], {}, {}, util.now())
        self.assertTrue(entry["worker_up"])
        self.assertTrue(caps.supports(caps.caps_of_entry(entry), "maintenance_kill")[0])
        self.snap["hosts"] = [entry]
        state.save_json(state.state_dir() / "snapshot.json", self.snap)
        state.save_json(self.kills.with_name("status.json"), st)

    @staticmethod
    def local_ssh(h, cmd, stdin="", timeout=None):
        data = json.loads(stdin)
        res = ops.run_op(data["op"], data["spec"])
        return (0 if res["ok"] else 2), json.dumps(res)

    def test_permissions_and_route(self):
        weak = fixtures.make_token("operator", scopes=("project",))
        self.assertEqual(fixtures.memory_request(KILL, None, body={})[0], 401)
        for tok in (weak, self.owner):
            self.request(KILL, {}, 403, token=tok)
        self.request(KILL, {}, 404, entry="public")
        with users._edit() as data:
            data["users"]["operator"]["public_ops"] = True
        for path, body in ((KILL, {}), (PREVIEW, self.target), (STATUS, None)):
            self.request(path, body, 404, entry="public")
            with mock.patch.object(lease, "primary", return_value=False):
                self.request(path, body, 409)
        ordinary = dict(host="pool:A", root=str(self.root), job="task", requeue=True, project="demo")
        self.request("/api/queue/kill", ordinary, 403)
        for field in ma.RESERVED:
            self.request("/api/queue/kill", {**ordinary, field: True}, 400, token=self.owner)
        self.assertFalse(set(ordinary) & ma.RESERVED)
        projects.set_owner("demo", "operator", "operator")
        self.preview(403)
        self.remote.assert_not_called()

    def test_input_and_action(self):
        for v in (0, 1, "false", None, [], {}):
            self.request(PREVIEW, dict(self.target, requeue=v), 400)
        for fields in (dict(action="retry", requeue=False), dict(release=False), dict(actor="u1"), dict(force=True)):
            self.request(PREVIEW, dict(self.target, **fields), 400)
        self.request(KILL, b'{"confirmed":true,"confirmed":false}', 400)
        self.request(KILL, {"reason": "x" * 8192}, 413)
        self.request(KILL + "?x=1", {}, 400)
        self.remote.assert_not_called()
        body = self.confirm()
        for extra in (dict(confirmed=1), dict(requeue=True), dict(reason="abc"), dict(reason="a"*201),
                      dict(reason="token=example"), dict(operation_id="short"), dict(action="kill")):
            self.request(KILL, {**body, **extra}, 400)
        self.retry(body, 409)
        self.assertFalse(self.kills.exists())
        self.request(KILL, body)
        self.assertEqual(self.retry(body, 409)["error_code"], "operation_conflict")

    def test_retry_preview_isolated(self):
        self.target["action"] = "retry"
        self.snap["hosts"][0]["status"]["running"] = []
        state.save_json(state.state_dir() / "snapshot.json", self.snap)
        self.current.unlink()
        self.marker.touch()
        body = self.confirm()
        self.assertEqual(self.request(KILL, body, 409)["error_code"], "stale_preview")
        self.retry(body)
        self.assertEqual(self.request(KILL, body, 409)["error_code"], "operation_conflict")
        self.assertFalse(self.kills.exists())

    def check_success(self, requeue):
        preview = self.preview()
        self.assertFalse(self.kills.exists())
        self.assertIs(preview["requeue"], requeue)
        self.assertEqual(preview["status"], "running")
        self.assertEqual(preview["expires_in"], 120)
        for key in ("root", "queue", "pid", "t0", "attempt", "joint", "generation"):
            self.assertEqual(preview[key], self.job.get(key))
        body = dict(preview_id=preview["preview_id"], confirmed=True, operation_id="operation-a", reason="主机需要维护")
        with mock.patch.object(waits, "reset_retried") as reset:
            reply = self.request(KILL, body)
            reset.assert_not_called()
        self.assertEqual(reply, self.request(KILL, body))
        self.assertEqual(self.request(STATUS), reply)
        self.assertEqual(self.remote.call_count, 2)
        self.assertEqual(reply["result"], "succeeded")
        self.assertEqual((reply["before"], reply["after"]), ("running", "kill_requested"))
        self.assertNotIn("owner_uid", reply)
        self.assertNotIn("retried", reply)
        self.assertFalse(reply["dedup"])
        req, = json.loads(self.kills.read_text())
        self.assertEqual(req["by"], "operator")
        self.assertNotIn(body["reason"], str(req))
        self.assertNotIn(users.current_uid("u1"), str(req))
        self.assertIs(req["requeue"], requeue)
        event, = self.request("/p/demo/events.json", token=self.owner)["global_events"]
        for item in (event, reply, store.maintenance_rows(operation_id="operation-a")[0]):
            self.assertEqual(item["action"], "kill")
            self.assertIs(item["requeue"], requeue)
            self.assertEqual(item["actual_host"], "nodeA")
            self.assertEqual((item["actor"], item["owner"]), ("operator", "u1"))
        self.assertNotIn("owner_uid", event)
        self.push.assert_called_once()
        self.assertEqual(self.push.call_args.kwargs["severity"], "info")
        self.assertEqual(self.push.call_args.kwargs["to"], ["u1"])
        self.assertEqual(self.push.call_args.kwargs["maintenance"]["owner_uid"], users.current_uid("u1"))
        notice, = self.notices()
        self.assertEqual(notice["owner_uid"], users.current_uid("u1"))
        for word in ("operator", "nodeA", "task", body["reason"], "终止并重排" if requeue else "不重排"):
            for msg in (event["msg"], notice["msg"], self.push.call_args.args[0][0]):
                self.assertIn(word, msg)
        self.assertNotIn(body["reason"], str(self.request("/records.json?project=demo", token=self.other)))

    def test_stop(self):
        self.check_success(False)

    def test_requeue(self):
        self.target["requeue"] = True
        self.check_success(True)

    def test_dedup_and_pending(self):
        body = self.confirm()
        self.request(KILL, body)
        old = self.kills.read_bytes()
        reply = self.request(KILL, dict(self.confirm(), operation_id="operation-b"))
        self.assertTrue(reply["dedup"])
        self.assertEqual((reply["wake"], reply["notification"]), ("skipped", "skipped"))
        self.target["requeue"] = True
        reply = self.request(KILL, dict(self.confirm(), operation_id="operation-c"), 409)
        self.assertEqual(reply["error_code"], "kill_pending")
        self.assertEqual(self.kills.read_bytes(), old)
        self.target["requeue"] = False
        actor = fixtures.make_token("another")
        pv = self.request(PREVIEW, self.target, token=actor)
        reply = self.request(KILL, dict(body, preview_id=pv["preview_id"], operation_id="operation-d"), 409, token=actor)
        self.assertEqual(reply["error_code"], "kill_pending")
        self.assertEqual(self.kills.read_bytes(), old)
        self.push.assert_called_once()
        self.assertEqual(len(self.notices()), 1)

    def test_pid_reuse_is_not_dedup(self):
        self.request(KILL, self.confirm())
        self.job["t0"] += 1
        self.job["attempt"] += 1
        self.current.write_text(queue.cur_line("task", 1234, self.job["t0"], "nodeA", 4))
        self.running()
        r = self.request(KILL, dict(self.confirm(), operation_id="operation-b"))
        self.assertFalse(r["dedup"])
        old, new = json.loads(self.kills.read_text())
        self.assertEqual(old["pid"], new["pid"])
        self.assertNotEqual(old["t0"], new["t0"])
        from labmon.worker.core import Worker
        worker = object.__new__(Worker)
        worker.host = "nodeA"
        job = dict(self.job, q=dict(self.reg, shared="A"))
        self.assertFalse(worker._match_kill_req(job, old))
        self.assertTrue(worker._match_kill_req(job, new))
        self.assertFalse(worker._match_kill_req(dict(job, gang="team"), new))

    def test_invalid_jobs_and_changed_instance(self):
        original = self.job.copy()
        for change in (dict(group="team"), dict(gang="pair"), dict(gn=2), dict(gang_with=[["nodeB", "peer"]]),
                       dict(kind="slot"), dict(hold=True), dict(killing=True), dict(fenced=True), dict(pending_start=True),
                       dict(t0=None), dict(attempt=None), dict(queue="else.txt"), dict(shared="B"), dict(timeout_hit={"t": 1})):
            self.job = dict(original, **change)
            self.running()
            self.preview(409)
        self.remote.assert_not_called()
        for n, change in enumerate((dict(pid=2345), dict(t0=original["t0"]+0.1), dict(attempt=4), dict(root="/else"))):
            self.job = original
            self.running()
            body = dict(self.confirm(), operation_id=f"operation-{n}")
            self.job = dict(original, **change)
            self.running()
            self.request(KILL, body, 409)
        self.assertFalse(self.kills.exists())
        self.push.assert_not_called()

    def test_remote_changed_with_same_board_snapshot(self):
        status = self.kills.with_name("status.json")
        for n, change in enumerate((dict(t0=self.job["t0"]+0.1), dict(gang="pair"), dict(attempt=4), dict(killing=True))):
            self.running()
            body = dict(self.confirm(), operation_id=f"operation-{n}")
            state.save_json(status, fixtures.fake_status(host="nodeA", running=[dict(self.job, **change)]))
            self.request(KILL, body, 409)
        self.running()
        body = self.confirm()
        self.current.write_text(queue.cur_line("task", 1234, self.job["t0"], "nodeA", 4))
        self.request(KILL, body, 409)
        self.current.unlink()
        self.preview(409)
        self.assertFalse(self.kills.exists())
        self.push.assert_not_called()

    def test_public_standalone(self):
        text = config.hosts_file().read_text().split("[pools.A]")[0].replace("share_host=true", "standalone=true")
        config.hosts_file().write_text(text + f'users=["u1"]\nuser_root_prefix="{self.tmp}/{{user}}"\n')
        projects.set_compute("demo", ["nodeA"], "u1")
        self.initial = records.told()
        self.target["host"] = "nodeA"
        self.job.update(shared=None, attempt=None)
        self.snap["regs"] = [dict(host="nodeA", home=str(self.home), standalone=True, queues=[self.reg])]
        state.save_json(self.home / "hosts/nodeA/queues" / self.path.name, self.reg)
        self.current.write_text(queue.cur_line("task", 1234, self.job["t0"], "nodeA"))
        self.running()
        self.check_success(False)

    def test_remote_gang_and_exit(self):
        self.jobs.write_text("task | true # gang=pair:2\n")
        self.preview(409)
        self.jobs.write_text("task | true\n")
        body = self.confirm()
        (self.st / "task.a3.rc").write_text("0")
        self.request(KILL, body, 409)
        self.assertFalse(self.kills.exists())

    def test_private_pool_and_lease(self):
        original = config.hosts_file().read_text()
        config.hosts_file().write_text(original.replace('[pools.A]', '[pools.A]\nowner="u1"'))
        self.preview(403)
        config.hosts_file().write_text(original)
        h, = config.active_hosts()
        for extra in (dict(member_auto=True), dict(borrow={"for": ["demo"]}), dict(transport="agent"),
                      dict(standalone=True, owner="u1", users=["operator"])):
            self.assertFalse(caps.supports(caps.host_caps({**h, **extra}), "maintenance_kill")[0])
        self.remote.assert_not_called()
        body = self.confirm()
        (self.home / lease.FILE).unlink()
        self.request(KILL, body, 409)
        self.assertFalse(self.kills.exists())

    def test_ttl_token_and_owner(self):
        body = self.confirm()
        self.request(KILL, body, 409, token=fixtures.make_token("operator"))
        with mock.patch.object(util, "now", return_value=util.now() + 121):
            self.request(KILL, body, 409)
        projects.set_owner("demo", "u2", "operator")
        self.request(KILL, body, 409)
        self.remote.assert_called_once()
        self.push.assert_not_called()

    def test_corrupt_and_locked(self):
        for n, content in enumerate(("", "[", "{}", "[{}]", "[null]")):
            self.kills.write_text(content)
            body = dict(self.confirm(), operation_id=f"operation-{n}")
            self.assertEqual(self.request(KILL, body, 409)["result"], "rejected")
            self.assertEqual(self.kills.read_text(), content)
        self.kills.write_text("[]")
        body = self.confirm()
        lock = osutil.lock_file

        def fail_kill_lock(fh, **kw):
            if fh.name.endswith("kills.json.lock"):
                raise OSError()
            return lock(fh, **kw)

        with mock.patch.object(osutil, "lock_file", side_effect=fail_kill_lock):
            self.assertFalse(self.request(KILL, body, 409)["maybe"])
        with mock.patch.object(osutil, "read_kills", side_effect=OSError()):
            self.request(KILL, dict(self.confirm(), operation_id="operation-read"), 409)
        self.assertEqual(self.kills.read_text(), "[]")
        self.push.assert_not_called()

    def test_old_remote_and_incomplete_receipts(self):
        self.remote.side_effect = None
        self.remote.return_value = (0, '{"need_bundle":true}')
        self.preview(409)
        self.remote.assert_called_once()
        self.remote.side_effect = self.local_ssh
        body = self.confirm()
        self.remote.reset_mock()

        def lost(*args, **kw):
            rc, out = self.local_ssh(*args, **kw)
            self.assertEqual(rc, 0)
            return 0, json.dumps(dict(json.loads(out), operation_id="wrong-id"))

        self.remote.side_effect = lost
        self.assertTrue(self.request(KILL, body, 502)["maybe"])
        self.assertTrue(self.kills.exists())
        self.remote.assert_called_once()

    def test_lost_receipt_no_replay(self):
        self.target["requeue"] = True
        body = self.confirm()
        self.remote.reset_mock()

        def lost(*args, **kw):
            self.local_ssh(*args, **kw)
            return 255, ""

        self.remote.side_effect = lost
        self.push.side_effect = OSError()
        h, = config.active_hosts()
        with mock.patch.object(workerctl, "via_candidates", return_value=[h, dict(h, id="nodeB")]):
            reply = self.request(KILL, body, 502)
        self.assertTrue(self.kills.exists())
        self.assertEqual((reply["result"], reply["after"], reply["maybe"]), ("unknown", "unknown", True))
        self.assertEqual(reply, self.request(KILL, body, 502))
        self.assertEqual(reply, self.request(STATUS))
        self.assertEqual(self.push.call_args.kwargs["severity"], "warn")
        self.assertIn("终止并重排", self.push.call_args.args[0][0])
        projects.set_owner("demo", "u2", "operator")
        with mock.patch.object(util, "now", return_value=util.now()+180):
            ma.recover()
        self.remote.assert_called_once()
        self.push.assert_called_once()
        self.assertEqual(self.request(STATUS)["notification"], "skipped")
        self.assertNotIn(body["reason"], str(self.request("/p/demo/events.json", token=self.other)))

    def test_recovery_after_interrupted_writeback(self):
        import sqlite3
        body = self.confirm()
        save = store.save_maintenance

        def stop(row, **kw):
            if kw.get("reserve"):
                return save(row, **kw)
            raise sqlite3.OperationalError()

        with mock.patch.object(store, "save_maintenance", side_effect=stop):
            self.assertIn("audit_warning", self.request(KILL, body))
        self.assertTrue(self.kills.exists())
        self.remote.reset_mock()
        with mock.patch.object(util, "now", return_value=util.now() + 180):
            ma.recover()
        self.assertEqual(self.request(STATUS)["result"], "unknown")
        self.assertEqual(self.push.call_args.kwargs["severity"], "warn")
        self.assertEqual(len(self.notices()), 1)
        self.remote.assert_not_called()

    def test_account_recreated_before_delivery(self):
        body = self.confirm()
        send = ma._deliver
        with mock.patch.object(ma, "_deliver") as delayed:
            self.request(KILL, body)
        with users._edit() as data:
            data["users"]["u1"]["uid"] = "new-id"
        send(delayed.call_args.args[0])
        self.push.assert_not_called()
        self.assertEqual(self.notices(), [])
        self.assertNotIn(body["reason"], str(self.request("/records.json?project=demo", token=self.owner)))

    def test_cli(self):
        args = ["kill", "pool:A", "task", "--project", "demo", "--root", str(self.root)]
        flags = ["--as-maintainer", "--jobs", "jobs.txt", "--admin-reason", "主机即将维护"]
        out = self.enterContext(mock.patch.object(sys, "stdout", io.StringIO()))
        self.enterContext(mock.patch.object(sys, "stderr", io.StringIO()))
        stdin = self.enterContext(mock.patch.object(sys, "stdin", io.StringIO("n\n")))
        url = "https://board.invalid"
        self.enterContext(mock.patch.object(client, "maintenance_primary", return_value=url))

        def call(method, path, body=None, **kw):
            self.assertTrue(kw["admin"])
            self.assertEqual(kw["only"], url)
            return self.request(path, body)

        send = self.enterContext(mock.patch.object(client, "call", side_effect=call))
        with self.assertRaises(SystemExit):
            cli.cmd_queue(args + flags)
        for bad in ([*flags, "--release"], [*flags[:1], *flags[3:]], flags[1:], [*flags[:3], "--reason", "主机即将维护"]):
            with self.assertRaises(SystemExit):
                cli.cmd_queue([*args, *bad, "--confirm-maintenance"])
        send.assert_not_called()
        with mock.patch.object(stdin, "isatty", return_value=True):
            self.assertEqual(cli.cmd_queue(args + flags), 1)
        self.assertFalse(self.kills.exists())
        self.assertEqual(cli.cmd_queue(args + flags + ["--requeue", "--confirm-maintenance", "--json"]), 0)
        r = json.loads(out.getvalue())
        self.assertTrue(r["requeue"])
        self.assertEqual(r["after"], "kill_requested")
        self.assertEqual(set(send.call_args.args[2]), ma.SUBMIT)
        self.assertEqual(cli.cmd_maintenance(["status", r["operation_id"]]), 0)
        send.reset_mock()
        send.side_effect = client.Failed(403, "无权限")
        self.assertEqual(cli.cmd_queue(args), 3)
        send.assert_called_once()
        self.assertFalse(send.call_args.kwargs.get("admin"))
