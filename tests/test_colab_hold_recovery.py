"""断线空卡必须同时核实供给会话、实例清理和库内占用。"""
import json
from unittest.mock import patch

from labmon import agent, colabpool as pool, ephemeral, store
from labmon.colab_pool import grab, guard, leases, model
from labmon.colab_vm_isolation import guard_report
from tests.sizes import MediumTest
from tests.test_colab_host import _heartbeat_and_tick
from tests.test_colab_warm_reuse import _register_online_pool_card, _setup_pool_env


NOW = 1796000000.0
HOST = "colab-pool-demo"
VM = "vm-demo"


class IdleRecovery(MediumTest):
    def setUp(self):
        _, self.owner, *_ = _setup_pool_env(self, now=NOW)
        self.pid = model.colab_pool_id(self.owner.name)
        _register_online_pool_card(HOST, VM, now=NOW)
        pool.queue_new(self.owner, "proj-a", self.pid, "jobs.txt", t=NOW)
        self.link = self.enterContext(patch("labmon.link.link_for")).return_value
        self.link.op.return_value = dict(ok=True, data=dict(stage="running", warm_state="busy"))
        self.protocol = 0

    def card(self):
        with store.colab_read_conn() as conn:
            return json.loads(model._provider_row(conn, self.pid)[0])["grab"]["warm_cards"][HOST]

    def change(self, **fields):
        with store.colab_write_tx("设置测试卡状态") as conn:
            ps = json.loads(model._provider_row(conn, self.pid)[0])
            ps["grab"]["warm_cards"][HOST].update(fields)
            model._save_grab_in_tx(conn, self.pid, ps, ps["grab"], NOW)

    def queue(self, job, dt):
        return pool.queue_add(self.owner, "proj-a", self.pid, "jobs.txt",
                              [f"{job}|echo ok # gpu=A100 high_mem=1"], t=NOW+dt)["job_ids"][job]

    def sync(self, dt, **override):
        report = dict(self.report, **override)
        body = dict(status={"running": []}, ephemeral_meta=dict(pool_lease=report, drained=False))
        return agent.sync(HOST, body, instance_id=VM, t=NOW+dt)[0]

    def heartbeat(self, dt, *, session=None, tick=True, **fields):
        item = dict(name=HOST, endpoint="endpoint-demo", host_id=HOST, instance_id=VM, accel="A100",
                    high_mem=True, guard_state="idle", local_busy=False, attempt_id=self.report.get("attempt_id"),
                    lease_gen=self.report["lease_gen"])
        item.update(session or {})
        body = dict(sample_id=f"sample-{dt}", observed_at=NOW+dt, sessions=[item], guard_version=1,
                    sync_protocol=1, isolation_protocol=self.protocol)
        body.update(fields)
        receive = _heartbeat_and_tick if tick else agent.provider_record_heartbeat
        return receive(self.pid, body, provider_id="p1", t=NOW+dt)

    def clean(self, protocol=0):
        self.protocol = protocol
        first = pool.dispatch_pool_lease_start(self.pid, HOST, self.queue("first", 0), t=NOW+1)
        pool.record_attempt_finish(first["attempt_id"], status="done", rc=0, t=NOW+2)
        result = "confirmed" if protocol else "not_required"
        state = dict(guard_state="idle", guard_version=1, isolation_protocol=protocol, result_state=result)
        if protocol:
            state.update(sync_mode="auto", drive_stage="confirmed")
        self.report = dict(guard_report(state, 0), pool_id=self.pid, instance_id=VM,
                           lease_id=first["lease_id"], attempt_id=first["attempt_id"], lease_gen=first["gen"],
                           warm_state="warm_idle", stage="cleaned", keepalive_idle=True, active_slots=[])
        self.sync(3)
        self.assertEqual(self.card()["cleaned_attempt_id"], first["attempt_id"])
        self.assertNotIn("compute_state", self.card())
        self.sync(4)
        self.assertEqual(self.card()["compute_state"], "ended")
        self.heartbeat(5)
        self.link.reset_mock()

    def disconnect(self):
        path = ephemeral._file(HOST)
        ephemeral.save_json(path, dict(json.loads(path.read_text()), state="down", down_at=NOW+6))
        pool.colab_grab_tick(self.pid, t=NOW+7)
        self.assertEqual(self.card()["hold_from"], "agent_offline")

    def process_dead(self, dt=6):
        ack = dict(op_id=f"probe-{dt}", op="keepalive", status="process_dead", alive=False,
                   session_name=HOST, instance_id=VM)
        pool.handle_provider_ack(self.pid, ack, provider_id="p1", t=NOW+dt)
        self.assertEqual(self.card()["hold_from"], "process_dead")

    def assert_idle(self, *, ready=True):
        card = self.card()
        self.assertEqual(card["state"], "warm_idle")
        self.assertIs(card["warm_agent_ready"], ready)
        self.assertEqual(card["cleaned_attempt_id"], self.report["attempt_id"])
        self.assertEqual(card["idle_since"], NOW+3)
        for key in ("hold_from", "reconcile_reason", "channel_lost_at", "last_cleanup"):
            self.assertNotIn(key, card)

    def assert_dispatch(self, dt):
        job = self.queue("second", dt)
        start, = pool.colab_grab_tick(self.pid, t=NOW+dt+1)["pools"][self.pid]["warm_lease_starts"]
        self.assertTrue(start["confirmed_running"])
        payload = self.link.op.call_args.args[1]
        self.assertEqual((start["job_id"], payload["instance_id"], start["gen"]), (job, VM, self.report["lease_gen"]+1))
        self.assertNotEqual(start["attempt_id"], self.report["attempt_id"])
        self.assertEqual(self.card()["state"], "busy")
        self.assertEqual(self.link.op.call_args.args[0], "pool_lease_start")

    def test_recovery_blocks_even_explicit_release(self):
        self.clean()
        for flag in ("recovery", "recovery_keep"):
            card = dict(self.card(), **{flag: True})
            self.assertIsNone(guard.release_permit(card, {}, NOW+9000, idle_s=0, manual=True))
            grab_state = dict(warm_cards={HOST: card}, pending_outbox=[])
            self.assertIsNone(pool._enter_releasing_in_tx(self.pid, self.owner.name, HOST, card, grab_state,
                                                          NOW+9000, reason="测试", events=[], manual=True))
            self.assertFalse(grab_state["pending_outbox"])

    def test_legacy_reconnect_dispatch(self):
        self.clean()
        self.disconnect()
        self.sync(8)
        self.assert_idle()
        self.assert_dispatch(9)

    def test_isolation_periodic_recovery_dispatch(self):
        self.clean(1)
        self.disconnect()
        self.sync(36008)
        self.assertEqual(self.card()["state"], "reconcile_hold")
        self.heartbeat(36009)
        self.assert_idle()
        self.assert_dispatch(36010)

    def test_process_dead_requires_new_report(self):
        self.clean()
        self.process_dead()
        self.heartbeat(7)
        self.assertEqual(self.card()["state"], "reconcile_hold")
        self.sync(8)
        self.assert_idle()

    def test_process_dead_periodic_only_and_idle_release(self):
        self.clean(1)
        self.process_dead()
        self.heartbeat(7, session={"local_busy": True})
        self.sync(8)
        self.assertEqual(self.card()["state"], "reconcile_hold")
        self.heartbeat(9, tick=False)
        with patch.object(grab, "log_events") as logged, patch.object(leases, "log_events") as synced, \
                patch("labmon.service.notify") as notify:
            pool.colab_grab_tick(self.pid, t=NOW+10)
            self.assert_idle()
            for dt in (11, 13, 15):
                self.sync(dt)
                self.heartbeat(dt+1)
                self.assert_idle()
            logged.assert_called_once()
            event, = logged.call_args.args[0]
            self.assertEqual(event["kind"], "grab")
            synced.assert_not_called()
            notify.assert_not_called()
        pool.update_pool_config(self.pid, {"idle_release_s": 600}, who=None, t=NOW+17)
        self.heartbeat(602)
        # 通道已过期，原始空闲时钟仍决定释放时间。
        self.assert_idle(ready=False)
        pool.colab_grab_tick(self.pid, t=NOW+603)
        self.assertEqual((self.card()["state"], self.card()["release_kind"]), ("releasing", "idle"))

    def test_preexisting_hold_without_timestamps(self):
        self.clean()
        self.change(state="reconcile_hold", hold_from="agent_offline", reconcile_reason="等待核对", idle_since=None)
        pool.colab_grab_tick(self.pid, t=NOW+7)
        self.assertEqual((self.card()["state"], self.card()["idle_since"]), ("warm_idle", NOW+7))
        self.assertEqual(self.sync(12)["idle_elapsed_s"], 5)

    def test_other_holds_and_original_reason_survive_channel_failure(self):
        self.clean()
        for i, cause in enumerate(("result_unconfirmed", "cancel_prepare", "stale_gen_reject", "start_uncertain",
                                   "start_timeout", "stopped", "reset_timeout", "reset_blocked", "start_failed",
                                   "launch_failed", "launch_timeout", "register_failed", "stop_revalidate", "target_revoked")):
            with self.subTest(cause=cause):
                self.change(state="reconcile_hold", hold_from=cause, reconcile_reason="原原因")
                card = self.card()
                for other in guard.CHANNEL_HOLDS:
                    self.assertFalse(guard.freeze_card(card, other, "通道异常", now=NOW+6))
                    self.assertEqual((card["hold_from"], card["reconcile_reason"]), (cause, "原原因"))
                self.sync(7+i)
                pool.colab_grab_tick(self.pid, t=NOW+7+i)
                self.assertEqual(self.card()["state"], "reconcile_hold")
                self.assertEqual(self.card()["hold_from"], cause)

    def test_untrusted_provider(self):
        self.clean(1)
        self.disconnect()
        for dt, fields in enumerate((
            dict(sessions_ambiguous=True), dict(reconciled=False), dict(sessions_complete=False),
            dict(sessions_ok=False), dict(session=dict(local_busy=True)), dict(session=dict(local_busy=None)),
            dict(session=dict(guard_state="active")), dict(session=dict(status="STOPPED")),
            dict(session=dict(host_id="other")), dict(session=dict(instance_id="other")),
            dict(session=dict(lease_gen=9)), dict(session=dict(attempt_id="other")),
            dict(guard_version=0), dict(isolation_protocol=0),
        ), 8):
            with self.subTest(fields=fields):
                self.heartbeat(dt, tick=False, **fields)
                self.sync(dt)
                pool.colab_grab_tick(self.pid, t=NOW+dt)
                self.assertEqual(self.card()["state"], "reconcile_hold")
        self.heartbeat(30)
        self.assert_idle()

    def test_stale_and_missing_reports(self):
        self.clean()
        self.process_dead()
        agent.sync(HOST, dict(status={"running": []}, ephemeral_meta={"drained": False}), instance_id=VM, t=NOW+7)
        self.heartbeat(8)
        self.assertEqual(self.card()["state"], "reconcile_hold")
        self.sync(200)
        self.assertFalse(agent.provider_status(self.pid, t=NOW+200)["online"])
        self.assertEqual(self.card()["state"], "reconcile_hold")
        self.heartbeat(200+agent.AGENT_STALE_S+1)
        self.assertEqual(self.card()["state"], "reconcile_hold")
        self.sync(300)
        self.assert_idle()

    def test_bad_agent_report(self):
        self.clean(1)
        self.disconnect()
        for dt, fields in enumerate((
            dict(attempt_id="other"), dict(lease_id="other"), dict(lease_gen=2), dict(lease_gen=True),
            dict(instance_id="other"), dict(pool_id="other"), dict(warm_state="reset_blocked"),
            dict(warm_state="busy"), dict(stage="exited"), dict(guard_state="active"), dict(guard_state=None),
            dict(reset_error="显存未归零"), dict(active_slots=[self.report]), dict(disk_block="low"),
            dict(keepalive_idle=False), dict(drained=True), dict(release_claimed=True), dict(stop_requested=True),
            dict(local_busy=True), dict(compute_state="running"), dict(drive_stage="preparing"), dict(isolation_gen=1),
            dict(drive_stage="pushing_out"), dict(result_state="pending"), dict(result_state="failed"),
            dict(sync_revoked=1), dict(isolated_gen=1), dict(isolation_protocol=0), dict(sync_protocol=0),
        ), 8):
            with self.subTest(fields=fields):
                self.sync(dt, **fields)
                pool.colab_grab_tick(self.pid, t=NOW+dt)
                self.assertEqual(self.card()["state"], "reconcile_hold")
        self.sync(40)
        self.assert_idle()

    def test_ineligible_card_and_slot_evidence(self):
        self.clean(1)
        self.change(state="reconcile_hold", hold_from="agent_offline")
        fields = [
            dict(result_state="unknown"), dict(result_state="pending"), dict(result_state="failed"),
            dict(drive_stage="finalizing"), dict(drive_stage="expired"), dict(sync_mode="auto", drive_verified=False),
            dict(guard_state="active"), dict(guard_state=None), dict(compute_state="running"),
            dict(warm_agent_ready=False), dict(cleaned_attempt_id=None), dict(reset_error="进程仍在运行"),
            dict(slot_states=[dict(state="busy")]), dict(slot_states=[dict(state="resetting")]),
        ]
        fields.extend({k: True} for k in (
            "stop_requested", "release_after_cancel", "cancel_prepare", "append_cancel", "agent_drained",
            "release_claimed", "manual_stop", "reset_release", "disk_block", "local_busy", "identity_conflict",
            "missing_count", "sync_failed", "sync_revoked", "rescue_owner", "isolation_gen", "reset_gen",
            "reset_attempt_id", "reset_lease_id", "shared_slot", "job_id", "attempt_id"))
        fields.extend({k: {}} for k in ("pending_job", "start_op_payload", "start_binding", "last_cleanup"))
        with store.colab_write_tx("逐项核验空卡阻断条件") as conn:
            base = json.loads(model._provider_row(conn, self.pid)[0])["grab"]
            for extra in fields:
                with self.subTest(extra=extra):
                    state = model._norm_colab_grab(base)
                    state["warm_cards"][HOST].update(extra)
                    self.assertFalse(guard.recover_idle_holds_in_tx(conn, self.pid, state, NOW+7, []))
            self.assertFalse(guard.recover_idle_holds_in_tx(conn, self.pid, dict(base, lease_frozen=True), NOW+7, []))
            self.assertTrue(guard.recover_idle_holds_in_tx(conn, self.pid, base, NOW+7, []))

    def test_unrelated_readonly_launch_does_not_block_idle_recovery(self):
        self.clean()
        self.disconnect()
        self.change(endpoint="endpoint-demo")
        self.heartbeat(8, tick=False, session=dict(attempt_id=None, guard_state=None), inflight_ops=["probe"])
        status = agent.provider_status(self.pid, t=NOW+8)
        with store.colab_write_tx("验证另一张卡的复核不阻塞空卡") as conn:
            state = json.loads(model._provider_row(conn, self.pid)[0])["grab"]
            idle = state["warm_cards"][HOST]
            other = dict(session_name="other", instance_id="vm-other", host_id="host-other", endpoint="endpoint-other",
                         state="launching", launch_op_id="probe", launch_claimed="probe")
            state["warm_cards"]["other"] = other
            self.assertFalse(guard.can_restart_idle(self.pid, state, idle, status, set(), NOW+8))
            self.assertFalse(guard.recover_idle_holds_in_tx(conn, self.pid, state, NOW+8, []))
            other["launch_probe_code"] = "probe_error"
            for key in ("endpoint", "host_id", "instance_id"):
                original, other[key] = other[key], idle[key]
                self.assertFalse(guard.can_restart_idle(self.pid, state, idle, status, set(), NOW+8))
                other[key] = original
            self.assertTrue(guard.can_restart_idle(self.pid, state, idle, status, set(), NOW+8))
            self.assertTrue(guard.recover_idle_holds_in_tx(conn, self.pid, state, NOW+8, []))
            self.assertEqual(idle["state"], "warm_idle")
            self.assertEqual(other["state"], "launching")

    def test_db_occupancy(self):
        self.clean()
        self.disconnect()
        for dt, (table, column, value, original) in enumerate((
            ("colab_attempts", "status", "running", "done"), ("colab_attempts", "status", "stopping", "done"),
            ("colab_leases", "state", "active", "released"), ("colab_leases", "state", "releasing", "released"),
        ), 8):
            with self.subTest(table=table, value=value):
                with store.colab_write_tx("模拟池内未结占用") as conn:
                    self.assertEqual(conn.execute(f"UPDATE {table} SET {column}=?", (value,)).rowcount, 1)
                self.sync(dt)
                pool.colab_grab_tick(self.pid, t=NOW+dt)
                self.assertEqual(self.card()["state"], "reconcile_hold")
                with store.colab_write_tx("结清测试占用") as conn:
                    conn.execute(f"UPDATE {table} SET {column}=?", (original,))
        self.sync(13)
        self.assert_idle()

    def test_bound_attempt_cannot_use_idle_receipt(self):
        first = pool.dispatch_pool_lease_start(self.pid, HOST, self.queue("first", 0), t=NOW+1)
        self.report = dict(pool_id=self.pid, instance_id=VM, guard_version=1, sync_protocol=1, guard_state="idle",
                           result_state="not_required", lease_id=first["lease_id"], attempt_id=first["attempt_id"],
                           lease_gen=first["gen"], warm_state="warm_idle", stage="cleaned")
        self.heartbeat(2, tick=False)
        self.disconnect()
        self.sync(8)
        self.heartbeat(9)
        self.assertEqual(self.card()["state"], "reconcile_hold")
        self.assertEqual(self.card()["attempt_id"], first["attempt_id"])
        with store.colab_read_conn() as conn:
            self.assertEqual(conn.execute("SELECT status FROM colab_attempts").fetchone()[0], "running")

    def test_unused_agent_needs_explicit_idle(self):
        import tempfile
        from labmon.labmon_agent import EphemeralAgent
        root = self.enterContext(tempfile.TemporaryDirectory())
        vm = EphemeralAgent(urls=["http://127.0.0.1:1"], project="proj-a", host_id=HOST, token="",
                            agent_token="lma_demo", instance_id=VM, worker_dir=root, worker_home=root,
                            leases_root=root, colab_pool=self.pid)
        self.addCleanup(vm.stop)
        self.report = vm._build_ephemeral_meta()["pool_lease"]
        self.assertEqual((self.report["lease_gen"], self.report["stage"]), (0, None))
        self.change(warm_agent_ready=True)
        self.heartbeat(4)
        self.disconnect()
        self.sync(8, keepalive_idle=False)
        self.assertEqual(self.card()["state"], "reconcile_hold")
        self.sync(9)
        self.assertEqual(self.card()["state"], "warm_idle")
        self.assert_dispatch(10)

    def test_mixed_provider_upgrade_dispatches_waiting_job_in_same_tick(self):
        self.clean()
        self.disconnect()
        self.heartbeat(8, session={"local_busy": True})
        self.sync(9)
        self.assertEqual(self.card()["state"], "reconcile_hold")
        job = self.queue("waiting", 10)
        self.heartbeat(11, isolation_protocol=1)
        self.assertEqual((self.card()["state"], self.card()["job_id"]), ("busy", job))
        self.link.op.assert_called_once()
        self.assertEqual(self.link.op.call_args.args[0], "pool_lease_start")

    def test_live_gpu_and_process_evidence(self):
        self.clean()
        self.disconnect()
        for dt, used in ((8, 32), (9, 0)):
            status = {"info": {"gpus": [dict(i=0, used=used, total=1024)]}, "running": []}
            body = dict(status=status, ephemeral_meta=dict(pool_lease=self.report, drained=False))
            agent.sync(HOST, body, instance_id=VM, t=NOW+dt)
            if used:
                self.assertEqual(self.card()["state"], "reconcile_hold")
        self.assert_idle()
        self.change(state="reconcile_hold", hold_from="agent_offline")
        body["status"]["running"] = [dict(name="running", project="proj-a")]
        agent.sync(HOST, body, instance_id=VM, t=NOW+10)
        self.assertEqual(self.card()["state"], "reconcile_hold")

    def test_wrong_attempt_cannot_change_recovered_card(self):
        self.clean(1)
        self.disconnect()
        self.sync(8)
        self.assert_idle()
        self.sync(9, attempt_id="other", warm_state="reset_blocked", stage="reset_blocked", disk_block="low")
        self.assert_idle()
        self.assertFalse(self.card().get("disk_block"))

    def test_second_failure_invalidates_intermediate_report(self):
        self.clean()
        self.process_dead()
        self.heartbeat(7, session={"local_busy": True})
        self.sync(8)
        self.process_dead(9)
        self.heartbeat(10)
        self.assertEqual(self.card()["state"], "reconcile_hold")
        self.sync(11)
        self.assert_idle()

    def begin_idle_stop(self):
        self.clean(1)
        pool.update_pool_config(self.pid, {"idle_release_s": 3}, who=self.owner, t=NOW+6)
        pool.colab_grab_tick(self.pid, t=NOW+7)
        card = self.card()
        self.assertEqual((card["state"], card["release_kind"]), ("releasing", "idle"))
        return card["stop_op_id"]

    def extend_idle(self):
        pool.update_pool_config(self.pid, {"idle_release_s": 600}, who=self.owner, t=NOW+9)
        pool.colab_grab_tick(self.pid, t=NOW+10)

    def poll(self, dt):
        return agent.provider_poll(self.pid, timeout=0, t=NOW+dt)["commands"]

    def test_unclaimed_idle_stop_cancelled_with_original_clock(self):
        op = self.begin_idle_stop()
        self.extend_idle()
        self.assert_idle()
        self.assertFalse(self.poll(11))
        self.assertIn(op, json.loads(agent._provider_outbox_file(self.pid).read_text())["cancelled"])
        self.assert_dispatch(12)

    def test_idle_before_first_start_needs_original_session(self):
        self.report = {"lease_gen": 0}
        self.heartbeat(1)
        pool.update_pool_config(self.pid, {"idle_release_s": 3}, who=self.owner, t=NOW+2)
        pool.colab_grab_tick(self.pid, t=NOW+3)
        op = self.card()["stop_op_id"]
        self.extend_idle()
        card = self.card()
        self.assertEqual((card["state"], card["idle_since"]), ("warm_idle", NOW-10))
        self.assertNotIn(op, [cmd["op_id"] for cmd in self.poll(11)])

    def test_new_job_revokes_idle_stop_before_pick(self):
        op = self.begin_idle_stop()
        job = self.queue("waiting", 8)
        self.assertNotIn(op, [cmd["op_id"] for cmd in self.poll(9)])
        pool.colab_grab_tick(self.pid, t=NOW+10)
        self.assertEqual((self.card()["state"], self.card()["job_id"]), ("busy", job))

    def test_delivered_stop_stays_held_after_retry(self):
        op = self.begin_idle_stop()
        self.assertIn(op, [cmd["op_id"] for cmd in self.poll(8)])
        pool.colab_grab_tick(self.pid, t=NOW+68)
        self.assertNotEqual(self.card()["stop_op_id"], op)
        pool.update_pool_config(self.pid, {"idle_release_s": 600}, who=self.owner, t=NOW+69)
        self.heartbeat(70)
        self.sync(71)
        self.heartbeat(72)
        self.assertEqual((self.card()["state"], self.card()["hold_from"]), ("reconcile_hold", "stop_revalidate"))
        self.assertFalse(self.poll(73))

    def test_unknown_stop_never_recovers_from_idle_reports(self):
        self.begin_idle_stop()
        self.change(stop_delivered=None)
        self.extend_idle()
        self.sync(11)
        self.heartbeat(12)
        self.assertEqual(self.card()["hold_from"], "stop_revalidate")

    def test_cancelled_stop_requires_separate_idle_proof(self):
        self.begin_idle_stop()
        self.heartbeat(8, tick=False, session={"local_busy": True})
        self.extend_idle()
        self.assertEqual(self.card()["hold_from"], "stop_revalidate")
        self.sync(11)
        self.heartbeat(12, tick=False)
        self.sync(13)
        self.assertEqual(self.card()["hold_from"], "stop_revalidate")
        self.heartbeat(14, inflight_ops=["other"])
        self.assertEqual(self.card()["hold_from"], "stop_revalidate")
        self.heartbeat(15)
        self.assert_idle()

    def test_disk_block_does_not_extend_idle(self):
        self.clean(1)
        self.queue("waiting", 6)
        pool.update_pool_config(self.pid, {"idle_release_s": 5}, who=self.owner, t=NOW+7)
        with store.colab_write_tx("按同一空卡逐项核对释放条件") as conn:
            from labmon.colab_pool import sessions
            base = json.loads(model._provider_row(conn, self.pid)[0])["grab"]
            for block in ("low", "unknown", "other"):
                for protection in ({}, dict(rescue_owner=self.owner.name), dict(result_state="pending"),
                                   dict(attempt_id="active"), dict(result_held=True)):
                    with self.subTest(block=block, protection=protection):
                        state = model._norm_colab_grab(base)
                        card = state["warm_cards"][HOST]
                        card.update(disk_block=block, **protection)
                        for dt in (7, 8):
                            sessions._inspect_orphaned_and_idle_cards_in_tx(
                                conn, self.pid, self.owner.name, 5, state, NOW+dt, events=[])
                            release = dt == 8 and not protection
                            self.assertEqual(card["state"] == "releasing", release)
                            self.assertEqual(any(c["op"] == "stop" for c in state["pending_outbox"]), release)

    def test_revoke_between_pick_and_claim(self):
        from labmon.colab_pool import provider
        op = self.begin_idle_stop()
        claim = provider.record_stop_op_delivered

        def revoke_first(*args, **kwargs):
            self.extend_idle()
            self.assert_idle()
            self.assertFalse(claim(*args, **kwargs))
            return False

        with patch.object(provider, "record_stop_op_delivered", side_effect=revoke_first) as picked:
            self.assertFalse(self.poll(8))
            picked.assert_called_once()
        self.assertIn(op, json.loads(agent._provider_outbox_file(self.pid).read_text())["cancelled"])
        self.assert_dispatch(12)

    def test_inflight_stop_contradicts_unclaimed_marker(self):
        op = self.begin_idle_stop()
        self.heartbeat(8, tick=False, inflight_ops=[op])
        self.extend_idle()
        self.heartbeat(11)
        self.sync(12)
        self.heartbeat(13)
        self.assertEqual(self.card()["hold_from"], "stop_revalidate")
        self.assertNotIn("cancelled_stop_op_id", self.card())

    def test_late_inflight_evidence_invalidates_cancellation(self):
        op = self.begin_idle_stop()
        self.heartbeat(8, tick=False, session={"local_busy": True})
        self.extend_idle()
        self.assertEqual(self.card()["cancelled_stop_op_id"], op)
        self.heartbeat(11, inflight_ops=[op])
        self.heartbeat(12)
        self.assertEqual(self.card()["hold_from"], "stop_revalidate")
        self.assertNotIn("cancelled_stop_op_id", self.card())

    def test_cancelled_stop_waits_for_active_attempt_and_lease(self):
        self.begin_idle_stop()
        with store.colab_write_tx("模拟库内未结占用") as conn:
            conn.execute("UPDATE colab_attempts SET status='stopping'")
            conn.execute("UPDATE colab_leases SET state='releasing'")
        self.extend_idle()
        self.assertEqual(self.card()["hold_from"], "stop_revalidate")
        with store.colab_write_tx("先结清尝试") as conn:
            conn.execute("UPDATE colab_attempts SET status='done'")
        self.heartbeat(11)
        self.assertEqual(self.card()["hold_from"], "stop_revalidate")
        with store.colab_write_tx("再结清租约") as conn:
            conn.execute("UPDATE colab_leases SET state='released'")
        self.heartbeat(12)
        self.assert_idle()

    def test_release_and_tombstone_rollback_together(self):
        from labmon.colab_pool import sessions
        op = self.begin_idle_stop()
        with self.assertRaisesRegex(RuntimeError, "回滚"):
            with store.colab_write_tx("模拟复核失败") as conn:
                ps = json.loads(model._provider_row(conn, self.pid)[0])
                state = ps["grab"]
                sessions._inspect_orphaned_and_idle_cards_in_tx(
                    conn, self.pid, self.owner.name, 600, state, NOW+8, events=[])
                self.assertIn(op, state["pending_cancels"])
                self.assertEqual(state["warm_cards"][HOST]["state"], "warm_idle")
                model._save_grab_in_tx(conn, self.pid, ps, state, NOW+8)
                raise RuntimeError("回滚")
        self.assertEqual(self.card()["stop_op_id"], op)
        self.assertIn(op, [cmd["op_id"] for cmd in self.poll(9)])

    def test_disk_block_release_rechecked_at_delivery(self):
        self.clean(1)
        self.sync(6, disk_block="low")
        self.queue("waiting", 7)
        pool.update_pool_config(self.pid, {"idle_release_s": 5}, who=self.owner, t=NOW+7)
        pool.colab_grab_tick(self.pid, t=NOW+8)
        card = self.card()
        self.assertEqual((card["state"], card["disk_block"]), ("releasing", "low"))
        self.assertIn(card["stop_op_id"], [cmd["op_id"] for cmd in self.poll(9)])
        self.link.op.assert_not_called()

    def test_disk_block_does_not_override_active_attempt(self):
        self.clean(1)
        self.sync(6, disk_block="low")
        self.queue("waiting", 7)
        pool.update_pool_config(self.pid, {"idle_release_s": 5}, who=self.owner, t=NOW+7)
        with store.colab_write_tx("模拟尚未结清的尝试") as conn:
            conn.execute("UPDATE colab_attempts SET status='stopping'")
        pool.colab_grab_tick(self.pid, t=NOW+8)
        self.assertNotIn("stop_op_id", self.card())
        self.assertNotIn("stop", [cmd["op"] for cmd in self.poll(9)])
        self.link.op.assert_not_called()

    def test_disk_block_still_expires_after_policy_change(self):
        self.clean(1)
        self.sync(6, disk_block="unknown")
        pool.update_pool_config(self.pid, {"idle_release_s": 4}, who=self.owner, t=NOW+7)
        pool.colab_grab_tick(self.pid, t=NOW+7)
        op = self.card()["stop_op_id"]
        self.extend_idle()
        self.assert_idle()
        self.assertEqual(self.card()["disk_block"], "unknown")
        self.queue("waiting", 11)
        self.heartbeat(603)
        self.assertEqual(self.card()["state"], "releasing")
        self.assertNotEqual(self.card()["stop_op_id"], op)
