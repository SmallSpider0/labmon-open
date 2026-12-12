"""平台运维边界。用进程内假平台分开模拟受理、响应与本地记账，不开监听端口。"""
import threading
import time
from pathlib import Path
from unittest import mock

from labmon import fleet as F
from labmon import fleetops as FO
from labmon import lease as LS
from labmon import overview as O
from labmon import platform as P
from labmon import users as U
from tests import fixtures
from tests.sizes import MediumTest


class Platform:
    """保留旧作业，按真实平台的列表、角色、克隆三种结构提供核对证据。"""

    def __init__(self):
        self.user_id = "u1"
        self.token = "test"
        self.calls = []
        self.rows = [self.job("old")]

    @staticmethod
    def job(jid):
        return dict(id=jid, taskName="AA", poolName="P", runningCount=1, createTime=FO.fmt_time(time.time(), year=True, sec=True))

    def jobs(self, name=""):
        self.calls.append("list")
        return [dict(j) for j in self.rows if not name or j["taskName"] == name]

    def roles(self, jid):
        return [{"portMap": {"22": "15002" if jid.startswith("b-") else "15001"}, "gpuTotal": 1}]

    def clone(self, jid):
        second = jid.startswith("b-")
        return {"taskName": "BB" if second else "AA", "poolId": "p2" if second else "p1", "cloneTaskRoleVOList": [
            {"cloneTaskHostPortDTOList": [{"containerPort": 22, "hostPort": 15002 if second else 15001}]}]}

    def stop(self, jid):
        self.calls.append(("stop", jid))
        next(j for j in self.rows if j["id"] == jid)["runningCount"] = 0

    def submit(self, clone):
        self.calls.append("submit")
        if clone["taskName"] == "BB":
            self.rows.insert(0, dict(self.job("b-new"), taskName="BB", poolName="Q"))
        else:
            self.rows.insert(0, self.job("new"))

    def captcha(self):
        self.calls.append("captcha")
        return "demo"

    def login(self, *args):
        self.calls.append("login")


_keepalive = FO.keepalive


class FleetOpsBoundaries(MediumTest):
    def setUp(self):
        fixtures.isolated(self, primary=True)
        self.cfg = fixtures.fleet_cfg(platform="https://example.invalid", platform_user="demo", private_max=None)
        for s in self.cfg["servers"]:
            s.update(job=s["holder"], port=15000 + s["port"])
        self.cli = Platform()
        self.enterContext(mock.patch.object(F, "conf", side_effect=lambda: self.cfg))
        self.enterContext(mock.patch.dict(FO.SESS, cli=self.cli, user="demo", tried=True, at=time.time(), gen=1, manual_out_dir=None))
        self.enterContext(mock.patch.object(FO, "notify"))
        self.forget = self.enterContext(mock.patch.object(F, "forget"))
        self.enterContext(mock.patch.object(FO.FB, "read_pools", return_value={"pools": [], "volumes": [], "images": {}}))
        self.enterContext(mock.patch.object(P, "save_session"))
        self.enterContext(mock.patch.object(P, "drop_session"))
        self.enterContext(mock.patch.object(FO, "keepalive", return_value="已开保活"))

    def run_op(self, kind="renew", ids=("a",), **kw):
        opts = {} if kind == "ka" else dict(pace=0)
        if kind in ("renew", "recover"):
            opts.update(poll=0, wait_s=0, probe=lambda sid: ("idle", ""), ssh_fn=lambda *a, **kw: (0, "", ""),
                        start_worker=lambda _: (0, ""))
        FO.start(kind, self.cfg, list(ids), **{**opts, **kw})
        for th in threading.enumerate():
            if th.name == "fleet-" + kind:
                th.join(3)
                self.assertFalse(th.is_alive())
        op = FO.op()
        self.assertFalse(op["active"])
        return op

    def test_batch_risk_before_any_write(self):
        def probe(sid):
            return ("job", "demo") if sid == "b" else ("idle", "")
        op = self.run_op(ids=("a", "b"), probe=probe)
        self.assertIn("没确认", op["error"])
        self.assertEqual(self.cli.calls, ["list"])
        op = self.run_op(probe=lambda sid: ("job", "demo"), ack=["a"])
        self.assertIsNone(op["error"])
        self.assertEqual(self.cli.calls.count("submit"), 1)

    def test_lease_lost_during_preparation_or_after_stop(self):
        for before_stop in (True, False):
            with self.subTest(before_stop=before_stop):
                LS.set_marker(True, "demo")
                fn = "clone" if before_stop else "stop"
                orig = getattr(self.cli, fn)

                def demote(*args):
                    res = orig(*args)
                    LS.set_marker(False, "demo")
                    return res

                with mock.patch.object(self.cli, fn, side_effect=demote):
                    op = self.run_op()
                self.assertTrue(op["error"])
                self.assertNotIn("submit", self.cli.calls)
                self.assertEqual(self.cli.calls.count(("stop", "old")), int(not before_stop))

    def test_lease_lost_after_captcha(self):
        FO.SESS.update(cli=None, at=None)
        with mock.patch.object(self.cli, "captcha", side_effect=lambda: LS.set_marker(False, "demo")):
            res = FO.auto_relogin_tick(self.cfg, password=lambda _: "demo", client_factory=lambda _: self.cli)
        self.assertEqual(res, {"action": "skip", "reason": "standby"})
        self.assertEqual(self.cli.calls, [])
        self.assertFalse(FO.session(cfg=self.cfg)["tripped"])

    def test_start_outside_locks_with_live_reservation(self):
        orig = threading.Thread.start
        seen = []

        def start(th):
            if th.name == "fleet-renew":
                seen.append((FO.LOCK.locked(), FO._RELOGIN_LOCK.locked(), F._EDIT_LOCK.locked()))
                if not any(seen[-1]):
                    self.assertTrue(FO.op()["active"])
                    self.assertEqual(FO.auto_relogin_tick(self.cfg)["reason"], "op_active")
                    with self.assertRaises(FO.TransientBusyError):
                        FO.start("sync", self.cfg)
            return orig(th)

        with mock.patch.object(threading.Thread, "start", start):
            self.assertIsNone(self.run_op()["error"])
        self.assertEqual(seen, [(False, False, False)])

    def test_thread_start_failure_allows_next_operation(self):
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("未能启动")):
            with self.assertRaisesRegex(RuntimeError, "未能启动"):
                FO.start("renew", self.cfg, ids=["a"])
        self.assertFalse(FO.op().get("active"))
        self.assertIsNone(self.run_op()["error"])

    def test_login_timeout_keeps_reads_free_and_defers_other_ops(self):
        FO.SESS.update(cli=None, at=None)
        entered, resume = threading.Event(), threading.Event()
        result = {}

        def login(*args):
            entered.set()
            resume.wait(3)
            raise TimeoutError("超时")

        def tick():
            return FO.auto_relogin_tick(self.cfg, password=lambda _: "demo", client_factory=lambda _: self.cli)

        with mock.patch.object(self.cli, "login", side_effect=login):
            th = threading.Thread(target=lambda: result.update(tick()))
            th.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(FO.LOCK.locked() or FO._RELOGIN_LOCK.locked())
                self.assertFalse(FO.session(cfg=self.cfg)["logged_in"])
                self.assertEqual(tick()["reason"], "busy")
                with self.assertRaises(FO.TransientBusyError):
                    FO.start("sync", self.cfg)
            finally:
                resume.set()
                th.join(3)
        self.assertEqual(result["action"], "backoff")
        self.assertEqual(tick()["reason"], "backoff")
        self.assertEqual(self.cli.calls, ["captcha"])
        self.assertEqual(FO.reconnect(self.cfg, password=lambda _: "demo", client_factory=lambda _: self.cli)["session"]["state"], "ok")

    def test_accepted_before_boot_write_reconciles_once(self):
        edit = F.edit_state

        def fail_once(name, fn):
            if name == "boot.json" and "submit" in self.cli.calls:
                raise OSError("模拟记账中断")
            return edit(name, fn)

        with mock.patch.object(F, "edit_state", side_effect=fail_once):
            self.assertIn("模拟记账中断", self.run_op()["error"])
        FO.dismiss()
        cut = len(self.cli.calls)
        self.assertIsNone(self.run_op()["error"])
        self.assertEqual(self.cli.calls[cut:], ["list"])
        self.assertEqual(FO.boot()["a"]["job_id"], "new")
        self.assertEqual(self.cli.calls.count("submit"), 1)

    def test_timeout_and_delayed_visibility_never_repeat_submit(self):
        submit = self.cli.submit

        def timeout(c):
            submit(c)
            self.cli.rows[0].update(runningCount=0, waitingCount=1)
            raise TimeoutError("未收到回执")

        end = self.force_period()
        with mock.patch.object(self.cli, "submit", side_effect=timeout):
            op = self.run_op(auto_mode="force", auto_end=end)
        self.assertIn("未收到回执", op["error"])
        self.assertFalse(FO.auto_renew_state()["tried"]["a"]["force"]["ok"])
        new = self.cli.rows.pop(0)
        cut = len(self.cli.calls)
        self.assertTrue(self.run_op()["error"])
        self.cli.rows.insert(0, new)
        self.assertTrue(self.run_op()["error"])
        new.update(runningCount=1, waitingCount=0)
        self.assertIsNone(self.run_op()["error"])
        self.assertEqual(self.cli.calls[cut:], ["list"] * 3)
        self.assertEqual(FO.boot()["a"]["job_id"], "new")

    def test_logout_between_reservation_and_worker_drops_old_client(self):
        start = threading.Thread.start

        def logout_first(th):
            FO.logout(manual=True)
            return start(th)

        with mock.patch.object(threading.Thread, "start", logout_first):
            op = self.run_op(auto_mode="force", auto_end=fixtures.T0)
        self.assertIn("退出", op["error"])
        self.assertEqual(self.cli.calls, [])
        self.assertTrue(FO.session(cfg=self.cfg)["manual_logout"])
        self.assertFalse(FO.auto_renew_state()["tried"])

    def test_demote_at_last_submit_gate_clears_unsent_intent(self):
        mark = FO._srv

        def demote(key, **flags):
            mark(key, **flags)
            if flags.get("submit_sent"):
                LS.set_marker(False, "demo")

        with mock.patch.object(FO, "_srv", side_effect=demote):
            op = self.run_op()
        self.assertTrue(op["error"])
        self.assertNotIn("submit", self.cli.calls)
        self.assertFalse(op["servers"]["a"].get("submit_sent"))
        self.assertNotIn("pending_submit", FO.boot().get("a", {}))

    def test_recover_receipt_lost_then_sync_checks_identity_and_port(self):
        self.cfg["servers"] = self.cfg["servers"][:1]
        self.down_event()
        submit = self.cli.submit

        def timeout(c):
            submit(c)
            raise TimeoutError("未收到回执")

        with mock.patch.object(self.cli, "submit", side_effect=timeout):
            op = self.run_op("recover", down_since=self.since)
        self.assertIn("未收到回执", op["error"])
        self.assertFalse(FO.auto_recover_state()["tried"]["a"]["ok"])
        self.assertNotIn("pending_submit", FO.view(self.cfg)["boot"]["a"])
        cut = len(self.cli.calls)
        self.cli.rows.append(self.cli.job("other"))
        self.assertTrue(self.run_op()["error"])
        self.cli.rows.pop()
        with mock.patch.object(self.cli, "roles", return_value=[{"portMap": {"22": "15002"}}]):
            self.assertTrue(self.run_op()["error"])
        self.assertEqual(FO.boot()["a"]["job_id"], "old")
        self.assertIsNone(self.run_op("sync", ids=())["error"])
        self.assertEqual(self.cli.calls[cut:], ["list"] * 3)
        self.assertEqual(FO.boot()["a"]["clone_job"], "new")
        self.assertNotIn("pending_submit", FO.boot()["a"])
        self.assertIn("started", F._load_state()["a"])
        self.forget.assert_called_once_with(self.cfg["servers"][0])

    def mine_host(self):
        self.cfg["servers"] = []
        FO.C.hosts_file().write_text(
            '[[hosts]]\nid = "a"\nlabel = "AA"\nssh = "root@h"\nport = 15001\n'
            'platform_job = "AA"\nplatform_pool = "P"\nplatform = "https://example.invalid"\n',
            encoding="utf-8")
        return FO.active_hosts()[0]

    def collect_health(self, host, t, error="连接超时", lan_off=False):
        entry = O._host_entry(host, None, error, lan_off, None, O.state_dir(), t)
        O.health([entry], {"a": host}, t, probe=lambda _: True, fleet_cfg=self.cfg)
        O.save_json(O.state_dir() / "snapshot.json", {"hosts": [entry]})
        return entry

    def test_recover_rechecks_masked_health_before_submit(self):
        host = self.mine_host()
        self.down_event()
        self.collect_health(host, self.since)
        down = self.collect_health(host, self.since + 200)
        self.assertEqual(down["health"]["fails"], 2)
        FO._mark_recover_try("a", self.since, time.time())
        jobs, samples = self.cli.jobs, []

        def refresh(name):
            if not samples:
                samples.append(self.collect_health(host, time.time()))
            return jobs(name)

        with mock.patch.object(self.cli, "jobs", side_effect=refresh):
            op = self.run_op("recover", down_since=self.since)
        self.assertIsNone(op["error"])
        self.assertEqual(samples[0]["op_kind"], "recover")
        health = samples[0]["health"]
        self.assertEqual((health["state"], health["fails"], health["since"]), ("renew", 0, None))
        self.assertEqual(self.cli.calls.count("submit"), 1)
        self.assertTrue(FO.auto_recover_state()["tried"]["a"]["ok"])
        self.assertEqual(FO.boot()["a"]["job_id"], "new")
        self.forget.assert_called_once_with(FO.FB.slots(self.cfg)[0])

    def test_recover_rejects_mask_after_reconnection_or_lan_loss(self):
        host = self.mine_host()
        self.down_event()
        jobs = self.cli.jobs
        for lan_off in (True, False):
            self.collect_health(host, self.since)
            self.collect_health(host, self.since + 200)
            FO._mark_recover_try("a", self.since, time.time())

            def refresh(name):
                if not lan_off:
                    self.collect_health(host, time.time(), error=None)
                self.collect_health(host, time.time(), lan_off=lan_off)
                return jobs(name)

            with self.subTest(lan_off=lan_off), mock.patch.object(self.cli, "jobs", side_effect=refresh):
                op = self.run_op("recover", down_since=self.since)
                self.assertIsNone(op["error"])
                self.assertNotIn("submit", self.cli.calls)
                self.assertNotIn("a", FO.auto_recover_state()["tried"])
        self.assertEqual(self.cli.calls, ["list", "list"])

    def test_recover_mask_preserves_new_event_at_reservation(self):
        host = self.mine_host()
        self.down_event()
        later = self.since + 100
        self.collect_health(host, later)
        self.collect_health(host, later + 200)
        FO._mark_recover_try("a", later, time.time())
        start = threading.Thread.start

        def refresh(th):
            entry = self.collect_health(host, time.time())
            self.assertEqual(entry["health"]["state"], "renew")
            start(th)

        with mock.patch.object(threading.Thread, "start", refresh):
            self.run_op("recover", down_since=self.since)
        self.assertEqual(self.cli.calls, [])
        self.assertEqual(FO.auto_recover_state()["tried"]["a"]["since"], later)

    def test_sync_resumes_submit_beyond_first_fifty(self):
        self.cfg["servers"] = self.cfg["servers"][:1]
        self.lose_receipt()
        # 首页只见已停的旧作业，其余位置均被无关作业占用。
        self.cli.rows.insert(0, self.cli.rows.pop())
        self.cli.rows[1:1] = [dict(self.cli.job(str(i)), taskName="XX", runningCount=0) for i in range(49)]
        jobs = self.cli.jobs
        with mock.patch.object(self.cli, "jobs", side_effect=lambda name="": jobs(name)[:50]) as query:
            op = self.run_op("sync", ids=())
        self.assertIsNone(op["error"])
        self.assertEqual(query.call_args_list, [mock.call(), mock.call("AA")])
        self.assertEqual(FO.boot()["a"]["clone_job"], "new")
        self.assertNotIn("pending_submit", FO.boot()["a"])
        self.assertEqual(self.cli.calls.count("submit"), 1)

    def test_sync_named_lookup_cannot_bypass_owner_or_repeat(self):
        self.cfg["servers"] = self.cfg["servers"][:1]
        pending = self.lose_receipt()
        self.cli.rows[0]["userId"] = "u2"
        jobs = self.cli.jobs
        with mock.patch.object(self.cli, "jobs", side_effect=lambda name="": jobs(name) if name else []) as query:
            self.assertIsNone(self.run_op("sync", ids=())["error"])
        self.assertEqual(query.call_args_list, [mock.call(), mock.call("AA")])
        self.assertEqual(FO.boot()["a"]["pending_submit"], pending)
        self.forget.assert_not_called()

    def test_sync_demotion_before_ssh_cleanup_keeps_pending(self):
        self.cfg["servers"] = self.cfg["servers"][:1]
        pending = self.lose_receipt()
        clone = self.cli.clone

        def demote(jid):
            LS.set_marker(False, "demo")
            return clone(jid)

        with mock.patch.object(self.cli, "clone", side_effect=demote):
            self.assertTrue(self.run_op("sync", ids=())["error"])
        self.forget.assert_not_called()
        self.assertEqual(FO.boot()["a"]["pending_submit"], pending)

    def test_sync_cleanup_interruption_retries_only_cleanup(self):
        self.cfg["servers"] = self.cfg["servers"][:1]
        pending = self.lose_receipt()
        self.forget.side_effect = [TimeoutError("清理超时"), None]
        self.assertIn("清理超时", self.run_op("sync", ids=())["error"])
        self.assertEqual(FO.boot()["a"]["pending_submit"], pending)
        self.assertIsNone(self.run_op("sync", ids=())["error"])
        self.assertNotIn("pending_submit", FO.boot()["a"])
        self.assertEqual(self.forget.call_count, 2)
        self.assertEqual(self.cli.calls.count("submit"), 1)

    def test_sync_clears_old_ssh_before_continue(self):
        self.mine_host()
        self.lose_receipt(probe_mine=lambda _: ("idle", ""))
        slot = FO.FB.slots(self.cfg)[0]
        forget = mock.Mock()
        self.assertIsNone(self.run_op("sync", ids=(), forget_fn=forget)["error"])
        self.assertNotIn("pending_submit", FO.boot()["a"])
        self.assertEqual(FO.boot()["a"]["job_id"], "new")
        forget.assert_called_once_with(slot)

        def ssh(s, cmd, timeout):
            return (0 if forget.called else 255, "", "")

        start_worker = mock.Mock(return_value=(0, ""))
        op = self.run_op("ka", ssh_fn=ssh, ssh_wait_s=0, start_worker=start_worker, forget_fn=forget)
        self.assertIsNone(op["error"])
        start_worker.assert_called_once_with("a")
        self.assertIsNone(self.run_op("sync", ids=(), forget_fn=forget)["error"])
        forget.assert_called_once_with(slot)
        self.assertEqual(self.cli.calls.count("submit"), 1)

    def test_busy_relogin_preserves_both_renew_modes_and_down_event(self):
        now = time.time()
        FO.SESS.update(at=now - 40 * 3600)
        self.cfg.update(auto_renew=True, auto_recover=True)
        F.edit_state("boot.json", lambda b: b.update(a={"clone": self.cli.clone("old")}))
        entered, release = threading.Event(), threading.Event()

        def login(*args):
            entered.set()
            release.wait(4)

        with mock.patch.object(self.cli, "login", side_effect=login):
            th = threading.Thread(target=FO.auto_relogin_tick, args=(self.cfg,),
                                  kwargs={"password": lambda _: "demo", "client_factory": lambda _: self.cli})
            th.start()
            try:
                self.assertTrue(entered.wait(2))
                for left in (36000, 1200):
                    F.edit_state("state.json", lambda d: d.update(a={
                        "started": now + left - 7 * 86400, "sample": {"state": "keepalive", "work": []}}))
                    self.assertEqual(FO.auto_renew_tick(self.cfg, hosts=[], t=now), [])
                    self.assertFalse(FO.auto_renew_state()["tried"])
                F.edit_state("state.json", lambda d: d.update(a={"fails": 3, "down": True, "since": now - 400}))
                self.assertEqual(FO.auto_recover_tick(self.cfg, hosts=[], t=now), [])
                self.assertFalse(FO.auto_recover_state()["tried"])
                self.assertEqual(self.cli.calls, ["captcha"])
            finally:
                release.set()
                th.join(3)
        self.assertFalse(th.is_alive())
        self.assertFalse(FO._platform_busy())

    def test_mixed_batch_after_second_receipt_lost_never_replaces_first(self):
        self.cli.rows.append(dict(self.cli.job("b-old"), taskName="BB", poolName="Q"))
        submit = self.cli.submit

        def timeout_second(c):
            submit(c)
            if c["taskName"] == "BB":
                raise TimeoutError("第二台丢回执")

        with mock.patch.object(self.cli, "submit", side_effect=timeout_second):
            op = self.run_op(ids=("a", "b"))
        self.assertIn("第二台丢回执", op["error"])
        self.assertEqual(FO.boot()["a"]["job_id"], "new")
        cut = len(self.cli.calls)
        self.assertIn("核对", self.run_op(ids=("a", "b"))["error"])
        self.assertEqual(self.cli.calls[cut:], [])
        self.assertIsNone(self.run_op(ids=("b",))["error"])
        self.assertEqual(self.cli.calls[cut:], ["list"])
        self.assertEqual(FO.boot()["b"]["job_id"], "b-new")

    def force_period(self):
        self.cfg.update(auto_renew=True)
        end = round(time.time()) + 900
        F.edit_state("state.json", lambda d: d.update(a={"started": end - 7 * 86400}))
        FO._mark_auto_try("a", end, "force", time.time())
        return end

    def down_event(self):
        self.since = round(time.time()) - 400
        self.cfg.update(auto_recover=True)
        self.cli.rows[0]["runningCount"] = 0
        F.edit_state("state.json", lambda d: d.update(a={"fails": 3, "down": True, "since": self.since}))
        F.edit_state("boot.json", lambda d: d.update(a={"clone": self.cli.clone("old"), "job_id": "old"}))

    def lose_receipt(self, **kw):
        send = self.cli.submit

        def timeout(c):
            send(c)
            raise TimeoutError("回执丢失")

        with mock.patch.object(self.cli, "submit", side_effect=timeout):
            self.assertIn("回执丢失", self.run_op(**kw)["error"])
        return FO.boot()["a"]["pending_submit"]

    def test_logout_during_probe(self):
        def probe(sid):
            FO.logout(manual=True)
            return "idle", ""

        self.assertIn("退出", self.run_op(probe=probe)["error"])
        self.assertNotIn(("stop", "old"), self.cli.calls)
        self.assertNotIn("submit", self.cli.calls)

    def test_logout_after_stop(self):
        stop = self.cli.stop

        def stop_then_logout(jid):
            stop(jid)
            FO.logout(manual=True)

        with mock.patch.object(self.cli, "stop", side_effect=stop_then_logout):
            self.assertIn("退出", self.run_op()["error"])
        self.assertNotIn("submit", self.cli.calls)
        self.assertNotIn("pending_submit", FO.boot().get("a", {}))

    def test_logout_before_second_host(self):
        self.cli.rows.append(dict(self.cli.job("b-old"), taskName="BB", poolName="Q"))
        FO.keepalive.side_effect = lambda *a: FO.logout(manual=True) and "已开保活"
        self.assertIn("退出", self.run_op(ids=("a", "b"))["error"])
        self.assertEqual(FO.boot()["a"]["job_id"], "new")
        self.assertNotIn(("stop", "b-old"), self.cli.calls)
        self.assertEqual(self.cli.calls.count("submit"), 1)

    def test_logout_before_on_demand_login(self):
        FO.SESS.update(cli=None, at=None)
        login = FO.login

        def expired(*a, **kw):
            FO.logout(manual=True)
            return login(*a, **kw)

        with mock.patch.object(FO, "login", side_effect=expired):
            op = self.run_op(password=lambda _: "demo", client_factory=lambda _: self.cli)
        self.assertIn("退出", op["error"])
        self.assertEqual(self.cli.calls, [])
        self.assertTrue(FO.session(cfg=self.cfg)["manual_logout"])

    def test_logout_after_submission_keeps_receipt(self):
        send = self.cli.submit

        def logout(c):
            send(c)
            FO.logout(manual=True)

        with mock.patch.object(self.cli, "submit", side_effect=logout):
            self.assertIn("退出", self.run_op()["error"])
        self.assertEqual(FO.boot()["a"]["pending_submit"]["state"], "submitted")
        FO.keepalive.assert_not_called()

    def test_real_login_demoted_while_fetching_public_key(self):
        FO.SESS.update(cli=None, at=None)
        cli = P.Client(self.cfg["platform"])
        calls = []

        def transport(method, path, body=None):
            calls.append(method)
            return "demo" if method == "GET" else {"token": "demo"}

        def public_key():
            LS.set_marker(False, "demo")
            return (1, 1)

        with mock.patch.object(cli, "call", side_effect=transport), mock.patch.object(cli, "public_key", public_key), \
             mock.patch.object(P, "rsa_encrypt", return_value="demo"):
            result = FO.auto_relogin_tick(self.cfg, password=lambda _: "demo", client_factory=lambda _: cli)
        self.assertEqual(calls, ["GET"])
        self.assertEqual(result["reason"], "standby")

    def test_demoted_during_recovery_clone_preserves_evidence(self):
        self.lose_receipt()
        clone = self.cli.clone

        def demote(jid):
            value = clone(jid)
            LS.set_marker(False, "demo")
            return value

        with mock.patch.object(self.cli, "clone", side_effect=demote):
            op = self.run_op()
        FO.keepalive.assert_not_called()
        self.assertTrue(op["error"])
        rec = FO.boot()["a"]
        self.assertTrue(rec.get("pending_submit") or rec.get("job_id") == "new")

    def test_other_owner_then_old_and_queued_candidates(self):
        send = self.cli.submit

        def other(c):
            send(c)
            self.cli.rows[0]["userId"] = "u2"

        with mock.patch.object(self.cli, "submit", side_effect=other):
            self.assertTrue(self.run_op()["error"])
        new = self.cli.rows[0]
        new["userId"] = "u1"
        for fields in ({"userId": "u2"}, {"userName": "other"}, {"createTime": "2001-01-01 00:00:00"},
                       {"createTime": None}, {"poolId": "p2"}):
            with self.subTest(fields=fields), mock.patch.dict(new, fields):
                self.assertTrue(self.run_op()["error"])
        self.cli.rows.append(dict(self.cli.job("waiting"), runningCount=0, waitingCount=1))
        self.assertTrue(self.run_op()["error"])
        self.assertIn("pending_submit", FO.boot()["a"])
        self.cli.rows.pop()
        self.assertIsNone(self.run_op()["error"])
        self.assertEqual(self.cli.calls.count("submit"), 1)

    def test_normal_poll_checks_role_and_recovery_checks_pool(self):
        roles, clone = self.cli.roles, self.cli.clone
        with mock.patch.object(self.cli, "roles", side_effect=lambda j: roles("b-new" if j == "new" else j)):
            self.assertTrue(self.run_op()["error"])
        with mock.patch.object(self.cli, "clone", side_effect=lambda j: dict(clone(j), poolId="p2")):
            self.assertTrue(self.run_op()["error"])
        self.assertIn("pending_submit", FO.boot()["a"])
        self.assertEqual(self.cli.calls.count("submit"), 1)

    def test_portless_submit_still_rejects_explicit_old_creation(self):
        """精简列表可以省略时间，明确早于提交的记录不能认领。"""
        row = dict(id="new", taskName="AA", poolName="P", runningCount=1)
        cli = mock.Mock(user_id=None)
        cli.submit.return_value = None
        cli.jobs.side_effect = [[], [dict(row, id="old", createTime="2001-01-01 00:00:00")], [row]]
        result = FO.submit_job(FO._Run(0), cli, "a", {"taskName": "AA"}, "AA", "P", wait_s=1, poll=0)
        self.assertEqual(result, row)
        self.assertEqual(cli.jobs.call_count, 3)
        cli.submit.assert_called_once()

    def test_pending_port_must_match_registration(self):
        self.cfg["servers"] = self.cfg["servers"][:1]
        self.lose_receipt()
        for port in (15002, None):
            with self.subTest(port=port):
                F.edit_state("boot.json", lambda b: b["a"]["pending_submit"].update(port=port))
                self.assertTrue(self.run_op()["error"])
                self.run_op("sync", ids=())
                self.assertIn("pending_submit", FO.boot()["a"])
                self.assertNotIn("job_id", FO.boot()["a"])
        self.assertEqual(self.cli.calls.count("submit"), 1)
        FO.keepalive.assert_not_called()

    def test_returned_id_prevents_claiming_different_job(self):
        send = self.cli.submit

        def submit(c):
            send(c)
            return {"id": "expected"}

        with mock.patch.object(self.cli, "submit", side_effect=submit):
            self.assertTrue(self.run_op()["error"])
        self.assertTrue(self.run_op()["error"])
        self.cli.rows[0]["id"] = "expected"
        self.assertIsNone(self.run_op()["error"])
        self.assertEqual(FO.boot()["a"]["job_id"], "expected")

    def test_old_force_after_manual_renewal_is_cancelled(self):
        end = self.force_period()
        self.assertIsNone(self.run_op()["error"])
        cut = len(self.cli.calls)
        self.run_op(auto_mode="force", auto_end=end, ack=["a"])
        self.assertEqual(self.cli.calls[cut:], [])
        self.assertFalse(FO.auto_renew_state()["tried"])

    def test_recovery_queue_after_first_check_cancels_attempt(self):
        self.down_event()

        def launch(kind, cfg, **kw):
            self.cli.rows.append(dict(self.cli.job("waiting"), runningCount=0, waitingCount=1))
            self.run_op(kind, **kw)

        FO.auto_recover_tick(self.cfg, hosts=[], start_fn=launch, notify_fn=mock.Mock())
        self.assertEqual(self.cli.calls, ["list", "list"])
        self.assertFalse(FO.auto_recover_state()["tried"])

    def test_damaged_or_unreadable_boot_never_stops(self):
        path = F.state_file("boot.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"{")
        self.assertTrue(self.run_op()["error"])
        self.assertEqual(path.read_bytes(), b"{")
        path.write_bytes(b'{"a": {}}')
        read = Path.read_text

        def broken(p, *a, **kw):
            if p == path:
                raise OSError("读取失败")
            return read(p, *a, **kw)

        with mock.patch.object(Path, "read_text", broken):
            self.assertTrue(self.run_op()["error"])
        self.assertEqual(path.read_bytes(), b'{"a": {}}')
        self.assertNotIn(("stop", "old"), self.cli.calls)

    def test_old_notify_error_cannot_release_new_operation(self):
        entered, release = threading.Event(), threading.Event()
        jobs = self.cli.jobs

        def block(name=""):
            if threading.current_thread().name == "fleet-sync":
                entered.set()
                release.wait(4)
            return jobs(name)

        def notify(*a, **kw):
            if not entered.is_set():
                FO.start("sync", self.cfg, pace=0)
                entered.wait(3)
                raise RuntimeError("通知失败")

        with mock.patch.object(FO, "notify", side_effect=notify), mock.patch.object(self.cli, "jobs", side_effect=block):
            try:
                FO.start("renew", self.cfg, ids=["a"], pace=0, poll=0, probe=lambda _: ("idle", ""), forget_fn=lambda _: None)
                self.assertTrue(entered.wait(3))
                for th in threading.enumerate():
                    if th.name == "fleet-renew":
                        th.join(2)
                self.assertTrue(FO.op()["active"])
                self.assertIsNone(FO.op()["error"])
                with self.assertRaises(FO.TransientBusyError):
                    FO.start("sync", self.cfg)
            finally:
                release.set()
                for th in threading.enumerate():
                    if th.name == "fleet-sync":
                        th.join(3)

    def test_pre_submit_interruption_can_retry(self):
        mark = FO._srv

        def interrupt(key, **kw):
            if kw.get("submit_sent"):
                raise OSError("进度中断")
            mark(key, **kw)

        with mock.patch.object(FO, "_srv", side_effect=interrupt):
            self.assertIn("进度中断", self.run_op()["error"])
        self.assertNotIn("submit", self.cli.calls)
        self.assertEqual(FO.boot()["a"]["pending_submit"]["state"], "pre_submit")
        self.assertIsNone(self.run_op()["error"])
        self.assertEqual(self.cli.calls.count("submit"), 1)

    def test_confirmed_terminal_failure_unlocks_next_request(self):
        send = self.cli.submit

        def fail(c):
            send(c)
            self.cli.rows[0].update(id="failed", runningCount=0, status="FAILED")

        with mock.patch.object(self.cli, "submit", side_effect=fail):
            self.assertIn("失败终态", self.run_op()["error"])
        self.assertEqual(FO.boot()["a"]["pending_submit"]["state"], "failed")
        self.assertIsNone(self.run_op()["error"])
        self.assertEqual(self.cli.calls.count("submit"), 2)

    def test_forget_and_drop_remove_old_registration(self):
        self.lose_receipt()
        rec = FO.boot()["a"]
        FO._forget_id("a")
        self.assertNotIn("pending_submit", FO.boot()["a"])
        F.edit_state("boot.json", lambda b: b.update(a=rec))
        F.edit_state("boot.json", lambda b: FO._mark_dropped(b, self.cfg["servers"][0], {}, pending=False))
        self.assertNotIn("pending_submit", FO.boot()["a"])

    def test_old_logout_cannot_drop_new_session(self):
        FO.SESS.update(user=None)
        paused, resume = threading.Event(), threading.Event()
        conf = FO.platform_conf
        actions = []

        def delayed(cfg):
            if threading.current_thread().name == "old-logout":
                paused.set()
                resume.wait(4)
            return conf(cfg)

        P.drop_session.side_effect = lambda user: actions.append("删除")
        P.save_session.side_effect = lambda *a: actions.append("保存")
        with mock.patch.object(FO, "platform_conf", side_effect=delayed):
            th = threading.Thread(target=FO.logout, kwargs={"manual": True}, name="old-logout")
            th.start()
            try:
                self.assertTrue(paused.wait(2))
                FO.reconnect(self.cfg, password=lambda _: "demo", client_factory=lambda _: self.cli)
            finally:
                resume.set()
                th.join(3)
        self.assertEqual(actions, ["保存"])
        self.assertFalse(FO.session(cfg=self.cfg)["manual_logout"])

    def test_busy_gentle_rollback_failure_preserves_attempt(self):
        now = time.time()
        slot = dict(self.cfg["servers"][0], mine=True)
        busy = mock.Mock(side_effect=FO.TransientBusyError("繁忙"))
        with mock.patch.object(FO.R, "lock_drain", return_value=(True, "")), \
             mock.patch.object(FO.R, "unlock_idle_drain", side_effect=OSError("回滚失败")) as unlock:
            FO._start_gentle_renew(self.cfg, slot, "a", "示例", "p", 7200, now + 7200, "空闲", now,
                                   3600, {}, {}, mock.Mock(), busy, [])
        unlock.assert_called_once()
        self.assertFalse(FO.auto_renew_state()["tried"])

    def test_on_demand_login_advances_generation(self):
        FO.SESS.update(cli=None, at=None)
        op = self.run_op(password=lambda _: "demo", client_factory=lambda _: self.cli)
        self.assertIsNone(op["error"])
        self.assertEqual(FO.SESS["gen"], 2)
        self.assertEqual(self.cli.calls.count("login"), 1)
        self.assertEqual(self.cli.calls.count("submit"), 1)

    def test_client_identity_changes_without_generation(self):
        def probe(sid):
            with FO.LOCK:
                FO.SESS["cli"] = Platform()
            return "idle", ""

        self.assertIn("变更", self.run_op(probe=probe)["error"])
        self.assertNotIn(("stop", "old"), self.cli.calls)

    def test_keepalive_rechecks_lease_on_every_attempt(self):
        def first(*args):
            LS.set_marker(False, "demo")
            return "ssh", ""

        with mock.patch.object(F, "ka_start", side_effect=first) as start:
            with self.assertRaises(FO.C.ConfigError):
                _keepalive(self.cfg["servers"][0], self.cfg, mock.Mock(), 0, 1)
        start.assert_called_once()

    def test_queued_competitor_blocks_normal_poll_and_sync(self):
        send = self.cli.submit

        def collision(c):
            send(c)
            self.cli.rows.append(dict(self.cli.job("other"), runningCount=0, waitingCount=1))

        with mock.patch.object(self.cli, "submit", side_effect=collision):
            self.assertTrue(self.run_op()["error"])
        self.cfg["servers"] = self.cfg["servers"][:1]
        cut = len(self.cli.calls)
        self.run_op("sync", ids=())
        self.assertEqual(self.cli.calls[cut:], ["list"])
        self.assertIn("pending_submit", FO.boot()["a"])
        self.assertNotIn("job_id", FO.boot()["a"])
        self.forget.assert_not_called()
        FO.keepalive.assert_not_called()

    def test_stopped_reopen_reuses_last_list_to_prevent_duplicate(self):
        self.cli.rows[0].update(runningCount=0)
        jobs = self.cli.jobs

        def queued(name):
            if self.cli.calls:
                self.cli.rows.append(dict(self.cli.job("other"), runningCount=0, waitingCount=1))
            return jobs(name)

        with mock.patch.object(self.cli, "jobs", side_effect=queued):
            self.assertIn("排队", self.run_op()["error"])
        self.assertEqual(self.cli.calls, ["list", "list"])

    def test_recovery_terminal_failure_only_unlocks_matching_job(self):
        self.lose_receipt()
        self.cli.rows[0].update(runningCount=0, status="FAILED", userId="u2")
        self.assertTrue(self.run_op()["error"])
        self.assertEqual(FO.boot()["a"]["pending_submit"]["state"], "submitted")
        self.cli.rows[0]["userId"] = "u1"
        self.assertIn("失败终态", self.run_op()["error"])
        self.assertEqual(FO.boot()["a"]["pending_submit"]["state"], "failed")
        self.assertEqual(self.cli.calls.count("submit"), 1)

    def test_aged_submission_requires_audited_resolution(self):
        p = self.lose_receipt()
        self.cli.rows.pop(0)
        now = p["submitted_at"] + FO._PENDING_REVIEW_S + 1
        self.assertIn("人工核对", FO._pending_notices(now)[0])
        self.assertEqual(FO._pending_notices(now + 1), [])
        self.assertTrue(self.run_op()["error"])
        self.assertEqual(self.cli.calls.count("submit"), 1)
        who = U.check({"Authorization": "Bearer " + fixtures.make_token("demo")}, "admin", admin=True)
        with self.assertRaises(P.PlatformError):
            FO.resolve_pending_submit("a", "wrong", who=who, entry="lan", outcome="not_accepted")
        with self.assertRaises(P.PlatformError):
            FO.resolve_pending_submit("a", p["submit_id"], who=who, entry="public", outcome="not_accepted")
        with mock.patch.object(FO, "log_events", side_effect=OSError("审计失败")):
            with self.assertRaises(OSError):
                FO.resolve_pending_submit("a", p["submit_id"], who=who, entry="lan", outcome="not_accepted")
        self.assertIn("pending_submit", FO.boot()["a"])
        with mock.patch.object(FO, "log_events", wraps=FO.log_events) as events:
            FO.resolve_pending_submit("a", p["submit_id"], who=who, entry="lan", outcome="not_accepted")
        event = events.call_args.args[0][0]
        self.assertEqual(event["who"], who.name)
        self.assertIn(p["submit_id"], event["msg"])
        self.assertNotIn("pending_submit", FO.boot()["a"])

    def test_same_alias_recreated_cannot_consume_previous_receipt(self):
        self.lose_receipt()
        self.cfg["servers"][0] = dict(self.cfg["servers"][0])
        F.edit_state("boot.json", lambda b: b["a"].update(registration_id="different"))
        self.assertIn("登记不符", self.run_op()["error"])
        self.assertNotIn("job_id", FO.boot()["a"])
        self.assertEqual(self.cli.calls.count("submit"), 1)
        FO.keepalive.assert_not_called()

    def test_force_skip_before_stop_and_outside_window(self):
        end = self.force_period()
        self.cfg["force_renew_min"] = 5
        self.run_op(auto_mode="force", auto_end=end, ack=["a"])
        self.assertFalse(FO.auto_renew_state()["tried"])
        self.assertEqual(self.cli.calls, [])
        self.cfg["force_renew_min"] = 30
        FO._mark_auto_try("a", end, "force", time.time())

        def skip(sid):
            F.edit_state("auto_renew.json", lambda d: d.update(skip={sid: {"lease_end": end}}))
            return "idle", ""

        self.run_op(auto_mode="force", auto_end=end, ack=["a"], probe=skip)
        self.assertEqual(self.cli.calls, ["list"])
        self.assertFalse(FO.auto_renew_state()["tried"])

    def test_recover_new_down_event_does_not_lose_its_own_attempt(self):
        self.down_event()
        later = self.since + 120
        F.edit_state("state.json", lambda d: d["a"].update(since=later))
        FO._mark_recover_try("a", later, time.time())
        self.run_op("recover", down_since=self.since)
        self.assertEqual(self.cli.calls, [])
        self.assertEqual(FO.auto_recover_state()["tried"]["a"]["since"], later)

    def test_old_op_progress_and_finish_cannot_touch_new_operation(self):
        old = FO._Run(0, op_id="first")
        expected = dict(op_id="second", active=True, servers={}, steps=[{"state": "wait"}])
        F.edit_state("op.json", lambda d: d.update(expected))
        old.mark("run")
        FO._srv("a", op_id=old.op_id, stopped=True)
        old.fail(RuntimeError("旧错误"))
        old.done("旧完成")
        self.assertEqual(FO.load_json(F.state_file("op.json"), {}), expected)

    def test_boot_read_failure_during_locked_update_is_not_an_empty_file(self):
        self.lose_receipt()
        path = F.state_file("boot.json")
        before = path.read_bytes()
        with mock.patch.object(F, "load_json", return_value={}):
            with self.assertRaises(P.PlatformError):
                FO._edit_boot(lambda b: b.clear())
        self.assertEqual(path.read_bytes(), before)

    def test_force_with_competing_queue_cancels_before_stop(self):
        end = self.force_period()
        self.cli.rows.append(dict(self.cli.job("waiting"), runningCount=0, waitingCount=1))
        self.run_op(auto_mode="force", auto_end=end, ack=["a"])
        self.assertEqual(self.cli.calls, ["list"])
        self.assertFalse(FO.auto_renew_state()["tried"])

    def test_persistent_save_waits_for_inflight_delete_outside_memory_lock(self):
        entered, saving, resume = threading.Event(), threading.Event(), threading.Event()
        persist = FO._persist_session
        actions = []

        def deleting(user):
            entered.set()
            resume.wait(3)
            actions.append("删除")

        def pending(user, gen, cli=None, at=None):
            if cli is not None:
                saving.set()
            return persist(user, gen, cli, at)

        def reconnect():
            FO.reconnect(self.cfg, password=lambda _: "demo", client_factory=lambda _: self.cli)

        P.drop_session.side_effect = deleting
        P.save_session.side_effect = lambda *a: actions.append("保存")
        with mock.patch.object(FO, "_persist_session", side_effect=pending):
            old = threading.Thread(target=FO.logout, kwargs={"manual": True})
            new = threading.Thread(target=reconnect)
            old.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(FO.LOCK.locked())
                new.start()
                self.assertTrue(saving.wait(2))
                self.assertTrue(FO._session_lock("demo").locked())
                self.assertFalse(FO.LOCK.locked())
                self.assertEqual(actions, [])
            finally:
                resume.set()
                old.join(3)
                if new.ident:
                    new.join(3)
        self.assertEqual(actions, ["删除", "保存"])
        self.assertFalse(FO.session(cfg=self.cfg)["manual_logout"])

    def test_recreated_alias_gets_independent_submission(self):
        old = self.lose_receipt()
        s = self.cfg["servers"][0]
        FO._drop({"remove": lambda sid: self.cfg["servers"].remove(s)}, s, {"holder": s["holder"]})
        self.cfg["servers"].append(dict(s))
        self.cli.rows[0].update(id="previous", runningCount=0)
        new = self.lose_receipt()
        self.assertNotEqual(new["registration_id"], old["registration_id"])
        self.assertNotEqual(new["submit_id"], old["submit_id"])
        self.assertNotIn("dropped", FO.boot()["a"])
        self.assertIsNone(self.run_op()["error"])
        self.assertEqual(self.cli.calls.count("submit"), 2)
