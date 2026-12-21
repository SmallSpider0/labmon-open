"""续租状态机的离线交错测试，平台与 worker 都不访问网络。"""
import io
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from labmon import fleet as F, fleetops as FO, platform as P, renew as R, serve
from tests import fixtures
from tests.sizes import MediumTest, SmallTest
from tests.test_fleetops import _FleetFixture, LOCAL_URL, PRIV, Remote, cfg


def host(hid="29", fatal=True, end=None, running=()):
    jobs = [{"job": "train", "heal": False, "files": ["/tmp/model/a"]}] if fatal else []
    status = fixtures.fake_status(local={"jobs": jobs}, running=list(running))
    e = fixtures.host_entry({"id": hid, "platform": LOCAL_URL}, status)
    e["lease_end"] = end
    return e


def collect(*entries, ovr=lambda *a: 0):
    return R.check(list(entries), {e["id"]: e for e in entries}, time.time(), ovr=ovr)


def finish():
    R.after("29", "主机", time.time() + 86400, start_worker=lambda h: (0, ""), ovr=lambda *a: 0)


class StopTest(_FleetFixture, MediumTest):
    def setUp(self):
        super().setUp()
        self.job = dict(id="old", runningCount=1, taskName="ALICE", poolName=PRIV, createTime="2026-11-05 11:00:00")

    def attempt(self, result, poll_error=None):
        cli = P.Client(LOCAL_URL)
        cli.roles = lambda jid: [{"portMap": {"22": "15155"}}]
        cli.clone = lambda jid: {"taskName": "ALICE", "cloneTaskRoleVOList": [
            {"cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "15155"}]}]}
        stopped_job = dict(self.job, runningCount=0)
        if poll_error is not None:
            cli.jobs = mock.Mock(side_effect=[[self.job], [self.job], poll_error])
        elif isinstance(result, Exception):
            # 停机请求超时后会转入轮询确认；模拟平台旧作业仍活跃直至等待超时，从而停机结果未知
            cli.jobs = mock.Mock(return_value=[self.job])
        else:
            cli.jobs = mock.Mock(side_effect=[[self.job], [self.job], [stopped_job], [dict(self.job, id="new"), stopped_job]])
        cli.submit = mock.Mock()
        reply = io.BytesIO(json.dumps({"code": result}).encode()) if isinstance(result, int) else result
        cli.http.open = mock.Mock(side_effect=[reply])
        remote = Remote(down=0)
        F.edit_state("op.json", lambda st: st.update(steps=[], servers={}, error=None))
        FO.run_renew(cfg(LOCAL_URL), cli, ["29"], pace=0, poll=0, wait_s=0.1, probe_mine=lambda h: ("idle", ""),
                     ssh_fn=remote.ssh, forget_fn=remote.forget, start_worker=lambda h: (0, ""), ovr=lambda *a: 0)
        self.assertEqual(cli.http.open.call_count, 1)
        return FO.op()

    def test_explicit_rejection_then_new_loss(self):
        for code in (-2, -1):
            op = self.attempt(code)
            self.assertTrue(op["error"])
            self.assertFalse(op["servers"]["29"]["stop_sent"])
            self.assertNotIn("29", R.state()["renewing"])
        collect(host())
        self.assertIsNone(self.attempt(0)["error"])
        self.assertEqual(R.state()["res"]["29"]["loss"]["fatal"], ["train"])

    def test_unknown_then_same_running_job(self):
        self.assertTrue(self.attempt(TimeoutError())["error"])
        self.assertEqual(R.state()["renewing"]["29"]["job_id"], "old")
        collect(host())
        self.assertIsNone(self.attempt(0)["error"])
        self.assertEqual(R.state()["res"]["29"]["state"], "held")

    def test_auth_rejection_while_polling_is_unknown(self):
        op = self.attempt(0, P.AuthError("查询失效"))
        self.assertTrue(op["servers"]["29"]["stop_sent"])
        self.assertEqual(R.state()["renewing"]["29"]["job_id"], "old")

    def test_sync_matches_old_job_and_refreshes_loss(self):
        self.attempt(TimeoutError())
        collect(host())
        cli = mock.Mock(spec=P.Client)
        cli.jobs.return_value = [self.job]
        cli.roles.return_value = [{"portMap": {"22": "15155"}}]
        cli.clone.return_value = {}
        cli.pools.side_effect = P.PlatformError("离线")
        F.edit_state("op.json", lambda st: st.update(steps=[], servers={}, error=None))
        FO.run_sync(cfg(LOCAL_URL), cli, pace=0)
        self.assertIsNone(FO.op()["error"])
        self.assertEqual(R.state()["renewing"]["29"]["loss"]["fatal"], ["train"])

    def test_hard_drain_cancelled_before_check(self):
        end = time.time() + 3600
        calls = []
        R.reserve("29", end, auto=True, ovr=lambda *a: 0)

        def ovr(act, kind, hid, *args):
            if hid == "a" and kind == "deadline":
                R.cancel("29", end, ovr=lambda *a: 0)
            calls.append((act, kind, hid))
            return 0

        job = fixtures.running_job("run", "demo")
        with mock.patch.object(F, "conf", return_value=dict(cfg(LOCAL_URL), auto_renew=True)), \
                mock.patch.object(FO, "session", return_value={"logged_in": True}):
            collect(host("a", False, end - 10), host(end=end, running=[job]), ovr=ovr)
            self.assertNotIn(("add", "drain", "29"), calls)
            self.assertNotIn("29", R.state()["res"])
            R.reserve("29", end, auto=True, ovr=ovr)
            collect(host(end=end, running=[job]), ovr=ovr)
        self.assertEqual(calls.count(("add", "drain", "29")), 1)
        self.assertEqual(R.state()["res"]["29"]["stage"], "draining")

    def test_unfinished_recovery_survives_rejection_and_different_job(self):
        collect(host())
        self.attempt(TimeoutError())
        frozen = R.state()["renewing"]["29"]
        self.job["id"] = "different"
        collect(host(fatal=False))
        self.assertTrue(self.attempt(-2)["error"])
        self.assertEqual(R.state()["renewing"]["29"], frozen)
        self.assertIsNone(self.attempt(0)["error"])
        self.assertEqual(R.state()["res"]["29"]["state"], "held")


class RoundTest(SmallTest):
    def setUp(self):
        fixtures.isolated(self, lan="on")
        self.end = time.time() + 36000
        self.calls = []

    def ovr(self, act, kind, hid, *args):
        self.calls.append((act, kind, hid))
        return 0

    def test_cancel_while_processing_another_host(self):
        R.reserve("29", self.end, ovr=self.ovr)

        def during_b(act, kind, *args):
            if kind == "deadline":
                R.cancel("29", self.end, ovr=self.ovr)
                R.begin("29")
            return 0

        msgs = collect(host(end=self.end), host("b", False, self.end + 60), ovr=during_b)
        self.assertTrue(any("train" in m for m in msgs))
        self.assertNotIn("29", R.state()["res"])
        self.assertIn("29", R.state()["kept"])
        finish()
        self.assertEqual(R.state()["res"]["29"]["state"], "held")

    def test_completed_renewal_discards_old_sample(self):
        def during_a(act, kind, *args):
            if kind == "deadline":
                R.begin("29")
                finish()
            return 0

        collect(host("a", False, self.end), host(end=self.end + 60), ovr=during_a)
        self.assertFalse(R.state()["loss"].get("29"))
        self.assertNotIn("29", R.state()["res"])

    def test_cancel_before_drain_preserves_current_loss(self):
        R.reserve("29", self.end, auto=True, ovr=self.ovr)

        def ovr(act, kind, hid, *args):
            if hid == "a" and kind == "deadline":
                R.cancel("29", self.end, ovr=self.ovr)
            return self.ovr(act, kind, hid)

        collect(host("a", False, self.end - 60), host(end=self.end), ovr=ovr)
        self.assertNotIn(("add", "drain", "29"), self.calls)
        self.assertNotIn("29", R.state()["res"])
        self.assertEqual(R.state()["loss"]["29"]["fatal"], ["train"])

    def test_automatic_lock_rechecks_cancelled_snapshot(self):
        R.reserve("29", self.end, auto=True, ovr=self.ovr)
        snapshot = R.state()
        R.cancel("29", self.end, ovr=self.ovr)
        self.calls.clear()
        for reason in ("idle_fast", "grace_stop"):
            self.assertFalse(R.lock_drain("29", self.end, reason=reason, ovr=self.ovr, expected=snapshot)[0])
        self.assertEqual(self.calls, [])
        self.assertNotIn("29", R.state()["res"])

    def test_inflight_old_lease_cannot_overwrite_new_loss(self):
        finish()
        collect(host(end=time.time() + 86400))
        collect(host(fatal=False, end=self.end))
        self.assertEqual(R.state()["loss"]["29"]["fatal"], ["train"])

    def test_held_cannot_be_replaced_by_lock_or_released_by_old_round(self):
        R.reserve("29", self.end, auto=True, ovr=self.ovr)
        collect(host())
        R.begin("29")
        finish()
        self.calls.clear()
        self.assertFalse(R.lock_drain("29", self.end, ovr=self.ovr)[0])
        self.assertFalse(R.unlock_idle_drain("29", self.end, ovr=self.ovr))
        collect(host(end=self.end + 7 * 86400), ovr=self.ovr)
        self.assertEqual(self.calls, [])
        self.assertEqual(R.state()["res"]["29"]["state"], "held")

    def test_failed_drain_does_not_start_unprotected_worker(self):
        collect(host())
        R.begin("29")
        start = mock.Mock()
        with self.assertRaises(P.PlatformError):
            R.after("29", "主机", self.end, start_worker=start, ovr=lambda *a: 1)
        start.assert_not_called()
        self.assertEqual(R.state()["renewing"]["29"]["loss"]["fatal"], ["train"])
        finish()
        self.assertEqual(R.state()["res"]["29"]["state"], "held")

    def test_held_intent_and_generation(self):
        collect(host())
        R.begin("29")
        finish()
        handler = object.__new__(serve.Handler)
        handler._json = lambda code, data: (code, data)
        self.enterContext(mock.patch.object(serve, "active_hosts", return_value=[{"id": "29"}]))
        self.enterContext(mock.patch.object(serve.LK, "ensure_lan", return_value={"ok": True}))
        self.enterContext(mock.patch.object(serve, "snapshot", return_value={"hosts": []}))
        self.enterContext(mock.patch.object(serve, "log"))
        self.enterContext(mock.patch.object(R, "log"))
        remote = self.enterContext(mock.patch.object(R, "override_each", return_value=[{"rc": 0, "out": ""}]))
        post = lambda action: handler._renew("/renew/29/" + action)  # noqa: E731
        first = R.state()["res"]["29"]["t"]
        code, data = post("cancel")
        self.assertEqual(code, 409)
        self.assertIn("恢复放行", data["error"])
        handler._body = lambda: {}
        self.assertEqual(post("release")[0], 409)
        collect(host())
        R.begin("29")
        finish()
        second = R.state()["res"]["29"]["t"]
        handler._body = lambda: {"t": first}
        self.assertEqual(post("release")[0], 409)
        remote.assert_not_called()
        handler._body = lambda: {"t": second}
        self.assertEqual(post("release")[0], 200)
        self.assertEqual(remote.call_count, 2)
        self.assertEqual(post("release")[0], 409)
        self.assertEqual(len(R.wakes()), 1)

    def test_timeout_then_replaced_job_merges_current_fatal_loss(self):
        old_job = {"id": "j1", "createTime": "2026-12-10 10:00:00"}
        new_job = {"id": "j2", "createTime": "2026-12-11 10:00:00"}
        R.begin("29", old_job)
        self.assertIsNone(R.state()["renewing"]["29"]["loss"])
        collect(host())
        self.assertIsNone(R.begin("29", new_job))
        self.assertEqual(R.state()["renewing"]["29"]["job_id"], "j1")
        self.assertEqual(R.state()["renewing"]["29"]["loss"]["fatal"], ["train"])
        finish()
        self.assertEqual(R.state()["res"]["29"]["state"], "held")

    def test_release_records_kept_to_prevent_immediate_re_reserve(self):
        now = time.time()
        end = now + 10 * 3600
        collect(host(end=end))
        R.begin("29")
        R.after("29", "主机", end, start_worker=lambda h: (0, ""), ovr=lambda *a: 0, t=now)
        held_t = R.state()["res"]["29"]["t"]
        handler = object.__new__(serve.Handler)
        handler._json = lambda code, data: (code, data)
        handler._body = lambda: {"t": held_t}
        self.enterContext(mock.patch.object(serve, "active_hosts", return_value=[{"id": "29"}]))
        self.enterContext(mock.patch.object(serve.LK, "ensure_lan", return_value={"ok": True}))
        self.enterContext(mock.patch.object(serve, "snapshot", return_value={"hosts": [{"id": "29", "lease_end": end}]}))
        self.enterContext(mock.patch.object(serve, "log"))
        self.enterContext(mock.patch.object(R, "log"))
        self.enterContext(mock.patch.object(R, "override_each", return_value=[{"rc": 0, "out": ""}]))
        self.assertEqual(handler._renew("/renew/29/release")[0], 200)
        self.assertIn("29", R.state()["kept"])
        called = []
        ovr = lambda *args: (called.append(args), 0)[1]  # noqa: E731
        R.check([host(end=end, fatal=False)], {"29": host(end=end, fatal=False)}, now + 120, ovr=ovr)
        self.assertNotIn("29", R.state()["res"])
        self.assertEqual(called, [])

    def test_shortened_lease_days_not_blocked_by_historical_done_end(self):
        now = time.time()
        created = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 3600))
        F.edit_state("boot.json", lambda b: b.__setitem__("29", {"created": created, "job_id": "j2"}))
        old_7d = now - 3600 + 7 * 86400
        short_3d = now - 3600 + 3 * 86400
        ovr = lambda *args: 0  # noqa: E731
        R.after("29", "主机", old_7d, start_worker=lambda h: (0, ""), ovr=ovr, t=now - 1800)
        R.reserve("29", short_3d, auto=False, ovr=ovr)
        h_cfg = {"29": {"id": "29", "platform": LOCAL_URL, "lease_days": 3, "lease_reserve_h": 24}}
        e = host(end=short_3d, fatal=True)
        e["platform"] = {"job_id": "j2"}
        R.check([e], h_cfg, now, ovr=ovr)
        self.assertEqual(R.state()["loss"]["29"]["fatal"], ["train"])
        self.assertEqual(R.state()["res"]["29"]["state"], "ready")


class ConcurrentTest(MediumTest):
    def test_cancel_during_drain(self):
        fixtures.isolated(self)
        end = time.time() + 36000
        sending, resume, cancelling = threading.Event(), threading.Event(), threading.Event()
        remote = set()

        def ovr(act, kind, hid, *args):
            if hid == "29" and act == "add" and kind == "drain":
                sending.set()
                self.assertTrue(resume.wait(5))
            (remote.add if act == "add" else remote.discard)((hid, kind))
            return 0

        def cancel():
            cancelling.set()
            R.cancel("29", end, ovr=ovr)

        R.reserve("29", end, auto=True, ovr=ovr)
        with ThreadPoolExecutor(3) as pool:
            check = pool.submit(collect, host(end=end), ovr=ovr)
            try:
                self.assertTrue(sending.wait(3))
                undo = pool.submit(cancel)
                self.assertTrue(cancelling.wait(3))
                pool.submit(R.reserve, "b", end, True, ovr).result(3)
                self.assertFalse(undo.done())
            finally:
                resume.set()
            check.result(3)
            undo.result(3)
        self.assertEqual(remote, {("b", "deadline")})
        self.assertNotIn("29", R.state()["res"])
