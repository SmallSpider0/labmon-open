"""静态选择、共用预算、回退与真准入隔离。"""
import os
import time
from unittest.mock import Mock, patch

from labmon.worker import forecast as fc
from labmon.worker.forecast import solvers
from labmon.worker.forecast.protocol import Budget, FrozenIR, PlanResult, SolverDiagnostics
from tests.sizes import SmallTest
from tests.worker.helpers import UnitBase
from tests.worker.test_forecast_budget import backlog_input


class SolverTest(SmallTest):
    def test_default_index_and_local_fallback(self):
        ir = FrozenIR(backlog_input(16))
        publications = []
        for setting, expected in (("1", "hybrid_fluid"), ("0", "exact_des"), ("false", "exact_des"), ("OFF", "exact_des")):
            with patch.dict(os.environ, LABMON_FORECAST_RESOURCE_INDEX=setting):
                os.environ.pop("LABMON_FORECAST_SOLVER", None)
                result = solvers.solve_selected(ir, Budget(time.monotonic()))
                self.assertEqual(result.diagnostics.actual_solver, expected)
                self.assertEqual(result.diagnostics.fallback, "" if setting == "1" else "disabled")
                self.assertFalse(fc.res_index.enabled.get())
                publications.append(result.publication)
        with patch.dict(os.environ, LABMON_FORECAST_SOLVER="exact_des", LABMON_FORECAST_RESOURCE_INDEX="1"), \
                patch.object(fc.res_index, "HostResIndex", side_effect=AssertionError):
            exact = solvers.solve_selected(ir, Budget(time.monotonic()))
        self.assertEqual(exact.diagnostics.actual_solver, "exact_des")
        self.assertEqual(publications, [exact.publication] * len(publications))

    def test_exact_and_unknown(self):
        source = backlog_input(24)
        ir = FrozenIR(source)
        self.assertIs(ir.source.queues, source.queues)
        exact = solvers.SOLVER_REGISTRY["exact_des"]
        self.assertEqual(exact.supports(ir), (True, ""))
        self.assertIn("joint", exact.capabilities)
        with self.assertRaises(TypeError):
            solvers.SOLVER_REGISTRY["test"] = exact
        with patch.dict(os.environ, LABMON_FORECAST_SOLVER="not.registered"):
            result = solvers.solve_selected(ir, Budget(time.monotonic()))
        self.assertEqual(result.publication, fc.solve_forecast(source))
        self.assertEqual(result.diagnostics.actual_solver, "exact_des")
        self.assertEqual(result.diagnostics.fallback, "unknown")

    def test_capability_failure_or_invalid_plan(self):
        ir = FrozenIR(backlog_input(24))
        exact = solvers.SOLVER_REGISTRY["exact_des"]
        candidate = Mock()
        registry = dict(exact_des=exact, test=candidate)
        state = object()
        with patch.object(solvers, "SOLVER_REGISTRY", registry):
            for reason in ("unsupported", "invalid", "error"):
                budget = Budget(time.monotonic(), soft_s=0)
                candidate.supports.return_value = (reason != "unsupported", "unsupported")
                candidate.solve.return_value = PlanResult(dict(plan=dict(t=0), plan_meta={}),
                                                          SolverDiagnostics("test", {}))
                candidate.solve.side_effect = RuntimeError if reason == "error" else None
                result = solvers.solve_selected(ir, budget, "test", prev_state=state)
                self.assertEqual(result.diagnostics.fallback, reason)
                if reason == "unsupported":
                    candidate.solve.assert_not_called()
                else:
                    candidate.solve.assert_called_with(ir, budget, prev_state=state)
                self.assertIs(result.diagnostics.counters, budget.marks)
                self.assertTrue(budget.marks["partial"])
                self.assertNotEqual(budget.marks["launched"], 0)

    def test_registered_candidate_uses_same_ir_and_budget(self):
        source = backlog_input(12)
        ir = FrozenIR(source)
        candidate = Mock()
        candidate.supports.return_value = (True, "")
        data = fc.solve_forecast(source)
        candidate.solve.return_value = PlanResult(data, SolverDiagnostics("test", {}))
        registry = dict(exact_des=Mock(), test=candidate)
        with patch.object(solvers, "SOLVER_REGISTRY", registry), patch.dict(os.environ, LABMON_FORECAST_SOLVER="test"):
            budget = Budget(time.monotonic())
            self.assertIs(solvers.solve_selected(ir, budget).publication, data)
            candidate.solve.assert_called_once_with(ir, budget, prev_state=None)
            with self.assertRaises(fc._ForecastTimeout):
                solvers.solve_selected(ir, Budget(time.monotonic(), hard_s=0))
            registry["exact_des"].solve.assert_not_called()

    def test_hard_timeout_never_restarts_budget(self):
        ir = FrozenIR(backlog_input(16))
        with self.assertRaises(fc._ForecastTimeout):
            solvers.solve_selected(ir, Budget(time.monotonic(), hard_s=0), "unknown")
        self.assertIsNone(fc.base._limits.get())
        self.assertTrue(solvers.solve_selected(ir, Budget(time.monotonic())).publication["plan"]["lanes"])


class DispatchTest(UnitBase, SmallTest):
    def test_shadow_and_placement_do_not_select(self):
        w, engine = self.w, self.m.forecast
        gpus = self.cards(40000)
        req = self.req(ngpu=1, vram=8, est_min=10)
        t = self.hosts.now()
        with patch.object(engine.runtime, "solve_selected", side_effect=AssertionError), \
                patch.object(engine.solvers, "solve_selected", side_effect=AssertionError):
            self.assertEqual(w.shadow(req, t, self.m.POLICY, set(), {}, gpus), t)
            snap = engine.sim_snapshot(w.snapshot({}, gpus, ()), None)
            self.assertEqual(engine.host_ready_wait(snap, w.as_job(req), t), (0, 0))
            job = w.as_job(req)
            self.assertIsNotNone(self.m.sched.evaluate_candidate(job, snap, t, probe=True)[0])
            check = self.m.runtime.forecast_block(self.m.POLICY, {"project": req["project"]}, [])
            self.assertFalse(check(job))
            self.assertIsNotNone(self.place(req, gpus)[0])
