"""总览冷读合并、池投影和用量索引回归。"""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import threading
from unittest import mock

from labmon import colabpool as CLP, ephemeral as EP, projects, queuectl, serve, state, store, users, worker_history
from labmon.colab_pool import budgets, pools, schedule, views
from tests import fixtures
from tests.sizes import MediumTest

NOW = 1_800_000_000


def viewer(name):
    return users.Ident(name, "user", frozenset({"read", "project"}), "token", "test")


class PoolOverviewTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self, reset_overview=True)
        self.who = viewer("u0")
        fixtures.add_account("u3", "admin", t=NOW)
        for name in ("u0", "u1", "u2"):
            fixtures.add_account(name, "user", t=NOW)
        projects.put_config("demo", 'id = "demo"\ntitle = "示例"\n', owner="u0")
        for name in ("u0", "u1"):
            pid = CLP.ensure_pool(name)["pool_id"]
            if name != "u0":
                fixtures.join_colab_pool(pid, "u0", who=name)
            queuectl.new_queue(self.who, "demo", pid, "jobs.txt")
            queuectl.add_jobs(self.who, "demo", pid, "jobs.txt", ["task | echo ok"])

    def overview(self):
        return CLP.overview_pools_for_user(self.who, snap={"generated": NOW})

    def test_pool_work_and_visibility(self):
        expected = self.overview()
        with (mock.patch.object(pools, "_norm_colab_grab", wraps=pools._norm_colab_grab) as norm,
              mock.patch.object(views, "_norm_colab_grab", wraps=views._norm_colab_grab) as extra,
              mock.patch.object(worker_history, "resource_history", wraps=worker_history.resource_history) as history,
              mock.patch.object(json, "loads", wraps=json.loads) as loads):
            actual = self.overview()
        self.assertEqual(actual, expected)
        self.assertEqual(norm.call_count + extra.call_count, 2)
        history.assert_called_once_with("", {"demo"}, NOW)
        self.assertLessEqual(loads.call_count, 6)
        self.assertEqual([p["waiting_total"] for p in actual], [1, 1])
        for p in actual:
            public = CLP.get_pool(p["pool_id"], for_viewer=self.who, include_ledger=True, t=NOW)
            for k in ("drive_summary", "drive_storage", "cu_summary", "effective_targets"):
                self.assertEqual(p[k], public[k])
            self.assertEqual("web_guide" in p["grab_progress"], p["is_owner"])
            self.assertEqual("lots" in p, p["is_owner"])
            self.assertEqual(p["manual_online"], [])
            self.assertNotIn("provider_state", p)
            self.assertIn("timeline", p)
        self.who = viewer("u2")
        self.assertEqual([p["owner"] for p in self.overview()], ["u2"])
        self.who = replace(viewer("u3"), role="admin", view_scope="all")
        observed = [p for p in self.overview() if not p["is_owner"]]
        self.assertEqual(len(observed), 2)
        self.assertTrue(all("lots" not in p and "drive" not in p for p in observed))

    def test_distinct_history_limits_and_running_projects(self):
        projects.put_config("second", 'id = "second"\ntitle = "另一个项目"\n', owner="u0")
        pid = "colab:u0"
        queuectl.new_queue(self.who, "second", pid, "jobs.txt")
        queuectl.add_jobs(self.who, "second", pid, "jobs.txt", ["busy | echo ok"])
        CLP.record_attempt_start(pid, "second", "jobs.txt", "busy", host_id="synthetic", accel="T4", t=NOW-10)
        rows = [dict(s=NOW-i, t=NOW-i+1, p=p, n=p, min=1) for i, p in enumerate(("second", "demo"), 2)]
        store.keep_usage("src", rows, t=NOW)
        with mock.patch.object(worker_history, "HIST_SHARED_MAX", 1):
            with store.colab_read_conn() as conn:
                histories = schedule.packing_histories(conn, [pid, "colab:u1"], NOW)
            for key, expected in ((pid, "second"), ("colab:u1", "demo")):
                self.assertEqual(histories[key], schedule.packing_history(key, NOW))
                self.assertEqual([r["project"] for r in histories[key][0]], [expected])

    def test_membership_and_share_signature(self):
        def signature():
            return serve._overview_cache_parts(self.who, (1, 2, 3))[1]

        pools_sig = CLP.viewer_pools_sig(self.who)
        with mock.patch.object(CLP, "viewer_pools_sig", wraps=CLP.viewer_pools_sig) as read:
            before = signature()
            read.assert_called_once_with(self.who)
        self.assertIn(pools_sig, before)
        with store.colab_write_tx("合成分享变更") as conn:
            conn.execute("UPDATE colab_drive_shares SET generation=generation+1 WHERE user=?", (self.who.name,))
        after = signature()
        self.assertNotEqual(before, after)
        fixtures.join_colab_pool("colab:u0", "u2", who="u0")
        self.assertNotEqual(after, signature())
        self.assertIn("u2", self.overview()[0]["members"])

    def test_saved_summary_reuse(self):
        with mock.patch.object(budgets, "_read_colab_file", wraps=budgets._read_colab_file) as read:
            before = EP.colab_sig("u0")
            self.assertEqual(EP.colab_sig("u0"), before)
            read.assert_called_once_with("u0")
            with store.colab_write_tx("合成余额变更") as conn:
                conn.execute("UPDATE colab_pools SET provider_state=? WHERE owner=?", ('{"balance":1}', "u0"))
                store.colab_bump_gen(conn)
            self.assertEqual(EP.colab_sig("u0")[0], "pool")
            self.assertEqual(read.call_count, 2)


class OverviewCacheTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self, reset_overview=True)
        self.cache = OrderedDict()
        self.who = viewer("u0")

    def concurrent(self, fn, on_wait=lambda: None):
        """等第二个请求进入同键等待，再放行第一个请求。"""
        entered = threading.Barrier(2, timeout=10)
        waiting = threading.Barrier(2, timeout=10)
        release = threading.Event()

        def block():
            if release.is_set():
                return
            entered.wait()
            release.wait()

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(fn, block)
            try:
                entered.wait()
                event, = state._FLIGHTS.values()
                wait = event.wait

                def observe():
                    waiting.wait()
                    return wait()

                with mock.patch.object(event, "wait", observe):
                    second = executor.submit(fn, lambda: None)
                    waiting.wait()
                    on_wait()
            finally:
                release.set()
            return first, second

    def test_single_build_and_waiter_rechecks(self):
        builds, versions = [], []
        version = [1]

        def load(block):
            def parts(u):
                versions.append(version[0])
                return ("k",), tuple(version)

            def build(u):
                builds.append(version[0])
                block()
                return version[0]
            return serve._ver_cache_load(self.cache, 8, self.who, parts, build)[0]

        self.assertEqual([f.result() for f in self.concurrent(load)], [1, 1])
        self.assertEqual(builds, [1])
        self.assertEqual(versions, [1, 1, 1, 1])
        self.cache.clear()
        results = self.concurrent(load, lambda: version.__setitem__(0, 2))
        self.assertEqual([f.result() for f in results], [2, 2])
        self.assertEqual(list(self.cache.values()), [((2,), 2)])

    def test_revoke_while_waiting(self):
        fixtures.add_account("u0", "admin", t=NOW)
        token, _ = users.token_add("u0", "test", ["read"])
        self.who = users.ident({"Authorization": "Bearer " + token})

        def load(block):
            def build(u):
                block()
                return 1
            return serve._ver_cache_load(self.cache, 8, self.who, lambda u: (("k",), users.perm_sig(u)), build, need="read")

        for f in self.concurrent(load, lambda: users.revoke("u0", "u0")):
            self.assertIsInstance(f.exception(), users.Denied)
        self.assertFalse(self.cache)

    def test_exception_wakes_waiter(self):
        calls = []

        def load(block):
            def build(u):
                calls.append(1)
                block()
                if len(calls) == 1:
                    raise ValueError
                return 2
            return serve._ver_cache_load(self.cache, 8, self.who, lambda u: (("k",), ()), build)[0]

        first, second = self.concurrent(load)
        self.assertIsInstance(first.exception(), ValueError)
        self.assertEqual(second.result(), 2)
        self.assertFalse(state._FLIGHTS)

    def test_independent_viewers_build_concurrently(self):
        ready = threading.Barrier(2, timeout=10)

        def build(u):
            ready.wait()
            return u.name

        def load(name):
            return serve._ver_cache_load(self.cache, 8, viewer(name), lambda u: (("k",), ()), build)[0]

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(list(executor.map(load, ["u0", "u1"])), ["u0", "u1"])

    def test_identity_and_non_permission_churn(self):
        who = self.who
        admin = replace(who, role="admin")
        for i, user in enumerate((who, viewer("u1"), admin, replace(admin, view_scope="all"), replace(who, lang="en"),
                                  replace(who, scopes=frozenset({"read"})))):
            result, _ = serve._ver_cache_load(self.cache, 8, user, lambda u: (("k",), ()), lambda u: i)
            self.assertEqual(result, i)
        # 同用户同权限的不同 session key 应复用同一缓存，不拆散 LRU 或 singleflight
        reused, _ = serve._ver_cache_load(self.cache, 8, replace(who, key="other"), lambda u: (("k",), ()), lambda u: 99)
        self.assertEqual(reused, 0)
        self.cache.clear()
        versions = iter(range(6))
        build = mock.Mock(return_value=1)
        result, _ = serve._ver_cache_load(self.cache, 8, who, lambda u: (("k",), (next(versions),)), build)
        self.assertEqual((result, build.call_count), (1, 3))
        self.assertFalse(self.cache)

    def test_snapshot_cold_read_and_update(self):
        path = state.state_dir() / "snapshot.json"
        state.save_json(path, {"v": 1})
        read = state.load_json
        calls = []

        def decode(path, default):
            calls.append(1)
            value = read(path, default)
            local.pause()
            return value

        local = threading.local()

        def load(block):
            local.pause = block
            return state.cached_json(path)

        with mock.patch.object(state, "load_json", decode):
            first, second = self.concurrent(load)
            first.result()["v"] = 0
            self.assertEqual(second.result(), {"v": 1})
            self.assertEqual(calls, [1])
            state.save_json(path, {"v": 2})
            first, second = self.concurrent(load, lambda: state.save_json(path, {"v": 3}))
            self.assertEqual(first.result(), {"v": 2})
            self.assertEqual(second.result(), {"v": 3})
            self.assertEqual(state.snapshot(), {"v": 3})
            self.assertEqual(len(calls), 3)

    def test_pause_deadline(self):
        path = state.state_dir() / "snapshot.json"
        with serve.AN.util.freeze_clock(NOW) as clock:
            for delta in (1, 2):
                state.save_json(path, {"target_pause": {"a": {"until": NOW + delta}}})
                self.assertEqual(serve.AN.cache_sig()[-1], (("a", NOW + delta),))
            clock.advance(2)
            self.assertEqual(serve.AN.cache_sig()[-1], ())


class UsageIndexTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self)

    def test_latest_spec_append_delete_and_window(self):
        def row(i, end, rate, **kw):
            return dict(n=str(i), s=NOW - 100 + i, t=end, cu_rate=rate, accel="T4", **kw)

        queue = EP.EPHEMERAL_QUEUE
        store.keep_usage("src", [row(1, NOW-10, 1, eph=1), row(2, NOW, 2, queue=queue),
                                 row(3, NOW+1, 8), row(4, NOW+1, True, eph=1)], t=NOW)
        with mock.patch.object(store, "query_usage", side_effect=AssertionError):
            self.assertEqual(EP.spec_cu_rates(NOW), {"T4": 2})
            index = store._UIDX["spec_cu_rates"][2]
            store.keep_usage("other", [dict(n="x", s=NOW, t=NOW+1)], t=NOW)
            with mock.patch.object(budgets, "_add_spec_rates", wraps=budgets._add_spec_rates) as add:
                self.assertEqual(EP.spec_cu_rates(NOW), {"T4": 2})
                add.assert_not_called()
            store.keep_usage("src", [row(5, NOW+5, 3, eph=1), row(6, NOW+5, 4, eph=1)], t=NOW)
            self.assertEqual(EP.spec_cu_rates(NOW), {"T4": 4})
            self.assertIs(store._UIDX["spec_cu_rates"][2], index)
            store.drop_usage_rows("src", {(NOW-100+i, str(i), "", "") for i in (5, 6)})
            self.assertEqual(EP.spec_cu_rates(NOW+86400, days=1), {"T4": 2})
            self.assertIsNot(store._UIDX["spec_cu_rates"][2], index)
            self.assertEqual(EP.spec_cu_rates(NOW+86401, days=1), {})
            store.drop_usage_rows("src", {(NOW-98, "2", "", queue)})
            self.assertEqual(EP.spec_cu_rates(NOW), {"T4": 1})

    def test_history_skips_unrelated_payloads(self):
        rows = [dict(s=NOW-i, t=NOW, p="demo", n=str(i)) for i in range(1, 6)]
        rows[0]["oom"] = False
        store.keep_usage("src", rows, t=NOW)
        with mock.patch.object(json, "loads", wraps=json.loads) as loads:
            picked = worker_history._hist_pick("", {"demo"}, NOW)
        self.assertEqual([r["n"] for _, r in picked], ["1"])
        self.assertEqual(loads.call_count, 2)
