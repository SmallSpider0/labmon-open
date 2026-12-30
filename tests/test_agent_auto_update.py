"""常驻 Agent 的发布、校验、崩溃恢复与限频。"""
from __future__ import annotations

import hashlib
import io
import os
import subprocess
import tempfile
import urllib.error
from email.message import Message
from pathlib import Path
from unittest import mock

from labmon import agent as AG, config, deploy, labmon_agent as LA, workerctl
from tests import fixtures
from tests.sizes import LargeTest, SmallTest


def digest(data):
    return hashlib.sha256(data).hexdigest()


class SourceTest(LargeTest):
    def setUp(self):
        root = fixtures.isolated(self, lan="on", primary=True)
        host = config.host_defaults(dict(id="host-a", transport="agent", data_root=str(root)))
        self.enterContext(mock.patch.object(AG, "active_hosts", return_value=[host]))
        self.token = AG.issue_token("host-a", "test")[0]
        self.enterContext(mock.patch.object(AG, "_SOURCE_CACHE", None))
        self.enterContext(mock.patch.dict(deploy.RUNNING, commit="a" * 40))
        self.enterContext(mock.patch.object(deploy, "_ancestor", return_value=True))
        self.read = self.enterContext(mock.patch.object(workerctl, "committed", side_effect=self.source))
        self.headers = {"X-Labmon-Agent-Update": "1", "Accept-Encoding": "gzip"}

    @staticmethod
    def source(name, *, commit):
        return {"labmon_agent.py": "_amd = None  # 单文件注入点\n" + "# 合成\n" * 300,
                "worker/amd.py": "value = 1"}[name]

    def request(self, **kw):
        return fixtures.memory_request("/api/agent/source", self.token, headers=self.headers, **kw)

    def test_same_install_and_update_bytes(self):
        with mock.patch.object(AG.LS, "recent_primary", return_value=True):
            st, headers, data = self.request()
            self.assertEqual(st, 200)
            self.assertEqual(headers["X-Labmon-Agent-SHA256"], digest(data))
            self.assertEqual(headers["Content-Length"], str(len(data)))
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertNotIn("Content-Encoding", headers)
            self.assertIn(b"value = 1", data)
            self.assertEqual(self.request(method="HEAD")[2], b"")
            self.assertEqual(self.request(entry="public")[2], data)
            code, _, script = fixtures.memory_request("/api/client/agent.py", fixtures.make_token())
            self.assertEqual((code, script), (200, data))
            self.assertEqual(self.read.call_count, 2)
            for call in self.read.call_args_list:
                self.assertEqual(call.kwargs, {"commit": "a" * 40})
            self.headers["X-Labmon-Agent-SHA256"] = "b" * 64
            self.assertEqual(self.request()[0], 412)

    def test_lease_identity_and_query(self):
        for primary, recent in ((False, True), (True, False)):
            with mock.patch.object(AG.LS, "primary", return_value=primary), \
                    mock.patch.object(AG.LS, "recent_primary", return_value=recent):
                self.assertEqual(self.request()[0], 409)
                self.assertEqual(fixtures.memory_request("/api/client/agent.py", fixtures.make_token())[0], 409)
        self.assertEqual(fixtures.memory_request("/api/agent/source?path=x", self.token, headers=self.headers)[0], 400)
        self.assertEqual(fixtures.memory_request("/api/agent/source", self.token)[0], 400)
        with mock.patch.object(AG, "auth", return_value=AG.AgentIdent("host-a", "test", "test", ephemeral=True)):
            self.assertEqual(self.request()[0], 403)
        self.read.assert_not_called()

    def test_reject_non_agent_and_unpublished_source(self):
        for token in (None, fixtures.make_token(), "lma_test_invalid"):
            self.assertEqual(fixtures.memory_request("/api/agent/source", token, headers=self.headers)[0], 401)
        with mock.patch.object(deploy, "_ancestor", return_value=False):
            with self.assertRaises(config.ConfigError):
                AG.agent_source()
        self.read.assert_not_called()
        self.read.side_effect = lambda *a, **kw: "x" * (LA.AGENT_SOURCE_MAX_BYTES + 1)
        with self.assertRaises(config.ConfigError):
            AG.agent_source()

    def test_changed_or_unavailable_commit(self):
        def changed(name, *, commit):
            deploy.RUNNING["commit"] = "b" * 40
            return self.source(name, commit=commit)
        self.read.side_effect = changed
        with self.assertRaises(config.ConfigError):
            AG.agent_source()
        self.assertEqual([c.kwargs["commit"] for c in self.read.call_args_list], ["a" * 40] * 2)
        self.read.side_effect = OSError
        with mock.patch.object(AG.LS, "recent_primary", return_value=True):
            self.assertEqual(self.request()[0], 503)
        for bad in (None, "main", "abc"):
            deploy.RUNNING["commit"] = bad
            with self.assertRaises(config.ConfigError):
                AG.agent_source()

    def test_independent_of_worker_upgrade(self):
        who = AG.auth({"Authorization": "Bearer " + self.token})
        AG.record_bundle_426(who)
        meta = dict(agent_update_protocol=1, agent_update_enabled=True, agent_sha="f" * 64)
        with mock.patch.object(AG.LS, "recent_primary", return_value=True):
            for invalid in ({}, dict(meta, agent_update_enabled=False), dict(meta, agent_update_protocol=True),
                            dict(meta, agent_sha="f" * 65)):
                result = AG.sync("host-a", {"meta": invalid}, token_hash=who.token_hash)[0]
                self.assertNotIn("agent_sha", result)
            self.read.assert_not_called()
            result = AG.sync("host-a", {"meta": meta}, token_hash=who.token_hash)[0]
            self.assertNotIn("worker_bundle_sha", result)
            data, sha = AG.agent_source()
            self.assertEqual((result["agent_sha"], result["agent_size"]), (sha, len(data)))
            self.assertTrue(AG.host_runtime_view("host-a")["upgrade_required"])


class DownloadTest(SmallTest):
    def response(self, data, size, sha):
        response = io.BytesIO(data)
        response.status = 200
        response.headers = Message()
        response.headers["Content-Length"] = str(size)
        response.headers["X-Labmon-Agent-SHA256"] = sha
        return response

    def test_strict_bytes_and_headers(self):
        data = b"a" * 70000
        sha = digest(data)
        for body, size, header in ((data[:-1], len(data), sha), (data + b"x", len(data), sha),
                                    (data, 1, sha), (data, len(data), "b" * 64), (b"b" * len(data), len(data), sha)):
            with self.assertRaises(ValueError):
                LA._verify_response(self.response(body, size, header), sha, len(data), io.BytesIO())
        resp = self.response(data, len(data), sha)
        resp.headers["Content-Encoding"] = "gzip"
        with self.assertRaises(ValueError):
            LA._verify_response(resp, sha, len(data), io.BytesIO())
        self.assertEqual(resp.tell(), 0)

    def test_no_http_redirect_or_invalid_target(self):
        base = "https://example.com"
        http = LA._HttpClient([base, "http://example.com"], "lma_test")
        with mock.patch.object(http._opener, "open") as op:
            for url, sha, size in ((http.urls[1], "a" * 64, 1), (base, "a" * 63, 1),
                                   (base, "a" * 64, 1048577), ("https://other.example.com", "a" * 64, 1)):
                with self.assertRaises(ValueError):
                    LA._source_request(http, url, sha, size)
            op.assert_not_called()
        self.assertIsNone(LA._NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.example.com"))

    def test_token_rotation(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "auth"
            path.write_text("lma_test_new")
            http = LA._HttpClient(["https://example.com"], "lma_test", token_file=str(path))
            data = b"pass"
            denied = urllib.error.HTTPError(http.urls[0], 401, "", Message(), None)
            stream = io.BytesIO()
            with mock.patch.object(http._opener, "open", side_effect=[denied, self.response(data, 4, digest(data))]) as op:
                LA._source_request(http, http.urls[0], digest(data), 4, stream)
            self.assertEqual(stream.getvalue(), data)
            self.assertEqual(op.call_args.args[0].get_header("Authorization"), "Bearer lma_test_new")


class StoreTest(SmallTest):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, HOME=self.root, USERPROFILE=self.root))
        self.store = LA._UpdateStore("host-a")
        self.old, self.new = b"old", b"new"
        self.sha = digest(self.new)
        self.store.recover(self.old)

    def publish(self):
        with LA._staged(self.store.path, lambda stream: stream.write(self.new)) as tmp:
            self.store.publish(tmp, self.sha, 3, "test")

    def test_recover_before_start(self):
        self.publish()
        self.assertEqual(self.store.path.read_bytes(), self.new)
        self.assertEqual(self.store.backup.read_bytes(), self.old)
        with mock.patch.dict(os.environ, LABMON_AGENT_AUTO_UPDATE="0"):
            self.assertFalse(LA._update_enabled())
            for _ in range(2):
                store = LA._UpdateStore("host-a")
                self.assertEqual(store.recover(b"other"), self.old)
                self.assertEqual(store.state["failures"][self.sha]["count"], 1)
                self.assertFalse(store.allowed(self.sha))
        self.assertEqual(LA._UpdateStore("host-b").recover(b"other"), b"other")

    def test_corrupt_backup_or_ledger(self):
        self.publish()
        self.store.backup.write_bytes(b"broken")
        with self.assertRaises(ValueError):
            self.store.recover(self.old)
        for invalid in (b"{", b"{}", b'{"schema":1}'):
            self.store.ledger.write_bytes(invalid)
            with self.assertRaises(ValueError):
                self.store.recover(self.old)

    def test_backoff_and_breaker(self):
        for index, delay in enumerate((60, 300, 1800, 7200, 0), 1):
            start = self.store.now()
            self.store.fail(self.sha, "update")
            failure = self.store.state["failures"][self.sha]
            self.assertEqual(failure["count"], index)
            self.assertFalse(self.store.allowed(self.sha))
            if delay:
                self.assertGreaterEqual(failure["retry_at"] - start, delay)
                self.assertLessEqual(failure["retry_at"] - start, delay * 1.2 + 1)
                self.store.origin += delay * 1.2 + 2
                self.assertTrue(self.store.allowed(self.sha))
        self.store.recover(self.old)
        self.assertFalse(self.store.allowed(self.sha))
        self.assertTrue(self.store.allowed("b" * 64))
        for n in range(10):
            self.store.fail(digest(bytes([n])), "update")
        self.assertEqual(len(self.store.state["failures"]), 8)
        self.assertNotIn(self.sha, self.store.state["failures"])

    def test_startup_and_global_limit(self):
        for _ in range(3):
            self.store.fail(self.sha, "startup")
        self.assertTrue(self.store.state["failures"][self.sha]["blocked"])
        self.store.save("committed", switches=[self.store.now()] * 3)
        self.store.recover(self.old)
        self.assertFalse(self.store.allowed("e" * 64))
        self.store.origin += 1801
        self.assertTrue(self.store.allowed("e" * 64))
        self.assertFalse(self.store.allowed(digest(self.old)))

    def test_backup_failure_and_windows_retry(self):
        with mock.patch.object(LA, "_publish_bytes", side_effect=OSError):
            with self.assertRaises(OSError):
                self.publish()
        self.assertEqual(self.store.path.read_bytes(), self.old)
        error = PermissionError()
        error.winerror = 32
        with mock.patch.object(LA, "_atomic_replace", side_effect=[error, None]) as replace:
            LA._replace_source("tmp", self.store.path, wait=lambda delay: None)
            self.assertEqual(replace.call_count, 2)
        with mock.patch.object(LA, "_atomic_replace", side_effect=error) as replace:
            with self.assertRaises(OSError):
                LA._replace_source("tmp", self.store.path, wait=lambda delay: None)
            self.assertEqual(replace.call_count, 5)

    def test_reject_link_and_double_lock(self):
        with LA._instance("host-a", None):
            pid = Path(LA._pid_file_path("host-a"))
            before = pid.read_bytes()
            with self.assertRaises(OSError), LA._instance("host-a", None):
                self.fail("重复实例取得了锁")
            self.assertEqual(pid.read_bytes(), before)
        if os.name != "nt":
            path = self.store.path
            path.unlink()
            path.symlink_to(self.store.ledger)
            with self.assertRaises(PermissionError):
                self.store.recover(self.old)


class SelfCheckTest(LargeTest):
    def test_check_tmp_without_import_cache(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "candidate.tmp"
            path.write_bytes(LA._installed_source())
            LA._check_controller(path)
            for data in (b"!?", b"import missing_test_module", b"pass", b"raise SystemExit(0)"):
                path.write_bytes(data)
                with self.assertRaises(LA._BadSource):
                    LA._check_controller(path)
            with mock.patch.object(LA.subprocess, "run", side_effect=subprocess.TimeoutExpired("check", 10)):
                with self.assertRaises(subprocess.TimeoutExpired):
                    LA._check_controller(path)
            self.assertEqual(list(Path(td).iterdir()), [path])
