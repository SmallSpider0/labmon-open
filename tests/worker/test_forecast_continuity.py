"""繁忙池连续换行时的发布、采集与时间线。全部输入由合成清单构造。"""
import json
from copy import copy
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

from labmon import diag, overview, plan_view, pool
from labmon.worker import plan_view as protocol, queue
from labmon.worker.forecast import process, runtime
from labmon.worker.forecast.input import _anchor_room, _inventory, _peer_controls
from labmon.worker.forecast.keys import _control_change
from labmon.worker.forecast.protocol import PlanResult, SolverDiagnostics
from tests import fixtures
from tests.sizes import MediumTest
from tests.test_overview_far_agg import aggregate, publish
from tests.test_plan_view import T, entry
from tests.worker.helpers import UnitBase, running_entry
from tests.worker.test_forecast_hybrid import lane, summary, workload
from tools import forecast_bench as bench

START = 1000000
KEY = queue.qslug("r", "q")
FIELDS = "plan plan_meta plan_key starts ends gang_eta shq shv plan_index plan_peers _plan_anchors".split()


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
        self.set_process()

    def set_process(self):
        with patch.object(process.ForecastProcess, "_supervise", return_value=None):
            self.proc = self.rt.process = process.ForecastProcess()
            self.proc.thread.join()
        self.addCleanup(self.rt.close)

    def dispatch(self, src):
        self.now = src.as_of
        t = monotonic()
        self.rt._dispatch(self.w, src, dict(start=t, solve=t, key=src.key), {})

    def deliver(self, stage, depth, full=True, state="refining"):
        src, _, serial = self.rt.pending
        result = publication(src, depth, full, state == "complete")
        marks = dict(start=monotonic(), passes=1, partial=state != "complete", final=state != "refining",
                     state=state, horizon_covered_s=depth)
        self.proc._accept((serial, stage, result, marks))
        return self.rt.poll(self.w, self.now)

    def finish(self, state="exhausted"):
        self.proc._accept((self.proc.serial, None, None, state))
        return self.rt.poll(self.w, self.now)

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
            # 旧版恰好满 120 秒，首档当场发布，后续各档都扩窗。
            self.assertTrue(self.deliver(stage, depth, state="complete" if stage == 5 else "refining"))
            self.assertEqual(self.w.plan_meta["exact_until"], src.as_of + depth)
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
        self.assertIsNone(_control_change(initial, key(dict(room, nrun=0, jobs=[], proj={}))))
        self.assertIsNone(_control_change(initial, key(dict(room, priv_key="new"))))
        room["jobs"][0][8] = "host"
        self.assertIsNone(_control_change(initial, key(room)))

    def test_one_candidate_and_absolute_grace(self):
        self.dispatch(sample(0))
        self.deliver(3, 86400)
        self.finish()
        original = self.rt.published.copy()
        for i in range(1, 8):
            self.dispatch(sample(i))
            self.assertFalse(self.deliver(1, 3600))
            self.assertFalse(self.deliver(2, 172800, False))
            self.assertTrue(self.rt.candidate[1]["plan_meta"]["aggregate_complete"])
            for k in FIELDS:
                self.assertIs(self.rt.published[k], original[k])
            self.assertFalse(self.finish("timeout"))
            self.assertEqual(self.w.forecast_diag["state"], "timeout")
        # 第八次采样已到期，立即整版释放仍有效的最佳候选，不等新请求终态。
        candidate = self.rt.candidate[1]
        self.dispatch(sample(8))
        for k in FIELDS:
            self.assertIs(self.rt.published[k], candidate[k])
        self.assertEqual(self.w.plan["t"], START + 105)
        self.assertEqual(self.w.plan_meta["exact_until"], START + 105 + 3600)
        self.assertEqual(self.w.forecast_diag["decision"], "expired")
        self.assertTrue(self.deliver(1, 3600))
        self.assertFalse(self.deliver(2, 172800, False))
        self.assertFalse(self.finish("timeout"))
        self.assertEqual(self.w.plan_meta["exact_until"], START + 120 + 3600)
        self.assertIsNone(self.rt.candidate)
        self.assertEqual(self.w.forecast_diag["decision"], "retained")
        self.dispatch(sample(9, policy=2))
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
                  dict(gate=True), dict(empty=True, todo="[]", running=(), shared=()))
        for i, changes in enumerate(events, 2):
            serial = self.proc.serial
            self.dispatch(sample(i * 2, **changes))
            self.assertGreater(self.proc.serial, serial)
            self.assertTrue(self.deliver(0, 1800, False))
            self.assertTrue(self.w.forecast_diag["preempted"])
            self.assertEqual(self.w.forecast_diag["preempted_stage"], 4)
            self.assertIn(self.w.forecast_diag["preempt_reason"], ("policy", "planner", "job_limits", "gate", "empty"))
            self.proc._accept((serial, 4, publication(sample(0), 604800), {}))
            self.assertFalse(self.rt.poll(self.w, self.now))
            self.assertEqual(self.w.plan_meta["horizon_covered_s"], 1800)
            self.dispatch(sample(i * 2 + 1))
            self.deliver(3, 86400)

    def test_deferred_loop(self):
        a, b, c = sample(0), sample(1), sample(2)
        self.dispatch(a)
        self.deliver(3, 86400)
        self.finish()
        self.dispatch(b)
        self.dispatch(c)
        for mode in ("hit", "soft_throttled"):
            a.as_of, a.reuse = c.as_of + 1, mode
            self.dispatch(a)
            self.assertIs(self.rt.deferred[0], c)
        self.finish()
        self.assertIs(self.proc.request[1], c)
        self.dispatch(sample(3))
        c.reuse = "hit"
        self.dispatch(c)
        self.assertIsNone(self.rt.deferred)

    def test_failed_child_refreshes_request(self):
        self.dispatch(sample(0))
        self.deliver(3, 86400)
        self.proc.faulted = True
        self.dispatch(sample(1))
        self.assertEqual(self.proc.serial, 2)
        self.assertEqual(self.rt.pending[1]["trigger"]["preempt_reason"], "fault")
        self.assertFalse(self.deliver(0, 0))
        self.assertEqual(self.w.plan["t"], START)

    def test_exact_expiry_on_idle_poll(self):
        for age in (119.999, 120, 120.001):
            self.dispatch(sample(0))
            self.deliver(3, 86400)
            self.finish()
            self.dispatch(sample(1))
            self.assertFalse(self.deliver(1, 3600))
            serial = self.proc.serial
            self.assertEqual(self.rt.poll(self.w, START + age), age >= 120)
            self.assertEqual(self.w.plan["t"], START + (15 if age >= 120 else 0))
            self.assertEqual(self.proc.serial, serial)
            self.finish()
            self.rt.reset()
            self.set_process()

    def test_depth_and_zero_coverage(self):
        self.dispatch(sample(0))
        self.deliver(3, 86400)
        self.finish()
        self.dispatch(sample(1))
        self.assertFalse(self.deliver(0, 0))
        self.assertIsNone(self.rt.candidate)
        self.assertFalse(self.deliver(1, 86399))
        self.assertEqual(self.w.plan_meta["horizon_covered_s"], 86400)
        self.assertTrue(self.deliver(2, 86400))
        self.assertFalse(self.deliver(3, 604800, False))
        self.assertTrue(self.deliver(4, 3600, state="complete"))

    def test_deadline_and_delayed_terminal(self):
        self.dispatch(sample(0))
        self.deliver(3, 86400)
        self.finish()
        self.dispatch(sample(1))
        self.deliver(1, 3600)
        for i in range(2, 9):
            self.dispatch(sample(i))
            self.assertEqual(self.proc.serial, 2)
        self.assertEqual(self.w.plan["t"], START + 15)
        self.assertEqual(self.w.forecast_diag["decision"], "expired")
        self.assertEqual(self.w.forecast_diag["state"], "refining")
        self.dispatch(sample(9))
        self.assertEqual(self.proc.serial, 3)
        self.assertEqual(self.rt.pending[1]["trigger"]["preempt_reason"], "expired")
        self.assertEqual(self.w.forecast_diag["decision"], "expired")
        self.assertEqual(self.w.plan["t"], START + 15)
        self.proc._accept((3, 2, publication(sample(9), 43200),
                           dict(start=monotonic(), partial=True, final=False, passes=1)))
        self.proc._accept((3, None, None, "exhausted"))
        self.assertTrue(self.rt.poll(self.w, self.now))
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
            self.rt.poll(self.w, self.now)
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
            # 两个采样间可收到多帧，三次采样跑完五档，旧版在交接时仍有效。
            expected = (1, 3, 4)[(i - 1) % 3]
            if expected != 4:
                self.proc._accept((last, *next(frames)))
                self.rt.poll(self.w, self.now)
                self.assertGreaterEqual(self.w.plan_meta["exact_until"], edge)
            stage, pub, marks = next(frames)
            self.assertEqual(stage, expected)
            self.proc._accept((last, stage, pub, marks))
            self.rt.poll(self.w, self.now)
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

    def test_soft_reuse_and_complete(self):
        src = sample(0, ext_cpu=False)
        self.dispatch(src)
        self.deliver(3, 43200, False)
        self.finish()
        prior = self.w.plan
        refresh = sample(0, ext_cpu=True)
        refresh.as_of += 16
        self.dispatch(refresh)
        serial = self.proc.serial
        self.assertFalse(self.deliver(0, 1800))
        self.assertIs(self.w.plan, prior)
        for i, reuse in enumerate(("hit", "soft_throttled"), 2):
            src.as_of, src.reuse = START + 16 * i, reuse
            self.dispatch(src)
            self.assertEqual(self.proc.serial, serial)
            self.assertIsNone(self.rt.deferred)
            self.assertIs(self.w.plan, prior)
        self.assertTrue(self.deliver(1, 3600, state="complete"))
        self.assertTrue(self.w.plan_meta["complete"])

    def test_latest_expanded_estimate_and_expired_candidate(self):
        self.dispatch(sample(0, live_ram=0))
        self.deliver(3, 86400)
        self.finish()
        self.dispatch(sample(1, live_ram=1))
        self.assertFalse(self.deliver(0, 1800))
        original = self.w.plan
        src = sample(1, live_ram=2)
        src.as_of += 15
        self.dispatch(src)
        self.assertIs(self.rt.deferred[0], src)
        self.finish()
        self.assertIs(self.proc.request[1], src)
        late = sample(1, live_ram=3)
        late.as_of += 120
        self.dispatch(late)
        self.assertIs(self.w.plan, original)
        self.assertIsNone(self.rt.candidate)
        self.assertTrue(self.deliver(1, 3600))
        self.assertEqual(self.w.plan["t"], src.as_of)

    def test_twenty_combined_frames(self):
        def noisy(i):
            flip = i % 2
            return sample(i, pool_ledgers=({}, {"p": ({}, [(i, flip)], [])}), peer_share=((i, flip),),
                          peer_wait=(i,), stale_cap_cards=(flip,), cards=(flip,), shut=flip,
                          bindings={"q": dict(moves={"a": flip})}, joint_wait=(i,), par_level=(i,),
                          fit=(flip,), ext_cpu=flip, dep_idx=((i, flip),), durs=(i,), eta=(i,),
                          wait=(), peer_ends=((), ()), **capacity(i))

        self.dispatch(noisy(0))
        edge, serial = 0, self.proc.serial
        for i in range(1, 21):
            src = noisy(i)
            todo = json.loads(src.key["todo"])
            todo[0]["jobs"] += ["extra%d" % j for j in range(i)]
            src.key["todo"] = json.dumps(todo)
            self.dispatch(src)
            self.assertEqual(self.proc.serial, serial)
            for stage in ((0, 1), (2, 3), (4,))[(i - 1) % 3]:
                self.deliver(stage, (1800, 3600, 43200, 86400, 604800)[stage])
                self.assertGreaterEqual(self.w.plan_meta["exact_until"], edge)
                if stage == 3:
                    self.assertEqual(self.w.forecast_diag["horizon_covered_s"], 86400)
            self.assertGreaterEqual(self.w.plan_meta["exact_until"], edge)
            self.assertEqual(self.w.forecast_diag["refinement"], stage)
            edge = self.w.plan_meta["exact_until"]
            if stage == 4:
                self.assertEqual(self.w.plan_meta["horizon_covered_s"], 604800)
                self.finish()
                serial += 1
                self.assertIs(self.proc.request[1], src)

    def test_inventory_survives_unknown(self):
        a = dict(i=0, uuid="a")
        b = dict(i=1, uuid="b")
        for peer in (True, False):
            def tick(info):
                inv = _inventory(info)
                self.dispatch(sample(0, **(dict(peer_inventory={"b": inv}) if peer else dict(inventory=inv))))
            tick(dict(gpus=[a]))
            serial = self.proc.serial
            for u in (89, 91, 87, 84):
                tick(dict(gpus=[dict(a, util=u)]))
            for failure in (dict(gpus_stale=True), dict(gpu_error="query"), dict(gpu_procs_ok=False)):
                tick(dict(gpus=[], **failure))
            self.assertEqual(self.proc.serial, serial)
            for cards in ([a, b], [b], [dict(b, i=0)], [a], []):
                tick(dict(gpus=cards))
                serial += 1
                self.assertEqual(self.proc.serial, serial)
            self.finish()

    def test_reuse_deadline_and_return_from_hard_change(self):
        src = sample(0, ext_cpu=False)
        self.dispatch(src)
        self.deliver(3, 86400)
        self.finish()
        self.dispatch(sample(0, ext_cpu=True))
        src.reuse = "hit"
        src.as_of += 119
        self.dispatch(src)
        self.assertEqual(self.proc.serial, 2)
        src.as_of += 1
        self.dispatch(src)
        self.assertIsNone(self.rt.pending)
        self.assertEqual(self.w.forecast_diag["state"], "timeout")
        self.dispatch(sample(0, policy=2, ext_cpu=False))
        self.dispatch(src)
        self.assertIsNone(self.rt.pending)
        self.assertEqual(self.w.forecast_diag["state"], "cancelled")
        self.assertIsNone(self.rt.candidate)


def capacity(step, peer=False):
    if not peer:
        return dict(capacity=(10, 20, 30, (("a", 100 - step), ("b", 90))))
    room = dict(cards=[[0, 200, 100 - step, ""]], jobs=[], cpu=20, mem=[30, 2, 50])
    return shared_room(room)


def shared_room(room):
    return dict(shared=((KEY, "a", None, (), (("b", True, json.dumps(room) if room else None),)),))


class ProgressTest(MediumTest):
    def test_capacity_limits_and_fit(self):
        old = sample(0, ext_cpu=False, limits=(1,), **capacity(0)).key
        for i in range(1, 6):
            new = dict(old, **capacity(i))
            self.assertEqual(runtime._same_events(new, old), i < 4)
            self.assertIsNone(_control_change(old, dict(new, ext_cpu=True)))
        for changed in ((), (("b", 90), ("a", 100)), (("c", 100),)):
            self.assertIsNone(_control_change(old, dict(old, capacity=(10, 20, 30, changed))))
        self.assertIsNone(_control_change(old, dict(old, fit=(False,))))
        for change in (dict(limits=(2,)), dict(job_limits=(2,)), dict(gate=True), dict(disk_gate=True)):
            self.assertTrue(_control_change(old, dict(old, ext_cpu=True, **change)))

    def test_peer_borrowing_gate_ignores_elapsed_time(self):
        def controls(reason):
            return {"peer_controls": {"b": _peer_controls(dict(guest=dict(block=reason)))}}
        old = controls("冷却 1 分钟")
        self.assertIsNone(_control_change(old, controls("冷却 2 分钟")))
        self.assertEqual(_control_change(old, controls(None)), "peer_controls")

    def test_peer_capacity_and_gates(self):
        old = sample(0, **capacity(0, True)).key
        room = json.loads(old["shared"][0][-1][0][-1])
        def changes(view):
            return dict(old, **shared_room(view))
        for i in range(1, 6):
            new = changes(dict(room, mem=[30 + i, 2, 50], cpu=20 - i))
            self.assertEqual(runtime._same_events(new, old), i < 4)
            self.assertIsNone(_control_change(old, new))
        self.assertIsNone(_control_change(old, changes(dict(room, ocpu=True))))
        for change in (dict(cpu=None), dict(cap=10), dict(gate=True), dict(cards=[]),
                       dict(mem=[30, 3, 50]), dict(cards=[[0, 200, 100, "o"]])):
            self.assertIsNone(_control_change(old, changes(dict(room, **change))))
        self.assertIsNone(_control_change(old, changes(None)))

    def test_peer_retry_exclusive_and_clock(self):
        from labmon.worker.forecast.snapshot import room_key
        def key(attempt=1, t=START, mode="gpu", cpu=0, limit=10):
            row = [t, START + 300, "item", [0], [128], 0, 1, 1, mode, None, 0, 0]
            view = dict(cards=[], nrun=1, jobs=[row], proj={"0": "p"}, ocpu=cpu,
                        run_clocks={"0": dict(timeout_min=limit)})
            live = [dict(project="p", name="item", attempt=attempt, t0=t)]
            anchored = _anchor_room("b", view, live, {}, {}, START)
            return sample(0, **shared_room(json.loads(room_key(anchored)))).key
        self.assertIsNone(_control_change(key(), key(cpu=2)))
        for changed in (key(2), key(t=START + 1), key(mode="host"), key(limit=11)):
            self.assertIsNone(_control_change(key(), changed))
        self.assertIsNone(_control_change(key(mode="host"), key(mode="host", cpu=2)))

    def test_derived_policy(self):
        policy = dict(claim=[dict(pool="p", max_job_min=5)])
        old = sample(0, policy=json.loads(json.dumps(policy))).key
        policy.update(external_contended=True, trial_serial=["p"])
        policy["claim"][0].update(trial_serial=["p"])
        self.assertIsNone(_control_change(old, dict(old, policy=json.loads(json.dumps(policy)))))
        policy["claim"][0].update(max_job_min=4)
        self.assertEqual(_control_change(old, dict(old, policy=json.loads(json.dumps(policy)))), "policy")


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
    def test_joint_control_converges_after_direct_edit(self):
        self.prepare_chain(3)
        q = dict(self.q, joint={"id": KEY}, generation=3, key=KEY)
        path = Path(q["jobs_path"])
        base = path.read_text().splitlines()
        extended = base + ["extra|true # vram=8"]
        consumers = {}

        def read(host):
            # 各消费者只共享文件，分别保留清单缓存。新主机从空缓存开始。
            if host not in consumers:
                consumers[host] = copy(self.w), q.copy()
            w, local = consumers[host]
            w.qlists = w._queue_lists([local])
            w.list_state([local])
            return w.todo[0]

        def accepts(old, new):
            evidence = {}
            versions = protocol.joint_versions([dict(todo=[new])], evidence)
            src = dict(old, par=1, deps={}, admission=dict.fromkeys(old["jobs"], 1), known_short=True)
            agg = summary(workload([src], cards=1))
            self.assertLess(len(json.dumps(agg["joint"][KEY][2])), 100)
            return protocol._summary_valid(dict(plan=dict(aggregate=agg)), versions, evidence, set())

        for changed in (base[::-1] + extended[-1:], base + ["extra|true # vram=16"], extended[1:], base):
            with self.subTest(changed=changed):
                consumers.clear()
                path.write_text("\n".join(base))
                short = read("a")
                read("b")
                path.write_text("\n".join(extended))
                long = read("b")
                self.assertEqual(long["ctl"], read("cold")["ctl"])
                self.assertTrue(accepts(short, long))
                path.write_text("\n".join(changed))
                a, b, cold = map(read, ("a", "b", "restart"))
                self.assertEqual(a["ctl"], b["ctl"])
                self.assertEqual(a["ctl"], cold["ctl"])
                self.assertFalse(accepts(long, a))
                self.assertTrue(accepts(a, b))
                self.assertTrue(accepts(b, cold))
                self.assertTrue(accepts(cold, read("a")))
                # 经操作入口写回相同正文，标记仍要换代。随后追加不再撤销。
                self.m.ops._edit_list(path, "\n".join(changed), q["state"])
                edited = read("b")
                self.assertFalse(accepts(b, edited))
                self.assertEqual(edited["ctl"], read("a")["ctl"])
                path.write_text("\n".join(changed + ["last|true"]))
                appended = read("new")
                self.assertEqual(appended["ctl"], read("b")["ctl"])
                self.assertTrue(accepts(edited, appended))

    def test_raw_control_and_trusted_empty(self):
        self.prepare_chain(3)
        w, q = self.w, self.q
        path = Path(q["jobs_path"])
        rt, proc = self.start_runtime()

        def tick(reason=None):
            number = proc.serial
            w.requests([q], False, self.pol)
            w.queue_durs([q])
            w.list_state([q])
            src = self.m.forecast.build_forecast_input(w, [q], [], {}, START, self.pol)
            rt._dispatch(w, src, dict(key=src.key, start=monotonic(), solve=monotonic()), {})
            self.assertEqual(proc.serial, number + int(reason is not None or not number))
            if reason:
                self.assertEqual(rt.pending[1]["trigger"]["preempt_reason"], reason)

        rows = path.read_text().splitlines()
        tick()
        rows.append("extra|true # vram=8")
        path.write_text("\n".join(rows))
        tick()
        with patch.object(self.m.common, "read", return_value=None):
            tick()
        tick()
        for suffix in (" after=item-0", " afterany=item-0", " excl=host", " ram=32", " gpu=2"):
            rows[-1] = "extra|true #" + suffix
            path.write_text("\n".join(rows))
            tick("controls")
        # 两轮之间删后原样补回，清单内容相同，操作标记仍须换代。
        self.m.ops._edit_list(path, "\n".join(rows[:-1]), q["state"])
        path.write_text("\n".join(rows))
        tick("controls")
        rows.reverse()
        path.write_text("\n".join(rows))
        tick("controls")
        path.write_text("\n".join(rows[1:]))
        tick("controls")
        (self.state / "paused").touch()
        tick("controls")
        (self.state / "paused").unlink()
        tick("controls")
        (self.state / ".labmon-retries.json").write_text(json.dumps(dict(seq=1, jobs={"item-0": 1})))
        tick("controls")
        for i in range(3):
            (self.state / ("item-%s.done" % i)).touch()
        tick("empty")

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
        self.assertIsNone(_control_change(before.key, after.key), runtime._plan_changes(before.key, after.key))
        self.w.running[q["key"]]["excl"] = "host"
        changed = self.m.forecast.build_forecast_input(self.w, [q], [], {}, START + 16, pol)
        self.assertIsNone(_control_change(after.key, changed.key))

    def test_cpu_exclusive_and_quota(self):
        self.hosts.freeze(START)
        self.cards(40000)
        self.w.info.update(cpu_quota=32, mem=dict(limit=128, anon=10))
        self.w.cpu_n = 2
        def snapshot(cpu):
            self.w.other["cpu"] = cpu
            return self.m.forecast.build_forecast_input(self.w, [], [req], {}, START, self.m.POLICY).key
        for mode in (None, "host"):
            req = self.req(ngpu=1, vram=80, est_min=10, excl=mode)
            low, high = snapshot(self.m.VOID_CPU), snapshot(self.m.VOID_CPU + .1)
            self.assertNotEqual(low["ext_cpu"], high["ext_cpu"])
            self.assertEqual(low["fit"] != high["fit"], mode == "host")
            self.assertIsNone(_control_change(low, high))
        self.w._mem_quota_gb = 127
        quota = snapshot(self.m.VOID_CPU + .1)
        self.assertNotEqual(quota["limits"], high["limits"])
        self.assertTrue(_control_change(high, quota))
        self.w._vram_quota_gb = 39
        self.assertTrue(_control_change(quota, snapshot(self.m.VOID_CPU + .1)))

    def prepare_chain(self, count, *, exclusive=False):
        self.hosts.freeze(START)
        lines = ["item-%d|true # vram=8 est_min=60" % i + (" after=item-%d" % (i - 1) if 0 < i < min(24, count - 2) else "")
                 for i in range(count)]
        if exclusive:
            lines[-1] += " excl=host"
        self.q, = self.hosts.queues({"batch": lines}, "sample")
        self.q["shared"] = "fleet"
        self.state = Path(self.q["state"])
        self.state.mkdir(parents=True, exist_ok=True)
        self.pol = dict(self.m.POLICY, pool="fleet", pool_hosts=["t", "z"], claim=[dict(pool="fleet", projects=None)])
        self.w.cpu_n = 2
        self.w.info.update(cpu_quota=32)

    def capture(self, i):
        w, q = self.w, self.q
        now, noise = START + i * 16, i % 2
        self.hosts.freeze(now)
        self.cards(39000 - 80 * noise)
        w.other["cpu"] = self.m.VOID_CPU + .6 * noise
        w.info["mem"] = dict(limit=128, anon=10 + 2 * noise)
        if i:
            (self.state / ("item-%d.done" % (i - 1))).touch()
        name = "item-%d" % i
        (self.state / "current").write_text("%s 1 1970-01-12 13:46:40 t a1\n" % name)
        job = running_entry(name, q["project"], ["GPU-a"], key=q["key"], t0=now)
        w.running[q["key"]] = dict(job, q=q, attempt=1, use=dict(t=now, vram_by={"GPU-a": 512}))
        listing = dict(project=q["project"], root=q["root"], jobs=q["jobs"], pool="fleet", take=True)
        room = dict(cards=[[0, 40000, 38000 - noise * 80, ""]], jobs=[], ng=1, nrun=0,
                    cpu=16 - noise, mem=[60 - 2 * noise, 2, 64], ocpu=w.other["cpu"])
        other = "peer-%d" % i
        room.update(nrun=1, proj={"0": "p"}, jobs=[[now, now + 16, other, [0], [128], 0, 1, 1, "gpu", None, 0, 0]])
        w.peer_t = now
        w.peer_st = {"z": dict(t=now, shared_pools=["fleet"], caps=list(self.m.CAPS), shared_room=room,
                               running=[dict(project="p", name=other, t0=now, attempt=1)],
                               shared_lists=[listing], share=dict(pool="fleet"))}
        w.queue_durs([q])
        w.dep_state([q], now)
        return self.m.forecast.build_forecast_input(w, [q], [], {}, now, self.pol)

    def test_last_dependency_clears_index(self):
        self.prepare_chain(4)
        first, old, new = (self.capture(i) for i in range(3))
        self.assertEqual(dict(first.key["dep_idx"])["sample", "item-0"], "pending")
        self.assertEqual(dict(old.key["dep_idx"])["sample", "item-0"], "done")
        self.assertIsNone(_control_change(first.key, old.key))
        self.assertFalse(new.key["dep_idx"])
        self.assertIsNone(_control_change(old.key, new.key), runtime._plan_changes(old.key, new.key))

    def start_runtime(self):
        rt = self.w._forecast_runtime
        with patch.object(process.ForecastProcess, "_supervise", return_value=None):
            proc = rt.process = process.ForecastProcess()
            proc.thread.join()
        self.addCleanup(rt.close)
        return rt, proc

    def test_pending_host_exclusive_recalculates_without_preemption(self):
        self.prepare_chain(2, exclusive=True)
        boundary = self.capture(0)

        def snapshot(cpu):
            self.w.peer_st["z"]["shared_room"]["ocpu"] = cpu
            return self.m.forecast.build_forecast_input(self.w, [self.q], [], {}, START, self.pol)

        low, high = snapshot(self.m.VOID_CPU - .1), snapshot(self.m.VOID_CPU + .1)
        # 两机都有在跑任务，试放始终失败。只有同伴的整机独占门控翻转。
        self.assertIsNone(_control_change(low.key, high.key))
        self.assertIsNone(_control_change(high.key, low.key))
        self.assertEqual(low.key["fit"], (False, False, False, False))
        self.assertEqual(high.key["fit"], (False, False, False, True))
        for src in (snapshot(None), boundary):
            self.assertIsNone(_control_change(low.key, src.key))
        rt, proc = self.start_runtime()
        for src, serial in ((low, 1), (boundary, 1), (high, 1)):
            rt._dispatch(self.w, src, dict(start=monotonic(), solve=monotonic(), key=src.key), {})
            self.assertEqual(proc.serial, serial)

    def test_busy_pool_dependency_progress_keeps_deep_plan(self):
        self.prepare_chain(256)
        rt, proc = self.start_runtime()
        edge = 0
        for i in range(21):
            fc = self.capture(i)
            self.assertFalse(fc.reuse)
            self.assertTrue(fc.key["shared"][0][3])
            self.assertTrue(fc.key["shared"][0][4])
            if i:
                self.assertNotEqual(fc.key["ext_cpu"], prior["ext_cpu"])
                self.assertTrue(all(x != y for x, y in zip(fc.key["capacity"][1:], prior["capacity"][1:])))
                self.assertNotEqual(fc.key["shared"][0][3], prior["shared"][0][3])
                self.assertNotEqual(fc.key["shared"][0][4], prior["shared"][0][4])
                self.assertNotEqual(fc.key["dep_idx"], prior["dep_idx"])
                self.assertIsNone(_control_change(prior, fc.key), runtime._plan_changes(prior, fc.key))
            prior = fc.key
            rt._dispatch(self.w, fc, dict(start=monotonic(), solve=monotonic(), key=fc.key), {})
            self.assertEqual(proc.serial, 1 if not i else 2 + (i - 1) // 3)
            stages = (2,) if i == 0 else ((0, 1), (2, 3), (4,))[(i - 1) % 3]
            src = rt.pending[0]
            for stage in stages:
                depth = (1800, 3600, 43200, 86400, 604800)[stage]
                data = publication(src, depth)
                data["plan_meta"].update(planner_host="t", input_versions={"t": src.as_of})
                marks = dict(start=monotonic(), passes=1, partial=True, final=False, state="refining")
                proc._accept((proc.serial, stage, data, marks))
                rt.poll(self.w, fc.as_of)
                meta = self.w.plan_meta
                self.assertGreaterEqual(meta["exact_until"], edge)
                edge = meta["exact_until"]
                self.assertGreaterEqual(meta["horizon_covered_s"], 43200)
                if stage >= 3:
                    self.assertGreaterEqual(meta["horizon_covered_s"], depth)
                entry = dict(id="t", status=dict(rt.status(self.w), t=fc.as_of, running=[], waiting=[]))
                visible, = plan_view.hosts([entry])
                self.assertEqual(overview.occ_meta(visible, [])["near_end"], edge)
            if not i or stage == 4:
                proc._accept((proc.serial, None, None, "exhausted"))
                rt.poll(self.w, fc.as_of)
