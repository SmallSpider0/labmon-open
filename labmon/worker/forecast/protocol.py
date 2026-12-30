"""求解器只借用冻结输入，独占每遍工作区，结果整版交给发布者。"""
from dataclasses import dataclass, field
from typing import Any, Callable, FrozenSet, Optional, Protocol, Tuple
from .. import common as _C
from .input import ForecastInput


@dataclass(frozen=True)
class FrozenIR:
    source: ForecastInput


@dataclass(frozen=True)
class Budget:
    started_at: float
    soft_s: float = field(default_factory=lambda: _C.FORECAST_SOFT_BUDGET_S)
    hard_s: float = field(default_factory=lambda: _C.FORECAST_BUDGET_S)
    marks: dict = field(default_factory=dict)
    near_s: float = 0
    cancelled: Optional[Callable[[], bool]] = None


@dataclass(frozen=True)
class SolverDiagnostics:
    actual_solver: str
    counters: dict
    fallback: str = ""


@dataclass(frozen=True)
class PlanResult:
    publication: dict
    diagnostics: SolverDiagnostics

    def unpack(self, marks):
        marks.update(solver=self.diagnostics.actual_solver, fallback=self.diagnostics.fallback)
        return self.publication


class ForecastSolver(Protocol):
    name: str
    capabilities: FrozenSet[str]

    def supports(self, ir: FrozenIR) -> Tuple[bool, str]: ...

    def solve(self, ir: FrozenIR, budget: Budget, *, prev_state: Any = None) -> PlanResult: ...
