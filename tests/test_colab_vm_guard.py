"""用合成的本地 worker 状态和假 HTTP 验证独立看门狗。"""
import ast
import io
import json
import os
from pathlib import Path
import runpy
import sys
import threading
import time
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
        for idle in (0, 180, 86400):
            state = dict(idle_release_s=idle)
            for t in (0, 2000):
                self.assertFalse(guard.decide_release(state, ("unknown", "unknown"), now_mono=t))
            for t in (0, 119 + idle, 120 + idle):
                self.assertFalse(guard.decide_release(state, ("ended", "confirmed"), now_mono=2001 + t))

    def test_rescue_deadline(self):
        state = {}
        for t in (0, 1499, 1500, 1799, 1800):
            due = guard.decide_release(state, ("ended", "pending"), now_mono=t)
            self.assertFalse(due)
            self.assertEqual(state.get("delivery_expired", False), t == 1800)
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

    def test_cancel_guard_respects_writer_live_slot_generation_and_marker(self):
        root = self.root/"guards"/"vm"
        root.mkdir(parents=True)
        vm = dict(self.state, cleaned=True, guard_state="idle", compute_state="ended",
                  prepare="old", prepare_gen=2, prepare_until=50)
        guard.publish_guard_state(root, vm)
        req = dict(vm, drive_action="cancel_prepare", cancel_attempt_id="target", next_gen=2)
        report = {}
        self.assertFalse(guard.update_control(root, req, 49, report=report))
        self.assertEqual(report["reject_code"], "other_prepare")
        with guard._drive_lock(root, "vm") as acquired:
            self.assertTrue(acquired)
            self.assertFalse(guard.update_control(root, req, 51, report=report))
            self.assertEqual(report["reject_code"], "drive_writer_busy")
        marker = self.root/"leases"/"old"/"public.json"
        marker.parent.mkdir(parents=True)
        marker.write_text(json.dumps(dict(attempt_id="old", lease_gen=3)))
        self.assertFalse(guard.update_control(root, req, 52, report=report))
        self.assertEqual(report["reject_code"], "identity_mismatch")
        self.assertEqual(guard.read_guard_state(root), vm)
        marker.write_text(json.dumps(dict(attempt_id="old", lease_gen=2)))
        self.assertTrue(guard.update_control(root, req, 53))
        self.assertFalse(marker.exists())
        self.assertTrue(guard.update_control(root, req, 54))
        for aid in ("old", "target"):
            self.assertFalse(guard.update_control(root, dict(vm, prepare=aid, next_gen=2), 55))
        state = guard.read_guard_state(root)
        self.assertEqual(state["cancelled_prepares"], dict(old=2, target=2))
        state.update(prepare="a", prepare_gen=3, prepare_until=2)
        guard.publish_guard_state(root, state)
        self.assertFalse(guard.update_control(root, dict(req, append_slot=True, cancel_attempt_id="new"), 60, report=report))
        self.assertEqual(report["reject_code"], "prepare_active")
        self.assertEqual(guard.read_guard_state(root), state)

    def test_legacy_cancel_needs_fresh_lock_and_report_is_bounded(self):
        root = self.root/"guards"/"vm"
        root.mkdir(parents=True)
        vm = dict(self.state, cleaned=True, guard_state="idle", compute_state="ended",
                  cancelled_prepares=["previous", "target"])
        guard.publish_guard_state(root, vm)
        request = dict(vm, drive_action="cancel_prepare", cancel_attempt_id="target", next_gen=2)
        with guard._drive_lock(root, "vm") as acquired:
            self.assertTrue(acquired)
            self.assertFalse(guard.update_control(root, request, 50))
        self.assertEqual(guard.read_guard_state(root), vm)
        self.assertTrue(guard.update_control(root, request, 51))
        state = guard.read_guard_state(root)
        self.assertEqual(state["cancelled_prepares"], {"previous": None, "target": 2})
        for n in range(6):
            state["cancelled_prepares"][str(n)] = 2
        report = guard.guard_report(state, 52)["cancel_guard"]
        self.assertEqual(report["cancelled"], {str(n): 2 for n in range(2, 6)})
        self.assertEqual(set(report), {"launch", "prepare", "gen", "cancelled"})

    def test_targeted_status_rechecks_disk_and_never_accepts_a_bare_true(self):
        from labmon.colab_vm_isolation import cancel_proven
        script = self.root / "guard.py"
        script.write_bytes(colab_relay.guard_script_bytes())
        vm = dict(self.state, cancelled_prepares=dict(target=2, b=2, c=2, d=2, e=2))
        guard.publish_guard_state(self.root, vm)
        self.enterContext(patch.object(labmon_ephemeral, "_guard_script", return_value=str(script)))
        reply = labmon_ephemeral.guard_status(dict(vm, cancel_attempt_id="target"))
        self.assertEqual((reply["guard_version"], reply["prepare_cancel_protocol"]), (1, 2))
        self.assertEqual(reply["cancel_guard"]["cancelled"], {"target": 2})
        self.assertTrue(cancel_proven(reply, "launch", "target", 2))
        script.write_text("from labmon.colab_vm_guard import read_guard_state, PREPARE_CANCEL_PROTOCOL\n"
                          "def update_control(*args): return True\n")
        req = dict(self.state, cancel_attempt_id="target", next_gen=2, drive_action="cancel_prepare")
        for change in (dict(cancelled_prepares=["target"]), dict(cancelled_prepares={}),
                       dict(cancelled_prepares={"target": True}), dict(release_claimed=True),
                       dict(prepare="target"), dict(slot_states={"target": dict(self.state, attempt_id="target")})):
            guard.publish_guard_state(self.root, dict(vm, **change))
            result = labmon_ephemeral.guard_status(req)
            self.assertFalse(result["accepted"])
            self.assertEqual(result["reject_code"], "cancel_proof_missing")

    def test_compat_checks_live_queue_and_process_groups(self):
        vm = dict(self.state, cleaned=True, guard_state="idle", compute_state="ended", result_state="confirmed")
        self.enterContext(patch.object(guard, "_live_guard", return_value=True))
        reader = labmon_agent.EphemeralAgent
        self.enterContext(patch.object(reader, "_worker_running", return_value=False))
        status = self.enterContext(patch.object(reader, "_read_status_local"))
        for sample in (None, dict(waiting=[{}]), dict(running=[{}])):
            status.return_value = sample
            self.assertEqual(guard._compat_compute(self.root, vm), "guard_state_unknown")
        status.return_value = dict(running=[], waiting=[])
        with patch.object(reader, "_inspect_live_queues", return_value=(True, False)):
            self.assertEqual(guard._compat_compute(self.root, vm), "guard_compat_unsafe")
        vm["stop_groups"] = [dict(attempt_id="a", pid=42)]
        with patch.object(osutil, "is_pgrp_alive", return_value=True):
            self.assertEqual(guard._compat_compute(self.root, vm), "guard_compat_unsafe")

    def test_compat_fails_closed_under_both_locks(self):
        import hashlib
        root = self.root / "guard" / "vm"
        root.mkdir(parents=True)
        (root / "guard.py").write_bytes(b"demo")
        digest = hashlib.sha256(b"demo").hexdigest()
        vm = dict(self.state, cleaned=True, guard_state="idle", compute_state="ended", result_state="confirmed")
        req = dict(vm, cancel_attempt_id="target", next_gen=2)
        self.enterContext(patch.object(guard, "_live_guard", return_value=True))
        check = self.enterContext(patch.object(guard, "inspect_attempt", return_value=("unknown", "confirmed")))
        report = {}
        for fields in ({}, dict(cleaned=False), dict(lease_gen=2), dict(stop_requested=True), dict(release_claimed=True),
                       dict(vm_launch_op_id="other"), dict(slot_states={"b": dict(self.state, attempt_id="b")}), dict(shared=True)):
            state = dict(vm, **fields)
            guard.publish_guard_state(root, state)
            self.assertFalse(guard.compat_cancel(root, req, report, digest))
            self.assertEqual(guard.read_guard_state(root), state)
        check.assert_called_once_with(vm, require_empty=True)
        guard.publish_guard_state(root, vm)
        with guard._drive_lock(root, "vm"):
            self.assertFalse(guard.compat_cancel(root, req, report, digest))
            self.assertEqual(report["reject_code"], "drive_writer_busy")
        self.assertFalse(guard.compat_cancel(root, req, report, "wrong"))
        self.assertEqual(report["reject_code"], "guard_protocol_unknown")
        self.assertEqual(guard.read_guard_state(root), vm)

    def test_recovery_excludes_release_under_guard_lock(self):
        for flag in ("recovery", "recovery_keep"):
            state = dict(self.state, **{flag: True})
            guard.publish_guard_state(self.root, state)
            self.assertFalse(guard.decide_release(state, ("ended", "confirmed"), now_mono=1, immediate=True))
            self.assertFalse(guard.claim_release(self.root, guard.identity(state), now_mono=2,
                                                 inspect=lambda _: ("ended", "confirmed"), immediate=True))
            self.assertFalse(guard.read_guard_state(self.root).get("release_claimed"))

    def test_recovery_requires_vram_unless_cpu_binding_matches(self):
        state = dict(self.state, accel="CPU", is_cpu_only=True, sync_mode="off", terminal=True)
        status = dict(running=[], waiting=[], info=dict(gpus=[]))
        self.enterContext(patch.object(labmon_agent.EphemeralAgent, "_worker_running", return_value=False))
        self.enterContext(patch.object(labmon_agent.EphemeralAgent, "_read_status_local", return_value=status))
        which = self.enterContext(patch.object(labmon_agent.shutil, "which", return_value=None))
        self.assertEqual(guard._recovery_compute(state), ("ended", "not_required"))
        with self.assertRaises(ValueError):
            guard._recovery_compute(dict(state, terminal=False, forced_end=True))
        which.assert_not_called()
        for change in (dict(accel="A100"), dict(accel=None), dict(is_cpu_only=None),
                       dict(is_cpu_only=1), dict(is_cpu_only=False), dict(gpu_used=True)):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "显存"):
                guard._recovery_compute(dict(state, **change))
        which.return_value = "nvidia-smi"
        with patch.object(labmon_agent, "_gpu_output", side_effect=["", "0, 1"]), self.assertRaisesRegex(ValueError, "显存"):
            guard._recovery_compute(dict(state, accel="A100"))

    def test_auto_sync_counts_failures_not_heartbeats(self):
        self.state.update(sync_mode="auto", compute_state="ended", result_state="pending")
        guard.publish_guard_state(self.root, self.state)
        for n, reason in enumerate(("result_unconfirmed", "missing_target"), 1):
            request = dict(self.state, drive_action="failed", guard_reason=reason)
            self.assertTrue(guard.update_control(self.root, request, n))
            state = guard.read_guard_state(self.root)
            for now in (n, n + 1):
                self.assertEqual(guard.guard_report(state, now)["sync_fail_count"], n)
        self.assertEqual(state["guard_reason"], "missing_target")
        guard.decide_release(state, ("ended", "confirmed"), now_mono=4)
        self.assertEqual(guard.guard_report(state, 5)["sync_fail_count"], 0)

    def test_atomic_script_and_bundle(self):
        data = colab_relay.guard_payload(self.state, "launch")
        script = str(self.root / "guard.py")
        with self.assertRaises(ValueError):
            labmon_ephemeral.install_verified_script(script, "bad", data["encoded"])
        self.assertFalse(Path(script).exists())
        for encoded in (data["encoded"], None):
            self.assertTrue(labmon_ephemeral.install_verified_script(script, data["sha"], encoded))
        ast.parse(Path(script).read_text(), feature_version=(3, 8))
        standalone = runpy.run_path(script)
        self.assertEqual(standalone["DRIVE_KEYS"], guard.DRIVE_KEYS)
        self.assertTrue(callable(standalone["_archive_attempt"]))
        bundle = workerctl.worker_zipapp_bytes()
        self.assertLessEqual(len(bundle), workerctl.WORKER_ZIPAPP_MAX_BYTES)
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            self.assertFalse(any("colab_vm_guard" in n or "colab_vm_isolation" in n for n in archive.namelist()))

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

    def test_offline_claim_rechecks_control_under_lock(self):
        state = dict(self.state, board_seen=0, control_seen=30)
        guard.publish_guard_state(self.root, state)
        args = dict(inspect=lambda _: ("ended", "confirmed"), immediate=True, offline_s=3600)
        identity = guard.identity(state)
        self.assertFalse(guard.claim_release(self.root, identity, now_mono=3629, **args))
        self.assertTrue(guard.claim_release(self.root, identity, now_mono=3630, **args))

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

    def test_stop_holds_binding_lock_through_worker_command(self):
        if os.name != "posix":
            self.skipTest("需要文件锁")
        import fcntl
        state = dict(self.state, board_seen=0)
        guard.publish_guard_state(self.root, state)
        order = []
        entered = threading.Event()

        def bind():
            entered.set()
            with guard.locked(self.root):
                current = guard.read_guard_state(self.root)
                current.update(cleaned=True, guard_state="idle")
                self.assertFalse(guard._stop_blocks_start(current))
                guard._bind(current, dict(attempt_id="c", lease_id="other", gen=3, ckpt_dir="c"), 3601)
                guard.publish_guard_state(self.root, current)
                order.append("绑定")

        thread = threading.Thread(target=bind)

        def stop(cmd, **kwargs):
            self.assertIn("stop", cmd)
            thread.start()
            self.assertTrue(entered.wait(2))
            with (self.root/"guard.lock").open("r", encoding="utf-8") as handle:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(guard.identity(guard.read_guard_state(self.root)), guard.identity(state))
            order.append("停止")
            return MagicMock(returncode=0)

        with patch.object(guard.subprocess, "run", side_effect=stop), patch.object(
                guard, "inspect_attempt", return_value=("ended", "not_required")):
            guard._check_runtime_limit(self.root, 3600)
            thread.join(2)
        self.assertEqual(order, ["停止", "绑定"])
        self.assertEqual(guard.read_guard_state(self.root)["attempt_id"], "c")

    def test_missing_birth_survives_guard_reload_and_empty_status(self):
        folder = self.root/"hosts/demo"
        folder.mkdir(parents=True)
        guard.publish_guard_state(self.root, dict(self.state, shared=True, board_seen=0))
        write_atomic(folder/"status.json", '{"running":[{"pid":42,"attempt_id":"a"}]}')
        with patch.object(labmon_agent, "_kill_pgrp") as signal_group, patch.object(
                osutil, "is_pgrp_alive", return_value=True) as live, patch.object(common, "alive", return_value=False):
            guard._check_runtime_limit(self.root, 3600)
            write_atomic(folder/"status.json", '{"running":[]}')
            guard._check_runtime_limit(self.root, 3610)
            cur = guard.read_guard_state(self.root)
            self.assertEqual(cur["stop_groups"], [dict(pid=42, attempt_id="a", pstart=None)])
            self.assertFalse(cur.get("forced_end"))
            self.assertEqual(guard.inspect_attempt(cur)[0], "running")
            live.assert_called_with(42)
            live.return_value = False
            self.assertEqual(guard.inspect_attempt(cur)[0], "ended")
            signal_group.assert_not_called()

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
                    self.assertFalse(guard.claim_release(self.root, guard.identity(state), now_mono=t))
                    current = guard.read_guard_state(self.root)
                    self.assertEqual((current["result_state"], current["rescue_started"]), ("pending", 3601))
                    self.assertEqual(current["guard_state"], "rescuing")
                    self.assertEqual(current.get("delivery_expired", False), t == 5401)
                self.assertEqual(guard.inspect_attempt(dict(current, require_drive_sync=False)), ("ended", "not_required"))

    def test_shared_forced_stop_rechecks_each_group_before_vm_release(self):
        root = self.root / "hosts" / "demo"
        root.mkdir(parents=True)
        jobs = [dict(attempt_id=aid, pid=pid, pstart=7) for aid, pid in (("a", 42), ("b", 43))]
        write_atomic(root / "status.json", json.dumps({"running": jobs}))
        vm = dict(self.state, board_seen=0, task_limit=100, require_drive_sync=True)
        guard._append_slot(vm, dict(attempt_id="b", lease_id="lease", gen=2, ckpt_dir=str(self.root / "b")), 1)
        guard.publish_guard_state(self.root, vm)
        expected = guard.identity(vm)
        live = {42, 43}
        with patch.dict(sys.modules, worker=worker), patch.object(common, "alive", return_value=False), \
                patch.object(common, "pstart", return_value=7), \
                patch.object(osutil, "is_pgrp_alive", side_effect=live.__contains__), \
                patch.object(labmon_agent, "_kill_pgrp", return_value=True) as stop:
            guard._check_runtime_limit(self.root, 100)
            stop.assert_called_once_with(42, pstart=7, worker_home=str(self.root))
            a, b = guard.guard_slots(guard.read_guard_state(self.root))
            self.assertTrue(a["forced_end"])
            self.assertFalse(b.get("forced_end"))
            self.assertEqual(guard.inspect_attempt(a), ("running", "unknown"))
            live.remove(42)
            self.assertFalse(guard.claim_release(self.root, expected, now_mono=101))
            a, b = guard.guard_slots(guard.read_guard_state(self.root))
            self.assertEqual((a["compute_state"], a["result_state"], a.get("rescue_started")), ("ended", "pending", 101))
            self.assertEqual(b["compute_state"], "running")

            # 看板失联满一小时，首槽抢救期已过，末槽残留进程组仍须阻止整机释放。
            guard._check_runtime_limit(self.root, 3600)
            stop.assert_called_with(43, pstart=7, worker_home=str(self.root))
            self.assertFalse(guard.claim_release(self.root, expected, now_mono=3600))
            b = guard.guard_slot(guard.read_guard_state(self.root), "b")
            self.assertTrue(b["forced_end"])
            self.assertEqual(guard.inspect_attempt(b), ("running", "unknown"))
            live.clear()
            for t in (3601, 3720, 3721):
                self.assertFalse(guard.claim_release(self.root, expected, now_mono=t))
            current = guard.read_guard_state(self.root)
            self.assertTrue(guard.guard_slot(current, "a")["delivery_expired"])
            self.assertFalse(current.get("release_claimed"))

    def test_requeued_usage_and_live_queues_prevent_release_after_folding(self):
        folder = self.root / "hosts/demo"
        (folder/"queues").mkdir(parents=True)
        vm = dict(self.state, board_seen=0)
        guard._append_slot(vm, dict(attempt_id="b", lease_id="lease", gen=2, ckpt_dir=str(self.root/"b/ckpt")), 1)
        a, b = guard.guard_slots(vm)
        a.update(cleaned=True, result_state="not_required")
        status = dict(running=[], waiting=[], queues=[dict(root=str(self.root), jobs="jobs.txt", empty=False)])
        write_atomic(folder/"status.json", json.dumps(status))
        rows = [dict(attempt_id="b", rc=0, t1=1, **{k: True}) for k in ("requeued", "void", "proxy", "fenced")]
        write_atomic(folder/"usage.jsonl", "".join(json.dumps(row)+"\n" for row in rows))
        self.assertNotEqual(guard.inspect_attempt(b)[0], "ended")
        guard.publish_guard_state(self.root, vm)
        self.assertFalse(guard.claim_release(self.root, guard.identity(vm), now_mono=2, immediate=True))
        write_atomic(folder/"usage.jsonl", "".join(json.dumps(row)+"\n" for row in rows) +
                     '{"attempt_id":"b","t1":2,"rc":0}\n')
        self.assertFalse(guard.claim_release(self.root, guard.identity(vm), now_mono=3, immediate=True))
        b.update(cleaned=True, result_state="not_required")
        vm["last_cleaned"] = "b"
        guard.publish_guard_state(self.root, vm)
        self.assertFalse(guard.claim_release(self.root, guard.identity(vm), now_mono=3, immediate=True))
        retry = dict(status["queues"][0], root=str(self.root/"b/work"))
        write_atomic(folder/"status.json", json.dumps(dict(status, queues=[retry])))
        self.assertFalse(guard.claim_release(self.root, guard.identity(vm), now_mono=3, immediate=True))
        write_atomic(folder/"status.json", '{"running":[],"queues":[]}')
        write_atomic(folder/"queues/other.json", json.dumps(status["queues"][0]))
        write_atomic(self.root/"jobs.txt", "again|echo ok\n")
        self.assertFalse(guard.claim_release(self.root, guard.identity(vm), now_mono=4, immediate=True))

    def test_each_nonterminal_row_is_ignored_and_late_result_is_read(self):
        path = self.root/"usage.jsonl"
        row = dict(attempt_id="a", rc=0, t1=1)
        with path.open("w", encoding="utf-8") as stream:
            for flag in ("requeued", "void", "proxy", "fenced"):
                stream.write(json.dumps(dict(row, **{flag: True}))+"\n")
                stream.flush()
                self.assertFalse(labmon_agent._terminal_usage(path, self.state))
            stream.write(json.dumps(dict(row, rc="unknown"))+"\n")
            stream.flush()
            self.assertFalse(labmon_agent._terminal_usage(path, self.state))
            stream.write(json.dumps(row)+"\n")
        self.assertTrue(labmon_agent._terminal_usage(path, self.state))

    def test_guard_and_agent_reject_missing_identity_and_unknown_worker(self):
        folder = self.root/"hosts/demo"
        folder.mkdir(parents=True)
        job = dict(attempt_id="a", pid=42)
        state = dict(self.state, shared=True)
        write_atomic(folder/"status.json", json.dumps(dict(running=[job])))
        with patch.object(labmon_agent, "_kill_pgrp") as kill:
            self.assertFalse(guard.stop_owned_compute(state))
            kill.assert_not_called()
        write_atomic(folder/"status.json", '{"running":[],"t":1}')
        write_atomic(folder/"worker.pid", "42")
        with patch.object(common, "cmdline", return_value=None), patch.object(osutil, "is_pid_alive", return_value=True):
            self.assertIsNone(guard._reader(state)._worker_running())
            self.assertEqual(guard.inspect_attempt(state)[0], "unknown")
        with patch.object(common, "cmdline", side_effect=OSError()):
            self.assertEqual(guard.inspect_attempt(state)[0], "unknown")

    def test_waiting_identity_and_freshness(self):
        root = str(self.root)
        now = time.time()

        def inspect(row, stamp, shared=True):
            return labmon_agent._slot_compute_state(dict(running=[], waiting=[row], t=stamp, settled_through=time.monotonic()), "a", shared=shared,
                                                    work_dir=root, worker_alive=True, withdrawn_at=time.monotonic()-20)

        for age in (3600, 8000, 16000):
            self.assertEqual(inspect(dict(root=root), now-age), "unknown")
            self.assertEqual(inspect({}, now-age), "running")
        self.assertEqual(inspect(dict(root=root), now), "running")
        self.assertEqual(inspect(dict(root=root, held="drain"), now, False), "ended")
        self.assertEqual(inspect(dict(root=root, held="pause"), now, False), "running")
        self.assertEqual(inspect(dict(attempt_id="b", held="drain"), now, False), "running")

    def test_stale_withdrawn_wait_and_forced_cleanup_reopen_prepare(self):
        folder = self.root / "hosts/demo"
        folder.mkdir(parents=True)
        vm = dict(self.state, board_seen=0)
        guard._append_slot(vm, dict(attempt_id="b", lease_id="lease", gen=2, ckpt_dir=str(self.root/"b/ckpt")), 1)
        a, b = guard.guard_slots(vm)
        a.update(cleaned=True, result_state="not_required")
        b.update(stop_requested=True, forced_end=True, withdrawn_at=10)
        status = dict(t=1, running=[], waiting=[dict(root=str(self.root/"b/work"))])
        write_atomic(folder/"status.json", json.dumps(status))
        with patch.object(common, "alive", return_value=True):
            self.assertEqual(guard.inspect_attempt(b)[0], "unknown")
            write_atomic(folder/"status.json", json.dumps(dict(t=time.time(), settled_through=time.monotonic(), running=[])))
            self.assertEqual(guard.inspect_attempt(b), ("ended", "not_required"))
            b.update(cleaned=True, compute_state="ended", guard_state="idle", result_state="not_required")
            vm["last_cleaned"] = "b"
            guard.publish_guard_state(self.root, vm)
            self.assertTrue(guard.update_control(self.root, dict(vm, prepare="next", next_gen=3), 11))
            self.assertNotIn("stop_requested", guard.read_guard_state(self.root))

    def test_shared_forced_stop_allows_live_worker_to_report_terminal(self):
        root = self.root / "hosts" / "demo"
        root.mkdir(parents=True)
        state = dict(self.state, shared=True, forced_end=True)
        write_atomic(root / "status.json", '{"running":[{"attempt_id":"b"}]}')
        with patch.dict(sys.modules, worker=worker), patch.object(common, "alive", return_value=True):
            self.assertEqual(guard.inspect_attempt(state), ("unknown", "unknown"))
            write_atomic(root / "usage.jsonl", '{"attempt_id":"a","rc":1,"t1":123}\n')
            self.assertEqual(guard.inspect_attempt(state), ("ended", "not_required"))

    def test_cleaned_last_forced_slot_still_checks_entire_vm(self):
        folder = self.root / "hosts/demo"
        folder.mkdir(parents=True)
        vm = dict(self.state, board_seen=0)
        guard._append_slot(vm, dict(attempt_id="b", lease_id="lease", gen=2, ckpt_dir=str(self.root/"b")), 1)
        for slot in guard.guard_slots(vm):
            slot.update(cleaned=True, compute_state="ended", drain_confirmed=True, result_state="not_required")
        vm["last_cleaned"] = "b"
        vm["slot_states"]["b"]["forced_end"] = True
        guard.publish_guard_state(self.root, vm)
        self.assertNotIn("slot_states", vm)
        with patch.dict(sys.modules, worker=worker), patch.object(common, "alive", return_value=True), \
                patch.object(common, "pstart", return_value=7), patch.object(osutil, "is_pgrp_alive") as live:
            for aid, alive, ready in (("other", False, False), ("a", True, False), ("b", True, False), ("b", False, True)):
                live.return_value = alive
                write_atomic(folder/"status.json", json.dumps(dict(t=1, running=[dict(attempt_id=aid, pid=42, pstart=7)])))
                self.assertEqual(guard.claim_release(self.root, guard.identity(vm), now_mono=8000, immediate=True), ready)

    def test_empty_slot_withdraws_registration_and_requires_exit_evidence(self):
        folder = self.root / "hosts/demo"
        (folder/"queues").mkdir(parents=True)
        vm = dict(self.state, board_seen=0, cleaned=True, result_state="not_required", compute_state="ended")
        guard._append_slot(vm, dict(attempt_id="b", lease_id="lease", gen=2, ckpt_dir=str(self.root/"b/ckpt")), 1)
        guard.publish_guard_state(self.root, vm)
        reg = folder/"queues/b.json"
        write_atomic(reg, json.dumps(dict(root=str(self.root/"b/work"))))
        with patch.dict(sys.modules, worker=worker), patch.object(common, "alive", return_value=True) as alive:
            guard._check_runtime_limit(self.root, 3600)
            self.assertFalse(guard.claim_release(self.root, guard.identity(vm), now_mono=3600, immediate=True))
            waiting = dict(root=str(self.root/"b/work"), name="task")
            write_atomic(folder/"status.json", json.dumps(dict(running=[], waiting=[waiting])))
            guard._check_runtime_limit(self.root, 3610)
            self.assertFalse(guard.claim_release(self.root, guard.identity(vm), now_mono=3610, immediate=True))
            alive.return_value = False
            guard._check_runtime_limit(self.root, 3620)
            self.assertFalse(reg.exists())
            self.assertFalse(guard.claim_release(self.root, guard.identity(vm), now_mono=3620))
            self.assertFalse(guard.claim_release(self.root, guard.identity(vm), now_mono=3740))
            self.assertTrue(guard.claim_release(self.root, guard.identity(vm), now_mono=3740, immediate=True))

    def test_forced_slot_stale_worker_and_restart_keep_process_evidence(self):
        folder = self.root / "hosts/demo"
        folder.mkdir(parents=True)
        job = dict(attempt_id="a", pid=42, pstart=7)
        write_atomic(folder/"status.json", json.dumps(dict(t=1, running=[job])))
        vm = dict(self.state, board_seen=0, shared=True)
        guard.publish_guard_state(self.root, vm)
        with patch.dict(sys.modules, worker=worker), patch.object(common, "alive", return_value=True), \
                patch.object(common, "pstart", return_value=7), patch.object(osutil, "is_pgrp_alive") as live, \
                patch.object(labmon_agent, "_kill_pgrp", return_value=True):
            guard._check_runtime_limit(self.root, 3600)
            cur = guard.read_guard_state(self.root)
            live.return_value = False
            write_atomic(folder/"status.json", json.dumps(dict(t=time.time(), running=[job])))
            self.assertEqual(guard.inspect_attempt(cur)[0], "running")
            write_atomic(folder/"status.json", json.dumps(dict(t=1, running=[job])))
            write_atomic(folder/"usage.jsonl", '{"attempt_id":"a","rc":1,"t1":123}\n')
            self.assertEqual(guard.inspect_attempt(dict(cur))[0], "unknown")
            (folder/"usage.jsonl").unlink()
            write_atomic(folder/"status.json", '{"running":[],"waiting":[]}')
            live.return_value = True
            self.assertEqual(guard.inspect_attempt(cur)[0], "running")
            live.return_value = False
            self.assertEqual(guard.inspect_attempt(cur)[0], "unknown")
            write_atomic(folder/"status.json", json.dumps(dict(t=time.time(), settled_through=time.monotonic(), running=[])))
            self.assertEqual(guard.inspect_attempt(cur), ("ended", "not_required"))

    def test_empty_slot_needs_post_withdrawal_snapshot_or_stopped_worker(self):
        folder = self.root / "hosts/demo"
        folder.mkdir(parents=True)
        vm = dict(self.state, board_seen=0, shared=True)
        guard.publish_guard_state(self.root, vm)
        with patch.object(common, "alive", return_value=True):
            write_atomic(folder/"status.json", '{"running":[],"t":1}')
            guard._check_runtime_limit(self.root, 3600)
            cur = guard.read_guard_state(self.root)
            self.assertEqual(guard.inspect_attempt(cur)[0], "unknown")
            for status in (dict(running=None), dict(running=[dict(pid=99)]), dict(running=[], waiting=[{}])):
                write_atomic(folder/"status.json", json.dumps(dict(status, t=time.time())))
                self.assertNotEqual(guard.inspect_attempt(cur)[0], "ended")
            write_atomic(folder/"status.json", json.dumps(dict(t=time.time(), settled_through=time.monotonic(), running=[], waiting=[])))
            self.assertEqual(guard.inspect_attempt(cur), ("ended", "not_required"))

    def test_only_registered_push_can_resume(self):
        status = dict(self.state, project="demo", submitted_by="alice")
        root = "/tmp/labmon/leases/a"
        data = dict(dest_remote_spec="pool/users/alice/projects/demo/out", base_dir=root + "/work",
                    ckpt_dir=root + "/ckpt", out_dir=root + "/out", run_id="vm", attempt_id="a",
                    pool_root="pool", user="alice")
        auth = colab_drive.DriveAuthProvider(env={})
        args = dict(auth_provider=auth, colab_bin="colab", server="test")
        good = dict(ok=True, final_ok=True, stage="ok", run_id="vm", attempt_id="a")
        pending = [{"ok": True}] + [dict(good, **change) for change in
                                   (dict(final_ok=False), dict(stage="error"), dict(attempt_id="b"), dict(run_id="old"))]
        with patch.object(colab_drive.EP, "find_colab_bin", return_value="colab"), \
                patch.object(auth, "run_with_auth", side_effect=[OSError(), *pending, good]):
            with self.assertRaises(OSError):
                colab_drive.run_remote_drive_action("push_out", dict(data, access_token="不可留存"), **args)
            retry = colab_drive.pending_push(None, "test", status, "pool", ["alice"])
            self.assertEqual(retry, data)
            self.assertIsNone(colab_drive.pending_push(None, "test", status, "pool", []))
            self.assertIsNone(colab_drive.pending_push(None, "test", dict(status, project="other"), "pool", ["alice"]))
            for receipt in pending:
                self.assertEqual(colab_drive.sync_remote_push_out(**retry, **args), receipt)
                self.assertEqual(colab_drive.pending_push(None, "test", status, "pool", ["alice"]), data)
            daemon = colab_host.ColabHostDaemon(pool_id="colab:alice", urls=["https://board.invalid"], token="合成",
                                                state_path=self.root / "host.json", runner=MagicMock(), requester=MagicMock(),
                                                pool_root="pool", sleep=lambda _: None)
            daemon.state.note_managed_session("test", status)
            daemon.drive_auth = auth
            daemon.reconciled = True
            daemon._pool_members = ["alice"]
            with patch.object(daemon, "_vm_status", return_value=dict(status, guard_state="rescuing", accepted=True)) as probe:
                daemon._check_delivery("test", status)
                self.assertEqual(probe.call_args.kwargs, {"takeover": True})
            self.assertIsNone(colab_drive.pending_push(None, "test", status, "pool", ["alice"]))

    def test_expiry_finishes_wait_without_cleanup_or_release(self):
        lease = self.root / "leases/a"
        ckpt = lease / "ckpt"
        ckpt.mkdir(parents=True)
        output = ckpt / "output"
        output.write_text("待取回")
        cls = guard.guarded_class(labmon_agent.EphemeralAgent, self.root)
        agent = cls(urls=["https://board.invalid"], project="demo", host_id="demo", token="", agent_token="合成",
                    instance_id="vm", colab_pool="colab:demo", lease_id="lease", attempt_id="a", lease_gen=1,
                    worker_dir=str(self.root), worker_home=str(self.root), mono_clock=lambda: 1900,
                    leases_root=str(lease.parent), ckpt_dir=str(ckpt), started_at=1)
        agent._active_lease = dict(lease_id="lease", attempt_id="a", lease_gen=1, stage="exited")
        agent._lease_stage = "exited"
        for mode, idle in (("auto", 86400), ("legacy", 3600)):
            state = dict(self.state, sync_mode=mode, idle_release_s=idle, ckpt_dir=str(ckpt),
                         guard_reason="missing_target", rescue_started=100, guard_state="rescuing")
            guard.publish_guard_state(self.root, state)
            with patch.object(agent._stop, "wait", side_effect=AssertionError("到期仍在等待")):
                self.assertEqual(agent._wait_drive_sync_converged("a", True), (False, "本代交付未确认"))
            current = guard.read_guard_state(self.root)
            self.assertTrue(current["delivery_expired"])
            self.assertEqual(current["guard_reason"], "missing_target")
            if mode == "auto":
                self.assertEqual(guard.guard_report(current, 1900)["drive_stage"], "expired")
            for immediate in (False, True):
                self.assertFalse(guard.claim_release(self.root, guard.identity(state), now_mono=1901,
                                 immediate=immediate, inspect=lambda _: ("ended", "pending")))
            self.assertFalse(agent._cleanup_lease_dir(str(lease), expected=guard.identity(state))[0])
            self.assertEqual(output.read_text(), "待取回")
            self.assertFalse(guard.read_guard_state(self.root).get("release_claimed"))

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
        args = dict(self.state, host_id="demo", worker_home=str(self.root / "worker"), accel="CPU", is_cpu_only=True)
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
                state = guard.read_guard_state(root)
                self.assertEqual(state["accel"], "CPU")
                self.assertIs(state["is_cpu_only"], True)
                guard._bind(state, dict(self.state, attempt_id="next"), 2)
                self.assertIs(state["is_cpu_only"], False)
        finally:
            for pf in handles:
                pf.close()
