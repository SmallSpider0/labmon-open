"""稳定入口保留原有近景、远景开关与事件边界。"""
import os
from typing import FrozenSet
from .. import res_index
from ..base import _forecast_start, _limits
from ..protocol import PlanResult, SolverDiagnostics
from ..result import solve_forecast


class ExactDES:
    indexed = False
    name = "exact_des"
    capabilities: FrozenSet[str] = frozenset(("joint", "partial", "legacy_fluid"))

    def supports(self, ir):
        return True, ""

    def solve(self, ir, budget, *, prev_state=None):
        policy = res_index.enabled.set(self.indexed)
        start = _forecast_start.set(budget.started_at)
        limits = _limits.set(budget)
        try:
            data = solve_forecast(ir.source, budget.marks)
            return PlanResult(data, SolverDiagnostics(self.name, budget.marks))
        finally:
            res_index.enabled.reset(policy)
            _limits.reset(limits)
            _forecast_start.reset(start)


class IndexedDES(ExactDES):
    indexed = True
    name = "indexed_des"
    capabilities = ExactDES.capabilities.union(("resource_index", "reservation_timeline"))

    def supports(self, ir):
        enabled = os.getenv("LABMON_FORECAST_RESOURCE_INDEX", "1").strip().lower() not in ("0", "false", "off")
        return enabled, "" if enabled else "disabled"
