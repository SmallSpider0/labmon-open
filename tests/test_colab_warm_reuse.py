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
import time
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
from tests.fixtures import join_colab_pool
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
    CLP.update_colab_grab_settings("colab:alice", {"targets": ["T4", {"accel": "A100", "high_mem": True}]}, who=alice, t=now)
    join_colab_pool("colab:alice", "bob", who=alice, t=now)
    join_colab_pool("colab:alice", "charlie", who=alice, t=now)
    AG.issue_provider_token("colab:alice", "alice", t=now)
    AG.provider_record_heartbeat("colab:alice", {"sessions": [], "sample_id": "初始", "observed_at": now}, provider_id="p1", t=now)
    return tmp, alice, bob, charlie, outsider


def _admin_card(t: float):
    boss = U.Ident("boss", "admin", frozenset({"read"}), "session", "kboss")
    return CLP.get_pool_host_view("colab:alice", who=U.read_viewer(boss, "all"), t=t)["warm_cards"][0]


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
        grab["adopted_sessions"][hid] = {"adopted_by": "alice"}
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


def _settle_on_withdraw(ag):
    """模拟 worker 在撤登记之后完成下一轮结转。"""
    withdraw = ag._withdraw_slot

    def advance(path, previous=None):
        stamp = withdraw(path, previous)
        ST.write_atomic(Path(ag._host_dir()) / "status.json", json.dumps(
            dict(running=[], queues=[], t=time.time(), settled_through=time.monotonic())))
        return stamp

    ag._withdraw_slot = advance


class TestEphemeralAgentWarmReuse(LargeTest):
    """EphemeralAgent 串行租约执行器：热卡连跑、显存未归零阻断、三截止时间与多成员刷新。"""

    def _mk_agent(self, td: str, *, colab_pool: str | None = "colab:alice",
                  vram_check_fn=None, mono_box=None, idle_release_s: float = 0.0,
                  release_confirm_s: float = 30.0, install_worker: bool = True,
                  managed_release: bool = False, settle=True):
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
            if settle:
                _settle_on_withdraw(ag)
        return ag, base

    def test_manual_drain_rejects_before_worker_add(self):
        ag, _ = self._mk_agent(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(ag.stop)
        path = Path(ag._host_dir()) / "overrides.json"
        manual = [dict(kind="drain", by="admin")]
        ST.write_atomic(path, json.dumps(manual))
        with mock.patch.object(LA, "_run_child") as run:
            result = ag.execute_op("pool_lease_start", dict(lease_id="lease", attempt_id="att", gen=1,
                                   project="proj-a", job_name="j", line="j|echo ok", sync_wait=True))
        run.assert_not_called()
        data = result["data"]
        self.assertEqual((data["stage"], data["start_safe"]), ("start_failed", True))
        self.assertEqual((data["unexecuted"], data["uncertain"]), (True, False))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), manual)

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
                self.assertFalse(ag._remote_stop.is_set())
                self.assertFalse(ag._want_unassign)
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
                ag._on_sync_response(dict(idle_release_s=600, idle_elapsed_s=0))
                self.assertEqual(ag._idle_deadline, 1600)
                mono[0] = 1061.0
                ag._on_sync_response(dict(idle_release_s=86400, idle_elapsed_s=61))
                self.assertEqual(ag._idle_deadline, 87400)
                self.assertFalse(ag._check_pool_deadlines())
                self.assertEqual(ag._warm_state, "warm_idle")
                self.assertFalse(ag._want_unassign)
                ag._begin_clean_release({}, mono[0])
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

    def test_repeated_reset_blocked_keeps_hold(self):
        """同代重置阻塞回执保持冻结，不生成停卡命令。"""
        now = 1796000000.0
        _setup_pool_env(self, now=now)
        pid, hid, iid = "colab:alice", "labmon-pool-demo", "inst-demo"
        rec = _register_online_pool_card(hid, iid, now=now)
        with DB.colab_write_tx("准备重置中的热卡") as conn:
            row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
            state = json.loads(row[0])
            grab = state["grab"]
            grab["warm_cards"][hid].update(
                state="resetting", lease_gen=3, reset_gen=3, reset_attempt_id="a", reset_lease_id="l",
            )
            CLP._save_grab_in_tx(conn, pid, state, grab, now)
        rec["pool_lease"] = {
            "warm_state": "reset_blocked", "stage": "exited", "lease_gen": 3, "attempt_id": "a", "lease_id": "l",
        }
        with mock.patch.object(CLP, "flush_pool_side_effects") as flush:
            first = CLP._reconcile_pool_lease_sync(pid, hid, iid, rec, now + 1)
            self.assertTrue(first["blocked_held"])
            before = CLP.get_provider_state("alice")["grab"]
            repeat = CLP._reconcile_pool_lease_sync(pid, hid, iid, rec, now + 2)
            self.assertNotIn("blocked_releasing", repeat)
            self.assertEqual(CLP.get_provider_state("alice")["grab"], before)
            flush.assert_not_called()
            self.assertEqual(before["warm_cards"][hid]["state"], "reconcile_hold")

    def test_three_members_warm_reuse_dynamic_auth_and_reset_blocked_hold(self):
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
            return {"ok": True, "rc": 0, "data": {"accepted": True, "stage": "running", "warm_state": "busy"}}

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
        self.assertTrue(res_blk["pool_lease"].get("blocked_held"))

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
        # 运行满 30 分钟（12 CU/h * 30/60 = 6.0 CU >= max_cu=6.0）：达到 100% 才触发保卡止损
        dispatched = []
        FX.Clock(fixed=now + 30.0 * 60).install(self)
        wd = CLP.check_cu_budgets(
            "colab:alice",
            t=now + 30.0 * 60,
            dispatch_fn=lambda hid, op, p: (dispatched.append((hid, op, p)) or {"ok": True, "data": {"stage": "cleaned", "warm_state": "warm_idle"}}),
        )
        self.assertEqual(len(wd["stopped"]), 1)
        self.assertEqual(wd["warned"], [])
        self.assertEqual(dispatched[0][1], "pool_lease_reset")
        self.assertFalse(dispatched[0][2]["release"])
        # 任务 1 结束完成最终对账并释放预留后，任务 2 立刻放行
        with DB.colab_read_conn() as conn:
            am = json.loads(conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (a1["attempt_id"],)).fetchone()[0])
        self.assertTrue(am.get("budget_stopped"))
        self.assertGreater(am.get("reconciled_cu", 0.0), 5.0)
        # P1-H：余额尚未更新前，已结束未对账的 provisional_cu 仍占位阻断超订；余额刷新对账后立刻放行任务 2
        with self.assertRaises(CLP.ColabPoolError):
            CLP.record_attempt_start(
                "colab:alice", "proj-a", "jobs.txt", "j2",
                host_id="h-cu-2", instance_id="i-cu-2", cu_rate=12.0, t=now + 1800,
            )
        CLP.save_provider_state("alice", {"balance": 10.0, "updated": now + 1805}, t=now + 1805)
        a2 = CLP.record_attempt_start(
            "colab:alice", "proj-a", "jobs.txt", "j2",
            host_id="h-cu-2", instance_id="i-cu-2", cu_rate=12.0, t=now + 1810,
        )
        self.assertEqual(a2["host_id"], "h-cu-2")

    def test_pool_heartbeat_retained_when_final_read_fails(self):
        now = 1796100000.0
        _, actor, _, _, _ = _setup_pool_env(self, now=now)
        pid, hid, iid = "colab:alice", "vm-heartbeat", "inst-heartbeat"
        _register_online_pool_card(hid, iid, now=now)
        CLP.queue_new(actor, "proj-a", pid, "jobs.txt", t=now)
        CLP.queue_add(actor, "proj-a", pid, "jobs.txt", ["trial|echo 1"], t=now)
        aid = CLP.record_attempt_start(pid, "proj-a", "jobs.txt", "trial", host_id=hid, instance_id=iid, t=now)["attempt_id"]
        job = {"name": "trial", "attempt_id": aid, "project": "proj-a", "t0": now}
        EP.sync_agent_state(hid, status={"running": [dict(job, tail=["token=hidden-demo", "step 7"])]},
                            instance_id=iid, t=now + 1)
        self.assertNotIn("hidden-demo", EP._file(hid).read_text())
        with mock.patch("labmon.link.link_for") as link:
            link.return_value.op.side_effect = TimeoutError()
            EP.sync_agent_state(hid, status={"running": []}, usage=[dict(job, t1=now + 2, rc=1)],
                                instance_id=iid, t=now + 2)
        res = QCTL.read_job_log(actor, "proj-a", pid, "jobs.txt", "trial", attempt_id=aid)
        self.assertEqual(res["source"], "sqlite_cache")
        self.assertIn("step 7", res["text"])
        self.assertNotIn("hidden-demo", res["text"])

    def test_short_jobs_snapshot_before_reset_and_never_read_next_lease(self):
        now = 1796100000.0
        _, actor, _, _, _ = _setup_pool_env(self, now=now)
        pid, hid, iid = "colab:alice", "vm-tail", "inst-tail"
        rec = _register_online_pool_card(hid, iid, now=now)
        CLP.queue_new(actor, "proj-a", pid, "sub/jobs.txt", t=now)
        for name, rc in (("short", 0), ("broken", 1), ("timeout", 124)):
            CLP.queue_add(actor, "proj-a", pid, "sub/jobs.txt", [name + "|echo 1"], t=now)
            aid = CLP.record_attempt_start(pid, "proj-a", "sub/jobs.txt", name, host_id=hid, instance_id=iid, t=now)["attempt_id"]
            tail = ["旧行"] * 220 + ["中" * 6000, "Authorization: Bearer sample-hidden", name + " 结束"]
            fake = mock.Mock()
            fake.op.return_value = {"ok": True, "lines": tail}
            with mock.patch("labmon.link.link_for", return_value=fake):
                EP.sync_agent_state(hid, status={"running": []}, instance_id=iid, t=now + 1,
                                    usage=[{"name": name, "attempt_id": aid, "project": "proj-a",
                                            "t0": now, "t1": now + 1, "rc": rc}])
            self.assertEqual(fake.op.call_args_list[0].args[0], "job_log")
            self.assertEqual(fake.op.call_args_list[0].args[1]["attempt_id"], aid)
            with DB.colab_read_conn() as conn:
                raw = conn.execute("SELECT log_text FROM colab_attempts WHERE attempt_id=?", (aid,)).fetchone()[0]
            self.assertLessEqual(len(raw.encode()), 16384)
            self.assertLessEqual(len(raw.splitlines()), 200)
            self.assertNotIn("sample-hidden", raw)
            for state in ("online", "down"):
                EP.save_json(EP._file(hid), dict(rec, state=state, pool_lease={"warm_state": "warm_idle"}))
                read = mock.Mock(return_value={"lines": ["下一单"]})
                res = CLP.queue_log(actor, "proj-a", pid, "sub/jobs.txt", name, t=now + 2, live_log_fn=read)
                read.assert_not_called()
                self.assertEqual(res["source"], "sqlite_cache")
                self.assertIn("快照", res["offline_notice"])
                self.assertIn(name + " 结束", res["text"])
            EP.save_json(EP._file(hid), rec)
            now += 3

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
            _settle_on_withdraw(ag)
            seen_ops: list[tuple[str, dict]] = []
            def _route_op(op, payload=None, **_kw):
                p = dict(payload or {})
                seen_ops.append((op, p))
                if op in ("pool_lease_start", "pool_lease_reset"):
                    return ag.execute_op(op, {**p, "sync_wait": True})
                return WOPS.op_job_log(p, default_data_root=td) if op == "job_log" else {"ok": True}
            try:
                with DB.colab_write_tx("标记热卡已就绪") as conn:
                    ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()[0])
                    ps.setdefault("grab", {})["warm_cards"] = {"labmon-pool-alice-e2e": {"session_name": "labmon-pool-alice-e2e", "host_id": "colab-pool-e2e", "instance_id": "inst-e2e-1", "accel": "A100", "high_mem": True, "state": "warm_idle", "warm_agent_ready": True, "lease_gen": 0, "idle_since": now}}
                    conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = 'colab:alice'", (json.dumps(ps),))
                fake_link = mock.Mock()
                fake_link.op.side_effect = _route_op
                with mock.patch("labmon.link.link_for", return_value=fake_link):
                    st1 = CLP.colab_grab_tick("colab:alice", t=now + 1)["pools"]["colab:alice"]["warm_lease_starts"][0]
                    self.assertEqual(st1["project"], "proj-a")
                    (Path(td) / "leases" / st1["attempt_id"] / "work" / ".logs" / "ja.log").write_text("step 1\nstep 2 done\n", encoding="utf-8")
                    lr1 = CLP.queue_log(alice, "proj-a", "colab:alice", "jobs.txt", "ja", attempt_id=st1["attempt_id"], t=now + 2)
                    self.assertEqual(lr1["source"], "live")
                    self.assertIn("step 2 done", lr1["text"])
                    CLP.on_ephemeral_agent_synced({"colab_pool": "colab:alice", "host_id": "colab-pool-e2e", "instance_id": "inst-e2e-1", "jobs": [{"id": "ja", "attempt_id": st1["attempt_id"], "status": "done", "rc": 0}], "pool_lease": ag._build_ephemeral_meta()["pool_lease"]}, t=now + 10)
                    self.assertTrue(any(o == "pool_lease_reset" for o, _ in seen_ops))
                    CLP.on_ephemeral_agent_synced({"colab_pool": "colab:alice", "host_id": "colab-pool-e2e", "instance_id": "inst-e2e-1", "pool_lease": ag._build_ephemeral_meta()["pool_lease"]}, t=now + 12)
                    st2 = CLP.colab_grab_tick("colab:alice", t=now + 15)["pools"]["colab:alice"]["warm_lease_starts"][0]
                    self.assertEqual((st2["project"], st2["gen"]), ("proj-b", 3))
                    saved = CLP.queue_log(alice, "proj-a", "colab:alice", "jobs.txt", "ja", attempt_id=st1["attempt_id"], t=now + 16)
                    self.assertEqual(saved["source"], "sqlite_cache")
                    self.assertEqual(saved["text"], lr1["text"])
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
        self.assertNotIn("attempt_id", card)  # 缺少提交者，普通池主也不能查看尝试
        card = _admin_card(now + 6)
        self.assertEqual(card["attempt_id"], "att-new")
        self.assertEqual((card["lease_id"], card["lease_gen"]), ("lease-new", 5))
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
            Path(ag._host_dir()).mkdir(parents=True, exist_ok=True)
            ST.write_atomic(Path(ag._host_dir()) / "status.json", json.dumps({"running": [], "queues": []}))
            _settle_on_withdraw(ag)
            ag._vram_check_fn = mock.Mock(return_value=(True, ""))
            ag._wait_drive_sync_converged = lambda *_a, **_kw: (False, "断点上传 503")  # type: ignore[method-assign]
            try:
                ag.execute_op("pool_lease_start", {"lease_id": "l-p3", "attempt_id": "att-p3", "gen": 1, "project": "proj-a", "job_name": "j1", "line": "j1|echo 1", "require_drive_sync": True, "sync_wait": True})
                ckpt_f = Path(td) / "leases" / "att-p3" / "ckpt" / "weights.pt"
                ckpt_f.write_text("keep-me", encoding="utf-8")
                r = ag.execute_op("pool_lease_reset", {"lease_id": "l-p3", "attempt_id": "att-p3", "gen": 2, "sync_wait": True})
                self.assertEqual(r["data"]["warm_state"], "reset_blocked")
                self.assertEqual(r["data"]["stage"], "sync_failed")
                self.assertTrue(ckpt_f.is_file(), "sync_ok=False 严禁 rmtree 销毁未同步断点")
                self.assertIsNotNone(ag.ckpt_dir)
                ag._vram_check_fn.assert_called_once()
                self.assertFalse(ag._want_unassign or ag._release_waiting)
                self.assertIsNone(ag._release_confirm_deadline)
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
        stop, = [c for c in AG.provider_poll(a1["pool_id"], timeout=0, t=now + 9)["commands"] if c["op"] == "stop"]
        self.assertEqual(stop["payload"]["release_kind"], "manual")

    def test_three_refusals_do_not_requeue_on_same_vm_forever(self):
        now, pid, hid = 1796100000., "colab:alice", "colab-retry"
        _, owner, _, _, _ = _setup_pool_env(self, now=now)
        _register_online_pool_card(hid, "inst-retry", now=now)
        args = owner, "proj-a", pid, "jobs.txt"
        CLP.queue_new(*args, t=now)
        jid = CLP.queue_add(*args, ["next|echo ok"], t=now)["job_ids"]["next"]
        calls = []

        def refuse(host, op, payload):
            calls.append(payload["attempt_id"])
            return dict(ok=False, rc=2, data=dict(unexecuted=True, reason="state_reject"))

        for i in range(4):
            with self.assertRaises(CLP.ColabPoolError):
                CLP.dispatch_pool_lease_start(pid, hid, jid, t=now+i, dispatch_fn=refuse)
        self.assertEqual(len(set(calls)), 3)
        self.assertEqual(CLP.get_pool_host_view(pid, who=owner, t=now+5)["warm_cards"][0]["state"], "reconcile_hold")
        self.assertEqual(CLP.queue_ls(owner, "proj-a", pool_id=pid)[0]["rows"][0]["raw_status"], "queued")

    def test_p0_04_start_ack_timeout_keeps_start_pending_vs_explicit_reject_rollback(self):
        now = 1796100000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        _register_online_pool_card("colab-p04", "inst-p04", now=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["j_to|echo 1", "j_rej|echo 2"], t=now)
        with DB.colab_read_conn() as conn:
            jids = {r[0]: int(r[1]) for r in conn.execute("SELECT name, job_id FROM colab_jobs").fetchall()}
        # 1) 明确未执行拒收（rc=2 且 unexecuted=True）安全回滚 queued + warm_idle
        with self.assertRaises(CLP.ColabPoolError):
            CLP.dispatch_pool_lease_start("colab:alice", "colab-p04", jids["j_rej"], t=now, dispatch_fn=lambda h, o, p: {"ok": False, "rc": 2, "data": {"unexecuted": True, "reason": "invalid_params"}, "error": "bad params"})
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
        self.assertLessEqual(len(raw), WCTL.WORKER_ZIPAPP_MAX_BYTES)
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            self.assertTrue(all(i.compress_type == zipfile.ZIP_DEFLATED for i in zf.infolist()))
        # P1-05：nvidia-smi 报 N/A 或缺失一律阻断复用
        with mock.patch.object(LA.shutil, "which", return_value=None):
            ok_miss, _ = LA._check_vram_zero()
            self.assertFalse(ok_miss)
        with mock.patch.object(LA.shutil, "which", return_value="/usr/bin/nvidia-smi"), \
                mock.patch.object(LA, "_gpu_output", side_effect=["", "0, [N/A]\n"]):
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
            wc["labmon-pool-alice-t4"] = {"origin_op_id": "new-t4", "session_name": "labmon-pool-alice-t4", "host_id": "h-t4", "accel": "T4", "high_mem": False, "state": "warm_idle", "idle_since": now}
            wc["labmon-pool-alice-a100"] = {"origin_op_id": "new-a100", "session_name": "labmon-pool-alice-a100", "host_id": "h-a100", "accel": "A100", "high_mem": True, "state": "warm_idle", "idle_since": now}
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
        CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "jb1", host_id="h-b1", instance_id="i-b1", cu_rate=12.0, t=now)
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


class TestRedteamR2AndRealE2EClosures(LargeTest):
    """二轮红队（P0-A~E / P1-A~M / P2-A~F）与真实 Colab T4 实测（E2E-REAL-01）全链路闭环测试。"""

    def test_e2e_real_01_sched_to_core_start_gpu_type_and_p1_k_p2_a(self):
        import ast
        from labmon import workerctl as WCTL
        from tests.worker.helpers import wait_until
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home, local, root = tmp / "h", tmp / "l", tmp / "proj"
            st, lg = tmp / "st", tmp / "lg"
            for d in (home, local, root, st, lg):
                d.mkdir(parents=True, exist_ok=True)
            out_json = tmp / "env.json"
            (root / "jobs.env").write_text(f"QUEUE_STATE={st}\nQUEUE_LOGS={lg}\n", encoding="utf-8")
            (root / "jobs.txt").write_text("j_t4|echo ok\n", encoding="utf-8")
            with mock.patch.object(WC, "HOME", str(home)), mock.patch.object(WC, "DATA_ROOT", str(tmp)), mock.patch.object(WC, "LOCAL", str(local)):
                w = WCore.Worker("h-t4", standalone=True)
                os.makedirs(w.p.dir, exist_ok=True)
                w.info = {"os": "linux", "nproc": 2, "mem": {"limit": 12.67, "used": 1.0, "free": 11.67, "anon": 1.0}, "gpus": [{"i": 0, "uuid": "GPU-T4-0", "name": "Tesla T4", "total": 15360.0, "used": 0.0, "free": 15360.0}]}
                snap = w.snapshot({}, now=100.0)
                self.assertEqual(snap["cards"][0]["name"], "Tesla T4")
                q = {"key": f"{root}:jobs.txt", "project": "demo", "root": str(root), "jobs": "jobs.txt", "jobs_path": str(root / "jobs.txt"), "env": str(root / "jobs.env"), "state": str(st), "logs": str(lg), "stop": "term", "par": 1}
                cmd = f'{sys.executable} -c "import json, os; open({str(out_json)!r}, \'w\', encoding=\'utf-8\').write(json.dumps({{k: os.environ.get(k) for k in (\'LABMON_GPU_TYPE\', \'LABMON_VRAM_GIB\', \'LABMON_RAM_GIB\')}}))"'
                self.assertIsNone(w.start(q, {"name": "j_t4", "cmd": cmd, "ngpu": 1, "est": {"ram": 0, "vram": 0, "cpus": 1}}, snap["cards"]))
                self.assertTrue(wait_until(lambda: out_json.is_file() and out_json.stat().st_size > 0, 10.0))
                env_out = json.loads(out_json.read_text(encoding="utf-8"))
                self.assertEqual(env_out["LABMON_GPU_TYPE"], "Tesla T4")
                self.assertEqual(env_out["LABMON_VRAM_GIB"], "15")
                self.assertTrue(env_out["LABMON_RAM_GIB"].startswith("12.6"))
                # 即使上游只传 uuid 不带 name，hw_env_info 也兜底回查 info.gpus
                self.assertEqual(WM.hw_env_info([{"i": 0, "uuid": "GPU-T4-0"}], w.info)["gpu_type"], "Tesla T4")
        # P1-K：转义空白 `\ #` 与引号内 `#` 绝不破坏命令正文
        self.assertIsNone(WP.job_hints(r"echo abc\ # timeout_min=1")["timeout_min"])
        self.assertEqual(WP.inject_tail_hint('train|echo "run # x"', "timeout_min", "360"), 'train|echo "run # x" # timeout_min=360')
        self.assertEqual(WP.inject_tail_hint('train|echo "timeout_min=example"', "timeout_min", "360"), 'train|echo "timeout_min=example" # timeout_min=360')
        # P2-A：多行三引号与 f-string 缩进压缩语义保真
        src = 'def f(x):\n    return f"""a{x}\n      b\n    c"""\n'
        comp = WCTL._compress_py_indent(src)
        self.assertEqual(ast.dump(ast.parse(src)), ast.dump(ast.parse(comp)))

    def test_p0_a_same_vm_cross_lease_same_job_name_no_crosstalk(self):
        now = 1796200000.0
        _, alice, bob, _, _ = _setup_pool_env(self, now=now)
        _register_online_pool_card("colab-pa", "inst-pa", now=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_new(bob, "proj-b", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["train|echo a"], t=now)
        CLP.queue_add(bob, "proj-b", "colab:alice", "jobs.txt", ["train|echo b"], t=now)
        with DB.colab_read_conn() as conn:
            jids = {r[0]: int(r[1]) for r in conn.execute("SELECT project, job_id FROM colab_jobs").fetchall()}
        ok_run = lambda h, o, p: {"ok": True, "rc": 0, "data": {"accepted": True, "stage": "running", "warm_state": "busy"}}
        r1 = CLP.dispatch_pool_lease_start("colab:alice", "colab-pa", jids["proj-a"], t=now, dispatch_fn=ok_run)
        CLP.on_ephemeral_agent_synced({
            "colab_pool": "colab:alice", "host_id": "colab-pa", "instance_id": "inst-pa",
            "jobs": [{"id": "train", "attempt_id": r1["attempt_id"], "status": "done", "rc": 0, "log_tail": "OLD_LOG"}],
            "pool_lease": {"warm_state": "busy", "stage": "running", "lease_id": r1["lease_id"], "attempt_id": r1["attempt_id"], "lease_gen": r1["gen"]},
        }, t=now + 5)
        c_r = CLP.get_pool_host_view("colab:alice", who=alice, t=now + 6)["warm_cards"][0]
        self.assertEqual(c_r["state"], "resetting")
        CLP.on_ephemeral_agent_synced({
            "colab_pool": "colab:alice", "host_id": "colab-pa", "instance_id": "inst-pa",
            "pool_lease": {"warm_state": "warm_idle", "stage": "cleaned", "lease_id": c_r["reset_lease_id"], "attempt_id": c_r["reset_attempt_id"], "lease_gen": c_r["reset_gen"]},
        }, t=now + 7)
        r2 = CLP.dispatch_pool_lease_start("colab:alice", "colab-pa", jids["proj-b"], t=now + 8, dispatch_fn=ok_run)
        # 投喂携带旧 attempt_id 与旧日志的同名 train 历史：严禁串账新租约！
        CLP.on_ephemeral_agent_synced({
            "colab_pool": "colab:alice", "host_id": "colab-pa", "instance_id": "inst-pa",
            "jobs": [{"id": "train", "attempt_id": r1["attempt_id"], "status": "done", "rc": 0, "log_tail": "OLD_LOG"}],
            "pool_lease": {"warm_state": "busy", "stage": "running", "lease_id": r2["lease_id"], "attempt_id": r2["attempt_id"], "lease_gen": r2["gen"]},
        }, t=now + 10)
        self.assertEqual(CLP.queue_ls(bob, "proj-b", pool_id="colab:alice")[0]["rows"][0]["raw_status"], "running")
        self.assertEqual(CLP.get_pool_host_view("colab:alice", who=alice, t=now + 11)["warm_cards"][0]["state"], "busy")

    def test_p0_b_c_e_start_pending_timeout_no_requeue_zero_bypass_and_uncertain_hold(self):
        now = 1796200000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        _register_online_pool_card("labmon-pool-alice-pb", "inst-pb", now=now)
        AG.issue_provider_token("colab:alice", "alice", t=now)
        AG.provider_record_heartbeat("colab:alice", {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "s1", "sample_seq": 1, "observed_at": now, "sessions": [{"name": "labmon-pool-alice-pb", "accel": "A100", "high_mem": True}]}, provider_id="p1", t=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["jb1|echo 1", "jb2|echo 2"], t=now)
        with DB.colab_read_conn() as conn:
            jids = {r[0]: int(r[1]) for r in conn.execute("SELECT name, job_id FROM colab_jobs").fetchall()}
        # P0-E：仅 accepted 保留 start_pending 与 start_deadline
        r_acc = CLP.dispatch_pool_lease_start("colab:alice", "labmon-pool-alice-pb", jids["jb1"], t=now, dispatch_fn=lambda h, o, p: {"ok": True, "rc": 0, "data": {"accepted": True, "stage": "accepted"}})
        c0 = CLP.get_pool_host_view("colab:alice", who=alice, t=now + 1)["warm_cards"][0]
        self.assertEqual(c0["state"], "start_pending")
        self.assertIsNotNone(c0.get("start_deadline"))
        # P0-B：即使 ephemeral 保留旧代次 warm_idle 快照，跨越 120s 截止绝不回排 queued，转 reconcile_hold 隔离
        ep_f = EP._file("labmon-pool-alice-pb")
        ep_d = json.loads(ep_f.read_text(encoding="utf-8"))
        ep_d["pool_lease"] = {"warm_state": "warm_idle", "lease_gen": 0}
        ST.write_atomic(ep_f, json.dumps(ep_d))
        CLP.colab_grab_tick("colab:alice", t=now + 130)
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id="colab:alice")[0]["rows"][0]["raw_status"], "running")
        self.assertEqual(CLP.get_pool_host_view("colab:alice", who=alice, t=now + 131)["warm_cards"][0]["state"], "reconcile_hold")
        # P0-E：Agent 报 start_uncertain 同样隔离不回排
        res_u = CLP.on_ephemeral_agent_synced({
            "colab_pool": "colab:alice", "host_id": "labmon-pool-alice-pb", "instance_id": "inst-pb",
            "pool_lease": {"warm_state": "start_uncertain", "stage": "start_uncertain", "start_safe": False, "lease_id": r_acc["lease_id"], "attempt_id": r_acc["attempt_id"], "lease_gen": r_acc["gen"]},
        }, t=now + 132)
        self.assertTrue(res_u["pool_lease"].get("start_uncertain_held"))
        self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id="colab:alice")[0]["rows"][0]["raw_status"], "running")

    def test_p0_d_p1_a_b_e_drive_sync_missing_blocks_vram_zero_and_auto_timeout(self):
        # P1-A：16 MiB 显存残留与不可解析 compute-apps 一律阻断复用
        with mock.patch.object(LA.shutil, "which", return_value="/usr/bin/nvidia-smi"):
            with mock.patch.object(LA, "_gpu_output", side_effect=["", "0, 16\n"]):
                self.assertFalse(LA._check_vram_zero()[0])
            with mock.patch.object(LA, "_gpu_output", side_effect=["ERR_GARBAGE\n"]):
                self.assertFalse(LA._check_vram_zero()[0])
        # P0-D & P1-B：启用 require_drive_sync 但缺 .sync_state.json 阻断删目录；空租约 reset / 错误 instance_id / 冲突参数均 rc=2
        with tempfile.TemporaryDirectory() as td:
            wh = Path(td) / "labmon"
            wh.mkdir()
            (wh / "labmon_worker.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
            ag = LA.EphemeralAgent(urls=["http://127.0.0.1:1"], project="proj-a", host_id="h-pd", token="", agent_token="lma_pd", instance_id="inst-pd", worker_dir=td, worker_home=str(wh), leases_root=str(Path(td) / "leases"), colab_pool="colab:alice", sync_wait=0.05, vram_check_fn=lambda: (True, ""))
            ag._worker_running = lambda: True  # type: ignore[method-assign]
            Path(ag._host_dir()).mkdir(parents=True, exist_ok=True)
            ST.write_atomic(Path(ag._host_dir()) / "status.json", json.dumps({"running": [], "queues": []}))
            _settle_on_withdraw(ag)
            try:
                self.assertEqual(ag.execute_op("pool_lease_reset", {"lease_id": "l0", "attempt_id": "a0", "gen": 1})["rc"], 2)
                self.assertEqual(ag.execute_op("pool_lease_start", {"instance_id": "wrong", "lease_id": "l1", "attempt_id": "a1", "gen": 1, "project": "proj-a", "job_name": "j1", "line": "j1|echo 1"})["rc"], 2)
                ag.execute_op("pool_lease_start", {"instance_id": "inst-pd", "lease_id": "l1", "attempt_id": "a1", "gen": 1, "project": "proj-a", "job_name": "j1", "line": "j1|echo 1", "require_drive_sync": True, "sync_wait": True})
                self.assertEqual(ag.execute_op("pool_lease_start", {"instance_id": "inst-pd", "lease_id": "l1", "attempt_id": "a1", "gen": 1, "project": "proj-b", "job_name": "j1", "line": "j1|echo 1"})["rc"], 2)
                marker = Path(td) / "leases" / "a1" / "ckpt" / "w.pt"
                marker.write_text("x", encoding="utf-8")
                rr = ag.execute_op("pool_lease_reset", {"instance_id": "inst-pd", "lease_id": "l1", "attempt_id": "a1", "gen": 2, "sync_wait": True})
                self.assertEqual(rr["data"]["stage"], "sync_failed")
                self.assertTrue(marker.is_file(), "require_drive_sync=True 缺同步状态文件严禁删目录")
            finally:
                ag.stop()
                with ag._lease_cv:
                    ag._lease_cv.notify_all()
        # P1-E：Agent 自主超时下一代受控收敛（不再 ignored_identity_mismatch）
        now = 1796200000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        _register_online_pool_card("colab-pe", "inst-pe", now=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["jt|echo 1"], t=now)
        with DB.colab_read_conn() as conn:
            jid = int(conn.execute("SELECT job_id FROM colab_jobs").fetchone()[0])
        r1 = CLP.dispatch_pool_lease_start("colab:alice", "colab-pe", jid, t=now, dispatch_fn=lambda h, o, p: {"ok": True, "rc": 0, "data": {"stage": "running", "warm_state": "busy"}})
        res_to = CLP.on_ephemeral_agent_synced({
            "colab_pool": "colab:alice", "host_id": "colab-pe", "instance_id": "inst-pe",
            "pool_lease": {"warm_state": "warm_idle", "stage": "cleaned", "autonomous_timeout": True, "prev_gen": r1["gen"], "lease_gen": r1["gen"] + 1, "lease_id": r1["lease_id"], "attempt_id": r1["attempt_id"]},
        }, t=now + 60)
        self.assertTrue(res_to["pool_lease"].get("autonomous_timeout_reconciled"))
        self.assertEqual(CLP.get_pool_host_view("colab:alice", who=alice, t=now + 61)["warm_cards"][0]["state"], "warm_idle")

    def test_p1_c_d_f_g_h_i_l_m_p2_c_governance_grab_budget_log_and_match(self):
        now = 1796200000.0
        _, alice, bob, _, _ = _setup_pool_env(self, now=now)
        CLP.update_pool_config("colab:alice", {"max_concurrent": 2}, who=alice, t=now)
        AG.issue_provider_token("colab:alice", "alice", t=now)
        CLP.update_colab_grab_settings("colab:alice", {"targets": [{"accel": "A100", "high_mem": True}]}, who=alice, t=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "sub/jobs.txt", t=now)
        CLP.queue_new(bob, "proj-b", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "sub/jobs.txt", ["jn|echo 1 # gpu=A100 max_cu=6"], t=now)
        CLP.queue_add(bob, "proj-b", "colab:alice", "jobs.txt", ["jb|echo 2 # gpu=A100"], t=now)
        # P1-M：ngpu>1 与 GPU 任务配 CPU 卡拦截
        self.assertFalse(CLP._job_matches_card({"hints": {"ngpu": 2}}, {"accel": "A100", "high_mem": True}))
        self.assertFalse(CLP._job_matches_card({"hints": {"ngpu": 1}}, {"accel": "CPU", "high_mem": False}))
        self.assertTrue(CLP._job_matches_card({"hints": {"ngpu": 0, "gpu": "cpu"}}, {"accel": "CPU", "high_mem": False}))
        # P1-G：在线热卡接手已有 submitting 抢卡任务，旧 new 撤销且 materialize 返回 None
        AG.provider_record_heartbeat("colab:alice", {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "s1", "sample_seq": 1, "observed_at": now, "sessions": []}, provider_id="p1", t=now)
        d_new = CLP.colab_grab_tick("colab:alice", t=now + 1)["pools"]["colab:alice"]["dispatched"][0]
        _register_online_pool_card("colab-pg", "inst-pg", now=now + 2)
        with DB.colab_write_tx("注入物理 VM 保活身份与在线热卡") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()[0])
            ps["grab"]["warm_cards"] = {"labmon-pool-alice-pg": {"session_name": "labmon-pool-alice-pg", "host_id": "colab-pg", "instance_id": "inst-pg", "accel": "A100", "high_mem": True, "state": "warm_idle", "warm_agent_ready": True, "vm_launch_op_id": "lop-init", "vm_init_attempt_id": "att-init", "lease_gen": 1, "idle_since": now + 2}}
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = 'colab:alice'", (json.dumps(ps),))
        AG.provider_record_heartbeat("colab:alice", {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "s2", "sample_seq": 2, "observed_at": now + 3, "sessions": [{"name": "labmon-pool-alice-pg", "accel": "A100", "high_mem": True}]}, provider_id="p1", t=now + 3)
        fake_lk = mock.Mock()
        fake_lk.op.side_effect = lambda op, p, **kw: {"ok": True, "rc": 0, "data": {"stage": "running", "warm_state": "busy", "jobs_name": p.get("jobs_name")}} if op == "pool_lease_start" else (_ for _ in ()).throw(LK.LinkError(403, "目录围栏拒绝"))
        with mock.patch("labmon.link.link_for", return_value=fake_lk):
            tk = CLP.colab_grab_tick("colab:alice", t=now + 4)["pools"]["colab:alice"]
            self.assertEqual(len(tk.get("warm_lease_starts") or []), 1)
            self.assertIsNone(CLP.materialize_provider_command("colab:alice", {"op": "new", "op_id": d_new["op_id"], "payload": {}}, t=now + 5))
            # P1-L：目录围栏 403 必须透传 403，绝不吞掉伪装 200 离线
            with self.assertRaises(CLP.ColabPoolError) as cm_403:
                CLP.queue_log(alice, "proj-a", "colab:alice", "sub/jobs.txt", "jn", attempt_id=tk["warm_lease_starts"][0]["attempt_id"], t=now + 5)
            self.assertEqual(cm_403.exception.code, 403)
        # P1-F：热卡第 2 单复用后，Provider 原始物理 VM 保活身份回执仍生效不被误忽略
        ka_ok = CLP.handle_provider_ack("colab:alice", {"op_id": "ka-reuse-1", "op": "keepalive", "ok": False, "status": "process_dead", "alive": False, "session_name": "labmon-pool-alice-pg", "instance_id": "inst-pg", "launch_op_id": "lop-init", "attempt_id": "att-init"}, provider_id="p1", t=now + 6)
        self.assertFalse(ka_ok["detail"].get("ignored_instance_mismatch"))
        # P1-C & P1-D & P1-I & P2-C：ACK 丢失条件切绑（旧绑定保留 proj-a -> 收到匹配的 proj-b 心跳才切换）与撤权作废 start_pending
        _register_online_pool_card("colab-pc", "inst-pc", now=now + 7)
        with DB.colab_read_conn() as conn:
            jb_id = int(conn.execute("SELECT job_id FROM colab_jobs WHERE name = 'jb'").fetchone()[0])
        r_b = CLP.dispatch_pool_lease_start("colab:alice", "colab-pc", jb_id, t=now + 8, dispatch_fn=lambda h, o, p: (_ for _ in ()).throw(LK.LinkError(504, "ack lost")))
        self.assertEqual(json.loads(EP._file("colab-pc").read_text(encoding="utf-8")).get("project"), "proj-a")
        self.assertTrue(CLP.reconcile_pool_project_handover("colab:alice", "colab-pc", "inst-pc", {"project": "proj-b", "lease_id": r_b["lease_id"], "attempt_id": r_b["attempt_id"], "lease_gen": r_b["gen"]}))
        self.assertEqual(json.loads(EP._file("colab-pc").read_text(encoding="utf-8")).get("project"), "proj-b")
        CLP.remove_member("colab:alice", "bob", who=alice, t=now + 9)
        self.assertEqual(CLP.get_pool_host_view("colab:alice", who=alice, t=now + 10)["warm_cards"][-1]["state"], "resetting")

    def test_p1_h_i_p2_c_budget_no_override_requeue_live_rate_and_kill_stage(self):
        now = 1796200000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        CLP.update_pool_config("colab:alice", {"max_concurrent": 3, "default_max_cu": 6.0}, who=alice, t=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["jrq|echo 1", "jlr|echo 2", "jnat|echo 3"], t=now)
        # P1-I：已有手工 --requeue stopping 时，预算巡检绝不覆盖 requeue_on_stop / kill_release
        a1 = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "jrq", host_id="h-rq", instance_id="i-rq", cu_rate=12.0, t=now)
        CLP.queue_kill(alice, "proj-a", "colab:alice", "jrq", requeue=True, release=True, t=now + 10, dispatch_fn=lambda h, o, p: {"ok": True, "data": {"stage": "accepted"}})
        CLP.check_cu_budgets("colab:alice", t=now + 3600, dispatch_fn=lambda h, o, p: {"ok": True, "data": {"stage": "accepted"}})
        with DB.colab_read_conn() as conn:
            rq_flag = conn.execute("SELECT requeue_on_stop FROM colab_jobs WHERE name = 'jrq'").fetchone()[0]
            am1 = json.loads(conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (a1["attempt_id"],)).fetchone()[0])
            ts_first = am1.get("kill_stage_at")
        self.assertEqual(rq_flag, 1)
        self.assertTrue(am1.get("kill_release"))
        # P2-C：同阶段重复上报保持原 kill_stage_at 不变；自然结束不写 kill_stage
        with DB.colab_write_tx("重复上报同阶段") as conn:
            CLP._set_attempt_kill_stage_in_tx(conn, a1["attempt_id"], "accepted", now=now + 99)
        with DB.colab_read_conn() as conn:
            self.assertEqual(json.loads(conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (a1["attempt_id"],)).fetchone()[0]).get("kill_stage_at"), ts_first)
        # P1-H：预约时无初始速率，运行期通过实例实时 cu_rate 刷新触发默认 max_cu=6 预算保护
        _register_online_pool_card("h-lr", "i-lr", accel="A100", now=now + 3600)
        a2 = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "jlr", host_id="h-lr", instance_id="i-lr", cu_rate=None, t=now)
        wd = CLP.check_cu_budgets("colab:alice", t=now + 3600, dispatch_fn=lambda h, o, p: {"ok": True, "data": {"stage": "accepted"}})
        self.assertEqual([s["attempt_id"] for s in wd["stopped"]], [a2["attempt_id"]])
        # 自然结束任务绝不误写 kill_stage
        a3 = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "jnat", host_id="h-nat", instance_id="i-nat", t=now + 10)
        CLP.record_attempt_finish(a3["attempt_id"], status="done", rc=0, t=now + 20)
        with DB.colab_write_tx("自然结束不应写入 cleaned") as conn:
            CLP._set_attempt_kill_stage_in_tx(conn, a3["attempt_id"], "cleaned", now=now + 21)
        with DB.colab_read_conn() as conn:
            self.assertIsNone(json.loads(conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (a3["attempt_id"],)).fetchone()[0]).get("kill_stage"))


class TestRedteamR3SurgicalClosures(LargeTest):
    """第三轮终审 17 项（4 P0 + 8 P1 + 5 P2）真实入口闭环回归测试。"""

    def test_r3_p0_a_stop_confirm_and_usage_merge_strict_attempt_id(self):
        now = 1796300000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        _register_online_pool_card("colab-r3a", "inst-r3a", now=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["train|echo 1"], t=now)
        a1 = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "train", host_id="colab-r3a", instance_id="inst-r3a", t=now)
        CLP.record_attempt_finish(a1["attempt_id"], status="failed", rc=1, log_text="OLD_LOG_A1", t=now + 5)
        CLP.queue_retry(alice, "proj-a", "colab:alice", "jobs.txt", job_names=["train"], t=now + 6)
        a2 = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "train", host_id="colab-r3a", instance_id="inst-r3a", t=now + 7)
        ep_f = EP._file("colab-r3a")
        ep_d = json.loads(ep_f.read_text(encoding="utf-8"))
        ep_d["jobs"] = [
            {"id": "train", "attempt_id": a1["attempt_id"], "status": "done", "rc": 0, "log_tail": "OLD_LOG_A1"},
            {"id": "train", "status": "done", "rc": 0, "log_tail": "UNTAGGED_OLD"},
        ]
        ST.write_atomic(ep_f, json.dumps(ep_d))
        EP.sync_agent_state("colab-r3a", status={"running": []}, usage=[{"name": "train", "attempt_id": a2["attempt_id"], "project": "proj-a", "rc": 1, "t0": now + 7, "t1": now + 9}], instance_id="inst-r3a", t=now + 9)
        j2_after = [j for j in json.loads(ep_f.read_text(encoding="utf-8")).get("jobs") or [] if j.get("attempt_id") == a2["attempt_id"]]
        self.assertTrue(j2_after and not j2_after[0].get("log_tail"))
        CLP.queue_retry(alice, "proj-a", "colab:alice", "jobs.txt", job_names=["train"], t=now + 10)
        a3 = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "train", host_id="colab-r3a", instance_id="inst-r3a", t=now + 11)
        ep_d2 = json.loads(ep_f.read_text(encoding="utf-8"))
        ep_d2["jobs"] = [{"id": "train", "attempt_id": a1["attempt_id"], "status": "done", "rc": 0, "log_tail": "OLD_LOG_A1"}]
        ST.write_atomic(ep_f, json.dumps(ep_d2))
        CLP.confirm_instance_stopped("colab-r3a", "inst-r3a", t=now + 15)
        with DB.colab_read_conn() as conn:
            st3, rc3, log3 = conn.execute("SELECT status, rc, log_text FROM colab_attempts WHERE attempt_id = ?", (a3["attempt_id"],)).fetchone()
        self.assertEqual((st3, rc3), ("killed", 143))
        self.assertNotIn("OLD_LOG_A1", str(log3 or ""))

    def test_r3_p0_c_d_e_new_p1_cold_start_drain_timeout_add_timeout_and_drive_cfg(self):
        now = 1796300000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        with tempfile.TemporaryDirectory() as td:
            wh = Path(td) / "labmon"
            wh.mkdir()
            (wh / "labmon_worker.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
            ld_c = Path(td) / "leases" / "att-c0"
            (ld_c / "work").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"LABMON_CKPT_DIR": str(ld_c / "ckpt")}):
                ag_c = LA.EphemeralAgent(urls=["http://127.0.0.1:1"], project="proj-a", host_id="h-c0", token="", agent_token="lma_c0", instance_id="inst-c0", worker_dir=td, worker_home=str(wh), leases_root=str(Path(td) / "leases"), jobs_file=str(ld_c / "work" / "jobs.txt"), root_dir=str(ld_c / "work"), lease_dir=str(ld_c), colab_pool="colab:alice", attempt_id="att-c0", lease_id="l-c0", lease_gen=1, require_drive_sync=False, vram_check_fn=lambda: (True, ""))
                self.assertFalse(ag_c._require_drive_sync)
                ag_c._worker_running = lambda: False  # type: ignore[method-assign]
                r_c0 = ag_c.execute_op("pool_lease_reset", {"instance_id": "inst-c0", "lease_id": "l-c0", "attempt_id": "att-c0", "gen": 2, "sync_wait": True})
                self.assertEqual(r_c0["data"]["warm_state"], "warm_idle")
                ag_c._worker_running = lambda: True  # type: ignore[method-assign]
                ag_c.worker_tick_s = 0.1
                Path(ag_c._host_dir()).mkdir(parents=True, exist_ok=True)
                st_p = Path(ag_c._host_dir()) / "status.json"
                ST.write_atomic(st_p, json.dumps({"running": [], "queues": []}))
                os.utime(st_p, (1000.0, 1000.0))
                ag_c.execute_op("pool_lease_start", {"instance_id": "inst-c0", "lease_id": "l-c1", "attempt_id": "att-c1", "gen": 3, "project": "proj-a", "job_name": "j1", "line": "j1|echo 1", "sync_wait": True})
                r_stale = ag_c.execute_op("pool_lease_reset", {"instance_id": "inst-c0", "lease_id": "l-c1", "attempt_id": "att-c1", "gen": 4, "sync_wait": True})
                self.assertEqual(r_stale["data"]["warm_state"], "reset_blocked")
                self.assertIn("drain", r_stale["data"]["reset_error"])
                ag_e = LA.EphemeralAgent(urls=["http://127.0.0.1:1"], project="proj-a", host_id="h-e0", token="", agent_token="lma_e0", instance_id="inst-e0", worker_dir=td, worker_home=str(wh), leases_root=str(Path(td) / "leases"), colab_pool="colab:alice", vram_check_fn=lambda: (True, ""))
                with mock.patch.object(LA, "_run_child", side_effect=LA.subprocess.TimeoutExpired(["py"], 25)):
                    r_to = ag_e.execute_op("pool_lease_start", {"instance_id": "inst-e0", "lease_id": "l-e1", "attempt_id": "att-e1", "gen": 1, "project": "proj-a", "job_name": "j1", "line": "j1|echo 1", "sync_wait": True})
                self.assertEqual((r_to["data"]["warm_state"], r_to["data"]["start_safe"]), ("start_uncertain", False))
                ag_e2 = LA.EphemeralAgent(urls=["http://127.0.0.1:1"], project="proj-a", host_id="h-e2", token="", agent_token="lma_e2", instance_id="inst-e2", worker_dir=td, worker_home=str(wh), leases_root=str(Path(td) / "leases"), colab_pool="colab:alice", vram_check_fn=lambda: (True, ""))
                ag_e2._worker_running = lambda: False  # type: ignore[method-assign]
                ag_e2._op_worker_start = lambda _p: {"ok": True}  # type: ignore[method-assign]
                r_pr = ag_e2.execute_op("pool_lease_start", {"instance_id": "inst-e2", "lease_id": "l-e2", "attempt_id": "att-e2", "gen": 1, "project": "proj-a", "job_name": "j1", "line": "j1|echo 1", "sync_wait": True})
                self.assertEqual((r_pr["data"]["warm_state"], r_pr["data"]["start_safe"]), ("start_uncertain", False))
                for a_x in (ag_c, ag_e, ag_e2):
                    a_x.stop()
                    with a_x._lease_cv:
                        a_x._lease_cv.notify_all()
        CLP.update_pool_config("colab:alice", {"require_drive_sync": True}, who=alice, t=now)
        with DB.colab_read_conn() as conn:
            self.assertTrue(CLP._pool_requires_drive_sync_in_conn(conn, "colab:alice"))

    def test_r3_p0_b_p1_c_d_f_hold_recovery_freeze_and_agent_handover(self):
        now = 1796300000.0
        _, alice, bob, _, _ = _setup_pool_env(self, now=now)
        AG.issue_provider_token("colab:alice", "alice", t=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_new(bob, "proj-b", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["ja|echo 1"], t=now)
        CLP.queue_add(bob, "proj-b", "colab:alice", "jobs.txt", ["jb|echo 2"], t=now)
        _register_online_pool_card("labmon-pool-alice-r3f", "inst-r3f", now=now)
        with DB.colab_read_conn() as conn:
            jids = {r[0]: int(r[1]) for r in conn.execute("SELECT name, job_id FROM colab_jobs").fetchall()}
        r_sp = CLP.dispatch_pool_lease_start("colab:alice", "labmon-pool-alice-r3f", jids["jb"], t=now, dispatch_fn=lambda h, o, p: (_ for _ in ()).throw(LK.LinkError(504, "ack lost")))
        with DB.colab_read_conn() as conn:
            grab_sp = CLP._norm_colab_grab(json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()[0]).get("grab"))
        self.assertTrue(CLP._has_active_lease_switch_work(grab_sp))
        body_sync = {
            "status": {"running": [{"name": "jb", "attempt_id": r_sp["attempt_id"], "project": "proj-b", "t0": now + 1}]},
            "events": [{"project": "proj-b", "kind": "start", "msg": "ok"}],
            "ephemeral_meta": {"pool_lease": {"warm_state": "busy", "stage": "running", "project": "proj-b", "lease_id": r_sp["lease_id"], "attempt_id": r_sp["attempt_id"], "lease_gen": r_sp["gen"]}},
        }
        res_ag, _, _ = AG.sync("labmon-pool-alice-r3f", body_sync, instance_id="inst-r3f", t=now + 2)
        self.assertTrue(res_ag.get("ok"))
        self.assertEqual(json.loads(EP._file("labmon-pool-alice-r3f").read_text(encoding="utf-8")).get("project"), "proj-b")
        CLP.queue_kill(bob, "proj-b", "colab:alice", "jb", t=now + 5, dispatch_fn=lambda h, o, p: {"ok": True, "data": {"stage": "accepted"}})
        AG.clear_provider("colab:alice")  # 失联时超时重置必须隔离，延迟清理仍可收敛
        CLP.colab_grab_tick("colab:alice", t=now + 110)
        c_h = CLP.get_pool_host_view("colab:alice", who=alice, t=now + 111)["warm_cards"][0]
        self.assertEqual((c_h["state"], c_h.get("hold_from")), ("reconcile_hold", "reset_timeout"))
        self.assertNotIn("reset_lease_id", c_h)
        self.assertNotIn("reset_attempt_id", c_h)
        c_h = _admin_card(now + 111)
        self.assertEqual((c_h["reset_lease_id"], c_h["reset_attempt_id"]), (r_sp["lease_id"], r_sp["attempt_id"]))
        CLP.on_ephemeral_agent_synced({
            "colab_pool": "colab:alice", "host_id": "labmon-pool-alice-r3f", "instance_id": "inst-r3f",
            "pool_lease": {"warm_state": "warm_idle", "stage": "cleaned", "lease_id": c_h["reset_lease_id"], "attempt_id": c_h["reset_attempt_id"], "lease_gen": c_h["reset_gen"]},
        }, t=now + 112)
        self.assertEqual(CLP.get_pool_host_view("colab:alice", who=alice, t=now + 113)["warm_cards"][0]["state"], "warm_idle")
        with DB.colab_write_tx("置入 reset_timeout 隔离") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()[0])
            ps["grab"]["warm_cards"]["labmon-pool-alice-r3f"]["state"] = "reconcile_hold"
            ps["grab"]["warm_cards"]["labmon-pool-alice-r3f"]["hold_from"] = "reset_timeout"
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = 'colab:alice'", (json.dumps(ps),))
        AG.provider_record_heartbeat("colab:alice", {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "s-rec", "sample_seq": 1, "observed_at": now + 120, "sessions": [{"name": "labmon-pool-alice-r3f", "accel": "A100", "high_mem": True}]}, provider_id="p1", t=now + 120)
        CLP.colab_grab_tick("colab:alice", t=now + 121)
        self.assertEqual(CLP.get_pool_host_view("colab:alice", who=alice, t=now + 122)["warm_cards"][0]["state"], "reconcile_hold")

    def test_r3_p1_b_g_h_i_k_m_and_p2_c_d_end_to_end_invariants(self):
        now = 1796300000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        h_cpu = WP.job_hints("python run.py # gpu=CPU")
        self.assertEqual(h_cpu["ngpu"], 0)
        self.assertTrue(CLP._job_matches_card({"hints": h_cpu}, {"accel": "CPU", "high_mem": False}))
        self.assertFalse(CLP._job_matches_card({"hints": WP.job_hints("python run.py # gpus=1 gpu=CPU")}, {"accel": "CPU", "high_mem": False}))
        rep_line = WP.inject_tail_hint("j0|python a.py # timeout_min=0", "timeout_min", "60")
        self.assertEqual(WP.job_hints(rep_line.split("|", 1)[1])["timeout_min"], 60.0)
        self.assertEqual(WP.job_hints("python a.py # timeout_min=0 timeout_min=45")["timeout_min"], 45.0)
        CLP.save_provider_state("alice", {"balance": 10.0, "rate": 2.0, "updated": now}, t=now)
        AG.issue_provider_token("colab:alice", "alice", t=now)
        CLP.update_colab_grab_settings("colab:alice", {"targets": [{"accel": "A100", "high_mem": True}]}, who=alice, t=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["jg|echo 1 # gpu=A100 max_cu=6"], t=now)
        AG.provider_record_heartbeat("colab:alice", {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "sg1", "sample_seq": 1, "observed_at": now, "sessions": []}, provider_id="p1", t=now)
        CLP.colab_grab_tick("colab:alice", t=now + 1)
        _register_online_pool_card("colab-r3g", "inst-r3g", now=now + 2)
        with DB.colab_write_tx("注入热卡") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = 'colab:alice'").fetchone()[0])
            ps["grab"]["warm_cards"] = {"labmon-pool-alice-r3g": {"session_name": "labmon-pool-alice-r3g", "host_id": "colab-r3g", "instance_id": "inst-r3g", "accel": "A100", "high_mem": True, "state": "warm_idle", "warm_agent_ready": True, "lease_gen": 1, "idle_since": now + 2}}
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = 'colab:alice'", (json.dumps(ps),))
        AG.provider_record_heartbeat("colab:alice", {"reconciled": True, "sessions_ok": True, "boot_id": "b1", "sample_id": "sg2", "sample_seq": 2, "observed_at": now + 3, "sessions": [{"name": "labmon-pool-alice-r3g", "accel": "A100", "high_mem": True}]}, provider_id="p1", t=now + 3)
        fake_lk = mock.Mock()
        fake_lk.op.return_value = {"ok": True, "rc": 0, "data": {"stage": "running", "warm_state": "busy"}}
        with mock.patch("labmon.link.link_for", return_value=fake_lk):
            tk = CLP.colab_grab_tick("colab:alice", t=now + 4)["pools"]["colab:alice"]
        self.assertEqual(len(tk.get("warm_lease_starts") or []), 1)
        k1 = CLP.queue_kill(alice, "proj-a", "colab:alice", "jg", requeue=True, t=now + 5, dispatch_fn=lambda h, o, p: {"ok": True, "data": {"stage": "accepted"}})
        g1 = CLP.get_pool_host_view("colab:alice", who=alice, t=now + 6)["warm_cards"][0]["reset_gen"]
        k2 = CLP.queue_kill(alice, "proj-a", "colab:alice", "jg", requeue=False, t=now + 7, dispatch_fn=lambda h, o, p: {"ok": True, "data": {"stage": "accepted"}})
        self.assertEqual((CLP.get_pool_host_view("colab:alice", who=alice, t=now + 8)["warm_cards"][0]["reset_gen"], k1.get("stop_op_id")), (g1, k2.get("stop_op_id")))
        CLP.record_attempt_finish(tk["warm_lease_starts"][0]["attempt_id"], status="killed", rc=143, t=now + 9)
        row_rq = CLP.queue_ls(alice, "proj-a", pool_id="colab:alice")[0]["rows"][0]
        self.assertEqual((row_rq["raw_status"], row_rq.get("kill_stage"), row_rq.get("stop_op_id")), ("queued", "accepted", k1.get("stop_op_id")))
        CLP.save_provider_state("alice", {"rate": 5.0, "updated": now + 50}, t=now + 50)
        with DB.colab_write_tx("验证 v5 索引幂等补建与暂估保留") as conn:
            self.assertGreater(CLP._reserved_cu_in_conn(conn, "colab:alice", now + 51), 0.0)
            conn.execute("DROP INDEX IF EXISTS idx_colab_cu_ledger_attempt")
            DB._upgrade_schema(conn)
            idx_ok = conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_colab_cu_ledger_attempt'").fetchone()
        self.assertIsNotNone(idx_ok)

    def test_pr1180_p1_1_and_2_drain_window_and_drive_attempt_id(self):
        from labmon import colab_drive_sync as CDS
        # P1 #2：真实 write_sync_state(..., attempt_id=...) -> _read_drive_sync_state() / _wait_drive_sync_converged(..., strict_aid=True)
        with tempfile.TemporaryDirectory() as td:
            wh = Path(td) / "labmon"
            wh.mkdir()
            (wh / "labmon_worker.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
            ckpt = Path(td) / "ckpt"
            ckpt.mkdir()
            CDS.write_sync_state(
                ckpt / ".sync_state.json", stage="ok", last_gen="g-real-1", committed_token="tok-1",
                run_id="inst-pr1", attempt_id="att-pr1", final_ok=True, final_token="tok-1", final_gen="g-real-1",
            )
            (ckpt / ".sync_token").write_text("tok-1\n", encoding="utf-8")
            ag = LA.EphemeralAgent(urls=["http://127.0.0.1:1"], project="proj-a", host_id="h-pr1", token="", agent_token="lma_pr1", instance_id="inst-pr1", worker_dir=td, worker_home=str(wh), leases_root=str(Path(td) / "leases"), ckpt_dir=str(ckpt), colab_pool="colab:alice", sync_wait=1.0, vram_check_fn=lambda: (True, ""))
            ds_read = ag._read_drive_sync_state()
            self.assertEqual(ds_read.get("attempt_id"), "att-pr1")
            self.assertEqual(EP._norm_drive_sync(ds_read).get("attempt_id"), "att-pr1")
            self.assertEqual(ag._wait_drive_sync_converged(expected_aid="att-pr1", strict_aid=True), (True, ""))
            # P1 #1：worker_tick_s=None（默认 10s）下，status.json 滞后 >2s（2.2s）后更新，drain 等待窗口足够覆盖绝不误判 reset_blocked
            ag._worker_running = lambda: True  # type: ignore[method-assign]
            Path(ag._host_dir()).mkdir(parents=True, exist_ok=True)
            st_p = Path(ag._host_dir()) / "status.json"
            ST.write_atomic(st_p, json.dumps({"running": [], "queues": []}))
            os.utime(st_p, (1000.0, 1000.0))
            ag.execute_op("pool_lease_start", {"instance_id": "inst-pr1", "lease_id": "l-d1", "attempt_id": "att-d1", "gen": 1, "project": "proj-a", "job_name": "jd1", "line": "jd1|echo 1", "sync_wait": True})
            ev_touch = threading.Event()
            def _delayed_touch():
                ev_touch.wait(2.2)
                ST.write_atomic(st_p, json.dumps({"running": [], "queues": [], "t": time.time(), "settled_through": time.monotonic()}))
            th = threading.Thread(target=_delayed_touch, daemon=True)
            th.start()
            try:
                rr = ag.execute_op("pool_lease_reset", {"instance_id": "inst-pr1", "lease_id": "l-d1", "attempt_id": "att-d1", "gen": 2, "sync_wait": True})
            finally:
                ev_touch.set()
                th.join(timeout=2.0)
                ag.stop()
                with ag._lease_cv:
                    ag._lease_cv.notify_all()
            self.assertEqual(rr["data"]["warm_state"], "warm_idle", rr)

    def test_pr1180_p1_3_stale_gen_reject_never_requeues_queued(self):
        now = 1796350000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        _register_online_pool_card("labmon-pool-alice-pr3", "inst-pr3", now=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["jp3|echo 3"], t=now)
        with DB.colab_read_conn() as conn:
            jp3_id = int(conn.execute("SELECT job_id FROM colab_jobs WHERE name = 'jp3'").fetchone()[0])
        with tempfile.TemporaryDirectory() as td3:
            wh3 = Path(td3) / "labmon"
            wh3.mkdir()
            (wh3 / "labmon_worker.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
            mono_v = [100.0]
            ag3 = LA.EphemeralAgent(urls=["http://127.0.0.1:1"], project="proj-a", host_id="labmon-pool-alice-pr3", token="", agent_token="lma_pr3", instance_id="inst-pr3", worker_dir=td3, worker_home=str(wh3), leases_root=str(Path(td3) / "leases"), colab_pool="colab:alice", mono_clock=lambda: mono_v[0], vram_check_fn=lambda: (True, ""))
            ag3._worker_running = lambda: True  # type: ignore[method-assign]
            Path(ag3._host_dir()).mkdir(parents=True, exist_ok=True)
            ST.write_atomic(Path(ag3._host_dir()) / "status.json", json.dumps({"running": [], "queues": []}))
            _settle_on_withdraw(ag3)
            try:
                sent_p: list[dict] = []
                def _lose_ack(_h, _op, p):
                    sent_p.append(dict(p))
                    ag3.execute_op("pool_lease_start", {**p, "task_deadline_s": 5.0, "sync_wait": True})
                    mono_v[0] = 110.0
                    ag3._check_pool_deadlines()
                    from tests.worker.helpers import wait_until
                    self.assertTrue(wait_until(lambda: ag3._warm_state == "warm_idle", 10.0))
                    raise LK.LinkError(504, "ack lost")
                r_lost = CLP.dispatch_pool_lease_start("colab:alice", "labmon-pool-alice-pr3", jp3_id, t=now, dispatch_fn=_lose_ack)
                self.assertTrue(r_lost.get("pending_reconcile"))
                res_re = CLP._dispatch_reserved_pool_lease_start(
                    "colab:alice", {"host_id": "labmon-pool-alice-pr3", "instance_id": "inst-pr3", "lease_id": r_lost["lease_id"], "attempt_id": r_lost["attempt_id"], "job_id": jp3_id, "project": "proj-a", "job_name": "jp3", "gen": r_lost["gen"], "payload": sent_p[0]}, now + 10,
                    dispatch_fn=lambda _h, op, p: ag3.execute_op(op, p),
                )
                self.assertTrue(res_re.get("reconcile_hold"))
                self.assertEqual(CLP.queue_ls(alice, "proj-a", pool_id="colab:alice")[0]["rows"][0]["raw_status"], "running")
                self.assertEqual(CLP.get_pool_host_view("colab:alice", who=alice, t=now + 11)["warm_cards"][0]["state"], "reconcile_hold")
                res_fin = CLP.on_ephemeral_agent_synced({"colab_pool": "colab:alice", "host_id": "labmon-pool-alice-pr3", "instance_id": "inst-pr3", "pool_lease": ag3._build_ephemeral_meta()["pool_lease"]}, t=now + 12)
                self.assertTrue(res_fin["pool_lease"].get("autonomous_timeout_reconciled"))
                self.assertEqual(CLP.get_pool_host_view("colab:alice", who=alice, t=now + 13)["warm_cards"][0]["state"], "warm_idle")
            finally:
                ag3.stop()
                with ag3._lease_cv:
                    ag3._lease_cv.notify_all()

    def test_pr1180_r2_p1_reset_drains_multi_batch_history_before_warm_idle_and_blocks_on_fail(self):
        now = 1796360000.0
        _, alice, bob, _, _ = _setup_pool_env(self, now=now)
        _register_online_pool_card("labmon-pool-alice-r2p1", "inst-r2p1", now=now)
        with tempfile.TemporaryDirectory() as td:
            wh = Path(td) / "labmon"
            wh.mkdir()
            (wh / "labmon_worker.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
            ag = LA.EphemeralAgent(urls=["http://127.0.0.1:1"], project="proj-a", host_id="labmon-pool-alice-r2p1", token="", agent_token="lma_r2p1", instance_id="inst-r2p1", worker_dir=td, worker_home=str(wh), leases_root=str(Path(td) / "leases"), colab_pool="colab:alice", vram_check_fn=lambda: (True, ""))
            ag._worker_running = lambda: True  # type: ignore[method-assign]
            hdir = Path(ag._host_dir())
            hdir.mkdir(parents=True, exist_ok=True)
            ST.write_atomic(hdir / "status.json", json.dumps({"running": [], "queues": []}))
            _settle_on_withdraw(ag)
            ag.execute_op("pool_lease_start", {"instance_id": "inst-r2p1", "lease_id": "l-p1", "attempt_id": "att-p1", "gen": 1, "project": "proj-a", "job_name": "jp1", "line": "jp1|echo 1", "sync_wait": True})
            # 写入 250 条旧项目事件（超过单批上限 200 条）
            ev_lines = [json.dumps({"t": now + i, "kind": "info", "project": "proj-a", "msg": f"ev-{i}"}) for i in range(250)]
            (hdir / "events.jsonl").write_text("\n".join(ev_lines) + "\n", encoding="utf-8")
            seen_states: list[tuple[str, int]] = []
            def _real_sync(body, st_arg, _pr, _deg):
                seen_states.append((ag._warm_state, len(body.get("events") or [])))
                resp, _, _ = AG.sync("labmon-pool-alice-r2p1", {**body, "status": st_arg}, instance_id="inst-r2p1", t=now + 300)
                resp_c = dict(resp)
                resp_c.pop("host_cfg", None)
                resp_c.pop("probe_spec", None)
                return 200, resp_c
            ag._send_sync = _real_sync  # type: ignore[method-assign]
            try:
                rr = ag.execute_op("pool_lease_reset", {"instance_id": "inst-r2p1", "lease_id": "l-p1", "attempt_id": "att-p1", "gen": 2, "sync_wait": True})
                self.assertEqual(rr["data"]["warm_state"], "warm_idle")
                self.assertGreaterEqual(len(seen_states), 2)
                self.assertTrue(all(st != "warm_idle" for st, _ in seen_states))
                self.assertEqual(sum(n for _, n in seen_states), 250)
                self.assertFalse(ag._has_pending_tail())
                # 换新项目 proj-b 后 sync_once 返回 200 且无旧项目 403 卡死
                EP.sync_pool_attempt_binding("labmon-pool-alice-r2p1", "inst-r2p1", job_id=2, attempt_id="att-p2", materialized_job="jp2", project="proj-b", lease_id="l-p2")
                ag.project = "proj-b"
                ok_new, code_new = ag.sync_once()
                self.assertEqual((ok_new, code_new), (True, 200))
                # 排空失败（持续 503）必须阻断复用进入 reset_blocked
                ag.execute_op("pool_lease_start", {"instance_id": "inst-r2p1", "lease_id": "l-p2", "attempt_id": "att-p2", "gen": 3, "project": "proj-b", "job_name": "jp2", "line": "jp2|echo 2", "sync_wait": True})
                with open(hdir / "events.jsonl", "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"t": now + 400, "kind": "info", "project": "proj-b", "msg": "stuck"}) + "\n")
                ag._send_sync = lambda *_a: (503, None)  # type: ignore[method-assign]
                rf = ag.execute_op("pool_lease_reset", {"instance_id": "inst-r2p1", "lease_id": "l-p2", "attempt_id": "att-p2", "gen": 4, "sync_wait": True})
                self.assertEqual(rf["data"]["warm_state"], "reset_blocked")
                self.assertIn("未排空", rf["data"]["reset_error"])
            finally:
                ag.stop()
                with ag._lease_cv:
                    ag._lease_cv.notify_all()

    def test_pr1180_r2_p2_partial_cu_settlement_keeps_tail_provisional_until_end_ts(self):
        now = 1796360000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        CLP.save_provider_state("alice", {"balance": 10.0, "rate": 5.0, "updated": now}, explicit_updated=True, t=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["ja|echo 1 # max_cu=6", "jb|echo 2 # max_cu=6"], t=now)
        a1 = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "ja", host_id="h-cu1", instance_id="i-cu1", cu_rate=5.0, t=now)
        CLP.record_attempt_finish(a1["attempt_id"], status="done", rc=0, t=now + 3600)
        # 1) 仅覆盖前半程（updated = now + 1800 < end_ts = now + 3600）的余额采样 7.5 CU（扣 2.5 CU）
        CLP.save_provider_state("alice", {"balance": 7.5, "rate": 5.0, "updated": now + 1800}, explicit_updated=True, t=now + 3700)
        with DB.colab_read_conn() as conn:
            am_mid = json.loads(conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (a1["attempt_id"],)).fetchone()[0])
            ok_mid, _, _ = CLP._reserve_cu_check_in_conn(conn, "colab:alice", 6.0, now + 3701)
            res_mid = CLP._reserved_cu_in_conn(conn, "colab:alice", now + 3701)
        self.assertTrue(am_mid.get("cu_estimated"), am_mid)
        self.assertAlmostEqual(float(am_mid.get("reconciled_cu") or 0.0), 2.5, places=3)
        self.assertAlmostEqual(float(am_mid.get("provisional_cu") or 0.0), 2.5, places=3)
        self.assertAlmostEqual(res_mid, 2.5, places=3)
        self.assertFalse(ok_mid, "尾段暂估 2.5 CU 未结清时，7.5 - 2.5 = 5.0 < 6.0 必须拒绝 6 CU 新单防超订")
        # 2) 补交覆盖过 end_ts 的最终余额采样 6.5 CU（再扣 1.0 CU，覆盖至 now + 3600）后才清零暂估并放行 6 CU 新单
        CLP.save_provider_state("alice", {"balance": 6.5, "rate": 5.0, "updated": now + 3600}, explicit_updated=True, t=now + 3800)
        with DB.colab_read_conn() as conn:
            am_fin = json.loads(conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (a1["attempt_id"],)).fetchone()[0])
            ok_fin, _, _ = CLP._reserve_cu_check_in_conn(conn, "colab:alice", 6.0, now + 3801)
            res_fin = CLP._reserved_cu_in_conn(conn, "colab:alice", now + 3801)
        self.assertFalse(am_fin.get("cu_estimated"), am_fin)
        self.assertAlmostEqual(float(am_fin.get("provisional_cu") or 0.0), 0.0, places=3)
        self.assertAlmostEqual(float(am_fin.get("reconciled_cu") or 0.0), 3.5, places=3)
        self.assertAlmostEqual(res_fin, 0.0, places=3)
        self.assertTrue(ok_fin)

    def test_pr1180_r2_audit_4_boundaries_tail_rate_zero_delta_oserror_and_budget(self):
        now = 1796370000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        # 1) P1：缺失 cu_rate 时「先部分到账再结束」与「先结束再部分到账」复用同一反推尾段函数，结果 100% 一致
        CLP.save_provider_state("alice", {"balance": 10.0, "updated": now}, explicit_updated=True, t=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["jp1|echo 1 # max_cu=6", "jp2|echo 2 # max_cu=6"], t=now)
        a_pre = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "jp1", host_id="h-pre", instance_id="i-pre", cu_rate=None, t=now)
        CLP.save_provider_state("alice", {"balance": 7.5, "updated": now + 1800}, explicit_updated=True, t=now + 1800)
        CLP.record_attempt_finish(a_pre["attempt_id"], status="done", rc=0, t=now + 3600)
        with DB.colab_read_conn() as conn:
            am_pre = json.loads(conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (a_pre["attempt_id"],)).fetchone()[0])
        self.assertTrue(am_pre.get("cu_estimated"))
        self.assertAlmostEqual(float(am_pre.get("reconciled_cu") or 0.0), 2.5, places=3)
        self.assertAlmostEqual(float(am_pre.get("provisional_cu") or 0.0), 2.5, places=3)
        # 2) P2：零差额有效余额推进（balance 仍为 7.5，updated >= end_ts）也清零尾段 provisional_cu 并置 cu_estimated=False
        CLP.save_provider_state("alice", {"balance": 7.5, "updated": now + 3600}, explicit_updated=True, t=now + 3610)
        with DB.colab_read_conn() as conn:
            am_zero = json.loads(conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (a_pre["attempt_id"],)).fetchone()[0])
        self.assertFalse(am_zero.get("cu_estimated"), am_zero)
        self.assertAlmostEqual(float(am_zero.get("provisional_cu") or 0.0), 0.0, places=3)
        # 3) P1：_has_pending_tail() 遇非 FileNotFoundError 的 OSError 保守返回 True（绝不吞错放行 warm_idle）
        with tempfile.TemporaryDirectory() as td:
            wh = Path(td) / "labmon"
            wh.mkdir()
            (wh / "labmon_worker.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
            ag = LA.EphemeralAgent(urls=["http://127.0.0.1:1"], project="proj-a", host_id="h-aud", token="", agent_token="lma_aud", instance_id="inst-aud", worker_dir=td, worker_home=str(wh), leases_root=str(Path(td) / "leases"), colab_pool="colab:alice", vram_check_fn=lambda: (True, ""))
            with mock.patch.object(LA.os.path, "getsize", side_effect=PermissionError("EACCES")):
                self.assertTrue(ag._has_pending_tail())
            # 4) P2：_flush_pending_tails 严格受 budget_s 约束，超出 deadline 才返回的 200 必须返回 False 阻断进入 warm_idle
            hdir = Path(ag._host_dir())
            hdir.mkdir(parents=True, exist_ok=True)
            (hdir / "events.jsonl").write_text(json.dumps({"t": now, "kind": "info", "project": "proj-a", "msg": "slow"}) + "\n", encoding="utf-8")
            slow_ev = threading.Event()
            def _slow_200(*_a):
                slow_ev.wait(0.25)
                return 200, {"ok": True}
            ag._send_sync = _slow_200  # type: ignore[method-assign]
            self.assertFalse(ag._flush_pending_tails(budget_s=0.1, include_log=False))
            slow_ev.set()

    def test_pr1180_r3_p1_budget_stop_confirmed_preserves_cu_reconcile_meta(self):
        now = 1796380000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        CLP.save_provider_state("alice", {"balance": 10.0, "rate": 11.77, "updated": now}, explicit_updated=True, t=now)
        _register_online_pool_card("labmon-pool-alice-r3lu", "inst-r3lu", accel="A100", now=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["jb1|echo 1 # max_cu=6", "jb2|echo 2 # max_cu=6"], t=now)
        with DB.colab_read_conn() as conn:
            jids = {str(r[0]): int(r[1]) for r in conn.execute("SELECT name, job_id FROM colab_jobs").fetchall()}
        r1 = CLP.dispatch_pool_lease_start(
            "colab:alice", "labmon-pool-alice-r3lu", jids["jb1"], t=now,
            dispatch_fn=lambda h, o, p: {"ok": True, "rc": 0, "data": {"stage": "running", "warm_state": "busy"}},
        )
        # 模拟实例在线心跳续期至预算止损前夕（实测速率 11.77 CU/h，运行 1850s 约消耗 6.05 CU 触发 max_cu=6 止损）
        ep_rec = json.loads(EP._file("labmon-pool-alice-r3lu").read_text(encoding="utf-8"))
        ep_rec["last_seen"] = now + 1845
        EP.save_json(EP._file("labmon-pool-alice-r3lu"), ep_rec)
        EP.save_json(AG._state_file("labmon-pool-alice-r3lu"), {"last_sync": now + 1845, "meta": {"os": "linux"}})
        reset_payloads: list[dict] = []
        def _accept_reset(hid, op, payload):
            reset_payloads.append(dict(payload))
            return {"ok": True, "data": {"stage": "accepted"}}
        wd = CLP.check_cu_budgets("colab:alice", t=now + 1850, dispatch_fn=_accept_reset)
        self.assertEqual([s["attempt_id"] for s in wd["stopped"]], [r1["attempt_id"]])
        self.assertEqual(len(reset_payloads), 1)
        rp = reset_payloads[0]
        # Agent 上报 cleaned 收敛：必须同时保留 _record_attempt_finish_in_tx 写入的 provisional_cu/cu_estimated 与 budget_stop_confirmed
        CLP.on_ephemeral_agent_synced({
            "colab_pool": "colab:alice",
            "host_id": "labmon-pool-alice-r3lu",
            "instance_id": "inst-r3lu",
            "pool_lease": {
                "warm_state": "warm_idle", "stage": "cleaned",
                "lease_id": rp["lease_id"], "attempt_id": rp["attempt_id"], "lease_gen": rp["gen"],
            },
        }, t=now + 1855)
        with DB.colab_read_conn() as conn:
            row = conn.execute("SELECT status, meta_json FROM colab_attempts WHERE attempt_id = ?", (r1["attempt_id"],)).fetchone()
            am = json.loads(row[1])
            ok_next, _, _ = CLP._reserve_cu_check_in_conn(conn, "colab:alice", 6.0, now + 1860)
            reserved = CLP._reserved_cu_in_conn(conn, "colab:alice", now + 1860)
        self.assertEqual(row[0], "killed")
        self.assertTrue(am.get("budget_stop_confirmed"), am)
        self.assertTrue(am.get("cu_estimated"), am)
        self.assertGreater(float(am.get("provisional_cu") or 0.0), 5.5)
        self.assertAlmostEqual(reserved, float(am["provisional_cu"]), places=3)
        self.assertFalse(ok_next, "预算止损收尾后未结清暂估 CU 必须保留，10.0 - ~6.06 < 6.0 应拒绝第二单防超订")

    def test_max_cu_warn_80_no_early_stop_95_and_skip_warn_on_direct_100(self):
        from unittest import mock
        from labmon import i18n as _i18n
        now = 1796390000.0
        _, alice, _, _, _ = _setup_pool_env(self, now=now)
        CLP.update_pool_config("colab:alice", {"max_concurrent": 2}, who=alice, t=now)
        CLP.queue_new(alice, "proj-a", "colab:alice", "jobs.txt", t=now)
        CLP.queue_add(alice, "proj-a", "colab:alice", "jobs.txt", ["jw|echo 1 # max_cu=6", "jd|echo 2 # max_cu=6"], t=now)
        CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "jw", host_id="hw-1", instance_id="iw-1", cu_rate=12.0, t=now)
        notices = []
        with mock.patch("labmon.service.notify", side_effect=lambda msgs, **kw: notices.append((msgs, kw))):
            # 24m = 4.8 CU (80%)：发一次双语预警，不改 running
            wd80 = CLP.check_cu_budgets("colab:alice", t=now + 24.0 * 60)
            self.assertEqual((wd80["stopped"], len(wd80["warned"]), len(notices)), ([], 1, 1))
            self.assertEqual((notices[0][1]["to"], notices[0][1]["cat"]), ([alice.name], "project_alert"))
            msg = notices[0][0][0]
            self.assertIsInstance(msg, _i18n.Notice)
            self.assertIn("80%", msg.render("en"))
            self.assertIn("100%", msg.render("zh-CN"))
            # 28.5m = 5.7 CU (95%)：不早停也不重复预警
            wd95 = CLP.check_cu_budgets("colab:alice", t=now + 28.5 * 60)
            self.assertEqual((wd95["stopped"], wd95["warned"], len(notices)), ([], [], 1))
            # 30m = 6.0 CU (100%)：停单且不补发预警
            wd100 = CLP.check_cu_budgets("colab:alice", t=now + 30.0 * 60, dispatch_fn=lambda *_: {"ok": True, "data": {"stage": "cleaned"}})
            self.assertEqual((len(wd100["stopped"]), wd100["warned"], len(notices)), (1, [], 1))
            # 新单直接跳到 105%：直接止损，绝不补发 80% 预警
            jd_att = CLP.record_attempt_start("colab:alice", "proj-a", "jobs.txt", "jd", host_id="hw-2", instance_id="iw-2", cu_rate=12.0, t=now + 31.0 * 60)
            wd_jump = CLP.check_cu_budgets("colab:alice", t=now + 62.5 * 60, dispatch_fn=lambda *_: {"ok": True, "data": {"stage": "cleaned"}})
            self.assertIn(jd_att["attempt_id"], [s["attempt_id"] for s in wd_jump["stopped"]])
            self.assertEqual((wd_jump["warned"], len(notices)), ([], 1))
            with DB.colab_read_conn() as conn:
                jd_meta = json.loads(conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (jd_att["attempt_id"],)).fetchone()[0])
            self.assertFalse(jd_meta.get("budget_warn_sent"))


if __name__ == "__main__":
    unittest.main()
