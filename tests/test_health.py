"""主机掉线与恢复的迟滞、维护窗和手机冷却。"""
from unittest import mock

from labmon import health as H, maint, overview as O
from labmon.state import state_dir
from tests.fixtures import isolated
from tests.sizes import SmallTest


class LinkNotificationTest(SmallTest):
    def setUp(self):
        isolated(self)
        self.h = {"id": "a", "ssh": "demo.invalid", "port": 22}

    def sample(self, t, ok):
        e = O._host_entry(self.h, None, None if ok else "ssh 超时", False, None, state_dir(), t)
        O._annotate(e, self.h, [], {}, {}, t)
        users = {}
        msgs = O.health([e], {"a": self.h}, t, fleet_ids=set(), per_host=users)
        self.assertEqual(users.get("a", []), msgs)
        return e["health"]["state"], msgs

    def test_personal_down_uses_last_running_not_waiting(self):
        self.h.update(standalone=True, owner="demo", share="private")

        def sample(t, running=None, error=None):
            raw = None if running is None else {"status": {"running": running, "waiting": [{"project": "demo"}]}}
            e = O._host_entry(self.h, raw, error, False, None, state_dir(), t)
            users = {}
            self.assertFalse(O.health([e], {"a": self.h}, t, fleet_ids=set(), per_host=users))
            return e["health"]["state"], users.get("a", [])

        sample(10, [{"project": "demo"}])
        sample(20, [])
        sample(30, error="断开")
        self.assertEqual(sample(230, error="断开"), ("down", []))
        sample(240, [])
        sample(250, [])
        start = 300
        sample(start, [{"project": "demo"}])
        sample(start + 10, error="断开")
        state, messages = sample(start + 210, [], "断开")
        self.assertEqual((state, messages[0].severity), ("down", "urgent"))

    def test_two_good_samples_and_cooldown(self):
        self.sample(100, False)
        state, msgs = self.sample(300, False)
        self.assertEqual((state, msgs[0].severity), ("down", "urgent"))
        for t, ok in ((310, True), (320, False), (330, True)):
            self.assertEqual(self.sample(t, ok), ("down", []))
        self.assertEqual(len(self.sample(340, True)[1]), 1)
        self.sample(350, False)
        self.assertEqual(self.sample(550, False), ("down", []))
        self.assertEqual(self.sample(555, False), ("down", []))
        self.sample(560, True)
        self.assertEqual(self.sample(570, True), ("ok", []))
        self.sample(340 + H.ALERT_COOLDOWN_S, False)
        self.assertEqual(len(self.sample(540 + H.ALERT_COOLDOWN_S, False)[1]), 1)

    def test_maintenance_end_rechecks_failure_once(self):
        for t, context in [(0, mock.patch.object(maint, "until", return_value=500)),
                           (6000, mock.patch.object(O, "maintenance_hosts", return_value={"a"}))]:
            with context:
                self.sample(t + 100, False)
                for dt in (300, 400):
                    self.assertEqual(self.sample(t + dt, False), ("down", []))
            state, msgs = self.sample(t + 600, False)
            self.assertEqual((state, len(msgs)), ("down", 1))
            self.assertIn("掉线", msgs[0])
            self.assertEqual(self.sample(t + 2400, False), ("down", []))
            self.sample(t + 2410, True)
            self.assertIn("恢复", self.sample(t + 2420, True)[1][0])

    def test_recovered_during_maintenance(self):
        with mock.patch.object(maint, "until", return_value=500):
            for t in (100, 300, 350, 400):
                self.assertFalse(self.sample(t, t > 300)[1])
        self.assertEqual(self.sample(600, True), ("ok", []))

    def test_quiet_offline_survives_maintenance_end(self):
        from labmon import config as CF
        self.h = CF.host_defaults(dict(id="a", transport="agent", quiet_offline=True))
        with mock.patch.object(O, "maintenance_hosts", return_value={"a"}):
            self.sample(100, False)
            self.assertEqual(self.sample(300, False), ("down", []))
        self.assertEqual(self.sample(600, False), ("down", []))
        self.sample(700, True)
        self.assertEqual(self.sample(800, True), ("ok", []))

    def test_planned_and_draining(self):
        for t, context in [(100, mock.patch.object(maint, "until", return_value=500)),
                           (3000, mock.patch.object(O, "maintenance_hosts", return_value={"a"}))]:
            with context:
                self.sample(t, False)
                self.assertEqual(self.sample(t + 200, False), ("down", []))
            self.sample(t + 500, True)
            self.assertEqual(self.sample(t + 510, True), ("ok", []))
