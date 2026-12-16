"""共享 Colab 池的权重、选单、现卡顺延及按人脱敏。"""
from __future__ import annotations

import json

from labmon import colabpool as CP
from labmon import ephemeral as EP
from labmon import store as DB
from labmon import util
from labmon.worker.common import WAIT_CAP_S
from tests.sizes import MediumTest
from tests.test_colab_host import _ident, _seed_pool_env
from tests.test_colab_warm_reuse import _register_online_pool_card


class ColabFairScheduleTest(MediumTest):
    def setUp(self) -> None:
        self.pid, self.owner, _ = _seed_pool_env(self)
        self.member = _ident("bob")
        self.now = int(util.now())
        CP.add_member(self.pid, self.member.name, who=self.owner)
        for actor, project in ((self.owner, "proj-a"), (self.member, "proj-b")):
            CP.queue_new(actor, project, self.pid, "jobs.txt", par=1)

    def configure(self, weights: object) -> dict:
        return CP.update_pool_config(self.pid, {"member_weights": weights}, who=self.owner)

    def overview(self, viewer=None) -> dict:
        return next(p for p in CP.overview_pools_for_user(viewer or self.owner) if p["pool_id"] == self.pid)

    def add(self, owner: bool, *lines: str, age: int = 10) -> None:
        actor, project = (self.owner, "proj-a") if owner else (self.member, "proj-b")
        CP.queue_add(actor, project, self.pid, "jobs.txt", list(lines), t=self.now - age)

    def charge(self, ago: int = 120) -> None:
        """通过实际尝试与两次余额采样拆账，提交者用量比例为二比一。"""
        t = self.now - ago
        CP.update_pool_config(self.pid, {"max_concurrent": 2}, who=self.owner)
        EP.save_colab("alice", {"balance": 100, "active": 2, "updated": t - 3600}, t=t - 3600)
        for owner, project, rate in ((True, "proj-a", 4), (False, "proj-b", 2)):
            self.add(owner, "previous | echo ok", age=ago + 3601)
            att = CP.record_attempt_start(self.pid, project, "jobs.txt", "previous",
                                          host_id=f"vm-{rate}", rate_delta=rate, t=t - 3600)
            CP.record_attempt_finish(att["attempt_id"], status="done", rc=0, t=t)
        EP.save_colab("alice", {"balance": 94, "active": 2, "updated": t}, t=t)
        CP.update_pool_config(self.pid, {"max_concurrent": 1}, who=self.owner)

    def test_weights_permissions_validation_rounding_and_revocation(self) -> None:
        self.assertEqual(self.overview()["member_weights"], {"alice": 1, "bob": 1})
        for value in (None, [], {"*": 1}, {"missing": 1}, {"bob": None}, {"bob": True}, {"bob": "2"},
                      {"bob": 0.0001}, {"bob": -1}, {"bob": 1001}, {"bob": float("inf")},
                      {"bob": float("nan")}, {"bob": 2, "BOB": 1}):
            with self.subTest(value=value), self.assertRaises(CP.ColabPoolError) as cm:
                self.configure(value)
            self.assertEqual(cm.exception.code, 400)
        body = {"member_weights": {"alice": 1000, "BOB": 2.3456}}
        admin = _ident("boss", "admin")
        for who, data in ((self.member, body), (admin, dict(body, max_concurrent=2))):
            with self.assertRaises(CP.ColabPoolError) as cm:
                CP.update_pool_config(self.pid, data, who=who)
            self.assertEqual(cm.exception.code, 403)
        self.assertEqual(CP.update_pool_config(self.pid, body, who=admin), {"pool_id": self.pid})
        CP.save_provider_state("alice", {"member_weights": {"bob": 8}})
        self.assertEqual(self.overview(self.member)["member_weights"], {"alice": 1000, "bob": 2.346})
        CP.remove_member(self.pid, "bob", who=self.owner)
        self.assertEqual(CP.add_member(self.pid, "bob", who=self.owner)["member_weights"], {"alice": 1000, "bob": 1})
        self.assertEqual(self.configure({})["member_weights"], {"alice": 1, "bob": 1})

    def test_actual_usage_weights_tie_and_starvation(self) -> None:
        self.charge()
        self.add(True, "private-a | echo ok", age=45)
        self.add(False, "own-b | echo ok")
        pool = self.overview(self.member)
        self.assertEqual(pool["member_cu_7d"], {"alice": 4, "bob": 2})
        first, second = pool["waiting"]
        self.assertEqual((first["name"], first["rank_reason"], first["fair_rank"]), ("own-b", "fair", 1))
        self.assertEqual((second["project"], second["queue"], second["name"]), (None, None, None))
        self.assertEqual((second["eta_state"], second["est_start_ts"], second["est_end_ts"]), ("waiting_grab", None, None))
        self.assertNotIn("proj-a", json.dumps(pool))
        self.configure({"alice": 2})
        self.assertEqual(self.overview()["waiting"][0]["rank_reason"], "fifo")
        self.configure({"alice": 3})
        first = self.overview()["waiting"][0]
        self.assertEqual((first["name"], first["member_weight"], first["member_cu_7d"]), ("private-a", 3, 4))
        self.configure({})
        with DB.colab_read_conn() as conn:
            assert conn is not None
            picked = CP._next_queued_job_in_conn(conn, self.pid, now=self.now + WAIT_CAP_S - 45)
            assert picked
            self.assertEqual((picked["job_name"], picked["rank_reason"]), ("private-a", "starvation_guard"))

    def test_old_usage_expires_and_one_member_can_take_idle_card(self) -> None:
        self.charge(7 * 86400 + 1)
        self.configure({"bob": 0.01})
        self.add(False, "idle | echo ok # est_min=3 gpu=L4")
        _register_online_pool_card("labmon-pool-demo", "inst-demo", accel="L4", now=self.now)
        pool = self.overview()
        self.assertEqual(pool["member_cu_7d"], {"alice": 0, "bob": 0})
        job = pool["waiting"][0]
        self.assertEqual((job["rank_reason"], job["est_accel"], job["eta_state"]), ("direct", "L4", "estimated"))
        self.assertAlmostEqual(job["est_start_ts"], self.now, delta=5)
        self.assertEqual(job["est_end_ts"] - job["est_start_ts"], 180)

    def test_running_serial_eta_hardware_block_and_member_api(self) -> None:
        self.add(True, "run | echo ok # est_min=20", "next | echo ok # est_min=4", "last | echo ok")
        self.add(False, "wrong | echo ok # gpu=L4", "dep | echo ok # after=wrong")
        CP.record_attempt_start(self.pid, "proj-a", "jobs.txt", "run", host_id="vm-running",
                                accel="A100", t=self.now - 600)
        owner = self.overview()
        rows = {j["name"]: j for j in owner["waiting"]}
        self.assertEqual(rows["next"]["est_start_ts"], self.now + 600)
        self.assertEqual(rows["last"]["est_start_ts"], self.now + 840)
        self.assertIsNone(rows["last"]["est_end_ts"])
        self.assertTrue(rows["last"]["eta_rough"])
        self.assertEqual(rows["wrong"]["eta_state"], "waiting_grab")
        self.assertEqual(rows["dep"]["eta_state"], "blocked")
        self.assertIsNone(rows["dep"]["fair_rank"])
        pools = CP.list_pools_for_user(self.member, include_ledger=True)
        CP.attach_pool_waiting(pools, self.member)
        api = next(p for p in pools if p["pool_id"] == self.pid)
        fields = ("job_id", "est_start_ts", "est_end_ts", "eta_state", "fair_rank", "rank_reason")
        for left, right in zip(api["waiting"], self.overview(self.member)["waiting"], strict=True):
            self.assertEqual([left[k] for k in fields], [right[k] for k in fields])
        self.assertNotIn("proj-a", json.dumps(api))

    def test_earliest_compatible_card_parallel_limit_and_rough_tail(self) -> None:
        self.add(True, "a | echo ok # est_min=4", "b | echo ok # timeout_min=5", "c | echo ok # est_min=2")
        self.add(False, "d | echo ok # gpu=L4 est_min=2")
        grab = {"warm_cards": {
            "labmon-pool-a": {"host_id": "vm-a", "state": "busy", "accel": "L4", "eta_ts": self.now + 30},
            "labmon-pool-b": {"host_id": "vm-b", "state": "busy", "accel": "T4", "eta_ts": self.now + 10},
        }}
        with DB.colab_read_conn() as conn:
            items, _, _ = CP._pool_waiting_preview(conn, self.pid, "测试池", grab, now=self.now)
        a, b, c, d = items
        self.assertEqual((a["est_slot_host_id"], a["est_start_ts"]), ("vm-b", self.now + 10))
        self.assertEqual(b["est_start_ts"], a["est_end_ts"])
        self.assertEqual(c["est_start_ts"], b["est_start_ts"] + 300)
        self.assertTrue(c["eta_rough"])
        self.assertEqual(d["est_accel"], "L4")
        json.dumps(items, allow_nan=False)

    def test_grab_and_card_pick_match_preview(self) -> None:
        self.charge()
        self.add(True, "early | echo ok", age=40)
        self.add(False, "winner | echo ok")
        first = self.overview()["waiting"][0]
        with DB.colab_read_conn() as conn:
            assert conn is not None
            job = CP._next_queued_job_in_conn(conn, self.pid, card={"accel": "T4"}, now=self.now)
            assert job
            self.assertEqual(job["job_id"], first["job_id"])
        CP.handle_provider_heartbeat(self.pid, {"reconciled": True, "sessions": []}, provider_id="p1", t=self.now)
        CP.colab_grab_tick(self.pid, t=self.now + 1)
        tasks = CP.get_pool_host_view(self.pid, who=self.owner, t=self.now + 1)["grab"]["tasks"]
        self.assertEqual(tasks[0]["job_name"], "winner")

    def test_recheck_after_cooldown_and_allocation(self) -> None:
        """意图创建、冷却重试和分配回执分别读取当轮权重。"""
        from labmon import agent
        self.charge()
        self.add(True, "early | echo ok", age=40)
        self.add(False, "winner | echo ok")
        agent.provider_record_heartbeat(self.pid, {"reconciled": True, "sessions": []}, provider_id="p1", t=self.now)
        op = CP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]["dispatched"][0]
        CP.handle_grab_new_result(self.pid, op["op_id"], {"ok": False, "http_code": 412}, t=self.now + 1)
        self.configure({"alice": 4})
        retry = CP.colab_grab_tick(self.pid, t=self.now + 2)["pools"][self.pid]["dispatched"][0]
        self.assertNotEqual(retry["task_id"], op["task_id"])
        self.assertNotIn("early", json.dumps(self.overview(self.member)))
        self.configure({})
        result = CP.handle_grab_new_result(self.pid, retry["op_id"], {
            "ok": True, "session_name": retry["session_name"], "accel": retry["accel"], "endpoint": "demo",
        }, t=self.now + 3)
        self.assertEqual(result["action"], "reassigned")
        first = self.overview()["waiting"][0]
        self.assertTrue(first["locked"])
        self.assertEqual(first["name"], "winner")

    def test_skip_incompatible_or_over_budget_and_rank_before_limit(self) -> None:
        self.charge()
        self.add(True, *[f"q{i} | echo ok # gpu=L4" for i in range(51)], age=30)
        self.add(False, "head | echo ok # gpu=A100", "costly | echo ok # max_cu=100")
        pool = self.overview()
        self.assertEqual((pool["waiting_total"], len(pool["waiting"])), (53, 50))
        self.assertEqual(pool["waiting"][0]["name"], "head")
        with DB.colab_read_conn() as conn:
            assert conn is not None
            job = CP._next_queued_job_in_conn(conn, self.pid, card={"accel": "L4"}, now=self.now)
            assert job
            self.assertEqual(job["job_name"], "q0")
            rows, _, _ = CP._pool_waiting_preview(conn, self.pid, "测试池", {}, limit=60, now=self.now)
        self.assertEqual((rows[-1]["name"], rows[-1]["eta_state"]), ("costly", "blocked"))

    def test_config_route_and_member_read_scope_without_socket(self) -> None:
        from labmon import serve, users
        handler = object.__new__(serve.Handler)
        admin = _ident("boss", "admin")
        path = f"/api/colab/pools/{self.pid}"
        config = path + "/config"
        route = serve.route_of("POST", config)
        self.assertTrue(handler._own_colab_pool_owner(route, config, admin))
        with self.assertRaises(users.Denied):
            handler._own_colab_pool_owner(route, config, self.member)
        with self.assertRaises(users.Denied):
            handler._own_colab_pool(serve.route_of("GET", path), path, admin)
        with self.assertRaises(users.Denied):
            handler._own_colab_pool_owner(route, path + "/members/add", admin)

    def test_progress_identity_overrun_and_idle_parallel_card(self) -> None:
        from labmon import state
        self.add(True, "run | echo ok # est_min=1", "serial | echo ok # est_min=2")
        self.add(False, "parallel | echo ok # est_min=3")
        att = CP.record_attempt_start(self.pid, "proj-a", "jobs.txt", "run", host_id="vm-running",
                                      accel="A100", t=self.now - 120)
        rows = self.overview()["waiting"]
        self.assertTrue(rows[0]["eta_rough"])
        self.assertGreater(rows[0]["est_start_ts"], self.now)
        progress = [
            {"attempt_id": att["attempt_id"], "prog": {"eta_ts": self.now + 95}},
            {"attempt_id": "old", "prog": {"eta_ts": self.now + 1200}},
        ]
        state.write_atomic(state.state_dir() / "snapshot.json", json.dumps({
            "hosts": [{"id": "vm-running", "status": {"running": progress}}],
        }))
        CP.update_pool_config(self.pid, {"max_concurrent": 2}, who=self.owner)
        _register_online_pool_card("labmon-pool-extra", "inst-demo", accel="T4", now=self.now)
        serial, parallel = self.overview()["waiting"]
        self.assertEqual((serial["est_slot_host_id"], serial["est_start_ts"]), ("vm-running", self.now + 95))
        self.assertFalse(serial["eta_rough"])
        self.assertEqual(parallel["est_slot_host_id"], "labmon-pool-extra")
        self.assertLess(parallel["est_start_ts"], serial["est_start_ts"])
