"""主机维护的所有权、风险与状态转移。"""
from unittest import mock

import fixtures
from tests.sizes import SmallTest, MediumTest
from labmon import config, hostcheck, maint
from labmon.worker import common


class Ownership(MediumTest):
    def setUp(self):
        fixtures.isolated(self)
        self.enterContext(mock.patch.object(maint, "log_events"))

    def test_manual_before_and_after(self):
        maint.start(9000, "管理员", 100)
        maint.start(8000, "hostmaint", 110, owner="a")
        maint.stop("hostmaint", 120, expected_owner="a")
        self.assertEqual(maint.until(120), 9000)
        with self.assertRaises(config.ConfigError):
            maint.start(10000, "hostmaint", 120, owner="a")
        maint.stop("管理员", 130)
        maint.start(8000, "hostmaint", 140, owner="a")
        maint.start(7000, "管理员", 150)
        maint.stop("hostmaint", 160, expected_owner="a")
        self.assertEqual(maint.until(160), 7000)


class Risk(SmallTest):
    def test_pending(self):
        st = {}
        for win, expected in (({}, None), ({"reboot_wu": False}, None),
                              ({"reboot_wu": False, "reboot_cbs": False}, False),
                              ({"reboot_wu": True, "reboot_cbs": False}, True), ({"error": "拒绝"}, None)):
            hostcheck.sample(st, 100, win, {}, None)
            self.assertIs(hostcheck.risk(st, 100)["reboot_pending"], expected)
            self.assertIsNone(hostcheck.risk(st, 1000)["reboot_pending"])

    def test_names(self):
        o = {"target": "maint-001", "kind": "drain"}
        self.assertIn("维护", common.ovr_text(o))
        self.assertIn("维护", common.deadline_name(o))
        self.assertEqual(common.deadline_name({}), "续租截止")
