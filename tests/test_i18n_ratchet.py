"""双语词典与页面文案门禁。

迁移后运行 python3.11 -m tests.test_i18n_ratchet --update 并核对差异。
更新只下调已有文件的预算，删除已移除的文件。新文件一律从零开始。
"""
import ast
import json
import re
import sys
import tomllib
from pathlib import Path

from labmon import i18n
from tests import _repo_scan
from tests.sizes import SmallTest
from tools import gen_web_meta

ROOT = Path(__file__).resolve().parents[1]
BUDGET = ROOT / "tests/i18n_budget.json"
PY_BUDGET = ROOT / "tests/py_i18n_budget.json"
HAN = re.compile(r"[\u4e00-\u9fff]")
_NOTICE_SINKS = frozenset({"notify", "_grab_notify", "AlertNotice"})
_NOTICE_CTORS = frozenset({"notice", "notice_parts"})
_MSG_LISTS = frozenset({"ops_msgs", "host_msgs", "auto_msgs"})
_SAFE_NOTICE_HELPERS = frozenset({
    "dur_notice", "op_name", "_step_notice", "alert_summary",
    "down_notice", "up_notice", "lease_notice", "host_down_why",
    "host_down_event_msg", "batch_notice", "standby_notice",
})


def _has_zh_literal(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return bool(HAN.search(node.value))
    if isinstance(node, ast.JoinedStr):
        return any(isinstance(v, ast.Constant) and isinstance(v.value, str) and HAN.search(v.value) for v in node.values)
    return False


def _expr_has_raw_zh(node):
    if _has_zh_literal(node):
        return True
    if isinstance(node, ast.Call):
        fn = node.func.id if isinstance(node.func, ast.Name) else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
        if fn in _NOTICE_CTORS or fn in ("Notice", "t", "_error_notice"):
            return any(_expr_has_raw_zh(kw.value) for kw in node.keywords)
        if fn in _SAFE_NOTICE_HELPERS:
            return False
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return any(_expr_has_raw_zh(e) for e in node.elts)
    if isinstance(node, ast.IfExp):
        return _expr_has_raw_zh(node.body) or _expr_has_raw_zh(node.orelse)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _expr_has_raw_zh(node.left) or _expr_has_raw_zh(node.right)
    return False


def py_notice_zh_hits():
    counts = {}
    needles = (*_NOTICE_SINKS, *_NOTICE_CTORS, *_MSG_LISTS)
    for _, rel in _repo_scan.iter_files(ROOT, "labmon", (".py",)):
        text = _repo_scan.read_text(ROOT, rel)
        if not any(tok in text for tok in needles):
            continue
        tree = _repo_scan.parse_ast(ROOT, rel)
        hit = 0
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func.id if isinstance(node.func, ast.Name) else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
            if fn in _NOTICE_SINKS:
                if node.args and _expr_has_raw_zh(node.args[0]):
                    hit += 1
                if any(kw.arg == "holder_msg" and _expr_has_raw_zh(kw.value) for kw in node.keywords):
                    hit += 1
            elif fn in _NOTICE_CTORS:
                if any(_expr_has_raw_zh(kw.value) for kw in node.keywords):
                    hit += 1
            elif fn in ("append", "extend") and isinstance(node.func, ast.Attribute):
                val = node.func.value
                if isinstance(val, ast.Name) and val.id in _MSG_LISTS and node.args and _expr_has_raw_zh(node.args[0]):
                    hit += 1
        if hit:
            counts[rel] = hit
    return counts


def chinese_lines():
    return {rel: sum(bool(HAN.search(line)) for line in _repo_scan.code_lines(ROOT, rel))
            for path, rel in _repo_scan.iter_files(ROOT, "labmon", (".html", ".js", ".css"))
            # 仅排除与 Python 规范表逐字节一致的生成数据，手改仍计入预算。
            if path != gen_web_meta.OUTPUT or path.read_bytes() != gen_web_meta.render().encode("utf-8")}


def check_budget():
    limits = json.loads(BUDGET.read_text(encoding="utf-8"))
    counts = chinese_lines()
    errors = [f"{rel} 含中文 {n} 行，上限 {limits.get(rel, 0)} 行，请改用词典"
              for rel, n in counts.items() if n > limits.get(rel, 0)]
    if errors:
        raise AssertionError("\n".join(errors))
    return {rel: n for rel, n in counts.items() if rel in limits}


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("词典中存在重复键")
    return result


def dictionaries(lang):
    return {p.stem: json.loads(p.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
            for p in sorted((i18n.LOCALES / lang).glob("*.json"))}


class I18nRatchetTest(SmallTest):
    # 全仓 .py AST 扫描在负载下可能超过 SmallTest 默认 2s 截止时间，与 ArchRatchetTest 对齐。
    TEST_DEADLINE_S = 15.0

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.words = {lang: dictionaries(lang) for lang in i18n.SUPPORTED_LANGS}

    def test_dictionary_keys_and_values(self):
        zh, en = self.words["zh-CN"], self.words["en"]
        self.assertLessEqual(set(i18n.FRONTEND_NAMESPACES), zh.keys())
        self.assertEqual(zh.keys(), en.keys())
        for lang, domains in self.words.items():
            for domain, entries in domains.items():
                self.assertIsInstance(entries, dict, domain)
                self.assertTrue(entries, domain)
                self.assertEqual(entries.keys(), zh[domain].keys(), domain)
                for key, value in entries.items():
                    label = f"{lang}/{domain}.{key}"
                    self.assertTrue(key.strip(), label)
                    self.assertIsInstance(value, str, label)
                    self.assertTrue(value.strip(), label)
                    self.assertNotRegex(value, r"(?i)\b(?:TODO|FIXME|TBD)\b", label)
                    if lang == "en":
                        self.assertNotRegex(value, HAN, label)

    def test_placeholders(self):
        for domain, entries in self.words["zh-CN"].items():
            for key, zh in entries.items():
                label = f"{domain}.{key}"
                en = self.words["en"][domain][key]
                for value in (zh, en):
                    self.assertNotRegex(i18n.PLACEHOLDER.sub("", value), r"[{}]", label)
                self.assertEqual(set(i18n.PLACEHOLDER.findall(zh)), set(i18n.PLACEHOLDER.findall(en)), label)

    def test_glossary_and_forbidden_phrases(self):
        rules = tomllib.loads((i18n.LOCALES / "glossary.toml").read_text(encoding="utf-8"))
        terms = rules["terms"]
        self.assertTrue(terms)
        for lang, domains in self.words.items():
            patterns = rules["forbidden"][lang]
            self.assertTrue(patterns)
            forbidden = re.compile("|".join(patterns), re.I)
            for domain, entries in domains.items():
                for key, value in entries.items():
                    label = f"{lang}/{domain}.{key}"
                    self.assertNotRegex(value, forbidden, label)
                    zh = self.words["zh-CN"][domain][key]
                    if lang == "en" and zh in terms:
                        self.assertEqual(value, terms[zh], label)

    def test_regex_literals_and_comments(self):
        for literal in (r"""/[&<>"']/g""", r'/["\\]/g', r'/[/*"]+\\/g', r'/a\/b["]/i'):
            code = f"x.replace({literal}, fn); "
            self.assertEqual(_repo_scan.strip_js_html_comments(code + "// 注释\nnext()"), code + "\nnext()")
        for code in ('a / b / c', 'a / b /* 注释 */ / c', 'const url = "https://example.org/x"',
                     "const re = /unfinished", "return /abc/", "x = a / b"):
            self.assertEqual(_repo_scan.strip_js_html_comments(code + " // 中文\n/d/"),
                             code.replace("/* 注释 */", "") + " \n/d/")
        self.assertEqual(_repo_scan.strip_js_html_comments("x = /* 注释 */ 2; // 中文"), "x =  2; ")

    def test_no_new_hardcoded_chinese(self):
        check_budget()

    def test_no_raw_chinese_in_notices_and_push(self):
        limits = json.loads(PY_BUDGET.read_text(encoding="utf-8")) if PY_BUDGET.exists() else {}
        counts = py_notice_zh_hits()
        errors = [
            f"{rel} 存在 {n} 处裸中文 notify/notice 参数，上限 {limits.get(rel, 0)}"
            for rel, n in counts.items() if n > limits.get(rel, 0)
        ]
        self.assertEqual(errors, [])

    def test_english_notify_entries_render_without_han(self):
        en = self.words["en"]["notify"]
        for key, value in en.items():
            params = {name: "item" for name in i18n.PLACEHOLDER.findall(value)}
            rendered = i18n.t("notify." + key, "en", **params)
            self.assertTrue(rendered.strip(), key)
            self.assertNotRegex(rendered, i18n.PLACEHOLDER, key)
            self.assertNotRegex(rendered, HAN, key)


if __name__ == "__main__" and sys.argv[1:] == ["--update"]:
    BUDGET.write_text(json.dumps(check_budget(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
