"""托管供给端复用的远端脚本、旧命令迁移、会话保活与收尾。"""
from __future__ import annotations

import ast
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import fixtures as FX  # noqa: E402
from sizes import LargeTest, SmallTest  # noqa: E402

from labmon import __main__ as CLI  # noqa: E402
from labmon import client  # noqa: E402
from labmon import colab_launch as CL  # noqa: E402
from labmon import colab_relay as CR  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import labmon_ephemeral as LE  # noqa: E402


def _kernel(calls: list, *, fail=None):
    """本机 python 充当远端 kernel：记下每次 colab 调用（argv、stdin），stop 只记不跑；fail(argv, stdin) 为真时这次返回失败。"""
    def run(argv, timeout, stdin_text=None):
        argv = list(argv)
        calls.append((argv, stdin_text))
        if fail is not None and fail(argv, stdin_text):
            return 1, "", "WebSocketConnectionClosedException"
        if "stop" in argv:
            return 0, "stopped", ""
        return FX.colab_kernel(argv, timeout, stdin_text)
    return run


def _wait_detached(predicate, timeout: float) -> None:
    # 已脱离 kernel 的进程不是本进程的子进程，只能短轮询日志或存活状态。
    end = time.monotonic() + timeout
    while not predicate():
        left = end - time.monotonic()
        if left <= 0:
            raise TimeoutError("等待脱离 kernel 的进程更新状态超时")
        time.sleep(min(0.05, left))


class TestRemoteEntries(LargeTest):
    def test_launch_entries_are_labmon_ephemeral_code_py38_and_per_entry(self):
        """远端只送 labmon_ephemeral 里现成的 launch_detached / launch_check（按入口收齐），能在 3.8 上解析；relay 入口不被带上。"""
        for e in ("launch_detached", "launch_check"):
            src = CR.remote_source((e,))
            ast.parse(src, feature_version=(3, 8))
            self.assertIn(f"def {e}(", src)
            self.assertNotIn("def relay_probe(", src)
        self.assertIn("def _read_log_chunk(", CR.remote_source(("launch_check",)))
        self.assertNotIn("def launch_detached(", CR.build_remote_py_source("relay_probe", {}))
        launch_code = Path(CL.__file__).read_text(encoding="utf-8")
        for dup in ("start_new_session", "/proc/", "Popen"):
            self.assertNotIn(dup, launch_code, f"colab_launch.py 不应再写一份 {dup} 相关实现")

    def test_detached_child_survives_kernel_and_check_reads_marker_incrementally(self):
        with tempfile.TemporaryDirectory() as td:
            log = str(Path(td) / "l.log")
            calls: list = []
            self.enterContext(mock.patch.dict(os.environ, {"LABMON_STATE": td}))
            run = _kernel(calls)
            code = f"import sys,time; print('hello', flush=True); sys.stderr.write('x {LE.ONLINE_MARK} y\\n'); sys.stderr.flush(); time.sleep(2)"
            res = CR.exec_remote(run, "colab", "launch_detached", {"argv": [sys.executable, "-c", code], "log": log, "env": {"K_X": "1"}})
            self.assertNotIn("error", res)
            pid = res["pid"]
            _wait_detached(lambda: Path(log).is_file() and LE.ONLINE_MARK.encode() in Path(log).read_bytes(), 5.0)
            c1 = CR.exec_remote(run, "colab", "launch_check", {"pid": pid, "starttime": res["starttime"], "log": log, "tail": True})
            self.assertTrue(c1["alive"])                      # kernel 那次 exec 已结束，子进程还在
            self.assertTrue(c1["online"])
            self.assertIn("hello", c1["tail"])
            c2 = CR.exec_remote(run, "colab", "launch_check", {"pid": pid, "starttime": res["starttime"], "log": log,
                                                               "inode": c1["inode"], "offset": c1["offset"]})
            self.assertFalse(c2["online"])                    # 增量读：标记只认一次
            _wait_detached(lambda: not LE._is_target_alive(pid, res["starttime"]), 15.0)
            self.assertFalse(CR.exec_remote(run, "colab", "launch_check", {"pid": pid, "starttime": res["starttime"]})["alive"])
            bad = CR.exec_remote(run, "colab", "launch_detached", {"argv": ["run"], "log": log, "client_path": str(Path(td) / "none.py")})
            self.assertIn("远端没有 labmon 客户端", bad["error"])


    def test_online_mark_survives_big_log_and_split_between_checks(self):
        """审查 P2：标记之后又写了超过 1 MiB 也认得出（不截头丢标记）；标记恰好被两次核对切开也认得出。"""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "l.log"
            mark = LE.ONLINE_MARK.encode("ascii")
            log.write_bytes(b"start\n" + b"[labmon-ephemeral] " + mark + b" ok\n" + b"x" * (3 * 1024 * 1024) + b"\n")
            self.enterContext(mock.patch.dict(os.environ, {"LABMON_STATE": td}))
            run = _kernel([])
            c = CR.exec_remote(run, "colab", "launch_check", {"pid": os.getpid(), "log": str(log), "tail": True})
            self.assertTrue(c["online"])
            self.assertLessEqual(len(c["tail"]), LE.LAUNCH_TAIL_BYTES + 200)
            log.write_bytes(b"a" * 70000 + mark[:5])
            c1 = CR.exec_remote(run, "colab", "launch_check", {"pid": os.getpid(), "log": str(log)})
            self.assertFalse(c1["online"])
            with open(log, "ab") as fh:
                fh.write(mark[5:] + b" ok\n")
            c2 = CR.exec_remote(run, "colab", "launch_check", {"pid": os.getpid(), "log": str(log), "inode": c1["inode"], "offset": c1["offset"]})
            self.assertTrue(c2["online"])

    def test_split_matches_parser_for_every_valued_option(self):
        """审查 P2：launch 自己的每个带值选项（含 --server、--session 别名）后面的值都不会被当成远端子命令。"""
        for opt in ("-s", "--session", "--server", "--colab-config", "--colab-auth", "--colab-bin", "--client", "--log", "--cwd", "--wait"):
            self.assertEqual(CL.split_launch_argv([opt, "attach", "attach", "--project", "p"]), ([opt, "attach"], "attach", ["--project", "p"]), opt)
            self.assertEqual(CL.split_launch_argv([opt, "worker", "worker", "--project", "p"]), ([opt, "worker"], "worker", ["--project", "p"]), opt)
        self.assertEqual(CL.split_launch_argv(["--server=attach", "worker", "x"]), (["--server=attach"], "worker", ["x"]))


class TestRetiredLaunch(SmallTest):
    def test_legacy_commands_stop_before_remote_access(self):
        with mock.patch.object(CL.CR, "exec_remote") as remote, mock.patch.object(client, "call") as api:
            for args in ([], ["--help"], ["worker", "--token", "demo-secret"], ["-s", "demo", "attach"], ["--", "cmd"]):
                with self.subTest(args=args), redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(CLI.main(["colab", "launch", *args]), 2)
                    for hint in ("已停用", "labmon update", "labmon colab host install --pool colab:<你的账号>",
                                 "labmon queue new colab:<你的账号> jobs.txt", "labmon queue add colab:<你的账号> jobs.txt"):
                        self.assertIn(hint, err.getvalue())
                    self.assertNotIn("demo-secret", err.getvalue())
            remote.assert_not_called()
            api.assert_not_called()


class TestKeepaliveAndStop(SmallTest):
    def setUp(self):
        self.enterContext(mock.patch.object(CR.CC, "MIN_INTERVAL", 0))
        p = mock.patch.object(EP, "find_colab_bin", return_value="colab")
        p.start()
        self.addCleanup(p.stop)

    def _ka(self, results, **kw):
        it = iter(results)
        sleeps: list = []

        def fake_exec(runner, exe, entry, args, **k):
            self.assertEqual(entry, "launch_check")
            r = next(it)
            if isinstance(r, Exception):
                raise r
            return r

        with mock.patch.object(CR, "exec_remote", side_effect=fake_exec), redirect_stdout(io.StringIO()) as o, redirect_stderr(io.StringIO()) as e:
            rc = CL.keepalive_cli(pid=42, sleep=sleeps.append, **kw)
        return rc, sleeps, o.getvalue() + e.getvalue()

    def test_offline_does_not_consume_failures(self):
        offline = CR.ProbeError("本机离线", "offline")
        rc, sleeps, out = self._ka([offline, offline, {"alive": True}, {"alive": False}], max_fails=1)
        self.assertEqual(rc, 0)
        self.assertIn("等待网络恢复", out)

    def test_interval_floor_and_exit_when_process_ends(self):
        rc, sleeps, _ = self._ka([{"alive": True, "starttime": 7}, {"alive": True}, {"alive": False}], every=5)
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps, [CL.MIN_KEEPALIVE_S, CL.MIN_KEEPALIVE_S])

    def test_pid_not_running_at_start(self):
        rc, sleeps, out = self._ka([{"alive": False}])
        self.assertEqual(rc, 2)
        self.assertIn("不在跑", out)

    def test_unreachable_after_release_is_normal_end(self):
        err = CR.ProbeError("no runtime")
        with mock.patch.object(CL, "board_host_state", return_value="released") as m:
            rc, _, out = self._ka([{"alive": True}, err, err, err], project="proj-a", host_id="colab-1")
        self.assertEqual(rc, 0)
        m.assert_called_once_with("proj-a", "colab-1")
        self.assertIn("已释放", out)
        with mock.patch.object(CL, "board_host_state", return_value="down"):
            rc, _, out = self._ka([{"alive": True}, err, {"alive": True}, err, err, err], project="proj-a", host_id="colab-1", server="s9")
        self.assertEqual(rc, 3)
        self.assertIn("labmon colab stop -s s9", out)

    def test_board_host_state_reads_status_snapshot(self):
        snap = {"hosts": [{"id": "c1", "ephemeral": True, "ok": False, "released": True}, {"id": "c2", "ephemeral": True, "ok": True}]}
        with mock.patch.object(client, "call", return_value={"rc": 0, "data": snap}) as m:
            self.assertEqual(CL.board_host_state("p", "c1"), "released")
            self.assertEqual(CL.board_host_state("p", "c2"), "online")
            self.assertIsNone(CL.board_host_state("p", "c3"))
        self.assertEqual(m.call_args.args[:2], ("GET", "/api/project/p/status"))
        self.assertIsNone(CL.board_host_state(None, "c1"))
        with mock.patch.object(client, "call", side_effect=client.Unreachable("x")):
            self.assertIsNone(CL.board_host_state("p", "c1"))

    def test_stop_runs_colab_stop_then_syncs_after_stop(self):
        calls: list = []
        with mock.patch.object(EP, "sync_colab_usage", return_value=0) as sync, redirect_stdout(io.StringIO()):
            rc = CL.stop_cli(colab_config="/tmp/c.json", server="s1", runner=_kernel(calls))
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][0], ["colab", "--config", "/tmp/c.json", "stop", "-s", "s1"])
        sync.assert_called_once_with(colab_bin="colab", colab_config="/tmp/c.json", colab_auth=None, after_stop=True)
        with mock.patch.object(EP, "sync_colab_usage", return_value=0), redirect_stderr(io.StringIO()) as e:
            rc = CL.stop_cli(runner=_kernel([], fail=lambda a, s: True))
        self.assertEqual(rc, 3)
        self.assertIn("colab stop 返回 1", e.getvalue())

    def test_cli_dispatch(self):
        with mock.patch.object(CL, "keepalive_cli", return_value=0) as m:
            self.assertEqual(CLI.main(["colab", "keepalive", "--pid", "5", "-s", "s1", "--project", "p", "--host-id", "h", "--every", "120"]), 0)
        self.assertEqual((m.call_args.kwargs["pid"], m.call_args.kwargs["server"], m.call_args.kwargs["every"]), (5, "s1", 120.0))
        with mock.patch.object(CL, "stop_cli", return_value=0) as m:
            self.assertEqual(CLI.main(["colab", "stop", "--colab-config", "/c.json", "--colab-auth", "ADC"]), 0)
        self.assertEqual((m.call_args.kwargs["colab_config"], m.call_args.kwargs["colab_auth"]), ("/c.json", "adc"))
        with mock.patch.object(CL, "keepalive_cli", return_value=0) as m:
            self.assertEqual(CLI.main(["colab", "keepalive", "--pid", "5", "--colab-auth", "adc"]), 0)
        self.assertEqual(m.call_args.kwargs["colab_auth"], "adc")
        calls: list = []
        with mock.patch.object(EP, "sync_colab_usage", return_value=0) as sync, redirect_stdout(io.StringIO()):
            self.assertEqual(CL.stop_cli(colab_config="/tmp/c.json", colab_auth="ADC", server="s1", runner=_kernel(calls)), 0)
        self.assertEqual(calls[-1][0], ["colab", "--config", "/tmp/c.json", "--auth", "adc", "stop", "-s", "s1"])
        sync.assert_called_once_with(colab_bin="colab", colab_config="/tmp/c.json", colab_auth="adc", after_stop=True)
        self.assertEqual(CL.colab_flags("/tmp/c.json", "s1", "adc"), " --colab-config /tmp/c.json --colab-auth adc -s s1")
        self.assertEqual(CL.stop_cli(colab_auth="bad"), 2)
        self.assertEqual(CL.keepalive_cli(pid=5, colab_auth="bad"), 2)
        self.assertEqual(CL.split_launch_argv(["-s", "worker", "worker", "--project", "p"]), (["-s", "worker"], "worker", ["--project", "p"]))
        self.assertEqual(CL.split_launch_argv(["--wait", "9", "--", "python", "run"]), (["--wait", "9"], None, ["python", "run"]))


class TestSyncAfterStopHint(SmallTest):
    def test_after_stop_hint_says_stop_not_relay(self):
        self.enterContext(mock.patch.object(CR.CC, "MIN_INTERVAL", 0))
        self.enterContext(mock.patch.object(CR.CC, "_system_proxy", return_value={}))
        self.enterContext(mock.patch.object(EP, "read_drive_quota", return_value=None))
        proc = subprocess.CompletedProcess(["colab", "usage"], 0, stdout="Current balance: 10 CU\nUsage rate: 1.5 CU/hr\nActive assignments: 2\n", stderr="")
        for after_stop, want, unwanted in ((True, "逐个执行 labmon colab stop", "relay"), (False, "labmon colab relay -s <会话>", "逐个")):
            with mock.patch.object(EP, "find_colab_bin", return_value="colab"), mock.patch.object(EP.subprocess, "run", return_value=proc), \
                    mock.patch.object(client, "call", return_value={"ok": True, "online_count": 1}), redirect_stdout(io.StringIO()) as o:
                self.assertEqual(EP.sync_colab_usage(after_stop=after_stop), 0)
            self.assertIn(want, o.getvalue())
            self.assertNotIn(unwanted, o.getvalue())


if __name__ == "__main__":
    unittest.main()
