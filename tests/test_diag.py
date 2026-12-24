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
from labmon import __main__, deploy, diag, projects, serve, state, store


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

    def request(self, path, token, entry="lan"):
        h = object.__new__(serve.Handler)
        h.path, h.command = path, "GET"
        h.headers = {"Authorization": "Bearer " + token}
        h.server = SimpleNamespace(entry=entry, board=SimpleNamespace(min_client_commit=None, overview=serve.Overview([]), projects={}))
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
