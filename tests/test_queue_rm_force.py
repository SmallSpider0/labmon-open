"""共享清单强制移除的离线回归。"""
import contextlib
import io
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from labmon import __main__ as CLI
from labmon import caps, config, overview, projects, serve, state, store, users, workerctl
from labmon import queuectl as QC
from labmon.worker import ops, queue
from labmon.worker.core import Worker
from tests.fixtures import make_token
from tests.sizes import SmallTest


class QueueRmForceTest(SmallTest):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.jobs = self.root / "jobs.txt"
        self.state = self.root / "results" / "_queue"
        self.jobs.write_text("# labmon: par=3\njob_1 | true\njob_2 | true # after=job_1\njob_3 | true\n")
        self.cfg = {"root": str(self.root), "jobs": self.jobs.name, "project": "demo-a",
                    "names": ["job_1"], "shared": True, "force": True}
        self.q = {"jobs_path": str(self.jobs), "state": str(self.state), "shared": "demo"}
        for name, host in (("job_1", "srv-a"), ("job_2", "srv-b")):
            self.assertEqual(queue.claim(self.q, name, host, 1700000000), (1, None))
            self.assertTrue(queue.confirm_claim(self.q, name, host, 1, 1234))
        self.marks = ["job_1.a1.rc", "job_1.failed", "job_1.rc", "job_2.verify"]
        for mark in self.marks:
            (self.state / mark).write_text("137\n")

    def rm(self, **opts):
        return ops.run_op("queue_rm", {**self.cfg, **opts})

    def on_disk(self):
        paths = [self.jobs, *sorted(self.state.iterdir())]
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}

    def test_force_cascade_previews_then_removes_and_fences(self):
        before = self.on_disk()
        preview = self.rm(cascade_after=True, dry_run=True)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["removed"], ["job_1", "job_2"])
        self.assertEqual(preview["cascaded"], ["job_2"])
        self.assertEqual(preview["cleaned_marks"], self.marks)
        self.assertEqual(preview["forced"], [
            {"name": "job_1", "host": "srv-a", "attempt": "a1", "rc": "137"},
            {"name": "job_2", "host": "srv-b", "attempt": "a1"},
        ])
        self.assertEqual(self.on_disk(), before)

        self.assertEqual(self.rm(cascade_after=True), {**preview, "dry_run": False})
        self.assertCountEqual(self.state.iterdir(), [self.state / "attempts.json", self.state / ".labmon-control"])
        self.assertTrue((self.state / ".labmon-control").read_text().isdigit())
        self.assertEqual(self.jobs.read_text(), "# labmon: par=3\njob_3 | true\n")
        self.assertEqual((self.state / "attempts.json").read_text(), '{"job_1": 1, "job_2": 1}')
        self.assertFalse(queue.holds(self.q, "job_1", 1234, "srv-a", 1))
        self.assertFalse(queue.confirm_claim(self.q, "job_1", "srv-a", 1, 1234))
        # 旧主机回连后走正常共享车道检查，本机进程的信号出口用替身。
        old_worker = object.__new__(Worker)
        old_worker.host = "srv-a"
        old_job = {"name": "job_1", "pid": 1234, "attempt": 1}
        old_worker.lane = lambda _: [old_job]
        old_worker.alive_job = mock.Mock(return_value=True)
        old_worker.begin_kill = mock.Mock(return_value=True)
        old_worker.qlog = old_worker.event = mock.Mock()
        old_worker.shared_round({**self.q, "key": "demo", "drain": True}, [])
        self.assertTrue(old_job["fenced"])
        self.assertEqual(old_worker.begin_kill.call_args.args[:3], (old_job, True, "隔离"))
        self.jobs.write_text(self.jobs.read_text() + "job_1 | true\n")
        self.assertEqual(queue.claim(self.q, "job_1", "srv-b", 1700000001), (2, None))
        self.assertFalse(queue.settle(self.q, "job_1", 1234, "srv-a", 1,
                                      [(ext, "") for ext in (".done", ".failed", ".verify")]))
        self.assertTrue(queue.holds(self.q, "job_1", 0, "srv-b", 2))
        self.assertEqual(list(self.state.glob("job_1.*")), [])

    def test_force_refuses_live_direct_or_cascade_and_nonshared(self):
        before = self.on_disk()
        for host in ("srv-a", "srv-b"):
            with self.subTest(host=host):
                res = self.rm(cascade_after=True, alive=[host])
                self.assertEqual(res["code"], 409)
                self.assertIn(host, res["error"])
                self.assertIn("labmon queue kill", res["error"])
        res = self.rm(names=["job_3"], shared=False)
        self.assertEqual(res["code"], 409)
        self.assertIn("共享清单", res["error"])
        self.assertEqual(self.on_disk(), before)

    def test_force_rejects_current_row_without_claim_identity(self):
        (self.state / "current").write_text("job_2 1234 2026-12-03 10:00:00\n")
        before = self.on_disk()
        res = self.rm(names=["job_2"])
        self.assertEqual(res["code"], 409)
        self.assertIn("job_2", res["error"])
        self.assertEqual(self.on_disk(), before)

    def test_force_removes_only_selected_claim(self):
        res = self.rm(names=["job_2"], alive=["srv-a"])
        self.assertEqual(res["removed"], ["job_2"])
        self.assertEqual(res["forced"], [{"name": "job_2", "host": "srv-b", "attempt": "a1"}])
        self.assertTrue(queue.holds(self.q, "job_1", 1234, "srv-a", 1))
        self.assertFalse(queue.holds(self.q, "job_2", 1234, "srv-b", 1))

    def test_control_plane_preview_audit_and_cli(self):
        target = {"host": "pool:demo", "home": None, "root": str(self.root), "jobs": self.jobs.name, "shared": "demo"}

        def remote(host, home, op, spec, **kwargs):
            self.assertEqual(spec["alive"], ["srv-b"])
            return ops.run_op(op, spec)

        def call(method, path, body):
            self.assertEqual((method, path), ("POST", "/api/queue/rm"))
            self.assertIs(body["force"], True)
            return QC.rm_jobs(None, body["project"], body["host"], body["jobs"], body["names"],
                              force=body["force"], dry_run=body.get("dry_run", False), snap={})

        argv = ["rm", "pool:demo", "jobs.txt", "--project", "demo-a", "--job", "job_1", "--force"]
        self.jobs.write_text("job_1 | true\njob_2 | true\n")
        with (
            mock.patch.object(QC, "_resolve_reg", return_value=target),
            mock.patch.object(QC.PO, "live_hosts", return_value={"srv-b"}),
            mock.patch.object(QC, "_snap_running_names", side_effect=AssertionError),
            mock.patch.object(QC, "_run_remote", side_effect=remote),
            mock.patch.object(QC.LS, "need"),
            mock.patch.object(QC, "log_events") as audit,
            mock.patch.object(CLI, "_call", side_effect=call),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(CLI.cmd_queue(argv + ["--dry-run"]), 0)
            self.assertIn("将强制作废认领并移除", out.getvalue())
            self.assertIn("srv-a，a1", out.getvalue())
            audit.assert_not_called()
            out.seek(0)
            out.truncate(0)
            self.assertEqual(CLI.cmd_queue(argv + ["--json"]), 0)
            forced = json.loads(out.getvalue())["forced"]
            self.assertEqual(forced, [{"name": "job_1", "host": "srv-a", "attempt": "a1", "rc": "137"}])
            event, = audit.call_args.args[0]
            self.assertEqual((event["kind"], event["action"], event["forced"]), ("queue_edit", "rm_force", forced))

    def test_queue_query_without_request_path(self):
        handler = object.__new__(serve.Handler)
        path = "/api/queue/ls"
        route = serve.route_of("GET", path)
        who = users.Ident("demo-user", "user", frozenset({"read"}), "token", "demo-key")
        with mock.patch.object(users, "need_project_read") as check:
            self.assertTrue(handler._own_queue(route, path + "?project=demo-a", who))
            check.assert_called_once_with(who, "demo-a")
        reserved = path + "?project=demo-a&as_maintainer="
        with self.assertRaisesRegex(users.Denied, "运维代操作字段"):
            handler._own_queue(route, reserved, who)
        handler.path = reserved
        with self.assertRaisesRegex(users.Denied, "运维代操作字段"):
            handler._own_queue(route, path, who)

    def test_orphan_pool_api_removes_returned_claim(self):
        hosts_path = self.root / "hosts.toml"
        self.jobs.write_text("job_1 | true\njob_2 | true\n")
        self.addCleanup(store.close_all)
        who = users.Ident("demo-user", "user", frozenset({"project"}), "token", "demo-key")
        path = "/api/queue/rm"
        body = {"project": "demo-a", "host": "pool:demo", "jobs": self.jobs.name, "names": ["job_1"]}
        handler = object.__new__(serve.Handler)
        handler._matched_route = serve.route_of("POST", path)
        handler._json = mock.Mock()
        wake = mock.Mock()
        handler.server = SimpleNamespace(board=SimpleNamespace(overview=SimpleNamespace(wake=wake)))

        def request(**flags):
            handler._body = lambda: {**body, **flags}
            self.assertTrue(handler._own_queue(handler._matched_route, path, who))
            handler._api(path, who)
            return handler._json.call_args.args

        def local_ssh(host, command, stdin):
            self.assertEqual(host["id"], "srv-b")
            req = json.loads(stdin)
            self.assertEqual(req["spec"]["alive"], ["srv-b"])
            return 0, json.dumps(ops.run_op(req["op"], req["spec"]))

        with (
            mock.patch.dict(os.environ, {"LABMON_STATE": str(self.root / "board"), "LABMON_HOSTS": str(hosts_path)}),
            mock.patch.object(workerctl, "ssh", side_effect=local_ssh),
            mock.patch.object(serve, "log"),
        ):
            self.orphan_snapshot(who)
            self.assertEqual(request()[0], 409)
            self.assertEqual(request(force="true")[0], 400)
            self.assertEqual(request(force=1)[0], 400)
            self.assertEqual(request(dry_run="false")[0], 400)
            self.assertEqual(request(cascade_after=1)[0], 400)
            before = self.on_disk()
            code, preview = request(force=True, dry_run=True)
            self.assertEqual(code, 200, preview)
            self.assertTrue(preview["dry_run"])
            self.assertEqual(self.on_disk(), before)
            wake.set.assert_not_called()
            code, result = request(force=True)
            self.assertEqual(code, 200, result)
            self.assertEqual(result["removed"], ["job_1"])
            self.assertIn("已强制作废认领并移除", result["out"])
            self.assertEqual(result["forced"], [{"name": "job_1", "host": "srv-a", "attempt": "a1", "rc": "137"}])
            wake.set.assert_called_once()

    def orphan_snapshot(self, who):
        make_token(who.name, role="user", scopes=("project",))
        config.hosts_file().write_text(
            '[[hosts]]\nid = "srv-a"\nreturned = "2026-12-03 10:00:00"\n'
            f'worker_home = "{self.root}"\n'
            '[[hosts]]\nid = "srv-b"\nssh = "srv-b.example.invalid"\nusers = ["demo-user"]\n'
            f'worker_home = "{self.root}"\n',
        )
        projects.put_config("demo-a", 'id = "demo-a"\n', owner=who.name)
        entries = []
        for raw in config.all_hosts():
            host = config.host_defaults(raw)
            entry = overview._host_entry(host, None, None, False, None, state.state_dir(), 1700000000, pool_map={})
            self.assertEqual(caps.host_caps(host), caps.caps_of_entry(entry))
            if host["id"] == "srv-a":
                entry["status"] = {"running": [
                    {"project": "demo-a", "name": "job_1", "root": str(self.root),
                     "queue": self.jobs.name, "shared": "demo"},
                ]}
            entries.append(entry)
        state.save_json(state.state_dir() / "snapshot.json", {
            "hosts": entries,
            "regs": [{"host": "pool:demo", "home": str(self.root), "queues": [
                {"project": "demo-a", "root": str(self.root), "jobs": self.jobs.name, "shared": "demo"},
            ]}],
        })
