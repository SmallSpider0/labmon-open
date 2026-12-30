"""看板与命令行共用的语言偏好、词典与纯文本插值。"""
from __future__ import annotations

from contextvars import ContextVar
from functools import lru_cache
import json
import os
import pkgutil
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from zipimport import zipimporter

from .state import cached_json

SUPPORTED_LANGS = ("zh-CN", "en")
_BY_PRIMARY = {lang.split("-")[0]: lang for lang in SUPPORTED_LANGS}
FRONTEND_NAMESPACES = ("common", "auth", "member", "disk", "colab", "onboard", "admin", "help")
LOGIN_COMMON_KEYS = (
    "aria_all_nav",
    "aria_details",
    "aria_help_tip",
    "aria_nav",
    "close",
    "lang_auto",
    "lang_current",
    "lang_effective",
    "lang_menu_auto",
    "lang_menu_zh",
    "lang_zh",
    "language",
    "net_down",
    "net_say_gave",
    "net_say_poll",
    "net_say_write",
    "req_timeout",
    "request_failed",
    "sign_in",
)
PAGE_I18N_SCOPES: dict[str, tuple[str, ...]] = {
    "overview": FRONTEND_NAMESPACES,
    "page": ("common", "member"),
    "login": ("auth", "common"),
}
# 单语首屏仍要识别后端或历史快照中的原文。只取匹配用的键，不注册为完整词典。
CANONICAL_KEYS = {
    "zh-CN": {
        "common": ("role_admin", "role_user", "entry_lan", "entry_public", "dashboard", "lang_zh", "lang_menu_zh",
                   "htag_personal", "htag_personal_shared", "htag_colab_pool", "htag_eph", "htag_metered",
                   "htag_ext_ddl", "htag_ext", "htag_ret_ddl", "htag_disk_eph", "htag_disk_local", "htag_link_agent",
                   "htag_link_push", "htag_sys_win", "htag_sys_mps", "htag_sys_mac", "htag_sys_tpu", "htag_sys_cpu", "pool_guard_trial", "pool_guard_requeue", "pool_guard_skipped", "pool_guard_recovery", "fop_*"),
        "member": ("acct_lan_only",),
        "colab": ("default_pool_label", "err_src_*", "err_word_*"),
        "admin": ("grab_recover_priority", "fleet_off_absent", "fleet_off_returned", "fleet_off_removed", "fleet_off_conflict"),
        "disk": ("bar_pub_res", "own_public_name", "tm_legend_misc", "tmp_cache_name", "tmp_temp_name"),
    },
    "en": {"member": ("acct_lan_only",), "colab": ("default_pool_label",)},
}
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
        match = _LANGUAGE.fullmatch(item.strip().replace("_", "-"))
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


@lru_cache(maxsize=32)
def _packed_words(resource: str) -> dict:
    """压缩包内的资源随进程固定，磁盘词典仍按文件签名刷新。"""
    try:
        data = pkgutil.get_data("labmon", resource)
        words = json.loads(data) if data else None
    except (OSError, ValueError):
        return {}
    return words if isinstance(words, dict) else {}


def _words(lang: str, namespace: str) -> dict:
    if isinstance(__loader__, zipimporter):
        return _packed_words(f"locales/{lang}/{namespace}.json")
    return cached_json(LOCALES / lang / (namespace + ".json")) or {}


def t(key: str, lang: str = "zh-CN", **params: object) -> str:
    """仅替换命名参数，缺参数原样保留。缺译文时先试另一语言，命令行保留诊断参数。"""
    text = _lookup(key, lang, params, "")
    if text or not key.startswith(("cli.", "errors.")):
        return text or key
    label = "Message unavailable" if lang == "en" else "提示缺失"
    details = ", ".join(f"{name}={value}" for name, value in params.items())
    return f"[{label}: {details}]" if details else f"[{label}]"


def _lookup(key: str, lang: str, params: Mapping[str, object], fallback: str) -> str:
    namespace, _, name = key.partition(".")
    if not name or not re.fullmatch(r"[a-z][a-z0-9_]*", namespace):
        return fallback
    for code in sorted(SUPPORTED_LANGS, key=lambda s: s != lang):
        value = _words(code, namespace).get(name)
        if isinstance(value, str) and value:
            def replace(m: re.Match[str]) -> str:
                arg = params.get(m[1], m[0])
                return arg.render(code) if isinstance(arg, Notice) else str(arg)

            return PLACEHOLDER.sub(replace, value)
    return fallback


class Notice(str):
    """快照只保留中文。翻译参数与回执仅随本轮内存对象传递。"""
    severity: str | None = None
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

    def to_meta(self) -> dict[str, object] | None:
        if not self.key:
            return None
        return {"k": self.key, "p": {k: _encode_meta(v) for k, v in self.params.items()}}


def _encode_meta(value: object) -> object:
    if isinstance(value, Notice) and value.key:
        return {"__n__": value.key, "p": {k: _encode_meta(v) for k, v in value.params.items()}, "f": value.fallback_body}
    if value is None or isinstance(value, (bool, int, float, str)):
        return str(value) if isinstance(value, Notice) else value
    if isinstance(value, (list, tuple)):
        return [_encode_meta(v) for v in value]
    return str(value)


def _decode_meta(value: object) -> object:
    if isinstance(value, dict) and isinstance(value.get("__n__"), str):
        raw_p = value.get("p")
        params = {str(k): _decode_meta(v) for k, v in raw_p.items()} if isinstance(raw_p, Mapping) else {}
        return Notice(str(value.get("f") or ""), value["__n__"], params)
    return value


def notice_from_meta(meta: object, fallback: str) -> Notice | None:
    """从快照落盘的精简 i18n 元数据还原 Notice 对象，结构不合法时返回 None。"""
    if not isinstance(meta, Mapping) or not isinstance(meta.get("k"), str) or not meta["k"]:
        return None
    raw_p = meta.get("p")
    params = {str(k): _decode_meta(v) for k, v in raw_p.items()} if isinstance(raw_p, Mapping) else {}
    return Notice(fallback, meta["k"], params)


def render_meta(meta: object, lang: str, fallback: str) -> str:
    """按快照落盘的精简 i18n 元数据渲染目标语言文案，失败或中文时回退原文。"""
    if lang == "zh-CN":
        return fallback
    notice_obj = notice_from_meta(meta, fallback)
    return notice_obj.render(lang) if notice_obj is not None else fallback


def notice(key: str, *, severity: str | None = None, title: str = "", title_params: Mapping[str, object] | None = None,
           **params: object) -> Notice:
    """从通知词典构造中文快照与可延迟渲染的标题、正文。"""
    key = "notify." + key
    title_key = "notify." + title if title else ""
    head = _lookup(title_key, "zh-CN", title_params or {}, "") if title else ""
    text = _lookup(key, "zh-CN", params, "")
    msg = Notice(f"{head}：{text}" if head else text, key, params, title_key=title_key, title_params=title_params)
    msg.severity = severity
    msg.fallback_body, msg.fallback_title = text, head or "labmon"
    return msg


def frontend_bundle(root: Path | None = None, *, scope: str | None = None, language: str | None = None) -> dict[str, dict[str, dict[str, str]]]:
    """按页面域和语言导出前端词典（默认双语全量 8 域）。cached_json 按文件签名失效，返回副本。"""
    root = root or LOCALES
    if scope is None:
        namespaces = FRONTEND_NAMESPACES
    else:
        namespaces = PAGE_I18N_SCOPES.get(scope)
        if namespaces is None:
            raise ValueError(f"未知前端词典域：{scope}")
    out: dict[str, dict[str, dict[str, str]]] = {}
    for lang in SUPPORTED_LANGS:
        if language is not None and lang != language:
            continue
        domains: dict[str, dict[str, str]] = {}
        for ns in namespaces:
            words = cached_json(root / lang / (ns + ".json")) or {}
            if scope == "login" and ns == "common":
                words = {k: words[k] for k in LOGIN_COMMON_KEYS if k in words}
            domains[ns] = words
        out[lang] = domains
    return out


def canonical_bundle(root: Path, scope: str, language: str) -> dict[str, dict[str, dict[str, str]]]:
    """仅补当前页面域中另一语言的匹配原文。"""
    other = "zh-CN" if language == "en" else "en"
    domains = {}
    for ns, keys in CANONICAL_KEYS[other].items():
        if ns not in PAGE_I18N_SCOPES[scope]:
            continue
        words = cached_json(root / other / (ns + ".json")) or {}
        prefixes = tuple(k[:-1] for k in keys if k.endswith("*"))
        domains[ns] = {k: v for k, v in words.items() if k in keys or k.startswith(prefixes)}
    return {other: domains}


CLI_PREF = ContextVar("cli_pref", default="auto")


def cli_lang() -> str:
    return resolve_lang(CLI_PREF.get())


def cli_headers() -> dict[str, str]:
    pref = CLI_PREF.get()
    headers = {"Accept-Language": cli_lang()}
    if pref in SUPPORTED_LANGS:
        headers["X-Labmon-Lang"] = pref
    return headers


def cli(key: str, **params: object) -> str:
    return t("cli." + key, cli_lang(), **params)


@lru_cache(maxsize=16)
def _reverse(namespace: str, entries: tuple[tuple[str, str], ...], prefix: str = "") -> tuple[dict[str, str], list[tuple[re.Pattern[str], str]]]:
    """只对整句匹配。普通参数限定为单个标识符，路径与诊断可含空格。"""
    fixed = {}
    patterns = []
    for key, value in entries:
        if namespace == "cli" and not key.startswith("reply_"):
            continue
        if prefix and not key.startswith(prefix):
            continue
        name = namespace + "." + key
        if not PLACEHOLDER.search(value):
            fixed[value] = name
            continue
        parts = PLACEHOLDER.split(value)
        pattern = re.escape(parts[0])
        for field, literal in zip(parts[1::2], parts[2::2]):
            capture = r"[\w.:@/-]+"
            if field in ("home", "reason", "renew", "until", "holder", "label", "token_name", "items"):
                capture = ".+?"
            elif field == "scope":
                capture = "「[^」]+」(?:或「[^」]+」)*"
            elif field == "hosts":
                capture = "(?:：[^，]+)?"
            pattern += f"(?P<{field}>{capture})" + re.escape(literal)
        patterns.append((re.compile(pattern), name))
    return fixed, patterns


def _translate(message: str, namespace: str, lang: str, *, prefix: str = "") -> str:
    if lang != "en":
        return message
    entries = _words("zh-CN", namespace)
    fixed, patterns = _reverse(namespace, tuple(entries.items()), prefix)
    if (key := fixed.get(message)) and not key.startswith("errors.scope_"):
        return _lookup(key, lang, {}, message)
    for pattern, key in patterns:
        if match := pattern.fullmatch(message):
            params = match.groupdict()
            if "scope" in params:
                params["scope"] = " or ".join(_lookup(fixed.get(label, ""), lang, {}, label)
                                              for label in params["scope"][1:-1].split("」或「"))
            return _lookup(key, lang, params, message)
    return message


def error_text(message: str, lang: str) -> str:
    return message.render(lang) if isinstance(message, Notice) else _translate(message, "errors", lang)


def ok_text(message: str, lang: str) -> str:
    """只匹配已知写操作提示（ok_ 前缀）或延迟翻译 Notice，未知自由文本原样透传。"""
    return message.render(lang) if isinstance(message, Notice) else _translate(message, "errors", lang, prefix="ok_")


def localize_response(code: int, obj: object, lang: str) -> object:
    if lang != "en" or not isinstance(obj, dict):
        return obj
    if code >= 400 and isinstance(obj.get("error"), str):
        return {**obj, "error": error_text(obj["error"], lang)}
    if 200 <= code < 300 and isinstance(obj.get("msg"), str):
        return {**obj, "msg": ok_text(obj["msg"], lang)}
    return obj


def cli_label(message: str, lang: str) -> str:
    return _translate(message, "cli", lang)


def cli_response(result: dict, lang: str) -> dict:
    """只译命令行自身的提示，原始命令输出和多行日志不拆行处理。"""
    if lang != "en":
        return result
    reply = result.copy()
    for field in ("usage", "err", "out"):
        value = result.get(field)
        if not isinstance(value, str) or not value:
            continue
        prefix = "[labmon] " if value.startswith("[labmon] ") else ""
        if field == "out" and not prefix:
            continue
        message = value.removeprefix(prefix).removesuffix("\n")
        text = cli_label(message, lang)
        if text == message and field != "out":
            text = error_text(message, lang)
        reply[field] = prefix + text + ("\n" if value.endswith("\n") else "")
    return reply


def notice_parts(parts: list[str], *, separator: str = "parts") -> str:
    """合并同一事件的短说明，保留各段的延迟翻译。"""
    if not parts:
        return ""
    message = parts[0]
    for part in parts[1:]:
        message = notice(separator, first=message, second=part)
    return message
