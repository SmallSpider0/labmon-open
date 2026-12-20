"""自动抢卡迁移的源作业锁与强停授权。"""
import urllib.error
from unittest import mock

from labmon import fleet as F, fleetboot as FB, platform as P
from labmon import fleetgrab as FG, fleetops as FO
from labmon.state import save_json

from tests.fixtures import isolated
from tests.sizes import MediumTest

T0 = 1000000


class GrabSourceTest(MediumTest):
    def setUp(self):
        isolated(self, lan="off")
        self.cfg = {}
        self.now = T0
        self.sid = "host-a"
        self.src = dict(id=self.sid, job="source", pool="pool-a", holder="member-a", port=12345)
        self.enterContext(mock.patch.object(FO.FB, "slots", return_value=[self.src]))

    def _create(self, force=True):
        FO._record_running(self.src, {"id": "job-old"}, {}, "续租", T0)
        target = dict(tier=1, specs=[], pool="pool-b", pool_id="target", spec="", template_ok=True, template_source="clone", template_error=None)
        self.enterContext(mock.patch.object(FG, "_evaluate_targets", return_value=[target]))
        task, _ = FG.create_task(self.cfg, dict(mode="migrate", sid=self.sid, target_pool="pool-b", force_ack=force),
                                 account="admin-a", t=T0)
        self.tid = task["id"]

    def _run(self, state="job"):
        self.now += 60
        ev = FO.JobEvidence("active", "job-new", {"id": "job-new"}, identity_ok=True)
        with (mock.patch.object(FO, "platform_conf"), mock.patch.object(FO, "login"),
              mock.patch.object(FO.P, "job_inventory"), mock.patch.object(FO, "_job_evidence", return_value=ev),
              mock.patch.object(FO, "_grab_prepare_plan", side_effect=FO._GrabPoolGone("继续等卡")),
              mock.patch.object(FO, "_Run"), mock.patch.object(FO, "_grab_notify") as notices):
            FO.run_grab(self.cfg, None, self.tid, probe=lambda *a: (state, "train.py"), t=self.now)
            self.notices = notices
        return FG.load_state()["tasks"][0]

    def test_renew_keeps_authorized_migration(self):
        self._create()
        FO._record_running(self.src, {"id": "job-new"}, {}, "续租", T0, old_jid="job-old")
        self.assertEqual(FG.load_state()["tasks"][0]["source_job_id"], "job-new")
        self.assertEqual(self._run()["last_note"], "继续等卡")

    def test_external_change_waits_for_idle(self):
        self._create(False)
        task = self._run()
        self.assertEqual((task["status"], task["source_job_id"]), ("waiting", "job-new"))
        self.assertIn("等待空闲", task["last_note"])
        FO._record_running(self.src, {"id": "job-next"}, {}, "自动拉起", T0 + 90, old_jid="job-new")
        self.assertEqual(FG.load_state()["tasks"][0]["source_job_id"], "job-next")

    def test_external_change_revokes_force_and_waits_if_busy(self):
        self._create()
        task = self._run()
        self.assertEqual((task["status"], task["source_job_id"]), ("waiting", "job-new"))
        self.assertEqual((task["force_ack"], task["force_ack_by"], task["force_ack_at"]), (False, None, None))
        self.assertIn("等待空闲", task["last_note"])
        self.assertIn("强停授权已撤销", self.notices.call_args_list[0].args[1])

    def test_external_change_idle_continues_same_attempt(self):
        self._create()
        task = self._run("idle")
        self.assertEqual((task["source_job_id"], task["force_ack"], task["last_note"]), ("job-new", False, "继续等卡"))
        self.notices.assert_called_once()
        self._run("idle")
        self.notices.assert_not_called()

    def test_unbound_force_cannot_interrupt_job(self):
        self._create()
        FG.update_task(self.tid, lambda x: x.update(source_job_id=None))
        task = self._run()
        self.assertEqual((task["source_job_id"], task["force_ack"]), ("job-new", False))
        self.assertIn("等待空闲", task["last_note"])

    def test_paused_renew_keeps_force_on_resume(self):
        self._create()
        paused = FG.pause_task(self.tid, t=T0 + 1)
        FO._record_running(self.src, {"id": "job-new"}, {}, "续租", T0 + 2, old_jid="job-old")
        task = FG.resume_task(self.cfg, self.tid, rev=paused["rev"], t=T0 + 3)
        self.assertEqual((task["source_job_id"], task["force_ack"]), ("job-new", True))
        self.assertEqual(self._run()["last_note"], "继续等卡")

    def test_reused_slot_pauses_and_cannot_resume(self):
        self._create()
        self.src["holder"] = "member-b"
        FO._record_running(self.src, {"id": "job-new"}, {}, "续租", T0 + 1, old_jid="job-old")
        task = FG.load_state()["tasks"][0]
        self.assertEqual((task["status"], task["source_job_id"]), ("paused", "job-old"))
        with self.assertRaises(FG.GrabError):
            FG.resume_task(self.cfg, self.tid, rev=task["rev"], t=T0 + 2)

    def test_reused_slot_blocks_preflight_and_retirement(self):
        self._create()
        task = FG.load_state()["tasks"][0]
        cli = mock.Mock()
        cli.roles.return_value = [{"status": 1}]
        for key, val in dict(id="other", holder="other", job="other", port=12346, pool="other", mine=True).items():
            other = dict(self.src, **{key: val})
            with self.subTest(key=key), mock.patch.object(FB, "slots", return_value=[other]):
                with self.assertRaises(FO._GrabPauseTask):
                    FO._grab_check_source_and_old_job(mock.Mock(), cli, self.cfg, task, other,
                                                      probe=mock.Mock(), probe_mine=mock.Mock(), now=T0)
                with self.assertRaises(FO._GrabCleanupFailed):
                    FO._grab_verify_before_retire(mock.Mock(), cli, self.cfg, task, self.src, "dest",
                                                 probe=mock.Mock(), probe_mine=mock.Mock())
        cli.stop.assert_not_called()

    def test_authorize_after_following_external_job(self):
        self._create(False)
        waiting = self._run()
        FG.edit_task(self.cfg, dict(id=self.tid, rev=waiting["rev"], force_ack=True), account="admin-b", t=T0 + 61)
        self.assertEqual(self._run()["last_note"], "继续等卡")

    def test_refresh_skips_attempt_and_terminal_task(self):
        self._create()
        FG.mark_running(self.tid, now=T0)
        for status in ("running", "waiting", "done"):
            FG.update_task(self.tid, lambda x: x.update(status=status))
            FG.refresh_source_job_id(self.src, "job-new", old_jid="job-old")
            self.assertEqual(FG.load_state()["tasks"][0]["source_job_id"], "job-old")

    def test_claimed_job_blocks_refresh_and_preflight(self):
        self._create(False)
        FG.edit_state(lambda st: st["tasks"].append(dict(id="task-other", status="running", source_job_id="job-new")))
        FG.refresh_source_job_id(self.src, "job-new", old_jid="job-old")
        self.assertEqual(FG.load_state()["tasks"][0]["source_job_id"], "job-old")
        task = self._run()
        self.assertEqual((task["source_job_id"], task["status"]), ("job-old", "waiting"))
        self.assertIn("占用", task["last_note"])

    def test_seed_people_before_create_and_edit_lock(self):
        self._create(False)
        F.edit_state("boot.json", lambda d: d[self.sid].update(clone={"cloneTaskRoleVOList": [{"imageName": "demo"}]}))
        original = FB.people

        def checked(cfg):
            self.assertFalse(F._EDIT_LOCK.locked())
            return original(cfg)

        with mock.patch.object(FB, "people", side_effect=checked):
            task, _ = FG.create_task(self.cfg, dict(mode="open", holder=self.src["holder"], target_pool="pool-b"), t=T0)
            self.assertEqual(F.registered_people()[self.src["holder"]]["src"], "job")
            save_json(F.state_file("people.json"), {})
            FG.edit_task(self.cfg, dict(id=task["id"], rev=task["rev"], priority=2), t=T0 + 1)
            self.assertEqual(F.registered_people()[self.src["holder"]]["src"], "job")

    def test_down_and_unconfirmed_samples_never_imply_idle(self):
        self._create(False)
        for state in ("down", "unknown", None, "unverified"):
            with self.subTest(state=state):
                self.assertIsNotNone(FO._risk(self.src, state, "", kind="grab"))
                self.assertNotEqual(self._run(state)["last_note"], "继续等卡")
        for state in ("idle", "keepalive"):
            self.assertEqual(self._run(state)["last_note"], "继续等卡")

    def test_busy_yields_next_poll_without_error_or_grace(self):
        self._create(False)
        save_json(F.state_file("op.json"), dict(kind="grab", ids=[self.sid], ended=T0 + 60))
        save_json(F.state_file("op_grace.json"), {self.sid: {"until": T0 + 300}})
        task = self._run()
        self.assertEqual(task["err_count"], 0)
        self.assertIsNone(FO.host_op_grace(self.sid, now=self.now + 1))
        self.assertTrue(FO.op()["servers"][self.sid]["no_handoff"])
        other = dict(task, id="second", sid="other", priority=99)
        other.pop("source_retry_at", None)
        FG.edit_state(lambda d: d["tasks"].append(other))
        self.assertEqual([x["id"] for x in FO._grab_ready_cands(self.now + 15)[1]], ["second"])
        self._poll_setup()
        FO.auto_grab_tick(self.cfg, t=self.now + 60, client=self.cli, start_fn=self.start, pace=0)
        self.start.assert_called_once()
        self.assertEqual(self.start.call_args.kwargs["task_id"], "second")

    def test_no_capacity_and_pause_have_no_handoff(self):
        self._create(False)
        for changed in (False, True):
            save_json(F.state_file("op.json"), dict(kind="grab", ids=[self.sid], ended=self.now + 60))
            if changed:
                self.src["port"] += 1
            task = self._run("idle")
            self.assertEqual(task["status"], "paused" if changed else "waiting")
            self.assertIsNone(FO.host_op_grace(self.sid, now=self.now + 1))

    def test_quota_excludes_counted_reservation_only(self):
        self._create(False)
        cfg = dict(servers=[dict(self.src, gpus=2)], public_max=3)
        FG.update_task(self.tid, lambda x: x.update(status="needs_reconcile", gpus=2, attempt={"new_job_id": "job-old"}))
        q = FB.quota_usage(cfg)
        self.assertEqual(set(q["active_job_ids"]), {"job-old"})
        chk = FG.quota_preview_for_pool(cfg, "pool-b", mode="open", sid=None, source_pool=None, gpus=1, state=FG.load_state())
        self.assertEqual((chk["reserved"], chk["after"], chk["ok"]), (0, 3, True))
        q = FB.quota_usage(cfg, servers=[dict(self.src, platform_stopped=True)], mine_rows=[], boots=FO.boot())
        self.assertFalse(q["active_job_ids"])
        save_json(F.state_file("people.json"), {self.src["holder"]: {"image": "demo", "src": "manual"}})
        body = dict(mode="open", holder=self.src["holder"], target_pool="pool-b")
        preview = FG.preview_task(cfg, body, t=T0)
        self.assertEqual(preview["target_checks"][0]["quota"]["after"], 3)
        FG.create_task(cfg, body, t=T0)
        self._poll_setup()
        FO.auto_grab_tick(cfg, t=T0 + 60, client=self.cli, start_fn=self.start, pace=0)
        self.start.assert_called_once()

    def test_truncated_quota_counts_verified_source_once(self):
        self._create(False)
        inv = P.JobInventory([dict(id="job-new", taskName="source", poolName="pool-a", runningCount=1, gpuTotal=1)], False, 1)
        repl = dict(old_jid="job-new", old_pool="pool-a", old_gpus=1, sid=self.sid)
        with mock.patch.object(FO, "_slot_local_online", return_value=True):
            n, _, _ = FO._enforce_pool_quota(mock.Mock(), {"public_max": 1}, "pool-b", 1, jobs=inv, replacement=repl)
            self.assertEqual(n, 1)

    def test_grab_only_session_loss_and_first_backoff_warn(self):
        self._create(False)
        sess = dict(state="none", relogin_state="disabled")
        with mock.patch.object(FO, "session", return_value=sess), mock.patch.object(FO, "_active_slots", return_value=([], {}, {})):
            self.assertIn("自动抢卡", FO.session_notices({"auto_renew": False}, t=T0)[0])
            sess.update(relogin_state="backoff", backoff={"attempts": 1})
            self.assertTrue(FO.session_notices({"auto_renew": False}, t=T0 + 1))
            FG.pause_task(self.tid)
            self.assertFalse(FO.session_notices({"auto_renew": False}, t=T0 + 50000))

    def test_http_auth_and_throttle(self):
        for code, error in ((401, P.AuthError), (429, P.TransientError), (503, P.TransientError)):
            for raw in (True, False):
                cli = P.Client("https://example.invalid")
                exc = urllib.error.HTTPError(cli.base, code, "测试", {"Retry-After": "7200"}, None)
                with self.subTest(code=code, raw=raw), mock.patch.object(cli.http, "open", side_effect=exc):
                    with self.assertRaises(error) as caught:
                        cli._get(cli.base) if raw else cli.call("GET", "/demo")
                    if code == 429:
                        self.assertTrue(FO._classify_relogin_error(caught.exception)[0])
                        self.assertEqual(caught.exception.retry_after, 7200)

    def _poll_setup(self):
        self.cfg.update(servers=[self.src])
        self.cli, self.start = mock.Mock(), mock.Mock()
        self.row = dict(poolName="pool-b", poolId="target", specificationId=42,
                        quantityAvailable=2, specificationAmount=2, queueNum=0, isSchedule=0)
        self.cli.pools.return_value = [self.row]
        self.cli.specs.return_value = [self.row]
        self.enterContext(mock.patch.object(FB, "resolve_target_base", return_value=({}, "clone", None)))
        self.enterContext(mock.patch.object(FO, "session", return_value=dict(logged_in=True, state="ok")))

    def test_force_window_only_yields_to_eligible_renewal(self):
        self._create()
        self._poll_setup()
        end = T0 + 1200
        src = self.src
        self.enterContext(mock.patch.object(FO, "_host_lease_and_state", return_value=(end, True, "", False, None)))
        for enabled, exempt, skip, force, expected in (
            (False, False, False, {}, True), (True, True, False, {}, True), (True, False, True, {}, True),
            (True, False, False, {"ok": False}, True), (True, False, False, {"ok": None}, False),
            (True, False, False, {}, False),
        ):
            with self.subTest(enabled=enabled, exempt=exempt, skip=skip, force=force):
                self.cfg["auto_renew"] = enabled
                ar = dict(skip={self.sid: {"lease_end": end}} if skip else {},
                          tried={self.sid: dict(lease_end=end, force=force)} if force else {})
                save_json(F.state_file("auto_renew.json"), ar)
                hcfg = {self.sid: {"auto_renew": False}} if exempt else {}
                st = FG.load_state()
                with mock.patch.object(FO, "_hosts_cfg_map", return_value=hcfg):
                    picked = FO._grab_pick_from_pools(
                        self.cfg, self.cli, [self.row], st["tasks"], st, now=T0, next_at=T0 + 60,
                        force_s=1800, slot_map={self.sid: src}, hosts_by_id={}, fleet_sts={}, boots=FO.boot(),
                        busy_ids=set(), human_fn=lambda: None,
                    )[0]
                self.assertEqual(picked is not None, expected)

    def test_pool_reopens_once_on_capacity_change_with_numeric_spec(self):
        self._create()
        self._poll_setup()
        self.row["queueNum"] = 1
        for offset in (60, 120):
            FO.auto_grab_tick(self.cfg, t=T0 + offset, client=self.cli, start_fn=self.start, pace=0)
        self.cli.specs.assert_called_once()
        self.start.assert_not_called()
        self.assertGreater(FG.load_state()["pool_cool"]["pool-b"], T0 + 180)
        self.row.update(queueNum=0, quantityAvailable=1)
        FO.auto_grab_tick(self.cfg, t=T0 + 180, client=self.cli, start_fn=self.start, pace=0)
        self.assertEqual((self.cli.pools.call_count, self.cli.specs.call_count), (3, 2))
        self.start.assert_called_once()
        self.assertEqual(self.start.call_args.kwargs["target_spec"], "42")
        self.assertNotIn("pool-b", FG.load_state()["pool_cool"])

    def test_capacity_change_survives_skipped_source(self):
        self._create()
        self._poll_setup()
        self.row["queueNum"] = 1
        FO.auto_grab_tick(self.cfg, t=T0 + 60, client=self.cli, start_fn=self.start, pace=0)
        self.row["queueNum"] = 0
        with mock.patch.object(FO, "busy", return_value={self.sid: "renew"}):
            FO.auto_grab_tick(self.cfg, t=T0 + 120, client=self.cli, start_fn=self.start, pace=0)
        self.cli.specs.assert_called_once()
        FO.auto_grab_tick(self.cfg, t=T0 + 180, client=self.cli, start_fn=self.start, pace=0)
        self.start.assert_called_once()

    def test_gpu_failures_and_down_worker_block_retirement(self):
        self._create(False)
        task = FG.load_state()["tasks"][0]
        self.src["mine"] = task["source_mine"] = True
        cli = mock.Mock()
        cli.roles.return_value = [{"status": 1}]
        for health, ok, stale in (("down", True, False), ("ok", False, False), ("ok", True, True)):
            status = dict(gpu_procs_ok=ok, info=dict(gpus=[{"i": 0}], gpus_stale=stale),
                          running=[{"name": "demo"}] if health == "down" else [])
            snap = {"hosts": [dict(id=self.sid, health={"state": health}, worker_up=True, status=status)]}
            with mock.patch.object(FO, "snapshot", return_value=snap):
                with self.assertRaises(FO._GrabCleanupFailed):
                    FO._grab_verify_before_retire(mock.Mock(), cli, self.cfg, task, self.src, "dest",
                                                 probe=FO._probe, probe_mine=FO._probe_mine)
        self.assertIsNotNone(FO._risk(self.src, "idle", "", {"risk": True, "user": 1}, kind="grab"))

    def test_group_probe_needs_both_gpu_queries(self):
        raw = "@@ gpu\n0, fake, demo, 0, 100, 0\n@@ gpu_query\n{}\n@@ apps\n"
        complete = raw.format("0 0")
        self.assertFalse(F.parse(complete.split("@@ apps")[0])["gpu_procs_ok"])
        self.assertFalse(F.parse(complete.replace("100", "N/A"))["gpu_procs_ok"])
        for codes, expected in (("0 0", "idle"), ("0 1", None), ("1 0", None)):
            cfg = {"share": dict(vram=1, util=1, cpu=1, mem=1)}
            sample = F.analyze(F.parse(raw.format(codes)), cfg)
            state = {self.sid: dict(sample=sample, last=T0)}
            with (mock.patch.object(F, "tick"), mock.patch.object(F, "_load_state", return_value=state),
                  mock.patch.object(FO, "board_now", return_value=T0)):
                self.assertEqual(FO._grab_probe_source(self.src, FO._probe, FO._probe_mine)[0], expected)

    def test_429_delays_login_and_requests(self):
        cli = P.Client("https://example.invalid")
        exc = urllib.error.HTTPError(cli.base, 429, "限流", {"Retry-After": "7200"}, None)
        with (mock.patch.object(cli.http, "open", side_effect=exc) as send,
              mock.patch.dict(FO.SESS, tried=True, cli=None, manual_out_dir=None),
              mock.patch.object(FO, "platform_conf", return_value=(cli.base, "demo"))):
            with self.assertRaises(P.TransientError):
                FO._auto_login({"auto_relogin": True}, reason="测试", password=lambda _: "demo",
                               client_factory=lambda _: cli, t=T0)
            sess = FO.session(T0, {"auto_relogin": True})
            self.assertEqual((sess["relogin_state"], sess["backoff"]["next_retry_at"]), ("backoff", T0 + 7200))
            with self.assertRaises(P.TransientError):
                cli.pools()
            send.assert_called_once()

    def test_401_clears_grab_session(self):
        self._create(False)
        self._poll_setup()
        cli = P.Client("https://example.invalid")
        exc = urllib.error.HTTPError(cli.base, 401, "失效", {}, None)
        with mock.patch.dict(FO.SESS, cli=cli, user=None, tried=True), mock.patch.object(cli.http, "open", side_effect=exc):
            FO.auto_grab_tick(self.cfg, t=T0 + 60, client=cli, start_fn=self.start, pace=0)
            self.assertIsNone(FO.SESS["cli"])
            self.assertEqual(FG.load_state()["last_check"]["result"], "auth_failed")
            self.start.assert_not_called()

    def test_identity_changed_at_submit_blocks_write(self):
        self._create()
        cli = mock.Mock()
        task = FG.mark_running(self.tid, now=T0)
        plan = dict(job="dest", pool="pool-b", c={}, port=12346)

        def change_owner(*a, **kw):
            self.src["holder"] = "other"
            return P.JobInventory([], True, 1)

        with mock.patch.object(P, "job_inventory", side_effect=change_owner):
            with self.assertRaises(FO._GrabPauseTask):
                FO._grab_submit_and_handoff(
                    mock.Mock(), cli, self.cfg, task, self.src, {"id": "job-old"}, plan,
                    key=self.sid, account=None, wait_s=0, poll=0, ssh_fn=mock.Mock(), forget_fn=mock.Mock(),
                    ssh_poll=0, ssh_wait_s=0, hosts={}, probe=mock.Mock(), start_worker=None, ovr=None,
                    stop_old_worker=None, now_fn=lambda: T0, mark_sent=mock.Mock(),
                )
        cli.submit.assert_not_called()
        self.assertFalse(FG.load_state()["tasks"][0]["attempt"]["submit_sent"])

    def test_retire_registration_checks_reused_slot(self):
        self._create()
        FG.update_task(self.tid, lambda x: x.update(status="cleanup_failed", attempt={"old_stopped": True}))
        self.src.update(pool="other")
        with mock.patch.object(FO, "_mark_off") as drop, self.assertRaises(FG.GrabError):
            FO.start_grab_resolve(self.cfg, self.tid, "retire_old")
        drop.assert_not_called()

    def test_preflight_confirms_controlled_successor_after_missed_refresh(self):
        self._create()
        with mock.patch.object(FG, "refresh_source_job_id"):
            FO._record_running(self.src, {"id": "job-new"}, {}, "续租", T0 + 1, old_jid="job-old")
        task = self._run()
        self.assertEqual((task["source_job_id"], task["force_ack"], task["last_note"]), ("job-new", True, "继续等卡"))

    def test_inflight_grab_also_warns_when_auto_login_enabled(self):
        self._create(False)
        FG.mark_running(self.tid, now=T0)
        sess = dict(state="expired", relogin_state="ok", lost_at=T0)
        with mock.patch.object(FO, "session", return_value=sess), mock.patch.object(FO, "_active_slots", return_value=([], {}, {})):
            self.assertIn("自动抢卡", FO.session_notices({"auto_relogin": True}, t=T0)[0])
