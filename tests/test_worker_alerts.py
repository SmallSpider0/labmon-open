"""常驻 worker 运维推送。只用合成主机与隔离的看板状态。"""
from __future__ import annotations

import json
from unittest import mock

from labmon import caps, config, health, overview as O, serve, state, util
from tests import fixtures
from tests.sizes import MediumTest, SmallTest


class AlertStepTest(SmallTest):
    def test_threshold_delivery_restart_and_recurrence(self):
        s = {}

        def step(t, bad=True):
            return health.alert_step(s, bad, t, first_s=60, min_hits=3, escalate_s=300)

        self.assertIsNone(step(0))
        self.assertIsNone(step(60))
        self.assertEqual(step(61).phase, "first")
        s["sent"] = ["operator"]
        s = json.loads(json.dumps(s))
        self.assertIsNone(step(299))
        self.assertEqual(step(300).phase, "escalate")
        self.assertIsNone(step(301))
        self.assertIsNone(step(310, False))
        self.assertIsNone(step(320, None))
        self.assertIsNone(step(330, False))
        event = step(340, False)
        self.assertEqual((event.phase, event.recipients), ("recover", ("operator",)))
        for t in (350, 380, 420, 700):
            self.assertIsNone(step(t))
        self.assertIsNone(step(701, False))
        self.assertIsNone(step(702, False))
        for t in (2600, 2630):
            self.assertIsNone(step(t))
        self.assertEqual(step(2660).phase, "first")

    def test_no_receipt_no_recovery_and_higher_level_breaks_cooldown(self):
        s = {}

        def step(t, bad=True, failures=1):
            return health.alert_step(s, bad, t, first_s=5, failures=failures, escalate_hits=2)

        self.assertIsNone(step(0))
        self.assertIsNone(step(1, False))
        self.assertIsNone(step(2, False))
        self.assertIsNone(step(3))
        self.assertEqual(step(8).phase, "first")
        self.assertIsNone(step(9, False))
        self.assertIsNone(step(10, False))
        self.assertIsNone(step(11))
        self.assertEqual(step(16).phase, "first")
        s["sent"] = ["owner"]
        self.assertIsNone(step(17, False))
        self.assertEqual(step(18, False).phase, "recover")
        self.assertIsNone(step(19))
        self.assertIsNone(step(24))
        self.assertEqual(step(25, failures=2).phase, "escalate")


class WorkerAlertTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self, lan="on", primary=True, reset_overview=True)
        self.base = 1800000000
        self.hosts = [{"id": "node-a", "worker": "auto", "standalone": True, "shared": []}]

    def sample(self, dt, *, age=0, alive=True, error=None, lan_off=False, broken=False, stopped=None, deliver=True):
        t = self.base + dt
        entries = []
        for h in self.hosts:
            st = fixtures.fake_status(t=t - age, host=h["id"]) if age is not None and not broken else None
            raw = {"status": st, "clock": t, "worker_alive": alive, "stopped": stopped,
                   "status_error": "无法读取 /synthetic/private" if broken else None}
            e = O._host_entry(h, None if error or lan_off else raw, error, lan_off, None, state.state_dir(), t, pool_map={})
            O._annotate(e, h, [], {}, {}, t)
            self.assertEqual(config.host_owner(h), config.host_owner(e))
            self.assertEqual(caps.supports(caps.host_caps(h), "worker_alert"),
                             caps.supports(caps.caps_of_entry(e), "worker_alert"))
            entries.append(e)
        self.snap = {"hosts": entries, "generated": t}
        groups, personal = {}, {}
        cfg = {h["id"]: h for h in self.hosts}
        self.link = O.health(entries, cfg, t, fleet_ids=set(), groups=groups, user_groups=personal)
        self.personal = personal
        msgs = groups.get("fleet_ops", [])
        if deliver:
            for m in msgs:
                if m.sent:
                    m.sent(["admin"])
        return msgs

    def test_slow(self):
        for t in (179, 180):
            self.assertEqual(self.sample(t, age=t), [])
        self.assertIn("15 分钟", self.sample(900, age=900)[0])
        self.assertIn("升级", self.sample(3600, age=3600)[0])
        self.assertFalse(self.sample(4500, age=4500))
        self.assertFalse(self.sample(4560))
        recovered = self.sample(4620)
        self.assertIn("恢复", recovered[0])
        self.assertIn("分钟", recovered[0])
        self.assertFalse(self.sample(4680))

    def test_exit(self):
        self.hosts[0].pop("worker")
        self.assertFalse(self.sample(0))
        for t in (60, 659):
            self.assertFalse(self.sample(t, age=None, alive=False))
        self.assertIn("不在", self.sample(660, age=None, alive=False)[0])
        self.assertIn("升级", self.sample(3660, age=None, alive=False)[0])
        self.assertFalse(self.sample(3720))
        self.assertIn("恢复", self.sample(3780)[0])

    def test_broken(self):
        for t in (0, 120, 299):
            self.assertFalse(self.sample(t, broken=True))
        msg = self.sample(300, broken=True)
        self.assertEqual(len(msg), 1)
        self.assertIn("状态文件", msg[0])
        self.assertNotIn("private", msg[0])
        self.assertIn("升级", self.sample(1800, broken=True)[0])
        self.assertFalse(self.sample(1860))
        self.assertIn("恢复", self.sample(1920)[0])

    def test_relaunch_consumes_one_exit_code_per_attempt(self):
        secret = "cmd --fake /synthetic/private\nother-job"
        start = mock.Mock(return_value=(3, secret))
        self.assertFalse(self.sample(0, age=600, alive=False))
        with util.freeze_clock(self.base):
            self.assertIn(secret, O.relaunch(self.snap, start)[0])
        first = self.sample(60, age=660, alive=False)
        self.assertEqual(len(first), 1)
        self.assertIn("连续失败 1 次，退出码 3", first[0])
        self.assertFalse(self.sample(120, age=720, alive=False))
        with util.freeze_clock(self.base + 601):
            O.relaunch(self.snap, start)
        self.assertEqual(start.call_count, 2)
        next_msgs = self.sample(660, age=1260, alive=False)
        self.assertTrue(any("升级" in m and "连续失败 2 次" in m for m in next_msgs))
        self.assertFalse(self.sample(720, age=1320, alive=False))
        self.assertFalse(self.sample(780))
        recovery = self.sample(840)
        self.assertTrue(any("自动拉起失败已恢复" in m for m in recovery))
        for text in ("cmd", "/synthetic", "other-job"):
            self.assertNotIn(text, str(first + next_msgs + recovery))
            self.assertNotIn(text, (state.state_dir() / "health.json").read_text())

    def test_recovered_before_next_round_never_alerts(self):
        self.assertFalse(self.sample(0, age=300, alive=False))
        with util.freeze_clock(self.base):
            O.relaunch(self.snap, lambda hid: (1, "不可推送"))
        for t in (60, 120):
            self.assertFalse(self.sample(t))
        self.assertFalse(self.sample(180, age=400, alive=False))

    def test_link_interrupts_confirmation_and_never_recovers_worker(self):
        self.assertFalse(self.sample(0, age=1000))
        self.assertFalse(self.sample(60, error="合成失联"))
        self.assertFalse(self.sample(120, age=1120))
        self.assertTrue(self.sample(180, age=1180))
        self.assertFalse(self.sample(240))
        self.assertFalse(self.sample(300, error="合成失联"))
        self.assertFalse(self.sample(360))
        self.assertIn("恢复", self.sample(420)[0])

    def test_suppression(self):
        for t in (0, 600, 3600):
            self.assertFalse(self.sample(t, age=None, alive=False))
            self.assertFalse(self.sample(t, age=4000, stopped="manual:1"))
            self.assertFalse(self.sample(t, broken=True, stopped="manual:1"))
        for t in (3660, 3720):
            self.assertFalse(self.sample(t, lan_off=True))
        for target, name, value in ((O.LS, "primary", False), (O, "maintenance_hosts", {"node-a"}),
                                    (O.FO, "busy_ops", {"node-a": {"kind": "renew", "label": "续租"}}),
                                    (O.FO, "host_op_grace", {"kind": "renew", "phase": "handoff"})):
            with mock.patch.object(target, name, return_value=value):
                for t in (3800, 3900):
                    self.assertFalse(self.sample(t, age=t))
        self.hosts[0]["returned"] = "合成归还"
        for t in (4000, 4100):
            self.assertFalse(self.sample(t, age=t))

    def test_owner_isolation_and_batch(self):
        self.hosts += [dict(self.hosts[0], id="node-b"),
                       dict(self.hosts[0], id="node-c", owner="owner", users=["shared"]),
                       dict(self.hosts[0], id="node-d", member_auto=True, member_account="member")]
        self.assertFalse(self.sample(180, age=180))
        public = self.sample(900, age=900)
        self.assertEqual(len(public), 1)
        self.assertIn("2 台", public[0])
        self.assertEqual(public[0].count("worker.log"), 1)
        self.assertIn("node-a", public[0])
        self.assertIn("node-b", public[0])
        self.assertNotIn("node-c", public[0])
        self.assertNotIn("node-d", public[0])
        people = self.personal["host_lease"]
        self.assertEqual(set(people), {"member", "owner"})
        self.assertIn("node-c", people["owner"][0])
        self.assertNotIn("node-d", people["owner"][0])
        self.assertNotIn("node-c", people["member"][0])
        with mock.patch.object(serve, "user_hosts", return_value=self.hosts), \
                mock.patch.object(serve.U, "account", side_effect=lambda n: {"name": n}), \
                mock.patch.object(serve, "notify") as notify:
            serve.push_host_users({}, user_groups=self.personal)
        self.assertEqual([c.kwargs["to"] for c in notify.call_args_list], [["owner"], ["member"]])
        for call in notify.call_args_list:
            self.assertEqual(call.kwargs["cat"], "host_lease")
            call.kwargs["sent"](call.kwargs["to"])
        self.hosts[2]["owner"] = "new-owner"
        self.assertFalse(self.sample(960))
        self.assertEqual(self.sample(1020)[0].only, ("admin",))
        self.assertEqual(set(self.personal["host_lease"]), {"member"})

    def test_no_delivery_no_recovery(self):
        self.assertFalse(self.sample(180, age=180))
        msg = self.sample(900, age=900, deliver=False)
        self.assertTrue(msg)
        serve._notify_group(msg, "fleet_ops")
        self.assertFalse(self.sample(960))
        self.assertFalse(self.sample(1020))

    def test_actual_dispatch_filters_new_admin_and_failed_channel(self):
        import os
        from labmon import service

        names = ["a", "b", "c"]

        def fake_push(account):
            return {"push": "ntfy", "include_info": True, "server": "https://notify.invalid", "topic": account, "mute": ["fleet_ops"] if account == "c" else []}

        def fake_send(conf, *args, **kwargs):
            if conf["topic"] == "b":
                raise OSError("合成失败")

        send = self.enterContext(mock.patch.object(service.P, "one", side_effect=fake_send))
        self.enterContext(mock.patch.object(service, "_popup", return_value=False))
        self.enterContext(mock.patch.object(service, "user_push", side_effect=fake_push))
        self.enterContext(mock.patch.object(service, "log"))
        self.enterContext(mock.patch.object(serve.U, "admins", return_value=names))
        self.enterContext(mock.patch.object(serve.U, "account", side_effect=lambda n: {"name": n}))
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("LABMON_NO_NOTIFY")
        self.assertFalse(self.sample(180, age=180))
        msg = self.sample(900, age=900, deliver=False)[0]
        service.notify([msg], cat="fleet_ops", sent=msg.sent).join(5)
        self.assertEqual(send.call_count, 2)
        self.assertFalse(self.sample(960))
        recovery = self.sample(1020)[0]
        self.assertEqual(recovery.only, ("a",))
        names.append("new")
        service.notify([recovery], cat="fleet_ops", only=recovery.only).join(5)
        self.assertEqual(send.call_count, 3)
        self.assertEqual(send.call_args.args[0]["topic"], "a")

    def test_real_ssh_parse_and_notice_groups(self):
        self.hosts.append(dict(self.hosts[0], id="node-p", owner="owner"))
        cfg = {h["id"]: h for h in self.hosts}
        for dt in (0, 300, 360):
            t = self.base + dt
            entries = []
            for h in self.hosts:
                raw = (O.SEP + "\n").join(["{broken", "无关日志", "", f"{t}\npid=32", "", ""])
                e = O._host_entry(h, raw, None, False, None, state.state_dir(), t, pool_map={})
                O._annotate(e, h, [], {}, {}, t)
                self.assertTrue(e["status_error"])
                entries.append(e)
            groups, personal = {}, {}
            notices = O._notices(entries, cfg, t, groups=groups, user_groups=personal)[0]
            self.assertFalse(groups["host_lease"])
            if dt < 360:
                self.assertFalse(groups["fleet_ops"])
                self.assertFalse(personal)
        self.assertEqual(notices, groups["fleet_ops"])
        self.assertIn("node-a", notices[0])
        self.assertNotIn("node-p", str(notices))
        self.assertIn("node-p", personal["host_lease"]["owner"][0])
        self.assertNotIn("无关日志", json.dumps([groups, personal], ensure_ascii=False))

    def test_agent_cached_sample_and_not_two_distinct_updates(self):
        self.hosts[0]["transport"] = "agent"
        self.assertFalse(self.sample(900, age=900))
        self.assertFalse(self.sample(900, age=900))
        self.assertTrue(self.sample(960, age=960))
        self.assertFalse(self.sample(1020))
        self.assertFalse(self.sample(1080, age=60))
        self.assertIn("恢复", self.sample(1140)[0])

    def test_takeover_resets_unconfirmed_hits_preserves_delivery(self):
        self.assertFalse(self.sample(900, age=900))
        with mock.patch.object(O.LS, "primary", return_value=False):
            self.assertFalse(self.sample(960, age=960))
        with mock.patch.object(O.LS, "view", return_value={"id": "second", "since": self.base + 1000}):
            self.assertFalse(self.sample(1020, age=1020))
            self.assertTrue(self.sample(1080, age=1080))
            self.assertFalse(self.sample(1140))
        self.assertFalse(self.sample(1200))
        self.assertIn("恢复", self.sample(1260)[0])

    def test_owner_changed_before_dispatch(self):
        h = self.hosts[0]
        h["owner"] = "first"
        self.sample(180, age=180)
        self.sample(900, age=900)
        self.assertIn("first", self.personal["host_lease"])
        with mock.patch.object(serve, "user_hosts", return_value=[dict(h, owner="second")]), \
                mock.patch.object(serve.U, "account", side_effect=lambda n: {"name": n}), \
                mock.patch.object(serve, "notify") as notify:
            serve.push_host_users({}, user_groups=self.personal)
            notify.assert_not_called()

    def test_partial_file_update_does_not_age_from_old_timestamp(self):
        self.assertFalse(self.sample(800, age=800))
        self.assertFalse(self.sample(900, age=200))
        self.assertIn("15 分钟", self.sample(1600, age=900)[0])
        self.assertFalse(self.sample(4300, age=800))
        self.assertIn("升级", self.sample(7100, age=3600)[0])

    def test_confirmed_down_and_up_are_independent(self):
        self.assertFalse(self.sample(180, age=180))
        self.assertTrue(self.sample(900, age=900))
        self.assertFalse(self.sample(930, error="SSH 超时"))
        self.assertFalse(self.sample(1200, error="SSH 超时"))
        self.assertIn("掉线", self.link[0])
        self.assertFalse(self.sample(1230, age=180))  # SSH 已通，worker 状态仍停滞
        self.assertEqual(self.link, [])
        self.assertFalse(self.sample(1260))
        self.assertIn("恢复连接", self.link[0])
        self.assertIn("状态停滞已恢复", self.sample(1320)[0])

    def test_maintenance_is_scoped_to_the_draining_host(self):
        self.hosts.append(dict(self.hosts[0], id="node-b"))
        state.save_json(config.maintenance_file(), {"version": 1, "hosts": {
            "node-a": {"id": "demo", "state": "executing"},
            "node-b": {"id": "later", "state": "scheduled"},
        }})
        self.assertFalse(self.sample(180, age=180))
        msgs = self.sample(900, age=900)
        self.assertEqual(len(msgs), 1)
        self.assertNotIn("node-a", msgs[0])
        self.assertIn("node-b", msgs[0])
