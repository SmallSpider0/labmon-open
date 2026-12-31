"""推演缓存键防抖稳定性单测（#1595）：小幅变化复用，连续估计合并，硬事件立即重算。"""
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
        base_eta = (int(self.now) // 300 + 12) * 300 + 149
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
        base_eta = self.now + 3600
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

    def test_release_anchor_reaches_input_key_and_reaps(self):
        fc, w = self.m.forecast, self.w
        end = self.now + 4000

        def update(offset, target):
            now = self.now + offset
            self._write_eta(now, {"pa|j1": target}, prog=["pa|j1"], bump_mtime=offset)
            w.forecast([], [], {}, now, self.pol)
            return w.plan_key["eta"][0][-1]

        self.assertEqual(update(0, end), end)
        plan = w.plan
        self.assertEqual(update(61, end + 149), end)
        self.assertIs(w.plan, plan)
        self.assertEqual(w.forecast_diag["reason"], "hit")
        projected = fc.build_forecast_input(w, [], [], {"tags": {"demo": 2}}, self.now + 62, self.pol)
        self.assertEqual(projected.sim_base["jobs"][0]["t1"], end)
        self.assertEqual(w.snapshot({}, now=self.now + 62)["jobs"][0]["t1"], end + 149)
        self.assertEqual(update(63, end + 150), end + 150)
        self.assertEqual(update(64, self.now + 1015), self.now + 1015)
        self.assertEqual(update(65, self.now + 1065), self.now + 1065)  # 50 / 1000 恰好 5%
        self.assertEqual(update(66, self.now + 1114), self.now + 1065)
        w.running["run:j1"]["t0"] += 1
        self.assertEqual(update(67, self.now + 1114), self.now + 1114)
        self.assertEqual(len(w._plan_anchors["eta"]), 1)
        w.running.clear()
        w.forecast([], [], {}, self.now + 68, self.pol)
        self.assertEqual(w._plan_anchors["eta"], {})

    def test_peer_release_anchor_follows_attempt_not_room_index(self):
        from labmon.worker.forecast.input import _anchor_room
        job = dict(project="p", name="task", attempt="one", t0=50)
        row = [50, 4000, "task", [0], [10], 0, 1, 1, None, None, 0, 0]
        room = dict(nrun=1, jobs=[row], proj={"0": "p"}, run_clocks={"0": dict(natural_t1=4000)})
        previous = {}
        _anchor_room("a", room, [job], {}, previous, 100)
        room.update(nrun=2, jobs=[[], [50, 4100, *row[2:]], row], proj={"1": "p"},
                    run_clocks={"1": dict(natural_t1=4100, timeout_at=5000)})
        def sample(host="a"):
            return _anchor_room(host, room, [job], previous, {}, 130)

        projected = sample()
        self.assertEqual(projected["jobs"][1][1], 4000)
        self.assertEqual(projected["run_clocks"]["1"], dict(natural_t1=4000, timeout_at=5000))
        self.assertEqual(room["jobs"][1][1], 4100)
        self.assertEqual(room["run_clocks"]["1"]["natural_t1"], 4100)
        self.assertEqual(sample("b")["jobs"][1][1], 4100)
        job["attempt"] = "two"
        self.assertEqual(sample()["jobs"][1][1], 4100)
        job["attempt"] = "one"
        room["nrun"] = 1
        self.assertEqual(sample()["jobs"][1][1], 4100)

    def test_claim_end_uses_attempt_and_preserves_timeout(self):
        from labmon.worker import deps
        from labmon.worker.forecast.input import _claim_samples

        w, now = self.w, self.now
        q = dict(project="p", key="lane")
        job = dict(project="p", name="task", t0=now - 60, attempt="one")
        end = now + 4000
        previous = {}

        def collect(value):
            anchors, ends = {}, {}
            claim = ("task", None, job["t0"], "peer", job["attempt"])
            with patch.object(w, "_claim_job", return_value=(job, value)):
                matches, _ = _claim_samples(w, [q], {"lane": [claim]}, {}, now, ends, {}, previous, anchors)
            previous.update(anchors)
            self.assertEqual(ends["p", "task"], matches["lane", "task"][1])
            return ends["p", "task"]

        self.assertEqual(collect(end), end)
        self.assertEqual(collect(end + 120), end)
        self.assertIsInstance(collect(deps.TimeoutEnd(end + 90)), deps.TimeoutEnd)
        job["attempt"] = "two"
        self.assertEqual(collect(end + 110), end + 110)

    def test_durs_key_run_tot_deadband(self):
        base_dk = ((1, 1, 1, 1), "A100", (), 1, ((("pa", "j"), (("j1", 30, "A100"),)),), (), ())
        self.w.durs_key = base_dk
        self.w.forecast([], [], {}, self.now, self.pol)
        t0 = self.w.plan["t"]

        # prog_min 漂移 4 分钟命中缓存
        self.w.durs_key = base_dk[:4] + (((("pa", "j"), (("j1", 34, "A100"),)),),) + base_dk[5:]
        self.w.forecast([], [], {}, self.now + 20, self.pol)
        self.assertEqual(self.w.plan["t"], t0)

        # prog_min 漂移达到 5 分钟，等到软刷新窗口
        self.w.durs_key = base_dk[:4] + (((("pa", "j"), (("j1", 35, "A100"),)),),) + base_dk[5:]
        self.w.forecast([], [], {}, self.now + 40, self.pol)
        self.assertEqual(self.w.plan["t"], t0)
        self.assertEqual(self.w.forecast_diag["reason"], "soft_throttled")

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

        # 跳变达到 2 GiB，合并软变化
        j1["use"]["ram"] = 12.1
        with patch.object(self.w, "live_ram_peaks", return_value={"pa|n|j1": 11.9}):
            self.w.forecast([], [], {}, self.now + 40, self.pol)
        self.assertEqual(self.w.plan["t"], t0)
        self.assertEqual(self.w.forecast_diag["reason"], "soft_throttled")

        # live_ram 新键到窗口重算；OOM 冷却（ram_off）立刻重算
        with patch.object(self.w, "live_ram_peaks", return_value={"pa|n|j1": 11.9, "pa|n|j2": 1.0}):
            self.w.forecast([], [], {}, self.now + 60, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 60)
        self.w.ram_oom_until = self.now + 3600
        with patch.object(self.w, "live_ram_peaks", return_value={"pa|n|j1": 11.9, "pa|n|j2": 1.0}):
            self.w.forecast([], [], {}, self.now + 80, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 80)

    def test_peer_run_clocks_are_sampled_once_for_key_and_events(self):
        from labmon.worker.forecast import keys as inputs, base
        step = base.ETA_PLAN_STEP_S
        clock = dict(equiv_run_s=50, mono_elapsed=60, natural_t1=100 * step - 1,
                     timeout_min=60, pool_max_job_min=40, overrun_at=2500)
        room = dict(run_clocks={"0": clock})
        anchors = {}
        old = self.m.room_key(room, anchors=anchors)
        self.assertEqual(clock["natural_t1"], 100 * step - 1)
        def key(**changes):
            return self.m.room_key(dict(run_clocks={"0": dict(clock, **changes)}), anchors, {})
        tick = key(equiv_run_s=87, mono_elapsed=97, natural_t1=clock["natural_t1"] + 37)
        self.assertEqual(old, tick)
        self.assertEqual(inputs._room_events(old), inputs._room_events(tick))
        def shared(raw):
            return [("lane", True, False, [], [("peer", True, raw)])]
        for change in (dict(natural_t1=clock["natural_t1"] + step), dict(pool_max_job_min=30),
                       dict(timeout_min=45), dict(overrun_at=2499), dict(idle=True)):
            changed = key(**change)
            self.assertNotEqual(inputs._room_events(old), inputs._room_events(changed))
            self.assertEqual(list(inputs._shared_changes(shared(old), shared(changed))), ["peer_room.run_clocks"])

    def test_room_key_ram_hint_coarsened_to_2gib(self):
        base = {"jobs": [], "cards": [], "ram_hint": {"0": ["提示值", 10.0]}}
        rk0 = self.m.room_key(base)
        self.assertEqual(self.m.room_key(dict(base, ram_hint={"0": ["提示值", 10.9]})), rk0)
        self.assertNotEqual(self.m.room_key(dict(base, ram_hint={"0": ["提示值", 12.0]})), rk0)

    def test_hist_share_short_jobs_suppressed_and_window_evicts(self):
        # 非池独立机（hosts=None）：同盘其他主机连续完成短任务不击穿缓存，累计达到 0.1 卡·时进入软刷新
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

        # 再完成 1 个 300s 任务（pb 常规累计达到 0.033 + 0.083 = 0.116 卡·时）触发软变化
        self.w.hist = list(self.w.hist) + [usage_row("big", "pb", self.now - 300, self.now, host="h9", cards=1.0)]
        self.w.forecast([], [], {}, self.now + 40, pol)
        self.assertEqual(self.w.plan["t"], t0)
        self.assertEqual(self.w.forecast_diag["reason"], "soft_throttled")

        # DecayAcc 30 天滑窗淘汰扣减 raw_h 与 late_h
        acc = self.m.DecayAcc(86400.0, self.now, 30 * 86400)
        acc.add("pb", 1.0, self.now - 3600, self.now, self.now)
        acc.add("pb", 1.0, self.now, self.now + 600, self.now)
        self.assertAlmostEqual(acc.raw_h["pb"], 1.0, places=4)
        self.assertAlmostEqual(acc.late_h, 600 / 3600.0, places=4)
        acc.value(self.now + 31 * 86400)
        self.assertEqual(acc.sig(), ((), 0.0))

    def test_peer_ends_and_timeout_discard(self):
        self.w.dep_idx = {("pb", "p1"): "pending"}
        self.w.dep_where = {("pb", "p1"): ("p2", 0.0, None)}
        self.w.peer_ends = {"p2": {("pb", "p1"): self.now + 3600}}
        self.w.forecast([], [], {}, self.now, self.pol)
        t0, k0, anch0 = self.w.plan["t"], self.w.plan_key, self.w._plan_anchors

        # 对端任务 ETA 漂 120s 命中缓存；漂 300s 等到软刷新窗口
        self.w.peer_ends["p2"][("pb", "p1")] = self.now + 3720
        self.w.forecast([], [], {}, self.now + 20, self.pol)
        self.assertEqual(self.w.plan["t"], t0)
        self.w.peer_ends["p2"][("pb", "p1")] = self.now + 3900
        self.w.forecast([], [], {}, self.now + 40, self.pol)
        self.assertEqual(self.w.plan["t"], t0)
        self.assertEqual(self.w.forecast_diag["reason"], "soft_throttled")

        self.w.forecast([], [], {}, self.now + 60, self.pol)
        self.assertEqual(self.w.plan["t"], self.now + 60)
        # 超时不发布本轮的 plan_key 与 _plan_anchors
        k_ok, anch_ok = self.w.plan_key, self.w._plan_anchors
        self.w.peer_ends["p2"][("pb", "p1")] = self.now + 7200
        with patch.object(self.m.common, "FORECAST_BUDGET_S", 0):
            self.w.forecast([], [], {}, self.now + 120, self.pol)
        self.assertTrue(self.w.forecast_diag["aborted"])
        self.assertEqual(self.w.forecast_diag["changed"], ["peer_ends"])
        self.assertEqual(self.w.plan_key, k_ok)
        self.assertEqual(self.w._plan_anchors, anch_ok)
        self.assertNotEqual(k_ok, k0)
        self.assertNotEqual(anch_ok, anch0)


class ForecastDiagTest(UnitBase, SmallTest):
    def setUp(self):
        super().setUp()
        self.now = self.hosts.freeze(1700000000.0)
        self.w.info = gpu_info("host-a", 2)
        self.req_a = dict(self.req(name="job-a", project="proj-a", ngpu=1), dur=10.0)

    def _run(self, offset):
        self.w.forecast([], [self.req_a], {}, self.now + offset, self.m.POLICY)
        return self.w.forecast_diag

    def test_inventory_uses_verified_samples(self):
        w = self.w
        w.gp_ok = True
        def read():
            return self.m.forecast.build_forecast_input(w, [], [], {}, self.now, self.m.POLICY).key["inventory"]
        cards = w.info["gpus"]
        initial = read()
        self.assertEqual(initial, tuple((g["i"], g["uuid"], None) for g in cards))
        for util in (89, 91, 87, 84):
            cards[0]["util"] = util
            self.assertEqual(read(), initial)
        for flag in ("gpus_stale", "gpu_error"):
            with patch.dict(w.info, {flag: True}):
                self.assertIsNone(read())
        w.gp_ok = False
        self.assertIsNone(read())
        w.gp_ok = True
        cards[0]["i"], cards[1]["i"] = 1, 0
        self.assertNotEqual(read(), initial)
        cards.clear()
        self.assertEqual(read(), ())

    def test_key_hit_duration_and_periodic(self):
        cold = self._run(0)
        self.assertIn("pool_holds", self.w.plan_key)
        self.assertNotIn("spare", self.w.plan_key)
        self.assertEqual((cold["reason"], cold["periodic"], cold["prev_age_s"]), ("cold", False, None))
        self.assertEqual((cold["passes"], cold["jobs"]), (1, 1))
        first = self.w.plan
        self.req_a["dur"] += 0.01
        hit = self._run(5)
        self.assertIs(self.w.plan, first)
        self.assertEqual((hit["reason"], hit["changed"], hit["prev_age_s"], hit["common_jobs"]), ("hit", [], 5, 1))
        for field in ("main_ms", "eta_hi_ms", "par_hints_ms", "passes"):
            self.assertEqual(hit[field], 0)
        self.req_a["dur"] += 1
        self.assertEqual(self._run(9)["reason"], "hit")
        self.req_a["dur"] += 4
        anchors = self.w._plan_anchors
        for offset in (10, 59):
            diag = self._run(offset)
            self.assertEqual((diag["reason"], diag["changed"], diag["passes"]), ("soft_throttled", ["wait.dur"], 0))
            self.assertIs(self.w.plan, first)
            self.assertIs(self.w._plan_anchors, anchors)
        changed = self._run(60)
        self.assertEqual((changed["reason"], changed["changed"], changed["time_only"]), ("changed", ["wait.dur"], 1))
        period = self.m.FORECAST_EVERY
        refresh = self._run(60 + period)
        self.assertEqual((refresh["reason"], refresh["changed"], refresh["periodic"], refresh["prev_age_s"]),
                         ("periodic", [], True, period))
        self.req_a["dur"] += 5
        self.assertEqual(self._run(60 + 2 * period)["changed"], ["wait.dur"])

    def test_status_peer_age_and_privacy(self):
        from labmon import users
        w = self.w
        w.peer_st = {"host-b": {"t": self.now - 5}, "host-c": {"t": self.now - 12}}
        w.peer = [("proj-b", 1, self.now - 60, self.now + 60)]
        self._run(0)
        w.peer = [("proj-b", 0.5, self.now - 60, self.now + 60)]
        self._run(1)
        w.write_status([], [], {}, self.m.POLICY, {}, self.now + 1)
        status = json.loads(Path(w.p.status).read_text())
        diag = status["forecast_diag"]
        self.assertEqual(diag["changed"], ["peer_share.cards"])
        self.assertEqual((diag["peer_age_max_s"], diag["peer_version"]), (13, self.now - 5))
        raw = json.dumps(diag)
        self.assertLess(len(raw), 1024)
        for part in ("proj-", "job-", "host-", "GPU-", str(self.d)):
            self.assertNotIn(part, raw)
        for admin in (False, True):
            cleaned = users._clean_host({"id": "host-a", "status": status}, set(), admin=admin)
            self.assertNotIn("forecast_diag", cleaned["status"])

    def test_queue_progress_and_derived_wait_duration_share_deadband(self):
        w = self.w
        qs = self.hosts.queues({"queue-a": ["job_s2|true # vram=1 est_min=10"]}, "proj-a")
        _, requests = w.requests(qs, False)
        peer = dict(name="job_s1", project="proj-a")
        w.peer_st = {"host-b": dict(info=gpu_info("host-b"), running=[peer])}
        for offset, minutes, reason in ((0, 34, "cold"), (10, 35, "hit"), (30, 38, "hit"),
                                        (59, 39, "soft_throttled"), (60, 39, "changed")):
            peer["prog_min"] = minutes
            w.queue_durs(qs)
            r = w.prep(requests[0], self.now + offset, {})
            self.assertEqual(r["dur"], minutes)
            w.forecast(qs, [r], {}, self.now + offset, self.m.POLICY)
            self.assertEqual(w.forecast_diag["reason"], reason)
        self.assertCountEqual(w.forecast_diag["changed"], ["durs", "wait.dur"])

    def test_share_anchor_and_competition_members(self):
        self._run(0)
        start = self.now - 120
        for t, share, reason in ((1, 0.304, "changed"), (2, 0.306, "hit"), (3, 0.34, "hit"),
                                 (4, 0.36, "soft_throttled"), (5, 0, "changed"), (6, 0.001, "changed")):
            self.w.peer = [("proj-b", share, start, self.now + 180)]
            self.assertEqual(self._run(t)["reason"], reason)
        self.w.peer = [("proj-c", 0.001, start, self.now + 180)]
        self.assertEqual(self._run(7)["reason"], "changed")

    def test_hard_events_override_pending_soft_change(self):
        w = self.w
        self._run(0)
        self.req_a["dur"] += 10
        self.assertEqual(self._run(1)["reason"], "soft_throttled")
        w.peer_st = {"host-b": {"pool_holds": [["list-a", "job-b"]]}}
        self.assertIn("pool_holds", self._run(2)["changed"])
        w.peer_st["host-b"]["pool_holds"].clear()
        self.assertEqual(self._run(3)["changed"], ["pool_holds"])
        for t, state in enumerate(("pending", "failed", "done"), 4):
            w.dep_idx[("proj-a", "job-b")] = state
            self.assertIn("dep_idx", self._run(t)["changed"])
            self.assertEqual(w.plan["t"], self.now + t)
        w.running["run-a"] = running_entry("job-c", "proj-a", ["GPU-host-a-0"], t0=self.now, key="run-a")
        self.assertIn("running", self._run(7)["changed"])
        w.running.clear()
        self.assertIn("running", self._run(8)["changed"])

    def test_soft_and_hard_pending_equivalence(self):
        fc, w = self.m.forecast, self.w
        req = self.req(project="p", ngpu=1, vram=10, est_min=10)
        need = self.m.need_mb(req["est"]["vram"])
        self.cards(need)
        w.forecast([], [req], {}, self.now, self.m.POLICY)
        req["dur"] += 10

        def sample(offset):
            return fc.build_forecast_input(w, [], [req], {}, self.now + offset, self.m.POLICY)

        self.assertEqual(sample(59).reuse, "soft_throttled")
        soft = sample(61)
        self.assertFalse(soft.reuse)
        self.assertNotEqual(soft.key, w.plan_key)
        self.assertTrue(fc.input._same_events(soft.key, w.plan_key))
        self.cards(need - 1)
        hard = sample(62)
        self.assertNotEqual(hard.key["fit"], soft.key["fit"])
        self.assertFalse(fc.input._same_events(hard.key, soft.key))

    def test_local_fit_and_real_admission_use_exact_free(self):
        w = self.w
        self.req_a = self.req(name="job-a", project="proj-a", ngpu=1, vram=10, est_min=10)
        need = self.m.need_mb(self.req_a["est"]["vram"])
        self.cards(need)
        self._run(0)
        self.req_a["dur"] += 6
        self.assertEqual(self._run(1)["reason"], "soft_throttled")
        for t, free, fits in ((2, need - 1, False), (3, need, True)):
            self.cards(free)
            calls = []
            w.place(self.req_a, w.snapshot({}), launch=lambda r, cs: calls.append(cs))
            self.assertEqual(bool(calls), fits)
            self.assertIn("fit", self._run(t)["changed"])
            self.assertEqual(w.plan["t"], self.now + t)
            self.assertFalse(w.excl_hold or w.gang_hold)

    def test_future_drift(self):
        def job(n, t, cards, **kw):
            return dict(name="job-%d" % n, t0=t, t1=t + 10, gpus=cards, **kw)

        def plan(*jobs):
            return {"lanes": [dict(project="proj-a", jobs=jobs)]}

        old = plan(*(job(n, 10, [0, 1]) for n in range(6)))
        new = plan(job(0, 30, [2], host="host-b"), job(1, 20, [0]), job(2, 12, [1, 0]),
                   job(3, 10, [1, 0], host="host-a"), job(4, 5, [2], run=True), job(6, 1, [0]))
        drift = self.m.forecast._plan_drift(old, new, "host-a")
        self.assertEqual(drift, dict(jobs=5, common_jobs=4, moved_host=1, moved_gpu=1, time_only=1,
                                     max_dt0_s=20, max_dt1_s=20, order_flips=0, tail_churn=2,
                                     first_diverge={"index": 2, "kind": "time_only"}))
