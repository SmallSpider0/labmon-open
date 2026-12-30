"""只选择已登记的纯求解器。回退沿用本轮预算，不记录外部输入或异常正文。"""
import os
import time as _time
from types import MappingProxyType
from typing import Mapping
from ..base import _ForecastTimeout
from ..protocol import ForecastSolver, PlanResult, SolverDiagnostics
from .exact import ExactDES
from .indexed import IndexedDES
from .hybrid import HybridFluid

SOLVER_REGISTRY: Mapping[str, ForecastSolver] = MappingProxyType({s.name: s for s in (ExactDES(), IndexedDES(), HybridFluid())})


def solve_selected(ir, budget, requested=None, *, prev_state=None):
    stable = ExactDES.name
    name = requested if requested is not None else os.getenv("LABMON_FORECAST_SOLVER", HybridFluid.name)
    solver = SOLVER_REGISTRY.get(name)
    if name == stable:
        return SOLVER_REGISTRY[stable].solve(ir, budget, prev_state=prev_state)
    reason = "unknown"
    if solver:
        before = budget.marks.copy()
        try:
            ok, why = solver.supports(ir)
            reason = "disabled" if why == "disabled" else "unsupported"
            if ok:
                result = solver.solve(ir, budget, prev_state=prev_state)
                if 0 <= budget.hard_s <= _time.monotonic() - budget.started_at:
                    raise _ForecastTimeout
                if _valid(result, ir) and result.diagnostics.actual_solver == name:
                    return result
                reason = "invalid"
        except _ForecastTimeout:
            raise
        except Exception:
            reason = "error"
        budget.marks.clear()
        budget.marks.update(before)
    result = SOLVER_REGISTRY[stable].solve(ir, budget)
    return PlanResult(result.publication, SolverDiagnostics(stable, result.diagnostics.counters, reason))


def _valid(result, ir):
    data = result.publication
    meta = data["plan_meta"]
    return (isinstance(result, PlanResult) and data["plan"]["t"] == ir.source.as_of
            and isinstance(data["plan"]["lanes"], list) and ir.source.host in meta["input_versions"]
            and "plan_version" in meta and "_plan_anchors" in data and isinstance(data["plan_index"], list)
            and all(isinstance(data[k], dict) for k in ("plan_key", "starts", "ends", "plan_peers", "gang_eta", "shq"))
            and "shv" in data)
