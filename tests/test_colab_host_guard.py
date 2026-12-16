"""本机守护只用合成时钟、连接、系统设置与进程。"""
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from labmon import colab_host as host, colab_host_guard as guard, colab_cli as cli, service
from tests import fixtures
from tests.sizes import SmallTest, MediumTest
from tests.test_colab_host import EMPTY


class RecoveryTest(SmallTest):
    def test_clock_and_half_open(self):
        link = guard.PollConnection()
        sock, conn = Mock(), Mock(sock=None)
        link.active = (0, conn, sock)
        monitor = guard.RecoveryMonitor(link.cancel)
        for t in range(3):
            self.assertFalse(monitor.observe_clocks(100 + t, t))
        for wall in (200, 50):
            self.assertTrue(monitor.observe_clocks(wall, 3))
        self.assertEqual(monitor.generation, 1)
        sock.shutdown.assert_called_once()
        conn.close.assert_called_once()
        monitor.pending.clear()
        monitor.note_board_result(503, valid=False)
        monitor.note_board_result(200, valid=True)
        self.assertEqual(monitor.generation, 2)

    def test_caffeinate_only_while_active(self):
        child = Mock()
        child.poll.return_value = None
        spawn = Mock(return_value=child)
        keeper = guard.SleepInhibitor(spawn)
        for n in (0, 1, 2, 1, 0):
            keeper.update(n)
        spawn.assert_called_once()
        self.assertIn("-w", spawn.call_args.args[0])
        child.terminate.assert_called_once()
        child.poll.return_value = 1
        keeper.update(1)
        keeper.update(1)
        self.assertEqual(spawn.call_count, 3)
        keeper.close()

    def test_bootstrap_only_retries_io_error(self):
        for codes in ([5, 5, 0], [7]):
            results = [SimpleNamespace(returncode=n, stderr="") for n in codes]
            run = Mock(side_effect=results)
            res = service.launchctl_bootstrap("gui/1", "demo.plist", run=run, sleep=lambda _: None)
            self.assertIs(res, results[-1])
            self.assertEqual(run.call_count, len(codes))

    def test_proxy_ttl_and_removal(self):
        output = "HTTPEnable : 1\nHTTPProxy : proxy.invalid\nHTTPPort : 8000"
        env = dict(HTTP_PROXY="old", https_proxy="old", NO_PROXY="a.invalid", LABMON_COLAB_HOST_TOKEN="隐藏")
        with patch.object(cli.sys, "platform", "darwin"), patch.object(cli, "_proxy_cache", (0, {})), \
                patch.object(cli, "_proxy_known", False), \
                patch.object(cli.subprocess, "check_output", side_effect=[output, ""]) as read:
            for t, moment in enumerate((10, 14, 15)):
                snapshot = cli._system_proxy(clock=lambda: moment)
                with patch.object(cli, "_system_proxy", return_value=snapshot):
                    clean = cli.process_env(env, managed=True, board_hosts=["b.invalid", "c.invalid"])
                self.assertNotIn("https_proxy", clean)
                self.assertNotIn("LABMON_COLAB_HOST_TOKEN", clean)
                self.assertIn("a.invalid,b.invalid,c.invalid", clean["NO_PROXY"])
                self.assertEqual(clean.get("HTTP_PROXY"), "http://proxy.invalid:8000" if t < 2 else None)
            self.assertEqual(read.call_count, 2)


class HostTest(MediumTest):
    def setUp(self):
        self.root = fixtures.isolated(self)

    def test_recovery_before_poll(self):
        calls = []

        def runner(argv, timeout, stdin):
            calls.append(argv[1])
            return (0, EMPTY if argv[1] == "sessions" else "Current balance: 30 CU", "")

        def request(base, method, path, body, timeout):
            if method == "GET":
                daemon.recovery.request_recovery("切换网络")
                return 200, {"commands": [{"op": "ping", "op_id": "p"}]}
            return 502, {}

        daemon = host.ColabHostDaemon(pool_id="colab:alice", urls=["https://board.invalid"], token="合成",
                                      state_path=self.root / "host.json", runner=runner, requester=request,
                                      drive_remote="demo", pool_root="pool", sleep=lambda _: None)
        self.assertEqual(daemon.poll_once(), [])
        self.assertFalse(daemon.reconciled)
        self.assertEqual(calls, ["sessions", "usage"])
        daemon.reconciled = True
        self.assertEqual(daemon.poll_once(), [])
        self.assertTrue(daemon.recovery.pending.is_set())

    def test_nested_session_isolation(self):
        result = []

        def enter():
            for name in ("b", "a"):
                with cli.session_guard(None, name, deadline=time.monotonic() + .1, required=False) as ok:
                    result.append(ok)

        with cli.session_guard(None, "a"), cli.session_guard(None, "a"):
            thread = threading.Thread(target=enter)
            thread.start()
            thread.join(2)
        self.assertEqual(result, [True, False])

    def test_eof_only(self):
        for msg, count in (("SSL: UNEXPECTED_EOF_WHILE_READING", 4), ("CERTIFICATE_VERIFY_FAILED", 1)):
            call = Mock(return_value=(1, "", msg))
            with patch.object(cli, "MIN_INTERVAL", 0):
                cli._call(["colab", "sessions"], call, probe=True, wait=lambda _: None)
            self.assertEqual(call.call_count, count)
