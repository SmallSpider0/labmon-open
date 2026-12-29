"""用隔离账号和内存 HTTP 响应逐层核对已发布的契约。"""
import gzip
import json
import math
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest import mock

from labmon import http_contract as contract, overview, projects, records, serve, store, users
from tests import fixtures
from tests.sizes import MediumTest, SmallTest

DOC = json.loads((Path(__file__).resolve().parents[1] / "docs/openapi.json").read_bytes())
SCHEMAS = DOC["components"]["schemas"]
BAD = ("limit=-1", "limit=1.2", "since=-1", "days=0", "days=366", "since=1&days=-1", "view=x",
       "pending=yes", "cats_only=no", "cats_only=1&limit=-1", "cats_only=1&before=x", "cats_only=1&pending=x",
       *(f"{key}={v}" for key in ("before", "since", "days") for v in ("nan", "inf", "-inf", "1e999")),
       "since=1&days=nan")


def matches(value, schema):
    """仅核对生成器使用的响应结构。严格区分布尔、数字、缺失与 null。"""
    if isinstance(schema, bool):
        return schema
    if "$ref" in schema:
        return matches(value, SCHEMAS[schema["$ref"].split("/")[-1]])
    if "not" in schema and matches(value, schema["not"]):
        return False
    if "const" in schema and (type(value) is not type(schema["const"]) or value != schema["const"]):
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if "oneOf" in schema and sum(matches(value, sub) for sub in schema["oneOf"]) != 1:
        return False
    if not all(matches(value, sub) for sub in schema.get("allOf", [])):
        return False
    kind = schema.get("type")
    if kind == "object" or "properties" in schema:
        if not isinstance(value, dict) or not set(schema.get("required", ())) <= value.keys():
            return False
        props = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        return all(matches(v, props.get(k, extra)) for k, v in value.items())
    if kind == "array":
        if not isinstance(value, list):
            return False
        if "prefixItems" in schema:
            return len(value) == len(schema["prefixItems"]) and all(matches(v, s) for v, s in zip(value, schema["prefixItems"]))
        return all(matches(v, schema["items"]) for v in value)
    if kind == "number":
        return type(value) in (float, int) and math.isfinite(value)
    if kind is None:
        return True
    return type(value) is {"integer": int, "null": type(None), "string": str, "boolean": bool}[kind]


class QueryTest(SmallTest):
    def parse(self, query):
        return contract.parse_records_query("/records.json?" + query, 120059.5)

    def test_empty_first_and_inferred_view(self):
        for query, on in (("cats", False), ("cats=", False), ("cats=0", True), ("cats=&cats=x", True)):
            self.assertIs(self.parse(query).cats, on)
        for query, view in (("", "key"), ("cat=report", "report"), ("cat=queue", "all"),
                            ("cat=report&view=&view=ops&view=key", "ops")):
            self.assertEqual(self.parse(query).view, view)
        query = self.parse("project=+p+&scope=all&pending=+tRue&cats_only=FALSE&limit=&limit=0&limit=1")
        self.assertEqual((query.project, query.scope, query.pending, query.cats_only, query.limit), ("p", "all", True, False, 0))
        self.assertEqual(self.parse("").limit, 200)
        self.assertEqual(self.parse("limit=2000").limit, 1000)

    def test_windows(self):
        self.assertEqual(self.parse("before=-2").before, -2)
        self.assertEqual(self.parse("days=0.5").since, 120000 - 43200)
        self.assertEqual(self.parse("days=0.5").since_key, ("d", 0.5, 120000))
        self.assertEqual(self.parse("days=365").since, 0)
        self.assertEqual(self.parse("days=1&since=0").since_key, ("s", 0))
        self.assertEqual(self.parse("days=1&since=3").since, 3)
        self.assertEqual(self.parse("").since_key, ("all",))
        for query in BAD:
            with self.subTest(query=query), self.assertRaises(ValueError):
                self.parse(query)

    def test_exclusive_shapes_and_typed_extensions(self):
        counts = dict(cats={}, views={}, view="report")
        self.assertTrue(matches(counts, SCHEMAS["RecordsResp"]))
        for bad in (dict(rows=[]), dict(more=False), dict(views=None), dict(since=None), dict(cats={"x": True})):
            self.assertFalse(matches(counts | bad, SCHEMAS["RecordsResp"]))
        row = dict(t=1, msg="示例", kind="report", report_id="demo", reporter="testuser")
        self.assertTrue(matches(row, SCHEMAS["RecordRow"]))
        for bad in (dict(reporter=None), dict(triage={"status": "closed"}), dict(kind="notify"), dict(msg=False)):
            self.assertFalse(matches(row | bad, SCHEMAS["RecordRow"]))
        self.assertTrue(matches(dict(t=1, msg="示例", kind="new_event", extra=[1, {}]), SCHEMAS["RecordRow"]))


class ResponseTest(MediumTest):
    def setUp(self):
        self.root = fixtures.isolated(self, primary=True, reset_overview=True)
        self.enterContext(mock.patch.object(serve.S, "_notify_root", return_value=self.root))
        self.admin = fixtures.make_token("testadmin")
        self.user = fixtures.make_token("testuser", "user", ("read",))

    def request(self, path, token, status=200, **kwargs):
        code, headers, raw = fixtures.memory_request(path, token, **kwargs)
        self.assertEqual(code, status, path)
        response = DOC["paths"][path.partition("?")[0]]["get"]["responses"][str(code)]
        for name, field in response["headers"].items():
            self.assertTrue(matches(headers.get(name), field["schema"]), name)
        if code == 304 or kwargs.get("method") == "HEAD":
            self.assertEqual(raw, b"")
            return None, headers
        data = json.loads(gzip.decompress(raw) if headers.get("Content-Encoding") == "gzip" else raw)
        schema = response["content"]["application/json"]["schema"]
        self.assertTrue(matches(data, schema), (path, schema, sorted(data)))
        return data, headers

    def test_list_views_filters_and_counts(self):
        projects.put_config("testproj", 'id = "testproj"\n', owner="testuser")
        now = time.time()
        store.keep_hostlog("testnode", [dict(t=now, project="testproj", kind="new_event", msg="示例", extra=[1])], t=now)
        rid = records.report("testuser", "合成报告", "示例", None, None, now, report_kind="bug")
        records.triage_report(rid, "accepted", by="testadmin", note="示例", issue=1)
        records.log_notify("testuser", "test", result="failed", error="合成错误", text="示例", count=2)
        records.log_events([dict(kind="session_notify", to="testuser", msg="历史推送")])
        for token in (self.admin, self.user):
            for scope in ("", "&scope=all"):
                for view in records.RECORD_VIEWS:
                    query = "/records.json?view=" + view + scope
                    page, _ = self.request(query + "&cats=0&since=1", token)
                    counts, _ = self.request(query + "&cats_only=1&since=1", token)
                    self.assertEqual(counts, {k: page[k] for k in ("view", "cats", "views", "since")})
                    if view == "report":
                        self.assertEqual(page["rows"][0]["triage"]["issue"], 1)
                    if view == "all":
                        rows = {r["kind"]: r for r in page["rows"]}
                        self.assertEqual("new_event" in rows, token == self.user or bool(scope))
                        self.assertIn("session_notify", rows)
                        self.assertEqual(rows["notify"]["count"], 2)
                        if token == self.user:
                            for kind in ("notify", "session_notify"):
                                self.assertTrue(matches(rows[kind], SCHEMAS["NotifyReceipt"]))
                            self.assertEqual(set(rows["notify"]), {"t", "msg", "kind", "category", "to", "result", "severity", "count"})
                        else:
                            self.assertFalse(matches(rows["notify"], SCHEMAS["NotifyReceipt"]))
                            self.assertEqual(rows["notify"]["error"], "合成错误")

    def test_rejections_and_cache_recheck(self):
        path = "/records.json"
        for query in BAD:
            with self.subTest(query=query):
                self.request(path + "?" + query, self.user, 400)
        self.request(path, None, 401)
        self.request(path, fixtures.make_token("testadmin", scopes=("reports",)), 403)
        expired, _ = users.token_add("testadmin", "过期", ["admin"], t=time.time() - users.ADMIN_TOKEN_S - 10)
        self.request(path, expired, 401)
        with mock.patch.object(serve, "_perm_sig", side_effect=lambda *a, **kw: (object(), None)):
            self.request(path, self.user, 503)
        self.request(path, self.user)
        users.revoke("testuser", "testadmin")
        self.request(path, self.user, 401)

    def test_version_and_standby(self):
        board = SimpleNamespace(shutdown_ev=Event(), min_client_commit="a" * 40, ephemeral_urls=[], secure=False)
        with mock.patch.object(serve.DI, "client_status", return_value="below_minimum"):
            self.request("/records.json", self.admin, 426, board=board, headers={serve.CLIENT_HEADER: "b" * 40})
        with mock.patch.object(serve.LS, "primary", return_value=False):
            self.request("/records.json", self.admin)
            self.request("/api/me", self.admin)
            self.request("/api/me?primary=1", self.admin, 409)

    def test_cache_and_head(self):
        records.log_events([dict(kind="config", msg="合成记录" * 200)])
        path = "/records.json"
        data, headers = self.request(path, self.admin)
        self.assertIsNone(data["cats"])
        self.assertIsNone(data["views"])
        enc = {"Accept-Encoding": "gzip"}
        zipped, packed = self.request(path, self.admin, headers=enc)
        self.assertEqual(zipped, data)
        self.assertEqual(packed["Content-Encoding"], "gzip")
        self.assertNotEqual(headers["ETag"], packed["ETag"])
        self.request(path, self.admin, 304, etag=packed["ETag"], headers=enc)
        self.request(path, self.admin, 304, etag=headers["ETag"])
        self.request(path, self.admin, method="HEAD")

    def test_me_account_and_token_branches(self):
        for role in ("admin", "user"):
            name = "demo" + role
            code = fixtures.add_account(name, role)
            cookie, _ = users.setup(name, code, "test-pass-1234", "lan", "示例")
            token = fixtures.make_token(name, role, ("read",))
            for entry in ("lan", "public"):
                for via in ("session", "token"):
                    session = via == "session"
                    auth = {"Cookie": users.COOKIE + "=" + cookie} if session else {}
                    data, headers = self.request("/api/me", None if session else token, headers=auth, entry=entry)
                    self.assertNotIn("ETag", headers)
                    self.assertEqual((data["role"], data["via"], data["entry"]), (role, via, entry))
                    self.assertNotIn(users.ACCOUNT, data["scopes"])
                    self.assertFalse(matches(data | {"account": not session}, SCHEMAS["MeResp"]))
                    self.assertFalse(matches(data | {"admin": role != "admin"}, SCHEMAS["MeResp"]))
                    self.assertFalse(matches(data | {"extra": True}, SCHEMAS["MeResp"]))
                    self.assertFalse(matches({k: v for k, v in data.items() if k != "detected_lang"}, SCHEMAS["MeResp"]))
                    if session:
                        self.assertTrue(data["sessions"][0]["this"])
                        self.assertTrue(data["tokens"])
                    else:
                        self.assertFalse(matches(data | {"tokens": []}, SCHEMAS["MeResp"]))

    def test_me_pool_and_ssh_projection(self):
        (self.root / "hosts.toml").write_text(
            '[[hosts]]\nid = "testnode"\nssh = "demo@192.0.2.11"\nworker_home = "/demo/work"\n'
            '[pools.demo]\nhosts = ["testnode"]\nmembers = ["testuser"]\n', encoding="utf-8")
        users.set_ssh_setup("testuser", True, "testadmin")
        data, _ = self.request("/api/me", self.user)
        self.assertEqual(data["ssh_hosts"][0]["id"], "testnode")
        self.assertEqual(data["pool_info"][0]["host_id"], "pool:demo")
        self.assertIsNone(data["pool_info"][0]["user_root"])

    def test_overview_projection(self):
        self.request("/overview.json", self.user, 503)
        snap = overview.collect([], use_ssh=False, write_html=False)
        records.report("testadmin", "合成报告", "示例", None, None, None)
        for token in (self.admin, self.user):
            data, headers = self.request("/overview.json", token)
            self.assertEqual(data["generated"], snap["generated"])
            self.assertEqual(data["event_kinds"]["report"], list(records.EVENT_KINDS["report"]))
            self.assertTrue(data["event_cats"])
            self.assertEqual(data["reports_summary"]["total"], int(token == self.admin))
            self.assertEqual("access" in data, token == self.user)
            self.request("/overview.json", token, 304, etag=headers["ETag"])
