"""Colab CLI 回溯、错误摘要、版本检测与幂等重试的离线回归。"""
import tempfile
from pathlib import Path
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


class ColabCliVersionTest(SmallTest):
    """#1193：google-colab-cli 版本解析、更新横幅提取、元数据/命令探测与温和提示离线单测。"""

    def test_parse_version_and_status_variants(self) -> None:
        self.assertEqual(CC.MIN_COLAB_CLI_VERSION, (0, 8, 0))
        self.assertIsNone(CC.parse_colab_cli_version(""))
        self.assertIsNone(CC.parse_colab_cli_version("no version here"))
        self.assertEqual(CC.parse_colab_cli_version("v0.8.1")[0], "0.8.1")
        self.assertEqual(CC.parse_colab_cli_version("colab 0.8.0rc1")[0], "0.8.0rc1")

        old = CC.colab_cli_status("0.7.9", checked_at=1000)
        self.assertTrue(old["outdated"] and not old["update_available"] and old["min_version"] == "0.8.0")
        pre = CC.colab_cli_status("0.8.0rc1", checked_at=1000)
        self.assertTrue(pre["outdated"])
        ok_v = CC.colab_cli_status("0.8.0", checked_at=1000)
        self.assertFalse(ok_v["outdated"] or ok_v["update_available"])
        self.assertIsNone(CC.format_colab_cli_hint(ok_v))

        upd = CC.colab_cli_status("0.8.1", latest="0.8.2", checked_at=1000)
        self.assertFalse(upd["outdated"])
        self.assertTrue(upd["update_available"])
        self.assertEqual(upd["latest"], "0.8.2")
        self.assertIn("0.8.1 -> 0.8.2", CC.format_colab_cli_hint(upd) or "")
        self.assertIn(CC.COLAB_CLI_UPGRADE_CMD, CC.format_colab_cli_hint(old) or "")

        # 升级后 latest <= version 自动清掉旧新版提醒；伪造布尔值会被 normalize 重算
        upgraded = CC.normalize_colab_cli_info({"version": "0.8.2", "latest": "0.8.2", "outdated": True, "update_available": True})
        self.assertFalse(upgraded["outdated"] or upgraded["update_available"])
        self.assertIsNone(upgraded["latest"])

    def test_extract_update_notice_and_probe(self) -> None:
        self.assertEqual(CC.extract_update_notice("\x1b[33mA new version of Colab CLI is available: v0.8.1 -> v0.8.2\x1b[0m"), ("0.8.1", "0.8.2"))
        self.assertEqual(CC.extract_update_notice("[colab] A new version of Colab CLI is available: 0.8.1 (current: 0.8.0)\n"), ("0.8.0", "0.8.1"))
        self.assertEqual(CC.extract_update_notice("A new version of colab-cli is available: 0.8.3\n"), (None, "0.8.3"))
        self.assertEqual(CC.extract_update_notice("[colab] No active sessions found on server."), (None, None))

        runner = mock.Mock(return_value=(0, "[colab] A new version of Colab CLI is available: 0.8.2 (current: 0.8.1)\ncolab 0.8.1\n", ""))
        self.assertEqual(CC.probe_colab_cli_version("colab", runner=runner), ("0.8.1", "0.8.2"))

        with tempfile.TemporaryDirectory() as td:
            venv = Path(td) / "venv"
            py = venv / "bin" / "python3"
            py.parent.mkdir(parents=True)
            py.write_text("", encoding="utf-8")
            cli = venv / "bin" / "colab"
            cli.write_text(f"#!{py}\n", encoding="utf-8")
            meta = venv / "lib" / "python3.11" / "site-packages" / "google_colab_cli-0.7.8.dist-info" / "METADATA"
            meta.parent.mkdir(parents=True)
            meta.write_text("Name: google-colab-cli\nVersion: 0.7.8\n", encoding="utf-8")
            self.assertEqual(CC.probe_colab_cli_version(str(cli), allow_exec=False), ("0.7.8", None))
