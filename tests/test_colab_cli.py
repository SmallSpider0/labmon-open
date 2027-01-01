"""Colab CLI 回溯、错误摘要、版本检测与幂等重试的离线回归。"""
import io
import threading
import sys
import time
import tempfile
from pathlib import Path
from unittest import mock

from labmon import colab_cli as CC
from tests import fixtures
from tests.sizes import LargeTest, SmallTest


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
        self.assertEqual(CC.failure_summary(trace), "连接抖动 · SSLEOFError")
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        for cmd in ("sessions", "stop", "usage", "new"):
            with self.subTest(cmd=cmd):
                runner = mock.Mock(side_effect=[(1, "", trace), (0, "ok", "")])
                waits = []
                rc, _, _ = CC.colab(runner, ["colab", cmd], 30, wait=waits.append, idempotent=True)
                self.assertEqual(rc, 1 if cmd == "new" else 0)
                self.assertEqual(waits, [] if cmd == "new" else [2.0])

    def test_sessions_never_reports_single_session_reclaimed(self):
        for text in ("HTTP 404", "404 Not Found", "HTTP 410 Gone", "session not found", "No active session", "会话已回收"):
            with self.subTest(text=text):
                self.assertEqual(CC.classify_error(text, command="sessions"), "transient")
        self.assertEqual(CC.classify_error("", command="sessions", http_code=410), "transient")
        self.assertEqual(CC.classify_error("", command="sessions", error_kind="reclaimed"), "transient")
        self.assertEqual(CC.classify_error("session not found", command="exec"), "reclaimed")
        self.assertEqual(CC.classify_error("HTTP 410", command="stop"), "reclaimed")
        self.assertEqual(CC.classify_error("invalid_grant: session expired", command="sessions"), "auth")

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


class ProxyTest(SmallTest):
    def setUp(self):
        self.enterContext(mock.patch.object(CC, "_system_proxy", return_value={}))
        self.enterContext(mock.patch.object(CC, "_probe_cache", None))
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        self.connect = self.enterContext(mock.patch.object(CC.socket, "create_connection"))
        self.env = {"https_proxy": "http://localhost:8991", "HTTP_PROXY": "http://localhost:8991",
                    "NO_PROXY": "board.invalid", "no_proxy": "lan.invalid", "KEEP": "yes"}

    def test_local_probe_and_direct_before_invocation(self):
        self.connect.side_effect = ConnectionRefusedError()
        for op in ("usage", "new", "stop"):
            with mock.patch.object(CC.subprocess, "run", return_value=CC.subprocess.CompletedProcess([], 0, "ok", "")) as run:
                rc, _, _ = CC.colab(CC.transport, ["colab", op], 10, env=self.env, board_hosts=["server.invalid"])
                self.assertEqual(rc, 0)
                run.assert_called_once()
                selected = run.call_args.kwargs["env"]
                self.assertNotIn("https_proxy", selected)
                self.assertNotIn("HTTP_PROXY", selected)
                self.assertEqual(selected["KEEP"], "yes")
                self.assertEqual(selected["NO_PROXY"], selected["no_proxy"])
                self.assertIn("board.invalid,lan.invalid", selected["NO_PROXY"])
                if op == "usage":
                    self.assertIn("server.invalid", selected["NO_PROXY"])
        self.connect.assert_called_once_with(("127.0.0.1", 8991), timeout=.35)
        self.assertIn("https_proxy", self.env)

    def test_probe_only_numeric_loopback_and_expires(self):
        with CC.util.freeze_monotonic(10) as clock:
            for address in ("proxy.invalid", "192.0.2.12", "[2001:db8::1]", "localhost.invalid"):
                CC.process_env({"HTTPS_PROXY": "http://" + address + ":8099"})
            self.connect.assert_not_called()
            env = {"ALL_PROXY": "socks5://[::1]:8099"}
            self.connect.side_effect = OSError()
            self.assertNotIn("ALL_PROXY", CC.process_env(env))
            self.connect.assert_called_once_with(("::1", 8099), timeout=.35)
            self.connect.side_effect = None
            clock.advance(CC.PROXY_TTL)
            self.assertIn("ALL_PROXY", CC.process_env(env))

    def test_retry_direct_once_for_reads_and_never_replay_mutations(self):
        from labmon import colab_kernel
        from labmon.colab_pool import grab_policy
        error = "ProxyError: OAuth proxy tunnel failed HTTP 503"
        for op in ("usage", "sessions", "status", "ls", "new", "stop"):
            runner = mock.Mock(side_effect=[(1, "", error), (0, "ok", "")])
            rc, _, _ = CC.colab(runner, ["colab", op], 10, env=self.env, idempotent=True, wait=self.fail)
            if op in ("new", "stop"):
                runner.assert_called_once()
                self.assertEqual(rc, 1)
            else:
                self.assertEqual((rc, runner.call_count), (0, 2))
                if op == "sessions":
                    self.assertLessEqual(runner.call_args.args[1], 5)
                self.assertIn("https_proxy", runner.call_args_list[0].kwargs["env"])
                self.assertNotIn("https_proxy", runner.call_args.kwargs["env"])
                self.assertIn("lan.invalid", runner.call_args.kwargs["env"]["NO_PROXY"])
        self.assertEqual(grab_policy.new_failure_kind(error, None, ""), "proxy")
        self.assertFalse(CC.new_refused("proxy"))
        self.assertNotIn("proxy", grab_policy.HARD_REASONS)
        self.assertEqual(colab_kernel._error(type("ProxyError", (Exception,), {})()), "ProxyError")

    def test_direct_response_survives_both_proxy_failures(self):
        for reachable in (False, True):
            self.connect.side_effect = None if reachable else ConnectionRefusedError()
            for message, kind in (
                ("invalid_grant", "auth"), ("HTTP 401", "auth"), ("HTTP 403", "auth"),
                ("HTTP 429", "limited"), ("HTTP 500", "transient"),
                ("HTTP 503 connection reset", "transient"), ("HTTP 504 Gateway Timeout", "transient"),
                ("JSONDecodeError", "other"), ("HTTP 400", "other"),
            ):
                with self.subTest(reachable=reachable, message=message), mock.patch.object(CC, "_probe_cache", None):
                    direct = (2, "usage", message)
                    replies = [(1, "", "ProxyError"), direct] if reachable else [direct]
                    runner = mock.Mock(side_effect=replies)
                    result = CC.colab(runner, ["colab", "usage"], 10, env=self.env)
                    self.assertEqual(result, direct)
                    self.assertEqual(runner.call_count, len(replies))
                    self.assertEqual(CC.classify_error(result[2], command="usage"), kind)

    def test_direct_connection_failures_keep_proxy_diagnosis(self):
        self.connect.side_effect = ConnectionRefusedError()
        for message in ("ConnectTimeout", "DNS failure", "Connection refused", "Connection reset",
                        "Network is unreachable", "RemoteDisconnected: no HTTP response", "timeout", ""):
            with self.subTest(message=message):
                runner = mock.Mock(return_value=(1, "", message))
                result = CC.colab(runner, ["colab", "usage"], 10, env=self.env, idempotent=True, wait=self.fail)
                self.assertEqual(result, (1, "", "ProxyError"))
                self.assertEqual(CC.classify_error(result[2], command="usage"), "proxy")
                runner.assert_called_once()

    def test_direct_http_failure_keeps_idempotent_retry(self):
        self.connect.side_effect = ConnectionRefusedError()
        for message in ("HTTP 429", "HTTP 503"):
            with self.subTest(message=message):
                runner = mock.Mock(side_effect=[(1, message, ""), (0, "ok", "")])
                waits = []
                result = CC.colab(runner, ["colab", "usage"], 10, env=self.env, idempotent=True, wait=waits.append)
                self.assertEqual(result, (0, "ok", ""))
                self.assertEqual(waits, [CC.BACKOFF[0]])
                self.assertEqual(runner.call_count, 2)

    def test_direct_exceptions_distinguish_connection_and_local_errors(self):
        self.connect.side_effect = ConnectionRefusedError()
        for exc in (ConnectionRefusedError(), CC.socket.gaierror(), CC.subprocess.TimeoutExpired("colab", 1)):
            with self.subTest(exc=exc):
                runner = mock.Mock(side_effect=exc)
                self.assertEqual(CC.colab(runner, ["colab", "usage"], 10, env=self.env), (-1, "", "ProxyError"))
        with self.assertRaises(FileNotFoundError):
            CC.colab(mock.Mock(side_effect=FileNotFoundError("colab")), ["colab", "usage"], 10, env=self.env)

    def test_sync_reports_direct_login_or_network_failure(self):
        from labmon import client, ephemeral
        self.connect.side_effect = ConnectionRefusedError()
        self.enterContext(mock.patch.dict(CC.os.environ, self.env))
        self.enterContext(mock.patch.object(client, "urls", return_value=[]))
        for message, hint, excluded in (("invalid_grant", "登录已失效", "代理"), ("ConnectTimeout", "代理", "登录")):
            proc = CC.subprocess.CompletedProcess([], 1, "", message)
            with self.subTest(message=message), mock.patch.object(CC.subprocess, "run", return_value=proc) as run, \
                    mock.patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(ephemeral.sync_colab_usage(colab_bin=sys.executable, dry_run=True), 3)
                run.assert_called_once()
                self.assertNotIn("https_proxy", run.call_args.kwargs["env"])
                self.assertIn(hint, err.getvalue())
                self.assertNotIn(excluded, err.getvalue())

    def test_double_failure_never_prompts_login(self):
        for reachable in (False, True):
            self.connect.side_effect = None if reachable else OSError()
            with mock.patch.object(CC, "_probe_cache", None):
                replies = [(1, "", "OAuth endpoint timeout: login required")]
                if reachable:
                    replies.insert(0, (1, "", "SOCKS proxy connect error"))
                runner = mock.Mock(side_effect=replies)
                rc, _, err = CC.colab(runner, ["colab", "usage"], 10, env=self.env, idempotent=True, wait=self.fail)
                self.assertEqual((rc, runner.call_count), (1, len(replies)))
                self.assertEqual(CC.classify_error(err, command="usage"), "proxy")

    def test_usage_failures(self):
        for kind, messages in (
            ("auth", ("OAuth expired", "not logged in", "HTTP 400 invalid_grant", "401 Unauthorized",
                      "login required", "OAuth access token has expired", "no credentials")),
            ("offline", ("OAuth DNS failure", "oauth2.example: name resolution failed")),
            ("transient", ("OAuth connection reset", "OAuth endpoint timed out", "HTTP 521", "ConnectTimeout",
                           "OAuth connection failed: login required")),
            ("limited", ("HTTP 429", "too many requests")),
            ("proxy", ("ProxyError", "HTTP proxy connect error", "proxy connection refused",
                       "tunnel connection failed: 403 Forbidden", "SOCKS5 proxy unreachable", "HTTP 407")),
            ("other", ("OAuth endpoints", "unknown output")),
        ):
            for message in messages:
                self.assertEqual(CC.classify_error(message, command="usage"), kind, message)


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

    def test_sibling_venvs_sharing_base_python_symlink_never_cross_read(self) -> None:
        """#1193 R1 P2：两个 venv 共享同一底层 Python 软链时，必须按环境前缀隔离，绝不误读当前进程 env_a 版本。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_py = root / "base_python3"
            base_py.write_text("", encoding="utf-8")

            env_a = root / "env_a"
            env_b = root / "env_b"
            cur_xy = f"{sys.version_info.major}.{sys.version_info.minor}"
            for env, ver in ((env_a, "0.8.2"), (env_b, "0.7.8")):
                (env / "bin").mkdir(parents=True)
                (env / "pyvenv.cfg").write_text("include-system-site-packages = false\n", encoding="utf-8")
                (env / "bin" / "python3").symlink_to(base_py)
                meta = env / "lib" / f"python{cur_xy}" / "site-packages" / f"google_colab_cli-{ver}.dist-info" / "METADATA"
                meta.parent.mkdir(parents=True)
                meta.write_text(f"Name: google-colab-cli\nVersion: {ver}\n", encoding="utf-8")

            cli_b = env_b / "bin" / "colab"
            cli_b.write_text(f"#!{env_b / 'bin' / 'python3'}\n", encoding="utf-8")
            cli_a = env_a / "bin" / "colab"
            cli_a.write_text(f"#!{env_a / 'bin' / 'python3'}\n", encoding="utf-8")

            # env_a 与 env_b 的 bin/python3 均软链到同一 base_py；当前进程位于 env_a 且 importlib.metadata 报 0.8.2
            with mock.patch.object(CC.sys, "executable", str(env_a / "bin" / "python3")), \
                 mock.patch.object(CC.sys, "prefix", str(env_a)), \
                 mock.patch.object(CC.importlib.metadata, "version", return_value="0.8.2"):
                self.assertEqual(CC.probe_colab_cli_version(str(cli_b), allow_exec=False), ("0.7.8", None))
                self.assertEqual(CC.probe_colab_cli_version(str(cli_a), allow_exec=False), ("0.8.2", None))

                # 即使 env_b 缺少 .dist-info，也绝不可回退误读 env_a 的 importlib.metadata
                env_c = root / "env_c"
                (env_c / "bin").mkdir(parents=True)
                (env_c / "pyvenv.cfg").write_text("include-system-site-packages = false\n", encoding="utf-8")
                (env_c / "bin" / "python3").symlink_to(base_py)
                cli_c = env_c / "bin" / "colab"
                cli_c.write_text(f"#!{env_c / 'bin' / 'python3'}\n", encoding="utf-8")
                self.assertEqual(CC.probe_colab_cli_version(str(cli_c), allow_exec=False), (None, None))

                # 同前缀 env_a 在缺少 .dist-info（如 editable 安装）时允许回退当前进程 importlib.metadata
                env_d = root / "env_d"
                (env_d / "bin").mkdir(parents=True)
                (env_d / "bin" / "python3").symlink_to(base_py)
                cli_d = env_d / "bin" / "colab"
                cli_d.write_text(f"#!{env_d / 'bin' / 'python3'}\n", encoding="utf-8")
                with mock.patch.object(CC.sys, "prefix", str(env_d)):
                    self.assertEqual(CC.probe_colab_cli_version(str(cli_d), allow_exec=False), ("0.8.2", None))

    def test_multi_python_prefix_picks_entry_interpreter_or_falls_back(self) -> None:
        """#1193 R2 P2：同前缀并存多个 pythonX.Y 目录时仅读入口解释器对应版本，歧义或冲突时回退命令探测。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pref = root / "pref"
            (pref / "bin").mkdir(parents=True)
            for py_xy, ver in (("3.10", "0.7.8"), ("3.12", "0.8.2")):
                meta = pref / "lib" / f"python{py_xy}" / "site-packages" / f"google_colab_cli-{ver}.dist-info" / "METADATA"
                meta.parent.mkdir(parents=True)
                meta.write_text(f"Name: google-colab-cli\nVersion: {ver}\n", encoding="utf-8")

            # 1) shebang 显式指向 python3.12 -> 精准读 0.8.2，绝不盲取排序首项 python3.10 的 0.7.8
            py312 = pref / "bin" / "python3.12"
            py312.write_text("", encoding="utf-8")
            cli = pref / "bin" / "colab"
            cli.write_text(f"#!{py312}\n", encoding="utf-8")
            self.assertEqual(CC.probe_colab_cli_version(str(cli), allow_exec=False), ("0.8.2", None))

            # 2) shebang 为 python3 软链指向 python3.12 -> 精准读 0.8.2
            py3 = pref / "bin" / "python3"
            py3.symlink_to(py312)
            cli.write_text(f"#!{py3}\n", encoding="utf-8")
            self.assertEqual(CC.probe_colab_cli_version(str(cli), allow_exec=False), ("0.8.2", None))

            # 3) 入口解释器名不含版本且无 pyvenv.cfg，但前缀下存在多个 python* 目录 -> 歧义返回 None 并回退 version
            py_plain = pref / "bin" / "python_plain"
            py_plain.write_text("", encoding="utf-8")
            cli.write_text(f"#!{py_plain}\n", encoding="utf-8")
            self.assertEqual(CC.probe_colab_cli_version(str(cli), allow_exec=False), (None, None))
            with mock.patch.object(CC, "transport", return_value=(0, "colab 0.8.2\n", "")) as tr:
                self.assertEqual(CC.probe_colab_cli_version(str(cli), allow_exec=True), ("0.8.2", None))
                tr.assert_called_once()
                self.assertEqual(tr.call_args.args[0], [str(cli), "version"])

            # 4) pyvenv.cfg 标明 version = 3.12.4 时可无歧义定位 0.8.2
            (pref / "pyvenv.cfg").write_text("version = 3.12.4\n", encoding="utf-8")
            self.assertEqual(CC.probe_colab_cli_version(str(cli), allow_exec=False), ("0.8.2", None))

            # 5) 同一 python3.12 site-packages 残留双份矛盾 dist-info -> 歧义返回 None 回退命令探测
            dup = pref / "lib" / "python3.12" / "site-packages" / "google_colab_cli-0.7.9.dist-info" / "METADATA"
            dup.parent.mkdir(parents=True)
            dup.write_text("Name: google-colab-cli\nVersion: 0.7.9\n", encoding="utf-8")
            self.assertEqual(CC.probe_colab_cli_version(str(cli), allow_exec=False), (None, None))

            # 6) 同前缀但不同 Python 版本（进程 cur_xy vs 入口 other_xy 无 dist-info）绝不回退读进程 importlib.metadata
            other_xy = f"3.{max(13, sys.version_info.minor + 1)}"
            py_other = pref / "bin" / f"python{other_xy}"
            py_other.write_text("", encoding="utf-8")
            cli.write_text(f"#!{py_other}\n", encoding="utf-8")
            with mock.patch.object(CC.sys, "prefix", str(pref)), \
                 mock.patch.object(CC.importlib.metadata, "version", return_value="0.7.5"):
                self.assertEqual(CC.probe_colab_cli_version(str(cli), allow_exec=False), (None, None))

    def test_symlink_to_isolated_venv_never_reads_symlink_dir_stale_pkg(self) -> None:
        """#1193 复核阻塞 2：pipx 风格软链指向隔离 venv 时绝不串读软链存放目录残留旧包。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            local_pref = root / "local"
            stale_meta = local_pref / "lib" / "python3.12" / "site-packages" / "google_colab_cli-0.7.5.dist-info" / "METADATA"
            stale_meta.parent.mkdir(parents=True)
            stale_meta.write_text("Name: google-colab-cli\nVersion: 0.7.5\n", encoding="utf-8")
            (local_pref / "bin").mkdir(parents=True)

            venv = root / "venvs" / "colab"
            (venv / "bin").mkdir(parents=True)
            (venv / "pyvenv.cfg").write_text("version = 3.12.4\n", encoding="utf-8")
            py = venv / "bin" / "python3.12"
            py.write_text("", encoding="utf-8")
            target_cli = venv / "bin" / "colab"
            target_cli.write_text(f"#!{py}\n", encoding="utf-8")
            link_cli = local_pref / "bin" / "colab"
            link_cli.symlink_to(target_cli)

            # 1) 目标 venv 无 dist-info（如 editable）时绝不串读 local_pref 的 0.7.5，回退 version
            self.assertEqual(CC.probe_colab_cli_version(str(link_cli), allow_exec=False), (None, None))
            with mock.patch.object(CC, "transport", return_value=(0, "colab 0.8.2\n", "")) as tr:
                self.assertEqual(CC.probe_colab_cli_version(str(link_cli), allow_exec=True), ("0.8.2", None))
                tr.assert_called_once()
                self.assertEqual(tr.call_args.args[0], [str(link_cli), "version"])

            # 2) 目标 venv 装有 0.8.2 时精准返回 0.8.2
            good_meta = venv / "lib" / "python3.12" / "site-packages" / "google_colab_cli-0.8.2.dist-info" / "METADATA"
            good_meta.parent.mkdir(parents=True)
            good_meta.write_text("Name: google-colab-cli\nVersion: 0.8.2\n", encoding="utf-8")
            self.assertEqual(CC.probe_colab_cli_version(str(link_cli), allow_exec=False), ("0.8.2", None))

    def test_non_explicit_env_shell_binary_and_dist_packages_conflict_fail_closed(self) -> None:
        """#1193 复核阻塞 1/3 + dist-packages 冲突：env/shell/二进制入口与双目录冲突均严格 fail-closed 回退 version。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pref = root / "pref"
            (pref / "bin").mkdir(parents=True)
            m_site = pref / "lib" / "python3.12" / "site-packages" / "google_colab_cli-0.8.2.dist-info" / "METADATA"
            m_site.parent.mkdir(parents=True)
            m_site.write_text("Name: google-colab-cli\nVersion: 0.8.2\n", encoding="utf-8")

            cli_env = pref / "bin" / "colab_env"
            cli_env.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            cli_sh = pref / "bin" / "colab_sh"
            cli_sh.write_text("#!/bin/sh\nexec python3 -m colab\n", encoding="utf-8")
            cli_bin = pref / "bin" / "colab_bin"
            cli_bin.write_bytes(b"\x7fELF\x02\x01\x01\x00binary-launcher")

            with mock.patch.object(CC.sys, "prefix", str(pref)), \
                 mock.patch.object(CC.importlib.metadata, "version", return_value="0.7.5"):
                for entry in (cli_env, cli_sh, cli_bin):
                    self.assertEqual(CC.probe_colab_cli_version(str(entry), allow_exec=False), (None, None))
                with mock.patch.object(CC, "transport", return_value=(0, "colab 0.8.2\n", "")) as tr:
                    self.assertEqual(CC.probe_colab_cli_version(str(cli_env), allow_exec=True), ("0.8.2", None))
                    tr.assert_called_once()
                    self.assertEqual(tr.call_args.args[0], [str(cli_env), "version"])

            # lib/python3/dist-packages 与 lib/python3.12/site-packages 版本冲突时 fail-closed 返回 None
            m_dist = pref / "lib" / "python3" / "dist-packages" / "google_colab_cli-0.7.8.dist-info" / "METADATA"
            m_dist.parent.mkdir(parents=True)
            m_dist.write_text("Name: google-colab-cli\nVersion: 0.7.8\n", encoding="utf-8")
            py312 = pref / "bin" / "python3.12"
            py312.write_text("", encoding="utf-8")
            cli_py = pref / "bin" / "colab_py"
            cli_py.write_text(f"#!{py312}\n", encoding="utf-8")
            self.assertEqual(CC.probe_colab_cli_version(str(cli_py), allow_exec=False), (None, None))


class ColabNewTimeoutAndEnvTest(SmallTest):
    """#1561：区分 colab new 申请超时与网络瞬态抖动，并校验 CC.colab env 透传兼容性。"""

    def test_new_only_retries_explicit_refusal(self):
        for message in ("HTTP 412", "HTTP 429", "HTTP 400", "HTTP 503", "not authenticated",
                        "Error: No such option: --bad", "too many active sessions"):
            self.assertTrue(CC.new_refused(CC.classify_error(message, command="new")), message)
        for message in ("ENOSPC", "failed to save session", "offline", "TimeoutExpired", ""):
            self.assertFalse(CC.new_refused(CC.classify_error(message, command="new")), message)

    def test_new_denylist_is_not_a_generic_503(self):
        for detail in ('{"outcome": 5}', '{"outcome":5,"other":0}', "outcome: 5", "DeNyLiStEd", "DENYLISTED"):
            message = "HTTP 503 Service Unavailable " + detail
            kind = CC.classify_error(message, command="new", error_kind="transient")
            self.assertEqual(kind, "account_disabled")
            self.assertTrue(CC.new_refused(kind))
            self.assertIn("黑名单", CC.failure_summary(message, command="new"))
            self.assertEqual(CC.classify_error(message, command="sessions"), "transient")
        self.assertEqual(CC.classify_error("", command="new", http_code=503, error_kind="limited"), "unavailable")
        for detail in ('{"outcome": 50}', '{"outcome":5.1}', '{"count":5}', "retry in 5 seconds", "not_denylisted"):
            self.assertEqual(CC.classify_error("HTTP 503 " + detail, command="new"), "unavailable")

    def test_classify_new_timeout_vs_transient(self) -> None:
        timeout_cases = (
            "TimeoutExpired: timed out after 90.0 seconds",
            "Command '['colab', 'new', '--gpu', 'A100']' timed out after 90.0 seconds",
            "[colab] Allocation request timed out",
            "[colab] Allocation request for A100 timed out after 60s",
            "requests.exceptions.ReadTimeout: Read timed out. (read timeout=30)",
            "ConnectTimeout: failed",
            "timeout",
        )
        for text in timeout_cases:
            with self.subTest(timeout_text=text):
                self.assertEqual(CC.classify_error(text, command="new"), "timeout")
                self.assertEqual(CC.classify_error(text, command="create"), "timeout")
        self.assertEqual(CC.diagnostic("timed out after 90 seconds", command="new"), "操作超时")

        transient_cases = (
            "SSLError: UNEXPECTED_EOF_WHILE_READING",
            "SSLError: TLS handshake timed out",
            "HTTP 502 Bad Gateway",
            "HTTP 504 Gateway Timeout",
        )
        for text in transient_cases:
            with self.subTest(transient_text=text):
                self.assertEqual(CC.classify_error(text, command="new"), "transient")

        # 非 new 命令保持既有 transient 口径；证书错保持 other
        for cmd in ("sessions", "stop", "usage", ""):
            self.assertEqual(CC.classify_error("timed out after 30.0 seconds", command=cmd), "transient")
        self.assertEqual(CC.classify_error("SSL: CERTIFICATE VERIFY FAILED timeout", command="new"), "other")

    def test_failure_summary_distinguishes_timeout_and_sanitizes(self) -> None:
        s1 = CC.failure_summary("TimeoutExpired: Command '['colab', 'new']' timed out after 90.0 seconds token=sec", "timeout", command="new")
        self.assertEqual(s1, "申请超时 · TimeoutExpired · 90s")
        self.assertEqual(CC.failure_summary(s1), s1)
        self.assertEqual(CC.failure_summary(s1, "timeout", command="new"), s1)

        s2 = CC.failure_summary("requests.exceptions.ReadTimeout: HTTPSConnectionPool(host='x.example'): Read timed out. (read timeout=30)", command="new")
        self.assertEqual(s2, "申请超时 · ReadTimeout · 30s")
        self.assertNotIn("x.example", s2)

        s3 = CC.failure_summary("[colab] Allocation request timed out after 60s token=abc", command="new")
        self.assertEqual(s3, "申请超时 · 60s")
        self.assertNotIn("abc", s3)

        s4 = CC.failure_summary("SSLError: UNEXPECTED_EOF_WHILE_READING", "transient", command="new")
        self.assertEqual(s4, "连接抖动 · SSLError · UNEXPECTED_EOF_WHILE_READING")
        s5 = CC.failure_summary("requests.exceptions.ProxyError: HTTPSConnectionPool(host='p.example'): Cannot connect to proxy", command="new")
        self.assertEqual(s5, "代理连接失败 · ProxyError")
        self.assertNotIn("p.example", s5)
        self.assertEqual(CC.failure_summary("HTTP 503 Service Unavailable", command="new"), "Colab 暂不可用 (503)")
        self.assertEqual(CC.failure_summary("HTTP 500 Internal Server Error", command="new"), "Colab 服务异常 (500)")
        self.assertEqual(CC.failure_summary("HTTP 502 Bad Gateway", command="new"), "Colab 服务异常 (502)")
        self.assertEqual(CC.failure_summary("HTTP 504 Gateway Timeout", command="new"), "Colab 服务异常 (504)")
        self.assertEqual(CC.failure_summary("HTTPStatusError: 503 Service Unavailable", command="new"), "Colab 暂不可用 (503) · HTTPStatusError")
        self.assertEqual(CC.failure_summary("timeout=500ms", "timeout", command="new"), "申请超时")

    def test_colab_env_passthrough_and_legacy_runner_compat(self) -> None:
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        seen: list[dict[str, str]] = []

        def env_runner(argv, timeout, stdin_text, *, env=None):
            seen.append(dict(env or {}))
            return 0, "ok", ""

        with mock.patch.dict(CC.os.environ, {"LABMON_TOKEN": "secret", "KEEP_VAR": "1"}, clear=False):
            explicit = {"COLAB_CLI_ASSIGN_RETRIES": "3", "EXTRA": "keep"}
            CC.colab(env_runner, ["colab", "--auth", "adc", "new"], 10, env=explicit)
            self.assertEqual(explicit["COLAB_CLI_ASSIGN_RETRIES"], "3")
            self.assertEqual(seen[-1]["EXTRA"], "keep")
            self.assertEqual(seen[-1]["COLAB_CLI_ASSIGN_RETRIES"], "0")
            self.assertEqual(seen[-1]["KEEP_VAR"], "1")
            self.assertNotIn("LABMON_TOKEN", seen[-1])

            # 仅接受三参的旧 runner（含 *args）不抛 TypeError
            legacy = lambda argv, timeout, stdin_text: (0, "ok", "")
            varargs = lambda *args: (0, "ok", "")
            self.assertEqual(CC.colab(legacy, ["colab", "new"], 10, env={"COLAB_CLI_ASSIGN_RETRIES": "0"})[0], 0)
            self.assertEqual(CC.colab(varargs, ["colab", "new"], 10, env={"COLAB_CLI_ASSIGN_RETRIES": "0"})[0], 0)

            with mock.patch.object(CC, "transport", return_value=(0, "ok", "")) as tr:
                CC.colab(CC.transport, ["colab", "new"], 10)
                self.assertEqual(tr.call_args.kwargs["env"]["COLAB_CLI_ASSIGN_RETRIES"], "0")
                CC.run(["colab", "new"], timeout=10)
                self.assertEqual(tr.call_args.kwargs["env"]["COLAB_CLI_ASSIGN_RETRIES"], "0")
                self.assertEqual(tr.call_args.kwargs["env"]["KEEP_VAR"], "1")

    def test_global_auth_option_keeps_subcommand_session_and_retry(self) -> None:
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        self.enterContext(mock.patch.object(CC, "_last", {}))
        cases = (
            (["colab", "--auth", "adc", "usage"], ("", "usage")),
            (["colab", "--config", "/c.json", "--auth", "adc", "exec", "-s", "s1"], ("/c.json", "exec")),
            (["colab", "--auth", "oauth2", "--config", "/c.json", "stop", "-s", "s2"], ("/c.json", "stop")),
            (["colab", "--auth=adc", "--config=/d.json", "sessions"], ("/d.json", "sessions")),
        )
        for argv, want in cases:
            self.assertEqual(CC._split_global_opts(argv), want)
            self.assertEqual(CC._subcommand(argv), want[1])
            self.assertEqual(CC._session(argv)[0], want[0])
        runner = mock.Mock(side_effect=[(1, "", "HTTP 429"), (0, "Current balance: 10", "")])
        rc, out, _ = CC.colab(runner, ["colab", "--config", "/c.json", "--auth", "adc", "usage"],
                              30, wait=lambda _: None, idempotent=True)
        self.assertEqual((rc, runner.call_count), (0, 2))
        self.assertIn("Current balance: 10", out)


class ColabHttpReasonPhraseTest(SmallTest):
    """#1573：识别 google-colab-cli 裸 HTTP reason phrase 与扩展数字码，严防误伤普通文本。"""

    def test_classify_bare_reason_phrases_and_command_matrix(self) -> None:
        prefix = "ColabRequestError: Failed to issue request POST https://colab.example/tun/m/assign?nbh=sec: "
        cases = (
            ("Service Unavailable", "new", "unavailable", "503"),
            ("Bad Gateway", "usage", "transient", "502"),
            ("Gateway Timeout", "new", "transient", "504"),
            ("Internal Server Error", "exec", "transient", "500"),
            ("Too Many Requests", "new", "limited", "429"),
            ("Precondition Failed", "new", "capacity", "412"),
            ("Unauthorized", "sessions", "auth", "401"),
            ("Unauthorized", "usage", "auth", "401"),
            ("Forbidden", "new", "auth", "403"),
            ("Forbidden", "sessions", "auth", "403"),
            ("Public API access denied", "new", "auth", "403"),
            ("Tunnel API access denied", "usage", "auth", "403"),
            ("Gone", "exec", "reclaimed", "410"),
            ("Gone", "sessions", "transient", "410"),
            ("Bad Request", "new", "ineligible", "400"),
            ("Bad Request", "create", "ineligible", "400"),
            ("Bad Request", "exec", "ineligible", "400"),
            ("Bad Request", "usage", "other", "400"),
            ("Not Found", "sessions", "transient", "404"),
            ("Not Found", "usage", "other", "404"),
        )
        for reason, cmd, exp_kind, exp_code in cases:
            with self.subTest(reason=reason, cmd=cmd):
                raw = prefix + reason
                self.assertEqual(CC.classify_error(raw, command=cmd), exp_kind)
                summ = CC.failure_summary(raw, exp_kind, command=cmd)
                self.assertIn(exp_code, summ)
                self.assertNotIn("colab.example", summ)
                self.assertNotIn("nbh=sec", summ)
                self.assertNotIn(reason, summ)

    def test_numeric_codes_high_specificity_and_negative_controls(self) -> None:
        # 扩展数字码与 URL 含端口场景
        for raw, cmd, exp_kind, exp_code in (
            ("HTTP 500 Internal Server Error", "new", "transient", "500"),
            ("HTTP 401 Unauthorized", "sessions", "auth", "401"),
            ("HTTP 403 Forbidden", "usage", "auth", "403"),
            ("status=404", "sessions", "transient", "404"),
            ("ColabRequestError: Failed to issue request GET https://h.example:8443/x: 503", "new", "unavailable", "503"),
            ("Service Unavailable", "new", "unavailable", "503"),
            ("Bad Gateway", "sessions", "transient", "502"),
            ("Gateway Timeout", "new", "transient", "504"),
            ("Public API access denied", "usage", "auth", "403"),
            ("Tunnel API access denied", "new", "auth", "403"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(CC.classify_error(raw, command=cmd), exp_kind)
                summ = CC.failure_summary(raw, command=cmd)
                self.assertEqual(CC.extract_http_code(summ), exp_code)
                if exp_code == "503":
                    self.assertEqual(summ, "Colab 暂不可用 (503)")
                elif exp_code in ("500", "502", "504"):
                    self.assertEqual(summ, f"Colab 服务异常 ({exp_code})")
                else:
                    self.assertTrue(summ.endswith(f"· {exp_code}"))

        # 普通业务文本反例绝不误判或伪造 HTTP 码
        for neg in (
            "config file not found",
            "all retries are gone",
            "unauthorized user note in profile",
            "forbidden character in project name",
            "bad request payload in local validator",
            "HTTP error: unauthorized user note",
            "status: not found in local cache",
        ):
            with self.subTest(neg=neg):
                self.assertEqual(CC.classify_error(neg, command="new"), "other")
                self.assertEqual(CC.failure_summary(neg, command="new"), "调用失败")

        # 带 session_cap 文案的 412 reason phrase 仍升为 session_cap
        cap_raw = "ColabRequestError: Failed to issue request POST https://c.example/x: Precondition Failed: too many active sessions"
        self.assertEqual(CC.classify_error(cap_raw, command="new"), "session_cap")
        self.assertEqual(CC.failure_summary(cap_raw, command="new"), "账号并发会话已满 · 412")

    def test_extract_http_code_and_failure_summary_explicit_code(self) -> None:
        self.assertEqual(CC.extract_http_code("upstream error", http_code=503), "503")
        self.assertEqual(CC.extract_http_code("upstream error", http_code=" 503 "), "503")
        self.assertEqual(CC.extract_http_code("HTTP 503", http_code=0), "503")
        self.assertEqual(CC.extract_http_code("Service Unavailable", http_code=False), "503")
        self.assertEqual(CC.extract_http_code("网络瞬态抖动 · 503"), "503")
        self.assertEqual(CC.extract_http_code("网络瞬态抖动 · HTTPStatusError · 503 · 60s"), "503")
        self.assertEqual(CC.extract_http_code("网络瞬态抖动 · 502"), "502")
        self.assertEqual(CC.extract_http_code("Colab 暂不可用 (503)"), "503")
        self.assertEqual(CC.extract_http_code("Colab 服务异常 (502)"), "502")
        self.assertEqual(CC.extract_http_code("Colab unavailable (503)"), "503")
        self.assertEqual(CC.extract_http_code("Colab service error (504)"), "504")
        self.assertEqual(CC.extract_http_code("连接 port 503 超时 503s"), "")
        self.assertEqual(CC.extract_http_code("foo (503)"), "")
        self.assertEqual(
            CC.failure_summary("upstream error", "transient", command="new", http_code=503),
            "Colab 暂不可用 (503)",
        )
        self.assertEqual(
            CC.failure_summary("upstream error", command="new", http_code="503"),
            "Colab 暂不可用 (503)",
        )
        self.assertEqual(CC.failure_summary("网络瞬态抖动 · 503"), "Colab 暂不可用 (503)")
        self.assertEqual(CC.failure_summary("Colab 暂不可用 (503)"), "Colab 暂不可用 (503)")
        self.assertEqual(CC.failure_summary("Colab 服务异常 (502) · HTTPStatusError"), "Colab 服务异常 (502) · HTTPStatusError")
        for s in ("Colab 暂不可用 (503)", "Colab 服务异常 (500)", "Colab 服务异常 (502)", "Colab 服务异常 (504)",
                  "连接抖动 · SSLError", "网络瞬态抖动 · 503", "网络瞬态抖动 · SSLError"):
            self.assertEqual(CC.summary_kind(s), "transient", s)
        self.assertEqual(CC.failure_summary("probe_error: colab exec 网络瞬态抖动", "probe_error"),
                         "远端进程探测失败（colab exec 连接抖动）")
        # Traceback 框内的 503 不得误提取
        trace = "Traceback (most recent call last):\n  print('HTTP 503')\nRuntimeError: local boom"
        self.assertEqual(CC.extract_http_code(trace), "")


# 子进程只导入这个合成模块。令牌与地址在子进程内拼出，检查原始管道也没有泄漏。
_FAKE_ASSIGNMENTS = """
import os, sys
from types import SimpleNamespace as Obj
from pathlib import Path
secret = "proxy-" + "fixture"
url = "https://" + "fixture.invalid"
info = Obj(token=secret, url=url)
row = Obj(endpoint="web-a", accelerator=Obj(value="T4"), machine_shape=Obj(name="STANDARD"),
          variant=Obj(name="GPU"), runtime_proxy_info=info)
AuthProvider = str
SessionState = Obj

class State:
    @property
    def client(self):
        assert self.auth_provider == "adc" and self.config_path == "demo"
        assert os.environ["COLAB_CLI_REQUEST_TIMEOUT"] == "17"
        return self
    def list_assignments(self):
        print(url, file=sys.stderr)
        print(secret)
        return [Obj(**dict(vars(row), endpoint="web-ab")), row]
    def unassign(self, endpoint):
        assert endpoint == row.endpoint
    store = Obj(list=lambda: {})

class ContentsClient:
    def __init__(self, s):
        assert s.endpoint == row.endpoint and s.url == url and s.token == secret
    def _request(self, method, path, **kwargs):
        assert path.startswith("/content/.labmon_env_")
        if method == "PUT":
            import base64, json
            assert json.loads(base64.b64decode(kwargs["json_data"]["content"])) == {"DEMO_TOKEN": "synthetic"}
        record(method + " env")
    def upload(self, local, remote):
        if remote == "fail":
            raise RuntimeError(url + "?colab-runtime-proxy-token=" + secret)
        assert Path(local).read_text() == "synthetic" and remote == "/content/test"

events = Path(__file__).parent / "events"
def record(event):
    with events.open("a") as f:
        print(event, file=f)

mode_file = events.with_name("mode")
def mode():
    return mode_file.read_text() if mode_file.exists() else "safe"

def sessions():
    import json
    return {k: Obj(name=k, **v) for k, v in json.loads(events.with_name("sessions").read_text()).items()}
State.store = Obj(list=sessions)
"""

_FAKE_MANAGER = """
from colab_cli import Obj, record, secret, url, mode
def fetch(request, token=None, *, method, headers, timeout, **kwargs):
    assert token == secret and request.startswith(url) and timeout > 0 and not kwargs["allow_redirects"]
    assert headers["X-Colab-Runtime-Proxy-Token"] == secret
    record(method + " " + request[len(url):])
    code = {"GET": 200, "POST": 201, "DELETE": 204}[method]
    if method == "DELETE":
        if mode() == "delete_timeout":
            raise TimeoutError()
        if mode().isdigit():
            code = int(mode())
    if method == "POST" and mode() == "late":
        import time
        time.sleep(30)
    if request.endswith("/obsolete"):
        code = 404
    return Obj(url=request, history=[], status_code=code, json=lambda: dict(id="control", message="内核不存在"))
"""

_FAKE_WS = """
import ast, os, signal, time, uuid
from colab_cli import Obj, record, secret, mode
JupyterSubprotocol = Obj(DEFAULT=None)

class KernelWebSocketClient:
    def __init__(self, **kw):
        assert kw["endpoint"] == "wss://fixture.invalid/api/kernels/control/channels"
        self.timeout = kw["timeout"]
        self.connection_ready = Obj(is_set=lambda: True)

    def start_channels(self):
        if mode() == "slow_handshake":
            from threading import Event
            self.connection_ready = Event()
            self.connection_ready.wait(self.timeout)
        if mode() in ("handshake", "retry"):
            raise TimeoutError()
        if mode() in ("SIGTERM", "SIGKILL"):
            os.kill(os.getpid(), getattr(signal, mode()))

    def execute(self, code, **kw):
        assert kw == dict(allow_stdin=False, store_history=False)
        source = ast.literal_eval(ast.parse(code).body[0].value.args[0])
        if source == "blocked":
            time.sleep(30)
        if source == "timeout":
            raise TimeoutError()
        if source == "interrupt":
            raise KeyboardInterrupt()
        if source == "error":
            raise RuntimeError(secret)
        self.mid = uuid.uuid4().hex
        self.output = [self.msg("stream", name="stdout", text=secret if source == "echo" else source),
                       self.msg("status", execution_state="idle")]
        return self.mid

    def msg(self, kind, **content):
        return dict(header=dict(msg_type=kind), parent_header=dict(msg_id=self.mid), content=content)

    def get_iopub_msg(self, timeout):
        return self.output.pop(0)

    def get_shell_msg(self, timeout):
        return self.msg("execute_reply", status="error" if mode()=="output_error" else "ok")

    def stop_channels(self):
        record("disconnect")
        if mode() == "blocked_stop":
            time.sleep(30)
"""


class AssignmentFixture:
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pkg = root / "colab_cli"
        pkg.mkdir()
        (pkg / "__init__.py").write_text(_FAKE_ASSIGNMENTS)
        for module in ("state", "runtime", "contents", "common"):
            (pkg / (module + ".py")).write_text("from . import *")
        manager = root / "jupyter_kernel_client"
        manager.mkdir()
        (manager / "__init__.py").touch()
        self.http = manager / "manager.py"
        self.http.write_text(_FAKE_MANAGER)
        (manager / "wsclient.py").write_text(_FAKE_WS)
        self.sessions = pkg / "sessions"
        self.sessions.write_text('{"first":{"endpoint":"web-a","kernel_id":"obsolete"},"second":{"endpoint":"web-a","kernel_id":"notebook"}}')
        self.reset_state()
        self.events = pkg / "events"
        self.exe = root / "colab"
        self.exe.write_text(f"#!{sys.executable}\n")
        self.local = root / "input"
        self.local.write_text("synthetic")
        self.enterContext(mock.patch.object(CC, "MIN_INTERVAL", 0))
        fixtures.isolate_colab_proxy(self)

    def reset_state(self):
        fixtures.isolated(self)

    def child(self, argv, timeout, stdin):
        self.assertEqual(argv[0], sys.executable)
        self.assertNotIn("web-a", str(argv))
        self.assertNotIn("proxy-fixture", str(argv) + stdin)
        args = list(argv)
        args[-1] = f"import sys; sys.path.insert(0, {str(self.exe.parent)!r})\n" + args[-1]
        result = CC.transport(args, timeout, stdin, env={"COLAB_CLI_REQUEST_TIMEOUT": "17"})
        self.assertNotIn("fixture.invalid", str(result))
        self.assertNotIn("proxy-fixture", str(result))
        self.assertNotIn("colab-runtime-proxy-token", str(result))
        return result

    def call(self, action, *extra, source=None, endpoint="web-a", timeout=10, entry=""):
        if source:
            self.events.with_name("mode").write_text(source)
        argv = [str(self.exe), "--config", "demo", "--auth", "adc", action, *extra]
        return CC.colab(self.child, argv, timeout, source, endpoint=endpoint, entry=entry)

    def wait_deleted(self):
        until = time.monotonic() + 6
        while "DELETE" not in self.events.read_text() and time.monotonic() < until:
            threading.Event().wait(.02)
        self.assertEqual([x for x in self.events.read_text().splitlines() if x.startswith("DELETE")],
                         ["DELETE /api/kernels/control"])


class ColabEndpointTest(AssignmentFixture, LargeTest):
    def test_control_kernel_shutdown(self):
        for source, expected in (("safe", (0, "safe", "")), ("timeout", (1, "", "timeout")),
                                 ("retry", (1, "", "timeout")),
                                 ("handshake", (1, "", "timeout")), ("error", (1, "", "调用失败")),
                                 ("interrupt", (1, "", "调用失败")), ("output_error", (1, "", "调用失败")),
                                 ("echo", (1, "", "调用失败"))):
            with self.subTest(source=source):
                self.reset_state()
                self.events.write_text("")
                result = self.call("exec", "--timeout", "9", source=source)
                self.assertEqual(self.events.read_text().splitlines(),
                                 ["POST /api/kernels", "disconnect", "DELETE /api/kernels/control"])
                self.assertEqual(result, expected)

    def test_control_kernel_outer_timeout(self):
        for source in ("blocked", "blocked_stop"):
            with self.subTest(source=source):
                self.reset_state()
                self.events.write_text("")
                result = self.call("exec", "--timeout", "9", source=source, timeout=2)
                self.wait_deleted()
                self.assertEqual(result, (-1, "", "timeout") if source == "blocked" else (0, source, ""))
                self.assertIn("POST /api/kernels", self.events.read_text())

    def test_control_kernel_delete_recovery(self):
        from labmon import colab_kernel_ledger as ledger
        for source in ("404", "410", "503", "delete_timeout"):
            with self.subTest(source=source):
                self.reset_state()
                self.events.write_text("")
                self.assertEqual(self.call("exec", "--timeout", "9", source=source), (0, source, ""))
                self.assertEqual(self.events.read_text().splitlines(),
                                 ["POST /api/kernels", "disconnect", "DELETE /api/kernels/control"])
                with ledger.locked(ledger.digest("web-a")) as book:
                    self.assertEqual(book.record.state, "empty" if source in ("404", "410") else "delete_pending")

    def test_external_kernel_only_disconnects(self):
        original = self.sessions.read_bytes()
        for source in ("safe", "timeout", "interrupt"):
            with self.subTest(source=source):
                self.reset_state()
                self.events.write_text("")
                result = self.call("exec", "-s", "second", "--timeout", "9", source=source)
                self.assertEqual(result[0], int(source != "safe"))
                self.assertEqual(self.sessions.read_bytes(), original)
                self.assertNotIn("notebook", self.events.read_text())
                self.wait_deleted()

    def test_list_exec_upload_and_stop(self):
        from labmon import colab_host
        _, listing, _ = self.call("sessions", endpoint="")
        sessions, err = colab_host.parse_colab_sessions(listing)
        self.assertIsNone(err)
        self.assertEqual([s["endpoint"] for s in sessions], ["web-ab", "web-a"])
        self.assertEqual(self.call("exec", "--timeout", "9", source="safe"), (0, "safe", ""))
        self.assertEqual(self.call("upload", str(self.local), "/content/test"), (0, "", ""))
        self.assertEqual(self.call("stop"), (0, "", ""))

    def test_absent_endpoint_and_redaction(self):
        for action in ("exec", "upload", "stop"):
            rc, out, err = self.call(action, endpoint="web")
            self.assertNotEqual(rc, 0)
            self.assertEqual(CC.classify_error(err, command=action), "reclaimed")
            self.assertFalse(out)
        for result in (self.call("upload", str(self.local), "fail"), self.call("exec", "--timeout", "9", source="echo")):
            self.assertEqual(result, (1, "", "调用失败"))
