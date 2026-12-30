"""托管热卡失联后的同实例恢复。全部身份和会话均为离线合成。"""
import json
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

    def prepare_hold(self, accel="A100"):
        self.enterContext(patch.dict(ephemeral._RECOVERY, clear=True))
        self.enterContext(patch.dict(ephemeral._HANDOFF, clear=True))
        self.setup_pool(accel=accel)
        reservation, self.job = self.prepared()
        self.start_payload = reservation["payload"]
        self.report(self.job, stage="running", warm_state="busy", guard_state="active", drive_stage="running",
                    recovery_protocol=1, isolation_protocol=1)
        self.rec.update(project=self.proj, attempt_id=self.job["attempt_id"], lease_id=self.job["lease_id"],
                        state="down", managed_release=True, expected_launch_op_id="launch")
        ephemeral.save_json(ephemeral._file(self.name), self.rec)
        with self.assertRaises(pool.ColabPoolError):
            pool.queue_kill(self.member, self.proj, self.pid, "train", release=False, t=self.now,
                        dispatch_fn=lambda *a: dict(ok=False, error="通道失联"))
        self.now += 1801
        self.inspect_cards(self.now)
        self.hb.update(sessions=[dict(name=self.name, endpoint="test", status="ACTIVE", accel=accel, high_mem=accel == "A100")],
                       guard_version=1, recovery_protocol=1, isolation_protocol=1, sessions_complete=True,
                       reconciled=True)
        self.clock = self.enterContext(fixtures.Clock(fixed=self.now))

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
