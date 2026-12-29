"""离线模拟 Windows 任务计划程序，启动器仅执行合成子进程。"""
import io
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from unittest import mock

from labmon import colab_host as host, colab_host_win as win
from tests import fixtures
from tests.sizes import MediumTest


class WindowsHostTest(MediumTest):
    pool = "colab:demo"
    token = "lmcp_synthetic"

    def setUp(self):
        self.root = fixtures.isolated(self)
        self.enterContext(mock.patch.dict(os.environ, LABMON_CONFIG_DIR=str(self.root / "私有 配置"),
                                          XDG_DATA_HOME=str(self.root), LABMON_OS="windows"))
        self.enterContext(mock.patch.object(sys, "platform", "win32"))
        self.enterContext(mock.patch.object(sys, "executable", str(self.root / "python.exe")))
        (self.root / "pythonw.exe").touch()
        (self.root / "python.exe").touch()
        self.enterContext(mock.patch.object(win.dist, "installed", return_value=False))
        self.enterContext(mock.patch.object(host.DriveSetup, "probe", return_value={}))
        self.enterContext(mock.patch.object(host.CC, "probe_colab_cli_version", return_value=(None, None)))
        self.enterContext(mock.patch.object(win.agent, "_run_child", side_effect=self.command))
        self.info = host.host_service_paths(self.pool)
        self.script = self.info["launcher"]
        self.task = None
        self.xml = ""
        self.actions = []

    def command(self, argv, **kwargs):
        self.assertNotIn(self.token, repr(argv))
        cmd, action = argv[:2]
        rc, out = 0, ""
        if cmd == "whoami":
            out = '"demo","S-1-5-21-1001"'
        elif cmd == "icacls":
            self.assertEqual(Path(action).read_bytes(), b"")
            self.assertIn("/inheritance:r", argv)
        elif cmd == "powershell.exe":
            self.assertIn(self.info["task_name"], argv[-1])
            rc, out = (2, "") if self.task is None else (0, json.dumps(self.task))
        else:
            self.assertEqual(cmd, "schtasks")
            self.assertEqual(argv[2:4], ["/TN", self.info["task_name"]])
            self.actions.append(action)
            if action == "/Create":
                self.assertIn("/F", argv)
                self.xml = Path(argv[5]).read_text(encoding="utf-16")
                self.task = dict(state=3, description=win._DESCRIPTION, args=subprocess.list2cmdline([str(self.script)]), count=1, autostart=True)
            elif action == "/Delete":
                self.task = None
            else:
                self.task["state"] = 4 if action == "/Run" else 3
        return subprocess.CompletedProcess(argv, rc, out, "")

    def install(self, *, colab_auth=None):
        return host.install_service(
            pool_id=self.pool, urls=[], token=self.token,
            colab_bin="D:/合成 CLI/colab.exe", colab_auth=colab_auth,
        )

    def test_install_persists_colab_auth_in_launcher_args(self):
        self.install(colab_auth="ADC")
        args = win._args(self.script)
        idx = args.index("--colab-auth")
        self.assertEqual(args[idx:idx + 2], ["--colab-auth", "adc"])

    def test_cli_lifecycle_and_reinstall(self):
        self.assertFalse(host.service_status(self.pool)["installed"])
        result = self.install()
        self.assertEqual(result["manager"], "schtasks")
        self.assertIn("pythonw.exe", self.xml)
        self.assertIn("<LogonTrigger>", self.xml)
        self.assertIn("IgnoreNew", self.xml)
        source = self.script.read_text(encoding="utf-8")
        self.assertNotIn(self.token, source + self.xml + repr(result))
        self.assertIn("--token-file", source)
        self.assertEqual(host._installed_service_colab_bin(self.script, "schtasks"), "D:/合成 CLI/colab.exe")
        self.install()
        self.info["pid_file"].write_text("[123, 456]", encoding="utf-8")
        with (mock.patch.object(win.osutil, "win_proc_start_ft", return_value=456),
              mock.patch.object(win.osutil, "is_pid_alive", return_value=True),
              mock.patch.object(sys, "stdout", new_callable=io.StringIO) as output):
            self.assertEqual(host.host_cli(["status", "--pool", self.pool, "--json"]), 0)
            st = json.loads(output.getvalue())
        self.assertEqual((st["pid"], st["state"], st["manager"]), (123, "running", "schtasks"))
        self.assertTrue(st["autostart"] and st["installed"] and st["running"])
        self.assertEqual(st["task_name"], self.info["task_name"])
        self.assertEqual(st["log"], str(self.script.with_suffix(".log")))
        with mock.patch.object(win.osutil, "win_proc_start_ft", return_value=457):
            self.assertFalse(host.service_status(self.pool)["running"])
            host.uninstall_service(self.pool)
        host.uninstall_service(self.pool)
        self.assertEqual(self.actions, ["/Create", "/Run", "/End", "/Create", "/Run", "/End", "/Delete"])
        self.assertFalse(self.script.exists())
        self.assertTrue(Path(result["token_file"]).is_file())

    def test_disabled_task_and_failed_delete(self):
        self.install()
        self.task.update(state=1, autostart=False)
        status = host.service_status(self.pool)
        self.assertTrue(status["installed"])
        self.assertFalse(status["running"] or status["autostart"])
        self.assertEqual(status["state"], "disabled")
        with mock.patch.object(win.agent, "_win_task", return_value=(1, "", "拒绝访问")):
            with self.assertRaisesRegex(RuntimeError, "/Delete 失败（退出码 1）：拒绝访问.*管理员身份打开 PowerShell"):
                host.uninstall_service(self.pool)
        self.assertTrue(self.script.is_file())

    def test_task_errors_preserve_output_and_hint_only_for_denial(self):
        with mock.patch.object(win.agent, "_win_task", return_value=(5, " Access is denied.\n", "")):
            with self.assertRaisesRegex(RuntimeError, "/Create 失败（退出码 5）：Access is denied.*管理员身份打开 PowerShell"):
                self.install()
        for out, err, denied in [("忽略", "拒绝访问", True), ("0X80070005", "", True), ("服务不可用", "", False)]:
            with self.subTest(out=out), mock.patch.object(win.agent, "_run_win_cmd", return_value=(1, out, err)):
                with self.assertRaises(RuntimeError) as caught:
                    host.service_status(self.pool)
                message = str(caught.exception)
                self.assertIn("查询 Windows 计划任务失败（退出码 1）：" + (err or out), message)
                self.assertEqual("管理员身份打开 PowerShell" in message, denied)

    def test_foreign_task_and_script_are_untouched(self):
        self.task = dict(count=1, description="其他", args="other.pyw", state=4)
        for operation in (self.install, lambda: host.uninstall_service(self.pool)):
            with self.assertRaisesRegex(RuntimeError, "同名计划任务"):
                operation()
        self.task = None
        self.script.write_text("pass", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "同名启动脚本"):
            host.uninstall_service(self.pool)
        self.assertEqual(self.script.read_text(encoding="utf-8"), "pass")
        self.assertEqual(self.actions, [])

    def test_acl_failure_never_publishes_token(self):
        with mock.patch.object(win.agent, "_secure_win_file", side_effect=RuntimeError("权限不足")):
            with self.assertRaises(RuntimeError):
                self.install()
        self.assertFalse(host.default_host_token_path(self.pool).exists())
        self.assertFalse(self.actions)

    def test_launcher_follows_update_without_reopening_fixed_exe(self):
        self.install()
        folder = win.dist.fixed_entry().parent
        folder.mkdir(parents=True)
        (folder / "labmon.exe").touch()
        roots = []
        for name in ("old", "new"):
            root = self.root / name / "Lib/site-packages"
            (root / "labmon").mkdir(parents=True)
            (root / "labmon/labmon_agent.py").touch()
            roots.append(str(root))

        def point(name):
            (folder / win.dist.WIN_TARGET_MARK).write_text(str(self.root / name / "Scripts/labmon.exe"), encoding="utf-8")

        def child(root, args, output):
            self.assertNotIn(self.token, args)
            self.assertEqual(args[:3], ["colab", "host", "run"])
            output.write("启动\n")
            output.flush()
            point("new")
            return win.RELOAD if root == roots[0] and run.call_count == 1 else 0

        point("old")
        with (mock.patch.object(win, "run_child", side_effect=child) as run,
              mock.patch.object(sys, "path", sys.path.copy()), mock.patch.object(sys, "stdout"),
              mock.patch.object(sys, "stderr"), self.assertRaises(SystemExit) as end):
            runpy.run_path(str(self.script))
        self.assertEqual(end.exception.code, 0)
        self.assertEqual([c.args[0] for c in run.call_args_list], roots)
        self.assertEqual(self.info["log"].read_text(encoding="utf-8"), "启动\n启动\n")

    def test_child_bound_before_resume_and_no_console(self):
        with (mock.patch.object(sys, "executable", str(self.root / "pythonw.exe")),
              mock.patch.object(win.osutil, "WinJob") as job, mock.patch.object(subprocess, "Popen") as spawn,
              mock.patch.object(win.osutil, "resume_process_threads") as resume,
              mock.patch.dict(os.environ, LABMON_COLAB_HOST_TOKEN=self.token)):
            proc = spawn.return_value.__enter__.return_value
            proc.wait.return_value = win.RELOAD
            self.assertEqual(win.run_child(str(self.root), ["colab"], io.StringIO()), win.RELOAD)
            job.return_value.assign.assert_called_once_with(pid=proc.pid)
            resume.assert_called_once_with(proc.pid)
            job.return_value.close.assert_called_once()
            self.assertEqual(spawn.call_args.args[0][0], str(self.root / "python.exe"))
            kw = spawn.call_args.kwargs
            self.assertTrue(kw["creationflags"] & win.osutil.CREATE_NO_WINDOW)
            self.assertTrue(kw["creationflags"] & win.osutil.CREATE_SUSPENDED)
            self.assertNotIn("LABMON_COLAB_HOST_TOKEN", kw["env"])
            self.assertEqual(kw["env"][win.SUPERVISED], "1")
