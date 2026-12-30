"""推演 vs 真放行口径一致性不变量测试防线（Issue #922）。

核心不变量棘轮：
1. 在同一时刻 t = now、相同资源快照与队列下，凡真放行（Worker.snapshot + place_tick / sched.place / admit）
   判为「不可放行」的任务，推演（simulate / shadow / shared_room + backlog_sched）绝不得在同一时刻 t = now
   判为当场可放行（除代码中显式声明且与文档 1:1 同步的 SIM_ADMIT_SIMPLIFICATIONS ② 类刻意简化白名单外）；
2. 真放行判为「可放行」的场景，推演在 t = now 保持选卡、排序与放行一致性；
3. 白名单常量 SIM_ADMIT_SIMPLIFICATIONS 与 docs/worker.md、docs/scheduler.md 双向同步且仅含合理 ② 类项。
"""
from __future__ import annotations

import copy
import json
import os
from unittest import mock
from pathlib import Path
import re
import tempfile
import time as _real_time

from tests.fixtures import Hosts, ROOT, worker_module
from tests.sizes import MediumTest, SmallTest


def _host_info(hid, ngpus=1, *, total_mb=24576.0, free_mb=None, mem_gb=128.0, cpu=16.0):
    fr = total_mb if free_mb is None else free_mb
    return {
        "os": "linux",
        "gpus": [{"i": i, "uuid": f"GPU-{hid}-{i}", "name": "RTX4090", "total": float(total_mb),
                  "used": max(0.0, float(total_mb) - float(fr)), "free": float(fr), "util": 0.0}
                 for i in range(ngpus)],
        "mem": {"limit": float(mem_gb), "anon": 2.0, "ws": 2.0, "oom_kill": 0},
        "cpu_quota": float(cpu), "cpu_quota_src": "cgroup",
    }


NOW = 1_700_000_000.0


def _card(i=0, *, total=24576.0, free=None, keep=0.0, other=0.0, ka=False,
          backend=None, vram_cap=None, unacct_mb=0.0, unacct_busy=False,
          sim_free=None, drv_res=None):
    c = {
        "i": i, "uuid": f"G{i}", "total": float(total),
        "free": float(total - other - keep if free is None else free),
        "keep": float(keep), "other": float(other), "ka": bool(ka),
        "backend": backend, "unacct_mb": float(unacct_mb),
        "unacct_busy": bool(unacct_busy), "unacct_why": "外部（如宿主机）占卡" if unacct_busy else "",
    }
    if vram_cap is not None:
        c["vram_cap"] = float(vram_cap)
    if sim_free is not None:
        c["sim_free"] = float(sim_free)
    if drv_res is not None:
        c["drv_res"] = float(drv_res)
    return c


def _snap(cards, *, jobs=(), ext=(), gp=(), cpu=None, room=128.0, margin=8.0, limit=128.0,
          cpu_cap=16, cpu_room=16.0, owner=(), unacct=(), unacct_info=None, tags=None,
          kept=False, cut=None, ufull=(), holds=None):
    u_set = set(unacct)
    u_info = dict(unacct_info or {})
    for u in u_set:
        u_info.setdefault(u, {"mb": 2048.0, "busy": True, "why": "外部（如宿主机）占卡"})
    s = {
        "cards": list(cards), "ngpus": len(cards), "os": "linux",
        "limit": limit, "room": room, "margin": margin,
        "cpu_cap": cpu_cap, "cpu_room": cpu_room,
        "jobs": [copy.deepcopy(j) for j in jobs], "ext": list(ext), "gp": list(gp), "cpu": cpu,
        "holds": dict(holds or {}), "tags": dict(tags or {}),
        "owner": set(owner), "unacct": u_set, "unacct_info": u_info,
        "who": "对方" if kept else "labmon 之外的进程", "kept": bool(kept),
        "cut": cut, "brief": False, "gholds": {}, "gangs": {}, "gfirst": {},
    }
    if ufull:
        s["ufull"] = set(ufull)
    return s


def _spec(name="j1", *, key=None, project="pa", ngpu=1, vram=10.0, ram=4.0, cpus=2,
          excl=None, share_gpu=False, tag=None, dur=30.0, cut=None, hold=False,
          allowed=None, src="同类历史", ram_src="同类历史", cpu_src="同类历史",
          deps=(), deps_any=(), cards=None, util=None):
    return {
        "key": key or f"q:{name}", "project": project, "name": name,
        "ngpu": ngpu, "vram": float(vram), "ram": float(ram), "cpus": int(cpus),
        "excl": excl, "share_gpu": bool(share_gpu), "tag": tag,
        "dur": dur, "cut": (dur * 1.2 if dur is not None else None) if cut is None else cut,
        "hold": bool(hold), "allowed": allowed, "deps": list(deps), "deps_any": list(deps_any),
        "src": src, "ram_src": ram_src, "cpu_src": cpu_src,
        "cards": float(ngpu if cards is None else cards),
        **({"util": float(util)} if util is not None else {}),
    }


def _run_job(name, gpus, *, t0=NOW - 600, t1=NOW + 1800, vram_mb=10240.0, ram=4.0, cpu=2.0,
             excl=None, tag=None, hold=False, project="pa", use=None, est_t1=None,
             reclaim=None, ram_src="同类历史", util=None):
    j = {
        "key": f"run:{name}", "lane": f"run:{name}", "project": project, "name": name,
        "t0": t0, "t1": t1, "gpus": list(gpus),
        "vram": {u: float(vram_mb) for u in gpus}, "ram": float(ram), "cpu": float(cpu),
        "excl": excl, "tag": tag, "hold": bool(hold), "ngpu": len(gpus),
        "use": dict(use or {}), "cards": float(len(gpus)), "ram_src": ram_src,
    }
    if est_t1 is not None:
        j["est_t1"], j["est_end"] = float(est_t1), True
    if reclaim is not None:
        j["reclaim"] = [list(ev) for ev in reclaim]
    if util is not None:
        j["util"] = float(util)
    return j


def _assert_t_now_parity(tc, m, snap, spec, *, now=NOW, expect_real_ok=False,
                         check_backlog=True, pol=None, card_cap=None, card_cap_until=None,
                         q_extra=None, note=""):
    """核心 t = now 双向不变量断言：比较真放行 sched.place、simulate 与 shared_room+backlog_sched。"""
    s_real = copy.deepcopy(snap)
    cs_real, why_real, _ = m.place(dict(spec), s_real, now)
    real_ok = cs_real is not None
    tc.assertEqual(real_ok, expect_real_ok, f"[{note}] 真放行结果不符: cs={cs_real}, why={why_real}")

    q = {"key": "q1", "kind": "queue", "project": spec["project"], "allowed": spec.get("allowed"),
         "par": 2 if q_extra else 1, "since": now, "jobs": [dict(spec)], **(q_extra or {})}
    out_sim, _ = m.simulate(now, copy.deepcopy(snap), [q], set(), snap.get("cut"),
                            pol=pol or m.POLICY, card_cap=card_cap, card_cap_until=card_cap_until)
    sim_now = bool(out_sim and out_sim[0]["t0"] <= now + 1e-6)
    if not real_ok:
        tc.assertFalse(sim_now, f"[{note}] 真放行拒放({why_real})，但 simulate 在 t=now 幽灵放行: {out_sim}")
    else:
        tc.assertTrue(sim_now, f"[{note}] 真放行可放，但 simulate 在 t=now 未放行: {out_sim}")

    if check_backlog:
        s_sim = m.sim_snapshot(copy.deepcopy(snap), snap.get("cut"))
        if snap.get("ufull"):
            s_sim["ufull"] = set(snap["ufull"])
        view = m.shared_room(s_sim, s_sim["jobs"], now, snap.get("cut"), nrun=len(s_sim["jobs"]),
                             card_cap=card_cap, card_cap_until=card_cap_until)
        bl_l = [{"key": "sh1", "project": spec["project"], "par": q["par"], "since": now,
                 "hosts": ["h0"], "run": [], "jobs": [dict(spec)], **(q_extra or {})}]
        out_bl, _ = m.backlog_sched(now, bl_l, {"h0": view}, {}, set(), pol=pol or m.POLICY)
        bl_now = bool(out_bl and out_bl[0]["t0"] <= now + 1e-6)
        if not real_ok:
            tc.assertFalse(bl_now, f"[{note}] 真放行拒放({why_real})，但 backlog_sched 在 t=now 幽灵放行: {out_bl}")
        else:
            tc.assertTrue(bl_now, f"[{note}] 真放行可放，但 backlog_sched 在 t=now 未放行: {out_bl}")
    return cs_real, s_real.get("code"), out_sim


class FirstDispatchMixin:
    def _dispatch(self, lanes, snaps, pol, **kw):
        views = {h: self.m.shared_room(s, s["jobs"], NOW, nrun=len(s["jobs"])) for h, s in snaps.items()}
        runner = self.m.forecast._BacklogRunner(NOW, lanes, views, pol=pol, **kw)
        runner._tick(NOW, lambda t: None)
        return runner

    def _admit(self, lanes, snap, pol, *, shadow=lambda r: None, **kw):
        reqs = [dict(x, key=q["key"], since=q["since"]) for q in lanes for x in q["jobs"]]
        ran = []

        def launch(r):
            cs, why, res = self.m.place(r, snap, NOW)
            if cs is None:
                return why, res
            ran.append(r["name"])
            snap["jobs"].append(self.m.acct_job(r, cs, NOW, NOW + r["dur"] * 60, snap["cpu_cap"], len(snap["cards"])))

        waiting = self.m.admit(reqs, kw.get("focus", set()), pol, kw.get("use", {}), NOW, launch, shadow,
                               cuse=kw.get("cuse"), holds=snap["holds"])
        return ran, waiting


class SimAdmitParityMatrixTest(FirstDispatchMixin, SmallTest):
    """覆盖全边界场景的 t = now 推演 vs 真放行一致性不变量矩阵。"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._td = tempfile.TemporaryDirectory()
        cls.m = worker_module(Path(cls._td.name))

    @classmethod
    def tearDownClass(cls):
        cls._td.cleanup()
        super().tearDownClass()

    def test_host_filter_and_failed_probe_keep_state(self):
        pool = {"h0": 1, "h1": 4, "h2": 2, "h3": 2}
        hosts = self.m.eligible_hosts(list(pool), 2, pool.get)
        self.assertEqual(hosts, ["h2", "h3", "h1"])
        snap = _snap([_card()], jobs=[_run_job("busy", ["G0"])])
        before = copy.deepcopy(snap)
        cards, _, res = self.m.evaluate_candidate(_spec("first", excl="gpu"), snap, NOW, probe=True, dyn=2)
        self.assertIsNone(cards)
        self.assertTrue(res)
        self.assertEqual(snap, before)

    def test_fair_scope_landing_uses_target_weight(self):
        scope = dict(pools=["a", "b"], hosts={"a": ["h"], "b": ["k"]}, revision="v")
        lanes = [dict(key=p, project=p, since=NOW, hosts=["h"], par=1, run=[],
                      jobs=[_spec(p, project=p, vram=20, excl="gpu")]) for p in ("p", "q")]
        for pw, first in (({"u": 2}, "p"), ({}, "q")):
            pol = dict(self.m.POLICY, pool="a", own={"p": "u", "q": "v"}, pw=pw, fair_scope=scope,
                       fair_exempt_projects=[])
            kw = dict(use={"p": 6, "q": 4}, cuse={"p": 6, "q": 4})
            ran, _ = self._admit(lanes, _snap([_card()]), pol, **kw)
            other = dict(pol=dict(pol, pool="b"), use={"p": 1, "q": 3}, cuse={"p": 1, "q": 3},
                         peer_runs=[], peer_wait=[])
            runner = self._dispatch(lanes, {"h": _snap([_card()])}, pol, use={"p": 5, "q": 1},
                                    cuse={"p": 5, "q": 1}, host_pool={"h": "a"}, pools={"b": other})
            self.assertEqual(ran, [first])
            self.assertEqual(runner.out[0]["name"], first)
            self.assertEqual(len(runner.books["a"].active_sim), 1)
            self.assertFalse(runner.books["b"].active_sim)

    def test_first_dispatch_stable_fair_order(self):
        pol = dict(self.m.POLICY, own={"p": "u", "q": "u", "r": "v"}, pw={"u": 2}, w={"p": 3})
        for age, focus, debt, first in [(90, set(), 2, "early"), (10, set(), 2, "early"), (0, set(), 2, "late"),
                                        (90, {"q"}, 2, "focus"), (90, {"q"}, 8, "light")]:
            with self.subTest(age=age, focus=focus, debt=debt):
                kw = dict(focus=focus, use={"p": 3, "q": 2}, cuse={"p": debt, "r": 2})
                lanes = [dict(key=k, project=p, since=NOW - a, hosts=["h0", "h1"], par=2,
                              run=[(p, "active", NOW + 600, 1)] if k == "z" else [],
                              jobs=[_spec(n, project=p, vram=20)])
                         for k, p, a, n in [("z", "p", age, "early"), ("a", "p", 10, "late"),
                                            ("b", "q", 100, "focus"), ("c", "r", 100, "light")]]
                ran, _ = self._admit(lanes, _snap([_card()]), pol, **kw)
                runner = self._dispatch(lanes, {"h0": _snap([_card()]), "h1": _snap([_card()])}, pol, **kw)
                self.assertEqual(ran, [first])
                # 同项目同刻入窗时，真放行保留登记序，推演按清单键稳定排序。
                expected = "late" if age == 10 else first
                self.assertEqual(runner.out[0]["name"], expected)
                reverse = self._dispatch(lanes[::-1], {"h0": _snap([_card()]), "h1": _snap([_card()])}, pol, **kw)
                self.assertEqual(reverse.out[0]["name"], expected)

    def test_first_dispatch_wait_cap_backfill_and_tag(self):
        pol = dict(self.m.POLICY, cap=600)
        for age, tag, dur, ok in [(599, None, 60, True), (600, None, 60, False),
                                  (600, None, 25, True), (600, "full", 60, True)]:
            with self.subTest(age=age, tag=tag, dur=dur):
                snap = _snap([_card()], jobs=[_run_job("busy", ["G0"], tag="full")], tags={"full": 1})
                lanes = [dict(key=x["key"], project=x["project"], since=NOW - a, hosts=["h"], jobs=[x])
                         for x, a in [(_spec("head", vram=20, tag=tag), age), (_spec("tail", dur=dur), 1)]]
                ran, waiting = self._admit(lanes, copy.deepcopy(snap), pol, shadow=lambda r: NOW + 1800)
                self.assertEqual(bool(waiting[0][2].get("barrier")), age >= 600 and not tag)
                self.assertEqual(ran, ["tail"] if ok else [])
                runner = self._dispatch(lanes, {"h": snap}, pol)
                self.assertEqual([e["name"] for e in runner.out], ran)

    def test_unknown_shadow_does_not_waive_wait_cap(self):
        pol = dict(self.m.POLICY, cap=600)
        snap = _snap([_card()], jobs=[_run_job("busy", ["G0"])])
        lanes = [dict(key=x["key"], project=x["project"], since=NOW - a, hosts=["h"], jobs=[x])
                 for x, a in [(_spec("head", vram=20), 600), (_spec("tail", dur=60), 1)]]
        ran, waiting = self._admit(lanes, copy.deepcopy(snap), pol)
        self.assertTrue(waiting[0][2]["barrier"])
        self.assertEqual(ran, [])
        runner = self._dispatch(lanes, {"h": snap}, pol, horizon=300)
        self.assertEqual(runner.out, [])

    def test_first_dispatch_exclusive_card_keeps_other_card_available(self):
        pol = dict(self.m.POLICY, cap=600)
        snap = _snap([_card(), _card(1)], jobs=[_run_job("busy", ["G0"]), _run_job("busy2", ["G1"])])
        lanes = [dict(key=x["key"], project=x["project"], since=NOW - a, hosts=["h"], jobs=[x])
                 for x, a in [(_spec("exclusive", excl="gpu"), 10), (_spec("tail", dur=60), 1)]]
        live = copy.deepcopy(snap)
        ran, waiting = self._admit(lanes, live, pol)
        self.assertFalse(waiting[0][2].get("barrier"))
        self.assertEqual(live["holds"]["q:exclusive"]["cards"], ["G0"])
        self.assertEqual(ran, ["tail"])
        runner = self._dispatch(lanes, {"h": snap}, pol)
        self.assertEqual([(e["name"], e["gpus"]) for e in runner.out], [(ran[0], [1])])

    def test_parallel_launch_step_per_host_and_empty_card(self):
        for count, hosts, level, delay in [(1, 1, 0, 60), (2, 1, 0, 0), (1, 2, 0, 0), (1, 1, 2, 0)]:
            with self.subTest(cards=count, hosts=hosts, level=level):
                snap = _snap([_card(i) for i in range(count)])
                views = {str(i): self.m.shared_room(snap, [], NOW) for i in range(hosts)}
                q = dict(key="lane", kind="queue", since=NOW, par=2, par_lvl=level, allowed=None, project="pa",
                         hosts=list(views), jobs=[_spec("one"), _spec("two")])
                out, stuck = self.m.backlog_sched(NOW, [q], views)
                self.assertEqual(stuck, {})
                self.assertEqual([e["t0"] for e in out], [NOW, NOW + delay])
                if hosts == 1:
                    sim, stuck = self.m.simulate(NOW, snap, [q], set())
                    self.assertEqual([e["t0"] for e in sim], [e["t0"] for e in out])

    def test_dependency_unlock_inside_observation_window(self):
        # 第二行晚入窗，仍应在第一行的观察窗到期时醒来。
        snap = _snap([_card()])
        lane = dict(key="lane", project="pa", hosts=["h"], par=2, kind="queue", since=NOW, allowed=None,
                    jobs=[_spec("one"), _spec("two", deps=["gate"])])
        ends = {("pa", "gate"): NOW + 15}
        sim, _ = self.m.simulate(NOW, snap, [lane], set(), ends=ends)
        shared, _ = self.m.backlog_sched(NOW, [lane], {"h": self.m.shared_room(snap, [], NOW)}, ends=ends)
        self.assertEqual([[e["t0"] - NOW for e in out] for out in (sim, shared)], [[0, 60], [0, 60]])

    def test_running_lane_keeps_only_remaining_observation_window(self):
        active = dict(_run_job("active", ["G0"], t0=NOW - 15), lane="lane")
        snap = dict(_snap([_card()], jobs=[active]), par_t={"lane": NOW - 15})
        orig = copy.deepcopy(snap)
        q = dict(key="lane", kind="queue", project="pa", since=NOW, par=2, par_lvl=1, allowed=None,
                 hosts=["h"], run=[("pa", "active", active["t1"])], jobs=[_spec("next")])
        view = self.m.shared_room(snap, snap["jobs"], NOW, nrun=1)
        sim, _ = self.m.simulate(NOW, snap, [q], set())
        shared, _ = self.m.backlog_sched(NOW, [q], {"h": view})
        self.assertEqual([e["t0"] for e in sim], [NOW + 45])
        self.assertEqual([e["t0"] for e in shared], [NOW + 45])
        self.assertEqual(snap, orig)

    def test_vram_hist_other_and_keep_no_ghost_admit_or_false_nofit(self):
        # 1) 卡 24 GiB、外部 other=10 GiB（free=14 GiB）、历史估 vram=20 GiB：真放行拒放，推演不得因 total 缩水幽灵放行
        s_other = _snap([_card(0, total=24576, other=10240, free=14336)])
        hist_big = _spec("big_h", vram=20.0, src="同类历史")
        _assert_t_now_parity(self, self.m, s_other, hist_big, expect_real_ok=False, note="other+hist_big")

        # 2) 显式提示值 vram=18 GiB（< 24 GiB 但 > 14 GiB）：真放行与 sim_snapshot 均判 vram（res=True），绝不误报 nofit_vram
        hint_mid = _spec("hint_m", vram=18.0, src="提示值")
        s_sim = self.m.sim_snapshot(copy.deepcopy(s_other), None)
        _, _, res_real = self.m.place(dict(hint_mid), copy.deepcopy(s_other), NOW)
        s_chk = copy.deepcopy(s_sim)
        cs_sim, _, res_sim = self.m.place(dict(hint_mid), s_chk, NOW)
        self.assertIsNone(cs_sim)
        self.assertTrue(res_real and res_sim)
        self.assertEqual(s_chk["code"], "vram")

        # 3) 借用机 keep=8 GiB：保留物理 total 与 keep，独占卡超 total-keep 两侧一致拒放
        s_keep = _snap([_card(0, total=24576, keep=8192, free=16384)], kept=True)
        excl_big = _spec("x_keep", vram=18.0, excl="gpu", src="提示值")
        _assert_t_now_parity(self, self.m, s_keep, excl_big, expect_real_ok=False, note="keep+xgpu_nofit")
        # 放得下的任务两侧一致放行
        ok_fit = _spec("ok_fit", vram=10.0, src="提示值")
        _assert_t_now_parity(self, self.m, s_keep, ok_fit, expect_real_ok=True, note="keep+ok")

    def test_ext_gpu_proc_and_ext_cpu_block_excl_in_sim_and_backlog(self):
        # 1) 可见外部 GPU 进程仅占 200 MB（未触发 unacct）：真放行判 xgpu_theirs/xhost_theirs，推演绝不得当场放行
        gp_ext = [{"uuid": "G0", "owner": "other", "job": None, "mb": 200.0, "hpid": 9999, "comm": "python", "ka": False, "_j": None}]
        s_gp = _snap([_card(0, total=24576, other=200, free=24376)], gp=gp_ext)
        _assert_t_now_parity(self, self.m, s_gp, _spec("xg", excl="gpu", vram=4.0), expect_real_ok=False, note="gp+xgpu")
        _assert_t_now_parity(self, self.m, s_gp, _spec("xh", excl="host", vram=4.0), expect_real_ok=False, note="gp+xhost")

        # 2) 旧 gpu_queue.sh 占卡同样阻止独占放行
        s_ext = _snap([_card(0)], ext=[{"name": "legacy1", "gpus": ["G0"], "hold": False}])
        _assert_t_now_parity(self, self.m, s_ext, _spec("xg_ext", excl="gpu", vram=4.0), expect_real_ok=False, note="ext+xgpu")

        # 3) 外部 CPU 占用 > VOID_CPU：真放行判 xhost_theirs，simulate 与 backlog_sched 均不得当场放行
        s_cpu = _snap([_card(0)], cpu=self.m.VOID_CPU + 1.0)
        _assert_t_now_parity(self, self.m, s_cpu, _spec("xh_cpu", excl="host", vram=4.0), expect_real_ok=False, note="ocpu+xhost")

        # 4) 无外部进程、仅有小额 other（< UNACCT_VRAM_MB）的独占卡：真放行与推演均正常放行（不误杀）
        s_mild = _snap([_card(0, total=24576, other=256, free=24320)])
        _assert_t_now_parity(self, self.m, s_mild, _spec("xg_ok", excl="gpu", vram=4.0), expect_real_ok=True, note="mild_other+xgpu")

    def test_gpu_cpu_flex_and_busy_cards_use_unified_ext_busy(self):
        # 纯 CPU 挤满配额，仅 G0 有可见外部 GPU 进程：真放行快照与 sim_snapshot 上 gpu_cpu_flex / busy_cards 均不得当空卡
        gp_ext = [{"uuid": "G0", "owner": "other", "job": None, "mb": 200.0, "hpid": 8888, "comm": "ext", "ka": False, "_j": None}]
        cpu_hog = _run_job("hog", [], vram_mb=0.0, ram=4.0, cpu=16.0)
        s_real = _snap([_card(0, other=200, free=24376)], jobs=[cpu_hog], gp=gp_ext, cpu_cap=16, cpu_room=16.0)
        s_sim = self.m.sim_snapshot(copy.deepcopy(s_real), None)
        req = _spec("g1", ngpu=1, vram=4.0, cpus=2)
        self.assertIsNone(self.m.gpu_cpu_flex(req, s_real, 2)[0])
        self.assertIsNone(self.m.gpu_cpu_flex(req, s_sim, 2)[0])
        self.assertIn("G0", self.m.sched.busy_cards(s_real))
        self.assertIn("G0", self.m.sched.busy_cards(s_sim))

        # 对比：G1 为真纯空卡时，真放行与 sim_snapshot 均允许在 G1 弹性放行
        s2_real = _snap([_card(0, other=200, free=24376), _card(1)], jobs=[cpu_hog], gp=gp_ext, cpu_cap=16, cpu_room=16.0)
        s2_sim = self.m.sim_snapshot(copy.deepcopy(s2_real), None)
        self.assertEqual(self.m.gpu_cpu_flex(req, s2_real, 2)[0], {"G1"})
        self.assertEqual(self.m.gpu_cpu_flex(req, s2_sim, 2)[0], {"G1"})

    def test_borrow_owner_and_ka_stuck_block_t_now_vs_forecast_jitter(self):
        # 1) 不可停保活（ka=True）：无论默认 sim_snapshot 还是 keep_owner=True 均严格在 t=now 拦截
        s_ka = _snap([_card(0, ka=True)], owner={"G0"}, kept=True)
        _assert_t_now_parity(self, self.m, s_ka, _spec("b2", vram=4.0), expect_real_ok=False, note="ka_stuck")
        # 2) 借用机瞬态超出预留（S["owner"]，ka=False）：shadow/assign_pool_holds 走 keep_owner=True 严格在 t=now 拦截
        s_own = _snap([_card(0)], owner={"G0"}, kept=True)
        q = {"key": "q1", "kind": "queue", "project": "pa", "allowed": None, "par": 1, "since": NOW, "jobs": [_spec("b1", vram=4.0)]}
        out_keep, _ = self.m.simulate(NOW, copy.deepcopy(s_own), [q], set(), None, pol=self.m.POLICY, keep_owner=True)
        self.assertEqual(out_keep, [])
        # 3) 默认 sim_snapshot(S, None) 与长时 forecast（keep_owner=False，白名单 guest_short_jitter/#25/#45）过滤瞬态 owner；传入 owner_extra 满期后拦截
        self.assertEqual(self.m.sim_snapshot(copy.deepcopy(s_own), None)["owner"], set())
        out_jit, _ = self.m.simulate(NOW, copy.deepcopy(s_own), [q], set(), None, pol=self.m.POLICY)
        self.assertTrue(out_jit and out_jit[0]["t0"] == NOW)
        out_stk, _ = self.m.simulate(NOW, copy.deepcopy(s_own), [q], set(), None, pol=self.m.POLICY, owner_extra={"G0"})
        self.assertEqual(out_stk, [])

    def test_vram_drv_res_ka_reclaim_unacct_noise_and_vram_cap(self):
        # 1) 驱动保留 + 小底噪导致 eff_free=19500，任务需 20 GiB（need_mb=23040）：两侧均拦截
        s_drv = _snap([_card(0, total=24576, free=19500, drv_res=600)])
        _assert_t_now_parity(self, self.m, s_drv, _spec("d1", vram=20.0, src="提示值"), expect_real_ok=False, note="drv_res")

        # 2) 可控保活经 sim_free 回收至 22000：与 reclaim_ka=True 的真放行快照一致放行
        s_real_ka = _snap([_card(0, total=24576, free=22000)])
        s_fc_ka = _snap([_card(0, total=24576, free=12000, sim_free=22000)])
        req = _spec("ka_ok", vram=18.0, src="提示值")
        self.assertIsNotNone(self.m.place(dict(req), copy.deepcopy(s_real_ka), NOW)[0])
        out_k, _ = self.m.simulate(NOW, s_fc_ka, [{"key": "q1", "kind": "queue", "project": "pa", "allowed": None, "par": 1, "since": NOW, "jobs": [dict(req)]}], set())
        self.assertTrue(out_k and out_k[0]["t0"] == NOW)

        # 3) unacct 整卡停放 & vram_cap 软配额截断：两侧一致拦截
        s_un = _snap([_card(0, unacct_busy=True, unacct_mb=4096)], unacct={"G0"})
        _assert_t_now_parity(self, self.m, s_un, _spec("u1", vram=2.0), expect_real_ok=False, note="unacct")
        s_vq = _snap([_card(0, total=24576, free=12288, vram_cap=12288)])
        _assert_t_now_parity(self, self.m, s_vq, _spec("vq1", vram=14.0, src="提示值"), expect_real_ok=False, note="vram_cap")

    def test_effective_excl_pick_cards_and_anti_frag_parity(self):
        # 1) ngpu=2 未写 excl：effective_excl 自动生效为 excl="gpu"，单卡忙时真放行与推演均拒放
        j0 = _run_job("r0", ["G0"], vram_mb=4096.0)
        s2 = _snap([_card(0), _card(1)], jobs=[j0])
        _assert_t_now_parity(self, self.m, s2, _spec("m2", ngpu=2, vram=8.0, excl=None), expect_real_ok=False, note="eff_excl_block")
        # 显式 share_gpu=True 时放开拼卡，两侧一致放行
        _assert_t_now_parity(self, self.m, s2, _spec("m2_sh", ngpu=2, vram=8.0, excl=None, share_gpu=True), expect_real_ok=True, note="share_gpu_ok")

        # 2) 4 卡全空选双卡：真放行与推演均按 pick_cards 选相邻偶对 (0,1)
        s4 = _snap([_card(0, free=20000), _card(1, free=20000), _card(2, free=24000), _card(3, free=18000)])
        cs_r, _, out_s = _assert_t_now_parity(self, self.m, s4, _spec("pair2", ngpu=2, vram=8.0), expect_real_ok=True, note="pick_pair")
        self.assertEqual([c["uuid"] for c in cs_r], out_s[0]["gpus"])

        # 3) 异构混池（1 卡机 + 4 卡机）：backlog_sched 按 card_fit_rank 优先落 1 卡机，不打碎 4 卡机
        v1 = self.m.shared_room(self.m.sim_snapshot(_snap([_card(0)]), None), [], NOW, nrun=0)
        v4 = self.m.shared_room(self.m.sim_snapshot(_snap([_card(i) for i in range(4)]), None), [], NOW, nrun=0)
        bl = [{"key": "sh1", "project": "pa", "par": 1, "since": NOW, "hosts": ["h4", "h1"], "run": [], "jobs": [_spec("s1", ngpu=1, vram=8.0)]}]
        out_af, _ = self.m.backlog_sched(NOW, bl, {"h4": v4, "h1": v1}, {}, set(), pol=self.m.POLICY)
        self.assertEqual(out_af[0]["host"], "h1")

    def test_ram_cpu_dyn_reserve_gpu_yield_and_tag_cut_mps_parity(self):
        # 1) ram / cpu / tag / cut / mps 阻断全一致
        _assert_t_now_parity(self, self.m, _snap([_card(0)], room=12.0, margin=8.0, limit=16.0), _spec("r_ram", ram=10.0, ram_src="提示值"), expect_real_ok=False, note="ram")
        _assert_t_now_parity(self, self.m, _snap([_card(0)], cpu_cap=4, cpu_room=4.0, jobs=[_run_job("r0", ["G0"], cpu=3.0)]), _spec("r_cpu", cpus=2), expect_real_ok=False, note="cpu")
        _assert_t_now_parity(self, self.m, _snap([_card(0)], jobs=[_run_job("t0", [], tag="heavy", vram_mb=0)], tags={"heavy": 1}), _spec("r_tag", tag="heavy"), expect_real_ok=False, note="tag")
        _assert_t_now_parity(self, self.m, _snap([_card(0)], cut=(NOW + 1200, False)), _spec("r_cut", dur=30.0, cut=36.0), expect_real_ok=False, note="cut")
        _assert_t_now_parity(self, self.m, _snap([_card(0, backend="mps")], jobs=[_run_job("m0", ["G0"], vram_mb=2048.0)]), _spec("r_mps", vram=2.0), expect_real_ok=False, note="mps_busy")

        # 2) 动态核预留 gpu_dyn_reserve：剩余 4 核，纯 CPU 先排但要让核给同轮待跑 GPU（要 4 核）→ 纯 CPU 拒放(gpu_yield)，GPU 放行
        s_dyn = _snap([_card(0)], cpu_cap=16, cpu_room=4.0)
        cpu_r = _spec("c_only", ngpu=0, vram=0.0, cpus=4, cards=0.0)
        gpu_r = _spec("g_need", ngpu=1, vram=4.0, cpus=4, cards=1.0)
        qs = [
            {"key": "qc", "kind": "queue", "project": "pa", "allowed": None, "par": 1, "since": NOW - 600, "jobs": [dict(cpu_r)]},
            {"key": "qg", "kind": "queue", "project": "pb", "allowed": None, "par": 1, "since": NOW, "jobs": [dict(gpu_r)]},
        ]
        out_d, _ = self.m.simulate(NOW, copy.deepcopy(s_dyn), qs, set(), None, pol=self.m.POLICY)
        by_n = {e["name"]: e["t0"] for e in out_d}
        self.assertEqual(by_n["g_need"], NOW)
        self.assertGreater(by_n["c_only"], NOW)

    def test_util_full_card_cap_wpar_and_apply_sim_gates_parity(self):
        # 1) 卡 0 已有 1 行且 card_cap={"G0": 1}（吃满）：并行加行被拦，simulate 与 backlog_sched 均不在 t=now 放第二行
        r0 = _run_job("a0", ["G0"], vram_mb=4096.0, util=95.0)
        r0["lane"] = "q1"
        s_uf = _snap([_card(0)], jobs=[r0], ufull={"G0"})
        req2 = _spec("a1", vram=4.0, util=40.0)
        q1 = {"key": "q1", "kind": "queue", "project": "pa", "allowed": None, "par": 2, "since": NOW, "jobs": [dict(req2)]}
        out_u, _ = self.m.simulate(NOW, copy.deepcopy(s_uf), [q1], set(), None, pol=self.m.POLICY, card_cap={"G0": 1})
        self.assertTrue(not out_u or out_u[0]["t0"] > NOW)

        # 2) 容器限流 wpar=1：同一并行车道已有 1 行在跑时，_apply_sim_gates 拦截加行
        s_w = self.m.sim_snapshot(copy.deepcopy(s_uf), None)
        x_w = dict(req2, lane="q1", par=2, wpar_lim=1, gpar_empty=True)
        xr, sub, _ = self.m._apply_sim_gates(x_w, s_w, NOW, check_wpar=True)
        self.assertIsNone(xr)
        self.assertEqual(sub, "cpu")

        # 3) _fluid_probe_host 复用唯一 _apply_sim_gates：card_cap 吃满时不虚增稳态槽位
        probe = self.m.forecast._fluid_probe_host(s_w, s_w["jobs"], dict(req2, lane="q1", par=2), NOW, 2,
                                                  card_cap={"G0": 1}, cap_init_lanes={"G0": {"q1"}})
        self.assertIsNone(probe)

    def test_barrier_backfill_no_hold_and_fair_share_parity(self):
        # 1) 屏障等满 wait_cap：大任务阻塞在 G0（在跑剩余 30m），短任务(10m)回填放行，长任务(60m)让位
        r0 = _run_job("r0", ["G0"], t0=NOW - 600, t1=NOW + 1800, vram_mb=12288.0, project="px")
        s_bar = _snap([_card(0, total=24576)], jobs=[r0])
        big = _spec("big", project="pa", vram=18.0, dur=30.0)
        short = _spec("short", project="pb", vram=6.0, dur=10.0, cut=12.0)
        long_ = _spec("long", project="pc", vram=6.0, dur=60.0, cut=72.0)
        qs = [
            {"key": "qb", "kind": "queue", "project": "pa", "allowed": None, "par": 1, "since": NOW - 3600, "jobs": [big]},
            {"key": "qs", "kind": "queue", "project": "pb", "allowed": None, "par": 1, "since": NOW - 60, "jobs": [short]},
            {"key": "ql", "kind": "queue", "project": "pc", "allowed": None, "par": 1, "since": NOW - 30, "jobs": [long_]},
        ]
        out_sim, _ = self.m.simulate(NOW, copy.deepcopy(s_bar), qs, set(), None, pol=self.m.POLICY)
        t0_map = {e["name"]: e["t0"] for e in out_sim}
        self.assertEqual(t0_map["short"], NOW)
        self.assertGreater(t0_map["long"], NOW)
        self.assertEqual(t0_map["big"], NOW + 1800)

        # 2) no_hold 独占请求在非 holder 机不留卡，允许长任务当场放行
        s_nh = copy.deepcopy(s_bar)
        cs_nh, _, _ = self.m.place(dict(big, excl="gpu", no_hold="h_other"), s_nh, NOW)
        self.assertIsNone(cs_nh)
        self.assertEqual(s_nh["holds"], {})
        self.assertIsNotNone(self.m.place(dict(long_), s_nh, NOW)[0])

    def test_deps_dead_deps_reclaim_and_est_t1_isolation_parity(self):
        # 1) 并行清单遇 dead_deps 跳过死依赖占格，串行清单阻塞：pick_window_indices 与真放行口径一致
        jobs = [_spec("dead1"), _spec("ok2")]
        win_p, fd = self.m.pick_window_indices([0, 1], jobs, "pa", 2, 1, dead_deps={("pa", "dead1")})
        self.assertEqual((win_p, fd), ([1], 0))
        win_s, _ = self.m.pick_window_indices([0, 1], jobs, "pa", 1, 1, dead_deps={("pa", "dead1")})
        self.assertEqual(win_s, [0])

        # 2) 运行中回收事件在 t=now 前未触发：真放行与推演均被原记账拦截；回收时刻后推演准时放行
        r_rec = _run_job("r_rec", ["G0"], t0=NOW - 60, t1=NOW + 3600, vram_mb=4096.0, cpu=14.0,
                         reclaim=[[NOW + 120.0, "cpu", 2.0]])
        s_rec = _snap([_card(0)], jobs=[r_rec], cpu_cap=16, cpu_room=16.0)
        _, _, out_rec = _assert_t_now_parity(self, self.m, s_rec, _spec("after_rec", vram=4.0, cpus=4), expect_real_ok=False, note="pre_reclaim")
        self.assertEqual(out_rec[0]["t0"], NOW + 120.0)

        # 3) t1 is None 与 est_t1 隔离：即使带 est_t1，真准入 hold_until 仍返回 None（绝不乐观回填）
        r_unk = _run_job("r_unk", ["G0"], t0=NOW - 600, t1=None, est_t1=NOW + 1200)
        s_unk = _snap([_card(0)], jobs=[r_unk])
        self.assertIsNone(self.m.hold_until(s_unk, ["G0"], NOW))

    def test_vram_cap_plus_keep_shared_room_and_ext_reg_no_double_deduct(self):
        # 1A) 24 GiB 卡配 vram_cap=16 GiB、keep=8 GiB：sim_snapshot 的 total 受 vram_cap 封顶、hw_total 留物理 24 GiB，三侧均放行 12 GiB 独占且无双扣
        s_vk = _snap([_card(0, total=24576, keep=8192, free=16384, vram_cap=16384)], kept=True)
        ss_vk = self.m.sim_snapshot(copy.deepcopy(s_vk), None)
        self.assertEqual((ss_vk["cards"][0]["total"], ss_vk["cards"][0]["hw_total"]), (16384.0, 24576.0))
        req12 = _spec("x12", vram=12.0, excl="gpu", src="提示值")
        _assert_t_now_parity(self, self.m, s_vk, req12, expect_real_ok=True, note="vram_cap+keep")
        # 1A') ka_stuck_mb 持久化进 c["total"] 且二次 sim_snapshot 幂等
        c_ks = dict(_card(0, total=24576, other=6000, free=18576), ka_stuck_mb=6000.0)
        ss_ks = self.m.sim_snapshot(_snap([c_ks]), None)
        self.assertEqual((ss_ks["cards"][0]["total"], ss_ks["cards"][0]["hw_total"]), (18576.0, 24576.0))
        self.assertEqual(self.m.sim_snapshot(ss_ks, None)["cards"][0]["total"], 18576.0)
        # 1B) 同配置且 other=10 GiB（free=6 GiB）：_apply_ext_reg 退潮后 free 恢复至 16384（不双扣 keep 错截到 8192）
        s_vk_ext = _snap([_card(0, total=24576, keep=8192, other=10240, free=6144, vram_cap=16384)], kept=True)
        er_b = self.m._build_ext_reg(s_vk_ext, NOW, {"dwell": 1800, "v": {"0": 0}}, keep={"vram": 8.0}, other={"vram": {"G0": 10240.0}})
        ss_b = self.m.sim_snapshot(copy.deepcopy(s_vk_ext), None)
        self.assertTrue(self.m._apply_ext_reg(ss_b, er_b))
        self.assertEqual(ss_b["cards"][0]["free"], 16384.0)
        # 1C) 2 卡借用机 keep=8 GiB，卡 1 原本 other=4 GiB, keep=4 GiB：退潮后卡 1 keep 归零且 free 恢复满 24576
        s_2c = _snap([_card(0, total=24576, keep=8192, free=16384), _card(1, total=24576, keep=4096, other=4096, free=16384)], kept=True)
        er_2c = self.m._build_ext_reg(s_2c, NOW, {"dwell": 1800, "v": {"0": 0, "1": 0}}, keep={"vram": 8.0}, other={"vram": {"G1": 4096.0}})
        ss_2c = self.m.sim_snapshot(copy.deepcopy(s_2c), None)
        self.assertTrue(self.m._apply_ext_reg(ss_2c, er_2c))
        self.assertEqual((ss_2c["cards"][1]["free"], ss_2c["cards"][1]["keep"]), (24576.0, 0.0))

    def test_ext_legacy_queue_holds_card_for_excl_and_blocks_next_row(self):
        # 单卡机存在旧 gpu_queue.sh 任务 legacy1：队首 excl="gpu" 判 ours 并留卡，队二普通任务在真放行与 simulate 均被拦
        s_ext = _snap([_card(0, total=24576, other=4096, free=20480)], ext=[{"name": "legacy1", "gpus": ["G0"], "hold": False}])
        x1 = _spec("x1", project="pa", excl="gpu", vram=4.0, dur=20.0)
        n2 = _spec("n2", project="pb", excl=None, vram=4.0, dur=20.0)
        s_real = copy.deepcopy(s_ext)
        cs1, _, res1 = self.m.place(dict(x1), s_real, NOW)
        cs2, _, _ = self.m.place(dict(n2), s_real, NOW)
        self.assertIsNone(cs1)
        self.assertTrue(res1 and x1["key"] in s_real["holds"])
        self.assertIsNone(cs2)
        qs = [
            {"key": "q1", "kind": "queue", "project": "pa", "allowed": None, "par": 1, "since": NOW - 60, "jobs": [dict(x1)]},
            {"key": "q2", "kind": "queue", "project": "pb", "allowed": None, "par": 1, "since": NOW, "jobs": [dict(n2)]},
        ]
        out_s, _ = self.m.simulate(NOW, copy.deepcopy(s_ext), qs, set(), None, pol=self.m.POLICY)
        self.assertFalse(any(e["name"] == "n2" and e["t0"] <= NOW + 1e-6 for e in out_s))

    def test_room_wait_for_guest_recovery_past_deadline(self):
        cut = (NOW + 60, False)
        snap = self.m.sim_snapshot(_snap([_card(0)]), cut)
        # 借用整机退让结束时已过截止，仍可恢复只等条件的占位任务。
        room = self.m.shared_room(snap, [], NOW, cut, ext_reg=[int(NOW + 120), [], 0.0, 0.0, 1])
        host = self.m._RoomHost(room)
        hold = _spec("hold_1", hold=True, ngpu=0, dur=None)
        self.assertIsNone(host.place(hold, NOW))
        self.assertEqual(host.ready_at(hold, NOW, NOW + 300), (0, 120))
        self.assertIsNone(host.ready_at(_spec("job", dur=None), NOW, NOW + 300))

    def test_cut_bar_retry_preserves_place_why_and_never_crashes_sim(self):
        # 48000/8000 异构双卡：大卡跑未知时长任务，新任务 10 GiB 单跑 10m 拼卡 40m，20m 后截止
        # 剔除大卡后在小卡上 place 返回 nofit_vram，_cut_bar_retry 必须保留非空 fail_why 而非 None，simulate 不得抛 TypeError
        j_unk = {"key": "q0:u1", "lane": "q0", "project": "pa", "name": "u1", "gpus": ["G0"],
                 "vram": {"G0": 4096.0}, "ram": 4.0, "cpu": 2.0, "ngpu": 1, "excl": None, "tag": None,
                 "hold": False, "t0": NOW - 600, "t1": None, "cards": 1.0}
        s_het = _snap([_card(0, total=48000, free=48000), _card(1, total=8000, free=8000)], jobs=[j_unk])
        durk = lambda k: {"min": 10.0 if k <= 1 else 40.0, "cut": 10.0 if k <= 1 else 40.0}
        r_cut = dict(_spec("j_cut", project="pb", vram=10.0, dur=10.0, cut=10.0, src="提示值"), durk=durk)
        q = {"key": "q1", "kind": "queue", "project": "pb", "allowed": None, "par": 1, "since": NOW, "jobs": [r_cut]}
        out, stuck = self.m.simulate(NOW, copy.deepcopy(s_het), [q], set(), (NOW + 1200, False), pol=self.m.POLICY)
        self.assertEqual(out, [])
        self.assertIn("q1", stuck)
        self.assertIsInstance(stuck["q1"], str)
        self.assertIn("显存", stuck["q1"])
        # _RoomHost.place 同路径保留非空 why 与 code
        view = self.m.shared_room(self.m.sim_snapshot(copy.deepcopy(s_het), (NOW + 1200, False)), [j_unk], NOW, cut=(NOW + 1200, False), nrun=1)
        rh = self.m._RoomHost(view)
        self.assertIsNone(rh.place(dict(r_cut, key="q1:j_cut", lane="q1"), NOW))
        self.assertTrue(isinstance(rh.why, str) and "显存" in rh.why)

    def test_shared_room_preserves_ext_ours_and_blocks_following_row_in_backlog(self):
        # 24 GiB 单卡有 4 GiB 旧队列任务：shared_room 用 ext_ours 保留 ours 语义（不混入 t 标记）
        # 真放行、simulate、shared_room->backlog_sched 三侧均在 t=now 拦住队二普通任务，host_ready_wait 返 (1, 1)
        s_ext = _snap([_card(0, total=24576, other=4096, free=20480)], ext=[{"name": "legacy1", "gpus": ["G0"], "hold": False}])
        x1 = _spec("x1", project="pa", excl="gpu", vram=4.0, dur=20.0)
        n2 = _spec("n2", project="pb", excl=None, vram=4.0, dur=20.0, src="同类历史")
        s_real = copy.deepcopy(s_ext)
        self.assertIsNone(self.m.place(dict(x1), s_real, NOW)[0])
        self.assertIsNone(self.m.place(dict(n2), s_real, NOW)[0])
        sim_s = self.m.sim_snapshot(copy.deepcopy(s_ext), None)
        view = self.m.shared_room(sim_s, [], NOW, nrun=0)
        self.assertNotIn("t", view["cards"][0][3])
        self.assertEqual(view.get("ext_ours"), [["legacy1", [0]]])
        rh = self.m._RoomHost(view)
        self.assertIsNone(rh.place(dict(x1, key="l1:x1", lane="l1"), NOW))
        self.assertTrue(rh.res)
        self.assertEqual(rh.ready_at(dict(x1, key="l1:x1", lane="l1"), NOW, NOW + 7200), (1, 1))
        self.assertEqual(self.m.host_ready_wait(self.m.room_run_snap({"shared_room": view}, NOW), dict(x1, key="p"), NOW), (1, 1))
        bl_ls = [
            {"key": "l1", "project": "pa", "par": 1, "since": NOW - 60, "hosts": ["h0"], "run": [], "jobs": [dict(x1)]},
            {"key": "l2", "project": "pb", "par": 1, "since": NOW, "hosts": ["h0"], "run": [], "jobs": [dict(n2)]},
        ]
        out_bl, _ = self.m.backlog_sched(NOW, bl_ls, {"h0": view}, {}, set(), pol=self.m.POLICY)
        self.assertFalse(any(e["name"] == "n2" and e["t0"] <= NOW + 1e-6 for e in out_bl))

    def test_ext_reg_decouples_other_cpu_target_from_keep_cpu_room(self):
        # 16 核借用机 keep.cpu=2、当前外部占 4 核（cpu_room=12）、稳态外部 0 核：
        # reg[5] 独立记录外部 CPU 目标 0.0，与 cpu_room 增量 reg[3]=2.0（封底保留 2 核至 14）解耦
        s_br = _snap([_card(0)], cpu_cap=16, cpu_room=12.0, cpu=4.0, kept=True)
        reg = self.m._build_ext_reg(s_br, NOW, {"dwell": 1800, "c": 0.0}, keep={"cpu": 2.0})
        self.assertIsNotNone(reg)
        self.assertEqual((len(reg), reg[3], reg[5]), (6, 2.0, 0.0))
        s_sim = self.m.sim_snapshot(copy.deepcopy(s_br), None)
        self.assertTrue(self.m._apply_ext_reg(s_sim, reg))
        self.assertEqual((s_sim["cpu"], s_sim["cpu_room"]), (0.0, 14.0))
        # 14 核整机独占在稳态真放行可跑，在 simulate 与 shared_room->backlog_sched 均于 NOW+1800 启动；15 核仍因 keep.cpu=2 被拦
        xh14 = _spec("xh14", project="pa", excl="host", vram=4.0, cpus=14, dur=20.0, cpu_src="提示值")
        xh15 = _spec("xh15", project="pb", excl="host", vram=4.0, cpus=15, dur=20.0, cpu_src="提示值")
        s_steady = _snap([_card(0)], cpu_cap=16, cpu_room=14.0, cpu=0.0, kept=True)
        self.assertIsNotNone(self.m.place(dict(xh14), copy.deepcopy(s_steady), NOW + 1800)[0])
        self.assertIsNone(self.m.place(dict(xh15), copy.deepcopy(s_steady), NOW + 1800)[0])
        out_s, _ = self.m.simulate(NOW, copy.deepcopy(s_br), [{"key": "q1", "kind": "queue", "project": "pa", "allowed": None, "par": 1, "since": NOW, "jobs": [dict(xh14)]}], set(), None, pol=self.m.POLICY, ext_reg=reg)
        self.assertEqual((len(out_s), out_s[0]["t0"]), (1, NOW + 1800))
        view = self.m.shared_room(self.m.sim_snapshot(copy.deepcopy(s_br), None), [], NOW, nrun=0, ext_reg=reg)
        out_b, _ = self.m.backlog_sched(NOW, [{"key": "l1", "project": "pa", "par": 1, "since": NOW, "hosts": ["h0"], "run": [], "jobs": [dict(xh14)]}], {"h0": view}, {}, set(), pol=self.m.POLICY)
        self.assertEqual((len(out_b), out_b[0]["t0"]), (1, NOW + 1800))
        # 外部 CPU=1.5（未超 keep.cpu=2、dc=0）回落到 0 同样产出 reg[5]=0.0 解锁 excl="host"；旧 5 元组平滑兼容
        s_lo = _snap([_card(0)], cpu_cap=16, cpu_room=14.0, cpu=1.5, kept=True)
        reg_lo = self.m._build_ext_reg(s_lo, NOW, {"dwell": 1800, "c": 0.0}, keep={"cpu": 2.0})
        self.assertEqual((reg_lo[3], reg_lo[5]), (0.0, 0.0))
        self.assertTrue(self.m._apply_ext_reg(s_lo, reg_lo))
        self.assertEqual((s_lo["cpu"], s_lo["cpu_room"]), (0.0, 14.0))
        s_old5 = _snap([_card(0)], cpu_cap=16, cpu_room=12.0, cpu=4.0)
        self.assertTrue(self.m._apply_ext_reg(s_old5, [int(NOW + 1800), [], 0.0, 2.0, 0]))
        self.assertEqual((s_old5["cpu"], s_old5["cpu_room"]), (2.0, 14.0))

    def test_ext_reg_clears_visible_ext_theirs_on_full_recede(self):
        # 自用机 24 GiB 单卡、可见外部 GPU 进程占 4 GiB（无 owner/unacct）、历史基线为 0：退潮后清除 ext_theirs 解锁 excl=gpu/host
        gp4 = [{"uuid": "G0", "owner": "other", "job": None, "mb": 4096.0, "hpid": 4321, "comm": "ext", "ka": False, "_j": None}]
        s_vis = _snap([_card(0, total=24576, other=4096, free=20480)], gp=gp4)
        reg = self.m._build_ext_reg(s_vis, NOW, {"dwell": 1800})
        self.assertIsNotNone(reg)
        self.assertEqual(reg[1], [[0, 24576.0, 4096.0, 0, 1]])
        s_sim = self.m.sim_snapshot(copy.deepcopy(s_vis), None)
        self.assertEqual(s_sim["ext_theirs"], {"G0"})
        self.assertTrue(self.m._apply_ext_reg(s_sim, reg))
        self.assertEqual((s_sim["cards"][0]["free"], s_sim["ext_theirs"], s_sim["ext_busy"]), (24576.0, set(), set()))
        for ex_mode in ("gpu", "host"):
            req = _spec(f"x_{ex_mode}", project="pa", excl=ex_mode, vram=4.0, dur=20.0)
            q = {"key": f"q_{ex_mode}", "kind": "queue", "project": "pa", "allowed": None, "par": 1, "since": NOW, "jobs": [dict(req)]}
            out_s, st_s = self.m.simulate(NOW, copy.deepcopy(s_vis), [q], set(), None, pol=self.m.POLICY, ext_reg=reg)
            self.assertEqual((st_s, len(out_s), out_s[0]["t0"]), ({}, 1, NOW + 1800))
            view = self.m.shared_room(self.m.sim_snapshot(copy.deepcopy(s_vis), None), [], NOW, nrun=0, ext_reg=reg)
            out_b, st_b = self.m.backlog_sched(NOW, [{"key": f"l_{ex_mode}", "project": "pa", "par": 1, "since": NOW, "hosts": ["h0"], "run": [], "jobs": [dict(req)]}],
                                               {"h0": view}, {}, set(), pol=self.m.POLICY)
            self.assertEqual((st_b, len(out_b), out_b[0]["t0"]), ({}, 1, NOW + 1800))
        # 微显存（10 MB < 64 MB）可见外部 GPU 进程在历史基线为 0 时同样产出解锁事件并在 NOW+1800 放行独占
        gp_tiny = [{"uuid": "G0", "owner": "other", "job": None, "mb": 10.0, "hpid": 4322, "comm": "ext", "ka": False, "_j": None}]
        s_tiny = _snap([_card(0, total=24576, other=10, free=24566)], gp=gp_tiny)
        reg_tiny = self.m._build_ext_reg(s_tiny, NOW, {"dwell": 1800})
        self.assertIsNotNone(reg_tiny)
        self.assertEqual(reg_tiny[1], [[0, 24576.0, 10.0, 0, 1]])
        out_t, _ = self.m.simulate(NOW, copy.deepcopy(s_tiny), [{"key": "qt", "kind": "queue", "project": "pa", "allowed": None, "par": 1, "since": NOW,
                                                                 "jobs": [_spec("xt", project="pa", excl="gpu", vram=4.0, dur=20.0)]}], set(), None, pol=self.m.POLICY, ext_reg=reg_tiny)
        self.assertEqual((len(out_t), out_t[0]["t0"]), (1, NOW + 1800))

    def test_ext_reg_keeps_ext_theirs_on_partial_recede_kb_and_ka_stuck(self):
        # 1) 自用机可见外部进程部分回落（12G -> 历史基线 4G）：恢复 8G 显存供共享任务，但保留 ext_theirs 仍拦独占
        gp12 = [{"uuid": "G0", "owner": "other", "job": None, "mb": 12288.0, "hpid": 5001, "comm": "ext", "ka": False, "_j": None}]
        s_part = _snap([_card(0, total=24576, other=12288, free=12288)], gp=gp12)
        reg_p = self.m._build_ext_reg(s_part, NOW, {"dwell": 1800, "v": {"0": 4096}})
        self.assertEqual(reg_p[1], [[0, 20480.0, 8192.0, 0]])
        out_sh, _ = self.m.simulate(NOW, copy.deepcopy(s_part), [{"key": "qs", "kind": "queue", "project": "pa", "allowed": None, "par": 1, "since": NOW,
                                                                  "jobs": [_spec("sh16", project="pa", excl=None, vram=16.0, dur=20.0)]}], set(), None, pol=self.m.POLICY, ext_reg=reg_p)
        self.assertEqual((len(out_sh), out_sh[0]["t0"]), (1, NOW + 1800))
        out_ex, st_ex = self.m.simulate(NOW, copy.deepcopy(s_part), [{"key": "qx", "kind": "queue", "project": "pa", "allowed": None, "par": 1, "since": NOW,
                                                                      "jobs": [_spec("ex4", project="pa", excl="gpu", vram=4.0, dur=20.0)]}], set(), None, pol=self.m.POLICY, ext_reg=reg_p)
        self.assertEqual((out_ex, "qx" in st_ex), ([], True))
        # 2) 借用机 owner + 可见外部进程部分回落（30G -> 4G）：解封 owner，但保留 ext_theirs；kb=[0] 两者皆不解
        s_ow = _snap([_card(0, total=48000, other=30000, free=18000)], gp=[dict(gp12[0], mb=30000.0)], owner={"G0"}, kept=True)
        reg_ow = self.m._build_ext_reg(s_ow, NOW, {"dwell": 1800, "v": {"0": 4096}}, keep={"vram": 16.0}, other={"vram": {"G0": 30000.0}})
        self.assertEqual(reg_ow[1], [[0, 31616.0, 13616.0, 1, 0]])
        s_ow_sim = self.m.sim_snapshot(copy.deepcopy(s_ow), None, keep_owner=True)
        self.m._apply_ext_reg(s_ow_sim, reg_ow)
        self.assertEqual((s_ow_sim["owner"], s_ow_sim["ext_theirs"]), (set(), {"G0"}))
        reg_kb = self.m._build_ext_reg(s_part, NOW, {"dwell": 1800, "b": [0]})
        self.assertEqual(reg_kb[1], [[0, 24576.0, 12288.0, 0]])
        # 3) _ka_stuck_u 与外部进程/unacct 共存：仅退外部显存与解 unacct，单机与跨机 _RoomHost 均保留 ext_theirs 且不误释 ka_stuck_mb
        c_ks = dict(_card(0, total=24576, other=6096, free=18480, unacct_busy=True), ka_stuck_mb=2000.0)
        s_ks = dict(_snap([c_ks], gp=[dict(gp12[0], mb=4096.0)], unacct={"G0"}, unacct_info={"G0": {"busy": True}}), _ka_stuck_u={"G0"})
        reg_ks = self.m._build_ext_reg(s_ks, NOW, {"dwell": 1800}, other={"vram": {"G0": 4096.0}})
        self.assertEqual(reg_ks[1], [[0, 22576.0, 4096.0, 1, 0]])
        s_ks_sim = self.m.sim_snapshot(copy.deepcopy(s_ks), None)
        self.m._apply_ext_reg(s_ks_sim, reg_ks)
        self.assertEqual((s_ks_sim["cards"][0]["free"], s_ks_sim["unacct"], s_ks_sim["ext_theirs"]), (22576.0, set(), {"G0"}))
        v_ks = self.m.shared_room(self.m.sim_snapshot(copy.deepcopy(s_ks), None), [], NOW, nrun=0, ext_reg=reg_ks)
        rh_ks = self.m._RoomHost(v_ks)
        rh_ks.apply_ext_reg(NOW + 1800)
        self.assertEqual((rh_ks.S["unacct"], rh_ks.S["ext_theirs"]), (set(), {"c0"}))
        # 旧 4 元组遇本机 _ka_stuck_u 亦不误清；room_key 区分第 5 项 clr_th
        s_ks_old4 = self.m.sim_snapshot(copy.deepcopy(s_ks), None)
        self.m._apply_ext_reg(s_ks_old4, [int(NOW + 1800), [[0, 22576.0, 4096.0, 1]], 0.0, 0.0, 0])
        self.assertEqual(s_ks_old4["ext_theirs"], {"G0"})
        v_a = self.m.shared_room(self.m.sim_snapshot(copy.deepcopy(s_part), None), [], NOW, nrun=0, ext_reg=[int(NOW + 1800), [[0, 20480.0, 8192.0, 0]], 0.0, 0.0, 0])
        v_b = self.m.shared_room(self.m.sim_snapshot(copy.deepcopy(s_part), None), [], NOW, nrun=0, ext_reg=[int(NOW + 1800), [[0, 20480.0, 8192.0, 0, 1]], 0.0, 0.0, 0])
        self.assertNotEqual(self.m.room_key(v_a), self.m.room_key(v_b))


class SimAdmitMultiHostParityTest(MediumTest):
    """基于真实 Worker 与多主机 fixtures.Hosts 夹具的端到端一致性验证。"""

    def setUp(self):
        super().setUp()
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.hosts = Hosts(Path(self._td.name), fixed=NOW, case=self)
        self.addCleanup(self.hosts.close)
        self.m = self.hosts.m

    def _fit_status(self, w, limits):
        w.gp_ok = True  # 夹具直接填充可信卡表，未运行 sample。
        w.write_status([], [], limits, w.policy(), {}, NOW)
        st, why = self.m.fit_status(w.p, w.host, NOW)
        self.assertIsNone(why)
        return self.m.FitHost(w.host, st, w.hist, {})

    def test_status_fit_sim_and_live_admission(self):
        """由真状态还原可用量，按每种任务的真实入口核对当前选卡。"""
        m, w = self.m, self.hosts.worker("h1")
        w.info = _host_info("h1", 2)
        self.hosts.sched(w.host, {"vram_quota_gb": 18})
        w.ovr = [{"kind": "guest", "target": "pa"}]
        w.back_last = {"GPU-h1-1": NOW}
        limits = {"tags": {"train": 2}}
        fh = self._fit_status(w, limits)
        live = w.snapshot(limits, now=NOW)
        sim = m.sim_snapshot(live, w.cutoff(), keep_owner=True)
        for snap in (sim, fh.S):
            for k in ("ngpus", "limit", "margin", "cpu_cap", "tags", "guest", "owner", "unacct", "ram_oom_cool"):
                self.assertEqual(snap[k], live[k], k)
            for f in (m.card_free, m.ram_free, m.cpu_free):
                self.assertEqual(f(snap), f(live))
        self.assertEqual(live["owner"], {"GPU-h1-1"})
        self.assertEqual(m.card_free(live)["GPU-h1-0"], 18 * 1024)
        for name, hint, want in (
            ("hold_1", "exclusive=host gpus=1", []),
            ("exclusive", "exclusive=gpu vram=4", [0]),
            ("multi", "gpus=2 vram=6", None),
            ("parallel", "gpus=1 tag=train vram=5", [0]),
            ("local", "needs=weights gpus=0 cpus=2", []),
            ("slot", "", [0]),
        ):
            with self.subTest(name=name):
                if name == "slot":
                    slots = Path(self._td.name, "slots")
                    slots.mkdir(exist_ok=True)
                    req = dict(project="pa", name=name, t=NOW, pid=91001, cpus=2, vram=4)
                    (slots / "1.req").write_text(json.dumps(req), encoding="utf-8")
                    with mock.patch.object(m.common, "SLOTS", str(slots)), mock.patch.object(m.common, "cmdline", return_value="slot"):
                        r, = w.slot_reqs()
                    w.prep(r, NOW, limits)
                    x = w.as_job(r)
                else:
                    x = self._compare_queue_spec(w, fh, name, hint, limits)
                for snap in (live, sim, fh.S):
                    cs, _, _ = m.place(dict(x), copy.deepcopy(snap), NOW)
                    self.assertEqual(None if cs is None else [c["i"] for c in cs], want)

    def _compare_queue_spec(self, w, fh, name, hint, limits):
        m = self.m
        weights = Path(m.cache_dir("pa"), "weights")
        cmd = "echo x # ram=2 est_min=10 " + hint.replace("needs=weights", f"needs={weights}")
        lines = [name + "|" + cmd]
        if name == "parallel":
            lines = ["# labmon: par=2", *lines, "second|echo y # gpus=0"]
        q, = self.hosts.queues({name: lines}, project="pa")
        w.queue_durs([q])
        jobs = m.next_jobs(q)
        if name == "parallel":
            self.assertEqual([j["name"] for j in jobs], ["parallel", "second"])
        r = w.prep(m.queue_req(q, jobs[0]), NOW, limits)
        fr, _, fx = fh.req(dict(q, _host=w.host), name, cmd, None)
        if name == "local":
            self.assertIn("缺本地文件", r["stall"])
            weights.parent.mkdir(parents=True, exist_ok=True)
            weights.touch()
            self.assertIsNone(w.missing(r))
            self.assertEqual(fr["needs"], r["needs"])
        x = w.as_job(r)
        # 推演从 queue_durs 缓存直接取提示，不能漏掉 job_of 对占位行的规格归一化。
        hints = dict(w.qlists[q["key"]][1])[name]
        planned = w.job_spec(name, hints, w.qest[q["key"]][name], r["dur"], cut=r["cut"])
        self.assertEqual(planned, {k: v for k, v in x.items() if k not in ("key", "project", "allowed")})
        self.assertEqual(fx, dict(x, key="fit:" + name, cut_src=w.req_dur(r, src=True, cut=True)[1]))
        return x

    def test_hold_slot_never_grants_cards_after_deadline(self):
        m, w = self.m, self.hosts.worker("h1")
        w.info = _host_info("h1", 2)
        w.ovr = [dict(kind="deadline", at=NOW - 1)]
        cases = ((), ("--gpus", "2"), ("--exclusive", "host"), ("--gpus", "2", "--exclusive", "gpu"), ("--exclusive", "none"))
        for i, opts in enumerate(cases):
            slots = Path(self._td.name, f"slots{i}")
            name = "hold_1" if i % 2 == 0 else "pause-2"
            with self.subTest(opts=opts), mock.patch.object(m.common, "SLOTS", str(slots)), \
                    mock.patch.object(m.common, "cmdline", lambda pid: "slot" if pid == os.getpid() else None), \
                    mock.patch.object(w, "ka_stop_for_launch") as stop:
                # 命令行写出申请后，首次读取回执时把控制权交给本轮 worker。
                with mock.patch.object(m.cli.signal, "signal"), mock.patch.object(m.common, "read", side_effect=StopIteration), \
                        self.assertRaises(StopIteration):
                    m.slot_main(["--host", w.host, "--project", "pa", "--name", name, "--vram", "4", *opts, "--", "echo"])
                r, = w.slot_reqs()
                w.prep(r, NOW, {})
                self.assertIsNone(r["held"])
                self.assertEqual((r["ngpu"], r["excl"], r["share_gpu"]), (0, None, False))
                self.assertIsNone(w.place(r, w.snapshot({}, now=NOW)))
                stop.assert_not_called()
                receipt = slots / (r["id"] + ".ok")
                ok = json.loads(receipt.read_text(encoding="utf-8"))
                self.assertEqual((ok["ngpu"], ok["gpus"], ok["excl"]), (0, [], None))
                w.running.pop(r["key"])
                # 模拟升级前已经放行的旧单元，接管时不能从旧回执恢复占卡。
                receipt.write_text(json.dumps(dict(ok, gpus=["GPU-h1-0"], excl="host")), encoding="utf-8")
                self.assertEqual(w.slot_reqs(), [])
                j = w.running.pop(r["key"])
                self.assertEqual((j["ngpu"], j["gpus"], j["excl"], j["share_gpu"]), (0, [], None, False))

    def test_adopt_hold_queue_ignores_prior_resources(self):
        w = self.hosts.worker("h1")
        q, = self.hosts.queues({"q": ["hold_1|echo x # gpus=2 exclusive=host gang=g:2"]})
        w.prev[q["root"], q["jobs"], "hold_1", 91001] = dict(gpus=["GPU-h1-0"], excl="gpu")
        with mock.patch.object(self.m.common, "alive", lambda pid, match: pid == 91001 and "labmon-job:hold_1" in match):
            w.adopt(q, ("hold_1", 91001, NOW, w.host))
        j, = w.running.values()
        self.assertEqual((j["ngpu"], j["gpus"], j["excl"], j["gang"], j["gn"]), (0, [], None, None, None))

    def test_override_cutoff_and_exact_finish(self):
        m, w = self.m, self.hosts.worker("h1")
        w.info = _host_info("h1")
        limits = {"tags": {}}
        q, = self.hosts.queues({"q": ["job|echo x # est_min=10 vram=3", "unknown|echo y", "hold_1|echo z"]})
        w.queue_durs([q])
        for n, cmd in m.list_jobs(q):
            r = w.prep(m.queue_req(q, m.job_of(n, cmd)), NOW, limits)
            end = NOW + 60 * (r["cut"] or 10)
            for target, delta, strict in (("borrow", 0, False), ("lease", -1, False), ("lease", 0, True), ("", 0, False)):
                with self.subTest(name=n, target=target, delta=delta, strict=strict):
                    w.ovr = [dict(kind="deadline", at=end + delta, target=target)]
                    if strict:
                        w.ovr.append(dict(kind="deadline", at=end + 600))
                    fh = self._fit_status(w, limits)
                    fr, fe, fx = fh.req(q, n, cmd, None)
                    allow_unknown = bool(target) and not strict
                    self.assertEqual(w.cutoff(), (end + delta, allow_unknown))
                    hit = w.override_hit(r)
                    ok = n == "hold_1" or (allow_unknown if n == "unknown" else delta == 0)
                    self.assertEqual(hit is None, ok)
                    if n == "job":
                        self.assertEqual(m.fits_before(NOW, r["cut"], end + delta, 1), ok)
                    snap = m.sim_snapshot(w.snapshot(limits), w.cutoff())
                    _assert_t_now_parity(self, m, snap, w.as_job(r), expect_real_ok=ok, note=n)
                    self.assertEqual(fh.open(fr, fe, fx, NOW)[1], hit and hit[1])

    def test_fit_checks_deadline_at_requested_time(self):
        w = self.hosts.worker("h1")
        w.info = _host_info("h1")
        w.ovr = [dict(kind="deadline", at=NOW + 60, target="borrow")]
        fh = self._fit_status(w, {})
        q, = self.hosts.queues({"q": ["unknown|echo x"]})
        r, e, x = fh.req(q, "unknown", "echo x", None)
        self.assertIn("已到", fh.open(r, e, x, NOW + 60)[1] or "")
        self.assertEqual(fh.lanes, [])

    def test_project_and_guest_override_boundaries(self):
        w = self.hosts.worker("h1")
        w.info = _host_info("h1")
        r = self.m.new_req("slot", "slot:1", "pa", "job", t=NOW)
        for rule in (dict(kind="drain"), dict(kind="pause", target="pa"), dict(kind="guest", target="pb")):
            with self.subTest(rule=rule):
                w.ovr = [rule]
                fh = self._fit_status(w, {})
                self.assertEqual(w.override_hit(r), fh.project_hit("pa"))
                self.assertEqual(w.override_hit(r)[0], rule["kind"])
        w.ovr = [dict(kind="guest", target="pa")]
        w.back_last = {"ram": NOW}
        fh = self._fit_status(w, {})
        self.assertEqual(w.override_hit(r)[0], "guest")
        self.assertIn(w.override_hit(r)[1], fh.blocked("pa"))
        self.assertIsNone(w.override_hit(r, lasting=True))
        self.hosts.sched(w.host, {"allowed_projects": ["pb"]})
        self.assertEqual(w.override_hit(r)[0], "owner")

    def test_fit_project_policy_matches_worker_and_is_cached_per_host(self):
        q, = self.hosts.queues({"q": ["job|echo x # vram=4"]}, project="pa")
        cases = ((None, True), ({}, True), ({"allowed_projects": []}, True), ({"allowed_projects": ["pb"]}, True),
                 ({"allowed_projects": ["pa"]}, False), ({"allowed_projects": None}, False))
        with mock.patch.dict(os.environ, LABMON_RESTRICT_PROJECTS="1"):
            for i, (cfg, denied) in enumerate(cases):
                with self.subTest(cfg=cfg):
                    w = self.hosts.worker(f"h{i}")
                    w.info = _host_info(w.host)
                    if cfg is not None:
                        self.hosts.sched(w.host, cfg)
                    fh = self._fit_status(w, {})
                    r, e, x = fh.req(q, "job", "echo x # vram=4", None)
                    hit = w.override_hit(r)
                    self.assertEqual(hit and hit[0], "owner" if denied else None)
                    # 同一次评估的各行都沿用初始化时读到的策略。
                    self.hosts.sched(w.host, {"allowed_projects": None if denied else []})
                    self.assertEqual(fh.blocked("pa"), hit and hit[1])
                    self.assertEqual(fh.open(r, e, x, NOW)[1], hit and hit[1])
                    self.assertEqual(len(fh.lanes), int(not denied))

    def test_worker_shadow_and_assign_pool_holds_match_real_snapshot(self):
        # 构造共享域两台主机 h1（本机，有外部 GPU 进程 + 借用退让 owner）与 h2（空闲健康 peer）
        w1 = self.hosts.worker("h1")
        w1.info = _host_info("h1", 1, total_mb=24576.0, free_mb=24000.0, mem_gb=128.0, cpu=16.0)
        q_sh = self.hosts.share("domain", "sh_dom", ["x1|echo 1   # exclusive=gpu vram=4 est_min=20"], "pa")
        pol = dict(self.m.POLICY, claim=[{"pool": "domain", "projects": ["pa"]}])
        self.hosts.sched("h1", pol)
        # h1 此刻卡 0 有可见外部进程（小显存未触发 unacct）
        ext_gp = [{"uuid": "GPU-h1-0", "owner": "other", "job": None, "mb": 200.0, "hpid": 4321, "comm": "ext", "ka": False, "_j": None}]
        w1.gp = list(ext_gp)
        w1.other["vram"] = {"GPU-h1-0": 200.0}
        _, reqs = w1.requests([q_sh], False, pol=pol)
        r = reqs[0]
        w1.prep(r, NOW, {"tags": {}})
        # 1) 真放行 snapshot + place 拒放；Worker.shadow 透传 gp=ext_gp 同样返回 None（绝不返回 NOW）
        cs_real, _, _ = self.m.place(w1.as_job(r), w1.snapshot({"tags": {}}, gp=ext_gp, reclaim_ka=True, now=NOW), NOW)
        self.assertIsNone(cs_real)
        self.assertIsNone(w1.shadow(r, NOW, pol, set(), {"tags": {}}, gp=ext_gp))
        # 2) 改为仅借用机 owner 退让（无外部进程），h2 空闲：assign_pool_holds 必须把预约交给 h2 而非 h1
        w1.gp = []
        w1.other["vram"] = {}
        w1.back_last = {"GPU-h1-0": NOW}
        self.assertIsNone(w1.shadow(r, NOW, pol, set(), {"tags": {}}, gp=[]))
        v2 = self.m.shared_room(self.m.sim_snapshot(_snap([_card(0)]), None), [], NOW, nrun=0)
        self.hosts.status("h2", age=1.0, caps=list(self.m.CAPS), shared_pools=["domain"],
                          shared_scope={"domain": ["pa"]}, shared_room=v2, info=_host_info("h2", 1),
                          room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[])
        w1.peers(NOW, every=0)
        w1.assign_pool_holds([r], {"tags": {}}, NOW, pol)
        self.assertEqual(r.get("no_hold"), "h2")

    def test_pool_holder_and_backfill_match_live_assignment(self):
        w = self.hosts.worker("h1")
        w.info = _host_info("h1", 1, total_mb=24576.0, free_mb=24000.0, mem_gb=128.0, cpu=16.0)
        q = self.hosts.share("domain", "lane", ["head|true   # exclusive=gpu vram=4 est_min=20"], "pa")
        pol = dict(self.m.POLICY, claim=[{"pool": "domain", "projects": ["pa"]}])
        self.hosts.sched("h1", pol)
        _, reqs = w.requests([q], False, pol=pol)
        head = reqs[0]
        w.prep(head, NOW, {"tags": {}})
        head["since"] = NOW - 10
        snaps = {h: _snap([_card()], jobs=[_run_job("busy" + h, ["G0"], t1=NOW + wait)])
                 for h, wait in [("h1", 1800), ("h2", 600)]}
        views = {h: self.m.shared_room(s, s["jobs"], NOW, nrun=1) for h, s in snaps.items()}
        self.hosts.status("h2", caps=list(self.m.CAPS), shared_pools=["domain"], shared_scope={"domain": ["pa"]},
                          shared_room=views["h2"], info=_host_info("h2", 1), gpu_procs=[], external=[], overrides=[])
        w.peers(NOW, every=0)
        with mock.patch.object(w, "snapshot", return_value=copy.deepcopy(snaps["h1"])):
            w.assign_pool_holds([head], {"tags": {}}, NOW, pol)
        self.assertEqual(head.get("no_hold"), "h2")
        x = _spec("head", excl="gpu", dur=20, vram=4)
        tail = _spec("tail", dur=60)
        lanes = [dict(key=r["key"], project="pa", since=NOW - age, hosts=list(views), jobs=[r])
                 for r, age in [(x, 10), (tail, 1)]]
        runner = self.m.forecast._BacklogRunner(NOW, lanes, views, pol=pol)
        runner._tick(NOW, lambda t: None)
        self.assertEqual(runner.prev_hold[(x["key"], 0)], [head["no_hold"]])
        self.assertEqual([(e["name"], e["host"]) for e in runner.out], [("tail", "h1")])

    def test_disk_gate_and_mem_gate_clear_shared_take_and_refresh_plan_key(self):
        w = self.hosts.worker("h1")
        w.info = _host_info("h1", 1, total_mb=24576.0, free_mb=24576.0, mem_gb=128.0, cpu=16.0)
        q_sh = self.hosts.share("domain", "sh_gate", ["j1|echo 1   # vram=4 est_min=20"], "pa")
        pol = dict(self.m.POLICY, claim=[{"pool": "domain", "projects": ["pa"]}])
        self.hosts.sched("h1", pol)
        w.queue_durs([q_sh])
        _, reqs = w.requests([q_sh], False, pol=pol)
        for r in reqs:
            w.prep(r, NOW, {"tags": {}})
        # 正常态：take=True
        w.forecast([q_sh], reqs, {"tags": {}}, NOW, pol)
        self.assertTrue(w.shq[q_sh["key"]]["take"])
        # 开启 disk_gate：plan_key 当轮失效且 take 立即翻 False
        w.disk_gate = {"on": True, "why": "本地盘空间不足"}
        w.forecast([q_sh], reqs, {"tags": {}}, NOW + 1, pol)
        self.assertFalse(w.shq[q_sh["key"]]["take"])
        # 关闭 disk_gate、开启内存闸门 gate：同样 take=False
        w.disk_gate = {"on": False, "why": None}
        w.gate = True
        w.forecast([q_sh], reqs, {"tags": {}}, NOW + 2, pol)
        self.assertFalse(w.shq[q_sh["key"]]["take"])

    def test_multi_host_hosts_fixture_parity_and_perf_guard(self):
        # 双机（h1 1 卡被外部 CPU 占满 + h2 2 卡空闲）下，整机独占任务在 h1 两侧一致拒放、仅落 h2
        w1 = self.hosts.worker("h1")
        w1.info = _host_info("h1", 1, total_mb=24576.0, free_mb=24576.0, mem_gb=128.0, cpu=16.0)
        w1.other["cpu"] = 2.0
        w1.cpu_n = 2
        s1_real = w1.snapshot({"tags": {}}, now=NOW)
        xh = _spec("bench_host", excl="host", ngpu=1, vram=4.0, dur=20.0)
        self.assertIsNone(self.m.place(dict(xh), copy.deepcopy(s1_real), NOW)[0])
        v1 = self.m.shared_room(self.m.sim_snapshot(s1_real, None), [], NOW, nrun=0)
        v2 = self.m.shared_room(self.m.sim_snapshot(_snap([_card(0), _card(1)]), None), [], NOW, nrun=0)
        out_mh, _ = self.m.backlog_sched(NOW, [{"key": "sh1", "project": "pa", "par": 1, "since": NOW, "hosts": ["h1", "h2"], "run": [], "jobs": [xh]}],
                                         {"h1": v1, "h2": v2}, {}, set(), pol=self.m.POLICY)
        self.assertEqual((out_mh[0]["host"], out_mh[0]["t0"]), ("h2", NOW))

        # 轻量性能护栏：4 机 × 16 清单 × 32 行推演耗时远低于 30s 预算（留足 CI 余量）
        v4 = self.m.shared_room(self.m.sim_snapshot(_snap([_card(i) for i in range(4)], cpu_cap=32, cpu_room=30.0, room=240.0, limit=256.0), None), [], NOW, model="RTX4090")
        sh_ls = [{"key": f"sh{i}", "project": f"p{i % 4}", "par": 8, "since": NOW - 30 * i, "hosts": [f"h{k}" for k in range(4)],
                  "run": [], "jobs": [_spec(f"s{i}_{j}", project=f"p{i % 4}", vram=10.0, dur=30.0) for j in range(32)]} for i in range(16)]
        t0 = _real_time.process_time()
        bo, _ = self.m.backlog_sched(NOW, sh_ls, {f"h{k}": v4 for k in range(4)}, {}, set(), pol=self.m.POLICY)
        dt = _real_time.process_time() - t0
        self.assertEqual(len(bo), 512)
        self.assertLess(dt, self.perf_limit(5.0))

    def test_forecast_plan_key_refreshes_on_ext_gp_ext_legacy_and_ext_cpu(self):
        # 空闲主机先做一遍 forecast，再依次注入外部 CPU、200MB 外部 GPU 进程、旧队列 ext：plan_key 均当轮失效且刷新 shared_room
        w = self.hosts.worker("h1")
        w.info = _host_info("h1", 1, total_mb=24576.0, free_mb=24576.0, mem_gb=128.0, cpu=16.0)
        q_sh = self.hosts.share("domain", "sh_ext", ["x1|echo 1   # exclusive=host vram=4 est_min=20"], "pa")
        pol = dict(self.m.POLICY, claim=[{"pool": "domain", "projects": ["pa"]}])
        self.hosts.sched("h1", pol)
        w.queue_durs([q_sh])
        _, reqs = w.requests([q_sh], False, pol=pol)
        for r in reqs:
            w.prep(r, NOW, {"tags": {}})
        w.forecast([q_sh], reqs, {"tags": {}}, NOW, pol)
        k0 = w.plan_key
        self.assertNotIn("ocpu", w.shv)
        self.assertNotIn("t", w.shv["cards"][0][3])
        # 1) 注入外部 CPU > VOID_CPU：当轮失效并输出 ocpu
        w.other["cpu"], w.cpu_n = 2.0, 2
        w.forecast([q_sh], reqs, {"tags": {}}, NOW + 1, pol)
        self.assertNotEqual(w.plan_key, k0)
        self.assertEqual(w.shv.get("ocpu"), 2.0)
        # 2) 清外部 CPU，注入 200 MB 可见外部 GPU 进程：当轮失效且 shared_room 带 t 标记
        w.other["cpu"], w.cpu_n = 0.0, 0
        k1 = w.plan_key
        w.gp = [{"uuid": "GPU-h1-0", "owner": "other", "job": None, "mb": 200.0, "hpid": 4321, "comm": "ext", "ka": False, "_j": None}]
        w.forecast([q_sh], reqs, {"tags": {}}, NOW + 2, pol)
        self.assertNotEqual(w.plan_key, k1)
        self.assertIn("t", w.shv["cards"][0][3])
        # 3) 清 gp，注入旧 gpu_queue.sh 任务：同样当轮失效且 shared_room 用 ext_ours（不混入 t 标记）保留 ours 语义
        w.gp = []
        w.ext = {"leg1": {"name": "legacy1", "gpus": ["GPU-h1-0"], "hold": False}}
        k2 = w.plan_key
        w.forecast([q_sh], reqs, {"tags": {}}, NOW + 3, pol)
        self.assertNotEqual(w.plan_key, k2)
        self.assertNotIn("t", w.shv["cards"][0][3])
        self.assertEqual(w.shv.get("ext_ours"), [["legacy1", [0]]])

    def test_shadow_cut_bar_retry_heterogeneous_cards_no_crash(self):
        # 端到端验证 Worker.shadow 在异构 48G/8G 双卡 + 大卡未知时长在跑 + cut 换卡失败时不抛 TypeError
        w = self.hosts.worker("h1")
        w.info = {"os": "linux", "mem": {"limit": 128.0, "anon": 4.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs",
                  "gpus": [{"i": 0, "uuid": "GPU-h1-0", "name": "A100", "total": 48000.0, "used": 4096.0, "free": 43904.0, "util": 20.0},
                           {"i": 1, "uuid": "GPU-h1-1", "name": "T4", "total": 8000.0, "used": 0.0, "free": 8000.0, "util": 0.0}]}
        w.running["run:u1"] = {"key": "run:u1", "project": "pa", "name": "u1", "gpus": ["GPU-h1-0"], "t0": NOW - 600,
                               "est": {"vram": 4.0, "ram": 4.0, "cpus": 2, "dur": None, "util": 95.0},
                               "acct": {"vram": {"GPU-h1-0": 4096.0}, "ram": 4.0, "cpu": 2.0},
                               "ngpu": 1, "excl": None, "tag": None, "hold": False, "use": {"vram_by": {"GPU-h1-0": 4096.0}}}
        w.ovr = [{"kind": "deadline", "at": NOW + 1200, "target": ""}]
        q = self.hosts.share("domain", "q_het", ["j_cut|echo 1   # vram=10 est_min=15"], "pb")
        pol = dict(self.m.POLICY, claim=[{"pool": "domain", "projects": ["pb"]}])
        self.hosts.sched("h1", pol)
        _, reqs = w.requests([q], False, pol=pol)
        r = reqs[0]
        w.prep(r, NOW, {"tags": {}})
        r["est"]["util"] = 95.0
        self.assertIsNone(w.shadow(r, NOW, pol, set(), {"tags": {}}))

    def test_live_and_sim_exclusive_hold_barrier_and_overlap_parity(self):
        """真放行 admit(..., holds=...) 与 simulate 在机主优先反超旧预约及双独占重叠下同序同卡启动。"""
        pol = dict(self.m.POLICY, own={"pr": "ur", "pa": "ua", "pb": "ub"})
        use = {"pr": 0.0, "pa": 1.0, "pb": 20.0}
        # 1) 双独占重叠预约：t=now 卡空，两预约指向同卡 -> 真放行与推演均由排前的 e1 立刻启动
        holds_ov = {"q1": {"cards": ["G0"], "until": NOW - 10}, "q2": {"cards": ["G0"], "until": NOW - 10}}
        s_live = _snap([_card(0)], holds=dict(holds_ov))
        reqs_ov = [
            dict(_spec("e1", key="q1", project="pa", excl="gpu", dur=30.0), since=NOW - 120.0, charge=0.5),
            dict(_spec("e2", key="q2", project="pb", excl="gpu", dur=5.0), since=NOW - 60.0, charge=0.5),
        ]
        live_ran = []
        def _pl(r):
            cs, why, is_res = self.m.place(r, s_live, NOW)
            if cs is None:
                return why, is_res
            live_ran.append(r["name"])
            s_live["jobs"].append(self.m.acct_job(r, cs, NOW, NOW + r["dur"] * 60, s_live["cpu_cap"], 1))
            return None
        self.m.admit(reqs_ov, set(), pol, dict(use), NOW, _pl, holds=s_live["holds"])
        qs_ov = [
            {"key": "q1", "kind": "queue", "project": "pa", "allowed": None, "par": 1, "since": NOW - 120.0, "jobs": [dict(reqs_ov[0])]},
            {"key": "q2", "kind": "queue", "project": "pb", "allowed": None, "par": 1, "since": NOW - 60.0, "jobs": [dict(reqs_ov[1])]},
        ]
        out_sim, stuck_sim = self.m.simulate(NOW, _snap([_card(0)], holds=dict(holds_ov)), qs_ov, set(), pol=pol, use=dict(use))
        self.assertEqual(stuck_sim, {})
        self.assertEqual(live_ran, ["e1"])
        self.assertEqual([e["name"] for e in out_sim if e["t0"] <= NOW + 1e-6], ["e1"])
        # 2) 机主优先满 cap 反超旧预约：t=now 卡空，pb 为机主且等满 30m，pa 持有旧预约 -> 真放行与推演均放行 b1
        pol_own = dict(pol, owner_projects=["pb"])
        s_live2 = _snap([_card(0)], holds={"qe": {"cards": ["G0"], "until": None}})
        reqs_st = [
            dict(_spec("e1", key="qe", project="pa", excl="gpu", dur=30.0), since=NOW - 60.0, charge=0.5),
            dict(_spec("b1", key="qb", project="pb", excl=None, dur=40.0), since=NOW - 1800.0, charge=0.5),
        ]
        live_ran2 = []
        def _pl2(r):
            cs, why, is_res = self.m.place(r, s_live2, NOW)
            if cs is None:
                return why, is_res
            live_ran2.append(r["name"])
            s_live2["jobs"].append(self.m.acct_job(r, cs, NOW, NOW + r["dur"] * 60, s_live2["cpu_cap"], 1))
            return None
        self.m.admit(reqs_st, set(), pol_own, dict(use), NOW, _pl2, holds=s_live2["holds"])
        qs_st = [
            {"key": "qe", "kind": "queue", "project": "pa", "allowed": None, "par": 1, "since": NOW - 60.0, "jobs": [dict(reqs_st[0])]},
            {"key": "qb", "kind": "queue", "project": "pb", "allowed": None, "par": 1, "since": NOW - 1800.0, "jobs": [dict(reqs_st[1])]},
        ]
        out_sim2, stuck_sim2 = self.m.simulate(NOW, _snap([_card(0)], holds={"qe": {"cards": ["G0"], "until": None}}),
                                               qs_st, set(), pol=pol_own, use=dict(use))
        self.assertEqual(stuck_sim2, {})
        self.assertEqual(live_ran2, ["b1"])
        self.assertEqual([e["name"] for e in out_sim2 if e["t0"] <= NOW + 1e-6], ["b1"])


class SimplificationWhitelistRatchetTest(SmallTest):
    """校验 ② 类刻意简化白名单纯度及与文档 1:1 双向同步。"""

    def test_whitelist_keys_unique_nonempty_and_synced_with_docs(self):
        from labmon.worker import forecast as _fc
        wl = _fc.SIM_ADMIT_SIMPLIFICATIONS
        self.assertTrue(wl)
        keys = [k for k, _ in wl]
        self.assertEqual(len(keys), len(set(keys)), "SIM_ADMIT_SIMPLIFICATIONS 存在重复键")
        for k, desc in wl:
            self.assertRegex(k, r"^[a-z][a-z0-9_]+$")
            self.assertTrue(isinstance(desc, str) and len(desc.strip()) >= 8)

        # 白名单绝不能混入已收口的 ① 类真实准入核心（防倒退）
        forbidden = {"vram", "ram", "cpu", "ext_busy", "ext_theirs", "effective_excl", "owner_default", "card_cap",
                     "par_step_cooldown", "io_throttle_advisory", "candidate_order", "pool_hold", "wait_cap"}
        self.assertEqual(set(keys) & forbidden, set())

        # 与 docs/worker.md「推演 vs 真放行刻意简化边界」表格 1:1 双向同步
        worker_doc = (ROOT / "docs" / "worker.md").read_text(encoding="utf-8")
        sec = worker_doc.split("### 推演 vs 真放行刻意简化边界", 1)[1].split("\n- 运行中任务的预计结束", 1)[0]
        doc_keys = re.findall(r"^\|\s*`([a-z][a-z0-9_]+)`\s*\|", sec, re.M)
        self.assertEqual(doc_keys, keys, "docs/worker.md 刻意简化边界表与 SIM_ADMIT_SIMPLIFICATIONS 漂移")

        # docs/scheduler.md 必须引用该边界表与白名单常量
        sched_doc = (ROOT / "docs" / "scheduler.md").read_text(encoding="utf-8")
        self.assertIn("SIM_ADMIT_SIMPLIFICATIONS", sched_doc)
        self.assertIn("推演-vs-真放行刻意简化边界", sched_doc)
