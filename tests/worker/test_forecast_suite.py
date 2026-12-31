"""从冻结输入、真实准入到多机发布的离线差分回归。"""
import ast
from collections import Counter, defaultdict
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from labmon import plan_view, worker
from tests import test_plan_view as plans
from tests.sizes import LargeTest, MediumTest, SmallTest
from tests.test_arch_ratchet import _resolve_import_node
from tests.worker import test_backlog as backlog
from tests.worker.helpers import UnitBase, gpu_info, running_entry
from tests.worker.test_sim_admit_parity import FirstDispatchMixin, NOW, _card, _run_job, _snap, _spec


class ForecastSuite(FirstDispatchMixin, UnitBase, MediumTest):
    def test_same_input_same_publication(self):
        w, fc = self.w, self.m.forecast
        self.hosts.freeze(NOW)
        self.cards(40000, 40000)
        q, = self.hosts.queues({"batch": ["item-a|true # vram=24 est_min=10", "item-b|true # vram=24 est_min=20"]}, "sample")
        q["shared"] = "pool"
        Path(q["state"]).mkdir(parents=True, exist_ok=True)
        w.queue_durs([q])
        pol = dict(self.m.POLICY, pool="pool", claim=[dict(pool="pool", projects=None)])
        data = fc.build_forecast_input(w, [q], [], {}, NOW, pol)
        snapshots = []
        with patch.object(fc, "_time") as clock:
            clock.monotonic.return_value = 1.0
            for _ in range(4):
                marks = dict(start=1.0, main=1.0, end=1.0, passes=0)
                result = fc.solve_forecast(data, marks)
                diag = fc._forecast_diag(None, data.key, w.plan, NOW, marks, False, result, w.host, data.peer_versions, 0)
                self.assertEqual(diag["jobs"], 2)
                self.assertEqual(fc._forecast_plan_key(data)[0], result["plan_key"])
                # 键含元组下标，保留其原始表示。发布字段按写出顺序比较。
                snapshots.append(json.dumps([result["plan"], repr(result["plan_key"]), diag, result["plan_meta"]]).encode())
        self.assertEqual(len(set(snapshots)), 1)

    def test_multihost_jitter(self):
        fc, t = self.m.forecast, backlog.T

        def solve(delta, prev=None):
            views = {"node-a": backlog.view((10 + delta / 60, 40), (10, 40)),
                     "node-b": backlog.view((10, 40), (10, 40))}
            for room in views.values():
                for card in room["cards"]:
                    card[2] -= 128
            views["node-a"]["cards"][0][2] += delta * 64
            lane = dict(key="batch", project="sample", since=t, par=8, hosts=list(views),
                        jobs=[backlog.row("item-%d" % i, 10, vram=36, excl="gpu") for i in range(83)])
            out, stuck = self.m.backlog_sched(t, [lane], views, prev_place=prev, use={"sample": 1 + delta * .001})
            self.assertFalse(stuck)
            info = {"batch": dict(project="sample", shared="pool")}
            return dict(t=t, lanes=self.w.plan_lanes([], out, stuck, info, {}))

        old = solve(0)
        self.assertEqual(len({(j["host"], tuple(j["gpus"])) for _, j in fc._future_jobs(old)}), 4)
        cold = fc._plan_drift(old, solve(1), self.w.host)
        self.assertGreater(cold["moved_host"] + cold["moved_gpu"], 0)
        for delta in (-1, 1):
            new = solve(delta, fc._prev_place(old, t))
            drift = fc._plan_drift(old, new, self.w.host)
            self.assertEqual((drift["common_jobs"], drift["moved_host"], drift["moved_gpu"]), (83, 0, 0))

    def test_admission_barrier_and_exclusive_reservation(self):
        pol = dict(self.m.POLICY, cap=600)
        snap = _snap([_card(), _card(1)], jobs=[_run_job("busy-a", ["G0"]), _run_job("busy-b", ["G1"])])
        other = _snap([_card()], jobs=[_run_job("busy-c", ["G0"], excl="gpu")])
        for age, dur, expected in [(10, 60, ["tail"]), (600, 60, []), (600, 10, ["tail"])]:
            with self.subTest(age=age, dur=dur):
                lanes = [dict(key=x["key"], project=x["project"], since=NOW - a, hosts=["node-a", "node-b"], jobs=[x])
                         for x, a in [(_spec("head", excl="gpu"), age), (_spec("tail", dur=dur), 1)]]
                live = deepcopy(snap)
                ran, waiting = self._admit(lanes, live, pol, shadow=lambda r: NOW + 1800)
                self.assertEqual(bool(waiting[0][2].get("barrier")), age >= 600)
                if age < 600:
                    self.assertEqual(live["holds"]["q:head"]["cards"], ["G0"])
                self.assertEqual(ran, expected)
                runner = self._dispatch(lanes, {"node-a": snap, "node-b": other}, pol)
                self.assertEqual([(j["name"], j["host"], j["gpus"]) for j in runner.out],
                                 [(j["name"], "node-a", [int(g[1:]) for g in j["gpus"]]) for j in live["jobs"][2:]])

    def test_authority_switch(self):
        for fc, age, offline, winner in [(True, 0, (), 2), (False, 0, (), 2), (True, 600, (), 1),
                                         (True, 0, ("node-b",), 1)]:
            a = plans.entry("node-a", 1, [("first", 60), ("extra", 180)], fc=fc)
            b = plans.entry("node-b", 2, [("second", 60)], fc=fc, age=age)
            for entries in ((a, b), (b, a)):
                selected = plan_view.protocol.project({e["id"]: e["status"] for e in entries}, offline=offline)
                self.assertEqual({s["plan_meta"]["plan_version"] for s in selected.values()}, {"version-%d" % winner})
                if not fc:
                    self.assertEqual({s["plan_meta"]["stale_reason"] for s in selected.values()}, {"no_fc"})
                jobs = [j for s in selected.values() for lane in s["plan"]["lanes"] for j in lane["jobs"]]
                self.assertEqual(jobs, (a if winner == 1 else b)["status"]["plan"]["lanes"][0]["jobs"])

    def test_tick_replay(self):
        # 三桶可合并，原来的四桶在下跌和恢复时都单独触发。
        self.replay(192, dict(cold=1, changed=1, periodic=14, hit=43, soft_throttled=2), 16)

    def test_tick_replay_capacity_boundary(self):
        self.replay(256, dict(cold=1, changed=4, periodic=14, hit=42), 19)

    def replay(self, drop, expected, count):
        w, fc = self.w, self.m.forecast
        self.hosts.freeze(NOW)
        self.cards(40000, 40000)
        w.running["live"] = running_entry("active", "sample", ["GPU-a"], key="live", t0=NOW, excl="gpu", est_min=15)
        w.running["long"] = running_entry("long", "sample", ["GPU-b"], key="long", t0=NOW, excl="gpu", est_min=47)
        reqs = [self.req(name="item-%d" % i, key="q%d" % i, project="sample", ngpu=1, vram=30, est_min=10) for i in range(6)]
        reasons = Counter()
        moved = compared = recomputed = 0
        # 每半分钟采一拍。第 15 分钟一项完成、另一项接卡，允许该拍重新分配。
        for tick in range(61):
            now = self.hosts.now() if not tick else self.hosts.advance(30)
            if tick == 30:
                w.running.pop("live")
                w.running["next"] = running_entry("next", "sample", ["GPU-a"], key="next", t0=now, excl="gpu", est_min=30)
                w.dep_idx["sample", "active"] = "done"
            reqs[0]["dur"] = 11 + (tick % 3) * .01
            w.info["gpus"][1]["free"] = 40000 - (drop if tick in (1, 31) else tick % 2 * 8)
            old = w.plan
            w.forecast([], reqs, {}, now, self.m.POLICY)
            diag = w.forecast_diag
            reasons[diag["reason"]] += 1
            recomputed += w.plan is not old
            self.assertFalse(diag["aborted"])
            if tick == 30:
                # 四桶回升触发重算后，换行恰好落在周期刷新点。
                self.assertEqual(diag["reason"], "periodic" if drop == 256 else "changed")
                self.assertIn("running", diag["changed"])
                self.assertEqual(w.plan["t"], now)
            elif tick:
                if drop == 256 and tick in (1, 2, 31, 32):
                    self.assertEqual(diag["reason"], "changed")
                    self.assertIn("capacity", diag["changed"])
                    self.assertTrue(diag["hard_changed"])
                else:
                    self.assertNotEqual(diag["reason"], "changed")
                drift = fc._plan_drift(old, w.plan, w.host)
                compared += drift["common_jobs"]
                moved += drift["moved_host"] + drift["moved_gpu"]
        self.assertEqual(compared, 59 * 6)
        self.assertEqual(moved, 0)
        self.assertEqual(reasons, expected)
        self.assertEqual(recomputed, count)

    def test_joint_physical_card_intervals(self):
        w, now = self.w, self.hosts.freeze(NOW)
        peer = self.hosts.worker("node-b")
        pol = dict(self.m.POLICY, pool="pool", claim=[dict(pool="pool", projects=None)])
        q, = self.hosts.queues({"batch": ["# labmon: par=4"] +
                                ["item-%d|true # vram=30 est_min=10 excl=gpu" % i for i in range(12)]}, "sample")
        q["shared"] = "pool"
        Path(q["state"]).mkdir(parents=True, exist_ok=True)
        states = {}
        with patch.object(self.m.pure, "backlog_host", return_value=w.host):
            for host in (peer, w):
                host.gp_ok = True
                host.info = gpu_info(host.host, 2, total_mb=40000)
                host.queue_durs([q])
                host.peer_st = states.copy()
                reqs = [host.prep(self.m.new_req("slot", f"slot-{i}", "local", f"private-{host.host}-{i}",
                                                 id=str(i), pid=1, ngpu=1, excl="gpu", vram=30, est_min=8, t=now), now, {})
                        for i in range(3)]
                host.forecast([q], reqs, {}, now, pol)
                host.write_status([q], [], {}, pol, {}, now)
                states[host.host] = json.loads(Path(host.p.status).read_text())
        projected = plan_view.protocol.project(states)
        cards = defaultdict(list)
        names = []
        for h, st in projected.items():
            self.assertEqual(st["plan_meta"]["plan_version"], states[w.host]["plan_meta"]["plan_version"])
            for lane in st["plan"]["lanes"]:
                for j in lane["jobs"]:
                    names.append(j["name"])
                    self.assertEqual(j["excl"], "gpu")
                    self.assertLess(j["t0"], j["t1"])
                    card, = j["gpus"]
                    cards[j.get("host", h), card].append((j["t0"], j["t1"]))
        self.assertCountEqual(names, [f"item-{i}" for i in range(12)] +
                              [f"private-{h}-{i}" for h in states for i in range(3)])
        self.assertEqual(set(cards), {(h, i) for h in states for i in range(2)})
        for rows in cards.values():
            rows.sort()
            for previous, following in zip(rows, rows[1:]):
                self.assertLessEqual(previous[1], following[0])


_FORECAST_LAYERS = (
    "base res_index wake frontier rate snapshot windows room keys input pool.peer pool.placement "
    "pool.dispatch pool.bulk fluid pool engine passes collect result protocol solvers.exact "
    "solvers.indexed solvers.hybrid solvers process runtime"
).split()


class ForecastImports(LargeTest):
    def test_independent_imports(self):
        # 每个子模块都作为新解释器的首个导入，避免已加载的包掩盖循环依赖。
        for name in _FORECAST_LAYERS:
            with self.subTest(module=name):
                proc = subprocess.run(
                    [sys.executable, "-EBS", "-c", f"import labmon.worker.forecast.{name}"],
                    cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=10)
                self.assertEqual(proc.returncode, 0, proc.stderr)


class ForecastModules(SmallTest):
    def test_layers_and_exports(self):
        root = Path(worker.forecast.__file__).parent
        order = _FORECAST_LAYERS + [""]
        self.assertFalse(list(root.parent.glob("forecast*.py")))
        files = {".".join(p.relative_to(root).with_suffix("").parts if p.stem != "__init__"
                           else p.parent.relative_to(root).parts): p for p in root.rglob("*.py")}
        self.assertEqual(set(files), set(order))
        prefix = worker.forecast.__name__
        modules = {(prefix + "." + name).rstrip(".") for name in order} | {"labmon.worker.core"}
        seen = set()
        for name in order:
            mod = (prefix + "." + name).rstrip(".")
            parts = mod.split(".") if files[name].stem == "__init__" else mod.split(".")[:-1]
            tree = ast.parse(files[name].read_text(), feature_version=(3, 8))
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    deps = _resolve_import_node(node, pkg_parts=parts, known_mods=modules, mod=mod)
                    self.assertLessEqual(deps, seen, name)
                    self.assertNotIn("Worker", [a.name for a in node.names])
                if name not in ("input", "result", "runtime") and isinstance(node, (ast.Name, ast.arg, ast.Attribute)):
                    symbol = node.id if isinstance(node, ast.Name) else node.arg if isinstance(node, ast.arg) else node.attr
                    self.assertNotIn(symbol, ("Worker", "worker"))
            seen.add(mod)
        fc = worker.forecast
        self.assertIs(fc.pool._Bulk, fc.fluid._Bulk)
        self.assertTrue(issubclass(fc.fluid._Bulk, fc.pool.placement._Placement))
        self.assertIs(fc.result._ForecastRun, fc.passes._ForecastRun)
        self.assertIs(fc.result._prefix, fc.passes._prefix)
        exports = """FLUID_ENABLED RESERVE_REUSE ROOM_JOB SIM_ADMIT_SIMPLIFICATIONS ForecastMixin
                     _RoomHost _apply_ext_reg _apply_sim_gates _build_ext_reg _cut_bar_retry _ps_dur_info _ps_factor
                     _ps_util_factor _resolve_model_dur backlog_group backlog_next backlog_sched card_cap_allowed
                     comp_fc dur_on host_can_hold host_ready_wait pool_cands room_key room_run_snap shared_room
                     sim_snapshot simulate spec_key uwin_stale_card_cap""".split()
        for name in exports:
            self.assertIn(name, worker.__all__)
            self.assertIs(getattr(worker, name), getattr(fc, name))
        for name in ("ForecastInput build_forecast_input solve_forecast status_plan FORECAST_SOFT_MIN_S STICKY_NEAR_S "
                     "STICKY_FAR_S ETA_PLAN_STEP_S RUN_TOT_PLAN_STEP_M RAM_PLAN_STEP_GB CPU_PLAN_STEP VRAM_PLAN_STEP_MB "
                     "HIST_SHARE_PLAN_STEP_H SPEC_ID lane_end _BacklogRunner _SimRunner _ForecastRun").split():
            self.assertTrue(hasattr(fc, name), name)
        with patch.object(worker, "FLUID_ENABLED", False):
            self.assertFalse(fc.engine.FLUID_ENABLED)
            self.assertFalse(fc.pool.FLUID_ENABLED)
        for name, mod in [("FORECAST_PROCESS", fc.process), ("FORECAST_WAKE_INDEX", fc.wake), ("FORECAST_FRONTIER", fc.frontier)]:
            with patch.object(worker, name, False):
                self.assertIs(getattr(mod, name), False)
