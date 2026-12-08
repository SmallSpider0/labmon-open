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
from fixtures import Hosts, T0, load_worker, usage_row  # noqa: E402
from worker.helpers import UnitBase  # noqa: E402

from labmon import collect as CL  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import fleet as FL  # noqa: E402
from labmon import overview as OV  # noqa: E402
from labmon import probe as PR  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import workerctl as WCTL  # noqa: E402
from labmon.worker import pure as WP  # noqa: E402


class MultiGpuRuntimeCoreTest(UnitBase):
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
            "disk": [{"path": self.hosts.d, "free": 200.0, "total": 500.0}],
        }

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
        with mock.patch.object(self.m, "gpu_procs", lambda: live):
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
        with mock.patch.object(self.m, "gpu_procs", lambda: [(8888, 8100.0, "GPU-c0"), (8888, 6000.0, "GPU-c1")]):
            got2 = self.w.gpu_now()
        self.assertEqual([(g["uuid"], g["owner"], g["job"], g["mb"]) for g in got2],
                         [("GPU-c0", "job", "own_mp", 8100.0), ("GPU-c1", "job", "own_mp", 6000.0)])

    @unittest.skipUnless(sys.platform.startswith("linux"), "POSIX 进程组/孤儿信号清理依赖 Linux")
    def test_p0_4_orphan_rank_cleanup_and_stop_void_escalation_and_ka_protect(self):
        """项 4：主进程退出后残留抗 SIGTERM 孤儿进程自动 SIGTERM→SIGKILL 清理再按原退出码 finish；stop_job/void_job 升级强杀；保护保活 PGID。"""
        self._set_4gpu()
        q, = self.hosts.queues({"mp": ["j_ok|true   # gpus=0"]}, "pa")
        os.makedirs(q["state"], exist_ok=True)
        os.makedirs(q["logs"], exist_ok=True)
        (Path(q["state"]) / "j_ok.rc").write_text("0\n")

        # 起一个新会话（setsid）进程，其子进程先装好 SIGTERM=SIG_IGN 并写就绪文件再让父壳退出，零竞态模拟抗 SIGTERM 孤儿 rank
        ready_f = Path(self.d) / "orphan_ready"
        stub_py = (
            "import os, subprocess, sys, time\n"
            "rf = sys.argv[1]\n"
            "child_code = \"import pathlib, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "pathlib.Path(sys.argv[1]).write_text('ok'); time.sleep(60)\"\n"
            "p = subprocess.Popen([sys.executable, '-c', child_code, rf])\n"
            "while not os.path.exists(rf): time.sleep(0.01)\n"
            "print(p.pid, flush=True)\n"
        )
        lead = subprocess.Popen([sys.executable, "-c", stub_py, str(ready_f)], start_new_session=True, stdout=subprocess.PIPE, text=True)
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
                for _ in range(30):
                    if not self.m.is_pid_alive(child_pid):
                        break
                    time.sleep(0.05)
                self.assertFalse(self.m.is_pid_alive(child_pid), "孤儿进程必须被 SIGKILL 清净")
                # 下一拍 settle：孤儿清净，按原始 rc="0" 正常记 .done（绝不误标“人工终止”）
                self.w.settle([q])
                self.assertNotIn(q["key"], self.w.running)
                self.assertTrue((Path(q["state"]) / "j_ok.done").exists())
                self.assertFalse((Path(q["state"]) / "j_ok.failed").exists())
        finally:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except OSError:
                pass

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
                mock.patch.object(self.w, "local_cards", lambda: (None, "容器在限流：先减线程，不在这台多开车道")):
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
        self.assertIn("vram_card_peak", OV.HIST_ROW_KEYS)
        self.assertIn("vram_card_peak", U._ANON_USE_KEYS)
        with tempfile.TemporaryDirectory() as td:
            old_state = os.environ.get("LABMON_STATE")
            os.environ["LABMON_STATE"] = td
            try:
                DB.close_all()
                OV._keep_usage(Path(td), "h4", [row_new], now, {"GPU-%d" % i: i for i in range(4)})
                saved = [r for _, r in DB.query_usage(host="h4", since_t=now - 3600)]
                self.assertEqual(len(saved), 1)
                self.assertEqual(saved[0].get("vram_card_peak"), 30 * 1024.0)
                # 跨机同步载荷 _hist_payload（使用真实 host_defaults 上游构造）透传 vram_card_peak
                pay = OV._hist_payload(CF.host_defaults({"id": "h_solo", "standalone": True}), [{"id": "pa", "lanes": []}], now, {})
                self.assertIsNotNone(pay)
                self.assertEqual(pay["rows"][0].get("vram_card_peak"), 30 * 1024.0)
            finally:
                DB.close_all()
                if old_state is None:
                    os.environ.pop("LABMON_STATE", None)
                else:
                    os.environ["LABMON_STATE"] = old_state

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


class ProbeAndCollectMultiGpuTest(unittest.TestCase):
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
            "id": "h4", "label": "h4", "ok": True, "caps": {"runner": "worker", "billing": "flat"},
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
        hd1 = {"id": "h1", "label": "h1", "ok": True, "caps": {"runner": "worker", "billing": "flat"},
               "gpus": [{"index": 0, "uuid": "G0", "util": 0}], "busy": [{"i": 0, "now": 0.0, "m10": 0.0}]}
        snap1 = {"hosts": [hd1], "lanes": [{"id": "ln1", "host": "h1", "label": "ln1", "unfinished": 1, "no_gpu": 0}], "jobs": [], "alerts": []}
        hist1 = [{"t": now - 1200 + k * 120, "host": "h1", "ok": True, "busy": [0.0], "util": [0.0]} for k in range(11)]
        CL._host_alerts(cfg, snap1, {}, hist1, {"hosts": [{"id": "h1", "status": {"info": {"gpus": [{"i": 0, "uuid": "G0"}]}, "running": []}}]}, now)
        self.assertTrue(any(a["key"].startswith("gpu_idle:h1:") for a in snap1["alerts"]), snap1["alerts"])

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


class HeterogeneousPoolEndToEndTest(UnitBase):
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

    def test_4_2_1_real_worker_shared_anti_frag_yield_and_fallback(self):
        """真放行共享单卡反碎片：4 卡机见健康 1 卡机有立即可用空卡时让步一拍；宽限到期或 1 卡机忙时 4 卡机立刻放行不饿死。"""
        now = self.hosts.now()
        pol = {"pool": "mix", "pool_hosts": ["h4", "h1"], "claim": [{"pool": "mix"}]}
        w4 = self.hosts.worker("h4")
        Path(w4.p.sched).write_text(json.dumps(pol))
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
        self.assertIn("少卡机 h1", res_yield[0])
        self.assertFalse(res_yield[1])  # 不成屏障
        self.assertEqual(launched, [])

        # 等待满 ANTI_FRAG_WAIT_S (30s) 后少卡机仍未领走 → 4 卡机立即兜底放行，绝不饿死
        r["since"] = now - (self.m.ANTI_FRAG_WAIT_S + 1)
        res_go = w4.place(r, w4.snapshot({}), launch=lambda req, cs: launched.append((req["name"], [c["i"] for c in cs])) or None)
        self.assertIsNone(res_go)
        self.assertEqual(len(launched), 1)

    def test_4_2_1_fit_list_prefers_fewer_gpu_host(self):
        """扩车道评估 fit_list：4 卡机 + 1 卡机同时空闲时，分单卡任务优先落 1 卡机，不打碎 4 卡机。"""
        now = self.hosts.now()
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
        t0 = time.perf_counter()
        out, stuck = self.m.backlog_sched(T, lists, views, {}, self.m.POLICY)
        dt = time.perf_counter() - t0
        self.assertEqual(stuck, {})
        self.assertEqual(len(out), 56)
        self.assertLess(dt, 1.0, f"4+2+1 混池 56 任务推演耗时异常：{dt:.3f}s")
        zbytes = len(WCTL.worker_zipapp_bytes())
        self.assertLess(zbytes, 512 * 1024, f"worker zipapp 超出 512 KiB 上限：{zbytes}")


if __name__ == "__main__":
    unittest.main()
