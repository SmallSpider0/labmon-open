"""繁忙池连续换行时的发布、采集与时间线。全部输入由合成清单构造。"""
import json
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

from labmon import diag, overview, plan_view, pool
from labmon.worker import plan_view as protocol, queue
from labmon.worker.forecast import process, runtime
from labmon.worker.forecast.input import _progress
from labmon.worker.forecast.protocol import PlanResult, SolverDiagnostics
from tests import fixtures
from tests.sizes import MediumTest
from tests.test_overview_far_agg import aggregate, publish
from tests.test_plan_view import T, entry
from tests.worker.helpers import UnitBase, running_entry
from tests.worker.test_forecast_hybrid import lane
from tools import forecast_bench as bench

START = 1000000
KEY = queue.qslug("r", "q")
FIELDS = "plan plan_meta plan_key starts ends gang_eta shq shv plan_index plan_peers".split()


def sample(i, **changes):
    """队首已运行，本轮刚接替上一行。"""
    now = START + i * 15
    name = "p%d" % i
    todo = dict(project="p", root="r", queue="q", shared="fleet", jobs=["p%d" % n for n in range(i, 930)])
    key = dict(todo=json.dumps([todo]), running=((KEY + "|" + name, name, 0, now),),
               shared=((KEY, "a", None, ((name, "a", 1, False, True, True, 0),), ()),),
               dep_idx=frozenset(), component=("a", ("a", "b")), fit=(True,), policy=1, job_limits=(), wait=())
    key.update(changes)
    return SimpleNamespace(key=key, as_of=now, next_anchors={}, policy={}, peer_versions=(), reuse="")


def publication(src, depth, full=True, complete=False):
    t = src.as_of
    meta = protocol.metadata("a", "a", {"a": t}, t, 0, None if complete else "partial")
    meta.update(exact_until=t + depth, aggregate_complete=full, horizon_covered_s=depth)
    plan = dict(t=t, lanes=[])
    if not complete:
        plan["aggregate"] = dict(overflow=int(not full))
    return dict(plan=plan, plan_meta=meta, plan_key={}, starts={"p": t}, ends={"p": t + depth},
                gang_eta={}, shv={}, shq={}, plan_index=[], plan_peers={})


class ContinuityTest(MediumTest):
    TEST_DEADLINE_S = 30

    def setUp(self):
        fixtures.isolated(self)
        self.w = runtime.ForecastMixin()
        self.w.host, self.w.peer_st, self.w.todo = "a", {}, []
        self.rt = self.w._forecast_runtime = runtime.ForecastRuntime()
        with patch.object(process.ForecastProcess, "_supervise", return_value=None):
            self.proc = self.rt.process = process.ForecastProcess()
            self.proc.thread.join()
        self.addCleanup(self.rt.close)

    def dispatch(self, src):
        t = monotonic()
        self.rt._dispatch(self.w, src, dict(start=t, solve=t, key=src.key), {})

    def deliver(self, stage, depth, full=True, state="refining"):
        src, _, serial = self.rt.pending
        result = publication(src, depth, full, state == "complete")
        marks = dict(start=monotonic(), passes=1, partial=state != "complete", final=state != "refining",
                     state=state, horizon_covered_s=depth)
        self.proc._accept((serial, stage, result, marks))
        return self.rt.poll(self.w)

    def finish(self, state="exhausted"):
        self.proc._accept((self.proc.serial, None, None, state))
        return self.rt.poll(self.w)

    def test_frozen_trigger_and_redaction(self):
        for i, reason, age in ((0, "cold", None), (1, "changed", 15), (10, "periodic", 135)):
            self.dispatch(sample(i))
            for stage, depth in enumerate((1800, 3600, 43200, 86400, 604800)):
                self.deliver(stage, depth)
                d = self.w.forecast_diag
                self.assertEqual((d["reason"], d["prev_age_s"], d["periodic"]), (reason, age, i == 10))
                self.assertEqual(d["changed"], ["todo", "running", "shared.claims"] if i else [])
                self.assertEqual((d["hard_changed"], d["refinement"], d["state"]), (bool(i), stage, "refining"))
                self.assertEqual(d["request_seq"], self.proc.serial)
            self.finish()
            self.assertEqual(self.w.forecast_diag["state"], "exhausted")
        raw = dict(d, changed=d["changed"] + ["hidden"], stage_s={"1": .5, "hidden": 9}, extra="hidden")
        clean = diag._forecast(dict(forecast_diag=raw))
        self.assertEqual(clean["stage_s"], {"1": .5})
        self.assertEqual(clean["changed"], sorted(d["changed"]))
        self.assertNotIn("hidden", str(clean))

    def test_identical_periodic_request_to_final_stage(self):
        self.dispatch(sample(0))
        self.assertTrue(self.deliver(3, 86400))
        self.finish()
        src = sample(0)
        src.as_of += 120
        self.dispatch(src)
        for stage, depth in enumerate((1800, 3600, 43200, 86400, 604800, 2592000)):
            self.assertEqual(self.deliver(stage, depth, state="complete" if stage == 5 else "refining"), stage >= 3)
            d = self.w.forecast_diag
            self.assertEqual((d["changed"], d["periodic"], d["reason"], d["prev_age_s"]), ([], True, "periodic", 120))
        self.assertIsNone(self.rt.pending)
        self.assertEqual(self.w.forecast_diag["state"], "complete")

    def test_peer_room_progress_and_mode_change(self):
        from labmon.worker.forecast.snapshot import room_key
        room = bench.synthetic(4)[0]["shared_room"]
        def key(view):
            peer = ("b", True, room_key(view))
            return sample(0, shared=((KEY, "a", None, (), (peer,)),)).key
        initial = key(room)
        self.assertTrue(_progress(initial, key(dict(room, nrun=0, jobs=[], proj={}))))
        self.assertFalse(_progress(initial, key(dict(room, priv_key="new"))))
        room["jobs"][0][8] = "host"
        self.assertFalse(_progress(initial, key(room)))

    def test_one_candidate_and_absolute_grace(self):
        self.dispatch(sample(0))
        self.deliver(3, 86400)
        self.finish()
        original = self.rt.published.copy()
        for i in range(1, 9):
            self.dispatch(sample(i))
            self.assertFalse(self.deliver(1, 3600))
            self.assertFalse(self.deliver(2, 172800, False))
            self.assertTrue(self.rt.candidate[1]["plan_meta"]["aggregate_complete"])
            for k in FIELDS:
                self.assertIs(self.rt.published[k], original[k])
            self.assertEqual(self.finish("timeout"), i == 8)
            self.assertEqual(self.w.forecast_diag["state"], "timeout")
        self.assertEqual(self.w.plan["t"], START + 120)
        self.assertEqual(self.w.plan_meta["exact_until"], START + 120 + 3600)
        self.assertIsNone(self.rt.candidate)

    def test_terminal_and_structural_change(self):
        self.dispatch(sample(0))
        self.deliver(3, 86400)
        self.dispatch(sample(1))
        self.assertIsNotNone(self.rt.deferred)
        self.finish("cancelled")
        self.assertEqual(self.w.forecast_diag["state"], "cancelled")
        self.assertFalse(self.deliver(0, 1800, False, "capped"))
        self.assertEqual(self.w.forecast_diag["state"], "capped")
        self.dispatch(sample(2))
        self.assertTrue(self.deliver(0, 3600, state="complete"))
        self.assertEqual(self.w.forecast_diag["state"], "complete")
        self.dispatch(sample(3))
        self.deliver(3, 86400)
        events = (dict(policy=2), dict(component=("b", ("a", "b"))), dict(job_limits=(1,)),
                  dict(fit=(False,)), dict(todo="[]", running=(), shared=()))
        for i, changes in enumerate(events, 2):
            serial = self.proc.serial
            self.dispatch(sample(i * 2, **changes))
            self.assertGreater(self.proc.serial, serial)
            self.assertTrue(self.deliver(0, 1800, False))
            self.assertTrue(self.w.forecast_diag["preempted"])
            self.assertEqual(self.w.forecast_diag["preempted_stage"], 3)
            self.dispatch(sample(i * 2 + 1))
            self.deliver(3, 86400)

    def test_cancel_retry_dependencies_and_bulk_replacement(self):
        old, new = sample(0).key, sample(1).key
        self.assertTrue(_progress(old, new))
        lane_row, = json.loads(new["todo"])
        for jobs in (lane_row["jobs"][:-1], ["added"] + lane_row["jobs"], ["other"] * 100,
                     ["p0"] + lane_row["jobs"]):
            self.assertFalse(_progress(old, dict(new, todo=json.dumps([dict(lane_row, jobs=jobs)]))))
        self.assertFalse(_progress(old, dict(new, dep_idx=frozenset({(("p", "x"), "unknown")}))))
        self.assertFalse(_progress(old, dict(old, running=((KEY + "|p0", "p0", 0, START + 1),))))
        self.assertFalse(_progress(old, dict(old, shared=((KEY, "a", None, (("p0", "a", 2, False, True, True, 0),), ()),))))

    def test_deadline_and_delayed_terminal(self):
        self.dispatch(sample(0))
        self.deliver(3, 86400)
        self.finish()
        self.dispatch(sample(1))
        self.deliver(1, 3600)
        for i in range(2, 9):
            self.dispatch(sample(i))
            self.assertEqual(self.proc.serial, 2)
        self.dispatch(sample(9))
        self.assertEqual(self.proc.serial, 3)
        self.assertEqual(self.w.forecast_diag["state"], "timeout")
        self.assertEqual(self.w.forecast_diag["decision"], "expired")
        self.assertEqual(self.w.plan["t"], START + 15)
        self.proc._accept((3, 2, publication(sample(9), 43200),
                           dict(start=monotonic(), partial=True, final=False, passes=1)))
        self.proc._accept((3, None, None, "exhausted"))
        self.assertTrue(self.rt.poll(self.w))
        self.assertIsNone(self.rt.pending)
        self.assertEqual(self.w.forecast_diag["state"], "exhausted")

    def test_sync_uses_same_gate(self):
        self.dispatch(sample(0))
        self.deliver(3, 86400)
        self.finish()
        self.rt.close()
        prior = self.w.plan
        for i in (1, 2):
            src = sample(i, policy=i)
            pub = publication(src, 3600, False)
            pub["plan_key"] = src.key
            def solve(ir, budget):
                budget.marks["partial"] = True
                return PlanResult(pub, SolverDiagnostics("hybrid_fluid", {}))
            with patch.object(runtime, "build_forecast_input", return_value=src), patch.object(runtime, "solve_selected", solve):
                self.w.forecast([], [], {}, src.as_of, {})
            self.assertIs(self.w.plan, prior if i == 1 else pub["plan"])
            self.assertEqual(self.w.forecast_diag["state"], "exhausted")

    def source(self, i):
        src = sample(i)
        t, name = src.as_of, src.key["running"][0][1]
        q = lane("p", 930, minutes=12)
        q["admission"].update(dict.fromkeys(q["jobs"][:25], .25))
        q["jobs"] = q["jobs"][i:]
        a, b = bench.synthetic(4)
        for st, pid in ((a, "fleet"), (b, "other")):
            st.update(t=t, todo=[], shared_room=dict(cards=[[0, 40960, 40960, ""]], ng=1, jobs=[], nrun=0,
                                                     max_job_min=15, owners={"p": "p"}))
            st["share"].update(pool=pid, local_cuse={})
        a["todo"] = [q]
        a["running"] = [dict(project="p", name=name, root="r", queue="q", kind="queue", shared="fleet",
                             t0=t, t1=t + 15, gpus=[0], excl="gpu")]
        a["shared_room"].update(nrun=1, proj={"0": "p"},
                                jobs=[[t, t + 15, name, [0], [9216], 0, 1, 1, "gpu", None, 0, 0]])
        fc = bench.workload([a, b])[0]
        fc.key, fc.peer_versions = src.key, ()
        return fc

    def hosts(self, src):
        rows = []
        for h in ("a", "b"):
            listing = dict(project="p", root="r", jobs="q", pool="fleet", fc=h == "a")
            status = dict(host=h, t=src.as_of, shared_lists=[listing], shared_pools=["fleet"], running=[], waiting=[],
                          info=dict(gpus=[dict(i=0, uuid="GPU-" + h, name="GPU", total=40960, used=0)]))
            if h == "a":
                status.update(self.rt.status(self.w), todo=json.loads(src.key["todo"]))
                status["running"].append(dict(project="p", root="r", queue="q", name=src.key["running"][0][1],
                                              t0=src.as_of, t1=src.as_of + 15, gpus=[0], excl="gpu"))
            rows.append(dict(fixtures.host_entry(dict(id=h, worker_home="/sample/work"), status, now=src.as_of,
                                                pool_map={}), worker_up=True))
        return rows

    def test_twenty_live_frames(self):
        # 只控制管道交付时刻，每一档由真实求解器生成。每轮收到七天档后结束，立即接续最新输入。
        src = self.source(0)
        self.dispatch(src)
        frames = process._frames(src, lambda: False)
        for _ in range(4):
            self.proc._accept((self.proc.serial, *next(frames)))
            self.rt.poll(self.w)
        self.finish()
        edge = self.w.plan_meta["exact_until"]
        self.assertEqual(edge, START + 86400)
        last = None
        for i in range(1, 21):
            src = self.source(i)
            self.dispatch(src)
            if last != self.proc.serial:
                source = self.proc.request[1]
                frames = process._frames(source, lambda: False)
                last = self.proc.serial
            stage, pub, marks = next(frames)
            self.assertEqual(stage, (i - 1) % 5)
            self.proc._accept((last, stage, pub, marks))
            self.rt.poll(self.w)
            d = self.w.forecast_diag
            self.assertEqual(d["changed"], ["todo", "running", "shared.claims"])
            self.assertEqual(d["reason"], "changed")
            self.assertGreater(d["prev_age_s"], 0)
            self.assertEqual(d["request_seq"], last)
            self.assertGreaterEqual(self.w.plan_meta["exact_until"], edge)
            edge = self.w.plan_meta["exact_until"]
            hosts = self.hosts(src)
            raw = {h["id"]: h["status"] for h in hosts}
            self.assertTrue(any(j.get("run") for ln in self.w.plan["lanes"] for j in ln["jobs"]))
            visible = protocol.project(raw)["a"]["plan"]
            self.assertIn("aggregate", visible)
            self.assertFalse(any(j.get("run") for ln in visible["lanes"] for j in ln["jobs"]))
            selected = plan_view.hosts(hosts)
            self.assertEqual(len({plan_view.version(h["status"]) for h in selected}), 1)
            occ = overview.occupancy(selected, [], src.as_of)
            self.assertTrue(any(r["st"] == "plan" for r in occ["a"]))
            self.assertTrue(any(r["st"] == "far" for r in occ["pool:fleet"]))
            self.assertTrue(list(pool.timeline_plan("fleet", {h["id"]: h for h in selected})))
            if stage == 4:
                self.assertEqual(self.w.plan_meta["horizon_covered_s"], 604800)
                self.finish()


class StripTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self)
        self.hosts = [entry("node-a", 1, [], fc=False), entry("node-b", 2, [("first", 60)])]
        self.st = self.hosts[1]["status"]
        publish(self.hosts[1], aggregate([["proj", "pool", 1, 5]], {"proj": T + 500}), skew=0)
        self.st["plan_meta"]["precision"] = dict(far="bulk", far_complete=True)
        self.lane = self.st["plan"]["lanes"][0]
        self.job = self.lane["jobs"][0]
        self.version = plan_view.version(self.st)

    def check(self, reason=None):
        a, b = plan_view.hosts(self.hosts)
        st = b["status"]
        self.assertEqual(plan_view.version(a["status"]), plan_view.version(st))
        self.assertEqual(st["plan_meta"].get("aggregate_strip_reason"), reason)
        self.assertEqual(plan_view.version(st) == self.version, reason is None)
        self.assertEqual("aggregate" in st["plan"], reason is None)
        self.assertEqual(st["plan_meta"]["aggregate_complete"], reason is None)
        return st["plan"]["lanes"]

    def test_run_finished_restart_or_exclusive(self):
        self.job.update(run=True, attempt=1)
        self.assertFalse(self.check()[0]["jobs"])
        self.assertTrue(overview.occupancy(self.hosts, [], T)["pool"])
        actual = dict(self.job, root=self.lane["root"], queue=self.lane["queue"], project="proj")
        self.st["running"] = [actual]
        self.check()
        actual["attempt"] = 2
        self.check("run_restarted")
        actual.update(attempt=1, excl="host")
        self.check("run_excl_changed")
        self.job.pop("run")
        self.check("run_excl_changed")
        actual.update(excl="gpu")
        self.assertFalse(self.check()[0]["jobs"])

    def test_generation_loss_and_handoff(self):
        a, b = plan_view.hosts(self.hosts)
        self.assertEqual(a["status"]["plan_meta"]["aggregate_strip_reason"], "not_winner")
        self.assertEqual(plan_view.version(a["status"]), plan_view.version(b["status"]))
        self.lane.update(joint="batch", generation=1)
        self.st["shared_lists"][0].update(joint="batch", generation=2)
        self.check("joint_generation")
        raw = dict(plan=dict(self.st["plan"]))
        protocol.strip_aggregate(raw, self.st["plan_meta"], "handoff")
        self.assertNotEqual(plan_view.version(raw), self.version)
        self.assertFalse(plan_view._same_component(raw["plan_meta"], self.st["plan_meta"]))
        self.assertFalse(plan_view._same_component(dict(self.st["plan_meta"], planner_host="node-a"), self.st["plan_meta"]))

    def test_revocation_changes_component_version(self):
        self.st["job_limit_error"] = True
        self.check("job_policy")
        del self.st["job_limit_error"]
        self.st["plan_peers"] = {"node-a": {"key": "missing"}}
        self.check("peer_stale")
        del self.st["plan_peers"]
        self.lane["jobs"].append(self.job)
        self.check("duplicate")
        self.lane["jobs"].pop()
        self.lane["jobs"].append(dict(self.job, name="second"))
        self.check("conflict")
        self.lane["jobs"].pop()
        self.st["plan"].pop("aggregate")
        self.check("missing")


class ProgressInputTest(UnitBase, MediumTest):
    def test_real_worker_queue_completion(self):
        self.hosts.freeze(START)
        self.cards(40000)
        q, = self.hosts.queues({"batch": ["item-%d|true # vram=8 est_min=10" % i for i in range(6)]}, "sample")
        q["shared"] = "pool"
        state = Path(q["state"])
        state.mkdir(parents=True, exist_ok=True)
        pol = dict(self.m.POLICY, pool="pool", pool_hosts=[self.w.host], claim=[dict(pool="pool", projects=None)])
        self.w.queue_durs([q])
        def capture(i):
            now = START + i * 15
            job = running_entry("item-%d" % i, q["project"], ["GPU-a"], key=q["key"], t0=now)
            self.w.running[q["key"]] = dict(job, q=q)
            self.w.list_state([q])
            return self.m.forecast.build_forecast_input(self.w, [q], [], {}, now, pol)
        before = capture(0)
        (state / "item-0.done").touch()
        after = capture(1)
        self.assertNotEqual(before.key["todo"], after.key["todo"])
        self.assertTrue(_progress(before.key, after.key), runtime._plan_changes(before.key, after.key))
        self.w.running[q["key"]]["excl"] = "host"
        changed = self.m.forecast.build_forecast_input(self.w, [q], [], {}, START + 16, pol)
        self.assertFalse(_progress(after.key, changed.key))
