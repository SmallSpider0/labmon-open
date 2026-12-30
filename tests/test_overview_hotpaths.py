"""总览高频唤醒、历史复用与构建中撤权。只用隔离状态和合成数据。"""
from dataclasses import replace
import json
import os
import threading
from types import SimpleNamespace
from unittest import mock

from labmon import agent, colabpool as CLP, ephemeral, overview, projects, serve, state, store, users, util, worker_history
from tests import fixtures
from tests.sizes import MediumTest, SmallTest

NOW = 1_800_000_000


class OverviewWakeTest(SmallTest):
    def setUp(self):
        fixtures.isolated(self)

    def test_bursts_and_active_requests(self):
        ov = serve.Overview([])
        waits = []

        def wait(condition, timeout):
            if condition():
                return True
            waits.append(timeout)
            for _ in range(100):
                ov.wake.set()
            clock.advance(timeout)
            return False

        def once():
            for _ in range(100):
                ov.wake.set()
            if ov.started == 3:
                ov.collect_async(fresh=True)
            if ov.started == 4:
                ov.wake_dirty()
            if ov.started == 5:
                ov.request_stop()

        with (mock.patch.object(ov, "once", side_effect=once),
              mock.patch.object(ov, "after_round"), mock.patch.object(ov.cond, "wait_for", side_effect=wait),
              util.freeze_monotonic() as clock):
            ov.loop()
        self.assertEqual(waits, [serve.MIN_GAP] * 2)
        self.assertEqual((ov.started, ov.runs), (5, 5))

    def test_role_change_bypasses_cooldown(self):
        ov = serve.Overview([])
        ov.wake.set()
        with (mock.patch.object(serve.LS, "flag", side_effect=[False, True]),
              mock.patch.object(ov.cond, "wait_for", side_effect=AssertionError)):
            ov._wait_next()

    def test_registry_sync_does_not_delay_authorization(self):
        cfg = projects.cfg_file("p0")
        cfg.parent.mkdir(parents=True)
        cfg.write_text('id = "p0"')
        with (util.freeze_monotonic(100) as clock,
              mock.patch.object(projects, "file_sig", wraps=projects.file_sig) as stat):
            before = projects.registry_sig()
            stat.reset_mock()
            for _ in range(20):
                self.assertEqual(projects.registered(background=True), ["p0"])
            self.assertEqual({c.args[0] for c in stat.call_args_list}, {projects.root()})
            cfg.write_text('id = "p0"\ntitle = "新标题"')
            self.assertNotEqual(projects.registry_sig(), before)
            cfg.unlink()
            self.assertEqual(projects.registered(), [])
            cfg.write_text('id = "p0"')
            clock.advance(projects._REG_CHECK_S)
            self.assertEqual(projects.registered(background=True), ["p0"])
            projects.cfg_file("p1").parent.mkdir()
            projects.cfg_file("p1").write_text('id = "p1"')
            self.assertEqual(projects.registered(background=True), ["p0", "p1"])


class UsageCacheTest(MediumTest):
    def setUp(self):
        self.tmp = fixtures.isolated(self)
        self.host = dict(id="h0", status=dict(info=dict(gpus=[dict(uuid="g0", i=1)])))
        self.put("first")

    def put(self, name, delta=0):
        row = dict(p="p0", s=NOW - 15 + delta, t=NOW + delta, n=name, st="done", min=1, g=["g0"])
        store.keep_usage("h0", [row], t=NOW + delta)

    def occ(self, since=NOW, **kw):
        return overview.occupancy([self.host], [], since, **kw)["h0"]

    def hist(self, t=NOW):
        return worker_history.resource_history("h1", {"p0"}, t)[0]

    def test_bucket_clips_at_exact_boundary_and_remaps_gpu(self):
        with mock.patch.object(store, "query_usage", wraps=store.query_usage) as read:
            row = self.occ()[0]
            row["g"].clear()
            row["n"] = "changed"
            self.assertEqual(self.occ()[0]["g"], [1])
            self.host["status"]["info"]["gpus"][0]["i"] = 2
            self.assertEqual(self.occ()[0]["g"], [2])
            self.assertEqual(self.occ()[0]["n"], "first")
            self.assertFalse(self.occ(NOW + 0.1))
            self.assertEqual(read.call_count, 1)
            self.put("second", 60)
            self.assertEqual(len(self.occ()), 2)
            self.assertEqual([r["n"] for r in self.occ(NOW + 60)], ["second"])
            self.assertEqual(read.call_count, 3)
            self.assertFalse(self.occ(skip="p0"))

    def test_history_precise_window_and_reset(self):
        with mock.patch.object(store, "usage_rows_by_id", wraps=store.usage_rows_by_id) as read:
            self.hist()[0]["gpus"].clear()
            self.assertEqual(self.hist(NOW + 1)[0]["gpus"], ["g0"])
            self.assertEqual(read.call_count, 1)
            self.put("next", 10)
            self.assertEqual(len(self.hist()), 2)
            self.assertEqual(len(self.hist(NOW + store.USAGE_KEEP_S)), 2)
            self.assertEqual(read.call_count, 2)
            self.assertEqual([r["name"] for r in self.hist(NOW + store.USAGE_KEEP_S + 1)], ["next"])
            self.assertEqual(len(self.hist()), 2)
            self.assertFalse(worker_history.resource_history("h0", {"p0"}, NOW)[0])
            self.assertFalse(worker_history.resource_history("h1", {"p1"}, NOW)[0])

    def test_payload_rechecks_targets_without_rebuilding_unpruned_index(self):
        host = dict(id="h1", standalone=True, platform_kind="other", ssh="u0@h1")
        targets = [dict(id="p0"), dict(id="p1")]
        with (mock.patch.object(store, "usage_rows_by_id", wraps=store.usage_rows_by_id) as read,
              mock.patch.object(store, "usage_index_drop", wraps=store.usage_index_drop) as drop):
            for t in (NOW, NOW + 1, NOW + 2):
                payload = overview._hist_payload(host, targets, t, allowed={"p0"})
                self.assertEqual(payload["rows"][0]["name"], "first")
                self.assertEqual(payload["t"], t)
            self.assertEqual(read.call_count, 1)
            hidden = overview._hist_payload(host, targets, NOW - 10, allowed={"p1"})
            self.assertFalse((hidden or {}).get("rows"))
            drop.assert_not_called()
            self.put("next", 20)
            self.assertEqual(len(overview._hist_payload(host, targets, NOW + 20, allowed={"p0"})["rows"]), 2)
            self.assertEqual(read.call_count, 2)

    def test_state_and_same_inode_db_id(self):
        def check(name):
            self.assertEqual(self.occ()[0]["n"], name)
            self.assertEqual(self.hist()[0]["name"], name)

        check("first")
        with store.colab_write_tx("合成换库") as conn:
            conn.execute("UPDATE store_meta SET val='next' WHERE key='db_id'")
            conn.execute("UPDATE usage SET payload=replace(payload,'first','other')")
        check("other")
        with mock.patch.dict(os.environ, LABMON_STATE=str(self.tmp / "second")):
            self.put("new")
            check("new")
        check("other")


class OverviewVersionTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self, reset_overview=True)
        fixtures.add_account("u0", "admin")
        fixtures.add_account("u1", "user")
        fixtures.add_account("u2", "user")
        self.token = fixtures.make_token("u1", "user", ["read"])
        self.who = users.ident({"Authorization": "Bearer " + self.token})
        projects.put_config("p0", 'id = "p0"\n', owner="u1")
        self.pid = CLP.ensure_pool("u2")["pool_id"]
        fixtures.join_colab_pool(self.pid, "u1", who="u2")
        self.snap = dict(generated=NOW, projects=[dict(id="p0", title="私有标题")], hosts=[], occ={})
        state.save_json(state.overview_snapshot_path(), self.snap)
        serve._OVERVIEW_CACHE.clear()
        self.addCleanup(serve._OVERVIEW_CACHE.clear)

    def read(self, who=None, ov=None):
        return json.loads(serve._packed_raw(serve._overview_packed(who or self.who, ov)))

    def progress(self, n):
        with store.colab_write_tx("合成进度") as conn:
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?",
                         (json.dumps({"balance": n, "grab": {"last_observed_at": n}}), self.pid))
            store.colab_bump_gen(conn)
            store.colab_bump_gen(conn, kind="balance")
        serve.log_events([dict(kind="config", msg="合成变更")])

    def test_churn_writes_cache_and_only_refreshes_live_fields(self):
        live = CLP.overview_pools_for_user
        calls = []

        def update(*a, **kw):
            result = live(*a, **kw)
            calls.append(1)
            self.progress(len(calls))
            result[0]["secret"] = "不可见"
            return result

        with (mock.patch.object(users, "view", wraps=users.view) as full,
              mock.patch.object(CLP, "overview_pools_for_user", side_effect=update)):
            for i in range(3):
                out = self.read()
                self.assertEqual(len(serve._OVERVIEW_CACHE), 1)
                self.assertNotIn("secret", out["colab_pools"][0])
                pool = next(p for p in out["colab_pools"] if p["pool_id"] == self.pid)
                self.assertEqual(pool["balance"], i or None)
            self.assertEqual((full.call_count, len(calls)), (1, 3))
        expected = users.view(self.who, serve.live_snapshot(), lite=True)
        self.assertEqual(self.read(), json.loads(json.dumps(expected)))
        with mock.patch.object(users, "overview_live", side_effect=AssertionError):
            self.read()

    def test_membership_removed_during_refresh(self):
        self.read()
        self.progress(1)
        entered, released = threading.Event(), threading.Event()
        live = CLP.overview_pools_for_user

        def block(*a, **kw):
            out = live(*a, **kw)
            entered.set()
            self.assertTrue(released.wait(5))
            return out

        def revoke():
            try:
                if entered.wait(5):
                    CLP.leave_pool(self.pid, who=self.who)
            finally:
                released.set()

        thread = threading.Thread(target=revoke)
        thread.start()
        try:
            with mock.patch.object(CLP, "overview_pools_for_user", side_effect=block):
                result = self.read()
        finally:
            thread.join()
        self.assertNotIn(self.pid, json.dumps(result))
        self.assertEqual(self.read(), result)

    def test_lease_release_and_transfer_during_build(self):
        lease = CLP.acquire_lease(self.pid, "p0", "h0", holder="u1")
        project = users.view
        calls = []

        def update(*a, **kw):
            out = project(*a, **kw)
            calls.append(1)
            if len(calls) == 1:
                CLP.release_lease(lease["lease_id"])
                out["old"] = True
            elif len(calls) == 2:
                projects.set_owner("p0", "u2", "u0")
            return out

        with mock.patch.object(users, "view", side_effect=update):
            result = self.read()
        self.assertEqual(len(calls), 3)
        self.assertNotIn("old", result)
        self.assertFalse(result["projects"])
        self.assertEqual(result, self.read())

    def test_lease_expires_without_a_write(self):
        lease = CLP.acquire_lease(self.pid, "p0", "h0", holder="u1")
        with store.colab_write_tx("合成租约期限") as conn:
            conn.execute("UPDATE colab_leases SET expires_at=? WHERE lease_id=?", (NOW + 1, lease["lease_id"]))
        with (util.freeze_clock(NOW) as clock, mock.patch.object(users, "view", wraps=users.view) as full):
            self.read()
            self.read()
            before = store.colab_queue_sig()
            clock.advance(1)
            self.read()
            self.assertEqual(store.colab_queue_sig(), before)
            self.assertEqual(full.call_count, 2)

    def test_transient_lease_cannot_authorize_return(self):
        view = users.view
        calls = []

        def temporary(*a, **kw):
            calls.append(1)
            if len(calls) > 1:
                return view(*a, **kw)
            lease = CLP.acquire_lease(self.pid, "p0", "h0", holder="u1")
            out = view(*a, **kw)
            CLP.release_lease(lease["lease_id"])
            return dict(out, old=True)

        with mock.patch.object(users, "view", side_effect=temporary):
            self.assertNotIn("old", self.read())
        self.assertEqual(len(calls), 2)

    def test_usage_changes_reproject_on_next_request(self):
        view = users.view
        calls = []

        def append(*a, **kw):
            out = view(*a, **kw)
            calls.append(1)
            store.keep_usage("h0", [dict(p="p0", n=str(len(calls)), s=NOW - 1, t=NOW, st="done")], t=NOW)
            return out

        with mock.patch.object(users, "view", side_effect=append):
            for n in (1, 2):
                self.read()
                self.assertEqual(len(calls), n)
                self.assertEqual(len(serve._OVERVIEW_CACHE), 1)

    def test_slot_change_without_membership_change(self):
        def slots(items):
            card = dict(host_id="h0", instance_id="i0", slot_batch=True, slot_states=items)
            with store.colab_write_tx("合成卡槽") as conn:
                conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?",
                             (json.dumps({"grab": {"warm_cards": {"s0": card}}}), self.pid))
                store.colab_bump_gen(conn)

        self.snap["hosts"] = [dict(id="h0", instance_id="i0", project="p0", ephemeral=True, colab_pool=self.pid)]
        state.save_json(state.overview_snapshot_path(), self.snap)
        with mock.patch.object(CLP, "overview_pools_for_user", return_value=[]):
            slots([dict(project="p0", attempt_id="a0")])
            self.assertEqual(self.read()["hosts"][0]["id"], "h0")
            slots([])
            self.assertFalse(self.read()["hosts"])

    def test_scope_churn_fails_closed(self):
        ov = serve.Overview([])
        project = users.view

        def change(*a, **kw):
            out = project(*a, **kw)
            ov.deleted ^= {"p0"}
            return out

        with mock.patch.object(users, "view", side_effect=change), self.assertRaises(users.Denied) as denied:
            self.read(ov=ov)
        self.assertEqual(denied.exception.code, 503)
        self.assertFalse(serve._OVERVIEW_CACHE)

    def test_http_etag_languages_viewers_and_preflight_revocation(self):
        with mock.patch.object(users, "view", wraps=users.view) as full:
            code, headers, raw = fixtures.memory_request("/overview.json", self.token)
            self.assertEqual(code, 200)
            self.assertIn("私有标题", raw.decode())
            self.assertEqual(fixtures.memory_request("/overview.json", self.token, etag=headers["ETag"])[0], 304)
            self.read(replace(self.who, lang="en"))
            self.read(replace(self.who, lang="zh-CN"))
            self.assertEqual(full.call_count, 2)
            other = fixtures.make_token("u2", "user", ["read"])
            self.assertNotIn("私有标题", fixtures.memory_request("/overview.json", other)[2].decode())
        users.revoke("u1", "u0")
        with self.assertRaises(users.Denied) as failure:
            self.read()
        self.assertEqual(failure.exception.code, 401)

    def test_primary_changes_during_refresh(self):
        self.read()
        self.progress(1)
        refresh = users.overview_live

        def switch(*a, **kw):
            out = refresh(*a, **kw)
            if kw.get("refresh"):
                state.save_json(serve.LS._file(), dict(role="standby", id="b0"))
                out["old"] = True
            return out

        with mock.patch.object(users, "overview_live", side_effect=switch):
            result = self.read()
        self.assertNotIn("old", result)
        self.assertEqual(result["server"]["role"], "standby")
        self.assertEqual(result, self.read())

    def test_provider_heartbeat_wakes_only_on_transition(self):
        token, _ = agent.issue_provider_token(self.pid, "u2")
        wake = threading.Event()
        board = SimpleNamespace(overview=SimpleNamespace(wake=wake), min_client_commit=None, shutdown_ev=threading.Event())

        def post(seq):
            wake.clear()
            body = dict(sample_id=str(seq), sample_seq=seq, observed_at=seq, sessions=[], reconciled=True, sync_protocol=1)
            code, _, _ = fixtures.memory_request("/api/colab/provider/heartbeat", token, body=body, board=board)
            self.assertEqual(code, 200)
            return wake.is_set()

        self.assertTrue(post(1))
        self.assertFalse(post(1))
        self.assertFalse(post(2))

    def test_instance_heartbeat_and_reassignment(self):
        rec = dict(host_id="h0", project="p0", state="online", instance_id="i0", colab_pool=self.pid)
        path = ephemeral._file("h0")
        state.save_json(path, rec)
        with mock.patch.object(users, "view", wraps=users.view) as full:
            self.read()
            state.save_json(path, dict(rec, last_seen=NOW))
            self.read()
            self.assertEqual(full.call_count, 1)
            state.save_json(path, dict(rec, instance_id="i1"))
            self.read()
            self.assertEqual(full.call_count, 2)
