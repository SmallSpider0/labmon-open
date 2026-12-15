"""图文导览和就地帮助共用的入口、示意图与文案预算。"""
import json
import re
from html import unescape
from pathlib import Path

from tests.sizes import SmallTest


ROOT = Path(__file__).resolve().parents[1]


def plain(fragment):
    """去掉标签与排版缩进，保留字间空格和实体代表的字符。"""
    return " ".join(unescape(re.sub(r"<[^>]+>", "", fragment)).split())


class HelpDocsRatchetTest(SmallTest):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.intro = (ROOT / "docs/intro.html").read_text(encoding="utf-8")
        cls.help = (ROOT / "labmon/overview_js/help.js").read_text(encoding="utf-8")
        cls.board = cls.intro.split('<section id="board">', 1)[1].split("</section>", 1)[0]

    def test_embedded_sections(self):
        specs = self.help.split("const HELP_DEEP_SPECS = {", 1)[1].split("\n};", 1)[0]
        sections = dict(re.findall(r'<section id="([^"]+)">(.*?)</section>', self.intro, re.S))
        ids = re.findall(r'\bid="([^"]+)"', self.intro)
        self.assertEqual(len(ids), len(set(ids)), "重复锚点会让抽屉定位到错误位置")
        # 抽屉只克隆选中的节，链接目标必须也在同一个 ShadowRoot 中。
        groups = re.findall(r'\bids:\s*(\[[^\]]+\])', specs)
        self.assertTrue(groups)
        for group in groups:
            keys = json.loads(group)
            self.assertFalse(set(keys) - sections.keys(), group)
            content = "".join(sections[k] for k in keys)
            targets = set(keys) | set(re.findall(r'\bid="([^"]+)"', content))
            self.assertFalse(set(re.findall(r'href="#([^"]+)"', content)) - targets, group)
        self.assertRegex(specs, r'board: .*?看板上看到什么.*?ids: \["board"\]')
        algos = re.findall(r'<div class="algo" id="([^"]+)">', sections["algos"])
        self.assertTrue(algos)
        self.assertEqual(len(algos), self.intro.count('class="algo"'))
        self.assertRegex(specs, rf'algo: .*?（{len(algos)} 节详解）.*?ids: \["algos"\]')
        toc = self.intro.split('<nav class="toc"', 1)[1].split("</nav>", 1)[0]
        self.assertCountEqual(algos, re.findall(r'href="#(a-[^"]+)"', toc))
        for section in sections["algos"].split('<div class="algo"')[1:]:
            self.assertEqual(section.count("<svg "), 1, section[:60])

    def test_navigation(self):
        # 实际可点击的帮助链接与图文导览逐一比对，项目页需要具体项目，单独检查。
        links = re.findall(r'\["([^"]+)",\s*"(#/[^"]*)"\]', self.help)
        routes = {"总览": "#/", "主机": "#/hosts", "算力池": "#/pool", "共享盘": "#/disk",
                  "记录": "#/log", "人员与账号": "#/people", "我的账号": "#/me",
                  "平台服务器": "#/hosts/scm", "独立主机": "#/hosts/custom", "Colab": "#/hosts/colab"}
        names = {(name, route) for name, route in links if route in routes.values()}
        self.assertEqual(names, set(routes.items()))
        self.assertCountEqual(re.findall(r'([^<>]+?) <code>(#/[a-z/]*)</code>', self.board), names)
        self.assertIn("项目 <code>#/p/&lt;id&gt;</code>", self.board)
        self.assertRegex(self.help, r'pages: \[[^\]]*"p"')

    def test_public_copy(self):
        # 去掉样式、代码和标签后再查，不能把正文中的三位、六位单号误当成颜色放过。
        body = self.intro.split("</style>", 1)[1]
        labels = re.findall(r'(?:aria-label|title|alt)="([^"]*)"', body)
        body_no_code = re.sub(r"<code\b[^>]*>.*?</code>", " ", body, flags=re.S)
        copy = plain(body_no_code) + " " + " ".join(labels)
        forbidden = r"(?<!&)#[0-9]+|\d+(?:\.\d+)?px|我的资源|我的外部主机|我的账号 → 概览"
        for source in (copy, self.help):
            match = re.search(forbidden, source)
            if match:
                self.fail(f"帮助文案含单号、样式或旧入口：{source[max(0, match.start() - 12):match.end() + 12]}")
        # #1163：图文导览与就地帮助严禁出现未通俗化的内部工程黑话（允许「垃圾桶」等日常词）
        help_no_comments = "\n".join(
            re.sub(r"\s//.*$", "", ln)
            for ln in self.help.splitlines()
            if not ln.lstrip().startswith(("//", "/*", "*"))
        )
        jargon = (
            r"采样桶|(?<!垃圾)桶|探针|硬熔断|熔断|退避|推模式|降级口径|自动降级|"
            r"心跳超时|下次心跳|心跳|非占位|暂停占位|占位任务|占位占用|未知时长占位|占位保活|"
            r"仅出站|出站\s*(?:HTTPS\s*)?Agent|入站\s*SSH|项目快照|快照仅保留|快照已过时|"
            r"当前快照未确认|离线快照模式|回填|调整轮询|按序轮询|双向长轮询"
        )
        for name, source in (("docs/intro.html", copy), ("labmon/overview_js/help.js", help_no_comments)):
            match = re.search(jargon, source)
            if match:
                self.fail(f"{name} 出现禁用内部术语「{match.group(0)}」：{source[max(0, match.start() - 16):match.end() + 16]}")

    def test_inline_figures(self):
        # 每个内嵌图文块都可以独立挂载，图案和箭头不能引用别节的定义。
        for svg in re.findall(r"<svg\b.*?</svg>", self.intro, re.S):
            self.assertRegex(svg, r'role="img" aria-label="[^"]+"')
            self.assertNotIn("<image", svg)
            refs = set(re.findall(r"url\(#([^)]+)\)", svg))
            self.assertFalse(refs - set(re.findall(r'\bid="([^"]+)"', svg)), svg[:90])

    def test_board(self):
        cards = re.findall(r'<figure class="guide">(.*?)</figure>', self.board, re.S)
        self.assertEqual(len(cards), 6)
        self.assertEqual(self.board.count("<li>"), 4 * len(cards))
        self.assertNotIn('class="row"', self.board, "不要把旧长条目追加到图解后面")
        # 本轮最长要点 34 字，每图四条说明合计最长 118 字。
        for card in cards:
            heading = plain(card.split("<svg", 1)[0])
            with self.subTest(page=heading):
                self.assertRegex(card, r'<svg viewBox="[^"]+" role="img" aria-label="[^"]+">')
                svg, caption = card.split("</svg>")
                self.assertEqual(re.findall("[①②③④]", svg), list("①②③④"))
                points = re.findall(r"<li>(.*?)</li>", caption, re.S)
                self.assertEqual(len(points), 4)
                for point in points:
                    self.assertLessEqual(len(plain(point)), 36, plain(point))
                self.assertLessEqual(len(plain(caption)), 122, heading)

    def test_tips(self):
        tips = self.help.split("const HELP_TIPS = {", 1)[1].split("\n};", 1)[0]
        entries = re.findall(r"^  (\w+): \{(.*?)^  \},", tips, re.M | re.S)
        self.assertTrue(entries)
        self.assertEqual(len(entries), tips.count("def:"))
        for key, block in entries:
            with self.subTest(tip=key):
                definition = json.loads(re.search(r'def: (".*"),', block)[1])
                items = re.search(r"pts: \[(.*?)\n    \],", block, re.S)[1].rstrip().removesuffix(",")
                points = json.loads(f"[{items}]")
                self.assertLessEqual(len(definition), 38, definition)
                self.assertTrue(points)
                for point in points:
                    self.assertLessEqual(len(point), 50, point)
                self.assertLessEqual(len(definition) + sum(map(len, points)), 100)
