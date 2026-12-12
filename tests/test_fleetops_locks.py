"""平台账号互斥与操作启动交接的离线并发回归（#1048）。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from labmon import fleet as F
from labmon import fleetops as FO
from labmon import platform as P
from tests.fixtures import fleet_cfg, isolated
from tests.sizes import MediumTest


class FleetOpsLocksTest(MediumTest):
    def setUp(self) -> None:
        isolated(self)
        self.cfg = fleet_cfg(platform="https://example.invalid", platform_user="demo")
        self.enterContext(mock.patch.dict(FO.SESS, cli=None, at=None, tried=True, manual_out_dir=None))

    def test_slow_login_leaves_lock_free_but_reserves_account(self) -> None:
        entered, resume = threading.Event(), threading.Event()
        cli = mock.Mock(spec=P.Client)

        def slow_login(*args: object) -> None:
            entered.set()
            resume.wait(5)
            raise TimeoutError("模拟超时")

        cli.login.side_effect = slow_login
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(FO.auto_relogin_tick, self.cfg, password=lambda _: "demo", client_factory=lambda _: cli)
            try:
                self.assertTrue(entered.wait(3))
                self.assertTrue(FO._RELOGIN_LOCK.acquire(blocking=False))
                FO._RELOGIN_LOCK.release()
                self.assertTrue(FO._platform_busy())
                self.assertFalse(FO.session(cfg=self.cfg)["logged_in"])
                self.assertEqual(FO.busy(), {})
                with self.assertRaisesRegex(FO.TransientBusyError, "正在自动续登平台，请稍候重试"):
                    FO.start("renew", self.cfg, ids=["a"])
                with self.assertRaises(FO.TransientBusyError):
                    FO.reconnect(self.cfg, password=lambda _: "demo", client_factory=lambda _: cli)
                self.assertEqual(FO.probe_session(self.cfg)["reason"], "busy")
                self.assertTrue(FO.refresh_pools(self.cfg)["cached"])
            finally:
                resume.set()
            self.assertEqual(result.result()["action"], "backoff")
        cli.login.assert_called_once()

        def fail_manual_login(*args: object) -> None:
            self.assertFalse(FO._RELOGIN_LOCK.locked())
            self.assertTrue(FO._platform_busy())
            raise RuntimeError("手动登录异常")

        cli.login.side_effect = fail_manual_login
        with self.assertRaisesRegex(RuntimeError, "手动登录异常"):
            FO.reconnect(self.cfg, password=lambda _: "demo", client_factory=lambda _: cli)
        self.assertEqual(FO.probe_session(self.cfg)["reason"], "no_session")

    def test_start_publishes_busy_before_thread_and_rejects_second_start(self) -> None:
        entered, resume = threading.Event(), threading.Event()
        original = threading.Thread.start
        workers: list[threading.Thread] = []

        def pause_start(thread: threading.Thread) -> None:
            if thread.name == "fleet-renew":
                workers.append(thread)
                entered.set()
                resume.wait(5)
            original(thread)

        with mock.patch.object(FO, "run_swap"), mock.patch.object(FO, "run_ka"), \
                mock.patch.object(FO, "run_renew", side_effect=lambda *a, **kw: FO._Run(0).done()) as run, \
                mock.patch.object(threading.Thread, "start", pause_start), ThreadPoolExecutor(1) as pool:
            first = pool.submit(FO.start, "renew", self.cfg, ids=["a"])
            try:
                self.assertTrue(entered.wait(3))
                self.assertFalse(F._EDIT_LOCK.locked() or FO._RELOGIN_LOCK.locked() or FO.LOCK.locked())
                self.assertEqual(FO.busy(), {"a": "renew"})
                self.assertEqual(FO.auto_relogin_tick(self.cfg)["reason"], "op_active")
                for kind in ("renew", "off", "ka"):
                    with self.assertRaisesRegex(FO.TransientBusyError, "正在操作，等它做完"):
                        FO.start(kind, self.cfg, ids=["a"])
                self.assertEqual(FO.busy(), {"a": "renew"})
            finally:
                resume.set()
                first.result()
                for worker in workers:
                    worker.join(3)
            run.assert_called_once()
        self.assertEqual(FO.busy(), {})

    def test_failed_publication_never_starts_worker_and_failed_start_can_retry(self) -> None:
        with mock.patch.object(F, "save_json", side_effect=OSError("写入失败")), \
                mock.patch.object(threading.Thread, "start") as launch:
            with self.assertRaisesRegex(OSError, "写入失败"):
                FO.start("renew", self.cfg, ids=["a"])
            launch.assert_not_called()
        self.assertEqual(FO.busy(), {})
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("未能启动")):
            with self.assertRaisesRegex(RuntimeError, "未能启动"):
                FO.start("renew", self.cfg, ids=["a"])
        self.assertEqual(FO.busy(), {})
        self.assertEqual(FO.op()["error"], "未能启动")
        # 下一次启动的线程直接退出，不能让前两次遗留的同名占位掩盖线程失联。
        workers: list[threading.Thread] = []
        with mock.patch.object(FO, "run_renew", side_effect=lambda *a, **kw: workers.append(threading.current_thread())):
            FO.start("renew", self.cfg, ids=["a"])
            for thread in threading.enumerate():
                if thread.name == "fleet-renew":
                    thread.join(3)
        self.assertEqual(len(workers), 1)
        self.assertEqual(FO.busy(), {})

    def test_adopt_reserves_account_before_reading_cached_job(self) -> None:
        entered, resume = threading.Event(), threading.Event()

        def read_platform() -> dict:
            entered.set()
            resume.wait(5)
            return {"running": [{"id": "demo", "sid": "a", "name": "AA"}]}

        with mock.patch.object(FO, "run_renew"), mock.patch.object(FO, "person_of", return_value=("AA", None)), \
                mock.patch.object(FO, "platform_state", side_effect=read_platform) as read, ThreadPoolExecutor(1) as pool:
            first = pool.submit(FO.adopt_unlisted, "demo", "admin", cfg=self.cfg)
            try:
                self.assertTrue(entered.wait(3))
                self.assertFalse(FO._RELOGIN_LOCK.locked())
                with self.assertRaises(FO.TransientBusyError):
                    FO.start("renew", self.cfg, ids=["a"])
                with self.assertRaises(FO.TransientBusyError):
                    FO.adopt_unlisted("demo", "admin", cfg=self.cfg)
            finally:
                resume.set()
            with self.assertRaisesRegex(P.PlatformError, "不能重复纳管"):
                first.result()
            read.assert_called_once()
        self.assertEqual(FO.probe_session(self.cfg)["reason"], "no_session")
