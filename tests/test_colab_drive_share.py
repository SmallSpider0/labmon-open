"""离池撤权从供给端目录核验到看板确认的离线回归。"""
import json

from labmon import agent, colab_drive_sync as sync, colabpool as pool, store
from labmon.colab_drive_setup import DriveSetup
from labmon.colab_host import ProviderLocalState
from tests import fixtures
from tests.sizes import MediumTest
from tests.test_colab_drive import _make_drive_opener
from tests.test_colab_drive_setup import MemoryDrive


class DriveRevokeTest(MediumTest):
    pid = "colab:alpha"

    def setUp(self):
        tmp = fixtures.isolated(self)
        self.state = ProviderLocalState(tmp / "provider.json", self.pid)
        self.drive = MemoryDrive()
        self.setup = DriveSetup(self.pid)
        self.setup.client = sync.DriveV3Client("tok-valid-1", strict_paths=True, opener=_make_drive_opener(self.drive))
        self.setup.folder_id = self.drive.add_folder("root", "pool")
        self.users = self.setup.users_id = self.drive.add_folder(self.setup.folder_id, "users")
        fixtures.add_account("alpha", "admin", t=100)
        fixtures.add_account("beta", "user", t=100)
        fixtures.join_colab_pool(self.pid, "beta", who="alpha")
        grant = self.poll()
        ack = self.setup.execute(grant["op"], grant["payload"], self.state, grant["op_id"])
        self.assertTrue(ack["ok"], ack)
        pool.handle_provider_ack(self.pid, ack, provider_id="local")
        self.fid = ack["folder_id"]
        pool.leave_pool(self.pid, who="beta")
        self.cmd = self.poll()
        self.assertEqual(self.cmd["op"], "drive_revoke")
        self.payload = self.cmd["payload"]
        self.drive.requests.clear()

    def poll(self):
        hb = dict(sessions=[], reconciled=True, drive_share_protocol=1, drive_share_ready=True,
                  drive_scope_level="full", drive_setup_code="ready")
        pool.handle_provider_heartbeat(self.pid, hb, provider_id="local")
        pool.colab_grab_tick(self.pid)
        cmd, = agent.provider_poll(self.pid, timeout=0)["commands"]
        return cmd

    def execute(self, op="drive_revoke"):
        return self.setup.execute(op, self.payload, self.state, self.cmd["op_id"])

    def check_revoked(self):
        self.assertTrue(pool.member_management(self.pid, who="alpha")["revocations"])
        ack = self.execute()
        self.assertTrue(ack["ok"], ack)
        pool.handle_provider_ack(self.pid, ack, provider_id="local")
        with store.colab_read_conn() as conn:
            row = conn.execute("SELECT state,permission_id,granted_email FROM colab_drive_shares WHERE pool_id=? AND user='beta'",
                               (self.pid,)).fetchone()
            self.assertEqual(tuple(row), ("revoked", None, None))
        self.assertFalse(pool.member_management(self.pid, who="alpha")["revocations"])

    def test_deleted(self):
        del self.drive.items[self.fid]
        self.check_revoked()
        self.assertTrue(all(method == "GET" for method, _, _ in self.drive.requests))

    def test_trashed(self):
        self.drive.items[self.fid]["trashed"] = True
        self.check_revoked()
        self.assertFalse(self.drive.permissions)
        self.assertTrue(self.drive.items[self.fid]["trashed"])

    def test_trash_delete_denied(self):
        self.drive.items[self.fid]["trashed"] = True
        self.drive.faults.insert(0, lambda method, *_: (403, b"{}", {}) if method == "DELETE" else None)
        ack = self.execute()
        self.assertFalse(ack["ok"])
        self.assertEqual(ack["error_code"], "policy")
        self.assertTrue(self.drive.permissions)

    def test_trash_permission_already_removed(self):
        self.drive.items[self.fid]["trashed"] = True

        def removed(method, *_):
            if method == "DELETE":
                self.drive.permissions.clear()
                return 404, b"{}", {}

        self.drive.faults.insert(0, removed)
        self.check_revoked()
        self.assertFalse(self.drive.permissions)

    def test_unconfirmed_deletion(self):
        def missing(method, url, *_):
            if f"/files/{self.fid}?" in url:
                return 404, b"{}", {}

        self.drive.faults.insert(0, missing)
        # 活跃列表仍有原目录，单次读取 404 不足以确认已删除。
        self.assertEqual(self.execute()["error_code"], "binding_conflict")
        self.drive.faults.pop(0)
        self.drive.items[self.fid]["trashed"] = True
        self.drive.faults.insert(0, lambda method, url, *_: (404, b"{}", {}) if f"/{self.fid}/permissions?" in url else None)
        self.assertEqual(self.execute()["error_code"], "binding_conflict")
        self.assertTrue(self.drive.permissions)

    def test_replacement_and_duplicates(self):
        self.drive.add_folder(self.users, "beta")
        self.assertEqual(self.execute()["error_code"], "binding_conflict")
        del self.drive.items[self.fid]
        self.assertEqual(self.execute()["error_code"], "binding_conflict")
        self.assertTrue(self.drive.permissions)

    def test_parent_permission(self):
        del self.drive.items[self.fid]
        for match in (dict(id="key"), dict(id="other", emailAddress="BETA@example.org")):
            body = json.dumps(dict(permissions=[dict(type="user", **match)])).encode()
            self.drive.faults.insert(0, lambda method, url, *_, body=body: (200, body, {}) if "/permissions?" in url else None)
            self.assertEqual(self.execute()["error_code"], "permission_conflict")

    def test_invalid_binding(self):
        item = self.drive.items[self.fid]
        for change in (dict(name="other"), dict(parents=["root"]), dict(mimeType="text/plain")):
            self.drive.items[self.fid] = dict(item, trashed=True, **change)
            self.assertEqual(self.execute()["error_code"], "binding_conflict")
        del self.drive.items[self.fid]
        self.drive.items[self.users]["name"] = "other"
        self.assertEqual(self.execute()["error_code"], "binding_conflict")
        self.drive.items[self.users]["name"] = "users"
        self.payload.pop("folder_id")
        self.assertEqual(self.execute()["error_code"], "binding_conflict")
        self.assertTrue(self.drive.permissions)

    def test_grant_stays_strict(self):
        self.drive.items[self.fid]["trashed"] = True
        self.assertEqual(self.execute("drive_grant")["error_code"], "binding_conflict")
        del self.drive.items[self.fid]
        self.assertEqual(self.execute("drive_grant")["error_code"], "binding_conflict")
        self.assertTrue(all(method == "GET" for method, _, _ in self.drive.requests))

    def test_legacy_typo_email_revoke_allowed(self):
        self.payload["google_email"] = "beta@gamil.com"
        self.drive.permissions["key"]["emailAddress"] = "beta@gamil.com"
        ack = self.execute()
        self.assertTrue(ack["ok"], ack)
        self.assertFalse(self.drive.permissions)

    def test_classify_non_google_account_vs_policy(self):
        from labmon import colab_drive_setup as CDSU
        from labmon.colab_pool import sharing

        non_google_cases = [
            (400, {"error": {"code": 400, "message": "Bad Request. User message: \"Since there is no Google account associated with this email address, you must check the Notify people box.\"", "errors": [{"reason": "invalidSharingRequest"}]}}),
            (403, {"error": {"code": 403, "message": "Cannot share with non-Google account.", "errors": [{"reason": "cannotShareWithNonGoogleAccount"}]}}),
            (403, {"error": {"code": 403, "message": "The user does not have a Google account.", "errors": [{"reason": "forbidden"}]}}),
            (400, {"error": {"code": 400, "message": "Invalid email", "errors": [{"reason": "invalidSharingRequest"}]}}),
        ]
        policy_cases = [
            (403, {"error": {"code": 403, "message": "Sharing outside your organization is restricted.", "errors": [{"reason": "domainPolicy"}]}}),
            (403, {"error": {"code": 403, "message": "Forbidden", "errors": [{"reason": "sharingOutOfDomainNotAllowed"}]}}),
            (403, {"error": {"code": 403, "message": "Forbidden", "errors": [{"reason": "cannotShareExternally"}]}}),
            (400, {"error": {"code": 400, "message": "Sharing outside your organization is not allowed", "errors": [{"reason": "invalidSharingRequest"}]}}),
            (403, {}),
        ]
        for status, payload in non_google_cases:
            err = sync.DriveSyncError(f"Drive API POST HTTP {status}: {json.dumps(payload)}", status=status)
            self.assertEqual(CDSU.classify(err), "recipient_invalid", (status, payload))
        for status, payload in policy_cases:
            err = sync.DriveSyncError(f"Drive API POST HTTP {status}: {json.dumps(payload)}", status=status)
            self.assertEqual(CDSU.classify(err), "policy", (status, payload))
        self.assertNotIn("recipient_invalid", sharing.RETRYABLE_ERRORS)
        self.assertNotIn("policy", sharing.RETRYABLE_ERRORS)

    def test_grant_non_google_403_not_uncertain_and_no_retry(self):
        from labmon.colab_pool import sharing

        body = json.dumps({"error": {"code": 403, "message": "No Google account associated with this email address", "errors": [{"reason": "invalidSharingRequest"}]}}).encode()
        self.drive.faults.insert(0, lambda method, url, *_: (403, body, {}) if method == "POST" and "/permissions" in url else None)
        self.drive.permissions.clear()
        self.drive.items[self.fid]["trashed"] = False
        ack = self.execute("drive_grant")
        self.assertFalse(ack["ok"])
        self.assertEqual(ack["error_code"], "recipient_invalid")
        self.assertNotIn("uncertain", ack)
        post_reqs = [r for r in self.drive.requests if r[0] == "POST" and "/permissions" in r[1]]
        self.assertEqual(len(post_reqs), 1)
        with store.colab_read_conn() as conn:
            self.assertEqual(sharing._one(conn, "pool_id=? AND user=?", (self.pid, "beta"))["state"], "revoking")
