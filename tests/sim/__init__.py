"""确定性模拟与调度不变量检查包（Part of #897 T4，零第三方依赖）。

复用 tests/scenario.py 的 World 离线多机 Worker 与冻结时钟，按标准库 random.Random(seed)
生成跨主机依赖与共享认领场景，并在每步后执行 5 条核心调度不变量校验。
"""
from __future__ import annotations

from tests.sim.invariants import (
    InvariantViolation,
    assert_invariants,
    check_alert_key_unique,
    check_dep_order_guard,
    check_invariants,
    check_plan_dep_block_consistent,
    check_queue_row_conservation,
    check_shared_claim_exclusive,
)
from tests.sim.runner import (
    CI_FIXED_SEEDS,
    SimContext,
    SimResult,
    format_repro_cmd,
    run_seed,
    run_seeds,
)

__all__ = [
    "CI_FIXED_SEEDS",
    "InvariantViolation",
    "SimContext",
    "SimResult",
    "assert_invariants",
    "check_alert_key_unique",
    "check_dep_order_guard",
    "check_invariants",
    "check_plan_dep_block_consistent",
    "check_queue_row_conservation",
    "check_shared_claim_exclusive",
    "format_repro_cmd",
    "run_seed",
    "run_seeds",
]
