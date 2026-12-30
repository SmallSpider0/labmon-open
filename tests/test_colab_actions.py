"""Colab 逐用户动作与真实 HTTP 读写路由的离线契约。"""
import json
from unittest.mock import patch

from labmon import colabpool as cp, lease, serve, state, store, users, util
from tests import fixtures
from tests.sizes import MediumTest
from tests.test_colab_slots import _SlotFixture
from tests.test_colab_host import T0, _enqueue_pool_job, _sample, _seed_pool_env


class ColabActionsTest(MediumTest):
    def setUp(self):
        self.pid, self.owner, self.provider = _seed_pool_env(self)
        self.enterContext(util.freeze_clock(T0 + 2))
        self.url = "/api/colab/pools/" + self.pid
        fixtures.add_account("ops", "admin", t=T0)
        for name in ("bob", "ops"):
            fixtures.join_colab_pool(self.pid, name, who=self.owner, t=T0)
        self.tokens = {
            "owner": fixtures.make_token("alice", "user", ("read", "project")),
            "admin": fixtures.make_token("ops", "admin", ("admin", "read", "project")),
            "member": fixtures.make_token("bob", "user", ("read", "project")),
            "observer": fixtures.make_token("boss", "admin", ("admin", "read", "project")),
            "readonly": fixtures.make_token("alice", "user", ("read",)),
        }
        self.entry = "lan"
        self.seq = 0
        state.save_json(state.overview_snapshot_path(), dict(generated=T0, projects=[], hosts=[], occ={}))
        serve._OVERVIEW_CACHE.clear()
        self.addCleanup(serve._OVERVIEW_CACHE.clear)

    def request(self, role, path, body=None, expected=200):
        code, _, raw = fixtures.memory_request(path, self.tokens[role], body=body, entry=self.entry)
        result = json.loads(raw)
        self.assertEqual(code, expected, (role, path, result.get("error")))
        return result

    def view(self, role, path="/host"):
        scope = "?scope=all" if role in ("admin", "observer") else ""
        return self.request(role, self.url + path + scope)

    def overview(self, role):
        items = self.request(role, "/overview.json?scope=all")["colab_pools"]
        return next(p for p in items if p["pool_id"] == self.pid)

    def update(self, **fields):
        with store.colab_write_tx("准备合成池状态") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (self.pid,)).fetchone()[0])
            ps["grab"].update(fields)
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(ps), self.pid))
            store.colab_bump_gen(conn, pool_id=self.pid)

    def card(self, status="warm_idle", **extra):
        self.seq += 1
        name = f"labmon-pool-alice-card{self.seq}"
        card = dict(session_name=name, host_id=f"gpu-{self.seq}", state=status, accel="L4",
                    origin_op_id=f"new-{self.seq}", idle_since=T0, created_at=T0)
        card.update(extra)
        self.update(warm_cards={name: card})
        return dict(session_name=name)

    def check_action(self, item, name, expected):
        action = item["actions"][name]
        self.assertIs(action["allowed"], expected == 200, (name, action))
        self.assertEqual(bool(action["reason"]), expected != 200, name)
        self.assertIsInstance(action["confirm"], bool)

    def test_roles_entries_and_scopes(self):
        for self.entry, ops in (("lan", False), ("public", False), ("public", True)):
            users.set_public_ops("ops", ops, "boss")
            for role in self.tokens:
                with self.subTest(entry=self.entry, ops=ops, role=role):
                    payload = self.card()
                    host = self.view(role)
                    self.assertEqual(host["viewer_role"], "owner" if role == "readonly" else role)
                    code = 200 if role == "owner" else 403
                    self.check_action(host, "edit_config", code)
                    self.request(role, self.url + "/config", {"idle_release_s": 90}, code)
                    self.check_action(host, "save_policy", code)
                    self.request(role, self.url + "/public-policy", {"public_policy": "submit"}, code)
                    self.check_action(host, "sync", code)
                    self.request(role, self.url + "/sync", {}, code)
                    release = 200 if role in ("owner", "admin") else 403
                    self.check_action(host["warm_cards"][0], "release", release)
                    self.request(role, self.url + "/cards/release", payload, release)

    def test_same_snapshot_isolates_observer_and_readonly_token(self):
        self.card()
        for role in ("owner", "observer", "admin", "member", "readonly", "owner"):
            with self.subTest(role=role):
                pool = self.overview(role)
                host = self.view(role)
                detail = self.view(role, "")["pool"]
                items = self.request(role, "/api/colab/pools?scope=all")["pools"]
                listed = next(p for p in items if p["pool_id"] == self.pid)
                for view in (listed, detail, host):
                    self.assertEqual(pool["actions"], view["actions"])
                    self.assertEqual(pool["viewer_role"], view["viewer_role"])
                self.check_action(pool, "manage_members", 200 if role == "owner" else 403)
                self.check_action(pool["warm_cards"][0], "release", 200 if role in ("owner", "admin") else 403)
        cp.remove_member(self.pid, "ops", who=self.owner)
        self.assertEqual(self.overview("admin")["viewer_role"], "observer")
        self.check_action(self.overview("admin")["warm_cards"][0], "release", 403)

    def test_leave_requires_account_and_cache_tracks_scope(self):
        code = fixtures.add_account("sam", "user")
        session, _ = users.setup("sam", code, "demo-pool-1234", "lan")
        fixtures.join_colab_pool(self.pid, "sam", who=self.owner, t=T0)
        token = fixtures.make_token("sam", "user", ("read", "project"))
        headers = {"Cookie": f"{users.COOKIE}={session}"}
        for auth, extra, expected in ((token, {}, 403), (None, headers, 200)):
            code, _, raw = fixtures.memory_request("/overview.json", auth, headers=extra)
            self.assertEqual(code, 200)
            pool = next(x for x in json.loads(raw)["colab_pools"] if x["pool_id"] == self.pid)
            self.check_action(pool, "leave", expected)
            code, _, _ = fixtures.memory_request(self.url + "/members/leave", auth, headers=extra, body={})
            self.assertEqual(code, expected)
        self.assertFalse(cp.is_member(self.pid, "sam"))

    def test_release_states_and_result_hold(self):
        for status, extra, expected in (
            ("busy", {}, 409), ("resetting", {}, 409), ("draining_release", {"guard_state": "rescuing"}, 409),
            ("warm_idle", {"origin_op_id": None}, 404), ("warm_idle", {"disk_block": "low"}, 200),
            ("warm_idle", {"result_state": "pending"}, 200),
        ):
            with self.subTest(status=status, extra=extra):
                payload = self.card(status, **extra)
                card = self.view("admin")["warm_cards"][0]
                self.check_action(card, "release", expected)
                self.assertTrue(card["actions"]["release"]["confirm"])
                result = self.request("admin", self.url + "/cards/release", payload, expected)
                if expected == 200:
                    self.assertEqual(result["result_held"], card["actions"]["release"]["result_risk"])

    def test_control_and_attention(self):
        for status, op, expected in (("waiting", "pause", 200), ("waiting", "cancel", 200),
                                     ("paused", "resume", 200), ("tripped", "resume", 200),
                                     ("needs_reconcile", "cancel", 409), ("submitting", "pause", 409),
                                     ("done", "cancel", 409), ("failed", "resume", 409)):
            with self.subTest(status=status, op=op):
                self.update(tasks=[dict(id="g1", status=status, created_at=T0, updated_at=T0)])
                host = self.view("owner")
                group = "history" if status in ("done", "failed") else "tasks"
                task = host["grab"][group][0]
                self.check_action(task, op, expected)
                self.assertEqual(task["terminal"], group == "history")
                if group == "tasks":
                    self.assertEqual(task["actions"], self.overview("owner")["grab_progress"]["tasks"][0]["actions"])
                if status == "tripped":
                    self.assertEqual(task["attention"], dict(required=True, reason=status))
                self.request("owner", self.url + "/grab/" + op, {"id": "g1"}, expected)

    def test_quiet_reconcile_and_manual_retry(self):
        task = dict(id="g1", status="needs_reconcile", attempt=dict(op_id="new-1", reconcile_at=T0))
        self.update(tasks=[task])
        row = self.view("owner")["grab"]["tasks"][0]
        self.assertEqual(row["attention"], dict(required=False, reason=None))
        self.check_action(row, "reconcile", 200)
        self.request("owner", self.url + "/grab/reconcile", {"id": "g1"})
        self.update(tasks=[dict(id="g2", status="waiting")])
        row = self.view("owner")["grab"]["tasks"][0]
        self.check_action(row, "try_now", 200)
        self.request("owner", self.url + "/grab/try_now", {"id": "g2"})

    def test_try_preview_does_not_withdraw_live_submission(self):
        task = dict(id="g1", status="submitting", targets=[dict(accel="T4", high_mem=False)],
                    attempt=dict(op_id="new-1"))
        self.update(tasks=[task])
        row = self.view("owner")["grab"]["tasks"][0]
        self.check_action(row, "try_now", 200)
        with store.colab_read_conn() as conn:
            raw = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (self.pid,)).fetchone()[0]
            saved = json.loads(raw)["grab"]
        self.assertEqual(saved["tasks"], [task])
        self.assertNotIn("new-1", saved.get("pending_cancels", []))
        self.request("owner", self.url + "/grab/try_now", {"id": "g1"})

    def test_lease_and_sent_submission(self):
        task = dict(id="g1", status="paused", attempt=dict(submit_sent=True, op_id="new-1"))
        self.update(tasks=[task, dict(id="g2", status="waiting")], lease_frozen=True)
        host = self.view("owner")
        one, two = host["grab"]["tasks"]
        for op in ("resume", "cancel"):
            self.check_action(one, op, 409)
            self.request("owner", self.url + "/grab/" + op, {"id": "g1"}, 409)
        self.check_action(two, "try_now", 409)
        self.request("owner", self.url + "/grab/try_now", {"id": "g2"}, 409)
        self.check_action(host, "unfreeze", 200)
        self.request("owner", self.url + "/grab/settings", {"unfreeze": True})
        with patch.object(lease, "primary", return_value=False):
            self.check_action(self.view("owner"), "edit_config", 409)
            self.request("owner", self.url + "/config", {"idle_release_s": 30}, 409)

    def test_manual_sessions_heartbeat_and_pending_stop(self):
        sessions = [dict(name="demo-cli", endpoint="ep-cli", accel="T4")]
        cp.handle_provider_heartbeat(self.pid, dict(_sample(T0+1), sessions=sessions, sessions_ok=True,
                                                   reconciled=True), provider_id="p1", t=T0+1)
        payload = dict(session_name="demo-cli", endpoint="ep-cli")
        for role in self.tokens:
            item = self.view(role)["manual_sessions"][0]
            for op in ("adopt", "stop"):
                self.check_action(item, op, 200 if role == "owner" else 403)
                if role != "owner":
                    self.request(role, self.url + ("/adopt" if op == "adopt" else "/manual/stop"), payload, 403)
        self.request("owner", self.url + "/manual/stop", payload)
        pending = self.overview("owner")["manual_sessions"][0]
        self.assertTrue(pending["stop_pending"])
        self.check_action(pending, "adopt", 409)
        self.check_action(pending, "stop", 409)
        self.request("owner", self.url + "/adopt", payload, 409)
        self.assertTrue(self.request("owner", self.url + "/manual/stop", payload)["idempotent_replay"])

    def test_manual_reconcile_and_adoption(self):
        payload = dict(session_name="demo-cli", endpoint="ep-cli")
        sessions = [dict(name="demo-cli", endpoint="ep-cli", accel="T4")]
        cp.handle_provider_heartbeat(self.pid, dict(_sample(T0+1), sessions=sessions, sessions_ok=True,
                                                   reconciled=True), provider_id="p1", t=T0+1)
        self.update(tasks=[dict(id="g1", status="needs_reconcile", attempt=dict(session_name="demo-cli", op_id="new-1"))])
        self.check_action(self.view("owner")["manual_sessions"][0], "adopt", 409)
        self.request("owner", self.url + "/adopt", payload, 409)
        self.update(tasks=[])
        self.check_action(self.view("owner")["manual_sessions"][0], "adopt", 200)
        self.request("owner", self.url + "/adopt", payload)

    def test_control_scope_and_cooldown(self):
        self.update(tasks=[dict(id="g1", status="waiting")], rate_limit_until=T0+90)
        for role in self.tokens:
            task = self.view(role)["grab"]["tasks"][0]
            code = 409 if role == "owner" else 403
            self.check_action(task, "try_now", code)
            self.request(role, self.url + "/grab/try_now", {"id": "g1"}, code)
            self.check_action(task, "pause", 200 if role == "owner" else 403)
            if role != "owner":
                self.request(role, self.url + "/grab/pause", {"id": "g1"}, 403)
        self.assertIn("限流", self.view("owner")["grab"]["tasks"][0]["actions"]["try_now"]["reason"])

    def test_queue_projection_and_removal(self):
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "train|echo demo", self.owner)
        for role in ("observer", "member", "admin", "readonly", "owner"):
            job = self.view(role, "/queue")["items"][0]
            expected = 200 if role == "owner" else 403
            self.check_action(job, "remove", expected)
            self.check_action(job, "move", expected)
            self.assertEqual(job["actions"], self.overview(role)["waiting"][0]["actions"])
            payload = dict(project="proj-a", host=self.pid, jobs="jobs.txt", job="train")
            self.request(role, "/api/queue/rm", payload, expected)


class ColabSlotActionsTest(_SlotFixture, MediumTest):
    def test_running_and_shared_slots(self):
        self.enterContext(util.freeze_clock(self.now))
        token = fixtures.make_token("alice", "user", ("read", "project"))
        path = f"/api/colab/pools/{self.pid}/host"
        def read():
            code, _, raw = fixtures.memory_request(path, token)
            self.assertEqual(code, 200)
            return json.loads(raw)["warm_cards"][0]
        card = read()
        self.assertTrue(card["actions"]["stop"]["allowed"])
        self.assertTrue(card["actions"]["stop_release"]["allowed"])
        self.append_slot()
        card = read()
        self.assertNotIn("stop_release", card["actions"])
        slots = {s.get("attempt_id"): s for s in card["slots"]}
        self.assertTrue(slots[self.aid]["actions"]["stop"]["allowed"])
        self.assertFalse(slots[None]["actions"]["stop"]["allowed"])
        body = dict(project="proj-a", host=f"{self.pid}:jobs.txt", job="a", attempt_id=self.aid, release=True)
        code, _, raw = fixtures.memory_request("/api/queue/kill", token, body=body)
        self.assertEqual(code, 409, json.loads(raw).get("error"))
