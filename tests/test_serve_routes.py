"""serve.ROUTES 表驱动分派（7a/7b/7c）与全量路由 × 身份状态码/对象鉴权矩阵（4b，Part of #897）。"""
from __future__ import annotations

import contextlib
import gzip
import http.client
import json
import re
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from labmon import agent as AG
from labmon import collect as C
from labmon import config as K
from labmon import fleetboot as FB
from labmon import projects as PJ
from labmon import serve as S
from labmon import users as U
from labmon.state import state_dir, write_atomic
from tests import fixtures
from tests.sizes import MediumTest, SmallTest


def _http_req(port: int, path: str, *, method: str = "GET", tok: str | None = None,
              headers: dict[str, str] | None = None, body: bytes | None = None) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    hdrs = dict(headers or {})
    if tok:
        hdrs["Authorization"] = f"Bearer {tok}"
    try:
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        out_h = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, out_h, data
    finally:
        conn.close()


def _json_req(port: int, method: str, path: str, payload: dict | None = None, *, tok: str | None = None,
              cookie: str | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    if cookie:
        hdrs["Cookie"] = f"{U.COOKIE}={cookie}"
    raw = json.dumps({} if payload is None else payload, ensure_ascii=False).encode("utf-8")
    return _http_req(port, path, method=method, tok=tok, headers=hdrs, body=raw)


def _post_json(port: int, path: str, payload: dict | None = None, *, tok: str | None = None,
               cookie: str | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    return _json_req(port, "POST", path, payload, tok=tok, cookie=cookie, headers=headers)


class ServeRoutesTableSmallTest(SmallTest):
    """纯内存静态校验：ROUTES 中每条 GET 路由均绑定有效 Handler._get_* 方法且权限策略不变。"""

    def test_all_get_routes_bind_valid_handler(self) -> None:
        get_routes = [r for r in S.ROUTES if r.method == "GET"]
        self.assertGreaterEqual(len(get_routes), 25)
        patterns: list[str] = []
        for r in get_routes:
            pat = r.path.pattern
            patterns.append(pat)
            self.assertTrue(r.handler, f"GET 路由缺少 handler：{pat}")
            self.assertTrue(r.handler.startswith("_get_"), f"GET handler 命名不规范：{pat} -> {r.handler}")
            fn = getattr(S.Handler, r.handler, None)
            self.assertTrue(callable(fn), f"GET handler 未在 Handler 上定义：{pat} -> {r.handler}")
        self.assertEqual(len(patterns), len(set(patterns)), "ROUTES 中存在重复的 GET 正则条目")

    def test_all_api_post_routes_bind_valid_handler(self) -> None:
        api_routes = [r for r in S.ROUTES if r.method == "POST" and r.path.pattern.startswith("/api/")]
        self.assertGreaterEqual(len(api_routes), 50)
        patterns: list[str] = []
        for r in api_routes:
            pat = r.path.pattern
            patterns.append(pat)
            self.assertTrue(r.handler, f"POST /api 路由缺少 handler：{pat}")
            self.assertTrue(r.handler.startswith("_api_"), f"POST /api handler 命名不规范：{pat} -> {r.handler}")
            fn = getattr(S.Handler, r.handler, None)
            self.assertTrue(callable(fn), f"POST /api handler 未在 Handler 上定义：{pat} -> {r.handler}")
        self.assertEqual(len(patterns), len(set(patterns)), "ROUTES 中存在重复的 POST /api 正则条目")
        self.assertFalse(hasattr(S.Handler, "_cli"), "旧双层分派方法 Handler._cli 应已删除")

    def test_routes_table_policies_and_order(self) -> None:
        lan_gets = {r.path.pattern for r in S.ROUTES if r.method == "GET" and r.lan}
        self.assertEqual(lan_gets, {r"/api/host/maint", r"/api/admin/diag", r"/api/admin/diag/projection", r"/api/admin/diag/host/([^/]+)",
                          r"/api/admin/backup", r"/api/admin/deploy", r"/api/users", r"/api/pools/options", r"/api/pools/expand/preview",
                          r"/api/maintenance/operations/[a-zA-Z0-9_-]{8,96}"})
        for p in ("/login", "/favicon.ico", "/manifest.webmanifest", "/apple-touch-icon.png", "/healthz"):
            self.assertEqual(S.route_of("GET", p).scope, S.OPEN, p)
        for p in ("/api/agent/poll", "/api/agent/bundle", "/api/agent/source"):
            self.assertEqual(S.route_of("GET", p).scope, S.AGENT, p)
        for p in ("/fleet/op.json", "/fleet/plan.json", "/fleet/pools.json", "/fleet/person/Alice.json", "/fleet/unknown"):
            r = S.route_of("GET", p)
            self.assertTrue(r.admin, p)
        self.assertEqual(S.route_of("GET", "/fleet/s-alice.json").own, "fleet_srv")
        self.assertFalse(S.route_of("GET", "/fleet/s-alice.json").admin)
        fallback = S.route_of("GET", "/unregistered/path")
        self.assertEqual((fallback.scope, fallback.admin, fallback.lan, fallback.handler), ("read", False, False, None))

    def test_api_routes_table_policies(self) -> None:
        cases = [
            ("/api/login", S.OPEN, False, False, None, False),
            ("/api/setup", S.OPEN, False, False, None, False),
            ("/api/logout", S.OPEN, False, False, None, False),
            ("/api/me/lang", U.ACCOUNT, False, False, "self", False),
            ("/api/password", U.ACCOUNT, False, False, "self", False),
            ("/api/tokens/add", U.ACCOUNT, False, False, "self", False),
            ("/api/revoke", U.ACCOUNT, False, False, "self", False),
            ("/api/push", U.ACCOUNT, False, False, "self", False),
            ("/api/push/test", U.ACCOUNT, False, False, "self", False),
            ("/api/account/avatar", U.ACCOUNT, False, False, "self", False),
            ("/api/users/add", "admin", True, True, None, False),
            ("/api/users/public-ops", "admin", True, True, None, False),
            ("/api/users/ssh-setup", "admin", True, True, None, False),
            ("/api/pools/expand/apply", "admin", True, True, None, False),
            ("/api/pools/expand/cancel", "admin", True, True, None, False),
            ("/api/pools/save", "admin", True, True, None, False),
            ("/api/pools/weight", "admin", True, True, None, False),
            ("/api/pools/remove", "admin", True, True, None, False),
            ("/api/fleet/promote", "admin", True, True, None, False),
            ("/api/fleet/demote", "admin", True, True, None, False),
            ("/api/fleet/register", "admin", True, True, None, False),
            ("/api/fleet/adopt", "admin", True, True, None, False),
            ("/api/admin/deploy", "deploy", True, True, None, False),
            ("/api/admin/deploy/restart", "deploy", True, True, None, False),
            ("/api/deploy/tell", "deploy", True, True, None, False),
            ("/api/admin/tell", "admin", True, False, None, False),
            ("/api/report/deployed", "deploy", True, True, None, False),
            ("/api/report/triage", "reports", True, False, None, False),
            ("/api/report/fixed", "reports", True, False, None, False),
            ("/api/borrow", "admin", True, False, None, True),
            ("/api/host/return", "admin", True, False, None, True),
            ("/api/host/restore", "admin", True, False, None, True),
            ("/api/agent/sync", S.AGENT, False, False, None, False),
            ("/api/agent/ack", S.AGENT, False, False, None, False),
            ("/api/worker/start", ("deploy", "project", U.ACCOUNT), False, False, "worker_ctrl", False),
            ("/api/worker/stop", ("admin", "project", U.ACCOUNT), False, False, "worker_ctrl", False),
            ("/api/worker/add", "project", False, False, "worker", False),
            ("/api/override/pause", "project", False, False, "override", False),
            ("/api/override/drain", ("admin", "project", U.ACCOUNT), False, False, "drain", False),
            ("/api/queue/add", "project", False, False, "queue", False),
            ("/api/hosts/external", "project", False, False, "ext_host", False),
            ("/api/hosts/external/h1/test", "project", False, False, "ext_host", False),
            ("/api/ephemeral/eph-1/stop", ("project", U.ACCOUNT), False, False, "ephemeral_stop", False),
            ("/api/colab/pools/colab:alice/grab/try_now", ("project", U.ACCOUNT), False, False, "colab_pool_owner", False),
            ("/api/colab/pools/colab:alice/cards/release", ("project", U.ACCOUNT), False, False, "colab_pool_owner", False),
            ("/api/colab/pools/colab:alice/sync", ("project", U.ACCOUNT), False, False, "colab_pool_owner", False),
            ("/api/fleet/manage", "project", False, False, "fleet_manage", False),
            ("/api/project/p1/check", "project", False, False, "new", False),
            ("/api/unregistered", "admin", True, False, None, False),
        ]
        for path, scope, admin, lan, own, ops in cases:
            with self.subTest(path=path):
                r = S.route_of("POST", path)
                self.assertEqual((r.scope, r.admin, r.lan, r.own, r.ops), (scope, admin, lan, own, ops))

    def test_non_api_and_rest_routes_policies(self) -> None:
        cases = [
            ("POST", "/fleet/pools/refresh", "read", True, False, None, False),
            ("POST", "/fleet/merge/preview", "admin", True, False, None, True),
            ("POST", "/fleet/op/merge", "admin", True, False, None, True),
            ("POST", "/fleet/op/dismiss", "admin", True, False, None, True),
            ("POST", "/fleet/probe/s-alice", "admin", True, False, None, True),
            ("POST", "/renew/h1/cancel", "admin", True, False, None, True),
            ("POST", "/renew/h1/release", "admin", True, False, None, True),
            ("POST", "/sched/weight", "project", True, False, "body", False),
            ("POST", "/sched/focus", "project", False, False, "body", False),
            ("POST", "/project/owner", "admin", True, False, "body", False),
            ("POST", "/project/delete", "admin", True, False, "body", False),
            ("POST", "/project/compute", "project", False, False, "body", False),
            ("POST", "/reg/move", "project", False, False, "reg", False),
            ("POST", "/reg/rm", "project", False, False, "reg", False),
            ("GET", "/p/p-alice/collect/status.json", "project", False, False, "path", False),
            ("GET", "/collect/status.json", ("project", "deploy"), True, False, None, False),
            ("POST", "/p/p-alice/collect", "project", False, False, "path", False),
            ("POST", "/collect", ("project", "deploy"), True, False, None, False),
            ("PUT", "/api/hosts/external/h1", "project", False, False, "ext_host", False),
            ("PUT", "/api/project/p1/config", "project", False, False, "new", False),
            ("PATCH", "/api/hosts/external/h1", "project", False, False, "ext_host", False),
            ("DELETE", "/api/hosts/external/h1", "project", False, False, "ext_host", False),
            ("DELETE", "/api/account/avatar", U.ACCOUNT, False, False, "self", False),
        ]
        for method, path, scope, admin, lan, own, ops in cases:
            with self.subTest(method=method, path=path):
                r = S.route_of(method, path)
                self.assertEqual((r.scope, r.admin, r.lan, r.own, r.ops), (scope, admin, lan, own, ops))

    def test_all_routes_and_own_handlers_bind_valid_methods(self) -> None:
        prefixes = {"GET": ("_get_",), "POST": ("_api_", "_post_"), "PUT": ("_put_",), "PATCH": ("_patch_",), "DELETE": ("_delete_",)}
        keys: list[tuple[str, str]] = []
        for r in S.ROUTES:
            keys.append((r.method, r.path.pattern))
            self.assertTrue(r.handler, f"路由缺少 handler：{r.method} {r.path.pattern}")
            self.assertTrue(r.handler.startswith(prefixes[r.method]), f"handler 命名不规范：{r.method} {r.path.pattern} -> {r.handler}")
            self.assertTrue(callable(getattr(S.Handler, r.handler, None)), f"handler 未定义：{r.handler}")
            if r.own is not None:
                self.assertIn(r.own, S.OWN_HANDLERS, f"ROUTES 中含未登记 own 策略：{r.method} {r.path.pattern} -> {r.own}")
        self.assertEqual(len(keys), len(set(keys)), "ROUTES 中存在重复的 (method, pattern) 条目")
        self.assertEqual(S.OWN, tuple(S.OWN_HANDLERS))
        self.assertGreaterEqual(len(S.OWN_HANDLERS), 18)
        for own_key, fn_name in S.OWN_HANDLERS.items():
            self.assertTrue(fn_name.startswith("_own_"), f"own handler 命名不规范：{own_key} -> {fn_name}")
            self.assertTrue(callable(getattr(S.Handler, fn_name, None)), f"own handler 未定义：{fn_name}")
        fake_h = object.__new__(S.Handler)
        bad_r = S._R("POST", r"/x", "project", own="unknown_policy")
        with self.assertRaises(U.Denied) as ctx:
            fake_h._own(bad_r, "/x", U.Ident("alice", "user", frozenset({"project"}), "token", None))
        self.assertEqual(ctx.exception.code, 403)


class ProjectShellRoutesTest(SmallTest):
    def test_project_boot_resources_and_validators(self):
        fixtures.isolated(self, primary=True, reset_overview=True)
        viewer = fixtures.make_token("reader", "user", ("read",))
        PJ.put_config("demo", 'id = "demo"\n', owner="reader")
        proj = S.Project("demo")
        board = SimpleNamespace(projects={"demo": proj}, shutdown_ev=threading.Event(),
                                min_client_commit=None, ephemeral_urls=[], secure=False)
        write_atomic(proj.out / "snapshot.json", json.dumps({"id": "demo", "generated": 1, "pad": "x" * 2048}))

        def get(path, **kw):
            return fixtures.memory_request(path, viewer, board=board, **kw)

        for path in ("/p/demo/", "/p/demo/snapshot.json?lite=1", "/intro.html"):
            code, headers, body = get(path)
            self.assertEqual((code, headers["Cache-Control"]), (200, "private, no-cache"))
            self.assertEqual(headers["X-Frame-Options"], "SAMEORIGIN")
            status, head, empty = get(path, method="HEAD")
            self.assertEqual((status, head["ETag"], empty), (200, headers["ETag"], b""))
            code, gz, data = get(path, headers={"Accept-Encoding": "gzip"})
            self.assertEqual((code, gz["Content-Encoding"], gzip.decompress(data)), (200, "gzip", body))
            self.assertNotEqual(headers["ETag"], gz["ETag"])
            with mock.patch.object(S, "_packed_raw", side_effect=AssertionError):
                code, cached, data = get(path, headers={"Accept-Encoding": "gzip"}, etag=gz["ETag"])
                self.assertEqual((code, data, cached["Vary"]), (304, b"", gz["Vary"]))
        shell = get("/p/demo/")[2].decode()
        names = set(re.findall(r'"\.\./\.\./assets/([^"]+)"', shell))
        assets = C.static_assets()
        self.assertEqual(names, {n for n in assets if n.startswith(("i18n-page-", "web-meta.", "web-boot.", "common.", "page.", "pg-", "v2-runtime.", "v2-project."))})
        for name in names:
            path = "/assets/" + name
            code, headers, body = get(path)
            self.assertEqual((code, body), (200, assets[name][0]))
            self.assertIn("immutable", headers["Cache-Control"])
            self.assertEqual(get(path, etag=headers["ETag"])[0], 304)
        self.assertEqual(fixtures.memory_request("/assets/" + next(iter(names)), None, board=board)[0], 401)


class ServeGetMatrixTest(MediumTest):
    """4b：全量 GET 路由 × 多身份状态码矩阵（内网 + 公网）与通用 HTTP 响应契约快照表。"""

    def setUp(self) -> None:
        super().setUp()
        self.tmp = fixtures.isolated(self, lan="off", primary=True)
        self._init_env_and_data()
        self._start_servers()

    def _init_env_and_data(self) -> None:
        p1 = mock.patch.object(S.Project, "start", lambda self, name: None)
        p2 = mock.patch.object(S, "log", lambda msg: None)
        p3 = mock.patch.object(S.DP, "head", return_value="0" * 40)
        for p in (p1, p2, p3):
            p.start()
            self.addCleanup(p.stop)
        with mock.patch.object(FB, "log_events"):
            FB.set_person("OWNER", create=True, roster_only=True)
            FB.set_person("OTHER", create=True, roster_only=True)
        self.toks = {
            "anon": None,
            "admin": fixtures.make_token("boss", "admin", ("admin", "deploy", "backup", "reports", "project", "read")),
            "admin_ro": U.token_add("boss", "ro", ["read"])[0],
            "admin_ops": fixtures.make_token("boss2", "admin", ("admin", "deploy", "backup", "reports", "project", "read")),
            "alice": fixtures.make_token("alice", "user", ("read", "project")),
            "alice_ro": U.token_add("alice", "ro", ["read"])[0],
            "bob": fixtures.make_token("bob", "user", ("read", "project")),
        }
        write_atomic(
            K.hosts_file(),
            '[[hosts]]\nid = "h1"\nssh = "remote-h1"\nusers = ["alice"]\n'
            '[[hosts]]\nid = "h-ext"\ntransport = "agent"\n'
            '[fleet]\n'
            '[[fleet.servers]]\nid = "s-alice"\nholder = "OWNER"\nssh = "root@192.0.2.10"\nport = 15101\npool = "p1"\n'
            '[[fleet.servers]]\nid = "s-bob"\nholder = "OTHER"\nssh = "root@192.0.2.11"\nport = 15102\npool = "p1"\n',
        )
        with U._edit() as d:
            d["users"]["alice"]["fleet_person"] = "OWNER"
            d["users"]["bob"]["fleet_person"] = "OTHER"
        U.set_public_ops("boss2", True, "测试")
        self.agent_tok = AG.issue_token("h-ext", "测试")[0]
        self._seed_project_and_snapshot()

    def _seed_project_and_snapshot(self) -> None:
        cfg_text = 'id = "p-alice"\ntitle = "Alice项目"\n[[hosts]]\nid = "h1"\nlabel = "H1"\n'
        PJ.put_config("p-alice", cfg_text, {}, None, owner="alice", by="测试", ops=True)
        out_dir = PJ.out_dir("p-alice")
        out_dir.mkdir(parents=True, exist_ok=True)
        psnap = {
            "id": "p-alice", "title": "Alice项目", "generated": 1700000000,
            "hosts": [{"id": "h1", "label": "H1"}], "queues": [], "alerts": [], "pad": "x" * 1400,
        }
        write_atomic(out_dir / "snapshot.json", json.dumps(psnap, ensure_ascii=False))
        snap = {
            "generated": 1700000000,
            "hosts": [fixtures.fake_host("h1", status={"host": "h1"})],
            "projects": [{"id": "p-alice", "title": "Alice项目", "owner": "alice", "hosts": ["h1"]}],
            "fleet": {"servers": [], "people": {}},
            "disk": {"df": {"free": 100, "used": 50, "total": 150}, "owners": [], "alerts": []},
            "occ": {"h1": []},
            "series": {"h1": [{"t": 1700000000, "gpu": 0, "ram": 10}]},
            "pad": "y" * 1400,
        }
        write_atomic(state_dir() / "snapshot.json", json.dumps(snap, ensure_ascii=False))
        self.common_js = next(k for k in C.static_assets() if k.startswith("common.") and k.endswith(".js"))

    def _start_servers(self) -> None:
        self.srv = S.Server(("127.0.0.1", 0))
        self.srv.sync()
        self.pub = S.Listener(("127.0.0.1", 0), self.srv)
        self.lan_port = self.srv.server_address[1]
        self.pub_port = self.pub.server_address[1]
        for s in (self.srv, self.pub):
            threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)

    def _collect_status_rows(self):
        rows = []
        for path, collector, wants in (
            ("/collect", self.srv.overview, {"anon": 401, "alice": 403, "admin_ro": 403, "admin": 200}),
            ("/p/p-alice/collect", self.srv.projects["p-alice"], {"anon": 401, "alice": 200, "bob": 403, "alice_ro": 403, "admin": 200}),
        ):
            data = collector.collect_async(False)
            rows.append((f'{path}/status.json?target_run={data["target_run"]}&generation={data["generation"]}', wants))
        return rows

    def _lan_matrix_rows(self) -> list[tuple[str, dict[str, int]]]:
        return [
            # 开放路由
            ("/login", {"anon": 200, "alice": 302, "bob": 302, "admin": 302}),
            ("/favicon.ico", {"anon": 204, "alice": 204, "bob": 204, "admin": 204}),
            ("/healthz", {"anon": 200, "alice": 200, "bob": 200, "admin": 200}),
            # 全局只读 API
            ("/api/me", {"anon": 401, "alice": 200, "alice_ro": 200, "bob": 200, "admin": 200, "admin_ro": 200}),
            ("/api/reports", {"anon": 401, "alice": 403, "bob": 403, "admin": 200, "admin_ro": 403}),
            ("/api/ephemeral/colab", {"anon": 401, "alice": 200, "bob": 200, "admin": 200}),
            ("/api/ephemeral/usage", {"anon": 401, "alice": 200, "bob": 200, "admin": 200}),
            ("/api/ephemeral/usage?days=bad", {"alice": 400}),
            ("/api/hosts/external/candidates", {"anon": 401, "alice": 200, "bob": 200, "admin": 200}),
            ("/api/hosts", {"anon": 401, "alice": 200, "alice_ro": 200, "bob": 200, "admin": 200}),
            ("/api/hosts?project=p-alice", {"alice": 200, "bob": 403, "admin": 200}),
            ("/api/disk", {"anon": 401, "alice": 200, "bob": 200, "admin": 200}),
            ("/api/disk/detail.json", {"anon": 401, "alice": 200, "bob": 200, "admin": 200}),
            ("/api/overview/occ.json?days=3", {"anon": 401, "alice": 200, "bob": 200, "admin": 200}),
            ("/api/overview/occ.json?plan_only=1&plan_from_h=12", {"anon": 401, "alice": 200, "bob": 200, "admin": 200}),
            ("/api/pool/no-such/queue.json", {"anon": 401, "alice": 404, "bob": 404, "admin": 404}),
            ("/api/host/h1/series.json", {"anon": 401, "alice": 200, "bob": 404, "admin": 200}),
            ("/api/avatar/nobody", {"anon": 401, "alice": 404, "admin": 404}),
            # 纯内网管理员 API
            ("/api/admin/deploy", {"anon": 401, "alice": 403, "admin": 200, "admin_ro": 403}),
            ("/api/admin/deploy?diag=1", {"admin": 200}),
            ("/api/admin/backup", {"anon": 401, "alice": 403, "admin": 200, "admin_ro": 403}),
            ("/api/users", {"anon": 401, "alice": 403, "admin": 200, "admin_ro": 403}),
            ("/api/pools/options", {"anon": 401, "alice": 403, "admin": 200, "admin_ro": 403}),
            # 受控队列与项目 API
            ("/api/queue/ls?project=p-alice", {"anon": 401, "alice": 200, "bob": 403, "admin": 200}),
            ("/api/queue/ls", {"anon": 401, "alice": 400, "admin": 400}),
            ("/api/queue/log?project=p-alice&host=h1&jobs=q.txt&job=j1", {"anon": 401, "bob": 403}),
            ("/api/projects", {"anon": 401, "alice": 200, "alice_ro": 200, "admin": 200}),
            ("/api/project/p-alice/config", {"anon": 401, "alice": 200, "alice_ro": 200, "bob": 403, "admin": 403}),
            ("/api/project/p-unreg/config", {"anon": 401, "alice": 404, "admin": 404}),
            *((f"/api/project/p-unreg/{cmd}", {"alice": 404, "admin": 404}) for cmd in ("status", "disk", "records")),
            ("/api/project/p-alice/status", {"anon": 401, "alice": 200, "bob": 403, "admin": 200}),
            ("/api/project/p-alice/disk", {"anon": 401, "alice": 200, "bob": 403, "admin": 200}),
            ("/api/project/p-alice/records", {"anon": 401, "alice": 200, "bob": 403, "admin": 200}),
            # 客户端分发
            ("/api/client/ephemeral.py", {"anon": 401, "alice": 200, "admin": 200}),
            ("/api/client/agent.py", {"anon": 401, "alice": 200, "admin": 200}),
            ("/api/client/ca.crt", {"anon": 401, "alice": 404, "admin": 404}),
            ("/api/client/install.sh", {"anon": 401, "alice": 400, "admin": 400}),
            # 静态资源与页面
            (f"/assets/{self.common_js}", {"anon": 401, "alice": 200, "admin": 200}),
            ("/assets/..%2fserve.py", {"anon": 401, "alice": 404, "admin": 404}),
            ("/assets/a/b", {"anon": 401, "alice": 404, "admin": 404}),
            ("/assets/no-such-file.js", {"anon": 401, "alice": 404, "admin": 404}),
            ("/intro.html", {"anon": 302, "alice": 200, "admin": 200}),
            ("/", {"anon": 302, "alice": 200, "admin": 200}),
            ("/index.html", {"anon": 302, "alice": 200, "admin": 200}),
            ("/overview.json", {"anon": 401, "alice": 200, "admin": 200}),
            ("/records.json", {"anon": 401, "alice": 200, "admin": 200}),
            ("/records.json?limit=bad", {"alice": 400}),
            # 项目页 /p/...
            ("/p/p-alice", {"anon": 302, "alice": 302, "bob": 403, "admin": 302}),
            ("/p/p-alice/", {"anon": 302, "alice": 200, "bob": 403, "admin": 200}),
            ("/p/p-alice/index.html", {"anon": 302, "alice": 200, "bob": 403, "admin": 200}),
            ("/p/p-alice/snapshot.json?lite=1", {"anon": 401, "alice": 200, "bob": 403, "admin": 200}),
            ("/p/p-alice/snapshot.json", {"anon": 401, "alice": 200, "bob": 403, "admin": 200}),
            ("/p/p-alice/events.json", {"anon": 401, "alice": 200, "bob": 403, "admin": 200}),
            ("/p/p-alice/unknown", {"anon": 302, "alice": 404, "bob": 403, "admin": 404}),
            ("/p/no-such/", {"anon": 302, "alice": 404, "admin": 404}),
            # 组内服务器 /fleet/...
            ("/fleet/op.json", {"anon": 401, "alice": 403, "admin": 200}),
            ("/fleet/pools.json", {"anon": 401, "alice": 403, "admin": 200}),
            ("/fleet/plan.json", {"anon": 401, "alice": 403, "admin": 200}),
            ("/fleet/person/OWNER.json", {"anon": 401, "alice": 403, "admin": 200}),
            ("/fleet/person/bad!name.json", {"alice": 403, "admin": 404}),
            ("/fleet/s-alice.json", {"anon": 401, "alice": 200, "bob": 403, "admin": 200}),
            ("/fleet/s-ghost.json", {"anon": 401, "alice": 403, "admin": 404}),
            ("/fleet/a/b.json", {"anon": 401, "alice": 403, "admin": 404}),
            ("/fleet/unknown", {"anon": 302, "alice": 403, "admin": 404}),
            # 未知路径
            ("/nope", {"anon": 302, "alice": 404, "admin": 404}),
            ("/api/nope", {"anon": 401, "alice": 404, "admin": 404}),
        ]

    @mock.patch.object(AG, "source_primary", return_value=True)
    @mock.patch.object(AG, "agent_source", return_value=(b"pass", "a" * 64))
    def test_get_status_matrix_lan(self, _source, _primary) -> None:
        with mock.patch.object(S.FV, "detail", return_value={"id": "s-alice", "series": []}), \
             mock.patch.object(S.FV, "person", return_value={"name": "OWNER", "days": []}), \
             mock.patch.object(S.FB, "preview", return_value={"kind": "open", "ok": True}):
            for path, expects in self._lan_matrix_rows() + self._collect_status_rows():
                for role, want in expects.items():
                    with self.subTest(entry="lan", path=path, role=role):
                        st, _, _ = _http_req(self.lan_port, path, tok=self.toks[role])
                        self.assertEqual(st, want)

    def test_get_status_matrix_public(self) -> None:
        rows = [
            # 纯内网 GET 路由在公网入口一律 404（即便管理员已开启 public_ops）
            ("/api/admin/deploy", {"anon": 404, "alice": 404, "admin": 404, "admin_ops": 404}),
            ("/api/admin/backup", {"anon": 404, "alice": 404, "admin": 404, "admin_ops": 404}),
            ("/api/users", {"anon": 404, "alice": 404, "admin": 404, "admin_ops": 404}),
            ("/api/pools/options", {"anon": 404, "alice": 404, "admin": 404, "admin_ops": 404}),
            # 非纯内网 GET 路由在公网入口与内网等价
            ("/healthz", {"anon": 200, "alice": 200, "admin": 200, "admin_ops": 200}),
            ("/api/me", {"anon": 401, "alice": 200, "admin": 200, "admin_ops": 200}),
            ("/api/reports", {"anon": 401, "alice": 403, "admin": 200, "admin_ops": 200}),
            ("/overview.json", {"anon": 401, "alice": 200, "admin": 200, "admin_ops": 200}),
            ("/fleet/op.json", {"anon": 401, "alice": 403, "admin": 200, "admin_ops": 200}),
            ("/fleet/s-alice.json", {"anon": 401, "alice": 200, "bob": 403, "admin": 200}),
            ("/", {"anon": 302, "alice": 200, "admin": 200, "admin_ops": 200}),
        ]
        with mock.patch.object(S.FV, "detail", return_value={"id": "s-alice", "series": []}):
            for path, expects in rows + self._collect_status_rows():
                for role, want in expects.items():
                    with self.subTest(entry="public", path=path, role=role):
                        st, _, _ = _http_req(self.pub_port, path, tok=self.toks[role])
                        self.assertEqual(st, want)

    def test_get_common_http_contracts(self) -> None:
        tok = self.toks["admin"]
        cache_rows = [
            (f"/assets/{self.common_js}", "private, max-age=31536000, immutable", True),
            ("/", "private, no-cache", True),
            ("/overview.json", "private, no-cache", True),
            ("/records.json", "private, no-cache", False),
            ("/p/p-alice/", "private, no-cache", True),
            ("/p/p-alice/snapshot.json", "private, no-cache", True),
            ("/p/p-alice/snapshot.json?lite=1", "private, no-cache", True),
            ("/p/p-alice/events.json", "private, no-cache", False),
            ("/api/disk/detail.json", "private, no-cache", False),
            ("/api/overview/occ.json", "private, no-cache", False),
            ("/api/host/h1/series.json", "private, no-cache", False),
            ("/api/hosts", "private, no-cache", False),
            ("/intro.html", "private, no-cache", True),
        ]
        for path, want_cc, expect_gz in cache_rows:
            with self.subTest(path=path):
                st, hd, raw = _http_req(self.lan_port, path, tok=tok)
                self.assertEqual((st, hd.get("cache-control")), (200, want_cc))
                etag = hd.get("etag") or ""
                self.assertTrue(etag.startswith('"') and etag.endswith('"'))
                st304, _, b304 = _http_req(self.lan_port, path, tok=tok, headers={"If-None-Match": f"W/{etag}"})
                self.assertEqual((st304, b304), (304, b""))
                st_h, _, b_h = _http_req(self.lan_port, path, method="HEAD", tok=tok)
                self.assertEqual((st_h, b_h), (200, b""))
                if expect_gz:
                    stg, hdg, gz = _http_req(self.lan_port, path, tok=tok, headers={"Accept-Encoding": "gzip"})
                    self.assertEqual((stg, hdg.get("content-encoding")), (200, "gzip"))
                    self.assertEqual(gzip.decompress(gz), raw)
                    self.assertTrue((hdg.get("etag") or "").endswith('-gzip"'))
                    self.assertIn("accept-encoding", (hdg.get("vary") or "").lower())

    def test_get_ui_bust_and_not_found_content_types(self) -> None:
        tok = self.toks["admin"]
        for path in ("/?_ui=1", "/p/p-alice/?_ui=1"):
            st, hd, _ = _http_req(self.lan_port, path, tok=tok)
            self.assertEqual((st, hd.get("cache-control")), (200, "no-store"), path)
            self.assertNotIn("etag", hd, path)
        nf_rows = [
            ("/assets/a/b", "text/plain"),
            ("/p/p-alice/nope", "text/plain"),
            ("/fleet/a/b.json", "application/json"),
            ("/fleet/s-ghost.json", "application/json"),
            ("/fleet/unknown", "text/html"),
            ("/nope", "text/html"),
            ("/api/nope", "text/html"),
        ]
        for path, ctype_prefix in nf_rows:
            with self.subTest(not_found=path):
                st, hd, _ = _http_req(self.lan_port, path, tok=tok)
                self.assertEqual(st, 404)
                self.assertTrue((hd.get("content-type") or "").startswith(ctype_prefix), hd.get("content-type"))

    def test_agent_get_isolation_and_bundle(self) -> None:
        for path in ("/api/agent/poll", "/api/agent/bundle", "/api/agent/source"):
            for role in ("anon", "alice", "admin"):
                with self.subTest(path=path, role=role):
                    st, _, _ = _http_req(self.lan_port, path, tok=self.toks[role])
                    self.assertEqual(st, 401)
        with mock.patch.object(S.AG, "bundle", return_value={"sha256": "abc", "files": {}}):
            st, _, body = _http_req(self.lan_port, "/api/agent/bundle", tok=self.agent_tok)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["sha256"], "abc")
        st_p, _, body_p = _http_req(self.lan_port, "/api/agent/poll?timeout=0", tok=self.agent_tok)
        self.assertEqual(st_p, 200)
        self.assertIsInstance(json.loads(body_p), dict)


class ServeApiMatrixTest(MediumTest):
    """4b：全量 POST /api/* 路由 × 7 身份状态码矩阵（内网 + 公网）、Agent 通道与 Keep-Alive 防串态。"""

    def setUp(self) -> None:
        super().setUp()
        self.tmp = fixtures.isolated(self, lan="off", primary=True)
        self._init_env()
        self._start_servers()

    def _init_env(self) -> None:
        for p in (
            mock.patch.object(S.Project, "start", lambda self, name: None),
            mock.patch.object(S, "log", lambda msg: None),
            mock.patch.object(S.DP, "head", return_value="0" * 40),
        ):
            p.start()
            self.addCleanup(p.stop)
        with mock.patch.object(FB, "log_events"):
            FB.set_person("OWNER", create=True, roster_only=True)
            FB.set_person("OTHER", create=True, roster_only=True)
        self.toks = {
            "anon": None,
            "admin": fixtures.make_token("boss", "admin", ("admin", "deploy", "backup", "reports", "project", "read")),
            "admin_ro": U.token_add("boss", "ro", ["read"])[0],
            "admin_ops": fixtures.make_token("boss2", "admin", ("admin", "deploy", "backup", "reports", "project", "read")),
            "alice": fixtures.make_token("alice", "user", ("read", "project")),
            "alice_ro": U.token_add("alice", "ro", ["read"])[0],
            "bob": fixtures.make_token("bob", "user", ("read", "project")),
        }
        write_atomic(
            K.hosts_file(),
            '[[hosts]]\nid = "h1"\nssh = "remote-h1"\nusers = ["alice"]\n'
            '[[hosts]]\nid = "h-ext"\ntransport = "agent"\n'
            '[[hosts]]\nid = "h-ext-alice"\nssh = "u@203.0.113.51"\nstandalone = true\nowner = "alice"\nshare = "private"\n'
            '[fleet]\n'
            '[[fleet.servers]]\nid = "s-alice"\nholder = "OWNER"\nssh = "root@192.0.2.10"\nport = 15101\npool = "p1"\n'
            '[[fleet.servers]]\nid = "s-bob"\nholder = "OTHER"\nssh = "root@192.0.2.11"\nport = 15102\npool = "p1"\n',
        )
        with U._edit() as d:
            d["users"]["alice"]["fleet_person"] = "OWNER"
            d["users"]["bob"]["fleet_person"] = "OTHER"
        U.set_public_ops("boss2", True, "测试")
        code = fixtures.add_account("sessuser", "user")
        self.sess_cookie, _ = U.setup("sessuser", code, "sess-pass-1234", "lan", "test")
        self.agent_tok = AG.issue_token("h-ext", "测试")[0]
        cfg_text = 'id = "p-alice"\ntitle = "Alice项目"\n[[hosts]]\nid = "h1"\nlabel = "H1"\n'
        PJ.put_config("p-alice", cfg_text, {}, None, owner="alice", by="测试", ops=True)
        snap = {
            "generated": 1700000000,
            "hosts": [fixtures.fake_host("h1", status={"host": "h1"})],
            "regs": [{"host": "h1", "queues": [{"root": "/r", "jobs": "q.txt", "project": "p-alice"}]}],
            "projects": [{"id": "p-alice", "title": "Alice项目", "owner": "alice", "hosts": ["h1"]}],
            "fleet": {"servers": [], "people": {}},
        }
        write_atomic(state_dir() / "snapshot.json", json.dumps(snap, ensure_ascii=False))

    def _start_servers(self) -> None:
        self.srv = S.Server(("127.0.0.1", 0))
        self.srv.sync()
        self.pub = S.Listener(("127.0.0.1", 0), self.srv)
        self.lan_port = self.srv.server_address[1]
        self.pub_port = self.pub.server_address[1]
        for s in (self.srv, self.pub):
            threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)

    def _api_stubs(self) -> contextlib.ExitStack:
        st = contextlib.ExitStack()
        patches = [
            mock.patch.object(S.U, "login", return_value=("tok-login", "alice")),
            mock.patch.object(S.U, "setup", return_value=("tok-setup", "alice")),
            mock.patch.object(S.U, "logout", return_value=None),
            mock.patch.object(S.U, "change_pw", return_value="ok"),
            mock.patch.object(S.U, "set_avatar", return_value={"ok": True}),
            mock.patch.object(S.U, "token_add", return_value=("raw-tok", {"id": "t1", "name": "n"})),
            mock.patch.object(S.U, "revoke", return_value="ok"),
            mock.patch.object(S.U, "add", return_value="CODE123"),
            mock.patch.object(S.U, "set_public_ops", return_value="ok"),
            mock.patch.object(S.U, "set_ssh_setup", return_value="ok"),
            mock.patch.object(S.U, "set_role", return_value="ok"),
            mock.patch.object(S.U, "reset", return_value="CODE456"),
            mock.patch.object(S.U, "remove", return_value="ok"),
            mock.patch.object(S.S, "set_user_push", return_value="ok"),
            mock.patch.object(S.S, "push_view", return_value={}),
            mock.patch.object(S.S, "user_push_test", return_value="ok"),
            mock.patch.object(S, "set_host_users", return_value="ok"),
            mock.patch.object(S, "save_pool", return_value={"msg": "ok", "changed": False, "pool": {"id": "p1"}}),
            mock.patch.object(S, "remove_pool", return_value="ok"),
            mock.patch.object(S.PO, "promote_fleet_server", return_value={"msg": "ok"}),
            mock.patch.object(S.PO, "demote_fleet_server", return_value={"msg": "ok"}),
            mock.patch.object(S.FO, "register_unlisted_server", return_value={"id": "s9", "holder": "ALICE", "job": "j9", "ssh": "u@192.0.2.9", "port": 15151}),
            mock.patch.object(S.FO, "adopt_unlisted", return_value={"id": "h9", "job": "j9", "ssh": "u@192.0.2.9", "port": 22}),
            mock.patch.object(S.F, "set_member_manage", return_value={"msg": "ok"}),
            mock.patch.object(S.EH, "add_external", return_value={"host": {"id": "h-new"}}),
            mock.patch.object(S.EH, "test_external", return_value={"ok": True}),
            mock.patch.object(S.EH, "key_external", return_value={"pubkey": "k"}),
            mock.patch.object(S.EH, "token_external", return_value={"token": "t", "rotated": False}),
            mock.patch.object(S.DP, "apply", return_value={"msg": "ok"}),
            mock.patch.object(S.DP, "tell_sessions", return_value={"msg": "ok", "notified": 0}),
            mock.patch.object(S.EP, "push", return_value=({"ok": True}, False)),
            mock.patch.object(S.EP, "register_agent", return_value=({"ok": True, "project": "p-alice"}, False)),
            mock.patch.object(S.budgets, "save_colab", return_value={"online_count": 0}),
            mock.patch.object(S.EP, "cleanup", return_value={"removed": [], "projects": []}),
            mock.patch.object(S.EP, "owner_project", side_effect=lambda hid: "p-alice" if hid == "eph-1" else None),
            mock.patch.object(S.EP, "request_stop", return_value={"ok": True, "project": "p-alice"}),
            mock.patch.object(S.QCTL, "add_jobs", return_value={"added": ["j1"]}),
            mock.patch.object(S.QCTL, "rm_jobs", return_value={"removed": ["j1"]}),
            mock.patch.object(S.QCTL, "move_jobs", return_value={"moved": ["j1"]}),
            mock.patch.object(S.QCTL, "set_par", return_value={"old_par": 1, "par": 2}),
            mock.patch.object(S.QCTL, "new_queue", return_value={"host": "h1", "jobs": "q.txt", "par": 1}),
            mock.patch.object(S.QCTL, "kill_job", return_value={"host": "h1", "job": "j1", "pid": 1, "requeue": False}),
            mock.patch.object(S.QCTL, "retry_jobs", return_value={"retried": ["j1"], "retry_seq": 1, "state_id": "test-state", "all_failed": False}),
            mock.patch.object(S, "report", return_value="R-001"),
            mock.patch.object(S, "triage_report", return_value={"status": "triaged"}),
            mock.patch.object(S, "advance_reports", return_value={"advanced": [], "pending": 0, "stale": 0, "unhandled": []}),
            mock.patch.object(S.WT, "wait", return_value={"rc": 0, "events": []}),
            mock.patch.object(S.A, "check", return_value={"rc": 0, "out": ""}),
            mock.patch.object(S.A, "worker", return_value={"rc": 0, "out": ""}),
            mock.patch.object(S.A, "reset_hist", return_value={"rc": 0, "out": ""}),
            mock.patch.object(S.A, "override", return_value={"rc": 0, "out": ""}),
            mock.patch.object(S.A, "project_init", return_value={"rc": 0, "out": ""}),
            mock.patch.object(S.A, "borrow", return_value={"rc": 0, "out": ""}),
            mock.patch.object(S.A, "host", return_value={"rc": 0, "out": ""}),
            mock.patch.object(S.AG, "sync", return_value=({"ok": True}, False, [])),
            mock.patch.object(S.AG, "ack", return_value={"ok": True}),
        ]
        for p in patches:
            st.enter_context(p)
        return st

    def _lan_api_rows(self) -> list[tuple[str, dict, dict[str, int]]]:
        adm_only = {"anon": 401, "alice": 403, "alice_ro": 403, "bob": 403, "admin_ro": 403, "admin": 200, "admin_ops": 200}
        acct_tok = {"anon": 401, "alice": 403, "alice_ro": 403, "bob": 403, "admin": 403, "admin_ro": 403, "admin_ops": 403}
        p_own = {"anon": 401, "alice": 200, "alice_ro": 403, "bob": 403, "admin": 403, "admin_ro": 403}
        q_base = {"project": "p-alice", "host": "h1", "jobs": "q.txt"}
        return [
            ("/api/login", {"name": "alice", "password": "pw"}, {"anon": 200, "alice": 200, "admin": 200}),
            ("/api/setup", {"name": "alice", "code": "c", "password": "pw"}, {"anon": 200, "alice": 200}),
            ("/api/logout", {}, {"anon": 200, "alice": 200, "admin": 200}),
            ("/api/password", {"old": "a", "new": "b"}, acct_tok),
            ("/api/tokens/add", {"name": "t", "scopes": ["read"]}, acct_tok),
            ("/api/revoke", {"id": "t1"}, acct_tok),
            ("/api/push", {}, acct_tok),
            ("/api/push/test", {}, acct_tok),
            ("/api/account/avatar", {"data": "AAAA"}, acct_tok),
            ("/api/users/add", {"name": "u1"}, adm_only),
            ("/api/users/role", {"name": "alice", "admin": False}, adm_only),
            ("/api/users/reset", {"name": "alice"}, adm_only),
            ("/api/users/revoke", {"name": "alice"}, adm_only),
            ("/api/users/remove", {"name": "alice"}, adm_only),
            ("/api/users/hosts", {"name": "alice", "hosts": ["h1"]}, adm_only),
            ("/api/users/ssh-setup", {"name": "alice", "enabled": True}, adm_only),
            ("/api/users/public-ops", {"name": "boss", "enabled": False}, adm_only),
            ("/api/pools/save", {"id": "p1", "hosts": ["h1"], "members": ["alice"]}, adm_only),
            ("/api/pools/remove", {"id": "p1"}, adm_only),
            ("/api/fleet/promote", {"id": "s-alice"}, dict(adm_only, admin=403, admin_ops=403)),
            ("/api/fleet/demote", {"id": "s-alice"}, dict(adm_only, admin=403, admin_ops=403)),
            ("/api/fleet/register", {"job_id": "123", "holder": "ALICE"}, adm_only),
            ("/api/fleet/adopt", {"job_id": "123"}, adm_only),
            ("/api/admin/deploy", {"bundle": "AAAA"}, adm_only),
            ("/api/deploy/tell", {"commit": "abc1234"}, adm_only),
            ("/api/admin/tell", {"project": "p-alice", "msg": "请暂缓提交"}, adm_only),
            ("/api/report/deployed", {"before": 1700000000}, adm_only),
            ("/api/report/triage", {"report_id": "R-1", "status": "accepted"}, adm_only),
            ("/api/report/fixed", {"issues": [1]}, adm_only),
            ("/api/borrow", {"id": "s-alice"}, dict(adm_only, admin=403, admin_ops=403)),
            ("/api/host/return", {"id": "h1"}, adm_only),
            ("/api/host/restore", {"id": "h1"}, adm_only),
            ("/api/report", {"title": "t", "evidence": "e", "project": "p-alice"}, {"anon": 401, "alice": 201, "alice_ro": 403, "bob": 403, "admin": 201, "admin_ro": 403}),
            ("/api/ephemeral/push", {"project": "p-alice"}, p_own),
            ("/api/ephemeral/register", {"kind": "custom", "project": "p-alice"}, p_own),
            ("/api/ephemeral/colab", {"enabled": True}, {"anon": 401, "alice": 200, "alice_ro": 403, "bob": 200, "admin": 200, "admin_ro": 403}),
            ("/api/ephemeral/cleanup", {"project": "p-alice"}, p_own),
            ("/api/ephemeral/eph-1/stop", {}, p_own),
            ("/api/queue/add", {**q_base, "lines": ["echo 1"]}, p_own),
            ("/api/queue/rm", {**q_base, "names": ["j1"]}, p_own),
            ("/api/queue/move", {"project": "p-alice", "from_host": "h1", "from_jobs": "q.txt", "to_host": "h1", "to_jobs": "q2.txt", "names": ["j1"]}, p_own),
            ("/api/queue/par", {**q_base, "par": 2}, p_own),
            ("/api/queue/new", q_base, p_own),
            ("/api/queue/kill", {"project": "p-alice", "host": "h1", "job": "j1"}, p_own),
            ("/api/queue/retry", {**q_base, "names": ["j1"]}, p_own),
            ("/api/hosts/external", {"id": "h-new", "ssh": "u@203.0.113.52"}, {"anon": 401, "alice": 201, "alice_ro": 403, "admin": 201, "admin_ro": 403}),
            ("/api/hosts/external/h-ext-alice/test", {}, {"anon": 401, "alice": 200, "bob": 403, "admin": 403}),
            ("/api/hosts/external/h-ext-alice/key", {}, {"anon": 401, "alice": 200, "bob": 403, "admin": 403}),
            ("/api/hosts/external/h-ext-alice/token", {}, {"anon": 401, "alice": 200, "bob": 403, "admin": 403}),
            ("/api/fleet/manage", {"id": "s-alice", "on": True}, dict(p_own, admin=403)),
            ("/api/worker/start", {"host": "h1"}, {"anon": 401, "alice": 403, "bob": 403, "admin": 200, "admin_ro": 403}),
            ("/api/worker/start", {"host": "h-ext-alice"}, {"anon": 401, "alice": 200, "bob": 403, "admin": 403}),
            ("/api/worker/stop", {"host": "h1"}, {"anon": 401, "alice": 403, "admin": 200, "admin_ro": 403}),
            ("/api/worker/limit", {"host": "h1", "args": ["t=1"]}, {"anon": 401, "alice": 403, "admin": 200, "admin_ro": 403}),
            ("/api/worker/add", {"host": "h1", "project": "p-alice", "args": ["/r", "q.txt"]}, p_own),
            ("/api/worker/rm", {"host": "h1", "project": "p-alice", "args": ["/r", "q.txt"]}, p_own),
            ("/api/worker/status", {"host": "h1"}, {"anon": 401, "alice": 200, "alice_ro": 403, "bob": 403, "admin": 200, "admin_ro": 403}),
            ("/api/worker/fit", {"host": "h1", "project": "p-alice", "args": ["j1"]}, p_own),
            ("/api/worker/clean", {"host": "h1", "project": "p-alice"}, p_own),
            ("/api/worker/reset-hist", {"host": "h1", "project": "p-alice", "tag": "t"}, p_own),
            ("/api/override/pause", {"target": "p-alice"}, p_own),
            ("/api/override/resume", {"target": "p-alice"}, p_own),
            ("/api/override/focus", {"target": "p-alice"}, p_own),
            ("/api/override/unfocus", {"target": "p-alice"}, p_own),
            ("/api/override/drain", {"target": "h1"}, adm_only),
            ("/api/override/undrain", {"target": "h1"}, adm_only),
            ("/api/wait", {"project": "p-alice"}, p_own),
            ("/api/project/init", {"host": "h1", "name": "d1"}, {"anon": 401, "alice": 200, "alice_ro": 403, "bob": 403, "admin": 200, "admin_ro": 403}),
            ("/api/project/p-alice/check", {"text": ""}, p_own),
            ("/api/no-such-act", {}, {"anon": 401, "alice": 403, "alice_ro": 403, "bob": 403, "admin_ro": 403, "admin": 404, "admin_ops": 404}),
            ("/api/me", {}, {"anon": 401, "alice": 403, "admin": 404, "admin_ops": 404}),
        ]

    def test_api_post_matrix_lan(self) -> None:
        with self._api_stubs():
            for path, payload, expects in self._lan_api_rows():
                for role, want in expects.items():
                    with self.subTest(entry="lan", path=path, role=role):
                        st, _, _ = _post_json(self.lan_port, path, payload, tok=self.toks[role])
                        self.assertEqual(st, want)

    def test_api_post_matrix_public(self) -> None:
        lan_only = {"anon": 404, "alice": 404, "alice_ro": 404, "bob": 404, "admin": 404, "admin_ro": 404, "admin_ops": 404}
        ops_pub = {"anon": 401, "alice": 403, "bob": 403, "admin": 403, "admin_ro": 403, "admin_ops": 200}
        rows = [
            ("/api/users/add", {"name": "u1"}, lan_only),
            ("/api/users/public-ops", {"name": "boss", "enabled": True}, lan_only),
            ("/api/pools/save", {"id": "p1", "hosts": ["h1"], "members": ["alice"]}, lan_only),
            ("/api/pools/remove", {"id": "p1"}, lan_only),
            ("/api/fleet/promote", {"id": "s-alice"}, lan_only),
            ("/api/fleet/demote", {"id": "s-alice"}, lan_only),
            ("/api/fleet/register", {"job_id": "123", "holder": "ALICE"}, lan_only),
            ("/api/fleet/adopt", {"job_id": "123"}, lan_only),
            ("/api/admin/deploy", {"bundle": "AAAA"}, lan_only),
            ("/api/deploy/tell", {"commit": "abc1234"}, lan_only),
            ("/api/admin/tell", {"project": "p-alice", "msg": "请暂缓提交"}, {"anon": 401, "alice": 403, "admin": 200, "admin_ro": 403, "admin_ops": 200}),
            ("/api/report/deployed", {"before": 1700000000}, lan_only),
            ("/api/borrow", {"id": "s-alice"}, dict(ops_pub, admin_ops=403)),
            ("/api/host/return", {"id": "h1"}, ops_pub),
            ("/api/host/restore", {"id": "h1"}, ops_pub),
            ("/api/fleet/manage", {"id": "s-alice", "on": True}, {"anon": 401, "alice": 200, "bob": 403, "admin": 403, "admin_ops": 403}),
            ("/api/worker/start", {"host": "h1"}, {"anon": 401, "alice": 403, "admin": 404, "admin_ops": 404}),
            ("/api/worker/start", {"host": "h-ext-alice"}, {"anon": 401, "alice": 200, "bob": 403, "admin": 404}),
            ("/api/report/triage", {"report_id": "R-1", "status": "accepted"}, {"anon": 401, "alice": 403, "admin": 200, "admin_ops": 200}),
            ("/api/report/fixed", {"issues": [1]}, {"anon": 401, "alice": 403, "admin": 200, "admin_ops": 200}),
            ("/api/no-such-act", {}, {"anon": 401, "alice": 403, "admin": 404, "admin_ops": 404}),
        ]
        with self._api_stubs():
            for path, payload, expects in rows:
                for role, want in expects.items():
                    with self.subTest(entry="public", path=path, role=role):
                        st, _, _ = _post_json(self.pub_port, path, payload, tok=self.toks[role])
                        self.assertEqual(st, want)

    def test_api_account_session_and_agent_channels(self) -> None:
        acct_rows = [
            ("/api/password", {"old": "a", "new": "b"}, 200),
            ("/api/tokens/add", {"name": "t1", "scopes": ["read"]}, 200),
            ("/api/revoke", {"id": "t1"}, 200),
            ("/api/push", {}, 200),
            ("/api/push/test", {}, 200),
            ("/api/account/avatar", {"data": "AAAA"}, 200),
            ("/api/account/avatar", {}, 400),
        ]
        with self._api_stubs():
            for path, payload, want in acct_rows:
                with self.subTest(session_path=path):
                    st, _, _ = _post_json(self.lan_port, path, payload, cookie=self.sess_cookie)
                    self.assertEqual(st, want)
            for path in ("/api/agent/sync", "/api/agent/ack"):
                for role in ("anon", "alice", "admin", "admin_ops"):
                    with self.subTest(agent_path=path, role=role):
                        st, _, _ = _post_json(self.lan_port, path, {}, tok=self.toks[role])
                        self.assertEqual(st, 401)
                st_ok, _, _ = _post_json(self.lan_port, path, {}, tok=self.agent_tok)
                self.assertEqual(st_ok, 200)

    def test_api_gate_json_errors_and_keepalive_isolation(self) -> None:
        st415, _, _ = _http_req(self.lan_port, "/api/login", method="POST", body=b"{}")
        self.assertEqual(st415, 415)
        st403, _, _ = _post_json(self.lan_port, "/api/login", {}, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st403, 403)
        st400, _, _ = _http_req(self.lan_port, "/api/login", method="POST",
                                headers={"Content-Type": "application/json"}, body=b"{bad")
        self.assertEqual(st400, 400)
        conn = http.client.HTTPConnection("127.0.0.1", self.lan_port, timeout=10)
        self.addCleanup(conn.close)
        seq = [
            ("/api/ephemeral/push", {"project": "p-alice"}, self.toks["alice"], 200),
            ("/api/no-such-act", {}, self.toks["admin"], 404),
            ("/api/users/add", {"name": "u2"}, self.toks["alice"], 403),
            ("/api/report/fixed", {"issues": [1]}, self.toks["admin"], 200),
            ("/api/no-such-act", {}, self.toks["alice"], 403),
        ]
        with self._api_stubs():
            for path, payload, tok, want in seq:
                raw = json.dumps(payload).encode("utf-8")
                hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {tok}", "Connection": "keep-alive"}
                conn.request("POST", path, body=raw, headers=hdrs)
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, want, path)


class ServeOwnMatrixTest(MediumTest):
    """4b：全量 _own 策略、非 /api/ POST 与 PUT/PATCH/DELETE × 7 身份权限矩阵与防串态校验。"""

    def setUp(self) -> None:
        super().setUp()
        self.tmp = fixtures.isolated(self, lan="off", primary=True)
        self._init_env()
        self._start_servers()

    def _init_env(self) -> None:
        for p in (
            mock.patch.object(S.Project, "start", lambda self, name: None),
            mock.patch.object(S, "log", lambda msg: None),
            mock.patch.object(S.DP, "head", return_value="0" * 40),
        ):
            p.start()
            self.addCleanup(p.stop)
        with mock.patch.object(FB, "log_events"):
            FB.set_person("OWNER", create=True, roster_only=True)
            FB.set_person("OTHER", create=True, roster_only=True)
        self.toks = {
            "anon": None,
            "admin": fixtures.make_token("boss", "admin", ("admin", "deploy", "backup", "reports", "project", "read")),
            "admin_ro": U.token_add("boss", "ro", ["read"])[0],
            "admin_ops": fixtures.make_token("boss2", "admin", ("admin", "deploy", "backup", "reports", "project", "read")),
            "alice": fixtures.make_token("alice", "user", ("read", "project")),
            "alice_ro": U.token_add("alice", "ro", ["read"])[0],
            "bob": fixtures.make_token("bob", "user", ("read", "project")),
        }
        write_atomic(
            K.hosts_file(),
            '[[hosts]]\nid = "h1"\nssh = "remote-h1"\nusers = ["alice"]\n'
            '[[hosts]]\nid = "h-priv-alice"\nssh = "u@203.0.113.51"\nstandalone = true\nowner = "alice"\nshare = "private"\n'
            '[[hosts]]\nid = "h-share-alice"\nssh = "u@203.0.113.52"\nstandalone = true\nowner = "alice"\nshare = "private"\nusers = ["boss", "bob"]\n'
            '[fleet]\n'
            '[[fleet.servers]]\nid = "s-alice"\nholder = "OWNER"\nssh = "root@192.0.2.10"\nport = 15101\npool = "p1"\n'
            '[[fleet.servers]]\nid = "s-bob"\nholder = "OTHER"\nssh = "root@192.0.2.11"\nport = 15102\npool = "p1"\n',
        )
        with U._edit() as d:
            d["users"]["alice"]["fleet_person"] = "OWNER"
            d["users"]["bob"]["fleet_person"] = "OTHER"
        U.set_public_ops("boss2", True, "测试")
        code = fixtures.add_account("sessuser", "user")
        self.sess_cookie, _ = U.setup("sessuser", code, "sess-pass-1234", "lan", "test")
        PJ.put_config("p-alice", 'id = "p-alice"\ntitle = "Alice项目"\n[[hosts]]\nid = "h1"\nlabel = "H1"\n', {}, None, owner="alice", by="测试", ops=True)
        PJ.put_config("p-boss", 'id = "p-boss"\ntitle = "Boss项目"\n[[hosts]]\nid = "h1"\nlabel = "H1"\n', {}, None, owner="boss", by="测试", ops=True)
        out_dir = PJ.out_dir("p-alice")
        out_dir.mkdir(parents=True, exist_ok=True)
        write_atomic(out_dir / "snapshot.json", json.dumps({"id": "p-alice", "title": "Alice项目", "hosts": [{"id": "h1"}]}, ensure_ascii=False))
        snap = {
            "generated": 1700000000,
            "hosts": [fixtures.fake_host("h1", status={"host": "h1"}), fixtures.fake_host("h-share-alice", status={"host": "h-share-alice"})],
            "regs": [
                {"host": "h1", "queues": [{"root": "/r", "jobs": "q.txt", "project": "p-alice"}]},
                {"host": "h-share-alice", "queues": [
                    {"root": "/r", "jobs": "q.txt", "project": "p-alice"},
                    {"root": "/rb", "jobs": "qb.txt", "project": "p-boss"},
                ]},
            ],
            "projects": [
                {"id": "p-alice", "title": "Alice项目", "owner": "alice", "hosts": ["h1"]},
                {"id": "p-boss", "title": "Boss项目", "owner": "boss", "hosts": ["h1"]},
            ],
            "fleet": {"servers": [], "people": {}},
        }
        write_atomic(state_dir() / "snapshot.json", json.dumps(snap, ensure_ascii=False))

    def _start_servers(self) -> None:
        self.srv = S.Server(("127.0.0.1", 0))
        self.srv.sync()
        self.pub = S.Listener(("127.0.0.1", 0), self.srv)
        self.lan_port = self.srv.server_address[1]
        self.pub_port = self.pub.server_address[1]
        for s in (self.srv, self.pub):
            threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)

    def _stubs(self) -> contextlib.ExitStack:
        st = contextlib.ExitStack()
        patches = [
            mock.patch.object(S.L, "check", return_value={"ok": True}),
            mock.patch.object(S.LK, "ensure_lan", return_value={"ok": True}),
            mock.patch.object(S.FO, "refresh_pools", return_value={"pools": []}),
            mock.patch.object(S.FO, "dismiss", return_value=None),
            mock.patch.object(S.FO, "view", return_value={"ok": True}),
            mock.patch.object(S.FV, "view", return_value={"servers": []}),
            mock.patch.object(self.srv.fleet, "tick", return_value=None),
            mock.patch.object(S.R, "cancel", return_value="已取消"),
            mock.patch.object(S, "set_weight", return_value="ok"),
            mock.patch.object(S, "set_sched_ovr", return_value="ok"),
            mock.patch.object(S, "tell", return_value=None),
            mock.patch.object(S.PJ, "set_owner", return_value="ok"),
            mock.patch.object(S.PJ, "set_compute", return_value="ok"),
            mock.patch.object(S.PJ, "compute_view", return_value={"compute": None}),
            mock.patch.object(S.PJ, "set_config", return_value=[]),
            mock.patch.object(S.PJ, "put_config", return_value={"id": "p-alice", "ver": "v2", "created": False, "changed": []}),
            mock.patch.object(self.srv, "delete_project", return_value="ok"),
            mock.patch.object(S, "reg_move", return_value="ok"),
            mock.patch.object(S, "reg_rm", return_value="ok"),
            mock.patch.object(S.EH, "edit_external", return_value={"host": {"id": "h-priv-alice"}}),
            mock.patch.object(S.EH, "remove_external", return_value={"ok": True}),
            mock.patch.object(S.U, "clear_avatar", return_value={"ok": True}),
            mock.patch.object(self.srv.overview, "collect_now", return_value=True),
            mock.patch.object(self.srv.projects["p-alice"], "collect_now", return_value=True),
            mock.patch.object(S.QCTL, "ls_queues", return_value={"queues": []}),
            mock.patch.object(S.QCTL, "add_jobs", return_value={"added": ["j1"]}),
            mock.patch.object(S.A, "worker", return_value={"rc": 0, "out": ""}),
            mock.patch.object(S.A, "reset_hist", return_value={"rc": 0, "out": ""}),
            mock.patch.object(S.A, "project_init", return_value={"rc": 0, "out": ""}),
            mock.patch.object(S.A, "override", return_value={"rc": 0, "out": ""}),
            mock.patch.object(S.WT, "wait", return_value={"rc": 0, "events": []}),
            mock.patch.object(S, "report", return_value="R-001"),
            mock.patch.object(S.EP, "cleanup", return_value={"removed": [], "projects": []}),
            mock.patch.object(S.EP, "owner_project", side_effect=lambda hid: "p-alice" if hid == "eph-1" else ("p-boss" if hid == "eph-boss" else None)),
            mock.patch.object(S.EP, "request_stop", return_value={"ok": True, "project": "p-alice"}),
            mock.patch.object(S.EP, "active_agent_host", side_effect=lambda hid: {"id": hid, "project": "p-alice", "ephemeral": True, "transport": "agent"} if hid == "eph-a1" else None),
        ]
        try:
            for p in patches:
                st.enter_context(p)
        except Exception:
            st.close()
            raise
        return st

    def _lan_non_api_rows(self) -> list[tuple[str, str, dict, dict[str, int]]]:
        adm = {"anon": 401, "alice": 403, "alice_ro": 403, "bob": 403, "admin_ro": 403, "admin": 200, "admin_ops": 200}
        p_own = {"anon": 401, "alice": 200, "alice_ro": 403, "bob": 403, "admin": 403, "admin_ro": 403}
        priv_own = {"anon": 401, "alice": 200, "alice_ro": 403, "bob": 403, "admin": 403, "admin_ro": 403, "admin_ops": 403}
        mv = {"to": "h1", "items": [{"host": "h1", "root": "/r", "jobs": "q.txt", "project": "p-alice"}]}
        rm = {"host": "h1", "project": "p-alice", "items": [{"root": "/r", "jobs": "q.txt"}]}
        return [
            ("POST", "/fleet/pools/refresh", {}, {"anon": 401, "alice": 403, "bob": 403, "admin": 200, "admin_ro": 200, "admin_ops": 200}),
            ("POST", "/fleet/op/dismiss", {}, adm),
            ("POST", "/fleet/probe/s-alice", {}, dict(adm, admin=403, admin_ops=403)),
            ("POST", "/renew/h1/cancel", {}, adm),
            ("POST", "/sched/weight", {"project": "p-alice", "weight": 2}, dict(adm, admin=403, admin_ops=403)),
            ("POST", "/sched/focus", {"project": "p-alice"}, p_own),
            ("POST", "/sched/pause", {"project": "p-alice"}, p_own),
            ("POST", "/project/owner", {"project": "p-alice", "owner": "alice"}, adm),
            ("POST", "/project/delete", {"project": "p-alice", "revision": "r1"}, dict(adm, admin=403, admin_ops=403)),
            ("POST", "/project/compute", {"project": "p-alice", "compute": None}, p_own),
            ("POST", "/project/config", {"project": "p-alice", "set": {}}, p_own),
            ("POST", "/reg/move", mv, p_own),
            ("POST", "/reg/rm", rm, p_own),
            ("POST", "/p/p-alice/collect", {}, p_own),
            ("POST", "/p/no-such/collect", {}, {"anon": 401, "alice": 403, "admin": 404}),
            ("POST", "/collect", {}, adm),
            ("POST", "/no-such-post", {}, {"anon": 401, "alice": 403, "admin": 404}),
            ("PUT", "/api/hosts/external/h-priv-alice", {"label": "x"}, priv_own),
            ("PATCH", "/api/hosts/external/h-priv-alice", {"label": "x"}, priv_own),
            ("DELETE", "/api/hosts/external/h-priv-alice", {}, priv_own),
            ("PUT", "/api/project/p-alice/config", {"text": 'id = "p-alice"\n', "files": {}}, p_own),
            ("DELETE", "/api/account/avatar", {}, {"anon": 401, "alice": 403, "admin": 403, "admin_ops": 403}),
            ("PUT", "/api/nope", {}, {"anon": 401, "alice": 403, "admin": 404}),
            ("PATCH", "/api/nope", {}, {"anon": 401, "alice": 403, "admin": 404}),
            ("DELETE", "/api/nope", {}, {"anon": 401, "alice": 403, "admin": 404}),
        ]

    def test_non_api_post_and_rest_matrix_lan(self) -> None:
        with self._stubs():
            for method, path, payload, expects in self._lan_non_api_rows():
                for role, want in expects.items():
                    with self.subTest(entry="lan", method=method, path=path, role=role):
                        st, _, _ = _json_req(self.lan_port, method, path, payload, tok=self.toks[role])
                        self.assertEqual(st, want)
            st_av, _, _ = _json_req(self.lan_port, "DELETE", "/api/account/avatar", {}, cookie=self.sess_cookie)
            self.assertEqual(st_av, 200)

    def test_non_api_post_and_rest_matrix_public(self) -> None:
        ops_pub = {"anon": 401, "alice": 403, "bob": 403, "admin": 403, "admin_ro": 403, "admin_ops": 200}
        rows = [
            ("POST", "/fleet/pools/refresh", {}, {"anon": 401, "alice": 403, "admin": 403, "admin_ro": 403, "admin_ops": 200}),
            ("POST", "/fleet/op/dismiss", {}, ops_pub),
            ("POST", "/fleet/probe/s-alice", {}, dict(ops_pub, admin_ops=403)),
            ("POST", "/renew/h1/cancel", {}, ops_pub),
            ("POST", "/sched/focus", {"project": "p-alice"}, {"anon": 401, "alice": 200, "bob": 403, "admin": 403, "admin_ops": 403}),
            ("POST", "/project/compute", {"project": "p-alice", "compute": None}, {"anon": 401, "alice": 200, "bob": 403, "admin": 403}),
            ("POST", "/reg/rm", {"host": "h1", "project": "p-alice", "items": [{"root": "/r", "jobs": "q.txt"}]}, {"anon": 401, "alice": 200, "bob": 403, "admin": 403}),
            ("POST", "/p/p-alice/collect", {}, {"anon": 401, "alice": 200, "bob": 403, "admin": 403}),
            ("POST", "/collect", {}, {"anon": 401, "alice": 403, "admin": 200, "admin_ops": 200}),
            ("PUT", "/api/hosts/external/h-priv-alice", {"label": "x"}, {"anon": 401, "alice": 200, "bob": 403, "admin": 403, "admin_ops": 403}),
            ("PATCH", "/api/hosts/external/h-priv-alice", {"label": "x"}, {"anon": 401, "alice": 200, "bob": 403, "admin": 403, "admin_ops": 403}),
            ("DELETE", "/api/hosts/external/h-priv-alice", {}, {"anon": 401, "alice": 200, "bob": 403, "admin": 403, "admin_ops": 403}),
            ("PUT", "/api/project/p-alice/config", {"text": 'id = "p-alice"\n', "files": {}}, {"anon": 401, "alice": 200, "bob": 403, "admin": 403}),
        ]
        with self._stubs():
            for method, path, payload, expects in rows:
                for role, want in expects.items():
                    with self.subTest(entry="public", method=method, path=path, role=role):
                        st, _, _ = _json_req(self.pub_port, method, path, payload, tok=self.toks[role])
                        self.assertEqual(st, want)

    def _own_boundary_rows(self) -> list[tuple[str, str, dict | None, str, int]]:
        return [
            # 管理员不得触碰他人私有机 h-priv-alice
            ("GET", "/api/queue/ls?project=p-boss&host=h-priv-alice", None, "admin", 200),
            ("POST", "/api/queue/add", {"project": "p-boss", "host": "h-priv-alice", "jobs": "q.txt", "lines": ["echo 1"]}, "admin", 403),
            ("POST", "/api/worker/status", {"host": "h-priv-alice"}, "admin", 403),
            ("POST", "/api/project/init", {"host": "h-priv-alice", "name": "d1"}, "admin", 403),
            ("POST", "/api/override/pause", {"target": "p-boss", "hosts": ["h-priv-alice"]}, "admin", 403),
            ("POST", "/api/override/drain", {"target": "h-priv-alice"}, "admin", 403),
            ("POST", "/api/worker/stop", {"host": "h-priv-alice"}, "admin", 403),
            ("POST", "/reg/rm", {"host": "h-priv-alice", "project": "p-boss", "items": [{"root": "/rb", "jobs": "qb.txt"}]}, "admin", 403),
            # 管理员排障可读两方项目，共享不授权代管或写入个人机
            ("GET", "/api/queue/ls?project=p-boss&host=h-share-alice", None, "admin", 200),
            ("GET", "/api/queue/ls?project=p-alice&host=h-share-alice", None, "admin", 200),
            ("POST", "/api/queue/add", {"project": "p-boss", "host": "h-share-alice", "jobs": "qb.txt", "lines": ["echo 1"]}, "admin", 403),
            ("POST", "/api/queue/add", {"project": "p-alice", "host": "h-share-alice", "jobs": "q.txt", "lines": ["echo 1"]}, "admin", 403),
            ("POST", "/api/worker/clean", {"host": "h-share-alice", "project": "p-boss"}, "admin", 403),
            ("POST", "/api/worker/clean", {"host": "h-share-alice", "project": "p-alice"}, "admin", 403),
            ("POST", "/api/worker/fit", {"host": "h-share-alice", "project": "p-boss", "args": ["j1"]}, "admin", 200),
            ("POST", "/api/worker/fit", {"host": "h-share-alice", "project": "p-alice", "args": ["j1"]}, "admin", 403),
            ("POST", "/api/worker/add", {"host": "h-share-alice", "project": "p-boss", "args": ["/rb", "qb2.txt"]}, "admin", 403),
            ("POST", "/api/worker/add", {"host": "h-share-alice", "project": "p-alice", "args": ["/r", "q2.txt"]}, "admin", 403),
            ("POST", "/api/worker/rm", {"host": "h-share-alice", "args": ["/rb", "qb.txt"]}, "admin", 403),
            ("POST", "/api/worker/rm", {"host": "h-share-alice", "args": ["/r", "q.txt"]}, "admin", 403),
            ("POST", "/api/worker/reset-hist", {"host": "h-share-alice", "project": "p-boss", "tag": "t"}, "admin", 403),
            ("POST", "/api/worker/reset-hist", {"host": "h-share-alice", "project": "p-alice", "tag": "t"}, "admin", 403),
            ("POST", "/api/override/pause", {"target": "p-boss", "hosts": ["h-share-alice"]}, "admin", 403),
            ("POST", "/api/override/pause", {"target": "p-alice", "hosts": ["h-share-alice"]}, "admin", 403),
            ("POST", "/reg/rm", {"host": "h-share-alice", "project": "p-boss", "items": [{"root": "/rb", "jobs": "qb.txt"}]}, "admin", 403),
            ("POST", "/reg/rm", {"host": "h-share-alice", "project": "p-alice", "items": [{"root": "/r", "jobs": "q.txt"}]}, "admin", 403),
            ("POST", "/reg/move", {"to": "h1", "items": [{"host": "h-share-alice", "root": "/rb", "jobs": "qb.txt", "project": "p-boss"}]}, "admin", 403),
            ("POST", "/reg/move", {"to": "h1", "items": [{"host": "h-share-alice", "root": "/r", "jobs": "q.txt", "project": "p-alice"}]}, "admin", 403),
            # 普通用户对象隔离边界：drain/worker_ctrl 临时 Agent、ephemeral、report、wait
            ("POST", "/api/override/drain", {"target": "eph-a1"}, "alice", 200),
            ("POST", "/api/override/drain", {"target": "eph-a1"}, "bob", 403),
            ("POST", "/api/override/drain", {"target": "h1"}, "alice", 403),
            ("POST", "/api/worker/stop", {"host": "eph-a1"}, "alice", 200),
            ("POST", "/api/worker/stop", {"host": "eph-a1"}, "bob", 403),
            ("POST", "/api/ephemeral/eph-ghost/stop", {}, "alice", 403),
            ("POST", "/api/ephemeral/cleanup", {"host_id": "eph-boss"}, "alice", 403),
            ("POST", "/api/ephemeral/cleanup", {"project": "p-boss"}, "alice", 403),
            ("POST", "/api/report", {"title": "t", "evidence": "e", "host": "h1"}, "bob", 403),
            ("POST", "/api/wait", {"project": "p-alice", "jobs": ["p-boss/j1"]}, "alice", 403),
        ]

    def test_own_admin_personal_host_and_user_isolation(self) -> None:
        with self._stubs():
            for method, path, payload, role, want in self._own_boundary_rows():
                with self.subTest(method=method, path=path, role=role):
                    if method == "GET":
                        st, _, _ = _http_req(self.lan_port, path, tok=self.toks[role])
                    else:
                        st, _, _ = _json_req(self.lan_port, method, path, payload, tok=self.toks[role])
                    self.assertEqual(st, want)

    def test_own_gate_invalid_json_and_keepalive_isolation(self) -> None:
        for method, path in (("PUT", "/api/project/p-alice/config"), ("PATCH", "/api/hosts/external/h-priv-alice"),
                             ("DELETE", "/api/hosts/external/h-priv-alice"), ("POST", "/sched/focus")):
            st415, _, _ = _http_req(self.lan_port, path, method=method, tok=self.toks["alice"], body=b"{}")
            self.assertEqual(st415, 415, (method, path))
            st403, _, _ = _json_req(self.lan_port, method, path, {}, tok=self.toks["alice"], headers={"Sec-Fetch-Site": "cross-site"})
            self.assertEqual(st403, 403, (method, path))
        for path in ("/sched/focus", "/reg/rm", "/api/worker/stop", "/api/override/drain", "/api/ephemeral/cleanup"):
            st400, _, _ = _http_req(self.lan_port, path, method="POST", tok=self.toks["alice"],
                                    headers={"Content-Type": "application/json"}, body=b"{bad")
            self.assertEqual(st400, 400, path)
        conn = http.client.HTTPConnection("127.0.0.1", self.lan_port, timeout=10)
        self.addCleanup(conn.close)
        seq = [
            ("POST", "/sched/focus", {"project": "p-alice"}, self.toks["alice"], 200),
            ("PUT", "/api/project/p-alice/config", {"text": 'id = "p-alice"\n', "files": {}}, self.toks["bob"], 403),
            ("POST", "/collect", {}, self.toks["admin"], 200),
            ("PATCH", "/api/hosts/external/h-priv-alice", {"label": "x"}, self.toks["alice"], 200),
            ("DELETE", "/api/nope", {}, self.toks["admin"], 404),
            ("POST", "/no-such", {}, self.toks["admin"], 404),
            ("POST", "/p/p-alice/collect", {}, self.toks["alice"], 200),
            ("GET", "/fleet/s-alice.json", None, self.toks["bob"], 403),
        ]
        with self._stubs():
            for method, path, payload, tok, want in seq:
                hdrs = {"Authorization": f"Bearer {tok}", "Connection": "keep-alive"}
                raw = None
                if payload is not None:
                    hdrs["Content-Type"] = "application/json"
                    raw = json.dumps(payload).encode("utf-8")
                conn.request(method, path, body=raw, headers=hdrs)
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, want, (method, path))

    def test_ack_no_work_permissions_csrf_standby_and_snapshot_sync(self) -> None:
        from labmon import lease as LS
        from labmon import waits as WT
        nw_key = "no_work:1793600000"
        out = PJ.out_dir("p-alice")
        sf = WT.state_file(out)
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps({
            "reported": [], "last": {}, "wait_t": 1793590000.0,
            "pending_no_work": {"key": nw_key, "since": 1793600000.0, "msg": "跑空"},
            "escalated_pushed": {nw_key: 1793600100.0},
        }), encoding="utf-8")
        alert_obj = {"key": nw_key, "to": "both", "msg": "跑空", "page": "已跑完未挂", "wait_escalated": True}
        (out / "snapshot.json").write_text(json.dumps({"generated": 1793600200.0, "hosts": [], "lanes": [], "alerts": [alert_obj]}), encoding="utf-8")
        glob_path = state_dir() / "snapshot.json"
        glob_snap = json.loads(glob_path.read_text(encoding="utf-8"))
        glob_snap["projects"] = [{"id": "p-alice", "title": "Alice", **S._project_alert_summary([alert_obj])}]
        glob_path.write_text(json.dumps(glob_snap), encoding="utf-8")
        path = "/api/project/p-alice/ack-no-work"
        st401, _, _ = _post_json(self.lan_port, path, {"key": nw_key})
        st415, _, _ = _http_req(self.lan_port, path, method="POST", tok=self.toks["alice"], body=b"{}")
        st_csrf, _, _ = _post_json(self.lan_port, path, {"key": nw_key}, tok=self.toks["alice"], headers={"Sec-Fetch-Site": "cross-site"})
        st_bob, _, _ = _post_json(self.lan_port, path, {"key": nw_key}, tok=self.toks["bob"])
        st_404, _, _ = _post_json(self.lan_port, "/api/project/no-such-proj/ack-no-work", {"key": nw_key}, tok=self.toks["admin"])
        st_400, _, _ = _post_json(self.lan_port, path, {"key": "failed:j1"}, tok=self.toks["alice"])
        self.assertEqual((st401, st415, st_csrf, st_bob, st_404, st_400), (401, 415, 403, 403, 404, 400))
        with mock.patch.object(LS, "primary", return_value=False):
            st_sb, _, raw_sb = _post_json(self.lan_port, path, {"key": nw_key}, tok=self.toks["alice"])
        self.assertEqual((st_sb, json.loads(raw_sb).get("standby")), (409, True))
        st_ok, _, raw_ok = _post_json(self.lan_port, path, {"key": nw_key}, tok=self.toks["alice"])
        self.assertEqual((st_ok, json.loads(raw_ok)), (200, {"ok": True, "key": nw_key}))
        self.assertEqual(json.loads((out / "snapshot.json").read_text(encoding="utf-8"))["alerts"], [])
        gs_after = json.loads(glob_path.read_text(encoding="utf-8"))["projects"][0]
        self.assertEqual((gs_after["alerts"], gs_after["alert_msgs"]), (0, []))
        self.assertNotIn("alert_items", gs_after)
        st_adm, _, raw_adm = _post_json(self.lan_port, path, {"key": nw_key}, tok=self.toks["admin"])
        self.assertEqual(st_adm, 403, raw_adm)


if __name__ == "__main__":
    unittest.main()
