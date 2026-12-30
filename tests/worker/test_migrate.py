"""联合清单自动移池。真实登记、授权、清单锁和同盘历史，进程与日志均为合成。"""
import signal
from pathlib import Path
from unittest.mock import patch

from labmon import config, joint, queuectl, state
from labmon.worker import pure, runtime
from tests.sizes import MediumTest, SmallTest
from tests.worker.helpers import gpu_info, running_entry
from tests.worker.test_joint_worker import JointWorkers
from tests.worker import test_joint_worker


class ProjectionTest(SmallTest):
    def test_boundaries(self):
        def check(steps, total=2400, shift=0):
            points = []
            for i, k in enumerate(steps):
                result = runtime.projection(points, i*300 + shift, k, total, 120)
            return result
        self.assertEqual(check([1, 5, 10, 15, 20])["projected_min"], 2400)
        self.assertEqual(check([1, 5, 10, 15, 20], 480)["projected_min"], 480)
        for steps, total in (([1, 5, 10, 15, 20], 479), ([1, 5, 10, 15, 30], 2400),
                             ([1, 5, 10, 15], 2400), ([1, 5, 10, 15, 20], 80),
                             ([1, 5, 10, 15, 20], 192), ([1, 2, 3, 4, 5], 2400)):
            self.assertIsNone(check(steps, total))
        self.assertIsNone(check([1, 5, 10, 15, 20], shift=2401))


class MigrationFixture(JointWorkers):
    def prepare(self, target_limit=0):
        path = config.hosts_file()
        self.cmd = "true # est_min=60 gpus=1 vram=12"
        self.register("job_s0|" + self.cmd, "job_s1|" + self.cmd, "next|true # after=job_s0", par=2, pools=["A", "B"])
        path.write_text(path.read_text().replace("[pools.A]", "[pools.A]\nmax_job_min=120"))
        if target_limit:
            path.write_text(path.read_text().replace("[pools.B]", f"[pools.B]\nmax_job_min={target_limit}"))
        joint.refresh(state.snapshot())
        self.push()
        self.q, = self.a.registry()
        w = self.a
        self.assertEqual(self.q["_migration_limits"], {"A": 120, "B": target_limit})
        self.assertEqual(self.m.claim(self.q, "job_s0", w.host, self.now)[0], 1)
        self.assertTrue(self.m.confirm_claim(self.q, "job_s0", w.host, 1, 99991))
        self.cur, = self.m.queue.joint_current(self.q)
        self.enterContext(patch.object(self.m.common, "pstart", return_value=12))
        self.enterContext(patch.object(w, "alive_job", return_value=True))
        self.enterContext(patch.object(w, "_pgrp_alive", return_value=True))
        self.send = self.enterContext(patch.object(w, "send_signal"))
        self.hosts.clock.monotonic = lambda: 1300
        w.info = gpu_info("a")
        self.j = dict(running_entry("job_s0", "demo", ["GPU-a-0"], t0=self.now-1300), cmd=self.cmd,
                      q=self.q, mono_t0=0, attempt=1, pstart=12, pool_max_job_min=120, since=self.now-1500,
                      **self.m.queue.joint_binding(self.q, self.cur))
        self.log = Path(self.q["logs"], "job_s0.log")
        self.log.parent.mkdir(exist_ok=True, parents=True)
        with self.log.open("a") as out:
            out.write("PROGRESS 800/1000\n")
            out.flush()
            runtime.watch(self.j, out)
        w._add_running(self.j, new=True, mono_now=0)
        self.status = test_joint_worker.JointWorkerTest.forecast_status(self, self.b, {})

    def save(self):
        state.save_json(Path(self.b.p.status), self.status)

    def progress(self, rows=None):
        for i, line in enumerate(rows or ["PROGRESS %d/2400" % k for k in (1, 6, 11, 16, 21)]):
            with self.log.open("a") as out:
                out.write(line + "\n")
            self.a.check_timeouts(self.now, i*300+60)


class FinitePoolTest(MigrationFixture, MediumTest):
    def test_other_short_worker_and_history_gap(self):
        peer = self.hosts.worker("nodeD")
        path = config.hosts_file()
        path.write_text(path.read_text().split("[pools.D]")[0].replace('hosts=["nodeA"]', 'hosts=["nodeA","nodeD"]'))
        self.prepare()
        q, = peer.registry()
        self.progress()
        self.send.assert_called_once()
        self.a.finish(self.j["key"])
        # 模拟消费机尚未读到 usage 增量，锁内的清单证据仍拦本行与同族。
        with patch.object(self.m.common, "load_hist", return_value=[]):
            for name in ("job_s0", "job_s1"):
                self.assertEqual(self.m.claim(q, name, peer.host, self.now)[1], "job_too_long")

    def test_too_short(self):
        self.prepare(2399)
        self.progress()
        self.send.assert_not_called()

    def test_exact(self):
        self.prepare(2400)
        self.progress()
        self.send.assert_called_once()
        self.a.finish(self.j["key"])
        q, = self.b.registry()
        self.assertEqual(self.m.claim(q, "job_s0", self.b.host, self.now)[0], 2)


class MigrationTest(MigrationFixture, MediumTest):
    def setUp(self):
        super().setUp()
        self.prepare()

    def test_migrate(self):
        def stop(j, sig):
            self.assertEqual(sig, signal.SIGTERM)
            move = self.m.queue.moving(self.q, self.cur)
            self.assertNotIn("unsent", move)
            self.assertEqual(move["row"]["migration"]["state"], "stopping")
            self.assertFalse(self.m.load_jsonl(self.a.p.usage))
            self.assertIn(self.cur, self.m.queue.joint_current(self.q))
        self.send.side_effect = stop
        self.progress()
        self.send.assert_called_once_with(self.j, signal.SIGTERM)
        self.assertEqual(self.m.load_jsonl(self.a.p.usage)[0]["migration"]["state"], "stopping")
        self.assertEqual(self.j["migration"]["projected_min"], 2400)
        self.assertEqual(self.m.claim(self.q, "job_s1", self.a.host, self.now)[1], "job_too_long")
        Path(self.m.rc_path(str(self.st), "job_s0", 1)).write_text("0")
        self.a.finish(self.j["key"])
        self.assertFalse(self.m.queue.joint_current(self.q))
        self.assertFalse(any(self.st.glob("job_s0.*")))
        self.assertTrue(Path(str(self.log) + ".a1").exists())
        self.assertEqual(self.m.claim(self.q, "job_s0", self.a.host, self.now)[1], "job_too_long")
        self.a.reload_hist()
        self.assertNotIn(("demo", "job_s0"), self.a.hist_last())
        evidence, result = self.m.load_jsonl(self.a.p.usage)
        self.assertEqual(evidence["kind"], "overrun")
        self.assertTrue(result["requeued"])
        self.assertIsNone(result["rc"])
        self.assertFalse(pure.ran_ok(result))
        q, = self.b.registry()
        self.assertEqual(self.m.claim(q, "job_s0", self.b.host, self.now)[0], 2)

    def test_grace_and_pid(self):
        self.progress()
        grace = self.m.common.KILL_GRACE_S
        self.a.poll_kills(self.now+3600, 1300 + grace - 1)
        self.assertEqual(self.send.call_count, 1)
        with patch.object(self.m.common, "pstart", return_value=13):
            self.a.poll_kills(self.now+grace, 1300 + grace)
            self.assertEqual(self.send.call_count, 1)
        self.a.poll_kills(self.now+grace, 1300 + grace)
        self.assertEqual([c.args[1] for c in self.send.call_args_list], [signal.SIGTERM, signal.SIGKILL])

    def test_restart_during_grace(self):
        self.hosts.clock.monotonic = lambda: 0
        self.a.write_status([self.q], [], {}, self.a.policy(), {}, self.now)
        self.hosts.clock.monotonic = lambda: 1300
        self.progress()
        self.send.assert_called_once()
        restarted = self.hosts.worker(self.a.host)
        q, = restarted.registry()
        with patch.object(self.m.common, "alive", return_value=True), patch.object(restarted, "send_signal") as send, \
                patch.object(restarted, "_pgrp_alive", return_value=True):
            restarted.adopt(q, self.cur)
            job, = restarted.running.values()
            self.assertEqual(job["killing"]["kind"], "migrate")
            grace = self.m.common.KILL_GRACE_S
            restarted.poll_kills(self.now + grace - 1, 1300 + grace - 1)
            send.assert_not_called()
            restarted.poll_kills(self.now + grace, 1300 + grace)
            send.assert_called_once_with(job, signal.SIGKILL)

    def test_restart_missing_snapshot_and_exit(self):
        self.progress()
        restarted = self.hosts.worker(self.a.host)
        q, = restarted.registry()
        with patch.object(self.m.measure, "gpu_table", return_value=[]), patch.object(self.m.common, "alive", return_value=False), \
                patch.object(restarted, "_pgrp_alive", return_value=False):
            restarted.adopt(q, self.cur)
        self.assertFalse(restarted.running)
        self.assertFalse(self.m.queue.joint_current(q))
        self.assertFalse(list(self.st.glob("job_s0.*")))
        self.assertEqual(self.m.claim(q, "job_s0", self.a.host, self.now)[1], "job_too_long")
        self.assertTrue(self.m.load_jsonl(restarted.p.usage)[-1]["requeued"])

    def test_restart_before_signal(self):
        self.send.side_effect = OSError("中断")
        self.progress()
        restarted = self.hosts.worker(self.a.host)
        q, = restarted.registry()
        with patch.object(self.m.measure, "gpu_table", return_value=[]), patch.object(self.m.common, "alive", return_value=True), \
                patch.object(restarted, "send_signal") as send:
            restarted.adopt(q, self.cur)
            restarted.check_timeouts(self.now, 1300)
            restarted.check_timeouts(self.now, 1301)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[1], signal.SIGTERM)
        self.assertEqual(len([r for r in self.m.load_jsonl(restarted.p.events) if r["kind"] == "job_migrate"]), 1)

    def test_target_paused_after_snapshot(self):
        state.save_json(Path(self.b.p.overrides), [dict(kind="drain")])
        self.progress()
        self.send.assert_not_called()

    def test_recovery_rechecks_progress(self):
        self.send.side_effect = OSError("中断")
        self.progress()
        self.send.assert_called_once()
        self.send.reset_mock()
        with self.log.open("a") as f:
            f.write("PROGRESS 600/2400\n")
        self.a.check_timeouts(self.now + 1, 1301)
        self.send.assert_not_called()

    def assert_natural(self, worker, job):
        for key in ("migration", "stopping", "_move_pending", "_move_preparing", "killing", "overrun_triggered"):
            self.assertFalse(job.get(key), key)
        self.assertNotIn("job_s0", self.m.queue.refresh_moves(job["q"]))
        self.assertFalse(job["q"]["_floors"])
        Path(self.m.rc_path(str(self.st), "job_s0", 1)).write_text("0")
        worker.finish(job["key"])
        self.assertTrue((self.st / "job_s0.done").exists())
        self.assertFalse(self.m.queue.joint_current(job["q"]))
        result, = self.m.load_jsonl(worker.p.usage)
        self.assertEqual(result["rc"], "0")
        self.assertFalse(result.get("requeued"))
        self.assertNotIn("migration", result)
        self.assertNotIn("job_migrate", [e["kind"] for e in self.m.load_jsonl(worker.p.events)])

    def test_progress_during_publish(self):
        add = self.a.usage_add
        def advance(row):
            result = add(row)
            with self.log.open("a") as f:
                f.write("PROGRESS 22/2400\n")
            return result
        with patch.object(self.a, "usage_add", side_effect=advance) as publish:
            self.progress()
            publish.assert_called_once()
        self.send.assert_not_called()
        self.assert_natural(self.a, self.j)

    def interrupt_publish(self):
        # 保留写完准备记录时的磁盘快照，模拟进程在下一次复核前崩溃。
        path = Path(self.m.queue.move_path(self.q["key"]))
        add = self.a.usage_add
        def interrupt(rec):
            add(rec)
            self.pending = path.read_bytes()
            raise OSError("中断")
        with patch.object(self.a, "usage_add", side_effect=interrupt):
            self.progress()
        path.write_bytes(self.pending)
        self.assertTrue(self.m.queue.moving(self.q, self.cur)["unsent"])
        self.send.assert_not_called()

    def test_recovery_rechecks_target(self):
        add = self.a.usage_add
        def drain(rec):
            add(rec)
            Path(self.b.p.stopped).touch()
        with patch.object(self.a, "usage_add", side_effect=drain):
            self.progress()
        self.send.assert_not_called()
        self.assert_natural(self.a, self.j)

    def test_restart_expired_before_signal(self):
        self.interrupt_publish()
        restarted = self.hosts.worker(self.a.host)
        q, = restarted.registry()
        with patch.object(self.m.measure, "gpu_table", return_value=[]), patch.object(self.m.common, "alive", return_value=True), \
                patch.object(restarted, "send_signal") as send:
            restarted.adopt(q, self.cur, now=self.now + 31, mono_now=1331)
            job, = restarted.running.values()
            restarted.check_timeouts(self.now + 31, 1331)
            send.assert_not_called()
            self.assert_natural(restarted, job)

    def test_progress_during_final_journal_write(self):
        path = self.m.queue.move_path(self.q["key"])
        write = self.m.common.write
        def advance(p, data):
            write(p, data)
            if p == path and "job_s0" in data and "unsent" not in data:
                with self.log.open("a") as f:
                    f.write("PROGRESS 22/2400\n")
        with patch.object(self.m.common, "write", side_effect=advance):
            self.progress()
        self.send.assert_not_called()
        self.assert_natural(self.a, self.j)

    def test_revoke_and_retry_withdraw_at_finish(self):
        path = self.m.queue.move_path(self.q["key"])
        write = self.m.common.write
        def revoke(p, data):
            if p == path and data == "{}":
                raise OSError("暂时无法撤回")
            write(p, data)
            if p == path:
                self.lease.unlink()
        with patch.object(self.m.common, "write", side_effect=revoke):
            self.progress()
            self.assertTrue(self.m.queue.moving(self.q, self.cur)["unsent"])
            Path(self.m.rc_path(str(self.st), "job_s0", 1)).write_text("0")
            self.a.finish(self.j["key"])
            self.assertIn(self.j["key"], self.a.running)
        self.send.assert_not_called()
        self.a.finish(self.j["key"])
        self.assertTrue((self.st / "job_s0.done").exists())
        self.assertFalse(self.m.queue.refresh_moves(self.q))
        self.assertEqual(self.m.load_jsonl(self.a.p.usage)[-1]["rc"], "0")

    def test_proxy_collects_unsent(self):
        self.interrupt_publish()
        q, = self.b.registry()
        self.b.gone = {self.a.host}
        Path(self.m.rc_path(str(self.st), "job_s0", 1)).write_text("0")
        self.assertEqual(self.b.settle_gone(q, self.cur), "done")
        self.assertTrue((self.st / "job_s0.done").exists())
        self.assertFalse(self.m.queue.refresh_moves(q))
        self.assertEqual(self.m.load_jsonl(self.a.p.usage)[-1]["rc"], "0")

    def test_restart_after_signal_with_exit(self):
        self.progress()
        self.send.assert_called_once()
        Path(self.m.rc_path(str(self.st), "job_s0", 1)).write_text("0")
        restarted = self.hosts.worker(self.a.host)
        q, = restarted.registry()
        with patch.object(self.m.measure, "gpu_table", return_value=[]), patch.object(self.m.common, "alive", return_value=False), \
                patch.object(restarted, "_pgrp_alive", return_value=False):
            restarted.adopt(q, self.cur, now=self.now + 31, mono_now=1331)
        self.assertFalse((self.st / "job_s0.done").exists())
        self.assertTrue(self.m.queue.refresh_moves(q))
        self.assertTrue(self.m.load_jsonl(restarted.p.usage)[-1]["requeued"])

    def test_history_failure_after_signal(self):
        add = self.a.usage_add
        def fail_history(rec):
            if rec.get("kind") == "overrun":
                raise OSError("历史写入失败")
            add(rec)
        with patch.object(self.a, "usage_add", side_effect=fail_history):
            self.progress()
        self.send.assert_called_once_with(self.j, signal.SIGTERM)
        self.assertEqual(self.j["killing"]["kind"], "migrate")
        self.assertTrue(self.m.queue.moving(self.q, self.cur))
        self.assertFalse(self.m.load_jsonl(self.a.p.usage))
        Path(self.m.rc_path(str(self.st), "job_s0", 1)).write_text("0")
        self.a.finish(self.j["key"])
        evidence, result = self.m.load_jsonl(self.a.p.usage)
        self.assertEqual(evidence["kind"], "overrun")
        self.assertTrue(result["requeued"])
        self.assertFalse((self.st / "job_s0.done").exists())

    def test_expired_during_prepare(self):
        add = self.a.usage_add
        def slow(rec):
            add(rec)
            self.hosts.clock.time = lambda: self.now + 31
        with patch.object(self.a, "usage_add", side_effect=slow):
            self.progress()
        self.send.assert_not_called()
        self.assert_natural(self.a, self.j)

    def test_uncertain_signal_survives_expiry(self):
        self.send.side_effect = OSError("中断")
        self.progress()
        self.send.assert_called_once()
        self.a.check_timeouts(self.now + 31, 1331)
        Path(self.m.rc_path(str(self.st), "job_s0", 1)).write_text("0")
        self.a.finish(self.j["key"])
        self.assertFalse((self.st / "job_s0.done").exists())
        self.assertTrue(self.m.load_jsonl(self.a.p.usage)[-1]["requeued"])

    def test_only_pending_and_fair(self):
        self.progress()
        self.a.finish(self.j["key"])
        b = self.b
        q, = b.registry()
        b.reload_hist()
        b.queue_durs([q])
        b.dep_state([q], self.now)
        self.assertEqual(b.dep_block(dict(project="demo", name="next", deps=["job_s0"]), self.now)[0], "wait")
        lane, = b.todo
        self.assertEqual(lane["migrations"]["job_s0"]["state"], "queued")
        _, reqs = b.requests([q], False, pol=b.policy())
        r = next(r for r in reqs if r["name"] == "job_s0")
        b.prep(r, self.now, {})
        self.assertEqual(r["since"], self.j["since"])
        self.assertEqual(r["cmd"], self.cmd)
        self.assertEqual(r["migration"]["state"], "queued")
        self.assertIn("无需重提", self.m.format_status(dict(waiting=[dict(r, why="等卡")])))

    def test_no_step_or_unstable(self):
        for rows in (["无进度"]*6, ["PHASE staging"] + ["PROGRESS %d/2400" % k for k in (1, 6, 11, 16, 21)], ["PROGRESS 1/2400"]*6, ["PROGRESS 1/2400"] + ["其他日志"]*5,
                     ["PROGRESS %d/2400" % k for k in (1, 5, 10, 15, 70, 150)],
                     ["PROGRESS 1/100"] + ["PROGRESS %d/2400" % k for k in (2, 7, 12, 17, 22)],
                     ["PROGRESS 2/2400"] + ["PROGRESS %d/2400" % k for k in (1, 6, 11, 16, 21)]):
            with self.log.open("a") as out:
                runtime.watch(self.j, out)
            self.j.update(equiv_run_s=0, equiv_mono=0)
            self.progress(rows)
            self.send.assert_not_called()

    def test_unavailable(self):
        original = self.status
        lane, = original["shared_lists"]
        changes = [dict(caps=[pure.JOINT_CAP]), dict(t=self.now-300), dict(joint_scope={}),
                   dict(shared_lists=[dict(lane, drain=True)]), dict(shared_lists=[dict(lane, take=False)]),
                   dict(info=gpu_info("b", gpu_name="other")), dict(info=gpu_info("b", total_mb=5000)),
                   dict(disk_gate=dict(on=True)), dict(overrides=[dict(kind="drain")]),
                   dict(shared_lists=[dict(lane, generation=0)])]
        for change in changes:
            with self.subTest(changed=list(change)):
                self.status = dict(original, **change)
                self.save()
                self.reset_progress()
                self.progress()
                self.send.assert_not_called()
        Path(self.b.p.status).unlink()
        self.reset_progress()
        self.progress()
        self.send.assert_not_called()

    def reset_progress(self):
        with self.log.open("a") as out:
            runtime.watch(self.j, out)
        self.j.update(equiv_run_s=0, equiv_mono=0)

    def test_guard_and_identity(self):
        for change in (dict(timeout_min=60), dict(hold=True), dict(pstart=13), dict(attempt=2),
                       dict(generation=0), dict(fenced=True), dict(cmd="changed")):
            old = self.j
            self.j = self.a.running[old["key"]] = dict(old, **change)
            self.reset_progress()
            self.progress()
            self.send.assert_not_called()
            self.j = self.a.running[old["key"]] = old
        self.reset_progress()
        self.lease.unlink()
        self.progress()
        self.send.assert_not_called()

    def test_revoked_or_exempt(self):
        doc = self.m.pure.read_reg(self.b.p.sched)
        state.save_json(Path(self.b.p.sched), dict(doc, allowed_projects=[]))
        self.progress()
        self.send.assert_not_called()
        state.save_json(Path(self.b.p.sched), doc)
        doc = self.m.pure.read_reg(self.a.p.sched)
        doc.update(job_limit_exempt_projects=["demo"])
        doc.update(job_limit_revision=pure.limit_revision(doc))
        state.save_json(Path(self.a.p.sched), doc)
        self.reset_progress()
        self.progress()
        self.send.assert_not_called()

    def test_old_worker(self):
        snap = state.snapshot()
        target = next(h for h in snap["hosts"] if h["id"] == self.b.host)
        target["status"]["caps"].remove(pure.MIGRATE_CAP)
        joint.refresh(snap)
        self.push()
        q, = self.a.registry()
        self.assertIsNone(q["_migration_limits"])
        self.progress()
        self.send.assert_not_called()

    def test_journal_write_error(self):
        with patch.object(self.m.common, "write", side_effect=OSError("写失败")):
            self.progress()
        self.send.assert_not_called()
        self.assertFalse(self.j.get("migration"))
        self.assertFalse(self.m.queue.moving(self.q, self.cur))

    def test_single_running_row(self):
        state.write_atomic(self.path, "job_s0|" + self.cmd + "\n")
        self.status = test_joint_worker.JointWorkerTest.forecast_status(self, self.b, {})
        lane, = self.status["shared_lists"]
        self.assertFalse(lane["take"])
        self.assertTrue(lane["idle_claim"])
        self.assertIsNone(self.status["shared_room"])
        self.progress()
        self.send.assert_called_once()

    def test_lost_claim(self):
        self.m.settle(self.q, self.j["name"], self.j["pid"], self.a.host, 1)
        self.progress()
        self.send.assert_not_called()

    def test_notification_and_projection(self):
        from labmon import overview, records, users
        self.progress()
        row, = self.m.load_jsonl(self.a.p.usage)
        for _ in range(2):
            overview._keep_usage(state.state_dir(), self.a.host, [row], self.now, {})
        wake, = [w for w in records.told(self.now) if w["key"].startswith("job_migrate:")]
        self.assertEqual((wake["projects"], wake["severity"], wake["quiet"]), (["demo"], "info", True))
        self.assertTrue(wake["key"].startswith("job_migrate:"))
        self.assertIn("无需重提", wake["msg"])
        self.assertEqual(self.m.load_jsonl(self.a.p.events)[-1]["severity"], "info")
        job = users._clean_pool_refs(dict(migration=row["migration"]), {"B"})
        self.assertNotIn("from_pool", job["migration"])
        self.assertEqual(job["migration"]["target_pool"], "B")
        payload = overview._hist_payload(dict(id="h", standalone=True), [dict(id="demo")], self.now, allowed={"demo"})
        groups = {}
        pure.add_admit_sample(groups, payload["rows"][0])
        self.assertEqual(pure.admit_minutes(groups, dict(project="demo", name="job_s1")), 2400)

    def test_queue_and_board(self):
        from labmon import api, collect, overview, pool
        import json
        self.progress()
        self.a.finish(self.j["key"])
        hosts = []
        for w, cfg in zip((self.a, self.b), config.active_hosts()):
            w.reload_hist()
            st = test_joint_worker.JointWorkerTest.forecast_status(self, w, {})
            raw = ("\n" + overview.SEP + "\n").join([json.dumps(st), "", "", str(int(self.now)), "", "", "", "", ""])
            entry = overview._host_entry(cfg, raw, None, False, None, state.state_dir(), self.now)
            overview._annotate(entry, cfg, [], {}, {}, self.now)
            hosts.append(entry)
        for p in pool.tick(hosts, [], self.now)["pools"][:2]:
            row = next(r for r in p["queue"]["items"] if r["name"] == "job_s0")
            self.assertEqual(row["migration"]["target_pool"], "B")
        q = dict(root=str(self.root), jobs="jobs.txt", host=pure.DOMAIN, project="demo", home=str(self.home),
                 joint=self.q["joint"], joint_id=self.rid, pool=None)
        work = dict(wst={h["id"]: h for h in hosts}, worker_board_t=1, previous_nofit={}, joint_nofit={})
        job = dict(id="job_s0", status="queued", ngpu=1)
        collect._joint_limits(q, dict(consumers=list(work["wst"])), [job], dict(jobs=[dict(name="job_s0", cmd=self.cmd)]),
                              work, [], self.now)
        self.assertEqual(job["migration"]["state"], "queued")
        snap = dict(hosts=hosts)
        self.enterContext(patch.object(api, "snapshot", return_value=snap))
        self.enterContext(patch.object(queuectl, "_resolve_reg", return_value=q))
        def remote(host, home, op, cfg, **kw):
            return self.m.ops.run_op(op, cfg)
        self.enterContext(patch.object(queuectl, "_run_remote", side_effect=remote))
        queues = queuectl._read_queue_groups(None, "demo", [q], snap, None)
        self.assertIn("无需重提", queuectl._format_ls_queues("demo", queues)["out"])
        result = api._domain_fit([str(self.root), "jobs.txt"], "demo", None)
        self.assertEqual(result["rows"][0]["migration"], job["migration"])
        self.assertIn("无需重提", result["out"])

    def test_clock(self):
        self.j["equiv_rate"] = 0.5
        self.j["use"]["sus_s"] = 60
        for i, step in enumerate([1, 6, 11, 16, 21]):
            with self.log.open("a") as out:
                out.write("PROGRESS %d/2400\n" % step)
            self.a.check_timeouts(self.now, i*600+240)
        self.assertEqual(self.j["migration"]["equiv_run_min"], 21)
        self.assertEqual(self.m.load_jsonl(self.a.p.usage)[0]["migration"]["state"], "stopping")
        self.assertEqual(self.j["migration"]["projected_min"], 2400)


class MoveLifecycleTest(MigrationFixture, MediumTest):
    def setUp(self):
        super().setUp()
        self.prepare()
        self.progress()
        self.a.finish(self.j["key"])
        self.spec = dict(root=str(self.root), jobs=self.path.name, joint_id=self.rid, joint_fences=self.q["_fences"],
                         project=self.q["project"], shared=True)
        self.assertIn("job_s0", self.m.queue.refresh_moves(self.q))

    def edit(self, op, **kw):
        res = self.m.ops.run_op(op, dict(self.spec, **kw), default_worker_home=str(self.home))
        self.assertTrue(res["ok"], res)
        return res

    def test_remove_and_reuse(self):
        self.edit("queue_rm", names=["job_s0"], cascade_after=True)
        self.assertFalse(self.m.queue.refresh_moves(self.q))
        cmd = "true # gpus=2 vram=8 est_min=10"
        self.edit("queue_add", items=[dict(name="job_s0", line="job_s0|" + cmd)])
        q, = self.a.registry()
        r = self.m.queue_req(q, self.m.job_of("job_s0", cmd))
        self.assertNotIn("migration", r)
        self.assertNotIn("_original_since", r)
        self.assertTrue(self.m.load_jsonl(self.a.p.usage)[0]["migration"])
        with patch.object(self.m.common, "load_hist", return_value=[]):
            self.assertEqual(self.m.claim(q, r["name"], self.a.host, self.now)[0], 2)

    def test_cut(self):
        old = self.edit("queue_extract", names=["job_s0"])
        self.assertNotIn("moves", old)
        moves = self.m.queue.refresh_moves(self.q)
        self.assertIn("job_s0", moves)
        cut = self.edit("queue_extract", names=["job_s0"], cut=True, expect=old["lines"])
        self.assertEqual(cut["moves"], moves)
        self.assertFalse(self.m.queue.refresh_moves(self.q))

    def test_restore_only_original_instance_and_missing_rows(self):
        cut = self.edit("queue_extract", names=["job_s0"], cut=True)
        rec = cut["moves"]["job_s0"]
        items = [dict(name="job_s0", line=cut["lines"][0])]
        restore = dict(items=items, restore=True, same_ok=True, moves=cut["moves"])
        for change in (dict(joint="0" * 32), dict(name="job_s1"), dict(project="other")):
            wrong = dict(rec, row=dict(rec["row"], **change))
            cfg = dict(self.spec, **restore)
            cfg["moves"] = {"job_s0": wrong}
            res = self.m.ops.run_op("queue_add", cfg, default_worker_home=str(self.home))
            self.assertEqual(res["code"], 409)
            self.assertNotIn("job_s0|", self.path.read_text())
            self.assertFalse(self.m.queue.refresh_moves(self.q))
        # 同名同正文已重新提交，迟到的写回不能给新行补上旧意图。
        self.edit("queue_add", items=items, moves=cut["moves"])
        self.assertEqual(self.edit("queue_add", **restore)["already"], ["job_s0"])
        self.assertFalse(self.m.queue.refresh_moves(self.q))

    def transfer(self, reject=False):
        dst = self.root / "other.txt"
        dst.write_text("")
        src = dict(self.spec, host="source", home=str(self.home))
        target = dict(root=str(self.root), jobs=dst.name, host="target", home=str(self.home), is_pool=False)
        move = queuectl._QueueMove(None, "demo", src, target, ["job_s0"], None, None)

        def remote(host, home, op, cfg, **kw):
            if host == "target" and op == "queue_add":
                self.assertNotIn("moves", cfg)
                if reject:
                    raise queuectl.QueueError(409, "拒绝写入")
            res = self.m.ops.run_op(op, cfg, default_worker_home=home)
            self.assertTrue(res["ok"], res)
            return res

        with patch.object(queuectl, "_run_remote", side_effect=remote):
            move.limit_spec = {}
            move._transfer(move._preflight({}))
        self.assertEqual(dst.read_text().strip(), "job_s0|" + self.cmd)

    def test_rejected_transfer_restores_move(self):
        path = config.hosts_file()
        path.write_text(path.read_text().replace("max_job_min=120", "max_job_min=3000"))
        joint.refresh(state.snapshot())
        self.push()
        self.assertEqual(self.a.policy()["max_job_min"], 3000)
        q, = self.a.registry()
        before = self.m.queue.refresh_moves(q)
        lines = self.path.read_text()
        self.assertEqual(self.m.claim(q, "job_s0", self.a.host, self.now)[1], "job_too_long")
        with self.assertRaisesRegex(queuectl.QueueError, "写回源清单"):
            self.transfer(reject=True)
        self.assertEqual(self.path.read_text(), lines)
        q, = self.a.registry()
        self.assertEqual(self.m.claim(q, "job_s0", self.a.host, self.now)[1], "job_too_long")
        self.assertEqual(self.m.queue.refresh_moves(q), before)
        req = self.m.queue_req(q, self.m.job_of("job_s0", self.cmd))
        self.assertEqual(req["migration"]["from_pool"], "A")
        self.assertEqual(req["_original_since"], self.now - 1500)

    def test_transfer_and_reuse(self):
        self.transfer()
        self.assertFalse(self.m.queue.refresh_moves(self.q))
        self.edit("queue_add", items=[dict(name="job_s0", line="job_s0|" + self.cmd)])
        q, = self.a.registry()
        req = self.m.queue_req(q, self.m.job_of("job_s0", self.cmd))
        self.assertNotIn("migration", req)
        self.assertNotIn("_original_since", req)

    def test_changed_command(self):
        cmd = "true # gpus=0 est_min=5"
        self.path.write_text("job_s0|" + cmd + "\n")
        q, = self.a.registry()
        self.assertNotIn("migration", self.m.queue_req(q, self.m.job_of("job_s0", cmd)))
        with patch.object(self.m.common, "load_hist", return_value=[]):
            self.assertEqual(self.m.claim(q, "job_s0", self.a.host, self.now)[0], 2)

    def test_original_pool(self):
        path = config.hosts_file()
        initial = path.read_text()
        snap = state.snapshot()
        previous = next(h["status"] for h in snap["hosts"] if h["id"] == self.a.host)
        for limit in (3000, None):
            # 看板依据上一轮上报的限时下发解除凭据，保留真实的授权换代和限时水印检查。
            previous["max_job_min"] = self.a.policy()["max_job_min"]
            state.save_json(state.state_dir() / "snapshot.json", snap)
            path.write_text(initial.replace("max_job_min=120", f"max_job_min={limit}" if limit else ""))
            joint.refresh(snap)
            self.push()
            q, = self.a.registry()
            self.assertGreater(q["generation"], self.q["generation"])
            self.m.list_jobs(q)
            pol = self.a._job_pol = self.a.policy()
            self.assertEqual(pol.get("max_job_min"), limit)
            fh = self.m.FitHost(self.a.host, dict(info=self.a.info, gpu_procs_ok=True), [], {})
            r, e, x = fh.req(q, "job_s0", self.cmd, None)
            if limit is None:
                self.assertIsNone(runtime.guard(pol, r, {}, q))
                self.assertIsNone(self.a._window_policy(q))
                self.assertIsNone(fh.admission(r, x))
                self.a.prep(r, self.now, {})
                self.assertFalse(r["held"])
                self.assertEqual(self.m.claim(q, r["name"], self.a.host, self.now)[0], 2)
                self.assertTrue(self.m.settle(q, r["name"], 0, self.a.host, 2, []))
                continue
            self.assertEqual(runtime.guard(pol, r, {}, q), "job_too_long")
            from labmon.worker.forecast import input as forecast_input
            bindings = {}
            forecast_input._claim_input(q, bindings)
            lane = dict(q, **bindings[q["key"]])
            self.assertEqual(runtime.forecast_block(pol, lane, (), "A")(r), "job_too_long")
            self.assertEqual(self.a._window_policy(q)(self.m.job_of("job_s0", self.cmd)), "job_too_long")
            self.assertIsNone(fh.open(r, e, x, self.now)[0])
            self.assertTrue(fh.queue_block(r, x, self.now))
            self.assertEqual(self.m.claim(q, r["name"], self.a.host, self.now)[1], "job_too_long")
            self.assertEqual(self.m.claim_try(q, r["name"], self.a.host, self.now, recheck=lambda: True)[1], "job_too_long")
            self.a.peer_st = {}
            self.a.prep(r, self.now, {})
            self.a.assign_pool_holds([r], {}, self.now, pol)
            self.assertTrue(r["held"])
            self.assertFalse(r["wait_pool"])
            self.assertNotIn(r["key"], self.a.excl_hold)
        bq, = self.b.registry()
        self.assertEqual(self.m.claim(bq, "job_s0", self.b.host, self.now)[0], 3)
        self.assertTrue(self.m.settle(bq, "job_s0", 0, self.b.host, 3, [(".done", "")]))
        self.assertFalse(self.m.queue.refresh_moves(bq))
