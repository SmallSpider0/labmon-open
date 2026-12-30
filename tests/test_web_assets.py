"""页面构建器的依赖边界、快照发布与离线渲染契约。"""
import ast
import copy
import importlib.util
import json
import re
import sys
from pathlib import Path
from unittest import mock

from labmon import collect, i18n, state, web_assets as web
from labmon.worker import pure
from tests import fixtures
from tests.sizes import SmallTest


class WebAssetsTest(SmallTest):
    def setUp(self):
        self.storage = mock.Mock(side_effect=lambda data, now: {**data, "storage": {"at": now}})
        self.hold = mock.Mock(side_effect=lambda job: {**job, "hold": True})
        self.pages = web.WebAssets(self.hold, self.storage)

    def test_import_boundary(self):
        tree = ast.parse(Path(web.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name.split(".")[0], sys.stdlib_module_names)
            elif isinstance(node, ast.ImportFrom):
                if not node.level:
                    self.assertIn(node.module.split(".")[0], sys.stdlib_module_names)
                else:
                    self.assertEqual(node.level, 1)
                    modules = [node.module] if node.module else [a.name for a in node.names]
                    self.assertLessEqual(set(modules), {"i18n", "state", "worker.pure"})

    def test_import_has_no_build_io(self):
        spec = importlib.util.spec_from_file_location("labmon._web_test", web.__file__)
        module = importlib.util.module_from_spec(spec)
        fail = AssertionError("导入或初始化时读取了页面资源")
        with mock.patch.object(Path, "open", side_effect=fail), \
                mock.patch.object(Path, "glob", side_effect=fail), \
                mock.patch.object(state, "file_sig", side_effect=fail):
            spec.loader.exec_module(module)
            cb = mock.Mock(side_effect=fail)
            pages = module.WebAssets(cb, cb)
        cb.assert_not_called()
        self.assertIsNone(pages._ASSET_CACHE)

    def test_collect_exports(self):
        for name in (
            "asset_snapshot", "asset_sig", "static_assets", "ui_version",
            "online_shell", "render_offline", "render_login", "write_page", "render",
            "_normalize_overview_waiting",
        ):
            with self.subTest(name=name):
                method = getattr(collect, name)
                self.assertIs(method.__self__, collect._pages)
                self.assertIs(method.__func__, getattr(web.WebAssets, name))
        for name in ("pwa_manifest", "pwa_icon_png"):
            self.assertIs(getattr(collect, name), getattr(web, name))
        for name in ("_ASSET_CACHE", "_ASSET_LOCK", "_asset_clock", "_ASSET_CHECK_S"):
            self.assertFalse(hasattr(collect, name))
            self.assertTrue(hasattr(collect._pages, name))
        self.assertEqual(collect._pages.HERE, Path(web.__file__).resolve().parent)

    def test_source_inventory_and_order(self):
        root = self.pages.HERE
        expected = [root / name for name in ("overview.html", "overview.css", "page.html", "page.css")]
        for lang in i18n.SUPPORTED_LANGS:
            expected.extend(sorted((root / "locales" / lang).glob("*.json")))
        expected.extend([root / "login.html", root / "web_meta.generated.js", root / "common.js", root / "web_boot.js"])
        for directory in ("page_js", "overview_js", "web_dist"):
            expected.extend(sorted((root / directory).glob("*.js")))
        expected.extend(sorted((root / "web_dist").glob("*.css")))
        self.assertEqual(self.pages._asset_sources(), expected)

    def test_script_read_order_and_cache_lifetime(self):
        expected = ["web_meta.generated.js", "common.js", "web_boot.js"]
        for template in ("overview.html", "page.html"):
            html = (self.pages.HERE / template).read_text(encoding="utf-8")
            expected.extend(web._JS_SLOT.findall(html))
        order = list(dict.fromkeys(expected))
        with mock.patch.object(self.pages, "_read_script", wraps=self.pages._read_script) as read, \
                mock.patch.object(web, "_light_minify", side_effect=lambda text, ext: text) as minify, \
                mock.patch.object(web.gzip, "compress", return_value=b""):
            first = self.pages._build_static_assets()
            self.assertEqual(read.call_args_list, [mock.call(rel) for rel in order])
            island = (self.pages.HERE / "web_dist/v2-log.js").read_text(encoding="utf-8")
            self.assertNotIn(mock.call(island, "js"), minify.call_args_list)
            read.reset_mock()
            second = self.pages._build_static_assets()
            self.assertEqual(read.call_args_list, [mock.call(rel) for rel in order])
        self.assertEqual(first, second)

    def test_version_inputs(self):
        root = fixtures.mkdtemp(self)
        self.pages.HERE = root
        file = root / "source"
        file.write_bytes(b"a\r\n")
        version = self.pages._compute_ui_version([file])
        file.write_bytes(b"a\n")
        self.assertNotEqual(self.pages._compute_ui_version([file]), version)
        file.write_bytes(b"a\r\n")
        self.assertEqual(self.pages._compute_ui_version([file]), version)
        for name in ("PAGE_I18N_SCOPES", "LOGIN_COMMON_KEYS", "CANONICAL_KEYS"):
            with self.subTest(name=name), mock.patch.object(i18n, name, {}):
                self.assertNotEqual(self.pages._compute_ui_version([file]), version)

    def _snapshot(self):
        template = "<title>labmon</title>/*__DATA__*/null"
        bundle = web._AssetBundle(
            {}, {("page.html", "en"): "__LABMON_ASSET_PREFIX__<title>labmon</title>"}, "old",
            {"page.html": template, "overview.html": template, "login.html": template},
        )
        return web.AssetSnapshot(((1, 2, 3),), bundle, 0.0)

    def test_shell_snapshot_identity(self):
        old = self._snapshot()
        with mock.patch.object(self.pages, "asset_snapshot", side_effect=AssertionError("重复读取快照")):
            self.assertIs(self.pages.asset_sig(old), old.sig)
            rendered = self.pages.online_shell("page.html", asset_prefix="../", snapshot=old, lang="en")
        self.assertEqual(rendered, "../<title>labmon</title>")

    def test_failed_refresh_keeps_old_bundle(self):
        old = self._snapshot()
        self.pages._ASSET_CACHE = old
        with mock.patch.object(self.pages, "_source_sig", return_value=(None,)), \
                mock.patch.object(self.pages, "_build_static_assets", side_effect=FileNotFoundError) as build:
            self.assertIs(self.pages.asset_snapshot(), old)
            build.assert_called_once_with()
        self.assertIs(self.pages._ASSET_CACHE, old)
        self.assertFalse(self.pages._ASSET_LOCK.locked())

    def test_changed_during_build(self):
        old = self._snapshot()
        for current in (old, None):
            self.pages._ASSET_CACHE = current
            with mock.patch.object(self.pages, "_source_sig", side_effect=[(None,), ((4, 5, 6),)]), \
                    mock.patch.object(self.pages, "_build_static_assets", return_value=old.bundle._replace(ui_version="new")):
                if current is None:
                    with self.assertRaisesRegex(RuntimeError, "构建期间"):
                        self.pages.asset_snapshot()
                else:
                    self.assertIs(self.pages.asset_snapshot(), old)
            self.assertIs(self.pages._ASSET_CACHE, current)
            self.assertFalse(self.pages._ASSET_LOCK.locked())

    def test_cold_start_failure(self):
        self.pages.HERE = fixtures.mkdtemp(self)
        with self.assertRaises(FileNotFoundError):
            self.pages.asset_snapshot()
        self.assertIsNone(self.pages._ASSET_CACHE)
        self.assertFalse(self.pages._ASSET_LOCK.locked())

    def test_offline_normalization(self):
        status = {
            "waiting": [{"ngpu": 3}],
            "running": [{"name": "a"}],
            "external": [{"name": "b"}],
        }
        data = {
            "hosts": [{"status": status}],
            "pool": {"pools": [{"queue": {"items": [{"ngpu": 2}]}}]},
        }
        before = copy.deepcopy(data)
        out = self.pages._normalize_overview_waiting(data)
        normalized = out["hosts"][0]["status"]
        for key in ("running", "external"):
            self.assertIs(normalized[key][0]["hold"], True)
        self.assertEqual(self.hold.call_count, 2)
        queue = out["pool"]["pools"][0]["queue"]["items"]
        for row, count in ((normalized["waiting"][0], 3), (queue[0], 2)):
            self.assertEqual(row["gpu_n"], count)
            self.assertEqual(row["state"], pure.wait_state({"ngpu": count}))
        self.assertEqual(data, before)

    def test_storage_offline_only(self):
        data = {"generated": 123}
        with mock.patch.object(self.pages, "asset_snapshot", return_value=self._snapshot()):
            self.pages.render_offline("page.html", data)
            self.pages.render_login(data)
            for prefix in ("", "assets/"):
                self.pages.online_shell("page.html", asset_prefix=prefix, lang="en")
            self.storage.assert_not_called()
            out = self.pages.render_offline("overview.html", data)
        self.storage.assert_called_once_with(data, 123)
        self.assertEqual(json.loads(out.split("</title>")[1])["storage"], {"at": 123})
        self.assertEqual(data, {"generated": 123})

    def test_data_me_escape(self):
        value = '中文</script><!--&>"/*__DATA__*/null'
        with mock.patch.object(self.pages, "asset_snapshot", return_value=self._snapshot()):
            html = self.pages.render_offline("page.html", {"v": value}, title="标题<&>")
            login = self.pages.render_login({"v": value})
            with self.assertRaises(ValueError):
                self.pages.render_offline("login.html", {})
            with self.assertRaises(KeyError):
                self.pages.online_shell("login.html", asset_prefix="assets/")
        self.assertTrue(html.startswith("<title>标题&lt;&amp;&gt;</title>"))
        for source in (html, login):
            text = source.split("</title>")[1]
            self.assertEqual(json.loads(text), {"v": value})
            self.assertNotIn("<", text)
            self.assertIn(r"\u003c/script>", text)
        slot = "/*__DATA__*/null"
        self.assertEqual(web._inline_data(slot * 2, {"x": "<"}), r'{"x": "\u003c"}' + slot)

    def test_write_page_atomic(self):
        root = fixtures.mkdtemp(self)
        target = root / "index.html"
        data = {"title": "测试"}
        with mock.patch.object(self.pages, "asset_snapshot", return_value=self._snapshot()), \
                mock.patch.object(web, "write_atomic", wraps=state.write_atomic) as write:
            result = self.pages.render(data, root)
            expected = self.pages.render_offline("page.html", data, "测试")
        self.assertEqual(result, target)
        write.assert_called_once_with(target, expected)
        self.assertEqual(target.read_bytes(), expected.encode("utf-8"))

    def test_overview_shell_and_offline_data(self):
        pages = collect._pages
        snapshot = pages.asset_snapshot()
        self.assertEqual(list(web._SHARED_JS), ["web_meta.generated.js", "common.js", "web_boot.js"])
        data = {"text": "</script><!--", "generated": 123}
        for lang in i18n.SUPPORTED_LANGS:
            with mock.patch.object(pages, "_normalize_overview_waiting", side_effect=AssertionError), \
                    mock.patch.object(web, "_inline_data", side_effect=AssertionError):
                html = pages.online_shell("overview.html", asset_prefix="assets/", lang=lang)
                self.assertEqual(html, pages.online_shell("overview.html", asset_prefix="assets/", lang=lang, snapshot=snapshot))
            head, body = html.split("</head>")
            self.assertIn(f'<meta name="labmon-ui-version" content="{snapshot.bundle.ui_version}">', head)
            self.assertNotRegex(html, r'labmon-(?:offline-)?data|let (?:ME|D)\b|/\*__(?:DATA|ME)__')
            init, = re.findall(r"<script>(.*?)</script>", body, re.S)
            keys = ["I18N_ASSETS", "LAZY_MODULES", "BOOT_SCRIPTS", "BOOT_LANG"]
            lines = init.strip().splitlines()
            self.assertEqual(len(lines), len(keys))
            for key, line in zip(keys, lines):
                self.assertTrue(line.startswith(f"window.__LABMON_{key}__ = ") and line.endswith(";"))
            self.assertEqual(lines[-1], f'window.__LABMON_BOOT_LANG__ = "{lang}";')
            lazy = json.loads(lines[1].split(" = ")[1][:-1])
            self.assertEqual(list(lazy.keys())[-len(web._V2_OVERVIEW_ISLANDS):], list(web._V2_OVERVIEW_ISLANDS))
            self.assertNotIn("v2-project", lazy)
            island = lazy["v2-log"]
            runtime = lazy["v2-runtime"]
            self.assertRegex(runtime, r"^assets/v2-runtime\.[0-9a-f]{12}\.js$")
            self.assertRegex(island, r"^assets/v2-log\.[0-9a-f]{12}\.js$")
            self.assertIn(runtime.removeprefix("assets/"), pages.static_assets())
            self.assertIn(island.removeprefix("assets/"), pages.static_assets())
            boots = json.loads(lines[2].split(" = ")[1][:-1])
            self.assertEqual(boots, re.findall(r'<link rel="preload" as="script" href="([^"]+)">', head))
            self.assertEqual([x.split(".")[0] for x in boots], ["assets/common", "assets/ov-core", "assets/ov-home", "assets/ov-app"])
        with mock.patch.object(pages, "_attach_offline_storage", side_effect=lambda d, now: d):
            offline = pages.render_offline("overview.html", data)
        for mod in web._V2_ISLAND_MODULES:
            self.assertNotIn(f"assets/{mod}.", offline)
            self.assertNotIn((pages.HERE / f"web_dist/{mod}.js").read_text(encoding="utf-8"), offline)
            self.assertNotIn(mod, pages.render_login({}))
        for mod in web._V2_OVERVIEW_ISLANDS:
            if mod != "v2-runtime":
                self.assertNotIn(mod, pages.online_shell("page.html", asset_prefix="assets/"))
        raw, = re.findall(r'<script id="labmon-offline-data" type="application/json">(.*?)</script>', offline, re.S)
        self.assertEqual(json.loads(raw), data)
        self.assertNotIn("<", raw)
        self.assertLess(offline.index(raw), offline.index("<script>"))
        script, = re.findall(r"<script>(.*?)</script>", offline, re.S)
        self.assertTrue(script.strip().startswith('let ME = null;\nlet D = JSON.parse(document.getElementById("labmon-offline-data").textContent);'))
        self.assertNotIn(raw, script)
        self.assertNotIn("/*__ME__*/null", script)
        self.assertNotIn('src="assets/', offline)

    def test_project_shell_and_offline_data(self):
        pages = collect._pages
        data = {"id": "synthetic-project", "title": "测试标题", "jobs": [{"id": "</script>"}]}
        for lang in i18n.SUPPORTED_LANGS:
            with mock.patch.object(web, "_inline_data", side_effect=AssertionError):
                html = pages.online_shell("page.html", asset_prefix="../../assets/", lang=lang)
            self.assertIn("<title>labmon</title>", html)
            self.assertNotRegex(html, r'labmon-(?:offline-)?data|let (?:ME|D)\b|/\*__(?:DATA|ME)__')
            self.assertIn('window.__LABMON_BOOT_MODE__ = "project";', html)
            pg_lazy = json.loads(re.search(r"window\.__LABMON_LAZY_MODULES__ = (.*);", html)[1])
            self.assertEqual(list(pg_lazy.keys()), list(web._V2_PAGE_ISLANDS))
            self.assertIn(f'window.__LABMON_BOOT_LANG__ = "{lang}";', html)
            names = re.findall(r'<script src="../../assets/([^.]+)\.[a-f0-9]{12}\.js" defer>', html)
            self.assertEqual(names, [f"i18n-page-{lang}", "web-meta", "web-boot"])
            urls = json.loads(re.search(r'__LABMON_BOOT_SCRIPTS__ = (.*);', html)[1])
            self.assertEqual(urls, re.findall(r'<link rel="preload" as="script" href="([^"]+)">', html))
            self.assertEqual([url.split("/")[-1].split(".")[0] for url in urls],
                             ["common", "pg-core", "pg-charts", "pg-kpi", "pg-timeline_model", "pg-timeline_view",
                              "pg-groups", "pg-resources", "pg-jobs", "pg-render", "pg-app"])
        offline = pages.render_offline("page.html", data, title=data["title"])
        raw, = re.findall(r'<script id="labmon-offline-data" type="application/json">(.*?)</script>', offline, re.S)
        self.assertEqual(json.loads(raw), data)
        self.assertNotIn("<", raw)
        self.assertIn("<title>测试标题</title>", offline)
        script, = re.findall(r"<script>(.*?)</script>", offline, re.S)
        self.assertTrue(script.strip().startswith('let ME = null;\nlet D = JSON.parse(document.getElementById("labmon-offline-data").textContent);'))
        self.assertNotIn(raw, script)
        self.assertNotIn("window.__LABMON_BOOT_SCRIPTS__ =", offline)
        self.assertNotIn("<script src=", offline)
        self.assertIn(pages._i18n_script("page"), offline)

    def test_preview_build(self):
        from tests.pages import preview
        root = fixtures.isolated(self, primary=True)
        out = root / "preview"
        ids = preview.build(out, who=preview.accounts("admin"))
        self.assertTrue(ids)
        shell = (out / "index.html").read_text(encoding="utf-8")
        project = (out / "p" / ids[0] / "index.html").read_text(encoding="utf-8")
        for source in (shell, project):
            self.assertNotIn("/*__DATA__*/null", source)
            self.assertNotIn("/*__ME__*/null", source)
        self.assertEqual(project, collect.online_shell("page.html", asset_prefix="../../assets/"))
        self.assertNotIn("boss", project)
        self.assertEqual(json.loads((out / "me.json").read_text(encoding="utf-8"))["name"], "boss")
        self.assertEqual(shell, collect.online_shell("overview.html", asset_prefix="assets/"))
        self.assertNotIn("boss", shell)
        self.assertIn('src="assets/web-boot.', shell)
        for name, (raw, _, _) in collect.static_assets().items():
            self.assertEqual((out / "assets" / name).read_bytes(), raw)
        login = (out / "login.html").read_text(encoding="utf-8")
        self.assertNotIn("/*__LOGIN_COMMON__*/", login)
        self.assertIn("<script>", login)
        self.assertEqual((out / "manifest.webmanifest").read_bytes(), web.pwa_manifest())
        self.assertEqual((out / "apple-touch-icon.png").read_bytes(), web.pwa_icon_png())
