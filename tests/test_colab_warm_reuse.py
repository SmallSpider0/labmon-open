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


class TestEphemeralAgentWarmReuse(MediumTest):
    """EphemeralAgent 串行租约执行器：热卡连跑、显存未归零阻断、三截止时间与多成员刷新。"""

    def _mk_agent(self, td: str, *, colab_pool: str | None = "colab:alice",
                  vram_check_fn=None, mono_box=None, idle_release_s: float = 0.0,
                  release_confirm_s: float = 30.0):
        base = Path(td)
        mono = (lambda: mono_box[0]) if mono_box is not None else (lambda: 1000.0)
        ag = LA.EphemeralAgent(
            urls=["http://127.0.0.1:1"],
            project="proj-a",
            host_id="colab-pool-1",
            token="",
            agent_token="lma_test_tok",
            instance_id="inst-warm-1",
            worker_dir=str(base / "wdir"),
            worker_home=str(base / "wdir" / "labmon"),
            leases_root=str(base / "leases"),
            colab_pool=colab_pool,
            high_mem=True,
            idle_release_s=idle_release_s,
            release_confirm_s=release_confirm_s,
            vram_check_fn=vram_check_fn or (lambda: (True, "")),
            mono_clock=mono,
        )
        return ag, base

    def test_start_reset_next_job_for_three_members_and_guard_non_pool(self):
        with tempfile.TemporaryDirectory() as td:
            # 非池 EphemeralAgent 与常驻 LabmonAgent 一律拒绝 pool_lease_*
            non_pool, _ = self._mk_agent(td + "/np", colab_pool=None)
            self.assertFalse(non_pool.execute_op("pool_lease_start", {"lease_id": "l1", "attempt_id": "a1"})["ok"])
            res_ag = LA.LabmonAgent(["http://127.0.0.1:1"], "mac-1", "lma_res")
            self.assertFalse(res_ag.execute_op("pool_lease_start", {})["ok"])

            ag, base = self._mk_agent(td)
            try:
                # 3 位成员顺序接力热卡复用：proj-a -> reset -> proj-b -> reset -> proj-c
                for idx, (proj, jname) in enumerate((("proj-a", "a1"), ("proj-b", "b1"), ("proj-c", "c1")), start=1):
                    aid = f"att-m{idx}"
                    lid = f"lease-m{idx}"
                    r_st = ag.execute_op("pool_lease_start", {
                        "lease_id": lid, "attempt_id": aid, "gen": idx * 2 - 1,
                        "project": proj, "job_name": jname, "jobs_name": "jobs.txt",
                        "line": f"{jname}\techo ok", "sync_wait": True,
                    })
                    self.assertTrue(r_st["ok"], r_st)
                    self.assertEqual(r_st["data"]["warm_state"], "busy")
                    ldir = base / "leases" / aid
                    self.assertTrue((ldir / "work" / "jobs.txt").is_file())
                    env_txt = (ldir / "work" / "jobs.env").read_text(encoding="utf-8")
                    self.assertIn("LABMON_COLAB_POOL=colab:alice", env_txt)
                    self.assertIn("LABMON_HIGH_MEM=1", env_txt)
                    self.assertIn(f"LABMON_WORK_DIR={os.path.realpath(ldir / 'work')}", env_txt)
                    sched = json.loads((Path(ag._host_dir()) / "sched.json").read_text(encoding="utf-8"))
                    self.assertEqual(sched["allowed_projects"], [proj])
                    # 旧代次被通信线程直接拒绝
                    stale = ag.execute_op("pool_lease_start", {
                        "lease_id": "l-old", "attempt_id": "att-old", "gen": 0,
                        "project": proj, "job_name": "x", "line": "x\techo 1",
                    })
                    self.assertFalse(stale["ok"])
                    # 重置清理目录并回到 warm_idle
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
            # 1) GPU 任务显存未归零：阻断复用 -> reset_blocked 并转释放
            ag, _ = self._mk_agent(td + "/gpu", vram_check_fn=lambda: (False, "GPU 0 显存未归零（已用 4096 MiB）"))
            try:
                ag.execute_op("pool_lease_start", {
                    "lease_id": "l1", "attempt_id": "att-gpu", "gen": 1,
                    "project": "proj-a", "job_name": "j1", "line": "j1\techo 1", "sync_wait": True,
                })
                r = ag.execute_op("pool_lease_reset", {
                    "lease_id": "l1", "attempt_id": "att-gpu", "gen": 2, "sync_wait": True,
                })
                self.assertTrue(r["ok"])
                self.assertEqual(r["data"]["warm_state"], "reset_blocked")
                self.assertIn("显存未归零", r["data"]["reset_error"])
                self.assertTrue(ag._remote_stop.is_set())
                # 阻断态拒绝后续新租约
                r2 = ag.execute_op("pool_lease_start", {
                    "lease_id": "l2", "attempt_id": "att-next", "gen": 3,
                    "project": "proj-b", "job_name": "j2", "line": "j2\techo 2",
                })
                self.assertFalse(r2["ok"])
            finally:
                ag.stop()
                with ag._lease_cv:
                    ag._lease_cv.notify_all()

            # 2) 纯 CPU 任务合理跳过显存校验，正常回到 warm_idle
            called = []
            ag_cpu, _ = self._mk_agent(td + "/cpu", vram_check_fn=lambda: (called.append(1) or (False, "不应调用")))
            try:
                ag_cpu.execute_op("pool_lease_start", {
                    "lease_id": "lc", "attempt_id": "att-cpu", "gen": 1, "is_cpu_only": True,
                    "project": "proj-a", "job_name": "c1", "line": "c1\techo 1 # gpus=0", "sync_wait": True,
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
            ag, _ = self._mk_agent(td, mono_box=mono, idle_release_s=60.0, release_confirm_s=30.0)
            try:
                # 截止 1：空机未接活超 idle_release_s -> releasing 并触发退出
                self.assertFalse(ag._check_pool_deadlines())
                mono[0] = 1061.0
                self.assertTrue(ag._check_pool_deadlines())
                self.assertEqual(ag._warm_state, "releasing")
                # 截止 3：收尾释放确认超 release_confirm_s -> 收敛退出
                mono[0] = 1092.0
                self.assertTrue(ag._check_pool_deadlines())
            finally:
                ag.stop()
                with ag._lease_cv:
                    ag._lease_cv.notify_all()

            # 截止 2：任务执行超 task_deadline_s 自动触发重置回 warm_idle
            mono2 = [2000.0]
            ag2, _ = self._mk_agent(td + "/t2", mono_box=mono2)
            try:
                ag2.execute_op("pool_lease_start", {
                    "lease_id": "lt", "attempt_id": "att-t", "gen": 1, "task_deadline_s": 120.0,
                    "project": "proj-a", "job_name": "j1", "line": "j1\techo 1", "sync_wait": True,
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

        sent_ops: list[tuple[str, dict]] = []

        def fake_dispatch(hid, op, payload):
            sent_ops.append((op, dict(payload)))
            return {"ok": True, "rc": 0, "data": {"accepted": True, "stage": "accepted"}}

        # 成员 1（alice）与成员 2（bob）依次接力复用同一热卡
        r1 = CLP.dispatch_pool_lease_start("colab:alice", "colab-pool-a1", jids["ja"], t=now, dispatch_fn=fake_dispatch)
        self.assertEqual(r1["project"], "proj-a")
        CLP.record_attempt_finish(r1["attempt_id"], status="done", rc=0, t=now + 60)
        CLP.on_ephemeral_agent_synced({
            "colab_pool": "colab:alice", "host_id": "colab-pool-a1", "instance_id": "inst-1",
            "pool_lease": {"warm_state": "warm_idle", "stage": "cleaned"},
        }, t=now + 65)
        r2 = CLP.dispatch_pool_lease_start("colab:alice", "colab-pool-a1", jids["jb"], t=now + 70, dispatch_fn=fake_dispatch)
        self.assertEqual(r2["project"], "proj-b")
        self.assertGreater(r2["gen"], r1["gen"])
        CLP.record_attempt_finish(r2["attempt_id"], status="done", rc=0, t=now + 120)

        # 撤权 charlie 后动态鉴权立刻拒绝，即使热卡在线也不允许跑
        CLP.remove_member("colab:alice", "charlie", who=alice, t=now + 130)
        with self.assertRaises(CLP.ColabPoolError):
            CLP.dispatch_pool_lease_start("colab:alice", "colab-pool-a1", jids["jc"], t=now + 135, dispatch_fn=fake_dispatch)

        # 显存未归零 reset_blocked 触发自动转入 releasing 两阶段释放
        res_blk = CLP.on_ephemeral_agent_synced({
            "colab_pool": "colab:alice", "host_id": "colab-pool-a1", "instance_id": "inst-1",
            "pool_lease": {"warm_state": "reset_blocked", "stage": "cleaned", "reset_error": "GPU 0 显存未归零"},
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


if __name__ == "__main__":
    unittest.main()
