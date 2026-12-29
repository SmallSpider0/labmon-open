"""保活控制脚本超时后，调度按卡复查并恢复。"""
import json
import os
import subprocess
from pathlib import Path
from unittest import mock

from tests import fixtures
from tests.sizes import MediumTest


class KeepaliveTimeoutTest(MediumTest):
    def setUp(self):
        root = fixtures.isolated(self)
        self.hs = fixtures.Hosts(root, LABMON_GPUS="GPU-a:40000,GPU-b:40000", LABMON_GPU_APPS="")
        self.addCleanup(self.hs.close)
        self.w = w = self.hs.worker("test")
        w.ka_reg = str(root / "ka")
        w.info = {"gpus": [{"i": i, "uuid": u, "total": 40000, "free": 40000, "used": 0, "util": 0} for i, u in enumerate(("GPU-a", "GPU-b"))]}
        w.gp_ok = True
        w.ka_others = lambda: []
        self.hs.m.gpu_apps = lambda: []
        self.ka = self.hs.m.keepalive
        self.ka.KA_QUERY_S, self.ka.KA_START_S, self.ka.KA_STOP_S = 1, 2, 3
        self.calls = []
        self.status = ""
        self.hang = ""
        self.legacy = False
        self.enterContext(mock.patch.object(subprocess, "Popen", side_effect=self.popen))
        self.killpg = self.enterContext(mock.patch.object(os, "killpg", create=True))

    def popen(self, cmd, **kwargs):
        action = cmd[cmd.index(self.hs.m.KA_SH) + 1]
        self.calls.append(action)
        proc = mock.Mock(stdout=None, stderr=None)
        proc.returncode = 2 if action == "status" and self.legacy else int(action == "status" and not self.status)

        def communicate(timeout):
            self.assertEqual(timeout, {"start": 2, "stop": 3}.get(action, 1))
            if self.hang == action:
                self.hung = proc
                raise subprocess.TimeoutExpired(cmd, timeout)
            return self.status.encode(), b""

        proc.communicate.side_effect = communicate
        return proc

    def test_query_timeout_preserves_ownership_and_heartbeat(self):
        w = self.w
        w.sample = lambda queues: None
        for action in ("status", "running"):
            with self.subTest(action=action):
                self.legacy = action == "running"
                self.hang = action
                w.ka_mine_by = {0: {"g": 42, "born": 7, "t": 1}}
                w.ka_idle_by = {0: 1}
                w.ka_checked = 0
                self.hs.advance(10)
                w.tick([], False)
                self.assertEqual(json.loads(Path(w.p.status).read_text())["t"], self.hs.now())
                self.assertIn(0, w.ka_mine_by)
                self.assertIn("超时", w._ka_query_error)
                self.assertNotIn("start", self.calls)
                with mock.patch.object(w, "_tick_ka_buf", ([], [])):
                    count = len(self.calls)
                    self.assertFalse(w.ka_stop_for_launch([{"i": 0}])[1])
                    self.assertEqual(len(self.calls), count)
                self.hung.wait.assert_called_once_with(timeout=0.2)
        self.hang, self.legacy = "", False
        w.keepalive(True)
        self.assertIsNone(w._ka_query_error)
        self.assertIn(0, w.ka_stop_by)

    def test_stop_timeout_blocks_only_affected_launch(self):
        w = self.w
        self.status, self.hang = "0 42", "stop"
        w.gp = [{"owner": "keepalive", "uuid": "GPU-a", "hpid": 42}]
        apps = list(w.gp)
        req = {"name": "task", "kind": "queue", "q": {}}
        w.start = mock.Mock(return_value="ok")
        w._job_recheck = lambda r: True
        w._tmp_pressure = lambda *a, **kw: False
        why, ok = w.launch(req, [{"i": 0}], apps_buf=apps)
        self.assertFalse(ok)
        self.assertIn("超时", why)
        self.assertEqual(apps, w.gp)
        self.assertTrue(apps)
        self.assertNotIn(0, w.ka_stop_by)
        w.keepalive({0})
        self.assertEqual(self.calls.count("stop"), 1)
        self.assertEqual(w.ka_fails[0]["n"], 1)
        self.assertFalse(w.launch(req, [{"i": 0}])[1])
        w.start.assert_not_called()
        self.assertEqual(w.launch(req, [{"i": 1}]), "ok")
        self.killpg.assert_not_called()
        self.status = self.hang = ""
        w.keepalive({0})
        self.assertFalse(w.launch(req, [{"i": 0}])[1])
        w.gp = []
        w.keepalive({0})
        self.assertEqual(w.launch(req, [{"i": 0}]), "ok")
        self.assertFalse(w.ka_fails)
        self.assertFalse(w._ka_timeouts)

    def test_start_timeout_backs_off_then_retries(self):
        w = self.w
        self.hang = "start"
        for _ in range(4):
            w.ka_checked = 0
            w.keepalive(False)
        self.assertEqual(self.calls.count("start"), 1)
        self.assertIn("start 超时", Path(w.p.log).read_text())
        self.hung.kill.assert_called_once_with()
        self.killpg.assert_not_called()
        self.hs.advance(self.ka.KA_RETRY_S)
        for _ in range(2):
            w.ka_checked = 0
            w.keepalive(False)
        self.assertEqual(self.calls.count("start"), 2)
        self.assertEqual(w._ka_timeouts[0][1], 2)
        self.hs.advance(2 * self.ka.KA_RETRY_S)
        self.hang = ""
        for _ in range(2):
            w.ka_checked = 0
            w.keepalive(False)
        self.assertEqual(self.calls.count("start"), 3)
        self.assertFalse(w._ka_timeouts)

    def test_pre_stop_timeout_requires_new_sample(self):
        w = self.w
        self.hang, self.status = "stop", "0 42"
        w.keepalive({0})
        self.hang = self.status = ""
        with mock.patch.object(w, "_tick_ka_buf", ([], [])):
            self.assertFalse(w.ka_stop_for_launch([{"i": 0}])[1])
            self.assertIsNone(w.ka_stop_for_launch([{"i": 1}]))
            self.assertFalse(w.ka_stop_for_launch([{"i": 0}])[1])
        w.gpu_state([])
        self.assertIsNone(w.ka_stop_for_launch([{"i": 0}]))
        self.assertEqual(self.calls.count("stop"), 1)

    def test_stop_retry_does_not_block_other_card(self):
        w = self.w
        self.hang, self.status = "stop", "0 42"
        w.keepalive({0})
        self.hang, self.status = "", "0 42\n1 43"
        w.keepalive(True)
        self.assertEqual(set(w.ka_stop_by), {1})
        self.assertEqual(self.calls.count("stop"), 2)
        self.hs.advance(self.ka.KA_RETRY_S)
        self.status = "0 42"
        w.keepalive(True)
        self.assertFalse(w.ka_fails)
        self.assertFalse(w._ka_timeouts)
        self.assertEqual(self.calls.count("stop"), 3)
