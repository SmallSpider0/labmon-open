"""同盘公平份额从配置到运行、历史和看板的隔离回归。"""
import json
from pathlib import Path
from unittest.mock import patch

from labmon import config, overview, pool, projects
from labmon.worker import pure, sched
from tests.fixtures import isolated, make_token, usage_row
from tests.sizes import MediumTest, SmallTest
from tests.test_pool import SHARED_HOSTS, make_host_entry, who
from tests.worker.helpers import UnitBase


class FairScopeTest(UnitBase, SmallTest):
    def setUp(self):
        super().setUp()
        self.now = self.hosts.freeze(round(self.hosts.now()))
        self.scope = dict(pools=["a", "b", "c"], hosts={"a": ["t"], "b": ["u"], "c": ["v"]}, revision="v1")
        self.pol = dict(self.m.POLICY, pool="a", pool_hosts=["t"], own={"p": "x", "q": "y", "r": "z"},
                        fair_scope=self.scope, fair_exempt_projects=["r"], fair_legacy_projects=["p", "q"])

    def test_hist_by_source_one_pass_and_owner(self):
        t = self.now
        row = usage_row("unit", "p", t - 3600, t, cards=1, pool="b", fair_charge=True, fair_owner="x")
        rows = [dict(row, pool=p) for p in "abcd"] + [dict(row, pool=None), dict(row, shared_hist=True),
                dict(row, fair_charge=False), dict(row, fair_owner="old"), dict(row, fair_epoch="1"),
                usage_row("old", "r", t - 3600, t, pool="a", cards=1)]
        self.hosts.usage("u", rows)
        self.w.reload_hist()
        with patch.object(self.w, "hist_since", wraps=self.w.hist_since) as read:
            _, use, cuse = self.w.share_parts(t, self.pol)
            self.assertEqual(read.call_count, 1)
        self.assertEqual(use, cuse)
        self.assertEqual(set(use), {"p", "@old"})
        self.assertAlmostEqual(use["p"], 3 * use["@old"])
        self.assertEqual(pure.person_use(self.pol, cuse)["old"], use["@old"])
        acc = self.w.hacc
        self.w.share_parts(t, dict(self.pol, pw={"x": 3}))
        self.assertIs(self.w.hacc, acc)
        one = dict(self.pol, fair_scope=None)
        self.assertAlmostEqual(self.w.share_parts(t, one)[1]["p"], use["p"] / 3)

    def test_remote_contention_and_handoff(self):
        t = self.now
        def peer(src, project, active, charge=True, **extra):
            run = [project, 1, t, t + 3600, [], 0, t, 0, charge, self.pol["own"][project], src, None, src]
            self.hosts.status(self.scope["hosts"][src][0], share=dict(pool=src, fair_scope=self.scope,
                              run=[run], contended=active, wait=[project]), **extra)
        peer("b", "p", True)
        peer("c", "q", False)
        self.assertEqual(self.w.share_pair(t, self.pol, True), ({"p": 1, "q": 1}, {"p": 1}))
        self.assertEqual(self.w.share_pair(t, self.pol, False)[1], {"p": 1})
        self.assertFalse(self.w.is_contended(t, self.pol, [{"project": "q", "name": "next"}]))
        self.assertEqual(self.w.peer_wait_projs(self.pol), set())
        self.assertEqual(self.w.share_pair(t, dict(self.pol, fair_scope=dict(self.scope, revision="v2"))), ({}, {}))
        peer("c", "r", True, False)
        self.hosts.usage("u", [usage_row("end", "p", t - 10, t, pool="b", cards=1, attempt_id="b", fair_charge=True)])
        self.w.reload_hist()
        self.w.peers(t, every=0)
        runs, use, _ = self.w.share_parts(t, self.pol)
        self.assertEqual(runs, [])
        self.assertAlmostEqual(use["p"] * 3600, 10, places=2)

    def test_slot_recovery_preserves_exemption_and_usage(self):
        self.cards(40000)
        Path(self.m.SLOTS).mkdir(parents=True, exist_ok=True)
        self.hosts.sched("t", dict(pool="a", pool_hosts=["t"], owner={"p": "x"}, fair_exempt_projects=["p"]))
        self.w.policy()
        self.w._contended = True
        self.w.grant(self.req(ngpu=1, vram=40), self.w.info["gpus"])
        self.assertFalse(self.w.running["r"]["use"]["c_on"])
        Path(self.m.SLOTS, "1.req").write_text(json.dumps(dict(pid=1, name="u", project="p")))
        self.hosts.sched("t", dict(pool="a", pool_hosts=["t"], owner={"p": "y"}, fair_exempt_projects=[]))
        w = self.hosts.worker("t")
        w.info = self.w.info
        pol = w.policy()
        with patch.object(self.m, "cmdline", return_value="unit"):
            w.slot_reqs()
        t = self.hosts.advance(12)
        w.update_cspans(t, True)
        w.finish("slot:1")
        w.reload_hist()
        row = w.hist[0]
        self.assertEqual((row["fair_charge"], row["fair_owner"], row["pool"]), (False, "x", "a"))
        self.assertGreater(row["gpu_s"], 0)
        self.assertEqual((row["c_spans"], row["c_gpu_s"]), ([], 0))
        self.assertEqual(w.share_pair(t, pol, True), ({}, {}))

    def test_merge_local_only_and_revision_conflict(self):
        rows = [dict(t=t, share=dict(pool=pid, fair_scope=self.scope, use={"p": 9}, cuse={"p": 6},
                                      local_use={"p": n + 1}, local_cuse={"p": n}))
                for pid, t, n in (("a", 1, 8), ("a", 2, 1), ("b", 2, 2), ("c", 2, 3))]
        merged, ids, _ = pure.merge_pool_shares(rows)
        self.assertEqual(ids, ["a", "b", "c"])
        self.assertEqual((merged["use"], merged["cuse"]), ({"p": 9}, {"p": 6}))
        rows[0]["share"]["fair_scope"] = dict(self.scope, revision="stale")
        self.assertFalse(pure.merge_pool_shares(rows)[0])
        rows.pop(0)
        pending = dict(pool="a", fair_ready="v2", use={}, cuse={})
        self.assertFalse(pure.merge_pool_shares([dict(share=pending)])[0])
        rows[-1]["share"]["fair_scope"] = dict(self.scope, revision="v2")
        self.assertFalse(pure.merge_pool_shares(rows)[0])

    def test_group_forecast_cache_and_external_source(self):
        self.cards(40000)
        t = self.now
        row = ["p", 1, t, t + 3600, [], 0, t, 0, True, "x", "b"]
        self.w.peer_st = {h: dict(t=t, share=dict(pool=p, fair_scope=self.scope, contended=True,
                                                   run=[row] if p == "b" else [])) for p, h in zip("bc", "uv")}
        def run(dt, pol):
            self.w.forecast([], [], {}, t + dt, pol)
            return self.w.forecast_diag["reason"]
        self.assertEqual(run(0, self.pol), "cold")
        self.assertEqual(run(1, self.pol), "hit")
        self.assertEqual(run(2, dict(self.pol, fair_exempt_projects=[])), "changed")
        self.w.peer_st["u"]["share"]["contended"] = False
        self.assertEqual(run(3, self.pol), "changed")
        self.assertFalse(self.w.plan_key["missing_joint"])
        self.assertEqual(run(4, dict(self.pol, fair_scope=dict(self.scope, revision="v2"))), "changed")
        self.assertTrue(self.w.plan_key["missing_joint"])

    def test_handshake_and_plan_key(self):
        job = dict(pool="a", fair_charge=True, fair_owner="x", fair_epoch="12")
        fields = "unit 0 date time t a1 t1 a 1".split() + pure.fair_token(job).split()
        self.assertEqual(pure.current_fair(fields), job)
        self.assertFalse(pure.pending_start(fields))
        self.assertTrue(pure.pending_start(fields[:9] + ["pending"]))
        row = ["p", 1, 10, 20, [], 0, 10, 0, True, "x", "a"]
        key = sched.peer_runs_plan_key([row])
        row[8] = False
        self.assertNotEqual(key, sched.peer_runs_plan_key([row], key))


class FairChainTest(UnitBase, MediumTest):
    def setUp(self):
        super().setUp()
        isolated(self, lan="off", primary=True)
        make_token("testadmin")
        make_token("testsecond")
        make_token("testmember", role="user", scopes=("read",))
        for p, account in (("p", "testadmin"), ("q", "testmember"), ("r", "testsecond")):
            projects.put_config(p, f'id = "{p}"\n', owner=account)
        config.hosts_file().write_text(SHARED_HOSTS.format(pools=""))
        for pid, hid in (("pa", "h1"), ("pb", "h2")):
            config.save_pool(pid, hosts=[hid], members=["testmember"], create=True, share_group=" Group_A ",
                             member_weights={"testadmin": 1, "testmember": 1} if pid == "pa" else {})
        self.now = self.hosts.freeze(round(self.hosts.now()))
        self.w = self.hosts.worker("h1")
        self.cards(40000)
        self.host = {h["id"]: h for h in config.all_hosts()}

    def docs(self, old=False):
        sw, pm, cfg, _ = overview._build_sched_ctx([], self.now)
        snap = {"hosts": [dict(id=h, status={"caps": [] if old and h == "h2" else list(self.m.CAPS)}) for h in ("h1", "h2")]}
        _, put = overview._to_worker([], self.now, sw, snap, pool_map=pm, fcfg=cfg)
        for entry in snap["hosts"]:
            stage = put(self.host[entry["id"]])["sched.json"]
            self.assertNotIn("fair_scope", stage)
            entry["status"]["share"] = dict(pool=stage["pool"], fair_ready=stage.get("fair_ready"))
        _, put = overview._to_worker([], self.now, sw, snap, pool_map=pm, fcfg=cfg)
        return [put(self.host[h])["sched.json"] for h in ("h1", "h2")]

    def test_target_permissions_and_used_percentages(self):
        a, b = self.docs()
        hosts = []
        for h, doc in zip(("h1", "h2"), (a, b)):
            entry = make_host_entry(h, gpus=2)
            share = dict(doc, cuse={"p": 3, "q": 2, "r": 5}, local_cuse={"q": 1}, use={}, run=[])
            entry["status"].update(share=share, caps=list(self.m.CAPS))
            hosts.append(entry)
        data = pool.tick(hosts, [], self.now)["pools"]
        pa, pb = [{r["user"]: r for r in p["user_stats"]} for p in data]
        self.assertEqual(data[0]["crank_n"], 2)
        self.assertEqual(pa["testadmin"]["used_pct"], 60)
        self.assertEqual(pa["testmember"]["deserved_pct"], 50)
        self.assertEqual(pa["testmember"]["crank"], 1)
        self.assertEqual(pb["testmember"]["used_pct"], 100)
        self.assertIsNone(pb["testmember"]["crank"])
        self.assertEqual(pb["testmember"]["local_puse"], 1)
        before = a["fair_epoch"]
        config.remove_pool("pa", force=True)
        config.save_pool("pa", hosts=["h1"], members=["testmember"], create=True, share_group="group_a")
        self.assertNotEqual(config.pools()["pa"]["fair_epoch"], before)
        pending = pool.summary({"pools": data}, who("testadmin", "admin"))["pools"][0]
        self.assertEqual(pending["share_state"], "pending")
        self.assertFalse(pending["crank_n"])

    def test_from_config_to_board(self):
        self.assertTrue(all("fair_scope" not in d for d in self.docs(old=True)))
        a, b = self.docs()
        self.assertEqual(a["fair_exempt_projects"], ["r"])
        self.assertEqual(b["fair_exempt_projects"], ["p", "r"])
        self.assertEqual(a["fair_scope"], b["fair_scope"])
        self.assertEqual(a["fair_scope"]["pools"], ["pa", "pb"])
        self.hosts.sched("h1", a)
        pol = self.w.policy()
        self.assertEqual(pol["pw"], {pol["own"]["p"]: 1})
        Path(self.m.SLOTS).mkdir(parents=True, exist_ok=True)
        self.w._contended = True
        self.w.grant(self.req(ngpu=1, vram=40), self.w.info["gpus"])
        t = self.hosts.advance(60)
        self.w.update_cspans(t, True)
        use, cuse = self.w.share_pair(t, pol, True)
        self.w.write_status([], [], {}, pol, use, t, cuse, True)
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertTrue(st["running"][0]["fair_charge"])
        self.assertEqual(st["share"]["run"][0][8:11], [True, pol["own"]["p"], "pa"])
        self.hosts.sched("h1", dict(a, fair_exempt_projects=["p", "r"]))
        self.w.policy()
        self.w.finish("r")
        self.w.reload_hist()
        self.assertTrue(self.w.hist[0]["fair_charge"])
        peer = self.hosts.worker("h2")
        self.hosts.sched("h2", b)
        pol_b = peer.policy()
        peer.reload_hist()
        use, cuse = peer.share_pair(t, pol_b)
        self.assertAlmostEqual(cuse["p"] * 3600, 60, delta=0.1)
        peer.write_status([], [], {}, pol_b, use, t, cuse)
        h1, h2 = [make_host_entry(h, gpus=1) for h in ("h1", "h2")]
        h1["status"], h2["status"] = st, json.loads(Path(peer.p.status).read_text())
        self.assertFalse(h2["status"]["share"]["local_cuse"])
        snap = pool.tick([h1, h2], [], t)
        data = pool.summary(snap, who("testadmin", "admin"))["pools"]
        self.assertEqual([p["share_state"] for p in data], ["active", "active"])
        by = {r["user"]: r for r in data[0]["user_stats"]}
        self.assertGreater(by["testadmin"]["local_puse"], 0)
        h2["status"]["share"]["fair_scope"]["revision"] = "other"
        pending = pool.tick([h1, h2], [], t)["pools"]
        self.assertTrue(all(p["share_state"] == "pending" and not p["crank_n"] for p in pending))
        self.assertTrue(all(r.get("puse") is None for p in pending for r in p["user_stats"]))
