"""图文导览和就地帮助共用的入口、示意图与文案预算。"""
import json
import re
from html import unescape
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

from tests.sizes import SmallTest
from tests.test_i18n_ratchet import unique_keys


ROOT = Path(__file__).resolve().parents[1]


def plain(fragment):
    """去掉标签与排版缩进，保留字间空格和实体代表的字符。"""
    return " ".join(unescape(re.sub(r"<[^>]+>", "", fragment)).split())


def intro_body(raw, english):
    """按独立导览的富文本槽位还原两种语言，保留 DOM 链接和 SVG 引用。"""
    data = json.loads(raw.split('id="intro-i18n">', 1)[1].split("</script>", 1)[0], object_pairs_hook=unique_keys)
    root = ET.fromstring('<div class="wrap">' + raw.split('<div class="wrap">', 1)[1].split("<script", 1)[0])
    for attr, domain in (("data-i18n", "text"), ("data-i18n-rich", "rich"), ("data-i18n-attr", "attr")):
        if {el.get(attr) for el in root.iter() if attr in el.attrib} != data[domain].keys():
            raise ValueError(f"导览 {domain} 译文与标记不匹配")
    for el in list(root.iter()):
        if key := el.attrib.pop("data-i18n-attr", None):
            for name, value in data["attr"][key].items():
                if name == "aria-label" and not el.get(name, "").strip():
                    raise ValueError(key)
                if english:
                    el.set(name, value)
        if key := el.attrib.pop("data-i18n", None):
            if len(el) or not (el.text or "").strip():
                raise ValueError(key)
            if english:
                el.text = data["text"][key]
        if key := el.attrib.pop("data-i18n-rich", None):
            parts = re.split(r"\{(\d+)\}", data["rich"][key])
            slots = list(map(int, parts[1::2]))
            if sorted(slots) != list(range(len(el))):
                raise ValueError(f"{key} 富文本槽位不完整")
            if english:
                el.text = parts[0]
                el[:] = [el[i] for i in slots]
                for child, tail in zip(el, parts[2::2]):
                    child.tail = tail
    return ET.tostring(root, encoding="unicode", method="html"), data


class HelpDocsRatchetTest(SmallTest):
    lang = "zh-CN"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.en = cls.lang == "en"
        cls.raw = (ROOT / "docs/intro.html").read_text(encoding="utf-8")
        cls.intro, cls.data = intro_body(cls.raw, cls.en)
        cls.help = (ROOT / "labmon/overview_js/help.js").read_text(encoding="utf-8")
        cls.words = json.loads((ROOT / f"labmon/locales/{cls.lang}/help.json").read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
        cls.board = cls.intro.split('<section id="board">', 1)[1].split("</section>", 1)[0]

    def test_dictionary(self):
        keys = set(re.findall(r't\("help\.(\w+)"', self.help))
        self.assertEqual(self.words.keys(), keys)
        self.assertGreaterEqual(len(keys), 232)
        self.assertEqual(set(self.data["langBar"]), {"zh", "en", "auto", "aria"})
        self.assertEqual(self.data["langBar"]["zh"], "中文")
        self.assertEqual(set(self.data), {"title", "description", "langBar", "text", "rich", "attr"})

        def check(obj):
            if isinstance(obj, dict):
                self.assertTrue(obj)
                for value in obj.values():
                    check(value)
            else:
                self.assertIsInstance(obj, str)
                self.assertTrue(obj.strip())
                self.assertNotRegex(obj, r"(?i)\b(?:TODO|TBD|FIXME)\b")

        check(self.words)
        check(self.data)
        if self.en:
            self.assertNotRegex(self.intro, r'(?:aria-label|title|alt)="[^"]*[\u4e00-\u9fff]')
            for k, v in self.data.items():
                if k != "langBar":
                    self.assertNotRegex(json.dumps(v, ensure_ascii=False), r"[\u4e00-\u9fff]")
            self.assertNotRegex(plain(self.intro), r"[\u4e00-\u9fff]")

    def test_embedded_sections(self):
        specs = self.help.split("const HELP_DEEP_SPECS = {", 1)[1].split("\n};", 1)[0]
        sections = dict(re.findall(r'<section id="([^"]+)">(.*?)</section>', self.intro, re.S))
        ids = re.findall(r'\bid="([^"]+)"', self.raw.split('id="intro-i18n">')[0])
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
        self.assertRegex(specs, r'board: .*?help\.deep_board.*?ids: \["board"\]')
        self.assertIn("what you see on the dashboard" if self.en else "看板上看到什么", self.words["deep_board"])
        self.assertEqual(self.intro.count("SKILL.md#unified-experiment-workflow"), 2)
        algos = re.findall(r'<div class="algo" id="([^"]+)">', sections["algos"])
        self.assertEqual(len(algos), 20)
        self.assertEqual(len(algos), self.intro.count('class="algo"'))
        self.assertRegex(specs, r'algo: .*?help\.deep_algo.*?ids: \["algos"\]')
        self.assertIn(f"({len(algos)} sections)" if self.en else f"（{len(algos)} 节详解）", self.words["deep_algo"])
        toc = self.intro.split('<nav class="toc"', 1)[1].split("</nav>", 1)[0]
        self.assertCountEqual(algos, re.findall(r'href="#(a-[^"]+)"', toc))
        for section in sections["algos"].split('<div class="algo"')[1:]:
            self.assertEqual(section.count("<svg "), 1, section[:60])

    def test_navigation(self):
        # 实际可点击的帮助链接与图文导览逐一比对，项目页需要具体项目，单独检查。
        links = [(self.words[k], route) for k, route in re.findall(r'\[t\("help\.(\w+)"\),\s*"(#/[^"]*)"\]', self.help)]
        routes = {"总览": "#/", "主机": "#/hosts", "算力池": "#/pool", "存储": "#/disk",
                  "记录": "#/log", "人员与账号": "#/people", "我的账号": "#/me",
                  "平台服务器": "#/hosts/scm", "独立主机": "#/hosts/custom", "Colab池": "#/colab"}
        if self.en:
            routes = dict(zip(("Overview", "Hosts", "GPU Pool", "Storage", "Activity", "People", "My account",
                               "Platform hosts", "Standalone Host", "Colab"), routes.values(), strict=True))
        names = {(name, route) for name, route in links if route in routes.values()}
        self.assertEqual(names, set(routes.items()))
        self.assertCountEqual(re.findall(r'([^<>]+?) <code>(#/[a-z/]*)</code>', self.board), names)
        self.assertIn(("Project" if self.en else "项目") + " <code>#/p/&lt;id&gt;</code>", self.board)
        self.assertRegex(self.help, r'pages: \[[^\]]*"p"')

    def test_public_copy(self):
        # 去掉样式、代码和标签后再查，不能把正文中的三位、六位单号误当成颜色放过。
        body = self.intro
        labels = re.findall(r'(?:aria-label|title|alt)="([^"]*)"', body)
        body_no_code = re.sub(r"<code\b[^>]*>.*?</code>", " ", body, flags=re.S)
        copy = plain(body_no_code) + " " + " ".join(labels)
        if self.en:
            copy += " " + " ".join([self.data["title"], self.data["description"], *self.data["langBar"].values()])
        else:
            copy += " " + plain(self.raw.split("</style>", 1)[1].split('<div class="wrap">', 1)[0])
        forbidden = r"(?<!&)#[0-9]+|\d+(?:\.\d+)?px|我的资源|我的外部主机|我的账号 → 概览"
        words = "\n".join(self.words.values())
        forbidden += r"|(?i:my resources|my external hosts|my account → overview)"
        for source in (copy, self.help, words):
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
        jargon += r"|(?i:\b(?:sampling buckets?|probes?|circuit breakers?|backoff|push mode|heartbeats?|placeholder jobs?|outbound.only|inbound SSH|project snapshots?|backfill|long polling)\b)"
        for name, source in (("help.json", words), ("docs/intro.html", copy), ("labmon/overview_js/help.js", help_no_comments)):
            match = re.search(jargon, source)
            if match:
                self.fail(f"{name} 出现禁用内部术语「{match.group(0)}」：{source[max(0, match.start() - 16):match.end() + 16]}")

    def test_inline_figures(self):
        # 每个内嵌图文块都可以独立挂载，图案和箭头不能引用别节的定义。
        figures = re.findall(r"<svg\b.*?</svg>", self.intro, re.S)
        self.assertEqual(len(figures), 32)
        for svg in figures:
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
                    self.assertLessEqual(len(plain(point)), 85 if self.en else 36, plain(point))
                self.assertLessEqual(len(plain(caption)), 290 if self.en else 122, heading)

    def test_tips(self):
        tips = self.help.split("const HELP_TIPS = {", 1)[1].split("\n};", 1)[0]
        entries = re.findall(r"^  (\w+): \{(.*?)^  \},", tips, re.M | re.S)
        self.assertEqual(len(entries), 49)
        self.assertEqual(len(entries), tips.count("get def()"))
        self.assertEqual(len(entries), tips.count("get pts()"))
        for key, block in entries:
            with self.subTest(tip=key):
                keys = re.findall(r't\("help\.(tip_\w+)"\)', block)
                self.assertEqual(keys, [f"tip_{key}_def"] + [f"tip_{key}_p{i}" for i in range(1, len(keys))])
                definition, *points = [self.words[k] for k in keys]
                self.assertLessEqual(len(definition), 90 if self.en else 38, definition)
                self.assertTrue(points)
                for point in points:
                    self.assertLessEqual(len(point), 120 if self.en else 50, point)
                self.assertLessEqual(len(definition) + sum(map(len, points)), 240 if self.en else 100)


class EnglishHelpDocsRatchetTest(HelpDocsRatchetTest):
    lang = "en"


class BilingualGuideTest(SmallTest):
    def check_links(self, path, source):
        for href in re.findall(r"\]\(([^)\n]*)\)", source):
            link = urlsplit(href)
            if link.scheme or link.netloc:
                continue
            target = (path.parent / unquote(link.path)).resolve() if link.path else path
            with self.subTest(file=path.name, href=href):
                self.assertTrue(href and target.is_relative_to(ROOT) and target.exists(), href)
                if link.fragment:
                    body = target.read_text(encoding="utf-8")
                    heads = re.findall(r"^#{1,6} +(.+)$", body, re.M)
                    ids = {re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in heads}
                    ids.update(re.findall(r'\bid="([^"]+)"', body))
                    self.assertIn(unquote(link.fragment), ids)

    def test_guides(self):
        guides = {
            "README.md": (17058, "文档|安装|用法|结构|测试|参与开发（仅提 PR）"),
            "README.en.md": (22716, "Documentation|Installation|Usage|Structure|Tests|Contributing (PR only)"),
            "docs/onboarding.md": (6060, "新组员要从管理员拿到什么|新组员上手步骤|管理员要做的|发给 AI 的上手指令|常见问题"),
            "docs/onboarding.en.md": (11372, "What new members need from an admin|New member onboarding steps|What admins need to do|Prompt to paste to your AI assistant|Common issues"),
        }
        for rel, (limit, sections) in guides.items():
            path = ROOT / rel
            source = path.read_text(encoding="utf-8")
            en = rel.endswith(".en.md")
            peer = path.name.replace(".en.md", ".md") if en else path.name.replace(".md", ".en.md")
            with self.subTest(file=rel):
                self.assertIn(f"]({peer})", source.splitlines()[2])
                self.assertLessEqual(len(" ".join(source.split())), limit)
                if en:
                    original = path.with_name(peer).read_text(encoding="utf-8")
                    self.assertEqual(set(re.findall(r"--[a-z][\w-]*", source)), set(re.findall(r"--[a-z][\w-]*", original)))
                self.assertEqual(re.findall(r"^## (?:\d+\. )?(.+)$", source, re.M), sections.split("|"))
                for cmd in ("labmon login", "labmon host list", "labmon skill sync"):
                    self.assertIn(cmd, source)
                if rel.startswith("README"):
                    self.assertIn("](docs/onboarding" + (".en" if en else "") + ".md)", source)
                    for example in ("labmon wait", "--job", "--json", "--admin", "labmon update"):
                        self.assertIn(example, source)
                else:
                    for example in ("labmon --version", "labmon skill status", "--project", "--ca-file", "--public-url"):
                        self.assertIn(example, source)
                self.check_links(path, source)

    def test_skill_index(self):
        base = ROOT / "skills/lab-experiments"
        attachments = {"onboarding.md", "alerts.md", "lists.md", "sessions.md", "colab.md"}
        self.assertEqual({p.name for p in base.glob("*.md")}, attachments | {"SKILL.md"})
        rule = "> **Always reply in the language the user is using in the conversation. Follow any explicit language preference from the user.**"
        for path in base.glob("*.md"):
            source = path.read_text(encoding="utf-8")
            self.assertEqual(source.splitlines()[5 if path.name == "SKILL.md" else 2], rule, path.name)
            self.check_links(path, source)
        body = (base / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("\n## Non-negotiable rules\n", body)
        self.assertNotIn("## 中文速查", body)
        self.assertLessEqual(len(body.encode()), 12_500)
        for phrase in ("禁 SSH 绕队", "禁低报", "假拆段", "est_min=", "保守估高", "自动接单"):
            self.assertIn(phrase, body)
        lists = (base / "lists.md").read_text(encoding="utf-8")
        for phrase in ("est_min=180", "`est=`", "`base_name`", "`409`", "假拆段"):
            self.assertIn(phrase, lists)
        alerts = (base / "alerts.md").read_text(encoding="utf-8")
        for phrase in ("job_limit:<清单>", "共有池单格时长准入历史"):
            self.assertIn(phrase, alerts)
        self.assertEqual(set(re.findall(r"\]\(([^#)]+\.md)(?:#[^)]+)?\)", body)), attachments)
        self.assertNotIn("```toml", body)
        self.assertEqual((base / "colab.md").read_text(encoding="utf-8").count("(unsafe) → Continue"), 1)

    def test_external_skill_anchors(self):
        skill = (ROOT / "skills/lab-experiments/SKILL.md").read_text(encoding="utf-8")
        heads = re.findall(r"^#{1,6} +(.+)$", skill, re.M)
        anchors = {re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in heads}
        for rel in ("docs/interactions.md", "docs/workflow.html"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            refs = re.findall(r'SKILL\.md#([^\s)"\'>]+)', text)
            self.assertTrue(refs, rel)
            for ref in refs:
                self.assertIn(unquote(ref), anchors, f"{rel} 中的 SKILL.md#{ref} 未命中标题")
