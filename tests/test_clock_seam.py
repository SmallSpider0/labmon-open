"""看板唯一取时刻接缝、默认冻结时钟与三个测试缝的离线单元测试（Part of #897 T2）。

覆盖：
1. labmon.util.now() 默认行为、嵌套冻结、按 token 乱序幂等恢复与 thread_local 线程隔离；
2. 已迁移看板模块（maint / lease / pool / waits）受冻结时钟驱动且棘轮精准豁免 labmon/util.py；
3. fixtures.Clock 默认冻结与 Hosts 统一联动 worker + 看板 util.now()，退出无泄漏恢复；
4. fixtures.touch_changed 在同尺寸同 tick 场景下确保 worker.pure.file_sig 必变与缓存立即生效；
5. fixtures.no_host / fake_disk_free / fake_drive_mount 本地盘余量与挂载判定测试缝收口。
"""
from __future__ import annotations

import ast
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import fixtures as FX  # noqa: E402
from labmon import labmon_ephemeral as LE  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import maint as MT  # noqa: E402
from labmon import pool as PL  # noqa: E402
from labmon import state as ST  # noqa: E402
from labmon import util as UT  # noqa: E402
from labmon import waits as WT  # noqa: E402
from labmon.worker import pure as WP  # noqa: E402
from tests import test_suite_ratchet as RATCHET  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402


class UtilClockSeamTest(SmallTest):
    """验证 labmon.util 唯一取时刻接缝的默认语义、嵌套恢复与看板模块联动。"""

    def test_default_now_and_nested_freeze_restore(self) -> None:
        t_sys = time.time()
        self.assertAlmostEqual(UT.now(), t_sys, delta=2.0)

        with UT.freeze_clock(1_760_000_000.0) as outer:
            self.assertEqual(UT.now(), 1_760_000_000.0)
            self.assertEqual(outer.advance(25.5), 1_760_000_025.5)
            self.assertEqual(UT.now(), 1_760_000_025.5)

            with UT.freeze_clock() as inner:
                self.assertEqual(inner.time(), 1_760_000_025.5)
                inner.set(1_760_001_000.0)
                self.assertEqual(UT.now(), 1_760_001_000.0)

            self.assertEqual(UT.now(), 1_760_000_025.5)

        self.assertAlmostEqual(UT.now(), time.time(), delta=2.0)

    def test_set_clock_out_of_order_idempotent_and_none_passthrough(self) -> None:
        r1 = UT.set_clock(lambda: 100.0)
        self.addCleanup(r1)
        r2 = UT.set_clock(lambda: 200.0)
        self.addCleanup(r2)
        self.assertEqual(UT.now(), 200.0)

        # 乱序先恢复外层，不影响内层栈顶；且重复恢复幂等无副作用
        r1()
        r1()
        self.assertEqual(UT.now(), 200.0)

        # 传 None 可在冻结区间内临时透传真实时钟
        r_real = UT.set_clock(None)
        self.addCleanup(r_real)
        self.assertGreater(UT.now(), 1_000_000_000.0)
        r_real()
        self.assertEqual(UT.now(), 200.0)

        r2()
        r2()
        self.assertAlmostEqual(UT.now(), time.time(), delta=2.0)

    def test_board_modules_follow_util_now_and_ratchet_exempt_single_call(self) -> None:
        util_path = FX.ROOT / "labmon" / "util.py"
        util_tree = ast.parse(util_path.read_text(encoding="utf-8"), filename="labmon/util.py")
        self.assertEqual(RATCHET.count_board_time_time(util_tree), 1)
        self.assertIn("labmon/util.py", RATCHET.BOARD_TIME_EXEMPT)

        tmp = FX.mkdtemp(self, prefix="labmon-clock-board-")
        with mock.patch.dict(os.environ, {"LABMON_STATE": str(tmp / "state")}):
            t0 = 1_760_000_000.0
            with UT.freeze_clock(t0) as clk:
                MT.start(t0 + 1800, "alice")
                self.assertEqual(MT.until(), t0 + 1800.0)
                clk.advance(1801)
                self.assertIsNone(MT.until())

                LS.set_marker(True, "切主验证")
                srv_json = ST.load_json(tmp / "state" / "server.json", {})
                self.assertEqual(srv_json["t"], round(t0 + 1801))

                sf = tmp / "wait_state.json"
                self.assertEqual(WT._new_alerts(sf, {"k1": "msg"}), ["k1"])
                clk.advance(WT.REWAKE_S + 5)
                self.assertEqual(WT._new_alerts(sf, {}), [])
                self.assertEqual(WT._new_alerts(sf, {"k1": "msg"}), ["k1"])

                pcfg = {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"], "active_hosts": ["h1"]}
                txt = PL.status_text(pcfg, {"hosts": []})
                self.assertIn("算力池 池1", txt)


class ClockThreadIsolationTest(MediumTest):
    """验证 labmon.util 全局冻结与 thread_local 线程隔离语义。"""

    def test_global_vs_thread_local_isolation(self) -> None:
        base_t = 1_760_500_000.0
        seen: dict[str, float] = {}

        with UT.freeze_clock(base_t) as gclk:
            def _worker() -> None:
                seen["global"] = UT.now()
                with UT.freeze_clock(42.0, thread_local=True):
                    seen["local"] = UT.now()
                seen["after_local"] = UT.now()

            th = threading.Thread(target=_worker)
            th.start()
            th.join(timeout=5.0)
            self.assertFalse(th.is_alive())
            self.assertEqual(seen["global"], base_t)
            self.assertEqual(seen["local"], 42.0)
            self.assertEqual(seen["after_local"], base_t)

            # 主线程与子线程的 thread_local 冻结互不干扰
            with UT.freeze_clock(99.0, thread_local=True):
                other: list[float] = []
                t2 = threading.Thread(target=lambda: other.append(UT.now()))
                t2.start()
                t2.join(timeout=5.0)
                self.assertEqual(UT.now(), 99.0)
                self.assertEqual(other, [base_t])

            gclk.advance(10.0)
            self.assertEqual(UT.now(), base_t + 10.0)

        self.assertAlmostEqual(UT.now(), time.time(), delta=2.0)


class FixturesThreeSeamsTest(SmallTest):
    """验证三个测试缝：默认冻结 Clock/Hosts、touch_changed 与本地盘/挂载桩。"""

    def test_clock_default_frozen_and_hosts_board_sync_no_leak(self) -> None:
        clk = FX.Clock()
        t_init = clk.time()
        self.assertEqual(clk.time(), t_init)
        self.assertEqual(clk.advance(30.0), t_init + 30.0)
        self.assertEqual(clk.set(1_760_100_000.0), 1_760_100_000.0)

        live_clk = FX.Clock(frozen=False)
        self.assertAlmostEqual(live_clk.time(), time.time(), delta=2.0)

        tmp = FX.mkdtemp(self, prefix="labmon-hosts-clk-")
        with FX.Hosts(tmp, fixed=1_760_200_000.0) as hosts:
            self.assertEqual(hosts.now(), 1_760_200_000.0)
            self.assertEqual(hosts.m.time.time(), 1_760_200_000.0)
            self.assertEqual(UT.now(), 1_760_200_000.0)
            hosts.advance(120.0)
            self.assertEqual(hosts.m.time.time(), 1_760_200_120.0)
            self.assertEqual(UT.now(), 1_760_200_120.0)

        # 退出 with 后看板时钟自动卸载，绝不泄漏到后续用例
        self.assertAlmostEqual(UT.now(), time.time(), delta=2.0)

    def test_touch_changed_guarantees_file_sig_change_on_same_size_and_tick(self) -> None:
        tmp = FX.mkdtemp(self, prefix="labmon-touch-")
        with FX.Hosts(tmp, fixed=1_760_300_000.0) as hosts:
            w = hosts.worker("h1")
            dp = Path(w.p.deps_board)
            now = hosts.now()
            s1 = json.dumps({"v": 1, "t": now - 10, "r": 1000, "jobs": {"pa": {"up": {"s": "f", "h": "h2", "t1": now - 50}}}, "lanes": []})
            s2 = json.dumps({"v": 1, "t": now - 10, "r": 1000, "jobs": {"pa": {"up": {"s": "d", "h": "h2", "t1": now - 50}}}, "lanes": []})
            self.assertEqual(len(s1), len(s2))

            FX.touch_changed(dp, s1)
            sig1 = WP.file_sig(dp)
            self.assertEqual(w.load_deps_board(now)["jobs"][("pa", "up")]["st"], "failed")

            # 即使写完后同尺寸且同 tick（模拟粗粒度时钟下 mtime 巧合一致），touch_changed 必保 file_sig 变化
            st1 = os.stat(dp)
            orig_write = ST.write_atomic

            def _same_mtime_write(path, data):
                orig_write(path, data)
                os.utime(path, ns=(st1.st_atime_ns, st1.st_mtime_ns))

            with mock.patch.object(ST, "write_atomic", side_effect=_same_mtime_write):
                FX.touch_changed(dp, s2)
            self.assertNotEqual(WP.file_sig(dp), sig1)
            self.assertEqual(w.load_deps_board(now)["jobs"][("pa", "up")]["st"], "done")

            # 不传 text 原地刷新同样保证签名变化
            sig2 = WP.file_sig(dp)
            FX.touch_changed(dp)
            self.assertNotEqual(WP.file_sig(dp), sig2)

    def test_disk_free_and_drive_mount_seams_restore_cleanly(self) -> None:
        tmp = FX.mkdtemp(self, prefix="labmon-disk-seam-")
        env_custom = FX.no_host(tmp, disk_free_gb=12.5, disk_total_gb=80)
        self.assertEqual(env_custom["LABMON_FAKE_DISK_FREE_GB"], "12.5")
        self.assertEqual(env_custom["LABMON_FAKE_DISK_TOTAL_GB"], "80")
        self.assertEqual(FX.no_host(tmp, disk_free_gb=None)["LABMON_FAKE_DISK_FREE_GB"], "")

        prev_free = os.environ.get("LABMON_FAKE_DISK_FREE_GB")
        prev_tot = os.environ.get("LABMON_FAKE_DISK_TOTAL_GB")
        with self.assertRaises(RuntimeError):
            with FX.fake_disk_free(4.0, total_gb=64.0):
                self.assertEqual(os.environ.get("LABMON_FAKE_DISK_FREE_GB"), "4.0")
                self.assertEqual(os.environ.get("LABMON_FAKE_DISK_TOTAL_GB"), "64.0")
                raise RuntimeError("模拟异常退出")
        self.assertEqual(os.environ.get("LABMON_FAKE_DISK_FREE_GB"), prev_free)
        self.assertEqual(os.environ.get("LABMON_FAKE_DISK_TOTAL_GB"), prev_tot)

        drv = tmp / "MyDrive"
        drv.mkdir()
        missing = tmp / "MissingDrive"
        with FX.fake_drive_mount(drv, mounted=False):
            self.assertTrue(os.path.isdir(drv))
            self.assertTrue(os.path.isdir("/"))
            with self.assertRaises(RuntimeError):
                LE.check_drive_mount(str(drv))
        with FX.fake_drive_mount(drv, mounted=True):
            self.assertTrue(os.path.isdir(drv))
            LE.check_drive_mount(str(drv))
        with FX.fake_drive_mount(missing, mounted=True):
            self.assertFalse(os.path.exists(missing))
            with self.assertRaises(RuntimeError) as cm:
                LE.check_drive_mount(str(missing))
            self.assertIn("不存在", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
