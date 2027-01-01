"""Colab 心跳可信性、告警与租约抢救的离线集成测试。"""
import json
from unittest.mock import patch

from labmon import agent, ephemeral, service, store, users
from labmon.colab_pool import grab, guard, leases, model, pools, provider, views
from tests.fixtures import join_colab_pool
from tests.sizes import SmallTest, MediumTest
from tests.test_colab_host import T0, _ident, _seed_pool_env, _seed_created_card, _sample


class HealthTest(SmallTest):
    def test_stats_status_and_sample_whitelist(self):
        self.assertIsNone(guard.stats_health_view(None, now=T0))
        self.assertIsNone(guard.stats_health_view({"usage": {"fail_streak": True}}, now=T0))
        good = guard.stats_sample(None, T0, ok=True)
        for age, status in ((0, "ok"), (1799, "ok"), (1800, "stale")):
            view = guard.stats_health_view(dict(usage=good), now=T0 + age)
            self.assertEqual(view["status"], status)
            self.assertIsNone(view["drive"])
        for kind in ("auth", "proxy", "offline", "transient", "limited", "other", "private.invalid"):
            sample = good
            for count in range(1, 4):
                sample = guard.stats_sample(sample, T0 + count, ok=False, kind=kind)
                raw = dict(usage=dict(sample, error_kind=kind, stderr="private.invalid"), extra="private.invalid")
                view = guard.stats_health_view(raw, now=T0 + 4)
                expected = kind if kind in ("auth", "proxy") else ("retrying" if count < 3 else "failed")
                self.assertEqual(view["status"], expected)
                self.assertEqual(view["issue"], None if expected == "retrying" else "usage")
                self.assertNotIn("private.invalid", str(view))
            drive = guard.stats_health_view(dict(usage=good, drive=sample), now=T0 + 4)
            self.assertEqual(drive["issue"], "drive")
            self.assertEqual(drive["usage"]["status"], "ok")

    def test_switch_checks_reserved_launch_on_card_and_slot(self):
        held = dict(state="reconcile_hold", hold_from="launch_failed", pending_job={"job_id": 1})
        busy = dict(state="busy")
        for card in (dict(held, slot_states=[busy]), dict(busy, slot_states=[held])):
            self.assertTrue(provider._has_active_lease_switch_work(dict(warm_cards={"vm": card})))
        held.pop("pending_job")
        self.assertFalse(provider._has_active_lease_switch_work(dict(warm_cards={"vm": dict(busy, slot_states=[held])})))

    def test_launch_billing_requires_original_live_session(self):
        card = dict(state="reconcile_hold", hold_from="launch_failed", launch_op_id="launch",
                    endpoint="endpoint-a", instance_id="one", launch_deadline=T0, accel="T4")
        remote = dict(name="demo", endpoint="endpoint-a", instance_id="one", status="ACTIVE")
        status = dict(online=True, reconciled=True, sessions_ok=True, sessions_complete=True,
                      has_sample_identity=True, sessions=[remote])
        grab = dict(warm_cards={"demo": card}, supply={})
        notices = []

        def tick():
            keys = provider._launch_alerts(grab, status, T0 + 901, notices)
            grab["supply"]["launch_alerts"] = keys
            return keys

        for change in (dict(endpoint="other"), dict(instance_id="two"), dict(status="STOPPED")):
            status["sessions"] = [dict(remote, **change)]
            self.assertFalse(tick())
        status["sessions"] = [remote]
        status["sessions_complete"] = False
        self.assertFalse(tick())
        status["sessions_complete"] = True
        self.assertEqual(tick(), [["one", "launch"]])
        card["instance_id"] = remote["instance_id"] = "two"
        self.assertEqual(tick(), [["two", "launch"]])
        del card["instance_id"]
        del remote["instance_id"]
        self.assertEqual(tick(), [["demo", "launch"]])
        self.assertEqual(tick(), [["demo", "launch"]])
        card["state"] = "warm_idle"
        self.assertFalse(tick())
        self.assertEqual(len(notices), 3)

    def test_launch_hold_at_preserves_first_freeze_time(self):
        card = dict(state="launching", hold_from=None)
        self.assertTrue(guard.freeze_card(card, "launch_timeout", "timeout", now=T0))
        self.assertEqual(card["launch_probe_hold_at"], T0)
        self.assertTrue(guard.freeze_card(card, "launch_failed", "failed", now=T0 + 300))
        self.assertEqual(card["launch_probe_hold_at"], T0)
        self.assertFalse(guard.freeze_card(card, "launch_failed", "failed"))
        self.assertEqual(card["launch_probe_hold_at"], T0)
        other = dict(state="launching", hold_from=None)
        self.assertTrue(guard.freeze_card(other, "launch_timeout", "timeout"))
        self.assertNotIn("launch_probe_hold_at", other)
        self.assertTrue(guard.freeze_card(other, "launch_failed", "failed", now=T0 + 60))
        self.assertEqual(other["launch_probe_hold_at"], T0 + 60)

    def test_boundaries_and_view(self):
        status = {"last_valid_heartbeat_at": T0, "reconciled": True}
        for age in (119, 120, 121, 179, 180, 181):
            health = guard.provider_health(status, now=T0 + age)
            self.assertEqual(health.online, age <= 120)
            self.assertEqual(health.offline_frozen, age >= 180)
            self.assertEqual(guard.dispatch_block_reason({"lease_frozen": True}, health), "lease_frozen")
            for owner in (True, False):
                view = guard.guard_view("colab:alice", {}, health, now=T0 + age, is_owner=owner)
                self.assertEqual("supply_alert" in view, owner)
                self.assertEqual(view["provider_online"], age <= 120)
                self.assertEqual(view["provider_status"], "online" if age <= 120 else "stale" if age < 180 else "offline")

    def test_reconcile_timeout_does_not_override_freeze_or_stale(self):
        now = T0 + 180
        for age, latched, expected in ((0, False, "reconcile_failed"), (120, False, "reconcile_failed"),
                                       (121, False, "stale"), (179, False, "stale"),
                                       (180, False, "offline"), (1, True, "offline")):
            status = dict(last_valid_heartbeat_at=now - age, unreconciled_since=T0,
                          offline_latched=latched, quiet_session_failure=True, reconciled=False)
            health = guard.provider_health(status, now=now)
            self.assertEqual(guard.dispatch_block_reason({}, health), expected)
            view = guard.guard_view("colab:alice", {}, health, now=now, is_owner=True)
            self.assertEqual(view["provider_status"], expected)
            self.assertEqual(view["provider_frozen"], expected == "offline")
            self.assertFalse(view["provider_online"])

    def test_cleanup_budget_starts_after_delivery_confirmation(self):
        from labmon.colab_pool import sessions
        card = dict(state="resetting", reset_since=T0, result_state="pending", sync_mode="auto", drive_verified="已核验")
        self.assertFalse(sessions._reset_timed_out(card, T0+500))
        report = dict(result_state="confirmed", stage="exited", guard_version=1)
        for dt in (500, 550):
            guard.reconcile_guard_report_in_tx(card, report, now=T0+dt)
        self.assertFalse(sessions._reset_timed_out(card, T0+589))
        self.assertTrue(sessions._reset_timed_out(card, T0+590))

    def test_result_protection_survives_repeated_reports(self):
        card = {"require_drive_sync": True}
        self.assertEqual(guard.result_release_decision(card, now=T0), "rescue")
        for t in (0, 60, 1500, 1799):
            guard.enter_result_rescue(card, now=T0 + t, reason="result_unconfirmed")
            self.assertEqual(guard.result_release_decision(card, now=T0 + t), "hold")
        self.assertNotEqual(card.get("state"), "draining_release")
        self.assertTrue(guard.delivery_expired(card, now=T0 + 1800))
        self.assertEqual(guard.result_release_decision(card, now=T0 + 1800), "hold")
        card["state"] = "releasing"
        self.assertFalse(guard.reconcile_guard_report_in_tx(card, {"stage": "sync_failed"}, now=T0 + 1810))


class SupplyTest(MediumTest):
    def setUp(self):
        self.pid, _, _ = _seed_pool_env(self)
        self.name = model.managed_session_prefix("alice") + "demo"

    def _heartbeat_view(self, dt, error="", boot="a", *, reconciled=True):
        now = T0 + dt
        body = dict(_sample(now), sessions=[], sessions_ok=not error, sessions_error=error, boot_id=boot, reconciled=reconciled)
        grab.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=now)
        status = agent.provider_status(self.pid, t=now)
        reason = guard.dispatch_block_reason({}, guard.provider_health(status, now=now))
        self.assertEqual(bool(reason), bool(error))
        self.assertEqual(agent.provider_online(self.pid, t=now), not error)
        view = views.get_pool_host_view(self.pid, who=_ident("alice"), t=now)
        summary = pools.pool_host_summary(self.pid, t=now)
        for key in ("provider_status", "supply_alert", "provider_online", "provider_frozen"):
            self.assertEqual(summary[key], view[key])
        self.assertEqual(status["unreconciled_since"], view["provider"]["unreconciled_since"])
        self.assertEqual(status["unreconciled_since"], summary["provider_info"]["unreconciled_since"])
        self.assertEqual(view["provider_online"], not error)
        self.assertEqual(view["supply_alert"], None if view["provider_status"] == "online" else view["provider_status"])
        return status["session_list_fail_streak"], view["provider_status"], view["provider"]["sessions_error"]

    def test_stats_real_heartbeat_recovery_and_owner_only(self):
        from labmon import colab_host, colab_cli
        join_colab_pool(self.pid, "bob", who="alice", t=T0)
        now = [T0 + 5]
        sent = []

        def request(_base, _method, _path, body, _timeout):
            sent.append(body)
            return 200, grab.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=now[0])

        def run(argv, *_):
            if now[0] == T0 + 5:
                return 1, "", "invalid_grant private.invalid"
            return 0, "Current balance: 12", ""

        d = colab_host.ColabHostDaemon(pool_id=self.pid, urls=["https://board.invalid"], token="synthetic",
                                       state_path=self.tmp / "host.json", clock=lambda: now[0], runner=run, requester=request)
        d.reconciled = True
        self.enterContext(patch.object(colab_cli, "MIN_INTERVAL", 0))
        with patch.object(service, "notify") as send:
            self.assertEqual(d.send_heartbeat(sessions=[], include_usage=True)[0], 200)
            provider.colab_provider_health_tick(t=now[0])
            send.assert_not_called()
        self.assertNotIn("private.invalid", str(sent))
        status = agent.provider_status(self.pid, t=now[0])
        self.assertEqual(status["stats_health"]["status"], "auth")
        self.assertTrue(agent.provider_online(self.pid, t=now[0]))
        for who in (_ident("alice"), _ident("bob"), users.read_viewer(_ident("boss", "admin"), "all")):
            items = views.overview_pools_for_user(who, snap=dict(generated=now[0]))
            pool = next(p for p in items if p["pool_id"] == self.pid)
            host = views.get_pool_host_view(self.pid, who=who, t=now[0])
            row = pools.get_pool(self.pid, for_viewer=who, t=now[0])
            self.assertEqual(host["provider_status"], "online")
            self.assertFalse(host["provider_frozen"] or host["lease_frozen"])
            if who.name == "alice":
                for obj in (pool, pool["provider_info"], host, host["provider"], row["host_summary"]):
                    self.assertEqual(obj["stats_health"], status["stats_health"])
            else:
                self.assertNotIn("stats_health", str((pool, host, row)))
        now[0] += 5
        self.assertEqual(d.send_heartbeat(sessions=[], include_usage=True)[0], 200)
        self.assertEqual(agent.provider_status(self.pid, t=now[0])["stats_health"]["status"], "ok")

    def test_usage_ack_heartbeat_order_and_legacy_host(self):
        self.assertIsNone(agent.provider_status(self.pid, t=T0)["stats_health"])
        good = guard.stats_sample(None, T0 + 1, ok=True)
        stats = dict(usage=good, drive=good)
        def beat(seq, boot="a", **fields):
            body = dict(_sample(T0 + seq), sessions=[], boot_id=boot, sample_seq=seq, **fields)
            return agent.provider_record_heartbeat(self.pid, body, provider_id="p1", t=T0 + seq)

        def ack(op_id, at, ok, **extra):
            body = dict(op_id=op_id, op="usage", ok=ok, sampled_at=T0 + at, provider_boot_id="a", **extra)
            if ok:
                body["usage"] = {"balance": 12}
            agent.provider_enqueue(self.pid, "usage", op_id=op_id, t=T0+1)
            grab.handle_provider_ack(self.pid, body, t=T0+10, provider_id="p1")
            return agent.provider_status(self.pid, t=T0+10)["stats_health"]

        beat(2, stats_health=stats)
        failed = ack("first", 4, False, error_kind="proxy")
        self.assertEqual(failed["issue"], "usage")
        self.assertEqual(failed["drive"]["status"], "ok")
        self.assertEqual(failed["usage"]["last_success_at"], T0+1)
        self.assertEqual(ack("first", 4, False, error_kind="proxy"), failed)
        self.assertEqual(ack("late", 3, True), failed)
        beat(5, stats_health=stats)
        self.assertEqual(agent.provider_status(self.pid, t=T0+5)["stats_health"], failed)
        self.assertTrue(beat(3, stats_health=stats)["stale_sample"])
        self.assertEqual(agent.provider_status(self.pid, t=T0+5)["stats_health"], failed)
        recovered = ack("new", 6, True)
        self.assertEqual(recovered["status"], "ok")
        self.assertEqual(recovered["drive"], failed["drive"])
        self.assertEqual(ack("older", 5, False, error_kind="auth"), recovered)
        beat(7, boot="b", stats_health=stats)
        self.assertTrue(beat(8, stats_health=failed)["stale_sample"])
        self.assertEqual(ack("old-boot", 9, False, error_kind="proxy")["status"], "ok")
        beat(10, boot="b")
        self.assertIsNone(agent.provider_status(self.pid, t=T0+10)["stats_health"])

    def test_session_list_alert_streak(self):
        from labmon import colab_cli
        error = colab_cli.failure_summary("SSLError: UNEXPECTED_EOF_WHILE_READING")
        proxy = colab_cli.failure_summary("ProxyError", command="sessions")
        for dt, err, count, state in (
            (1, "", 0, "online"), (15, error, 1, "online"), (15, error, 1, "online"),
            (30, "", 0, "online"), (45, error, 1, "online"), (60, error, 2, "reconciling"),
            (75, error, 3, "reconciling"), (90, "", 0, "online"),
            (105, proxy, 1, "online"), (120, proxy, 2, "reconciling"),
        ):
            with self.subTest(dt=dt):
                self.assertEqual(self._heartbeat_view(dt, err), (count, state, err or None))

    def test_reconcile_transient_and_immediate_alerts(self):
        self._heartbeat_view(1)
        for dt, count, state in ((2, 1, "online"), (2, 1, "online"), (2.5, 2, "reconciling")):
            self.assertEqual(self._heartbeat_view(dt, "HTTP 404", reconciled=False), (count, state, "连接抖动 · 404"))
        self._heartbeat_view(3)
        for dt, err, boot in ((4, "invalid_grant", "a"), (6, "HTTP 403", "a"), (8, "SSLError", "b"),
                              (130, "SSLError", "b")):
            with self.subTest(dt=dt):
                self.assertEqual(self._heartbeat_view(dt, err, boot)[1], "reconciling")
                self.assertEqual(self._heartbeat_view(dt + 1, boot=boot)[:2], (0, "online"))

    def _supply(self):
        return pools.get_provider_state("alice")["grab"]["supply"]

    def test_frozen_reconnect_and_restart(self):
        self._heartbeat_view(1)
        self.assertEqual(self._heartbeat_view(181, "SSLError")[1], "offline")
        self.assertEqual(self._heartbeat_view(281, "SSLError", boot="b")[1], "offline")
        now = T0 + 361
        status = agent.provider_status(self.pid, t=now, strict_read=True)
        self.assertTrue(status["online"])
        self.assertTrue(status["offline_latched"])
        self.assertEqual(status["unreconciled_since"], T0 + 181)
        self.assertTrue(provider.is_pool_dispatch_frozen(self.pid, t=now))
        provider.colab_provider_health_tick(t=now)
        self.assertEqual(self._supply()["status"], "offline")
        self.assertEqual(self._heartbeat_view(362, boot="b")[1], "online")
        self.assertFalse(agent.provider_status(self.pid, t=T0+362)["offline_latched"])

    def test_failure_start_survives_replay_and_late_success(self):
        self._heartbeat_view(1)
        self._heartbeat_view(10, "SSLError")
        for dt, sample, ok in ((20, 10, True), (30, 5, True), (80, 80, False), (120, 120, False)):
            body = dict(_sample(T0 + sample), boot_id="a", sessions=[], sessions_ok=ok, reconciled=ok)
            grab.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=T0 + dt)
            status = agent.provider_status(self.pid, t=T0 + dt, strict_read=True)
            self.assertEqual(status["unreconciled_since"], T0 + 10)
            self.assertEqual(status["last_reconciled_at"], T0 + 1)
            self.assertEqual(status["last_valid_heartbeat_at"], T0 + max(10, sample))
        for dt, expected in ((189, "reconciling"), (190, "reconcile_failed")):
            now = T0 + dt
            self.assertTrue(provider.is_pool_dispatch_frozen(self.pid, t=now))
            provider.colab_provider_health_tick(t=now)
            self.assertEqual(self._supply()["status"], expected)
            self.assertFalse(self._supply()["alerted"])
        self.assertEqual(self._heartbeat_view(191, "SSLError")[1], "reconcile_failed")
        self.assertEqual(self._heartbeat_view(192)[1], "online")
        self.assertIsNone(agent.provider_status(self.pid, t=T0+192)["unreconciled_since"])

    def test_old_state_starts_at_first_valid_incomplete_heartbeat(self):
        from labmon import state
        path = agent._provider_state_file(self.pid)
        raw = state.load_json_strict(path, {})
        raw.pop("unreconciled_since", None)
        raw["reconciled"] = False
        state.save_json(path, raw)
        for dt in (50, 120, 230):
            body = dict(_sample(T0+dt), sessions=[], reconciled=False)
            grab.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=T0+dt)
            self.assertEqual(agent.provider_status(self.pid, t=T0+dt)["unreconciled_since"], T0+50)
        self.assertEqual(pools.pool_host_summary(self.pid, t=T0+230)["provider_status"], "reconcile_failed")

    def test_switch_freeze_survives_provider_recovery(self):
        self._prepare_card(state="start_pending")
        with store.colab_write_tx("模拟切主") as conn:
            ps = json.loads(model._provider_row(conn, self.pid)[0])
            ps["grab"]["lease_owner"] = "previous"
            model._write_provider_state_in_tx(conn, self.pid, ps)
        self.assertTrue(provider.is_pool_lease_frozen(self.pid, t=T0+1))
        for dt, error, expected in ((181, "SSLError", "offline"), (182, "", "online")):
            self.assertEqual(self._heartbeat_view(dt, error)[1], expected)
            view = views.get_pool_host_view(self.pid, who="alice", t=T0+dt)
            self.assertTrue(view["lease_frozen"])
            self.assertEqual(view["provider_frozen"], bool(error))
            self.assertTrue(provider.is_pool_dispatch_frozen(self.pid, t=T0+dt))

    def test_historical_usage_is_owner_only_and_never_pages_empty_pool(self):
        join_colab_pool(self.pid, "bob", who="alice", t=T0)
        ephemeral.save_colab("alice", dict(rate=13.1, active=1, balance=60), t=T0)
        fresh = pools.get_pool(self.pid, for_viewer="bob", t=T0+1799)["provider_state"]
        self.assertEqual((fresh["rate"], fresh["active"]), (13.1, 1))
        now = T0 + 1900
        with patch.object(service, "notify") as send:
            for dt in (180, 1799, 1800, 1900):
                provider.colab_provider_health_tick(t=T0+dt)
            send.assert_not_called()
        self.assertFalse(self._supply()["alerted"])
        for who in (_ident("alice"), _ident("bob"), users.read_viewer(_ident("boss", "admin"), "all")):
            overview = views.overview_pools_for_user(who, snap=dict(generated=T0), live_at=now)
            pool = next(p for p in overview if p["pool_id"] == self.pid)
            host = views.get_pool_host_view(self.pid, who=who, t=now)
            if who.name != "alice":
                shared = pools.get_pool(self.pid, for_viewer=who, t=now)["provider_state"]
                self.assertFalse({"rate", "active", "sync_stale"} & shared.keys())
            for item, key in ((pool, "provider_info"), (host, "provider")):
                self.assertEqual(item["provider_status"], "offline")
                if who.name == "alice":
                    self.assertEqual(item["managed_unconfirmed"], 0)
                    self.assertEqual(item["sync_stale"], dict(reason="age", age_s=1900))
                    self.assertEqual((item["rate"], item["active"], item["updated"]), (13.1, 1, T0))
                else:
                    self.assertFalse({"sync_stale", "rate", "active", "supply_alert", "managed_unconfirmed"} & item.keys())
                    self.assertNotIn("unreconciled_since", item[key])
                    self.assertNotIn("offline_latched", item[key])

    def test_project_budget_hides_stale_usage_from_members(self):
        join_colab_pool(self.pid, "bob", who="alice", t=T0)
        ephemeral.save_colab("alice", dict(rate=13.1, active=1, balance=60), t=T0)
        sample = guard.stats_sample(None, T0, ok=False, kind="auth")
        agent.provider_record_heartbeat(self.pid, dict(_sample(T0+1), sessions=[], stats_health=dict(usage=sample)),
                                        provider_id="p1", t=T0+1)
        lane = dict(id="q", host=self.pid, type="colab_pool")
        snap = dict(id="proj-a", generated=T0+1900, hosts=[], lanes=[lane], jobs=[], summary={})
        snap["colab_budget"] = ephemeral.colab_budget("proj-a", snap, T0+1900, rates=False)
        for name in ("bob", "alice"):
            budget = views.filter_project_snapshot_for_viewer(snap, _ident(name))["colab_budget"]
            self.assertNotIn("stats_health", str(budget))
            for item in (budget, budget["pools"][0]):
                self.assertEqual(item["balance"], 60)
                if name == "alice":
                    self.assertEqual(item["sync_stale"]["reason"], "age")
                    self.assertEqual(item["rate"], 13.1)
                else:
                    self.assertFalse({"rate", "updated", "sync_stale", "until"} & item.keys())

    def test_legacy_heartbeat_keeps_online_without_advancing_sample_or_thawing(self):
        body = {"sessions": [], "reconciled": True, "boot_id": "boot-a"}
        before = agent.provider_status(self.pid, t=T0)
        for delay in (100, 200):
            now = T0 + delay
            rec = agent.provider_record_heartbeat(self.pid, body, provider_id="p1", t=now)
            self.assertTrue(agent.provider_online(self.pid, t=now))
            self.assertFalse(rec["has_sample_identity"])
            for key in ("snapshot_seq", "observed_at", "seen_samples"):
                self.assertEqual(rec[key], before[key])
        for delay in (380, 381):
            now = T0 + delay
            rec = agent.provider_record_heartbeat(self.pid, body, provider_id="p1", t=now)
            self.assertTrue(rec["offline_latched"])
            self.assertFalse(agent.provider_online(self.pid, t=now))

    def test_incomplete_or_partial_sample_is_not_a_legacy_heartbeat(self):
        for fields in (dict(sessions_ok=False), dict(reconciled=False), dict(sessions_complete=False),
                       dict(sessions_complete=True), dict(guard_version=1), dict(sample_id="partial"),
                       dict(observed_at=T0), dict(sessions=[{}]), dict(sessions=None)):
            with self.subTest(fields=fields):
                body = {"sessions": [], "reconciled": True, **fields}
                rec = agent.provider_record_heartbeat(self.pid, body, provider_id="p1", t=T0 + 1)
                self.assertEqual(rec["last_valid_heartbeat_at"], T0)
                self.assertFalse(agent.provider_online(self.pid, t=T0 + 1))

    def test_latched_until_new_complete_sample(self):
        def heartbeat(sample, now, **fields):
            return agent.provider_record_heartbeat(self.pid, dict(_sample(sample), **fields), provider_id="p1", t=now)

        heartbeat(T0, T0 + 181, sessions=[], reconciled=True)
        self.assertTrue(provider.is_pool_dispatch_frozen(self.pid, t=T0 + 181))
        heartbeat(T0 + 182, T0 + 182, sessions_ok=False, reconciled=True)
        self.assertTrue(provider.is_pool_dispatch_frozen(self.pid, t=T0 + 182))
        heartbeat(T0 + 183, T0 + 183, sessions=[], reconciled=True)
        self.assertFalse(provider.is_pool_dispatch_frozen(self.pid, t=T0 + 183))

    def test_aggregate_owner_alert(self):
        with patch.object(service, "notify") as send:
            for n in range(3):
                provider.colab_provider_health_tick(t=T0 + 180 + n)
            send.assert_not_called()
            for n in range(2):
                _seed_created_card(self.pid, self.name + str(n))
            for n in range(3):
                provider.colab_provider_health_tick(t=T0 + 185 + n)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.kwargs, {"to": ["alice"], "cat": "host_lease"})
            self.assertIn("Colab provider offline", service._render(send.call_args.args[0], "en")[0][1])

    def test_offline_rearms_after_recovery_between_ticks(self):
        _seed_created_card(self.pid, self.name)
        with patch.object(service, "notify") as send:
            for dt in (180, 181):
                provider.colab_provider_health_tick(t=T0+dt)
            self.assertEqual(send.call_count, 1)
            self._heartbeat_view(182, "SSLError")
            provider.colab_provider_health_tick(t=T0+182)
            self.assertEqual(send.call_count, 1)
            body = dict(_sample(T0+183), sessions=[dict(name=self.name, origin_op_id="new-"+self.name)])
            agent.provider_record_heartbeat(self.pid, body, provider_id="p1", t=T0+183)
            for dt in (363, 364):
                provider.colab_provider_health_tick(t=T0+dt)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.kwargs, {"to": ["alice"], "cat": "host_lease"})
            visible = pools.get_pool(self.pid, for_viewer="alice", t=T0+364)["provider_state"]
            self.assertNotIn("alerted_at", visible["grab"]["supply"])
            agent.provider_record_heartbeat(self.pid, dict(body, **_sample(T0+365)), provider_id="p1", t=T0+365)
            provider.colab_provider_health_tick(t=T0+365)
            self.assertFalse(self._supply()["alerted"])
            self.assertEqual(send.call_count, 2)
            for dt in (545, 546):
                provider.colab_provider_health_tick(t=T0+dt)
            self.assertEqual(send.call_count, 3)

    def _prepare_card(self, **fields):
        _seed_created_card(self.pid, self.name)
        with store.colab_write_tx("准备池卡") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (self.pid,)).fetchone()[0])
            ps["grab"]["warm_cards"][self.name].update(fields)
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(ps), self.pid))

    def test_only_known_physical_end_overrides_idle(self):
        card = dict(state="warm_idle", born_at=T0, idle_since=T0+22*3600)
        for age in (22, 23.5):
            self.assertIsNone(guard.release_permit(card, {}, T0+age*3600, idle_s=86400))
        self.assertEqual(guard.release_permit(card, {}, T0+24*3600, idle_s=86400), "lifetime")
        card.update(adopted=True, born_at=None, created_at=T0)
        self.assertIsNone(guard.release_permit(card, {}, T0+24*3600, idle_s=86400))
        self.assertIsNone(guard.release_permit(card, {}, card["idle_since"]+899, idle_s=0))
        self.assertEqual(guard.release_permit(card, {}, card["idle_since"]+900, idle_s=0), "idle")

    def test_heartbeat_reloads_idle_policy(self):
        from labmon.colab_pool import grab, pools
        for dt, seconds in enumerate((600, 86400), 1):
            now = T0+dt
            pools.update_pool_config(self.pid, {"idle_release_s": seconds}, who=None, t=now)
            body = dict(_sample(now), sessions=[], sessions_ok=True, reconciled=True)
            for _ in range(2):
                reply = grab.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=now)
                self.assertEqual(reply["idle_release_s"], seconds)

    def test_idle_stop_rechecks_latest_pool_policy(self):
        from labmon.colab_pool.pools import update_pool_config
        self._prepare_card(state="releasing", stop_op_id="stop", release_kind="idle", idle_since=T0-600)
        cmd = dict(op="stop", op_id="stop", payload=dict(session_name=self.name))
        update_pool_config(self.pid, {"idle_release_s": 600}, who=None, t=T0)
        self.assertIsNotNone(provider.materialize_provider_command(self.pid, cmd, t=T0))
        with patch.object(provider, "is_pool_dispatch_frozen", return_value=True):
            self.assertIsNone(provider.materialize_provider_command(self.pid, cmd, t=T0))
        update_pool_config(self.pid, {"idle_release_s": 86400}, who=None, t=T0+1)
        self.assertIsNone(provider.materialize_provider_command(self.pid, cmd, t=T0+2))

    def test_stop_materializes_physical_identity(self):
        self._prepare_card(state="releasing", stop_op_id="stop", vm_launch_op_id="physical", instance_id="vm",
                           guard_version=1, endpoint="managed", release_kind="idle", idle_since=T0-3600)
        cmd = dict(op="stop", op_id="stop", payload=dict(session_name=self.name))
        delivered = provider.materialize_provider_command(self.pid, cmd, t=T0)
        self.assertEqual(delivered["payload"]["vm_launch_op_id"], "physical")
        self.assertEqual(delivered["payload"]["release_kind"], "idle")
        for reason in (dict(release_kind="delivery_expired"), dict(reason="结果抢救期满")):
            old = dict(cmd, payload=dict(cmd["payload"], **reason))
            self.assertIsNone(provider.materialize_provider_command(self.pid, old, t=T0))
        self.assertIsNone(provider.materialize_provider_command(self.pid, dict(cmd, op_id="old"), t=T0))

    def test_queued_expired_stop_is_blocked_then_cancelled(self):
        from labmon.colab_pool import sessions
        cmd = dict(op="stop", op_id="old", payload=dict(session_name=self.name))
        self._prepare_card(state="releasing", stop_op_id="old", sync_mode="auto", result_state="pending",
                           delivery_until=T0, guard_reason="drive_auth_expired", next_stop_retry_at=T0+60)
        self.assertIsNone(provider.materialize_provider_command(self.pid, cmd, t=T0))
        with store.colab_write_tx("复核旧停卡") as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (self.pid,)).fetchone()[0])
            grab = model._norm_colab_grab(ps["grab"])
            card = grab["warm_cards"][self.name]
            model._queue_outbox_in_tx(grab, "stop", cmd["payload"], "old", T0-1)
            for dt in (0, 61):
                sessions._inspect_orphaned_and_idle_cards_in_tx(
                    conn, self.pid, model.colab_pool_owner(self.pid), 86400, grab, T0+dt, events=[])
                self.assertEqual((card["state"], card["guard_reason"]), ("reconcile_hold", "drive_auth_expired"))
                self.assertNotIn("stop_op_id", card)
                self.assertIn("old", grab["pending_cancels"])
                self.assertFalse(any(c["op"] == "stop" for c in grab["pending_outbox"]))

    def test_managed_release_alerts(self):
        from labmon import colabpool
        from labmon.colab_pool import grab
        from tests.test_colab_alerts import _make_project, _build_with_ephemeral
        from tests.test_colab_host import _ident
        cfg, out = _make_project(self.tmp, "proj-a")
        hid = "example"
        ephemeral.register_agent(dict(project="proj-a", host_id=hid, instance_id="trial", colab_pool=self.pid),
                                 who="alice", t=T0)
        self._prepare_card(host_id=hid, instance_id="trial", state="releasing", releasing_since=T0, stop_op_id="stop-test")
        meta = dict(closing=True, released=False, managed_release=True)
        ephemeral.sync_agent_state(hid, instance_id="trial", meta=meta, t=T0)
        for dt, expected in ((10, False), (59, False), (60, True), (61, True)):
            if dt == 59:
                ephemeral.sync_agent_state(hid, instance_id="trial", meta=meta, t=T0 + dt)
            snap = _build_with_ephemeral(cfg, out, hid, t=T0 + dt)
            alerts = [a for a in snap["alerts"] if a["key"] == "host_down:example:trial"]
            self.assertEqual(bool(alerts), expected)
            view = colabpool.get_pool_host_view(self.pid, who=_ident("alice"), t=T0 + dt)
            self.assertEqual(view["supply_alert"] == "release_unconfirmed", expected)
        grab._handle_stop_ack(self.pid, "stop-test", dict(session_name=self.name, ok=False), T0 + 12, None)
        snap = _build_with_ephemeral(cfg, out, hid, t=T0 + 13)
        self.assertTrue(any("释卡未确认" in a["msg"] and a["to"] == "both" for a in snap["alerts"]))
        view = colabpool.get_pool_host_view(self.pid, who=_ident("alice"), t=T0 + 13)
        self.assertEqual(view["supply_alert"], "release_unconfirmed")

    def test_auto_rescue_health_tick_or_retry(self):
        identity = dict(instance_id="vm-1", attempt_id="a-1", lease_id="l-1", lease_gen=2)
        for retry in (False, True):
            self._prepare_card(**identity, state="resetting", host_id="h1", reset_gen=2, sync_mode="auto")
            raw = dict(identity, pool_id=self.pid, stage="sync_failed", warm_state="reset_blocked",
                       guard_state="rescuing", result_state="failed", sync_fail_count=1)
            with patch.object(service, "notify") as send:
                for dt, count in ((0, 1), (10, 1), (20, 2 if retry else 1)):
                    pl = ephemeral._norm_pool_lease_meta(dict(raw, sync_fail_count=count))
                    leases._reconcile_pool_lease_sync(self.pid, "h1", "vm-1", {"pool_lease": pl}, T0 + dt)
                    self.assertEqual(send.call_count, int(count == 2))
                for dt in (59, 60, 61):
                    provider.colab_provider_health_tick(t=T0 + dt)
                    self.assertEqual(send.call_count, int(retry or dt >= 60))

    def test_auto_rescue_recovery_and_permanent_errors(self):
        for reason in ("result_unconfirmed", "missing_target", "drive_auth_expired"):
            card = dict(sync_mode="auto")
            failure = dict(stage="sync_failed", guard_reason=reason, guard_state="rescuing", drive_stage="rescuing")
            guard.reconcile_guard_report_in_tx(card, failure, now=T0)
            self.assertEqual(bool(guard.rescue_notice(card, now=T0)), reason != "result_unconfirmed")
            card["drive_verified"] = True
            guard.reconcile_guard_report_in_tx(card, dict(result_state="confirmed"), now=T0 + 1)
            self.assertFalse(set(card).intersection(guard.RESCUE_KEYS))
            self.assertNotEqual(card.get("guard_state"), "rescuing")
            self.assertEqual(card["drive_stage"], "confirmed")
            self.assertIsNone(guard.rescue_notice(card, now=T0 + 61))

    def test_agent_projection_and_fixed_rescue(self):
        identity = dict(instance_id="vm-1", attempt_id="a-1", lease_id="l-1", lease_gen=2)
        self._prepare_card(**identity, state="resetting", host_id="h1", reset_gen=2)
        raw = dict(identity, pool_id=self.pid, stage="sync_failed", warm_state="reset_blocked",
                   guard_version=1, guard_state="rescuing", result_state="failed", secret="不可见")
        pl = ephemeral._norm_pool_lease_meta(raw)
        self.assertNotIn("secret", pl)
        self.assertEqual(pl["guard_version"], 1)
        with patch.object(service, "notify") as send:
            for t in (1, 60, 1501):
                leases._reconcile_pool_lease_sync(self.pid, "h1", "vm-1", {"pool_lease": pl}, T0 + t)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.kwargs, {"to": ["alice"], "cat": "host_lease"})
            self.assertIn("Colab results", service._render(send.call_args.args[0], "en")[0][1])
        with store.colab_read_conn() as conn:
            ps = json.loads(conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (self.pid,)).fetchone()[0])
        card = ps["grab"]["warm_cards"][self.name]
        self.assertEqual((card["rescue_started_at"], card["rescue_until"], card["rescue_hard_until"]),
                         (T0 + 1, T0 + 1501, T0 + 1801))

    def test_projection_does_not_cross_users(self):
        from labmon import colabpool, users
        from tests.test_colab_host import _ident
        alice, bob = _ident("alice"), _ident("bob")
        join_colab_pool(self.pid, "bob", who=alice, t=T0)
        _seed_created_card(self.pid, self.name)
        for viewer in (alice, bob, bob, alice):
            view = colabpool.get_pool_host_view(self.pid, who=viewer, t=T0 + 182)
            self.assertTrue(view["provider_frozen"])
            self.assertEqual("managed_unconfirmed" in view, viewer == alice)
            self.assertEqual("origin_op_id" in view["warm_cards"][0], viewer == alice)
            self.assertEqual("token" in view["provider"], viewer == alice)
            for field in ("sessions_ambiguous", "sessions_error", "unnamed_session_count"):
                self.assertEqual(field in view["provider"], viewer == alice)
        colabpool.remove_member(self.pid, "bob", who=alice, t=T0 + 183)
        with self.assertRaises((users.Denied, model.ColabPoolError)):
            colabpool.get_pool_host_view(self.pid, who=bob, t=T0 + 184)

    def test_freeze_at_dispatch_retains_command(self):
        from labmon import colabpool
        from tests.test_colab_host import _enqueue_pool_job, _ident
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "demo | echo ok", _ident("alice"))
        task = colabpool.colab_grab_tick(self.pid, t=T0)["pools"][self.pid]["dispatched"][0]
        with patch.object(provider, "is_pool_dispatch_frozen", return_value=True):
            self.assertFalse(agent.provider_poll(self.pid, timeout=0, t=T0 + 1)["commands"])
        agent.provider_enqueue(self.pid, "sessions", {}, op_id="check", t=T0 + 180)
        cmds = agent.provider_poll(self.pid, timeout=0, t=T0 + 180)["commands"]
        self.assertEqual([c["op"] for c in cmds], ["sessions"])
        agent.provider_ack(self.pid, dict(op_id="check", op="sessions"), provider_id="p1", t=T0 + 181)
        agent.provider_record_heartbeat(self.pid, dict(_sample(T0 + 182), sessions=[]), provider_id="p1", t=T0 + 182)
        cmds = agent.provider_poll(self.pid, timeout=0, t=T0 + 183)["commands"]
        self.assertEqual([c["op_id"] for c in cmds], [task["op_id"]])

    def test_wrong_attempt_cannot_ack_transfer(self):
        from labmon import users
        data = dict(session_name=self.name, action="push_out", args=dict(attempt_id="a", run_id="vm"))
        agent.provider_enqueue(self.pid, "drive_sync", data, op_id="push", t=T0)
        reply = dict(op="drive_sync", op_id="push", action="push_out", session_name=self.name,
                     instance_id="vm", attempt_id="b", ok=True)
        with self.assertRaises(users.Denied):
            agent.provider_ack(self.pid, reply, provider_id="p1", t=T0)
        reply["attempt_id"] = "a"
        self.assertTrue(agent.provider_ack(self.pid, reply, provider_id="p1", t=T0)["matched"])
