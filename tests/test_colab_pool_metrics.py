"""共享池在线实例的物理水位与跨项目可见范围。"""
import json

from labmon import colabpool as CP, ephemeral as EP, store as DB, users, util
from tests.fixtures import join_colab_pool
from tests.sizes import MediumTest
from tests.test_colab_pool import _ident, _seed_accounts_and_projects


class ColabPoolMetricsTest(MediumTest):
    def setUp(self):
        _seed_accounts_and_projects(self)
        self.now = util.now()
        self.owner = _ident("alice")
        CP.ensure_pool("alice", t=self.now)
        for member in ("bob", "carol", "boss"):
            join_colab_pool("colab:alice", member, who=self.owner, t=self.now)
        self.card = dict(host_id="colab-hot", instance_id="i-hot", state="busy", project="proj-b",
                         submitted_by="bob", session_name="labmon-pool-alice-1")
        self.grab = {"warm_cards": {self.card["session_name"]: self.card}}
        self.expected = dict(gpus=[dict(used=2048, total=16384, util=0)], cpu_used=1.5, cpu_total=6,
                             mem_used=3.25, mem_total=12)

    def test_overview_keeps_other_project_hidden(self):
        with DB.colab_write_tx("写入合成热卡") as conn:
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id='colab:alice'",
                         (json.dumps({"grab": self.grab}),))
        for name, user, project in (("hot", "bob", "proj-b"), ("manual", "alice", "proj-a")):
            EP.push(dict(host_id="colab-" + name, instance_id="i-" + name, project=project, accel="T4",
                         gpus=[dict(mem_used=2048, mem_total=16384, util=0)], cpu_count=6, cpu_pct=25,
                         mem=dict(used_gb=3.25, limit_gb=12)), who=user, who_role="user", t=self.now)
        projects = [{"id": "proj-a"}, {"id": "proj-b"}]
        hosts, _ = EP.overview_hosts(projects, {}, {}, self.now)
        hot = next(h for h in hosts if h["id"] == "colab-hot")
        info = hot["status"]["info"]
        info.update(cpu_quota=2, cpu_used=0, path="/private/example")
        info["gpus"][0].update(processes=[dict(pid=123, cmd="private")])
        snap = dict(hosts=hosts, projects=projects, generated=self.now)
        for who in (self.owner, _ident("carol"), _ident("boss", "admin")):
            view = users.view(who, snap, lite=True)
            self.assertNotIn("colab-hot", [h["id"] for h in view["hosts"]])
            pool = next(p for p in view["colab_pools"] if p["pool_id"] == "colab:alice")
            self.assertEqual(pool["warm_cards"][0]["metrics"], dict(self.expected, cpu_used=0, cpu_total=2))
            self.assertEqual(pool["manual_online"][0]["metrics"], self.expected)
        self.assertNotIn("colab:alice", [p["pool_id"] for p in users.view(_ident("eve"), snap).get("colab_pools", [])])
        manual = CP.overview_pools_for_user(self.owner, snap={})[0]["manual_online"]
        self.assertEqual(manual[0]["metrics"], self.expected)

    def test_agent_fallback_and_instance_replacement(self):
        info = dict(gpus=self.expected["gpus"], nproc=6, cpu_used=1.5, mem=dict(used=3.25, limit=12))
        gpus, mem, count, pct, _ = EP._agent_worker_status("colab-hot", "proj-b", {}, {"info": info}, {}, 0, self.now)
        rec = dict(instance_id="i-hot", state="online", gpus=gpus, mem=mem, cpu_count=count, cpu_pct=pct)

        def metrics(record, host):
            return CP._pool_warm_cards_preview(None, "colab:alice", self.grab, ep_by_hid={"colab-hot": record},
                                                snap_hosts={"colab-hot": host}, pool_obs={}, spec_rates={})[0]["metrics"]

        stale = dict(instance_id="old", status={"info": info})
        self.assertEqual(metrics(rec, stale), self.expected)
        self.assertEqual(metrics(rec, dict(instance_id="i-hot", status={"info": {}})), self.expected)
        self.assertIsNone(metrics(dict(rec, instance_id="old"), stale))
        self.assertIsNone(metrics(dict(rec, state="down"), {}))
        self.assertIsNone(metrics(dict(instance_id="i-hot"), {}))
        bad = dict(gpus=[dict(used="/private", total=False, util=101)], cpu_used=float("nan"))
        self.assertIsNone(metrics({}, dict(instance_id="i-hot", status={"info": bad})))

    def test_resetting_and_rescuing_projection_visibility(self):
        from labmon.colab_pool.guard import RESCUE_KEYS
        owner_only = (*RESCUE_KEYS, "guard_state", "drive_stage", "guard_version", "result_state", "drive_verified")
        cards = {
            "s-own": dict(host_id="colab-own", instance_id="i-own", session_name="s-own", accel="T4",
                          state="resetting", project="proj-a", jobs_name="j.txt", job_name="job-a",
                          submitted_by="alice", attempt_id="att-a"),
            "s-rst": dict(host_id="colab-rst", instance_id="i-rst", session_name="s-rst", accel="T4",
                          state="resetting", project="proj-b", jobs_name="j.txt", job_name="job-b",
                          submitted_by="bob", attempt_id="att-b"),
            "labmon-pool-alice-rsc": dict(host_id="colab-rsc", instance_id="i-rsc", session_name="labmon-pool-alice-rsc", accel="A100",
                          state="resetting", project="proj-b", jobs_name="j.txt", job_name="job-r",
                          submitted_by="bob", attempt_id="att-r", guard_version=1, guard_state="rescuing",
                          drive_stage="rescuing", result_state="failed", guard_reason="result_unconfirmed",
                          sync_failed=True, rescue_started_at=self.now - 30,
                          rescue_until=self.now + 600, rescue_hard_until=self.now + 900),
            "s-exp": dict(host_id="colab-exp", instance_id="i-exp", session_name="s-exp", accel="L4",
                          state="draining_release", guard_state="rescuing", drive_stage="expired",
                          sync_failed=True, rescue_until=self.now + 600, rescue_hard_until=self.now + 900),
        }
        with DB.colab_write_tx("写入 resetting/rescuing 热卡") as conn:
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id='colab:alice'",
                         (json.dumps({"grab": {"warm_cards": cards}}),))
        snap = dict(hosts=[], projects=[{"id": "proj-a"}, {"id": "proj-b"}], generated=self.now)
        own_pool = next(p for p in users.view(self.owner, snap, lite=True)["colab_pools"] if p["pool_id"] == "colab:alice")
        own_by_id = {w["host_id"]: w for w in own_pool["warm_cards"]}
        self.assertEqual((own_by_id["colab-own"]["state"], own_by_id["colab-own"]["job_name"]), ("resetting", "job-a"))
        self.assertEqual((own_by_id["colab-rst"]["state"], own_by_id["colab-rst"]["job_name"]), ("resetting", None))
        self.assertEqual((own_by_id["colab-rsc"]["guard_state"], own_by_id["colab-rsc"]["rescue_until"]), ("rescuing", self.now + 600))
        self.assertNotIn("rescuing", own_by_id["colab-rst"])

        for who, is_admin in ((_ident("carol"), False), (_ident("boss", "admin"), True)):
            mem_pool = next(p for p in users.view(who, snap, lite=True)["colab_pools"] if p["pool_id"] == "colab:alice")
            self.assertNotIn("supply_alert", mem_pool)
            self.assertEqual(mem_pool["supply_block"], "rescuing")
            mem_by_id = {w["host_id"]: w for w in mem_pool["warm_cards"]}
            self.assertEqual(mem_by_id["colab-own"]["state"], "resetting")
            self.assertEqual(mem_by_id["colab-rst"]["state"], "resetting")
            rsc = mem_by_id["colab-rsc"]
            self.assertEqual((rsc["state"], rsc["rescuing"], rsc["rescue_eta"]), ("resetting", True, self.now + 600))
            if not is_admin:
                self.assertIsNone(mem_by_id["colab-own"]["job_name"])
                self.assertIsNone(mem_by_id["colab-rst"]["job_name"])
                self.assertIsNone(rsc["project"])
                self.assertIsNone(rsc["job_name"])
                self.assertNotIn("attempt_id", rsc)
            for k in owner_only:
                self.assertNotIn(k, rsc)
            exp = mem_by_id["colab-exp"]
            self.assertTrue(exp["delivery_unconfirmed"])
            self.assertNotIn("rescuing", exp)
            self.assertNotIn("rescue_eta", exp)
            for k in owner_only:
                self.assertNotIn(k, exp)

    def test_staggered_slot_rescue_eta_picks_earliest_effective(self):
        from labmon.colab_pool.views import _card_rescue_summary
        card = {
            "state": "busy",
            "slot_states": [
                {"attempt_id": "a1", "guard_state": "rescuing", "rescue_until": self.now - 250, "rescue_hard_until": self.now + 50},
                {"attempt_id": "a2", "guard_state": "rescuing", "rescue_until": self.now + 500, "rescue_hard_until": self.now + 800},
            ],
        }
        self.assertEqual(_card_rescue_summary(card, "busy", self.now), {"rescuing": True, "rescue_eta": self.now + 50})
