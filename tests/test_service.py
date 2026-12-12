"""服务托管的离线测试：launchd 与 systemd（#164）都不真调 launchctl、systemctl。

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.sizes import LargeTest, SmallTest  # noqa: E402
from labmon import service as S  # noqa: E402

_MGR = mock.patch.object(S, "MANAGER", "launchd")      # 下面 RestartTest 按 launchd 测（CI 在 Linux 上缺省是 systemd）


def setUpModule():
    _MGR.start()


def tearDownModule():
    _MGR.stop()


class RestartTest(SmallTest):
    def run_with(self, bootstrap_rcs: list[int]) -> list[list[str]]:
        calls, rcs = [], iter(bootstrap_rcs)

        def fake(*args, check=False):
            calls.append(list(args))
            rc = next(rcs) if args[0] == "bootstrap" else 0
            return subprocess.CompletedProcess(["launchctl", *args], rc, "", "Bootstrap failed: 5: Input/output error")

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(S, "PLIST", Path(d) / "x.plist"), mock.patch.object(S, "LOG", Path(d) / "x.log"), \
                mock.patch.object(S, "_launchctl", fake), mock.patch.object(S.time, "sleep"):
            S._write_and_restart({"port": 8765, "lan": False})
        return calls

    def test_retry_after_bootout_race(self):
        calls = self.run_with([5, 5, 0])                 # 旧进程没退完时 bootstrap 先失败两次
        self.assertEqual([c[0] for c in calls], ["bootout", "bootstrap", "bootstrap", "bootstrap"])

    def test_interval_in_plist(self):
        # service install --interval 写进 plist，再读回来；不给就不写
        import plistlib
        calls = []
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(S, "PLIST", Path(d) / "x.plist"), mock.patch.object(S, "LOG", Path(d) / "x.log"), \
                mock.patch.object(S, "_launchctl", lambda *a, check=False: calls.append(a) or subprocess.CompletedProcess(a, 0, "", "")):
            S._write_and_restart({"port": 8765, "lan": False, "interval": 45})
            args = plistlib.loads((Path(d) / "x.plist").read_bytes())["ProgramArguments"]
            self.assertEqual(args[args.index("--interval") + 1], "45")
            self.assertEqual(S._read()["interval"], 45)
            S._write_and_restart({"port": 8765, "lan": False, "interval": None})
            self.assertNotIn("--interval", plistlib.loads((Path(d) / "x.plist").read_bytes())["ProgramArguments"])

    def test_give_up(self):
        with self.assertRaises(SystemExit):
            self.run_with([5] * 10)

    def test_launchd_plist_has_no_malloc_arena_max(self):
        """macOS launchd 不写 Linux glibc 专用的 MALLOC_ARENA_MAX。"""
        import plistlib
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(S, "PLIST", Path(d) / "x.plist"), mock.patch.object(S, "LOG", Path(d) / "x.log"), \
                mock.patch.object(S, "_launchctl", lambda *a, check=False: subprocess.CompletedProcess(a, 0, "", "")):
            S._write_and_restart({"port": 8765})
            env = plistlib.loads((Path(d) / "x.plist").read_bytes()).get("EnvironmentVariables") or {}
            self.assertNotIn("MALLOC_ARENA_MAX", env)


class _SystemdFixture:
    """Linux 上用 systemd 用户单元托管（#164）：写单元、daemon-reload、enable、restart；参数原样读回；停掉删单元。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.calls = []
        self.rc = {}

        def fake(*args):
            self.calls.append(list(args))
            return subprocess.CompletedProcess(["systemctl", *args], self.rc.get(args[0], 0), "", "坏了")
        self.ps = [mock.patch.object(S, "MANAGER", "systemd"), mock.patch.object(S, "UNIT_FILE", d / "labmon.service"),
                   mock.patch.object(S, "LOG", d / "state" / "labmon.log"), mock.patch.object(S, "_systemctl", fake),
                   mock.patch.object(S, "linger_hint", lambda: None)]
        for p in self.ps:
            p.start()

    def tearDown(self):
        for p in reversed(self.ps):
            p.stop()
        self.tmp.cleanup()


class SystemdTest(_SystemdFixture, SmallTest):
    def test_unit_round_trip(self):
        """端口不写死：--port 8443 与公网端口写进 ExecStart= 再读回；项目不在参数里（#161）。
        ExecStart= 里含空格、%、$ 的参数按 systemd 规则转义并原样读回。"""
        S._write_and_restart({"port": 8443, "public_port": 18443, "interval": 45})
        self.assertEqual(self.calls, [["daemon-reload"], ["enable", S.UNIT], ["restart", S.UNIT]])
        text = S.UNIT_FILE.read_text()
        self.assertIn("Restart=always", text)
        self.assertIn(f"StandardOutput=append:{S.LOG}", text)
        self.assertNotIn(" -c ", text)
        self.assertTrue(S.installed())
        self.assertEqual(S._read(), {"port": 8443, "public_port": 18443, "interval": 45})
        py = "/x/100%/$HOME/a b/py"
        S.UNIT_FILE.write_text(S.unit_text([py, "-m", "labmon", "serve", "--port", "8443"]))
        self.assertIn("100%%/$$HOME", S.UNIT_FILE.read_text())
        self.assertEqual(S._args()[0], py)
        self.assertEqual(S._read(), {"port": 8443, "public_port": None, "interval": None})

    def test_quote_refused(self):
        with self.assertRaises(SystemExit):
            S.unit_text(['/a"b/python', "-m", "labmon", "serve"])

    def test_systemctl_failure_stops(self):
        self.rc["enable"] = 1
        with self.assertRaises(SystemExit) as c:
            S._write_and_restart({"port": 8443})
        self.assertIn("enable", str(c.exception))

    def test_restart_stop_and_later(self):
        S._write_and_restart({"port": 8443})
        self.calls.clear()
        self.assertEqual(S.restart(), 0)
        self.assertEqual(self.calls, [["restart", S.UNIT]])
        with mock.patch.object(S.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            S.restart_later(3)
        argv = run.call_args[0][0]
        self.assertEqual(argv[:3], ["systemd-run", "--user", "--on-active=3"])
        self.assertEqual(argv[-4:], ["systemctl", "--user", "restart", S.UNIT])
        with mock.patch.object(S.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "no bus")), self.assertRaises(OSError):
            S.restart_later()
        self.calls.clear()
        S.stop()
        self.assertEqual(self.calls, [["disable", "--now", S.UNIT], ["daemon-reload"]])
        self.assertFalse(S.installed())

    def test_unit_sets_malloc_arena_max(self):
        """#884：Linux systemd 单元默认写入 Environment=MALLOC_ARENA_MAX=2，不破坏 ExecStart 解析。"""
        self.assertEqual(S.DEFAULT_MALLOC_ARENA_MAX, 2)
        S._write_and_restart({"port": 8443})
        text = S.UNIT_FILE.read_text(encoding="utf-8")
        self.assertIn("Environment=MALLOC_ARENA_MAX=2\n", text)
        self.assertTrue(S._unit_has_arena_limit())
        self.assertEqual(S._read()["port"], 8443)

    def test_status_warns_legacy_unit_missing_arena_limit(self):
        """#884：旧 Linux 单元缺少 MALLOC_ARENA_MAX 时 status 提示重跑 install；注释行不算；drop-in 覆盖后不提示。"""
        import io
        legacy_unit = (
            "[Unit]\nDescription=labmon\n\n[Service]\n"
            "ExecStart=/usr/bin/python3.11 -u -m labmon serve --port 8443\n"
            "# Environment=MALLOC_ARENA_MAX=2\n"
            "Environment=PYTHONUNBUFFERED=1\n\n[Install]\nWantedBy=default.target\n"
        )
        S.UNIT_FILE.write_text(legacy_unit, encoding="utf-8")
        self.assertFalse(S._unit_has_arena_limit())

        def _run_status() -> str:
            buf = io.StringIO()
            with mock.patch.object(S, "_state", return_value=("active（running）", "123", "0", True)), \
                    mock.patch("labmon.projects.archived", return_value=set()), \
                    mock.patch("labmon.projects.registered", return_value=[]), \
                    mock.patch("sys.stdout", buf):
                rc = S.status()
            self.assertEqual(rc, 0)
            return buf.getvalue()

        out_old = _run_status()
        self.assertIn("MALLOC_ARENA_MAX", out_old)
        self.assertIn("labmon service install", out_old)

        # 通过 systemd drop-in 显式配置覆盖时识别已配置，不再误提示
        drop_dir = S.UNIT_FILE.parent / f"{S.UNIT}.d"
        drop_dir.mkdir(parents=True, exist_ok=True)
        (drop_dir / "10-override.conf").write_text("[Service]\nEnvironment = MALLOC_ARENA_MAX=4\n", encoding="utf-8")
        self.assertTrue(S._unit_has_arena_limit())
        self.assertNotIn("MALLOC_ARENA_MAX", _run_status())

        # 后加载的 drop-in 中若用 UnsetEnvironment 撤掉则重新提示（按 systemd 字典序生效）
        (drop_dir / "99-unset.conf").write_text("[Service]\nUnsetEnvironment=MALLOC_ARENA_MAX\n", encoding="utf-8")
        self.assertFalse(S._unit_has_arena_limit())
        (drop_dir / "99-unset.conf").unlink()

        # 删除 drop-in 并用新模板重写单元后不再提示
        (drop_dir / "10-override.conf").unlink()
        S._write_and_restart({"port": 8443})
        self.assertTrue(S._unit_has_arena_limit())
        self.assertNotIn("MALLOC_ARENA_MAX", _run_status())


class SystemdCliTest(_SystemdFixture, LargeTest):
    def test_install_updates_port_and_serve_rejects_config_flag(self):
        """#161 迁移已清理：service.install 直接按登记加载并更新端口；labmon serve -c 明确报错。"""
        import io
        from labmon import __main__ as M
        S._write_and_restart({"port": 8765, "public_port": 18765, "interval": 30})
        buf = io.StringIO()
        with mock.patch("labmon.projects.project_ids", return_value=["p1"]), mock.patch("sys.stdout", buf):
            self.assertEqual(S.install(8443, None, 0), 0)
        self.assertEqual(S._read(), {"port": 8443, "public_port": None, "interval": 30})
        self.assertIn("1 个项目", buf.getvalue())
        err = io.StringIO()
        with mock.patch("sys.stderr", err), self.assertRaises(SystemExit) as cm:
            M.main(["serve", "-c", "monitor.toml"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("serve 不再带 -c", err.getvalue())


class RestartLaterLaunchdTest(SmallTest):
    def test_detached_kickstart(self):
        """macOS：脱离本进程组的 sleep + kickstart -k（launchd 停服务只杀它的进程组）。"""
        with mock.patch.object(S.subprocess, "Popen") as po:
            S.restart_later(2)
        argv, kw = po.call_args
        self.assertIn("sleep 2; launchctl kickstart -k gui/", argv[0][2])
        self.assertTrue(kw["start_new_session"])
