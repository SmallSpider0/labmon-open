"""固定故障序列。故障停止且收齐可信证据后，有限步内必须有可用出口。"""
import io
import json
import queue
import random
import urllib.error
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from labmon import agent, colabpool as pool, ephemeral, store, users, util
from labmon import exthost, labmon_agent as resident
from labmon.colab_pool import attempts, guard, recovery
from tests import test_agent_auto_update as update
from tests import fixtures, test_colab_auto_sync as auto, test_colab_host as host, test_colab_recovery as rec
from tests.sizes import MediumTest
from tests.test_agent_auto_uninstall_e2e import HID, _AutoUninstallFixture


def watch_release(case):
    """租约释放是正常结算，放掉物理卡的指令则不能入队或下发。"""
    queued = case.enterContext(patch.object(attempts, "_queue_outbox_in_tx", wraps=attempts._queue_outbox_in_tx))
    sent = case.enterContext(patch.object(agent, "provider_enqueue", wraps=agent.provider_enqueue))

    def check():
        for spy in (queued, sent):
            for call in spy.call_args_list:
                op = call.args[1] if len(call.args) > 1 else call.kwargs["op"]
                case.assertNotIn(op, ("stop", "release"))
    case.addCleanup(check)


class RecoveryChaos(rec.RecoveryBase):
    TEST_SIZE = "medium"
    probe = rec.Recovery.probe
    issue = rec.Recovery.issue
    sync = rec.Recovery.sync
    confirm_handoff = rec.Recovery.confirm_handoff

    cleaned = rec.Recovery.cleaned
    remove = rec.RevokedRecovery.remove

    def test_revoked_recovery_never_reissues_after_restart(self):
        watch_release(self)
        self.prepare_hold()
        old = self.issue()
        start = self.remove()
        ephemeral._RECOVERY.clear()
        ephemeral._HANDOFF.clear()
        for sec, phase in ((180, "verifying"), (300, "blocked"), (600, "attention"), (3600, "attention")):
            self.now = start["cancelled_at"] + sec
            self.inspect_cards(self.now)
            for _ in range(2):
                self.assertFalse(self.heartbeat(old)["recovery_assignments"])
            p = self.saved_card()["recovery"]
            self.assertEqual((p["phase"], p["diagnostic"]), ("cancel_pending", phase))
            self.assertEqual(p["warned"], sec >= 600)
        self.rejoin()
        self.assertFalse(self.heartbeat(old)["recovery_assignments"])
        self.assertFalse(ephemeral._RECOVERY)
        with self.assertRaises(users.Denied):
            self.sync(old)

    def test_revoked_handoff_does_not_settle_twice(self):
        for stage in ("before", "after", "response"):
            with self.subTest(stage=stage):
                case = rec.RevokedRecovery()
                try:
                    case.setUp()
                    self.revoked_handoff(case, stage)
                finally:
                    case.doCleanups()

    def revoked_handoff(self, case, stage):
        proof = case.cleaned()
        issued = []
        end = []

        def revoke():
            end.append(case.check_state("killed", "released"))
            with store.colab_read_conn() as db:
                end.append(db.execute("SELECT COUNT(*), SUM(cu) FROM colab_cu_ledger").fetchone())
            case.remove()

        original = agent.issue_ephemeral_token
        resume = ephemeral.resume_recovered_agent

        def inject(*args, **kw):
            if stage == "before":
                revoke()
                return resume(*args, **kw)
            result = original(*args, **kw)
            issued.append(result[0])
            revoke()
            return result

        if stage == "response":
            issued.append(case.sync(proof)["agent_token"])
            revoke()
        else:
            target = (ephemeral, "resume_recovered_agent") if stage == "before" else (agent, "issue_ephemeral_token")
            with patch.object(*target, side_effect=inject), self.assertRaises(users.Denied):
                case.sync(proof)
        for token in issued:
            with self.assertRaises(users.Denied):
                case.ordinary_sync(dict(agent_token=token), proof)
        case.inspect_cards(case.now+1000)
        self.assertFalse(ephemeral._RECOVERY or ephemeral._HANDOFF)
        self.assertIsNone(agent.token_info(case.name))
        self.assertEqual(case.check_state("killed", "released"), end[0])
        with store.colab_read_conn() as db:
            self.assertEqual(db.execute("SELECT COUNT(*), SUM(cu) FROM colab_cu_ledger").fetchone(), end[1])

    def test_revoked_recovery_release_requires_fresh_proof(self):
        self.prepare_hold()
        args = self.verify_cancel()
        for mutate in (dict(identity_conflict=True), dict(active_slots=["new"]), dict(rescue_owner="bob"),
                       dict(sync_failed=True), dict(drive_verified=None)):
            before = self.saved_card()
            self.transaction(lambda conn, grab, card: card.update(mutate))
            with self.assertRaises(pool.ColabPoolError):
                self.release(args)
            self.transaction(lambda conn, grab, card: card.update({k: before.get(k) for k in mutate}))
        self.transaction(lambda conn, grab, card: grab.update(lease_frozen=True))
        with self.assertRaises(pool.ColabPoolError):
            self.release(args)
        self.transaction(lambda conn, grab, card: grab.update(lease_frozen=False))
        status = agent.provider_status(self.pid, t=self.now)
        for changes in (dict(online=False), dict(observed_at=1), dict(sessions_complete=False)):
            with patch.object(agent, "provider_status", return_value=dict(status, **changes)), self.assertRaises(pool.ColabPoolError):
                self.release(args)
        self.now += 100
        with self.assertRaises(pool.ColabPoolError):
            self.release(args)
        proof = self.cancel_job()
        self.heartbeat(proof)
        with self.assertRaises(pool.ColabPoolError):
            self.release(args)
        current = self.confirmation()
        op = self.release(current)["stop_op_id"]
        self.assertTrue(self.release(current)["already_releasing"])
        self.assertEqual([c["op_id"] for c in self.stops()], [op])

    def test_revoked_recovery_preserves_unconfirmed_result(self):
        watch_release(self)
        self.prepare_hold()
        proof = self.issue()
        self.sync(proof)
        self.remove()
        self.rejoin()
        for isolated in (False, True):
            self.now += 10000
            self.hb.update(boot_id="new" if isolated else "first")
            self.inspect_cards(self.now)
            job = self.cancel_job()
            reply = self.heartbeat(dict(job, isolated_gen=job["execution_gen"] if isolated else 0))
            self.assertTrue(all(a["drive_stage"] == "revoke" for a in reply["sync_assignments"]))
            self.assertEqual(self.saved_card()["recovery"]["phase"], "cancel_pending")
            self.assertNotEqual(self.saved_card()["result_state"], "confirmed")
            self.assertEqual(self.result_state(self.job), "expired")
            self.assertIsNone(guard.release_permit(self.saved_card(), {}, self.now, manual=True))
            self.assertFalse(ephemeral._RECOVERY)
            self.check_state("stopping", "releasing")

    def retry(self, proof):
        # 看板重启仅丢失内存授权，磁盘上的租约与恢复进度原样保留。
        ephemeral._RECOVERY.clear()
        ephemeral._HANDOFF.clear()
        with self.assertRaises(users.Denied):
            self.sync(proof)
        self.now += recovery.RECOVERY_TTL
        self.assertFalse(self.heartbeat()["recovery_assignments"])
        progress = self.saved_card()["recovery"]
        self.assertEqual(progress["phase"], "probe_pending")
        self.assertLessEqual(progress["retry_at"] - self.now, 300)
        self.now = progress["retry_at"]
        new = self.issue(retry=True)
        self.assertEqual(new["recovery_op_id"], proof["recovery_op_id"])
        self.assertGreater(new["generation"], proof["generation"])
        with self.assertRaises(users.Denied):
            self.sync(proof)
        return new

    def test_repeated_crash_and_handoff_restart(self):
        watch_release(self)
        self.prepare_hold()
        self.check_state("stopping", "releasing")
        self.assertIsNone(agent.token_info(self.name))
        rng = random.Random(2184)
        # 首次授权后 Agent 未发同步就崩溃，随后分别在同步前、收尾时重启看板。
        proof = self.issue()
        for stage in ["agent_pending", *rng.sample(["agent_pending", "reconciling", "reconciling"], 3)]:
            with self.subTest(stage=stage, generation=proof["generation"]):
                if stage == "reconciling":
                    self.assertTrue(self.sync(proof)["reconciling"])
                self.assertEqual(self.saved_card()["recovery"]["phase"], stage)
                proof = self.retry(proof)
                self.check_state("stopping", "releasing")
                self.assertEqual(self.saved_card()["state"], "reconcile_hold")
        self.assertTrue(self.sync(proof)["reconciling"])
        revoke, = self.heartbeat()["sync_assignments"]
        self.assertEqual(revoke["drive_stage"], "revoke")
        proof.update(stage="cleaned", guard_state="idle", warm_state="warm_idle",
                     drive_stage="expired", isolated_gen=proof["execution_gen"])
        normal = self.sync(proof)
        end = self.check_state("killed", "released")
        for _ in range(2):
            card = self.saved_card()
            self.assertEqual(card["recovery"]["phase"], "handoff_pending")
            self.assertIsNone(guard.release_permit(card, {}, self.now, idle_s=0))
            self.ordinary_sync(normal, dict(proof, lease_gen=proof["lease_gen"] + 1))
            self.assertFalse(self.saved_card()["warm_agent_ready"])
            new = self.retry(proof)
            self.assertFalse(self.sync(new)["cleanup"])
            proof.update(generation=new["generation"])
            normal = self.sync(proof)
            self.assertEqual(end, self.check_state("killed", "released"))
        self.confirm_handoff(proof, normal)


class LaunchChaos(MediumTest):
    def test_never_online_then_confirmed_gone(self):
        watch_release(self)
        self.pid, owner, _ = host._seed_pool_env(self)
        clock = fixtures.Clock(fixed=host.T0).install(self)
        name = "labmon-pool-alice-test"
        host._enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "train | echo ok", owner, t=clock.time())
        host._seed_created_card(self.pid, name)
        live = [dict(name=name, endpoint="test", accel="A100", high_mem=True)]

        def beat(sessions, delay):
            now = clock.advance(delay)
            body = dict(host._sample(now), reconciled=True, sessions_ok=True, sessions=sessions)
            host._heartbeat_and_tick(self.pid, body, provider_id="p1", t=now, rng=random.Random(2184))
            return pool.get_pool(self.pid)["provider_state"]["grab"]["warm_cards"].get(name)

        beat(live, 5)
        cmd, = agent.provider_poll(self.pid, timeout=0, t=clock.advance(1))["commands"]
        self.assertEqual(cmd["op"], "launch_worker")
        # 启动已确认，但进程在首次同步前退出。单份空清单不能撤销预留。
        ack = dict(op="launch_worker", op_id=cmd["op_id"], ok=True, session_name=name,
                   instance_id=cmd["payload"]["instance_id"])
        pool.handle_provider_ack(self.pid, ack, provider_id="p1", t=clock.time())
        card = beat(live, pool.GRAB_LAUNCH_GRACE_S + 1)
        self.assertEqual((card["state"], card["hold_from"]), ("reconcile_hold", "launch_timeout"))
        for sessions in ([], live, []):
            self.assertEqual(beat(sessions, 2)["lease_id"], card["lease_id"])
        self.assertIsNone(beat([], 2))
        with store.colab_read_conn() as conn:
            lease, = conn.execute("SELECT state FROM colab_leases WHERE lease_id=?", (card["lease_id"],)).fetchone()
            self.assertIn(lease, ("released", "expired"))
            job = conn.execute("SELECT status,current_attempt_id FROM colab_jobs WHERE job_id=?",
                               (card["pending_job"]["job_id"],)).fetchone()
            self.assertEqual(tuple(job), ("queued", None))


class WebCardChaos(MediumTest):
    name, pid, proj, now = auto.PoolFlow.name, auto.PoolFlow.pid, auto.PoolFlow.proj, auto.PoolFlow.now
    transaction = auto.PoolFlow.transaction
    saved_card = auto.PoolFlow.saved_card
    beat = auto.WebRelaunch.beat

    def test_stale_ready_and_previous_instance(self):
        watch_release(self)
        auto.WebRelaunch.setUp(self)
        rng = random.Random(2184)
        self.transaction(lambda conn, grab, card: card.update(state="reconcile_hold", hold_from="agent_offline",
                                                              warm_agent_ready=True, agent_launched=True))
        events = [dict(local_busy=True), dict(guard_state="active"), dict(attempt_id="old")]
        for change in rng.sample(events, len(events)) + rng.choices(events, k=2):
            self.beat(**change)
            pool.colab_grab_tick(self.pid, t=self.now, rng=rng)
            self.assertEqual(self.saved_card()["state"], "reconcile_hold")
        self.beat()
        pool.colab_grab_tick(self.pid, t=self.now, rng=rng)
        card = self.saved_card()
        self.assertEqual(card["state"], "launching")
        self.assertFalse(card["warm_agent_ready"])
        job, = self.beat()["sync_assignments"]
        self.assertEqual(job["prev_instance_id"], self.idle["instance_id"])
        self.assertNotEqual(job["instance_id"], job["prev_instance_id"])
        self.beat(dict(job, state="ready", cwd_rel="."))
        self.assertFalse(self.beat(local_busy=True)["reconcile_accepted"])

        def launches():
            commands = agent.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
            return [c for c in commands if c["op"] == "launch_worker"]

        self.assertFalse(launches())
        self.assertTrue(self.beat()["reconcile_accepted"])
        launch, = launches()
        self.assertEqual(launch["payload"]["prev_instance_id"], self.idle["instance_id"])
        self.assertEqual(launch["payload"]["instance_id"], job["instance_id"])
        self.assertTrue(self.beat(instance_id=job["instance_id"], local_busy=True)["reconcile_accepted"])
        ephemeral.sync_agent_state(card["host_id"], status={"running": []}, instance_id=job["instance_id"], t=self.now)
        pool.colab_grab_tick(self.pid, t=self.now + 1, rng=rng)
        self.assertEqual(self.saved_card()["state"], "busy")


class Controller(resident._ControllerProcess):
    """以内存管道替代进程。沿用控制器的事件核验与关闭逻辑。"""

    def __init__(self, case, source, tx, candidate):
        self.case = case
        self.identity = [tx, update.digest(source)]
        self.events = queue.Queue()
        self.active = False
        self.state = None
        self.offer = case.offer
        self.reader = Mock()
        self.proc = Mock(stdin=io.BytesIO(), stdout=io.BytesIO())
        self.proc.poll.return_value = None
        self.reply("READY", revocation_protocol=1)
        if candidate and case.fault == "ready":
            self.proc.poll.return_value = -9

    def reply(self, event, identity=None, **fields):
        self.events.put(dict(event=event, identity=identity or self.identity, **fields))

    def send(self, event, identity=None, **fields):
        super().send(event, identity, **fields)
        case = self.case
        if event == "DRAIN":
            self.active = False
            case.trace.append("draining")
            if case.fault == "draining":
                self.proc.poll.return_value = -9
            if case.fault == "delete":
                case.receive_delete()
            self.reply("QUIESCED", identity, state={"cursor": 1})
        elif event == "ACTIVATE":
            self.reply("ACTIVE", offer=self.offer)
        elif event == "HEALTH":
            self.reply("HEALTHY")
        elif event == "RETIRE":
            self.active = False
            self.proc.poll.return_value = 0

    def expect(self, event, timeout, stopping, identity=None):
        # 缺事件时立即报错，不消耗真实交接超时。
        if self.events.empty():
            raise TimeoutError(event)
        return super().expect(event, timeout, stopping, identity)


class ResidentChaos(_AutoUninstallFixture, MediumTest):
    old = b"version = 1"
    fault = None
    offer = None

    def setUp(self):
        super().setUp()
        self.install()
        self.trace = []
        self.controllers = []
        self.budget = fixtures.Clock(fixed=1_800_000_000)
        self.enterContext(patch.object(resident, "random", random.Random(2184)))
        self.enterContext(patch.object(resident, "_installed_source", return_value=self.old))
        self.enterContext(patch.object(resident.subprocess, "run", side_effect=self.compile_child))
        self.enterContext(patch.object(resident, "_ControllerProcess", side_effect=self.launch))
        self.protect_worker()
        self.start()

    def protect_worker(self):
        self.worker = Path(self.s.worker_home) / "hosts" / HID / "worker.pid"
        self.worker.parent.mkdir(parents=True, exist_ok=True)
        self.worker.write_text("987654")
        self.signals = []
        for attr in ("kill", "killpg"):
            self.enterContext(patch.object(resident.os, attr, create=True,
                                           side_effect=lambda pid, sig: self.signals.append((pid, sig)) if sig else None))
        self.stop_worker = self.enterContext(patch.object(resident.LabmonAgent, "_op_worker_stop"))
        self.kill_group = self.enterContext(patch.object(resident, "_kill_pgrp"))
        self.addCleanup(self.assert_worker)

    def assert_worker(self):
        self.assertFalse(self.signals)
        self.stop_worker.assert_not_called()
        self.kill_group.assert_not_called()
        self.assertEqual(self.worker.read_text(), "987654")
        self.assertFalse(self.worker.with_name("stopped").exists())
        resident._run_child.assert_not_called()

    def launch(self, source, path, tx, config, enabled, base=None, **kwargs):
        proc = Controller(self, source, tx, base is not None)
        self.controllers.append(proc)
        return proc

    def start(self):
        s = self.s
        s.owner = ("", 0, 0)
        s.enabled = True
        s.store.now = self.budget.time
        s._probe_deletion(self.data())
        s._start()
        s.http._opener.opener.open = self.exchange
        s._health = self.health

    def exchange(self, req, timeout):
        if req.selector != "/api/agent/source":
            return self.open(req, timeout)
        _, sha, size = self.offer
        self.trace.append(req.get_method())
        data = self.new
        if self.fault == "interrupt":
            data = data[:-1]
        if self.fault == "hash":
            data = b"x" * size
        return update.DownloadTest.response(self, data, size, sha)

    def compile_child(self, argv, **kwargs):
        self.trace.append("compile")
        try:
            compile(Path(argv[-2]).read_bytes(), "candidate", "exec")
        except SyntaxError:
            return SimpleNamespace(returncode=1, stdout=b"")
        return SimpleNamespace(returncode=0, stdout=b'{"ok":true}')

    def health(self, candidate, start):
        self.trace.append("probation")
        clock = fixtures.Clock(fixed=start)

        def wait(delay):
            if clock.advance(delay) - start > 21:
                raise TimeoutError
            if self.fault == "crash" and clock.time() - start >= 19:
                candidate.proc.poll.return_value = 1
            if self.fault == "delete_trial":
                self.receive_delete()

        with patch.object(self.s.stop, "wait", wait):
            resident._AgentSupervisor._health(self.s, candidate, start, clock=clock.time)

    def schedule(self, fault, version):
        self.fault = fault
        self.trace.clear()
        self.new = b"def broken(" if fault == "syntax" else f"version = {version}".encode()
        sha = update.digest(self.new)
        self.offer = [self.url, sha, len(self.new)]
        self.s.current.offer = self.s.pending = self.offer
        self.s.due = 0
        return sha

    def attempt(self, fault, version):
        sha = self.schedule(fault, version)
        self.s._tick()
        self.assertIsNone(self.s.pending)
        self.assert_worker()
        return sha

    def assert_healthy(self, data):
        s = self.s
        self.assertEqual(s.store.path.read_bytes(), data)
        self.assertEqual(s.store.state["active_sha"], update.digest(data))
        self.assertEqual(s.current.identity[1], update.digest(data))
        self.assertIsNone(s.current.proc.poll())
        self.assertEqual([p for p in self.controllers if p.active], [s.current])
        self.assertFalse(s.stop.is_set())

    def test_rollback_and_retry(self):
        stages = dict(interrupt="GET", hash="GET", syntax="compile", ready="HEAD",
                      draining="draining", crash="probation")
        rng = random.Random(2184)
        for version, fault in enumerate(rng.sample(list(stages), len(stages)) + rng.choices(list(stages), k=5), 2):
            with self.subTest(fault=fault, version=version):
                sha = self.attempt(fault, version)
                self.assertEqual(self.trace[-1], stages[fault])
                self.assert_healthy(self.old)
                self.assertEqual(self.s.store.state["phase"], "backoff")
                self.assertFalse(self.s.store.allowed(sha))
                expected = "update" if fault in ("interrupt", "hash") else "startup"
                self.assertEqual(self.s.store.state["failures"][sha]["kind"], expected)
                self.budget.advance(1801)
                self.assertTrue(self.s.store.allowed(sha))
        self.attempt(None, 100)
        self.assertEqual(self.s.store.state["phase"], "committed")
        self.assert_healthy(self.new)

    def test_crash_loop_breaker(self):
        for i in range(3):
            sha = self.attempt("crash", 2)
            self.assertEqual(self.trace[-1], "probation")
            self.assert_healthy(self.old)
            self.assertEqual(self.s.store.state["failures"][sha]["count"], i + 1)
            self.budget.advance(1801)
        self.assertEqual(self.s.store.state["phase"], "blocked")
        self.s._tick()
        self.assertFalse(self.s.store.allowed(sha))
        self.assertIsNone(self.s.pending)

    def test_restart_after_publish(self):
        # 模拟启动器在旧控制器交出业务锁之后被杀，跳过进程内异常恢复。
        with patch.object(self.s, "_health", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.attempt(None, 2)
        self.assertEqual(self.s.store.state["phase"], "probation")
        for proc in self.controllers:
            proc.close()
        self.s = resident._AgentSupervisor(self.config)
        self.s.install_id = self.s.store.install_id = self.iid
        self.start()
        self.assert_healthy(self.old)
        self.assertFalse(self.s.store.allowed(self.offer[1]))
        self.assertEqual(self.s.store.state["phase"], "backoff")

    def test_invalid_deletion_sequence(self):
        # 由隔离看板签发真实回执。首次拦下并破坏证明，后续请求重放旧挑战。
        exthost.remove_external(HID, self.who)
        saved = []

        def tamper(req, timeout):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.open(req, timeout)
            with caught.exception as exc:
                self.assertEqual(exc.code, 410)
                fields = json.loads(exc.read())
            if not saved:
                self.assertTrue(self.s.binding.verify(410, fields, fields["nonce"]))
                saved.append(fields.copy())
            if fault == "replay":
                self.assertNotEqual(fields["nonce"], saved[0]["nonce"])
                fields = saved[0]
            elif fault == "invalid":
                fields["proof"] = "0" * 64
            raise urllib.error.HTTPError(req.full_url, status, "", {}, io.BytesIO(json.dumps(fields).encode()))

        rng = random.Random(2184)
        faults = [401, 500, "replay", "invalid"]
        with patch.object(self.s.http._opener.opener, "open", tamper):
            for fault in ["invalid", *rng.sample(faults, len(faults)), *rng.choices(faults, k=8)]:
                status = fault if isinstance(fault, int) else 410
                with self.subTest(fault=fault):
                    self.assertEqual(self.s.http.request("GET", "/api/agent/poll")[0], status)
                    self.assertFalse(self.s.uninstalling or self.s.store.cancelled)
                    self.assertEqual(self.data()["uninstall_state"], "active")
                    self.assertTrue(all(self.paths[k].exists() for k in ("token", "revocation")))
                    self.assert_worker()
                    self.assert_healthy(self.old)

    def receive_delete(self):
        exthost.remove_external(HID, self.who)
        status, _ = self.s.http.request("GET", "/api/agent/poll")
        self.trace.append(status)

    def delete_in_update(self, fault, drop):
        self.drop = drop
        # 从已启动的控制器进入主循环，只允许一轮更新。保留真实 finally 和卸载收尾。
        s = self.s
        self.schedule(fault, 2)
        waits = []

        def wait(delay):
            waits.append(delay)
            if not s.stop.is_set() or len(waits) > 1:
                self.fail("收到删除后未退出主循环")

        with (patch.object(s, "_start"), patch.object(s, "_probe_deletion"),
              patch.object(s.stop, "wait", wait), patch.object(s.store, "commit") as commit,
              patch.object(s.store, "rollback") as rollback, patch.object(s, "_resume") as resume):
            self.assertEqual(s.run(), resident.AGENT_UNINSTALLED_EXIT_CODE)
            for action in (commit, rollback, resume):
                action.assert_not_called()
        self.assertEqual(self.trace[-2:], ["draining" if fault == "delete" else "probation", 410])
        self.assertIsNone(s.pending)
        self.assertTrue(s.stop.is_set() and s.store.cancelled and s.self_uninstall)
        self.assertFalse(any(p.active for p in self.controllers))
        self.assertEqual(self.data()["uninstall_state"], "completed")
        self.assertFalse(any(self.paths[k].exists() for k in ("token", "revocation", "source", "backup", "update")))
        acks = [nonce for path, nonce, _ in self.requests if path == "/api/agent/ack"]
        self.assertEqual(len(acks), 2 if drop else 1)
        self.assertEqual(len(set(acks)), len(acks))
        self.assertEqual(self.tomb()["state"], "committed" if drop else "acknowledged")
        self.assertEqual(s.run(), resident.AGENT_UNINSTALLED_EXIT_CODE)
        self.assert_worker()

    def test_delete_during_drain(self):
        self.delete_in_update("delete", False)

    def test_delete_during_probation_lost_ack(self):
        self.delete_in_update("delete_trial", True)


class CancelChaos(auto.PoolFixture, MediumTest):
    """使用真实预约、账本和心跳。只在本地临时目录与合成实例间丢包。"""

    def setUp(self):
        super().setUp()
        self.reserve()
        self.transaction(lambda db, grab, card: auto.sync.cancel_preparation(db, self.pid, card, self.now))
        card = self.saved_card()
        self.pending = card["cancel_prepare"]
        self.ack = auto.cancel_receipt(self.pending)
        self.assertEqual((card["lease_id"], card["lease_gen"], card["cleaned_attempt_id"]), ("prev", 2, "prev"))
        self.assertEqual(card["idle_since"], self.now-12)
        self.origin = self.now
        self.clock = fixtures.Clock(fixed=self.now).install(self)
        watch_release(self)

    def beat(self, dt, *receipts, session=None, report=None, **extra):
        self.now = self.clock.set(self.origin+dt)
        body = auto.cancel_idle_sample(self.pid, self.saved_card(), self.now, **(report or {}))
        body["sessions"][0].update(session or {})
        body.update(sample_id=str(dt), boot_id="boot", sample_seq=dt, recovery_protocol=None, sync_receipts=list(receipts))
        body.update(extra)
        return pool.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=self.now)

    def restart(self):
        from labmon.colab_pool import model
        agent._provider_chan(self.pid).outbox.clear()
        agent._PROV_HUBS.clear()
        agent._HUBS.clear()
        model._MEM_WATERMARKS.clear()
        self.assertEqual(self.saved_card()["cancel_progress"]["started_at"], self.origin)

    def test_lost_delivery_provider_restart_and_ack_replay(self):
        first, = self.beat(1)["sync_assignments"]
        self.restart()
        job, = self.beat(31, boot_id="new")["sync_assignments"]
        self.assertEqual(job, first)
        root, vm, _, _ = self.reserve_on_vm(job)
        ack = self.cancel_on_vm(job, (root, vm, None, None))
        self.restart()
        state = auto.G.read_guard_state(root)
        self.assertEqual(state["cancelled_prepares"][job["attempt_id"]], job["lease_gen"])
        self.assertTrue(auto.G.update_control(root, dict(vm, drive_action="cancel_prepare",
                        cancel_attempt_id=job["attempt_id"], next_gen=job["lease_gen"]), 50))
        from labmon.colab_host import ColabHostDaemon
        client = ColabHostDaemon(pool_id=self.pid, urls=["https://board.invalid"], token="合成", state_path=root/"provider.json")
        self.addCleanup(client.auto_sync.pool.shutdown)
        self.assertEqual(client.auto_sync.receipts(), [ack])
        self.assertEqual(self.beat(61, boot_id="new")["sync_assignments"], [job])
        for dt in (91, 121):
            reply = self.beat(dt, ack, boot_id="new")
            self.assertEqual(reply["sync_ack_indices"], [0])
            self.assertEqual(self.saved_card()["state"], "warm_idle")
            self.assertNotIn("cancel_progress", self.saved_card())

    def test_old_hold_rebuilds_baseline_once_and_restores_cleaned_attempt(self):
        def migrate(db, grab, card):
            card.pop("cancel_progress")
            card.pop("cleaned_attempt_id")
        self.transaction(migrate)
        self.beat(11, self.ack, report=dict(attempt_id="prev"))
        old = self.saved_card()["cancel_progress"]
        self.assertEqual(old["agent_last_seen_at_start"], self.now)
        self.assertEqual(old["started_at"], self.origin)
        self.assertTrue(old["proof"])
        self.assertFalse(self.inspect_cards(self.now+1))
        self.assertEqual(self.saved_card()["cancel_progress"], old)
        self.beat(41, report=dict(attempt_id="prev"))
        self.assertEqual(self.saved_card()["state"], "warm_idle")
        self.assertEqual(self.saved_card()["cleaned_attempt_id"], "prev")

    def test_bad_receipt_and_missing_nonexecution_evidence(self):
        for dt, change in enumerate((dict(lease_id="other"), dict(lease_gen=4)), 1):
            reply = self.beat(dt, dict(self.ack, **change))
            self.assertFalse(reply["sync_ack_indices"])
            self.assertEqual(reply["sync_deferred"], [self.pending["attempt_id"]])
            self.assertEqual(reply["sync_assignments"][0]["lease_id"], self.pending["lease_id"])
        with store.colab_write_tx("模拟缺失未执行证据") as conn:
            conn.execute("UPDATE colab_attempts SET end_ts=start_ts+1 WHERE attempt_id=?", (self.pending["attempt_id"],))
        reply = self.beat(3, self.ack)
        self.assertFalse(reply["sync_ack_indices"])
        self.assertEqual(reply["sync_deferred"], [self.pending["attempt_id"]])
        self.assertEqual(self.saved_card()["cancel_progress"]["last_error_code"], "attempt_unverified")

    def test_mixed_receipts_only_ack_the_exact_original(self):
        reply = self.beat(1, dict(self.ack, lease_gen=7), self.ack, dict(self.ack, lease_id="other"))
        self.assertEqual(reply["sync_ack_indices"], [1])
        self.assertEqual(self.saved_card()["state"], "warm_idle")

    def test_no_early_ack_and_later_valid_sample(self):
        for dt, fields, reason in ((1, dict(lease_gen=7), "generation_changed"),
                                   (2, dict(lease_gen=2, vm_launch_op_id="new"), "identity_mismatch")):
            self.transaction(lambda db, grab, card: card.update(fields))
            reply = self.beat(dt, self.ack)
            self.assertFalse(reply["sync_ack_indices"])
            self.assertEqual(reply["sync_deferred"], [self.pending["attempt_id"]])
            self.assertEqual(self.saved_card()["cancel_progress"]["last_error_code"], reason)
        self.transaction(lambda db, grab, card: card.update(vm_launch_op_id="launch"))
        self.assertEqual(self.beat(3, self.ack)["sync_ack_indices"], [0])
        self.assertEqual(self.saved_card()["state"], "warm_idle")

    def test_persistent_proof_waits_for_idle_and_vacant_ledger(self):
        reply = self.beat(1, self.ack, session=dict(local_busy=True))
        self.assertEqual(reply["sync_ack_indices"], [0])
        self.assertFalse(reply["sync_assignments"])
        self.assertEqual(self.saved_card()["cancel_progress"]["acknowledged_at"], self.now)
        self.restart()
        for dt, changes in enumerate((
                dict(session=dict(guard_state="active")), dict(reconciled=False),
                dict(sessions_complete=False), dict(sessions_ok=False), dict(inflight_ops=["op"]),
                dict(report=dict(guard_state="active")), dict(report=dict(active_slots=[self.pending])),
                dict(report=dict(result_state="pending")), dict(report=dict(drained=True)),
                dict(report=dict(cancel_guard=dict(launch="launch", prepare="new", gen=3))),
                dict(report=dict(instance_id="other")), dict(report=dict(lease_gen=9)),
                dict(report=dict(cancel_guard=dict(launch="old"))), dict(sessions_ambiguous=True)), 2):
            with self.subTest(changes=changes):
                self.beat(dt, **changes)
                self.assertEqual(self.saved_card()["state"], "reconcile_hold")
                self.assertEqual(self.saved_card()["cancel_progress"]["acknowledged_at"], self.origin+1)
        with store.colab_write_tx("插入同机竞争租约") as db:
            db.execute("INSERT INTO colab_leases(pool_id,lease_id,host_id,instance_id,project,state,acquired_at) "
                       "VALUES (?,'other',?,'inst-1','proj-b','active',?)", (self.pid, self.name, self.now))
        self.beat(20)
        self.assertEqual(self.saved_card()["cancel_progress"]["last_error_code"], "occupied")
        with store.colab_write_tx("竞争租约退出") as db:
            db.execute("UPDATE colab_leases SET state='released' WHERE lease_id='other'")
            db.execute("INSERT INTO colab_attempts(attempt_id,project,job_name,job_id,pool_id,host_id,instance_id,status,start_ts) "
                       "VALUES ('competing','proj-b','other',?,?,?,?,'running',?)",
                       (self.pending["job_id"], self.pid, self.name, "inst-1", self.now))
        self.beat(21)
        self.assertEqual(self.saved_card()["cancel_progress"]["last_error_code"], "occupied")
        with store.colab_write_tx("竞争尝试退出") as db:
            db.execute("UPDATE colab_attempts SET status='killed', end_ts=? WHERE attempt_id='competing'", (self.now,))
        self.assertTrue(self.inspect_cards(self.now+1))
        self.assertEqual(self.saved_card()["state"], "warm_idle")
        self.assertEqual(self.saved_card()["idle_since"], self.origin-12)

    def test_legacy_provider_without_sync_waits_for_agent_proof(self):
        from labmon.colab_pool import dispatch_queue
        for dt, phase in ((1, "pending"), (180, "verifying"), (300, "blocked"), (600, "attention")):
            reply = self.beat(dt, self.ack, sync_protocol=0)
            self.assertFalse(reply["sync_ack_indices"])
            self.assertFalse(reply["sync_assignments"])
            p = self.saved_card()["cancel_progress"]
            self.assertEqual((p["phase"], p["last_error_code"]), (phase, "sync_unavailable"))
            self.restart()
        self.assertTrue(self.saved_card()["cancel_progress"]["warned"])
        self.assertFalse(self.inspect_cards(self.now+1))
        self.assertFalse(list(dispatch_queue.cancel_deadlines(dict(warm_cards={"a": self.saved_card()}), self.now)))
        self.assertIn("撤销准备超时", pool.get_pool_host_view(self.pid, who=self.owner, t=self.now)["warm_cards"][0]["cancel_message"])
        proof = auto.G.guard_report(dict(guard_version=1, vm_launch_op_id="launch",
                                    cancelled_prepares={self.pending["attempt_id"]: 3}), 1)
        self.beat(601, sync_protocol=0, report=dict(cancel_guard=dict(proof["cancel_guard"], launch="other")))
        self.assertEqual(self.saved_card()["state"], "reconcile_hold")
        rec = json.loads(ephemeral._file(self.name).read_text())
        report = dict(rec["pool_lease"], **proof)
        with patch("labmon.fleetgrab.notify_grab_wake") as wake:
            agent.sync(self.name, dict(status={"running": []}, ephemeral_meta=dict(pool_lease=report, drained=False)),
                       instance_id="inst-1", t=self.now+1)
            self.assertTrue(wake.called)
        self.assertEqual(self.saved_card()["state"], "warm_idle")

    def test_680_rounds_other_prepare_then_recover(self):
        job, = self.beat(1)["sync_assignments"]
        root, vm, _, _ = self.reserve_on_vm(job)
        vm.update(prepare="other", prepare_gen=3, prepare_until=680*30)
        auto.G.publish_guard_state(root, vm)
        client, cancel = auto._cancel_client(self, job, root)
        def remote(name, current, *, deadline=None, **control):
            if not control.get("drive_action"):
                return dict(auto.G.read_guard_state(root), prepare_cancel_capability="native")
            report = {}
            accepted = auto.G.update_control(root, dict(current, **control), elapsed, report=report)
            return dict(report, accepted=accepted, **auto.G.prepare_summary(auto.G.read_guard_state(root)))
        client._vm_status = remote
        engine = client.auto_sync
        self.enterContext(patch("labmon.colab_host._host_log"))
        self.enterContext(patch("labmon.colab_auto_sync.CC.session_guard", return_value=nullcontext()))
        mono = self.enterContext(util.freeze_monotonic())
        self.enterContext(patch("labmon.colab_auto_sync.random.uniform", return_value=1.0))
        submit = self.enterContext(patch.object(engine.pool, "submit"))
        sessions = [dict(name=self.name, endpoint=cancel["endpoint"])]
        count = 0
        for tick in range(1, 683):
            elapsed = int(mono.advance(30))
            if tick == 1:
                engine._work(self.name, cancel)
                count += 1
            else:
                submit.reset_mock()
                engine.reconcile([cancel], sessions)
                if submit.called:
                    fn, key, current = submit.call_args.args
                    fn(key, current)
                    count += 1
            if tick >= 680 and engine.receipts():
                break
            self.assertEqual(auto.G.read_guard_state(root)["prepare"], "other")
            errors = engine.cancel_errors()
            self.assertEqual((errors[0]["code"], errors[0]["count"]), ("other_prepare", count))
            self.assertEqual(self.beat(elapsed, cancel_errors=errors)["sync_assignments"], [job])
            self.assertEqual(self.saved_card()["state"], "reconcile_hold")
            if tick % 100 == 0:
                self.restart()
        self.assertLess(count, 180)
        self.assertGreater(count, 160)
        self.assertEqual(self.saved_card()["cancel_progress"]["phase"], "attention")
        self.assertFalse(engine.cancel_errors())
        self.assertEqual(auto.G.read_guard_state(root)["cancelled_prepares"], {"other": 3, job["attempt_id"]: 3})
        self.beat(elapsed, *engine.receipts())
        self.assertEqual(self.saved_card()["state"], "warm_idle")

    def _failure(self, code, *, cap="legacy_generation", ticket=0, count=1, **fields):
        return dict(attempt_id=self.pending["attempt_id"], lease_gen=self.pending["lease_gen"],
                    code=code, capability=cap, compat_ticket=ticket, count=count, delay=30,
                    last_step="guard_compat" if ticket else "guard_reserve", **fields)

    def test_24_rejections_are_visible_without_guessing_legacy(self):
        for dt in range(1, 25):
            error = self._failure("guard_rejected", cap=None, count=dt)
            plan, = self.beat(dt, cancel_errors=[error])["sync_assignments"]
            self.assertNotIn("compat_ticket", plan)
            p = self.saved_card()["cancel_progress"]
            self.assertEqual(p["last_progress_at"], self.origin+1)
            self.assertIn("未接受撤销", auto.sync.cancel_message(p))
        self.assertEqual((p["retry_count"], p["compat_attempts"]), (24, 0))
        self.assertFalse(self.beat(25, prepare_cancel_protocol=0)["sync_assignments"])

    def test_channel_errors_never_authorize_compat(self):
        client, job = self._client()
        engine = client.auto_sync
        for kind, expected in (("timeout", "guard_timeout"), ("auth", "guard_auth_error"),
                               ("transient", "guard_transport_error"), ("stop_missing", "identity_mismatch"),
                               ("stop_identity", "identity_mismatch"), ("stop_endpoint", "identity_mismatch"),
                               ("stop_changed", "generation_changed"), ("stop_guard_version", "guard_protocol_unknown"),
                               ("guard_reply_invalid", "guard_reply_invalid")):
            with patch.object(client, "_vm_status", side_effect=auto.CR.ProbeError("旧版拒收", kind)):
                engine._work(self.name, job)
            error, = engine.cancel_errors()
            self.assertEqual(error["code"], expected)
            self.assertNotEqual(error["capability"], "legacy_generation")
        with patch("labmon.colab_auto_sync.CC.session_guard", side_effect=TimeoutError):
            engine._work(self.name, job)
        self.assertEqual(engine.cancel_errors()[0]["code"], "session_lock_busy")
        self.assertFalse(engine.receipts())

    def _client(self):
        job, = self.beat(1)["sync_assignments"]
        root, _, _, _ = self.reserve_on_vm(job)
        self.enterContext(patch("labmon.colab_host._host_log"))
        self.enterContext(patch("labmon.colab_auto_sync.CC.session_guard", return_value=nullcontext()))
        return auto._cancel_client(self, job, root)

    def test_unknown_and_bare_success_cannot_confirm(self):
        client, job = self._client()
        for cap in ("unknown", "unsupported", "legacy_list", "native", "legacy_generation"):
            prev = dict(prepare_cancel_capability=cap, instance_id=job["instance_id"], vm_launch_op_id="launch", lease_gen=2, guard_state="idle")
            with patch.object(client, "_vm_status", side_effect=[prev, dict(accepted=True)]) as call:
                code = client.auto_sync.step(job)
            if cap in ("native", "legacy_generation"):
                self.assertEqual(code, "cancel_proof_missing")
            else:
                self.assertEqual(call.call_count, 1)
                self.assertNotIn("drive_action", call.call_args.kwargs)
            self.assertFalse(client.auto_sync.receipts())
        self.assertFalse(self.beat(2, dict(self.pending, state="prepare_cancelled"))["sync_ack_indices"])
        self.assertEqual(self.saved_card()["state"], "reconcile_hold")

    def test_release_intent_and_neighbor_forbid_compat(self):
        self.transaction(lambda db, grab, card: card.update(release_after_cancel=True))
        error = self._failure("guard_legacy_blocked")
        plan, = self.beat(1, cancel_errors=[error])["sync_assignments"]
        self.assertNotIn("compat_ticket", plan)
        self.assertEqual(plan["cancel_mode"], "probe_only")
        self.assertTrue(self.saved_card()["release_after_cancel"])
        self.assertIn("手动释卡", auto.sync.cancel_message(self.saved_card()["cancel_progress"]))
        card = dict(self.saved_card(), release_after_cancel=False, append_cancel=self.pending, attempt_id="neighbor",
                    cancel_progress=auto.model.cancel_progress(self.now, {}, 0))
        fields, code = auto.sync._cancel_plan(card, error, self.now)
        self.assertNotIn("compat_ticket", fields)
        self.assertEqual(code, "guard_compat_unsafe")
        self.assertEqual(card["attempt_id"], "neighbor")

    def test_auth_recovery_needs_read_only_observation(self):
        error = self._failure("guard_auth_error", cap=None)
        plan, = self.beat(1, cancel_errors=[error])["sync_assignments"]
        self.assertEqual((plan["cancel_mode"], plan["probe_wait_s"]), ("probe_only", 300))
        self.restart()
        plan, = self.beat(301)["sync_assignments"]
        self.assertEqual(plan["probe_wait_s"], 0)
        root, prev, _, _ = self.reserve_on_vm(plan)
        client, cancel = auto._cancel_client(self, plan, root)
        with patch.object(client, "_vm_status", return_value=dict(prev, prepare_cancel_capability="native")) as probe, \
                patch("labmon.colab_host._host_log"), patch("labmon.colab_auto_sync.CC.session_guard"):
            client.auto_sync._work(self.name, cancel)
        probe.assert_called_once()
        self.assertNotIn("drive_action", probe.call_args.kwargs)
        resumed, = self.beat(331, cancel_errors=client.auto_sync.cancel_errors())["sync_assignments"]
        self.assertEqual(resumed["cancel_mode"], "normal")
        self.assertFalse(client.auto_sync.receipts())

    def test_compat_budget_survives_restarts_and_replayed_reports(self):
        for i in range(3):
            error = self._failure("guard_compat_failed" if i else "guard_legacy_blocked", ticket=i)
            plan, = self.beat(10*i+1, cancel_errors=[error])["sync_assignments"]
            self.assertEqual(plan["compat_ticket"], i+1)
            self.restart()
            self.assertEqual(self.beat(10*i+2, cancel_errors=[error])["sync_assignments"], [plan])
        error = self._failure("guard_compat_failed", ticket=3)
        plan, = self.beat(31, cancel_errors=[error])["sync_assignments"]
        self.assertEqual(plan["cancel_mode"], "probe_only")
        self.restart()
        p = self.saved_card()["cancel_progress"]
        self.assertEqual(p["compat_attempts"], 3)
        self.assertIn("三次上限", auto.sync.cancel_message(p))
        timeout = self._failure("guard_timeout", cap=None)
        self.beat(340, cancel_errors=[timeout])
        again, = self.beat(700)["sync_assignments"]
        self.assertNotIn("compat_ticket", again)
        self.assertEqual(again["cancel_block"], "guard_compat_limit")

    def test_680_rounds_unsupported_probe_only(self):
        client, job = self._client()
        engine = client.auto_sync
        mono = self.enterContext(util.freeze_monotonic())
        probe = self.enterContext(patch.object(client, "_vm_status", return_value=dict(prepare_cancel_capability="unsupported")))
        engine._work(self.name, job)
        submit = self.enterContext(patch.object(engine.pool, "submit"))
        for tick in range(1, 681):
            mono.advance(30)
            plan, = self.beat(30*tick, cancel_errors=engine.cancel_errors())["sync_assignments"]
            self.assertEqual(plan["cancel_mode"], "probe_only")
            submit.reset_mock()
            engine.reconcile([dict(plan, adopted=True, attach_by="name")], [dict(name=self.name, endpoint=job["endpoint"])])
            if submit.called:
                fn, key, current = submit.call_args.args
                fn(key, current)
        self.assertTrue(60 <= probe.call_count <= 69, probe.call_count)
        self.assertFalse(any("drive_action" in call.kwargs for call in probe.call_args_list))
        progress = self.saved_card()["cancel_progress"]
        self.assertEqual(progress["last_progress_at"], self.origin+30)
        self.assertEqual(progress["compat_attempts"], 0)

    def _legacy_kernel(self, root, vm):
        """只替换合成旧脚本的摘要及临时目录，执行实际中继和本机合成脚本。"""
        import fcntl
        import hashlib
        import sys
        script = root / "guard.py"
        script.write_text("from labmon.colab_vm_guard import read_guard_state, _live_guard\n"
                          "def update_control(*args): return False\n")
        pf = self.enterContext((root / "guard.pid").open("w"))
        fcntl.flock(pf, fcntl.LOCK_EX)
        pf.write("42")
        pf.flush()
        vm.update(guard_pid=42, host_id="demo", worker_home=str(root), ckpt_dir=str(root / "ckpt"),
                  result_state="confirmed", prepare="expired", prepare_gen=3, prepare_until=1)
        auto.G.publish_guard_state(root, vm)
        self.enterContext(patch.dict(sys.modules, labmon_agent=resident))
        self.enterContext(patch.object(resident.EphemeralAgent, "_read_status_local", return_value=dict(running=[], waiting=[])))
        self.enterContext(patch.object(resident.EphemeralAgent, "_worker_running", return_value=False))
        digest = hashlib.sha256(script.read_bytes()).hexdigest()
        src = auto.CR.remote_source(("guard_status",))
        src = src.replace("7c82597701898f020396d938ceaf527f1efef9cba209ae13344241b18b0b6346", digest)
        src += "\n_guard_script = lambda iid: " + repr(str(script))
        def run(runner, binary, entry, args, **kwargs):
            with patch.object(auto.CR, "remote_source", return_value=src):
                code = auto.CR.build_remote_py_source(entry, args)
            with auto.redirect_stdout(io.StringIO()) as out:
                exec(code, {})
            return auto.CR.parse_marked_json(out.getvalue())
        return run

    def test_legacy_expiry_lost_compat_reply_and_late_start(self):
        job, = self.beat(1)["sync_assignments"]
        root, vm, late, _ = self.reserve_on_vm(job)
        kernel = self._legacy_kernel(root, vm)
        installed = (root / "guard.py").read_bytes()
        self.enterContext(patch("labmon.colab_host._host_log"))
        self.enterContext(patch("labmon.colab_auto_sync.CC.session_guard", return_value=nullcontext()))
        client, cancel = auto._cancel_client(self, job, root)
        with patch.object(auto.CR, "exec_remote", side_effect=kernel):
            client.auto_sync._work(self.name, cancel)
        error, = client.auto_sync.cancel_errors()
        self.assertEqual(error["code"], "guard_legacy_blocked")
        plan, = self.beat(2, cancel_errors=[error])["sync_assignments"]
        self.assertEqual(plan["compat_ticket"], 1)
        client, cancel = auto._cancel_client(self, plan, root)
        def lose(*args, **kwargs):
            result = kernel(*args, **kwargs)
            if args[3].get("compat_cancel"):
                self.assertTrue(result["accepted"], result)
                raise auto.CR.ProbeError("回包丢失", "timeout")
            return result
        with patch.object(auto.CR, "exec_remote", side_effect=lose), self.assertRaises(auto.CR.ProbeError):
            client.auto_sync.step(cancel)
        self.assertFalse(client.auto_sync.receipts())
        self.restart()
        client, cancel = auto._cancel_client(self, plan, root)
        with patch.object(auto.CR, "exec_remote", side_effect=kernel) as probe:
            self.assertIsNone(client.auto_sync.step(cancel))
        probe.assert_called_once()
        self.assertEqual((root / "guard.py").read_bytes(), installed)
        state = auto.G.read_guard_state(root)
        self.assertEqual(state["cancelled_prepares"], {"expired": 3, job["attempt_id"]: 3})
        self.assertFalse(auto.G.update_control(root, late, 500))
        cls = auto.G.guarded_class(resident.EphemeralAgent, root)
        agent = cls(urls=["https://board.invalid"], project="demo", host_id="demo", token="", agent_token="合成",
                    instance_id=vm["instance_id"], colab_pool=self.pid, lease_id="prev", attempt_id="prev", lease_gen=2,
                    worker_dir=str(root), worker_home=str(root), started_at=1, jobs_file=str(root / "jobs.txt"))
        ack = agent._enqueue_pool_op("pool_lease_start", dict(job, gen=3, sync_mode="auto"))
        self.assertFalse(ack["ok"])
        self.assertEqual(self.beat(10, *client.auto_sync.receipts())["sync_ack_indices"], [0])
        self.assertEqual(self.saved_card()["state"], "warm_idle")
