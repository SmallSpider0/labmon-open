"""Issue #889 PR2：单容器多卡模型并行运行时、空卡免爬坡、按任务卡集判活、vram_card_peak 与 4+2+1 异构混池测试。"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fixtures import T0, isolated, usage_row  # noqa: E402
from tests.sizes import LargeTest, MediumTest, SmallTest  # noqa: E402
from worker.helpers import UnitBase, wait_until  # noqa: E402

from labmon import caps as CAPS  # noqa: E402
from labmon import collect as CL  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import fleet as FL  # noqa: E402
from labmon import overview as OV, worker_history as WH  # noqa: E402
from labmon import probe as PR  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import workerctl as WCTL  # noqa: E402
from labmon.worker import pure as WP  # noqa: E402
from labmon.state import write_atomic  # noqa: E402


class _FourGpuBase(UnitBase):
    """P0 项 1–4、正文 P1（空卡免爬坡/CFS 回退）与 P1/P2 运行时特性回归测试。"""

    def _set_4gpu(self, total=40960.0, free=40960.0):
        self.w.info = {
            "gpus": [
                {"i": i, "uuid": "GPU-c%d" % i, "name": "A100", "total": float(total), "free": float(free)}
                for i in range(4)
            ],
            "mem": {"limit": 256.0, "used": 8.0, "anon": 4.0},
            "cpu_quota": 32.0,
            "cpu_quota_src": "cfs",
            "disk": [{"path": str(self.hosts.d), "free": 200.0, "total": 500.0}],
        }


class MultiGpuRuntimeCoreTest(_FourGpuBase, MediumTest):
    def test_gpu_indices_from_smi(self):
        # 故意倒序且不连续，验证使用采样序号而非列表下标或逻辑卡号。
        rows = [[str(i), "GPU-%d" % i, "A100", "40000", "0", "40000", "0", "Disabled"] for i in (2, 0)]
        with mock.patch.dict(os.environ), mock.patch.object(self.m, "smi", return_value=(rows, True)):
            os.environ.pop("LABMON_GPUS", None)
            self.w.info["gpus"] = self.m.gpu_table()
        for n, excl, uuids, indices in [(1, "gpu", "GPU-0", "0"), (2, "host", "GPU-0,GPU-2", "0,2")]:
            req = self.req(ngpu=n, excl=excl, vram=1)
            cards = self.w.place(req, self.w.snapshot({}), launch=lambda r, cards: cards)
            self.assertIsInstance(cards, list)
            env = self.m.accel_env({"LABMON_GPU_INDICES": "9"}, cards)
            self.assertEqual((env["CUDA_VISIBLE_DEVICES"], env["LABMON_GPU_INDICES"]), (uuids, indices))

    def test_mig_parent_and_legacy_smi(self):
        row = "2, GPU-a, A100, 40000, 0, 40000, 0"
        enabled = subprocess.CompletedProcess([], 0, row + ", Enabled", "")
        legacy = subprocess.CompletedProcess([], 1, 'Field "mig.mode.current" is not a valid field to query.', "")
        with mock.patch.dict(os.environ), mock.patch.object(self.m.osutil, "find_nvidia_smi", return_value="nvidia-smi"), \
                mock.patch.object(self.m.osutil, "run_bounded", side_effect=[enabled, legacy, subprocess.CompletedProcess([], 0, row, "")]) as run:
            os.environ.pop("LABMON_GPUS", None)
            for expected in ("", "2"):
                self.w.info["gpus"] = self.m.gpu_table()
                cards = self.w.snapshot({})["cards"]
                env = self.m.accel_env({}, cards)
                self.assertEqual((env["CUDA_VISIBLE_DEVICES"], env["LABMON_GPU_INDICES"]), ("GPU-a", expected))
            self.assertIn("mig.mode.current", run.call_args_list[0].args[0][1])
            self.assertNotIn("mig.mode.current", run.call_args.args[0][1])

    def test_gpu_indices_clear(self):
        gpu = {"i": 2, "uuid": "GPU-a"}
        for cards in ([], ["GPU-a"], [{"i": 0, "uuid": "mps-0", "backend": "mps"}],
                      [{"i": 0, "uuid": "MIG-GPU-a/1/0"}], [gpu, {"i": 1, "uuid": "MIG-b"}],
                      [gpu, {"uuid": "GPU-b"}], [dict(gpu, i=-1)], [dict(gpu, backend="metal")]):
            with self.subTest(cards=cards):
                env = self.m.accel_env({"LABMON_GPU_INDICES": "9"}, cards)
                self.assertEqual(env["LABMON_GPU_INDICES"], "")

    def test_gpu_indices_survive_dotenv(self):
        self._set_4gpu()
        ef = self.d / "q.env"
        ef.write_text("labmon_gpu_indices=9\n", encoding="utf-8")
        osutil = self.m.osutil
        with mock.patch.object(osutil, "is_windows", return_value=True), mock.patch.object(osutil, "win_shell_kind", return_value="cmd"):
            for cards, expected in (([], ""), (self.w.info["gpus"][::2], "0,2")):
                env = self.m.accel_env({}, cards)
                _, child, _ = osutil.build_job_command("j", "train", str(ef), str(self.d / "j.rc"), env=env)
                self.assertEqual(child["LABMON_GPU_INDICES"], expected)

    def test_slot_gpu_indices(self):
        # 固定时钟让真实 grant 与申请方共用同一个交换文件，仅拦下进程替换和端口分配。
        self._set_4gpu()
        req = self.req(ngpu=2, vram=1)
        req["id"] = "%d-%d" % (os.getpid(), self.hosts.now())
        Path(self.m.SLOTS).mkdir(exist_ok=True)
        with mock.patch.object(self.w, "_alloc_master_port", return_value=30001):
            self.w.grant(req, self.w.info["gpus"][::2])
        with mock.patch.dict(os.environ, LABMON_GPU_INDICES="9"), mock.patch.object(signal, "signal"), \
                mock.patch.object(self.m.osutil, "is_windows", return_value=False), \
                mock.patch.object(os, "execvp", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.m.slot_main(["--host", "t", "--project", "p", "--name", "u", "--gpus", "2", "--", "train"])
            self.assertEqual(os.environ["CUDA_VISIBLE_DEVICES"], "GPU-c0,GPU-c2")
            self.assertEqual(os.environ["LABMON_GPU_INDICES"], "0,2")

    def test_p0_1_keepalive_bubble_never_starts_on_assigned_cards(self):
        """项 1 必测：gpus=4 运行中超过 2*KA_CHECK_S 仅 GPU 0 有 compute-app 时，GPU 1–3 绝不起保活；且 ext/整机 excl_hold 均硬排除。"""
        self._set_4gpu()
        ka_calls = []

        def fake_ka(act, gpus=None):
            ka_calls.append((act, list(gpus) if gpus is not None else None))
            return mock.Mock(returncode=0, stdout="", stderr="")

        self.w.ka = fake_ka
        self.w.ka_groups_by_gpu = lambda: {}
        self.w.ka_others = lambda: []
        t0 = self.hosts.now()
        self.w.running["q4|mp_job"] = {
            "key": "q4|mp_job", "kind": "queue", "name": "mp_job", "project": "pa",
            "ngpu": 4, "excl": "gpu", "t0": t0,
            "gpus": ["GPU-c0", "GPU-c1", "GPU-c2", "GPU-c3"],
            "use": {}, "pid": 4321,
        }
        # 仅 GPU-c0 有 compute-app，模拟大模型加载气泡期 GPU 1-3 长期无进程（超过 2 * KA_CHECK_S）
        with mock.patch.object(self.m, "gpu_procs", lambda with_ok=False: ([(9000, 12000.0, "GPU-c0")], True) if with_ok else [(9000, 12000.0, "GPU-c0")]), \
                mock.patch.object(self.m, "query_gpus", lambda **kw: list(self.w.info["gpus"])):
            for step in range(4):
                self.w.gpu_state([], now=t0 + step * (self.m.KA_CHECK_S + 5))
        starts = [c for c in ka_calls if c[0] == "start"]
        self.assertEqual(starts, [], f"加载气泡期绝不可向已分配卡 1-3 起保活：{ka_calls}")

        # 额外校验：ext 占卡（真实上游 dict 形状）与整机 excl_hold=["*"] 均被硬排除
        self.w.running.clear()
        self.w.ext = {"ext1": {"name": "legacy_job", "gpus": ["GPU-c0", "GPU-c1"]}}
        self.w.excl_hold = {"k_host": {"cards": ["*"], "until": t0 + 600}}
        with mock.patch.object(self.m, "gpu_procs", lambda with_ok=False: ([], True) if with_ok else []), \
                mock.patch.object(self.m, "query_gpus", lambda **kw: list(self.w.info["gpus"])):
            for step in range(3):
                self.w.gpu_state([], now=t0 + 200 + step * (self.m.KA_CHECK_S + 5))
        self.assertEqual([c for c in ka_calls if c[0] == "start"], [])

    def test_p0_1_fleet_record_resets_idle_cards_on_newly_busy_card(self):
        """项 1 组内多卡防气泡误启：原先 4 卡全闲 50 分钟，第 50 分钟卡 0 刚起新实验，卡 1-3 计时重置，第 60 分钟绝不触发开保活。"""
        cfg = {
            "interval": 600, "lease_days": 7, "private_pools": [], "keepalive": ["keep_alive"],
            "keepalive_cmd": "bash /x/ka.sh", "guard_idle_min": 60, "guard_watch_min": 5,
            "share": {"vram": 0.3, "util": 30, "cpu": 0.3, "mem": 0.3}, "rules": [], "servers": [],
        }
        s = {"id": "s4", "holder": "AA", "ssh": "root@x", "port": 22, "pool": "pub", "guard": True}

        def mk_probe(apps_lines, ps_lines, u0=0):
            return (
                "@@ info\nclock 1700000000\nbtime 1699900000\ntck 100\np1 1000\nnproc 32\n"
                "memlim 137438953472\nmemuse 8589934592\ninact 1073741824\nactf 1073741824\n"
                f"@@ gpu\n0, GPU-m0, A100, {8000 if u0 else 0}, 40960, {u0}\n"
                "1, GPU-m1, A100, 0, 40960, 0\n2, GPU-m2, A100, 0, 40960, 0\n3, GPU-m3, A100, 0, 40960, 0\n"
                f"@@ util\n0, {u0}\n0, {u0}\n1, 0\n1, 0\n2, 0\n2, 0\n3, 0\n3, 0\n"
                "@@ cpu\n0 0 100 1000\n"
                f"@@ apps\n{apps_lines}\n@@ map\n@@ ps\n{ps_lines}\n@@ pss\n@@ ka_groups\n@@ guard\n"
            )

        st = {}
        # T0..T0+3000 (50 分钟) 4 卡全空
        for step in range(6):
            FL.record(s, mk_probe("", ""), None, cfg, st, T0 + step * 600)
        # T0+3300（第 55 分钟）卡 0 刚起新任务（模拟模型并行刚加载到卡 0）
        FL.record(s, mk_probe("10, 8000, GPU-m0", "10 1 10 00:00:10 100 1024 python mp.py", u0=50), None, cfg, st, T0 + 3300)
        # T0+3600（距最初已满 60 分钟，但距新任务仅 5 分钟）：卡 1-3 计时已重置，绝不触发 start
        FL.record(s, mk_probe("10, 8000, GPU-m0", "10 1 10 00:05:10 100 1024 python mp.py", u0=50), None, cfg, st, T0 + 3600)
        gs = FL.guard_state(s, st, cfg, T0 + 3600)
        self.assertNotEqual(gs.get("act"), "start", gs)

    def test_p0_2_multi_gpu_default_exclusive_and_explicit_opt_out_and_vram_release(self):
        """项 2：gpus>=2 默认等效 exclusive=gpu 防单卡拼入并走 excl_hold；exclusive=none 放开拼卡；vram_release 排除多卡。"""
        h2 = self.m.hints("python mp.py   # gpus=2 vram=10 est_min=30")
        h4 = self.m.hints("python mp.py   # gpus=4 vram=10 est_min=30")
        h2_share = self.m.hints("python mp.py   # gpus=2 vram=10 exclusive=none est_min=30")
        h1 = self.m.hints("python s.py   # gpus=1 vram=10")
        self.assertEqual((h2["excl"], h4["excl"], h2_share["excl"], h2_share["share_gpu"], h1["excl"]),
                         ("gpu", "gpu", None, True, None))

        # 2 卡机，卡 0 正在跑单卡小任务 r1（占 10G），卡 1 空着：
        # 1) 默认 gpus=2（未写 exclusive=）自动走 excl_hold 预约排空，且绝不把单卡 s_new 拼到卡 0/1 上
        now = self.hosts.now()
        S = {
            "cards": [
                {"i": 0, "uuid": "GPU-a", "total": 40960.0, "free": 30720.0, "keep": 0.0, "other": 0.0, "ka": False},
                {"i": 1, "uuid": "GPU-b", "total": 40960.0, "free": 40960.0, "keep": 0.0, "other": 0.0, "ka": False},
            ],
            "limit": 128.0, "room": 120.0, "margin": 8.0, "cpu_cap": 16, "cpu_room": 16.0,
            "jobs": [{
                "key": "r1", "lane": "r1", "name": "r1", "project": "pb", "t0": now - 60, "t1": now + 1800,
                "gpus": ["GPU-a"], "vram": {"GPU-a": 10240.0}, "ram": 4.0, "cpu": 2.0,
                "excl": None, "tag": None, "hold": False, "ngpu": 1, "use": {}, "cards": 0.25,
            }],
            "ext": [], "gp": [], "cpu": None, "holds": {}, "tags": {}, "owner": set(),
            "who": "other", "kept": False, "cut": None, "brief": False, "gholds": {}, "gangs": {}, "gfirst": {},
        }
        x_def = {"key": "k2", "lane": "k2", "name": "mp2", "project": "pa", "ngpu": 2, "vram": 10.0, "src": "提示值",
                 "ram": 4.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值", "excl": None, "tag": None,
                 "dur": 60.0, "hold": False, "deps": [], "deps_any": [], "allowed": None, "cards": 2.0, "gang": None}
        cs_def, why_def, res_def = self.m.place(x_def, S, now)
        self.assertIsNone(cs_def)
        self.assertTrue(res_def)
        self.assertIn("k2", S["holds"], "默认 gpus=2 必须走 excl_hold 预约排空")
        self.assertIn("独占", why_def)

        # 2) 显式 share_gpu=True (exclusive=none) 放开拼卡：两张卡显存均够 → 直接放行拼卡
        S2 = dict(S, holds={})
        x_open = dict(x_def, key="k2_open", share_gpu=True)
        cs_open, why_open, _ = self.m.place(x_open, S2, now)
        self.assertIsNotNone(cs_open, why_open)
        self.assertEqual([c["i"] for c in cs_open], [0, 1])

        # 3) vram_release：即使多卡任务显式放开了独占（excl=None），也不得误释放显存
        self.w.hist = [
            usage_row("mp_s%d" % i, "pa", now - 3600 * (i + 1), now - 3600 * i, rc="0", gpus=["GPU-a", "GPU-b"], v_back=0)
            for i in range(4)
        ]
        self.w.hist_v += 1
        self.w.gp_ok = True
        self.w.running["k_mp"] = {
            "key": "k_mp", "kind": "queue", "name": "mp_s9", "project": "pa",
            "gpus": ["GPU-a", "GPU-b"], "excl": None, "use": {"v_off": now - 600, "v_back": 0},
        }
        self.w.vram_release(now)
        self.assertIsNone(self.w.running["k_mp"].get("vrel"))

    def test_p0_3_gpu_now_single_process_multi_gpu_key_and_intruders(self):
        """项 3：单进程占 4 卡（HF device_map='auto'）时 gpu_now() 按 (hpid, uuid) 保留全部 4 卡 uuid，exclusive=gpu 准入 intruders 识别全 4 卡。"""
        self.w.gp = [
            {"hpid": 7777, "pid": 77, "mb": 10000.0 + i * 500, "uuid": "GPU-c%d" % i, "comm": "python", "owner": "other", "job": None, "ka": False, "_j": None}
            for i in range(4)
        ]
        live = [(7777, 10200.0 + i * 500, "GPU-c%d" % i) for i in range(4)]
        with mock.patch.object(self.m, "gpu_procs", lambda with_ok: (live, True)):
            got = self.w.gpu_now()
        self.assertEqual(len(got), 4)
        self.assertEqual([g["uuid"] for g in got], ["GPU-c0", "GPU-c1", "GPU-c2", "GPU-c3"])
        # 对每一张卡调用 intruders("gpu", [uu], ...) 都必须精确识别外部进程（旧代码前 3 张全失明）
        for i in range(4):
            ours, theirs = self.m.intruders("gpu", ["GPU-c%d" % i], [], got, None)
            self.assertEqual(ours, [])
            self.assertTrue(theirs, f"GPU-c{i} 应识别到单进程多卡外来占用")

        # 己方运行中多卡任务在 sample 之后刚把显存分配到 GPU-c1：继承己方归属并保留新 uuid
        j_own = {"name": "own_mp", "gpus": ["GPU-c0", "GPU-c1"]}
        self.w.gp = [{"hpid": 8888, "pid": 88, "mb": 8000.0, "uuid": "GPU-c0", "comm": "python", "owner": "job", "job": "own_mp", "_j": j_own}]
        with mock.patch.object(self.m, "gpu_procs", lambda with_ok: ([(8888, 8100.0, "GPU-c0"), (8888, 6000.0, "GPU-c1")], True)):
            got2 = self.w.gpu_now()
        self.assertEqual([(g["uuid"], g["owner"], g["job"], g["mb"]) for g in got2],
                         [("GPU-c0", "job", "own_mp", 8100.0), ("GPU-c1", "job", "own_mp", 6000.0)])

    def test_p0_1261_gpu_now_unknown_proc_ka_and_excl_gpu_intruders(self):
        """#1261：gpu_now() 新冒出陌生进程补齐 ka=False；4 卡独占 _place_pick_excl_gpu -> intruders -> gp_label 全链路及缺 ka 旧条目零异常。"""
        self._set_4gpu()
        now = self.hosts.now()
        self.w.gp = []
        with mock.patch.object(self.m, "gpu_procs", lambda with_ok: ([(9876, 4096.0, "GPU-c0")], True)):
            got = self.w.gpu_now()
        self.assertEqual(len(got), 1)
        self.assertIs(got[0]["ka"], False)
        self.assertEqual(got[0]["owner"], "other")
        gpus = [(i, "GPU-c%d" % i, 36000.0) for i in range(4)]
        S = self.w.snapshot({"tags": {}}, gpus=gpus, gp=got, now=now)
        x = {"key": "k4", "lane": "k4", "name": "excl4", "project": "pa", "ngpu": 4, "vram": 8.0, "src": "提示值",
             "ram": 4.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值", "excl": "gpu", "tag": None,
             "dur": 10.0, "hold": False, "deps": [], "deps_any": [], "allowed": None, "cards": 4.0, "gang": None}
        cards, why, bar = self.m.place(x, S, now)
        self.assertIsNone(cards)
        self.assertFalse(bar)
        self.assertIn("PID 9876（labmon 之外）", why)
        partial = {"hpid": 4321, "uuid": "GPU-c1", "owner": "other"}
        self.assertEqual(self.m.gp_label(partial), "PID 4321（labmon 之外）")
        self.assertEqual(self.m.intruders("gpu", ["GPU-c1"], [], [partial], None), ([], ["PID 4321（labmon 之外）"]))

    def test_p0_1261_load_prev_resumes_wait_since_and_holds_after_240s(self):
        """#1261：停机 240s（>180s 且 <1800s）同容器重启延续 prev_since/pool_holds/excl_hold，不延续 held/dep/短时 dep_miss；超时或换容器清零。"""
        now = self.hosts.now()
        st_path = Path(self.w.p.status)
        st_path.parent.mkdir(parents=True, exist_ok=True)
        base_st = {
            "t": now - 240, "boot_id": "boot-a",
            "info": {"gpus": [{"i": 0, "uuid": "GPU-c0"}], "started": now - 7200},
            "dep_miss": [["pa", "m1", now - 250]],
            "pool_holds": [["/data/p/q.txt", "q_wait"]],
            "room": {"holds": {"k_ex": {"cards": ["GPU-c0", "GPU-c1"], "until": round(now + 600)}}},
            "waiting": [
                {"kind": "queue", "root": "/r", "queue": "jobs/q.txt", "name": "q_wait", "since": now - 2400},
                {"kind": "queue", "root": "/r", "queue": "jobs/q.txt", "name": "q_held", "since": now - 2400, "held": "pause"},
                {"kind": "queue", "root": "/r", "queue": "jobs/q.txt", "name": "q_dep", "since": now - 2400, "dep": "wait"},
            ],
        }
        write_atomic(st_path, json.dumps(base_st))
        with mock.patch.object(self.m.common, "boot_id", lambda: "boot-a"), \
                mock.patch.object(self.m.common, "started_at", lambda pid: now - 7200):
            w1 = self.m.Worker("t")
        self.assertEqual(w1.prev_since, {("/r", "jobs/q.txt", "q_wait"): now - 2400})
        self.assertEqual(w1.pool_holds, [["/data/p/q.txt", "q_wait"]])
        self.assertEqual(w1.excl_hold, {"k_ex": {"cards": ["GPU-c0", "GPU-c1"], "until": round(now + 600)}})
        self.assertEqual(w1.dep_miss, {})
        # 容器重建（同 boot_id 但 PID 1 started 跳变）不沿用
        with mock.patch.object(self.m.common, "boot_id", lambda: "boot-a"), \
                mock.patch.object(self.m.common, "started_at", lambda pid: now - 10):
            w2 = self.m.Worker("t")
        self.assertEqual((w2.prev_since, w2.pool_holds, w2.excl_hold), ({}, [], {}))
        # 宿主机重启（boot_id 变化）不沿用
        with mock.patch.object(self.m.common, "boot_id", lambda: "boot-b"), \
                mock.patch.object(self.m.common, "started_at", lambda pid: now - 7200):
            w3 = self.m.Worker("t")
        self.assertEqual((w3.prev_since, w3.pool_holds, w3.excl_hold), ({}, [], {}))
        # 停机超过 1800s 不沿用
        write_atomic(st_path, json.dumps(dict(base_st, t=now - 1900)))
        with mock.patch.object(self.m.common, "boot_id", lambda: "boot-a"), \
                mock.patch.object(self.m.common, "started_at", lambda pid: now - 7200):
            w4 = self.m.Worker("t")
        self.assertEqual((w4.prev_since, w4.pool_holds, w4.excl_hold), ({}, [], {}))

    def test_p1_par_gate_empty_cards_skip_ramp_and_cfs_throttle_isolation(self):
        """正文 P1：4 空卡 par=4 同轮免 60s 爬坡直接铺满；第 5 行拼卡恢复爬坡；其他车道 CFS throttle 不连坐锁死纯空卡。"""
        self._set_4gpu()
        q = dict(self.hosts.queues({"g": ["# labmon: par=5"] + ["g%d|x   # vram=10" % i for i in range(1, 6)]}, "pa")[0], par=5)
        now = self.hosts.now()
        self.w.par_t[q["key"]] = now  # 刚加过一行
        self.w.running["k|g1"] = {"key": "k|g1", "kind": "queue", "q": q, "project": "pa", "name": "g1", "t0": now, "gpus": ["GPU-c0"], "pid": 1}
        r2 = self.m.queue_req(q, self.m.job_of("g2", "x   # vram=10"))
        # 卡 1/2/3 纯空 → 直接免 PAR_STEP_S 爬坡放行到纯空卡 [1, 2, 3]
        self.assertEqual(self.w.par_gate(r2, now), ([1, 2, 3], None))

        # 其他项目卡 0 超核触发 CFS throttle，但本清单未超核且卡 1-3 纯空 → 不连坐锁死纯空卡
        th_other = {"since": now - 120, "for": 120, "thr": 40.0, "alert": False, "over": [{"project": "pb", "name": "other_cpu", "cores": 12.0, "give": 4}]}
        with mock.patch.object(self.w, "throttle", lambda t: th_other), \
                mock.patch.object(self.w, "local_cards", lambda now=None: (None, "容器在限流：先减线程，不在这台多开车道")):
            self.assertEqual(self.w.par_gate(r2, now), ([1, 2, 3], None))
            # 若正是本清单 g1 自己超核触发限流 → 仍拦截本清单加行防自我放大
            th_self = dict(th_other, over=[{"project": "pa", "name": "g1", "cores": 12.0, "give": 4}])
            with mock.patch.object(self.w, "throttle", lambda t: th_self):
                self.assertIn("限流", self.w.par_gate(r2, now)[1])

        # 4 张卡全部忙满后，第 5 行（拼卡）必须回归 PAR_STEP_S=60s 爬坡保护
        for idx, nm in enumerate(("g2", "g3", "g4"), start=1):
            self.w.running["k|" + nm] = {"key": "k|" + nm, "kind": "queue", "q": q, "project": "pa", "name": nm, "t0": now, "gpus": ["GPU-c%d" % idx], "pid": idx + 1}
        r5 = self.m.queue_req(q, self.m.job_of("g5", "x   # vram=10"))
        self.assertIn("刚加过一行", self.w.par_gate(r5, now)[1])

    def test_p1_6_multiprocess_ram_and_cuda_oom_attribution(self):
        """项 6：torchrun 子 rank RAM OOM 致主进程 rc='1' 正确归因 ram；多 rank 刷屏超 40 行仍精准归因 CUDA OOM。"""
        q, = self.hosts.queues({"o": ["m1|true"]}, "pa")
        os.makedirs(q["logs"], exist_ok=True)
        lg = Path(q["logs"]) / "m1.log"
        j = {"kind": "queue", "q": q, "name": "m1", "oom0": 2, "fc0": 0}

        # 1) RAM OOM: oom_kill 涨到 3、主进程 rc="1"、日志有 torchrun ChildFailedError / SIGKILL
        lg.write_text("===== 2026-12-08 12:00:00 labmon 开始（GPU 0,1）=====\n"
                      "torch.distributed.elastic.multiprocessing.errors.ChildFailedError:\n"
                      "rank 1 failed (exitcode: -9, SIGKILL)\n", encoding="utf-8")
        with mock.patch.object(self.m, "oom_kills", lambda: 3), mock.patch.object(self.m, "cg", lambda *a: None):
            self.assertEqual(self.m.oom_of(j, "1"), "ram")

        # 同机无关任务普通 ValueError 以 rc="1" 退出、日志无 SIGKILL 特征 → 不误判 ram
        lg.write_text("===== 2026-12-08 12:01:00 labmon 开始（GPU 0,1）=====\nValueError: bad config\n", encoding="utf-8")
        with mock.patch.object(self.m, "oom_kills", lambda: 3), mock.patch.object(self.m, "cg", lambda *a: None):
            self.assertIsNone(self.m.oom_of(j, "1"))

        # PR #900 R3 P2 + #126：同容器 oom_kill 递增但本任务仅为普通异常（含 torchrun ChildFailedError、DeepSpeed sigkill_handler、行首普通 Killed 文本）→ 绝不可误判 ram
        for benign in (
            "Traceback (most recent call last):\nValueError: bad config\n"
            "torch.distributed.elastic.multiprocessing.errors.ChildFailedError:\nrank 0 failed (exitcode: 1)\n",
            "[ERROR] [launch.py:321:sigkill_handler] ['/usr/bin/python', '-u', 'train.py'] exits with return code = 1\n",
            "Killed 2 stale worker processes before cleanup\nValueError: bad config\n",
            "INFO: killed stale temp worker before exit\nRuntimeError: bad input shape\n",
        ):
            lg.write_text("===== 2026-12-08 12:01:30 labmon 开始（GPU 0,1）=====\n" + benign, encoding="utf-8")
            with mock.patch.object(self.m, "oom_kills", lambda: 3), mock.patch.object(self.m, "cg", lambda *a: None):
                self.assertIsNone(self.m.oom_of(j, "1"), f"无明确强杀证据绝不可误判 RAM OOM：{benign}")

        # 正例补充：ChildFailedError 同时明确带 Signal 9 / exit code 137（含无冒号格式）/ 独立行 Killed / bash : <pid> Killed → 正确归因 ram
        for sig_log in (
            "ChildFailedError: rank 2 terminated by Signal 9\n",
            "rank 1 failed with exit code: 137\n",
            "Worker rank 1 exited with exit code 137\n",
            "Killed\n",
            "run.sh: line 12: 54321 Killed   python train.py\n",
        ):
            lg.write_text("===== 2026-12-08 12:01:45 labmon 开始（GPU 0,1）=====\n" + sig_log, encoding="utf-8")
            with mock.patch.object(self.m, "oom_kills", lambda: 3), mock.patch.object(self.m, "cg", lambda *a: None):
                self.assertEqual(self.m.oom_of(j, "1"), "ram", sig_log)

        # 2) CUDA OOM 被多 rank stderr + 汇总挤出末尾 40 行（位于距末尾 110 行处）→ 仍精准判 vram
        filler = "\n".join("rank %d traceback line %d" % (i % 4, i) for i in range(110))
        lg.write_text("===== 2026-12-08 12:02:00 labmon 开始（GPU 0,1,2,3）=====\n"
                      "torch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 2.00 GiB\n" + filler + "\n",
                      encoding="utf-8")
        with mock.patch.object(self.m, "oom_kills", lambda: 2), mock.patch.object(self.m, "cg", lambda *a: None):
            self.assertEqual(self.m.oom_of(j, "1"), "vram")

    def test_p1_7_cpu_env_thread_split_ngpus_and_master_port_no_collision(self):
        """项 7：多卡按 max(1, n//ngpu) 分摊线程、导出 LABMON_NGPUS 与空闲 LABMON_MASTER_PORT，不覆盖显式设置，并发不撞端口。"""
        e = {}
        self.m.cpu_env(e, 16, ngpu=4, master_port=34567)
        self.assertEqual(e["LABMON_CPUS"], "16")
        self.assertEqual(e["LABMON_NGPUS"], "4")
        for k in self.m.THREAD_VARS:
            self.assertEqual(e[k], "4", k)
        self.assertEqual(e["LABMON_MASTER_PORT"], "34567")

        # 不覆盖用户显式设置
        e2 = {"OMP_NUM_THREADS": "6", "MASTER_PORT": "29999"}
        self.m.cpu_env(e2, 8, ngpu=2, master_port=35000)
        self.assertEqual((e2["OMP_NUM_THREADS"], e2["MKL_NUM_THREADS"], e2["LABMON_MASTER_PORT"]), ("6", "4", "29999"))

        # 连续预分配端口互不碰撞且避开 29500
        p1 = self.m.alloc_master_port()
        p2 = self.m.alloc_master_port(used={p1})
        self.assertIsNotNone(p1)
        self.assertIsNotNone(p2)
        self.assertNotEqual(p1, p2)
        self.assertNotIn(29500, (p1, p2))

    def test_p1_8_vram_card_peak_card_share_and_cross_host_sync(self):
        """项 8：不均衡多卡按 vram_card_peak 估显存与 OOM 下限、旧行兼容均摊、跨机同步与脱敏白名单、card_share 禁 0.0 白嫖。"""
        # 1) card_share 修复 vram=0 白嫖
        self.assertEqual(self.m.card_share(1, 0.0, None, 48.0, 2), 1.0)
        self.assertEqual(self.m.card_share(2, 0.0, None, 48.0, 4), 2.0)
        self.assertEqual(self.m.card_share(0, 0.0, None, 48.0, 4), 0.0)
        self.assertEqual(self.m.card_share(1, 12.0, None, 48.0, 2), 0.25)

        # 2) vram_card_peak：卡 0=30 GiB，卡 1-3=10 GiB（总和 60 GiB，均摊仅 15 GiB）→ 必须按 30*1.1=33 GiB 估
        now = self.hosts.now()
        row_new = usage_row("mp_s1", "pa", now - 1800, now - 600, rc="0",
                            gpus=["GPU-0", "GPU-1", "GPU-2", "GPU-3"], vram_peak=60 * 1024.0)
        row_new["vram_card_peak"] = 30 * 1024.0
        est_new = self.m.estimate([row_new], {"project": "pa", "name": "mp_s2", "tag": None, "vram": 0.0, "ram": 0.0})
        self.assertAlmostEqual(est_new["vram"], 33.0, places=2)

        # OOM 下限同样优先用 vram_card_peak
        row_oom = dict(row_new, name="mp_s3", t0=now - 500, t1=now - 100, rc="1", oom="vram", est={"vram": 10.0})
        est_oom = self.m.estimate([row_oom], {"project": "pa", "name": "mp_s4", "tag": None, "vram": 0.0, "ram": 0.0})
        self.assertAlmostEqual(est_oom["vram"], 33.0, places=2)

        # 旧历史无 vram_card_peak：兼容回退均摊（60 / 4 * 1.1 = 16.5 GiB）
        row_old = usage_row("old_s1", "pa", now - 1800, now - 600, rc="0",
                            gpus=["GPU-0", "GPU-1", "GPU-2", "GPU-3"], vram_peak=60 * 1024.0)
        est_old = self.m.estimate([row_old], {"project": "pa", "name": "old_s2", "tag": None, "vram": 0.0, "ram": 0.0})
        self.assertAlmostEqual(est_old["vram"], 16.5, places=2)

        # 3) overview 跨机同步白名单 & users 脱敏白名单均含 vram_card_peak
        self.assertIn("vram_card_peak", WH.HIST_ROW_KEYS)
        self.assertIn("vram_card_peak", U._ANON_USE_KEYS)
        state = isolated(self) / "state"
        OV._keep_usage(state, "h4", [row_new], now, {"GPU-%d" % i: i for i in range(4)})
        saved = [r for _, r in DB.query_usage(host="h4", since_t=now - 3600)]
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].get("vram_card_peak"), 30 * 1024.0)
        # 跨机同步载荷 _hist_payload（使用真实 host_defaults 上游构造）透传 vram_card_peak
        pay = OV._hist_payload(CF.host_defaults({"id": "h_solo", "standalone": True}), [{"id": "pa", "lanes": []}], now, {})
        self.assertIsNotNone(pay)
        self.assertEqual(pay["rows"][0].get("vram_card_peak"), 30 * 1024.0)

    def test_p2_9_physical_card_order_and_even_pair_affinity(self):
        """项 9：物理卡序稳定升序；gpus=2 优先 (0,1)/(2,3) 相邻偶对（兼容 4/8 卡）；无偶对时照常放行。"""
        now = self.hosts.now()
        # 故意构造非单调显存：卡 3 最空、卡 1 次空、卡 2 第三、卡 0 第四
        cards4 = [
            {"i": 0, "uuid": "G0", "total": 40960.0, "free": 40000.0, "keep": 0.0, "other": 0.0, "ka": False},
            {"i": 1, "uuid": "G1", "total": 40960.0, "free": 40800.0, "keep": 0.0, "other": 0.0, "ka": False},
            {"i": 2, "uuid": "G2", "total": 40960.0, "free": 40500.0, "keep": 0.0, "other": 0.0, "ka": False},
            {"i": 3, "uuid": "G3", "total": 40960.0, "free": 40900.0, "keep": 0.0, "other": 0.0, "ka": False},
        ]
        S = {"cards": cards4, "limit": 256.0, "room": 240.0, "margin": 8.0, "cpu_cap": 32, "cpu_room": 32.0,
             "jobs": [], "ext": [], "gp": [], "cpu": None, "holds": {}, "tags": {}, "owner": set(),
             "who": "other", "kept": False, "cut": None, "brief": False, "gholds": {}, "gangs": {}, "gfirst": {}}

        # gpus=4 → 严格物理升序 [0, 1, 2, 3]
        x4 = {"key": "k4", "lane": "k4", "name": "j4", "project": "pa", "ngpu": 4, "vram": 10.0, "src": "提示值",
              "ram": 4.0, "ram_src": "提示值", "cpus": 4, "cpu_src": "提示值", "excl": "gpu", "tag": None,
              "dur": 30.0, "hold": False, "deps": [], "deps_any": [], "allowed": None, "cards": 4.0, "gang": None}
        cs4, _, _ = self.m.place(x4, S, now)
        self.assertEqual([c["i"] for c in cs4], [0, 1, 2, 3])

        # gpus=2 → 优先偶对 (2, 3)（显存优于 (0, 1)），绝不跨 switch 选 [1, 3]
        x2 = dict(x4, key="k2", lane="k2", name="j2", ngpu=2, cards=2.0)
        cs2, _, _ = self.m.place(x2, S, now)
        self.assertEqual([c["i"] for c in cs2], [2, 3])

        # 仅剩非偶对卡 0 与 3 → 照常放行并按物理序 [0, 3]
        S_odd = dict(S, cards=[cards4[3], cards4[0]])
        cs_odd, _, _ = self.m.place(x2, S_odd, now)
        self.assertEqual([c["i"] for c in cs_odd], [0, 3])

    def test_p2_10_dev_shm_observation_and_multi_gpu_warning(self):
        """项 10：rootfs_info 采 shm_total；< 2 GiB 且多卡时产出清晰中文提示，单卡或 >= 2 GiB 无误报。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "etc").mkdir()
            (root / "etc" / "hosts").write_text("127.0.0.1 localhost\n")
            (root / "dev" / "shm").mkdir(parents=True)
            proc = Path(td) / "proc"
            proc.mkdir()
            (proc / "mounts").write_text("overlay / overlay rw 0 0\ntmpfs /dev/shm tmpfs rw 0 0\n")
            fake_du = mock.Mock(total=int(0.064 * self.m.GIB), used=int(0.01 * self.m.GIB), free=int(0.054 * self.m.GIB))
            real_du = self.m.measure.shutil.disk_usage

            def du_side(path):
                if str(path).endswith("dev/shm") or str(path).endswith("dev\\shm"):
                    return fake_du
                return real_du(path)

            with mock.patch.object(self.m, "ROOTFS", str(root)), \
                    mock.patch.object(self.m, "PROC", str(proc)), \
                    mock.patch.object(self.m.osutil, "is_windows", lambda: False), \
                    mock.patch.object(self.m.measure.shutil, "disk_usage", side_effect=du_side):
                ri = self.m.rootfs_info()
            self.assertIsNotNone(ri)
            self.assertAlmostEqual(ri["shm_total"], 0.064, places=3)
            self.assertNotIn("shm", ri)  # tmpfs 不破坏原有私有 shm 口径

            # 多卡触发提示，单卡与 >= 2 GiB 不触发
            warn = self.m.shm_small_warn(ri, ngpu=4)
            self.assertIsNotNone(warn)
            self.assertIn("/dev/shm", warn)
            self.assertIn("SIGBUS", warn)
            self.assertIsNone(self.m.shm_small_warn(ri, ngpu=1))
            self.assertIsNone(self.m.shm_small_warn({"shm_total": 8.0}, ngpu=4))

            # worker format_status 露出预警
            st_txt = self.m.format_status({"t": self.hosts.now(), "info": {"rootfs": ri},
                                           "running": [{"name": "mp", "project": "pa", "pid": 123, "t0": self.hosts.now(), "gpus": ["G0", "G1"]}]}, up=True)
            self.assertIn("/dev/shm", st_txt)


class MultiGpuProcessTest(_FourGpuBase, LargeTest):
    @unittest.skipUnless(sys.platform.startswith("linux"), "POSIX 进程组/孤儿信号清理依赖 Linux")
    @unittest.skipIf(sys.platform == "win32", "依赖 POSIX setsid/killpg 与 SIGKILL 孤儿进程树")
    def test_p0_4_orphan_rank_cleanup_and_stop_void_escalation_and_ka_protect(self):
        """项 4：主进程退出后残留抗 SIGTERM 孤儿进程自动 SIGTERM→SIGKILL 清理再按原退出码 finish；stop_job/void_job 升级强杀；保护保活 PGID。"""
        self._set_4gpu()
        q, = self.hosts.queues({"mp": ["j_ok|true   # gpus=0"]}, "pa")
        os.makedirs(q["state"], exist_ok=True)
        os.makedirs(q["logs"], exist_ok=True)
        (Path(q["state"]) / "j_ok.rc").write_text("0\n")

        # 子进程装好 SIG_IGN 后通过管道报告就绪，再让会话首进程退出，模拟抗 SIGTERM 孤儿。
        child = ("import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                 "print(os.getpid(), flush=True); time.sleep(60)")
        stub_py = (
            "import subprocess, sys\n"
            "p = subprocess.Popen([sys.executable, '-c', sys.argv[1]], stdout=subprocess.PIPE, text=True)\n"
            "print(p.stdout.readline().strip(), flush=True)\n"
        )
        lead = subprocess.Popen([sys.executable, "-c", stub_py, child], start_new_session=True, stdout=subprocess.PIPE, text=True)
        child_pid = int(lead.stdout.readline().strip())
        lead.stdout.close()
        lead.wait(timeout=5)
        try:
            self.w.procs = None
            j = {
                "key": q["key"], "kind": "queue", "q": q, "project": "pa", "name": "j_ok",
                "pid": lead.pid, "t0": self.hosts.now() - 30, "gpus": [], "use": {}, "est": None,
                "excl": None, "stop": "term",
            }
            self.w.running[q["key"]] = j
            # 第 1 拍 settle：主壳已退但孤儿还在 → 不直接 finish，进入 kind="orphan" 清理并保留 stopping=False
            with mock.patch.object(self.m, "KILL_GRACE_S", 1.0):
                self.w.settle([q])
                self.assertIn(q["key"], self.w.running, "孤儿未清净前绝不可提前 finish")
                self.assertEqual(j.get("killing", {}).get("kind"), "orphan")
                self.assertFalse(j.get("stopping"))
                # 宽限期满：poll_kills 升级 SIGKILL 杀掉抗 SIGTERM 孤儿
                self.hosts.advance(2.0)
                self.w.poll_kills(self.hosts.now())
                self.assertTrue(wait_until(lambda: not self.m.is_pid_alive(child_pid, treat_zombie_dead=True), 5))
                self.assertFalse(self.m.is_pid_alive(child_pid, treat_zombie_dead=True), "孤儿进程必须被 SIGKILL 清净")
                # 下一拍 settle：孤儿清净，按原始 rc="0" 正常记 .done 且 usage.jsonl 保留 rc="0"（绝不误标“人工终止”或 rc=None）
                self.w.settle([q])
                self.assertNotIn(q["key"], self.w.running)
                self.assertTrue((Path(q["state"]) / "j_ok.done").exists())
                self.assertFalse((Path(q["state"]) / "j_ok.failed").exists())
                usage_rows = [json.loads(line) for line in Path(self.w.p.usage).read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual((usage_rows[-1]["rc"], usage_rows[-1]["requeued"]), ("0", False))
        finally:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except OSError:
                pass

        self._assert_stop_void_protect_keepalive(q)

    def _assert_stop_void_protect_keepalive(self, q):
        # 验证 stop_job(term) 与 void_job 均纳入 begin_kill / poll_kills 宽限升级 SIGKILL，且保护 ka_mine_pgids
        ka_guard = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        try:
            self.w.ka_mine_by = {0: {"g": ka_guard.pid, "born": 1, "t": self.hosts.now()}}
            with self.assertRaises(ValueError):
                self.w.send_signal({"pid": ka_guard.pid, "kind": "queue", "name": "bad"}, signal.SIGTERM)
            self.assertIsNone(ka_guard.poll())

            # stop_job / void_job 升级强杀验证（确认 SIG_IGN 已生效后再发 SIGTERM → 宽限升级 SIGKILL）
            for act_kind in ("stop", "void"):
                p_ig = subprocess.Popen(
                    [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(60)"],
                    start_new_session=True, stdout=subprocess.PIPE, text=True,
                )
                self.assertEqual(p_ig.stdout.readline().strip(), "ready")
                p_ig.stdout.close()
                try:
                    j2 = {"key": "k_" + act_kind, "kind": "queue", "q": q, "project": "pa", "name": "j_" + act_kind,
                          "pid": p_ig.pid, "t0": self.hosts.now() - 10, "gpus": [], "use": {}, "est": None, "excl": None, "stop": "term"}
                    self.w.running[j2["key"]] = j2
                    if act_kind == "stop":
                        self.w.stop_job(j2)
                    else:
                        self.w.void_job(j2, "外部侵入")
                    self.assertEqual(j2.get("killing", {}).get("kind"), act_kind)
                    self.assertIsNone(p_ig.poll(), "仅发 SIGTERM 时抗 SIGTERM 进程仍在运行")
                    self.hosts.advance(self.m.KILL_GRACE_S + 2)
                    self.w.poll_kills(self.hosts.now())
                    p_ig.wait(timeout=5)
                    self.assertNotEqual(p_ig.returncode, 0)
                finally:
                    self.w.running.pop("k_" + act_kind, None)
                    if p_ig.poll() is None:
                        p_ig.kill()
                        p_ig.wait(timeout=5)
        finally:
            ka_guard.kill()
            ka_guard.wait(timeout=5)


class ProbeAndCollectMultiGpuTest(SmallTest):
    """项 5（probe.py gpu_uuid + collect.py 按任务绑定卡集合 gpu_idle）与项 8c（_shared_view 降档 nofit）。"""

    def test_probe_gpus_parses_uuid_and_gpu_uuid_with_legacy_compat(self):
        """probe.gpus() 支持 9 列 GPU + 3 列 compute-apps（含 gpu_uuid），同时兼容旧 8 列 / 2 列桩。"""
        out_9 = "0, A100, 80, 10000, 40960, 60, 200, 300, GPU-u0\n1, A100, 0, 0, 40960, 35, 50, 300, GPU-u1\n"
        apps_3 = "1234, 9800, GPU-u0\n"
        with mock.patch.object(PR, "sh", side_effect=[(0, out_9), (0, apps_3)]), \
                mock.patch.object(PR, "read", lambda p, d=None: "python\x00train.py"):
            gs, ps = PR.gpus()
        self.assertEqual([g["uuid"] for g in gs], ["GPU-u0", "GPU-u1"])
        self.assertEqual(ps[0]["gpu_uuid"], "GPU-u0")

        # 旧 8 列 / 2 列兼容
        out_8 = "0, A100, 80, 10000, 40960, 60, 200, 300\n"
        apps_2 = "1234, 9800\n"
        with mock.patch.object(PR, "sh", side_effect=[(0, out_8), (0, apps_2)]), \
                mock.patch.object(PR, "read", lambda p, d=None: "python\x00train.py"):
            gs8, ps2 = PR.gpus()
        self.assertEqual(len(gs8), 1)
        self.assertNotIn("uuid", gs8[0])
        self.assertNotIn("gpu_uuid", ps2[0])

    def test_p1_5_gpu_idle_by_job_bound_cards_deadlock_vs_pp_bubble_and_single_card(self):
        """项 5 对照单测：
        - 对照 A：卡 0 忙单卡 + 卡 1-3 多卡任务全 0% 死锁 → 精准报警多卡任务；
        - 对照 B：卡 1-3 跑 PP 任务且卡 1 忙、卡 2-3 低载 → 不误报；
        - 对照 C：1 卡机零回归；
        - 对照 D：历史防抖与压实按逐卡活跃保真。"""
        now = float(T0)
        cfg = {"id": "pa", "hosts": [{"id": "h4", "label": "h4", "checks": []}, {"id": "h1", "label": "h1", "checks": []}],
               "alerts": {"gpu_idle_min": 15, "gpu_idle_util": 5.0, "log_silent_min": 60, "disk_warn_gb": 10}}
        hd4 = {
            "id": "h4", "label": "h4", "ok": True,
            "caps": CAPS.caps_to_dict(CAPS.host_caps(CF.host_defaults({"id": "h4", "ssh": "root@h4", "worker_home": "/data/labmon"}))),
            "gpus": [{"index": i, "uuid": "G%d" % i, "util": 0} for i in range(4)],
            "busy": [{"i": 0, "now": 85.0, "m10": 85.0}, {"i": 1, "now": 0.0, "m10": 0.0},
                     {"i": 2, "now": 0.0, "m10": 0.0}, {"i": 3, "now": 0.0, "m10": 0.0}],
        }
        snap = {"hosts": [hd4], "lanes": [{"id": "ln1", "host": "h4", "label": "ln1", "unfinished": 2, "no_gpu": 0}], "jobs": [], "alerts": []}
        st4 = {
            "info": {"gpus": [{"i": i, "uuid": "G%d" % i} for i in range(4)], "rootfs": {"shm_total": 0.064}},
            "running": [
                {"project": "pa", "name": "solo0", "t0": now - 3600, "gpus": ["G0"]},
                {"project": "pa", "name": "mp_dead", "t0": now - 3600, "gpus": ["G1", "G2", "G3"]},
            ],
        }
        hist_dead = [{"t": now - 1200 + k * 120, "host": "h4", "ok": True, "busy": [85.0, 0.0, 0.0, 0.0], "util": [85.0, 0.0, 0.0, 0.0]} for k in range(11)]
        hstate = {}
        CL._host_alerts(cfg, snap, hstate, hist_dead, {"hosts": [{"id": "h4", "status": st4}]}, now)
        als = snap["alerts"]
        idle_als = [a for a in als if a["key"].startswith("gpu_idle:")]
        self.assertEqual(len(idle_als), 1, idle_als)
        self.assertIn("mp_dead", idle_als[0]["msg"])
        self.assertIn("GPU 1,2,3", idle_als[0]["msg"])
        self.assertNotIn("solo0", idle_als[0]["msg"])
        # 顺带验证 shm_small 告警也精准触发
        self.assertTrue(any(a["key"] == "shm_small:h4" for a in als), als)

        # 对照 B：卡 1-3 跑 PP 任务且卡 1 活跃 80%、卡 2-3 为 0% 气泡 → 绝不误报
        hd4_pp = dict(hd4, busy=[{"i": 0, "now": 0.0, "m10": 0.0}, {"i": 1, "now": 80.0, "m10": 80.0},
                                 {"i": 2, "now": 0.0, "m10": 0.0}, {"i": 3, "now": 0.0, "m10": 0.0}])
        snap_pp = {"hosts": [hd4_pp], "lanes": snap["lanes"], "jobs": [], "alerts": []}
        st4_pp = {"info": st4["info"], "running": [{"project": "pa", "name": "pp_ok", "t0": now - 3600, "gpus": ["G1", "G2", "G3"]}]}
        hist_pp = [{"t": now - 1200 + k * 120, "host": "h4", "ok": True, "busy": [0.0, 80.0, 0.0, 0.0], "util": [0.0, 80.0, 0.0, 0.0]} for k in range(11)]
        CL._host_alerts(cfg, snap_pp, {}, hist_pp, {"hosts": [{"id": "h4", "status": st4_pp}]}, now)
        self.assertEqual([a for a in snap_pp["alerts"] if a["key"].startswith("gpu_idle:")], [])

        # 对照 C：1 卡机沿用整机逻辑零回归
        hd1 = {
            "id": "h1", "label": "h1", "ok": True,
            "caps": CAPS.caps_to_dict(CAPS.host_caps(CF.host_defaults({"id": "h1", "ssh": "root@h1", "worker_home": "/data/labmon"}))),
               "gpus": [{"index": 0, "uuid": "G0", "util": 0}], "busy": [{"i": 0, "now": 0.0, "m10": 0.0}]}
        snap1 = {"hosts": [hd1], "lanes": [{"id": "ln1", "host": "h1", "label": "ln1", "unfinished": 1, "no_gpu": 0}], "jobs": [], "alerts": []}
        hist1 = [{"t": now - 1200 + k * 120, "host": "h1", "ok": True, "busy": [0.0], "util": [0.0]} for k in range(11)]
        CL._host_alerts(cfg, snap1, {}, hist1, {"hosts": [{"id": "h1", "status": {"info": {"gpus": [{"i": 0, "uuid": "G0"}]}, "running": []}}]}, now)
        self.assertTrue(any(a["key"].startswith("gpu_idle:h1:") for a in snap1["alerts"]), snap1["alerts"])

        self._assert_per_card_history(now)

    def _assert_per_card_history(self, now):
        # 对照 D：历史防抖与压实按逐卡保真（卡 0 始终忙，卡 1 出现瞬时活跃脉冲不被吞）
        h_prev = [{"t": now - 10, "host": "h4", "ok": True, "busy": [80.0, 0.0, 0.0, 0.0]}]
        r_pulse = {"t": now, "host": "h4", "ok": True, "busy": [80.0, 40.0, 0.0, 0.0]}
        self.assertTrue(CL._should_persist_hist(h_prev, r_pulse, 60, gpu_idle_util=5.0))
        pts = [
            {"t": now - 300, "host": "h4", "ok": True, "busy": [80.0, 0.0, 0.0, 0.0]},
            {"t": now - 280, "host": "h4", "ok": True, "busy": [80.0, 50.0, 0.0, 0.0]},
            {"t": now - 260, "host": "h4", "ok": True, "busy": [80.0, 0.0, 0.0, 0.0]},
            {"t": now - 60, "host": "h4", "ok": True, "busy": [80.0, 0.0, 0.0, 0.0]},
            {"t": now, "host": "h4", "ok": True, "busy": [80.0, 0.0, 0.0, 0.0]},
        ]
        comp = CL._compact_history_rows(pts, now, keep_s=3600, step=120, gpu_idle_util=5.0)
        self.assertTrue(any(p["busy"][1] == 50.0 for p in comp), comp)

    def test_p1_8c_shared_view_demotes_nofit_below_normal_wait(self):
        """项 8c：异构混池中字典序靠前的 1 卡机报 nofit，4 卡机报正常独占等待 → aggregate_lane_waiting 与 shared_wait_tier 均优先 4 卡机。"""
        w_1gpu = {"name": "mp4", "code": "nofit_gpu_count", "why": "放不下：要 4 张 GPU，这台只检测到 1 张", "dep": None, "pos": None}
        w_4gpu = {"name": "mp4", "code": "xgpu_wait", "why": "独占：等待卡 0,1,2,3 腾空", "dep": None, "pos": {"n": 1}}
        self.assertLess(WP.shared_wait_tier(w_4gpu), WP.shared_wait_tier(w_1gpu))
        agg = PR.aggregate_lane_waiting([w_1gpu, w_4gpu], shared=True)
        self.assertEqual(agg["wait"], w_4gpu["why"])


class HeterogeneousPoolEndToEndTest(UnitBase, MediumTest):
    """Comment #1 + #2 必测：4 卡 + 2 卡 + 1 卡同池异构混排、单卡反碎片（三处一致）、1 卡零回归与性能/体积回归。"""

    def _view(self, *cards, jobs=()):
        cs = [[i, int(gb * 1024), int(gb * 1024), ""] for i, gb in enumerate(cards)]
        return {
            "cards": cs, "ng": len(cs), "cap": 32.0, "cpu": 32.0,
            "mem": [128.0, 8.0, 140.0], "tags": {}, "cut": None,
            "jobs": list(jobs), "hw_vram": max(cards) if cards else 0.0,
        }

    def _row(self, n, dur=30.0, ngpu=1, vram=10.0, excl=None, share_gpu=False):
        eff = self.m.effective_excl(ngpu, excl, share_gpu)
        return {
            "name": n, "ngpu": ngpu, "vram": vram, "src": "提示值",
            "ram": 4.0, "ram_src": "提示值", "cpus": 2.0, "cpu_src": "提示值",
            "excl": eff, "share_gpu": share_gpu, "tag": None, "hold": False,
            "dur": dur, "deps": [], "deps_any": [], "allowed": None,
            "cards": float(ngpu), "gang": None,
        }

    def test_4_2_1_heterogeneous_pool_backlog_anti_fragmentation_and_no_starve(self):
        """异构混池（4+2+1 卡）积压推演：gpus=1 优先落 1 卡机、gpus=2 优先落 2 卡机、gpus=4 落 4 卡机；1 卡忙时 4 卡兜底不饿死。"""
        T = float(T0)
        # 故意把 4 卡机命名为字典序最靠前的 a_4gpu，2 卡机为 m_2gpu，1 卡机为 z_1gpu（旧代码按字典序必然打碎 a_4gpu！）
        views = {
            "a_4gpu": self._view(40, 40, 40, 40),
            "m_2gpu": self._view(40, 40),
            "z_1gpu": self._view(40),
        }
        lists = [
            {"key": "q1", "project": "p1", "par": 1, "since": T, "run": [], "hosts": ["a_4gpu", "m_2gpu", "z_1gpu"],
             "jobs": [self._row("s1", 30, ngpu=1, vram=30)]},
            {"key": "q2", "project": "p2", "par": 1, "since": T + 1, "run": [], "hosts": ["a_4gpu", "m_2gpu", "z_1gpu"],
             "jobs": [self._row("t2", 30, ngpu=2, vram=30)]},
            {"key": "q4", "project": "p4", "par": 1, "since": T + 2, "run": [], "hosts": ["a_4gpu", "m_2gpu", "z_1gpu"],
             "jobs": [self._row("m4", 30, ngpu=4, vram=30)]},
        ]
        out, stuck = self.m.backlog_sched(T, lists, views, {}, self.m.POLICY)
        self.assertEqual(stuck, {})
        by_name = {e["name"]: (e["host"], round((e["t0"] - T) / 60)) for e in out}
        self.assertEqual(by_name, {"s1": ("z_1gpu", 0), "t2": ("m_2gpu", 0), "m4": ("a_4gpu", 0)})

        # 少卡机全忙时，单卡任务立即落到 4 卡机，绝不饿死
        busy_1 = [[T - 60, T + 3600, "occ1", [0], [35840.0], 4.0, 2.0, 1, "gpu", None, 0, 0, []]]
        busy_2 = [[T - 60, T + 3600, "occ2", [0, 1], [35840.0, 35840.0], 4.0, 2.0, 2, "gpu", None, 0, 0, []]]
        views_busy = {"a_4gpu": self._view(40, 40, 40, 40), "m_2gpu": self._view(40, 40, jobs=busy_2), "z_1gpu": self._view(40, jobs=busy_1)}
        out2, _ = self.m.backlog_sched(T, [lists[0]], views_busy, {}, self.m.POLICY)
        self.assertEqual((out2[0]["host"], round((out2[0]["t0"] - T) / 60)), ("a_4gpu", 0))

    def test_4_2_1_real_worker_shared_host_pref_yield_and_fallback(self):
        """真放行共享单卡反碎片：4 卡机见健康 1 卡机有立即可用空卡时让步一拍；宽限到期或 1 卡机忙时 4 卡机立刻放行不饿死。"""
        now = self.hosts.now()
        pol = {"pool": "mix", "pool_hosts": ["h4", "h1"], "claim": [{"pool": "mix"}]}
        w4 = self.hosts.worker("h4")
        write_atomic(Path(w4.p.sched), json.dumps(pol))
        w4.info = {
            "gpus": [{"i": i, "uuid": "G4-%d" % i, "name": "A100", "total": 40960.0, "free": 40960.0} for i in range(4)],
            "mem": {"limit": 128.0, "used": 4.0, "anon": 2.0}, "cpu_quota": 32.0,
        }
        q, = self.hosts.queues({"sq": ["s1|true   # gpus=1 vram=10 est_min=30"]}, "pa")
        q["shared"] = "mix"
        # 1 卡同伴机 h1 健康在线、有空卡可立即接单
        self.hosts.status(
            "h1", age=1.0, caps=list(self.m.CAPS), shared_pools=["mix"], shared_scope={"mix": None},
            shared_room=self._view(40),
            info={"gpus": [{"i": 0, "uuid": "G1-0", "name": "A100", "total": 40960.0, "free": 40960.0}], "mem": {"limit": 64.0, "anon": 2.0}, "cpu_quota": 16.0},
            room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[], running=[],
        )
        w4.peer_t = 0
        w4.peers(now, every=0)
        r = self.m.queue_req(q, self.m.job_of("s1", "true   # gpus=1 vram=10 est_min=30"))
        w4.prep(r, now, {})
        launched = []
        S4 = w4.snapshot({})
        res_yield = w4.place(r, S4, launch=lambda req, cs: launched.append((req["name"], [c["i"] for c in cs])) or None)
        self.assertIsNotNone(res_yield)
        self.assertIn("少卡机", res_yield[0])
        self.assertNotIn("h1", res_yield[0])
        self.assertFalse(res_yield[1])  # 不成屏障
        self.assertEqual(launched, [])

        # 等待满 ANTI_FRAG_WAIT_S (30s) 后少卡机仍未领走 → 4 卡机立即兜底放行，绝不饿死
        r["since"] = now - (self.m.ANTI_FRAG_WAIT_S + 1)
        res_go = w4.place(r, w4.snapshot({}), launch=lambda req, cs: launched.append((req["name"], [c["i"] for c in cs])) or None)
        self.assertIsNone(res_go)
        self.assertEqual(len(launched), 1)

    def test_4_2_1_fit_list_prefers_fewer_gpu_host(self):
        """扩车道评估 fit_list：4 卡机 + 1 卡机同时空闲时，分单卡任务优先落 1 卡机，不打碎 4 卡机。"""
        q, = self.hosts.queues({"fl": ["j1|true   # gpus=1 vram=10 est_min=30"]}, "pa")
        os.makedirs(q["state"], exist_ok=True)
        for hid, ng in (("a_4gpu", 4), ("z_1gpu", 1)):
            self.hosts.status(
                hid, age=1.0,
                info={"gpus": [{"i": i, "uuid": "%s-G%d" % (hid, i), "name": "A100", "total": 40960.0, "free": 40960.0} for i in range(ng)],
                      "mem": {"limit": 128.0, "used": 4.0, "anon": 2.0}, "cpu_quota": 32.0},
                room={"gpus": {"%s-G%d" % (hid, i): 40960.0 for i in range(ng)}, "ram": 120.0, "margin": 8.0, "cpu": 32.0, "cpu_cap": 32,
                      "other_cpu": None, "keep": {}, "owner": [], "unacct": []},
                gpu_procs=[], external=[], overrides=[], running=[], waiting=[], todo=[],
            )
        from io import StringIO
        buf = StringIO()
        with mock.patch("sys.stdout", buf):
            rc = self.m.fit_list(self.m.Paths("a_4gpu"), q["root"], q["jobs"], "pa", ["a_4gpu", "z_1gpu"])
        out = buf.getvalue()
        self.assertEqual(rc, 0, out)
        # j1 必须分给 z_1gpu，不打碎 a_4gpu
        z_sec = out.split("== z_1gpu")[1]
        a_sec = out.split("== a_4gpu")[1].split("== z_1gpu")[0]
        self.assertIn("j1 ← 卡 0", z_sec)
        self.assertNotIn("j1 ← 卡", a_sec)

    def test_perf_and_zipapp_budget(self):
        """性能与 zipapp 体积回归：4+2+1 混池 56 任务推演与 8 卡选卡高效无退化，zipapp 稳低于 512 KiB。"""
        T = float(T0)
        views = {"h4": self._view(40, 40, 40, 40), "h2": self._view(40, 40), "h1a": self._view(40), "h1b": self._view(40)}
        lists = [
            {"key": "q4", "project": "pa", "par": 1, "since": T, "run": [], "hosts": ["h4", "h2", "h1a", "h1b"],
             "jobs": [self._row("m%d" % i, 30, ngpu=4, vram=30) for i in range(6)]},
            {"key": "q2", "project": "pb", "par": 2, "since": T + 1, "run": [], "hosts": ["h4", "h2", "h1a", "h1b"],
             "jobs": [self._row("t%d" % i, 20, ngpu=2, vram=20) for i in range(10)]},
            {"key": "q1", "project": "pc", "par": 4, "since": T + 2, "run": [], "hosts": ["h4", "h2", "h1a", "h1b"],
             "jobs": [self._row("s%d" % i, 15, ngpu=1, vram=10) for i in range(40)]},
        ]
        t0 = time.process_time()
        out, stuck = self.m.backlog_sched(T, lists, views, {}, self.m.POLICY)
        dt = time.process_time() - t0
        self.assertEqual(stuck, {})
        self.assertEqual(len(out), 56)
        self.assertLess(dt, self.perf_limit(3.0), f"4+2+1 混池 56 任务推演耗时异常：{dt:.3f}s")
        zbytes = len(WCTL.worker_zipapp_bytes())
        self.assertLessEqual(zbytes, WCTL.WORKER_ZIPAPP_MAX_BYTES, f"worker zipapp 超出 512 KiB 安全上限：{zbytes}")


class PreReviewSweepRegressionTest(UnitBase, SmallTest):
    """独立双预审（#107 + #108）清盘回归测试：覆盖全部 12 类边界缺陷，每条在修复前均必败。"""

    def _set_cards(self, specs):
        self.w.info = {
            "gpus": [{"i": i, "uuid": "GPU-r%d" % i, "name": "A100", "total": float(tot), "free": float(fr)} for i, (tot, fr) in enumerate(specs)],
            "mem": {"limit": 256.0, "used": 8.0, "anon": 4.0},
            "cpu_quota": 32.0,
            "cpu_quota_src": "cfs",
            "disk": [{"path": str(self.hosts.d), "free": 200.0, "total": 500.0}],
        }

    def test_idle_gpu_cards_ext_dict_unacct_busy_and_dry_step(self):
        """#107-1：self.ext 为真实 dict 形状绝不崩；non-busy unacct 底噪不误排空卡；par_gate dry=True 按 ng_need 步长扣减。"""
        self._set_cards([(40960, 40960)] * 4)
        self.w.ext = {"ext_lane": {"name": "legacy_gpu", "gpus": ["GPU-r0"]}}
        self.w.other["unacct"] = {
            "GPU-r1": {"mb": 600.0, "deduct": 600.0, "busy": False, "why": "桌面底噪"},
            "GPU-r2": {"mb": 12000.0, "deduct": 12000.0, "busy": True, "why": "宿主机占卡"},
        }
        # 卡 0 有 ext、卡 2 有 busy unacct → 排除；卡 1 仅 non-busy 底噪、卡 3 全空 → 保留 [1, 3]
        self.assertEqual(self.w.idle_gpu_cards(), [1, 3])

        # dry=True 按 ng_need=2 步长扣减：4 空卡上已模拟加 1 个 gpus=2（n=2, actual_n=1）→ 仅剩 2 空卡；n=3 → 剩 0 空卡被挡
        self.w.ext = {}
        self.w.other["unacct"] = {}
        q = dict(self.hosts.queues({"d2": ["# labmon: par=4", "a|x   # gpus=2 vram=10", "b|x   # gpus=2 vram=10"]}, "pa")[0], par=4)
        now = self.hosts.now()
        self.w.running["d2|a"] = {"key": "d2|a", "kind": "queue", "q": q, "project": "pa", "name": "a", "t0": now, "gpus": [], "pid": 1}
        r2 = self.m.queue_req(q, self.m.job_of("b", "x   # gpus=2 vram=10"))
        self.assertEqual(self.w.par_gate(r2, now, dry=True, running_n=2), ([2, 3], None))
        self.assertIsNone(self.w.par_gate(r2, now, dry=True, running_n=3)[0])

    def test_par_gate_and_forecast_hetero_busy_card_and_cfs_attribution_parity(self):
        """#108-1a/1b/1c：非阻塞路径不裁合规大显存忙卡；未归因/外部 CFS 限流保守拦截；纯 CPU 队列与 2 卡忙卡推演与真放行一致。"""
        # 1a：异构 2 卡（GPU 0=80G 跑 10G 轻任务，GPU 1=24G 纯空），已过 PAR_STEP_S → 40G 任务必须保留卡 0 不卡死
        self._set_cards([(81920, 71680), (24576, 24576)])
        q = dict(self.hosts.queues({"ht": ["# labmon: par=2", "j1|x   # vram=10", "j2|x   # vram=40"]}, "pa")[0], par=2)
        now = self.hosts.now()
        self.w.par_t[q["key"]] = now - (self.m.PAR_STEP_S + 100)
        self.w.running["ht|j1"] = {"key": "ht|j1", "kind": "queue", "q": q, "project": "pa", "name": "j1", "t0": now - 200, "gpus": ["GPU-r0"], "pid": 1}
        r2 = self.m.queue_req(q, self.m.job_of("j2", "x   # vram=40"))
        with mock.patch.object(self.w, "local_cards", lambda now=None: ([0, 1], None)):
            cards_ok, why_ok = self.w.par_gate(r2, now)
        self.assertIsNone(why_ok)
        self.assertIn(0, cards_ok, "非限流非爬坡时绝不可裁掉可放的 80G 忙卡 GPU 0")

        # 1b：未归因 CFS 限流（over=[] / other=True 或 other>=1.0）→ par_gate 与 cfs_exempt_lane 一律保守拦截
        th_unattr = {"since": now - 120, "for": 120, "thr": 45.0, "alert": False, "over": [], "other": True}
        th_ext = {"since": now - 120, "for": 120, "thr": 45.0, "alert": False, "over": [{"project": "pb", "name": "o", "cores": 12.0, "give": 4}], "other": 4.0}
        for th_bad in (th_unattr, th_ext):
            self.assertFalse(WP.cfs_exempt_lane(th_bad, "pa", {"j1"}))
            with mock.patch.object(self.w, "throttle", lambda t, _th=th_bad: _th), \
                    mock.patch.object(self.w, "local_cards", lambda now=None: (None, "容器在限流：先减线程，不在这台多开车道")):
                self.assertIn("限流", self.w.par_gate(r2, now)[1])

        # 1c：推演对齐——① 纯 CPU par=4 队列在 CFS 限流下即使有空 GPU 卡也绝不豁免；② 2 卡机（GPU 0 忙、GPU 1 空）par=4 限流期不往忙卡 GPU 0 叠塞 g2
        self._set_cards([(40960, 40960), (40960, 40960)])
        q_cpu = dict(self.hosts.queues({"qc": ["# labmon: par=4", "c0|x   # gpus=0 est_min=30", "c1|x   # gpus=0 est_min=30"]}, "pa")[0], par=4)
        q_gpu = dict(self.hosts.queues({"qg": ["# labmon: par=4", "g0|x   # vram=10 est_min=30", "g1|x   # vram=10 est_min=30", "g2|x   # vram=10 est_min=30"]}, "pa")[0], par=4)
        os.makedirs(q_cpu["state"], exist_ok=True)
        os.makedirs(q_gpu["state"], exist_ok=True)
        for qx in (q_cpu, q_gpu):
            self.w.qlists[qx["key"]] = (None, [(n, self.m.hints(c)) for n, c in self.m.list_jobs(qx)])
        k_c0 = self.m.run_key(q_cpu, "c0")
        k_g0 = self.m.run_key(q_gpu, "g0")
        self.w.running = {
            k_c0: {"key": k_c0, "kind": "queue", "q": q_cpu, "project": "pa", "name": "c0", "t0": now - 60, "est_min": 30.0, "ngpu": 0, "gpus": [], "use": {}, "est": {"vram": 0.0, "ram": 1.0, "cpus": 2}, "pid": 10},
            k_g0: {"key": k_g0, "kind": "queue", "q": q_gpu, "project": "pa", "name": "g0", "t0": now - 60, "est_min": 30.0, "ngpu": 1, "gpus": ["GPU-r0"], "use": {}, "est": {"vram": 10.0, "ram": 2.0, "cpus": 2}, "pid": 11},
        }
        self.w.plan_key = None
        th_other = {"since": now - 120, "for": 120, "thr": 40.0, "alert": False, "over": [{"project": "pb", "name": "other_x", "cores": 12.0, "give": 4}], "other": 0.0}
        with mock.patch.object(self.w, "throttle", lambda t: th_other), \
                mock.patch.object(self.w, "local_cards", lambda now=None: (None, "容器在限流：先减线程，不在这台多开车道")):
            self.w.forecast([q_cpu, q_gpu], [], {}, now, self.m.POLICY)
        by_lane = {(ln["root"], ln["queue"]): {j["name"]: j for j in ln["jobs"]} for ln in self.w.plan["lanes"]}
        # 纯 CPU c1 不得在此刻立刻放行（须等 GPAR_TRANSIENT_S 恢复窗）
        self.assertGreater(by_lane[(q_cpu["root"], q_cpu["jobs"])]["c1"]["t0"], now + 10)
        # 2 卡机 GPU 1 纯空：g1 立即落 GPU 1，但 g2 不得在限流期内叠塞进忙卡 GPU 0
        self.assertEqual(by_lane[(q_gpu["root"], q_gpu["jobs"])]["g1"]["gpus"], [1])
        self.assertLessEqual(by_lane[(q_gpu["root"], q_gpu["jobs"])]["g1"]["t0"], now + 1)
        self.assertGreater(by_lane[(q_gpu["root"], q_gpu["jobs"])]["g2"]["t0"], now + 10)

    def test_orphan_restart_adopt_preserves_done_and_master_port_and_pid_reuse_guard(self):
        """#107-2/#107-6/#108-4：孤儿清理期重启接管绝不置 stopping=True 误重排；stop_job 不改 orphan；持久化 master_port/pstart；PID 复用绝不误杀。"""
        self._set_cards([(40960, 40960)] * 2)
        q, = self.hosts.queues({"or": ["j_o|true   # gpus=2"]}, "pa")
        os.makedirs(q["state"], exist_ok=True)
        os.makedirs(q["logs"], exist_ok=True)
        now = self.hosts.now()
        (Path(q["state"]) / "j_o.rc").write_text("0\n")
        (Path(q["state"]) / "current").write_text(self.m.cur_line("j_o", 99991, now - 30, "t") + "\n")

        # 1) 写入处于 kind="orphan" 的状态并含 master_port/pstart，重启新 worker 接管
        self.w.running["or|j_o"] = {
            "key": "or|j_o", "kind": "queue", "q": q, "project": "pa", "name": "j_o",
            "pid": 99991, "t0": now - 30, "gpus": ["GPU-r0", "GPU-r1"], "use": {}, "est": {"vram": 10.0, "ram": 4.0, "cpus": 4},
            "excl": "gpu", "stop": "term", "pstart": 123456, "master_port": 38888,
            "killing": {"kind": "orphan", "requeue": False, "by": "worker", "t_term": now - 1, "t_kill": None, "pid": 99991, "pstart": 123456},
        }
        # stop_job 对 orphan 清理中的已退任务不得置 stopping=True
        self.w.stop_job(self.w.running["or|j_o"])
        self.assertFalse(self.w.running["or|j_o"].get("stopping"))

        self.w.write_status([q], [], {}, self.m.POLICY, {}, now)
        w2 = self.hosts.worker("t")
        # 接管时孤儿仍存活：adopt 保留 killing(orphan)、master_port、pstart 且绝不置 stopping=True
        with mock.patch.object(w2, "_pgrp_alive", lambda j: True), mock.patch.object(self.m, "alive", lambda *a: False):
            w2.adopt(q, ("j_o", 99991, now - 30, "t"))
        j2 = next(iter(w2.running.values()))
        self.assertEqual((j2["killing"]["kind"], j2.get("stopping"), j2.get("master_port"), j2.get("pstart")),
                         ("orphan", None, 38888, 123456))
        # 孤儿清净后 settle -> finish：按原始 rc="0" 写 .done 且 usage.jsonl rc="0", requeued=False（绝不重排！）
        with mock.patch.object(w2, "_pgrp_alive", lambda j: False), mock.patch.object(w2, "alive_job", lambda j: False):
            w2.settle([q])
        self.assertTrue((Path(q["state"]) / "j_o.done").exists())
        urows = [json.loads(l) for l in Path(w2.p.usage).read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual((urows[-1]["rc"], urows[-1]["requeued"]), ("0", False))

        # 2) PID 复用守卫：主进程退出后同号 PID 被无关进程 X（pstart 变化）复用 → settle 绝不向 X 发信号，直接收尾
        (Path(q["state"]) / "j_o.done").unlink()
        (Path(q["state"]) / "j_o.rc").write_text("0\n")
        j_reuse = {"key": "or|j_o", "kind": "queue", "q": q, "project": "pa", "name": "j_o",
                   "pid": 88881, "t0": now - 30, "gpus": [], "use": {}, "est": None, "excl": None, "stop": "term", "pstart": 11111}
        self.w.running["or|j_o"] = j_reuse
        sig_calls = []
        with mock.patch.object(self.w, "alive_job", lambda j: False), \
                mock.patch.object(self.m, "pstart", lambda p: 99999 if p == 88881 else None), \
                mock.patch.object(self.w, "send_signal", lambda j, s: sig_calls.append((j["pid"], s))):
            self.w.settle([q])
        self.assertEqual(sig_calls, [], "PID 复用时绝不可向无关新进程发信号")
        self.assertNotIn("or|j_o", self.w.running)

    @unittest.skipUnless(sys.platform.startswith("linux"), "POSIX 进程成员解析测试依赖 Linux")
    @unittest.skipIf(sys.platform == "win32", "依赖 POSIX os.getpgrp 进程组语义")
    def test_osutil_subreaper_reparent_exited_slot_and_perm_error_resilience(self):
        """#107-6/#108-4：subreaper 托管孤儿不被 worker_excl 吞掉；已退 slot 同 pgid 孤儿检出；PermissionError 不中断补杀。"""
        wpid = os.getpid()
        wpg = os.getpgrp()
        wsid = os.getsid(0)
        # 场景 1：外层 pid=50000 已退，孤儿 50001 被 reparent 到 wpid（ppid=wpid）但保留 pgid=50000, sid=50000
        pmap_sub = {
            wpid: {"ppid": 1, "pgid": wpg, "sid": wsid},
            50001: {"ppid": wpid, "pgid": 50000, "sid": 50000},
            50002: {"ppid": 50001, "pgid": 50000, "sid": 50000},
        }
        got_sub = self.m.osutil._posix_job_members(50000, is_slot=False, procs=pmap_sub)
        self.assertEqual(set(got_sub), {50001, 50002})

        # 场景 2：slot 主进程 60000 已退，同 pgid 子进程 60001 仍存活
        pmap_slot = {
            wpid: {"ppid": 1, "pgid": wpg, "sid": wsid},
            60001: {"ppid": 1, "pgid": 60000, "sid": 60000},
        }
        got_slot = self.m.osutil._posix_job_members(60000, is_slot=True, procs=pmap_slot)
        self.assertEqual(got_slot, [60001])

        # 场景 3：补杀循环遇 PermissionError 不中断，继续杀剩余孤儿 rank
        killed = []

        def fake_kill(p, sig):
            if p == 50002:
                raise PermissionError("EPERM")
            killed.append((p, sig))

        with mock.patch.object(self.m.osutil, "_posix_scan_lite", lambda *a: pmap_sub), \
                mock.patch("os.killpg", side_effect=ProcessLookupError()), \
                mock.patch("os.kill", side_effect=fake_kill):
            self.m.stop_process_tree(50000, force=True)
        self.assertEqual(killed, [(50001, signal.SIGKILL)])

    def test_fleet_own_keepalive_does_not_reset_other_idle_cards(self):
        """#107-3：看板自己在卡 0 起保活（ours=True）时，卡 1-3 的累计空闲计时绝不被清零重置；真实非本看板业务进程才重置。"""
        cfg = {
            "interval": 600, "lease_days": 7, "private_pools": [], "keepalive": ["keep_alive"],
            "keepalive_cmd": "bash /x/ka.sh", "guard_idle_min": 60, "guard_watch_min": 5,
            "share": {"vram": 0.3, "util": 30, "cpu": 0.3, "mem": 0.3}, "rules": [], "servers": [],
        }
        s = {"id": "s4", "holder": "AA", "ssh": "root@x", "port": 22, "pool": "pub", "guard": True}

        def mk_probe(apps_lines, ps_lines, guard_lines=""):
            return (
                "@@ info\nclock 1700000000\nbtime 1699900000\ntck 100\np1 1000\nnproc 32\n"
                "memlim 137438953472\nmemuse 8589934592\ninact 1073741824\nactf 1073741824\n"
                "@@ gpu\n0, GPU-m0, A100, 0, 40960, 0\n1, GPU-m1, A100, 0, 40960, 0\n"
                "2, GPU-m2, A100, 0, 40960, 0\n3, GPU-m3, A100, 0, 40960, 0\n"
                "@@ util\n0, 0\n0, 0\n1, 0\n1, 0\n2, 0\n2, 0\n3, 0\n3, 0\n"
                "@@ cpu\n0 0 100 1000\n"
                f"@@ apps\n{apps_lines}\n@@ map\n@@ ps\n{ps_lines}\n@@ pss\n@@ ka_groups\n@@ guard\n{guard_lines}\n"
            )

        st = {}
        FL.record(s, mk_probe("", ""), None, cfg, st, T0)
        self.assertEqual(st["idle_cards"], {"0": T0, "1": T0, "2": T0, "3": T0})
        # T0+600：看板自己在卡 0 开启保活（真实 fleet_guard.sh 格式：pgid=50 命中 guard.pgids → ours=True）
        guard_lines = f"start {T0 + 500} 50 {T0 + 7200} board 2000 0:50:2000\nproc 50 2000"
        FL.record(
            s,
            mk_probe("50, 2000, GPU-m0", "50 1 60 00:01:00 1 1024 python train_keep_alive.py", guard_lines),
            None, cfg, st, T0 + 600,
        )
        # 卡 1-3 必须保持原 T0 起点，绝不被看板自开保活清零！
        self.assertTrue(st["sample"]["guard"]["running"])
        self.assertEqual(st["sample"].get("card_non_ours") or [], [])
        self.assertEqual(st["idle_cards"], {"1": T0, "2": T0, "3": T0})
        # T0+1200：真实非本看板业务进程在卡 1 启动 → 其余闲卡 2-3 计时重置到 T0+1200
        FL.record(
            s,
            mk_probe("50, 2000, GPU-m0\n88, 9000, GPU-m1",
                     "50 1 660 00:11:00 1 1024 python train_keep_alive.py\n88 1 10 00:00:10 50 2048 python train.py",
                     guard_lines),
            None, cfg, st, T0 + 1200,
        )
        self.assertEqual(st["sample"]["card_non_ours"], [1])
        self.assertEqual(st["idle_cards"], {"2": T0 + 1200, "3": T0 + 1200})

    def test_collect_multi_gpu_suspended_clock_skew_postprocess_and_tight_shm(self):
        """#107-4a/4b/4c + #108-3：多卡挂起不误报、跨机时钟±20m 折算准确、postprocess 20m 宽限与超时、tight_idle 仍报 shm_small。"""
        now = float(T0)
        cfg = {"id": "pa", "hosts": [{"id": "h4", "label": "h4", "checks": []}, {"id": "h4h", "label": "h4h", "checks": []}],
               "alerts": {"gpu_idle_min": 15, "gpu_idle_util": 5.0, "log_silent_min": 60, "disk_warn_gb": 10}}
        hd4 = {
            "id": "h4", "label": "h4", "ok": True,
            "caps": CAPS.caps_to_dict(CAPS.host_caps(CF.host_defaults({"id": "h4", "ssh": "root@h4", "worker_home": "/data/labmon"}))),
            "gpus": [{"index": i, "uuid": "G%d" % i, "util": 0} for i in range(4)],
            "busy": [{"i": i, "now": 0.0, "m10": 0.0} for i in range(4)],
        }
        hist0 = [{"t": now - 1500 + k * 120, "host": "h4", "ok": True, "busy": [0.0] * 4, "util": [0.0] * 4} for k in range(13)]
        info4 = {"gpus": [{"i": i, "uuid": "G%d" % i} for i in range(4)], "rootfs": {"shm_total": 0.064}}

        # 4a：SIGSTOP 挂起（use.sus_on 或 snap["jobs"] suspended=True）→ 绝不误报 gpu_idle
        st_sus = {"t": now, "info": info4, "running": [
            {"project": "pa", "name": "mp_sus1", "t0": now - 3600, "gpus": ["G0", "G1"], "use": {"sus_on": now - 600}},
            {"project": "pa", "name": "mp_sus2", "t0": now - 3600, "gpus": ["G2", "G3"], "use": {}},
        ]}
        snap_sus = {"hosts": [hd4], "lanes": [{"id": "ln1", "host": "h4", "label": "ln1", "unfinished": 2, "no_gpu": 0}],
                    "jobs": [{"id": "mp_sus2", "lane": "ln1", "host": "h4", "status": "running", "suspended": True}], "alerts": []}
        CL._host_alerts(cfg, snap_sus, {}, hist0, {"hosts": [{"id": "h4", "status": st_sus}]}, now)
        self.assertEqual([a for a in snap_sus["alerts"] if a["key"].startswith("gpu_idle:")], [])

        # 4b：远端时钟快 20 分钟（已死锁 25 分钟）仍精准报警；远端时钟慢 20 分钟（刚跑 1 分钟）不误报
        st_fast = {"t": now + 1200, "info": info4, "running": [{"project": "pa", "name": "mp_fast", "t0": now + 1200 - 1500, "gpus": ["G0", "G1"]}]}
        snap_fast = {"hosts": [hd4], "lanes": [{"id": "ln1", "host": "h4", "label": "ln1", "unfinished": 1, "no_gpu": 0}], "jobs": [], "alerts": []}
        CL._host_alerts(cfg, snap_fast, {}, hist0, {"hosts": [{"id": "h4", "status": st_fast}]}, now)
        self.assertTrue(any(a["key"].startswith("gpu_idle:h4:mp_fast:") for a in snap_fast["alerts"]), snap_fast["alerts"])

        st_slow = {"t": now - 1200, "info": info4, "running": [{"project": "pa", "name": "mp_slow", "t0": now - 1200 - 60, "gpus": ["G0", "G1"]}]}
        snap_slow = {"hosts": [hd4], "lanes": [{"id": "ln1", "host": "h4", "label": "ln1", "unfinished": 1, "no_gpu": 0}], "jobs": [], "alerts": []}
        CL._host_alerts(cfg, snap_slow, {}, hist0, {"hosts": [{"id": "h4", "status": st_slow}]}, now)
        self.assertEqual([a for a in snap_slow["alerts"] if a["key"].startswith("gpu_idle:")], [])

        # #108-3：多卡常驻机 PHASE postprocess 5 分钟内豁免；超 20 分钟硬上限后恢复报警
        st_pp = {"t": now, "info": info4, "running": [{"project": "pa", "name": "mp_post", "t0": now - 3600, "gpus": ["G0", "G1"]}]}
        hst_pp = {}
        snap_pp1 = {"hosts": [hd4], "lanes": [{"id": "ln1", "host": "h4", "label": "ln1", "unfinished": 1, "no_gpu": 0}],
                    "jobs": [{"id": "mp_post", "lane": "ln1", "host": "h4", "status": "running", "phase": "postprocess"}], "alerts": []}
        CL._host_alerts(cfg, snap_pp1, hst_pp, hist0, {"hosts": [{"id": "h4", "status": st_pp}]}, now)
        self.assertEqual([a for a in snap_pp1["alerts"] if a["key"].startswith("gpu_idle:")], [])
        # 25 分钟后超过 20 分钟上限 → 立即报警
        t_late = now + 1500
        hist_late = [{"t": t_late - 1500 + k * 120, "host": "h4", "ok": True, "busy": [0.0] * 4, "util": [0.0] * 4} for k in range(13)]
        snap_pp2 = {"hosts": [hd4], "lanes": snap_pp1["lanes"], "jobs": snap_pp1["jobs"], "alerts": []}
        CL._host_alerts(cfg, snap_pp2, hst_pp, hist_late, {"hosts": [{"id": "h4", "status": dict(st_pp, t=t_late)}]}, t_late)
        self.assertTrue(any(a["key"].startswith("gpu_idle:h4:mp_post:") for a in snap_pp2["alerts"]), snap_pp2["alerts"])

        # 4c：tight_idle=True（按时计费多卡 worker 主机，如 ephemeral+agent，使用真实 caps_to_dict 构造完整字段）仍必须触发 shm_small
        hd4_hr = dict(
            hd4, id="h4h", label="h4h",
            caps=CAPS.caps_to_dict(CAPS.host_caps({"id": "h4h", "ephemeral": True, "transport": "agent"})),
        )
        self.assertEqual(CAPS.caps_of_entry(hd4_hr).runner, "worker")
        self.assertTrue(CAPS.supports(CAPS.caps_of_entry(hd4_hr), "gpu_idle_tight")[0])
        snap_hr = {"hosts": [hd4_hr], "lanes": [{"id": "ln2", "host": "h4h", "label": "ln2", "unfinished": 1, "no_gpu": 0}], "jobs": [], "alerts": []}
        CL._host_alerts(cfg, snap_hr, {}, [], {"hosts": [{"id": "h4h", "status": st_pp}]}, now)
        self.assertTrue(any(a["key"] == "shm_small:h4h" for a in snap_hr["alerts"]), snap_hr["alerts"])

    def test_shared_wait_tier_and_probe_parity_for_xgpu_nofit_no_gpu_and_miss(self):
        """#107-5/#108-5：shared_wait_tier 复用 wait_state；probe 同步降档 xgpu_nofit/no_gpu/no_gpu_darwin/miss，不污染正常等待。"""
        w_wait = {"name": "mp", "code": "xgpu_wait", "why": "独占：等卡 0,1 腾空", "dep": None, "pos": {"n": 1}}
        w_cpu = {"name": "mp", "code": "cpu", "why": "资源不足：需要 4 核", "dep": None, "pos": None}
        for bad_w in (
            {"name": "mp", "code": "xgpu_nofit", "why": "独占：没有放得下的卡（要显存 40 GiB）", "dep": None, "pos": {"n": 1}},
            {"name": "mp", "code": "no_gpu", "why": "看不到 GPU", "dep": None, "pos": {"n": 1}},
            {"name": "mp", "code": "no_gpu_darwin", "why": "本机无可用 GPU", "dep": None, "pos": {"n": 1}},
            {"name": "mp", "code": None, "miss": True, "why": "缺本地文件 /data/a", "dep": None, "pos": None},
        ):
            self.assertLess(WP.shared_wait_tier(w_wait), WP.shared_wait_tier(bad_w), bad_w)
            self.assertLess(WP.shared_wait_tier(w_cpu), WP.shared_wait_tier(bad_w), bad_w)
            self.assertEqual(PR.aggregate_lane_waiting([bad_w, w_wait], shared=True)["wait"], w_wait["why"], bad_w)
            self.assertEqual(PR.aggregate_lane_waiting([bad_w, w_cpu], shared=True)["wait"], w_cpu["why"], bad_w)

    def test_host_pref_yield_for_gpus2_and_zero_side_effects_before_yield(self):
        """#107-7/#108-2：4+2 池中 gpus=2 同样让步 2 卡机；带 needs 共享任务让步时绝不提前触发 stage_bg 或修改 S['holds']。"""
        now = self.hosts.now()
        pol = {"pool": "mix", "pool_hosts": ["h4", "h2"], "claim": [{"pool": "mix"}]}
        w4 = self.hosts.worker("h4")
        write_atomic(Path(w4.p.sched), json.dumps(pol))
        w4.info = {
            "gpus": [{"i": i, "uuid": "G4-%d" % i, "name": "A100", "total": 40960.0, "free": 40960.0} for i in range(4)],
            "mem": {"limit": 128.0, "used": 4.0, "anon": 2.0}, "cpu_quota": 32.0,
        }
        q, = self.hosts.queues({"sq2": ["t2|true   # gpus=2 vram=10 est_min=30 needs=/shared/a.bin"]}, "pa")
        q["shared"] = "mix"
        v2 = {"cards": [[0, 40960, 40960, ""], [1, 40960, 40960, ""]], "ng": 2, "cap": 32.0, "cpu": 32.0,
              "mem": [128.0, 8.0, 140.0], "tags": {}, "cut": None, "jobs": [], "hw_vram": 40.0}
        self.hosts.status(
            "h2", age=1.0, caps=list(self.m.CAPS), shared_pools=["mix"], shared_scope={"mix": None},
            shared_room=v2,
            info={"gpus": [{"i": i, "uuid": "G2-%d" % i, "name": "A100", "total": 40960.0, "free": 40960.0} for i in range(2)],
                  "mem": {"limit": 128.0, "anon": 2.0}, "cpu_quota": 32.0},
            room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[], running=[],
        )
        w4.peer_t = 0
        w4.peers(now, every=0)
        r = self.m.queue_req(q, self.m.job_of("t2", "true   # gpus=2 vram=10 est_min=30 needs=/shared/a.bin"))
        w4.prep(r, now, {})
        S4 = w4.snapshot({})
        S4["holds"][r["key"]] = {"cards": ["G4-0", "G4-1"], "until": now + 600}
        stage_calls = []
        with mock.patch.object(w4, "missing", lambda req: None), \
                mock.patch.object(self.m, "check_needs", lambda req, env: [{"copy": [("/shared/a.bin", "/local/a.bin")]}]), \
                mock.patch.object(w4, "stage_bg", lambda req, cp: stage_calls.append(cp) or "正在拷"):
            res = w4.place(r, S4, launch=lambda req, cs: self.fail("让步时绝不可放行"))
        self.assertIsNotNone(res)
        self.assertIn("少卡机", res[0])
        self.assertNotIn("h2", res[0])
        self.assertFalse(res[1])
        self.assertEqual(stage_calls, [], "让步前绝不可提前触发 stage_bg")
        self.assertIn(r["key"], S4["holds"], "让步前绝不可提前修改 S['holds']")

    def test_vram_card_peak_upgrade_adopt_preserves_floor(self):
        """PR #900 P2-1：worker 升级接管旧任务后显存已释放时，measure 与 _peak_val 均严格保留 vram_peak/ng 下界绝不归零。"""
        now = self.hosts.now()
        # 1) 旧版启动的 2 卡任务，升级接管时仅有 vram_peak=32768 MB、无 vram_card_peak；此刻显存已释放（apps 为空）
        j = {
            "key": "up|j1", "kind": "queue", "project": "pa", "name": "mp_up", "pid": 51001,
            "t0": now - 600, "gpus": ["GPU-r0", "GPU-r1"], "ngpu": 2,
            "use": {"t": now - 10, "vram_peak": 32768.0, "ram_peak": 4.0},
        }
        procs = {51001: {"ppid": 1, "rss": 100 * 1024 * 1024, "ticks": 100, "rchar": 0, "wchar": 0}}
        self.w.measure(j, [51001], procs, [], {"GPU-r0": 0.0, "GPU-r1": 0.0}, {}, [j], now)
        self.assertEqual(j["use"]["vram_peak"], 32768.0)
        self.assertEqual(j["use"]["vram_card_peak"], 16384.0, "无旧 vram_card_peak 时必须保留 vram_peak/ng 下界")

        # 2) 旧版接管时若还带有不均衡 vram_by（24 GiB + 8 GiB = 32 GiB），取 max(32/2, 24) = 24 GiB
        j_uneven = {
            "key": "up|j2", "kind": "queue", "project": "pa", "name": "mp_up2", "pid": 51002,
            "t0": now - 600, "gpus": ["GPU-r0", "GPU-r1"], "ngpu": 2,
            "use": {"t": now - 10, "vram_peak": 32768.0, "vram_by": {"GPU-r0": 24576.0, "GPU-r1": 8192.0}},
        }
        procs2 = {51002: {"ppid": 1, "rss": 100 * 1024 * 1024, "ticks": 100, "rchar": 0, "wchar": 0}}
        self.w.measure(j_uneven, [51002], procs2, [], {"GPU-r0": 0.0, "GPU-r1": 0.0}, {}, [j_uneven], now)
        self.assertEqual(j_uneven["use"]["vram_card_peak"], 24576.0)

        # 3) sched._peak_val 与 estimate 下游第二道数学不变量保险：即使历史行被异常写入 vram_card_peak=0 也不得低估至 vram_peak/ng 以下
        bad_row = usage_row("mp_up", "pa", now - 1200, now, rc="0", gpus=["GPU-r0", "GPU-r1"], vram_peak=32768.0)
        bad_row["vram_card_peak"] = 0.0
        self.assertAlmostEqual(self.m.sched._peak_val(bad_row, "vram_peak"), 16.0, places=3)
        est = self.m.estimate([bad_row], {"project": "pa", "name": "mp_up", "ngpu": 2, "vram": 0.0, "ram": 0.0})
        self.assertAlmostEqual(est["vram"], 17.6, places=2)

    def test_cfs_throttle_two_lanes_compete_single_empty_card_forecast_and_live_parity(self):
        """PR #900 P2-3：2 卡机（GPU 0 忙、GPU 1 空）+ 两条 par=2 清单 CFS 限流期竞争同一张空卡，推演与真放行均仅放 1 条、第 2 条等限流恢复。"""
        self._set_cards([(40960, 40960), (40960, 40960)])
        now = self.hosts.now()
        q1 = dict(self.hosts.queues({"c1": ["# labmon: par=2", "a0|x   # vram=10 est_min=30", "a1|x   # vram=10 est_min=30"]}, "pa")[0], par=2)
        q2 = dict(self.hosts.queues({"c2": ["# labmon: par=2", "b0|x   # vram=10 est_min=30", "b1|x   # vram=10 est_min=30"]}, "pa")[0], par=2)
        for qx in (q1, q2):
            os.makedirs(qx["state"], exist_ok=True)
            self.w.qlists[qx["key"]] = (None, [(n, self.m.hints(c)) for n, c in self.m.list_jobs(qx)])
        k_a0, k_b0 = self.m.run_key(q1, "a0"), self.m.run_key(q2, "b0")
        self.w.running = {
            k_a0: {"key": k_a0, "kind": "queue", "q": q1, "project": "pa", "name": "a0", "t0": now - 60, "est_min": 30.0, "ngpu": 1,
                   "gpus": ["GPU-r0"], "use": {}, "est": {"vram": 10.0, "ram": 2.0, "cpus": 2}, "pid": 21},
            k_b0: {"key": k_b0, "kind": "queue", "q": q2, "project": "pa", "name": "b0", "t0": now - 60, "est_min": 30.0, "ngpu": 1,
                   "gpus": ["GPU-r0"], "use": {}, "est": {"vram": 10.0, "ram": 2.0, "cpus": 2}, "pid": 22},
        }
        self.w.plan_key = None
        th_other = {"since": now - 120, "for": 120, "thr": 40.0, "alert": False,
                    "over": [{"project": "pb", "name": "other_x", "cores": 12.0, "give": 4}], "other": 0.0}
        with mock.patch.object(self.w, "throttle", lambda t: th_other), \
                mock.patch.object(self.w, "local_cards", lambda now=None: (None, "容器在限流：先减线程，不在这台多开车道")):
            # 1) 推演路径：两条清单竞争唯一纯空卡 GPU 1，仅能有 1 条立刻落 GPU 1，另一条必须被拦截至 GPAR_TRANSIENT_S 后
            self.w.forecast([q1, q2], [], {}, now, self.m.POLICY)
            by_lane = {(ln["root"], ln["queue"]): {j["name"]: j for j in ln["jobs"]} for ln in self.w.plan["lanes"]}
            ja1 = by_lane[(q1["root"], q1["jobs"])]["a1"]
            jb1 = by_lane[(q2["root"], q2["jobs"])]["b1"]
            imm = [x for x in (ja1, jb1) if x["t0"] <= now + 1]
            delayed = [x for x in (ja1, jb1) if x["t0"] >= now + self.m.GPAR_TRANSIENT_S - 1]
            self.assertEqual(len(imm), 1, f"限流期仅 1 张空卡时推演最多立刻放 1 条：{ja1}, {jb1}")
            self.assertEqual(imm[0]["gpus"], [1])
            self.assertEqual(len(delayed), 1, f"空卡被占后另一条清单须等限流恢复窗：{ja1}, {jb1}")

            # 2) 真放行同 tick 顺序验证：a1 放行占走 GPU 1 后，b1 立刻被 par_gate 拦截
            r_a1 = self.m.queue_req(q1, self.m.job_of("a1", "x   # vram=10 est_min=30"))
            r_b1 = self.m.queue_req(q2, self.m.job_of("b1", "x   # vram=10 est_min=30"))
            self.assertEqual(self.w.par_gate(r_a1, now), ([1], None))
            k_a1 = self.m.run_key(q1, "a1")
            self.w.running[k_a1] = {"key": k_a1, "kind": "queue", "q": q1, "project": "pa", "name": "a1", "t0": now, "gpus": ["GPU-r1"], "pid": 23}
            self.assertIsNone(self.w.par_gate(r_b1, now)[0])
            self.assertIn("限流", self.w.par_gate(r_b1, now)[1])

            self._assert_empty_card_reused(now)

    def _assert_empty_card_reused(self, now):
        # 3) #115 回归：4 卡机（GPU 0 忙、GPU 1 有 600MB non-busy unacct 底噪、GPU 2-3 全空），par=4 限流期内
        #    g1(1m)/g2(30m)/g3(30m) 在 t=0 铺满卡 1/2/3；t=+60s g1 完赛腾出卡 1 时，g4 须立即续落卡 1（不被负 base_slots 吃掉拖到 +600s）
        self._set_cards([(40960, 40960), (40960, 40360), (40960, 40960), (40960, 40960)])
        self.w.other["vram"] = {"GPU-r1": 600.0}
        self.w.other["unacct"] = {"GPU-r1": {"mb": 600.0, "deduct": 600.0, "busy": False, "why": "桌面底噪"}}
        q4 = dict(self.hosts.queues({"c4": [
            "# labmon: par=4",
            "g0|x   # vram=10 est_min=30",
            "g1|x   # vram=10 est_min=1",
            "g2|x   # vram=10 est_min=30",
            "g3|x   # vram=10 est_min=30",
            "g4|x   # vram=10 est_min=30",
        ]}, "pa")[0], par=4)
        os.makedirs(q4["state"], exist_ok=True)
        self.w.qlists[q4["key"]] = (None, [(n, self.m.hints(c)) for n, c in self.m.list_jobs(q4)])
        k_g0 = self.m.run_key(q4, "g0")
        self.w.running = {
            k_g0: {"key": k_g0, "kind": "queue", "q": q4, "project": "pa", "name": "g0", "t0": now - 60, "est_min": 30.0, "ngpu": 1,
                   "gpus": ["GPU-r0"], "use": {}, "est": {"vram": 10.0, "ram": 2.0, "cpus": 2}, "pid": 31},
        }
        self.w.plan_key = None
        r_g1 = self.m.queue_req(q4, self.m.job_of("g1", "x   # vram=10 est_min=1"))
        self.assertEqual(self.w.par_gate(r_g1, now), ([1, 2, 3], None))
        self.w.forecast([q4], [], {}, now, self.m.POLICY)
        jobs4 = {j["name"]: j for ln in self.w.plan["lanes"] if ln["root"] == q4["root"] for j in ln["jobs"]}
        for nm in ("g1", "g2", "g3"):
            self.assertLessEqual(jobs4[nm]["t0"], now + 1, f"{nm} 应立落含 non-busy 底噪的纯空卡：{jobs4}")
        self.assertEqual(sorted(jobs4[nm]["gpus"][0] for nm in ("g1", "g2", "g3")), [1, 2, 3])
        self.assertLessEqual(jobs4["g4"]["t0"], now + 62, f"g1 60s 结束腾出纯空卡后 g4 必须立续，绝不可拖到 +600s：{jobs4['g4']}")
        self.assertEqual(jobs4["g4"]["gpus"], jobs4["g1"]["gpus"])

    def test_collect_same_name_jobs_across_lists_isolated_state_and_alerts(self):
        """PR #900 R2 P2-2（切面 B）：同机两条清单运行同名任务同秒启动（一者 postprocess/挂起、另一者 running 低载）绝不串台覆盖。"""
        now = float(T0)
        cfg = {"id": "pa", "hosts": [{"id": "h4", "label": "h4", "checks": []}],
               "alerts": {"gpu_idle_min": 15, "gpu_idle_util": 5.0, "log_silent_min": 60, "disk_warn_gb": 10}}
        hd4 = {
            "id": "h4", "label": "h4", "ok": True,
            "caps": CAPS.caps_to_dict(CAPS.host_caps(CF.host_defaults({"id": "h4", "ssh": "root@h4", "worker_home": "/data/labmon"}))),
            "gpus": [{"index": i, "uuid": "G%d" % i, "util": 0} for i in range(4)],
            "busy": [{"i": i, "now": 0.0, "m10": 0.0} for i in range(4)],
        }
        info4 = {"gpus": [{"i": i, "uuid": "G%d" % i} for i in range(4)]}
        lanes = [
            {"id": "ln_a", "host": "h4", "label": "车道A", "root": "/work/a", "queue": "jobs/q.txt", "unfinished": 1, "no_gpu": 0},
            {"id": "ln_b", "host": "h4", "label": "车道B", "root": "/work/b", "queue": "jobs/q.txt", "unfinished": 1, "no_gpu": 0},
        ]
        # 两条不同清单运行同名 train、同一秒启动（t0 相同）：ln_a 处于 postprocess，ln_b 处于正常 running 且全卡低载
        st0 = {"t": now, "info": info4, "running": [
            {"project": "pa", "name": "train", "root": "/work/a", "queue": "jobs/q.txt", "t0": now - 3000, "gpus": ["G0", "G1"], "use": {}},
            {"project": "pa", "name": "train", "root": "/work/b", "queue": "jobs/q.txt", "t0": now - 3000, "gpus": ["G2", "G3"], "use": {}},
        ]}
        jobs_snap = [
            {"id": "train", "lane": "ln_a", "host": "h4", "status": "running", "phase": "postprocess"},
            {"id": "train", "lane": "ln_b", "host": "h4", "status": "running", "phase": "running"},
        ]
        hst = {}
        # 连续采集 50 分钟（每 10 分钟一拍，含 t=now 与 t=now+1500/3000）：
        # 第 1 拍（t=now）：ln_a 在 postprocess 宽限内不报，ln_b 持续低载超 15m 立刻报警！
        hist_now = [{"t": now - 1500 + k * 120, "host": "h4", "ok": True, "busy": [0.0] * 4, "util": [0.0] * 4} for k in range(13)]
        snap1 = {"hosts": [hd4], "lanes": lanes, "jobs": jobs_snap, "alerts": []}
        CL._host_alerts(cfg, snap1, hst, hist_now, {"hosts": [{"id": "h4", "status": st0}]}, now)
        idle1 = [a["key"] for a in snap1["alerts"] if a["key"].startswith("gpu_idle:")]
        self.assertEqual(len(idle1), 1, f"ln_b 应独立报警、ln_a 在 postprocess 宽限内豁免：{idle1}")
        self.assertIn("ln_b", idle1[0])

        # 25 分钟后（超 postprocess 20 分钟硬上限）：ln_a 与 ln_b 均报警且拥有各自独立的告警键（绝不覆盖！）
        t2 = now + 1500
        hist2 = [{"t": t2 - 1500 + k * 120, "host": "h4", "ok": True, "busy": [0.0] * 4, "util": [0.0] * 4} for k in range(13)]
        snap2 = {"hosts": [hd4], "lanes": lanes, "jobs": jobs_snap, "alerts": []}
        CL._host_alerts(cfg, snap2, hst, hist2, {"hosts": [{"id": "h4", "status": dict(st0, t=t2)}]}, t2)
        idle2 = [a["key"] for a in snap2["alerts"] if a["key"].startswith("gpu_idle:")]
        self.assertEqual(len(idle2), 2, f"超 20m 上限后两条同名清单须各自独立报警：{idle2}")
        self.assertEqual(len(set(idle2)), 2)
        self.assertTrue(any("ln_a" in k for k in idle2) and any("ln_b" in k for k in idle2), idle2)

        # 同模式衍生：ln_a 挂起（suspended=True）而 ln_b 在 snap["jobs"] 中缺席时，ln_b 绝不可误借 ln_a 的 suspended=True 逃避报警！
        hst_sus = {}
        snap_sus = {"hosts": [hd4], "lanes": lanes,
                    "jobs": [{"id": "train", "lane": "ln_a", "host": "h4", "status": "running", "suspended": True}],
                    "alerts": []}
        CL._host_alerts(cfg, snap_sus, hst_sus, hist_now, {"hosts": [{"id": "h4", "status": st0}]}, now)
        idle_sus = [a["key"] for a in snap_sus["alerts"] if a["key"].startswith("gpu_idle:")]
        self.assertEqual(len(idle_sus), 1, f"ln_a 挂起绝不可经裸名回退误盖 ln_b：{idle_sus}")
        self.assertIn("ln_b", idle_sus[0])

    def test_forecast_plan_key_invalidates_on_throttle_attribution_and_ext_card_change(self):
        """PR #900 R2 P2-3（切面 C）：持续 CFS 限流期间归因切换（别项→本车道）或外部进程占空卡时，plan_key 必须当轮失效重推。"""
        self._set_cards([(40960, 40960), (40960, 40960)])
        now = self.hosts.now()
        q = dict(self.hosts.queues({"pk": ["# labmon: par=2", "j0|x   # vram=10 est_min=30", "j1|x   # vram=10 est_min=30"]}, "pa")[0], par=2)
        os.makedirs(q["state"], exist_ok=True)
        self.w.qlists[q["key"]] = (None, [(n, self.m.hints(c)) for n, c in self.m.list_jobs(q)])
        k_j0 = self.m.run_key(q, "j0")
        self.w.running = {
            k_j0: {"key": k_j0, "kind": "queue", "q": q, "project": "pa", "name": "j0", "t0": now - 60, "est_min": 30.0, "ngpu": 1,
                   "gpus": ["GPU-r0"], "use": {}, "est": {"vram": 10.0, "ram": 2.0, "cpus": 2}, "pid": 41},
        }
        self.w.plan_key = None
        th_box = [{"since": now - 120, "for": 120, "thr": 40.0, "alert": False,
                   "over": [{"project": "pb", "name": "other_x", "cores": 12.0, "give": 4}], "other": 0.0}]
        with mock.patch.object(self.w, "throttle", lambda t: th_box[0]), \
                mock.patch.object(self.w, "local_cards", lambda now=None: (None, "容器在限流：先减线程，不在这台多开车道")):
            # 第 1 轮（别项超核）：允许借纯空卡 GPU 1，j1 在 t=now 开跑
            self.w.forecast([q], [], {}, now, self.m.POLICY)
            j1_a = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}["j1"]
            self.assertLessEqual(j1_a["t0"], now + 1)
            k1 = self.w.plan_key

            # 10 秒后（远未到 FORECAST_EVERY=120s），超核归因切换为本清单 j0 → plan_key 必须失效当轮重推并推迟 j1 至 +600s！
            now10 = self.hosts.advance(10.0)
            th_box[0] = {"since": now - 120, "for": 130, "thr": 45.0, "alert": False,
                         "over": [{"project": "pa", "name": "j0", "cores": 12.0, "give": 4}], "other": 0.0}
            self.w.forecast([q], [], {}, now10, self.m.POLICY)
            self.assertNotEqual(self.w.plan_key, k1, "CFS 归因变化必须使 plan_key 失效当轮重推")
            j1_b = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}["j1"]
            self.assertGreaterEqual(j1_b["t0"], now10 + self.m.GPAR_TRANSIENT_S - 1)

            # 归因切回别项超核，但同机外部进程 gp(owner='other') 突然占走空卡 GPU 1 → 同样当轮重推拦截！
            now20 = self.hosts.advance(10.0)
            th_box[0] = {"since": now - 120, "for": 140, "thr": 40.0, "alert": False,
                         "over": [{"project": "pb", "name": "other_x", "cores": 12.0, "give": 4}], "other": 0.0}
            self.w.forecast([q], [], {}, now20, self.m.POLICY)
            j1_c = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}["j1"]
            self.assertLessEqual(j1_c["t0"], now20 + 1)
            k3 = self.w.plan_key

            now30 = self.hosts.advance(10.0)
            self.w.gp = [{"hpid": 7777, "uuid": "GPU-r1", "mb": 8192.0, "owner": "other"}]
            self.w.other["vram"] = {"GPU-r1": 8192.0}
            self.w.forecast([q], [], {}, now30, self.m.POLICY)
            self.assertNotEqual(self.w.plan_key, k3, "空卡被外部进程占用时 plan_key 必须当轮失效重推")
            j1_d = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}["j1"]
            self.assertGreaterEqual(j1_d["t0"], now30 + self.m.GPAR_TRANSIENT_S - 1)

    def test_zero_mb_other_gpu_proc_blocks_cfs_exempt_in_live_and_forecast_and_plan_key(self):
        """PR #900 R4 P1-1（模式 A）：两卡机 GPU 1 存在 owner='other', mb=0 外部进程时，真实 par_gate 与推演 forecast 均拒绝 CFS 空卡豁免且 plan_key 当轮失效。"""
        self._set_cards([(40960, 40960), (40960, 40960)])
        now = self.hosts.now()
        q = dict(self.hosts.queues({"zmb": ["# labmon: par=2", "j0|x   # vram=10 est_min=30", "j1|x   # vram=10 est_min=30"]}, "pa")[0], par=2)
        os.makedirs(q["state"], exist_ok=True)
        self.w.qlists[q["key"]] = (None, [(n, self.m.hints(c)) for n, c in self.m.list_jobs(q)])
        k_j0 = self.m.run_key(q, "j0")
        self.w.running = {
            k_j0: {"key": k_j0, "kind": "queue", "q": q, "project": "pa", "name": "j0", "t0": now - 60, "est_min": 30.0, "ngpu": 1,
                   "gpus": ["GPU-r0"], "use": {}, "est": {"vram": 10.0, "ram": 2.0, "cpus": 2}, "pid": 61},
        }
        self.w.gp = []
        self.w.other["vram"] = {}
        self.w.plan_key = None
        th_other = {"since": now - 120, "for": 120, "thr": 40.0, "alert": False,
                    "over": [{"project": "pb", "name": "other_x", "cores": 12.0, "give": 4}], "other": 0.0}
        r_j1 = self.m.queue_req(q, self.m.job_of("j1", "x   # vram=10 est_min=30"))
        with mock.patch.object(self.w, "throttle", lambda t: th_other), \
                mock.patch.object(self.w, "local_cards", lambda now=None: (None, "容器在限流：先减线程，不在这台多开车道")):
            # 1) 初始无外部进程：真放行与推演一致放行至纯空 GPU 1
            self.assertEqual(self.w.par_gate(r_j1, now), ([1], None))
            self.w.forecast([q], [], {}, now, self.m.POLICY)
            j1_a = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}["j1"]
            self.assertEqual(j1_a["gpus"], [1])
            self.assertLessEqual(j1_a["t0"], now + 1)
            k1 = self.w.plan_key

            # 2) 10 秒后 GPU 1 出现 mb=0 的 owner="other" 外部进程（other["vram"] 仍为 0）→ 真放行、推演与 plan_key 必须一致拦截！
            now10 = self.hosts.advance(10.0)
            self.w.gp = [{"hpid": 8888, "uuid": "GPU-r1", "mb": 0.0, "owner": "other"}]
            self.assertIsNone(self.w.par_gate(r_j1, now10)[0])
            self.assertIn("限流", self.w.par_gate(r_j1, now10)[1])
            snap10 = self.w.snapshot({}, now=now10)
            self.assertIn("GPU-r1", snap10.get("ext_busy") or set())
            self.assertEqual(self.m.idle_gpu_cards(snap10, min_cards=2), [])
            sim10 = self.m.sim_snapshot(snap10, None)
            self.assertEqual(self.m.idle_gpu_cards(sim10, min_cards=2), [])
            # 嵌套 sim_snapshot（shadow 推演）必须幂等保留 ext_busy
            self.assertEqual(self.m.idle_gpu_cards(self.m.sim_snapshot(sim10, None), min_cards=2), [])
            self.w.forecast([q], [], {}, now10, self.m.POLICY)
            self.assertNotEqual(self.w.plan_key, k1, "零显存外部进程上卡必须使 plan_key 失效当轮重推")
            j1_b = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}["j1"]
            self.assertGreaterEqual(j1_b["t0"], now10 + self.m.GPAR_TRANSIENT_S - 1,
                                    f"GPU 1 有 mb=0 外部进程时推演绝不可提前排入：{j1_b}")

            # 3) 再过 10 秒外部进程退出：plan_key 立即失效且推演恢复放行至纯空 GPU 1
            now20 = self.hosts.advance(10.0)
            k2 = self.w.plan_key
            self.w.gp = []
            self.w.forecast([q], [], {}, now20, self.m.POLICY)
            self.assertNotEqual(self.w.plan_key, k2)
            j1_c = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}["j1"]
            self.assertEqual(j1_c["gpus"], [1])
            self.assertLessEqual(j1_c["t0"], now20 + 1)

            self._assert_raw_snapshot_external_load()

            self._assert_external_process_on_busy_card(k_j0, q)

    def _assert_raw_snapshot_external_load(self):
        # 4) 仅含 cards[].other 且未预填 ext_busy 的原始快照：idle_gpu_cards(S) 与 idle_gpu_cards(sim_snapshot(S)) 恒一致
        raw_s = {
            "cards": [
                {"i": 0, "uuid": "GPU-r0", "total": 40960.0, "free": 30960.0, "other": 10000.0, "keep": 0.0, "ka": False},
                {"i": 1, "uuid": "GPU-r1", "total": 40960.0, "free": 40960.0, "other": 0.0, "keep": 0.0, "ka": False},
            ],
            "jobs": [], "ext": [], "gp": [], "holds": {}, "gholds": {}, "owner": set(), "unacct": set(), "unacct_info": {},
        }
        self.assertEqual(self.m.idle_gpu_cards(raw_s, min_cards=2), [1])
        self.assertEqual(self.m.idle_gpu_cards(self.m.sim_snapshot(raw_s, None), min_cards=2), [1])

    def _assert_external_process_on_busy_card(self, k_j0, q):
        # 5) 在跑卡（两卡皆在跑，idle_gpu_cards==[]）上 60s 后腾空的 GPU 0 落入 owner="other", mb=0 外部进程时，
        #    plan_key 必须经 gpar_ext_busy 当轮失效，把原本 +60s 接盘的 j1 延后至 GPAR_TRANSIENT_S 后
        now30 = self.hosts.advance(10.0)
        q_pb = self.hosts.queues({"pb_short": ["other_x|x   # vram=10 est_min=1"]}, "pb")[0]
        os.makedirs(q_pb["state"], exist_ok=True)
        k_pb = self.m.run_key(q_pb, "other_x")
        self.w.running = {
            k_pb: {"key": k_pb, "kind": "queue", "q": q_pb, "project": "pb", "name": "other_x", "t0": now30, "est_min": 1.0, "ngpu": 1,
                   "gpus": ["GPU-r0"], "use": {}, "est": {"vram": 10.0, "ram": 2.0, "cpus": 2}, "pid": 62},
            k_j0: {"key": k_j0, "kind": "queue", "q": q, "project": "pa", "name": "j0", "t0": now30 - 60, "est_min": 30.0, "ngpu": 1,
                   "gpus": ["GPU-r1"], "use": {}, "est": {"vram": 10.0, "ram": 2.0, "cpus": 2}, "pid": 61},
        }
        self.w.gp = []
        self.w.plan_key = None
        self.w.forecast([q], [], {}, now30, self.m.POLICY)
        k3 = self.w.plan_key
        j1_d = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}["j1"]
        self.assertLess(j1_d["t0"] - now30, 120, f"pb 任务 60s 结束后应触发动态空卡豁免：{j1_d}")

        now40 = self.hosts.advance(10.0)
        self.w.gp = [{"hpid": 8889, "uuid": "GPU-r0", "mb": 0.0, "owner": "other"}]
        self.w.forecast([q], [], {}, now40, self.m.POLICY)
        self.assertNotEqual(self.w.plan_key, k3, "在跑卡上出现零显存外部进程必须使 plan_key 失效当轮重推")
        j1_e = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}["j1"]
        self.assertGreaterEqual(j1_e["t0"], now40 + self.m.GPAR_TRANSIENT_S - 1,
                                f"在跑卡 GPU 0 有 mb=0 外部进程时，pb 结束后不可误触发空卡豁免：{j1_e}")

    def test_slot_reqs_upgrade_adopt_preserves_legacy_excl_none_and_avoids_void(self):
        """PR #900 R4 P1-2（模式 B）：升级接管旧版已放行的 excl=None 双卡单元时严格保留 excl=None 不被 void_check 误杀；未放行新申请仍默认 excl='gpu'。"""
        self._set_cards([(40960, 40960)] * 2)
        os.makedirs(self.m.SLOTS, exist_ok=True)
        now = self.hosts.now()
        # 1) 旧版 worker 放行的双卡拼卡单元（.req excl=None，旧 .ok 无 excl，status.json 中 excl=None）
        rid_old = "legacy-2g-slot"
        base_old = Path(self.m.SLOTS) / rid_old
        (base_old.with_suffix(".req")).write_text(json.dumps({
            "pid": 71001, "project": "pa", "name": "mp_slot", "gpus": 2, "vram": 10.0, "ram": 4.0, "excl": None, "cmd": "python run.py",
        }), encoding="utf-8")
        (base_old.with_suffix(".ok")).write_text(json.dumps({"gpus": ["GPU-r0", "GPU-r1"], "t": now - 120}), encoding="utf-8")

        # 2) 尚未放行的新双卡申请（无 .ok，.req excl=None）→ 必须应用新默认 excl="gpu"
        rid_new = "pending-2g-slot"
        base_new = Path(self.m.SLOTS) / rid_new
        (base_new.with_suffix(".req")).write_text(json.dumps({
            "pid": 71002, "project": "pa", "name": "new_slot", "gpus": 2, "vram": 10.0, "ram": 4.0, "excl": None, "cmd": "python run2.py",
        }), encoding="utf-8")

        # 3) 升级后新 worker 接管（prev 含旧状态 excl=None）
        w2 = self.hosts.worker("t")
        w2.info = self.w.info
        w2.prev = {(None, None, "mp_slot", 71001): {"kind": "slot", "name": "mp_slot", "pid": 71001, "excl": None, "gpus": ["GPU-r0", "GPU-r1"],
                                                      "use": {"gpu_s": 12, "gpu_t": now - 10}}}
        with mock.patch.object(self.m, "cmdline", lambda p: "python run.py" if p in (71001, 71002) else None), \
                mock.patch.object(self.m, "pstart", lambda p: 1001):
            pending = w2.slot_reqs()
        j_old = w2.running["slot:" + rid_old]
        w2.gpu_sample(now)
        self.assertEqual(j_old["use"]["gpu_s"], 17)
        self.assertIsNone(j_old["excl"], "升级接管已放行旧双卡单元必须保留原 excl=None")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["excl"], "gpu", "未放行的新双卡单元申请必须仍默认 excl='gpu'")

        # 同卡存在合法拼卡的另一单卡任务：连续 3 轮 void_check 绝不可误杀被接管的旧双卡单元
        peer_job = {"key": "p|j", "kind": "queue", "project": "pb", "name": "co_job", "pid": 71003,
                    "t0": now - 60, "gpus": ["GPU-r0"], "use": {}, "excl": None}
        w2.running[peer_job["key"]] = peer_job
        void_calls = []
        with mock.patch.object(w2, "void_job", lambda j, why: void_calls.append((j["name"], why))):
            for _ in range(3):
                w2.void_check([j_old, peer_job], {id(j_old): {"GPU-r0", "GPU-r1"}, id(peer_job): {"GPU-r0"}}, [], None)
        self.assertEqual(void_calls, [], f"接管的 excl=None 旧双卡单元绝不可被 void_check 误杀：{void_calls}")

        self._assert_slot_grant_exclusivity(now, rid_old)

    def _assert_slot_grant_exclusivity(self, now, rid_old):
        # 4) 衍生保护：即使 status.json 丢失（prev 为空），旧 worker 放行（.ok 无 excl 键）的 excl=None 单元也保留 excl=None；
        #    而新版 grant() 写入 .ok 带 "excl": "gpu" 时，丢了 status.json 仍精准还原 excl="gpu"
        w3 = self.hosts.worker("t")
        w3.info = self.w.info
        w3.prev = {}
        rid_v2 = "v2-2g-slot"
        base_v2 = Path(self.m.SLOTS) / rid_v2
        (base_v2.with_suffix(".req")).write_text(json.dumps({
            "pid": 71004, "project": "pa", "name": "v2_slot", "gpus": 2, "vram": 10.0, "ram": 4.0, "excl": None, "cmd": "python run3.py",
        }), encoding="utf-8")
        (base_v2.with_suffix(".ok")).write_text(json.dumps({"gpus": ["GPU-r0", "GPU-r1"], "excl": "gpu", "t": now - 30}), encoding="utf-8")
        with mock.patch.object(self.m, "cmdline", lambda p: "python" if p in (71001, 71002, 71004) else None), \
                mock.patch.object(self.m, "pstart", lambda p: 1001):
            w3.slot_reqs()
        self.assertIsNone(w3.running["slot:" + rid_old]["excl"], "旧 .ok 无 excl 且 status 丢失时仍保留 excl=None 防误杀")
        self.assertTrue(w3.running["slot:" + rid_old]["share_gpu"])
        self.assertEqual(w3.running["slot:" + rid_v2]["excl"], "gpu", "新版 .ok 显式记 excl='gpu' 时丢状态仍精准恢复")

        # 5) 新版 grant() 落盘 .ok 必须记录 excl，且队列 adopt() 同样保留旧版 excl=None 并同步 share_gpu=True
        r_grant = self.m.new_req("slot", "slot:gr-2g", "pa", "gr_slot", id="gr-2g", pid=71005, ngpu=2,
                                 est={"vram": 10.0, "ram": 4.0, "cpus": 2})
        with mock.patch.object(self.m, "pstart", lambda p: 2001):
            w3.grant(r_grant, self.w.info["gpus"])
        ok_written = json.loads((Path(self.m.SLOTS) / "gr-2g.ok").read_text(encoding="utf-8"))
        self.assertEqual(ok_written.get("excl"), "gpu")
        q_leg = self.hosts.queues({"leg_mp": ["mp_q|python run.py   # gpus=2 vram=10"]}, "pa")[0]
        os.makedirs(q_leg["state"], exist_ok=True)
        w4 = self.hosts.worker("t")
        w4.info = self.w.info
        w4.prev = {(q_leg["root"], q_leg["jobs"], "mp_q", 71006): {"kind": "queue", "name": "mp_q", "pid": 71006, "excl": None, "gpus": ["GPU-r0", "GPU-r1"], "use": {}}}
        with mock.patch.object(self.m, "alive", lambda pid, *a, **kw: pid == 71006), \
                mock.patch.object(self.m, "pstart", lambda p: 3001):
            w4.adopt(q_leg, ("mp_q", 71006, now - 60, "t"))
        j_q = next(iter(w4.running.values()))
        self.assertIsNone(j_q["excl"], "队列 adopt 升级接管旧版 excl=None 双卡任务必须保留 excl=None")
        self.assertTrue(j_q["share_gpu"])

    def test_cfs_throttle_mixed_cpu_gpu_window_does_not_truncate_eligible_gpu_row(self):
        """PR #900 R5 P2（4850451763）：2 卡 par=4 且 GPU 0 在跑、后续 [cpu1, cpu2, gpu1, gpu2] 混排时，
        CFS 空卡豁免保留完整并行候选窗口，真实放行与推演一致立即放 gpu1 上 GPU 1，且 cpu1/cpu2/gpu2 均不误放、不超 par。"""
        self._set_cards([(40960, 40960), (40960, 40960)])
        now = self.hosts.now()
        q = dict(self.hosts.queues({"mix": [
            "# labmon: par=4",
            "j0|x   # vram=10 est_min=30",
            "cpu1|x   # gpus=0 ram=1 cpus=1 est_min=5",
            "cpu2|x   # gpus=0 ram=1 cpus=1 est_min=5",
            "gpu1|x   # gpus=1 vram=10 est_min=20",
            "gpu2|x   # gpus=1 vram=10 est_min=20",
        ]}, "pa")[0], par=4)
        os.makedirs(q["state"], exist_ok=True)
        self.w.qlists[q["key"]] = (None, [(n, self.m.hints(c)) for n, c in self.m.list_jobs(q)])
        k_j0 = self.m.run_key(q, "j0")
        self.w.running = {
            k_j0: {"key": k_j0, "kind": "queue", "q": q, "project": "pa", "name": "j0", "t0": now - 60, "est_min": 30.0, "ngpu": 1,
                   "gpus": ["GPU-r0"], "use": {}, "est": {"vram": 10.0, "ram": 2.0, "cpus": 2}, "pid": 81},
        }
        self.w.gp = []
        self.w.other["vram"] = {}
        self.w.plan_key = None
        th_other = {"since": now - 120, "for": 120, "thr": 40.0, "alert": False,
                    "over": [{"project": "pb", "name": "other_x", "cores": 12.0, "give": 4}], "other": 0.0}
        with mock.patch.object(self.w, "throttle", lambda t: th_other), \
                mock.patch.object(self.w, "local_cards", lambda now=None: (None, "容器在限流：先减线程，不在这台多开车道")):
            # 1) 真实 next_jobs + par_gate：返回 [cpu1, cpu2, gpu1]（3 格），仅 gpu1 获纯空 GPU 1 放行，cpu1/cpu2 仍被限流拦截
            next_rows = self.m.next_jobs(q, {"j0"})
            self.assertEqual([j["name"] for j in next_rows], ["cpu1", "cpu2", "gpu1"])
            for jr in next_rows[:2]:
                self.assertIsNone(self.w.par_gate(self.m.queue_req(q, jr), now)[0])
            self.assertEqual(self.w.par_gate(self.m.queue_req(q, next_rows[2]), now), ([1], None))

            # 2) 推演必须与真实放行完全同构：gpu1 立即排上 GPU 1；cpu1/cpu2/gpu2 均不早于恢复窗 GPAR_TRANSIENT_S
            self.w.forecast([q], [], {}, now, self.m.POLICY)
            by_name = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
            self.assertEqual(by_name["gpu1"]["gpus"], [1])
            self.assertLessEqual(by_name["gpu1"]["t0"], now + 1, f"混排在 CPU 行之后的 gpu1 必须立即上纯空 GPU 1：{by_name}")
            for blocked_nm in ("cpu1", "cpu2", "gpu2"):
                self.assertGreaterEqual(by_name[blocked_nm]["t0"], now + self.m.GPAR_TRANSIENT_S - 1,
                                        f"{blocked_nm} 限流期不可提前误放：{by_name[blocked_nm]}")

            self._assert_empty_cards_respect_par(now)

    def _assert_empty_cards_respect_par(self, now):
        # 3) 多空卡且 par=2 上限：4 卡机 3 张空卡但 par=2 仅剩 1 格，绝不可超 par 放两张卡
        self._set_cards([(40960, 40960)] * 4)
        q2 = dict(self.hosts.queues({"mix_par2": [
            "# labmon: par=2",
            "a0|x   # vram=10 est_min=30",
            "a1|x   # gpus=1 vram=10 est_min=20",
            "a2|x   # gpus=1 vram=10 est_min=20",
        ]}, "pa")[0], par=2)
        os.makedirs(q2["state"], exist_ok=True)
        self.w.qlists[q2["key"]] = (None, [(n, self.m.hints(c)) for n, c in self.m.list_jobs(q2)])
        k_a0 = self.m.run_key(q2, "a0")
        self.w.running = {
            k_a0: {"key": k_a0, "kind": "queue", "q": q2, "project": "pa", "name": "a0", "t0": now - 60, "est_min": 30.0, "ngpu": 1,
                   "gpus": ["GPU-r0"], "use": {}, "est": {"vram": 10.0, "ram": 2.0, "cpus": 2}, "pid": 82},
        }
        self.w.plan_key = None
        self.w.forecast([q2], [], {}, now, self.m.POLICY)
        by_a = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        self.assertLessEqual(by_a["a1"]["t0"], now + 1)
        self.assertGreaterEqual(by_a["a2"]["t0"], now + 20 * 60 - 60, f"par=2 上限不可突破：{by_a}")

    def test_unified_arm_kill_contract_across_begin_stop_void_and_orphan(self):
        """PR #900 R5 P1（4850451684）：begin_kill（kill/orphan）、stop_job（stop）与 void_job（void）全部经唯一 _arm_kill 登记一致契约。"""
        now = self.hosts.now()
        expected_keys = {"kind", "requeue", "by", "t_term", "mono_term", "t_kill", "pid", "pstart"}
        j_kill = {"key": "k1", "kind": "queue", "project": "pa", "name": "j_kill", "pid": 9101, "stop": "term"}
        j_orph = {"key": "k2", "kind": "queue", "project": "pa", "name": "j_orph", "pid": 9102, "stop": "term"}
        j_stop = {"key": "k3", "kind": "queue", "project": "pa", "name": "j_stop", "pid": 9103, "stop": "term"}
        j_void = {"key": "k4", "kind": "queue", "project": "pa", "name": "j_void", "pid": 9104, "stop": "boundary"}
        with mock.patch.object(self.w, "_arm_kill", wraps=self.w._arm_kill) as arm_spy, \
                mock.patch.object(self.w, "send_signal", lambda j, sig: None), \
                mock.patch.object(self.w, "send_stop", lambda j, mode: True), \
                mock.patch.object(self.m, "pstart", lambda p: p * 10):
            self.assertTrue(self.w.begin_kill(j_kill, False, "alice", now, kind="kill"))
            self.assertTrue(self.w.begin_kill(j_orph, False, "worker", now, kind="orphan"))
            self.w.stop_job(j_stop)
            self.w.void_job(j_void, "同卡出现外部进程")
            self.assertEqual(arm_spy.call_count, 4, "全部 4 条终止/清理路径必须统一经唯一 _arm_kill 登记 j['killing']")
        for j, exp_kind, exp_req, exp_stop in (
            (j_kill, "kill", False, True),
            (j_orph, "orphan", False, False),
            (j_stop, "stop", True, True),
            (j_void, "void", True, True),
        ):
            ki = j.get("killing")
            self.assertIsInstance(ki, dict)
            self.assertEqual(set(ki.keys()), expected_keys)
            self.assertEqual((ki["kind"], ki["requeue"], ki["pid"], ki["pstart"], ki["t_kill"]),
                             (exp_kind, exp_req, j["pid"], j["pid"] * 10, None))
            self.assertEqual(bool(j.get("stopping")), exp_stop)

    def test_keepalive_non_busy_unacct_noise_does_not_block_real_other_vram_still_blocks(self):
        """PR #900 R5 唯一实现专项终审（#142）：600 MB busy=False 非活跃未归因底噪绝不阻断拉起保活，真实外部显存 >= 512 MB 或 busy=True 仍阻断。"""
        self._set_cards([(40960, 40960), (40960, 40960)])
        ka_dir = Path(self.m.HOME) / "ka_reg_noise"
        ka_dir.mkdir(parents=True, exist_ok=True)
        self.w.ka_reg = str(ka_dir)
        self.w.running = {}
        self.w.gp = []
        self.w.ka_idle_by = {}
        self.w.ka_why_by = {}
        self.w.ka_mine = None
        started_calls = []

        def fake_ka(act, gpus=None):
            if act == "running":
                return subprocess.CompletedProcess([], 1, "", "")
            if act == "start":
                started_calls.append(gpus)
            return subprocess.CompletedProcess([], 0, "", "")

        with mock.patch.object(self.w, "ka", fake_ka), \
                mock.patch.object(self.w, "ka_others", lambda: []), \
                mock.patch.object(self.w, "ka_mark", lambda gpus: None), \
                mock.patch.object(self.m, "gpu_procs", lambda with_ok=False: ([], True) if with_ok else []):
            # 1) GPU 0 仅有 600 MB busy=False 未归因底噪，GPU 1 有 600 MB 真实外部显存（无 unacct 扣除）
            self.w.other["vram"] = {"GPU-r0": 600.0, "GPU-r1": 600.0}
            self.w.other["unacct"] = {"GPU-r0": {"mb": 600.0, "deduct": 600.0, "busy": False, "why": ""}}
            self.assertEqual(self.w._ext_busy_uuids(), {"GPU-r1"})
            step_s = self.m.KA_CHECK_S + 5.0
            self.w.ka_t = 0.0
            self.w.keepalive([])
            self.hosts.advance(step_s)
            self.w.keepalive([])
            self.assertEqual(started_calls, [[0]], f"600 MB 非活跃底噪应放行 GPU 0 保活，真实外部显存应阻断 GPU 1：{started_calls}")
            self.assertIn("外部显存", self.w.ka_why_by.get(1) or "")

            # 2) GPU 0 升级为 busy=True（活跃外部占卡）：必须阻断保活
            started_calls.clear()
            self.w.ka_idle_by = {}
            self.w.ka_why_by = {}
            self.w.other["vram"] = {"GPU-r0": 1800.0}
            self.w.other["unacct"] = {"GPU-r0": {"mb": 1800.0, "deduct": 1800.0, "busy": True, "why": "外部占卡"}}
            self.hosts.advance(step_s)
            self.w.keepalive([])
            self.hosts.advance(step_s)
            self.w.keepalive([])
            self.assertEqual(started_calls, [[1]], f"busy=True 活跃外部占卡必须阻断 GPU 0 保活：{started_calls}")


class ProcessGroupTest(UnitBase, LargeTest):
    @unittest.skipUnless(sys.platform.startswith("linux"), "POSIX 隔离 /proc 僵尸进程组回归依赖 Linux")
    @unittest.skipIf(sys.platform == "win32", "依赖 POSIX fork/killpg 僵尸进程组")
    def test_osutil_is_pgrp_alive_isolated_proc_excludes_zombie_group(self):
        """PR #900 R2 P2-1（切面 A）：LABMON_PROC 指向不存在的隔离目录（如 no_host）时，纯僵尸进程组绝不可误判存活；真实活孤儿仍判活。"""
        # 构造未 wait 回收的纯僵尸进程组（start_new_session=True，子进程立刻退出成为本进程未回收僵尸）
        z = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        try:
            self.assertTrue(wait_until(lambda: self.m.osutil.is_pid_zombie(z.pid), 5), "等待僵尸态超时")
            self.assertTrue(self.m.osutil.is_pid_zombie(z.pid), "子进程应进入僵尸态")
            os.killpg(z.pid, 0)  # 内核进程组仍因僵尸未回收而存在
            # 1) 正常 /proc：纯僵尸组判死
            with mock.patch.dict(os.environ, {"LABMON_PROC": "/proc"}):
                self.assertFalse(self.m.osutil.is_pgrp_alive(z.pid))
            # 2) 隔离目录（不存在，同 fixtures.no_host()）：纯僵尸组同样必须判死，不得卡死 settle/adopt
            missing_proc = str(self.hosts.d / "noproc_missing")
            with mock.patch.dict(os.environ, {"LABMON_PROC": missing_proc}):
                self.assertFalse(self.m.osutil.is_pgrp_alive(z.pid), "隔离 LABMON_PROC 下纯僵尸进程组绝不可误判存活")
        finally:
            z.wait(timeout=5)

        # 3) 对照：组长退出变僵尸但同 pgid 仍有活着的孤儿成员 → 即使在隔离 LABMON_PROC 下也必须判活！
        lead = subprocess.Popen(
            [sys.executable, "-c",
             "import subprocess, sys, time; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); print(c.pid, flush=True)"],
            start_new_session=True, stdout=subprocess.PIPE, text=True,
        )
        child_pid = int(lead.stdout.readline().strip())
        lead.stdout.close()
        try:
            self.assertTrue(wait_until(lambda: self.m.osutil.is_pid_zombie(lead.pid), 5), "等待僵尸态超时")
            missing_proc = str(self.hosts.d / "noproc_missing")
            with mock.patch.dict(os.environ, {"LABMON_PROC": missing_proc}):
                self.assertTrue(self.m.osutil.is_pgrp_alive(lead.pid), "同 pgid 仍有活孤儿时必须判活")
        finally:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except OSError:
                pass
            lead.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
