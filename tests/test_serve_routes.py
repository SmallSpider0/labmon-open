"""serve.ROUTES 表驱动分派（7a）与 GET 路由 × 身份状态码/通用契约快照表（4b，Part of #897）。"""
from __future__ import annotations

import gzip
import http.client
import json
import threading
import unittest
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
              headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    hdrs = dict(headers or {})
    if tok:
        hdrs["Authorization"] = f"Bearer {tok}"
    try:
        conn.request(method, path, headers=hdrs)
        resp = conn.getresponse()
        body = resp.read()
        out_h = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, out_h, body
    finally:
        conn.close()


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

    def test_routes_table_policies_and_order(self) -> None:
        lan_gets = {r.path.pattern for r in S.ROUTES if r.method == "GET" and r.lan}
        self.assertEqual(lan_gets, {r"/api/admin/backup", r"/api/admin/deploy", r"/api/users", r"/api/pools/options"})
        for p in ("/login", "/favicon.ico", "/healthz"):
            self.assertEqual(S.route_of("GET", p).scope, S.OPEN, p)
        for p in ("/api/agent/poll", "/api/agent/bundle"):
            self.assertEqual(S.route_of("GET", p).scope, S.AGENT, p)
        for p in ("/fleet/op.json", "/fleet/plan.json", "/fleet/pools.json", "/fleet/person/Alice.json", "/fleet/unknown"):
            r = S.route_of("GET", p)
            self.assertTrue(r.admin, p)
        self.assertEqual(S.route_of("GET", "/fleet/s-alice.json").own, "fleet_srv")
        self.assertFalse(S.route_of("GET", "/fleet/s-alice.json").admin)
        fallback = S.route_of("GET", "/unregistered/path")
        self.assertEqual((fallback.scope, fallback.admin, fallback.lan, fallback.handler), ("read", False, False, None))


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
        write_atomic(
            K.hosts_file(),
            '[[hosts]]\nid = "h1"\nssh = "remote-h1"\nusers = ["alice"]\n'
            '[[hosts]]\nid = "h-ext"\ntransport = "agent"\n'
            '[fleet]\n'
            '[[fleet.servers]]\nid = "s-alice"\nholder = "OWNER"\nssh = "root@192.0.2.10"\nport = 15101\npool = "p1"\n'
            '[[fleet.servers]]\nid = "s-bob"\nholder = "OTHER"\nssh = "root@192.0.2.11"\nport = 15102\npool = "p1"\n',
        )
        self.toks = {
            "anon": None,
            "admin": fixtures.make_token("boss", "admin", ("admin", "deploy", "backup", "reports", "project", "read")),
            "admin_ro": U.token_add("boss", "ro", ["read"])[0],
            "admin_ops": fixtures.make_token("boss2", "admin", ("admin", "deploy", "backup", "reports", "project", "read")),
            "alice": fixtures.make_token("alice", "user", ("read", "project")),
            "alice_ro": U.token_add("alice", "ro", ["read"])[0],
            "bob": fixtures.make_token("bob", "user", ("read", "project")),
        }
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
            ("/api/project/p-alice/config", {"anon": 401, "alice": 200, "bob": 403, "admin": 200}),
            ("/api/project/p-unreg/config", {"anon": 401, "alice": 404, "admin": 404}),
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
            ("/p/p-alice/snapshot.json", {"anon": 401, "alice": 200, "bob": 403, "admin": 200}),
            ("/p/p-alice/events.json", {"anon": 401, "alice": 200, "bob": 403, "admin": 200}),
            ("/p/p-alice/unknown", {"anon": 302, "alice": 404, "bob": 403, "admin": 404}),
            ("/p/no-such/", {"anon": 302, "alice": 403, "admin": 404}),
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

    def test_get_status_matrix_lan(self) -> None:
        with mock.patch.object(S.FV, "detail", return_value={"id": "s-alice", "series": []}), \
             mock.patch.object(S.FV, "person", return_value={"name": "OWNER", "days": []}), \
             mock.patch.object(S.FB, "preview", return_value={"kind": "open", "ok": True}):
            for path, expects in self._lan_matrix_rows():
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
            for path, expects in rows:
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
        for path in ("/api/agent/poll", "/api/agent/bundle"):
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


if __name__ == "__main__":
    unittest.main()
