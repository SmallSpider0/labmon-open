"""推演（forecast / simulate）与任务时长估计（duration）测试。"""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from unittest import mock
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import Hosts, load_worker, usage_row, worker_module  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402
from helpers import UnitBase  # noqa: E402


class ForecastDeadlineTest(UnitBase, MediumTest):
    def test_first_tick_timeout_still_writes_status_and_reaps_next_round(self):
        w = self.w
        with mock.patch.object(w, "sample"), mock.patch.object(w, "keepalive"), mock.patch.object(w, "scan_local"), \
                mock.patch.object(self.m.osutil, "reap_children") as reap:
            self.cards(40000)
            w.gp_ok = True
            with mock.patch.object(self.m.common, "FORECAST_BUDGET_S", 0):
                w.tick([], True)
            plan = json.loads(Path(w.p.status).read_text())["plan"]
            self.assertEqual((plan["t"], plan["lanes"]), (0, []))
            self.assertIn("over", plan)
            reap.reset_mock()
            w.tick([], False)
            reap.assert_called()
            self.assertNotIn("over", json.loads(Path(w.p.status).read_text())["plan"])

    def test_expire_inside_sim_and_backlog_keeps_complete_plan(self):
        w, fc, now = self.w, self.m.forecast, self.hosts.now()
        self.cards(40000)
        self.hosts.sched(w.host, dict(pool="pool", pool_hosts=[w.host], claim=[dict(pool="pool", projects=None)]))
        q, = self.hosts.queues({"q": ["j|true # vram=10 est_min=30"]}, "p")
        q["shared"] = "pool"
        Path(q["state"]).mkdir(parents=True, exist_ok=True)
        w.queue_durs([q])
        pol = w.policy()
        w.forecast([q], [], {}, now, pol)
        self.assertTrue(w.plan["lanes"])
        for runner in (fc._SimRunner, fc._BacklogRunner):
            previous = w.plan
            state = (w.plan_key, w.ends, w.starts, w.shv, w.shq, w.gang_eta)
            now = self.hosts.advance(self.m.FORECAST_EVERY + 1)
            tick = runner._tick
            clock = mock.Mock()
            clock.monotonic.return_value = 0.0

            def expire(obj, t, push):
                clock.monotonic.return_value = self.m.FORECAST_BUDGET_S + 1
                tick(obj, t, push)
                self.fail("推演事件内未检查预算")

            with self.subTest(runner=runner), mock.patch.object(fc, "_time", clock), mock.patch.object(runner, "_tick", expire):
                w.forecast([q], [], {}, now, pol)
                diag = w.forecast_diag
                self.assertTrue(diag["aborted"] and diag["periodic"])
                self.assertEqual(diag["main_ms"], 1000 * (self.m.FORECAST_BUDGET_S + 1))
                self.assertEqual((diag["elapsed_ms"], diag["eta_hi_ms"], diag["par_hints_ms"]), (diag["main_ms"], 0, 0))
                self.assertEqual((diag["passes"], diag["first_diverge"]), (1, None))
                self.assertIs(w.plan, previous)
                self.assertEqual((w.plan_key, w.ends, w.starts, w.shv, w.shq, w.gang_eta), state)
                w.write_status([q], [], {}, pol, {}, now)
                self.assertEqual(json.loads(Path(w.p.status).read_text())["plan"],
                                 dict(previous, over=self.m.FORECAST_BUDGET_S + 1, reuse="budget"))
            w.forecast([q], [], {}, now, pol)
            self.assertNotIn("over", w.plan)
            self.assertEqual(w.plan["t"], now)
        self.assertIn("超过预算", Path(w.p.log).read_text())


class ForecastInputTest(UnitBase, SmallTest):
    def setUp(self):
        super().setUp()
        self.now = self.hosts.freeze(1_700_000_000.0)
        self.cards(40000, 40000)
        self.pol = dict(self.m.POLICY, pool="pool", pool_hosts=[self.w.host], claim=[dict(pool="pool", projects=None)])
        self.q, = self.hosts.queues({"lane": ["job-a|true # vram=10 est_min=30", "job-b|true # vram=10 est_min=20 after=job-a"]}, "proj-a")
        self.q["shared"] = "pool"
        Path(self.q["state"]).mkdir(parents=True, exist_ok=True)
        self.w.queue_durs([self.q])
        self.fc = self.m.forecast

    def test_backlog_inputs_end_with_each_solve(self):
        for offset, queues in ((0, [self.q]), (1, [self.q]), (self.m.FORECAST_EVERY, [])):
            self.w.forecast(queues, [], {}, self.now + offset, self.pol)
            self.assertNotIn("blin", vars(self.w))
            self.assertFalse(any(isinstance(v, self.m.forecast.input._BacklogInputs) for v in vars(self.w).values()))
        self.assertFalse(self.w.plan["lanes"])

    def _mixed_input(self):
        w, q, now = self.w, self.q, self.now
        private, = self.hosts.queues({"private": ["local|true # vram=8 est_min=12"]}, "proj-b")
        Path(private["state"]).mkdir(parents=True, exist_ok=True)
        w.queue_durs([private, q])
        reqs = []
        for lane in (private, q):
            name, command = self.m.list_jobs(lane)[0]
            reqs.append(w.prep(self.m.queue_req(lane, self.m.job_of(name, command)), now, {}))
        room = self.m.shared_room(w.snapshot({}, now=now), [], now, nrun=0,
                                  ext_reg=[int(now + 1800), [], 0.0, 0.0, 1])
        w.peer_st = {"zz": dict(t=now, caps=list(self.m.CAPS), shared_pools=["pool"], shared_scope={"pool": None},
                                shared_lists=[dict(root=q["root"], jobs=q["jobs"], pool="pool", take=True)],
                                shared_room=room, share=dict(pool="other"))}
        w.pool_holds = [(q["key"], "job-a")]
        return self.fc.build_forecast_input(w, [private, q], reqs, {}, now, self.pol)

    def test_solver_inputs_across_main_upper_and_parallel(self):
        data = self._mixed_input()
        run = self.fc._ForecastRun(data)
        marks = {}
        with mock.patch.object(self.m.forecast.passes, "simulate", wraps=self.m.simulate) as single, \
                mock.patch.object(self.m.forecast.passes, "backlog_sched", wraps=self.m.backlog_sched) as multi, \
                mock.patch.object(run, "_calc_eta_hi", wraps=run._calc_eta_hi) as upper:
            result = run.forecast(data, marks)
            sim, bl = upper.call_args.args[:2]
            n = marks["passes"]
            self.assertGreater(n, 1)
            self.assertIn(single.call_count - n, (2, 3))
            self.assertEqual(single.call_count, multi.call_count)
            self.assertEqual(sim.peer_wait, {"proj-a"})
            self.assertEqual(bl.peer_wait, {"proj-b"})
            self.assertIs(bl.use, data.fair_share["use"])
            self.assertIsNot(sim.use, bl.use)
            self.assertEqual(bl.host_pool, {data.host: "pool", "zz": "other"})
            self.assertIn("other", bl.pools)
            self.assertTrue(bl.init_holds)
            self.assertEqual(multi.call_args_list[n].kwargs["views"]["zz"]["ext_reg"][0], self.now + 3600)
            self.assertEqual(bl.views["zz"]["ext_reg"][0], self.now + 1800)
            self.assertIs(single.call_args_list[n].kwargs["gangs"], data.hosts[data.host]["gangs"])
            self.assertIn(("proj-a", "job-a"), single.call_args_list[n + 1].kwargs["ends"])
            self._check_parallel(run, sim, bl, single, multi)
            common = "pol focus use cuse peer_runs peer_wait dead dead_deps live_ram".split()
            for calls, fields in ((single.call_args_list, common + "cut card_cap card_cap_until owner_extra".split()),
                                   (multi.call_args_list, common + "host_pool pools init_holds".split())):
                main = calls[n - 1].kwargs
                self.assertIs(main["prev_place"], data.prev_place)
                for call in calls[n:]:
                    self.assertNotIn("prev_place", call.kwargs)
                    for field in fields:
                        self.assertIs(call.kwargs[field], main[field], field)
        self.assertEqual(result, self.fc._ForecastRun(data).forecast(data, {}))
        self.assertIs(bl.pools, data.fair_share["extra"]["pools"])

    def _check_parallel(self, run, sim, bl, single, multi):
        dynamic = dict(wpar=1, gpar_until=self.now + 60, gpar_empty=True, par_lvl=1)
        sim = replace(sim, queues=[dict(sim.queues[0], **dynamic)])
        bl = replace(bl, lists=[dict(bl.lists[0], **dynamic)])
        local, shared = sim.queues[0]["key"], bl.lists[0]["key"]
        for keys in ((local,), (shared,), (local, shared)):
            before = single.call_count, multi.call_count
            rows = run.rerun(sim, bl, (), {}, dict.fromkeys(keys, 2))
            self.assertEqual({r.get("lane") or r["key"] for r in rows}, set(keys))
            self.assertEqual((single.call_count, multi.call_count), (before[0] + (local in keys), before[1] + 1))
            args = multi.call_args.kwargs
            if local in keys:
                q, = single.call_args.kwargs["queues"]
                self.assertEqual(q["par"], 2)
                self.assertFalse(dynamic.keys() & q.keys())
                self.assertIsNot(args["views"][run.host], bl.views[run.host])
                self.assertIs(single.call_args.kwargs["ends"], sim.ends)
            else:
                self.assertIs(args["views"], bl.views)
                self.assertIsNone(args["priv_out"])
            if shared in keys:
                lane, = args["lists"]
                self.assertEqual((lane["par"], lane["wpar"]), (2, 1))
                self.assertNotIn("par_lvl", lane)
            else:
                self.assertIs(args["lists"], bl.lists)
            self.assertEqual((sim.queues[0]["par_lvl"], bl.lists[0]["par_lvl"]), (1, 1))

    def test_upper_budget_skips_work_at_both_thresholds(self):
        data = self._mixed_input()
        run = self.fc._ForecastRun(data)
        with mock.patch.object(run, "_calc_eta_hi", wraps=run._calc_eta_hi) as upper:
            run.forecast(data, {})
        sim, bl, _, over, *rest = upper.call_args.args
        budget = self.m.FORECAST_BUDGET_S
        with mock.patch.object(self.m.forecast.passes, "simulate", wraps=self.m.simulate) as single, \
                mock.patch.object(self.m.forecast.passes, "backlog_sched", wraps=self.m.backlog_sched) as multi:
            self.assertEqual(run._calc_eta_hi(sim, bl, time.monotonic() - budget, over, *rest), {})
            single.assert_not_called()
            with mock.patch.object(self.m.forecast.passes, "_time") as clock:
                clock.monotonic.side_effect = [budget * 0.5, budget * 0.75, budget * 0.75]
                run._calc_eta_hi(sim, bl, 0, over, *rest)
            single.assert_called_once()
            multi.assert_not_called()

    def test_key_and_solve_only_use_captured_state(self):
        w, fc, q = self.w, self.fc, self.q
        req = self.req(project="proj-b", name="job-c", ngpu=1, vram=8, est_min=12)
        with mock.patch.object(self.m.queue, "claims", wraps=self.m.queue.claims) as claims:
            data = fc.build_forecast_input(w, [q], [req], {}, self.now, self.pol)
            claims.assert_called_once()
        with self.assertRaises(AttributeError):
            data.as_of = 0
        with self.assertRaises(TypeError):
            data.hosts[w.host]["cards"][0]["free"] = 0
        with self.assertRaises(TypeError):
            data.queues[1][q["key"]]["jobs"].clear()
        w.info["gpus"].clear()
        w.qlists.clear()
        w.durs.clear()
        w.durk.clear()
        w.ovr.append({"kind": "pause"})
        w.dep_idx["proj-a", "job-a"] = "failed"
        w.pool_holds.append(("lane", "job-b"))
        req["est"]["vram"] = 1000
        self.pol["pool_hosts"].clear()
        Path(q["jobs_path"]).write_text("")
        (Path(q["state"]) / "job-a.done").touch()
        q["drain"] = True
        err = AssertionError("求解期间回读外部状态")
        with mock.patch("builtins.open", side_effect=err), mock.patch("os.listdir", side_effect=err), \
                mock.patch("os.stat", side_effect=err), \
                mock.patch.object(self.m.sched, "duration", side_effect=err):
            self.assertEqual(fc._forecast_plan_key(data), (data.key, data.next_anchors))
            first = fc.solve_forecast(data)
            self.hosts.advance(86400)
            self.assertEqual(first, fc.solve_forecast(data))
        self.assertEqual(first["plan_key"]["pool_holds"], ())
        self.assertEqual(first["plan"]["t"], self.now)
        self.assertEqual({j["name"] for lane in first["plan"]["lanes"] for j in lane["jobs"]}, {"job-a", "job-b", "job-c"})
        self.assertFalse(w.durk)

    def test_failure_at_assembly_never_publishes_intermediates(self):
        w, fc = self.w, self.fc
        w.forecast([self.q], [], {}, self.now, self.pol)
        saved = vars(w).copy()
        before = json.dumps(w.plan, sort_keys=True)
        now = self.now + self.m.FORECAST_EVERY
        def fail(*args, **kwargs):
            for k, v in saved.items():
                self.assertIs(vars(w)[k], v, k)
            raise RuntimeError("装配中断")
        with mock.patch.object(fc._ForecastRun, "plan_lanes", fail), self.assertRaisesRegex(RuntimeError, "装配中断"):
            w.forecast([self.q], [], {}, now, self.pol)
        self.assertEqual(vars(w), saved)
        with mock.patch.object(fc._ForecastRun, "plan_lanes", side_effect=fc._ForecastTimeout):
            w.forecast([self.q], [], {}, now, self.pol)
        self.assertTrue(w.forecast_diag["aborted"])
        self.assertEqual(vars(w).keys(), saved.keys())
        for k, v in saved.items():
            if k != "forecast_diag":
                self.assertIs(vars(w)[k], v, k)
        self.assertEqual(json.dumps(w.plan, sort_keys=True), before)
        self.assertEqual(fc._forecast_start.get(), math.inf)

    def test_reuse_skips_queue_and_previous_placement_expansion(self):
        w, fc = self.w, self.fc
        w.forecast([self.q], [], {}, self.now, self.pol)
        with mock.patch.object(self.m.queue, "rows_left", side_effect=AssertionError), \
                mock.patch.object(fc, "_prev_place", side_effect=AssertionError):
            w.forecast([self.q], [], {}, self.now + 1, self.pol)
            self.assertEqual(w.forecast_diag["reason"], "hit")
            # 三桶内跳过展开，原来的 512 MiB 跌幅跨八桶，必须当轮重算。
            w.info["gpus"][0]["free"] -= 192
            w.forecast([self.q], [], {}, self.now + 2, self.pol)
            self.assertEqual(w.forecast_diag["reason"], "soft_throttled")
        w.info["gpus"][0]["free"] -= 512 - 192
        w.forecast([self.q], [], {}, self.now + 3, self.pol)
        self.assertEqual(w.forecast_diag["reason"], "changed")
        self.assertIn("capacity", w.forecast_diag["changed"])
        self.assertTrue(w.forecast_diag["hard_changed"])


class ForecastTest(UnitBase, SmallTest):
    """推演写进状态的 plan（forecast）：运行中的单元是 run 条，等待中的单元排在它后面、after 写着等谁，放不下的写原因；输入没变不重算。"""

    def test_previous_physical_card_only_affects_forecast(self):
        now = self.hosts.freeze(1_700_000_000.0)
        self.cards(40000, 40000)
        r = self.req(project="proj-a", name="job-a", ngpu=1, vram=20, est_min=10)
        w = self.w
        w.forecast([], [r], {}, now, self.m.POLICY)
        self.assertEqual(w.plan["lanes"][0]["jobs"][0]["gpus"], [0])
        self.cards(39999, 40000)
        # 限额变化触发重算。显存相差 1 MiB 时推演沿用原卡，实时准入仍选空闲更多的卡。
        w.forecast([], [r], {"tags": {"tag-a": 1}}, now + 1, self.m.POLICY)
        self.assertEqual(w.plan["t"], now + 1)
        self.assertEqual(w.forecast_diag["moved_gpu"], 0)
        self.assertEqual(w.plan["lanes"][0]["jobs"][0]["gpus"], [0])
        cs, _, _ = self.m.place(w.as_job(r), w.snapshot({}, now=now + 1), now + 1)
        self.assertEqual([c["i"] for c in cs], [1])
        self.cards(20000, 40000)
        w.forecast([], [r], {}, now + 2, self.m.POLICY)
        self.assertEqual(w.forecast_diag["moved_gpu"], 1)
        self.assertEqual(w.plan["lanes"][0]["jobs"][0]["gpus"], [1])

    def test_dominant_share_from_history_to_forecast(self):
        now = self.hosts.now()
        self.cards(40960, total=40960)
        self.w.hist = [usage_row("train", "p", now - 4000, now - 400, gpus=["GPU-a"], gpu="A",
                                 vram_peak=4096, gpu_util=75, ram_peak=4)]
        r = self.req(name="train", ngpu=1, est_min=60)
        job = self.w.as_job(r)
        self.assertEqual(job["util"], 75)
        self.assertEqual(job["cards"], 0.75)
        self.assertEqual(r["charge"], self.m.charge_hours(job["cards"], r["dur"]))
        snap = self.w.snapshot({}, now=now)
        probe = self.m.forecast._fluid_probe_host(snap, [], job, now, 1)
        self.assertEqual(probe["cards"], job["cards"])
        self.assertEqual(probe["placed"][0]["cards"], job["cards"])

    def test_slots_in_plan(self):
        now = time.time()
        self.cards(10000)
        self.w.running["slot:1"] = {"key": "slot:1", "kind": "slot", "name": "r1", "project": "p", "t0": now - 600, "est_min": 30, "gpus": ["GPU-a"],
                                    "est": {"ram": 1.0, "vram": 30.0}, "use": {}, "tag": None, "excl": None}
        reqs = [self.req(key="slot:2", project="q", name="u2", ngpu=1, vram=20.0, est_min=10),
                self.req(key="slot:3", project="q", name="u3", ngpu=1, vram=50.0, est_min=10)]
        self.w.forecast([], reqs, {}, now, self.m.POLICY)
        lanes = {ln["kind"] + ":" + ln["project"] + ":" + (ln["jobs"] or [{"name": ""}])[0]["name"]: ln for ln in self.w.plan["lanes"]}
        run = lanes["slot:p:r1"]["jobs"][0]
        self.assertEqual((run["run"], run["t0"], run["t1"], run["gpus"]), (True, round(now - 600), round(now + 1200), [0]))
        u2 = lanes["slot:q:u2"]["jobs"][0]
        self.assertEqual((u2["t0"], u2["t1"], u2["after"]), (round(now + 1200), round(now + 1800), [["p", "r1"]]))
        self.assertEqual(lanes["slot:q:"]["stuck"], "一直排不上，放不下（要的比卡的显存还大）")
        self.assertEqual(self.w.starts, {("slot:2", "u2"): round(now + 1200)})
        t = self.w.plan["t"]
        self.w.forecast([], reqs, {}, now + 1, self.m.POLICY)                              # 输入没变、不到 FORECAST_EVERY：沿用
        self.assertEqual(self.w.plan["t"], t)
        self.w.forecast([], reqs[:1], {}, now + 2, self.m.POLICY)                          # 等的变了：重算
        self.assertEqual((self.w.plan["t"], len(self.w.plan["lanes"])), (now + 2, 2))


    def test_run_end_by_own_concurrency(self):
        # #86：运行中任务的预计结束（没有 eta.json 时）按它自己的同卡并行数挑同类记录，不按给新任务的 k_now：
        # 卡 0 上 5 条在跑、卡 1 空着（k_now = 1）；同类单跑 20 分钟（conc 1）、并行 6 条 60 分钟（conc 6）
        now = time.time()
        self.cards(40000, 40000)
        self.w.hist = ([usage_row("v_s%d" % i, "p", now - 86400, now - 86400 + 1200, conc=1.0, gpus=["GPU-b"], gpu="A") for i in range(3)]
                       + [usage_row("v_s%d" % i, "p", now - 7200, now - 7200 + 3600, conc=6.0, gpus=["GPU-a"], gpu="A") for i in range(3, 6)])
        for i in range(5):
            self.w.running["k%d" % i] = {"key": "k%d" % i, "kind": "queue", "name": "v_s%d" % (10 + i), "project": "p", "t0": now - 600, "est_min": None,
                                         "gpus": ["GPU-a"], "est": {"ram": 1.0, "vram": 5.0, "cpus": 1}, "use": {}, "tag": None, "excl": None}
        self.assertEqual(self.w.k_now(), 1)
        self.w.durs = {"k0": {"v_s10": {"min": 20.0}}}                      # queue_durs 按 k_now 给排队的算的：单跑的 20 分钟
        j = self.w.running["k0"]
        self.assertEqual(self.w.k_of(j), 5)                                  # 还没量到 conc：按此刻卡 0 上的条数（含自己）
        self.assertAlmostEqual(self.w.run_end(j, now), now - 600 + 3600, delta=1)
        j["use"]["conc"] = 1.2                                               # 量到了：按它（按时间加权，与用量行同口径）
        self.assertAlmostEqual(self.w.run_end(j, now), now - 600 + 1200, delta=1)
        self.assertEqual(self.w.req_dur(j), 20.0)                            # 不给 k 的（等待中的请求、截止前的准入）照旧按 k_now
        # 此刻同卡几条（含自己、占位不算、多卡取平均）只有 card_conc 一处：measure 的 conc 与 k_of 的回退同口径（Codex 审查）
        hold = {"name": "hold_x", "gpus": ["GPU-a"]}
        jobs = list(self.w.running.values()) + [hold]
        self.assertEqual(self.m.card_conc(j, ["GPU-a", "GPU-b"], jobs), 3.0)    # 卡 0 上 5 条、卡 1 上只有自己
        self.assertEqual(self.m.card_conc({"name": "new"}, ["GPU-a"], jobs), 6.0)

    def test_rolling_estimate_marks_only_expired_jobs(self):
        now = self.hosts.now()
        self.cards(40000)
        j = {"key": "job-a", "name": "job-a", "project": "proj-a", "t0": now - 660,
             "est_min": 10, "gpus": ["GPU-a"], "use": {}, "kind": "slot",
             "est": {"ram": 1.0, "vram": 2.0, "cpus": 1}, "tag": None}
        self.w.running = {j["key"]: j}
        for minutes, expired in ((10, True), (21, False)):
            j["est_min"] = minutes
            snap = self.w.snapshot({}, now=now)
            lane, = self.w.plan_lanes(snap["jobs"], [], {}, {"job-a": {}}, {})
            row, = lane["jobs"]
            self.assertEqual(row["t1"], round(now + 600))
            self.assertEqual(bool(row.get("est_overrun")), expired)

    def test_io_does_not_change_admission(self):
        # io= 只记录（期 3 才可能用）：同样的请求带不带 io=，放不放（place）、放行顺序与排位（admit）、推演（forecast 的 plan）都一样
        h = self.m.hints("python x.py   # gpus=1 vram=20 cpus=64 io=heavy")
        self.assertEqual((h["cpus"], h["io"]), (64.0, "heavy"))
        self.assertEqual(dict(h, cpus=None, io=None), self.m.hints("python x.py   # gpus=1 vram=20"))
        now = time.time()
        gpus = self.cards(30000, 10000)
        self.w.running["slot:1"] = {"key": "slot:1", "kind": "slot", "name": "r1", "project": "p", "t0": now - 600, "est_min": 30, "gpus": ["GPU-b"],
                                    "est": {"ram": 1.0, "vram": 30.0}, "use": {}, "tag": None, "excl": None}
        plain = [self.req(key="slot:2", project="q", name="u2", ngpu=1, vram=20.0, est_min=10),
                 self.req(key="slot:3", project="r", name="u3", ngpu=1, vram=29.0, est_min=20),
                 self.req(key="slot:4", project="q", name="u4", ngpu=2, vram=50.0, est_min=10)]

        def place(r):                                                       # 准入核心按此刻的快照判（不真开跑）
            cards, why, res = self.m.place(self.w.as_job(r), self.w.snapshot({}, gpus, ()), now)
            return None if cards is not None else (why, res)

        def outcome(reqs):
            placed = [(place(r), self.m.place(self.w.as_job(r), self.w.snapshot({}, gpus, ()), now)[0]) for r in reqs]
            order = []
            waits = self.m.admit(reqs, set(), self.m.POLICY, {"q": 1.0}, now, lambda r: order.append(r["key"]) or place(r))
            self.w.plan_key = None
            self.w.forecast([], reqs, {}, now, self.m.POLICY)
            return placed, order, [(r["key"], why, pos) for r, why, pos in waits], self.w.plan["lanes"], self.w.starts
        base = outcome(plain)
        self.assertEqual([c is not None for _, c in base[0]], [True, False, False])   # u2 放得下；u3、u4 要等：比较有意义
        self.assertTrue(base[2] and base[4])
        self.assertEqual(base, outcome([dict(r, io="heavy") for r in plain]))
        self.assertEqual(base, outcome([dict(r, io="light") for r in plain]))


class SimulateTest(MediumTest):
    """推演（simulate）：同一套放行规则往后排，在跑的按预计结束腾出资源。"""

    def setUp(self):
        self.m = load_worker({})
        self.now = 1_000_000.0

    def job(self, name, vram=19.0, dur=60, **kw):
        """清单上的一个任务（job_spec 的形状）：每张卡要 vram GiB（放行时另留 1 GiB），占卡按 40 GiB 的卡算。"""
        return dict({"name": name, "ngpu": 1, "vram": vram, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "excl": None, "tag": None, "dur": dur, "hold": False,
                     "cpus": 1, "cpu_src": "缺省 1 核", "cards": vram / 40}, **kw)

    def test_parallel_queue_window(self):
        # #147：par=3 的队列在推演里同卡每分钟加一行，最多并发 3 行，第 4 行等前面有一行跑完；串行（不写 par）照旧一次一行
        jobs = [self.job("p%d" % i, vram=1.0, dur=10) for i in range(1, 5)]
        out, _ = self.run_([(0, "A", 40000.0)], [], [dict(self.q("a", jobs), par=3)])
        self.assertEqual(sorted(out[n][0] for n in ("p1", "p2", "p3", "p4")), [0.0, 1.0, 2.0, 10.0])
        out, _ = self.run_([(0, "A", 40000.0)], [], [self.q("a", [dict(j) for j in jobs])])
        self.assertEqual([out[n][0] for n in ("p1", "p2", "p3", "p4")], [0.0, 10.0, 20.0, 30.0])
        # 开始时同一车道已有 2 行在跑（快照 jobs 的 lane）：只再排 1 行
        run = [dict(self.ran("a|r%d" % i, "r%d" % i, 30, 1000.0), lane="a") for i in (1, 2)]
        out, _ = self.run_([(0, "A", 40000.0)], run, [dict(self.q("a", [dict(j) for j in jobs]), par=3)])
        self.assertEqual(sorted(out[n][0] for n in ("p1", "p2", "p3", "p4")), [0.0, 10.0, 20.0, 30.0])

    def test_duration_by_cards_at_start(self):
        # #67/#920 P1：同卡已有 1 条长任务时同刻拼入 a1/b1（k=3）经 PS 模型对称减速至 30m；没给 durk 用 dur
        durk = lambda k: {"min": 10.0 * k}                                     # noqa: E731
        out, _ = self.run_([(0, "A", 40000.0)], [self.ran("r", "r", 100, 1000.0)],
                           [self.q("a", [self.job("a1", vram=1.0, durk=durk)]), self.q("b", [self.job("b1", vram=1.0, durk=durk)])])
        self.assertEqual(sorted((out["a1"][1], out["b1"][1])), [30.0, 30.0])
        out, _ = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", vram=1.0, dur=7)])])   # 没给 durk：用 dur
        self.assertEqual(out["a1"][1], 7.0)

    def test_deadline_by_cut(self):
        # #139：推演里的截止按 job_spec 的 cut（已含余量）判，与真放行的 override_hit 同一个数；回填照旧按 dur × 1.2
        cut = (self.now + 3 * 3600, False)
        out, stuck = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", dur=60, cut=200.0)]), self.q("b", [self.job("b1", dur=60)])], cut=cut)
        self.assertEqual((list(out), list(stuck)), (["b1"], ["a"]))             # a1 中间值 60 分钟，截止按同类最长的 200 分钟：3 小时内跑不完；b1 没给 cut：60 × 1.2
        self.assertEqual(self.m.cut_min(self.job("x", dur=50)), 60.0)
        self.assertIsNone(self.m.cut_min(self.job("x", dur=None)))

    def test_barrier_reservation_reused(self):
        # #598：屏障的预约（shadow）推出来以后只有回填（结束在它之前）排上时沿用，与每一步都重推的结果逐项相同，推演次数少
        import random
        F = self.m.forecast
        rnd = random.Random(598)
        calls = {True: 0, False: 0}
        real = F.simulate
        for case in range(40):
            run = [self.ran("r%d" % i, "r%d" % i, rnd.choice([10, 30, 45, 90, 200]), rnd.choice([8000.0, 12000.0, 20000.0])) for i in range(rnd.randint(1, 3))]
            qs = []
            for i in range(rnd.randint(4, 9)):
                jobs = [self.job("q%d_%d" % (i, k), vram=float(rnd.choice([2, 6, 12, 18, 26, 34])), dur=rnd.choice([5, 15, 40, 90, None if case % 7 == 0 else 60]))
                        for k in range(rnd.randint(2, 6))]
                qs.append(dict(self.q("q%d" % i, jobs, since=rnd.choice([0, 1800, 5 * 3600]), project="p%d" % (i % 3)), par=rnd.choice([1, 1, 2])))
            res = {}
            for reuse in (True, False):
                n = [0]

                def count(*a, **kw):
                    n[0] += 1
                    return real(*a, **kw)
                with mock.patch.object(F, "RESERVE_REUSE", reuse), mock.patch.object(F, "simulate", count):
                    res[reuse] = self.run_([(0, "A", 40000.0)], [dict(x) for x in run], [dict(q, jobs=[dict(j) for j in q["jobs"]]) for q in qs])
                calls[reuse] += n[0]
            self.assertEqual(res[True], res[False], case)
        self.assertLess(calls[True], calls[False])

    def ran(self, key, name, end_min, vram_mb, t0=None):
        """开始时在卡 A 上跑着的任务（快照 jobs 的形状，显存记账 vram_mb），end_min 分钟后结束。"""
        return {"key": key, "project": key, "name": name, "t0": self.now if t0 is None else t0, "t1": self.now + end_min * 60, "gpus": ["A"],
                "vram": {"A": vram_mb}, "ram": 1.0, "cpu": 1.0, "excl": None, "tag": None, "hold": False, "ngpu": 1, "use": {}, "cards": vram_mb / 40000}

    def q(self, key, jobs, since=0, project=None, allowed=None):
        return {"key": key, "kind": "queue", "project": project or key, "allowed": allowed, "since": self.now - since, "jobs": jobs}

    def snap(self, cards, running, tags=None, room=None, cpu_room=None):
        """真放行那样的资源快照（Worker.snapshot 的形状）：cards [(序号, UUID, 总显存 MB)]，推演自己换成推演口径（sim_snapshot）。"""
        return {"cards": [{"i": i, "uuid": u, "total": t, "free": t, "keep": 0.0, "other": 0.0, "ka": False} for i, u, t in cards], "limit": None,
                "room": room, "margin": 8.0, "cpu_cap": None if cpu_room is None else int(cpu_room), "cpu_room": cpu_room, "jobs": running, "ext": [], "gp": [], "cpu": None, "holds": {}, "tags": tags or {}, "owner": set(),
                "who": "labmon 之外的进程", "kept": False, "cut": None, "brief": False}

    def run_(self, cards, running, queues, **kw):
        S = self.snap(cards, running, kw.pop("tags", None), kw.pop("room", None), kw.pop("cpu_room", None))
        out, stuck = self.m.simulate(self.now, S, queues, kw.pop("focus", set()), **kw)
        return {e["name"]: ((e["t0"] - self.now) / 60, e["t1"] and (e["t1"] - self.now) / 60, e["gpus"], e["after"]) for e in out}, stuck

    def test_future_modes_and_projection(self):
        from labmon.worker import plan_view
        snap = self.snap([(0, "A", 40000), (1, "B", 40000)], [])
        for n, mode, share, expected in ((0, "host", False, "host"), (1, "gpu", False, "gpu"),
                                          (2, None, False, "gpu"), (2, None, True, None)):
            job = self.job("j", ngpu=n, excl=mode, share_gpu=share)
            out, _ = self.m.simulate(self.now, snap, [self.q("lane", [job])], set())
            self.assertEqual(out[0]["excl"], expected)
            info = dict(gpus=[dict(uuid=u, i=i) for i, u in enumerate("AB")])
            from types import SimpleNamespace
            lanes = self.m.Worker.plan_lanes(SimpleNamespace(info=info), [], out, {}, {"lane": {"project": "p"}}, {})
            st = plan_view.project({"a": dict(t=self.now, info=info, plan=dict(t=self.now, lanes=lanes))})["a"]
            self.assertEqual(plan_view.mode(st["plan"]["lanes"][0]["jobs"][0]), expected)

    def test_real_backfill_reselects_without_mutating_jobs(self):
        from labmon.worker.forecast import rate
        live = dict(self.ran("r", "live", 10, 1000), util=60, _ps_cr=1)
        x = dict(self.job("short", dur=2, vram=1, util=60, c_ref=1), key="s", project="p", allowed=None)
        t = self.now
        for other in ([], [(1, "B", 40000)]):
            snap = self.snap([(0, "A", 80000)] + other, [live])
            snap["gholds"] = {}
            first = ([snap["cards"][0]], None, False)
            for barrier in (t + 600, None):
                snap["holds"] = {} if barrier else {"x": dict(cards=["A"], until=t + 600)}
                result = rate.live_backfill(x, snap, t, first, barrier)
                self.assertEqual([c["i"] for c in result[0] or ()], [1] if other else [])
                self.assertNotIn("_ps", live)
                probe = dict(snap, jobs=[dict(live)])
                rate._ps_init_live(probe["jobs"], t)
                self.assertEqual(rate._cut_bar_retry(x, probe, t, first[0], bar_u=t + 600)[0], result[0])

    def test_worker_place_respects_drain_barrier(self):
        w = mock.Mock(gate=False, disk_gate=None)
        w._quota_wait.return_value = w._host_pref_yield.return_value = w.missing.return_value = None
        w.par_gate.return_value = (None, None)
        t0 = self.m.common.time.time()
        job = dict(self.job("short", dur=2, vram=1, util=60, c_ref=1), kind="queue", key="s",
                   project="p", allowed=None, _bar_until=t0 + 600)
        w.as_job.return_value = job
        live = dict(self.ran("r", "live", 10, 1000, t0=t0), t1=t0 + 600, util=60, _ps_cr=1)
        snap = self.snap([(0, "A", 40000)], [live])
        self.m.Worker.place(w, job, snap)
        w.launch.assert_not_called()
        self.assertEqual(job["code"], "bar_ps")
        self.assertNotIn("_ps", live)
        del job["_bar_until"]
        self.m.Worker.place(w, job, snap)
        w.launch.assert_called_once_with(job, snap["cards"])

    def test_room_timeout_and_idle_mask(self):
        from labmon.worker import pure
        from labmon.worker.forecast import rate as forecast_rate
        x = dict(self.ran("x", "timed", 10, 1000), timeout_min=3, mono_elapsed=60, pool_max_job_min=2)
        y = dict(self.ran("y", "other", 10, 1000), gpus=["A", "B"], ngpu=2)
        snap = self.snap([(0, "A", 40000), (1, "B", 40000)], [x, y])
        for use, expected in ((dict(vram=0), 1), (dict(vram=20, vram_by={"B": 20}), 1),
                              (dict(vram=20, vram_by={"A": 20}), .5)):
            y["use"] = use
            v = self.m.shared_room(snap, [x, y], self.now, nrun=2)
            for age in (0, 30):
                host = self.m._RoomHost(v)
                jobs, cards = host.own, host.S["cards"]
                self.assertEqual(pure.gpu_accounting(jobs, cards, full={"c0"})[1][id(jobs[0])], expected)
                ends = []
                forecast_rate._run_clock(jobs, host.S, self.now + age, lambda j, end, _: ends.append(end))
                self.assertEqual(ends, [self.now + 130])

    def test_previous_card_must_not_double_duration(self):
        cards = [(0, "B", 40000), (1, "A", 40000)]
        ref = {("proj-a", "job-a"): (None, (1,), self.now)}
        for prev in (None, ref):
            job = self.job("job-a", dur=10, durk=lambda k: {"min": 10 * k})
            q = self.q("queue-a", [job], project="proj-a")
            out, stuck = self.run_(cards, [self.ran("queue-b", "job-b", 60, 1)], [q], prev_place=prev)
            self.assertFalse(stuck)
            self.assertEqual(out["job-a"][:3], (0, 10, ["B"]))

    def test_single_host_release_and_expiry(self):
        cards = [(0, "card-a", 40000), (1, "card-b", 40000)]
        active = dict(self.ran("queue-b", "job-b", 1, 40000), gpus=["card-a"], vram={"card-a": 40000}, t1=self.now + 1)
        q = self.q("queue-a", [self.job("job-a", vram=30)], project="proj-a")
        for host, age, expected in ((None, 0, "card-a"), (None, 31, "card-b"), ("host-b", 0, "card-b")):
            ref = {("proj-a", "job-a"): (host, (0,), self.now - age)}
            out, stuck = self.run_(cards, [active], [q], prev_place=ref)
            self.assertFalse(stuck)
            self.assertEqual(out["job-a"][2], [expected])
            self.assertEqual(out["job-a"][0] * 60, int(expected == "card-a"))

    def test_cross_project_and_order(self):
        # b 的 b1 占着卡还要跑 60 分钟；a 的 a1 等显存，b1 跑完才轮到；b2 比 a2 先等，先排
        run = [self.ran("b", "b1", 60, 30000.0, t0=self.now - 600)]
        out, stuck = self.run_([(0, "A", 40000.0)], run, [self.q("a", [self.job("a1"), self.job("a2", 4.0, 30)], since=100),
                                                          self.q("b", [self.job("b2", 28.0, 120)])])
        self.assertEqual(out["a1"], (60.0, 120.0, ["A"], [["b", "b1"]]))
        self.assertEqual(out["b2"][:2], (120.0, 240.0))
        self.assertEqual(out["a2"][:2], (120.0, 150.0))
        self.assertEqual(stuck, {})

    def test_exclusive_hold_and_backfill(self):
        # 独占卡的任务轮到时留住卡，等 x1 跑完（10 分钟后）；small 5 分钟（×1.2）在那之前跑得完，回填进去；long 要 20 分钟，等独占跑完
        out, _ = self.run_([(0, "A", 40000.0)], [self.ran("x", "x1", 10, 1000.0)],
                           [self.q("e", [self.job("ex", 1.0, 30, excl="gpu")], since=10), self.q("s", [self.job("small", 1.0, 5)], since=5),
                            self.q("l", [self.job("long", 1.0, 20)], since=1)])
        self.assertEqual(out["ex"][:2], (10.0, 40.0))
        self.assertEqual(out["small"][:2], (0.0, 5.0))
        self.assertEqual(out["long"][:2], (40.0, 60.0))

    def test_stuck_and_deadline(self):
        # 放不下的（要的比卡大）一直排不上；没估时的占位任务挡住后面；续租截止前跑不完的不放
        out, stuck = self.run_([(0, "A", 40000.0)], [], [self.q("big", [self.job("huge", 88.0)]),
                                                         self.q("h", [self.job("hold1", 0.0, None, ngpu=0, hold=True), self.job("after_hold")]),
                                                         self.q("d", [self.job("short", dur=30), self.job("long", dur=150)])],
                               cut=(self.now + 3 * 3600, False))
        self.assertEqual(stuck["big"], "一直排不上，放不下（要的比卡的显存还大）")
        self.assertEqual(stuck["h"], "前面的占位任务不知道何时放行")
        self.assertEqual((out["hold1"][0], out["hold1"][1]), (0.0, None))
        self.assertEqual(out["short"][:2], (0.0, 30.0))
        self.assertNotIn("long", out)                         # 30 + 150×1.2 分钟 > 3 小时
        self.assertIn("截止前跑不完", stuck["d"])

    def test_stuck_on_dep_marked(self):
        # #183：排不上的队列里停在依赖上的记进 on_dep（写了依赖、等的不知道何时跑完的那一行；前面的占位任务不知道何时放行的那个占位任务），
        # 别的原因（放不下、时长不明、截止前跑不完）不记：依赖链空等的提醒只看后者
        on_dep = {}
        out, stuck = self.run_([(0, "A", 40000.0)], [], [self.q("big", [self.job("huge", 88.0)]),
                                                         self.q("h", [self.job("hold1", 0.0, None, ngpu=0, hold=True), self.job("after_hold")]),
                                                         self.q("w", [self.job("w0", dur=10), self.job("w1", dur=10, deps=["ghost"])]),
                                                         self.q("u", [self.job("u0", 1.0, None), self.job("u1", 1.0)]),
                                                         self.q("d", [self.job("short", 1.0, dur=30), self.job("long", 1.0, dur=150)])],
                               cut=(self.now + 3 * 3600, False), on_dep=on_dep)
        self.assertEqual(set(stuck), {"big", "h", "w", "u", "d"})
        self.assertEqual((stuck["h"], stuck["w"]), ("前面的占位任务不知道何时放行", "w1 等的 ghost 跑不成或不知道何时跑完"))
        self.assertEqual(on_dep, {"h": "hold1", "w": "w1"})

    def test_long_wait_barrier(self):
        # 等了 31 分钟、显存不够的 big 成了屏障，预计 20 分钟后 r1 跑完才放得下：small 10 分钟（×1.2）在那之前跑得完，回填；
        # slow 要 30 分钟，会推迟 big，让位到 big 放行后
        out, _ = self.run_([(0, "A", 40000.0)], [self.ran("r", "r1", 20, 30000.0)],
                           [self.q("big", [self.job("big", 24.0, 10)], since=31 * 60), self.q("small", [self.job("small", 1.0, 10)], since=60),
                            self.q("slow", [self.job("slow", 1.0, 30)], since=30)])
        self.assertEqual(out["big"][:2], (20.0, 30.0))
        self.assertEqual(out["small"][:2], (0.0, 10.0))
        self.assertEqual(out["slow"][:2], (20.0, 50.0))

    def test_long_waiting_keeps_fair_order_and_barrier_in_forecast(self):
        # 推演与真放行同一份 admit：高欠账 g 即使等满 5 小时也不反超低欠账 lo；当 g 份额更优且满 cap 时成屏障挡住 lo
        lo = [self.job("lo%d" % i, 16.0, 60) for i in range(1, 4)]
        out, _ = self.run_([(0, "A", 40000.0)], [self.ran("r", "r1", 20, 30000.0)],
                           [self.q("lo", lo, since=60), self.q("g", [self.job("g1", 30.0, 30)], since=5 * 3600)], use={"g": 10.0})
        self.assertEqual(out["lo1"][0], 20.0)
        self.assertEqual(out["g1"][0], 200.0)
        # 对照：g 份额更优（use=0 < lo=10）且已等满 30 分钟成屏障 → r1 跑完立即放 g1，lo1 排到 50m
        out_bar, _ = self.run_([(0, "A", 40000.0)], [self.ran("r", "r1", 20, 30000.0)],
                               [self.q("lo", [self.job("lo1", 16.0, 60)], since=60),
                                self.q("g", [self.job("g1", 30.0, 30)], since=40 * 60)], use={"lo": 10.0})
        self.assertEqual((out_bar["g1"][:2], out_bar["lo1"][0]), ((20.0, 50.0), 50.0))

    def test_simulate_fair_order_and_par_window_since(self):
        # 高权重零占用 u_hi 始终先于高欠账长等待 u_lo；并行窗口内保留行级 row_since 且上游提前完工不锁死下游
        pol = {"cap": 1800, "hl": 86400, "w": {}, "own": {"lo": "u_lo", "hi": "u_hi"}, "pw": {"u_hi": 4.0, "u_lo": 1.0}}
        cards4 = [(i, "G%d" % i, 40000.0) for i in range(4)]
        out_b, _ = self.run_(
            cards4, [],
            [dict(self.q("lo", [self.job("lo%d" % i, 30.0, 30) for i in range(1, 5)], since=5 * 3600), par=4),
             dict(self.q("hi", [self.job("hi%d" % i, 30.0, 30) for i in range(1, 5)], since=60), par=4)],
            pol=pol, use={"lo": 20.0, "hi": 0.0}, cuse={"lo": 20.0, "hi": 0.0},
        )
        self.assertEqual(sorted(n for n, v in out_b.items() if v[0] == 0.0), ["hi1", "hi2", "hi3", "hi4"])
        self.assertEqual(out_b["lo1"][0], 30.0)

        # 上游 job_a 初始 ends 估晚（+60m），本遍在 t=0 开跑并于 +10m 完工：下游 job_b 须在 +10m 立即开跑
        out_early, _ = self.run_(
            [(0, "A", 40000.0), (1, "B", 40000.0)], [],
            [self.q("p1", [self.job("job_a", 20.0, 10)], since=0),
             self.q("p2", [self.job("job_b", 20.0, 10, deps=["p1/job_a"])], since=0)],
            pol=pol, ends={("p1", "job_a"): self.now + 3600},
        )
        self.assertEqual((out_early["job_a"][0], out_early["job_b"][0]), (0.0, 10.0))

        # 并行窗口行级 row_since 与 wpar 解除：同人两行先等满 cap 的大任务在限流解除后仍凭原 row_since 立屏障
        out_wpar, _ = self.run_(
            [(0, "A", 40000.0)], [self.ran("other", "bg", 10, 30000.0)],
            [dict(self.q("hi", [self.job("hi_big", 30.0, 30)], since=0),
                  par=2, wpar=1, gpar_until=self.now + 60, row_since={"hi_big": self.now - 3600}),
             self.q("lo", [self.job("lo_sm", 15.0, 30)], since=30)],
            pol=pol, use={"hi": 0.0, "lo": 20.0}, cuse={"hi": 0.0, "lo": 20.0},
        )
        self.assertEqual((out_wpar["hi_big"][0], out_wpar["lo_sm"][0]), (10.0, 40.0))

    def test_simulate_gang_hold_follows_fair_order(self):
        # 成组任务遵循统一公平份额：份额更优的成组 g1 整组在 t=0 一起启动，高欠账长等待方不反超低欠账方
        pol = {"cap": 1800, "hl": 86400, "w": {}, "own": {"lo": "u_lo", "hi": "u_hi"}, "pw": {"u_hi": 4.0, "u_lo": 1.0}}
        cards2 = [(0, "G0", 40000.0), (1, "G1", 40000.0)]
        gangs1 = {("lo", "g1"): {"at": self.now, "local": {("q1", "m1"): self.now, ("q2", "m2"): self.now}}}
        out1, _ = self.run_(
            cards2, [],
            [self.q("q1", [self.job("m1", 30.0, 60, gang="g1", gn=2)], project="lo", since=5 * 3600),
             self.q("q2", [self.job("m2", 30.0, 60, gang="g1", gn=2)], project="lo", since=5 * 3600),
             self.q("qb1", [self.job("b1", 30.0, 60)], project="hi", since=60),
             self.q("qb2", [self.job("b2", 30.0, 60)], project="hi", since=30)],
            pol=pol, use={"lo": 20.0, "hi": 0.0}, cuse={"lo": 20.0, "hi": 0.0}, gangs=gangs1,
        )
        self.assertEqual((out1["b1"][0], out1["b2"][0], out1["m1"][0], out1["m2"][0]), (0.0, 0.0, 60.0, 60.0))
        # 当成组方本身份额更优时，整组在 t=0 一起启动
        out2, _ = self.run_(
            cards2, [],
            [self.q("q1", [self.job("m1", 30.0, 60, gang="g1", gn=2)], project="lo", since=60),
             self.q("q2", [self.job("m2", 30.0, 60, gang="g1", gn=2)], project="lo", since=60),
             self.q("qb1", [self.job("b1", 30.0, 60)], project="hi", since=60),
             self.q("qb2", [self.job("b2", 30.0, 60)], project="hi", since=30)],
            pol=pol, use={"lo": 0.0, "hi": 80.0}, cuse={"lo": 0.0, "hi": 80.0}, gangs=gangs1,
        )
        self.assertEqual((out2["m1"][0], out2["m2"][0], out2["b1"][0], out2["b2"][0]), (0.0, 0.0, 60.0, 60.0))

    def test_unknown_duration_not_zero(self):
        # 时长不明的 a1 排上后不知道何时结束：同队列的 a2 与要等它腾显存的 b1 都排不上、写明原因（以前按 0 分钟算，几个都挤在同一刻）；
        # 放得下的 c1 照排
        out, stuck = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", 28.0, None), self.job("a2", 28.0, None)]),
                                                         self.q("b", [self.job("b1", 28.0, 10)]), self.q("c", [self.job("c1", 4.0, 10)])])
        self.assertEqual(out["a1"][:2], (0.0, None))
        self.assertEqual(out["c1"][:2], (0.0, 10.0))
        self.assertNotIn("b1", out)
        self.assertEqual(stuck, {"a": "前面的 a1 不知道要跑多久（没估时也没有同类历史）", "b": "等 a1 腾出资源，它不知道要跑多久"})

    def test_external_future_charge_only_if_source_contends(self):
        pol = dict(self.m.POLICY, pool="a", own={"p": "x", "q": "y"}, fair_exempt_projects=[],
                   fair_scope=dict(pools=["a", "b"], hosts={"a": ["t"], "b": ["u"]}, revision="v1"))
        for contended, first in ((False, "p"), (True, "q")):
            jobs = [self.q(p, [self.job(p, 28, 60)], project=p) for p in ("p", "q")]
            peer = ("p", 1, self.now, self.now + 7200, [], 0, self.now, 0, True, "x", "b", None, "id", contended)
            out, stuck = self.run_([(0, "g", 40000.0)], [], jobs, pol=pol, use={}, cuse={"q": 1}, peer_runs=[peer])
            self.assertFalse(stuck)
            self.assertEqual(out[first][0], 0)
            self.assertEqual(sorted(x[0] for x in out.values()), [0, 60])

    def test_fair_share_and_weight(self):
        # 一张卡一次只放得下一个：a 近期用得多（5 卡·时），先排 b 的两个；a 权重 10 时按 用量÷权重 比，两边交替
        jobs = lambda p: [self.job(p + "1", 28.0, 60), self.job(p + "2", 28.0, 60)]
        qs = lambda: [self.q("a", jobs("a"), since=100), self.q("b", jobs("b"), since=50)]
        out, _ = self.run_([(0, "A", 40000.0)], [], qs(), use={"a": 5.0})
        self.assertEqual([out[n][0] for n in ("b1", "b2", "a1", "a2")], [0.0, 60.0, 120.0, 180.0])
        out, _ = self.run_([(0, "A", 40000.0)], [], qs(), use={"a": 5.0}, pol={"cap": 1800, "hl": 86400, "w": {"a": 10.0}})
        self.assertEqual([out[n][0] for n in ("b1", "a1", "a2", "b2")], [0.0, 60.0, 120.0, 180.0])

    def test_reservation_matches_real_admission(self):
        # 推演里放行的任务按估计值记显存（与真放行的记账一样，另留的 1 GiB 只在放行时看）：40 GiB 的卡上两个 19 GiB 的一起跑；
        # 以前推演多记了 1 GiB，第二个要等第一个跑完，与真放行不一致
        out, _ = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", 19.0, 60)]), self.q("b", [self.job("b1", 19.0, 10)])])
        self.assertEqual((out["a1"][0], out["b1"][0]), (0.0, 0.0))
        out, _ = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", 20.0, 60)]), self.q("b", [self.job("b1", 19.0, 10)])])
        self.assertEqual((out["a1"][0], out["b1"][0]), (0.0, 60.0))

    def test_cpu_frees_later(self):
        # 推演同样记 CPU：配额 4 核、b1 记 3 核还要跑 30 分钟，要 2 核的 a1 等 b1 跑完；cpus=0 的 z1 不记，马上开始
        run = [dict(self.ran("b", "b1", 30, 1000.0), cpu=3.0)]
        out, stuck = self.run_([(0, "A", 40000.0)], run, [self.q("a", [self.job("a1", 1.0, 10, cpus=2)], since=100),
                                                          self.q("z", [self.job("z1", 1.0, 10, cpus=0)])], cpu_room=4.0)
        self.assertEqual((out["a1"][:2], out["a1"][3]), ((30.0, 40.0), [["b", "b1"]]))
        self.assertEqual(out["z1"][:2], (0.0, 10.0))
        out, stuck = self.run_([(0, "A", 40000.0)], run, [self.q("a", [self.job("a1", 1.0, 10, cpus=5, cpu_src="提示值")])], cpu_room=4.0)
        self.assertEqual(stuck["a"], "一直排不上，放不下（要的核数比容器配额还多）")

    def test_usage_and_card_share(self):
        # 用量：跑完的按半衰期衰减（一个半衰期前跑了 1 小时）；在跑的已跑部分衰减、预计还要跑的照记
        h = 3600.0
        u = self.m.usage([("a", 1.0, self.now - 2 * h, self.now - h), ("b", 0.5, self.now - h / 2, self.now + h / 2)], self.now, h)
        self.assertAlmostEqual(u["a"], 0.25 / math.log(2), places=4)
        self.assertAlmostEqual(u["b"], 0.5 * (1 - 0.5 ** 0.5) / math.log(2) + 0.25, places=4)
        cs = self.m.card_share
        self.assertEqual((cs(1, 12.0, None, 48.0, 2), cs(1, 12.0, "gpu", 48.0, 2), cs(1, 0.0, "host", 48.0, 2), cs(0, 0.0, None, 48.0, 2)),
                         (0.25, 1.0, 2.0, 0.0))


class HistIndexTest(MediumTest):
    """用量历史的分组索引（HistIndex，#598）：各组与逐行过滤的结果一样、先后不变；同一份历史只建一次，原地改了认得出。"""

    def setUp(self):
        self.m = load_worker({})

    def hist(self, n=800):
        import random
        rnd = random.Random(7)
        rows = []
        for i in range(n):
            rows.append(usage_row(rnd.choice(["a_x_s%d" % i, "a_y_seed%d" % i, "b-z_s1", "plain", "hold_w"]), rnd.choice(["pa", "pb", None]),
                                  i * 60, i * 60 + 600, root=rnd.choice(["/r/pa", "/r/pb", None]), queue=rnd.choice(["jobs/q.txt", "jobs/o.txt"]),
                                  tag=rnd.choice([None, "t1", "t2"]), rc=rnd.choice(["0", "0", "1", None]), kind=rnd.choice(["queue", "slot"]),
                                  requeued=rnd.random() < 0.1, gpu=rnd.choice([None, "A100", "H100"]), est_min=rnd.choice([None, 10, 30]),
                                  min=rnd.choice([0, 5.0, 12.0])))
        return rows

    def test_groups_match_scan(self):
        M, C = self.m, self.m.common
        hist = self.hist()
        ix = M.hist_index(hist)
        self.assertIs(M.hist_index(hist), ix)                                          # 同一份只建一次
        for h in hist:
            self.assertEqual({k for k, v in ix.by.items() if any(x is h for x in v)}, set(C.hist_keys(h)))   # 索引与查询同一个键构造（hist_keys）
            for kind in ("tag_name", "tag", "name", "queue"):
                k = C.hist_key(h, kind)
                self.assertEqual(k, C.hist_keys(h)[C.HIST_KINDS.index(kind)])
                self.assertEqual(list(ix.rows(k)), [x for x in hist if C.hist_key(x, kind) == k])
        for proj in ("pa", "pb", None):
            ok = [h for h in hist if h.get("min") and M.ran_ok(h) and not h.get("requeued") and C.hist_key(h, "name")[1] == proj]
            for model in (None, "A100"):
                mine, other = ix.split(proj, model)
                self.assertEqual(mine, [h for h in ok if not model or not h.get("gpu") or h["gpu"] == model])
                self.assertEqual(other, [h for h in ok if model and h.get("gpu") and h["gpu"] != model])
                for cls in ("a_x", "a_y", "b-z", "plain"):
                    self.assertEqual(ix.cls(proj, cls, model), [h for h in mine if C.base_name(h["name"]) == cls])
                    self.assertEqual(ix.cls(proj, cls, model, True), [h for h in other if C.base_name(h["name"]) == cls])
                rated, by = ix.tiers(mine)
                self.assertEqual(rated, [h for h in mine if h.get("est_min") and not C.is_hold(h.get("name"))])
                pre = lambda n: (C.GROUP_RE.match(n or "") or [None])[0]   # noqa: E731
                for h in rated:
                    self.assertEqual(by[("tag", h.get("tag"))], [x for x in rated if x.get("tag") == h.get("tag")])
                    self.assertEqual(by[("pre", pre(h["name"]))], [x for x in rated if pre(x.get("name")) == pre(h["name"])])
                    self.assertEqual(by[("q", h.get("root"), h.get("queue"))], [x for x in rated if (x.get("root"), x.get("queue")) == (h.get("root"), h.get("queue"))])
        resets = [{"project": "pa", "tag": "t1", "t": 300 * 60}]
        self.assertEqual([h for k_, v in M.hist_index(hist, resets).by.items() for h in v if k_[0] == "name"],
                         [h for k_, v in M.HistIndex(M.hist_after_reset(hist, resets)).by.items() for h in v if k_[0] == "name"])   # 水印过滤后的另建一份
        hist.append(usage_row("a_x_s9999", "pa", 0, 60, root="/r/pa"))                # 原地追加（测试会这么写）：认得出变了
        self.assertIsNot(M.hist_index(hist), ix)
        self.assertEqual(M.hist_index(hist).rows(C.hist_key(hist[-1], "name"))[-1], hist[-1])


class HistLogTest(UnitBase, MediumTest):
    """用量历史按（inode, 偏移）增量读、索引与份额、依赖完成表只并新行（#612）：结果与整份重读重建的一样，追加一行只解析这一行。"""

    def rows(self, n, host, t_end, seed=0):
        import random
        rnd = random.Random(seed)
        out = []
        for i in range(n):
            t1 = t_end - rnd.uniform(60, 20 * 86400)
            mn = rnd.uniform(5, 90)
            out.append(usage_row("%s_%d_s%d" % (rnd.choice(["a", "b", "c", "d"]), rnd.randrange(6), rnd.randrange(5)), rnd.choice(["pa", "pb", "pc"]),
                                 t1 - mn * 60, t1, root="/r/" + rnd.choice(["pa", "pb", "pc"]), tag=rnd.choice([None, "t1", "t2"]),
                                 rc=rnd.choice(["0", "0", "0", "1"]), cards=rnd.choice([0.0, 1.0, 2.0]), est_min=rnd.choice([None, 30]),
                                 ram_peak=rnd.uniform(1, 9), vram_peak=rnd.uniform(1, 20), gpu=rnd.choice([None, "A100"]), host=host))
        return out

    def fresh(self):
        """不带缓存整份读一遍：增量的结果要与它一样。"""
        return list(self.m.load_hist({}))

    def test_append_parses_only_new_rows(self):
        M, C = self.m, self.m.common
        now = time.time()
        for i, h in enumerate(("h0", "h1", "h2")):
            self.hosts.usage(h, sorted(self.rows(2000, h, now - 3600, i), key=lambda r: r["t1"]))
        cache = {}
        hr = M.load_hist(cache)
        self.assertEqual(len(hr), 6000)
        ix = M.hist_index(hr)
        self.assertIsNone(M.load_hist(cache))                                        # 没变不读
        base, v, uid = hr.base, hr.v, ix.uid
        seen = []
        orig = C._P.scan_jsonl

        def spy(*a, **k):
            r = orig(*a, **k)
            seen.append(len(r[2] or ()))
            return r
        late = usage_row("b_1_s0", "pb", now - 3 * 86400 - 600, now - 3 * 86400, root="/r/pb", cards=1.0, est_min=30, host="h1")   # 结束得比末尾早：插在中间
        with mock.patch.object(C._P, "scan_jsonl", spy), mock.patch.object(M.HistIndex, "__init__", side_effect=AssertionError("不该整份重建")):
            self.hosts.usage("h1", [late])
            self.assertIs(M.load_hist(cache), hr)
            self.assertIs(M.hist_index(hr), ix)
        self.assertEqual(seen, [1])                                                   # 只解析新加的那一行，不随历史总量
        self.assertEqual((hr.base, hr.v, ix.uid), (base, v + 1, uid))
        self.assertEqual([(h["host"], h["name"], h["t1"]) for h in hr], [(h["host"], h["name"], h["t1"]) for h in self.fresh()])
        self.assertEqual(ix.kv.get(C.hist_key(late, "name")), hr.v)
        fresh_ix = M.HistIndex(self.fresh())
        for k, v_ in fresh_ix.by.items():
            self.assertEqual([(h["host"], h["t1"]) for h in ix.rows(k)], [(h["host"], h["t1"]) for h in v_])

    def test_rewrite_rotate_and_partial_line(self):
        M = self.m
        now = time.time()
        self.hosts.usage("h0", self.rows(5, "h0", now))
        f = self.hosts.home / "hosts" / "h0" / "usage.jsonl"
        cache = {}
        hr = M.load_hist(cache)
        b0 = hr.base
        with open(f, "a") as fh:                                                      # 写到一半的行：不读、偏移不越过它
            fh.write(json.dumps(usage_row("x_s1", "pa", now - 60, now - 30))[:40])
        self.assertIsNone(M.load_hist(cache) and None)
        self.assertEqual(len(hr), 5)
        with open(f, "a") as fh:
            fh.write(json.dumps(usage_row("x_s1", "pa", now - 60, now - 30))[40:] + "\n")
        M.load_hist(cache)
        self.assertEqual((len(hr), hr.base), (6, b0))
        rows = [json.loads(x) for x in f.read_text().splitlines()][:3]                # 原地改写（同一 inode）：已读部分变了，整份重读
        f.write_text("".join(json.dumps(dict(r, name="z_s9")) + "\n" for r in rows) + json.dumps(usage_row("y_s2", "pa", now - 9, now - 1)) * 3 + "\n")
        M.load_hist(cache)
        self.assertEqual((len(hr), hr.base), (3, b0 + 1))
        self.assertEqual({h["name"] for h in hr}, {"z_s9"})
        tmp = f.with_name("usage.tmp")                                                # 整理后换文件（新 inode）
        tmp.write_text(json.dumps(usage_row("w_s1", "pc", now - 9, now - 1)) + "\n")
        os.replace(tmp, f)
        M.load_hist(cache)
        self.assertEqual(([h["name"] for h in hr], hr.base), (["w_s1"], b0 + 2))

    def test_worker_incremental_matches_full(self):
        """份额（DecayAcc）、依赖完成表与估计/时长：一行一行追加之后与新起一个 worker（整份读）的一样；别的项目的新行不让本机的估时缓存失效。"""
        now = time.time()
        self.hosts.usage("h0", sorted(self.rows(400, "h0", now - 600, 1), key=lambda r: r["t1"]))
        qs = self.hosts.queues({"q": ["a_1_s0|true   # est_min=30", "b_2_s1|true   # tag=t1 vram=3"]}, "pa")
        w = self.w
        w.reload_hist()
        pol = {"hl": 12 * 3600, "cap": 0, "w": {}}
        w.queue_durs(qs)
        k0 = w.durs_key
        self.hosts.usage("h0", [usage_row("c_0_s1", "pc", now - 900, now - 300, root="/r/pc", cards=1.0, est_min=30, host="h0")])   # 别的项目（新主机的文件头一次出现才整份重排）
        w.reload_hist()
        w.queue_durs(qs)
        self.assertEqual(w.durs_key, k0)                                              # 不重算、推演不因它重推
        for i, r in enumerate(self.rows(30, "h0", now - 60, 7)):
            self.hosts.usage("h0", [dict(r, t1=now - 100 + i, t0=now - 2000 + i)])
            w.reload_hist()
            w.share(now, pol)
            w.dep_state(qs, now)
            w.queue_durs(qs)
        self.hosts.usage("h0", [usage_row("a_1_s3", "pa", now - 1800, now - 50, root=str(qs[0]["root"]), queue="jobs/q.txt", est_min=30, rc="0", ram_peak=2.0)])
        w.reload_hist()
        w.queue_durs(qs)
        self.assertNotEqual(w.durs_key, k0)                                           # 同类有新行：重算
        x = self.hosts.worker("t2")
        self.assertEqual(w.hist_last(), x.hist_last())
        a, b = w.share(now, pol), x.share(now, pol)
        self.assertEqual(sorted(a), sorted(b))
        for p in a:
            self.assertAlmostEqual(a[p], b[p], places=9)
        x.queue_durs(qs)
        self.assertEqual((w.durs, w.qest), (x.durs, x.qest))

    def test_running_job_deps_in_durs_key(self):
        """在跑的单元申请不在任何清单里：它同类的新行也要让缓存键变（推演重推，run_end 跟着变）。"""
        now = time.time()
        self.hosts.usage("h0", sorted(self.rows(50, "h0", now - 600, 2), key=lambda r: r["t1"]))
        w = self.w
        w.reload_hist()
        w.running["s1"] = {"key": "s1", "kind": "slot", "name": "u_1_s9", "project": "pz", "t0": now - 600, "gpus": [], "use": {}, "est_min": 30, "tag": None}
        w.queue_durs([])
        k0 = w.durs_key
        self.hosts.usage("h0", [usage_row("u_1_s3", "pz", now - 3000, now - 60, est_min=30, rc="0")])
        w.reload_hist()
        w.queue_durs([])
        self.assertNotEqual(w.durs_key, k0)

    def test_waiting_unit_request_replans(self):
        """单元申请随同类历史更新预计时长，满一分钟后刷新。"""
        now = time.time()
        self.hosts.usage("h0", [usage_row("u_s1", "p", now - 1200, now - 600, est_min=10, rc="0")])
        w = self.w
        w.reload_hist()
        r = self.req(name="u_s2", est_min=10)
        w.forecast([], [r], {}, now, self.m.POLICY)
        k0 = w.plan_key
        self.hosts.usage("h0", [usage_row("u_s3", "p", now - 4500, now - 300, est_min=10, rc="0")])
        w.reload_hist()
        r = self.req(name="u_s2", est_min=10)
        w.forecast([], [r], {}, now + 1, self.m.POLICY)
        self.assertEqual(w.plan_key, k0)
        self.assertEqual(w.forecast_diag["reason"], "soft_throttled")
        w.forecast([], [r], {}, now + 61, self.m.POLICY)
        self.assertNotEqual(w.plan_key, k0)

    def test_decay_acc_window(self):
        """30 天窗口：worker 一直开着，累计进去的行滑出窗口后不再计（与整份重算时的过滤一样）。"""
        import random
        M = self.m
        rnd = random.Random(5)
        hl, now, win = 720 * 3600.0, 1.7e9, 30 * 86400
        rows = []
        for _ in range(200):
            b = now - rnd.uniform(-200, 35 * 86400)
            rows.append((rnd.choice(["pa", "pb", "pc", "pd"]), rnd.choice([1, 2]), b - rnd.uniform(60, 86400), b))
        acc = M.DecayAcc(hl, now, win)
        for r in rows:
            acc.add(*r, now)
        for t in (now, now + 2 * 86400, now + 20 * 86400, now + 40 * 86400):
            want, got = M.usage([r for r in rows if r[3] > t - win], t, hl), acc.value(t)
            self.assertEqual(sorted(want), sorted(got))
            for p in want:
                self.assertAlmostEqual(got[p], want[p], delta=1e-7 * max(1.0, want[p]))

    def test_decay_acc_matches_usage(self):
        import random
        M = self.m
        rnd = random.Random(3)
        hl, now = 3600.0, 1.7e9
        rows = []
        for _ in range(300):
            b = now - rnd.uniform(-300, 20 * 86400)
            rows.append((rnd.choice(["pa", "pb", "pc"]), rnd.choice([0.5, 1, 2]), b - rnd.uniform(-60, 7200), b))
        acc = M.DecayAcc(hl, now - 30 * 86400)
        for r in rows:
            acc.add(*r, now)
        for t in (now, now + 3600, now + 60 * hl):                                    # 最后一个挪过参考时刻
            want, got = M.usage(rows, t, hl), acc.value(t)
            self.assertEqual(sorted(want), sorted(got))
            for p in want:
                self.assertAlmostEqual(got[p], want[p], delta=1e-9 * max(1.0, want[p]))


class DurationTest(SmallTest):
    """任务要跑多久（duration）：同类的 实际/估时、借来的比值（同 tag › 同前缀 › 同一清单 › 本项目，中位数）、清单估时；各主机的历史一起看；写进状态给看板。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.m = worker_module(self.d)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def rec(name, mins, est=None, **kw):
        return dict({"name": name, "project": "bp", "rc": "0", "min": mins, "est_min": est, "ram_peak": 1.0, "t1": 1794412800}, **kw)

    def dur(self, hist, name, est=None, **kw):
        return self.m.duration(hist, {"name": name, "project": "bp", "est_min": est}, **kw)

    def test_rules(self):
        # 构造历史估时与实际耗时：bert 估 160 实际约 125，vit 估 400 实际约 245，两个探针估 20、5 实际 1 分钟
        hist = [self.rec("p1_sst2_bert_clean_s42", 122.0, 160), self.rec("p1_sst2_bert_clean_s43", 127.0, 160),
                self.rec("p1_cifar_vit_clean_s42", 247.0, 400), self.rec("p1_cifar_vit_clean_s43", 241.0, 400),
                self.rec("p1_probe_abpc_b128", 0.8, 20), self.rec("p1_probe_abpc_b128_full", 1.0, 5)]
        d = self.dur(hist, "p1_sst2_bert_clean_s44", 160)
        self.assertAlmostEqual(d["min"], 124.5, delta=0.1)                     # 同类 实际/估时 中位数，不被探针与 vit 拉低
        self.assertIn("同类近 2 次 实际/估时", d["src"])
        self.assertEqual((d["cls"], d["same"]), ("p1_sst2_bert_clean", True))                  # same：同类历史给的（读写拥塞嫌疑只认它）
        d = self.dur(hist, "p1_cifar_vit_wu_s42", 420)                         # 新类型：借同前缀 p1_ 的比值，取中位数（#113）；两个探针估时偏了 5 倍以上，不借（#134）
        self.assertFalse(d["same"])
        self.assertEqual((d["k"], d["src"]), (0.69, "同前缀 p1_ 近 4 个 实际/估时 ×0.69"))
        self.assertEqual(self.m.duration(hist, {"name": "p1_sst2_bert_clean_s44", "project": "a1", "est_min": 30})["src"], "清单估时")   # 别的项目的记录不看
        self.assertIsNone(self.dur(hist, "p1_new"))                            # 没估时、没同类
        hist.append(self.rec("p1_hold_s42", 30.0, 900))
        self.assertEqual(self.dur(hist, "p1_hold_s43", 900), {"min": 900, "admit_min": 900, "src": "清单估时", "k": None, "cls": "p1_hold", "same": False,
                                                              "cut": 1080.0, "cut_src": "900 × 余量 1.2"})   # 占位任务：不看同类、不折算
        self.assertIsNone(self.dur(hist, "p1_hold_s43"))
        self.assertEqual(self.dur(hist, "p1_cifar_vit_clean_s44")["min"], 244.0)   # 没写估时：同类实际用时中位数

    def test_fallback_tiers(self):
        # #113：没有同名历史时依次借 同 tag › 同名字前缀 › 同一清单 › 本项目 的 实际/估时（各取中位数、至少 2 条），不被要跑几小时的长任务主导
        R = "/data/bp"
        hist = [self.rec("exp_m1_s1", 10.0, 25, tag="proj-b", root=R, queue="q1"), self.rec("exp_m2_s1", 12.5, 25, tag="proj-b", root=R, queue="q1"),
                self.rec("exp_m3_s1", 15.0, 25, tag="proj-b", root=R, queue="q1"),                          # 同 tag：0.4、0.5、0.6
                self.rec("exp_n1_s1", 20.0, 25, root=R, queue="q2"), self.rec("exp_n2_s1", 22.5, 25, root=R, queue="q2"),   # 同前缀 exp_ 另两条：0.8、0.9
                self.rec("z_a1", 30.0, 25, root=R, queue="q2"), self.rec("z_a2", 35.0, 25, root=R, queue="q2"),           # 同清单 q2 另两条：1.2、1.4
                self.rec("big_s1", 900.0, 300, root=R, queue="q3"), self.rec("big_s2", 900.0, 300, root=R, queue="q3"),   # 长训练：×3
                self.rec("solo_a1", 50.0, 25, tag="solo", root=R, queue="q3")]                                          # 同 tag 只有 1 条：×2
        dur = lambda name, **kw: self.m.duration(hist, dict({"name": name, "project": "bp", "est_min": 25}, **kw))   # noqa: E731
        d = dur("exp_m4_s1", tag="proj-b", root=R, queue="q1")
        self.assertEqual((d["min"], d["src"], d["k"], d["same"]), (12.5, "同 tag proj-b 近 3 个 实际/估时 ×0.50", 0.5, False))
        d = dur("exp_k1_s1", root=R, queue="q9")
        self.assertEqual((d["min"], d["src"]), (15.0, "同前缀 exp_ 近 5 个 实际/估时 ×0.60"))
        d = dur("y_k1", root=R, queue="q2")
        self.assertEqual((round(d["min"], 6), d["src"]), (26.25, "同一清单近 4 个 实际/估时 ×1.05"))
        d = dur("y_k1", tag="solo", root=R, queue="q9")                     # 同 tag 只有 1 条不够，前缀、清单都没有：本项目的中位数，不按时长加权（加权是 ×2.0）
        self.assertEqual((round(d["min"], 6), d["src"]), (25 * 1.05, "本项目近 10 个 实际/估时 ×1.05"))
        self.assertEqual(dur("exp_m4_s1", tag="proj-b", root=R, queue="q1", est_min=None), dict(min=None, cut=None, admit_min=15))
        self.assertEqual(self.m.duration(hist, {"name": "exp_m4_s1", "project": "a1", "est_min": 25, "tag": "proj-b"})["src"], "清单估时")   # 别的项目的不借
        # #139：实际/估时 不在 [1/3, 3] 的，几个不同的同类都这么偏（一贯偏差）时照借；只有一个同类偏（#134 一次写错）不借
        lo = [self.rec("p_%d" % i, 1.0, 30, tag="probe") for i in range(3)]   # 三个不同的探针都 ×1/30
        self.assertEqual(self.m.duration(lo, {"name": "q_1", "project": "bp", "est_min": 30, "tag": "probe"})["src"], "同 tag probe 近 3 个 实际/估时 ×0.03")
        one = [self.rec("p_s%d" % i, 1.0, 30, tag="probe") for i in range(3)]   # 同一类（p）跑了三次
        self.assertEqual(self.m.duration(one, {"name": "q_1", "project": "bp", "est_min": 30, "tag": "probe"})["src"], "清单估时")
        one.append(self.rec("r_1", 10.0, 30, tag="probe"))                     # 边界 1/3 本身算可信，只有它一条：不够 2 条
        self.assertEqual(self.m.duration(one, {"name": "q_1", "project": "bp", "est_min": 30, "tag": "probe"})["src"], "清单估时")
        one.append(self.rec("r_2", 90.0, 30, tag="probe"))                     # 另一端 ×3 也算
        self.assertEqual(self.m.duration(one, {"name": "q_1", "project": "bp", "est_min": 30, "tag": "probe"})["k"], round((1 / 3 + 3) / 2, 3))

    def test_wrong_est_does_not_inflate(self):
        # #134：同类早先误写 est_min=3、实际 28–53 分钟（×11）；之后改成 35 并换了新 tag：以前按 ×11.33 估成 397 分钟（约定归还前一直不放）
        hist = [self.rec("exp_x_s1", 28.0, 3, tag="old"), self.rec("exp_x_s2", 34.0, 3, tag="old"), self.rec("exp_x_s3", 53.0, 3, tag="old")]
        d = self.dur(hist, "exp_x_s0", 35)
        self.assertEqual((d["min"], d["src"], d["k"], d["same"]),
                         (34.0, "同类近 3 次实际用时（当时估时与实际差 ×11.3，不按比值折算）", round(34 / 35, 3), True))
        self.assertAlmostEqual(self.dur(hist, "exp_x_s0", 3)["min"], 34.0)           # 估时没改（还是 3）：同估时的比值，照旧 = 实际
        hist.append(self.rec("exp_x_s4", 42.0, 35, tag="new"))                       # 按新估时跑完一次：以估时相同的为准
        d = self.dur(hist, "exp_x_s0", 35)
        self.assertEqual((round(d["min"], 6), d["src"]), (42.0, "同类近 1 次 实际/估时 ×1.20"))
        # 估时改了、但旧的比值可信（任务确实变大，估时跟着改）：照旧按比值折算改过的估时
        grow = [self.rec("g_s1", 50.0, 40), self.rec("g_s2", 60.0, 40)]
        self.assertEqual(self.dur(grow, "g_s3", 80)["src"], "同类近 2 次 实际/估时 ×1.38")
        # 写错的那几条也不借给同前缀、同 tag 的别的名字（以前同前缀 exp_ ×3.00 → 105 分钟）
        d = self.dur(hist[:3], "exp_y_s0", 35)
        self.assertEqual((d["min"], d["src"]), (35, "清单估时"))
        d = self.m.duration(hist[:3] + [self.rec("exp_z_s1", 20.0, 25), self.rec("exp_z_s2", 30.0, 25)], {"name": "exp_y_s0", "project": "bp", "est_min": 35, "tag": "old"})
        self.assertEqual(d["src"], "同前缀 exp_ 近 2 个 实际/估时 ×1.00")         # 同 tag 只有写错的：跳到同前缀里可信的

    def test_list_rows_pass_tag_and_list(self):
        # #113：清单任务经 Worker.dur_k 算时长，要把清单行的 tag 与所在清单传进 duration；别的主机的同 tag 记录一样借（多主机）
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["exp_m4_s1|true   # tag=proj-b est_min=25", "y_k1|true   # est_min=25"]})
            root = qs[0]["root"]
            h.usage("29", [self.rec("exp_m1_s1", 10.0, 25, tag="proj-b"), self.rec("exp_m2_s1", 15.0, 25, tag="proj-b"),
                           self.rec("big_s1", 600.0, 200, root=root, queue="jobs/q.txt"), self.rec("big_s2", 600.0, 200, root=root, queue="jobs/q.txt")])
            w = h.worker("t")
            w.queue_durs(qs)
            self.assertEqual((w.durs["bp"]["exp_m4_s1"]["min"], w.durs["bp"]["exp_m4_s1"]["src"]), (12.5, "同 tag proj-b 近 2 个 实际/估时 ×0.50"))
            self.assertEqual(w.durs["bp"]["y_k1"]["src"], "同一清单近 2 个 实际/估时 ×3.00")
            self.assertEqual(w.req_dur({"key": "bp", "kind": "queue", "name": "exp_m4_s1"}), 12.5)    # 截止前的准入取的同一份
            j = {"name": "exp_m4_s1", "project": "bp", "est_min": 25.0, "tag": "proj-b", "q": qs[0], "kind": "queue", "t0": h.now(), "gpus": []}
            self.assertEqual(w.req_dur(j, 1), 12.5)                                                  # 运行中任务（run_end 传 k）：清单从 j["q"] 取
        finally:
            h.close()

    def test_wrong_est_across_hosts_and_deadline_why(self):
        # #134 多主机：写错估时的那几条记在别的主机（29），借来的主机（t）上改对估时的行按同类实际用时估；约定归还前跑不完的原因写明依据
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["exp_x_s0|true   # tag=new est_min=35", "exp_y_s0|true   # tag=new est_min=35"]})
            h.usage("29", [self.rec("exp_x_s1", 28.0, 3, tag="old"), self.rec("exp_x_s2", 34.0, 3, tag="old"), self.rec("exp_x_s3", 53.0, 3, tag="old")])
            w = h.worker("t")
            w.queue_durs(qs)
            self.assertEqual((w.durs["bp"]["exp_x_s0"]["min"], w.durs["bp"]["exp_y_s0"]["src"]), (34.0, "清单估时"))
            w.ovr = [{"kind": "deadline", "target": "borrow", "at": time.time() + 30 * 60}]
            r = {"key": "bp", "kind": "queue", "name": "exp_x_s0", "project": "bp"}
            why = w.override_hit(r)[1]
            # 截止按同类近 3 次里最长的 53 分钟（中间值 34 × 1.2 = 41 盖不住，#139）
            self.assertTrue(why.endswith("前跑不完（估 53 分钟 = 同类近 3 次里最长的（中间值 34）；同类近 3 次实际用时（当时估时与实际差 ×11.3，不按比值折算））"), why)
            w.ovr[0]["at"] = time.time() + 55 * 60
            self.assertIsNone(w.override_hit(r))                                 # 以前估 397 × 1.2 分钟，一直挡着
        finally:
            h.close()

    def test_filters(self):
        hist = [self.rec("x_s1", 100.0, 100, conc=1.0), self.rec("x_s2", 50.0, 100, gpu="V100"),   # 别的型号不认
                self.rec("x_s3", 200.0, 100, with_gpu=["y_s1"]),                                   # 未记录 conc：有带 conc 的记录时优先不用
                self.rec("x_s4", 10.0, 100, requeued=True), self.rec("x_s5", 30.0, 100, rc="143")]   # 停下重排、失败的不算
        d = self.dur(hist, "x_s9", 100, model="NVIDIA RTX A6000")
        self.assertEqual((d["min"], d["src"]), (100.0, "同类近 1 次 实际/估时 ×1.00"))

    def test_by_concurrency(self):
        # #67：同类挤着跑与单跑差得多时，按预计的同卡并行数挑记录：k=1 取单跑的，k=6 取并行约 6 条的；缺 conc 不再按 with_gpu 回退
        hist = [self.rec("v_s1", 20.0, 30, conc=1.0), self.rec("v_s2", 21.0, 30, conc=1.0),
                self.rec("v_s3", 60.0, 30, conc=6.0), self.rec("v_s4", 64.0, 30, conc=5.4), self.rec("v_s5", 90.0, 30, with_gpu=["w_s1"])]
        self.assertAlmostEqual(self.dur(hist, "v_s9", 30)["min"], 20.5)
        for bad in (self.rec("v_s0", 20.0, 30, with_gpu=[]), self.rec("v_s0", 20.0, 30, with_gpu=["GPU 保活"]),
                    self.rec("v_s0", 20.0, 30, conc=0), self.rec("v_s0", 20.0, 30, conc=True)):
            self.assertIsNone(self.m.rec_conc(bad))
        d = self.dur(hist, "v_s9", 30, k=6)
        self.assertEqual((round(d["min"], 6), d["src"]), (62.0, "同类近 2 次（同卡并行约 5.7 条） 实际/估时 ×2.07"))
        self.assertEqual(self.dur(hist, "v_s9", k=6)["src"], "同类近 2 次（同卡并行约 5.7 条）实际用时")
        old = [self.rec("v_s5", 90.0, 30, with_gpu=["w_s1"]), self.rec("v_s6", 80.0, 30, with_gpu=[])]   # 都未记 conc：取最新的几条
        self.assertEqual(self.dur(old, "v_s9", k=3)["min"], 85.0)
        # 项目比值同样按并行数挑：新类在挤着跑的项目里，按挤着跑的比值折算
        d = self.dur(hist + [self.rec("u_s1", 10.0, 30, conc=1.0), self.rec("u_s2", 10.0, 30, conc=1.0)], "new_s1", 90, k=6)
        self.assertEqual(d["k"], round((60 + 64) / 60, 3))

    def test_running_siblings_by_progress(self):
        # #67：新类（sm_vit）没有跑完的同类，清单写 90 分钟；在跑的同类按日志进度估约 300 分钟：排队的按它估，不按清单估时，也不按项目比值
        hist = [self.rec("u_s1", 10.0, 30), self.rec("u_s2", 10.0, 30)]
        d = self.dur(hist, "vit_s43", 90, run=[300, 310])
        self.assertEqual((d["min"], d["src"], d["same"]), (305.0, "同类在跑的 2 个按进度估", False))
        hist.append(self.rec("vit_s41", 280.0, 90))                     # 同类有跑完的：回到同类历史
        self.assertIn("同类近 1 次", self.dur(hist, "vit_s43", 90, run=[300])["src"])
        w = self.m.Worker("t")                                                # Worker：在跑的同类按 eta.json（开跑后写的）算总长，排队的同类按它，在跑的自己不算
        now = time.time()
        w.running = {"a": {"key": "a", "name": "vit_s42", "project": "bp", "t0": now - 9000, "gpus": ["G"]},
                     "b": {"key": "b", "name": "hold_x", "project": "bp", "t0": now - 60, "gpus": []}}
        w.eta, w.eta_prog, w.eta_t = {"bp|vit_s42": now + 9000, "bp|hold_x": now + 60}, {"bp|vit_s42", "bp|hold_x"}, now - 30
        self.assertEqual(w.run_tot(), {("bp", "vit"): [("vit_s42", 300)]})
        root = self.d / "bp"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("vit_s42|true   # est_min=90\nvit_s44|true   # est_min=90\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})
        w.queue_durs([q])
        self.assertEqual(w.durs["k"]["vit_s44"]["src"], "同类在跑的 1 个按进度估")
        self.assertEqual(w.durs["k"]["vit_s44"]["min"], 300)
        self.assertEqual(w.durs["k"]["vit_s42"]["src"], "清单估时")      # 在跑的自己：不拿自己的进度估自己

    def test_eta_prog_filters_run_tot_and_fit(self):
        # #149：eta.json 的 prog 标记真正按进度外推的任务；无进度在跑任务不进 run_tot（落回借比值/清单估时），但 jobs 仍给 run_end 用
        w = self.m.Worker("t")
        now = time.time()
        w.hist = [self.rec("u_s1", 20.0, 10), self.rec("u_s2", 20.0, 10)]          # 本项目比值 ×2.00
        w.running = {"a": {"key": "a", "name": "vit_s42", "project": "bp", "t0": now - 600, "est_min": 90, "gpus": ["G"]}}
        root = self.d / "bp2"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("vit_s42|true   # est_min=90\nvit_s44|true   # est_min=90\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})

        # 看板写了 jobs 但 prog 为空（在跑的还没出进度）：不进 run_tot，排队同类落回本项目借比值（180），run_end 仍用 jobs
        Path(w.p.eta).parent.mkdir(parents=True, exist_ok=True)
        Path(w.p.eta).write_text(json.dumps({"t": now - 10, "jobs": {"bp|vit_s42": now + 4800}, "prog": []}))
        w.load_eta()
        self.assertEqual(w.eta_prog, set())
        self.assertEqual(w.run_tot(), {})
        self.assertAlmostEqual(w.run_end(w.running["a"], now), now + 4800, delta=1)
        w.queue_durs([q])
        self.assertEqual((w.durs["k"]["vit_s44"]["min"], w.durs["k"]["vit_s44"]["src"]), (180.0, "本项目近 2 个 实际/估时 ×2.00"))

        # fit 同口径：prog 为空时不进 runs，有 prog 时才算按进度估
        fh = object.__new__(self.m.FitHost)
        fh.st = {"running": [{"name": "vit_s42", "project": "bp", "t0": now - 600, "use": {"sus_s": 120.0}}]}
        fh.eta = {"t": now - 10, "jobs": {"bp|vit_s42": now + 17400}, "prog": []}
        self.assertEqual(fh.runs({"project": "bp", "name": "vit_s44"}), [])
        fh.eta["prog"] = ["bp|vit_s42"]
        self.assertEqual(fh.runs({"project": "bp", "name": "vit_s44"}), [298])     # (18000 - 120) / 60 = 298

        # 看板把任务放进 prog 后：run_tot 采纳，排队同类走“按进度估”
        Path(w.p.eta).write_text(json.dumps({"t": now - 5, "jobs": {"bp|vit_s42": now + 17400}, "prog": ["bp|vit_s42"]}))
        w.eta_m = None
        w.load_eta()
        self.assertEqual(w.run_tot(), {("bp", "vit"): [("vit_s42", 300)]})
        w.queue_durs([q])
        self.assertEqual((w.durs["k"]["vit_s44"]["min"], w.durs["k"]["vit_s44"]["src"]), (300.0, "同类在跑的 1 个按进度估"))

        # 不含 prog 字段的旧 eta.json：不留旧版兼容回退，视作无按进度外推（落回借比值/清单估时，避免估时回声）
        Path(w.p.eta).write_text(json.dumps({"t": now - 2, "jobs": {"bp|vit_s42": now + 17400}}))
        w.eta_m = None
        w.load_eta()
        self.assertEqual(w.eta_prog, set())
        self.assertEqual(w.run_tot(), {})
        fh.eta = {"t": now - 2, "jobs": {"bp|vit_s42": now + 17400}}
        self.assertEqual(fh.runs({"project": "bp", "name": "vit_s44"}), [])

    def test_concurrency_by_ratio(self):
        # #138：以前容差是“最接近的差 + 1”，单跑（conc 1）与两条挤一张卡（conc 2）落在一档，k=1、2、4 都给 120；按比例的差 |c − k| / k 分开
        hist = [self.rec("a_s%d" % i, 60.0, 60, conc=1.0) for i in range(3)] + [self.rec("a_s%d" % (i + 3), 120.0, 60, conc=2.0) for i in range(3)]
        self.assertEqual([self.dur(hist, "a_s9", 60, k=k)["min"] for k in (1, 2, 4)], [60.0, 120.0, 120.0])
        self.assertEqual(self.dur(hist + [self.rec("a_s7", 70.0, 60, conc=1.2)], "a_s9", 60)["min"], 60.0)   # 按时间加权的 1.2 仍算单跑那一档
        # 只有 1 条对得上：同类用它（不被更多挤着跑的淹掉）；借比值的各档至少 2 条，放宽到第 2 近的
        one = [self.rec("a_s1", 60.0, 60, conc=1.0)] + [self.rec("a_s%d" % i, 120.0, 60, conc=2.0) for i in range(2, 6)]
        self.assertEqual(self.dur(one, "a_s9", 60)["min"], 60.0)
        self.assertEqual(self.dur(one, "b_s9", 60)["src"], "本项目近 5 个 实际/估时 ×2.00")
        self.assertEqual(self.m.near(one, 1, 5, 2), one)

    def test_consistent_bias_borrowed(self):
        # #139：本项目 20 条不同类的任务都是估 30、实际 120（×4）：新名字以前按清单估时 30（绝对区间 [1/3, 3] 把一贯的偏差当写错）；×2.67 时反倒给 80
        hist = [self.rec("c%d_x" % i, 120.0, 30) for i in range(20)]
        d = self.dur(hist, "new_x", 30)
        self.assertEqual((d["min"], d["src"], d["cut"]), (120.0, "本项目近 20 个 实际/估时 ×4.00", 144.0))
        # 夹着一个离群的（×40，写错）：离中位数 3 倍以上，不借
        d = self.dur(hist[:5] + [self.rec("w_x", 1200.0, 30)], "new_x", 30)
        self.assertEqual(d["src"], "本项目近 5 个 实际/估时 ×4.00")

    def test_scale_jump_across_ratio_tiers(self):
        for name, fields in (("full", {"tag": "batch"}), ("trial_full", {}), ("full", {"root": "/demo", "queue": "list"})):
            with self.subTest(name=name, fields=fields):
                req = dict(name=name, project="demo", est_min=260, **fields)
                rows = [self.rec(n, 50, 20, project="demo", gpu="A", conc=4, **fields) for n in ("trial_x", "trial_y")]
                for model, cut in (("A", 312), ("B", 390)):
                    d = self.m.duration(rows, req, model)
                    self.assertEqual((d["min"], d["cut"], self.m.dur_c_ref(d)), (260, cut, 1))

    def test_formal_samples_win_before_concurrency_and_borrow_checks(self):
        req = dict(project="demo", name="full", tag="batch", est_min=260)
        short = [self.rec(f"trial{i}", 92, 15, project="demo", tag="batch", conc=1) for i in range(5)]
        normal = [self.rec(n, 250, 260, project="demo", tag="batch", conc=2) for n in ("first", "second")]
        for rows in (normal[:1], normal, [dict(h, min=520) for h in normal]):
            with self.subTest(n=len(rows), minutes=rows[0]["min"]):
                d = self.m.duration(rows + short, req)
                self.assertAlmostEqual(d["min"], rows[0]["min"])
                self.assertEqual(self.m.dur_c_ref(d), 2)
        # 细档全是短样本，仍可向下找到可比的项目历史。
        coarse = [dict(h, tag="other", min=390) for h in normal]
        self.assertEqual(self.m.duration(coarse + short, req)["min"], 390)

    def test_extreme_ratios_bounded_after_evidence_checks(self):
        rows = [self.rec(n, 600, 60, gpu="A") for n in ("first", "second")]
        self.assertEqual(self.dur(rows[:1] * 2, "full", 60)["src"], "清单估时")
        for name, model, expected in (("full", "A", (5, 300, 360)), ("full", "B", (5, 300, 450)),
                                      ("first", "B", (5, 300, 450)), ("first", "A", (10, 600, 720))):
            with self.subTest(name=name, model=model):
                d = self.dur(rows, name, 60, model=model)
                self.assertEqual((d["k"], d["min"], d["cut"]), expected)
        # 同型号同估时保留最长实测，改估时或换卡型才限制折算倍率。
        mixed = [self.rec(f"full_s{i}", m, 60, gpu="A") for i, m in enumerate((60, 90, 600))]
        d = self.dur(mixed, "full", 60, model="A")
        self.assertEqual((d["min"], d["cut"], d["hist_max"]), (90, 600, 600))
        self.assertNotIn("倍率封顶", d["cut_src"])
        changed = self.dur(mixed, "full", 80, model="A")
        self.assertEqual((changed["min"], changed["cut"], changed["hist_max"]), (120, 400, 400))
        self.assertIn("倍率封顶", changed["cut_src"])
        scaled = self.m.sched.same_dur(mixed, {"name": "full"}, 60, 1, scale=2)
        self.assertEqual((scaled["min"], scaled["cut"]), (180, 600))

    def test_scale_boundary_and_same_class_trials(self):
        # 恰好 120 分钟、3 倍时也保护。实测达到目标估时后保留真实的 3 倍低估。
        trials = [self.rec(f"trial_s{i}", 100, 40, tag="batch") for i in range(2)]
        req = dict(name="trial_s3", tag="batch", project=trials[0]["project"], est_min=120)
        d = self.m.duration(trials, req)
        self.assertEqual((d["min"], d["cut"]), (120, 144))
        d = self.m.duration([dict(h, min=120) for h in trials], req)
        self.assertEqual((d["min"], d["cut"]), (360, 432))
        d = self.m.duration([self.rec("trial_s7", 240, 120, conc=2)] + [dict(h, conc=1) for h in trials], req)
        self.assertEqual((d["min"], d["cut"], d["c_ref"]), (240, 288, 2))

    def test_other_model_ratio(self):
        # #139：同类在 A 型号上 5 次都 200 分钟（估 60），在 B 型号上以前按清单估时 60（4 小时的约定截止前照放）。
        # 借别的型号上同类的 实际/估时（速度不同，只借比值），截止按 × 1.5；同型号别的名字的比值排在它后面
        hist = [self.rec("b_s%d" % i, 200.0, 60, gpu="A") for i in range(5)] + [self.rec("u_%d" % i, 30.0, 30, gpu="B") for i in range(3)]
        d = self.dur(hist, "b_s9", 60, model="B")
        self.assertEqual((round(d["min"], 6), d["src"], d["same"]), (200.0, "别的型号 A 上同类近 5 次 实际/估时 ×3.33", False))
        self.assertEqual((round(d["cut"], 6), d["cut_src"]), (300.0, "200 × 余量 1.5"))
        self.assertEqual(self.dur(hist, "b_s9", model="B"), dict(min=None, cut=None, admit_min=200))  # 跨卡型只保留准入依据
        self.assertEqual(self.dur(hist, "z_1", 60, model="B")["src"], "本项目近 3 个 实际/估时 ×1.00")   # 别的名字：同型号的比值优先
        two = hist[:5] + [self.rec("c_s%d" % i, 200.0, 60, gpu="A") for i in range(3)]   # 别的名字、同型号没有：借别的型号的（偏 3 倍以上，要两个同类都这么偏）
        d = self.dur(two, "z_1", 60, model="B")
        self.assertEqual((round(d["min"], 6), d["src"], round(d["cut"], 6)), (200.0, "别的型号 A 上本项目近 8 个 实际/估时 ×3.33", 300.0))
        self.assertEqual(self.dur(hist[:5], "z_1", 60, model="B")["src"], "清单估时")
        self.assertEqual(self.dur(hist, "b_s9", 60, model="A")["src"], "同类近 5 次 实际/估时 ×3.33")    # 同型号的照旧

    def test_deadline_cut(self):
        # #139：截止用的时长 = max(中间值 × 1.2, 同类挑出的那几次里最长的)；只有清单估时 × 1.5。
        # 同类 5 次 [50, 55, 60, 80, 90]：以前截止按 60 × 1.2 = 72 判，5 次里 2 次超过它
        hist = [self.rec("d_s%d" % i, float(x), 60) for i, x in enumerate([50, 55, 60, 80, 90])]
        d = self.dur(hist, "d_s9", 60)
        self.assertEqual((d["min"], d["cut"], d["cut_src"]), (60.0, 90.0, "同类近 5 次里最长的（中间值 60）"))
        d = self.dur(hist, "d_s9")                                               # 没写估时：同类实际用时，最长的同样
        self.assertEqual((d["min"], d["cut"]), (60.0, 90.0))
        d = self.dur(hist[:1] * 3, "d_s9", 60)                                   # 波动小：中间值 × 1.2
        self.assertEqual((d["cut"], d["cut_src"]), (60.0, "50 × 余量 1.2"))
        d = self.dur([], "e_1", 40)
        self.assertEqual((d["min"], d["cut"], d["cut_src"]), (40, 60.0, "40 × 余量 1.5"))
        d = self.dur([], "e_1", 40, run=[100, 130])                             # 在跑同类按进度估的：同样与最长的取大
        self.assertEqual((d["min"], d["cut"]), (115.0, 138.0))
        d = self.dur([], "e_1", 40, run=[100, 160])
        self.assertEqual((d["cut"], d["cut_src"]), (160, "同类在跑的 2 个里最长的（中间值 130）"))

    def test_borrowed_deadline_other_model(self):
        # #139 多主机：同类在 29（A 型号）上跑过 5 次 200 分钟（估 60）；借来的主机 t 是 B 型号，约定归还在 4 小时后。
        # 以前 t 上按清单估时 60 × 1.2 放行、实际约 200 分钟跑不完；现在截止按 200 × 1.5 = 300 分钟，不放，原因写明依据
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["b_s9|true   # est_min=60"]})
            h.usage("29", [self.rec("b_s%d" % i, 200.0, 60, gpu="A") for i in range(5)])
            w = h.worker("t")
            w.info = {"gpus": [{"i": 0, "uuid": "G0", "name": "B"}]}
            w.queue_durs(qs)
            self.assertEqual(w.durs["bp"]["b_s9"]["src"], "别的型号 A 上同类近 5 次 实际/估时 ×3.33")
            w.ovr = [{"kind": "deadline", "target": "borrow", "at": time.time() + 240 * 60}]
            r = {"key": "bp", "kind": "queue", "name": "b_s9", "project": "bp"}
            why = w.override_hit(r)[1]
            self.assertTrue(why.endswith("前跑不完（估 300 分钟 = 200 × 余量 1.5；别的型号 A 上同类近 5 次 实际/估时 ×3.33）"), why)
            self.assertEqual(w.req_dur(r, cut=True), w.as_job(dict(r, est=self.m.estimate(w.hist, r), dur=w.req_dur(r), cut=w.req_dur(r, cut=True),
                                                                   ngpu=1, excl=None, tag=None, deps=[], deps_any=[], q=qs[0]))["cut"])   # 推演用的同一个数
            w.ovr[0]["at"] = time.time() + 310 * 60
            self.assertIsNone(w.override_hit(r))
        finally:
            h.close()

    def test_running_row_by_own_concurrency(self):
        # #138 多主机：别的主机（29）记了单跑 60 分钟（conc 1）与 4 条挤一张卡 300 分钟（conc 4）；本机卡 0 上 4 条在跑、卡 1 空着（k_now = 1）。
        # 写进状态给看板的时长：排队的按 k_now（60），运行中那一行按它自己的 k（k_of = 4 → 300），与 run_end 同一个；以前也写 60，看板 60 分钟后报已超估时
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["v_s1|true   # est_min=60", "v_s2|true   # est_min=60"]})
            h.usage("29", [self.rec("v_s%d" % (10 + i), 60.0, 60, conc=1.0) for i in range(3)]
                    + [self.rec("v_s%d" % (20 + i), 300.0, 60, conc=4.0) for i in range(3)])
            w = h.worker("t")
            w.info = {"gpus": [{"i": 0, "uuid": "G0"}, {"i": 1, "uuid": "G1"}]}
            w.running = {"bp": {"key": "bp", "kind": "queue", "name": "v_s1", "project": "bp", "est_min": 60.0, "tag": None, "q": qs[0],
                                "t0": h.now() - 600, "gpus": ["G0"], "use": {"conc": 4.0}}}
            w.running.update({"o%d" % i: {"key": "o%d" % i, "kind": "slot", "name": "o_%d" % i, "project": "x", "t0": h.now(), "gpus": ["G0"]} for i in range(3)})
            self.assertEqual((w.k_now(), w.k_of(w.running["bp"])), (1, 4.0))
            w.queue_durs(qs)
            self.assertEqual((w.durs["bp"]["v_s1"]["min"], w.durs["bp"]["v_s2"]["min"]), (300.0, 60.0))
            self.assertEqual(w.run_end(w.running["bp"], h.now()), w.running["bp"]["t0"] + 300 * 60)
            w.running["bp"]["use"]["conc"] = 1.0                                  # k 变了（取整后）：缓存失效、重算
            w.queue_durs(qs)
            self.assertEqual(w.durs["bp"]["v_s1"]["min"], 60.0)
        finally:
            h.close()

    def test_running_rows_of_parallel_list_by_own_concurrency(self):
        # #138 + #147：并行清单同时跑两行（key 是 队列 key|任务名），各行写进状态的时长按各自的 k；以前按队列 key 找在跑的，两行都当排队按 k_now
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["# labmon: par=3", "v_s1|true   # est_min=60", "v_s2|true   # est_min=60", "v_s3|true   # est_min=60"]})
            h.usage("29", [self.rec("v_s%d" % (10 + i), 60.0, 60, conc=1.0) for i in range(3)]
                    + [self.rec("v_s%d" % (20 + i), 300.0, 60, conc=4.0) for i in range(3)])
            w = h.worker("t")
            w.info = {"gpus": [{"i": 0, "uuid": "G0"}, {"i": 1, "uuid": "G1"}]}
            self.m.list_jobs(qs[0])
            w.running = {"bp|v_s%d" % i: {"key": "bp|v_s%d" % i, "kind": "queue", "name": "v_s%d" % i, "project": "bp", "est_min": 60.0, "tag": None, "q": qs[0],
                                          "t0": h.now() - 600, "gpus": ["G0"], "use": {"conc": 4.0}} for i in (1, 2)}
            w.running.update({"o%d" % i: {"key": "o%d" % i, "kind": "slot", "name": "o_%d" % i, "project": "x", "t0": h.now(), "gpus": ["G0"]} for i in range(2)})
            self.assertEqual(w.k_now(), 1)
            w.queue_durs(qs)
            self.assertEqual([w.durs["bp"]["v_s%d" % i]["min"] for i in (1, 2, 3)], [300.0, 300.0, 60.0])
        finally:
            h.close()

    def test_conc_across_hosts(self):
        # #67 多主机：别的主机的用量行带的 conc 一样认。29 上挤着跑（并行 6 条，60 分钟）、借来的主机上单跑（20 分钟）；
        # 本机卡上已有 5 条在跑（k_now = 6）时，排队的按挤着跑的记录估
        for host, name, mins, conc in (("29", "x_s1", 60.0, 6.0), ("borrowed", "x_s2", 20.0, 1.0)):
            f = self.d / "home" / "hosts" / host / "usage.jsonl"
            f.parent.mkdir(parents=True)
            f.write_text(json.dumps(self.rec(name, mins, conc=conc)) + "\n")
        w = self.m.Worker("borrowed")
        w.info = {"gpus": [{"i": 0, "uuid": "G"}]}
        w.running = {"r%d" % i: {"key": "r%d" % i, "name": "y_s%d" % i, "project": "bp", "t0": time.time(), "gpus": ["G"]} for i in range(5)}
        self.assertEqual(w.k_now(), 6)
        root = self.d / "bp"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("x_s3|true\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})
        w.queue_durs([q])
        self.assertEqual(w.durs["k"]["x_s3"]["min"], 60.0)
        w.running = {}
        w.queue_durs([q])                                                     # 卡空了：按单跑的
        self.assertEqual(w.durs["k"]["x_s3"]["min"], 20.0)

    def test_hist_across_hosts_and_status(self):
        for host, name in (("29", "x_s1"), ("borrowed", "x_s2")):
            f = self.d / "home" / "hosts" / host / "usage.jsonl"
            f.parent.mkdir(parents=True)
            f.write_text(json.dumps(self.rec(name, 60.0, 100)) + "\n")
        w = self.m.Worker("borrowed")
        self.assertEqual(sorted((h["host"], h["name"]) for h in w.hist), [("29", "x_s1"), ("borrowed", "x_s2")])
        self.assertIsNone(self.m.load_hist(w.hist_cache))                      # 文件没变不重读
        root = self.d / "bp"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("x_s3|true   # est_min=100\nnoest|true\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})
        w.queue_durs([q])
        self.assertEqual(w.durs["k"], {"x_s3": {"min": 60.0, "admit_min": 100.0, "src": "同类近 2 次 实际/估时 ×0.60", "k": 0.6, "cls": "x", "same": True,
                                                "cut": 72.0, "cut_src": "60 × 余量 1.2"}})
        r = {"key": "k", "kind": "queue", "name": "x_s3"}
        self.assertEqual(w.req_dur(r, cut=True), 72.0)                       # 截止前的准入看的：清单算好的 cut = 60 × DUR_MARGIN
        self.assertFalse(self.m.fits_before(0, w.req_dur(r, cut=True), 71 * 60, 1))
        self.assertTrue(self.m.fits_before(0, w.req_dur(r), 72 * 60))       # 回填照旧：预计时长 × DUR_MARGIN

    def test_cache_sees_second_write_within_same_mtime(self):
        # #31：同一个时间戳粒度里连写两次（os.utime 把修改时刻钉回去）第二次也要读到：用量记录（load_hist）与清单（queue_durs）都按 (inode, 纳秒, 大小) 认
        f = self.d / "home" / "hosts" / "29" / "usage.jsonl"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps(self.rec("x_s1", 60.0, 100)) + "\n")
        w = self.m.Worker("t")
        ns = f.stat().st_mtime_ns
        with open(f, "a") as fh:
            fh.write(json.dumps(self.rec("x_s2", 60.0, 100)) + "\n")
        os.utime(f, ns=(ns, ns))
        self.assertEqual([h["name"] for h in self.m.load_hist(w.hist_cache)], ["x_s1", "x_s2"])
        root = self.d / "bp"
        (root / "jobs").mkdir(parents=True)
        jf = root / "jobs" / "q.txt"
        jf.write_text("a|true\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})
        w.queue_durs([q])
        ns = jf.stat().st_mtime_ns
        jf.write_text("a|true\nb|true\n")
        os.utime(jf, ns=(ns, ns))
        w.queue_durs([q])
        self.assertEqual([n for n, _ in w.qlists["k"][1]], ["a", "b"])

    def test_hist_order_and_share(self):
        # 排序与份额都按 t1；没记 project 的旧行（按目录名猜的）只供估时，不进份额；30 天前的也不进
        now = int(time.time())
        f = self.d / "home" / "hosts" / "t" / "usage.jsonl"
        f.parent.mkdir(parents=True)
        rows = [self.rec("x_s2", 60.0, t0=now - 7200, t1=now - 3600, cards=1.0),
                self.rec("x_s1", 60.0, t0=now - 14400, t1=now - 10800, cards=1.0, project=None, root=str(self.d / "bp")),
                self.rec("x_s0", 60.0, t0=now - 40 * 86400, t1=now - 40 * 86400 + 3600, cards=1.0),
                self.rec("y_s0", 60.0, t0=now - 3600, t1=now - 1800, cards=0.5, project="a1")]
        f.write_text("".join(json.dumps(r) + "\n" for r in rows))
        w = self.m.Worker("t")
        self.assertEqual([h["name"] for h in w.hist], ["x_s0", "x_s1", "x_s2", "y_s0"])
        self.assertEqual(self.m.hist_key(w.hist[1], "name"), ("name", "bp", "x"))       # 估时仍按目录名归项目
        use = w.share(now, {"hl": 12 * 3600, "cap": 0, "w": {}})
        self.assertEqual(sorted(use), ["a1", "bp"])
        self.assertEqual(sorted(w.hacc.s), ["a1", "bp"])                               # 份额的累加里只有记了 project、30 天内的


class LiveRamForecastAndMultiHostTest(UnitBase, SmallTest):
    """在跑手写 ram= 收缩与 OOM 冷却在 snapshot / simulate / shared_room / backlog_sched / plan_key / 多主机跨机时钟偏差中的全链路一致性。"""

    def test_plan_key_tracks_live_ram_shrink_and_multi_host_clock_skew(self):
        now = self.hosts.now()
        root = self.d / "pa"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("next_s1|true   # vram=4 ram=24 est_min=30\n")
        (root / "jobs" / "bg.txt").write_text("run_s1|true   # vram=4 ram=24 est_min=120\n")
        q = self.m.load_queue({"_slug": "qa", "root": str(root), "jobs": "jobs/q.txt", "project": "pa"})
        q_bg = self.m.load_queue({"_slug": "qbg", "root": str(root), "jobs": "jobs/bg.txt", "project": "pb"})
        os.makedirs(q["state"], exist_ok=True)
        os.makedirs(q_bg["state"], exist_ok=True)
        self.w.info = {
            "gpus": [{"i": 0, "uuid": "GPU-a", "name": "A100", "total": 40960.0, "free": 36000.0}],
            "mem": {"limit": 48.0, "anon": 5.0, "oom_kill": 0, "failcnt": 0},
            "cpu_quota": 16.0,
        }
        # 运行中任务手写 ram=24，起初未满 30 分钟：记账 24 GiB，剩余 45-24=21 < 24+8=32，next_s1 排在运行结束后
        j_run = {
            "key": "qbg", "kind": "queue", "name": "run_s1", "project": "pb", "tag": "t_ram",
            "pid": 201, "t0": now - 1200, "gpus": ["GPU-a"], "ngpu": 1, "q": q_bg, "est_min": 120.0,
            "est": {"ram": 24.0, "ram_src": "提示值", "vram": 4.0, "src": "提示值", "cpus": 2, "cpu_src": "提示值"},
            "use": {"t": now, "ram": 2.0, "ram_peak": 2.0, "ram_pk0": now - 1200, "ram_peak_t": now - 900, "ram_peak_ref": 2.0,
                    "vram_by": {"GPU-a": 2048.0}, "cores": 1.0},
        }
        self.w.running = {j_run["key"]: j_run}
        self.w.queue_durs([q, q_bg])
        req = self.m.queue_req(q, {"name": "next_s1", "cmd": "true", "ngpu": 1, "vram": 4.0, "ram": 24.0, "est_min": 30.0, "tag": "t_ram",
                                   "excl": None, "cpus": 2, "io": None, "deps": [], "deps_any": [], "gang": None, "gn": None})
        self.w.prep(req, now, {})
        pol = self.m.POLICY
        self.w.forecast([q], [req], {}, now, pol)
        t_start_before = self.w.starts.get((req["key"], req["name"]))
        self.assertIsNotNone(t_start_before)
        self.assertGreater(t_start_before, now + 60)

        # 稳态轻微实测抖动（+0.08 GiB）不改 acct.ram 取整，不打穿 plan_key 缓存
        k0 = self.w.plan_key
        j_run["use"]["ram"] = 2.08
        self.w.forecast([q], [req], {}, now + 10, pol)
        self.assertEqual(self.w.plan_key, k0)

        self._assert_ram_gate_invalidates_plan(q, req, now, pol, k0)
        self._assert_expired_cooldown_in_simulation(now)
        # 满 30 分钟稳定后收缩至 6 GiB：当轮立刻刷新 plan_key 并重推，next_s1 预计立即可放行
        j_run["use"]["ram_pk0"] = now - 2000
        j_run["use"]["ram_peak_t"] = now - 700
        self.w.forecast([q], [req], {}, now + 20, pol)
        self.assertNotEqual(self.w.plan_key, k0)
        t_start_after = self.w.starts.get((req["key"], req["name"]))
        self.assertIsNotNone(t_start_after)
        self.assertLessEqual(t_start_after, now + 30)

        self._assert_fast_peer_ram_peaks(now, pol)

    def _assert_ram_gate_invalidates_plan(self, q, req, now, pol, k0):
        # P1-2：无已收缩任务时（acct.ram 未变），物理水位跨过 0.75 或 OOM 冷却激活，当轮立刻刷新 plan_key
        self.w.info["mem"] = {"limit": 48.0, "anon": 37.0, "oom_kill": 0, "failcnt": 0}
        self.w.forecast([q], [req], {}, now + 12, pol)
        k_hi = self.w.plan_key
        self.assertNotEqual(k_hi, k0)
        self.w.info["mem"] = {"limit": 48.0, "anon": 5.0, "oom_kill": 0, "failcnt": 0}
        self.w.forecast([q], [req], {}, now + 14, pol)
        self.assertEqual(self.w.plan_key, k0)
        self.w.ram_oom_until = now + 3600
        self.w.forecast([q], [req], {}, now + 15, pol)
        k_oom = self.w.plan_key
        self.assertNotEqual(k_oom, k0)
        self.assertNotEqual(k_oom, k_hi)   # 物理高水位与 OOM 冷却互切时 plan_key 必变（不以单 bool 压缩）
        # 借用机下叠加/解除 OOM 冷却同样立刻刷新 plan_key
        self.w.ovr = [{"kind": "guest", "target": None}]
        self.w.forecast([q], [req], {}, now + 15.5, pol)
        k_g_oom = self.w.plan_key
        self.w.ram_oom_until = 0.0
        self.w.forecast([q], [req], {}, now + 15.8, pol)
        self.assertNotEqual(self.w.plan_key, k_g_oom)
        self.w.ovr = []
        self.w.forecast([q], [req], {}, now + 16, pol)
        self.assertEqual(self.w.plan_key, k0)

    def _assert_expired_cooldown_in_simulation(self, now):
        # simulate() 传过期 ram_oom_until（<= now）不误判为仍在 OOM 冷却中
        S_exp = dict(self.m.sim_snapshot(self.w.snapshot({}, now=now), None), ram_oom_cool=False, ram_oom_until=now - 10)
        self.assertFalse(self.m.ram_in_oom_cool(S_exp, now))
        pol_c = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pa": "alice", "pb": "bob"}, "pw": {}}
        S_exp["jobs"] = [{
            "key": "r_exp", "lane": "lb", "project": "pb", "name": "b_var_s1", "tag": "tv",
            "t0": now - 2200, "t1": now + 3600, "gpus": [], "vram": {}, "ram": 30.0, "cpu": 1.0,
            "excl": None, "hold": False, "ngpu": 0, "ram_src": "同名 近 3 次峰值 ×1.1", "ram_shrunk": None,
            "use": {"t": now, "ram": 2.0, "ram_peak": 2.0, "ram_pk0": now - 2200, "ram_peak_t": now - 800, "ram_peak_ref": 2.0},
            "cards": 0.0, "gang": None, "c_spans": [],
        }]
        q_a = {"key": "la", "kind": "queue", "project": "pa", "par": 1, "since": now - 60, "allowed": None,
               "jobs": [{"name": "a1", "ngpu": 1, "vram": 4.0, "src": "提示值", "ram": 6.0, "ram_src": "提示值", "excl": None,
                         "cpus": 2, "cpu_src": "提示值", "tag": None, "dur": 30.0, "durk": None, "cut": 36.0, "hold": False, "deps": [], "deps_any": [], "gang": None, "cards": 0.1}]}
        q_b = {"key": "lb2", "kind": "queue", "project": "pb", "par": 1, "since": now - 5 * 3600, "allowed": None,
               "jobs": [{"name": "b_var_s2", "ngpu": 1, "vram": 4.0, "src": "提示值", "ram": 24.0, "ram_src": "提示值", "excl": None,
                         "cpus": 2, "cpu_src": "提示值", "tag": "tv", "dur": 30.0, "durk": None, "cut": 36.0, "hold": False, "deps": [], "deps_any": [], "gang": None, "cards": 0.1}]}
        out_exp, _ = self.m.simulate(now, S_exp, [q_a, q_b], set(), pol=pol_c, use={"pa": 1.0, "pb": 12.0}, cuse={"pa": 1.0, "pb": 12.0})
        t0_exp = {e["name"]: e["t0"] for e in out_exp}
        # ram_oom_until 已过期：过期冷却不阻断公平份额调度，Alice（低用量）先在 now 开跑，Bob 排在后续
        self.assertEqual(t0_exp["a1"], now)
        self.assertGreater(t0_exp["b_var_s2"], now)

    def _assert_fast_peer_ram_peaks(self, now, pol):
        # 多主机（Hosts）：同伴机 h2 时钟快 600s，但 h2.use.t 与 h2.use.ram_pk0/ram_peak_t 均按 h2 自钟相减
        # live_ram_peaks 对同伴机传 t_ref=None，完全免疫跨机时钟偏差
        t_h2 = now + 600.0
        self.hosts.status(
            "h2", age=-600.0,
            running=[{
                "project": "pb", "name": "peer_var_s1", "tag": "t_p", "t0": t_h2 - 2200, "hold": False, "gpus": ["GPU-b"],
                "use": {"t": t_h2, "ram": 2.5, "ram_peak": 2.5, "ram_pk0": t_h2 - 2200, "ram_peak_t": t_h2 - 800, "ram_peak_ref": 2.5},
            }],
        )
        self.w.peer_t = 0
        self.w.peers(now, every=0)
        peaks = self.w.live_ram_peaks(pol, now=now)
        self.assertEqual(peaks.get(self.m.hist_key({"project": "pb", "name": "peer_var_s2", "tag": "t_p"}, "tag_name")), 2.5)

    def test_shared_room_and_backlog_sched_match_admit_ram_est(self):
        now = self.hosts.now()
        self.w.info = {
            "gpus": [{"i": 0, "uuid": "GPU-a", "name": "A100", "total": 40960.0, "free": 36000.0}],
            "mem": {"limit": 48.0, "anon": 4.0, "oom_kill": 0, "failcnt": 0},
            "cpu_quota": 16.0,
        }
        # 未满 30 分钟的在跑手写 ram=30 峰值仅 2 GiB：单机 place 与 shared_room -> _RoomHost.place 均必须返回 ram_est
        j_run = {
            "key": "q0|bg", "kind": "queue", "name": "bg", "project": "pc", "tag": None,
            "pid": 301, "t0": now - 600, "gpus": ["GPU-a"], "ngpu": 1, "est_min": 60.0,
            "est": {"ram": 30.0, "ram_src": "提示值", "vram": 4.0, "src": "提示值", "cpus": 2, "cpu_src": "提示值"},
            "use": {"t": now, "ram": 2.0, "ram_peak": 2.0, "ram_pk0": now - 600, "ram_peak_t": now - 300, "ram_peak_ref": 2.0,
                    "vram_by": {"GPU-a": 2048.0}, "cores": 1.0},
        }
        self.w.running = {j_run["key"]: j_run}
        S = self.m.sim_snapshot(self.w.snapshot({}), None)
        S["jobs"][0]["t1"] = now + 3600
        sr = self.m.shared_room(S, S["jobs"], now, nrun=1)
        H = self.m._RoomHost(json.loads(json.dumps(sr)))
        x_chk = {"key": "q1|b1", "name": "b1", "project": "pb", "ngpu": 1, "vram": 4.0, "src": "提示值",
                 "ram": 16.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值", "excl": None, "tag": None,
                 "dur": 30.0, "hold": False, "allowed": None}
        S1 = dict(S, jobs=list(S["jobs"]), holds={}, gholds={})
        self.m.place(x_chk, S1, now)
        self.m.place(x_chk, H.at(now), now)
        self.assertEqual((S1["code"], H.S["code"]), ("ram_est", "ram_est"))

        # backlog_sched 与 simulate 同口径：竞争态下 Alice 公平份额更优先排上，Bob 虽等 5 小时不反超
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pa": "alice", "pb": "bob"}, "pw": {}}
        row_a = {"name": "a1", "ngpu": 1, "vram": 4.0, "src": "提示值", "ram": 6.0, "ram_src": "提示值", "excl": None,
                 "cpus": 2, "cpu_src": "提示值", "tag": None, "dur": 30.0, "durk": None, "cut": 36.0, "hold": False, "deps": [], "deps_any": [], "gang": None, "cards": 0.1}
        row_b = {"name": "b1", "ngpu": 1, "vram": 4.0, "src": "提示值", "ram": 16.0, "ram_src": "提示值", "excl": None,
                 "cpus": 2, "cpu_src": "提示值", "tag": None, "dur": 30.0, "durk": None, "cut": 36.0, "hold": False, "deps": [], "deps_any": [], "gang": None, "cards": 0.1}
        out_bl, _ = self.m.backlog_sched(
            now,
            [{"key": "la", "project": "pa", "par": 1, "since": now - 60, "run": [], "hosts": ["t"], "jobs": [row_a]},
             {"key": "lb", "project": "pb", "par": 1, "since": now - 5 * 3600, "run": [], "hosts": ["t"], "jobs": [row_b]}],
            {"t": sr}, pol=pol, use={"pa": 1.0, "pb": 12.0}, cuse={"pa": 1.0, "pb": 12.0},
        )
        by_name = {e["name"]: e["t0"] for e in out_bl}
        self.assertEqual(by_name["a1"], now)
        self.assertGreater(by_name["b1"], now)

        self._assert_room_key_and_charge(sr, now, row_a, row_b, pol)

        self._assert_peer_oom_blocks_shrink(j_run, now, sr, x_chk, pol)

    def _assert_room_key_and_charge(self, sr, now, row_a, row_b, pol):
        # P1-2：room_key 在低水位 mem_anon 连续波动时保持恒等（不打穿全池积压缓存），跨过 0.75 时立刻变化
        sr_lo1 = dict(sr, mem_anon=6.2)
        sr_lo2 = dict(sr, mem_anon=28.9)
        sr_hi = dict(sr, mem_anon=36.0)   # 36 / 48 == 0.75
        self.assertEqual(self.m.room_key(sr_lo1), self.m.room_key(sr_lo2))
        self.assertNotEqual(self.m.room_key(sr_lo2), self.m.room_key(sr_hi))

        # cuse=None 时 backlog_sched 仍按公平份额排序
        out_bl_nocuse, _ = self.m.backlog_sched(
            now,
            [{"key": "la", "project": "pa", "par": 1, "since": now - 60, "run": [], "hosts": ["t"], "jobs": [row_a]},
             {"key": "lb", "project": "pb", "par": 1, "since": now - 5 * 3600, "run": [], "hosts": ["t"], "jobs": [row_b]}],
            {"t": sr}, pol=pol, use={"pa": 1.0, "pb": 12.0}, cuse=None,
        )
        by_nc = {e["name"]: e["t0"] for e in out_bl_nocuse}
        self.assertEqual(by_nc["a1"], now)
        self.assertGreater(by_nc["b1"], now)

        # 本机私有 plan 里排在未来 t0=now+7200 的大内存行，绝不误计入此刻（dur=30m）窗口、不得误挡此刻可放行任务
        S_fut = self.m.sim_snapshot(self.w.snapshot({}), None)
        S_fut["jobs"] = [{
            "key": "priv_fut", "lane": "l_priv", "project": "pc", "name": "priv_big",
            "t0": now + 7200, "t1": now + 10800, "gpus": ["GPU-a"], "vram": {"GPU-a": 4096.0},
            "ram": 36.0, "cpu": 2.0, "excl": None, "tag": None, "hold": False, "ngpu": 1,
            "ram_src": "提示值", "ram_shrunk": None, "use": {"ram": 2.0, "ram_peak": 2.0}, "cards": 0.1,
        }]
        sr_fut = self.m.shared_room(S_fut, S_fut["jobs"], now, nrun=0)
        row_a_bigv = dict(row_a, vram=30.0)
        row_b_fit = dict(row_b, vram=30.0, ram=16.0, ram_src="提示值（高于旧历史 4.0 GiB）", dur=30.0)
        out_fut, _ = self.m.backlog_sched(
            now,
            [{"key": "la", "project": "pa", "par": 1, "since": now - 60, "run": [], "hosts": ["t"], "jobs": [row_a_bigv]},
             {"key": "lb", "project": "pb", "par": 1, "since": now - 5 * 3600, "run": [], "hosts": ["t"], "jobs": [row_b_fit]}],
            {"t": sr_fut}, pol=pol, use={"pa": 12.0, "pb": 1.0}, cuse={"pa": 12.0, "pb": 1.0},
        )
        by_fut = {e["name"]: e["t0"] for e in out_fut}
        self.assertEqual(by_fut["b1"], now)
        self.assertGreater(by_fut["a1"], now)

    def _assert_peer_oom_blocks_shrink(self, j_run, now, sr, x_chk, pol):
        # 6h 冷却结束后 oom_kill > oom0 的永久禁缩任务不进 shared_room["ram_hint"]、room_key 随其变化，
        # 同伴机 OOM 冷却或 oom_kill > oom0 同样不进 live_ram_peaks
        self.w.info["mem"] = {"limit": 48.0, "anon": 4.0, "oom_kill": 1, "failcnt": 1}
        self.w.ram_oom_until = 0.0
        j_run["oom0"] = 0
        self.w.running = {j_run["key"]: j_run}
        S_oom = self.m.sim_snapshot(self.w.snapshot({}, now=now), None)
        S_oom["jobs"][0]["t1"] = now + 3600
        sr_oom = self.m.shared_room(S_oom, S_oom["jobs"], now, nrun=1)
        self.assertNotIn("ram_hint", sr_oom)
        self.assertNotEqual(self.m.room_key(sr_oom), self.m.room_key(sr))
        H_oom = self.m._RoomHost(json.loads(json.dumps(sr_oom)))
        self.m.place(x_chk, H_oom.at(now), now)
        self.assertEqual(H_oom.S["code"], "ram")
        # 复核同伴机 live_ram_peaks 过滤：同伴机处于 OOM 冷却或任务 oom_kill > oom0 均跳过
        peer_st = {
            "h_cool": {
                "info": {"mem": {"limit": 48.0, "anon": 4.0, "oom_kill": 1}},
                "room": {"ram_shrink_off": "近期容器 OOM 冷却中"},
                "running": [{"project": "pb", "name": "v_s1", "tag": "tv", "t0": now - 2200, "hold": False, "oom0": 1,
                             "use": {"t": now, "ram": 2.0, "ram_peak": 2.0, "ram_pk0": now - 2200, "ram_peak_t": now - 800, "ram_peak_ref": 2.0}}],
            },
            "h_lock": {
                "info": {"mem": {"limit": 48.0, "anon": 4.0, "oom_kill": 1}},
                "room": {},
                "running": [{"project": "pb", "name": "v_s2", "tag": "tv", "t0": now - 2200, "hold": False, "oom0": 0,
                             "use": {"t": now, "ram": 2.0, "ram_peak": 2.0, "ram_pk0": now - 2200, "ram_peak_t": now - 800, "ram_peak_ref": 2.0}}],
            },
            # 借用机处于 OOM 冷却期：ram_shrink_off 被“借来的主机禁缩”遮蔽，但 room.ram_oom_until > st.t（按同伴自钟），仍须跳过
            "h_guest_cool": {
                "t": now + 600,
                "info": {"mem": {"limit": 48.0, "anon": 4.0, "oom_kill": 1}},
                "room": {"ram_shrink_off": "借来的主机禁缩", "ram_oom_until": round(now + 4200)},
                "running": [{"project": "pb", "name": "v_s3", "tag": "tv", "t0": now - 1600, "hold": False, "oom0": 1,
                             "use": {"t": now + 600, "ram": 2.0, "ram_peak": 2.0, "ram_pk0": now - 1600, "ram_peak_t": now - 200, "ram_peak_ref": 2.0}}],
            },
        }
        self.assertEqual(self.m.live_ram_peaks([], peer_st=peer_st, pol=pol, now=now), {})


class PoolContentionForecastTest(UnitBase, MediumTest):
    """#877 回归：card_cap 作用域与生命周期、uwin 滑窗残影定时解除、plan_key 同伴竞争结束即时刷新且零打穿。"""

    def _job(self, name, dur=60.0, vram=2.0, ngpu=1, ram=1.0, cpus=1.0):
        return {"name": name, "ngpu": ngpu, "vram": vram, "src": "提示值", "ram": ram, "ram_src": "提示值",
                "excl": None, "cpus": cpus, "cpu_src": "提示值", "tag": None, "dur": dur, "durk": None,
                "cut": None if dur is None else dur * 1.2, "hold": False, "deps": [], "deps_any": [],
                "gang": None, "cards": (vram / 40.0) if ngpu else 0.0}

    def _snap(self, now, init_jobs, total_mb=40960.0, ncards=1):
        cards = [{"i": i, "uuid": "GPU-%s" % chr(ord("a") + i), "total": total_mb, "free": total_mb,
                  "keep": 0.0, "other": 0.0, "ka": False, "backend": None} for i in range(ncards)]
        return {"cards": cards, "ngpus": ncards, "os": "linux", "limit": 64.0, "room": 60.0, "margin": 2.0,
                "cpu_cap": 16.0, "cpu_room": 16.0, "jobs": init_jobs, "ext": [], "gp": [], "cpu": None,
                "holds": {}, "tags": {}, "owner": set(), "unacct": set(), "unacct_info": {},
                "who": "对方", "kept": False, "cut": None, "brief": False, "gholds": {}, "gangs": {}, "gfirst": {}}

    def _run_job(self, key, lane, name, t0, t1, gpu="GPU-a", vram_mb=2048.0, project="pb"):
        return {"key": key, "lane": lane, "project": project, "name": name, "t0": t0, "t1": t1,
                "gpus": [gpu], "vram": {gpu: vram_mb}, "ram": 1.0, "cpu": 1.0, "excl": None, "tag": None,
                "hold": False, "ngpu": 1, "use": {}, "cards": vram_mb / 40960.0}

    def test_card_cap_releases_after_heavy_other_lane_exits(self):
        # 修复 1（旧代码必失败）：异车道重任务 b0（+10m 结束）令 GPU-a 记 card_cap=1，
        # 另一条并行车道 qa(par=4, par_lvl=0, 4 行×60m, 2G) 在 b0 在场期间不得加行，
        # 一旦 b0 在 +10m 退出，qa 后续行逐分钟加到满并发（总完工 72m），不会在整个视界内一直串行（240m）。
        now = 1_700_000_000.0
        snap1 = self._snap(now, [self._run_job("qb|b0", "qb", "b0", now - 600, now + 600)])
        qa = {"key": "qa", "kind": "queue", "project": "pa", "allowed": None, "par": 4, "par_lvl": 0,
              "since": now, "jobs": [self._job("a%d" % i, 60.0, 2.0) for i in range(1, 5)]}
        out1, stuck1 = self.m.simulate(now, snap1, [qa], set(), card_cap={"GPU-a": 1})
        self.assertEqual(stuck1, {})
        got1 = [(e["name"], round((e["t0"] - now) / 60), round((e["t1"] - now) / 60)) for e in out1]
        self.assertEqual(got1, [("a1", 0, 60), ("a2", 10, 70), ("a3", 11, 71), ("a4", 12, 72)])

        # 显存也被重任务占满（35G）：b0 +10m 退出后 a1..a4 从 +10m 开始逐分钟加行
        snap2 = self._snap(now, [self._run_job("qb|b0", "qb", "b0", now - 600, now + 600, vram_mb=35840.0)])
        qa2 = dict(qa, jobs=[self._job("a%d" % i, 60.0, 8.0) for i in range(1, 5)])
        out2, stuck2 = self.m.simulate(now, snap2, [qa2], set(), card_cap={"GPU-a": 1})
        self.assertEqual(stuck2, {})
        got2 = [(e["name"], round((e["t0"] - now) / 60), round((e["t1"] - now) / 60)) for e in out2]
        self.assertEqual(got2, [("a1", 10, 70), ("a2", 11, 71), ("a3", 12, 72), ("a4", 13, 73)])

    def test_card_cap_multi_initial_jobs_and_same_lane_retention(self):
        # 多初始任务先后退出边界（b0 +10m、b1 +30m，card_cap=2）：
        # t=0 卡上已有 b0+b1，qa 第一行 a1 可上（共 3 行），a2 被 card_cap=2 拦截；
        # t=10m b0 退完但初始任务 b1 仍在场（卡上 b1+a1=2），绝不提前放空，a2 仍被拦截；
        # t=30m b1 退完、所有初始吃满任务清空（多车道混跑），解除 card_cap，a2..a4 逐分钟加行。
        now = 1_700_000_000.0
        snap_m = self._snap(now, [
            self._run_job("qb|b0", "qb", "b0", now - 600, now + 600),
            self._run_job("qc|b1", "qc", "b1", now - 600, now + 1800),
        ])
        qa = {"key": "qa", "kind": "queue", "project": "pa", "allowed": None, "par": 4, "par_lvl": 0,
              "since": now, "jobs": [self._job("a%d" % i, 60.0, 2.0) for i in range(1, 5)]}
        out_m, _ = self.m.simulate(now, snap_m, [qa], set(), card_cap={"GPU-a": 2})
        got_m = {e["name"]: round((e["t0"] - now) / 60) for e in out_m}
        self.assertEqual(got_m, {"a1": 0, "a2": 30, "a3": 31, "a4": 32})

        # 单车道自吃满保底（#308/#579）：GPU-a 上仅 qa 自己跑 2 行吃满（card_cap=2），+10m 全退后：
        # qa 自己后续行仍按 card_cap=2 分批并行（10..70m 与 70..130m），不回归；
        # 另一无关车道 qd(par=4) 与新建独立车道 cap_new=True 均自动解除封顶，qd 仍受加行间隔约束。
        snap_s = self._snap(now, [
            self._run_job("qa|a0", "qa", "a0", now - 600, now + 600, project="pa"),
            self._run_job("qa|a0b", "qa", "a0b", now - 600, now + 600, project="pa"),
        ])
        out_s, _ = self.m.simulate(now, snap_s, [dict(qa, par_lvl=2)], set(), card_cap={"GPU-a": 2})
        got_s = sorted(round((e["t0"] - now) / 60) for e in out_s)
        self.assertEqual(got_s, [10, 10, 70, 70])

        qd = {"key": "qd", "kind": "queue", "project": "pd", "allowed": None, "par": 4, "par_lvl": 0,
              "since": now, "jobs": [self._job("d%d" % i, 60.0, 2.0) for i in range(1, 5)]}
        qnew = {"key": "qn", "kind": "queue", "project": "pn", "allowed": None, "par": 1, "cap_new": True,
                "since": now + 1, "jobs": [self._job("n1", 60.0, 2.0)]}
        out_o, _ = self.m.simulate(now, snap_s, [qd, qnew], set(), card_cap={"GPU-a": 2})
        t0_o = {e["name"]: round((e["t0"] - now) / 60) for e in out_o}
        # t=0 时 qa 初始 2 行仍在场：d1（首行）可上，d2..d4 与 n1（cap_new）均被 card_cap=2 拦截；t=10m 清空后 d2、n1 同时上卡
        self.assertEqual(t0_o["d1"], 0)
        self.assertEqual((t0_o["d2"], t0_o["d3"], t0_o["d4"], t0_o["n1"]), (10, 11, 12, 10))

    def test_uwin_stale_card_cap_transient_window_and_rerun(self):
        # 唯一函数 uwin_stale_card_cap 单元测试 + Worker.forecast 端到端验证（含 rerun 调 par 提示）
        now = 1_700_000_000.0
        self.assertTrue(self.m.uwin_stale_card_cap([(now - 60, 99.0)], [], now))
        cur_old = [{"t0": now - 400}]
        self.assertFalse(self.m.uwin_stale_card_cap([(now - 120, 98.0), (now - 60, 99.0), (now - 10, 97.0)], cur_old, now))
        cur_new = [{"t0": now - 30}]
        # 前任 99% 样本存在 + 新轻任务样本 < 3 → 判为滑窗残影
        self.assertTrue(self.m.uwin_stale_card_cap([(now - 120, 99.0), (now - 60, 99.0), (now - 10, 15.0)], cur_new, now))
        # 前任 99% 样本存在 + 新轻任务 >= 3 样本且均值 < UTIL_FULL_CLEAR → 仍为滑窗残影
        self.assertTrue(self.m.uwin_stale_card_cap(
            [(now - 120, 99.0), (now - 25, 18.0), (now - 15, 22.0), (now - 5, 20.0)], cur_new, now))
        # 前任 99% 样本存在 + 新重任务 >= 3 样本且均值 >= UTIL_FULL_CLEAR → 正式切换为真实吃满
        self.assertFalse(self.m.uwin_stale_card_cap(
            [(now - 120, 99.0), (now - 25, 95.0), (now - 15, 96.0), (now - 5, 94.0)], cur_new, now))

        # 端到端 Worker.forecast()：前任重任务刚退、uwin 仍有近 10m 高利用样本使 GPU-a 处于 ufull，
        # 新轻任务 a0（par=4 清单 qa）刚开跑 20s（预计跑 60m）；验证推演与 rerun 在 +10m（GPAR_TRANSIENT_S）唤醒放行后续行，
        # 而非按 card_cap=1 永久串行 240m；一旦新任务采满 3 个 95% 样本，stale_cap_cards 翻转并立即触发重推。
        now = self.hosts.now()
        self.cards(40960)
        q, = self.hosts.queues({"qa": ["# labmon: par=4",
                                       "a0|true   # vram=2 est_min=60",
                                       "a1|true   # vram=2 est_min=60",
                                       "a2|true   # vram=2 est_min=60",
                                       "a3|true   # vram=2 est_min=60"]}, "pa")
        rows = self.m.list_jobs(q)
        os.makedirs(q["state"], exist_ok=True)
        self.w.qlists[q["key"]] = (None, [(n, self.m.hints(c)) for n, c in rows])
        self.w.running[self.m.run_key(q, "a0")] = {
            "key": self.m.run_key(q, "a0"), "kind": "queue", "q": q, "name": "a0", "project": "pa",
            "t0": now - 20, "est_min": 60.0, "gpus": ["GPU-a"], "ngpu": 1,
            "est": {"ram": 1.0, "vram": 2.0, "cpus": 1}, "use": {}, "tag": None, "excl": None,
        }
        self.w.ufull = {"GPU-a"}
        self.w.uwin = {"GPU-a": [(now - 300 + i * 20, 99.0) for i in range(8)] + [(now - 10, 15.0)]}
        reqs = [self.m.queue_req(q, self.m.job_of(n, cmd)) for n, cmd in rows[1:]]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast([q], reqs, {}, now, self.m.POLICY)
        starts_stale = {n: round((self.w.starts[(self.m.run_key(q, n), n)] - now) / 60) for n in ("a1", "a2", "a3")}
        self.assertEqual(starts_stale, {"a1": 10, "a2": 11, "a3": 12})
        k_stale = self.w.plan_key
        # 新轻任务继续采低利用样本（均值 18% < 85%，整体 uwin 均值仍维持 >=85% 处于 ufull 滞回带内）→ 维持残影态，plan_key 零打穿
        now15 = self.hosts.advance(15.0)
        self.w.uwin["GPU-a"] = [(now - 300, 99.0)] * 15 + [(now - 5, 18.0), (now + 5, 20.0), (now + 10, 19.0)]
        self.w.forecast([q], reqs, {}, now15, self.m.POLICY)
        self.assertEqual(self.w.plan_key, k_stale)
        # 一旦新任务采满 >= 3 个 >= 85% 样本（真重任务）→ stale_cap_cards 翻转，当轮立刻重推并恢复 card_cap=1 保护
        now20 = self.hosts.advance(5.0)
        self.w.uwin["GPU-a"] = [(now - 300, 98.0), (now - 10, 95.0), (now + 5, 96.0), (now + 15, 94.0)]
        self.w.forecast([q], reqs, {}, now20, self.m.POLICY)
        self.assertNotEqual(self.w.plan_key, k_stale)
        starts_real = sorted(round((self.w.starts[(self.m.run_key(q, n), n)] - (now - 20)) / 60) for n in ("a1", "a2", "a3"))
        self.assertEqual(starts_real, [60, 120, 180])

        self._assert_stale_cap_rerun(now20)

    def _assert_stale_cap_rerun(self, now20):
        # 双卡机 par_hints（rerun 透传 card_cap_until）：GPU-a 处于 uwin 残影、GPU-b 空闲可扩 par，
        # 清单 qp(par=1, 4 行×60m, 2G) 窗口占满触发 par_hints -> rerun，验证调 par 后预估完工显著提前（GPU-a +10m 释放而非永久锁死）
        self.cards(40960, 40960)
        qp, = self.hosts.queues({"qp": ["# labmon: par=1",
                                        "p0|true   # vram=2 est_min=60",
                                        "p1|true   # vram=2 est_min=60",
                                        "p2|true   # vram=2 est_min=60",
                                        "p3|true   # vram=2 est_min=60"]}, "pp")
        rows_p = self.m.list_jobs(qp)
        os.makedirs(qp["state"], exist_ok=True)
        self.w.qlists[qp["key"]] = (None, [(n, self.m.hints(c)) for n, c in rows_p])
        self.w.running = {
            self.m.run_key(qp, "p0"): {
                "key": self.m.run_key(qp, "p0"), "kind": "queue", "q": qp, "name": "p0", "project": "pp",
                "t0": now20 - 20, "est_min": 60.0, "gpus": ["GPU-a"], "ngpu": 1,
                "est": {"ram": 1.0, "vram": 2.0, "cpus": 1}, "use": {}, "tag": None, "excl": None,
            }
        }
        self.w.ufull = {"GPU-a"}
        self.w.uwin = {"GPU-a": [(now20 - 300 + i * 20, 99.0) for i in range(8)] + [(now20 - 10, 15.0)]}
        self.w.plan_key = None
        self.w.forecast([qp], [], {}, now20, self.m.POLICY)
        ln_p = next(ln for ln in self.w.plan["lanes"] if ln["project"] == "pp")
        from labmon import overview as OV
        self.assertEqual(ln_p["more"]["extra"][0][0], 1, ln_p)
        host = {"status": {"info": self.w.info, "plan": self.w.plan}}
        rows = [{"p": ln_p["project"], "n": j["name"], "st": "run" if j.get("run") else "plan",
                 "g": j["gpus"], "t0": j["t0"], "t1": j["t1"]} for j in ln_p["jobs"]]
        gap = OV.occ_meta(host, rows)["gap"]
        self.assertEqual((gap["kind"], gap["idle"], gap["par"]), ("par_limited", 1, 1))
        self.assertLess(ln_p["more"]["to"], ln_p["more"]["from"] - 60 * 60)

    def test_uwin_stale_card_cap_co_resident_and_same_lane_recent_exit(self):
        # #877 预审 P2 回归（459e72c 必失败）：
        # 1) 异车道共卡前任刚退：GPU-a 上早启轻任务 a1（lane=qa, t0=now-1200, 剩 10m），用户 B 重任务 b0 刚在 now-30 退出写 hist，
        #    退出后 3 拍实测已跌至 20% 但 10m 滑窗均值仍 >=85%（ufull）：必须判为滑窗残影走 +10m 唤醒解除，qa 后续 4 行 70m 完工而非 250m 串行；
        # 2) 同车道 2 行刚退 1 行：qa 原跑 a0+a1 吃满，a0 在 now-30 退出后剩早启 a1（退出后 3 拍 45%）：同样判残影，不把 card_cap 降成 1 永久串行；
        # 3) 对照：无近期退出的单任务（recent_end=None）与仅别机/shared_hist 记录不误判；退出后残余任务仍 >=85% 满 3 拍切回 False。
        now = self.hosts.now()
        self.assertFalse(self.m.uwin_stale_card_cap(
            [(now - 300 + i * 20, 96.0) for i in range(10)], [{"t0": now - 1200}], now, recent_end=None))
        self.assertTrue(self.m.uwin_stale_card_cap(
            [(now - 300 + i * 20, 98.0) for i in range(10)] + [(now - 20, 20.0), (now - 10, 20.0), (now - 5, 20.0)],
            [{"t0": now - 1200}], now, recent_end=now - 30))
        self.assertFalse(self.m.uwin_stale_card_cap(
            [(now - 300 + i * 20, 98.0) for i in range(10)] + [(now - 20, 95.0), (now - 10, 96.0), (now - 5, 94.0)],
            [{"t0": now - 1200}], now, recent_end=now - 30))

        self.cards(40960)
        q, = self.hosts.queues({"qa": ["# labmon: par=4",
                                       "a1|true   # vram=2 est_min=21",
                                       "a2|true   # vram=2 est_min=60",
                                       "a3|true   # vram=2 est_min=60",
                                       "a4|true   # vram=2 est_min=60",
                                       "a5|true   # vram=2 est_min=60"]}, "pa")
        rows = self.m.list_jobs(q)
        os.makedirs(q["state"], exist_ok=True)
        self.w.qlists[q["key"]] = (None, [(n, self.m.hints(c)) for n, c in rows])
        self.w.running = {
            self.m.run_key(q, "a1"): {
                "key": self.m.run_key(q, "a1"), "kind": "queue", "q": q, "name": "a1", "project": "pa",
                "t0": now - 1200, "est_min": 30.0, "gpus": ["GPU-a"], "ngpu": 1,
                "est": {"ram": 1.0, "vram": 2.0, "cpus": 1}, "use": {}, "tag": None, "excl": None,
            }
        }
        self.w.ufull = {"GPU-a"}
        self.w.uwin = {"GPU-a": [(now - 360 + i * 20, 99.0) for i in range(16)] + [(now - 20, 20.0), (now - 10, 20.0), (now - 5, 20.0)]}
        reqs = [self.m.queue_req(q, self.m.job_of(n, cmd)) for n, cmd in rows[1:]]
        for r in reqs:
            self.w.prep(r, now, {})

        self._assert_recent_exit_by_host(now, q, reqs)

    def _assert_recent_exit_by_host(self, now, q, reqs):
        # 仅有别机或 shared_hist 记录时，不误算成本机 recent_end（保持非残影）
        self.w.hist = [
            usage_row("other_host_b0", "pb", now - 600, now - 30, host="p2", gpus=["GPU-a"], cards=1.0),
            dict(usage_row("shared_b0", "pb", now - 600, now - 30, host=self.w.host, gpus=["GPU-a"], cards=1.0), shared_hist=True),
        ]
        self.w.plan_key = None
        self.w.forecast([q], reqs, {}, now, self.m.POLICY)
        ends_no_local = sorted(round((self.w.starts[(self.m.run_key(q, n), n)] - now) / 60) for n in ("a2", "a3", "a4", "a5"))
        self.assertEqual(ends_no_local, [10, 70, 130, 190])

        # 场景 1（异车道共卡重任务 b0 在本机刚退出，且使用 HistRows 验证逆序扫描 + 提前 break）：+10m 开始加行，绝不 250m 串行
        hr = self.m.HistRows([
            usage_row("old_run", "pb", now - 7200, now - 3600, host=self.w.host, gpus=["GPU-a"], cards=1.0),
            usage_row("b0", "pb", now - 600, now - 30, host=self.w.host, gpus=["GPU-a"], cards=1.0),
        ])
        self.w.hist = hr
        self.w.forecast([q], reqs, {}, now + 1, self.m.POLICY)
        starts_co = {n: round((self.w.starts[(self.m.run_key(q, n), n)] - now) / 60) for n in ("a2", "a3", "a4", "a5")}
        self.assertEqual(starts_co, {"a2": 10, "a3": 11, "a4": 12, "a5": 13})

        # 场景 2（同车道 2 行刚退 1 行 a0，退出后 3 拍 45%）：同样识别滑窗残影，从 +10m 开始逐分钟加行
        self.w.uwin = {"GPU-a": [(now - 300 + i * 20, 99.0) for i in range(14)] + [(now - 20, 45.0), (now - 10, 45.0), (now - 5, 45.0)]}
        self.w.hist = self.m.HistRows([usage_row("a0", "pa", now - 1200, now - 30, host=self.w.host, gpus=["GPU-a"], cards=0.5)])
        self.w.plan_key = None
        self.w.forecast([q], reqs, {}, now + 2, self.m.POLICY)
        starts_same = {n: round((self.w.starts[(self.m.run_key(q, n), n)] - now) / 60) for n in ("a2", "a3", "a4", "a5")}
        self.assertEqual(starts_same, {"a2": 10, "a3": 11, "a4": 12, "a5": 13})

    def test_shared_ext_cards_matches_same_list_and_vram_fallback(self):
        # #877 预审 P2 回归（459e72c 必失败）：
        # 1) 同项目 heavy4.txt（4 卡整机独占）与 light1.txt（1 卡 2G）均含同名任务 eval_s1，
        #    同伴机 p2 同时跑着两份 eval_s1 时，light1.txt 的 ext 必须按 same_list 精确匹配自身而非错配成 4.0 卡；
        # 2) 同伴在跑任务缺 est 时回退顶层 vram；若 est 与顶层 vram 均缺失且无 excl 但占卡，保持 3 元组交由 backlog_sched 按 def_cards 兜底（绝不误算 0.0 卡）。
        now = self.hosts.now()
        self.cards(40960)
        q_heavy, q_light = self.hosts.queues({
            "heavy4": ["# labmon: par=2", "eval_s1|true   # vram=30 exclusive=host est_min=60", "h2|true   # vram=30 exclusive=host est_min=60"],
            "light1": ["# labmon: par=2", "eval_s1|true   # vram=4 est_min=60", "l2|true   # vram=4 est_min=60", "l3|true   # vram=4 est_min=60"],
        }, "pa")
        for q in (q_heavy, q_light):
            q["shared"] = "a100"
            os.makedirs(q["state"], exist_ok=True)
            rows = self.m.list_jobs(q)
            self.w.qlists[q["key"]] = (None, [(n, self.m.hints(c)) for n, c in rows])
            (Path(q["state"]) / "current").write_text("eval_s1 999 2026-12-08 00:00:00 z2 a1 t%d\n" % int(now - 60))
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pa": "alice"}, "pw": {"alice": 1.0},
               "pool": "a100", "pool_hosts": ["t", "z2"], "claim": [{"pool": "a100", "projects": None}]}
        p2_gpus = [{"i": i, "uuid": "GPU-p%d" % i, "total": 40960.0, "free": 10000.0} for i in range(4)]

        def run_with_peer_running(running_list):
            self.w.peer_st = {"z2": {
                "t": now, "caps": list(self.m.CAPS), "shared_pools": ["a100"], "shared_scope": {"a100": None},
                "shared_lists": [], "info": {"gpus": p2_gpus}, "running": [dict(j, attempt=1) for j in running_list],
                "shared_room": {"cards": [[i, 40960.0, 40960.0, ""] for i in range(4)], "ng": 4, "cap": 16.0, "cpu": 16.0, "mem": None, "tags": {}, "jobs": []},
            }}
            self.w.peer_ends = {"z2": {("pa", "eval_s1"): now + 3600}}
            self.w.plan_key = None
            with mock.patch.object(self.m.forecast, "backlog_sched", wraps=self.m.backlog_sched) as solve:
                self.w.forecast([q_heavy, q_light], [], {}, now, pol)
            lists_in = {L["key"]: L for L in solve.call_args.kwargs["lists"]}
            return lists_in[q_light["key"]]["run"]

        # 1) 同名任务：heavy4 排在前面（4 卡整机独占）、light1 在后（缺 est 但有顶层 vram=4.0 → 0.1 卡）
        run1 = run_with_peer_running([
            {"kind": "queue", "project": "pa", "name": "eval_s1", "root": q_heavy["root"], "queue": q_heavy["jobs"],
             "gpus": ["GPU-p0"], "excl": "host", "est": {"vram": 30.0}},
            {"kind": "queue", "project": "pa", "name": "eval_s1", "root": q_light["root"], "queue": q_light["jobs"],
             "gpus": ["GPU-p1"], "excl": None, "est": None, "vram": 4.0},
        ])
        self.assertEqual(len(run1), 1)
        self.assertEqual(len(run1[0]), 4)
        self.assertAlmostEqual(run1[0][3], 0.1, places=4)

        # 2) 缺 est 且缺顶层 vram、无 excl 但占卡：保持 3 元组交由 backlog_sched 按 def_cards 兜底，绝不误写 0.0 卡
        run2 = run_with_peer_running([
            {"kind": "queue", "project": "pa", "name": "eval_s1", "root": q_light["root"], "queue": q_light["jobs"],
             "gpus": ["GPU-p1"], "excl": None, "est": None},
        ])
        self.assertEqual(len(run2), 1)
        self.assertEqual(len(run2[0]), 3, run2)

    def test_plan_key_peer_contention_refresh_and_no_thrashing(self):
        # 修复 3（正负双向断言，旧代码必失败）：
        # 正向：同伴机竞争方跑完（即使第三人仍在跑使 contended_now 不变）、
        #       同伴写 usage.jsonl 改变份额（不改本机 durs_key）、或跨机时钟偏差 t1 > now 写入 DecayAcc.late，竞争结束即时刷新，历史份额合并刷新；
        # 负向：稳态下同伴无估时滚动 end、超时滚动 overrun_left、c_spans 增长、时间推进半衰期衰减、池外主机写 usage.jsonl、
        #       重建普通 list self.hist，plan_key 100% 恒等，绝不打穿缓存。
        now = 1_700_000_000.0
        self.cards(40960)
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pa": "alice", "pb": "bob", "pc": "carol"},
               "pw": {"alice": 1.0, "bob": 1.0, "carol": 1.0}, "pool": "a100", "pool_hosts": ["t", "p2"]}
        reqs = [self.req(key="slot:a", project="pa", name="a1", ngpu=1, vram=20.0, est_min=30)]
        # 初始：同伴 p2 上 Bob 跑着 1 条确定估时任务 + 1 条无估时任务，Carol 跑着 1 条任务（保持 contended_now=True）
        self.w.peer_by = {"p2": [
            ("pb", 1.0, now - 600, now + 1800, [[now - 600, now]]),
            ("pb", 0.5, now - 300, now + 1800, [[now - 300, now]]),
            ("pc", 1.0, now - 600, now + 3600, [[now - 600, now]]),
        ]}
        self.w.peer_st = {"p2": {
            "t": now,
            "running": [
                {"project": "pb", "name": "b_fixed", "t0": now - 600, "gpus": ["GPU-p0"], "hold": False, "est_min": 40.0},
                {"project": "pb", "name": "b_unk", "t0": now - 300, "gpus": ["GPU-p1"], "hold": False, "est_min": None},
                {"project": "pc", "name": "c_run", "t0": now - 600, "gpus": ["GPU-p2"], "hold": False, "est_min": 70.0},
            ],
            "share": {"wait": [], "run": self.w.peer_by["p2"]},
        }}
        self.w.peer_ends = {"p2": {("pb", "b_fixed"): now + 1800, ("pb", "b_unk"): None, ("pc", "c_run"): now + 3600}}
        self.w.forecast([], reqs, {}, now, pol)
        k0 = self.w.plan_key
        t0_plan = self.w.plan["t"]

        # 负向 1：稳态推进 +15s，同伴无估时 b_unk 的 end 滚动（now+1815）、c_spans 增长、半衰期衰减、池外主机 x1 写 usage.jsonl、重建普通 list hist → plan_key 恒等
        self.w.peer_by["p2"] = [
            ("pb", 1.0, now - 600, now + 1800, [[now - 600, now + 15]]),
            ("pb", 0.5, now - 300, now + 1815, [[now - 300, now + 15]]),
            ("pc", 1.0, now - 600, now + 3600, [[now - 600, now + 15]]),
        ]
        self.w.peer_st["p2"]["t"] = now + 15
        self.w.peer_st["p2"]["share"]["run"] = self.w.peer_by["p2"]
        self.w.hist = list(self.w.hist) + [usage_row("out1", "pb", now - 1200, now - 10, host="x1", cards=1.0)]
        self.w.forecast([], reqs, {}, now + 15, pol)
        self.assertEqual(self.w.plan_key, k0)
        self.assertEqual(self.w.plan["t"], t0_plan)

        self._assert_peer_changes_refresh_plan(now, reqs, pol, k0)

    def _assert_peer_changes_refresh_plan(self, now, reqs, pol, k0):
        # 正向 1：Bob 的 b_fixed 在 p2 跑完（contended_now 仍 True）→ peer_runs_plan_key 立刻变化并重推
        self.w.peer_by["p2"] = [
            ("pb", 0.5, now - 300, now + 1830, [[now - 300, now + 30]]),
            ("pc", 1.0, now - 600, now + 3600, [[now - 600, now + 30]]),
        ]
        self.w.peer_st["p2"]["running"] = [j for j in self.w.peer_st["p2"]["running"] if j["name"] != "b_fixed"]
        self.w.peer_st["p2"]["share"]["run"] = self.w.peer_by["p2"]
        self.w.forecast([], reqs, {}, now + 30, pol)
        k1 = self.w.plan_key
        self.assertNotEqual(k1, k0)
        self.assertEqual(self.w.plan["t"], now + 30)

        # 正向 2：池内同伴新增已完成记录，历史份额等到刷新窗口
        self.w.hist = list(self.w.hist) + [usage_row("b_done", "pb", now - 600, now + 25, host="p2", cards=1.0, c_spans=[[now - 600, now + 25]])]
        self.w.forecast([], reqs, {}, now + 40, pol)
        self.assertEqual(self.w.plan_key, k1)
        self.assertEqual(self.w.forecast_diag["reason"], "soft_throttled")

        # 正向 3：跨机时钟偏差（同伴记录 t1 > now 写入 DecayAcc.late）→ 合并到同一轮
        self.w.hist = list(self.w.hist) + [usage_row("b_skew", "pb", now - 100, now + 600, host="p2", cards=1.0, c_spans=[[now - 100, now + 600]])]
        self.w.forecast([], reqs, {}, now + 45, pol)
        self.assertEqual(self.w.plan_key, k1)
        self.w.forecast([], reqs, {}, now + 90, pol)
        k3 = self.w.plan_key
        self.assertNotEqual(k3, k1)

        # 负向 2：再次稳态推进 +15s（含 late 存在、半衰期继续衰减）→ 命中缓存零打穿
        self.w.forecast([], reqs, {}, now + 105, pol)
        self.assertEqual(self.w.plan_key, k3)
        self.assertEqual(self.w.plan["t"], now + 90)

    def test_simulate_card_cap_worst_case_perf(self):
        # 8 卡机 × 10 条并行清单 × 20 行（200 行），8 卡全带 card_cap=1（前 10 分钟内依次清空）：验证全部排上且远低于预算
        now = 1_700_000_000.0
        init_jobs = [self._run_job("bg%d|r%d" % (i, i), "bg%d" % i, "r%d" % i, now - 300, now + 600 + i * 60,
                                   gpu="GPU-%s" % chr(ord("a") + i)) for i in range(8)]
        snap = self._snap(now, init_jobs, ncards=8)
        card_cap = {"GPU-%s" % chr(ord("a") + i): 1 for i in range(8)}
        qs = [{"key": "q%d" % i, "kind": "queue", "project": "p%d" % (i % 4), "allowed": None, "par": 4, "par_lvl": 0,
               "since": now + i, "jobs": [self._job("j%d_%d" % (i, j), 30.0, 8.0) for j in range(20)]}
              for i in range(10)]
        t0 = time.process_time()
        out, stuck = self.m.simulate(now, snap, qs, set(), card_cap=card_cap)
        took = time.process_time() - t0
        self.assertEqual(len(out), 200)
        self.assertEqual(stuck, {})
        self.assertLess(took, self.perf_limit(3.0), "200 行含 card_cap 推演耗时过长：%.3fs" % took)


class EtaP1ProcessorSharingAndReclaimTest(UnitBase, SmallTest):
    """Issue #920 阶段 P1：单机 simulate Processor-Sharing 动态加减速、统一 UTIL_FULL 算力门控与稳态回收事件。"""

    def _snap(self, now, jobs=(), ncards=1, *, cpu=16, room=128.0, lim=128.0, anon=4.0, kept=False, os_name="Linux", ram_off=None):
        cards = [{"i": i, "uuid": "G%d" % i, "total": 48000.0, "free": 48000.0, "keep": 0.0, "other": 0.0, "ka": False, "unacct_mb": 0.0} for i in range(ncards)]
        return {"cards": cards, "ngpus": ncards, "os": os_name, "room": room, "margin": 8.0, "limit": lim, "mem_anon": anon,
                "ram_shrink_off": ram_off, "cpu_cap": cpu, "cpu_room": float(cpu), "jobs": list(jobs), "ext": [], "gp": [], "cpu": None,
                "tags": {}, "holds": {}, "owner": set(), "unacct": set(), "unacct_info": {}, "who": "", "kept": kept, "cut": None, "brief": True, "gangs": {}, "gfirst": {}, "gholds": {}}

    def _job(self, name, dur, vram=10.0, ram=4.0, cpus=1, **kw):
        return dict({"name": name, "ngpu": 1, "vram": vram, "src": "提示值", "ram": ram, "ram_src": "提示值", "excl": None,
                     "cpus": cpus, "cpu_src": "提示值", "tag": None, "dur": dur, "durk": None, "cut": dur and dur * 1.2,
                     "hold": False, "deps": [], "deps_any": [], "gang": None, "cards": 0.25}, **kw)

    def _run(self, name, t0, t1, gpu="G0", vram_mb=10240.0, ram=4.0, cpu=1.0, **kw):
        return dict({"key": "r|" + name, "lane": "r", "name": name, "project": "pb", "t0": t0, "t1": t1,
                     "gpus": [gpu] if gpu else [], "vram": {gpu: vram_mb} if gpu else {}, "ram": ram, "cpu": cpu,
                     "excl": None, "tag": None, "hold": False, "ngpu": 1 if gpu else 0, "use": {}, "cards": 0.25}, **kw)

    def test_default_forecast_horizon(self):
        now = int(self.hosts.now())
        for count, expected in ((14, {}), (32, {"q": "推演到 30 天后还没轮到"})):
            with self.subTest(count=count):
                q = dict(key="q", kind="queue", project="pa", allowed=None, since=now, par=1,
                         jobs=[self._job(str(i), 24 * 60) for i in range(count)])
                out, stuck = self.m.simulate(now, self._snap(now), [q], set())
                self.assertEqual(stuck, expected)
                # 第 30 天整仍可开跑，下一行才超出视界。
                self.assertEqual([e["t1"] for e in out], [now + (i + 1) * 86400 for i in range(min(count, 31))])

    def test_hi_ext_reg_caps_abnormal_dwell(self):
        now = int(self.hosts.now())
        reg = [now + 20 * 86400, [], 0, 0, 1]
        hi = self.m.forecast._hi_ext_reg(self._snap(now), reg, now)
        self.assertEqual(hi[0], now + 2 * self.m.common.EXT_DWELL_MAX_S)

    def test_ps_dynamic_speedup_slowdown_and_degenerate(self):
        now = 1_700_000_000.0
        dk2 = lambda k: {"min": 60.0 if k <= 1.5 else 120.0}
        cases = [
            # k=2->1 提速：短任务 +30m 退出，j1 前 30m 完 25%，余 75% 满速 45m -> 总 75m
            ("speedup_2_to_1", [self._run("short", now, now + 1800)],
             [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [self._job("j1", 60.0, durk=dk2)]}],
             {"j1": (0.0, 75.0)}),
            # k=1->2->1 减速再提速：j1 独占 30m(剩 50%)，+30m 拼入 short2(20m) 减速 20m(完 1/6 剩 1/3)，+50m 恢复满速 20m -> 总 70m
            ("slowdown_1_to_2_to_1", [],
             [{"key": "q1", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [self._job("j1", 60.0, durk=dk2)]},
              {"key": "q2", "kind": "queue", "project": "pb", "allowed": None, "since": now, "jobs": [self._job("s2", 20.0, deps=["dep30"])]}],
             {"j1": (0.0, 70.0), "s2": (30.0, 50.0)}),
            # solo util 饱和分摊（无 durk 差）：70%+70%=140%，u_s 同步减速至 14*1.4=19.6m 退出，u_l 余 46m 满速 -> 总 65.6m
            ("util_ps_saturation", [self._run("u_s", now, now + 840, util=70.0)],
             [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [self._job("u_l", 60.0, util=70.0)]}],
             {"u_l": (0.0, 65.6)}),
            # 无 durk 差且无 util：精确退化原行为
            ("degenerate_no_ps", [self._run("b0", now, now + 1800)],
             [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [self._job("j0", 60.0)]}],
             {"j0": (0.0, 60.0)}),
        ]
        for label, init_j, qs, exp in cases:
            with self.subTest(case=label):
                out, stuck = self.m.simulate(now, self._snap(now, init_j), qs, set(), ends={("pb", "dep30"): now + 1800})
                self.assertEqual(stuck, {})
                got = {e["name"]: (round((e["t0"] - now) / 60, 1), round((e["t1"] - now) / 60, 1)) for e in out}
                self.assertEqual(got, exp)

    def test_util_full_gate_and_cut_peer_guard(self):
        now = 1_700_000_000.0
        # 1) UTIL_FULL 唯一判定与 local_cards 同口径
        self.assertTrue(self.m.card_util_full([{"gpus": ["G0"], "util": 50}, {"gpus": ["G0"], "util": 40}], "G0"))
        self.assertFalse(self.m.card_util_full([{"gpus": ["G0"], "util": 50}, {"gpus": ["G0"], "util": 39}], "G0"))
        self.assertTrue(self.m.card_util_full((), "G0", live_util=self.m.UTIL_FULL_CLEAR, was_full=True))
        # 2) 真放行零分叉（P1-3）：par=1 独立车道在 util=92% 卡上，place/sim_snapshot/host_ready_wait/simulate 全部立即可跑
        s_hot = self._snap(now, [self._run("heavy", now, now + 3000, util=92.0)])
        x_p1 = dict(self._job("p1", 30.0, util=40.0), key="q1|p1", lane="q1", project="pa", allowed=None)
        self.assertIsNotNone(self.m.place(x_p1, dict(s_hot, jobs=list(s_hot["jobs"])), now)[0])
        sim_h = self.m.sim_snapshot(s_hot, None)
        self.assertIsNotNone(self.m.place(x_p1, dict(sim_h, jobs=list(sim_h["jobs"])), now)[0])
        self.assertEqual(self.m.host_ready_wait(sim_h, x_p1, now), (0, 0.0))
        out_p1, _ = self.m.simulate(now, s_hot, [{"key": "q1", "kind": "queue", "project": "pa", "par": 1, "allowed": None, "since": now, "jobs": [self._job("p1", 30.0, util=40.0)]}], set())
        self.assertEqual(round((out_p1[0]["t0"] - now) / 60), 0)
        # 3) 并行加行对齐 par_gate：同车道 q 已在卡 0 跑 heavy(util=90%)，par=2 加行单卡拦至 +30m 报 static_cap:card_cap，双卡直接落空卡 G1
        rs = {}
        j_q = self._run("heavy", now, now + 1800, util=90.0, lane="q")
        q_par2 = [{"key": "q", "kind": "queue", "project": "pa", "par": 2, "allowed": None, "since": now, "jobs": [self._job("j1", 30.0, util=40.0)]}]
        out1, _ = self.m.simulate(now, self._snap(now, [j_q]), q_par2, set(), reasons=rs)
        self.assertEqual(round((out1[0]["t0"] - now) / 60), 30)
        self.assertTrue(any(r["k"] == "static_cap" and r.get("sub") == "card_cap" for r in rs.get("q") or ()))
        out2, _ = self.m.simulate(now, self._snap(now, [j_q], ncards=2), q_par2, set())
        self.assertEqual((round((out2[0]["t0"] - now) / 60), out2[0]["gpus"]), (0, ["G1"]))
        # 4) cut 复审：卡上在跑任务剩 50m（单 50m/双 100m），cut=+70m 时短任务 10m 拼入会拖超 70m -> t=0 拦截；cut=+55m 拒放报 host_cut
        dk = lambda k: {"min": 50.0 if k <= 1.5 else 100.0}
        out_c, _ = self.m.simulate(now, self._snap(now, [self._run("run_a", now, now + 3000, durk=dk, _dur1=50.0)]),
                                   [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [self._job("j_sh", 10.0, cut=12.0)]}],
                                   set(), cut=(now + 4200, True))
        self.assertEqual(round((out_c[0]["t0"] - now) / 60), 50)
        rs_c = {}
        out_c2, _ = self.m.simulate(now, self._snap(now, [self._run("run_a", now, now + 3000, durk=dk, _dur1=50.0)]),
                                    [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [self._job("j_sh", 10.0, cut=12.0)]}],
                                    set(), cut=(now + 3300, True), reasons=rs_c)
        self.assertEqual(out_c2, [])
        self.assertTrue(any(r["k"] == "host_cut" for r in rs_c.get("q") or ()))

    def test_reclaim_events_cpu_ram_vram_and_conservative_guards(self):
        now = 1_700_000_000.0
        # 1) cpu_warm：在跑 8 核且 pks=[[t, 1.5]]、pk0=now-60 -> +120s 回收至 1.5 核，排队 4 核纯 CPU 提前在 +120s 放行；无 pks 须等 +3600s
        j_cpu = self._run("c0", now - 60, now + 3600, gpu=None, cpu=8.0, use={"pk0": now - 60, "pks": [[now - 10, 1.5]], "cores": 1.5, "t": now})
        q_cpu = [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [self._job("c1", 20.0, ngpu=0, vram=0.0, cpus=4)]}]
        out_c, _ = self.m.simulate(now, self._snap(now, [j_cpu], cpu=8), q_cpu, set())
        self.assertEqual(round(out_c[0]["t0"] - now), 120)
        out_cn, _ = self.m.simulate(now, self._snap(now, [self._run("c0", now - 60, now + 3600, gpu=None, cpu=8.0)], cpu=8), q_cpu, set())
        self.assertEqual(round(out_cn[0]["t0"] - now), 3600)
        # 2) ram_acct：手写 ram=64 实测峰 8 GiB -> 满 30m 缩至 16 GiB，后续 64 GiB +20m 放行；借用机(kept=True)不乐观释放
        j_ram = self._run("r0", now - 600, now + 7200, ram=64.0, ram_src="提示值",
                          use={"ram": 8.0, "ram_peak": 8.0, "ram_pk0": now - 600, "ram_peak_t": now - 600, "t": now})
        q_ram = [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [self._job("r1", 20.0, ram=64.0)]}]
        out_r, _ = self.m.simulate(now, self._snap(now, [j_ram], room=100.0, lim=128.0, anon=20.0), q_ram, set())
        self.assertEqual(round((out_r[0]["t0"] - now) / 60), 20)
        out_rk, _ = self.m.simulate(now, self._snap(now, [j_ram], room=100.0, lim=128.0, anon=20.0, kept=True), q_ram, set())
        self.assertEqual(round((out_rk[0]["t0"] - now) / 60), 120)
        # 3) vram_release：v_off=now-60 且 vrel_ok=True -> +120s 释放；vrel_ok=False 保守等到 +60m；v_off 已过窗口(P2-1)绝不落入 tail_min 编造未来事件
        j_vr = self._run("v0", now - 600, now + 3600, vram_mb=40000.0, util=95.0, vrel_ok=True, use={"v_off": now - 60, "t": now})
        q_vr = [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [self._job("v1", 20.0, vram=40.0)]}]
        out_v, _ = self.m.simulate(now, self._snap(now, [j_vr]), q_vr, set())
        self.assertEqual(round(out_v[0]["t0"] - now), 120)
        out_vn, _ = self.m.simulate(now, self._snap(now, [dict(j_vr, vrel_ok=False)]), q_vr, set())
        self.assertEqual(round(out_vn[0]["t0"] - now), 3600)
        j_old_off = self._run("v_old", now - 600, now + 3600, vram_mb=40000.0, use={"v_off": now - 300, "t": now})
        self.assertEqual(self.m.job_reclaim_events(j_old_off, now, self._snap(now, [j_old_off]), vrel_ok=True, tail_min=20.0, end_t=now + 3600), [])

    def test_live_ps_syncs_deps_and_barrier_backfill_ps_guard(self):
        now = 1_700_000_000.0
        # 1) P2-4860595451：在跑任务 r0(util=60%, 剩 60m) 被 +2m 拼入的 co(util=60%, 30m) 拖至 +66m，下游 dep1 须同步推迟到 +66m
        j_r0 = self._run("r0", now, now + 3600, util=60.0)
        q_dep = [
            {"key": "q1", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [self._job("co", 30.0, util=60.0, deps=["pa/d2"])]},
            {"key": "q2", "kind": "queue", "project": "pc", "allowed": None, "since": now, "jobs": [self._job("dep1", 10.0, deps=["pb/r0"])]},
        ]
        o_dep, _ = self.m.simulate(now, self._snap(now, [j_r0]), q_dep, set(), ends={("pa", "d2"): now + 120, ("pb", "r0"): now + 3600})
        self.assertEqual({e["name"]: round((e["t0"] - now) / 60, 1) for e in o_dep}, {"co": 2.0, "dep1": 66.0})
        # 2) P2-4860595503：单机屏障回填 PS 防拖慢（拖慢同伴 + 拖慢自身 durk(2) 均拦截，双卡机自动改落空卡 G1）
        pol = dict(self.m.POLICY, own={"pa": "ua", "pb": "ub"}, pw={})
        j_a = self._run("run_a", now, now + 1800, vram_mb=15000.0, util=70.0)
        q_big = {"key": "qb", "kind": "queue", "project": "pa", "allowed": None, "since": now - 3600, "jobs": [self._job("big", 30.0, vram=40.0)]}
        q_bf = {"key": "qs", "kind": "queue", "project": "pb", "allowed": None, "since": now - 600, "jobs": [self._job("s_bf", 5.0, vram=10.0, util=70.0)]}
        o_b1, _ = self.m.simulate(now, self._snap(now, [j_a]), [q_big, q_bf], set(), pol=pol, use={"pb": 20.0}, cuse={"pb": 20.0})
        m_b1 = {e["name"]: round((e["t0"] - now) / 60, 1) for e in o_b1}
        self.assertEqual(m_b1["big"], 30.0)
        self.assertGreaterEqual(m_b1["s_bf"], 60.0)
        j_b = self._run("run_b", now, now + 1800, gpu="G1", vram_mb=20000.0)
        o_b2, _ = self.m.simulate(now, self._snap(now, [j_a, j_b], ncards=2), [q_big, q_bf], set(), pol=pol, use={"pb": 20.0}, cuse={"pb": 20.0})
        by_b2 = {e["name"]: (round((e["t0"] - now) / 60, 1), e["gpus"]) for e in o_b2}
        self.assertEqual((by_b2["s_bf"], by_b2["big"][0]), ((0.0, ["G1"]), 30.0))
        dk_s = lambda k: {"min": 20.0 if k <= 1.5 else 40.0}
        q_self = {"key": "qs", "kind": "queue", "project": "pb", "allowed": None, "since": now - 600, "jobs": [self._job("s_self", 20.0, vram=10.0, durk=dk_s)]}
        o_bs, _ = self.m.simulate(now, self._snap(now, [self._run("run_a", now, now + 1800, vram_mb=15000.0)]), [q_big, q_self], set(), pol=pol, use={"pb": 20.0}, cuse={"pb": 20.0})
        self.assertEqual(round((next(e for e in o_bs if e["name"] == "big")["t0"] - now) / 60, 1), 30.0)

    def test_circuit_breaker_shadow_isolation_live_out_and_lt1_ps(self):
        now = 1_700_000_000.0
        # 1) P1-4860992190：外层先放行 2 个同卡 PS 任务(_ea_i=0,1)，高优 big 触发 shadow() 递归且内层发生 PS 重算 -> 零 IndexError 且外层不写串
        pol = dict(self.m.POLICY, own={"pa": "ua", "pb": "ub", "pc": "uc"}, pw={})
        q_p = [
            {"key": "q1", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [self._job("p1", 20.0, vram=10.0, util=70.0)]},
            {"key": "q2", "kind": "queue", "project": "pa", "allowed": None, "since": now + 1, "jobs": [self._job("p2", 40.0, vram=10.0, util=70.0)]},
            {"key": "q3", "kind": "queue", "project": "pb", "allowed": None, "since": now - 3600, "jobs": [self._job("big", 10.0, vram=40.0)]},
            {"key": "q4", "kind": "queue", "project": "pc", "allowed": None, "since": now, "jobs": [self._job("bf", 5.0, vram=10.0)]},
        ]
        o_sh, st_sh = self.m.simulate(now, self._snap(now, []), q_p, set(), pol=pol, use={"pa": 0.0, "pb": 10.0, "pc": 20.0}, cuse={"pa": 0.0, "pb": 10.0, "pc": 20.0})
        self.assertEqual((len(o_sh), st_sh), (4, {}))
        m_sh = {e["name"]: (round((e["t0"] - now) / 60, 1), round((e["t1"] - now) / 60, 1)) for e in o_sh}
        self.assertEqual(m_sh["p1"], (0.0, 28.0))
        self.assertEqual(m_sh["p2"], (0.0, 48.0))
        self.assertEqual(m_sh["big"][0], 48.0)
        # 2) P2-4860992168：Worker.forecast() 运行行 PS 减速回传至 plan、self.ends 与 shared_room（且不污染 self.running）
        w, t0, rt = self.w, self.hosts.now(), self.d / "p_live"
        (rt / "jobs").mkdir(parents=True)
        (rt / "jobs" / "loc.txt").write_text("co|true   # vram=10 est_min=30\n", encoding="utf-8")
        (rt / "jobs" / "sh.txt").write_text("sh1|true   # vram=10 est_min=10\n", encoding="utf-8")
        q_loc = self.m.load_queue({"_slug": "ql", "root": str(rt), "jobs": "jobs/loc.txt", "project": "pa"})
        q_sh = dict(self.m.load_queue({"_slug": "qs", "root": str(rt), "jobs": "jobs/sh.txt", "project": "pb"}), shared="pool1")
        for qx in (q_loc, q_sh):
            os.makedirs(qx["state"], exist_ok=True)
        w.info = {"os": "linux", "gpus": [{"i": 0, "uuid": "G0", "name": "A6000", "total": 49140.0, "used": 15000.0, "free": 34140.0, "util": 60.0}],
                  "mem": {"limit": 128.0, "anon": 16.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs"}
        w.hist = [usage_row("r_s1", "pa", t0 - 9000, t0 - 5400, v_back=0, v_tail=20.0, gpus=["G0"]),
                  usage_row("r_s2", "pa", t0 - 8000, t0 - 4400, v_back=0, v_tail=20.0, gpus=["G0"]),
                  usage_row("co_s1", "pa", t0 - 5000, t0 - 3200, vram_peak=10240.0, ram_peak=4.0, gpu_util=60.0, gpus=["G0"])]
        w.running["r0"] = {"key": "r0", "kind": "queue", "project": "pa", "name": "r_s3", "t0": t0, "gpus": ["G0"], "ngpu": 1,
                           "est": {"vram": 15.0, "ram": 4.0, "cpus": 2, "src": "实测", "ram_src": "实测", "cpu_src": "实测", "util": 60.0},
                           "use": {"vram_by": {"G0": 15000.0}, "t": t0}}
        w.run_end = lambda j, t, **kw: t0 + 3600.0
        w.queue_durs([q_loc, q_sh])
        req_co = self.m.queue_req(q_loc, dict(w.qlists[q_loc["key"]][1][0][1], name="co", cmd="true"))
        w.prep(req_co, t0, {})
        w.shared_peers = lambda q: {"t": {"take": True}}
        w.forecast([q_loc, q_sh], [req_co], {}, t0, self.m.POLICY)
        self.assertEqual(round((w.ends[("pa", "r_s3")] - t0) / 60, 1), 66.0)
        plan_r = [j for ln in w.plan["lanes"] for j in ln["jobs"] if j["name"] == "r_s3"][0]
        self.assertEqual((round((plan_r["t1"] - t0) / 60, 1), round((w.shv["jobs"][0][1] - t0) / 60, 1)), (66.0, 66.0))
        self.assertEqual(round((w.shv["reclaim"]["0"][0][0] - t0) / 60, 1), 49.0)
        # 3) P2-4860992212：durk(2)=30 < durk(1)=60（倍率 0.5 < 1），短任务 +10m 退出后继续推钟结算 -> 50.0m 而非 30.0m
        dk_lt1 = lambda k: {"min": 60.0 if k <= 1.5 else 30.0}
        o_lt, _ = self.m.simulate(now, self._snap(now, [self._run("short", now, now + 600)]),
                                  [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [self._job("fast", 60.0, durk=dk_lt1)]}], set())
        self.assertEqual(round((o_lt[0]["t1"] - now) / 60, 1), 50.0)

    def test_shared_room_ps_d0_prevents_double_scaling_in_backlog(self):
        # 复审回归 P1（#478）：shared_room 透传已结算 PS 结果 + ps_d0，经 backlog_sched 绝不二次缩放压低 t1/reclaim/ends
        w, t0, rt = self.w, self.hosts.now(), self.d / "p_d0"
        (rt / "jobs").mkdir(parents=True)
        (rt / "jobs" / "loc.txt").write_text("co_s2|true   # vram=10 est_min=30\n", encoding="utf-8")
        (rt / "jobs" / "sh.txt").write_text("sh1|true   # vram=10 est_min=10\n", encoding="utf-8")
        q_loc = self.m.load_queue({"_slug": "ql", "root": str(rt), "jobs": "jobs/loc.txt", "project": "pa"})
        q_sh = dict(self.m.load_queue({"_slug": "qs", "root": str(rt), "jobs": "jobs/sh.txt", "project": "pb"}), shared="pool1")
        for qx in (q_loc, q_sh):
            os.makedirs(qx["state"], exist_ok=True)
        w.info = {"os": "linux", "gpus": [{"i": 0, "uuid": "G0", "name": "A6000", "total": 49140.0, "used": 15000.0, "free": 34140.0, "util": 60.0}],
                  "mem": {"limit": 128.0, "anon": 16.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs"}
        w.hist = [usage_row("r_s1", "pa", t0 - 9000, t0 - 5400, v_back=0, v_tail=20.0, gpus=["G0"]),
                  usage_row("r_s2", "pa", t0 - 8000, t0 - 4400, v_back=0, v_tail=20.0, gpus=["G0"]),
                  usage_row("co_s1", "pa", t0 - 5000, t0 - 3200, vram_peak=10240.0, ram_peak=4.0, gpu_util=60.0, gpus=["G0"])]
        w.running["r0"] = {"key": "r0", "kind": "queue", "project": "pa", "name": "r_s3", "t0": t0, "gpus": ["G0"], "ngpu": 1,
                           "est": {"vram": 15.0, "ram": 4.0, "cpus": 2, "src": "实测", "ram_src": "实测", "cpu_src": "实测", "util": 60.0},
                           "use": {"vram_by": {"G0": 15000.0}, "t": t0}}
        w.run_end = lambda j, t, **kw: t0 + 3600.0
        w.queue_durs([q_loc, q_sh])
        req_co = self.m.queue_req(q_loc, dict(w.qlists[q_loc["key"]][1][0][1], name="co_s2", cmd="true"))
        w.prep(req_co, t0, {})
        w.shared_peers = lambda q: {"t": {"take": True}}
        w.forecast([q_loc, q_sh], [req_co], {}, t0, self.m.POLICY)
        self.assertEqual(w.shv.get("ps_d0"), {"0": 3600, "1": 1800})
        # 1) 真实 w.shv 喂入 backlog_sched：co_s2 于 36m 退出后，r_s3 保持 66.0m、vram 回收保持 49.0m（绝非二次缩放为 61.0m / 44.0m）
        o_bl1, _ = self.m.backlog_sched(t0, [
            {"key": "q_dep", "project": "pc", "par": 1, "since": t0, "run": [], "hosts": ["t"], "jobs": [self._job("dep_r", 10.0, vram=10.0, deps=["pa/r_s3"])]},
            {"key": "q_big", "project": "pd", "par": 1, "since": t0, "run": [], "hosts": ["t"], "jobs": [self._job("big_v", 10.0, vram=35.0)]},
        ], {"t": w.shv}, ends={("pa", "r_s3"): w.ends[("pa", "r_s3")]})
        m_bl1 = {e["name"]: round((e["t0"] - t0) / 60, 1) for e in o_bl1}
        self.assertEqual((m_bl1["dep_r"], m_bl1["big_v"]), (66.0, 49.0))
        # 2) 双在跑任务（零本机排队 book=[]）：r0(60m, 60%) + r1(10m, 60%) -> w.ends=51.67m，经 w.shv 进 backlog_sched 后仍保持 51.67m（绝非 44.72m）
        w.running["r1"] = {"key": "r1", "kind": "queue", "project": "pb", "name": "peer10", "t0": t0, "gpus": ["G0"], "ngpu": 1,
                           "est": {"vram": 10.0, "ram": 4.0, "cpus": 2, "src": "实测", "ram_src": "实测", "cpu_src": "实测", "util": 60.0},
                           "use": {"vram_by": {"G0": 10000.0}, "t": t0}}
        w.run_end = lambda j, t, **kw: t0 + (3600.0 if j["name"] == "r_s3" else 600.0)
        w.forecast([q_sh], [], {}, t0, self.m.POLICY)
        self.assertAlmostEqual((w.ends[("pa", "r_s3")] - t0) / 60, 51.67, places=1)
        o_bl2, _ = self.m.backlog_sched(t0, [
            {"key": "q_dep", "project": "pc", "par": 1, "since": t0, "run": [], "hosts": ["t"], "jobs": [self._job("dep2", 10.0, vram=10.0, deps=["pa/r_s3"])]},
        ], {"t": w.shv}, ends={("pa", "r_s3"): w.ends[("pa", "r_s3")]})
        self.assertAlmostEqual((o_bl2[0]["t0"] - t0) / 60, 51.67, places=1)

    def test_recut_on_fallback_card_after_ps_peer_exclusion(self):
        # Round 3 P2（4861678695）：G0 因拖慢既有任务触发换卡到 G1，G1 已有 2 任务且 durk(3)=100 > cut=70 -> 必须重新校验自身动态 cut 拒放报 host_cut
        now = 1_700_000_000.0
        dk_a = lambda k: {"min": 50.0 if k <= 1.5 else 100.0}
        dk_j = lambda k: {"min": 20.0 if k <= 2.5 else 100.0, "cut": 24.0 if k <= 2.5 else 100.0}
        init_j = [
            self._run("run_a", now, now + 3000, gpu="G0", vram_mb=10000.0, durk=dk_a, _dur1=50.0),
            self._run("b1", now, now + 4800, gpu="G1", vram_mb=10000.0),
            self._run("b2", now, now + 4800, gpu="G1", vram_mb=10000.0),
        ]
        rs = {}
        out, _ = self.m.simulate(now, self._snap(now, init_j, ncards=2),
                                 [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now,
                                   "jobs": [self._job("j_co", 20.0, vram=10.0, durk=dk_j, cut=24.0)]}],
                                 set(), cut=(now + 4200, True), reasons=rs)
        self.assertEqual(out, [])
        self.assertTrue(any(r["k"] == "host_cut" for r in rs.get("q") or ()))

    def test_round4_live_out_sync_and_borrow_kept_reclaim_guard(self):
        # Round 4 P2（4866544558 + 4866544564）：共享积压 PS 调整回传本机 plan/ends/依赖收敛 + 借用机显存禁回收跨机对齐
        w, t0, rt = self.w, self.hosts.now(), self.d / "p_r4"
        (rt / "jobs").mkdir(parents=True)
        (rt / "jobs" / "loc.txt").write_text("j_dep|true   # vram=10 est_min=20 after=r_run\n", encoding="utf-8")
        (rt / "jobs" / "sh.txt").write_text("sh_co|true   # vram=10 est_min=30\n", encoding="utf-8")
        q_loc = self.m.load_queue({"_slug": "ql", "root": str(rt), "jobs": "jobs/loc.txt", "project": "pa"})
        q_sh = dict(self.m.load_queue({"_slug": "qs", "root": str(rt), "jobs": "jobs/sh.txt", "project": "pb"}), shared="pool1")
        for qx in (q_loc, q_sh):
            os.makedirs(qx["state"], exist_ok=True)
        w.info = {"os": "linux", "gpus": [{"i": 0, "uuid": "G0", "name": "A6000", "total": 49140.0, "used": 10000.0, "free": 39140.0, "util": 60.0}],
                  "mem": {"limit": 128.0, "anon": 16.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs"}
        w.hist = [usage_row("sh_co", "pb", t0 - 5000, t0 - 3200, vram_peak=10240.0, ram_peak=4.0, gpu_util=60.0, gpus=["G0"])]
        w.running["r0"] = {"key": "r0", "kind": "queue", "project": "pa", "name": "r_run", "t0": t0, "gpus": ["G0"], "ngpu": 1,
                           "est": {"vram": 10.0, "ram": 4.0, "cpus": 2, "src": "实测", "ram_src": "实测", "cpu_src": "实测", "util": 60.0},
                           "use": {"vram_by": {"G0": 10000.0}, "t": t0}}
        w.run_end = lambda j, t, **kw: t0 + 3600.0
        w.queue_durs([q_loc, q_sh])
        req_dep = self.m.queue_req(q_loc, dict(w.qlists[q_loc["key"]][1][0][1], name="j_dep", cmd="true"))
        w.prep(req_dep, t0, {})
        w.shared_peers = lambda q: {"t": {"take": True}}
        pol = dict(self.m.POLICY, pool="pool1")
        w.forecast([q_loc, q_sh], [req_dep], {}, t0, pol)
        # 1) P2-4866544558：共享 sh_co 拼入本机 r_run -> plan/ends/本机依赖 j_dep 同步收敛至 66.0m（无二次缩放）
        self.assertEqual(round((w.ends[("pa", "r_run")] - t0) / 60, 1), 66.0)
        plan_j = {j["name"]: (round((j["t0"] - t0) / 60, 1), round((j["t1"] - t0) / 60, 1))
                  for ln in w.plan["lanes"] for j in ln["jobs"]}
        self.assertEqual((plan_j["r_run"][1], plan_j["j_dep"][0], plan_j["sh_co"]), (66.0, 66.0, (0.0, 36.0)))
        self.assertEqual(w.shv.get("proj"), {"0": "pa", "1": "pa"})
        # 2) P2-4866544564：借用机（含 held=True 与 away 时 held=False/guest=True）snapshot->shared_room 透传 kept=True 禁显存回收
        w.running.clear()
        w.info["gpus"][0]["used"], w.info["gpus"][0]["free"] = 0.0, 49140.0
        sr_own = self.m.shared_room(self.m.sim_snapshot(w.snapshot({}, now=t0), None), [], t0, nrun=0)
        self.assertNotIn("kept", sr_own)
        j_vt = [dict(self._job("v1", 60.0, vram=40.0), v_tail=20.0), self._job("v2", 20.0, vram=40.0)]
        o_own, _ = self.m.backlog_sched(t0, [{"key": "q", "project": "pa", "par": 2, "since": t0, "run": [], "hosts": ["g"], "jobs": j_vt}], {"g": sr_own})
        self.assertEqual(round((o_own[1]["t0"] - t0) / 60, 1), 43.0)
        for keep_cfg in ({"vram": 0, "ram": 0, "cpu": 0, "hold": True}, {"vram": 0, "ram": 0, "cpu": 0, "hold": False}):
            w.ovr = [{"kind": "guest", "keep": keep_cfg}]
            snap_g = w.snapshot({}, now=t0)
            sim_g = self.m.sim_snapshot(snap_g, None)
            sr_g = self.m.shared_room(sim_g, [], t0, nrun=0)
            self.assertTrue(sr_g.get("kept"))
            self.assertNotEqual(self.m.room_key(sr_g), self.m.room_key(sr_own))
            o_sim, _ = self.m.simulate(t0, sim_g, [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": t0, "par": 2, "jobs": j_vt}], set())
            o_bl, _ = self.m.backlog_sched(t0, [{"key": "q", "project": "pa", "par": 2, "since": t0, "run": [], "hosts": ["g"], "jobs": j_vt}], {"g": sr_g})
            self.assertEqual((round((o_sim[1]["t0"] - t0) / 60, 1), round((o_bl[1]["t0"] - t0) / 60, 1)), (60.0, 60.0))

    def test_round5_nonmono_exit_clock_and_book_row_ps_sync(self):
        # Round 5 P2（4866799348 + 4866799345）：非单调 durk(1/2/3)=60/120/60 退出换档 + 空卡本机计划行 book PS 结算回传
        now = 1_700_000_000.0
        dk_nm = lambda k: {"min": 120.0 if 1.5 < k < 2.5 else 60.0}
        init_j = [self._run("e10", now, now + 600, gpu="G0", vram_mb=8000.0),
                  self._run("e90", now, now + 5400, gpu="G0", vram_mb=8000.0)]
        o_nm, _ = self.m.simulate(now, self._snap(now, init_j),
                                  [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now,
                                    "jobs": [self._job("j_nm", 60.0, vram=8.0, durk=dk_nm)]}], set())
        self.assertEqual(round((o_nm[0]["t1"] - now) / 60, 1), 100.0)
        # 2) 空卡本机 60m 计划行 loc60(60%) + 本机依赖 j_dep(after=loc60) + 共享 sh30(60%) + 共享大显存 big_v(40G)
        w, t0, rt = self.w, self.hosts.now(), self.d / "p_r5"
        (rt / "jobs").mkdir(parents=True)
        (rt / "jobs" / "loc.txt").write_text("loc60|true   # vram=10 est_min=60\nj_dep|true   # vram=4 est_min=20 after=loc60\n", encoding="utf-8")
        (rt / "jobs" / "sh1.txt").write_text("sh30|true   # vram=10 est_min=30\n", encoding="utf-8")
        (rt / "jobs" / "sh2.txt").write_text("big_v|true   # vram=40 est_min=10\n", encoding="utf-8")
        q_loc = self.m.load_queue({"_slug": "ql", "root": str(rt), "jobs": "jobs/loc.txt", "project": "pa"})
        q_s1 = dict(self.m.load_queue({"_slug": "qs1", "root": str(rt), "jobs": "jobs/sh1.txt", "project": "pb"}), shared="pool1")
        q_s2 = dict(self.m.load_queue({"_slug": "qs2", "root": str(rt), "jobs": "jobs/sh2.txt", "project": "pc"}), shared="pool1")
        for qx in (q_loc, q_s1, q_s2):
            os.makedirs(qx["state"], exist_ok=True)
        w.info = {"os": "linux", "gpus": [{"i": 0, "uuid": "G0", "name": "A6000", "total": 49140.0, "used": 0.0, "free": 49140.0, "util": 0.0}],
                  "mem": {"limit": 128.0, "anon": 16.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs"}
        w.hist = [usage_row("loc60", "pa", t0 - 9000, t0 - 5400, vram_peak=10240.0, ram_peak=4.0, gpu_util=60.0, gpus=["G0"]),
                  usage_row("sh30", "pb", t0 - 5000, t0 - 3200, vram_peak=10240.0, ram_peak=4.0, gpu_util=60.0, gpus=["G0"])]
        w.queue_durs([q_loc, q_s1, q_s2])
        req_l = self.m.queue_req(q_loc, dict(w.qlists[q_loc["key"]][1][0][1], name="loc60", cmd="true"))
        w.prep(req_l, t0, {})
        w.shared_peers = lambda q: {"t": {"take": True}}
        w.forecast([q_loc, q_s1, q_s2], [req_l], {}, t0, dict(self.m.POLICY, pool="pool1"))
        self.assertEqual(round((w.ends[("pa", "loc60")] - t0) / 60, 1), 66.0)
        pm = {j["name"]: (round((j["t0"] - t0) / 60, 1), round((j["t1"] - t0) / 60, 1))
              for ln in w.plan["lanes"] for j in ln["jobs"]}
        self.assertEqual((pm["loc60"], pm["j_dep"][0], pm["sh30"], pm["big_v"][0]), ((0.0, 66.0), 66.0, (0.0, 36.0), 66.0))

    def test_round6_backlog_ps_reschedules_serial_window_and_vram(self):
        # Round 6 P2（4866963763）：无 after= 的 par=1 串行第二行与本机大显存任务，必须随共享积压拖慢首行重排至 66.0m（绝非 60.0m）
        w, t0, rt = self.w, self.hosts.now(), self.d / "p_r6"
        (rt / "jobs").mkdir(parents=True)
        (rt / "jobs" / "loc.txt").write_text("loc60|true   # vram=10 est_min=60\nloc_next|true   # vram=4 est_min=20\n", encoding="utf-8")
        (rt / "jobs" / "big.txt").write_text("loc_big|true   # vram=40 est_min=10\n", encoding="utf-8")
        (rt / "jobs" / "sh.txt").write_text("sh30|true   # vram=10 est_min=30\n", encoding="utf-8")
        q_loc = self.m.load_queue({"_slug": "ql", "root": str(rt), "jobs": "jobs/loc.txt", "project": "pa"})
        q_big = self.m.load_queue({"_slug": "qb", "root": str(rt), "jobs": "jobs/big.txt", "project": "pc"})
        q_sh = dict(self.m.load_queue({"_slug": "qs", "root": str(rt), "jobs": "jobs/sh.txt", "project": "pb"}), shared="pool1")
        for qx in (q_loc, q_big, q_sh):
            os.makedirs(qx["state"], exist_ok=True)
        w.info = {"os": "linux", "gpus": [{"i": 0, "uuid": "G0", "name": "A6000", "total": 49140.0, "used": 0.0, "free": 49140.0, "util": 0.0}],
                  "mem": {"limit": 128.0, "anon": 16.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs"}
        w.hist = [usage_row("loc60", "pa", t0 - 9000, t0 - 5400, vram_peak=10240.0, ram_peak=4.0, gpu_util=60.0, gpus=["G0"]),
                  usage_row("sh30", "pb", t0 - 5000, t0 - 3200, vram_peak=10240.0, ram_peak=4.0, gpu_util=60.0, gpus=["G0"])]
        w.queue_durs([q_loc, q_big, q_sh])
        reqs = [self.m.queue_req(q_loc, dict(w.qlists[q_loc["key"]][1][0][1], name="loc60", cmd="true")),
                self.m.queue_req(q_big, dict(w.qlists[q_big["key"]][1][0][1], name="loc_big", cmd="true"))]
        for rq in reqs:
            w.prep(rq, t0, {})
        w.shared_peers = lambda q: {"t": {"take": True}}
        pol = dict(self.m.POLICY, pool="pool1")
        w.forecast([q_loc, q_big, q_sh], reqs, {}, t0, pol)
        pm = {j["name"]: (round((j["t0"] - t0) / 60, 1), round((j["t1"] - t0) / 60, 1))
              for ln in w.plan["lanes"] for j in ln["jobs"]}
        self.assertEqual((pm["loc60"], pm["loc_next"][0], pm["loc_big"][0], pm["sh30"]), ((0.0, 66.0), 66.0, 66.0, (0.0, 36.0)))
        # 幂等复验：清空 plan_key 重跑绝无二次缩放
        w.plan_key = None
        w.forecast([q_loc, q_big, q_sh], reqs, {}, t0, pol)
        pm2 = {j["name"]: (round((j["t0"] - t0) / 60, 1), round((j["t1"] - t0) / 60, 1))
               for ln in w.plan["lanes"] for j in ln["jobs"]}
        self.assertEqual(pm2, pm)

    def test_vrel_releases_card_cap_and_smemo_preserves_par_cpu_ram(self):
        # 熔断清盘（P2-4867122402）：中途/初始 vrel 同步释放 card_cap/_cc_init/smemo，但仍保持 par=1 槽位与 CPU/RAM 占用
        now = 1_700_000_000.0
        # 1) 单卡同车道 par=2/par_lvl=0：在跑行 +2m 触发 vram_release、+60m 结束；显存 30G+30G 下 cc=None 与 cc={"G0": 1} 均于 +2m 启动；
        #    显存 20G+20G 下 cc={"G0": 1} 在 t=0 被 card_cap 挡住、+2m 离卡即解除启动（绝不等到 +60m）
        r_mid = dict(self._run("r0", now - 600, now + 3600, gpu="G0", vram_mb=30000.0, ram=16.0, cpu=4.0),
                     lane="q", reclaim=[[now + 120, "vram", 0.0]])
        q_par2 = {"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 2, "par_lvl": 0,
                  "jobs": [self._job("j2", 20.0, vram=30.0, ram=8.0, cpus=2.0)]}
        for cc in (None, {"G0": 1}):
            o, _ = self.m.simulate(now, self._snap(now, [r_mid]), [q_par2], set(), card_cap=cc)
            self.assertEqual(round((o[0]["t0"] - now) / 60, 1), 2.0)
        r_fit = dict(r_mid, vram={"G0": 20000.0})
        q_fit = dict(q_par2, jobs=[self._job("j2", 20.0, vram=20.0, ram=8.0, cpus=2.0)])
        o_cc, _ = self.m.simulate(now, self._snap(now, [r_fit]), [q_fit], set(), card_cap={"G0": 1})
        self.assertEqual(round((o_cc[0]["t0"] - now) / 60, 1), 2.0)
        # 2) 初始即已 vrel=True：card_cap={"G0": 1} 不把它打成 _cc_init/card_n，par=2 下一行 +0m 立刻放行
        r_done = dict(self._run("r0", now - 600, now + 3600, gpu="G0", vram_mb=0.0, ram=16.0, cpu=4.0), lane="q", vrel=now - 60)
        o_init, _ = self.m.simulate(now, self._snap(now, [r_done]), [q_par2], set(), card_cap={"G0": 1})
        self.assertEqual(round((o_init[0]["t0"] - now) / 60, 1), 0.0)
        # 3) 保护性反例：vrel 离卡后仍必须继续占用 par=1 串行槽位、CPU（余 2 < 4）与 RAM（余 16 < 24），均等到 +60m
        q_par1 = dict(q_par2, par=1)
        o_p1, _ = self.m.simulate(now, self._snap(now, [r_done]), [q_par1], set(), card_cap={"G0": 1})
        o_cpu, _ = self.m.simulate(now, self._snap(now, [r_done], cpu=6.0),
                                   [{"key": "q2", "kind": "queue", "project": "pb", "allowed": None, "since": now,
                                     "jobs": [self._job("jcpu", 20.0, vram=10.0, cpus=4.0)]}], set())
        o_ram, _ = self.m.simulate(now, self._snap(now, [r_done], room=32.0),
                                   [{"key": "q3", "kind": "queue", "project": "pb", "allowed": None, "since": now,
                                     "jobs": [self._job("jram", 20.0, vram=10.0, ram=24.0)]}], set())
        self.assertEqual((round((o_p1[0]["t0"] - now) / 60, 1), round((o_cpu[0]["t0"] - now) / 60, 1),
                          round((o_ram[0]["t0"] - now) / 60, 1)), (60.0, 60.0, 60.0))
        # 4) shadow() 屏障预约对照：r_big(26G) 于 +2m 离卡 -> big(30G) 预约 +2m 挡住 fill(20G, 10m) t=0 回填，big +2m 先跑、fill +22m
        r_big = dict(self._run("rb", now - 600, now + 3600, gpu="G0", vram_mb=26000.0), lane="qb", reclaim=[[now + 120, "vram", 0.0]])
        o_sh, _ = self.m.simulate(now, self._snap(now, [r_big]), [
            {"key": "qa", "kind": "queue", "project": "pa", "allowed": None, "since": now - 3600, "jobs": [self._job("big", 20.0, vram=30.0)]},
            {"key": "qc", "kind": "queue", "project": "pc", "allowed": None, "since": now, "jobs": [self._job("fill", 10.0, vram=20.0)]},
        ], set())
        m_sh = {e["name"]: round((e["t0"] - now) / 60, 1) for e in o_sh}
        self.assertEqual((m_sh["big"], m_sh["fill"]), (2.0, 22.0))

    def test_round8_shared_room_ps_k_curve_and_unknown_t1_ps_recalc(self):
        # Round 8 P2（4867290556 + 4867290569）：shared_room 保留非平坦 durk 并发曲线 + 无估时(t1=None)占卡拼卡仍重算既有 PS
        now = 1_700_000_000.0
        dk2 = lambda k: {"min": 60.0 if k <= 1.5 else 120.0}
        # 1) 空卡本机任务 durk(1)=60, durk(2)=120 (util=20%) + 共享 30m 任务 (util=20%) -> 单机与 shared_room->backlog_sched 均 75.0m
        s0 = self._snap(now, [])
        j_loc = dict(self._job("loc60", 60.0, vram=10.0, durk=dk2), util=20.0)
        j_sh = dict(self._job("sh30", 30.0, vram=10.0), util=20.0)
        o_sim, _ = self.m.simulate(now, s0, [
            {"key": "ql", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [j_loc]},
            {"key": "qs", "kind": "queue", "project": "pb", "allowed": None, "since": now, "jobs": [j_sh]},
        ], set())
        self.assertEqual(round(({e["name"]: e["t1"] for e in o_sim}["loc60"] - now) / 60, 1), 75.0)
        bk = []
        self.m.simulate(now, s0, [{"key": "ql", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [j_loc]}], set(), book=bk)
        sr = self.m.shared_room(self.m.sim_snapshot(s0, None), bk, now, nrun=0)
        self.assertEqual(sr.get("ps_k", {}).get("0", {}).get("2"), 2.0)
        self.assertNotEqual(self.m.room_key(sr), self.m.room_key({k: v for k, v in sr.items() if k != "ps_k"}))
        adj = {}
        o_bl, _ = self.m.backlog_sched(now, [
            {"key": "qs", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [j_sh]},
            {"key": "qb", "project": "pc", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [self._job("big", 10.0, vram=40.0)]},
        ], {"h0": sr}, live_out=adj)
        self.assertEqual((round((adj[("h0", 0)][0] - now) / 60, 1), round(({e["name"]: e["t0"] for e in o_bl}["big"] - now) / 60, 1)), (75.0, 75.0))
        # 2) 无估时(dur=None, t1=None)但有 util=60% 拼入既有 60m util=60% 任务 -> 既有任务延至 72.0m 且依赖同步等到 72.0m
        r_live = self._run("r60", now, now + 3600, gpu="G0", vram_mb=10000.0, util=60.0, project="pa")
        j_unk = dict(self._job("unk", None, vram=10.0), util=60.0)
        live_out = []
        o_u, _ = self.m.simulate(now, self._snap(now, [r_live]), [
            {"key": "qu", "kind": "queue", "project": "pb", "allowed": None, "since": now, "jobs": [j_unk]},
            {"key": "qd", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [self._job("dep", 10.0, vram=10.0, deps=["pa/r60"])]},
        ], set(), ends={("pa", "r60"): now + 3600}, live_out=live_out)
        self.assertEqual((round((live_out[0]["t1"] - now) / 60, 1), round(({e["name"]: e["t0"] for e in o_u}["dep"] - now) / 60, 1)), (72.0, 72.0))

    def test_round9_ufull_init_reevaluates_on_exit_or_vrel_and_guards(self):
        # Round 9 P2（4867495268）：初始满载 ufull 绑定整组初始占卡集合；任一退出或 vrel 即回落 card_util_full 重判
        now = 1_700_000_000.0
        q_p3 = {"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 3, "par_lvl": 0,
                "jobs": [self._job("j3", 20.0, vram=10.0)]}
        # 1) 单机两 60% 任务(10m/60m) + 初始 ufull={"G0"}：10m 短任务退出后余 60% < 90%，j3 于 10.0m 补入（非 51.7m）
        r1 = dict(self._run("r1", now, now + 600, gpu="G0", vram_mb=10000.0, util=60.0, project="pa"), lane="q")
        r2 = dict(self._run("r2", now, now + 3600, gpu="G0", vram_mb=10000.0, util=60.0, project="pa"), lane="q")
        o_ex, _ = self.m.simulate(now, dict(self._snap(now, [r1, r2]), ufull={"G0"}), [q_p3], set())
        self.assertEqual(round((o_ex[0]["t0"] - now) / 60, 1), 10.0)
        # 2) 单机同场景：r1 于 +2m 触发 vram_release 离卡 -> 立即解除初始满载并由 card_util_full 放行 j3 于 2.0m
        r1_v = dict(r1, t1=now + 3600, reclaim=[[now + 120, "vram", 0.0]])
        o_vr, _ = self.m.simulate(now, dict(self._snap(now, [r1_v, r2]), ufull={"G0"}), [q_p3], set())
        self.assertEqual(round((o_vr[0]["t0"] - now) / 60, 1), 2.0)
        # 3) 对照保护 A（集合未缩减）：单任务 util=20% 但带 ufull={"G0"}，仍拦住 j3 至 60.0m；
        #    对照保护 B（退出后余下仍满载）：20%(10m)+50%(60m)+50%(60m)，10m 后余 100% >= 90% 仍由 card_util_full 拦住直至 PS 加速完工(51.7m)
        r_low = dict(self._run("rl", now, now + 3600, gpu="G0", vram_mb=10000.0, util=20.0, project="pa"), lane="q")
        o_keep, _ = self.m.simulate(now, dict(self._snap(now, [r_low]), ufull={"G0"}), [q_p3], set())
        r_a = dict(self._run("ra", now, now + 600, gpu="G0", vram_mb=8000.0, util=20.0, project="pa"), lane="q")
        r_b = dict(self._run("rb", now, now + 3600, gpu="G0", vram_mb=8000.0, util=50.0, project="pa"), lane="q")
        r_c = dict(self._run("rc", now, now + 3600, gpu="G0", vram_mb=8000.0, util=50.0, project="pa"), lane="q")
        q_p4 = dict(q_p3, par=4)
        o_still, _ = self.m.simulate(now, dict(self._snap(now, [r_a, r_b, r_c]), ufull={"G0"}), [q_p4], set())
        self.assertEqual((round((o_keep[0]["t0"] - now) / 60, 1), round((o_still[0]["t0"] - now) / 60, 1)), (60.0, 51.7))

    def test_p2a_ext_profile_and_file_sig_cache(self):
        # P2a：press.jsonl 外部占用画像（episode 中位数、夹紧、常驻保护 >=85%、旧版/稀疏/畸形降级与 file_sig 缓存）
        now = 1_700_000_000.0
        # 1) 旧版无 ext 字段、稀疏 <6、全畸形行均返回 None
        legacy = [{"t": now - i * 300, "ms": 5.0, "ops": 10} for i in range(1, 20)]
        self.assertIsNone(self.m.ext_profile(legacy, now))
        self.assertIsNone(self.m.ext_profile([{"t": now - i * 300, "ext": {}} for i in range(1, 5)], now))
        self.assertIsNone(self.m.ext_profile(["bad", {"t": "nan", "ext": {}}, None], now))
        # 2) 两段 40 分钟（8 行）外部占卡 + 12 行空闲：dwell=2400s，v["0"]=6400 MB，非 85% 常驻故 b 不含 0
        rows = []
        for i in range(20):
            ti = now - (20 - i) * 300
            ex = {"v": {"0": 16000}, "b": [0], "r": 10.0, "c": 4.0} if (2 <= i < 10 or 12 <= i < 16) else {}
            rows.append({"t": ti, "ext": ex})
        prof = self.m.ext_profile(rows, now)
        self.assertEqual(prof["dwell"], 1800)          # 两段分别 2400s / 1200s -> 中位 1800s，命中下界夹紧
        self.assertEqual(prof["v"]["0"], 9600)
        self.assertNotIn("b", prof)
        self.assertAlmostEqual(prof["r"], 6.0, places=2)
        self.assertAlmostEqual(prof["c"], 2.4, places=2)
        # 3) 常驻占卡 >=85% 与常驻整机受阻 w=1：保留 b=[0] 与 w=1，绝不乐观解除
        sticky = [{"t": now - (10 - i) * 300, "ext": {"v": {"0": 20000}, "b": [0], "w": 1}} for i in range(10)]
        p_st = self.m.ext_profile(sticky, now)
        self.assertEqual((p_st["dwell"], p_st.get("b"), p_st.get("w")), (self.m.EXT_DWELL_MAX_S, [0], 1))
        # 4) Worker.ext_reg_profile 经 file_sig 按变缓存读取 press.jsonl（未变不重读，追加后自动刷新）
        w = self.w
        self.assertIsNone(w.ext_reg_profile(now))
        Path(w.p.press).parent.mkdir(parents=True, exist_ok=True)
        Path(w.p.press).write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        p1 = w.ext_reg_profile(now)
        self.assertEqual(p1["v"]["0"], 9600)
        with mock.patch.object(self.m, "load_jsonl", side_effect=AssertionError("文件未变不应重读")):
            self.assertEqual(w.ext_reg_profile(now + 10), p1)

    def test_p2a_simulate_ext_regression_and_real_admit_unchanged(self):
        # P2a：单机 simulate 短期保留实测外部占用、过 dwell 释放（清 smemo/shadow 幂等）、ka 永不释放且真放行零松动
        now = 1_700_000_000.0
        prof = {"dwell": 1800, "v": {"0": 4000}, "r": 2.0, "c": 1.0}
        snap = {
            "cards": [
                {"i": 0, "uuid": "G0", "total": 48000.0, "free": 18000.0, "keep": 0.0, "other": 30000.0, "ka": False, "unacct_busy": True, "unacct_mb": 30000.0},
                {"i": 1, "uuid": "G1", "total": 48000.0, "free": 40000.0, "keep": 0.0, "other": 8000.0, "ka": True},
            ],
            "ngpus": 2, "os": "Linux", "room": 16.0, "margin": 8.0, "limit": 64.0, "cpu_cap": 16.0, "cpu_room": 2.0,
            "jobs": [], "ext": [], "gp": [], "cpu": 10.0, "ext_ram": 20.0, "tags": {}, "holds": {},
            "owner": {"G1"}, "unacct": {"G0"}, "unacct_info": {"G0": {"busy": True}}, "who": "外部", "kept": False,
        }
        # 1) 真放行 place() 保持 100% 保守：大任务仍被 G0 外部占卡与低 CPU/RAM 拒放
        big = self._job("big", 30.0, vram=36.0, ram=20.0, cpus=4)
        self.assertIsNone(self.m.place(dict(big, key="q", project="pa", allowed=None), dict(snap, holds={}, gholds={}, cut=None, brief=False), now)[0])
        # 2) 无回归时视界内排不上；开启 ext_reg 后短期保留至 now+1800s，到达 t_reg=now+1800s 立即释放 G0/RAM/CPU 放行，G1(ka) 永不释放
        q = {"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [big]}
        o_no, st_no = self.m.simulate(now, snap, [q], set())
        self.assertEqual((o_no, "q" in st_no), ([], True))
        reg = self.m._build_ext_reg(snap, now, prof)
        o_reg, st_reg = self.m.simulate(now, snap, [q], set(), ext_reg=reg)
        self.assertEqual((st_reg, round((o_reg[0]["t0"] - now) / 60, 1), o_reg[0]["gpus"]), ({}, 30.0, ["G0"]))
        # 3) ka 永不回归：仅允许 G1 时即便有 ext_reg 仍排不上
        o_ka, st_ka = self.m.simulate(now, snap, [dict(q, allowed=[1])], set(), ext_reg=reg)
        self.assertEqual((o_ka, "q" in st_ka), ([], True))
        # 4) 借用机 g_whole：t < t_reg 整机阻塞，到达 t_reg 解冻放行；cut 早于 t_reg 则不构造回归补丁
        reg_gw = self.m._build_ext_reg(snap, now, prof, g_whole=True, cut=(now + 7200, False))
        self.assertEqual(reg_gw[4], 1)
        self.assertIsNone(self.m._build_ext_reg(snap, now, prof, g_whole=True, cut=(now + 1200, False)))
        o_gw, _ = self.m.simulate(now, snap, [q], set(), cut=(now + 7200, False), ext_reg=reg_gw)
        self.assertEqual(round((o_gw[0]["t0"] - now) / 60, 1), 30.0)

    def test_p2a_forecast_eta_hi_and_budget_guard(self):
        # P2a：Worker.forecast 端到端验证外部回归/未知时长在跑输出严格 eta_hi > eta_ts、无不确定性省略与预算截断保护
        w, now, rt = self.w, self.hosts.now(), self.d / "p_p2a"
        (rt / "jobs").mkdir(parents=True, exist_ok=True)
        (rt / "jobs" / "q.txt").write_text("# labmon: par=2\n" + "\n".join(f"j{i}|true   # vram=30 est_min=60" for i in range(4)) + "\n", encoding="utf-8")
        q1 = self.m.load_queue({"_slug": "q1", "root": str(rt), "jobs": "jobs/q.txt", "project": "pa"})
        os.makedirs(q1["state"], exist_ok=True)
        w.info = {"os": "linux", "gpus": [{"i": 0, "uuid": "G0", "name": "A100", "total": 48000.0, "used": 0.0, "free": 48000.0, "util": 0.0},
                                          {"i": 1, "uuid": "G1", "name": "A100", "total": 48000.0, "used": 0.0, "free": 48000.0, "util": 0.0}],
                  "mem": {"limit": 128.0, "anon": 4.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs"}
        w.queue_durs([q1])
        reqs = [self.m.queue_req(q1, dict(w.qlists[q1["key"]][1][0][1], name="j0", cmd="true"))]
        w.prep(reqs[0], now, {})
        # 1) 无外部占用、无未知时长在跑 -> 确定性推演，不输出 eta_hi
        w.forecast([q1], reqs, {}, now, self.m.POLICY)
        self.assertNotIn("eta_hi", w.plan["lanes"][0])
        # 2) G0 被外部占卡 30G + press.jsonl 有非 85% 常驻历史（dwell=1800s）-> 基准靠回归加速，保守不回归显著更晚，输出整型 eta_hi > max(t1)
        w.info["gpus"][0]["used"], w.info["gpus"][0]["free"] = 30000.0, 18000.0
        w.other["vram"]["G0"] = 30000.0
        Path(w.p.press).parent.mkdir(parents=True, exist_ok=True)
        prows = [{"t": now - (12 - i) * 300, "ext": {"v": {"0": 30000}, "b": [0]} if 2 <= i < 6 else {}} for i in range(12)]
        Path(w.p.press).write_text("\n".join(json.dumps(r) for r in prows) + "\n", encoding="utf-8")
        w.plan_key = None
        w.forecast([q1], reqs, {}, now, self.m.POLICY)
        ln1 = w.plan["lanes"][0]
        base_t1 = max(j["t1"] for j in ln1["jobs"])
        self.assertIn("eta_hi", ln1)
        self.assertIsInstance(ln1["eta_hi"], int)
        self.assertGreater(ln1["eta_hi"], base_t1)
        # 3) 超出预算保护时不跑保守重推且不崩溃
        w.plan_key = None
        with mock.patch.object(self.m.common, "FORECAST_BUDGET_S", -1.0):
            w.forecast([q1], reqs, {}, now, self.m.POLICY)
        self.assertNotIn("eta_hi", w.plan["lanes"][0])

    def test_p2a_ext_reg_keep_contract_unacct_total_and_peer_run_eta_hi(self):
        # P2a 回归：借用机合同显存预留 keep["vram"]、unacct 解封后 total 收敛、共享同伴已知/未知在跑行对称进 base_end
        now = 1_700_000_000.0
        prof = {"dwell": 1800, "v": {"0": 0}}
        # 1) 单卡借用机 kept=True, keep={"vram": 16.0}（16384 MB）：超预留 30000 -> c1=31616, df=13616；未超 10000 -> None（不误标 unb=1）
        s_over = {"cards": [{"i": 0, "uuid": "G0", "total": 48000.0, "free": 18000.0, "keep": 0.0, "other": 30000.0, "ka": False}],
                  "owner": {"G0"}, "unacct": set(), "kept": True}
        r_over = self.m._build_ext_reg(s_over, now, prof, keep={"vram": 16.0}, other={"vram": {"G0": 30000.0}})
        self.assertEqual(r_over[1], [[0, 31616.0, 13616.0, 1]])
        s_in = {"cards": [{"i": 0, "uuid": "G0", "total": 48000.0, "free": 31616.0, "keep": 6384.0, "other": 10000.0, "ka": False}],
                "owner": set(), "unacct": set(), "kept": True}
        self.assertIsNone(self.m._build_ext_reg(s_in, now, prof, keep={"vram": 16.0}, other={"vram": {"G0": 10000.0}}))
        # 2) unacct 封卡解封后保留硬件物理 total=48000、仅将 free 恢复至 nt=38000（#922：不缩 total 防历史估 card_need 幽灵放行）
        s_un = self.m.sim_snapshot({
            "cards": [{"i": 0, "uuid": "G0", "total": 48000.0, "free": 18000.0, "keep": 0.0, "other": 30000.0, "ka": False, "unacct_busy": True}],
            "jobs": [], "ext": [], "gp": [], "owner": set(), "unacct": {"G0"}, "unacct_info": {"G0": {"busy": True}},
        }, None)
        self.assertEqual(s_un["cards"][0]["total"], 48000.0)
        self.assertTrue(self.m._apply_ext_reg(s_un, [int(now + 1800), [[0, 38000.0, 20000.0, 1]], 0.0, 0.0, 0]))
        self.assertEqual((s_un["cards"][0]["total"], s_un["cards"][0]["free"], "G0" in s_un["unacct"]), (48000.0, 38000.0, False))
        # 验证回归后仍剩 10 GiB 外部占用时，历史估 45 GiB 任务不被 card_need 缩水幽灵放行
        big_hist = {"key": "k_big", "project": "pa", "name": "big_h", "ngpu": 1, "vram": 45.0, "ram": 4.0, "cpus": 2,
                    "excl": None, "share_gpu": False, "tag": None, "dur": 30.0, "cut": 36.0, "hold": False, "allowed": None,
                    "src": "同类历史", "ram_src": "同类历史", "cpu_src": "同类历史", "cards": 1.0}
        self.assertIsNone(self.m.place(big_hist, dict(s_un, room=None, margin=0, limit=None, cpu_cap=None, cpu_room=None, tags={}, who="外部", kept=False), now + 1800)[0])
        # 3) _calc_eta_hi：共享队列同伴已知时长在跑行 t1=now+7200（无 est_end）+ 积压行 now+1800 -> 零不确定性不误报 eta_hi
        w = self.w
        w.info = {"os": "linux", "gpus": [{"i": 0, "uuid": "G0", "name": "A100", "total": 48000.0, "used": 0.0, "free": 48000.0}]}
        sb = self.m.sim_snapshot(w.snapshot({}, now=now), None)
        bl_l = [{"key": "q_sh", "project": "pa", "par": 2, "since": now, "run": [("h_peer", "r_peer", now + 7200, 1.0)],
                 "hosts": ["h_peer"], "jobs": [self._job("j1", 30.0, vram=10.0)]}]
        v_peer = self.m.shared_room(sb, [], now, nrun=0, ext_reg=[int(now + 1800), [[0, 48000.0, 10000.0, 0]], 0.0, 0.0, 0])
        bl = self.m.forecast.input._BacklogInputs(bl_l, {"h_peer": v_peer})
        out_sh = [{"key": "q_sh", "lane": "q_sh", "project": "pa", "name": "j1", "t0": now, "t1": now + 1800, "gpus": ["G0"]}]
        sim = self.m.forecast.input._SimInputs(now, sb, [], set(), pol=self.m.POLICY)
        t_go = self.m.forecast._time.monotonic()
        self.assertEqual(w._calc_eta_hi(sim, bl, t_go, False, {}, {}, sb, out_sh, {}, set()), {})
        # 同伴无估时 t1=None 也不误落 bt + dw 兜底
        bl_unk = [dict(bl_l[0], run=[("h_peer", "r_unk", None, 1.0)])]
        bl = self.m.forecast.input._BacklogInputs(bl_unk, {"h_peer": v_peer})
        self.assertEqual(w._calc_eta_hi(sim, bl, t_go, False, {}, {}, sb, out_sh, {}, set()), {})

    def test_p2a_ext_reg_soft_quotas_ram_cpu_vram_and_dep_hi_recalc(self):
        # P2a 首轮审查回归（4868236401 + 4868236412）：三维软配额上限守卫 + 保守重推剥离待排旧 ends 正确传播跨车道/多跳依赖
        w, now, rt = self.w, self.hosts.now(), self.d / "p_p2a_r1"
        # 1) 真实 Worker.snapshot() + mem_quota_gb=16（物理 128G，外部占 20G，基线 0）：回归绝不突破 16G 软配额；cpu_n<2 不凭空加核
        w.info = {"os": "linux", "gpus": [{"i": 0, "uuid": "G0", "name": "A100", "total": 48000.0, "used": 0.0, "free": 48000.0},
                                          {"i": 1, "uuid": "G1", "name": "A100", "total": 48000.0, "used": 0.0, "free": 48000.0}],
                  "mem": {"limit": 128.0, "anon": 20.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs"}
        w._mem_quota_gb, w.cpu_n = 16.0, 1
        w.other["ram"], w.other["cpu"] = 20.0, 8.0
        s0 = w.snapshot({}, now=now)
        self.assertEqual((s0["room"], s0["mem_cap"]), (16.0, 16.0))
        self.assertIsNone(self.m._build_ext_reg(s0, now, {"dwell": 1800, "r": 0.0, "c": 0.0}, other=w.other))
        s_chk = dict(s0, cards=[dict(c) for c in s0["cards"]], owner=set(), unacct=set())
        self.m._apply_ext_reg(s_chk, [int(now + 1800), [], 20.0, 0.0, 0])
        self.assertEqual(s_chk["room"], 16.0)
        # 物理紧缩（limit=40, anon=28, mq=16）回归回升精准止于 16G 软配额
        w.info["mem"] = {"limit": 40.0, "anon": 28.0}
        w.other["ram"] = 28.0
        s_tight = w.snapshot({}, now=now)
        reg_t = self.m._build_ext_reg(s_tight, now, {"dwell": 1800, "r": 0.0}, other=w.other)
        self.assertAlmostEqual(s_tight["room"] + reg_t[2], 16.0, places=2)
        # 2) 双卡均被外部占卡（基准 +30m 解冻，保守 +60m 解冻），跨车道多跳依赖 C after A after B（各 10m）-> A 应 80m、C 应 90m
        w._mem_quota_gb = None
        w.info["mem"], w.other["ram"], w.other["cpu"] = {"limit": 128.0, "anon": 4.0}, 0.0, 0.0
        for g in w.info["gpus"]:
            g["used"], g["free"] = 30000.0, 18000.0
            w.other["vram"][g["uuid"]] = 30000.0
        (rt / "jobs").mkdir(parents=True, exist_ok=True)
        (rt / "jobs" / "b.txt").write_text("B|true   # vram=30 est_min=10\n", encoding="utf-8")
        (rt / "jobs" / "a.txt").write_text("A|true   # vram=30 est_min=10 after=B\n", encoding="utf-8")
        (rt / "jobs" / "c.txt").write_text("C|true   # vram=30 est_min=10 after=A\n", encoding="utf-8")
        qs = [self.m.load_queue({"_slug": f"q{n}", "root": str(rt), "jobs": f"jobs/{n}.txt", "project": "pa"}) for n in ("a", "b", "c")]
        for qx in qs:
            os.makedirs(qx["state"], exist_ok=True)
        Path(w.p.press).parent.mkdir(parents=True, exist_ok=True)
        prows = [{"t": now - (12 - i) * 300, "ext": {"v": {"0": 30000, "1": 30000}, "b": [0, 1]} if 2 <= i < 6 else {}} for i in range(12)]
        Path(w.p.press).write_text("\n".join(json.dumps(r) for r in prows) + "\n", encoding="utf-8")
        w.queue_durs(qs)
        reqs = [self.m.queue_req(qx, dict(w.qlists[qx["key"]][1][0][1], name=nm, cmd="true")) for qx, nm in zip(qs, ("A", "B", "C"))]
        for rq in reqs:
            w.prep(rq, now, {})
        w.plan_key = None
        w.forecast(qs, reqs, {}, now, self.m.POLICY)
        by_q = {ln["queue"]: ln for ln in w.plan["lanes"]}
        self.assertEqual((by_q["jobs/b.txt"]["eta_hi"], by_q["jobs/a.txt"]["eta_hi"], by_q["jobs/c.txt"]["eta_hi"]),
                         (round(now + 4200), round(now + 4800), round(now + 5400)))

    def test_p2a_unknown_run_ps_d0_scaled_peer_and_local_eta_hi(self):
        # P2a 首轮审查回归（4868236417）：保守放大同伴与本机未知时长在跑任务时同步缩放 ps_d0/_ps_d0 与 vram reclaim
        w, now = self.w, self.hosts.now()
        w.info = {"os": "linux", "gpus": [{"i": 0, "uuid": "G0", "name": "A100", "total": 48000.0, "used": 0.0, "free": 48000.0}],
                  "mem": {"limit": 128.0, "anon": 4.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs"}
        # 1) 同伴机真实 simulate() -> shared_room() 产出带 est_t1 + ps_d0 + util=60% 的 peer_v
        r_unk = dict(self._run("r_unk", now - 600, None, gpu="G0", vram_mb=10000.0, util=60.0, project="px"),
                     est_t1=now + 3600, est_end=True, reclaim=[[now + 3300, "vram", 0.0]], _vtail_s=300.0)
        s_peer = self.m.sim_snapshot(self._snap(now, [r_unk]), None)
        live_p = []
        self.m.simulate(now, s_peer, [], set(), live_out=live_p)
        peer_v = self.m.shared_room(s_peer, live_p, now, nrun=len(live_p))
        self.assertEqual((peer_v["est_t1"]["0"], peer_v["ps_d0"]["0"]), (round(now + 3600), 3600))
        # 共享队列 q_sh：10m 拼卡短任务(util=60%, 10G) + 10m 大显存任务(40G)；基准拼卡后大任务约 +82m，保守放大 ps_d0 后约 +142m
        j_sh = dict(self._job("s10", 10.0, vram=10.0), util=60.0)
        j_big = self._job("big10", 10.0, vram=40.0)
        bl_l = [{"key": "q_sh", "project": "pa", "par": 2, "since": now, "run": [], "hosts": ["h_peer"], "jobs": [j_sh, j_big]}]
        bo, _ = self.m.backlog_sched(now, bl_l, {"h_peer": peer_v})
        base_end = max(e["t1"] for e in bo)
        sb_loc = self.m.sim_snapshot(w.snapshot({}, now=now), None)
        inputs = self.m.forecast.input
        bl = inputs._BacklogInputs(bl_l, {"h_peer": peer_v})
        sim = inputs._SimInputs(now, sb_loc, [], set(), pol=self.m.POLICY, use={}, dead=set(),
                                peer_runs=(), peer_wait=set(), dead_deps=set(), gangs={})
        t_go = self.m.forecast._time.monotonic()
        eh_peer = w._calc_eta_hi(sim, bl, t_go, False, {}, {}, sb_loc, bo, {}, set())
        self.assertIn("q_sh", eh_peer)
        self.assertGreaterEqual(eh_peer["q_sh"] - base_end, 3500)
        self.assertEqual(peer_v["ps_d0"]["0"], 3600)                      # 不原地修改共享快照
        # 2) 本机对照：本机 sim_base 含未知时长在跑 r_unk(_ps_d0=3600) + 拼卡短任务 + 大显存任务 -> 本机保守同样联动放大
        sb_hi_in = dict(s_peer, jobs=[dict(live_p[0])])
        qs_loc = [{"key": "q_loc", "kind": "queue", "project": "pa", "allowed": None, "par": 2, "since": now, "jobs": [j_sh, j_big]}]
        o_loc, _ = self.m.simulate(now, sb_hi_in, qs_loc, set())
        sim = replace(sim, snap=sb_hi_in, queues=qs_loc)
        eh_loc = w._calc_eta_hi(sim, inputs._BacklogInputs(), t_go, False, {}, {}, sb_hi_in, o_loc, {}, set())
        self.assertIn("q_loc", eh_loc)
        self.assertGreaterEqual(eh_loc["q_loc"] - max(e["t1"] for e in o_loc), 3500)


class EtaP2cSimulateFluidTest(UnitBase, MediumTest):
    """Issue #920 P2c 单机 simulate 混合流体推演 + Worker.forecast 协同 eta_hi / par_hints 验收。"""

    def _sim_snap(self, ncards=4, *, cut=None):
        return {"cards": [{"i": i, "uuid": f"G{i}", "total": 48 * 1024.0, "free": 48 * 1024.0, "keep": 0.0, "other": 0.0, "ka": False} for i in range(ncards)],
                "ngpus": ncards, "os": "linux", "room": 256.0, "margin": 8.0, "limit": 256.0, "cpu_cap": 64.0, "cpu_room": 64.0,
                "jobs": [], "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": set(),
                "unacct_info": {}, "kept": False, "guest": False, "who": "对方", "cut": cut}

    def _j(self, name, dur=10.0, vram=20.0):
        return {"name": name, "ngpu": 1, "vram": vram, "src": "提示值", "ram": 2.0, "ram_src": "提示值", "excl": None,
                "tag": None, "dur": dur, "cut": dur * 1.2, "hold": False, "cpus": 1.0, "cpu_src": "提示值",
                "deps": [], "deps_any": [], "gang": None, "cards": vram / 48.0}

    def test_simulate_near_exact_and_far_fluid_accuracy_with_cut_and_book(self):
        now = 1_000_000.0
        F = self.m.forecast
        # 1) 小队列与近景：与关闭流体纯 DES 逐秒等价
        q_small = {"key": "qs", "kind": "queue", "project": "pa", "allowed": None, "par": 4, "since": now,
                   "jobs": [self._j(f"s{i}", 10.0) for i in range(24)]}
        with mock.patch.object(F, "FLUID_ENABLED", False):
            o_s0, st_s0 = self.m.simulate(now, self._sim_snap(2), [q_small], set())
        with mock.patch.object(F, "FLUID_ENABLED", True):
            o_s1, st_s1 = self.m.simulate(now, self._sim_snap(2), [q_small], set())
        self.assertEqual((o_s1, st_s1), (o_s0, st_s0))
        # 2) 单机 4 卡 2000 任务大队列（含 book 与 cut 校验）：远快于预算且与纯 DES 误差 <= 5%
        q_big = lambda: [{"key": "qb", "kind": "queue", "project": "pa", "allowed": None, "par": 8, "since": now,
                          "jobs": [self._j(f"b{i}", 10.0) for i in range(2000)]}]
        with mock.patch.object(F, "FLUID_ENABLED", False):
            o_r, _ = self.m.simulate(now, self._sim_snap(4), q_big(), set())
        bk = []
        t0 = time.process_time()
        with mock.patch.object(F, "FLUID_ENABLED", True):
            o_h, st_h = self.m.simulate(now, self._sim_snap(4), q_big(), set(), book=bk)
        dt = time.process_time() - t0
        self.assertEqual((len(o_h), len(bk), st_h), (2000, 2000, {}))
        self.assertLess(dt, self.perf_limit(5.0))
        er, eh = max(e["t1"] for e in o_r) - now, max(e["t1"] for e in o_h) - now
        self.assertLessEqual(abs(eh - er) / max(1.0, er), 0.05)
        # 3) 带 cut=4h：零任务越过 cut 且触发 stuck
        cut_t = now + 4 * 3600.0
        o_c, st_c = self.m.simulate(now, self._sim_snap(2), [{"key": "qc", "kind": "queue", "project": "pa", "allowed": None, "par": 4,
                                                              "since": now, "jobs": [self._j(f"c{i}", 10.0) for i in range(200)]}], set(), cut=(cut_t, True))
        self.assertTrue(o_c and "qc" in st_c)
        self.assertTrue(all(e["t1"] <= cut_t + 1e-3 for e in o_c))

    def test_forecast_fluid_with_eta_hi_and_par_hints_e2e(self):
        # 真实 Worker.forecast 端到端：4 卡大队列（240 行）+ 外部占卡回归 -> 流体加速下 eta_hi 与 par_hints 同时准确生效
        w, now = self.w, self.hosts.now()
        w.info = {"os": "linux", "gpus": [
            {"i": i, "uuid": f"G{i}", "name": "A100", "total": 48 * 1024.0, "used": 48 * 1024.0 if i >= 2 else 0.0,
             "free": 0.0 if i >= 2 else 48 * 1024.0} for i in range(4)],
            "mem": {"limit": 256.0, "anon": 4.0}, "cpu_quota": 64.0, "cpu_quota_src": "cfs"}
        w.other["vram"] = {"G2": 48 * 1024.0, "G3": 48 * 1024.0}
        w.other["unacct"] = {"G2": {"busy": True, "deduct": 48 * 1024.0}, "G3": {"busy": True, "deduct": 48 * 1024.0}}
        rt = self.d / "proj_fluid"
        (rt / "jobs").mkdir(parents=True, exist_ok=True)
        lines = ["# labmon: par=4"] + [f"j{i}|true   # vram=30 est_min=15" for i in range(240)]
        (rt / "jobs" / "q.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        q = self.m.load_queue({"_slug": "qf", "root": str(rt), "jobs": "jobs/q.txt", "project": "pa"})
        os.makedirs(q["state"], exist_ok=True)
        Path(w.p.press).parent.mkdir(parents=True, exist_ok=True)
        prows = [{"t": now - (12 - i) * 300, "ext": {"v": {"2": 48000, "3": 48000}, "b": [2, 3]} if 2 <= i < 6 else {}} for i in range(12)]
        Path(w.p.press).write_text("\n".join(json.dumps(r) for r in prows) + "\n", encoding="utf-8")
        w.queue_durs([q])
        w.running = {"qf|r0": {"key": "qf|r0", "lane": q["key"], "kind": "queue", "project": "pa", "name": "r0", "t0": now - 600,
                               "gpus": ["G0"], "ngpu": 1, "est": {"vram": 30.0, "ram": 2.0, "cpus": 2.0, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值"},
                               "est_min": 15.0, "use": {}, "q": q, "excl": None, "tag": None, "hold": False},
                     "qf|r1": {"key": "qf|r1", "lane": q["key"], "kind": "queue", "project": "pa", "name": "r1", "t0": now - 600,
                               "gpus": ["G1"], "ngpu": 1, "est": {"vram": 30.0, "ram": 2.0, "cpus": 2.0, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值"},
                               "est_min": 15.0, "use": {}, "q": q, "excl": None, "tag": None, "hold": False}}
        w.plan_key = None
        fp_mod = self.m.pure
        orig_fp = fp_mod.fluid_plan
        fl_hits = [0]
        def spy_fp(*a, **kw):
            fl_hits[0] += 1
            return orig_fp(*a, **kw)
        with mock.patch.object(fp_mod, "fluid_plan", side_effect=spy_fp):
            w.forecast([q], [], {}, now, self.m.POLICY)
        self.assertGreaterEqual(fl_hits[0], 1)
        ln = next(x for x in w.plan["lanes"] if x.get("queue") == "jobs/q.txt")
        self.assertEqual(len([j for j in ln["jobs"] if not j.get("run")]), 240)
        self.assertIsNone(ln["stuck"])
        self.assertIn("eta_hi", ln)
        self.assertGreater(ln["eta_hi"], max(j["t1"] for j in ln["jobs"]))
        # 同队列 4 卡全空且 par=2 时，流体协同 par_hints 正确给出提并发提速建议
        w.other["vram"], w.other["unacct"] = {}, {}
        for g in w.info["gpus"]:
            g["used"], g["free"] = 0.0, 48 * 1024.0
        (rt / "jobs" / "q.txt").write_text("\n".join(["# labmon: par=2"] + lines[1:]) + "\n", encoding="utf-8")
        q2 = self.m.load_queue({"_slug": "qf", "root": str(rt), "jobs": "jobs/q.txt", "project": "pa"})
        w.queue_durs([q2])
        w.plan_key = None
        w.forecast([q2], [], {}, now + 1, self.m.POLICY)
        diag = w.forecast_diag
        stages = [diag[k] for k in ("main_ms", "eta_hi_ms", "par_hints_ms")]
        self.assertGreater(min(stages), 0)
        self.assertLessEqual(sum(stages), diag["elapsed_ms"] + 0.002)
        ln2 = next(x for x in w.plan["lanes"] if x.get("queue") == "jobs/q.txt")
        ph = ln2.get("more")
        self.assertIsNotNone(ph)
        self.assertGreater(ph["n"], 2)
        self.assertLess(ph["to"], ph["from"])

    def test_simulate_par1_retiring_init_pq_zero_overlap_and_book_cards(self):
        # 预审回归：单机双卡 par=1 + 初始 3m 错峰任务 -> 流体继承 init_pq 严守 max_conc <= 1 且 book.cards 对齐
        now = 1_000_000.0
        snap = self._sim_snap(2)
        snap["jobs"] = [{"key": "init", "lane": "init", "name": "init0", "project": "px", "t0": now, "t1": now + 180.0,
                         "gpus": ["G0"], "vram": {"G0": 30 * 1024.0}, "ram": 2.0, "cpu": 1.0, "excl": None, "tag": None, "hold": False, "cards": 1.0}]
        qs = [{"key": "qa", "kind": "queue", "project": "pa", "allowed": None, "par": 1, "since": now, "jobs": [self._j(f"a{i}", 10.0, 30.0) for i in range(80)]},
              {"key": "qb", "kind": "queue", "project": "pb", "allowed": None, "par": 1, "since": now, "jobs": [self._j(f"b{i}", 10.0, 30.0) for i in range(80)]}]
        bk = []
        out, st = self.m.simulate(now, snap, qs, set(), book=bk)
        self.assertEqual((len(out), len(bk), st), (160, 160, {}))
        for lk in ("qa", "qb"):
            evs = sorted([(e["t0"], 1) for e in out if e["lane"] == lk] + [(e["t1"], -1) for e in out if e["lane"] == lk])
            cur = peak = 0
            for _, d in evs:
                cur += d
                peak = max(peak, cur)
            self.assertLessEqual(peak, 1)
        self.assertTrue(all(abs(b["cards"] - 30.0 / 48.0) < 1e-4 for b in bk))

    def test_fluid_durk_ck_zero_extra_base_name_calls(self):
        # CI SharedScaleTest 回归：dur_k/_make_pk_durk 走 O(1) _fluid_ck 零额外 base_name 调用；同质队列命中流体且调用更少
        w, now = self.w, self.hosts.now()
        w.info = {"os": "linux", "gpus": [{"i": i, "uuid": f"G{i}", "name": "A100", "total": 48 * 1024.0, "used": 0.0, "free": 48 * 1024.0} for i in range(4)],
                  "mem": {"limit": 256.0, "anon": 4.0}, "cpu_quota": 64.0, "cpu_quota_src": "cfs"}
        ls_q = [self.hosts.queues({f"s{i}": [f"s{i}_j{k}_s0|true   # vram=16 est_min={40 + 7 * k}" for k in range(8)]}, f"p{i % 3}")[0] for i in range(10)]
        for q in ls_q:
            os.makedirs(q["state"], exist_ok=True)
        self.hosts.usage("t", [usage_row(f"s{i}_j{k}_s0", f"p{i % 3}", now - 7200, now - 3600, root=str(ls_q[i]["root"]),
                                         gpus=["G0"], vram_peak=16000.0, ram_peak=2.0, cores_peak=1.0, conc=1.0, est_min=40 + 7 * k)
                               for i in range(10) for k in range(8)])
        w.reload_hist()
        w.queue_durs(ls_q)
        views = {f"h{i}": {"cards": [[0, 48 * 1024.0, 48 * 1024.0, ""]], "ng": 1, "cap": 64.0, "cpu": 64.0,
                           "mem": [256.0, 8.0, 256.0], "tags": {}, "os": "linux", "jobs": [], "nrun": 0, "model": "A100"} for i in range(2)}
        fmod = self.m.forecast
        cmod, orig_bn, orig_fp = self.m.common, self.m.common.base_name, self.m.pure.fluid_plan

        def run_hetero(en):
            w.durk.clear()
            ls = []
            for q in ls_q:
                jbs = []
                for nm, b in self.m.list_jobs(q):
                    j = self.m.job_of(nm, b)
                    dk = w.dur_k(dict(j, project=q["project"], q=q))
                    d1 = dk(1)
                    jbs.append(dict(j, dur=d1["min"], cut=d1["cut"], durk=dk, vram=16.0, src="历史", ram=2.0, ram_src="历史", cpus=1.0, cpu_src="历史", hold=False, cards=16.0 / 48.0))
                ls.append({"key": q["key"], "project": q["project"], "par": 1, "since": now - 18000, "run": [], "hosts": ["h0", "h1"], "jobs": jbs})
            cnt = [0]
            with mock.patch.object(cmod, "base_name", side_effect=lambda x: (cnt.__setitem__(0, cnt[0] + 1), orig_bn(x))[1]), mock.patch.object(fmod, "FLUID_ENABLED", en):
                fmod.backlog_sched(now, ls, views, pol=self.m.POLICY, use={}, cuse={})
            return cnt[0]

        self.assertLessEqual(run_hetero(True), run_hetero(False))
        qh, = self.hosts.queues({"hom": ["# labmon: par=4"] + [f"exp_s{i}|true   # vram=30 est_min=15" for i in range(200)]}, "pa")
        os.makedirs(qh["state"], exist_ok=True)
        w.queue_durs([qh])
        reqs = [self.m.queue_req(qh, self.m.job_of(nm, b)) for nm, b in self.m.list_jobs(qh)[:4]]
        for rx in reqs:
            w.prep(rx, now, {})

        def run_hom(en):
            w.durk.clear()
            w.plan_key, cnt, fh = None, [0], [0]
            with mock.patch.object(cmod, "base_name", side_effect=lambda x: (cnt.__setitem__(0, cnt[0] + 1), orig_bn(x))[1]), \
                    mock.patch.object(self.m.pure, "fluid_plan", side_effect=lambda *a, **kw: (fh.__setitem__(0, fh[0] + 1), orig_fp(*a, **kw))[1]), \
                    mock.patch.object(self.m.sched, "place", wraps=self.m.sched.place) as place, \
                    mock.patch.object(fmod, "FLUID_ENABLED", en):
                w.forecast([qh], reqs, {}, now, self.m.POLICY)
            return cnt[0], fh[0], place.call_count

        n_off, _, place_off = run_hom(False)
        n_on, fh_on, place_on = run_hom(True)
        self.assertGreaterEqual(fh_on, 1)
        # 采集时固化并发曲线。两条求解路径均无需再查同类名，另核实流体减少实际放置次数。
        self.assertEqual(n_on, n_off)
        self.assertLess(place_on, place_off)
        dk_pk = fmod._make_pk_durk(15.0, 18.0, {"2": 1.5})
        self.assertEqual(fmod._fluid_dk_sig({"durk": dk_pk}), getattr(dk_pk, "_fluid_ck"))

    def test_simulate_single_host_extreme_debt_fluid_matches_des(self):
        # 单机双卡 2 用户×400×10m par=8，use/cuse 0 vs 100 -> 移除 4 小时硬反超后，DES 与流体均完整排完且 p2 在 p1 跑完后（2000m）启动
        now = 1_000_000.0
        F = self.m.forecast
        pol = dict(self.m.POLICY, own={"p1": "u1", "p2": "u2"}, pw={"u1": 1.0, "u2": 1.0}, w={"p1": 1.0, "p2": 1.0})
        mk_qs = lambda: [
            {"key": "q1", "kind": "queue", "project": "p1", "allowed": None, "par": 8, "since": now,
             "jobs": [self._j(f"a{i}", 10.0, 30.0) for i in range(400)]},
            {"key": "q2", "kind": "queue", "project": "p2", "allowed": None, "par": 8, "since": now,
             "jobs": [self._j(f"b{i}", 10.0, 30.0) for i in range(400)]},
        ]
        u0 = {"p1": 0.0, "p2": 100.0}
        with mock.patch.object(F, "FLUID_ENABLED", False):
            o_des, _ = self.m.simulate(now, self._sim_snap(2), mk_qs(), set(), pol=pol, use=u0, cuse=u0, horizon=86400 * 5)
        fl_hits, orig_fp = [0], self.m.pure.fluid_plan
        with mock.patch.object(F, "FLUID_ENABLED", True), \
                mock.patch.object(self.m.pure, "fluid_plan", side_effect=lambda *a, **kw: (fl_hits.__setitem__(0, fl_hits[0] + 1), orig_fp(*a, **kw))[1]):
            o_flu, st = self.m.simulate(now, self._sim_snap(2), mk_qs(), set(), pol=pol, use=u0, cuse=u0, horizon=86400 * 5)
        self.assertEqual((len(o_flu), st), (800, {}))
        self.assertGreaterEqual(fl_hits[0], 1)
        p2_des = min(e["t0"] for e in o_des if e["project"] == "p2") - now
        p2_flu = min(e["t0"] for e in o_flu if e["project"] == "p2") - now
        self.assertEqual((p2_des, p2_flu), (120000.0, 120000.0))
        for p in ("p1", "p2"):
            ed = max(e["t1"] for e in o_des if e["project"] == p) - now
            ef = max(e["t1"] for e in o_flu if e["project"] == p) - now
            self.assertLessEqual(abs(ef - ed) / ed, 0.03)

    def test_simulate_ortho_gpu_cpu_parallel_and_coupled_des_fallback(self):
        # 复审回归（4872810330）：宽裕主机 GPU + 纯 CPU 拆正交虚拟域独立并行（<2% 误差）；紧 CPU/RAM 耦合安全退回精确 DES
        now = 1_000_000.0
        F = self.m.forecast
        pol = dict(self.m.POLICY, own={"pg": "ug", "pc": "uc"}, pw={"ug": 1.0, "uc": 1.0}, w={"pg": 1.0, "pc": 1.0})
        mk_qs = lambda n=400: [
            {"key": "qg", "kind": "queue", "project": "pg", "allowed": None, "par": 8, "since": now,
             "jobs": [dict(self._j(f"g{i}", 10.0, 20.0), ram=8.0, cpus=4.0) for i in range(n)]},
            {"key": "qc", "kind": "queue", "project": "pc", "allowed": None, "par": 8, "since": now,
             "jobs": [dict(self._j(f"c{i}", 10.0, 0.0), ngpu=0, ram=4.0, cpus=2.0, cards=0.0) for i in range(n)]},
        ]
        # 1) 宽裕主机（2 卡 64 核 256G RAM）：GPU 与纯 CPU 独立并行，绝不串行拖慢 GPU
        s_wide = self._sim_snap(2)
        with mock.patch.object(F, "FLUID_ENABLED", False):
            o_d1, _ = self.m.simulate(now, s_wide, mk_qs(400), set(), pol=pol, horizon=86400 * 5)
        fl_hits, orig_fp = [0], self.m.pure.fluid_plan
        with mock.patch.object(F, "FLUID_ENABLED", True), \
                mock.patch.object(self.m.pure, "fluid_plan", side_effect=lambda *a, **kw: (fl_hits.__setitem__(0, fl_hits[0] + 1), orig_fp(*a, **kw))[1]):
            o_f1, st1 = self.m.simulate(now, s_wide, mk_qs(400), set(), pol=pol, horizon=86400 * 5)
        self.assertEqual((len(o_f1), st1), (800, {}))
        self.assertGreaterEqual(fl_hits[0], 1)
        for p in ("pg", "pc"):
            ed = max(e["t1"] for e in o_d1 if e["project"] == p) - now
            ef = max(e["t1"] for e in o_f1 if e["project"] == p) - now
            self.assertLessEqual(abs(ef - ed) / ed, 0.02)
        # 2) 紧 CPU/RAM 主机（2 卡 16 核 48G RAM）：双向探针检出耦合，共存期安全回退精确 DES（GPU 完工严格逐秒等价）
        s_tight = dict(self._sim_snap(2), room=48.0, limit=48.0, cpu_cap=16.0, cpu_room=16.0)
        with mock.patch.object(F, "FLUID_ENABLED", False):
            o_d2, _ = self.m.simulate(now, s_tight, mk_qs(160), set(), pol=pol, horizon=86400 * 5)
        with mock.patch.object(F, "FLUID_ENABLED", True):
            o_f2, st2 = self.m.simulate(now, s_tight, mk_qs(160), set(), pol=pol, horizon=86400 * 5)
        self.assertEqual((len(o_f2), st2), (320, {}))
        self.assertEqual(max(e["t1"] for e in o_f2 if e["project"] == "pg"), max(e["t1"] for e in o_d2 if e["project"] == "pg"))
        # 3) 同主机双异构 GPU 规格共存也安全退回精确 DES
        qs_2g = [
            {"key": "q1", "kind": "queue", "project": "pg", "allowed": None, "par": 4, "since": now,
             "jobs": [self._j(f"a{i}", 10.0, 20.0) for i in range(90)]},
            {"key": "q2", "kind": "queue", "project": "pc", "allowed": None, "par": 4, "since": now,
             "jobs": [self._j(f"b{i}", 15.0, 30.0) for i in range(90)]},
        ]
        with mock.patch.object(F, "FLUID_ENABLED", False):
            o_d3, _ = self.m.simulate(now, s_wide, qs_2g, set(), pol=pol, horizon=86400 * 5)
        with mock.patch.object(F, "FLUID_ENABLED", True):
            o_f3, _ = self.m.simulate(now, s_wide, qs_2g, set(), pol=pol, horizon=86400 * 5)
        self.assertEqual(max(e["t1"] for e in o_f3), max(e["t1"] for e in o_d3))

    def test_simulate_fluid_no_own_and_same_owner_two_cpu_lanes(self):
        # pol["own"]={} 与同人双纯 CPU 车道在流体下与 DES 一致：无固定 4h 反超，均按公平份额完整排完
        now = 1_000_000.0
        F = self.m.forecast
        u0 = {"p1": 0.0, "p2": 100.0}
        pol_no = dict(self.m.POLICY, own={})
        qs_no = lambda: [
            {"key": "q1", "kind": "queue", "project": "p1", "allowed": None, "par": 8, "since": now, "jobs": [self._j(f"a{i}", 10.0, 30.0) for i in range(200)]},
            {"key": "q2", "kind": "queue", "project": "p2", "allowed": None, "par": 8, "since": now, "jobs": [self._j(f"b{i}", 10.0, 30.0) for i in range(200)]},
        ]
        with mock.patch.object(F, "FLUID_ENABLED", False):
            o_no_d, _ = self.m.simulate(now, self._sim_snap(2), qs_no(), set(), pol=pol_no, use=u0, cuse=u0, horizon=86400 * 5)
        with mock.patch.object(F, "FLUID_ENABLED", True):
            o_no, st_no = self.m.simulate(now, self._sim_snap(2), qs_no(), set(), pol=pol_no, use=u0, cuse=u0, horizon=86400 * 5)
        self.assertEqual((len(o_no), st_no), (400, {}))
        self.assertEqual(min(e["t0"] for e in o_no if e["project"] == "p2"), min(e["t0"] for e in o_no_d if e["project"] == "p2"))
        pol_c = dict(self.m.POLICY, own={"p1": "u1", "p2": "u1"})
        qs_c = lambda: [
            {"key": "q1", "kind": "queue", "project": "p1", "allowed": None, "par": 8, "since": now,
             "jobs": [dict(self._j(f"c{i}", 10.0, 0.0), ngpu=0, ram=4.0, cpus=8.0, cards=0.0) for i in range(180)]},
            {"key": "q2", "kind": "queue", "project": "p2", "allowed": None, "par": 8, "since": now,
             "jobs": [dict(self._j(f"d{i}", 10.0, 0.0), ngpu=0, ram=4.0, cpus=8.0, cards=0.0) for i in range(180)]},
        ]
        s_c = dict(self._sim_snap(2), cpu_cap=16.0, cpu_room=16.0)
        with mock.patch.object(F, "FLUID_ENABLED", False):
            o_c_d, _ = self.m.simulate(now, s_c, qs_c(), set(), pol=pol_c, use=u0, cuse=u0, horizon=86400 * 5)
        with mock.patch.object(F, "FLUID_ENABLED", True):
            o_c, st_c = self.m.simulate(now, s_c, qs_c(), set(), pol=pol_c, use=u0, cuse=u0, horizon=86400 * 5)
        self.assertEqual((len(o_c), st_c), (360, {}))
        self.assertEqual(min(e["t0"] for e in o_c if e["project"] == "p2"), min(e["t0"] for e in o_c_d if e["project"] == "p2"))

    def test_simulate_ortho_retiring_big_ram_never_exceeds_ram_cap(self):
        # 复审回归（#715 #5）：高 RAM 退休 GPU 任务存活期间，正交纯 CPU 域必须退回等待该任务退休、严守物理 RAM 上限
        now = 1_000_000.0
        pol = dict(self.m.POLICY, own={"pg": "ug", "pc": "uc"})
        g_jobs = ([dict(self._j(f"g{i}", 10.0, 30.0), ram=4.0, cpus=2.0) for i in range(12)]
                  + [dict(self._j("big_ram", 20.0, 30.0), ram=56.0, cpus=2.0)]
                  + [dict(self._j(f"g2_{i}", 10.0, 30.0), ram=4.0, cpus=2.0) for i in range(200)])
        qs = [
            {"key": "qg", "kind": "queue", "project": "pg", "allowed": None, "par": 8, "since": now, "jobs": g_jobs},
            {"key": "qc", "kind": "queue", "project": "pc", "allowed": None, "par": 8, "since": now,
             "jobs": [dict(self._j(f"c{i}", 10.0, 0.0), ngpu=0, ram=4.0, cpus=2.0, cards=0.0) for i in range(200)]},
        ]
        s_64 = dict(self._sim_snap(2), room=64.0, margin=0.0, limit=64.0, cpu_cap=64.0, cpu_room=64.0)
        bk, fl_hits, orig_fp = [], [0], self.m.pure.fluid_plan
        with mock.patch.object(self.m.pure, "fluid_plan", side_effect=lambda *a, **kw: (fl_hits.__setitem__(0, fl_hits[0] + 1), orig_fp(*a, **kw))[1]):
            out, st = self.m.simulate(now, s_64, qs, set(), pol=pol, book=bk, horizon=86400 * 5)
        self.assertEqual((len(out), st), (413, {}))
        self.assertGreaterEqual(fl_hits[0], 1)
        evs = sorted([(b["t0"], b["ram"]) for b in bk] + [(b["t1"], -b["ram"]) for b in bk])
        cur = peak = 0.0
        for _, dr in evs:
            cur += dr
            peak = max(peak, cur)
        self.assertLessEqual(peak, 64.0 + 1e-6)


class SimulateExclHoldBarrierTest(SmallTest):
    """单机 simulate 跨事件形成独占预约后，满 cap 屏障破环、双独占重叠、整机与纯 CPU 屏障、离开并行窗口清旧预约等回归。"""

    def setUp(self):
        self.m = load_worker({})
        self.now = 1_000_000.0

    def _job(self, name, **kw):
        return dict({"name": name, "ngpu": 1, "vram": 10.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值",
                     "excl": None, "tag": None, "dur": 30.0, "hold": False, "cpus": 1.0, "cpu_src": "缺省 1 核",
                     "cards": 0.25}, **kw)

    def _snap(self, n_cards=1, jobs=(), **kw):
        cards = [{"i": i, "uuid": f"GPU-{i}", "total": 40000.0, "free": 40000.0, "keep": 0.0, "other": 0.0, "ka": False}
                 for i in range(n_cards)]
        return dict({"cards": cards, "ngpus": n_cards, "limit": 128.0, "room": 120.0, "margin": 8.0,
                     "cpu_cap": 16.0, "cpu_room": 16.0, "jobs": list(jobs), "ext": [], "gp": [], "cpu": None,
                     "holds": {}, "gholds": {}, "gfirst": {}, "tags": {}, "owner": set(), "who": "外部",
                     "kept": False, "cut": None, "brief": False}, **kw)

    def _ran(self, key, name, dur_min, gpus=("GPU-0",), **kw):
        return dict({"key": key, "lane": key, "project": "pr", "name": name, "t0": self.now - 60.0,
                     "t1": self.now + dur_min * 60.0, "gpus": list(gpus), "vram": {u: 8192.0 for u in gpus},
                     "ram": 1.0, "cpu": 1.0, "excl": None, "tag": None, "hold": False, "ngpu": len(gpus),
                     "use": {}, "cards": 0.25 * len(gpus)}, **kw)

    def _q(self, key, project, jobs, wait_s=0.0, par=1):
        return {"key": key, "kind": "queue", "project": project, "allowed": None, "par": par,
                "since": self.now - wait_s, "jobs": jobs}

    def test_simulate_exclusive_hold_cap_barrier_overtake(self):
        """t=0 在跑任务 10m 结束，共享 B 排前但未满 cap（1500s）放不下，独占 E 先留卡；t=10m 达 cap 破环：B 须在 10m 启动、E 在 50m 启动且无卡死。"""
        pol = dict(self.m.POLICY, own={"pr": "ur", "pe": "ue", "pb": "ub"})
        use = {"pr": 0.0, "pe": 5.0, "pb": 0.0}
        run = [self._ran("qr", "r0", 10.0, vram={"GPU-0": 35000.0})]
        qs = [
            self._q("qe", "pe", [self._job("e1", excl="gpu", dur=30.0)], wait_s=60.0),
            self._q("qb", "pb", [self._job("b1", excl=None, vram=30.0, dur=40.0)], wait_s=1500.0),
        ]
        for with_cuse in (False, True):
            kw = {"cuse": dict(use)} if with_cuse else {}
            out, stuck = self.m.simulate(self.now, self._snap(1, run), qs, set(), pol=pol, use=dict(use), **kw)
            by = {e["name"]: round((e["t0"] - self.now) / 60.0, 2) for e in out}
            self.assertEqual(stuck, {}, f"with_cuse={with_cuse}")
            self.assertEqual(by, {"b1": 10.0, "e1": 50.0}, f"with_cuse={with_cuse}")

    def test_simulate_two_exclusives_overlapping_reservations(self):
        """未满 cap 的两独占任务在合法回填窗内形成重叠预约：全部 4 种独占组合（单卡/双卡）均须在 10m 与 40m 顺序排完。"""
        pol = dict(self.m.POLICY, own={"pr": "ur", "p1": "u1", "p2": "u2"})
        use = {"pr": 0.0, "p1": 1.0, "p2": 5.0}
        for n_cards in (1, 2):
            for ex1, ex2 in (("gpu", "gpu"), ("gpu", "host"), ("host", "gpu"), ("host", "host")):
                run = [self._ran("qr", "r0", 10.0, gpus=tuple(f"GPU-{i}" for i in range(n_cards)))]
                qs = [
                    self._q("q1", "p1", [self._job("e1", ngpu=n_cards, excl=ex1, dur=30.0)], wait_s=120.0),
                    self._q("q2", "p2", [self._job("e2", ngpu=n_cards, excl=ex2, dur=5.0)], wait_s=60.0),
                ]
                out, stuck = self.m.simulate(self.now, self._snap(n_cards, run), qs, set(), pol=pol, use=dict(use))
                by = {e["name"]: round((e["t0"] - self.now) / 60.0, 2) for e in out}
                self.assertEqual(stuck, {}, f"n={n_cards} {ex1}/{ex2}")
                self.assertEqual(by, {"e1": 10.0, "e2": 40.0}, f"n={n_cards} {ex1}/{ex2}")

    def test_simulate_host_hold_cpu_barrier_progress(self):
        """单机推演中纯 CPU 在 t=0 因核不足放不下且未满 cap，整机独占先留机；t=10m 核释放且纯 CPU 满 cap 破环启动不死锁。"""
        pol = dict(self.m.POLICY, own={"pr": "ur", "pe": "ue", "pc": "uc"})
        use = {"pr": 0.0, "pe": 5.0, "pc": 0.0}
        run = [self._ran("qr", "r0", 10.0, cpu=15.0)]
        qs = [
            self._q("qe", "pe", [self._job("eh", excl="host", dur=30.0)], wait_s=60.0),
            self._q("qc", "pc", [self._job("c1", ngpu=0, vram=0.0, cpus=2.0, cards=0.0, dur=20.0)], wait_s=1500.0),
        ]
        out, stuck = self.m.simulate(self.now, self._snap(1, run), qs, set(), pol=pol, use=dict(use))
        by = {e["name"]: round((e["t0"] - self.now) / 60.0, 2) for e in out}
        self.assertEqual(stuck, {})
        self.assertEqual(by["c1"], 10.0)
        self.assertEqual(by["eh"], 30.0)

    def test_simulate_drops_hold_outside_parallel_window_and_reuse(self):
        """离开候选窗口的旧预约在 _tick 清理，且 RESERVE_REUSE 开关与未知时长下均无死锁且一致。"""
        pol = dict(self.m.POLICY, own={"pr": "ur", "pe": "ue", "pb": "ub"})
        use = {"pr": 0.0, "pe": 5.0, "pb": 0.0}
        run = [self._ran("qr", "r0", 10.0, vram={"GPU-0": 35000.0})]
        # 1) RESERVE_REUSE True/False 等价性 + 未知时长 dur=None
        F = self.m.forecast
        res_pair = []
        for reuse in (True, False):
            qs = [
                self._q("qe", "pe", [self._job("e1", excl="gpu", dur=None)], wait_s=60.0),
                self._q("qb", "pb", [self._job("b1", excl=None, vram=30.0, dur=40.0)], wait_s=1500.0),
            ]
            with mock.patch.object(F, "RESERVE_REUSE", reuse):
                out, stuck = self.m.simulate(self.now, self._snap(1, run), qs, set(), pol=pol, use=dict(use))
            self.assertEqual(stuck, {}, f"reuse={reuse}")
            res_pair.append({e["name"]: round((e["t0"] - self.now) / 60.0, 2) for e in out})
        self.assertEqual(res_pair[0], res_pair[1])
        self.assertEqual(res_pair[0]["b1"], 10.0)
        # 2) 初始快照携带已离开当前候选窗口的幽灵预约 key：_tick 立即清理，不阻挡当前请求
        S_ghost = self._snap(1, holds={"ghost_gone": {"cards": ["GPU-0"], "until": None}})
        out2, stuck2 = self.m.simulate(self.now, S_ghost, [self._q("qb", "pb", [self._job("b1", dur=20.0)])], set(), pol=pol)
        self.assertEqual(stuck2, {})
        self.assertEqual(round((out2[0]["t0"] - self.now) / 60.0, 2), 0.0)


class StuckDepFilterTest(UnitBase, SmallTest):
    """推演受阻依赖过滤（#1160）：只点名真正失败/未知/超视界的前置依赖，长列表统一按 limit=3 收口。"""

    def _job(self, name, dur=10.0, deps=(), deps_any=()):
        return {"name": name, "ngpu": 0, "vram": 0.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值",
                "excl": None, "cpus": 1.0, "cpu_src": "提示值", "tag": None, "hold": False, "dur": dur,
                "cut": None if dur is None else dur * 1.2, "deps": list(deps), "deps_any": list(deps_any),
                "gang": None, "cards": 0.0}

    def _snap(self, now):
        return {"cards": [{"i": 0, "uuid": "GPU-0", "total": 40000.0, "free": 40000.0, "keep": 0.0, "other": 0.0, "ka": False}],
                "limit": None, "room": 64.0, "margin": 8.0, "cpu_cap": 16, "cpu_room": 16.0, "jobs": [], "ext": [],
                "gp": [], "cpu": None, "holds": {}, "tags": {}, "owner": set(), "who": "外", "kept": False, "cut": None, "brief": False}

    def _bl_view(self, now):
        return self.m.shared_room(self.m.sim_snapshot(self._snap(now), None), [], now)

    def test_dep_names_limit_dedup_and_dep_block(self):
        """dep_names 默认 limit=3 截断且去重，dep_block 实时等待文案同步收口。"""
        k = self.m.dep_keys({"project": "p", "deps": ["a", "q/b", "c", "d", "e"], "deps_any": ["a", "f"]})
        self.assertEqual(self.m.dep_names(k, "p"), "a、q/b、c 等 6 个前置任务")
        self.assertEqual(self.m.dep_names(k, "p", limit=None), "a、q/b、c、d、e、f")
        self.assertEqual(self.m.dep_names(k[:3], "p"), "a、q/b、c")
        now = 1_000_000.0
        self.w.dep_idx = {("p", f"f{i}"): "failed" for i in range(5)}
        self.w.dep_idx.update({("p", f"w{i}"): "pending" for i in range(5)})
        self.w.dead = {("p", f"f{i}") for i in range(5)}
        self.w.dep_lanes, self.w.dep_where, self.w.ends = [], {}, {}
        st_f, why_f = self.w.dep_block({"project": "p", "name": "agg", "deps": [f"f{i}" for i in range(5)], "deps_any": []}, now)
        self.assertEqual(st_f, "failed")
        self.assertIn("f0、f1、f2 等 5 个前置任务 跑失败了", why_f)
        self.assertNotIn("f4", why_f)
        st_w, why_w = self.w.dep_block({"project": "p", "name": "agg", "deps": [f"w{i}" for i in range(5)], "deps_any": []}, now)
        self.assertEqual(st_w, "wait")
        self.assertIn("等 w0、w1、w2 等 5 个前置任务 跑完", why_w)
        self.assertNotIn("w4", why_w)

    def test_dep_blocked_semantics(self):
        """dep_blocked 精确区分 failed / unknown / late，过滤已完成与 afterany 已失败项。"""
        now = 1_000_000.0
        keys = self.m.dep_keys({
            "project": "p",
            "deps": ["done0", "ok_t1", "bad1", "unk_none", "unk_miss", "unk_nan", "trans_dead", "late1"],
            "deps_any": ["any_dead", "any_unk", "bad1"],
        })
        ends = {
            ("p", "done0"): 0, ("p", "ok_t1"): now + 600, ("p", "unk_none"): None,
            ("p", "unk_nan"): float("nan"), ("p", "trans_dead"): now + 300, ("p", "late1"): now + 9999,
        }
        failed, unknown, late = self.m.dep_blocked(
            keys, ends, dead={("p", "bad1"), ("p", "any_dead")},
            dead_deps={("p", "trans_dead")}, horizon_end=now + 3600,
        )
        self.assertEqual([x[1] for x in failed], ["bad1"])
        self.assertEqual([x[1] for x in unknown], ["unk_none", "unk_miss", "unk_nan", "trans_dead", "any_unk"])
        self.assertEqual([x[1] for x in late], ["late1"])

    def test_thirty_deps_only_names_single_unknown_in_sim_and_backlog(self):
        """30 个 after= 中 29 个已完成/已排上有有限 t1、仅 1 个无估时：simulate 与 backlog_sched 均只点名那 1 个。"""
        now = 1_000_000.0
        done_deps = [f"done_{i}" for i in range(15)]
        sched_deps = [f"ok_{i}" for i in range(14)]
        all_deps = done_deps + sched_deps + ["unk_one"]
        ends = {("p", n): 0 for n in done_deps}
        ends[("p", "unk_one")] = None
        up_jobs = [self._job(n, dur=10.0) for n in sched_deps]
        agg = self._job("agg", dur=10.0, deps=all_deps)
        qs = [
            {"key": "q_up", "kind": "queue", "project": "p", "allowed": None, "since": now, "jobs": up_jobs},
            {"key": "q_agg", "kind": "queue", "project": "p", "allowed": None, "since": now, "jobs": [agg]},
        ]
        _, sim_stuck = self.m.simulate(now, self._snap(now), qs, set(), ends=dict(ends), dead=set())
        self.assertEqual(sim_stuck["q_agg"], "agg 等的 unk_one 跑不成或不知道何时跑完")
        lists = [
            {"key": "l_up", "project": "p", "par": 4, "since": now, "run": [], "hosts": ["h1"], "jobs": up_jobs},
            {"key": "l_agg", "project": "p", "par": 1, "since": now, "run": [], "hosts": ["h1"], "jobs": [agg]},
        ]
        _, bl_stuck = self.m.backlog_sched(now, lists, {"h1": self._bl_view(now)}, ends=dict(ends), dead=set())
        self.assertEqual(bl_stuck["l_agg"], "agg 等的 unk_one 跑不成或不知道何时跑完")

    def test_failed_deps_prioritized_and_clipped_in_sim_and_backlog(self):
        """29 个 after= 中 5 个跑失败、24 个正常已排上：优先点名失败项并收口为前 3 个 + 等 5 个，绝不混入正常项。"""
        now = 1_000_000.0
        ok_deps = [f"ok_{i}" for i in range(24)]
        fail_deps = [f"fail_{i}" for i in range(1, 6)]
        ends = {("p", n): now + 600 for n in ok_deps}
        dead = {("p", n) for n in fail_deps}
        agg = self._job("agg", dur=10.0, deps=ok_deps + fail_deps)
        q = [{"key": "q_agg", "kind": "queue", "project": "p", "allowed": None, "since": now, "jobs": [agg]}]
        _, sim_stuck = self.m.simulate(now, self._snap(now), q, set(), ends=dict(ends), dead=set(dead))
        self.assertEqual(sim_stuck["q_agg"], "agg 等的 fail_1、fail_2、fail_3 等 5 个前置任务 跑失败了")
        lists = [{"key": "l_agg", "project": "p", "par": 1, "since": now, "run": [], "hosts": ["h1"], "jobs": [agg]}]
        _, bl_stuck = self.m.backlog_sched(now, lists, {"h1": self._bl_view(now)}, ends=dict(ends), dead=set(dead))
        self.assertEqual(bl_stuck["l_agg"], "agg 等的 fail_1、fail_2、fail_3 等 5 个前置任务 跑失败了")
        # 混合：2 失败 + 1 未知 + 24 正常 → 仅点名失败与未知项
        mix_agg = self._job("mix", dur=10.0, deps=ok_deps + ["fail_1", "fail_2", "ghost_x"])
        _, mix_stuck = self.m.simulate(now, self._snap(now), [dict(q[0], jobs=[mix_agg])], set(), ends=dict(ends), dead=set(dead))
        self.assertEqual(mix_stuck["q_agg"], "mix 等的 fail_1、fail_2 跑失败了，另有 ghost_x 跑不成或不知道何时跑完")

    def test_afterany_over_horizon_and_fallback_boundaries(self):
        """afterany 已失败项被过滤、超视界项精准点名、极端边界回退原 dep_keys 不丢原因。"""
        now = 1_000_000.0
        ends = {("p", f"ok_{i}"): 0 for i in range(5)}
        dead = {("p", "dead_any")}
        # 1) afterany=dead_any（已满足）+ ok_0..4（已完成）+ unk_any（未知）→ 只点名 unk_any
        j_any = self._job("j_any", dur=10.0, deps_any=["dead_any", "ok_0", "unk_any"])
        q = [{"key": "qa", "kind": "queue", "project": "p", "allowed": None, "since": now, "jobs": [j_any]}]
        _, st_any = self.m.simulate(now, self._snap(now), q, set(), ends=dict(ends), dead=set(dead))
        self.assertEqual(st_any["qa"], "j_any 等的 unk_any 跑不成或不知道何时跑完")
        # 2) afterany 全满足（含已失败）→ 正常排上不进 stuck
        j_ok = self._job("j_ok", dur=10.0, deps_any=["dead_any", "ok_0"])
        out_ok, st_ok = self.m.simulate(now, self._snap(now), [dict(q[0], jobs=[j_ok])], set(), ends=dict(ends), dead=set(dead))
        self.assertEqual((len(out_ok), st_ok), (1, {}))
        # 3) 真实双推演入口超视界依赖精确点名，不误混已完成前置
        j_late = self._job("j_late", dur=10.0, deps=["ok_0", "ok_1", "too_far"])
        late_ends = {("p", "ok_0"): 0, ("p", "ok_1"): now + 60, ("p", "too_far"): now + 7200}
        _, st_lsim = self.m.simulate(now, self._snap(now), [dict(q[0], jobs=[j_late])], set(), ends=dict(late_ends), horizon=3600)
        self.assertEqual(st_lsim["qa"], "j_late 等的 too_far 推演视界内跑不完")
        bl_late = [{"key": "la", "project": "p", "par": 1, "since": now, "run": [], "hosts": ["h1"], "jobs": [j_late]}]
        _, st_lbl = self.m.backlog_sched(now, bl_late, {"h1": self._bl_view(now)}, ends=dict(late_ends), horizon=3600)
        self.assertEqual(st_lbl["la"], "j_late 等的 too_far 推演视界内跑不完")

    def test_stuck_fallback_dead_cycle_and_scoped_dep_names(self):
        """极端兜底、成组自环 dead_deps 与普通用户脱敏视图 dep_names 计数准确性。"""
        now, F = 1_000_000.0, self.m.forecast
        dk_fb = self.m.dep_keys({"project": "p", "deps": ["d1", "d2", "d3", "d4"]})
        msg_fb = F._stuck_reason("k", None, {"name": "b"}, None, None, "p", dk_fb,
                                 ends={("p", f"d{i}"): now + 60 for i in range(1, 5)}, horizon_end=now + 3600)
        self.assertEqual(msg_fb, "b 等的 d1、d2、d3 等 4 个前置任务 跑不成或不知道何时跑完")
        msg_cyc = F._stuck_reason("k", None, {"name": "ga"}, None, None, "p", dk_fb,
                                  ends={("p", f"d{i}"): 0 for i in range(1, 5)}, dead_deps={("p", "ga")})
        self.assertEqual(msg_cyc, "ga 陷入依赖成环，不会放行")
        self.assertNotIn("等的  跑", F._stuck_reason("k", None, {"name": "ga"}, None, None, "p", (), ends={}, dead_deps=set()))
        # 普通用户 format_status 脱敏：本人 3 项 + 他人 2 个不同项目任务，计为 5 个且不泄露原名
        st = {"t": now, "plan": {"lanes": [{"project": "p", "jobs": [
            {"name": "agg", "t0": now + 600, "wait": [["p", "a"], ["p", "b"], ["p", "c"], ["other1", "secret1"], ["other2", "secret2"]]}
        ]}]}}
        txt = self.m.format_status(st, False, None, projects={"p"})
        self.assertIn("等 a、b、c 等 5 个前置任务 跑成功", txt)
        self.assertNotIn("secret1", txt)
        self.assertNotIn("secret2", txt)


class ClaimSyncTest(UnitBase, MediumTest):
    def setUp(self):
        super().setUp()
        self.now = self.hosts.freeze(1_700_000_000.0)
        self.cards(40000)
        self.pol = dict(self.m.POLICY, pool="pool", pool_hosts=["t", "z"], claim=[dict(pool="pool", projects=None)])
        self.q, = self.hosts.queues({"lane": ["# labmon: par=2", "up|true # gpus=0 est_min=2",
                                              "down|true # gpus=0 after=up est_min=1"]}, "p")
        q = self.q
        q["shared"] = "pool"
        self.state = Path(q["state"])
        self.state.mkdir(parents=True, exist_ok=True)
        self.w.queue_durs([q])
        self.write_claim(0)
        room = self.m.shared_room(self.w.snapshot({}, now=self.now), [], self.now, nrun=0)
        self.peer = dict(t=self.now - 1, caps=list(self.m.CAPS), shared_pools=["pool"], shared_scope={"pool": None},
                         shared_lists=[dict(root=q["root"], jobs=q["jobs"], project="p", pool="pool", take=True)],
                         shared_room=room, share=dict(pool="pool"))
        self.w.peer_st = {"z": self.peer}

    def write_claim(self, pid, attempt=2):
        (self.state / "current").write_text(self.m.cur_line("up", pid, self.now, "z", attempt) + "\n")

    def publish(self, attempt, end):
        q = self.q
        start = self.now if attempt == 2 else self.now - 60
        self.peer["running"] = [dict(project="p", name="up", root=q["root"], queue=q["jobs"],
                                     pid=42, t0=start, stop=q["stop"], attempt=attempt, joint=q["key"] if q.get("joint") else None)]
        row = dict(name="up", run=True, t0=start, t1=end)
        self.peer["plan"] = dict(lanes=[dict(project="p", root=q["root"], queue=q["jobs"], jobs=[row])])
        self.w.peer_ends = {"z": self.m.pure.forecast_ends(self.peer)}
        self.w.dep_where = {("p", "up"): ("z", 0, None)}

    def forecast(self, elapsed=0):
        self.w.forecast([self.q], [], {}, self.now + elapsed, self.pol)
        self.assertFalse(self.w.forecast_diag["aborted"])
        return next((l for l in self.w.plan["lanes"] if l["project"] == "p"), {})

    def assert_wait(self, lane, alert=False):
        self.assertFalse(lane.get("jobs"))
        self.assertEqual(bool(lane.get("stuck")), alert, lane.get("stuck"))
        self.assertEqual(lane.get("stuck_dep"), "down" if alert else None)
        self.assertIsNone(self.w.ends.get(("p", "up")))

    def test_handshake_and_refresh(self):
        self.assert_wait(self.forecast())
        self.write_claim(42)
        self.assert_wait(self.forecast(1))
        self.assertEqual(self.w.forecast_diag["reason"], "hit")
        self.peer["t"] = self.now + 2
        self.publish(2, self.now + 120)
        lane = self.forecast(2)
        self.assertEqual(self.w.forecast_diag["reason"], "changed")
        self.assertFalse(lane.get("stuck") or lane.get("stuck_dep"))
        self.assertEqual([(r["name"], r["t0"]) for r in lane["jobs"]], [("down", self.now + 120)])

    def test_claim_waits_for_covered_end(self):
        self.write_claim(42)
        self.peer["t"] = self.now
        self.publish(2, self.now + 120)
        row = self.peer["plan"]["lanes"][0]["jobs"][0]
        row["partial_end"] = True
        self.assert_wait(self.forecast())
        del row["partial_end"]
        self.assertEqual(self.forecast(1)["jobs"][0]["t0"], self.now + 120)

    def test_expire_on_cache_hit(self):
        grace = self.m.CLAIM_SYNC_GRACE_S
        self.assert_wait(self.forecast())
        self.assert_wait(self.forecast(grace - 1))
        self.assertEqual(self.w.forecast_diag["reason"], "hit")
        self.assert_wait(self.forecast(grace), True)
        self.assertIn("shared.claims", self.w.forecast_diag["changed"])

    def test_previous_attempt_and_missing_estimate(self):
        self.write_claim(42)
        self.publish(1, self.now + 60)
        self.assert_wait(self.forecast())
        self.publish(2, None)
        self.assert_wait(self.forecast(1), True)
        self.assertEqual(self.w.forecast_diag["reason"], "changed")

    def test_confirmed_without_eta_then_first_end(self):
        self.write_claim(42)
        self.assert_wait(self.forecast())
        self.peer["t"] = self.now + 1
        self.publish(2, None)
        self.assert_wait(self.forecast(1), True)
        self.publish(2, self.now + 75)
        self.assertEqual(self.forecast(2)["jobs"][0]["t0"], self.now + 75)
        self.assertEqual(self.w.forecast_diag["reason"], "changed")

    def test_active_stop_is_not_an_end(self):
        self.write_claim(42)
        self.publish(2, self.now + 60)
        self.peer["running"][0]["killing"] = self.now
        self.assert_wait(self.forecast(), True)

    def test_peer_lost_or_refreshed_without_run(self):
        self.assert_wait(self.forecast())
        self.peer["t"] = self.now
        self.assert_wait(self.forecast(1), True)
        self.peer["t"] -= 1
        self.assert_wait(self.forecast(2))
        self.w.peer_st.clear()
        self.assert_wait(self.forecast(3), True)


    def test_joint_and_per_host(self):
        q = self.q
        q.update(joint=dict(id=q["key"]), shared=self.m.DOMAIN, generation=1,
                 _hosts={"t": "pool", "z": "pool"}, per_host=1)
        self.peer.update(joint_scope={q["key"]: "p"})
        self.peer["shared_lists"][0].update(joint=q["key"], generation=1, pool=self.m.DOMAIN)
        self.publish(1, self.now + 60)
        self.assert_wait(self.forecast())
        self.assertTrue(self.w.shq[q["key"]]["fc"])
        self.peer["shared_lists"][0]["generation"] = 2
        self.assert_wait(self.forecast(1), True)
        self.peer["shared_lists"][0]["generation"] = 1
        self.publish(2, self.now + 120)
        self.assertEqual(self.forecast(2)["jobs"][0]["t0"], self.now + 120)

    def test_no_grace_without_identity_or_consumer(self):
        self.write_claim(42, None)
        self.assert_wait(self.forecast(), True)
        self.write_claim(42)
        self.peer["shared_lists"].clear()
        self.assert_wait(self.forecast(1), True)

    def test_no_history_without_matching_run(self):
        self.publish(1, self.now + 60)
        self.peer["t"] = self.now
        self.peer["running"].clear()
        self.assert_wait(self.forecast(), True)
        self.publish(2, self.now + 60)
        self.peer["running"][0].pop("attempt")
        self.assert_wait(self.forecast(1), True)
        self.peer["running"][0]["attempt"] = 2
        self.peer["plan"]["lanes"][0]["jobs"][0]["t0"] -= 60
        self.assert_wait(self.forecast(2), True)

    def test_terminal_mark(self):
        (self.state / "up.failed").touch()
        self.assert_wait(self.forecast(), True)

    def test_many_claims_read_current_once(self):
        q = self.q
        names = ["up"] + ["up%d" % i for i in range(self.m.PAR_MAX - 1)]
        rows = ["# labmon: par=%d" % self.m.PAR_MAX] + [n + "|true # gpus=0 est_min=1" for n in names]
        rows.extend("d%d|true # gpus=0 after=%s est_min=1" % (i, names[i % len(names)]) for i in range(1000))
        Path(q["jobs_path"]).write_text("\n".join(rows) + "\n")
        self.w.queue_durs([q])
        (self.state / "current").write_text("".join(self.m.cur_line(n, 0, self.now, "z", 2) + "\n" for n in names))
        self.peer["running"] = [dict(name=n, project="p", attempt=1, root=q["root"], queue=q["jobs"]) for n in names]
        with mock.patch.object(self.m.queue, "read_current", wraps=self.m.read_current) as read:
            data = self.m.forecast.build_forecast_input(self.w, [q], [], {}, self.now, self.pol)
            read.assert_called_once_with(q["state"])
        self.assertEqual(len(data.dependencies["syncing"]), len(names))
        self.assertEqual(len(data.queues[1][q["key"]]["jobs"]), 1000)
        with mock.patch("builtins.open", side_effect=AssertionError("求解重复读盘")), \
                mock.patch("os.listdir", side_effect=AssertionError("求解重新扫盘")):
            result = self.m.forecast.solve_forecast(data)
        self.assertFalse(any(l.get("stuck") or l.get("stuck_dep") for l in result["plan"]["lanes"]))


if __name__ == "__main__":
    unittest.main()
