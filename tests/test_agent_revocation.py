"""常驻 Agent 永久删除。仅用隔离清单、真实令牌存储和内存 HTTP。"""
import hashlib
import hmac
import io
import json
import secrets
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from labmon import agent as AG, backup, config as C, exthost as EH, lease as LS, serve, service, users as U
from tests import fixtures
from tests.sizes import MediumTest

DAY = 86400
HID = "node-test"


def sign(key, fields):
    raw = json.dumps(fields, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hmac.new(bytes.fromhex(key), raw, hashlib.sha256).hexdigest()


class AgentRevocationTest(MediumTest):
    def setUp(self):
        self.root = fixtures.isolated(self, lan="on", reset_overview=True)
        self.clock = fixtures.Clock(fixed=1800000000).install(self)
        LS.decide({}, [])
        self.admin = fixtures.make_token("admin", scopes=("read", "project", "admin"))
        self.owner = fixtures.make_token("member", "user", ("read", "project"))
        self.who = U.Ident("member", "user", frozenset({"read", "project"}), "token", None)
        self.enterContext(mock.patch.object(AG, "_bundle_sha", return_value="test"))
        self.enterContext(mock.patch.object(serve, "log"))
        self.token = self.add()
        self.host = C.user_hosts()[0]
        self.ident = self.auth(self.token)
        self.digest = self.ident.token_hash
        self.gen = self.host["host_gen"]
        self.iid = secrets.token_hex(16)
        self.headers = {
            "X-Labmon-Agent-Revocation": "1", "X-Labmon-Host-Id": HID,
            "X-Labmon-Host-Gen": self.gen, "X-Labmon-Install-Id": self.iid,
            "X-Labmon-Agent-Nonce": secrets.token_hex(16),
        }

    def add(self):
        return EH.add_external({"id": HID, "transport": "agent"}, self.who)["agent_token"]

    def auth(self, token):
        return AG.auth({"Authorization": "Bearer " + token})

    def bind(self):
        self.key = AG.provision_revocation(self.ident, self.gen, self.iid)

    def request(self, route="bundle", *, headers=None, token=None, body=None):
        if body is None and route in ("sync", "ack"):
            body = {}
        code, _, raw = fixtures.memory_request("/api/agent/" + route, token or self.token, body=body,
                                              headers=self.headers if headers is None else headers)
        return code, json.loads(raw)

    def delete(self):
        return EH.remove_external(HID, self.who)

    def tombs(self):
        return AG._read_tokens(fresh=True)["deleted_hosts"]

    def advance(self, seconds):
        self.clock.advance(seconds)
        LS.decide({}, [])

    def test_generation_rotation_and_same_name(self):
        self.assertRegex(self.gen, "^[0-9a-f]{32}$")
        self.bind()
        rotated = EH.token_external(HID, self.who, rotate=True)["agent_token"]
        self.assertEqual(self.gen, C.user_hosts()[0]["host_gen"])
        self.assertEqual(self.tombs(), {})
        with self.assertRaises(U.Denied):
            AG.provision_revocation(self.ident, self.gen, self.iid)
        self.assertEqual(self.request()[0], 401)
        now = self.auth(rotated)
        new_key = AG.provision_revocation(now, self.gen, self.iid)
        self.assertNotEqual(new_key, self.key)
        self.delete()
        new = self.add()
        self.assertNotEqual(self.gen, C.user_hosts()[0]["host_gen"])
        self.assertEqual(self.auth(new).host_id, HID)
        self.assertEqual(self.request()[0], 401)
        self.assertEqual(self.request(token=rotated)[0], 410)
        ch = AG._chan(HID)
        ch.pending.append({"op": "ping"})
        with self.assertRaises(U.Denied):
            AG.poll(HID, 0, token_hash=now.token_hash)
        with self.assertRaises(U.Denied):
            AG.sync(HID, {}, token_hash=now.token_hash)
        with self.assertRaises(U.Denied):
            AG.ack(HID, {"cmd_id": "test"}, token_hash=now.token_hash)
        self.assertEqual(len(ch.pending), 1)

    def test_no_binding_from_sync_or_second_install(self):
        body = dict(revocation_protocol=1, install_id=self.iid, host_gen=self.gen)
        self.assertEqual(self.request("sync", body=dict(body, revocation_key="x"))[0], 401)
        self.bind()
        with self.assertRaises(U.Denied):
            AG.provision_revocation(self.ident, self.gen, secrets.token_hex(16))
        for wrong in (dict(install_id="0"*32), dict(host_gen="1"*32), dict(revocation_protocol=True)):
            self.assertEqual(self.request("sync", body={**body, **wrong})[0], 401)
        code, res = self.request("sync", body=body)
        self.assertEqual(code, 200)
        self.assertNotIn(self.key, json.dumps([res, AG.token_info(HID), EH.token_external(HID, self.who)]))
        self.assertNotIn(self.key, AG.token_path().read_text(encoding="utf-8"))
        self.assertTrue(self.delete()["uninstall_pending"])

    def test_signed_receipt_all_routes_and_non_disclosure(self):
        self.bind()
        with mock.patch.object(service, "notify") as push:
            result = self.delete()
            push.assert_not_called()
        self.assertTrue(result["token_removed"] and result["uninstall_pending"])
        self.assertTrue({"key_removed", "msg", "id"} <= result.keys())
        self.assertEqual(self.tombs()[self.digest]["state"], "committed")
        self.assertNotIn(self.digest, AG._read_tokens()["tokens"])
        with self.assertRaises(U.Denied):
            self.auth(self.token)
        for route in ("poll", "sync", "bundle", "ack"):
            nonce = secrets.token_hex(16)
            self.headers["X-Labmon-Agent-Nonce"] = nonce
            code, res = self.request(route)
            self.assertEqual(code, 410)
            proof = res.pop("proof")
            now = int(self.clock.time())
            self.assertEqual(res, dict(code="host_deleted", protocol=1, host_id=HID, host_gen=self.gen,
                                       install_id=self.iid, nonce=nonce, issued_at=now, expires_at=now + 300,
                                       deletion_id=self.tombs()[self.digest]["deletion_id"]))
            self.assertEqual(proof, sign(self.key, res))
            self.assertNotEqual(proof, sign(self.digest, res))
            self.assertNotEqual(proof, sign(self.key, dict(res, nonce="0"*32)))
            for secret in (self.digest, self.token, self.key):
                self.assertNotIn(secret, json.dumps([res, result]))
        self.assertEqual(self.request("source")[0], 401)

    def test_refusals_look_like_unknown_token(self):
        self.bind()
        self.delete()
        unknown = self.request(token=AG.TOKEN_PREFIX + secrets.token_hex(32))
        self.assertEqual(unknown[0], 401)
        for field in self.headers:
            for bad in (None, "x", "0"*31, "G"*32, "0"*33):
                headers = dict(self.headers)
                if bad is None:
                    del headers[field]
                else:
                    headers[field] = bad
                self.assertEqual(self.request(headers=headers), unknown)
        for field in ("X-Labmon-Install-Id", "X-Labmon-Host-Gen"):
            self.assertEqual(self.request(headers={**self.headers, field: secrets.token_hex(16)}), unknown)
        self.clock.advance(LS.TTL)
        self.assertEqual(self.request(), unknown)
        LS.decide({}, [])
        root = self.root / "state" / "agent_revocation.key"
        for val in (b"", secrets.token_bytes(32)):
            root.write_bytes(val)
            self.assertEqual(self.request(), unknown)
        root.unlink()
        self.assertEqual(self.request(), unknown)

    def test_lifetime_and_pruning(self):
        self.bind()
        self.delete()
        row = self.tombs()[self.digest]
        self.assertEqual(row["expires_at"] - row["deleted_at"], 180 * DAY)
        AG.clear_host(HID)
        AG.issue_provider_token("colab:admin", "admin", t=self.clock.time())
        self.advance(180*DAY - 1)
        self.assertEqual(self.request()[0], 410)
        self.assertEqual(row, self.tombs()[self.digest])
        self.advance(1)
        self.assertEqual(self.request()[0], 401)
        LS.set_marker(False, "测试")
        EH.maintain_agent_deletions()
        self.assertIn(self.digest, self.tombs())
        LS.set_marker(True, "测试")
        LS.decide({}, [])
        EH.maintain_agent_deletions()
        self.assertEqual(self.tombs(), {})
        self.assertTrue(AG._read_tokens()["provider_epochs"])

    def completion(self):
        code, receipt = self.request()
        self.assertEqual(code, 410)
        self.headers["X-Labmon-Agent-Nonce"] = secrets.token_hex(16)
        data = dict(code="uninstall_completed", protocol=1, host_id=HID, host_gen=self.gen,
                    install_id=self.iid, deletion_id=receipt["deletion_id"], nonce=self.headers["X-Labmon-Agent-Nonce"])
        return dict(data, proof=sign(self.key, data))

    def test_completion_is_restricted_and_never_renews(self):
        self.bind()
        self.delete()
        self.advance(2*DAY)
        done = self.completion()
        for field in done:
            bad = dict(done)
            bad[field] = "0"*32
            self.assertEqual(self.request("ack", body=bad)[0], 401)
        self.assertEqual(self.request("ack", body=dict(done, cmd_id="test"))[0], 401)
        self.assertEqual(self.request("ack", body=done, token=AG.TOKEN_PREFIX + "invalid")[0], 401)
        self.assertEqual(self.tombs()[self.digest]["state"], "committed")
        self.assertEqual(self.request("ack", body=done), (200, {"ok": True}))
        row = self.tombs()[self.digest]
        self.assertEqual(row["state"], "acknowledged")
        self.assertEqual(row["expires_at"], self.clock.time() + 7*DAY)
        self.advance(7*DAY - 1)
        for route in ("poll", "sync", "bundle", "ack"):
            self.assertEqual(self.request(route)[0], 401)
        self.assertEqual(self.request("ack", body=done)[0], 401)
        EH.maintain_agent_deletions()
        self.assertEqual(self.tombs()[self.digest], row)
        self.advance(1)
        EH.maintain_agent_deletions()
        self.assertFalse(self.tombs())

    def test_unbound_and_non_deletions(self):
        self.assertFalse(self.delete()["uninstall_pending"])
        self.assertEqual(self.request()[0], 401)
        before = self.tombs()
        raw = self.add()
        digest = self.auth(raw).token_hash
        self.assertTrue(AG.revoke_token(HID, token_hash=digest))
        self.assertEqual(self.tombs(), before)
        EH.token_external(HID, self.who, rotate=True)
        with mock.patch.object(EH, "validate_target", return_value=("node.invalid", 22)), \
                mock.patch.object(EH.PF, "ensure_ssh_key", return_value=dict(pubkey="", fingerprint="", auth_cmd="")):
            EH.edit_external(HID, {"transport": "ssh", "ssh": "node.invalid"}, self.who)
        self.assertIsNone(AG.token_info(HID))
        self.assertNotIn("host_gen", C.user_hosts()[0])
        self.assertEqual(self.tombs(), before)

    def test_storage_failure_does_not_overwrite_or_sign(self):
        self.bind()
        self.delete()
        path = AG.token_path()
        raw = path.read_text(encoding="utf-8")
        for broken in ("{", "{}", "[]", '{"tokens":null}', '{"tokens":{}, "deleted_hosts":[]}',
                       '{"tokens":{},"tokens":{}}', raw.replace('"committed"', 'null')):
            path.write_text(broken, encoding="utf-8")
            self.assertEqual(self.request()[0], 401)
            with self.assertRaises(AG.TokenStoreError):
                AG.revoke_token(HID)
            self.assertEqual(path.read_text(encoding="utf-8"), broken)
        path.write_text(raw, encoding="utf-8")
        self.assertEqual(self.request()[0], 410)
        original = Path.read_text
        def unreadable(p, *args, **kwargs):
            if p == path:
                raise PermissionError
            return original(p, *args, **kwargs)
        with mock.patch.object(Path, "read_text", unreadable):
            self.assertEqual(self.request()[0], 401)
            with self.assertRaises(AG.TokenStoreError):
                AG.issue_token(HID, self.who.name)
        self.assertEqual(path.read_text(encoding="utf-8"), raw)

    def test_prepared_rollback_and_recovery(self):
        self.bind()
        with mock.patch.object(C, "write_atomic", side_effect=OSError):
            with self.assertRaises(OSError):
                self.delete()
        self.assertFalse(self.tombs())
        self.assertEqual(self.auth(self.token), self.ident)
        with C.HOSTS_LOCK:
            AG.prepare_deletion(self.host)
        self.assertEqual(self.tombs()[self.digest]["state"], "prepared")
        with self.assertRaises(C.ConfigError):
            AG.issue_token(HID, "member")
        EH.maintain_agent_deletions()
        self.assertFalse(self.tombs())
        with C.HOSTS_LOCK:
            deletion_id = AG.prepare_deletion(self.host)
            C.remove_host(HID, "测试", deletion_id=deletion_id, host_gen=self.gen)
        self.assertEqual(self.request()[0], 401)
        LS.set_marker(False, "测试")
        serve._maintain_agent_deletions()
        self.assertEqual(self.tombs()[self.digest]["state"], "prepared")
        LS.set_marker(True, "测试")
        LS.decide({}, [])
        serve._maintain_agent_deletions()
        self.assertEqual(self.tombs()[self.digest]["state"], "committed")
        self.assertEqual(self.request()[0], 410)

    def test_recovery_requires_commit_evidence_and_generation(self):
        self.bind()
        with C.HOSTS_LOCK:
            deletion_id = AG.prepare_deletion(self.host)
            C.remove_host(HID, "测试", deletion_id=deletion_id, host_gen=self.gen)
        file = C.hosts_file()
        mark = file.read_text(encoding="utf-8")
        file.unlink()
        serve._maintain_agent_deletions()
        self.assertEqual(self.tombs()[self.digest]["state"], "prepared")
        file.write_text("", encoding="utf-8")
        serve._maintain_agent_deletions()
        self.assertEqual(self.request()[0], 401)
        file.write_text(mark, encoding="utf-8")
        with AG._edit_tokens() as data:
            data["tokens"][self.digest]["host_gen"] = secrets.token_hex(16)
        serve._maintain_agent_deletions()
        self.assertEqual(self.tombs()[self.digest]["state"], "prepared")
        self.assertEqual(self.request()[0], 401)

    def test_standby_cascade_then_primary(self):
        self.bind()
        LS.set_marker(False, "测试")
        path = "/api/users/remove"
        code, _, raw = fixtures.memory_request(path, self.admin, body={"name": "member"})
        self.assertEqual(code, 409)
        self.assertIs(json.loads(raw)["standby"], True)
        self.assertTrue(U.account("member"))
        self.assertEqual(self.auth(self.token), self.ident)
        self.assertFalse(self.tombs())
        self.assertEqual(self.request()[0], 409)
        fixtures.make_token("empty", "user", ("read",))
        # 不涉及常驻机时沿用账号侧权限，由后续池成员清理自行检查主租约。
        with mock.patch.object(serve.CLP, "remove_user_memberships"):
            self.assertEqual(fixtures.memory_request(path, self.admin, body={"name": "empty"})[0], 200)
        LS.set_marker(True, "测试")
        LS.decide({}, [])
        self.assertEqual(fixtures.memory_request(path, self.admin, body={"name": "member"})[0], 200)
        self.assertFalse(U.account("member"))
        self.assertFalse(C.user_hosts())
        self.assertEqual(self.request()[0], 410)

    def test_force_requires_boolean(self):
        def remove(body):
            return fixtures.memory_request("/api/hosts/external/" + HID, self.owner, body=body, method="DELETE")[0]
        snap = dict(hosts=[dict(id=HID, status=dict(running=[{"name": "job"}]))])
        with mock.patch.object(EH, "snapshot", return_value=snap):
            for bad in ("false", "true", 1, 0, "", [], {}):
                self.assertEqual(remove({"force": bad}), 400)
            for default in ({}, {"force": None}, {"force": False}):
                self.assertEqual(remove(default), 409)
            self.assertFalse(self.tombs())
            self.assertEqual(remove({"force": True}), 200)

    def test_poll_wakes_for_committed_host(self):
        self.bind()
        ch = AG._chan(HID)
        waiting = threading.Event()
        wait = ch.cond.wait
        def barrier(timeout):
            waiting.set()
            return wait(timeout)
        with mock.patch.object(ch.cond, "wait", barrier), \
                mock.patch.object(serve.Handler, "connection", create=True), ThreadPoolExecutor(1) as executor:
            future = executor.submit(self.request, "poll?timeout=3")
            self.assertTrue(waiting.wait(2))
            self.delete()
            status, response = future.result(timeout=2)
        self.assertEqual(status, 410)
        self.assertEqual(response["code"], "host_deleted")
        with mock.patch.object(AG, "_chan", return_value=ch):
            with self.assertRaisesRegex(U.Denied, "常驻主机"):
                AG.poll(HID, 0)
            with self.assertRaisesRegex(U.Denied, "临时主机"):
                AG.poll(HID, 0, instance_id="test")

    def test_cold_backup_excludes_signing_key(self):
        self.bind()
        self.delete()
        key_file = AG.token_path().with_name("agent_revocation.key")
        with mock.patch.object(backup.DP, "head", return_value="0"*40):
            _, data = backup.make_bytes()
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            self.assertNotIn("state/agent_revocation.key", archive.getnames())
            saved = archive.extractfile("state/agent_tokens.json").read()
            self.assertNotIn(key_file.read_bytes(), saved)
            self.assertNotIn(self.key.encode("utf-8"), saved)
            self.assertIn(self.digest, json.loads(saved)["deleted_hosts"])

    def test_legacy_token_without_generation(self):
        path = C.hosts_file()
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        path.write_text("".join(x for x in lines if not x.startswith("host_gen")), encoding="utf-8")
        with AG._edit_tokens() as data:
            del data["tokens"][self.digest]["host_gen"]
        self.assertEqual(self.auth(self.token), self.ident)
        with self.assertRaises(U.Denied):
            self.bind()
        with mock.patch.object(C, "write_atomic", side_effect=OSError):
            with self.assertRaises(OSError):
                self.delete()
        self.assertEqual(self.auth(self.token), self.ident)
        self.assertFalse(self.tombs())
        self.assertFalse(self.delete()["uninstall_pending"])
        self.assertFalse(self.tombs())
        self.assertEqual(self.request()[0], 401)
        path.write_text("".join(x for x in lines if not x.startswith("host_gen")), encoding="utf-8")
        raw = EH.token_external(HID, self.who, rotate=True)["agent_token"]
        self.assertRegex(C.user_hosts()[0]["host_gen"], "^[0-9a-f]{32}$")
        self.assertEqual(self.auth(raw).host_id, HID)

    def test_failed_commit_is_recovered_before_recreation(self):
        self.bind()
        orig = AG.write_atomic
        def fail_commit(path, text, **kwargs):
            if path == AG.token_path() and '"committed"' in text:
                raise OSError
            return orig(path, text, **kwargs)
        with mock.patch.object(AG, "write_atomic", fail_commit):
            with self.assertRaises(U.Denied):
                self.delete()
        self.assertFalse(C.user_hosts())
        self.assertEqual(self.tombs()[self.digest]["state"], "prepared")
        self.assertEqual(self.request()[0], 401)
        fresh = self.add()
        self.assertEqual(self.auth(fresh).host_id, HID)
        self.assertEqual(self.request()[0], 410)
        self.assertEqual(self.tombs()[self.digest]["state"], "committed")

    def test_confirmation_and_delete_recheck_primary(self):
        self.bind()
        self.clock.advance(LS.TTL)
        with self.assertRaises(U.Denied) as ctx:
            self.delete()
        self.assertTrue(ctx.exception.extra["standby"])
        self.assertEqual(self.auth(self.token), self.ident)
        self.assertFalse(self.tombs())
        LS.decide({}, [])
        self.delete()
        done = self.completion()
        self.clock.advance(LS.TTL)
        self.assertEqual(self.request("ack", body=done)[0], 401)
        self.assertEqual(self.tombs()[self.digest]["state"], "committed")
        LS.set_marker(False, "测试")
        self.assertEqual(self.request("ack", body=done)[0], 409)
        self.assertEqual(self.tombs()[self.digest]["state"], "committed")

    def test_restored_config_and_transient_storage_error(self):
        self.bind()
        path = C.hosts_file()
        before = path.read_text(encoding="utf-8")
        self.delete()
        after = path.read_text(encoding="utf-8")
        path.write_text(before, encoding="utf-8")
        self.assertEqual(self.request()[0], 401)
        path.write_text(after, encoding="utf-8")
        with mock.patch.object(AG, "_read_tokens", side_effect=[AG.TokenStoreError(), AG._read_tokens()]):
            self.assertEqual(self.request()[0], 401)
        self.assertEqual(self.request()[0], 410)
