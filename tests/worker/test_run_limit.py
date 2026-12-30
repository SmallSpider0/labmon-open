"""短时池的等效计时、接管与推演。只用离线合成记录。"""
import json
import signal
from pathlib import Path
from unittest.mock import patch

from labmon import config, worker
from labmon.worker import common, pure, runtime, sched
from labmon.worker.forecast_result import ForecastMixin
from tests.sizes import MediumTest, SmallTest
from tests.worker.helpers import UnitBase, running_entry
from tests.worker.test_backlog import T, row, view
from tests.worker import test_admission, test_forecast
from tests.worker.test_joint_worker import JointWorkers


class EquivRateTest(SmallTest):
    def test_card_rates(self):
        cards = [dict(uuid=k, total=40000) for k in ("a", "b")]
        jobs = [dict(gpus=["a"], est=dict(vram=1)) for _ in range(4)]

        def rates(rows, full=("a",)):
            shares, result = pure.gpu_accounting(rows, cards, full=full)
            self.assertEqual(shares, pure.gpu_shares(rows, cards, full=full))
            return [result[id(j)] for j in rows]
        self.assertEqual(rates(jobs[:1]), [1])
        self.assertEqual(rates(jobs[:2]), [.5, .5])
        self.assertEqual(rates(jobs), [.5] * 4)
        self.assertEqual(rates(jobs, ()), [1] * 4)
        self.assertEqual(rates([dict(jobs[0], gpus=["a", "b"]), jobs[1]]), [.75, .5])
        self.assertEqual(rates([dict(jobs[0], gpus=["a", "b"]), *jobs[1:]])[0], .625)
        for kw in (dict(excl="gpu"), dict(excl="host"), dict(use=dict(sus_on=True)), dict(vrel=1),
                   dict(use=dict(vram=0)), dict(ngpu=0, gpus=[]), dict(ext=True), dict(name="hold")):
            self.assertEqual(rates([dict(jobs[0], **kw), jobs[1]]), [1, 1])
        self.assertEqual(rates([dict(j, gpus=["c"]) for j in jobs], ("c",)), [1] * 4)
        cards[0]["unacct_busy"] = True
        self.assertEqual(rates(jobs), [1] * 4)

    def test_exemption_and_source(self):
        rule = dict(pool="pool-short", max_job_min=10, job_limit_exempt_projects=["admin"])
        pol = dict(claim=[rule])
        r = dict(project="p", name="job_s0", stop="boundary", shared="pool-short")
        self.assertEqual(pure.run_limits(pol, r)["pool_max_job_min"], 10)
        for changed in (dict(project="admin"), dict(name="hold"), dict(shared=pure.DOMAIN)):
            self.assertIsNone(pure.run_limits(pol, dict(r, **changed))["pool_max_job_min"])
        self.assertEqual(pure.run_limits(rule, dict(r, shared=pure.DOMAIN))["pool_max_job_min"], 10)
        self.assertIsNone(pure.run_limits(dict(rule, admin_priority=False), dict(r, project="admin"))["pool_max_job_min"])

    def test_overrun_history(self):
        h = dict(project="p", name="job_s0", tag="batch", min=0, t1=10, kind="overrun", rc="unknown",
                 pool_max_job_min=30, overrun_triggered=True, equiv_run_min=30)
        next_job = dict(project="p", name="job_s1", est_min=5)
        ix = sched.HistIndex([])
        ix.add([h], 1)
        self.assertFalse(ix.ok_all or ix.interrupts or ix.completed or pure.usage_result(h))
        for req in (next_job, dict(next_job, name="another", tag="batch")):
            evidence = pure.admit_minutes(ix.admit, req)
            self.assertEqual(pure.job_limit_hit(30, False, False, evidence), "job_too_long")
            self.assertEqual(sched.duration([h], req)["min"], 5)
        rule = dict(project="p", all_tags=True, t=11, dur=True)
        self.assertEqual(sched.duration([h], next_job, resets=[rule])["admit_min"], 5)
        ix.add([dict(project="p", tag="batch", kind="queue", name="job_s1", min=6, equiv_run_min=6, rc="0", t1=20+i)
                for i in range(pure.HIST_N)], 2)
        self.assertEqual(pure.admit_minutes(ix.admit, next_job), 6)

    def test_only_wall_kills(self):
        j = dict(pool_max_job_min=1, mono_t0=0, equiv_rate=.5)
        self.assertIsNone(runtime.due(j, 120, 120))
        self.assertTrue(runtime.reached(j))
        j["timeout_min"] = 3
        self.assertIsNone(runtime.due(j, 179, 179))
        self.assertEqual(runtime.due(j, 180, 180), ("task_wall", 3))


class RunClockTest(UnitBase, MediumTest):
    def setUp(self):
        super().setUp()
        self.now = self.hosts.now()
        self.cards(40960, total=40960)
        self.w.gp_ok = True
        self.hosts.clock.monotonic = self.hosts.now
        Path(self.m.SLOTS).mkdir(parents=True, exist_ok=True)

    def test_fit_guard(self):
        doc = dict(max_job_min=10, job_limit_exempt_projects=[], job_limit_until=self.now+300)
        doc["job_limit_revision"] = pure.limit_revision(doc)
        Path(self.w.p.sched).write_text(json.dumps(doc))
        helper = test_admission.AdmissionUnitTest
        self.hosts.queues({"lane": [n+"|true # est_min=3 gpus=1 vram=2" for n in ("job_s0", "job_s1", "other")]}, project="p")
        self.hosts.register("t", "lane", "p")
        helper.fit_two_cards(self, running=[])
        rc, text = helper.fit_list_out(self, self.d / "lane", project="p")
        self.assertEqual(rc, 0)
        self.assertIn("job_s0 ←", text)
        self.assertNotIn("job_s1 ←", text)
        self.assertIn("other ←", text)
        self.assertIn("试跑", text)
        self.hosts.usage("t", [dict(kind="overrun", name="job_s0", project="p", min=0, t0=self.now, t1=self.now,
                                    rc="unknown", pool_max_job_min=10, equiv_run_min=10)])
        self.assertIn(pure.OVERRUN_WHY, helper.fit_out(self, ["job_s1"], project="p")["job_s1"])

    def test_process_query_gap_stops_compensation(self):
        w = self.w
        w.ufull.add("GPU-a")
        for k in "ab":
            w._add_running(running_entry(k, "p", ["GPU-a"], t0=self.now, key=k), new=True)
        a = w.running["a"]
        self.assertEqual(a["equiv_rate"], .5)
        self.hosts.advance(60)
        w.gp_ok = False
        w.gpu_sample(self.now + 60)
        self.assertEqual((a["equiv_run_s"], a["equiv_rate"]), (30, 1))
        self.hosts.advance(60)
        w.gp_ok = True
        w.gpu_sample(self.now + 120)
        self.assertEqual((a["equiv_run_s"], a["equiv_rate"]), (90, .5))

    def test_window_and_stale(self):
        w = self.w
        for name in ("a", "b"):
            w._add_running(running_entry(name, "p", ["GPU-a"], t0=self.now, key=name), new=True)
        for count, util, rate in ((2, 100, 1), (3, 90, .5), (3, 85, .5), (3, 84, 1), (3, 100, .5)):
            w.uwin["GPU-a"] = [(self.now-i, util) for i in range(count)]
            w.refresh_ufull(w.info["gpus"], self.now)
            w.gpu_sample(self.now)
            self.assertEqual(w.running["a"]["equiv_rate"], rate)
        self.hosts.advance(20)
        w._stale_cards()
        self.assertEqual(w.running["a"]["equiv_run_s"], 10)
        self.assertEqual(w.running["a"]["equiv_rate"], 1)

    def test_transition(self):
        a, b = [running_entry(k, "p", ["GPU-a"], t0=self.now, key=k) for k in "ab"]
        w = self.w
        w._add_running(a, new=True)
        self.hosts.advance(10)
        w.ufull.add("GPU-a")
        w._add_running(b, new=True)
        self.hosts.advance(10)
        b["use"]["sus_on"] = True
        w.gpu_sample(self.now+20)
        self.assertEqual((a["equiv_run_s"], b["equiv_run_s"]), (15, 5))
        self.hosts.advance(10)
        b["use"].pop("sus_on")
        w.gpu_sample(self.now+30)
        self.hosts.advance(10)
        b["vrel"] = self.now+40
        w.gpu_sample(self.now+40)
        self.assertEqual((a["equiv_run_s"], b["equiv_run_s"]), (30, 20))
        self.hosts.advance(10)
        b.pop("vrel")
        w.gpu_sample(self.now+50)
        self.hosts.advance(10)
        w.ufull.clear()
        w.gpu_sample(self.now+60)
        self.assertEqual((a["equiv_run_s"], b["equiv_run_s"]), (45, 35))

    def test_evidence_failure_keeps_claim(self):
        w = self.w
        j = running_entry("job_s0", "p", t0=self.now, root=str(self.d))
        j.update(pool_max_job_min=1)
        w._add_running(j, new=True)
        self.hosts.advance(60)
        path = self.d / "job_s0.rc"
        with patch.object(w, "alive_job", return_value=True), patch.object(w, "usage_add", side_effect=OSError()):
            w.check_timeouts()
            path.write_text("0")
            self.hosts.advance(12)
            w.finish(j["key"])
            self.assertIn(j["key"], w.running)
            self.assertFalse((self.d / "job_s0.done").exists())
        with patch.object(w, "done_after"):
            w.finish(j["key"])
        evidence, final = self.m.load_jsonl(w.p.usage)
        self.assertEqual((evidence["kind"], final["rc"]), ("overrun", "0"))
        self.assertEqual((evidence["equiv_run_s"], final["equiv_run_s"]), (60, 72))

    def test_finished_at_limit(self):
        w = self.w
        j = running_entry("job_s0", "p", t0=self.now, root=str(self.d))
        j.update(pool_max_job_min=1, timeout_min=1)
        w._add_running(j, new=True)
        self.hosts.advance(60)
        (self.d / "job_s0.rc").write_text("0")
        with patch.object(w, "alive_job", return_value=True), patch.object(w, "send_signal") as send:
            w.check_timeouts()
            send.assert_not_called()
        self.assertFalse(j.get("overrun_triggered"))
        self.assertFalse(j.get("timeout_hit"))
        w.running.clear()

    def test_slot_restart(self):
        w = self.w
        req = self.req(name="job_s0", timeout_min=4, stop="boundary")
        req.update(pool_max_job_min=1)
        w.grant(req, [])
        Path(self.m.SLOTS, "1.req").write_text(json.dumps(dict(pid=1, project="p", name=req["name"], timeout_min=9, gpus=0)))
        w.running["r"]["equiv_rate"] = .5
        w.write_status([], [], {}, w.policy(), {}, self.hosts.advance(40))
        st = json.loads(Path(w.p.status).read_text())
        self.assertEqual(st["caps"], ["scratch1", "shq1", "shq2", "dom1", "joint1", "hpref1", "deps1", "deps2",
                                      "gstop1", "expand1", "fair_scope1", "joblimit1", "per_host1", "jobguard1", "jobmigrate1"])
        self.assertEqual(st["running"][0]["equiv_run_s"], 20)
        self.hosts.advance(30)
        w = self.hosts.worker("t")
        with patch.object(self.m, "cmdline", return_value="job"):
            w.slot_reqs()
        j = w.running["slot:1"]
        self.assertEqual((j["equiv_run_s"], j["timeout_min"], j["pool_max_job_min"]), (50, 4, 1))
        self.hosts.advance(10)
        with patch.object(w, "alive_job", return_value=True), patch.object(w, "send_signal") as send, patch.object(w, "_pid_reused", return_value=False):
            w.check_timeouts()
            w.check_timeouts()
            send.assert_not_called()
        status = json.loads(Path(w.p.status).read_text())["running"][0]
        self.assertEqual((status["overrun_triggered"], status["equiv_run_min"]), (True, 1))
        self.assertNotIn("killing", {k for k, v in status.items() if v})
        w = self.hosts.worker("t")
        with patch.object(self.m, "cmdline", return_value="job"):
            w.slot_reqs()
        self.assertTrue(w.running["slot:1"]["overrun_triggered"])
        w.finish("slot:1")
        evidence, rec = self.m.load_jsonl(w.p.usage)
        self.assertEqual((evidence["kind"], rec["equiv_run_s"]), ("overrun", 60))
        self.assertFalse(rec["requeued"])
        self.assertTrue(pure.exit_ok(rec))

    def test_queue_timeout_exit_zero(self):
        w = self.w
        j = running_entry("job_s0", "p", t0=self.now, root=str(self.d))
        j.update(timeout_min=1, pool_max_job_min=10, stop="boundary")
        w._add_running(j, new=True)
        self.hosts.advance(60)
        with patch.object(w, "alive_job", return_value=True), patch.object(w, "send_signal") as send:
            w.check_timeouts()
            send.assert_called_once_with(j, signal.SIGTERM)
        (self.d / "job_s0.rc").write_text("0")
        w.finish(j["key"])
        self.assertIn("等效独跑", (self.d / "job_s0.failed").read_text())
        rec, = self.m.load_jsonl(w.p.usage)
        self.assertEqual((rec["timeout_kind"], rec["rc"], rec["timeout_min"]), ("task_wall", None, 1))
        w.reload_hist()
        self.assertFalse(sched.HistIndex(w.hist).admit)
        self.assertEqual(rec["fail_reason"], "timeout")

    def test_restart_during_grace(self):
        w = self.w
        req = self.req(name="job_s0", timeout_min=1, pool_max_job_min=2, stop="boundary")
        w.grant(req, [])
        Path(self.m.SLOTS, "1.req").write_text(json.dumps(dict(pid=1, project="p", name=req["name"], gpus=0)))
        w.write_status([], [], {}, w.policy(), {}, self.hosts.advance(50))
        with patch.object(w, "alive_job", return_value=True), patch.object(w, "send_signal") as send, patch.object(w, "_pid_reused", return_value=False):
            self.hosts.advance(10)
            w.check_timeouts()
            send.assert_called_once_with(w.running["r"], signal.SIGTERM)
        w = self.hosts.worker("t")
        with patch.object(self.m, "cmdline", return_value="job"):
            w.slot_reqs()
        j = w.running["slot:1"]
        self.assertEqual(j["timeout_kind"], "task_wall")
        with patch.object(w, "alive_job", return_value=True), patch.object(w, "send_signal") as send, patch.object(w, "_pgrp_alive", return_value=True):
            self.hosts.advance(9)
            w.poll_kills()
            send.assert_not_called()
            self.hosts.advance(1)
            w.poll_kills()
            send.assert_called_once_with(j, signal.SIGKILL)
        w.finish("slot:1")
        rec, = self.m.load_jsonl(w.p.usage)
        self.assertEqual((rec["timeout_kind"], rec["equiv_run_s"]), ("task_wall", 60))

    def test_current_before_status(self):
        q, = self.hosts.queues({"q": ["job_s0|true # timeout_min=90 gpus=0"]}, project="p")
        path = Path(q["state"])
        path.mkdir(parents=True, exist_ok=True)
        old = dict(pool_max_job_min=30, timeout_min=15)
        line = self.m.cur_line("job_s0", 30001, self.now-60, self.w.host)
        (path / "current").write_text(line + runtime.token(old) + "\n")
        with patch.object(self.m, "alive", return_value=True), patch.object(self.m.measure, "gpu_table", return_value=[]):
            self.w.adopt(q, self.m.read_current(q["state"])[0])
        j, = self.w.running.values()
        self.assertEqual((j["pool_max_job_min"], j["timeout_min"]), (30, 15))
        self.assertAlmostEqual(j["equiv_run_s"], 60, delta=1)


class RunForecastTest(SmallTest):
    now = T
    snap, q, ran = (test_forecast.SimulateTest.snap, test_forecast.SimulateTest.q, test_forecast.SimulateTest.ran)

    def test_canary_window(self):
        snap = self.snap([(0, "a", 40000), (1, "b", 40000)], [])
        def run(known):
            jobs = [dict(row(n, 4, excl="gpu"), admit_min=4, known_short=known) for n in ("job_s0", "job_s1", "other")]
            lane = dict(self.q("a", jobs, project="p"), par=2)
            result, _ = worker.simulate(T, snap, [lane], set(), pol=dict(common.POLICY, max_job_min=10))
            return {r["name"]: r for r in result}
        guarded = run(False)
        self.assertGreaterEqual(guarded["job_s1"]["t0"], guarded["job_s0"]["t1"])
        self.assertLess(guarded["other"]["t0"], guarded["job_s0"]["t1"])
        stable = run(True)
        self.assertLess(stable["job_s1"]["t0"], stable["job_s0"]["t1"])

    def test_dependency(self):
        snap = self.snap([(0, "a", 40000)], [])
        jobs = [row("job_s0", 60), row("job_s1", 3, deps=["job_s0"]), dict(row("job_s2", 1), deps_any=["job_s0"])]
        qs = [self.q(str(i), [dict(j, admit_min=5)], project="p") for i, j in enumerate(jobs)]
        pol = dict(common.POLICY, max_job_min=10)
        result, _ = worker.simulate(T, snap, qs, set(), pol=pol)
        self.assertEqual(len(result), 3)
        first = result[0]
        self.assertEqual((first["overrun_at"], first["t1"]), (T+600, T+3600))
        self.assertTrue(first["overrun_risk"])
        self.assertNotIn("truncated", first)
        self.assertTrue(all(j["t0"] >= first["t1"] for j in result[1:]))
        self.assertEqual(pure.forecast_ends(dict(plan=dict(lanes=[dict(project="p", jobs=result)])))["p", "job_s0"], T+3600)
        result, _ = worker.simulate(T, snap, qs, set(), pol=dict(pol, job_limit_exempt_projects=["p"]))
        self.assertNotIn("overrun_at", result[0])

    def test_joint_replay_and_explicit_wall(self):
        snap = self.snap([(0, "a", 40000)], [])
        q = self.q("a", [dict(row("job_s0", 60), timeout_min=6)], project="p")
        next_q = self.q("b", [row("job_s1", 5, deps=["job_s0"])], project="p")
        pol = dict(common.POLICY, max_job_min=10, job_limit_exempt_projects=["p"])
        result, _ = worker.simulate(T, snap, [q, next_q], set(), pol=pol)
        first, = result
        self.assertEqual((first["timeout_kind"], first["timeout_at"], first["t1"]), ("task_wall", T+360, T+370))
        self.assertIsNone(first["pool_max_job_min"])
        clock = dict(natural_t1=T+7200, timeout_at=T+360, timeout_risk=True, truncated=True,
                     timeout_kind="task_wall", pool_max_job_min=None)
        _, adj = ForecastMixin._forecast_apply_bl_adj(snap, result, {0: (T+370, None, clock)})
        replay, _ = worker.simulate(T, snap, [q, next_q], set(), pol=pol, _ext_adj=adj)
        self.assertEqual(replay, result)
        self.assertEqual(replay[0]["natural_t1"], T+7200)

    def test_dynamic_rate(self):
        a = dict(self.ran("a", "job_s0", 60, 1000), pool_max_job_min=10, equiv_run_s=120)
        b = self.ran("b", "job_s1", 4, 1000)
        snap = dict(self.snap([(0, "A", 40000)], [a, b]), ufull={"A"})
        live = []
        worker.simulate(T, snap, [], set(), live_out=live)
        self.assertEqual(live[0]["t1"], T + 3600)
        self.assertEqual(live[0]["overrun_at"], T + 600)
        self.assertEqual(live[0]["natural_t1"], T + 3600)
        self.assertNotIn("timeout_risk", live[1])
        room = worker.shared_room(snap, live, T, nrun=2)
        host = worker._RoomHost(json.loads(json.dumps(room)))
        self.assertEqual(host.own[0]["natural_t1"], T+3600)
        self.assertEqual(host.own[0]["t1"], T+3600)
        self.assertEqual(host.own[0]["equiv_run_s"], 120)

    def test_backlog(self):
        def lane(n, deps=()):
            return dict(key=n, project="p", hosts=["srv-1"], shared="pool-short", jobs=[dict(row(n, 50, deps=deps), admit_min=3)], since=T, par=1, run=[])
        rule = dict(pool="pool-short", max_job_min=5, job_limit_exempt_projects=[])
        views = {"srv-1": dict(view((0, 40)), claim=[rule])}
        qs = [lane("job_s0"), lane("job_s1", ["job_s0"])]
        result, _ = worker.backlog_sched(T, qs, views)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["overrun_at"], T+300)
        self.assertEqual(result[0]["t1"], T+3000)
        self.assertGreaterEqual(result[1]["t0"], T+3000)
        rule["job_limit_exempt_projects"] = ["p"]
        result, _ = worker.backlog_sched(T, qs, views)
        self.assertEqual(len(result), 2)
        self.assertTrue(all(not j.get("timeout_risk") for j in result))


class RunClaimTest(JointWorkers, MediumTest):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(self.m.measure, "gpu_table", return_value=[]))
        self.enterContext(patch.object(self.m.common, "pstart", return_value=1))

    def test_frozen_joint_claim(self):
        self.register("job_s0|true # gpus=0 est_min=5 timeout_min=45", pools=["A", "B"])
        pm = config.pools()
        pm["A"]["max_job_min"] = 30
        self.push(pm)
        self.assertEqual(self.m.claim(self.q, "job_s0", self.a.host, self.now)[0], 1)
        self.assertTrue(self.m.confirm_claim(self.q, "job_s0", self.a.host, 1, 99991))
        pm["A"]["max_job_min"] = 10
        self.push(pm)
        restarted = self.hosts.worker(self.a.host)
        q, = restarted.registry()
        with patch.object(self.m.common, "alive", return_value=True):
            restarted.shared_round(q, self.m.list_jobs(q))
        j, = restarted.running.values()
        self.assertEqual((j["pool_max_job_min"], j["timeout_min"]), (30, 45))
        restarted.running.clear()

    def test_direct_and_slot_recheck(self):
        pm = config.pools()
        pm["A"].update(max_job_min=10)
        self.push(pm)
        w = self.a
        for kind in ("slot", "queue"):
            req = self.m.new_req(kind, "item", "demo", "job_s0", ngpu=0, est_min=8, stop="boundary", t=self.now)
            if kind == "queue":
                req["q"] = dict(root=str(self.root), jobs="q.txt", gpus=None, key="item")
            w.prep(req, self.now, {})
            self.assertTrue(w._job_recheck(req))
            self.assertEqual(req["pool_max_job_min"], 10)
        pm["A"]["max_job_min"] = 15
        self.push(pm)
        self.assertFalse(w._job_recheck(req))

    def test_old_run_never_inherits_limit(self):
        self.register("job_s0|true # gpus=0", "job_s1|true # est_min=1", par=2, pools=["A", "B"])
        self.assertEqual(self.m.claim(self.q, "job_s0", self.a.host, self.now)[0], 1)
        self.assertTrue(self.m.confirm_claim(self.q, "job_s0", self.a.host, 1, 99991))
        pm = config.pools()
        pm["A"]["max_job_min"] = 1
        self.push(pm)
        w = self.hosts.worker(self.a.host)
        q, = w.registry()
        with patch.object(self.m.common, "alive", return_value=True):
            w.shared_round(q, self.m.list_jobs(q))
        j, = w.running.values()
        self.assertIsNone(j.get("pool_max_job_min"))
        self.assertEqual(self.m.claim(q, "job_s1", w.host, self.now)[1], pure.CANARY_WAIT)
        self.assertIsNone(runtime.due(j, 1000, j["mono_t0"] + 1000))
        w.running.clear()

    def test_exempt_claims(self):
        self.register("job_s0|true", "job_s1|true", par=2, pools=["A", "B"])
        pm = config.pools()
        pm["A"]["max_job_min"] = 1
        self.push(pm)
        path = Path(self.a.p.sched)
        doc = json.loads(path.read_text())
        doc["job_limit_exempt_projects"] = ["demo"]
        doc["job_limit_revision"] = pure.limit_revision(doc)
        path.write_text(json.dumps(doc))
        self.a.policy()
        for n in ("job_s0", "job_s1"):
            self.assertEqual(self.m.claim(self.q, n, self.a.host, self.now)[0], 1)
            job = dict(project="demo", name=n, q=self.q, equiv_run_s=3600)
            self.assertTrue(self.a._job_recheck(job))
            self.assertFalse(job["_canary"])
            self.assertFalse(runtime.reached(job))

    def test_race_same_pool(self):
        path = config.hosts_file()
        doc = path.read_text().replace('hosts=["nodeA"]', 'hosts=["nodeA","nodeB"]')
        path.write_text(doc[:doc.index("[pools.B]")] + doc[doc.index("[[hosts]]", doc.index("[pools.B]")):])
        self.register("job_s0|true # est_min=8", "job_s1|true # est_min=8", "other|echo other # est_min=8", par=3, pools=["A", "C"])
        pm = config.pools()
        pm["A"]["max_job_min"] = 10
        self.push(pm)
        results = self.race("job_s0", "job_s1")
        self.assertEqual(sum(a == 1 for a, _, _ in results), 1)
        self.assertIn((None, pure.CANARY_WAIT, False), results)
        cur, = self.m.read_current(self.q["state"])
        self.assertEqual(cur[1], 0)
        other = "job_s0" if cur[0] == "job_s1" else "job_s1"
        self.assertTrue(self.m.confirm_claim(self.q, cur[0], cur[3], 1, 99991))
        self.assertEqual(self.m.claim(self.q, other, self.a.host, self.now)[1], pure.CANARY_WAIT)
        self.assertEqual(self.m.claim(self.q, "other", self.a.host, self.now)[0], 1)
        long_q, = self.c.registry()
        self.assertEqual(self.m.claim(long_q, other, self.c.host, self.now)[0], 1)

    def test_window_and_success(self):
        self.register("job_s0|true # est_min=8", "job_s1|true # tag=batch", "other|echo other # est_min=8", par=2, pools=["A", "B"])
        pm = config.pools()
        pm["A"]["max_job_min"] = 10
        self.push(pm)
        w = self.a
        h = dict(project="demo", name="different", kind="queue", min=10, tag="batch", rc="0", t1=self.now)
        w.usage_add(h)
        w.reload_hist()
        w.queue_durs([self.q])
        _, reqs = w.requests([self.q], False, pol=w.policy())
        for r in reqs:
            w.prep(r, self.now, {})
        self.assertEqual([r["name"] for r in reqs if not r["held"]], ["job_s0", "other"])
        self.assertEqual(next(r["code"] for r in reqs if r["held"]), pure.CANARY_WAIT)
        self.assertEqual(self.m.claim(self.q, "job_s0", w.host, self.now)[0], 1)
        self.assertEqual(self.m.claim(self.q, "job_s1", w.host, self.now)[1], pure.CANARY_WAIT)
        w.usage_add(dict(h, name="job_s2", tag=None))
        self.assertEqual(self.m.claim(self.q, "job_s1", w.host, self.now)[0], 1)

    def test_overrun_before_settle(self):
        self.register("job_s0|true # est_min=1", "job_s1|true # est_min=1", par=2, pools=["A", "B"])
        pm = config.pools()
        pm["A"]["max_job_min"] = 1
        pm["B"]["max_job_min"] = 10
        self.push(pm)
        w = self.a
        self.assertEqual(self.m.claim(self.q, "job_s0", w.host, self.now)[0], 1)
        self.assertTrue(self.m.confirm_claim(self.q, "job_s0", w.host, 1, 99991))
        self.hosts.clock.monotonic = lambda: 161
        j = dict(running_entry("job_s0", "demo", t0=self.now-61), q=self.q, mono_t0=100, attempt=1, pool_max_job_min=1)
        w._add_running(j, new=True, mono_now=100)
        with patch.object(w, "alive_job", return_value=True), patch.object(w, "send_signal") as send:
            w.check_timeouts(self.now, 160)
            self.assertTrue(j.pop("overrun_triggered"))
            w.check_timeouts(self.now, 161)
            send.assert_not_called()
        event, = [r for r in self.m.load_jsonl(w.p.events) if r["kind"] == "job_overrun"]
        self.assertEqual((event["severity"], event["category"]), ("info", "project_alert"))
        self.assertIn(pure.TRIAL_GUIDE, event["msg"])
        w.reload_hist()
        self.assertNotIn(("demo", "job_s0"), w.hist_last())
        self.assertEqual(w.hist_share(self.now, common.HALF_LIFE_S), ({}, {}))
        self.assertFalse((self.st / "job_s0.done").exists())
        def blocked():
            self.assertEqual(self.m.claim(self.q, "job_s1", w.host, self.now)[1], "job_too_long")
        blocked()
        self.assertEqual(len(self.m.load_jsonl(w.p.usage)), 1)
        settle = self.m.queue.settle
        def commit(*args):
            result = settle(*args)
            self.assertTrue(result)
            blocked()  # 已释放 current，最终用量尚未写入。
            return result
        Path(self.m.rc_path(self.q["state"], "job_s0", 1)).write_text("0")
        with patch.object(self.m.queue, "settle", side_effect=commit), patch.object(w, "done_after"):
            w.finish(j["key"])
        w.reload_hist()
        self.assertEqual(w.hist_last()["demo", "job_s0"][0], "done")
        self.assertTrue((self.st / "job_s0.done").exists())
        long_q, = self.b.registry()
        self.assertEqual(self.m.claim(long_q, "job_s1", self.b.host, self.now)[0], 1)
