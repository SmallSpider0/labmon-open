"""按需查询的依赖方向、分页、错误顺序与记录缓存。"""
import ast
import sys
from collections import OrderedDict
from pathlib import Path
from unittest import mock

from labmon import http_contract, http_project_views, http_views, serve
from tests.sizes import SmallTest


class HttpViewsTest(SmallTest):
    def setUp(self):
        self.who = serve.U.Ident("reader", "user", frozenset({"read"}), "token", "demo")
        self.req = object.__new__(serve.Handler)
        self.req._matched_route = None
        self.req._json = mock.Mock()
        self.req._send = mock.Mock()
        self.req._send_packed = mock.Mock()
        self.enterContext(mock.patch.object(serve, "state_dir", return_value=Path("/synthetic")))

    def test_import_boundary_including_delayed_imports(self):
        for module in (http_contract, http_views, http_project_views):
            tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertIn(alias.name.split(".")[0], sys.stdlib_module_names)
                elif isinstance(node, ast.ImportFrom):
                    if node.level:
                        self.assertEqual((module, node.level, node.module), (http_project_views, 1, "http_views"))
                    else:
                        self.assertIn(node.module.split(".")[0], sys.stdlib_module_names)

    def test_queue_page_modes(self):
        page = http_views.queue_page
        self.assertEqual(page({}, 12, 200, strict=True), (0, 12))
        self.assertEqual(page({"limit": ["201"]}, 12, 200), (0, 200))
        self.assertEqual(page({"offset": ["-1"], "limit": ["0"]}, 50, 200, clamp=True), (0, 1))
        self.assertEqual(page({"limit": [" "]}, 50, 200), (0, 50))
        for value in ("201", " 1", "+1", "", "0", "１"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                page({"limit": [value]}, 12, 200, strict=True)
        for options in ({}, {"clamp": True}, {"strict": True}):
            with self.assertRaises(ValueError):
                page({"limit": ["1", "2"]}, 50, 200, **options)
        with self.assertRaises(ValueError):
            page({"offset": ["-1"]}, 50, 200)

    def test_invalid_range_and_missing_snapshot_order(self):
        req = self.req
        with mock.patch.object(serve, "file_sig", return_value=None) as sig:
            req.path = "/api/host/h/series.json?range=x"
            req._get_host_series(self.who, req.path.split("?")[0])
            req._send.assert_called_once_with(503, "{}", "application/json")
            req.path = "/api/pool/p/series.json?range=x"
            req._get_pool_series(self.who, req.path.split("?")[0])
            self.assertEqual(req._json.call_args.args[0], 400)
            req.path = "/api/pool/p/queue.json?offset=-1"
            req._get_pool_queue(self.who, req.path.split("?")[0])
            self.assertEqual([c.args[0] for c in req._json.call_args_list], [400, 400])
            sig.assert_called_once()

    def test_hidden_and_disappearing_snapshot(self):
        def load(cache, limit, who, parts, build, **kwargs):
            return (build(who) if parts(who) else None), who

        req = self.req
        req.path = "/api/host/h/series.json"
        with (mock.patch.object(serve, "file_sig", side_effect=[(1,), (1,), (1,), None]),
              mock.patch.object(serve, "_ver_cache_load", side_effect=load),
              mock.patch.object(serve, "_vis_cache_parts", return_value=((), ())),
              mock.patch.object(serve, "snapshot", return_value={}),
              mock.patch.object(serve.U, "view_host_series", return_value=None) as view):
            req._get_host_series(self.who, req.path)
            req._get_host_series(self.who, req.path)
            view.assert_called_once_with(self.who, {}, "h", range_key=None)
            self.assertEqual(req._json.call_args.args[0], 404)
            req._send.assert_called_once_with(503, "{}", "application/json")

    def test_records_dynamic_reader_and_cache_dimensions(self):
        req = self.req
        self.assertIs(serve._view_deps().records.parse, http_contract.parse_records_query)
        cache = OrderedDict()
        with (mock.patch.object(serve, "_RECORDS_CACHE", cache),
              mock.patch.object(serve, "_perm_sig", return_value=()),
              mock.patch.object(serve.U, "perm_sig", return_value=()),
              mock.patch.object(serve, "_vis_cache_parts", return_value=(("reader",), (1,))),
              mock.patch.object(serve, "records_sig", return_value=(1,)),
              mock.patch.object(serve.U, "record_filter"), mock.patch.object(serve.U, "event_view"),
              mock.patch.object(serve, "records", return_value=[]) as read):
            for lang, project in (("en", "a"), ("en", "a"), ("zh-CN", "a"), ("zh-CN", "b")):
                self.who.lang = lang
                req.path = f"/records.json?project={project}&view=all&limit=2"
                req._get_records_json(self.who, "/records.json")
            self.assertEqual(read.call_count, 3)
            self.assertEqual(read.call_args.kwargs["limit"], 3)
            self.assertEqual({(k[3], k[-3]) for k in cache}, {("a", "en"), ("a", "zh-CN"), ("b", "zh-CN")})
            self.assertEqual(req._send_packed.call_count, 4)
