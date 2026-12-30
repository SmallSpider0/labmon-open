"""共享 Colab 池的权重、选单、现卡顺延及按人脱敏。"""
from __future__ import annotations

import json

from labmon import colabpool as CP
from labmon import ephemeral as EP
from labmon import store as DB
from labmon import state, util, users
from labmon.worker.common import WAIT_CAP_S
from tests.fixtures import join_colab_pool, make_token, memory_request
from tests.sizes import MediumTest
from tests.test_colab_host import _sample, _ident, _poll_and_sync_online, _seed_pool_env
from tests.test_colab_warm_reuse import _register_online_pool_card


class ColabFairScheduleTest(MediumTest):
    def setUp(self) -> None:
        self.pid, self.owner, _ = _seed_pool_env(self)
        self.member = _ident("bob")
        self.now = int(util.now())
        from labmon import agent
        agent.provider_record_heartbeat(self.pid, {**_sample(self.now), "sessions": []}, provider_id="p1", t=self.now)
        join_colab_pool(self.pid, self.member.name, who=self.owner)
        for actor, project in ((self.owner, "proj-a"), (self.member, "proj-b")):
            CP.queue_new(actor, project, self.pid, "jobs.txt", par=1)

    def test_grab_specs_and_fixed_targets(self):
        names = ("L4", "G4", "H100", "v5e1", "v6e1")
        pool = CP.update_pool_config(self.pid, {"gpu_order": ["G4-hm", "H100-hm"]}, who=self.owner)
        self.assertEqual(pool["gpu_order"], ["G4", "H100"])
        targets = [{"accel": name, "high_mem": True} for name in names]
        clean = [{"accel": name, "high_mem": False} for name in names]
        CP.update_colab_grab_settings(self.pid, {"targets": targets + clean}, who=self.owner)
        self.assertEqual(CP.get_provider_state(self.owner.name)["grab"]["targets"], clean)
        for actor in (self.owner, self.member):
            view = CP.get_pool_host_view(self.pid, who=actor, t=self.now)
            self.assertEqual(view["accel_specs"], CP.model.COLAB_ACCEL_SPECS)
            self.assertEqual(view["targets"], clean)
            self.assertEqual(self.overview(actor)["grab_progress"]["targets"], clean)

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

    def test_grab_last_check_contract(self):
        pstate = CP.get_provider_state(self.owner.name)
        grab = dict(pstate.get("grab") or {})
        grab["last_check"] = {"t": self.now - 25, "dispatched": "op-1", "tier": 1, "accel": "L4"}
        pstate["grab"] = grab
        with DB.colab_write_tx("写入模拟 last_check 契约") as conn:
            conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(pstate), self.pid))
        hv = CP.get_pool_host_view(self.pid, who=self.owner, t=self.now)["grab"]["last_check"]
        ov = self.overview(self.owner)["grab_progress"]["last_check"]
        for payload in (hv, ov):
            self.assertIsInstance(payload, dict)
            self.assertEqual(payload["t"], self.now - 25)
            self.assertEqual(payload["accel"], "L4")
            self.assertEqual(payload["tier"], 1)
            self.assertNotIn("at", payload)

    def test_queue_pages_share_preview_and_permissions(self):
        self.add(True, *(f"batch_{i} | echo ok" for i in range(53)))
        path = f"/api/colab/pools/{self.pid}/queue"
        token = make_token(self.member.name, "user", ("read",))

        def page(query):
            code, _, raw = memory_request(path + query, token)
            self.assertEqual(code, 200)
            return json.loads(raw)

        first = page("")
        self.assertEqual((first["offset"], first["limit"], first["total"], first["has_more"]), (0, 50, 53, True))
        last = page("?offset=50&limit=999")
        self.assertEqual((last["limit"], last["has_more"]), (200, False))
        self.assertEqual([j["pool_rank"] for j in last["items"]], [51, 52, 53])
        for item in first["items"] + last["items"]:
            self.assertIsNone(item["name"])
            self.assertIsNone(item["project"])
            self.assertNotIn("job_id", item)
        self.assertEqual(page("?offset=-2&limit=0")["limit"], 1)
        for query in ("?limit=x", "?offset=1&offset=2"):
            self.assertEqual(memory_request(path + query, token)[0], 400)
        self.assertEqual(memory_request(path, make_token())[0], 403)
        for actor in (self.owner, _ident("boss", "admin")):
            if actor.role == "admin":
                join_colab_pool(self.pid, actor.name, who=self.owner)
            self.assertEqual(CP.views.pool_queue(self.pid, actor, 50, 1)["items"][0]["name"], "batch_50")

    def test_member_share_state_min_cu(self):
        for total, expected in ((0.0051, ["ok", "ok"]), (0.9999, ["ok", "ok"]), (1.0, ["over", "under"])):
            with self.subTest(total=total):
                rows = [{"user": "alice"}, {"user": "bob"}]
                CP.views._member_shares(rows, {"member_cu_7d": {"alice": total, "bob": 0},
                                               "member_weights": {"alice": 1, "bob": 1}})
                self.assertEqual([r["actual_share"] for r in rows], [1.0, 0.0])
                self.assertEqual([r["due_share"] for r in rows], [0.5, 0.5])
                self.assertEqual([r["fair_rank"] for r in rows], [2, 1])
                self.assertEqual([r["fair_state"] for r in rows], expected)

        rows = [{"user": "alice"}, {"user": "bob"}]
        CP.views._member_shares(rows, {"member_cu_7d": {"alice": 0.5, "bob": 0.5},
                                       "member_weights": {"alice": 1, "bob": 1}})
        self.assertEqual([r["fair_state"] for r in rows], ["ok", "ok"])

    def test_member_share_and_timeline(self):
        self.assertTrue(all(r["fair_state"] == "ok" for r in self.overview()["member_stats"]))
        self.charge()
        self.configure({self.member.name: 2})
        CP.update_pool_config(self.pid, {"targets": [{"accel": "A100"}]}, who=self.owner)
        self.add(True, "active | echo ok # est_min=20", "next | echo ok # est_min=5")
        CP.record_attempt_start(self.pid, "proj-a", "jobs.txt", "active", host_id="vm-active",
                                accel="A100", t=self.now - 60)
        admin = _ident("boss", "admin")
        join_colab_pool(self.pid, admin.name, who=self.owner)
        pool = self.overview()
        stats = {r["user"]: r for r in pool["member_stats"]}
        own, peer = stats[self.owner.name], stats[self.member.name]
        self.assertAlmostEqual(own["actual_share"], 2 / 3)
        self.assertEqual((peer["due_share"], peer["fair_rank"], peer["fair_state"]), (0.5, 2, "under"))
        self.assertEqual((own["fair_rank"], own["fair_state"]), (3, "over"))
        for actor in (self.owner, admin, self.member):
            timeline = self.overview(actor)["timeline"]
            self.assertEqual(timeline["now"] - timeline["win_start"], 86400)
            self.assertEqual({i["kind"] for i in timeline["items"]}, {"done", "running", "queued"})
            active, queued = timeline["items"][-2:]
            self.assertEqual(active["end_ts"], queued["start_ts"])
            self.assertEqual(queued["end_ts"], pool["waiting"][0]["est_end_ts"])
            self.assertEqual(queued["redacted"], actor == self.member)
            self.assertEqual(queued["job"], "" if actor == self.member else "next")
            if actor == self.member:
                self.assertNotIn("proj-a", json.dumps(timeline))
                self.assertTrue(any(i["is_mine"] and i["project"] == "proj-b" for i in timeline["items"]))

    def test_snapshot_forecast_ignores_poll_time(self):
        self.aged_card(1)
        self.add(True, "job | echo ok # est_min=5")
        snap = {"generated": self.now, "hosts": []}

        def project(delay):
            with util.freeze_clock(self.now + delay, thread_local=True):
                return next(p for p in CP.overview_pools_for_user(self.owner, snap=snap) if p["pool_id"] == self.pid)

        first = project(1)
        self.assertTrue(first["waiting"])
        self.assertTrue(first["timeline"]["items"])
        self.assertEqual(first, project(601))
        self.assertEqual(first["timeline"]["now"], self.now)

    def test_timeline_history_window_and_virtual_slot(self):
        self.charge(ago=25 * 3600)
        self.add(True, "bad | echo fail", age=240)
        att = CP.record_attempt_start(self.pid, "proj-a", "jobs.txt", "bad", host_id="vm-old", t=self.now - 180)
        CP.record_attempt_finish(att["attempt_id"], status="failed", rc=1, t=self.now - 60)
        hid = self.aged_card(21)
        self.add(True, "long | echo ok # est_min=180", "short | echo ok # est_min=5")
        pool = self.overview()
        timeline = pool["timeline"]
        self.assertEqual([i["kind"] for i in timeline["items"]], ["failed", "queued", "queued"])
        self.assertEqual(timeline["items"][1]["est_switch_ts"], pool["waiting"][0]["est_switch_ts"])
        self.assertEqual(timeline["items"][1]["lane_id"], timeline["items"][2]["lane_id"])
        lanes = {r["id"]: r for r in timeline["lanes"]}
        self.assertEqual(lanes["vm-old"]["state"], "ended")
        self.assertEqual(lanes[hid]["state"], "idle")
        self.assertEqual(lanes[hid]["card_deadline"], self.now + 9000)
        virtual = lanes[timeline["items"][1]["lane_id"]]
        self.assertTrue(virtual["is_virtual"])
        self.assertEqual(virtual["host_id"], "")
        self.assertGreaterEqual(timeline["win_end"], virtual["card_deadline"])

    def test_timeline_history_lane_state_keeps_live_idle(self):
        hid = self.aged_card(21)
        cards = [{"host_id": hid, "accel": "A100", "state": "warm_idle", "card_deadline": self.now + 3600}]
        rows = [
            (hid, "done", self.now - 1200, self.now - 600, self.owner.name, "proj-a", "warm-old", "a1", "{}"),
            ("vm-ended", "done", self.now - 1800, self.now - 900, self.owner.name, "proj-a", "gone", "a2", "{}"),
            ("vm-resumed", "done", self.now - 1800, self.now - 900, self.owner.name, "proj-a", "prev", "a3", "{}"),
            ("vm-resumed", "running", self.now - 300, None, self.owner.name, "proj-a", "cur", "a4", "{}"),
        ]
        timeline = CP.views._timeline_view(self.pid, self.owner, self.now, cards, rows, {"ends": {"a4": self.now + 300}})
        states = {r["id"]: r["state"] for r in timeline["lanes"]}
        self.assertEqual(states, {hid: "idle", "vm-ended": "ended", "vm-resumed": "running"})

    def test_timeline_real_bounds_and_snapshot_forecast(self):
        self.charge(ago=86400 - 1800)
        self.aged_card(1)
        self.add(True, "next | echo ok # est_min=5")
        snap = {"generated": self.now, "hosts": []}
        state.save_json(state.state_dir() / "snapshot.json", snap)
        timeline = next(p["timeline"] for p in CP.overview_pools_for_user(self.owner, snap=snap) if p["pool_id"] == self.pid)
        self.assertEqual((timeline["days"], timeline["win_start"], timeline["truncated"]), (1, self.now - 86400, False))
        self.assertEqual([b["kind"] for b in timeline["items"]], ["done", "done", "queued"])
        for item in timeline["items"][:2]:
            self.assertEqual((item["start_ts"], item["end_ts"]), (self.now - 88200, self.now - 84600))
        token = make_token(self.owner.name, "user", ("read",))
        with util.freeze_clock(self.now + 601, thread_local=True):
            code, _, raw = memory_request(f"/api/colab/pools/{self.pid}/timeline", token)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw), timeline)

    def test_timeline_history_route(self):
        self.charge(ago=6 * 86400)
        state.save_json(state.state_dir() / "snapshot.json", {"generated": self.now})
        token = make_token(self.member.name, "user", ("read",))
        url = f"/api/colab/pools/{self.pid}/timeline"
        for query in ("", "0", "-1", "61", "1.5", "x", "7&days=7", "7&days="):
            with self.subTest(query=query):
                self.assertEqual(memory_request(url + "?days=" + query, token)[0], 400)
        self.assertEqual(json.loads(memory_request(url, token)[2])["items"], [])
        code, _, raw = memory_request(url + "?days=7", token)
        self.assertEqual(code, 200)
        data = json.loads(raw)
        self.assertEqual((data["days"], data["win_start"]), (7, self.now - 7 * 86400))
        self.assertEqual(len(data["items"]), 2)
        for item in data["items"]:
            expected = (False, "proj-b", "previous") if item["owner"] == self.member.name else (True, "", "")
            self.assertEqual((item["redacted"], item["project"], item["job"]), expected)
        admin = make_token()
        self.assertEqual(memory_request(url, admin)[0], 403)
        join_colab_pool(self.pid, "boss", who=self.owner)
        self.assertEqual({b["project"] for b in json.loads(memory_request(url + "?days=7", admin)[2])["items"]},
                         {"proj-a", "proj-b"})

    def test_empty_timeline_private_etag(self):
        owner, member = [make_token(u.name, "user", ("read",)) for u in (self.owner, self.member)]
        url = f"/api/colab/pools/{self.pid}/timeline?days=60"
        state.save_json(state.state_dir() / "snapshot.json", {"generated": self.now})
        code, headers, raw = memory_request(url, owner)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw), dict(now=self.now, win_start=self.now - 60 * 86400, win_end=self.now,
                                              days=60, truncated=False, lanes=[], items=[]))
        self.assertEqual(headers["Cache-Control"], "private, no-cache")
        tag = headers["ETag"]
        with util.freeze_clock(self.now + 601, thread_local=True):
            code, _, body = memory_request(url, owner, etag=tag)
        self.assertEqual((code, body), (304, b""))
        code, headers, body = memory_request(url, member, etag=tag)
        self.assertEqual((code, body), (200, raw))
        self.assertNotEqual(headers["ETag"], tag)
        self.assertEqual(memory_request(url, make_token(), etag=tag)[0], 403)

    def test_timeline_latest_history_and_active_slots(self):
        with DB.colab_write_tx("合成同秒历史与跨窗在跑槽") as conn:
            conn.executemany(
                "INSERT INTO colab_attempts(attempt_id,pool_id,host_id,project,job_name,status,start_ts,end_ts) "
                "VALUES(?,?,'vm-test','proj-a',?,?,?,?)",
                [(str(i), self.pid, str(i), "done", self.now - 1000 + i // 2, self.now) for i in range(1501)]
                + [(k, self.pid, k, k, self.now - 90000, None) for k in ("running", "stopping")])
        snap = {"generated": self.now}
        viewer = users.read_viewer(_ident("boss", "admin"), "all")
        short = next(p["timeline"] for p in CP.overview_pools_for_user(viewer, snap=snap) if p["pool_id"] == self.pid)
        long = CP.views.pool_timeline(self.pid, viewer, snap, days=60)
        for data, limit in ((short, 400), (long, 1500)):
            self.assertTrue(data["truncated"])
            self.assertEqual([b["job"] for b in data["items"][:2]], ["running", "stopping"])
            self.assertEqual([b["job"] for b in data["items"][2:]], [str(i) for i in range(1501 - limit, 1501)])
        with DB.colab_write_tx("仅留下恰好达到上限的历史") as conn:
            conn.execute("DELETE FROM colab_attempts WHERE pool_id=? AND attempt_id='0'", (self.pid,))
        self.assertFalse(CP.views.pool_timeline(self.pid, self.owner, snap, days=60)["truncated"])

    def test_timeline_queue_limit(self):
        self.aged_card(1)
        self.add(True, *(f"fit_{i} | echo ok # est_min=2" for i in range(62)))
        pool = self.overview()
        self.assertEqual((pool["waiting_total"], len(pool["waiting"])), (62, 50))
        blocks = pool["timeline"]["items"]
        self.assertEqual(len(blocks), 60)
        self.assertEqual(blocks[-1]["job"], "fit_59")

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
        with self.assertRaises(CP.ColabPoolError) as denied:
            CP.update_pool_config(self.pid, body, who=admin)
        self.assertEqual(denied.exception.code, 403)
        CP.update_pool_config(self.pid, body, who=self.owner)
        CP.save_provider_state("alice", {"member_weights": {"bob": 8}})
        self.assertEqual(self.overview(self.member)["member_weights"], {"alice": 1000, "bob": 2.346})
        CP.remove_member(self.pid, "bob", who=self.owner)
        self.assertEqual(join_colab_pool(self.pid, "bob", who=self.owner)["member_weights"], {"alice": 1000, "bob": 1})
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
        CP.update_pool_config(self.pid, {"targets": [{"accel": "A100"}]}, who=self.owner)
        self.add(True, "run | echo ok # est_min=20", "next | echo ok # est_min=4", "last | echo ok")
        self.add(False, "wrong | echo ok # gpu=L4", "dep | echo ok # after=wrong")
        CP.record_attempt_start(self.pid, "proj-a", "jobs.txt", "run", host_id="vm-running",
                                accel="A100", t=self.now - 600)
        self.assertNotIn("proj-b", json.dumps(self.overview()["waiting"]))
        rows = {j["name"]: j for p in (self.overview(), self.overview(self.member)) for j in p["waiting"] if j["name"]}
        self.assertEqual(rows["next"]["est_start_ts"], self.now + 600)
        self.assertEqual(rows["last"]["est_start_ts"], self.now + 840)
        self.assertIsNone(rows["last"]["est_end_ts"])
        self.assertTrue(rows["last"]["eta_rough"])
        self.assertEqual(rows["wrong"]["eta_state"], "blocked")
        self.assertIn("未开启 L4", rows["wrong"]["why"])
        self.assertEqual(rows["dep"]["eta_state"], "blocked")
        self.assertIsNone(rows["dep"]["fair_rank"])
        pools = CP.list_pools_for_user(self.member, include_ledger=True)
        CP.attach_pool_waiting(pools, self.member)
        api = next(p for p in pools if p["pool_id"] == self.pid)
        fields = ("est_start_ts", "est_end_ts", "eta_state", "fair_rank", "rank_reason")
        for left, right in zip(api["waiting"], self.overview(self.member)["waiting"], strict=True):
            self.assertEqual([left[k] for k in fields], [right[k] for k in fields])
            if left["user"] == self.member.name:
                self.assertEqual(left["job_id"], right["job_id"])
            else:
                for item in (left, right):
                    self.assertNotIn("job_id", item)
                    self.assertNotIn("attempt_id", item)
        self.assertNotIn("proj-a", json.dumps(api))

    def test_earliest_compatible_card_parallel_limit_and_rough_tail(self) -> None:
        self.add(True, "a | echo ok # est_min=4", "b | echo ok # timeout_min=5", "c | echo ok # est_min=2")
        self.add(False, "d | echo ok # gpu=L4 est_min=2")
        grab = {"targets": [{"accel": "L4"}, {"accel": "T4"}], "warm_cards": {
            "labmon-pool-alice-a": {"origin_op_id": "new-a", "host_id": "vm-a", "state": "busy", "accel": "L4", "eta_ts": self.now + 30},
            "labmon-pool-alice-b": {"origin_op_id": "new-b", "host_id": "vm-b", "state": "busy", "accel": "T4", "eta_ts": self.now + 10},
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
        first = self.overview(self.member)["waiting"][0]
        with DB.colab_read_conn() as conn:
            assert conn is not None
            job = CP._next_queued_job_in_conn(conn, self.pid, card={"accel": "T4"}, now=self.now)
            assert job
            self.assertEqual(job["job_id"], first["job_id"])
        CP.handle_provider_heartbeat(self.pid, {**_sample(self.now), "reconciled": True, "sessions": []}, provider_id="p1", t=self.now)
        CP.colab_grab_tick(self.pid, t=self.now + 1)
        tasks = CP.get_pool_host_view(self.pid, who=self.member, t=self.now + 1)["grab"]["tasks"]
        self.assertEqual(tasks[0]["job_name"], "winner")

    def test_recheck_after_cooldown_and_allocation(self) -> None:
        """意图创建、冷却重试和分配回执分别读取当轮权重。"""
        from labmon import agent
        self.charge()
        self.add(True, "early | echo ok", age=40)
        self.add(False, "winner | echo ok")
        agent.provider_record_heartbeat(self.pid, {**_sample(self.now), "reconciled": True, "sessions": []}, provider_id="p1", t=self.now)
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
        first = self.overview(self.member)["waiting"][0]
        self.assertTrue(first["locked"])
        self.assertEqual(first["name"], "winner")

    def test_skip_incompatible_or_over_budget_and_rank_before_limit(self) -> None:
        self.charge()
        self.add(True, *[f"q{i} | echo ok # gpu=L4" for i in range(51)], age=30)
        self.add(False, "head | echo ok # gpu=A100", "costly | echo ok # max_cu=100")
        pool = self.overview(self.member)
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
        with self.assertRaises(users.Denied):
            handler._own_colab_pool_owner(route, config, admin)
        with self.assertRaises(users.Denied):
            handler._own_colab_pool_owner(route, config, self.member)
        with self.assertRaises(users.Denied):
            handler._own_colab_pool(serve.route_of("GET", path), path, admin)
        with self.assertRaises(users.Denied):
            handler._own_colab_pool_owner(route, path + "/members/add", admin)

    def test_progress_identity_overrun_and_idle_parallel_card(self) -> None:
        from labmon import state
        CP.update_pool_config(self.pid, {"targets": [{"accel": "A100"}, {"accel": "T4"}]}, who=self.owner)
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
        _register_online_pool_card("labmon-pool-extra", "inst-demo", accel="T4", high_mem=False, now=self.now)
        serial, parallel = self.overview()["waiting"]
        self.assertEqual((serial["est_slot_host_id"], serial["est_start_ts"]), ("vm-running", self.now + 95))
        self.assertFalse(serial["eta_rough"])
        self.assertEqual(parallel["est_slot_host_id"], "labmon-pool-extra")
        self.assertLess(parallel["est_start_ts"], serial["est_start_ts"])

    def test_member_cold_launch_visibility_before_and_after_sync(self) -> None:
        from labmon import agent
        other = _ident("carol")
        join_colab_pool(self.pid, other.name, who=self.owner)
        self.add(False, "mine | echo ok # est_min=10")
        agent.provider_record_heartbeat(self.pid, {**_sample(self.now), "reconciled": True, "sessions": []}, provider_id="p1", t=self.now)
        op = CP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]["dispatched"][0]
        CP.handle_grab_new_result(self.pid, op["op_id"], {
            "ok": True, "session_name": op["session_name"], "accel": op["accel"], "high_mem": True,
        }, t=self.now + 1)
        for phase in ("launching", "busy"):
            if phase == "busy":
                self.assertTrue(_poll_and_sync_online(self.pid, self.now + 2))
            self.check_member_card(phase, other)
            # 模拟旧卡顶层仍保留前一成员的记录。
            with DB.colab_write_tx("模拟旧热卡归属") as conn:
                row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (self.pid,)).fetchone()
                ps = json.loads(row[0])
                raw = ps["grab"]["warm_cards"][op["session_name"]]
                self.assertEqual(raw["submitted_by"], self.member.name)
                raw["submitted_by"] = other.name
                conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (json.dumps(ps), self.pid))
            self.check_member_card(phase, other)

    def check_member_card(self, phase, other) -> None:
        for actor, expected in ((self.member, ("proj-b", "jobs.txt", "mine")), (other, (None,) * 3)):
            with self.subTest(phase=phase, actor=actor.name):
                card = CP.get_pool_host_view(self.pid, who=actor, t=self.now + 3)["warm_cards"][0]
                self.assertEqual(card["state"], phase)
                self.assertEqual(card["submitted_by"], self.member.name)
                self.assertEqual(tuple(card[k] for k in ("project", "jobs_name", "job_name")), expected)
                if actor == other or phase == "busy":
                    self.assertNotIn("pending_job", card)

    def aged_card(self, hours):
        hid = "labmon-pool-aged"
        _register_online_pool_card(hid, "aged", now=self.now)
        with DB.colab_write_tx("模拟托管实例已运行时长") as conn:
            raw = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (self.pid,)).fetchone()
            ps = json.loads(raw[0])
            ps["grab"]["warm_cards"][hid]["created_at"] = self.now - hours * 3600
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(ps), self.pid))
        return hid

    def adopt(self, **timing):
        session = dict(name="manual", endpoint="ep-manual", accel="L4", **timing)
        CP.handle_provider_heartbeat(self.pid, dict(_sample(self.now+1), reconciled=True, sessions=[session]),
                                     provider_id="p1", t=self.now+1)
        return CP.adopt_manual_session(self.pid, "manual", who=self.owner, t=self.now+2)

    def test_hot_card_cut_margin(self):
        from labmon.colab_pool import schedule
        from labmon.worker import sched
        self.add(True, "too_long | echo ok # est_min=364")
        card = self.adopt(born_at=self.now+2-17*3600)
        self.assertIsNone(card["absorbed"])
        for minutes in (260, 261, 364):
            job = dict(est_min=minutes, project="proj-a", name="edge")
            cut = sched.duration([], job)["cut"]
            self.assertEqual(schedule.fits_lifetime(job, card["card"], self.now+2), cut <= 390)

    def test_history_cut_keeps_slowest_sample(self):
        from labmon.colab_pool import schedule
        history = [dict(project="proj-a", name="edge", rc="0", min=m, t1=self.now-i)
                   for i, m in enumerate((420, 300, 300))]
        for estimate in (None, 300):
            job = dict(project="proj-a", job_name="edge", hints={}, est_min=estimate)
            schedule.estimate_job(job, (history, []))
            self.assertEqual((job["est_min"], job["cut_min"]), (300, 420))
            self.assertFalse(schedule.fits_lifetime(job, {"born_at": self.now-17*3600}, self.now))

    def test_adopt_old_card_keeps_physical_start(self):
        self.add(True, "short | echo ok # est_min=5")
        born = self.now - 22*3600
        result = self.adopt(started_at=born)
        self.assertEqual(result["card"]["born_at"], born)
        self.assertIsNone(result["absorbed"])
        self.assertTrue(self.overview()["warm_cards"][0]["draining"])

    def test_adopt_unknown_age_accepts_estimated_job(self):
        self.add(True, "long | echo ok # est_min=600")
        result = self.adopt()
        self.assertIsNone(result["card"]["born_at"])
        self.assertEqual(result["absorbed"]["job_name"], "long")
        self.assertIsNone(self.overview()["warm_cards"][0]["card_deadline"])
        cmd, = _poll_and_sync_online(self.pid, self.now+3)
        self.assertEqual(cmd["payload"]["host_id"], result["card"]["host_id"])

    def test_adopt_unknown_age_over_limit(self):
        from labmon.colab_pool import schedule
        card = self.adopt()["card"]
        self.assertTrue(schedule.fits_lifetime({"est_min": 940}, card, self.now))
        self.assertFalse(schedule.fits_lifetime({"est_min": 941}, card, self.now))
        self.assertTrue(schedule.fits_lifetime({"est_min": 941}, card, self.now, fresh=True))
        self.add(True, "long | echo ok # est_min=1411")
        CP.colab_grab_tick(self.pid, t=self.now+3)
        idle = self.overview()["warm_cards"][0]
        self.assertEqual(idle["state"], "warm_idle")
        t = self.now + 2 + idle["idle_release_s"]
        session = dict(name="manual", endpoint="ep-manual", accel="L4")
        CP.handle_provider_heartbeat(self.pid, dict(_sample(t), reconciled=True, sessions=[session]), provider_id="p1", t=t)
        CP.colab_grab_tick(self.pid, t=t)
        released = CP.get_pool_host_view(self.pid, who=self.owner, t=t)["warm_cards"][0]
        self.assertIn("空闲满", released["release_reason"])

    def test_adopt_later_heartbeat_only_shortens_lifetime(self):
        from labmon import colab_host as host
        daemon = host.ColabHostDaemon(pool_id=self.pid, urls=["https://board.invalid"], token="test",
                                      state_path=self.tmp / "host_state.json")
        self.adopt()
        raw = dict(name="manual", endpoint="ep-manual", accel="L4")
        for delta, hours in ((3, 21), (4, 1)):
            daemon.state.note_managed_session("manual", dict(endpoint="ep-manual", started_at=self.now-hours*3600))
            sessions = daemon._enrich_sessions([raw])
            t = self.now+delta
            CP.handle_provider_heartbeat(self.pid, dict(_sample(t), reconciled=True, sessions=sessions),
                                         provider_id="p1", t=t)
            self.assertEqual(self.overview()["warm_cards"][0]["card_deadline"], self.now+9000)
        self.assertIsNone(daemon._enrich_sessions([dict(raw, endpoint="other")])[0].get("started_at"))

    def test_adopt_agent_supplies_earlier_boot(self):
        self.check_agent_boot()

    def test_adopt_agent_corrects_observed_birth(self):
        self.check_agent_boot(born_at=self.now)

    def check_agent_boot(self, **timing):
        from labmon import agent
        self.add(True, "probe | echo ok # est_min=1")
        self.assertIsNotNone(self.adopt(**timing)["absorbed"])
        cmd, = agent.provider_poll(self.pid, timeout=0, t=self.now+3)["commands"]
        pl = cmd["payload"]
        EP.sync_agent_state(pl["host_id"], instance_id=pl["instance_id"], t=self.now+4,
                            status={"running": []}, meta={"started_at": self.now-22*3600})
        card = self.overview()["warm_cards"][0]
        self.assertTrue(card["draining"])
        self.assertEqual(card["card_deadline"], self.now+5400)

    def test_launch_rechecks_estimate_after_reservation(self):
        from labmon import agent
        self.add(True, "exact | echo ok # est_min=100")
        result = self.adopt(born_at=self.now+2-21*3600)
        self.assertEqual(result["absorbed"]["job_name"], "exact")
        poll = agent.provider_poll(self.pid, timeout=0, t=self.now+62)
        self.assertNotIn("launch_worker", [c["op"] for c in poll["commands"]])
        with DB.colab_read_conn() as conn:
            row = conn.execute("SELECT status FROM colab_jobs WHERE job_id=?", (result["absorbed"]["job_id"],)).fetchone()
            self.assertEqual(row[0], "queued")
        self.assertEqual(self.overview()["warm_cards"][0]["state"], "launching")
        t = result["card"]["launch_deadline"] + 1
        agent.provider_record_heartbeat(self.pid, dict(_sample(t), reconciled=True, sessions=[]), provider_id="p1", t=t)
        CP.colab_grab_tick(self.pid, t=t)
        self.assertEqual(self.overview()["warm_cards"][0]["state"], "reconcile_hold")
        self.assertEqual(self.overview()["waiting"][0]["name"], "exact")

    def test_lifetime_keeps_incompatible_idle_card_and_grabs(self):
        CP.update_pool_config(self.pid, {"max_concurrent": 2}, who=self.owner)
        self.aged_card(21)
        self.add(True, "long | echo ok # est_min=160")
        tick = CP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]
        card = CP.get_pool_host_view(self.pid, who=self.owner, t=self.now)["warm_cards"][0]
        self.assertEqual(card["state"], "warm_idle")
        self.assertEqual(card["card_deadline"], self.now + 9000)
        self.assertFalse(tick.get("absorbed"))
        self.assertEqual(len(tick["dispatched"]), 1)

    def test_drain_at_22h_even_without_estimate(self):
        from labmon.colab_pool import schedule
        self.assertFalse(schedule.fits_lifetime({}, {"born_at": self.now-22*3600}, self.now, fresh=True))
        self.aged_card(22)
        self.add(True, "unknown | echo ok")
        self.assertTrue(self.overview()["warm_cards"][0]["draining"])
        CP.colab_grab_tick(self.pid, t=self.now)
        self.assertEqual(self.overview()["warm_cards"][0]["state"], "warm_idle")

    def test_forecast_boundary_and_single_cold_start(self):
        from labmon.colab_pool import schedule
        hid = self.aged_card(21)
        self.add(True, "exact | echo ok # est_min=100", "next | echo ok # est_min=40", "last | echo ok # est_min=30")
        with DB.colab_read_conn() as conn:
            raw = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (self.pid,)).fetchone()
            rows, _, _ = CP._pool_waiting_preview(conn, self.pid, "测试", json.loads(raw[0])["grab"],
                                                   now=self.now, viewer=self.owner)
        first, second, third = rows
        self.assertEqual((first["est_slot_host_id"], first["est_end_ts"]), (hid, self.now+6000))
        self.assertEqual(second["est_switch_ts"], first["est_end_ts"])
        self.assertEqual(second["est_start_ts"], first["est_end_ts"]+schedule.COLD_START_S)
        self.assertIsNone(second["est_slot_host_id"])
        self.assertEqual(third["est_start_ts"], second["est_end_ts"])
        self.assertNotIn("est_switch_ts", third)

    def _check_fresh_launch(self, minutes, delay):
        self.add(False, f"long | echo ok # est_min={minutes}")
        if minutes == 1411:
            self.assertIn("超时", self.overview(self.member)["waiting"][0]["lifetime_warning"])
        op = CP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]["dispatched"][0]
        result = CP.handle_grab_new_result(self.pid, op["op_id"], {
            "ok": True, "session_name": op["session_name"], "accel": op["accel"], "high_mem": True,
        }, t=self.now+1)
        self.assertEqual(result["action"], "launched")
        if minutes == 1411:
            self.assertIn("超时", self.overview(self.member)["warm_cards"][0]["slots"][0]["lifetime_warning"])
        from labmon import agent
        t = self.now+1+delay
        agent.provider_record_heartbeat(self.pid, dict(_sample(t), sessions=[{"name": op["session_name"]}]),
                                        provider_id="p1", t=t)
        cmd, = _poll_and_sync_online(self.pid, t)
        self.assertEqual(cmd["payload"]["job_name"], "long")

    def test_oversize_warns_without_grab_loop(self):
        self._check_fresh_launch(1411, 1)

    def test_fresh_launch_at_exact_lifetime(self):
        self._check_fresh_launch(1410, 1)

    def test_fresh_launch_after_three_minutes(self):
        self._check_fresh_launch(1408, 180)

    def test_hour_old_card_rejected_for_full_lifetime(self):
        CP.update_pool_config(self.pid, {"max_concurrent": 2}, who=self.owner)
        self.aged_card(1)
        self.add(True, "long | echo ok # est_min=1410")
        tick = CP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]
        self.assertFalse(tick.get("absorbed"))
        self.assertEqual(len(tick["dispatched"]), 1)
        self.assertEqual(self.overview()["warm_cards"][0]["state"], "warm_idle")

    def test_floor_stops_grab_and_reuse_without_max_cu(self):
        self.add(True, "new | echo ok # est_min=10")
        EP.save_colab("alice", {"balance": 7, "updated": self.now}, t=self.now)
        CP.update_pool_config(self.pid, {"min_balance_cu": 8}, who=self.owner)
        self.assertFalse(CP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid].get("dispatched"))
        hid = self.aged_card(1)
        row = self.overview()["waiting"][0]
        self.assertEqual(row["eta_state"], "blocked")
        with self.assertRaisesRegex(CP.ColabPoolError, "保护线"):
            CP.dispatch_pool_lease_start(self.pid, hid, row["job_id"], t=self.now)
        for text in ("余额 7", "已预留 0", "保护线 8"):
            self.assertIn(text, row["why"])
        CP.colab_grab_tick(self.pid, t=self.now+1)
        card = self.overview()["warm_cards"][0]
        self.assertEqual(card["state"], "warm_idle")
        self.assertIn("低余额保护线", card["budget_block_reason"])
        CP.update_pool_config(self.pid, {"min_balance_cu": 7}, who=self.owner)
        self.assertEqual(self.overview()["waiting"][0]["eta_state"], "estimated")

    def test_floor_rechecked_before_provider_delivery(self):
        from labmon import agent
        self.add(True, "new | echo ok # max_cu=3")
        EP.save_colab("alice", {"balance": 10, "updated": self.now}, t=self.now)
        op = CP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]["dispatched"][0]
        CP.update_pool_config(self.pid, {"min_balance_cu": 8}, who=self.owner)
        poll = agent.provider_poll(self.pid, timeout=0, t=self.now+1)
        self.assertFalse([c for c in poll["commands"] if c["op"] == "new"])
        CP.update_pool_config(self.pid, {"min_balance_cu": 7}, who=self.owner)
        poll = agent.provider_poll(self.pid, timeout=0, t=self.now+2)
        self.assertIn(op["op_id"], [c["op_id"] for c in poll["commands"]])

    def test_forecast_cost_uses_reservations_and_floor_without_hard_stop(self):
        CP.update_pool_config(self.pid, {"min_balance_cu": 5, "max_concurrent": 2}, who=self.owner)
        EP.save_colab("alice", {"balance": 20, "updated": self.now}, t=self.now)
        self.add(True, "live | echo ok # max_cu=5")
        CP.record_attempt_start(self.pid, "proj-a", "jobs.txt", "live", host_id="busy", t=self.now)
        self.aged_card(1)
        self.add(False, "estimate | echo ok # est_min=60", "explicit | echo ok # max_cu=3 est_min=60")
        estimate, explicit = self.overview(self.member)["waiting"]
        self.assertEqual((estimate["available_cu"], estimate["est_cu"]), (10, 11.77))
        self.assertTrue(estimate["budget_ddl"])
        self.assertEqual(estimate["eta_state"], "estimated")
        self.assertNotIn("est_cu", explicit)
        self.assertNotIn("budget_ddl", explicit)

    def test_member_limit_isolated_and_estimated_budget_private(self):
        self.charge()
        CP.update_pool_config(self.pid, {"member_cu_limit": 4}, who=self.owner)
        self.aged_card(1)
        self.add(True, "blocked | echo ok # est_min=15")
        self.add(False, "other | echo ok # est_min=60")
        allowed, blocked = self.overview(self.member)["waiting"][0], self.overview()["waiting"][1]
        self.assertEqual((allowed["name"], allowed["available_cu"]), ("other", 2))
        self.assertEqual(allowed["est_cu"], 11.77)
        self.assertTrue(allowed["budget_ddl"])
        self.assertEqual(blocked["eta_state"], "blocked")
        self.assertIn("成员 CU 上限", blocked["why"])
        hidden = self.overview(self.member)["waiting"][1]
        for k in ("available_cu", "est_cu", "budget_ddl", "budget_block_reason"):
            self.assertNotIn(k, hidden)
        self.assertNotIn("上限", hidden["why"])
        with self.assertRaises(CP.ColabPoolError):
            CP.record_attempt_start(self.pid, "proj-a", "jobs.txt", "blocked", host_id="other-vm", t=self.now)
        tick = CP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]
        self.assertEqual(tick["absorbed"][0]["job_id"], allowed["job_id"])

    def test_member_at_limit_cannot_trigger_grab(self):
        self.charge()
        CP.update_pool_config(self.pid, {"member_cu_limit": 3.5}, who=self.owner)
        self.add(True, "held | echo ok")
        self.assertFalse(CP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid].get("dispatched"))
        self.add(False, "next | echo ok")
        tick = CP.colab_grab_tick(self.pid, t=self.now+1)["pools"][self.pid]
        self.assertEqual(len(tick["dispatched"]), 1)
        self.assertEqual(self.overview()["waiting"][0]["user"], "bob")

    def test_soft_limits_never_stop_running_job(self):
        self.charge()
        self.add(True, "keep | echo ok")
        att = CP.record_attempt_start(self.pid, "proj-a", "jobs.txt", "keep", host_id="live-vm", instance_id="inst-1", cu_rate=12.0, t=self.now)
        EP.save_colab("alice", {"balance": 1.0, "updated": self.now}, t=self.now)
        CP.update_pool_config(self.pid, {"min_balance_cu": 10.0, "member_cu_limit": 1.0}, who=self.owner)
        wd = CP.check_cu_budgets(self.pid, t=self.now + 7200)
        self.assertEqual(wd["stopped"], [])
        self.assertEqual(wd["warned"], [])
        with DB.colab_read_conn() as conn:
            st = conn.execute("SELECT status FROM colab_attempts WHERE attempt_id = ?", (att["attempt_id"],)).fetchone()[0]
        self.assertEqual(st, "running")

    def test_idle_old_tier_requires_grab(self) -> None:
        CP.handle_provider_heartbeat(self.pid, {**_sample(self.now), "reconciled": True, "sessions": []}, provider_id="p1", t=self.now)
        _register_online_pool_card("labmon-pool-old", "old", accel="T4", high_mem=False, now=self.now)
        CP.update_pool_config(self.pid, {"targets": [{"accel": "L4"}]}, who=self.owner)
        self.add(False, "new | echo ok")
        job = self.overview()["waiting"][0]
        tick = CP.colab_grab_tick(self.pid, t=self.now + 1)["pools"][self.pid]
        self.assertEqual(tick["dispatched"][0]["accel"], "L4")
        self.assertEqual(job["eta_state"], "waiting_grab")
        self.assertIsNone(job["est_slot_host_id"])

    def check_reduced_capacity(self, old: str, idle: str) -> None:
        from labmon import agent
        agent.provider_record_heartbeat(self.pid, {**_sample(self.now), "reconciled": True, "sessions": []}, provider_id="p1", t=self.now)
        CP.update_pool_config(self.pid, {"max_concurrent": 2}, who=self.owner)
        self.add(True, "run | echo ok # est_min=20")
        CP.record_attempt_start(self.pid, "proj-a", "jobs.txt", "run", host_id="vm-running",
                                accel=old, t=self.now - 600)
        _register_online_pool_card("labmon-pool-idle", "idle", accel=idle, high_mem=False, now=self.now)
        CP.update_pool_config(self.pid, {"max_concurrent": 1, "targets": [{"accel": idle}]}, who=self.owner)
        self.add(False, "new | echo ok # est_min=2")
        job = self.overview()["waiting"][0]
        CP.colab_grab_tick(self.pid, t=self.now + 1)
        card = CP.get_pool_host_view(self.pid, who=self.owner)["warm_cards"][0]
        self.assertEqual(card["state"], "warm_idle")
        self.assertEqual(CP.queue_ls(self.member, "proj-b", pool_id=self.pid)[0]["rows"][0]["status"], "pending")
        self.assertEqual(job["est_start_ts"], self.now + 600)
        self.assertEqual(job["est_slot_host_id"], "labmon-pool-idle")
        self.assertEqual(job["est_accel"], idle)

    def test_reduced_capacity_delays_idle_card(self) -> None:
        self.check_reduced_capacity("T4", "T4")

    def test_old_tier_releases_capacity_without_reuse(self) -> None:
        self.check_reduced_capacity("T4", "L4")

    def test_inflight_grab_has_no_known_release(self) -> None:
        CP.update_pool_config(self.pid, {"max_concurrent": 1}, who=self.owner)
        self.add(False, "new | echo ok")
        grab = {"warm_cards": {"labmon-pool-alice-idle": {"origin_op_id": "new-idle", "host_id": "vm", "state": "warm_idle", "accel": "T4"}},
                "tasks": [{"id": "grab", "status": "submitting"}]}
        with DB.colab_read_conn() as conn:
            for status in ("submitting", "running", "handoff", "needs_reconcile", "done", "waiting"):
                expected = self.now if status in ("done", "waiting") else None
                grab["tasks"][0]["status"] = status
                rows, _, _ = CP._pool_waiting_preview(conn, self.pid, "测试池", grab, now=self.now)
                self.assertEqual(rows[0]["est_start_ts"], expected)
                self.assertEqual(rows[0]["eta_state"], "blocked" if expected is None else "estimated")

    def test_overcommitted_pool_waits_for_both_old_cards(self) -> None:
        CP.update_pool_config(self.pid, {"max_concurrent": 2}, who=self.owner)
        for owner, proj, minutes in ((True, "proj-a", 20), (False, "proj-b", 15)):
            self.add(owner, f"run | echo ok # est_min={minutes}")
            CP.record_attempt_start(self.pid, proj, "jobs.txt", "run", host_id=f"vm-{minutes}",
                                    accel="T4", t=self.now - 600)
        CP.update_pool_config(self.pid, {"max_concurrent": 1, "targets": [{"accel": "L4"}]}, who=self.owner)
        _register_online_pool_card("labmon-pool-idle", "idle", accel="L4", now=self.now)
        self.add(False, "first | echo ok # timeout_min=5", age=20)
        self.add(True, "second | echo ok # est_min=2", "old | echo ok # gpu=T4")
        first, second, old = self.overview()["waiting"]
        self.assertEqual(first["est_start_ts"], self.now + 600)
        self.assertEqual(second["est_start_ts"], self.now + 900)
        self.assertTrue(second["eta_rough"])
        self.assertEqual(old["eta_state"], "blocked")
        self.assertIn("未开启 T4", old["why"])

    def test_launching_old_card_reserves_pool_until_estimated_end(self) -> None:
        CP.update_pool_config(self.pid, {"max_concurrent": 1}, who=self.owner)
        self.add(False, "new | echo ok")
        grab = {"targets": [{"accel": "L4"}], "warm_cards": {
            "labmon-pool-alice-idle": {"origin_op_id": "new-idle", "host_id": "vm", "state": "warm_idle", "accel": "L4"},
            "labmon-pool-alice-old": {"origin_op_id": "new-old", "host_id": "old", "state": "launching", "accel": "T4",
                                "assigned_at": self.now, "pending_job": {"est_min": 10}},
        }}
        with DB.colab_read_conn() as conn:
            rows, _, _ = CP._pool_waiting_preview(conn, self.pid, "测试池", grab, now=self.now)
        self.assertEqual(rows[0]["est_slot_host_id"], "vm")
        self.assertEqual(rows[0]["est_start_ts"], self.now + 600)
