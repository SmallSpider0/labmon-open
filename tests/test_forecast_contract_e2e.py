"""同一份双池推演从 worker 发布到看板路由，再交给总览时间线。"""
import json
import os
from collections import Counter
from itertools import islice, pairwise
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from labmon import collect, config, overview, plan_view, pool, projects, serve, state, users
from labmon.worker import common, forecast, pure
from labmon.worker.forecast import process
from tests import fixtures
from tests.sizes import LargeTest
from tests.test_pages import ROOT, SCRIPT, _node
from tests.worker.test_forecast_hybrid import BudgetClock, lane, workload

QUEUES = {
    "public-run": ("alice", "a", 900),
    "private-red": ("bob", "b", 450),
    "private-blue": ("bob", "b", 450),
}


def solve(source, count=1, *, tick_s=.01, soft=.15):
    """按完整事件推进预算时钟，保留求解器自己的软截止、取整和远景计算。"""
    clock = BudgetClock(fixed=0)
    tick = forecast._BacklogRunner._tick

    def advance(*args):
        more = tick(*args)
        clock.advance(tick_s)
        return more

    with (
        patch.dict(os.environ, LABMON_FORECAST_SOLVER="hybrid_fluid"),
        patch.multiple(common, FORECAST_SOFT_BUDGET_S=soft, FORECAST_BUDGET_S=2),
        patch.object(forecast, "_time", clock),
        patch.multiple(process, monotonic=clock.monotonic),
        patch.object(forecast._BacklogRunner, "_tick", advance),
    ):
        return [pub for _, pub, _ in islice(process._frames(source, lambda: False), count)]


class ForecastContractTest(LargeTest):
    REQUIRES = frozenset({"node"})

    def setUp(self):
        self.root = fixtures.isolated(self, reset_overview=True)
        self.queues = {p: dict(lane(p, n), root=f"/jobs/{p}") for p, (_, _, n) in QUEUES.items()}
        by_host = {"a": [], "b": []}
        for p, (_, h, _) in QUEUES.items():
            by_host[h].append(self.queues[p])
        self.source = workload(by_host["a"], by_host["b"], cards=1, pools=("pool-a", "pool-b"))
        self.now = self.source.as_of
        self.clock = fixtures.Clock(fixed=self.now).install(self)
        self.tokens = {}
        for name in ("boss", "alice", "bob"):
            role = "admin" if name == "boss" else "user"
            fixtures.add_account(name, role, person=name.title())
            self.tokens[name] = fixtures.make_token(name, role, ("read",))
        (self.root / "hosts.toml").write_text("".join(
            f'[[hosts]]\nid="{h}"\nssh="test@{h}.invalid"\nworker="auto"\nworker_home="/shared/worker"\n'
            f'[pools.pool-{h}]\nhosts=["{h}"]\nmembers=["alice","bob"]\nexclusive=true\n' for h in ("a", "b")))
        for p, (owner, _, _) in QUEUES.items():
            cfg = projects.cfg_file(p)
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(f'[project]\nid="{p}"\n')
            state.save_json(cfg.parent / "meta.json", {"owner": owner})

    def _hosts(self, publication, *, skews=None, delay=0, peer=None):
        hosts = []
        for cfg in config.user_hosts():
            h = cfg["id"]
            gpu = dict(i=0, uuid="GPU-" + h, name="A100", total=40960, used=0)
            lists = [dict(project=p, root=q["root"], jobs=q["queue"], pool="pool-" + QUEUES[p][1],
                          fc=h == "a", empty=False) for p, q in self.queues.items()]
            status = dict(t=self.now, host=h, info=dict(gpus=[gpu]), shared_pools=["pool-a", "pool-b"],
                          running=[], external=[], waiting=[], shared_lists=lists)
            if h == "a":
                status.update({k: publication[k] for k in ("plan", "plan_meta", "plan_index", "plan_peers")})
            skew = (skews or {}).get(h, 0)
            if peer:
                for item in lists:
                    item.update(ctl="v1")
                lists[0].update(joint="reg", generation=3)
                status.update(todo=[peer if h == "b" else self.queues["public-run"]])
                if h == "b":
                    status["t"] += delay
            entry = fixtures.host_entry(cfg, status, clock=self.now + skew, pool_map=config.pools())
            overview._annotate(entry, cfg, [], {}, {}, self.now)
            hosts.append(entry)
        return hosts

    def _projects(self, hosts, agg):
        selected = plan_view.by_host({h["id"]: h for h in hosts})
        version = plan_view.version(selected["a"]["status"])
        items = []
        for p, q in self.queues.items():
            proj = serve.Project(p)
            ln = dict(id=p, host="pool:pool-" + QUEUES[p][1], root=q["root"], queue=q["queue"],
                      unfinished=len(q["jobs"]), plan_version=version)
            snap = dict(lanes=[ln], jobs=[dict(id=n, lane=p, status="queued") for n in q["jobs"]])
            collect._recompute_all_done_ts(snap, self.now, plan_view.project_ends(selected, p))
            self.assertEqual(snap["all_done_ts"], agg["projects"][p]["eta"])
            state.save_json(proj.out / "snapshot.json", snap)
            items.append(proj)
        return serve.Overview(items).proj_info()

    def publish(self, pub):
        meta = pub["plan_meta"]
        self.assertEqual(meta["stale_reason"], "partial")
        self.assertTrue(meta["aggregate_complete"])
        agg = pub["plan"]["aggregate"]
        self.assertTrue(all(r["eta"] > meta["exact_until"] for r in agg["projects"].values()))
        self.assertEqual({p: r["total"] for p, r in agg["projects"].items()}, {p: v[2] for p, v in QUEUES.items()})
        hosts = self._hosts(pub)
        summaries = self._projects(hosts, agg)
        snap = dict(generated=self.now, hosts=hosts, colors={}, projects=summaries, pool=pool.tick(hosts, [], self.now),
                    occ=overview.occupancy(hosts, summaries, self.now, now=self.now))
        state.save_json(state.overview_snapshot_path(), snap)
        return meta["exact_until"], max(r["eta"] for r in agg["projects"].values())

    def frame(self, name):
        def get(path):
            code, _, body = fixtures.memory_request(path, self.tokens[name])
            self.assertEqual(code, 200, path)
            return json.loads(body)
        return dict(me=get("/api/me"), view=get("/overview.json"), full=get("/api/overview/occ.json"))

    def assert_coverage(self, frame, edge):
        # 跨界任务仍只算一次。按项目从接口反推总数，防止时间轴非空却漏掉长尾。
        counts = Counter()
        for rows in frame["full"]["occ"].values():
            for row in rows:
                self.assertLess(row["t0"], row["t1"])
                if row["st"] == "plan":
                    self.assertLessEqual(row["t0"], edge)
                    counts[row["p"]] += 1
                elif row["st"] == "far":
                    self.assertGreaterEqual(row["t0"], edge)
                    self.assertGreater(row["count"], 0)
                    counts[row["p"]] += row["count"]
        self.assertEqual(counts, {p: n for p, (_, _, n) in QUEUES.items()})

    def assert_projection(self, frame, hid, source):
        full = frame["full"]
        meta = full["occ_meta"][hid]
        self.assertEqual(meta, frame["view"]["occ_meta"][hid])
        self.assertEqual(meta["far_slots"], [source])
        self.assertIs(meta["far_agg"], True)
        rows = full["occ"].get(hid, [])
        self.assertFalse(any(r["st"] == "far" and r.get("pool_plan") for r in rows))
        ends = [r["t1"] for r in rows if r["st"] in ("plan", "run")]
        if "near_end" in meta:
            ends.append(meta["near_end"])
        if ends:
            self.assertEqual(meta["far_join"], max(ends))

    def _timeline(self, entries, now, old=None):
        hosts = plan_view.hosts(entries)
        rows = plan_view.QueueRows({h["id"]: h for h in hosts})
        return dict(generated=now, hosts=hosts, projects=[], colors={}, pool=pool.tick(hosts, [], now),
                    **overview._timeline(hosts, [], now, old or {}, rows))

    def test_planner_skew_and_real_near_timeout(self):
        for soft in (0, .15):
            pub = solve(self.source, soft=soft)[0]
            meta = pub["plan_meta"]
            self.assertEqual(meta["precision"]["near_complete"], bool(soft))
            self.assertEqual(bool(pub["starts"]), bool(soft))
            for skew in (-10, -2, 0, 2, 10):
                hosts = self._hosts(pub, skews={"a": skew, "b": -17})
                snap = self._timeline(hosts, self.now)
                state.save_json(state.overview_snapshot_path(), snap)
                frame = self.frame("boss")
                for h in "ab":
                    summary = frame["view"]["occ_meta"][h]
                    self.assertEqual(summary, frame["full"]["occ_meta"][h])
                    self.assertEqual(summary["plan_t"], self.now - skew)
                    self.assertEqual(summary["near_end"], meta["exact_until"] - skew)
                    self.assertTrue(summary["far_agg"])
                    self.assertEqual(summary["plan_state"], "ready" if soft else "incomplete")
                    if soft:
                        self.assertGreater(summary["near_end"], summary["plan_t"])
                eta = max(r["eta"] for r in pub["plan"]["aggregate"]["projects"].values())
                self.assertEqual(frame["view"]["jobs_done_ts"], eta - skew)

    def test_joint_claim_eta_from_hybrid_to_project_viewer(self):
        pid = "public-run"
        q = self.queues[pid] = dict(lane(pid, 4, joint="reg"), root="/jobs/public-run", shared=pure.DOMAIN,
                                    generation=3, ctl="v1", claimed=[pid + "0"])
        others = [self.queues[p] for p in ("private-red", "private-blue")]
        pub = solve(workload([q], others, cards=1, pools=("pool-a", "pool-b")))[0]
        agg = pub["plan"]["aggregate"]
        self.assertEqual(agg["projects"][pid]["joint_counts"], {"reg": 3})
        hosts = self._hosts(pub, peer=q, skews={"a": 7})
        grants = {}
        for cfg, host in zip(config.user_hosts(), hosts):
            hid = host["id"]
            host["status"].update(caps=[pure.JOINT_CAP], joint_scope={"reg": pid})
            host["status"]["shared_lists"][0]["pool"] = pure.DOMAIN
            grants[config.home_key(cfg), hid] = [dict(pool="pool-" + hid, joint="reg", project=pid)]
        snap = self._timeline(hosts, self.now)
        selected = {h["id"]: h for h in snap["hosts"]}
        spec = dict(id="batch", project=pid, reg_shared=pure.DOMAIN, root=q["root"], jobs=q["queue"],
                    joint=dict(id="reg"))
        with patch("labmon.joint.projections", return_value=grants):
            sv = collect._shared_view(spec, selected, self.now)
        self.assertEqual(set(sv["plans"]), set(q["jobs"][1:]))
        ln = dict(id="batch", host=pure.DOMAIN, root=q["root"], queue=q["queue"])
        jobs = [dict(id=n, lane=ln["id"], status="queued") for n in q["jobs"][1:]]
        jobs.append(dict(id=q["claimed"][0], lane=ln["id"], status="running", where="b", eta_ts=self.now + 10))
        collect._apply_shared_view(spec, ln, jobs, sv, dict(id=pid), {})
        collect._queued_times(jobs, sv["plans"], self.now, pid, exact=True)
        collect.summarize_lane_jobs(ln, jobs)
        project = dict(id=pid, lanes=[ln], jobs=jobs)
        ends = plan_view.project_ends(selected, pid)
        collect._recompute_all_done_ts(project, self.now, ends)
        eta = max(ln["eta_ts"], agg["projects"][pid]["eta"] - 7)
        self.assertEqual(ends[ln["plan_version"]][1], agg["projects"][pid]["eta"] - 7)
        self.assertEqual(project["all_done_ts"], eta)
        proj = serve.Project(pid)
        state.save_json(proj.out / "snapshot.json", project)
        snap["projects"] = serve.Overview([proj]).proj_info()
        state.save_json(state.overview_snapshot_path(), snap)
        card, = self.frame("alice")["view"]["projects"]
        self.assertEqual(card["all_done_ts"], eta)
        self.assertEqual(self._read_project()["all_done_ts"], eta)

    def _progress_frame(self, publication, peer, runs, delay):
        pid = peer["project"]
        self.clock.set(self.now + delay)
        hosts = self._hosts(publication, peer=peer, delay=delay, skews={"a": delay, "b": delay})
        for host, job in zip(hosts, runs):
            host["status"]["running"] = [job]
        snap = self._timeline(hosts, self.now + delay)
        selected = {h["id"]: h for h in snap["hosts"]}
        st = selected["a"]["status"]
        plans = {j["name"]: j for ln in st["plan"]["lanes"] for j in ln["jobs"]}
        waiting = set(peer["jobs"]).difference(peer["claimed"], (j["name"] for j in runs))
        jobs = [dict(id=n, lane="batch", status="queued") for n in sorted(waiting)]
        jobs.extend(dict(id=j["name"], lane="batch", status="running", eta_ts=j["t1"]) for j in runs)
        ln = dict(id="batch", host="pool:pool-a", root=peer["root"], queue="q", plan_version=plan_view.version(st))
        collect._queued_times(jobs, plans, self.now, pid, exact=True)
        collect.summarize_lane_jobs(ln, jobs)
        project = dict(id=pid, lanes=[ln], jobs=jobs)
        ends = plan_view.project_ends(selected, pid)
        collect._recompute_all_done_ts(project, self.now, ends)
        if publication["plan_meta"]["complete"]:
            self.assertFalse(ends)
            eta = max(j["t1"] for j in plans.values())
        else:
            eta = publication["plan"]["aggregate"]["projects"][pid]["eta"]
            self.assertEqual(pool._pool_far_end("pool-a", selected, self.now), eta)
            self.assertIsNone(pool._pool_far_end("pool-b", selected, self.now))
            self.assertEqual(pool._pool_drain_stats("pool-a", {"hosts": ["a"]}, selected,
                                                   [dict(id="a", online=True)], self.now), (eta, False))
        self.assertEqual(project["all_done_ts"], eta)
        proj = serve.Project(pid)
        state.save_json(proj.out / "snapshot.json", project)
        snap["projects"] = serve.Overview([proj]).proj_info()
        state.save_json(state.overview_snapshot_path(), snap)
        frame = self.frame("alice")
        self.assertEqual(self._read_project()["all_done_ts"], eta)
        self.assertEqual(frame["view"]["projects"][0]["all_done_ts"], eta)
        self.assertIsNot(frame["view"].get("jobs_done_complete"), False)
        self.assertEqual(frame["view"]["jobs_done_ts"], eta)
        self.assertEqual(frame["view"]["occ_plan_end"], eta)
        self.assertEqual(frame["full"]["plan_end"], eta)

    def test_joint_continuous_publications(self):
        from tools import forecast_bench
        pid = "public-run"
        q = dict(lane(pid, 16, joint="reg"), root="/jobs/public-run", generation=3, ctl="v1", shared="pool-a")
        names = q["jobs"]
        q["claimed"] = names[:1]
        self.queues[pid] = q
        identity = {k: q[k] for k in ("project", "joint", "root", "queue", "generation", "shared")}
        active = dict(identity, name=names[0], t0=self.now - 10, t1=self.now + 40, gpus=[], excl="cpu")
        started = dict(active, name=names[2], t0=self.now + 1, t1=self.now + 50, gpus=[0], excl="gpu")
        source = workload([q], cards=1, pools=("pool-a", "pool-a"))
        pub = forecast_bench.solve(source, near=1)[0]
        self.assertEqual(pub["plan_meta"]["stale_reason"], "partial")
        self.assertEqual(pub["plan"]["aggregate"]["projects"][pid]["joint_counts"], {"reg": len(names) - 1})
        self._progress_frame(pub, q, [active], 0)
        self._progress_frame(pub, q, [active, started], 2)
        peer = dict(q, jobs=names[:2] + names[3:])
        self._progress_frame(pub, peer, [active], 3)
        peer = dict(peer, claimed=names[:2])
        self._progress_frame(pub, peer, [active], 4)
        self.queues[pid] = peer
        source = workload([peer], cards=1, pools=("pool-a", "pool-a"))
        for delay, near in ((5, 61), (6, 3600)):
            pub = forecast_bench.solve(source, near=near)[0]
            self.assertEqual(pub["plan_meta"]["complete"], delay == 6)
            self._progress_frame(pub, peer, [active], delay)

    def _long_plan(self):
        q = dict(lane("public-run", 1239, minutes=6, joint="reg"), root="/jobs/public-run",
                 ctl="v1", generation=3, shared="pool-a")
        other = [dict(lane(p, 1620, minutes=2), root="/jobs/" + p) for p in ("private-red", "private-blue")]
        self.queues = {x["project"]: x for x in [q, *other]}
        src = workload([q], other, cards=1, pools=("pool-a", "pool-b"))
        with patch.object(process, "_WINDOWS", (6480,)):
            pub = solve(src, tick_s=.0001)[0]
        self.assertEqual(len(pub["plan"]["aggregate"]["buckets"]), 57)
        self.assertEqual(max(j["t1"] for _, j in forecast._future_jobs(pub["plan"])), self.now + 1.9 * 3600)
        return pub, q

    def _assert_long_eta(self, snap, peer, *, appended=False):
        entries = {h["id"]: h for h in snap["hosts"]}
        ver = plan_view.version(entries["a"]["status"])
        project = peer["project"]
        jobs = [dict(id=n, lane="batch", status="queued") for n in peer["jobs"] if n not in peer.get("claimed", ())]
        ln = dict(id="batch", host="pool:pool-a", root=peer["root"], queue="q", plan_version=ver, unfinished=len(jobs))
        proj = dict(id=project, lanes=[ln], jobs=jobs)
        fallback = snap["occ_meta"].get("far_fallback")
        ends = plan_view.project_ends(entries, project, fallback=fallback)
        collect._recompute_all_done_ts(proj, self.now, ends)
        eta = self.now + 123.9 * 3600
        self.assertEqual(proj["all_done_ts"], None if appended else eta)
        if fallback:
            collect._recompute_all_done_ts(proj, self.now, plan_view.project_ends(entries, project))
            self.assertIsNone(proj["all_done_ts"])
        state.save_json(serve.Project(project).out / "snapshot.json", proj)
        snap["projects"] = serve.Overview([serve.Project(project)]).proj_info()
        state.save_json(state.overview_snapshot_path(), snap)
        frame = self.frame("boss")
        self.assertEqual(self.frame("alice")["view"]["projects"][0]["all_done_ts"], None if appended else eta)
        if appended:
            self.assertIs(frame["view"]["jobs_done_complete"], False)
        else:
            for field in ("occ_plan_end", "jobs_done_ts"):
                self.assertEqual(frame["view"][field], eta)
            self.assertEqual(frame["full"]["plan_end"], eta)
        if fallback:
            self.assertEqual(self._read_project()["all_done_ts"], None if appended else eta)
        self.assertEqual(sum(r["st"] == "far" for rows in frame["full"]["occ"].values() for r in rows), 57)
        return frame

    def _read_project(self):
        board = SimpleNamespace(shutdown_ev=Event(), projects={"public-run": serve.Project("public-run")},
                                min_client_commit=None, secure=False)
        code, _, body = fixtures.memory_request("/p/public-run/snapshot.json", self.tokens["alice"], board=board)
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertNotIn("_project_ends", data)
        return data

    def test_async_claims_and_progress_keep_entire_horizon(self):
        pub, q = self._long_plan()
        names = q["jobs"]
        for delay in (2, 5, 15, 22):
            for done, claims, extra in ((1, 0, []), (0, 1, []), (1, 2, []), (0, 0, ["new"])):
                with self.subTest(delay=delay, done=done, claims=claims, extra=extra):
                    peer = dict(q, jobs=names[done:] + extra, claimed=names[done:done + claims])
                    hosts = self._hosts(pub, peer=peer, delay=delay)
                    self._assert_long_eta(self._timeline(hosts, self.now + delay), peer, appended=bool(extra))

    def test_appended_jobs_keep_carried_buckets_without_project_eta(self):
        pub, q = self._long_plan()
        self._assert_long_eta(self._timeline(self._hosts(pub, peer=q), self.now), q)
        old = self._timeline(self._hosts(pub, peer=q), self.now)
        self.clock.set(self.now + 30)
        peer = dict(q, jobs=q["jobs"] + ["new"])
        meta = dict(pub["plan_meta"], stale_reason="budget", computed_at=self.now + 30)
        plan = dict(pub["plan"], t=self.now + 30)
        del plan["aggregate"]
        hosts = self._hosts(dict(pub, plan_meta=meta, plan=plan), peer=peer, delay=30)
        snap = self._timeline(hosts, self.now + 30, old)
        self.assertTrue(snap["occ_meta"].get("far_fallback"))
        self._assert_long_eta(snap, peer, appended=True)

    def test_transient_gap_preserves_source_until_original_expiry(self):
        pub, q = self._long_plan()
        old = self._timeline(self._hosts(pub, peer=q), self.now)
        original = self._assert_long_eta(old, q)
        # 首次访问已建好测试账号的项目索引，固定本轮权限签名。
        old = self._timeline(self._hosts(pub, peer=q), self.now)
        for reason in ("budget", "peer_stale", "partial", "no_fc"):
            prior = old
            for dt in (30, 75, 119, 120):
                self.clock.set(self.now + dt)
                meta = dict(pub["plan_meta"], stale_reason=reason, computed_at=self.now + dt)
                plan = dict(pub["plan"], t=self.now + dt)
                del plan["aggregate"]
                hosts = self._hosts(dict(pub, plan_meta=meta, plan=plan), peer=q, delay=dt)
                snap = self._timeline(hosts, self.now + dt, json.loads(json.dumps(prior)))
                if dt < 120:
                    frame = self._assert_long_eta(snap, q)
                    for key in ("pool:pool-a", "pool:pool-b"):
                        self.assertEqual(frame["full"]["occ"][key], original["full"]["occ"][key])
                    self.assertNotIn("aggregate", snap["hosts"][0]["status"]["plan"])
                    self.assertFalse(list(plan_view.far_plans(snap["hosts"])))
                    self.assertNotRegex(json.dumps(self.frame("alice")), 'private-red|private-blue|"aggregate"')
                else:
                    # 尚未替换磁盘快照，上一秒的三个 HTTP 缓存也须同步过期。
                    self.assertIsNone(self._read_project()["all_done_ts"])
                    expired = self.frame("alice")
                    self.assertIs(expired["view"]["jobs_done_complete"], False)
                    self.assertIsNone(expired["view"]["projects"][0]["all_done_ts"])
                    self.assertNotEqual(expired["full"]["occ_meta"]["plan_version"], frame["full"]["occ_meta"]["plan_version"])
                    self.assertNotIn("far_fallback", snap["occ_meta"])
                    state.save_json(state.overview_snapshot_path(), snap)
                    frame = self.frame("boss")
                    self.assertIs(frame["view"]["jobs_done_complete"], False)
                    self.assertFalse(any(r["st"] == "far" for rows in frame["full"]["occ"].values() for r in rows))
                prior = snap

    def test_hidden_planner_or_pool_revocation_removes_carried_buckets(self):
        pub, q = self._long_plan()
        old = self._timeline(self._hosts(pub, peer=q), self.now)
        hosts = self._hosts(pub, peer=q, delay=15)
        hosts[0]["status"]["plan_meta"] = dict(pub["plan_meta"], stale_reason="budget")
        gap = self._timeline(hosts, self.now + 15, old)
        self.assertIn("far_fallback", gap["occ_meta"])
        entries = {h["id"]: h for h in gap["hosts"]}
        self.assertIsNone(pool._pool_far_end("pool-a", entries, self.now))
        pools = config.pools()
        for visible, allowed in (({"b"}, pools), ({"a", "b"}, {"pool-a": pools["pool-a"]})):
            meta = {"jobs_done_ts": None}
            rows = users._overview_occ(gap, {q["project"]}, visible, None, pools=allowed, meta=meta)
            self.assertFalse(any(r["st"] == "far" for group in rows.values() for r in group))
            self.assertNotIn("far_agg", meta["occ_meta"]["b"])
            self.assertLess(meta["jobs_done_ts"] or 0, self.now + 2 * 3600)
            self.assertIn(q["project"], meta["missing"])

    def test_more_members_keep_single_copy_of_pool_buckets(self):
        pub = solve(self.source)[0]
        edge, _ = self.publish(pub)
        before = self.frame("boss")
        self.assert_projection(before, "a", "pool:pool-a")
        path = self.root / "hosts.toml"
        cfg = path.read_text().replace('hosts=["a"]', 'hosts=["a","c","d","e"]')
        path.write_text(cfg + "".join(
            f'[[hosts]]\nid="{h}"\nssh="test@{h}.invalid"\nworker="auto"\nworker_home="/shared/worker"\n'
            for h in ("c", "d", "e")))
        self.publish(pub)
        after = self.frame("boss")
        self.assert_coverage(after, edge)
        self.assertEqual(sum(r["count"] for rows in after["full"]["occ"].values() for r in rows if r["st"] == "far"),
                         sum(b[-1] for b in pub["plan"]["aggregate"]["buckets"]))
        for hid in ("a", "c", "d", "e"):
            self.assert_projection(after, hid, "pool:pool-a")
        self.assert_projection(after, "b", "pool:pool-b")
        for key in ("pool:pool-a", "pool:pool-b"):
            self.assertEqual(before["full"]["occ"][key], after["full"]["occ"][key])
        code, _, body = fixtures.memory_request("/api/overview/occ.json?plan_only=1&plan_from_h=12", self.tokens["boss"])
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["occ_meta"], after["full"]["occ_meta"])

    def test_tight_budget(self):
        edge, eta = self.publish(solve(self.source)[0])
        f = self.frame("boss")
        self.assertTrue(self.now < edge < self.now + 1800)
        self.assert_coverage(f, edge)
        for field in ("jobs_done_ts", "occ_plan_end"):
            self.assertGreaterEqual(f["view"][field], eta)
        self.assertGreaterEqual(f["full"]["plan_end"], eta)
        for h in ("a", "b"):
            for key, kind in ((h, "plan"), ("pool:pool-" + h, "far")):
                rows = f["full"]["occ"][key]
                self.assertTrue(any(r["st"] == kind and self.now <= r["t0"] < r["t1"] for r in rows), key)
        self.render(f)

    def render(self, *frames):
        path = self.root / "overview.html"
        collect.write_page("overview.html", {}, path, title="调度总览")
        script, = SCRIPT.findall(path.read_text(encoding="utf-8"))
        payload = json.dumps(dict(script=script, frames=frames), allow_nan=False)
        result = _node(["--unhandled-rejections=strict", "tests/pages/forecast_contract.js"], cwd=ROOT, input=payload)
        self.assertEqual(result.returncode, 0, result.stderr[-1500:])
        self.assertFalse(result.stderr)
        self.assertEqual(result.stdout.strip(), "完成")

    def test_visibility(self):
        self.publish(solve(self.source)[0])
        boss, alice, bob = (self.frame(name) for name in ("boss", "alice", "bob"))
        for key in ("view", "full"):
            self.assertNotRegex(json.dumps(alice[key]), 'private-red|private-blue|"aggregate"')
            self.assertNotRegex(json.dumps(bob[key]), 'public-run|"aggregate"')
            rows = boss[key]["occ"]["pool:pool-b"]
            self.assertEqual({r["p"] for r in rows}, {"private-red", "private-blue"})
            self.assertEqual(rows, bob[key]["occ"]["pool:pool-b"])
            merged = alice[key]["occ"]["pool:pool-b"]
            self.assertLess(len(merged), len(rows))
            for r in merged:
                self.assertEqual((r["st"], r["p"], r["other"], r["person"], r["n"]),
                                 ("far", None, True, "Bob", "他人占用"))
                self.assertEqual(r["count"], sum(x["count"] for x in rows if
                                 (x["t0"], x["t1"]) == (r["t0"], r["t1"])))
            self.assertEqual(sum(r["count"] for r in merged), sum(r["count"] for r in rows))
        self.render(alice)
        self.render(bob)

    def assert_near(self, rows, jobs, host, edge):
        # 单卡连续队列在边界上仍会开跑一项，接口须保留它的完整展示时长。
        near = sorted((r["t0"], r["t1"], (r["p"], r["n"]), r["g"]) for r in rows if r["st"] == "plan")
        self.assertTrue(near)
        self.assertCountEqual([key for _, _, key, _ in near], [k for k, j in jobs.items() if j["host"] == host])
        cursor = self.now
        for start, end, key, gpus in near:
            job = jobs[key]
            self.assertEqual((gpus, start, end), (job["gpus"], job["t0"], job["t1"]), key)
            self.assertEqual(start, cursor)
            self.assertLessEqual(start, edge)
            if job.get("partial_end"):
                self.assertIs(job.get("partial_end"), True, key)
                self.assertGreater(end, edge, key)
            else:
                self.assertLessEqual(end, edge, key)
            cursor = end
        self.assertGreater(cursor, edge)

    def assert_far(self, rows, edge, projects):
        # 同池同桶按项目分行，末桶各行分别裁到项目 ETA。
        buckets = {}
        for row in rows:
            if row["st"] == "far":
                bucket = buckets.setdefault(row["t0"], {})
                self.assertNotIn(row["p"], bucket)
                bucket[row["p"]] = row["t1"]
        far = sorted(buckets.items())
        self.assertGreater(len(far), 1)
        self.assertEqual(far[0][0], edge)
        for (_, ends), (start, following) in pairwise(far):
            self.assertEqual(ends.keys(), following.keys())
            for end in ends.values():
                self.assertEqual(end, start)
        for project, end in far[-1][1].items():
            self.assertEqual(end, projects[project]["eta"])

    def test_refinement(self):
        initial, refined = solve(self.source, 2)
        self.assertLess(initial["plan_meta"]["planner_epoch"], refined["plan_meta"]["planner_epoch"])
        self.assertTrue(initial["starts"].items() <= refined["starts"].items())
        # 精化可修正跨界行的展示终点，已确定的卡位、起点和终点必须保持。
        later = dict(forecast._future_jobs(refined["plan"]))
        for key, job in forecast._future_jobs(initial["plan"]):
            for field in ("host", "gpus", "t0"):
                self.assertEqual(later[key][field], job[field], (key, field))
            if not job.get("partial_end"):
                self.assertEqual(later[key]["t1"], job["t1"], key)
        first, _ = self.publish(initial)
        before = self.frame("boss")
        second, _ = self.publish(refined)
        after = self.frame("boss")
        self.assertGreater(second, first)
        self.assertNotEqual(before["view"]["occ_meta"]["plan_version"], after["view"]["occ_meta"]["plan_version"])
        self.render(before, after)
        for pub, edge, frame in ((initial, first, before), (refined, second, after)):
            self.assert_coverage(frame, edge)
            plan = pub["plan"]
            jobs = dict(forecast._future_jobs(plan))
            self.assertEqual(len(jobs), sum(len(ln["jobs"]) for ln in plan["lanes"]))
            self.assertEqual(len(jobs) + sum(b[-1] for b in plan["aggregate"]["buckets"]),
                             sum(n for _, _, n in QUEUES.values()))
            rows = frame["full"]["occ"]
            for h in ("a", "b"):
                with self.subTest(edge=edge, host=h):
                    self.assertEqual(frame["view"]["occ_meta"][h]["near_end"], edge)
                    self.assert_projection(frame, h, "pool:pool-" + h)
                    self.assert_near(rows[h], jobs, h, edge)
                    self.assert_far(rows["pool:pool-" + h], edge, plan["aggregate"]["projects"])
