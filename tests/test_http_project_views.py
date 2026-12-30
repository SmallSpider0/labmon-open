"""项目视图的权限、资源条件请求和入口依赖。"""
import json
from collections import OrderedDict
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from labmon import serve
from tests.sizes import SmallTest


class HttpProjectViewsTest(SmallTest):
    def setUp(self):
        self.who = serve.U.Ident("reader", "user", frozenset({"read"}), "token", "demo", lang="en")
        self.proj = SimpleNamespace(id="p", out=Path("/synthetic/p"), snapshot=mock.Mock(return_value={"id": "p"}))
        self.req = object.__new__(serve.Handler)
        self.req._matched_route = None
        self.req._route = mock.Mock(return_value=("p", self.proj, "jobs.json"))
        self.req._json = mock.Mock()
        self.req._send = mock.Mock()
        self.req._send_packed = mock.Mock()

    def test_preview_project_delegates(self):
        job = {"id": "a", "status": "running"}
        view = dict(revisions={"jobs": "j1", "resources": "r1"}, jobs=[{"status": "done"}, job],
                    hosts=[{"id": "h", "label": "主机", "cpu": 50}])
        query = serve._project_jobs_query({"status": ["running"], "limit": ["1"]})
        self.assertEqual(query, dict(offset=0, limit=1, status="running"))
        with self.assertRaises(ValueError):
            serve._project_jobs_query({"status": ["invalid"]})
        self.assertEqual(serve._project_jobs(view, query),
                         dict(jobs_rev="j1", total=1, offset=0, limit=1, has_more=False,
                              items=[job], focus_index=None, rev_mismatch=False))
        self.assertEqual(serve._project_resources(view),
                         dict(resources_rev="r1", hosts=[{"id": "h", "label": "主机"}],
                              history=[], history_step=None, util_hourly={}, cpu_hourly={}))

    def test_preview_project_api(self):
        from tests.pages.preview import Handler

        req = object.__new__(Handler)
        req.directory = self.enterContext(TemporaryDirectory())
        snapshot = Path(req.directory, "p", "p", "snapshot.json")
        snapshot.parent.mkdir(parents=True)
        view = dict(id="p", content_rev="v1", revisions={"jobs": "j1", "resources": "r1"},
                    jobs=[{"id": "a"}], hosts=[{"id": "h"}])
        snapshot.write_text(json.dumps(view), encoding="utf-8")
        req.end_headers = mock.Mock()
        for name, key, expected in (("jobs", "items", view["jobs"]), ("resources", "hosts", view["hosts"])):
            with self.subTest(name=name):
                path = f"/p/p/{name}.json"
                headers = {}
                req.send_header = headers.__setitem__
                req.send_response = mock.Mock()
                req.headers = {}
                req.wfile = BytesIO()
                self.assertTrue(req._serve_project_api(path, ""))
                req.send_response.assert_called_once_with(200)
                payload = json.loads(req.wfile.getvalue())
                self.assertEqual(payload[key], expected)
                self.assertEqual(payload[f"{name}_rev"], view["revisions"][name])
                tag = headers["ETag"]
                self.assertTrue(tag)
                req.headers = {"If-None-Match": tag}
                req.wfile = BytesIO()
                self.assertTrue(req._serve_project_api(path, ""))
                req.send_response.assert_called_with(304)
                self.assertEqual(req.wfile.getvalue(), b"")

    def test_jobs_validation_before_snapshot_and_missing_data(self):
        req = self.req
        with mock.patch.object(serve, "_proj_snap_entry", return_value=(self.who, None)) as entry:
            path = "/p/p/jobs.json"
            for query in ("limit=201", "focus_id=x", "status=invalid", "q=a&q=b"):
                req.path = path + "?" + query
                req._get_project_page(self.who, path)
                self.assertEqual(req._json.call_args.args[0], 400)
            entry.assert_not_called()
            req.path = path
            req._get_project_page(self.who, path)
            entry.assert_called_once_with(self.proj, self.who, kind="jobs.json", query={"offset": 0, "limit": 12})
            req._send.assert_called_once_with(503, "{}", "application/json")

    def test_denial_precedes_snapshot_lookup(self):
        denied = serve.U.Denied(403, "无权读取")
        with (mock.patch.object(serve.U, "perm_sig", return_value=()),
              mock.patch.object(serve.U, "need_project_read", side_effect=denied),
              mock.patch.object(serve, "file_sig") as sig,
              self.assertRaises(serve.U.Denied) as caught):
            serve._proj_snap_entry(self.proj, self.who)
        self.assertIs(caught.exception, denied)
        sig.assert_not_called()
        self.proj.snapshot.assert_not_called()

    def test_resource_etag_projection_and_language(self):
        view = dict(title="演示", content_rev="v1", revisions={"resources": "r1"})
        with (mock.patch.object(serve, "_PROJ_VIEW_CACHE", OrderedDict()),
              mock.patch.object(serve, "_PROJ_SNAP_CACHE", OrderedDict()),
              mock.patch.object(serve, "_perm_sig", return_value=()),
              mock.patch.object(serve.U, "perm_sig", return_value=()),
              mock.patch.object(serve.U, "owner_of", return_value="reader"),
              mock.patch.object(serve.U, "project_permissions", return_value={}),
              mock.patch.object(serve.U, "need_project_read"),
              mock.patch.object(serve.AN, "cache_sig", return_value=()),
              mock.patch.object(serve.CLP, "viewer_pools_sig", return_value=()),
              mock.patch.object(serve.ES, "rows", return_value=[]),
              mock.patch.object(serve, "file_sig", return_value=(1,)) as sig,
              mock.patch.object(serve, "_project_projection", return_value=view) as project):
            def fetch():
                fresh, packed = serve._proj_snap_entry(self.proj, self.who, kind="resources.json")
                self.assertIs(fresh, self.who)
                self.assertNotIn("title", json.loads(serve._packed_raw(packed)))
                return packed[2]

            tag = fetch()
            self.assertTrue(tag.startswith('W/"'))
            self.assertEqual(fetch(), tag)
            project.assert_called_once_with({"id": "p", "escalations": []}, self.who, "p")
            sig.return_value = (2,)
            view["content_rev"] = "v2"
            self.assertEqual(fetch(), tag)
            self.who.lang = "zh-CN"
            self.assertNotEqual(fetch(), tag)
            self.assertEqual(project.call_count, 3)

    def test_events_dynamic_hosts_and_reader(self):
        req = self.req
        req.path = "/p/p/events.json?days=45"
        with (mock.patch.object(serve, "state_dir", return_value=self.proj.out.parent),
              mock.patch.object(serve, "file_sig", return_value=(1,)),
              mock.patch.object(serve, "_EVENTS_RESP_CACHE", OrderedDict()),
              mock.patch.object(serve, "_perm_sig", return_value=()),
              mock.patch.object(serve.U, "perm_sig", return_value=()),
              mock.patch.object(serve.U, "need_project_read"),
              mock.patch.object(serve.U, "owner_of", return_value="reader"),
              mock.patch.object(serve.U, "project_permissions", return_value={}),
              mock.patch.object(serve, "_vis_cache_parts", return_value=((), ())),
              mock.patch.object(serve, "_proj_event_hosts", return_value=["h"]) as hosts,
              mock.patch.object(serve, "project_events_sig", return_value=(1,)) as sig,
              mock.patch.object(serve, "proj_events", return_value={"events": []}) as read):
            req._get_project_events(self.who, self.proj)
            hosts.assert_called_with({"id": "p"}, "reader", admin=False)
            sig.assert_called_with("p", ["h"], include_usage=True)
            read.assert_called_once_with(self.proj, days=30, who=self.who)
            req._send_packed.assert_called_once()
