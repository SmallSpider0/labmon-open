"""托管热卡失联后的同实例恢复。全部身份和会话均为离线合成。"""
import json
import math
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from labmon import agent, colabpool as pool, ephemeral, store, users
from labmon import colab_vm_guard as vm_guard, labmon_agent
from labmon.colab_pool import guard, recovery
from tests import fixtures, test_colab_auto_sync as auto
from tests.sizes import MediumTest


class RecoveryBase(MediumTest):
    pid, proj, name, now = "colab:alice", "proj-b", "card-1", 1796000000.
    setup_pool = auto.PoolFlow.setup_pool
    transaction = auto.PoolFlow.transaction
    reserve = auto.PoolFlow.reserve
    exchange = auto.PoolFlow.exchange
    prepared = auto.PoolFlow.prepared
    report = auto.PoolFlow.report
    inspect_cards = auto.PoolFlow.inspect_cards
    saved_card = auto.PoolFlow.saved_card
    result_state = auto.PoolFlow.result_state

    def prepare_hold(self, accel="A100", *, off=False):
        self.enterContext(patch.dict(ephemeral._RECOVERY, clear=True))
        self.enterContext(patch.dict(ephemeral._HANDOFF, clear=True))
        self.setup_pool(accel=accel)
        if off:
            reservation = self.reserve("skip")
            self.job = self.saved_card()
        else:
            reservation, self.job = self.prepared()
        self.start_payload = reservation["payload"]
        delivery = dict(result_state="not_required") if off else dict(drive_stage="running")
        self.report(self.job, stage="running", warm_state="busy", guard_state="active", **delivery,
                    recovery_protocol=1, isolation_protocol=1)
        self.rec.update(project=self.proj, attempt_id=self.job["attempt_id"], lease_id=self.job["lease_id"],
                        state="down", managed_release=True, expected_launch_op_id="launch")
        ephemeral.save_json(ephemeral._file(self.name), self.rec)
        with self.assertRaises(pool.ColabPoolError):
            pool.queue_kill(self.member, self.proj, self.pid, "skip" if off else "train", release=False, t=self.now,
                        dispatch_fn=lambda *a: dict(ok=False, error="通道失联"))
        self.now += 1801
        self.inspect_cards(self.now)
        self.hb.update(sessions=[dict(name=self.name, endpoint="test", status="ACTIVE", accel=accel, high_mem=accel == "A100")],
                       guard_version=1, recovery_protocol=1, isolation_protocol=1, sessions_complete=True,
                       reconciled=True)
        self.clock = self.enterContext(fixtures.Clock(fixed=self.now))

    def delivered(self):
        from labmon.colab_pool import attempts, sync

        def confirm(conn, grab, card):
            receipt = dict(folder_id="result", generation="g", final_gen="g")
            self.assertTrue(sync._verified(conn, card, receipt, self.now))
            card.update(result_state="confirmed", drive_stage="confirmed", hold_from="reset_timeout")
            attempts.record_stage(conn, card, self.now)
        self.transaction(confirm)

    def cancel_job(self):
        self.hb.update(recovery_cancel_protocol=1)
        self.now += 181
        reply = self.heartbeat()
        self.assertEqual(len(reply["recovery_assignments"]), 1, self.saved_card())
        job, = reply["recovery_assignments"]
        self.assertNotIn("recovery_token", job)
        self.assertEqual(job["phase"], "cancel_probe")
        return dict(job, receipt_id="cancel", guard_version=1, recovery_protocol=1,
                    agent_absent=True, release_claimed=False, terminal=True, single_slot=True,
                    compute_state="ended", gpu_clear=True, result_state="confirmed", sync_mode="auto")

    def verify_cancel(self):
        self.issue()
        self.delivered()
        self.remove()
        proof = self.cancel_job()
        self.assertEqual(self.heartbeat(proof)["recovery_ack_ids"], ["cancel"])
        self.assertEqual(self.saved_card()["recovery"]["phase"], "cancel_verified")
        return self.confirmation()

    def confirmation(self):
        card = self.saved_card()
        return dict(session_name=self.name, host_id=card["host_id"], instance_id=card["instance_id"],
                    confirm_recovery_cancel=True, recovery_generation=card["recovery"]["generation"])

    def release(self, args):
        return pool.release_warm_card(self.pid, **args, who=self.owner, t=self.now)

    def stops(self):
        return [row for row in agent.provider_poll(self.pid, timeout=0, t=self.now)["commands"] if row["op"] == "stop"]

    def rejoin(self):
        invite = pool.add_member(self.pid, self.member.name, who=self.owner, t=self.now)
        pool.accept_invite(self.pid, invite["invite_id"], who=self.member, t=self.now)

    def heartbeat(self, *receipts):
        self.now += 1
        self.clock.set(self.now)
        body = dict(self.hb, sample_id=str(self.now), observed_at=self.now, recovery_receipts=list(receipts))
        return pool.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=self.now)

    def check_state(self, status, state):
        with store.colab_read_conn() as db:
            row = db.execute("SELECT a.status, j.status, l.state, l.released_at FROM colab_attempts a "
                             "JOIN colab_jobs j ON j.job_id=a.job_id JOIN colab_leases l ON l.attempt_id=a.attempt_id "
                             "WHERE a.attempt_id=?", (self.job["attempt_id"],)).fetchone()
        self.assertEqual(row[:3], (status, status, state))
        self.assertEqual(row[3] is None, state != "released")
        return row[3]

    def ordinary_sync(self, normal, report):
        who = ephemeral.auth_agent({"Authorization": "Bearer " + normal["agent_token"]}, sync_only=True)
        self.assertEqual(who.instance_id, self.job["instance_id"])
        body = dict(status={"running": []}, meta=dict(os="linux"), ephemeral_meta=dict(pool_lease=report, drained=False))
        agent.sync(self.name, body, instance_id=who.instance_id, token_hash=who.token_hash, t=self.now)


class Recovery(RecoveryBase):
    def setUp(self):
        self.prepare_hold()

    def probe(self):
        probe, = self.heartbeat()["recovery_assignments"]
        self.assertNotIn("recovery_token", probe)
        return dict(probe, receipt_id="receipt", guard_version=1, recovery_protocol=1, isolation_protocol=1,
                    agent_absent=True, release_claimed=False, terminal=True, single_slot=True,
                    compute_state="ended", gpu_clear=True, result_state="pending")

    def issue(self, *, retry=False):
        proof = self.probe()
        response = self.heartbeat(proof)
        self.assertEqual(response["recovery_ack_ids"], ["receipt"])
        self.assertEqual(self.saved_card()["recovery"]["phase"], "probe_verified")
        job, = self.heartbeat()["recovery_assignments"]
        token = job.pop("recovery_token")
        self.headers = {"Authorization": "Bearer " + token}
        self.assertNotIn(token, json.dumps(pool.get_pool(self.pid)))
        if not retry:
            self.assertIsNone(agent.token_info(self.name))
        self.who = ephemeral.auth_agent(self.headers, sync_only=True)
        return dict(proof, agent_absent=False, stage="exited", warm_state="resetting", guard_state="rescuing")

    def sync(self, proof):
        return pool.reconcile_recovery(self.who, {"recovery_receipt": proof})

    def cleaned(self):
        self.assertEqual(self.saved_card()["hold_from"], "result_unconfirmed")
        self.check_state("stopping", "releasing")
        proof = self.issue()
        self.assertTrue(self.sync(proof)["reconciling"])
        self.check_state("stopping", "releasing")
        revoked, = self.heartbeat()["sync_assignments"]
        self.assertEqual(revoked["drive_stage"], "revoke")
        proof.update(stage="cleaned", guard_state="idle", warm_state="warm_idle",
                     drive_stage="expired", isolated_gen=proof["execution_gen"])
        return proof

    def test_recover_same_instance(self):
        proof = self.cleaned()
        normal = self.sync(proof)
        card = self.saved_card()
        self.assertEqual((card["state"], card["idle_since"]), ("warm_idle", self.now))
        self.assertEqual(card["recovery"]["phase"], "handoff_pending")
        self.assertTrue(card["recovery_keep"])
        # 受限回执不代表普通通道已上线，交接期间仍保卡。
        self.assertFalse(card["warm_agent_ready"])
        self.assertIsNone(guard.release_permit(card, {}, self.now+99999, idle_s=0))
        self.assertEqual(self.result_state(self.job), "expired")
        end = self.check_state("killed", "released")
        self.assertEqual(self.sync(proof), normal)
        with self.assertRaises(users.Denied):
            self.sync(dict(proof, project="other"))
        self.assertEqual(end, self.check_state("killed", "released"))
        self.confirm_handoff(proof, normal)

    def confirm_handoff(self, proof, normal):
        self.ordinary_sync(normal, dict(proof, pool_id=self.pid, active_slots=[], keepalive_idle=True))
        card = self.saved_card()
        self.assertNotIn("recovery", card)
        self.assertEqual((card["state"], card["idle_since"]), ("warm_idle", self.now))
        self.assertTrue(card["warm_agent_ready"] and card["recovery_keep"])
        self.assertFalse(ephemeral._RECOVERY or ephemeral._HANDOFF)
        self.assertNotIn("handoff_op", agent.token_path().read_text())
        self.assertIsNone(guard.release_permit(card, {}, self.now+99999, idle_s=0))
        with self.assertRaises(users.Denied):
            self.sync(proof)
        next_job = self.reserve("clone")
        self.assertEqual(next_job["instance_id"], self.job["instance_id"])
        self.assertNotEqual(next_job["attempt_id"], self.job["attempt_id"])
        self.assertNotEqual(next_job["lease_id"], self.job["lease_id"])

    def restart_handoff(self, proof):
        end = self.check_state("killed", "released")
        ephemeral._RECOVERY.clear()
        ephemeral._HANDOFF.clear()
        with self.assertRaises(users.Denied):
            self.sync(proof)
        self.now += recovery.RECOVERY_TTL
        self.clock.set(self.now)
        self.inspect_cards(self.now)
        self.assertFalse(self.heartbeat()["recovery_assignments"])
        card = self.saved_card()
        self.assertEqual(card["state"], "warm_idle")
        self.assertIsNone(guard.release_permit(card, {}, self.now, idle_s=0))
        self.assertEqual(card.get("recovery", {}).get("phase"), "probe_pending")
        self.now = card["recovery"]["retry_at"]
        new = self.issue(retry=True)
        self.assertEqual(new["recovery_op_id"], proof["recovery_op_id"])
        self.assertGreater(new["generation"], proof["generation"])
        with self.assertRaises(users.Denied):
            self.sync(proof)
        self.assertEqual(self.sync(new), {"reconciling": True, "cleanup": False})
        cleaned = dict(proof, generation=new["generation"])
        normal = self.sync(cleaned)
        self.assertEqual(end, self.check_state("killed", "released"))
        self.assertEqual(self.result_state(self.job), "expired")
        self.confirm_handoff(cleaned, normal)

    def test_restart_after_cleanup_before_token(self):
        proof = self.cleaned()
        with patch.object(ephemeral, "resume_recovered_agent", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.sync(proof)
        self.assertIsNone(agent.token_info(self.name))
        self.restart_handoff(proof)

    def test_restart_after_token_before_delivery(self):
        proof = self.cleaned()
        lost = self.sync(proof)["agent_token"]
        self.assertNotIn(lost, agent.token_path().read_text())
        with store.colab_read_conn() as db:
            self.assertFalse(any(lost in line for line in db.iterdump()))
        self.restart_handoff(proof)
        with self.assertRaises(users.Denied):
            ephemeral.auth_agent({"Authorization": "Bearer " + lost}, sync_only=True)

    def test_handoff_requires_matching_ordinary_sync(self):
        proof = self.cleaned()
        normal = self.sync(proof)
        ephemeral.auth_agent({"Authorization": "Bearer " + normal["agent_token"]}, sync_only=True)
        self.assertEqual(normal, self.sync(proof))
        self.ordinary_sync(normal, dict(proof, lease_gen=proof["lease_gen"]+1))
        self.assertEqual(self.saved_card()["recovery"]["phase"], "handoff_pending")
        self.assertIsNone(self.transaction(lambda conn, grab, card: pool._job_schedulable_in_conn(
            conn, self.pid, self.ids["clone"], grab=grab, card=card, now=self.now)))
        self.now += recovery.RECOVERY_TTL
        self.heartbeat()
        self.inspect_cards(self.now)
        self.assertFalse(self.saved_card()["warm_agent_ready"])
        self.confirm_handoff(proof, normal)

    def test_handoff_preserves_unrelated_token(self):
        proof = self.cleaned()
        self.sync(proof)
        other, _ = agent.issue_ephemeral_token(self.name, project=self.proj, instance_id=self.job["instance_id"],
                                               by=self.member.name, t=self.now)
        with self.assertRaises(users.Denied):
            self.sync(proof)
        self.now += recovery.RECOVERY_TTL
        self.assertFalse(self.heartbeat()["recovery_assignments"])
        self.assertEqual(self.saved_card()["recovery"]["phase"], "handoff_pending")
        self.assertEqual(ephemeral.auth_agent({"Authorization": "Bearer " + other}, sync_only=True).host_id, self.name)

    def test_only_receipt_route_and_original_identity(self):
        proof = self.issue()
        token = self.headers["Authorization"].split()[1]
        for route, body in (("poll", None), ("ack", {}), ("sync", {"status": {}}),
                            ("sync", dict(recovery_receipt=proof, ephemeral_meta={"want_stop": True}))):
            with self.subTest(route=route):
                code, _, response = fixtures.memory_request("/api/agent/"+route, token, body=body)
                self.assertEqual(code, 403)
                self.assertNotIn(token.encode(), response)
        for key in ("host_id", "instance_id", "project", "recovery_op_id", "generation", "lease_gen", "submitted_by"):
            with self.subTest(key=key), self.assertRaises(users.Denied):
                self.sync(dict(proof, **{key: "other"}))
        with self.assertRaises(users.Denied):
            self.sync(dict(proof, stage="cleaned"))
        code, _, response = fixtures.memory_request("/api/agent/sync", token, body=dict(recovery_receipt=proof))
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(response)["cleanup"])
        self.check_state("stopping", "releasing")
        with store.colab_read_conn() as db:
            self.assertFalse(any(token in line for line in db.iterdump()))

    def test_old_peer_bad_evidence_and_replay(self):
        self.hb.pop("recovery_protocol")
        self.assertNotIn("recovery_assignments", self.heartbeat())
        self.assertNotIn("recovery", self.saved_card())
        self.hb.update(recovery_protocol=1)
        for change in (dict(terminal=False), dict(compute_state="running"), dict(compute_state="unknown"),
                       dict(single_slot=False), dict(agent_absent=False), dict(gpu_clear=False),
                       dict(release_claimed=True), dict(recovery_protocol=True)):
            proof = self.probe()
            self.assertFalse(self.heartbeat(dict(proof, **change))["recovery_assignments"])
            self.assertFalse(self.heartbeat(proof)["recovery_assignments"])
            self.now = self.saved_card()["recovery"]["retry_at"]
        self.check_state("stopping", "releasing")

    def test_authority_rechecked_before_and_after_grant(self):
        from labmon.colab_pool import attempts, leases
        with patch.object(attempts, "_is_project_archived", return_value=True):
            self.assertFalse(self.heartbeat()["recovery_assignments"])
        with patch.object(users, "can_write_project", return_value=False):
            self.assertFalse(self.heartbeat()["recovery_assignments"])
        self.transaction(lambda conn, grab, card: card.update(recovery_provider=True))
        def check(conn, grab, card):
            def eligible(**fields):
                return leases.recovery_allowed(conn, self.pid, grab, dict(card, **fields), self.now)
            self.assertTrue(eligible())
            for key in ("shared_slot", "slot_states", "stop_delivered", "stop_op_id", "revoked", "reset_release"):
                self.assertFalse(eligible(**{key: True}), key)
            with patch.object(leases.LS, "primary", return_value=False):
                self.assertFalse(eligible())
            grab["lease_frozen"] = True
            self.assertFalse(eligible())
            grab.pop("lease_frozen")
        self.transaction(check)
        proof = self.issue()
        with patch.object(users, "can_write_project", return_value=False), self.assertRaises(users.Denied):
            self.sync(proof)
        self.check_state("stopping", "releasing")

    def test_restart_reprobes_and_invalidates_old_grant(self):
        proof = self.issue()
        ephemeral._RECOVERY.clear()
        with self.assertRaises(users.Denied):
            self.sync(proof)
        self.now += recovery.RECOVERY_TTL
        self.assertFalse(self.heartbeat()["recovery_assignments"])
        self.now = self.saved_card()["recovery"]["retry_at"]
        old = self.headers
        new = self.issue()
        self.assertEqual(new["recovery_op_id"], proof["recovery_op_id"])
        self.assertGreater(new["generation"], proof["generation"])
        self.assertNotEqual(old, self.headers)
        with self.assertRaises(users.Denied):
            self.sync(proof)
        self.now += recovery.RECOVERY_TTL
        self.clock.set(self.now)
        with self.assertRaises(users.Denied):
            self.sync(new)

    def test_new_channel_is_not_delivery(self):
        proof = self.issue()
        self.sync(proof)
        self.heartbeat()
        for change in (dict(result_state="confirmed"), dict(result_state="not_required"),
                       dict(result_state="pending", isolated_gen=proof["reset_gen"])):
            cleaned = dict(proof, stage="cleaned", guard_state="idle", warm_state="warm_idle", drive_stage="expired")
            self.assertTrue(self.sync(dict(cleaned, **change))["reconciling"])
            self.assertEqual(self.saved_card()["state"], "reconcile_hold")
            self.assertIsNone(agent.token_info(self.name))
            self.check_state("stopping", "releasing")

    def test_existing_token_and_explicit_revocation(self):
        for field in ("closing", "revoked", "token_revoked", "release_pending"):
            ephemeral.save_json(ephemeral._file(self.name), dict(self.rec, **{field: True}))
            self.assertFalse(self.heartbeat()["recovery_assignments"])
        ephemeral.save_json(ephemeral._file(self.name), self.rec)
        agent.issue_ephemeral_token(self.name, project=self.proj, instance_id=self.job["instance_id"],
                                    by=self.member.name, t=self.now)
        self.assertFalse(self.heartbeat()["recovery_assignments"])
        self.assertNotIn("recovery", self.saved_card())

    def test_projection_and_outbox(self):
        from labmon import caps
        from labmon.colab_pool import model
        proof = self.issue()
        view = pool.get_pool_host_view(self.pid, who=self.owner, t=self.now)
        row, = view["warm_cards"]
        self.assertTrue(row["recovery_ready"])
        profile = caps.host_caps(ephemeral._agent_host_cfg(self.rec))
        self.assertTrue(caps.supports(profile, "colab_agent_recovery", runtime=caps.host_runtime(row))[0])
        self.assertEqual(row["recovery"]["phase"], "agent_pending")
        self.assertNotIn(proof["recovery_op_id"], json.dumps(view))
        with self.assertRaises(pool.ColabPoolError):
            model._queue_outbox_in_tx({}, "launch_worker", proof, "demo", self.now)


class GuardRecovery(RecoveryBase):
    def prepare_vm(self, accel="A100"):
        from tests.test_colab_isolation import IsolationVM
        self.prepare_hold(accel)
        probe, = self.heartbeat()["recovery_assignments"]
        vm = IsolationVM(self, dict(self.job, project=self.proj, submitted_by=self.member.name,
                                    is_cpu_only=self.start_payload["is_cpu_only"]))
        vm.agent.host_id = self.name
        state = vm_guard.read_guard_state(vm.root)
        state.update(host_id=self.name, accel=self.rec["accel"], terminal=True, rescue_started=-2000,
                     agent_pid=1234, agent_starttime=15)
        vm_guard.publish_guard_state(vm.root, state)
        self.enterContext(patch.object(vm_guard, "_live_guard", return_value=True))
        self.enterContext(patch.object(vm_guard, "_check_previous_agent"))
        self.enterContext(patch.object(labmon_agent.EphemeralAgent, "_worker_running", return_value=False))
        status = self.enterContext(patch.object(labmon_agent.EphemeralAgent, "_read_status_local"))
        status.return_value = dict(running=[], waiting=[], info=dict(gpus=[]))
        return vm, probe, status

    def _prepare_cancel_claim(self, sampled):
        vm, old, status = self.prepare_vm()
        self.enterContext(patch.object(labmon_agent, "_check_vram_zero", return_value=(True, "")))
        self.delivered()
        pool.remove_member(self.pid, self.member.name, who=self.owner, t=self.now)
        request = self.cancel_job()
        state = vm_guard.read_guard_state(vm.root)
        vm_guard.publish_guard_state(vm.root, dict(state, result_state="confirmed"))
        proof = vm_guard.cancel_probe(vm.root, request)
        verified = vm_guard.read_guard_state(vm.root)
        self.assertIsInstance(verified["cancel_verified_mono"], float)
        # 只固定这份凭证的采样时刻，保留探测写入的身份和恢复状态。
        vm_guard.publish_guard_state(vm.root, dict(verified, cancel_verified_mono=sampled))
        with self.assertRaises(ValueError):
            vm_guard._claim_recovery(vm.root, old, start=True)
        self.assertTrue(proof["agent_absent"])
        self.assertNotIn("recovery_token", proof)
        self.heartbeat(dict(proof, receipt_id="cancel"))
        self.release(self.confirmation())
        stop, = self.stops()
        return vm, vm_guard.identity(state), status, stop["payload"]["cancel_identity"]

    def test_cancel_probe_and_final_claim(self):
        sampled = 508.0  # 加上 90 秒再回减，恰好落在失效点。
        vm, expected, status, identity = self._prepare_cancel_claim(sampled)

        def claim(**kw):
            return vm_guard.claim_release(vm.root, expected, now_mono=sampled+1, immediate=True, **kw)

        self.assertFalse(vm_guard.claim_release(vm.root, expected, now_mono=sampled+90,
                                                immediate=True, cancel_identity=identity))
        self.assertFalse(claim())
        self.assertFalse(claim(cancel_identity=dict(identity, generation=99)))
        self.assertFalse(claim(cancel_identity=identity, offline_s=100))
        status.return_value = dict(running=[], waiting=[{"name": "other"}])
        with self.assertRaises(ValueError):
            claim(cancel_identity=identity)
        self.assertTrue(vm_guard.read_guard_state(vm.root)["recovery_keep"])
        status.return_value = dict(running=[], waiting=[])
        self.assertTrue(claim(cancel_identity=identity))
        final = vm_guard.read_guard_state(vm.root)
        self.assertTrue(final["release_claimed"])
        self.assertFalse(vm_guard.recovery_protected(final))
        self.assertEqual((vm.source / "out/result").read_text(), "唯一结果")

    def test_cancel_claim_straddles_proof_ttl(self):
        sampled = 508.73153527437904
        vm, expected, _, identity = self._prepare_cancel_claim(sampled)
        # 加法向下舍入，失效点落在两个相邻浮点数之间。先试过期，成功认领会消耗凭证。
        before = sampled + vm_guard.PROOF_TTL
        after = math.nextafter(before, math.inf)
        self.assertLess(before - sampled, vm_guard.PROOF_TTL)
        self.assertGreater(after - sampled, vm_guard.PROOF_TTL)
        self.assertFalse(vm_guard.claim_release(vm.root, expected, now_mono=after,
                                                immediate=True, cancel_identity=identity))
        self.assertTrue(vm_guard.claim_release(vm.root, expected, now_mono=before,
                                               immediate=True, cancel_identity=identity))

    def test_cancel_rechecks_queue_gpu_and_retained_result(self):
        vm, old, status = self.prepare_vm("CPU")
        request = dict(old, generation=2, cancel_probe_id="first")
        status.return_value = dict(running=[dict(attempt_id=vm.aid, gpus=["gpu-0"])])
        with self.assertRaisesRegex(ValueError, "执行队列未排空"):
            vm_guard.cancel_probe(vm.root, request)
        status.return_value = dict(running=[], waiting=[])
        with patch.object(labmon_agent, "_check_vram_zero", return_value=(False, "占用")), self.assertRaises(ValueError):
            vm_guard.cancel_probe(vm.root, request)
        with patch.object(labmon_agent, "_check_vram_zero", return_value=(True, "")):
            vm_guard.cancel_probe(vm.root, request)
            state = vm_guard.read_guard_state(vm.root)
            self.assertFalse(vm_guard.claim_release(vm.root, vm_guard.identity(state), now_mono=state["cancel_verified_mono"],
                                                    immediate=True, cancel_identity=state["cancel_identity"]))
        with self.assertRaises(ValueError):
            vm_guard._claim_recovery(vm.root, old, start=False)
        self.assertFalse(vm_guard.read_guard_state(vm.root).get("release_claimed"))

    def test_failed_probe_preserves_compute_limits(self):
        vm, probe, status = self.prepare_vm()
        status.return_value = dict(running=[dict(attempt_id=vm.aid)])
        initial = vm_guard.read_guard_state(vm.root)
        initial.update(terminal=False, compute_state="running", board_seen=0, control_seen=0)
        for limit, due in ((100, 100), (7200, 3600)):
            with self.subTest(limit=limit), patch.object(vm_guard, "stop_owned_compute", return_value=True) as stop:
                vm_guard.publish_guard_state(vm.root, dict(initial, task_limit=limit))
                with self.assertRaisesRegex(ValueError, "执行队列未排空"):
                    vm_guard._claim_recovery(vm.root, probe, start=False)
                vm_guard._check_runtime_limit(vm.root, due-1)
                stop.assert_not_called()
                vm_guard._check_runtime_limit(vm.root, due+1)
                stop.assert_called_once()
                self.assertEqual(vm_guard.identity(stop.call_args.args[0]), vm_guard.identity(initial))
                # 即使计算和交付都已结束，保卡也必须挡住立即释卡。
                self.assertFalse(vm_guard.claim_release(vm.root, vm_guard.identity(initial), now_mono=due+2,
                                                       inspect=lambda _: ("ended", "confirmed"), immediate=True))
                state = vm_guard.read_guard_state(vm.root)
                self.assertTrue(state["recovery_keep"] and state["forced_end"])
                self.assertFalse(state.get("release_claimed"))

    def test_cpu_recovery_without_nvidia_smi(self):
        vm, probe, status = self.prepare_vm("CPU")
        with patch.object(labmon_agent.shutil, "which", return_value=None), \
                patch.object(labmon_agent, "_check_vram_zero", wraps=labmon_agent._check_vram_zero) as check:
            resumed = self.recover_vm(vm, probe, status)
            check.assert_not_called()
        self.assertEqual(resumed.accel, "CPU")

    def test_recovery_remembers_gpu_after_queue_drains(self):
        vm, probe, status = self.prepare_vm("CPU")
        status.return_value = dict(running=[dict(attempt_id=vm.aid, gpus=["gpu-0"])])
        with self.assertRaisesRegex(ValueError, "执行队列未排空"):
            vm_guard._claim_recovery(vm.root, probe, start=False)
        status.return_value = dict(running=[], waiting=[])
        with patch.object(labmon_agent.shutil, "which", return_value=None), self.assertRaisesRegex(ValueError, "显存"):
            vm_guard._claim_recovery(vm.root, probe, start=False)
        self.check_state("stopping", "releasing")

    def test_guard_recovers_without_replaying_workspace(self):
        vm, probe, status = self.prepare_vm()
        with patch.object(labmon_agent, "_check_vram_zero", return_value=(True, "")) as check:
            self.recover_vm(vm, probe, status)
            self.assertTrue(check.called)

    def recover_vm(self, vm, probe, status):
        for value in (None, {}, dict(running=[{}]), dict(waiting=[{}])):
            status.return_value = value
            with self.assertRaises(ValueError):
                vm_guard._claim_recovery(vm.root, probe, start=False)
        status.return_value = dict(running=[], waiting=[], info=dict(gpus=[]))
        proof = vm_guard._claim_recovery(vm.root, probe, start=False)
        self.heartbeat(dict(proof, receipt_id="probe"))
        start, = self.heartbeat()["recovery_assignments"]
        raw = start["recovery_token"]
        start.update(board_url="https://board.invalid", jobs="不可执行", seed_files=["不可写入"])
        resumed = self.run_vm(vm, start)
        state = vm_guard.read_guard_state(vm.root)
        self.assertNotIn(raw, json.dumps(state))
        self.assertFalse(vm.source.exists())
        self.assertEqual((vm.dest / "out/result").read_text(), "唯一结果")
        self.assertEqual(self.saved_card()["state"], "warm_idle")
        self.assertIsNone(resumed.jobs_file)
        self.assertEqual(resumed.instance_id, self.job["instance_id"])
        self.assertFalse(resumed._lease_q)
        self.assertEqual(resumed._lease_stage, "cleaned")
        # 使用看门狗实际生成的普通同步摘要，验证隔离回执能交接且不改写交付结论。
        self.ordinary_sync({"agent_token": resumed.http._token}, resumed._build_ephemeral_meta()["pool_lease"])
        self.assertNotIn("recovery", self.saved_card())
        self.assertEqual(self.result_state(self.job), "expired")
        self.check_state("killed", "released")
        return resumed

    def run_vm(self, vm, start):
        steps = []
        def post(http, method, path, *, body, timeout):
            self.assertEqual((method, path), ("POST", "/api/agent/sync"))
            steps.append(body["recovery_receipt"]["stage"])
            self.assertLessEqual(len(steps), 4)
            code, _, data = fixtures.memory_request(path, http._token, body=body)
            self.assertEqual(code, 200, data)
            if len(steps) == 1:
                revoke, = self.heartbeat()["sync_assignments"]
                vm.revoke(self, self.job, revoke)
            if len(steps) == 3:
                raise OSError("交接回包丢失")
            return code, json.loads(data)

        state = vm_guard.read_guard_state(vm.root)
        with patch.object(vm_guard, "_self_starttime", return_value=123), \
                patch.object(labmon_agent._HttpClient, "request", post), \
                patch.object(labmon_agent.EphemeralAgent, "run_ephemeral", lambda obj: obj):
            resumed = vm_guard.recover_agent(vm.root, labmon_agent, state, start, wait=lambda _: None)
        self.assertEqual(steps, ["exited", "exited", "cleaned", "cleaned"])
        self.addCleanup(resumed.stop)
        return resumed


class RevokedRecovery(RecoveryBase):
    probe = Recovery.probe
    issue = Recovery.issue
    sync = Recovery.sync
    cleaned = Recovery.cleaned

    def setUp(self):
        self.prepare_hold()

    def remove(self):
        pool.remove_member(self.pid, self.member.name, who=self.owner, t=self.now)
        return self.saved_card()["recovery"]

    def test_concurrent_revocation_after_token_write(self):
        """签发完成、回包缓存尚未写入时，另一线程能检查通道并撤权。"""
        proof = self.cleaned()
        issue = agent.issue_ephemeral_token

        def revoke():
            self.assertFalse(agent.is_online(self.name, t=self.now))
            return self.remove()

        def issue_then_revoke(*args, **kwargs):
            result = issue(*args, **kwargs)
            progress = worker.submit(revoke).result(timeout=5)
            self.assertEqual(progress["cancel_from"], "handoff_pending")
            return result

        with ThreadPoolExecutor(max_workers=1) as worker, patch.object(agent, "issue_ephemeral_token", issue_then_revoke):
            with self.assertRaises(users.Denied):
                self.sync(proof)
        self.assertIsNone(agent.token_info(self.name))
        self.assertFalse(ephemeral._RECOVERY or ephemeral._HANDOFF)
        self.check_state("killed", "released")

    def test_failed_handoff_write_preserves_channel(self):
        """签发失败时保留原通道，已提交的清理结算仍可撤权。"""
        proof = self.cleaned()
        ch = agent._chan(self.name)
        ch.status_verified = ch.probe_verified = True

        def fail_write(path, *args, **kwargs):
            self.assertEqual(path, agent.token_path())
            self.assertTrue(ephemeral._LOCK.locked())
            raise OSError("模拟令牌写入失败")

        with patch.object(agent, "write_atomic", fail_write), self.assertRaises(agent.TokenStoreError):
            self.sync(proof)
        self.assertTrue(ch.status_verified and ch.probe_verified)
        self.assertIsNone(agent.token_info(self.name))
        self.assertFalse(ephemeral._HANDOFF)
        self.assertEqual(self.remove()["cancel_from"], "handoff_pending")
        self.check_state("killed", "released")

    def test_before_probe_and_repeat(self):
        self.transaction(lambda conn, grab, card: recovery.begin(card, self.now))
        first = self.remove()
        self.assertEqual(first["phase"], "cancel_pending")
        self.now += 500
        self.assertEqual(first, self.remove())
        self.assertFalse(self.heartbeat()["recovery_assignments"])

    def test_leave_after_probe(self):
        old = self.probe()
        pool.leave_pool(self.pid, who=self.member)
        self.assertFalse(self.heartbeat(old)["recovery_assignments"])
        self.assertGreater(self.saved_card()["recovery"]["generation"], old["generation"])

    def test_delete_after_verification(self):
        self.heartbeat(self.probe())
        pool.remove_user_memberships(self.member.name)
        self.assertEqual(self.saved_card()["recovery"]["cancel_from"], "probe_verified")
        self.assertFalse(self.heartbeat()["recovery_assignments"])
        self.assertFalse(ephemeral._RECOVERY)

    def test_rejoin_cannot_restore(self):
        proof = self.issue()
        self.remove()
        self.rejoin()
        self.now += 700
        self.assertFalse(self.heartbeat(proof)["recovery_assignments"])
        with self.assertRaises(users.Denied):
            self.sync(proof)
        self.assertFalse(ephemeral._RECOVERY)
        self.assertEqual(self.saved_card()["recovery"]["phase"], "cancel_pending")

    def test_leave_during_cleanup(self):
        proof = self.issue()
        self.sync(proof)
        pool.leave_pool(self.pid, who=self.member)
        with self.assertRaises(users.Denied):
            self.sync(dict(proof, stage="cleaned", warm_state="warm_idle", guard_state="idle"))
        revoke, = self.heartbeat()["sync_assignments"]
        self.assertEqual(revoke["drive_stage"], "revoke")
        self.assertFalse({"folder_id", "remote_spec", "auth"} & revoke.keys())
        self.check_state("stopping", "releasing")

    def test_handoff_cancel_and_late_sync(self):
        proof = self.cleaned()
        normal = self.sync(proof)
        end = self.check_state("killed", "released")
        self.remove()
        with self.assertRaises(users.Denied):
            self.ordinary_sync(normal, proof)
        self.assertFalse(recovery.confirm_handoff(self.saved_card(), proof, self.now))
        self.assertFalse(ephemeral._RECOVERY or ephemeral._HANDOFF)
        self.assertEqual(end, self.check_state("killed", "released"))

    def test_duplicate_stop(self):
        self.issue()
        before = self.saved_card()
        with self.assertRaises(pool.ColabPoolError):
            pool.queue_kill(self.member, self.proj, self.pid, "train", requeue=True, t=self.now,
                            dispatch_fn=lambda *a: dict(ok=False))
        after = self.saved_card()
        for key in ("lease_gen", "reset_gen", "recovery"):
            self.assertEqual(before[key], after[key])
        with store.colab_read_conn() as conn:
            self.assertEqual(conn.execute("SELECT requeue_on_stop FROM colab_jobs WHERE job_id=?",
                                          (self.job["job_id"],)).fetchone()[0], 0)

    def test_completed_handoff_is_untouched(self):
        proof = self.cleaned()
        self.ordinary_sync(self.sync(proof), dict(proof, pool_id=self.pid, active_slots=[], keepalive_idle=True))
        pool.remove_member(self.pid, self.member.name, who=self.owner, t=self.now)
        self.assertNotIn("recovery", self.saved_card())
        self.assertTrue(self.saved_card()["recovery_keep"])

    def test_missing_member_backfill(self):
        self.issue()
        with patch.object(users, "can_write_project", return_value=False):
            self.inspect_cards(self.now)
        self.assertEqual(self.saved_card()["recovery"]["phase"], "agent_pending")
        with store.colab_write_tx("模拟升级前退池") as conn:
            conn.execute("DELETE FROM colab_pool_members WHERE pool_id=? AND user=?", (self.pid, self.member.name))
        self.inspect_cards(self.now)
        self.assertEqual(self.saved_card()["recovery"]["phase"], "cancel_pending")

    def test_handoff_uses_original_delivery_ledger(self):
        proof = self.issue()
        self.delivered()
        proof.update(result_state="confirmed", drive_stage="confirmed")
        self.sync(proof)
        self.sync(dict(proof, stage="cleaned", guard_state="idle", warm_state="warm_idle"))
        end = self.check_state("killed", "released")
        self.remove()
        self.heartbeat(self.cancel_job())
        card = self.saved_card()
        self.assertEqual(card["state"], "warm_idle")
        self.assertEqual(card["recovery"]["phase"], "cancel_verified")
        self.release(self.confirmation())
        self.assertEqual(len(self.stops()), 1)
        self.assertEqual(end, self.check_state("killed", "released"))

    def test_cancelled_handoff_keeps_other_credentials(self):
        proof = self.cleaned()
        normal = self.sync(proof)
        other, _ = agent.issue_ephemeral_token(self.name, instance_id=proof["instance_id"], project=self.proj,
                                                by=self.member.name, t=self.now)
        self.remove()
        with self.assertRaises(users.Denied):
            self.ordinary_sync(normal, proof)
        self.assertIn(agent._h(other), agent._read_tokens()["tokens"])

    def test_cancel_diagnostics_and_no_busy_loop(self):
        from labmon.colab_pool import dispatch_queue
        self.issue()
        start = self.remove()["cancelled_at"]
        events = []

        def inspect(conn, grab, card):
            recovery.inspect_cancel_in_tx(conn, self.pid, grab, card, self.now, events)
            recovery._retry(card["recovery"], self.now, "timeout")
            self.assertEqual(card["recovery"]["phase"], "cancel_pending")
            return list(dispatch_queue.cancel_deadlines(grab, self.now))

        for dt, due in ((0, 180), (180, 300), (300, 600), (600, None), (10000, None)):
            self.now = start + dt
            deadlines = self.transaction(inspect)
            self.assertEqual(min(deadlines, default=None), start + due if due else None)
            self.assertEqual(pool.next_colab_grab_due_at(self.now), start + due if due else None)
        self.assertEqual(len(events), 1)

    def test_manual_transition_requires_current_evidence(self):
        from labmon.colab_pool import card_lifecycle
        args = self.verify_cancel()
        card = self.saved_card()
        before = json.dumps(card)
        proof = dict(generation=args["recovery_generation"], release_ready=True)

        def decide(target, policy="manual", now=self.now, **updates):
            return card_lifecycle.transition(target, "recovery_cancel_release", evidence=dict(proof, **updates),
                                             policy=policy, now=now)
        self.assertEqual(decide(card).actions, ("consume_recovery", "enqueue_stop"))
        self.assertFalse(decide(card, policy="idle").allowed)
        self.assertFalse(decide(card, release_ready=False).allowed)
        self.assertFalse(decide(card, generation=99).allowed)
        self.assertFalse(decide(card, now=self.now+90).allowed)
        for update in (dict(state="busy"), dict(hold_from="stop_revalidate"), dict(host_id="other"),
                       dict(drive_verified=None), dict(pending_job="next")):
            self.assertFalse(decide(dict(card, **update)).allowed)
        self.assertEqual(json.dumps(card), before)
        self.assertFalse(self.stops())

    def test_projection_is_redacted_and_permission_aware(self):
        self.issue()
        self.delivered()
        self.remove()
        self.rejoin()
        self.hb.update(recovery_cancel_protocol=1)
        self.heartbeat()
        def preview(actor):
            row, = pool.get_pool_host_view(self.pid, who=actor, t=self.now)["warm_cards"]
            for field in ("recovery_op_id", "cancel_probe_id", "recovery_token", "provider_baseline", "cancel_release"):
                self.assertNotIn(field, json.dumps(row))
            self.assertFalse(row["recovery_ready"])
            return row
        pending = preview(self.owner)
        self.assertFalse(pending["actions"]["release"]["allowed"])
        self.assertEqual(pending["recovery"]["blocked_by"], "awaiting_probe")
        self.heartbeat(self.cancel_job())
        self.assertFalse(preview(self.member)["actions"]["release"]["visible"])
        self.assertTrue(preview(self.owner)["actions"]["release"]["allowed"])
        self.release(self.confirmation())
        self.assertFalse(preview(self.owner)["actions"]["release"]["allowed"])

    def test_verified_release(self):
        from labmon import caps
        args = self.verify_cancel()
        row, = pool.get_pool_host_view(self.pid, who=self.owner, t=self.now)["warm_cards"]
        self.assertTrue(row["actions"]["release"]["allowed"], row["actions"])
        self.assertTrue(row["actions"]["release"]["confirm_recovery_cancel"])
        profile = caps.host_caps(ephemeral._agent_host_cfg(self.rec))
        self.assertTrue(caps.supports(profile, "recovery_cancel_protocol", runtime=caps.host_runtime(row))[0])
        result = self.release(args)
        self.assertFalse(result["already_releasing"])
        self.assertTrue(self.release(args)["already_releasing"])
        self.assertEqual(self.saved_card()["state"], "releasing")
        self.assertNotIn("recovery", self.saved_card())
        self.assertNotIn("recovery_op_id", agent._provider_outbox_file(self.pid).read_text())
        self.assertNotIn("cancel_identity", agent._provider_outbox_file(self.pid).read_text())
        stop, = self.stops()
        self.assertEqual(stop["op_id"], result["stop_op_id"])
        self.assertEqual(stop["payload"]["cancel_identity"]["generation"], args["recovery_generation"])
        self.assertFalse(self.stops())
        self.check_state("stopping", "releasing")

    def test_proof_expires_before_stop_delivery(self):
        args = self.verify_cancel()
        result = self.release(args)
        self.now += 91
        self.inspect_cards(self.now)
        self.assertEqual(self.saved_card()["state"], "releasing")
        self.assertFalse(self.stops())
        self.heartbeat(self.cancel_job())
        self.inspect_cards(self.now)
        renewed = self.release(args)
        self.assertTrue(renewed["already_releasing"])
        stop, = self.stops()
        self.assertEqual(stop["op_id"], renewed["stop_op_id"])
        self.assertNotEqual(stop["op_id"], result["stop_op_id"])
        self.assertFalse(self.stops())

    def test_confirmation_http(self):
        args = self.verify_cancel()
        path = "/api/colab/pools/" + self.pid + "/cards/release"

        def post(user, body, expected, role="user"):
            token = fixtures.make_token(user, role, ("read", "project", "admin") if role == "admin" else ("read", "project"))
            code, _, raw = fixtures.memory_request(path, token, body=body)
            self.assertEqual(code, expected, raw)
            return json.loads(raw)
        for user in ("bob", "charlie"):
            post(user, args, 403)
        post("boss", args, 403, "admin")
        for update in (dict(instance_id="other"), dict(host_id="next"), dict(recovery_generation=1),
                       dict(recovery_generation=True), dict(confirm_recovery_cancel=1), dict(confirm_recovery_cancel=False)):
            post("alice", dict(args, **update), 409)
        post("alice", dict(session_name=self.name), 409)
        self.assertFalse(self.stops())
        fixtures.join_colab_pool(self.pid, "boss", who=self.owner, t=self.now)
        self.assertTrue(post("boss", args, 200, "admin")["stop_op_id"])
        self.assertTrue(post("alice", args, 200)["already_releasing"])

    def test_unconfirmed_result_and_old_peers(self):
        self.issue()
        self.remove()
        self.now += 181
        self.assertFalse(self.heartbeat()["recovery_assignments"])
        self.assertEqual(self.saved_card()["recovery"]["last_error_code"], "provider_upgrade")
        proof = self.cancel_job()
        self.heartbeat(dict(proof, recovery_cancel_protocol=0))
        self.assertEqual(self.saved_card()["recovery"]["last_error_code"], "vm_upgrade")
        self.heartbeat(self.cancel_job())
        self.assertEqual(self.saved_card()["recovery"]["last_error_code"], "result_unconfirmed")
        self.assertFalse(self.stops())

    def test_delivery_rechecked_at_confirmation(self):
        args = self.verify_cancel()
        original = self.saved_card()
        for update in (dict(result_state="unknown"), dict(result_state="pending"), dict(result_state="failed"),
                       dict(drive_stage="expired"), dict(result_held=True), dict(isolated_gen=original["reset_gen"]),
                       dict(sync_mode="off"), dict(identity_conflict=True), dict(lease_id="new")):
            with self.subTest(update=update):
                self.transaction(lambda conn, grab, card: card.update(update))
                with self.assertRaises(pool.ColabPoolError) as exc:
                    self.release(args)
                self.assertEqual(exc.exception.code, 409)
                self.assertFalse(self.stops())
                self.transaction(lambda conn, grab, card: card.update({k: original.get(k) for k in update}))

    def test_auto_cannot_claim_off(self):
        self.issue()
        self.remove()
        proof = dict(self.cancel_job(), sync_mode="off", result_state="not_required")
        self.heartbeat(proof)
        self.assertEqual(self.saved_card()["recovery"]["phase"], "cancel_pending")

    def test_missing_requires_two_samples(self):
        self.issue()
        self.remove()
        self.hb["sessions"] = []
        self.heartbeat()
        self.assertEqual(self.saved_card()["missing_count"], 1)
        self.heartbeat()
        with self.assertRaises(KeyError):
            self.saved_card()
        self.check_state("killed", "released")
        self.assertFalse(self.stops())

    def test_changed_between_pick_and_delivery(self):
        from labmon.colab_pool import provider
        self.release(self.verify_cancel())
        claim = provider.record_stop_op_delivered

        def changed(*args, **kwargs):
            self.transaction(lambda conn, grab, card: card.update(lease_gen=50))
            return claim(*args, **kwargs)
        with patch.object(provider, "record_stop_op_delivered", side_effect=changed) as spy:
            self.assertFalse(self.stops())
            spy.assert_called_once()
        self.assertFalse(self.saved_card().get("stop_delivered"))


class OffRecovery(RecoveryBase):
    probe = Recovery.probe
    issue = Recovery.issue
    remove = RevokedRecovery.remove

    def test_no_delivery_required(self):
        self.prepare_hold(off=True)
        self.issue()
        self.remove()
        self.heartbeat(dict(self.cancel_job(), sync_mode="off", result_state="not_required"))
        card = self.saved_card()
        self.assertEqual(card["recovery"]["phase"], "cancel_verified", card["recovery"].get("last_error_code"))
        self.release(self.confirmation())
        self.assertEqual(len(self.stops()), 1)
