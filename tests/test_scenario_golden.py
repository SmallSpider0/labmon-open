"""场景构造器 tests/scenario.py 与黄金文件帮手 tests/golden.py 自测（Part of #897 T3）。"""
from __future__ import annotations

import os
import types
import unittest
from unittest import mock

from labmon import util as U
from labmon.worker import pure as WP
from tests import fixtures as FX
from tests.golden import UPDATE_GOLDEN_ENV, assert_golden
from tests.scenario import World, _NoBashShutil
from tests.sizes import MediumTest, SmallTest
from tests.worker.helpers import gpu_info, running_entry

T0 = 1_760_000_000.0


class GoldenHelperTest(SmallTest):
    """assert_golden 的 JSON/文本命中、缺文件报错、unified diff 失配与 LABMON_UPDATE_GOLDEN=1 更新自测。"""

    def test_golden_json_update_match_and_diff_mismatch(self):
        gdir = FX.mkdtemp(self, prefix="labmon-golden-")
        # 1. 缺文件必报错并带更新提示
        with self.assertRaises(AssertionError) as cm_miss:
            assert_golden(self, "sample.json", {"b": 2, "a": "中文"}, golden_dir=gdir)
        self.assertIn("黄金文件不存在", str(cm_miss.exception))
        self.assertIn(UPDATE_GOLDEN_ENV, str(cm_miss.exception))

        # 2. LABMON_UPDATE_GOLDEN=1 写入规范排序 JSON 且 100% 纯 LF
        with mock.patch.dict(os.environ, {UPDATE_GOLDEN_ENV: "1"}):
            target = assert_golden(self, "sample.json", {"b": 2, "a": "中文"}, golden_dir=gdir)
        raw_bytes = target.read_bytes()
        self.assertNotIn(b"\r", raw_bytes)
        self.assertEqual(raw_bytes.decode("utf-8"), '{\n  "a": "中文",\n  "b": 2\n}\n')

        # 3. 键序不同但结构等价 -> 命中通过
        assert_golden(self, "sample.json", {"a": "中文", "b": 2}, golden_dir=gdir)

        # 4. 失配 -> 输出 unified diff 与更新提示
        with self.assertRaises(AssertionError) as cm_diff:
            assert_golden(self, "sample.json", {"a": "变更", "b": 2}, golden_dir=gdir)
        msg = str(cm_diff.exception)
        self.assertIn("--- golden/sample.json", msg)
        self.assertIn("+++ actual/sample.json", msg)
        self.assertIn('-  "a": "中文"', msg)
        self.assertIn('+  "a": "变更"', msg)
        self.assertIn(UPDATE_GOLDEN_ENV, msg)

    def test_golden_text_crlf_normalization_and_pure_lf_write(self):
        gdir = FX.mkdtemp(self, prefix="labmon-golden-txt-")
        with mock.patch.dict(os.environ, {UPDATE_GOLDEN_ENV: "1"}):
            target = assert_golden(self, "sub/out.txt", "第一行\r\n第二行", golden_dir=gdir)
        self.assertNotIn(b"\r", target.read_bytes())
        assert_golden(self, "sub/out.txt", "第一行\n第二行\n", golden_dir=gdir)


class ScenarioWorldTest(MediumTest):
    """World 场景构造器：共享/独立目录严格隔离、冻结时钟联动、真实 board_round 与公共夹具自测。"""

    def test_shared_vs_standalone_strict_isolation_and_frozen_clock(self):
        w = World(self, fixed_t=T0)
        s1 = w.host("srv-1").shared().gpus(2, total_mb=40960.0).cpu(16.0, mem_gb=128.0)
        s2 = w.host("srv-2").shared().gpus(1, total_mb=40960.0)
        e1 = w.host("ext-1").standalone().gpus(1, total_mb=24576.0)
        e2 = w.host("ext-2").standalone(transport="agent").vram(16384.0, free_mb=12000.0)

        # 同共享 HOME 主机共用一份 worker 模块，独立主机各自独占目录与独立 worker 模块
        self.assertIs(s1.m, s2.m)
        self.assertEqual(s1.worker_home, s2.worker_home)
        self.assertIsNot(e1.m, s1.m)
        self.assertIsNot(e2.m, s1.m)
        self.assertIsNot(e1.m, e2.m)
        self.assertEqual(len({s1.worker_home, e1.worker_home, e2.worker_home}), 3)
        self.assertEqual(len({s1.data_dir, e1.data_dir, e2.data_dir}), 3)
        self.assertEqual((len(s1.worker.info["gpus"]), e2.worker.info["gpus"][0]["free"]), (2, 12000.0))

        # 冻结时钟同时驱动 worker 模块与看板 util.now()
        self.assertEqual((w.now, U.now(), s1.m.time.time(), e1.m.time.time()), (T0, T0, T0, T0))
        w.advance(120)
        self.assertEqual((w.now, U.now(), s1.m.time.time(), e1.m.time.time()), (T0 + 120, T0 + 120, T0 + 120, T0 + 120))

    def test_world_board_round_and_blocks_plan_end_to_end(self):
        w = World(self, fixed_t=T0)
        a = w.host("srv-a").shared()
        e = w.host("ext-1").standalone()
        w.project("pa", owner="alice")
        qa = w.queue("pa", "qa", ["prep|echo ok   # gpus=0 est_min=10"], on=a)
        qe = w.queue("pa", "qe", ["train|echo ok   # gpus=0 est_min=20 after=prep"], on=e)

        w.sync_status(a, queues=[qa], plan_lanes=[{"project": "pa", "root": str(qa.root), "queue": qa.jobs, "jobs": [{"name": "prep", "t0": T0, "t1": T0 + 600}]}])
        w.sync_status(e, queues=[qe])
        snap, sent = w.board_round()
        self.assertEqual(len(snap["hosts"]), 2)
        self.assertEqual(sent["ext-1"]["jobs"]["pa"]["prep"]["s"], "p")
        self.assertEqual(w.blocks(e, queues=[qe])["train"][0], "wait")
        self.assertGreaterEqual(w.plan(e)[("pa", "train")]["t0"], T0 + 540)

        w.advance(610)
        qa.done("prep")
        w.sync_status(a, queues=[qa])
        w.board_round(prev_snap=snap, extra_usage=[{"host": "srv-a", "project": "pa", "name": "prep", "rc": "0", "t0": w.now - 600, "t1": w.now - 5, "kind": "queue", "min": 10.0}])
        self.assertIsNone(w.blocks(e, queues=[qe])["train"])

    def test_common_fixture_helpers_shapes(self):
        info = gpu_info("h9", 2, total_mb=40960.0, free_mb=30000.0, mem_gb=64.0, cpu=8.0)
        self.assertEqual((len(info["gpus"]), info["gpus"][1]["uuid"], info["gpus"][0]["used"]), (2, "GPU-h9-1", 10960.0))
        ent = running_entry("j1", "pa", ["GPU-h9-0"], t0=T0, est_min=15.0, vram=12.0, excl="gpu")
        self.assertEqual((ent["name"], ent["ngpu"], ent["excl"], ent["est"]["vram"]), ("j1", 1, "gpu", 12.0))

    def test_offline_worker_blocks_bash_and_posix_fallback_zero_subprocess(self):
        """离线 worker 模块屏蔽 bash .env 展开与 POSIX 外部命令回退，qenv 与 tick 在 MediumTest 守卫下全程零子进程。"""
        proxy = _NoBashShutil(types.SimpleNamespace(which=lambda c: f"/usr/bin/{c}", extra="ok"))
        self.assertIsNone(proxy.which("bash"))
        self.assertEqual(proxy.which("python3"), "/usr/bin/python3")
        self.assertEqual(proxy.extra, "ok")

        w = World(self, fixed_t=T0)
        h = w.host("srv-p").shared().gpus(1, total_mb=40960.0)
        q = w.queue("pa", "qp", ["j1|echo ok   # gpus=0 est_min=5"], on=h)
        env_p = q.jobs_path.with_suffix(".env")
        env_p.write_text(env_p.read_text(encoding="utf-8") + "OMP_NUM_THREADS=4\n", encoding="utf-8")
        self.assertIsNone(h.m.queue.shutil.which("bash"))
        self.assertFalse(h.m.posix_fallback_ok())
        self.assertFalse(h.m.common.posix_fallback_ok())
        env = h.worker.qenv(q.q)
        self.assertEqual(env.get("OMP_NUM_THREADS"), "4")
        self.assertEqual(env.get("QUEUE_STATE"), str(q.state))
        self.assertEqual(w.tick(h, queues=[q]), ["j1"])

    def test_shared_target_delegates_to_worker_pure_and_rejects_invalid_ids(self):
        """共享队列目标规范化严格委托给 worker.pure（pool_host_id/is_pool_id/pool_id_of），非法池 ID 必拒。"""
        cases = [
            (WP.DOMAIN, (WP.DOMAIN, WP.DOMAIN)),
            (WP.POOL, (WP.POOL, WP.POOL)),
            ("a100", (WP.pool_host_id("a100"), "a100")),
            ("pool:a100", (WP.pool_host_id("a100"), WP.pool_id_of("pool:a100"))),
            ("pool:pool", (WP.POOL, WP.POOL)),
        ]
        for raw, expect in cases:
            with self.subTest(raw=raw):
                self.assertEqual(FX.resolve_shared_target(raw), expect)

        w = World(self, fixed_t=T0)
        h = w.host("srv-v").shared()
        hosts = FX.Hosts(w.root / "hosts_share")
        self.addCleanup(hosts.close)
        for bad in ("", "   ", "pool:", "pool:123bad", "123bad", "../escape", "pool:a/b"):
            with self.subTest(bad=bad):
                self.assertFalse(WP.is_pool_id(bad))
                with self.assertRaises(ValueError):
                    FX.resolve_shared_target(bad)
                with self.assertRaises(ValueError):
                    w.queue("pa", "qbad", ["j1|echo ok"], on=h, pool=bad, register=False)
                with self.assertRaises(ValueError):
                    hosts.share(bad, "qbad", ["j1|echo ok"])


if __name__ == "__main__":
    unittest.main()
