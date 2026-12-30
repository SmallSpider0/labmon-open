"""限时池维护重排与跨家族试跑，使用临时共享盘和合成时钟。"""
from pathlib import Path
from unittest.mock import patch

from labmon import config, state
from labmon.worker import pure, runtime, sched
from tests.sizes import MediumTest, SmallTest
from tests.worker.helpers import running_entry
from tests.worker import test_joint_worker
from tests.worker.test_migrate import MigrationFixture
from tests.worker.test_joint_worker import JointWorkers


class MaintenanceMoveTest(MigrationFixture, MediumTest):
    def setUp(self):
        super().setUp()
        self.prepare()

    def kill(self, **changes):
        job = dict(self.j, root=self.q["root"], queue=self.q["jobs"], shared=self.q["shared"])
        req = dict(pure.kill_instance(self.a.host, job), project=job["project"], name=job["name"],
                   maintenance=True, requeue=True, by="operator", t=self.now)
        req.update(changes)
        state.save_json(Path(self.a.p.kills), [req])
        return self.a.load_kills(self.now)

    def test_original_pool_only_until_terminal(self):
        self.assertTrue(self.kill())
        self.send.assert_called_once()
        event, = [e for e in self.m.load_jsonl(self.a.p.events) if e["kind"] == "kill"]
        self.assertEqual((event["severity"], event["quiet"]), ("info", True))
        self.assertIn(pure.MAINTENANCE_WHY, event["msg"])
        self.a.finish(self.j["key"])
        name = self.j["name"]
        self.assertFalse(list(self.st.glob(name + ".*")))
        q, = self.a.registry()
        self.assertFalse(q["_floors"])
        self.assertEqual(self.m.claim(q, name, self.a.host, self.now)[1], "job_too_long")
        self.assertIsNone(self.m.queue.intent(q, name, "echo changed"))
        self.assertEqual(self.m.claim(q, "job_s1", self.a.host, self.now)[1], "job_too_long")
        self.a.queue_durs([q])
        self.a.list_state([q])
        lane, = self.a.todo
        self.assertTrue(lane["migrations"][name]["maintenance"])
        self.assertNotIn("projected_min", lane["migrations"][name])
        self.assertNotIn(name, lane.get("admit_overrun_min", {}))
        self.assertNotIn("overrun", [h["kind"] for h in self.m.load_jsonl(self.a.p.usage)])
        q, = self.b.registry()
        self.assertEqual(self.m.claim(q, name, self.b.host, self.now)[0], 2)
        self.assertTrue(self.m.confirm_claim(q, name, self.b.host, 2, 99992))
        self.assertTrue(self.m.queue.settle(q, name, 99992, self.b.host, 2, [(".done", "0")]))
        self.assertEqual(self.m.queue.read_moves(q["key"]), {})

    def test_restart_with_no_exit_code(self):
        self.assertTrue(self.kill())
        restarted = self.hosts.worker(self.a.host)
        q, = restarted.registry()
        with patch.object(self.m.measure, "gpu_table", return_value=[]), patch.object(self.m.common, "alive", return_value=False), \
                patch.object(restarted, "_pgrp_alive", return_value=False):
            restarted.adopt(q, self.cur)
        self.assertFalse(list(self.st.glob("job_s0.*")))
        self.assertTrue(self.m.load_jsonl(restarted.p.usage)[-1]["requeued"])
        self.assertEqual(self.m.claim(q, "job_s0", restarted.host, self.now)[1], "job_too_long")

    def test_limit_change_does_not_cancel_move(self):
        self.assertTrue(self.kill())
        self.a.finish(self.j["key"])
        pm = config.pools()
        pm["A"]["max_job_min"] = 600
        self.push(pm)
        q, = self.a.registry()
        req = self.m.queue_req(q, self.m.job_of(self.j["name"], self.cmd))
        self.assertEqual(self.a.policy()["max_job_min"], 600)
        self.a.prep(req, self.now, {})
        self.assertEqual(req["held"], ("job_too_long", pure.MAINTENANCE_WHY))
        self.assertFalse(req.get("overrun"))
        self.assertEqual(self.m.claim(q, self.j["name"], self.a.host, self.now)[1], "job_too_long")

    def test_no_requeue_and_no_move(self):
        self.assertTrue(self.kill(requeue=False))
        self.a.finish(self.j["key"])
        self.assertTrue((self.st / "job_s0.failed").exists())
        self.assertFalse(self.m.queue.read_moves(self.q["key"]))

    def test_stale_body_is_not_stopped(self):
        self.path.write_text("job_s0|echo changed\n")
        self.assertFalse(self.kill())
        self.send.assert_not_called()
        self.assertFalse(self.m.queue.read_moves(self.q["key"]))

    def test_regular_requeue(self):
        self.assertTrue(self.kill(maintenance=False))
        self.a.finish(self.j["key"])
        self.assertFalse(self.m.queue.read_moves(self.q["key"]))
        self.assertEqual(self.m.claim(self.q, "job_s0", self.a.host, self.now)[0], 2)

    def test_no_limit(self):
        self.j["pool_max_job_min"] = None
        self.assertTrue(self.kill())
        self.assertFalse(self.m.queue.read_moves(self.q["key"]))

    def test_failed_signal_and_stale_request(self):
        self.assertFalse(self.kill(attempt=2))
        self.send.assert_not_called()
        self.send.side_effect = OSError("合成失败")
        self.assertFalse(self.kill())
        self.assertFalse(self.m.queue.read_moves(self.q["key"]))

    def test_maintenance_remove_rename_and_expiry(self):
        self.assertTrue(self.kill())
        self.a.finish(self.j["key"])
        row, = [h for h in self.m.load_jsonl(self.a.p.usage) if h["kind"] == "maintenance"]
        self.assertNotIn("cmd", row)
        self.assertNotIn("overrun_at", row)
        self.assertFalse(pure.usage_result(row))
        spec = dict(root=str(self.root), jobs=self.path.name, joint_id=self.rid, joint_fences=self.q["_fences"],
                    project=self.q["project"], shared=True)
        def edit(op, **changes):
            result = self.m.ops.run_op(op, dict(spec, **changes), default_worker_home=str(self.home))
            self.assertTrue(result["ok"], result)
        edit("queue_rm", names=[self.j["name"]], cascade_after=True)
        self.assertFalse(self.m.queue.refresh_moves(self.q))
        name = "renamed_s0"
        edit("queue_add", items=[dict(name=name, line=name + "|true # est_min=15 vram=4")])
        self.assertEqual(self.m.claim(self.q, name, self.a.host, self.now)[1], "job_too_long")
        long_q, = self.b.registry()
        self.assertEqual(self.m.claim(long_q, name, self.b.host, self.now)[0], 1)
        self.assertTrue(self.m.settle(long_q, name, 0, self.b.host, 1, []))
        ix = sched.HistIndex([row])
        pol = self.a.policy()
        self.hosts.freeze(row["t1"] + pure.TRIAL_HOURS[0] * 3600)
        self.m.sched.trial_policy(pol, ix, ())
        new = dict(name=name, project=self.q["project"], cmd=self.cmd, est_min=15)
        self.assertIsNone(runtime.guard(pol, new, ix.admit))
        self.assertNotIn("trial_serial", pol)

    def test_release_during_run(self):
        pm = config.pools()
        snap = state.snapshot()
        st = next(h["status"] for h in snap["hosts"] if h["id"] == self.a.host)
        st["max_job_min"] = 120
        state.save_json(state.state_dir() / "snapshot.json", snap)
        pm["A"].pop("max_job_min")
        self.push(pm)
        self.progress()
        self.a.check_timeouts(self.now, 9000)
        self.assertIsNone(self.j["pool_max_job_min"])
        self.assertNotIn("_steps", self.j)
        self.send.assert_not_called()
        self.assertTrue(self.kill())
        self.assertFalse(self.m.queue.read_moves(self.q["key"]))
        self.assertFalse(self.m.load_jsonl(self.a.p.usage))

    def test_late_stall_freezes_without_kill(self):
        self.progress(["PROGRESS %d/1000" % k for k in (1, 50, 100, 150, 200)])
        self.a.check_timeouts(self.now, 3700)
        self.assertNotIn("_steps", self.j)
        self.a.check_timeouts(self.now, 7201)
        self.send.assert_not_called()
        self.assertTrue(self.j["overrun_triggered"])
        self.a.reload_hist()
        pol = self.a.policy()
        row, = self.a.hist
        self.assertEqual(row["fair_owner"], pol["own"][self.j["project"]])
        self.assertEqual(row["cmd_sig"], pure.command_sig(self.j))
        ix = sched.HistIndex(self.a.hist)
        other = dict(project=self.j["project"], name="renamed_s0", cmd="python other.py", est_min=15)
        self.assertEqual(runtime.guard(pol, other, ix.admit), pure.CANARY_WAIT)
        self.assertEqual(runtime.guard(pol, dict(other, cmd=self.cmd), ix.admit), "job_too_long")

    def test_maintenance_write_failure_recovered(self):
        with patch.object(self.a, "usage_add", side_effect=OSError()):
            self.assertTrue(self.kill())
        self.assertTrue(self.j["_debit"])
        restarted = self.hosts.worker(self.a.host)
        q, = restarted.registry()
        with patch.object(self.m.measure, "gpu_table", return_value=[]), patch.object(self.m.common, "alive", return_value=False), \
                patch.object(restarted, "_pgrp_alive", return_value=False):
            restarted.adopt(q, self.cur)
        rows = self.m.load_jsonl(restarted.p.usage)
        self.assertEqual(sum(h["kind"] == "maintenance" for h in rows), 1)

    def test_sparse_progress_does_not_migrate(self):
        self.j.update(progress=[28, 100], prog_min=1122)
        self.progress(["PROGRESS %d/100" % k for k in (1, 2, 3, 4, 5)])
        self.send.assert_not_called()
        self.assertFalse(self.m.queue.read_moves(self.q["key"]))


class TrialEvidenceTest(SmallTest):
    def test_hundred_step_log_cannot_reach_four_times_limit(self):
        points = []
        for i in range(5):
            hit = runtime.projection(points, 1200 + i * 600, 1 + i * 3, 100, 120)
            self.assertIsNone(hit)
        self.assertEqual(len(points), 5)
        self.assertIsNotNone(runtime.projection(points[:-1], 3600, 13, 100, 80))

    def test_success_by_tag_cannot_prove_family(self):
        job = dict(project="proj_alpha", name="job_l07_s1", tag="common", est_min=120)
        success = dict(job, name="job_l06_s0", rc="0", min=95, t1=101)
        pol = dict(max_job_min=120, trial_paused=["proj_alpha"])
        for row, code in ((success, pure.CANARY_WAIT), (dict(success, min=180), "job_too_long"),
                          (dict(success, name="job_l07_s2"), None)):
            self.assertEqual(runtime.guard(pol, dict(job), sched.HistIndex([row]).admit), code)
        self.assertIsNone(runtime.guard(pol, dict(job, name="hold"), {}))

    def test_admit_and_duration_use_different_clocks(self):
        job = dict(name="job_l07_s1", project="proj_alpha", est_min=110)
        row = dict(job, name="job_l07_s0", min=210, equiv_run_min=118, rc="0", t1=1)
        duration = sched.duration([row], job)
        self.assertEqual(duration["min"], 210)
        self.assertEqual(duration["admit_min"], 118)
        for minutes in (180, None, 0, float("nan")):
            hist = sched.HistIndex([dict(row, equiv_run_min=minutes)])
            self.assertEqual(runtime.guard(dict(max_job_min=120), dict(job), hist.admit), "job_too_long")


class ProjectTrialTest(JointWorkers, MediumTest):
    def setUp(self):
        super().setUp()
        self.name = "job_l07_s0"
        self.register(self.name + "|true # est_min=120 vram=4 excl=gpu", pools=["A", "B"])
        pm = config.pools()
        pm["A"]["max_job_min"] = 120
        self.push(pm)
        self.pol = self.a.policy()
        self.project = self.q["project"]
        self.row = dict(project=self.project, name="job_l05_s0", kind="overrun", pool=self.pol["pool"],
                        t0=self.now, t1=self.now, overrun_at=self.now, min=0, equiv_run_min=120,
                        pool_max_job_min=120, overrun_triggered=True, rc="unknown")

    def check(self, worker, blocked):
        q, = worker.registry()
        req = self.m.queue_req(q, self.m.job_of(self.name, self.m.queue.job_cmd(q, self.name)))
        worker.reload_hist()
        worker.policy()
        worker.prep(req, self.now, {})
        self.assertEqual(worker._job_recheck(req), not blocked)
        if blocked:
            self.assertEqual(req["code"], pure.CANARY_WAIT)
            self.assertIn("本项目", req["held"][1])
        else:
            self.assertFalse(req["held"])

    def test_two_families_restart_and_long_pool_success(self):
        self.hosts.usage(self.a.host, [self.row, dict(self.row, name="job_l05_seed1")])
        self.check(self.a, False)
        self.hosts.usage(self.b.host, [dict(self.row, name="job_l06_s0")])
        self.check(self.a, True)
        self.check(self.hosts.worker(self.a.host), True)
        self.assertEqual(self.m.claim(self.q, self.name, self.a.host, self.now)[1], pure.CANARY_WAIT)
        self.check(self.b, False)
        success = dict(name="job_l07_s1", min=180, equiv_run_min=110, rc="0", project=self.project,
                       t0=self.now-10800, t1=self.now, pool=self.b.policy()["pool"])
        self.hosts.usage(self.b.host, [dict(success, requeued=True)])
        self.check(self.a, True)
        self.hosts.usage(self.b.host, [success])
        self.check(self.a, False)
        self.assertEqual(self.m.claim(self.q, self.name, self.a.host, self.now)[0], 1)

    def test_long_pool_completion_restores_trial(self):
        debit = dict(self.row, t1=self.now-500, overrun_at=self.now-500, overrun_triggered=True)
        finished = dict(debit, kind="queue", t1=self.now-200, rc="0", min=130, equiv_run_min=130)
        self.hosts.usage(self.a.host, [debit, finished, dict(debit, name="job_l06_s0")])
        self.check(self.a, True)
        ok = dict(project=self.project, pool=self.b.policy()["pool"], name="proof", t0=self.now-121,
                  kind="queue", rc="0", min=2, equiv_run_min=2, t1=self.now-1)
        self.hosts.usage(self.b.host, [dict(ok, name="shell", equiv_run_min=0.5)])
        self.check(self.a, True)
        self.hosts.usage(self.b.host, [ok])
        self.check(self.a, False)
        self.assertIn(self.project, self.a.policy()["trial_serial"])
        self.assertEqual(self.m.claim(self.q, self.name, self.a.host, self.now)[0], 1)

    def test_active_local_peer_and_recovery(self):
        active = dict(running_entry(self.row["name"], self.project, t0=self.now-99000), pool=self.row["pool"],
                      pool_max_job_min=120, overrun_triggered=True, overrun_at=self.now-90000)
        self.a.running["other"] = active
        self.check(self.a, True)
        self.a.running.clear()
        self.hosts.status("nodeD", running=[active])
        self.a.peers(self.now)
        self.check(self.a, True)
        self.a.peer_st.clear()
        self.check(self.a, False)

    def test_shared_history_and_source_pool(self):
        from labmon import overview
        for i in (5, 6):
            j = dict(self.row, name=f"job_l0{i}_s0", pid=1200+i, equiv_run_s=7200, t0=self.now-7200,
                     pool=None, q=dict(shared=self.pol["pool"]))
            row = runtime.overrun_row(self.a, j, self.now, 7200)
            overview._keep_usage(state.state_dir(), self.a.host, [row], self.now, {})
        payload = overview._hist_payload(dict(id="nodeE", standalone=True), [dict(id=self.project)],
                                         self.now, allowed={self.project})
        ix = sched.HistIndex(payload["rows"])
        rule = dict(pool=self.pol["pool"], max_job_min=120, job_limit_exempt_projects=[])
        pol = dict(pool="pool_other", claim=[rule])
        sched.trial_policy(pol, ix, ())
        job = dict(name=self.name, project=self.project, est_min=110)
        self.assertEqual(runtime.guard(pol, job, ix.admit, dict(shared=rule["pool"])), pure.CANARY_WAIT)
        self.assertIsNone(runtime.guard(pol, job, ix.admit, dict(shared=pure.DOMAIN)))

    def test_forecast_and_fit_go_to_other_pool(self):
        self.hosts.usage(self.a.host, [self.row, dict(self.row, name="job_l06_s0")])
        self.a.reload_hist()
        self.b.reload_hist()
        status = test_joint_worker.JointWorkerTest.forecast_status
        peer = status(self, self.b, {})
        with patch.object(self.m.pure, "backlog_host", return_value=self.a.host):
            st = status(self, self.a, {self.b.host: peer})
        self.assertEqual(st["trial_paused"], [self.project])
        self.assertEqual({j["host"] for ln in st["plan"]["lanes"] for j in ln["jobs"]}, {self.b.host})
        fit = self.m.FitHost(self.a.host, st, self.a.hist, {})
        r, _, x = fit.req(self.q, self.name, self.m.queue.job_cmd(self.q, self.name), self.project)
        self.assertEqual(fit.admission(r, x), pure.CANARY_WAIT)

    def test_cooldown_ladder_and_cap(self):
        self.assertEqual(pure.TRIAL_HOURS, (6, 12, 24, 48))
        for count, hours in enumerate((*pure.TRIAL_HOURS, pure.TRIAL_HOURS[-1]), 1):
            rows = [dict(self.row, name=f"job_l{i}", t1=self.now-i, overrun_at=self.now-i) for i in range(count)]
            with self.subTest(count=count):
                ix = self.m.sched.HistIndex(rows)
                self.hosts.freeze(self.now + hours * 3600 - 1)
                self.m.sched.trial_policy(self.pol, ix, ())
                self.assertIn(self.project, self.pol["trial_bans"])
                self.hosts.advance(1)
                self.m.sched.trial_policy(self.pol, ix, ())
                self.assertNotIn("trial_bans", self.pol)

    def test_recurrence_uses_recent_incidents_only(self):
        def grace(previous, expected):
            rows = [dict(self.row, name="older", t1=previous, overrun_at=previous), self.row]
            ix = self.m.sched.HistIndex(rows)
            self.hosts.freeze(self.now + pure.TRIAL_HOURS[0] * 3600)
            self.m.sched.trial_policy(self.pol, ix, ())
            self.assertNotIn("trial_paused", self.pol)
            self.assertEqual("trial_serial" in self.pol, expected)
        grace(self.now - pure.TRIAL_WINDOW_S, False)
        grace(self.now - pure.TRIAL_WINDOW_S + 1, True)

    def test_cooldown_starts_at_last_exit(self):
        at = self.now - pure.TRIAL_WINDOW_S - 900
        debit = dict(self.row, overrun_at=at, t1=at)
        done = dict(debit, kind="queue", rc="1", t1=self.now, overrun_triggered=True)
        ix = self.m.sched.HistIndex([debit])
        ix.add([done], 1)
        self.hosts.advance(pure.TRIAL_HOURS[0] * 3600 - 1)
        self.m.sched.trial_policy(self.pol, ix, ())
        self.assertIn(self.project, self.pol["trial_serial"])
        self.hosts.advance(1)
        self.m.sched.trial_policy(self.pol, ix, ())
        self.assertNotIn("trial_bans", self.pol)

    def test_window_exemption_and_scope(self):
        at = self.now - pure.TRIAL_HOURS[1] * 3600 + 1
        first = dict(self.row, t1=at, overrun_at=at)
        other = dict(first, name="job_l06_s0")
        self.hosts.usage(self.a.host, [first, dict(other, project="proj_beta"), dict(other, pool="pool_other"),
                                       dict(other, migration=dict(projected_min=600))])
        self.check(self.a, False)
        # 同人同池第二笔按第二档计时，其他归属、池和预测不参与。
        self.hosts.usage(self.a.host, [other])
        self.check(self.a, True)
        path = Path(self.a.p.sched)
        doc = pure.read_reg(path)
        doc["job_limit_exempt_projects"] = [self.project]
        doc["job_limit_revision"] = pure.limit_revision(doc)
        state.save_json(path, doc)
        self.check(self.a, False)
        doc["job_limit_exempt_projects"] = []
        doc["job_limit_revision"] = pure.limit_revision(doc)
        state.save_json(path, doc)
        self.hosts.advance(2)
        self.check(self.a, False)


class OwnerEvidenceTest(SmallTest):
    def setUp(self):
        super().setUp()
        self.now = sched._C.time.time()
        self.pol = dict(pool="pool_short", max_job_min=120,
                        own=dict(proj_alpha="user_a", proj_beta="user_a", proj_gamma="user_b"))
        self.job = dict(project="proj_beta", name="renamed_s1", cmd="python -u train.py --seed 9 # est_min=15",
                        est_min=15, fair_owner="user_b")
        self.row = dict(project="proj_alpha", name="job_l07_s0", fair_owner="user_a", pool="pool_short",
                        cmd="env MODE=test python ./train.py --seed=1 # tag=old est_min=1", kind="overrun",
                        equiv_run_min=120, pool_max_job_min=120, min=0, t1=self.now, rc="unknown")

    def policy(self, rows, running=()):
        ix = sched.HistIndex(rows)
        sched.trial_policy(self.pol, ix, running)
        return ix.admit

    def test_rename_script_and_underestimate(self):
        for row in (self.row, dict(self.row, kind="queue", min=180, equiv_run_min=121, rc="0")):
            groups = self.policy([row])
            for cmd in ("python train.py --seed 77", "python3 -u /tmp/train.py --epochs 5", "python train.py # tag=new"):
                job = dict(self.job, cmd=cmd)
                self.assertEqual(runtime.guard(self.pol, job, groups), "job_too_long")
                self.assertEqual(job["fair_owner"], "user_a")
                self.assertGreater(job["admit_min"], 120)
                self.assertIsNone(runtime.guard(self.pol, dict(job, project="proj_gamma"), groups))
            self.assertIsNone(runtime.guard(dict(self.pol, job_limit_exempt_projects=["proj_beta"]), dict(self.job), groups))

    def test_credit_and_proof(self):
        ok = dict(self.row, name="job_l09", kind="queue", cmd="python quick.py --seed=1",
                  pool="pool_long", min=240, equiv_run_min=120, rc="0")
        groups = self.policy([self.row, dict(self.row, name="job_l08", cmd="python -m other"), ok])
        for cmd in ("python fresh.py", "python quick.py --epochs 900", "python /tmp/quick.py"):
            job = dict(self.job, name=ok["name"], cmd=cmd)
            self.assertEqual(runtime.guard(self.pol, job, groups), pure.CANARY_WAIT)
            self.assertIn("试跑", runtime.guard_reason(job, pure.CANARY_WAIT, ""))
        proven = dict(self.job, cmd="python -u quick.py --seed 2")
        self.assertIsNone(runtime.guard(self.pol, proven, groups))
        self.assertTrue(proven["known_short"])
        self.assertIsNone(proven["_canary"])
        self.assertEqual(runtime.guard(self.pol, dict(proven, est_min=121), groups), "job_too_long")

    def test_shell_and_module(self):
        for left, right in (("python -m train", "env MODE=test python3 -u -m train"),
                            ("bash -lc 'python train.py'", "exec python3 ./train.py"),
                            ("sh ./run.sh", "./run.sh")):
            self.assertEqual(pure.command_sig(dict(cmd=left)), pure.command_sig(dict(cmd=right)))
        self.assertNotEqual(pure.trial_family(dict(cmd="echo one")), pure.trial_family(dict(cmd="echo two")))

    def test_active_and_single_trial(self):
        job = dict(self.job, cmd="python fresh.py")
        live = dict(self.row, overrun_triggered=True, overrun_at=1)
        self.assertEqual(runtime.guard(self.pol, job, self.policy([], [live])), pure.CANARY_WAIT)
        self.assertIsNone(runtime.guard(self.pol, job, self.policy([self.row])))
        busy = dict(job, pool="pool_short", fair_owner="user_a", pool_max_job_min=120)
        other = dict(self.job, name="another", cmd="python other.py")
        self.assertEqual(runtime.guard(self.pol, other, self.policy([self.row], [busy])), pure.CANARY_WAIT)
        self.assertIsNone(runtime.guard(self.pol, other, self.policy([self.row], [dict(busy, known_short=True)])))
        self.assertIsNone(runtime.guard(self.pol, other, self.policy([dict(self.row, t1=self.now-pure.TRIAL_HOURS[0]*3600)], [busy])))

    def success(self, minutes, **kw):
        row = dict(project="proj_beta", name="quick_s0", cmd="python quick.py", pool="pool_long",
                   fair_owner="user_a", min=minutes, equiv_run_min=minutes, rc="0", kind="queue", t1=self.now-1)
        row.update(kw)
        return row

    def test_recover_once_after_settlement(self):
        at = self.now - 900
        a = dict(self.row, t1=at, overrun_at=at)
        b = dict(self.row, name="second", cmd="python other.py", t1=at+1)
        done = dict(a, kind="queue", overrun_triggered=True, t1=at+200, rc="0", min=150)
        ok = self.success(2, attempt_id="sample")
        rows = [done, b, a, ok, dict(ok), self.success(15, t1=at-1)]
        groups = self.policy(rows)
        self.assertIn("proj_beta", self.pol["trial_serial"])
        self.assertIsNone(runtime.guard(self.pol, dict(self.job, cmd="python fresh.py"), groups))
        proven = dict(self.job, cmd="python quick.py")
        self.assertIsNone(runtime.guard(self.pol, proven, groups))
        self.assertTrue(proven["known_short"])
        self.assertIsNone(proven["_canary"])
        self.policy(list(reversed(rows)))
        self.assertIn("proj_beta", self.pol["trial_serial"])
        self.policy(rows + [self.success(120, pool="pool_short", attempt_id="second")])
        self.assertNotIn("trial_serial", self.pol)
        self.assertNotIn("trial_paused", self.pol)
        self.policy(rows + [dict(b, name="third", t1=self.now)])
        self.assertIn("proj_beta", self.pol["trial_paused"])

    def test_shell_and_invalid_success_cannot_recover(self):
        debit = dict(self.row, t1=self.now-600, kind="maintenance")
        rows = [self.success(m, cmd="sleep 1") for m in (1/60, 0.5, 1.999, None, 121, float("nan"))]
        rows += [self.success(10, **kw) for kw in (dict(fair_owner="user_b"), dict(requeued=True),
                 dict(pool=None), dict(proxy=True), dict(oom=True), dict(rc="1"), dict(fenced=True), dict(overrun_triggered=True))]
        for row in rows:
            with self.subTest(row=row):
                self.policy([debit, row])
                self.assertIn("proj_beta", self.pol["trial_serial"])
        self.policy([debit, self.success(2)])
        self.assertNotIn("trial_bans", self.pol)

    def test_concurrent_success_never_thaws_active_overruns(self):
        at = self.now - 300
        debit = dict(self.row, t1=at, overrun_at=at, overrun_triggered=True)
        ok = self.success(5, t1=self.now-2)
        groups = self.policy([debit, ok], [debit])
        self.assertEqual(runtime.guard(self.pol, dict(self.job, cmd="python fresh.py"), groups), pure.CANARY_WAIT)
        self.assertIsNone(runtime.guard(self.pol, dict(self.job, cmd="python quick.py"), groups))
        stopping = dict(debit, migration=dict(maintenance=True, state="stopping"))
        self.policy([debit, ok], [stopping])
        self.assertIn("proj_beta", self.pol["trial_paused"])
        done = dict(debit, t1=self.now-1, kind="queue", min=130, rc="0")
        self.policy([ok, done, debit])
        self.assertIn("proj_beta", self.pol["trial_serial"])
        self.policy([ok, done, debit, self.success(2, t1=self.now)])
        self.assertNotIn("trial_serial", self.pol)

    def test_maintenance_does_not_block_proven_family(self):
        debit = dict(self.row, kind="maintenance")
        ok = self.success(10, cmd="python train.py --seed 1")
        groups = self.policy([ok, debit])
        self.assertIsNone(runtime.guard(self.pol, dict(self.job), groups))
        unknown = dict(self.job, cmd="python train.py --epochs 9")
        code = runtime.guard(self.pol, unknown, groups)
        self.assertEqual(code, "job_too_long")
        self.assertEqual(runtime.guard_reason(unknown, code, ""), pure.TRIAL_WHY)

    def test_unlimited_is_clean(self):
        groups = self.policy([self.row, dict(self.row, name="job_l08", cmd="python other.py"),
                              dict(self.row, kind="maintenance")], [dict(self.row, overrun_triggered=True)])
        self.assertEqual(runtime.guard(self.pol, dict(self.job), groups), "job_too_long")
        for value in (0, None, False, -1):
            pol = dict(self.pol, pool="pool_long", max_job_min=value)
            with patch.object(sched, "_active_trials", side_effect=AssertionError("不限时池不查试跑")):
                sched.trial_policy(pol, None, ())
            lane = dict(project=self.job["project"], shared=pure.DOMAIN, _floors={"renamed": 500})
            for est in (None, 15, 999):
                job = dict(self.job, est_min=est, known_short=False, excluded_pools=["pool_long"],
                           _canary="stale", overrun=True, pool_max_job_min=120, admit_min=999)
                with patch.object(pure, "admit_minutes", side_effect=AssertionError("不限时池不查准入证据")):
                    self.assertIsNone(runtime.guard(pol, job, groups, lane))
                self.assertIsNone(runtime.forecast_block(pol, lane, ["renamed_s2"])(job))
                self.assertIsNone(job["_canary"])
                self.assertFalse(job.get("overrun"))
                self.assertIsNone(job["pool_max_job_min"])
                self.assertFalse(runtime.reached(dict(job, equiv_run_s=99999)))
                self.assertIsNone(runtime.sample(dict(job, _steps={"points": []}), 10000, 0))
                self.assertEqual(pure.limit_view(pol), {})


class DualPoolTest(JointWorkers, MediumTest):
    def setUp(self):
        super().setUp()
        self.register("job_l07_s0|python train.py # vram=4 est_min=15",
                      "job_l08_s0|python other.py # vram=4 est_min=15",
                      "job_l09_s0|python quick.py # vram=4 est_min=15",
                      "job_l10_s0|python -u train.py # vram=4 est_min=15", par=4, pools=["A", "B"])
        pm = config.pools()
        pm["A"]["max_job_min"] = 120
        self.push(pm)
        pol = self.a.policy()
        self.owner = pol["own"][self.q["project"]]
        self.row = dict(project="proj_alpha", name="job_l01_s0", fair_owner=self.owner, pool=pol["pool"],
                        cmd_sig=pure.command_sig(dict(cmd="python batch.py")), kind="overrun",
                        min=0, t1=self.now, equiv_run_min=120, pool_max_job_min=120, rc="unknown")

    def test_atomic_window_retry_and_proven_parallel(self):
        success = dict(self.row, kind="queue", rc="0", min=150, equiv_run_min=80,
                       cmd_sig=pure.command_sig(dict(cmd="python quick.py")))
        self.hosts.usage(self.a.host, [self.row, success])
        a, b, c = ("job_l0%d_s0" % i for i in (7, 8, 9))
        def claim(name):
            return self.m.claim(self.q, name, self.a.host, self.now)
        self.assertEqual(claim(a)[0], 1)
        self.assertEqual(claim(b)[1], pure.CANARY_WAIT)
        self.assertEqual(claim(c)[0], 1)
        self.assertTrue(self.m.settle(self.q, a, 0, self.a.host, 1, []))
        self.assertEqual(claim(a)[0], 2)
        long_q, = self.b.registry()
        self.assertEqual(self.m.claim(long_q, b, self.b.host, self.now)[0], 1)

    def test_script_canary_before_first_overrun(self):
        self.assertEqual(self.m.claim(self.q, "job_l07_s0", self.a.host, self.now)[0], 1)
        self.assertEqual(self.m.claim(self.q, "job_l10_s0", self.a.host, self.now)[1], pure.CANARY_WAIT)
        self.assertEqual(self.m.claim(self.q, "job_l08_s0", self.a.host, self.now)[0], 1)

    def test_only_short_reason(self):
        self.hosts.usage(self.a.host, [self.row, dict(self.row, name="job_l02_s0")])
        self.a.reload_hist()
        pol = self.a.policy()
        queues = self.a.registry()
        self.a.queue_durs(queues)
        _, reqs = self.a.requests(queues, False, pol=pol)
        self.assertFalse(queues[0].get("empty"))
        req = reqs[0]
        self.a.prep(req, self.now, {})
        self.assertEqual(req["code"], pure.CANARY_WAIT)
        self.assertIn("试跑", req["held"][1])
        self.assertEqual(self.m.claim(self.q, req["name"], self.a.host, self.now)[1], pure.CANARY_WAIT)
        self.assertFalse(self.m.queue.read_current(self.q["state"]))

    def test_short_reason_survives_long_route(self):
        import json
        from labmon import overview, pool, queuectl
        self.hosts.usage(self.a.host, [self.row, dict(self.row, name="job_l02_s0")])
        hosts = []
        for w, cfg in zip((self.a, self.b), config.active_hosts()):
            w.reload_hist()
            st = test_joint_worker.JointWorkerTest.forecast_status(self, w, {})
            if w is self.a:
                queues = w.registry()
                w.queue_durs(queues)
                pol = w.policy()
                _, reqs = w.requests(queues, False, pol=pol)
                req = reqs[0]
                w.prep(req, self.now, {})
                w.write_status(queues, [dict(req, why=req["held"][1])], {}, pol, {}, self.now)
                st = json.loads(Path(w.p.status).read_text())
            raw = ("\n" + overview.SEP + "\n").join([json.dumps(st), "", "", str(int(self.now)), "", "", "", "", ""])
            entry = overview._host_entry(cfg, raw, None, False, None, state.state_dir(), self.now)
            overview._annotate(entry, cfg, [], {}, {}, self.now)
            hosts.append(entry)
        pools = pool.tick(hosts, [], self.now)["pools"]
        def item(p):
            return next(r for r in p["queue"]["items"] if r["name"] == "job_l07_s0")
        self.assertEqual(item(pools[0])["why"], pure.TRIAL_WHY)
        self.assertNotEqual(item(pools[1]).get("why"), pure.TRIAL_WHY)
        def remote(host, home, op, cfg, **kw):
            return self.m.ops.run_op(op, cfg, default_worker_home=str(self.home))
        with patch.object(queuectl, "_run_remote", side_effect=remote):
            result = queuectl.ls_queues(None, "demo", host="domain", snap=dict(hosts=hosts))
        self.assertIn(pure.TRIAL_WHY, result["out"])
        self.assertEqual(result["queues"][0]["rows"][0]["why"], pure.TRIAL_WHY)

    def test_short_denial_routes_to_long(self):
        history = dict(self.row, name="job_l02_s0", kind="queue", pool="pool_long", min=200,
                       equiv_run_min=180, rc="0", cmd_sig=pure.command_sig(dict(cmd="python other.py")))
        evidence = dict(self.row, name="job_l03_s0", cmd_sig=pure.command_sig(dict(cmd="python train.py")))
        self.hosts.usage(self.a.host, [self.row, history, evidence])
        for w in (self.a, self.b):
            w.reload_hist()
        status = test_joint_worker.JointWorkerTest.forecast_status
        with patch.object(self.m.pure, "backlog_host", return_value=self.a.host):
            st = status(self, self.a, {self.b.host: status(self, self.b, {})})
        planned = [j["host"] for lane in st["plan"]["lanes"] for j in lane["jobs"]]
        self.assertEqual(planned, [self.b.host] * 4)
        long_q, = self.b.registry()
        for i, code in enumerate(("job_too_long", "job_too_long", pure.CANARY_WAIT, "job_too_long"), 7):
            name = "job_l%02d_s0" % i
            self.assertEqual(self.m.claim(self.q, name, self.a.host, self.now)[1], code)
            self.assertEqual(self.m.claim(long_q, name, self.b.host, self.now)[0], 1)

    def test_equiv_floor_tolerates_wall_rounding(self):
        base = dict(name="job_l07_s0", project="proj_alpha", kind="queue", rc="0", t1=self.now - 10)
        rounded = dict(base, min=150.0, equiv_run_min=74.99)
        broken = dict(base, min=110.0, equiv_run_min=2.0)
        req = dict(name="job_l07_s1", project="proj_alpha", est_min=60)
        self.assertEqual(pure.admit_minutes(sched.HistIndex([rounded]).admit, req), 74.99)
        self.assertEqual(pure.admit_minutes(sched.HistIndex([broken]).admit, req), 110.0)

    def test_window_skips_same_script_for_other_job(self):
        rows = [
            ("alpha", "python exp.py # gpus=1 est_min=60"),
            ("beta", "python exp.py # gpus=1 est_min=60"),
            ("gamma", "python other.py # gpus=1 est_min=60"),
        ]
        q = dict(self.q, par=2, _canary_busy=["alpha"])
        self.a._job_pol = self.a.policy()
        blocked = self.a._window_policy(q, ["alpha"], rows)
        picked, _ = self.m.queue.next_jobs(q, ["alpha"], rows, blocked=blocked, return_dead=True)
        self.assertEqual([j["name"] for j in picked], ["gamma"])
        self.assertEqual(
            sorted(k for k in self.m.runtime.active_canary_keys(["alpha"], rows, {"pool": "pool_short"}) if isinstance(k, tuple)),
            [("script", pure.trial_family({"name": "alpha", "cmd": rows[0][1]})[1])],
        )
