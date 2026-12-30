"""常驻 Agent 删除闭环。隔离看板走内存 HTTP，进程间事件走真实匿名管道。"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import queue
import secrets
import ssl
import subprocess
import sys
import threading
import urllib.error
import zipfile
from types import SimpleNamespace
from unittest import mock

from labmon import agent as AG, config as C, exthost as EH, labmon_agent as LA
from labmon import lease as LS, serve, users as U, workerctl
from tests import fixtures
from tests.sizes import MediumTest, SmallTest
from tests.test_agent_revocation import DAY, HID, sign


class ReceiptTest(SmallTest):
    def test_signed_but_invalid(self):
        identity = dict(host_id=HID, host_gen=secrets.token_hex(16), install_id=secrets.token_hex(16))
        key, nonce = secrets.token_hex(32), secrets.token_hex(16)
        binding = LA._RevocationBinding(identity, key, "", {})
        now = int(fixtures.Clock().time())
        fields = dict(identity, protocol=1, code="host_deleted", nonce=nonce,
                      issued_at=now, expires_at=now + 300, deletion_id=secrets.token_hex(16))

        def valid(obj, **kw):
            return binding.verify(410, dict(obj, proof=sign(key, obj)), nonce, now=kw.get("at", now))

        self.assertTrue(valid(fields))
        self.assertTrue(valid(fields, at=now - 30))
        for stamp in (now - 31, now + 300, now + 301):
            self.assertFalse(valid(fields, at=stamp))
        for field in fields:
            self.assertFalse(valid({k: v for k, v in fields.items() if k != field}))
        for wrong in (dict(host_id="other"), dict(host_gen=secrets.token_hex(16)),
                      dict(install_id=secrets.token_hex(16)), dict(nonce=secrets.token_hex(16)),
                      dict(deletion_id="x"), dict(protocol=True), dict(protocol=1.0), dict(protocol=2),
                      dict(code="uninstall_completed"), dict(issued_at=float(now)), dict(extra=1),
                      dict(expires_at=float(now + 300)), dict(expires_at=now + 301)):
            with self.subTest(field=list(wrong)):
                self.assertFalse(valid(dict(fields, **wrong)))
        good = dict(fields, proof=sign(key, fields))
        for status in (200, 401, 403, 404, 409, 500):
            self.assertFalse(binding.verify(status, good, nonce, now=now))


class _AutoUninstallFixture:
    def setUp(self):
        self.root = fixtures.isolated(self, lan="on", reset_overview=True).resolve()
        self.clock = fixtures.Clock().install(self)
        self.enterContext(mock.patch.dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root),
                                         LABMON_AGENT_TOKEN="", LABMON_AGENT_AUTO_UPDATE="0"))
        self.enterContext(mock.patch.object(serve, "log"))
        self.enterContext(mock.patch.object(serve.Handler, "connection", create=True))
        self.enterContext(mock.patch.object(AG, "_bundle_sha", return_value=None))
        self.enterContext(mock.patch.object(LA, "_log"))
        self.enterContext(mock.patch.object(sys, "stdout", io.StringIO()))
        self.enterContext(mock.patch.object(LA, "_run_child", return_value=subprocess.CompletedProcess([], 0, "", "")))
        self.enterContext(mock.patch.object(LA, "_ensure_linux_linger"))
        self.enterContext(mock.patch.object(LA.os, "getuid", return_value=501, create=True))
        self.enterContext(mock.patch.object(LA.urllib.request, "build_opener", return_value=SimpleNamespace(open=self.open)))
        LS.decide({}, [])
        fixtures.make_token("member", "user", ("read", "project"))
        self.who = U.Ident("member", "user", frozenset({"read", "project"}), "token", None)
        self.token = EH.add_external(dict(id=HID, transport="agent", data_root=str(self.root / "data")), self.who)["agent_token"]
        self.ident = AG.auth({"Authorization": "Bearer " + self.token})
        self.gen = C.user_hosts()[0]["host_gen"]
        self.iid = secrets.token_hex(16)
        self.input = self.root / "delivery"
        self.url = "https://board.invalid"
        self.requests = []
        self.drop = False

    def install(self, platform="manual", bound=True):
        self.enterContext(mock.patch.object(LA, "sys", SimpleNamespace(**dict(vars(sys), platform=platform))))
        args = ["install", "--url", self.url, "--host", HID, "--data-root", str(self.root / "data")]
        args.extend(["--worker-home", str(self.root / "home")])
        if bound:
            self.key = AG.provision_revocation(self.ident, self.gen, self.iid)
            self.input.write_text(self.key, encoding="utf-8")
            self.input.chmod(0o600)
            args.extend(["--host-gen", self.gen, "--install-id", self.iid, "--revocation-key-file", str(self.input)])
        with mock.patch.dict(os.environ, LABMON_AGENT_TOKEN=self.token):
            self.assertEqual(LA.main(args), 0)
        self.paths = LA._owned_paths(HID)
        self.config = dict(host_id=HID, token=self.token, urls=[self.url], token_file=str(self.paths["token"]),
                           data_root=str(self.root / "data"), worker_home=str(self.root / "home"))
        self.s = LA._AgentSupervisor(self.config)
        self.s.install_id = self.s.store.install_id = self.data()["install_id"]

    def data(self):
        return LA._read_manifest(HID)

    def tomb(self):
        return AG._read_tokens(fresh=True)["deleted_hosts"][self.ident.token_hash]

    def open(self, req, timeout):
        headers = {k.lower(): v for k, v in req.header_items()}
        path = req.selector
        raw = gzip.decompress(req.data) if headers.get("content-encoding") == "gzip" else req.data
        body = json.loads(raw) if raw else {}
        self.requests.append((path, headers.get("x-labmon-agent-nonce"), body))
        if body.get("code") == "uninstall_completed":
            self.assertTrue(all(self.paths[k].exists() for k in ("token", "revocation")))
            self.assertEqual(self.data()["uninstall_state"], "service_removed")
            if self.drop:
                raise OSError
        status, hdrs, payload = fixtures.memory_request(path, None, body=req.data, headers=headers)
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "", hdrs, io.BytesIO(payload))
        response = io.BytesIO(payload)
        response.status = status
        return response

    def offline(self):
        EH.remove_external(HID, self.who)
        with (mock.patch.object(self.s, "_start") as start, mock.patch.object(self.s.store, "recover") as update):
            start.side_effect = self.s.stop.set
            self.assertEqual(self.s.run(), 78)
            start.assert_not_called()
            update.assert_not_called()


class AutoUninstallTest(_AutoUninstallFixture, MediumTest):
    def start_pipe(self):
        proc = LA._ControllerProcess.__new__(LA._ControllerProcess)
        read, write = os.pipe()
        stream = self.enterContext(os.fdopen(write, "wb"))
        proc.proc = SimpleNamespace(stdout=self.enterContext(os.fdopen(read, "rb")), poll=lambda: None)
        proc.identity = ["test", "a" * 64]
        proc.events, proc.on_deleted, proc.offer = queue.Queue(), self.s._deleted, None
        resident = LA._ResidentAgent(self.config, proc.identity, self.s.enabled, stream, self.iid)
        proc.reader = threading.Thread(target=proc._read, daemon=True)
        proc.reader.start()

        def close():
            resident.close()
            stream.close()
            proc.reader.join(2)
            self.assertFalse(proc.reader.is_alive())

        proc.close = close
        self.s.current = proc
        self.resident = resident

    def test_online_poll_wakes_and_cleans_without_updates(self):
        self.install()
        self.assertFalse(self.s.enabled)
        self.assertEqual(self.data()["host_gen"], self.gen)
        if os.name != "nt":
            self.assertEqual(self.paths["revocation"].stat().st_mode & 0o777, 0o600)
        for value in (self.key, self.token):
            self.assertNotIn(value, json.dumps(self.data()) + sys.stdout.getvalue())
        waiting = threading.Event()
        cond = AG._chan(HID).cond
        wait = cond.wait

        def barrier(timeout):
            waiting.set()
            return wait(timeout)

        def start():
            self.start_pipe()
            self.resident.command({"event": "ACTIVATE"})
            self.assertTrue(waiting.wait(4))
            self.assertTrue(EH.remove_external(HID, self.who)["uninstall_pending"])
            self.assertTrue(self.s.stop.wait(2))

        with (mock.patch.object(cond, "wait", barrier), mock.patch.object(self.s, "_start", start),
              mock.patch.object(LA, "_uninstall_service", wraps=LA._uninstall_service) as uninstall,
              mock.patch.object(LA.LabmonAgent, "_op_worker_stop") as stop, mock.patch.object(LA, "_kill_pgrp") as kill,
              mock.patch.object(LA.EphemeralAgent, "_shutdown") as shutdown):
            self.assertEqual(self.s.run(), 78)
            uninstall.assert_called_once()
            self.assertTrue(uninstall.call_args.kwargs["self_uninstall"])
            for forbidden in (stop, kill, shutdown):
                forbidden.assert_not_called()
        row = self.tomb()
        self.assertEqual(row["state"], "acknowledged")
        self.assertEqual(row["expires_at"], row["acknowledged_at"] + 7 * DAY)
        self.assertEqual(self.data()["deletion_id"], row["deletion_id"])
        self.assertEqual(self.data()["uninstall_state"], "completed")
        self.assertTrue(self.input.exists())
        self.assertFalse(any(p.exists() for p in self.paths.values()))
        nonces = [n for _, n, _ in self.requests]
        self.assertEqual(len(set(nonces)), len(nonces))
        self.assertTrue(all(LA._revocation_hex(n) for n in nonces))
        sync = next(b for path, _, b in self.requests if path.endswith("/sync"))
        self.assertEqual((sync["host_gen"], sync["install_id"], sync["revocation_protocol"]), (self.gen, self.iid, 1))
        self.assertNotIn(self.key, json.dumps(self.requests))
        self.assertEqual(self.requests[-1][2]["code"], "uninstall_completed")

    def test_probe_never_takes_commands(self):
        self.install()
        ch = AG._chan(HID)
        ch.pending.append({"op": "ping"})
        self.s._probe_deletion(self.data())
        self.assertEqual(len(ch.pending), 1)
        self.assertEqual(len(self.requests), 1)

    def test_offline_and_restart_after_completion(self):
        self.install()
        self.clock.advance(-180 * DAY + 60)
        LS.decide({}, [])
        EH.remove_external(HID, self.who)
        self.clock.advance(180 * DAY - 60)
        LS.decide({}, [])
        with mock.patch.object(self.s, "_start", side_effect=self.s.stop.set) as start:
            self.assertEqual(self.s.run(), 78)
            self.assertEqual(LA.main(["run", "--host", HID, "--url", self.url]), 78)
            start.assert_not_called()
        self.assertEqual(self.tomb()["state"], "acknowledged")
        self.assertEqual(len(self.requests), 2)

    def test_lost_confirmation_still_removes_credentials(self):
        self.install()
        self.drop = True
        self.offline()
        self.assertEqual(self.tomb()["state"], "committed")
        self.assertEqual(self.data()["uninstall_state"], "completed")
        self.assertFalse(self.paths["token"].exists() or self.paths["revocation"].exists())
        self.assertEqual(len(self.requests), 3)
        self.assertNotEqual(self.requests[1][1], self.requests[2][1])

    def test_linux_protected(self):
        self.install("linux")
        with mock.patch.object(LA, "_check_isolation", side_effect=LA._UninstallError("worker_same_cgroup")):
            self.offline()
        self.assertEqual(self.data()["uninstall_state"], "autostart_disabled")
        self.assertTrue(self.paths["service"].exists())
        self.assert_pending("worker_same_cgroup")

    def test_launchd_pending(self):
        self.install("darwin")
        self.offline()
        self.assert_pending("bootout_pending")
        with mock.patch.object(LA, "_run_child", return_value=subprocess.CompletedProcess([], 113)):
            self.assertEqual(LA.main(["uninstall", "--host", HID]), 0)
        self.assertEqual(self.tomb()["state"], "acknowledged")

    def assert_pending(self, reason):
        self.assertEqual(self.data()["last_error_code"], reason)
        self.assertEqual(self.tomb()["state"], "committed")
        self.assertTrue(self.paths["token"].exists() and self.paths["revocation"].exists())
        self.assertEqual(self.s.run(), 78)
        self.assertEqual(len(self.requests), 1)

    def check_priority(self, phase, route):
        self.install()
        self.s.enabled = True
        self.s.owner = ("", 0, 0)
        self.s.store.recover(b"old")
        self.s._probe_deletion(self.data())
        self.start_pipe()
        self.addCleanup(self.s.current.close)
        offer = [self.url, "c" * 64, 3]
        self.s.current.offer = self.s.pending = offer
        self.s.store.save(phase, target_sha=offer[1])
        candidate = mock.Mock()
        candidate.proc.poll.return_value = None
        EH.remove_external(HID, self.who)

        def receive(*args):
            method = "GET" if route == "bundle" else "POST"
            code, _ = self.resident.http.request(method, "/api/agent/" + route, None if method == "GET" else {})
            self.assertEqual(code, 410)
            self.assertTrue(self.s.stop.wait(2))
            raise LA._Deferred

        with (mock.patch.object(self.s, "_resume") as resume, mock.patch.object(self.s, "_launch") as launch,
              mock.patch.object(self.s.store, "rollback") as rollback, mock.patch.object(self.s.store, "commit") as commit):
            if phase == "draining":
                candidate.expect.return_value = {"revocation_protocol": 1}
                self.s.current.send = mock.Mock()
                self.s.current.expect = receive
                with self.assertRaises(LA._Deferred):
                    self.s._handoff(candidate, offer)
            elif phase == "probation":
                candidate.proc.poll.side_effect = receive
                with self.assertRaises(LA._Deferred):
                    self.s._health(candidate, LA.time.monotonic())
            else:
                candidate.close.side_effect = lambda: self.receive_during_rollback(receive)
            self.s._restore(candidate, offer[1], "startup")
            candidate.close.assert_called_once()
            for blocked in (resume, launch, rollback, commit):
                blocked.assert_not_called()
            self.s._tick()
            self.assertIsNone(self.s.pending)
        self.resident.output.close()
        self.s.current.reader.join(2)
        self.assertEqual(self.data()["uninstall_state"], "uninstalling")
        with self.assertRaises(LA._UninstallError):
            self.s.store.save("committed")
        self.assertEqual(self.s.run(), 78)
        self.assertEqual(self.data()["uninstall_state"], "completed")

    def receive_during_rollback(self, receive):
        with self.assertRaises(LA._Deferred):
            receive()

    def test_draining_sync(self):
        self.check_priority("draining", "sync")

    def test_probation_bundle(self):
        self.check_priority("probation", "bundle")

    def test_rollback_ack(self):
        self.check_priority("preparing", "ack")

    def test_receipt_while_reading_rollback_backup(self):
        self.install()
        self.s._probe_deletion(self.data())
        store = self.s.store
        store.recover(b"old")
        with LA._staged(store.path, lambda stream: stream.write(b"new")) as tmp:
            store.publish(tmp, hashlib.sha256(b"new").hexdigest(), 3, "test")
        self.s.owner = ("", 0, 0)
        self.start_pipe()
        self.addCleanup(self.s.current.close)
        EH.remove_external(HID, self.who)
        original = LA._verified_bytes

        def verify(path, sha):
            data = original(path, sha)
            if path == store.backup:
                self.resident.http.request("POST", "/api/agent/ack", {})
                self.assertTrue(self.s.stop.wait(2))
            return data

        with mock.patch.object(LA, "_verified_bytes", verify), mock.patch.object(self.s, "_resume") as resume:
            self.s._restore(None, store.state["target_sha"], "startup")
            resume.assert_not_called()
        self.assertEqual(store.path.read_bytes(), b"new")
        self.assertTrue(store.cancelled)
        self.resident.output.close()
        self.s.current.reader.join(2)
        self.assertEqual(self.data()["uninstall_state"], "uninstalling")

    def test_resume_before_credentials_cleanup(self):
        self.install()
        EH.remove_external(HID, self.who)
        with mock.patch.object(LA, "_finish_credentials", side_effect=InterruptedError):
            self.assertEqual(self.s.run(), 78)
        self.assertEqual(self.data()["uninstall_state"], "service_removed")
        self.assertEqual(self.tomb()["state"], "committed")
        self.assertEqual(LA.main(["uninstall", "--host", HID]), 0)
        self.assertEqual(self.tomb()["state"], "acknowledged")
        self.assertFalse(self.paths["revocation"].exists())

    def test_invalid_or_incomplete_binding(self):
        self.input.write_text("invalid", encoding="utf-8")
        self.input.chmod(0o600)
        args = ["install", "--url", self.url, "--host", HID, "--host-gen", self.gen, "--install-id", self.iid]
        with mock.patch.dict(os.environ, LABMON_AGENT_TOKEN=self.token):
            with self.assertRaises(ValueError):
                LA.main(args)
            args.extend(["--revocation-key-file", str(self.input)])
            with self.assertRaises(ValueError):
                LA.main(args)
            if os.name != "nt":
                self.input.chmod(0o644)
                with self.assertRaises(LA._UninstallError):
                    LA.main(args)
        self.assertIsNone(self.data())

    def test_windows_acl_before_secret_write(self):
        secured = []

        def secure(path):
            secured.append((path, os.stat(path).st_size))

        with (mock.patch.object(LA, "_secure_win_file", secure),
              mock.patch.object(LA, "_service_identity", return_value=("manual", ""))):
            self.install("win32")
            self.assertEqual(len(secured), 2)
            self.assertEqual(secured[0][1], 0)
            self.assertEqual(secured[1][0], str(self.paths["token"]))
            self.offline()
            self.assertFalse(self.paths["revocation"].exists())

    def test_old_install_and_ephemeral_send_no_challenge(self):
        self.install(bound=False)
        self.s._probe_deletion(self.data())
        self.assertFalse(self.requests)
        agent = LA._ResidentAgent(self.config, ["test", ""], False, io.BytesIO(), self.s.install_id)
        eph = LA.EphemeralAgent([self.url], "test", HID, "", agent_token=self.token, worker_home=str(self.root))
        self.assertFalse(agent._extra_sync_fields())
        EH.remove_external(HID, self.who)
        for client in (agent.http, eph.http):
            self.assertEqual(client.request("GET", "/api/agent/poll")[0], 401)
        self.assertEqual([n for _, n, _ in self.requests], [None, None])
        self.assertEqual(self.data()["uninstall_state"], "active")

    def test_rotation_reloads_ordinary_sync(self):
        self.install()
        agent = LA._ResidentAgent(self.config, ["test", ""], False, io.BytesIO(), self.iid)
        token = EH.token_external(HID, self.who, rotate=True)["agent_token"]
        self.paths["token"].write_text(token, encoding="utf-8")
        with mock.patch.object(LA.LabmonAgent, "_collect_meta", return_value={}):
            self.assertEqual(agent.sync_once(), (True, 200))
        self.assertFalse(agent._extra_sync_fields())
        self.assertNotIn("install_id", self.requests[-1][2])
        self.assertIsNone(self.requests[-1][1])
        self.assertFalse(agent._stop.is_set())

    def assert_continues(self):
        with (mock.patch.object(self.s, "_start", side_effect=self.s.stop.set) as start,
              mock.patch.object(LA, "_uninstall_service") as uninstall):
            self.assertEqual(self.s.run(), 0)
            start.assert_called_once()
            uninstall.assert_not_called()
        self.assertEqual(self.data()["uninstall_state"], "active")

    def test_precise_revoke(self):
        self.install()
        self.assertTrue(AG.revoke_token(HID, token_hash=self.ident.token_hash))
        self.assert_continues()

    def test_expired_tomb(self):
        self.install()
        EH.remove_external(HID, self.who)
        self.clock.advance(180 * DAY + 1)
        LS.decide({}, [])
        self.assert_continues()
        self.assertEqual(self.tomb()["state"], "committed")

    def test_missing_key(self):
        self.install()
        self.paths["revocation"].unlink()
        EH.remove_external(HID, self.who)
        self.assert_continues()
        self.assertFalse(self.requests)

    def test_standby(self):
        self.install()
        EH.remove_external(HID, self.who)
        LS.set_marker(False, "测试")
        self.assert_continues()

    def test_bad_http_responses(self):
        self.install()
        EH.remove_external(HID, self.who)
        client = self.s.http
        deleted = mock.Mock()
        opener = client._opener
        LA._RevocationTransport(client, LA._load_binding(self.data()), deleted)
        original = opener.open
        replay = None

        def exchange(req, timeout):
            nonlocal replay
            with self.assertRaises(urllib.error.HTTPError) as caught:
                original(req, timeout)
            with caught.exception as err:
                fields = json.loads(err.read())
            if replay is None:
                replay = fields
            payload = transform(fields)
            raise urllib.error.HTTPError(req.full_url, status, "", {}, io.BytesIO(json.dumps(payload).encode("utf-8")))

        opener.open = exchange
        for status, transform in ((410, lambda d: {}), (410, lambda d: replay),
                                  (410, lambda d: dict(d, proof=secrets.token_hex(32))),
                                  (401, lambda d: d), (403, lambda d: d), (404, lambda d: d),
                                  (409, lambda d: {"standby": True})):
            self.assertEqual(client.request("GET", "/api/agent/poll")[0], status)
        for error in (OSError(), ssl.SSLError()):
            opener.open = mock.Mock(side_effect=error)
            with self.assertRaises(OSError):
                client.request("GET", "/api/agent/poll")
        deleted.assert_not_called()
        self.assertEqual(self.data()["uninstall_state"], "active")


class RuntimeTest(MediumTest):
    # 首次打包需对整棵 worker 源码做 AST 和 tokenize 两轮处理。
    TEST_DEADLINE_S = 45

    def test_no_revocation_in_zipapp(self):
        raw = workerctl.worker_zipapp_bytes()
        self.assertLessEqual(len(raw), workerctl.WORKER_ZIPAPP_MAX_BYTES)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            runtime = z.read("_ephemeral_runtime.py")
        for symbol in (b"_Revocation", b"HOST_DELETED", b"uninstall_completed", b"_install_binding",
                       b"revocation_protocol", b"_revocation_proof", b"X-Labmon-Agent-Nonce"):
            self.assertNotIn(symbol, runtime)
