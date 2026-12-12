"""临时实例、命令行与平台返回字段的边界回归。"""
from __future__ import annotations

import io
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from labmon import __main__ as cli
from labmon import config, ephemeral, fleetboot, fleetops, platform, projects, serve, service, waits, workerctl
from tests import fixtures
from tests.sizes import MediumTest, SmallTest


class InputTest(SmallTest):
    def test_blank_maint(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(cli.cmd_server(["maint", "  "]), 3)
        self.assertIn("到期时间", err.getvalue())

    def test_fractional_stale_limit(self):
        for interval, minutes, seconds in [(100.25, 1, 360.75), (10, 1.125, 127.5)]:
            b = config.brief("monitor.toml", f'id="demo"\ninterval={interval}\n[alerts]\nstale_min={minutes}')
            self.assertEqual(config.stale_limit(b["interval"], b["stale_min"]), seconds)

    def test_listener_error(self):
        for cls in (serve.Server, serve.Listener):
            server = object.__new__(cls)
            with mock.patch.object(serve.ThreadingHTTPServer, "handle_error") as report:
                for exc in (BrokenPipeError(), ValueError()):
                    try:
                        raise exc
                    except Exception:
                        server.handle_error(mock.Mock(), ("127.0.0.1", 8000))
                report.assert_called_once()

    def test_created(self):
        for row in ({"createTime": "未知"}, {}, {"createTime": None}):
            self.assertEqual(fleetops._created(row), "—")
        out = io.StringIO()
        with mock.patch.object(fleetops, "boot", return_value={"demo": {"created": "未知"}}), redirect_stdout(out):
            fleetops.show_boot()
        self.assertIn("作业 — 创建", out.getvalue())

    def test_find_old(self):
        client = mock.Mock()
        slot = {"job": "demo", "pool": "pool"}
        job = {"taskName": "demo", "poolName": "pool"}
        recent = dict(job, id="a", createTime="2026-02-01")
        unknown = [dict(job, id="b", createTime="未知"), dict(job, id="c")]
        client.jobs.return_value = [*unknown, recent, dict(job, id="d", createTime="2026-01-01")]
        self.assertEqual(fleetops.find_old(client, slot, mock.Mock()), (recent, None, True))
        client.jobs.return_value = unknown[:1]
        self.assertEqual(fleetops.find_old(client, slot, mock.Mock()), (unknown[0], None, True))
        client.jobs.return_value = unknown
        self.assertIsNone(fleetops.find_old(client, slot, mock.Mock())[0])
        for count in (0, 1):
            client.jobs.return_value = [dict(job, runningCount=count, createTime="2026-02-01")]
            found, why, stopped = fleetops.find_old(client, slot, mock.Mock())
            self.assertEqual((found, stopped), (None, False))
            self.assertIn("id", why or "")
        client.roles.assert_not_called()

    def test_incomplete_clone(self):
        client = mock.Mock()
        client.specs.return_value = []
        client.volumes.return_value = [{"fullPath": "/data"}]
        client.image_repos.return_value = [{"depositoryName": "demo"}]
        client.image_tags.return_value = []
        clone = {"cloneTaskRoleVOList": [{"imageName": "demo:v1"}], "cloneStorageVolumeVOList": [{}]}
        checks = {c["item"]: c["ok"] for c in fleetboot.check(client, clone)}
        self.assertIsNone(checks["镜像"])
        self.assertIs(checks["规格"], False)
        self.assertIs(checks["挂载卷"], False)
        client.specs.assert_not_called()
        client.image_tags.assert_not_called()


class IsolatedInputTest(MediumTest):
    def setUp(self):
        self.root = fixtures.isolated(self, primary=True)

    def test_dependency_phase(self):
        projects.put_config("demo", 'id="demo"\n', {}, None, owner="alice")
        now = 1760000000.0
        job = {"status": "running", "start_ts": now, "est_min": 15}
        for phase, override in (("running", "staging"), ("staging", "running")):
            ephemeral.push({"project": "demo", "host_id": f"colab-{phase}", "instance_id": phase, "phase": phase,
                            "jobs": [dict(job, id=phase), dict(job, id=f"own-{override}", phase=override)]},
                           who="alice", t=now)
        jobs = waits.board_deps_snapshot(projects={"demo"}, t=now)["jobs"]
        for prefix in ("", "own-"):
            self.assertIsNone(jobs["demo", prefix + "staging"]["eta"])
            self.assertEqual(jobs["demo", prefix + "running"]["eta"], now + 900)

    def test_missing_push_preserves_config(self):
        with mock.patch.object(service, "_notify_root", return_value=self.root):
            service.set_user_push("alice", {"push": "ntfy", "ntfy": {"topic": "demo"}})
            path = service.user_push_file("alice")
            before = path.read_bytes()
            with self.assertRaisesRegex(config.ConfigError, "push"):
                service.set_user_push("alice", {"ntfy": {"topic": "other"}})
            self.assertEqual(path.read_bytes(), before)

    def test_read_pools_skips_missing_repo_id(self):
        client = mock.Mock()
        client.pools.return_value = client.volumes.return_value = []
        client.image_repos.return_value = [{"depositoryName": "demo"}, {"depositoryName": "ok", "id": 7}]
        client.image_tags.return_value = [{"tagName": "v1"}]
        people = {"a": {"image": "demo:v1"}, "b": {"image": "ok:v1"}}
        with mock.patch.object(fleetboot, "people", return_value=people):
            info = fleetboot.read_pools(client, {"servers": [], "private_pools": []}, mock.Mock(), 10)
        client.image_tags.assert_called_once_with(7)
        self.assertEqual(info["images"], {"ok": ["v1"]})

    def test_missing_job_id(self):
        cfg = {"servers": [], "private_pools": [], "platform": "https://example.org", "platform_user": "demo"}
        client = mock.Mock(user_id=None)
        client.jobs.return_value = [{"taskName": "alice", "poolName": "p", "runningCount": 1, "createTime": "2026-01-01"}]
        with mock.patch.object(fleetops, "login", return_value=client), mock.patch.object(fleetops, "_Run") as run, \
                mock.patch.object(fleetboot, "own_candidate_people", return_value=["alice"]), mock.patch.object(fleetboot, "read_pools"):
            fleetops.run_sync(cfg, client)
        run.return_value.done.assert_called_once()
        client.roles.assert_not_called()
        with self.assertRaisesRegex(platform.PlatformError, "id"):
            fleetops._unlisted_ports(client, cfg, client.jobs(), mock.Mock())

    def test_new_job_needs_id(self):
        client = mock.Mock()
        client.jobs.side_effect = [[], [{"taskName": "demo", "poolName": "p", "runningCount": 1}]]
        with self.assertRaisesRegex(platform.PlatformError, "id"):
            fleetops.submit_job(mock.Mock(), client, "demo", {}, "demo", "p", 0, 0)

    def test_running_names(self):
        client = mock.Mock()
        client.jobs.return_value = [{"runningCount": 1, "id": "a"}, {"runningCount": 1, "id": "b", "taskName": "demo"}]
        cfg = {"servers": [], "private_pools": []}
        with mock.patch.object(fleetboot, "ref", return_value=(None, {"cloneTaskRoleVOList": [{}]}, None)), \
                mock.patch.object(fleetboot, "taken_jobs", side_effect=StopIteration) as taken, self.assertRaises(StopIteration):
            fleetops._new_job(mock.Mock(), client, cfg, None, None, None, "p", "demo", mock.Mock())
        self.assertEqual(list(taken.call_args.args[2]), ["demo"])

    def test_cleanup_callbacks(self):
        host = {"id": "demo", "ssh": "demo", "worker_home": "/tmp/demo"}

        def run(h, cmd, *, stdin=""):
            self.assertEqual(stdin, "")
            return 0, ""

        self.assertEqual(workerctl.stop_managed_worker(host, "test", ssh_fn=run)[0], 0)
        self.assertTrue(workerctl.clear_stopped("demo", target=host, ssh_fn=run)[0])
        self.assertTrue(workerctl.clear_overrides("demo", target=host, ssh_fn=run)[0])
        self.assertEqual(workerctl.reset_hist([host], "demo", all_tags=True, ssh_fn=run)[0]["rc"], 0)
