"""内存 Drive、真实邀请与授权回执、看板路由和供给端发布。"""
from __future__ import annotations

import io
import json
import os
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from labmon import agent, client, colab_drive as CD, colab_drive_sync as DS, colab_host, colab_public
from labmon import colabpool as pool, ephemeral, lease, users
from labmon.colab_pool import contributions, provider
from tests import fixtures
from tests.sizes import MediumTest
from tests.test_colab_drive import FakeDriveState, _make_drive_opener


class Library(FakeDriveState):
    account = "bay"
    writer = False
    copy_error = False

    def meta_of(self, item):
        return dict(super().meta_of(item), ownedByMe=item.get("owner", "bay") == self.account,
                    trashed=item["trashed"], capabilities=dict(canShare=True, canAddChildren=True))

    def handle(self, method, url, headers, body):
        with self.lock:
            self.account = next(v.split()[-1] for k, v in headers.items() if k.lower() == "authorization")
            self.permission_id = "key-" + self.account
            seq = self.seq
            result = super().handle(method, url, headers, body)
            if self.seq > seq:
                for row in self.items.values():
                    if row["id"].endswith("_" + str(self.seq)):
                        row["owner"] = self.account
            return result

    def _handle_files(self, method, path, qs, body):
        if path.endswith("/permissions"):
            name = self.items[path.split("/")[-2]]["name"]
            acl = [dict(type="user", role="writer" if self.writer or name == user else "reader", id="key-"+user)
                   for user in ("mira", "rowan")]
            return 200, json.dumps(dict(permissions=acl)).encode(), {}
        if path.endswith("/copy"):
            if self.copy_error:
                return 403, b"{}", {}
            src = self.items[path.split("/")[-2]]
            obj = json.loads(body)
            fid = self.add_file(obj["parents"][0], obj["name"], src["data"], owner=self.account)
            return 200, json.dumps(dict(id=fid)).encode(), {}
        if method == "PATCH":
            item = self.items[path.split("/")[-1]]
            if item.get("owner") != self.account:
                return 403, b"{}", {}
            if "addParents" in qs:
                assert item["parents"] == qs["removeParents"]
                item["parents"] = qs["addParents"]
            item.update(json.loads(body))
        return super()._handle_files(method, path, qs, body)


class PublicTest(MediumTest):
    pid = "colab:bay"
    asset = "datasets/orbit-v2"

    def setUp(self):
        tmp = fixtures.isolated(self)
        self.enterContext(patch.dict(os.environ, LABMON_CONFIG_DIR=str(tmp)))
        self.tokens = {"admin1": fixtures.make_token("admin1")}
        for name in ("bay", "mira", "rowan"):
            self.tokens[name] = fixtures.make_token(name, "user", ("read", "project"))
        pool.ensure_pool("bay")
        self.fake = Library(valid_tokens=set(self.tokens))
        self.opener = _make_drive_opener(self.fake)
        self.token = agent.issue_provider_token(self.pid, by="bay")[0]
        self.host = colab_host.ColabHostDaemon(pool_id=self.pid, urls=["https://board.invalid"], token=self.token,
                                                drive_auth=self.auth("bay"), requester=self.request)
        self.assertTrue(self.host.sharing.probe()["drive_public_ready"])
        self.host.send_heartbeat(sessions=[], reconciling=True)
        self.host.reconciled = True
        self.dest = self.host.sharing.public["shared_category_ids"]["datasets"]
        self.homes = {}
        self.join("mira")
        self.src = tmp / "orbit"
        self.src.mkdir()
        (self.src / "model.pt").write_bytes(b"abc")

    def auth(self, name):
        return CD.DriveAuthProvider(credential_source=lambda: dict(access_token=name, expires_at=3200,
            scope="https://www.googleapis.com/auth/drive"), clock=lambda: 1, opener=self.opener)

    def request(self, base, method, path, body, timeout):
        status, _, raw = fixtures.memory_request(path, self.token, body=body)
        return status, json.loads(raw)

    def join(self, name):
        iid = pool.add_member(self.pid, name, who="bay")["invite_id"]
        pool.accept_invite(self.pid, iid, who=name, google_email=name+"@example.org")
        home = self.fake.add_folder(self.host.sharing.users_id, name)
        self.homes[name] = home
        for _ in range(2):
            self.host.send_heartbeat(sessions=[])
            pool.colab_grab_tick(self.pid)
            cmd, = agent.provider_poll(self.pid, timeout=0)["commands"]
            pl = cmd["payload"]
            body = dict(op=cmd["op"], op_id=cmd["op_id"], generation=pl["generation"],
                        binding_id=pl["binding_id"], ok=True, permission_id="key-"+name,
                        folder_id=home if pl["scope"] == "personal" else self.host.sharing.public["shared_id"])
            pool.handle_provider_ack(self.pid, body, provider_id=agent.auth_provider(
                {"Authorization": "Bearer " + self.token}).provider_id)

    def call(self, name, path, body=None):
        code, _, raw = fixtures.memory_request(path, self.tokens[name], body=body)
        data = json.loads(raw)
        if code != 200:
            raise client.Failed(code, data["error"])
        return data

    def cli(self, name, action, *args, ok=True):
        out = io.StringIO()
        with patch.object(client, "call", lambda method, path, body=None, **kw: self.call(name, path, body)), \
                redirect_stdout(out), redirect_stderr(out):
            rc = CD.drive_cli([action, self.pid, *args, "--json"], auth_provider=self.auth(name), opener=self.opener)
        self.assertEqual(rc, 0 if ok else 1, out.getvalue())
        return json.loads(out.getvalue()) if ok else out.getvalue()

    def push(self, name="mira", *, ok=True):
        return self.cli(name, "push", "--public", self.asset, str(self.src), ok=ok)

    def pending(self, user="bay"):
        return self.cli(user, "submissions")["public_submissions"]

    def staged(self):
        return [item for item in self.fake.items.values()
                if item["name"].startswith(".publish-") and not item["trashed"]]

    def test_policy_token_files(self):
        def request(server, method, path, body, headers, timeout):
            token = headers["Authorization"].split()[1]
            code, response_headers, raw = fixtures.memory_request(path, token, body=body)
            return code, json.loads(raw), response_headers

        def policy(mode, *args):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                return CD.drive_cli(["policy", self.pid, mode, *args], auth_provider=self.auth("bay"))

        config = self.src.parent / "client.toml"
        config.write_text('[[servers]]\nurl = "https://board.invalid"\n')
        with patch.dict(os.environ, LABMON_CLIENT=str(config), LABMON_TOKEN=""), patch.object(client, "_once", request):
            client.token_file().write_text(self.tokens["bay"])
            self.assertEqual(policy("auto_append"), 0)
            client.token_file().write_text(fixtures.make_token("admin1", scopes=("project",)))
            client.token_file(True).write_text(self.tokens["admin1"])
            self.assertEqual(policy("owner_only"), 1)
            self.assertEqual(self.cli("bay", "submissions")["public_policy"], "auto_append")
            self.assertEqual(policy("owner_only", "--admin"), 1)
            client.token_file().write_text(self.tokens["bay"])
            self.assertEqual(policy("owner_only"), 0)
            self.assertEqual(self.cli("bay", "submissions")["public_policy"], "owner_only")

    def test_policy_routes(self):
        self.assertEqual(self.cli("mira", "submissions")["public_policy"], "auto_append")
        self.cli("mira", "policy", "submit", ok=False)
        with self.assertRaises(pool.ColabPoolError):
            pool.update_pool_config(self.pid, {"public_policy": "bad"}, who="bay")
        self.cli("admin1", "policy", "owner_only", ok=False)
        self.cli("bay", "policy", "owner_only")
        self.assertIn("池主", self.push(ok=False))
        self.assertEqual(self.fake.upload_calls, 0)
        self.cli("bay", "policy", "auto_append")
        self.assertEqual(pool.get_pool_host_view(self.pid, who="mira")["public_policy"], "auto_append")
        with patch.object(lease, "primary", return_value=False):
            self.cli("bay", "policy", "submit", ok=False)
            self.push(ok=False)
        self.assertEqual(self.cli("mira", "submissions")["public_policy"], "auto_append")

    def test_submit_is_private_until_owner_copies(self):
        self.join("rowan")
        self.assertEqual(self.push()["state"], "pending")
        self.assertFalse(self.pending("rowan"))
        member, = self.pending("mira")
        owner, = self.pending()
        member_actions, owner_actions = member.pop("actions"), owner.pop("actions")
        self.assertEqual(member, owner)
        self.assertTrue(member_actions["withdraw"]["allowed"])
        self.assertFalse(member_actions["reject"]["allowed"])
        self.assertTrue(owner_actions["reject"]["allowed"])
        self.assertFalse(owner_actions["withdraw"]["allowed"])
        self.assertNotIn("folder_id", str(self.pending()))
        self.assertFalse(self.cli("mira", "ls", "--public")["entries"])
        self.cli("mira", "publish", self.asset, "--from", "mira", ok=False)
        self.cli("rowan", "reject", self.asset, "--from", "mira", ok=False)
        result = self.cli("bay", "publish", self.asset, "--from", "mira")
        self.assertEqual(result["path"], "$LABMON_PUBLIC/" + self.asset)
        self.assertFalse(self.pending())
        target, = self.fake.children_named(self.dest, "orbit-v2")
        child, = self.fake.children_named(target["id"], "model.pt")
        self.assertEqual((target["owner"], child["owner"], child["data"]), ("bay", "bay", b"abc"))
        old, = [r for r in self.fake.items.values() if r["name"] == "model.pt" and r["owner"] == "mira"]
        del self.fake.items[old["id"]]
        self.assertIn("新版本", self.push(ok=False))
        self.cli("mira", "withdraw", self.asset, ok=False)
        self.assertEqual(self.fake.items[child["id"]]["data"], b"abc")
        self.assertEqual(self.cli("mira", "ls", "--public")["entries"][0]["name"], self.asset)

    def test_auto_heartbeat_and_conflict(self):
        self.join("rowan")
        self.push()
        self.push("rowan")
        self.cli("bay", "policy", "auto_append")
        self.host.send_heartbeat(sessions=[])
        self.host._public_thread.join(5)
        self.assertEqual(len(self.fake.children_named(self.dest, "orbit-v2")), 1)
        row, = self.pending()
        self.assertEqual(row["state"], "failed")
        self.assertIn("新版本", row["error"])

    def test_owner_push_single_file_and_readonly_fence(self):
        self.cli("bay", "policy", "owner_only")
        result = self.cli("bay", "push", "--public", self.asset, str(self.src / "model.pt"))
        self.assertEqual(result["queue_hint"], "public=" + self.asset)
        self.assertIn("新版本", self.push("bay", ok=False))
        for opts in ({}, dict(pool_root="labmon_pool", user="mira", allow_shared_write=True)):
            with self.assertRaises(DS.DriveSyncError):
                DS.enforce_user_fence("labmon_pool/shared/"+self.asset, **opts)
        self.assertEqual(self.fake.children_named(self.dest, "orbit-v2")[0]["data"], b"abc")

    def test_scan_and_project_package(self):
        self.push()
        scan = ephemeral.scan_drive_breakdown(self.host.sharing.client, pool_root="labmon_pool")
        summary = scan["pool_summary"]
        self.assertEqual((summary["incoming_bytes"], summary["shared"]), (3, 0))
        pool.save_drive_summary(self.pid, summary, who="bay")
        self.assertEqual(pool.get_pool(self.pid, for_viewer="mira")["drive_storage"]["incoming_bytes"], 3)
        with self.assertRaises(DS.DriveSyncError):
            DS.public_assets(["incoming/" + self.asset])
        (self.src / "run.py").touch()
        with tarfile.open(CD._package_input(self.src, self.src.parent)) as package:
            self.assertEqual(package.getnames(), ["run.py"])
        with (self.src / "run.py").open("wb") as f:
            f.truncate((100 << 20) + 1)
        with self.assertRaises(CD.DriveAuthError):
            CD._package_input(self.src, self.src.parent)

    def test_concurrent_auto_claims_only_one_name(self):
        self.join("rowan")
        self.push()
        self.push("rowan")
        self.cli("bay", "policy", "auto_append")
        gate = threading.Barrier(2)

        def work(name):
            def post(body):
                if body["action"] == "begin":
                    gate.wait(timeout=3)
                return contributions.run(self.pid, body, provider_id=name)

            try:
                return colab_public.publish(self.host.sharing.client, post, self.asset, name)["state"]
            except pool.ColabPoolError as exc:
                return exc.code

        with ThreadPoolExecutor(2) as workers:
            self.assertCountEqual(workers.map(work, ["mira", "rowan"]), ["published", 409])
        self.assertEqual(len(self.fake.children_named(self.dest, "orbit-v2")), 1)

    def test_revocation_between_copy_and_commit(self):
        self.push()

        def post(body):
            if body["action"] == "commit":
                pool.leave_pool(self.pid, who="mira")
            return contributions.run(self.pid, body, who="bay")

        with self.assertRaises(pool.ColabPoolError):
            colab_public.publish(self.host.sharing.client, post, self.asset, "mira")
        self.assertFalse(self.pending())
        self.assertFalse(self.staged())
        self.assertFalse(self.fake.children_named(self.dest, "orbit-v2"))
        self.cli("bay", "publish", self.asset, "--from", "mira", ok=False)

    def test_email_change_and_forged_binding(self):
        body = dict(resource=self.asset, action="prepare")
        info = contributions.run(self.pid, body, who="mira")
        for change in (dict(binding="stale"), dict(user="bay")):
            request = dict(body, action="submit", binding=info["binding"], source_id="example")
            with self.assertRaises(pool.ColabPoolError):
                contributions.run(self.pid, {**request, **change}, who="mira")
        self.push()
        users.set_google_email("mira", "other@example.org")
        self.assertFalse(self.pending())
        self.cli("bay", "publish", self.asset, "--from", "mira", ok=False)
        self.assertFalse(self.fake.children_named(self.dest, "orbit-v2"))

    def test_reject_and_withdraw(self):
        self.push()
        self.cli("mira", "withdraw", self.asset)
        self.assertFalse(self.pending())
        self.asset = "weights/halo-7b-v1"
        self.push()
        self.cli("bay", "reject", self.asset, "--from", "mira")
        self.assertFalse(self.pending())
        self.assertFalse(self.cli("mira", "ls", "--public")["entries"])

    def test_replaced_source_shortcuts_and_permission_conflict(self):
        self.push()
        source, = [r for r in self.fake.items.values() if r["name"] == "orbit-v2"]
        shortcut = self.fake.add_shortcut(source["id"], "shortcut", self.dest)
        self.cli("bay", "publish", self.asset, "--from", "mira", ok=False)
        del self.fake.items[shortcut]
        self.fake.writer = True
        self.cli("bay", "publish", self.asset, "--from", "mira", ok=False)
        self.fake.writer = False
        source["name"] = "changed"
        self.fake.add_folder(source["parents"][0], "orbit-v2", owner="mira")
        self.cli("bay", "publish", self.asset, "--from", "mira", ok=False)
        self.assertFalse(self.fake.children_named(self.dest, "orbit-v2"))

    def test_automatic_failure_invisible_and_manual_retry(self):
        self.cli("bay", "policy", "auto_append")
        self.push()
        self.fake.copy_error = True
        self.host.send_heartbeat(sessions=[])
        self.host._public_thread.join(5)
        row, = self.pending()
        self.assertEqual(row["state"], "failed")
        self.assertIn("传输", row["error"])
        self.assertFalse(self.cli("mira", "ls", "--public")["entries"])
        self.assertFalse(self.staged())
        self.fake.copy_error = False
        self.cli("bay", "publish", self.asset, "--from", "mira")

    def test_conflicting_name_already_on_drive(self):
        self.fake.add_file(self.dest, "orbit-v2", b"old")
        self.assertIn("新版本", self.push(ok=False))
        self.assertIn("新版本", self.push("bay", ok=False))
        self.assertEqual(self.fake.upload_calls, 0)
        self.assertEqual(self.fake.children_named(self.dest, "orbit-v2")[0]["data"], b"old")

    def test_manual_destination_rejects_alias_and_category_id(self):
        self.fake.add_shortcut("root", "alias", self.dest)
        for root, path in (("root", "alias/orbit-v2"), (self.dest, "orbit-v2")):
            with self.subTest(root=root), self.assertRaises(DS.DriveSyncError):
                DS.run_action(dict(action="push_out", access_token="bay", root_folder_id=root,
                                   dest_remote_spec=path, out_dir=str(self.src)), opener=self.opener)
        self.assertFalse(self.fake.children_named(self.dest, "orbit-v2"))

    def test_policy_changed_before_commit_and_member_cannot_impersonate_provider(self):
        self.cli("bay", "policy", "submit")
        self.push()
        base = dict(resource=self.asset, user="mira")
        for actor in ("mira", "admin1"):
            with self.assertRaises(pool.ColabPoolError):
                contributions.run(self.pid, dict(base, action="begin", provider_id="fake", is_owner=True), who=actor)
        with self.assertRaises(pool.ColabPoolError):
            contributions.run(self.pid, dict(base, action="begin"), provider_id="fake")
        self.cli("bay", "policy", "auto_append")

        def post(body):
            if body["action"] == "commit":
                pool.update_pool_config(self.pid, dict(public_policy="submit"), who="bay")
            return contributions.run(self.pid, body, provider_id="local")

        with self.assertRaises(pool.ColabPoolError):
            colab_public.publish(self.host.sharing.client, post, self.asset, "mira")
        self.assertFalse(self.fake.children_named(self.dest, "orbit-v2"))
        self.assertFalse(self.staged())

    def test_approve_in_submit_mode_triggers_provider_publish(self):
        self.cli("bay", "policy", "submit")
        self.push()
        code, resp = self.host.send_heartbeat(sessions=[])
        self.assertEqual(code, 200)
        self.assertNotIn("public_assignment", resp)
        res = self.call("bay", f"/api/colab/pools/{self.pid}/public",
                        dict(action="approve", user="mira", resource=self.asset))
        self.assertEqual(res["state"], "approved")
        self.assertEqual(self.pending()[0]["state"], "approved")
        pview = pool.get_pool(self.pid, default_if_missing=True)
        self.assertEqual(provider.public_assignment(pview, {"drive_public_ready": False}), {})
        self.host.send_heartbeat(sessions=[])
        self.host._public_thread.join(5)
        self.assertFalse(self.pending())
        self.assertEqual(self.cli("mira", "ls", "--public")["entries"][0]["name"], self.asset)

    def test_approve_permissions_and_state_cleanup(self):
        self.join("rowan")
        self.cli("bay", "policy", "submit")
        self.push()
        req = dict(action="approve", user="mira", resource=self.asset)
        for actor in ("admin1", "rowan", "mira"):
            with self.assertRaises(client.Failed) as err:
                self.call(actor, f"/api/colab/pools/{self.pid}/public", req)
            self.assertEqual(err.exception.code, 403)
        with self.assertRaises(pool.ColabPoolError) as err:
            contributions.run(self.pid, req, provider_id="local")
        self.assertEqual(err.exception.code, 403)
        with self.assertRaises(pool.ColabPoolError):
            contributions.run(self.pid, dict(action="approve", user="bay", resource=self.asset), who="bay")
        self.cli("bay", "policy", "owner_only")
        with self.assertRaises(pool.ColabPoolError) as err:
            contributions.run(self.pid, req, who="bay")
        self.assertEqual(err.exception.code, 403)
        self.cli("bay", "policy", "submit")
        self.assertEqual(contributions.run(self.pid, req, who="bay")["state"], "approved")
        self.cli("mira", "withdraw", self.asset)
        self.assertFalse(self.pending())
        self.asset = "datasets/orbit-v3"
        self.push()
        contributions.run(self.pid, dict(req, resource=self.asset), who="bay")
        self.cli("bay", "reject", self.asset, "--from", "mira")
        self.assertFalse(self.pending())
        self.asset = "datasets/orbit-v4"
        self.push()
        contributions.run(self.pid, dict(req, resource=self.asset), who="bay")
        users.set_google_email("mira", "other@example.org")
        self.assertFalse(self.pending())

    def test_approve_failed_item_priority_and_cli_publish(self):
        self.join("rowan")
        self.push()
        self.fake.copy_error = True
        self.host.send_heartbeat(sessions=[])
        self.host._public_thread.join(5)
        self.assertEqual(self.pending()[0]["state"], "failed")
        self.fake.copy_error = False
        self.asset = "datasets/orbit-v3"
        self.push("rowan")
        apv = contributions.run(self.pid, dict(action="approve", user="mira", resource="datasets/orbit-v2"), who="bay")
        self.assertEqual(apv["state"], "approved")
        pview = pool.get_pool(self.pid, default_if_missing=True)
        self.assertEqual(provider.public_assignment(pview, {"drive_public_ready": True}),
                         {"public_assignment": dict(user="mira", resource="datasets/orbit-v2")})
        self.assertEqual(provider.public_assignment({**pview, "public_policy": "owner_only"}, {"drive_public_ready": True}), {})
        res = self.cli("bay", "publish", "datasets/orbit-v2", "--from", "mira")
        self.assertEqual(res["path"], "$LABMON_PUBLIC/datasets/orbit-v2")

    def test_approved_claim_commit_rules_and_competing_conflict(self):
        self.join("rowan")
        self.push()
        self.push("rowan")
        contributions.run(self.pid, dict(action="approve", user="mira", resource=self.asset), who="bay")
        contributions.run(self.pid, dict(action="approve", user="rowan", resource=self.asset), who="bay")

        def to_submit(body):
            if body["action"] == "commit":
                pool.update_pool_config(self.pid, dict(public_policy="submit"), who="bay")
            return contributions.run(self.pid, body, provider_id="local")

        out = colab_public.publish(self.host.sharing.client, to_submit, self.asset, "mira")
        self.assertEqual(out["state"], "published")
        row, = self.pending()
        self.assertEqual((row["user"], row["state"]), ("rowan", "failed"))
        self.asset = "datasets/orbit-v4"
        self.push()
        contributions.run(self.pid, dict(action="approve", user="mira", resource=self.asset), who="bay")

        def to_owner_only(body):
            if body["action"] == "commit":
                pool.update_pool_config(self.pid, dict(public_policy="owner_only"), who="bay")
            return contributions.run(self.pid, body, provider_id="local")

        with self.assertRaises(pool.ColabPoolError) as err:
            colab_public.publish(self.host.sharing.client, to_owner_only, self.asset, "mira")
        self.assertEqual(err.exception.code, 403)
        self.assertFalse(self.staged())

    def test_single_file_failed_verification(self):
        self.src = self.src / "model.pt"
        self.push()
        for user in ("mira", "bay"):
            with self.subTest(user=user), patch.object(DS, "_check_uploaded_meta", side_effect=DS.DriveSyncError("校验失败")):
                if user == "bay":
                    self.push("bay", ok=False)
                else:
                    self.cli("bay", "publish", self.asset, "--from", user, ok=False)
                self.assertFalse(self.staged())

    def test_cleanup_failure_preserves_rejection(self):
        self.push()
        drive = self.host.sharing.client

        def post(body):
            if body["action"] == "commit":
                contributions.run(self.pid, dict(action="withdraw", resource=self.asset), who="mira")
            return contributions.run(self.pid, body, who="bay")

        with patch.object(drive, "delete_item", side_effect=OSError("私有信息")), self.assertLogs(
                colab_public.__name__, "WARNING") as logs, self.assertRaises(pool.ColabPoolError) as error:
            colab_public.publish(drive, post, self.asset, "mira")
        self.assertEqual(error.exception.code, 409)
        self.assertNotIn("私有信息", str(logs.output))
        self.assertEqual(len(self.staged()), 1)

    def test_lost_commit_response_keeps_target(self):
        self.push()
        job = {}

        def post(body):
            result = contributions.run(self.pid, body, who="bay")
            if body["action"] == "commit":
                job.update(body)
                raise TimeoutError
            return result

        with self.assertRaises(TimeoutError):
            colab_public.publish(self.host.sharing.client, post, self.asset, "mira")
        self.assertEqual(self.pending()[0]["state"], "uncertain")
        self.assertEqual([item["id"] for item in self.staged()], [job["target_id"]])

    def test_uncertain_final_move_reserves_name_and_unblocks_queue(self):
        self.join("rowan")
        self.push()
        self.push("rowan")
        self.cli("bay", "policy", "auto_append")
        with patch.object(colab_public, "_move", side_effect=TimeoutError):
            self.host.send_heartbeat(sessions=[])
            self.host._public_thread.join(5)
        self.assertEqual(len(self.staged()), 1)
        self.assertCountEqual([r["state"] for r in self.pending()], ["failed", "uncertain"])
        self.assertFalse(self.cli("mira", "ls", "--public")["entries"])
        self.assertIn("新版本", self.push("bay", ok=False))
        self.asset = "datasets/orbit-v3"
        self.push()
        self.host.send_heartbeat(sessions=[])
        self.host._public_thread.join(5)
        self.assertEqual(self.cli("mira", "ls", "--public")["entries"][0]["name"], self.asset)

    def test_upload_rejects_links_wrong_account_and_interruption(self):
        with patch.object(self.fake, "_handle_about", return_value=(200, b'{"user":{"permissionId":"other"}}', {})):
            self.push(ok=False)
        self.assertEqual(self.fake.upload_calls, 0)
        (self.src / "alias").symlink_to(self.src / "model.pt")
        self.push(ok=False)
        self.push("bay", ok=False)
        self.assertFalse(self.staged())
        self.assertFalse(self.pending())
        self.assertFalse(self.cli("mira", "ls", "--public")["entries"])
