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

    def test_two_good_samples_and_cooldown(self):
        self.sample(100, False)
        state, msgs = self.sample(300, False)
        self.assertEqual((state, msgs[0].severity), ("down", "urgent"))
        for t, ok in ((310, True), (320, False), (330, True)):
            self.assertEqual(self.sample(t, ok), ("down", []))
        self.assertEqual(len(self.sample(340, True)[1]), 1)
        self.sample(350, False)
        self.assertEqual(self.sample(550, False), ("down", []))
        self.sample(560, True)
        self.assertEqual(self.sample(570, True), ("ok", []))
        self.sample(340 + H.ALERT_COOLDOWN_S, False)
        self.assertEqual(len(self.sample(540 + H.ALERT_COOLDOWN_S, False)[1]), 1)

    def test_planned_and_draining(self):
        for t, context in [(100, mock.patch.object(maint, "until", return_value=500)),
                           (3000, mock.patch.object(O, "maintenance_hosts", return_value={"a"}))]:
            with context:
                self.sample(t, False)
                self.assertEqual(self.sample(t + 200, False), ("down", []))
            self.sample(t + 500, True)
            self.assertEqual(self.sample(t + 510, True), ("ok", []))
