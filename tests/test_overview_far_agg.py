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
        self.assertEqual(meta["occ_meta"]["node-b"], dict(plan_state="incomplete", far_agg=True))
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


class FarContinuityTest(SmallTest):
    def setUp(self):
        fixtures.isolated(self)
        self.entries = [entry("node-a", 1, [], fc=False), entry("node-b", 2, [("first", 120)])]
        for host in self.entries:
            host["status"]["shared_lists"][0]["ctl"] = "stable"
        leader = self.entries[1]
        leader["status"]["plan"]["t"] = T - 15
        publish(leader, aggregate([["proj", "", 2, 2]], {"proj": T + 800}))
        st = leader["status"]
        st["plan"]["aggregate"]["projects"]["proj"]["total"] = len(st["todo"][0]["jobs"])
        self.old = deepcopy(self.timeline(self.entries, T, {}))
        st["plan"]["t"] = T + 10
        del st["plan"]["aggregate"]
        st["plan_meta"].update(stale_reason="budget", computed_at=T + 10)
        leader["clock_skew"] = -3

    @staticmethod
    def timeline(entries, now, old):
        hosts = PV.hosts(entries)
        queues = PV.QueueRows({h["id"]: h for h in hosts})
        return dict(generated=now, hosts=hosts, **OV._timeline(hosts, [], now, old, queues))

    @staticmethod
    def view(snap, hosts):
        out = {}
        U._inline_occ(out, snap, {"proj"}, hosts, T - 60, False, pools={}, detail=set())
        return out

    def test_shared_tail_keeps_buckets_but_requires_covered_pending_jobs(self):
        from labmon.worker.queue import control
        names = ["first", "second", "extra"]
        stamp = control(["header", *names])
        for host in self.old["hosts"]:
            host["status"]["shared_lists"][0]["ctl"] = stamp
        for jobs, appended, covered in ((names, False, True), (names, True, True), (names[1:], True, True),
                                        (names + ["new"], True, False), (names[1:] + ["new"], True, False)):
            with self.subTest(jobs=jobs, appended=appended):
                entries = deepcopy(self.entries)
                for host in entries:
                    st = host["status"]
                    st["shared_lists"][0]["ctl"] = control(["header", *names, "new"]) if appended else stamp
                    st["todo"][0]["jobs"] = jobs
                prior = self.old
                for dt in (30, 60):
                    snap = self.timeline(entries, T + dt, prior)
                    project = dict(id="proj", lanes=[dict(unfinished=len(jobs))], all_done_ts=None)
                    snap["projects"] = [project]
                    out = dict(projects=[project])
                    U._inline_occ(out, snap, {"proj"}, {"node-a", "node-b"}, T - 60, False, pools={}, detail=set())
                    row, = [r for r in out["occ"]["node-b"] if r["st"] == "far"]
                    self.assertEqual(row["t1"], T + 793)
                    self.assertEqual(out["projects"][0]["all_done_ts"], T + 793 if covered else None)
                    self.assertIs(out.get("jobs_done_complete", True), covered)
                    if not covered:
                        self.assertNotEqual(out["jobs_done_ts"], T + 793)
                    prior = snap

    def test_shared_tail_removal_revokes_buckets(self):
        from labmon.worker.queue import control
        for host in self.old["hosts"]:
            host["status"]["shared_lists"][0]["ctl"] = control(["header", "first", "second", "extra"])
        for host in self.entries:
            host["status"]["shared_lists"][0]["ctl"] = control(["header", "first", "second"])
            host["status"]["todo"][0]["jobs"] = ["first", "second"]
        self.assertNotIn("far_fallback", self.timeline(self.entries, T + 30, self.old)["occ_meta"])

    def test_original_clock_scope_expiry_and_pool_isolation(self):
        both = {"node-a", "node-b"}
        snap = self.timeline(self.entries, T + 35, self.old)
        ref = snap["occ_meta"]["far_fallback"]["node-b"]
        self.assertEqual(ref["until"], T - 7 + 120)
        self.assertEqual(ref["source"]["status"]["plan_meta"]["computed_at"], T)
        self.assertIsNone(pool._pool_far_end("pool", {h["id"]: h for h in snap["hosts"]}, T))
        hidden = self.view(snap, {"node-a"})
        self.assertNotIn("far_agg", hidden["occ_meta"]["node-a"])
        self.assertNotEqual(hidden["jobs_done_ts"], T + 793)
        scope = snap["occ_meta"]["scope"]
        live = PV.current_occ(snap, lambda: T + 112, lambda: scope)
        view = self.view(live, both)
        self.assertEqual(view["jobs_done_ts"], T + 793)
        self.assertEqual(view["occ_plan_end"], T + 793)
        row, = [r for r in view["occ"]["node-b"] if r["st"] == "far"]
        self.assertEqual((row["t0"], row["t1"]), (T - 22 + 600, T + 793))
        self.assertEqual(PV.occ_expiry_key(snap, lambda: T + 112), ())
        self.assertTrue(PV.occ_expiry_key(snap, lambda: T + 113))
        for dt, sig in ((112, "revoked"), (113, scope), (114, scope)):
            expired = PV.current_occ(snap, lambda: T + dt, lambda: sig)
            self.assertFalse(expired["occ_meta"]["far_fallback"])
            out = self.view(expired, both)
            self.assertIs(out["jobs_done_complete"], False)
            self.assertNotEqual(out["occ_meta"]["plan_version"], view["occ_meta"]["plan_version"])
            self.assertFalse(any(r["st"] == "far" for r in out["occ"]["node-b"]))
        self.assertIs(live, snap)

    def test_control_resource_and_authority_changes_revoke(self):
        changes = [
            ("list", dict(ctl="retry")), ("list", dict(ctl=None)), ("list", dict(generation=4)),
            ("list", dict(empty=True)), ("list", dict(drain=True)), ("list", dict(par=6)),
            ("meta", dict(planner_host="node-a")), ("meta", dict(component_id="new")),
            ("meta", dict(complete=True, stale_reason=None)), ("meta", dict(stale_reason="conflict")),
            ("meta", dict(stale_reason="stale")), ("meta", dict(stale_reason="job_policy")),
            ("status", dict(job_limit_revision="changed")), ("status", dict(todo=[])),
            ("status", dict(shared_lists=[])), ("status", dict(overrides=[dict(kind="pause", target="proj")])),
            ("status", dict(gate=dict(on=True))), ("status", dict(shared_scope={})),
            ("status", dict(todo=[dict(project="proj", attempt=2, jobs=["first"])])),
            ("status", dict(info=dict(gpus=[]))), ("status", dict(todo=[dict(project="proj", jobs=[])])),
            ("host", dict(pool_id="elsewhere")), ("host", dict(returned=True)), ("host", dict(data_root="/other")),
        ]
        for target, diff in changes:
            with self.subTest(target=target, diff=diff):
                entries = deepcopy(self.entries)
                leader = entries[1]
                st = leader["status"]
                {"list": st["shared_lists"][0], "meta": st["plan_meta"], "host": leader, "status": st}[target].update(diff)
                gap = self.timeline(entries, T + 25, self.old)
                self.assertNotIn("far_fallback", gap["occ_meta"])
        self.assertNotIn("far_fallback", self.timeline(self.entries[1:], T + 25, self.old)["occ_meta"])

    def test_incomplete_source_is_never_reused(self):
        for field, value in (("aggregate_complete", False), ("precision", dict(far_complete=False))):
            old = deepcopy(self.old)
            old["hosts"][1]["status"]["plan_meta"][field] = value
            self.assertNotIn("far_fallback", self.timeline(self.entries, T + 25, old)["occ_meta"])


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

    def test_near_joint_eta_with_other_project_in_far_buckets(self):
        pid = "p-alice"
        eta = NOW + H
        q = dict(project=pid, root="/proj", queue="q", shared="a100", joint="rid-a", generation=3)
        todo = dict(q, ctl="v1", jobs=["active", "near"], claimed=["active"], requirements={})
        job = dict(name="near", host=self.host["id"], gpus=[0], t0=NOW + 60, t1=eta)
        agg = aggregate([["p-bob", "a100", 3, 1]], {pid: eta, "p-bob": NOW + 4 * H}, H)
        agg["joint"] = {"rid-a": [3, PV.protocol.digest(["near"]), "v1"]}
        agg["projects"][pid].update(joint_counts={"rid-a": 1})
        st = self.host["status"]
        st["plan"]["lanes"] = [dict(q, jobs=[job])]
        st["todo"] = [todo]
        publish(self.host, agg, covered=2 * H, skew=0)
        st["plan_meta"]["precision"] = dict(far=True)
        self.snap["projects"][0]["all_done_ts"] = eta
        self.refresh()
        owner, peer, _ = PV.hosts(self.snap["hosts"])
        meta = owner["status"]["plan_meta"]
        self.assertEqual(meta["stale_reason"], "partial")
        self.assertTrue(meta["aggregate_complete"])
        copy = peer["status"]["plan_meta"]
        self.assertEqual(copy["aggregate_strip_reason"], "not_winner")
        self.assertFalse(copy["aggregate_complete"])
        self.assertNotIn("aggregate", peer["status"]["plan"])
        self.assertEqual(owner["status"]["plan"]["lanes"][0]["jobs"], [job])
        view = U.view(self.alice, self.snap)
        self.assertEqual(view["projects"][0]["all_done_ts"], eta)
        self.assertIsNot(view.get("jobs_done_complete"), False)
        todo["jobs"].append("unplaced")
        self.refresh()
        view = U.view(self.alice, self.snap)
        self.assertIsNone(view["projects"][0]["all_done_ts"])
        self.assertIs(view["jobs_done_complete"], False)

    def _mixed_near(self, historical):
        pid = "p-alice"
        q = dict(project=pid, root="/proj", queue="q", shared="domain", joint="rid-a", generation=3)
        todo = dict(q, ctl="v1", jobs=["active", "started"], claimed=["active"], requirements={})
        st, peer = self.host["status"], self.peer["status"]
        st.update(todo=[todo], waiting=[], running=[dict(q, name="active", gpus=[0], t0=NOW - 60, t1=NOW + H)])
        peer.update(t=NOW + 3, running=[dict(q, name="started", gpus=[0], t0=NOW + 1, t1=NOW + H)])
        agg = aggregate([["p-bob", "a100", 3, 1]], {"p-bob": NOW + 4 * H}, H)
        if historical:
            peer["todo"] = [dict(todo, jobs=list(todo["jobs"]))]
            todo["jobs"].append("finished")
        else:
            todo["jobs"].append("near")
            peer["todo"] = [dict(todo, claimed=["active", "started"])]
            job = dict(name="near", host=self.host["id"], gpus=[1], t0=NOW + 60, t1=NOW + H)
            st["plan"]["lanes"] = [dict(q, jobs=[job])]
            agg["joint"] = {"rid-a": [3, PV.protocol.digest(["near", "started"]), "v1"]}
            agg["projects"][pid] = dict(eta=NOW + H, total=2, joint_counts={"rid-a": 2})
        publish(self.host, agg, covered=2 * H, skew=0)
        self.snap["projects"][0]["all_done_ts"] = NOW + H
        self.refresh()
        selected = PV.hosts(self.snap["hosts"][:2])
        self.assertIn("aggregate", selected[0]["status"]["plan"])
        self.assertEqual(selected[1]["status"]["plan_meta"]["aggregate_strip_reason"], "not_winner")
        plans = list(PV.far_plans(selected))
        allowed = {h["id"] for h in selected}
        self.assertFalse(PV.uncovered_projects(selected, [], allowed))
        meta = {}
        U._far_meta(plans, allowed, {pid}, set(), set(), meta)
        self.assertNotIn(pid, meta.get("missing", ()))
        if not historical:
            self.assertEqual(meta["jobs_done_ts"], NOW + H)

    def test_mixed_near_and_obsolete_todo_by_viewer(self):
        self.snap["hosts"] = [self.host, self.peer]
        for historical in (False, True):
            self.host["status"]["plan"]["lanes"] = []
            self._mixed_near(historical)
            for viewer in (self.alice, self.boss):
                lite, full = (U.view(viewer, self.snap, lite=flag) for flag in (True, False))
                for key in ("jobs_done_ts", "jobs_done_complete", "occ_plan_end", "occ_meta"):
                    self.assertEqual(lite.get(key), full.get(key))
                for view in (lite, full):
                    self.assertIsNot(view.get("jobs_done_complete"), False)
                    if viewer == self.alice:
                        self.assertEqual(view["projects"][0]["all_done_ts"], NOW + H)
                        self.assertEqual(view["jobs_done_ts"], NOW + H)
                    else:
                        self.assertNotIn("p-alice", [p["id"] for p in view["projects"]])
                        self.assertEqual(view["jobs_done_ts"], NOW + 4 * H)
                    for host in (self.host, self.peer):
                        info = view["occ_meta"][host["id"]]
                        self.assertEqual(info["plan_state"], "ready")
                        self.assertIn("pool:a100", info["far_slots"])
        self.snap["projects"][0]["lanes"] = [dict(host="pool:hidden", unfinished=1)]
        for lite in (True, False):
            view = U.view(self.alice, self.snap, lite=lite)
            self.assertIsNone(view["projects"][0]["all_done_ts"])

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
            self.assertEqual(lite["occ_meta"][hid], dict(
                plan_t=NOW, plan_state="incomplete", far_agg=True, near_end=NOW + 2 * H,
                far_slots=["pool:a100"], far_join=NOW + 2 * H))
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

    def test_join_uses_all_visible_cards_even_outside_window(self):
        rows = self.snap["occ"]["srv-b"]
        for i, (start, end) in enumerate(((1, 4), (13, 18), (17, 23))):
            rows.append(dict(st="plan", p="p-alice", n=f"near-{i}", t0=NOW + start * H, t1=NOW + end * H, g=[i]))
        rows.append(dict(st="run", p="p-alice", n="long", t0=NOW - H, t1=NOW + 21 * H, g=[3]))
        before = deepcopy(self.snap)
        for who in (self.alice, self.boss):
            lite = U.view(who, self.snap, lite=True)
            self.assertEqual([r["n"] for r in lite["occ"]["srv-b"]], ["near-0", "long"])
            m = lite["occ_meta"]["srv-b"]
            self.assertEqual(m["far_join"], NOW + 23 * H)
            self.assertIs(type(m["far_join"]), int)
            self.assertEqual(m["far_slots"], ["pool:a100"])
            for view in (U.view(who, self.snap), U.view_occ(who, self.snap),
                         U.view_occ(who, self.snap, plan_only=True, plan_from=NOW + 40 * H)):
                self.assertEqual(view["occ_meta"], lite["occ_meta"])
        self.assertEqual(self.snap, before)

    def test_anonymous_run_join_does_not_reveal_raw_eta(self):
        eta = NOW + 5 * H + .25
        job = dict(project="p-bob", name="hidden", gpus=[0], t0=NOW - H, prog=dict(eta_ts=eta))
        self.peer["status"]["running"] = [job]
        self.snap["occ"]["srv-b"] = [dict(st="run", p="p-bob", n="hidden", g=[0], t0=NOW - H, t1=NOW + 99 * H)]
        before = deepcopy(self.snap)
        full = U.view_occ(self.alice, self.snap)
        self.assertEqual(full["occ"]["srv-b"][0]["t1"], eta)
        for view in (full, U.view(self.alice, self.snap, lite=True), U.view_occ(self.alice, self.snap, plan_only=True)):
            self.assertEqual(view["occ_meta"]["srv-b"]["far_join"], NOW + 5 * H + 1)
        self.assertEqual(self.snap, before)

    def test_direct_only_and_revoked_pool_on_visible_host(self):
        self.snap["pool"]["pools"][0].update(id="hidden", host_id="pool:hidden")
        self.snap["occ"]["srv-b"] = [
            dict(st="plan", t0=NOW, t1=NOW + H, p="p-alice", n="near", g=[0]),
            dict(st="far", t0=NOW + 20 * H, t1=NOW + 26 * H, p=None, n="", g=[], count=2, scope="component"),
        ]
        for view in (U.view(self.alice, self.snap, lite=True), U.view_occ(self.alice, self.snap, plan_only=True)):
            self.assertNotIn("pool:hidden", view["occ"])
            meta = view["occ_meta"]
            self.assertNotIn("far_slots", meta["srv-b"])
            self.assertNotIn("far_slots", meta["srv-a"])
            self.assertTrue(meta["srv-b"]["far_agg"])
            self.assertEqual(meta["srv-b"]["far_join"], NOW + 2 * H)

    def test_inactive_member_is_not_a_target(self):
        member = self.snap["pool"]["pools"][0]["hosts"][1]
        for target, overrides in (
            (self.peer, [dict(worker_up=False), dict(returned=True), dict(stale=True), dict(stopped=True),
                         dict(error="offline"), dict(status_error="lost"), dict(lan_off=True), dict(maintenance=dict(state="draining"))]),
            (member, [dict(drain=True), dict(online=False), dict(disk_gate=True), dict(returned=True)]),
            (self.peer["status"], [dict(disk_gate=dict(on=True)), dict(overrides=[dict(kind="drain")]),
                                   dict(shared_scope={"a100": ["unrelated"]})]),
        ):
            for change in overrides:
                with self.subTest(change=change):
                    old = target.copy()
                    target.update(change)
                    meta = U.view_occ(self.alice, self.snap)["occ_meta"]
                    target.clear()
                    target.update(old)
                    self.assertNotIn("far_slots", meta.get("srv-b", {}))
                    self.assertEqual(meta["srv-a"]["far_slots"], ["pool:a100"])
        self.peer["maintenance"] = dict(state="scheduled")
        self.peer["status"]["shared_scope"] = {"a100": ["p-bob"]}
        self.assertEqual(U.view_occ(self.alice, self.snap)["occ_meta"]["srv-b"]["far_slots"], ["pool:a100"])

    def test_only_current_authorized_members_and_valid_buckets(self):
        cfg = U._visible_pools(self.alice)
        group = self.snap["pool"]["pools"][0]
        self.snap["pool"]["pools"].append(dict(group, id="hidden", host_id="pool:hidden"))

        def summaries():
            meta = {}
            U._overview_occ(self.snap, set(), {"srv-a", "srv-b"}, None, pools=cfg, meta=meta)
            return meta["occ_meta"]

        cfg["a100"]["hosts"] = ["srv-a"]
        self.assertNotIn("far_slots", summaries()["srv-b"])
        cfg["a100"]["hosts"] = ["srv-a", "srv-b"]
        cfg["a100"]["active_hosts"] = ["srv-b"]
        self.assertNotIn("far_slots", summaries()["srv-a"])
        cfg["a100"]["active_hosts"] = ["srv-a", "srv-b"]
        group["hosts"] = group["hosts"][:1]
        self.assertNotIn("far_slots", summaries()["srv-b"])
        self.assertEqual(summaries()["srv-a"]["far_slots"], ["pool:a100"])
        rows = self.snap["occ"]["pool:a100"]
        rows[:] = [dict(rows[0], count=0), dict(rows[0], t1=NOW)]
        self.assertNotIn("far_slots", summaries()["srv-a"])

    def test_direct_and_multiple_sources_preserve_original_counts(self):
        cfg = U._visible_pools(self.alice)
        cfg["extra"] = dict(cfg["a100"], id="extra", host_id="pool:extra")
        group = self.snap["pool"]["pools"][0]
        self.snap["pool"]["pools"].insert(0, dict(group, id="extra", host_id="pool:extra"))
        self.host["status"].update(shared_pools=["a100", "extra"], shared_scope={"a100": None, "extra": []})
        row = self.snap["occ"]["pool:a100"][0]
        self.snap["occ"]["pool:extra"] = [dict(row, p=None, count=6)]
        self.snap["occ"]["srv-a"] = [dict(row, pool_plan=False, count=2),
                                     dict(st="run", p="p-alice", n="late", g=[0], t0=NOW, t1=NOW + 19 * H)]
        meta = {}
        before = deepcopy(self.snap)
        occ = U._overview_occ(self.snap, {"p-alice"}, {"srv-a"}, None, pools=cfg, meta=meta)
        m = meta["occ_meta"]["srv-a"]
        self.assertEqual(m["far_slots"], ["pool:a100", "pool:extra"])
        self.assertEqual(m["far_join"], NOW + 19 * H)
        self.assertEqual([r["count"] for r in occ["srv-a"] if r["st"] == "far"], [2])
        self.assertEqual(sum(r["count"] for rows in occ.values() for r in rows if r["st"] == "far"), 20)
        self.assertEqual(self.snap, before)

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
            self.assertNotIn("srv-a", view["occ_meta"])
            self.assertEqual(view["occ_meta"]["srv-b"]["far_slots"], ["pool:a100"])
            self.assertEqual(view["plan_end"], NOW + 27 * H)

    def test_revoked_lane_drops_snapshot_eta(self):
        p = self.snap["projects"][0]
        p.update(lanes=[dict(host="pool:hidden")], all_done_ts=NOW + 100 * H)
        view = U.view(self.alice, self.snap)
        self.assertIsNone(view["projects"][0]["all_done_ts"])
        self.assertEqual(view["jobs_done_ts"], NOW + 17 * H)
        self.assertEqual(p["all_done_ts"], NOW + 100 * H)

    def test_hidden_work_cannot_restore_mixed_far_end(self):
        p = self.snap["projects"][0]
        p["lanes"] = [dict(host="pool:a100", unfinished=2), dict(host="pool:hidden", unfinished=1)]
        p["all_done_ts"] = eta = NOW + 17 * H
        for view in (U.view(self.alice, self.snap), U.view_occ(self.alice, self.snap, plan_only=True)):
            self.assertNotEqual(view.get("jobs_done_ts"), eta)
            self.assertFalse(any(row["st"] == "far" and row["t1"] == eta
                                 for rows in view["occ"].values() for row in rows))
        self.assertEqual(self.snap["projects"][0]["all_done_ts"], eta)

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


class FarPreviewTest(MediumTest):
    def test_lite_and_preview_windows(self):
        from tests.pages import preview

        for who in ("admin", "user"):
            with self.subTest(who=who):
                out = fixtures.isolated(self) / "site"
                preview.build(out, "far_agg", preview.accounts(who, kind="far_agg"))
                lite = json.loads((out / "overview.json").read_text())
                full = json.loads((out / "api/overview/occ_full.json").read_text())
                first = preview._preview_occ(full, dict(plan_only="1", plan_from_h="12", plan_until_h="36"))
                tail = preview._preview_occ(full, dict(plan_only="1", plan_from_h="36"))
                now = lite["generated"]
                self.assertEqual(lite["occ_plan_until"], now + 12 * H)
                self.assertEqual(lite["occ_plan_end"], now + 124 * H)
                self.assertEqual(lite["jobs_done_ts"], lite["occ_plan_end"])
                self.assertTrue(first["plan_more"])
                self.assertFalse(tail["plan_more"])
                meta = lite["occ_meta"]
                for part in (first, tail, full):
                    self.assertEqual(part["occ_meta"], meta)
                    self.assertEqual(part["plan_end"], lite["occ_plan_end"])
                    self.assertEqual(part["colors"], lite["colors"])
                    self.assertEqual(part["person_colors"], full["person_colors"])
                for hid, pid, hours in (("a", "a", 15), ("b", "b", 20), ("c", "b", 12), ("e", "c", 14)):
                    host = meta["srv-" + hid]
                    self.assertEqual(host["far_slots"], ["pool:pool-" + pid])
                    self.assertTrue(host["far_agg"])
                    self.assertEqual(host["far_join"], now + hours * H)
                self.assertNotIn("far_slots", meta.get("srv-d", {}))
                for slot in ("pool:pool-a", "pool:pool-b"):
                    self.assertFalse(lite["occ"][slot])
                    self.assertEqual(first["occ"][slot] + tail["occ"][slot], full["occ"][slot])
                self.assertEqual(tail["occ"]["pool:pool-a"][-1]["t1"], now + 124 * H)
                self.assertTrue(any(r.get("scope") == "component" for r in first["occ"]["srv-e"]))
                if who == "user":
                    self.assertNotIn("proj-b", json.dumps(first))
                    self.assertTrue(any(r.get("person") for r in first["occ"]["pool:pool-b"]))
