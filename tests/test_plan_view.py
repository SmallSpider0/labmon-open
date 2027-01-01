"""用同一批离线快照核对各页面选版、真运行与混版降级。"""
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import patch

from labmon import collect, ephemeral as EP, overview, plan_view, pool, users, waits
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

    def test_project_end_requires_all_lanes_after_filtering(self):
        from labmon.colab_pool.views import _filter_pool_entries
        from tests.worker.test_forecast_hybrid import lane, summary, workload
        joint = dict(lane("p", 2, joint="r", par=1), generation=3, ctl="v1")
        private = dict(lane("p", 3), jobs=["p2"], queue="other")
        st = self.b["status"]
        st["plan_meta"].update(complete=False, stale_reason="partial")
        version = plan_view.version(st)
        entries = {"node-b": dict(self.b, _plan_selected=True)}
        shared = dict(id="public", host="node-b", unfinished=2, plan_version=version)
        hidden = dict(shared, id="other", host="colab:bob", unfinished=1)
        jobs = [dict(id=n, lane="public", status="queued") for n in joint["jobs"]]
        other = dict(id="p2", lane="other", status="queued")
        agg = st["plan"]["aggregate"] = summary(workload([joint, private], cards=1))
        self.assertEqual(agg["projects"]["p"]["total"], 3)
        # 即使私有车道刚从实时待办消失，本版摘要仍包含它。
        for todo in ([joint, private], [joint]):
            st["todo"] = todo
            snap = dict(id="p", lanes=[shared, hidden], jobs=jobs + [other])
            ends = plan_view.project_ends(entries, "p")
            collect._recompute_all_done_ts(snap, T, ends)
            self.assertEqual(snap["all_done_ts"], agg["projects"]["p"]["eta"])
            view = json.loads(json.dumps(snap))
            _filter_pool_entries(set(), snap, view, set())
            self.assertEqual(view["jobs"], jobs)
            collect.recompute_view_derived_state(view, None, T)
            self.assertIsNone(view["all_done_ts"])
            self.assertEqual(len(ends[version]), 2)
        # 纯联合项目同代完工或认领一行，剩余集合仍可证明整项目。
        agg = st["plan"]["aggregate"] = summary(workload([joint], cards=1))
        entries["node-a"] = self._older_member(st, joint)
        for current in (dict(joint, jobs=["p1"]), dict(joint, claimed=["p0"])):
            st["todo"] = [current]
            view = dict(id="p", lanes=[shared], jobs=jobs[1:])
            collect._recompute_all_done_ts(view, T, plan_view.project_ends(entries, "p"))
            self.assertEqual(view["all_done_ts"], agg["projects"]["p"]["eta"])
        del entries["node-a"]
        st["todo"] = [joint, private]
        self.assertEqual(len(plan_view.project_ends(entries, "p")[version]), 2)
        st["todo"] = [joint]
        view = dict(lanes=[shared], jobs=[jobs[0], dict(jobs[1], id="unrelated")])
        collect._recompute_all_done_ts(view, T, plan_view.project_ends(entries, "p"))
        self.assertIsNone(view["all_done_ts"])

    def _older_member(self, st, lane):
        peer = dict(st, t=st["t"] - 1, todo=[lane], plan=dict(t=T, lanes=[]))
        return dict(self.a, status=peer, _plan_selected=True)

    def _joint_entries(self, runs, claims=()):
        from tests.worker.test_forecast_hybrid import lane, summary, workload
        q = dict(lane("proj", 103, joint="rid-a"), generation=3, ctl="a" * 48)
        st = self.b["status"]
        st["plan_meta"].update(complete=False, stale_reason="partial", aggregate_complete=True)
        agg = st["plan"]["aggregate"] = summary(workload([q], cards=1))
        self.assertEqual(agg["projects"]["proj"]["joint_counts"], {"rid-a": 103})
        active = [f"run-{i}" for i in range(runs)]
        identity = {k: q[k] for k in ("project", "joint", "generation", "root", "queue")}
        st["running"] = [dict(identity, name=n) for n in active]
        todo = dict(q, jobs=active + list(claims) + q["jobs"], claimed=list(claims))
        for host in (self.a, self.b):
            host["status"]["todo"] = [dict(todo)]
            host["status"]["plan"]["lanes"] = []
        self.b["status"]["t"] = T - 1
        return {"node-a": self.a, "node-b": self.b}, q, agg

    def test_joint_running_and_claimed_are_counted_once(self):
        for runs, claims in ((12, []), (1, []), (1, [f"claim-{i}" for i in range(11)]), (0, ["claim"])):
            with self.subTest(runs=runs, claims=claims):
                entries, q, agg = self._joint_entries(runs, claims)
                if runs:
                    self.b["status"]["todo"][0]["claimed"] = []
                selected = plan_view.by_host(entries)
                peer = selected["node-a"]["status"]
                self.assertEqual(peer["plan_meta"]["aggregate_strip_reason"], "not_winner")
                self.assertNotIn("aggregate", peer["plan"])
                end, = plan_view.project_ends(selected, "proj").values()
                eta = agg["projects"]["proj"]["eta"]
                self.assertIsNotNone(eta)
                self.assertEqual(collect._confirmed_end(end, q["jobs"]), eta)
                self.assertIsNone(collect._confirmed_end(end, peer["todo"][0]["jobs"]))

    def test_joint_start_after_publication_keeps_both_proofs(self):
        entries, q, agg = self._joint_entries(0)
        run = {k: q[k] for k in ("project", "joint", "generation", "root", "queue")}
        self.b["status"]["running"] = [dict(run, name=q["jobs"][0])]
        end, = plan_view.project_ends(plan_view.by_host(entries), "proj").values()
        for names in (q["jobs"], q["jobs"][1:]):
            self.assertEqual(collect._confirmed_end(end, names), agg["projects"]["proj"]["eta"])

    def test_mixed_runs_use_local_clock_and_domain_identity(self):
        entries, q, agg = self._joint_entries(1)
        current, old = self.a["status"], self.b["status"]
        for st in (current, old):
            st["t"] = T + 20
            st["todo"][0].update(shared="domain", pool=None, claimed=["run-0", q["jobs"][0]])
        self.a["clock_skew"] = 8
        run, = old["running"]
        old["running"] = []
        current["running"] = [dict(run, shared="domain", pool="pool-a", t0=T + 7)]
        old["running"] = [dict(run, name=q["jobs"][0], t0=T + 1, pool="pool-b")]
        end, = plan_view.project_ends(plan_view.by_host(entries), "proj").values()
        for names in (q["jobs"], q["jobs"][1:]):
            self.assertEqual(collect._confirmed_end(end, names), agg["projects"]["proj"]["eta"])
        current["running"][0].update(t0=T + 9, since=T - 10)
        self.assertIsNone(next(iter(plan_view.project_ends(plan_view.by_host(entries), "proj").values()))[1])

    def test_old_member_proves_completion_and_async_claims(self):
        entries, q, agg = self._joint_entries(1, ["held"])
        peer = self.a["status"]
        peer["t"] = T + 3
        todo, = peer["todo"]
        names = q["jobs"]
        for done, claims in ((0, 1), (1, 0), (1, 2)):
            with self.subTest(done=done, claims=claims):
                todo.update(jobs=["run-0", "held"] + names[done:], claimed=["held"] + names[done:done + claims])
                end, = plan_view.project_ends(plan_view.by_host(entries), "proj").values()
                self.assertEqual(collect._confirmed_end(end, names[done + claims:]), agg["projects"]["proj"]["eta"])
                self.assertIsNone(collect._confirmed_end(end, ["new"] + names[done + claims + 1:]))
        todo["claimed"] = []
        self.assertIsNone(next(iter(plan_view.project_ends(plan_view.by_host(entries), "proj").values()))[1])

    def test_old_digest_cannot_hide_new_rows_or_missing_proof(self):
        entries, q, _ = self._joint_entries(1)
        current, old = self.a["status"], self.b["status"]
        current["t"] = T + 5
        todo, = current["todo"]
        run, = old["running"]
        for removed, active in ((0, False), (1, False), (0, True), (1, True)):
            with self.subTest(removed=removed, active=active):
                todo["jobs"] = ["run-0", "new"] + q["jobs"][removed:]
                current["running"] = [dict(run, name="new", t0=T + 1, since=T - 2)] if active else []
                end, = plan_view.project_ends(plan_view.by_host(entries), "proj").values()
                self.assertIsNone(end[1])
        # 新旧行同时运行，移除新行后 W 仍是原摘要的子集。新增行本身也必须有发布前证据。
        todo["jobs"] = ["run-0", "new"] + q["jobs"]
        current["running"].append(dict(run, name=q["jobs"][0], t0=T + 2))
        for ctl in (q["ctl"], q["ctl"] + "b" * 24):
            todo["ctl"] = ctl
            end, = plan_view.project_ends(plan_view.by_host(entries), "proj").values()
            self.assertIsNone(end[1])
        todo["ctl"] = q["ctl"]
        current["running"] = []
        todo["jobs"] = q["jobs"][2:]
        original, = old["todo"]
        for change in (dict(queue="other"), dict(generation=2), dict(joint="other"), dict(ctl="other"),
                       dict(project="other"), dict(jobs=todo["jobs"])):
            old["todo"] = [dict(original, **change)]
            end, = plan_view.project_ends(plan_view.by_host(entries), "proj").values()
            self.assertIsNone(end[1], change)
        old["todo"] = [original]
        old["shared_lists"].append(dict(joint="rid-a", generation=3))
        old["joint_scope"] = {}
        self.assertFalse(any(p.project_eta("proj") for p in plan_view.far_plans(plan_view.by_host(entries).values())))

    def test_current_empty_queue_still_requires_proof(self):
        entries, q, agg = self._joint_entries(1)
        current = self.a["status"]
        current["t"] = T + 3
        current["todo"][0]["claimed"] = q["jobs"]
        end, = plan_view.project_ends(plan_view.by_host(entries), "proj").values()
        self.assertEqual(collect._confirmed_end(end, []), agg["projects"]["proj"]["eta"])
        self.assertIsNone(collect._confirmed_end(end, ["other"]))
        current["todo"][0]["claimed"] = ["new"] + q["jobs"]
        current["todo"][0]["jobs"] = ["new"] + q["jobs"]
        end, = plan_view.project_ends(plan_view.by_host(entries), "proj").values()
        self.assertIsNone(end[1])

    def test_unplaced_only_counts_current_rows_on_visible_members(self):
        entries, _, _ = self._joint_entries(1)
        current = self.a["status"]
        current["todo"][0]["jobs"] = ["run-0"]
        selected = list(plan_view.by_host(entries).values())
        self.assertFalse(plan_view.uncovered_projects(selected, [], set(entries)))
        current["todo"][0]["jobs"].append("new")
        self.assertFalse(plan_view.uncovered_projects(selected, [], {"node-b"}))
        self.assertEqual(plan_view.uncovered_projects(selected, [], set(entries)), {("node-a", "proj")})

    def test_joint_invalid_progress_cannot_prove_coverage(self):
        entries, q, _ = self._joint_entries(1)
        selected = plan_view.by_host(entries)
        peer = selected["node-a"]["status"]
        todo = peer["todo"][0]
        names = todo["jobs"]
        for change in (dict(jobs=names[:-1] + ["new"]), dict(jobs=names + ["new"]),
                       dict(jobs=names[1:-1] + ["new"], ctl=q["ctl"] + "b" * 24),
                       dict(generation=4), dict(ctl="other"), dict(project="other"),
                       dict(frozen=["run-0"], claimed=["run-0"]), dict(verify=["run-0"]),
                       dict(jobs=q["jobs"], frozen=[q["jobs"][0]])):
            with self.subTest(fields=list(change)):
                peer["todo"] = [dict(todo, **change)]
                self.assertEqual(list(plan_view.project_ends(selected, "proj").values()), [(103, None)])
        peer["todo"] = [todo]
        peer["shared_lists"].append(dict(joint="rid-a", generation=3, drain=True))
        self.assertEqual(list(plan_view.project_ends(selected, "proj").values()), [(103, None)])

    def test_joint_running_requires_same_list_and_registration(self):
        entries, q, agg = self._joint_entries(1)
        st = self.b["status"]
        run, = st["running"]
        other = dict(q, joint="rid-b", jobs=["run-0", "other"], claimed=["run-0"])
        agg["joint"]["rid-b"] = [3, plan_view.protocol.digest(["other"]), plan_view.WP.control_stamp(q["ctl"])]
        agg["projects"]["proj"]["joint_counts"]["rid-b"] = 1
        agg["projects"]["proj"]["total"] += 1
        st["todo"].append(other)
        for change in (None, dict(joint="rid-b"), dict(queue="other"), dict(project="other"), dict(generation=2)):
            with self.subTest(change=change):
                st["running"] = [dict(run, **change)] if change else []
                selected = plan_view.by_host(entries)
                self.assertEqual(list(plan_view.project_ends(selected, "proj").values()), [(104, None)])
        st["running"] = [run]
        end, = plan_view.project_ends(plan_view.by_host(entries), "proj").values()
        self.assertEqual(collect._confirmed_end(end, q["jobs"] + ["other"]), agg["projects"]["proj"]["eta"])

    def test_joint_eta_requires_unchanged_list_after_progress(self):
        from tests.worker.test_forecast_hybrid import lane, summary, workload
        ctl = "a" * 48
        joint = dict(lane("p", 2, joint="r", par=1), generation=3, ctl=ctl)
        st = self.b["status"]
        st["plan_meta"].update(complete=False, stale_reason="partial")
        agg = st["plan"]["aggregate"] = summary(workload([joint], cards=1))
        self.assertEqual(agg["projects"]["p"]["total"], 2)
        eta = agg["projects"]["p"]["eta"]
        self.assertIsNotNone(eta)
        version = plan_view.version(st)
        entries = {"node-b": dict(self.b, _plan_selected=True)}
        entries["node-a"] = self._older_member(st, joint)
        for names, suffix, expected in ((["p0", "p1", "p2"], "b" * 24, None),
                                        (["p1", "p2"], "b" * 24, None),
                                        (["p2"], "b" * 24, None),
                                        (["p0", "p1", "p2"], "", None),
                                        (["p1", "p2"], "", None),
                                        (["p1"], "", eta)):
            with self.subTest(names=names, suffix=suffix):
                st["todo"] = [dict(joint, jobs=names, ctl=ctl + suffix)]
                selected = plan_view.by_host(entries)
                self.assertEqual(next(plan_view.far_plans(selected.values())).data, agg)
                ends = plan_view.project_ends(selected, "p")
                if expected is None:
                    self.assertEqual(ends[version], (2, None))
                view = dict(lanes=[dict(id="batch", unfinished=len(names), plan_version=version)],
                            jobs=[dict(id=n, lane="batch", status="queued") for n in names])
                collect._recompute_all_done_ts(view, T, ends)
                self.assertEqual(view["all_done_ts"], expected)
                self.assertEqual(collect._confirmed_end(ends[version], names), expected)

    def test_tail_joint_version_and_waiting_projection(self):
        entries = {"node-a": self.a, "node-b": self.b}
        st, peer = self.b["status"], self.a["status"]
        st["plan_meta"].update(complete=False, stale_reason="partial", aggregate_complete=True,
                               precision=dict(far="bulk", far_complete=True))
        st["plan"]["aggregate"] = dict(schema=1, projects={"tail": dict(total=2, eta=T + 600)},
                                       joint={"reg": [3, plan_view.protocol.digest(["a", "b"])]})
        st["waiting"] = [dict(project="tail", joint="reg", name="a")]
        todo = dict(joint="reg", project="tail", generation=3, requirements={}, jobs=["b", "a"])
        st["todo"].append(todo)
        peer["t"] = T + 1
        peer["todo"].append(dict(todo, generation=2, jobs=["old"]))
        peer["shared_lists"].append(dict(joint="other", generation=9))
        for update, valid in (({}, True), (dict(generation=2, empty=True), True),
                              (dict(generation=3, empty=True), False), (dict(generation=4), False)):
            with self.subTest(update=update):
                peer["shared_lists"][-1] = dict(joint="reg", **update) if update else dict(joint="other", generation=9)
                before = deepcopy(entries)
                view = plan_view.by_host(entries)
                selected = view["node-b"]["status"]
                version = plan_view.version(selected)
                self.assertEqual(version == plan_view.version(st), valid)
                self.assertEqual(plan_view.version(view["node-a"]["status"]), version)
                for host, row in view.items():
                    meta = row["status"]["plan_meta"]
                    reason = "not_winner" if host == "node-a" else None
                    self.assertEqual(meta.get("aggregate_strip_reason"), reason if valid else "joint_generation")
                    self.assertEqual(meta["plan_version"], st["plan_meta"]["plan_version"])
                self.assertEqual(bool(list(plan_view.far_plans(view.values()))), valid)
                self.assertEqual(bool(plan_view.project_ends(view, "tail")), valid)
                self.assertEqual("aggregate" in selected["plan"], valid)
                self.assertEqual(selected["plan_meta"]["aggregate_complete"], valid)
                self.assertEqual(selected["plan_meta"]["precision"]["far_complete"], valid)
                self.assertEqual(selected["plan"]["lanes"], st["plan"]["lanes"])
                self.assertEqual(selected["waiting"][0]["name"], "a")
                self.assertEqual(entries, before)

    def test_joint_control_and_cross_host_progress(self):
        pv = plan_view.protocol
        lane = dict(project="p", joint="r", generation=3, shared="pool", requirements={}, ctl="v1")
        rows = [dict(name=n, host="b", gpus=[0], t0=T + i * 100, t1=T + i * 100 + 80, excl="gpu")
                for i, n in enumerate("abcd", 1)]
        agg = dict(joint={"r": [3, pv.digest(list("abcd")), "v1"]}, projects={"p": dict(total=4)})
        owner = dict(t=T, plan_meta=pv.metadata("a", "a", {"a": T, "b": T}, T, 0, "partial"),
                     plan=dict(t=T, aggregate=agg, lanes=[dict(lane, jobs=rows)]), running=[])
        actual = dict(project="p", joint="r", name="c", gpus=[0], t0=T, t1=T + 50, excl="gpu")

        def project(dt, jobs="bcd", running=(), drain=False, **fields):
            todo = dict(lane, jobs=list(jobs))
            todo.update(fields)
            peer = dict(t=T + dt, todo=[todo], running=list(running), shared_lists=[dict(joint="r", generation=3, drain=drain)])
            return pv.project({"a": owner, "b": peer})["a"]

        for dt in (2, 5, 15, 22):
            for jobs, claimed, runs, expected in (("bcd", [], [], "bcd"), ("abcd", ["a"], [], "bcd"),
                                                   ("bcd", ["b"], [actual], "d"), ("bcde", ["b"], [], "cd")):
                view = project(dt, jobs, runs, claimed=claimed)
                self.assertNotIn("aggregate_strip_reason", view["plan_meta"])
                self.assertEqual(view["plan"]["aggregate"], agg)
                self.assertEqual([j["name"] for j in view["plan"]["lanes"][0]["jobs"]], list(expected))
            for fields in (dict(generation=4), dict(jobs="abc", ctl="v2"), dict(jobs="abce", ctl="v3"),
                           dict(jobs=""), dict(drain=True), dict(jobs="bc", ctl=None)):
                result = project(dt, **fields)
                self.assertNotIn("aggregate", result["plan"])
                self.assertEqual(result["plan_meta"]["aggregate_strip_reason"], "joint_generation")
            conflict = project(dt, running=[dict(actual, name="other", t1=T + 260)])
            self.assertEqual(conflict["plan_meta"]["aggregate_strip_reason"], "conflict")

    def test_joint_pending_matches_input_during_claims(self):
        pv = plan_view.protocol
        lane = dict(project="p", generation=3, joint="reg", requirements={}, jobs=["a", "b"])
        summary = dict(schema=1, projects={"p": dict(total=2, eta=T + 600)}, joint={"reg": [3, pv.digest(["a", "b"])]})
        st = dict(t=T, plan_meta=pv.metadata("h", "h", {"h": T}, T, 0, "partial"),
                  plan=dict(t=T, lanes=[], aggregate=summary), todo=[lane], running=[])

        def check(valid):
            selected = pv.project({"h": st})["h"]
            self.assertEqual("aggregate" in selected["plan"], valid)
            self.assertEqual(plan_view.version(selected) == plan_view.version(st), valid)
            self.assertEqual(selected["plan_meta"].get("aggregate_strip_reason"), None if valid else "joint_generation")

        check(True)
        lane["claimed"] = ["a"]
        check(True)
        lane.update(claimed=["c"], verify=["v"], frozen=["f"], jobs=["running", "f", "c", "v", "a", "b"])
        st["running"] = [dict(project="p", joint="reg", name="running")]
        check(True)
        st["running"].clear()
        lane["jobs"].remove("running")
        check(True)
        lane["jobs"][-1] = "replacement"
        check(False)
        del summary["joint"]
        check(True)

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

    def test_partial_version_keeps_timeline_without_confirming_tail(self):
        st = self.b["status"]
        st["plan_meta"].update(complete=False, stale_reason="partial", horizon_covered_s=120)
        st["plan"]["lanes"][0]["jobs"][0]["partial_end"] = True
        entries = [self.a, self.b]
        rows = overview.occupancy(entries, [], T)["node-b"]
        self.assertEqual({r["n"]: r["t1"] for r in rows}, {"first": T + 180, "second": T + 120})
        live, _ = waits._live_worker_todos(entries, {}, {}, {}, set(), t=T)
        for node in live.values():
            self.assertIsNone(node["plan_ends"]["proj", "first"])
            self.assertEqual(node["plan_ends"]["proj", "second"], T + 120)
            self.assertNotIn(("proj", "extra"), node["plan_ends"])

    def timeline_meta(self):
        hosts = [self.a, self.b]
        snap = dict(occ=overview.occupancy(hosts, [], T), hosts=hosts)
        meta = {}
        users._overview_occ(snap, {"proj"}, set(snap["occ"]), T, meta=meta, detail=set(), plan_only=True,
                            plan_until=T + 1)
        return meta["occ_meta"]

    def test_missing_policy_yields_whole_plan_to_matching_publisher(self):
        self.a["status"]["job_limit_revision"] = "current"
        self.a["status"]["plan_meta"]["job_limits"] = {"node-a": "current"}
        for limits in ({"node-b": None}, {"node-a": "old"}):
            self.b["status"]["plan_meta"]["job_limits"] = limits
            self.check_pages([self.a, self.b], self.a)

    def test_policy_failure_keeps_running_and_pending(self):
        st = self.b["status"]
        st["running"] = [dict(project="local", name="live", t0=T - 60, t1=T + 30, gpus=[0])]
        st["waiting"] = [dict(st["todo"][0], name="first", start=T + 120)]
        version = self.timeline_meta()["plan_version"]
        self.a["status"]["job_limit_revision"] = "current"
        for broken in (False, True):
            if broken:
                self.a["status"]["job_limit_error"] = True
                for h in (self.a, self.b):
                    h["status"]["plan_meta"]["job_limits"] = {"node-a": "current"}
            selected = plan_view.hosts([self.a, self.b])
            meta = self.timeline_meta()
            self.assertNotEqual(meta["plan_version"], version)
            for h in selected:
                view = h["status"]
                self.assertFalse(view["plan_meta"]["complete"])
                self.assertEqual(view["plan_meta"]["stale_reason"], "job_policy")
                self.assertEqual(view["todo"], st["todo"])
                self.assertEqual(meta[h["id"]], dict(plan_t=T, plan_state="invalid", reason="job_policy"))
            self.assertEqual(selected[1]["status"]["waiting"], [dict(st["waiting"][0], start=None)])
            occ = overview.occupancy(selected, [], T)
            self.assertEqual([(j["n"], j["st"]) for rows in occ.values() for j in rows], [("live", "run")])

    def test_planner_clock_and_coverage(self):
        self.a["clock_skew"] = -17
        for skew in (-10, -2, 0, 2, 10):
            self.b["clock_skew"] = skew
            for seconds, complete, state in ((-1, True, "incomplete"), (0, False, "incomplete"),
                                              (120, False, "incomplete"), (120, True, "ready")):
                self.b["status"]["plan_meta"].update(complete=False, stale_reason="partial",
                    horizon_covered_s=seconds, precision=dict(near_complete=complete))
                meta = self.timeline_meta()
                for h in plan_view.hosts([self.a, self.b]):
                    summary = overview.occ_meta(h, [dict(st="run", t0=T - 60, t1=T + 600)])
                    self.assertEqual(summary["plan_t"], T - skew)
                    self.assertEqual(summary["near_end"], T - skew + max(0, seconds))
                    self.assertEqual(summary["plan_state"], state)
                    self.assertEqual(meta[h["id"]]["plan_t"], T - skew)
                    if meta[h["id"]]["plan_state"] == "ready":
                        self.assertGreater(meta[h["id"]]["near_end"], T - skew)

    def test_busy_component_needs_no_future_launch(self):
        for h in (self.a, self.b):
            st = h["status"]
            st["plan"]["lanes"] = []
            st["plan_meta"].update(stale_reason="partial", complete=False, horizon_covered_s=120)
            st["running"] = [dict(name=h["id"], project="proj", t0=T - 60, t1=T + 900, gpus=[0])]
        meta = self.timeline_meta()
        for hid in ("node-a", "node-b"):
            self.assertEqual(meta[hid], dict(plan_t=T, plan_state="ready", near_end=T + 120))

    def test_plan_state_before_window_and_reason_whitelist(self):
        raw = self.b["status"]["plan_meta"]
        meta = self.timeline_meta()
        self.assertEqual(meta["node-a"], dict(plan_t=T, plan_state="empty"))
        self.assertEqual(meta["node-b"], dict(plan_t=T, plan_state="ready"))
        for reason in ("hit", "soft_throttled"):
            raw["stale_reason"] = reason
            current = self.timeline_meta()
            self.assertEqual(current["node-b"], dict(plan_t=T, plan_state="reused", reason=reason))
            self.assertEqual(current["plan_version"], meta["plan_version"])
            self.check_pages([self.a, self.b], self.b)
        self.a["worker_up"] = False
        del raw["input_versions"]["node-a"]
        for reason in ("peer_stale", "budget", "no_fc", "stale", "private-text"):
            raw.update(stale_reason=reason, complete=False)
            summary = self.timeline_meta()["node-b"]
            self.assertEqual(summary["plan_state"], "incomplete")
            self.assertEqual(summary.get("reason"), None if reason == "private-text" else reason)

    def test_plan_state_without_timestamp_and_local_waiting(self):
        st = self.b["status"]
        st["plan"].pop("t")
        st["waiting"] = [dict(name="local", start=T + 30)]
        self.assertEqual(overview.occ_meta(self.b, []), {"plan_state": "ready"})
        st["waiting"][0]["start"] = None
        self.assertEqual(overview.occ_meta(self.b, []), {"plan_state": "empty"})
        st["job_limit_error"] = True
        self.assertEqual(self.timeline_meta()["node-b"], dict(plan_state="invalid", reason="job_policy"))

    def test_conflict_changes_visible_version_without_reviving_old_plan(self):
        version = self.timeline_meta()["plan_version"]
        self.b["status"]["plan"]["lanes"][0]["jobs"][0]["t0"] -= 1
        meta = self.timeline_meta()
        self.assertNotEqual(meta["plan_version"], version)
        for h in plan_view.hosts([self.a, self.b]):
            self.assertEqual(meta[h["id"]], dict(plan_t=T, plan_state="invalid", reason="conflict"))
            self.assertFalse(h["status"]["plan"]["lanes"])
            self.assertEqual(h["status"]["plan_meta"]["plan_version"], "version-2")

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

    def test_rerun_does_not_inherit_release_time(self):
        st = self.b["status"]
        live = dict(project="local", name="again", gpus=[0], t0=T - 10)
        st["running"] = [live]
        cached = dict(name="again", run=True, gpus=[0], t0=T - 100, t1=None, est_t1=T + 90)
        st["plan"]["lanes"].append(dict(project="local", jobs=[cached]))
        hosts = [self.a, self.b]
        rows = overview.occupancy(hosts, [], T, now=T)["node-b"]
        self.assertEqual({r["n"]: r["t1"] for r in rows}, {"again": T + 50, "first": T + 180, "second": T + 120})
        live["t1"] = T + 61
        self.assertEqual(self.timeline_meta()["node-b"]["reason"], "conflict")
        del live["t1"]
        cached["t0"] = live["t0"] + 0.4
        self.assertEqual(self.timeline_meta()["node-b"]["reason"], "conflict")

    def test_peer_clock_and_optional_risks(self):
        protocol = plan_view.protocol
        index = [[dict(project="p", queue="q"), ["first", "second"]]]
        key = protocol.digest(index)
        st = dict(plan_index=index, shared_room=dict(priv_key=key))
        risks = dict(timeout_at=T + 90, timeout_risk=True, timeout_kind="task_wall", truncated=True,
                     natural_t1=T + 200, overrun_at=T + 60, pool_max_job_min=1, overrun_risk=True)
        first = dict(t0=T, t1=T + 100, gpus=[0, 1], excl="gpu", **risks)
        peer = protocol.pack_peer(dict(priv_key=key), {(0, 0): first, (0, 1): dict(t0=T + 100, t1=T + 130, gpus=[])})
        self.assertEqual(len(peer["rows"][1]), 5)
        lane, = protocol._private(st, json.loads(json.dumps(peer)), 30)
        a, b = lane["jobs"]
        self.assertEqual((a["t0"], a["t1"], a["excl"], b["t0"]), (T - 30, T + 70, "gpu", T + 70))
        for k, v in risks.items():
            self.assertEqual(a[k], v - 30 if k in ("timeout_at", "natural_t1", "overrun_at") else v)

    def test_live_without_end_and_default_multicard(self):
        protocol = plan_view.protocol
        for lock, cards, planned in (("host", [], [1]), ("host", ["u"], [1]), ("gpu", ["u"], [0])):
            live = dict(kind="queue", project="p", root="/sample", queue="q", name="r", pid=1,
                        use={}, est={}, attempt=2, t0=T - 30, gpus=cards, excl=lock, est_min=2)
            future = dict(name="next", t0=T + 80, t1=T + 200, gpus=planned, host="b")
            a = dict(t=T, plan=dict(lanes=[dict(project="p", jobs=[future])]))
            b = dict(t=T, info=dict(gpus=[dict(uuid="u", i=0)]), running=[live])
            self.assertEqual(protocol._conflict({"a": a, "b": b}, {}), "live-plan")
            self.assertIsNone(protocol._conflict({"a": a, "b": b}, {"b": 10}))
            live.pop("est_min")
            future["t0"] = T - 10
            self.assertEqual(protocol._conflict({"a": a, "b": b}, {}), "live-plan")
            live["t0"], future["t0"] = T - 180, T
            self.assertEqual(protocol._conflict({"a": a, "b": b}, {}), "live-plan")
        live.update(gpus=["u"], excl=None)
        future.update(gpus=[0, 1])
        self.assertEqual(protocol._conflict({"a": a, "b": b}, {}), "live-plan")
        future["share_gpu"] = True
        self.assertIsNone(protocol._conflict({"a": a, "b": b}, {}))

    def test_start_identity_distinguishes_same_second_runs(self):
        protocol = plan_view.protocol
        for field in ("attempt", "generation", "attempt_id"):
            actual = dict(name="r", project="p", t0=T - 10, gpus=[0], excl="gpu", **{field: 2})
            cached = dict(actual, run=True, t1=T + 90)
            future = dict(name="next", gpus=[0], t0=T + 60, t1=T + 120)
            st = dict(t=T, running=[actual], plan=dict(lanes=[dict(project="p", jobs=[cached, future])]))
            self.assertEqual(protocol._conflict({"a": st}, {}), "run-plan")
            cached[field] = 1
            self.assertIsNone(protocol._conflict({"a": st}, {}))
            ln, = protocol.project({"a": st})["a"]["plan"]["lanes"]
            self.assertEqual(ln["jobs"], [future])

    def test_conflict_sources(self):
        for first, second, expected in (("plan", "plan", "plan-plan"), ("plan", "run", "run-plan"),
                                        ("live", "plan", "live-plan"), ("run", "live", "run-run")):
            jobs, running = [], []
            for i, kind in enumerate((first, second)):
                row = dict(name=str(i), gpus=[0], t0=T + i, t1=T + 2, excl="gpu")
                if kind != "live":
                    jobs.append(dict(row, run=kind == "run"))
                if kind != "plan":
                    running.append(row)
            st = dict(plan=dict(lanes=[dict(jobs=jobs)]), running=running)
            self.assertEqual(plan_view.protocol._conflict({"node": st}, {}), expected)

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
        self.a["status"]["job_limit_error"] = True
        self.assertEqual(visible(), before)


class EphemeralTimelineTest(SmallTest):
    def setUp(self):
        fixtures.isolated(self, primary=True, reset_overview=True)
        self.hid = "colab-sample"
        rec = dict(host_id=self.hid, project="proj", instance_id="sample", state="online",
                   first_seen=T - 60, last_seen=T, phase="running",
                   gpus=[dict(index=0, uuid="gpu-sample", name="sample", mem_total=16, mem_used=4, util=50)],
                   jobs=[dict(id="first", status="running", start_ts=T - 30, gpus=[0])])
        self.enterContext(patch.object(EP, "tick", return_value=[rec]))

    def test_collect_publishes_running(self):
        with patch.object(overview.util, "now", return_value=T):
            snap = overview.collect(use_ssh=False, write_html=False)
        self.assertEqual(overview.snapshot()["occ"], snap["occ"])
        self.assertEqual([(r["st"], r["n"], r["g"]) for r in snap["occ"][self.hid]], [("run", "first", [0])])
        self.assertNotIn(self.hid, snap["occ_meta"]["keys"])

    def test_unregistered_rows_stay_visible_without_queue_keys(self):
        hosts, _ = EP.overview_hosts([], {}, {}, T)
        lane = hosts[0]["status"]["plan"]["lanes"][0]
        lane["jobs"].append(dict(name="next", t0=T + 60, t1=T + 120, gpus=[0]))
        queues = plan_view.QueueRows({})
        history = [("proj", "past", lane["root"], lane["queue"], T - 90, T - 40, "done", [], [0])]
        with patch.object(overview, "_occ_history", return_value=history):
            result = overview._timeline(hosts, [], T, {}, queues)
        placed = dict(est_host=self.hid, gpu_n=1, gpus=[0], root="/sample", queue="batch.txt", t0=T + 120, t1=T + 180)
        with patch.object(pool, "timeline_plan", return_value=[("proj", "shared", placed)]):
            overview._pool_occupancy(result["occ"], hosts, {"pool"}, {}, True, queues)
        self.assertEqual([(r["st"], r["n"]) for r in result["occ"][self.hid]],
                         [("done", "past"), ("run", "first"), ("plan", "next"), ("plan", "shared")])
        self.assertEqual(result["occ_meta"]["keys"], {})
        self.assertEqual(queues.facts, {})


class PlanContinuityTest(SmallTest):
    def setUp(self):
        fixtures.isolated(self)
        a = entry("node-a", 1, [], fc=False)
        b = entry("node-b", 2, [("first", 120), ("second", 240)])
        self.old = json.loads(json.dumps(self.timeline([a, b], T, {})))
        self.entries = [entry(h, 3, []) for h in ("node-a", "node-b")]
        for host in self.entries:
            host["status"]["plan_meta"].update(complete=False, stale_reason="budget")
            host["status"]["plan"]["t"] = 0

    @staticmethod
    def timeline(entries, now, old):
        hosts = plan_view.hosts(entries)
        queues = plan_view.QueueRows({h["id"]: h for h in hosts})
        return dict(hosts=hosts, generated=now, **overview._timeline(hosts, [], now, old, queues))

    def test_unregistered_member_cannot_inherit_peer_plan(self):
        hosts = plan_view.hosts(self.entries)
        queues = plan_view.QueueRows({"node-a": hosts[0]})
        gap = overview._timeline(hosts, [], T + 37, self.old, queues)
        self.assertEqual(gap["occ"]["node-b"], [])
        self.assertNotIn("fallback", gap["occ_meta"])

    def test_short_gap_whole_version_and_expiry(self):
        for reason in ("budget", "no_fc", "peer_stale"):
            for host in self.entries:
                host["status"]["plan_meta"]["stale_reason"] = reason
            gap = self.timeline(self.entries, T + 37, self.old)
            again = self.timeline(self.entries, T + 90, json.loads(json.dumps(gap)))
            self.assertEqual(again["occ"], self.old["occ"])
            self.assertEqual(len(again["occ"]["node-b"]), 2)
            self.assertFalse(any(l["jobs"] for h in again["hosts"] for l in h["status"]["plan"]["lanes"]))
            meta = {}
            masked = users._overview_occ(again, set(), {"node-b"}, T, detail=set(), meta=meta)
            self.assertEqual(set(masked), {"node-b"})
            self.assertNotIn("first", str(masked))
            self.assertEqual(meta["occ_meta"], {"node-b": dict(plan_t=T, plan_state="incomplete", reason=reason, reuse=reason),
                                                "plan_version": plan_view.version(self.old["hosts"][0]["status"])})
            with patch.object(overview, "snapshot", return_value=again), patch.object(overview.util, "now", return_value=T + 91):
                self.assertTrue(overview.occ_expiry_key())
                self.assertFalse(overview.current_occ(again)["occ"]["node-b"])
            self.assertFalse(self.timeline(self.entries, T + 91, again)["occ"]["node-b"])

    def test_pause_and_drain_revoke_old_placement(self):
        for reason in ("budget", "no_fc", "peer_stale"):
            for change in (dict(overrides=[dict(kind="pause", target="proj")]),
                           dict(overrides=[dict(kind="drain")]),
                           dict(overrides=[dict(kind="target_pause", claim_only="pool", allow_projects=[])]),
                           dict(todo=[dict(self.entries[1]["status"]["todo"][0], held="paused")])):
                with self.subTest(reason=reason, change=change):
                    entries = deepcopy(self.entries)
                    for host in entries:
                        host["status"]["plan_meta"]["stale_reason"] = reason
                    entries[1]["status"].update(change)
                    gap = self.timeline(entries, T + 10, self.old)
                    self.assertFalse(gap["occ"]["node-b"])
                    self.assertNotIn("fallback", gap["occ_meta"])
        st = self.entries[1]["status"]
        st["waiting"] = [dict(QUEUE, queue="batch.txt", name="first", held="pause")]
        self.entries[0]["status"]["overrides"] = [dict(kind="drain")]
        st["overrides"] = [dict(kind="pause", target="other")]
        gap = self.timeline(self.entries, T + 10, self.old)
        self.assertEqual([r["n"] for r in gap["occ"]["node-b"]], ["second"])

    def test_same_name_in_different_lists(self):
        a = entry("node-a", 1, [], fc=False)
        b = entry("node-b", 2, [("first", 120), ("first", 240)])
        lane, = b["status"]["plan"]["lanes"]
        b["status"]["plan"]["lanes"].append(dict(lane, queue="other.txt", jobs=[lane["jobs"].pop()]))
        for host in [a, b, *self.entries]:
            todo = host["status"]["todo"]
            todo.append(dict(todo[0], queue="other.txt", jobs=["first"]))
        old = json.loads(json.dumps(self.timeline([a, b], T, {})))
        self.assertEqual(len(old["occ"]["node-b"]), 2)
        for host in self.entries:
            host["status"]["todo"][0]["jobs"].remove("first")
        for elapsed in (10, 20):
            gap = self.timeline(self.entries, T + elapsed, old)
            self.assertEqual([r["t0"] for r in gap["occ"]["node-b"]], [T + 240])
            old = json.loads(json.dumps(gap))
        self.entries[0]["status"]["running"] = [dict(project="proj", root="/sample", queue="batch.txt",
                                                       name="first", t0=T + 1, gpus=[0])]
        self.assertEqual(self.timeline(self.entries, T + 30, old)["occ"]["node-b"], old["occ"]["node-b"])

    def test_host_exclusive_carry_in_both_directions(self):
        for old_host, live_host, end, blocked in (
            (False, True, 400, True), (True, False, 200, True),
            (False, True, 120, False), (True, False, 120, False),
            (False, False, 400, False),
        ):
            with self.subTest(old_host=old_host, live_host=live_host, end=end):
                a = entry("node-a", 1, [], fc=False)
                b = entry("node-b", 2, [("first", 120), ("second", 240)])
                if old_host:
                    b["status"]["plan"]["lanes"][0]["jobs"][0].update(gpus=[], ngpu=0, excl="host")
                old = json.loads(json.dumps(self.timeline([a, b], T, {})))
                self.assertEqual([r["n"] for r in old["occ"]["node-b"]], ["first", "second"])
                live = dict(name="live", project="other", t0=T + 1, t1=T + end,
                            gpus=[0] if old_host else [], excl="host" if live_host else None)
                self.entries[1]["status"]["running"] = [live]
                gap = self.timeline(self.entries, T + 10, old)
                rows = gap["occ"]["node-b"]
                self.assertEqual([r["n"] for r in rows if r["st"] == "run"], ["live"])
                self.assertEqual([r["n"] for r in rows if r["st"] == "plan"],
                                 [] if blocked else ["first", "second"])

    def test_host_lock_tracks_bound_and_protected_cards(self):
        for n in (0, 1, 4):
            for cpu in (True, False):
                host = entry("node-b", 2, [("first", 120)])
                st = host["status"]
                st["info"]["gpus"] = [dict(uuid=f"u{i}", i=i) for i in range(4)]
                st["running"] = [dict(name="live", project="p", t0=T - 10, excl="host",
                                      gpus=[f"u{i}" for i in range(n)])]
                st["plan"]["lanes"][0]["jobs"][0].update(excl="host", gpu_n=n, gpus=list(range(n)))
                occ = overview.occupancy([host], [], T, cpu=cpu, now=T)
                for rows in (occ, users.clean_occ(occ, set())):
                    self.assertEqual(len(rows["node-b"]), 2)
                    for r in rows["node-b"]:
                        self.assertEqual(r["g"], list(range(n)))
                        self.assertEqual(r.get("blocked_g", []), list(range(n, 4)))

    def test_carry_checks_live_lock_and_attempt(self):
        for cards, lock, live_cards, live_lock, blocked in (
                ([], None, [0], "host", True), ([0], "host", [1], None, True),
                ([0, 1], None, [1], None, True), ([0, 1], "none", [1], None, False)):
            a, b = entry("node-a", 1, [], fc=False), entry("node-b", 2, [("first", 120)])
            b["status"]["plan"]["lanes"][0]["jobs"][0].update(gpus=cards, gpu_n=len(cards), excl=lock)
            live = dict(name="r", project="p", root="/sample", queue="other", t0=T - 5,
                        gpus=live_cards, excl=live_lock, est_min=5)
            for host in (b, self.entries[1]):
                host["status"]["info"] = gpu_info("node-b", 2)
            if not blocked:
                b["status"]["running"] = [live]
            old = self.timeline([a, b], T, {})
            self.assertTrue(any(r["st"] == "plan" for r in old["occ"]["node-b"]), (cards, lock, old["occ"]))
            self.entries[1]["status"]["running"] = [live]
            gap = self.timeline(self.entries, T + 5, old)
            self.assertEqual(any(r["st"] == "plan" for r in gap["occ"]["node-b"]), not blocked)
        run = dict(st="run", g=[1], t0=T, t1=T + 180)
        old_keys = {"run": ["old"]}
        plan = dict(st="plan", g=[0, 1], t0=T + 120, t1=T + 180)
        self.assertTrue(plan_view.carry_conflict("b", [run], old_keys, [run], old_keys, [plan]))
        plan["share_gpu"] = True
        self.assertFalse(plan_view.carry_conflict("b", [run], old_keys, [run], old_keys, [plan]))
        self.assertTrue(plan_view.carry_conflict("b", [run], old_keys, [run], {"run": ["new"]}, [plan]))

    def test_carry_rechecks_policy_move_clock_and_attempt(self):
        entries = deepcopy(self.entries)
        entries[1]["status"].update(max_job_min=10)
        self.assertFalse(self.timeline(entries, T + 10, self.old)["occ"]["node-b"])
        entries = deepcopy(self.entries)
        entries[1]["status"].update(job_limit_exempt_projects=["proj"])
        self.assertTrue(self.timeline(entries, T + 10, self.old)["occ"]["node-b"])
        for host in self.entries:
            host["pool_id"] = "A"
            host["status"]["max_job_min"] = 30
        a, b = deepcopy(self.entries)
        b = entry("node-b", 4, [("first", 120)])
        b["pool_id"] = "A"
        b["status"].update(max_job_min=30)
        old = self.timeline([a, b], T, {})
        self.assertTrue(old["occ"]["node-b"])
        entries = deepcopy(self.entries)
        entries[1]["status"].update(job_limit_exempt_projects=["proj"])
        self.assertFalse(self.timeline(entries, T + 10, old)["occ"]["node-b"])
        for change in (dict(migrations={"first": dict(from_pool="A")}), dict(attempt=2),
                       dict(generation=2), dict(timeouts={"first": 1}), dict(admission={"first": 31})):
            entries = deepcopy(self.entries)
            for host in entries:
                host["status"]["todo"][0].update(change)
            self.assertFalse(self.timeline(entries, T + 10, old)["occ"]["node-b"], change)
        a, b = self.entries
        a["status"]["running"] = [dict(project="proj", name="first_s0", pool="A", root=QUEUE["root"],
                                       queue=QUEUE["jobs"], gpus=[], t0=T - 5)]
        self.assertFalse(self.timeline([a, b], T + 10, old)["occ"]["node-b"])
        a["status"]["running"][0]["pool"] = "B"
        self.assertTrue(self.timeline([a, b], T + 10, old)["occ"]["node-b"])

    def test_carry_preserves_risk_and_publisher_skew(self):
        a = entry("node-a", 1, [], fc=False)
        b = entry("node-b", 2, [("first", 120)])
        b["clock_skew"] = 20
        job = b["status"]["plan"]["lanes"][0]["jobs"][0]
        job.update(timeout_at=T + 170, timeout_risk=True, truncated=True, natural_t1=T + 400)
        old = self.timeline([a, b], T, {})
        gap = self.timeline(self.entries, T + 70, old)
        self.assertEqual(gap["occ_meta"]["fallback"]["node-a"]["plan_t"], T - 20)
        row, = gap["occ"]["node-b"]
        self.assertEqual((row["t0"], row["timeout_at"], row["natural_t1"]), (T + 100, T + 150, T + 380))
        self.assertTrue(row["timeout_risk"] and row["truncated"])
        self.assertFalse(self.timeline(self.entries, T + 71, gap)["occ"]["node-b"])

    def test_cold_budget_keeps_reason_through_projection(self):
        for e in self.entries:
            h = e["id"]
            e["status"].update(plan_meta=plan_view.protocol.metadata(h, None, {h: 0}, 0, 0, "budget"),
                               plan=dict(t=0, lanes=[], over=30))
        gap = self.timeline(self.entries, T + 30, self.old)
        self.assertEqual(gap["hosts"][0]["status"]["plan_meta"]["stale_reason"], "budget")
        self.assertEqual(gap["occ"], self.old["occ"])

    def test_new_facts_and_version_win(self):
        st = self.entries[0]["status"]
        st["running"] = [dict(name="first", project="proj", t0=T + 1, gpus=[0])]
        gap = self.timeline(self.entries, T + 20, self.old)
        self.assertEqual([(r["n"], r["st"]) for rows in gap["occ"].values() for r in rows],
                         [("first", "run"), ("second", "plan")])
        st["running"] = []
        for h in self.entries:
            h["status"]["todo"][0]["jobs"].remove("second")
        gap = self.timeline(self.entries, T + 20, self.old)
        self.assertEqual([r["n"] for r in gap["occ"]["node-b"]], ["first"])
        self.entries[1] = entry("node-b", 4, [("extra", 30)])
        current = self.timeline(self.entries, T + 30, self.old)
        self.assertEqual([r["n"] for r in current["occ"]["node-b"]], ["extra"])

    def test_completed_or_stopped_on_peer_supersedes_pending(self):
        from labmon import store
        rows = [dict(p="proj", n=n, st=status, s=T + 1, t=T + 5, min=1, g=[])
                for n, status in (("first", "done"), ("second", "stop"))]
        store.keep_usage("node-a", rows, t=T + 10)
        gap = self.timeline(self.entries, T + 12, self.old)
        self.assertCountEqual([(r["n"], r["st"]) for rows in gap["occ"].values() for r in rows],
                              [("first", "done"), ("second", "stop")])

    def test_shared_membership_and_limit_changes(self):
        for change in (dict(input_versions={"node-a": T, "node-b": T, "node-c": T}),
                       dict(job_limits={"node-a": None}), dict(component_id="changed")):
            entries = deepcopy(self.entries)
            for h in entries:
                h["status"]["plan_meta"].update(change)
            self.assertFalse(self.timeline(entries, T + 10, self.old)["occ"]["node-b"])
        for h in self.entries:
            h["status"]["shared_lists"][0]["empty"] = True
        self.assertFalse(self.timeline(self.entries, T + 10, self.old)["occ"]["node-b"])

    def test_invalidation(self):
        for change in (dict(returned=True), dict(worker_up=False), dict(pool_id="new"), dict(owner="new")):
            entries = [dict(self.entries[0], **change), self.entries[1]]
            self.assertFalse(self.timeline(entries, T + 10, self.old)["occ"]["node-b"])
        self.assertFalse(self.timeline(self.entries[1:], T + 10, self.old)["occ"]["node-b"])
        for reason in ("conflict", "job_policy", "invalid", "empty", "stale", None):
            entries = deepcopy(self.entries)
            for h in entries:
                h["status"]["plan_meta"].update(stale_reason=reason, complete=not reason)
            self.assertFalse(self.timeline(entries, T + 10, self.old)["occ"]["node-b"])
        for change in (dict(todo=[]), dict(job_limit_revision="new"), dict(joint_scope={"key": "proj"}),
                       dict(running=[dict(name="live", project="other", t0=T, t1=T + 400, gpus=[0], excl="gpu")])):
            entries = deepcopy(self.entries)
            for host in entries:
                host["status"].update(change)
            rows = self.timeline(entries, T + 10, self.old)["occ"]["node-b"]
            self.assertFalse(any(r["st"] == "plan" for r in rows), change)

    def test_cached_overview_and_windows_expire_without_new_snapshot(self):
        from labmon import state
        with patch.object(overview.util, "now", return_value=T + 30) as clock:
            token = fixtures.make_token(scopes=["read"])
            old = self.timeline(self.old["hosts"], T, {})
            gap = self.timeline(self.entries, T + 30, old)
            state.save_json(state.overview_snapshot_path(), gap)
            for path in ("/overview.json", "/api/overview/occ.json?plan_only=1", "/api/overview/occ.json?days=30"):
                clock.return_value = T + 90
                code, headers, raw = fixtures.memory_request(path, token)
                self.assertEqual(code, 200)
                data = json.loads(raw)
                self.assertEqual(len(data["occ"]["node-b"]), 2)
                self.assertEqual(data["occ_meta"]["node-b"]["plan_t"], T)
                self.assertNotIn("scope", data["occ_meta"])
                clock.return_value = T + 91
                code, _, raw = fixtures.memory_request(path, token, etag=headers["ETag"])
                self.assertEqual(code, 200)
                self.assertFalse(json.loads(raw)["occ"].get("node-b"))

    def test_revocation_invalidates_snapshot_and_next_collection(self):
        gap = self.timeline(self.entries, T + 10, self.old)
        with patch.object(overview.util, "now", return_value=T + 20):
            self.assertTrue(overview.current_occ(gap)["occ"]["node-b"])
            with patch.object(users, "perm_sig", return_value=("changed", None)):
                self.assertFalse(overview.current_occ(gap)["occ"]["node-b"])
                self.assertFalse(self.timeline(self.entries, T + 20, gap)["occ"]["node-b"])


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

    def joint_peer(self, gang=False):
        w, now = self.w, self.hosts.freeze(T)
        peer = self.hosts.worker("node-b")
        pol = dict(self.m.POLICY, pool="pool", claim=[dict(pool="pool", projects=None)])
        w.gp_ok = peer.gp_ok = True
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
            if gang:
                pst["shared_room"]["nkeep"] = 1
            w.peer_st = {peer.host: pst}
            w.ovr = [dict(kind="focus", target="proj")]
            w.forecast([q], [], {}, now, pol)
            w.write_status([q], [], {}, pol, {}, now)
        return peer, pst, q, pol

    def test_gang_reference_invalidates_cache(self):
        w = self.w
        peer, pst, q, pol = self.joint_peer(gang=True)
        self.assertEqual(w.plan_peers[peer.host]["gang"], pst["plan_meta"]["plan_version"])
        with patch.object(self.m.pure, "backlog_host", return_value=w.host):
            pst["plan_meta"]["plan_version"] = "next"
            w.forecast([q], [], {}, T + 1, pol)
            self.assertEqual(w.forecast_diag["changed"], ["plan_refs"])
            self.assertEqual(w.plan_peers[peer.host]["gang"], "next")
            w.forecast([q], [], {}, T + 2, pol)
            self.assertEqual(w.forecast_diag["reason"], "hit")

    def test_joint_peer_private_rows(self):
        w = self.w
        peer, pst, q, pol = self.joint_peer()
        with patch.object(self.m.pure, "backlog_host", return_value=w.host):
            pst["plan_meta"]["plan_version"] = "next"
            w.forecast([q], [], {}, T + 1, pol)
            self.assertEqual(w.forecast_diag["reason"], "hit")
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

    def test_fixed_peer_periodic_refresh_invalidates_only_publisher(self):
        w, now = self.w, self.hosts.freeze(T)
        peer = self.hosts.worker("node-b")
        pol = dict(self.m.POLICY, pool="pool", claim=[dict(pool="pool", projects=None)])
        w.info, peer.info = gpu_info(w.host), gpu_info(peer.host, total_mb=40000)
        req = peer.prep(self.m.new_req("slot", "slot", "local", "private", id="1", pid=1,
                                      ngpu=1, vram=30, est_min=10, t=now), now, {})

        def publish(worker, other, t):
            worker.forecast([], [req] if worker is peer else [], {}, t, pol)
            worker.write_status([], [], {}, pol, {}, t)
            st = json.loads(Path(worker.p.status).read_text())
            other.peer_st = {worker.host: st}
            return st

        with patch.object(self.m.pure, "backlog_host", return_value=w.host):
            publish(w, peer, now)
            first = publish(peer, w, now)
            later = now + self.m.FORECAST_EVERY
            old = publish(w, peer, later - 1)
            self.assertEqual(old["plan_peers"][peer.host]["fixed"], first["plan_meta"]["plan_version"])
            new = publish(peer, w, later)
            self.assertEqual(peer.forecast_diag["reason"], "periodic")
            self.assertNotEqual(first["plan_meta"]["plan_version"], new["plan_meta"]["plan_version"])
            updated = publish(w, peer, later)
            self.assertEqual(w.forecast_diag["reason"], "changed")
            self.assertEqual(updated["plan_peers"][peer.host]["fixed"], new["plan_meta"]["plan_version"])
            st = plan_view.protocol.project({w.host: updated, peer.host: new})[peer.host]
            self.assertTrue(st["plan_meta"]["complete"])
            self.assertEqual(st["plan"]["lanes"][0]["jobs"][0]["name"], "private")
            for worker, other in ((peer, w), (w, peer), (peer, w)):
                publish(worker, other, later + 1)
                self.assertEqual(worker.forecast_diag["reason"], "hit")


class PlanClockTest(SmallTest):
    def test_shared_plan_uses_publisher_clock_once(self):
        a, b = entry("node-a", 2, [("first", 120)]), entry("node-b", 1, [], fc=False)
        a["clock_skew"], b["clock_skew"] = 60, -30
        live = dict(name="live", project="local", gpus=[0], t0=T - 90, t1=T + 30)
        b["status"]["running"] = [live]
        by = {h["id"]: h for h in (a, b)}
        for hosts in (by, plan_view.by_host(by)):
            entries = list(hosts.values())
            occ = overview.occupancy(entries, [], T, now=T)["node-b"]
            self.assertEqual({r["n"]: (r["t0"], r["t1"]) for r in occ},
                             {"live": (T - 60, T + 60), "first": (T + 60, T + 120)})
            sv = collect._shared_view(QUEUE, hosts, T, pool_map={}, all_hosts=[])
            self.assertEqual(sv["plans"]["first"]["t0"], T + 60)
            current, _ = waits._live_worker_todos(entries, {}, {}, {"node-a": 60, "node-b": -30}, set(), t=T)
            self.assertEqual(current["node-b"]["plan_ends"][("proj", "first")], T + 120)
        live["t1"] += 1
        self.assertEqual(plan_view.by_host(by)["node-b"]["status"]["plan_meta"]["stale_reason"], "conflict")

    def test_joint_and_native_clocks(self):
        for target_skew in (0, -30, 30):
            with self.subTest(target_skew=target_skew):
                self.check_clocks(target_skew)

    def check_clocks(self, target_skew):
        a, b = entry("node-a", 2, []), entry("node-b", 1, [], fc=False)
        a["clock_skew"], b["clock_skew"] = 60, target_skew
        st = b["status"]
        lane = dict(project="proj", root="/sample", queue="local")
        index = [[lane, ["private"]]]
        key = plan_view.protocol.digest(index)
        run = dict(name="live", run=True, excl="gpu", gpus=[0], t0=T - 120 + target_skew, t1=T + 60 + target_skew)
        st.update(plan_index=index, shared_room=dict(priv_key=key), running=[dict(lane, **run)],
                  todo=[dict(lane, jobs=["private", "live"])], t=T + target_skew)
        st["plan"]["lanes"] = [dict(lane, jobs=[run])]
        a["status"]["plan_peers"] = {"node-b": dict(key=key, blocked={}, rows=[[0, 0, T + 120, T + 180, [0]]])}
        self.check_ends([a, b], target_skew)
        # 实测偏差也可能只来自依赖快照的时钟表。
        raw = [dict(e) for e in (a, b)]
        for e in raw:
            e.pop("clock_skew")
        live, _ = waits._live_worker_todos(raw, {}, {}, {"node-a": 60, "node-b": target_skew}, set(), t=T)
        self.assertEqual(live["node-b"]["plan_ends"][("proj", "private")], T + 120)
        a["status"]["plan_peers"]["node-b"] = dict(fixed=st["plan_meta"]["plan_version"])
        st["plan"]["lanes"][0]["jobs"].append(dict(name="private", gpus=[0], t0=T + 60 + target_skew,
                                                   t1=T + 120 + target_skew))
        self.check_ends([a, b], target_skew)

    def check_ends(self, entries, skew):
        expected = {("proj", "private"): T + 120, ("proj", "live"): T + 60}
        selected = plan_view.hosts(entries)
        jobs = [dict(id="private", status="queued")]
        collect._private_plan(dict(root="/sample", queue="local"), jobs, selected[1], "proj")
        collect._queued_times(jobs, {"private": jobs[0]["plan"]}, T, "proj", exact=True)
        self.assertEqual((jobs[0]["plan_start_ts"], jobs[0]["eta_ts"]), (T + 60, T + 120))
        view = waits.peer_dep_view(selected[1]["status"], T, skew_s=skew)
        self.assertEqual(view["plan_ends"], expected)
        for hosts in (entries, selected):
            live, _ = waits._live_worker_todos(hosts, {}, {}, {"node-a": 60, "node-b": skew}, set(), t=T)
            self.assertEqual(live["node-b"]["plan_ends"], expected)
            snap = dict(hosts=hosts, generated=T)
            deps = waits.board_deps_snapshot(snap, t=T, since_t=T - 600)
            payload = overview._deps_board_payload(dict(id="node-c", worker_home="/other"), deps, [], T,
                                                   dict(snap, regs=[dict(host="node-c", queues=[QUEUE])]), allowed={"proj"})
            self.assertEqual(payload["jobs"]["proj"]["private"]["e"], T + 120)
            occ = overview.occupancy(hosts, [], T - 300, now=T)["node-b"]
            self.assertEqual({j["n"]: (j["t0"], j["t1"]) for j in occ},
                             {"live": (T - 120, T + 60), "private": (T + 60, T + 120)})
