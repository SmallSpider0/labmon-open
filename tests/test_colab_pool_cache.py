"""按池失效、供给健康边界与重派诊断的离线回归。"""
import json
import random
from threading import Event
from types import SimpleNamespace
from unittest import mock

from labmon import agent, colabpool as cp, ephemeral, projects, serve, service, state, store, users, util, waits
from labmon.colab_pool import card_lifecycle, dispatch_queue, grab, guard, model, pool_cache, revocation
from tests import fixtures
from tests.sizes import MediumTest
from tests.test_colab_host import T0, _enqueue_pool_job, _ident, _sample, _seed_created_card, _seed_pool_env


class PoolCacheTest(MediumTest):
    def setUp(self):
        self.pid, self.owner, self.provider = _seed_pool_env(self)
        self.clock = self.enterContext(util.freeze_clock(T0))
        self.token = fixtures.make_token("alice", "user", ["read"])
        self.viewer = users.ident({"Authorization": "Bearer " + self.token})
        self.other = cp.ensure_pool("bob")["pool_id"]
        self.board = SimpleNamespace(overview=SimpleNamespace(wake=Event()), shutdown_ev=Event(), min_client_commit=None)
        state.save_json(state.overview_snapshot_path(), dict(generated=T0, projects=[], hosts=[], occ={}))
        serve._OVERVIEW_CACHE.clear()
        self.addCleanup(serve._OVERVIEW_CACHE.clear)

    def overview(self):
        code, headers, raw = fixtures.memory_request("/overview.json", self.token)
        self.assertEqual(code, 200)
        return headers["ETag"], json.loads(raw)["colab_pools"][0]

    def sig(self):
        return serve._overview_cache_parts(self.viewer, (1, 2, 3))[1]

    def beat(self, seq, **kwargs):
        self.board.overview.wake.clear()
        body = dict(_sample(T0 + seq), sample_seq=seq, sessions=[], reconciled=True)
        code, _, _ = fixtures.memory_request("/api/colab/provider/heartbeat", self.provider,
                                             body={**body, **kwargs}, board=self.board)
        self.assertEqual(code, 200)
        return self.board.overview.wake.is_set()

    def test_other_pool_does_not_evict_or_wake(self):
        self.beat(1)
        before, tag = self.sig(), self.overview()[0]

        def watch():
            return waits._sig(projects.out_dir("proj-a"), None, "alice"), pool_cache.project_sig(store, "proj-a")

        prior = watch()
        full = users.read_viewer(_ident("boss", "admin"), "all")
        admin = cp.viewer_pools_sig(full)
        with mock.patch.object(users, "overview_live", side_effect=AssertionError):
            fixtures.issue_test_provider(self.other, "bob", t=T0)
            cp.handle_provider_heartbeat(self.other, dict(_sample(T0), sessions=[]), provider_id="p1")
            _enqueue_pool_job(self.other, "proj-b", "b.txt", "b | echo b", _ident("bob"))
            cp.acquire_lease(self.other, "proj-b", "vm-b")
            ephemeral.save_colab("bob", {"balance": 20}, t=T0)
            fixtures.join_colab_pool(self.other, "carol", who="bob")
            cp.update_pool_config(self.other, {"label": "乙池"}, who="bob")
            self.assertEqual(before, self.sig())
            self.assertEqual(prior, watch())
            self.assertNotEqual(admin, cp.viewer_pools_sig(full))
            self.assertEqual(fixtures.memory_request("/overview.json", self.token, etag=tag)[0], 304)
        handle = cp.handle_provider_heartbeat

        def other_write(*args, **kwargs):
            cp.update_pool_config(self.other, {"label": "乙池新名称"}, who="bob")
            return handle(*args, **kwargs)

        with mock.patch.object(cp, "handle_provider_heartbeat", side_effect=other_write):
            self.assertFalse(self.beat(2))

    def test_full_view_separates_membership_from_visible_pools(self):
        full = users.read_viewer(_ident("boss", "admin"), "all")
        before = cp.viewer_pools_sig(full)
        fixtures.join_colab_pool(self.other, "carol", who="bob")
        joined = cp.viewer_pools_sig(full)
        self.assertNotEqual(before[0], joined[0])
        self.assertEqual(before[1:], joined[1:])
        balance = cp.colab_pools_sig(full.name, pools=joined)
        ephemeral.save_colab("bob", {"balance": 20}, t=T0)
        self.assertEqual(joined, cp.viewer_pools_sig(full))
        self.assertNotEqual(balance, cp.colab_pools_sig(full.name, pools=joined))
        fixtures.join_colab_pool(self.other, "boss", who="bob")
        member = cp.viewer_pools_sig(full)
        self.assertIn(self.other, dict(member[1]))
        cp.remove_member(self.other, "boss", who="bob")
        revoked = cp.viewer_pools_sig(full)
        self.assertNotIn(self.other, dict(revoked[1]))
        self.assertNotEqual(member[2], revoked[2])

    def test_admin_project_refreshes_queue_but_keeps_unaffected_etags(self):
        admin = fixtures.make_token()
        project = serve.Project("proj-a")
        self.board.projects = {project.id: project}
        state.save_json(project.out / "snapshot.json", dict(id=project.id, generated=T0, hosts=[], lanes=[], jobs=[]))

        def request(path, tag=None):
            return fixtures.memory_request("/p/proj-a/" + path, admin, board=self.board, etag=tag)

        _, headers, _ = request("jobs.json")
        _enqueue_pool_job(self.pid, project.id, "a.txt", "task | echo ok", self.owner)
        code, _, body = request("jobs.json", headers["ETag"])
        self.assertEqual(code, 200)
        self.assertEqual([job["id"] for job in json.loads(body)["items"]], ["task"])
        tags = {path: request(path)[1]["ETag"] for path in
                ("snapshot.json", "snapshot.json?lite=1", "jobs.json", "resources.json")}
        fixtures.join_colab_pool(self.pid, "carol", who="alice")
        for path, tag in tags.items():
            self.assertEqual(request(path, tag)[0], 304, path)

    def test_project_move_invalidates_both_pools(self):
        fixtures.join_colab_pool(self.other, "alice", who="bob")
        empty = pool_cache.project_sig(store, "proj-a")
        _enqueue_pool_job(self.pid, "proj-a", "a.txt", "task | echo ok", self.owner)
        self.assertNotEqual(empty, pool_cache.project_sig(store, "proj-a"))
        cp.queue_new(self.owner, "proj-a", self.other, "b.txt")
        project = pool_cache.project_sig(store, "proj-a")
        prior = {pid: pool_cache.queue_sig(store, pid) for pid in (self.pid, self.other)}
        cp.queue_move(self.owner, "proj-a", self.pid, "a.txt", self.other, "b.txt", ["task"], snap={})
        self.assertNotEqual(project, pool_cache.project_sig(store, "proj-a"))
        for pid, signature in prior.items():
            self.assertNotEqual(signature, pool_cache.queue_sig(store, pid))

    def test_stats_signature_debounces_attempts_and_detects_thresholds(self):
        sample = guard.stats_sample(None, T0 - 1790, ok=True)
        self.beat(1, stats_health=dict(usage=sample))
        tag, item = self.overview()
        self.assertEqual(item["stats_health"]["status"], "ok")
        self.clock.advance(10)
        self.assertNotEqual(self.overview()[0], tag)
        self.assertEqual(self.overview()[1]["stats_health"]["status"], "stale")
        sample = guard.stats_sample(sample, T0 + 10, ok=True)
        self.beat(2, stats_health=dict(usage=sample))
        previous = self.overview()[0]
        for seq, kind, expected in ((3, "offline", "retrying"), (4, "offline", "retrying"),
                                    (5, "offline", "failed"), (6, "transient", "failed"),
                                    (7, "proxy", "proxy"), (8, "auth", "auth"), (9, None, "ok")):
            self.clock.advance(1)
            sample = guard.stats_sample(sample, T0 + 10 + seq, ok=kind is None, kind=kind)
            self.beat(seq, stats_health=dict(usage=sample))
            tag, item = self.overview()
            self.assertEqual(tag == previous, seq == 4)
            self.assertEqual(item["stats_health"]["status"], expected)
            self.assertEqual(item["stats_health"]["usage"]["error_kind"], kind)
            previous = tag

    def test_stable_heartbeat_and_health_deadlines(self):
        self.beat(1)
        tag, item = self.overview()
        self.assertTrue(item["provider_online"])
        before, queue = self.sig(), store.colab_queue_sig()
        self.clock.advance(5)
        self.assertFalse(self.beat(2))
        self.assertFalse(self.beat(2))
        self.assertFalse(self.beat(1))
        self.assertEqual(agent.provider_status(self.pid)["last_seen"], T0 + 5)
        self.assertEqual((self.sig(), store.colab_queue_sig()), (before, queue))
        self.assertEqual(self.overview()[0], tag)
        self.clock.advance(agent.PROVIDER_STALE_S + 1)
        stale = self.sig()
        self.assertNotEqual(before.pools, stale.pools)
        self.assertFalse(self.overview()[1]["provider_online"])
        self.clock.advance(guard.PROVIDER_OFFLINE_FREEZE_S - agent.PROVIDER_STALE_S)
        self.assertNotEqual(stale.pools, self.sig().pools)
        self.assertTrue(self.overview()[1]["provider_frozen"])
        self.assertFalse(self.beat(2))
        self.assertTrue(self.overview()[1]["provider_frozen"])
        self.assertTrue(self.beat(3))
        self.assertTrue(self.overview()[1]["provider_online"])

    def test_same_snapshot_etag_and_report_invalidation(self):
        self.beat(1)
        _, headers, raw = fixtures.memory_request("/overview.json", self.token)
        for stage in ("重建", "刷新"):
            if stage == "重建":
                serve._OVERVIEW_CACHE.clear()
            else:
                with store.colab_write_tx() as conn:
                    store.colab_bump_gen(conn)
            _, fresh, body = fixtures.memory_request("/overview.json", self.token)
            self.assertEqual(json.loads(body), json.loads(raw), stage)
            self.assertEqual(list(json.loads(body)), list(json.loads(raw)), stage)
            self.assertEqual(fresh["ETag"], headers["ETag"], stage)
        version = self.sig()
        store.append_events([dict(t=T0, kind="grab", host=self.other, msg="合成池事件")])
        self.assertEqual(self.sig(), version)
        for kind in ("report", "report_triage"):
            store.append_events([dict(t=T0, kind=kind, msg="合成报告", reporter="alice", report_id="demo")])
            current = self.sig()
            self.assertNotEqual(version.events, current.events)
            version = current

    def test_reconcile_deadline_updates_cached_overview_without_new_heartbeat(self):
        self.beat(1, sessions_ok=False, reconciled=False)
        start = self.sig()
        self.clock.advance(100)
        self.assertFalse(self.beat(2, sessions_ok=False, reconciled=False))
        self.assertEqual(start.pools, self.sig().pools)
        self.clock.advance(79)
        tag, item = self.overview()
        self.assertEqual(item["provider_status"], "reconciling")
        self.assertEqual(item["provider_info"]["unreconciled_since"], T0)
        self.clock.advance(1)
        self.assertNotEqual(start.pools, self.sig().pools)
        failed_tag, item = self.overview()
        self.assertNotEqual(tag, failed_tag)
        self.assertEqual(item["provider_status"], "reconcile_failed")
        self.assertTrue(item["provider_info"]["online"])
        self.assertFalse(item["provider_online"])
        self.assertFalse(item["provider_frozen"])
        self.clock.advance(1)
        self.assertFalse(self.beat(3, sessions_ok=False, reconciled=False))
        self.assertEqual(self.overview()[0], failed_tag)
        self.assertTrue(self.beat(4))
        restored = self.overview()[1]
        self.assertTrue(restored["provider_online"])
        self.assertIsNone(restored["provider_info"]["unreconciled_since"])

    def test_usage_expiry_changes_only_display_version(self):
        ephemeral.save_colab("alice", dict(rate=13.1, active=1), t=T0)
        self.clock.advance(ephemeral.COLAB_SYNC_STALE_S - 1)
        before = self.sig()
        tag, item = self.overview()
        self.assertIsNone(item["sync_stale"])
        self.clock.advance(1)
        expired = self.sig()
        self.assertEqual(before.pools, expired.pools)
        self.assertNotEqual(before.colab, expired.colab)
        new_tag, item = self.overview()
        self.assertNotEqual(tag, new_tag)
        self.assertEqual(item["sync_stale"], dict(reason="age", age_s=1800))
        self.clock.advance(10)
        self.assertEqual(expired.colab, self.sig().colab)
        self.assertEqual(self.overview()[0], new_tag)
        ephemeral.save_colab("alice", dict(rate=0, active=0), t=util.now())
        self.assertIsNone(self.overview()[1]["sync_stale"])
        zero = self.sig()
        self.clock.advance(ephemeral.COLAB_SYNC_STALE_S)
        self.assertEqual(zero.colab, self.sig().colab)

    def test_metric_ack_and_probe_time_do_not_bump_queue(self):
        self.beat(1, colab_cli=dict(version="0.8.1", checked_at=T0))
        tag, _ = self.overview()
        self.clock.advance(2)
        self.assertFalse(self.beat(2, colab_cli=dict(version="0.8.1", checked_at=T0 + 2)))
        self.assertEqual(self.overview()[0], tag)
        before = self.sig()
        queue = store.colab_queue_sig()
        for op, t in (("a", T0), ("a", T0), ("b", T0 - 1)):
            body = dict(op_id=op, op="usage", ok=True, usage=dict(balance=35, updated=t))
            code, _, _ = fixtures.memory_request("/api/colab/provider/ack", self.provider, body=body, board=self.board)
            self.assertEqual(code, 200)
            self.assertFalse(self.board.overview.wake.is_set())
            self.assertEqual(store.colab_queue_sig(), queue)
            self.assertEqual(self.sig().pools, before.pools)
            self.assertEqual(self.overview()[1]["balance"], 35)
        self.assertNotEqual(self.sig().colab, before.colab)

    def test_same_health_new_session_and_instance_boundary(self):
        self.beat(1)
        before = self.sig()
        self.beat(2, sessions=[dict(name="manual", endpoint="e1", accel="T4")])
        self.assertNotEqual(before.pools, self.sig().pools)
        path = ephemeral._file("colab-other")
        rec = dict(host_id="colab-other", instance_id="i1", state="online", mode="agent", project="proj-b",
                   colab_pool=self.other, last_seen=T0)
        state.save_json(path, rec)
        first, personal = self.sig(), ephemeral.colab_sig("alice")
        state.save_json(path, dict(rec, last_seen=T0 + 1, sample_seq=8))
        self.assertEqual((first, personal), (self.sig(), ephemeral.colab_sig("alice")))
        state.save_json(path, dict(rec, last_seen=T0 - 10000))
        self.assertEqual(first, self.sig())
        state.save_json(path, dict(rec, project="proj-a", colab_pool=self.pid))
        self.assertNotEqual(personal, ephemeral.colab_sig("alice"))
        second = self.sig()
        state.save_json(path, dict(rec, project="proj-a", colab_pool=self.pid, state="down", down_at=T0 + 2))
        self.assertNotEqual(second, self.sig())

    def test_membership_queue_reservation_and_config(self):
        fixtures.join_colab_pool(self.pid, "carol", who="alice")

        def signatures():
            return tuple(cp.viewer_pools_sig(name) for name in ("alice", "carol", "bob"))

        def changes(action):
            owner, member, other = signatures()
            result = action()
            after = signatures()
            self.assertNotEqual(owner, after[0])
            self.assertNotEqual(member, after[1])
            self.assertEqual(other, after[2])
            return result

        changes(lambda: cp.update_pool_config(self.pid, {"label": "甲池"}, who=self.owner))
        self.assertEqual(self.overview()[1]["label"], "甲池")
        lease = changes(lambda: cp.acquire_lease(self.pid, "proj-a", "vm-a", expires_at=T0 + 5))
        changes(lambda: self.clock.advance(6))
        changes(lambda: cp.release_lease(lease["lease_id"]))
        changes(lambda: cp.queue_new(self.owner, "proj-a", self.pid, "jobs.txt"))
        changes(lambda: cp.queue_add(self.owner, "proj-a", self.pid, "jobs.txt", ["job | echo ok"]))
        self.assertEqual(self.overview()[1]["waiting_total"], 1)
        action = changes(lambda: cp.colab_grab_tick(self.pid))
        self.assertTrue(action["pools"][self.pid]["dispatched"])
        changes(lambda: cp.leave_pool(self.pid, who="carol"))

    def test_balance_invitations_and_pool_lifetime(self):
        queue = cp.viewer_pools_sig("alice")
        first = self.sig()
        ephemeral.save_colab("alice", {"balance": 40}, t=T0)
        self.assertEqual(cp.viewer_pools_sig("alice"), queue)
        self.assertNotEqual(first.colab, self.sig().colab)
        self.assertEqual(self.overview()[1]["balance"], 40)
        self.clock.advance(10)
        ephemeral.save_colab("alice", {"balance": 38}, t=T0 + 10)
        self.assertEqual(self.overview()[1]["balance"], 38)
        old = self.sig()
        cp.update_pool_config(self.pid, {"member_cu_limit": 2}, who="alice")
        self.assertNotEqual(old.colab, self.sig().colab)
        prior = self.sig()
        cp.add_member(self.other, "alice", who="bob")
        self.assertNotEqual(prior.colab, self.sig().colab)

        def version():
            return cp.viewer_pools_sig("eve")

        empty = version()
        cp.ensure_pool("eve")
        created = version()
        self.assertNotEqual(empty, created)
        revocation.remove_user_memberships("eve")
        self.assertNotEqual(created, version())
        cp.ensure_pool("eve")
        self.assertNotEqual(created, version())

    def test_global_compatibility_and_rollback(self):
        old = self.sig()
        queue, all_domains = store.colab_queue_sig(), store.colab_sig()
        with self.assertRaises(RuntimeError), store.colab_write_tx() as conn:
            store.colab_bump_gen(conn, pool_id=self.pid)
            raise RuntimeError("撤回")
        self.assertEqual(old, self.sig())
        with store.colab_write_tx() as conn:
            store.colab_bump_gen(conn, kind="balance")
        self.assertNotEqual(all_domains, store.colab_sig())
        self.assertEqual(queue, store.colab_queue_sig())
        self.assertNotEqual(old.colab, self.sig().colab)
        with store.colab_write_tx() as conn:
            store.colab_bump_gen(conn)
        self.assertNotEqual(queue, store.colab_queue_sig())
        self.assertNotEqual(old.pools, self.sig().pools)
        self.assertEqual(cp.viewer_pools_sig(None)[0], store.colab_queue_sig())

    def test_inflight_watermark_does_not_invalidate_reservation(self):
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "job | echo ok", self.owner)
        op = cp.colab_grab_tick(self.pid)["pools"][self.pid]["dispatched"][0]
        self.beat(1, inflight_ops=[op["op_id"]])
        before, queue = self.sig(), store.colab_queue_sig()
        self.clock.advance(2)
        self.assertFalse(self.beat(2, inflight_ops=[op["op_id"]]))
        self.assertEqual((self.sig(), store.colab_queue_sig()), (before, queue))
        task = cp.get_pool(self.pid)["provider_state"]["grab"]["tasks"][0]
        self.assertEqual(task["attempt"]["prov_base"]["sample_seq"], 2)

    def test_final_failure_is_logged_once(self):
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "fail | echo ok", self.owner)
        op = cp.colab_grab_tick(self.pid, t=T0)["pools"][self.pid]["dispatched"][0]
        events = []
        with (mock.patch.object(grab, "log_events", side_effect=lambda items, *_: events.extend(items)),
              mock.patch.object(service, "notify") as notify):
            for _ in range(2):
                cp.handle_grab_new_result(self.pid, op["op_id"], dict(ok=False, http_code=401), t=T0 + 1)
        task = cp.get_pool_host_view(self.pid, who=self.owner, t=T0 + 2)["grab"]["tasks"][0]
        self.assertEqual(task["status"], "tripped")
        self.assertTrue(task["last_err"])
        self.assertEqual(len(events), 1)
        notify.assert_called_once()

    def test_repeated_lost_result_retains_reason_and_retry(self):
        _enqueue_pool_job(self.pid, "proj-a", "jobs.txt", "retry | echo ok", self.owner)
        events = []
        with mock.patch.object(grab, "log_events", side_effect=lambda items, *_: events.extend(items)):
            for n in range(3):
                now = T0 + n * 300
                agent.provider_record_heartbeat(self.pid, dict(_sample(now), sessions=[]), provider_id="p1", t=now)
                op = cp.colab_grab_tick(self.pid, t=now)["pools"][self.pid]["dispatched"][0]
                cp.handle_grab_new_result(self.pid, op["op_id"], dict(ok=False, error_kind="lost"), t=now + 1)
                cp.handle_provider_heartbeat(self.pid, dict(_sample(now + 2), sessions=[]), provider_id="p1", t=now + 2)
        self.assertEqual(len(events), 2)
        state = cp.get_pool_host_view(self.pid, who=self.owner, t=now + 2)["grab"]
        task, = state["tasks"]
        self.assertEqual(task["err_count"], 3)
        self.assertIsNone(task["next_retry_at"])
        self.assertEqual(state["next_check_at"], now + 32)
        # 先清掉对账产生的撤销指令，不能把补刷发件箱当成下一次试抢。
        self.assertFalse(cp.colab_grab_tick(self.pid, t=now + 2)["pools"][self.pid]["dispatched"])
        self.assertEqual(cp.next_colab_grab_due_at(now + 2), now + 32)
        self.assertIn("未收到", task["attempt"]["failure_summary"])


class StopRetryTest(MediumTest):
    def setUp(self):
        self.pid, self.owner, _ = _seed_pool_env(self)
        self.name = model.managed_session_prefix("alice") + "demo"
        _seed_created_card(self.pid, self.name)
        self.events = []
        self.enterContext(mock.patch.object(grab, "log_events", side_effect=lambda rows, *_: self.events.extend(rows)))
        self.send = self.enterContext(mock.patch.object(service, "notify"))
        self.op = cp.release_warm_card(self.pid, session_name=self.name, who=self.owner, t=T0)["stop_op_id"]

    def tick(self, now):
        session = dict(name=self.name, origin_op_id="new-" + self.name, endpoint="e1", accel="T4")
        agent.provider_record_heartbeat(self.pid, dict(_sample(now), sessions=[session]), provider_id="p1", t=now)
        cp.colab_grab_tick(self.pid, t=now)
        card, = cp.get_pool_host_view(self.pid, who=self.owner, t=now)["warm_cards"]
        self.assertNotEqual(card["stop_op_id"], self.op)
        self.op = card["stop_op_id"]
        return card

    def test_stop_retry_until_ack_and_replay(self):
        now = T0
        for n in range(1, 5):
            body = dict(op_id=self.op, op="stop", ok=False, session_name=self.name, error="HTTP 503")
            for _ in range(2):
                cp.handle_provider_ack(self.pid, body, provider_id="p1", t=now + 1, rng=random.Random(1))
            now += 400
            card = self.tick(now)
            self.assertEqual(card["stop_fail_count"], n)
            self.assertGreater(card["next_stop_retry_at"], now)
            self.assertIn("503", card["last_stop_error"])
            self.assertEqual(len(self.events), 1)
        self.send.assert_called_once()
        self.assertFalse(set(card_lifecycle.idle_projection(card)).intersection({"last_stop_error", "stop_fail_count", "stop_timeout_count", "release_alerted"}))
        success = dict(op_id=self.op, op="stop", ok=True, confirmed=True, session_name=self.name)
        for _ in range(2):
            cp.handle_provider_ack(self.pid, success, provider_id="p1", t=now + 1)
        self.assertEqual(len(self.events), 2)
        self.assertIn("已确认停卡", self.events[-1]["msg"])
        self.send.assert_called_once()

    def test_no_ack_then_confirmed_absent(self):
        for n in range(1, 4):
            card = self.tick(T0 + n * 90)
            self.assertEqual(card["stop_fail_count"], n)
            self.assertIn("超时", card["last_stop_error"])
        self.assertEqual(len(self.events), 1)
        for now in (T0 + 280, T0 + 281):
            cp.handle_provider_heartbeat(self.pid, dict(_sample(now), sessions=[]), provider_id="p1", t=now)
        self.assertEqual(len(self.events), 2)
        self.assertIn("已确认停卡", self.events[-1]["msg"])
        self.send.assert_not_called()

    def test_query_owner_only_failures_without_raw_error(self):
        fixtures.join_colab_pool(self.pid, "bob", who=self.owner)
        reset = mock.Mock(side_effect=[TimeoutError("合成内容"), OSError("合成内容")])
        self.send.side_effect = RuntimeError("合成内容")
        for i in range(2):
            item = dict(host_id="h", payload=dict(attempt_id="a", gen=i))
            self.assertEqual(dispatch_queue.drain(self.pid, [item], [item], clock=lambda: T0, flush=mock.Mock(),
                                                  reset=reset, start=lambda *_: "已继续", sharing=mock.Mock(), status={}), ["已继续"])
            model._notify_colab_grab("alice", "合成通知")
        with mock.patch.object(grab.budgets, "save_colab", side_effect=ValueError("合成内容")):
            self.assertEqual(grab._save_heartbeat_metrics(self.pid, "alice", T0, dict(usage={"balance": 2})), (False, None))
        failures = cp.get_pool_host_view(self.pid, who=self.owner, t=T0)["provider"]["failures"]
        self.assertEqual(failures["notify"], dict(count=2, last_error="RuntimeError"))
        self.assertEqual(failures["reset"], dict(count=2, last_error="OSError"))
        self.assertEqual(failures["metrics"]["count"], 1)
        self.assertNotIn("合成内容", str(failures))
        self.assertNotIn("failures", cp.get_pool_host_view(self.pid, who="bob", t=T0)["provider"])
        self.assertEqual(self.send.call_count, 2)
