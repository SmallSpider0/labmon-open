"""Issue #1171 离线确定性回归测试：
1. 能力模型与双端白名单隔离（pool_lease_start / pool_lease_reset 仅限 colab_pool）；
2. 全主机统一硬件自省环境变量（LABMON_GPU_TYPE / LABMON_VRAM_GIB / LABMON_RAM_GIB）与 Colab 5 项扩展变量；
3. 清单行尾注释提示（gpu=/high_mem=/timeout_min=/max_cu=）绝不误解析命令正文；
4. timeout_min= 单调时钟硬超时看门狗（防墙钟跳变、重启持久化、SIGTERM→SIGKILL、.failed 标记）；
5. EphemeralAgent 串行租约执行器（热卡连跑 start→reset→下一单、3+ 成员动态刷新 allowed_projects、
   显存未归零阻断复用、纯 CPU 跳过显存校验、C1 断点同步、空机/执行/释卡三截止时间）；
6. 服务端互信热卡复用（任意多成员动态鉴权、失败回滚）、max_cu= 并发预留防超订与运行期提前止损对账；
7. 保卡停单 vs --release 释卡双语义 4 态反馈与 GET /api/queue/log 按 attempt_id 在线拉取及离线提示。
"""
from __future__ import annotations

import io
import json
import os
import signal
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from labmon import agent as AG
from labmon import caps as CP
from labmon import colabpool as CLP
from labmon import ephemeral as EP
from labmon import labmon_agent as LA
from labmon import link as LK
from labmon import projects as PJ
from labmon import queuectl as QCTL
from labmon import state as ST
from labmon import store as DB
from labmon import users as U
from labmon.worker import common as WC
from labmon.worker import core as WCore
from labmon.worker import measure as WM
from labmon.worker import pure as WP
from tests import fixtures as FX
from tests.sizes import LargeTest, MediumTest, SmallTest


def _setup_pool_env(tc: unittest.TestCase, *, now: float = 1796000000.0):
    tmp = FX.isolated(tc, primary=True, reset_overview=True)
    FX.add_account("boss", "admin", "cli", person="BOSS")
    FX.add_account("alice", "user", "boss", person="ALICE")
    FX.add_account("bob", "user", "boss", person="BOB")
    FX.add_account("charlie", "user", "boss", person="CHARLIE")
    FX.add_account("outsider", "user", "boss", person="OUTSIDER")
    for pid, owner in (("proj-a", "alice"), ("proj-b", "bob"), ("proj-c", "charlie")):
        PJ.put_config(pid, f'id = "{pid}"\ntitle = "{pid}"\n', {}, None, owner=owner)
    alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "ka")
    bob = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "kb")
    charlie = U.Ident("charlie", "user", frozenset({"read", "project"}), "session", "kc")
    outsider = U.Ident("outsider", "user", frozenset({"read", "project"}), "session", "ko")
    CLP.ensure_pool("alice", t=now)
    CLP.add_member("colab:alice", "bob", who=alice, t=now)
    CLP.add_member("colab:alice", "charlie", who=alice, t=now)
    return tmp, alice, bob, charlie, outsider


def _register_online_pool_card(
    hid: str,
    iid: str,
    *,
    pool_id: str = "colab:alice",
    accel: str = "A100",
    high_mem: bool = True,
    now: float = 1796000000.0,
) -> dict:
    rec = {
        "host_id": hid,
        "instance_id": iid,
        "project": "proj-a",
        "owner": "alice",
        "colab_pool": pool_id,
        "transport": "agent",
        "mode": "agent",
        "ephemeral": True,
        "state": "online",
        "synced_once": True,
        "accel": accel,
        "cu_rate": 11.77 if accel == "A100" else 1.96,
        "data_root": f"/tmp/labmon/{hid}",
        "worker_home": f"/tmp/labmon/{hid}/labmon",
        "local_dir": f"/tmp/labmon/{hid}/local",
        "started_at": now - 100.0,
        "last_seen": now,
    }
    EP.save_json(EP._file(hid), rec)
    EP.save_json(AG._state_file(hid), {"last_sync": now, "meta": {"os": "linux"}})
    with DB.colab_write_tx("写入测试热卡记录") as conn:
        row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pool_id,)).fetchone()
        ps = json.loads(row[0]) if row and row[0] else {}
        grab = CLP._norm_colab_grab(ps.get("grab"))
        grab["warm_cards"][hid] = {
            "session_name": hid,
            "host_id": hid,
            "instance_id": iid,
            "accel": accel,
            "high_mem": high_mem,
            "state": "warm_idle",
            "idle_since": now - 10.0,
            "created_at": now - 100.0,
        }
        ps["grab"] = grab
        conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), pool_id))
    return rec


class TestCapsAndHintsPure(SmallTest):
    """能力模型白名单隔离、硬件自省纯函数与行尾提示解析。"""

    def test_pool_lease_ops_restricted_to_colab_pool_only(self):
        cp_caps = CP.host_caps(dict(CP.CAP_PROFILES["colab_pool"].cfg))
        ca_caps = CP.host_caps(dict(CP.CAP_PROFILES["colab_agent"].cfg))
        ag_caps = CP.host_caps(dict(CP.CAP_PROFILES["personal_agent_mac"].cfg))
        ssh_caps = CP.host_caps(dict(CP.CAP_PROFILES["scm_self"].cfg))
        for op in ("pool_lease_start", "pool_lease_reset"):
            self.assertEqual(CP.supports(cp_caps, f"queue_ops:{op}"), (True, ""))
            self.assertFalse(CP.supports(ca_caps, f"queue_ops:{op}")[0])
            self.assertFalse(CP.supports(ag_caps, f"queue_ops:{op}")[0])
            self.assertFalse(CP.supports(ssh_caps, f"queue_ops:{op}")[0])
            with self.assertRaises(LK.UnsupportedOpError):
                LK.link_for(dict(CP.CAP_PROFILES["personal_agent_mac"].cfg)).op(op, {})
            with self.assertRaises(LK.UnsupportedOpError):
                LK.link_for(dict(CP.CAP_PROFILES["colab_agent"].cfg)).op(op, {})
        self.assertTrue(CP.supports(cp_caps, "colab_warm_reuse")[0])
        self.assertFalse(CP.supports(ca_caps, "colab_warm_reuse")[0])

    def test_job_hints_tail_only_for_new_keys(self):
        # 正文参数绝不误解析，仅认行尾 # 注释
        cmd_body_only = "python train.py --gpu=A100 gpu=T4 high_mem=1 timeout_min=30 max_cu=5"
        h0 = WP.job_hints(cmd_body_only)
        self.assertIsNone(h0["gpu"])
        self.assertIsNone(h0["high_mem"])
        self.assertIsNone(h0["timeout_min"])
        self.assertIsNone(h0["max_cu"])

        cmd_tail = "python train.py --gpu=T4 timeout_min=999  # gpu=A100 high_mem=true timeout_min=45.5 max_cu=12.5 vram=32"
        h1 = WP.job_hints(cmd_tail)
        self.assertEqual(h1["gpu"], "A100")
        self.assertIs(h1["high_mem"], True)
        self.assertAlmostEqual(h1["timeout_min"], 45.5)
        self.assertAlmostEqual(h1["max_cu"], 12.5)
        self.assertEqual(WP.job_hints("python t.py # high_mem=0 timeout_min=0 max_cu=0")["high_mem"], False)
        self.assertIsNone(WP.job_hints("python t.py # timeout_min=0 max_cu=0")["timeout_min"])
        self.assertIsNone(WP.job_hints("python t.py # timeout_min=0 max_cu=0")["max_cu"])

    def test_hw_env_info_and_apply_task_env_all_cases(self):
        # 1) 混卡取最小单卡显存 + mem_quota_gb 软上限取小值
        gpus = [
            {"i": 0, "uuid": "G0", "name": "NVIDIA A100-SXM4-80GB", "total": 81920},
            {"i": 1, "uuid": "G1", "name": "NVIDIA L40", "total": 49152},
        ]
        hw = WM.hw_env_info(gpus, {"mem": {"limit": 128.0}}, mem_quota_gb=64.0)
        self.assertEqual(hw["gpu_type"], "NVIDIA A100-SXM4-80GB,NVIDIA L40")
        self.assertAlmostEqual(hw["vram_gib"], 48.0)
        self.assertAlmostEqual(hw["ram_gib"], 64.0)

        # 2) 显存未知留空 "" 绝不伪造 0；纯 CPU 任务清空外层脏值
        hw_unk = WM.hw_env_info([{"i": 0, "uuid": "G0", "name": "Unknown GPU", "total": 0}], {"mem": {"limit": 0}})
        self.assertIsNone(hw_unk["vram_gib"])
        self.assertIsNone(hw_unk["ram_gib"])
        env = {"LABMON_GPU_TYPE": "STALE", "LABMON_VRAM_GIB": "99", "labmon_ram_gib": "123"}
        WP.apply_task_env(
            env, "/work/p", None, case_insensitive=True,
            gpu_type="", vram_gib=None, ram_gib=32.5,
            colab={"pool": "colab:alice", "high_mem": True, "work_dir": "/tmp/w", "out_dir": "/tmp/o", "ckpt_dir": "/tmp/c"},
        )
        self.assertEqual(env["LABMON_GPU_TYPE"], "")
        self.assertEqual(env["LABMON_VRAM_GIB"], "")
        self.assertEqual(env["LABMON_RAM_GIB"], "32.5")
        self.assertNotIn("labmon_ram_gib", env)
        self.assertEqual(env["LABMON_COLAB_POOL"], "colab:alice")
        self.assertEqual(env["LABMON_HIGH_MEM"], "1")
        self.assertTrue(env["LABMON_WORK_DIR"].endswith("/tmp/w"))
        self.assertTrue(env["LABMON_OUT_DIR"].endswith("/tmp/o"))
        self.assertTrue(env["LABMON_CKPT_DIR"].endswith("/tmp/c"))


class TestWorkerHwEnvAndTimeoutWatchdog(LargeTest):
    """Worker 启动子进程硬件自省环境变量注入与 timeout_min= 单调时钟硬超时看门狗。"""

    def _mk_worker(self, td: str):
        base = Path(td)
        home, local = base / "home", base / "local"
        home.mkdir(parents=True, exist_ok=True)
        local.mkdir(parents=True, exist_ok=True)
        w = WCore.Worker("h-test", standalone=True)
        os.makedirs(w.p.dir, exist_ok=True)
        w.info = {
            "nproc": 8,
            "gpus": [{"i": 0, "uuid": "GPU-A100", "name": "NVIDIA A100-SXM4-40GB", "total": 40960}],
            "mem": {"limit": 80.0},
        }
        return w, base

    @unittest.skipUnless(os.name == "posix", "需要 POSIX bash 启动任务子进程")
    def test_worker_start_injects_hw_and_colab_env(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(WC, "HOME", os.path.join(td, "home")), \
                    mock.patch.object(WC, "DATA_ROOT", td), \
                    mock.patch.object(WC, "LOCAL", os.path.join(td, "local")):
                w, base = self._mk_worker(td)
                root = base / "work"
                st, lg = base / "st", base / "lg"
                for d in (root, st, lg):
                    d.mkdir(parents=True, exist_ok=True)
                out_f = base / "env_dump.json"
                env_f = root / "jobs.env"
                env_f.write_text(
                    f"QUEUE_STATE={st}\nQUEUE_LOGS={lg}\n"
                    f"LABMON_GPU_TYPE=FAKE_GPU_SHOULD_NOT_OVERRIDE\n"
                    f"LABMON_COLAB_POOL=colab:alice\nLABMON_HIGH_MEM=1\n"
                    f"LABMON_WORK_DIR={root}\nLABMON_OUT_DIR={base / 'out'}\nLABMON_CKPT_DIR={base / 'ckpt'}\n",
                    encoding="utf-8",
                )
                dump_py = root / "dump_env.py"
                dump_py.write_text(
                    f"import json, os\nwith open({str(out_f)!r}, 'w', encoding='utf-8') as f:\n    f.write(json.dumps(dict(os.environ)))\n",
                    encoding="utf-8",
                )
                cmd = f"{sys.executable} {dump_py}"
                (root / "jobs.txt").write_text(f"j1|{cmd}\n", encoding="utf-8")
                q = {"key": f"{root}:jobs.txt", "project": "demo", "root": str(root), "jobs": "jobs.txt",
                     "jobs_path": str(root / "jobs.txt"), "env": str(env_f), "state": str(st), "logs": str(lg), "stop": "term", "par": 1}
                with mock.patch.object(w, "registry", return_value=[q]):
                    err = w.start(q, {"name": "j1", "cmd": cmd, "ngpu": 1, "excl": None, "est": {"cpus": 2}}, w.info["gpus"])
                self.assertIsNone(err)
                done_ev = threading.Event()
                for _ in range(100):
                    if out_f.is_file() and out_f.stat().st_size > 0:
                        done_ev.set()
                        break
                    done_ev.wait(0.05)
                self.assertTrue(done_ev.is_set(), "子进程未写出环境快照")
                dumped = json.loads(out_f.read_text(encoding="utf-8"))
                self.assertEqual(dumped["LABMON_GPU_TYPE"], "NVIDIA A100-SXM4-40GB")
                self.assertEqual(dumped["LABMON_VRAM_GIB"], "40")
                self.assertEqual(dumped["LABMON_RAM_GIB"], "80")
                self.assertEqual(dumped["LABMON_COLAB_POOL"], "colab:alice")
                self.assertEqual(dumped["LABMON_HIGH_MEM"], "1")
                for rj in list(w.running.values()):
                    pid_v = rj.get("pid")
                    if isinstance(pid_v, int) and pid_v > 0:
                        try:
                            os.waitpid(pid_v, 0)
                        except ChildProcessError:
                            pass

    def test_timeout_min_monotonic_watchdog_and_restart_adopt(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(WC, "HOME", os.path.join(td, "home")), \
                    mock.patch.object(WC, "DATA_ROOT", td), \
                    mock.patch.object(WC, "LOCAL", os.path.join(td, "local")):
                w, base = self._mk_worker(td)
                st, lg = base / "st", base / "lg"
                st.mkdir(parents=True)
                lg.mkdir(parents=True)
                q = {"key": "k1", "project": "demo", "root": str(base), "jobs": "jobs.txt", "jobs_path": str(base / "jobs.txt"), "state": str(st), "logs": str(lg), "stop": "term", "par": 1}
                wall = 1796000000.0
                sent_sigs: list[int] = []
                with mock.patch.object(w, "send_signal", side_effect=lambda j, sig: sent_sigs.append(int(sig))), \
                        mock.patch.object(w, "alive_job", return_value=True), \
                        mock.patch.object(w, "_pgrp_alive", return_value=True):
                    w.running["k1"] = {
                        "kind": "queue", "key": "k1", "name": "slow_job", "project": "demo",
                        "pid": 43210, "t0": wall, "mono_t0": 1000.0, "mono_base": 0.0,
                        "timeout_min": 2.0, "q": q, "gpus": [], "use": {}, "pstart": 10,
                    }
                    # 墙钟大跳 10 小时但单调时钟仅过 30 秒：绝不误触发超时
                    w.poll_kills(wall + 36000.0, mono_now=1030.0)
                    self.assertEqual(sent_sigs, [])
                    # 单调时钟跨过 120s 阈值：触发 SIGTERM，宽限期后升级 SIGKILL
                    w.poll_kills(wall + 125.0, mono_now=1125.0)
                    self.assertEqual(sent_sigs, [int(signal.SIGTERM)])
                    self.assertEqual(w.running["k1"]["killing"]["kind"], "timeout")
                    w.poll_kills(wall + 125.0 + WC.KILL_GRACE_S + 1.0, mono_now=1140.0)
                    self.assertEqual(sent_sigs, [int(signal.SIGTERM), int(getattr(signal, "SIGKILL", 9))])
                    w.finish("k1")
                    failed_txt = (st / "slow_job.failed").read_text(encoding="utf-8")
                    self.assertIn("硬超时终止", failed_txt)
                    self.assertIn("timeout_min=2", failed_txt)
                    # 重启接管从 status.json mono_elapsed 续算已运行时长
                    w2 = WCore.Worker("h-test", standalone=True)
                    os.makedirs(w2.p.dir, exist_ok=True)
                    Path(w2.p.status).write_text(json.dumps({
                        "t": 1796000100.0,
                        "running": [{"root": str(base), "queue": "jobs.txt", "name": "ad_j", "pid": 54321,
                                     "gpus": [], "timeout_min": 2.0, "mono_elapsed": 90.0}],
                    }), encoding="utf-8")
                    w2.load_prev()
                    with mock.patch.object(WC, "alive", return_value=True), \
                            mock.patch.object(WC, "pstart", return_value=77), \
                            mock.patch.object(w2, "_cpu_affinity_pool", return_value=(None, None)):
                        w2.adopt(q, ("ad_j", 54321, 1796000000.0, "h-test"), now=1796000120.0, mono_now=5000.0)
                    ad_job = next(iter(w2.running.values()))
                    self.assertAlmostEqual(w2._job_mono_elapsed(ad_job, mono_now=5011.0), 121.0, places=1)


class TestEphemeralAgentWarmReuse(LargeTest):
    """EphemeralAgent 串行租约执行器：热卡连跑、显存未归零阻断、三截止时间与多成员刷新。"""

    def _mk_agent(self, td: str, *, colab_pool: str | None = "colab:alice",
                  vram_check_fn=None, mono_box=None, idle_release_s: float = 0.0,
                  release_confirm_s: float = 30.0, install_worker: bool = True,
                  managed_release: bool = False):
        base = Path(td)
        wh = base / "wdir" / "labmon"
        if install_worker:
            wh.mkdir(parents=True, exist_ok=True)
            # 写入最小纯桩 labmon_worker.py 与 worker/pure.py 软链以走真实 parse_job_lines 与 worker add 路径
            (wh / "labmon_worker.py").write_text(
                "import sys\nif len(sys.argv) > 1 and sys.argv[1] == 'add': sys.exit(0)\nsys.exit(0)\n",
                encoding="utf-8",
            )
        mono = (lambda: mono_box[0]) if mono_box is not None else (lambda: 1000.0)
        ag = LA.EphemeralAgent(
            urls=["http://127.0.0.1:1"],
            project="proj-a",
            host_id="colab-pool-1",
            token="",
            agent_token="lma_test_tok",
            instance_id="inst-warm-1",
            worker_dir=str(base / "wdir"),
            worker_home=str(wh),
            leases_root=str(base / "leases"),
            colab_pool=colab_pool,
            high_mem=True,
            idle_release_s=idle_release_s,
            release_confirm_s=release_confirm_s,
            vram_check_fn=vram_check_fn or (lambda: (True, "")),
            mono_clock=mono,
        )
        ag._managed_release = managed_release
        if install_worker:
            ag._worker_running = lambda: True  # type: ignore[method-assign]
            hdir = Path(ag._host_dir())
            hdir.mkdir(parents=True, exist_ok=True)
            ST.write_atomic(hdir / "status.json", json.dumps({"running": [], "queues": []}))
        return ag, base

    def test_start_reset_next_job_for_three_members_and_guard_non_pool(self):
        with tempfile.TemporaryDirectory() as td:
            non_pool, _ = self._mk_agent(td + "/np", colab_pool=None)
            self.assertFalse(non_pool.execute_op("pool_lease_start", {"lease_id": "l1", "attempt_id": "a1", "gen": 1})["ok"])
            res_ag = LA.LabmonAgent(["http://127.0.0.1:1"], "mac-1", "lma_res")
            self.assertFalse(res_ag.execute_op("pool_lease_start", {"lease_id": "l1", "attempt_id": "a1", "gen": 1})["ok"])

            ag, base = self._mk_agent(td)
            try:
                for idx, (proj, jname) in enumerate((("proj-a", "a1"), ("proj-b", "b1"), ("proj-c", "c1")), start=1):
                    aid, lid = f"att-m{idx}", f"lease-m{idx}"
                    r_st = ag.execute_op("pool_lease_start", {
                        "lease_id": lid, "attempt_id": aid, "gen": idx * 2 - 1,
                        "project": proj, "job_name": jname, "jobs_name": "jobs.txt",
                        "line": f"{jname}|echo ok", "sync_wait": True,
                    })
                    self.assertTrue(r_st["ok"], r_st)
                    self.assertEqual(r_st["data"]["warm_state"], "busy")
                    ldir = base / "leases" / aid
                    jtxt = (ldir / "work" / "jobs.txt").read_text(encoding="utf-8")
                    self.assertEqual([x[1] for x in WP.parse_job_lines(jtxt)], [jname])
                    env_txt = (ldir / "work" / "jobs.env").read_text(encoding="utf-8")
                    self.assertIn("LABMON_COLAB_POOL=colab:alice", env_txt)
                    self.assertIn("LABMON_HIGH_MEM=1", env_txt)
                    self.assertIn(f"LABMON_WORK_DIR={os.path.realpath(ldir / 'work')}", env_txt)
                    sched = json.loads((Path(ag._host_dir()) / "sched.json").read_text(encoding="utf-8"))
                    self.assertEqual(sched["allowed_projects"], [proj])
                    self.assertFalse(ag.execute_op("pool_lease_start", {
                        "lease_id": "l-old", "attempt_id": "att-old", "gen": 0,
                        "project": proj, "job_name": "x", "line": "x|echo 1",
                    })["ok"])
                    r_rs = ag.execute_op("pool_lease_reset", {
                        "lease_id": lid, "attempt_id": aid, "gen": idx * 2, "sync_wait": True,
                    })
                    self.assertTrue(r_rs["ok"], r_rs)
                    self.assertEqual(r_rs["data"]["warm_state"], "warm_idle")
                    self.assertEqual(r_rs["data"]["stage"], "cleaned")
                    self.assertFalse(ldir.exists(), "reset 必须清理租约工作目录防串文件")
            finally:
                ag.stop()
                with ag._lease_cv:
                    ag._lease_cv.notify_all()

    def test_vram_nonzero_blocks_reuse_and_cpu_job_skips_vram_check(self):
        with tempfile.TemporaryDirectory() as td:
            ag, _ = self._mk_agent(td + "/gpu", vram_check_fn=lambda: (False, "GPU 0 显存未归零（已用 4096 MiB）"))
            try:
                ag.execute_op("pool_lease_start", {
                    "lease_id": "l1", "attempt_id": "att-gpu", "gen": 1,
                    "project": "proj-a", "job_name": "j1", "line": "j1|echo 1", "sync_wait": True,
                })
                r = ag.execute_op("pool_lease_reset", {
                    "lease_id": "l1", "attempt_id": "att-gpu", "gen": 2, "sync_wait": True,
                })
                self.assertTrue(r["ok"])
                self.assertEqual(r["data"]["warm_state"], "reset_blocked")
                self.assertIn("显存未归零", r["data"]["reset_error"])
                self.assertTrue(ag._remote_stop.is_set())
                self.assertFalse(ag.execute_op("pool_lease_start", {
                    "lease_id": "l2", "attempt_id": "att-next", "gen": 3,
                    "project": "proj-b", "job_name": "j2", "line": "j2|echo 2",
                })["ok"])
            finally:
                ag.stop()
                with ag._lease_cv:
                    ag._lease_cv.notify_all()

            called = []
            ag_cpu, _ = self._mk_agent(td + "/cpu", vram_check_fn=lambda: (called.append(1) or (False, "不应调用")))
            try:
                ag_cpu.execute_op("pool_lease_start", {
                    "lease_id": "lc", "attempt_id": "att-cpu", "gen": 1, "is_cpu_only": True,
                    "project": "proj-a", "job_name": "c1", "line": "c1|echo 1 # gpus=0", "sync_wait": True,
                })
                rc = ag_cpu.execute_op("pool_lease_reset", {
                    "lease_id": "lc", "attempt_id": "att-cpu", "gen": 2, "sync_wait": True,
                })
                self.assertEqual(rc["data"]["warm_state"], "warm_idle")
                self.assertEqual(called, [])
            finally:
                ag_cpu.stop()
                with ag_cpu._lease_cv:
                    ag_cpu._lease_cv.notify_all()

    def test_three_deadlines_converge_deterministically(self):
        with tempfile.TemporaryDirectory() as td:
            mono = [1000.0]
            ag, _ = self._mk_agent(td, mono_box=mono, idle_release_s=60.0, release_confirm_s=30.0, managed_release=True)
            try:
                # 截止 1：空机未接活超 idle_release_s -> 进 releasing（等待两阶段确认，不立刻退出）
                self.assertFalse(ag._check_pool_deadlines())
                mono[0] = 1061.0
                self.assertFalse(ag._check_pool_deadlines())
                self.assertEqual(ag._warm_state, "releasing")
                self.assertTrue(ag._drained)
                # 截止 3：收尾释放确认超 release_confirm_s -> 收敛退出
                mono[0] = 1092.0
                self.assertTrue(ag._check_pool_deadlines())
            finally:
                ag.stop()
                with ag._lease_cv:
                    ag._lease_cv.notify_all()

            mono2 = [2000.0]
            ag2, _ = self._mk_agent(td + "/t2", mono_box=mono2)
            try:
                ag2.execute_op("pool_lease_start", {
                    "lease_id": "lt", "attempt_id": "att-t", "gen": 1, "task_deadline_s": 120.0,
                    "project": "proj-a", "job_name": "j1", "line": "j1|echo 1", "sync_wait": True,
                })
                mono2[0] = 2125.0
                self.assertFalse(ag2._check_pool_deadlines())
                ev = threading.Event()
                for _ in range(100):
                    if ag2._warm_state == "warm_idle":
                        ev.set()
                        break
                    ev.wait(0.02)
                self.assertTrue(ev.is_set(), f"任务超截止后未重置回 warm_idle（当前 {ag2._warm_state}）")
            finally:
                ag2.stop()
                with ag2._lease_cv:
                    ag2._lease_cv.notify_all()


class TestServerWarmReuseCuBudgetKillAndLog(MediumTest):
    """服务端 3+ 成员热卡复用、max_cu 预留止损对账、保卡/释卡 4 态反馈与在线尾日志。"""

    def test_three_members_warm_reuse_dynamic_auth_and_reset_blocked_release(self):
        now = 1796000000.0
        _, alice, bob, charlie, _ = _setup_pool_env(self, now=now)
        _register_online_pool_card("colab-pool-a1", "inst-1", now=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_new(bob, "proj-b", "colab:alice", "jobs.txt", t=now)
        CLP.queue_new(charlie, "proj-c", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["ja|echo a # gpu=A100 high_mem=1"], t=now)
        CLP.queue_add(bob, "proj-b", "colab:alice", "jobs.txt", ["jb|echo b # gpu=A100"], t=now)
        CLP.queue_add(charlie, "proj-c", "colab:alice", "jobs.txt", ["jc|echo c # gpu=A100"], t=now)
        with DB.colab_read_conn() as conn:
            jids = {r[0]: int(r[1]) for r in conn.execute("SELECT name, job_id FROM colab_jobs").fetchall()}

        def fake_dispatch(hid, op, payload):
            return {"ok": True, "rc": 0, "data": {"accepted": True, "stage": "accepted"}}

        r1 = CLP.dispatch_pool_lease_start("colab:alice", "colab-pool-a1", jids["ja"], t=now, dispatch_fn=fake_dispatch)
        self.assertEqual(r1["project"], "proj-a")
        CLP.record_attempt_finish(r1["attempt_id"], status="done", rc=0, t=now + 60)
        CLP.on_ephemeral_agent_synced({
            "colab_pool": "colab:alice", "host_id": "colab-pool-a1", "instance_id": "inst-1",
            "pool_lease": {
                "warm_state": "warm_idle", "stage": "cleaned",
                "lease_id": r1["lease_id"], "attempt_id": r1["attempt_id"], "lease_gen": r1["gen"],
            },
        }, t=now + 65)
        r2 = CLP.dispatch_pool_lease_start("colab:alice", "colab-pool-a1", jids["jb"], t=now + 70, dispatch_fn=fake_dispatch)
        self.assertEqual(r2["project"], "proj-b")
        self.assertGreater(r2["gen"], r1["gen"])
        CLP.record_attempt_finish(r2["attempt_id"], status="done", rc=0, t=now + 120)

        CLP.remove_member("colab:alice", "charlie", who=alice, t=now + 130)
        with self.assertRaises(CLP.ColabPoolError):
            CLP.dispatch_pool_lease_start("colab:alice", "colab-pool-a1", jids["jc"], t=now + 135, dispatch_fn=fake_dispatch)

        res_blk = CLP.on_ephemeral_agent_synced({
            "colab_pool": "colab:alice", "host_id": "colab-pool-a1", "instance_id": "inst-1", "drained": True,
            "pool_lease": {
                "warm_state": "reset_blocked", "stage": "cleaned", "reset_error": "GPU 0 显存未归零",
                "lease_id": r2["lease_id"], "attempt_id": r2["attempt_id"], "lease_gen": r2["gen"],
            },
        }, t=now + 140)
        self.assertTrue(res_blk["pool_lease"].get("blocked_releasing"))

    def test_max_cu_concurrent_reservation_and_watchdog_stop_and_reconcile(self):
        now = 1796000000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        CLP.update_pool_config("colab:alice", {"max_concurrent": 2}, who=alice, t=now)
        CLP.save_provider_state("alice", {"balance": 10.0, "updated": now}, t=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", [
            "j1|echo 1 # max_cu=6",
            "j2|echo 2 # max_cu=6",
        ], t=now)
        # 任务 1 预留 6 CU 成功（剩余可用 4 CU）
        a1 = CLP.record_attempt_start(
            "colab:alice", "proj-a", "jobs.txt", "j1",
            host_id="h-cu-1", instance_id="i-cu-1", cu_rate=12.0, t=now,
        )
        # 并发任务 2 需预留 6 CU > 剩余 4 CU：必须阻断防超订！
        with self.assertRaisesRegex(CLP.ColabPoolError, "可用 CU 余额不足"):
            CLP.record_attempt_start(
                "colab:alice", "proj-a", "jobs.txt", "j2",
                host_id="h-cu-2", instance_id="i-cu-2", cu_rate=12.0, t=now + 10,
            )
        # 运行 29.5 分钟（12 CU/h * 29.5/60 = 5.9 CU >= 6.0 - 0.2 提前止损线）：看门狗自动触发保卡止损
        dispatched = []
        wd = CLP.check_cu_budgets(
            "colab:alice",
            t=now + 29.5 * 60,
            dispatch_fn=lambda hid, op, p: (dispatched.append((hid, op, p)) or {"ok": True, "data": {"stage": "cleaned", "warm_state": "warm_idle"}}),
        )
        self.assertEqual(len(wd["stopped"]), 1)
        self.assertEqual(dispatched[0][1], "pool_lease_reset")
        self.assertFalse(dispatched[0][2]["release"])
        # 任务 1 结束完成最终对账并释放预留后，任务 2 立刻放行
        with DB.colab_read_conn() as conn:
            am = json.loads(conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (a1["attempt_id"],)).fetchone()[0])
        self.assertTrue(am.get("budget_stopped"))
        self.assertGreater(am.get("reconciled_cu", 0.0), 5.0)
        a2 = CLP.record_attempt_start(
            "colab:alice", "proj-a", "jobs.txt", "j2",
            host_id="h-cu-2", instance_id="i-cu-2", cu_rate=12.0, t=now + 1800,
        )
        self.assertEqual(a2["host_id"], "h-cu-2")

    def test_keep_card_vs_release_kill_four_stages_and_queue_log_live_vs_offline(self):
        now = 1796000000.0
        _, alice, _, _, outsider = _setup_pool_env(self, now=now)
        _register_online_pool_card("colab-pool-k1", "inst-k1", now=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["jk1|echo 1", "jk2|echo 2"], t=now)
        a1 = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "jk1", host_id="colab-pool-k1", instance_id="inst-k1", t=now)

        # 1) 在线按 attempt_id 实时拉取尾日志（严格限 1000 行 / 64 KiB + 非成员 403）
        with self.assertRaises(CLP.ColabPoolError):
            CLP.queue_log(outsider, "proj-a", "colab:alice", "jobs.txt", "jk1", attempt_id=a1["attempt_id"])
        live_res = CLP.queue_log(
            alice, "proj-a", "colab:alice", "jobs.txt", "jk1", lines=50, attempt_id=a1["attempt_id"],
            live_log_fn=lambda hid, spec, instance_id=None: {"ok": True, "lines": ["epoch 1", "epoch 2"], "truncated": False},
        )
        self.assertEqual(live_res["source"], "live")
        self.assertTrue(live_res["online"])
        self.assertIn("epoch 2", live_res["text"])

        # 2) 默认保卡停单（release=False）：4 态反馈（不含 released），收尾回到 warm_idle
        k_keep = CLP.queue_kill(
            alice, "proj-a", "colab:alice", "jk1", release=False, t=now + 10,
            dispatch_fn=lambda hid, op, p: {"ok": True, "data": {"stage": "cleaned", "warm_state": "warm_idle"}},
        )
        self.assertEqual(k_keep["mode"], "keep_card")
        self.assertEqual(k_keep["stage"], "cleaned")
        self.assertEqual([s["stage"] for s in k_keep["stages"]["steps"]], ["accepted", "exited", "cleaned"])
        self.assertTrue(all(s["done"] for s in k_keep["stages"]["steps"]))

        # 3) 显式 --release 停止并释卡：4 态含 released，非 Colab 池主机传 release=True 报错 400
        a2 = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "jk2", host_id="colab-pool-k1", instance_id="inst-k1", t=now + 20)
        k_rel = CLP.queue_kill(
            alice, "proj-a", "colab:alice", "jk2", release=True, t=now + 30,
            dispatch_fn=lambda hid, op, p: {"ok": True, "data": {"stage": "released"}},
        )
        self.assertEqual(k_rel["mode"], "release")
        self.assertEqual(k_rel["stage"], "released")
        self.assertEqual([s["stage"] for s in k_rel["stages"]["steps"]], ["accepted", "exited", "cleaned", "released"])
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.kill_job(alice, "proj-a", "normal-host", "j1", release=True)
        self.assertEqual(cm.exception.code, 400)

        # 4) 实例已释放离线：无留存日志返回明确离线提示（source="offline", online=False）
        EP.save_json(EP._file("colab-pool-k1"), {"host_id": "colab-pool-k1", "instance_id": "inst-k1", "state": "down", "released": True})
        off_res = CLP.queue_log(alice, "proj-a", "colab:alice", "jobs.txt", "jk2", attempt_id=a2["attempt_id"])
        self.assertEqual(off_res["source"], "offline")
        self.assertFalse(off_res["online"])
        self.assertIn("已释放或离线", off_res["text"])


class TestRedteamP0Closures(LargeTest):
    """P0-01~04 + P1-02/06/12 + P2-05：全链路热卡复用闭环、四元组防误清、同步失败保盘/释卡序与 ACK 超时防重跑。"""

    def test_p0_01_grab_tick_warm_reuse_same_vm_and_real_op_job_log(self):
        from labmon.worker import ops as WOPS
        now = 1796100000.0
        _, alice, bob, _, _ = _setup_pool_env(self, now=now)
        CLP.update_colab_grab_settings("colab:alice", {"targets": [{"accel": "A100", "high_mem": True}]}, who=alice, t=now)
        AG.issue_provider_token("colab:alice", "alice", t=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_new(bob, "proj-b", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["ja|echo a # gpu=A100"], t=now)
        CLP.queue_add(bob, "proj-b", "colab:alice", "jobs.txt", ["jb|echo b # gpu=A100"], t=now)
        AG.provider_record_heartbeat("colab:alice", {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "s1", "sample_seq": 1, "observed_at": now, "sessions": [{"name": "labmon-pool-alice-e2e", "accel": "A100", "high_mem": True}]}, provider_id="p1", t=now)
        _register_online_pool_card("colab-pool-e2e", "inst-e2e-1", accel="A100", high_mem=True, now=now)
        with tempfile.TemporaryDirectory() as td:
            wh = Path(td) / "labmon"
            wh.mkdir()
            (wh / "labmon_worker.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
            ag = LA.EphemeralAgent(urls=["http://127.0.0.1:1"], project="proj-a", host_id="colab-pool-e2e", token="", agent_token="lma_e2e", instance_id="inst-e2e-1", worker_dir=td, worker_home=str(wh), leases_root=str(Path(td) / "leases"), colab_pool="colab:alice", high_mem=True, vram_check_fn=lambda: (True, ""))
            ag._worker_running = lambda: True  # type: ignore[method-assign]
            ag._managed_release = True
            Path(ag._host_dir()).mkdir(parents=True, exist_ok=True)
            ST.write_atomic(Path(ag._host_dir()) / "status.json", json.dumps({"running": [], "queues": []}))
            seen_ops: list[tuple[str, dict]] = []
            def _route_op(op, payload=None, **_kw):
                p = dict(payload or {})
                seen_ops.append((op, p))
                if op in ("pool_lease_start", "pool_lease_reset"):
                    return ag.execute_op(op, {**p, "sync_wait": True})
                if op == "job_log":
                    return WOPS.op_job_log(p, default_data_root=td)
                return {"ok": True}
            try:
                with DB.colab_write_tx("标记热卡已就绪") as conn:
                    ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()[0])
                    ps.setdefault("grab", {})["warm_cards"] = {"labmon-pool-alice-e2e": {"session_name": "labmon-pool-alice-e2e", "host_id": "colab-pool-e2e", "instance_id": "inst-e2e-1", "accel": "A100", "high_mem": True, "state": "warm_idle", "warm_agent_ready": True, "lease_gen": 0, "idle_since": now}}
                    conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = 'colab:alice'", (json.dumps(ps),))
                fake_link = mock.Mock()
                fake_link.op.side_effect = _route_op
                with mock.patch("labmon.link.link_for", return_value=fake_link):
                    tk1 = CLP.colab_grab_tick("colab:alice", t=now + 1)["pools"]["colab:alice"]
                    self.assertEqual(len(tk1.get("warm_lease_starts") or []), 1)
                    st1 = tk1["warm_lease_starts"][0]
                    self.assertEqual(st1["project"], "proj-a")
                    lf1 = Path(td) / "leases" / st1["attempt_id"] / "work" / ".logs" / "ja.log"
                    lf1.write_text("step 1\nstep 2 done\n", encoding="utf-8")
                    lr1 = CLP.queue_log(alice, "proj-a", "colab:alice", "jobs.txt", "ja", attempt_id=st1["attempt_id"], t=now + 2)
                    self.assertEqual(lr1["source"], "live")
                    self.assertIn("step 2 done", lr1["text"])
                    CLP.on_ephemeral_agent_synced({"colab_pool": "colab:alice", "host_id": "colab-pool-e2e", "instance_id": "inst-e2e-1", "jobs": [{"id": "ja", "status": "done", "rc": 0}], "pool_lease": ag._build_ephemeral_meta()["pool_lease"]}, t=now + 10)
                    self.assertTrue(any(o == "pool_lease_reset" for o, _ in seen_ops))
                    CLP.on_ephemeral_agent_synced({"colab_pool": "colab:alice", "host_id": "colab-pool-e2e", "instance_id": "inst-e2e-1", "pool_lease": ag._build_ephemeral_meta()["pool_lease"]}, t=now + 12)
                    tk2 = CLP.colab_grab_tick("colab:alice", t=now + 15)["pools"]["colab:alice"]
                    st2 = tk2["warm_lease_starts"][0]
                    self.assertEqual(st2["project"], "proj-b")
                    self.assertEqual(st2["gen"], 3)
                    self.assertEqual(CLP.get_pool_host_view("colab:alice", who=alice, t=now + 16)["warm_cards"][0]["instance_id"], "inst-e2e-1")
            finally:
                ag.stop()
                with ag._lease_cv:
                    ag._lease_cv.notify_all()

    def test_p0_02_stale_instance_and_gen_never_clears_or_releases_new_lease(self):
        now = 1796100000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        with DB.colab_write_tx("注入新实例 busy 热卡") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()[0])
            ps.setdefault("grab", {}).setdefault("warm_cards", {})["labmon-pool-alice-s2"] = {
                "session_name": "labmon-pool-alice-s2", "host_id": "colab-p02", "instance_id": "inst-new",
                "state": "busy", "job_id": 99, "attempt_id": "att-new", "lease_id": "lease-new", "lease_gen": 5, "accel": "A100",
            }
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = 'colab:alice'", (json.dumps(ps),))
        for ws in ("warm_idle", "reset_blocked"):
            res = CLP.on_ephemeral_agent_synced({
                "colab_pool": "colab:alice", "host_id": "colab-p02", "instance_id": "inst-old",
                "pool_lease": {"warm_state": ws, "stage": "cleaned", "lease_id": "lease-old", "attempt_id": "att-old", "lease_gen": 1},
            }, t=now + 5)
            self.assertTrue(res["pool_lease"].get("ignored_identity_mismatch"))
        card = CLP.get_pool_host_view("colab:alice", who=alice, t=now + 6)["warm_cards"][0]
        self.assertEqual(card["state"], "busy")
        self.assertEqual(card["attempt_id"], "att-new")
        self.assertEqual(card["instance_id"], "inst-new")

    def test_p0_03_sync_failed_keeps_dir_and_release_waits_for_drained(self):
        now = 1796100000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        with tempfile.TemporaryDirectory() as td:
            wh = Path(td) / "labmon"
            wh.mkdir()
            (wh / "labmon_worker.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
            ag = LA.EphemeralAgent(urls=["http://127.0.0.1:1"], project="proj-a", host_id="colab-p03", token="", agent_token="lma_p03", instance_id="inst-p03", worker_dir=td, worker_home=str(wh), leases_root=str(Path(td) / "leases"), colab_pool="colab:alice", vram_check_fn=lambda: (True, ""))
            ag._worker_running = lambda: True  # type: ignore[method-assign]
            ag._managed_release = True
            ag._wait_drive_sync_converged = lambda: (False, "断点上传 503")  # type: ignore[method-assign]
            try:
                ag.execute_op("pool_lease_start", {"lease_id": "l-p3", "attempt_id": "att-p3", "gen": 1, "project": "proj-a", "job_name": "j1", "line": "j1|echo 1", "require_drive_sync": True, "sync_wait": True})
                ckpt_f = Path(td) / "leases" / "att-p3" / "ckpt" / "weights.pt"
                ckpt_f.write_text("keep-me", encoding="utf-8")
                r = ag.execute_op("pool_lease_reset", {"lease_id": "l-p3", "attempt_id": "att-p3", "gen": 2, "sync_wait": True})
                self.assertEqual(r["data"]["warm_state"], "reset_blocked")
                self.assertEqual(r["data"]["stage"], "sync_failed")
                self.assertTrue(ckpt_f.is_file(), "sync_ok=False 严禁 rmtree 销毁未同步断点")
                self.assertIsNotNone(ag.ckpt_dir)
            finally:
                ag.stop()
                with ag._lease_cv:
                    ag._lease_cv.notify_all()
        # 显式 --release 必先置 draining_release（不发 Provider stop），待 Agent 上报 drained=True 后才入 releasing
        _register_online_pool_card("colab-p03b", "inst-p03b", now=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["jr1|echo 1"], t=now)
        a1 = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "jr1", host_id="colab-p03b", instance_id="inst-p03b", t=now)
        CLP.queue_kill(alice, "proj-a", "colab:alice", "jr1", release=True, t=now + 5, dispatch_fn=lambda h, o, p: {"ok": True, "data": {"stage": "accepted"}})
        c_mid = CLP.get_pool_host_view("colab:alice", who=alice, t=now + 6)["warm_cards"][0]
        self.assertEqual(c_mid["state"], "draining_release")
        self.assertEqual([c for c in AG.provider_poll("colab:alice", timeout=0.0, t=now + 6)["commands"] if c["op"] == "stop"], [])
        CLP.on_ephemeral_agent_synced({
            "colab_pool": "colab:alice", "host_id": "colab-p03b", "instance_id": "inst-p03b", "drained": True,
            "pool_lease": {"warm_state": "releasing", "stage": "cleaned", "lease_id": a1["lease_id"], "attempt_id": a1["attempt_id"], "lease_gen": c_mid["lease_gen"]},
        }, t=now + 8)
        self.assertEqual(CLP.get_pool_host_view("colab:alice", who=alice, t=now + 9)["warm_cards"][0]["state"], "releasing")

    def test_p0_04_start_ack_timeout_keeps_start_pending_vs_explicit_reject_rollback(self):
        now = 1796100000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        _register_online_pool_card("colab-p04", "inst-p04", now=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["j_to|echo 1", "j_rej|echo 2"], t=now)
        with DB.colab_read_conn() as conn:
            jids = {r[0]: int(r[1]) for r in conn.execute("SELECT name, job_id FROM colab_jobs").fetchall()}
        # 1) 明确拒收（rc=2）安全回滚 queued + warm_idle
        with self.assertRaises(CLP.ColabPoolError):
            CLP.dispatch_pool_lease_start("colab:alice", "colab-p04", jids["j_rej"], t=now, dispatch_fn=lambda h, o, p: {"ok": False, "rc": 2, "error": "bad gen"})
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id="colab:alice")[0]["rows"][1]["raw_status"], "queued")
        # 2) ACK 超时（rc=255）保留 start_pending 绝不回滚 queued 防重跑
        res_to = CLP.dispatch_pool_lease_start("colab:alice", "colab-p04", jids["j_to"], t=now + 5, dispatch_fn=lambda h, o, p: {"ok": False, "rc": 255, "error": "timeout"})
        self.assertTrue(res_to.get("pending_reconcile"))
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id="colab:alice")[0]["rows"][0]["raw_status"], "running")
        self.assertEqual(CLP.get_pool_host_view("colab:alice", who=alice, t=now + 6)["warm_cards"][0]["state"], "start_pending")


class TestRedteamP1AndP2Closures(MediumTest):
    """P1-01/03/04/05/07/08/09/10/11/13/14 与 P2-01~04 逐项回归。"""

    def test_p1_01_03_04_05_deflate_only_strict_gen_worker_fail_and_vram_na(self):
        import zipfile
        from labmon import workerctl as WCTL
        raw = WCTL.worker_zipapp_bytes()
        self.assertLessEqual(len(raw), 352_000)
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            self.assertTrue(all(i.compress_type == zipfile.ZIP_DEFLATED for i in zf.infolist()))
        # P1-05：nvidia-smi 报 N/A 或缺失一律阻断复用
        with mock.patch.object(LA.shutil, "which", return_value=None):
            ok_miss, _ = LA._check_vram_zero()
            self.assertFalse(ok_miss)
        with mock.patch.object(LA.shutil, "which", return_value="/usr/bin/nvidia-smi"), \
                mock.patch.object(LA.subprocess, "check_output", side_effect=["", "0, [N/A]\n"]):
            ok_na, _ = LA._check_vram_zero()
            self.assertFalse(ok_na)
        # P1-03 & P1-04：缺 gen 拒收、缺 labmon_worker.py 报 start_failed（不伪造 running）
        with tempfile.TemporaryDirectory() as td:
            ag = LA.EphemeralAgent(urls=["http://127.0.0.1:1"], project="proj-a", host_id="h-p14", token="", agent_token="lma_14", instance_id="i-14", worker_dir=td, worker_home=str(Path(td) / "empty_wh"), leases_root=str(Path(td) / "leases"), colab_pool="colab:alice")
            try:
                self.assertFalse(ag.execute_op("pool_lease_start", {"lease_id": "l1", "attempt_id": "a1", "project": "proj-a", "job_name": "j1", "line": "j1|echo 1"})["ok"])
                r_fail = ag.execute_op("pool_lease_start", {"lease_id": "l1", "attempt_id": "a1", "gen": 1, "project": "proj-a", "job_name": "j1", "line": "j1|echo 1", "sync_wait": True})
                self.assertEqual(r_fail["data"]["warm_state"], "start_failed")
            finally:
                ag.stop()
                with ag._lease_cv:
                    ag._lease_cv.notify_all()

    def test_p1_07_08_09_hetero_continue_inflight_cu_and_no_double_ledger(self):
        now = 1796100000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        CLP.update_pool_config("colab:alice", {"max_concurrent": 2}, who=alice, t=now)
        CLP.save_provider_state("alice", {"balance": 10.0, "updated": now}, t=now)
        CLP.update_colab_grab_settings("colab:alice", {"targets": [{"accel": "T4", "high_mem": False}, {"accel": "A100", "high_mem": True}]}, who=alice, t=now)
        AG.issue_provider_token("colab:alice", "alice", t=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["ja100|echo a # gpu=A100 high_mem=1 max_cu=6"], t=now)
        AG.provider_record_heartbeat("colab:alice", {"reconciled": True, "sessions_ok": True, "boot_id": "bh1", "sample_id": "sh1", "sample_seq": 1, "observed_at": now, "sessions": [{"name": "labmon-pool-alice-t4", "accel": "T4", "high_mem": False}, {"name": "labmon-pool-alice-a100", "accel": "A100", "high_mem": True}]}, provider_id="p1", t=now)
        with DB.colab_write_tx("注入异构双卡") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()[0])
            wc = ps.setdefault("grab", {}).setdefault("warm_cards", {})
            wc["labmon-pool-alice-t4"] = {"session_name": "labmon-pool-alice-t4", "host_id": "h-t4", "accel": "T4", "high_mem": False, "state": "warm_idle", "idle_since": now}
            wc["labmon-pool-alice-a100"] = {"session_name": "labmon-pool-alice-a100", "host_id": "h-a100", "accel": "A100", "high_mem": True, "state": "warm_idle", "idle_since": now}
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = 'colab:alice'", (json.dumps(ps),))
        # P1-07：第一张 T4 不兼容时 continue 跳过，命中第二张 A100；P1-08：已预留 6 CU 阻断第二条 6 CU 抢卡
        tk = CLP.colab_grab_tick("colab:alice", t=now + 1)["pools"]["colab:alice"]
        self.assertEqual([a["session_name"] for a in tk.get("absorbed") or []], ["labmon-pool-alice-a100"])
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["j2|echo b # max_cu=6"], t=now + 2)
        tk_cu = CLP.colab_grab_tick("colab:alice", t=now + 3)["pools"]["colab:alice"]
        self.assertEqual(tk_cu.get("dispatched"), [])
        # P1-09：终态估算绝不写入 colab_cu_ledger，与后续余额差分零重复累计
        with DB.colab_write_tx("释放预留以便测试账本守恒") as conn:
            conn.execute("UPDATE colab_leases SET state = 'released' WHERE pool_id = 'colab:alice'")
        a_cu = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "j2", host_id="h-cu", instance_id="i-cu", cu_rate=12.0, t=now + 10)
        CLP.record_attempt_finish(a_cu["attempt_id"], status="done", rc=0, t=now + 1810)
        with DB.colab_read_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM colab_cu_ledger WHERE attempt_id = ?", (a_cu["attempt_id"],)).fetchone()[0], 0)
        CLP.save_provider_state("alice", {"balance": 4.1, "updated": now + 1820}, t=now + 1820)
        with DB.colab_read_conn() as conn:
            pool_tot = float(conn.execute("SELECT COALESCE(SUM(cu), 0.0) FROM colab_cu_ledger WHERE pool_id = 'colab:alice'").fetchone()[0])
            tot = float(conn.execute("SELECT COALESCE(SUM(cu), 0.0) FROM colab_cu_ledger WHERE attempt_id = ?", (a_cu["attempt_id"],)).fetchone()[0])
            am = json.loads(conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (a_cu["attempt_id"],)).fetchone()[0])
        self.assertAlmostEqual(pool_tot, 5.9, places=3)
        self.assertAlmostEqual(am["reconciled_cu"], tot, places=3)
        self.assertFalse(am["cu_estimated"])

    def test_p1_10_11_p2_03_budget_retry_requeue_fold_keep_guard_and_bool(self):
        from labmon import serve as SV
        from labmon import users as U
        now = 1796100000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["jb1|echo 1 # max_cu=2", "jrq|echo 2", "jkp|echo 3"], t=now)
        # P1-10：预算止损首次派发失败后任务进 stopping，下一轮继续按 attempt_id 重试
        a1 = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "jb1", host_id="h-b1", instance_id="i-b1", cu_rate=12.0, t=now)
        r1 = CLP.check_cu_budgets("colab:alice", t=now + 600, dispatch_fn=lambda h, o, p: {"ok": False, "error": "timeout"})
        self.assertFalse(r1["stopped"][0]["kill_ok"])
        r2 = CLP.check_cu_budgets("colab:alice", t=now + 610, dispatch_fn=lambda h, o, p: {"ok": True, "data": {"stage": "cleaned", "warm_state": "warm_idle"}})
        self.assertTrue(r2["stopped"][0]["kill_ok"])
        # P1-11：queue_kill(requeue=True) 遇 worker 先报 failed 仍折算 killed 并重排 queued
        a2 = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "jrq", host_id="h-rq", instance_id="i-rq", t=now + 20)
        CLP.queue_kill(alice, "proj-a", "colab:alice", "jrq", requeue=True, release=False, t=now + 25, dispatch_fn=lambda h, o, p: {"ok": True, "data": {"stage": "accepted"}})
        fin = CLP.record_attempt_finish(a2["attempt_id"], status="failed", rc=143, t=now + 30)
        self.assertEqual(fin["job_status"], "queued")
        # P1-11：保卡模式 Agent 通道不可用严禁静默设置 want_stop 杀卡
        EP.save_json(EP._file("h-kp"), {"host_id": "h-kp", "instance_id": "i-kp", "mode": "agent", "colab_pool": "colab:alice", "state": "online"})
        CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "jkp", host_id="h-kp", instance_id="i-kp", t=now + 40)
        with self.assertRaises(CLP.ColabPoolError):
            CLP.queue_kill(alice, "proj-a", "colab:alice", "jkp", release=False, t=now + 45)
        self.assertFalse(bool(json.loads(EP._file("h-kp").read_text(encoding="utf-8")).get("want_stop")))
        # P2-03：HTTP 字符串 "false" 必须 400 拒绝
        with self.assertRaises(U.Denied):
            SV._queue_bool({"release": "false"}, "release")

    def test_p1_13_14_p2_01_02_04_quotes_dead_timeout_quota_query_budget(self):
        # P1-14：引号与转义内的 # 不误解析；非法后缀如 1e3 拒绝
        h = WP.job_hints('python train.py --label "run # timeout_min=1 max_cu=2 gpu=T4" \\# max_cu=9 # timeout_min=60 max_cu=1e3')
        self.assertEqual(h["timeout_min"], 60.0)
        self.assertIsNone(h["max_cu"])
        self.assertIsNone(h["gpu"])
        # P1-13：已退出任务不误标 timeout_hit；P2-01：_mem_quota_gb 生效且 .env 不能覆盖受管硬件变量
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(WC, "HOME", os.path.join(td, "h")), mock.patch.object(WC, "DATA_ROOT", td), mock.patch.object(WC, "LOCAL", os.path.join(td, "l")):
                w = WCore.Worker("h-p13", standalone=True)
                w._mem_quota_gb = 16.0
                w.running["k1"] = {"kind": "queue", "key": "k1", "name": "done_j", "project": "p", "pid": 999999, "t0": 1.0, "mono_t0": 0.0, "mono_base": 0.0, "timeout_min": 1.0, "gpus": [], "use": {}, "q": {"state": td}}
                with mock.patch.object(w, "alive_job", return_value=False), mock.patch.object(w, "_pgrp_alive", return_value=False):
                    w.check_timeouts(now=100.0, mono_now=120.0)
                self.assertNotIn("timeout_hit", w.running["k1"])
                hw = WM.hw_env_info([], {"mem": {"total_gb": 128.0}}, mem_quota_gb=w._mem_quota_gb)
                self.assertEqual(hw["ram_gib"], 16.0)
        # P2-02 & P2-04：单次筛选预取余额与预留（零 N+1）+ 池默认 default_max_cu 生效
        now = 1796100000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        CLP.update_pool_config("colab:alice", {"default_max_cu": 50.0}, who=alice, t=now)
        CLP.save_provider_state("alice", {"balance": 5.0, "updated": now}, t=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", [f"q{i}|echo {i}" for i in range(40)], t=now)
        sql_n = [0]
        with DB.colab_read_conn() as conn:
            assert conn is not None
            conn.set_trace_callback(lambda _s: sql_n.__setitem__(0, sql_n[0] + 1))
            got = CLP._next_queued_job_in_conn(conn, "colab:alice", now=now)
            conn.set_trace_callback(None)
        self.assertIsNone(got)
        self.assertLessEqual(sql_n[0], 10, f"候选筛选存在 N+1 重复查询：{sql_n[0]} 次")


if __name__ == "__main__":
    unittest.main()
