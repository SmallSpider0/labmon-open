"""项目暂停从命令行、看板到供给端领取的离线回归。"""
import json
from unittest import mock

from labmon import __main__ as cli, agent, colabpool as pool, config, queuectl, store, util
from labmon.colab_pool import attempts, leases, pool_cache
from tests import fixtures
from tests.sizes import MediumTest
from tests.test_colab_host import _enqueue_pool_job, _ident, _sample, _seed_pool_env
from tests.test_colab_slots import _SlotFixture
from tests.test_colab_warm_reuse import _register_online_pool_card


class ProjectPauseTest(MediumTest):
    def setUp(self):
        self.pid, self.owner, _ = _seed_pool_env(self)
        self.now = int(util.now())
        self.beat(self.pid, self.now)
        self.project = "proj-a"
        _enqueue_pool_job(self.pid, self.project, "jobs.txt", "first | echo ok", self.owner, self.now)
        self.auth = fixtures.make_token(self.owner.name, "user", ("project",))

    def beat(self, pid, now):
        agent.provider_record_heartbeat(pid, dict(_sample(now), sessions=[]), provider_id="p1", t=now)

    def tick(self, seconds=0, pid=None):
        pid = pid or self.pid
        return pool.colab_grab_tick(pid, t=self.now + seconds)["pools"][pid]

    def post(self, verb, hosts=None, *, expected=200, **kwargs):
        body = dict(target=self.project, hosts=hosts, **kwargs)
        code, _, raw = fixtures.memory_request("/api/override/" + verb, self.auth, body=body)
        self.assertEqual(code, expected, raw)
        if code == 200:
            self.assertEqual(json.loads(raw)["rc"], 0, raw)
        else:
            self.assertTrue(json.loads(raw)["error"])

    def pause(self, **kwargs):
        config.set_sched_ovr("pause", self.project, True, by=self.owner.name, **kwargs)

    def view(self):
        return next(p for p in pool.overview_pools_for_user(self.owner, live_at=self.now) if p["pool_id"] == self.pid)

    def test_board_global_pause_blocks_grab_and_queue_until_expiry(self):
        end = self.now + 90
        code, _, raw = fixtures.memory_request("/sched/pause", self.auth, body=dict(project=self.project, until=end))
        self.assertEqual(code, 200, raw)
        self.assertFalse(self.tick()["dispatched"])
        with store.colab_read_conn() as db:
            self.assertIsNone(attempts._next_queued_job_in_conn(db, self.pid, now=end - 1))
            self.assertEqual(attempts._next_queued_job_in_conn(db, self.pid, now=end)["job_name"], "first")
        self.beat(self.pid, end)
        self.assertTrue(self.tick(90)["dispatched"])

    def test_cli_relative_pause_blocks_direct_start_until_unpause(self):
        def send(method, path, body, **kwargs):
            self.assertEqual(method, "POST")
            code, _, raw = fixtures.memory_request(path, self.auth, body=body)
            self.assertEqual(code, 200, raw)
            return json.loads(raw)["rc"]

        def start():
            return pool.record_attempt_start(self.pid, self.project, "jobs.txt", "first", host_id="vm-demo", t=self.now)

        with mock.patch.object(cli.client, "run", side_effect=send):
            self.assertEqual(cli.main(["pause", self.project, "--until", "+3h"]), 0)
            self.assertGreaterEqual(config.sched()["pause"][self.project], self.now + 3 * 3600)
            self.assertFalse(self.tick()["dispatched"])
            with self.assertRaisesRegex(pool.ColabPoolError, "暂停"):
                start()
            self.assertEqual(cli.main(["unpause", self.project]), 0)
            self.assertTrue(start()["attempt_id"])

    def test_pause_projection_and_resume(self):
        self.pause()
        item = self.view()
        job = item["waiting"][0]
        self.assertEqual(job["eta_state"], "blocked")
        self.assertIsNone(job["fair_rank"])
        self.assertIsNone(job["est_start_ts"])
        self.assertIn("暂停", job["why"])
        self.assertIsNone(item["grab_progress"]["next_check_at"])
        _, lanes, _, _ = pool.project_lanes_and_jobs(self.project, owner=self.owner.name, groups=[], auto_groups=False,
                                                    eph_recs=[], t=self.now)
        self.assertEqual(lanes[0]["paused"], job["why"])
        self.assertIsNone(lanes[0]["waiting"])
        listing = queuectl.ls_queues(self.owner, self.project, host=self.pid)
        self.assertIn(job["why"], listing["out"])
        self.assertEqual(listing["queues"][0]["counts"]["pending"], 1)
        self.post("unpause")
        self.assertEqual(self.view()["waiting"][0]["fair_rank"], 1)
        self.assertTrue(self.tick()["dispatched"])

    def test_scoped_cli_and_api_preserve_other_targets(self):
        other = "colab:bob"
        pool.ensure_pool("bob")
        fixtures.join_colab_pool(other, self.owner.name, who=_ident("bob"))
        fixtures.issue_test_provider(other, "bob", t=self.now)
        self.beat(other, self.now)
        _enqueue_pool_job(other, self.project, "jobs.txt", "other | echo ok", self.owner, self.now)
        with mock.patch.object(cli.client, "run", return_value=0) as run:
            for verb in ("pause", "unpause"):
                self.assertEqual(cli.main([verb, self.project, "--host", self.pid]), 0)
                self.assertEqual(run.call_args.args[2]["hosts"], [self.pid])
                self.assertEqual(run.call_args.args[1], "/api/override/" + verb)
        with mock.patch("labmon.workerctl.override_each") as worker:
            self.post("pause", ["colab:ALICE"])
            worker.assert_not_called()
            self.assertNotIn("pause", config.sched())
            self.assertFalse(self.tick()["dispatched"])
            self.assertTrue(self.tick(pid=other)["dispatched"])
            self.post("unpause", [self.pid])
            self.assertTrue(self.tick(1)["dispatched"])
            worker.assert_not_called()

    def test_bad_and_unauthorized_targets_and_issuer(self):
        pool.ensure_pool("bob")
        for verb in ("pause", "unpause", "resume"):
            for hid in ("colab:", "colab:bad/name", "colab:missing", "colab:bob"):
                self.post(verb, [self.pid, hid], expected=403)
        self.assertNotIn("暂停", self.view()["waiting"][0]["why"])
        config.set_sched_ovr("pause", self.project, True, by="boss", host=self.pid)
        for verb in ("pause", "unpause", "resume"):
            self.post(verb, [self.pid], expected=403)
        self.post("pause")
        self.post("resume")
        self.assertFalse(self.tick()["dispatched"])

    def test_unclaimed_new_withdrawn_and_resumes(self):
        self.assertTrue(self.tick()["dispatched"])
        self.pause()
        self.assertFalse(agent.provider_poll(self.pid, timeout=0, t=self.now + 1)["commands"])
        self.assertFalse(self.tick(2)["dispatched"])
        self.post("resume")
        self.assertTrue(self.tick(3)["dispatched"])

    def test_existing_retry_pauses_without_manual_retry_or_countdown(self):
        op = self.tick()["dispatched"][0]
        result = dict(ok=False, error_kind="transient", http_code=503)
        ack = pool.handle_grab_new_result(self.pid, op["op_id"], result, t=self.now + 1)
        self.assertEqual(ack["action"], "cooled_503")
        self.pause()
        progress = self.view()["grab_progress"]
        self.assertIsNone(progress["next_check_at"])
        task = progress["tasks"][0]
        self.assertTrue(task["project_paused"])
        self.assertFalse(task["actions"]["try_now"]["allowed"])
        with self.assertRaisesRegex(pool.ColabPoolError, "暂停"):
            pool.control_colab_grab_task(self.pid, "try_now", task["id"], who=self.owner, t=self.now + 2)
        self.beat(self.pid, self.now + 60)
        self.assertFalse(self.tick(60)["dispatched"])
        self.post("unpause")
        self.assertTrue(self.tick(61)["dispatched"])

    def reserve_cold_launch(self):
        op = self.tick()["dispatched"][0]
        agent.provider_poll(self.pid, timeout=0, t=self.now)
        ack = pool.handle_grab_new_result(self.pid, op["op_id"], dict(ok=True, session_name=op["session_name"],
                                          accel="A100", high_mem=True), t=self.now + 1)
        agent.provider_ack(self.pid, dict(op="new", op_id=op["op_id"], ok=True), provider_id="p1", t=self.now + 1)
        self.assertEqual(ack["action"], "launched")

    def test_pause_before_cold_launch_releases_unclaimed_reservation(self):
        self.reserve_cold_launch()
        self.post("pause", [self.pid])
        self.assertFalse(agent.provider_poll(self.pid, timeout=0, t=self.now + 2)["commands"])
        with store.colab_read_conn() as db:
            self.assertFalse(db.execute("SELECT 1 FROM colab_leases WHERE state='active'").fetchone())
            self.assertEqual(db.execute("SELECT status FROM colab_jobs").fetchone()[0], "queued")
        self.post("unpause", [self.pid])
        self.assertTrue(self.tick(3)["absorbed"])

    def test_tick_releases_unclaimed_launch_without_poll(self):
        self.reserve_cold_launch()
        self.pause()
        self.tick(2)
        with store.colab_read_conn() as db:
            self.assertFalse(db.execute("SELECT 1 FROM colab_leases WHERE state='active'").fetchone())
        self.assertFalse(agent.provider_poll(self.pid, timeout=0, t=self.now + 3)["commands"])
        self.assertIn("暂停", self.view()["waiting"][0]["why"])

    def test_pause_after_delivery_does_not_requeue_uncertain_launch(self):
        self.reserve_cold_launch()
        cmd = agent.provider_poll(self.pid, timeout=0, t=self.now + 2)["commands"][0]
        self.assertEqual(cmd["op"], "launch_worker")
        self.pause()
        self.tick(3)
        with store.colab_read_conn() as db:
            self.assertTrue(db.execute("SELECT 1 FROM colab_leases WHERE state='active'").fetchone())
        self.post("resume")
        self.assertFalse(self.tick(4)["dispatched"])

    def test_mixed_targets_and_expiry_invalidate_cached_views(self):
        def signatures():
            return pool.viewer_pools_sig(self.owner), pool_cache.project_sig(store, self.project, config.project_pauses())

        before = signatures()
        end = self.now + 79
        with mock.patch("labmon.workerctl.override_each", return_value=[]) as worker:
            self.post("pause", ["h1", self.pid], until=end)
            self.assertEqual(worker.call_args.args[3], ["h1"])
        after = signatures()
        for old, new in zip(before, after):
            self.assertNotEqual(old, new)
        self.assertTrue(config.project_pauses(end - 1).reason(self.pid, self.project))
        self.assertFalse(config.project_pauses(end).reason(self.pid, self.project))
        # 总览尚未重新采集时，按实际到期时间恢复排位。
        live = pool.overview_pools_for_user(self.owner, snap={"generated": self.now}, live_at=end)
        self.assertEqual(live[0]["waiting"][0]["fair_rank"], 1)
        self.assertTrue(config.expire_sched(end))
        self.assertEqual(signatures(), before)
        self.assertFalse(config.pause_by())
        self.beat(self.pid, end)
        self.assertTrue(self.tick(79)["dispatched"])

    def test_member_cannot_use_nonexistent_own_pool_or_clear_global_pause_by_pool(self):
        auth = fixtures.make_token("bob", "user", ("project",))
        body = dict(target="proj-b", hosts=["colab:bob"])
        for verb in ("pause", "unpause"):
            code, _, raw = fixtures.memory_request("/api/override/" + verb, auth, body=body)
            self.assertEqual(code, 404, raw)
        self.post("pause")
        self.post("pause", [self.pid])
        self.post("unpause", [self.pid])
        self.assertFalse(self.tick()["dispatched"])
        fixtures.join_colab_pool(self.pid, "bob", who=self.owner)
        _enqueue_pool_job(self.pid, "proj-b", "jobs.txt", "second | echo ok", _ident("bob"), self.now)
        with store.colab_read_conn() as db:
            self.assertEqual(attempts._next_queued_job_in_conn(db, self.pid, now=self.now)["project"], "proj-b")
        self.assertTrue(self.tick(1)["dispatched"])
        self.assertIsNone(self.view()["grab_progress"]["tasks"][0]["project"])

    def test_pool_member_can_pause_own_project_but_cannot_stop_running_jobs(self):
        pool.ensure_pool("bob")
        other = "colab:bob"
        fixtures.join_colab_pool(other, self.owner.name, who=_ident("bob"))
        self.post("pause", [other])
        self.assertTrue(config.project_pauses().reason(other, self.project))
        self.assertFalse(config.project_pauses().reason(self.pid, self.project))
        self.post("unpause", [other])
        self.assertFalse(config.project_pauses().reason(other, self.project))
        with mock.patch("labmon.workerctl.override_each") as worker:
            body = dict(target=self.project, hosts=["h1", other], now=True)
            code, _, raw = fixtures.memory_request("/api/override/pause", self.auth, body=body)
            self.assertEqual(code, 200, raw)
            self.assertNotEqual(json.loads(raw)["rc"], 0)
            self.assertIn("--now", json.loads(raw)["err"])
            worker.assert_not_called()
        self.assertFalse(config.project_pauses().reason(other, self.project))

    def test_late_allocation_skips_paused_project_and_resumes_cold_launch(self):
        op = self.tick()["dispatched"][0]
        self.assertEqual(agent.provider_poll(self.pid, timeout=0, t=self.now)["commands"][0]["op"], "new")
        self.pause()
        ack = pool.handle_grab_new_result(self.pid, op["op_id"], dict(ok=True, session_name=op["session_name"],
                                          accel="A100", high_mem=True), t=self.now + 1)
        agent.provider_ack(self.pid, dict(op="new", op_id=op["op_id"], ok=True), provider_id="p1", t=self.now + 1)
        self.assertEqual(ack["action"], "held")
        self.assertFalse(self.tick(2).get("absorbed"))
        self.assertFalse(agent.provider_poll(self.pid, timeout=0, t=self.now + 2)["commands"])
        self.post("resume")
        self.assertTrue(self.tick(3)["absorbed"])
        self.assertEqual(agent.provider_poll(self.pid, timeout=0, t=self.now + 4)["commands"][0]["op"], "launch_worker")

    def test_online_card_skips_paused_job_in_tick_and_direct_dispatch(self):
        session = dict(name="colab-pool-demo", accel="A100", high_mem=True, endpoint="ep-demo")
        agent.provider_record_heartbeat(self.pid, dict(_sample(self.now + 1), sessions=[session]), provider_id="p1", t=self.now + 1)
        _register_online_pool_card("colab-pool-demo", "inst-demo", now=self.now)
        self.pause()
        jid = self.view()["waiting"][0]["job_id"]
        self.assertFalse(self.tick(1).get("absorbed"))
        with self.assertRaises(pool.ColabPoolError):
            pool.dispatch_pool_lease_start(self.pid, "colab-pool-demo", jid, t=self.now, dispatch_fn=self.fail)
        with store.colab_read_conn() as db:
            self.assertFalse(db.execute("SELECT 1 FROM colab_leases").fetchone())
        self.post("resume")
        res = pool.dispatch_pool_lease_start(self.pid, "colab-pool-demo", jid, t=self.now + 1,
              dispatch_fn=lambda *_: dict(ok=True, data=dict(accepted=True, stage="running", warm_state="busy")))
        self.assertTrue(res["ok"], res)


class PackedPauseTest(_SlotFixture, MediumTest):
    def test_pause_before_slot_dispatch_returns_unstarted_job(self):
        slot = self.append_slot()
        config.set_sched_ovr("pause", "proj-b", True)
        ok, why = leases._verify_start_dispatch_preconditions(
            self.pid, self.hid, self.iid, self.lid, "second", self.second, "proj-b", slot["gen"], self.now + 1, "check")
        self.assertEqual((ok, why), (False, "project_paused"))
        self.assert_second_closed("queued")
        self.assertEqual(len(self.view()["slots"]), 1)
