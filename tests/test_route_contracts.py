"""HTTP 权限与记录查询契约。路由变更须逐行核对同目录下的快照。"""
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qs

from labmon import projects, records, serve, store
from tests import fixtures
from tests.sizes import MediumTest, SmallTest


class RouteContractTest(SmallTest):
    def test_permissions_in_dispatch_order(self):
        # 首个整段匹配生效，保留顺序。允许拆分和改名处理函数。
        header, *expected = json.loads(Path(__file__).with_name("route_contracts.json").read_text())
        self.assertEqual(header, ["method", "pattern", "scope", "admin", "lan", "own", "ops"])
        self.assertEqual(serve.Route._fields, ("method", "path", "scope", "admin", "lan", "own", "ops", "handler"))
        self.assertEqual(len(serve.ROUTES), len(expected))
        for route, row in zip(serve.ROUTES, expected):
            with self.subTest(method=route.method, pattern=route.path.pattern):
                self.assertEqual(route.path.flags, re.UNICODE)
                scope = list(route.scope) if isinstance(route.scope, tuple) else route.scope
                actual = [route.method, route.path.pattern, scope, route.admin, route.lan, route.own, route.ops]
                self.assertEqual(actual, row)
                for flag in (route.admin, route.lan, route.ops):
                    self.assertIs(type(flag), bool)

    def test_only_public_routes_skip_authentication(self):
        self.assertEqual(serve.OPEN, "")
        self.assertEqual({(r.method, r.path.pattern) for r in serve.ROUTES if not r.scope}, {
            ("GET", "/login"), ("GET", "/healthz"), ("GET", r"/favicon\.ico"),
            ("GET", r"/manifest\.webmanifest"), ("GET", r"/apple-touch-icon\.png"),
            ("POST", "/api/login"), ("POST", "/api/setup"), ("POST", "/api/logout"),
        })

    def test_lan_admin_and_worker_policy(self):
        for r in serve.ROUTES:
            if r.scope == "deploy" or r.path.pattern.startswith(("/api/admin/deploy", "/api/deploy/", "/api/pools/")):
                self.assertTrue(r.admin and r.lan, r.path.pattern)
            if r.ops:
                self.assertTrue(r.admin, r.path.pattern)
        worker = serve.route_of("POST", "/api/worker/start")
        self.assertEqual(worker.own, "worker_ctrl")
        self.assertEqual(worker.scope, ("deploy", "project", "account"))


class HandlerContractTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self)
        self.admin = fixtures.make_token("testadmin")
        self.user = fixtures.make_token("testuser", "user", ("read", "project"))

    def test_loopback_still_requires_credentials(self):
        for entry in ("lan", "public"):
            for path in ("/records.json", "/api/agent/poll", "/api/colab/provider/poll"):
                with self.subTest(entry=entry, path=path):
                    self.assertEqual(fixtures.memory_request(path, None, entry=entry)[0], 401)
        self.assertEqual(fixtures.memory_get("/api/admin/deploy", self.user)[0], 403)
        self.assertEqual(fixtures.memory_request("/api/admin/deploy", self.admin, entry="public")[0], 404)

    def test_worker_and_public_ops(self):
        # 管理员启动受入口与部署权限限制，普通用户须有本人外部主机。
        limited = fixtures.make_token("testadmin", scopes=("project",))
        for token, entry, path, status in (
            (self.admin, "public", "/api/worker/start", 404),
            (limited, "lan", "/api/worker/start", 403),
            (self.user, "lan", "/api/worker/start", 403),
            (self.admin, "public", "/api/borrow", 403),
        ):
            with self.subTest(entry=entry, path=path, status=status):
                self.assertEqual(fixtures.memory_request(path, token, entry=entry, body={"host": "testmissing"})[0], status)

    def test_write_gate_precedes_authentication(self):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            for headers, status in (({"Sec-Fetch-Site": "cross-site"}, 403), ({"Content-Type": "text/plain"}, 415)):
                with self.subTest(method=method, headers=headers):
                    code, _, _ = fixtures.memory_request("/api/me/lang", None, body={}, method=method, headers=headers)
                    self.assertEqual(code, status)


class RecordsContractTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self)
        self.admin = fixtures.make_token("testadmin")
        self.user = fixtures.make_token("testuser", "user", ("read",))

    def query(self, query="", *, user=False, status=200, only=False, since=False):
        code, _, raw = fixtures.memory_get("/records.json?" + query, self.user if user else self.admin)
        self.assertEqual(code, status, query)
        data = json.loads(raw)
        self.assertIs(type(data), dict)
        if status != 200:
            self.assertEqual(set(data), {"error"})
            self.assertIs(type(data["error"]), str)
            return data
        keys = {"view", "cats", "views"}
        self.assertIs(type(data["view"]), str)
        if since:
            keys.add("since")
            self.assertIs(type(data["since"]), float)
        if not only:
            keys.update(("rows", "more"))
            self.assertIs(type(data["more"]), bool)
            self.assertIs(type(data["rows"]), list)
            for row in data["rows"]:
                self.assertIs(type(row), dict)
                self.assertIs(type(row["kind"]), str)
                self.assertIs(type(row["msg"]), str)
                self.assertIn(type(row["t"]), (int, float))
        self.assertEqual(set(data), keys)
        counted = only or "cats" in parse_qs(query)
        for key in ("cats", "views"):
            if not counted:
                self.assertIsNone(data[key])
            else:
                self.assertIs(type(data[key]), dict)
                for count in data[key].values():
                    self.assertIs(type(count), int)
        return data

    def test_bad_queries(self):
        for query in ("limit=1.5", "before=x", "since=x", "since=-1", "days=x", "days=0", "days=366",
                      "days=nan", "view=other", "pending=2", "cats_only=yes", "since=1&days=-1",
                      "cats_only=1&limit=x", "cats_only=1&before=x", "cats_only=1&pending=x"):
            with self.subTest(query=query):
                self.query(query, status=400)

    def test_views_and_page_boundary(self):
        now = time.time()
        store.keep_hostlog("testnode", [
            dict(t=now - 4, kind="start", msg="first"), dict(t=now - 2, kind="wait", msg="pause")
        ], t=now)
        store.append_events([dict(t=now - 3, kind="account", msg="change"), dict(t=now - 1, kind="failed", msg="last")])
        default = self.query()
        self.assertEqual(default, {"view": "key", "cats": None, "views": None, "more": False, "rows": [
            dict(t=now - 1, kind="failed", msg="last"), dict(t=now - 3, kind="account", msg="change"),
            dict(t=now - 4, kind="start", msg="first", host="testnode")]})
        self.assertEqual(self.query("tab=ops&kind=start&cursor=1&view=&cats="), default)
        for view, kinds in (("key", ["failed", "account", "start"]), ("alerts", ["failed", "account"]),
                            ("ops", ["account"]), ("report", []), ("all", ["failed", "wait", "account", "start"])):
            page = self.query("view=" + view)
            self.assertEqual(page["view"], view)
            self.assertEqual([r["kind"] for r in page["rows"]], kinds)
        first = self.query("view=all&limit=2&cats=1")
        self.assertTrue(first["more"])
        second = self.query(f"view=all&limit=2&cats=1&before={first['rows'][-1]['t']}")
        self.assertFalse(second["more"])
        self.assertEqual(first["rows"] + second["rows"], self.query("view=all")["rows"])
        for page in (first, second):
            self.assertEqual(page["cats"], {"queue": 3, "config": 1})
            self.assertEqual(page["views"], {"all": 4, "key": 3, "alerts": 2, "ops": 1})
        self.assertEqual(self.query("cat=queue")["view"], "all")
        self.assertEqual(self.query("view=alerts&cat=queue")["rows"], default["rows"][:1])
        self.assertEqual(self.query("view=all&cats=0")["views"], first["views"])
        self.assertEqual(self.query("cat=missing")["rows"], [])

    def test_time_and_search(self):
        now = int(time.time())
        store.append_events([dict(t=now - i, kind="start", host=host, who=who, msg=msg, project="testproj")
                             for i, host, who, msg in [(1, "testnode", "testuser", "Alpha"),
                                                       (2, "testnode", "testadmin", "Alpha"),
                                                       (3, "testother", "testuser", "Alpha"),
                                                       (4, "testnode", "testuser", "Beta"),
                                                       (86400, "testnode", "testuser", "Alpha")]])
        query = "host=testnode&project=testproj&who=testuser&q=alpha+PROJ&cat=queue&cats=1"
        data = self.query(query + f"&since={now - 1}&days=0.5", since=True)
        self.assertEqual(data["since"], now - 1)
        self.assertEqual([e["t"] for e in data["rows"]], [now - 1])
        self.assertEqual(data["cats"], {"queue": 1})
        day = self.query(query + "&days=0.5", since=True)
        self.assertEqual(day["rows"], data["rows"])
        self.assertLessEqual(now - 60 - 43200, day["since"])
        self.assertLessEqual(day["since"], time.time() - 43200)
        self.assertNotIn("since", self.query("since=0&days=365"))
        self.assertEqual(self.query(query + "&before=1")["cats"], {"queue": 2})

    def test_limit_default_cap_and_zero(self):
        now = int(time.time())
        store.append_events([dict(t=now - i, kind="start", msg="batch") for i in range(1001)])
        for query, size in (("", 200), ("limit=1001", 1000), ("limit=0", 0), ("limit=1&limit=3", 1)):
            with self.subTest(query=query):
                page = self.query(query)
                self.assertTrue(page["more"])
                self.assertEqual(len(page["rows"]), size)

    def test_project_scope_and_facets(self):
        for pid, owner in (("testfirst", "testuser"), ("testsecond", "testadmin")):
            projects.put_config(pid, f'id = "{pid}"\n', owner=owner)
        now = time.time()
        store.keep_hostlog("testnode", [
            dict(t=now - 2, project="testfirst", kind="start", msg="first"),
            dict(t=now - 1, project="testsecond", kind="failed", msg="second"),
        ], t=now)
        for user, query, ids in (
            (True, "", ["testfirst"]), (False, "", ["testsecond"]),
            (True, "scope=all&host=testnode", ["testfirst"]),
            (True, "scope=all&project=testsecond", []),
            (False, "scope=all", ["testsecond", "testfirst"]),
            (False, "host=testnode", ["testsecond", "testfirst"]),
            (False, "project=testfirst", ["testfirst"]),
            (False, "project=testfirst&host=testother", []),
        ):
            with self.subTest(user=user, query=query):
                base = f"cat=queue&cats=1&{query}"
                page = self.query(base, user=user)
                self.assertEqual([e["project"] for e in page["rows"]], ids)
                self.assertEqual(page["cats"].get("queue", 0), len(ids))
                counts = self.query(base + "&cats_only=true", user=user, only=True)
                self.assertEqual(counts, {k: page[k] for k in ("cats", "views", "view")})

    def test_report_pending_and_visibility(self):
        done = records.report("testuser", "已处理", "合成证据", None, None, None)
        records.triage_report(done, "closed", by="testadmin")
        pending = records.report("testuser", "待处理", "合成证据", None, None, None)
        other = records.report("testadmin", "另一条", "合成证据", None, None, None)
        for user, visible in ((True, {pending}), (False, {pending, other})):
            page = self.query("cat=report&pending=1&cats=1", user=user)
            self.assertEqual(page["view"], "report")
            self.assertEqual({e["report_id"] for e in page["rows"]}, visible)
            self.assertEqual(page["cats"], {"report": len(visible) + 1})
            self.assertEqual(self.query("view=report&pending=true&cats=1", user=user), page)
            all_rows = self.query("view=report&pending=false&cats_only=0", user=user)["rows"]
            self.assertEqual({e["report_id"] for e in all_rows}, visible | {done})
            closed = next(e for e in all_rows if e["report_id"] == done)
            self.assertEqual(set(closed), {"kind", "msg", "detail", "t", "reporter", "report_id", "triage"})
            self.assertEqual(closed["detail"], "合成证据")
            self.assertEqual(closed["reporter"], "testuser")
            self.assertEqual(closed["triage"]["status"], "closed")

    def test_notify_filters_and_receipt(self):
        now = int(time.time())
        records.log_notify("testuser", "test", result="sent", now=now - 3, text="合成详情", count=2)
        records.log_notify("testuser", "host_lease", result="failed", now=now - 2)
        records.log_notify("testadmin", "test", result="sent", now=now - 1)
        base = "cat=notify&cats=1&since=1"
        filters = "&to=TESTUSER&ncat=test&nres=sent"
        page = self.query(base + filters, user=True, since=True)
        self.assertEqual(page["rows"], [dict(kind="notify", to="testuser", category="test", result="sent",
                                           t=now - 3, count=2, severity="warn", msg="个人推送回执")])
        self.assertIs(type(page["rows"][0]["count"]), int)
        self.assertEqual(page["cats"], {"notify": 2})
        audit, = self.query(base + filters, since=True)["rows"]
        self.assertEqual(set(audit), {"kind", "nid", "category", "severity", "count", "result", "sent",
                                      "suppressed", "to", "msg", "detail", "t"})
        self.assertIs(audit["sent"], True)
        self.assertIs(audit["suppressed"], False)
        self.assertEqual(audit["detail"], "合成详情")
        self.assertEqual(self.query(base + "&to=testadmin", user=True, since=True)["rows"], [])
        for query, times in (("&ncat=test", [1, 3]), ("&nres=failed", [2]), ("&to=testuser", [2, 3]), (filters, [3])):
            data = self.query(base + query, since=True)
            self.assertEqual([now - e["t"] for e in data["rows"]], times)
            self.assertEqual(data["cats"], {"notify": 3})
        only = self.query(base + filters + "&cats_only=1&before=1&limit=0&pending=1", user=True, only=True, since=True)
        self.assertEqual(only, {k: page[k] for k in ("view", "since", "cats", "views")})
