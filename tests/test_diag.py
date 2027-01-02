"""隔离快照与临时看板的只读诊断。"""
from contextlib import redirect_stdout
from io import StringIO
import json
import time
from types import SimpleNamespace
from unittest.mock import patch

from labmon.colab_pool import model, pools
from tests import fixtures
from tests.sizes import MediumTest
from labmon import __main__, deploy, diag, ephemeral, projects, serve, state, store


class DiagnosticTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self)
        self.now = time.time()
        good = fixtures.host_entry({"id": "node-ok"}, {"t": self.now})
        bad = fixtures.host_entry({"id": "node-bad"}, {
            "t": self.now, "room": {"unacct": [0]}, "info": {"started": self.now, "gpus": [{"uuid": "gpu-x", "i": 0}]},
            "forecast_diag": {"reason": "hit", "elapsed_ms": 15, "args": "--key SECRET"},
        })
        bad.update(ack="Authorization: Bearer SECRET", probe_error="\n超时 --secret SECRET",
                   ka="-----BEGIN PRIVATE KEY-----\nSECRET", worker_alive=True)
        state.save_json(state.state_dir() / "snapshot.json", dict(hosts=[good, bad], generated=self.now, projects=[]))

    def test_storage_and_baseline(self):
        store.append_events([dict(t=self.now, kind="host_down")] * 3)
        with store.colab_write_tx() as conn:
            conn.execute('CREATE TABLE "extra-table"(n INTEGER)')
            conn.execute('INSERT INTO "extra-table" VALUES (1)')
        stats = store.stats()
        self.assertEqual(stats["rows"]["extra-table"], 1)
        self.assertIn("colab_pools", stats["rows"])
        self.assertNotIn("sqlite_sequence", stats["rows"])
        self.assertGreater(stats["db_bytes"], 0)
        self.assertGreaterEqual(stats["wal_bytes"], 0)
        self.assertEqual(stats["event_kinds"], {"host_down": 3})
        baseline = deploy.diag()
        with patch.object(deploy, "diag", return_value=baseline) as read:
            out = diag.system_diag("process,storage", limit=1)
        read.assert_called_once_with()
        self.assertEqual(out["summary"]["threads"], len(baseline["threads"]))
        self.assertEqual(out["process"]["rss_mb"], baseline["rss_mb"])
        self.assertEqual(out["storage"]["rows"]["omitted"], len(stats["rows"]) - 1)
        self.assertEqual(out["storage"]["event_kinds"]["items"][0]["count"], 3)

    def test_events_and_hosts(self):
        row = dict(kind="host_down", host="node-bad", who="user-x", project="proj-x", reason_key="timeout",
                   msg="oauth SECRET webhook=https://invalid/SECRET", argv=["--password", "SECRET"])
        store.append_events([dict(row, t=self.now - i) for i in range(300)] +
                            [dict(row, kind="host_up", t=self.now), dict(row, t=self.now - 5000)])
        out = diag.system_diag("hosts,events,forecast", limit=1, redact=True)
        self.assertEqual(out["summary"]["hosts_ok"], 1)
        self.assertEqual(len(diag.system_diag("hosts", False)["hosts"]["items"]), 2)
        host = out["hosts"]["items"][0]["id"]
        self.assertEqual(host, out["forecast"]["items"][0]["host"])
        event = out["events"]["items"][0]
        self.assertEqual((event["count"], event["target"]), (300, host))
        self.assertAlmostEqual(event["last_t"] - event["first_t"], 299)
        self.assertTrue(out["events"]["truncated"])
        self.assertEqual(out["events"]["omitted"], 1)
        self.assertEqual(event["sample"]["who"], "u1")
        self.assertEqual(event["sample"]["project"], "p1")
        for word in ("SECRET", "node-bad", "proj-x", "user-x"):
            self.assertNotIn(word, json.dumps(out))
        self.assertNotIn("SECRET", json.dumps(diag.system_diag("events")))

    def test_hostlog_in_system_and_bundle(self):
        token = fixtures.make_token("user-x")
        for hid in ("node-ok", "node-bad"):
            store.keep_hostlog(hid, [dict(t=self.now, kind="failed", msg="timeout SECRET")], t=self.now)
        events = diag.system_diag("events")["events"]["items"]
        self.assertEqual({e["target"] for e in events}, {"node-ok", "node-bad"})
        self.assertEqual([e["target"] for e in diag.host_diag("node-ok")["events"]["items"]], ["node-ok"])

        def call(method, path, body, *, admin):
            code, data = self.request(path, token)
            self.assertEqual(code, 200)
            return data

        buf = StringIO()
        with redirect_stdout(buf), patch.object(__main__.client, "call", call):
            self.assertEqual(__main__.main(["diag", "bundle"]), 0)
        items = json.loads(buf.getvalue())["events"]["items"]
        self.assertEqual({e["sample"]["error"] for e in items}, {"timeout"})
        self.assertEqual(len(items), 2)
        self.assertNotIn("node-", buf.getvalue())
        self.assertNotIn("SECRET", buf.getvalue())

    def test_live_overview_before_next_collection(self):
        token = fixtures.make_token("user-x")
        snap = state.snapshot()
        snap["projects"] = [{"id": "old"}, {"id": "deleted"}]
        state.save_json(state.state_dir() / "snapshot.json", snap)
        overview = serve.Overview([SimpleNamespace(id="new")])
        overview.deleted = frozenset({"deleted"})
        with patch.object(serve.LS, "primary", return_value=True), \
                patch.object(projects, "archived_rows", return_value=[{"id": "old"}]), \
                patch.object(overview, "proj_info", return_value=[{"id": "new"}]):
            live = serve.live_snapshot(overview)
            self.assertEqual([p["id"] for p in live["projects"]], ["new"])
            viewer = serve.U.ident({"Authorization": "Bearer " + token})
            view = serve.U.view(viewer, live, lite=True)
            code, out = self.request("/api/admin/diag/projection?target=overview&lite=1", token, overview=overview)
            self.assertEqual(code, 200)
            for key in ("projects", "archived"):
                self.assertEqual(out["raw_counts"][key], len(live[key]))
                self.assertEqual(out["view_counts"][key], len(view[key]))
            self.assertEqual(self.request("/api/admin/diag", token, overview=overview)[1]["summary"]["projects"], 1)
        self.assertEqual(state.snapshot(), snap)

    def test_held_launch_remains_abnormal_until_reservation_ends(self):
        card = dict(state="reconcile_hold", hold_from="launch_timeout", pending_job={"job_id": 1},
                    assigned_at=self.now - 300, launch_deadline=self.now)
        held = diag._card(card, self.now, diag._names(True), {})
        self.assertTrue(held["launch_overdue"])
        self.assertTrue(held["abnormal"])
        self.assertEqual(held["state"], "reconcile_hold")
        card.update(last_probe_error="timeout", process_started=False)
        self.assertTrue(diag._probe_failed(card, {}))
        card.pop("pending_job")
        self.assertFalse(diag._probe_failed(card, {}))
        self.assertFalse(diag._card(card, self.now + 1, diag._names(True), {})["launch_overdue"])

    def test_recovered_launch_and_keepalive(self):
        card = dict(state="busy", agent_launched=True, warm_agent_ready=True, host_id="node-ok",
                    instance_id="vm-x", launch_op_id="op-x", assigned_at=self.now - 100,
                    last_probe_error="操作超时 SECRET", probe_error_count=1)
        ops = {}
        grab = dict(warm_cards={"session-x": card}, processed_ops=ops)

        def inspect():
            with store.colab_write_tx() as conn:
                pid = pools._ensure_pool_row_in_tx(conn, "user-x", t=self.now)
                conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(dict(grab=grab)), pid))
            with patch.object(diag.agent, "provider_status", return_value=dict(last_seen=self.now, reconciled=True)):
                out = diag.system_diag("colab", only_abnormal=False)
            instance = out["colab"]["items"][0]["instances"]["items"][0]
            self.assertEqual(out["summary"]["pools_ok"], int(not instance["abnormal"]))
            self.assertEqual(instance, diag.host_diag("node-ok")["instance"])
            return instance

        recovered = inspect()
        self.assertEqual(recovered["error"], "超时")
        self.assertFalse(recovered["abnormal"])
        self.assertIsNone(recovered["stalled_s"])
        card["last_probe_error_at"] = self.now - 30
        self.assertGreaterEqual(inspect()["stalled_s"], 30)
        ops["ka"] = dict(at=self.now - 60, op="keepalive", result=dict(session_name="session-x", status="alive"))
        self.assertTrue(inspect()["abnormal"])
        ops["ka"]["at"] = self.now
        self.assertFalse(inspect()["abnormal"])
        ops["ka"]["result"]["ignored_instance_mismatch"] = True
        self.assertTrue(inspect()["abnormal"])
        ops.clear()
        rec = dict(instance_id="vm-x", state="online", synced_once=True, last_seen=self.now)
        state.save_json(ephemeral._file("node-ok"), dict(rec, instance_id="vm-old"))
        self.assertTrue(inspect()["abnormal"])
        state.save_json(ephemeral._file("node-ok"), rec)
        self.assertFalse(inspect()["abnormal"])
        card.update(guard_state="rescuing", guard_reason="result_unconfirmed", rescue_started_at=self.now - 10)
        rescue = inspect()
        self.assertTrue(rescue["abnormal"])
        self.assertLess(rescue["stalled_s"], 30)

    def test_host(self):
        self.assertEqual(set(diag.system_diag()), {"summary", "anomalies"})
        out = diag.host_diag("node-bad", redact=True)
        self.assertEqual(out["forecast_diag"]["reason"], "hit")
        self.assertEqual(out["gpu_count"], 1)
        self.assertEqual(out["unacct"], 1)
        self.assertEqual(out["probe_error"], "超时")
        self.assertEqual(out["probe_generation"], self.now)
        self.assertNotIn("SECRET", json.dumps(out))
        self.assertFalse(store.db_path().exists())

    def test_projection(self):
        fixtures.make_token("user-x")
        fixtures.make_token("user-y", "user", ("read",))
        raw = dict(id="proj-x", generated=self.now, hosts=[], lanes=[], jobs=[
            dict(id="job-x", status="done", end_ts=10), dict(id="job-y", status="running")])
        state.save_json(projects.out_dir("proj-x") / "snapshot.json", raw)
        out = diag.projection_diag("project:proj-x", "user-x", lite=True, redact=True)
        self.assertEqual(out["raw_counts"]["jobs"], 2)
        self.assertEqual(out["view_counts"]["jobs"], 1)
        self.assertEqual(out["lite_meta"]["jobs_omitted"], 1)
        self.assertEqual(out["omitted_by_reason"], {"lite": 1})
        self.assertNotIn("job-x", json.dumps(out))
        hidden = diag.projection_diag("project:proj-x", "user-y", lite=True, limit=1)
        self.assertEqual(hidden["omitted_by_reason"], {"project_access": 2})
        self.assertEqual(hidden["samples"]["omitted"], 1)
        store.append_events([dict(kind="op_start", t=self.now, who="user-x")])
        diff = diag.projection_diag("records", "user-y")
        self.assertEqual(diff["omitted_by_reason"], {"visibility": 1})
        self.assertEqual(diff["view_counts"]["records"], 0)

    def test_overview_and_legacy_files_are_read_only(self):
        fixtures.make_token("user-x")
        legacy = model._legacy_users_dir() / "user-x.json"
        state.save_json(legacy, {"owner": "user-x"})
        events = state.state_dir() / "events.jsonl"
        events.write_text(json.dumps(dict(kind="host_up", t=self.now)) + "\n")
        diff = diag.projection_diag("overview", "user-x", lite=True)
        self.assertEqual(diff["raw_counts"]["hosts"], 2)
        self.assertIn("series_omitted", diff["lite_meta"])
        self.assertEqual(diag.system_diag("events")["events"]["items"], [])
        self.assertTrue(legacy.exists() and events.exists())
        self.assertFalse(store.db_path().exists())

    def test_launch_details_only_for_pool_owner(self):
        card = dict(host_id="node-bad", instance_id="vm-x", state="launching", launch_op_id="op-x",
                    probe_stage="kernel_budget", probe_cause="create_limit_600s", exec_state="not_sent",
                    create_count_60s=True, create_count_600s=4, launch_probe_count=4,
                    launch_probe_first_stage="SECRET", launch_lost_count=1, probe_error_count=3)
        with store.colab_write_tx() as conn:
            pid = pools._ensure_pool_row_in_tx(conn, "user-x", t=self.now)
            data = json.dumps(dict(grab=dict(warm_cards={"session-x": card})))
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (data, pid))
        for viewer in (None, "user-y", "user-x"):
            host = diag.host_diag("node-bad", viewer=viewer)
            system = diag.system_diag("colab", only_abnormal=False, viewer=viewer)
            for item in (host["instance"], system["colab"]["items"][0]["instances"]["items"][0]):
                if viewer != "user-x":
                    self.assertFalse(set(pools.launch_diagnostics({})).intersection(item))
                    continue
                self.assertEqual(item["probe_cause"], "create_limit_600s")
                self.assertIsNone(item["create_count_60s"])
                self.assertIsNone(item["launch_probe_first_stage"])
                self.assertEqual((item["launch_probe_count"], item["probe_error_count"], item["launch_lost_count"]), (4, 3, 1))

    def test_pool_receipts_and_redaction(self):
        fixtures.make_token("user-x")
        card = dict(host_id="node-bad", instance_id="vm-x", state="launching", launch_op_id="op-x",
                    last_probe_error_at=self.now - 30, last_probe_error="timeout --auth SECRET")
        grab = dict(lease_frozen=True, warm_cards={"session-x": card}, processed_ops={
            "op-x": dict(at=self.now, op="launch_worker", result={"launched": True}),
            "op-y": dict(at=self.now, op="keepalive", result={"session_name": "session-x", "status": "probe_error"})})
        with store.colab_write_tx() as conn:
            pid = pools._ensure_pool_row_in_tx(conn, "user-x", t=self.now)
            conn.execute("UPDATE colab_pools SET provider_state=? WHERE pool_id=?", (json.dumps(dict(grab=grab)), pid))
        data = diag.system_diag("colab,hosts", redact=True)
        pool = data["colab"]["items"][0]
        self.assertEqual(pool["blocks"]["dispatch"], "lease_frozen")
        card = pool["instances"]["items"][0]
        self.assertEqual(card["host"], data["hosts"]["items"][0]["id"])
        self.assertGreaterEqual(card["stalled_s"], 30)
        host = diag.host_diag("node-bad", redact=True)
        self.assertEqual((host["ack"], host["ka"], host["probe_error"]), ("ok", "probe_error", "timeout"))
        for word in ("user-x", "vm-x", "session-x", "SECRET"):
            self.assertNotIn(word, json.dumps([host, data]))

    def request(self, path, token, entry="lan", overview=None):
        h = object.__new__(serve.Handler)
        h.path, h.command = path, "GET"
        h.headers = {"Authorization": "Bearer " + token}
        h.server = SimpleNamespace(entry=entry, board=SimpleNamespace(min_client_commit=None, overview=overview or serve.Overview([]), projects={}))
        result = []
        h._json = lambda code, data: result.append((code, data))
        route = path.partition("?")[0]
        who = h._allow(route)
        if who:
            getattr(h, h._matched_route.handler)(who, route)
        return result[0]

    def test_routes(self):
        admin = fixtures.make_token("user-x")
        user = fixtures.make_token("user-y", "user", ("read",))
        for suffix in ("", "/projection?target=records", "/host/node-bad"):
            path = "/api/admin/diag" + suffix
            self.assertEqual(self.request(path, user)[0], 403)
            self.assertEqual(self.request(path, admin)[0], 200)
            self.assertEqual(self.request(path, admin, "public")[0], 404)
        for q in ("limit=0", "limit=101", "redact=invalid", "sections=unknown", "since_s=-1"):
            self.assertEqual(self.request("/api/admin/diag?" + q, admin)[0], 400)
        self.assertEqual(self.request("/api/admin/diag/host/missing", admin)[0], 404)

    def test_cli(self):
        token = fixtures.make_token("user-x")
        fixtures.make_token("user-y", "user", ("read",))

        def call(method, path, body, *, admin):
            self.assertTrue(admin)
            self.assertEqual(method, "GET")
            code, data = self.request(path, token)
            self.assertEqual(code, 200)
            return data

        for args in ([], ["sys", "--sections", "hosts", "--all"], ["bundle"], ["bundle", "--no-redact"],
                     ["host", "node-bad", "--json"],
                     ["projection", "records", "--as", "user-y", "--lite"]):
            buf = StringIO()
            with redirect_stdout(buf), patch.object(__main__.client, "call", call):
                self.assertEqual(__main__.main(["diag", *args]), 0)
            data = json.loads(buf.getvalue())
            if args == ["bundle"]:
                self.assertNotIn("node-bad", buf.getvalue())
                self.assertIn("collectors", data["caches"])
            if args == ["bundle", "--no-redact"]:
                self.assertIn("node-bad", buf.getvalue())
            if "--all" in args:
                self.assertEqual(len(data["hosts"]["items"]), 2)
            self.assertNotIn("SECRET", buf.getvalue())
