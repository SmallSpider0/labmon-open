"""看板与命令行共用的语言偏好、词典与纯文本插值。"""
from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path

from .state import cached_json

SUPPORTED_LANGS = ("zh-CN", "en")
_BY_PRIMARY = {lang.split("-")[0]: lang for lang in SUPPORTED_LANGS}
FRONTEND_NAMESPACES = ("common", "auth", "member", "disk", "colab", "onboard")
LOCALES = Path(__file__).resolve().parent / "locales"
PLACEHOLDER = re.compile(r"\{([a-zA-Z_][a-zA-Z_0-9]*)\}")
_LANGUAGE = re.compile(r"([a-z]+)(?:-[a-z0-9]+)*(?:\s*;\s*q\s*=\s*(0(?:\.\d{0,3})?|1(?:\.0{0,3})?|\.\d{1,3}))?", re.I)


def normalize_pref(raw: object, *, strict: bool = False) -> str:
    """旧账号缺字段时跟随系统。写入时严格检查原值。"""
    if isinstance(raw, str) and raw in ("auto", *SUPPORTED_LANGS):
        return raw
    if strict:
        raise ValueError("lang 只接受 auto、" + "、".join(SUPPORTED_LANGS))
    return "auto"


def resolve_lang(pref: str = "auto", accept_language: str | None = None, env_lang: str | None = None) -> str:
    """显式偏好优先。请求按权重选首个支持的语言，命令行按环境变量选。"""
    if pref in SUPPORTED_LANGS:
        return pref
    if accept_language is None:
        if env_lang is None:
            env_lang = os.getenv("LABMON_LANG") or os.getenv("LC_ALL") or os.getenv("LANG") or ""
        accept_language = env_lang.split(".", 1)[0].split("@", 1)[0].replace("_", "-")
    best, weight = SUPPORTED_LANGS[0], 0.0
    for item in accept_language.split(","):
        match = _LANGUAGE.fullmatch(item.strip())
        if match:
            q = float(match[2] or "1")
            lang = _BY_PRIMARY.get(match[1].lower())
            if lang and q > weight:
                best, weight = lang, q
    return best


def language_fields(raw: object, accept_language: str) -> dict[str, str]:
    """页面 ME、读取与修改本人偏好共用。浏览器不继承看板进程的语言。"""
    pref = normalize_pref(raw)
    return {"lang": pref, "resolved_lang": resolve_lang(pref, accept_language)}


def t(key: str, lang: str = "zh-CN", **params: object) -> str:
    """仅替换命名参数，缺参数原样保留。缺译文时先试另一语言，再显示键名。"""
    return _lookup(key, lang, params, key)


def _lookup(key: str, lang: str, params: Mapping[str, object], fallback: str) -> str:
    namespace, _, name = key.partition(".")
    if not name or not re.fullmatch(r"[a-z][a-z0-9_]*", namespace):
        return fallback
    for code in sorted(SUPPORTED_LANGS, key=lambda s: s != lang):
        words = cached_json(LOCALES / code / (namespace + ".json"))
        value = words.get(name) if words else None
        if isinstance(value, str) and value:
            def replace(m: re.Match[str]) -> str:
                arg = params.get(m[1], m[0])
                return arg.render(code) if isinstance(arg, Notice) else str(arg)

            return PLACEHOLDER.sub(replace, value)
    return fallback


class Notice(str):
    """快照只保留中文。翻译参数与回执仅随本轮内存对象传递。"""
    hosts: tuple[str, ...] = ()
    sent: Callable[[list[str]], None] | None = None
    only: tuple[str, ...] | None = None
    key: str
    fallback_body: str
    fallback_title: str = "labmon"
    params: Mapping[str, object]
    title_key: str
    title_params: Mapping[str, object]

    def __new__(cls, fallback: str, key: str = "", params: Mapping[str, object] | None = None, *,
                title_key: str = "", title_params: Mapping[str, object] | None = None):
        msg = super().__new__(cls, fallback)
        msg.fallback_body = fallback
        msg.key, msg.params = key, dict(params or {})
        msg.title_key, msg.title_params = title_key, dict(title_params or {})
        return msg

    def render(self, lang: str) -> str:
        if lang == "zh-CN":
            return self.fallback_body
        return _lookup(self.key, lang, self.params, self.fallback_body)

    def title(self, lang: str) -> str:
        return _lookup(self.title_key, lang, self.title_params, self.fallback_title)


def notice(key: str, *, title: str = "", title_params: Mapping[str, object] | None = None,
           **params: object) -> Notice:
    """从通知词典构造中文快照与可延迟渲染的标题、正文。"""
    key = "notify." + key
    title_key = "notify." + title if title else ""
    head = _lookup(title_key, "zh-CN", title_params or {}, "") if title else ""
    text = _lookup(key, "zh-CN", params, "")
    msg = Notice(f"{head}：{text}" if head else text, key, params, title_key=title_key, title_params=title_params)
    msg.fallback_body, msg.fallback_title = text, head or "labmon"
    return msg


def frontend_bundle(root: Path | None = None) -> dict[str, dict[str, dict[str, str]]]:
    """只导出页面用到的域。cached_json 按文件签名失效，返回副本。"""
    root = root or LOCALES
    return {lang: {ns: cached_json(root / lang / (ns + ".json")) or {} for ns in FRONTEND_NAMESPACES}
            for lang in SUPPORTED_LANGS}
