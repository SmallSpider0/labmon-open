"""页面源文件、交付字节与后端 JSON 在两页共用的边界。"""
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tomllib
import zipfile
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from http.client import parse_headers
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import mock

from labmon import web_assets
from labmon import caps, collect as C, config as CF, deploy, dist, fleetview, overview, pool as PL, records, serve, state, users
from tests import fixtures
from tests.sizes import LargeTest, MediumTest, SmallTest, scale_timeout


def _inline(tpl):
    return C.render_login({}) if tpl == "login.html" else C.render_offline(tpl, {})


def _scan_svg_non_scaling(html):
    """#1162：扫描 preserveAspectRatio='none' SVG 禁用图元与可见描边（含属性/style 末条覆盖/祖先继承）。"""
    def _style_prop(style, prop):
        target, found = prop.lower(), None
        for part in (style or "").split(";"):
            if ":" not in part:
                continue
            k, v = part.split(":", 1)
            if k.strip().lower() == target:
                found = re.sub(r"\s*!important\s*$", "", v, flags=re.I).strip().lower()
        return found

    class _Parser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.svg_stack, self.stroke_stack, self.issues = [], [], []

        def handle_starttag(self, tag, attrs):
            t = tag.lower()
            am = {k.lower(): (v or "") for k, v in attrs}
            sty = am.get("style", "")
            own_st = _style_prop(sty, "stroke")
            if own_st is None and "stroke" in am:
                own_st = am["stroke"].strip().lower()
            if t == "svg":
                self.svg_stack.append(am.get("preserveaspectratio", "").strip().lower() == "none")
                self.stroke_stack.append([own_st or ""])
                return
            if not self.svg_stack:
                return
            st_cur = own_st if own_st is not None else self.stroke_stack[-1][-1]
            self.stroke_stack[-1].append(st_cur)
            if not self.svg_stack[-1]:
                return
            if t in ("text", "tspan", "circle", "ellipse"):
                self.issues.append(f"含禁用元素 <{t}>")
            elif t in ("path", "polyline", "line", "rect", "polygon") and st_cur and st_cur not in ("none", "transparent"):
                ve = _style_prop(sty, "vector-effect") or am.get("vector-effect", "").strip().lower()
                if ve != "non-scaling-stroke":
                    self.issues.append(f"<{t}> 带描边但缺 non-scaling-stroke")

        def handle_endtag(self, tag):
            t = tag.lower()
            if t == "svg" and self.svg_stack:
                self.svg_stack.pop()
                self.stroke_stack.pop()
            elif self.stroke_stack and len(self.stroke_stack[-1]) > 1:
                self.stroke_stack[-1].pop()

    p = _Parser()
    p.feed(html)
    return p.issues


class PageAssetsTest(SmallTest):
    def test_http_and_single_file_bytes(self):
        assets = C.static_assets()
        names = {n.split(".")[0]: n for n in assets}
        for name, (raw, packed, _) in assets.items():
            self.assertEqual(gzip.decompress(packed), raw)
            self.assertRegex(name, rf"^[\w-]+\.{hashlib.sha256(raw).hexdigest()[:12]}\.(js|css)$")
        island = (C.HERE / "web_dist/v2-log.js").read_bytes()
        self.assertEqual(assets[names["v2-log"]][0], island)
        self.assertTrue(names["v2-log"].endswith(".js"))
        expected = set()
        for stem, prefix, short in (("overview", "assets/", "ov"), ("page", "../../assets/", "pg")):
            tpl = stem + ".html"
            data = {"text": "/*__JS:page.js__*//*__CSS__*/</script>"}
            inline = C.render_offline(tpl, data)
            self.assertNotIn(island, inline.encode())
            self.assertNotIn(names["v2-log"], inline)
            self.assertIn(r"/*__JS:page.js__*//*__CSS__*/\u003c/script>", inline)
            self.assertNotIn("<script src=", inline)
            self.assertNotIn("window.__LABMON_I18N_ASSETS__ =", inline)
            self.assertNotIn("window.__LABMON_LAZY_MODULES__ =", inline)
            self.assertNotIn('rel="stylesheet"', inline)
            rels = web_assets._JS_SLOT.findall((C.HERE / tpl).read_text(encoding="utf-8"))
            self.assertEqual(rels[:2], ["web_meta.generated.js", "common.js"])
            modules = [web_assets._SHARED_JS.get(r, f"{short}-{Path(r).stem}") for r in rels]
            self.assertLess(inline.index("const LABMON_WEB_META ="), inline.index("const FEATURE_META ="))
            lazy_mods = [*web_assets._LAZY_OVERVIEW_MODULES, *web_assets._V2_OVERVIEW_ISLANDS] if stem == "overview" else list(web_assets._V2_PAGE_ISLANDS)
            sync_mods = ["web-meta", "web-boot"]
            lazy_urls = {m: prefix + names[m] for m in lazy_mods}
            for rel in [*rels, stem + ".css"]:
                self.assertTrue(deploy.is_page("labmon/" + rel))
            for rel in rels:
                self.assertIn((C.HERE / rel).read_text(encoding="utf-8"), inline)
            self.assertIn("<style>" + C._pages._page_css(tpl) + "</style>", inline)
            self.assertIn(C._pages._i18n_script(stem), inline)
            urls = {lang: prefix + names[f"i18n-{stem}-{lang}"] for lang in ("zh-CN", "en")}
            for lang, url in urls.items():
                http = C.online_shell(tpl, asset_prefix=prefix, lang=lang)
                self.assertNotIn("<style>", http)
                self.assertIn(f'href="{prefix}{names[stem]}"', http)
                self.assertIn(f'window.__LABMON_I18N_ASSETS__ = {json.dumps(urls)};', http)
                if stem == "overview":
                    self.assertIn(f'window.__LABMON_LAZY_MODULES__ = {json.dumps(lazy_urls)};', http)
                    self.assertNotIn("__LABMON_BOOT_MODE__", http)
                else:
                    self.assertIn(f'window.__LABMON_LAZY_MODULES__ = {json.dumps(lazy_urls)};', http)
                    self.assertIn('window.__LABMON_BOOT_MODE__ = "project";', http)
                boot = [prefix + names[m] for m in modules if m not in sync_mods and m not in lazy_mods]
                self.assertIn(f'window.__LABMON_BOOT_SCRIPTS__ = {json.dumps(boot)};', http)
                self.assertEqual(re.findall(r'<link rel="preload" as="script" href="([^"]+)">', http), boot)
                expected.update(u.removeprefix(prefix) for u in boot)
                scripts = re.findall(r'<script src="([^"]+)" defer></script>', http)
                self.assertEqual(scripts, [url, *(prefix + names[m] for m in sync_mods)])
                for lm in lazy_mods:
                    self.assertNotIn(prefix + names[lm], scripts)
                expected.update([names[stem], *(s.removeprefix(prefix) for s in scripts), *(u.removeprefix(prefix) for u in lazy_urls.values())])
        self.assertEqual(expected, set(assets))

    def test_light_minify(self):
        literal = r'''` // 保留
  ${{k: `嵌套 ${/[}/]/.test('/') /* 删除 */}`}.k}
  /* 保留 */ `'''
        js = r'''  const a = "a\\"; // 删除
        if (a) /[/*'"]+\/\//.test(a); /* 删除 */
        const n = a / 2 / 4; const r = a / /[/]/.test(a);
        const d = {} / 2 /* 删除 */ / 3;
        if (a) {} /[//]/.test(a);
        function f(){ return/* 删除
        */123 }
        let/**/b = 1

        ++b
        ''' + literal
        result = web_assets._light_minify(js, "js")
        self.assertNotIn("删除", result)
        self.assertIn(literal.replace("/* 删除 */", ""), result)
        self.assertIn(r"""/[/*'"]+\/\//.test(a);""", result)
        self.assertIn("a / 2 / 4; const r = a / /[/]/.test(a);", result)
        self.assertIn("const d = {} / 2  / 3;", result)
        self.assertIn("if (a) {} /[//]/.test(a);", result)
        self.assertIn("return\n123", result)
        self.assertIn("let b = 1\n++b", result)
        css = '  /* 删除 */\n  a { content: "/* 保留 */";  \n\n    color: red; }  '
        self.assertEqual(web_assets._light_minify(css, "css"), 'a { content: "/* 保留 */";\ncolor: red; }')

    def test_i18n_split_budgets_and_domain_isolation(self):
        """#1710：独立词典与按页拆域体积预算、域隔离及离线单文件自包含。"""
        from labmon import i18n

        assets = C.static_assets()
        by_stem = {k.split(".", 1)[0]: assets[k] for k in assets}
        common_raw, common_gz, _ = by_stem["common"]
        self.assertLess(len(common_gz), 200_000, f"common.js gzip 过大：{len(common_gz)} B")
        self.assertIn(b"LABMON_WEB_META.feature_meta", common_raw)

        def _extract_dict(raw_bytes: bytes) -> dict:
            txt = raw_bytes.decode("utf-8")
            marker = "})("
            return json.loads(txt[txt.index(marker) + len(marker) : txt.rindex(");")])

        for lang in i18n.SUPPORTED_LANGS:
            ov_raw, ov_gz, _ = by_stem[f"i18n-overview-{lang}"]
            pg_raw, pg_gz, _ = by_stem[f"i18n-page-{lang}"]
            self.assertLess(len(pg_gz), len(ov_gz))
            ov_dict, pg_dict = _extract_dict(ov_raw), _extract_dict(pg_raw)
            self.assertEqual(set(ov_dict), {lang})
            self.assertEqual(set(pg_dict), {lang})
            self.assertEqual(set(ov_dict[lang]), set(i18n.FRONTEND_NAMESPACES))
            self.assertEqual(set(pg_dict[lang]), {"common", "member"})
            for excluded in ("auth", "admin", "colab", "disk", "onboard", "help"):
                self.assertNotIn(excluded, pg_dict[lang])
            full_common = i18n.frontend_bundle()[lang]["common"]
            self.assertLessEqual(set(i18n.LOGIN_COMMON_KEYS), set(full_common))
            lg_bundle = i18n.frontend_bundle(scope="login")[lang]
            self.assertEqual(set(lg_bundle), {"auth", "common"})
            self.assertEqual(set(lg_bundle["common"]), set(i18n.LOGIN_COMMON_KEYS))
        with self.assertRaises(ValueError):
            i18n.frontend_bundle(scope="unknown")

        login_html = C.render_login({"empty": False, "entry": "lan", "entry_name": "内网入口", "next": "", "pw_min": 8, "lock_min": 15, "fails": 5})
        login_gz = gzip.compress(login_html.encode("utf-8"), compresslevel=6)
        self.assertLess(len(login_gz), 150_000, f"login.html gzip 过大：{len(login_gz)} B")
        self.assertNotIn("LABMON_WEB_META", login_html)
        self.assertNotIn("function morphHtml", login_html)
        self.assertNotIn('"admin":{', login_html)
        self.assertNotIn('"colab":{', login_html)
        self.assertIn("registerI18n", login_html)

        pg_inline = C.render_offline("page.html", {})
        self.assertIn(C._pages._i18n_script("page"), pg_inline)
        self.assertIn((C.HERE / "common.js").read_text(encoding="utf-8"), pg_inline)
        self.assertNotIn('"admin":{', pg_inline)
        self.assertNotIn('"colab":{', pg_inline)
        self.assertNotIn('"help":{', pg_inline)

    def test_package_data_and_wheel(self):
        """用工作树包目录的 tar 替代 Git 读取，走真实 wheel 编码，不创建提交。"""
        manifest = (C.HERE.parent / "pyproject.toml").read_text(encoding="utf-8")
        patterns = tomllib.loads(manifest)["tool"]["setuptools"]["package-data"]["labmon"]
        packaged = {p for pattern in patterns for p in C.HERE.glob(pattern)}
        required = {*C._pages._asset_sources(), C.HERE / "types/api.d.ts", C.HERE / "types/api.generated.d.ts", C.HERE / "types/pages.d.ts"}
        required.add(C.HERE / "web_dist/manifest.json")
        self.assertLessEqual(required, packaged)
        self.assertNotIn(C.HERE / "types/api.d.ts", C._pages._asset_sources())
        self.assertNotIn(C.HERE / "types/api.generated.d.ts", C._pages._asset_sources())
        required.add(C.HERE / "http_contract.py")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for p in packaged | required:
                tar.add(p, arcname=p.relative_to(C.HERE))

        def git(command, *args, **kwargs):
            return {"merge-base": "", "rev-parse": ".", "archive": buf.getvalue(), "show": manifest, "ls-tree": ""}[command]

        with mock.patch.object(dist, "_CACHE", {}), mock.patch.object(dist, "_git", git):
            _, data, _ = dist.wheel("a" * 40)
        expected = C.asset_snapshot().bundle
        with TemporaryDirectory() as tmp, zipfile.ZipFile(io.BytesIO(data)) as z:
            for src in required:
                member = "labmon/" + src.relative_to(C.HERE).as_posix()
                self.assertEqual(z.read(member), src.read_bytes())
                z.extract(member, tmp)
            with mock.patch.object(C._pages, "HERE", (Path(tmp) / "labmon").resolve()):
                bundle = C._pages._build_static_assets()
                self.assertEqual(set(bundle.assets), set(expected.assets))
                self.assertEqual(bundle.shells, expected.shells)

    def test_pwa_manifest_icon_and_head_tags(self):
        """#1111 PWA 清单、PNG 图标、OPEN 路由与两页模板头标签。"""
        manifest = json.loads(C.pwa_manifest().decode("utf-8"))
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["start_url"], "./")
        self.assertEqual(manifest["icons"][0]["src"], "apple-touch-icon.png")
        png = C.pwa_icon_png()
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        for tpl in ("overview.html", "login.html"):
            html = _inline(tpl)
            for kw in ('apple-mobile-web-app-capable', 'apple-mobile-web-app-status-bar-style',
                       'apple-mobile-web-app-title', 'prefers-color-scheme: light',
                       'prefers-color-scheme: dark', 'href="manifest.webmanifest"', 'href="apple-touch-icon.png"'):
                self.assertIn(kw, html, f"{tpl} 缺少 {kw}")
        for path, ctype in (("/manifest.webmanifest", "application/manifest+json"), ("/apple-touch-icon.png", "image/png")):
            req = object.__new__(serve.Handler)
            board = SimpleNamespace(shutdown_ev=Event(), min_client_commit=None, ephemeral_urls=[], secure=False)
            req.server = SimpleNamespace(entry="public", dport=80, hosts={("localhost", 80)}, board=board)
            req.command, req.path, req.request_version = "GET", path, "HTTP/1.1"
            req.headers = {"Host": "localhost"}
            req.requestline = f"GET {path} HTTP/1.1"
            req.wfile = io.BytesIO()
            req.do_GET()
            req.wfile.seek(0)
            self.assertEqual(int(req.wfile.readline().split()[1]), 200, path)
            hdrs = parse_headers(req.wfile)
            self.assertIn(ctype, hdrs["Content-Type"])
            self.assertGreater(len(req.wfile.read()), 64)

    def test_tl_stuck_single_line_css_contract(self):
        """#1160 总览时间线受阻提示条 .tl-stuck / .tl-stuck-txt 保持单行省略不撑爆高度。"""
        css = (C.HERE / "overview.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.tl-stuck\s*\{[^}]*overflow:\s*hidden")
        self.assertRegex(css, r"\.tl-stuck-txt\s*\{[^}]*min-width:\s*0[^}]*overflow:\s*hidden[^}]*text-overflow:\s*ellipsis[^}]*white-space:\s*nowrap")

    def test_svg_non_scaling_invariants(self):
        """#1162：静态 HTML 与模板中 preserveAspectRatio='none' 的 SVG 禁含文字/圆点，描边须带 non-scaling-stroke。"""
        for bad in (
            '<svg preserveAspectRatio="none"><text>x</text></svg>',
            '<svg preserveAspectRatio="none"><circle cx="1" cy="1" r="1"/></svg>',
            '<svg preserveAspectRatio="none"><ellipse cx="1" cy="1" rx="1" ry="2"/></svg>',
            '<svg preserveAspectRatio="none"><path d="M0 0L1 1" stroke="#333"/></svg>',
            '<svg preserveAspectRatio="none"><rect width="10" height="10" stroke="#333"/></svg>',
            '<svg preserveAspectRatio="none"><polygon points="0,0 5,5 0,5" stroke="red"/></svg>',
            '<svg preserveAspectRatio="none"><path d="M0 0L1 1" style="fill:none; stroke: #333; stroke-width:2"/></svg>',
            '<svg preserveAspectRatio="none"><g stroke="#111"><path d="M0 0L1 1"/></g></svg>',
            '<svg preserveAspectRatio="none"><g style="stroke:none;stroke:red"><rect width="10" height="10"/></g></svg>',
            '<svg preserveAspectRatio="none" stroke="#111"><rect width="10" height="10"/></svg>',
        ):
            self.assertTrue(_scan_svg_non_scaling(bad), f"门禁漏报违例：{bad}")
        for good in (
            '<svg preserveAspectRatio="none"><polyline points="0,0 1,1" stroke="red" vector-effect="non-scaling-stroke"/></svg>',
            '<svg preserveAspectRatio="none"><g stroke="#111"><rect stroke="none"/><path d="M0 0L1 1" style="vector-effect: non-scaling-stroke"/></g></svg>',
            '<svg preserveAspectRatio="none"><g style="stroke:red;stroke:none"><rect width="10" height="10"/></g></svg>',
            '<svg preserveAspectRatio="none"><path d="M0 0L1 1" style="stroke-width: 2" fill="red"/></svg>',
        ):
            self.assertEqual(_scan_svg_non_scaling(good), [], f"合法 SVG 被误报：{good}")
        repo = C.HERE.parent
        for p in [*sorted((repo / "docs").glob("*.html")), *sorted(C.HERE.glob("*.html"))]:
            self.assertEqual(_scan_svg_non_scaling(p.read_text(encoding="utf-8")), [], f"{p.relative_to(repo)} 违反 SVG 防拉伸门禁")
        for tpl in ("overview.html", "page.html", "login.html"):
            self.assertEqual(_scan_svg_non_scaling(_inline(tpl)), [], f"渲染 {tpl} 违反 SVG 防拉伸门禁")
        for css in ("overview.css", "page.css"):
            txt = (C.HERE / css).read_text(encoding="utf-8")
            self.assertNotIn(".lgsel", txt, f"{css} 不得残留 .lgsel")
            self.assertNotIn(".lgfilt-panel", txt, f"{css} 不得残留 .lgfilt-panel")

    def test_theme_init_and_dark_css_alignment(self):
        """#1293：三页模板共享完全一致的首屏防闪白脚本且位于样式之前，CSS 均由 data-theme 驱动并保留无 JS 降级。"""
        inits = {}
        for tpl in ("overview.html", "page.html", "login.html"):
            raw = (C.HERE / tpl).read_text(encoding="utf-8")
            m = re.search(r'<script id="theme-init">([\s\S]*?)</script>', raw)
            self.assertIsNotNone(m, f"{tpl} 缺少 <script id=\"theme-init\">")
            inits[tpl] = m.group(1)
            self.assertLess(raw.index('<script id="theme-init">'), raw.index("<style>"), f"{tpl} 防闪白脚本应在样式前")
            for mode in (None, "assets/") if tpl != "login.html" else (None,):
                rendered = C.online_shell(tpl, asset_prefix=mode) if mode else _inline(tpl)
                self.assertIn('<script id="theme-init">', rendered, f"{tpl} ({mode}) 丢失防闪白脚本")
        self.assertEqual(len(set(inits.values())), 1, "三页防闪白脚本内容必须严格一致")
        for rel in ("overview.css", "page.css", "login.html"):
            txt = (C.HERE / rel).read_text(encoding="utf-8")
            self.assertIn(':root[data-theme="dark"]', txt, f"{rel} 缺少 :root[data-theme=\"dark\"]")
            self.assertIn(':root:not([data-theme="light"])', txt, f"{rel} 缺少无 JS 降级选择器")
            self.assertIsNone(re.search(r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*:root\s*\{", txt), f"{rel} 存在裸 :root 媒体查询")


_LAZY_PROBE_JS = r"""
const {mkCtx, run, leak} = require("./tests/pages/dom.js");
const assert = require("node:assert/strict"), vm = require("node:vm");
const {scripts, init, sync_names, lazy_map, inline_script, snaps} = JSON.parse(require("fs").readFileSync(0, "utf8"));
const compiled = new Map(Object.entries(scripts).map(([f, s]) => [f, new vm.Script(s, {filename: f})]));
const tick = () => new Promise(r => setImmediate(r));
(async () => {
  for (const [data, me] of snaps) {
    const ctx = mkCtx(init, data, {me, hash: "#/"});
    ctx.navigator.language = "zh-CN";
    const loads = [];
    ctx.document.head = {appendChild: el => { if (el.tagName === "SCRIPT") loads.push(el); }};
    for (const n of sync_names) compiled.get(n).runInContext(ctx);
    assert.equal(loads.length, 0);
    assert.equal(leak(ctx.document.getElementById("top").innerHTML + ctx.document.getElementById("view").innerHTML), null);
  }
  const idleCbs = [];
  const ctx = mkCtx(init, snaps[0][0], {hash: "#/"});
  ctx.navigator.language = "zh-CN";
  ctx.requestIdleCallback = cb => { idleCbs.push(cb); return idleCbs.length; };
  const loads = [], failedOnce = new Set();
  ctx.document.head = {appendChild: el => {
    if (el.tagName !== "SCRIPT") return;
    loads.push(el);
    const mod = el.dataset.ovLazy;
    if (mod === "ov-help" && !failedOnce.has(mod)) {
      failedOnce.add(mod);
      queueMicrotask(() => el.onerror?.());
      return;
    }
    const fname = el.src.split("/").pop();
    queueMicrotask(() => { compiled.get(fname).runInContext(ctx); el.onload?.(); });
  }};
  for (const n of sync_names) compiled.get(n).runInContext(ctx);
  assert.equal(loads.length, 0);
  assert.ok(idleCbs.length > 0, "首屏后应登记空闲预热");
  const p1 = ctx.ensureOverviewModules(["ov-help"]);
  const p2 = ctx.ensureOverviewModules(["ov-help"]);
  assert.equal(loads.filter(e => e.dataset.ovLazy === "ov-help").length, 1);
  await assert.rejects(Promise.all([p1, p2]));
  assert.ok(run(ctx, 'OV_LAZY_ERR.has("ov-help")'));
  await ctx.retryOverviewLazyModules(["ov-help"]);
  assert.equal(loads.filter(e => e.dataset.ovLazy === "ov-help").length, 2);
  assert.equal(run(ctx, 'OV_LAZY_ERR.has("ov-help")'), false);
  ctx.location.hash = "#/colab";
  run(ctx, "render(true)");
  assert.ok(loads.some(e => e.dataset.ovLazy === "v2-runtime"));
  await tick(); await tick();
  assert.ok(loads.some(e => e.dataset.ovLazy === "v2-colab"));
  assert.ok(loads.some(e => e.dataset.ovLazy === "ov-colab"));
  assert.equal(run(ctx, "route().kind"), "colab");
  while (idleCbs.length) {
    idleCbs.shift()();
    await new Promise(r => setTimeout(r, 5));
  }
  for (const mod of Object.keys(lazy_map)) {
    assert.equal(loads.filter(e => e.dataset.ovLazy === mod).length, mod === "ov-help" ? 2 : 1, mod);
  }
  const off = mkCtx(inline_script, snaps[0][0], {hash: "#/"});
  const offLoads = [];
  off.document.head = {appendChild: el => { if (el.tagName === "SCRIPT") offLoads.push(el); }};
  await off.ensureOverviewModules(Object.keys(lazy_map));
  assert.equal(offLoads.length, 0);

  // P2-1：直开 #/p/<id> 未加载懒模块时 poll() 非 304 不抛 FKEEP ReferenceError、不误判 OFFLINE，且登记空闲预热
  const projId = snaps[0][0].projects[0].id;
  const pIdle = [];
  const pCtx = mkCtx(init, snaps[0][0], {hash: "#/p/" + projId});
  pCtx.navigator.language = "zh-CN";
  pCtx.requestIdleCallback = cb => { pIdle.push(cb); return pIdle.length; };
  pCtx.document.head = {appendChild: () => {}};
  for (const n of sync_names) compiled.get(n).runInContext(pCtx);
  assert.ok(pIdle.length > 0, "直开 #/p/<id> 后应登记空闲预热");
  pCtx.fetch = async () => ({ok: true, status: 200, headers: {get: () => null}, json: async () => ({...snaps[0][0], generated: snaps[0][0].generated + 1})});
  await pCtx.poll();
  assert.equal(run(pCtx, "OFFLINE"), null);
  assert.doesNotThrow(() => run(pCtx, 'setTmHi("x"); closePop(false);'));
  // P2-1：#/ 卡片模式与显示记录卡在未加载懒模块时均不抛 ReferenceError
  const hCtx = mkCtx(init, snaps[0][0], {hash: "#/"});
  hCtx.navigator.language = "zh-CN";
  hCtx.document.head = {appendChild: () => {}};
  for (const n of sync_names) compiled.get(n).runInContext(hCtx);
  assert.doesNotThrow(() => run(hCtx, 'setHomeHostMode("card"); render(true);'));
  assert.doesNotThrow(() => run(hCtx, 'saveHomePrefs({...homePrefs(), hidden: []}); render(true);'));

  // P2-2：从 colaboauth 抽屉切到尚未加载的 help 抽屉前，必须先执行 colabDriveOauthLeave() 清空敏感草稿
  const adminMe = {name: "admin", role: "admin", role_name: "管理员", scopes: ["admin", "read", "project"], admin: true, ops: true, write: true, account: true, own: [], hosts: [], pools: [], entry: "lan"};
  const oCtx = mkCtx(init, snaps[0][0], {me: adminMe, hash: "#/colab"});
  oCtx.navigator.language = "zh-CN";
  oCtx.document.head = {appendChild: () => {}};
  for (const n of sync_names) compiled.get(n).runInContext(oCtx);
  compiled.get(lazy_map["ov-colab"].split("/").pop()).runInContext(oCtx);
  run(oCtx, 'OV_LAZY_LOADED.add("ov-colab");');
  run(oCtx, 'DKEY = "colaboauth:"; COLAB_OAUTH.rawJson = "{\\"secret\\":1}"; COLAB_OAUTH.clientId = "cid"; COLAB_OAUTH.clientSecret = "csec"; COLAB_OAUTH.appName = "app";');
  const prevDraftId = run(oCtx, "COLAB_OAUTH.draftId");
  oCtx.location.hash = "#/help";
  run(oCtx, "drawer(route())");
  assert.equal(run(oCtx, "DKEY"), "loading:help:");
  assert.equal(run(oCtx, "COLAB_OAUTH.rawJson"), "");
  assert.equal(run(oCtx, "COLAB_OAUTH.clientId"), "");
  assert.equal(run(oCtx, "COLAB_OAUTH.clientSecret"), "");
  assert.equal(run(oCtx, "COLAB_OAUTH.appName"), "");
  assert.equal(run(oCtx, "COLAB_OAUTH.draftId"), prevDraftId + 1);

  // 回归（#1983）：凡包含 ov-fleetgrab 的页面/抽屉清单须先加载 ov-fleetops；且即便仅加载 ov-fleetgrab 时点击「立即采集」亦不得报 onFleetPage ReferenceError
  const pageKinds = ["home", "p", "hosts", "host", "pool", "colab", "disk", "people", "me", "log", "__other__"];
  for (const kind of pageKinds) {
    const mods = run(oCtx, `overviewModulesForPage(${JSON.stringify({kind})})`);
    const gi = mods.indexOf("ov-fleetgrab");
    if (gi >= 0) {
      const oi = mods.indexOf("ov-fleetops");
      assert.ok(oi >= 0 && oi < gi, `page=${kind} 含 ov-fleetgrab 时须在其前包含 ov-fleetops: ${mods.join(",")}`);
    }
  }
  const drwKinds = ["homecust", "kpi", "help", "announce", "proj", "maint", "arch", "otherproj", "newproj", "ext", "shared", "srv", "new", "renew", "merge", "auto", "recover", "grab", "colabedit", "colabgrab", "colabcu", "colabdrive", "colabevents", "colaboauth", "logtail", "disk", "pool", "person", "host", "__other__"];
  for (const k of drwKinds) {
    const mods = run(oCtx, `overviewModulesForDrawer(${JSON.stringify({k})})`);
    const gi = mods.indexOf("ov-fleetgrab");
    if (gi >= 0) {
      const oi = mods.indexOf("ov-fleetops");
      assert.ok(oi >= 0 && oi < gi, `drawer=${k} 含 ov-fleetgrab 时须在其前包含 ov-fleetops: ${mods.join(",")}`);
    }
  }
  const cCtx = mkCtx(init, snaps[0][0], {me: adminMe, hash: "#/colab"});
  cCtx.navigator.language = "zh-CN";
  cCtx.document.head = {appendChild: () => {}};
  for (const n of sync_names) compiled.get(n).runInContext(cCtx);
  compiled.get(lazy_map["ov-fleetgrab"].split("/").pop()).runInContext(cCtx);
  run(cCtx, 'OV_LAZY_LOADED.add("ov-fleetgrab");');
  assert.equal(run(cCtx, "typeof onFleetPage"), "function");
  assert.equal(run(cCtx, "typeof grabPollIfDue"), "function");
  let collectHit = 0, pollHit = 0;
  cCtx.fetch = async (u) => {
    const s = String(u);
    if (s.includes("collect?async=1")) {
      collectHit++;
      return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({state: "done"})};
    }
    if (s.includes("overview.json")) {
      pollHit++;
      return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({...snaps[0][0], generated: snaps[0][0].generated + 1})};
    }
    return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({})};
  };
  await cCtx.collectNow();
  assert.equal(collectHit, 1);
  assert.equal(pollHit, 1);
  assert.equal(run(cCtx, "OFFLINE"), null);
})().catch(e => { console.error(e); process.exit(1); });
"""


class ScriptAssetsTest(LargeTest):
    REQUIRES = frozenset({"node"})

    def _module_inputs(self, html, stem="overview"):
        """语言与懒加载探针从数据就绪后开始，启动请求由页面冒烟单独覆盖。"""
        init, = re.findall(r"<script>(.*?)</script>", html, re.S)
        names = re.findall(r'<script src="(?:\.\./)*assets/([^"]+)" defer></script>', html)
        boot = re.search(r"window\.__LABMON_BOOT_SCRIPTS__ = (\[.*?\]);", init)
        self.assertIsNotNone(boot)
        urls = json.loads(boot[1])
        self.assertEqual(urls, re.findall(r'<link rel="preload" as="script" href="([^"]+)">', html))
        names.extend(url.rsplit("/", 1)[-1] for url in urls)
        # dom.js 按模板声明注入本组夹具，移除启动清单以免重复发请求。
        template = (C.HERE / (stem + ".html")).read_text(encoding="utf-8")
        declarations = template.split("<script>", 1)[1].split("/*__I18N:", 1)[0]
        return declarations + init.replace(boot[0], ""), names

    def test_deferred_scripts_and_language_switch(self):
        """逐文件编译真实产物，在同一页上下文按模板顺序独立执行。"""
        from tests.pages import snapshots

        fixtures.isolated(self, primary=True)
        scripts = {name: raw.decode() for name, (raw, _, _) in C.static_assets().items() if name.endswith(".js")}
        pages = []
        for stem, data in (("overview", snapshots.overview()), ("page", snapshots.project())):
            for lang in ("zh-CN", "en"):
                html = C.online_shell(stem + ".html", asset_prefix="assets/" if stem == "overview" else "../../assets/", lang=lang)
                init, names = self._module_inputs(html, stem)
                pages.append([init, data, lang, names])
        code = """
        const {mkCtx} = require("./tests/pages/dom.js");
        const assert = require("node:assert/strict"), vm = require("node:vm");
        const {scripts, pages} = JSON.parse(require("fs").readFileSync(0, "utf8"));
        const compiled = new Map(Object.entries(scripts).map(([filename, src]) => [filename, new vm.Script(src, {filename})]));
        for (const [init, data, lang, names] of pages) {
          const ctx = mkCtx(init, data);
          ctx.navigator.language = lang;
          for (const name of names) compiled.get(name).runInContext(ctx);
          assert.deepEqual(Object.keys(ctx.__LABMON_I18N__), [lang]);
          const loads = [], other = lang === "en" ? "zh-CN" : "en";
          ctx.document.head = {appendChild: el => loads.push(el)};
          if (names[0].includes("overview")) {
            const pool = {owner: "amy", is_owner: true};
            for (const label of ["amy 的 Colab 池", "amy’s Colab pool"]) assert.equal(ctx.colabPoolIsUsable({...pool, label}), false, lang + ": " + label);
            assert.equal(ctx.colabPoolIsUsable({...pool, label: "amy GPU"}), true);
            if (lang === "en") {
              compiled.get(ctx.__LABMON_LAZY_MODULES__["ov-storage"].split("/").pop()).runInContext(ctx);
              assert.equal(ctx.diskNodeLabel(".tmp 临时"), ctx.t("disk.tmp_temp_name"));
              assert.equal(ctx.fleetOpLabelByName("续租"), ctx.t("common.fop_renew"));
            }
          }
          assert.equal(loads.length, 0);
          ctx.setLangPref(other);
          ctx.setLangPref(other);
          assert.equal(ctx.langResolved(), lang);
          assert.equal(loads.length, 1);
          assert.equal(loads[0].src, ctx.__LABMON_I18N_ASSETS__[other]);
          const cancel = names[0].includes("overview");
          if (cancel) ctx.setLangPref(lang);
          compiled.get(loads[0].src.split("/").pop()).runInContext(ctx);
          loads[0].onload();
          if (cancel) {
            assert.equal(ctx.langResolved(), lang);
            ctx.setLangPref(other);
          }
          assert.equal(ctx.langResolved(), other);
          assert.ok(ctx.__LABMON_I18N__[other].common.language);
          assert.equal(ctx.t("common.language"), ctx.__LABMON_I18N__[other].common.language);
          ctx.setLangPref(lang);
          assert.equal(ctx.langResolved(), lang);
          assert.equal(loads.length, 1);
        }
        """
        result = subprocess.run(["node", "-e", code], input=json.dumps(dict(scripts=scripts, pages=pages), ensure_ascii=False),
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr[-1800:])

    def test_overview_lazy_modules_and_preheat(self):
        """#1796 PR-2：HTTP 首屏排除重模块、纯首屏 #/ 零报错、按需去重与失败重试、空闲预热及离线单文件零请求。"""
        from tests.pages import snapshots

        fixtures.isolated(self, primary=True)
        assets = C.static_assets()
        scripts = {name: raw.decode() for name, (raw, _, _) in assets.items() if name.endswith(".js")}
        http = C.online_shell("overview.html", asset_prefix="assets/", lang="zh-CN")
        css = re.findall(r'href="assets/([^"]+\.css)"', http)
        init, sync_names = self._module_inputs(http)
        lazy_map = json.loads(re.search(r"window\.__LABMON_LAZY_MODULES__ = (\{.*?\});", init).group(1))
        for mod in web_assets._LAZY_OVERVIEW_MODULES:
            self.assertIn(mod, lazy_map)
            self.assertNotIn(lazy_map[mod].removeprefix("assets/"), sync_names)
        sync_gz = sum(len(assets[n][1]) for n in css + sync_names)
        lazy_gz = sum(len(assets[v.removeprefix("assets/")][1]) for v in lazy_map.values())
        self.assertGreaterEqual(lazy_gz, 250 * 1024, f"懒加载模块 gzip 总量不足 250 KiB：{lazy_gz}")
        self.assertLess(sync_gz, 500 * 1024, f"首屏同步资产 gzip 仍过大：{sync_gz}")
        inline_script, = re.findall(r"<script>(.*?)</script>", C.render_offline("overview.html", snapshots.overview()), re.S)
        self.assertNotIn("window.__LABMON_LAZY_MODULES__ =", inline_script)
        empty_user = {"generated": 1795140000, "hosts": [], "projects": [], "colors": {}, "notices": [], "regs": [],
                      "lan": {"ok": True, "since": None}, "fleet": None, "access": {"own": [], "hosts": [], "pools": []}}
        user_me = {"name": "bob", "role": "user", "role_name": "用户", "scopes": ["read", "project"],
                   "admin": False, "ops": False, "write": True, "account": True, "own": [], "hosts": [], "pools": [], "entry": "lan"}
        payload = {"scripts": scripts, "init": init, "sync_names": sync_names, "lazy_map": lazy_map,
                   "inline_script": inline_script, "snaps": [[snapshots.overview_colab(), None], [empty_user, user_me]]}
        result = subprocess.run(["node", "-e", _LAZY_PROBE_JS], input=json.dumps(payload, ensure_ascii=False), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr[-1800:])
        print(f"[#1796 PR-2] overview gzip: total={(sync_gz+lazy_gz)/1024:.1f} KiB, sync={sync_gz/1024:.1f} KiB, lazy={lazy_gz/1024:.1f} KiB")


class PageVersionTest(MediumTest):
    def test_language_cache_and_etags(self):
        root = fixtures.isolated(self, primary=True, reset_overview=True)
        proj = serve.Project(fixtures.register(fixtures.write_config(root, root / "demo", root / "out")))
        board = SimpleNamespace(projects={proj.id: proj}, shutdown_ev=Event(),
                                min_client_commit=None, ephemeral_urls=[], secure=False)
        token = fixtures.make_token()
        state.save_json(state.state_dir() / "snapshot.json", {"projects": [], "hosts": []})
        state.save_json(proj.out / "snapshot.json", C.build(proj.cfg, {"here": ({}, None)}, proj.out, glob_snap={}))
        for path, stem in (("/", "overview"), (f"/p/{proj.id}/", "page")):
            tag = ""
            for lang in ("zh-CN", "en", "zh-CN"):
                headers = {"X-Labmon-Lang": lang, "If-None-Match": tag, "Accept-Encoding": "gzip"}
                st, hd, body = fixtures.memory_request(path, token, board=board, headers=headers)
                self.assertEqual(st, 200)
                self.assertNotEqual(tag, hd["etag"])
                tag = hd["etag"]
                self.assertLessEqual({"Cookie", "Accept-Language", "X-Labmon-Lang", "Accept-Encoding"}, {v.strip() for v in hd["vary"].split(",")})
                self.assertIn(f"assets/i18n-{stem}-{lang}.", gzip.decompress(body).decode().split("</head>")[0])
                headers["If-None-Match"] = tag
                st, cached, body = fixtures.memory_request(path, token, board=board, headers=headers)
                self.assertEqual((st, body, cached["vary"]), (304, b"", hd["vary"]))

    def test_hot_window_skips_source_stats_and_refreshes_304(self):
        root = fixtures.isolated(self, primary=True)
        tok = fixtures.make_token()
        clock = self.enterContext(fixtures.page_assets(root, check_s=C._pages._ASSET_CHECK_S))
        sources = set(C._pages._asset_sources())
        before = C.asset_snapshot()
        path = "/assets/" + next(n for n in C.static_assets() if n.startswith("common."))
        _, headers, _ = fixtures.memory_get(path, tok)
        with mock.patch.object(os, "stat", wraps=os.stat) as stat:
            for _ in range(5):
                self.assertEqual(C.ui_version(), before.bundle.ui_version)
                self.assertEqual(C.asset_sig(), before.sig)
                self.assertIs(C.static_assets(), before.bundle.assets)
                code, h, _ = fixtures.memory_get("/api/me", tok)
                self.assertEqual(code, 200)
                self.assertEqual(h["X-Labmon-UI-Version"], before.bundle.ui_version)
            self.assertFalse(any(call.args[0] in sources for call in stat.call_args_list))
            stat.reset_mock()
            clock.set(before.check_at)
            self.assertIs(C.asset_snapshot().bundle, before.bundle)
            self.assertCountEqual([c.args[0] for c in stat.call_args_list if c.args[0] in sources], sources)

        (root / "page.css").write_text("/* 新版 */", encoding="utf-8")
        clock.set(C.asset_snapshot().check_at)
        code, h, _ = fixtures.memory_request(path, tok, etag=headers["ETag"])
        self.assertEqual(code, 304)
        self.assertNotEqual(h["X-Labmon-UI-Version"], before.bundle.ui_version)
        self.assertEqual(h["X-Labmon-UI-Version"], C._pages._compute_ui_version())
        self.assertIn("/* 新版 */", C.render_offline("page.html", {}))

    def test_readers_keep_complete_bundle_during_refresh(self):
        root = fixtures.isolated(self, primary=True)
        clock = self.enterContext(fixtures.page_assets(root, check_s=C._pages._ASSET_CHECK_S))
        old = C.asset_snapshot()
        css = C._pages.HERE / "page.css"
        css.write_text("/* 新版 */", encoding="utf-8")
        clock.set(old.check_at)
        started, resume = Event(), Event()
        read_bytes = Path.read_bytes

        def pause_read(path):
            if path == css:
                started.set()
                self.assertTrue(resume.wait(5))
            return read_bytes(path)

        with mock.patch.object(Path, "read_bytes", pause_read), ThreadPoolExecutor(max_workers=5) as pool:
            refresh = pool.submit(C.asset_snapshot)
            try:
                self.assertTrue(started.wait(5))
                readers = [pool.submit(C.asset_snapshot) for _ in range(4)]
                for reader in readers:
                    self.assertIs(reader.result(timeout=2), old)
            finally:
                resume.set()
            new = refresh.result()
        self.assertNotEqual(old.sig, new.sig)
        self.assertNotEqual(old.bundle.ui_version, new.bundle.ui_version)
        for snap, changed in ((old, False), (new, True)):
            bundle = snap.bundle
            name, = [n for n in bundle.assets if n.startswith("page.") and n.endswith(".css")]
            self.assertIn(name, bundle.shells["page.html", "zh-CN"])
            self.assertIn(bundle.ui_version, bundle.shells["page.html", "zh-CN"])
            self.assertEqual(bundle.assets[name][0] == b"", changed)
            self.assertEqual("/* 新版 */" in bundle.inline["page.html"], changed)

    def test_changed_sources_refresh_both_caches_and_header(self):
        root = fixtures.isolated(self, primary=True)
        tok = fixtures.make_token()
        with fixtures.page_assets(root):
            for src, stem, base in (("overview.css", "overview", "overview"), ("page.css", "page", "page"),
                                    ("page_js/core.js", "page", "pg-core"), ("web_boot.js", "overview", "web-boot"),
                                    ("web_dist/v2-log.js", "overview", "v2-log")):
                ext = src.rsplit(".", 1)[1]
                tpl = stem + ".html"
                before = C.ui_version()
                old = set(C.static_assets())
                marker = f'void "{base}";' if ext == "js" else ".sample{color:teal}"
                self.assertNotIn(marker, C.render_offline(tpl, {}))
                with (root / src).open("a", encoding="utf-8") as f:
                    f.write("\n" + marker)
                code, headers, _ = fixtures.memory_get("/api/me", tok)
                self.assertEqual(code, 200)
                version = headers["x-labmon-ui-version"]
                self.assertNotEqual(version, before)
                self.assertIn(f'name="labmon-ui-version" content="{version}"', C.online_shell(tpl, asset_prefix="assets/"))
                self.assertEqual(marker in C.render_offline(tpl, {}), not src.startswith("web_dist/"))
                new, = set(C.static_assets()) - old
                self.assertRegex(new, rf"^{base}\.[0-9a-f]{{12}}\.{ext}$")
                code, headers, raw = fixtures.memory_get("/assets/" + new, tok)
                self.assertEqual(code, 200)
                self.assertEqual(headers["X-Labmon-UI-Version"], version)
                self.assertIn(marker.encode(), raw)


class PageContractTest(LargeTest):
    def test_backend_snapshots_match_declarations(self):
        """真实项目与脱敏工作台快照必须可赋给声明类型，不能只验证空数组或手写样例。"""
        root = fixtures.isolated(self, primary=True, reset_overview=True)
        proj = serve.Project(fixtures.register(fixtures.write_config(root, root / "demo", root / "out")))
        collector = serve.Overview([proj])
        probe = {"queues": {"q": {"jobs": [{"name": "a_demo", "ngpu": 1}]}}}
        project = C.build(proj.cfg, {"here": (probe, None)}, proj.out, glob_snap={})
        with mock.patch.object(proj, "snapshot", return_value=project):
            snap = overview.collect(collector.proj_info(), use_ssh=False, write_html=False)
        host = {"id": "demo"}
        snap["hosts"] = [fixtures.host_entry(host, fixtures.fake_status())]
        snap["fleet"] = fleetview.view(cfg=fixtures.fleet_cfg())
        who = users.Ident("demo", "admin", frozenset({"read"}), "token", "")
        view = users.view(who, snap, lite=True)
        self.assertNotIn("worker_home", view["hosts"][0])
        self.assertEqual(caps.host_caps(host), caps.caps_of_entry(view["hosts"][0]))
        self.assertTrue(view["projects"][0]["lanes"])
        self.assertIn("totals", project)
        self.assertIn("totals", view["projects"][0])
        token = fixtures.make_token()
        records.log_events([{"kind": "config", "msg": "示例变更"}])
        state.save_json(proj.out / "snapshot.json", project)
        board = SimpleNamespace(projects={proj.id: proj}, shutdown_ev=Event(),
                                min_client_commit=None, ephemeral_urls=[], secure=False)

        def get(path):
            code, _, raw = fixtures.memory_request(path, token, board=board)
            self.assertEqual(code, 200, path)
            return json.loads(raw)

        samples = {
            "ProjectSnap": project, "LaneSnap": project["lanes"][0], "JobSnap": project["jobs"][0],
            "ProjectLiteSnap": get("/p/out/snapshot.json?lite=1"),
            "ProjectJobsResponse": get("/p/out/jobs.json"),
            "ProjectResourcesResponse": get("/p/out/resources.json"),
            "OverviewSnap": view, "HostEntry": view["hosts"][0], "FleetView": view["fleet"],
            "MeResp": get("/api/me"), "RecordsResp": get("/records.json?view=all&cats=1"),
            "AsyncCollectResp": collector.collect_async(False),
        }
        self.assertTrue(samples["RecordsResp"]["rows"])
        self.assertTrue(samples["FleetView"]["servers"])
        self.check_types(root, samples)

    def test_record_variants_match_declarations(self):
        root = fixtures.isolated(self, primary=True)
        self.enterContext(mock.patch.object(serve.S, "_notify_root", return_value=root))
        token = fixtures.make_token("testadmin")
        rid = records.report("testadmin", "合成报告", "示例", None, None, None, report_kind="idea")
        records.triage_report(rid, "accepted", by="testadmin", issue=1)
        records.log_notify("testadmin", "test", result="sent", text="示例")

        def get(path):
            code, _, raw = fixtures.memory_get(path, token)
            self.assertEqual(code, 200)
            return json.loads(raw)

        reports = get("/records.json?view=report")
        counts = get("/records.json?cats_only=1")
        audit, = get("/records.json?cat=notify")["rows"]
        report, = reports["rows"]
        self.assertEqual(report["triage"]["issue"], 1)
        self.assertNotIn("rows", counts)
        setup = fixtures.add_account("testuser", "user")
        cookie, _ = users.setup("testuser", setup, "test-pass-1234", "lan")
        records.log_notify("testuser", "test", result="sent", text="示例")
        headers = {"Cookie": users.COOKIE + "=" + cookie}
        code, _, me = fixtures.memory_request("/api/me", None, headers=headers)
        self.assertEqual(code, 200)
        code, _, raw = fixtures.memory_request("/records.json?cat=notify", None, headers=headers)
        self.assertEqual(code, 200)
        receipt, = json.loads(raw)["rows"]
        self.check_types(root, {"RecordsResp": counts, "RecordFacets": counts, "RecordList": reports,
                                "ReportRecord": report, "NotifyRecord": audit, "NotifyReceipt": receipt, "MeResp": json.loads(me)})

    def test_pool_dual_views_match_declarations(self):
        """#1120：真实 pool.tick → users.view 产出的管理员、普通成员、无池三组快照必须满足 api.d.ts 契约。"""
        root = fixtures.isolated(self, primary=True, reset_overview=True)
        now = 1795140000.0
        st = fixtures.fake_status(t=now)
        st["info"]["gpus"] = [{"i": 0, "uuid": "GPU-0", "name": "NVIDIA A100", "used": 20000, "total": 81920, "util": 80},
                              {"i": 1, "uuid": "GPU-1", "name": "NVIDIA A100", "used": 100, "total": 81920, "util": 0}]
        st["running"] = [{"project": "p-amy", "name": "train_0", "gpus": ["GPU-0"], "hold": False}]
        st["waiting"] = [{"project": "p-bob", "name": "eval_1", "shared": "a100", "root": "/d/b", "queue": "q.txt", "pos": {"n": 1}, "gpu_n": 1}]
        st["share"] = {"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": {"p-amy": 1.5, "p-bob": 0.5},
                       "cuse": {"p-amy": 1.5, "p-bob": 0.5}, "contended": True, "pool": "a100", "run": [["p-amy", 1.0, now, now + 600]]}
        st["shared_pools"] = ["a100"]
        st["shared_scope"] = {"a100": None}
        h_cfg = {"id": "srv-p", "label": "srv-p", "worker_home": "/data/w"}
        pm = {"a100": {"id": "a100", "host_id": "pool:a100", "label": "A100 池", "hosts": ["srv-p"], "active_hosts": ["srv-p"],
                       "members": ["amy", "bob"], "member_weights": {"amy": 2}, "exclusive": True, "worker_home": "/data/w"}}
        entry = fixtures.host_entry(h_cfg, st)
        overview._annotate(entry, h_cfg, [], {}, {}, now)
        um = {"boss": {"role": "admin"}, "amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        owners = {"p-amy": "amy", "p-bob": "bob"}
        tmap = {"p-amy": {"gpu_h": 20.5, "cpu_h": 80.0, "jobs": 4, "by_gpu": [{"gpu": "NVIDIA A100", "gpu_h": 20.5}]},
                "p-bob": {"gpu_h": 12.0, "cpu_h": 36.0, "jobs": 2, "by_gpu": [{"gpu": "NVIDIA A100", "gpu_h": 12.0}]}}
        tbh = {"p-amy": {"srv-p": tmap["p-amy"]}, "p-bob": {"srv-p": tmap["p-bob"]}}
        with mock.patch.object(CF, "all_hosts", return_value=[h_cfg]), mock.patch.object(CF, "pools", return_value=pm), \
                mock.patch.object(users, "_read", return_value={"users": um}), \
                mock.patch.object(users, "owner_of", side_effect=lambda p, *_: owners.get(p)):
            pool_raw = PL.tick([entry], [], now, pool_map=pm)
            sched_raw = overview.sched_view([entry], [], now, {"weight": {}}, {"p-amy": "Amy", "p-bob": "Bob"}, pool_map=pm, totals_map=tmap, totals_by_host=tbh)
            snap = {"generated": now, "hosts": [entry], "projects": [], "colors": {}, "notices": [], "regs": [], "lan": {"ok": True, "since": None}, "fleet": None, "pool": pool_raw, "sched": sched_raw}
            v_adm = users.view(users.Ident("boss", "admin", frozenset({"read", "admin"}), "session", ""), snap, lite=True)
            v_usr = users.view(users.Ident("amy", "user", frozenset({"read", "project"}), "session", ""), snap, users.Access({"p-amy"}, {"srv-p"}, {"srv-p"}), lite=True)
            v_out = users.view(users.Ident("carol", "user", frozenset({"read"}), "session", ""), snap, users.Access(set(), set(), set()), lite=True)
            self._check_pool_series_contract(root, snap)
        adm_p, usr_p = v_adm["pool"]["pools"][0], v_usr["pool"]["pools"][0]
        self.assertGreaterEqual(adm_p["online"], 1, "契约校验样本主机必须真实在线")
        self.assertTrue(any(r.get("active") is True and r["gpus"] > 0 for r in adm_p["user_stats"]))
        self.assertTrue(any(r.get("active") is True and r["queued"] > 0 for r in adm_p["user_stats"]))
        self.assertEqual({p["id"]: p["totals"]["gpu_h"] for p in v_adm["sched"]["projects"]}, {"p-amy": 20.5, "p-bob": 12.0})
        self.assertTrue(all("totals_by_host" not in p for p in v_adm["sched"]["projects"] + v_usr["sched"]["projects"]))
        self.assertEqual([p["id"] for p in v_usr["sched"]["projects"]], ["p-amy"])
        for k in ("shares", "members", "member_weights"):
            self.assertNotIn(k, usr_p)
        self.assertIn("my_stat", usr_p)
        self.assertEqual(len(usr_p["user_stats"]), 2)
        self.assertTrue(any(r.get("self") is True and "pk" not in r and "admin" not in r for r in usr_p["user_stats"]))
        peer, = [r for r in usr_p["user_stats"] if r.get("other") is True]
        self.assertEqual(peer["name"], "Bob")
        self.assertNotIn("user", peer)
        self.assertNotIn("p-bob", json.dumps(usr_p, ensure_ascii=False))
        self.assertEqual(usr_p["queue"]["items"][0]["person"], "Bob")
        self.assertIsNone(v_out["pool"])
        self.check_types(root, {
            "OverviewSnap": v_adm, "PoolSnap": v_adm["pool"], "SchedSnap": v_adm["sched"],
            "SchedProject": v_adm["sched"]["projects"][0],
            "PoolItem": usr_p, "PoolMyStat": usr_p["my_stat"], "PoolUserStat": peer,
        })
        self.check_types(root, {"OverviewSnap": v_usr, "PoolUserStat": [r for r in usr_p["user_stats"] if r.get("self")][0]})
        self.check_types(root, {"OverviewSnap": v_out})

    def _check_pool_series_contract(self, root, snap):
        ps_adm = users.view_pool_series(users.Ident("boss", "admin", frozenset({"read", "admin"}), "session", ""), snap, "a100", "24h")
        ps_usr = users.view_pool_series(users.Ident("amy", "user", frozenset({"read", "project"}), "session", ""), snap, "a100", "24h", users.Access({"p-amy"}, {"srv-p"}, {"srv-p"}))
        ps_out = users.view_pool_series(users.Ident("carol", "user", frozenset({"read"}), "session", ""), snap, "a100", "24h", users.Access(set(), set(), set()))
        self.assertIsNotNone(ps_adm)
        self.assertIsNotNone(ps_usr)
        self.assertIsNone(ps_out)
        self.assertEqual(ps_adm["usage"]["scope"], "admin")
        self.assertEqual(ps_usr["usage"]["scope"], "user")
        self.assertIn("members", ps_usr["usage"])
        self.check_types(root, {"PoolSeriesResp": ps_adm})
        self.check_types(root, {"PoolSeriesResp": ps_usr})

    def check_types(self, root, samples):
        for file in ("api.d.ts", "api.generated.d.ts"):
            shutil.copyfile(C.HERE / "types" / file, root / file)
        lines = ['import type * as Api from "./api";']
        for name, data in samples.items():
            lines.append(f"const sample{name} = {json.dumps(data, ensure_ascii=False)} as const;")
            lines.append(f"const checked{name}: Api.{name} = sample{name};")
        (root / "check.ts").write_text("\n".join(lines), encoding="utf-8")
        if not shutil.which("tsc"):
            if os.environ.get("LABMON_REQUIRE_TSC") == "1":
                self.fail("已启用 LABMON_REQUIRE_TSC=1，但未找到 tsc，禁止跳过 TypeScript 结构赋值检查")
            self.skipTest("没有 tsc，跳过 TypeScript 结构赋值检查")
        result = subprocess.run(["tsc", "--strict", "--noEmit", "--target", "ES2022", "check.ts"],
                                cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=scale_timeout(30))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
