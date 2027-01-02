"""冷启动撤单通过真实收编、心跳、领取、同步和队列事务验收。"""
import json
from unittest import mock

from labmon import agent as AG, colabpool as CP, ephemeral as EP, lease, store as DB, util
from labmon.colab_pool import views
from tests import fixtures, test_colab_host as host
from tests.sizes import MediumTest


class LaunchCancelTest(MediumTest):
    # 复用供给守护的离线夹具，不继承整套宿主机测试。
    fixture = host.UnnamedSessionsTest
    setUp = fixture.setUp
    runner = fixture.runner
    request = fixture.request
    web_adopt = fixture.web_adopt
    _web_launch = fixture._web_launch
    _poll_launch = fixture._poll_launch
    _launch_card = fixture._launch_card
    _unstarted_launch = fixture._unstarted_launch
    _unstarted_probe = fixture._unstarted_probe
    _early_proof = fixture._early_proof
    _kernel_block = fixture._kernel_block
    _drive_launch_job = fixture._drive_launch_job
    _change_launch = fixture._change_launch
    _late_sync = fixture._late_sync

    def grab(self):
        return CP.get_pool(self.pid)["provider_state"]["grab"]

    def card(self):
        return self.grab()["warm_cards"][self.name]

    def reserve(self, member=False):
        with mock.patch.object(self, "_poll_launch"):
            self._web_launch(member=member)
        return self.card()

    def rows(self, who=None, project="proj-a"):
        return CP.queue_ls(who or self.owner, project, pool_id=self.pid)[0]["rows"]

    def cancel(self, jid, who=None, **kw):
        return CP.queue_rm(who or self.owner, "proj-a", self.pid, "jobs.txt", ["train"],
                           job_id=jid, cancel_reservation=True, t=self.now, **kw)

    def settled(self, card, *, revoked=False):
        grab = self.grab()
        self.assertFalse(DB.launch_reserved(self.card()))
        self.assertFalse(self.card().get("launch_cancel"))
        self.assertFalse(self.card().get("stop_op_id"))
        self.assertFalse(self.card().get("prepared_launch"))
        self.assertNotIn(card["job_id"], DB.launching_job_ids(grab))
        with DB.colab_read_conn() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM colab_attempts").fetchone())
            self.assertEqual(conn.execute("SELECT state FROM colab_leases WHERE lease_id=?",
                                          (card["lease_id"],)).fetchone()[0], "released")
            self.assertFalse(conn.execute("SELECT 1 FROM colab_public_refs WHERE active=1 AND job_id=?", (card["job_id"],)).fetchone())
            row = conn.execute("SELECT status FROM colab_jobs WHERE job_id=?", (card["job_id"],)).fetchone()
            self.assertEqual(tuple(row) if row else None, ("killed",) if revoked else None)
        self.assertFalse(AG.provider_poll(self.pid, t=self.now, timeout=0)["commands"])

    def test_plain_and_batch_remove(self):
        host._enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "train | echo ok", self.owner)
        self.assertEqual(self.rows()[0]["reservation_state"], "queued")
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["b|echo b"])
        out = CP.queue_rm(self.owner, "proj-a", self.pid, "jobs.txt", ["train", "b"])
        self.assertEqual(out["removed"], ["train", "b"])
        self.assertNotIn("result", out)

    def test_unclaimed_and_rebuilt(self):
        card = self.reserve()
        jid = card["job_id"]
        self.assertEqual(self.rows()[0]["reservation_state"], "reserved")
        with self.assertRaisesRegex(CP.ColabPoolError, "--cancel-reservation"):
            CP.queue_rm(self.owner, "proj-a", self.pid, "jobs.txt", ["train"])
        with self.assertRaisesRegex(CP.ColabPoolError, "--cancel-reservation"):
            CP.queue_kill(self.owner, "proj-a", self.pid, "train", jobs="jobs.txt")
        for _ in range(2):
            self.assertEqual(self.cancel(jid)["result"], "removed")
        self.settled(card)
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["train|echo new"])
        with self.assertRaisesRegex(CP.ColabPoolError, "已变化"):
            self.cancel(jid)
        self.assertNotEqual(self.rows()[0]["job_id"], jid)

    def test_preparing_before_first_assignment(self):
        from labmon.colab_pool import sync
        original = sync.exchange

        def before_delivery(conn, pid, grab, *args, **kw):
            for name, card in grab["warm_cards"].items():
                if card.get("drive_stage") == "preparing":
                    self.name = name
                    raise InterruptedError
            return original(conn, pid, grab, *args, **kw)

        with mock.patch.object(sync, "exchange", side_effect=before_delivery):
            with self.assertRaises(InterruptedError):
                self._drive_launch_job("web")
        card = self.card()
        self.assertFalse(card["prepare_dispatched"])
        self.assertEqual(self.cancel(card["job_id"])["result"], "removed")
        self.settled(card)

    def test_drive_preparing(self):
        job = self._drive_launch_job("web")
        self.name = job["session_name"]
        card = self.card()
        self.assertEqual(card["drive_stage"], "preparing")
        self.assertTrue(card["prepare_dispatched"])
        self.assertEqual(self.cancel(card["job_id"])["result"], "cancel_pending")
        self.daemon.send_heartbeat()
        sync = self.daemon.auto_sync
        self.assertFalse(sync.current)
        self.assertEqual(self.cancel(card["job_id"])["result"], "cancel_pending")
        # 夹具拦截了线程池提交，显式走准备线程的收尾分支。
        key, = sync.active
        sync._record_retry(key, job, False, "done")
        self.daemon.send_heartbeat()
        CP.colab_grab_tick(self.pid, t=self.now)
        self.settled(card)

    def test_kernel_budget_not_sent(self):
        cmd = self._web_launch()
        with mock.patch.object(host.CR, "exec_remote", side_effect=self._kernel_block(self.now + 60)):
            ack = self.daemon.handle_command(cmd)
        self.assertEqual(ack["exec_state"], "not_sent")
        self.daemon.send_heartbeat()
        self.assertEqual(self.cancel(cmd["payload"]["job_id"])["result"], "removed")
        self.settled(cmd["payload"])

    def test_delivery_only_probes_then_sync(self):
        cmd = self._web_launch()
        pl = cmd["payload"]
        jid = pl["job_id"]
        self.assertEqual(self.rows()[0]["reservation_state"], "launching")
        for _ in range(2):
            self.assertEqual(self.cancel(jid)["result"], "cancel_pending")
        grab = self.grab()
        self.assertEqual(DB.launching_job_ids(grab), {jid})
        self.assertEqual(CP._launching_queue_counts(grab), {self.card()["pending_job"]["queue_id"]: 1})
        with DB.colab_read_conn() as conn:
            self.assertEqual(CP._occupied_pool_slots_in_conn(conn, self.pid, grab, self.now), 1)
            self.assertEqual(conn.execute("SELECT state FROM colab_leases").fetchone()[0], "active")
        with mock.patch.object(EP, "register_agent", side_effect=AssertionError("禁止再次注册")):
            probe = CP.materialize_provider_command(self.pid, cmd, t=self.now)
        self.assertTrue(probe["payload"]["probe_only"])
        self.assertNotIn("agent_token", probe["payload"])
        self.assertNotIn("project", probe["payload"])
        self.assertTrue(CP.on_ephemeral_agent_synced(self._late_sync(pl), t=self.now+2)["committed"]["launched"])
        self.assertEqual(self.cancel(jid)["result"], "running_confirmed")
        self.assertEqual(self.rows()[0]["reservation_state"], "running_confirmed")
        self.assertEqual(self._launch_card()["reservation_state"], "running_confirmed")
        self.assertEqual(self.card()["state"], "busy")
        self.assertNotIn("launch_cancel", self.card())
        self.assertFalse(EP.load_json(EP._file(pl["host_id"]), {}).get("want_stop"))

    def test_proof_after_cancel_and_replay(self):
        cmd = self._unstarted_launch(self._web_launch(previous=True))
        pl = cmd["payload"]
        self.assertEqual(self.cancel(pl["job_id"])["result"], "cancel_pending")
        ack = self._unstarted_probe(cmd)
        self.assertIn("unstarted", ack)
        self.assertEqual(self.card()["instance_id"], pl["prev_instance_id"])
        CP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)
        self.settled(pl)
        with self.assertRaises(EP.EphemeralError):
            self._late_sync(pl)

    def test_proof_before_cancel(self):
        cmd = self._web_launch()
        self._early_proof(cmd)
        self.assertIn("launch_probe_pending", self.card())
        self.assertEqual(self.cancel(cmd["payload"]["job_id"])["result"], "removed")
        self.settled(cmd["payload"])

    def test_registration_race(self):
        card = self.reserve()
        original = EP.register_agent

        def register(*args, **kw):
            result = original(*args, **kw)
            self.assertEqual(self.cancel(card["job_id"])["result"], "removed")
            return result

        with mock.patch.object(EP, "register_agent", side_effect=register) as register_mock:
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
            register_mock.assert_called_once()
        self.assertTrue(EP.load_json(EP._file(card["host_id"]), {})["closing"])
        self.settled(card)

    def test_move_and_dependents(self):
        card = self.reserve()
        args = self.owner, "proj-a", self.pid, "jobs.txt"
        CP.queue_add(*args, ["b|echo b # after=train"])
        for names, options in [(["train", "b"], {}), (["train"], dict(cascade_after=True)),
                               (["train"], dict(cancel_reservation=True, force=True, job_id=card["job_id"]))]:
            with self.assertRaises(CP.ColabPoolError):
                CP.queue_rm(*args, names, **options)
        with self.assertRaisesRegex(CP.ColabPoolError, "after="):
            self.cancel(card["job_id"])
        with self.assertRaisesRegex(CP.ColabPoolError, "移动"):
            CP.queue_move(*args, self.pid, "jobs.txt", ["train"], before="b")
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.rows()[0]["actions"]["cancel_reservation"]["reason_code"], "has_dependents")

    def test_revoked_before_delivery(self):
        card = self.reserve(member=True)
        CP.remove_member(self.pid, "bob", who=self.owner, t=self.now)
        self.settled(card, revoked=True)

    def test_leave_awaits_proof(self):
        cmd = self._unstarted_launch(self._web_launch(member=True))
        with util.freeze_clock(self.now):
            CP.leave_pool(self.pid, who=host._ident("bob"))
        self.assertEqual(self.card()["launch_cancel"]["source"], "leave")
        self._unstarted_probe(cmd)
        self.settled(cmd["payload"], revoked=True)

    def test_revoked_after_proof(self):
        cmd = self._web_launch(member=True)
        self._early_proof(cmd)
        CP.remove_member(self.pid, "bob", who=self.owner, t=self.now)
        self.settled(cmd["payload"], revoked=True)

    def test_views_and_access(self):
        cmd = self._unstarted_launch(self._web_launch())
        fixtures.join_colab_pool(self.pid, "bob", who=self.owner, t=self.now)
        jid = cmd["payload"]["job_id"]
        with self.assertRaises(CP.ColabPoolError) as error:
            self.cancel(jid, host._ident("bob"))
        self.assertEqual(error.exception.code, 403)
        with util.freeze_clock(self.now):
            for state in ("reconcile_hold", "cancel_pending"):
                pool = views.overview_pools_for_user(self.owner, snap={"generated": self.now, "hosts": []})[0]
                for row in (self.rows()[0], self._launch_card(), pool["waiting"][0], pool["warm_cards"][0],
                            views.pool_queue(self.pid, self.owner, 0, 10)["items"][0]):
                    self.assertEqual(row["reservation_state"], state)
                    self.assertEqual(row["actions"]["cancel_reservation"]["allowed"], state == "reconcile_hold")
                    self.assertNotIn("launch_cancel", json.dumps(row))
                self.assertFalse(self.rows()[0]["actions"]["move"]["allowed"])
                self.assertFalse(self.rows()[0]["actions"]["remove"]["allowed"])
                self.cancel(jid)
        self.assertNotIn("actions", self.card())
        self.assertFalse({"line", "cmd"}.intersection(self._launch_card()["pending_job"]))
        self.assertNotIn("launch_cancel", json.dumps(CP.get_pool(self.pid, for_viewer=self.owner)))

    def test_bare_lost_never_reexecutes(self):
        cmd = self._web_launch()
        pl = cmd["payload"]
        self.assertEqual(self.cancel(pl["job_id"])["result"], "cancel_pending")
        ack = dict(op_id=cmd["op_id"], op="launch_worker", ok=False, error_kind="lost", retryable=True,
                   reconciled=True, launch_retry=0, launch_probe_seq=1, pool_id=self.pid,
                   **{k: pl[k] for k in ("host_id", "instance_id", "endpoint", "session_name")})
        CP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)
        self.assertTrue(DB.launch_reserved(self.card()))
        self.assertEqual(self.rows()[0]["raw_status"], "queued")
        probe = CP.materialize_provider_command(self.pid, cmd, t=self.now)
        self.assertTrue(probe["payload"]["probe_only"])
        with mock.patch.object(self.daemon, "_exec_launch_worker", side_effect=AssertionError("只允许复核")):
            self.daemon.handle_command(probe)
        self.assertTrue(DB.launch_reserved(self.card()))

    def test_conflict_result_and_unverified_block_proof(self):
        cmd = self._unstarted_launch(self._web_launch())
        proof = self._unstarted_probe(cmd, deliver=False)
        for change in (dict(launch_unverified=True), dict(identity_conflict=True), dict(result_state="pending"),
                       dict(launch_unverified=False, identity_conflict=False, result_state="failed")):
            with self.subTest(change=change):
                self._change_launch(lambda conn, g, c: c.update({"launch_unverified": False, "identity_conflict": False,
                                                               "result_state": "unknown", **change}))
                self.assertEqual(self.cancel(cmd["payload"]["job_id"])["result"], "review_required")
                CP.handle_provider_ack(self.pid, proof, provider_id="p1", t=self.now)
                self.assertTrue(DB.launch_reserved(self.card()))
                self.assertFalse(self.card().get("stop_op_id"))
                self.assertEqual(self.rows()[0]["reservation_state"], "cancel_pending")

    def test_claim_cleared_is_not_undelivered(self):
        cmd = self._web_launch()
        self._change_launch(lambda conn, g, c: c.update(launch_claimed=None, launch_retry=1))
        self.assertTrue(AG.provider_op_was_delivered(self.pid, cmd["op_id"]))
        self.assertEqual(self.cancel(cmd["payload"]["job_id"])["result"], "cancel_pending")
        self.assertTrue(DB.launch_reserved(self.card()))
        self.assertIsNone(CP.materialize_provider_command(self.pid, cmd, t=self.now))

    def test_offline_and_owner_change(self):
        cmd = self._web_launch()
        self.now += 400
        jid = cmd["payload"]["job_id"]
        self.assertEqual(self.cancel(jid)["reason_code"], "provider_offline")
        with mock.patch.object(lease, "ident", return_value="other-node"):
            self.assertTrue(CP.is_pool_lease_frozen(self.pid, t=self.now))
            self.assertEqual(self.cancel(jid)["reason_code"], "lease_frozen")
            self.assertIsNone(CP.materialize_provider_command(self.pid, cmd, t=self.now))
        self.assertTrue(DB.launch_reserved(self.card()))
        self.assertEqual(self.rows()[0]["raw_status"], "queued")

    def test_confirmed_missing_consumes_cancel(self):
        cmd = self._web_launch()
        self.cancel(cmd["payload"]["job_id"])
        self.live = [("outside", "other")]
        self.daemon.send_heartbeat()
        self.assertTrue(DB.launch_reserved(self.card()))
        self.daemon.send_heartbeat()
        self.assertNotIn(self.name, self.grab()["warm_cards"])
        self.assertEqual(self.rows(), [])
        with DB.colab_read_conn() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM colab_attempts").fetchone())
            self.assertEqual(conn.execute("SELECT state FROM colab_leases").fetchone()[0], "released")
        self.assertFalse(CP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]["dispatched"])

    def test_rollback_preserves_channel_and_lease(self):
        cmd = self._web_launch()
        self._early_proof(cmd)
        with mock.patch("labmon.colab_pool.queue._save_grab_in_tx", side_effect=RuntimeError("回滚")):
            with self.assertRaisesRegex(RuntimeError, "回滚"):
                self.cancel(cmd["payload"]["job_id"])
        self.assertFalse(self.card().get("launch_cancel"))
        self.assertTrue(DB.launch_reserved(self.card()))
        self.assertFalse(EP.load_json(EP._file(self.card()["host_id"]), {})["closing"])
        self.assertEqual(self.rows()[0]["raw_status"], "queued")
        with DB.colab_read_conn() as conn:
            self.assertEqual(conn.execute("SELECT state FROM colab_leases").fetchone()[0], "active")

    def test_late_grab_is_handed_off(self):
        CP.update_pool_config(self.pid, {"max_concurrent": 2}, who=self.owner, t=self.now)
        host._enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "train | echo ok", self.owner, t=self.now)
        CP.queue_par(self.owner, "proj-a", self.pid, "jobs.txt", 2, t=self.now)
        new, = CP.colab_grab_tick(self.pid, t=self.now)["pools"][self.pid]["dispatched"]
        AG.provider_poll(self.pid, timeout=0, t=self.now+1)
        self.now += 10
        self.live = [("manual-l4", "manual-endpoint")]
        self.daemon.reconciled = True
        self.daemon.send_heartbeat()
        CP.adopt_manual_session(self.pid, "manual-l4", who=self.owner, t=self.now)
        self.name = "manual-l4"
        jid = self.card()["job_id"]
        self.assertEqual(self.cancel(jid)["result"], "removed")
        task = next(t for t in self.grab()["tasks"] if t["job_id"] == jid)
        self.assertTrue(task["attempt"]["cancel_requested"])
        self.assertIn(task["status"], ("submitting", "running"))
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["second | echo next"], t=self.now+1)
        late = dict(ok=True, session_name=new["session_name"], endpoint="late", accel="A100", high_mem=True)
        result = CP.handle_grab_new_result(self.pid, new["op_id"], late, t=self.now+2)
        self.assertEqual(result["action"], "reassigned")
        self.assertNotEqual(result["job_id"], jid)
        self.assertEqual([r["name"] for r in self.rows()], ["second"])

    def test_http_requires_identity_and_permission(self):
        from labmon import state
        self.enterContext(util.freeze_clock(self.now))
        card = self.reserve()
        state.save_json(state.overview_snapshot_path(), dict(generated=self.now, projects=[], hosts=[], occ={}))
        token = fixtures.make_token("alice", "user", ("read", "project"))
        other = fixtures.make_token("bob", "user", ("read", "project"))
        body = dict(host=self.pid, project="proj-a", jobs="jobs.txt", names=["train"], cancel_reservation=True)
        for extra, expected in (({}, 400), (dict(job_id=True), 400), (dict(job_id=card["job_id"]+1), 409),
                                (dict(cancel_reservation="true"), 400), (dict(job_id=card["job_id"], force=True), 400)):
            code, _, _ = fixtures.memory_request("/api/queue/rm", token, body={**body, **extra})
            self.assertEqual(code, expected)
        body.update(job_id=card["job_id"])
        self.assertEqual(fixtures.memory_request("/api/queue/rm", other, body=body)[0], 403)
        code, _, raw = fixtures.memory_request("/api/queue/rm", token, body=body)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["result"], "removed")

    def test_cli_binds_listing_and_reports_pending(self):
        from labmon import __main__ as cli
        from io import StringIO
        card = self.reserve()
        listing = dict(queues=CP.queue_ls(self.owner, "proj-a", pool_id=self.pid))
        args = ["rm", self.pid, "jobs.txt", "--project", "proj-a", "--job", "train", "--cancel-reservation"]
        with mock.patch.object(cli, "_call", side_effect=[listing, dict(result="cancel_pending", out="撤单核验中")]) as call:
            with mock.patch("sys.stdout", new_callable=StringIO) as output:
                self.assertEqual(cli.cmd_queue(args), 0)
                self.assertIn("撤单核验中", output.getvalue())
            method, path, data = call.call_args.args
            self.assertEqual((method, path), ("POST", "/api/queue/rm"))
            self.assertIs(data["cancel_reservation"], True)
            self.assertEqual(data["job_id"], card["job_id"])

    def test_registration_after_remove(self):
        card = self.reserve()
        original = EP.register_agent

        def register(*args, **kw):
            self.assertEqual(self.cancel(card["job_id"])["result"], "removed")
            return original(*args, **kw)

        with mock.patch.object(EP, "register_agent", side_effect=register) as reg:
            self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
            reg.assert_called_once()
        self.assertTrue(EP.load_json(EP._file(card["host_id"]), {})["closing"])
        self.settled(card)

    def test_revoked_true_sync(self):
        pl = self._web_launch(member=True)["payload"]
        CP.remove_member(self.pid, "bob", who=self.owner, t=self.now)
        self.assertEqual(self.card()["launch_cancel"]["source"], "revoked")
        rec = EP.sync_agent_state(pl["host_id"], status={"running": [{"name": "train", "project": "proj-b"}]},
                                  instance_id=pl["instance_id"], t=self.now+2, defer_pool_sync=True)["_pool_sync_rec"]
        self.assertTrue(CP.on_ephemeral_agent_synced(rec, t=self.now+2)["committed"]["launched"])
        self.assertNotIn("launch_cancel", self.card())
        self.assertEqual(self.card()["state"], "busy")
        self.assertFalse(EP.load_json(EP._file(pl["host_id"]), {}).get("want_stop"))

    def test_sync_before_cancel(self):
        pl = self._web_launch()["payload"]
        self._late_sync(pl)
        self.assertEqual(self.cancel(pl["job_id"])["result"], "running_confirmed")
        self.assertEqual(self.rows()[0]["attempt_id"], pl["attempt_id"])
        self.assertFalse(self.card().get("stop_op_id"))

    def test_new_dependency_during_probe(self):
        cmd = self._unstarted_launch(self._web_launch())
        self.cancel(cmd["payload"]["job_id"])
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["child|echo child # after=train"])
        self._unstarted_probe(cmd)
        self.assertEqual(len(self.rows()), 2)
        self.assertTrue(DB.launch_reserved(self.card()))
        CP.queue_rm(self.owner, "proj-a", self.pid, "jobs.txt", ["child"])
        CP.colab_grab_tick(self.pid, t=self.now)
        self.settled(cmd["payload"])

    def test_release_refs_in_transaction(self):
        card = self.reserve()
        with DB.colab_write_tx("合成公共资源引用") as conn:
            conn.execute("INSERT INTO colab_public_refs VALUES(?,?,?,?,?,?,?,?,1)",
                         (self.pid, "shared", "input", card["job_id"], card["attempt_id"], card["lease_id"],
                          card["lease_gen"], self.now))
        self.assertEqual(self.cancel(card["job_id"])["result"], "removed")
        self.settled(card)

    def test_fresh_grab_awaits_idle(self):
        with mock.patch.object(self, "_poll_launch"):
            self.fixture._cold_launch(self)
        card = self.card()
        self.assertTrue(card["pending_job"]["fresh"])
        self.assertEqual(self.cancel(card["job_id"])["result"], "cancel_pending")
        self.assertFalse(AG.provider_poll(self.pid, t=self.now, timeout=0)["commands"])
        self.daemon.send_heartbeat()
        CP.colab_grab_tick(self.pid, t=self.now)
        self.settled(card)

    def test_unsent_upload_clears_retry_and_channel(self):
        cmd = self._web_launch()
        with mock.patch.object(host.CR, "exec_remote", side_effect=host.CR.ProbeError("上传", before_exec=True)):
            ack = self.daemon.handle_command(cmd)
        self.assertEqual((ack["probe_stage"], ack["exec_state"]), ("upload_env", "not_sent"))
        self.assertEqual(self.card()["launch_retry"], 1)
        self.assertFalse(self.card().get("launch_claimed"))
        self.daemon.send_heartbeat()
        self.assertEqual(self.cancel(cmd["payload"]["job_id"])["result"], "removed")
        self.now += 10
        self.settled(cmd["payload"])

    def test_lease_generation_changes_during_probe(self):
        cmd = self._unstarted_launch(self._web_launch())
        jid = cmd["payload"]["job_id"]
        self.cancel(jid)
        self._change_launch(lambda conn, g, c: c.update(lease_gen=c["lease_gen"]+1))
        self.assertEqual(self.cancel(jid)["result"], "review_required")
        with self.assertRaises(CP.DispatchFrozen):
            CP.materialize_provider_command(self.pid, cmd, t=self.now, defer_frozen=True)
        self._unstarted_probe(cmd)
        self.assertTrue(DB.launch_reserved(self.card()))
        self.assertEqual(self.rows()[0]["raw_status"], "queued")
        self.assertFalse(self.card().get("stop_op_id"))

    def test_cli_uses_real_queue_api(self):
        from labmon import __main__ as cli, state
        from io import StringIO
        self.enterContext(util.freeze_clock(self.now))
        card = self.reserve()
        state.save_json(state.overview_snapshot_path(), dict(generated=self.now, projects=[], hosts=[], occ={}))
        token = fixtures.make_token("alice", "user", ("read", "project"))

        def request(method, path, body=None):
            # 内存路由与客户端同进程，隔开看板审计输出。
            with mock.patch("sys.stdout", new_callable=StringIO):
                code, _, raw = fixtures.memory_request(path, token, body=body)
            self.assertEqual(code, 200)
            return json.loads(raw)

        args = ["rm", self.pid, "jobs.txt", "--project", "proj-a", "--job", "train", "--cancel-reservation"]
        with mock.patch.object(cli, "_call", side_effect=request), mock.patch("sys.stdout", new_callable=StringIO) as output:
            self.assertEqual(cli.cmd_queue(args), 0)
            self.assertEqual(output.getvalue(), "[labmon] 已取消预约并移除任务\n")
        self.settled(card)
