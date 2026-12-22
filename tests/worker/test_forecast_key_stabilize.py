"""推演缓存键防抖稳定性单测（#1595）：微波动命中 FORECAST_EVERY 节流，实质变化当轮重算。"""
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import usage_row  # noqa: E402
from tests.sizes import SmallTest  # noqa: E402
from tests.worker.helpers import UnitBase, gpu_info, running_entry  # noqa: E402


class ForecastKeyStabilizeTest(UnitBase, SmallTest):
    def setUp(self):
        super().setUp()
        self.now = self.hosts.freeze(1_700_000_000.0)
        self.w.info = gpu_info("t", 1, total_mb=40960.0)
        self.pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pa": "alice", "pb": "bob"}, "pw": {}}
        self.w.running["run:j1"] = running_entry(
            "j1", "pa", ["GPU-t-0"], t0=self.now - 600, est_min=30.0, vram=10.0, ram=8.0, key="run:j1"
        )
        self.w.running["run:j1"]["use"] = {"ram": 8.0, "ram_peak": 8.0, "ram_t": self.now, "t": self.now}
        Path(self.w.p.eta).parent.mkdir(parents=True, exist_ok=True)

    def _write_eta(self, eta_t, jobs, prog=(), verified=(), bump_mtime=0.0):
        Path(self.w.p.eta).write_text(
            json.dumps({"t": eta_t, "jobs": jobs, "prog": list(prog), "verified": list(verified)}),
            encoding="utf-8",
        )
        if bump_mtime:
            ts = eta_t + bump_mtime
            os.utime(self.w.p.eta, (ts, ts))

    def test_eta_mtime_unrelated_and_jitter_hit_cache_but_large_shift_recomputes(self):
        # 锚点设在 300s 桶边界附近（+149s mod 300），验证 ±120s 跨边界横跳也命中死区
        base_eta = (int(self.now) // 300 + 6) * 300 + 149
        self._write_eta(self.now, {"pa|j1": base_eta, "other|x": self.now + 900}, prog=["pa|j1"])
        self.w.forecast([], [], {}, self.now, self.pol)
        t0, k0 = self.w.plan["t"], self.w.plan_key

        # 无关任务改写 + mtime 变动 + 本机 ETA 跨 300s 边界小幅漂移（+120s / -120s）均命中缓存
        self._write_eta(self.now + 20, {"pa|j1": base_eta + 120, "other|x": self.now + 3600}, prog=["pa|j1"], bump_mtime=5)
        self.w.forecast([], [], {}, self.now + 20, self.pol)
        self.assertEqual((self.w.plan["t"], self.w.plan_key), (t0, k0))

        self._write_eta(self.now + 40, {"pa|j1": base_eta - 120, "other|x": self.now + 120}, prog=["pa|j1"], bump_mtime=10)
        self.w.forecast([], [], {}, self.now + 40, self.pol)
        self.assertEqual((self.w.plan["t"], self.w.plan_key), (t0, k0))

        # 偏移达到 300s（5 分钟）立刻重算
        self._write_eta(self.now + 60, {"pa|j1": base_eta + 300, "other|x": self.now + 120}, prog=["pa|j1"], bump_mtime=15)
        self.w.forecast([], [], {}, self.now + 60, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 60)
        self.assertNotEqual(self.w.plan_key, k0)

    def test_eta_flags_validity_overdue_delete_and_interval_refresh(self):
        base_eta = self.now + 1800
        self._write_eta(self.now, {"pa|j1": base_eta}, prog=[])
        self.w.forecast([], [], {}, self.now, self.pol)
        t0 = self.w.plan["t"]

        # 1) prog 集合变更立即重算
        self._write_eta(self.now + 10, {"pa|j1": base_eta}, prog=["pa|j1"], bump_mtime=1)
        self.w.forecast([], [], {}, self.now + 10, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 10)

        # 2) verified 集合变更立即重算
        self._write_eta(self.now + 20, {"pa|j1": base_eta}, prog=["pa|j1"], verified=["pa|j1"], bump_mtime=2)
        self.w.forecast([], [], {}, self.now + 20, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 20)

        # 3) 跨过 FORECAST_EVERY 到期重算并刷新锚点（新值 +180 后 ±120 仍命中缓存）
        self._write_eta(self.now + 140, {"pa|j1": base_eta + 180}, prog=["pa|j1"], verified=["pa|j1"], bump_mtime=3)
        self.w.forecast([], [], {}, self.now + 140, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 140)
        self._write_eta(self.now + 160, {"pa|j1": base_eta + 300}, prog=["pa|j1"], verified=["pa|j1"], bump_mtime=4)
        self.w.forecast([], [], {}, self.now + 160, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 140)

        # 4) 删除 eta.json 与变成过期（e <= now）均立即重算
        os.remove(self.w.p.eta)
        self.w.forecast([], [], {}, self.now + 180, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 180)
        self._write_eta(self.now + 190, {"pa|j1": self.now + 100}, prog=["pa|j1"], bump_mtime=5)
        self.w.forecast([], [], {}, self.now + 190, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 190)

        # 5) 忽略无效 eta_t < j["t0"] 的条目变动（不会误击穿）
        self._write_eta(self.now - 1000, {"pa|j1": self.now + 9000}, prog=["pa|j1"], bump_mtime=6)
        self.w.forecast([], [], {}, self.now + 200, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 200)
        self._write_eta(self.now - 900, {"pa|j1": self.now + 18000}, prog=["pa|j1"], bump_mtime=7)
        self.w.forecast([], [], {}, self.now + 210, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 200)
        self.assertNotEqual(t0, self.w.plan["t"])

    def test_durs_key_run_tot_deadband(self):
        base_dk = ((1, 1, 1, 1), "A100", (), 1, ((("pa", "j"), (("j1", 30, "A100"),)),), (), ())
        self.w.durs_key = base_dk
        self.w.forecast([], [], {}, self.now, self.pol)
        t0 = self.w.plan["t"]

        # prog_min 漂移 4 分钟命中缓存
        self.w.durs_key = base_dk[:4] + (((("pa", "j"), (("j1", 34, "A100"),)),),) + base_dk[5:]
        self.w.forecast([], [], {}, self.now + 20, self.pol)
        self.assertEqual(self.w.plan["t"], t0)

        # prog_min 漂移 >= 5 分钟立刻重算
        self.w.durs_key = base_dk[:4] + (((("pa", "j"), (("j1", 35, "A100"),)),),) + base_dk[5:]
        self.w.forecast([], [], {}, self.now + 40, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 40)

        # 新增 run_tot 任务或历史版本变化立刻重算
        self.w.durs_key = base_dk[:4] + (((("pa", "j"), (("j1", 35, "A100"), ("j2", 20, "A100"))),),) + base_dk[5:]
        self.w.forecast([], [], {}, self.now + 60, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 60)
        self.w.durs_key = ((2, 1, 1, 1),) + self.w.durs_key[1:]
        self.w.forecast([], [], {}, self.now + 80, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 80)

    def test_ram_deadband_and_safety_flags(self):
        j1 = self.w.running["run:j1"]
        j1["est"]["ram"] = 10.0
        j1["use"] = {"ram": 10.0, "ram_peak": 10.0, "ram_t": self.now, "t": self.now}
        with patch.object(self.w, "live_ram_peaks", return_value={"pa|n|j1": 10.0}):
            self.w.forecast([], [], {}, self.now, self.pol)
        t0 = self.w.plan["t"]

        # live_ram 与 acct.ram 在 ±1.9 GiB 内波动均命中缓存
        j1["use"]["ram"] = 11.8
        with patch.object(self.w, "live_ram_peaks", return_value={"pa|n|j1": 11.9}):
            self.w.forecast([], [], {}, self.now + 20, self.pol)
        self.assertEqual(self.w.plan["t"], t0)

        # 跳变 >= 2.0 GiB 立刻重算
        j1["use"]["ram"] = 12.1
        with patch.object(self.w, "live_ram_peaks", return_value={"pa|n|j1": 11.9}):
            self.w.forecast([], [], {}, self.now + 40, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 40)

        # live_ram 新键出现立刻重算；OOM 冷却（ram_off）立刻重算
        with patch.object(self.w, "live_ram_peaks", return_value={"pa|n|j1": 11.9, "pa|n|j2": 1.0}):
            self.w.forecast([], [], {}, self.now + 60, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 60)
        self.w.ram_oom_until = self.now + 3600
        with patch.object(self.w, "live_ram_peaks", return_value={"pa|n|j1": 11.9, "pa|n|j2": 1.0}):
            self.w.forecast([], [], {}, self.now + 80, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 80)

    def test_room_key_ram_hint_coarsened_to_2gib(self):
        base = {"jobs": [], "cards": [], "ram_hint": {"0": ["提示值", 10.0]}}
        rk0 = self.m.room_key(base)
        self.assertEqual(self.m.room_key(dict(base, ram_hint={"0": ["提示值", 10.9]})), rk0)
        self.assertNotEqual(self.m.room_key(dict(base, ram_hint={"0": ["提示值", 12.0]})), rk0)

    def test_hist_share_short_jobs_suppressed_and_window_evicts(self):
        # 非池独立机（hosts=None）：同盘其他主机连续完成短任务不击穿缓存，累计 >= 0.1 卡·时立刻重算
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pa": "alice", "pb": "bob"}, "pw": {}}
        self.w.hist = [usage_row("init", "pa", self.now - 3600, self.now - 3000, host="h0", cards=1.0)]
        self.w.forecast([], [], {}, self.now, pol)
        t0 = self.w.plan["t"]

        # 3 个 60s 短任务（合计 0.05 卡·时 < 0.1）均命中缓存；含 1 条时钟超前短任务
        for i in range(3):
            end_t = self.now + 600 if i == 2 else self.now - 5 + i
            self.w.hist = list(self.w.hist) + [usage_row("s%d" % i, "pb", end_t - 60, end_t, host="h%d" % (i + 1), cards=1.0)]
            self.w.forecast([], [], {}, self.now + 10 + i * 10, pol)
            self.assertEqual(self.w.plan["t"], t0)

        # 再完成 1 个 300s 任务（pb 常规累计达到 0.033 + 0.083 = 0.116 >= 0.1 卡·时）立刻重算
        self.w.hist = list(self.w.hist) + [usage_row("big", "pb", self.now - 300, self.now, host="h9", cards=1.0)]
        self.w.forecast([], [], {}, self.now + 40, pol)
        self.assertEqual(self.w.plan["t"], self.now + 40)

        # DecayAcc 30 天滑窗淘汰扣减 raw_h 与 late_h
        acc = self.m.DecayAcc(86400.0, self.now, 30 * 86400)
        acc.add("pb", 1.0, self.now - 3600, self.now, self.now)
        acc.add("pb", 1.0, self.now, self.now + 600, self.now)
        self.assertAlmostEqual(acc.raw_h["pb"], 1.0, places=4)
        self.assertAlmostEqual(acc.late_h, 600 / 3600.0, places=4)
        acc.value(self.now + 31 * 86400)
        self.assertEqual(acc.sig(), ((), 0.0))

    def test_peer_ends_and_timeout_rollback(self):
        self.w.dep_idx = {("pb", "p1"): "pending"}
        self.w.dep_where = {("pb", "p1"): ("p2", 0.0, None)}
        self.w.peer_ends = {"p2": {("pb", "p1"): self.now + 3600}}
        self.w.forecast([], [], {}, self.now, self.pol)
        t0, k0, anch0 = self.w.plan["t"], self.w.plan_key, self.w._plan_anchors

        # 对端任务 ETA 漂 120s 命中缓存；漂 300s 立刻重算
        self.w.peer_ends["p2"][("pb", "p1")] = self.now + 3720
        self.w.forecast([], [], {}, self.now + 20, self.pol)
        self.assertEqual(self.w.plan["t"], t0)
        self.w.peer_ends["p2"][("pb", "p1")] = self.now + 3900
        self.w.forecast([], [], {}, self.now + 40, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 40)

        # 超时中止必须同时回滚 plan_key 与 _plan_anchors
        k_ok, anch_ok = self.w.plan_key, self.w._plan_anchors
        self.w.peer_ends["p2"][("pb", "p1")] = self.now + 7200
        with patch.object(self.m.common, "FORECAST_BUDGET_S", 0):
            self.w.forecast([], [], {}, self.now + 60, self.pol)
        self.assertEqual(self.w.plan_key, k_ok)
        self.assertEqual(self.w._plan_anchors, anch_ok)
        self.assertNotEqual(k_ok, k0)
        self.assertNotEqual(anch_ok, anch0)
