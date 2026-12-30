"""通过匿名管道交接真实控制进程，网络仅使用离线合成响应。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
from email.message import Message
from pathlib import Path
from unittest import mock

from labmon import labmon_agent as LA
from tests import fixtures
from tests.sizes import LargeTest, MediumTest, SmallTest
from tests.test_colab_worker import _wait_until
from tests.test_agent_auto_uninstall_e2e import HID, _AutoUninstallFixture


def config(root):
    return dict(host_id="host-a", urls=["https://example.com"], token="lma_test_only", token_file=None,
                worker_home=str(root / "home"), data_root=str(root), ca_path=None, tls_server_name=None)


# 将离线入口直接装进测试源码，生产客户端没有跳过 TLS 或摘要验证的开关。
_OFFLINE = b"""
def _reply(self, method, path, body=None, **kwargs):
    assert path == '/api/agent/sync'
    self._tl.base = self.urls[0]
    target = json.loads((Path.home() / 'target').read_text())
    return 200, dict(agent_sha=target[0], agent_size=target[1], agent_update_protocol=1)
_HttpClient.request = _reply
_ResidentAgent._poll_loop = lambda self: self._poll_stop.wait()
def _source_request(http, base, sha, size, stream=None):
    assert stream is None and base == http.urls[0]
"""


class _WorkerFixture:
    def worker(self, host="host-a"):
        env = fixtures.worker_env(self.root)
        env.update(LABMON_DATA_ROOT=str(self.root), LABMON_NO_KA="1")
        home = self.root / "home"
        fixtures.copy_worker(home)
        worker = subprocess.Popen([sys.executable, str(home / "labmon_worker.py"), "run", "--host", host,
                                   "--standalone"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        self.addCleanup(self.finish, worker)
        pid = home / "hosts" / host / "worker.pid"
        self.assertTrue(_wait_until(lambda: pid.is_file() and pid.read_text(encoding="utf-8").strip() == str(worker.pid)))
        return worker, pid

    @staticmethod
    def finish(proc):
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=10)


class AutoUninstallProcessTest(_WorkerFixture, _AutoUninstallFixture, LargeTest):
    def test_real_worker_and_experiment_survive_deletion(self):
        worker, pid = self.worker(HID)
        job = subprocess.Popen([sys.executable, "-I", "-u", "-c",
                                "import os, sys\nfor line in sys.stdin: print(os.getpid(), line.strip())"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")
        self.addCleanup(job.stdout.close)
        self.addCleanup(job.stdin.close)
        self.addCleanup(self.finish, job)
        self.install()
        before = pid.read_bytes(), pid.stat().st_mtime_ns
        for step in ("before", "after"):
            self.assertIsNone(worker.poll())
            self.assertIsNone(job.poll())
            print(step, file=job.stdin, flush=True)
            self.assertEqual(job.stdout.readline().strip(), f"{job.pid} {step}")
            if step == "before":
                self.offline()
        self.assertEqual(self.tomb()["state"], "acknowledged")
        self.assertEqual((pid.read_bytes(), pid.stat().st_mtime_ns), before)


class HandoffTest(_WorkerFixture, LargeTest):
    def setUp(self):
        self.root = fixtures.isolated(self, lan="on")
        self.enterContext(mock.patch.dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root),
                                          LABMON_AGENT_AUTO_UPDATE="1"))
        self.old = LA._installed_source() + _OFFLINE
        self.enterContext(mock.patch.object(LA, "_installed_source", return_value=self.old))
        self.s = LA._AgentSupervisor(config(self.root))
        self.s.owner = self.enterContext(LA._instance("host-a", self.s.worker_home))
        self.addCleanup(self.close)

    def close(self):
        if self.s.current:
            self.s.current.close()

    def start(self, suffix=b"\n# 2\n"):
        self.new = self.old + suffix
        self.sha = hashlib.sha256(self.new).hexdigest()
        (self.root / "target").write_text(json.dumps([self.sha, len(self.new)]))
        self.s._start()
        self.assertTrue(self.s.enabled)
        self.s.current.expect("ACTIVE", 5, self.s._stopping)
        self.assertTrue(_wait_until(lambda: self.s.current.offer, timeout=3))
        self.s.http._opener.open = self.respond
        return self.s.current

    def respond(self, req, timeout):
        self.assertEqual(req.full_url, "https://example.com/api/agent/source")
        resp = io.BytesIO(self.new if req.method == "GET" else b"")
        resp.status = 200
        resp.headers = Message()
        resp.headers["Content-Length"] = str(len(self.new))
        resp.headers["X-Labmon-Agent-SHA256"] = self.sha
        return resp

    def test_standalone_run_and_stop(self):
        src = Path(LA.__file__).read_bytes()
        entry = b'if __name__ == "__main__":'
        script = self.root / "labmon_agent.py"
        head, tail = src.rsplit(entry, 1)
        script.write_bytes(head + _OFFLINE + b"\n" + entry + tail)
        (self.root / "target").write_text(json.dumps(["b" * 64, 123]))
        env = dict(os.environ, LABMON_AGENT_TOKEN="lma_test", LABMON_AGENT_AUTO_UPDATE="0")
        cmd = [sys.executable, "-I", "-B", str(script), "run", "--host", "host-b",
               "--url", "https://example.com", "--data-root", str(self.root)]
        proc = subprocess.Popen(cmd, env=env, stderr=subprocess.PIPE)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(self.finish, proc)
        pid = LA._pid_file_path("host-b")
        ledger = LA._UpdateStore("host-b").ledger
        self.assertTrue(_wait_until(lambda: proc.poll() is not None or ledger.exists()))
        self.assertEqual(LA._read_pid_file(pid), proc.pid)
        stop = Path(LA._stop_file_path("host-b"))
        stop.write_text(str(proc.pid))
        self.assertEqual(proc.wait(timeout=10), 0, proc.stderr.read())
        self.assertFalse(stop.exists())
        self.assertFalse(Path(pid).exists())
        self.assertEqual(ledger.parent.joinpath("agent-host-b.update.json"), ledger)
        self.assertEqual(json.loads(ledger.read_text())["active_sha"], hashlib.sha256(script.read_bytes()).hexdigest())

    def test_worker_and_experiment_survive(self):
        worker, pid = self.worker()
        job = subprocess.Popen([sys.executable, "-I", "-u", "-c",
                                "import sys,os\nfor line in sys.stdin: print(os.getpid(),line.strip())"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(job.stdout.close)
        self.addCleanup(job.stdin.close)
        self.addCleanup(self.finish, job)
        old = self.start()
        launcher = Path(LA._pid_file_path("host-a"))
        before = launcher.read_bytes(), pid.read_bytes(), pid.stat().st_mtime_ns
        for step in ("before", "after"):
            print(step, file=job.stdin, flush=True)
            self.assertEqual(job.stdout.readline().strip(), f"{job.pid} {step}")
            if step == "before":
                with mock.patch.object(LA, "_HEALTH_SECONDS", 0):
                    self.s._update(old.offer)
        self.assertIsNot(old, self.s.current)
        self.assertEqual(old.proc.returncode, 0)
        self.assertEqual(self.s.store.state["active_sha"], self.sha)
        self.assertEqual(self.s.store.backup.read_bytes(), self.old)
        self.assertEqual(self.s.store.path.read_bytes(), self.new)
        self.assertEqual((launcher.read_bytes(), pid.read_bytes(), pid.stat().st_mtime_ns), before)
        self.assertIsNone(worker.poll())
        self.assertIsNone(job.poll())
        ledger = self.s.store.ledger.read_text()
        for secret in ("lma_test_only", "example.com"):
            self.assertNotIn(secret, ledger)
            self.assertNotIn(secret, str(self.s.current.proc.args))
        with mock.patch.object(self.s, "_update") as update:
            self.s._tick()
            update.assert_not_called()

    def test_crash_after_activation_and_manual_stop(self):
        marker = self.root / "home/hosts/host-a/stopped"
        marker.parent.mkdir(parents=True)
        marker.write_bytes(b"manual")
        old = self.start(b"\n_ResidentAgent._loop = lambda self: os._exit(5)\n")
        self.s._update(old.offer)
        self.assertIs(self.s.current, old)
        self.assertIsNone(old.proc.poll())
        self.assertEqual(self.s.store.path.read_bytes(), self.old)
        self.assertEqual(self.s.store.state["failures"][self.sha]["kind"], "startup")
        self.assertEqual(marker.read_bytes(), b"manual")
        old.send("HEALTH")
        old.expect("HEALTHY", 5, self.s._stopping)

    def test_eof_releases_business_lock(self):
        old = self.start()
        lock = str(Path(LA._agent_state_dir()) / "agent-host-a.control.lock")
        with self.assertRaises(OSError), LA._FileLock(lock, nonblocking=True):
            self.fail("活动控制进程未持锁")
        old.proc.stdin.close()
        self.assertEqual(old.proc.wait(timeout=5), 0)
        with LA._FileLock(lock, nonblocking=True):
            old.reader.join(timeout=5)
            self.assertFalse(old.reader.is_alive())
        old.proc.stdout.close()
        self.s.current = None

    def test_lease_lost_during_handoff(self):
        old = self.start()
        original = LA._source_request
        heads = []

        def recheck(http, base, sha, size, stream=None):
            if stream is None:
                heads.append(base)
                if len(heads) == 2:
                    raise LA._Deferred
            return original(http, base, sha, size, stream)

        with mock.patch.object(LA, "_source_request", side_effect=recheck):
            self.s._update(old.offer)
        self.assertEqual(len(heads), 2)
        self.assertIs(self.s.current, old)
        self.assertEqual(self.s.store.state["failures"], {})
        self.assertEqual(self.s.store.path.read_bytes(), self.old)

    def test_drain_timeout_resumes_old(self):
        old = self.start()
        with mock.patch.object(old, "expect", side_effect=TimeoutError):
            self.s._update(old.offer)
        self.assertIs(self.s.current, old)
        self.assertEqual(self.s.store.state["failures"], {})
        self.assertEqual(self.s.store.path.read_bytes(), self.old)
        self.assertIsNone(old.proc.poll())

    def test_disabled_startup_recovers_and_preserves_ledger(self):
        self.s.enabled = False
        old = self.s.store.recover(self.old)
        self.s.store.fail("b" * 64, "update")
        before = self.s.store.ledger.read_bytes()
        (self.root / "target").write_text(json.dumps(["b" * 64, 123]))
        self.s._start()
        self.s.current.expect("ACTIVE", 5, self.s._stopping)
        self.assertTrue(_wait_until(lambda: self.s.current.state))
        self.assertEqual(self.s.source, old)
        self.assertIsNone(self.s.current.offer)
        self.s._tick()
        self.assertEqual(self.s.store.ledger.read_bytes(), before)

    def test_eof_before_activation(self):
        proc = LA._ControllerProcess(self.old, LA.__file__, "test", self.s.config, True)
        proc.expect("READY", 5, self.s._stopping)
        proc.proc.stdin.close()
        self.assertEqual(proc.proc.wait(timeout=5), 0)
        proc.reader.join(timeout=5)
        proc.proc.stdout.close()
        self.assertIsNone(proc.state)

    def test_failed_ready_and_early_stop(self):
        old = self.start(b"\ndef _run_agent_controller(source): return 1\n")
        self.s._update(old.offer)
        self.assertEqual(self.s.store.path.read_bytes(), self.old)
        self.assertIsNone(old.proc.poll())
        self.assertFalse(self.s.store.allowed(self.sha))
        self.assertEqual(self.s.store.state["failures"][self.sha]["count"], 1)

    def test_stop_during_probation(self):
        old = self.start()

        def stop(*args):
            Path(self.s.owner[0]).write_text(json.dumps({"pid": os.getpid(), "t": self.s.owner[2]}))
        with mock.patch.object(self.s, "_health", side_effect=stop):
            self.s._update(old.offer)
        self.assertTrue(self.s.stop.is_set())
        self.assertEqual(self.s.store.state["failures"], {})
        self.assertEqual(self.s.store.path.read_bytes(), self.old)
        self.assertIs(self.s.current, old)


class FirstControllerTest(LargeTest):
    def test_first_controller_matches_published_source(self):
        from labmon import probe_source

        self.root = fixtures.isolated(self, lan="on")
        self.enterContext(mock.patch.dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root)))
        expected = probe_source.standalone("labmon_agent.py").encode("utf-8")
        self.assertIn(b"class Sampler", expected)
        self.assertEqual(LA._installed_source(), expected)
        with mock.patch.object(LA, "__package__", ""):
            self.assertEqual(LA._installed_source(), expected)
        store = LA._UpdateStore("host-a")
        source = store.recover(LA._installed_source())
        self.assertEqual(store.path.read_bytes(), expected)
        sha = hashlib.sha256(expected).hexdigest()
        self.assertEqual(store.state["active_sha"], sha)
        proc = LA._ControllerProcess(source, store.path, "test", config(self.root), True)
        self.addCleanup(proc.close)
        proc.expect("READY", 10, lambda: False)
        agent = LA._ResidentAgent(config(self.root), proc.identity, True, io.BytesIO())
        with mock.patch.object(LA.LabmonAgent, "_collect_meta", return_value={}):
            self.assertEqual(agent._collect_meta()["agent_sha"], sha)


class DrainTest(MediumTest):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root)))
        self.output = io.BytesIO()
        self.agent = LA._ResidentAgent(config(self.root), ["test", "a" * 64], True, self.output)

    def test_poll_command_ack_before_quiesced(self):
        ag = self.agent
        entered, release, ack, finished = (threading.Event() for _ in range(4))
        calls = []

        def request(method, path, **kw):
            if path.startswith("/api/agent/poll"):
                entered.set()
                release.wait(5)
                return 200, {"commands": [{"cmd_id": "one", "op": "ping"}]}
            self.assertEqual(path, "/api/agent/ack")
            calls.append(kw["body"]["cmd_id"])
            ack.set()
            finished.wait(5)
            return 200, {}

        ag.http.request = request
        ag.normal = True
        ag.sync_once = lambda: (True, 200)
        ag.execute_op = lambda *args: {"ok": True}
        ag.command({"event": "ACTIVATE"})
        try:
            self.assertTrue(entered.wait(5))
            ag.command({"event": "DRAIN", "identity": ["tx", "b" * 64]})
            release.set()
            self.assertTrue(ack.wait(5))
            self.assertNotIn(b"QUIESCED", self.output.getvalue())
            finished.set()
            self.assertTrue(_wait_until(lambda: b"QUIESCED" in self.output.getvalue()))
            self.assertEqual(calls, ["one"])
        finally:
            release.set()
            finished.set()
            ag.close()

    def test_restore_directory_cursor_and_reset_baselines(self):
        ag = self.agent
        home = self.root / "changed"
        ag._apply_host_cfg(dict(data_root=str(self.root), worker_home=str(home)))
        path = Path(ag._host_dir()) / "events.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"{}\n{}\n")
        ag.cursors = {"events": ag._completion_cursor("events", 3)}
        ag._first_sync = False
        ag._ack_url = "https://example.com"
        snapshot = ag._snapshot()
        ag._restore(snapshot)
        self.assertIsNone(ag._ack_url)
        self.assertEqual(ag._ev_offset, 3)
        path.rename(path.with_suffix(".old"))
        path.write_bytes(b"{}\n{}\n")
        ag._restore(snapshot)
        self.assertEqual(ag._ev_offset, 0)


class PlatformTest(SmallTest):
    def test_health_window_and_process_exit(self):
        s = LA._AgentSupervisor(config(Path("test")))
        s._stopping = lambda: False
        candidate = mock.Mock()
        candidate.proc.poll.return_value = None
        elapsed = [0.0]

        def wait(delay):
            elapsed[0] += delay

        s.stop.wait = wait
        s._health(candidate, 0, clock=lambda: elapsed[0])
        self.assertEqual(elapsed, [20.0])
        candidate.send.assert_called_once_with("HEALTH")
        candidate.proc.poll.return_value = 1
        with self.assertRaises(LA._BadSource):
            s._health(candidate, 0, clock=lambda: 0)

    def test_windows_elevated_home(self):
        with mock.patch.object(LA.os, "name", "nt"), mock.patch.object(LA, "_win_elevated", return_value=True):
            with self.assertRaises(PermissionError):
                LA._check_update_dir(None)

    def test_windows_command(self):
        with mock.patch.object(LA.os, "name", "nt"), mock.patch.object(LA, "_is_in_dist_versions", return_value=True), \
                mock.patch.object(LA, "_win_service_python", return_value="pythonw.exe") as service, \
                mock.patch.object(LA, "_prefer_console_python", return_value="python.exe") as console:
            command = LA._controller_command("pass", "test")
            self.assertEqual(command, ["python.exe", "-I", "-B", "-c", "pass", "test"])
            self.assertTrue(LA._no_window_kwargs()["creationflags"])
            service.assert_called_once_with(True)
            console.assert_called_once_with("pythonw.exe")
