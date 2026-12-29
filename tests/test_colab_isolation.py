"""未交付产物隔离。只使用临时租约、合成任务和本机文件锁。"""
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from labmon import colab_auto_sync, colab_drive_sync as drive, colab_vm_guard as guard, ephemeral, labmon_agent
from labmon.worker import queue
from tests.sizes import SmallTest, MediumTest
from tests import test_colab_warm_reuse as warm


class IsolationVM:
    def __init__(self, case, job, vram=None):
        self.disk = SimpleNamespace(f_blocks=100, f_bavail=20, f_frsize=1 << 30)
        case.enterContext(patch.object(os, "statvfs", return_value=self.disk))
        self.base = Path(case.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.base / "guard" / job["instance_id"]
        self.root.mkdir(parents=True)
        case.enterContext(patch.dict(sys.modules, labmon_agent=labmon_agent))
        self.agent, _ = warm.TestEphemeralAgentWarmReuse._mk_agent(
            case, str(self.base), mono_box=[2000], colab_pool=job["pool_id"], vram_check_fn=vram)
        case.addCleanup(self.agent.stop)
        self.agent.instance_id = job["instance_id"]
        self.agent.__class__ = guard.guarded_class(labmon_agent.EphemeralAgent, self.root)
        self.agent._register_lease_queue = lambda *args: SimpleNamespace(returncode=0)
        self.agent._flush_pending_tails = lambda **kw: True
        self.agent._ensure_lease_executor = lambda: None
        self.agent._schedule_slot_retry = lambda p: None
        self.aid = job["attempt_id"]
        self.source = self.base / "leases" / self.aid
        self.dest = self.base / "rescue" / job["instance_id"] / self.aid / str(job["lease_gen"])
        vm = dict(instance_id=job["instance_id"], host_id=self.agent.host_id, worker_home=self.agent.worker_home,
                  vm_launch_op_id=job["vm_launch_op_id"], guard_version=1, board_seen=0, idle_release_s=120,
                  lease_gen=0, attempt_id="previous", lease_id="previous", cleaned=True)
        guard.publish_guard_state(self.root, vm)
        self.launch(job)
        (self.source / "out/result").write_text("唯一结果")
        (self.source / "work/.logs/job.log").write_text("输出")
        (self.source / "ckpt/.sync_token").write_text("待确认")

    def launch(self, job, append=False):
        state = guard.read_guard_state(self.root)
        state.update(prepare=job["attempt_id"], prepare_gen=job["lease_gen"], prepare_until=3000, prepare_append=append)
        guard.publish_guard_state(self.root, state)
        payload = dict(job, gen=job["lease_gen"], sync_mode="auto", require_drive_sync=True, append_slot=append,
                       job_name="job", line="job|echo ok", env=dict(LABMON_CKPT_DIR="旧目录", LABMON_SYNC_TOKEN="旧标记"))
        ack = self.agent._enqueue_pool_op("pool_lease_start", payload)
        if not ack["ok"]:
            raise AssertionError(ack)
        self.agent._run_pool_lease_start(self.agent._lease_q.pop()[1])

    def expire(self, job):
        ack = self.agent._enqueue_pool_op("pool_lease_reset", dict(job, gen=job["lease_gen"]))
        if not ack["ok"]:
            raise AssertionError(ack)
        self.reset = self.agent._lease_q.pop()[1]
        state = guard.read_guard_state(self.root)
        guard.guard_slot(state, self.aid)["rescue_started"] = 100
        guard.publish_guard_state(self.root, state)
        self.run_reset()

    def run_reset(self):
        self.agent._run_pool_lease_reset(self.reset)

    def retry_reset(self):
        ack = self.agent._enqueue_pool_op("pool_lease_reset", self.reset)
        if not ack["ok"] or ack["data"].get("idempotent"):
            raise AssertionError(ack)
        self.agent._run_pool_lease_reset(self.agent._lease_q.pop()[1])

    def report(self):
        return ephemeral._norm_pool_lease_meta(self.agent._build_ephemeral_meta()["pool_lease"])

    def revoke(self, case, old, revoke):
        local = dict(instance_id=old["instance_id"], launch_op_id=old["vm_launch_op_id"])
        live = [dict(name=old["session_name"], endpoint=old["endpoint"])]
        def control(name, job, **kwargs):
            case.assertFalse(engine._authorized(previous))
            case.assertEqual(kwargs["drive_action"], "revoke")
            case.assertTrue(guard.update_control(self.root, dict(job, **kwargs), 2000))
        host = SimpleNamespace(pool_id=old["pool_id"], reconciled=True, stop_ev=Event(), sharing=SimpleNamespace(runtime=None),
                               _session_cards=lambda: {}, _is_owned_locally=lambda *args: True, _vm_status=control,
                               state=SimpleNamespace(managed_sessions=lambda: {old["session_name"]: local}))
        engine = colab_auto_sync.AutoSync(host)
        case.addCleanup(engine.pool.shutdown)
        engine.reconcile([old], live)
        previous = engine.current[old["session_name"]]
        with patch.object(engine.pool, "submit") as submit:
            engine.reconcile([revoke], live)
            submit.assert_called_once()
        engine.step(engine.current[old["session_name"]])


class IsolationGuard(MediumTest):
    def setUp(self):
        self.job = dict(instance_id="inst", attempt_id="att", lease_id="lease", lease_gen=1, job_id=7,
                        vm_launch_op_id="launch", project="demo", submitted_by="member", pool_id="colab:pool")
        self.calls = []
        self.vm = IsolationVM(self, self.job, lambda: (self.calls.append(1) is None, ""))
        self.reset = dict(self.job, lease_gen=2, execution_gen=1, drive_action="revoke")

    def authorize_isolation(self):
        self.vm.expire(self.reset)
        self.assertTrue(guard.update_control(self.vm.root, self.reset, 2000))
        return self.vm

    def block_on_vram(self):
        vm = self.authorize_isolation()
        with patch.object(vm.agent, "_vram_check_fn", return_value=(False, "查询失败")):
            vm.run_reset()
        report = vm.report()
        self.assertEqual((report["stage"], report["warm_state"]), ("reset_blocked", "reset_blocked"))
        self.assertEqual(report["isolated_gen"], 1)
        self.assertFalse(vm.source.exists())
        self.assertEqual((vm.dest / "out/result").read_text(), "唯一结果")
        return vm

    def assert_recovered(self, vm, manifest):
        report = vm.report()
        self.assertEqual((report["stage"], report["warm_state"]), ("cleaned", "warm_idle"))
        self.assertEqual((report["isolated_gen"], report["drive_stage"]), (1, "expired"))
        self.assertIn(report["result_state"], ("pending", "failed"))
        self.assertEqual((vm.dest / "manifest.json").read_bytes(), manifest)
        self.assertEqual((vm.dest / "out/result").read_text(), "唯一结果")
        self.assertFalse(vm.source.exists())
        self.assertFalse(vm.agent._lease_env)
        self.assertFalse(vm.agent._active_slots)

    def test_retry_isolated_after_vram_recovers(self):
        vm = self.block_on_vram()
        manifest = (vm.dest / "manifest.json").read_bytes()
        self.assertEqual(json.loads(manifest)["execution_gen"], 1)
        with patch.object(Path, "rename", side_effect=AssertionError("不能重复隔离")):
            vm.run_reset()
        self.assertEqual(self.calls, [1])
        self.assert_recovered(vm, manifest)

    def test_requeued_reset_rechecks_process_and_cleanup(self):
        vm = self.block_on_vram()
        manifest = (vm.dest / "manifest.json").read_bytes()
        with patch.object(vm.agent, "_stop_slot_compute", return_value=(False, "进程尚未退出")):
            vm.retry_reset()
        self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        self.assertFalse(self.calls)
        with patch.object(vm.agent, "_clear_pool_drain", side_effect=OSError()):
            vm.retry_reset()
        self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        vm.retry_reset()
        self.assertEqual(self.calls, [1, 1])
        self.assert_recovered(vm, manifest)

    def test_retry_checks_full_manifest_identity(self):
        vm = self.block_on_vram()
        path = vm.dest / "manifest.json"
        original = json.loads(path.read_text())
        for key in (*guard.DRIVE_KEYS, "execution_gen", "reset_gen", "submitted_by", "project"):
            with self.subTest(key=key):
                value = original[key]
                path.write_text(json.dumps(dict(original, **{key: value + 1 if type(value) is int else "other"})))
                vm.run_reset()
                self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        for data in ("{", "[]", "{}", json.dumps(dict(original, execution_gen=True))):
            with self.subTest(data=data):
                path.write_text(data)
                vm.run_reset()
                self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        self.assertEqual((vm.dest / "out/result").read_text(), "唯一结果")

    def test_cleanup_rechecks_manifest_after_vram(self):
        vm = self.authorize_isolation()

        def check_vram():
            (vm.dest / "manifest.json").write_text("{}")
            return True, ""

        with patch.object(vm.agent, "_vram_check_fn", check_vram):
            vm.run_reset()
        self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        self.assertFalse(guard.read_guard_state(vm.root).get("cleaned"))
        self.assertEqual((vm.dest / "out/result").read_text(), "唯一结果")

    def test_recorded_archive_cannot_change_generation_or_move_back(self):
        vm = self.block_on_vram()
        state = guard.read_guard_state(vm.root)
        for gen in (True, 2):
            guard.publish_guard_state(vm.root, dict(state, isolated_gen=gen))
            vm.run_reset()
            self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        guard.publish_guard_state(vm.root, state)
        vm.dest.rename(vm.source)
        vm.run_reset()
        self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        self.assertEqual((vm.source / "out/result").read_text(), "唯一结果")
        self.assertFalse(vm.dest.exists())

    def test_retry_requires_original_archive_and_absent_source(self):
        vm = self.block_on_vram()
        path = vm.dest / "manifest.json"
        vm.source.mkdir()
        (vm.source / "new").write_text("新文件")
        vm.run_reset()
        self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        self.assertEqual((vm.source / "new").read_text(), "新文件")
        vm.source.rename(vm.base / "new")
        saved = path.rename(vm.base / "saved")
        vm.run_reset()
        self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        path.symlink_to(saved)
        vm.run_reset()
        self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        path.unlink()
        saved.rename(path)
        vm.dest.rename(vm.base / "archive")
        vm.run_reset()
        self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        vm.dest.mkdir()
        for directory in ("out", "work", "ckpt"):
            (vm.dest / directory).mkdir()
        (vm.dest / "manifest.json").write_bytes((vm.base / "archive/manifest.json").read_bytes())
        vm.run_reset()
        self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        self.assertEqual((vm.base / "archive/out/result").read_text(), "唯一结果")

    def test_resume_after_manifest_before_rename(self):
        vm = self.authorize_isolation()
        with patch.object(Path, "rename", side_effect=OSError()):
            vm.run_reset()
        self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        path = vm.source / "manifest.json"
        manifest = path.read_bytes()
        path.write_text("{}")
        vm.retry_reset()
        self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        self.assertFalse(vm.dest.exists())
        path.write_bytes(manifest)
        vm.retry_reset()
        self.assert_recovered(vm, manifest)

    def test_resume_after_rename_before_receipt(self):
        vm = self.authorize_isolation()
        publish = guard.publish_guard_state

        def fail_receipt(root, state):
            if state.get("isolated_gen"):
                raise OSError("回执写入失败")
            publish(root, state)

        with patch.object(guard, "publish_guard_state", side_effect=fail_receipt):
            vm.run_reset()
        self.assertEqual(vm.report()["warm_state"], "reset_blocked")
        self.assertNotIn("isolated_gen", guard.read_guard_state(vm.root))
        manifest = (vm.dest / "manifest.json").read_bytes()
        vm.retry_reset()
        self.assert_recovered(vm, manifest)

    def test_lock_and_stale_authorization(self):
        vm = self.vm
        vm.expire(self.reset)
        for key, value in dict(job_id=8, execution_gen=2, lease_gen=1, vm_launch_op_id="other").items():
            self.assertFalse(guard.update_control(vm.root, dict(self.reset, **{key: value}), 2000))
        self.assertTrue(guard.update_control(vm.root, self.reset, 2000))
        with guard._drive_lock(vm.root, "inst") as acquired:
            self.assertTrue(acquired)
            vm.run_reset()
            self.assertEqual(vm.report()["stage"], "exited")
            self.assertTrue((vm.source / "out/result").exists())
            self.assertFalse(vm.dest.exists())
        with patch.object(drive, "VM_ROOT", vm.base), self.assertRaises(drive.DriveSyncError):
            drive._check_lease(dict(self.reset, automatic=True, run_id="inst", user="member"))
        vm.run_reset()
        self.assertTrue(vm.dest.exists())

    def test_shared_slot_and_fresh_environment(self):
        vm = self.vm
        other = dict(self.job, attempt_id="next", lease_gen=2, job_id=8)
        vm.launch(other, append=True)
        slots = vm.agent._active_slots
        env = slots["next"]["env"]
        for key in ("LABMON_WORK_DIR", "LABMON_CKPT_DIR", "LABMON_OUT_DIR", "TMPDIR"):
            self.assertNotEqual(env[key], slots["att"]["env"][key])
            self.assertTrue(Path(env[key]).is_dir())
        reg = dict(lease=queue.task_lease(env), root=env["LABMON_WORK_DIR"], project="demo")
        with patch.dict(os.environ, LABMON_PUBLIC_ROOT="旧目录", LABMON_SYNC_TOKEN="旧标记"):
            task, _ = queue.task_environment(reg, queue.task_dirs(reg))
        self.assertEqual(task["TMPDIR"], env["TMPDIR"])
        self.assertFalse(task.get("LABMON_SYNC_TOKEN") or task.get("LABMON_PUBLIC_ROOT"))
        vm.expire(self.reset)
        self.assertTrue(guard.update_control(vm.root, self.reset, 2000))
        vm.run_reset()
        self.assertEqual(vm.report()["completed_slots"][0]["isolated_gen"], 1)
        self.assertFalse(self.calls)
        self.assertTrue(Path(env["TMPDIR"]).is_dir())
        self.assertEqual(vm.agent._lease_env, env)
        vm.aid = "next"
        vm.expire(dict(other, lease_gen=3))
        self.assertTrue(guard.update_control(vm.root, dict(other, lease_gen=3, execution_gen=2, drive_action="revoke"), 2000))
        vm.run_reset()
        self.assertEqual(self.calls, [1])
        self.assertEqual(vm.report()["warm_state"], "warm_idle")
        self.assertEqual(guard.read_guard_state(vm.root)["rescue_owner"], "member")

    def test_other_member_blocks_isolation_without_stopping_neighbor(self):
        vm = self.vm
        vm.launch(dict(self.job, attempt_id="neighbor", lease_gen=2, job_id=8, submitted_by="another"), append=True)
        vm.expire(self.reset)
        self.assertTrue(guard.update_control(vm.root, self.reset, 2000))
        vm.run_reset()
        self.assertEqual(vm.agent._active_slots["neighbor"]["stage"], "running")
        self.assertEqual(vm.agent._active_slots["att"]["stage"], "exited")
        self.assertTrue((vm.source / "out/result").is_file())
        self.assertFalse(vm.dest.exists())
        self.assertFalse(self.calls)

    def test_path_fences_and_directory_substitution(self):
        vm = self.vm
        vm.expire(self.reset)
        state = guard.read_guard_state(vm.root)
        slot = vm.agent._active_lease
        for key, value in (("attempt_id", "../other"), ("instance_id", ".."), ("execution_gen", "../1")):
            with self.assertRaises(ValueError):
                guard._archive_attempt(vm.root, dict(state, **{key: value}), slot)
        (vm.base / "rescue").symlink_to(vm.base / "leases", target_is_directory=True)
        with self.assertRaises(ValueError):
            guard._archive_attempt(vm.root, state, slot)
        self.assertTrue((vm.source / "out/result").exists())
        self.assertFalse((vm.base / "leases/inst").exists())
        with self.assertRaises(ValueError):
            guard._archive_attempt(vm.root, state, dict(slot, workspace_id=None))


class DiskGuard(SmallTest):
    def test_exact_threshold_without_scan(self):
        for size, limit in ((50, 10), (400, 40)):
            for delta in (-1, 0, 1):
                stat = SimpleNamespace(f_blocks=size << 30, f_frsize=1, f_bavail=(limit << 30) + delta)
                with patch.object(os, "statvfs", return_value=stat) as read:
                    self.assertEqual(guard.disk_block(Path("guard/inst")), "low" if delta < 0 else "")
                    read.assert_called_once()
        with patch.object(os, "statvfs", side_effect=OSError()):
            self.assertEqual(guard.disk_block(Path("guard/inst")), "unknown")
