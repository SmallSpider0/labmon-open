"""页面模板、静态资源快照与离线导出。"""
from __future__ import annotations

import functools
import gzip
import hashlib
import json
import re
import struct
import threading
import time
import zlib
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping, NamedTuple, cast

from . import i18n
from .state import file_sig, write_atomic
from .worker.pure import WAIT_STATE_MAP, wait_state, waiting_gpu_n


_SHARED_JS = {"web_meta.generated.js": "web-meta", "common.js": "common", "web_boot.js": "web-boot"}
_JS_SLOT = re.compile(r"/\*__JS:([A-Za-z0-9_./-]+\.js)__\*/")
_I18N_SLOT = re.compile(r"/\*__I18N:([a-z0-9_-]+)__\*/")
_LOGIN_COMMON_SLOT = "/*__LOGIN_COMMON__*/"
_LOGIN_CORE_RE = re.compile(r"/\*__LOGIN_CORE_START__\*/([\s\S]*?)/\*__LOGIN_CORE_END__\*/")
_PAGE_TEMPLATES = ("overview.html", "page.html")
_STYLE_SLOT = "<style>/*__CSS__*/</style>"
_SCRIPT_RE = re.compile(r"<script>([\s\S]*?)</script>")
_ASSET_PREFIX_SLOT = "__LABMON_ASSET_PREFIX__"
_AssetSig = tuple[tuple[int, int, int] | None, ...]


class _AssetBundle(NamedTuple):
    assets: Mapping[str, tuple[bytes, bytes, str]]
    shells: Mapping[tuple[str, str], str]
    ui_version: str
    inline: Mapping[str, str]


class AssetSnapshot(NamedTuple):
    sig: _AssetSig
    bundle: _AssetBundle
    check_at: float


# 只在普通代码状态整理空白。字符串、正则、模板文本和 CSS 转义均原样复制。
_LINE_END = re.compile(r"[\r\n\u2028\u2029]")
_QUOTED = r"'(?:[^'\\]++|\\.)*'" + '|' + r'"(?:[^"\\]++|\\.)*"'
_JS_TOKEN = re.compile(_QUOTED + r"|//[^\r\n\u2028\u2029]*|/\*.*?\*/|\s+|[\w$]+|\+\+|--|=>|\?\.|.", re.S)
_JS_REGEX = re.compile(r"/(?:[^/\\[\r\n\u2028\u2029]++|\\.|\[(?:[^\]\\\r\n\u2028\u2029]++|\\.)*\])+/[dgimsuvy]*")
_TEMPLATE_PART = re.compile(r"(?:[^$`\\]++|\$(?!\{)|\\.)*(?:`|\$\{)", re.S)
_CSS_TOKEN = re.compile(_QUOTED + r"|url\((?:[^()'\"\\]++|\\.)*\)|\\.|/\*.*?\*/|[ \t\r\n\f]+|[^/'\"\\u \t\r\n\f]+|.", re.I | re.S)
_JS_PREFIX = frozenset("return throw case delete void typeof new in instanceof yield await else do of default".split())
_JS_OPERATORS = frozenset("[ = => , ; : ? ! ~ + - * / % & | ^ < >".split())
_JS_CONTROL = frozenset("if while for with switch catch".split())


def _light_minify(source: str, ext: str) -> str:
    """HTTP 资产轻压缩。注释不能粘连词元，含换行的 JS 注释也参与自动分号插入。"""
    js = ext == "js"
    match = (_JS_TOKEN if js else _CSS_TOKEN).match
    out: list[str] = []
    pending = prev = ""
    controls: list[bool] = []
    blocks: list[bool] = []
    templates: list[int] = []  # 每层模板插值开始时的大括号深度
    expression = True
    pos = 0
    while pos < len(source):
        m = match(source, pos)
        assert m
        token = m[0]
        start, pos = pos, m.end()
        if token in ("'", '"'):
            return source
        if token.startswith("/*") or (js and token.startswith("//")):
            if js:
                if _LINE_END.search(token):
                    pending = "\n"
                elif not pending:
                    pending = " "
            elif (not pending and out and out[-1][-1] not in "{}:;,(" and pos < len(source)
                  and source[pos] not in " \t\r\n\f{}:;,)"):
                # CSS 注释分隔词元但不产生后代选择器，紧邻两侧时保留空边界。
                pending = "/**/"
            continue
        if token[0] in " \t\r\n\f" or (js and token.isspace()):
            if _LINE_END.search(token) or pending == "\n":
                pending = "\n"
            else:
                pending += token
            continue
        if pending and out:
            out.append(pending)
        pending = ""
        if js:
            if token == "`" or (token == "}" and templates and templates[-1] == len(blocks)):
                if token == "}":
                    templates.pop()
                part = _TEMPLATE_PART.match(source, pos)
                if not part:
                    return source
                pos = part.end()
                token = source[start:pos]
                expression = token.endswith("${")
                if expression:
                    templates.append(len(blocks))
            elif token == "/" and expression:
                literal = _JS_REGEX.match(source, start)
                if literal:
                    token, pos = literal[0], literal.end()
                expression = literal is None
            elif token == "(":
                controls.append(prev in _JS_CONTROL)
                expression = True
            elif token == ")":
                expression = bool(controls and controls.pop())
            elif token == "{":
                # 语句块结束可接正则，对象字面量结束则可接除法。
                blocks.append(prev in ("", ")", "else", "do", "try", "finally", ";", "{", "}"))
                expression = True
            elif token == "}":
                expression = bool(blocks and blocks.pop())
            elif token not in ("++", "--"):
                expression = (token in _JS_PREFIX and prev not in (".", "?.")) or token in _JS_OPERATORS
            prev = token
        out.append(token)
    return "".join(out)


_LAZY_OVERVIEW_MODULES = (
    "ov-help",
    "ov-account",
    "ov-sched",
    "ov-storage",
    "ov-fleet",
    "ov-fleetops",
    "ov-fleetgrab",
    "ov-project",
    "ov-colab",
    "ov-announce",
)
_LAZY_OVERVIEW_SET = frozenset(_LAZY_OVERVIEW_MODULES)


def _login_common_js(common_src: str) -> str:
    """从唯一 common.js 提取登录页必需的极简运行时（I18N 注册、esc、api/postJSON、mkStore 与双语切换）。"""
    parts = [m.group(1).strip() for m in _LOGIN_CORE_RE.finditer(common_src)]
    if not parts:
        raise ValueError("common.js 缺少登录底座边界标记")
    return "\n".join(parts)


def _data_init_scripts(head_js: str, data_id: str = "labmon-data") -> str:
    """项目页 HTTP 壳与离线总览都从不可执行的 JSON 块读取快照。"""
    init_js = head_js.replace("/*__DATA__*/null", f'JSON.parse(document.getElementById("{data_id}").textContent)', 1)
    return (
        f'<script id="{data_id}" type="application/json">/*__DATA__*/null</script>\n'
        f"<script>\n{init_js}\n</script>"
    )


@functools.lru_cache(maxsize=4)
def pwa_icon_png(size: int = 192) -> bytes:
    """纯标准库生成与 favicon 同款的 labmon PNG 图标（供 apple-touch-icon 与 Web App Manifest 共用，#1111）。"""
    def chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xffffffff)

    def in_rrect(x: float, y: float, rx: float, ry: float, rw: float, rh: float, r: float) -> bool:
        if x < rx or x > rx + rw or y < ry or y > ry + rh:
            return False
        dx = max(rx + r - x, 0.0, x - (rx + rw - r))
        dy = max(ry + r - y, 0.0, y - (ry + rh - r))
        return dx * dx + dy * dy <= r * r

    bg = (0x37, 0x8A, 0xDD)
    fg = (0xFF, 0xFF, 0xFF)
    dim = (0x93, 0xBF, 0xEE)  # #fff 55% 叠加在 #378ADD 上
    dot = (0x5D, 0xCA, 0xA5)
    rows = bytearray()
    for py in range(size):
        rows.append(0)
        y = (py + 0.5) * 32.0 / size
        for px in range(size):
            x = (px + 0.5) * 32.0 / size
            if (x - 22.75) ** 2 + (y - 10.0) ** 2 <= 2.6 * 2.6:
                rows.extend(dot)
            elif in_rrect(x, y, 7.0, 15.0, 4.5, 10.0, 1.5) or in_rrect(x, y, 13.75, 10.0, 4.5, 15.0, 1.5):
                rows.extend(fg)
            elif in_rrect(x, y, 20.5, 18.0, 4.5, 7.0, 1.5):
                rows.extend(dim)
            else:
                rows.extend(bg)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b"")


@functools.lru_cache(maxsize=1)
def pwa_manifest() -> bytes:
    """轻量 Web App Manifest 字节（与 serve.py / 离线预览共用，相对路径兼容反代前缀，#1111）。"""
    return json.dumps({
        "name": "labmon 工作台",
        "short_name": "labmon",
        "start_url": "./",
        "scope": "./",
        "display": "standalone",
        "background_color": "#f4f5f7",
        "theme_color": "#378ADD",
        "icons": [{"src": "apple-touch-icon.png", "sizes": "192x192", "type": "image/png", "purpose": "any"}],
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _script_json(raw_json: str) -> str:
    """脚本内的 JSON 不能提前结束标签。"""
    return raw_json.replace("<", "\\u003c")


def fill_raw(html: str, slot: str, raw_json: str) -> str:
    """只填首个插槽，转义脚本内 JSON 中的 <。"""
    return html.replace(f"/*__{slot}__*/null", _script_json(raw_json), 1)


def fill(html: str, slot: str, data: Any, *, compact: bool = False) -> str:
    """渲染时填 DATA，服务端按请求填 ME。"""
    dump = json.dumps(data, ensure_ascii=False, separators=(",", ":")) if compact else json.dumps(data, ensure_ascii=False)
    return fill_raw(html, slot, dump)


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _normalize_waiting_rows(rows: list[Any]) -> list[Any]:
    """为旧快照的等待行补齐 state 和 gpu_n，保留原始快照。"""
    if not any(isinstance(w, dict) and (w.get("state") not in WAIT_STATE_MAP or w.get("gpu_n") is None) for w in rows):
        return rows
    out = []
    for w in rows:
        if not isinstance(w, dict):
            out.append(w)
            continue
        nw = dict(w)
        if nw.get("state") not in WAIT_STATE_MAP:
            nw["state"] = wait_state(nw)
        if nw.get("gpu_n") is None:
            gn = waiting_gpu_n(nw)
            if gn is not None:
                nw["gpu_n"] = gn
        out.append(nw)
    return out


class WebAssets:
    """HTTP 与离线页面共用一份资源快照。"""

    def __init__(self, norm_job_hold: Callable[[dict[str, Any]], dict[str, Any]],
                 attach_offline_storage: Callable[[dict[str, Any], float | None], dict[str, Any]]) -> None:
        self._norm_job_hold = norm_job_hold
        self._attach_offline_storage = attach_offline_storage
        self.HERE = Path(__file__).resolve().parent
        self._ASSET_CACHE: AssetSnapshot | None = None
        self._ASSET_LOCK = threading.Lock()
        self._ASSET_CHECK_S = 2.0
        self._asset_clock = time.monotonic

    def _read_script(self, rel: str) -> str:
        p = (self.HERE / rel).resolve()
        if not p.is_relative_to(self.HERE) or not p.is_file():
            raise FileNotFoundError(f"找不到内联脚本：{rel}")
        return p.read_text(encoding="utf-8")

    def _i18n_script(self, scope: str, language: str | None = None) -> str:
        """生成单语或双语词典脚本（按页分域，先于或后于 common.js 执行均可自动合并进唯一 I18N 表）。"""
        def encode(bundle: dict) -> str:
            return _script_json(json.dumps(bundle, ensure_ascii=False, separators=(",", ":")))

        root = self.HERE / "locales"
        payload = encode(i18n.frontend_bundle(root, scope=scope, language=language))
        canon = f"window.__LABMON_I18N_CANON__={encode(i18n.canonical_bundle(root, scope, language))};" if language else ""
        return canon + (
            "(function(d){var w=window;if(typeof w.registerI18n==='function'){w.registerI18n(d);}"
            "else{var g=w.__LABMON_I18N__||(w.__LABMON_I18N__={});"
            "for(var l in d){var b=g[l]||(g[l]={});for(var n in d[l])b[n]=d[l][n];}}})"
            f"({payload});"
        )

    def _inline_js(self, html: str, read_js: Callable[[str], str] | None = None) -> str:
        """把模板里的 /*__JS:...__*/、/*__I18N:...__*/ 与登录极简底座替换成对应脚本原文（单文件渲染，file:// 打开也可用）。"""
        if read_js is None:
            read_js = self._read_script
        out = _JS_SLOT.sub(lambda m: read_js(m.group(1)), html)
        out = _I18N_SLOT.sub(lambda m: self._i18n_script(m.group(1)), out)
        if _LOGIN_COMMON_SLOT in out:
            out = out.replace(_LOGIN_COMMON_SLOT, _login_common_js(read_js("common.js")))
        return out

    def _asset_sources(self) -> list[Path]:
        """版本指纹、静态资源与两种页面缓存共用的运行期源文件。"""
        pages = [(self.HERE / tpl).with_suffix(ext) for tpl in _PAGE_TEMPLATES for ext in (".html", ".css")]
        locales = [p for lang in i18n.SUPPORTED_LANGS for p in sorted((self.HERE / "locales" / lang).glob("*.json"))]
        return [*pages, *locales, self.HERE / "login.html", *(self.HERE / name for name in _SHARED_JS),
                *sorted((self.HERE / "page_js").glob("*.js")), *sorted((self.HERE / "overview_js").glob("*.js"))]

    def _page_css(self, tpl: str) -> str:
        return (self.HERE / tpl).with_suffix(".css").read_text(encoding="utf-8")

    def _compute_ui_version(self, sources: list[Path] | None = None) -> str:
        """按全部前端静态资源与页面模板内容计算 12 位短哈希（#559）：仅前端变更时改变，纯后端部署不变。"""
        h = hashlib.sha256()
        for p in sources if sources is not None else self._asset_sources():
            try:
                rel = p.relative_to(self.HERE).as_posix()
            except ValueError:
                rel = p.name
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            h.update(p.read_bytes())
            h.update(b"\0")
        h.update(json.dumps({"scopes": i18n.PAGE_I18N_SCOPES, "login_common": i18n.LOGIN_COMMON_KEYS, "canonical": i18n.CANONICAL_KEYS}, sort_keys=True).encode("utf-8"))
        return h.hexdigest()[:12]

    def _build_static_assets(self) -> _AssetBundle:
        """HTTP 壳、带内容哈希的预压缩资源（含独立按页分域 i18n 词典）与离线模板共用同一批脚本和样式。"""
        read_js = functools.cache(self._read_script)
        inline: dict[str, str] = {}
        assets: dict[str, tuple[bytes, bytes, str]] = {}
        ui_ver = self._compute_ui_version()

        def put(stem: str, ext: str, text: str) -> str:
            raw = _light_minify(text, ext).encode("utf-8")
            h = hashlib.sha256(raw).hexdigest()[:12]
            name = f"{stem}.{h}.{ext}"
            mime = "application/javascript" if ext == "js" else "text/css"
            assets[name] = (raw, gzip.compress(raw, compresslevel=9, mtime=0), mime + "; charset=utf-8")
            return name

        def make_shell(raw_html: str, css: str, scripts: list[str], init: str, preload: list[str]) -> str:
            tags = [f'<meta name="labmon-ui-version" content="{ui_ver}">',
                    f'<link rel="stylesheet" href="{_ASSET_PREFIX_SLOT}{css}">']
            tags.extend(f'<link rel="preload" as="script" href="{url}">' for url in preload)
            tags.extend(f'<script src="{_ASSET_PREFIX_SLOT}{name}" defer></script>' for name in scripts)
            shell = raw_html.replace(_STYLE_SLOT, "\n".join(tags), 1)
            return _SCRIPT_RE.sub(lambda _: init, shell, count=1)

        shared = {rel: (mod, put(mod, "js", read_js(rel))) for rel, mod in _SHARED_JS.items()}
        shells: dict[tuple[str, str], str] = {}

        for tpl in _PAGE_TEMPLATES:
            stem = Path(tpl).stem
            raw = (self.HERE / tpl).read_text(encoding="utf-8")
            script = _SCRIPT_RE.search(raw)
            if not script or _STYLE_SLOT not in raw:
                raise ValueError(f"{tpl} 缺少页面脚本或样式占位符")
            body = script.group(1)
            prefix = "ov" if stem == "overview" else "pg"
            entries = [shared[rel] if rel in shared
                       else (f"{prefix}-{Path(rel).stem}", put(f"{prefix}-{Path(rel).stem}", "js", read_js(rel)))
                       for rel in _JS_SLOT.findall(body)]
            style = self._page_css(tpl)
            offline = raw
            boot_scripts: list[str] = []
            lazy_urls: dict[str, str] = {}
            if stem == "overview":
                offline_js = fill_raw(body.strip(), "ME", "null")
                offline = _SCRIPT_RE.sub(lambda _: _data_init_scripts(offline_js, "labmon-offline-data"), raw, count=1)
                deferred = []
                for mod, name in entries:
                    if mod in ("web-meta", "web-boot"):
                        deferred.append(name)
                    elif mod in _LAZY_OVERVIEW_SET:
                        lazy_urls[mod] = _ASSET_PREFIX_SLOT + name
                    else:
                        boot_scripts.append(_ASSET_PREFIX_SLOT + name)
            else:
                deferred = [name for _, name in entries]
            inline[tpl] = self._inline_js(offline, read_js).replace(_STYLE_SLOT, f"<style>{style}</style>", 1)
            css = put(stem, "css", style)
            dictionaries = {lang: put(f"i18n-{stem}-{lang}", "js", self._i18n_script(stem, lang)) for lang in i18n.SUPPORTED_LANGS}
            urls = {lang: _ASSET_PREFIX_SLOT + name for lang, name in dictionaries.items()}
            i18n_js = f"window.__LABMON_I18N_ASSETS__ = {json.dumps(urls)};"
            for lang, name in dictionaries.items():
                if stem == "overview":
                    init = (f"<script>\n{i18n_js}\n"
                            f"window.__LABMON_LAZY_MODULES__ = {json.dumps(lazy_urls)};\n"
                            f"window.__LABMON_BOOT_SCRIPTS__ = {json.dumps(boot_scripts)};\n"
                            f"window.__LABMON_BOOT_LANG__ = {json.dumps(lang)};\n</script>")
                else:
                    head_js = _I18N_SLOT.sub("", _JS_SLOT.sub("", body)).strip()
                    init = _data_init_scripts(f"{head_js}\n{i18n_js}")
                shells[tpl, lang] = make_shell(raw, css, [name, *deferred], init, boot_scripts)

        # 登录前无法访问 /assets/，登录页始终内联极简运行时与 login 词典。
        inline["login.html"] = self._inline_js((self.HERE / "login.html").read_text(encoding="utf-8"), read_js)
        return _AssetBundle(MappingProxyType(assets), MappingProxyType(shells), ui_ver, MappingProxyType(inline))

    def _source_sig(self) -> _AssetSig:
        return tuple(file_sig(p) for p in self._asset_sources())

    def asset_snapshot(self) -> AssetSnapshot:
        """窗口内无锁读。仅冷启动等待构建，更新期间其他请求沿用已发布的整包。"""
        current = self._ASSET_CACHE
        if current is not None and self._asset_clock() < current.check_at:
            return current
        if not self._ASSET_LOCK.acquire(blocking=current is None):
            assert current is not None
            return current
        try:
            if self._ASSET_CACHE is not current and self._ASSET_CACHE is not None:
                return self._ASSET_CACHE
            sig = self._source_sig()
            if current is not None and current.sig == sig:
                bundle = current.bundle
            else:
                # 部署可能在指纹计算和打包之间改写文件，复核通过才发布。
                try:
                    bundle = self._build_static_assets()
                except FileNotFoundError:
                    if current is None:
                        raise
                    return current
                if self._source_sig() != sig:
                    if current is not None:
                        return current
                    raise RuntimeError("构建期间前端资源发生变化")
            self._ASSET_CACHE = AssetSnapshot(sig, bundle, self._asset_clock() + self._ASSET_CHECK_S)
            return self._ASSET_CACHE
        finally:
            self._ASSET_LOCK.release()

    def asset_sig(self, snapshot: AssetSnapshot | None = None) -> _AssetSig:
        """首屏缓存键与渲染使用同一份已发布签名。"""
        return (snapshot or self.asset_snapshot()).sig

    def _asset_bundle(self) -> _AssetBundle:
        return self.asset_snapshot().bundle

    def static_assets(self) -> Mapping[str, tuple[bytes, bytes, str]]:
        return self._asset_bundle().assets

    def ui_version(self) -> str:
        return self._asset_bundle().ui_version

    def _inline_template(self, tpl: str) -> str:
        return self._asset_bundle().inline[tpl]

    def _page_shell(self, tpl: str, asset_prefix: str | None, snapshot: AssetSnapshot | None, lang: str) -> str:
        if asset_prefix is not None and tpl in _PAGE_TEMPLATES:
            shells = (snapshot or self.asset_snapshot()).bundle.shells
            return shells[tpl, lang].replace(_ASSET_PREFIX_SLOT, asset_prefix)
        return self._inline_template(tpl)

    def render_page_raw(self, tpl: str, raw_json: str = "null", title: str | None = None, asset_prefix: str | None = None, *,
                        snapshot: AssetSnapshot | None = None, lang: str = "zh-CN") -> str:
        """在线总览只取指定版本的语言壳，其余页面复用已序列化的 JSON。"""
        html = self._page_shell(tpl, asset_prefix, snapshot, lang)
        if tpl != "overview.html" or asset_prefix is None:
            html = fill_raw(html, "DATA", raw_json)
        if title:
            html = html.replace("<title>labmon</title>", f"<title>{_esc(title)}</title>", 1)
        return html

    def _normalize_run_rows(self, rows: list[Any]) -> list[Any]:
        """补齐运行中和外部作业的 hold 字段，保留原始快照。"""
        out = None
        for i, j in enumerate(rows):
            if not isinstance(j, dict):
                continue
            nj = self._norm_job_hold(j)
            if nj is not j:
                if out is None:
                    out = list(rows)
                out[i] = nj
        return out if out is not None else rows

    def _normalize_overview_waiting(self, data: dict) -> dict:
        """规范化总览快照的主机作业和池队列。"""
        if not isinstance(data, dict):
            return data
        changed = False
        out = data
        hosts = data.get("hosts")
        if isinstance(hosts, list):
            nhosts = None
            for i, h in enumerate(hosts):
                st = h.get("status") if isinstance(h, dict) else None
                if not isinstance(st, dict):
                    continue
                nst = None
                ws = st.get("waiting")
                if isinstance(ws, list):
                    nws = _normalize_waiting_rows(ws)
                    if nws is not ws:
                        nst = {**st, "waiting": nws}
                for rk in ("running", "external"):
                    rs = st.get(rk)
                    if isinstance(rs, list):
                        nrs = self._normalize_run_rows(rs)
                        if nrs is not rs:
                            nst = {**(nst or st), rk: nrs}
                if nst is not None:
                    if nhosts is None:
                        nhosts = list(hosts)
                    nhosts[i] = {**h, "status": nst}
            if nhosts is not None:
                out = {**out, "hosts": nhosts}
                changed = True
        pool_d = data.get("pool")
        if isinstance(pool_d, dict) and isinstance(pool_d.get("pools"), list):
            npools = None
            for i, p in enumerate(pool_d["pools"]):
                q = p.get("queue") if isinstance(p, dict) else None
                items = q.get("items") if isinstance(q, dict) else None
                if isinstance(items, list):
                    nitems = _normalize_waiting_rows(items)
                    if nitems is not items:
                        if npools is None:
                            npools = list(pool_d["pools"])
                        npools[i] = {**p, "queue": {**cast(dict, q), "items": nitems}}
            if npools is not None:
                out = {**(out if changed else data), "pool": {**pool_d, "pools": npools}}
        return out

    def render_page(self, tpl: str, data: dict, title: str | None = None, asset_prefix: str | None = None, *, lang: str = "zh-CN") -> str:
        """离线页内联脚本和样式，HTTP 页引用带哈希的资源并压紧 JSON。"""
        if tpl == "overview.html":
            if asset_prefix is not None:
                return self.render_page_raw(tpl, title=title, asset_prefix=asset_prefix, lang=lang)
            if isinstance(data, dict):
                data = self._normalize_overview_waiting(data)
                data = self._attach_offline_storage(data, data.get("generated"))
        dump = json.dumps(data, ensure_ascii=False, separators=(",", ":")) if asset_prefix is not None else json.dumps(data, ensure_ascii=False)
        return self.render_page_raw(tpl, dump, title=title, asset_prefix=asset_prefix, lang=lang)

    def write_page(self, tpl: str, data: dict, f: Path, title: str | None = None) -> Path:
        """渲染页面并原子写入。"""
        write_atomic(f, self.render_page(tpl, data, title))
        return f

    def render(self, snap: dict, out_dir: Path) -> Path:
        return self.write_page("page.html", snap, out_dir / "index.html", snap["title"])
