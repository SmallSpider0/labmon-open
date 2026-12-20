"""双语词典与页面文案门禁。

迁移后运行 python3.11 -m tests.test_i18n_ratchet --update 并核对差异。
更新只下调已有文件的预算，删除已移除的文件。新文件一律从零开始。
"""
import json
import re
import sys
import tomllib
from pathlib import Path

from labmon import i18n
from tests import _repo_scan
from tests.sizes import SmallTest

ROOT = Path(__file__).resolve().parents[1]
BUDGET = ROOT / "tests/i18n_budget.json"
HAN = re.compile(r"[\u4e00-\u9fff]")


def chinese_lines():
    return {rel: sum(bool(HAN.search(line)) for line in _repo_scan.code_lines(ROOT, rel))
            for _, rel in _repo_scan.iter_files(ROOT, "labmon", (".html", ".js", ".css"))}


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
                if domain not in {"member", "disk", "colab", "onboard"}:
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


if __name__ == "__main__" and sys.argv[1:] == ["--update"]:
    BUDGET.write_text(json.dumps(check_budget(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
