"""常驻安装、注销与恢复。平台命令和进程状态均用合成值。"""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest import mock

from labmon import labmon_agent as agent, workerctl
from tests import fixtures
from tests.sizes import MediumTest, SmallTest


class UninstallTest(SmallTest):
    def setUp(self):
        self.home = fixtures.isolated(self, lan="on").resolve()
        self.enterContext(mock.patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                                         LOCALAPPDATA=str(self.home / "local"), XDG_DATA_HOME="",
                                         LABMON_OS=os.name, LABMON_AGENT_TOKEN=""))
        self.enterContext(mock.patch.object(sys, "stdout", io.StringIO()))
        self.log = self.enterContext(mock.patch.object(agent, "_log"))
        self.enterContext(mock.patch.object(agent.os, "getuid", return_value=501, create=True))
        self.calls = []
        self.fail = set()
        self.sid = "S-1-5-21-1001"
        self.xml = None
        self.enterContext(mock.patch.object(agent, "_run_child", side_effect=self.command))
        self.enterContext(mock.patch.object(agent, "_run_win_cmd", side_effect=self.windows))
        self.enterContext(mock.patch.object(agent, "_win_current_user", return_value=(None, self.sid)))
        self.enterContext(mock.patch.object(agent, "_win_service_python", return_value="python"))
        self.host = "test-a"
        self.args = argparse.Namespace(host=self.host, url="https://example.invalid/?key=private",
                                       token="synthetic", token_file=None, ca=None, interval=15,
                                       data_root=str(self.home / "data"), worker_home=str(self.home / "work"))
        self.path = agent._manifest_path(self.host)
        self.pid = os.getpid()
        self.group = "/user.slice/labmon-agent-test-a.service"

    def command(self, cmd, **kwargs):
        self.calls.append(cmd)
        out = ""
        if "show" in cmd:
            out = (f"MainPID={self.pid}\nControlGroup={self.group}\nDropInPaths=\n"
                   f"FragmentPath={getattr(self, 'fragment', self.paths['service'])}\nKillMode=process\n")
        if "print" in cmd:
            out = self.data()["install_id"]
        return subprocess.CompletedProcess(cmd, int(bool(set(cmd) & self.fail)), out, "")

    def windows(self, cmd, **kwargs):
        self.calls.append(cmd)
        if set(cmd) & self.fail:
            return 1, "", "Access is denied."
        if "/Create" in cmd:
            self.xml = Path(cmd[cmd.index("/XML") + 1]).read_text(encoding="utf-16")
        if "/Query" in cmd:
            return (0, self.xml, "") if self.xml else (1, "", "0x80070002")
        if "/Delete" in cmd:
            self.xml = None
        return 0, "", ""

    def install(self, platform="manual"):
        self.enterContext(mock.patch.object(sys, "platform", platform))
        self.assertEqual(agent._install_service(self.args), 0)
        self.paths = agent._owned_paths(self.host)
        self.identity = self.data()["install_id"]
        self.calls.clear()

    def data(self):
        return json.loads(self.path.read_bytes())

    def remove(self):
        return agent._uninstall_service(self.args, self_uninstall=True, install_id=self.identity)

    def failed_start(self, platform, command):
        self.enterContext(mock.patch.object(sys, "platform", platform))
        self.fail = {command}
        self.paths = agent._owned_paths(self.host)
        run = self.windows if platform == "win32" else self.command

        def check(cmd, **kwargs):
            if command in cmd:
                self.identity = self.data()["install_id"]
            return run(cmd, **kwargs)

        target = "_run_win_cmd" if platform == "win32" else "_run_child"
        with mock.patch.object(agent, target, side_effect=check):
            self.assertEqual(agent._install_service(self.args), 1)
        self.assertFalse(agent._resume_uninstall(self.host, self.identity))
        self.fail.clear()
        self.calls.clear()

    def test_windows_run_failure_keeps_registered_identity(self):
        self.failed_start("win32", "/Run")
        self.assertIn(self.identity, self.xml)
        self.assertEqual(agent._uninstall_service(self.args), 0)
        self.assertIsNone(self.xml)
        self.assertFalse(self.paths["token"].exists())

    def test_linux_restart_failure_keeps_unit_identity(self):
        self.failed_start("linux", "restart")
        self.pid, self.group = 0, ""
        with mock.patch.object(agent, "_proc_group", return_value="/shell"):
            self.assertEqual(agent._uninstall_service(self.args), 0)
        self.assertFalse(self.paths["service"].exists())
        self.assertEqual(self.calls[-1][2], "daemon-reload")

    def test_launchd_bootstrap_failure_keeps_plist_identity(self):
        self.failed_start("darwin", "bootstrap")
        with mock.patch.object(agent, "_run_child", side_effect=[
            subprocess.CompletedProcess([], 0, "", ""), subprocess.CompletedProcess([], 113, "", "")
        ]) as run:
            self.assertEqual(agent._uninstall_service(self.args), 0)
        self.assertEqual([c.args[0][1] for c in run.call_args_list], ["disable", "print"])
        self.assertFalse(self.paths["service"].exists())
        self.assertEqual(self.data()["uninstall_state"], "completed")

    def test_launchd_resume_after_bootout(self):
        self.install("darwin")
        self.assertEqual(self.remove(), 1)
        for rc, expected in ((1, 1), (0, 1), (113, 0)):
            with mock.patch.object(agent, "_run_child", return_value=subprocess.CompletedProcess(
                    [], rc, "other", "")) as run:
                self.assertEqual(agent._uninstall_service(self.args), expected)
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0][1], "print")
        self.assertEqual(self.data()["uninstall_state"], "completed")

    def test_windows_resume_after_delete(self):
        self.install("win32")
        agent._save_manifest(self.data(), uninstall_state="files_cleaned")
        self.assertEqual(agent._uninstall_service(self.args), 1)
        self.assertEqual(self.data()["last_error_code"], "task_present")
        self.xml = None
        self.assertEqual(agent._uninstall_service(self.args), 0)
        self.assertEqual([c[1] for c in self.calls], ["/Query", "/Query"])

    def test_linux_resume_after_failed_reload(self):
        self.linux()
        self.fail = {"daemon-reload"}
        with mock.patch.object(agent, "_proc_group", side_effect=[self.group, self.group, "/other"]):
            self.assertEqual(self.remove(), 1)
        self.assertEqual(self.data()["last_error_code"], "reload_failed")
        self.assertEqual(self.data()["uninstall_state"], "files_cleaned")
        self.assertFalse(self.paths["service"].exists())
        self.fail.clear()
        for pid, group, fragment in ((1, "", self.paths["service"]), (0, self.group, self.paths["service"]),
                                     (0, "", "/other.service")):
            self.pid, self.group, self.fragment = pid, group, fragment
            self.assertEqual(agent._uninstall_service(self.args), 1)
            self.assertEqual(self.calls[-1][2], "show")
        self.fragment = self.paths["service"]
        self.assertEqual(agent._uninstall_service(self.args), 0)
        self.assertEqual([cmd[2] for cmd in self.calls[-2:]], ["show", "daemon-reload"])
        self.assertEqual(self.data()["uninstall_state"], "completed")

    def test_install_reinstall_and_stale_request(self):
        self.install("linux")
        initial = self.data()
        self.assertTrue(initial["owned_files"]["token"]["created"])
        self.assertEqual(initial["uninstall_state"], "active")
        self.assertEqual(initial["service_kind"], "systemd_user")
        for secret in (self.args.token, "private", str(self.home), "https://"):
            self.assertNotIn(secret, self.path.read_text(encoding="utf-8"))
        self.install("linux")
        self.assertNotEqual(initial["install_id"], self.identity)
        self.assertFalse(self.data()["owned_files"]["token"]["created"])
        self.assertEqual(agent._uninstall_service(self.args, self_uninstall=True, install_id=initial["install_id"]), 1)
        self.assertIn("install_mismatch", self.log.call_args.args[0])
        self.assertEqual(self.data()["uninstall_state"], "active")
        self.assertTrue(self.paths["token"].exists())
        self.assertFalse(self.calls)

    def test_missing_and_wrong_host(self):
        self.install()
        data = self.data()
        self.path.unlink()
        self.assertEqual(self.remove(), 1)
        self.assertIn("manifest_missing", self.log.call_args.args[0])
        self.assertFalse(agent._resume_uninstall(self.host))
        self.path.write_text(json.dumps(dict(data, host_id="test-b")), encoding="utf-8")
        self.assertEqual(self.remove(), 1)
        self.assertIn("invalid_manifest", self.log.call_args.args[0])
        self.assertTrue(self.paths["token"].exists())

    def test_no_manifest_and_active_run_normally(self):
        for installed in (False, True):
            if installed:
                self.install()
            supervisor = agent._AgentSupervisor(dict(host_id=self.host, urls=[self.args.url], token="synthetic"))
            with mock.patch.object(supervisor, "_start", side_effect=supervisor.stop.set) as start:
                self.assertEqual(supervisor.run(), 0)
                start.assert_called_once()

    def test_custom_files_shared_script_and_exclusive_control_source(self):
        custom = self.home / "input"
        custom.write_text("synthetic", encoding="utf-8")
        self.args.token, self.args.token_file = None, str(custom)
        self.install("win32")
        store = agent._UpdateStore(self.host)
        store.install_id = self.identity
        store.recover(b"# test")
        other = agent._UpdateStore("test-b")
        other.recover(b"# test")
        shared = Path(agent._stable_agent_script_path())
        keep = [custom, shared, other.path, other.ledger, store.path.parent / "notes",
                Path(self.args.worker_home) / "hosts" / self.host / "worker.pid",
                Path(self.args.data_root) / "checkpoint", Path(agent._default_log_file_path(self.host))]
        for path in keep[4:]:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"keep")
        before = [path.read_bytes() for path in keep]
        self.assertEqual(self.remove(), 0)
        self.assertEqual([path.read_bytes() for path in keep], before)
        for path in (store.path, store.ledger, self.paths["token"]):
            self.assertFalse(path.exists())
        self.assertTrue(self.data()["shared_script"])

    def test_replaced_file_link_and_parent_link(self):
        self.install()
        token = self.paths["token"]
        token.write_bytes(b"changed")
        self.assertEqual(self.remove(), 1)
        self.assertEqual(self.data()["last_error_code"], "file_changed")
        other = token.rename(self.home / "keep")
        token.symlink_to(other)
        self.assertEqual(self.remove(), 1)
        self.assertEqual(self.data()["last_error_code"], "unsafe_path")
        self.assertTrue(token.is_symlink())
        token.unlink()
        moved = token.parent.rename(self.home / "moved")
        token.parent.symlink_to(moved, target_is_directory=True)
        self.assertEqual(self.remove(), 1)
        self.assertEqual(self.data()["last_error_code"], "unsafe_path")
        self.assertEqual(other.read_bytes(), b"changed")

    def test_manifest_link_or_injected_role_rejected(self):
        self.install()
        data = self.data()
        data["owned_files"]["../work"] = data["owned_files"]["token"]
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.remove(), 1)
        original = self.path.rename(self.home / "copy")
        self.path.symlink_to(original)
        self.assertEqual(self.remove(), 1)
        self.assertTrue(self.path.is_symlink())
        self.assertTrue(self.paths["token"].exists())

    def test_windows_self_never_stops_and_checks_absence(self):
        with mock.patch.object(agent, "_is_in_dist_versions", return_value=True):
            self.install("win32")
        with mock.patch.object(agent, "_stop_win_agent") as stop:
            self.assertEqual(self.remove(), 0)
            stop.assert_not_called()
        self.assertEqual([c[1] for c in self.calls], ["/Query", "/Delete", "/Query"])
        self.assertFalse(self.paths["launcher"].exists())
        self.assertEqual(self.data()["uninstall_state"], "completed")

    def test_windows_identity_and_permission(self):
        self.args.at_startup = True
        self.install("win32")
        xml = self.xml
        for wrong in (xml.replace(self.sid, "S-1-5-21-1002"), xml.replace("python", "other"),
                      xml.replace(self.identity, "0" * 32)):
            self.xml = wrong
            self.assertEqual(self.remove(), 1)
            self.assertEqual(self.data()["last_error_code"], "task_mismatch")
        self.assertFalse(any("/Delete" in c for c in self.calls))
        self.xml = xml
        self.fail.add("/Delete")
        self.assertEqual(self.remove(), 1)
        self.assertEqual(self.data()["last_error_code"], "task_permission")
        self.assertEqual(self.data()["uninstall_state"], "uninstalling")
        self.assertTrue(self.paths["token"].exists())
        self.assertEqual({c[0] for c in self.calls}, {"schtasks"})

    def test_windows_delete_requires_absence(self):
        self.install("win32")
        with mock.patch.object(agent, "_win_task", side_effect=[(0, self.xml, ""), (0, "", ""), (0, self.xml, "")]):
            self.assertEqual(self.remove(), 1)
        self.assertEqual(self.data()["last_error_code"], "task_present")
        self.assertTrue(self.paths["token"].exists())

    def test_windows_sharing_violation_bounded_helper(self):
        self.install("win32")
        locked = PermissionError("合成占用")
        locked.winerror = 32
        wait = mock.Mock(wraps=fixtures.Clock().advance)
        with (mock.patch.object(agent, "_clean_owned", side_effect=locked) as clean,
              mock.patch.object(agent, "_start_cleanup_helper") as start,
              mock.patch.object(agent, "_win_proc_start", return_value=22)):
            self.assertEqual(self.remove(), 1)
            self.assertEqual(self.data()["uninstall_state"], "autostart_disabled")
            self.assertGreater(self.data()["retry_at"], 0)
            self.assertEqual(agent._cleanup_after_exit(self.host, self.identity, 7, 21, sleep=wait), 1)
            start.assert_called_once()
            self.assertEqual(wait.call_args_list, [mock.call(n) for n in (2, 5, 15, 60, 300)])
            self.assertEqual(clean.call_count, 6)
        self.assertEqual(self.data()["retry_count"], 5)
        self.assertEqual(self.data()["retry_at"], 0)
        self.assertNotIn("合成占用", self.path.read_text(encoding="utf-8"))
        self.assertEqual(sum("/Delete" in c for c in self.calls), 1)

    def test_helper_waits_for_exit_and_rechecks_generation(self):
        self.install("win32")
        old = self.identity
        self.install("win32")
        wait = mock.Mock(wraps=fixtures.Clock().advance)
        with mock.patch.object(agent, "_win_proc_start", side_effect=[21, 21, 22]):
            self.assertEqual(agent._cleanup_after_exit(self.host, old, 7, 21, sleep=wait), 1)
            self.assertEqual(wait.call_count, 3)
        self.assertTrue(self.paths["token"].exists())
        self.assertFalse(self.calls)

    def test_launchd_self_defers_bootout_then_manual_finishes(self):
        self.install("darwin")
        self.assertEqual(self.remove(), 1)
        self.assertEqual(self.calls, [["launchctl", "disable", "gui/501/com.labmon.agent.test-a"]])
        self.assertEqual(self.data()["last_error_code"], "bootout_pending")
        self.assertFalse(self.paths["service"].exists())
        self.assertFalse(self.paths["token"].exists())
        self.assertEqual(agent.main(["uninstall", "--host", self.host]), 0)
        self.assertEqual(self.calls[-1][1], "bootout")
        self.assertEqual(self.data()["uninstall_state"], "completed")
        self.assertEqual(agent._install_service(self.args), 0)
        self.assertEqual([c[1] for c in self.calls[-3:]], ["bootout", "enable", "bootstrap"])

    def test_launchd_disable_enable_and_bootout_errors(self):
        self.install("darwin")
        self.fail = {"disable"}
        self.assertEqual(agent._uninstall_service(self.args), 1)
        self.assertTrue(self.paths["service"].exists())
        self.assertEqual(self.data()["last_error_code"], "disable_failed")
        self.fail = {"bootout"}
        self.assertEqual(agent._uninstall_service(self.args), 1)
        self.assertEqual(self.data()["last_error_code"], "bootout_failed")
        self.assertEqual(self.data()["uninstall_state"], "files_cleaned")
        self.fail = {"enable"}
        self.assertEqual(agent._install_service(self.args), 1)
        self.assertEqual(self.calls[-1][1], "enable")

    def test_changed_service_rejected_before_disable(self):
        for platform in ("darwin", "linux"):
            self.install(platform)
            self.paths["service"].write_bytes(b"other")
            self.assertEqual(self.remove(), 1)
            self.assertEqual(self.data()["last_error_code"], "file_changed")
            self.assertFalse(self.calls)
            self.assertTrue(self.paths["token"].exists())
            self.path.unlink()

    def linux(self):
        self.install("linux")
        unit = self.paths["service"].read_text(encoding="utf-8")
        self.assertIn("RestartPreventExitStatus=78", unit)
        self.assertIn("KillMode=process", unit)
        self.worker = Path(self.args.worker_home) / "hosts" / self.host / "worker.pid"
        self.worker.parent.mkdir(parents=True)
        self.worker.write_text("7123", encoding="utf-8")
        self.members = self.enterContext(mock.patch.object(agent, "_check_group_members"))

    def test_linux_worker_or_unknown_protects_all_files(self):
        self.linux()
        for group, reason in ((self.group, "worker_same_cgroup"), (self.group + "/child", "worker_same_cgroup"),
                              (OSError(), "cgroup_unknown")):
            with mock.patch.object(agent, "_proc_group", side_effect=[self.group, self.group, group]):
                self.assertEqual(self.remove(), 1)
            self.assertEqual(self.data()["uninstall_state"], "autostart_disabled")
            self.assertEqual(self.data()["last_error_code"], reason)
        self.assertTrue(self.paths["service"].exists())
        self.assertTrue(self.paths["token"].exists())
        self.assertEqual(self.worker.read_text(encoding="utf-8"), "7123")
        self.assertEqual([cmd[2] for cmd in self.calls], ["disable", "show", "show", "show"])
        self.assertNotIn("--now", self.calls[0])

    def test_linux_separate_self_does_not_stop(self):
        self.linux()
        with mock.patch.object(agent, "_proc_group", side_effect=[self.group, self.group, "/other"]) as group:
            self.assertEqual(self.remove(), 0)
        self.assertEqual(group.call_args_list, [mock.call("self"), mock.call(self.pid), mock.call(7123)])
        self.members.assert_called_once_with(self.group, self.pid)
        self.assertEqual([cmd[2] for cmd in self.calls], ["disable", "show", "daemon-reload"])
        self.assertFalse(self.paths["service"].exists())
        self.assertTrue(self.worker.exists())

    def test_linux_manual_needs_actual_service_group(self):
        self.linux()
        self.pid = 7100
        self.fail = {"disable"}
        self.assertEqual(agent._uninstall_service(self.args), 1)
        self.assertEqual(self.data()["last_error_code"], "disable_failed")
        self.fail = {"daemon-reload"}
        with mock.patch.object(agent, "_proc_group", side_effect=["/shell", self.group, "/other"]):
            self.assertEqual(agent._uninstall_service(self.args), 1)
        self.assertEqual([cmd[2] for cmd in self.calls], ["disable", "disable", "show", "stop", "daemon-reload"])
        self.assertEqual(self.data()["last_error_code"], "reload_failed")
        self.assertEqual(self.data()["uninstall_state"], "files_cleaned")

    def test_crash_recovery_before_token_sync_or_update(self):
        for phase in ("uninstalling", "autostart_disabled", "files_cleaned"):
            self.install()
            agent._save_manifest(self.data(), uninstall_state=phase)
            self.paths["token"].unlink()
            supervisor = agent._AgentSupervisor(dict(host_id=self.host, urls=[self.args.url], token="synthetic"))
            with (mock.patch.object(supervisor, "_start") as start, mock.patch.object(agent, "_resolve_token") as token,
                  mock.patch.object(agent._UpdateStore, "recover") as update):
                self.assertEqual(supervisor.run(), agent.AGENT_UNINSTALLED_EXIT_CODE)
                self.assertEqual(agent.main(["run", "--host", self.host, "--url", self.args.url]), 78)
                start.assert_not_called()
                token.assert_not_called()
                update.assert_not_called()
            self.assertEqual(self.data()["uninstall_state"], "completed")

    def test_supervisor_releases_handles_then_self_uninstalls(self):
        self.install("win32")
        supervisor = agent._AgentSupervisor(dict(host_id=self.host, urls=[self.args.url], token="synthetic"))
        control = mock.Mock()
        control.proc.poll.return_value = None
        supervisor.current = control
        observed = []

        def check_cleanup(data):
            control.close.assert_called_once()
            self.assertFalse(self.paths["pid"].exists())
            with agent._FileLock(str(self.paths["lock"]), nonblocking=True):
                observed.append(data["uninstall_state"])
            clean(data)

        clean = agent._clean_owned
        with (mock.patch.object(supervisor, "_start"),
              mock.patch.object(supervisor, "_tick", side_effect=supervisor._begin_uninstall),
              mock.patch.object(agent, "_clean_owned", side_effect=check_cleanup),
              mock.patch.object(agent, "_stop_win_agent") as stop):
            self.assertEqual(supervisor.run(), 78)
            stop.assert_not_called()
        self.assertEqual(observed, ["autostart_disabled"])
        self.assertFalse(self.paths["lock"].exists())
        self.assertEqual(self.data()["uninstall_state"], "completed")

    def test_uninstall_preempts_rollback_and_old_ledger_writes(self):
        self.install()
        supervisor = agent._AgentSupervisor(dict(host_id=self.host, urls=[self.args.url], token="synthetic"))
        supervisor.install_id = supervisor.store.install_id = self.identity
        supervisor.store.recover(b"# test")
        before = supervisor.store.ledger.read_bytes()
        supervisor.store.state["phase"] = "probation"
        supervisor._begin_uninstall()
        with (mock.patch.object(supervisor.store, "rollback") as rollback,
              mock.patch.object(supervisor, "_resume") as resume):
            supervisor._restore(None, "a" * 64, "update")
            rollback.assert_not_called()
            resume.assert_not_called()
        with self.assertRaises(agent._UninstallError):
            supervisor.store.save("committed")
        self.assertEqual(supervisor.store.ledger.read_bytes(), before)

    def test_windows_preserves_preexisting_script_and_cleans_private_copy(self):
        stable = Path(agent._stable_agent_script_path())
        stable.parent.mkdir(parents=True)
        stable.write_bytes(b"# keep")
        self.install("win32")
        self.assertFalse(self.data()["shared_script"])
        self.assertTrue(self.paths["launcher"].exists())
        self.assertEqual(self.remove(), 0)
        self.assertFalse(self.paths["launcher"].exists())
        self.assertEqual(stable.read_bytes(), b"# keep")

    def test_windows_wrong_user_even_after_task_removed(self):
        self.install("win32")
        self.xml = None
        with mock.patch.object(agent, "_win_current_user", return_value=(None, "S-1-5-21-1002")):
            self.assertEqual(self.remove(), 1)
        self.assertFalse(self.calls)
        self.assertTrue(self.paths["token"].exists())
        self.assertEqual(self.data()["last_error_code"], "task_mismatch")

    def test_linux_rechecks_after_interrupted_cleanup(self):
        self.linux()
        agent._save_manifest(self.data(), uninstall_state="files_cleaned")
        with mock.patch.object(agent, "_proc_group", return_value=self.group):
            self.assertEqual(self.remove(), 1)
        self.assertTrue(self.paths["service"].exists())
        self.assertEqual(self.data()["last_error_code"], "worker_same_cgroup")
        self.assertEqual([cmd[2] for cmd in self.calls], ["show"])

    def test_linux_group_reader_protects_untracked_training(self):
        with mock.patch.object(Path, "read_text", side_effect=["0::" + self.group, "15\n16\n"]) as read:
            self.assertEqual(agent._proc_group("self"), self.group)
            with self.assertRaisesRegex(agent._UninstallError, "cgroup_busy"):
                agent._check_group_members(self.group, 15)
            self.assertEqual(read.call_count, 2)

    def test_protected_custom_file_alias(self):
        self.install()
        token = self.paths["token"]
        alias = self.home / "custom"
        alias.symlink_to(token)
        self.args.token_file = str(alias)
        with self.assertRaisesRegex(agent._UninstallError, "unsafe_path"):
            agent._install_service(self.args)
        self.assertEqual(self.data()["install_id"], self.identity)
        self.assertTrue(alias.exists())


class BundleTest(MediumTest):
    def test_no_resident_cleanup(self):
        blob = workerctl.worker_zipapp_bytes()
        self.assertLessEqual(len(blob), workerctl.WORKER_ZIPAPP_MAX_BYTES)
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            runtime = archive.read("_ephemeral_runtime.py")
        for term in (b"_uninstall_service", b"_read_manifest", b"_cleanup_after_exit", b".install.json",
                     b"AGENT_UNINSTALLED_EXIT_CODE", b"_AgentSupervisor", b"_new_manifest"):
            self.assertNotIn(term, runtime)
