"""Colab CLI 回溯、错误摘要与幂等重试的离线回归。"""
from unittest import mock

from labmon import colab_cli as CC
from tests.sizes import SmallTest


class ColabTracebackTest(SmallTest):
    def test_rich_source_does_not_reclaim_or_replay_new(self):
        trace = (
            "╭─ Traceback (most recent call last) ─╮\n"
            "│ in stop_command:42                  │\n"
            "│ ❱ 42 │ print('session terminated')  │\n"
            "│   43 │ print('HTTP 410 not found')  │\n"
            "╰─────────────────────────────────────╯\n"
            "SSLEOFError: token=sample-hidden"
        )
        self.assertEqual(CC.failure_summary(trace), "网络瞬态抖动 · SSLEOFError")
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        for cmd in ("sessions", "stop", "usage", "new"):
            with self.subTest(cmd=cmd):
                runner = mock.Mock(side_effect=[(1, "", trace), (0, "ok", "")])
                waits = []
                rc, _, _ = CC.colab(runner, ["colab", cmd], 30, wait=waits.append, idempotent=True)
                self.assertEqual(rc, 1 if cmd == "new" else 0)
                self.assertEqual(waits, [] if cmd == "new" else [2.0])

    def test_python_chain_keeps_only_cli_message_and_final_exception(self):
        trace = (
            "[colab] stopping\nTraceback (most recent call last):\n"
            '  File "sample.py", line 10, in stop_command\n'
            '    print("No active sessions found on server.")\n'
            "ConnectionError: HTTP 503\n\n"
            "During handling of the above exception, another exception occurred:\n\n"
            "Traceback (most recent call last):\n"
            '  File "sample.py", line 11, in stop_command\n'
            '    print("SSLError")\n'
            "RuntimeError: session not found"
        )
        self.assertEqual(CC.strip_traceback_frames(trace), "[colab] stopping\nRuntimeError: session not found")
        self.assertEqual(CC.classify_error(trace, command="stop"), "reclaimed")
        self.assertEqual(CC.failure_summary(trace), "会话已回收或不存在")
