"""总览的远景完成量、项目结束时间与时间轴可见范围。"""
import json
from copy import deepcopy

from labmon import collect, overview as OV, plan_view as PV, pool, serve, state, users as U
from tests import fixtures
from tests.sizes import MediumTest, SmallTest
from tests.test_plan_view import T, entry
from tests.test_stream_timeline_waiting import H, NOW, _setup_backlog_cluster
from tests.worker.test_forecast_hybrid import lane, workload
from tools import forecast_bench


def publish(host, agg, *, covered: float = 120, skew: float = 7):
    host["clock_skew"] = skew
    st = host["status"]
    st["plan_meta"].update(complete=False, stale_reason="partial", aggregate_complete=not agg["overflow"],
                           horizon_covered_s=covered)
    st["plan"]["aggregate"] = agg


def aggregate(buckets, ends, step: float = 300) -> dict:
    return dict(schema=1, step_s=step, buckets=buckets, overflow=0,
                projects={p: dict(total=1, overflow=0, eta=t) for p, t in ends.items()})


class FarProjectionTest(SmallTest):
    def setUp(self):
        fixtures.isolated(self)
        self.a = entry("node-a", 1, [])
        self.b: dict = entry("node-b", 2, [])
        self.hosts = [self.a, self.b]

    def test_selected_publisher_boundary_and_refinement(self):
        publish(self.a, aggregate([["old", "", 2, 3]], {"old": T + 800}))
        data = aggregate([["proj", "a100", 0, 2], ["proj", "a100", 1, 3], ["proj", "a100", 2, 0],
                          ["direct", "", 0, 1], ["domain-job", "domain", 0, 4]],
                         {"proj": T + 490, "direct": T + 290, "domain-job": T + 275})
        publish(self.b, data)
        for covered in (120, 210, 300, 410, 490):
            self.b["status"]["plan_meta"]["horizon_covered_s"] = covered
            occ = OV.occupancy(self.hosts, [], T)
            self.assertEqual(occ["node-a"], [])
            base = T - 7
            rows = occ.get("pool:a100", [])
            self.assertEqual([(r["t0"], r["t1"], r["count"]) for r in rows],
                             [(base + max(start, covered), base + end, n)
                              for start, end, n in [(0, 300, 2), (300, 490, 3)] if end > covered])
            for r in rows:
                self.assertEqual(r, dict(st="far", p="proj", g=[], lane=None, n="", pool_plan=True,
                                         t0=r["t0"], t1=r["t1"], count=r["count"]))
            self.assertEqual([r["p"] for r in occ["node-b"]], ["direct", "domain-job"] if covered < 275 else [])
            self.assertTrue(all("pool_plan" not in r for r in occ["node-b"]))

    def test_component_and_missing_horizon(self):
        data = dict(aggregate([[1, 9]], {"proj": T + 450}), scope="component")
        publish(self.b, data)
        st = self.b["status"]
        del st["plan"]["t"]
        del st["plan_meta"]["horizon_covered_s"]
        occ = OV.occupancy(self.hosts, [], T)
        row, = occ["node-b"]
        self.assertEqual((row["t0"], row["t1"]), (T + 293, T + 593))
        self.assertEqual(row["scope"], "component")
        for keep in (True, False):
            item, = U.clean_occ(occ, {"proj"}, keep_others=keep)["node-b"]
            self.assertEqual(item, dict(row, p=None, n="他人占用", other=True, person=None))
        meta = {}
        U._overview_occ(dict(hosts=self.hosts, occ=occ), {"proj"}, {"node-b"}, None, meta=meta)
        self.assertEqual(meta["occ_meta"]["node-b"], dict(plan_state="ready", far_agg=True))
        self.assertEqual(meta["jobs_done_ts"], T + 443)
        self.assertEqual(meta["plan_end"], T + 593)

    def test_real_hybrid_to_project_and_pool(self):
        pub, _ = forecast_bench.solve(workload([lane("proj", 420)]), soft=0)
        agg = pub["plan"]["aggregate"]
        stamp = pub["plan"]["t"]
        self.b["status"]["plan"]["t"] = stamp
        publish(self.b, agg, covered=pub["plan_meta"]["horizon_covered_s"])
        selected = PV.by_host({h["id"]: h for h in self.hosts})
        occ = OV.occupancy(list(selected.values()), [], stamp)
        eta = agg["projects"]["proj"]["eta"] - 7
        self.assertEqual(max(r["t1"] for r in occ["pool:a"]), eta)
        self.assertEqual(sum(r["count"] for r in occ["pool:a"]), sum(b[3] for b in agg["buckets"]))
        key = PV.version(selected["node-b"]["status"])
        snap = dict(lanes=[dict(id="batch", unfinished=420, plan_version=key, eta_ts=None)],
                    jobs=[dict(lane="batch", status="queued") for _ in range(420)])
        collect._recompute_all_done_ts(snap, stamp, PV.project_ends(selected, "proj"))
        self.assertEqual(snap["all_done_ts"], eta)
        self.assertEqual(pool._pool_drain_stats("a", {"hosts": []}, selected, [], stamp), (eta, False))
        self.assertEqual(pool._pool_drain_stats("b", {"hosts": []}, selected, [], stamp), (None, False))

    def test_no_aggregate_invalid_version_skip_and_overflow(self):
        self.assertFalse(any(OV.occupancy(self.hosts, [], T).values()))
        data = aggregate([["proj", "", 0, 2], ["extra", "b", 1, 3]], {"proj": T + 200, "extra": T + 390})
        data["projects"]["extra"]["overflow"] = data["overflow"] = 1
        publish(self.b, data)
        rows = OV.occupancy(self.hosts, [], T, skip="proj")
        self.assertFalse(rows["node-b"])
        self.assertEqual(rows["pool:b"][0]["t1"], T + 593)
        self.assertFalse(OV.occupancy(self.hosts, [], T, project="proj"))
        selected = PV.by_host({h["id"]: h for h in self.hosts})
        self.assertEqual(list(PV.project_ends(selected, "extra").values()), [(1, None)])
        self.assertIsNone(pool._pool_drain_stats("b", {"hosts": []}, selected, [], T)[0])
        self.b["status"]["plan_meta"].update(complete=True, stale_reason="hit")
        self.assertFalse(any(OV.occupancy(self.hosts, [], T).values()))
        self.assertFalse(list(PV.far_plans(self.hosts)))
        self.assertFalse(list(PV.far_plans([dict(selected["node-b"], worker_up=False)])))


def viewer(name, role="user"):
    return U.Ident(name=name, role=role, scopes=frozenset({"read"}), via="token", key="test")


class FarVisibilityTest(MediumTest):
    def setUp(self):
        _, self.snap, self.tokens = _setup_backlog_cluster(self, n_short=4)
        self.alice = viewer("alice")
        self.boss = viewer("boss", "admin")
        self.host, self.peer, private = self.snap["hosts"]
        self.snap["projects"].append(dict(id="bob-next", owner="bob"))
        self.snap["projects"][0]["all_done_ts"] = NOW + 10 * H
        self.host["status"]["plan_meta"] = dict(component_id="comp", planner_host="srv-a", planner_epoch=3,
                                                plan_version="new", computed_at=NOW, input_versions={"srv-a": NOW, "srv-b": NOW})
        buckets = [["p-alice", "a100", 2, 5], ["p-bob", "a100", 3, 3], ["bob-next", "a100", 3, 4],
                   ["no-access", "hidden", 10, 9]]
        ends = {"p-alice": NOW + 17 * H, "p-bob": NOW + 27 * H, "bob-next": NOW + 26 * H,
                "no-access": NOW + 65 * H}
        self.agg = aggregate(buckets, ends, 6 * H)
        self.host["status"]["plan"]["lanes"] = []
        publish(self.host, self.agg, covered=2 * H, skew=0)
        private["status"]["plan_meta"] = dict(component_id="priv", planner_host="priv-boss",
                                              plan_version="solo", computed_at=NOW)
        publish(private, aggregate([["p-boss", "", 12, 1]], {"p-boss": NOW + 77 * H}, 6 * H), skew=0)
        private["status"]["plan"]["lanes"] = []
        self.refresh()

    def refresh(self):
        self.snap["occ"] = OV.occupancy(self.snap["hosts"], [], NOW, now=NOW)

    def test_member_scope_anonymous_merge_and_windows(self):
        before = deepcopy(self.snap)
        lite = U.view(self.alice, self.snap, lite=True)
        self.assertEqual({h["id"] for h in lite["hosts"]}, {"srv-a", "srv-b"})
        self.assertEqual(lite["jobs_done_ts"], NOW + 17 * H)
        self.assertEqual(lite["occ_plan_end"], NOW + 27 * H)
        self.assertEqual(lite["projects"][0]["all_done_ts"], NOW + 10 * H)
        self.assertTrue(lite["occ_plan_more"])
        self.assertFalse(lite["occ"]["pool:a100"])
        for hid in ("srv-a", "srv-b"):
            self.assertEqual(lite["occ_meta"][hid], dict(plan_t=NOW, plan_state="ready", far_agg=True, near_end=NOW + 2 * H))
        first = U.view_occ(self.alice, self.snap, plan_only=True, plan_from=NOW + 12 * H, plan_until=NOW + 18 * H)
        self.assertEqual(first["occ_meta"], lite["occ_meta"])
        self.assertTrue(first["plan_more"])
        self.assertEqual(first["plan_end"], lite["occ_plan_end"])
        own, = first["occ"]["pool:a100"]
        self.assertEqual((own["p"], own["count"], own["t1"]), ("p-alice", 5, NOW + 17 * H))
        tail = U.view_occ(self.alice, self.snap, plan_only=True, plan_from=NOW + 18 * H)
        self.assertFalse(tail["plan_more"])
        self.assertEqual(tail["occ"], {"pool:a100": [dict(st="far", p=None, n="他人占用", lane=None,
                         other=True, person="Bob", pool_plan=True, g=[], count=7, t0=NOW + 18 * H, t1=NOW + 24 * H)]})
        for view in (lite, first, tail, U.view(self.alice, self.snap)):
            self.assertNotRegex(json.dumps(view), "p-bob|bob-next|no-access|priv-boss")
        self.assertEqual(before, self.snap)

    def test_admin_all_visible_jobs_and_private_aggregate(self):
        public: dict = dict(self.snap, hosts=[self.host, self.peer])
        public["occ"] = OV.occupancy(public["hosts"], [], NOW)
        for lite in (True, False):
            view = U.view(self.boss, public, lite=lite)
            self.assertNotIn("p-bob", [p["id"] for p in view["projects"]])
            self.assertEqual(view["jobs_done_ts"], NOW + 27 * H)
            self.assertEqual(view["occ_plan_end"], view["jobs_done_ts"])
            self.assertNotIn("aggregate", view["hosts"][0]["status"]["plan"])
            self.assertNotIn("no-access", json.dumps(view))
        rows = U.view_occ(self.boss, public, plan_only=True)["occ"]["pool:a100"]
        self.assertEqual([(r["p"], r["count"]) for r in rows], [("p-alice", 5), ("p-bob", 3), ("bob-next", 4)])
        self.assertEqual(U.view(self.boss, self.snap)["jobs_done_ts"], NOW + 77 * H)

    def test_excluded_projects_do_not_grant_public_detail(self):
        self.agg["buckets"].extend([[p, "", 0, 2] for p in ("secret-one", "secret-two")])
        self.agg["projects"].update({p: dict(total=2, eta=NOW + 90 * H) for p in ("secret-one", "secret-two")})
        hidden = dict(id="other-private", owner="alice", status=dict(todo=[dict(project=p) for p in ("secret-one", "secret-two")]))
        self.snap["hosts"].append(hidden)
        self.refresh()
        for view in (U.view(self.boss, self.snap), U.view(self.boss, self.snap, lite=True),
                     U.view_occ(self.boss, self.snap, plan_only=True)):
            self.assertNotRegex(json.dumps(view), "secret-one|secret-two")
            r, = view["occ"]["srv-a"]
            self.assertEqual((r["p"], r["person"], r["other"], r["count"]), (None, None, True, 4))
            self.assertEqual(view.get("occ_plan_end", view.get("plan_end")), NOW + 77 * H)
        self.assertIn("aggregate", self.host["status"]["plan"])

    def test_project_history_and_nonmember(self):
        self.host["status"]["running"] = [dict(project="p-alice", name="live", gpus=[0], t0=NOW - 10, t1=NOW + 10)]
        hist = U.view_occ(self.alice, self.snap, project="p-alice")
        self.assertEqual([r["st"] for rows in hist["occ"].values() for r in rows], ["run"])
        self.assertIsNone(hist["plan_end"])
        self.assertFalse(hist["plan_more"])
        view = U.view(viewer("carol"), self.snap, lite=True)
        self.assertFalse(view["occ"])
        self.assertIsNone(view["jobs_done_ts"])
        self.assertNotIn("occ_plan_end", view)
        self.assertNotIn("occ_meta", view)

    def test_project_snapshot_end_and_pool_drain(self):
        selected = PV.by_host({h["id"]: h for h in self.snap["hosts"]})
        proj = serve.Project("p-alice")
        key = PV.version(selected["srv-a"]["status"])
        snap = dict(lanes=[dict(id="batch", host="pool:a100", root="/example", unfinished=1, plan_version=key, eta_ts=None)],
                    jobs=[dict(id="job", lane="batch", status="queued")])
        collect._recompute_all_done_ts(snap, NOW, PV.project_ends(selected, proj.id))
        proj.snapshot = lambda: snap
        self.snap["projects"][0] = serve.Overview([proj]).proj_info()[0]
        view = U.view(self.alice, self.snap, lite=True)
        self.assertEqual(view["projects"][0]["all_done_ts"], snap["all_done_ts"])
        self.assertEqual(view["jobs_done_ts"], snap["all_done_ts"])
        self.assertEqual(pool._pool_drain_stats("a100", {"hosts": ["srv-a"]}, selected,
                                              [dict(id="srv-a", online=True)], NOW), (NOW + 27 * H, False))

    def test_route_cache_rechecks_viewer_window_and_snapshot(self):
        state.save_json(state.overview_snapshot_path(), self.snap)
        route = "/api/overview/occ.json?plan_only=1&plan_from_h=18"
        alice = self.tokens["alice"]
        status, headers, raw = fixtures.memory_request(route, alice)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["occ"]["pool:a100"][0]["count"], 7)
        self.assertEqual(fixtures.memory_request(route, alice, etag=headers["ETag"])[0], 304)
        status, _, raw = fixtures.memory_request(route, self.tokens["boss"])
        self.assertEqual(status, 200)
        self.assertIn(b"p-bob", raw)
        _, _, raw = fixtures.memory_request(route + "&plan_until_h=24", alice)
        self.assertNotIn(b"p-bob", raw)
        _, _, raw = fixtures.memory_request("/overview.json", alice)
        self.assertEqual(json.loads(raw)["jobs_done_ts"], NOW + 17 * H)
        self.agg["projects"]["p-bob"]["eta"] = NOW + 28 * H
        self.agg["projects"]["p-alice"]["eta"] = NOW + 16 * H
        self.host["status"]["plan_meta"]["plan_version"] = "refined"
        self.refresh()
        state.save_json(state.overview_snapshot_path(), self.snap)
        status, _, raw = fixtures.memory_request(route, alice, etag=headers["ETag"])
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["plan_end"], NOW + 28 * H)
        _, _, raw = fixtures.memory_request("/overview.json", alice)
        self.assertEqual(json.loads(raw)["jobs_done_ts"], NOW + 16 * H)
        _, _, raw = fixtures.memory_request("/api/overview/occ.json?project=p-alice", alice)
        self.assertIsNone(json.loads(raw)["plan_end"])

    def test_hidden_publisher_cannot_hide_visible_pool_or_restore_unrelated_eta(self):
        self.agg["buckets"].append(["direct", "", 15, 3])
        self.agg["projects"]["direct"] = dict(total=3, eta=NOW + 95 * H)
        self.refresh()
        acc = U.Access({"p-alice"}, set(), {"srv-b"})
        for days in (7, 30):
            view = U.view_occ(self.alice, self.snap, days=days, acc=acc)
            self.assertIn("pool:a100", view["occ"])
            self.assertNotIn("srv-a", view["occ"])
            self.assertEqual(view["plan_end"], NOW + 27 * H)

    def test_revoked_lane_drops_snapshot_eta(self):
        p = self.snap["projects"][0]
        p.update(lanes=[dict(host="pool:hidden")], all_done_ts=NOW + 100 * H)
        view = U.view(self.alice, self.snap)
        self.assertIsNone(view["projects"][0]["all_done_ts"])
        self.assertEqual(view["jobs_done_ts"], NOW + 17 * H)
        self.assertEqual(p["all_done_ts"], NOW + 100 * H)

    def test_mixed_pool_project_cannot_extend_one_pool(self):
        self.agg["buckets"].extend([["mixed", "a100", 0, 1], ["mixed", "hidden", 11, 2]])
        self.agg["projects"]["mixed"] = dict(total=3, eta=NOW + 71 * H)
        self.refresh()
        selected = PV.by_host({h["id"]: h for h in self.snap["hosts"]})
        self.assertEqual(pool._pool_drain_stats("a100", {"hosts": []}, selected, [], NOW)[0], NOW + 27 * H)
        view = U.view(self.alice, self.snap)
        self.assertEqual(view["occ_plan_end"], NOW + 27 * H)
        self.assertEqual(view["jobs_done_ts"], NOW + 17 * H)

    def test_project_events_do_not_mistake_far_for_cpu(self):
        from labmon import util
        self.agg["buckets"].append(["p-bob", "", 3, 2])
        self.snap["generated"] = util.now()
        self.refresh()
        state.save_json(state.overview_snapshot_path(), self.snap)
        proj = serve.Project("p-alice")
        proj.snapshot = lambda: {"hosts": [{"id": "srv-a"}]}
        for days in (1, 30):
            self.assertEqual(serve.proj_events(proj, days=days)["occ"], {"srv-a": []})
