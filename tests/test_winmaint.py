"""只验证固定协议、模拟回执与停服握手。不调用 Windows 或 systemd。"""
import ast
import json
from pathlib import Path
import re
import runpy
from unittest import mock

from labmon import hostcheck, lease, overview, state, winmaint as W
from labmon.worker import core
from tests import fixtures
from tests.sizes import MediumTest, SmallTest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "tools/win"
T = 1800000000


class Wire(SmallTest):
    def test_exact_request(self):
        script = (SCRIPTS / "labmon-win-maint.ps1").read_text(encoding="utf-8-sig")
        pattern = re.search(r"\$pattern = '([^']+)'", script)[1].replace(r"\z", r"\Z")
        for action in ("install_and_reboot", "refresh_pause"):
            req = W.ticket(action, T)
            self.assertEqual(req["expires_at"], T + 300)
            wire = json.dumps(req, separators=(",", ":"))
            self.assertRegex(wire, pattern)
            for bad in (wire[:-1] + ',"pause_days":35}', wire.replace("true", "1"), wire.replace("35}", "36}"),
                        wire[:-1] + ',"path":"x"}', wire.replace(action, "other"), wire.replace(req["nonce"], "x")):
                self.assertNotRegex(bad, pattern)
        with self.assertRaises(ValueError):
            W.ticket("run", T)

    def test_executor_boundaries(self):
        script = (SCRIPTS / "labmon-win-maint.ps1").read_text(encoding="utf-8-sig")
        self.assertEqual(script.count("Restart-Computer"), 1)
        self.assertLess(script.index("Read-Inbox 'stopped.json'"), script.index("Restart-Computer"))
        self.assertLess(script.index("Save-Phase $Tx 'rebooting'"), script.index("Restart-Computer"))
        self.assertIn("Type='Software'", script)
        for key in ("FlightSettingsMaxPauseDays", "PauseUpdatesStartTime", "PauseUpdatesExpiryTime",
                    "PauseFeatureUpdatesStartTime", "PauseFeatureUpdatesEndTime",
                    "PauseQualityUpdatesStartTime", "PauseQualityUpdatesEndTime"):
            self.assertEqual(script.count(key + "="), 1)
        for bad in ("Invoke-Expression", "Start-Process", "AcceptEula", "AUOptions"):
            self.assertNotIn(bad, script)
        setup = (SCRIPTS / "install-win-maint-task.ps1").read_text(encoding="utf-8-sig")
        for key in ("ReparsePoint", "SetAccessRuleProtection", "GetOwner", "IgnoreNew", "AtStartup", "SYSTEM"):
            self.assertIn(key, setup)
        self.assertNotIn("Restart-Computer", (SCRIPTS / "labmon-wu.ps1").read_text(encoding="utf-8-sig"))

    def test_worker_read_only_outbox(self):
        setup = (SCRIPTS / "install-win-maint-task.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("[string]$WorkerSid = ''", setup)
        self.assertIn("if ($Mode -eq 'outbox' -and $worker)", setup)
        self.assertIn("::new($worker,'ReadAndExecute',$both,'None','Allow')", setup)
        self.assertEqual(setup.count("::new($worker,"), 1)

    def test_task_launch_and_encoding(self):
        setup = (SCRIPTS / "install-win-maint-task.ps1").read_text(encoding="utf-8-sig")
        self.assertIn(r"-ExecutionPolicy Bypass -File C:\ProgramData\labmon-maint\bin\labmon-win-maint.ps1'", setup)
        self.assertIn("[IO.File]::ReadAllText($src.FullName", setup)
        self.assertIn("[IO.File]::WriteAllText($tmp,$scriptText,[Text.UTF8Encoding]::new($true))", setup)
        self.assertIn(r'[IO.File]::Move($tmp,"$root\bin\labmon-win-maint.ps1")', setup)

    def test_console_user_install(self):
        setup = (SCRIPTS / "install-win-maint-task.ps1").read_text(encoding="utf-8-sig")
        script = (SCRIPTS / "labmon-win-maint.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("[string]$AllowConsoleUser = ''", setup)
        self.assertLess(setup.index("if (!(Test-ConsoleUserName $AllowConsoleUser))"), setup.index("New-ProtectedDirectory"))
        self.assertIn("if (Test-ConsoleUserName $name)", script)
        self.assertIn(r"$Name -cmatch '^[A-Za-z0-9._-]{1,64}\z'", script)
        self.assertIn("$Name -notin @('administrator','system','local service','network service','trustedinstaller')", script)
        path = r'"$root\state\allow_console_user.txt"'
        self.assertIn("Join-Path $root 'state/allow_console_user.txt'", script)
        self.assertLess(setup.index(r"""New-ProtectedDirectory "$root\state" 'private'"""), setup.index(path))
        self.assertIn("if ($Mode -ne 'private')", setup)
        self.assertIn("if ($AllowConsoleUser) {\n  [IO.File]::WriteAllText($allowPath,$AllowConsoleUser,"
                      "[Text.UTF8Encoding]::new($false))\n} else {\n  [IO.File]::Delete($allowPath)", setup)

    def test_console_idle(self):
        script = (SCRIPTS / "labmon-win-maint.ps1").read_text(encoding="utf-8-sig")
        self.assertNotIn("GetLastInputInfo", script)
        idle = script.split("function Get-ConsoleIdleSeconds {")[1].split("function Assert-Unattended")[0]
        for part in ("uint id = WTSGetActiveConsoleSessionId()", "id == 0xFFFFFFFF", "WTSSessionInfo = 24",
                     "WTSQuerySessionInformationW(IntPtr.Zero, id, WTSSessionInfo", "bytes < Marshal.SizeOf(typeof(WTSINFOW))",
                     "SizeConst = 32)] public string WinStationName", "SizeConst = 17)] public string Domain",
                     "SizeConst = 21)] public string UserName", "ConnectTime, DisconnectTime, LastInputTime, LogonTime, CurrentTime",
                     "info.CurrentTime <= 0", "info.LastInputTime == 0 ? info.LogonTime : info.LastInputTime",
                     "start <= 0", "(info.CurrentTime - start) / 10000000", "catch { return -1 }"):
            self.assertIn(part, idle)
        self.assertIn("WTSFreeMemory(buffer)", idle.split("finally {")[1])

    def test_console_guard(self):
        script = (SCRIPTS / "labmon-win-maint.ps1").read_text(encoding="utf-8-sig")
        guard = script.split("function Assert-Unattended {")[1].split("\n}")[0]
        rdp, console = guard.split("$allow = Get-AllowConsoleUser")
        self.assertRegex(rdp, r"Get-CimAssociatedInstance[^\n]+\n\s+throw 'interactive session active'")
        self.assertNotIn("return", rdp)
        self.assertIn("if (!$allow)", console)
        self.assertIn(r"$user -replace '^[^\\]+\\',''", console)
        self.assertIn("Get-CimInstance Win32_Process -Filter \"Name='explorer.exe'\"", console)
        owners, idle = console.split("foreach ($process in $explorers) {")[1].split("\n  }", 1)
        self.assertIn("Invoke-CimMethod -InputObject $process -MethodName GetOwner -ErrorAction Stop", owners)
        self.assertIn("catch { throw 'interactive session active' }", owners)
        self.assertIn("$owner.ReturnValue -ne 0", owners)
        self.assertIn("[string]::Equals($owner.User,$allow,[StringComparison]::OrdinalIgnoreCase)", owners)
        self.assertIn("(Get-ConsoleIdleSeconds) -lt 1800", idle)
        self.assertIn("if ($why -eq 'interactive session active') { $why = 'interactive' }", script)

    def test_rdp_requires_process(self):
        script = (SCRIPTS / "labmon-win-maint.ps1").read_text(encoding="utf-8-sig")
        guard = script.split("function Assert-Unattended {")[1].split("\n}")[0]
        self.assertIn("(Get-CimInstance Win32_ComputerSystem).UserName", guard)
        self.assertIn("Get-Process -Name explorer", guard)
        self.assertIn("foreach ($session in Get-CimInstance Win32_LogonSession -Filter 'LogonType=10')", guard)
        self.assertIn("if (Get-CimAssociatedInstance -InputObject $session -ResultClassName Win32_Process", guard)


class LocalTask(MediumTest):
    def setUp(self):
        self.root = fixtures.isolated(self)
        self.enterContext(mock.patch.object(W, "ROOT", self.root))
        self.enterContext(mock.patch.object(W.util, "now", return_value=T))
        self.req = W.ticket("refresh_pause", T)
        self.n = self.req["nonce"]

    def test_binding(self):
        w = dict(win_ok=True, boot=T - 100, name="desktop")
        h = dict(status=dict(boot_id="boot", host="local"))
        cap = dict(host="local", name="desktop", boot=T-100, version=1, at=T)
        state.save_json(self.root / "outbox/capability.json", cap)
        with mock.patch.object(hostcheck, "enabled", return_value=True), mock.patch.object(W, "boot_id", return_value="boot"):
            self.assertTrue(W.ready("local", h, w, T))
            self.assertFalse(W.ready("local", h, w, T+181))
            self.assertFalse(W.ready("remote", h, w, T))
            self.assertFalse(W.ready("local", h, dict(w, boot=T), T))
            h["status"]["boot_id"] = "other"
            self.assertFalse(W.ready("local", h, w, T))

    def test_cross_account_binding(self):
        w = dict(win_ok=True, boot=T-100, name="desktop")
        proof = dict(host="local", name="desktop", boot=T-100, probe="ab"*16)
        path = self.root / "outbox/capability.json"
        cap = dict(proof, version=1, at=T)
        state.save_json(path, cap)
        st = dict(host="local", boot_id="worker", win_maint_cap=proof)
        with mock.patch.object(hostcheck, "enabled", return_value=True), mock.patch.object(W, "boot_id", return_value="board"):
            for raw in (json.dumps(st), dict(status=st)):
                h = overview._host_entry(dict(id="local"), raw, None, False, None, self.root, T)
                self.assertTrue(W.ready("local", h, w, T))
            self.assertFalse(W.ready("local", h, w, T+181))
            for bad in (None, {}, dict(proof, probe="ac"*16), dict(proof, boot=T-101),
                        dict(proof, name="other"), dict(proof, host="remote"), dict(proof, boot=float(T-100))):
                h["status"]["win_maint_cap"] = bad
                self.assertFalse(W.ready("local", h, w, T))
            for probe in ("AB"*16, "a"*31, "x"*32, None):
                state.save_json(path, dict(cap, probe=probe))
                h["status"]["win_maint_cap"] = dict(proof, probe=probe)
                self.assertFalse(W.ready("local", h, w, T))
            path.unlink()
            h["status"]["win_maint_cap"] = proof
            self.assertFalse(W.ready("local", h, w, T))

    def test_worker_status_only_on_wsl(self):
        path = self.root / "capability.json"
        proof = dict(host="local", name="desktop", boot=T-100, probe="ab"*16)
        state.save_json(path, dict(proof, version=1, at=T))
        m = fixtures.worker_module(self.root)
        with mock.patch.object(m.core, "WIN_MAINT_CAP", path), mock.patch("subprocess.run", side_effect=OSError):
            worker = m.Worker("local", standalone=True)
            Path(worker.p.status).parent.mkdir(parents=True, exist_ok=True)
            worker.info = dict(os="linux", mem=dict(limit=64., used=8., anon=4.), gpus=[], cpus=16, cpu_quota=16.)
            for wsl in (True, False):
                worker.info["wsl"] = wsl
                worker.write_status([], [], {"tags": {}}, {"cap": 3600, "hl": 3600, "w": {}}, {}, T)
                status = json.loads(Path(worker.p.status).read_text())
                if wsl:
                    self.assertEqual(status["win_maint_cap"], proof)
                else:
                    self.assertNotIn("win_maint_cap", status)

    def test_worker_capability(self):
        path = self.root / "capability.json"
        proof = dict(host="local", name="desktop", boot=T-100, probe="ab"*16)
        with mock.patch.object(core, "WIN_MAINT_CAP", path):
            self.assertIsNone(core._win_maint_cap("local"))
            data = json.dumps(dict(proof, version=1, at=T))
            path.write_bytes(data.encode().ljust(1024))
            self.assertEqual(core._win_maint_cap("local"), proof)
            self.assertIsNone(core._win_maint_cap("other"))
            for bad in (data.encode().ljust(1025), b"[]", b"{", b"\xff", json.dumps(dict(proof, probe="X"*32)).encode()):
                path.write_bytes(bad)
                self.assertIsNone(core._win_maint_cap("local"))

    def test_heartbeat_after_collection_started(self):
        w = dict(win_ok=True, boot=T-100, name="desktop")
        h = dict(status=dict(boot_id="boot", host="local"))
        cap = dict(host="local", name="desktop", boot=T-100, version=1, at=T+10)
        def read(*args):
            W.util.now.return_value = T+12
            return cap
        with mock.patch.object(hostcheck, "enabled", return_value=True), mock.patch.object(W, "boot_id", return_value="boot"), \
                mock.patch.object(state, "load_json", side_effect=read):
            self.assertTrue(W.ready("local", h, w, T))
            for cap["at"] in (T+13, T-169):
                self.assertFalse(W.ready("local", h, w, T))

    def test_stop_retry_checks_same_unit(self):
        state.save_json(self.root / "outbox/result.json", dict(nonce=self.n, phase="reboot_required"))
        with mock.patch.object(W.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="active")) as run:
            W.request_stop(self.n, retry=True)
            self.assertEqual(run.call_count, 1)
            self.assertIn("systemctl", run.call_args.args[0][0])
            self.assertIn(self.n, " ".join(run.call_args.args[0]))
            run.return_value = mock.Mock(returncode=3, stdout="inactive")
            W.request_stop(self.n, retry=True)
            self.assertEqual(run.call_count, 3)
            self.assertIn("systemd-run", run.call_args.args[0][0])
            self.assertIn(self.n, run.call_args.args[0])
            self.assertNotIn("--no-block", run.call_args.args[0])

    def test_outbox_and_request_evidence(self):
        e = dict(created_at=T-120, window_start=T)
        result = self.root / "outbox/result.json"
        state.save_json(result, dict(nonce="old", phase="completed", started_at=T-3600))
        self.assertFalse(W.conflicts(e))
        state.save_json(self.root / "inbox/request.json", self.req)
        self.assertTrue(W.conflicts(e))
        e.update(ticket_id=self.n, phase="installing")
        self.assertFalse(W.conflicts(e))
        for phase, conflict in (("accepted", True), ("installing", False), ("reboot_required", False)):
            state.save_json(result, dict(nonce=self.n, phase=phase))
            self.assertIs(W.conflicts(e), conflict)

    def test_receipts_and_lease(self):
        with self.assertRaises(ValueError):
            W.submit(self.req)
        lease.decide({}, [], T)
        self.assertTrue(lease.recent_primary(T))
        self.assertFalse(lease.recent_primary(T + lease.TTL))
        W.submit(self.req)
        self.assertEqual(state.load_json(self.root / "inbox/request.json", {}), self.req)
        with self.assertRaises(ValueError):
            W.submit(W.ticket("refresh_pause", T-W.TTL))
        r = dict(nonce=self.n, phase="completed", finished_at=T, old_boot=T-900, pause_verified=True, installed=0, reboot_required=False, failed=0)
        for patch in (dict(nonce="old"), dict(reboot_required=0), dict(failed=1), dict(phase="other")):
            state.save_json(self.root / "outbox/result.json", {**r, **patch})
            self.assertEqual(W.receipt(self.n), {})
        state.save_json(self.root / "outbox/result.json", r)
        self.assertEqual(W.receipt(self.n)["phase"], "completed")

    def test_stop_confirmation(self):
        helper = runpy.run_path(str(ROOT / "tools/wsl/maint-stop.py"))
        ctl = mock.Mock(side_effect=["", "active", "", "", "inactive", ""])
        ack = self.root / "inbox/stopped.json"
        with mock.patch.dict(helper["stop"].__globals__, {"control": ctl, "time": mock.Mock(time=lambda: T)}):
            helper["stop"](self.n)
            ctl.assert_not_called()
            state.save_json(self.root / "outbox/result.json", dict(nonce=self.n, phase="reboot_required"))
            helper["stop"](self.n)
            self.assertFalse(ack.exists())
            helper["stop"](self.n)
            self.assertEqual(state.load_json(ack, {}), {"nonce": self.n, "expires_at": T+60})
            ctl.assert_called_with("start")


class WorkerSyntax(MediumTest):
    def test_worker_py38(self):
        for path in (ROOT / "labmon/worker").rglob("*.py"):
            ast.parse(path.read_text(encoding="utf-8"), feature_version=(3, 8))
