"""推到手机（#159、#405）：读推送配置（看板 notify.d/<账号>.toml 与看门狗 notify.toml 共用格式）、推一条（Bark 或 ntfy，Bark 可加密）。

只用标准库、不 import 本包：看板服务（service.notify、notify_test）与 TX 上的看门狗（tools/tx/labmon-watch.py，#165）共用这一个文件，
TX 上不装 labmon，只把它拷过去。所以出错抛自己的 ConfError（ValueError），由调用方转成各自的说法。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import json
import re
import secrets
import subprocess
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, Literal, NotRequired, TypedDict, cast

TIMEOUT_S = 10
SEVERITIES = ("info", "warn", "urgent")
DEFAULT_SEVERITY = "warn"
PREFERENCES = {"escalate_push": False, "include_info": False, "dnd_enabled": False, "dnd_start": "23:00", "dnd_end": "08:00"}


def severity(value: str) -> str:
    if value not in SEVERITIES:
        raise ValueError("无效推送严重度")
    return value


class _PushBase(TypedDict):
    server: str
    mute: list[str]
    personal: NotRequired[bool]
    escalate_push: NotRequired[bool]
    include_info: NotRequired[bool]
    dnd_enabled: NotRequired[bool]
    dnd_start: NotRequired[str]
    dnd_end: NotRequired[str]


class _Bark(_PushBase):
    push: Literal["bark"]
    key: str
    encrypt_key: str | None


class _Ntfy(_PushBase):
    push: Literal["ntfy"]
    topic: str
    token: str | None


PushConfig = _Bark | _Ntfy


KINDS = {"bark": "Bark", "ntfy": "ntfy"}
_SERVERS = {"bark": "https://api.day.app", "ntfy": "https://ntfy.sh"}
_CIPHERS = {16: "aes-128-cbc", 24: "aes-192-cbc", 32: "aes-256-cbc"}
# 正文上限（#702）：转成 JSON 后的 UTF-8 字节数。APNs 一条负载最多 4096 字节，Bark 加密时正文连同标题
# 经 JSON、AES 填充、base64（×4/3）后再加 bark-server 的外层（约 200 字节），2400 还在上限以内；不加密的 Bark 与 ntfy（4 KB）同样够。
BODY_MAX = 2400
MORE = "…（详见看板）"
MORE_EN = "… (See dashboard)"
# 加密推送的外层正文（#702）：只有手机上 Bark 的通知扩展没解开（被系统杀掉、崩溃、超时）时才显示，不含内容；
# 不带它时 bark-server 填的是 Empty Message，看着像空推送
SEALED_EN = "New notification. Open the dashboard to view it."
SEALED = "有新通知（手机未解开加密内容），打开看板查看"
TITLE_MAX = 36
# 推送事件类别：(id, 名称, 说明, 仅管理员可见)
EVENT_CATS: tuple[tuple[str, str, str, bool], ...] = (
    ("project_alert", "项目异常与告警", "项目任务、磁盘、等待会话等给用户的告警", False),
    ("host_lease", "主机掉线与租期", "主机掉线、恢复、维护、租期与保卡提醒，个人机 worker 与资源异常及恢复", False),
    ("fleet_ops", "组内运维与平台操作", "公共机 worker 与资源异常及恢复、续租、开关机、换节点、借用、保活守护与共享盘告警", True),
    ("service", "看板服务与主备", "后台采集、维护异常、看板宿主机体检与主备服务租约切换", True),
)
# 非静音特殊推送类别（#812）：明确登记在唯一表供审计落盘与前端徽标映射，但不可经 mute 静音
EXTRA_CATS: tuple[tuple[str, str, str, bool], ...] = (
    ("test", "测试推送", "手动触发的推送连通性测试（不受类别开关静音影响）", False),
)
ALL_CATS: tuple[tuple[str, str, str, bool], ...] = EVENT_CATS + EXTRA_CATS
EVENT_CAT_IDS: frozenset[str] = frozenset(c[0] for c in EVENT_CATS)
ALL_CAT_IDS: frozenset[str] = frozenset(c[0] for c in ALL_CATS)
CAT_LABELS: dict[str, str] = {c[0]: c[1] for c in ALL_CATS}
DND_REASON = "当前处于免打扰时段"
NO_PUSH_CODE = "no_push"
NO_PUSH_REASON = "接收账号未配置个人推送通道"

_HHMM_RE = re.compile(r"^(\d{2}):(\d{2})$")
_DND_TZ = timezone(timedelta(hours=8))


def _hhmm(val: object, label: str, *, src: str = "推送配置") -> str:
    if not isinstance(val, str):
        raise ConfError(f"{src} 的 {label} 要是 HH:MM 字符串")
    s = val.strip()
    m = _HHMM_RE.fullmatch(s)
    if not m:
        raise ConfError(f"{src} 的 {label} 格式不对（应为 HH:MM）：{s!r}")
    hh, mm = int(m[1]), int(m[2])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ConfError(f"{src} 的 {label} 超出范围：{s!r}")
    return f"{hh:02d}:{mm:02d}"


def preferences(data: Mapping[str, object], src: str = "推送配置") -> dict[str, object]:
    values = {k: data.get(k, default) for k, default in PREFERENCES.items()}
    for k in ("include_info", "escalate_push", "dnd_enabled"):
        if not isinstance(values[k], bool):
            raise ConfError(f"{src} 的 {k} 要是布尔值")
    for k in ("dnd_start", "dnd_end"):
        values[k] = _hhmm(values[k], k, src=src)
    if values["dnd_start"] == values["dnd_end"]:
        raise ConfError(f"{src} 的免打扰起止时刻不能相同")
    return values


def _timestamp(now: float | None) -> float:
    return time.time() if now is None else now


def dnd_active(conf: PushConfig, now: float | None = None) -> bool:
    if not conf.get("dnd_enabled"):
        return False
    dt = datetime.fromtimestamp(_timestamp(now), _DND_TZ)
    prefs = preferences(conf)
    start, end = str(prefs["dnd_start"]), str(prefs["dnd_end"])
    current = dt.strftime("%H:%M")
    if start < end:
        return start <= current < end
    return current >= start or current < end


def muted_reason(cat: str) -> str:
    return f"已关闭「{CAT_LABELS[cat]}」推送类别"


def event_cats(*, admin: bool = False) -> list[dict[str, str]]:
    """返回可选推送类别元数据（普通用户只看与自己有关的类别，管理员额外见组内运维与服务类）。"""
    return [{"id": cid, "label": label, "desc": desc} for cid, label, desc, adm in EVENT_CATS if admin or not adm]


def all_cats_meta() -> list[dict[str, str | bool]]:
    """返回全部已登记推送类别元数据（含可静音类别与 test 特殊类别），供 tools/gen_web_meta.py 生成静态资源（#812）。"""
    return [
        {"id": cid, "label": label, "desc": desc, "admin": adm, "configurable": cid in EVENT_CAT_IDS}
        for cid, label, desc, adm in ALL_CATS
    ]


def require_cat(cat: str | None, *, allow_extra: bool = False) -> str:
    """强制校验推送类别合法性（唯一实现，#812）：禁止漏传、空串或未登记的野字符串逃逸类别开关。"""
    valid = ALL_CAT_IDS if allow_extra else EVENT_CAT_IDS
    if not isinstance(cat, str) or cat not in valid:
        allow_say = "、".join(c[0] for c in (ALL_CATS if allow_extra else EVENT_CATS))
        raise ValueError(f"推送类别无效（须为 {allow_say}）：{cat!r}")
    return cat


def parse_mute(val: object, src: str = "推送配置") -> list[str]:
    """校验并归一化静音类别列表：缺省为空（全部开启）；未知类别或非列表抛 ConfError。"""
    if val is None:
        return []
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ConfError(f"{src} 的 mute 要是字符串列表")
    bad = [x for x in val if x not in EVENT_CAT_IDS]
    if bad:
        raise ConfError(f"{src} 的 mute 包含未知类别：{', '.join(bad)}")
    picked = set(val)
    return [cid for cid, *_ in EVENT_CATS if cid in picked]


def enabled(conf: PushConfig | None, cat: str) -> bool:
    """这份推送配置是否接收 cat 类别的事件：先强制校验 cat 合法性；test 不受 mute 影响；其余按 mute 列表过滤。"""
    require_cat(cat, allow_extra=True)
    if not conf:
        return False
    if cat not in EVENT_CAT_IDS:
        return True
    return cat not in (conf.get("mute") or ())


class ConfError(ValueError):
    """notify.toml 写错、读不了。"""


def load(path: Path) -> PushConfig | None:
    """读推送配置：没有文件、没写 push 返回 None（只弹窗）；写错抛 ConfError。调用方每次发都重读，改了不用重启。
    返回 {push, server, key, encrypt_key}（bark）或 {push, server, topic, token}（ntfy）。"""
    return parse(read_config(path), str(path))


def read_config(path: Path) -> dict:
    """未选通道也可单独保存偏好。"""
    try:
        with open(path, "rb") as f:
            d = tomllib.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfError(f"{path} 读不了：{e}") from None
    # 旧配置的 [session] 不再解析，旧静音项在存量配置全部重存后可删。
    if isinstance(d.get("mute"), list):
        d["mute"] = [cat for cat in d["mute"] if cat != "session_action"]
    return d


def normalize_bark_key(raw: str, server: str, src: str = "推送配置") -> str:
    """校验并规范化 Bark 设备 key（#811，唯一实现）：
    - 若误贴完整 http(s):// 链接：仅当协议、主机与路径前缀匹配当前生效 server 时自动提取首段路径作为设备 key，
      绝不静默提取其他服务器地址（兼容管理员配置的自建 server 且不误伤）；
    - 若包含 /、?、# 或空白（如漏协议的域名链接或 key/正文），明确报错引导只填域名后的设备 key。"""
    val = raw.strip()
    if re.match(r"https?://", val, re.IGNORECASE):
        u = urllib.parse.urlsplit(val)
        srv_norm = server.strip().rstrip("/")
        su = urllib.parse.urlsplit(srv_norm)
        srv_prefix = su.path.rstrip("/")
        same_host = u.scheme.lower() == su.scheme.lower() and u.netloc.lower() == su.netloc.lower()
        same_prefix = (not srv_prefix) or u.path == srv_prefix or u.path.startswith(srv_prefix + "/")
        if not (same_host and same_prefix):
            raise ConfError(
                f"{src} 的 [bark] key 贴入了其他服务器地址（当前生效地址为 {srv_norm}）；"
                "请只填域名后的设备 key，或先由管理员配置对应自建 server"
            )
        rest = u.path[len(srv_prefix):].lstrip("/")
        seg = urllib.parse.unquote(rest.split("/", 1)[0]).strip() if rest else ""
        if not seg:
            raise ConfError(f"{src} 的 [bark] 链接中缺少设备 key，请只填写域名后的随机字符段")
        if seg.lower() == "push":
            raise ConfError(f"{src} 的 [bark] 不能填 /push 接口路径，请填写域名后的设备 key")
        if re.search(r"[\s/?#]", seg):
            raise ConfError(f"{src} 的 [bark] 链接中的设备 key 格式无效，请只填写域名后的随机字符段")
        return seg
    if re.search(r"[\s/?#]", val):
        raise ConfError(
            f"{src} 的 [bark] key 不能包含 /、?、# 或空白；请只填写 Bark 链接域名后的设备 key（如 AbCdEf123456）"
        )
    return val


def parse(d: Mapping[str, object], src: str = "推送配置") -> PushConfig | None:
    """一份推送配置（notify.toml 解析出的表，或页面上填的同形的表，#167）的校验：写法同 load；src 是报错里说的来源。"""
    kind = d.get("push")
    if kind is None or kind == "":
        return None
    if not isinstance(kind, str) or kind not in KINDS:
        raise ConfError(f"{src} 的 push 只能是 {' 或 '.join(KINDS)}")
    sec = d.get(kind) or {}
    if not isinstance(sec, dict):
        raise ConfError(f"{src} 的 [{kind}] 要是一节")
    need = "key" if kind == "bark" else "topic"
    if not isinstance(sec.get(need), str) or not sec[need].strip():
        raise ConfError(f"{src} 的 [{kind}] 缺 {need}")
    srv = sec.get("server")
    if srv is not None and (not isinstance(srv, str) or not re.fullmatch(r"https?://[^\s/?#]+(/[^\s?#]*)?", srv.strip())):
        raise ConfError(f"{src} 的 [{kind}] server 要是 http(s):// 开头的地址")
    srv_norm = str(srv or _SERVERS[kind]).strip().rstrip("/")
    need_val = normalize_bark_key(sec[need], srv_norm, src) if kind == "bark" else sec[need].strip()
    out: dict[str, object] = {"push": kind, "server": srv_norm, need: need_val}
    if kind == "bark":
        ek = sec.get("encrypt_key") or None
        if ek is not None and (not isinstance(ek, str) or len(ek.encode()) not in _CIPHERS):
            raise ConfError(f"{src} 的 [bark] encrypt_key 要 16、24 或 32 位（对应 AES-128、192、256），与 Bark App 里填的一样")
        out["encrypt_key"] = ek
    else:
        tok = sec.get("token") or None
        if tok is not None and not isinstance(tok, str):
            raise ConfError(f"{src} 的 [ntfy] token 要是字符串")
        out["token"] = tok
    out.update(preferences(d, src))
    out["mute"] = parse_mute(d.get("mute"), src)
    return cast(PushConfig, out)


def dump_preferences(conf: Mapping[str, object]) -> str:
    return "".join(f"{k} = {json.dumps(v)}\n" for k, v in preferences(conf).items())


def dump(conf: PushConfig) -> str:
    """parse 的结果写回成 notify.toml 的写法（页面上填的存成每人一份，#167）；字符串照 JSON 转义写（TOML 的基本字符串认同样的转义）。"""
    mute = parse_mute(conf.get("mute"), "推送配置")
    head = f"push = {json.dumps(conf['push'])}\n" + (f"mute = {json.dumps(mute, ensure_ascii=False)}\n" if mute else "")
    head += dump_preferences(conf)
    sec = {k: v for k, v in conf.items() if k not in PREFERENCES and k not in ("push", "personal", "mute") and v}
    body = f"{head}\n[{conf['push']}]\n" + "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in sec.items())
    return body


def identity(conf: PushConfig) -> tuple[str, str, str]:
    """推送目标的去重键，配置端点不同则各推一次。"""
    key = "key" if conf["push"] == "bark" else "topic"
    # key 随通道选择，目标标识已由 parse 验证为字符串。
    return conf["push"], conf["server"], cast(Mapping[Literal["key", "topic"], str], conf)[key]


def target_meta(conf: PushConfig) -> dict:
    """展示用目标，不返回密钥、完整主题或令牌。"""
    key = conf.get("key") or ""
    topic = conf.get("topic") or ""
    return {"kind": conf["push"], "server": conf["server"],
            "key_preview": (key[:3] if len(key) > 3 else "") + "…" + (key[-2:] if len(key) > 6 else "") if key else "",
            "topic_preview": (topic[:3] if len(topic) > 3 else "") + "…" if topic else "",
            "encrypted": bool(conf.get("encrypt_key")), "has_token": bool(conf.get("token"))}


def target(conf: PushConfig) -> str:
    """推到哪（命令行打印用，密钥打码）。"""
    m = target_meta(conf)
    if m["kind"] == "bark":
        return f"Bark {m['server']}，设备 key {m['key_preview']}" + ("，推送加密" if m["encrypted"] else "，未加密")
    return f"ntfy {m['server']}，主题 {m['topic_preview']}" + ("，带访问令牌" if m["has_token"] else "")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str, headers: HTTPMessage, newurl: str) -> None:
        return None


def personal(conf: PushConfig, trusted: Iterable[str] | None = None) -> PushConfig:
    """个人推送只能推给官方服务或宿主机管理员配置中声明的同渠道端点。"""
    kind = conf["push"]
    allowed = {_SERVERS[kind]}
    if trusted:
        allowed.update(s.strip().rstrip("/") for s in trusted if isinstance(s, str) and s.strip())
    if conf["server"] not in allowed:
        raise ConfError("个人推送只能使用该渠道的官方地址或管理员配置的地址")
    return cast(PushConfig, {**conf, "personal": True})


def _json_len(s: str) -> int:
    return len(json.dumps(s, ensure_ascii=False).encode(errors="replace")) - 2


def body(msg: object, *, lang: str = "zh-CN") -> str:
    """推出去的正文（#702，唯一实现）：去掉首尾空白，空的回空串（不发）；转成 JSON 超过 BODY_MAX 字节的截短，末尾注明 MORE。截过的再过一遍不变。"""
    s = msg.strip() if isinstance(msg, str) else ""
    if _json_len(s) <= BODY_MAX:
        return s
    more = MORE_EN if lang == "en" else MORE
    room, n, cut = BODY_MAX - _json_len(more), 0, 0
    for cut, ch in enumerate(s):
        n += _json_len(ch)
        if n > room:
            break
    return s[:cut].rstrip() + more


def split_notice(msg: str, default_title: str = "labmon", *, lang: str = "zh-CN") -> tuple[str, str]:
    """把一条通知拆成 (锁屏标题, 正文)（#808，唯一实现）：
    英文冒号后须有空格，避免误切时刻与 URL。
    前半段单行且长度在 1..TITLE_MAX、后半段非空时作为标题与正文，否则回退 (default_title, 正文)。"""
    s = body(msg, lang=lang)
    if not s:
        return default_title, ""
    if sep := re.search("：|: ", s):
        head, tail = s[:sep.start()], s[sep.end():]
        head, tail = head.strip(), tail.strip()
        if 1 <= len(head) <= TITLE_MAX and "\n" not in head and tail:
            return head, tail
    return default_title, s


def one(conf: PushConfig, msg: str, title: str = "labmon", *, lang: str = "zh-CN", severity: str = DEFAULT_SEVERITY) -> None:
    """推一条（同步，超时 TIMEOUT_S）；正文经 body 处理，空的抛 ValueError、不发。
    失败抛 OSError、ValueError 或 subprocess.SubprocessError，由调用方记下（err 给一句短的）。"""
    msg = body(msg, lang=lang)
    if not msg:
        raise ValueError("正文是空的，没推")
    if conf["push"] == "bark":
        fields = {"title": title, "body": msg, "group": "labmon"}
        if severity == "info":
            fields["level"] = "passive"
        if conf.get("encrypt_key"):           # 推送加密：参数 JSON 用 AES-CBC 加密、base64，以表单 ciphertext + iv 发到 /<设备 key>（Bark 文档）
            iv = secrets.token_hex(8)         # 16 位，每条随机，随请求带上
            ct = _aes_cbc(cast(str, conf["encrypt_key"]), iv, json.dumps(fields, ensure_ascii=False).encode())
            req = urllib.request.Request(f"{conf['server']}/{urllib.parse.quote(conf['key'], safe='')}",
                                         urllib.parse.urlencode({"ciphertext": ct, "iv": iv, "title": "labmon", "body": SEALED_EN if lang == "en" else SEALED}).encode(),
                                         {"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
        else:
            req = urllib.request.Request(f"{conf['server']}/push", json.dumps({"device_key": conf["key"], **fields}, ensure_ascii=False).encode(),
                                         {"Content-Type": "application/json; charset=utf-8"}, method="POST")
    else:
        hd = {"Content-Type": "application/json; charset=utf-8"} | ({"Authorization": f"Bearer {conf['token']}"} if conf.get("token") else {})
        req = urllib.request.Request(f"{conf['server']}/", json.dumps({"topic": conf["topic"], "title": title, "message": msg,
                                                              **({"priority": 2} if severity == "info" else {})}, ensure_ascii=False).encode(),
                                     hd, method="POST")
    open_url = urllib.request.build_opener(_NoRedirect).open if conf.get("personal") else urllib.request.urlopen
    with open_url(req, timeout=TIMEOUT_S) as r:
        reply = r.read()
    if conf["push"] == "bark":                # Bark 出错时 HTTP 也可能是 200，看回话里的 code
        try:
            code, why = (lambda j: (j.get("code"), j.get("message")))(json.loads(reply))
        except (ValueError, AttributeError):
            return
        if code not in (None, 200):
            if conf.get("personal"):
                raise ValueError("Bark 拒绝了这条推送，请核对设备密钥")
            raise ValueError(f"Bark 回 {code}：{why}")


ERRORS = (OSError, ValueError, subprocess.SubprocessError)       # one() 会抛的


def err(e: Exception) -> str:
    """推送失败的一句短话（日志、命令行用；不带密钥）。"""
    return (f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else str(getattr(e, "reason", None) or e))[:200]


def personal_error(e: Exception) -> str:
    """个人推送的错误只回状态或固定提示，避免远端回显推送密钥。"""
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    return "推送服务未接收，请核对配置"


def _aes_cbc(key: str, iv: str, data: bytes) -> str:
    """AES-CBC 加密后 base64（PKCS#7 填充）。标准库没有 AES，用系统的 openssl（macOS、Ubuntu 自带）。"""
    kb = key.encode()
    r = subprocess.run(["openssl", "enc", f"-{_CIPHERS[len(kb)]}", "-K", kb.hex(), "-iv", iv.encode().hex(), "-base64", "-A"],
                       input=data, capture_output=True, timeout=10)
    if r.returncode:
        raise ValueError(f"openssl 加密失败：{r.stderr.decode(errors='replace').strip()[:200]}")
    return r.stdout.decode().strip()
