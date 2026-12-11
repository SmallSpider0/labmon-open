"""Issue #962 回归测试：拼卡 Processor-Sharing c_ref 归一化（根治双重惩罚）与新清单冷启动反向放大防护。"""
from __future__ import annotations

import unittest
from unittest import mock

from tests.sizes import MediumTest, SmallTest
from tests.worker.helpers import UnitBase, gpu_info


def _rec(name, mins, est=None, *, proj="bp", gpu="A100", conc=None, util=None, vram=None, tag=None, root=None, queue=None):
    """构造标准 usage.jsonl 历史记录。"""
    r = {"project": proj, "name": name, "min": float(mins), "rc": "0", "gpu": gpu}
    if est is not None:
        r["est_min"] = float(est)
    if conc is not None:
        r["conc"] = float(conc)
    if util is not None:
        r["gpu_util"] = float(util)
    if vram is not None:
        r["vram_peak"] = float(vram)
    if tag is not None:
        r["tag"] = tag
    if root is not None:
        r["root"] = root
    if queue is not None:
        r["queue"] = queue
    return r


def _sim_snap(ngpus=1, total_mb=40960.0):
    cards = [{"i": i, "uuid": f"G{i}", "total": total_mb, "hw_total": total_mb, "free": total_mb,
              "keep": 0.0, "other": 0.0, "ka": False, "backend": None, "unacct_mb": 0.0, "unacct_busy": False}
             for i in range(ngpus)]
    return {"cards": cards, "ngpus": ngpus, "os": "linux", "limit": 256.0, "mem_anon": 4.0,
            "room": 240.0, "margin": 8.0, "cpu_cap": 64.0, "cpu_room": 64.0, "jobs": [], "ext": [],
            "gp": [], "cpu": 0.0, "holds": {}, "tags": {}, "owner": set(), "unacct": set(),
            "unacct_info": {}, "ext_busy": set(), "ext_theirs": set(), "who": "对方",
            "kept": False, "guest": False, "cut": None, "brief": False, "gholds": {}, "gangs": {}, "gfirst": {}}


def _job_row(name, dur, *, vram=8.0, util=95.0, c_ref=1.0, durk=None, cut=None):
    d = {"name": name, "ngpu": 1, "vram": vram, "src": "历史", "ram": 4.0, "ram_src": "历史",
         "excl": None, "share_gpu": False, "cpus": 2.0, "cpu_src": "历史", "tag": None,
         "dur": dur, "durk": durk, "cut": dur * 1.2 if cut is None else cut, "hold": False,
         "deps": [], "deps_any": [], "gang": None, "cards": vram / 40.0}
    if util is not None:
        d["util"] = util
    if c_ref > 1.05:
        d["c_ref"] = c_ref
    return d


class Issue962PsCrefNormalizationTest(SmallTest, UnitBase):
    """核心单测：duration c_ref 记录、PS 相对倍率归一化、cut 保守守卫与实时进度保护。"""

    def test_duration_records_c_ref_only_above_threshold(self):
        # 仅 c_ref > 1.05 显式落盘，单跑/无 conc/纯估时/占位任务不膨胀字典
        hist_pack = [_rec("t_s1", 50.0, 50.0, conc=4.0), _rec("t_s2", 52.0, 50.0, conc=4.0)]
        d_pack = self.m.duration(hist_pack, {"name": "t_s9", "project": "bp", "est_min": 50.0}, "A100", k=1)
        self.assertEqual(d_pack.get("c_ref"), 4.0)
        self.assertEqual(self.m.dur_c_ref(d_pack), 4.0)

        hist_solo = [_rec("s_s1", 20.0, 20.0, conc=1.0), _rec("s_s2", 21.0, 20.0, conc=1.04)]
        d_solo = self.m.duration(hist_solo, {"name": "s_s9", "project": "bp", "est_min": 20.0}, "A100", k=1)
        self.assertNotIn("c_ref", d_solo)
        self.assertEqual(self.m.dur_c_ref(d_solo), 1.0)

        # same_dur 命中同估时 cur 分支时仅按 cur 实际参与样本算 c_ref
        hist_mix = [_rec("m_s1", 40.0, 40.0, conc=4.0), _rec("m_s2", 15.0, 20.0, conc=1.0)]
        d_cur = self.m.duration(hist_mix, {"name": "m_s9", "project": "bp", "est_min": 20.0}, "A100", k=1)
        self.assertNotIn("c_ref", d_cur)
        # ratio_dur 与占位任务校验
        d_rat = self.m.duration(hist_pack + [_rec("u_s1", 50.0, 50.0, conc=4.0)], {"name": "z_s1", "project": "bp", "est_min": 50.0}, "A100", k=1)
        self.assertEqual(d_rat.get("c_ref"), 4.0)
        d_hold = self.m.duration(hist_pack, {"name": "hold_1", "project": "bp", "est_min": 50.0}, "A100", k=1)
        self.assertNotIn("c_ref", d_hold)

    def test_double_penalty_eliminated_at_k4_with_solo_util(self):
        # 验收标准 1：历史仅含 conc=4（50m）完赛样本 + 同类单跑记录提供 util=95%（如 rc=143/同 tag），
        # 4 条 par=1 车道同卡拼卡推演保持 ~50m（倍率 1.0），绝不二次放大至 ~190m
        qs = self.hosts.queues({f"bp{i}": [f"job_s{i}|true  # tag=tg est_min=50"] for i in range(4)})
        for q in qs:
            q["project"] = "bp"
            (self.d / q["state"]).mkdir(parents=True, exist_ok=True)
        hist = [_rec("job_s0", 50.0, 50.0, conc=4.0, vram=8.0, tag="tg"),
                _rec("job_s9", 50.0, 50.0, conc=4.0, vram=8.0, tag="tg"),
                dict(_rec("job_s8", 15.0, 15.0, conc=1.0, util=95.0, vram=8.0, tag="tg"), rc="143")]
        self.hosts.usage("t", hist)
        w = self.hosts.worker("t")
        w.info = gpu_info("t", 1, total_mb=40960.0, gpu_name="A100")
        w.queue_durs(qs)
        self.assertEqual(w.durs[qs[0]["key"]]["job_s0"]["min"], 50.0)
        self.assertEqual(w.durs[qs[0]["key"]]["job_s0"]["c_ref"], 4.0)
        self.assertEqual(w.qest[qs[0]["key"]]["job_s0"].get("util"), 95.0)
        now = 1_000_000.0
        reqs = [w.prep(self.m.queue_req(qs[i], self.m.job_of(f"job_s{i}", "true # tag=tg est_min=50")), now, {}) for i in range(4)]
        w.forecast(qs, reqs, {}, now, self.m.POLICY)
        durs = [(j["t1"] - j["t0"]) / 60.0 for ln in w.plan["lanes"] for j in ln["jobs"]]
        self.assertEqual(len(durs), 4)
        for dm in durs:
            self.assertAlmostEqual(dm, 50.0, delta=0.5)

    def test_c_ref_concurrency_scaling_and_cut_conservative_guard(self):
        # 验收标准 2：单跑基准 k=4 正常减速；c_ref=4 基准在 k=4/2/1/6 按相对倍率缩放且 cut 与真放行严守保守下界
        F = self.m.forecast
        S = _sim_snap(1)
        cs = [S["cards"][0]]
        # 1) 纯单跑基准（c_ref=1）：k=4 时 3.8x 减速且 cut 同步拉长
        S["jobs"] = [{"hold": False, "vrel": None, "gpus": ["G0"], "util": 95.0} for _ in range(3)]
        d_s, c_s = F._dur_cut_on(_job_row("s", 50.0, util=95.0, c_ref=1.0), S, cs)
        self.assertAlmostEqual(d_s, 190.0, places=3)
        self.assertAlmostEqual(c_s, 60.0 * 3.8, places=3)
        # 2) c_ref=4 基准：k=4 → 50m；k=2 → 25m（cut 保守 60m）；k=1 → 13.16m（cut 保守 60m）；k=6 → 75m（cut 拉长 90m）
        r4 = _job_row("p", 50.0, util=95.0, c_ref=4.0, cut=60.0)
        d4, c4 = F._dur_cut_on(r4, S, cs)
        self.assertAlmostEqual((d4, c4), (50.0, 60.0), places=3)
        S["jobs"] = [{"hold": False, "vrel": None, "gpus": ["G0"], "util": 95.0}]
        d2, c2 = F._dur_cut_on(r4, S, cs)
        self.assertAlmostEqual(d2, 25.0, places=3)
        self.assertAlmostEqual(c2, 60.0, places=3)
        S["jobs"] = []
        d1, c1 = F._dur_cut_on(r4, S, cs)
        self.assertAlmostEqual(d1, 50.0 / 3.8, places=3)
        self.assertAlmostEqual(c1, 60.0, places=3)
        S["jobs"] = [{"hold": False, "vrel": None, "gpus": ["G0"], "util": 95.0} for _ in range(5)]
        d6, c6 = F._dur_cut_on(r4, S, cs)
        self.assertAlmostEqual(d6, 75.0, places=3)
        self.assertAlmostEqual(c6, 90.0, places=3)
        # 3) 真放行 override_hit 严守 duration cut（60m），不因 k=1 外推 13.16m 乐观放行
        w = self.hosts.worker("t")
        w.durs = {"bp": {"p": {"min": 50.0, "cut": 60.0, "c_ref": 4.0, "src": "同类", "cut_src": "50 × 1.2"}}}
        w.ovr = [{"kind": "deadline", "target": "borrow", "at": self.m.time.time() + 40 * 60}]
        self.assertEqual(w.override_hit({"key": "bp", "kind": "queue", "name": "p", "project": "bp"})[0], "deadline")

    def test_unknown_util_peer_prevents_false_speedup(self):
        # 同卡存在无 util 同伴时，保守按 u_self 补齐至不超过 c_ref * u_self，防误提速
        F = self.m.forecast
        S = _sim_snap(1)
        cs = [S["cards"][0]]
        r4 = _job_row("p", 50.0, util=95.0, c_ref=4.0)
        S["jobs"] = [{"hold": False, "vrel": None, "gpus": ["G0"]} for _ in range(3)]
        d4, c4 = F._dur_cut_on(r4, S, cs)
        self.assertAlmostEqual((d4, c4), (50.0, 60.0), places=3)
        S["jobs"] = [{"hold": False, "vrel": None, "gpus": ["G0"]}]
        d2, _ = F._dur_cut_on(r4, S, cs)
        self.assertAlmostEqual(d2, 25.0, places=3)
        # 4 个满载同伴 + 1 个已知同伴超出 c_ref 时不被错压
        S["jobs"] = [{"hold": False, "vrel": None, "gpus": ["G0"], "util": 95.0} for _ in range(4)]
        d5, _ = F._dur_cut_on(r4, S, cs)
        self.assertAlmostEqual(d5, 62.5, places=3)

    def test_measured_multitier_durk_takes_precedence_over_util(self):
        # 实测多档（conc=2: 30m, conc=4: 50m）优先走 durk(k)/durk(1)；无 diff 档（k=2/k=1）按 cr1=2.0 归一化
        hist = [_rec("m_s1", 30.0, 30.0, conc=2.0), _rec("m_s2", 50.0, 30.0, conc=4.0)]
        r_req = {"name": "m_s9", "project": "bp", "est_min": 30.0}
        dk = lambda k: self.m.duration(hist, r_req, "A100", k)
        F = self.m.forecast
        S = _sim_snap(1)
        cs = [S["cards"][0]]
        r = _job_row("m_s9", 30.0, util=95.0, c_ref=2.0, durk=dk)
        S["jobs"] = [{"hold": False, "vrel": None, "gpus": ["G0"], "util": 95.0} for _ in range(3)]
        self.assertAlmostEqual(F._dur_cut_on(r, S, cs)[0], 50.0, places=3)
        S["jobs"] = [{"hold": False, "vrel": None, "gpus": ["G0"], "util": 95.0}]
        self.assertAlmostEqual(F._dur_cut_on(r, S, cs)[0], 30.0, places=3)
        S["jobs"] = []
        self.assertAlmostEqual(F._dur_cut_on(r, S, cs)[0], 30.0 / 1.9, places=3)

    def test_ps_init_live_no_eta_live_prevents_d0_inflation(self):
        # 无实时进度 run_end 的单跑在跑任务（c_ref=4, t1=+50m）在后续 3 条独立车道拼入时不得反推 d0=190m 二次放大
        now = 1_000_000.0
        snap = _sim_snap(1)
        snap["jobs"] = [{"key": "live", "lane": "live", "project": "bp", "name": "l0", "t0": now, "t1": now + 3000.0,
                         "gpus": ["G0"], "vram": {"G0": 8192.0}, "ram": 4.0, "cpu": 2.0, "excl": None, "tag": None,
                         "hold": False, "ngpu": 1, "use": {}, "cards": 0.2, "util": 95.0, "_ps_cr": 4.0}]
        qs = [{"key": f"q{i}", "kind": "queue", "project": "bp", "allowed": None, "par": 1, "since": now,
               "jobs": [_job_row(f"p{i}", 50.0, util=95.0, c_ref=4.0)]} for i in range(3)]
        live_out = []
        out, st = self.m.simulate(now, snap, qs, set(), live_out=live_out)
        self.assertEqual((len(out), st), (3, {}))
        self.assertAlmostEqual((live_out[0]["t1"] - now) / 60.0, 50.0, delta=0.5)
        for e in out:
            self.assertAlmostEqual((e["t1"] - e["t0"]) / 60.0, 50.0, delta=0.5)
        # 反之：有真实实时进度（_eta_live=True，剩 50/3.8≈13.16m）时，3 同伴拼入合理拉长至 ~50m
        snap2 = _sim_snap(1)
        snap2["jobs"] = [dict(snap["jobs"][0], t1=now + 3000.0 / 3.8, _eta_live=True)]
        live_out2 = []
        self.m.simulate(now, snap2, qs, set(), live_out=live_out2)
        self.assertAlmostEqual((live_out2[0]["t1"] - now) / 60.0, 50.0, delta=0.5)

    def test_simulate_backlog_fluid_three_path_parity(self):
        # 验收标准 2：simulate（DES/Fluid）与 backlog_sched（DES/Fluid）在 k=4 与 k=2 三路径结果一致
        now = 1_000_000.0
        F = self.m.forecast
        for lanes_n, exp_dur_m in ((4, 50.0), (2, 25.0)):
            per_lane = 80 // lanes_n
            mk_qs = lambda ln=lanes_n, pl=per_lane: [
                {"key": f"q{k}", "kind": "queue", "project": f"p{k}", "allowed": None, "par": 1, "since": now,
                 "jobs": [_job_row(f"j{k}_{i}", 50.0, vram=8.0, util=95.0, c_ref=4.0) for i in range(pl)]}
                for k in range(ln)
            ]
            with mock.patch.object(F, "FLUID_ENABLED", False):
                o_s_des, _ = self.m.simulate(now, _sim_snap(1), mk_qs(), set(), horizon=86400 * 5)
            with mock.patch.object(F, "FLUID_ENABLED", True):
                o_s_flu, _ = self.m.simulate(now, _sim_snap(1), mk_qs(), set(), horizon=86400 * 5)
            view = self.m.shared_room(_sim_snap(1), [], now, model="A100")
            mk_bl = lambda ln=lanes_n, pl=per_lane: [
                {"key": f"q{k}", "project": f"p{k}", "par": 1, "since": now, "run": [], "hosts": ["h0"],
                 "jobs": [_job_row(f"j{k}_{i}", 50.0, vram=8.0, util=95.0, c_ref=4.0) for i in range(pl)]}
                for k in range(ln)
            ]
            with mock.patch.object(F, "FLUID_ENABLED", False):
                o_b_des, _ = self.m.backlog_sched(now, mk_bl(), {"h0": view}, horizon=86400 * 5)
            with mock.patch.object(F, "FLUID_ENABLED", True):
                o_b_flu, _ = self.m.backlog_sched(now, mk_bl(), {"h0": view}, horizon=86400 * 5)
            ends = [max(e["t1"] for e in o) - now for o in (o_s_des, o_s_flu, o_b_des, o_b_flu)]
            exp_total = per_lane * exp_dur_m * 60.0
            for end_s in ends:
                self.assertAlmostEqual(end_s, exp_total, delta=exp_total * 0.02)


class Issue962ColdStartRatioTest(SmallTest, UnitBase):
    """新清单冷启动反向放大防护与正常低估纠偏不退化测试。"""

    def test_one_sample_opposite_direction_shrinks_instead_of_reverse_amplifying(self):
        # 验收标准 3：项目旧比值 ×2.4 时，新清单首条高估完赛（60m vs est 240m）后停止反向放大并等权收缩
        old_hist = [_rec(f"old_s{i}", 60.0, 25.0, conc=1.0, root="/p", queue="q_old.txt") for i in range(5)]
        first_new = _rec("layer0_run", 60.0, 240.0, conc=4.0, root="/p", queue="q_new.txt")
        req = {"name": "layer1_run", "project": "bp", "est_min": 240.0, "root": "/p", "queue": "q_new.txt"}
        d = self.m.duration(old_hist + [first_new], req, "A100")
        self.assertAlmostEqual(d["min"], 240.0 * (2.0 / 3.0), places=3)
        self.assertGreaterEqual(d["cut"], 240.0)
        self.assertEqual(d.get("c_ref"), 4.0)
        self.assertEqual(self.m.dur_tier(d), 2)
        # >=2 条同类（同 base_name）保守高估样本被 borrowable 过滤（q=0.25 < 1/3）时，同样抑制反向放大
        same_cls_two = [_rec("layer0_s1", 60.0, 240.0, conc=1.0, root="/p", queue="q_new.txt"),
                        _rec("layer0_s2", 55.0, 240.0, conc=1.0, root="/p", queue="q_new.txt")]
        d2 = self.m.duration(old_hist + same_cls_two, req, "A100")
        self.assertAlmostEqual(d2["min"], 240.0 * (2.0 / 3.0), places=3)
        self.assertGreaterEqual(d2["cut"], 240.0)
        # 对称场景：项目旧比值 ×0.5，新清单首条实测远长于估时（120m vs est 60m）时收缩至 ×1.5，不向下压缩
        fast_hist = [_rec(f"fast_s{i}", 20.0, 40.0, conc=1.0, root="/p", queue="q_old.txt") for i in range(4)]
        slow_new = _rec("heavy0", 120.0, 60.0, conc=1.0, root="/p", queue="q_new.txt")
        d_sym = self.m.duration(fast_hist + [slow_new], {"name": "heavy1", "project": "bp", "est_min": 60.0, "root": "/p", "queue": "q_new.txt"}, "A100")
        self.assertAlmostEqual(d_sym["min"], 90.0, places=3)
        self.assertGreaterEqual(d_sym["cut"], 135.0)

    def test_zero_sample_scale_jump_suppresses_blind_project_amplification(self):
        # 0 样本新清单手写 est=240m（>=120、>=3×est_med=75、>act_med=60）时退回清单估时，且不穿透到异型号再放大
        hist = ([_rec(f"old_s{i}", 60.0, 25.0, gpu="A100") for i in range(5)]
                + [_rec(f"oth_s{i}", 200.0, 100.0, gpu="V100") for i in range(4)])
        d = self.m.duration(hist, {"name": "big_eval", "project": "bp", "est_min": 240.0}, "A100")
        self.assertEqual((d["min"], d["src"]), (240.0, "清单估时"))
        self.assertAlmostEqual(d["cut"], 360.0, places=3)

    def test_scale_jump_skipped_when_fine_tier_has_same_direction_sample(self):
        # 复审回归（4883535653）：新清单已有 1 条同向低估样本（240m→480m）或同向多条样本时，绝不误触发 0 样本尺度跳变回退
        old_hist = [_rec(f"old_s{i}", 60.0, 25.0, conc=1.0, root="/p", queue="q_old.txt") for i in range(5)]
        req = {"name": "layer1_run", "project": "bp", "est_min": 240.0, "root": "/p", "queue": "q_new.txt"}
        # 1) 细粒度 1 条同向低估样本（240m→480m）：保留项目级低估纠偏（×2.4 → 576m，cut=691.2m）
        one_under = _rec("layer0_run", 480.0, 240.0, conc=1.0, root="/p", queue="q_new.txt")
        d1 = self.m.duration(old_hist + [one_under], req, "A100")
        self.assertAlmostEqual(d1["min"], 576.0, places=3)
        self.assertGreaterEqual(d1["cut"], 480.0)
        # 2) 同前缀 1 条同向低估样本同样抑制尺度跳变误回退
        req_pre = {"name": "big_b", "project": "bp", "est_min": 240.0}
        d_pre = self.m.duration(old_hist + [_rec("big_a", 420.0, 240.0, conc=1.0)], req_pre, "A100")
        self.assertAlmostEqual(d_pre["min"], 576.0, places=3)
        # 3) 细粒度 2 条同类极端低估被 borrowable 过滤（240m→800m）时亦非 0 样本，保留项目级纠偏
        two_ext = [_rec("layer0_s1", 800.0, 240.0, conc=1.0, root="/p", queue="q_new.txt"),
                   _rec("layer0_s2", 820.0, 240.0, conc=1.0, root="/p", queue="q_new.txt")]
        d2 = self.m.duration(old_hist + two_ext, req, "A100")
        self.assertAlmostEqual(d2["min"], 576.0, places=3)
        # 4) 真正 0 样本新清单（仅保留旧清单历史）仍按尺度跳变退回清单估时
        d0 = self.m.duration(old_hist, req, "A100")
        self.assertEqual((d0["min"], d0["src"]), (240.0, "清单估时"))

    def test_same_scale_underestimation_keeps_full_correction(self):
        # 正常低估任务 100% 保留项目级纠偏能力（未达 120m、未达 3x、或未超过历史实测中位数）
        hist = [_rec(f"old_s{i}", 60.0, 25.0) for i in range(5)]
        self.assertAlmostEqual(self.m.duration(hist, {"name": "new_a", "project": "bp", "est_min": 30.0}, "A100")["min"], 72.0, places=3)
        self.assertAlmostEqual(self.m.duration(hist, {"name": "new_b", "project": "bp", "est_min": 100.0}, "A100")["min"], 240.0, places=3)
        hist_big = [_rec(f"big_s{i}", 144.0, 60.0) for i in range(5)]
        self.assertAlmostEqual(self.m.duration(hist_big, {"name": "new_c", "project": "bp", "est_min": 150.0}, "A100")["min"], 360.0, places=3)
        hist_deep = [_rec(f"d_s{i}", 200.0, 40.0) for i in range(5)] + [_rec(f"e_s{i}", 200.0, 40.0) for i in range(5)]
        self.assertAlmostEqual(self.m.duration(hist_deep, {"name": "new_d", "project": "bp", "est_min": 150.0}, "A100")["min"], 750.0, places=3)


class Issue962CrossHostCrefTest(MediumTest, UnitBase):
    """跨机 shared_room / _pack_priv / room_key / spec_for / backlog_sched 集成回归。"""

    def test_shared_room_pack_priv_room_key_and_backlog_roundtrip(self):
        now = 1_000_000.0
        F = self.m.forecast
        S = _sim_snap(1)
        # 在跑拼卡任务（c_ref=4）+ 单跑任务（c_ref=1）写进 shared_room：仅 c_ref>1.05 产出 ps_cr
        live_pack = {"key": "r0", "lane": "r0", "project": "bp", "name": "lp0", "t0": now, "t1": now + 3000.0,
                     "gpus": ["G0"], "vram": {"G0": 8192.0}, "ram": 4.0, "cpu": 2.0, "excl": None, "tag": None,
                     "hold": False, "ngpu": 1, "use": {}, "cards": 0.2, "util": 95.0, "_ps_cr": 4.0, "_ps_d0": 3000.0}
        live_solo = dict(live_pack, key="r1", lane="r1", name="ls1", _ps_cr=1.0)
        view = self.m.shared_room(S, [live_pack, live_solo], now, nrun=2, model="A100")
        self.assertEqual(view.get("ps_cr"), {"0": 4.0})
        # priv 压缩与还原：仅 c_ref > 1.05 附带 opt["cr"]，且 room_key 感知差异
        priv = F._pack_priv([{"key": f"qp{i}", "project": "bp", "par": 1, "since": now,
                              "jobs": [_job_row(f"p{i}", 50.0, util=95.0, c_ref=4.0)]} for i in range(4)], model="A100")
        self.assertEqual(priv[0]["j"][0][10].get("cr"), 4.0)
        v1 = dict(view, priv=priv)
        v2 = dict(view, ps_cr={"0": 2.0}, priv=priv)
        self.assertNotEqual(self.m.room_key(v1), self.m.room_key(v2))
        # 旧同伴缺 ps_cr/cr 平滑兼容 1.0；新同伴在 backlog_sched 统一堆内无双重惩罚
        H = self.m._RoomHost(v1, drop_book=True)
        self.assertEqual((H.own[0].get("_ps_cr"), H.own[1].get("_ps_cr")), (4.0, None))
        unp = F._unpack_priv("h0", priv, H, now)
        self.assertEqual(unp[0]["_chunks"][0][1].get("c_ref"), 4.0)
        po = {}
        view_empty = dict(self.m.shared_room(S, [], now, nrun=0, model="A100"), priv=priv)
        self.m.backlog_sched(now, [], {"h0": view_empty}, priv_out=po, priv_host="h0")
        self.assertEqual(len(po), 4)
        for pe in po.values():
            self.assertAlmostEqual((pe["t1"] - pe["t0"]) / 60.0, 50.0, delta=0.5)

    def test_hetero_spec_for_adapts_c_ref_and_fluid_spec_id(self):
        # 异构双型号：A100 仅 conc=4（50m, c_ref=4）、3090 仅 conc=1（20m, c_ref=1），spec_for 按目标机适配 c_ref
        hist = [_rec("h_s1", 50.0, 50.0, gpu="A100", conc=4.0), _rec("h_s2", 20.0, 50.0, gpu="3090", conc=1.0)]
        r_req = {"name": "h_s9", "project": "bp", "est_min": 50.0}
        dk = lambda k, model=None: self.m.duration(hist, r_req, model or "A100", k)
        dk._has_model = True
        x = _job_row("h_s9", 50.0, util=95.0, c_ref=4.0, durk=dk)
        va = self.m._RoomHost(self.m.shared_room(_sim_snap(1), [], 1000.0, model="A100"))
        vb = self.m._RoomHost(self.m.shared_room(_sim_snap(1), [], 1000.0, model="3090"))
        xa, xb = va.spec_for(x), vb.spec_for(x)
        self.assertEqual(xa.get("c_ref"), 4.0)
        self.assertNotIn("c_ref", xb)
        self.assertAlmostEqual(xb["dur"], 20.0, places=3)
        # _fluid_spec_id 区分不同 c_ref，不误合并同质流体批次
        F = self.m.forecast
        self.assertNotEqual(F._fluid_spec_id(_job_row("a", 50.0, util=95.0, c_ref=4.0)),
                            F._fluid_spec_id(_job_row("a", 50.0, util=95.0, c_ref=1.0)))

    def test_equal_dur_multi_conc_c_ref_preserved_across_pack_priv_and_shared_room(self):
        # 复审回归（4883535666）：conc=2 与 conc=4 实测等时长（均 30m）+ 单跑 util=95%，
        # 经真实 duration() -> _pack_priv/_unpack_priv 与 shared_room/_RoomHost 往返后，k=4/k=2/k=1 均与本机完全一致
        now = 1_000_000.0
        F = self.m.forecast
        hist = [_rec("eq_s1", 30.0, 30.0, conc=2.0, vram=8.0), _rec("eq_s2", 30.0, 30.0, conc=4.0, vram=8.0)]
        r_req = {"name": "eq_s9", "project": "bp", "est_min": 30.0}
        dk = lambda k, model=None: self.m.duration(hist, r_req, model or "A100", k)
        dk._has_model = True
        S = _sim_snap(1)
        cs = [S["cards"][0]]
        local_row = _job_row("eq_s9", 30.0, util=95.0, c_ref=2.0, durk=dk)
        # 1) _pack_priv -> _unpack_priv 往返：k=4 与本机一致均为 (30.0, 36.0)，绝不回退为 (60.0, 72.0)
        priv = F._pack_priv([{"key": f"q{i}", "project": "bp", "par": 1, "since": now, "jobs": [local_row]} for i in range(4)], model="A100")
        H = self.m._RoomHost(self.m.shared_room(S, [], now, nrun=0, model="A100"), drop_book=True)
        unp = F._unpack_priv("h0", priv, H, now)
        unp_row = unp[0]["_chunks"][0][1]
        for peers_n in (0, 1, 3, 4):
            S["jobs"] = [{"hold": False, "vrel": None, "gpus": ["G0"], "util": 95.0} for _ in range(peers_n)]
            d_loc, c_loc = F._dur_cut_on(local_row, S, cs, model="A100")
            d_rem, c_rem = F._dur_cut_on(unp_row, S, cs, model="A100")
            self.assertAlmostEqual(d_rem, d_loc, places=3)
            self.assertAlmostEqual(c_rem, c_loc, places=3)
        self.assertAlmostEqual(d_loc, 37.5, places=3)
        # 2) shared_room -> _RoomHost 往返：在跑任务经 _ps_factor 在 k=4 严格 1.0，不双重惩罚
        live = {"key": "r0", "lane": "r0", "project": "bp", "name": "eq_s9", "t0": now, "t1": now + 1800.0,
                "gpus": ["G0"], "vram": {"G0": 8192.0}, "ram": 4.0, "cpu": 2.0, "excl": None, "tag": None,
                "hold": False, "ngpu": 1, "use": {}, "cards": 0.2, "util": 95.0, "durk": dk, "_dur1": 30.0}
        view = self.m.shared_room(S, [live], now, nrun=1, model="A100")
        H2 = self.m._RoomHost(view, drop_book=True)
        peers4 = [H2.own[0]] + [{"hold": False, "vrel": None, "gpus": ["c0"], "util": 95.0} for _ in range(3)]
        self.assertAlmostEqual(F._ps_factor(H2.own[0], peers4, model="A100"), 1.0, places=3)
        # 3) conc=1 (30m) + conc=4 (30m) 组合（cr1=1.0, cr4=4.0）同样跨机保留，且 _fluid_dk_sig 区分不同 c_ref 曲线
        hist14 = [_rec("e14_s1", 30.0, 30.0, conc=1.0), _rec("e14_s2", 30.0, 30.0, conc=4.0)]
        dk14 = lambda k, model=None: self.m.duration(hist14, {"name": "e14_s9", "project": "bp", "est_min": 30.0}, model or "A100", k)
        dk14._has_model = True
        dk1_only = lambda k, model=None: self.m.duration(hist14[:1], {"name": "e14_s9", "project": "bp", "est_min": 30.0}, model or "A100", k)
        dk1_only._has_model = True
        self.assertNotEqual(F._fluid_dk_sig({"durk": dk14, "dur": 30.0, "cut": 36.0}),
                            F._fluid_dk_sig({"durk": dk1_only, "dur": 30.0, "cut": 36.0}))
        priv14 = F._pack_priv([{"key": "q14", "project": "bp", "par": 1, "since": now,
                                "jobs": [_job_row("e14_s9", 30.0, util=95.0, durk=dk14)]}], model="A100")
        self.assertIsInstance(priv14[0]["j"][0][10].get("cr"), dict)
        self.assertNotEqual(self.m.room_key(dict(view, priv=priv)), self.m.room_key(dict(view, ps_cr={"0": 2.0}, priv=priv)))
        po = {}
        self.m.backlog_sched(now, [], {"h0": dict(self.m.shared_room(S, [], now, nrun=0, model="A100"), priv=priv)}, priv_out=po, priv_host="h0")
        for pe in po.values():
            self.assertAlmostEqual((pe["t1"] - pe["t0"]) / 60.0, 30.0, delta=0.5)


if __name__ == "__main__":
    unittest.main()
