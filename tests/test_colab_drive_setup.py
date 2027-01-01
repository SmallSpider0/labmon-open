"""合成 Google API、纯 Python Drive OAuth 体检、真实供给端心跳和权限回执。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import ssl
from unittest.mock import patch

from labmon import agent, colab_drive as drive, colab_drive_setup as setup, colab_drive_sync as sync
from labmon import colab_host as host, colabpool as pool, users
from tests import fixtures
from tests.sizes import MediumTest, SmallTest
from tests.test_colab_drive import FakeDriveState, _make_drive_opener


class MemoryDrive(FakeDriveState):
    def __init__(self):
        super().__init__()
        self.faults.append(self.service)
        self.permissions = {}
        self.creates = 0
        self.lost = False

    def meta_of(self, item):
        return dict(super().meta_of(item), trashed=item["trashed"], capabilities=dict(canAddChildren=True, canShare=True))

    def service(self, method, url, headers, body):
        def result(**data):
            return 200, json.dumps(data).encode(), {}
        if "/about?" in url:
            return result(user={"permissionId": "owner"}, storageQuota=dict(limit="1000", usage="100"))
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


class DriveRestartTest(SmallTest):
    pid = "colab:alpha"

    def setUp(self):
        tmp = fixtures.isolated(self)
        self.enterContext(patch.dict(os.environ, LABMON_CONFIG_DIR=str(tmp)))
        self.token = tmp / "oauth.json"
        self.auth = dict(access_token="tok-valid-1", refresh_token="demo", expires_at=1_700_003_000,
                         scope=setup.DO.DRIVE_SCOPE)
        self.token.write_text(json.dumps(self.auth))
        self.fake = MemoryDrive()

    def daemon(self, **kwargs):
        provider = drive.DriveAuthProvider(token_path=self.token, opener=_make_drive_opener(self.fake),
                                           clock=lambda: 1_700_000_000)
        return host.ColabHostDaemon(pool_id=self.pid, urls=["https://board.invalid"], token="demo",
                                    drive_auth=provider, **kwargs)

    def heartbeat(self, daemon):
        with patch.object(daemon.transport, "request", return_value=(200, {})) as request:
            daemon.send_heartbeat(sessions=[])
        return request.call_args.args[2]

    def test_public_code_legacy_snapshot(self):
        sharing = host.sharing
        path = agent._provider_state_file(self.pid)
        path.parent.mkdir(parents=True, exist_ok=True)
        for code in ("network", "token_expired", "login_required", "pending", "scope_unknown",
                     "scope_insufficient", "oauth_client_missing", "rate_limit", "binding_conflict", "policy"):
            for extra in ({}, {"drive_public_code": ""}, {"drive_public_code": "upgrade_required"}):
                with self.subTest(code=code, extra=extra):
                    raw = dict(drive_share_protocol=1, drive_public_protocol=1, sync_protocol=1,
                               drive_setup_code=code, drive_scope_level="full", drive_share_ready=True,
                               drive_public_ready=True, drive_sync_ready=True, **extra)
                    path.write_text(json.dumps(raw))
                    caps = sharing.capabilities(raw)
                    self.assertEqual(set(caps), set(sharing.FIELDS))
                    for row in (caps, agent.provider_status(self.pid)):
                        self.assert_probe_blocked(row, code)

    def assert_probe_blocked(self, row, code):
        for key in ("drive_share_protocol", "drive_public_protocol", "sync_protocol"):
            self.assertEqual(row[key], 1)
        for key in ("drive_share_ready", "drive_public_ready", "drive_sync_ready"):
            self.assertIs(row[key], False)
        self.assertEqual(row["drive_setup_code"], code)
        self.assertEqual(row["drive_public_code"], code)

    def test_public_code_protocol_boundaries(self):
        caps = host.sharing.capabilities
        for connected, code in ((False, "setup_required"), (True, "upgrade_required")):
            self.assertEqual(caps(dict(drive_public_code="network"), connected=connected), dict(
                drive_share_protocol=0, drive_public_protocol=0, sync_protocol=0, drive_checked_at=0,
                drive_scope_level="none", drive_share_ready=False, drive_sync_ready=False,
                drive_public_ready=False, drive_setup_code=code, drive_public_code=code))
        ready = dict(drive_share_protocol=1, drive_public_protocol=1, drive_setup_code="ready",
                     drive_scope_level="full", drive_share_ready=True, drive_public_ready=True)
        for extra in ({}, {"drive_public_code": []}, {"drive_public_code": "upgrade_required"}):
            row = caps(dict(ready, **extra))
            self.assertEqual(row["drive_public_code"], "unknown")
            self.assertTrue(row["drive_public_ready"])
        self.assertEqual(caps(dict(ready, drive_setup_code="network", drive_public_code="policy"))[
            "drive_public_code"], "policy")

    def test_failed_probe_to_member_views(self):
        from labmon import store
        from labmon.colab_pool import pools, views
        fixtures.add_account("alpha", "admin")
        fixtures.add_account("beta", "user")
        fixtures.join_colab_pool(self.pid, "beta", who="alpha")
        self.enterContext(patch.object(agent, "provider_token_info", return_value=dict(provider_id="local", provider_epoch=0)))
        member = users.Ident("beta", "user", frozenset(["read"]), "token", "session")
        with store.colab_write_tx("合成待授权公共目录") as conn:
            conn.execute("""INSERT INTO colab_public_shares(pool_id,user,binding_id,state,updated_at)
                            VALUES(?,'beta','demo','grant_pending',100)""", (self.pid,))
        daemon = self.daemon()
        for code in ("pending", "network", "token_expired", "login_required"):
            with self.subTest(code=code):
                if code != "pending":
                    error = drive.DriveAuthError("合成异常", code=code)
                    with patch.object(daemon.drive_auth, "checked_auth", side_effect=error):
                        self.assert_probe_blocked(daemon.sharing.probe(), code)
                daemon.state.drive_probe(daemon.sharing.report)
                body = self.heartbeat(daemon)
                self.assertEqual(body["isolation_protocol"], 1)
                agent.provider_record_heartbeat(self.pid, body, provider_id="local")
                for row in (daemon.state.drive_probe(), body, agent.provider_status(self.pid),
                            pools.pool_host_summary(self.pid)["provider_info"],
                            views.get_pool_host_view(self.pid, who="alpha")["provider"],
                            views.get_pool_host_view(self.pid, who="beta")["provider"]):
                    self.assert_probe_blocked(row, code)
                overview = next(p for p in views.overview_pools_for_user(member) if p["pool_id"] == self.pid)
                self.assert_probe_blocked(overview, code)
                self.assertNotIn("public_drive", overview)
                rows = views.member_management(self.pid, who="alpha")["active"]
                public = next(r["public_share"] for r in rows if r["user"] == "beta")
                self.assertEqual(public, dict(state="waiting_setup", error_code=code, can_retry=False))
                with store.colab_write_tx("合成已授权公共目录") as conn:
                    conn.execute("UPDATE colab_public_shares SET state='shared' WHERE pool_id=?", (self.pid,))

    def test_public_probe_failure_and_binding_guard(self):
        daemon = self.daemon()
        for code in ("policy", "binding_conflict", "network"):
            with patch.object(sync, "bind_public", side_effect=drive.DriveAuthError(code, code=code)):
                daemon.sharing.probe()
            row = daemon.sharing.report
            self.assertEqual(row["drive_public_code"], code)
            self.assertFalse(row["drive_public_ready"])
            self.assertTrue(row["drive_share_ready"])
            self.assertEqual(row["drive_setup_code"], "ready")
        self.assertTrue(daemon.sharing.probe()["drive_public_ready"])
        body = dict(self.heartbeat(daemon), public_binding={})
        agent.provider_record_heartbeat(self.pid, body, provider_id="local")
        status = agent.provider_status(self.pid)
        self.assertFalse(status["drive_public_ready"])
        self.assertEqual(status["drive_public_code"], "binding_conflict")

    def test_first_boot_and_restart_then_failed_probe(self):
        first = self.daemon()
        self.assertEqual(self.heartbeat(first)["drive_setup_code"], "pending")
        ready = first.state.drive_probe(first.sharing.probe())
        self.assertTrue(ready["drive_sync_ready"])
        restarted = self.daemon()
        self.assertIsNone(restarted.sharing.runtime)
        self.assertEqual(host.sharing.capabilities(self.heartbeat(restarted)), ready)
        restarted.reconciled = True
        job = dict(mode="auto", drive_stage="preparing", pool_id=self.pid, session_name="vm", endpoint="ep", vm_launch_op_id="op")
        with patch.object(restarted, "_is_owned_locally", return_value=True), patch.object(restarted.auto_sync.pool, "submit") as submit:
            restarted.auto_sync.reconcile([job], [dict(name="vm", endpoint="ep")])
            self.assertIn("vm", restarted.auto_sync.current)
            submit.assert_not_called()
        with patch.object(restarted.drive_auth, "checked_auth", side_effect=drive.DriveAuthError("expired", code="token_expired")), \
                patch.object(restarted._drive_queue, "get", side_effect=lambda **kw: self.stop_loop(restarted)):
            restarted._drive_loop()
        failed = self.heartbeat(restarted)
        self.assertEqual(failed["drive_setup_code"], "token_expired")
        self.assertFalse(failed["drive_sync_ready"])
        self.assertEqual(self.daemon().state.drive_probe()["drive_setup_code"], "token_expired")

    def stop_loop(self, daemon):
        daemon.stop_ev.set()
        raise host.queue.Empty

    def run_probes(self, steps):
        daemon = self.daemon()
        auth = daemon.drive_auth.checked_auth
        observed = []
        ticks = iter(steps)
        now, code = next(ticks)

        def check():
            if code != "ready":
                raise drive.DriveAuthError(code, code=code)
            return auth()

        def advance(**kwargs):
            nonlocal now, code
            observed.append((self.heartbeat(daemon)["drive_setup_code"],
                             daemon.state.drive_probe().get("drive_setup_code")))
            try:
                now, code = next(ticks)
            except StopIteration:
                self.stop_loop(daemon)
            if now == 5:  # 体检未到期，绑定文件变动触发提前复检
                with daemon.sharing.path.open("a") as cfg:
                    cfg.write(" ")
            raise host.queue.Empty

        with (patch.object(daemon.drive_auth, "checked_auth", side_effect=check) as probe,
              patch.object(daemon._drive_queue, "get", side_effect=advance),
              patch.object(host, "_host_log")):
            daemon._drive_loop(mono=lambda: now)
        return observed, probe.call_count

    def test_drive_probe_file_change_and_recovery(self):
        observed, count = self.run_probes([(0, "ready"), (5, "network"), (34, "network"),
                                           (35, "ready"), (1835, "rate_limit")])
        self.assertEqual(observed, [("ready", "ready")] * 5)
        self.assertEqual(count, 4)

    def test_drive_probe_two_failures_backoff_and_recovery(self):
        observed, count = self.run_probes([(0, "ready"), (1800, "network"), (1830, "network"),
                                           (1889, "ready"), (1890, "ready")])
        self.assertEqual(observed, [(c, c) for c in ("ready", "ready", "network", "network", "ready")])
        self.assertEqual(count, 4)

    def test_drive_probe_immediate_failures(self):
        observed, _ = self.run_probes([(0, "network"), (30, "ready"), (1830, "login_required"),
                                       (1860, "ready"), (3660, "scope_insufficient")])
        self.assertEqual(observed, [(c, c) for c in ("network", "ready", "login_required", "ready", "scope_insufficient")])

    def test_legacy_local_probe_restart(self):
        daemon = self.daemon()
        ready = daemon.sharing.probe()
        for protocol in (None, 0):
            cached = dict(ready, drive_public_code="upgrade_required", drive_setup_code="network")
            if protocol is None:
                cached.pop("sync_protocol")
            else:
                cached["sync_protocol"] = protocol
            daemon.state.data["drive_probe"]["latest"] = cached
            daemon.state._save_unlocked()
            restarted = self.daemon()
            self.assert_probe_blocked(restarted.state.drive_probe(), "network")
            self.assert_probe_blocked(self.heartbeat(restarted), "pending")
            status = host.service_status(self.pid, cli_probe=lambda: ("0.8.2", None))
            self.assert_probe_blocked(status, "network")
            cached["drive_setup_code"] = "ready"
            self.assert_probe_blocked(daemon.sharing._initial_report(cached), "pending")
        self.assert_probe_blocked(host.sharing.host_report({}), "pending")
        self.assert_probe_blocked(host.sharing.host_report(dict(ready, drive_share_protocol=0)), "pending")

    def test_incompatible_restart(self):
        first = self.daemon()
        ready = first.state.drive_probe(first.sharing.probe())
        self.assertEqual(self.daemon(pool_root="other").sharing.report["drive_setup_code"], "pending")
        self.token.write_text(json.dumps(dict(self.auth, scope=self.auth["scope"] + ".file")))
        self.assert_probe_blocked(self.daemon().sharing.report, "scope_insufficient")
        self.token.write_text(json.dumps(dict(self.auth, scope="")))
        self.assert_probe_blocked(self.daemon().sharing.report, "scope_unknown")
        self.token.unlink()
        self.assert_probe_blocked(self.daemon().sharing.report, "login_required")
        for change in (dict(sync_protocol=0), dict(drive_checked_at=0), dict(drive_share_protocol=0)):
            first.state.drive_probe(dict(ready, **change))
            self.assertEqual(self.daemon().sharing.report["drive_setup_code"], "pending")

    def test_cached_setup_cannot_follow_new_login(self):
        daemon = self.daemon()
        ready = daemon.state.drive_probe(daemon.sharing.probe())
        self.assertTrue(ready["drive_share_ready"])
        before = len(self.fake.requests)
        setup.DO.save_local_token(self.auth, token_path=self.token)
        self.assertEqual(self.daemon().sharing.report["drive_setup_code"], "pending")
        with self.assertRaises(drive.DriveAuthError) as ctx:
            daemon.sharing.client.get_about_quota()
        self.assertEqual(ctx.exception.code, "binding_conflict")
        self.assertEqual(len(self.fake.requests), before)
        self.assertTrue(daemon.sharing.probe()["drive_sync_ready"])

    def test_probe_401_switch_during_refresh_discards_client(self):
        self.auth.update(client_id="synthetic-client", client_secret="synthetic-secret")
        setup.DO.save_local_token(self.auth, token_path=self.token)
        daemon = self.daemon()
        self.assertTrue(daemon.sharing.probe()["drive_sync_ready"])
        self.fake.valid_tokens = {"synthetic-next"}
        other = dict(self.auth, refresh_token="synthetic-other", access_token="synthetic-next")

        def switch(**kwargs):
            setup.DO.save_local_token(other, token_path=self.token)
            return "synthetic-late", 1_700_003_000, setup.DO.DRIVE_SCOPE

        with patch.object(setup.DO, "refresh_access_token", side_effect=switch) as refresh:
            failed = daemon.sharing.probe()
        self.assertEqual(refresh.call_count, 1)
        self.assertFalse("synthetic-" in str(failed))
        self.assertEqual(failed["drive_setup_code"], "binding_conflict")
        self.assertFalse(failed["drive_share_ready"])
        self.assertIsNone(daemon.sharing.client)
        self.assertIsNone(daemon.sharing.runtime)
        self.assertTrue(daemon.drive_auth._cached is None)
        self.assertTrue(daemon.sharing.probe()["drive_sync_ready"])
        self.assertTrue(daemon.sharing.client.access_token == other["access_token"])


class DriveSetupTest(MediumTest):
    pid = "colab:alpha"

    def setUp(self):
        tmp = fixtures.isolated(self)
        self.enterContext(patch.dict(os.environ, LABMON_CONFIG_DIR=str(tmp)))
        self.fake = MemoryDrive()
        self.now = 1_700_000_000.0
        self.provider = drive.DriveAuthProvider(
            credential_source=self.source,
            opener=_make_drive_opener(self.fake),
            clock=lambda: self.now,
        )
        self.setup = setup.DriveSetup(self.pid, provider=self.provider)

    def source(self):
        return dict(
            access_token="tok-valid-1",
            expires_at=self.now + 3000.0,
            granted_scopes=["https://www.googleapis.com/auth/drive"],
        )

    def test_scopes_and_vm_boundary(self):
        for scope, expected in (("drive", "full"), ("drive.file", "app_only"), ("drive.readonly", "none"),
                                ("drive.metadata", "none"), ("cloud-platform", "none")):
            self.assertEqual(drive.drive_scope_level("https://www.googleapis.com/auth/" + scope), expected)
        # app_only 或超宽 cloud-platform 均严禁下发至远端 VM
        self.provider.credential_source = lambda: dict(self.source(), granted_scopes=["https://www.googleapis.com/auth/drive.file"])
        with self.assertRaises(drive.DriveAuthError):
            self.provider.export_vm_auth()
        self.assertEqual(self.setup.probe()["drive_setup_code"], "scope_insufficient")
        self.provider.credential_source = lambda: dict(access_token="tok-valid-1", expires_at=self.now + 3000.0)
        self.provider._cached = None
        self.assertEqual(self.setup.probe()["drive_setup_code"], "scope_unknown")
        self.assertFalse(self.fake.requests)

    def test_oauth_probe_once_ready_and_error_codes(self):
        # 未配置客户端与令牌过期均返回明确错误码
        self.provider.credential_source = lambda: (_ for _ in ()).throw(drive.DriveAuthError("missing", code="oauth_client_missing"))
        self.assertEqual(self.setup.probe()["drive_setup_code"], "oauth_client_missing")
        self.provider.credential_source = lambda: (_ for _ in ()).throw(drive.DriveAuthError("expired", code="token_expired"))
        self.assertEqual(self.setup.probe()["drive_setup_code"], "token_expired")
        # 正常 Drive-only full OAuth 一步到位：drive_share_ready 与 drive_sync_ready 同时为 True
        self.provider.credential_source = self.source
        ready = self.setup.probe()
        self.assertTrue(ready["drive_share_ready"])
        self.assertTrue(ready["drive_sync_ready"])
        self.assertEqual(ready["drive_scope_level"], "full")
        self.assertEqual(ready["drive_setup_code"], "ready")
        self.assertEqual(self.setup.path.stat().st_mode & 0o777, 0o600)
        config = self.setup.path.read_text(encoding="utf-8")
        self.assertNotIn("tok-valid", config)
        self.assertIn('"backend": "drive_oauth"', config)
        self.assertFalse(self.fake.creates)

    def test_owner_recreated_requires_new_folder_and_hides_old_delivery(self):
        from labmon import projects, store
        from labmon.colab_pool import drive_plan
        fixtures.add_account("nova", "admin")
        fixtures.add_account("alpha", "user")
        pool.ensure_pool("alpha")
        projects.put_config("atlas", 'id = "atlas"\n', owner="alpha")

        def request(base, method, path, body, timeout):
            return 200, pool.handle_provider_heartbeat(self.pid, body, provider_id="local")

        daemon = host.ColabHostDaemon(pool_id=self.pid, urls=["https://board.invalid"], token="test",
                                      drive_auth=self.provider, requester=request)

        def bind():
            self.assertTrue(daemon.sharing.probe()["drive_share_ready"])
            daemon.send_heartbeat(sessions=[], reconciling=True)
            with store.colab_read_conn() as conn:
                return drive_plan.bindings(conn, self.pid)["alpha"]

        def result():
            return drive_plan.results("atlas", "alpha", attempts=["past"])["past"]["drive_result"]

        old = bind()
        pool.queue_new("alpha", "atlas", self.pid, "jobs.txt")
        pool.queue_add("alpha", "atlas", self.pid, "jobs.txt", ["train|echo ok"])
        pool.record_attempt_start(self.pid, "atlas", "jobs.txt", "train", host_id="orion", attempt_id="past")
        pool.record_attempt_finish("past", status="done", rc=0)
        plan = drive_plan.plan_for(dict(submitted_by="alpha", project="atlas"),
                                   (dict(drive_sync_ready=True), {"alpha": old}, True))
        meta = dict(drive_plan=plan, drive_result=dict(state="confirmed", folder_id="result", generation="first"))
        with store.colab_write_tx("模拟已交付结果") as conn:
            conn.execute("UPDATE colab_attempts SET meta_json=? WHERE attempt_id='past'", (json.dumps(meta),))
        self.assertIn("webViewLink", result())
        users.remove("alpha", by="nova")
        fixtures.add_account("alpha", "user")
        pool.ensure_pool("alpha")
        self.assertEqual(bind()["state"], "revoked")
        view = pool.overview_pools_for_user(users.Ident("alpha", "user", frozenset(["read"]), "token", "unit"))[0]
        self.assertIn("drive-setup", view["my_drive"]["message"])
        self.assertNotIn("folder_id", view["my_drive"])
        daemon.sharing.path.rename(daemon.sharing.path.with_suffix(".old"))
        daemon.sharing.root = "research_pool"
        new = bind()
        self.assertEqual(new["state"], "shared")
        self.assertEqual(new, bind())
        for key in ("binding_id", "folder_id"):
            self.assertNotEqual(old[key], new[key])
        self.assertGreater(new["binding_generation"], old["binding_generation"])
        self.assertEqual(result()["state"], "confirmed")
        self.assertFalse({"webViewLink", "folder_id", "fetch_command"} & result().keys())
        users.remove("alpha", by="nova")
        fixtures.add_account("alpha", "user")
        pool.ensure_pool("alpha")
        daemon.sharing.path.unlink()
        daemon.sharing.root = "labmon_pool"
        self.assertEqual(bind()["state"], "revoked")

    def test_custom_root_and_shared_categories(self):
        from labmon import ephemeral
        self.setup.root = "labmon/cache/overlap"
        self.assertEqual(self.setup.probe()["drive_setup_code"], "binding_conflict")
        self.assertFalse(self.fake.creates)
        self.setup.root = "research_pool"
        self.assertTrue(self.setup.probe()["drive_share_ready"])
        cfg = self.setup.runtime[1]
        shared = cfg["shared_id"]
        for category, amount in (("datasets", 3), ("cache", 5), ("weights", 7), ("envs", 9), ("ignored", 33)):
            folder = cfg["shared_category_ids"].get(category) or self.fake.add_folder(shared, category)
            child = self.fake.add_folder(folder, "nested")
            self.fake.add_file(child, "file", b"x" * amount)
        personal = self.fake.add_folder("root", "labmon")
        cache = self.fake.add_folder(personal, "tmp-transfer")
        self.fake.add_file(cache, "file", b"123")

        def read(binding):
            return ephemeral.read_drive_quota(auth_provider=self.provider, pool_root=self.setup.root,
                                              scan=True, binding=binding, now=self.now)

        self.assertEqual(setup.scan_binding("research_pool"), cfg)
        self.assertIsNone(setup.scan_binding("other"))
        self.assertIsNone(read(dict(cfg, identity="other")))
        self.assertIsNone(read(dict(cfg, root_folder_id="wrong")))
        self.assertNotIn("pool_summary", read(None)["scan"])
        scan = ephemeral._norm_drive_scan(read(cfg)["scan"])
        self.assertEqual(scan["shared_bytes"], 3)
        self.assertEqual(scan["shared_dirs"][0]["name"], "其他")
        summary = scan["pool_summary"]
        self.assertEqual(summary["shared"], 24)
        self.assertEqual(sum(r["bytes"] for r in summary["shared_dirs"]), 24)
        self.assertEqual(summary["shared_dirs"][-1], dict(name="其他", files=2, bytes=16, subdirs=[]))
        from labmon.colab_pool.pools import _drive_view
        for viewer, total in (("luna", 24), ("alpha", 27)):
            _, view = _drive_view(dict(drive=dict(scan=scan)), summary, "alpha", viewer, ["alpha", "luna"])
            self.assertEqual(sum(r["bytes"] for r in view["shared_dirs"]), total)
            self.assertEqual(next(r for r in view["shared_dirs"] if r["name"] == "其他")["subdirs"], [])
        self.assertEqual(set(ephemeral._drive_scan_names("shared", pool=True)), {"cache", "datasets", "weights", "envs"})
        with self.assertRaises(sync.DriveSyncError):
            drive.pool_shared_path("research_pool", "cache")

    def test_public_upgrade_and_conflict(self):
        self.setup.root = "demo/river"
        self.assertTrue(self.setup.probe()["drive_public_ready"])
        config = self.setup.runtime[1]
        self.assertEqual(set(config["shared_category_ids"]), {"datasets", "envs", "weights"})
        old = {k: v for k, v in config.items() if not k.startswith("shared")}
        self.setup.path.write_text(json.dumps(old), encoding="utf-8")
        self.assertTrue(self.setup.probe()["drive_public_ready"])
        self.assertEqual(self.setup.runtime[1], config)
        shared = config["shared_id"]
        other = self.fake.add_folder(shared, "weights")
        for change in ("重名", "替换", "快捷方式"):
            if change == "替换":
                self.fake.items[config["shared_category_ids"]["weights"]]["trashed"] = True
            if change == "快捷方式":
                self.fake.items[other]["trashed"] = True
                self.fake.add_shortcut(shared, "weights", self.setup.users_id, sync.FOLDER_MIME)
            report = self.setup.probe()
            self.assertTrue(report["drive_sync_ready"])
            self.assertFalse(report["drive_public_ready"])
            self.assertEqual(report["drive_public_code"], "binding_conflict")
            self.assertEqual(self.setup.runtime[1], config)

    def test_public_acl_and_email_change(self):
        from labmon import store
        fixtures.add_account("alpha", "admin")
        fixtures.add_account("maple", "user")
        fixtures.join_colab_pool(self.pid, "maple", who="alpha")
        permissions = {}

        def scoped(method, url, headers, body):
            if "/permissions" in url:
                fid = url.split("/permissions")[0].split("/")[-1]
                self.fake.permissions = permissions.setdefault(fid, {})
            return None

        self.fake.faults.insert(0, scoped)
        def request(base, method, path, body, timeout):
            handler = pool.handle_provider_heartbeat if path.endswith("heartbeat") else pool.handle_provider_ack
            return 200, handler(self.pid, body, provider_id="local")

        daemon = host.ColabHostDaemon(pool_id=self.pid, urls=["https://board.invalid"], token="demo",
                                      drive_auth=self.provider, requester=request)
        daemon.sharing.probe()
        cfg = daemon.sharing.runtime[1]
        def step():
            daemon.send_heartbeat(sessions=[], reconciling=True)
            pool.colab_grab_tick(self.pid)
            cmd, = agent.provider_poll(self.pid, timeout=0)["commands"]
            ack = daemon.handle_command(cmd)
            self.assertTrue(ack["ok"], ack)
            return cmd["op"], ack["folder_id"]

        home = step()[1]
        shared = cfg["shared_id"]
        self.assertEqual(step(), ("drive_grant", shared))
        self.assertEqual(permissions[home]["key"]["role"], "writer")
        self.assertEqual(permissions[shared]["key"]["role"], "reader")
        self.assertFalse(permissions[cfg["root_folder_id"]])
        rows = pool.list_pools_for_user("maple")
        pool.attach_my_drive(rows, "maple")
        bound = next(row for row in rows if row["pool_id"] == self.pid)["public_drive"]
        self.assertEqual(bound, daemon.sharing.public)
        users.set_google_email("maple", "river@example.org")
        for op in ("drive_revoke", "drive_grant"):
            self.assertEqual({step(), step()}, {(op, home), (op, shared)})
        self.assertEqual(permissions[shared]["key"]["emailAddress"], "river@example.org")
        with store.colab_read_conn() as conn:
            self.assertEqual(conn.execute("SELECT state FROM colab_public_shares").fetchone()[0], "shared")
        pool.leave_pool(self.pid, who="maple")
        pending = pool.member_management(self.pid, who="alpha")["revocations"]
        self.assertEqual({r["scope"] for r in pending}, {"personal", "public"})
        self.assertEqual({step(), step()}, {("drive_revoke", home), ("drive_revoke", shared)})
        self.assertFalse(any(permissions.values()))

    def test_external_writer_blocks_reader(self):
        self.setup.probe()
        client = self.setup.client
        fid = self.setup.public["shared_id"]
        for kind in ("user", "group", "domain", "anyone"):
            self.fake.permissions["key"] = dict(id="key", type=kind, emailAddress="maple@example.org", role="writer")
            with self.assertRaises(sync.DriveSyncError):
                client.ensure_user_permission(fid, "maple@example.org", role="reader")
            with self.assertRaises(sync.DriveSyncError):
                client.remove_user_permission(fid, "key", email="maple@example.org", managed=True, role="reader")
        self.assertTrue(self.fake.permissions)
        self.assertFalse(self.fake.creates)
        report = self.setup.probe()
        self.assertTrue(report["drive_sync_ready"])
        self.assertEqual(report["drive_public_code"], "permission_conflict")
        self.assertFalse(report["drive_public_ready"])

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
        self.assertTrue(client.ensure_user_permission(fid, email)["managed_permission"])
        self.assertFalse(client.ensure_user_permission(fid, email)["managed_permission"])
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

        daemon = host.ColabHostDaemon(
            pool_id=self.pid, urls=["https://board.invalid"], token="synthetic",
            drive_auth=self.provider, requester=request,
        )
        daemon.sharing.probe()
        daemon.send_heartbeat(sessions=[])
        st = agent.provider_status(self.pid)
        self.assertEqual(st["drive_scope_level"], "full")
        self.assertTrue(st["drive_sync_ready"])
        pool.colab_grab_tick(self.pid)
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
        pool.colab_grab_tick(self.pid)
        cmd, = agent.provider_poll(self.pid, timeout=0)["commands"]
        self.assertTrue(daemon.handle_command(cmd)["ok"])
        self.assertFalse(self.fake.permissions)
        self.assertIn(ack["folder_id"], self.fake.items)

    def test_oauth_token_file_respects_scope_and_root(self):
        root = self.fake.add_folder("root", "指定根")
        tok_file = self.setup.path.with_suffix(".oauth.json")
        tok_file.parent.mkdir(parents=True, exist_ok=True)
        tok_file.write_text(json.dumps({
            "access_token": "tok-valid-1",
            "refresh_token": "1//rt-demo",
            "expires_at": self.now + 3000.0,
            "scope": "https://www.googleapis.com/auth/drive",
            "root_folder_id": root,
        }), encoding="utf-8")
        provider = drive.DriveAuthProvider(token_path=tok_file, opener=_make_drive_opener(self.fake), clock=lambda: self.now)
        service = setup.DriveSetup(self.pid, provider=provider)
        report = service.probe()
        self.assertTrue(report["drive_share_ready"])
        self.assertTrue(report["drive_sync_ready"])
        self.assertEqual(report["drive_scope_level"], "full")
        self.assertEqual(provider.export_vm_auth()["root_folder_id"], root)
        self.assertTrue(self.fake.children_named(root, "labmon_pool"))

    def test_setup_cli_and_local_pull(self):
        from labmon import __main__ as cli, client
        self.provider.credential_source = lambda: (_ for _ in ()).throw(drive.DriveAuthError("login_required", code="login_required"))
        with patch.object(drive, "DriveAuthProvider", return_value=self.provider), contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(cli.cmd_colab(["drive-setup", "--pool", self.pid, "--json"]), 1)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["drive_setup_code"], "login_required")
        self.assertEqual(report["command"], "labmon colab drive-login")

        data = dict(pools=[dict(pool_id=self.pid, my_drive=dict(state="shared", folder_id="folder"))])
        with patch.object(client, "call", return_value=data):
            payload = dict(remote_spec="projects/demo", ckpt_remote_spec="")
            with self.assertRaises(drive.DriveAuthError):
                drive._personal_pull(self.pid, payload, self.provider)
            self.provider.credential_source = self.source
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
