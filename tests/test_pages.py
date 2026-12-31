"""两个页面（overview.html、page.html）的渲染测试：用 collect.write_page 渲染，抽出脚本编译，再在 node 里装进最小 DOM 桩按路由渲染并断言。

快照由 tests/pages/snapshots.py 构造（正常、恶意字符串、字段大量缺省），DOM 桩在 tests/pages/dom.js，断言在 tests/pages/check.js：
node 默认串行，可按分组并行，所有断言跑完后把结果以 JSON 回给这里，按分组落到各个测试方法（subTest 是每条断言）。
没有 node 时整组跳过。
"""
import json
import os
import re
import signal
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.join(ROOT, "tests")
for p in (ROOT, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

from tools.local_slot_pool import acquire_heavy_node_lock, node_env_with_heap_limit  # noqa: E402
from tests import run as runner  # noqa: E402
from tests.fixtures import isolated  # noqa: E402
from tests.sizes import LargeTest, SmallTest, scale_timeout  # noqa: E402
from labmon import collect as C  # noqa: E402
from pages import preview  # noqa: E402
from pages import snapshots as S  # noqa: E402

NODE = "node"
SCRIPT = re.compile(r"<script>(.*?)</script>", re.S)


def _node(args, *, timeout=30, **kwargs):
    with acquire_heavy_node_lock():
        return runner.run_captured_tree(
            [NODE, *args], env=node_env_with_heap_limit(os.environ, default_mb=3072), timeout=scale_timeout(timeout),
            text=True, encoding="utf-8", **kwargs,
        )


def _far_preview_frames():
    """让页面桩直接消费离线预览的首屏与两段响应。"""
    from contextlib import ExitStack

    for role in ("admin", "user"):
        with ExitStack() as stack:
            class Scope:
                addCleanup = staticmethod(stack.callback)
            site = isolated(Scope(), lan="on") / "site"
            preview.build(site, "far_agg", preview.accounts(role, kind="far_agg"))
            full = json.loads((site / "api/overview/occ_full.json").read_text())
            frame = dict(view=json.loads((site / "overview.json").read_text()),
                         me=json.loads((site / "me.json").read_text()), full=full,
                         month=preview._preview_occ(full, dict(days="30")),
                         first=preview._preview_occ(full, dict(plan_only="1", plan_from_h="12", plan_until_h="36")),
                         tail=preview._preview_occ(full, dict(plan_only="1", plan_from_h="36")))
        yield frame


class PagesTest(LargeTest):
    """渲染一次，结果按分组分到各测试方法。"""

    REQUIRES = frozenset({"node"})

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # 在 setUpClass 内也走统一隔离，避免直接跑本文件时 S.auth_cases()/users.view 读到本机生产 state
        class _ClassScope:
            addCleanup = staticmethod(cls.addClassCleanup)
        isolated(_ClassScope(), lan="on")
        t0 = time.time()
        cls.render_dir = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        w = cls.render_dir
        # 用恶意快照渲染：数据里带 </script> 与 <!--，页面必须仍只有一个普通 <script>，其中 let D 由桩替换
        C.write_page("overview.html", S.overview_evil(), Path(w, "overview.html"), title="调度总览")
        C.write_page("page.html", S.project_evil(), Path(w, "page.html"), title="题" + S.BAD)
        cls.html = {}
        for name in ("overview", "page"):
            with open(os.path.join(w, name + ".html"), encoding="utf-8") as f:
                cls.html[name] = f.read()
            m = SCRIPT.findall(cls.html[name])
            if len(m) != 1:
                raise AssertionError(f"{name}.html 渲染后有 {len(m)} 个 <script>，应是 1 个")
            with open(os.path.join(w, name + ".js"), "w", encoding="utf-8") as f:
                f.write(m[0])
        with open(os.path.join(w, "login.html"), "w", encoding="utf-8") as f:          # 登录页（#160）：数据由看板服务填，这里只要脚本
            f.write(C.render_login({"empty": False, "entry": "lan", "entry_name": "内网入口", "next": "", "pw_min": 8, "lock_min": 15, "fails": 5}))
        with open(os.path.join(w, "login.html"), encoding="utf-8") as f:
            m = SCRIPT.findall(f.read())
        with open(os.path.join(w, "login.js"), "w", encoding="utf-8") as f:
            f.write(m[0])
        for name, fn in {**S.ALL, **S.EXTRA}.items():
            with open(os.path.join(w, name + ".json"), "w", encoding="utf-8") as f:
                json.dump(fn(), f, ensure_ascii=False)
        from labmon import serve as SV
        for name in ("project_scale", "project_legacy_done"):
            full = json.loads(Path(w, name + ".json").read_text(encoding="utf-8"))
            C.project_revisions(full)
            with open(os.path.join(w, name + "_lite.json"), "w", encoding="utf-8") as f:
                json.dump(SV.project_lite_projection(full), f, ensure_ascii=False)
        Path(w, "far_preview.json").write_text(json.dumps(list(_far_preview_frames())), encoding="utf-8")
        r = _node([os.path.join(HERE, "pages", "check_parallel.js"), w], timeout=120)
        if r.returncode != 0:
            raise AssertionError(f"check.js 跑挂了（返回 {r.returncode}）：\n{r.stderr[-3000:]}")
        cls.results = json.loads(r.stdout)
        cls.elapsed = time.time() - t0

    def setUp(self):
        self.root = isolated(self, lan="on")

    def _run_node(self, js, payload):
        return _node(["-e", js], input=json.dumps(payload), cwd=ROOT)

    def _group(self, g):
        rows = [x for x in self.results if x["g"] == g]
        self.assertTrue(rows, f"check.js 没有分组 {g} 的结果")
        for x in rows:
            with self.subTest(x["n"]):
                self.assertTrue(x["ok"], x.get("d"))

    def _one(self, g, n):
        x = next((x for x in self.results if x["g"] == g and x["n"] == n), None)
        self.assertIsNotNone(x, f"check.js 没有 {g} / {n}")
        self.assertTrue(x["ok"], x.get("d"))

    # ---- 渲染（Python 侧） ----
    def _page_sources(self):
        return [p.relative_to(C._pages.HERE).as_posix() for p in C._pages._asset_sources() if p.suffix in (".js", ".html")]

    def test_write_page_escapes_data_and_title(self):
        """数据里的 < 转成 \\u003c、标题转义：恶意字符串进不了页面结构。"""
        for name, h in self.html.items():                                   # 普通脚本只有一个，数据块另计
            self.assertNotIn("<i id=x>", h, name)
            self.assertNotIn("<!--<script>", h, name)
            self.assertNotIn("/*__DATA__*/null", h, name)
            self.assertNotRegex(h, r"/\*__(?:COMMON|LOGIN_COMMON|(?:JS|I18N):[^*]+)__\*/", name)
            self.assertNotRegex(h, r"<script\b[^>]*\bsrc=", name)
        self.assertTrue("<title>题&lt;i id=x&gt;" in self.html["page"], "项目页标题没转义")   # 工作台的 <title> 是固定的，write_page 只换项目页的

    def test_external_assets_render_and_offline_inline_unchanged(self):
        """HTTP 在线轻壳按相对前缀拆出带哈希静态 JS/CSS（零 DATA/ME）；离线单文件内联完整快照与 #labmon-offline-data。"""
        from labmon import web_assets as web

        assets = C.static_assets()
        common_js = next(k for k in assets if k.startswith("common.") and k.endswith(".js"))
        ov_i18n = next(k for k in assets if k.startswith("i18n-overview-zh-CN.") and k.endswith(".js"))
        pg_i18n = next(k for k in assets if k.startswith("i18n-page-zh-CN.") and k.endswith(".js"))
        ov_js = next(k for k in assets if k.startswith("ov-core.") and k.endswith(".js"))
        ov_css = next(k for k in assets if k.startswith("overview.") and k.endswith(".css"))
        pg_js = next(k for k in assets if k.startswith("pg-core.") and k.endswith(".js"))
        pg_css = next(k for k in assets if k.startswith("page.") and k.endswith(".css"))
        sentinel = "__LABMON_ASSET_PREFIX__keep"
        ov_ext = C.online_shell("overview.html", asset_prefix="assets/")
        pg_ext = C.online_shell("page.html", asset_prefix="../../assets/")
        ov_off = C.render_offline("overview.html", {**S.overview(), "sentinel": sentinel})
        pg_off = C.render_offline("page.html", {**S.project(), "sentinel": sentinel}, title="项目页")
        self.assertIn(f'href="assets/{ov_css}"', ov_ext)
        self.assertIn(f'src="assets/{ov_i18n}"', ov_ext)
        self.assertIn(f'as="script" href="assets/{common_js}"', ov_ext)
        self.assertIn(f'as="script" href="assets/{ov_js}"', ov_ext)
        self.assertIn('src="assets/web-boot.', ov_ext)
        self.assertIn(f'href="../../assets/{pg_css}"', pg_ext)
        self.assertIn(f'src="../../assets/{pg_i18n}"', pg_ext)
        self.assertIn(f'as="script" href="../../assets/{common_js}"', pg_ext)
        self.assertIn(f'as="script" href="../../assets/{pg_js}"', pg_ext)
        self.assertIn('src="../../assets/web-boot.', pg_ext)
        self.assertIn('window.__LABMON_BOOT_MODE__ = "project";', pg_ext)
        self.assertIn("<title>labmon</title>", pg_ext)
        for ext in (ov_ext, pg_ext):
            self.assertNotIn(sentinel, ext)
            self.assertNotRegex(ext, r'labmon-(?:offline-)?data|/\*__(?:DATA|ME)__')
        self.assertLess(len(ov_ext), len(self.html["overview"]) // 3)
        self.assertLess(len(pg_ext), len(self.html["page"]) // 2)
        for off in (ov_off, pg_off):
            self.assertIn('<script id="labmon-offline-data" type="application/json">', off)
            self.assertIn('JSON.parse(document.getElementById("labmon-offline-data").textContent)', off)
            self.assertIn(f'"sentinel": "{sentinel}"', off)
        self.assertIn("<title>项目页</title>", pg_off)
        self.assertEqual(web._inline_data("/*__DATA__*/null", {"a": 1, "b": ["x", "<tag>"]}), '{"a": 1, "b": ["x", "\\u003ctag>"]}')
        self.assertNotIn("login.", " ".join(assets))
        lg1 = C._pages._inline_template("login.html")
        lg2 = C._pages._inline_template("login.html")
        self.assertIs(lg1, lg2)

    def test_overview_js_split_and_inlining(self):
        """#168 第 3 步：overview_js/*.js 全部内联进 overview.html、可单独通过语法检查，且数据里的占位符不被二次展开。"""
        pkg = Path(ROOT, "labmon")
        ov_tpl = (pkg / "overview.html").read_text(encoding="utf-8")
        js_files = sorted((pkg / "overview_js").glob("*.js"))
        self.assertTrue(js_files, "labmon/overview_js 下没有拆出的脚本")
        for p in js_files:
            rel = p.relative_to(pkg).as_posix()
            self.assertIn(f"/*__JS:{rel}__*/", ov_tpl, f"overview.html 漏内联 {rel}")
            r = _node(["--check", str(p)])
            self.assertEqual(r.returncode, 0, f"{rel} 语法错误：\n{r.stderr}")
        # 数据里带 /*__JS:common.js__*/ 时不能触发内联（_inline_js 先于 fill 执行）
        sentinel = "/*__JS:common.js__*/"
        rendered = C.render_login({"empty": False, "entry": "lan", "entry_name": sentinel, "next": "", "pw_min": 8, "lock_min": 15, "fails": 5})
        self.assertIn(json.dumps(sentinel), rendered)
        # 路径越界或不存在的脚本立即报错
        for bad in ("/*__JS:../tests/pages/dom.js__*/", "/*__JS:overview_js/missing.js__*/"):
            with self.assertRaises(FileNotFoundError, msg=bad):
                C._pages._inline_js(bad)

    def test_page_js_split_and_inlining(self):
        """#1711：page_js/*.js 全部内联进 page.html、可单独通过语法检查，且旧单文件已移除。"""
        pkg = Path(ROOT, "labmon")
        self.assertFalse((pkg / "page.js").exists(), "旧单文件 labmon/page.js 应已同提交删除")
        pg_tpl = (pkg / "page.html").read_text(encoding="utf-8")
        self.assertNotIn("/*__JS:page.js__*/", pg_tpl)
        js_files = sorted((pkg / "page_js").glob("*.js"))
        self.assertTrue(js_files, "labmon/page_js 下没有拆出的脚本")
        for p in js_files:
            rel = p.relative_to(pkg).as_posix()
            self.assertIn(f"/*__JS:{rel}__*/", pg_tpl, f"page.html 漏内联 {rel}")
            r = _node(["--check", str(p)])
            self.assertEqual(r.returncode, 0, f"{rel} 语法错误：\n{r.stderr}")

    def test_snapshots_have_no_real_names(self):
        """构造的快照里只许假名：没有真实网段、真人名字、真作业名。"""
        blob = json.dumps([fn() for fn in {**S.ALL, **S.EXTRA}.values()], ensure_ascii=False)
        self.assertNotRegex(blob, r"10\.12\.\d+\.\d+")
        for s in ("ME", "OWNER", "srv-a", "srv-b", "proj-a", "proj-b"):
            self.assertIn(s, blob)

    def test_posts_go_through_post_json(self):
        """页面上的写请求都经 common.js 的 postJSON（带 JSON 类型；看板只认 application/json 的 POST，漏了的那个按钮会被拒，#158）：
        模板里不另写 POST 的 fetch，也不用 XMLHttpRequest、sendBeacon 发请求。表单（登录页、账号详情，#160）只用来接回车与让口令管理认出来：
        提交由页面拦下改经 postJSON；都写 method="post"、不写 action，脚本没跑起来时浏览器自己提交也是表单类型的 POST（看板回 415），口令不会进地址栏。"""
        for f in self._page_sources():
            with open(os.path.join(ROOT, "labmon", f), encoding="utf-8") as fh:
                s = fh.read()
            is_v2_dist = f.startswith("web_dist/")
            if is_v2_dist:
                # 预构建 Vue 3 岛经 web/src/api/client.ts 唯一 requestJson 发请求，若含 POST 必须带 application/json
                posts = re.findall(r"""method\s*:\s*["'`]post""", s, re.I)
                self.assertLessEqual(len(posts), 1, f)
                if posts:
                    self.assertRegex(s, r"""["']Content-Type["']\]?\s*[:=]\s*["']application/json["']""", f)
            else:
                self.assertEqual(len(re.findall(r"""method\s*:\s*["'`]post""", s, re.I)), int(f == "common.js"), f)
            self.assertNotRegex(s, r"XMLHttpRequest|sendBeacon", f)
            for m in re.finditer(r"<form\b[^>]*>", s):
                self.assertIn('method="post"', m[0], f)
                self.assertNotIn("action=", m[0], f)
            self.assertEqual(len(re.findall(r"<form\b", s)), {"overview_js/account.js": 2, "login.html": 1}.get(f, 0), f)
            if f == "common.js":
                self.assertRegex(s, r'const postJSON = \(url, body = \{\}, how\) => api\(url, \{method: "POST", headers: \{"Content-Type": "application/json"\}')
            # 总览启动时 common.js 尚未加载，只允许读请求。预构建 Vue 3 岛统一经 client.ts。其余页面仍统一走 api。
            if f == "web_boot.js":
                self.assertNotRegex(s, r"""(?i)\bmethod\s*:\s*["'`](?!get["'`])""")
            elif not is_v2_dist:
                self.assertEqual(len(re.findall(r"\bfetch\(", s)), int(f == "common.js"), f)
            self.assertEqual(s.count("看板服务连不上"), 0, f)
            if f == "common.js":
                self.assertIn('t("common.net_down")', s)
                zh_common = json.loads(Path(ROOT, "labmon/locales/zh-CN/common.json").read_text(encoding="utf-8"))
                self.assertTrue(zh_common["net_down"].startswith("看板服务连不上"))

    def test_urls_relative(self):
        """页面上的请求、链接与 iframe 都写相对地址（#165）：TX 的 nginx 把公网入口挂在 /<前缀>/ 下，以 / 开头的会跑出前缀。
        node 里的「路径前缀」那组按 /pfx/ 实际跑一遍；这里把模板里的写法全扫一遍，免得新加的按钮漏掉。"""
        for f in self._page_sources():
            with open(os.path.join(ROOT, "labmon", f), encoding="utf-8") as fh:
                s = fh.read()
            bad = re.findall(r"""\b(?:api|postJSON|fetch)\(\s*["'`]/|\b(?:href|src|action)\s*=\s*\\?["'`]/(?!/)|\.src\s*=\s*["'`]/|location(?:\.href)?\s*=\s*["'`]/""", s)
            self.assertEqual(bad, [], f)

    # ---- node 里的断言，按分组 ----
    def test_syntax(self):
        """抽出的脚本能编译（与 node --check 同一件事）、页面只有一个普通 <script>、总览 KPI k3/k4 网格样式还在。"""
        self._group("syntax")

    def test_overview(self):
        """工作台：所有路由与记录卡渲染不报错、不漏 NaN/undefined；第 1、2 批修复的回归断言。"""
        self._group("overview")

    def test_escape(self):
        """恶意字符串：两个页面所有路由、抽屉、提示、日志末尾、时间线都转义。"""
        self._group("escape")

    def test_sparse(self):
        """字段大量缺省：worker 没部署、worker 停着、不在内网、组内与共享盘读不了、项目页探针失败与已归还。"""
        self._group("sparse")

    def test_project(self):
        """项目页：各块、GiB、KPI、任务明细的时刻与时长、hostBands、ovrOf、cached、刷新不冲掉选区、时间线范围。"""
        self._group("project")

    def test_compact(self):
        """大量小规模并行（Issue #69）：计划项多时完成的全收起，在跑的多时运行中按计划项分组、一个任务一行，可切回详细。"""
        self._group("compact")

    def test_gsq(self):
        """项目页「已完成 N 项」收起行的小方块（Issue #115）：每格自己的悬停、按跑完时刻排且与展开列表同序、多于上限只画最近的、点一格定位、触屏先看悬停。"""
        self._group("gsq")

    def test_timeline(self):
        """时间线的近景按现在前后的任务定宽（Issue #49）：高并行短任务放大、长尾不拉宽、暂时没实验取 24 小时（#85）、滞回、拖过不重算、窄屏。"""
        self._group("timeline")

    def test_manage(self):
        """项目的「管理」抽屉（Issue #93）：路由与顶栏按钮、主机与队列按登记分组（已归还、没读到、只显示、下一轮采集后显示）、调度可改（#121）、项目配置可在页面上改（#122）、转义与缺省。"""
        self._group("manage")

    def test_archive(self):
        """项目的归档与恢复（Issue #97）：管理抽屉的「归档」节（按 archive_block 置灰写原因、确认弹窗）、侧栏「已归档 N 个」与已归档的抽屉（恢复弹窗、回执）、转义。"""
        self._group("archive")

    def test_reg(self):
        """搬、移除队列登记与接上原来的项目（Issue #95）：主机页「队列」与抽屉的按钮、能搬去的主机、弹窗、接上卡的排序与默认勾选、转义、file:// 没有按钮。"""
        self._group("reg")

    def test_auth(self):
        """看板账号（Issue #160）：普通用户看不到组内服务器与写按钮、公网入口的管理员看不到平台操作按钮、「我的账号」「管理 → 账号」、会话失效回登录页、登录页。"""
        self._group("auth")

    def test_common(self):
        """第 4 批：悬停提示外壳、租期文字、主机短名、车道名、本机存储只在 common.js 一份（源码上两页同一行，行为上各一条）。"""
        self._group("common")
        self._group("collect")

    def test_mobile_layout_and_overflow_guards(self):
        """移动端防溢出与首屏优先级回归（Issue #354）：全局 overflow-x: clip、.rchip 截断、所有表格包裹 .scroll、核心表格卡片化与主机表首屏顺序。"""
        self._group("mobile")

    def test_help(self):
        """看板两层内嵌使用说明（Issue #456）：问号微提示、#/help 抽屉、路由有效性与普通用户权限隔离。"""
        self._group("help")

    def test_announcements_ui(self):
        """全站公告（Issue #1291）：双页唯一顶栏横幅、多条折叠、三档色与系统横幅不可关、按账号关闭提位、防 XSS、管理抽屉与普通用户零入口泄露。"""
        self._group("announcements")

    def test_auth_scope(self):
        """管理员两层只读排障（Issue #1750 PR-2）：范围开关权限、他人个人机与私有池只读抽屉、他人项目抽屉及缺省数组防回退。"""
        self._group("auth_scope")

    def test_joint_ui(self):
        """同共享盘多算力池联合认领（Issue #1819 PR-4）：去重计数、分段筛选、状态标签、匿名零泄密、单车道撤权提示、纯池创建与英文零汉字。"""
        self._group("joint")

    def test_pool_limit_ui(self):
        """共有池单格任务时长上限（Issue #1847 PR-2）：抽屉 5 档与自定义校验回显、个人池隐藏、池卡四态徽标、排队跳过与阻塞原因、扩池徽标及双语。"""
        self._group("pool_limit")

    def test_per_host_ui(self):
        """清单单机并发上限（Issue #1861 PR-2）：公共 helper、分离展示、调并发浮窗契约、能力提示、窄屏标签裁剪、info 等待态及双语。"""
        self._group("per_host")

    def test_maintenance_ui(self):
        """运维代操作前端闭环（Issue #1843 PR-2）：入口门禁、三步抽屉、联合缩减提示、不确定态禁重试、时间线单点、记录页与双语。"""
        self._group("maintenance")

    def test_home(self):
        """工作台总览时间线模型、分层复用与单轮 KPI 去重缓存（#1624、#1625、#1938）。"""
        self._group("home")

    def test_host(self):
        """个人主机 CPU 软配额口径、无卡 cli_missing 中性态与不重复个人徽章（#1904）。"""
        self._group("host")

    def test_fleet(self):
        """AMD ROCm 主机展示、缺值/缺 CLI/旧卡表与异构池卡型筛选（#1749 PR-2）。"""
        self._group("fleet")

    def test_pages_checks_registered_and_ledger(self):
        """#1938 防漏接与稳定 ID 账本：checks/*.js 全登记、结果分组全认领、无重名且与 ledger.json 双向一致。"""
        from collections import Counter

        checks_dir = Path(HERE, "pages", "checks")
        disk_mods = sorted(p.name for p in checks_dir.glob("*.js") if p.name != "helpers.js")
        check_js = Path(HERE, "pages", "check.js").read_text(encoding="utf-8")
        m_mods = re.search(r"const MODULES\s*=\s*\[(.*?)\];", check_js, re.S)
        self.assertIsNotNone(m_mods, "check.js 缺少 MODULES 列表")
        reg_mods = re.findall(r'"\.\/checks\/([^"]+\.js)"', m_mods.group(1))
        self.assertEqual(len(reg_mods), len(set(reg_mods)), "check.js MODULES 存在重复项")
        self.assertEqual(sorted(reg_mods), disk_mods, "check.js MODULES 与 checks/*.js 不一致")

        src = Path(__file__).read_text(encoding="utf-8")
        claimed = set(re.findall(r"""self\._(?:group|one)\(\s*["']([^"']+)["']""", src))
        actual_counts = Counter(x["g"] for x in self.results)
        self.assertEqual(set(actual_counts), claimed, "check.js 分组与 test_pages.py 认领分组不一致")

        pairs = [(x["g"], x["n"]) for x in self.results]
        dups = [k for k, v in Counter(pairs).items() if v > 1]
        self.assertEqual(dups, [], f"check.js 存在重复 (g, n)：{dups}")

        ledger = json.loads(Path(HERE, "pages", "ledger.json").read_text(encoding="utf-8"))
        tests = ledger["tests"]
        ids = [row["id"] for row in tests]
        self.assertEqual(len(ids), len(set(ids)), "ledger.json 存在重复稳定 ID")
        self.assertEqual(ledger["total"], len(tests))
        legacy_tests = [row for row in tests if row.get("runner", "legacy") == "legacy"]
        vitest_tests = [row for row in tests if row.get("runner") == "vitest"]
        self.assertEqual(len(legacy_tests) + len(vitest_tests), len(tests), "ledger.json 存在未知 runner 值")
        self.assertEqual(len(legacy_tests), len(self.results), "ledger.json legacy 条数与 check.js 不一致")
        all_group_counts = Counter(row["g"] for row in tests)
        expected_groups = {g: c for g, c in sorted(all_group_counts.items())}
        ledger_groups = {g: info["count"] for g, info in sorted(ledger["groups"].items())}
        self.assertEqual(ledger_groups, expected_groups, "ledger.json 分组计数与实际不一致")
        for g, info in ledger["groups"].items():
            self.assertTrue(str(info.get("domain", "")).strip(), f"ledger.json 分组 {g} 缺少 domain 说明")
        ledger_pairs = {(row["g"], row["n"]) for row in legacy_tests}
        actual_pairs = set(pairs)
        self.assertEqual(
            ledger_pairs,
            actual_pairs,
            f"ledger.json legacy 与 check.js 不一致：缺={sorted(actual_pairs - ledger_pairs)[:5]} 多={sorted(ledger_pairs - actual_pairs)[:5]}",
        )
        vitest_ids = {row["id"] for row in vitest_tests}
        found_vitest_ids = set()
        for spec in sorted((Path(ROOT) / "web" / "tests").rglob("*.spec.ts")):
            found_vitest_ids.update(re.findall(r"\[ledger:([a-z0-9_]+:[0-9a-f]{10})\]", spec.read_text(encoding="utf-8")))
        self.assertEqual(
            vitest_ids,
            found_vitest_ids,
            f"ledger.json vitest 与 web/tests 不一致：缺={sorted(vitest_ids - found_vitest_ids)[:5]} 多={sorted(found_vitest_ids - vitest_ids)[:5]}",
        )

    def test_help_source_contract(self):
        """#456 防过时静态契约：页面所有 helpTip(key) 引用与 help.js 字典双向匹配（零死 key、零孤儿 key），且登记进 docs/concepts.md 与 AGENTS.md。"""
        pkg = Path(ROOT, "labmon")
        help_src = (pkg / "overview_js" / "help.js").read_text(encoding="utf-8")
        m = re.search(r"const HELP_TIPS\s*=\s*\{(.*?)\n\};", help_src, re.S)
        self.assertIsNotNone(m, "help.js 缺少 HELP_TIPS 字典定义")
        defined = set(re.findall(r"^\s{2}([a-zA-Z0-9_]+)\s*:\s*\{", m.group(1), re.M))
        self.assertTrue(defined, "HELP_TIPS 不应为空")

        used = self._used_help_tip_keys(pkg)

        dead = sorted(used - defined)
        orphan = sorted(defined - used)
        self.assertEqual(dead, [], f"页面引用了未在 help.js 定义的微提示 key：{dead}")
        self.assertEqual(orphan, [], f"help.js 中存在未被页面引用的孤儿微提示 key：{orphan}")

        self._assert_help_deep_links(pkg, help_src, m.group(1))

        # 校验项目页 page_js/*.js 的 PAGE_HELP_TIPS 双向匹配（零死 key、零孤儿 key，#769）
        pg_files = sorted((pkg / "page_js").glob("*.js"))
        self.assertTrue(pg_files, "labmon/page_js 下没有拆出的脚本")
        page_js = "\n".join(p.read_text(encoding="utf-8") for p in pg_files)
        pm = re.search(r"const PAGE_HELP_TIPS\s*=\s*\{(.*?)\n\};", page_js, re.S)
        self.assertIsNotNone(pm, "page_js 缺少 PAGE_HELP_TIPS 定义")
        p_defined = set(re.findall(r"^\s{2}([a-zA-Z0-9_]+)\s*:\s*\{", pm.group(1), re.M))
        p_used = set(re.findall(r"""\bhelpTip\(\s*["']([a-zA-Z0-9_]+)["']\s*\)""", page_js))
        self.assertEqual(sorted(p_used - p_defined), [], f"page_js 引用了未定义的微提示 key：{sorted(p_used - p_defined)}")
        self.assertEqual(sorted(p_defined - p_used), [], f"page_js 存在未引用的孤儿微提示 key：{sorted(p_defined - p_used)}")

        # 校验全仓所有 DH.help("...") 均命中 HELP_SECTIONS 有效章节（#757）
        sec_ids = set(re.findall(r'^\s+id:\s*"([a-zA-Z0-9_]+)"', help_src, re.M))
        dh_refs = set()
        for p in sorted((pkg / "overview_js").glob("*.js")):
            dh_refs.update(re.findall(r"""\bDH\.help\(\s*["']([a-zA-Z0-9_]+)["']\s*\)""", p.read_text(encoding="utf-8")))
        self.assertEqual(sorted(dh_refs - sec_ids), [], f"DH.help 引用了不存在的帮助章节：{sorted(dh_refs - sec_ids)}")

        # 校验 docs/intro.html 锚点完整且未内联进 overview.html / help.js（#757）
        intro_html = Path(ROOT, "docs", "intro.html").read_text(encoding="utf-8")
        intro_ids = set(re.findall(r'\bid="([^"]+)"', intro_html))
        intro_hrefs = set(re.findall(r'\bhref="#([^"]+)"', intro_html))
        self.assertIn("arch", intro_ids, "docs/intro.html 缺少 #arch 锚点")
        self.assertIn("algo", intro_ids, "docs/intro.html 缺少 #algo 锚点")
        self.assertIn("push-guide", intro_ids, "docs/intro.html 缺少 #push-guide 锚点")
        self.assertIn("colab-guide", intro_ids, "docs/intro.html 缺少 #colab-guide 锚点")
        self.assertEqual(sorted(intro_hrefs - intro_ids), [], f"docs/intro.html 存在死锚点：{sorted(intro_hrefs - intro_ids)}")
        ov_html = (pkg / "overview.html").read_text(encoding="utf-8")
        self.assertNotIn("3 分钟看懂怎么用", ov_html, "overview.html 不得内联 docs/intro.html")
        self.assertNotIn("3 分钟看懂怎么用", help_src, "help.js 不得内联 docs/intro.html")

        concepts = Path(ROOT, "docs", "concepts.md").read_text(encoding="utf-8")
        self.assertIn("overview_js/help.js", concepts, "docs/concepts.md 唯一实现表未登记 overview_js/help.js")
        self.assertIn("helpTip", concepts, "docs/concepts.md 唯一实现表未登记 helpTip")
        agents = Path(ROOT, "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("help.js", agents, "AGENTS.md 审查清单未写入同步核对 help.js 的约束")

    @staticmethod
    def _used_help_tip_keys(pkg):
        used = set()
        for p in sorted((pkg / "overview_js").glob("*.js")):
            if p.name == "help.js":
                continue
            used.update(re.findall(r"""\bhelpTip\(\s*["']([a-zA-Z0-9_]+)["']\s*\)""", p.read_text(encoding="utf-8")))
        web_src = Path(ROOT, "web", "src")
        if web_src.is_dir():
            for p in sorted(web_src.rglob("*")):
                if p.suffix in {".ts", ".vue"}:
                    used.update(re.findall(r"""\bhelpTipHtml\?\.\(\s*["']([a-zA-Z0-9_]+)["']\s*\)""", p.read_text(encoding="utf-8")))
        return used

    def _assert_help_deep_links(self, pkg, help_src, tips):
        # 校验 HELP_TIPS 中的 deep 字段均指向有效的 HELP_DEEP_SPECS，且对应 sec/userSec 章节包含该展开块，
        # 同时校验全仓所有手写 data-help-go + data-help-deep 链接与目标章节匹配，且 help.js 不再跳新标签打开 intro.html（#769）
        dm = re.search(r"const HELP_DEEP_SPECS\s*=\s*\{(.*?)\n\};", help_src, re.S)
        self.assertIsNotNone(dm, "help.js 缺少 HELP_DEEP_SPECS 定义")
        deep_ids = set(re.findall(r"^\s{2}([a-zA-Z0-9_]+)\s*:\s*\{", dm.group(1), re.M))
        used_deeps = set(re.findall(r'\bdeep:\s*"([a-zA-Z0-9_]+)"', tips))
        self.assertEqual(sorted(used_deeps - deep_ids), [], f"HELP_TIPS.deep 引用了不存在的展开规格：{sorted(used_deeps - deep_ids)}")
        sec_deeps = {}
        sm = re.search(r"const HELP_SECTIONS\s*=\s*\[(.*?)\n\];", help_src, re.S)
        self.assertIsNotNone(sm, "help.js 缺少 HELP_SECTIONS 定义")
        for blk in re.split(r"\n  \{\n", sm.group(1)):
            im = re.search(r'^\s+id:\s*"([a-zA-Z0-9_]+)"', blk, re.M)
            if not im:
                continue
            dsm = re.search(r'\bdeeps:\s*\[([^\]]*)\]', blk)
            sec_deeps[im.group(1)] = set(re.findall(r'"([a-zA-Z0-9_]+)"', dsm.group(1))) if dsm else set()
        for tip_blk in re.split(r"\n  (?=[a-zA-Z0-9_]+\s*:\s*\{)", tips):
            km = re.match(r"\s*([a-zA-Z0-9_]+)\s*:\s*\{", tip_blk)
            dkm = re.search(r'\bdeep:\s*"([a-zA-Z0-9_]+)"', tip_blk)
            if not km or not dkm:
                continue
            dk = dkm.group(1)
            for field in ("sec", "userSec"):
                fm = re.search(rf'\b{field}:\s*"([a-zA-Z0-9_]+)"', tip_blk)
                if fm:
                    sid = fm.group(1)
                    self.assertTrue(
                        dk == "full" or dk in sec_deeps.get(sid, set()),
                        f"HELP_TIPS.{km.group(1)}.{field}={sid} 缺少对应的展开块 {dk}",
                    )
        for p in sorted((pkg / "overview_js").glob("*.js")):
            src = p.read_text(encoding="utf-8")
            for sid, dk in re.findall(r'data-help-go="([a-zA-Z0-9_]+)"[^>]*data-help-deep="([a-zA-Z0-9_]+)"', src):
                self.assertIn(sid, sec_deeps, f"{p.name} 的 data-help-go 指向不存在的章节：{sid}")
                self.assertTrue(
                    dk == "full" or dk in sec_deeps[sid],
                    f"{p.name} 的 data-help-go={sid} 缺少展开块 data-help-deep={dk}",
                )
        self.assertNotIn("helpIntroLink", help_src, "help.js 不得再保留跳出独立页面的 helpIntroLink")
        self.assertNotRegex(help_src, r'href="[^"]*intro\.html', "help.js 不得再生成跳去 intro.html 的外链")

    def test_u3b_source_contract(self):
        """#690 U3b / #736 静态源码契约：唯一 aiOnboardPrompt/aiPromptBox、共享盘与 Drive 共用唯一存储组件、无网页直建项目后端写接口。"""
        pkg = Path(ROOT, "labmon")
        js_sources = {p.name: p.read_text(encoding="utf-8") for p in sorted((pkg / "overview_js").glob("*.js"))}
        js_sources["common.js"] = (pkg / "common.js").read_text(encoding="utf-8")

        # 1. aiOnboardPrompt 与 aiPromptBox 全仓唯一定义（不出现第二份实现；#1796 PR-2 起首屏共用的 aiOnboardPrompt 置于 core.js）
        for fn, owner in (("aiOnboardPrompt", "core.js"), ("aiPromptBox", "account.js")):
            defs = [name for name, src in js_sources.items() if re.search(rf"\bfunction\s+{fn}\s*\(", src)]
            self.assertEqual(defs, [owner], f"{fn} 应仅在 overview_js/{owner} 定义一次，实际：{defs}")

        # 1b. activeCliTokens 与 hasActiveCliToken 全仓仅在 common.js 定义，且 home.js/colab.js 不重复手写过期过滤
        for fn in ("activeCliTokens", "hasActiveCliToken"):
            defs = [name for name, src in js_sources.items() if re.search(rf"\bfunction\s+{fn}\s*\(", src)]
            self.assertEqual(defs, ["common.js"], f"{fn} 应仅在 common.js 定义一次，实际：{defs}")
        for name in ("home.js", "colab.js"):
            self.assertNotIn("tk.until == null", js_sources[name], f"{name} 不应手写令牌过期过滤")

        # 2. 统一存储展示组件（storageBar / storageTrendSvg / storageOverviewCard）在 storage.js 唯一定义，共享盘与 Google Drive 共用
        sto = js_sources["storage.js"]
        for fn in ("storageBar", "storageTrendSvg", "storageOverviewCard", "driveOwnerCard", "driveSharedCard", "driveTab", "colabDriveResRow", "colabDriveDrawer"):
            defs = [name for name, src in js_sources.items() if re.search(rf"\bfunction\s+{fn}\s*\(", src)]
            self.assertEqual(defs, ["storage.js"], f"{fn} 应仅在 overview_js/storage.js 定义一次，实际：{defs}")
        self.assertIn("storageOverviewCard(", sto.split("function diskTab()", 1)[1].split("function personDiskLine", 1)[0])
        self.assertIn("storageOverviewCard(", sto.split("function driveOwnerCard", 1)[1].split("function driveSharedCard", 1)[0])
        self.assertIn("storageBar(", sto.split("function diskBar(", 1)[1].split("function diskBarSelf", 1)[0])
        self.assertIn("storageBar(", sto.split("function driveOwnerCard", 1)[1].split("function driveSharedCard", 1)[0])
        self.assertIn("storageTrendSvg(", sto.split("function driveOwnerCard", 1)[1].split("function driveSharedCard", 1)[0])
        self.assertIn("storageTrendSvg(", sto.split("const mini =", 1)[1].splitlines()[0])

        # 3. 严禁新增网页直接建项目的后端写接口
        serve_src = (pkg / "serve.py").read_text(encoding="utf-8")
        self.assertNotRegex(serve_src, r"/project/new|/api/project/create|/api/projects/new")

        # 4. docs/concepts.md 同步登记唯一实现
        concepts = Path(ROOT, "docs", "concepts.md").read_text(encoding="utf-8")
        for tok in ("aiOnboardPrompt", "aiPromptBox", "activeCliTokens", "hasActiveCliToken", "storageBar", "storageTrendSvg", "storageOverviewCard", "driveOwnerCard", "driveTab", "colabDriveResRow", "colabDriveDrawer"):
            self.assertIn(tok, concepts, f"docs/concepts.md 漏登记 {tok}")

    def _colab_view(self, base_snap):
        from labmon import users as U

        ident = U.Ident(name="alice", role="user", scopes=frozenset({"read", "project", "account"}), via="session", key="k1")
        base_snap["my_colab"] = None
        with mock.patch.object(U, "user_hosts", return_value=[]):
            acc = U.access(ident, base_snap)
            viewed = U.view(ident, base_snap, acc)
            me_obj = U.me(ident, "lan")
        return viewed, me_obj

    def _render_colab(self, viewed, me_obj, checks):
        ov_js = self.render_dir / "overview.js"
        snap_f = self.root / "viewed.json"
        me_f = self.root / "me.json"
        snap_f.write_text(json.dumps(viewed, ensure_ascii=False), encoding="utf-8")
        me_f.write_text(json.dumps(me_obj, ensure_ascii=False), encoding="utf-8")
        js_check = r"""
const fs = require("fs");
const {mkCtx, run, leak} = require("./tests/pages/dom.js");
const src = fs.readFileSync(process.argv[1], "utf8");
const snap = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const me = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const C = mkCtx(src, snap, {hash: "#/hosts/colab", filename: "overview.js", me});
run(C, "ACC.at.me = 1; ACC.me = ME; ACC.colabUsageLoad = true; syncColabFromSnap(); render(true);");
const html = C.document.getElementById("view").innerHTML;
if (leak(html)) throw new Error("leak: " + JSON.stringify(leak(html)));
""" + checks
        return _node(["-e", js_check, str(ov_js), str(snap_f), str(me_f)], cwd=ROOT)

    def test_drive_only_colab_upstream_to_frontend_e2e(self):
        """回归（#736 Codex P2）：真实 save_colab(仅 drive) → colab_view → users.view 注入 my_colab → 前端 syncColabFromSnap 与渲染不清空。"""
        from labmon import ephemeral as EP

        now = float(S.NOW)
        EP.save_colab(
            "alice",
            {
                "drive": {
                    "remote": "gdrive",
                    "total_gb": 100.0,
                    "used_gb": 45.5,
                    "trash_gb": 3.5,
                    "free_gb": 54.5,
                    "scan": {
                        "at": now - 120,
                        "scope": "full",
                        "projects": {"proj-a": 20.0},
                        "shared": {"datasets": 5.0},
                        "other_drive_gb": 17.0,
                        "trashed_gb": 3.5,
                    },
                }
            },
            t=now,
        )
        cv = EP.colab_view("alice")
        self.assertIsNotNone(cv, "仅保存 Drive 额度时服务端 colab_view 不得返回 None")
        self.assertEqual(cv["drive"]["used_gb"], 45.5)
        self.assertEqual(EP.colab_sig("alice")[0], "pool")

        viewed, me_obj = self._colab_view(S.overview())
        self.assertIsNotNone(viewed.get("my_colab"), "users.view 必须为仅含 Drive 额度的本人注入 my_colab")
        self.assertEqual(viewed["my_colab"]["drive"]["total_gb"], 100.0)
        self.assertEqual(EP.get_colab("alice")["drive"]["used_gb"], 45.5)

        # 注入真实前端渲染与 syncColabFromSnap()，确认轮询同步后不清空 Drive 摘要并在 #/disk/drive 完整渲染
        r = self._render_colab(viewed, me_obj, r"""
if (!run(C, "ME.colab && ME.colab.drive && ME.colab.drive.used_gb === 45.5")) throw new Error("syncColabFromSnap 清空了 ME.colab.drive");
if (!html.includes('data-colab-drive-row=') || !html.includes("45.5")) {
  throw new Error("Colab 页未渲染真实上游注入的紧凑 Drive 资源行");
}
C.location.hash = "#/disk/drive";
run(C, "render(true)");
const driveHtml = C.document.getElementById("view").innerHTML;
if (!driveHtml.includes("45.5<small> / 100 GiB</small>") || !driveHtml.includes("回收站占用 <b>3.5 GiB</b>")) {
  throw new Error("#/disk/drive 未渲染真实上游注入的 Google Drive 总览卡: " + driveHtml.slice(0, 300));
}
""")
        self.assertEqual(r.returncode, 0, f"真实上游 Drive-only 端到端渲染失败：\n{r.stderr}")

    def test_colab_subscription_upstream_to_frontend_e2e(self):
        """#742：真实 save_colab(subscription + balance) → colab_view → users.view → 前端精确批次与订阅表单交互。"""
        from labmon import ephemeral as EP

        now = float(time.time())
        EP.save_colab("alice", {"subscription": {"grant_day": 15, "monthly_cu": 100.0, "start_date": None, "expiry_mode": "90d"}}, t=now)
        EP.save_colab("alice", {"balance": 145.0, "rate": 2.5}, t=now)
        cv = EP.colab_view("alice")
        self.assertIsNotNone(cv)
        self.assertEqual(cv["subscription"]["grant_day"], 15)
        self.assertEqual(len(cv["lots"]), 2)
        self.assertFalse(cv["pre_open"])

        base_snap = S.overview()
        base_snap["generated"] = now
        viewed, me_obj = self._colab_view(base_snap)
        self.assertIsNotNone(viewed.get("my_colab"))

        r = self._render_colab(viewed, me_obj, r"""
run(C, 'nav("#/colab/cu/colab%3Aalice")');
const cuHtml = C.document.getElementById("drwp").innerHTML;
if (!cuHtml.includes("45 CU") || !cuHtml.includes("100 CU") || !cuHtml.includes("按 FIFO 消耗顺序：")) {
  throw new Error("CU 抽屉未渲染真实上游多期 FIFO 批次明细");
}
run(C, 'nav("#/colab/edit/colab%3Aalice")');
const editHtml = C.document.getElementById("drwp").innerHTML;
if (!editHtml.includes('data-cedf="sub_grant_day"') || !editHtml.includes('value="15"') || !editHtml.includes('value="100"')) {
  throw new Error("编辑 Colab 池抽屉未渲染真实上游月度订阅字段");
}
""")
        self.assertEqual(r.returncode, 0, f"真实上游 Colab 订阅端到端渲染失败：\n{r.stderr}")

    def test_colab_web_adopt_upstream_to_frontend_e2e(self):
        """#1705/#1706：真实心跳→overview_pools_for_user/get_pool_host_view→前端收编→真实路由→重拉确认。"""
        from labmon import agent as AG, colabpool as CLP, users as U
        from tests import fixtures

        now, pid, ep_a, ep_b = float(S.NOW), "colab:alice", "m-s-kkb-usw4a0-3f8a9c1b", "m-s-full-aabbccdd"
        fixtures.Clock(fixed=now).install(self)
        tok = fixtures.make_token("alice", role="user", scopes=("read", "project"))
        ident = U.Ident(name="alice", role="user", scopes=frozenset({"read", "project"}), via="session", key="k1")
        me_obj = U.me(ident, "lan")
        CLP.ensure_pool("alice", t=now)
        CLP.update_pool_config(pid, {"max_concurrent": 2}, who=ident, t=now)
        _, provider = AG.issue_provider_token(pid, "alice", t=now)
        CLP.handle_provider_heartbeat(pid, {"sample_id": "s1", "observed_at": now, "reconciled": True, "sessions_ok": True, "sessions": [
            {"name": "manual-cli-t4", "endpoint": "ep-cli-1", "accel": "T4", "high_mem": False},
            {"name": "?", "endpoint": ep_a, "accel": "L4", "high_mem": True},
            {"name": "?", "endpoint": ep_b, "accel": "T4", "high_mem": False},
        ]}, provider_id=provider["provider_id"], t=now)
        base = {"generated": now, "hosts": [], "projects": [], "ephemeral_ended": [], "colab_invitation_count": 0}
        snap = {**base, "colab_pools": CLP.overview_pools_for_user(ident, snap=base)}
        hv = CLP.get_pool_host_view(pid, who=ident, t=now)
        self.assertEqual([s["source"] for s in hv["manual_sessions"]], ["cli", "web", "web"])
        self.assertEqual([s["name"] for s in hv["adoptable_sessions"]], ["manual-cli-t4"])
        js_before = (
            "const fs=require('fs'),p=JSON.parse(fs.readFileSync(0,'utf8')),{mkCtx,run}=require('./tests/pages/dom.js'),reqs=[];"
            "const f=async(u,o)=>{if(u.endsWith('/adopt'))reqs.push({u,body:JSON.parse(o.body)});return {ok:true,status:200,json:async()=>u.endsWith('/host')?p.hv:p.snap};};"
            "const C=mkCtx(fs.readFileSync(p.ovJs,'utf8'),p.snap,{hash:'#/colab/mine/colab%3Aalice',filename:'overview.js',me:p.me,fetch:f});"
            "const h=C.document.getElementById('view').innerHTML,m=h.match(/(<button[^>]*data-msrc=\"web\"[^>]*data-ep=\"m-s-kkb-usw4a0-3f8a9c1b\"[^>]*>)([\\s\\S]*?<\\/button>)/);"
            "const nms=h.match(/<b class=\"(?:prc-nm|colab-manual-nm)\"[^>]*>[^<]*<\\/b>/g)||[];"
            "if(!m||!h.includes('data-colab-manual-banner=\"colab:alice\"')||!h.includes('网页实例 · 3f8a9c1b')||nms.some(x=>x.includes('>?<')||x.includes('title=\"?\"')))throw new Error('bad web card');"
            "const racks=h.slice(h.indexOf('data-colab-racks=\"colab:alice\"'));"
            "if(racks.includes('data-colab-manual-src'))throw new Error('duplicate manual in racks');"
            "if(!m[2].includes('收编入池')||/data-(sname|hid|iid)=/.test(m[1]))throw new Error('bad btn:'+m[0]);"
            "if(!h.includes('>网页<')||!h.includes('manual-cli-t4'))throw new Error('missing badge or cli');"
            "const ds={};for(const kv of m[1].matchAll(/data-([a-z-]+)=\"([^\"]*)\"/g))ds[kv[1].replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=kv[2];"
            "(async()=>{await run(C,'colabPoolAct('+JSON.stringify(ds.cpAct)+','+JSON.stringify(ds)+')');console.log(JSON.stringify(reqs));})().catch(e=>{console.error(e);process.exit(1);});"
        )
        r1 = self._run_node(js_before, {"ovJs": str(self.render_dir / "overview.js"), "snap": snap, "hv": hv, "me": me_obj})
        self.assertEqual(r1.returncode, 0, r1.stderr)
        reqs = json.loads(r1.stdout)
        self.assertEqual(reqs, [{"u": f"api/colab/pools/{pid}/adopt", "body": {"endpoint": ep_a}}])
        code, _, raw = fixtures.memory_request("/" + reqs[0]["u"], tok, body=reqs[0]["body"])
        res = json.loads(raw)
        self.assertEqual((code, res.get("ok"), res["card"]["attach_by"], res["card"]["adopted"]), (200, True, "endpoint", True))
        CLP.update_pool_config(pid, {"max_concurrent": 1}, who=ident, t=now)
        snap2 = {**base, "colab_pools": CLP.overview_pools_for_user(ident, snap=base)}
        self.assertFalse(next(s for s in CLP.get_pool_host_view(pid, who=ident, t=now)["manual_sessions"] if s["endpoint"] == ep_b)["adoptable"])
        js_after = (
            "const fs=require('fs'),p=JSON.parse(fs.readFileSync(0,'utf8')),{mkCtx}=require('./tests/pages/dom.js');"
            "const h=mkCtx(fs.readFileSync(p.ovJs,'utf8'),p.snap,{hash:'#/colab/mine/colab%3Aalice',filename:'overview.js',me:p.me}).document.getElementById('view').innerHTML;"
            "if((h.match(/data-colab-manual-src=\"web\"[\\s\\S]*?<\\/button>/g)||[]).some(x=>x.includes('3f8a9c1b')))throw new Error('adopted still manual');"
            "const warm=(h.split('<div class=\"prc\"').slice(1).find(x=>x.includes('网页实例 · 3f8a9c1b'))||'');"
            "const full=h.match(/<button[^>]*data-ep=\"m-s-full-aabbccdd\"[^>]*>/);"
            "if(!warm||!warm.includes('>网页<')||warm.includes('data-colab-manual-src'))throw new Error('warm web card missing badge');"
            "if(!full||!full[0].includes('disabled')||!h.includes('已满额，暂不可收编'))throw new Error('full not disabled');"
        )
        r2 = self._run_node(js_after, {"ovJs": str(self.render_dir / "overview.js"), "snap": snap2, "me": me_obj})
        self.assertEqual(r2.returncode, 0, r2.stderr)

    def test_colab_web_guide_and_manual_stop_upstream_e2e(self):
        """#1675：真实心跳与排队→池主/成员视角投影→前端渲染警示与引导→真实 /manual/stop 鉴权与回执。"""
        from labmon import agent as AG, colabpool as CLP, projects as PJ, users as U
        from tests import fixtures
        from tests.test_colab_host import _heartbeat_and_tick
        t0, now, pid, ep = float(S.NOW), float(S.NOW) + 1260.0, "colab:alice", "m-s-down-11223344"
        fixtures.Clock(fixed=t0).install(self)
        fixtures.add_account("admin", "admin", t=t0)
        a_tok = fixtures.make_token("alice", role="user", scopes=("read", "project"))
        b_tok = fixtures.make_token("bob", role="user", scopes=("read", "project"))
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "项目 A"\n', owner="alice")
        alice = U.Ident(name="alice", role="user", scopes=frozenset({"read", "project", U.ACCOUNT}), via="session", key="ka")
        bob = U.Ident(name="bob", role="user", scopes=frozenset({"read", "project", U.ACCOUNT}), via="session", key="kb")
        CLP.ensure_pool("alice", t=t0)
        CLP.update_pool_config(pid, {"max_concurrent": 2}, who=alice, t=t0)
        CLP.update_colab_grab_settings(pid, {"targets": [{"accel": "A100", "high_mem": False}]}, who=alice, t=t0)
        CLP.accept_invite(pid, CLP.add_member(pid, "bob", who=alice, t=t0)["invite_id"], who=bob, google_email="bob@example.com", t=t0)
        _, provider = AG.issue_provider_token(pid, "alice", t=t0)
        CLP.queue_new(alice, "proj-a", pid, "jobs.txt", t=t0)
        CLP.queue_add(alice, "proj-a", pid, "jobs.txt", ["j1 | echo ok # gpu=A100"], t=t0)
        hb = lambda sid, obs, sess, seq=1: _heartbeat_and_tick(pid, {"sample_id": sid, "boot_id": "b1", "sample_seq": seq, "observed_at": obs, "reconciled": True, "sessions_ok": True, "sessions_complete": True, "sessions": sess, "balance": 100.0}, provider_id=provider["provider_id"], t=obs)
        hb("s0", t0, [], 1)
        CLP.handle_grab_new_result(pid, CLP.get_pool(pid)["provider_state"]["grab"]["tasks"][0]["attempt"]["op_id"], {"ok": False, "http_code": 412}, t=t0 + 1)
        fixtures.Clock(fixed=now).install(self)
        hb("s1", now, [], 2)
        base = {"generated": now, "hosts": [], "projects": [], "ephemeral_ended": [], "colab_invitation_count": 0, "colors": {"proj-a": "#2563eb"}}
        o_guide = next(p for p in CLP.overview_pools_for_user(alice, snap=base) if p["pool_id"] == pid)["grab_progress"]["web_guide"]
        self.assertEqual((o_guide["active"], o_guide["targets_text"]), (True, "A100"))
        self.assertNotIn("web_guide", next(p for p in CLP.overview_pools_for_user(bob, snap=base) if p["pool_id"] == pid)["grab_progress"])
        CLP.handle_grab_new_result(pid, CLP.get_pool(pid)["provider_state"]["grab"]["tasks"][0]["attempt"]["op_id"], {"ok": False, "http_code": 412}, t=now)
        hb("s2", now, [{"name": "?", "endpoint": ep, "accel": "T4", "high_mem": False}], 3)
        snap_o = {**base, "colab_pools": [next(p for p in CLP.overview_pools_for_user(alice, snap=base) if p["pool_id"] == pid)]}
        snap_m = {**base, "colab_pools": [next(p for p in CLP.overview_pools_for_user(bob, snap=base) if p["pool_id"] == pid)]}
        self.assertEqual((snap_o["colab_pools"][0]["manual_sessions"][0]["queue_match"], snap_o["colab_pools"][0]["manual_sessions"][0]["stoppable"]), (False, True))
        self.assertNotIn("stoppable", snap_m["colab_pools"][0]["manual_sessions"][0])
        js = (
            "const fs=require('fs'),p=JSON.parse(fs.readFileSync(0,'utf8')),{mkCtx,run}=require('./tests/pages/dom.js'),reqs=[];"
            "const f=async(u,o)=>{if(u.endsWith('/manual/stop'))reqs.push({u,body:JSON.parse(o.body)});return {ok:true,status:200,json:async()=>({ok:true,pending:true,msg:'正在停止手工实例'})};};"
            "const C=mkCtx(fs.readFileSync(p.ovJs,'utf8'),p.snapO,{hash:'#/colab/mine/colab%3Aalice',filename:'overview.js',me:p.meO,fetch:f});"
            "const h=C.document.getElementById('view').innerHTML,ad=h.match(/<button[^>]*data-cp-act=\"adopt\"[^>]*data-ep=\"m-s-down-11223344\"[^>]*>/);"
            "if(!h.includes('与排队所需 A100 不匹配')||!h.includes('停止实例')||!h.includes('danger')||!ad||ad[0].includes(' pri'))throw new Error('owner mismatch ui');"
            "const hm=mkCtx(fs.readFileSync(p.ovJs,'utf8'),p.snapM,{hash:'#/colab/shared/colab%3Aalice',filename:'overview.js',me:p.meM}).document.getElementById('view').innerHTML;"
            "if(hm.includes('manual-stop-ask')||hm.includes('data-colab-web-guide'))throw new Error('member leaked owner controls');"
            "(async()=>{await run(C,'colabPoolAct(\"manual-stop-ask\",{cpid:\"colab:alice\",msrc:\"web\",ep:\"m-s-down-11223344\"})');"
            "if(!C.document.getElementById('view').innerHTML.includes('确认停掉此手工实例？'))throw new Error('missing inline confirm');"
            "await run(C,'colabPoolAct(\"manual-stop-go\",{cpid:\"colab:alice\",msrc:\"web\",ep:\"m-s-down-11223344\"})');"
            "console.log(JSON.stringify(reqs));})().catch(e=>{console.error(e);process.exit(1);});"
        )
        r = self._run_node(js, {"ovJs": str(self.render_dir / "overview.js"), "snapO": snap_o, "snapM": snap_m, "meO": U.me(alice, "lan"), "meM": U.me(bob, "lan")})
        self.assertEqual(r.returncode, 0, r.stderr)
        reqs = json.loads(r.stdout)
        self.assertEqual(reqs, [{"u": f"api/colab/pools/{pid}/manual/stop", "body": {"endpoint": ep}}])
        self.assertEqual(fixtures.memory_request("/" + reqs[0]["u"], b_tok, body=reqs[0]["body"])[0], 403)
        code, _, raw = fixtures.memory_request("/" + reqs[0]["u"], a_tok, body=reqs[0]["body"])
        self.assertEqual((code, json.loads(raw).get("pending")), (200, True))
        snap_p = {**base, "colab_pools": [next(p for p in CLP.overview_pools_for_user(alice, snap=base) if p["pool_id"] == pid)]}
        self.assertEqual((snap_p["colab_pools"][0]["manual_sessions"][0]["stop_pending"], snap_p["colab_pools"][0]["manual_sessions"][0]["stoppable"]), (True, False))
        self.assertNotIn("stop_pending", next(p for p in CLP.overview_pools_for_user(bob, snap=base) if p["pool_id"] == pid)["manual_sessions"][0])
        js_p = "const fs=require('fs'),p=JSON.parse(fs.readFileSync(0,'utf8')),{mkCtx}=require('./tests/pages/dom.js');const h=mkCtx(fs.readFileSync(p.ovJs,'utf8'),p.snap,{hash:'#/colab/mine/colab%3Aalice',filename:'overview.js',me:p.me}).document.getElementById('view').innerHTML;const ad=h.match(/<button[^>]*data-cp-act=\"adopt\"[^>]*>/);if(!h.includes('停止中…')||!ad||!ad[0].includes('disabled'))throw new Error('pending ui');"
        self.assertEqual(self._run_node(js_p, {"ovJs": str(self.render_dir / "overview.js"), "snap": snap_p, "me": U.me(alice, "lan")}).returncode, 0)

    def test_overview_profiles_snapshot_contract(self):
        """#690 U2 + S5：全档案快照覆盖 CAP_PROFILES 全部 10 类主机，且各工作台快照主机均带合法 caps 与 tags。"""
        from labmon import caps as CP
        from labmon import config as CF

        order_idx = {k: i for i, k in enumerate(CP.TAG_ORDER)}
        ovp = S.overview_profiles()
        by_id = {h["id"]: h for h in ovp["hosts"]}
        self.assertEqual(len(ovp["hosts"]), len(CP.CAP_PROFILES), "overview_profiles 必须覆盖全部 CAP_PROFILES 档案")
        for pname, prof in CP.CAP_PROFILES.items():
            hid = prof.cfg["id"]
            self.assertIn(hid, by_id, f"overview_profiles 缺少档案 {pname}（{hid}）")
            h = by_id[hid]
            cfg = dict(prof.cfg)
            if not cfg.get("ephemeral"):
                cfg = CF.host_defaults(cfg)
            expected = CP.host_caps(cfg, pool_map=prof.pool_map)
            with self.subTest(profile=pname):
                self.assertEqual(h.get("caps"), CP.caps_to_dict(expected))
                self.assertEqual(CP.caps_of_entry(h, pool_map=prof.pool_map), expected)
                tags = h.get("tags")
                self.assertIsInstance(tags, list)
                self.assertLessEqual(len(tags), CP.MAX_HOST_TAGS)
                ks = [tg["k"] for tg in tags]
                self.assertEqual(ks, sorted(ks, key=lambda k: order_idx[k]))
                for tg in tags:
                    self.assertTrue(tg["text"].strip())
                    self.assertTrue(tg["tip"].strip())
                if pname == "scm_self":
                    self.assertEqual(tags, [])

        for snap_name, fn in (("overview", S.overview), ("overview_sparse", S.overview_sparse), ("overview_ephemeral", S.overview_ephemeral)):
            snap = fn()
            for h in snap["hosts"]:
                with self.subTest(snap=snap_name, host=h["id"]):
                    self.assertIsInstance(h.get("caps"), dict)
                    self.assertIsInstance(h.get("tags"), list)
                    self.assertLessEqual(len(h["tags"]), CP.MAX_HOST_TAGS)
                    self.assertEqual(CP.caps_from_dict(h["caps"]), CP.caps_of_entry(h))

    def test_custom_hosts_work_disk_quota_warn_upstream(self):
        """#775 真实上游集成断言：由 disk.host_work_disk() 构造 95/100 GiB 软配额预警（磁盘剩 500 GiB），验证 #/hosts/custom 摘要与告警正文一致。"""
        from labmon import caps as CP, collect, disk as DK
        from tests.pages import snapshots as SN
        gib = 1024 ** 3
        hcfg = {
            "id": "ext-up-1", "label": "EXT-UP1", "standalone": True, "transport": "agent",
            "owner": "alice", "data_root": "/data/work", "disk_warn_gb": 20, "disk_stop_gb": 10, "disk_quota_gb": 100,
        }
        entry = {
            "id": "ext-up-1", "label": "EXT-UP1", "worker_up": True, "standalone": True, "transport": "agent",
            "owner": "alice", "data_root": "/data/work", "log": [],
            "status": {
                "t": SN.NOW, "running": [], "waiting": [], "queues": [],
                "info": {"nproc": 8, "gpus": [], "disk": [{"path": "/data/work", "total": 600.0, "free": 500.0}]},
                "storage": {"work": {"root": "/data/work", "b": 95 * gib, "projects": {"proj-a": {"b": 95 * gib}}, "dirs": []}},
            },
        }
        wd = DK.host_work_disk(entry, hcfg, t=SN.NOW)
        self.assertIsNotNone(wd)
        self.assertFalse(wd["low"])
        self.assertTrue(wd["quota_warn"])
        entry["work_disk"] = wd
        c = CP.caps_of_entry(entry)
        entry["caps"] = CP.caps_to_dict(c)
        entry["tags"] = CP.host_tags(c, runtime=CP.host_runtime(entry))
        ov = SN.overview()
        ov["hosts"] = [entry]
        src = collect.render_offline("overview.html", ov)
        js = (
            "const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');\n"
            "const payload=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "const m=payload.html.match(/<script>([\\s\\S]*)<\\/script>/);\n"
            "const w=mkCtx(m[1], payload.ov, {hash: '#/hosts/custom', filename: 'overview.js'});\n"
            "const out=w.document.getElementById('view').innerHTML;\n"
            "const st=run(w, 'workDiskAlertState(D.hosts[0])');\n"
            "console.log(JSON.stringify({st, hasWarn: out.includes('1 台接近软配额'), hasCls: out.includes('class=\"fs warn\"'), hasAlert: out.includes('接近软配额 100 GiB')}));\n"
        )
        p = self._run_node(js, {"html": src, "ov": ov})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        self.assertEqual(res["st"]["kind"], "quota")
        self.assertEqual(res["st"]["level"], "warn")
        self.assertTrue(res["hasWarn"], res)
        self.assertTrue(res["hasCls"], res)
        self.assertTrue(res["hasAlert"], res)

    def test_disk_public_dirs_upstream_to_frontend_e2e(self):
        """#912 真实上游集成断言：disk.absorb + disk.update（含自定义 worker_home）→ 前端 #/disk 公共徽章、独立色、diskBar 图例与抽屉拆出选项。"""
        from labmon import collect, disk as DK
        from labmon.state import save_json
        from tests.pages import snapshots as SN
        gib = 1024 ** 3
        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hosts.toml"
            hf.write_text(
                '[[hosts]]\nid = "h1"\nssh = "u@192.0.2.10"\ndata_root = "/r/alice"\nshared = ["/r"]\nworker_home = "/r/sys_wk"\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"LABMON_STATE": td, "LABMON_HOSTS": str(hf)}):
                (Path(td) / "overview" / "fleet").mkdir(parents=True, exist_ok=True)
                save_json(Path(td) / "overview" / "fleet" / "people.json", {"ALICE": {}})
                u = lambda gb: {"b": int(gb * gib), "n": 5, "m": SN.NOW - 600, "age": [int(gb * gib), 0, 0, 0, 0], "t": SN.NOW - 300, "s": 2}
                ix = {
                    "root": "/r", "host": "h1", "t": SN.NOW, "listed": SN.NOW, "split": [],
                    "units": {
                        "/r/alice/exp": u(60),
                        "/r/weights/m1": u(30),
                        "/r/datasets/d1": u(20),
                        "/r/envs/e1": u(10),
                        "/r/sys_wk/hosts": u(2),
                        "/r/unclaimed/x": u(5),
                    },
                }
                DK.absorb("1\n" + json.dumps(ix), SN.NOW)
                hosts = [{"id": "h1", "status": {"t": SN.NOW, "info": {"disk": [{"path": "/r/alice", "free": 500, "total": 1000}]}}}]
                dv, _ = DK.update(hosts, SN.NOW, {"servers": [], "disk": {}})
        ov = SN.overview()
        ov["disk"] = dv
        src = collect.render_offline("overview.html", ov)
        js = (
            "const fs=require('fs'), vm=require('vm'), {mkCtx, run}=require('./tests/pages/dom.js');\n"
            "const payload=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "const m=payload.html.match(/<script>([\\s\\S]*)<\\/script>/);\n"
            "const w=mkCtx(m[1], payload.ov, {hash: '#/disk', filename: 'overview.js'});\n"
            "new vm.Script(fs.readFileSync('labmon/web_dist/v2-runtime.js','utf8'),{filename:'v2-runtime.js'}).runInContext(w);\n"
            "new vm.Script(fs.readFileSync('labmon/web_dist/v2-disk.js','utf8'),{filename:'v2-disk.js'}).runInContext(w);\n"
            "const out=run(w, 'render(true); document.getElementById(\"view\").innerHTML');\n"
            "(async()=>{run(w, 'STG_TM_VIEW=\"table\"; render(false);'); await Promise.resolve(); await Promise.resolve();\n"
            "const tbl=w.document.getElementById('view').innerHTML;\n"
            "const bar=run(w, 'diskBar(D.disk)');\n"
            "const drw=run(w, 'FDK={manage:true}; POP={k:\"menu:fm:dkown:sys_wk\",id:\"\"}; diskOwner(\"公共\", true)');\n"
            "console.log(JSON.stringify({\n"
            "  hasBadge: out.includes('class=\"badge b-pub nw\"') && out.includes('>公共资源</span>') && tbl.includes('class=\"badge b-pub nw\"'),\n"
            "  hasSysWk: tbl.includes('sys_wk/'),\n"
            "  hasPubColor: out.includes('background:var(--pub)') && bar.includes('background:var(--pub)'),\n"
            "  hasLegendMatch: /<i class=\"dot\\s*\" style=\"background:var\\(--pub\\)\"><\\/i>公共 /.test(bar),\n"
            "  hasUnclaimedGray: (out.includes('>unclaimed</b>') && tbl.includes('<b>unclaimed</b>')) && out.includes('background:var(--muted)'),\n"
            "  hasSplitOpt: drw.includes('data-fmopt=\"dkown:sys_wk\" data-fmval=\"sys_wk\"') && drw.includes('单独列出（sys_wk/）') && drw.includes('data-fmopt=\"dkown:sys_wk\" data-fmval=\"\"') && drw.includes('默认（公共）') && !drw.includes('<select'),\n"
            "}));})().catch(e=>{console.error(e);process.exit(1);});\n"
        )
        p = self._run_node(js, {"html": src, "ov": ov})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, val in res.items():
            self.assertTrue(val, f"{k} 失败：{res}")

    def test_disk_public_readonly_user_upstream_to_frontend_e2e(self):
        """#938 真实上游集成断言：disk.update -> users.view -> api.disk_query -> overview.html（普通用户无系统杂项/管理按钮/敏感路径）。"""
        from labmon import api as API, collect, disk as DK, users as U
        from labmon.state import save_json
        from tests.pages import snapshots as SN
        gib = 2 ** 30
        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hosts.toml"
            hf.write_text('[[hosts]]\nid = "h1"\nssh = "u@192.0.2.10"\ndata_root = "/r/alice"\nshared = ["/r"]\nworker_home = "/r/labmon"\n', encoding="utf-8")
            with mock.patch.dict(os.environ, {"LABMON_STATE": td, "LABMON_HOSTS": str(hf)}):
                (Path(td) / "overview" / "fleet").mkdir(parents=True, exist_ok=True)
                save_json(Path(td) / "overview" / "fleet" / "people.json", {"ALICE": {}, "BOB": {}})
                u = lambda gb, top=None: {"b": int(gb * gib), "n": 5, "m": SN.NOW - 600, "age": [int(gb * gib), 0, 0, 0, 0], "t": SN.NOW - 300, "s": 2, "top": top or []}
                ix = {"root": "/r", "host": "h1", "t": SN.NOW, "listed": SN.NOW, "split": [], "units": {
                    "/r/alice/exp": u(100), "/r/bob/secret": u(200), "/r/stray/x": u(20),
                    "/r/datasets/coco": u(60, [["train.tar", 50 * gib, SN.NOW]]),
                    "/r/labmon/hosts": u(10, [["secret-h9", 8 * gib, SN.NOW]]),
                }}
                DK.absorb("1\n" + json.dumps(ix), SN.NOW)
                dv, _ = DK.update([{"id": "h1", "status": {"t": SN.NOW, "info": {"disk": [{"path": "/r/alice", "free": 500, "total": 1000}]}}}], SN.NOW, {"servers": [], "disk": {}})
                raw_ov = {**SN.overview(), "disk": dv}
                alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k")
                carol = U.Ident("carol", "user", frozenset({"read", "project"}), "session", "k")
                with mock.patch.object(U, "person_of", side_effect=lambda n: ("ALICE", None) if n == "alice" else (None, None)):
                    ov_u = U.view(alice, raw_ov, U.Access(set(), set(), set()), lite=False)
                    ov_no_me = U.view(carol, raw_ov, U.Access(set(), set(), set()), lite=False)
                    pub_u = API.disk_query(alice, raw_ov, {}, public=True)
                    tree_root = API.disk_query(alice, raw_ov, {}, public=False)
                    pub_c = API.disk_query(carol, raw_ov, {}, public=True)
        self.assertFalse(any(c["kind"] == "misc" for c in tree_root["children"]), tree_root["children"])
        src = collect.render_offline("overview.html", ov_u)
        me_u = {"name": "alice", "role": "user", "admin": False, "ops": False, "write": True, "own": [], "hosts": [], "entry": "lan"}
        js = (
            "const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');\n"
            "const p=JSON.parse(fs.readFileSync(0,'utf8')), m=p.html.match(/<script>([\\s\\S]*)<\\/script>/);\n"
            "const mk=async(ov, me, pub, tr)=>{ const w=mkCtx(m[1], ov, {hash:'#/disk', filename:'overview.js', me, fetch:u=>{\n"
            "  const s=String(u), b=s.includes('api/disk/public')?pub:s.includes('api/disk/tree')?tr:{};\n"
            "  return Promise.resolve({ok:true,status:200,headers:{get:()=>null},json:async()=>b});}});\n"
            "  await run(w, 'Promise.all([loadDiskPublic(\"@shared\",{force:true}),loadDiskTree(\"@shared\",\"\",{force:true})])');\n"
            "  run(w, 'render(false);'); return w.document.getElementById('view').innerHTML; };\n"
            "(async()=>{ const h1=await mk(p.ov_u,p.me,p.pub_u,p.tr), h2=await mk(p.ov_no_me,{...p.me,name:'carol'},p.pub_c,p.tr);\n"
            "  console.log(JSON.stringify({hasPubSeg:h1.includes('background:var(--pub)')&&h1.includes('公共资源 70.0 GiB'),"
            "    hasOtherDeduct:h1.includes('其他已用 330 GiB'),hasPubCard:h1.includes('data-stg-pub=\"1\"')&&!h1.includes('data-fold=\"diskPublic\"')&&!/复制引用|data-copy=/.test(h1.slice(h1.indexOf('data-stg-pub=\"1\"'),h1.indexOf('data-stg-tm=\"1\"'))),"
            "    hasPubUnits:h1.includes('datasets/coco')&&!h1.includes('data-fold=\"diskMisc\"'),"
            "    noManage:!h1.includes('data-dkown')&&!h1.includes('id=\"dklim\"')&&!h1.includes('data-fop'),"
            "    noLeak:!h1.includes('secret-h9')&&!h1.includes('BOB')&&!h1.includes('stray')&&!h1.includes('<code>labmon</code>'),"
            "    noMeStillPub:h2.includes('共享盘上暂无本人目录')&&h2.includes('公共资源 70.0 GiB')&&h2.includes('其他已用 430 GiB')&&!h2.includes('本人（公共）')})); })();\n"
        )
        p = self._run_node(js, {"html": src, "ov_u": ov_u, "ov_no_me": ov_no_me, "me": me_u, "pub_u": pub_u, "pub_c": pub_c, "tr": tree_root})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, val in res.items():
            self.assertTrue(val, f"{k} 失败：{res}")

    def test_disk_external_mounts_and_links_render(self):
        """外挂盘余量行、公共资源外链卡片与树表外链子项提示回归（#1485）。"""
        from labmon import api as A, collect as C
        from tests.pages import preview, snapshots as SN
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            snap = SN.overview()
            preview._write_disk_assets(out, snap, is_adm=True)
            store = json.loads((out / "api/disk/domains_data.json").read_text(encoding="utf-8"))
            entry = store["map"]["local:gpu-ext"]
            pub_res = A.disk_query_result({"domain": "local:gpu-ext", "sort": "size"}, True, lambda: [entry])
            tr_res = A.disk_query_result({"domain": "local:gpu-ext", "depth": "3", "sort": "size"}, False, lambda: [entry])
            src = C.render_offline("overview.html", snap)
            me = {"name": "boss", "role": "admin", "admin": True, "ops": True, "write": True, "own": [], "hosts": [], "entry": "lan"}
            js = (
                "const fs=require('fs'),{mkCtx,run}=require('./tests/pages/dom.js');\n"
                "const p=JSON.parse(fs.readFileSync(0,'utf8')),m=p.html.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
                "const w=mkCtx(m[1],p.snap,{hash:'#/disk',filename:'overview.js',me:p.me,fetch:u=>{\n"
                "  const s=String(u),b=s.includes('api/disk/public')?p.pub:s.includes('api/disk/tree')?p.tr:{};\n"
                "  return Promise.resolve({ok:true,status:200,headers:{get:()=>null},json:async()=>b});}});\n"
                "(async()=>{\n"
                "  const sharedH=run(w,'diskTab()');\n"
                "  run(w,'diskSelectDomain(\"local:gpu-ext\");');\n"
                "  await run(w,'Promise.all([loadDiskPublic(\"local:gpu-ext\",{force:true}),loadDiskTree(\"local:gpu-ext\",\"\",{depth:3,force:true})])');\n"
                "  const pubNode=p.tr.children.find(c=>c.kind==='public');\n"
                "  const dsNode=p.tr.descendants[pubNode.node_id].children.find(c=>c.name==='datasets');\n"
                "  const prjRoot=p.tr.children.find(c=>c.kind==='person'&&c.owner==='alice');\n"
                "  const prjA=p.tr.descendants[prjRoot.node_id].children.find(c=>c.kind==='project'&&c.name==='orbit');\n"
                "  run(w,`STG_TM_OPEN.add(${JSON.stringify(pubNode.node_id)});STG_TM_OPEN.add(${JSON.stringify(dsNode.node_id)});STG_TM_OPEN.add(${JSON.stringify(prjRoot.node_id)});STG_TM_OPEN.add(${JSON.stringify(prjA.node_id)});`);\n"
                "  const cache=p.tr.descendants[prjA.node_id].children.find(c=>c.name==='.tmp 缓存');\n"
                "  const badge=(b,days)=>{Object.assign(cache,{b,m:p.snap.generated-days*86400});\n"
                "    return run(w,'diskTab()').includes('待核查');};\n"
                "  const limit=20*1024**3;\n"
                "  const cacheOk=badge(limit,1)&&badge(1,15)&&!badge(0,15)&&!badge(limit-1,14)&&!badge(1,1);\n"
                "  const locH=run(w,'diskTab()');\n"
                "  const extEnv=run(w,'diskPubEnvPillHtml({name:\"env-ext\",relative_path:\"envs/env-ext\",b:2*1024**3,external:true},\"local:gpu-ext\",[],false,\"\")');\n"
                "  const pubSec=locH.slice(locH.indexOf('data-stg-pub=\"1\"'),locH.indexOf('data-stg-tm=\"1\"'));\n"
                "  const tmSec=locH.slice(locH.indexOf('data-stg-tm=\"1\"'));\n"
                "  console.log(JSON.stringify({\n"
                "    noExtOnShared:!sharedH.includes('data-stg-ext-mounts=\"1\"'),\n"
                "    extRow:locH.includes('data-stg-ext-mounts=\"1\"')&&locH.includes('/mnt/ext')&&locH.includes('3.4 TiB')&&locH.includes('5.5 TiB')&&locH.includes('剩 2.1 TiB'),\n"
                "    pubBadge:pubSec.includes('corpus-ext')&&pubSec.includes('90.0 GiB')&&pubSec.includes('stg-ext-badge')&&pubSec.includes('符号链接指向外挂盘，不计入当前工作盘配额')&&!/复制引用|data-copy=/.test(pubSec),\n"
                "    envBadge:extEnv.includes('env-ext')&&extEnv.includes('2.0 GiB')&&extEnv.includes('stg-ext-badge'),\n"
                "    treeExt:tmSec.includes('corpus-ext')&&tmSec.includes('0 B')&&tmSec.includes('位于外挂盘，不占本盘空间，实际大小见上方公共资源'),\n"
                "    tmpMerged:cacheOk&&tmSec.includes('.tmp 缓存')&&tmSec.includes('.tmp 临时'),\n"
                "    localNoBadge:!pubSec.slice(pubSec.indexOf('data-stg-res=\"datasets/local-cache\"'),pubSec.indexOf('</article>',pubSec.indexOf('data-stg-res=\"datasets/local-cache\"'))).includes('stg-ext-badge')\n"
                "  }));\n"
                "})();\n"
            )
            p = self._run_node(js, {"html": src, "snap": snap, "me": me, "pub": pub_res, "tr": tr_res})
            self.assertEqual(p.returncode, 0, p.stderr)
            res = json.loads(p.stdout.strip())
            self.assertTrue(all(res.values()), f"外挂盘渲染断言失败：{res}")

    def test_disk_public_symlink_and_meta_filter_render(self):
        """公共资源画廊同盘软链显示「软链」标签而非 0 B，且说明/清单元文件不出现（#1489）。"""
        from labmon import collect as C
        from tests.pages import snapshots as SN
        snap = SN.overview()
        src = C.render_offline("overview.html", snap)
        pub_res = {
            "resources": snap["disk"]["public_resources"],
            "total": len(snap["disk"]["public_resources"]),
            "category_counts": {"datasets": 1, "weights": 1, "envs": 2},
            "remaining_count": 0,
        }
        js = (
            "const fs=require('fs'),{mkCtx,run}=require('./tests/pages/dom.js');\n"
            "const p=JSON.parse(fs.readFileSync(0,'utf8')),m=p.html.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const w=mkCtx(m[1],p.snap,{hash:'#/disk',filename:'overview.js',me:{name:'boss',role:'admin',admin:true,ops:true,write:true,own:[],hosts:[],entry:'lan'},fetch:()=>\n"
            "  Promise.resolve({ok:true,status:200,headers:{get:()=>null},json:async()=>p.pub})});\n"
            "(async()=>{\n"
            "  await run(w,'loadDiskPublic(\"@shared\",{force:true})');\n"
            "  const pubSec=run(w,'diskPublicSection(D.disk,\"@shared\")');\n"
            "  const pillS=pubSec.indexOf('data-stg-res=\"envs/pt24-link\"'),pillE=pubSec.indexOf('</div>',pillS);\n"
            "  const pill=pubSec.slice(pillS,pillE);\n"
            "  const symDs=run(w,'diskPubTileHtml({name:\"ds-alias\",relative_path:\"datasets/ds-alias\",b:0,symlink:true},\"datasets\",\"@shared\",100,[],false,\"\")');\n"
            "  console.log(JSON.stringify({\n"
            "    envSymBadge:pill.includes('stg-sym-badge')&&pill.includes('>软链<')&&pill.includes('指向同盘已有路径，空间已计入原目录，不重复统计'),\n"
            "    envNoZero:!pill.includes('0 B'),\n"
            "    dsSymBadge:symDs.includes('stg-sym-badge')&&symDs.includes('>软链<')&&!symDs.includes('0 B'),\n"
            "    noMeta:!pubSec.includes('README.md')&&!pubSec.includes('MANIFEST.json'),\n"
            "    noCopy:!/复制引用|data-copy=/.test(pubSec)\n"
            "  }));\n"
            "})();\n"
        )
        p = self._run_node(js, {"html": src, "snap": snap, "pub": pub_res})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        self.assertTrue(all(res.values()), f"公共资源软链渲染断言失败：{res}")

    def _local_disk_page_payload(self, dom_id: str):
        from labmon import api as A, collect as C
        from tests.pages import preview, snapshots as SN
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            snap = SN.overview()
            preview._write_disk_assets(out, snap, is_adm=True)
            entry = json.loads((out / "api/disk/domains_data.json").read_text(encoding="utf-8"))["map"][dom_id]
            pub = A.disk_query_result({"domain": dom_id, "sort": "size"}, True, lambda: [entry])
            tr = A.disk_query_result({"domain": dom_id, "depth": "3", "sort": "size"}, False, lambda: [entry])
            me = {"name": "boss", "role": "admin", "admin": True, "ops": True, "write": True, "own": [], "hosts": [], "entry": "lan"}
            return {"html": C.render_offline("overview.html", snap), "snap": snap, "me": me, "pub": pub, "tr": tr}

    def test_local_public_person_tree_and_treemap_excludes_ext(self):
        """公共固定机按人展示、人员配色继承、纯外挂盘保留与 Treemap 严排外链（#1487）。"""
        payload = self._local_disk_page_payload("local:gpu-ext")
        js = (
            "const fs=require('fs'),{mkCtx,run}=require('./tests/pages/dom.js');\n"
            "const p=JSON.parse(fs.readFileSync(0,'utf8')),m=p.html.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const w=mkCtx(m[1],p.snap,{hash:'#/disk',filename:'overview.js',me:p.me,fetch:u=>{\n"
            "  const s=String(u),b=s.includes('api/disk/public')?p.pub:s.includes('api/disk/tree')?p.tr:{};\n"
            "  return Promise.resolve({ok:true,status:200,headers:{get:()=>null},json:async()=>b});}});\n"
            "(async()=>{\n"
            "  const byOwner=o=>p.tr.children.find(c=>c.kind==='person'&&c.owner===o);\n"
            "  const alice=byOwner('alice'),bob=byOwner('bob'),carol=byOwner('carol');\n"
            "  p.tr.descendants[alice.node_id].children.push({node_id:'n_ext_other',name:'其余外链',kind:'other',external:true,partial:true,b:2*1024**3,has_children:false,coverage:'partial'});\n"
            "  run(w,'diskSelectDomain(\"local:gpu-ext\");');\n"
            "  await run(w,'Promise.all([loadDiskPublic(\"local:gpu-ext\",{force:true}),loadDiskTree(\"local:gpu-ext\",\"\",{depth:3,force:true})])');\n"
            "  run(w,`STG_TM_OPEN.add(${JSON.stringify(alice.node_id)});STG_TM_OPEN.add(${JSON.stringify(bob.node_id)});STG_TM_OPEN.add(${JSON.stringify(carol.node_id)});`);\n"
            "  const h=run(w,'diskTab()'),tm=h.slice(h.indexOf('data-stg-tm=\"1\"')),svg=tm.slice(0,tm.indexOf('</svg>'));\n"
            "  const col=expr=>run(w,expr);\n"
            "  const cA=col('diskTreemapFill('+JSON.stringify(alice)+',\"owner\",\"\").bg');\n"
            "  const cB=col('diskTreemapFill('+JSON.stringify(bob)+',\"owner\",\"\").bg');\n"
            "  const cC=col('diskTreemapFill('+JSON.stringify(carol)+',\"owner\",\"\").bg');\n"
            "  const cOrb=col('diskTreemapFill({kind:\"project\",name:\"orbit\",b:1024},\"owner\",\"alice\").bg');\n"
            "  const cUnreg=col('diskTreemapFill({kind:\"directory\",name:\"未登记目录\",b:1024},\"owner\",\"bob\").bg');\n"
            "  const sqTot=col('squarifyTreemap('+JSON.stringify(p.tr.children)+',0,0,740,420).total');\n"
            "  const sqAlice=col('squarifyTreemap('+JSON.stringify(p.tr.descendants[alice.node_id].children)+',0,0,740,420).total');\n"
            "  run(w,`diskZoomToNode(${JSON.stringify(alice.node_id)},\"alice\",\"person\",\"local:gpu-ext\",\"alice\");`);\n"
            "  const zA=run(w,'diskTab()'),zATm=zA.slice(zA.indexOf('data-stg-tm=\"1\"')),zASvg=zATm.slice(0,zATm.indexOf('</svg>'));\n"
            "  run(w,`STG_TM_ZOOM=[];diskZoomToNode(${JSON.stringify(carol.node_id)},\"carol\",\"person\",\"local:gpu-ext\",\"carol\");`);\n"
            "  const zC=run(w,'diskTab()');\n"
            "  const bobRow=tm.slice(tm.indexOf(`data-tm-row=\"${bob.node_id}\"`));\n"
            "  const carolRow=tm.slice(tm.indexOf(`data-tm-row=\"${carol.node_id}\"`));\n"
            "  console.log(JSON.stringify({\n"
            "    order:tm.indexOf('>alice</b>')<tm.indexOf('>bob</b>')&&tm.indexOf('>bob</b>')<tm.indexOf('>carol</b>'),\n"
            "    colors:cA!=='var(--muted)'&&cB!=='var(--muted)'&&cC!=='var(--muted)'&&cA!==cB&&cOrb===cA&&cUnreg===cB,\n"
            "    sqHot:sqTot===p.tr.node.b&&sqAlice===alice.b&&!svg.includes('d_drive')&&!svg.includes('其余外链')&&!svg.includes('aria-label=\"carol'),\n"
            "    badges:h.includes('外挂盘 180 GiB')&&h.includes('外挂盘 320 GiB')&&h.includes('外挂盘 1.5 TiB · 扫描中')&&h.includes('外挂盘单独计量，不计入本盘容量、配额与告警'),\n"
            "    carolRow:carolRow.includes('0 B')&&carolRow.includes('1.5 TiB')&&carolRow.includes('扫描中')&&carolRow.includes('外挂盘单独计量，不占本盘比例'),\n"
            "    aliceSub:tm.includes('项目</span>')&&tm.includes('+2.0')&&tm.includes('其余外链')&&tm.includes('2.0 GiB')&&bobRow.includes('未登记目录')&&tm.includes('width:100.0%'),\n"
            "    zoomExclude:!zASvg.includes('d_drive')&&zA.includes('d_drive')&&zC.includes('本盘暂无占用，外挂盘见右侧明细。'),\n"
            "    zoomColor:zA.includes(`background:${cA}`)\n"
            "  }));\n"
            "})();\n"
        )
        p = self._run_node(js, payload)
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        self.assertTrue(all(res.values()), f"公共固定机按人展示断言失败：{res}")

    def test_local_person_drawer_and_workstation_projects(self):
        """local 域 person/外链抽屉无共享盘管理按钮、独享机保留 projects 且 stray_dir 保持中性灰。"""
        pub_p = self._local_disk_page_payload("local:gpu-ext")
        ws_p = self._local_disk_page_payload("local:workstation")
        js = (
            "const fs=require('fs'),{mkCtx,run}=require('./tests/pages/dom.js');\n"
            "const p=JSON.parse(fs.readFileSync(0,'utf8')),m=p.pub.html.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const w=mkCtx(m[1],p.pub.snap,{hash:'#/disk',filename:'overview.js',me:p.pub.me,fetch:u=>{\n"
            "  const s=String(u);\n"
            "  const dom=s.includes('local%3Aworkstation')?'ws':'pub';\n"
            "  const b=s.includes('api/disk/public')?p[dom].pub:s.includes('api/disk/tree')?p[dom].tr:{};\n"
            "  return Promise.resolve({ok:true,status:200,headers:{get:()=>null},json:async()=>b});}});\n"
            "(async()=>{\n"
            "  run(w,'diskSelectDomain(\"local:gpu-ext\");');\n"
            "  await run(w,'Promise.all([loadDiskPublic(\"local:gpu-ext\",{force:true}),loadDiskTree(\"local:gpu-ext\",\"\",{depth:3,force:true})])');\n"
            "  const alice=p.pub.tr.children.find(c=>c.kind==='person'&&c.owner==='alice');\n"
            "  const carol=p.pub.tr.children.find(c=>c.kind==='person'&&c.owner==='carol');\n"
            "  const cExt=p.pub.tr.descendants[carol.node_id].children.find(c=>c.external);\n"
            "  const tm=run(w,'diskTab()');\n"
            "  const drwA=run(w,`diskDrawer({domain:'local:gpu-ext',id:'alice',nodeId:${JSON.stringify(alice.node_id)}})`);\n"
            "  const drwC=run(w,`diskDrawer({domain:'local:gpu-ext',id:'carol',nodeId:${JSON.stringify(cExt.node_id)}})`);\n"
            "  const drwNoId=run(w,`diskDrawer({domain:'local:gpu-ext',id:'alice',nodeId:''})`);\n"
            "  run(w,`diskZoomToNode(${JSON.stringify(alice.node_id)},'alice','person','local:gpu-ext','alice');`);\n"
            "  const zCrumb=run(w,'diskTab()');\n"
            "  run(w,'diskSelectDomain(\"local:workstation\");');\n"
            "  await run(w,'Promise.all([loadDiskPublic(\"local:workstation\",{force:true}),loadDiskTree(\"local:workstation\",\"\",{depth:3,force:true})])');\n"
            "  const wsH=run(w,'diskTab()');\n"
            "  const stray=run(w,'diskTreemapFill({kind:\"directory\",name:\"stray_dir\",b:1024},\"owner\",\"\").bg');\n"
            "  console.log(JSON.stringify({\n"
            "    rowDrwHasNid:tm.includes(`/local%3Agpu-ext/alice/${encodeURIComponent(alice.node_id)}`),\n"
            "    crumbHasNid:zCrumb.includes(`/local%3Agpu-ext/alice/${encodeURIComponent(alice.node_id)}`),\n"
            "    drwA:drwA.includes('热盘占用')&&drwA.includes('180 GiB')&&!drwA.includes('管理归属与提醒线')&&!drwA.includes('还没有存储数据。'),\n"
            "    drwC:drwC.includes('外挂盘')&&drwC.includes('1.5 TiB')&&drwC.includes('扫描中')&&drwC.includes('本盘占比')&&!drwC.includes('管理归属与提醒线'),\n"
            "    drwFallback:!drwNoId.includes('管理归属与提醒线')&&!drwNoId.includes('还没有存储数据。'),\n"
            "    wsProjects:wsH.includes('>projects</b>')&&!wsH.includes('>alice</b>')&&!wsH.includes('stg-ext-badge'),\n"
            "    noCopyPub:!/复制引用|data-copy=/.test(tm.slice(tm.indexOf('data-stg-pub=\"1\"'),tm.indexOf('data-stg-tm=\"1\"'))),\n"
            "    strayGray:stray==='var(--muted)'\n"
            "  }));\n"
            "})();\n"
        )
        p = self._run_node(js, {"pub": pub_p, "ws": ws_p})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        self.assertTrue(all(res.values()), f"抽屉或独享机回归失败：{res}")

    def test_shared_claimers_upstream_returned_host_e2e(self):
        """#906 真实上游集成断言：collect._hosts 产出的 pool 伪主机、池成员、已归还 rhd 与池外借用机喂给 page.html 后，
        表头仅计现役池外借用机、绝不把已归还/不在 D.hosts 的历史机计入 +N外部，悬停弹窗精准区分三类标签。"""
        now = 1793600000.0
        snap = self._shared_claimers_snapshot(now)
        # 验证上游 collect._hosts 对已归还主机产出 pool_map={}（无 pool_id 且 caps.pool=None）
        rhd = next(h for h in snap["hosts"] if h["id"] == "srv-old-ret")
        self.assertTrue(rhd.get("returned"))
        self.assertIsNone((rhd.get("caps") or {}).get("pool"))
        self.assertNotIn("pool_id", rhd)
        snap["groups"] = [{"id": "g1", "label": "实验组", "color": "#2f6fdd", "total": 4, "done": 3, "running": 1, "failed": 0, "queued": 0, "ratios": []}]
        snap["lanes"] = [{
            "id": "ps/jobs/s.txt", "label": "车道 1", "queue": "s.txt", "host": "pool:shared", "shared": "shared",
            "pool": True, "type": "gpu_queue", "par": 4, "running_n": 1, "total": 4, "done": 3, "failed": 0,
            "unfinished": 1, "alive": True, "managed": True, "stale": False,
        }]
        snap["jobs"] = [
            {"id": "j_new", "lane": "ps/jobs/s.txt", "group": "g1", "status": "running", "start_ts": now - 1800, "eta_ts": now + 1800, "est_min": 60, "dur_min": 60, "host": "srv-new"},
            {"id": "j_ret", "lane": "ps/jobs/s.txt", "group": "g1", "status": "done", "start_ts": now - 14400, "end_ts": now - 10800, "est_min": 60, "actual_min": 60, "host": "srv-old-ret"},
            {"id": "j_gone", "lane": "ps/jobs/s.txt", "group": "g1", "status": "done", "start_ts": now - 18000, "end_ts": now - 14400, "est_min": 60, "actual_min": 60, "host": "srv-old-gone"},
            {"id": "j_ext", "lane": "ps/jobs/s.txt", "group": "g1", "status": "done", "start_ts": now - 7200, "end_ts": now - 3600, "est_min": 60, "actual_min": 60, "host": "srv-ext"},
        ]
        page_html = C.render_offline("page.html", snap, title=snap["title"])
        src = SCRIPT.findall(page_html)[0]
        js = (
            "const fs = require('fs'), {mkCtx, run} = require('./tests/pages/dom.js');\n"
            "const inp = JSON.parse(fs.readFileSync(0, 'utf8'));\n"
            "const ctx = mkCtx(inp.src, inp.snap, {filename: 'page-upstream.js'});\n"
            "run(ctx, 'EV = {occ: {}, host: {}, lane: {}}; render(); TL.v = {a: -21600, b: 7200}; drawTimeline();');\n"
            "const head = run(ctx, 'poolHeadText(hostOf(\"pool:shared\"))');\n"
            "const cl = run(ctx, 'sharedClaimers(hostOf(\"pool:shared\")).map(x => ({hid: x.hid, external: x.external, historical: x.historical, tag: x.tag}))');\n"
            "const tl = ctx.document.getElementById('tlbox').innerHTML;\n"
            "console.log(JSON.stringify({head, cl, tl}));\n"
        )
        p = self._run_node(js, {"src": src, "snap": snap})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        self.assertEqual(res["head"], "共有算力池 +借 组员乙")
        self.assertNotIn("外部", res["head"])
        by_id = {x["hid"]: x for x in res["cl"]}
        self.assertEqual((by_id["srv-new"]["external"], by_id["srv-new"]["historical"], by_id["srv-new"]["tag"]), (False, False, ""))
        self.assertEqual((by_id["srv-ext"]["external"], by_id["srv-ext"]["historical"], by_id["srv-ext"]["tag"]), (True, False, "（池外借用）"))
        self.assertEqual((by_id["srv-old-ret"]["external"], by_id["srv-old-ret"]["historical"], by_id["srv-old-ret"]["tag"]), (False, True, "（已归还）"))
        self.assertEqual((by_id["srv-old-gone"]["external"], by_id["srv-old-gone"]["historical"], by_id["srv-old-gone"]["tag"]), (False, True, "（历史主机）"))
        self.assertIn("srv-old-ret（已归还）：完成 1", res["tl"])
        self.assertIn("srv-old-gone（历史主机）：完成 1", res["tl"])
        self.assertNotIn("srv-old-ret（池外", res["tl"])
        self.assertNotIn("srv-old-gone（池外", res["tl"])

    def _shared_claimers_snapshot(self, now):
        from labmon import config as CFG
        h_pool = CFG._norm_host({"id": "pool:shared", "label": "共有算力池", "pool": True})
        h_new = CFG._norm_host({"id": "srv-new", "label": "srv-new", "ssh": "u@h1"})
        h_ret = CFG._norm_host({"id": "srv-old-ret", "label": "srv-old-ret", "ssh": "u@h2", "returned": CFG.fmt_time(now - 7200)})
        h_ext = CFG._norm_host({"id": "srv-ext", "label": "srv-ext", "ssh": "u@h3",
                                "borrow": {"holder": "组员乙", "until": now + 7200}})
        cfg = {
            "id": "proj-shared-906",
            "title": "共享池历史主机测试",
            "interval": 60,
            "hosts": [h_pool, h_new, h_ret, h_ext],
            "queues": [{"id": "ps/jobs/s.txt", "host": "pool:shared", "read_via": "srv-new"}],
        }
        probe_ok = {"gpu": [{"index": 0, "name": "RTX", "util": 40, "mem_used": 4096, "mem_total": 24576}], "mounts": [], "checks": []}
        probes = {
            "pool:shared": (None, None),
            "srv-new": (probe_ok, None),
            "srv-old-ret": (None, "已归还"),
            "srv-ext": (probe_ok, None),
        }
        pool_map = {"shared": {"id": "shared", "label": "共有算力池", "hosts": ["srv-new"]}}
        snap = {"id": cfg["id"], "title": cfg["title"], "generated": now, "hosts": [], "lanes": [], "jobs": [], "groups": [], "alerts": [], "history": []}
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(C, "pools", return_value=pool_map), \
                mock.patch.object(C, "_owner_is_admin", return_value=True), \
                mock.patch.object(C, "_owner_can_see_pool", return_value=True), \
                mock.patch.object(C.FO, "busy_ops", return_value={}):
            C._hosts(cfg, probes, False, {"hosts": []}, snap, {}, [], Path(td), now)
        return snap

    def test_fleet_gpu_quota_upstream_to_frontend_e2e(self):
        """#903 真实上游集成断言：由 fleetview.view() 与 fleetops._pools_data() 产出真实 quota/avail_gpus/exhausted，喂给前端渲染器验证 4 卡占满与余量归零联动。"""
        ov_full, ov_zero = self._quota_overviews()
        src = C.render_offline("overview.html", ov_full)
        js = (
            "const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');\n"
            "const payload=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "const m=payload.html.match(/<script>([\\s\\S]*)<\\/script>/);\n"
            "const w1=mkCtx(m[1], payload.ovFull, {hash: '#/hosts/scm', filename: 'overview.js', live: true, me: {name: 'boss', admin: true, entry: 'lan', ops: true}});\n"
            "const h1=w1.document.getElementById('view').innerHTML;\n"
            "const g1=run(w1, 'givePicker(\"NEWBIE\")');\n"
            "const w2=mkCtx(m[1], payload.ovZero, {hash: '#/hosts/scm', filename: 'overview.js', live: true, me: {name: 'boss', admin: true, entry: 'lan', ops: true}});\n"
            "const h2=w2.document.getElementById('view').innerHTML;\n"
            "const g2=run(w2, 'givePicker(\"NEWBIE\")');\n"
            "const nd2=run(w2, 'newDrawer(\"pool-priv\")');\n"
            "console.log(JSON.stringify({\n"
            "  fullQuotaText: h1.includes('专用池已占 4 / 4 卡（1 台）'),\n"
            "  fullBadge: h1.includes('>已满</span>'),\n"
            "  fullNoOpen: !/data-kind=\"open\" data-pool=\"pool-priv\"/.test(h1),\n"
            "  fullNoGive: !/data-kind=\"open\" data-pool=\"pool-priv\"/.test(g1),\n"
            "  zeroGrabCard: h2.includes('fc add add-grab') && h2.includes('满卡 · 挂自动抢卡') && h2.includes('pool%3Apool-priv'),\n"
            "  zeroReason: h2.includes('节点/池余量已满，需先关机或换人'),\n"
            "  zeroNoOpen: !/data-kind=\"open\" data-pool=\"pool-priv\"/.test(h2),\n"
            "  zeroNoGive: !/data-kind=\"open\" data-pool=\"pool-priv\"/.test(g2),\n"
            "  zeroNoNewDrw: /data-kind=\"open\" data-pool=\"pool-priv\"[^>]*disabled/.test(nd2),\n"
            "}));\n"
        )
        p = self._run_node(js, {"html": src, "ovFull": ov_full, "ovZero": ov_zero})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"端到端断言失败 {k}: {res}")

    def _quota_overviews(self):
        from labmon import fleet as F, fleetops as FO, fleetview as FV, state as ST
        from tests.fixtures import fleet_cfg
        from tests.pages import snapshots as SN
        cfg = fleet_cfg(
            servers=[
                {"id": "srv-4g", "holder": "ALICE", "job": "ALICE", "pool": "pool-priv", "ssh": "u@198.51.100.1", "port": 15151},
            ],
            private_pools=["pool-priv"],
            private_max=4,
            public_max=2,
        )
        sample4 = {"t": SN.NOW, "state": "job", "gpus": [{"i": k, "util": 40, "used": 2000, "total": 24000} for k in range(4)]}
        ST.save_json(F.state_file("state.json"), {
            "srv-4g": {"last": SN.NOW, "sample": sample4},
        })
        clone4 = {"taskName": "ALICE", "poolId": "p1", "cloneTaskRoleVOList": [{"specificationId": "s4", "allocatedQuantity": 4, "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "15151"}]}]}
        ST.save_json(F.state_file("boot.json"), {
            "srv-4g": {"pool": "pool-priv", "holder": "ALICE", "job": "ALICE", "gpu": 4, "clone": clone4, "t": SN.NOW - 60},
        })
        ST.save_json(F.state_file("pools.json"), {
            "t": SN.NOW - 30,
            "pools": {"pool-priv": {"id": "p1", "hosts": ["192.0.2.1"], "specs": []}},
        })
        fv_full = FV.view([], t=SN.NOW, cfg=cfg)
        pools_full = FO._pools_data(cfg)
        self.assertEqual(fv_full["quota"]["private"], 4)
        self.assertEqual(fv_full["quota"]["private_servers"], 1)
        self.assertEqual(fv_full["servers"][0]["gpus"], 4)
        self.assertEqual(pools_full["pool-priv"]["avail_gpus"], 0)
        self.assertTrue(pools_full["pool-priv"]["exhausted"])

        # 场景 B：仅 1 台 1 卡机（配额 1/4 未满），但平台所有规格 quantityAvailable == 0
        sample1 = {"t": SN.NOW, "state": "job", "gpus": [{"i": 0, "util": 40, "used": 2000, "total": 24000}]}
        ST.save_json(F.state_file("state.json"), {
            "srv-4g": {"last": SN.NOW, "sample": sample1},
        })
        ST.save_json(F.state_file("pools.json"), {
            "t": SN.NOW - 30,
            "pools": {"pool-priv": {"id": "p1", "hosts": ["192.0.2.1"], "specs": [
                {"specificationId": "s1", "specificationName": "priv-1GPU", "quantityAvailable": 0, "specificationAmount": 4},
            ]}},
        })
        fv_zero = FV.view([], t=SN.NOW, cfg=cfg)
        pools_zero = FO._pools_data(cfg)
        self.assertEqual(fv_zero["quota"]["private"], 1)
        self.assertEqual(pools_zero["pool-priv"]["avail_gpus"], 0)
        self.assertTrue(pools_zero["pool-priv"]["exhausted"])

        def _ov_with(fv_part, pools_part):
            ov = SN.overview()
            ov["fleet"]["quota"] = fv_part["quota"]
            ov["fleet"]["servers"] = fv_part["servers"]
            ov["fleet"]["mine"] = fv_part["mine"]
            ov["fleet"]["ops"]["pools"] = pools_part
            ov["fleet"]["ops"]["pools_t"] = SN.NOW - 30
            return ov

        return _ov_with(fv_full, pools_full), _ov_with(fv_zero, pools_zero)

    def test_fleet_demote_upstream_to_frontend_e2e(self):
        """#901 真实上游集成断言：由真实 hosts.toml + overview._host_entry + fleetview.view + pool.manage_data 产出快照，验证前后端撤回判定 1:1 等价。"""
        from labmon import fleet as F, state as ST
        from tests.pages import snapshots as SN

        hf = self.root / "hosts.toml"
        toml_pool = """
[[hosts]]
id = "srv-h1"
label = "91（ALICE）"
ssh = "u@198.51.100.91"
port = 15091
worker = "auto"
worker_home = "/data/lab/labmon"
share = "pool"

[pools.shared]
label = "共有池"
hosts = ["srv-h1"]
members = ["*"]

[fleet]
interval = 600
[[fleet.servers]]
id = "srv-h1"
holder = "ALICE"
ssh = "u@198.51.100.91"
port = 15091
pool = "pool-pub"
"""
        hf.write_text(toml_pool, encoding="utf-8")
        ST.save_json(F.state_file("state.json"), {
            "srv-h1": {"last": SN.NOW, "sample": {"t": SN.NOW, "state": "idle", "gpus": [{"i": 0, "util": 0, "used": 0, "total": 24000}]}},
        })

        ov_pooled, opt_pooled = self._demote_overview(hf, [])
        # 删光算力池后的空闲态与有任务态
        no_pool = toml_pool.split("[pools.shared]")[0] + "[fleet]\n" + toml_pool.split("[fleet]\n")[1]
        hf.write_text(no_pool, encoding="utf-8")
        ov_free, opt_free = self._demote_overview(hf, [])
        ov_busy, opt_busy = self._demote_overview(hf, [{"project": "proj-a", "name": "j1"}])
        self.assertEqual(opt_pooled["pool_id"], "shared")
        self.assertTrue(opt_free["from_fleet"] and opt_free["can_demote"])
        self.assertTrue(opt_busy["from_fleet"] and not opt_busy["can_demote"])
        self._assert_demote_controls(ov_pooled, ov_free, ov_busy, opt_free, opt_busy)

    def _demote_overview(self, hf, running_jobs):
        from labmon import caps as CP, config as CF, fleet as F, fleetview as FV, overview as OV, pool as PO
        from tests.pages import snapshots as SN
        sd = self.root / "state"
        hcfg = next(h for h in CF.active_hosts() if h["id"] == "srv-h1")
        pm = CF.pools()
        raw_status = {"t": SN.NOW - 5, "info": {"gpus": [{"i": 0, "uuid": "G0", "name": "RTX 4090", "used": 0, "total": 24576, "util": 0}]},
                      "running": running_jobs, "waiting": [], "external": []}
        e = OV._host_entry(hcfg, {"status": raw_status}, None, False, None, sd, SN.NOW, pool_map=pm)
        e["worker_up"] = True
        hp = CF.host_pool("srv-h1", pm)
        if hp:
            e["pool_id"], e["pool_label"], e["pool_exclusive"] = hp["id"], hp["label"], bool(hp["exclusive"])
            CP.attach_caps(e, pool_map=pm)
        fv = FV.view([e], t=SN.NOW, cfg=F.conf(hf))
        ov = SN.overview()
        ov["hosts"] = [e]
        ov["regs"] = []
        ov["pool"] = PO.tick([e], [], SN.NOW, lan_ok=True, pool_map=pm)
        ov["fleet"]["servers"] = fv["servers"]
        ov["fleet"]["mine"] = fv["mine"]
        opts = PO.manage_data(ov)
        return ov, next(h for h in opts["hosts"] if h["id"] == "srv-h1")

    def _assert_demote_controls(self, ov_pooled, ov_free, ov_busy, opt_free, opt_busy):
        src = C.render_offline("overview.html", ov_free)
        js = (
            "const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');\n"
            "const p=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "const m=p.html.match(/<script>([\\s\\S]*)<\\/script>/);\n"
            "const me={name:'boss',admin:true,entry:'lan',ops:true,scopes:['admin']};\n"
            "const mk=(ov)=>mkCtx(m[1], ov, {hash:'#/hosts/scm',filename:'overview.js',live:true,me});\n"
            "const wP=mk(p.ovPooled), wF=mk(p.ovFree), wB=mk(p.ovBusy);\n"
            "const stP=run(wP,'fleetDemoteState(\"srv-h1\")');\n"
            "const stF=run(wF,'fleetDemoteState(\"srv-h1\")');\n"
            "const stB=run(wB,'fleetDemoteState(\"srv-h1\")');\n"
            "const srvP=run(wP,'srvDrawer(\"srv-h1\")');\n"
            "const srvF=run(wF,'srvDrawer(\"srv-h1\")');\n"
            "const hostF=run(wF,'(() => { POP = {k: \"menu:host-more\", id: \"srv-h1\"}; const s = hostDrawer(\"srv-h1\"); POP = null; return s; })()');\n"
            "console.log(JSON.stringify({\n"
            "  pooledMatch: !stP.canDemote && stP.poolId === 'shared' && srvP.includes('data-drw=\"#/pool/edit/shared\"'),\n"
            "  freeMatch: stF.canDemote === p.optFree.can_demote && srvF.includes('data-dem=\"ask\"') && hostF.includes('data-dem=\"ask\"'),\n"
            "  busyMatch: stB.canDemote === p.optBusy.can_demote && stB.why === p.optBusy.demote_why,\n"
            "}));\n"
        )
        proc = self._run_node(js, {
            "html": src, "ovPooled": ov_pooled, "ovFree": ov_free, "ovBusy": ov_busy,
            "optFree": opt_free, "optBusy": opt_busy,
        })
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"#901 上游集成断言失败 {k}: {res}")

    def test_promoted_scm_host_upstream_to_frontend_e2e(self):
        """#907 真实上游集成断言：经 pool.promote_fleet_server() + overview._host_entry() + fleetview.view() 产出真实快照喂给前端渲染器，
        验证升格入池 SCM 主机展示预备续租、worker 节与 renewAsk(affects/lossNote)，未入池他人机严格不误展。"""
        from labmon import config as CF, fleet as F, fleetview as FV, lease as LS, overview as O, pool as PO, state as ST
        from tests.pages import snapshots as SN
        hf = self.root / "hosts.toml"
        hf.write_text(
            '[[hosts]]\nid = "mine1"\nlabel = "自用机"\nssh = "root@198.51.100.10"\nport = 15100\n'
            'worker_home = "/data/lab/labmon"\ndata_root = "/data/lab"\nka_bin = "/data/lab/ka/bin"\n'
            'shared = ["/data/lab"]\nplatform = "http://127.0.0.1:9/"\nplatform_job = "ME"\nplatform_pool = "priv"\nlease_days = 10\n'
            '[[hosts]]\nid = "h_legacy_plat"\nlabel = "显式平台异名升格机"\nssh = "root@198.51.100.25"\nport = 15005\n'
            'worker_home = "/data/lab/labmon"\ndata_root = "/data/lab"\nka_bin = "/data/lab/ka/bin"\n'
            'shared = ["/data/lab"]\nplatform = "http://127.0.0.1:9/"\n'
            '[fleet]\nplatform = "http://127.0.0.1:9/"\nplatform_user = "u"\nprivate_pools = ["priv"]\npublic_max = 4\nlease_days = 10\n'
            '[[fleet.servers]]\nid = "fsrv_promo"\nholder = "AA"\njob = "AA"\nssh = "root@198.51.100.21"\nport = 15001\npool = "priv"\n'
            'worker_home = "/data/lab/labmon"\nka_bin = "/data/lab/ka/bin"\n'
            '[[fleet.servers]]\nid = "fsrv_legacy_plat"\nholder = "EE"\njob = "JOB_EE"\nssh = "root@198.51.100.25"\nport = 15005\npool = "priv"\n'
            '[[fleet.servers]]\nid = "fsrv_plain"\nholder = "DD"\njob = "DD"\nssh = "root@198.51.100.24"\nport = 15004\npool = "pub"\n',
            encoding="utf-8",
        )
        with mock.patch.object(LS, "primary", return_value=True):
            PO.promote_fleet_server("fsrv_promo", confirmed=True, by="boss", snap={"hosts": [], "regs": []})
        active = {h["id"]: h for h in CF.active_hosts()}
        now = SN.NOW
        st_promo = {
            "t": now - 5,
            "info": {
                "started": now - 3600,
                "gpus": [{"i": 0, "name": "A100", "total": 80000, "used": 2000, "util": 0, "uuid": "GPU-0"}],
                "cpu_quota": 16, "nproc": 64,
                "mem": {"used": 4 * CF.GIB, "limit": 64 * CF.GIB},
            },
            "running": [
                {"name": "job_a", "project": "proj-a", "gpus": [0], "t0": now - 600},
                {"name": "job_b", "project": "proj-b", "gpus": [], "t0": now - 300},
            ],
            "waiting": [], "external": [], "queues": [],
            "local": {"jobs": [{"project": "proj-a", "job": "job_fatal", "heal": False, "bytes": 4096, "files": ["/tmp/f.bin"]}]},
        }
        entry_promo = O._host_entry(active["fsrv_promo"], {"status": st_promo, "clock": int(now)}, None, False, None, self.root / "state", now)
        entry_promo.update(worker_up=True, age=5.0, health={"state": "ok", "fails": 0, "since": None, "why": None}, lease_end=now + 8 * 86400)
        entry_legacy = O._host_entry(active["h_legacy_plat"], {"status": st_promo, "clock": int(now)}, None, False, None, self.root / "state", now)
        entry_legacy.update(worker_up=True, age=5.0, health={"state": "ok", "fails": 0, "since": None, "why": None}, lease_end=now + 8 * 86400)
        self.assertEqual((entry_legacy.get("platform") or {}).get("fleet_id"), "fsrv_legacy_plat")
        ST.save_json(F.state_file("state.json"), {
            "fsrv_plain": {"last": now - 60, "started": now - 7200, "sample": {"t": now - 60, "state": "idle", "work": [], "gpus": [{"i": 0, "util": 0, "used": 100, "total": 80000}]}},
        })
        fv = FV.view([entry_promo, entry_legacy], t=now, cfg=F.conf())
        ov = SN.overview()
        ov["hosts"] = [entry_promo, entry_legacy]
        ov["fleet"]["servers"] = fv["servers"]
        ov["fleet"]["mine"] = fv["mine"]
        ov["fleet"]["quota"] = fv["quota"]
        ov["fleet"]["ops"]["op"] = {"active": True, "kind": "renew", "ids": ["fsrv_legacy_plat"], "label": "显式平台异名升格机", "steps": [{"name": "停旧作业", "state": "run"}]}
        self._assert_promoted_scm_controls(ov)

    def _assert_promoted_scm_controls(self, ov):
        src = C.render_offline("overview.html", ov)
        js = (
            "const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');\n"
            "const payload=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "const m=payload.html.match(/<script>([\\s\\S]*)<\\/script>/);\n"
            "const w=mkCtx(m[1], payload.ov, {hash: '#/hosts/scm', filename: 'overview.js', live: true, me: {name: 'boss', admin: true, entry: 'lan', ops: true}});\n"
            "const hp=run(w, 'hostPage(\"fsrv_promo\")');\n"
            "const hd=run(w, 'hostDrawer(\"fsrv_promo\")');\n"
            "const sd=run(w, 'srvDrawer(\"fsrv_promo\")');\n"
            "const ask=run(w, '(() => { POP={k:\"renew\",id:\"fsrv_promo\",ack:false}; const s=renewAsk(srvById(\"fsrv_promo\")); POP=null; return s; })()');\n"
            "const legSrv=run(w, 'srvForHost(D.hosts.find(e=>e.id===\"h_legacy_plat\"))?.id || null');\n"
            "const legOp=run(w, '!!renewOpForHost(D.hosts.find(e=>e.id===\"h_legacy_plat\"))');\n"
            "const legBtns=run(w, '(() => { const saved=D.fleet.ops.op; D.fleet.ops.op=null; const b=renewBtns(D.hosts.find(e=>e.id===\"h_legacy_plat\")); D.fleet.ops.op=saved; return b; })()');\n"
            "const legHd=run(w, '(() => { const saved=D.fleet.ops.op; D.fleet.ops.op=null; const s=hostDrawer(\"h_legacy_plat\"); D.fleet.ops.op=saved; return s; })()');\n"
            "const legSd=run(w, '(() => { const saved=D.fleet.ops.op; D.fleet.ops.op=null; const s=srvDrawer(\"fsrv_legacy_plat\"); D.fleet.ops.op=saved; return s; })()');\n"
            "const plainSd=run(w, 'srvDrawer(\"fsrv_plain\")');\n"
            "const plainAsk=run(w, '(() => { POP={k:\"renew\",id:\"fsrv_plain\",ack:false}; const s=renewAsk(srvById(\"fsrv_plain\")); POP=null; return s; })()');\n"
            "console.log(JSON.stringify({\n"
            "  hpReserve: hp.includes('data-kind=\"reserve\" data-id=\"fsrv_promo\"'),\n"
            "  hdReserve: hd.includes('data-kind=\"reserve\" data-id=\"fsrv_promo\"'),\n"
            "  sdReserve: sd.includes('data-kind=\"reserve\" data-id=\"fsrv_promo\"'),\n"
            "  sdWorker: sd.includes('<b>worker</b>'),\n"
            "  askWorker: ask.includes('等 ssh、拉起 worker'),\n"
            "  askAffects: ask.includes('管整台主机：'),\n"
            "  askLossHold: ask.includes('续租完先不恢复放行'),\n"
            "  legSrvOk: legSrv === 'fsrv_legacy_plat',\n"
            "  legOpOk: legOp === true,\n"
            "  legBtnsRenew: legBtns.includes('data-fop=\"renewone\" data-id=\"fsrv_legacy_plat\"') && legBtns.includes('data-kind=\"reserve\" data-id=\"h_legacy_plat\"'),\n"
            "  legHdRenew: legHd.includes('data-fop=\"renewone\" data-id=\"fsrv_legacy_plat\"'),\n"
            "  legSdRenew: legSd.includes('data-fop=\"renewone\" data-id=\"fsrv_legacy_plat\"') && legSd.includes('data-kind=\"reserve\" data-id=\"h_legacy_plat\"'),\n"
            "  plainNoReserve: !plainSd.includes('data-kind=\"reserve\"'),\n"
            "  plainNoWorker: !plainSd.includes('<b>worker</b>'),\n"
            "  plainKa: plainAsk.includes('ssh 上去开保活'),\n"
            "}));\n"
        )
        p = self._run_node(js, {"html": src, "ov": ov})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"#907 端到端断言失败 {k}: {res}")

    def test_pool_graceful_autorenew_upstream_to_frontend_e2e(self):
        """#908 真实上游端到端集成断言：由真实 hosts.toml + renew.check + fleetops.view + users._clean_host 双序投影喂给前端渲染器，
        验证软截止控流、排空中等待在跑完、算力池优雅续租开关与普通用户脱敏零泄露。"""
        from labmon import fleet as F, fleetops as FO, renew as R, users as U
        from tests.pages import snapshots as SN

        now = 1_800_000_000.0
        end = now + 8 * 3600
        hcfg, e_m1 = self._pool_host_with_running_job(now, end)
        R.check([e_m1], hcfg, now, ovr=lambda *a, **kw: 0)
        self.assertEqual(e_m1["renew"]["stage"], "deadline")
        # 双序隐私脱敏：先普通用户再管理员，确保绝不原地污染 raw
        usr_h = U._clean_host(e_m1, {"proj_alice"}, admin=False)
        adm_h = U._clean_host(e_m1, {"proj_adm"}, admin=True)
        self.assertNotIn("secret_long_run", json.dumps(usr_h["renew"], ensure_ascii=False))
        self.assertIn("secret_long_run", adm_h["renew"]["why"])

        ops_view = FO.view(F.conf(), hosts=[e_m1], t=now)
        self.assertTrue(ops_view["auto_renew"]["pool_enabled"])
        self.assertTrue(ops_view["auto_renew"]["any_enabled"])
        self.assertTrue(ops_view["auto_renew"]["enabled_by_id"].get("m1"))
        self.assertEqual(ops_view["auto_renew"]["drain_h"], 2)
        self.assertEqual(ops_view["auto_renew"]["grace_stop_min"], 40)

        ov_adm = SN.overview()
        ov_adm["generated"] = now
        ov_adm["lan"] = {"ok": True}
        ov_adm["hosts"] = [adm_h]
        ov_adm["fleet"]["servers"] = []
        ov_adm["fleet"]["mine"] = [{"id": "m1", "label": "池自用1", "holder": "ME", "ssh": "root@198.51.100.11",
                                    "port": 15101, "pool": "priv", "job": "ME1", "mine": True,
                                    "lease_end": end, "state": "job", "sample": {"gpus": []}, "guard": {"status": "worker"}}]
        ov_adm["fleet"]["ops"] = ops_view
        ov_adm["pool"] = {"pools": [{"id": "p_main", "host_id": "pool:p_main", "label": "共有算力池", "exclusive": True,
                                     "auto_renew": None, "members": ["alice"], "shares": [], "online": 1, "total": 1,
                                     "gpus": 2, "free_gpus": 1, "running": 1, "queued": 0, "queue": {"lists": 0, "backlog": 0, "items": []},
                                     "hosts": [{"id": "m1", "label": "池自用1", "online": True, "returned": False, "gpus": 2, "free_gpus": 1}]}]}
        ov_usr = {**ov_adm, "hosts": [usr_h], "fleet": None}
        self._assert_pool_autorenew_views(ov_adm, ov_usr)

    def _pool_host_with_running_job(self, now, end):
        from labmon import config as CF, overview as O

        hp = self.root / "hosts.toml"
        hp.write_text(
            '[[hosts]]\n'
            'id = "m1"\nlabel = "池自用1"\nssh = "root@198.51.100.11"\nport = 15101\n'
            'worker_home = "/data/lab/labmon"\ndata_root = "/data/lab"\nka_bin = "/data/lab/ka/bin"\n'
            'shared = ["/data/lab"]\nplatform = "http://127.0.0.1:9"\nplatform_user = "u"\n'
            'platform_job = "ME1"\nplatform_pool = "priv"\nlease_days = 7\n\n'
            '[pools.p_main]\nlabel = "共有算力池"\nhosts = ["m1"]\nmembers = ["alice"]\n\n'
            '[fleet]\nplatform = "http://127.0.0.1:9"\nplatform_user = "u"\n'
            'private_pools = ["priv"]\nlease_days = 7\n',
            encoding="utf-8",
        )
        hcfg = {h["id"]: h for h in CF.active_hosts()}
        st_m1 = {
            "t": now,
            "running": [{"name": "secret_long_run", "project": "proj_adm", "pid": 1001, "gpus": [0],
                         "prog": {"eta_ts": end - 1800}, "stop": "boundary"}],
            "waiting": [], "overrides": [], "external": [], "queues": [],
            "info": {"gpus": [{"i": 0, "uuid": "GPU-0", "total": 24000, "used": 12000, "util": 50},
                              {"i": 1, "uuid": "GPU-1", "total": 24000, "used": 0, "util": 0}],
                     "mem": {"used": 8, "limit": 64}, "cpu_used": 2, "cpu_quota": 16},
        }
        e_m1 = O._host_entry(hcfg["m1"], {"status": st_m1, "clock": int(now)}, None, False, None, self.root, now)
        e_m1.update(worker_up=True, age=5.0, lease_end=end, pool_id="p_main", pool_label="共有算力池")
        return hcfg, e_m1

    def _assert_pool_autorenew_views(self, ov_adm, ov_usr):
        src = C.render_offline("overview.html", ov_adm)
        js = (
            "const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');\n"
            "const p=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "const m=p.html.match(/<script>([\\s\\S]*)<\\/script>/);\n"
            "const wa=mkCtx(m[1], p.adm, {hash:'#/pool', filename:'overview.js', live:true, me:{name:'boss', admin:true, entry:'lan', ops:true, lan:true}});\n"
            "const poolAdm=run(wa, 'poolPage()');\n"
            "const autoAdm=run(wa, 'autoOpsDrawer()');\n"
            "const wu=mkCtx(m[1], p.usr, {hash:'#/pool', filename:'overview.js', live:true, me:{name:'alice', admin:false, entry:'lan', ops:false, lan:true}});\n"
            "const poolUsr=run(wu, 'poolPage()');\n"
            "console.log(JSON.stringify({\n"
            "  admStage: poolAdm.includes('软截止控流'),\n"
            "  admSwitch: autoAdm.includes('算力池优雅自动续租') && autoAdm.includes('data-acsw=\"pool_auto_renew\"'),\n"
            "  usrStage: poolUsr.includes('软截止控流'),\n"
            "  usrNoSecret: !poolUsr.includes('secret_long_run'),\n"
            "}));\n"
        )
        r = self._run_node(js, {"html": src, "adm": ov_adm, "usr": ov_usr})
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.strip())
        for k, v in out.items():
            self.assertTrue(v, f"#908 端到端断言失败 {k}: {out}")

    def test_plan_cols_adaptive_contract(self):
        """#937 静态结构契约：计划项 .grow 与运行中数字列自适应不写死窄像素列。"""
        src = self.html["page"]
        self.assertNotIn("minmax(0, 1fr) 46px 74px", src)
        self.assertIn(
            ".grow { display: grid; grid-template-columns: minmax(80px, 10em) minmax(48px, 1fr) var(--gcnt-w, minmax(56px, max-content)) minmax(74px, max-content);",
            src,
        )
        self.assertIn(
            ".grow { grid-template-columns: minmax(56px, 8.5em) minmax(28px, 1fr) var(--gcnt-w, auto) auto;",
            src,
        )
        self.assertIn("cntWidth: `max(46px, calc(${maxCnt}ch + 4px))`", src)
        self.assertIn('style="--gcnt-w:${m.cntWidth}"', src)
        self.assertNotIn('style="width:92px;text-align:right"', src)
        self.assertIn('style="min-width:92px;flex:none;text-align:right"', src)
        self.assertIn("64px minmax(140px, max-content)", src)
        self.assertIn("64px minmax(136px, max-content)", src)

    def test_log_icon_entries_contract(self):
        """#1303 静态契约：双页统一终端图标按钮样式、窄屏 .jr 4 列网格且前端无旧「尾日志」文案残留。"""
        for name in ("overview", "page"):
            src = self.html[name]
            self.assertIn(".lt-ib {", src, f"{name} 缺紧凑终端图标按钮样式")
            self.assertIn(".logtail-btn.lt-lbl {", src, f"{name} 缺底栏文字日志按钮样式")
            self.assertNotIn("任务尾日志", src, f"{name} 仍残留「任务尾日志」")
            self.assertNotIn("已复制尾日志", src, f"{name} 仍残留「已复制尾日志」")
            self.assertNotIn("读取尾日志超时", src, f"{name} 仍残留「读取尾日志超时」")
            self.assertNotIn("正在读取任务尾日志", src, f"{name} 仍残留「正在读取任务尾日志」")
        self.assertIn(".jr { grid-template-columns: minmax(0, 1fr) 40px minmax(0, auto) 22px;", self.html["page"])
        self.assertIn(".j-nm-row {", self.html["overview"])
        self.assertIn(".dw-lt {", self.html["overview"])

    def test_mobile_nav_closes_on_desktop_resize(self):
        """#1125：窄屏内 resize 不误关移动端弹层，横屏跨过 860px 断点时自动关闭 #projpop 与 #more 并清状态。"""
        ov = S.overview()
        if len(ov.get("projects") or []) < 2:
            ov["projects"] = [{"id": "p1", "title": "项目一"}, {"id": "p2", "title": "项目二"}]
        src = C.render_offline("overview.html", ov)
        js = (
            "const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');\n"
            "const {html, ov}=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "const m=html.match(/<script>([\\s\\S]*)<\\/script>/);\n"
            "const check=(hash, sel=false)=>{\n"
            "  const w=mkCtx(m[1], ov, {hash, filename:'overview.js'});\n"
            "  if (sel) w.getSelection=()=>({isCollapsed:false, anchorNode:w.document.getElementById('view')});\n"
            "  const fireResize=()=>{(w.winOn.resize||[]).forEach(fn=>fn());};\n"
            "  w.innerWidth=390; fireResize();\n"
            "  run(w, 'PROJ_POP=true; drawNav();');\n"
            "  const openPp=!w.document.getElementById('projpop').hidden && w.document.getElementById('tabbar').innerHTML.includes('aria-expanded=\"true\"');\n"
            "  w.innerHeight=520; fireResize();\n"
            "  const stayPp=run(w,'PROJ_POP') && !w.document.getElementById('projpop').hidden;\n"
            "  w.innerWidth=932; fireResize();\n"
            "  const closedPp=!run(w,'PROJ_POP') && w.document.getElementById('projpop').hidden && !w.document.getElementById('tabbar').innerHTML.includes('aria-expanded=\"true\"');\n"
            "  w.innerWidth=390; fireResize();\n"
            "  const backStayClosed=!run(w,'PROJ_POP') && w.document.getElementById('projpop').hidden;\n"
            "  run(w, 'MORE=true; MORE_EDIT=true; MORE_ERR=\"err\"; drawNav();');\n"
            "  const openMore=!w.document.getElementById('more').hidden && w.document.body.classList.contains('more-open');\n"
            "  w.innerWidth=414; fireResize();\n"
            "  const stayMore=run(w,'MORE') && !w.document.getElementById('more').hidden;\n"
            "  w.innerWidth=932; fireResize();\n"
            "  const closedMore=!run(w,'MORE') && !run(w,'MORE_EDIT') && run(w,'MORE_ERR')==='' && w.document.getElementById('more').hidden && !w.document.body.classList.contains('more-open') && !w.document.getElementById('tabbar').innerHTML.includes('aria-expanded=\"true\"');\n"
            "  return {openPp, stayPp, closedPp, backStayClosed, openMore, stayMore, closedMore};\n"
            "};\n"
            "console.log(JSON.stringify({home: check('#/'), homeSel: check('#/', true), hosts: check('#/hosts')}));\n"
        )
        r = self._run_node(js, {"html": src, "ov": ov})
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.strip())
        for route_name, flags in out.items():
            for k, v in flags.items():
                self.assertTrue(v, f"#1125 {route_name}.{k} 断言失败: {out}")

    def test_announcements_upstream_to_frontend_e2e(self):
        """#1291 上游集成：真实 announcements.change + maint.start + users.view 产出快照直接驱动双页渲染与普通用户裁剪。"""
        from labmon import announcements as AN, config as CF, maint as MT, users as U, util as UT
        boss = U.Ident("boss", "admin", frozenset({"admin", "read", "project"}), "session", "")
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "")
        now_t = UT.now()
        AN.change(boss, "add", {"level": "urgent", "title": "电力检修", "body": "今晚短时切换供电", "ends_at": now_t + 3600, "scope": "all"})
        AN.change(boss, "add", {"level": "warn", "title": "主机B专线维护", "body": "仅主机B可见", "ends_at": now_t + 7200, "scope": "host:srv-b"})
        AN.change(boss, "add", {"level": "info", "title": "未来预告", "body": "两小时后生效", "starts_at": now_t + 7200, "ends_at": now_t + 14400, "scope": "all"})
        MT.start(now_t + 1800, "boss")
        raw_ov = S.overview()
        hosts = [{"id": "srv-a", "label": "主机 A", "ssh": "root@192.0.2.1", "port": 15155, "worker_home": "/root/data1/labmon", "users": ["amy"]},
                 {"id": "srv-b", "label": "主机 B", "ssh": "root@192.0.2.2", "port": 15156, "worker_home": "/root/data1/labmon"}]
        with mock.patch.object(U, "user_hosts", return_value=hosts), mock.patch.object(CF, "pools", return_value={}):
            adm_view = U.view(boss, json.loads(json.dumps(raw_ov)))
            acc = U.access(amy, raw_ov)
            usr_view = U.view(amy, json.loads(json.dumps(raw_ov)), acc)
            pj_snap = {**S.project(), **AN.announcements_view(amy, UT.now())}
        self.assertEqual(len(adm_view["announcements_all"]), 3)
        self.assertTrue(all("by" not in r for r in usr_view["announcements"]))
        self.assertNotIn("announcements_all", usr_view)
        js = (
            "const fs = require('fs'), {mkCtx, run} = require('./tests/pages/dom.js');\n"
            "const payload = JSON.parse(fs.readFileSync(0, 'utf8'));\n"
            "const ovSrc = fs.readFileSync(payload.ovJs, 'utf8'), pgSrc = fs.readFileSync(payload.pgJs, 'utf8');\n"
            "const Oadm = mkCtx(ovSrc, payload.adm, {hash: '#/announcements', filename: 'overview.js'});\n"
            "const Ousr = mkCtx(ovSrc, payload.usr, {hash: '#/', filename: 'overview.js', me: {name: 'amy', role: 'user', role_name: '普通用户', scopes: ['read'], entry: 'lan', entry_name: '内网入口', admin: false, ops: false, write: false}});\n"
            "const Pusr = mkCtx(pgSrc, payload.pj, {filename: 'page.js'});\n"
            "console.log(JSON.stringify({\n"
            "  admTop: Oadm.document.getElementById('top').innerHTML,\n"
            "  admDrw: Oadm.document.getElementById('drwp').innerHTML,\n"
            "  usrTop: Ousr.document.getElementById('top').innerHTML,\n"
            "  pjApp: Pusr.document.getElementById('app').innerHTML,\n"
            "}));\n"
        )
        r = self._run_node(js, {"ovJs": str(self.render_dir / "overview.js"), "pgJs": str(self.render_dir / "page.js"),
                                "adm": adm_view, "usr": usr_view, "pj": pj_snap})
        self.assertEqual(r.returncode, 0, r.stderr)
        dom = json.loads(r.stdout.strip())
        self.assertIn("电力检修", dom["admTop"])
        self.assertIn("未来预告", dom["admDrw"])
        self.assertIn("看板计划维护", dom["admDrw"])
        self.assertIn("电力检修", dom["usrTop"])
        self.assertNotIn("主机B专线维护", dom["usrTop"])
        self.assertIn("还有 1 条 ▾", dom["usrTop"])
        self.assertIn("电力检修", dom["pjApp"])

    def test_cpu_shared_host_hw_summary_upstream(self):
        """#1397 上游集成断言：真实 worker.measure.host_info([], data_root) 经 overview._host_entry 喂给前端 computeHostHwSummary。"""
        from labmon import overview as O
        from labmon.worker import measure as WM
        from tests.pages import snapshots as SN
        info_real = WM.host_info([], str(self.root))
        info_quota = {**info_real, "gpus": [], "cpu_quota": 6, "nproc": 16, "mem": {"limit": 32.0, "used": 4.0}}
        info_nproc = {**info_real, "gpus": [], "cpu_quota": None, "nproc": 12, "mem": {"limit": 48.2, "used": 8.0}}
        hcfg = {"id": "cpu-srv", "label": "纯 CPU 共享机", "ssh": "u@198.51.100.77"}
        e_real = O._host_entry(hcfg, {"status": {"t": SN.NOW, "info": info_real, "running": [], "waiting": []}}, None, False, None, self.root, SN.NOW)
        e_quota = O._host_entry(hcfg, {"status": {"t": SN.NOW, "info": info_quota, "running": [], "waiting": []}}, None, False, None, self.root, SN.NOW)
        e_nproc = O._host_entry(hcfg, {"status": {"t": SN.NOW, "info": info_nproc, "running": [], "waiting": []}}, None, False, None, self.root, SN.NOW)
        js = (
            "const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');\n"
            "const p=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "const ovSrc=fs.readFileSync(p.ovJs,'utf8');\n"
            "const C=mkCtx(ovSrc, p.ov, {hash:'#/', filename:'overview.js'});\n"
            "console.log(JSON.stringify({\n"
            "  real: run(C, `computeHostHwSummary(${JSON.stringify(p.eReal)})`),\n"
            "  quota: run(C, `computeHostHwSummary(${JSON.stringify(p.eQuota)})`),\n"
            "  nproc: run(C, `computeHostHwSummary(${JSON.stringify(p.eNproc)})`),\n"
            "}));\n"
        )
        r = self._run_node(js, {"ovJs": str(self.render_dir / "overview.js"), "ov": SN.overview(),
                                "eReal": e_real, "eQuota": e_quota, "eNproc": e_nproc})
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout.strip())
        self.assertIn("核 CPU", res["real"])
        self.assertEqual(res["quota"], "6 核 CPU · 32G 内存")
        self.assertEqual(res["nproc"], "12 核 CPU · 48G 内存")

    def test_overview_polling_occ_no_jitter(self):
        """#1602 宽窗轮询防抖：加载提示缓存判空、跨代次非 pinned plan 去重与预计结束列等宽。"""
        from tests.pages import snapshots as SN
        js = """
const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');
const p=JSON.parse(fs.readFileSync(0,'utf8'));
const C=mkCtx(fs.readFileSync(p.ovJs,'utf8'), {...p.ov, occ_days:2, occ_plan_more:true, occ_plan_until:p.ov.generated+12*3600, occ_plan_end:p.ov.generated+72*3600}, {hash:'#/', filename:'overview.js'});
run(C, 'TL.cfg.set("tl","day"); TL.v=null; render(true);');
const resolvers=[];
C.__mock=(url)=>new Promise(r=>{if(url.includes('plan_only=1')) resolvers.push(r);});
run(C, 'etagFetch=(url)=>__mock(url); TIMELINE_STORE.inFlight.fullDays=0; TIMELINE_STORE.inFlight.planH=36; TIMELINE_STORE.forecast.chunks=[]; drawTimeline();');
const hintNoCache=C.document.getElementById('tlctl').innerHTML;
run(C, 'TIMELINE_STORE.forecast.chunks=[{from:D.generated+12*3600,until:D.generated+36*3600,occ:{}}]; drawTimeline();');
const hintWithCache=C.document.getElementById('tlctl').innerHTML;
run(C, 'TIMELINE_STORE.forecast.chunks=[]; TIMELINE_STORE.inFlight.planH=0; TIMELINE_STORE.inFlight.planProm=null; TIMELINE_STORE.inFlight.planReqGen=null; TIMELINE_STORE.forecast.gen=null; globalThis.__p=loadOverviewOccPlan(36, {force:true}); drawTimeline();');
const hintInflight=C.document.getElementById('tlctl').innerHTML;
(async()=>{
  const last=resolvers.at(-1); last({notModified:true, body:{}});
  if(await run(C, '__p')) run(C, 'drawTimeline();');
  const hintAfter304=C.document.getElementById('tlctl').innerHTML;
  const g1=p.ov.generated, item=(t0,n,d=7200)=>({p:'p1',n,lane:'l1',t0,t1:t0+d,g:[0],st:'plan'});
  C.__baseOcc={'srv-a':[item(g1+12*3600+60,'dup_a'), item(g1+11*3600,'early_a',3600)]};
  run(C, `TIMELINE_STORE.forecast.gen=${g1}; TIMELINE_STORE.forecast.dataGen=${g1}; TIMELINE_STORE.forecast.until=${g1+36*3600}; TIMELINE_STORE._view=null; TIMELINE_STORE.forecast.chunks=[{from:${g1+12*3600},until:${g1+36*3600},occ:{'srv-a':[${JSON.stringify(item(g1+12*3600+60,'dup_a'))}]}}];`);
  const merged=run(C, `tlStoreMaterialize(__baseOcc, ${g1}, {useChunks:true})["srv-a"]`);
  const lanes=run(C, `tlPack(${JSON.stringify(merged)})`);
  const etaCellHasNum=run(C, 'jobsTable(D.hosts.flatMap(h=>(h.status?.running||[]).map(j=>({...j,h}))), false)').includes('<td class="sm num"');
  console.log(JSON.stringify({hintNoCache,hintWithCache,hintInflight,hintAfter304,dup:merged.filter(x=>x.n==='dup_a').length,early:merged.filter(x=>x.n==='early_a').length,lanes,etaCellHasNum}));
})().catch(e=>{console.error(e); process.exit(1);});
"""
        r = self._run_node(js, {"ovJs": str(self.render_dir / "overview.js"), "ov": SN.overview()})
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout.strip())
        self.assertNotIn("加载更多未来排队中", res["hintNoCache"])
        self.assertNotIn("加载更多未来排队中", res["hintWithCache"])
        self.assertNotIn("加载更多未来排队中", res["hintInflight"])
        self.assertNotIn("加载更多未来排队中", res["hintAfter304"])
        self.assertIn("未来排队取不到", res["hintAfter304"])
        self.assertEqual((res["dup"], res["early"], res["lanes"]), (1, 1, 1))
        self.assertTrue(res["etaCellHasNum"])

    def test_overview_occ_full_plan_complete(self):
        """#1602 TIMELINE_STORE.forecast.planComplete=true 跨代次刷新不并发拉 plan_only，并作废旧请求。"""
        from tests.pages import snapshots as SN
        js = """
const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');
const p=JSON.parse(fs.readFileSync(0,'utf8'));
const g1=p.ov.generated, g2=g1+600;
const C=mkCtx(fs.readFileSync(p.ovJs,'utf8'), {...p.ov, occ_days:2, occ_plan_more:true, occ_plan_until:g1+12*3600, occ_plan_end:g1+72*3600}, {hash:'#/', filename:'overview.js'});
run(C, 'TL.cfg.set("tl","week"); TL.v=null; render(true);');
const calls=[]; let resolveFull=null;
C.__mock=(url)=>{calls.push(url); return new Promise(r=>{if(url.includes('days=7')) resolveFull=r;});};
const item={p:'p1',n:'full_p',lane:'l1',t0:g1+13*3600,t1:g1+15*3600,g:[0],st:'plan'};
run(C, `etagFetch=(url)=>__mock(url); TIMELINE_STORE.fullOcc={'srv-a':[${JSON.stringify(item)}]}; TIMELINE_STORE.history.days=7; TIMELINE_STORE.forecast.planComplete=true; TIMELINE_STORE.history.gen=${g1}; TIMELINE_STORE.forecast.chunks=[{from:${g1+12*3600},until:${g1+36*3600},occ:{}}]; D={...D, generated:${g2}, occ_plan_until:${g2+12*3600}}; ensureOverviewOcc();`);
const crossSrcHasFull=run(C, 'occSource()["srv-a"].some(x=>x.n==="full_p")');
run(C, `TIMELINE_STORE.forecast.chunks=[{from:${g2+12*3600},until:${g2+36*3600},occ:{}}]; TIMELINE_STORE.inFlight.planH=36; TIMELINE_STORE.inFlight.planReq=5;`);
const planReq=run(C, 'TIMELINE_STORE.inFlight.planReq');
(async()=>{
  resolveFull({notModified:false, body:{occ:{'srv-a':[]}, days:7, plan_more:false}});
  await new Promise(r=>setTimeout(r,0));
  const cleared=run(C, '({req:TIMELINE_STORE.inFlight.planReq, chunks:TIMELINE_STORE.forecast.chunks.length, inflightH:TIMELINE_STORE.inFlight.planH, view:TIMELINE_STORE._view})');
  console.log(JSON.stringify({calls, crossSrcHasFull, planReq, cleared}));
})();
"""
        r = self._run_node(js, {"ovJs": str(self.render_dir / "overview.js"), "ov": SN.overview()})
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout.strip())
        self.assertEqual(len([u for u in res["calls"] if "plan_only=1" in u]), 0)
        self.assertEqual(len([u for u in res["calls"] if "days=7" in u]), 1)
        self.assertTrue(res["crossSrcHasFull"])
        self.assertEqual((res["cleared"]["chunks"], res["cleared"]["inflightH"]), (0, 0))
        view = res["cleared"]["view"]
        self.assertTrue(view is None or (view["baseOcc"] == {"srv-a": []} and view["key"].split("|")[3] == "0"))
        self.assertGreater(res["cleared"]["req"], res["planReq"])

    def test_tlshow_preserves_defs_and_settop_morphs(self):
        """#1602 tlShow 重建骨架保留未变 <defs> 原节点引用，setTop 复用 morphHtml 不重写 innerHTML。"""
        from tests.pages import snapshots as SN
        js = """
const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');
const p=JSON.parse(fs.readFileSync(0,'utf8'));
const C=mkCtx(fs.readFileSync(p.ovJs,'utf8'), p.ov, {hash:'#/', filename:'overview.js'});
function sync(par){par.childNodes.forEach((c,i)=>{c.nextSibling=par.childNodes[i+1]||null;});}
function mk(tag, html){
  return {nodeType:1, nodeName:tag, _outer:html, parentNode:null, childNodes:[], nextSibling:null, attrs:{},
    setAttribute(k,v){this.attrs[k]=v;}, getAttribute(k){return this.attrs[k]||null;},
    remove(){const par=this.parentNode; if(!par) return; const i=par.childNodes.indexOf(this); if(i>=0){par.childNodes.splice(i,1); sync(par);} this.parentNode=null;},
    append(...xs){for(const x of xs){x.parentNode=this; this.childNodes.push(x);} sync(this);},
    replaceChildren(...xs){this.childNodes=[]; this.append(...xs);},
    get outerHTML(){return this._outer;}, get firstElementChild(){return this.childNodes[0]||null;}};
}
const defsRef=mk('defs', run(C, 'TL_DEFS')), rootSvg=mk('svg', '<svg></svg>');
rootSvg.append(defsRef, mk('g', 'old'));
let altDefs=false, morphCalls=0, innerSets=0, boxInnerSets=0, lastParts=[];
const box={clientWidth:800, parentNode:null, childNodes:[rootSvg], _tle:new Map([['',rootSvg]]), _tlm:'x', _tls:'old', _tlW:800, _tlp:new Map(), _tlh:null,
  set innerHTML(_){boxInnerSets++;},
  appendChild(frag){for(const x of frag.childNodes) x.parentNode=this;}, querySelector(){return rootSvg;}, querySelectorAll(sel){return sel==='[data-tp]'?lastParts:[];}};
rootSvg.parentNode=box; C.__box=box;
run(C, 'MORPH_OK=true;');
C.document.createElement=(tag)=>tag==='template' ? {content:null, set innerHTML(s){
  lastParts=[...s.matchAll(/data-tp="([^"]+)"/g)].map(m=>({dataset:{tp:m[1]}}));
  const m=s.match(/<defs>[\\s\\S]*?<\\/defs>/), sv=mk('svg', s), df=mk('defs', altDefs?'<defs id="alt"></defs>':(m?m[0]:''));
  sv.append(df, mk('g', '<g data-tp="cp"></g>')); this.content={firstElementChild:sv, childNodes:[sv]};}} : {};
run(C, 'tlShow(__box, [], {});');
const sameRef=rootSvg.firstElementChild===defsRef;
altDefs=true; run(C, 'tlShow(__box, [], {more:"<span>m</span>"});');
const replacedRef=rootSvg.firstElementChild!==defsRef;
C.document.getElementById=(id)=>id==='top'?{set innerHTML(_){innerSets++;}, offsetHeight:40}:null;
run(C, 'morphHtml=()=>{__mc++;}; __mc=0; TOP_LAST="old";');
const changed=run(C, 'setTop("new")');
morphCalls=run(C, '__mc');
console.log(JSON.stringify({sameRef, replacedRef, boxInnerSets, morphCalls, innerSets, changed}));
"""
        r = self._run_node(js, {"ovJs": str(self.render_dir / "overview.js"), "ov": SN.overview()})
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout.strip())
        self.assertTrue(res["sameRef"], "相同 <defs> 必须保留原 DOM 节点引用")
        self.assertTrue(res["replacedRef"], "<defs> 变化时必须更新替换")
        self.assertEqual(res["boxInnerSets"], 0)
        self.assertEqual((res["morphCalls"], res["innerSets"], res["changed"]), (1, 0, True))

    def test_lite_heartbeat_skips_invalidation_and_detects_window_eviction(self):
        """#1724 R1：真实 lite 投影随心跳滑动 timeline_since 时不失配，旧任务真实滑出窗口时立即失效重建。"""
        from labmon import serve as SV
        base = S.project()
        t0 = (int(base["generated"]) // 60) * 60
        old_ts = t0 - 48 * 3600 + 20
        old_job = {"id": "old_edge_job", "lane": base["lanes"][0]["id"], "group": base["groups"][0]["id"],
                   "status": "done", "start_ts": old_ts, "end_ts": old_ts, "log_mtime": old_ts, "dur_min": 1}
        def mk_lite(ts, no_work=None):
            snap = {**base, "generated": ts, "spans": [[t0 - 3600, ts]], "jobs": [old_job, *base["jobs"]]}
            if no_work is not None:
                snap["no_work_since"] = no_work
            C.project_revisions(snap)
            return SV.project_lite_projection(snap)
        l0, l1, l2 = mk_lite(t0), mk_lite(t0 + 15), mk_lite(t0 + 30)
        nw0, nw1 = mk_lite(t0, no_work=t0), mk_lite(t0 + 15, no_work=t0 + 15)
        self.assertEqual(l0["content_rev"], l1["content_rev"])
        self.assertEqual(l0["content_rev"], l2["content_rev"])
        self.assertEqual(l1["lite_meta"]["timeline_since"], l0["lite_meta"]["timeline_since"] + 15)
        self.assertEqual(l0["lite_meta"]["jobs_included"], l1["lite_meta"]["jobs_included"])
        self.assertEqual(l2["lite_meta"]["jobs_included"], l1["lite_meta"]["jobs_included"] - 1)
        self.assertEqual(nw0["content_rev"], nw1["content_rev"])
        js = (
            "const fs=require('fs'),{mkCtx,run}=require('./tests/pages/dom.js');"
            "const p=JSON.parse(fs.readFileSync(0,'utf8'));"
            "const src=fs.readFileSync(p.pgJs,'utf8');"
            "const C=mkCtx(src,p.l0,{filename:'page.js'});"
            "const wallFixed=Math.floor(Date.now()/60000)*60000+1000; C.Date.now=()=>wallFixed;"
            "run(C,'render(); pgResetPerfStats();');"
            "const k0=run(C,'pgDataStructKey(D)'), v0=run(C,'PG_DATA_VER');"
            "C.__l1=p.l1; C.__l2=p.l2; C.__nw0=p.nw0; C.__nw1=p.nw1;"
            "run(C,'setData(__l1); render();');"
            "const st1=run(C,'pgGetPerfStats()'), k1=run(C,'pgDataStructKey(D)'), v1=run(C,'PG_DATA_VER'), now1=run(C,'NOW');"
            "const nwSame=run(C,'pgDataStructKey(__nw0) === pgDataStructKey(__nw1)');"
            "run(C,'pgResetPerfStats(); setData(__l2); render();');"
            "const st2=run(C,'pgGetPerfStats()'), k2=run(C,'pgDataStructKey(D)'), v2=run(C,'PG_DATA_VER');"
            "const hasOld=run(C,'(JOBS_BY_LANE.get(D.lanes[0].id)||[]).some(j=>j.id===\"old_edge_job\")');"
            "console.log(JSON.stringify({k0,k1,k2,v0,v1,v2,now1,st1,st2,nwSame,hasOld,om2:run(C,'D.lite_meta.jobs_omitted')}));"
        )
        r = self._run_node(js, {"pgJs": str(self.render_dir / "page.js"), "l0": l0, "l1": l1, "l2": l2, "nw0": nw0, "nw1": nw1})
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout.strip())
        self.assertEqual(res["k1"], res["k0"])
        self.assertEqual(res["v1"], res["v0"])
        self.assertEqual(res["now1"], t0 + 15)
        self.assertTrue(res["nwSame"])
        for k in ("jobIndexBuilds", "groupsBuilds", "groupDoneSorts", "histBuilds", "depEdgeBuilds", "evIndexBuilds"):
            self.assertEqual(res["st1"][k], 0, f"心跳不应触发 {k}: {res['st1']}")
        self.assertEqual(sum(res["st1"]["secBuilds"].values()), 0, f"同分钟心跳不应重算分区: {res['st1']}")
        self.assertNotEqual(res["k2"], res["k0"])
        self.assertGreater(res["v2"], res["v0"])
        self.assertEqual(res["om2"], l2["lite_meta"]["jobs_omitted"])
        self.assertFalse(res["hasOld"])
        for k in ("jobIndexBuilds", "groupsBuilds", "depEdgeBuilds"):
            self.assertEqual(res["st2"][k], 1, f"滑出旧任务应触发 {k}: {res['st2']}")

    def test_lite_mid_job_inplace_dep_ref_invalidates_struct_key(self):
        """#1726：数组中间已完成任务被 project_lite_projection 原位替换为 dep_ref=True 时结构键变化并同步移除索引。"""
        from labmon import serve as SV
        base = S.project()
        t0 = (int(base["generated"]) // 60) * 60
        lid, gid, pid = base["lanes"][0]["id"], base["groups"][0]["id"], base["id"]
        mid_ts = t0 - 48 * 3600 + 10
        jobs = [
            {"id": "j_head", "lane": lid, "group": gid, "status": "done", "start_ts": t0 - 600, "end_ts": t0 - 300, "log_mtime": t0 - 300, "dur_min": 5},
            {"id": "j_mid_dep", "lane": lid, "group": gid, "status": "done", "start_ts": mid_ts - 60, "end_ts": mid_ts, "log_mtime": mid_ts, "dur_min": 1},
            {"id": "j_tail", "lane": lid, "group": gid, "status": "queued", "deps": [[pid, "j_mid_dep"]], "dur_min": 5},
        ]
        def mk_lite(ts):
            snap = {**base, "generated": ts, "spans": [[t0 - 3600, ts]], "jobs": jobs}
            C.project_revisions(snap)
            return SV.project_lite_projection(snap)
        l0, l1 = mk_lite(t0), mk_lite(t0 + 20)
        self.assertEqual(l0["content_rev"], l1["content_rev"])
        self.assertEqual(len(l0["jobs"]), len(l1["jobs"]))
        self.assertEqual((l0["lite_meta"]["jobs_included"], l0["lite_meta"]["jobs_omitted"]),
                         (l1["lite_meta"]["jobs_included"], l1["lite_meta"]["jobs_omitted"]))
        self.assertFalse(l0["jobs"][1].get("dep_ref"))
        self.assertTrue(l1["jobs"][1].get("dep_ref"))
        js = (
            "const fs=require('fs'),{mkCtx,run}=require('./tests/pages/dom.js');"
            "const p=JSON.parse(fs.readFileSync(0,'utf8'));"
            "const C=mkCtx(fs.readFileSync(p.pgJs,'utf8'),p.l0,{filename:'page.js'});"
            "run(C,'render(); pgResetPerfStats();');"
            "const k0=run(C,'pgDataStructKey(D)'), v0=run(C,'PG_DATA_VER');"
            "const lane0=run(C,'(JOBS_BY_LANE.get(D.lanes[0].id)||[]).some(j=>j.id===\"j_mid_dep\")');"
            "const real0=run(C,'REAL_JOBS.some(j=>j.id===\"j_mid_dep\")');"
            "C.__l1=p.l1; run(C,'setData(__l1); render();');"
            "const k1=run(C,'pgDataStructKey(D)'), v1=run(C,'PG_DATA_VER'), st1=run(C,'pgGetPerfStats()');"
            "const lane1=run(C,'(JOBS_BY_LANE.get(D.lanes[0].id)||[]).some(j=>j.id===\"j_mid_dep\")');"
            "const real1=run(C,'REAL_JOBS.some(j=>j.id===\"j_mid_dep\")');"
            "console.log(JSON.stringify({k0,k1,v0,v1,st1,lane0,real0,lane1,real1}));"
        )
        r = self._run_node(js, {"pgJs": str(self.render_dir / "page.js"), "l0": l0, "l1": l1})
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout.strip())
        self.assertTrue(res["lane0"] and res["real0"])
        self.assertNotEqual(res["k1"], res["k0"])
        self.assertGreater(res["v1"], res["v0"])
        self.assertEqual(res["st1"]["jobIndexBuilds"], 1)
        self.assertFalse(res["lane1"] or res["real1"])

    def test_host_cpu_display_from_worker_apply_cpu_quota(self):
        """容器经真实 host_info + apply_cpu_quota 切为 config 后（仍有 cpu_ns）仍按 cpu_quota 展示；整机（cpu_ns=None）按 nproc + 配额展示。"""
        from labmon import worker as W
        w = W.Worker("h0")
        d = Path(self.root)
        cg1 = d / "cg_v1"
        (cg1 / "cpu").mkdir(parents=True)
        (cg1 / "cpu" / "cpu.cfs_quota_us").write_text("800000\n")
        (cg1 / "cpu" / "cpu.cfs_period_us").write_text("100000\n")
        (cg1 / "cpuacct").mkdir(parents=True)
        (cg1 / "cpuacct" / "cpuacct.usage").write_text("123456789000\n")
        cg2 = d / "cg_v2"
        cg2.mkdir(parents=True)
        (cg2 / "cpu.max").write_text("800000 100000\n")
        (cg2 / "cpu.stat").write_text("usage_usec 987654\n")
        cg_none = d / "cg_none"
        cg_none.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}):
            with mock.patch.object(W.common, "CG", str(cg1)), mock.patch.object(os, "cpu_count", return_value=32):
                info_v1 = W.host_info([], str(d))
            with mock.patch.object(W.common, "CG", str(cg2)), mock.patch.object(os, "cpu_count", return_value=32):
                info_v2 = W.host_info([], str(d))
            with mock.patch.object(W.common, "CG", str(cg_none)), mock.patch.object(os, "cpu_count", return_value=4):
                info_host = W.host_info([], str(d))
        w.apply_cpu_quota(info_v1, {"cpu_quota": 4.0})
        w.apply_cpu_quota(info_v2, {"cpu_quota": 4.0})
        w.apply_cpu_quota(info_host, {"cpu_quota": 2.0})
        info_v1["cpu_used"] = info_v2["cpu_used"] = 4.0
        info_host["cpu_used"] = 3.7
        self.assertEqual(info_v1["cpu_quota_src"], "config")
        self.assertIsNotNone(info_v1["cpu_ns"])
        self.assertEqual(info_v2["cpu_quota_src"], "config")
        self.assertIsNotNone(info_v2["cpu_ns"])
        self.assertEqual(info_host["cpu_quota_src"], "config")
        self.assertIsNone(info_host["cpu_ns"])
        js = (
            "const fs=require('fs'),{mkCtx,run}=require('./tests/pages/dom.js');"
            "const p=JSON.parse(fs.readFileSync(0,'utf8')),src=fs.readFileSync(p.ovJs,'utf8');"
            "const C=mkCtx(src,p.ov,{hash:'#/',filename:'overview.js'});"
            "const out=p.items.map(it=>run(C,'hostCpuDisplay('+JSON.stringify(it)+')'));"
            "console.log(JSON.stringify(out));"
        )
        r = self._run_node(js, {"ovJs": str(self.render_dir / "overview.js"), "ov": S.overview(), "items": [info_v1, info_v2, info_host]})
        self.assertEqual(r.returncode, 0, r.stderr)
        d_v1, d_v2, d_host = json.loads(r.stdout.strip())
        for d_cg in (d_v1, d_v2):
            self.assertFalse(d_cg["softQuota"])
            self.assertEqual((d_cg["total"], d_cg["totalText"], d_cg["quotaNote"]), (4, "4.0", ""))
        self.assertTrue(d_host["softQuota"])
        self.assertEqual((d_host["total"], d_host["totalText"], d_host["quotaNote"]), (4, "4", "配额 2 核"))

    def test_zz_report_elapsed(self):
        """记录整组用时（渲染 + node 进程）：只打印耗时，不把墙钟阈值当正确性断言（#897 1d）。"""
        self.assertGreaterEqual(self.elapsed, 0.0)
        print(f"\n[test_pages] elapsed={self.elapsed:.2f}s", file=sys.stderr)


class PreviewTest(SmallTest):
    """离线预览（tests/pages/preview.py）：快照改名后它不会悄悄坏掉；退出时删掉自己的临时目录。不需要 node。"""

    def setUp(self):
        isolated(self, lan="on")

    # 各组独立构建，避免全部预览累计占用一个 small 用例的时限。新增场景自动进基础组。
    _projects = ("many", "overdue", "longq", "moved", "deps", "par10")
    _pools = ("shared", "scale", "multigpu", "pool_timeline", "pool_backlog")
    _hosts = ("ephemeral", "profiles", "grab", "colab", "colab_invite", "colab_auto_sync")

    def test_build_writes_pages_and_json(self):
        grouped = self._projects + self._pools + self._hosts
        self._check_preview_files(k for k in preview.KINDS if k not in grouped)

    def test_build_project_files(self):
        self._check_preview_files(self._projects)

    def test_build_pool_files(self):
        self._check_preview_files(self._pools)

    def test_build_host_files(self):
        self._check_preview_files(self._hosts)

    def _check_preview_files(self, kinds):
        for kind in kinds:
            with self.subTest(kind), tempfile.TemporaryDirectory() as d:
                ids = preview.build(Path(d), kind)
                self.assertTrue(ids)
                for f in ("index.html", "overview.json", "records.json"):
                    self.assertTrue(Path(d, f).is_file(), f)
                for i in ids:
                    for f in ("index.html", "snapshot.json", "events.json"):
                        self.assertTrue(Path(d, "p", i, f).is_file(), f"p/{i}/{f}")

    def _preview_get(self, directory, path, status=200):
        from io import BytesIO
        req = object.__new__(preview.Handler)
        req.directory, req.prefix = str(directory), "/demo"
        req.command, req.path, req.request_version = "GET", req.prefix + path, "HTTP/1.1"
        req.requestline, req.headers, req.wfile = "GET " + req.path, {}, BytesIO()
        req.log_request = lambda *args: None
        req.do_GET()
        head, body = req.wfile.getvalue().split(b"\r\n\r\n", 1)
        self.assertEqual(int(head.split()[1]), status, path)
        if path == "/api/me":
            self.assertIn(b"Cache-Control: no-store", head)
        return json.loads(body)

    def test_preview_records_query(self):
        from labmon import records, store
        from labmon.http_contract import parse_records_query
        from collections import Counter
        from tests.fixtures import Clock
        with tempfile.TemporaryDirectory() as d, Clock(fixed=S.NOW):
            out = Path(d, "demo")
            out.mkdir()
            rows = [*S.records(), {"kind": "wait", "t": S.NOW, "msg": "等待", "host": "srv-a"}]
            (out / "records.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")
            store.append_events(rows)
            for query in ("", "limit=0", "view=all&cats=1&limit=2", "view=alerts&cats=1", "view=ops&cats_only=1",
                          "cat=report&pending=1&cats=1", "cat=notify&nres=suppressed&cats=1&to=amy",
                          f"host=srv-a&since={S.NOW-500}&before={S.NOW-250}&cats=1", "view=all&days=1&cats_only=1",
                          "view=report&pending=true&cats_only=1&limit=0&before=1", "q=alpha&cats=1"):
                with self.subTest(query=query):
                    path = "/records.json?" + query
                    result = self._preview_get(d, path)
                    q = parse_records_query(path, S.NOW)
                    cats, views = (Counter(), Counter()) if q.cats or q.cats_only else (None, None)
                    data = records.records(host=q.host, who=q.who, cat=q.cat, q=q.q, since=q.since, before=q.before,
                                           limit=q.limit + 1, view=q.view, pending=q.pending, to=q.to, nres=q.nres,
                                           out_cats=cats, out_views=views, cats_only=q.cats_only)
                    expected = {"view": q.view, "cats": cats, "views": views}
                    if q.since:
                        expected["since"] = q.since
                    if not q.cats_only:
                        expected.update(rows=data[:q.limit], more=len(data) > q.limit)
                    self.assertEqual(result, expected)
            for bad in ("limit=-1", "before=inf", "since=nan", "days=-1", "view=bad", "cats_only=x", "pending=2"):
                self.assertIn("error", self._preview_get(d, "/records.json?" + bad, 400))

    def test_build_as_accounts(self):
        """--as（#160）：项目页填 ME，总览按账号取 JSON，/api/me 与登录页写出来；管理员另有 /api/users，普通用户的快照没有组内服务器。"""
        for who in preview.AS:
            with self.subTest(who), tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"LABMON_STATE": d + "/st"}):
                try:
                    out = Path(d, "demo")
                    ids = preview.build(out, "normal", preview.accounts(who))
                    me = json.loads(Path(out, "me.json").read_text(encoding="utf-8"))
                    self.assertEqual(self._preview_get(d, "/api/me"), me)
                    self.assertEqual((me["name"], me["entry"], me["ops"]), {"admin": ("boss", "lan", True), "public": ("boss", "public", False), "user": ("amy", "lan", False), "empty": ("carol", "lan", False)}[who])
                    self.assertEqual(Path(out, "api", "users.json").exists(), who in ("admin", "public"))
                    self.assertIn("用设置码激活", Path(out, "login.html").read_text(encoding="utf-8"))
                    for f in [Path(out, "index.html")] + [Path(out, "p", i, "index.html") for i in ids]:
                        self.assertNotIn("/*__ME__*/null", f.read_text(encoding="utf-8"), f)
                    ov = json.loads(Path(out, "overview.json").read_text(encoding="utf-8"))
                    if who == "empty":
                        self.assertIsNone(ov["fleet"])
                    elif who == "user":
                        self.assertEqual(ov["fleet"]["scope"], "self")
                        self.assertEqual([s["id"] for s in ov["fleet"]["servers"]], ["srv-b"])
                        self.assertEqual([o["name"] for o in ov["disk"]["owners"]], ["OWNER", "公共"])
                        self.assertTrue(Path(out, "fleet", "srv-b.json").is_file())
                    else:
                        self.assertIsNotNone(ov["fleet"])
                    if who in ("user", "empty"):
                        self.assertEqual(ids, ["proj-a"] if who == "user" else [])
                    else:       # 管理员只看本人与无主项目（users.admin_projects，#479）：预览得给 boss 留一个，项目页才打得开
                        self.assertEqual(ids, ["proj-b"])
                    self.assertEqual(sorted(ids), sorted(p["id"] for p in ov.get("projects") or []))
                    for i in ids:
                        self.assertTrue(Path(out, "p", i, "index.html").is_file(), f"p/{i}/index.html")
                    self.assertNotIn("假口令", json.dumps(me, ensure_ascii=False))
                finally:
                    from labmon import store as _store
                    _store.close_all()

    def test_build_multigpu_admin_and_user_privacy(self):
        """#889 PR3：preview.py --kind multigpu 支持管理员与普通用户双视角静态导出，且普通用户脱敏严禁泄露他人留卡/排队明细。"""
        for who in ("admin", "user"):
            with self.subTest(who), tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"LABMON_STATE": d + "/st"}):
                try:
                    out = Path(d, "site")
                    ids = preview.build(out, "multigpu", preview.accounts(who))
                    self.assertTrue(ids)
                    ov = json.loads(Path(out, "overview.json").read_text(encoding="utf-8"))
                    self.assertTrue(any(len((h.get("status") or {}).get("info", {}).get("gpus") or []) == 8 for h in ov.get("hosts") or []))
                    h4 = next(h for h in ov["hosts"] if h["id"] == "gpu4-a")
                    hs = ((h4.get("status") or {}).get("room") or {}).get("hold_summary") or []
                    self.assertTrue(hs, f"{who} 视角 4 卡机应包含 hold_summary")
                    if who == "user":
                        raw = json.dumps(ov, ensure_ascii=False)
                        self.assertNotIn("bob_mp4_excl", raw)
                        self.assertNotIn("sec_repo", raw)
                        self.assertNotIn("holds", (h4.get("status") or {}).get("room") or {})
                        self.assertNotIn("gholds", (h4.get("status") or {}).get("room") or {})
                        self.assertIn("为 4 卡独占任务排空留卡", hs[0]["label"])
                    for i in ids:
                        self.assertTrue(Path(out, "p", i, "index.html").is_file())
                    if who == "admin":
                        self.assertIn("proj-member", ov.get("proj_meta") or {})
                        self.assertTrue(Path(out, "p", "proj-member", "index.html").is_file())
                    else:
                        self.assertFalse(Path(out, "p", "proj-member").exists())
                finally:
                    from labmon import store as _store
                    _store.close_all()

    def test_build_trust_admin_and_user_privacy(self):
        """#1619：preview.py --kind trust 支持管理员与普通用户双视角，透传 est_kind 与 occ_meta 且普通用户不泄露无权主机。"""
        for who in ("admin", "user"):
            with self.subTest(who), tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"LABMON_STATE": d + "/st"}):
                try:
                    out = Path(d, "site")
                    preview.build(out, "trust", preview.accounts(who))
                    ov = json.loads(Path(out, "overview.json").read_text(encoding="utf-8"))
                    meta = ov.get("occ_meta") or {}
                    self.assertIn("srv-a", meta)
                    self.assertEqual((meta["srv-a"].get("gap") or {}).get("kind"), "par_limited")
                    self.assertTrue(any(r.get("est_kind") == "rough" for r in (ov.get("occ") or {}).get("srv-a") or []))
                    if who == "admin":
                        self.assertEqual((meta.get("srv-b") or {}).get("reuse"), "budget")
                        self.assertTrue(any(r.get("est_kind") == "overrun" for r in (ov.get("occ") or {}).get("srv-b") or []))
                    else:
                        self.assertNotIn("srv-b", meta)
                        self.assertNotIn("srv-b", ov.get("occ") or {})
                finally:
                    from labmon import store as _store
                    _store.close_all()

    def test_build_announcements_all_accounts(self):
        """#1291：preview.py --kind announcements 在 admin/public/user/empty 四种账号下均可构建且严格裁剪 target_pause、范围与管理列表。"""
        for who in preview.AS:
            with self.subTest(who), tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"LABMON_STATE": d + "/st"}):
                try:
                    out = Path(d, "site")
                    ids = preview.build(out, "announcements", preview.accounts(who, kind="announcements"))
                    ov = json.loads(Path(out, "overview.json").read_text(encoding="utf-8"))
                    ann_api = json.loads(Path(out, "api", "announcements.json").read_text(encoding="utf-8"))
                    if who in ("admin", "public"):
                        self.assertEqual(len(ov["announcements_all"]), 5)
                        self.assertEqual(len(ann_api["all"]), 5)
                        self.assertTrue(any(r["source"] == "target_pause" for r in ov["announcements"]))
                    elif who == "user":
                        self.assertNotIn("announcements_all", ov)
                        self.assertNotIn("all", ann_api)
                        self.assertTrue(all("by" not in r for r in ov["announcements"]))
                        self.assertTrue(any(r["source"] == "target_pause" for r in ov["announcements"]))
                        self.assertTrue(any(r["scope"] == "pool:pool" and r["source"] == "manual" for r in ov["announcements"]))
                    else:
                        self.assertNotIn("announcements_all", ov)
                        self.assertFalse(any(r["scope"] == "pool:pool" for r in ov["announcements"]))
                    for i in ids:
                        ps = json.loads(Path(out, "p", i, "snapshot.json").read_text(encoding="utf-8"))
                        self.assertTrue(ps["announcements"])
                        self.assertTrue(all("by" not in r for r in ps["announcements"]))
                finally:
                    from labmon import store as _store
                    _store.close_all()

    def test_build_pool_backlog_streaming_admin_and_user(self):
        """#1253：preview.py --kind pool_backlog 支持管理员与普通用户双视角，写出首屏轻量视窗与按需流式全量数据且普通用户零泄露。"""
        from tests import fixtures
        for who in ("admin", "user"):
            with self.subTest(who):
                tmp = fixtures.isolated(self)
                out = tmp / "site"
                ids = preview.build(out, "pool_backlog", preview.accounts(who))
                self.assertTrue(ids)
                ov = json.loads((out / "overview.json").read_text(encoding="utf-8"))
                self.assertTrue(ov.get("occ_plan_more"))
                self.assertGreater(ov.get("occ_plan_end") or 0, ov.get("occ_plan_until") or 0)
                full_occ = json.loads((out / "api" / "overview" / "occ_full.json").read_text(encoding="utf-8"))
                q_all = json.loads((out / "api" / "pool" / "shared" / "queue_all.json").read_text(encoding="utf-8"))
                self.assertEqual(q_all["total"], 263)
                if who == "admin":
                    all_names = {r["n"] for rows in full_occ["occ"].values() for r in rows if r.get("st") == "plan"}
                    self.assertIn("vip_4gpu_excl", all_names)
                    self.assertIn("vip_late_4gpu", all_names)
                    self.assertIn("pool_far_2gpu", all_names)
                else:
                    raw_txt = json.dumps(q_all, ensure_ascii=False) + json.dumps(full_occ, ensure_ascii=False)
                    self.assertNotIn("eval_000", raw_txt)
                    self.assertNotIn("scan_002", raw_txt)
                    self.assertNotIn("pool_far_2gpu", raw_txt)
                    self.assertIn("vip_4gpu_excl", raw_txt)

    def test_build_member_colors_dual_view_strict_consistency_and_no_near_pairs(self):
        """#1251 双视角回归：member_colors 在普通用户/管理员 × 总览/算力池/项目页/共享盘跨页同人 100% 同色，同屏零撞色且无近色对。"""
        from labmon import config as CF

        built = {}
        for who in ("user", "admin"):
            with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"LABMON_STATE": d + "/st"}):
                try:
                    out = Path(d, "site")
                    preview.build(out, "member_colors", preview.accounts(who))
                    built[who] = {
                        "ov": json.loads(Path(out, "overview.json").read_text(encoding="utf-8")),
                        "ps": json.loads(Path(out, "p", "proj-a", "snapshot.json").read_text(encoding="utf-8")),
                        "ev": json.loads(Path(out, "p", "proj-a", "events.json").read_text(encoding="utf-8")),
                    }
                finally:
                    from labmon import store as _store
                    _store.close_all()
        u_ov, u_ps, u_ev = built["user"]["ov"], built["user"]["ps"], built["user"]["ev"]
        a_ov, a_ps, a_ev = built["admin"]["ov"], built["admin"]["ps"], built["admin"]["ev"]
        # 1) 同一人跨视角（普通用户 vs 管理员）与跨页（总览 / 算力池 / 项目页 / 共享盘）严格同色
        for nm in ("OWNER", "PERSON3", "Carol"):
            self.assertEqual(u_ov["person_colors"][nm], a_ov["person_colors"][nm], f"{nm} 双视角人色不一致")
            self.assertIn(u_ov["person_colors"][nm], CF.PALETTE)
        for nm in ("PERSON3", "Carol"):
            self.assertEqual(u_ev["person_colors"][nm], u_ov["person_colors"][nm], f"{nm} 普通用户项目页与总览不一致")
        for nm, col in (a_ov.get("disk") or {}).get("colors", {}).items():
            if nm in a_ov["person_colors"]:
                self.assertEqual(col, a_ov["person_colors"][nm], f"{nm} 共享盘色与人主色不一致")
        # 2) 一人一项目默认锚定所属人主色，且项目页主组 alpha_ 与项目主色一致
        self.assertEqual(u_ov["colors"]["proj-a"], u_ov["person_colors"]["OWNER"])
        self.assertEqual(u_ps["project_color"], u_ov["person_colors"]["OWNER"])
        self.assertEqual(u_ps["groups"][0]["color"], u_ov["person_colors"]["OWNER"])
        self.assertEqual(a_ps["project_color"], a_ov["person_colors"]["OWNER"])
        self.assertEqual(a_ov["colors"]["proj-member"], a_ov["person_colors"]["PERSON3"])
        self.assertEqual(a_ov["colors"]["proj-carol"], a_ov["person_colors"]["Carol"])
        self.assertEqual(a_ev["colors"]["proj-member"], a_ov["person_colors"]["PERSON3"])
        self.assertEqual(a_ev["colors"]["proj-carol"], a_ov["person_colors"]["Carol"])
        # 3) 管理员总览全部项目与普通用户总览全部主体、项目页主组+队友两两互异且 Lab ΔE >= 25.0（无近色对）
        for label, cols in (
            ("管理员总览", [a_ov["colors"][k] for k in ("proj-a", "proj-b", "proj-member", "proj-carol")]),
            ("普通用户总览", [u_ov["colors"]["proj-a"], u_ov["person_colors"]["PERSON3"], u_ov["person_colors"]["Carol"]]),
            ("普通用户项目页", [u_ps["groups"][0]["color"], u_ev["person_colors"]["PERSON3"], u_ev["person_colors"]["Carol"]]),
        ):
            self.assertEqual(len(set(cols)), len(cols), f"{label} 存在撞色：{cols}")
            for i, c1 in enumerate(cols):
                for j in range(i + 1, len(cols)):
                    self.assertGreaterEqual(CF.color_lab_distance(c1, cols[j]), 25.0, f"{label} 近色对：{c1} vs {cols[j]}")

    def test_main_removes_tmp_dir(self):
        """Ctrl-C 正常退出、端口被占给一句中文提示退出，临时目录都删掉；SIGTERM、SIGHUP 都接住；环境变量只在 main 里改。"""
        made = []
        real = tempfile.mkdtemp

        def mkdtemp(**kw):
            made.append(real(**kw))
            return made[-1]

        for err in (KeyboardInterrupt, OSError):
            srv = mock.Mock()
            srv.return_value.serve_forever.side_effect = KeyboardInterrupt
            if err is OSError:
                srv.side_effect = OSError("Address already in use")
            with self.subTest(err.__name__), mock.patch.dict(os.environ), mock.patch.object(sys, "argv", ["preview.py", "--port", "8798"]), \
                    mock.patch.object(preview.tempfile, "mkdtemp", mkdtemp), mock.patch.object(preview, "ThreadingHTTPServer", srv), \
                    mock.patch.object(preview.signal, "signal") as sig, redirect_stdout(StringIO()):
                if err is OSError:
                    with self.assertRaises(SystemExit) as cm:
                        preview.main()
                    self.assertIn("端口 8798 用不了", str(cm.exception.code))
                else:
                    preview.main()
                want_sigs = {signal.SIGTERM}
                if hasattr(signal, "SIGHUP"):
                    want_sigs.add(signal.SIGHUP)
                self.assertEqual({c.args[0] for c in sig.call_args_list}, want_sigs)
                self.assertTrue(Path(made[-1]).name.startswith("labmon-preview-"))
                self.assertFalse(os.path.exists(made[-1]), "临时目录没删")


class BarAlignCssTest(SmallTest):
    """#1124：横条右侧文字宽与弹性条解耦，防止同组进度条/保底竖线受文字长短挤压错位。"""

    def test_pool_member_and_rack_bars_use_fixed_tracks(self):
        css = (C.HERE / "overview.css").read_text(encoding="utf-8")
        # 成员实时用量：桌面端与中屏左右列均定宽（禁 auto 挤压中间条），窄屏 ≤680px 保持进度条占满整行
        m_row = re.search(r"^\.pm-row\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_row)
        self.assertRegex(m_row.group(1), r"grid-template-columns:\s*\d+px\s+minmax\(0,\s*1fr\)\s+\d+px\s*;")
        self.assertNotIn("auto", m_row.group(1))
        m_stat = re.search(r"^\.pm-stat\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_stat)
        self.assertIn("min-width: 0", m_stat.group(1))
        self.assertNotIn("white-space: nowrap", m_stat.group(1))
        self.assertRegex(
            css,
            r"@media\s*\(max-width:\s*1120px\)\s*and\s*\(min-width:\s*681px\)\s*\{[^}]*\.pm-row\s*\{\s*grid-template-columns:\s*\d+px\s+minmax\(0,\s*1fr\)\s+\d+px;",
        )
        m_narrow = re.search(r"@media\s*\(max-width:\s*680px\)\s*\{([\s\S]*?)\n\}", css)
        self.assertIsNotNone(m_narrow)
        self.assertIn(".pm-bar-wrap { grid-column: 1 / -1; order: 3; }", m_narrow.group(1))
        # #1130：普通用户本人高亮行用对称负外边距 + 内边距 + inset 描边，保持与同行 0.0px 对齐且左侧不撑爆
        m_self = re.search(r"^\.pm-row\.is-self\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_self)
        self.assertIn("margin: 0 -6px", m_self.group(1))
        self.assertIn("padding: 4px 6px", m_self.group(1))
        self.assertIn("box-shadow: inset 3px 0 0 var(--pc, var(--accent))", m_self.group(1))
        m_who = re.search(r"^\.pm-who\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_who)
        self.assertIn("overflow: hidden", m_who.group(1))
        self.assertRegex(css, re.compile(r"^\.badge\.pm-me\s*\{[^}]*flex:\s*none", re.M))
        self.assertRegex(css, re.compile(r"^\.badge\.pm-w\s*\{[^}]*flex:\s*none", re.M))
        self.assertRegex(css, re.compile(r"^\.badge\.pm-dev\s*\{", re.M))
        self.assertRegex(css, re.compile(r"^\.pm-who\s+\.fav\.pm-anon-av\s*\{[^}]*border-radius:\s*50%", re.M))
        # 机架单卡槽「算/存」与机架 CPU/内存行：Grid 定宽右列，8 卡槽中列允许缩至 0 不裁掉右值
        m_ps = re.search(r"^\.ps-brow\s*\{([^}]+)\}", css, re.M)
        m_psc8 = re.search(r"^\.pslots\.c8\s+\.ps-brow\s*\{([^}]+)\}", css, re.M)
        m_cpu = re.search(r"^\.prc-cpu-row\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_ps)
        self.assertIsNotNone(m_psc8)
        self.assertIsNotNone(m_cpu)
        self.assertRegex(m_ps.group(1), r"grid-template-columns:\s*\d+px\s+minmax\(0,\s*1fr\)\s+\d+px\s*;")
        self.assertRegex(m_psc8.group(1), r"grid-template-columns:\s*\d+px\s+minmax\(0,\s*1fr\)\s+\d+px\s*;")
        m_cpu_w = re.search(r"grid-template-columns:\s*\d+px\s+minmax\(\d+px,\s*1fr\)\s+(\d+)px\s*;", m_cpu.group(1))
        self.assertIsNotNone(m_cpu_w)
        self.assertGreaterEqual(int(m_cpu_w.group(1)), 90)
        # 移动端（≤860px）项目行份额条独占次行全宽，不受同行 prow-meta 长度挤压
        m_mob = re.search(r"@media\s*\(max-width:\s*860px\)\s*\{([\s\S]*?)\n\}", css)
        self.assertIsNotNone(m_mob)
        self.assertRegex(m_mob.group(1), r"\.prow-share\s*\{[^}]*flex:\s*0\s+0\s+100%")

    def test_shared_bar_val_widths_used_across_modules(self):
        css = (C.HERE / "overview.css").read_text(encoding="utf-8")
        m_base = re.search(r"^\.bar-val\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_base)
        self.assertIn("flex: none", m_base.group(1))
        self.assertIn("text-align: right", m_base.group(1))
        for cls, min_em in (("w-share", 6.0), ("w-prog", 7.5), ("w-dk", 4.5), ("w-dkg", 6.5)):
            m_w = re.search(rf"^\.bar-val\.{cls}\s*\{{([^}}]+)\}}", css, re.M)
            self.assertIsNotNone(m_w, cls)
            m_val = re.search(r"width:\s*([\d.]+)em\s*;", m_w.group(1))
            self.assertIsNotNone(m_val, cls)
            self.assertGreaterEqual(float(m_val.group(1)), min_em, cls)
        core_js = (C.HERE / "overview_js" / "core.js").read_text(encoding="utf-8")
        sched_js = (C.HERE / "overview_js" / "sched.js").read_text(encoding="utf-8")
        storage_js = (C.HERE / "overview_js" / "storage.js").read_text(encoding="utf-8")
        home_js = (C.HERE / "overview_js" / "home.js").read_text(encoding="utf-8")
        self.assertGreaterEqual(len(re.findall(r'\bbar-val w-share(?=["\s])', core_js + sched_js)), 2)
        self.assertRegex(storage_js, r'\bbar-val w-dkg(?=["\s])')
        self.assertRegex(storage_js, r'\bbar-val w-dk(?=["\s])')
        self.assertGreaterEqual(len(re.findall(r'\bbar-val w-prog(?=["\s])', home_js)), 2)
        self.assertIn('bar-val w-prog" ${tip(`${pr[0]}/${pr[1]}`)}', home_js)


class MobileTextAdjustTest(SmallTest):
    """#1125：全仓入口 HTML/CSS 统一设置 text-size-adjust: 100%，对齐 viewport-fit=cover 与跨断点弹层收口。"""

    ENTRY_STYLES = (
        "labmon/overview.css",
        "labmon/page.css",
        "labmon/login.html",
        "docs/intro.html",
        "docs/workflow.html",
    )

    def test_all_entry_pages_set_text_size_adjust_100(self):
        root = Path(ROOT)
        html_rule = re.compile(
            r"html\s*\{[^}]*-webkit-text-size-adjust\s*:\s*100%[^}]*text-size-adjust\s*:\s*100%[^}]*\}",
            re.S,
        )
        for rel in self.ENTRY_STYLES:
            text = (root / rel).read_text(encoding="utf-8")
            with self.subTest(rel):
                self.assertRegex(text, html_rule, f"{rel} 缺少 html 根规则 100% text-size-adjust")
                self.assertNotRegex(text, r"text-size-adjust\s*:\s*none", f"{rel} 不得使用 none 禁用无障碍缩放")
        for rel in ("labmon/overview.html", "labmon/page.html", "labmon/login.html"):
            text = (root / rel).read_text(encoding="utf-8")
            with self.subTest(rel):
                self.assertIn("viewport-fit=cover", text, f"{rel} 缺少 viewport-fit=cover")

    def test_app_js_desktop_breakpoint_closes_mobile_nav(self):
        app_js = (Path(ROOT) / "labmon/overview_js/app.js").read_text(encoding="utf-8")
        self.assertIn("function closeMobileNav()", app_js)
        self.assertIn('if (vp === "d") closeMobileNav();', app_js)


class FleetCardOverflowCssTest(SmallTest):
    """#1137：平台服务器卡片防溢出、池标题自然折行、副标尾部省略与主机卡片墙同排对齐守卫。"""

    def test_fleet_card_and_grab_chip_overflow_guards(self):
        css = (C.HERE / "overview.css").read_text(encoding="utf-8")
        m_fc = re.search(r"^\.fc\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_fc)
        self.assertIn("min-width: 0", m_fc.group(1))
        self.assertIn("overflow: hidden", m_fc.group(1))
        m_ft = re.search(r"^\.fc-ft\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_ft)
        self.assertIn("min-width: 0", m_ft.group(1))
        m_ft_b = re.search(r"^\.fc-ft \.badge, \.fc-ft \.chip, \.fc-ft \.heat\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_ft_b)
        for prop in ("max-width: 100%", "overflow: hidden", "text-overflow: ellipsis"):
            self.assertIn(prop, m_ft_b.group(1))
        m_gc = re.search(r"^\.badge\.grab-chip\s*\{([^}]+)\}", css, re.M)
        m_gt = re.search(r"^\.grab-chip-txt\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_gc)
        self.assertIsNotNone(m_gt)
        self.assertIn("max-width: 100%", m_gc.group(1))
        self.assertIn("overflow: hidden", m_gc.group(1))
        for prop in ("overflow: hidden", "text-overflow: ellipsis", "white-space: nowrap"):
            self.assertIn(prop, m_gt.group(1))
        # 全仓卡片容器长徽章防溢出清盘
        for sel in (".hc-hd .badge, .hc-tags .badge, .hc-qtags .badge", ".grab-hd-l .badge, .grab-hd-l .chip",
                    ".prc-hd .badge, .prc-hd .prc-sp", ".prow-badges .badge", ".pl-t .badge, .pl-t .chip", ".people-meta .badge"):
            m = re.search(rf"^{re.escape(sel)}\s*\{{([^}}]+)\}}", css, re.M)
            self.assertIsNotNone(m, sel)
            self.assertIn("max-width: 100%", m.group(1), sel)
            self.assertIn("text-overflow: ellipsis", m.group(1), sel)

    def test_pg_hd_wrap_fc_ad_ltr_and_hwall_align_guards(self):
        css = (C.HERE / "overview.css").read_text(encoding="utf-8")
        # 池分组标题 .pg-hd 与父容器自然折行、绝不右侧裁切
        self.assertRegex(css, re.compile(r"^\.pg\s*\{[^}]*min-width:\s*0", re.M))
        m_pghd = re.search(r"^\.pg-hd\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_pghd)
        self.assertIn("flex-wrap: wrap", m_pghd.group(1))
        self.assertIn("min-width: 0", m_pghd.group(1))
        m_pgch = re.search(r"^\.pg-hd > b, \.pg-hd > \.sm\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_pgch)
        for prop in ("min-width: 0", "max-width: 100%", "overflow-wrap: anywhere"):
            self.assertIn(prop, m_pgch.group(1))
        # .fc-ad 取消 direction: rtl 左省略，改为正常尾部省略
        m_ad = re.search(r"^\.fc-ad\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_ad)
        self.assertNotIn("direction: rtl", m_ad.group(1))
        self.assertNotIn("direction: rtl", css)
        self.assertIn("min-width: 0", m_ad.group(1))
        # 主机卡片墙 .hwall 同排内容底部水平齐平（纯 CSS Flex）
        m_hcmain = re.search(r"^\.hc-main\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_hcmain)
        self.assertIn("flex: 1", m_hcmain.group(1))
        self.assertIn("flex-direction: column", m_hcmain.group(1))
        self.assertRegex(css, re.compile(r"^\.hwall \.hc-hd\s*\{[^}]*margin-bottom:\s*auto", re.M))


class TimelineSelfFocusCssTest(SmallTest):
    """#1255：总览时间线本人结构强调、交互式图例换行无障碍与仅聚焦态淡化守卫。"""

    def test_timeline_legend_and_focus_dim_css_rules(self):
        css = (C.HERE / "overview.css").read_text(encoding="utf-8")
        m_leg = re.search(r"^#tllegend\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_leg)
        self.assertIn("flex-wrap: wrap", m_leg.group(1))
        m_btn = re.search(r"^#tllegend \.tl-leg-btn\s*\{([^}]+)\}", css, re.M)
        self.assertIsNotNone(m_btn)
        self.assertIn("max-width: 100%", m_btn.group(1))
        self.assertRegex(css, r"#tllegend \.tl-leg-btn:focus-visible\s*\{[^}]*outline:")
        self.assertRegex(css, r"#tllegend \.tl-me-tag\s*\{")
        # 仅主动聚焦态（#tlbox.tl-focusing）淡化非目标条，默认态不对他人降透明
        self.assertRegex(css, r"#tlbox\.tl-focusing \.tl-occ\.tl-dim\s*\{[^}]*opacity:\s*\.15")
        self.assertNotRegex(css, r"^#tlbox \.tl-occ\.tl-dim\s*\{", re.M)

    def test_timeline_self_focus_docs_synced(self):
        zh, en = [json.loads((C.HERE / "locales" / lang / "help.json").read_text(encoding="utf-8")) for lang in ("zh-CN", "en")]
        wb_md = (Path(ROOT) / "docs" / "workbench.md").read_text(encoding="utf-8")
        intro_html = (Path(ROOT) / "docs" / "intro.html").read_text(encoding="utf-8")
        self.assertIn("实色竖杠", zh["tip_home_tl_def"])
        self.assertIn("置顶标「我」", zh["tip_home_tl_p1"])
        self.assertIn("your bars have a left bar", en["tip_home_tl_def"])
        self.assertIn("pins first as “Me”", en["tip_home_tl_p1"])
        self.assertIn("for its timeline", en["sec_quickstart_b3_1"])
        self.assertIn("满饱和 `3px` 实色竖杠", wb_md)
        self.assertIn("固定置顶并轻标「我」", wb_md)
        self.assertIn("左端带实色竖杠", intro_html)


class HostMaintenancePageTest(LargeTest):
    """#1369 PR2：主机维护唯一徽标/横幅、主机卡与共享主机卡展示、详情抽屉权限隔离与离线预览。"""

    def _run_maint_node(self, js, payload):
        return _node(["-e", js], input=json.dumps(payload), cwd=ROOT)

    def test_host_maint_badge_banner_and_cards(self):
        from pages import snapshots as S
        ov = S.overview_host_maint()
        html = C.render_offline("overview.html", ov)
        js = (
            "const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');\n"
            "const p=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "const m=p.html.match(/<script>([\\s\\S]*)<\\/script>/);\n"
            "const me={name:'boss',admin:true,entry:'lan',ops:true,scopes:['admin']};\n"
            "const w=mkCtx(m[1], p.ov, {hash:'#/hosts',filename:'overview.js',live:true,me});\n"
            "const hcDrn=run(w,'hostCard(D.hosts.find(h=>h.id===\"win-shared\"),{mode:\"hosts\"})');\n"
            "const hcBlk=run(w,'hostCard(D.hosts.find(h=>h.id===\"srv-a\"),{mode:\"page\"})');\n"
            "const hcRsk=run(w,'hostCard(D.hosts.find(h=>h.id===\"win-risk\"),{mode:\"hosts\"})');\n"
            "const shPg=run(w,'(() => { location.hash=\"#/pool/shared\"; return poolPage(); })()');\n"
            "const svc=run(w,'svcCard()');\n"
            "const alBlk=run(w,'alertsOf(D.hosts.find(h=>h.id===\"srv-a\")).map(a=>a.msg)');\n"
            "const stReb=run(w,'hostState({id:\"x\",label:\"x\",error:\"ssh timeout\",maintenance:{state:\"rebooting\",reason:\"等待重启\"}}, D.generated)');\n"
            "console.log(JSON.stringify({\n"
            "  drnCard: hcDrn.includes('维护排空中') && hcDrn.includes('data-maint-banner=\"draining\"'),\n"
            "  blkCard: hcBlk.includes('维护已熔断') && hcBlk.includes('data-maint-banner=\"blocked\"'),\n"
            "  rskCard: hcRsk.includes('待重启风险') && hcRsk.includes('data-maint-banner=\"idle\"'),\n"
            "  sharedPool: shPg.includes('win-shared') && shPg.includes('维护排空中') && shPg.includes('data-maint-banner=\"draining\"'),\n"
            "  svcRisk: svc.includes('高风险') && svc.includes('待重启且更新可能自动重启'),\n"
            "  blkAlert: alBlk.some(x=>x.includes('维护已熔断')),\n"
            "  rebSoft: stReb.code==='prep' && stReb.detail==='重启中',\n"
            "}));\n"
        )
        proc = self._run_maint_node(js, {"html": html, "ov": ov})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"#1369 维护卡片/状态断言失败 {k}: {res}")

    def test_host_maint_drawer_permissions_and_actions(self):
        from pages import snapshots as S
        ov = S.overview_host_maint()
        html = C.render_offline("overview.html", ov)
        js = (
            "const fs=require('fs'), {mkCtx, run, fire}=require('./tests/pages/dom.js');\n"
            "const p=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "const m=p.html.match(/<script>([\\s\\S]*)<\\/script>/);\n"
            "const mk=(me)=>mkCtx(m[1], p.ov, {hash:'#/hosts',filename:'overview.js',live:true,me});\n"
            "const wU=mk({name:'amy',admin:false,entry:'lan',ops:false,scopes:['project'],hosts:['win-shared','srv-a']});\n"
            "const wP=mk({name:'boss',admin:true,entry:'public',ops:false,scopes:['admin']});\n"
            "const wA=mk({name:'boss',admin:true,entry:'lan',ops:true,scopes:['admin']});\n"
            "run(wA,'HMAINT.byHost[\"srv-a\"]={data:{state:\"blocked\",blocked:true,failures:2,last_error:\"pause_unverified\",can_reset:true},at:Date.now()};');\n"
            "run(wA,'HMAINT.byHost[\"win-shared\"]={data:{state:\"draining\",running:2,can_cancel:true,action:\"install_and_reboot\",source:\"pause_expiry\"},at:Date.now()};');\n"
            "run(wA,'HMAINT.byHost[\"win-risk\"]={data:{state:\"idle\",reboot_risk:true},at:Date.now()};');\n"
            "const uDrw=run(wU,'hostDrawer(\"win-shared\")');\n"
            "const pDrw=run(wP,'hostDrawer(\"win-shared\")');\n"
            "const aBlk=run(wA,'hostDrawer(\"srv-a\")');\n"
            "const aDrn=run(wA,'hostDrawer(\"win-shared\")');\n"
            "const aStartPop=run(wA,'(() => { POP={k:\"hm-start\",id:\"win-risk\",hmAction:\"manual\"}; const s=hostDrawer(\"win-risk\"); POP=null; return s; })()');\n"
            "const aSchedPop=run(wA,'(() => { POP={k:\"hm-sched\",id:\"win-risk\",hmAction:\"manual\",hmDur:5,until:\"\"}; const s=hostDrawer(\"win-risk\"); POP=null; return s; })()');\n"
            "run(wA,'location.hash=DH.host(\"win-risk\"); render(false);');\n"
            "const beforeClick=run(wA,'document.getElementById(\"drwp\").innerHTML.includes(\"确认开始\")');\n"
            "const btn={disabled:false,dataset:{hmaintPop:'hm-start',hid:'win-risk'},closest:s=>s==='[data-hmaint-pop]'?btn:s==='.popw'?btn:null};\n"
            "fire(wA,'click',btn);\n"
            "const afterClick=run(wA,'document.getElementById(\"drwp\").innerHTML.includes(\"确认开始\")');\n"
            "const clickOpensPop=!beforeClick && afterClick;\n"
            "console.log(JSON.stringify({\n"
            "  userPublicOnly: uDrw.includes('维护排空中') && !uDrw.includes('data-hmaint-pop') && !uDrw.includes('pause_unverified'),\n"
            "  pubLanTip: pDrw.includes('请在内网入口管理主机维护') && !pDrw.includes('data-hmaint-pop'),\n"
            "  admReset: aBlk.includes('解除熔断') && aBlk.includes('未能核实暂停更新生效') && aBlk.includes('data-hmaint-pop=\"hm-reset\"'),\n"
            "  admCancel: aDrn.includes('取消维护') && aDrn.includes('安装更新并按需重启') && aDrn.includes('data-hmaint-pop=\"hm-cancel\"'),\n"
            "  admStartWinTask: aStartPop.includes('data-hmaint-go=\"start\"') && aStartPop.includes('data-hmaint-act=\"install_and_reboot\"') && aStartPop.includes('data-hmaint-act=\"refresh_pause\"'),\n"
            "  admSchedSegDur: aSchedPop.includes('class=\"seg\"') && aSchedPop.includes('data-hmaint-dur=\"5\"') && !aSchedPop.includes('id=\"hm-dur\"'),\n"
            "  clickOpensPop,\n"
            "}));\n"
        )
        proc = self._run_maint_node(js, {"html": html, "ov": ov})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"#1369 维护抽屉权限/操作断言失败 {k}: {res}")

    def test_preview_host_maint_dual_view(self):
        for who in ("admin", "public", "user"):
            with self.subTest(who), tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"LABMON_STATE": d + "/st"}):
                try:
                    out = Path(d, "site")
                    preview.build(out, "host_maint", preview.accounts(who))
                    ov = json.loads((out / "overview.json").read_text(encoding="utf-8"))
                    self.assertTrue(any(h.get("maintenance") for h in ov.get("hosts", [])))
                    det_f = out / "api" / "host" / "maint_details.json"
                    self.assertEqual(det_f.is_file(), who == "admin")
                finally:
                    from labmon import store as _store
                    _store.close_all()

    def test_vram_unacct_three_states_snapshot_render(self):
        from pages import snapshots as S
        ov = S.overview_vram_unacct()
        pj = S.project_vram_unacct()
        ov_html = C.render_offline("overview.html", ov)
        pj_html = C.render_offline("page.html", pj)
        js = (
            "const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');\n"
            "const p=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "const om=p.ovHtml.match(/<script>([\\s\\S]*)<\\/script>/), pm=p.pjHtml.match(/<script>([\\s\\S]*)<\\/script>/);\n"
            "const w=mkCtx(om[1], p.ov, {hash:'#/',filename:'overview.js'});\n"
            "const home=run(w,'home()'), hpU=run(w,'hostPage(\"wsl-unknown\")'), hpE=run(w,'hostPage(\"wsl-external\")'), hpA=run(w,'hostPage(\"wsl-unavail\")');\n"
            "const pw=mkCtx(pm[1], p.pj, {filename:'page.js'});\n"
            "const resFold=run(pw,'resourcesCard()'), resP=run(pw,'resourcesCardInner()');\n"
            "const jTblU=run(w,'jobsTable(D.hosts.find(h=>h.id===\"wsl-unknown\").status.running.map(j=>({...j,h:D.hosts.find(h=>h.id===\"wsl-unknown\")})),false)');\n"
            "const dTblU=run(w,'doneTable(D.hosts.find(h=>h.id===\"wsl-unknown\").done,false)');\n"
            "console.log(JSON.stringify({\n"
            "  homeHasBoth: home.includes('var(--vram-unknown)') && home.includes('进程不可见') && home.includes('外部占卡') && home.includes('查询失败 · 维持暂停'),\n"
            "  hpUNeutral: hpU.includes('var(--vram-unknown)') && hpU.includes('hatch-soft') && !hpU.includes('外部占卡') && !hpU.includes('NaN') && !hpU.includes('undefined'),\n"
            "  hpUNoZero: jTblU.includes('— <span class=\"mut\">/ —</span>') && dTblU.includes('<td class=\"r\" data-label=\"显存峰值\">—</td>') && !/(?:^|[^\\d.])0(?:\\.0)?\\s*GiB/.test(jTblU),\n"
            "  hpEWarn: hpE.includes('var(--warn)') && hpE.includes('外部占卡暂停放行'),\n"
            "  hpANeutral: hpA.includes('var(--vram-unavail)') && hpA.includes('查询失败 · 维持暂停') && !hpA.includes('外部占卡'),\n"
            "  projFoldOnlyExt: resFold.includes('wsl-external') && !resFold.includes('wsl-unknown') && !resFold.includes('wsl-unavail'),\n"
            "  projClean: resP.includes('进程不可见') && resP.includes('外部占卡') && resP.includes('查询失败') && !resP.includes('PID null') && !resP.includes('NaN'),\n"
            "}));\n"
        )
        proc = self._run_maint_node(js, {"ovHtml": ov_html, "pjHtml": pj_html, "ov": ov, "pj": pj})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"#1443 PR 3b 逐卡显存归属断言失败 {k}: {res}")

    def test_preview_vram_unacct_admin_visible(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"LABMON_STATE": d + "/st"}):
            try:
                out = Path(d, "site")
                preview.build(out, "vram_unacct", preview.accounts("admin"))
                ov = json.loads((out / "overview.json").read_text(encoding="utf-8"))
                hids = {h["id"] for h in ov.get("hosts", [])}
                for target in ("wsl-unknown", "wsl-external", "wsl-unavail"):
                    self.assertIn(target, hids, f"preview --kind vram_unacct --as admin 缺少 {target}: {hids}")
            finally:
                from labmon import store as _store
                _store.close_all()


    def test_preview_disk_api_routes(self):
        from io import BytesIO

        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"LABMON_STATE": d + "/st"}):
            try:
                out = Path(d, "site")
                preview.build(out, "normal", preview.accounts("admin"))
                ov_disk = json.loads((out / "overview.json").read_text(encoding="utf-8"))["disk"]
                dom_by_id = {x["domain_id"]: x for x in ov_disk["domains"]}
                self.assertEqual(set(dom_by_id), {"@shared", "bay", "local:gpu-ext", "local:workstation"})
                self.assertEqual(dom_by_id["local:gpu-ext"]["ext_mounts"][0]["path"], "/mnt/ext")

                def get(path, status=200):
                    # 与线上测试一样直接驱动处理器，保留 HTTP 路由与响应校验，不监听端口。
                    req = object.__new__(preview.Handler)
                    req.directory, req.prefix = str(out), ""
                    req.command, req.path, req.request_version = "GET", "/api/disk/" + path, "HTTP/1.1"
                    req.requestline, req.headers, req.wfile = "GET " + req.path, {}, BytesIO()
                    req.log_request = lambda *args: None
                    req.do_GET()
                    head, body = req.wfile.getvalue().split(b"\r\n\r\n", 1)
                    self.assertEqual(int(head.split()[1]), status)
                    return json.loads(body)

                tr = get("tree?domain=%40shared&limit=100&offset=0&sort=size")
                self.assertEqual(tr["domain_id"], "@shared")
                self.assertTrue(any(c["kind"] == "misc" for c in tr["children"]))
                pub = get("public?domain=%40shared&limit=100&offset=0&sort=size")
                self.assertEqual(pub["rc"], 0)
                rels = {x["relative_path"] for x in pub["data"]["resources"]}
                self.assertEqual(rels, {"weights/llama-8b", "datasets/imagenet", "envs/pt24", "envs/pt24-link"})
                self.assertEqual(pub["data"]["category_counts"], {"datasets": 1, "weights": 1, "envs": 2})
                sym = next(x for x in pub["data"]["resources"] if x["relative_path"] == "envs/pt24-link")
                self.assertTrue(sym.get("symlink"))
                self.assertEqual(get("detail.json?domain=bay")["disk"]["domain_id"], "bay")
                get("tree?domain=no-such", 404)
                get("public?domain=no-such", 404)
                tree = get("tree?domain=local:gpu-ext&depth=3")
                people = {n["owner"]: n for n in tree["children"] if n["kind"] == "person"}
                self.assertEqual(list(people), ["alice", "bob", "carol"])
                self.assertEqual(people["carol"]["b"], 0)
                self.assertTrue(people["carol"]["ext_partial"])
                self.assertEqual(tree["node"]["b"], dom_by_id["local:gpu-ext"]["work_b"])
                self.assertEqual(get("tree?domain=local:workstation")["children"][0]["kind"], "projects")
            finally:
                from labmon import store as _store
                _store.close_all()

    def test_real_offline_overview_renders_treemap_and_public_resources(self):
        from labmon import config as CF, disk as DK
        now = 1800000000
        gib = 1024 ** 3
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"LABMON_STATE": d + "/st", "LABMON_HOSTS": d + "/hosts.toml"}):
            try:
                Path(d, "hosts.toml").write_text('[[hosts]]\nid="oak"\nssh="oak"\n', encoding="utf-8")
                unit = lambda g: {"b": g * gib, "n": 3, "m": now - 60, "t": now, "cold": 0}
                ix = {"root": "/vol", "host": "oak", "t": now,
                      "df": {"total": 100 * gib, "used": 9 * gib, "free": 91 * gib, "t": now},
                      "units": {"/vol/mira/p1": unit(3), "/vol/datasets/orbit-v1": unit(2), "/vol/weights/halo-7b": unit(4)}}
                DK.absorb("1\n" + json.dumps(ix), now)
                real_disk = DK.view(CF.active_hosts(), now)
                snap = {"generated": now, "hosts": [], "colors": {}, "notices": [], "lan": True,
                        "fleet": None, "disk": real_disk, "pool": None, "occ": {}, "sched": None, "regs": [],
                        "projects": [], "archived": [], "hostcheck": None, "server": None}
                out = Path(d, "index.html")
                C.write_page("overview.html", snap, out)
                self.assertNotIn("tree", snap["disk"])
                self.assertNotIn("public_resources", snap["disk"])
                src = out.read_text(encoding="utf-8")
                js = (
                    "const fs=require('fs'),{mkCtx,run}=require('./tests/pages/dom.js');\n"
                    "const inp=JSON.parse(fs.readFileSync(0,'utf8'));\n"
                    "const m=inp.html.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
                    "const ctx=mkCtx(m[1],inp.data,{hash:'#/disk',filename:'overview.js',protocol:'file:'});\n"
                    "const h=run(ctx,'diskTab()');\n"
                    "console.log(JSON.stringify({live:run(ctx,'LIVE'),pub:h.includes('orbit-v1')&&h.includes('halo-7b'),tm:h.includes('tm-svg-dsk')}));\n"
                )
                embedded = json.loads(src.split('<script id="labmon-offline-data" type="application/json">', 1)[1].split("</script>", 1)[0])
                p = self._run_maint_node(js, {"html": src, "data": embedded})
                self.assertEqual(p.returncode, 0, p.stderr)
                res = json.loads(p.stdout.strip())
                self.assertEqual(res, {"live": False, "pub": True, "tm": True})
            finally:
                from labmon import store as _store
                _store.close_all()


    def test_i18n_login_english_and_lang_switch(self):
        """#1491：登录页按浏览器英文自动渲染且无残留中文，切换语言保留已填账号与设置码，未登录不请求 /api/me/lang。"""
        lg = C.render_login({"empty": True, "entry": "lan", "entry_name": "内网入口", "next": "", "pw_min": 8, "lock_min": 15, "fails": 5})
        js = (
            "const fs=require('fs'),{mkCtx,run,fire}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.html.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const calls=[],d={empty:false,entry:'lan',entry_name:'内网入口',next:'',pw_min:8,lock_min:15,fails:5};\n"
            "const L=mkCtx(m[1],d,{filename:'login.js',path:'/login',hash:'',fetch:(u,o)=>{calls.push([u,o]);return Promise.resolve({ok:false,status:429,json:()=>Promise.resolve({error:'locked'})});}});\n"
            "L.navigator.language='en-US';L.navigator.languages=['en-US','en'];run(L,'langSyncDom();render();');\n"
            "const han=/[\\u4e00-\\u9fff]/,enHtml=L.document.getElementById('app').innerHTML;\n"
            "const eEmpty=mkCtx(m[1],{...d,empty:true},{filename:'login.js',path:'/login',hash:''});\n"
            "eEmpty.navigator.language='en-US';run(eEmpty,'langSyncDom();render();');\n"
            "const empHtml=eEmpty.document.getElementById('app').innerHTML;\n"
            "const lgBtn={isConnected:true,attrs:{'data-lang-btn':'login'},getAttribute(k){return this.attrs[k]??null;},setAttribute(k,v){this.attrs[k]=String(v);},classList:{toggle(){},remove(){},add(){}},getBoundingClientRect:()=>({left:320,right:350,top:20,bottom:50}),focus(){}};\n"
            "fire(L,'click',{closest:s=>s==='[data-lang-btn]'?lgBtn:null});\n"
            "const popOpen=L.document.getElementById('lang-pop');\n"
            "const popHtml=popOpen?popOpen.innerHTML:'';\n"
            "fire(L,'keydown',null,{key:'Escape'});\n"
            "const popEscHidden=!L.document.getElementById('lang-pop')||L.document.getElementById('lang-pop').hidden;\n"
            "L.document.getElementById('name').value='amy';L.document.getElementById('pw').value='secret123';\n"
            "fire(L,'submit',{closest:()=>null});\n"
            "(async()=>{await new Promise(r=>setImmediate(r));const lockMsg=L.document.getElementById('msg').textContent;\n"
            "run(L,'setLangPref(\"zh-CN\")');const zhLang=L.document.documentElement.lang,zhName=L.document.getElementById('name').value,zhHtml=L.document.getElementById('app').innerHTML;\n"
            "run(L,'setLangPref(\"auto\")');const autoLang=L.document.documentElement.lang,stoAuto=L.localStorage.getItem('labmon_lang');\n"
            "console.log(JSON.stringify({docEn:enHtml.includes('Sign in')&&enHtml.includes('Use setup code')&&enHtml.includes('data-lang-btn=\"login\"')&&!han.test(enHtml),\n"
            "  emptyEn:empHtml.includes('No accounts yet')&&!han.test(empHtml),lockEn:lockMsg==='Too many attempts. Try again later.',\n"
            "  popMenu:popHtml.includes('Auto (System)')&&popHtml.includes('data-lang-set=\"zh-CN\"')&&popHtml.includes('data-lang-set=\"en\"')&&popHtml.includes('aria-checked=\"true\" data-lang-set=\"auto\"')&&popEscHidden,\n"
            "  zhSwitch:zhLang==='zh-CN'&&zhName==='amy'&&zhHtml.includes('账号登录'),autoBack:autoLang==='en'&&stoAuto==='\"auto\"',\n"
            "  noLangPost:!calls.some(c=>String(c[0]).includes('api/me/lang')),noSelect:!enHtml.includes('<select')}));})();\n"
        )
        p = self._run_maint_node(js, {"html": lg})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"login i18n 断言失败 {k}: {res}")

    def test_i18n_overview_shell_and_dkp_data_label(self):
        """#1491：工作台按 navigator.language 与 setLangPref 切换导航/底栏/主题提示并同步 api/me/lang，.dkp 输出 data-label。"""
        ov = C.render_offline("overview.html", S.overview())
        js = (
            "const fs=require('fs'),{mkCtx,run,fire,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.html.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const posts=[],O=mkCtx(m[1],inp.data,{filename:'overview.js',path:'/',hash:'#/',me:{...ADMIN_ME,account:true,push_configured:false,lang:'auto',resolved_lang:'zh-CN'},\n"
            "  fetch:(u,o)=>{if(String(u).startsWith('overview.json'))return Promise.resolve({ok:true,status:200,headers:{get:()=>null},json:()=>Promise.resolve(inp.data)});posts.push([u,o?.body]);return Promise.resolve({ok:true,status:200,json:()=>Promise.resolve({lang:'en',resolved_lang:'en'})});}});\n"
            "O.navigator.language='en-US';O.navigator.languages=['en-US'];run(O,'setLangPref(\"auto\")');\n"
            "const sideEn=O.document.getElementById('side').innerHTML,tabEn=O.document.getElementById('tabbar').innerHTML,topEn=O.document.getElementById('top').innerHTML;\n"
            "O.document.body.classList.add('mini');const sideMiniEn=run(O,'side(route())');O.document.body.classList.remove('mini');\n"
            "const vm=require('vm'),rtJs=fs.readFileSync('labmon/web_dist/v2-runtime.js','utf8'),dkJs=fs.readFileSync('labmon/web_dist/v2-disk.js','utf8');\n"
            "new vm.Script(rtJs,{filename:'v2-runtime.js'}).runInContext(O);new vm.Script(dkJs,{filename:'v2-disk.js'}).runInContext(O);\n"
            "const dkpHost=O.document.createElement('div');\n"
            "run(O,'STG_TM_VIEW=\"table\"');const dkpCtx=run(O,'buildOverviewDiskContext({kind:\"disk\"})');\n"
            "const dkpH=O.__LABMON_V2__.mountDisk(dkpHost,run(O,'buildOverviewDiskBridge()'),{lang:'en',context:dkpCtx});\n"
            "const dkpEn=dkpHost.innerHTML;dkpH.unmount();run(O,'STG_TM_VIEW=\"split\"');\n"
            "run(O,'setLangPref(\"zh-CN\")');const sideZh=O.document.getElementById('side').innerHTML,langZh=O.document.documentElement.lang;\n"
            "run(O,'setLangPref(\"en\")');const sideEn2=O.document.getElementById('side').innerHTML,langEn=O.document.documentElement.lang;\n"
            "const moreEn=run(O,'morePanel(route())');\n"
            "let focused=0;const sideBtn={isConnected:true,attrs:{'data-lang-btn':'side'},getAttribute(k){return this.attrs[k]??null;},setAttribute(k,v){this.attrs[k]=String(v);},classList:{toggle(){},remove(){},add(){}},getBoundingClientRect:()=>({left:168,right:196,top:820,bottom:848}),focus(){focused++;}};\n"
            "fire(O,'click',{closest:s=>s==='[data-lang-btn]'?sideBtn:null});\n"
            "const popEl=O.document.getElementById('lang-pop'),popHtml=popEl?popEl.innerHTML:'';\n"
            "const popOpen=!popEl?.hidden&&popHtml.includes('Auto (System)')&&popHtml.includes('data-lang-set=\"zh-CN\"')&&popHtml.includes('data-lang-set=\"en\"')&&popHtml.includes('aria-checked=\"true\" data-lang-set=\"en\"');\n"
            "const optZh={getAttribute:k=>k==='data-lang-set'?'zh-CN':null};\n"
            "fire(O,'click',{closest:s=>s==='[data-lang-set]'?optZh:null});\n"
            "const pickClosed=!!popEl?.hidden&&O.document.documentElement.lang==='zh-CN';\n"
            "fire(O,'click',{closest:s=>s==='[data-lang-btn]'?sideBtn:null});\n"
            "const reopen=!popEl?.hidden;\n"
            "fire(O,'click',{closest:()=>null});\n"
            "const outClosed=!!popEl?.hidden;\n"
            "fire(O,'click',{closest:s=>s==='[data-lang-btn]'?sideBtn:null});\n"
            "fire(O,'keydown',null,{key:'Escape'});\n"
            "const escClosed=!!popEl?.hidden&&focused===1;\n"
            "run(O,'setLangPref(\"en\")');\n"
            "run(O,'MORE_EDIT=true;');const moreEditEn=run(O,'morePanel(route())');run(O,'MORE_EDIT=false;');\n"
            "const off=mkCtx(m[1],inp.data,{filename:'overview.js',path:'/',protocol:'file:',me:null,fetch:()=>{throw new Error('offline fetch');}});\n"
            "run(off,'setLangPref(\"en\")');\n"
            "console.log(JSON.stringify({\n"
            "  enNav:sideEn.includes('Overview')&&sideEn.includes('GPU Pool')&&sideEn.includes('Storage')&&tabEn.includes('More')&&topEn.includes('Overview'),\n"
            "  enPolish:sideEn.includes('GPU scheduler')&&sideEn.includes('>People<')&&sideEn.includes('>Notices<')&&sideEn.includes('aria-label=\"Collapse sidebar\"')\n"
            "    &&sideEn.includes('aria-label=\"My account:')&&sideEn.includes('Push alerts not set up')&&!sideEn.includes('People and accounts')&&!sideEn.includes('Announcements'),\n"
            "  enMini:sideMiniEn.includes('aria-label=\"Expand sidebar\"')&&sideMiniEn.includes('>Me<')&&sideMiniEn.includes('>New<')&&!sideMiniEn.includes('>我<'),\n"
            "  enMoreShell:moreEn.includes('<b>All</b>')&&moreEn.includes('>Edit bar</button>')&&moreEn.includes('aria-label=\"Close\"')&&moreEditEn.includes('<b>Edit bar</b>'),\n"
            "  enControls:sideEn.includes('data-lang-btn=\"side\"')&&sideEn.includes('aria-haspopup=\"menu\"')&&sideMiniEn.includes('data-lang-btn=\"side\"')&&moreEn.includes('data-lang-btn=\"more\"')&&!sideEn.includes('lang-seg')&&!moreEn.includes('lang-seg')&&!sideEn.includes('<select')&&!moreEn.includes('<select'),\n"
            "  enLangMenu:popOpen&&pickClosed&&reopen&&outClosed&&escClosed,\n"
            "  enThemeTip:sideEn.includes('Appearance:'),\n"
            "  zhBack:langZh==='zh-CN'&&sideZh.includes('算力池')&&sideZh.includes('外观：'),\n"
            "  enPersisted:langEn==='en'&&sideEn2.includes('GPU Pool')&&O.localStorage.getItem('labmon_lang')==='\"en\"'&&posts.some(p=>p[0]==='api/me/lang'&&p[1]==='{\"lang\":\"en\"}'),\n"
            "  dkpLabels:dkpEn.includes('data-label=\"24h\"')&&dkpEn.includes('data-label=\"Idle 90d\"')&&dkpEn.includes('data-label=\"Scanned\"'),\n"
            "  offOk:off.document.documentElement.lang==='en'}));\n"
        )
        p = self._run_maint_node(js, {"html": ov, "data": S.overview()})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"overview i18n 断言失败 {k}: {res}")
        css = (C.HERE / "overview.css").read_text(encoding="utf-8")
        self.assertIn(".dkp td[data-label]::before { content: attr(data-label);", css)

    def test_i18n_member_pages_english_and_iframe_sync(self):
        """#1491 PR 2：五大成员高频页英文渲染零裸 key/NaN/undefined，项目页 iframe 跟随同步且 .jdet data-label 英文化。"""
        ov = C.render_offline("overview.html", S.overview_colab())
        pg = C.render_offline("page.html", S.project())
        js = (
            "const fs=require('fs'),{mkCtx,run,fire,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "const om=inp.ov.match(/<script>([\\s\\S]*?)<\\/script>/),pm=inp.pg.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const keyRe=/\\b(?:common|auth|member|disk|colab|onboard)\\.(?!md\\b|txt\\b|json\\b|py\\b|sh\\b|research\\.google\\.com\\b)[a-z0-9_]+\\b/;\n"
            "const okPage=s=>!keyRe.test(s)&&!s.includes('NaN')&&!s.includes('undefined');\n"
            "const O=mkCtx(om[1],inp.ovData,{filename:'overview.js',path:'/',hash:'#/',me:{...ADMIN_ME,account:true,lang:'en',resolved_lang:'en'}});\n"
            "run(O,'setLangPref(\"en\");ACC.at.me=1;ACC.me={...ME,sessions:[],tokens:[],role:\"admin\"};');\n"
            "const go=h=>{O.location.hash=h;run(O,'render(true)');return O.document.getElementById('view').innerHTML;};\n"
            "const homeH=go('#/'),diskH=go('#/disk'),meH=go('#/me'),colabH=go('#/colab');\n"
            "const P=mkCtx(pm[1],inp.pjData,{filename:'page.js',path:'/p/proj-a/',hash:'',me:{...ADMIN_ME,lang:'zh-CN',resolved_lang:'zh-CN'}});\n"
            "run(P,'SS.set(\"jobsOpen\",true);window.langSyncFromParent(\"en\",\"en\")');\n"
            "const projH=P.document.getElementById('app').innerHTML;\n"
            "console.log(JSON.stringify({\n"
            "  homeOk:okPage(homeH)&&(homeH.includes('Setup checklist')||homeH.includes('Overview')),\n"
            "  diskOk:okPage(diskH)&&!diskH.includes('一键复制引用')&&!diskH.includes('Copy reference'),\n"
            "  meOk:okPage(meH)&&(meH.includes('Sessions')||meH.includes('Account')||meH.includes('Password')),\n"
            "  colabOk:okPage(colabH)&&colabH.includes('Colab'),\n"
            "  projOk:okPage(projH)&&P.document.documentElement.lang==='en'&&projH.includes('data-label=\"Est.\"')&&projH.includes('data-label=\"Used/Act.\"')&&projH.includes('data-label=\"End/ETA\"'),\n"
            "  projSync:!projH.includes('任务明细')&&/job details/i.test(projH),\n"
            "  rawKeys:{home:homeH.match(keyRe)?.[0],disk:diskH.match(keyRe)?.[0],me:meH.match(keyRe)?.[0],colab:colabH.match(keyRe)?.[0],proj:projH.match(keyRe)?.[0]}}));\n"
        )
        p = self._run_maint_node(js, {"ov": ov, "pg": pg, "ovData": S.overview_colab(), "pjData": S.project()})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k in ("homeOk", "diskOk", "meOk", "colabOk", "projOk", "projSync"):
            self.assertTrue(res[k], f"member pages en 断言失败 {k}: {res}")
        self.assertIn(".jdet td[data-label]::before { content: attr(data-label);", (C.HERE / "page.css").read_text(encoding="utf-8"))

    def test_i18n_invite_guide_seg_isolated(self):
        """#1491 PR 2：中文管理员界面切 .seg 复制英文指引，不调用 setLangPref、不改全局语言，预览与复制一致且 .secret 保持 3 按钮。"""
        ov = C.render_offline("overview.html", S.overview())
        users_listing = {"roles": {"user": "成员", "admin": "管理员"}, "scope_info": {}, "admins": 1, "people": ["amy"], "person_choices": [],
                         "board": {"lan_url": "http://127.0.0.1:8780"},
                         "users": [{"name": "amy", "fleet_person": "amy", "role": "user", "hosts": ["srv-a"], "pools": [], "projects": [], "sessions": [], "tokens": []}]}
        js = (
            "const fs=require('fs'),{mkCtx,run,fire,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.ov.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const calls=[],A=mkCtx(m[1],inp.ovData,{filename:'overview.js',path:'/',hash:'#/people/amy/account',\n"
            "  me:{...ADMIN_ME,account:true,lang:'zh-CN',resolved_lang:'zh-CN'},\n"
            "  fetch:(u,o)=>{calls.push([u,o?.body]);const body=String(u).includes('users')?inp.users:{code:'NEW-CODE'};return Promise.resolve({ok:true,status:200,json:()=>Promise.resolve(body)});}});\n"
            "run(A,`render(true);ACC.at.users=1;ACC.users=${JSON.stringify(inp.users)};ACC.show={page:'users',k:'code',where:'list',name:'amy',v:'SECRET-CODE-9999'};render(false)`);\n"
            "const zhDrw=A.document.getElementById('drwp').innerHTML;\n"
            "const secretBlock=(zhDrw.match(/<div class=\"secret\"[\\s\\S]*?<\\/div><\\/div>/)||[''])[0];\n"
            "run(A,'accAct(\"guide-lang\",{lang:\"en\",ctx:\"user:amy\"})');\n"
            "const enDrw=A.document.getElementById('drwp').innerHTML;\n"
            "const preMatch=enDrw.match(/<div class=\"guide-lang-bar\"[\\s\\S]*?<pre class=\"account-ai-pre\">([\\s\\S]*?)<\\/pre>/);\n"
            "const copyMatch=enDrw.match(/class=\"secret\"[\\s\\S]*?data-copy=\"([^\"]+)\"[^>]*>Copy setup guide<\\/button>/);\n"
            "const unesc=s=>s.replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&quot;/g,'\"').replace(/&#39;/g,\"'\").replace(/&amp;/g,'&');\n"
            "const preTxt=preMatch?unesc(preMatch[1]):'',copyTxt=copyMatch?unesc(copyMatch[1]):'';\n"
            "console.log(JSON.stringify({\n"
            "  secret3:(secretBlock.match(/<button\\b/g)||[]).length===3,\n"
            "  segOutside:!secretBlock.includes('data-acc=\"guide-lang\"')&&enDrw.includes('data-acc=\"guide-lang\"'),\n"
            "  globalZh:A.document.documentElement.lang==='zh-CN'&&run(A,'ME.lang')==='zh-CN'&&!calls.some(c=>String(c[0]).includes('api/me/lang')),\n"
            "  exactMatch:preTxt.length>40&&preTxt===copyTxt,\n"
            "  enNoHan:!/[\\u4e00-\\u9fff]/.test(copyTxt)&&copyTxt.includes('setup code')&&copyTxt.includes('not your password')&&!copyTxt.includes('SECRET-CODE-9999'),\n"
            "  noSelect:!enDrw.includes('<select')}));\n"
        )
        p = self._run_maint_node(js, {"ov": ov, "ovData": S.overview(), "users": users_listing})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"invite guide seg 断言失败 {k}: {res}")

    def test_i18n_onboard_and_colab_prompts_bilingual(self):
        """#1491 PR 2：中文界面下六类 AI 接入提示词可显式生成英文且零中文/零裸 key，普通成员 Colab 提示词不含池主供给端命令或凭据。"""
        ov = C.render_offline("overview.html", S.overview())
        js = (
            "const fs=require('fs'),{mkCtx,run,fire,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.ov.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const O=mkCtx(m[1],inp.ovData,{filename:'overview.js',path:'/',hash:'#/',me:{...ADMIN_ME,account:true,lang:'zh-CN',resolved_lang:'zh-CN'}});\n"
            "const kinds=['setup','host','project','colab','colab_member','colab_drive_setup'];\n"
            "const keyRe=/\\b(?:common|auth|member|disk|colab|onboard)\\.(?!md\\b|txt\\b|json\\b|py\\b|sh\\b|research\\.google\\.com\\b)[a-z0-9_]+\\b/;\n"
            "const out=kinds.map(k=>[k,run(O,`aiOnboardPrompt('https://board.example','public',{kind:'${k}',poolId:'pool-1',poolLabel:'Demo Pool',member:'amy',poolRoot:'/drive/root',hasDrive:true,lang:'en'})`)]);\n"
            "const cmEn=run(O,`colabMemberOnboardPrompt({pool_id:'pool-1',label:'Demo Pool',drive_root:'/drive/root',drive_share_ready:true,drive_sync_ready:true},{lang:'en'})`);\n"
            "const bad=out.filter(([,s])=>/[\\u4e00-\\u9fff]/.test(s)||keyRe.test(s)||!s).map(([k])=>k);\n"
            "const leaks=['colab host token','colab host install','colab host status','colab login','colab usage','lmcp_','Bearer '].filter(w=>cmEn.includes(w));\n"
            "console.log(JSON.stringify({globalZh:run(O,'langResolved()')==='zh-CN',bad,leaks,cmClean:!/[\\u4e00-\\u9fff]/.test(cmEn)&&cmEn.includes('pool-1')}));\n"
        )
        p = self._run_maint_node(js, {"ov": ov, "ovData": S.overview()})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        self.assertTrue(res["globalZh"])
        self.assertEqual(res["bad"], [], res)
        self.assertEqual(res["leaks"], [], res)
        self.assertTrue(res["cmClean"], res)

    def test_i18n_visual_review_8_fixes(self):
        """#1491 PR 2：回归浏览器验收查出的 8 项双语漏翻/重复单位/裁切问题。"""
        ov = C.render_offline("overview.html", S.overview_colab())
        js = (
            "const fs=require('fs'),{mkCtx,run,fire,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.ov.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const han=/[\\u4e00-\\u9fff]/;\n"
            "const O=mkCtx(m[1],inp.ovData,{filename:'overview.js',path:'/',hash:'#/me',me:{...ADMIN_ME,account:true,role:'admin',role_name:'管理员',entry:'lan',entry_name:'内网入口',lang:'en',resolved_lang:'en'}});\n"
            "run(O,'setLangPref(\"en\");ACC.at.me=1;ACC.me={...ME,sessions:[{id:\"s1\",t:D.generated-60,entry:\"lan\",entry_name:\"内网入口\",this:true}],tokens:[]};render(true);');\n"
            "const sideH=O.document.getElementById('side').innerHTML,meH=O.document.getElementById('view').innerHTML;\n"
            "const grabErr=run(O,'colabFriendlyErr(\"档位 A100:hm 满卡/无余量（412），冷却 120 秒后顺延/重试\")');\n"
            "const attT=run(O,'colabGrabAttTitle({tripped:true,title:\"自动抢卡已暂停\"})');\n"
            "const ws=run(O,'[\"excl\",\"fair\",\"cpu\",\"paused\",\"dep_fail\",\"miss\",\"lease\"].map(s=>waitStateMeta({state:s}).label)');\n"
            "const tags=run(O,'hostTags({id:\"h1\",pool_id:\"shared\",pool_label:\"A6000\",tags:[{k:\"tenancy\",text:\"池·A6000\",tip:\"所属共有算力池：A6000\"},{k:\"lifetime\",text:\"限时归还\",tip:\"x\"}]})');\n"
            "const bTags=run(O,'hostTags({id:\"h2\",borrow:{holder:\"OWNER\",since:D.generated-60},tags:[{k:\"tenancy\",text:\"借自 OWNER\",tip:\"x\"}]})');\n"
            "const dk=run(O,'[diskNodeLabel(\"公共\"),diskNodeLabel(\"公共资源\",\"public\"),diskNodeLabel(\"系统与未归属\",\"misc\"),diskNodeLabel(\".tmp 缓存\")]');\n"
            "const ht=run(O,'[\"sched\",\"disk_overview\",\"colab_queue_grab\"].map(helpTip)');\n"
            "const cbBal=run(O,'t(\"colab.sw_head_bal\",{cu:\"<b>505.5</b>\"})');\n"
            "const popH=run(O,'popX');\n"
            "console.log(JSON.stringify({\n"
            "  cancelOk:popH.includes('Cancel')&&!popH.includes('取消'),\n"
            "  cuOk:cbBal==='Total <b>505.5</b> CU'&&!cbBal.includes('CU CU'),\n"
            "  grabOk:attT==='Auto-grab paused'&&!han.test(grabErr)&&!grabErr.includes('，')&&grabErr.includes('Tier '),\n"
            "  wsOk:ws.every(x=>x&&!han.test(x)),\n"
            "  tagsOk:tags.includes('A6000')&&!tags.includes('池·')&&!tags.includes('限时归还')&&bTags.includes('OWNER')&&!bTags.includes('借自'),\n"
            "  dkOk:JSON.stringify(dk)===JSON.stringify(['Public','Shared resources','System & unattributed','.tmp cache']),\n"
            "  meOk:!sideH.includes('管理员')&&!sideH.includes('内网入口')&&!meH.includes('管理员')&&!meH.includes('内网入口')&&meH.includes('Admin'),\n"
            "  htOk:ht.every(x=>x.includes('About ')&&!han.test(x))}));\n"
        )
        p = self._run_maint_node(js, {"ov": ov, "ovData": S.overview_colab()})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"visual review 8 fixes 失败 {k}: {res}")
        css = (C.HERE / "overview.css").read_text(encoding="utf-8")
        self.assertIn("minmax(204px, max-content)", css)

    def test_i18n_admin_browser_polish_fixes(self):
        """#1491 PR 3 浏览器复核 4 项修复：续租去重复 left、善后按钮按 action 英文化、角色/作用域英文映射、保活归属 看板→Dashboard。"""
        ov = C.render_offline("overview.html", S.overview())
        js = (
            "const fs=require('fs'),{mkCtx,run,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.ov.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const han=/[\\u4e00-\\u9fff]/;\n"
            "const O=mkCtx(m[1],inp.ovData,{filename:'overview.js',path:'/',hash:'#/hosts/scm',me:{...ADMIN_ME,account:true,lang:'en',resolved_lang:'en'}});\n"
            "run(O,'setLangPref(\"en\");');\n"
            "const rnEn=run(O,'t(\"admin.scm_rn_warn_not_urgent\",{rem:leaseRem(D.generated+6*86400)})');\n"
            "const opts=[['cleanup_failed',{action:'retry_stop_old',label:'复核后重试停止旧机'}],['cleanup_failed',{action:'retire_old',label:'清理旧机登记'}],"
            "['cleanup_failed',{action:'mark_cleaned',label:'确认已手工善后并关闭'}],['needs_reconcile',{action:'mark_cleaned',label:'确认已手工处理并关闭'}],"
            "['needs_reconcile',{action:'close_verified',label:'确认已核对并关闭'}],['needs_reconcile',{action:'reset_waiting',label:'已确认无新作业，重置回守候'}]];\n"
            "const resEn=run(O,'('+JSON.stringify(opts)+').map(([st,o])=>[grabResolveOptLabel({id:\"g1\",sid:\"s1\",status:st},o),grabResolveConfirmText({id:\"g1\",sid:\"s1\",status:st},o)])');\n"
            "const cardEn=run(O,'accountCardStatus({name:\"amy\",fleet_person:\"AMY\",role:\"user\",tokens:[]},{user:\"普通用户\",admin:\"管理员\"},true)');\n"
            "const scEn=run(O,'accScopes([\"read\",\"project\",\"deploy\",\"backup\",\"reports\",\"admin\"],{read:[\"只读\",\"看\"],project:[\"项目\",\"写\"],deploy:[\"部署\",\"部\"],backup:[\"备份\",\"备\"],reports:[\"问题报告\",\"报\"],admin:[\"管理员\",\"全\"]})');\n"
            "const meTokEn=run(O,'meCan({account:false,scopes:[\"read\",\"deploy\"]},{read:[\"只读\",\"看\"],deploy:[\"部署\",\"部\"]})');\n"
            "const gdEn=run(O,'guardText({guard:{status:\"ours\",by:\"看板\",t:D.generated-60,until:D.generated+60}})');\n"
            "const actEn=run(O,'[actorDisplayName(\"看板\"),actorDisplayName(\"alice\"),actorDisplayName(\"\")]');\n"
            "run(O,'setLangPref(\"zh-CN\");');\n"
            "const rnZh=run(O,'t(\"admin.scm_rn_warn_not_urgent\",{rem:leaseRem(D.generated+6*86400)})');\n"
            "const resZh=run(O,'grabResolveOptLabel({id:\"g1\",status:\"cleanup_failed\"},{action:\"retry_stop_old\",label:\"复核后重试停止旧机\"})');\n"
            "const gdZh=run(O,'guardText({guard:{status:\"ours\",by:\"看板\",t:D.generated-60,until:D.generated+60}})');\n"
            "console.log(JSON.stringify({\n"
            "  rnOk:rnEn.includes('6.0d left')&&!rnEn.includes('left left')&&rnZh.includes('租期还剩')&&!rnZh.includes('还剩剩'),\n"
            "  resOk:resEn.every(([l,c])=>l&&!han.test(l)&&!han.test(c))&&resZh==='复核后重试停止旧机',\n"
            "  roleScopeOk:cardEn.includes('Member')&&!han.test(cardEn)&&scEn.includes('Read-only')&&scEn.includes('Deploy')&&!han.test(scEn)&&!han.test(meTokEn),\n"
            "  actorOk:gdEn.includes('Keepalive by Dashboard')&&!gdEn.includes('看板')&&JSON.stringify(actEn)===JSON.stringify(['Dashboard','alice','Dashboard'])&&gdZh.includes('看板开的保活')}));\n"
        )
        p = self._run_maint_node(js, {"ov": ov, "ovData": S.overview()})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"admin browser polish fix 失败 {k}: {res}")

    def test_v2_overview_island_e2e_and_lang_switch(self):
        """M3-4a：在线 #/ 挂载 v2-overview 岛（真实快照 → homeOverviewContext → Vue 渲染、KPI 抽屉高亮、时间线控制栏、XSS 与双语切换）。"""
        ov_data = S.overview()
        evil_data = S.overview_evil()
        ov_html = C.render_offline("overview.html", ov_data)
        js = (
            "const fs=require('fs'),vm=require('vm'),{mkCtx,run,leak,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.ov.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const keyRe=/\\b(?:common|auth|member|disk|colab|onboard)\\.(?!md\\b|txt\\b|json\\b|py\\b|sh\\b|research\\.google\\.com\\b)[a-z0-9_]+\\b/;\n"
            "const mount=data=>{const O=mkCtx(m[1],data,{filename:'overview.js',path:'/',hash:'#/',me:{...ADMIN_ME,account:true,lang:'zh-CN',resolved_lang:'zh-CN'}});\n"
            "  new vm.Script(fs.readFileSync('labmon/web_dist/v2-runtime.js','utf8'),{filename:'v2-runtime.js'}).runInContext(O);\n"
            "  new vm.Script(fs.readFileSync('labmon/web_dist/v2-overview.js','utf8'),{filename:'v2-overview.js'}).runInContext(O);\n"
            "  run(O,'render(true);');return O;};\n"
            "(async()=>{\n"
            "  const O=mount(inp.data);\n"
            "  const htmlZh=O.document.getElementById('view').innerHTML;\n"
            "  const hasActive=run(O,'V2_ACTIVE?.kind===\"home\"');\n"
            "  const hasTlSvg=!!O.document.getElementById('tlbox')?.innerHTML.includes('<svg ');\n"
            "  const tlOwned=O.document.getElementById('tlctl')?.getAttribute?.('data-v2-owned')==='1';\n"
            "  run(O,'location.hash=\"#/kpi/compute\";render(\"keep\");');await Promise.resolve();await Promise.resolve();\n"
            "  const htmlKpi=O.document.getElementById('view').innerHTML;\n"
            "  run(O,'location.hash=\"#/\";AL_EXP=true;render(false);');await Promise.resolve();await Promise.resolve();\n"
            "  const htmlExp=O.document.getElementById('view').innerHTML;\n"
            "  run(O,'setLangPref(\"en\");');await Promise.resolve();await Promise.resolve();\n"
            "  const htmlEn=O.document.getElementById('view').innerHTML;\n"
            "  run(O,'location.hash=\"#/log\";render(true);');\n"
            "  const unmounted=run(O,'V2_ACTIVE===null');\n"
            "  const E=mount(inp.evil);\n"
            "  const htmlEvil=E.document.getElementById('view').innerHTML;\n"
            "  const rawEvil=/<i id=x>|<script>|<!--(?!(?:v-if)?-->)/.test(htmlEvil);\n"
            "  console.log(JSON.stringify({\n"
            "    hasActive,unmounted,hasTlSvg,tlOwned,\n"
            "    zhOk:htmlZh.includes('class=\"kpis ')&&htmlZh.includes('data-hkpi=\"compute\"')&&htmlZh.includes('data-v2-owned=\"1\"')&&!leak(htmlZh)&&!keyRe.test(htmlZh),\n"
            "    kpiOn:htmlKpi.includes('kpi-go on')&&htmlKpi.includes('data-hkpi=\"compute\"')&&htmlKpi.includes('aria-expanded=\"true\"'),\n"
            "    alOpen:!htmlZh.includes('id=\"home-alerts\"')||!htmlZh.includes('data-alexp')||htmlExp.includes('al-open'),\n"
            "    svcOk:htmlZh.includes('svc-fold')&&htmlZh.includes('svc-t'),\n"
            "    enOk:htmlEn.includes('Details')&&!leak(htmlEn)&&!keyRe.test(htmlEn),\n"
            "    evilSafe:!rawEvil&&!leak(htmlEvil),\n"
            "  }));\n"
            "})().catch(e=>{console.error(e);process.exit(1);});\n"
        )
        p = self._run_maint_node(js, {"ov": ov_html, "data": ov_data, "evil": evil_data})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"v2-overview e2e 断言失败 {k}: {res}")

    def test_v2_overview_r1_fixes_regression(self):
        """PR #2098 R1 回归：svc 置顶不丢、远景控制栏不被轮询覆盖、后台接管保留滚动位置、恢复任务模块后异步定位高亮。"""
        ov_data = S.overview()
        trust_data = S.overview_timeline_trust()
        ov_html = C.render_offline("overview.html", ov_data)
        js = (
            "const fs=require('fs'),vm=require('vm'),{mkCtx,run,fire,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.ov.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const mk=data=>{const O=mkCtx(m[1],data,{filename:'overview.js',path:'/',hash:'#/',me:{...ADMIN_ME,account:true,lang:'zh-CN',resolved_lang:'zh-CN'}});\n"
            "  O.loadRt=()=>{new vm.Script(fs.readFileSync('labmon/web_dist/v2-runtime.js','utf8'),{filename:'v2-runtime.js'}).runInContext(O);\n"
            "    new vm.Script(fs.readFileSync('labmon/web_dist/v2-overview.js','utf8'),{filename:'v2-overview.js'}).runInContext(O);};\n"
            "  return O;};\n"
            "(async()=>{\n"
            "  // 1) 后台接管保留滚动位置\n"
            "  const S=mk(inp.data);run(S,'render(true);pageScroller().scrollTop=700;');\n"
            "  S.loadRt();run(S,'render(false);');\n"
            "  const scrollKept=run(S,'pageScroller().scrollTop')===700;\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  const scrollKeptAfterFlush=run(S,'pageScroller().scrollTop')===700;\n"
            "  // 2) svc 置顶时不被 filter(homeModAllowed) 下标 0 误杀\n"
            "  run(S,'saveHomePrefs({...homePrefs(),order:[\"svc\",\"kpi\",\"projects\",\"tasks\",\"hosts\",\"rec\"],hidden:[]});render(false);');\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  const svcFirst=run(S,'homeOverviewContext().activeOrder[0]===\"svc\"')&&S.document.getElementById('view').innerHTML.includes('id=\"hmod-svc\"');\n"
            "  // 3) 隐藏 tasks 后点击 [data-hjump=\"hmod-tasks\"]，等待 Vue 挂载后完成滚动与 jump-hi 高亮\n"
            "  run(S,'saveHomePrefs({...homePrefs(),hidden:[\"tasks\"]});render(false);');\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  let jumped=false,hi=false;\n"
            "  const origGet=S.document.getElementById;\n"
            "  S.document.getElementById=id=>{const el=origGet.call(S.document,id);if(id==='hmod-tasks'&&el&&!el._hooked){el._hooked=1;el.scrollIntoView=()=>{jumped=true;};const oa=el.classList.add.bind(el.classList);el.classList.add=c=>{if(c==='jump-hi')hi=true;return oa(c);};}return el;};\n"
            "  const hb={dataset:{hjump:'hmod-tasks'},closest:s=>s==='[data-hjump]'?hb:null};\n"
            "  fire(S,'click',hb);\n"
            "  await Promise.resolve();await Promise.resolve();await Promise.resolve();\n"
            "  // 4) 存在远景预测时，再次 render(false) 不得冲掉 data-tl-far-mode 控件\n"
            "  const T=mk(inp.trust);T.loadRt();run(T,'render(true);');\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  const far1=T.document.getElementById('tlctl')?.innerHTML||'';\n"
            "  run(T,'render(false);');\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  const far2=T.document.getElementById('tlctl')?.innerHTML||'';\n"
            "  console.log(JSON.stringify({scrollKept,scrollKeptAfterFlush,svcFirst,jumped,hi,farKept:far1.includes('data-tl-far-mode=\"agg\"')&&far2.includes('data-tl-far-mode=\"agg\"')}));\n"
            "})().catch(e=>{console.error(e);process.exit(1);});\n"
        )
        p = self._run_maint_node(js, {"ov": ov_html, "data": ov_data, "trust": trust_data})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"v2-overview R1 回归失败 {k}: {res}")

    def test_v2_overview_m3_4b_modules_and_host_narrow_rs(self):
        """M3-4b：验证 Vue 渲染项目卡/主机概况/池水位条/记录卡/新手引导与 #/host 窄屏资源卡 CSS 规则。"""
        ov_data = S.overview()
        user_data = S.overview_user()
        ov_html = C.render_offline("overview.html", ov_data)
        js = (
            "const fs=require('fs'),vm=require('vm'),{mkCtx,run,leak,ADMIN_ME,USER_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.ov.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const mk=(data,me)=>{const O=mkCtx(m[1],data,{filename:'overview.js',path:'/',hash:'#/',me});\n"
            "  new vm.Script(fs.readFileSync('labmon/web_dist/v2-runtime.js','utf8'),{filename:'v2-runtime.js'}).runInContext(O);\n"
            "  new vm.Script(fs.readFileSync('labmon/web_dist/v2-overview.js','utf8'),{filename:'v2-overview.js'}).runInContext(O);\n"
            "  return O;};\n"
            "const A=mk(inp.data,{...ADMIN_ME,account:true,lang:'zh-CN',resolved_lang:'zh-CN'});\n"
            "run(A,'saveHomePrefs({...homePrefs(),hidden:[]});ST.set(\"cardOpen\",{\"rec:home\":1});render(true);');\n"
            "const aHtml=A.document.getElementById('view').innerHTML;\n"
            "run(A,'location.hash=\"#/host/srv-a\";render(true);');\n"
            "const hHtml=A.document.getElementById('view').innerHTML;\n"
            "const U=mk({...inp.user,projects:[],hosts:[],pool:{pools:[]}},{...USER_ME,account:true,push_configured:false,lang:'zh-CN',resolved_lang:'zh-CN',own:[],hosts:[],pools:[]});\n"
            "run(U,'render(true);');\n"
            "const uHtml=U.document.getElementById('view').innerHTML;\n"
            "console.log(JSON.stringify({\n"
            "  hasProjects:aHtml.includes('class=\"prows\"')&&aHtml.includes('class=\"prow'),\n"
            "  hasHosts:aHtml.includes('data-hact=\"host-mode\"')&&aHtml.includes('data-v=\"card\"'),\n"
            "  hasRec:aHtml.includes('data-fold=\"rec:home\"')&&aHtml.includes('data-rtab=\"done\"'),\n"
            "  hasOnboard:uHtml.includes('class=\"ob-list\"')&&uHtml.includes('class=\"ob-step'),\n"
            "  hasResClasses:hHtml.includes('class=\"sm mut rs-range-sub\"')&&hHtml.includes('class=\"seg rs-range-seg\"'),\n"
            "  clean:!leak(aHtml)&&!leak(uHtml)&&!leak(hHtml),\n"
            "}));\n"
        )
        p = self._run_maint_node(js, {"ov": ov_html, "data": ov_data, "user": user_data})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"M3-4b E2E 断言失败 {k}: {res}")
        css = (C.HERE / "overview.css").read_text(encoding="utf-8")
        self.assertIn(".rs > .spk, .rs-range-sub, .rs-range-seg { display: none; }", css)
        self.assertIn("minmax(6.8em, 8em)", css)

    def test_v2_project_island_e2e_and_hrow_mid_css(self):
        """M3-5a：在线项目页挂载 v2-project 岛（顶栏/待办/KPI/时间线槽位/计划项/运行中/资源/任务明细、热切复用、XSS、双语与卸载）及中屏主机行不裁切 CSS。"""
        pj_data = S.project()
        pj_data_b = {**S.project(), "id": "proj-b", "title": "Project Beta"}
        pj_evil = S.project_evil()
        pj_html = C.render_offline("page.html", pj_data, title=pj_data["title"])
        js = (
            "const fs=require('fs'),vm=require('vm'),{mkCtx,run,leak,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.pg.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const keyRe=/\\b(?:common|auth|member|disk|colab|onboard)\\.(?!md\\b|txt\\b|json\\b|py\\b|sh\\b|research\\.google\\.com\\b)[a-z0-9_]+\\b/;\n"
            "const mount=data=>{const P=mkCtx(m[1],data,{filename:'page.js',path:'/p/'+data.id+'/',me:{...ADMIN_ME,account:true,lang:'zh-CN',resolved_lang:'zh-CN'}});\n"
            "  new vm.Script(fs.readFileSync('labmon/web_dist/v2-runtime.js','utf8'),{filename:'v2-runtime.js'}).runInContext(P);\n"
            "  new vm.Script(fs.readFileSync('labmon/web_dist/v2-project.js','utf8'),{filename:'v2-project.js'}).runInContext(P);\n"
            "  run(P,'render();');return P;};\n"
            "(async()=>{\n"
            "  const P=mount(inp.data);\n"
            "  const htmlZh=P.document.getElementById('app').innerHTML;\n"
            "  const mounted=run(P,'!!V2_PG_ACTIVE');\n"
            "  const hasTl=!!P.document.getElementById('tlbox')?.getAttribute?.('data-own')!==null&&htmlZh.includes('id=\"tlbox\"');\n"
            "  run(P,'switchPageFrame({projectId:\"proj-b\",title:\"Project Beta\",snap:'+JSON.stringify(inp.b)+'});');\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  const hotKept=run(P,'!!V2_PG_ACTIVE');\n"
            "  const htmlB=P.document.getElementById('app').innerHTML;\n"
            "  run(P,'setLangPref(\"en\");');await Promise.resolve();await Promise.resolve();\n"
            "  const htmlEn=P.document.getElementById('app').innerHTML;\n"
            "  run(P,'destroyPageFrame(\"test\");');\n"
            "  const unmounted=run(P,'V2_PG_ACTIVE===null');\n"
            "  const E=mount(inp.evil);\n"
            "  const htmlEvil=E.document.getElementById('app').innerHTML;\n"
            "  const rawEvil=/<i id=x>|<script>|<!--(?!(?:v-if)?-->)/.test(htmlEvil);\n"
            "  console.log(JSON.stringify({\n"
            "    mounted,hasTl,hotKept,unmounted,\n"
            "    zhOk:htmlZh.includes('class=\"kpis\"')&&htmlZh.includes('class=\"top\"')&&!leak(htmlZh)&&!keyRe.test(htmlZh),\n"
            "    bOk:htmlB.includes('Project Beta'),\n"
            "    enOk:htmlEn.includes('Project Beta')&&!leak(htmlEn)&&!keyRe.test(htmlEn),\n"
            "    evilSafe:!rawEvil&&!leak(htmlEvil),\n"
            "  }));\n"
            "})().catch(e=>{console.error(e);process.exit(1);});\n"
        )
        p = self._run_maint_node(js, {"pg": pj_html, "data": pj_data, "b": pj_data_b, "evil": pj_evil})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"v2-project e2e 断言失败 {k}: {res}")
        css = (C.HERE / "overview.css").read_text(encoding="utf-8")
        self.assertIn("minmax(138px, max-content)", css)

    def test_v2_project_r1_fixes_regression(self):
        """PR #2113 R1 回归：合并每轮 Vue 时间线刷新为 1 次、首次挂载重绑资源观察器、缓存任务定位等 Vue 刷新后执行。"""
        pj_data = S.project()
        base_h = next(h for h in pj_data["hosts"] if not h.get("pool") and not h.get("returned"))
        four_hosts = [{**base_h, "id": f"srv-r{i}", "label": f"srv-r{i}"} for i in range(4)]
        pj_lite = {**pj_data, "hosts": four_hosts, "lite": True, "revisions": {"jobs": "rev1", "resources": "r1"}, "lite_meta": {"jobs_total": 1, "history_omitted": True}}
        pj_html = C.render_offline("page.html", pj_data, title=pj_data["title"])
        js = (
            "const fs=require('fs'),vm=require('vm'),{mkCtx,run,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.pg.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const mk=(data,extra={})=>{const P=mkCtx(m[1],data,{filename:'page.js',path:'/p/'+data.id+'/',me:{...ADMIN_ME,account:true,lang:'zh-CN',resolved_lang:'zh-CN'},...extra});\n"
            "  P.loadV2=()=>{new vm.Script(fs.readFileSync('labmon/web_dist/v2-runtime.js','utf8'),{filename:'v2-runtime.js'}).runInContext(P);\n"
            "    new vm.Script(fs.readFileSync('labmon/web_dist/v2-project.js','utf8'),{filename:'v2-project.js'}).runInContext(P);};\n"
            "  return P;};\n"
            "(async()=>{\n"
            "  // 1) 首次挂载重绑资源可见性观察器到新 #tlbox\n"
            "  const L=mk(inp.lite);\n"
            "  const observed=[];\n"
            "  L.IntersectionObserver=class{constructor(cb){this.cb=cb;}observe(el){observed.push(el);}disconnect(){}};\n"
            "  run(L,'RES_STATE.ioEl={id:\"old-tlbox\"};RES_STATE.io={disconnect(){}};');\n"
            "  L.loadV2();run(L,'render();');\n"
            "  const rebound=run(L,'RES_STATE.ioEl===document.getElementById(\"tlbox\")&&RES_STATE.ioEl!==null');\n"
            "  const obsRebound=observed.length>=1&&observed[observed.length-1]===L.document.getElementById('tlbox');\n"
            "  // 2) 连续 5 轮 await render() 每轮只画 1 次时间线（而非 3 次）；同步连续 5 次仅合并为 1 次\n"
            "  let tlDraws=0;const origDraw=L.drawTimeline;L.drawTimeline=()=>{tlDraws++;return origDraw();};\n"
            "  for(let i=0;i<5;i++){run(L,'NOW+='+(i+1)+';render();');await Promise.resolve();await Promise.resolve();}\n"
            "  const draws5Async=tlDraws;\n"
            "  tlDraws=0;\n"
            "  run(L,'for(let i=0;i<5;i++){NOW+=1;render();}');\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  const draws5Sync=tlDraws;\n"
            "  // 3) 收起态点击缓存页任务后，等待 Vue 创建 #jdet-body 再补丁并高亮目标行\n"
            "  let hiCalled=false,scrolled=false;\n"
            "  const origGet=L.document.getElementById.bind(L.document);\n"
            "  L.focusHit=inp.job;\n"
            "  run(L,'SS.set(\"jobsOpen\",false);JDET_NET.loaded=true;JDET_NET.jobsRev=\"rev1\";JDET_NET.items=[focusHit];JDET_NET.total=1;JDET_NET.offset=0;render();');\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  const origPatch=L.patchJobDetails,origHi=L.highlightFocusedJobRow;\n"
            "  let patchSawBody=false;\n"
            "  L.patchJobDetails=()=>{patchSawBody=!!origGet('jdet-body');return origPatch();};\n"
            "  L.highlightFocusedJobRow=(lane,id)=>{hiCalled=lane===inp.job.lane&&id===inp.job.id&&!!origGet('jdet-body');scrolled=true;return origHi(lane,id);};\n"
            "  run(L,'focusJob(focusHit.lane,focusHit.id);');\n"
            "  const syncHiBeforeFlush=hiCalled;\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  const hiAfterFirstFlush=hiCalled;\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  console.log(JSON.stringify({rebound,obsRebound,draws5Async,draws5Sync,syncHiBeforeFlush,hiAfterFirstFlush,patchSawBody,hiCalled,scrolled}));\n"
            "})().catch(e=>{console.error(e);process.exit(1);});\n"
        )
        job = next(j for j in pj_data["jobs"] if not j.get("dep_ref"))
        p = self._run_maint_node(js, {"pg": pj_html, "lite": pj_lite, "job": job})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        self.assertEqual(
            res,
            {"rebound": True, "obsRebound": True, "draws5Async": 5, "draws5Sync": 1,
             "syncHiBeforeFlush": False, "hiAfterFirstFlush": False, "patchSawBody": True, "hiCalled": True, "scrolled": True},
        )

    def test_v2_project_m3_5b_resources_jobs_and_polish_css(self):
        """M3-5b：原生 Vue 渲染资源卡与任务明细（含 lite 筛选/分页与 FilterMenu）及 3 处 page.css 抛光规则。"""
        pj_data = S.project()
        job = next(j for j in pj_data["jobs"] if not j.get("dep_ref"))
        pj_lite = {**pj_data, "lite": True, "revisions": {"jobs": "r1", "resources": "res1"}, "lite_meta": {"jobs_total": 2, "history_omitted": False}}
        pj_html = C.render_offline("page.html", pj_data, title=pj_data["title"])
        js = (
            "const fs=require('fs'),vm=require('vm'),{mkCtx,run,leak,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.pg.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const P=mkCtx(m[1],inp.lite,{filename:'page.js',path:'/p/'+inp.lite.id+'/',me:{...ADMIN_ME,account:true,lang:'zh-CN',resolved_lang:'zh-CN'}});\n"
            "new vm.Script(fs.readFileSync('labmon/web_dist/v2-runtime.js','utf8'),{filename:'v2-runtime.js'}).runInContext(P);\n"
            "new vm.Script(fs.readFileSync('labmon/web_dist/v2-project.js','utf8'),{filename:'v2-project.js'}).runInContext(P);\n"
            "P.sampleJob=inp.job;\n"
            "(async()=>{\n"
            "  run(P,'SS.set(\"resOpen\",true);SS.set(\"jobsOpen\",true);JDET_NET.loaded=true;JDET_NET.jobsRev=\"r1\";JDET_NET.items=[sampleJob];JDET_NET.total=2;JDET_NET.hasMore=true;render();');\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  let nested=[];run(P,'afterProjectV2Flush(()=>{afterProjectV2Flush(()=>globalThis.__n.push(2));globalThis.__n.push(1);});');\n"
            "  P.__n=nested;\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  const midLen=nested.length;\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  const html=P.document.getElementById('app').innerHTML;\n"
            "  console.log(JSON.stringify({\n"
            "    hasRes:html.includes('id=\"res-sec\"')&&html.includes('data-rw=\"6\"')&&html.includes('class=\"minis\"'),\n"
            "    hasJobs:html.includes('id=\"jdet-body\"')&&html.includes('jdet-net')&&html.includes('data-jpage=\"next\"')&&html.includes('data-jstatus=\"active\"'),\n"
            "    nestedDefer:midLen===1&&nested.join(',')==='1,2',\n"
            "    clean:!leak(html),\n"
            "  }));\n"
            "})().catch(e=>{console.error(e);process.exit(1);});\n"
        )
        p = self._run_maint_node(js, {"pg": pj_html, "lite": pj_lite, "job": job})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"M3-5b E2E 断言失败 {k}: {res}")
        css = (C.HERE / "page.css").read_text(encoding="utf-8")
        self.assertIn(".project-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 3px 8px; }", css)
        self.assertIn(".mini > .row.sm { flex-wrap: wrap; align-items: baseline; gap: 1px 6px; }", css)
        self.assertIn(".jdet tr.run { background: color-mix(in srgb, var(--warn) 7%, transparent);", css)
        self.assertIn(".jdet tr.run td, .jdet tr.hl td { background: transparent; }", css)

    def test_v2_project_m3_5b_r1_fixes_regression(self):
        """PR #2118 R1 回归：首次挂载保留 LAST_PG_CTX 支持局部任务补丁，Vue 筛选菜单复用 visualViewport 监听。"""
        pj_data = S.project()
        job = next(j for j in pj_data["jobs"] if not j.get("dep_ref"))
        pj_lite = {**pj_data, "lite": True, "revisions": {"jobs": "r1", "resources": "res1"}, "lite_meta": {"jobs_total": 2, "history_omitted": False}}
        pj_html = C.render_offline("page.html", pj_data, title=pj_data["title"])
        js = (
            "const fs=require('fs'),vm=require('vm'),{mkCtx,run,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.pg.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const P=mkCtx(m[1],inp.lite,{filename:'page.js',path:'/p/'+inp.lite.id+'/',me:{...ADMIN_ME,account:true,lang:'zh-CN',resolved_lang:'zh-CN'}});\n"
            "new vm.Script(fs.readFileSync('labmon/web_dist/v2-runtime.js','utf8'),{filename:'v2-runtime.js'}).runInContext(P);\n"
            "new vm.Script(fs.readFileSync('labmon/web_dist/v2-project.js','utf8'),{filename:'v2-project.js'}).runInContext(P);\n"
            "const vvL=new Map();P.window.visualViewport={addEventListener:(e,fn)=>vvL.set(e,fn),removeEventListener:(e,fn)=>{if(vvL.get(e)===fn)vvL.delete(e);}};\n"
            "P.sampleJob={...inp.job,id:'first-mount-job'};\n"
            "(async()=>{\n"
            "  run(P,'SS.set(\"jobsOpen\",true);render();');\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  const ctxKept=run(P,'!!LAST_PG_CTX');\n"
            "  run(P,'JDET_NET.loaded=true;JDET_NET.jobsRev=\"r1\";JDET_NET.items=[sampleJob];JDET_NET.total=1;patchJobDetails();');\n"
            "  await Promise.resolve();await Promise.resolve();\n"
            "  const patched=P.document.getElementById('app').innerHTML.includes('first-mount-job');\n"
            "  const br=run(P,'buildProjectPageBridge()');\n"
            "  let placed=null;const origPlace=P.filterMenuPlace;P.filterMenuPlace=el=>{placed=el?.id||el;return origPlace(el);};\n"
            "  const origGet=P.document.getElementById.bind(P.document);\n"
            "  P.document.getElementById=id=>id==='fm-jlane-panel'?{id,style:{},closest:()=>null}:origGet(id);\n"
            "  br.onMenuState('jlane');\n"
            "  const bound=vvL.has('resize')&&vvL.has('scroll');\n"
            "  vvL.get('resize')?.();\n"
            "  const placedId=placed;\n"
            "  br.onMenuState(null);\n"
            "  const unbound=!vvL.size;\n"
            "  run(P,'FMENU=\"tlhost\";');br.onMenuState(null);\n"
            "  const keepTlhost=run(P,'FMENU===\"tlhost\"');\n"
            "  console.log(JSON.stringify({ctxKept,patched,bound,placedId,unbound,keepTlhost}));\n"
            "})().catch(e=>{console.error(e);process.exit(1);});\n"
        )
        p = self._run_maint_node(js, {"pg": pj_html, "lite": pj_lite, "job": job})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout.strip()), {"ctxKept": True, "patched": True, "bound": True, "placedId": "fm-jlane-panel", "unbound": True, "keepTlhost": True})

    def test_v2_ops_island_online_e2e(self):
        """M3-6a/c：在线 #/hosts、#/host/<id>、#/pool、#/me 挂载 v2-ops 岛，并校验 XSS、文案抛光、存量扩池下线与离线兼容。"""
        ov_data = S.overview()
        host_id = ov_data["hosts"][0]["id"]
        ov_data["fleet"]["unknown"] = [{
            "id": "u-xss", "holder": "<img src=x onerror=1>", "label": "PyJob",
            "mb": 2048, "cwd": "/data/exp", "names": ["run.py · a", "run.py · b"], "chain": ["init", "py"],
        }]
        dup_srv = {**ov_data["fleet"]["servers"][0], "id": "srv-dup", "label": "OWNER", "holder": "OWNER", "manage": {"hosted": False}}
        ov_data["fleet"]["servers"].append(dup_srv)
        ov_html = C.render_offline("overview.html", ov_data)
        js = (
            "const fs=require('fs'),vm=require('vm'),{mkCtx,run,leak,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.ov.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const O=mkCtx(m[1],inp.data,{hash:'#/hosts',filename:'overview.js',live:true,me:{...ADMIN_ME,account:true,lang:'zh-CN',resolved_lang:'zh-CN'}});\n"
            "new vm.Script(fs.readFileSync('labmon/web_dist/v2-runtime.js','utf8'),{filename:'v2-runtime.js'}).runInContext(O);\n"
            "new vm.Script(fs.readFileSync('labmon/web_dist/v2-ops.js','utf8'),{filename:'v2-ops.js'}).runInContext(O);\n"
            "(async()=>{\n"
            "  const view=O.document.getElementById('view');\n"
            "  const go=async h=>{O.location.hash=h;run(O,'render(true);');await Promise.resolve();await Promise.resolve();return view.innerHTML;};\n"
            "  const allH=await go('#/hosts'), custH=await go('#/hosts/custom'), scmH=await go('#/hosts/scm');\n"
            "  const hostH=await go('#/host/'+encodeURIComponent(inp.hid)), missH=await go('#/host/__none__');\n"
            "  const poolH=await go('#/pool'), meH=await go('#/me');\n"
            "  const activeMe=run(O,'V2_ACTIVE?.kind');\n"
            "  const noExpand=run(O,'!(\"poolExpand\" in DH) && typeof poolExpandDrawer === \"undefined\" && !canOpenDrawer({drw:{k:\"poolexpand\",id:\"\"}})');\n"
            "  const peerSp=run(O,'t(\"common.dl_shared_peers\",{list:\"srv-a\",more:\"\"})')==='与 srv-a 互通';\n"
            "  await go('#/');\n"
            "  const unmounted=run(O,'!V2_ACTIVE');\n"
            "  const offCtx=mkCtx(m[1],inp.data,{hash:'#/hosts',filename:'overview.js',live:false});\n"
            "  const offOk=run(offCtx,'hostsPage().includes(\"fsum\")&&hostPage('+JSON.stringify(inp.hid)+').includes(\"card\")&&poolPage().includes(\"card\")&&mePage(\"profile\").includes(\"card\")');\n"
            "  const offMiss=run(O,'hostPage(\"__none__\")');\n"
            "  const missOk=missH.includes('没有这台主机')&&missH.includes('返回主机页')&&!missH.includes('&lt;a')&&run(O,'hostMissingModel().href')==='#/hosts'&&offMiss.includes('<a href=\"#/hosts\">返回主机页</a>');\n"
            "  console.log(JSON.stringify({\n"
            "    allOk:allH.includes('v2-mount-hosts')&&allH.includes('fsum')&&!leak(allH),\n"
            "    custOk:custH.includes('v2-mount-hosts')&&!leak(custH),\n"
            "    scmOk:scmH.includes('v2-mount-hosts')&&scmH.includes('run.py × 2')&&!scmH.includes('<img src=x')&&!leak(scmH),\n"
            "    hostOk:hostH.includes('v2-mount-host')&&hostH.includes('card')&&!leak(hostH),\n"
            "    missOk,\n"
            "    poolOk:poolH.includes('v2-mount-pool')&&poolH.includes('pool-card')&&!poolH.includes('#/pool/expand')&&poolH.includes('pcand-hint-close')&&!poolH.includes('&lt;b&gt;')&&/pcand-t[\\s\\S]*?<b>\\d+<\\/b>/.test(poolH)&&!poolH.includes('<b>OWNER</b><span class=\"mut\">OWNER</span>')&&!leak(poolH),\n"
            "    meOk:meH.includes('v2-mount-me')&&meH.includes('acc-hd')&&!leak(meH),\n"
            "    switchedOk:activeMe==='me'&&unmounted, noExpand, peerSp, offOk,\n"
            "  }));\n"
            "})().catch(e=>{console.error(e);process.exit(1);});\n"
        )
        p = self._run_maint_node(js, {"ov": ov_html, "data": ov_data, "hid": host_id})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"M3-6 E2E 断言失败 {k}: {res}")

    def test_v2_colab_island_online_e2e(self):
        """M3-6b：在线 #/colab 挂载 v2-colab 岛，校验多池切换、只读契约、观察者、HTML 片段与离线兼容。"""
        ov_data = S.overview_colab()
        base_pool = ov_data["colab_pools"][0]
        second_pool = {**base_pool, "pool_id": "colab:second", "label": "Second Pool", "_legacy_fallback": True, "sync_stale": True, "provider_online": False, "updated": ov_data["generated"] - 99999, "actions": None}
        shared_obs = {**base_pool, "pool_id": "colab:shared-obs", "label": "Obs Pool", "is_owner": False, "viewer_role": "observer", "role": "observer", "members": ["owner", "alice"], "actions": None}
        ov_data["colab_pools"] = [base_pool, second_pool, shared_obs]
        ov_html = C.render_offline("overview.html", ov_data)
        js = (
            "const fs=require('fs'),vm=require('vm'),{mkCtx,run,leak,ADMIN_ME}=require('./tests/pages/dom.js');\n"
            "const inp=JSON.parse(fs.readFileSync(0,'utf8')),m=inp.ov.match(/<script>([\\s\\S]*?)<\\/script>/);\n"
            "const O=mkCtx(m[1],inp.data,{hash:'#/colab',filename:'overview.js',live:true,me:{...ADMIN_ME,account:true,lang:'zh-CN',resolved_lang:'zh-CN'}});\n"
            "new vm.Script(fs.readFileSync('labmon/web_dist/v2-runtime.js','utf8'),{filename:'v2-runtime.js'}).runInContext(O);\n"
            "new vm.Script(fs.readFileSync('labmon/web_dist/v2-colab.js','utf8'),{filename:'v2-colab.js'}).runInContext(O);\n"
            "(async()=>{\n"
            "  const view=O.document.getElementById('view');\n"
            "  const go=async h=>{O.location.hash=h;run(O,'render(true);');await Promise.resolve();await Promise.resolve();return view.innerHTML;};\n"
            "  const mineH=await go('#/colab');\n"
            "  const onlinePhkg=run(O,'Object.keys(PHKG).some(k=>k.startsWith(\"ch:\"))');\n"
            "  const secondH=await go('#/colab/mine/colab%3Asecond');\n"
            "  const sharedH=await go('#/colab/shared/colab%3Ashared-obs');\n"
            "  const active=run(O,'V2_ACTIVE?.kind');\n"
            "  await go('#/');\n"
            "  const unmounted=run(O,'!V2_ACTIVE');\n"
            "  const offCtx=mkCtx(m[1],inp.data,{hash:'#/colab',filename:'overview.js',protocol:'file:'});\n"
            "  const offH=run(offCtx,'colabPage()');\n"
            "  const offPhkg=run(offCtx,'Object.keys(PHKG).some(k=>k.startsWith(\"ch:\"))');\n"
            "  console.log(JSON.stringify({\n"
            "    mineOk:mineH.includes('v2-mount-colab')&&mineH.includes('colab-pool-card')&&mineH.includes('ent-sw-bar')&&mineH.includes('data-ent-sw=\"1\"')&&/ent-sw-head[\\s\\S]*?<b>\\d+\\/\\d+<\\/b>/.test(mineH)&&!mineH.includes('&lt;b')&&!leak(mineH),\n"
            "    onlinePhkg, offPhkg,\n"
            "    roMissingOk:secondH.includes('colab-pool-card')&&secondH.includes('仅供查看')&&secondH.includes('<code>labmon colab sync</code>')&&!secondH.includes('&lt;code')&&!leak(secondH),\n"
            "    obsOk:sharedH.includes('data-colab-ro=\"1\"')&&sharedH.includes('data-colab-ro-note=\"1\"')&&sharedH.includes('仅供查看')&&!leak(sharedH),\n"
            "    switchedOk:active==='colab'&&unmounted,\n"
            "    offOk:offH.includes('colab-pool-card')&&offH.includes('ent-sw-bar')&&offH.includes('仅供查看')&&!offH.includes('&lt;b')&&!leak(offH),\n"
            "  }));\n"
            "})().catch(e=>{console.error(e);process.exit(1);});\n"
        )
        p = self._run_maint_node(js, {"ov": ov_html, "data": ov_data})
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        for k, v in res.items():
            self.assertTrue(v, f"M3-6b E2E 断言失败 {k}: {res}")

if __name__ == "__main__":
    unittest.main()
