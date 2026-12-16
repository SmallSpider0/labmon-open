"""合成 Google API、真实供给端心跳和权限回执。"""
from __future__ import annotations

import json
import os
import ssl
from unittest.mock import patch

from labmon import agent, colab_drive as drive, colab_drive_setup as setup, colab_drive_sync as sync
from labmon import colab_host as host, colabpool as pool, users
from tests import fixtures
from tests.sizes import MediumTest
from tests.test_colab_drive import FakeDriveState, _make_drive_opener


class MemoryDrive(FakeDriveState):
    def __init__(self):
        super().__init__()
        self.faults.append(self.service)
        self.permissions = {}
        self.enabled = True
        self.creates = 0
        self.projects = True
        self.lost = False

    def meta_of(self, item):
        return dict(super().meta_of(item), parents=item["parents"], capabilities=dict(canAddChildren=True, canShare=True))

    def service(self, method, url, headers, body):
        def result(**data):
            return 200, json.dumps(data).encode(), {}
        if "projects:search" in url:
            if not self.projects:
                return result()
            if "pageToken=next" in url:
                return result(projects=[dict(name="projects/123", projectId="demo-test", state="ACTIVE")])
            return result(nextPageToken="next")
        if "serviceusage" in url:
            if method == "POST":
                self.enabled = True
                return result(name="operations/synthetic")
            if "operations/" in url:
                return result(done=True)
            return result(state="ENABLED" if self.enabled else "DISABLED")
        if "/about?" in url:
            return result(user={"permissionId": "owner"})
        if "/permissions" not in url:
            return None
        if method == "GET":
            fid = url.split("/permissions")[0].split("/")[-1]
            if self.items[fid]["name"] == "users":
                return result(permissions=[])
            if "pageToken=next" not in url:
                return result(nextPageToken="next")
            return result(permissions=list(self.permissions.values()))
        if method == "DELETE":
            self.permissions.pop("key")
            return 204, b"", {}
        self.creates += 1
        self.permissions["key"] = dict(json.loads(body), id="key")
        if self.lost:
            self.lost = False
            raise ssl.SSLError("模拟响应丢失")
        return result(id="key")


class DriveSetupTest(MediumTest):
    pid = "colab:alpha"

    def setUp(self):
        tmp = fixtures.isolated(self)
        self.enterContext(patch.dict(os.environ, LABMON_CONFIG_DIR=str(tmp)))
        self.fake = MemoryDrive()
        self.provider = drive.DriveAuthProvider(credential_source=self.source, opener=_make_drive_opener(self.fake))
        self.setup = setup.DriveSetup(self.pid, provider=self.provider)

    def source(self):
        return dict(access_token="tok-valid-1", expires_at=3000000000,
                    granted_scopes=["https://www.googleapis.com/auth/drive.file"])

    def test_scopes_and_vm_boundary(self):
        for scope, expected in (("drive", "full"), ("drive.file", "app_only"), ("drive.readonly", "none"),
                                ("drive.metadata", "none"), ("cloud-platform", "none")):
            self.assertEqual(drive.drive_scope_level("https://www.googleapis.com/auth/"+scope), expected)
        with self.assertRaises(drive.DriveAuthError):
            self.provider.export_vm_auth()
        data = self.source()
        self.provider.credential_source = lambda: data
        data.pop("granted_scopes")
        self.assertEqual(self.setup.probe()["drive_setup_code"], "scope_unknown")
        self.assertFalse(self.fake.requests)

    def test_discovery_enable_and_headers(self):
        self.fake.projects = False
        self.assertEqual(self.setup.probe()["drive_setup_code"], "no_project")
        self.fake.projects = True
        self.fake.enabled = False
        report = self.setup.probe()
        self.assertEqual(report["drive_setup_code"], "api_disabled")
        self.assertFalse(self.fake.enabled)
        ready = self.setup.probe(project=report["project"], enable=True)
        self.assertTrue(ready["drive_share_ready"])
        self.assertEqual(ready["drive_scope_level"], "app_only")
        self.assertEqual(self.setup.path.stat().st_mode & 0o777, 0o600)
        config = self.setup.path.read_text(encoding="utf-8")
        self.assertNotIn("tok-valid", config)
        self.assertIn("demo-test", config)
        self.assertTrue(all(h.get("x-goog-user-project") == "demo-test"
                            for _, url, h in self.fake.requests if "/drive/v3/" in url))
        self.assertFalse(self.fake.creates)

    def test_directory_identity_and_shortcut(self):
        self.assertTrue(self.setup.probe()["drive_share_ready"])
        client = self.setup.client
        parent = self.setup.users_id
        fid = client.strict_folder(parent, "beta")
        self.fake.add_folder(parent, "beta")
        self.fake.add_shortcut(parent, "alias", fid, sync.FOLDER_MIME)
        for name in ("alias", "beta", "missing"):
            with self.assertRaises(sync.DriveSyncError):
                client.strict_folder(parent, name, bound=fid)
        self.assertFalse(self.fake.creates)

    def test_permission_retry_and_external(self):
        self.setup.probe()
        client = self.setup.client
        client.sleep = lambda _: None
        self.fake.lost = True
        fid = client.strict_folder(self.setup.users_id, "beta")
        email = "beta@example.org"
        self.assertTrue(client.ensure_user_writer(fid, email)["managed_permission"])
        self.assertFalse(client.ensure_user_writer(fid, email)["managed_permission"])
        self.assertEqual(self.fake.creates, 1)
        self.assertTrue(client.remove_user_permission(fid, "key", email=email, managed=False)["external_access"])
        self.fake.permissions["key"]["permissionDetails"] = [dict(inherited=True)]
        with self.assertRaises(sync.DriveSyncError):
            client.remove_user_permission(fid, "key", email=email, managed=True)
        self.assertTrue(self.fake.permissions)

    def test_provider_to_board_round_trip(self):
        fixtures.add_account("alpha", "admin", t=100)
        fixtures.add_account("beta", "user", t=100)
        fixtures.join_colab_pool(self.pid, "beta", who="alpha")
        def request(base, method, path, body, timeout):
            handler = pool.handle_provider_heartbeat if path.endswith("heartbeat") else pool.handle_provider_ack
            return 200, handler(self.pid, body, provider_id="local")
        daemon = host.ColabHostDaemon(pool_id=self.pid, urls=["https://board.invalid"], token="synthetic",
                                      drive_auth=self.provider, requester=request)
        daemon.sharing.probe()
        daemon.send_heartbeat(sessions=[])
        self.assertEqual(agent.provider_status(self.pid)["drive_scope_level"], "app_only")
        cmd, = agent.provider_poll(self.pid, timeout=0)["commands"]
        self.assertNotIn("@example.org", agent._provider_outbox_file(self.pid).read_text(encoding="utf-8"))
        ack = daemon.handle_command(cmd)
        self.assertTrue(ack["ok"])
        daemon.handle_command(cmd)
        self.assertEqual(self.fake.creates, 1)
        self.assertNotIn("@example.org", daemon.state.path.read_text(encoding="utf-8"))
        who = users.Ident("beta", "user", frozenset(["read"]), "token", "session")
        rows = pool.overview_pools_for_user(who)
        row = next(p for p in rows if p["pool_id"] == self.pid)
        self.assertTrue(row["drive_share_ready"])
        self.assertEqual(row["my_drive"]["state"], "shared")
        self.assertNotIn("webViewLink", row["my_drive"])
        pool.leave_pool(self.pid, who=who)
        daemon.send_heartbeat(sessions=[])
        cmd, = agent.provider_poll(self.pid, timeout=0)["commands"]
        self.assertTrue(daemon.handle_command(cmd)["ok"])
        self.assertFalse(self.fake.permissions)
        self.assertIn(ack["folder_id"], self.fake.items)

    def test_rclone_respects_scope_and_root(self):
        data = dict(access_token="tok-valid-1", scope="https://www.googleapis.com/auth/drive", expiry="2099-01-01T00:00:00Z")
        root = self.fake.add_folder("root", "指定根")
        provider = drive.DriveAuthProvider(remote="demo", rclone_conf=self.setup.path.with_suffix(".conf"),
            env={"RCLONE_CONFIG_DEMO_TYPE": "drive", "RCLONE_CONFIG_DEMO_TOKEN": json.dumps(data),
                 "RCLONE_CONFIG_DEMO_ROOT_FOLDER_ID": root}, opener=_make_drive_opener(self.fake))
        service = setup.DriveSetup(self.pid, provider=provider, remote="demo")
        report = service.probe()
        self.assertTrue(report["drive_share_ready"])
        self.assertEqual(report["drive_scope_level"], "full")
        self.assertEqual(provider.export_vm_auth()["root_folder_id"], root)
        self.assertTrue(self.fake.children_named(root, "labmon_pool"))
        self.assertFalse(any("projects:search" in url for _, url, _ in self.fake.requests))

    def test_setup_cli_and_local_pull(self):
        import contextlib
        import io
        from labmon import __main__ as cli, client
        self.fake.projects = False
        with patch.object(drive, "DriveAuthProvider", return_value=self.provider), contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(cli.cmd_colab(["drive-setup", "--pool", self.pid, "--json"]), 1)
        report = json.loads(stdout.getvalue())
        self.assertEqual(len(report["links"]), 2)
        data = dict(pools=[dict(pool_id=self.pid, my_drive=dict(state="shared", folder_id="folder"))])
        with patch.object(client, "call", return_value=data):
            payload = dict(remote_spec="projects/demo", ckpt_remote_spec="")
            with self.assertRaises(drive.DriveAuthError):
                drive._personal_pull(self.pid, payload, self.provider)
            self.provider.credential_source = lambda: dict(self.source(), scope="https://www.googleapis.com/auth/drive")
            self.provider.local_auth(force_refresh=True)
            drive._personal_pull(self.pid, payload, self.provider)
            self.assertEqual(payload["root_folder_id"], "folder")
            self.assertEqual(payload["remote_spec"], "projects/demo")
            for invalid in ("../escape", "/absolute", "demo:other"):
                with self.assertRaises(sync.DriveSyncError):
                    drive._personal_pull(self.pid, dict(payload, remote_spec=invalid), self.provider)

    def test_provider_restart_and_pending_ack(self):
        self.setup.probe()
        state = host.ProviderLocalState(host.default_host_state_path(self.pid), self.pid)
        fid = self.setup.client.strict_folder(self.setup.users_id, "beta")
        state.drive_attempt("job", fid)
        self.fake.permissions["key"] = dict(type="user", id="key", role="writer", emailAddress="beta@example.org")
        state = host.ProviderLocalState(state.path, self.pid)
        ack = self.setup.execute("drive_grant", dict(user="beta", google_email="beta@example.org"), state, "job")
        self.assertTrue(ack["managed_permission"])
        self.assertFalse(self.fake.creates)
        state.queue_pending_ack("job", ack, now=100)
        state = host.ProviderLocalState(state.path, self.pid)
        self.assertEqual(len(state.pending_ack_items(drive=True)), 1)
        self.assertEqual(state.pending_ack_items(), [])
        self.assertFalse(state.drive_attempt("job"))
