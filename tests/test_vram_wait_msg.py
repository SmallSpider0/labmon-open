"""等显存原因文案补展示「按峰值预留记账后最大可用余量」单元测试（#979）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from labmon import users as U  # noqa: E402
from labmon.worker import core as W_CORE  # noqa: E402
from labmon.worker.fit import fit_snapshot  # noqa: E402
from labmon.worker import forecast as FC  # noqa: E402
from labmon.worker import pure as P  # noqa: E402
from labmon.worker import sched as S_MOD  # noqa: E402
from tests.sizes import SmallTest  # noqa: E402


class VramWaitMsgTest(SmallTest):
    """覆盖有/无峰值预留差额、多卡、fit_snapshot 与看板透传/匿名脱敏。"""

    NOW = 1_700_000_000.0

    def _make_worker(self, gpus, running):
        w = object.__new__(W_CORE.Worker)
        w.info = {"os": "linux", "gpus": gpus, "mem": {"limit": 128.0, "used": 8.0, "anon": 8.0}}
        w.running = running
        w.gp = []
        w.ka_reg = None
        w.ka_stuck = lambda: {}
        w.other = {"vram": {}, "ka": {}, "unacct": {}, "cpu": 0.0, "ram": 0.0}
        w.keep_left = lambda i, u: 0.0
        w.allow_shared_gpu = lambda: False
        w._mem_bounds = lambda: (100.0, 8.0)
        w.run_end = lambda j, now=None, **kw: None
        w.job_cards = lambda j: 0.25
        w.ram_shrink_off_reason = lambda t=None: None
        w.guest = lambda: False
        w.held = lambda: False
        w.excl_hold = {}
        w.gang_hold = {}
        w.ext = {}
        w.guest_owner = set()
        w.back_last = {}
        w.gsim = {}
        w.cpu_n = 0
        w.gpu_cpu_dyn = 0.0
        w._cpu_bounds = lambda: (None, None)
        return S_MOD, w

    def _req(self, vram=8.0, ngpu=1, src="历史峰值", share_gpu=False):
        return {"key": "k1", "project": "proj-a", "name": "job_new", "ngpu": ngpu,
                "vram": vram, "src": src, "ram": 1.0, "ram_src": "提示值", "excl": None,
                "share_gpu": share_gpu,
                "tag": None, "cpus": 1, "cpu_src": "缺省 1 核", "dur": 10.0, "hold": False,
                "cards": 0.25, "allowed": None}

    def test_snapshot_peak_reserve_shows_acct_and_hw_free(self):
        # 硬件空 18 GiB，但卡上在跑任务按峰值 14 GiB 记账、当前实测仅 2 GiB -> 账面仅剩 6.0 GiB < 需 9.0 GiB
        gpus = [{"i": 0, "uuid": "GPU-a", "total": 24576.0, "used": 6144.0, "free": 18432.0}]
        running = {"r1": {"key": "r1", "project": "proj-a", "name": "r1", "t0": self.NOW - 600,
                          "gpus": ["GPU-a"], "ngpu": 1, "est": {"vram": 14.0, "ram": 2.0, "cpus": 1},
                          "use": {"vram_by": {"GPU-a": 2048.0}}}}
        m, w = self._make_worker(gpus, running)
        snap = w.snapshot({}, now=self.NOW)
        cards, why, res = m.place(self._req(vram=8.0), snap, self.NOW)
        self.assertIsNone(cards)
        self.assertTrue(res)
        self.assertEqual(snap["code"], "vram")
        self.assertIn("需 9.0 GiB，各卡按峰值预留记账后最多剩 6.0 GiB（硬件实测空 18.0 GiB）", why)
        self.assertEqual(m.place(self._req(vram=8.0), FC.sim_snapshot(snap, None), self.NOW)[1], "显存不够")
        # 准入判定不受影响：需求 4.5 GiB（含缓冲 5.5 GiB <= 6.0 GiB）仍正常放行
        ok_cards, ok_why, _ = m.place(self._req(vram=4.5), snap, self.NOW)
        self.assertEqual([c["uuid"] for c in ok_cards], ["GPU-a"])
        self.assertIsNone(ok_why)

    def test_snapshot_no_reserve_gap_keeps_concise_wording(self):
        # 在跑任务实测 13.8 GiB 接近峰值记账 14.0 GiB（差额 0.2 GiB < 0.5 GiB）：不标「按峰值预留记账后」
        gpus = [{"i": 0, "uuid": "GPU-a", "total": 24576.0, "used": 18432.0, "free": 6144.0}]
        running = {"r1": {"key": "r1", "project": "proj-a", "name": "r1", "t0": self.NOW - 600,
                          "gpus": ["GPU-a"], "ngpu": 1, "est": {"vram": 14.0, "ram": 2.0, "cpus": 1},
                          "use": {"vram_by": {"GPU-a": 14131.2}}}}
        m, w = self._make_worker(gpus, running)
        snap = w.snapshot({}, now=self.NOW)
        cards, why, res = m.place(self._req(vram=8.0), snap, self.NOW)
        self.assertIsNone(cards)
        self.assertTrue(res)
        self.assertIn("需 9.0 GiB，各卡最多剩 5.8 GiB", why)
        self.assertNotIn("按峰值预留记账后", why)
        self.assertNotIn("硬件实测空", why)

    def test_multi_gpu_and_fit_snapshot_peak_reserve(self):
        # 2 卡任务：卡 0 空 16 GiB 足够，卡 1 硬件空 18 GiB 但峰值预留后仅剩 6.0 GiB -> 提示第 2 张卡
        gpus = [
            {"i": 0, "uuid": "GPU-a", "total": 24576.0, "used": 8192.0, "free": 16384.0},
            {"i": 1, "uuid": "GPU-b", "total": 24576.0, "used": 6144.0, "free": 18432.0},
        ]
        running = {"r1": {"key": "r1", "project": "proj-a", "name": "r1", "t0": self.NOW - 600,
                          "gpus": ["GPU-b"], "ngpu": 1, "est": {"vram": 14.0, "ram": 2.0, "cpus": 1},
                          "use": {"vram_by": {"GPU-b": 2048.0}}}}
        m, w = self._make_worker(gpus, running)
        snap = w.snapshot({}, now=self.NOW)
        _, why, _ = m.place(self._req(vram=8.0, ngpu=2, share_gpu=True), snap, self.NOW)
        self.assertIn("每卡需 9.0 GiB（共 2 卡），第 2 张卡按峰值预留记账后仅剩 6.0 GiB（硬件实测空 16.0 GiB）", why)
        # fit_snapshot 上游构造器等价性：info.gpus.free 与 room.gpus 存在峰值预留差额时同样展示
        st = {"t": self.NOW, "info": {"os": "linux", "gpus": [gpus[1]], "mem": {"limit": 128.0}},
              "room": {"gpus": {"GPU-b": 6144.0}, "ram": 100.0, "margin": 8.0},
              "running": [], "gpu_procs": []}
        f_snap = fit_snapshot(st)
        _, f_why, _ = S_MOD.place(self._req(vram=8.0, ngpu=1), f_snap, self.NOW)
        self.assertIn("需 9.0 GiB，各卡按峰值预留记账后最多剩 6.0 GiB（硬件实测空 18.0 GiB）", f_why)

    def test_wait_state_and_anon_sanitization(self):
        why = "没有可用显存够 8 GiB 的卡（历史峰值，另留 1 GiB），需 9.0 GiB，各卡按峰值预留记账后最多剩 6.0 GiB（硬件实测空 18.0 GiB）"
        self.assertEqual(P.wait_state({"code": "vram", "why": why}), "vram")
        self.assertEqual(P.wait_state({"why": why}), "vram")
        self.assertEqual(P.wait_state_info("vram")["label"], "等显存")
        row = {"project": "proj-a", "name": "job_new", "code": "vram", "why": why, "gpu_n": 1}
        anon = U._anon_waiting(row)
        self.assertEqual(anon["state"], "vram")
        self.assertEqual(anon["why"], "等待可用显存")
        self.assertNotIn("6.0 GiB", anon["why"])
        mine = U._clean_waiting_row(row, {"proj-a"})
        self.assertEqual(mine["state"], "vram")
        self.assertEqual(mine["why"], why)
