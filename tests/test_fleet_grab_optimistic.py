"""目标池抢卡从命中到提交、只读对账和临时排空回滚，无端口合成回归。"""
from unittest import mock

from labmon import fleet as F, fleetboot as FB, fleetgrab as FG, fleetops as FO
from labmon import platform as P, renew as R
from labmon.state import save_json
from tests.fixtures import fake_status, fleet_cfg, isolated
from tests.sizes import SmallTest


class OptimisticGrabTest(SmallTest):
    def setUp(self):
        isolated(self, lan="off")
        self.now = 1800000000
        self.old = dict(id="source", holder="demo", pool="origin", job="demo",
                        port=FB.PORT_RANGE[0], ssh="root@198.51.100.31")
        self.cfg = fleet_cfg(servers=[self.old], platform="https://example.invalid", platform_user="demo")
        self.row = dict(poolName="dest", poolId="pool-test", host="192.0.2.32", specificationId=42,
                        specificationAmount=2, quantityAvailable=1, queueNum=0, isSchedule=0)
        self.cli = mock.Mock()
        self.cli.pools.return_value = [self.row]
        self.cli.submit.side_effect = P.Refused("资源规格容量已超出可用数量")
        self.ovr = mock.Mock(return_value=0)
        self.clone = FB.compose({"cloneTaskRoleVOList": [{}]}, "demo", "example.invalid/test:demo",
                                "bash", self.old["port"], gpus=1, spec="src", pool_id="origin")
        save_json(F.state_file("boot.json"), {"source": dict(job_id="old", job="demo", pool="origin", holder="demo",
                                                            ip="192.0.2.31", clone=self.clone, clone_job="old")})
        save_json(F.state_file("state.json"), {"source": dict(last=self.now, sample=dict(
            state="idle", gpu_procs_ok=True, gpus=[{"i": 0}]))})
        FB.merge_pool_rows([self.row], self.now)
        self.human = self.enterContext(mock.patch.object(FO._Run, "human"))
        self.enterContext(mock.patch.object(FO, "board_now", side_effect=lambda: self.now))
        self.enterContext(mock.patch.object(FO, "session", return_value={"logged_in": True, "state": "ok"}))
        self.tick = self.enterContext(mock.patch.object(F, "tick"))
        self.ssh = mock.Mock(return_value=(0, "", ""))
        self.tcp = mock.Mock(return_value=False)
        self.hosts = {"add": mock.Mock(), "remove": mock.Mock()}
        self.enterContext(mock.patch.object(F, "ka_start", return_value=("ok", "就绪")))
        FG.update_settings({"interval_s": 15}, t=self.now)

    def _create(self, mode="migrate", **kw):
        body = {"sid": "source"} if mode == "migrate" else {"holder": "demo"}
        self.task, _ = FG.create_task(self.cfg, dict(body, mode=mode, target_pool="dest", **kw), t=self.now)

    def _start(self, kind, cfg, ids, **kw):
        save_json(F.state_file("op.json"), dict(kind=kind, ids=ids, active=True, servers={}))
        FO.run_grab(cfg, self.cli, **kw, hosts=self.hosts, ssh_fn=self.ssh, forget_fn=lambda s: None,
                    tcp=self.tcp, ovr=self.ovr, wait_s=0, poll=0, notify_fn=mock.Mock(), t=self.now)

    def _poll(self):
        self.now += 15
        FO.auto_grab_tick(self.cfg, t=self.now, client=self.cli, start_fn=self._start)
        return FG.load_state()["tasks"][0]

    def test_capacity_is_normal_wait_no_sleep_no_ssh_no_grace(self):
        self._create()
        save_json(F.state_file("op_grace.json"), {"source": {"until": self.now + 240}})
        FG.update_task(self.task["id"], lambda x: x.update(err_count=2, next_retry_at=self.now))
        for _ in range(4):
            self.cli.reset_mock()
            task = self._poll()
            self.assertEqual([c[0] for c in self.cli.method_calls], ["pools", "submit"])
            self.assertEqual((task["status"], task["err_count"], task.get("next_retry_at"), task["attempt"]),
                             ("waiting", 0, None, None))
            self.assertIn("继续守候", task["last_note"])
            self.assertFalse(FG.load_state()["pool_cool"])
            self.assertEqual(FG.load_state()["next_check_at"], self.now + 15)
            self.assertIsNone(FO.host_op_grace("source", now=self.now + 1))
        for fn in (self.human, self.tick, self.ssh, self.tcp, self.ovr):
            fn.assert_not_called()
        self.assertFalse(R.state()["res"])

    def test_open_missing_spec_queries_once_then_uses_cache_until_expiry(self):
        self._create("open")
        self.cli.specs.return_value = [self.row]
        self.cli.pools.return_value = [{k: v for k, v in self.row.items() if k != "specificationId"}]
        save_json(F.state_file("pools.json"), {})
        self._poll()
        self.assertEqual([c[0] for c in self.cli.method_calls], ["pools", "specs", "submit"])
        self._poll()
        self.assertEqual(self.cli.specs.call_count, 1)
        self.now += FB.GRAB_SPEC_TTL
        self._poll()
        self.assertEqual((self.cli.specs.call_count, self.cli.submit.call_count), (2, 3))
        self.human.assert_not_called()

    def test_cache_never_overrides_explicit_spec_queue_or_changed_pool(self):
        row = {k: v for k, v in self.row.items() if k != "specificationId"}
        for pid, prefer, extra in (("other", None, {}), ("pool-test", "conflict", {}),
                                   ("pool-test", None, {"queueNum": 1}), ("pool-test", None, {"isSchedule": False})):
            self.assertIsNone(FB.grab_pool_specs("dest", pid, [dict(row, poolId=pid, **extra)], self.now, 1, prefer))

    def test_missing_clone_read_once_then_reused(self):
        F.edit_state("boot.json", lambda b: b["source"].pop("clone"))
        self.cli.clone.return_value = self.clone
        self._create()
        self._poll()
        self._poll()
        self.assertEqual([c[0] for c in self.cli.method_calls], ["pools", "clone", "submit", "pools", "submit"])
        self.assertEqual(FO.boot()["source"]["clone"], self.clone)
        self.human.assert_not_called()

    def test_uncertain_submit_uses_durable_baseline_and_never_retries(self):
        self._create()
        save_json(F.state_file("platform.json"), {"running": [dict(id="known", pool="dest", gpu=1)]})
        attempts = []

        def lost(c):
            attempts.append(FG.load_state()["tasks"][0]["attempt"])
            raise P.TransientError("capacity 响应丢失")

        self.cli.submit.side_effect = lost
        task = self._poll()
        self.assertEqual(task["status"], "needs_reconcile")
        att, = attempts
        self.assertTrue(att["submit_sent"])
        self.assertEqual((att["before_ids"], att["submit_at"]), (["known", "old"], self.now))
        self.assertIn(att["id"], att["job_name"])
        self._poll()
        self.cli.submit.assert_called_once()
        row = dict(taskName=att["job_name"], poolName="dest", createTime=FO.fmt_time(att["submit_at"], year=True, sec=True))
        self.cli.jobs.return_value = [dict(row, id="known"), dict(row, id="fresh")]
        self.cli.roles.return_value = [{"portMap": {"22": att["port"]}, "status": 1}]
        FO.run_grab_reconcile(self.cfg, self.cli, task["id"], t=self.now)
        checked = FG.load_state()["tasks"][0]["attempt"]
        self.assertEqual(checked["new_job_id"], "fresh")
        self.assertFalse(checked["reconcile_no_new_job"])

    def test_fault_after_pool_snapshot_blocks_submit_without_charging_failure(self):
        self.cfg.update(auto_recover=True, public_max=8)
        self._create("open")
        slot = dict(self.old, id="failed", pool="dest", job="failed", port=self.old["port"] + 1)
        self.cfg["servers"].append(slot)
        clone = FB.compose(self.clone, slot["job"], "example.invalid/test:demo", "bash",
                           slot["port"], gpus=1, spec="42", pool_id="pool-test")
        F.edit_state("boot.json", lambda d: d.update(failed={"clone": clone}))
        def release():
            FO._mark_host_fault("failed", self.now - 300, self.now)
            return [self.row]
        self.cli.pools.side_effect = release
        task = self._poll()
        self.cli.pools.assert_called_once()
        self.cli.submit.assert_not_called()
        self.assertEqual((task["status"], task["err_count"], task["attempt"]), ("waiting", 0, None))
        self.assertIn("原池", task["last_reason"])

    def test_quota_rechecked_after_match(self):
        self._create("open")
        save_json(F.state_file("platform.json"), {"running": [dict(id="other", pool="dest", gpu=1)]})
        self._start("grab", self.cfg, [], task_id=self.task["id"], pool_rows=[self.row])
        self.cli.submit.assert_not_called()
        self.assertIn("上限", FG.load_state()["tasks"][0]["last_note"])

    def test_late_job_or_replacement_keeps_both(self):
        self._create()
        self.cli.submit.side_effect = None
        self.cli.submit.return_value = {"id": "fresh"}
        self.cli.roles.return_value = [dict(portMap={"22": FB.PORT_RANGE[0]}, ipAddress=self.row["host"], status=1)]
        rows = [dict(id="old", taskName="demo", poolName="origin", runningCount=1)]
        self.cli.jobs.side_effect = lambda *a, **kw: rows + [dict(
            id="fresh", taskName=self.cli.submit.call_args.args[0]["taskName"], poolName="dest", runningCount=1)]
        self.tick.side_effect = lambda **kw: F.edit_state("state.json", lambda d: d["source"].update(
            last=self.now, sample=dict(gpu_procs_ok=True, gpus=[{}], state="job")))
        task = self._poll()
        self.assertEqual(task["status"], "cleanup_failed", task["last_note"])
        self.assertIn("在跑实验", task["last_note"])
        self.assertTrue(self.human.called)
        self.hosts["add"].assert_called_once()
        rows[0]["id"] = "replacement"
        with self.assertRaises(FO._GrabCleanupFailed):
            FO._grab_retire_job(FO._Run(0), self.cli, dict(task, force_ack=True), self.old)
        self.cli.stop.assert_not_called()
        self.hosts["remove"].assert_not_called()

    def test_refused_after_submit_is_not_capacity_loss(self):
        self._create()
        self.cli.submit.side_effect = None
        self.cli.submit.return_value = {"id": "fresh"}
        self.cli.roles.side_effect = P.Refused("资源不足")
        task = self._poll()
        self.assertEqual(task["status"], "needs_reconcile")
        self.assertTrue(task["attempt"]["submit_sent"])
        self.assertFalse(FO._is_capacity_refusal("insufficient permissions"))

    def test_grab_drain_does_not_create_renewal_or_replace_existing_one(self):
        end = self.now + 6 * 86400
        for prep in (None, True, False):
            hid = str(prep)
            if prep is not None:
                R.reserve(hid, end, auto=prep, ovr=self.ovr)
            before = R.state()["res"].get(hid)
            self.ovr.reset_mock()
            self.assertTrue(R.lock_drain(hid, end, reason="grab", ovr=self.ovr, t=self.now)[0])
            self.assertEqual(R.state()["res"].get(hid), before)
            FO._grab_release_old_drain({"id": hid}, True, self.ovr, end, self.now)
            self.assertEqual(R.state()["res"].get(hid), before)
            self.assertEqual([c.args[:2] for c in self.ovr.call_args_list],
                             [("add", "drain"), ("rm", "drain")])

    def test_capacity_does_not_block_next_tier(self):
        other = dict(self.row, poolName="fallback", poolId="second", host="192.0.2.33")
        FB.merge_pool_rows([self.row, other], self.now)
        self.task, _ = FG.create_task(self.cfg, dict(mode="migrate", sid="source",
            targets=[{"pool": "dest"}, {"pool": "fallback"}]), t=self.now)
        self.cli.pools.return_value = [self.row, other]
        self._poll()
        self.cli.submit.assert_called_once()
        self.cli.pools.return_value = [dict(self.row, quantityAvailable=0), other]
        task = self._poll()
        self.assertEqual([c.args[0]["poolId"] for c in self.cli.submit.call_args_list], ["pool-test", "second"])
        self.assertEqual((task["err_count"], task["status"]), (0, "waiting"))
        self.assertFalse(FG.load_state()["pool_cool"])

    def test_incomplete_or_conflicting_evidence_never_unlocks_resubmit(self):
        self._create()
        self.cli.submit.side_effect = P.TransientError("断开")
        att = self._poll()["attempt"]
        row = dict(id="unconfirmed", taskName=att["job_name"], poolName="dest")
        self.cli.roles.return_value = [{"portMap": {"22": att["port"] + 1}, "status": 1}]
        for delta in (None, -86400, 0):
            if delta is not None:
                row["createTime"] = FO.fmt_time(att["submit_at"] + delta, year=True, sec=True)
            self.cli.jobs.return_value = [row]
            FO.run_grab_reconcile(self.cfg, self.cli, self.task["id"], t=self.now)
            checked = FG.load_state()["tasks"][0]["attempt"]
            self.assertFalse(checked.get("new_job_id"))
            self.assertFalse(checked["reconcile_no_new_job"])
        self.cli.submit.assert_called_once()

    def test_managed_busy_after_drain_rolls_back_without_stopping_worker(self):
        self._create()
        self.old["mine"] = self.task["source_mine"] = True
        self.task["attempt"] = {"new_port": self.old["port"]}
        self.cli.roles.return_value = [dict(status=1, portMap={"22": self.old["port"]})]
        self.cli.jobs.return_value = [dict(id="old", taskName="demo", poolName="origin", runningCount=1)]
        stop_worker = mock.Mock()
        with self.assertRaisesRegex(FO._GrabCleanupFailed, "任务在跑"):
            FO._grab_recheck_and_retire_old(
                FO._Run(0), self.cli, self.cfg, self.task, self.old, "fresh",
                hosts=self.hosts, probe=mock.Mock(), probe_mine=lambda hid: ("job", "demo"),
                wait_s=0, poll=0, now_fn=lambda: self.now, ovr=self.ovr, stop_old_worker=stop_worker)
        self.assertEqual([c.args[:2] for c in self.ovr.call_args_list], [("add", "drain"), ("rm", "drain")])
        self.assertFalse(R.state()["res"])
        self.cli.stop.assert_not_called()
        stop_worker.assert_not_called()

    def test_renewal_takes_over_temporary_drain(self):
        end = self.now + 60
        with mock.patch.object(R, "override_each", return_value=[dict(out="", rc=0)]) as send:
            R.lock_drain("source", end, reason="grab", t=self.now)
            R.lock_drain("source", end, reason="deadline_reached", t=self.now)
            FO._grab_release_old_drain(self.old, True, None, end, self.now)
        self.assertEqual([c.args[:3] for c in send.call_args_list],
                         [("add", "drain", "grab"), ("add", "drain", None), ("rm", "drain", "grab")])
        self.assertEqual(R.state()["res"]["source"]["drain_reason"], "deadline_reached")

    def test_legacy_temporary_drain_does_not_turn_into_preparation(self):
        end = self.now + 6 * 86400
        R._update(lambda st: st["res"].update(source=dict(mode="drain", drain_reason="grab", deadline=end - 7200)))
        with mock.patch.object(R, "override_each", return_value=[dict(out="", rc=0)]) as send:
            self.assertTrue(R.lock_drain("source", end, reason="grab", t=self.now)[0])
            FO._grab_release_old_drain(self.old, True, None, end, self.now)
        self.assertEqual([c.args[:3] for c in send.call_args_list],
                         [("add", "drain", "grab"), ("rm", "drain", None), ("rm", "drain", "grab")])
        self.assertFalse(R.state()["res"])

    def test_retry_stop_old_migrates_legacy_grab_drain(self):
        self._create()
        self.old["mine"] = True
        self.hosts["return_mine"] = mock.Mock()
        self.cfg["servers"].append(dict(self.old, id="new", pool="dest", port=self.old["port"] + 1))
        FG.update_task(self.task["id"], lambda x: x.update(
            status="cleanup_failed", source_mine=True, attempt=dict(new_sid="new", new_job_id="fresh")))
        R._update(lambda st: st["res"].update(source=dict(mode="drain", drain_reason="grab", deadline=self.now + 3600)))
        self.cli.jobs.return_value = [dict(id="old", taskName="demo", poolName="origin", runningCount=1)]
        self.cli.roles.side_effect = lambda jid: ([dict(status=5)] if jid == "old" and self.cli.stop.called else
                                                 [dict(status=1, portMap={"22": self.old["port"] + (jid == "fresh")})])
        save_json(F.state_file("op.json"), dict(kind="grab_resolve", ids=["source"], active=True, servers={}))
        with mock.patch.object(R, "override_each", return_value=[dict(out="", rc=0)]) as send:
            FO.run_grab_resolve(self.cfg, self.cli, self.task["id"], "retry_stop_old", pace=0, poll=0, wait_s=0,
                                probe_mine=lambda hid: ("idle", ""), ssh_fn=self.ssh, hosts=self.hosts, t=self.now)
        task = FG.load_state()["tasks"][0]
        self.assertEqual(task["status"], "done", task.get("last_err"))
        self.cli.stop.assert_called_once_with("old")
        self.hosts["return_mine"].assert_called_once_with("source")
        self.assertNotIn("source", R.state()["res"])
        self.assertEqual([c.args[:3] for c in send.call_args_list],
                         [("add", "drain", "grab"), ("rm", "drain", None)])

    def test_complete_inventory_retires_missing_source_without_roles(self):
        self._create()
        self.old["mine"] = self.task["source_mine"] = True
        self.hosts["return_mine"] = mock.Mock()
        R._update(lambda st: st["res"].update(source=dict(mode="drain", drain_reason="grab")))
        self.cli.roles.return_value = []
        self.cli.jobs.return_value = []
        inv = P.job_inventory(self.cli, task_name="demo", pool_name="origin", pool_fallback=True)
        self.assertTrue(inv.history_complete)
        ev = FO._job_evidence(self.cli, self.old, boot_rec=FO.boot()["source"], inventory=inv)
        self.assertEqual((ev.state, ev.identity_ok, ev.job_id), ("terminal", True, "old"))
        FG.update_task(self.task["id"], lambda x: x.update(attempt=dict(new_job_id="fresh")))
        FO._grab_recheck_and_retire_old(
            FO._Run(0), self.cli, self.cfg, self.task, self.old, "fresh",
            hosts=self.hosts, probe=mock.Mock(), probe_mine=mock.Mock(),
            wait_s=0, poll=0, now_fn=lambda: self.now, ovr=self.ovr)
        self.assertTrue(FG.load_state()["tasks"][0]["attempt"]["old_retired"])
        self.hosts["return_mine"].assert_called_once_with("source")
        self.assertNotIn("source", R.state()["res"])
        self.cli.stop.assert_not_called()
        self.ovr.assert_not_called()

    def test_managed_retire_requires_current_drain_sample(self):
        from labmon import overview as O, workerctl
        import json
        self._create()
        self.old["mine"] = True
        self.hosts["return_mine"] = mock.Mock()
        self.cfg["servers"].append(dict(self.old, id="new", pool="dest", port=self.old["port"] + 1))
        tid = self.task["id"]
        FG.update_task(tid, lambda x: x.update(source_mine=True))

        def ready(*args, **kwargs):
            fetch.assert_not_called()
            send.assert_not_called()
            FG.update_task(tid, lambda x: x["attempt"].update(new_sid="new", new_job_id="fresh", service_ready=True))
            return {"id": "fresh"}, {"id": "new"}, {}

        self.cli.jobs.return_value = [dict(id="old", taskName="demo", poolName="origin", runningCount=1)]
        self.cli.roles.side_effect = lambda jid: ([dict(status=5)] if jid == "old" and self.cli.stop.called else
                                                 [dict(status=1, portMap={"22": self.old["port"] + (jid == "fresh")})])
        idle = fake_status(host="source", t=self.now, info=dict(gpus=[{"i": 0}]),
                           overrides=[dict(kind="drain", target="grab", until=self.now + 500)])
        self.enterContext(mock.patch.object(FO, "snapshot", return_value=dict(
            hosts=[dict(id="source", worker_up=True, status=idle)])))
        self.enterContext(mock.patch.object(workerctl, "host_conf", return_value=dict(id="source", worker_home="/tmp/demo", ssh="demo")))
        send = self.enterContext(mock.patch.object(R, "override_each", return_value=[dict(out="", rc=0)]))
        self.enterContext(mock.patch.object(O.L, "host_ssh_argv", return_value=["ssh", "demo"]))
        fetch = self.enterContext(mock.patch.object(O.L, "ssh_run"))

        def reply(st):
            raw = (O.SEP + "\n").join([json.dumps(st), "", "", f"{self.now}\npid=12\n", ""])
            return mock.Mock(returncode=0, stdout=raw)

        for case in ("任务在跑", "缺失", "GPU 进程", "空闲"):
            send.reset_mock()
            sample = dict(idle, overrides=[dict(kind="drain", target="grab", until=self.now + 600)],
                          running=[dict(name="late")] if case == "任务在跑" else [],
                          gpu_procs=[dict(owner="other", comm="demo")] if case == "GPU 进程" else [])
            fetch.side_effect = [reply(idle), mock.Mock(returncode=1, stderr="超时") if case == "缺失" else reply(sample)]
            save_json(F.state_file("op.json"), dict(kind="grab", ids=["source"], active=True, servers={}))
            if case == "任务在跑":
                with mock.patch.object(FO, "_grab_submit_and_handoff", side_effect=ready):
                    FO.run_grab(self.cfg, self.cli, tid, pool_rows=[self.row], pace=0, poll=0, hosts=self.hosts,
                                notify_fn=mock.Mock(), t=self.now)
            else:
                FO.run_grab_resolve(self.cfg, self.cli, tid, "retry_stop_old", pace=0, poll=0, wait_s=0,
                                    ssh_fn=self.ssh, hosts=self.hosts, t=self.now)
            task = FG.load_state()["tasks"][0]
            if case != "空闲":
                self.assertEqual(task["status"], "cleanup_failed", task["last_note"])
                self.assertIn("排空" if case == "缺失" else case, task["last_note"])
                self.cli.stop.assert_not_called()
                self.hosts["return_mine"].assert_not_called()
                self.assertEqual([c.args[:3] for c in send.call_args_list],
                                 [("add", "drain", "grab"), ("rm", "drain", "grab")])
        self.assertEqual(task["status"], "done", task["last_note"])
        self.cli.stop.assert_called_once_with("old")

    def test_manual_cleanup_rechecks_replacement_even_with_saved_terminal(self):
        self._create()
        tid = self.task["id"]
        FG.update_task(tid, lambda x: x.update(status="cleanup_failed", attempt=dict(new_job_id="fresh", old_stopped=True)))
        self.cli.roles.side_effect = lambda jid: [dict(status=5 if jid == "old" else 1, portMap={"22": self.old["port"]})]
        self.cli.jobs.return_value = [dict(id="replacement", taskName="demo", poolName="origin", runningCount=1)]
        FO.run_grab_reconcile(self.cfg, self.cli, tid, pace=0, t=self.now)
        att = FG.load_state()["tasks"][0]["attempt"]
        self.assertFalse(att["old_stopped"])
        self.assertEqual(att["reconcile_old_state"], "unknown")
        FG.update_task(tid, lambda x: x["attempt"].update(old_stopped=True))
        with mock.patch.object(FO, "_mark_off") as drop, mock.patch.object(FO, "start") as start:
            FO.start_grab_resolve(self.cfg, tid, "retire_old")
            start.assert_called_once()
            save_json(F.state_file("op.json"), dict(kind="grab_resolve", ids=["source"], active=True, servers={}))
            FO.run_grab_resolve(self.cfg, self.cli, tid, "retire_old", pace=0, hosts=self.hosts, t=self.now)
            drop.assert_not_called()
        self.assertEqual(FG.load_state()["tasks"][0]["status"], "cleanup_failed")
        self.assertGreaterEqual(self.cli.roles.call_args_list.count(mock.call("replacement")), 2)

    def test_legacy_overlay_restores_cancellable_deadline(self):
        end = self.now + 86400
        R.reserve("source", end, auto=True, ovr=self.ovr)
        original = R.state()["res"]["source"]
        R._update(lambda st: st["res"]["source"].update(mode="drain", stage="draining",
                                                       drain_reason="grab", drain_at=self.now))
        self.assertTrue(R.lock_drain("source", end, reason="grab", ovr=self.ovr, t=self.now)[0])
        FO._grab_release_old_drain(self.old, True, self.ovr, end, self.now)
        restored = R.state()["res"]["source"]
        self.assertEqual(restored, dict(original, stage="waiting"))
        R.cancel("source", end, ovr=self.ovr, t=self.now)
        self.ovr.assert_called_with("rm", "deadline", "source")
        self.assertNotIn("source", R.state()["res"])
        R.lock_drain("source", end, reason="auto", ovr=self.ovr, t=self.now)
        R._update(lambda st: st["res"]["source"].update(drain_reason="grab"))
        R.lock_drain("source", end, reason="grab", ovr=self.ovr, t=self.now)
        FO._grab_release_old_drain(self.old, True, self.ovr, end, self.now)
        self.assertNotIn("source", R.state()["res"])
