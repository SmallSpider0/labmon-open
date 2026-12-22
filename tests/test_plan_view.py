"""用同一批离线快照核对各页面选版、真运行与混版降级。"""
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import patch

from labmon import collect, overview, plan_view, pool, users, waits
from tests import fixtures
from tests.sizes import SmallTest
from tests.worker.helpers import UnitBase, gpu_info

T = 1800000000
QUEUE = dict(root="/sample", jobs="batch.txt", project="proj", reg_shared="pool")


def entry(host, epoch, placements, *, fc=True, legacy=False, age=0, home="/sample/work"):
    jobs = [dict(name=n, host="node-b", gpus=[0], t0=T + start, t1=T + start + 60, excl="gpu")
            for n, start in placements]
    lane = dict(root=QUEUE["root"], queue=QUEUE["jobs"], project="proj", shared="pool")
    sl = dict(root=QUEUE["root"], jobs=QUEUE["jobs"], project="proj", pool="pool", fc=fc)
    st = dict(host=host, t=T, shared_pools=["pool"], shared_scope={"pool": None}, shared_lists=[sl],
              plan=dict(t=T - age, lanes=[dict(lane, jobs=jobs)]), info=gpu_info(host),
              todo=[dict(lane, jobs=["first", "second", "extra"])], running=[])
    if not legacy:
        st["plan_meta"] = dict(component_id="sample", planner_host=host if fc else None,
                               planner_epoch=epoch, plan_version="version-%d" % epoch,
                               computed_at=T - age, complete=True, input_versions={"node-a": T, "node-b": T})
    return dict(fixtures.host_entry(dict(id=host, worker_home=home), st, now=T, pool_map={}), worker_up=True)


class PlanViewTest(SmallTest):
    def setUp(self):
        self.a = entry("node-a", 1, [("first", 60), ("second", 180), ("extra", 240)])
        self.b = entry("node-b", 2, [("first", 120), ("second", 60)])

    def check_pages(self, entries, selected):
        before = deepcopy(entries)
        by = {e["id"]: e for e in entries}
        projected = plan_view.by_host(by)
        version = plan_view.version(selected["status"])
        self.assertEqual({plan_view.version(e["status"]) for e in projected.values()}, {version})
        expected = {j["name"]: j["t0"] for j in selected["status"]["plan"]["lanes"][0]["jobs"]}
        occ = overview.occupancy(entries, [], T)
        self.assertEqual({r["n"]: r["t0"] for r in occ["node-b"]}, expected)
        meta = {}
        users._overview_occ(dict(occ=occ, hosts=entries), {"proj"}, set(by), 0, meta=meta, detail=set(by))
        self.assertEqual(meta["occ_meta"]["plan_version"], version)
        sv = collect._shared_view(QUEUE, by, T, pool_map={}, all_hosts=[])
        self.assertEqual((sv["plan_version"], {k: j["t0"] for k, j in sv["plans"].items()}), (version, expected))
        items, _ = pool._pool_queue_items("pool", {"hosts": list(by)}, by, [], now=T)
        self.assertEqual({i["name"]: i["start"] for i in items if i["start"]}, expected)
        self.assertEqual({i["plan_version"] for i in items if i["start"]}, {version})
        live, _ = waits._live_worker_todos(entries, {}, {}, {}, set(), t=T)
        deps = {}
        waits._overlay_worker_todo(deps, live, None, {})
        ends = {j["name"]: j["t1"] for j in selected["status"]["plan"]["lanes"][0]["jobs"]}
        self.assertEqual({k[1]: v["eta"] for k, v in deps.items() if v["eta"]}, ends)
        self.assertEqual({v["plan_version"] for v in deps.values()}, {version})
        self.assertEqual(entries, before)

    def test_two_planners_switch_without_splicing(self):
        self.check_pages([self.a, self.b], self.b)
        self.check_pages([self.b, self.a], self.b)
        self.b["status"]["plan_meta"]["complete"] = False
        self.check_pages([self.a, self.b], self.a)
        self.b["status"]["plan_meta"].update(complete=True, computed_at=T - 600)
        self.check_pages([self.a, self.b], self.a)
        self.b["worker_up"] = False
        self.check_pages([self.a, self.b], self.a)

    def test_mixed_and_no_planner(self):
        self.a["status"].pop("plan_meta")
        self.check_pages([self.a, self.b], self.b)
        self.b["status"].pop("plan_meta")
        for e in (self.a, self.b):
            e["status"]["shared_lists"][0]["fc"] = False
        by = plan_view.by_host({e["id"]: e for e in (self.a, self.b)})
        self.assertEqual(by["node-b"]["status"]["plan_meta"]["stale_reason"], "no_fc")
        self.check_pages([self.a, self.b], by["node-b"])

    def test_legacy_backlog_keeps_all_placements_and_rejects_host_overlap(self):
        from tests.pages.snapshots import overview_pool_backlog

        hosts = overview_pool_backlog()["hosts"]
        by = {h["id"]: h for h in hosts}
        st = by["srv-a"]["status"]
        self.assertNotIn("plan_meta", st)
        lanes = st["plan"]["lanes"]
        expected = {j["name"]: (j["host"], j["t0"], j["t1"]) for ln in lanes for j in ln["jobs"]}
        self.assertEqual(len(expected), 263)
        self.assertEqual({n: (v["est_host"], v["t0"], v["t1"]) for _, n, v in pool.timeline_plan("shared", by)},
                         expected)

        # 将一条同时段短任务放回独占机，整版未来排期必须失效。
        vip = lanes[0]["jobs"][0]
        short = next(j for j in lanes[1]["jobs"] if vip["t0"] <= j["t0"] < vip["t1"])
        short["host"] = vip["host"]
        self.assertEqual(plan_view.by_host(by)["srv-a"]["status"]["plan_meta"]["stale_reason"], "conflict")
        self.assertEqual(list(pool.timeline_plan("shared", by)), [])

    def test_stale_input_and_overlapping_exclusive_cards(self):
        self.b["status"]["plan_meta"]["input_versions"]["node-a"] = T - 3600
        self.check_pages([self.a, self.b], self.a)
        self.b["status"]["plan_meta"]["input_versions"]["node-a"] = T
        jobs = self.b["status"]["plan"]["lanes"][0]["jobs"]
        jobs[0]["t0"] -= 1
        hosts = [self.a, self.b]
        selected = plan_view.hosts(hosts)
        for h in selected:
            self.assertEqual(h["status"]["plan_meta"]["stale_reason"], "conflict")
            self.assertFalse(h["status"]["plan"]["lanes"])
        self.assertFalse(overview.occupancy(hosts, [], T)["node-b"])
        for job in jobs:
            job.pop("excl")
        self.check_pages(hosts, self.b)

    def test_running_on_peer_supersedes_future(self):
        st = self.a["status"]
        lane = st["plan"]["lanes"][0]
        running = dict(name="first", gpus=[0], t0=T - 10, t1=T + 30)
        st["running"] = [dict(running, project=lane["project"], root=lane["root"], queue=lane["queue"])]
        lane["jobs"].append(dict(running, run=True))
        hosts = [self.b, self.a]
        occ = overview.occupancy(hosts, [], T - 30)
        self.assertEqual([(j["n"], j["st"]) for j in occ["node-a"]], [("first", "run")])
        self.assertEqual([j["n"] for j in occ["node-b"]], ["second"])
        sv = collect._shared_view(QUEUE, {h["id"]: h for h in hosts}, T, pool_map={}, all_hosts=[])
        self.assertTrue(sv["plans"]["first"]["run"])
        self.assertEqual(sv["plans"]["second"]["t0"], T + 60)

    def test_live_card_without_cached_run_blocks_exclusive_forecast(self):
        st = self.b["status"]
        st["running"] = [dict(name="live", project="local", t0=T - 10, t1=T + 90,
                              gpus=[st["info"]["gpus"][0]["uuid"]])]
        selected = plan_view.hosts([self.a, self.b])
        self.assertEqual(selected[1]["status"]["plan_meta"]["stale_reason"], "conflict")
        self.assertEqual([j["st"] for j in overview.occupancy(selected, [], T)["node-b"]], ["run"])

    def test_visible_version_does_not_include_hidden_components(self):
        self.a = entry("node-a", 3, [], home="/hidden")
        self.a["status"]["plan_meta"].update(component_id="private", plan_version="private-project")
        self.b["status"]["plan_meta"]["plan_version"] = "node-a/private-project"
        snap = dict(occ={"node-b": [], "node-a": []}, hosts=[self.a, self.b])
        def visible():
            meta = {}
            users._overview_occ(snap, set(), {"node-b"}, 0, meta=meta, detail=set())
            return meta["occ_meta"]
        before = visible()
        self.assertRegex(before["plan_version"], "^[0-9a-f]{24}$")
        self.assertNotRegex(json.dumps(before), "node-a|private")
        meta = {}
        users._overview_occ(snap, set(), {"node-a", "node-b"}, 0, meta=meta, detail=set())
        both = meta["occ_meta"]["plan_version"]
        self.assertNotEqual(both, before["plan_version"])
        snap["hosts"].reverse()
        users._overview_occ(snap, set(), {"node-a", "node-b"}, 0, meta=meta, detail=set())
        self.assertEqual(both, meta["occ_meta"]["plan_version"])
        self.a["status"]["plan_meta"]["plan_version"] = "changed"
        self.assertEqual(visible(), before)


class PlanPublicationTest(UnitBase, SmallTest):
    def test_single_cache_and_budget(self):
        w, now = self.w, self.hosts.freeze(T)
        self.cards(40000)
        def publish(t):
            w.forecast([], [], {}, t, self.m.POLICY)
            w.write_status([], [], {}, self.m.POLICY, {}, t)
            return json.loads(Path(w.p.status).read_text())["plan_meta"]
        first = publish(now)
        self.assertEqual(first["input_versions"], {w.host: now})
        self.assertTrue(first["complete"])
        self.assertEqual(first["horizon_end"], now + self.m.FORECAST_S)
        hit = publish(now + 1)
        self.assertEqual((hit["plan_version"], hit["stale_reason"]), (first["plan_version"], "hit"))
        with patch.object(self.m.common, "FORECAST_BUDGET_S", 0):
            old = publish(now + 200)
        self.assertEqual((old["plan_version"], old["stale_reason"], old["complete"]), (first["plan_version"], "budget", False))
        self.assertGreater(publish(now + 201)["planner_epoch"], first["planner_epoch"])

    def test_joint_peer_private_rows(self):
        w, now = self.w, self.hosts.freeze(T)
        peer = self.hosts.worker("node-b")
        pol = dict(self.m.POLICY, pool="pool", claim=[dict(pool="pool", projects=None)])
        w.info, peer.info = gpu_info(w.host, free_mb=0), gpu_info(peer.host, total_mb=40000)
        q, = self.hosts.queues({"batch": ["first|true # vram=30 est_min=10"]}, "proj")
        q["shared"] = "pool"
        Path(q["state"]).mkdir(parents=True, exist_ok=True)
        peer.queue_durs([q])
        w.queue_durs([q])
        req = self.m.new_req("slot", "slot", "local", "private", id="1", pid=1, ngpu=1, vram=30, est_min=10, t=now)
        req = peer.prep(req, now, {})
        with patch.object(self.m.pure, "backlog_host", return_value=w.host):
            peer.forecast([q], [req], {}, now, pol)
            peer.write_status([q], [], {}, pol, {}, now)
            pst = json.loads(Path(peer.p.status).read_text())
            w.peer_st = {peer.host: pst}
            w.ovr = [dict(kind="focus", target="proj")]
            w.forecast([q], [], {}, now, pol)
            w.write_status([q], [], {}, pol, {}, now)
        st = json.loads(Path(w.p.status).read_text())
        self.assertEqual(st["plan_meta"]["component_id"], plan_view.protocol.digest(sorted([w.host, peer.host])))
        self.assertGreater(st["plan_meta"]["planner_epoch"], pst["plan_meta"]["planner_epoch"])
        self.assertNotIn("private", json.dumps(st["plan_peers"]))
        states = {w.host: st, peer.host: pst}
        view = plan_view.protocol.project(states)
        private = view[peer.host]["plan"]["lanes"][0]["jobs"][0]
        shared = view[w.host]["plan"]["lanes"][0]["jobs"][0]
        self.assertEqual((shared["host"], private["name"], private["gpus"]), (peer.host, "private", [0]))
        self.assertGreaterEqual(private["t0"], shared["t1"])
        pst["plan_index"][0][1][0] = "changed"
        stale = plan_view.protocol.project(states)[peer.host]
        self.assertFalse(stale["plan"]["lanes"])
        self.assertEqual(stale["plan_meta"]["stale_reason"], "peer_stale")

    def test_dependency_publisher_uses_one_plan_for_local_todo(self):
        w = self.w
        a = entry("node-a", 1, [("extra", 60), ("first", 120)])["status"]
        b = entry("node-b", 2, [("first", 180)])["status"]
        w.peer_st = {"node-a": a, "node-b": b}
        w.todo = a["todo"]
        w.dep_where = {("proj", "extra"): ("node-a", 0, None)}
        w.dep_board_ends = {("proj", "extra"): T + 120}
        self.assertEqual(w.dep_base_ends(), {("proj", "first"): T + 240})
