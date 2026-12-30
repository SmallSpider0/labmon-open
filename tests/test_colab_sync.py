"""旧命令入口的调用时绑定与池适配边界。"""
from unittest import mock

from labmon import colab_drive_fields as fields, ephemeral as ep
from labmon.colab_pool import attempts
from tests.sizes import SmallTest


class ColabSyncTest(SmallTest):
    def test_periodic_sync_uses_current_callback(self):
        clock = mock.Mock(return_value=10.)
        periodic = ep.PeriodicSync("colab", colab_auth="adc", clock=clock, every=30)
        with mock.patch.object(ep, "sync_colab_usage", return_value=3) as sync:
            clock.return_value = 40.
            self.assertTrue(periodic.tick())
            self.assertFalse(periodic.tick())
            sync.assert_called_once_with(colab_bin="colab", colab_auth="adc", quiet_drive=True)

    def test_drive_history_and_scan_follow_remote(self):
        scan = ep.aggregate_drive_entries([], at=1000)
        first = fields.drive_patch({"drive": dict(remote="a", total_gb=8, scan=scan)}, None, 1000)["drive"]
        for remote, expected in (("a", [1000, 4600]), ("b", [4600])):
            with self.subTest(remote=remote):
                body = {"drive": dict(remote=remote, total_gb=8)}
                drive = ep.drive_patch(body, first, 4600)["drive"]
                self.assertEqual([p["t"] for p in drive["history"]], expected)
                self.assertEqual(drive.get("scan"), first["scan"] if remote == "a" else None)

    def test_stop_needs_positive_match_and_no_conflict(self):
        rec = dict(instance_id="i1", attempt_id="a1")
        for iid, aid, allowed in (("i1", None, True), (None, "a1", True), ("i1", "a2", False),
                                  ("i2", "a1", False), (None, None, False)):
            with self.subTest(instance=iid, attempt=aid):
                self.assertEqual(attempts.stop_target_error(rec, "test", iid, aid) is None, allowed)

    def test_release_evidence_requires_same_instance_and_pool(self):
        rec = dict(mode="agent", instance_id="i1", colab_pool="colab:test", state="releasing", drained=False)
        for iid, pool, force, allowed in (("i1", "colab:test", True, True), ("i2", "colab:test", True, False),
                                          ("i1", "colab:other", True, False), ("i1", None, True, False),
                                          ("i1", "colab:test", False, False)):
            with self.subTest(instance=iid, pool=pool, force=force):
                ok, reason = ep._can_confirm_release(rec, iid, pool_id=pool, provider_stopped=True, force_undrained=force)
                self.assertEqual((ok, reason), (allowed, "已停止（部分日志未完全同步）" if allowed else ""))
