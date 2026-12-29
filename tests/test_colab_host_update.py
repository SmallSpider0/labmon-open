"""供给端热升级，使用隔离池、真实令牌鉴权与无端口传输。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import plistlib
import signal
import threading
from email.message import Message
from types import SimpleNamespace
from unittest import mock

from labmon import agent, client, colab_host as host, config, dist, serve, util
from tests.sizes import MediumTest
from tests.test_colab_host import _seed_pool_env, EMPTY

OLD = "a" * 40
NEW = "b" * 40


class ProviderVersionTest(MediumTest):
    def setUp(self):
        self.pid, _, self.token = _seed_pool_env(self)
        self.handler = h = object.__new__(serve.Handler)
        h.server = SimpleNamespace(entry="lan", board=SimpleNamespace(
            min_client_commit=NEW, overview=SimpleNamespace(wake=mock.Mock())))
        h.headers = {"Authorization": "Bearer " + self.token, config.CLIENT_HEADER: OLD}
        h.command = "GET"
        h._json = mock.Mock()
        self.enterContext(mock.patch.object(serve.LS, "primary", return_value=True))

    def test_wheel_only_and_revocation(self):
        h = self.handler
        path = "/api/client/wheel"
        self.assertEqual(h._allow(path).pool_id, self.pid)
        for other in ("install.sh", "agent.py", "ephemeral.py", "ca.crt"):
            self.assertIs(h._allow("/api/client/" + other), False)
        self.assertIs(h._allow("/api/me"), False)
        with mock.patch.object(serve.LS, "primary", return_value=False):
            self.assertIs(h._allow(path), False)
            self.assertEqual(h._json.call_args.args[0], 409)
        agent.revoke_provider_token(self.pid)
        self.assertIs(h._allow(path), False)
        self.assertEqual(h._json.call_args.args[0], 401)

    def test_real_heartbeat(self):
        h = self.handler
        h.command = "POST"
        who = h._allow("/api/colab/provider/heartbeat")
        daemon = host.ColabHostDaemon(pool_id=self.pid, urls=["https://board.invalid"], token=self.token)
        def respond(base, method, path, body, timeout):
            h._api_colab_provider_heartbeat("", body, who)
            return h._json.call_args.args
        daemon.transport._requester = respond
        with (mock.patch.dict(serve.DP.RUNNING, commit=NEW),
              mock.patch.object(dist, "history", return_value={OLD, NEW}),
              mock.patch.object(dist, "supported_history", return_value={NEW})):
            code, data = daemon.send_heartbeat(sessions=[], reconciling=True)
        self.assertEqual(code, 200)
        self.assertEqual((data["commit"], data["client_status"]), (NEW, "below_minimum"))


class HostUpdateTest(MediumTest):
    def setUp(self):
        from tests import fixtures
        self.root = fixtures.isolated(self).resolve()
        self.enterContext(mock.patch.dict(os.environ, XDG_DATA_HOME=str(self.root)))
        self.enterContext(mock.patch.object(dist, "version", return_value=OLD))
        self.installed = self.enterContext(mock.patch.object(dist, "installed", return_value=True))
        self.reply = dict(ok=True, commit=NEW, client_status="outdated")
        self.daemon = d = host.ColabHostDaemon(
            pool_id="colab:demo", urls=["https://board.invalid/base"], token="lmcp_synthetic",
            runner=lambda *_: (0, EMPTY, ""), requester=lambda *_: (200, self.reply))
        d.reconciled = True
        d._instance = self.enterContext(contextlib.ExitStack())
        self.lock = d._instance.enter_context(host._instance_lock(d.state.path))
        self.argv = ["colab", "host", "run", "--pool", d.pool_id, "--token-file", "demo.token"]
        self.enterContext(mock.patch.object(host.sys, "argv", ["labmon", *self.argv]))
        self.exe = self.root / NEW / "bin" / "labmon"
        self.exe.parent.mkdir(parents=True)
        self.exe.touch()
        self.fixed = self.root / "fixed"
        if os.name == "nt":
            self.fixed = self.fixed.with_suffix(".cmd")
            self.fixed.write_text(dist._win_cmd_content(self.exe), encoding="utf-8")
        else:
            self.fixed.symlink_to(self.exe)
        self.inst = dist.Installed(self.fixed, self.fixed, None, [])

    def heartbeat(self):
        return self.daemon.send_heartbeat(sessions=[], check_update=True)

    def slow_install(self):
        started, release = threading.Event(), threading.Event()

        def install(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise TimeoutError("合成安装未放行")
            return NEW, self.inst

        update = self.enterContext(mock.patch.object(client, "install_update", side_effect=install))
        self.addCleanup(release.set)
        return started, release, update

    def test_slow_install_keeps_background_loops_running(self):
        d = self.daemon
        started, release, update = self.slow_install()
        self.heartbeat()
        try:
            self.assertTrue(started.wait(2))
            for lock in (d._hb_lock, d._work_gate, d.auto_sync.lock):
                self.assertTrue(lock.acquire(timeout=0.5))
                lock.release()
            with (mock.patch.object(d.stop_ev, "wait", side_effect=[False, True] * 3),
                  mock.patch.object(d.transport, "request", wraps=d.transport.request) as send,
                  mock.patch.object(d, "keepalive_due_sessions") as keep,
                  mock.patch.object(d.recovery, "observe_clocks", return_value=False) as guard,
                  mock.patch.object(host.socket, "if_nameindex", return_value=[])):
                d._heartbeat_loop()
                d._keepalive_loop()
                d._guard_loop()
                send.assert_called_once()
                keep.assert_called_once()
                guard.assert_called_once()
            d._retry_update_at = 0
            self.heartbeat()
            update.assert_called_once()
        finally:
            release.set()
            self.wait_install()

    def test_busy_after_install_reuses_ready_version(self):
        d = self.daemon
        started, release, update = self.slow_install()
        with mock.patch.object(d, "_restart") as restart:
            self.heartbeat()
            self.assertTrue(started.wait(2))
            with d._background():
                release.set()
                self.wait_install()
                self.heartbeat()
                restart.assert_not_called()
            self.reply["commit"] = "c" * 40
            self.heartbeat()
            restart.assert_not_called()
            self.reply["commit"] = NEW
            self.heartbeat()
            restart.assert_called_once_with(self.inst, self.exe, d._instance)
            update.assert_called_once()

    def test_sigterm_during_install_discards_result(self):
        d = self.daemon
        started, release, update = self.slow_install()
        previous = signal.getsignal(signal.SIGTERM)

        def stop_in_poll():
            self.heartbeat()
            self.assertTrue(started.wait(2))
            self.assertTrue(d._update_thread.daemon)
            handler = signal.getsignal(signal.SIGTERM)
            self.assertIsNot(handler, previous)
            handler(signal.SIGTERM, None)
            release.set()

        with (mock.patch.object(d, "poll_once", side_effect=stop_in_poll),
              mock.patch.object(d, "_drive_loop"), mock.patch.object(d, "_stats_loop"),
              mock.patch.object(d, "_restart") as restart):
            self.assertEqual(d.run_forever(), 0)
            self.assertIs(signal.getsignal(signal.SIGTERM), previous)
            self.assertFalse(d._update_thread.is_alive())
            self.assertIsNone(d._update_ready)
            restart.assert_not_called()
            update.assert_called_once()

    def wait_install(self):
        thread = self.daemon._update_thread
        if thread:
            thread.join(2)
            self.assertFalse(thread.is_alive())

    def test_download_and_posix_exec(self):
        response = io.BytesIO(b"wheel")
        response.headers = Message()
        response.headers[config.COMMIT_HEADER] = NEW
        response.headers["Content-Disposition"] = f'attachment; filename="labmon-1.0+g{NEW[:7]}-py3-none-any.whl"'
        with (mock.patch.object(client, "opener") as opener,
              mock.patch.object(client, "token", side_effect=AssertionError) as user,
              mock.patch.object(dist, "install_wheel", return_value=self.inst) as install,
              mock.patch.object(dist, "_is_win", return_value=False),
              mock.patch.object(os, "execve") as execute):
            opener.return_value.open.return_value = response
            self.heartbeat()
            self.wait_install()
            self.heartbeat()
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, "https://board.invalid/base/api/client/wheel")
            self.assertEqual(req.get_header("Authorization"), "Bearer lmcp_synthetic")
            self.assertEqual(req.get_header(config.CLIENT_HEADER.capitalize()), OLD)
            user.assert_not_called()
            self.assertEqual(install.call_args.args[1], NEW)
            self.assertEqual(execute.call_args.args[:2], (self.exe, [str(self.fixed), *self.argv]))
            self.assertFalse(os.get_inheritable(self.lock.fileno()))

    def test_busy_and_both_ack_queues_defer_until_fresh_heartbeat(self):
        d = self.daemon
        with mock.patch.object(client, "install_update", return_value=(NEW, None)) as update:
            d.state.mark_inflight("op", {"op": "new", "session_name": "s"})
            self.heartbeat()
            for op in ("new", "drive_grant"):
                d.state.queue_pending_ack("op", {"op": op, "op_id": "op"}, now=1)
                self.heartbeat()
                d.state.clear_pending_ack("op")
            with d._drive_busy:
                self.heartbeat()
            with d._background():
                self.heartbeat()
            d.auto_sync.active.add("demo")
            self.heartbeat()
            d.auto_sync.active.clear()
            update.assert_not_called()
            # 常规已对账更新仍允许在 pending_creates 核对期间重启。
            self.assertTrue(d.state.pending_creates())
            self.heartbeat()
            self.heartbeat()
            self.wait_install()
            update.assert_called_once_with(NEW, auto=True, source=mock.ANY)

    def test_public_thread_alive_defers_update(self):
        """#1584：公共资源发布线程存活（尚未拿到 _work_gate）时 _update_idle 返回 False，避免被热更新腰斩。"""
        d = self.daemon
        started = threading.Event()
        release = threading.Event()

        def hold():
            started.set()
            release.wait(5)

        th = threading.Thread(target=hold, name="colab-public-test", daemon=True)
        d._public_thread = th
        th.start()
        try:
            self.assertTrue(started.wait(5))
            self.assertFalse(d._update_idle())
        finally:
            release.set()
            th.join(5)
        self.assertTrue(d._update_idle())

    def test_autosync_finishing_defers_update_without_starvation(self):
        d = self.daemon
        job = dict(
            instance_id="vm", attempt_id="att", lease_id="lease", lease_gen=1,
            vm_launch_op_id="launch", job_id=1, pool_id=d.pool_id, session_name="s1",
            binding_id="b", binding_generation=1, folder_id="f", relative_dir="projects/p",
            submitted_by="m", project="p", endpoint="e", public=None, public_binding=None,
            public_generation=None, drive_stage="finalizing", verified=False,
        )
        receipt = dict(
            instance_id="vm", attempt_id="att", lease_id="lease", lease_gen=1,
            vm_launch_op_id="launch", job_id=1, state="verified",
            final_gen="g1", folder_id="out", generation="g1", assignment=dict(job),
        )
        d.auto_sync.current["s1"] = dict(job)
        with mock.patch.object(d.auto_sync, "retry", {}), mock.patch.object(host.dist, "installed", return_value=True):
            # finalizing 且 runtime 缺失时不饿死升级
            d.sharing.runtime = None
            self.assertTrue(d._update_idle())
            # finalizing 且 runtime 就绪时暂缓升级
            d.sharing.runtime = (mock.Mock(), {})
            self.assertFalse(d._update_idle())
            with d.auto_sync.lock:
                self.assertFalse(d._update_idle(sync_locked=True))
            d.reconciled = False
            d._unreconciled_since = host.time.monotonic() - 300
            self.assertFalse(d._update_allowed(NEW, True))
            with d.auto_sync.lock:
                self.assertFalse(d._update_allowed(NEW, True, sync_locked=True))
            d.reconciled = True
            # runtime 缺失但已落 verified 回执（只需纯 guard_accept）必须暂缓升级
            d.sharing.runtime = None
            d.state.note_managed_session("s1", dict(sync_receipt=receipt))
            self.assertFalse(d._update_idle())
            # 超过失败次数上限后放行，避免饿死升级
            d.auto_sync.retry["s1"] = (3, 0)
            self.assertTrue(d._update_idle())
            # 超过短时收尾窗口后同样放行（且不重置计时）
            d.auto_sync.retry.clear()
            d.auto_sync._finishing_since["s1"] = ("verified", 0.0)
            self.assertFalse(d.auto_sync.has_pending_work(now=200.0))
            self.assertFalse(d.auto_sync.has_pending_work(now=200.0))
            # running 长任务不阻塞升级
            d.state.note_managed_session("s1", dict(sync_receipt=None))
            d.auto_sync.current["s1"] = dict(job, drive_stage="running")
            d.sharing.runtime = (mock.Mock(), {})
            self.assertTrue(d._update_idle())

    def test_escape_startup_grace_and_final_decision(self):
        d = self.daemon
        self.reply["reconcile_accepted"] = False
        with (util.freeze_monotonic() as clock,
              mock.patch.object(d, "_refresh_usage_and_drive_cache"),
              mock.patch.object(client, "install_update", return_value=(NEW, self.inst)) as install,
              mock.patch.object(d, "_restart") as restart):
            for elapsed in (0, 299):
                clock.set(elapsed)
                self.assertFalse(d.reconcile_on_startup(check_update=True)["ok"])
                self.assertIsNone(d._update_thread)
            clock.set(300)
            self.assertFalse(d.reconcile_on_startup(check_update=True)["ok"])
            self.wait_install()
            install.assert_called_once()
            self.reply["reconcile_accepted"] = True
            self.assertTrue(d.reconcile_on_startup(check_update=True)["ok"])
            restart.assert_not_called()
            self.assertIsNone(d._unreconciled_since)

    def test_once_never_escapes(self):
        d = self.daemon
        d.reconciled = False
        d._unreconciled_since = util.monotonic() - 300
        with (mock.patch.object(d, "_sample_sessions", return_value=([], "失败", "unknown", "s", 1, 1)),
              mock.patch.object(client, "install_update") as install):
            self.assertEqual(d.run_forever(once=True), 3)
            self.assertIsNone(d._update_thread)
            install.assert_not_called()

    def test_escape_main_loop_list_error(self):
        d = self.daemon

        def advance():
            if clock.time() == 0:
                clock.set(300)
            elif clock.time() == 300:
                self.wait_install()
                clock.advance(1)
            else:
                self.fail("切换后不应继续退避")

        d.reconciled = False
        with (util.freeze_monotonic() as clock,
              mock.patch.object(d, "_sample_sessions", return_value=([], "失败", "unknown", "s", 1, 1)),
              mock.patch.object(d, "_backoff_sleep_on_failure", side_effect=advance),
              mock.patch.object(d, "_drive_loop"), mock.patch.object(d, "_guard_loop"),
              mock.patch.object(d, "_stats_loop"), mock.patch.object(d, "_heartbeat_loop"),
              mock.patch.object(d, "_keepalive_loop"),
              mock.patch.dict(os.environ, {host.HW.SUPERVISED: "1"}),
              mock.patch.object(dist, "_is_win", return_value=True),
              mock.patch.object(client, "install_update", return_value=(NEW, self.inst)) as install):
            self.assertEqual(d.run_forever(), host.HW.RELOAD)
            install.assert_called_once()

    def incomplete(self):
        self.daemon.send_heartbeat(sessions=[], sessions_ok=False, check_update=True)

    def test_escape_requires_live_board_and_idle(self):
        d = self.daemon
        self.reply.update(duplicate_sample=True, stale_sample=True)
        with (util.freeze_monotonic() as clock,
              mock.patch.object(client, "install_update", return_value=(NEW, self.inst)) as install):
            self.incomplete()
            clock.set(300)
            for code, ok in ((0, True), (503, True), (200, False)):
                with mock.patch.object(d.transport, "request", return_value=(code, dict(self.reply, ok=ok))):
                    self.incomplete()
            for op in ("new", "stop", "launch_worker"):
                d.state.mark_inflight(op, {"op": op})
                self.incomplete()
                d.state.mark_completed(op, {}, now=1)
            for op in ("new", "drive_grant"):
                d.state.queue_pending_ack(op, {"op": op}, now=1)
                self.incomplete()
                d.state.clear_pending_ack(op)
            d.state.mark_inflight("pc", dict(op="new", session_name="s"))
            d.state.queue_pending_ack("pc", dict(op="new", op_id="pc"), now=1)
            d.state.clear_pending_ack("pc")
            self.assertTrue(d.state.pending_creates())
            self.incomplete()
            d.state.clear_pending_ack(resolved=["pc"])
            with d._background():
                self.incomplete()
            d.auto_sync.active.add("s")
            self.incomplete()
            d.auto_sync.active.clear()
            self.assertIsNone(d._update_thread)
            self.incomplete()
            self.wait_install()
            install.assert_called_once()

    def test_escape_rechecks_at_switch(self):
        d = self.daemon
        d.reconciled = False
        with (util.freeze_monotonic() as clock,
              mock.patch.object(client, "install_update", return_value=(NEW, self.inst)),
              mock.patch.object(d, "_restart") as restart):
            self.heartbeat()
            clock.set(300)
            self.heartbeat()
            self.wait_install()
            d.state.mark_inflight("n", dict(op="new", session_name="s"))
            d.state.queue_pending_ack("n", dict(op="new", op_id="n"), now=1)
            d.state.clear_pending_ack("n")
            self.assertTrue(d.state.pending_creates())
            self.heartbeat()
            d.state.clear_pending_ack(resolved=["n"])
            with mock.patch.object(d.auto_sync, "has_pending_work", side_effect=lambda *, locked: locked):
                self.heartbeat()
            with mock.patch.object(d.state, "escape_attempted", side_effect=[False, True]):
                self.heartbeat()
            def at_switch():
                return {"n": {}} if d._work_gate.locked() else {}

            with mock.patch.object(d.state, "pending_creates", side_effect=at_switch):
                self.heartbeat()
            restart.assert_not_called()
            self.heartbeat()
            restart.assert_called_once()

    def test_escape_once_per_target_until_accepted(self):
        d = self.daemon
        def on_restart(*args):
            saved = host.ProviderLocalState(d.state.path, d.pool_id)
            self.assertTrue(saved.escape_attempted(self.reply["commit"]))
        with (util.freeze_monotonic() as clock,
              mock.patch.object(client, "install_update", side_effect=lambda target, **kw: (target, self.inst)) as install,
              mock.patch.object(dist, "updated_executable", return_value=self.exe),
              mock.patch.object(d, "_restart", side_effect=on_restart) as restart):
            self.incomplete()
            clock.set(300)
            self.incomplete()
            self.wait_install()
            self.incomplete()
            restart.assert_called_once()
            self.daemon = rebuilt = host.ColabHostDaemon(
                pool_id=d.pool_id, state_path=d.state.path, urls=d.transport.urls, token=d.transport.token,
                runner=lambda *_: (0, EMPTY, ""), requester=lambda *_: (200, self.reply))
            rebuilt._instance = d._instance
            self.incomplete()
            clock.set(600)
            with mock.patch.object(rebuilt, "_restart") as switch:
                self.incomplete()
                self.assertIsNone(rebuilt._update_thread)
                self.reply["commit"] = "c" * 40
                self.incomplete()
                self.wait_install()
                self.incomplete()
                switch.assert_called_once()
                self.reply["commit"] = NEW
                clock.set(900)
                self.incomplete()
                self.wait_install()
                self.assertEqual(install.call_count, 2)
                rebuilt.reconciled = True
                rebuilt.send_heartbeat(sessions=[])
                self.assertIsNone(rebuilt._unreconciled_since)
                self.assertFalse(host.ProviderLocalState(d.state.path, d.pool_id).escape_attempted(NEW))
                self.incomplete()
                clock.advance(299)
                self.incomplete()
                self.assertEqual(install.call_count, 2)
                clock.advance(1)
                self.incomplete()
                self.wait_install()
                self.assertEqual(install.call_count, 3)

    def test_escape_state_validation(self):
        d = self.daemon
        path = d.state.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
        self.assertFalse(host.ProviderLocalState(path, d.pool_id).escape_attempted(NEW))
        for bad in (None, [], {"bad": {}}, {NEW: None}, {NEW: {"extra": True}}):
            path.write_text(json.dumps({"escape_attempts": bad}), encoding="utf-8")
            with self.assertRaises(ValueError):
                host.ProviderLocalState(path, d.pool_id)

    def test_source_unknown_stale_and_cooldown(self):
        with mock.patch.object(client, "install_update") as update:
            self.installed.return_value = False
            self.heartbeat()
            self.installed.return_value = True
            for status in ("unknown", "current", None):
                self.reply["client_status"] = status
                self.heartbeat()
            self.reply.update(client_status="below_minimum", stale_sample=True)
            self.heartbeat()
            self.reply.pop("stale_sample")
            self.reply["reconcile_accepted"] = False
            self.heartbeat()
            self.reply.pop("reconcile_accepted")
            dist.note_failure(NEW, OSError("合成失败"))
            self.heartbeat()
            self.wait_install()
            update.assert_not_called()

    def test_windows_close_before_spawn_and_relock_on_failure(self):
        self.reply.update(client_status="below_minimum")
        def spawn(args, *, env, close_fds, **kwargs):
            self.assertTrue(self.lock.closed)
            with host._instance_lock(self.daemon.state.path):
                self.assertTrue(close_fds)
                self.assertEqual(args, [str(self.exe), *self.argv])
            raise OSError("合成故障")
        with (mock.patch.object(dist, "_is_win", return_value=True),
              mock.patch.object(client, "install_update", return_value=(NEW, self.inst)),
              mock.patch.object(host.subprocess, "Popen", side_effect=spawn) as start):
            self.heartbeat()
            self.wait_install()
            self.heartbeat()
            start.assert_called_once()
        self.assertIn("OSError", dist.failed_wait(NEW))
        self.assertFalse(self.daemon.stop_ev.is_set())
        with self.assertRaises(BlockingIOError), host._instance_lock(self.daemon.state.path):
            self.fail("切换失败后应已重新持锁")

    def test_windows_supervised_handoff_keeps_lock_until_exit(self):
        with (mock.patch.dict(os.environ, {host.HW.SUPERVISED: "1"}),
              mock.patch.object(dist, "_is_win", return_value=True),
              mock.patch.object(client, "install_update", return_value=(NEW, self.inst)),
              mock.patch.object(host.subprocess, "Popen") as start):
            self.heartbeat()
            self.wait_install()
            self.heartbeat()
            start.assert_not_called()
            self.assertTrue(self.daemon.stop_ev.is_set())
            self.assertTrue(self.daemon._reload)
            self.assertFalse(self.lock.closed)
            with self.assertRaises(BlockingIOError), host._instance_lock(self.daemon.state.path):
                self.fail("退出前不允许第二个守护接管")

    def test_windows_success_and_inline_token(self):
        self.argv = self.argv[:-2]
        with (mock.patch.dict(os.environ, LABMON_OS="windows"),
              mock.patch.object(host.sys, "argv", ["labmon", *self.argv, "--token=lmcp_synthetic"]),
              mock.patch.object(dist, "_is_win", return_value=True),
              mock.patch.object(client, "install_update", return_value=(NEW, self.inst)),
              mock.patch.object(host.subprocess, "Popen") as start):
            self.heartbeat()
            self.wait_install()
            self.heartbeat()
        self.assertEqual(start.call_args.args[0], [str(self.exe), *self.argv])
        self.assertTrue(start.call_args.kwargs["creationflags"] & host.osutil.CREATE_NO_WINDOW)
        self.assertEqual(start.call_args.kwargs["env"]["LABMON_COLAB_HOST_TOKEN"], "lmcp_synthetic")
        self.assertTrue(self.daemon.stop_ev.is_set())
        self.assertTrue(self.lock.closed)

    def test_service_entries(self):
        args = host.build_host_run_args(pool_id=self.daemon.pool_id, urls=[], token_file=self.root / "demo.token")
        self.assertEqual(args[:4], [str(dist.fixed_entry()), "colab", "host", "run"])
        plist = host.build_launchd_plist(self.daemon.pool_id, args, self.root / "log")
        self.assertEqual(plistlib.loads(plist)["ProgramArguments"], args)
        unit = host.build_systemd_unit(self.daemon.pool_id, args, self.root / "log")
        self.assertIn(str(dist.fixed_entry()), unit)
        self.installed.return_value = False
        args = host.build_host_run_args(pool_id=self.daemon.pool_id, urls=[], token_file=self.root / "demo.token")
        self.assertEqual(args[1:4], ["-u", "-m", "labmon"])
        self.assertNotIn("--colab-auth", args)
        auth_args = host.build_host_run_args(
            pool_id=self.daemon.pool_id, urls=[], token_file=self.root / "demo.token", colab_auth="ADC",
        )
        self.assertEqual(auth_args[-2:], ["--colab-auth", "adc"])
        self.assertEqual(plistlib.loads(host.build_launchd_plist(self.daemon.pool_id, auth_args, self.root / "log"))["ProgramArguments"], auth_args)
        self.assertIn("--colab-auth adc", host.build_systemd_unit(self.daemon.pool_id, auth_args, self.root / "log"))

    def test_provider_heartbeat_headers(self):
        response = io.BytesIO(b'{"ok":true}')
        response.status = 200
        transport = host.BoardTransport(self.daemon.transport.urls, self.daemon.transport.token)
        with mock.patch.object(client, "opener") as opener:
            opener.return_value.open.return_value = response
            transport.request("POST", "/api/colab/provider/heartbeat", {})
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.get_header(config.CLIENT_HEADER.capitalize()), OLD)
        self.assertEqual(request.get_header("Authorization"), "Bearer lmcp_synthetic")

    def test_exclusive_run_and_once(self):
        args = ["run", "--pool", self.daemon.pool_id, "--url", "https://board.invalid",
                "--token=lmcp_synthetic", "--once"]
        with (mock.patch.object(host.EP, "find_colab_bin", return_value="colab"),
              mock.patch.object(host.CC, "configure_managed_proxy"),
              mock.patch.object(host.ColabHostDaemon, "run_forever", return_value=0) as run):
            self.assertEqual(host.host_cli(args), 3)
            run.assert_not_called()
            self.daemon._instance.close()
            self.assertEqual(host.host_cli(args), 0)
            run.assert_called_once_with(once=True)

    def test_posix_exec_failure_keeps_lock(self):
        with (mock.patch.object(dist, "_is_win", return_value=False),
              mock.patch.object(client, "install_update", return_value=(NEW, self.inst)),
              mock.patch.object(os, "execve", side_effect=OSError("合成失败")) as execute):
            self.heartbeat()
            self.wait_install()
            self.heartbeat()
            execute.assert_called_once()
            self.assertFalse(self.daemon.stop_ev.is_set())
            self.assertFalse(self.lock.closed)
            self.assertIn("OSError", dist.failed_wait(NEW))
            self.assertEqual(dist._failed()["n"], 1)

    def test_download_mismatch(self):
        response = io.BytesIO(b"wheel")
        other = "c" * 40
        response.headers = Message()
        response.headers[config.COMMIT_HEADER] = other
        response.headers["Content-Disposition"] = f'attachment; filename="labmon-1.0+g{other[:7]}-py3-none-any.whl"'
        with mock.patch.object(client, "opener") as opener, mock.patch.object(dist, "install_wheel") as install:
            opener.return_value.open.return_value = response
            self.heartbeat()
            self.wait_install()
        install.assert_not_called()
        self.assertIsNotNone(dist.failed_wait(NEW))
        self.assertFalse(self.daemon.stop_ev.is_set())

    def test_main_loop_skips_command_round_even_after_ack(self):
        d = self.daemon
        polls = []
        attempts = []
        d.clock = lambda: 1000 + len(polls) * 40
        d._last_usage_sync = d.clock()

        def request(base, method, path, body, timeout):
            if method == "GET":
                if len(polls) == 2:
                    self.wait_install()
                polls.append(path)
                if len(polls) == 1:
                    return 200, dict(ok=True, commands=[{"op_id": "ping-1", "op": "ping"}])
                if len(polls) > 2:
                    d.stop_ev.set()
                return 200, dict(ok=True, commands=[])
            return 200, self.reply

        def install(*args, **kwargs):
            attempts.append(len(polls))
            d.stop_ev.set()
            return NEW, None

        d.transport._requester = request
        with (mock.patch.object(d, "_drive_loop"), mock.patch.object(client, "install_update", side_effect=install)):
            self.assertEqual(d.run_forever(), 0)
        self.assertEqual(attempts, [2])
        self.assertTrue(d.state.completed_result("ping-1")["ok"])
