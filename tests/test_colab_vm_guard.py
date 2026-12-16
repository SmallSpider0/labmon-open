"""用合成的本地 worker 状态和假 HTTP 验证独立看门狗。"""
import ast
import io
import json
import os
from pathlib import Path
import sys
import threading
from unittest.mock import MagicMock, patch
import zipfile

from labmon import colab_vm_guard as guard, colab_relay, colab_drive, colab_host, labmon_agent, labmon_ephemeral, workerctl
from labmon import worker
from labmon.worker import common, osutil
from labmon.state import write_atomic
from tests import fixtures
from tests.sizes import SmallTest, MediumTest


class ReleaseTest(SmallTest):
    def test_idle_needs_positive_evidence(self):
        for idle in (0, 180):
            state = dict(idle_release_s=idle)
            for t in (0, 2000):
                self.assertFalse(guard.decide_release(state, ("unknown", "unknown"), now_mono=t))
            for t in (0, 119 + idle, 120 + idle):
                self.assertEqual(guard.decide_release(state, ("ended", "confirmed"), now_mono=2001 + t), t == 120 + idle)

    def test_rescue_deadline(self):
        state = {}
        for t in (0, 1499, 1500, 1799, 1800):
            due = guard.decide_release(state, ("ended", "pending"), now_mono=t)
            self.assertEqual(due, t == 1800)
            self.assertEqual(guard.guard_report(state, t)["rescue_hard_rem_s"], 1800 - t)

    def test_unassign_only_fake_local_endpoint(self):
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.status = 204
        with patch.dict(os.environ, {"TBE_RUNTIME_ADDR": "runtime.invalid:80"}), \
                patch.object(guard.urllib.request, "build_opener", return_value=opener) as build:
            self.assertTrue(guard.unassign_current_runtime())
            proxy, redirect = build.call_args.args
            self.assertFalse(proxy.proxies)
            self.assertIsNone(redirect.redirect_request())
            request = opener.open.call_args.args[0]
            self.assertEqual((request.method, request.full_url), ("POST", "http://runtime.invalid:80/unassign"))
            self.assertEqual(opener.open.call_args.kwargs["timeout"], 5)
            opener.open.side_effect = ConnectionResetError()
            self.assertFalse(guard.unassign_current_runtime())
            os.environ.pop("TBE_RUNTIME_ADDR")
            self.assertFalse(guard.unassign_current_runtime())
            self.assertEqual(opener.open.call_count, 2)


class VmTest(MediumTest):
    def setUp(self):
        self.root = fixtures.isolated(self)
        self.state = dict(instance_id="vm", attempt_id="a", lease_id="lease", lease_gen=1, guard_version=1,
                          vm_launch_op_id="launch", host_id="demo", idle_release_s=0,
                          worker_home=str(self.root), ckpt_dir=str(self.root))
        aliases = patch.dict(sys.modules, labmon_agent=labmon_agent)
        aliases.start()
        self.addCleanup(aliases.stop)

    def test_atomic_script_and_bundle(self):
        data = colab_relay.guard_payload(self.state, "launch")
        script = str(self.root / "guard.py")
        with self.assertRaises(ValueError):
            labmon_ephemeral.install_verified_script(script, "bad", data["encoded"])
        self.assertFalse(Path(script).exists())
        for encoded in (data["encoded"], None):
            self.assertTrue(labmon_ephemeral.install_verified_script(script, data["sha"], encoded))
        ast.parse(Path(script).read_text(), feature_version=(3, 8))
        bundle = workerctl.worker_zipapp_bytes()
        self.assertLessEqual(len(bundle), 351459)
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            self.assertFalse(any("colab_vm_guard" in n for n in archive.namelist()))

    def test_strict_final_receipt(self):
        obj = guard._reader(self.state)
        self.assertEqual(guard.delivery(self.state, obj), "not_required")
        self.state["require_drive_sync"] = True
        self.assertEqual(guard.delivery(self.state, obj), "pending")
        (self.root / ".sync_token").write_text("v1")
        good = dict(stage="ok", run_id="vm", attempt_id="a", final_ok=True, committed_token="v1",
                    final_token="v1", last_gen="g1", final_gen="g1")
        for change in (dict(final_ok=False), dict(attempt_id="b"), dict(run_id="old"), dict(final_token=""),
                       dict(final_gen="g0"), dict(ckpt_err_kind="io"), {}):
            (self.root / ".sync_state.json").write_text(json.dumps(dict(good, **change)))
            self.assertEqual(guard.delivery(self.state, obj) == "confirmed", not change)

    def test_release_and_start_are_mutually_exclusive(self):
        state = self.state
        guard.publish_guard_state(self.root, state)
        old = guard.identity(state)
        start = dict(attempt_id="b", lease_id="l2", gen=2, instance_id="vm")

        class Agent:
            instance_id = "vm"
            _lease_cv = threading.Condition()
            _lease_gen = 1
            _active_lease = _pending_lease = None
            _last_lease_identity = dict(attempt_id="a", lease_id="lease")
            _mono = staticmethod(lambda: 10)
            _safe_lease_dir = staticmethod(lambda aid: aid)

            def _enqueue_pool_op(self, op, p):
                return {"ok": True, "data": {}}

        agent = guard.guarded_class(Agent, self.root)()
        self.assertTrue(agent._enqueue_pool_op("pool_lease_start", start)["ok"])
        args = dict(now_mono=150, inspect=lambda _: ("ended", "confirmed"), immediate=True)
        self.assertFalse(guard.claim_release(self.root, old, **args))
        cur = guard.read_guard_state(self.root)
        self.assertEqual(cur["lease_gen"], 2)
        self.assertTrue(guard.claim_release(self.root, guard.identity(cur), **args))
        self.assertFalse(agent._enqueue_pool_op("pool_lease_start", start)["ok"])

    def test_local_usage_terminal(self):
        root = self.root / "hosts" / "demo"
        root.mkdir(parents=True)
        write_atomic(root / "status.json", '{"running":[{"attempt_id":"a"}]}')
        self.assertEqual(guard.inspect_attempt(self.state)[0], "running")
        write_atomic(root / "status.json", '{"running":[]}')
        self.assertEqual(guard.inspect_attempt(self.state)[0], "unknown")
        (root / "usage.jsonl").write_text('{"attempt_id":"a","rc":0,"t1":123}\n')
        self.assertEqual(guard.inspect_attempt(self.state), ("ended", "not_required"))

    def test_forced_stop_rechecks_processes_before_rescue(self):
        root = self.root / "hosts" / "demo"
        root.mkdir(parents=True)
        job = dict(attempt_id="a", pid=42, pstart=7)
        for field in ("running", "waiting"):
            with self.subTest(field=field), patch.dict(sys.modules, worker=worker), \
                    patch.object(common, "alive", return_value=True) as up, \
                    patch.object(common, "pstart", return_value=7), \
                    patch.object(osutil, "is_pgrp_alive", return_value=True) as live, \
                    patch.object(guard, "stop_owned_compute", return_value=True):
                write_atomic(root / "status.json", json.dumps({field: [job if field == "running" else {"name": "q"}]}))
                state = dict(self.state, board_seen=0, require_drive_sync=True)
                guard.publish_guard_state(self.root, state)
                guard._check_runtime_limit(self.root, 3600)
                current = guard.read_guard_state(self.root)
                self.assertTrue(current["forced_end"])
                self.assertEqual(guard.inspect_attempt(current)[0], "running")
                up.return_value = False
                if field == "running":
                    self.assertEqual(guard.inspect_attempt(current)[0], "running")
                    live.assert_called_with(42)
                live.return_value = False
                for t in (3601, 5400, 5401):
                    self.assertEqual(guard.claim_release(self.root, guard.identity(state), now_mono=t), t == 5401)
                    current = guard.read_guard_state(self.root)
                    self.assertEqual((current["result_state"], current["rescue_started"]), ("pending", 3601))
                    self.assertEqual(current["guard_state"], "releasing" if t == 5401 else "rescuing")
                self.assertEqual(guard.inspect_attempt(dict(current, require_drive_sync=False)), ("ended", "not_required"))

    def test_only_registered_push_can_resume(self):
        status = dict(self.state, project="demo", submitted_by="alice")
        root = "/tmp/labmon/leases/a"
        data = dict(dest_remote_spec="pool/users/alice/projects/demo/out", base_dir=root + "/work",
                    ckpt_dir=root + "/ckpt", out_dir=root + "/out", run_id="vm", attempt_id="a",
                    pool_root="pool", user="alice")
        auth = colab_drive.DriveAuthProvider(remote="demo", env={})
        args = dict(auth_provider=auth, colab_bin="colab", server="test")
        good = dict(ok=True, final_ok=True, stage="ok", run_id="vm", attempt_id="a")
        pending = [{"ok": True}] + [dict(good, **change) for change in
                                   (dict(final_ok=False), dict(stage="error"), dict(attempt_id="b"), dict(run_id="old"))]
        with patch.object(colab_drive.EP, "find_colab_bin", return_value="colab"), \
                patch.object(auth, "run_with_auth", side_effect=[OSError(), *pending, good]):
            with self.assertRaises(OSError):
                colab_drive.run_remote_drive_action("push_out", dict(data, access_token="不可留存"), **args)
            retry = colab_drive.pending_push(None, "test", status, "pool", ["alice"], "demo")
            self.assertEqual(retry, data)
            self.assertIsNone(colab_drive.pending_push(None, "test", status, "pool", [], "demo"))
            self.assertIsNone(colab_drive.pending_push(None, "test", dict(status, project="other"), "pool", ["alice"], "demo"))
            for receipt in pending:
                self.assertEqual(colab_drive.sync_remote_push_out(**retry, **args), receipt)
                self.assertEqual(colab_drive.pending_push(None, "test", status, "pool", ["alice"], "demo"), data)
            daemon = colab_host.ColabHostDaemon(pool_id="colab:alice", urls=["https://board.invalid"], token="合成",
                                                state_path=self.root / "host.json", runner=MagicMock(), requester=MagicMock(),
                                                drive_remote="demo", pool_root="pool", sleep=lambda _: None)
            daemon.drive_auth = auth
            daemon.reconciled = True
            daemon._pool_members = ["alice"]
            with patch.object(daemon, "_vm_status", return_value=dict(status, guard_state="rescuing", accepted=True)) as probe:
                daemon._check_delivery("test", status)
                self.assertEqual(probe.call_args.kwargs, {"takeover": True})
            self.assertIsNone(colab_drive.pending_push(None, "test", status, "pool", ["alice"], "demo"))

    def test_guarded_agent_uses_real_upstream(self):
        cls = guard.guarded_class(labmon_agent.EphemeralAgent, self.root)
        state = dict(self.state, guard_state="rescuing", result_state="pending", rescue_started=10, require_drive_sync=True)
        guard.publish_guard_state(self.root, state)
        agent = cls(urls=["https://board.invalid"], project="demo", host_id="demo", token="", agent_token="合成",
                    instance_id="vm", colab_pool="colab:alice", lease_id="lease", attempt_id="a", lease_gen=1,
                    worker_dir=str(self.root), worker_home=str(self.root), mono_clock=lambda: 610,
                    started_at=1000, jobs_file=str(self.root / "jobs.txt"))
        pl = agent._build_ephemeral_meta()["pool_lease"]
        self.assertEqual(guard.identity(pl), guard.identity(state))
        self.assertEqual((pl["rescue_rem_s"], pl["rescue_hard_rem_s"]), (900, 1200))
        with patch.dict(os.environ, LABMON_AGENT_TOKEN="不可见", LABMON_TOKEN="不可见"):
            self.assertFalse({"LABMON_AGENT_TOKEN", "LABMON_TOKEN"}.intersection(agent._build_worker_env()))

    def test_control_and_shutdown_fallback(self):
        state = dict(self.state, guard_state="rescuing", rescue_started=10)
        guard.publish_guard_state(self.root, state)
        self.assertFalse(guard.update_control(self.root, dict(state, lease_gen=2, limit=True), 100))
        self.assertTrue(guard.update_control(self.root, dict(state, takeover=True), 1800))
        self.assertEqual(guard.read_guard_state(self.root)["takeover_until"], 1810)
        self.assertFalse(guard.update_control(self.root, dict(state, takeover=True), 1810))
        state["release_claimed"] = True
        guard.publish_guard_state(self.root, state)
        with patch.object(guard, "unassign_current_runtime", return_value=False) as cancel, \
                patch.object(guard, "stop_owned_compute") as stop:
            guard._release_runtime(self.root, wait=lambda _: None)
        self.assertEqual(cancel.call_count, 2)
        stop.assert_called_once()
        self.assertEqual(guard.read_guard_state(self.root)["guard_state"], "fallback")

    def test_kernel_starts_once(self):
        root = self.root / "vm"
        root.mkdir()
        args = dict(self.state, host_id="demo", worker_home=str(self.root / "worker"))
        payload = colab_relay.guard_payload(args, "launch")
        source = colab_relay.remote_source(("launch_detached", "guard_status"))
        ns = {}
        exec(compile(source, "<合成内核>", "exec"), ns)
        ns["_guard_script"] = lambda iid: str(root / "guard.py")
        ns["_read_proc_stat"] = lambda pid: (pid, 123)
        command = dict(argv=["ephemeral"], cwd=str(self.root), log=str(self.root / "log"),
                       zipapp_b64=colab_relay.base64.b64encode(workerctl.worker_zipapp_bytes()).decode(),
                       zipapp_path=str(self.root / "worker.pyz"), guard=payload)
        handles = []

        def fake_spawn(argv, **kw):
            if argv[-1] == "watch":
                import fcntl
                pf = (root / "guard.pid").open("w", encoding="utf-8")
                handles.append(pf)
                fcntl.flock(pf, fcntl.LOCK_EX)
                pf.write("11")
                pf.flush()
                guard.publish_guard_state(root, dict(guard.read_guard_state(root), guard_pid=11))
                self.assertNotIn("LABMON_AGENT_TOKEN", kw["env"])
                return MagicMock(pid=11, poll=lambda: None)
            return MagicMock(pid=22)

        try:
            with patch.object(guard.subprocess, "Popen", side_effect=fake_spawn) as spawn:
                for _ in range(2):
                    self.assertEqual(ns["launch_detached"](command)["pid"], 22)
                self.assertEqual(spawn.call_count, 2)
                self.assertEqual(ns["guard_status"](self.state)["guard_pid"], 11)
        finally:
            for pf in handles:
                pf.close()
