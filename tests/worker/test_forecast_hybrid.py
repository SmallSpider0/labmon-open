"""混合推演只发布近景行和同版的项目摘要。"""
import os
import time
from collections import Counter
from contextlib import ExitStack, contextmanager
from copy import copy
from unittest.mock import patch

from labmon import collect, plan_view
from labmon.worker import common, forecast as fc, pure
from labmon.worker.forecast import runtime, solvers
from labmon.worker.forecast.protocol import Budget, FrozenIR
from labmon.worker.forecast.solvers.hybrid import _Tail
from tests.fixtures import Clock
from tests.sizes import MediumTest, SmallTest
from tests.test_plan_view import QUEUE, entry
from tests.worker.test_backlog import T, row, view
from tests.worker.test_forecast_budget import backlog_input
from tools import forecast_bench as bench


class BudgetClock(Clock):
    """让推演模块的预算时钟跟随夹具推进，不改进程时钟。"""
    monotonic = Clock.time


def lane(project, n, *, minutes=1, mode="gpu", joint=None, par=8) -> dict:
    names = ["%s%d" % (project, i) for i in range(n)]
    return dict(project=project, root="r", queue="q", joint=joint, par=par, jobs=names, util=40,
                admission=dict.fromkeys(names, minutes), modes=dict.fromkeys(names, mode),
                requirements=dict.fromkeys(names, (1, 10)), known_short=True, deps={})


def workload(a, b=(), *, cards=2, pools=("a", "b"), limits=(8, 2)):
    states = bench.synthetic(4)
    for st, todo, pool, limit in zip(states, (a, b), pools, limits):
        st.update(todo=todo, shared_room=dict(cards=[[i, 40960, 40960, ""] for i in range(cards)],
                                             nrun=0, ng=cards, jobs=[], max_job_min=limit,
                                             owners={q["project"]: q["project"] for q in a + list(b)}))
        st["share"].update(pool=pool, local_cuse={})
    return bench.workload(states)[0]


def summary(source, near=1):
    return bench.solve(source, near=near)[0]["plan"]["aggregate"]


def trial_source(families, *, cards=1, par=4, known=False, peer=None, **policy):
    """除任务名外共用同一规格。给出第二个池的策略时，两池共接联合清单。"""
    names = [f"{family}_seed{i}" for i, family in enumerate(families)]
    q = dict(project="p", queue="q", root="r", par=par, jobs=names, deps={}, util=40,
             requirements=dict.fromkeys(names, (1, 10)), admission=dict.fromkeys(names, 1),
             modes=dict.fromkeys(names, "gpu"), known_short=known)
    states = bench.synthetic(4)
    if peer is not None:
        q.update(joint="joint", shared=pure.DOMAIN)
    for st, rule in zip(states, (policy, peer)):
        st["todo"] = [] if rule is None else [q]
        st["shared_room"] = dict(view(*[(0, 40)] * cards), nrun=0, max_job_min=10)
        st["shared_room"].update(rule or {})
    return bench.workload(states)[0]


class HybridTest(SmallTest):
    def check_peer(self, n, expected, *, start=None, end=None, mode="gpu", kept=False, pause=None, **room):
        src = workload([lane("a", 2, par=1)], [lane("p", n, par=1)], cards=1)
        if start is not None:
            room["jobs"] = [dict(name="book", t0=T + start, t1=T + end, gpus=[0], ngpu=1,
                                 vram=[10240], excl=mode)]
        if kept:
            room.update(priv=[], nkeep=1)
        if pause is not None:
            room["ext_reg"] = [T + 600, [], 1, 0, pause]
            if pause:
                src.speers = {k: dict(b=dict(take=False)) if "b" in v else v for k, v in src.speers.items()}
        src.views = {"b": dict(src.views["b"], **room)}
        exact = bench.solve(src, "indexed_des")[0]
        if pause and expected:
            self.assertEqual(next(t for (_, name), t in exact["starts"].items() if name == "p0"), T + 600)
        agg = summary(src)
        if expected:
            self.assertEqual(exact["ends"]["p", "p%d" % (n - 1)], T + expected)
            self.assertEqual(agg["projects"]["p"], dict(total=n, overflow=0, eta=T + expected))
        else:
            self.assertNotIn(("p", "p0"), exact["ends"])
            self.assertEqual(agg["projects"]["p"], dict(total=n, overflow=n, eta=None))

    def test_tail_pause_resumes_at_event(self):
        self.check_peer(3, 780, pause=1)
        self.check_peer(3, 180, pause=0)
        with patch.object(common, "FORECAST_S", 500):
            self.check_peer(3, None, pause=1)

    def test_tail_future_booking_and_wave_boundary(self):
        for n, start, end, eta in ((3, 600, 1200, 180), (3, 120, 300, 360),
                                   (3, 119, 300, 420), (20, 240, 600, 1560)):
            for mode in ("gpu", "host"):
                with self.subTest(n=n, start=start, mode=mode):
                    self.check_peer(n, eta, start=start, end=end, mode=mode, kept=mode == "host")

    def test_tail_waiter_only_skips_its_own_reservation(self):
        for name, eta in (("p1", 420), ("p2", 480)):
            src = workload([lane("a", 2, par=1)], [lane("p", 4, par=1)], cards=1)
            book = dict(name="book", t0=T + 60, t1=T + 300, gpus=[0], ngpu=1,
                        vram=[10240], excl="host", wait=[["p", name]])
            src.views = {"b": dict(src.views["b"], jobs=[book])}
            exact = bench.solve(src, "indexed_des")[0]
            self.assertEqual(exact["ends"]["p", "p3"], T + eta)
            self.assertEqual(summary(src)["projects"]["p"]["eta"], T + eta)

    def test_tail_rechecks_reservation_after_ps_expansion(self):
        # 原来只查到 120 秒，拼卡后需查到 150 秒。恰在终点开始的整机预约不冲突。
        for start, eta in ((149, 420), (150, 360)):
            q = dict(lane("p", 3, mode="none", par=1), util=75)
            src = workload([lane("a", 2, par=1)], [q], cards=1)
            book = dict(name="book", t0=T + start, t1=T + 300, gpus=[0], ngpu=1,
                        vram=[10240], excl="host")
            live = dict(book, name="live", t0=T + 60, t1=T + start, excl=None)
            src.views = {"b": dict(src.views["b"], jobs=[book, live], job_util={"1": 75})}
            exact = bench.solve(src, "indexed_des")[0]
            self.assertEqual(exact["ends"]["p", "p2"], T + eta)
            self.assertEqual(summary(src)["projects"]["p"]["eta"], T + eta)

    def test_tail_ps_retimes_both_lanes(self):
        for n, util, seconds in ((3, 75, 270), (20, 75, 1800), (20, 40, 1200)):
            for order in ("pq", "qp"):
                with self.subTest(n=n, util=util, order=order):
                    src = workload([dict(lane(p, n, mode="none", par=1), util=util) for p in order], cards=1)
                    exact, _ = bench.solve(src, "indexed_des")
                    near, _ = bench.solve(src, "indexed_des", near=1)
                    result, _ = bench.solve(src, near=1)
                    self.assertEqual(result["plan"]["lanes"], near["plan"]["lanes"])
                    agg = result["plan"]["aggregate"]
                    for p in order:
                        self.assertEqual(exact["ends"][p, p + str(n - 1)], T + seconds)
                        self.assertEqual(agg["projects"][p], dict(total=n, overflow=0, eta=T + seconds))
                    self.assertEqual(sum(b[-1] for b in agg["buckets"]), 2 * (n - 1))
                    self.assertEqual(result, bench.solve(src, near=1)[0])

    def test_tail_ps_release_and_dependency(self):
        p = dict(lane("p", 3, minutes=2, mode="none", par=1), util=75)
        q = dict(lane("q", 3, mode="none", par=1), util=75)
        for any_ok in (True, False):
            child = lane("child", 1)
            child["deps"] = {"child0": [["p", "p2", any_ok]]}
            src = workload([p, q], [child], cards=1)
            exact, _ = bench.solve(src, "indexed_des")
            agg = summary(src)
            for project, last in (("p", "p2"), ("q", "q2"), ("child", "child0")):
                self.assertEqual(agg["projects"][project]["eta"], exact["ends"][project, last])
            self.assertEqual(agg["overflow"], 0)
            self.assertEqual(agg["projects"]["child"]["eta"], agg["projects"]["p"]["eta"] + 60)

    def test_tail_ps_reclaim_retimes_ledger_and_parallel_slot(self):
        p, q = [dict(lane(k, 2, mode="none", par=1), util=75) for k in "pq"]
        p.update(v_tail=5)
        p["admission"]["p1"] = q["admission"]["q1"] = 6
        src = workload([p, q], cards=1, limits=(30, 30))
        exact = bench.solve(src, "indexed_des")[0]
        settle, settled = _Tail._settle, {}

        def record(tail, y, t):
            if t >= y["t1"]:
                self.assertEqual(y["_run_ref"][2], y["t1"])
                self.assertEqual(y["_asim"][3], y["t1"])
                self.assertNotIn(y["name"], settled)
                settled[y["name"]] = y["t1"]
            settle(tail, y, t)

        with patch.object(_Tail, "_settle", record):
            agg = summary(src)
        self.assertEqual(settled, {"p1": T + 630, "q1": T + 590})
        for k in "pq":
            self.assertEqual(agg["projects"][k]["eta"], exact["ends"][k, k + "1"])

    def test_tail_ps_timeout_changes_dependency_result(self):
        p, q = [dict(lane(k, 2, mode="none", par=1), util=75) for k in "pq"]
        p["timeouts"] = {"p1": 1.25}
        for any_ok in (False, True):
            child = lane("child", 1)
            child["deps"] = {"child0": [["p", "p1", any_ok]]}
            src = workload([p, q], [child], cards=1)
            exact = bench.solve(src, "indexed_des")[0]
            agg = summary(src)
            self.assertEqual(agg["projects"]["p"]["eta"], exact["ends"]["p", "p1"])
            self.assertEqual(agg["projects"]["q"]["eta"], round(exact["ends"]["q", "q1"]))
            self.assertEqual(agg["projects"]["child"]["eta"], exact["ends"].get(("child", "child0")))
            self.assertEqual(agg["overflow"], int(not any_ok))

    def test_tail_only_joint_revision(self):
        q = dict(lane("p", 3, joint="reg", par=1), generation=3)
        q["deps"]["p0"] = [["a", "a1"]]
        src = workload([lane("a", 2, par=1), q], cards=1)
        exact, _ = bench.solve(src, "indexed_des")
        data, _ = bench.solve(src, near=1)
        agg = data["plan"]["aggregate"]
        self.assertEqual(agg["projects"]["p"]["eta"], exact["ends"]["p", "p2"])
        self.assertEqual(agg["joint"], {"reg": [3, plan_view.protocol.digest(q["jobs"])]})
        self.assertEqual([ln["project"] for ln in data["plan"]["lanes"]], ["a"])
        st = dict(data, t=T, todo=[q], waiting=[dict(project="p", joint="reg", name="p0")])
        for gen, names in ((3, q["jobs"]), (4, q["jobs"]), (3, []), (3, ["other"])):
            st["todo"] = [dict(q, generation=gen, jobs=names)]
            selected = plan_view.protocol.project({"a": st, "b": dict(t=T)})["a"]
            self.assertEqual("aggregate" in selected["plan"], gen == 3 and names == q["jobs"])
            self.assertEqual(selected["plan"]["lanes"], data["plan"]["lanes"])
            self.assertEqual(selected["waiting"][0]["name"], "p0")

    def test_joint_control_reaches_summary(self):
        src = workload([dict(lane("p", 420, joint="reg"), generation=3, ctl="v1")])
        gen, stamp, ctl = summary(src)["joint"]["reg"]
        self.assertEqual((gen, ctl), (3, "v1"))
        self.assertEqual(stamp, plan_view.protocol.digest(sorted("p%d" % i for i in range(420))))

    def test_release_reservation_invalidates_parallel_wait(self):
        v = fc._RoomHost(view((1, 40), (0, 40)))
        v.own[0]["lane"] = "q"
        v.S["par_t"]["q"] = T
        v.reserved["other"] = dict(cards=["c1"], until=T + 300)
        x = dict(row("item", 3), key="item", lane="q", project="p", par=2, allowed=None)
        self.assertIsNone(v.probe(x, T))
        self.assertTrue(v.cap_wait(x, T))
        v.reserved.clear()
        self.assertIsNone(v.cap_wait(x, T))
        self.assertIsNotNone(v.probe(x, T))

    def test_small_exact_and_fallback(self):
        src = workload([lane("p", 20)])
        small, _ = bench.solve(src)
        self.assertNotIn("aggregate", small["plan"])
        meta = small["plan_meta"]
        self.assertTrue(meta["complete"] and meta["precision"]["near_complete"])
        self.assertEqual(meta["exact_until"], meta["horizon_end"])
        for name in ("indexed_des", "exact_des"):
            with patch.dict(os.environ, LABMON_FORECAST_SOLVER=name):
                result = solvers.solve_selected(FrozenIR(src), Budget(time.monotonic()))
                self.assertEqual(result.diagnostics.actual_solver, name)
                self.assertEqual(result.publication, small)

    def test_one_pool_slots_and_exclusive(self):
        def duration(mode):
            src = workload([lane("p", 480, mode=mode)], pools=("a", "a"))
            agg = summary(src)
            self.assertEqual(agg["overflow"], 0)
            self.assertEqual(agg["projects"]["p"]["total"], 480)
            return agg["projects"]["p"]["eta"] - src.as_of
        self.assertLess(duration("none"), duration("gpu"))
        self.assertLess(duration("gpu"), duration("host"))

    def test_pool_limits_and_per_host(self):
        q = lane("p", 460, minutes=4, joint="shared")
        q["admission"].update(p98=1, p99=9)
        q["requirements"]["p98"] = (1, 15)
        src = workload([q])
        agg = summary(src)
        self.assertEqual(agg["overflow"], 1)
        self.assertIsNone(agg["projects"]["p"]["eta"])
        self.assertLessEqual(sum(x[3] for x in agg["buckets"] if x[1] == "b"), 1)
        del q["jobs"][99]
        src = workload([q])
        self.assertEqual(summary(src)["overflow"], 0)
        self.assertLess(bench.solve(src)[0]["plan_meta"]["exact_until"], src.as_of + common.FORECAST_S)

    def test_joint_batch_shares_capacity_and_honors_quota(self):
        q = lane("p", 480, joint="shared")
        src = workload([q])
        both = summary(src)
        self.assertEqual({row[1] for row in both["buckets"]}, {"a", "b"})
        self.assertEqual(both["projects"]["p"]["eta"], src.as_of + 120 * 60)
        q["per_host"] = 1
        self.assertEqual(summary(workload([q]))["projects"]["p"]["eta"], src.as_of + 240 * 60)

    def test_serial_unknown_dependency_keeps_order(self):
        q = lane("p", 500, par=1)
        q["deps"]["p5"] = [["other", "unknown", True]]
        agg = summary(workload([q]))
        self.assertEqual(agg["overflow"], 495)
        self.assertIsNone(agg["projects"]["p"]["eta"])

    def test_cross_pool_dependency_and_failure(self):
        p = lane("p", 420)
        q = lane("q", 2)
        q["deps"] = {"q0": [["p", "p419"]], "q1": [["p", "failed", True]]}
        src = workload([p], [q])
        src.dependencies = dict(src.dependencies, dead={("p", "failed")})
        rows = summary(src)["projects"]
        self.assertEqual(rows["q"]["eta"], rows["p"]["eta"] + 60)
        q["deps"]["q1"][0][2] = False
        src = workload([p], [q])
        src.dependencies = dict(src.dependencies, dead={("p", "failed")})
        self.assertEqual(summary(src)["projects"]["q"]["overflow"], 1)

    def test_previous_edge_and_large_queue_fallback(self):
        src = workload([lane("p", 420)])
        ir = FrozenIR(src)
        current = solvers.solve_selected(ir, Budget(time.monotonic(), marks={"prev_horizon": 900}), "hybrid_fluid")
        self.assertEqual(current.publication["plan_meta"]["exact_until"], src.as_of + 900)
        self.assertNotIn("tail", current.diagnostics.counters)
        for name in ("indexed_des", "exact_des"):
            with patch.dict(os.environ, LABMON_FORECAST_SOLVER=name):
                result = solvers.solve_selected(ir, Budget(time.monotonic()))
                self.assertEqual(result.diagnostics.actual_solver, name)
                self.assertNotIn("aggregate", result.publication["plan"])
                self.assertTrue(result.publication["plan_meta"]["complete"])
                self.assertEqual(len(result.publication["starts"]), 420)

    def test_cutoff_and_version(self):
        src = workload([lane("p", 450)])
        with patch.object(common, "FORECAST_S", 600):
            a, _ = bench.solve(src, near=60)
            b, _ = bench.solve(src, near=180)
        self.assertNotEqual(a["plan_meta"]["plan_version"], b["plan_meta"]["plan_version"])
        self.assertFalse(a["plan_meta"]["aggregate_complete"])
        self.assertIsNone(a["plan"]["aggregate"]["projects"]["p"]["eta"])
        self.assertGreater(a["plan"]["aggregate"]["overflow"], 400)
        self.assertEqual(a["plan_meta"]["exact_until"], src.as_of + 60)

    def test_competing_books(self):
        a, b = lane("p", 800), lane("q", 800)
        src = workload([a, b], cards=1)
        src.policy = dict(src.policy, pw={"p": 3})
        rows = summary(src)["projects"]
        self.assertLess(rows["p"]["eta"], rows["q"]["eta"])
        src.fair_share = dict(src.fair_share, cuse={"p": 100})
        changed = summary(src)["projects"]
        self.assertLess(changed["q"]["eta"], changed["p"]["eta"])

    def test_shared_fairness_sees_peer_book(self):
        src = workload([lane("p", 600), lane("q", 600)], cards=1)
        scope = dict(pools=["a", "b"], revision=1)
        src.policy = dict(src.policy, fair_scope=scope, pw={"p": 3})
        peer = src.fair_share["extra"]["pools"]["b"]
        before = summary(src)["projects"]
        self.assertLess(before["p"]["eta"], before["q"]["eta"])
        peer = dict(peer, pol=dict(peer["pol"], fair_scope=scope), cuse={"p": 100})
        extra = dict(src.fair_share["extra"], pools={"b": peer})
        src.fair_share = dict(src.fair_share, extra=extra)
        rows = summary(src)["projects"]
        self.assertLess(rows["q"]["eta"], rows["p"]["eta"])

    def test_conflict_drops_summary_and_precision(self):
        entries: dict = {h: entry(h, i, [("first", 60), ("second", 65)]) for i, h in enumerate(("node-a", "node-b"))}
        st = entries["node-b"]["status"]
        st["plan_meta"].update(complete=False, stale_reason="partial", aggregate_complete=True)
        st["plan"]["aggregate"] = dict(projects={}, buckets=[], overflow=0)
        view = plan_view.by_host(entries)["node-b"]["status"]
        self.assertEqual(view["plan_meta"]["stale_reason"], "conflict")
        self.assertNotIn("aggregate", view["plan"])
        self.assertFalse(view["plan_meta"]["aggregate_complete"])
        self.assertIn("aggregate", st["plan"])

    def test_running_defaults_keep_selected_summary(self):
        entries = {h: entry(h, i, []) for i, h in enumerate(("node-a", "node-b"))}
        st = entries["node-b"]["status"]
        st["plan_meta"].update(complete=False, stale_reason="partial", aggregate_complete=True)
        st["plan"]["aggregate"] = dict(projects={"proj": dict(total=2, eta=T + 90)}, buckets=[], overflow=0)
        lane = st["plan"]["lanes"][0]
        job = dict(name="live", run=True, gpus=[0], t0=T - 5, t1=T + 10)
        lane["jobs"].append(job)
        st["running"] = [dict(lane, **job, share_gpu=False, excl=None)]
        selected = plan_view.by_host(entries)
        self.assertTrue(plan_view.project_ends(selected, "proj"))
        self.assertNotIn("excl", job)
        st["running"][0]["excl"] = "host"
        self.assertFalse(plan_view.project_ends(plan_view.by_host(entries), "proj"))
        st["running"].clear()
        self.assertEqual(plan_view.project_ends(plan_view.by_host(entries), "proj"),
                         plan_view.project_ends(selected, "proj"))

    def test_winner_only_and_no_double_count(self):
        a = entry("node-a", 1, [("first", 60)])
        b = entry("node-b", 2, [("first", 90)])
        entries: dict = {e["id"]: e for e in (a, b)}
        before = plan_view.QueueRows(entries).counts(set(entries), {"pool"})
        for st in (item["status"] for item in entries.values()):
            st["plan_meta"].update(complete=False, stale_reason="partial", aggregate_complete=True)
            st["plan"]["aggregate"] = dict(projects={"proj": dict(total=3)}, buckets=[], overflow=0)
        view = plan_view.by_host(entries)
        selected = {h: e["status"] for h, e in view.items()}
        self.assertNotIn("aggregate", selected["node-a"]["plan"])
        self.assertIn("aggregate", selected["node-b"]["plan"])
        self.assertIsNone(plan_view.protocol._conflict(selected, {}))
        self.assertEqual(plan_view.QueueRows(view).counts(set(entries), {"pool"}), before)
        self.assertFalse(selected["node-b"]["plan_meta"]["complete"])

    def test_policy_cache_rechecks_trial_occupancy(self):
        jobs = [dict(row(n, 5), admit_min=5) for n in ("trial_s1", "other")]
        q = dict(key="q", project="p", jobs=jobs, par=3, hosts=["a"], since=T)
        r = fc._BacklogRunner(T, [q], {"a": dict(view((0, 40)), max_job_min=10)})
        s, = r.st
        with patch.object(pure, "job_block", wraps=pure.job_block) as check:
            self.assertEqual(r._windows(s, 3, 3, T)[0], [0, 1])
            s["run"].append(["p", "trial_s2", T + 10, "a", False])
            self.assertEqual(r._windows(s, 3, 2, T)[0], [1])
            self.assertEqual(r._windows(s, 3, 3, T + 10)[0], [0, 1])
            self.assertEqual(check.call_count, 2)
            r.H["a"].S["pol"]["max_job_min"] = 3
            self.assertEqual(r._windows(s, 3, 3, T + 10)[0], [])

    def test_next_banned_template_without_running(self):
        bans = {"p": ["train"]}
        for families, expected in ((["train"] * 20, None), (["train"] * 20 + ["eval"], T)):
            src = trial_source(families, trial_bans=bans)
            q, = src.queues[1].values()
            self.assertEqual(len(q["jobs"].representatives), 1)
            rule = dict(pool="a", max_job_min=10, trial_bans=bans)
            for policy in (rule, dict(pool="b", claim=[rule])):
                room = dict(view((0, 40)), **policy)
                for jobs in (list(q["jobs"]), q["jobs"]):
                    self.assertEqual(fc.backlog_next(T, dict(q, jobs=jobs), room), expected)

    def test_next_probes_only_distinct_resources_until_release(self):
        jobs = [dict(row("item%d" % i, i + 1), admit_min=i + 1) for i in range(500)]
        q = dict(key="batch", project="proj", jobs=jobs)
        calls = []
        fit = fc._BacklogRunner._fit

        def record(r, s, x, t, *args):
            calls.append(t)
            return fit(r, s, x, t, *args)

        with patch.object(fc._BacklogRunner, "_fit", record):
            self.assertEqual(fc.backlog_next(T, q, view((1, 40))), T + 60)
        self.assertEqual(calls, [T, T + 60])
        # 有截止时，先试过的长行放不下也要继续试短行。
        q["jobs"] = list(reversed(jobs))
        self.assertEqual(fc.backlog_next(T, q, view((0, 40), cut=(2, False))), T)

    def test_slow_prefix_projects_only_selected_summary(self):
        src = workload([lane("proj", 420)])
        result = solvers.solve_selected(FrozenIR(src), Budget(time.monotonic(), soft_s=0), "hybrid_fluid")
        publication = result.publication
        self.assertFalse(publication["starts"])
        eta = publication["plan"]["aggregate"]["projects"]["proj"]["eta"]
        entries = {h: entry(h, i, []) for i, h in enumerate(("node-a", "node-b"))}
        leader = entries["node-b"]
        leader["clock_skew"] = 7
        leader["status"]["plan"]["aggregate"] = publication["plan"]["aggregate"]
        leader["status"]["plan_meta"].update(complete=False, stale_reason="partial", aggregate_complete=True)
        leader["status"]["plan"]["lanes"] = []
        selected = plan_view.by_host(entries)
        sv = collect._shared_view(QUEUE, selected, T, pool_map={}, all_hosts=[])
        self.assertFalse(sv["plans"])
        ln = dict(id="batch", unfinished=420, eta_ts=None, plan_version=sv["plan_version"])
        snap = dict(lanes=[ln], jobs=[dict(lane="batch", status="queued") for _ in range(420)])
        summaries = plan_view.project_ends(selected, "proj")
        collect._recompute_all_done_ts(snap, T, summaries)
        self.assertEqual(snap["all_done_ts"], eta - 7)
        self.assertIsNone(ln["eta_ts"])
        collect.recompute_view_derived_state(snap, None, T)
        self.assertEqual(snap["all_done_ts"], eta - 7)
        snap["jobs"].pop()
        collect.recompute_view_derived_state(snap, None, T)
        self.assertIsNone(snap["all_done_ts"])
        collect._recompute_all_done_ts(snap, T, summaries)
        self.assertIsNone(snap["all_done_ts"])


class HybridReplayTest(MediumTest):
    def test_tail_ps_counts_only_finished_waves_across_six_hours(self):
        src = workload([dict(lane(p, 245, mode="none", par=1), util=75) for p in "pq"], cards=1)
        exact = bench.solve(src, "indexed_des")[0]
        agg = summary(src)
        for p in "pq":
            self.assertEqual(exact["ends"][p, p + "244"], T + 245 * 90)
            self.assertEqual(agg["projects"][p], dict(total=245, overflow=0, eta=T + 245 * 90))
        self.assertEqual(agg["buckets"], [[p, "a", i, n] for p in "pq" for i, n in enumerate((239, 5))])

    def test_tail_wall_clock_releases_without_claiming_success(self):
        q = lane("p", 410, par=1)
        q["deps"]["p1"] = [["p", "p0"]]

        def project(timeout, any_ok=False):
            q["deps"]["p1"][0][2:] = [True] if any_ok else []
            q["timeouts"] = {"p0": timeout}
            src = workload([q])
            self.assertEqual(next(iter(src.queues[1].values()))["jobs"][0]["timeout_min"], timeout)
            result = solvers.solve_selected(FrozenIR(src), Budget(time.monotonic(), soft_s=0))
            self.assertEqual(result.diagnostics.actual_solver, "hybrid_fluid")
            return result.publication["plan"]["aggregate"]["projects"]["p"]

        self.assertEqual(project(2)["eta"], 1000000 + 410 * 60)
        self.assertEqual(project(.5)["overflow"], 409)
        self.assertEqual(project(.5, True)["eta"], 1000000 + 409 * 60 + min(60, 30 + common.KILL_GRACE_S))

    def test_tail_reuses_steady_slots_after_cap_expiry(self):
        src = workload([lane("p", 420, par=2)], cards=1)
        local = dict(src.sim_base, caps=({"c0": 1}, {"c0": src.as_of + 120}))
        src.hosts = dict(src.hosts, **{src.host: local})
        src.sim_base = local
        budget = Budget(time.monotonic(), soft_s=0)
        actual = solvers.solve_selected(FrozenIR(src), budget)
        self.assertEqual(actual.diagnostics.actual_solver, "hybrid_fluid")
        self.assertTrue(actual.publication["plan_meta"]["aggregate_complete"])
        self.assertGreater(budget.marks["tail_s"], 0)
        self.assertGreater(budget.marks["tail_ticks"], 10)
        self.assertLess(budget.marks["tail_probes"], budget.marks["tail_ticks"] // 2)

    def test_empty_partial_keeps_valid_plan_until_inputs_change(self):
        src = workload([lane("p", 420)])
        src.peer_versions = ()
        src.key = {"policy": 1}
        w = fc.ForecastMixin()
        w._forecast_runtime = fc.ForecastRuntime()
        w.host, w.peer_st, w.todo, w.wlog = src.host, {}, [], lambda msg: None
        with patch.object(runtime, "build_forecast_input", return_value=src), \
                patch.object(common, "FORECAST_SOFT_BUDGET_S", 0):
            w.forecast([], [], {}, src.as_of, src.policy)
            self.assertTrue(w.plan_meta["aggregate_complete"])
            prior = w.plan
            with patch.object(_Tail, "_summary", return_value=None):
                w.forecast([], [], {}, src.as_of, src.policy)
                self.assertIs(w.plan, prior)
                self.assertEqual(w.forecast_diag["decision"], "retained")
                self.assertEqual(w.forecast_diag["reason"], "changed")
                src.key = {"policy": 2}
                w.forecast([], [], {}, src.as_of, src.policy)
                self.assertIsNot(w.plan, prior)

    def test_two_tick_gate_replay_preserves_reasons(self):
        src = backlog_input(1500)
        tick = fc._BacklogRunner._tick

        def run():
            clock, budget = BudgetClock(fixed=0), Budget(0, soft_s=.5, hard_s=2)

            def advance(r, t, push):
                more = tick(r, t, push)
                if budget.marks["ticks"] == 2:
                    clock.advance(.51)
                return more

            with patch.object(fc, "_time", clock), patch.object(fc._BacklogRunner, "_tick", advance):
                result = solvers.solve_selected(FrozenIR(src), budget, "indexed_des")
            self.assertEqual(result.diagnostics.actual_solver, "indexed_des")
            self.assertEqual(budget.marks["ticks"], 2)
            return result.publication, budget.marks

        with patch.object(fc._RoomHost, "cap_wait", return_value=None):
            reference, before = run()
        actual, after = run()
        self.assertEqual(actual, reference)
        self.assertTrue(any(ln.get("eta_reasons") for ln in actual["plan"]["lanes"]))
        self.assertLess(after["fit_calls"], before["fit_calls"])
        self.assertLess(after["place_calls"], before["place_calls"] * .8)
        self.assertEqual(after["ready_calls"], before["ready_calls"])

    @staticmethod
    @contextmanager
    def _slow_machine():
        clock = BudgetClock(fixed=0)

        def slow(fn):
            def call(*args, **kw):
                clock.advance(.005)
                return fn(*args, **kw)
            return call

        runner, room = fc._BacklogRunner, fc._RoomHost
        with patch.object(fc, "_time", clock), patch.object(runner, "_fit", slow(runner._fit)), \
                patch.object(room, "place", slow(room.place)):
            yield clock

    def test_slow_refresh_replaces_incomplete_version(self):
        # 上一版每个项目有一条依赖未解。依赖解除后若超时沿用旧版，项目完成时间仍全空。
        src = backlog_input(1500)
        src.peer_versions = ()
        prior, lanes = copy(src), {}
        for key, q in src.queues[1].items():
            jobs = list(q["jobs"])
            jobs[-1] = dict(jobs[-1], deps=["missing"])
            lanes[key] = dict(q, jobs=jobs)
        prior.queues = ([], lanes, *src.queues[2:])
        budget = Budget(time.monotonic(), soft_s=-1, hard_s=-1, near_s=300)
        previous = solvers.solve_selected(FrozenIR(prior), budget, "hybrid_fluid").publication
        w = fc.ForecastMixin()
        w._forecast_runtime = fc.ForecastRuntime()
        w._forecast_runtime.publish(previous, {}, None, None)
        w.host, w.peer_st, w.todo, w.wlog = src.host, {}, [], lambda msg: None

        def coverage():
            n = 0
            for project in w.plan["aggregate"]["projects"].values():
                ln = dict(id="q", unfinished=project["total"], plan_version=w.plan_meta["plan_version"])
                snap = dict(lanes=[ln], jobs=[dict(lane="q", status="queued") for _ in range(project["total"])])
                collect._recompute_all_done_ts(snap, src.as_of, {ln["plan_version"]: (project["total"], project["eta"])})
                n += int(bool(snap["all_done_ts"]))
            return w.plan_meta["precision"]["near_complete"], w.plan_meta["precision"]["far_complete"], n

        self.assertEqual(coverage(), (True, False, 0))
        # 新版补齐远景但只算到本轮起点，即使旧版到期也不允许零覆盖替换。
        src.as_of += 16
        with self._slow_machine(), patch.object(runtime, "build_forecast_input", return_value=src), \
                patch.object(common, "FORECAST_SOFT_BUDGET_S", .5), patch.object(common, "FORECAST_BUDGET_S", 2), \
                patch.dict(os.environ, LABMON_FORECAST_SOLVER="hybrid_fluid"):
            w.forecast([], [], {}, src.as_of, src.policy)
        self.assertFalse(w.forecast_diag["aborted"])
        self.assertEqual(coverage(), (True, False, 0))
        self.assertEqual(w.forecast_diag["decision"], "retained")
        tick = copy(src)
        tick.as_of = prior.as_of + common.FORECAST_EVERY
        self.assertIsNone(w._forecast_runtime._observe(w, tick))
        self.assertIsNone(w._forecast_runtime.candidate)
        self.assertEqual(w.plan["t"], prior.as_of)
        self.assertEqual(coverage(), (True, False, 0))

    def test_slow_fit_reserves_tail_and_discards_torn_tick(self):
        src = backlog_input(1500)
        budget = Budget(0, soft_s=.5, hard_s=2)
        with self._slow_machine() as clock:
            result = solvers.solve_selected(FrozenIR(src), budget, "hybrid_fluid")
        data = result.publication
        self.assertEqual(result.diagnostics.actual_solver, "hybrid_fluid")
        self.assertLessEqual(clock.time(), .311)
        self.assertFalse(data["starts"])
        self.assertEqual(data["plan_meta"]["exact_until"], src.as_of)
        self.assertEqual(data["plan_meta"]["horizon_covered_s"], 0)
        self.assertFalse(data["plan_meta"]["precision"]["near_complete"])
        self.assertTrue(data["plan_meta"]["precision"]["far_complete"])
        self.assertTrue(data["plan_meta"]["aggregate_complete"])
        rows = data["plan"]["aggregate"]["projects"]
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(r["eta"] for r in rows.values()))
        self.assertEqual(sum(r["total"] for r in rows.values()), 1500)
        self.assertGreater(budget.marks["fit_calls"], 0)
        self.assertFalse({"tail", "tail_only", "near_limit", "next_cache"} & budget.marks.keys())

    def test_zero_prefix_respects_deadline_and_unknown_dependency(self):
        q = lane("proj", 420, par=1)
        q["deps"]["proj5"] = [["other", "unknown"]]
        src = workload([q])
        clock = BudgetClock(fixed=0)
        original = _Tail.tick

        def expire(tail, t, push):
            clock.advance(2)
            return original(tail, t, push)

        with patch.object(fc, "_time", clock):
            data = solvers.solve_selected(FrozenIR(src), Budget(0, soft_s=0), "hybrid_fluid").publication
            self.assertFalse(data["plan_meta"]["precision"]["near_complete"])
            self.assertFalse(data["plan_meta"]["precision"]["far_complete"])
            self.assertFalse(data["plan_meta"]["aggregate_complete"])
            self.assertEqual(data["plan"]["aggregate"]["overflow"], 415)
            self.assertIsNone(data["plan"]["aggregate"]["projects"]["proj"]["eta"])
            with patch.object(_Tail, "tick", expire), self.assertRaises(fc._ForecastTimeout):
                solvers.solve_selected(FrozenIR(src), Budget(0, soft_s=0, hard_s=2), "hybrid_fluid")

    def test_stop_on_first_complete_boundary(self):
        src = workload([lane("proj", 420)])
        tick, clock = fc._BacklogRunner._tick, BudgetClock(fixed=0)

        def slow(r, t, push):
            more = tick(r, t, push)
            clock.advance(.26)
            return more

        with patch.object(fc, "_time", clock), patch.object(fc._BacklogRunner, "_tick", slow):
            result = solvers.solve_selected(FrozenIR(src), Budget(0, soft_s=.5, hard_s=2), "hybrid_fluid")
        self.assertEqual(result.diagnostics.counters["ticks"], 1)
        self.assertTrue(result.publication["plan_meta"]["aggregate_complete"])
        self.assertEqual(len(result.publication["starts"]), 2)

    def test_partial_batches_share_host(self):
        src = workload([dict(lane(p, 420), per_host=1) for p in ("p", "q")])
        expected, _, _ = bench.reference(src)
        self.assertEqual(expected, dict.fromkeys(("p", "q"), src.as_of + 25200))
        self.assertEqual(bench.eta(bench.solve(src)[0]), expected)

    def test_interleaved_rows_share_host_at_par_limit(self):
        queues = [lane(p, 420, par=2) for p in ("p", "q")]
        for q in queues:
            q["admission"].update(dict.fromkeys(q["jobs"][1::2], 2))
        src = workload(queues, cards=4)
        expected, _, _ = bench.reference(src)
        self.assertEqual(expected, dict.fromkeys(("p", "q"), src.as_of + 18960))
        self.assertEqual(bench.eta(bench.solve(src)[0]), expected)

    @staticmethod
    def _trace(src, project):
        events = []
        emit = _Tail._emit

        def record(tail, h, book, c, probe, t, n, share):
            placed = emit(tail, h, book, c, probe, t, n, share)
            if placed and c["project"] == project:
                events.append((c["name"], t, len(c["s"]["run"])))
            return placed

        with patch.object(_Tail, "_emit", record):
            return bench.eta(bench.solve(src)[0]), events

    def test_long_row_between_equal_batches(self):
        q = lane("p", 421, par=2)
        q["admission"]["p210"] = 300
        src = workload([q], limits=(1000, 2))
        exact, _ = bench.solve(src, "indexed_des", soft=-1)
        start = dict(bench._future_jobs(exact["plan"]))["p", "p210"]["t0"]
        self.assertEqual(start, src.as_of + 6300)
        actual, events = self._trace(src, "p")
        starts = [t for name, t, _ in events if name == "p210"]
        self.assertEqual(starts, [start])
        self.assertEqual(actual["p"], exact["ends"]["p", "p210"])

    def test_private_gpar_counts_running(self):
        src = workload([lane("p", 420)], cards=4, limits=(1000, 2))
        private = workload([lane("q", 10, minutes=10)], cards=4)
        q = dict(next(iter(private.queues[1].values())), shared=None, gpar=1, gpar_until=src.as_of + 100000)
        _, shared, meta, extra, info, *rest = src.queues
        src.queues = ([q], shared, meta, extra, {**info, q["key"]: dict(project="q", kind="queue")}, *rest)
        exact, _ = bench.solve(src, "indexed_des", soft=-1)
        end = max(t for (p, _), t in exact["ends"].items() if p == "q")
        self.assertEqual(end, src.as_of + 6000)
        actual, events = self._trace(src, "q")
        self.assertEqual(actual["q"], end)
        self.assertEqual([t - src.as_of for _, t, _ in events], list(range(600, 6000, 600)))
        self.assertEqual(max(n for _, _, n in events), 1)

    def test_prefix_and_dispatch_isolation(self):
        source, _ = bench.workload(bench.scale_states(4000))

        def trace(name):
            events = dict(launch=[], ps=[], reservation=[])
            with ExitStack() as stack:
                bench.instrument(fc, stack, events)
                result, _ = bench.solve(source, name, 300)
            return events, result
        expected, base = trace("indexed_des")
        exact_events, exact = trace("exact_des")
        self.assertEqual(exact_events, expected)
        self.assertEqual(exact, base)
        actual, full = trace("hybrid_fluid")
        self.assertEqual(actual, expected)
        self.assertTrue(actual["launch"] and actual["ps"])
        self.assertEqual(base["plan"]["lanes"], full["plan"]["lanes"])
        for field in ("starts", "ends", "gang_eta", "plan_index", "plan_peers", "shv", "shq"):
            self.assertEqual(full[field], base[field])
        self.assertEqual(pure.forecast_ends(full), pure.forecast_ends(base))
        meta = full["plan_meta"]
        self.assertFalse(meta["complete"])
        self.assertTrue(meta["aggregate_complete"])
        self.assertNotEqual(meta["plan_version"], base["plan_meta"]["plan_version"])
        self.assertLess(len(full["starts"]), 4000)
        totals = full["plan"]["aggregate"]
        self.assertEqual(sum(p["total"] for p in totals["projects"].values()), 4000)
        self.assertEqual(sum(b[-1] for b in totals["buckets"]) + len(full["starts"]), 4000)
        self.assertEqual(set(totals), {"schema", "step_s", "projects", "buckets", "overflow", "joint"})
        self.assertEqual(sum(bench.audit(source, 300, full).values()), 0)

    def test_jitter_and_size(self):
        states = bench.scale_states(10000)
        source, _ = bench.workload(states)
        result, elapsed = bench.solve(source)
        self.assertLess(elapsed, 3000)
        self.assertEqual(len(bench.eta(result)), 8)
        for delta in bench.jitter(states, result, 300).values():
            self.assertFalse(any(delta[k] for k in (*bench._METRICS[:-1], "missing")))
            self.assertLessEqual(delta["eta_pct"], 2)
        source, _ = bench.workload(bench.scale_states(100000))
        result, _ = bench.solve(source)
        self.assertEqual(len(bench.eta(result)), 8)
        self.assertLessEqual(bench.payload_size(result), 256 * 1024)

    def test_tail_mixed_trial_bans(self):
        for pair in (("train", "eval"), ("eval", "train")):
            src = trial_source(pair * 210, trial_bans={"p": ["train"]})
            q, = src.queues[1].values()
            self.assertEqual(len(q["jobs"].representatives), 1)
            for soft in (0, -1):
                with self.subTest(first=pair[0], soft=soft):
                    data, _ = bench.solve(src, near=300, soft=soft)
                    starts = data["starts"]
                    self.assertEqual(bool(starts), soft != 0)
                    self.assertTrue(all(pure.base_name(name) == "eval" for _, name in starts))
                    agg = data["plan"]["aggregate"]
                    self.assertEqual(agg["projects"]["p"], dict(total=420, overflow=210, eta=None))
                    self.assertEqual(agg["overflow"], 210)
                    self.assertFalse(data["plan_meta"]["aggregate_complete"])
                    self.assertEqual(sum(b[-1] for b in agg["buckets"]), 210 - len(starts))

    def test_tail_trial_bans_serial_head(self):
        for i in (0, 1):
            families = ["eval"] * 420
            families[i] = "train"
            src = trial_source(families, par=1, trial_bans={"p": ["train"]})
            data, _ = bench.solve(src, soft=0)
            agg = data["plan"]["aggregate"]
            self.assertEqual(agg["projects"]["p"], dict(total=420, overflow=420 - i, eta=None))
            self.assertEqual(agg["buckets"], [["p", "a", 0, 1]] if i else [])

    def test_tail_trial_bans_cross_pool(self):
        src = trial_source(["train", "eval", "eval"] * 140, trial_bans={"p": ["train"]},
                           peer=dict(trial_bans={"p": ["eval"]}))
        data, _ = bench.solve(src, soft=0)
        agg = data["plan"]["aggregate"]
        self.assertEqual(agg["buckets"], [["p", "a", 0, 280], ["p", "b", 0, 140]])
        self.assertEqual(agg["projects"]["p"], dict(total=420, overflow=0, eta=src.as_of + 280 * 60))

    def test_tail_trial_bans_unlimited_pool(self):
        src = trial_source(["eval", "train"] * 210, trial_bans={"p": ["train"]}, peer=dict(max_job_min=None))
        emit = _Tail._emit
        placed = []

        def record(tail, h, book, c, probe, t, n, share):
            self.assertEqual(c["name"], c["r"]["name"])
            result = emit(tail, h, book, c, probe, t, n, share)
            if result:
                placed.append((c["name"], h))
            return result

        with patch.object(_Tail, "_emit", record):
            data, _ = bench.solve(src, soft=0)
        expected = [(f"eval_seed{i}", "a") if i % 2 == 0 else (f"train_seed{i}", "b") for i in range(420)]
        self.assertCountEqual(placed, expected)
        agg = data["plan"]["aggregate"]
        self.assertEqual(agg["overflow"], 0)
        self.assertEqual(agg["buckets"], [["p", "a", 0, 210], ["p", "b", 0, 210]])
        self.assertEqual(agg["projects"]["p"]["eta"], src.as_of + 210 * 60)

    def test_tail_trial_bans_exemptions(self):
        bans = {"p": ["train"]}
        for options in (dict(known=True, trial_bans=bans), dict(job_limit_exempt_projects=["p"], trial_bans=bans),
                        dict(trial_bans={"q": ["train"]})):
            with self.subTest(options=options):
                src = trial_source(["train"] * 420, **options)
                data, _ = bench.solve(src, soft=0)
                self.assertTrue(data["plan_meta"]["aggregate_complete"])
                agg = data["plan"]["aggregate"]
                self.assertEqual(agg["projects"]["p"], dict(total=420, overflow=0, eta=src.as_of + 420 * 60))
                self.assertEqual(sum(b[-1] for b in agg["buckets"]), 420)

    def test_tail_distinct_trial_families(self):
        src = trial_source(["train", "eval"] * 210, cards=2)
        exact, _ = bench.solve(src, "indexed_des", soft=-1)
        data, _ = bench.solve(src, soft=0)
        eta = max(exact["ends"].values())
        self.assertEqual(eta, src.as_of + 210 * 60)
        self.assertEqual(data["plan"]["aggregate"]["projects"]["p"], dict(total=420, overflow=0, eta=eta))

    def test_weekly_ordinary_and_trial_call_bounds(self):
        for name in ("plain", "mixed_limit"):
            source = bench.workload(bench.scenario(name, 128))[0]
            data, marks, profile = bench._profile7(source, fc)
            self.assertTrue(bench._valid7(source, data, marks))
            self.assertEqual(len(data["starts"]), 128)
            self.assertEqual(sum(bench.audit(source, bench.WEEK, data, stage=True).values()), 0)
            counts = profile["counts"]
            self.assertGreater(counts["early"], 0)
            self.assertLess(counts["try_fit"], counts["early"])
            self.assertLessEqual(counts["_cand_job"], 4 * 128)
            self.assertLessEqual(counts["forecast_identity"], 4 * 128)
            self.assertLessEqual(counts["card_need"], 2 * counts["_place"])

    def test_feedback_reuses_only_completed_equivalent_inputs(self):
        from labmon.worker.forecast import passes

        src = bench.workload(bench.scenario("plain", 128))[0]
        solve = passes._Passes._feedback

        def uncached(run, *args, **kwargs):
            run._feedback_cache = None
            return solve(run, *args, **kwargs)

        with patch.object(passes, "backlog_sched", wraps=passes.backlog_sched) as schedule:
            with patch.object(passes._Passes, "_feedback", uncached):
                expected, before = bench.step7(src)
            self.assertEqual(schedule.call_count, before["passes"])
            schedule.reset_mock()
            current, after = bench.step7(src)
            self.assertEqual(schedule.call_count, 1)
        self.assertGreater(before["passes"], 1)
        self.assertEqual(after["pass_completed"], before["pass_completed"])
        self.assertLess(after["ticks"], before["ticks"])
        self.assertEqual(current, expected)

    def test_weekly_audit_counts_only_verified_blocked_members(self):
        states = bench.scenario("plain", 64)
        q = states[0]["todo"][0]
        q["deps"][q["jobs"][-1]] = [["p0", "missing"]]
        src = bench.workload(states)[0]
        data, marks = bench.step7(src)
        self.assertTrue(bench._valid7(src, data, marks))
        self.assertLess(len(data["starts"]), 64)
        self.assertEqual(sum(bench.audit(src, bench.WEEK, data, stage=True).values()), 0)
        build = fc._BacklogRunner._build_result

        def lose_one(runner):
            rows, stuck = build(runner)
            return rows[1:], stuck

        with patch.object(fc._BacklogRunner, "_build_result", lose_one):
            self.assertEqual(bench.audit(src, bench.WEEK, data, stage=True)["accounting"], 1)

    def test_audit_detects_banned_non_head_members(self):
        from labmon.worker.forecast.solvers import hybrid

        source = bench.workload(bench.scenario("fold_bans"))[0]
        data, marks = bench.step7(source)
        self.assertTrue(bench._valid7(source, data, marks))
        self.assertEqual(data["plan"]["aggregate"]["overflow"], 10)
        self.assertEqual(sum(bench.audit(source, bench.WEEK, data, stage=True).values()), 0)
        fold = hybrid._fold
        def merge(s, runner):
            # 故意让第一段吞下紧随其后的十行禁跑任务，首行仍可接单。
            fold(s, runner)
            for groups in s["batch"].values():
                if groups[-1][0] + groups[-1][1] == 370:
                    groups[-1][1] += 10

        # 同时模拟错误复用上一波的段首身份，避免真正的试跑门控先挡住故障注入。
        head = hybrid._head
        def stale_head(s, h=None):
            c = head(s, h)
            if c and 370 <= c["i"] < 380:
                x = s["L"]["jobs"][369]
                c.update(r=x, name=x["name"])
            return c

        with patch.object(hybrid, "_fold", merge), patch.object(hybrid, "_head", stale_head):
            checks = bench.audit(source, bench.WEEK, data, stage=True)
        self.assertEqual(checks["policy"], 10)

    def test_tail_trial_bans_script(self):
        signature = pure.command_sig(dict(cmd="python train.py --seed 1"))
        spec = pure.job_spec

        def signed(info, name, hints, *args):
            return spec(info, name, dict(hints, cmd_sig=signature), *args)

        with patch.object(pure, "job_spec", signed):
            src = trial_source(["renamed", "other"] * 210, trial_bans={"p": [signature.split(".")[0]]})
        data, _ = bench.solve(src, soft=0)
        agg = data["plan"]["aggregate"]
        self.assertEqual(agg["projects"]["p"], dict(total=420, overflow=420, eta=None))
        self.assertEqual(agg["buckets"], [])

    def test_tail_component_sparse_buckets(self):
        src = trial_source(["eval"] * 420)
        original = _Tail._summary

        def oversized(tail):
            # 多池明细超过摘要上限，桶号故意倒序且不连续。
            tail.bins = Counter({("p", f"pool{i}", bucket): n
                                 for i in range(5000) for bucket, n in ((9, 2), (2, 1))})
            tail.projects["p"]["total"] = 15000
            return original(tail)

        with patch.object(_Tail, "_summary", oversized):
            data, _ = bench.solve(src, soft=0)
        agg = data["plan"]["aggregate"]
        self.assertEqual(agg["scope"], "component")
        self.assertEqual(agg["buckets"], [[2, 5000], [9, 10000]])
        self.assertEqual(sum(b[-1] for b in agg["buckets"]), agg["projects"]["p"]["total"])

    def test_tail_folds_with_short_pool_limits(self):
        states = bench.scale_states(480)
        for st in states:
            for q in st["todo"]:
                q["known_short"] = False
        src, _ = bench.workload(states)
        seen = []
        orig = _Tail.__init__
        def record(tail, runner, local):
            orig(tail, runner, local)
            seen.append((len(tail.fast), len(tail.slow)))
        budget = Budget(time.monotonic(), soft_s=-1, near_s=300)
        with patch.object(_Tail, "__init__", record):
            result = solvers.solve_selected(FrozenIR(src), budget, "hybrid_fluid")
        self.assertEqual(result.diagnostics.actual_solver, "hybrid_fluid")
        self.assertTrue(seen and seen[0][0] > 0)
        self.assertTrue(result.publication["plan_meta"]["aggregate_complete"])
        agg = result.publication["plan"]["aggregate"]
        self.assertEqual(sum(p["total"] for p in agg["projects"].values()), 480)
        self.assertEqual(sum(b[-1] for b in agg["buckets"]) + len(result.publication["starts"]), 480)
        self.assertEqual(sum(bench.audit(src, 300, result.publication).values()), 0)

    def test_tail_trial_serializes_across_same_pool_hosts(self):
        states = bench.synthetic(4)
        for i, st in enumerate(states):
            st["shared_room"].update(ng=1, cards=[[0, 40960, 40960, ""]], max_job_min=10, jobs=[], nrun=0, run_clocks={})
            st["share"] = dict(pool="short", local_use={})
            st["todo"] = [dict(project="p", queue="q", root="r", joint="j1", par=4,
                               jobs=[f"train_seed{j}" for j in range(480)], deps={}, util=40,
                               requirements={f"train_seed{j}": [1, 8] for j in range(480)},
                               admission={f"train_seed{j}": 2 for j in range(480)})]
        src, _ = bench.workload(states)
        active_peaks = []
        orig_emit = _Tail._emit
        def track(tail, h, book, c, probe, t, n, share):
            res = orig_emit(tail, h, book, c, probe, t, n, share)
            if res:
                active_peaks.append(len([y for y in c["s"]["run"] if y[2] is None or y[2] > t]))
            return res
        with patch.object(_Tail, "_emit", track):
            result = solvers.solve_selected(FrozenIR(src), Budget(time.monotonic(), soft_s=-1, near_s=300), "hybrid_fluid")
        self.assertTrue(active_peaks and max(active_peaks) == 1)
        self.assertEqual(result.publication["plan"]["aggregate"]["projects"]["p"]["eta"], src.as_of + 480 * 120)
