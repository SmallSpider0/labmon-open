"""本池创建凭证、双端核验与半断网止损。"""
from labmon import store
from labmon.colab_host_guard import ProviderWatchdog
from labmon.colab_pool import model, sessions
from tests.sizes import SmallTest, MediumTest
from tests.test_colab_host import _seed_pool_env, T0


class WatchdogTest(SmallTest):
    def test_no_authority_by_prefix(self):
        name = model.managed_session_prefix("abcdefghijkl1") + "test"
        self.assertTrue(model.is_managed_session_name(name, owner="abcdefghijkl2"))
        for owner in ("abcdefghijkl1", "abcdefghijkl2", "other"):
            self.assertFalse(model.is_pool_owned_session(name, model._blank_colab_grab(), pool_id="colab:" + owner))

    def test_partition_boundaries(self):
        watch = ProviderWatchdog()
        watch.observe_board(ok=False, mono=0)
        idle = dict(compute_state="ended", result_state="confirmed")
        for now in (1500, 3599, 3600, 7200):
            watch.observe_google(ok=True, mono=now)
            self.assertEqual(watch.decide(idle, now=now), "hold")
            self.assertEqual(watch.decide(dict(idle, control_age_s=20), now=now), "hold")
            self.assertEqual(watch.decide(dict(idle, control_age_s=now, control_active=True), now=now), "hold")
            self.assertEqual(watch.decide(dict(idle, control_age_s=now), now=now), "stop" if now >= 3600 else "hold")
        watch.observe_google(ok=True, mono=3600)
        idle.update(control_age_s=3600)
        self.assertEqual(watch.decide(dict(idle, result_state="failed"), now=3600), "rescue")
        self.assertEqual(watch.decide(dict(idle, compute_state="running"), now=3600), "limit")
        self.assertEqual(watch.decide(dict(idle, compute_state="unknown"), now=3600), "hold")
        watch.observe_board(ok=True, mono=3601)
        self.assertEqual(watch.decide(idle, now=3602), "hold")


class OrphanTest(MediumTest):
    def setUp(self):
        self.pid, _, _ = _seed_pool_env(self)
        self.grab = model._blank_colab_grab()
        self.name = model.managed_session_prefix("alice") + "demo"
        self.grab["tasks"] = [dict(status="done", attempt=dict(session_name=self.name, op_id="new-1"))]
        self.entry = dict(name=self.name, origin_op_id="new-1", local_busy=False, endpoint="ep-a")

    def sample(self, time, **changes):
        base = model._norm_provider_baseline(dict(boot_id="boot", sample_seq=time + 1, observed_at=T0 + time))
        sample = sessions._SessionSample("boot", time + 1, T0 + time, True, True, base)
        with store.colab_write_tx("模拟会话复核") as conn:
            sessions._reconcile_orphans(conn, self.pid, self.grab, [dict(self.entry, **changes)], sample, T0 + time, (), [])

    def test_two_matching_observations(self):
        self.sample(0)
        self.sample(59)
        self.assertFalse(self.grab["warm_cards"])
        self.sample(60, endpoint="ep-b")
        self.sample(119, endpoint="ep-b")
        self.assertFalse(self.grab["warm_cards"])
        self.sample(120, endpoint="ep-b")
        card = self.grab["warm_cards"][self.name]
        self.assertEqual(card["state"], "releasing")
        self.assertTrue(card["stop_op_id"])
        self.assertTrue(card["orphan"])

    def test_uncertain_or_pending(self):
        for bad in ({"local_busy": True}, {"endpoint": ""}, {"origin_op_id": "new-2"}, {"name": "manual"}):
            self.sample(0)
            self.sample(60, **bad)
            self.assertFalse(self.grab["orphan_candidates"])
            self.assertFalse(self.grab["warm_cards"])
        self.grab["tasks"][0]["status"] = "submitting"
        self.sample(100)
        self.assertFalse(self.grab["orphan_candidates"])

    def test_event_replay_after_restart(self):
        from labmon.colab_pool.grab import _consume_guard_events
        import json
        events = []
        report = {"guard_events": [dict(event_id="evt", kind="autonomous_stop", confirmed=True)]}
        for changed in (True, False):
            self.assertEqual(_consume_guard_events(self.grab, report, events, self.pid), (["evt"], changed))
            self.grab = model._norm_colab_grab(json.loads(json.dumps(self.grab)))
        self.assertEqual(len(events), 1)

    def test_duplicate_or_truncated_snapshot(self):
        for snapshot in ([self.entry, self.entry], [dict(self.entry, name="?")],
                         [dict(self.entry, name=str(i)) for i in range(65)]):
            self.assertFalse(model._sessions_snapshot_trustworthy(True, snapshot)[0])
