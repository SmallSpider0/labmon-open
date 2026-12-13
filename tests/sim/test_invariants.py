"""确定性模拟与调度不变量回归测试（Part of #897 T4）。

包含：
1. SimInvariantsUnitTest（SmallTest）：故意注入违例状态，验证 assert_invariants() 精准拦截并打印 seed 与违例详情；
2. SimFixedSeedsTest（MediumTest）：20 个固定种子（1..20）分 4 组门控，跨平台全量运行；
3. SimRunnerCliTest（MediumTest）：验证 tests/run.py sim --seeds 3 CLI 退出码 0、汇总输出与同种子确定性。
"""
from __future__ import annotations

import io
import json
from pathlib import Path
import unittest

from labmon.worker import pure as WP
from tests import run as runner
from tests.fixtures import touch_changed
from tests.sim import (
    CI_FIXED_SEEDS,
    InvariantViolation,
    SimContext,
    assert_invariants,
    run_seed,
)
from tests.sizes import MediumTest, SmallTest


def _minimal_sim(case: unittest.TestCase, seed: int = 77) -> tuple[SimContext, object, object, object]:
    """构造最小两机共享清单模拟上下文（供不变量负向注入单测复用）。"""
    sim = SimContext(seed, steps=4, case=case)
    sim.world.project("p1", owner="alice")
    s1 = sim.world.host("srv-1").shared().gpus(1)
    s2 = sim.world.host("srv-2").shared().gpus(1)
    sim.hosts = {"srv-1": s1, "srv-2": s2}
    sim.shared_hosts = [s1, s2]
    cfg = {"claim": [{"pool": WP.DOMAIN, "projects": ["p1"]}]}
    s1.sched(cfg)
    s2.sched(cfg)
    qh = sim.world.queue(
        "p1",
        "q_sh",
        [
            "a|echo a  # gpus=0 est_min=2",
            "b|echo b  # gpus=0 est_min=2 after=a",
            "c|echo c  # gpus=0 est_min=2 afterany=a",
        ],
        on=s1,
        pool=WP.DOMAIN,
        par=1,
    )
    sim.queues = [qh]
    sim.queue_specs = ["q_sh(domain,par=1,n=3)"]
    sim.step = 2
    return sim, s1, s2, qh


class SimInvariantsUnitTest(SmallTest):
    """验证核心调度不变量对违例状态的精准拦截与种子/摘要报告。"""

    def test_catches_shared_claim_double_owner_violation(self) -> None:
        sim, s1, s2, qh = _minimal_sim(self, seed=101)
        s1.worker.running["k1"] = {"kind": "queue", "q": qh.q, "project": "p1", "name": "a", "attempt": 1}
        s2.worker.running["k2"] = {"kind": "queue", "q": qh.q, "project": "p1", "name": "a", "attempt": 2}
        qh.running("a", host="srv-1", pid=91001, attempt=1)
        with self.assertRaises(InvariantViolation) as cm:
            assert_invariants(sim)
        msg = str(cm.exception)
        self.assertIn("seed=101", msg)
        self.assertIn("step=2", msg)
        self.assertIn("shared_claim_exclusive", msg)
        self.assertIn("--start 101", msg)

    def test_catches_dep_order_guard_violation(self) -> None:
        sim, s1, _s2, qh = _minimal_sim(self, seed=102)
        # a 尚未 .done（pending），强依赖 after=a 的 b 绝不可进入 running 或放行集合
        s1.worker.running["k1"] = {
            "kind": "queue", "q": qh.q, "project": "p1", "name": "b",
            "deps": ["a"], "deps_any": [],
        }
        qh.running("b", host="srv-1", pid=91002, attempt=1)
        with self.assertRaises(InvariantViolation) as cm:
            assert_invariants(sim)
        msg = str(cm.exception)
        self.assertIn("seed=102", msg)
        self.assertIn("dep_order_guard", msg)
        self.assertIn("after=p1/a", msg)
        self.assertIn("'pending'", msg)

        # 改放弱依赖 afterany=a 的 c：在 a 未终态时同样必须拦住
        s1.worker.running.clear()
        qh.clear_current()
        sim.last_launched = [{"host": "srv-1", "project": "p1", "name": "c", "deps": [], "deps_any": ["a"]}]
        with self.assertRaises(InvariantViolation) as cm2:
            assert_invariants(sim)
        self.assertIn("afterany=p1/a", str(cm2.exception))
        self.assertIn("'pending'", str(cm2.exception))

    def test_catches_plan_dep_block_inconsistency(self) -> None:
        sim, s1, _s2, qh = _minimal_sim(self, seed=103)
        req_b = {"project": "p1", "name": "b", "deps": ["a"], "deps_any": []}
        s1.worker.plan = {"t": sim.world.now, "lanes": [{"project": "p1", "jobs": [{"name": "b", "t0": round(sim.world.now)}]}]}
        sim.last_blocks = {"srv-1": {("p1", "b"): {"req": req_b, "block": ("failed", "上游 a 失败")}}}
        with self.assertRaises(InvariantViolation) as cm:
            assert_invariants(sim)
        msg = str(cm.exception)
        self.assertIn("seed=103", msg)
        self.assertIn("plan_dep_block_consistent", msg)

        # 放行项（block=None）被 dead_deps 误标死依赖也必须拦住
        s1.worker.plan = {"t": sim.world.now, "lanes": []}
        s1.worker.dead_deps = {("p1", "b"): ("failed", ("p1", "a"), ("p1", "a"))}
        sim.last_blocks = {"srv-1": {("p1", "b"): {"req": req_b, "block": None}}}
        with self.assertRaises(InvariantViolation) as cm2:
            assert_invariants(sim)
        self.assertIn("dead_deps 误标", str(cm2.exception))

    def test_catches_queue_row_conservation_overlap(self) -> None:
        sim, _s1, _s2, qh = _minimal_sim(self, seed=104)
        qh.done("a").failed("a")
        with self.assertRaises(InvariantViolation) as cm:
            assert_invariants(sim)
        msg = str(cm.exception)
        self.assertIn("seed=104", msg)
        self.assertIn("queue_row_conservation", msg)
        self.assertIn("互斥状态", msg)

    def test_catches_alert_key_duplicate_and_kind_mix(self) -> None:
        sim, _s1, _s2, _qh = _minimal_sim(self, seed=105)
        sim.last_alert_lanes = {"lane_0": {"id": "lane_0", "dep": "cycle"}}
        sim.last_alerts = [{"key": "dep:lane_0:a:failed", "to": "agent", "msg": "错配"}]
        with self.assertRaises(InvariantViolation) as cm:
            assert_invariants(sim)
        self.assertIn("seed=105", str(cm.exception))
        self.assertIn("alert_key_unique", str(cm.exception))

        sim.last_alert_lanes = {"lane_0": {"id": "lane_0", "dep": "failed"}}
        sim.last_alerts = [
            {"key": "dep:lane_0:a:failed", "to": "agent", "msg": "1"},
            {"key": "dep:lane_0:a:failed", "to": "agent", "msg": "2"},
        ]
        with self.assertRaises(InvariantViolation) as cm2:
            assert_invariants(sim)
        self.assertIn("重复键", str(cm2.exception))


    def test_claim_pid_and_orphan_current(self):
        sim, h, _, qh = _minimal_sim(self)
        qh.running("a", host=h.id, pid=91001, attempt=1)
        with self.assertRaisesRegex(InvariantViolation, "有认领但无运行者"):
            assert_invariants(sim)
        h.worker.running["k"] = dict(q=qh.q, project="p1", name="a", attempt=1, pid=91002)
        with self.assertRaisesRegex(InvariantViolation, "shared_claim_exclusive"):
            assert_invariants(sim)


class SimFaultTest(MediumTest):
    """从固定种子的真实 tick 结果逐项破坏时序与认领，避免故障注入空跑。"""

    def _scenario(self):
        sim = SimContext(12, case=self)
        sim.build_random_scenario()
        sim.run_step(1)
        return sim

    def test_clock_converted_twice(self):
        sim = self._scenario()
        target, = sim.standalone_hosts
        eta = sim.board_sent[target.id]["jobs"]["p1"]["j1"]
        eta["e"] += target._clock_skew
        with self.assertRaisesRegex(InvariantViolation, "clock_skew"):
            assert_invariants(sim)

    def test_clock_missing_remote_jobs(self):
        sim = self._scenario()
        target, = sim.standalone_hosts
        sim.board_sent[target.id]["jobs"].clear()
        with self.assertRaisesRegex(InvariantViolation, "缺少跨机任务"):
            assert_invariants(sim)

    def test_clock_pending_observation(self):
        sim = self._scenario()
        target, = sim.standalone_hosts
        # 同盘两台都过了新鲜期，待办仍有效，看板须下发最后观测时刻。
        for h in sim.shared_hosts:
            st = h.status_dict()
            st["t"] -= WP.STALE_S + 1
            touch_changed(Path(h.worker.p.status), json.dumps(st))
        _, sim.board_sent = sim.world.board_round()
        assert_invariants(sim)
        pending = sim.board_sent[target.id]["jobs"]["p1"]["j1"]
        pending["st"] -= target._clock_skew
        with self.assertRaisesRegex(InvariantViolation, "st_t"):
            assert_invariants(sim)

    def test_stale_capacity_and_active_claim(self):
        sim = self._scenario()
        reader, owner, *_ = sim.stale_peer
        stale = owner.status_dict()
        self.assertTrue(stale["shared_room"])
        reader.worker.peer_st[owner.id] = stale
        with self.assertRaisesRegex(InvariantViolation, "stale_peer"):
            assert_invariants(sim)
        del reader.worker.peer_st[owner.id]
        Path(sim.queues[0].q["state"], "current").unlink()
        with self.assertRaisesRegex(InvariantViolation, "shared_claim_exclusive"):
            assert_invariants(sim)

    def test_reclaim_does_not_preempt_running_and_releases_after_quiet(self):
        sim = self._scenario()
        h = sim.borrower
        job = next(j for j in h.worker.running.values() if j["name"] == "j1")
        # 私有清单只许用卡 0，卡 1 即使先空出来也不能误算恢复。
        qh = sim.world.queue("p1", "resume", ["resume|echo x # gpus=1 vram=4 est_min=3"], on=h)
        sim.queues.append(qh)
        reg = Path(h.worker.p.queues, qh.q["key"] + ".json")
        touch_changed(reg, json.dumps(dict(json.loads(reg.read_text(encoding="utf-8")), gpus=[0])))
        sim.run_step(2)
        self.assertIs(h.worker.running[job["key"]], job)
        self.assertIn("resume", [r["name"] for r in h.status_dict()["waiting"]])
        job["killing"] = {"kind": "term"}
        with self.assertRaisesRegex(InvariantViolation, "borrow_reclaim"):
            assert_invariants(sim)
        del job["killing"]
        sim.run_step(3)
        self.assertIn(job["gpus"][0], h.status_dict()["room"]["owner"])
        sim.last_launched.append(dict(host=h.id, gpus=job["gpus"]))
        with self.assertRaisesRegex(InvariantViolation, "冷却期"):
            assert_invariants(sim)
        for step in range(4, 9):
            sim.run_step(step)
            if sim.world.now - sim.reclaim_at >= h.m.GUEST_QUIET_S:
                break
            self.assertIn("resume", [r["name"] for r in h.status_dict()["waiting"]])
        self.assertGreaterEqual(sim.world.now - sim.reclaim_at, h.m.GUEST_QUIET_S)
        self.assertFalse(h.status_dict()["room"]["owner"])
        resumed, = [j for j in sim.last_launched if j["name"] == "resume"]
        self.assertEqual((resumed["host"], resumed["gpus"]), (h.id, job["gpus"]))


class SimFixedSeedsTest(MediumTest):
    """CI 20 固定种子确定性模拟门控（分 4 组防撞 MediumTest 15s 单例截止线）。"""

    def _assert_seed_batch(self, seeds: tuple[int, ...]) -> None:
        for seed in seeds:
            with self.subTest(seed=seed):
                res = run_seed(seed)
                self.assertTrue(res.ok, res.error or f"seed={seed} 模拟失败")
                self.assertGreater(res.launched, 0, f"seed={seed} 未放行任何任务")

    def test_fixed_seeds_01_to_05(self) -> None:
        self._assert_seed_batch(CI_FIXED_SEEDS[0:5])

    def test_fixed_seeds_06_to_10(self) -> None:
        self._assert_seed_batch(CI_FIXED_SEEDS[5:10])

    def test_fixed_seeds_11_to_15(self) -> None:
        self._assert_seed_batch(CI_FIXED_SEEDS[10:15])

    def test_fixed_seeds_16_to_20(self) -> None:
        self._assert_seed_batch(CI_FIXED_SEEDS[15:20])


class SimRunnerCliTest(MediumTest):
    """验证 tests/run.py sim 子命令退出码、摘要输出与同种子确定性。"""

    def test_run_py_sim_cli_seeds_3_and_determinism(self) -> None:
        buf1 = io.StringIO()
        rc1 = runner.main(["sim", "--seeds", "3", "--start", "1", "--steps", "6"], stream=buf1)
        out1 = buf1.getvalue()
        self.assertEqual(rc1, 0, out1)
        self.assertIn("[sim] PASS: 3/3 种子通过", out1)
        self.assertIn("总耗时", out1)

        # 相同种子重复运行：放行、收尾与告警校验计数必须 100% 确定性一致
        r1 = run_seed(7, steps=6)
        r2 = run_seed(7, steps=6)
        self.assertTrue(r1.ok and r2.ok)
        self.assertEqual(
            (r1.launched, r1.finished, r1.board_rounds, r1.alerts_seen),
            (r2.launched, r2.finished, r2.board_rounds, r2.alerts_seen),
        )


class SimReservationProgressTest(MediumTest):
    """独占预约 × 屏障破环与双独占重叠互锁的不变量自证及确定性多机真实 tick 回归。"""

    def test_reservation_progress_catches_stale_behind_and_stall(self) -> None:
        """故障注入：被屏障跳过的残留预约或空卡连续两步互锁必触发 reservation_progress 违例。"""
        sim, s1, _s2, _qh = _minimal_sim(self, seed=201)
        st_path = Path(s1.worker.p.status)
        base_st = {
            "t": sim.world.now, "running": [], "room": {"holds": {"qe": {"cards": ["GPU-srv-1-0"], "until": None}}},
            "waiting": [
                {"key": "qb", "project": "p1", "name": "b1", "pos": {"n": 1, "barrier": True}},
                {"key": "qe", "project": "p1", "name": "e1", "pos": {"n": 2, "behind": ["p1", "b1"]}},
            ],
        }
        s1.worker.excl_hold["qe"] = {"cards": ["GPU-srv-1-0"], "until": None}
        touch_changed(st_path, json.dumps(base_st))
        with self.assertRaisesRegex(InvariantViolation, "reservation_progress"):
            assert_invariants(sim)
        # 去掉 behind 但保持空卡两重叠旧预约连续两步无进展 -> 第 2 步触发停滞违例
        s1.worker.excl_hold["qe2"] = {"cards": ["GPU-srv-1-0"], "until": None}
        stall_st = dict(base_st, waiting=[], room={"holds": dict(s1.worker.excl_hold)})
        touch_changed(st_path, json.dumps(stall_st))
        assert_invariants(sim)
        with self.assertRaisesRegex(InvariantViolation, "reservation_progress"):
            assert_invariants(sim)

    def test_deterministic_multi_host_excl_hold_barrier_and_overlap(self) -> None:
        """确定性多机真实 tick：跨机共享清单下普通与高优屏障反超独占留卡与双独占重叠均无死锁且过全部不变量。"""
        sim = SimContext(202, steps=6, case=self)
        sim.world.project("pa", owner="ua")
        sim.world.project("pb", owner="ub")
        sim.world.project("pc", owner="uc")
        h1 = sim.world.host("h1").shared().gpus(1)
        h2 = sim.world.host("h2").shared().gpus(1)
        sim.hosts = {"h1": h1, "h2": h2}
        sim.shared_hosts = [h1, h2]
        cfg = {"claim": [{"pool": WP.DOMAIN, "projects": ["pa", "pb", "pc"]}],
               "owner": {"pa": "ua", "pb": "ub", "pc": "uc"}}
        h1.sched(cfg)
        h2.sched(cfg)
        q_bg = sim.world.queue("pc", "q_bg", ["bg0|echo bg # gpus=1 vram=8 est_min=5"], on=h1)
        q_ex1 = sim.world.queue("pa", "q_ex1", ["e1|echo e1 # exclusive=gpu gpus=1 vram=8 est_min=20"], on=h1, pool=WP.DOMAIN)
        q_ex2 = sim.world.queue("pb", "q_ex2", ["e2|echo e2 # exclusive=gpu gpus=1 vram=8 est_min=3"], on=h1, pool=WP.DOMAIN)
        q_bar = sim.world.queue("pc", "q_bar", ["b1|echo b1 # gpus=1 vram=8 est_min=15"], on=h1)
        sim.queues = [q_bg, q_ex1, q_ex2, q_bar]
        sim.queue_specs = ["excl_hold_barrier_overlap"]
        sim._install_worker_stubs(h1)
        sim._install_worker_stubs(h2)
        # Step 1: 仅 h1 在跑 bg0（先在 h1 形成独占留卡与重叠预约），h2 同样参与共享竞争
        sim.step = 1
        sim._tick_host(h1)
        assert_invariants(sim)
        # Step 2: 推进 40 分钟（跨过 bg0 5m 结束 + cap 30m 门槛），结算 bg0 后 h1/h2 逐轮推进，全部任务完成且无互锁
        for step_idx in range(2, 7):
            sim.step = step_idx
            sim.last_launched = []
            sim.last_blocks = {}
            sim.world.advance(2400.0 if step_idx == 2 else 1800.0)
            sim._finish_due_virtual_jobs()
            for h in (h1, h2):
                sim._tick_host(h)
            assert_invariants(sim)
        for qh, name in ((q_bg, "bg0"), (q_ex1, "e1"), (q_ex2, "e2"), (q_bar, "b1")):
            self.assertTrue((qh.state / f"{name}.done").exists(), f"{name} 未完成")


if __name__ == "__main__":
    unittest.main()
