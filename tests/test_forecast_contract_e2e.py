"""同一份双池推演从 worker 发布到看板路由，再交给总览时间线。"""
import json
import os
from collections import Counter
from itertools import islice, pairwise
from unittest.mock import patch

from labmon import collect, config, overview, plan_view, pool, projects, serve, state
from labmon.worker import common, forecast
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


def solve(source, count=1):
    """每个完整事件消耗 10ms，保留求解器自己的软截止、取整和远景计算。"""
    clock = BudgetClock(fixed=0)
    tick = forecast._BacklogRunner._tick

    def advance(*args):
        more = tick(*args)
        clock.advance(.01)
        return more

    with (
        patch.dict(os.environ, LABMON_FORECAST_SOLVER="hybrid_fluid"),
        patch.multiple(common, FORECAST_SOFT_BUDGET_S=.15, FORECAST_BUDGET_S=2),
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
        fixtures.Clock(fixed=self.now).install(self)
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

    def _hosts(self, publication):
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
            entry = fixtures.host_entry(cfg, status, clock=self.now, pool_map=config.pools())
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
