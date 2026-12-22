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
