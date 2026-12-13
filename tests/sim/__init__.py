"""确定性模拟与调度不变量检查包（Part of #897 T4，零第三方依赖）。

复用 tests/scenario.py 的 World 离线多机 Worker 与冻结时钟，按标准库 random.Random(seed)
生成跨机依赖、共享认领和借用退让场景，每步校验调度不变量。
"""
from __future__ import annotations

from tests.sim.invariants import (
    InvariantViolation,
    assert_invariants,
    check_alert_key_unique,
    check_borrow_reclaim,
    check_clock_skew,
    check_stale_peer,
    check_dep_order_guard,
    check_invariants,
    check_plan_dep_block_consistent,
    check_queue_row_conservation,
    check_reservation_progress,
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
    "check_borrow_reclaim",
    "check_clock_skew",
    "check_stale_peer",
    "check_dep_order_guard",
    "check_invariants",
    "check_plan_dep_block_consistent",
    "check_queue_row_conservation",
    "check_reservation_progress",
    "check_shared_claim_exclusive",
    "format_repro_cmd",
    "run_seed",
    "run_seeds",
]
