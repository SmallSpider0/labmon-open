"""合成 ROCm 设备走真实 worker、准入与共享房间。"""
import json
import os
from pathlib import Path
import tempfile
import subprocess
from unittest import mock

from labmon import borrow, fleet, pool, worker as W
from tests.fixtures import Hosts, running_job
from tests.sizes import LargeTest, SmallTest
from tests.worker.test_amd_sampling import Commands, proc
from tests.worker.test_sim_admit_parity import NOW, _spec


def card(i):
    return dict(i=i, uuid="rocm-test-%d" % i, backend="rocm")


class RocmBindingTest(SmallTest):
    def test_visible_devices(self):
        for system in ("linux", "windows"):
            with mock.patch.dict(os.environ, LABMON_OS=system):
                for cards, ids, mapped in (([card(1)], "1", "0"), ([card(3), card(1)], "1,3", "0,1")):
                    env = W.accel_env(dict(HIP_VISIBLE_DEVICES="4", ROCR_VISIBLE_DEVICES="4"), cards)
                    self.assertEqual((env["LABMON_ACCEL"], env["LABMON_GPU_INDICES"], env["CUDA_VISIBLE_DEVICES"]), ("rocm", ids, ""))
                    if system == "linux":
                        self.assertEqual((env["ROCR_VISIBLE_DEVICES"], env["HIP_VISIBLE_DEVICES"]), (ids, mapped))
                    else:
                        self.assertEqual(env["HIP_VISIBLE_DEVICES"], ids)
                        self.assertNotIn("ROCR_VISIBLE_DEVICES", env)
                for other in ([], ["GPU-old"], [dict(i=1, uuid="MIG-test", backend="mig")], ["mps-0"]):
                    env = W.accel_env(W.accel_env({}, [card(3)]), other)
                    self.assertEqual((env["HIP_VISIBLE_DEVICES"], env["ROCR_VISIBLE_DEVICES"]), ("-1", ""))
                    self.assertEqual(env["LABMON_GPU_INDICES"], "")
        for invalid in (["rocm-raw"], [dict(card(0), i=None)], [card(1)] * 2, [card(1), "GPU-other"]):
            with self.assertRaises(ValueError):
                W.accel_env({}, invalid)

    def test_windows_dotenv(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, LABMON_OS="windows"):
            dotenv = Path(td, "q.env")
            dotenv.write_text("rocr_visible_devices=3\nhip_visible_devices=3\nCUDA_VISIBLE_DEVICES=3\n")
            env = W.accel_env({"rocr_visible_devices": "2"}, [card(1)])
            _, child, _ = W.osutil.build_job_command("j", "demo", str(dotenv), "j.rc", env=env, shell="cmd")
            self.assertFalse(any(k.upper() == "ROCR_VISIBLE_DEVICES" for k in child))
            self.assertEqual(child["HIP_VISIBLE_DEVICES"], "1")
            self.assertEqual(child["CUDA_VISIBLE_DEVICES"], "")

    def test_recover(self):
        env = W.accel_env({}, [card(3), card(1)])
        with mock.patch.object(W.common, "proc_env", lambda pid, k: env.get(k)):
            self.assertEqual(W.measure.recover_binding(7, [card(3), card(1)], 2), ["rocm-test-1", "rocm-test-3"])
            self.assertEqual(W.measure.recover_binding(7, [card(3)], 2), [])
            env.clear()
            self.assertEqual(W.measure.recover_binding(7, [card(1)], 1), [])

    def test_oom(self):
        for line in ("HIP out of memory", "HIP error: out of memory", "hipErrorOutOfMemory",
                     "ROCm out of memory", "CUDA out of memory", "CUBLAS_STATUS_ALLOC_FAILED", "MPS backend out of memory"):
            self.assertRegex(line, W.VRAM_OOM)
        for line in ("HIP error: invalid device", "HIP initialization failed", "system out of memory", "hipErrorOutOfMemoryExtra"):
            self.assertNotRegex(line, W.VRAM_OOM)
        self.assertEqual(W.OOM_SAY["vram"], "显存不够（OOM）")


class RocmDotenvTest(LargeTest):
    def test_linux_dotenv(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, LABMON_OS="linux"):
            dotenv = Path(td, "q.env")
            dotenv.write_text("ROCR_VISIBLE_DEVICES=0\nHIP_VISIBLE_DEVICES=1\nCUDA_VISIBLE_DEVICES=1\nLABMON_ACCEL=cuda\n")
            for cards, expected in (([card(1)], "rocm:1:0:"), ([], "cpu::-1:")):
                env = W.accel_env({}, cards)
                cmd = 'echo "$LABMON_ACCEL:$ROCR_VISIBLE_DEVICES:$HIP_VISIBLE_DEVICES:$CUDA_VISIBLE_DEVICES"'
                args, child, _ = W.osutil.build_job_command("j", cmd, str(dotenv), str(Path(td, "j.rc")), env=env)
                r = subprocess.run(args, env=child, cwd=td, capture_output=True, text=True, check=True)
                self.assertEqual(r.stdout.strip(), expected)


class RocmWorkerTest(SmallTest):
    def setUp(self):
        d = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.hosts = Hosts(d, fixed=NOW, case=self)
        self.addCleanup(self.hosts.close)
        self.m = self.hosts.m
        self.cli = Commands()
        self.enterContext(mock.patch.dict(os.environ, LABMON_OS="linux"))
        for key in ("LABMON_GPUS", "LABMON_GPU_APPS"):
            os.environ.pop(key, None)
        self.enterContext(mock.patch.object(self.m.measure.shutil, "which", lambda cmd: cmd if cmd == "amd-smi" else None))
        self.enterContext(mock.patch.object(self.m.measure, "_amd_run", self.cli))
        self.w = self.hosts.worker("amd")
        for row in self.cli.data["metric"]["gpu_data"]:
            row["mem_usage"]["used_vram"] = 0
            row["usage"]["gfx_activity"] = "NOT_SUPPORTED"

    def status(self):
        self.w.write_status([], [], {}, self.w.policy(), {}, NOW)
        return json.loads(Path(self.w.p.status).read_text())

    def test_full_round_fit_and_exclusive_recheck(self):
        w, m = self.w, self.m
        w.sample([])
        self.assertEqual(self.cli.calls, ["static", "metric", "process"])
        self.assertTrue(w.no_ka)
        st = self.status()
        self.assertFalse(st["keepalive"]["ctl"])
        self.assertFalse(borrow.can_borrow(fleet.from_worker(st, None)))
        self.assertEqual(pool._free_gpu_count(st), 2)
        snap = w.snapshot({})
        view = m.shared_room(m.sim_snapshot(snap, None), [], NOW)
        for state in (snap, m.fit_snapshot(st), m.sim_snapshot(snap, None), m._RoomHost(view).S):
            selected, why, _ = m.place(_spec(ngpu=2), state, NOW)
            self.assertIsNone(why)
            self.assertEqual([(g["i"], g["backend"]) for g in selected], [(1, "rocm"), (3, "rocm")])
            self.assertEqual(m.place(_spec(allowed=[3]), state, NOW)[0][0]["i"], 3)
        self.assertNotEqual(w.ka("start").returncode, 0)
        self.assertEqual(len(w.refresh_gpus()), 2)
        self.assertEqual(w.gpu_now(), [])
        self.assertEqual(self.cli.calls[-2:], ["metric", "process"])
        self.assertTrue(w.gpu_sample_ok())

    def test_slot_grant_and_mixed_hosts(self):
        self.w.sample([])
        m = self.m
        req = m.new_req("slot", "slot:7", "demo", "j", id="7", pid=70707, t=NOW, vram=4, cpus=1, ram=1)
        Path(m.SLOTS).mkdir(exist_ok=True)
        self.w.grant(self.w.prep(req, NOW, {}), [self.w.info["gpus"][1]])
        ok = json.loads(Path(m.SLOTS, "7.ok").read_text())
        self.assertEqual(ok["gpu_cards"], [card(3)])
        self.assertEqual(m.accel_env({}, ok["gpu_cards"], ok["accel"])["ROCR_VISIBLE_DEVICES"], "3")
        for name, value in (("cuda", "GPU-0:10000"), ("cpu", ""), ("mps", "mps-0:10000")):
            with mock.patch.dict(os.environ, LABMON_GPUS=value):
                worker = self.hosts.worker(name)
                worker.sample([])
                self.assertEqual(m.accel_kind(worker.info["gpus"]), name)
        self.assertEqual(m.accel_kind(self.w.info["gpus"]), "rocm")

    def test_failed_process_blocks_gpu_and_host_only(self):
        self.cli.data["process"] = None
        self.w.sample([])
        st = self.status()
        self.assertFalse(st["gpu_procs_ok"])
        self.assertEqual(st["info"]["gpu_error"], "process_unavailable")
        self.assertEqual(pool._free_gpu_count(st), 0)
        self.assertIsNone(pool._card_sched_free_mb(st))
        live = self.w.snapshot({})
        shared = W._RoomHost(W.shared_room(W.sim_snapshot(live, None), [], NOW))
        for state in (live, W.fit_snapshot(st), W.sim_snapshot(live, None), shared.S):
            for spec in (_spec(), _spec(ngpu=0, excl="host"), _spec(ngpu=1, excl="gpu")):
                self.assertIsNone(W.place(spec, state, NOW)[0])
            self.assertEqual(W.place(_spec(ngpu=0), state, NOW)[0], [])
            self.assertEqual(W.place(_spec(hold=True), state, NOW)[0], [])
        self.cli.data["process"] = Commands().data["process"]
        self.w.sample([])
        self.assertTrue(self.w.gpu_sample_ok())
        self.assertNotIn("gpu_error", self.w.info)

    def test_stale_and_recovery(self):
        self.w.sample([])
        metric = self.cli.data.pop("metric")
        self.cli.data["metric"] = "{"
        self.assertEqual(self.w.refresh_gpus(), [])
        self.assertTrue(self.w.info["gpus_stale"])
        self.assertFalse(self.w.gpu_sample_ok())
        self.w.sample([])
        st = self.status()
        self.assertEqual(len(st["info"]["gpus"]), 2)
        self.assertFalse(self.m.fit_snapshot(st)["cards"])
        self.assertEqual(st["info"]["gpu_error"], "invalid")
        self.cli.data["metric"] = metric
        self.w.sample([])
        self.assertNotIn("gpus_stale", self.w.info)
        self.assertTrue(self.w.gpu_sample_ok())

    def test_missing_pid_memory_and_strict(self):
        self.cli.data["process"]["gpu_data"][0]["process_list"] = [proc(77, "N/A")]
        self.w.sample([])
        self.assertIsNone(self.w.gprocs[0]["mb"])
        self.assertEqual(self.w.gprocs[0]["owner"], "other")
        with self.assertRaises(ValueError):
            self.m.gpu_procs(strict=True)
        for pid in (77, 7):
            job = {"name": "demo"}
            gp = self.m.gpu_owners([(77, None, "rocm-test-1")], {pid: dict(hpid=77, comm="test")}, {pid: job}, no_ka=True)
            self.assertIs(gp[0]["_j"], job)
            self.assertEqual(gp[0]["pid"], pid)

    def test_unbound_job(self):
        self.w.running["j"] = running_job("j", "p", key="j", pid=42, gpus=[], ngpu=1, est={"vram": 8, "ram": 1, "cpus": 1})
        self.w.sample([])
        self.assertFalse(self.w.gpu_sample_ok())
        self.assertEqual(self.w.info["gpu_error"], "identity_unverified")

    def test_first_failure_and_restart(self):
        self.cli.data["static"] = None
        self.w.sample([])
        st = self.status()
        self.assertFalse(st["info"]["gpus"])
        self.assertEqual(st["info"]["gpu_backend"], "rocm")
        self.assertFalse(borrow.can_borrow(fleet.from_worker(st, None)))
        self.assertFalse(borrow.can_borrow({"gpus": [], "gpu_procs_ok": False}))
        with mock.patch.object(self.m.measure.shutil, "which", return_value=None):
            w = self.hosts.worker("amd")
            w.sample([])
            self.assertTrue(w.no_ka)
            self.assertEqual(w.info["gpu_error"], "cli_missing")
            self.assertFalse(w.gpu_sample_ok())
        self.cli.data["static"] = Commands().data["static"]
        w.sample([])
        self.assertTrue(w.gpu_sample_ok())

    def test_mixed_and_old_peer(self):
        with mock.patch.object(self.m.measure.shutil, "which", side_effect=lambda cmd: cmd), \
                mock.patch.object(self.m.measure, "smi", return_value=[["GPU-test"]]):
            self.w.sample([])
        self.assertEqual(self.w.info["gpu_error"], "mixed_backend")
        self.assertFalse(self.w.gpu_sample_ok())
        self.w.sample([])
        view = W.shared_room(W.sim_snapshot(self.w.snapshot({}), None), [], NOW)
        st = dict(shared_room=view, gpu_procs_ok=False)
        peer = W.forecast_room.peer_room(st)
        self.assertTrue(peer["gpu_blocked"])
        self.assertNotIn("gpu_blocked", view)
        self.assertIsNone(W.place(_spec(), W._RoomHost(peer).S, NOW)[0])

    def test_legacy_status_distinguishes_missing_from_failed_process_query(self):
        self.w.sample([])
        st = self.status()
        self.assertIs(st.pop("gpu_procs_ok"), True)
        st["shared_room"] = W.shared_room(W.sim_snapshot(self.w.snapshot({}), None), [], NOW)
        for flags, blocked in (({}, False), ({"gpu_procs_ok": False}, True)):
            with self.subTest(flags=flags):
                peer = dict(st, **flags)
                self.assertEqual(pool._free_gpu_count(peer), 0 if blocked else 2)
                for state in (W.fit_snapshot(peer), W._RoomHost(W.forecast_room.peer_room(peer)).S):
                    self.assertEqual(state["gpu_blocked"], blocked)
                    self.assertEqual(W.place(_spec(), state, NOW)[0] is None, blocked)

    def test_missing_cli_and_device_evidence(self):
        self.w.sample([])
        with mock.patch.object(self.m.measure.shutil, "which", return_value=None), mock.patch.object(self.m.measure, "smi", side_effect=AssertionError("不应改查 NVIDIA")):
            self.w.sample([])
            self.assertEqual(self.w.info["gpu_error"], "cli_missing")
            self.assertTrue(self.w.info["gpus_stale"])
            for device in ("kfd", "dxg", "nvidia0"):
                with mock.patch.object(os, "listdir", return_value=[device]):
                    self.assertFalse(self.m.linux_no_gpu())
            with mock.patch.dict(os.environ, LABMON_OS="windows"):
                self.assertFalse(self.m.linux_no_gpu())
