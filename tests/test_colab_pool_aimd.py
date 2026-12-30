"""Colab 池并发探测、回执分类与首轮申请，均用离线合成队列。"""
from __future__ import annotations

from unittest import mock

from labmon import agent as AG
from labmon import colab_cli as CC
from labmon import colab_host as CH
from labmon import colabpool as CP
from labmon import store as DB
from labmon.colab_pool import grab as G
from tests.fixtures import join_colab_pool
from tests.sizes import MediumTest, SmallTest
from tests.test_colab_host import _enqueue_pool_job, _sample, T0, _ident, _seed_pool_env


class ColabClassificationTest(SmallTest):
    def test_classify_hard_new_failures(self):
        for detail, code, kind, expected in [
            ("", 401, "preflight", "auth"), ("", 403, "limited", "auth"),
            ("invalid_grant", None, "", "auth"), ("HTTP 402", None, "", "account_disabled"),
            ("", None, "account_banned", "account_disabled"), ("", None, "billing_disabled", "account_disabled"),
            ("Error: No such option: --invalid", None, "", "config"), ("", None, "forbidden", "forbidden"),
        ]:
            reason = CC.classify_error(detail, command="new", http_code=code, error_kind=kind)
            self.assertEqual(reason, expected)
            self.assertTrue(CC.new_refused(reason))

    def test_generic_allocation_refusal_is_not_an_account_limit(self):
        message = (
            "[colab] Allocation refused (precondition failed). This can mean "
            "too many active sessions, or a temporary usage or capacity "
            "limit for the requested runtime. Run `colab stop` to free up a "
            "session, wait and retry, or try a different accelerator."
        )
        for detail in (message, "TooManyAssignmentsError",
                       "HTTP 412 Too many active sessions or temporary usage limits",
                       "Too many active sessions or insufficient capacity"):
            self.assertEqual(CC.classify_error(detail, command="new"), "capacity", detail)

    def test_session_limit_requires_account_evidence(self):
        for reason in ("TOO MANY Active Sessions", "too many sessions", "Active Session Limit",
                       "maximum number of active sessions", "session limit exceeded"):
            for prefix in ("", "HTTP 412 Precondition Failed: "):
                self.assertEqual(CC.classify_error(prefix + reason, command="new"), "session_cap")
        for reason in ("cannot currently connect to a GPU", "no backend with GPU", "precondition failed", "HTTP 412"):
            self.assertEqual(CC.classify_error(reason, command="new"), "capacity")
        self.assertEqual(CC.classify_error("HTTP 429 too many active sessions", command="new"), "limited")


class ColabTierRetryTest(MediumTest):
    def first(self, order, interval=15):
        self.pid, self.owner, _ = _seed_pool_env(self)
        settings = {"targets": [{"accel": name} for name in order], "interval_s": interval}
        CP.update_colab_grab_settings(self.pid, settings, who=self.owner, t=T0)
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "j0 | echo ok", self.owner)
        return CP.colab_grab_tick(self.pid, t=T0)["pools"][self.pid]["dispatched"][0]

    def fail_503(self, op, at):
        result = {"ok": False, "error_kind": "transient", "http_code": 503}
        rng = mock.Mock()
        rng.randint.side_effect = lambda lo, hi: (lo + hi) // 2
        ack = CP.handle_grab_new_result(self.pid, op["op_id"], result, t=at, rng=rng)
        self.assertEqual(ack["action"], "cooled_503")
        self.assertNotIn("reconcile_op_id", ack)
        AG.provider_record_heartbeat(self.pid, dict(_sample(at), sessions=[]), provider_id="p1", t=at)
        return CP.colab_grab_tick(self.pid, t=at)["pools"][self.pid]["dispatched"]

    def test_503_retries_stay_inside_jitter_bounds(self):
        op = self.first(["T4"], interval=15)
        now = T0
        rng = mock.Mock()
        replies = (dict(error_kind="transient", http_code=503), dict(error_kind="unavailable", error="HTTP 503"),
                   dict(error_kind="transient", error="Colab 暂不可用 (503)"), dict(error="Service Unavailable"))
        for count, base in enumerate((15, 15, 30, 60, 120, 180, 180), 1):
            now += 1
            spread = base * 15 // 100
            delay = base + (spread if count % 2 else -spread)
            rng.randint.return_value = delay
            reply = replies[(count - 1) % len(replies)]
            ack = CP.handle_grab_new_result(self.pid, op["op_id"], reply, t=now, rng=rng)
            replay = CP.handle_grab_new_result(self.pid, op["op_id"], reply, t=now, rng=rng)
            self.assertTrue(replay["idempotent_replay"])
            rng.randint.assert_called_once_with(base - spread, base + spread)
            rng.reset_mock()
            self.assertEqual(ack["action"], "cooled_503")
            view = CP.get_pool_host_view(self.pid, who=self.owner, t=now)["grab"]
            task, = view["tasks"]
            self.assertEqual((task["status"], task["err_count"], task["backoff_stage"]), ("waiting", count, 0))
            self.assertTrue(task["attempt"]["refused"])
            self.assertEqual((view["next_check_at"], view["tier_cool"]["T4:std"]), (now + delay,) * 2)
            now += delay
            AG.provider_record_heartbeat(self.pid, dict(_sample(now - 1), sessions=[]), provider_id="p1", t=now - 1)
            self.assertFalse(CP.colab_grab_tick(self.pid, t=now - 1)["pools"][self.pid]["dispatched"])
            op, = CP.colab_grab_tick(self.pid, t=now)["pools"][self.pid]["dispatched"]
            self.assertEqual(op["task_id"], task["id"])

    def test_fast_503_advances_only_current_retry_and_capacity_resets(self):
        op = self.first(["T4"])
        now = T0
        rng = mock.Mock()
        rng.randint.side_effect = lambda lo, hi: (lo + hi) // 2
        for ms, delay in [(5000, 15), (4999, 30), (5000, 30), (1, 120), (None, 15), (5000, 15), (None, 15), (4999, 30)]:
            now += 6
            reply = dict(http_code=503, assign_ms=ms) if ms is not None else dict(error_kind="capacity_412")
            ack = CP.handle_grab_new_result(self.pid, op["op_id"], reply, t=now, rng=rng)
            self.assertEqual(ack["action"], "cooled_503" if ms is not None else "cooled_412")
            view = CP.get_pool_host_view(self.pid, who=self.owner, t=now)["grab"]
            self.assertEqual(view["next_check_at"], now + delay)
            now += delay
            AG.provider_record_heartbeat(self.pid, dict(_sample(now), sessions=[]), provider_id="p1", t=now)
            op, = CP.colab_grab_tick(self.pid, t=now)["pools"][self.pid]["dispatched"]

    def test_stale_retry_cannot_shorten_active_503_cooldown(self):
        grab = {"tier_cool": {"T4:std": T0 + 180}, "tier_transient_streak": {"503:T4:std": 6}}
        targets = [{"accel": "T4"}]
        G._align_tier_retry(grab, {"attempt": targets[0]}, targets, T0 + 15)
        self.assertEqual(grab["tier_cool"], {"T4:std": T0 + 180})

    def check_round(self, order, duration):
        op = self.first(order)
        seen = [op["accel"]]
        now = T0
        for _ in order:
            now += duration
            dispatched = self.fail_503(op, now)
            op, = dispatched
            seen.append(op["accel"])
        self.assertEqual(seen, order + [order[0]])

    def test_legacy_provider_can_clear_pending_503_after_tier_change(self):
        op = self.first(["L4", "T4"])
        second, = self.fail_503(op, T0 + 2)
        self.assertNotEqual(op["op_id"], second["op_id"])
        sample = dict(_sample(T0 + 3), sessions=[], reconciled=True, pending_create_ids=[op["op_id"], second["op_id"]])
        reply = CP.handle_provider_heartbeat(self.pid, sample, provider_id="p1", t=T0 + 3)
        self.assertEqual(reply["resolved_create_ids"], [op["op_id"]])

    def test_slow_503_three_tiers(self):
        self.check_round(["L4", "A100", "T4"], 35)

    def test_slow_503_four_tiers(self):
        self.check_round(["L4", "A100", "T4", "H100"], 40)

    def test_all_tiers_cooling_waits_for_earliest(self):
        op = self.first(["L4", "A100", "T4"], interval=180)
        for delta in (5, 10):
            op, = self.fail_503(op, T0 + delta)
        self.assertFalse(self.fail_503(op, T0 + 15))
        view = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + 15)["grab"]
        self.assertEqual(min(view["tier_cool"].values()), T0 + 185)
        self.assertEqual(view["next_check_at"], T0 + 185)
        self.assertFalse(CP.colab_grab_tick(self.pid, t=T0 + 184)["pools"][self.pid]["dispatched"])
        AG.provider_record_heartbeat(self.pid, dict(_sample(T0 + 185), sessions=[]), provider_id="p1", t=T0 + 185)
        retry, = CP.colab_grab_tick(self.pid, t=T0 + 185)["pools"][self.pid]["dispatched"]
        self.assertEqual(retry["accel"], "L4")

    def test_all_tiers_503_do_not_block_a_shorter_pool_interval(self):
        op = self.first(["L4", "T4"])
        other, = self.fail_503(op, T0 + 2)
        self.assertEqual(other["accel"], "T4")
        self.assertFalse(self.fail_503(other, T0 + 4))
        view = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + 4)["grab"]
        self.assertEqual(view["next_check_at"], T0 + 17)
        self.assertEqual(view["tier_cool"], {"L4:std": T0 + 17, "T4:std": T0 + 19})
        retry, = CP.colab_grab_tick(self.pid, t=T0 + 17)["pools"][self.pid]["dispatched"]
        self.assertEqual(retry["task_id"], op["task_id"])

    def test_single_tier_503_retries_at_interval(self):
        op = self.first(["A100"])
        self.assertFalse(self.fail_503(op, T0 + 35))
        view = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + 35)["grab"]
        self.assertEqual(view["next_check_at"], T0 + 50)
        self.assertFalse(CP.colab_grab_tick(self.pid, t=T0 + 49)["pools"][self.pid]["dispatched"])
        retry, = CP.colab_grab_tick(self.pid, t=T0 + 50)["pools"][self.pid]["dispatched"]
        self.assertEqual(retry["accel"], "A100")


class ColabConcurrencyTest(MediumTest):
    def setUp(self):
        self.pid, self.owner, self.token = _seed_pool_env(self)
        CP.queue_new(self.owner, "proj-a", self.pid, "jobs.txt", par=5, t=T0)
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", [f"j{i} | echo ok" for i in range(5)], t=T0)

    def config(self, **patch):
        return CP.update_pool_config(self.pid, patch, who=self.owner, t=T0)

    def tick(self, delta):
        AG.provider_record_heartbeat(self.pid, {**_sample(T0 + delta), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + delta)
        return CP.colab_grab_tick(self.pid, t=T0 + delta)["pools"][self.pid]["dispatched"]

    def ack(self, op, delta, **result):
        return CP.handle_grab_new_result(self.pid, op["op_id"], result, t=T0 + delta)

    def view(self, delta=0):
        return CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + delta)["grab"]

    def pool(self):
        return CP.get_pool(self.pid, for_viewer=self.owner)

    def start(self):
        return CP.record_attempt_start(self.pid, "proj-a", "jobs.txt", "j0", host_id="vm-a", t=T0)

    def test_waiting_uses_only_remaining_slots_and_never_counts_as_inflight(self):
        self.config(max_concurrent=2, targets=["T4"])
        self.start()
        op, = self.tick(0)
        self.ack(op, 1, http_code=412)
        for dt in range(2, 10):
            self.assertFalse(self.tick(dt))
        tasks = self.view(10)["tasks"]
        self.assertEqual([(t["id"], t["status"]) for t in tasks], [(op["task_id"], "waiting")])
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 10), T0 + 31)
        self.assertEqual(self.tick(31)[0]["task_id"], op["task_id"])

    def queued_rows(self):
        with DB.colab_read_conn() as conn:
            return [tuple(r) for r in conn.execute("SELECT * FROM colab_jobs WHERE pool_id=? ORDER BY job_id", (self.pid,))]

    def seed_waiting(self, count, **patch):
        with DB.colab_write_tx("模拟升级前积压") as conn:
            ps, state = G._pool_grab(conn.execute(f"{G._POOL_SELECT} WHERE pool_id=?", (self.pid,)).fetchone())
            jobs = G._queue_plan_in_conn(conn, self.pid, now=T0)[:count]
            tasks = [dict(id=str(j["job_id"]), job_id=j["job_id"], rev=1, status="waiting",
                          created_at=T0, targets=j["targets"], submitted_by=j["submitted_by"]) for j in jobs]
            state.update(tasks=list(reversed(tasks)), **patch)
            G._save_grab_in_tx(conn, self.pid, ps, state, T0)
            return [t["id"] for t in tasks]

    def seed_trips(self, *patches, **pool):
        with DB.colab_write_tx("准备历史申请") as conn:
            ps, state = G._pool_grab(conn.execute(f"{G._POOL_SELECT} WHERE pool_id=?", (self.pid,)).fetchone())
            jobs = G._queue_plan_in_conn(conn, self.pid, now=T0)
            tasks = []
            for i, patch in enumerate(patches):
                job = jobs[i % len(jobs)]
                task = dict(id=f"task-{i}", job_id=job["job_id"], rev=2, status="tripped", err_count=3,
                            targets=job["targets"], last_err="保留错误证据", submitted_by=self.owner.name)
                tasks.append({**task, **patch})
            state.update(tasks=tasks, **pool)
            G._save_grab_in_tx(conn, self.pid, ps, state, T0)

    def test_departed_resume_and_tick_only_cancel_confirmed_old_job(self):
        self.seed_trips(dict(job_id=900), dict(job_id=True), dict(job_id="900"), dict(job_id=None),
                        dict(job_id=901, attempt=dict(submit_sent=True)), dict(job_id=902, status="needs_reconcile"),
                        dict(targets=[], target_block_reason="任务已离开队列"), dict(job_id=903, status="paused"),
                        lease_frozen=True, error_streak=7)
        for tid in ("task-0", "task-7"):
            with self.assertRaisesRegex(CP.ColabPoolError, "作业已离开本池队列") as cm:
                CP.control_colab_grab_task(self.pid, "resume", tid, who=self.owner, t=T0 + 1)
            self.assertEqual(cm.exception.code, 409)
        self.assertFalse(self.tick(2))
        result = self.view(2)
        self.assertTrue(result["lease_frozen"])
        self.assertEqual(result["error_streak"], 7)
        self.assertEqual(len(result["tasks"]), 7)
        old, = result["history"]
        self.assertEqual((old["id"], old["status"], old["cancel_reason"]), ("task-0", "cancelled", "job_inactive"))
        self.assertEqual((old["err_count"], old["last_err"], old["done_at"]), (3, "保留错误证据", T0 + 2))
        self.assertFalse(self.tick(3))
        self.assertEqual(self.view(3)["history"], [old])

    def test_real_queue_removal_archives_hard_trip_and_keeps_original_evidence(self):
        op, = self.tick(0)
        self.ack(op, 1, error_kind="forbidden")
        original = self.view(1)["tasks"][0]
        CP.queue_rm(self.owner, "proj-a", self.pid, "jobs.txt", [original["job_name"]], t=T0 + 2)
        with self.assertRaisesRegex(CP.ColabPoolError, "作业已离开本池队列"):
            CP.control_colab_grab_task(self.pid, "resume", original["id"], who=self.owner, t=T0 + 3)
        self.tick(4)
        archived, = self.view(4)["history"]
        self.assertEqual(archived["cancel_reason"], "job_inactive")
        for field in ("id", "attempt", "last_err", "last_reason", "err_count"):
            self.assertEqual(archived[field], original[field])

    def test_mixed_failures_preserve_error_count_without_backoff_or_attention(self):
        self.config(max_concurrent=1, targets=["T4"])
        op, = self.tick(0)
        self.ack(op, 1, http_code=412)
        second, = self.tick(31)
        delay = self.ack(second, 32, http_code=429)["delay_s"]
        third, = self.tick(32 + delay)
        now = 33 + delay
        result = self.ack(third, now, error_kind="preflight")
        self.assertEqual(result["err_count"], 3)
        self.assertFalse(result["tripped"])
        with mock.patch.object(CP.util, "now", return_value=T0 + now):
            pool, = CP.overview_pools_for_user(self.owner)
        self.assertIsNone(pool["grab_attention"])
        self.assertEqual((pool["grab_summary"]["attention"], pool["grab_summary"]["waiting"]), (0, 1))
        self.assertEqual(pool["grab_progress"]["tasks"][0]["backoff_stage"], 0)
        self.assertEqual(pool["grab_progress"]["next_check_at"], T0 + now + 30)
        CP.control_colab_grab_task(self.pid, "pause", third["task_id"], who=self.owner, t=T0 + now + 1)
        self.tick(now + 300)
        task = next(t for t in self.view(now + 300)["tasks"] if t["id"] == third["task_id"])
        self.assertEqual((task["status"], task["last_reason"], task["next_retry_at"]), ("paused", "manual_pause", None))

    def test_legacy_trips_require_queue_and_positive_evidence(self):
        self.seed_trips(dict(last_reason="preflight"), dict(last_reason="reconcile_timeout"),
                        dict(last_err="开卡前检查失败"), dict(last_reason="forbidden"),
                        dict(last_reason="preflight", pause_requested=True), dict(last_reason="preflight", job_id=None),
                        dict(last_reason="transient", attempt=dict(submit_sent=True)),
                        dict(last_reason="preflight", http_code=400), dict(status="paused", last_reason="preflight"))
        self.assertFalse(self.tick(2))
        view = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + 2)
        tasks = view["grab_progress"]["tasks"]
        self.assertEqual([t["status"] for t in tasks], ["waiting"] * 2 + ["tripped"] * 6 + ["paused"])
        self.assertEqual([t["backoff_stage"] for t in tasks], [0] * 9)
        self.assertEqual(tasks[2]["trip_kind"], "unknown")
        self.assertEqual(tasks[3]["trip_kind"], "forbidden")
        self.assertEqual(view["grab"]["next_check_at"], T0 + 32)
        self.assertFalse(self.tick(31))
        self.assertEqual(self.tick(32)[0]["task_id"], "task-0")

    def test_tick_shortens_old_waiting_retries_once_and_obeys_pool_limit(self):
        self.config(max_concurrent=5, targets=["T4"])
        CP.update_colab_grab_settings(self.pid, {"interval_s": 15}, who=self.owner, t=T0)
        old = dict(status="waiting", err_count=14, next_retry_at=T0 + 1800, last_note="连续 14 次未开卡，稍后自动重试")
        reasons = ("capacity_412", "reconcile_timeout", "preflight", "limited_429", "limited")
        self.seed_trips(*(dict(old, last_reason=r) for r in reasons),
                        next_check_at=T0 + 1800, rate_limit_until=T0 + 60)
        self.assertFalse(self.tick(1))
        progress = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + 1)["grab_progress"]
        self.assertEqual(progress["next_check_at"], T0 + 60)
        tasks = progress["tasks"]
        self.assertEqual([t["backoff_stage"] for t in tasks], [0, 0, 0, 3, 3])
        for task in tasks[:3]:
            self.assertLessEqual(task["next_retry_at"] or 0, T0 + 16)
            self.assertIn("按巡检间隔重试", task["last_note"])
            self.assertEqual(task["err_count"], 14)
        for task in tasks[3:]:
            self.assertEqual((task["next_retry_at"], task["last_note"]), (T0 + 1800, old["last_note"]))
        saved = CP.get_provider_state(self.owner.name)["grab"]
        with mock.patch.object(G, "_save_grab_in_tx", wraps=G._save_grab_in_tx) as save:
            self.assertFalse(CP.colab_grab_tick(self.pid, t=T0 + 2)["pools"][self.pid]["dispatched"])
            save.assert_not_called()
        self.assertEqual(CP.get_provider_state(self.owner.name)["grab"], saved)
        self.assertFalse(self.tick(59))
        self.assertEqual(self.tick(60)[0]["task_id"], "task-0")

    def test_upgrade_releases_reconciled_transient_but_preserves_429(self):
        self.config(max_concurrent=1, targets=["T4"])
        CP.update_colab_grab_settings(self.pid, {"interval_s": 15}, who=self.owner, t=T0)
        old = dict(status="waiting", last_reason="reconcile_transient", err_count=0, backoff_stage=3, next_retry_at=T0 + 1800,
                   attempt=dict(reconcile_found=False, failure_kind="transient", failure_http_code="503", accel="T4"))
        self.seed_trips(old, next_check_at=T0 + 1800, tier_cool={"T4:std": T0 + 90})
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 1), T0 + 1)
        self.assertFalse(self.tick(1))
        task = self.view(1)["tasks"][0]
        self.assertEqual((task["backoff_stage"], task["next_retry_at"]), (0, T0 + 16))
        self.assertEqual(self.tick(16)[0]["task_id"], "task-0")
        self.assertFalse(G.needs_shorter_retry(dict(old, http_code=429), T0 + 16))

    def test_upgrade_wakes_old_capacity_without_manual_resume(self):
        self.config(max_concurrent=1, targets=["T4"])
        CP.update_colab_grab_settings(self.pid, {"interval_s": 15}, who=self.owner, t=T0)
        self.seed_trips(dict(status="waiting", last_reason="capacity_412", err_count=14, next_retry_at=T0 + 1800),
                        next_check_at=T0 + 1800, tier_cool={"T4:std": T0 + 30})
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 1), T0 + 1)
        self.assertFalse(self.tick(1))
        self.assertEqual(self.view(1)["next_check_at"], T0 + 16)
        self.assertFalse(self.tick(15))
        op, = self.tick(16)
        self.assertEqual(op["task_id"], "task-0")
        self.ack(op, 17, http_code=412)
        self.assertEqual(self.view(17)["next_check_at"], T0 + 32)

    def test_upgrade_skips_paused_hard_and_unsettled_requests(self):
        old = dict(status="waiting", err_count=5, last_reason="capacity", next_retry_at=T0 + 1800, last_note="保留")
        self.seed_trips(dict(old, status="paused"), dict(old, status="tripped", last_reason="forbidden"),
                        dict(old, http_code=401), dict(old, pause_requested=True),
                        dict(old, attempt=dict(submit_sent=True)), next_check_at=T0 + 1800)
        self.assertFalse(self.tick(1))
        tasks = self.view(1)["tasks"]
        self.assertEqual([t["status"] for t in tasks], ["paused", "tripped"] + ["waiting"] * 3)
        for task in tasks:
            self.assertEqual((task["next_retry_at"], task["last_note"]), (T0 + 1800, "保留"))

    def test_upgrade_ignores_non_waiting_and_unconfirmed_requests(self):
        old = dict(status="waiting", last_reason="capacity_412", err_count=5, next_retry_at=T0 + 1800)
        for status in ("done", "expired", "cancelled", "running", "submitting", "needs_reconcile", "paused", "tripped"):
            task = dict(old, status=status)
            self.assertFalse(G.needs_shorter_retry(task, T0 + 15), status)
        for reason in G.HARD_REASONS:
            self.assertFalse(G.needs_shorter_retry(dict(old, last_reason=reason), T0 + 15), reason)
        lost = dict(old, last_reason="reconcile_lost")
        self.assertFalse(G.needs_shorter_retry(lost, T0 + 15))
        lost["attempt"] = dict(reconcile_found=False, failure_kind="lost")
        self.assertTrue(G.needs_shorter_retry(lost, T0 + 15))
        for patch in (dict(cancel_requested=True), dict(http_code=429), dict(next_retry_at=T0 + 12)):
            self.assertFalse(G.needs_shorter_retry(dict(old, **patch), T0 + 15))

    def test_submit_timeout_requires_confirmation_before_periodic_retry(self):
        self.config(max_concurrent=1, targets=["T4"])
        CP.update_colab_grab_settings(self.pid, {"interval_s": 15}, who=self.owner, t=T0)
        op, = self.tick(0)
        dt = 0
        for count in range(1, 4):
            dt += CP.GRAB_SUBMIT_TIMEOUT_S
            self.assertFalse(self.tick(dt))
            task, = self.view(dt)["tasks"]
            self.assertEqual((task["last_reason"], task["status"]), ("submit_timeout", "needs_reconcile"))
            dt += 1
            CP.handle_provider_heartbeat(self.pid, dict(_sample(T0 + dt), sessions=[], reconciled=True),
                                         provider_id="p1", t=T0 + dt)
            progress = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + dt)["grab_progress"]
            task, = progress["tasks"]
            self.assertEqual((task["status"], task["backoff_stage"], task["err_count"]), ("waiting", 0, count))
            self.assertEqual(progress["next_check_at"], T0 + dt + 15)
            self.assertFalse(self.tick(dt + 14))
            dt += 15
            retry, = self.tick(dt)
            self.assertEqual(retry["task_id"], op["task_id"])

    def test_denylist_blocks_other_jobs_until_owner_resumes(self):
        self.config(max_concurrent=3, targets=["T4"])
        op, = self.tick(0)
        with mock.patch.object(G, "_notify_colab_grab") as send:
            for n, evidence in enumerate((dict(error="DeNyLiStEd"), dict(outcome=5)), 1):
                at = 4000 * n
                ack = self.ack(op, at, http_code=503, error_kind="transient", **evidence)
                self.assertEqual(ack["action"], "tripped")
                self.assertFalse(self.tick(at + 3600))
                with mock.patch.object(CP.util, "now", return_value=T0 + at + 3600):
                    view, = CP.overview_pools_for_user(self.owner)
                self.assertTrue(view["grab_attention"]["account_blocked"])
                self.assertIn("黑名单", view["grab_attention"]["msg"])
                self.assertIsNone(view["grab_progress"]["next_check_at"])
                CP.control_colab_grab_task(self.pid, "resume", op["task_id"], who=self.owner, t=T0 + at + 3601)
                op, = self.tick(at + 3632)
            self.assertEqual(send.call_count, 2)

    def test_hard_failures_require_owner_action(self):
        CP.queue_rm(self.owner, "proj-a", self.pid, "jobs.txt", [f"j{i}" for i in range(1, 5)], t=T0)
        self.config(max_concurrent=1, targets=["T4"])
        op, = self.tick(0)
        with mock.patch.object(G, "_notify_colab_grab") as send:
            for now, reason in enumerate(("auth", "account_disabled", "forbidden", "config"), 1):
                at = now * 100
                self.assertTrue(self.ack(op, at, error_kind=reason)["tripped"])
                task, = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + at)["grab_progress"]["tasks"]
                self.assertEqual((task["status"], task["trip_kind"], task["backoff_stage"]), ("tripped", reason, 0))
                self.assertIn("请池主", task["last_err"])
                self.assertFalse(self.tick(at + 1))
                CP.control_colab_grab_task(self.pid, "resume", task["id"], who=self.owner, t=T0 + at + 2)
                op, = self.tick(at + 32)
            self.assertEqual(send.call_count, 4)
        self.ack(op, 433, error_kind="ineligible_400")
        task, = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + 433)["grab_progress"]["tasks"]
        self.assertEqual((task["status"], task["trip_kind"], task["backoff_stage"]), ("paused", "ineligible_400", 0))
        self.assertIn("无订阅资格", task["last_note"])

    def test_old_auth_evidence_overrides_transient_and_paused_job_does_not_restart(self):
        self.seed_trips(dict(last_reason="preflight", http_code=401, expires_at=T0 + 1),
                        dict(status="paused", expires_at=T0 + 1))
        self.assertFalse(self.tick(300))
        view = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + 300)
        self.assertEqual([t["trip_kind"] for t in view["grab_progress"]["tasks"]], ["auth", "paused"])
        self.assertIsNone(view["grab_progress"]["next_check_at"])

    def test_backoff_is_not_cancelled_by_capacity_shrink(self):
        self.config(max_concurrent=1, targets=["T4"])
        self.seed_trips(dict(last_reason="limited"))
        self.assertFalse(self.tick(1))
        with DB.colab_read_conn() as conn:
            state = CP.get_provider_state(self.owner.name)["grab"]
            _, changes = G._plan_enqueue(conn, self.pid, state, [{"accel": "T4"}], T0 + 2, 1, 1, {}, None)
        change, = changes
        self.assertTrue(change.parked)
        self.assertFalse(change.cancel)
        change.apply(T0 + 2)
        self.assertEqual(change.task["next_retry_at"], T0 + 301)

    def test_mixed_attention_and_reconcile_title(self):
        self.seed_trips(dict(last_reason="forbidden"), dict(last_reason="limited_429"), dict(status="waiting", err_count=0),
                        dict(status="needs_reconcile", last_reason="anonymous_endpoint", attempt=dict(op_id="sample")))
        self.assertFalse(self.tick(1))
        member = _ident("bob")
        join_colab_pool(self.pid, member.name, who=self.owner, t=T0 + 1)
        with mock.patch.object(CP.util, "now", return_value=T0 + 2):
            for viewer in (member, self.owner):
                pool = next(p for p in CP.overview_pools_for_user(viewer) if p["pool_id"] == self.pid)
                att = pool["grab_attention"]
                self.assertTrue(att["tripped"] and att["needs_reconcile"])
                self.assertEqual((att["tripped_count"], att["waiting_count"], att["auto_backoff_count"]), (1, 2, 1))
                self.assertEqual(att["title"], "部分抢卡任务已暂停，有实例需确认")
                self.assertEqual(pool["grab_summary"]["attention"], 2)
                self.assertIsNone(pool["grab_progress"]["next_check_at"])
                if viewer is member:
                    self.assertNotIn("保留错误证据", att["msg"])

    def test_hard_trip_has_no_retry_even_with_stale_countdown(self):
        self.seed_trips(*[dict(last_reason="forbidden") for _ in range(5)], next_check_at=T0 + 100,
                        rate_limit_until=T0 + 200)
        self.assertIsNone(self.view(1)["next_check_at"])
        self.assertIsNone(CP.next_colab_grab_due_at(T0 + 1))
        self.assertFalse(self.tick(2))
        self.assertIsNone(CP.get_provider_state(self.owner.name)["grab"]["next_check_at"])
        with mock.patch.object(CP.util, "now", return_value=T0 + 3):
            att = CP.overview_pools_for_user(self.owner)[0]["grab_attention"]
        self.assertEqual((att["title"], att["tripped_count"], att["waiting_count"]), ("自动抢卡已暂停", 5, 0))

    def test_account_failure_defers_other_jobs_until_explicit_resume(self):
        first, second = self.tick(0)[0], self.tick(1)[0]
        self.assertTrue(self.ack(first, 2, http_code=401)["tripped"])
        self.assertFalse(self.tick(3600))
        self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=T0 + 3600)["commands"])
        view = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + 3600)["grab_progress"]
        self.assertIsNone(view["next_check_at"])
        self.assertEqual(view["tasks"][0]["trip_kind"], "auth")
        self.assertEqual(view["tasks"][1]["id"], second["task_id"])
        CP.update_colab_grab_settings(self.pid, {"unfreeze": True}, who=self.owner, t=T0 + 3601)
        self.assertFalse(self.tick(3602))
        CP.control_colab_grab_task(self.pid, "resume", first["task_id"], who=self.owner, t=T0 + 3603)
        self.assertTrue(self.tick(3800))

    def test_probe_respects_limit_cooldown_and_expiry(self):
        self.config(max_concurrent=1, targets=["T4"])
        self.seed_trips(dict(last_reason="limited_429", expires_at=T0 + 500), tier_cool={"T4:std": T0 + 420},
                        rate_limit_until=T0 + 350)
        self.assertFalse(self.tick(1))
        self.assertEqual(self.view(1)["next_check_at"], T0 + 420)
        self.assertFalse(self.tick(350))
        self.assertFalse(self.tick(419))
        op, = self.tick(420)
        self.ack(op, 421, http_code=429)
        task, = self.view(421)["tasks"]
        self.assertEqual(task["next_retry_at"], T0 + 1321)
        self.assertIsNone(self.view(421)["next_check_at"])
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 421), T0 + 500)
        self.tick(500)
        self.assertEqual(self.view(500)["history"][0]["status"], "expired")

    def test_thousand_ticks_preserve_five_intents(self):
        self.config(max_concurrent=5, targets=["T4"])
        ids = self.seed_waiting(5, tier_cool={"T4:std": T0 + 2000})
        # 固定一份在线快照，在隔离事务内连续运行节拍前后两段。
        with DB.colab_write_tx("连续巡检") as conn:
            row = conn.execute(f"{G._POOL_SELECT} WHERE pool_id=?", (self.pid,)).fetchone()
            _, state = G._pool_grab(row)
            targets = G._pool_effective_targets(row, state)
            status = AG.provider_status(self.pid, t=T0)
            for delta in range(1000):
                result = {"dispatched": []}
                context = G._QueueRound()
                _, occupied = G._tick_pool_timeouts_and_absorb_in_tx(
                    conn, self.pid, row[1], 5, row[8], targets, state, status, T0 + delta,
                    board_jobs={}, events=[], pool_res=result, context=context)
                G._tick_pool_dispatch_new_in_tx(conn, self.pid, row[1], 5, targets, state, pstat=status,
                    prov_online=True, occupied=occupied, board_jobs={}, now=T0 + delta, pool_res=result, context=context)
                self.assertFalse(result["dispatched"])
                self.assertCountEqual([t["id"] for t in state["tasks"] if t["status"] == "waiting"], ids)
                self.assertEqual(len(state["tasks"]), 5)

    def test_par_recovers_without_losing_backoff(self):
        self.config(max_concurrent=5, targets=["T4"])
        CP.queue_par(self.owner, "proj-a", self.pid, "jobs.txt", 1, t=T0)
        ids = self.seed_waiting(5)
        with DB.colab_write_tx("设置队尾退避") as conn:
            ps, state = G._pool_grab(conn.execute(f"{G._POOL_SELECT} WHERE pool_id=?", (self.pid,)).fetchone())
            counters = dict(try_count=2, err_count=1, expires_at=T0 + 500, next_retry_at=T0 + 300)
            state["tasks"][0].update(counters)
            G._save_grab_in_tx(conn, self.pid, ps, state, T0)
        _enqueue_pool_job(self.pid, "proj-a", "other.txt", "cpu | echo ok # gpu=CPU", self.owner, t=T0 + 1)
        for delta in (0, 61, 122):
            first, = self.tick(delta)
            self.assertEqual(first["task_id"], ids[0])
            if delta:
                self.assertFalse(self.tick(delta + 1))
            other, = self.tick(delta + 30)
            self.assertEqual(other["accel"], "CPU")
            self.assertFalse(self.tick(delta + 31))
            view = self.view(delta + 31)
            self.assertFalse(view["history"])
            by_id = {t["id"]: t for t in view["tasks"]}
            self.assertTrue(set(ids) <= by_id.keys())
            tail = by_id[ids[-1]]
            self.assertEqual(tail["wait_reason"], "queue_blocked")
            self.assertEqual({k: tail[k] for k in counters}, counters)
            self.ack(first, delta + 31, http_code=412)
            self.ack(other, delta + 31, http_code=412)

    def test_cooling_bypass_recovers_same_ids_and_countdown(self):
        self.config(max_concurrent=1, targets=["T4"])
        initial, = self.tick(0)
        self.ack(initial, 1, http_code=412)
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["cpu | echo ok # gpu=CPU"], t=T0 + 2)
        ids = {"T4": initial["task_id"]}
        for delta, accel in ((2, "CPU"), (31, "T4"), (33, "CPU"), (62, "T4")):
            before = CP.get_provider_state(self.owner.name)["grab"]
            self.assertEqual(CP.next_colab_grab_due_at(T0 + delta), T0 + delta)
            self.assertEqual(self.view(delta)["next_check_at"], T0 + delta)
            self.assertEqual(CP.get_provider_state(self.owner.name)["grab"], before)
            op, = self.tick(delta)
            self.assertEqual(op["accel"], accel)
            self.assertEqual(op["task_id"], ids.setdefault(accel, op["task_id"]))
            self.assertFalse(self.tick(delta + 1))
            self.ack(op, delta + 1, http_code=412)
            self.assertFalse(self.view(delta + 1)["history"])
        self.assertCountEqual([t["id"] for t in self.view(63)["tasks"]], ids.values())

    def test_shrink_and_restore_five_slots(self):
        self.config(max_concurrent=5, targets=["T4"])
        ids = self.seed_waiting(5, tier_cool={"T4:std": T0 + 200})
        before = self.queued_rows()
        self.config(max_concurrent=2)
        for delta in (1, 2, 3):
            self.assertFalse(self.tick(delta))
        view = self.view(3)
        self.assertCountEqual([t["id"] for t in view["tasks"]], ids[:2])
        self.assertCountEqual([t["id"] for t in view["history"]], ids[2:])
        for task in view["history"]:
            self.assertEqual(task["cancel_reason"], "capacity_shrink")
            self.assertEqual((task["max_c"], task["occupied"], task["keep"]), (2, 0, 2))
            self.assertGreater(task["old_rank"], 2)
            self.assertIsNone(task["new_rank"])
        self.config(max_concurrent=5)
        for delta in (4, 5, 6):
            self.assertFalse(self.tick(delta))
        self.assertCountEqual([str(t["job_id"]) for t in self.view(6)["tasks"]], ids)
        self.assertEqual(len(self.view(6)["history"]), 3)
        self.assertEqual(self.queued_rows(), before)

    def test_only_real_priority_change_preempts(self):
        self.config(max_concurrent=1)
        old, = self.seed_waiting(1)
        with DB.colab_read_conn() as conn:
            _, state = G._pool_grab(conn.execute(f"{G._POOL_SELECT} WHERE pool_id=?", (self.pid,)).fetchone())
            self.assertEqual(G._plan_enqueue(conn, self.pid, state, state["targets"], T0, 0, 1, {}, None), (None, []))
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["front | echo ok"], before="j0", t=T0 + 1)
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 1), T0 + 1)
        op, = self.tick(1)
        self.assertNotEqual(old, op["task_id"])
        cancelled, = self.view(1)["history"]
        self.assertEqual((cancelled["id"], cancelled["cancel_reason"]), (old, "fair_preempted"))
        self.assertEqual((cancelled["old_rank"], cancelled["new_rank"]), (2, 1))

    def test_old_noise_collapses_before_projection_and_save(self):
        import json
        from labmon.colab_pool import model
        from labmon.colab_pool.grab_history import LEGACY_NOTE

        ids = self.seed_waiting(5)
        with DB.colab_write_tx("模拟升级前历史") as conn:
            ps, state = G._pool_grab(conn.execute(f"{G._POOL_SELECT} WHERE pool_id=?", (self.pid,)).fetchone())
            state["tasks"].append(dict(id="ok", status="done", done_at=T0))
            state["tasks"].extend(dict(id=f"old{i}", job_id=1, submitted_by=self.owner.name, status="cancelled", last_note=LEGACY_NOTE,
                                       done_at=T0 + i + 1) for i in reversed(range(99)))
            ps["grab"] = state
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(ps), self.pid))
        latest, success = self.view()["history"]
        self.assertEqual((latest["id"], latest["collapse_count"], success["id"]), ("old98", 99, "ok"))
        progress = CP.overview_pools_for_user(self.owner)[0]["grab_progress"]
        self.assertNotIn("history", progress)
        self.assertEqual(progress["history_count"], 2)
        self.assertCountEqual([t["id"] for t in progress["tasks"]], ids)
        # 终态动作与关注信息只在查看时生成，压缩历史不能把它们写回池状态。
        actions = latest["actions"]
        self.assertEqual(set(actions), {"resume", "pause", "cancel", "reconcile", "try_now"})
        for op, action in actions.items():
            self.assertEqual(action, dict(allowed=False, visible=False, confirm=op in ("pause", "cancel"), reason=action["reason"]))
            self.assertTrue(action["reason"])
        projected = dict(attention=dict(required=False, reason=None), terminal=True, submit_sent=False,
                         reconciling_quiet=False, backoff_stage=0, trip_kind=None, try_count=0, actions=actions)
        for _ in range(3):
            model._trim_colab_grab_tasks(state)
            self.assertEqual(len(state["tasks"]), 7)
            self.assertTrue(projected.keys().isdisjoint(state["tasks"][-1]))
            self.assertEqual(state["tasks"][-1] | projected, latest)
        self.tick(1)
        self.assertEqual(len(CP.get_provider_state(self.owner.name)["grab"]["tasks"]), 7)

    def test_history_separates_reasons_and_preserves_operation_references(self):
        from labmon.colab_pool import model

        def yielded(name, **extra):
            return dict(id=name, job_id=1, status="cancelled", cancel_reason="capacity_shrink", **extra)

        records = [yielded("old", attempt=dict(op_id="old", refused=True)), yielded("new"),
                   yielded("pending", attempt=dict(op_id="pending", submit_sent=True)),
                   yielded("outbox", attempt=dict(op_id="outbox", refused=True)),
                   dict(yielded("fair"), cancel_reason="fair_preempted"),
                   dict(yielded("other"), job_id=2)]
        records.extend(dict(id=st, job_id=1, status=st) for st in ("cancelled", "failed", "expired", "done"))
        state = dict(tasks=records, pending_outbox=[dict(op_id="outbox")], warm_cards={}, processed_ops={"old": {}})
        model._trim_colab_grab_tasks(state)
        self.assertCountEqual([t["id"] for t in state["tasks"]], [t["id"] for t in records[1:]])
        self.assertEqual(state["tasks"][0]["collapse_count"], 2)
        state["tasks"].extend(dict(id=str(i), status="done", done_at=T0 + i) for i in range(100))
        model._trim_colab_grab_tasks(state)
        self.assertEqual(len(state["tasks"]), 100)
        self.assertEqual(G._resolved_create_ids(state, ["old", "pending", "outbox"]), ["old", "pending", "outbox"])

    def test_empty_window_forecasts_cooldown_and_limit(self):
        import random

        self.config(max_concurrent=1, targets=["T4"])
        self.seed_waiting(0, tier_cool={"T4:std": T0 + 30})
        self.assertEqual(self.view(1)["next_check_at"], T0 + 30)
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 1), T0 + 30)
        self.assertFalse(self.tick(1))
        first, = self.tick(30)
        reply = CP.handle_grab_new_result(self.pid, first["op_id"], {"http_code": 429}, t=T0 + 31, rng=random.Random(7))
        until = 31 + reply["delay_s"]
        self.assertEqual(self.view(32)["next_check_at"], T0 + until)
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 32), T0 + until)
        self.assertFalse(self.tick(until - 1))
        self.assertEqual(self.tick(until)[0]["task_id"], first["task_id"])

    def test_only_mismatching_idle_models_are_explained(self):
        self.config(targets=["T4"])
        state = CP.get_provider_state(self.owner.name)["grab"]
        with DB.colab_read_conn() as conn:
            for models, expected in (([], False), (["L4"], True), (["L4", "T4"], False)):
                state["warm_cards"] = {m: dict(state="warm_idle", accel=m) for m in models}
                rows, _, _ = CP._pool_waiting_preview(conn, self.pid, "测试池", state, viewer=self.owner, now=T0)
                self.assertEqual(rows[0]["eta_state"], "waiting_grab")
                self.assertEqual(bool(rows[0].get("idle_model_mismatch")), expected)
                self.assertEqual("型号不符" in rows[0]["why"], expected)

    def test_legacy_backlog_keeps_fair_front_and_requeues_after_capacity_returns(self):
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", [f"x{i} | echo ok" for i in range(6)], t=T0)
        self.config(max_concurrent=3)
        self.start()
        ids = self.seed_waiting(10)
        self.assertEqual(len(ids), 10)
        before = self.queued_rows()
        CP.colab_grab_tick(self.pid, t=T0 + 130)
        with DB.colab_read_conn() as conn:
            _, state = G._pool_grab(conn.execute(f"{G._POOL_SELECT} WHERE pool_id=?", (self.pid,)).fetchone())
        self.assertFalse(state.get("suppressed_jobs"))
        kept = [t["id"] for t in state["tasks"] if t["status"] == "waiting"]
        self.assertCountEqual(kept, ids[:2])
        trimmed = [t for t in state["tasks"] if t["status"] == "cancelled"]
        self.assertCountEqual([t["id"] for t in trimmed], ids[2:])
        for t in trimmed:
            self.assertEqual((t["done_at"], t["updated_at"], t["rev"]), (T0 + 130, T0 + 130, 2))
            self.assertIn("并发", t["last_note"])
        self.assertEqual(self.queued_rows(), before)
        self.config(max_concurrent=4)
        CP.colab_grab_tick(self.pid, t=T0 + 131)
        self.assertCountEqual([str(t["job_id"]) for t in self.view(131)["tasks"]], ids[:3])

    def test_shrinking_trims_tail_before_dispatch(self):
        for dt in range(130, 133):
            self.assertFalse(CP.colab_grab_tick(self.pid, t=T0 + dt)["pools"][self.pid]["dispatched"])
        original = [t["id"] for t in self.view(133)["tasks"]]
        self.assertEqual(len(original), 3)
        self.config(max_concurrent=1)
        dispatched, = self.tick(134)
        self.assertEqual(dispatched["task_id"], original[0])
        self.assertEqual([t["id"] for t in self.view(134)["tasks"]], original[:1])
        self.assertCountEqual([t["id"] for t in self.view(134)["history"]], original[1:])
        self.assertFalse(self.tick(135))
        self.assertIsNone(CP.next_colab_grab_due_at(T0 + 135))

    def test_trim_protects_manual_sent_frozen_and_inflight(self):
        tasks = [dict(id=str(i), job_id=i, status="waiting") for i in range(8)]
        tasks[0]["job_id"] = None
        tasks[1]["attempt"] = dict(submit_sent=True)
        tasks[2]["status"] = "submitting"
        tasks[3]["status"] = "paused"
        tasks[4]["status"] = "tripped"
        tasks[7]["attempt"] = dict(submit_sent=True, refused=True)
        state = dict(tasks=tasks)
        plan = [dict(job_id=i, eligible=True, fair_rank=i, targets=[{"accel": "T4"}]) for i in range(1, 8)]

        def trim(occupied):
            return G._plan_enqueue(None, self.pid, state, [], T0, occupied, 4, {}, None, plan=plan)[1]

        self.assertFalse(trim(None))
        state["lease_frozen"] = True
        self.assertFalse(trim(1))
        state["lease_frozen"] = False
        tasks[2]["status"] = "needs_reconcile"
        self.assertFalse(trim(1))
        tasks[2]["status"] = "submitting"
        with DB.colab_read_conn() as conn:
            occupied = G._occupied_pool_slots_in_conn(conn, self.pid, state, T0)
        self.assertEqual(occupied, 1)
        changes = trim(occupied)
        self.assertCountEqual([c.task for c in changes], tasks[6:])
        self.assertTrue(all(c.reason == "capacity_shrink" for c in changes))

    def test_shrinking_keeps_retry_deadline_when_all_tiers_cool(self):
        self.config(max_concurrent=1, targets=["T4"])
        ids = self.seed_waiting(4, tier_cool={"T4:std": T0 + 30}, next_check_at=T0 + 200)
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 2), T0 + 30)
        self.assertFalse(self.tick(2))
        view = self.view(2)
        self.assertEqual([t["id"] for t in view["tasks"]], ids[:1])
        self.assertEqual(view["next_check_at"], T0 + 30)
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 3), T0 + 30)
        self.assertEqual(self.tick(30)[0]["task_id"], ids[0])

    def test_shrinking_keeps_ready_tail_over_cooling_front(self):
        self.config(max_concurrent=1, targets=["T4"])
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["cpu | echo ok # gpu=CPU"], t=T0)
        ids = self.seed_waiting(6, tier_cool={"T4:std": T0 + 30})
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 2), T0 + 2)
        self.assertEqual(self.view(2)["next_check_at"], T0 + 2)
        self.assertEqual(self.tick(2)[0]["task_id"], ids[-1])

    def test_only_rate_limits_extend_retries_and_protect_the_pool(self):
        self.config(max_concurrent=1, targets=["T4"])
        op, = self.tick(0)
        tid = op["task_id"]
        dt = 0
        with mock.patch.object(G, "_notify_colab_grab") as send:
            for count, delay in enumerate((0, 0, 300, 900, 1800, 1800), 1):
                dt += 1
                failure = (dict(http_code=429), dict(error_kind="limited"), dict(error_kind="limited_429"))
                result = self.ack(op, dt, **failure[(count - 1) % 3])
                self.assertEqual((result["action"], result["streak"]), ("backoff_429", count))
                base = min(60 * 2 ** (count - 1), 900)
                self.assertTrue(base <= result["delay_s"] <= min(900, base * 1.25))
                view = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + dt)
                task, = view["grab_progress"]["tasks"]
                self.assertEqual((task["id"], task["status"], task["err_count"]), (tid, "waiting", count))
                self.assertEqual((task["backoff_stage"], task["trip_kind"]), (min(max(count - 2, 0), 3), None))
                self.assertEqual(view["grab"]["rate_limit_until"], T0 + dt + result["delay_s"])
                dt += max(delay, result["delay_s"])
                self.assertEqual(task["next_retry_at"], T0 + dt)
                self.assertEqual(CP.next_colab_grab_due_at(task["updated_at"]), T0 + dt)
                self.assertEqual(view["grab"]["next_check_at"], T0 + dt)
                with self.assertRaisesRegex(CP.ColabPoolError, "退避" if delay else "限流"):
                    CP.control_colab_grab_task(self.pid, "try_now", tid, who=self.owner, t=task["updated_at"])
                self.assertFalse(self.tick(dt - 1))
                op, = self.tick(dt)
                self.assertEqual(op["task_id"], tid)
            send.assert_not_called()
        self.assertEqual(self.ack(op, dt + 1, ok=True)["action"], "launched")
        done, = self.view(dt + 1)["history"]
        self.assertEqual((done["err_count"], done["next_retry_at"], done["last_err"]), (0, None, None))

    def test_capacity_retries_fourteen_times_per_alias_at_pool_interval(self):
        self.config(max_concurrent=1, targets=["T4"])
        CP.update_colab_grab_settings(self.pid, {"interval_s": 15}, who=self.owner, t=T0)
        op, = self.tick(0)
        tid = op["task_id"]
        dt = 0
        for count in range(1, 29):
            reason = "capacity" if count <= 14 else "capacity_412"
            dt += 1
            self.assertEqual(self.ack(op, dt, error_kind=reason)["action"], "cooled_412")
            view = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + dt)["grab_progress"]
            task, = view["tasks"]
            self.assertEqual((task["status"], task["backoff_stage"], task["err_count"]), ("waiting", 0, count))
            self.assertIsNone(task["next_retry_at"])
            self.assertIn("15 秒", task["last_note"])
            self.assertNotIn("自动退避重试中", task["last_note"])
            self.assertEqual(view["tier_cool"], {"T4:std": T0 + dt + 15})
            self.assertEqual(view["next_check_at"], T0 + dt + 15)
            self.assertEqual(CP.next_colab_grab_due_at(T0 + dt), T0 + dt + 15)
            dt += 15
            self.assertFalse(self.tick(dt - 1))
            op, = self.tick(dt)
            self.assertEqual(op["task_id"], tid)
        # 前面的满卡次数不能把首次限流推到最高档。
        reply = self.ack(op, dt + 1, http_code=429)
        self.assertEqual(self.view(dt + 1)["tasks"][0]["next_retry_at"], T0 + dt + 1 + reply["delay_s"])

    def test_preflight_retries_at_interval_without_alert(self):
        self.config(max_concurrent=1, targets=["T4"])
        CP.update_colab_grab_settings(self.pid, {"interval_s": 15}, who=self.owner, t=T0)
        op, = self.tick(0)
        with mock.patch.object(G, "_notify_colab_grab") as send:
            for count in range(1, 7):
                now = 16 * (count - 1) + 1
                result = self.ack(op, now, error_kind="preflight")
                self.assertEqual((result["action"], result["err_count"], result["tripped"]), ("error_retry", count, False))
                view = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + now)["grab_progress"]
                task, = view["tasks"]
                self.assertEqual((task["backoff_stage"], task["next_retry_at"]), (0, T0 + now + 15))
                self.assertIn("按巡检间隔重试", task["last_note"])
                self.assertFalse(self.tick(now + 14))
                op, = self.tick(now + 15)
                self.assertEqual(op["task_id"], task["id"])
            send.assert_not_called()

    def test_reconciled_transient_failures_return_to_regular_schedule(self):
        self.config(max_concurrent=1, targets=["T4"])
        CP.update_colab_grab_settings(self.pid, {"interval_s": 15}, who=self.owner, t=T0)
        op, = self.tick(0)
        now = 0
        for count, kind in enumerate(("offline", "offline", "timeout", "submit_timeout", "transient"), 1):
            result = self.ack(op, now + 1, error_kind=kind)
            self.assertEqual(result["action"], "needs_reconcile")
            self.assertFalse(self.tick(now + 2))
            now += 3
            CP.handle_provider_heartbeat(self.pid, dict(_sample(T0 + now), sessions=[], reconciled=True),
                                         provider_id="p1", t=T0 + now)
            progress = CP.get_pool_host_view(self.pid, who=self.owner, t=T0 + now)["grab_progress"]
            task, = progress["tasks"]
            self.assertEqual((task["status"], task["err_count"], task["backoff_stage"]), ("waiting", count, 0))
            self.assertNotIn("退避", task["last_note"])
            self.assertEqual(progress["next_check_at"], T0 + now + 15)
            now += 15
            self.assertFalse(self.tick(now - 1))
            op, = self.tick(now)
            self.assertEqual(op["task_id"], task["id"])

    def test_task_backoff_not_replaced_by_better_rank(self):
        state = dict(tasks=[dict(id="1", job_id=1, status="waiting", err_count=1, next_retry_at=T0 + 120)], next_check_at=T0)
        plan = [
            dict(job_id=2, eligible=True, fair_rank=0, targets=[{"accel": "T4"}]),
            dict(job_id=1, eligible=True, fair_rank=1, targets=[{"accel": "T4"}]),
        ]
        self.assertEqual(G._plan_enqueue(None, self.pid, state, [], T0 + 10, 0, 1, {}, None, plan=plan), (None, []))


    def test_ready_hardware_can_pass_cooling_intents(self):
        self.config(max_concurrent=1, targets=["T4"])
        self.ack(self.tick(0)[0], 1, http_code=412)
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["cpu | echo ok # gpu=CPU"], t=T0 + 2)
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 2), T0 + 2)
        self.assertEqual(self.view(2)["next_check_at"], T0 + 2)
        self.assertEqual(self.tick(2)[0]["accel"], "CPU")
        waiting, = [t for t in self.view(2)["tasks"] if t["status"] == "waiting"]
        self.assertTrue(waiting["parked"])
        self.assertEqual(waiting["wait_reason"], "tier_blocked")
        self.assertEqual(self.pool()["job_counts"]["queued"], 6)

    def test_removed_job_no_longer_blocks_single_slot(self):
        self.config(max_concurrent=1, targets=["T4"])
        self.ack(self.tick(0)[0], 1, http_code=412)
        CP.queue_rm(self.owner, "proj-a", self.pid, "jobs.txt", ["j0"], t=T0 + 2)
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["cpu | echo ok # gpu=CPU"], t=T0 + 2)
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 2), T0 + 2)
        self.assertEqual(self.tick(2)[0]["accel"], "CPU")
        self.assertFalse(any(t["status"] == "waiting" for t in self.view(2)["tasks"]))

    def test_expired_intent_frees_slot_in_same_tick(self):
        self.config(max_concurrent=1, targets=["T4"])
        CP.update_colab_grab_settings(self.pid, {"default_wait_h": 1}, who=self.owner, t=T0)
        old, = self.tick(0)
        self.ack(old, 1, http_code=412)
        new, = self.tick(3601)
        self.assertNotEqual(old["task_id"], new["task_id"])
        view = self.view(3601)
        self.assertEqual([t["status"] for t in view["tasks"]], ["submitting"])
        self.assertEqual([(t["id"], t["status"]) for t in view["history"]], [(old["task_id"], "expired")])

    def test_ineligible_intent_stays_paused_while_other_hardware_runs(self):
        self.config(max_concurrent=1, targets=["T4"])
        self.ack(self.tick(0)[0], 1, http_code=400, error_kind="ineligible")
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["cpu | echo ok # gpu=CPU"], t=T0 + 2)
        self.assertEqual(self.tick(2)[0]["accel"], "CPU")
        self.assertCountEqual([t["status"] for t in self.view(2)["tasks"]], ["paused", "submitting"])

    def test_new_intent_ignores_previous_random_check(self):
        self.assertEqual(len(self.tick(0)), 1)
        self.assertGreater(CP.get_provider_state(self.owner.name)["grab"]["next_check_at"], T0 + 1)
        self.assertEqual(self.view()["next_check_at"], T0)
        self.assertEqual(len(self.tick(1)), 1)
        self.assertEqual(len(self.view(1)["tasks"]), 2)

    def test_host_ack_and_zero_slot_recovery(self):
        op = self.tick(0)[0]
        daemon = CH.ColabHostDaemon(
            pool_id=self.pid, urls=["https://board.example"], token=self.token, state_path=self.tmp / "local.json",
            runner=lambda *_: (1, "", "HTTP 412 Too many active sessions sample-hidden"),
            requester=lambda *_: (200, {}), sleep=lambda _: None,
        )
        with mock.patch.object(CH, "_host_log"):
            ack = daemon.handle_command({"op": "new", "op_id": op["op_id"], "payload": op})
        self.assertEqual((ack["http_code"], ack["error_kind"]), (412, "session_cap"))
        self.assertNotIn("sample-hidden", str(ack))
        CP.handle_grab_new_result(self.pid, op["op_id"], ack, t=T0 + 1)
        self.assertEqual(self.view(1)["tier_cool"], {})
        self.assertEqual(self.pool()["detected_cap"], 0)
        self.assertGreater(self.pool()["effective_cap"], 0)
        self.assertFalse(self.tick(60))
        self.assertEqual(len(self.tick(61)), 1)

    def test_probe_reject_replay_then_success(self):
        self.start()
        op = self.tick(0)[0]
        self.ack(op, 1, http_code=412, error_kind="session_cap")
        self.assertTrue(self.ack(op, 9, error_kind="session_cap")["idempotent_replay"])
        p = self.pool()
        self.assertEqual((p["effective_cap"], p["detected_cap_at"], p["next_probe_at"]), (1, T0 + 1, T0 + 1801))
        with self.assertRaises(CP.ColabPoolError):
            CP.acquire_lease(self.pid, "proj-a", "vm-extra", t=T0 + 3)
        self.assertFalse(self.tick(1800))
        probe = self.tick(1801)[0]
        self.assertFalse(self.tick(1802))
        self.ack(probe, 1803, error_kind="session_cap")
        self.assertFalse(self.tick(3602))
        op = self.tick(3603)[0]
        self.assertEqual(self.ack(op, 3604, ok=True)["action"], "launched")
        p = self.pool()
        self.assertEqual((p["effective_cap"], p["detected_cap"], p["next_probe_at"]), (2, 2, T0 + 5404))
        self.assertFalse(self.tick(3605))

    def test_legacy_manual_normalizes_to_auto_and_rejects_manual_write(self):
        self.assertEqual((self.pool()["concurrency_mode"], self.pool()["max_concurrent"]), ("auto", 5))
        raw_ps = '{"grab":{"concurrency_mode":"manual","detected_cap":1,"detected_cap_at":' + str(T0) + ',"next_probe_at":' + str(T0 + 1800) + '}}'
        with DB.colab_write_tx("模拟旧池默认上限但存量手动模式") as conn:
            conn.execute("UPDATE colab_pools SET provider_state=?, max_concurrent=5 WHERE pool_id=?", (raw_ps, self.pid))
        p_def = self.pool()
        self.assertEqual((p_def["concurrency_mode"], p_def["effective_cap"], p_def["has_custom_config"]), ("auto", 1, False))
        for ps_json in ('{}', raw_ps):
            with DB.colab_write_tx("模拟旧池缺失或存量手动模式") as conn:
                conn.execute("UPDATE colab_pools SET provider_state=?, max_concurrent=3 WHERE pool_id=?", (ps_json, self.pid))
            p = self.pool()
            self.assertEqual(p["concurrency_mode"], "auto")
            self.assertEqual(p["effective_cap"], 1 if ps_json == raw_ps else 3)
            self.assertTrue(p["has_custom_config"])
        for mode in ("manual", "AUTO", None, False, 1, {}):
            with self.assertRaises(CP.ColabPoolError) as cm:
                self.config(concurrency_mode=mode)
            self.assertEqual(cm.exception.code, 400)
        for cap in (False, 0, 17, 1.5, "2"):
            with self.assertRaises(CP.ColabPoolError):
                self.config(max_concurrent=cap)
        for who in (_ident("boss", "admin"), _ident("bob")):
            with self.assertRaises(CP.ColabPoolError) as cm:
                CP.update_pool_config(self.pid, {"max_concurrent": 4}, who=who)
            self.assertEqual(cm.exception.code, 403)
            with self.assertRaises(CP.ColabPoolError) as cm:
                CP.update_pool_config(self.pid, {"concurrency_mode": "auto"}, who=who)
            self.assertEqual(cm.exception.code, 403)
        # 传 "auto" 为兼容空操作，不误清空既有探测记录；修改 max_concurrent 才清空并阻断旧回执
        self.assertEqual(self.config(concurrency_mode="auto")["detected_cap"], 1)
        self.assertEqual(self.pool()["effective_cap"], 1)
        with DB.colab_write_tx("复位探测记录") as conn:
            conn.execute("UPDATE colab_pools SET provider_state='{}', max_concurrent=3 WHERE pool_id=?", (self.pid,))
        self.start()
        self.ack(self.tick(0)[0], 1, http_code=412, error="session limit exceeded")
        self.assertEqual((self.pool()["detected_cap"], self.pool()["effective_cap"]), (1, 1))
        self.assertFalse(self.tick(2))
        self.assertEqual(self.config(max_concurrent=3)["effective_cap"], 1)
        self.assertIsNone(self.config(max_concurrent=16)["next_probe_at"])
        old = self.tick(5)[0]
        self.config(max_concurrent=2)
        self.ack(old, 6, error_kind="session_cap")
        self.assertIsNone(self.pool()["detected_cap"])

    def test_session_limit_defers_unpolled_and_preserves_queued_jobs(self):
        self.start()
        first, pending = self.tick(0)[0], self.tick(1)[0]
        self.ack(first, 2, error_kind="session_cap")
        DB.close_all()
        CP.save_provider_state(self.owner.name, {"grab": {}, "active": 9}, t=T0 + 3)
        self.assertEqual(self.pool()["effective_cap"], 1)
        self.assertEqual(self.pool()["job_counts"]["queued"], 4)
        self.assertTrue(all(t["status"] == "waiting" for t in self.view(3)["tasks"]))
        self.assertFalse(self.tick(3))
        self.assertFalse(self.view(3)["tasks"])
        self.assertEqual(self.view(3)["next_check_at"], T0 + 1802)
        self.assertCountEqual([t["id"] for t in self.view(3)["history"]], [first["task_id"], pending["task_id"]])
        self.assertEqual(CP.next_colab_grab_due_at(T0 + 3), T0 + 1802)
        self.assertNotIn(pending["op_id"], [c["op_id"] for c in AG.provider_poll(self.pid, timeout=0, t=T0 + 4)["commands"]])

    def test_429_and_tier_cooldown_do_not_reduce_or_raise_cap(self):
        self.start()
        self.ack(self.tick(0)[0], 1, error_kind="session_cap")
        trial = self.tick(1801)[0]
        self.ack(trial, 1802, http_code=412, error="cannot currently connect to a GPU")
        second = self.tick(1803)[0]
        self.assertNotEqual(trial["accel"], second["accel"])
        reply = self.ack(second, 1804, http_code=429)
        self.assertFalse(self.tick(1805))
        self.assertEqual(self.view(1805)["next_check_at"], T0 + 1804 + reply["delay_s"])
        self.assertEqual((self.pool()["detected_cap"], self.pool()["detected_cap_at"]), (1, T0 + 1))

    def test_slot_refill_before_probe(self):
        att = self.start()
        self.ack(self.tick(0)[0], 1, http_code=412, error_kind="session_cap")
        CP.record_attempt_finish(att["attempt_id"], status="done", rc=0, t=T0 + 2)
        refill = self.tick(3)[0]
        self.assertEqual(self.ack(refill, 4, ok=True)["action"], "launched")
        self.assertEqual(self.pool()["detected_cap_at"], T0 + 1)

    def test_probe_requires_parallel_backlog(self):
        self.start()
        self.ack(self.tick(0)[0], 1, error_kind="session_cap")
        CP.queue_par(self.owner, "proj-a", self.pid, "jobs.txt", 1, t=T0 + 5)
        self.assertFalse(self.tick(1802))

    def test_projection_for_members_and_actual_route_responses(self):
        from labmon import serve
        member = _ident("bob")
        join_colab_pool(self.pid, member.name, who=self.owner)
        self.start()
        self.ack(self.tick(0)[0], 1, error_kind="session_cap")
        handler = object.__new__(serve.Handler)
        path = "/api/colab/pools"
        with mock.patch.object(handler, "_json") as respond:
            handler._get_colab_pools(member, path)
            items = respond.call_args.args[1]["pools"]
            handler._get_colab_pool(member, path + "/" + self.pid)
            detail = respond.call_args.args[1]["pool"]
        self.assertNotIn("grab", detail["provider_state"])
        for p in (detail, *items, *CP.overview_pools_for_user(member)):
            if p["pool_id"] == self.pid:
                self.assertEqual((p["concurrency_mode"], p["max_concurrent"], p["effective_cap"]), ("auto", 5, 1))
                self.assertEqual((p["detected_cap"], p["detected_cap_at"], p["next_probe_at"]), (1, T0 + 1, T0 + 1801))
            else:
                self.assertEqual((p["concurrency_mode"], p["effective_cap"]), ("auto", 5))
                self.assertIsNone(p["detected_cap"])

    def test_actual_and_forecast_wait_for_same_slot(self):
        self.start()
        self.ack(self.tick(0)[0], 1, error_kind="session_cap")
        grab = CP.get_provider_state(self.owner.name)["grab"]
        grab["warm_cards"]["labmon-pool-alice-idle"] = {"origin_op_id": "new-extra", "host_id": "extra", "state": "warm_idle", "accel": "T4"}
        with DB.colab_read_conn() as conn:
            rows, _, _ = CP._pool_waiting_preview(conn, self.pid, "测试池", grab, now=T0 + 2)
            self.assertGreater(rows[0]["est_start_ts"], T0 + 2)
        self.assertFalse(self.tick(2))

    def test_online_first_attempt_and_countdown_ignore_random_window(self):
        # 供给端离线时先挂起，恢复在线后读取真实总览和供给端视图。
        self.assertFalse(CP.colab_grab_tick(self.pid, t=T0 + 130)["pools"][self.pid]["dispatched"])
        saved = CP.get_provider_state(self.owner.name)["grab"]
        self.assertGreater(saved["next_check_at"], T0 + 131)
        self.assertIsNone(self.view(130)["next_check_at"])
        AG.provider_record_heartbeat(self.pid, {**_sample(T0 + 131), "reconciled": True, "sessions": []}, provider_id="p1", t=T0 + 131)
        with mock.patch.object(CP.util, "now", return_value=T0 + 131):
            progress = CP.overview_pools_for_user(self.owner)[0]["grab_progress"]
        self.assertEqual(progress["next_check_at"], T0 + 131)
        self.assertEqual(self.view(131)["next_check_at"], T0 + 131)
        self.assertEqual(CP.get_provider_state(self.owner.name)["grab"], saved)
        self.assertEqual(self.tick(131)[0]["task_id"], saved["tasks"][0]["id"])

    def test_old_retry_cannot_use_fresh_intent_and_reconcile_blocks_next(self):
        op = self.tick(0)[0]
        self.ack(op, 1, error_kind="preflight")
        second = self.tick(2)[0]
        self.assertNotEqual(op["task_id"], second["task_id"])
        self.ack(second, 3, error_kind="lost")
        self.assertFalse(self.tick(4))
        self.assertIsNone(self.view(4)["next_check_at"])

    def test_rate_limit_blocks_fresh_intents_and_preserves_prior_cap(self):
        first, second = self.tick(0)[0], self.tick(1)[0]
        reply = self.ack(first, 2, http_code=429)
        self.assertFalse(self.tick(3))
        self.assertIsNone(self.pool()["detected_cap"])
        self.assertEqual(self.view(3)["next_check_at"], T0 + 2 + reply["delay_s"])
        self.assertNotIn(second["op_id"], [c["op_id"] for c in AG.provider_poll(self.pid, timeout=0, t=T0 + 4)["commands"]])

    def test_first_attempt_respects_tier_cooling_and_job_hints(self):
        self.config(targets=[{"accel": "T4"}])
        self.ack(self.tick(0)[0], 1, http_code=412)
        self.assertFalse(self.tick(2))
        self.assertEqual(self.view(2)["next_check_at"], T0 + 31)
        self.assertIsNone(self.pool()["detected_cap"])
        self.assertEqual(self.tick(31)[0]["accel"], "T4")

    def test_inflight_probe_restart_and_uncertain_result(self):
        self.start()
        self.ack(self.tick(0)[0], 1, error_kind="session_cap")
        probe = self.tick(1801)[0]
        DB.close_all()
        self.assertEqual(self.pool()["next_probe_at"], T0 + 3601)
        self.assertFalse(self.tick(1802))
        self.ack(probe, 1803, error_kind="other")
        self.assertFalse(self.tick(2100))
        self.assertEqual(self.pool()["effective_cap"], 1)

    def test_releasing_during_probe_does_not_prove_higher_concurrency(self):
        first = self.start()
        self.ack(self.tick(0)[0], 1, error_kind="session_cap")
        probe = self.tick(1801)[0]
        CP.record_attempt_finish(first["attempt_id"], status="done", rc=0, t=T0 + 1802)
        self.assertEqual(self.ack(probe, 1803, ok=True)["action"], "launched")
        self.assertEqual(self.pool()["effective_cap"], 1)

    def test_batch_dispatch_checks_queue_once_for_many_intents(self):
        from labmon.colab_pool import grab
        # 前 504 条等 T4 解冷。最后一条显式要求 CPU，旧意图中的 A100 已不允许。
        lines = [f"q{i} | echo ok" for i in range(499)] + ["cpu | echo ok # gpu=CPU"]
        CP.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", lines, t=T0)
        with DB.colab_read_conn() as conn:
            jobs = grab._queue_plan_in_conn(conn, self.pid, now=T0)
            tasks = [{"id": str(j["job_id"]), "job_id": j["job_id"], "status": "waiting",
                      "targets": [{"accel": "T4"}]} for j in jobs]
            tasks[-1]["targets"] = [{"accel": "A100"}]
            state = dict(tasks=tasks, tier_cool={"T4:std": T0 + 30}, next_check_at=T0 + 200)
            with mock.patch.object(grab, "_queue_plan_in_conn", wraps=grab._queue_plan_in_conn) as plan:
                decision = grab._plan_new(conn, self.pid, state, [{"accel": "T4"}], T0,
                                          prov_online=True, occupied=0, max_c=5, board_jobs={})
            self.assertEqual(plan.call_count, 1)
            self.assertEqual(len(jobs), 505)
            self.assertEqual(decision.choice[0], tasks[-1])
            self.assertEqual(decision.choice[2]["accel"], "CPU")

    def test_probe_reconciled_by_session_ack(self):
        self.start()
        self.ack(self.tick(0)[0], 1, error_kind="session_cap")
        trial = self.tick(1801)[0]
        rec = self.ack(trial, 1802, error_kind="lost")
        self.assertFalse(self.tick(1803))
        CP.handle_provider_ack(self.pid, {
            "op": "sessions", "op_id": rec["reconcile_op_id"], "ok": True,
            "sessions": [{"name": trial["session_name"], "origin_op_id": trial["op_id"], "endpoint": "ep-probe",
                          "accel": trial["accel"], "high_mem": True}],
            "boot_id": "boot", "sample_seq": 2, "sample_id": "sample", "observed_at": T0 + 1804,
        }, provider_id="p1", t=T0 + 1804)
        self.assertEqual(self.pool()["effective_cap"], 2)
        self.assertEqual(self.pool()["active_leases"], 2)

    def test_first_attempt_checks_freeze_retry_and_target_constraints(self):
        from labmon.colab_pool import grab
        with DB.colab_read_conn() as conn:
            job = grab._queue_plan_in_conn(conn, self.pid, now=T0)[0]
            first = {"job_id": job["job_id"], "status": "waiting", "targets": [{"accel": "T4"}]}
            state = dict(tasks=[first], next_check_at=T0 + 200)
            for gate in ({"lease_frozen": True}, {"ineligible_tiers": {"T4:std": True}},
                         {"tier_cool": {"T4:std": T0 + 30}}, {"rate_limit_until": T0 + 60}):
                decision = grab._plan_new(conn, self.pid, dict(state, **gate), [{"accel": "T4"}], T0,
                                          prov_online=True, occupied=0, max_c=5, board_jobs={})
                self.assertIsNone(decision.choice)
            # 旧意图写 T4，当前池只允许 L4 时，T4 即使未冷却也不能兜底。
            decision = grab._plan_new(conn, self.pid, dict(state, tier_cool={"L4:std": T0 + 30}), [{"accel": "L4"}],
                                      T0, prov_online=True, occupied=0, max_c=5, board_jobs={})
            self.assertIsNone(decision.choice)
            first["next_retry_at"] = T0 + 10
            self.assertIsNone(grab._plan_new(conn, self.pid, state, [{"accel": "T4"}], T0, prov_online=True,
                                             occupied=0, max_c=5, board_jobs={}).choice)


class WebAdoptionTest(MediumTest):
    def setUp(self):
        from labmon import serve, users
        from tests import fixtures
        self.pid, self.owner, _ = _seed_pool_env(self)
        fixtures.Clock(fixed=T0 + 10).install(self)
        self.handler = object.__new__(serve.Handler)
        self.handler.server = mock.Mock(entry="lan", dport=80, hosts=serve.allowed_hosts(80, [], 80))
        self.handler.server.board.min_client_commit = None
        self.handler.command = "POST"
        self.handler.path = f"/api/colab/pools/{self.pid}/adopt"
        self.tokens = {u: users.token_add(u, "cli", ["read", "project"])[0] for u in ("alice", "eve")}
        self.web = dict(name="?", endpoint="web-demo-a", accel="T4", high_mem=False)
        self.other = dict(self.web, endpoint="web-demo-b")
        self.beat(1, [self.web, self.other, dict(self.web, accel="CPU", endpoint="cpu-demo")])

    def beat(self, tick, sessions, **kwargs):
        return CP.handle_provider_heartbeat(self.pid, dict(_sample(T0 + tick), sessions=sessions, **kwargs),
                                            provider_id="p1", t=T0 + tick)

    def adopt(self, expected=200, user="alice", **body):
        # 内存 HTTP 请求仍经过入口校验、令牌、成员权限和真实路由。
        import io
        import json
        from http.client import HTTPMessage
        h = self.handler
        raw = json.dumps(body).encode()
        h.rfile = io.BytesIO(raw)
        h.headers = HTTPMessage()
        h.headers["Authorization"] = "Bearer " + self.tokens[user]
        h.headers["Host"] = "localhost"
        h.headers["Content-Length"] = str(len(raw))
        h.headers["Content-Type"] = "application/json"
        with mock.patch.object(h, "_json") as respond:
            h.do_POST()
            code, reply = respond.call_args.args[:2]
        self.assertEqual(code, expected, reply)
        return reply

    def view(self):
        return CP.get_pool_host_view(self.pid, who=self.owner)

    def pending_web_baseline(self):
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "probe | echo ok # gpu=A100", self.owner, t=T0 + 2)
        # 常规派单会被未收编实例挡住。只在构造历史申请时放开容量读取。
        with mock.patch.object(G, "_new_occupancy", return_value=0):
            op, = CP.colab_grab_tick(self.pid, t=T0 + 3)["pools"][self.pid]["dispatched"]
        return op["op_id"]

    def test_prior_web_endpoint_can_be_adopted_during_unrelated_new(self):
        oid = self.pending_web_baseline()
        self.assertTrue(self.beat(4, [self.web], inflight_ops=[oid])["reconcile_accepted"])
        item, = self.view()["manual_sessions"]
        self.assertTrue(item["adoptable"])
        self.assertFalse(item["stoppable"])
        join_colab_pool(self.pid, "bob", who=self.owner, t=T0 + 5)
        from labmon import users
        for member in (_ident("bob"), users.read_viewer(_ident("boss", "admin"), "all")):
            projected, = CP.get_pool_host_view(self.pid, who=member)["manual_sessions"]
            self.assertTrue(projected["adoptable"])
            self.assertFalse({"endpoint", "endpoint_short"} & projected.keys())
        self.adopt(403, user="eve", endpoint=self.web["endpoint"])
        result = self.adopt(endpoint=self.web["endpoint"])
        self.assertEqual(result["card"]["endpoint"], self.web["endpoint"])
        self.assertEqual(self.view()["grab"]["tasks"][0]["attempt"]["op_id"], oid)

    def test_baseline_survives_delivery_watermark_during_reconcile(self):
        oid = self.pending_web_baseline()
        CP.handle_grab_new_result(self.pid, oid, dict(error_kind="timeout"), t=T0 + 4)
        self.assertTrue(self.beat(5, [self.web], inflight_ops=[oid])["reconcile_accepted"])
        view = self.view()
        task, = view["grab"]["tasks"]
        self.assertEqual(task["status"], "needs_reconcile")
        self.assertGreater(task["attempt"]["prov_base"]["observed_at"], task["attempt"]["submit_at"])
        self.assertTrue(view["manual_sessions"][0]["adoptable"])
        self.adopt(endpoint=self.web["endpoint"])
        self.assertEqual(self.view()["grab"]["tasks"][0]["status"], "needs_reconcile")

    def test_each_active_create_needs_its_own_prior_baseline(self):
        oid = self.pending_web_baseline()
        with DB.colab_write_tx("准备另一条在途申请") as conn:
            ps, grab = G._pool_grab(conn.execute(f"{G._POOL_SELECT} WHERE pool_id=?", (self.pid,)).fetchone())
            original = grab["tasks"][0]
            att = dict(original["attempt"], op_id="new-other", baseline_endpoints=[])
            grab["tasks"].append(dict(original, id="another", attempt=att))
            G._save_grab_in_tx(conn, self.pid, ps, grab, T0 + 4)
        self.assertFalse(self.beat(5, [self.web], inflight_ops=[oid, "new-other"])["reconcile_accepted"])
        self.assertFalse(self.view()["manual_sessions"][0]["adoptable"])
        self.assertIn("申请前", self.adopt(409, endpoint=self.web["endpoint"])["error"])

    def test_unknown_ops_new_web_and_incomplete_samples_stay_blocked(self):
        oid = self.pending_web_baseline()
        for idx, (web, ops, extra) in enumerate([
            (self.web, [oid, "unrelated"], {}), (dict(self.web, endpoint="web-late"), [oid], {}),
            (self.web, [oid], dict(sessions_complete=False)), (self.web, [oid], dict(sessions_ambiguous=True)),
        ], 4):
            self.assertFalse(self.beat(idx, [web], inflight_ops=ops, **extra)["reconcile_accepted"])
            self.assertFalse(self.view()["manual_sessions"][0]["adoptable"])
            self.adopt(409, endpoint=web["endpoint"])
        self.assertFalse(self.view()["warm_cards"])

    def test_transaction_rechecks_baseline_time_and_capacity(self):
        oid = self.pending_web_baseline()
        self.beat(4, [self.web], inflight_ops=[oid])
        self.assertTrue(self.view()["manual_sessions"][0]["adoptable"])
        CP.update_pool_config(self.pid, {"max_concurrent": 1}, who=self.owner)
        self.assertFalse(self.view()["manual_sessions"][0]["adoptable"])
        self.adopt(409, endpoint=self.web["endpoint"])
        CP.update_pool_config(self.pid, {"max_concurrent": 3}, who=self.owner)
        original = self.view()["grab"]["tasks"][0]["attempt"]
        for patch in (dict(submit_at=True), dict(submit_at=None), dict(baseline_at=T0 + 4),
                      dict(baseline_endpoints=None), dict(baseline_at=None), dict(baseline_endpoints=[])):
            with DB.colab_write_tx("模拟不完整的在途记录") as conn:
                ps, grab = G._pool_grab(conn.execute(f"{G._POOL_SELECT} WHERE pool_id=?", (self.pid,)).fetchone())
                grab["tasks"][0]["attempt"] = dict(original, **patch)
                G._save_grab_in_tx(conn, self.pid, ps, grab, T0 + 5)
            self.assertFalse(self.view()["manual_sessions"][0]["adoptable"])
            self.assertIn("申请", self.adopt(409, endpoint=self.web["endpoint"])["error"])

    def test_route_identity_repeat_and_capacity(self):
        CP.update_pool_config(self.pid, {"max_concurrent": 1}, who=self.owner)
        view = self.view()
        self.assertEqual([s["endpoint"] for s in view["manual_sessions"]], ["web-demo-a", "web-demo-b"])
        self.assertFalse(view["adoptable_sessions"])
        for item in view["manual_sessions"]:
            self.assertEqual((item["source"], item["session_name"], item["adoptable"]), ("web", "", True))
        card = self.adopt(endpoint="web-demo-a")["card"]
        self.assertEqual((card["state"], card["attach_by"], card["adopted"]), ("warm_idle", "endpoint", True))
        again = self.adopt(endpoint="web-demo-a")
        self.assertTrue(again["already_adopted"])
        self.assertEqual(again["card"], card)
        reply = self.adopt(409, endpoint="web-demo-b")
        self.assertIn("effective_cap", reply["error"])
        self.assertEqual(self.view()["provider"]["unnamed_session_count"], 2)
        self.assertTrue(self.beat(11, [self.web, self.other])["reconcile_accepted"])
        self.assertTrue(self.beat(12, [self.other, self.web])["reconcile_accepted"])
        self.assertEqual(self.view()["provider"]["unnamed_session_count"], 1)
        self.assertEqual(self.view()["warm_cards"][0]["host_id"], card["host_id"])
        other, = self.view()["manual_sessions"]
        self.assertFalse(other["adoptable"])

    def test_route_rejects_missing_conflict_and_switch(self):
        for body, code in (({}, 400), (dict(endpoint="missing"), 404), (dict(endpoint="cpu-demo"), 409),
                           (dict(session_name="?"), 400), (dict(endpoint="web-demo-a", host_id="custom"), 400),
                           (dict(endpoint="https://proxy.invalid/?x=1"), 400)):
            self.adopt(code, **body)
        self.adopt(403, user="eve", endpoint="web-demo-a")
        self.beat(2, [dict(self.web, local_busy=True)])
        self.adopt(409, endpoint="web-demo-a")
        self.beat(3, [self.web, self.other])
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "train | echo ok", self.owner, t=T0+9)
        self.assertIsNotNone(self.adopt(endpoint="web-demo-a")["absorbed"])
        with mock.patch("labmon.lease.ident", return_value="other-node"):
            self.adopt(409, endpoint="web-demo-b")
        self.assertTrue(self.view()["lease_frozen"])

    def test_unowned_avoided_then_web_card_absorbs_and_runs(self):
        from tests.test_colab_host import _poll_and_sync_online
        CP.update_pool_config(self.pid, {"max_concurrent": 1}, who=self.owner)
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "train | echo ok", self.owner, t=T0+9)
        self.assertFalse(CP.colab_grab_tick(self.pid, t=T0+10)["pools"][self.pid]["dispatched"])
        result = self.adopt(endpoint="web-demo-a")
        self.assertEqual(result["absorbed"]["job_name"], "train")
        _poll_and_sync_online(self.pid, T0 + 11)
        self.assertEqual(CP.queue_ls(self.owner, "proj-a", pool_id=self.pid)[0]["rows"][0]["status"], "running")
        self.beat(12, [self.web])
        self.assertFalse(self.view()["manual_sessions"])
        self.assertEqual(self.view()["warm_cards"][0]["state"], "busy")

    def test_latest_snapshot_only_and_no_implicit_ownership(self):
        self.beat(2, [self.web], sessions_ok=False)
        self.adopt(409, endpoint="web-demo-a")
        self.beat(3, [self.web, self.web])
        self.adopt(409, endpoint="web-demo-a")
        self.beat(4, [self.web], inflight_ops=["pending"])
        self.adopt(409, endpoint="web-demo-a")
        self.beat(5, [self.other])
        self.adopt(404, endpoint="web-demo-a")
        self.assertFalse(self.view()["warm_cards"])
        self.beat(6, [self.other, dict(self.web, name="manual")])
        self.adopt(409, endpoint="web-demo-a")
        self.adopt(409, session_name="manual", endpoint="web-demo-b")
        self.assertEqual(self.adopt(session_name="manual", endpoint="web-demo-a")["card"]["attach_by"], "name")

    def test_reconcile_does_not_transfer_ownership_to_another_question_mark(self):
        card = self.adopt(endpoint="web-demo-a")["card"]
        overview, = CP.overview_pools_for_user(self.owner)
        self.assertEqual(overview["warm_cards"][0]["endpoint"], card["endpoint"])
        self.assertEqual([s["endpoint"] for s in overview["manual_sessions"]], ["web-demo-b"])
        for tick in (11, 12):
            self.assertTrue(self.beat(tick, [self.other])["reconcile_accepted"])
        self.assertFalse(self.view()["warm_cards"])
        self.assertEqual(self.view()["manual_sessions"][0]["endpoint"], "web-demo-b")
        self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=T0+13)["commands"])
