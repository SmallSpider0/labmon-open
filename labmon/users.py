"""看板的账号、会话与令牌（#160）：谁能打开看板、能做什么。请求的鉴权只经 check（serve.Handler._allow 按路由表 serve.ROUTES 调）。

文件：状态根目录下的 users.json（权限 600）。口令只存 PBKDF2 哈希，设置码、会话与令牌只存 SHA-256，原文不落盘、不打印、不进日志：
    {"users": {名字: {"role": "admin"|"user", "pw": "pbkdf2_sha256$轮数$盐$哈希" 或 null（还没设、被重置了）,
                      "setup": {"h": 设置码的 SHA-256, "until": epoch 秒} 或 null, "fails": 连着输错几次, "lock": 锁到何时,
                      "lang": 语言偏好（缺省 auto）, "uid": 账号代次, "t": 建于, "by": 谁建的, "fleet_person": 绑着的组内人员名 或 null（暂不关联；#19 起每个账号都有这个键，people_of）}},
     "sessions": {SHA-256: {"user", "t", "seen", "until", "entry", "ua"}},
     "tokens":   {SHA-256: {"user", "name", "scopes", "t", "seen", "until"（admin 令牌默认 1 小时，内网显式 never_expire 为 null，其余 null）}}}
读改写整段互斥（_edit：进程内锁 + 旁边 users.lock 上的 flock；看板服务与命令行 labmon user 会同时改）；读按 inode、修改时刻、大小缓存（_read），
每次请求都查、改了就重读，所以吊销、撤管理员下一次请求就生效。

作用域（SCOPES）：read 只读；project 项目的写操作（立即采集、调度、登记、归档、改配置），含 read；deploy 部署核对（读与立即采集，核对通过后推进问题报告为已部署，#657），含 read；
backup 备份（#163），含 read；reports 总控的等待：读问题报告元数据（#200），按已关闭的公开单号把回执推进为已修复（#657）；admin 全部，默认 1 小时过期（内网显式签发可长期有效）。另有只给浏览器会话的 account：改自己的口令、管自己的令牌（令牌不能再造令牌）。
实际权限 = 令牌的作用域（会话取角色的全部）∩ 角色能做的（ROLE_SCOPES：管理员全部，普通用户只读与项目）。
普通用户的项目写操作另按对象核（#167）：只能动自己是主人的项目（can_write_project，owner_of），只能用主机清单里列着他的主机（may_host，config.host_users），
清单登记按全局快照的 regs 认是谁的（need_reg、need_list）；serve.Handler._own 按路由表的 own 列调这几个。看的也只有自己的（access、view、visible）。
入口（ENTRIES）：lan 内网入口，public 公网入口（管理员可按账号允许平台操作）（只绑回环，给隧道接）。
"""
from __future__ import annotations

import base64
from . import plan_view as PV
from .worker.osutil import file_lock
import hashlib
import heapq
import hmac
import json
import math
import os
import re
import secrets
import struct
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, TypeVar, cast

from . import caps as CP
from . import disk as DK
from . import i18n
from . import storage
from . import lease as LS
from . import projects as PJ
from .domain import host_access
from . import store as DB
from . import util
from .config import CLIENT_HEADER, COMMIT_RE, ConfigError, active_hosts, all_hosts, host_allows_user, host_owner, host_shared_users, host_users, is_entry, is_other_private_host, is_personal_host, is_public_standalone, member_owner, norm_host_short, pause_by, pools, remove_pool_member, resolve_person_colors, resolve_pool, sched, set_host_users, share_host, user_hosts
from .records import EVENT_CATS, RAW_DETAIL_KINDS, cat_of, log_events, report_summary, schedule_project
from .state import file_sig, snapshot, state_root, write_atomic
from .worker.pure import _rel_t1, is_abs_path, is_win_relative, norm_path
from .worker.pure import FAIR_FIELDS, CRASH_PREFIX, DOMAIN, WAIT_STATE_MAP, _fin, pool_backlog, pool_id_of, target_pause_view, clean_eta_hi, clean_eta_reasons, fair_ranks, is_hold, is_pool_id, list_path, other_load, path_key, same_list, wait_state, waiting_gpu_n  # noqa: F401 — 与 worker 共用唯一实现
from .worker.queue import qslug  # noqa: F401 — 与 worker 共用队列 slug 唯一实现

CLIENT_RECENT_S = 30 * 86400

ITER = 600_000                 # PBKDF2-SHA256 的轮数：随哈希存，以后加轮数旧口令照样认（测试里调低）
SESSION_S = 30 * 86400         # 会话 30 天，滑动续期
TOUCH_S = 3600                 # 会话、令牌的“最后用”至多每小时落盘一次（会话同时续期、重发 Cookie）
CLIENT_TOUCH_S = 300           # 令牌报来的客户端版本变了至多每 5 分钟落盘一次（#19：同一令牌被两个版本交替用时不每次写账号库）
SETUP_S = 86400                # 设置码 24 小时有效，用一次作废
ADMIN_TOKEN_S = 3600           # admin 令牌默认 1 小时过期
USER_PROJECTS = 20             # 普通用户名下最多几个项目（含已归档的，#18；need_room）
FAIL_MAX, LOCK_S = 5, 900      # 同一名字连着输错 5 次（口令、设置码一起算）锁 15 分钟
PW_MIN = 8
COOKIE = "labmon_s"
SCOPES = {"read": "只读", "project": "项目", "deploy": "部署", "backup": "备份", "reports": "问题报告", "admin": "管理员"}
SCOPE_HELP = {"read": "看页面与数据（GET）", "project": "项目的写操作：立即采集、调度的优先与暂停、搬与移除登记、项目配置、归档与恢复、提交问题报告",
              "deploy": "部署脚本：读数据、立即采集、核对通过后把已修复的问题报告推进为已部署", "backup": "备份脚本：读数据、取冷备（GET /api/admin/backup，#163）", "reports": "总控等待与分诊：读报告编号、报告人、提交时间与处置状态，写入分诊回执，按已关闭的公开单号把已采纳的报告推进为已修复", "admin": "全部，含账号与平台操作；默认 1 小时过期（内网可显式签发长期有效）"}
IMPLIES = {"read": {"read"}, "project": {"project", "read"}, "deploy": {"deploy", "read"}, "backup": {"backup", "read"}, "reports": {"reports"}, "admin": set(SCOPES)}
ACCOUNT = "account"
ROLES = {"admin": "管理员", "user": "普通用户"}
ROLE_SCOPES = {"admin": frozenset(SCOPES), "user": frozenset({"read", "project"})}
ENTRIES = {"lan": "内网入口", "public": "公网入口"}
NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,31}")
NAME_RULE = "登录名要字母开头，只用字母、数字与 _ . -，最多 32 个"
CODE_ABC = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"      # 设置码去掉易混的 0 O 1 I
FLEET_CATS = {"op", "keepalive", "borrow", "disk"}  # 普通用户看不到的记录分类（平台操作、保活、借用、共享盘：都是组内服务器的事）
AVATAR_MAX_BYTES = 128 * 1024                        # 头像文件体积上限（128 KiB，#458）
AVATAR_MAX_DIM = 512                                 # 头像宽高硬上限（1..512 像素，防像素炸弹）
AVATAR_MIME = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
_PNG_SIG = b"\x89PNG\r\n\x1a\n"


class Denied(Exception):
    """不让做：code 是 HTTP 状态码（401 没登录或凭据失效、403 没权限或改口令时原口令不对、400/404/409 输入不对或不能做、429 锁着），
    msg 是给人看的一句；extra 为可选附加字段（如 need_setup / setup_expired，绝不含凭据原文）。"""

    lang = "auto"

    def __init__(self, code: int, msg: str, extra: dict | None = None):
        super().__init__(msg)
        self.code, self.msg, self.extra = code, msg, dict(extra) if extra else {}


@dataclass
class Ident:
    """这次请求是谁：name、role、scopes（实际权限，会话另含 account）、via（session / token）、key（会话或令牌的 SHA-256）。
    cookie：会话这次续了期，要把 Cookie 原文重发给这个浏览器（只在内存里）。"""
    name: str
    role: str
    scopes: frozenset
    via: str
    key: str
    cookie: str | None = None
    lang: str = "auto"  # 鉴权时取账号偏好，HTTP 投影时使用本次协商值
    view_scope: str = "default"


def full_view(who: object) -> bool:
    """仅管理员的只读投影可扩展范围。写守卫不读取此字段。"""
    return getattr(who, "role", None) == "admin" and getattr(who, "view_scope", None) == "all"


def read_viewer(who: Ident, scope: str) -> Ident:
    """在请求内派生查看者，避免复用身份时把全景带到下一次请求。"""
    return replace(who, view_scope="all" if who.role == "admin" and scope == "all" else "default")


def path() -> Path:
    return state_root() / "users.json"


def _blank() -> dict:
    return {"users": {}, "sessions": {}, "tokens": {}}


def _parse(text: str) -> dict:
    try:
        d = json.loads(text)
    except ValueError:
        return _blank()
    return {k: d[k] if isinstance(d, dict) and isinstance(d.get(k), dict) else {} for k in _blank()}


_LOCK = threading.Lock()
_CACHE: list = [None, _blank()]          # [(inode, 修改时刻, 大小), 数据]：保持 2 元素契约，一次换整个列表项
_BLANK_USERS_DIGEST = hashlib.sha256(b"{}").hexdigest()
_DIGEST_CACHE: tuple[tuple | None, int, str] = (None, 0, _BLANK_USERS_DIGEST)


def _users_digest(d: dict) -> str:
    raw = json.dumps(d.get("users") or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _read_entry() -> tuple[dict, str]:
    """当前的账号数据与 users 语义哈希（只读，别改它）：文件没变就用缓存。"""
    global _DIGEST_CACHE
    p = path()
    try:
        sig = file_sig(p)
        c = _CACHE
        if c[0] != sig:
            data = _parse(p.read_text(encoding="utf-8"))
            dig = _users_digest(data)
            c[:] = [sig, data]
            _DIGEST_CACHE = (sig, id(data), dig)
            return data, dig
        data = c[1]
        dc = _DIGEST_CACHE
        if dc[0] == sig and dc[1] == id(data):
            return data, dc[2]
        dig = _users_digest(data)
        _DIGEST_CACHE = (sig, id(data), dig)
        return data, dig
    except OSError:
        return _blank(), _BLANK_USERS_DIGEST


def _read() -> dict:
    """当前的账号数据（只读，别改它）：文件没变就用缓存。没有或写坏了是空的：没有账号，谁也进不来（只能在本机 labmon user add 重建）。"""
    return _read_entry()[0]


def perm_sig(who: Ident | None = None, t: float | None = None) -> tuple:
    """影响角色、人员映射、项目归属权限与当前查看者凭据有效性的语义签名（唯一实现，#1589）：
    忽略 users.json 中其他或本人账号的 seen / client_seen / client_commit 续期及会话滑动 until 延长，
    消除并发在线续期击穿缓存与触发 _ver_cache_load 误报 503；真实权限或凭据变更仍即时失效。"""
    d, sem = _read_entry()
    if who is None:
        return (sem, None)
    now = util.now() if t is None else t
    tbl = "sessions" if who.via == "session" else "tokens"
    rec = (d.get(tbl) or {}).get(who.key)
    if not isinstance(rec, dict):
        cred: tuple | None = None
    else:
        until = rec.get("until")
        expired = bool(until and until < now)
        cred = (
            who.via,
            who.key,
            rec.get("user"),
            tuple(sorted(rec.get("scopes") or ())) if who.via == "token" else None,
            until if who.via == "token" else ("expired" if expired else "active"),
        )
    return (sem, cred)


@contextmanager
def _edit(*, write=True):
    """users.json 读 → 改 → 写的整段互斥（同 projects._locked）：给出现读的数据，改完原子写回（600）；里面抛错就不写。"""
    with _LOCK:
        p = path()
        with file_lock(p.with_suffix(".lock")):
            try:
                d = _parse(p.read_text(encoding="utf-8"))
            except OSError:
                d = _blank()
            yield d
            if write:
                write_atomic(p, json.dumps(d, ensure_ascii=False, indent=1), mode=0o600)


def _h(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


_KDF = threading.Lock()                 # PBKDF2 一次约 0.3 秒，进程内一次只算一个：挡住并发登录把 CPU 吃满


def hash_pw(pw: str, it: int | None = None) -> str:
    """口令的存法：pbkdf2_sha256$轮数$盐$哈希（盐 16 字节随机，Base64）。"""
    it, salt = it or ITER, secrets.token_bytes(16)
    with _KDF:
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, it)
    return f"pbkdf2_sha256${it}${_b64(salt)}${_b64(dk)}"


def _pw_ok(stored: str | None, pw: str) -> bool:
    """口令对不对：按存着的轮数与盐重算，常数时间比较。没设口令的也算一遍（不让人从耗时看出来）。"""
    try:
        algo, it, salt, want = (stored or "").split("$")
        it, salt, want = int(it), base64.b64decode(salt), base64.b64decode(want)
        assert algo == "pbkdf2_sha256" and it > 0
    except (ValueError, AssertionError):
        it, salt, want = ITER, b"labmon-no-such-pw", b""
    with _KDF:
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, it)
    return hmac.compare_digest(dk, want)


def _canon(code: str) -> str:
    """设置码不分大小写、不管空格与连字符。"""
    return re.sub(r"[^0-9A-Z]", "", (code or "").upper())


_DUMMY_SETUP_H = hashlib.sha256(b"000000000000").hexdigest()


def _setup_code_ok(u: dict | None, code: str) -> bool:
    """设置码校验的唯一实现（setup 与 login 误填设置码兜底共用）：恒定执行规范化、SHA-256 与常数时间比对。"""
    setup_rec = (u or {}).get("setup")
    want = setup_rec.get("h") if isinstance(setup_rec, dict) else None
    got = _h(_canon(code))
    matched = hmac.compare_digest(got, want or _DUMMY_SETUP_H)
    return bool(want) and matched


def _new_code(t: float) -> tuple[str, dict]:
    c = "".join(secrets.choice(CODE_ABC) for _ in range(12))
    return f"{c[:4]}-{c[4:8]}-{c[8:]}", {"h": _h(c), "until": round(t + SETUP_S)}


def _check_pw(pw: str) -> None:
    if len(pw or "") < PW_MIN:
        raise Denied(400, f"口令至少 {PW_MIN} 个字符")


def _key(users: dict, name: str) -> str | None:
    """按名字找账号（不分大小写）；没有返回 None。"""
    name = (name or "").strip()
    if name in users:
        return name
    low = [k for k in users if k.lower() == name.lower()]
    return low[0] if len(low) == 1 else None


def resolve_accounts(names: Iterable[str], *, users_map: dict | None = None, allow_all: bool = False,
                     owner: str | None = None) -> tuple[list[str], list[str]]:
    """同一份账号库内解析授权名单，返回规范账号和缺失项。机主排首位，公共资源的全员授权覆盖显式名单。"""
    accounts = _read()["users"] if users_map is None else users_map
    valid, missing = [], []
    seen: set[str] = set()
    for raw in [owner or "", *names]:
        name = raw.strip()
        if allow_all and not owner and name == "*":
            return ["*"], []
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        key = _key(accounts, name)
        if key:
            valid.append(key)
        else:
            missing.append(name)
    return valid, missing


def effective_members(members: Iterable[str], users_map: dict) -> list[str]:
    """有效授权名单（小写）。全员展开为普通账号，逐个授权时保留显式管理员。"""
    valid, _ = resolve_accounts(members, users_map=users_map, allow_all=True)
    if "*" in valid:
        return [k.lower() for k, u in users_map.items() if u.get("role") != "admin"]
    return [k.lower() for k in valid]


def _admins(d: dict) -> list[str]:
    return [k for k, u in d["users"].items() if u.get("role") == "admin"]


def admins() -> list[str]:
    """各管理员的名字（service.notify：给管理员的提醒另推到他们自己填的推送，#167）。"""
    return _admins(_read())


def account(name: str | None) -> dict | None:
    """有没有这个账号（不分大小写）：{name 账号库里的写法, role}；没有返回 None（换主人、开主机、推给项目主人前查）。"""
    users = _read()["users"]
    k = _key(users, name) if name else None
    return {"name": k, "role": users[k].get("role")} if k else None


def notify_langs(names: Iterable[str]) -> dict[str, str]:
    """自动模式沿用最近一次浏览器上报，尚未上报时用中文。"""
    users = _read()["users"]
    result = {}
    for name in names:
        key = _key(users, name)
        u = users[key] if key else {}
        pref = i18n.normalize_pref(u.get("lang"))
        if pref == "auto":
            pref = u.get("detected_lang")
        result[name] = "en" if pref == "en" else "zh-CN"
    return result


def current_uid(name: str | None) -> str | None:
    """只认已有的账号代次，不触发旧账号补写。"""
    return (_read()["users"].get(name) or {}).get("uid") if name else None


def account_uid(name: str) -> str:
    """确认成员目录或联合登记身份时为旧账号补代次。调用方持有 HOSTS_LOCK，直到绑定写回。"""
    users = _read()["users"]
    key = _key(users, name)
    if not key:
        raise ValueError("请指定已有账号")
    if uid := users[key].get("uid"):
        return uid
    with _edit() as data:
        data["users"][key]["uid"] = uid = secrets.token_hex(16)
        return uid


# 常见 Gmail 域名拼写错误集合（仅拦截新写入/修改保存，不阻断合法 gmail.com 或学校/企业 Workspace 域名）
GMAIL_TYPO_DOMAINS = frozenset({
    "gamil.com", "gmial.com", "gmal.com", "gmai.com", "gmali.com",
    "gmail.con", "gmail.co", "gmail.cm", "gmail.om", "gmail.cmo", "gmail.ocm",
    "gnail.com", "gmaill.com", "gamil.con", "gmial.con", "gimail.com",
    "gemail.com", "gmsil.com", "gmaul.com", "gamil.co",
})


def normalize_google_email(value: object, *, check_typo: bool = True) -> str | None:
    """检查单个收件地址格式，不猜测 Google 账号归属；check_typo=True 时拦截常见 Gmail 拼错域名。"""
    if value is None or value == "":
        return None
    if isinstance(value, str) and not re.search(r"[\x00-\x1f\x7f]", value):
        addr = value.strip()
        local, _, domain = addr.partition("@")
        atom = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
        label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
        if (len(addr) <= 254 and len(local) <= 64 and re.fullmatch(atom + r"(?:\." + atom + ")*", local)
                and re.fullmatch(label + r"(?:\." + label + ")+", domain) and not domain.split(".")[-1].isdigit()):
            norm_domain = domain.lower()
            if check_typo and norm_domain in GMAIL_TYPO_DOMAINS:
                raise Denied(400, f"邮箱域名「{norm_domain}」疑似拼写错误，请确认是否为 gmail.com")
            return local + "@" + norm_domain
    raise Denied(400, "请填写有效的 Google 邮箱")


def get_google_email(name: str) -> dict:
    with DB.colab_read_conn() as conn:
        row = (conn.execute("SELECT google_email,revision FROM account_google WHERE user=?", (name,)).fetchone()
               if conn is not None and DB._has_table(conn, "account_google") else None)
    return dict(ok=True, google_email=row[0] if row else None, revision=row[1] if row else 0)


def _clean_drive_auth_at(raw: object) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if math.isfinite(val) and val > 0:
            return round(val, 3)
    return None


def get_drive_auth_at(name: str) -> float | None:
    """只读读取账号级脱敏 Google Drive 首次授权完成时间戳（与 google_email 同源，绝不存任何凭据）。"""
    with DB.colab_read_conn() as conn:
        if conn is None or not DB._has_table(conn, "account_google") or not DB.has_account_drive_auth(conn):
            return None
        row = conn.execute("SELECT drive_auth_at FROM account_google WHERE user=?", (name,)).fetchone()
    return _clean_drive_auth_at(row[0]) if row else None


def set_drive_auth(who, authorized: bool) -> dict:
    """写入或清空本人账号级脱敏 Google Drive 首次授权完成时间戳（受主节点租约保护，绝不接受凭据字段）。"""
    from . import util
    if not isinstance(authorized, bool):
        raise Denied(400, "authorized 须为布尔值")
    LS.need("更新 Google Drive 授权状态")
    with _edit(write=False) as d:
        name = _key(d["users"], who if isinstance(who, str) else who.name)
        if not name:
            raise Denied(403, "账号已失效")
        now = round(float(util.now()), 3)
        ts = now if authorized else None
        with DB.colab_write_tx("更新本人 Google Drive 授权状态") as conn:
            conn.execute(
                """INSERT INTO account_google(user, google_email, revision, updated_at, drive_auth_at)
                   VALUES (?, NULL, 0, ?, ?)
                   ON CONFLICT(user) DO UPDATE SET
                   drive_auth_at=excluded.drive_auth_at, updated_at=excluded.updated_at""",
                (name, now, ts),
            )
    return {"ok": True, "drive_auth_at": ts}


def _save_google_email(conn, name, email, now):
    from .colab_pool.sharing import set_share_target_in_tx
    row = conn.execute("SELECT google_email, revision FROM account_google WHERE user=?", (name,)).fetchone()
    old, revision = row or (None, 0)
    if email == old:
        return dict(ok=True, google_email=email, revision=revision, affected_pools=0)
    conn.execute("""INSERT INTO account_google(user, google_email, revision, updated_at) VALUES (?,?,?,?) ON CONFLICT(user) DO UPDATE SET
                    google_email=excluded.google_email, revision=excluded.revision, updated_at=excluded.updated_at""",
                 (name, email, revision+1, now))
    pools = conn.execute("SELECT pool_id FROM colab_pool_members WHERE LOWER(user)=? AND role='member'", (name.lower(),)).fetchall()
    for pid, in pools:
        set_share_target_in_tx(conn, pid, name, email, now)
    DB.colab_bump_gen(conn, kind="balance")
    return dict(ok=True, google_email=email, revision=revision+1, affected_pools=len(pools))


def set_google_email(who, value):
    from . import util
    email = normalize_google_email(value)
    with _edit(write=False) as d:
        name = _key(d["users"], who if isinstance(who, str) else who.name)
        if not name:
            raise Denied(403, "账号已失效")
        with DB.colab_write_tx("修改本人 Google 邮箱") as conn:
            return _save_google_email(conn, name, email, util.now())


def _prune(d: dict, t: float) -> None:
    """改文件时顺手去掉过期的会话与令牌、账号已不在的。"""
    for kind in ("sessions", "tokens"):
        d[kind] = {k: r for k, r in d[kind].items() if r.get("user") in d["users"] and not (r.get("until") and r["until"] < t)}


def _log(msg: str) -> None:
    log_events([{"kind": "account", "msg": msg}])


# ---------- 登录、设置码、改口令：连着输错 FAIL_MAX 次锁 LOCK_S ----------
_GHOST: dict[str, list] = {}            # 不存在的名字：在内存里同样计数（[连着错几次, 锁到何时]），回话与真账号一样，不让人试出哪些名字存在


def _locked(name: str, u: dict | None, t: float) -> None:
    until = (u.get("lock") or 0) if u else (_GHOST.get(name.lower()) or [0, 0])[1]
    if until > t:
        raise Denied(429, f"连着输错 {FAIL_MAX} 次，已锁定，约 {math.ceil((until - t) / 60)} 分钟后再试")


def _attempt(name: str, t: float, verify, apply, fail_msg: str, prep=None, slow: bool = True, fail_code: int = 401, on_fail=None):
    """一次要验口令或设置码的尝试：先看锁没锁，再验（verify(账号) 返回对不对，在文件锁外算），
    对了在同一次读改写里清零计数、apply(数据, 名字, prep 的结果)；错了记一次、满 FAIL_MAX 锁 LOCK_S，抛 Denied(fail_code, fail_msg)。
    写之前按文件里最新的账号再查一次锁：并发的几次都在第一次失败落盘前过了开头那次检查、排在 PBKDF2 上，
    别的已经把账号锁上时，对的也不收、不清锁，错的不再记次数。
    验与写之间口令或设置码被别处改了的，按错算（验的是旧的）。slow：验的是口令，不存在的名字照样算一次 PBKDF2，耗时上看不出名字在不在。
    fail_code：登录、设置码错了是 401；已登录的人改口令时原口令错了是 403（会话还有效，页面不该当作掉了登录跳登录页）。
    on_fail：可选锁内失败兜底回调 on_fail(cur, snap_u)，仅在 verify 失败、锁内复核 cur 存在且未锁定时调用；抛 Denied 时直接退出，不落盘、不累加 fails。"""
    d = _read()
    k = _key(d["users"], name)
    u = d["users"].get(k) if k else None
    _locked(name, u, t)
    ok = bool(u) and verify(u)
    if not u:
        if slow:
            _pw_ok(None, "-")
        if len(_GHOST) > 5000:
            _GHOST.clear()
        g = _GHOST.setdefault(name.lower(), [0, 0])
        g[0] += 1
        if g[0] >= FAIL_MAX:
            _GHOST[name.lower()] = [0, t + LOCK_S]
        raise Denied(fail_code, fail_msg)
    extra = prep() if ok and prep else None
    with _edit() as d:
        cur = d["users"].get(k)
        if cur is None:
            raise Denied(fail_code, fail_msg)
        _locked(name, cur, t)
        if ok and all(cur.get(f) == u.get(f) for f in ("pw", "setup")):
            cur.pop("fails", None)
            cur.pop("lock", None)
            _prune(d, t)
            return apply(d, k, extra)
        if not ok and on_fail is not None:
            on_fail(cur, u)
        cur["fails"] = (cur.get("fails") or 0) + 1
        lock = cur["fails"] >= FAIL_MAX
        if lock:
            cur["fails"], cur["lock"] = 0, round(t + LOCK_S)
    if lock:
        _log(f"账号 {k} 连着输错 {FAIL_MAX} 次，锁 {LOCK_S // 60} 分钟")
    raise Denied(fail_code, fail_msg)


def _session(d: dict, name: str, entry: str, ua: str, t: float) -> str:
    raw = secrets.token_urlsafe(32)
    d["sessions"][_h(raw)] = {"user": name, "t": round(t), "seen": round(t), "until": round(t + SESSION_S), "entry": entry, "ua": (ua or "")[:160]}
    return raw


def login(name: str, pw: str, entry: str, ua: str = "", t: float | None = None) -> tuple[str, str]:
    """用口令登录：返回 (会话原文（放进 Cookie）, 账号名)。
    跑完锁定检查与完整 PBKDF2 校验失败后，在锁内复核最新快照未锁定且 setup 未变更，
    仅当「真实登录名 + 60-bit 真实设置码」同时常数时间匹配时返回 409 need_setup（未过期）或 400 setup_expired（已过期），
    不累加失败次数、不消耗设置码、不回传原文。"""
    t = time.time() if t is None else t
    raw_pw = pw or ""

    def on_fail(cur: dict, snap_u: dict) -> None:
        if cur.get("setup") != snap_u.get("setup"):
            return
        if not _setup_code_ok(cur, raw_pw):
            return
        if (cur.get("setup") or {}).get("until", 0) < t:
            raise Denied(400, "你输入的是已过期的设置码（24 小时有效），请管理员在「人员与账号」里重新生成", {"setup_expired": True})
        raise Denied(409, "你输入的是设置码，不是登录口令；请先用它设置个人口令", {"need_setup": True})

    return _attempt(name, t, lambda u: _pw_ok(u.get("pw"), raw_pw),
                    lambda d, k, _: (_session(d, k, entry, ua, t), k), "登录名或口令不对", on_fail=on_fail)


def setup(name: str, code: str, pw: str, entry: str, ua: str = "", t: float | None = None) -> tuple[str, str]:
    """用设置码设口令（新加的账号、被重置的）并登录：返回 (会话原文, 账号名)。设置码用一次就作废。"""
    t = time.time() if t is None else t
    _check_pw(pw)

    def apply(d, k, new):
        u = d["users"][k]
        if (u.get("setup") or {}).get("until", 0) < t:
            raise Denied(400, "设置码已过期（24 小时有效），请管理员在「人员与账号」里重新生成", {"setup_expired": True})
        u.update(pw=new, setup=None)
        _log(f"账号 {k} 用设置码设了口令")
        return _session(d, k, entry, ua, t), k
    return _attempt(name, t, lambda u: _setup_code_ok(u, code),
                    apply, "登录名或设置码不对", prep=lambda: hash_pw(pw), slow=False)


def change_pw(who: Ident, old: str, new: str, t: float | None = None) -> str:
    """改自己的口令（要原口令）：别的浏览器都要重新登录，这个浏览器的会话留着；令牌不动。"""
    t = time.time() if t is None else t
    _check_pw(new)

    def apply(d, k, h):
        d["users"][k]["pw"] = h
        n = len(d["sessions"])
        d["sessions"] = {s: r for s, r in d["sessions"].items() if r["user"] != k or s == who.key}
        return "口令改好了" + (f"；别的 {n - len(d['sessions'])} 个浏览器要重新登录" if n > len(d["sessions"]) else "")
    msg = _attempt(who.name, t, lambda u: _pw_ok(u.get("pw"), old or ""), apply, "原口令不对", prep=lambda: hash_pw(new), fail_code=403)
    _log(f"账号 {who.name} 改了口令")
    return msg


def logout(headers, t: float | None = None) -> None:
    """退出：删掉这个浏览器的会话（没有、已过期的也算退出了）。"""
    raw = cookie_of(headers)
    if raw and _h(raw) in _read()["sessions"]:
        with _edit() as d:
            d["sessions"].pop(_h(raw), None)


# ---------- 自定义头像（#458）：纯标准库纵深校验 + 哈希路径隔离存储 ----------
def avatar_dir() -> Path:
    return state_root() / "avatars"


def avatar_path(name: str, ext: str) -> Path:
    """头像磁盘路径：用账号名小写 SHA-256 拼文件名，绝不用原始用户名拼路径（防路径遍历）。"""
    if ext not in AVATAR_MIME:
        raise Denied(400, "不支持的头像格式")
    return avatar_dir() / f"{_h(name.lower())}.{ext}"


def _remove_avatar_files(name: str) -> None:
    for ext in AVATAR_MIME:
        try:
            avatar_path(name, ext).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _parse_png(raw: bytes) -> tuple[int, int]:
    if len(raw) < 33 or raw[:8] != _PNG_SIG:
        raise Denied(400, "头像不是有效的 PNG 图片")
    ihdr_len = struct.unpack(">I", raw[8:12])[0]
    if ihdr_len != 13 or raw[12:16] != b"IHDR":
        raise Denied(400, "PNG 头部（IHDR）无效或已损坏")
    w, h = struct.unpack(">II", raw[16:24])
    pos, n, seen_iend = 8, len(raw), False
    while pos < n:
        if pos + 12 > n:
            raise Denied(400, "PNG 图片数据已截断或损坏")
        clen = struct.unpack(">I", raw[pos:pos + 4])[0]
        ctype = raw[pos + 4:pos + 8]
        if ctype in (b"acTL", b"fcTL", b"fdAT"):
            raise Denied(400, "不支持动态 PNG（APNG）头像，请上传静态图片")
        end = pos + 12 + clen
        if end > n:
            raise Denied(400, "PNG 数据块越界或已截断")
        pos = end
        if ctype == b"IEND":
            if clen != 0 or pos != n:
                raise Denied(400, "PNG 结尾无效")
            seen_iend = True
            break
    if not seen_iend:
        raise Denied(400, "PNG 缺少 IEND 结束块")
    return w, h


def _parse_jpeg(raw: bytes) -> tuple[int, int]:
    n = len(raw)
    if n < 4 or raw[:2] != b"\xff\xd8":
        raise Denied(400, "头像不是有效的 JPEG 图片")
    pos, dims = 2, None
    while pos < n:
        if raw[pos] != 0xff:
            raise Denied(400, "JPEG 结构无效")
        while pos < n and raw[pos] == 0xff:
            pos += 1
        if pos >= n:
            raise Denied(400, "JPEG 数据已截断")
        marker = raw[pos]
        pos += 1
        if marker == 0xd9:
            break
        if marker == 0xda:
            break
        if marker == 0x01 or 0xd0 <= marker <= 0xd7:
            continue
        if pos + 2 > n:
            raise Denied(400, "JPEG 分段已截断")
        seg_len = struct.unpack(">H", raw[pos:pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            raise Denied(400, "JPEG 分段长度越界")
        if marker in (0xc0, 0xc1, 0xc2):
            if seg_len < 7:
                raise Denied(400, "JPEG 帧头（SOF）无效")
            h, w = struct.unpack(">HH", raw[pos + 3:pos + 7])
            dims = (w, h)
        pos += seg_len
    if dims is None:
        raise Denied(400, "JPEG 缺少有效的帧头（SOF0/SOF1/SOF2）")
    if not raw.rstrip(b"\x00").endswith(b"\xff\xd9"):
        raise Denied(400, "JPEG 数据不完整（缺少 EOI）")
    return dims


def _parse_webp(raw: bytes) -> tuple[int, int]:
    n = len(raw)
    if n < 20 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
        raise Denied(400, "头像不是有效的 WebP 图片")
    riff_size = struct.unpack("<I", raw[4:8])[0]
    if riff_size < 12 or 8 + riff_size != n:
        raise Denied(400, "WebP 文件长度与头部不符")
    fourcc = raw[12:16]
    csize = struct.unpack("<I", raw[16:20])[0]
    if 20 + csize > n:
        raise Denied(400, "WebP 数据块越界或已截断")
    payload = raw[20:20 + csize]
    if fourcc == b"VP8 ":
        if csize < 10 or (payload[0] & 1) != 0 or payload[3:6] != b"\x9d\x01\x2a":
            raise Denied(400, "WebP（VP8）帧头无效")
        w = struct.unpack("<H", payload[6:8])[0] & 0x3fff
        h = struct.unpack("<H", payload[8:10])[0] & 0x3fff
    elif fourcc == b"VP8L":
        if csize < 5 or payload[0] != 0x2f:
            raise Denied(400, "WebP（VP8L）帧头无效")
        bits = struct.unpack("<I", payload[1:5])[0]
        w = (bits & 0x3fff) + 1
        h = ((bits >> 14) & 0x3fff) + 1
    elif fourcc == b"VP8X":
        if csize < 10:
            raise Denied(400, "WebP（VP8X）头部无效")
        if payload[0] & 0x02:
            raise Denied(400, "不支持动态 WebP 头像，请上传静态图片")
        w = int.from_bytes(payload[4:7], "little") + 1
        h = int.from_bytes(payload[7:10], "little") + 1
        pos = 20 + csize + (csize & 1)
        while pos < n:
            if pos + 8 > n:
                raise Denied(400, "WebP 扩展块已截断")
            sub_cc = raw[pos:pos + 4]
            if sub_cc in (b"ANIM", b"ANMF"):
                raise Denied(400, "不支持动态 WebP 头像，请上传静态图片")
            sub_sz = struct.unpack("<I", raw[pos + 4:pos + 8])[0]
            end = pos + 8 + sub_sz
            if end > n:
                raise Denied(400, "WebP 扩展块长度越界")
            pos = end + (sub_sz & 1)
    else:
        raise Denied(400, "不支持的 WebP 子格式")
    return w, h


def parse_avatar(raw: bytes) -> tuple[str, int, int]:
    """自定义头像的唯一纵深安全校验（纯标准库，不信任客户端扩展名与 MIME，#458）：
    限制体积 <= 128 KiB，按魔数与内部帧头仅放行静态 PNG / JPEG / WebP，强制 1 <= width, height <= 512。"""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise Denied(400, "头像图片不能为空")
    raw = bytes(raw)
    if len(raw) > AVATAR_MAX_BYTES:
        raise Denied(413, f"头像图片不能超过 {AVATAR_MAX_BYTES // 1024} KiB")
    if raw.startswith(_PNG_SIG):
        ext, (w, h) = "png", _parse_png(raw)
    elif raw.startswith(b"\xff\xd8"):
        ext, (w, h) = "jpg", _parse_jpeg(raw)
    elif len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        ext, (w, h) = "webp", _parse_webp(raw)
    else:
        raise Denied(400, "仅支持 PNG、JPEG 或 WebP 格式的静态图片")
    if not (1 <= w <= AVATAR_MAX_DIM and 1 <= h <= AVATAR_MAX_DIM):
        raise Denied(400, f"头像尺寸须在 1×1 到 {AVATAR_MAX_DIM}×{AVATAR_MAX_DIM} 像素之间（当前 {w}×{h}）")
    return ext, w, h


def set_avatar(name: str, raw: bytes) -> dict:
    """上传或更新本人自定义头像（#458）：受 lease.need 保护，经 parse_avatar 校验后原子落盘并记录 avatar_v / avatar_ext。"""
    LS.need("更新头像")
    ext, w, h = parse_avatar(raw)
    raw = bytes(raw)
    ver = hashlib.sha256(raw).hexdigest()[:12]
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, f"没有账号 {name}")
        u = d["users"][k]
        old_ext = u.get("avatar_ext")
        write_atomic(avatar_path(k, ext), raw, mode=0o600)
        if old_ext in AVATAR_MIME and old_ext != ext:
            try:
                avatar_path(k, old_ext).unlink()
            except OSError:
                pass
        u["avatar_v"] = ver
        u["avatar_ext"] = ext
    _log(f"账号 {k} 更新了头像（{ext.upper()} {w}×{h}）")
    return {"avatar_v": ver, "ext": ext, "width": w, "height": h, "msg": "头像已更新"}


def clear_avatar(name: str) -> dict:
    """清除本人自定义头像并恢复默认文字缩写（#458）：受 lease.need 保护，同步清理磁盘文件。"""
    LS.need("清除头像")
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, f"没有账号 {name}")
        u = d["users"][k]
        u.pop("avatar_v", None)
        u.pop("avatar_ext", None)
        _remove_avatar_files(k)
    _log(f"账号 {k} 恢复了默认头像")
    return {"avatar_v": None, "msg": "已恢复默认头像"}


def avatar_meta(name: str) -> tuple[str, str, str, Path] | None:
    """只读查内存 users._read() 返回账号头像元数据 (canonical_name, mime, ver, path)，零磁盘文件读取（#518）；
    不存在或未设头像返回 None，供 /api/avatar/<name> 优先判 304 与 read_avatar 共用。"""
    users = _read()["users"]
    k = _key(users, name)
    if not k:
        return None
    u = users.get(k) or {}
    ver, ext = u.get("avatar_v"), u.get("avatar_ext")
    if not ver or ext not in AVATAR_MIME:
        return None
    return k, AVATAR_MIME[ext], str(ver), avatar_path(k, ext)


def read_avatar(name: str, viewer: Ident | None = None) -> tuple[bytes, str, str] | None:
    """按账号名读取头像字节与真实 MIME（前端人员头像经 avatars.people 映射为明确账号名，消除账号/人员同名歧义，#458、#487）；
    所有已登录用户共享读取已设头像（按账号名大小写不敏感解析），不存在或未设头像返回 None（路由层回 404）。"""
    _ = viewer
    meta = avatar_meta(name)
    if meta is None:
        return None
    _, mime, ver, fpath = meta
    try:
        data = fpath.read_bytes()
    except OSError:
        return None
    return data, mime, ver


def avatars_map(who: Ident | None = None) -> dict:
    """下发给前端的头像版本映射 {"users": {账号名: avatar_v}, "people": {人员名: [账号名, avatar_v]}}（无头像时返回空字典）：
    显式区分账号名与组内人员名，彻底消除跨命名空间碰撞；
    对所有已登录用户（普通用户与管理员一致）统一返回全站已设头像用户的映射（#487）。"""
    _ = who
    users = _read()["users"]
    links = people_of(users)
    u_map: dict[str, str] = {}
    p_map: dict[str, list[str]] = {}
    for k, u in users.items():
        ver = u.get("avatar_v")
        if not ver or u.get("avatar_ext") not in AVATAR_MIME:
            continue
        v = str(ver)
        u_map[k] = v
        person, err = links.get(k, (None, None))
        if person and not err:
            p_map[person] = [k, v]
    if not u_map and not p_map:
        return {}
    return {"users": u_map, "people": p_map}


def share_candidates() -> dict:
    """只读返回所有已登记账号的精简脱敏列表（GET /api/hosts/external/candidates，唯一实现，#481）：
    仅包含 {"name", "person", "avatar_v"} 并按账号名排序，供普通用户与管理员的统一可视化选人 UI 使用；
    绝不暴露 role、public_ops、pw、setup、lock、sessions、tokens 等任何管理或敏感字段。"""
    users = _read()["users"]
    links = people_of(users)
    items: list[dict] = []
    for k, u in sorted(users.items(), key=lambda x: x[0].lower()):
        person, err = links.get(k, (None, None))
        ver = u.get("avatar_v")
        av = str(ver) if (ver and u.get("avatar_ext") in AVATAR_MIME) else None
        items.append({
            "name": k,
            "person": person if (person and not err) else None,
            "avatar_v": av,
        })
    return {"candidates": items}


# ---------- 每次请求：是谁、能不能做 ----------
def cookie_of(headers) -> str | None:
    c = SimpleCookie()
    try:
        c.load(headers.get("Cookie") or "")
    except CookieError:
        return None
    m = c.get(COOKIE)
    return m.value if m and m.value else None


def _resolve_ident(d: dict, via: str, key: str, t: float | None = None) -> tuple[Ident, float]:
    """按账号库快照与凭据哈希解析 Ident（ident 与 recheck 共用的唯一实现，#968）。"""
    now = time.time() if t is None else t
    rec = d["sessions" if via == "session" else "tokens"].get(key)
    u = d["users"].get(rec.get("user")) if rec else None
    if not u or (rec.get("until") and rec["until"] < now):
        raise Denied(401, "登录已过期或已退出，请重新登录" if via == "session" else "令牌无效、已过期或已吊销")
    role = u.get("role") if u.get("role") in ROLES else "user"
    if via == "session":
        scopes = ROLE_SCOPES[role] | {ACCOUNT}
    else:
        scopes = frozenset(set().union(*(IMPLIES.get(s, set()) for s in rec.get("scopes") or [])) & ROLE_SCOPES[role])
    return Ident(rec["user"], role, frozenset(scopes), via, key, lang=i18n.normalize_pref(u.get("lang"))), now


def _require_scope(who: Ident, need, admin: bool = False) -> Ident:
    """按路由要求的 admin/need 校验 Ident（check 与 recheck 共用的唯一实现，#968）。"""
    if admin and who.role != "admin":
        raise Denied(403, "只有管理员能做")
    needs = (need,) if isinstance(need, str) else need or ()
    if needs and not who.scopes & set(needs):
        names = "或".join(f"「{SCOPES.get(n, '账号')}」" for n in needs)
        raise Denied(403, f"这个令牌没有{names}权限" if who.via == "token" else
                     "要在浏览器里登录后做" if needs == (ACCOUNT,) else f"这个账号没有{names}权限")
    return who


def ident(headers, t: float | None = None) -> Ident:
    """这次请求是谁：Authorization: Bearer <令牌>，或 Cookie 里的会话。没带、无效、过期、吊销都抛 Denied(401)。
    会话用满 TOUCH_S 续期一次（Ident.cookie 要重发），令牌记最后用。"""
    auth = (headers.get("Authorization") or "").strip()
    if auth:
        kind, _, raw = auth.partition(" ")
        if kind.lower() != "bearer" or not raw.strip():
            raise Denied(401, "Authorization 头要写成 Bearer <令牌>")
        via, raw = "token", raw.strip()
    else:
        via, raw = "session", cookie_of(headers)
        if not raw:
            raise Denied(401, "要先登录")
    d, k = _read(), _h(raw)
    who, now = _resolve_ident(d, via, k, t)
    rec = d["sessions" if via == "session" else "tokens"][k]
    version = headers.get(CLIENT_HEADER, "") if via == "token" else ""
    version = version if COMMIT_RE.fullmatch(version) else None
    touch = now - (rec.get("seen") or 0) >= TOUCH_S
    if touch or _observe(rec, version, now):
        with _edit() as d:
            r = d["sessions" if via == "session" else "tokens"].get(k)
            if r:
                if now - (r.get("seen") or 0) >= TOUCH_S:
                    r["seen"] = round(now)
                    if via == "session":
                        r["until"] = round(now + SESSION_S)
                        who.cookie = raw
                if _observe(r, version, now):
                    r.update(client_commit=version, client_seen=round(now))
    return who


def _observe(r: dict, version: str | None, t: float) -> bool:
    """令牌报来的客户端版本要不要记（账号详情的“最近报告的版本”）：同一版本每 TOUCH_S 记一次，换了版本隔 CLIENT_TOUCH_S 就记；
    读请求不必每次写账号库（#19：同一令牌被没更新的 labmon wait 与新装的命令行交替用时，不每个请求都写）。"""
    seen = r.get("client_seen") or 0
    return bool(version) and t >= seen and t - seen >= (TOUCH_S if version == r.get("client_commit") else CLIENT_TOUCH_S)


def check(headers, need, admin: bool = False, t: float | None = None) -> Ident:
    """看板的唯一鉴权入口（serve.Handler._allow 按路由表调）：need 是要的作用域（字符串，或几个里有一个就行的元组；None 只要登录），
    admin 只给管理员。不过时抛 Denied（401 没登录或凭据失效、403 没权限）。入口的限制由路由表和 can_ops 管。"""
    who = ident(headers, t)
    try:
        return _require_scope(who, need, admin=admin)
    except Denied as exc:
        exc.lang = who.lang
        raise


def recheck(who: Ident, need=None, admin: bool = False, t: float | None = None) -> Ident:
    """只读复核已鉴权 Ident 在当前 users.json 下是否仍有效（用于响应计算中途发生撤权/降权/改权限时的即时保护，#968）。
    不写 users.json；账号被删、凭据吊销/过期抛 Denied(401)，角色或作用域不再满足要求抛 Denied(403)，否则返回最新 Ident。"""
    fresh, _ = _resolve_ident(_read(), who.via, who.key, t)
    if fresh.name != who.name:
        raise Denied(401, "登录已过期或已退出，请重新登录" if who.via == "session" else "令牌无效、已过期或已吊销")
    fresh.cookie = who.cookie
    return _require_scope(fresh, need, admin=admin)


def can_ops(who: Ident, entry: str) -> bool:
    """平台操作（续租、关机、换人、开机、借卡、保活守护、探测……）：管理员、admin 作用域；公网另需账号许可。"""
    return who.role == "admin" and "admin" in who.scopes and (entry == "lan" or
        entry == "public" and _read()["users"].get(who.name, {}).get("public_ops") is True)


def _sess_view(k: str, r: dict) -> dict:
    return {"id": k[:12], **{f: r.get(f) for f in ("t", "seen", "until", "entry", "ua")}, "entry_name": ENTRIES.get(r.get("entry"), r.get("entry"))}


def _tok_view(k: str, r: dict) -> dict:
    return {"id": k[:12], **{f: r.get(f) for f in ("name", "scopes", "t", "seen", "until", "client_commit", "client_seen")}}


def scope_info() -> dict:
    """页面上的作用域：{键: [名字, 能做什么]}（「我的账号」建令牌的选项、令牌的小签）。"""
    return {s: [SCOPES[s], SCOPE_HELP[s]] for s in SCOPES}


def is_lab_ssh_host(h: Mapping[str, Any] | None, *, pool_map: dict | None = None) -> bool:
    """主机是否为活跃实验室 SSH 主机（配置态与 overview._host_entry() 快照态严格等价的唯一判定，#861）：
    仅放行未归还、非借用、SSH 通道且归属 public 或自动接入组员机（source == 'member'）的主机；
    排除个人电脑/个人独立机（personal / owner_shared）、借用机、出站 Agent 机与临时机。
    配置态另有 ssh 键时，同步核验远端非回环 SSH 地址（share_host）。"""
    if not h or h.get("returned") or h.get("borrow"):
        return False
    if "ssh" in h and not share_host(h):
        return False
    hcaps = CP.caps_of_entry(h) if isinstance(h.get("caps"), dict) else CP.host_caps(h, pool_map=pool_map)
    return hcaps.link == "ssh" and (hcaps.tenancy == "public" or hcaps.source == "member")


def accessible_ssh_hosts(who: Ident, *, hosts: list[dict] | None = None, pool_map: dict | None = None) -> list[dict]:
    """返回当前登录用户 who 有权使用的活跃实验室 SSH 主机轻量列表（唯一实现，#861）：
    - 仅放行通过 is_lab_ssh_host 门禁且具有有效非回环远端 SSH 地址的活跃主机；
    - 管理员可见全部活跃公共实验室 SSH 主机及本人持有的组员自动接入主机（不含他人组员机）；
    - 普通用户仅可见所属共有算力池主机、已显式分配给本人的公共主机（host_users）及本人持有的组员自动接入主机；
    - 不泄露无权池名、他人 member_owner 或任何私钥路径/凭据。"""
    from . import pool as PO
    hs = user_hosts() if hosts is None else hosts
    pm = pools() if pool_map is None else pool_map
    who_low = who.name.lower()
    is_admin = who.role == "admin"
    u_pools = PO.user_pools(who, pm)
    u_pool_ids = set(u_pools)
    pool_host_ids = {
        str(hid)
        for pcfg in u_pools.values()
        for hid in (pcfg.get("hosts") or [])
        if str(hid)
    }
    out = []
    for h in hs:
        hid = str(h.get("id") or "")
        ssh_str = str(h.get("ssh") or "").strip()
        if not hid or not ssh_str or not is_lab_ssh_host(h, pool_map=pm):
            continue
        hcaps = CP.host_caps(h, pool_map=pm)
        if hcaps.source == "member":
            if member_owner(h) != who_low:
                continue
            tier, tag, visible_pool = 1, "可用主机", None
        else:
            in_pool = hid in pool_host_ids or bool(hcaps.pool and hcaps.pool in u_pool_ids)
            assigned = host_allows_user(h, who.name)
            if not is_admin and not in_pool and not assigned:
                continue
            visible_pool = hcaps.pool if (is_admin or (hcaps.pool and hcaps.pool in u_pool_ids)) else None
            if in_pool:
                tier, tag = 0, "所属算力池"
            elif assigned:
                tier, tag = 1, "可用主机"
            elif hcaps.home[0] == "shared":
                tier, tag = 2, "实验室主机"
            else:
                tier, tag = 3, "SSH 主机"
        try:
            port = int(h.get("port") or 22)
        except (TypeError, ValueError):
            port = 22
        if not (1 <= port <= 65535):
            port = 22
        short = norm_host_short(h.get("short"), hid)
        out.append({
            "id": hid,
            "label": str(h.get("label") or hid),
            **({"short": short} if short else {}),
            "ssh": ssh_str,
            "port": port,
            "pool": visible_pool,
            "tier": tier,
            "tag": tag,
        })
    out.sort(key=lambda x: (x["tier"], x["id"]))
    return out


def set_lang(who: Ident, raw: object = ..., *, detected_lang: object = ...) -> str:
    """仅本人会话可写，锁内复核会话及主节点身份。"""
    try:
        pref = None if raw is ... else i18n.normalize_pref(raw, strict=True)
    except ValueError as exc:
        raise Denied(400, str(exc)) from exc
    if detected_lang is not ... and (not isinstance(detected_lang, str) or detected_lang not in i18n.SUPPORTED_LANGS):
        raise Denied(400, "detected_lang 只接受 zh-CN、en")
    with _edit() as d:
        recheck(who, ACCOUNT)
        LS.need("修改语言偏好")
        u = d["users"][who.name]
        if pref is not None:
            u["lang"] = pref
        if detected_lang is not ...:
            u["detected_lang"] = detected_lang
        return i18n.normalize_pref(u.get("lang"))


def me(who: Ident, entry: str, accept_language: str = "") -> dict:
    """GET /api/me 与页面上的 ME（看板服务发页面时填进去）：谁、角色、实际作用域、从哪个入口来、能不能做平台操作（ops）与项目的写操作（write）；
    浏览器会话另给自己的会话与令牌（「我的账号」页），并按管理员开关 ssh_setup 下发权限过滤后的活跃实验室 SSH 入口 ssh_hosts（#861、#865）。"""
    d = _read()
    u = d["users"].get(who.name) or {}
    ssh_setup = u.get("ssh_setup") is True
    out = {"name": who.name, "role": who.role, "role_name": ROLES[who.role], "scopes": sorted(who.scopes - {ACCOUNT}), "via": who.via,
           "entry": entry, "entry_name": ENTRIES.get(entry, entry), "admin": who.role == "admin",
           "maintenance_retry": entry == "lan" and can_ops(who, entry),
           "ops": can_ops(who, entry), "write": "project" in who.scopes, "account": ACCOUNT in who.scopes,
           "avatar_v": u.get("avatar_v"), "ssh_setup": ssh_setup,
           "drive_auth_at": get_drive_auth_at(who.name),
           "detected_lang": u.get("detected_lang") if u.get("detected_lang") in i18n.SUPPORTED_LANGS else None,
           **i18n.language_fields(u.get("lang"), accept_language)}
    if who.role != "admin":                           # 普通用户：自己的项目与能用的主机（#167；页面上按项目判能不能改，canWrite(pid)）
        acc = access(who)
        out["own"], out["hosts"] = sorted(acc.projects), sorted(acc.allowed)
    from .pool import member, user_pools             # pool 在顶层 import 本模块
    from . import queuectl as QCTL
    pm: dict[str, dict] = {}
    try:
        pm = pools()
        u_pools = user_pools(who, pm)
        my_pools = [p["host_id"] for p in u_pools.values() if p.get("hosts")]
        out["pools"] = my_pools
        out["pool_info"] = [
            {
                "host_id": p["host_id"],
                "label": p.get("label") or p["id"],
                "user_root": QCTL.user_root_prefix_for(who, preview=True, pool_cfg=p, enforce=False)[0],
            }
            for p in u_pools.values()
        ]
        out["pool_member"] = member(who, pool_map=pm) if who.role == "admin" else bool(my_pools)
    except ConfigError:
        out["pools"] = []
        out["pool_info"] = []
        out["pool_member"] = who.role == "admin"
    if ssh_setup:
        try:
            out["ssh_hosts"] = accessible_ssh_hosts(who, pool_map=pm)
        except ConfigError:
            out["ssh_hosts"] = []
    else:
        out["ssh_hosts"] = []
    if out["account"]:
        out["sessions"] = sorted(({**_sess_view(k, r), "this": k == who.key} for k, r in d["sessions"].items() if r.get("user") == who.name),
                                 key=lambda x: -(x["seen"] or 0))
        out["tokens"] = sorted((_tok_view(k, r) for k, r in d["tokens"].items() if r.get("user") == who.name), key=lambda x: -(x["t"] or 0))
        out["token_scopes"] = [s for s in SCOPES if s in ROLE_SCOPES[who.role]]
        out["scope_info"] = scope_info()
    return out


# ---------- 令牌 ----------
def token_add(user: str, name: str, scopes: list, t: float | None = None, *, never_expire: bool = False, lan: bool = False) -> tuple[str, dict]:
    """给 user 建一个令牌：返回 (原文, 摘要)。原文只在这里出现一次（页面上显示一次，命令行写进文件），文件里只存哈希。
    作用域只能是这个角色能做的（普通用户可建 read、project）；含 admin 的默认 1 小时过期，仅管理员经内网入口（lan=True）显式传 never_expire=True 时允许长期有效（until=None）。"""
    if not isinstance(never_expire, bool):
        raise Denied(400, "never_expire 必须为布尔值")
    t = time.time() if t is None else t
    scopes = {str(s) for s in scopes or []}
    sc = [s for s in SCOPES if s in scopes]
    if not sc or len(sc) != len(scopes):
        raise Denied(400, "作用域要从 " + "、".join(SCOPES) + " 里选")
    name = (name or "").strip()[:40] or "令牌"
    raw = "lm_" + secrets.token_urlsafe(32)
    perm_admin = "admin" in sc and never_expire
    with _edit() as d:
        k = _key(d["users"], user)
        if not k:
            raise Denied(404, f"没有账号 {user}")
        role = d["users"][k].get("role")
        bad = [s for s in sc if s not in ROLE_SCOPES.get(role, ())]
        if bad:
            raise Denied(403, f"{ROLES.get(role, role)}不能建「{'、'.join(bad)}」令牌")
        if perm_admin and (role != "admin" or not lan):
            raise Denied(403, "长期有效的管理员令牌只允许在内网入口签发")
        _prune(d, t)
        until = None if ("admin" not in sc or perm_admin) else round(t + ADMIN_TOKEN_S)
        rec = {"user": k, "name": name, "scopes": sc, "t": round(t), "seen": None, "until": until}
        d["tokens"][_h(raw)] = rec
    if perm_admin:
        _log(f"账号 {k} 在内网建了长期有效管理员令牌「{name}」（{'、'.join(sc)}，无限期）")
    else:
        _log(f"账号 {k} 建了令牌「{name}」（{'、'.join(sc)}）")
    return raw, _tok_view(_h(raw), rec)


def revoke(user: str, by: str, ids: list | None = None, kinds: tuple = ("sessions", "tokens"), t: float | None = None) -> str:
    """吊销 user 的会话与令牌：ids 给了只吊销这几个（会话、令牌的 id，页面上列的前 12 位），否则 kinds 里的全部。下一次请求就失效。"""
    t = time.time() if t is None else t
    n = {"sessions": 0, "tokens": 0}
    with _edit() as d:
        k = _key(d["users"], user)
        if not k:
            raise Denied(404, f"没有账号 {user}")
        for kind in kinds:
            keep = {}
            for h, r in d[kind].items():
                if r.get("user") == k and (h[:12] in ids if ids else True):
                    n[kind] += 1
                else:
                    keep[h] = r
            d[kind] = keep
        if ids and not sum(n.values()):
            raise Denied(404, "没有这个会话或令牌（可能已吊销或过期）")
        _prune(d, t)
    what = "、".join(f"{v} 个{'会话' if kind == 'sessions' else '令牌'}" for kind, v in n.items() if v) or "（本来就没有）"
    _log(f"{by} 吊销了账号 {k} 的 {what}")
    return f"吊销了 {k} 的 {what}"


# ---------- 管理员：加人、改角色、重置口令、删人、列表 ----------
@contextmanager
def _edit_account_resources():
    """建号与删号共用锁序，持有主机和项目锁直到账号写回。"""
    from .config import HOSTS_LOCK
    with HOSTS_LOCK, PJ._reg_locked(), _edit() as d:
        yield d


def residual_references(name: str) -> list[str]:
    """只查落盘的显式引用。不能用按现有账号筛过的授权名单，也不能触发 Colab 迁移。"""
    from . import config as C
    low = name.strip().lower()
    refs = DK.member_references(low)
    path = C.hosts_file()
    data = C._read_toml(path) if path.exists() else {}
    labels = {"owner": "机主", "users": "授权", "members": "成员", "member_weights": "权重"}
    for host in data.get("hosts", []):
        fields = C._remove_account_refs(host, "users", low)
        if str(host.get("owner", "")).strip().lower() == low:
            fields["owner"] = None
        if fields:
            refs.append(f"主机 {host.get('id', '未命名')}（{'、'.join(labels[k] for k in fields)}）")
    for pid, pool in data.get("pools", {}).items():
        if fields := C._remove_account_refs(pool, "members", low):
            refs.append(f"共有池 {pid}（{'、'.join(labels[k] for k in fields)}）")
    for meta in sorted(PJ.root().glob("*/meta.json")):
        pid = meta.parent.name
        if (PJ.owner(pid) or "").strip().lower() == low:
            refs.append(f"项目 {pid}")
    with DB.colab_read_conn() as conn:
        if conn is not None:
            # 旧库没有邀请表。接受、拒绝和撤回都会移除邀请行。
            sql = ("SELECT pool_id, owner, '池主' FROM colab_pools "
                   "UNION ALL SELECT pool_id, user, '成员' FROM colab_pool_members")
            if DB._has_table(conn, "colab_pool_invites"):
                sql += " UNION ALL SELECT pool_id, user, '待处理邀请' FROM colab_pool_invites"
            # 池主通常也有正式成员行，同一池只提示一次。
            matches: dict[str, str] = {}
            for pid, user, kind in conn.execute(sql):
                if user.strip().lower() == low:
                    matches.setdefault(pid, kind)
            refs.extend(f"Colab 池 {pid}（{kind}）" for pid, kind in matches.items())
    return refs


def add(name: str, role: str, by: str, t: float | None = None, *, person: str, ssh_setup: bool = False) -> str:
    """给已登记的组内人员开通账号，返回一次性设置码。ssh_setup=False 表示已配好连服务器的 SSH（默认），True 表示尚未配好、需管理员私下发固定私钥协助配通。"""
    if not isinstance(person, str) or not person:
        raise Denied(400, "请先登记组内人员，再开通账号")
    if not isinstance(ssh_setup, bool):
        raise Denied(400, "请选择是否需要配置连服务器 SSH")
    t = time.time() if t is None else t
    name = (name or "").strip()
    if not NAME_RE.fullmatch(name):
        raise Denied(400, NAME_RULE)
    if role not in ROLES:
        raise Denied(400, "角色只有 " + "、".join(ROLES))
    with _edit_account_resources() as d:
        if any(k.lower() == name.lower() for k in d["users"]):
            raise Denied(409, f"已经有账号 {name}")
        if role != "admin" and not _admins(d):
            raise Denied(409, "还没有管理员：第一个账号必须加 --admin")
        try:
            _check_bind(d["users"], name, person)
            if refs := residual_references(name):
                raise Denied(409, f"账号 {name} 仍被以下资源引用：{'、'.join(refs)}。请先清理历史残留引用后再新建账号")
        except ConfigError as e:
            raise Denied(409, str(e)) from e
        code, st = _new_code(t)
        d["users"][name] = {"role": role, "pw": None, "setup": st, "t": round(t), "uid": secrets.token_hex(16),
                            "by": by, "fleet_person": person, "ssh_setup": ssh_setup}
    _wake_member_hosts(name)
    _log(f"{by} 加了账号 {name}（{ROLES[role]}），关联组内人员 {person}，连服务器 SSH：{'要（需配固定私钥）' if ssh_setup else '不要（已配好）'}，设置码 24 小时内有效")
    return code


def bind_person(name: str, person: str, by: str) -> str:
    """给还没关联组内人员的账号补绑定（本机命令行 labmon user bind；绑着的人认不出、与别的账号冲突的也算没关联），与新建账号共用写入锁。"""
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, f"没有账号 {name}")
        if d["users"][k].get("fleet_person") == person:
            return f"{k} 已关联组内人员 {person}"
        _check_bind(d["users"], k, person, existing=True)
        d["users"][k]["fleet_person"] = person
    _wake_member_hosts(k)
    msg = f"{k} 已关联组内人员 {person}"
    _log(f"{by} 把账号 {k} 关联到组内人员 {person}")
    return msg


@contextmanager
def removing_person(person: str):
    """从组内名册删人时（fleetboot.set_person）：这人已开通账号就拒绝。与账号开通串行，防止删了名册留下孤立账号。"""
    with _edit(write=False) as d:
        if _bound_to(d["users"], person):
            raise Denied(409, f"{person} 已开通账号，请先在「账号与权限」处理账号")
        yield


# ---------- 账号对应的组内人员（#19：只认账号库的显式绑定） ----------
def _bound_to(users: dict, person: str, skip: str | None = None) -> list[str]:
    """账号库里绑着这个人员名（不分大小写）的账号（skip 除外）。"""
    return [n for n, u in users.items() if n != skip and isinstance(u.get("fleet_person"), str) and u["fleet_person"].casefold() == person.casefold()]


def people_of(users: dict | None = None) -> dict[str, tuple[str | None, str | None]]:
    """各账号对应的组内人员：{账号: (人员名, 认不出时的说明)}。只看账号库里的 fleet_person（#70 起开通时必填，#19 把以前的账号迁了过来）：
    是合法的人员名就是这人；null（明确暂不关联）或没有这个键是 (None, None)；两个账号绑到同一个人时两边都不算、都报错。
    users：账号库里的 users（缺省现读）。"""
    from .platform import NAME_RE
    users = _read()["users"] if users is None else users
    out = {}
    for name, u in users.items():
        p = u.get("fleet_person")
        if p is None:
            out[name] = (None, None)
        elif not isinstance(p, str) or not NAME_RE.fullmatch(p):
            out[name] = (None, f"账号 {name} 关联的人员名不能作平台作业名：在看板主机上 labmon user bind {name} <人员名> 重新关联")
        elif len(both := [name, *_bound_to(users, p, skip=name)]) > 1:
            out[name] = (None, f"人员 {p} 对应多个账号（{'、'.join(sorted(both))}）：在看板主机上用 labmon user bind 把其中一个改关联别人")
        else:
            out[name] = (p, None)
    return out


def person_of(name: str | None) -> tuple[str | None, str | None]:
    """这个账号在组内人员表里是谁：(人员名, 认不出时的说明)；没有这个账号、没关联的是 (None, None)（people_of）。
    平台操作认“我”、借用记借用人、算力池成员、页面上的 ME 都经它。"""
    users = _read()["users"]
    k = _key(users, name) if name else None
    return people_of(users)[k] if k else (None, None)


def person_account(person: str | None, links: dict[str, tuple[str | None, str | None]]) -> str | None:
    """按显式绑定反查唯一账号。人员重名、绑定有误或未绑定时不猜。"""
    if not isinstance(person, str) or not person.strip():
        return None
    want = person.strip().casefold()
    matches = [k for k, (p, err) in links.items() if p and not err and p.casefold() == want]
    return matches[0] if len(matches) == 1 else None


def host_project_users(h: dict | None, pids: set[str], *, lease_notice=False) -> tuple[set[str], list[str]]:
    """私有机只认机主和显式共享账号。租期告警另含机主，公共机管理员已走全局通知。"""
    owner = host_owner(h)
    shared = set(host_shared_users(h))
    if not pids and not (lease_notice and owner):
        return set(), []
    db = _read()
    accounts = db["users"]
    owners, _ = resolve_accounts([], users_map=accounts, owner=owner)
    names = owners.copy() if lease_notice else []
    affected = set()
    for pid in sorted(pids):
        user = owner_of(pid, accounts)
        if user and owner and user not in owners and user.lower() not in shared:
            continue
        affected.add(pid)
        if user:
            if owner or not lease_notice or accounts[user].get("role") == "user":
                names.append(user)
        elif owner:
            names.extend(owners)
            names.extend(a for a in _admins(db) if a.lower() in shared)
        elif not lease_notice:
            names.extend(_admins(db))
    return affected, list(dict.fromkeys(names))


def person_notify_accounts(person: str | None) -> list[str]:
    """持有人定向推送排除已收到管理员提醒的账号。"""
    users = _read()["users"]
    key = person_account(person, people_of(users))
    return [key] if key and users[key].get("role") != "admin" else []


def _wake_member_hosts(acct: str) -> None:
    """新开通账号或补绑定持有人后（#224），清除其名下自动接入组员服务器的 relaunch 冷却与已下发缓存，
    避免此前删账号留下的冷却或缓存拖延自动恢复拉起（auto:account_removed 由 overview.relaunch 自动放行）。"""
    try:
        from . import overview as O
        for h in user_hosts():
            if CP.host_caps(h).source == "member" and acct.lower() in host_users(h):
                hid = str(h["id"])
                O.clear_relaunch(hid)
                O.clear_sent(hid)
    except ConfigError:
        pass


def free_people(users: dict | None = None) -> list[str]:
    """开通账号时可选的人：组内名册里还没有账号绑着的（「账号与权限」的选项；真开通时 _check_bind 再核一次）。"""
    from . import fleet as F
    users = _read()["users"] if users is None else users
    return sorted((n for n in F.registered_people() if not _bound_to(users, n)), key=str.casefold)


def _check_bind(users: dict, account: str, person: str, existing: bool = False) -> None:
    """把 account 绑到 person 之前核：人员在组内名册里、没有别的账号绑着这人；existing（补绑）时这个账号还没关联上别人。不过抛 ConfigError。"""
    from . import fleet as F
    from .platform import NAME_RE
    if not isinstance(person, str) or not NAME_RE.fullmatch(person) or person not in F.registered_people():
        raise ConfigError(f"人员 {person} 已不在组内名单，请刷新后重试")
    if existing and (cur := people_of(users).get(account, (None, None))[0]):
        raise ConfigError(f"{account} 已关联组内人员 {cur}")
    if other := _bound_to(users, person, skip=account):
        raise ConfigError(f"人员 {person} 已开通账号 {other[0]}，每名人员最多开通一个账号")


def set_public_ops(name: str, enabled: bool, by: str) -> str:
    """按账号设置公网平台操作；角色和作用域仍在每次请求时核对。"""
    if not isinstance(enabled, bool):
        raise Denied(400, "请选择开启或关闭")
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, "账号不存在")
        if d["users"][k].get("role") != "admin":
            raise Denied(400, "只有管理员账号可以开启公网平台操作")
        d["users"][k]["public_ops"] = enabled
    msg = f"{by} {'开启' if enabled else '关闭'}了 {k} 的公网平台操作"
    _log(msg)
    return msg


def set_ssh_setup(name: str, enabled: bool, by: str) -> str:
    """按账号设置「连服务器 SSH」管理员二选一开关（#865）：False 表示已配好连服务器的 SSH（省略配 SSH 步骤），True 表示需私下发固定私钥协助配通。"""
    if not isinstance(enabled, bool):
        raise Denied(400, "请选择要或不要")
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, "账号不存在")
        d["users"][k]["ssh_setup"] = enabled
    msg = f"{by} 把 {k} 的连服务器 SSH 设为「{'要（需配固定私钥）' if enabled else '不要（已配好）'}」"
    _log(msg)
    return msg


def set_role(name: str, role: str, by: str) -> str:
    """改角色（设为或撤销管理员）：最后一个管理员撤不掉。撤掉后它的会话与令牌下一次请求就只剩普通用户的权限。"""
    if role not in ROLES:
        raise Denied(400, "角色只有 " + "、".join(ROLES))
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, f"没有账号 {name}")
        u = d["users"][k]
        if u.get("role") == role:
            return f"{k} 本来就是{ROLES[role]}"
        if u.get("role") == "admin" and _admins(d) == [k]:
            raise Denied(409, f"{k} 是最后一个管理员，撤不掉：先把别人设为管理员")
        u["role"] = role
        if role != "admin":
            u.pop("public_ops", None)
    _log(f"{by} 把账号 {k} {'设为管理员' if role == 'admin' else '改成普通用户'}")
    return f"{k} 现在是{ROLES[role]}"


def reset(name: str, by: str, self_ok: bool = False, keep_tokens: bool = False, t: float | None = None) -> str:
    """重置口令：原口令立即失效、这人已登录的浏览器都要重新登录，令牌一并吊销（口令泄露时一次收回，#18）；返回新的设置码（24 小时）。
    页面上管理员不能重置自己（self_ok=False：改自己的口令在「我的账号」）；本机命令行能（忘了口令时的找回办法），那时可 keep_tokens 留着令牌。"""
    t = time.time() if t is None else t
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, f"没有账号 {name}")
        if k == by and not self_ok:
            raise Denied(409, "改自己的口令在「我的账号」里")
        code, st = _new_code(t)
        d["users"][k].update(pw=None, setup=st, fails=0, lock=0)
        d["sessions"] = {s: r for s, r in d["sessions"].items() if r.get("user") != k}
        n = 0 if keep_tokens else sum(r.get("user") == k for r in d["tokens"].values())
        if not keep_tokens:
            d["tokens"] = {h: r for h, r in d["tokens"].items() if r.get("user") != k}
    _log(f"{by} 重置了账号 {k} 的口令，设置码 24 小时内有效；" + ("令牌留着" if keep_tokens else f"吊销了 {n} 个令牌"))
    return code


def remove(name: str, by: str, *, stop_fn=None) -> str:
    """删掉一个账号（这人不再用看板）：删人时唯一的清理入口（#19）。连同它的会话与令牌（下一次请求就失效）、人员绑定（随账号一起删）、
    能用的主机（主机清单的 users）、共有池显式成员（[pools.*].members，#212）、项目归属（meta.json 的 owner）与推送配置。
    若该账号名下存在自动接入的组员服务器（member_auto，#224）且当前 worker 在线，锁外尽力停掉其 worker 后撤出受管列表。
    暂停是谁下的（[sched.pause_by]、worker 指令的 by）不动：同名新账号要管理员再把项目交给它才用得上。删不了自己，也删不了最后一个管理员。"""
    from .config import host_defaults
    auto_hosts: list[dict] = []
    with _edit_account_resources() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, f"没有账号 {name}")
        if k == by:
            raise Denied(409, "不能删自己的账号")
        if d["users"][k].get("role") == "admin" and _admins(d) == [k]:
            raise Denied(409, f"{k} 是最后一个管理员，删不掉：先把别人设为管理员")
        from . import colabpool as CLP
        blk = CLP.user_delete_block_reason(k)
        if blk:
            raise Denied(409, blk)
        auto_hosts = [host_defaults(h) for h in user_hosts() if CP.host_caps(h).source == "member" and k.lower() in host_users(h)]
        from . import exthost as EH
        EH.cleanup_user_private_hosts(k, by)
        from . import ephemeral as EP
        from .service import set_user_push
        set_host_users(k, [], by, removing=True)
        remove_pool_member(k, by)
        for pid in PJ.registered():
            PJ._set_owner(pid, None, by, previous=k)
        set_user_push(k, None)
        EP.remove_user_colab(k)
        _remove_avatar_files(k)
        del d["users"][k]
        for kind in ("sessions", "tokens"):
            d[kind] = {h: r for h, r in d[kind].items() if r.get("user") != k}
    if auto_hosts:
        from . import lease as LS
        from . import overview as O
        from . import workerctl as W
        snap_up = {str(e.get("id")) for e in (snapshot() or {}).get("hosts") or [] if e.get("worker_up")}
        for h in auto_hosts:
            hid = str(h["id"])
            O.clear_sent(hid)
            if stop_fn is not None:
                try:
                    stop_fn(h)
                except Exception:  # noqa: BLE001 — 停 worker 失败不阻塞删账号
                    pass
            elif hid in snap_up and LS.primary():
                from . import link as LK
                if LK.ensure_lan(h)["ok"]:
                    try:
                        W.stop_managed_worker(h, "account_removed", timeout=10)
                    except Exception:  # noqa: BLE001 — 停 worker 失败不阻塞删账号
                        pass
    _log(f"{by} 删了账号 {k}（连同它的会话与令牌）")
    return f"删了账号 {k}，它的会话与令牌都已失效"


def listing(t: float | None = None, *, directory=False) -> dict:
    """人员详情的「账号与权限」（管理员）：各账号的角色、口令设了没有、设置码到何时、锁到何时、最后用，会话与令牌（只有 id 与摘要）。"""
    t = time.time() if t is None else t
    d = _read()
    from . import pool as PO
    from . import queuectl as QC
    out, host_error = [], None
    try:
        hs = user_hosts()
    except ConfigError as e:
        if not directory:
            raise
        hs, host_error = [], str(e)
    try:
        pm = pools()
    except ConfigError:
        pm = {}
    hs_by_id = {str(h["id"]): h for h in hs if h.get("id")}
    owners = {pid: owner_of(pid, d["users"]) for pid in PJ.registered()}
    arch_by_owner: dict[str, list[dict]] = {}
    for pid, e in PJ.archived().items():
        own = owner_of(pid, d["users"])
        if pid and own and isinstance(e, dict):
            arch_by_owner.setdefault(own, []).append({
                "id": pid, "title": str(e.get("title") or pid),
                "revision": str(e.get("revision") or e.get("t") or ""),
            })
    for k, u in sorted(d["users"].items(), key=lambda x: (x[1].get("role") != "admin", x[0].lower())):
        ss = [_sess_view(h, r) for h, r in d["sessions"].items() if r.get("user") == k and not (r.get("until") and r["until"] < t)]
        ts = [_tok_view(h, r) for h, r in d["tokens"].items() if r.get("user") == k and not (r.get("until") and r["until"] < t)]
        setup_until = (u.get("setup") or {}).get("until")
        u_ident = Ident(name=k, role=u.get("role") or "user", scopes=frozenset(), via="", key="")
        u_hosts = [str(h["id"]) for h in hs if not is_personal_host(h) and host_allows_user(h, k)] if u.get("role") != "admin" else None
        u_pools_map = PO.user_pools(u_ident, pm)
        root_prefixes: list[dict] = []
        if u.get("role") != "admin":
            seen_rp: set[tuple[str, str]] = set()
            for pid, pcfg in u_pools_map.items():
                pref, _, req_child = QC.user_root_prefix_for(u_ident, preview=True, pool_cfg=pcfg, host_map=hs_by_id)
                if pref:
                    rp_key = (str(pcfg.get("host_id") or pid), pref)
                    if rp_key not in seen_rp:
                        seen_rp.add(rp_key)
                        root_prefixes.append({
                            "target": str(pcfg.get("host_id") or pid),
                            "label": str(pcfg.get("label") or pid),
                            "prefix": pref,
                            "require_child": bool(req_child),
                        })
            for hid in u_hosts or []:
                hc = hs_by_id.get(hid)
                if not hc:
                    continue
                pref, _, req_child = QC.user_root_prefix_for(u_ident, preview=True, host_cfg=hc, hid=hid)
                if pref:
                    rp_key = (hid, pref)
                    if rp_key not in seen_rp:
                        seen_rp.add(rp_key)
                        root_prefixes.append({
                            "target": hid,
                            "label": str(hc.get("label") or hid),
                            "prefix": pref,
                            "require_child": bool(req_child),
                        })
        out.append({"name": k, "role": u.get("role"), "public_ops": u.get("public_ops") is True,
                    "ssh_setup": u.get("ssh_setup") is True,
                    "has_lab_ssh": bool(accessible_ssh_hosts(u_ident, hosts=hs, pool_map=pm)),
                    "t": u.get("t"), "by": u.get("by"), "pw": bool(u.get("pw")),
                    "avatar_v": u.get("avatar_v"),
                    "setup": setup_until, "lock": u["lock"] if (u.get("lock") or 0) > t else None,
                    "seen": max([x["seen"] or 0 for x in ss + ts] or [0]) or None,
                    "sessions": sorted(ss, key=lambda x: -(x["seen"] or 0)), "tokens": sorted(ts, key=lambda x: -(x["t"] or 0)),
                    # 能用的主机（主机清单 [[hosts]] 里列着这人的，#167/#479/#481；排除所有个人主机与自动接入组员服务器，避免暴露私有机或分配保存时误改他人共享）
                    "hosts": u_hosts,
                    "member_hosts": [str(h["id"]) for h in hs if CP.host_caps(h).source == "member" and k.lower() in host_users(h)],
                    "pools": list(u_pools_map),
                    "root_prefixes": root_prefixes,
                    "projects": sorted(p for p, o in owners.items() if o == k),
                    "archived": sorted(arch_by_owner.get(k, []), key=lambda x: x["id"])})
    pick = [{"id": str(h["id"]), "label": h.get("label") or str(h["id"]),
             **({"short": s} if (s := norm_host_short(h.get("short"), str(h["id"]))) else {}),
             "returned": bool(h.get("returned")),
             **({"standalone": True, "all_users": "*" in host_users(h)} if is_public_standalone(h) else {})}
            for h in hs if "id" in h and share_host(h) and not h.get("borrow") and not is_personal_host(h)]
    active_ids = {str(h["id"]) for h in hs if h.get("id") and not h.get("returned")}
    pool_summary = {
        pid: {
            "id": pid,
            "host_id": str(pcfg.get("host_id") or (pid if pid == "pool" else f"pool:{pid}")),
            "label": str(pcfg.get("label") or pid),
            "hosts": [str(hid) for hid in (pcfg.get("hosts") or []) if str(hid) in active_ids],
        }
        for pid, pcfg in pm.items()
    }
    result = {"users": out, "admins": len(_admins(d)), "roles": ROLES, "scope_info": scope_info(), "hosts": pick,
              "pools": pool_summary}
    if directory:
        from . import fleet as F
        roster = set(F.registered_people())
        links = people_of(d["users"])
        linked = {person for person, _ in links.values() if person}
        if host_error:
            result["hosts_error"] = host_error
        try:
            people = roster | (linked & F.known_people(F.conf() or {}))
            result["person_choices"] = free_people(d["users"])
        except ConfigError as e:
            result["people_error"] = str(e)
            people = roster | linked                 # 主机清单坏了：认不出谁占着服务器，账号绑着的人都列上
        result["people"] = sorted(people, key=str.casefold)
        for u in out:
            u["fleet_person"], u["fleet_person_error"] = links.get(u["name"], (None, None))
    return result


def any_user() -> bool:
    """有没有账号（登录页据此说怎么在本机建第一个管理员）。"""
    return bool(_read()["users"])


# ---------- 本机命令行（labmon user）：直接改文件，只认看板服务的账号本人 ----------
def local_ok() -> None:
    """命令行改账号前查：users.json（或它所在的状态根目录）属于跑命令的这个系统账号，否则拒绝。"""
    p = path()
    q = p if p.exists() else p.parent
    if q.exists() and q.stat().st_uid != os.getuid():
        raise Denied(403, f"{q} 不属于当前系统账号：只能以看板服务的账号本人改账号")


# ---------- 普通用户：按对象核（#167） ----------
def _is(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and a.lower() == b.lower()


def owner_of(pid: str, users: dict | None = None) -> str | None:
    """项目主人在账号库里的写法（#19：项目主人只在这里判）：meta.json 的 owner（projects.owner）按不分大小写对上的现有账号；
    没主人（命令行推的、迁移来的）、主人的账号已删的是 None，即归管理员。users：账号库里的 users（缺省现读；逐个项目判时传一份）。"""
    o = PJ.owner(pid) if PJ.ID_RE.fullmatch(pid or "") else None
    return _key(_read()["users"] if users is None else users, o) if o else None


def visible_project_owners(who: Ident, users: dict | None = None, *, include_unowned: bool = False, panoramic: bool = False) -> dict[str, str | None]:
    """工作台与项目清单共用同一份登记归属。只有管理员日常视图还列无主项目。"""
    u_map = _read()["users"] if users is None else users
    owners = (who.name, None) if include_unowned and who.role == "admin" else (who.name,)
    return {pid: owner for pid in PJ.registered() if (owner := owner_of(pid, u_map)) in owners or (panoramic and full_view(who))}


def admin_projects(who: Ident, users: dict | None = None) -> set[str]:
    """管理员日常工作台可见的项目集合（唯一实现，#479）：
    仅包含本人名下项目（owner_of == who.name）与历史无主项目（owner_of is None），
    绝不包含其他用户（含其他管理员）名下的私人项目。"""
    return set(visible_project_owners(who, users, include_unowned=True))


def can_write_project(who: Ident, pid: str) -> bool:
    """项目写权只认当前归属。无主项目由管理员负责。"""
    owner = owner_of(pid.strip())
    return _is(owner, who.name) or (owner is None and who.role == "admin")


def can_manage_project_lifecycle(who: Ident, pid: str, action: str) -> bool:
    """他人项目仅放行已归档项。本人和无主项目由 delete 校验编号、归档状态与版本。"""
    return who.role == "admin" and (
        action == "owner" or (action == "delete" and (can_write_project(who, pid) or pid in PJ.archived()))
    )


def need_project_read(who: Ident, pid: str, *, new_ok: bool = False) -> None:
    if who.role != "admin":
        need_project(who, pid, new_ok=new_ok)


def management_fields(owner: str | None, allowed: bool) -> dict:
    return {"owner": owner, "can_manage": allowed, "readonly": not allowed}


def project_permissions(who: Ident, pid: str) -> dict:
    return management_fields(owner_of(pid), can_write_project(who, pid))


def can_manage_pool(who, pool: Mapping[str, Any] | str) -> bool:
    """Colab 以池号中的账号为准，算力池以当前登记的 owner 为准。无主池属实验室。"""
    from . import colabpool as CLP
    if isinstance(pool, str):
        return CLP.is_owner(pool, who)
    owner = pool.get("owner")
    return _is(owner, who.name) if owner else who.role == "admin"


def need_pool_manage(who: Ident, pool: Mapping[str, Any] | str) -> None:
    if not can_manage_pool(who, pool):
        raise Denied(403, "只有池主能管理这个池")


def _ephemeral_member(who: Ident, h: Mapping[str, Any]) -> bool:
    from . import colabpool as CLP
    return _host_colab_pool_allowed(h, CLP.user_pool_ids(who) if h.get("colab_pool") else set())


def ephemeral_projects(h: Mapping[str, Any], *, who: Ident | None = None) -> set[str]:
    """临时实例当前绑定的项目。指定账号时仅返回可操作的项目，拼卡清空后不再沿用原绑定。"""
    if who is not None and not _ephemeral_member(who, h):
        return set()
    if h.get("colab_pool"):
        from .colab_pool.leases import slot_projects
        slots = slot_projects(h["colab_pool"], h.get("id"), h.get("instance_id"))
        if slots is not None:
            if who is None:
                return slots
            return {pid for pid in slots if can_write_project(who, pid)}
    pid = str(h.get("project") or "")
    return {pid} if pid and (who is None or can_write_project(who, pid)) else set()


def projects_for_accounts(accts: set[str], *, accounts: dict | None = None, unowned: bool = True, projects=None) -> set[str]:
    if not accts:
        return set()
    selected = {u: account(u) if accounts is None else accounts.get(u) for u in accts}
    pids = PJ.registered() if projects is None else projects
    owners = ((pid, owner_of(pid) if accounts is None else owner_of(pid, accounts)) for pid in pids)
    return host_access.projects_for_accounts(selected, owners, unowned=unowned)


def member_allowed_projects(acct: str | None, *, resolve: Callable[[set[str]], set[str]] = projects_for_accounts) -> set[str]:
    accounts = host_access.member_accounts(acct)
    return resolve(accounts) if accounts else set()


def host_allowed_projects(h: dict, *, resolve: Callable[[set[str]], set[str]] = projects_for_accounts) -> set[str] | None:
    """按需读取槽位、账号库和项目归属，避免不限项目时扫描登记表。"""
    source = CP.host_caps(h).source
    if source == "ephemeral":
        return host_access.host_project_scope(source, bound=ephemeral_projects(h)).projects
    personal = is_personal_host(h)
    public = not personal and is_public_standalone(h)
    users = host_users(h) if public or (personal and source != "member") else []
    scope = host_access.host_project_scope(
        source, personal=personal, owner=host_owner(h) if personal else None, users=users, public=public,
        admins=admins() if public and "*" not in users and any_user() else None)
    return resolve(scope.accounts) if scope.accounts is not None else scope.projects


def host_owner_projects(h: dict) -> list[str] | None:
    source = CP.host_caps(h).source
    personal = is_personal_host(h)
    shared = bool(host_shared_users(h))
    owner = host_access.priority_owner(source, personal=personal, shared=shared, owner=host_owner(h) if shared else None)
    return sorted(member_allowed_projects(owner)) if owner else None


def may_host(who: Ident, hid: str) -> bool:
    """能不能用这台主机（worker add、status、fit、project init，只给某几台的暂停与优先，队列 API）：
    - 管理员可用公共/算力池/本人主机，但不可使用他人个人私有主机（is_other_private_host，#479）；
    - 普通用户要主机清单里这台的 users 列着他，或是该主机所属共有型算力池的成员；
    - 保留池入口 pool / pool:<id> 按 pool.member(who, pid) 判定；
    - 域入口 domain（#671 B4）不是一台主机：谁能往里登记、改清单按项目判（need_project、项目可用算力里有共享盘上的主机：pool.domain_home），这里放行。"""
    if hid == DOMAIN:
        return True
    from . import colabpool as CLP
    if CLP.is_colab_pool_entry(str(hid)):
        return CLP.is_member(str(hid), who)
    if who.role == "admin":
        if is_entry(str(hid)):
            pool = resolve_pool(str(hid), who=who)
            return not pool or can_manage_pool(who, pool)
        raw = next((h for h in user_hosts() if str(h.get("id")) == str(hid)), None)
        if raw is None:
            from . import ephemeral as EP
            if eph := EP.active_agent_host(str(hid)):
                return can_manage_host(who, eph)
        return not is_other_private_host(raw, who)
    from .pool import member, user_pool_hosts         # pool 在顶层 import 本模块
    if is_entry(str(hid)):
        try:
            p = resolve_pool(str(hid), who=who)
        except ConfigError:
            return False
        return bool(p) and member(who, p["id"])
    if any(str(h.get("id")) == str(hid) and host_allows_user(h, who.name) for h in user_hosts()):
        return True
    from . import ephemeral as EP
    eph = EP.active_agent_host(str(hid))
    if eph is not None:
        return bool(ephemeral_projects(eph, who=who))
    try:
        return str(hid) in user_pool_hosts(who)
    except ConfigError:
        return False


def need_holder(who: Ident, sid: str, cfg: dict | None = None) -> dict:
    """核对 who 是不是服务器 sid（组内服务器或非借用的在用自用主机）的持有人本人（#211、#212）；不是抛 Denied(403)。"""
    from . import fleet as F
    cfg = F.conf() if cfg is None else cfg
    if not cfg:
        raise Denied(403, f"{sid} 不是你的服务器")
    person, _ = person_of(who.name)
    s = next((x for x in cfg.get("servers", []) if x["id"] == sid), None)
    if s is None:
        h = next((x for x in active_hosts() if not x.get("borrow") and x.get("platform_job") and str(x.get("id")) == sid), None)
        if h is not None:
            s = {**h, "holder": F.host_holder(h, cfg), "mine": True}
    if s is None or not s.get("holder") or s["holder"] != person:
        raise Denied(403, f"{sid} 不是你的服务器")
    return s


@dataclass
class Access:
    """普通用户能看、能动的：projects 他是主人的项目（含已归档的），allowed 主机清单里列着他的主机，hosts 是页面上给他看的主机（allowed 加上他的项目有车道的）。"""
    projects: set
    allowed: set
    hosts: set
    hidden: set[str] = field(default_factory=set)  # 旧车道、本人登记和项目事件也不能恢复的主机


def access(who: Ident, snap: dict | None = None) -> Access:
    """普通用户的 Access（管理员不用它：调用方先看 role）。snap：全局快照（缺省现读），取他的项目有车道的主机；
    另并入其所属共有型算力池内的主机（供只读查看主机状态与队列）。"""
    from . import colabpool as CLP, pool as PO
    projects = set(visible_project_owners(who))
    configured = user_hosts()
    allowed = {str(h["id"]) for h in configured if "id" in h and host_allows_user(h, who.name)}
    pools = _visible_pools(who)
    pool_hosts = PO.user_pool_hosts(who, pools)
    mcp = CLP.user_pool_ids(who)
    snap = snapshot() if snap is None else snap
    lanes = {str(ln.get("host")) for p in (snap or {}).get("projects") or [] if p.get("id") in projects for ln in p.get("lanes") or [] if ln.get("host")}
    hidden, ephs = _host_visibility(who, snap, projects, configured=configured, my_colab_pools=mcp)
    hidden.update(h for h in lanes if not _target_visible(h, pools, mcp))
    return Access(projects, allowed - hidden, (allowed | pool_hosts | lanes | ephs) - hidden, hidden)


def need_project(who: Ident, pid: str, new_ok: bool = False) -> None:
    """要动项目 pid：不是主人抛 Denied(403)。new_ok：还没登记的也放（第一次推就登记，主人是推的人）。"""
    if can_write_project(who, pid) or (new_ok and PJ.ID_RE.fullmatch(pid or "") and not PJ.cfg_file(pid).is_file()):
        return
    raise Denied(403, f"项目 {pid} 不是你的：只有项目主人能修改（要接手找管理员在项目「管理」里换主人）")


def need_room(who: Ident, pid: str) -> None:
    """普通用户第一次推、要登记新项目 pid 时：名下（projects.owner 是他）已有 USER_PROJECTS 个（含已归档的：登记目录与看板缓存还占着）抛 Denied(409)。
    已登记的、管理员不核。调用方持 projects._reg_locked（put_config 的 check_owner），数与登记之间别人加不进来。"""
    if who.role == "admin" or PJ.cfg_file(pid).is_file():
        return
    users = _read()["users"]
    n = sum(owner_of(p, users) == who.name for p in PJ.registered())
    if n >= USER_PROJECTS:
        raise Denied(409, f"你名下已有 {n} 个项目（含已归档的，上限 {USER_PROJECTS} 个）：用不着的先归档，再找管理员永久删除，或请管理员登记")


def need_host(who: Ident, hid: str, *, write: bool = False) -> None:
    if write and who.role == "admin" and hid != DOMAIN:
        need_host_manage(who, hid)
    if not may_host(who, hid):
        if who.role == "admin":
            raise Denied(403, f"主机 {hid} 是他人的个人私有主机，仅归机主本人独占使用")
        raise Denied(403, f"主机 {hid} 没开给你用：找管理员在「人员与账号」里给你开（主机清单这台的 users）")


USER_EXT_HOSTS = 3      # 普通用户名下私有外部主机的数量上限（#114，防刷爆采集线程）


def is_external_host(h: Mapping[str, Any] | None) -> bool:
    """是否属于可经外部主机接口管理的非 SCM / 非借用 / 非自动接入组员主机（唯一判定）。"""
    if not h or h.get("borrow") or h.get("platform_job") or h.get("platform") or h.get("platform_pool") or h.get("platform_holder"):
        return False
    return CP.external_host_caps(CP.host_caps(h))


def can_share_public_host(h: Mapping[str, Any]) -> bool:
    """公共独立机须支持团队授权且可经外部主机接口管理。"""
    return is_public_standalone(h) and share_host(h) and not h.get("returned") and is_external_host(h)


def can_manage_host(who: Ident | None, h: Mapping[str, Any] | None) -> bool:
    """主机管理权唯一判定（管理权与使用权彻底解耦，#481）：
    - 临时 Agent 主机须能写全部在用项目，绑定池时还须是池主；
    - 个人主机（is_personal_host，含已共享的个人独立机与 member_auto）：严格仅机主本人（host_owner == who.name）可管理，
      即便管理员被机主显式列入 users 白名单也一律无管理权；
    - 非个人主机（公共固定独立机、集群机、借用机）：仅管理员可管理。"""
    if who is None:
        return True
    if h is not None and CP.host_caps(h).source == "ephemeral":
        pool = h.get("colab_pool") or h.get("personal_pool")
        if pool and not can_manage_pool(who, pool):
            return False
        if not _ephemeral_member(who, h):
            return False
        bound = ephemeral_projects(h)
        return bool(bound) and all(can_write_project(who, pid) for pid in bound)
    if is_personal_host(h):
        return _is(host_owner(h), who.name)
    return who.role == "admin"


def host_permissions(who: Ident, h: Mapping[str, Any]) -> dict:
    from . import colabpool as CLP
    owner = host_owner(h)
    if pool := h.get("colab_pool") or h.get("personal_pool"):
        owner = CLP.colab_pool_owner(pool)
    elif CP.host_caps(h).source == "ephemeral" and h.get("project"):
        owner = owner_of(h["project"])
    return management_fields(owner, can_manage_host(who, h))


def is_non_owner_personal(who: Ident | str | None, h: Mapping[str, Any] | None) -> bool:
    """who 是否为某台个人主机的非机主使用者（含被共享普通成员与被共享管理员，唯一判定，#481）。
    接受 Ident 或账号名字符串；who 为空或 h 非个人主机时返回 False。"""
    if who is None or h is None or not is_personal_host(h):
        return False
    if isinstance(who, str):
        name = who.strip()
        return bool(name) and not _is(host_owner(h), name)
    return not can_manage_host(who, h)


def can_host_project(who: Ident | None, h: Mapping[str, Any] | None, pid: str, *, own_projs: set[str] | None = None) -> bool:
    """who 在主机 h 上是否允许操作项目 pid（唯一判定，#481）：
    - 临时 Agent 主机（source == 'ephemeral'）：仅允许操作绑定项目，拼卡时仅限有项目写权的槽位；
    - 非个人主机、who 为 None 或 who 为该机机主本人：返回 True；
    - who 为该个人主机的非机主使用者（含被共享管理员）：仅当 pid 归属 who 本人项目（管理员为 admin_projects，普通用户为 access.projects）返回 True。"""
    if h is not None and CP.host_caps(h).source == "ephemeral":
        return bool(pid) and str(pid) in ephemeral_projects(h, who=who)
    if who is None or not is_non_owner_personal(who, h):
        return True
    allowed = own_projs if own_projs is not None else (admin_projects(who) if who.role == "admin" else access(who).projects)
    return bool(pid) and pid in allowed


def need_host_project(who: Ident | None, hid: str, pid: str, *, host_cfg: dict | None = None,
                      own_projs: set[str] | None = None,
                      msg: str = "在他人共享的个人主机上只能操作你自己名下的项目") -> None:
    """在他人共享的个人主机或临时主机上，强制要求操作对象 pid 归属合法项目（复用 can_host_project，唯一实现，#481/#739）。
    非个人常驻主机或机主本人不额外限制。"""
    if who is None:
        return
    h = host_cfg if host_cfg is not None else next((x for x in user_hosts() if str(x.get("id")) == str(hid)), None)
    if h is None:
        from . import ephemeral as EP
        h = EP.active_agent_host(str(hid))
    if not can_host_project(who, h, pid, own_projs=own_projs):
        if h is not None and CP.host_caps(h).source == "ephemeral":
            raise Denied(403, f"临时主机 {hid} 仅允许操作已绑定且有权限的项目")
        raise Denied(403, msg)


def need_host_manage(who: Ident, hid: str) -> None:
    """要求 who 对主机 hid 拥有管理权（worker start/stop/limit、整机 drain/undrain、host return/restore 共用，#481/#739）：
    临时 Agent 主机复核全部槽位和池归属；个人主机严格仅放行 owner 本人（含被共享管理员在内一律 403）；非个人主机仅放行管理员。"""
    from . import colabpool as CLP
    hid = hid.strip()
    if CLP.is_colab_pool_entry(hid):
        pool_id, _ = CLP.split_colab_target(hid)
        need_pool_manage(who, pool_id)
        return
    if is_entry(hid):
        try:
            pool = resolve_pool(hid, who=who)
        except ConfigError as exc:
            raise Denied(400, str(exc)) from exc
        if pool:
            need_pool_manage(who, pool)
        return
    raw = next((h for h in user_hosts() if str(h.get("id")) == str(hid)), None)
    if raw is None:
        from . import ephemeral as EP
        eph = EP.active_agent_host(str(hid))
        if eph is not None:
            if not can_manage_host(who, eph):
                raise Denied(403, f"临时主机 {hid} 不属于你的项目，无权管理")
            return
        if who.role != "admin":
            raise Denied(403, f"主机 {hid} 不属于你管理")
        return
    if not can_manage_host(who, raw):
        if is_personal_host(raw):
            raise Denied(403, f"主机 {hid} 是他人的个人主机，仅归机主本人独占管理")
        raise Denied(403, f"主机 {hid} 仅限管理员管理")


def need_external_host(who: Ident, hid: str) -> dict:
    """外部主机改、删、测、换钥的对象鉴权（唯一实现，#114/#479/#481）：
    普通用户仅可管理本人名下（host_owner == who.name）的外部主机（越权或不存在统一 403，不暴露他人主机名）；
    管理员仅可管理公共外部主机（owner 为空）或本人名下外部主机，他人个人独立主机（即便已共享给该管理员）一律 403，
    且不可经外部机接口改删 SCM 平台或借用主机。返回补全后的主机配置字典。"""
    from .config import host_defaults
    raw = next((h for h in user_hosts() if str(h.get("id")) == str(hid)), None)
    if who.role != "admin":
        if not raw or not is_external_host(raw) or not can_manage_host(who, raw):
            raise Denied(403, "只能管理你自己名下的外部主机")
        return host_defaults(raw)
    if not raw:
        raise Denied(404, f"主机清单里没有主机 {hid}")
    if not can_manage_host(who, raw):
        raise Denied(403, f"主机 {hid} 是他人的个人主机，仅归机主本人独占管理")
    if not is_external_host(raw):
        raise Denied(409, f"{hid} 不是独立外部主机（属于集群或借用主机），不能经外部主机接口修改或删除")
    return host_defaults(raw)


def pause_ok(who: Ident, pid: str, host: str | None = None, snap: dict | None = None) -> bool:
    """能不能加、改或撤项目 pid 的暂停：管理员都能；普通用户只能动自己下的，已有别人下的（管理员、没记是谁的）还没到期的暂停时不能，
    免得重下一次把管理员的暂停改成自己的再撤（#16）。项目是不是他的另由 need_project 核。
    host 为空：项目级的（主机清单 [sched.pause]、[sched.pause_by]；调用方持 HOSTS_LOCK，判断与写入之间别人改不了）。
    host 给了：只在那台单独下的（--host，那台的 overrides.json，#27），按全局快照 snap（缺省现读）里那台 worker 状态的 overrides 认（projects.host_ovr）；
    快照可能晚一轮、读不到的当没有，所以普通用户写那台时另带 expect_by，worker 在锁里再核一次现状。归档挑撤哪些也只经它。"""
    if who.role == "admin":
        return True
    if host is None:
        return pid not in (sched().get("pause") or {}) or _is(pause_by().get(pid), who.name)
    return all(_is(by, who.name) for h, kind, by in PJ.host_ovr(pid, snapshot() if snap is None else snap) if h == host and kind == "pause")


def need_pause(who: Ident, pid: str, host: str | None = None, snap: dict | None = None) -> None:
    """pause_ok 不过就抛 Denied(403)：页面调度卡、命令行 pause / resume（带不带 --host）都经它。"""
    if not pause_ok(who, pid, host, snap):
        where = "" if host is None else f"在 {host} 上单独下"
        raise Denied(403, f"{pid} {where}的暂停不是你下的（管理员或之前的主人下的）：恢复、改到期都找管理员")


def _nrm(root: str) -> str:
    return norm_path(root)


def reg_projects(snap: dict, root: str, jobs: str, host: str | None = None, *, home: str | None = None) -> set:
    """未给共享域时按主机查登记。给了共享域时同时检查本机和同盘登记，旧登记缺域信息也参与检查。"""
    shared = CP.norm_shared_home_path(home)
    # 共享入口（如 domain）可在不同盘上同名，只有实机能凭主机名认定本机登记。
    physical = host is not None and not is_entry(host)
    projects = set()
    from . import joint
    rows = joint.reg_rows(snap) if shared or host in (None, DOMAIN) else snap.get("regs") or []
    for reg in rows:
        same_host = reg.get("host") == host
        if shared:
            same_disk = not reg.get("standalone") and CP.norm_shared_home_path(reg.get("home")) in (None, shared)
            if not (physical and same_host or same_disk):
                continue
        elif host is not None and not same_host:
            continue
        projects.update(q.get("project") for q in reg.get("queues") or [] if same_list(q, root, jobs))
    return projects


def conflicting_projects(snap: dict, root: str, jobs: str, pid: str, *, host: str | None, home: str | None, standalone: bool) -> set:
    """独立机只查本机。共享目标缺少目录时保留全局冲突检查。"""
    if standalone:
        return reg_projects(snap, root, jobs, host) - {pid}
    return reg_projects(snap, root, jobs, host if home else None, home=home) - {pid}


def need_list(who: Ident, root: str, jobs: str, pid: str, snap: dict | None = None, *, host: str, pool_cfg: dict | None = None) -> None:
    """登记与搬移前按目标文件系统检查清单归属，冲突信息不暴露另一项目名。"""
    from . import ephemeral as EP, pool as PO

    if is_win_relative(jobs):
        raise Denied(400, "清单文件 JOBS 不能依赖当前盘符或盘内当前目录")
    if not is_abs_path(root):
        raise Denied(400, "清单目录 ROOT 要用绝对路径")
    snap = snapshot() if snap is None else snap
    local = False
    if host == DOMAIN:
        try:
            home = PO.domain_home(pid, new=True, root=root, jobs=jobs, snap=snap)
        except ConfigError as e:
            raise Denied(409, str(e)) from e
    elif is_entry(host):
        home = (pool_cfg or resolve_pool(host, who=who) or {}).get("worker_home")
    else:
        cfg = next((h for h in all_hosts() if h["id"] == host), None) or EP.active_agent_host(host)
        local = bool(cfg and CP.host_caps(cfg).home[0] != "shared")
        home = cfg.get("worker_home") if cfg else None
    other = conflicting_projects(snap, root, jobs, pid, host=host, home=home, standalone=local)
    if other:
        raise Denied(403, f"{_nrm(root)}/{_nrm(jobs)} 已登记在别的项目名下：换一条清单，或找管理员")


def need_reg(who: Ident, hid: str, root: str, jobs: str, pid: str | None = None, snap: dict | None = None) -> str | None:
    """worker rm、移除与搬走登记（普通用户）：看板上 hid 这台的这条登记要属于他的项目（pid 给了还要正是 pid）；看板还没看到的拒绝，下一轮采集后再试。"""
    ps = reg_projects(snapshot() if snap is None else snap, root, jobs, hid)
    if not ps:
        raise Denied(403, f"看板上 {hid} 还没有 {_nrm(root)}/{_nrm(jobs)} 这条登记（刚登记的等下一轮采集，约 1 分钟后再试）")
    if len(ps) != 1 or (pid and ps != {pid}) or not all(p and can_write_project(who, p) for p in ps):
        raise Denied(403, f"{hid} 上的 {_nrm(root)}/{_nrm(jobs)} 登记归属不一致或不属于你的项目")
    return next(iter(ps))


# ---------- 视角投影与记录隔离（#160、#167、#442、#479） ----------
def _event_projects(e: dict) -> list[str]:
    """提取一条记录携带的全部非空项目归属（project、schedule_project、projects 及 override.guest 目标列表），供 _related 与 visible 共用。"""
    ps = [p for p in [e.get("project"), schedule_project(e), *(e.get("projects") or [])] if p]
    if e.get("kind") == "override" and e.get("okind") == "guest":
        gt = e.get("target")
        if isinstance(gt, str) and gt.strip():
            ps.extend(x.strip() for x in gt.split(",") if x.strip())
    return ps


def _event_hosts(e: dict) -> set[str]:
    """单机记录和批量记录共用，涉及隐藏主机时整条过滤。"""
    return {str(h) for h in (e.get("host"), *(e.get("hosts") or [])) if h}


def _host_colab_pool_allowed(h: Mapping[str, Any], mcp: set[str], *, hc: CP.HostCaps | None = None) -> bool:
    """判断物理/虚拟主机条目是否允许当前查看者看见（携带 colab_pool 或 tenancy='colab_pool' 须实时命中 mcp，复用 CLP.target_allowed，R1 P1-1/R4 P1-1）。"""
    from . import colabpool as CLP
    cp = h.get("colab_pool")
    hid = str(h.get("id") or "")
    if isinstance(cp, str) and cp.strip():
        return CLP.is_colab_pool_id(cp) and CLP.target_allowed(cp, mcp)
    if CLP.is_colab_pool_entry(hid):
        return CLP.is_colab_pool_id(hid) and CLP.target_allowed(hid, mcp)
    caps = hc if hc is not None else CP.caps_of_entry(h)
    if caps.tenancy == "colab_pool":
        return False
    return True


def _related(e: dict, acc: Access, *, my_colab_pools: set[str] | None = None) -> bool:
    """一条记录与普通用户有没有关系（先排除隐藏主机与未授权 Colab 池，再按归属判断）：
    - 共有池事件（kind=pool）严格按 project 归属本人项目过滤，绝不经池主机泄露他人迁移；
    - 凡带有非空项目归属的记录，必须全部命中 acc.projects 才放行，严禁仅凭 host in acc.hosts 放行他人项目事件（#442）；
    - 无项目归属的纯主机事件（如 host_down/host_up/container_new/gate 等）继续按 host/hosts 命中 acc.hosts 放行。"""
    hs = _event_hosts(e)
    if not acc.hidden.isdisjoint(hs):
        return False
    if my_colab_pools is not None:
        from . import colabpool as CLP
        if any(not CLP.target_allowed(h, my_colab_pools) for h in hs):
            return False
    if e.get("kind") == "pool" and e.get("project") not in acc.projects:
        return False
    ps = _event_projects(e)
    if ps:
        return all(p in acc.projects for p in ps)
    return not acc.hosts.isdisjoint(hs)


def _host_visibility(
    who: Ident,
    snap: dict | None,
    projects: set[str],
    *,
    configured: list[dict] | None = None,
    my_colab_pools: set[str] | None = None,
) -> tuple[set[str], set[str]]:
    """一次遍历返回隐藏主机与可见临时机。共享名单只从当前配置读取；
    临时机须命中本人在用项目或为本人池中已绑定项目的卡，且绑定了 Colab 池（或 tenancy='colab_pool'）的主机必须同时满足实时池成员资格（R1 P1-1）。"""
    from . import colabpool as CLP
    if configured is None:
        try:
            configured = user_hosts()
        except ConfigError:
            configured = []
    mcp = my_colab_pools if my_colab_pools is not None else CLP.user_pool_ids(who)
    by_id = {str(h["id"]): h for h in configured if h.get("id")}
    hidden = {hid for hid, cfg in by_id.items() if is_other_private_host(cfg, who)}
    ephs: set[str] = set()
    for h in (snap or {}).get("hosts") or []:
        if not isinstance(h, dict) or not h.get("id"):
            continue
        hid = str(h["id"])
        hc = CP.caps_of_entry(h)
        if not _host_colab_pool_allowed(h, mcp, hc=hc):
            hidden.add(hid)
            continue
        # 虚拟池只核实时成员资格，项目绑定仅适用于实体卡。
        if CLP.is_colab_pool_id(hid) and h.get("colab_pool") == hid:
            continue
        if hc.source == "ephemeral":
            # 池主可只读查看供给的在线卡，项目明细与操作权限仍单独校验。
            bound = ephemeral_projects(h)
            if bound & projects or (bound and h.get("colab_pool") and CLP.is_owner(h["colab_pool"], who)):
                ephs.add(hid)
            else:
                hidden.add(hid)
        elif hid not in by_id and is_other_private_host(h, who):
            hidden.add(hid)
    return hidden, ephs


def _wait_summary(reason, *, dependency=False):
    """worker 会把屏障和跨项目依赖直接拼入原因。仅展示对应状态，不能从文案反推对方任务。"""
    if isinstance(reason, str):
        if "让位：" in reason:
            return WAIT_STATE_MAP["fair"]["why"]
        if "/" in reason and (dependency or "等的 " in reason or "依赖" in reason or "等 " in reason):
            return WAIT_STATE_MAP["dep"]["why"]
    return None


_SECRET_FIELDS = frozenset({
    "password", "passwd", "pw", "secret", "token", "api_key", "private_key", "ssh_key", "webhook",
    "webhook_url", "oauth", "credentials", "authorization", "cookie", "push_key", "push_url",
})
_SECRET_TEXT = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\b(?:lm|lmcp|lma)_[\w-]{32,}|\bGOCSPX-[\w-]+|\bBearer\s+[\w.~+/=-]+"
    r"|(?:\b[\w-]{0,48}(?:password|passwd|api[_-]?key|token|secret|webhook(?:_url)?)['\"]?\s*[:=]\s*|"
    r"--(?:password|api-key|token|secret|webhook)\s+)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)", re.I | re.S)


_T = TypeVar("_T")


def observation(value: _T) -> _T:
    """输出前清理凭据。只复制有变动的分支，不改写共享快照与原始事件。"""
    if isinstance(value, str):
        if len(value) < 6 or not any(c in value for c in ("=", ":", "-", " ", "_", "\t")):
            return value
        return cast(_T, _SECRET_TEXT.sub("[已隐藏]", value))
    if isinstance(value, dict):
        result: dict = value
        for key, item in value.items():
            field = str(key).lower().replace("-", "_")
            remove = (field in _SECRET_FIELDS or field.endswith(("_token", "_secret", "_private_key", "_webhook"))) and isinstance(item, str)
            if field == "provider_state" and isinstance(item, dict) and "grab" in item:
                # 调度内部记录可能含待启动命令。观测只取已按提交者投影的卡和任务。
                cleaned = observation({k: v for k, v in item.items() if k != "grab"})
            else:
                cleaned = None if remove else observation(item)
            if remove or cleaned is not item:
                if result is value:
                    result = value.copy()
                if remove:
                    del result[key]
                else:
                    result[key] = cleaned
        return cast(_T, result)
    if isinstance(value, (list, tuple)):
        rows: list | None = None
        for i, item in enumerate(value):
            cleaned = observation(item)
            if cleaned is not item:
                if rows is None:
                    rows = list(value)
                rows[i] = cleaned
        if rows is not None:
            return cast(_T, tuple(rows) if isinstance(value, tuple) else rows)
    return value


def event_view(who: Ident):
    """先用 visible 筛选，再对普通用户隐藏原始详情、推送审计内容和跨项目等待文案。"""
    def public_event(e):
        if e.get("kind") == "project_maintenance":
            e = {k: v for k, v in e.items() if k != "owner_uid"}
        return observation(e)

    if who is None or who.role == "admin":
        return public_event

    def project(e):
        if e.get("kind") in ("notify", "session_notify"):
            # 个人收件回执只保留投递状态。审计原文、失败详情及内部关联标识仅管理员可查。
            receipt = {k: e[k] for k in ("kind", "to", "t", "category", "result", "reason_code",
                                         "reason_cat", "channel", "severity", "count") if k in e}
            return {**receipt, "msg": "个人推送回执"}
        # worker.note_waits 把同一条带有屏障项目和任务名的原因同时写到 msg 和 why。
        if e.get("kind") in ("wait", "dep"):
            why = _wait_summary(e.get("why") or e.get("msg"), dependency=True)
            if why:
                return {**{k: v for k, v in e.items() if k != "detail"}, "msg": why, "why": why}
        return {k: v for k, v in e.items() if k != "detail"} if e.get("kind") in RAW_DETAIL_KINDS else e
    return lambda e: public_event(project(e))


# visible 给出的筛选只读记录的这几个字段（records 的分类计数按它们的投影分组、每个投影只筛一次，#639）；筛选要读新字段时一并加进来
SEE_FIELDS = DB.SEE_FIELDS


def _event_pool_allowed(e: dict, colab_pools: set[str] | None, pools: dict | None = None) -> bool:
    """主机复用或离线后，仍按事件记录的池归属检查成员资格。"""
    from . import colabpool as CLP
    if not CLP.target_allowed(e.get("colab_pool"), colab_pools):
        return False
    pid = e.get("pool_id")
    if not pid or CLP.is_colab_pool_entry(pid):
        return CLP.target_allowed(pid, colab_pools)
    return pools is None or pid in pools


def _admin_event_filter(adm_projs: set[str], hidden: set[str], *, my_colab_pools: set[str] | None = None, private_pools=()):
    """管理员默认范围按资源归属筛选，运维事件同样检查关联对象。"""
    def _see_admin(e: dict) -> bool:
        k = e.get("kind")
        ehs = _event_hosts(e)
        if not hidden.isdisjoint(ehs) or not _event_pool_allowed(e, my_colab_pools):
            return False
        if my_colab_pools is not None:
            from . import colabpool as CLP
            if any(not CLP.target_allowed(h, my_colab_pools) for h in ehs):
                return False
        if e.get("pool_id") in private_pools or any(pool_id_of(h) in private_pools for h in ehs if is_pool_id(h)):
            return False
        if k == "pool":
            return e.get("project") in adm_projs
        ps = _event_projects(e)
        if ps:
            return all(p in adm_projs for p in ps)
        return True
    _see_admin.fields = SEE_FIELDS
    return _see_admin


def can_see_report(who: Ident, e: Mapping[str, Any]) -> bool:
    """查看者 who 是否有权查看问题报告事件 e（唯一实现，visible 与 view 共用，#1186）：
    管理员可见全部问题报告；普通用户仅可见本人提交（reporter == who.name）。"""
    return who.role == "admin" or e.get("reporter") == who.name


def visible(who: Ident, acc: Access | None = None, *, project_id: str | None = None):
    """给 records(see=…) 的筛选（#167、#379、#479、#812、#939）：
    - 普通用户看不到平台操作、保活、借用、共享盘、账号、hostcheck/maint/server/report_triage、组内服务器掉线恢复及带 who 的记录；
      问题报告（report）仅看本人提交；推送审计（notify / session_notify）严格仅看推给本人（to == who.name，大小写不敏感）；
      其余仅留与本人主机或项目有关的（_related）。
    - 管理员默认按资源归属过滤，包括关联项目的推送审计。全景可读全部，单项目排障保留相关项目与无项目归属的事件。"""
    from . import colabpool as CLP
    mcp = CLP.user_pool_ids(who)
    if who.role == "admin":
        if full_view(who) and not project_id:
            return lambda e: True
        if project_id:
            return lambda e: not _event_projects(e) or project_id in _event_projects(e)
        adm_projs = admin_projects(who)
        hidden, _ = _host_visibility(who, snapshot(), adm_projs, my_colab_pools=mcp)
        from . import config as CF
        private = {pid for pid, p in CF.pools().items() if not can_manage_pool(who, p)}
        return _admin_event_filter(adm_projs, hidden, my_colab_pools=mcp, private_pools=private)
    acc = acc or access(who)
    me_low = who.name.lower()
    pools = _visible_pools(who)

    uid = current_uid(who.name)

    def _see(e: dict) -> bool:
        k = e.get("kind")
        if k == "project_maintenance":
            return bool(uid and e.get("owner_uid") == uid and e.get("owner") == who.name and e.get("project") in acc.projects)
        if any(h in acc.hidden or not _target_visible(h, pools, mcp) for h in _event_hosts(e)):
            return False
        if not _event_pool_allowed(e, mcp, pools):
            return False
        if k == "report":
            return can_see_report(who, e)
        if k in ("notify", "session_notify"):
            to_u = e.get("to")
            return isinstance(to_u, str) and to_u.lower() == me_low
        return not (cat_of(k) in FLEET_CATS or str(k or "").startswith("fleet_")
                    or k in ("account", "hostcheck", "maint", "server", "report_triage") or e.get("who")) and _related(e, acc, my_colab_pools=mcp)
    _see.fields = SEE_FIELDS
    return _see


def record_filter(who: Ident, host: str | None, project: str | None):
    """记录行和分类计数共用。按主机查询时由 records 再作精确匹配。"""
    see = visible(read_viewer(who, "all") if host or project else who)
    if not project:
        return see

    def matches(event: dict) -> bool:
        return project in _event_projects(event) and see(event)
    matches.fields = SEE_FIELDS
    return matches


def project_events_view(who: Ident, ev: dict, snap: dict, project_hosts: list[dict], *,
                        project_id: str | None = None) -> dict:
    """项目快照可能早于撤权。按当前查看者同时筛选主机分组、跨机记录和占用，再计算配色。"""
    # 归属证据优先取当前配置与全局快照，已消失的主机再查项目快照。
    hosts = {h["id"]: h for h in project_hosts}
    hosts.update((h["id"], h) for h in snap.get("hosts") or [] if h.get("id"))
    scope_snap = {**snap, "hosts": list(hosts.values())}
    if project_id and who.role == "admin":
        who = read_viewer(who, "all")
    own, vis_hosts, allowed, acc, hidden = _view_scope(who, scope_snap)
    if acc is None:
        from . import colabpool as CLP
        keep: bool | set[str] = _admin_detail_hosts(who, scope_snap, vis_hosts)
        if project_id:
            see = visible(who, project_id=project_id)
            allowed = allowed | set(ev["events"])
        else:
            see = _admin_event_filter(own, hidden, my_colab_pools=CLP.user_pool_ids(who))
    else:
        keep = False
        see = visible(who, acc)
    project_row = event_view(who)
    events = {}
    for hid, rows in ev["events"].items():
        if hid in allowed:
            events[hid] = [project_row(e) for e in rows if see(e) and (full_view(who) or _event_hosts(e) <= allowed)]
        elif not snap.get("hosts") and hid not in hidden:
            # 首次采集前仅能显示项目级暂停、优先，不能由旧项目快照授予主机权限。
            glob = [project_row(e) for e in rows if e.get("glob") and not _event_hosts(e) and see(e)]
            if glob:
                events[hid] = glob
    global_events = [
        project_row(e) for e in (ev.get("global_events") or ())
        if e.get("glob") and not _event_hosts(e) and see(e)
    ]
    raw = {h: rows for h, rows in (ev.get("occ") or {}).items() if h in allowed}
    occ = (clean_occ(raw, own, keep_others=keep) if acc is None else
           _overview_occ({**scope_snap, "occ": raw}, own, allowed, None, pools=_visible_pools(who)))
    color_projs = set(own)
    if acc is None:
        color_projs.update(str(r["p"]) for rows in occ.values() for r in rows if r.get("p"))
    vis_people: set[str] = set()
    _collect_occ_people(occ, vis_people)
    out = {"events": events, "occ": occ,
           "colors": {k: v for k, v in (ev.get("colors") or {}).items() if k in color_projs},
           "person_colors": _build_person_colors(snap, vis_people)}
    if global_events:
        out["global_events"] = global_events
    return out


# 普通用户的全局快照只取这些（#17、#211）：VIEW_KEYS 原样给，下面 view 里再按 access 与本人绑定过滤几项；不在白名单里的（以后新加的字段也一样）不给。
VIEW_KEYS = ("generated", "lan", "event_kinds")
# 共享盘白名单统一定义在 disk.py（VIEW_DISK、VIEW_DISK_ALERTS、disk.person_storage），这里保留同名导出
VIEW_DISK = DK.VIEW_DISK
VIEW_DISK_ALERTS = DK.VIEW_DISK_ALERTS
# 本人持有服务器的字段白名单（#211、#224）：剥离 lease_cut、using、reserve、known_hosts 等平台/借用内部字段
SELF_FLEET_KEYS = ("id", "platform_fault", "platform_stopped", "holder", "job", "label", "ssh", "port", "pool", "public", "mine",
                   "last", "error", "down", "fails", "since", "started",
                   "lease_end", "last_job", "state", "lw",
                   "strip", "h0", "idle_h", "s7", "s30", "guard", "manage")
SELF_BORROW_KEYS = ("since", "until", "returning", "returned", "by")
STANDBY_SAY = "这台看板服务是备用：页面上的数据可能不是最新的，要动东西到主看板做"


_COMMON_WORK_DIRS = frozenset({"envs", "datasets", "weights", "archive", "labmon"})
_ANON_USE_KEYS = ("vram", "vram_peak", "vram_card_peak", "ram", "ram_peak", "cores", "cores_peak", "nproc")
_WORK_DISK_SUMMARY_KEYS = ("root", "total", "free", "used", "work_b", "warn_gb", "stop_gb", "quota_gb",
                           "low", "quota_warn", "disk_gate", "pending", "t")


def _clean_with(items: list | None, own_names: set[str]) -> list:
    """脱敏 with_gpu / with_host 列表：保留本人任务名与系统固定文案，其余（他人任务名）统一替换为「他人任务」并保序去重。"""
    out: list = []
    for x in items or []:
        if not isinstance(x, str):
            continue
        if x in own_names or x == "GPU 保活" or x.startswith(("labmon 之外", "外部（")):
            v = x
        else:
            v = "他人任务"
        if v not in out:
            out.append(v)
    return out


def job_is_hold(j: dict) -> bool:
    """按唯一占位口径读取在跑/外部任务是否占位（users / pool / collect 共用）：
    显式 hold 键严格保留（如 hold=False），仅缺键时回退 worker.pure.is_hold。"""
    return bool(j["hold"]) if "hold" in j else is_hold(j.get("name"))


def norm_job_hold(j: dict) -> dict:
    """为在跑/外部任务补齐规范化布尔 hold 字段（无变更时原样返回，绝不原地修改共享快照）。"""
    if "hold" in j and isinstance(j["hold"], bool):
        return j
    return {**j, "hold": job_is_hold(j)}


class _RunTimes:
    """从未裁剪的单机快照一次解析。时间线用项目、任务和起跑时刻，车道优先匹配清单。"""

    def __init__(self, st: dict):
        # 与 home.js 的两处 find 同序，首个同名 run 即使无 t1 也不跳到下一个。
        plan, durations = {}, {}
        forecast = st.get("plan")
        for lane in (forecast.get("lanes") or ()) if isinstance(forecast, dict) else ():
            if not isinstance(lane, dict):
                continue
            for job in lane.get("jobs") or ():
                if isinstance(job, dict) and job.get("run"):
                    plan.setdefault(job.get("name"), _rel_t1(job))
        for q in st.get("queues") or ():
            if isinstance(q, dict):
                durations.setdefault((q.get("root"), q.get("jobs")), q.get("dur"))
        self.jobs = {}
        self.lanes = {}
        self.starts = {}
        self.unique = {}
        for key in ("running", "external"):
            for j in st.get(key) or ():
                if not isinstance(j, dict):
                    continue
                eta = self._eta(j, plan, durations)
                self.jobs[id(j)] = eta
                pn = (j.get("project"), j.get("name"))
                self.lanes[(*pn, j.get("root"), j.get("queue"))] = eta
                self.starts[(*pn, j.get("t0"))] = eta
                self.unique[pn] = None if pn in self.unique else eta

    @staticmethod
    def _eta(j: dict, plan: dict, durations: dict) -> float | None:
        """与 home.js etaOf 同口径，脱敏前计算，不让准备、收尾或宽限阶段回落到静态估时。"""
        from . import ephemeral as EP, pool as PO, renew as RN
        phase = j.get("ephemeral_phase") or j.get("phase")
        phase = phase.strip().lower() if isinstance(phase, str) else None
        if phase and not EP.is_running_phase(phase) and (j.get("ephemeral_phase") or phase in EP.PHASE_SET):
            return None
        prog = RN.eta_of(j) if isinstance(j.get("prog"), dict) else None
        for ts in (prog, plan.get(j.get("name"))):
            if ts is not None and _fin(ts) and ts > 0:
                return ts
        return PO._duration_eta(j, durations.get((j.get("root"), j.get("queue"))), 0) if j.get("t0") else None

    def plan(self, ln: dict, job: dict):
        pn = (ln.get("project"), job.get("name"))
        return self.lanes.get((*pn, ln.get("root"), ln.get("queue")), self.unique.get(pn, job.get("t1")))

    def occ(self, row: dict):
        pn = (row.get("p"), row.get("n"))
        return self.starts.get((*pn, row.get("t0")), self.unique.get(pn, row.get("t1")))


def _norm_prog_num(v: int | float) -> int | float:
    """规范化进度纯数值：整数保持 int，有限小数保留合理精度，绝不透出字符串或布尔。"""
    if type(v) is int:
        return v
    fv = float(v)
    return int(fv) if fv.is_integer() else round(fv, 4)


def _anon_job(j: dict, person=None, eta=None) -> dict:
    """将非本人项目的 running/external 条目脱敏为匿名资源占位（#442/#1187/#1235）：
    保留卡位、资源用量、记账（含显存让出时刻 vrel）、起跑时刻、纯数值进度（prog_steps/prog_pct）与独占/占位标记，
    彻底剥离 project/name/root/queue/cmd/log/tail/link/pid 与 prog 文本/单位等明细。"""
    u = j["use"] if isinstance(j.get("use"), dict) else {}
    clean_u = {k: u[k] for k in _ANON_USE_KEYS if _fin(u.get(k))}
    gpus = list(j.get("gpus") or [])
    vb = u.get("vram_by")
    if isinstance(vb, dict) and vb:
        clean_vb = {str(k): v for k, v in vb.items() if k in gpus and _fin(v)}
        if clean_vb:
            clean_u["vram_by"] = clean_vb
    out = {
        "other": True, "person": person,
        "kind": j.get("kind", "queue"),
        "project": None,
        "name": None,
        "gpus": gpus,
        "gpu_n": j.get("gpu_n") if j.get("gpu_n") is not None else len(gpus),
        "t0": j.get("t0"),
        "hold": job_is_hold(j),
        "excl": j.get("excl"),
        "use": clean_u,
        "acct": {k: v for k, v in j["acct"].items() if k in ("ram", "cpu", "vram") and _fin(v)} if isinstance(j.get("acct"), dict) else None,
        "vrel": j.get("vrel"),                # 显存已让出的时刻（#582）：只是时刻，不带任务明细
    }
    if eta is not None:
        out["t1"] = eta
    progress = j["prog"].get("progress") if isinstance(j.get("prog"), dict) else None
    if isinstance(progress, (list, tuple)) and len(progress) >= 2:
        done, total = progress[:2]
        if _fin(done) and _fin(total) and total > 0:
            out["prog_pct"] = int(min(1, max(0, done / total)) * 100 + 0.5)
            if done >= 0:
                out["prog_steps"] = [_norm_prog_num(done), _norm_prog_num(total)]
    return out


def _clean_own_job(j: dict, own_names: set[str]) -> dict:
    """本人项目运行中任务保留全量字段，补齐规范化布尔 hold 并清洗 use.with_gpu / use.with_host 中的他人任务名。"""
    nj = norm_job_hold(j)
    u = nj.get("use")
    if not isinstance(u, dict) or ("with_gpu" not in u and "with_host" not in u):
        return nj
    nu = dict(u)
    if "with_gpu" in u:
        nu["with_gpu"] = _clean_with(u.get("with_gpu"), own_names)
    if "with_host" in u:
        nu["with_host"] = _clean_with(u.get("with_host"), own_names)
    return {**nj, "use": nu}


def _clean_done_row(r: dict, own_names: set[str]) -> dict:
    """本人项目已完成任务保留全量字段，仅清洗 with_gpu / with_host 中的他人任务名。"""
    if "with_gpu" not in r and "with_host" not in r:
        return r
    nr = dict(r)
    if "with_gpu" in r:
        nr["with_gpu"] = _clean_with(r.get("with_gpu"), own_names)
    if "with_host" in r:
        nr["with_host"] = _clean_with(r.get("with_host"), own_names)
    return nr


def _clean_after(after: list | None, own: set) -> list:
    """脱敏推演 after 列表（[[项目, 任务]]）：非本人前置任务替换为 [None, '他人任务'] 并保序去重，
    供 _clean_host（status.plan.lanes[].jobs[].after）与 clean_occ（本人 occ[].after）共用（#442）。"""
    out: list = []
    for item in after or []:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            v = [item[0], item[1]] if item[0] in own else [None, "他人任务"]
            if item[0] in own and len(item) > 2 and item[2] == "any":
                v.append("any")
        elif isinstance(item, str):
            p = item.split("/", 1)[0] if "/" in item else None
            v = item if p in own else [None, "他人任务"]
        else:
            continue
        if v not in out:
            out.append(v)
    return out


def _clean_dependencies(row: dict, own: set) -> dict:
    out = dict(row)
    for k in ("after", "wait", "deps", "deps_any"):
        if isinstance(row.get(k), (list, tuple)):
            out[k] = _clean_after(row[k], own)
    for k in ("why", "stuck"):
        if summary := _wait_summary(row.get(k), dependency=bool(row.get("dep") or row.get("stuck_dep"))):
            out[k] = summary
    return out


def _clean_plan_lane(ln: dict, own: set, *, people=None, hid=None, vis_hosts=None, vis_pools=None, barriers=None) -> dict:
    """本人项目推演车道清洗每条 job 的 after 字段、eta_reasons 与 eta_hi，防止泄露同机他人任务名或非白名单字段。"""
    out = _clean_dependencies(ln, own)
    if isinstance(out.get("more"), dict) and "extra" in out["more"]:
        out["more"] = {k: v for k, v in out["more"].items() if k != "extra"}
    jobs = ln.get("jobs")
    if isinstance(jobs, list):
        out["jobs"] = [_clean_waiting_row(j, own, people=people, hid=hid, vis_hosts=vis_hosts,
                                          vis_pools=vis_pools, barriers=barriers)
                       if ln.get("joint") or isinstance(j.get("pos"), dict) else _clean_dependencies(j, own)
                       for j in jobs if isinstance(j, dict)]
    if "eta_reasons" in out:
        ers = clean_eta_reasons(out.get("eta_reasons"))
        if ers:
            out["eta_reasons"] = ers
        else:
            out.pop("eta_reasons", None)
    if "eta_hi" in out:
        t1s = [j.get("t1") for j in (jobs if isinstance(jobs, list) else ())
               if isinstance(j, dict) and isinstance(j.get("t1"), (int, float)) and not isinstance(j.get("t1"), bool) and math.isfinite(j["t1"])]
        eh = None if out.get("stuck") else clean_eta_hi(out.get("eta_hi"), max(t1s) if t1s else None)
        if eh is not None:
            out["eta_hi"] = eh
        else:
            out.pop("eta_hi", None)
    return out


def _enrich_waiting_row(w: dict) -> dict:
    """管理员可见等待/排队条目浅拷贝并补齐唯一短状态 state 与所需卡数 gpu_n（不原地修改共享快照）。"""
    out = dict(w)
    if out.get("state") not in WAIT_STATE_MAP:
        out["state"] = wait_state(out)
    if out.get("gpu_n") is None:
        gn = waiting_gpu_n(out)
        if gn is not None:
            out["gpu_n"] = gn
    if isinstance(out.get("pos"), dict):
        out["pos"] = dict(out["pos"])
    return out


def _shared_pool_map(st: dict | None) -> dict[str, str]:
    """从单台主机 status 的 shared_lists / todo 推导共享清单路径 -> 池 id 映射，
    兼容旧版 worker（status.waiting 尚未直接携带 shared 字段）与池外代领借用机去重。"""
    if not isinstance(st, dict):
        return {}
    out: dict[str, str] = {}
    for sl in st.get("shared_lists") or []:
        if isinstance(sl, dict) and sl.get("pool") and sl.get("root") and sl.get("jobs"):
            out[path_key(list_path(sl["root"], sl["jobs"]))] = str(sl["pool"])
    for ln in st.get("todo") or []:
        if isinstance(ln, dict) and ln.get("shared") and ln.get("root") and ln.get("queue"):
            out.setdefault(path_key(list_path(ln["root"], ln["queue"])), str(ln["shared"]))
    return out


def _with_shared_pool(w: dict, sp_map: dict[str, str]) -> dict:
    if w.get("shared") or not sp_map or not w.get("root") or not w.get("queue"):
        return w
    pid = sp_map.get(path_key(list_path(w["root"], w["queue"])))
    if not pid:
        return w
    return {**w, "shared": pid}


_NOFIT_REASON_WHY = {
    "no_host": "全池无匹配卡数主机",
    "drain": "匹配规格的主机维护/排空中",
    "offline": "匹配规格的主机当前离线",
}


def _anon_waiting(w: dict, *, person=None, vis_hosts: set[str] | frozenset[str] | None = None,
                  vis_pools: set[str] | frozenset[str] | None = None) -> dict:
    """将非本人项目的等待/排队条目脱敏为匿名占位（唯一实现，与 _anon_job 同口径，#859/#889）：
    严格白名单仅保留排位/屏障、所需卡数、独占标记、安全通用短状态码、nofit_reason 枚举与短文案、已等起始与预计开跑；
    彻底剥离 project/name/root/queue/cmd/link/est/behind/after/miss/dep/cpu_wait/held/elsewhere/stuck 与原始 why。"""
    st_code = wait_state(w)
    st_meta = WAIT_STATE_MAP.get(st_code) or WAIT_STATE_MAP["other"]
    nofit_reason = w.get("nofit_reason")
    why_safe = _NOFIT_REASON_WHY[nofit_reason] if nofit_reason in _NOFIT_REASON_WHY else st_meta["why"]
    raw_pos = w.get("pos")
    pos_out = None
    if isinstance(raw_pos, dict) and raw_pos.get("n") is not None:
        pos_out = {"n": raw_pos["n"], "barrier": bool(raw_pos.get("barrier"))}
    est_host = w.get("est_host")
    if est_host and vis_hosts is not None and str(est_host) not in vis_hosts:
        est_host = None
    host = w.get("host")
    if host and vis_hosts is not None and str(host) not in vis_hosts:
        host = None
    out: dict = {
        "other": True, "person": person,
        "kind": w.get("kind") or "queue",
        "project": None,
        "name": None,
        "gpu_n": waiting_gpu_n(w),
        "excl": w.get("excl"),
        "state": st_code,
        "why": why_safe,
        "since": w.get("since"),
        "start": w.get("start"),
        "pos": pos_out,
    }
    if nofit_reason in _NOFIT_REASON_WHY:
        out["nofit_reason"] = nofit_reason
    if w.get("joint"):
        out["joint"] = True
        if w.get("joint_status") in ("expected", "shared", "eligible", "nofit", "skipped"):
            out["joint_status"] = w["joint_status"]
    raw_sh = w.get("shared")
    if raw_sh:
        if isinstance(raw_sh, str):
            out["shared"] = raw_sh if (vis_pools is None or raw_sh in vis_pools) else True
        else:
            out["shared"] = True
    if w.get("backlog"):
        out["backlog"] = True
    if host:
        out["host"] = host
    if est_host:
        out["est_host"] = est_host
    if w.get("pool_rank") is not None:
        out["pool_rank"] = w["pool_rank"]
    if w.get("stale"):
        out["stale"] = True
    return out


def _clean_waiting_row(w, own, *, vis_hosts=None, vis_pools=None, people=None, hid=None, pool=None, barriers=None):
    """保留本人等待明细。屏障原文含项目与任务名，只公开阻挡者的人员、卡数和预计放行时刻。"""
    item = _clean_dependencies(_enrich_waiting_row(w), own)
    pos = item.get("pos")
    if isinstance(pos, dict):
        behind = pos.get("behind")
        if isinstance(behind, (list, tuple)) and behind and behind[0] not in own:
            blocker = (barriers or {}).get(tuple(behind[:2]), {})
            pos["behind"] = [None, "他人任务"]
            pos["behind_person"] = people.person(behind[0], hid, blocker.get("shared") or pool) if people else None
            item["why"] = WAIT_STATE_MAP["fair"]["why"]
            if blocker:
                count = waiting_gpu_n(blocker)
                until = blocker["pos"].get("until") or blocker.get("start")
                if count is not None:
                    pos["behind_gpu_n"] = count
                if _fin(until):
                    pos["behind_until"] = until
        if vis_hosts is not None and pos.get("hold_host") not in vis_hosts:
            pos.pop("hold_host", None)
    if vis_hosts is not None:
        if item.get("elsewhere") and item["elsewhere"][0] not in vis_hosts:
            item.pop("elsewhere")
            item["why"] = "等待其他主机上的任务结束"
        for field_name in ("host", "est_host"):
            if item.get(field_name) and item[field_name] not in vis_hosts:
                item[field_name] = None
    return _clean_pool_refs(item, vis_pools)


def _barriers(rows):
    return {(w.get("project"), w.get("name")): w for w in rows
            if isinstance(w.get("pos"), dict) and w["pos"].get("barrier")}


def _waiting_rows(rows, own, people, hid, vis_hosts, vis_pools, *, shared=None, barriers=None):
    """同一主机或同一池内匹配屏障。只有被阻挡者本人的行才附屏障摘要。"""
    if barriers is None:
        barriers = _barriers(rows)
    out = []
    for w in rows:
        pool = shared or w.get("shared")
        if w.get("project") in own:
            out.append(_clean_waiting_row(w, own, vis_hosts=vis_hosts, vis_pools=vis_pools,
                                          people=people, hid=hid, pool=pool, barriers=barriers))
        elif shared or w.get("name") or w.get("other"):
            out.append(_anon_waiting(w, person=people.person(w.get("project"), hid, pool),
                                     vis_hosts=vis_hosts, vis_pools=vis_pools))
    return out


def _anon_plan_lane(ln, person, times):
    """他人车道只留资源时间段。代理车道和未认领积压由池投影，避免重复计入主机。"""
    jobs = []
    for j in ln.get("jobs") or ():
        if not isinstance(j, dict) or pool_backlog(ln, bool(j.get("run"))) or job_is_hold(j):
            continue
        eta = times.plan(ln, j) if j.get("run") else j.get("t1")
        jobs.append({"other": True, "person": person, "run": bool(j.get("run")), "t0": j.get("t0"),
                     "gpus": list(j.get("gpus") or []), **({"t1": eta} if _fin(eta) else {})})
    return {"other": True, "project": None, "person": person, "jobs": jobs} if jobs else None


def _clean_overrides(ovrs: list, own: set, vis_pools=None) -> list:
    """裁剪主机 overrides：保留主机级指令（drain/deadline）与本人 pause/focus；过滤他人 pause/focus；guest 仅留本人项目目标。"""
    from .worker.common import maintenance_override
    out = []
    for o in ovrs:
        if not isinstance(o, dict):
            continue
        k = o.get("kind")
        if maintenance_override(o):
            out.append({"kind": k, "target": "maint", "until": o.get("until"), "at": o.get("at")})
        elif k == "target_pause":
            if _target_visible(o["target"], vis_pools, None):
                out.append(target_pause_view(o, own))
        elif k in ("pause", "focus"):
            if o.get("target") in own:
                out.append(o)
        elif k == "guest":
            no = {fk: fv for fk, fv in o.items() if fk != "by"}
            tgt = no.get("target")
            if isinstance(tgt, str) and tgt.strip():
                kept = [p.strip() for p in tgt.split(",") if p.strip() in own]
                no["target"] = ",".join(kept) if kept else None
            out.append(no)
        else:
            out.append({fk: fv for fk, fv in o.items() if fk != "by"} if o.get("by") and o.get("target") not in own else o)
    return out


def _clean_work_disk(wd: dict, own: set) -> dict:
    """裁剪独立主机本地工作盘：保留总盘/阈值汇总，projects/dirs/reclaimable 仅留本人项目与公共目录。"""
    out = {k: wd[k] for k in _WORK_DISK_SUMMARY_KEYS if k in wd}
    if gate := out.get("disk_gate"):
        out["disk_gate"] = DK.public_disk_gate(gate)
    if isinstance(wd.get("projects"), dict):
        out["projects"] = {k: v for k, v in wd["projects"].items() if k in own}
    if isinstance(wd.get("dirs"), list):
        out["dirs"] = [d for d in wd["dirs"]
                       if isinstance(d, dict) and (d.get("p") in own or (not d.get("p") and d.get("name") in _COMMON_WORK_DIRS))]
    if isinstance(wd.get("reclaimable"), list):
        out["reclaimable"] = [r for r in wd["reclaimable"] if isinstance(r, dict) and r.get("project") in own]
    return out


def _hide_local_totals(host: dict, status: dict) -> None:
    """受限成员可查整盘余量，工作目录计量只经已按账号裁剪的树返回。"""
    storage_view = status.get("storage") or {}
    work = storage_view.get("work") or {}
    storage_view.pop("own", None)
    for key in ("common", "b"):
        work.pop(key, None)
    wd = host.get("work_disk") or {}
    wd.pop("work_b", None)
    if "dirs" in wd:
        wd["dirs"] = [d for d in wd["dirs"] if d.get("p") or d.get("name") in DK.PUBLIC_RES_DIRS]


def _clean_host_borrow(b: dict, own: set, *, admin: bool = False) -> dict:
    """裁剪快照主机项上的 borrow：管理员在可见主机上保留完整借用上下文（away / back / for / late）；
    普通用户剔除 away、脱敏 back 进程明细，for/late 仅留本人项目。"""
    if admin:
        return dict(b)
    out = {k: b[k] for k in (*SELF_BORROW_KEYS, "holder", "light", "swap", "until_bad", "for", "cutoff", "why",
                             "now", "back", "back_since", "tight", "overdue", "keep", "other", "late", "late_do", "late_say") if k in b}
    if isinstance(out.get("for"), list):
        kept = [p for p in out["for"] if p in own]
        if kept:
            out["for"] = kept
        else:
            out.pop("for", None)
    if isinstance(out.get("late"), list):
        out["late"] = [w for w in out["late"] if isinstance(w, dict) and w.get("project") in own]
    if isinstance(out.get("back"), list) and out["back"]:
        out["back"] = ["对方正在使用"]
    return out


VIEW_DONE_MAX = 20          # 视图层每台主机最多下发最近 20 条已完成记录（覆盖首页 10 条与主机页 15 条，不改落盘快照，#518）
VIEW_LITE_OCC_DAYS = 2      # HTTP 轻量化总览视图默认内联近 48 小时占用（最长 30 天经 /api/overview/occ.json 按需拉取，#528）
VIEW_LITE_OCC_PLAN_HOURS = 12  # HTTP 轻量化总览视图默认内联未来 12 小时全量推演（更远未来经 /api/overview/occ.json 按视窗流式拉取，#1253）


class HostView(CP.HostDisplayFields, total=False):
    """工作台主机白名单，另含轻量视图按需加载标志。"""
    series_omitted: bool
    occ_cpu_omitted: bool


# 仅复制声明为可见的字段。按需加载标志由投影生成，绝不沿用上一份视图。
_HOST_KEYS = frozenset(CP.HostDisplayFields.__annotations__)
# worker 内部协调数据（如 shared_scope 的项目名单、跨机预约与依赖）不进视图。
_STATUS_KEYS = frozenset({
    "t", "pid", "host", "standalone", "ephemeral", "info", "gpu_procs", "gpu_procs_ok", "gate", "disk_gate", "limits",
    "overrides", "local", "storage", "voided", "kafight", "ka_stop", "ka_stop_gpus", "keepalive", "watchdogs",
    "guest", "util10", "gpu_busy", "disk", "room", "queues", "shared_lists", "caps", "plan", "todo", "share",
    "running", "external", "waiting", "throttle",
})


# 结束记录不再是在线主机，只给所属项目看规格、终态和任务记录。
_ENDED_KEYS = frozenset({
    "id", "label", "project", "ephemeral", "colab_pool", "personal_pool", "transport", "mode", "spec", "accel", "instance_id", "started_at",
    "down_at", "released", "releasing", "release_reason", "error", "lost_jobs", "cu_rate", "done", "caps", "tags", "unsupported",
})


def _host_view_fields(h: Mapping[str, Any], keys: frozenset[str], my_colab_pools: set[str] | frozenset[str] | None) -> dict:
    """取主机投影的已声明字段，能力字典复用反序列化所需的完整键集。"""
    out: dict = {k: v for k, v in h.items() if k in keys}
    if "maintenance" in out:
        from .hostmaint import PUBLIC
        out["maintenance"] = {k: v for k, v in out["maintenance"].items() if k in PUBLIC}
    if "personal_pool" in out:
        from . import colabpool as CLP
        pp = out.get("personal_pool")
        if my_colab_pools is None or not (isinstance(pp, str) and CLP.is_colab_pool_id(pp) and CLP.target_allowed(pp, my_colab_pools)):
            out.pop("personal_pool", None)
    if isinstance(out.get("caps"), dict):
        out["caps"] = {k: v for k, v in out["caps"].items() if k in CP.CAPS_DICT_KEYS}
    if isinstance(out.get("platform"), dict):
        out["platform"] = {k: v for k, v in out["platform"].items() if k in ("job", "fleet_id")}
    return out


def _trim_done(rows: list[dict]) -> list[dict]:
    """截留最近 VIEW_DONE_MAX 条已完成记录，不原地修改入参列表。"""
    if len(rows) <= VIEW_DONE_MAX:
        return list(rows)
    if all((rows[i].get("t1") or 0) <= (rows[i + 1].get("t1") or 0) for i in range(len(rows) - 1)):
        return list(rows[-VIEW_DONE_MAX:])
    return sorted(rows, key=lambda r: r.get("t1") or 0)[-VIEW_DONE_MAX:]


def _lite_plan_todo(nst: dict) -> None:
    """lite 视图（HTTP）把推演与还会跑的清单换成页面用到的汇总（#603，管理员与普通用户共用，在各自脱敏之后做）：
    plan.lanes[] 留车道字段、加 end（全部行最晚的 t1），jobs 只留在跑的行（按名找在跑任务的预计结束、共享清单按主机只算在跑的）；
    todo[] 去掉逐行的 jobs、deps、gang，加 n（这条清单还会跑几行，在跑的在内）。原地改 nst（已是 _clean_host 的拷贝），不动 snap。"""
    pl = nst.get("plan")
    if isinstance(pl, dict) and isinstance(pl.get("lanes"), list):
        lanes = []
        for ln in pl["lanes"]:
            if not isinstance(ln, dict):
                continue
            jobs = [j for j in ln.get("jobs") or [] if isinstance(j, dict)]
            lanes.append({**{k: v for k, v in ln.items() if k != "jobs"},
                          "end": max((j.get("t1") or 0 for j in jobs), default=0), "jobs": [j for j in jobs if j.get("run")]})
        nst["plan"] = {**pl, "lanes": lanes}
    if isinstance(nst.get("todo"), list):
        nst["todo"] = [{**{k: v for k, v in t.items() if k not in ("jobs", "deps", "gang")}, "n": len(t.get("jobs") or [])}
                       for t in nst["todo"] if isinstance(t, dict)]


def _hold_label(kind: str, gpu_n: int | None, excl: str | None, all_cards: bool, *,
                proj: str | None = None, name: str | None = None, gang: str | None = None,
                can_see: bool = False) -> str:
    """生成留卡排空摘要标签（room_hold_summary 唯一文案口径，#889）：
    can_see=True 时带项目/任务归属；can_see=False 时严格脱敏，绝不含任何项目名、任务名、路径、成组名或用户名。"""
    if kind == "crash_hold":
        who = f"{proj}/{name}" if can_see and proj and name else "任务"
        return f"{who} 的修复缓冲期，可回填短任务"
    if can_see and (proj or name):
        who = f"{proj}/{name}" if (proj and name) else str(name or proj)
        if kind == "gang":
            return f"为成组任务 {who}（{gang}）排空留卡" if gang else f"为成组任务 {who} 排空留卡"
        if all_cards or excl == "host":
            spec = "独占整机"
        elif gpu_n and excl == "gpu":
            spec = f"{gpu_n} 卡独占"
        elif gpu_n:
            spec = f"{gpu_n} 卡"
        elif excl == "gpu":
            spec = "独占"
        else:
            spec = ""
        return f"为 {who}（{spec}）排空留卡" if spec else f"为 {who} 排空留卡"
    if kind == "gang":
        if all_cards or excl == "host":
            return "为独占整机成组任务排空留卡"
        return f"为 {gpu_n} 卡成组任务排空留卡" if gpu_n else "为成组任务排空留卡"
    if all_cards or excl == "host":
        return "为独占整机任务排空留卡"
    if gpu_n and excl == "gpu":
        return f"为 {gpu_n} 卡独占任务排空留卡"
    if gpu_n:
        return f"为 {gpu_n} 卡任务排空留卡"
    if excl == "gpu":
        return "为独占任务排空留卡"
    return "排空留卡中"


_QSLUG_RE = re.compile(r"__[0-9a-f]{6}$")


def _queue_path_str(d: dict) -> str | None:
    """从 queues/shared_lists/todo/running/waiting 提取清单路径字符串：
    todo/running/waiting 路径在 str 'queue'（todo['jobs'] 为待跑任务名列表），queues/shared_lists 在 str 'jobs'；绝不串化 list。"""
    q = d.get("queue")
    if isinstance(q, str) and q:
        return q
    j = d.get("jobs")
    if isinstance(j, str) and j:
        return j
    return None


def _index_hold_waits(st: dict) -> dict:
    """索引主机 waiting / queues / shared_lists / todo / running 中用于反查 room.holds 归属的映射（room_hold_summary 与 _clean_room 共用）。"""
    wait_by_key: dict[str, dict] = {}
    wait_by_slug: dict[str, list[dict]] = {}
    wait_excl_names: dict[str, list[tuple[dict, str | None]]] = {}
    slot_excl_waits: list[dict] = []
    queue_excl_waits: list[tuple[dict, str | None]] = []
    slug_proj: dict[str, str] = {}
    for src_key in ("queues", "shared_lists", "todo", "running"):
        for q in st.get(src_key) or []:
            if not isinstance(q, dict):
                continue
            q_root, q_jobs, q_proj = q.get("root"), _queue_path_str(q), q.get("project")
            if isinstance(q_root, str) and q_root and q_jobs and isinstance(q_proj, str) and q_proj:
                slug_proj.setdefault(qslug(q_root, q_jobs), q_proj)
    for w in st.get("waiting") or []:
        if not isinstance(w, dict):
            continue
        if w.get("key"):
            wait_by_key[str(w["key"])] = w
        if w.get("kind") == "slot" and w.get("id"):
            wait_by_key[f"slot:{w['id']}"] = w
        w_root, w_jobs = w.get("root"), _queue_path_str(w)
        w_slug = qslug(w_root, w_jobs) if (isinstance(w_root, str) and w_root and w_jobs) else None
        if w_slug:
            if isinstance(w.get("project"), str) and w["project"]:
                slug_proj.setdefault(w_slug, w["project"])
            wait_by_slug.setdefault(w_slug, []).append(w)
            if w.get("name"):
                wait_by_key[f"{w_slug}|{w['name']}"] = w
        if w.get("excl") in ("gpu", "host") or w.get("code") in ("xgpu_wait", "xhost_wait"):
            if w.get("kind") == "slot":
                slot_excl_waits.append(w)
            else:
                queue_excl_waits.append((w, w_slug))
                if w.get("name"):
                    wait_excl_names.setdefault(str(w["name"]), []).append((w, w_slug))
    wait_excl_by_name = {nm: ws[0] for nm, ws in wait_excl_names.items() if len(ws) == 1}
    return {
        "by_key": wait_by_key,
        "by_slug": wait_by_slug,
        "by_name": wait_excl_by_name,
        "slot_excl": slot_excl_waits,
        "queue_excl": queue_excl_waits,
        "slug_proj": slug_proj,
    }


def _match_hold_wait(key: str, idx: dict, hold_count: int, *, slot_hold_count: int = 0) -> tuple[dict | None, str | None]:
    """按 room.holds 键反查匹配的 waiting 条目与归属项目（兼容真实 worker 无 key/id 的 slot:、par=1 串行与 par>1 并行队列留卡；
    严格禁止跨类绑定与 slug/name/project/显式 slot id 冲突误绑，无法证实归属一律返回 (None, None) 走 fail-closed）。"""
    by_key = idx["by_key"]
    slug_proj = idx["slug_proj"]
    if key.startswith(CRASH_PREFIX):  # 修复预约已注明归属，不能按等待人数回猜另一条清单
        return None, None
    if key in by_key:
        w = by_key[key]
        return w, (str(w["project"]) if w.get("project") else None)
    if key.startswith("slot:"):
        slot_waits = idx["slot_excl"]
        if slot_hold_count == 1 and len(slot_waits) == 1:
            w = slot_waits[0]
            if w.get("key") and str(w["key"]) != key:
                return None, None
            if w.get("id") and f"slot:{w['id']}" != key:
                return None, None
            return w, (str(w["project"]) if w.get("project") else None)
        return None, None
    slug, tail = key.split("|", 1) if "|" in key else (key, None)
    slug_p = slug_proj.get(slug)
    is_real_slug = bool(_QSLUG_RE.search(slug))
    if tail is None and slug in idx["by_slug"]:
        ws = idx["by_slug"][slug]
        ews = [w for w in ws if w.get("excl") in ("gpu", "host") or w.get("code") in ("xgpu_wait", "xhost_wait")]
        pick = ews[0] if len(ews) == 1 else (ws[0] if len(ws) == 1 else None)
        if pick is not None:
            return pick, (str(pick["project"]) if pick.get("project") else slug_p)
        if slug_p:
            return None, slug_p
    if tail is not None and tail in idx["by_name"]:
        w, w_slug = idx["by_name"][tail]
        wp = str(w["project"]) if w.get("project") else None
        slug_ok = (w_slug == slug) if (w_slug is not None or is_real_slug) else True
        proj_ok = (not slug_p or not wp or wp == slug_p)
        if slug_ok and proj_ok:
            return w, (wp or slug_p)
    if slug_p:
        return None, slug_p
    queue_hold_count = hold_count - slot_hold_count
    if queue_hold_count == 1 and len(idx["queue_excl"]) == 1:
        w, w_slug = idx["queue_excl"][0]
        if tail is not None and w.get("name") and str(w["name"]) != tail:
            return None, None
        if (w_slug is not None or is_real_slug) and w_slug != slug:
            return None, None
        return w, (str(w["project"]) if w.get("project") else None)
    return None, None


def _num_ts(v) -> int | float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
        return round(v)
    return None


def _append_exclusive_holds(out: list[dict], raw_holds: dict, all_indices: list, uuid_to_i: dict,
                            pool_holds: set, wait_idx: dict, visible) -> None:
    hold_count = len(raw_holds)
    slot_hold_count = sum(1 for k in raw_holds if str(k).startswith("slot:"))
    for k, v in raw_holds.items():
        if not isinstance(v, dict):
            continue
        cards = [str(c) for c in (v.get("cards") or []) if c]
        w, matched_proj = _match_hold_wait(str(k), wait_idx, hold_count, slot_hold_count=slot_hold_count)
        proj = matched_proj or (str(v["project"]) if v.get("project") else None)
        name = str(w["name"]) if (w and w.get("name")) else (str(v["name"]) if v.get("name") else None)
        excl = "host" if "*" in cards else (
            str(w["excl"]) if (w and w.get("excl") in ("gpu", "host")) else (
                str(v["excl"]) if v.get("excl") in ("gpu", "host") else "gpu"
            )
        )
        all_cards = ("*" in cards) or (excl == "host")
        if not cards and not all_cards:
            continue
        card_indices = list(all_indices) if all_cards else sorted({uuid_to_i[c] for c in cards if c in uuid_to_i})
        kind = "crash_hold" if v.get("crash") else "excl"
        gpu_n = waiting_gpu_n(w) if w else v.get("ngpu")
        if gpu_n is None and isinstance(v.get("gpu_n"), int) and not isinstance(v.get("gpu_n"), bool) and v["gpu_n"] > 0:
            gpu_n = v["gpu_n"]
        if gpu_n is None and all_cards and all_indices:
            gpu_n = len(all_indices)
        w_q = _queue_path_str(w) if w else None
        pk = path_key(list_path(w["root"], w_q)) if (w and isinstance(w.get("root"), str) and w["root"] and w_q) else ""
        is_pool = bool((w and w.get("shared")) or (pk and name and (pk, name) in pool_holds))
        can_see = visible(proj)
        item: dict = {
            "kind": kind,
            "cards": ["*"] if all_cards else cards,
            "card_indices": card_indices,
            "all_cards": all_cards,
            "until": _num_ts(v.get("until")),
            "gpu_n": gpu_n,
            "excl": excl,
            "pool": is_pool,
            "other": not can_see,
            "label": _hold_label(kind, gpu_n, excl, all_cards, proj=proj, name=name, can_see=can_see),
        }
        if can_see:
            if proj:
                item["project"] = proj
            if name:
                item["name"] = name
        out.append(item)


def _append_gang_holds(out: list[dict], raw_gholds: dict, all_indices: list, uuid_to_i: dict, visible) -> None:
    for k, h in raw_gholds.items():
        if not isinstance(h, dict):
            continue
        job = h.get("job") if isinstance(h.get("job"), dict) else {}
        if job.get("hold") is True:
            continue
        cards = [str(c) for c in (job.get("gpus") or []) if c]
        for c in h.get("cards") or ():
            if isinstance(c, dict) and c.get("uuid"):
                u = str(c["uuid"])
                if u not in cards:
                    cards.append(u)
            elif isinstance(c, str) and c and c not in cards:
                cards.append(c)
        excl = "host" if ("*" in cards or job.get("excl") == "host" or h.get("excl") == "host") else (
            str(job["excl"]) if job.get("excl") in ("gpu", "host") else (
                str(h["excl"]) if h.get("excl") in ("gpu", "host") else None
            )
        )
        all_cards = ("*" in cards) or (excl == "host")
        card_indices = list(all_indices) if all_cards else sorted({uuid_to_i[c] for c in cards if c in uuid_to_i})
        gang_pair = h.get("gang") if isinstance(h.get("gang"), (list, tuple)) else ()
        proj = str(gang_pair[0]) if (len(gang_pair) >= 1 and gang_pair[0]) else (str(job["project"]) if job.get("project") else None)
        gang_name = str(gang_pair[1]) if (len(gang_pair) >= 2 and gang_pair[1]) else None
        name = str(h["name"]) if h.get("name") else (str(job["name"]) if job.get("name") else None)
        raw_g_n = job.get("ngpu") if job.get("ngpu") is not None else job.get("gpu_n")
        non_star = [c for c in cards if c != "*"]
        gpu_n = (
            raw_g_n if isinstance(raw_g_n, int) and not isinstance(raw_g_n, bool) and raw_g_n > 0
            else (len(non_star) if non_star else (len(all_indices) if all_cards and all_indices else None))
        )
        can_see = visible(proj)
        item = {
            "kind": "gang",
            "cards": ["*"] if all_cards else cards,
            "card_indices": card_indices,
            "all_cards": all_cards,
            "until": _num_ts(h.get("until")),
            "gpu_n": gpu_n,
            "excl": excl,
            "pool": False,
            "other": not can_see,
            "label": _hold_label("gang", gpu_n, excl, all_cards, proj=proj, name=name, gang=gang_name, can_see=can_see),
        }
        if can_see:
            if proj:
                item["project"] = proj
            if name:
                item["name"] = name
            if gang_name:
                item["gang"] = gang_name
        out.append(item)


def _append_saved_holds(out: list[dict], raw_pre: list, all_indices: list, uuid_to_i: dict, visible) -> None:
    for pre in raw_pre:
        if not isinstance(pre, dict):
            continue
        cards = [str(c) for c in (pre.get("cards") or []) if c]
        excl = pre.get("excl") if pre.get("excl") in ("gpu", "host") else ("host" if (bool(pre.get("all_cards")) or "*" in cards) else None)
        all_cards = bool(pre.get("all_cards")) or ("*" in cards) or (excl == "host")
        card_indices = (
            list(all_indices) if all_cards
            else ([int(i) for i in pre["card_indices"] if isinstance(i, int) and not isinstance(i, bool)]
                  if isinstance(pre.get("card_indices"), list)
                  else sorted({uuid_to_i[c] for c in cards if c in uuid_to_i}))
        )
        kind = pre["kind"] if pre.get("kind") in ("gang", "crash_hold") else "excl"
        gpu_n = pre.get("gpu_n") if isinstance(pre.get("gpu_n"), int) and not isinstance(pre.get("gpu_n"), bool) and pre["gpu_n"] > 0 else None
        proj = str(pre["project"]) if pre.get("project") else None
        name = str(pre["name"]) if pre.get("name") else None
        gang_name = str(pre["gang"]) if pre.get("gang") else None
        if pre.get("other"):
            can_see = False
        else:
            can_see = visible(proj)
        item = {
            "kind": kind,
            "cards": ["*"] if all_cards else cards,
            "card_indices": card_indices,
            "all_cards": all_cards,
            "until": _num_ts(pre.get("until")),
            "gpu_n": gpu_n,
            "excl": excl,
            "pool": bool(pre.get("pool")),
            "other": not can_see,
            "label": _hold_label(kind, gpu_n, excl, all_cards, proj=proj, name=name, gang=gang_name, can_see=can_see),
        }
        if can_see:
            if proj:
                item["project"] = proj
            if name:
                item["name"] = name
            if gang_name:
                item["gang"] = gang_name
        out.append(item)


def room_hold_summary(st: dict | None, own_set: set[str] | frozenset[str] = frozenset(), *,
                      show_others: bool = False, exclude_projs: set[str] | None = None) -> list[dict]:
    """从主机原始 worker status 提取留卡排空摘要（唯一实现，#889）：
    统一消费 room.holds（独占/多卡排空留卡）、room.gholds（成组屏障留卡）、pool_holds 与 waiting；
    - 管理员（show_others=True 且未命中 exclude_projs）或本人可见项目（project in own_set）：返回完整归属与预计腾空时刻；
    - 普通用户看他人留卡、命中 exclude_projs 或带 exclude_projs 时无法证实归属（fail-closed）：返回严格脱敏条目（other=True，绝不含 project/name/gang/key/root/queue/job）。"""
    if not isinstance(st, dict):
        return []
    room = st.get("room")
    if not isinstance(room, dict):
        return []
    raw_holds = room.get("holds") if isinstance(room.get("holds"), dict) else {}
    raw_gholds = room.get("gholds") if isinstance(room.get("gholds"), dict) else {}
    raw_pre = room.get("hold_summary") if isinstance(room.get("hold_summary"), list) else []
    if not raw_holds and not raw_gholds and not raw_pre:
        return []

    info_gpus = ((st.get("info") or {}).get("gpus") or []) if isinstance(st.get("info"), dict) else []
    uuid_to_i = {
        str(g["uuid"]): (g["i"] if g.get("i") is not None else pos)
        for pos, g in enumerate(info_gpus) if isinstance(g, dict) and g.get("uuid")
    }
    all_indices = sorted(g["i"] if g.get("i") is not None else pos for pos, g in enumerate(info_gpus) if isinstance(g, dict))
    pool_holds = {
        (str(x[0]), str(x[1]))
        for x in (st.get("pool_holds") or [])
        if isinstance(x, (list, tuple)) and len(x) == 2 and x[0] and x[1]
    }
    wait_idx = _index_hold_waits(st)

    def _visible(proj: str | None) -> bool:
        if proj:
            return (not (exclude_projs and proj in exclude_projs)) if show_others else (proj in own_set)
        return bool(show_others) and not bool(exclude_projs)

    out: list[dict] = []
    if raw_holds or raw_gholds:
        _append_exclusive_holds(out, raw_holds, all_indices, uuid_to_i, pool_holds, wait_idx, _visible)
        _append_gang_holds(out, raw_gholds, all_indices, uuid_to_i, _visible)
    else:
        _append_saved_holds(out, raw_pre, all_indices, uuid_to_i, _visible)

    out.sort(key=lambda x: (0 if x["kind"] == "excl" else 1, 0 if x["all_cards"] else 1, x["card_indices"], x["until"] or 0))
    return out


def _clean_room(st: dict, own_set: set[str], *, show_others: bool,
                exclude_projs: set[str] | None = None) -> dict | None:
    """裁剪并拷贝主机 status.room（唯一实现，#889）：
    - 始终剥离内部防抖字段 ram_oom_until / ram_shrink_hi；
    - 写入统一脱敏后的 hold_summary（仅非空时）；
    - 非管理员视图（show_others=False）彻底剥离原始 room.holds 与 room.gholds，防路径/成组名/任务名泄漏；
    - 管理员视图带 exclude_projs 时同步剔除属于隐藏私有项目或无法证实归属（fail-closed）的原始 holds/gholds 项。"""
    room = st.get("room")
    if not isinstance(room, dict):
        return None
    nroom = {k: v for k, v in room.items() if k not in ("ram_oom_until", "ram_shrink_hi", "hold_summary")}
    summary = room_hold_summary(st, own_set, show_others=show_others, exclude_projs=exclude_projs)
    if not show_others:
        for key in ("holds", "gholds", "scratch", "scratch_room", "scratch_margin"):
            nroom.pop(key, None)
    else:
        if isinstance(room.get("holds"), dict):
            if exclude_projs:
                kept_h = {}
                wait_idx = _index_hold_waits(st)
                slot_hold_count = sum(1 for k in room["holds"] if str(k).startswith("slot:"))
                for k, v in room["holds"].items():
                    _, matched_proj = _match_hold_wait(str(k), wait_idx, len(room["holds"]), slot_hold_count=slot_hold_count)
                    proj = matched_proj or (v.get("project") if isinstance(v, dict) else None)
                    if not proj or str(proj) in exclude_projs:
                        continue
                    kept_h[k] = dict(v) if isinstance(v, dict) else v
                if kept_h:
                    nroom["holds"] = kept_h
                else:
                    nroom.pop("holds", None)
            else:
                nroom["holds"] = {k: (dict(v) if isinstance(v, dict) else v) for k, v in room["holds"].items()}
        if isinstance(room.get("gholds"), dict):
            kept_g = {}
            for k, h in room["gholds"].items():
                if exclude_projs:
                    if not isinstance(h, dict):
                        continue
                    gp = h.get("gang") if isinstance(h.get("gang"), (list, tuple)) else ()
                    jb = h.get("job") if isinstance(h.get("job"), dict) else {}
                    proj = (gp[0] if (len(gp) >= 1 and gp[0]) else None) or jb.get("project")
                    if not proj or str(proj) in exclude_projs:
                        continue
                kept_g[k] = dict(h) if isinstance(h, dict) else h
            if kept_g:
                nroom["gholds"] = kept_g
            else:
                nroom.pop("gholds", None)
    if summary:
        nroom["hold_summary"] = summary
    return nroom


def _clean_restricted_fields(nh: dict, own_set: set, *, admin: bool) -> None:
    """裁剪成员和被共享管理员看到的工作盘、借用、续租、平台状态与公共固定机成员权重。"""
    for _mk in ("can_share", "all_users", "member_weights", "weight_pool", "weight_pool_label"):
        nh.pop(_mk, None)
    if isinstance(nh.get("work_disk"), dict):
        nh["work_disk"] = _clean_work_disk(nh["work_disk"], own_set)
    if isinstance(nh.get("borrow"), dict):
        nh["borrow"] = _clean_host_borrow(nh["borrow"], own_set, admin=admin)
    if isinstance(nh.get("renew"), dict):
        # 普通用户/非机主视图剥离续租详情中的他人任务名、阻塞清单与本地路径，仅保留脱敏阶段与时间窗口（#908）
        rr = nh["renew"]
        st_name = rr.get("stage") or (
            "held" if rr.get("state") == "held"
            else "ready" if rr.get("state") == "ready"
            else "draining" if rr.get("mode") == "drain"
            else "deadline"
        )
        safe_why = {
            "deadline": "软截止控流中，截止前跑得完的任务照常放行",
            "draining": "排空中，等待当前在跑任务完成",
            "grace_stop": "续租前优雅停宽限中，等待任务退出",
            "ready": "已排空，准备续租",
            "renewing": "自动续租中",
            "held": "续租后待管理员恢复放行",
        }.get(st_name, "续租维护准备中")
        nh["renew"] = {
            k: rr[k] for k in ("state", "mode", "deadline", "end", "drain_s", "auto") if k in rr
        }
        nh["renew"]["stage"] = st_name
        nh["renew"]["why"] = safe_why
    if not admin and not nh.get("standalone") and isinstance(nh.get("lw"), dict) and isinstance(nh["lw"].get("scan"), dict):
        sc = nh["lw"]["scan"]
        nh["lw"] = {**nh["lw"], "scan": {k: ([] if k == "top" else v) for k, v in sc.items() if k != "more"}}
    if not admin:
        has_op = bool(nh.get("op_kind") or nh.get("op_label"))
        hl = nh.get("health")
        is_renew_hl = isinstance(hl, dict) and hl.get("state") == "renew"
        if has_op or is_renew_hl:
            from .fleetops import op_view
            ov = op_view(str(nh.get("op_kind") or ""), admin=False)
            if has_op:
                nh["op_kind"], nh["op_label"] = ov["kind"], ov["label"]
            if isinstance(hl, dict) and hl.get("state") == "renew":
                nh["health"] = {
                    **{k: v for k, v in hl.items() if k not in ("grace", "allow_recover", "last_ok")},
                    "why": ov["label"],
                }
        cur_hl = nh.get("health")
        if isinstance(cur_hl, dict) and any(k in cur_hl for k in ("grace", "allow_recover", "last_ok")):
            nh["health"] = {k: v for k, v in cur_hl.items() if k not in ("grace", "allow_recover", "last_ok")}


def _clean_pool_refs(row: dict, vis_pools) -> dict:
    """本人清单在撤权后仍可能出现在主机快照。只保留共享标志，去掉无权限的池标识。"""
    if vis_pools is None:
        return row
    if row.get("joint"):
        row = {k: v for k, v in row.items() if k not in ("pools", "hosts", "joint_scope", "plan_meta", "fences",
                                                          "joint_fences", "hold_key", "candidates", "allowed_pools")}
        if isinstance(row["joint"], dict):
            row["joint"] = row["joint"].get("id") or True
        if row.get("exec_pool") not in vis_pools:
            row.pop("exec_pool", None)
    return {k: (True if k in ("pool", "shared") and isinstance(v, str) and v != DOMAIN and v not in vis_pools else v)
            for k, v in row.items() if k != "wait_pool" or not v or v in vis_pools}


def _clean_restricted_jobs(nst: dict, st: dict, own_set: set, own_run_names: set, own_all_names: set,
                           raw_run: list, raw_ext: list, vis_hosts, vis_pools, people, hid, times) -> None:
    """仅展示本人任务明细，其他项目仅留匿名占用。"""
    # 预先通过唯一实现 worker.pure.other_load 算出他项纯数字聚合（queued/until），供普通用户 labmon status 零泄露汇总
    ol = other_load(st, own_set)
    if ol["queued"] > 0 or ol["until"] is not None:
        nst["other_load"] = {"queued": ol["queued"], "until": ol["until"]}
    else:
        nst.pop("other_load", None)

    for key, rows in (("running", raw_run), ("external", raw_ext)):
        if isinstance(st.get(key), list):
            nst[key] = [_clean_pool_refs(_clean_own_job(j, own_all_names), vis_pools) if j.get("project") in own_set else
                        _anon_job(j, people.person(j.get("project"), hid, j.get("shared")), times.jobs[id(j)]) for j in rows]
    barriers = {}
    if isinstance(st.get("waiting"), list):
        sp_map = _shared_pool_map(st)
        waiting = [_with_shared_pool(w, sp_map) for w in st["waiting"] if isinstance(w, dict)]
        barriers = _barriers(waiting)
        nst["waiting"] = _waiting_rows(waiting, own_set, people, hid, vis_hosts, vis_pools, barriers=barriers)
    if isinstance(st.get("queues"), list):
        own_qs = []
        for q in st["queues"]:
            if not isinstance(q, dict) or q.get("project") not in own_set:
                continue
            q = _clean_pool_refs(q, vis_pools)
            if isinstance(q.get("dur"), dict):
                own_qs.append({**q, "dur": {k: v for k, v in q["dur"].items() if k in own_run_names}})
            else:
                own_qs.append(q)
        nst["queues"] = own_qs
    if isinstance(st.get("todo"), list):
        nst["todo"] = [_clean_pool_refs(_clean_dependencies({k: v for k, v in t.items() if k != "admission"}, own_set), vis_pools) for t in st["todo"]
                       if isinstance(t, dict) and t.get("project") in own_set]
    if isinstance(st.get("plan"), dict):
        lanes = []
        for ln in st["plan"].get("lanes") or ():
            if not isinstance(ln, dict):
                continue
            pid = ln.get("project")
            if pid in own_set:
                lanes.append(_clean_plan_lane(_clean_pool_refs(ln, vis_pools), own_set, people=people, hid=hid, vis_hosts=vis_hosts,
                                              vis_pools=vis_pools, barriers=barriers))
            elif not ln.get("proxy"):
                lane = _anon_plan_lane(ln, people.person(pid, hid, ln.get("shared")), times)
                if lane:
                    lanes.append(lane)
        nst["plan"] = {k: v for k, v in st["plan"].items() if k == "t"}
        nst["plan"]["lanes"] = lanes
    if isinstance(st.get("voided"), list):
        nst["voided"] = [v for v in st["voided"] if isinstance(v, dict) and v.get("project") in own_set]
    if isinstance(st.get("shared_lists"), list):   # 算力池共享清单（#581）每项带项目名与清单路径：只留本人项目的
        nst["shared_lists"] = [_clean_pool_refs(x, vis_pools) for x in st["shared_lists"]
                               if isinstance(x, dict) and x.get("project") in own_set]
    if isinstance(st.get("room"), dict):
        nst["room"] = _clean_room(st, own_set, show_others=False)


def _clean_restricted_resources(nst: dict, st: dict, own_set: set, vis_pools) -> None:
    """按项目裁剪限流、指令、用量与存储。"""
    if isinstance(st.get("throttle"), dict):
        th = dict(st["throttle"])
        if isinstance(th.get("over"), list):
            th["over"] = [o for o in th["over"] if isinstance(o, dict) and o.get("project") in own_set]
        nst["throttle"] = th
    if isinstance(st.get("overrides"), list):
        nst["overrides"] = _clean_overrides(st["overrides"], own_set, vis_pools)
    if isinstance(st.get("local"), dict):
        loc = dict(st["local"])
        if isinstance(loc.get("jobs"), list):
            loc["jobs"] = [r for r in loc["jobs"] if isinstance(r, dict) and r.get("project") in own_set]
        nst["local"] = loc
    if isinstance(st.get("share"), dict):
        sh = st["share"]
        nsh = {k: sh[k] for k in ("wait_cap_min", "half_life_h", "contended") if k in sh}
        if isinstance(sh.get("weight"), dict):
            nsh["weight"] = {k: v for k, v in sh["weight"].items() if k in own_set}
        if isinstance(sh.get("use"), dict):
            nsh["use"] = {k: v for k, v in sh["use"].items() if k in own_set}
            nsh["use_total"] = round(sum(v for v in sh["use"].values() if isinstance(v, (int, float)) and not isinstance(v, bool)), 3)
        if isinstance(sh.get("cuse"), dict):
            nsh["cuse"] = {k: v for k, v in sh["cuse"].items() if k in own_set}
            nsh["cuse_total"] = round(sum(v for v in sh["cuse"].values() if isinstance(v, (int, float)) and not isinstance(v, bool)), 3)
        if isinstance(sh.get("wait"), list):
            nsh["wait"] = [p for p in sh["wait"] if p in own_set]
        if isinstance(sh.get("run"), list):
            nsh["run"] = [r[:8] for r in sh["run"] if isinstance(r, (list, tuple)) and r and r[0] in own_set]
        elif isinstance(sh.get("run"), dict):
            nsh["run"] = {k: v for k, v in sh["run"].items() if k in own_set}
        nst["share"] = nsh
    if isinstance(st.get("storage"), dict):
        sg = st["storage"]
        nsg = {k: sg[k] for k in ("t", "own") if k in sg}
        if isinstance(sg.get("local"), dict):
            nsg["local"] = {k: v for k, v in sg["local"].items() if k in own_set}
        if isinstance(sg.get("projects"), dict):
            nsg["projects"] = {k: v for k, v in sg["projects"].items() if v in own_set}
        if isinstance(sg.get("work"), dict):
            wk = sg["work"]
            nwk = {k: wk[k] for k in ("root", "t", "b", "pending", "common") if k in wk}
            if isinstance(wk.get("projects"), dict):
                nwk["projects"] = {k: v for k, v in wk["projects"].items() if k in own_set}
            nsg["work"] = nwk
        if isinstance(sg.get("wrote"), dict):
            wr = sg["wrote"]
            nsg["wrote"] = {k: wr[k] for k in ("since", "b", "n", "pending", "t") if k in wr}
        nst["storage"] = nsg
    if isinstance(st.get("disk"), dict):
        nst["disk"] = {**st["disk"], "now": None}


def _clean_admin_status(nst: dict, st: dict, own_set: set, raw_run: list, raw_ext: list, exclude_projs: set[str] | None) -> None:
    """投影可查看明细的主机状态，从跨主机记账中排除私有项目。"""
    all_run_names = {j["name"] for j in raw_run + raw_ext if j.get("name")}
    if isinstance(st.get("running"), list):
        nst["running"] = [norm_job_hold(j) for j in raw_run]
    if isinstance(st.get("external"), list):
        nst["external"] = [norm_job_hold(j) for j in raw_ext]
    if isinstance(st.get("waiting"), list):
        sp_map = _shared_pool_map(st)
        nst["waiting"] = [_enrich_waiting_row(_with_shared_pool(w, sp_map)) for w in st["waiting"] if isinstance(w, dict)]
    if isinstance(st.get("queues"), list):
        all_qs = []
        for q in st["queues"]:
            if not isinstance(q, dict):
                continue
            if isinstance(q.get("dur"), dict):
                all_qs.append({**q, "dur": {k: {f: x for f, x in v.items() if f != "admit_min"}
                                             for k, v in q["dur"].items() if k in all_run_names and isinstance(v, dict)}})
            else:
                all_qs.append(q)
        nst["queues"] = all_qs
    if isinstance(st.get("todo"), list):
        nst["todo"] = [{k: v for k, v in t.items() if k != "admission"} for t in st["todo"] if isinstance(t, dict)]
    if isinstance(st.get("plan"), dict):
        nst["plan"] = dict(st["plan"])
    if isinstance(st.get("voided"), list):
        nst["voided"] = [v for v in st["voided"] if isinstance(v, dict)]
    if isinstance(st.get("room"), dict):
        nst["room"] = _clean_room(st, own_set, show_others=True, exclude_projs=exclude_projs)
    if isinstance(st.get("disk"), dict):
        nst["disk"] = {**st["disk"], "now": None}
    if exclude_projs and isinstance(st.get("share"), dict):
        sh = st["share"]
        nsh = dict(sh)
        for dk in ("weight", "use", "cuse", "local_use", "local_cuse", "owner"):
            if isinstance(sh.get(dk), dict):
                nsh[dk] = {k: v for k, v in sh[dk].items() if str(k) not in exclude_projs}
        for key in ("wait", "owner_projects", "fair_exempt_projects", "fair_legacy_projects"):
            if isinstance(sh.get(key), list):
                nsh[key] = [p for p in sh[key] if str(p) not in exclude_projs]
        if isinstance(sh.get("run"), list):
            nsh["run"] = [r for r in sh["run"] if not (isinstance(r, (list, tuple)) and r and str(r[0]) in exclude_projs)]
        elif isinstance(sh.get("run"), dict):
            nsh["run"] = {k: v for k, v in sh["run"].items() if str(k) not in exclude_projs}
        nst["share"] = nsh


def _member_boards(who: Ident, hosts, allowed: set[str], people=None) -> dict[str, dict]:
    """有项目车道不代表仍有共享权限，逐台按当前授权过滤快照。"""
    from . import pool as PO

    boards = {h["id"]: h["shared_board"] for h in hosts if h.get("shared_board") and h["id"] in allowed}
    if not boards:
        return {}
    people = people or _ProjectPeople({})
    out = {}
    for cfg in user_hosts():
        hid = cfg["id"]
        if hid not in boards or cfg.get("returned") or not host_allows_user(cfg, who.name):
            continue
        board = boards[hid]
        out[hid] = PO.member_stats_view(board, who.name.lower(), who.name, {"members": host_users(cfg)}, people)
    return out


def _hide_shared_storage(nh: dict) -> None:
    """撤销授权后，历史车道仍可显示任务状态，挂载信息随授权撤回。"""
    for key in ("storage_id", "read_storage", "shared", "data_root"):
        nh.pop(key, None)
    if nh.get("caps"):
        nh["caps"]["home"] = ["shared", ""]
    st = nh.get("status")
    if isinstance(st, dict):
        status = {k: v for k, v in st.items() if k not in ("disk", "storage", "local")}
        if isinstance(info := st.get("info"), dict):
            status["info"] = {k: v for k, v in info.items() if k not in ("disk", "press")}
        nh["status"] = status


def _clean_host(h: Mapping[str, Any], own, *, admin: bool = False, lite: bool = False, show_storage: bool = True,
                shared_views: dict | None = None, keep_others: bool | None = None, exclude_projs: set[str] | None = None,
                vis_hosts: set[str] | frozenset[str] | None = None,
                vis_pools: set[str] | frozenset[str] | None = None,
                my_colab_pools: set[str] | frozenset[str] | None = None, people=None, times=None) -> HostView:
    """共享/算力池/公共主机快照的唯一投影函数（#442/#479/#518/#528/#550，管理员与普通用户共用）：
    - 普通用户（admin=False）或管理员查看他人共享的个人独立机（admin=True, keep_others=False）：
      彻底裁剪快照中的他人项目名、任务名、命令、路径、日志与目录明细，保留匿名资源占位与他项聚合数（other_load）；
    - 管理员查看可见的公共/算力池/临时/本人主机（admin=True 且 keep_others 不为 False）：
      保留各人各项目的真实在跑/排队/等待/推演/已完成/gpu_procs/share/overrides/work_disk/borrow 明细，不脱敏为他人占用；
      若传入 exclude_projs（仅在隐藏私有主机/他人个人共享机上运行的项目），从跨主机汇总的 status.share 中裁剪这些私有项目记账；
    - 两者均按主机、能力与状态白名单投影，置空 log、截留最近 VIEW_DONE_MAX 条 done；
    - lite=True（HTTP 视图）剥离单机 24h 曲线 series（原非空时标 series_omitted=True，由 /api/host/<id>/series.json 按需拉取），
      status.plan / status.todo 换成汇总（_lite_plan_todo，#603）；
    - 绝不原地修改共享 snap 及其嵌套结构。"""
    own_set = set(own or ())
    show_others = bool(admin) if keep_others is None else bool(admin and keep_others)
    nh = _host_view_fields(h, _HOST_KEYS, my_colab_pools)
    # 旧快照先从原条目补出共享域，白名单裁掉 worker_home 后无法恢复自定义目录。
    if "worker_home" in h and not (nh.get("caps") or {}).get("source"):
        nh["caps"] = CP.caps_to_dict(CP.caps_of_entry(h))
    if vis_pools is not None:
        # 本人项目的公共机车道仍可只读查看，池授权可能已在两轮采集之间撤销。
        pool_ids = (nh.get("pool_id"), (nh.get("caps") or {}).get("pool"))
        if any(pid and pid not in vis_pools for pid in pool_ids):
            for key in ("pool_id", "pool_label", "pool_exclusive"):
                nh.pop(key, None)
            CP.attach_caps(nh, pool_map={}, runtime=CP.host_runtime(h))
    if not show_storage and CP.shared_home_of_entry(nh):
        _hide_shared_storage(nh)
    if lite and "series" in nh:
        raw_ser = nh.pop("series", None)
        if isinstance(raw_ser, list) and raw_ser:
            nh["series_omitted"] = True
    st = nh.get("status")
    is_admin_borrow = admin and isinstance(h.get("borrow"), dict)
    raw_run = [j for j in (st.get("running") or []) if isinstance(j, dict)] if isinstance(st, dict) else []
    raw_ext = [j for j in (st.get("external") or []) if isinstance(j, dict)] if isinstance(st, dict) else []
    raw_done = [r for r in (h.get("done") or []) if isinstance(r, dict)]

    nst = {k: v for k, v in st.items() if k in _STATUS_KEYS} if isinstance(st, dict) else {}
    if show_others and (work := (nst.get("storage") or {}).get("work")):
        nst["storage"] = {**nst["storage"], "work": {k: v for k, v in work.items() if k not in ("public_units", "users")}}
    if isinstance(st, dict) and "crash_hold" in st:
        nst["crash_hold"] = [r for r in st["crash_hold"] if r["project"] in own_set
                             or (show_others and r["project"] not in (exclude_projs or ()))]
    if "log" in nh:
        nh["log"] = []
    if show_others:
        if "done" in nh and isinstance(nh["done"], list):
            nh["done"] = _trim_done(raw_done)
        if isinstance(nh.get("work_disk"), dict):
            nh["work_disk"] = dict(nh["work_disk"])
        if isinstance(nh.get("borrow"), dict):
            nh["borrow"] = _clean_host_borrow(nh["borrow"], own_set, admin=True)
        if isinstance(nh.get("renew"), dict):
            nh["renew"] = dict(nh["renew"])
        if isinstance(nh.get("member_weights"), dict):
            nh["member_weights"] = dict(nh["member_weights"])
        if not isinstance(st, dict):
            return cast(HostView, nh)
        _clean_admin_status(nst, st, own_set, raw_run, raw_ext, exclude_projs)
        if "watchdogs" in nst and not is_admin_borrow:
            nst["watchdogs"] = None
        if not is_admin_borrow and isinstance(st.get("guest"), dict) and isinstance(st["guest"].get("back"), list) and st["guest"]["back"]:
            nst["guest"] = {**st["guest"], "back": ["对方正在使用"]}
        if lite:
            _lite_plan_todo(nst)
        nh["status"] = nst
        return cast(HostView, nh)

    own_run_names = {j["name"] for j in raw_run + raw_ext if j.get("project") in own_set and j.get("name")}
    other_run_names = {j["name"] for j in raw_run + raw_ext if j.get("project") not in own_set and j.get("name")}
    own_run_pids = {j["pid"] for j in raw_run + raw_ext if j.get("project") in own_set and j.get("pid") is not None}
    own_all_names = own_run_names | {r["name"] for r in raw_done if r.get("project") in own_set and r.get("name")}

    if "done" in nh and isinstance(nh["done"], list):
        own_done = [_clean_done_row(r, own_all_names) for r in raw_done if r.get("project") in own_set]
        nh["done"] = _trim_done(own_done)
    if nh.get("project") and nh["project"] not in own_set and CP.caps_of_entry(h).source == "ephemeral":
        nh["project"] = None
    _clean_restricted_fields(nh, own_set, admin=admin)
    if board := nh.pop("shared_board", None):
        hid = h.get("id")
        if shared_views is None or hid in shared_views:
            nh["shared_board"] = {k: v for k, v in board.items() if k not in ("members", "member_weights", "user_stats", "my_stat")}
            nh["shared_board"].update((shared_views or {}).get(hid, {}))
    if not isinstance(st, dict):
        return cast(HostView, nh)
    people_res = people or _ProjectPeople({})
    _clean_restricted_jobs(nst, st, own_set, own_run_names, own_all_names, raw_run, raw_ext, vis_hosts, vis_pools,
                           people_res, h.get("id"), times or _RunTimes(st))
    _clean_restricted_resources(nst, st, own_set, vis_pools)
    for obj, key in ((nst, "running"), (nh, "done")):
        if obj.get(key):
            obj[key] = [{k: v for k, v in j.items() if k not in FAIR_FIELDS} for j in obj[key]]
    work = (st.get("storage") or {}).get("work")
    if (work or nh.get("work_disk")) and DK.local_by_person(h, work or {}):
        _hide_local_totals(nh, nst)
    if gate := nst.get("disk_gate"):
        nst["disk_gate"] = DK.public_disk_gate(gate)
    if isinstance(st.get("gpu_procs"), list):
        other_jobs_all = [j for j in raw_run + raw_ext if j.get("project") not in own_set]
        other_by_pid = {j["pid"]: j for j in other_jobs_all if j.get("pid") is not None}
        other_by_name: dict[str, list[dict]] = {}
        for j in other_jobs_all:
            if j.get("name"):
                other_by_name.setdefault(j["name"], []).append(j)
        clean_gp = []
        for p in st["gpu_procs"]:
            if not isinstance(p, dict):
                continue
            owner = p.get("owner")
            if owner == "keepalive":
                clean_gp.append(p)
            elif owner == "job":
                proj = p.get("project")
                jname = p.get("job")
                is_own = (proj in own_set) if proj else (
                    bool(jname) and jname in own_run_names and (jname not in other_run_names or p.get("pid") in own_run_pids)
                )
                if is_own:
                    clean_gp.append(p)
                else:
                    matched_j = other_by_pid.get(p.get("pid")) if p.get("pid") is not None else None
                    if matched_j is None and not proj and jname and len(other_by_name.get(jname) or ()) == 1:
                        matched_j = other_by_name[jname][0]
                    gp_proj = proj or (matched_j.get("project") if matched_j else None)
                    gp_shared = matched_j.get("shared") if matched_j else None
                    gp_person = people_res.person(gp_proj, h.get("id"), gp_shared) if gp_proj else None
                    item = {"uuid": p.get("uuid"), "mb": p.get("mb"), "owner": "other_job"}
                    if gp_person:
                        item["person"] = gp_person
                    clean_gp.append(item)
            else:
                item = {"uuid": p.get("uuid"), "mb": p.get("mb"), "owner": "other"}
                if p.get("ka"):
                    item["ka"] = True
                    for kf in ("hpid", "pid", "t0"):
                        if kf in p:
                            item[kf] = p[kf]
                clean_gp.append(item)
        nst["gpu_procs"] = clean_gp
    if "watchdogs" in nst and not is_admin_borrow:
        nst["watchdogs"] = None
    if not is_admin_borrow and isinstance(st.get("guest"), dict) and isinstance(st["guest"].get("back"), list) and st["guest"]["back"]:
        nst["guest"] = {**st["guest"], "back": ["对方正在使用"]}
    if lite:
        _lite_plan_todo(nst)
    elif "other_load" in nst:
        # 完整视图的匿名推演行也会被 worker.pure.other_load 计入，只补它看不到的积压。
        shown = other_load({**nst, "other_load": None}, own_set)
        nst["other_load"]["queued"] = max(0, nst["other_load"]["queued"] - shown["queued"])
    nh["status"] = nst
    return cast(HostView, nh)


def _occ_host_plan_pins(rows, plan_until, *, now=None, pin_plans=None, max_pins=8) -> set[int]:
    """首屏没有未来预测时，按卡选最早行。多卡共用行号，纯 CPU 独占一个槽位。"""
    first: dict[int | None, tuple[float, int]] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or row.get("st") != "plan":
            continue
        raw_t0, raw_t1 = row.get("t0"), row.get("t1")
        if not (isinstance(raw_t0, (int, float)) and not isinstance(raw_t0, bool) and math.isfinite(raw_t0)):
            continue
        if not (isinstance(raw_t1, (int, float)) and not isinstance(raw_t1, bool) and math.isfinite(raw_t1)):
            continue
        t0, t1 = float(raw_t0), float(raw_t1)
        if t1 <= t0 or (now is not None and t1 <= now):
            continue
        if t0 < plan_until or (pin_plans and (row.get("p"), row.get("n")) in pin_plans):
            return set()
        candidate = (t0, index)
        for slot in row.get("g") or (None,):
            if slot not in first or candidate < first[slot]:
                first[slot] = candidate
    return {index for _, index in heapq.nsmallest(max_pins, set(first.values()))}


def clean_occ(occ: dict | None, own_projects, *, now: float | None = None, since: float | None = None, people=None, times=None,
              keep_others: bool | set[str] | frozenset[str] = False, exclude_projs: set[str] | None = None,
              plan_from: float | None = None, plan_until: float | None = None, plan_only: bool = False,
              pin_plans: set[tuple[str | None, str | None]] | None = None, pin_hosts: bool = False, meta: dict | None = None,
              vis_pools: set[str] | None = None) -> dict:
    """时间线占卡/纯 CPU 占用投影的唯一实现（#442/#528/#550/#1187/#1235/#1253，/overview.json、/api/overview/occ.json 与 /p/<id>/events.json 共用）：
    - keep_others=False（普通用户缺省）：本人项目条目原样保留；非本人项目条目保留时间区间、卡位、状态与协作可见成员名 person（无法解析时为 None），
      将 p/n/lane 脱敏为 None/「他人占用」/None 并剥离 after 等依赖明细，绝不泄露他人项目/任务/车道名。
    - keep_others=True 或集合（仅命中的公共/算力池主机）：保留各人各项目的真实色块、项目名与任务名；未命中的他人个人共享机继续脱敏。
    - since 非空时裁剪掉已结束且 t1 < since 的历史条目，始终保留在跑（run）、推演（plan）与无 t1 的条目；
    - plan_from / plan_until / plan_only 控制未来推演（st == "plan"）按严格左闭右开时间窗 [plan_from, plan_until) 流式投影，
      pin_plans 保留等待表首屏有预计时刻的任务，pin_hosts 为没有未来预测的物理机补首块，均标 pinned=True。
      meta 精确汇总当前可见范围内的 plan_more 与 plan_end。"""
    if not isinstance(occ, dict):
        if meta is not None:
            meta["plan_more"] = False
            meta["plan_end"] = None
        return {}
    own = set(own_projects or ())
    keep_set = keep_others if isinstance(keep_others, (set, frozenset)) else None
    out: dict = {}
    plan_more = False
    plan_end: float | None = None
    first_page = not plan_only and plan_from is None
    for hid, rows in occ.items():
        if not isinstance(rows, list):
            continue
        keep_this = (str(hid) in keep_set) if keep_set is not None else bool(keep_others)
        host_pins: set[int] = set()
        if first_page and pin_hosts and plan_until is not None and not is_pool_id(hid):
            host_pins = _occ_host_plan_pins(rows, plan_until, now=now, pin_plans=pin_plans)
        cleaned = []
        for index, r in enumerate(rows):
            if not isinstance(r, dict):
                continue
            st = r.get("st")
            if "est_kind" in r and (st not in ("run", "plan") or r["est_kind"] not in ("rough", "overrun")):
                r = {k: v for k, v in r.items() if k != "est_kind"}
            t0 = r.get("t0")
            t1 = r.get("t1")
            is_plan = (st == "plan")
            if plan_only and not is_plan:
                continue
            is_pinned = False
            if is_plan:
                if isinstance(t1, (int, float)) and not isinstance(t1, bool) and math.isfinite(t1):
                    ft1 = float(t1)
                    if plan_end is None or ft1 > plan_end:
                        plan_end = ft1
                t0_val = float(t0) if isinstance(t0, (int, float)) and not isinstance(t0, bool) and math.isfinite(t0) else None
                if plan_from is not None and t0_val is not None and t0_val < plan_from:
                    continue
                if plan_until is not None and t0_val is not None and t0_val >= plan_until:
                    if index in host_pins or (first_page and pin_plans and (r.get("p"), r.get("n")) in pin_plans):
                        is_pinned = True
                    else:
                        plan_more = True
                        continue
            elif since is not None:
                if st not in ("run", "plan") and t1 is not None:
                    if not (isinstance(t1, (int, float)) and not isinstance(t1, bool) and math.isfinite(t1) and float(t1) >= since):
                        continue
            if keep_this and not (exclude_projs and (not r.get("p") or r["p"] in exclude_projs)):
                item = dict(r)
                if is_pinned:
                    item["pinned"] = True
                cleaned.append(item)
            elif r.get("p") in own:
                item = _clean_pool_refs(_clean_dependencies(r, own), vis_pools)
                if is_pinned:
                    item["pinned"] = True
                cleaned.append(item)
            else:
                timing = (times or {}).get(hid)
                eta = timing.occ(r) if timing and st == "run" else r.get("t1")
                if st == "run" and now is not None:
                    if r.get("stale_at"):
                        eta = t1
                    elif isinstance(eta, (int, float)) and _fin(eta):
                        eta = max(now, eta)
                item = {
                    **({"stale_at": r["stale_at"]} if st == "run" and "stale_at" in r else {}),
                    "person": people.person(r.get("p"), hid) if people else None,
                    "p": None,
                    "n": "他人占用",
                    "lane": None,
                    "t0": r.get("t0"),
                    **({"t1": eta} if _fin(eta) else {}),
                    "g": list(r.get("g") or []),
                    "st": r.get("st"),
                    **({"est_kind": r["est_kind"]} if "est_kind" in r else {}),
                    **({"pool_plan": True} if r.get("pool_plan") else {}),
                    **({"gpu_n": r["gpu_n"]} if r.get("pool_plan") and type(r.get("gpu_n")) is int else {}),
                    "other": True,
                }
                if is_pinned:
                    item["pinned"] = True
                cleaned.append(item)
        if not plan_only or cleaned:
            out[hid] = cleaned
    if meta is not None:
        meta["plan_more"] = plan_more
        meta["plan_end"] = plan_end
    return out


def _is_other_work(w: dict, person: str, borrowed: bool, other_jobs: set[str]) -> bool:
    """这条 sample.work 是否属于借用方/他人池任务（需脱敏）。保留 keepalive 与本人进程。"""
    if w.get("kind") == "keepalive":
        return False
    if w.get("label") in other_jobs:
        return True
    owner = w.get("owner")
    if owner and owner != person:
        return True
    if borrowed:
        if not owner:
            return True
        if any("labmon" in str(c) for c in (w.get("chain") or [])) or str(w.get("cwd") or "").startswith("/tmp/labmon"):
            return True
    return False


def _sanitize_work(w: dict, borrowed: bool) -> dict:
    """脱敏借用方/他人任务：仅保留 kind/mb/n/etime 与通用标签，剥离 names/cwd/chain/owner/rule/pid。"""
    return {"kind": w.get("kind"), "label": "借用方任务" if borrowed else "他人任务",
            "mb": w.get("mb"), "n": w.get("n"), "etime": w.get("etime")}


def _clean_srv(x: dict, person: str, snap: dict, acc: Access) -> dict:
    """一台本人持有的服务器按白名单投影（#211）：保留实时资源、保活守护、租期、逐小时条与借用人名；
    剥离 reserve/using/lease_cut/borrow.for/away；借用中与自用主机上的他人任务脱敏。"""
    out = {k: x[k] for k in SELF_FLEET_KEYS if k in x}
    b = x.get("borrow")
    active_borrow = isinstance(b, dict) and bool(b.get("since")) and not b.get("returned")
    if isinstance(b, dict):
        cb = {k: b[k] for k in SELF_BORROW_KEYS if k in b}
        if active_borrow and "returning" not in cb:
            he = next((h for h in snap.get("hosts") or [] if h.get("id") == x.get("id")), None)
            ret = ((he or {}).get("borrow") or {}).get("returning")
            if ret:
                cb["returning"] = ret
        out["borrow"] = cb
    else:
        out["borrow"] = None
    # 自用主机上跑着他人项目时，认出这些任务名并脱敏顶层 work 与 sample.work
    other_jobs: set[str] = set()
    if x.get("mine"):
        he = next((h for h in snap.get("hosts") or [] if h.get("id") == x.get("id")), None)
        other_jobs = {j.get("name") for j in ((he or {}).get("status") or {}).get("running") or []
                      if j.get("name") and j.get("project") and j.get("project") not in acc.projects}
        if "work" in x and isinstance(x["work"], list):
            out["work"] = [{"kind": "job", "label": "他人任务", "mb": w.get("mb")}
                           if w.get("kind") == "job" and w.get("label") in other_jobs else w
                           for w in x["work"]]
    smp = x.get("sample")
    if isinstance(smp, dict):
        ws = smp.get("work")
        if isinstance(ws, list) and (active_borrow or other_jobs):
            ws = [_sanitize_work(w, active_borrow) if _is_other_work(w, person, active_borrow, other_jobs) else w for w in ws]
            out["sample"] = {**smp, "work": ws}
        else:
            out["sample"] = smp
    else:
        out["sample"] = None
    return out


def _self_fleet(fl: dict | None, person: str | None, snap: dict, acc: Access) -> dict | None:
    """普通用户看到的本人持有服务器视图（#211）：仅保留 holder == person 的 servers 与 mine，
    顶层 ops=None、holders=[]、quota=None、scope="self"，unknown 仅留本人服务器项。未绑人员或名下无服务器返回 None。"""
    if not isinstance(fl, dict) or not person or fl.get("error"):
        return None
    servers = [_clean_srv(x, person, snap, acc) for x in fl.get("servers") or [] if isinstance(x, dict) and x.get("holder") == person]
    mine = [_clean_srv(x, person, snap, acc) for x in fl.get("mine") or [] if isinstance(x, dict) and x.get("holder") == person]
    if not servers and not mine:
        return None
    own_ids = {x["id"] for x in servers + mine}
    borrowed_ids = {x["id"] for x in servers if isinstance(x.get("borrow"), dict) and x["borrow"].get("since") and not x["borrow"].get("returned")}
    unknown = []
    for u in fl.get("unknown") or []:
        if u.get("id") not in own_ids:
            continue
        if u.get("id") in borrowed_ids:
            unknown.append({"id": u["id"], "holder": u.get("holder"), "kind": u.get("kind", "unknown"),
                            "label": u.get("label"), "mb": u.get("mb"), "n": u.get("n")})
        else:
            unknown.append(u)
    return {"scope": "self", "ops": None, "servers": servers, "mine": mine, "holders": [], "quota": None,
            "unknown": unknown, "interval": fl.get("interval"), "share": fl.get("share"), "names": fl.get("names")}


def _target_visible(target, pools, colab_pools):
    from . import colabpool as CLP
    pid = pool_id_of(target)
    return (pid is None or pools is None or pid in pools) and CLP.target_allowed(target, colab_pools)


def _clean_proj_compute(p: dict, *, hidden: set[str] | None = None, acc: Access | None = None,
                        my_pools: set[str] | None = None, my_colab_pools: set[str] | None = None,
                        lang: str = "zh-CN", joint_views: dict | None = None) -> dict:
    """先清除旧车道与算力摘要中的隐藏主机与未授权 Colab 池，再按成员权限裁剪池与静态主机（P1-9）。"""
    from . import colabpool as CLP
    blocked = acc.hidden if acc is not None else hidden
    mcp = my_colab_pools

    if blocked or mcp is not None or p.get("pool_alerts") or joint_views:
        p = dict(p)
        pool_meta = p.pop("pool_alerts_i18n", {})
        orig_msgs = p.get("alert_msgs") or []
        raw_meta = p.pop("alert_msgs_i18n", None)
        base_meta: list[Any] = list(raw_meta) if isinstance(raw_meta, list) else [None] * len(orig_msgs)
        for pool, (count, messages) in p.pop("pool_alerts", {}).items():
            if CLP.target_allowed(pool, mcp):
                p["alerts"] += count
                p["alert_msgs"] = (p["alert_msgs"] + messages)[:8]
                pm = pool_meta.get(pool) if isinstance(pool_meta, dict) else None
                add_m: list[Any] = list(pm) if isinstance(pm, list) else [None] * len(messages)
                base_meta = (base_meta + add_m)[:8]
        if any(base_meta):
            p["alert_msgs_i18n"] = base_meta
        for key in ("lanes", "quiet"):
            if isinstance(p.get(key), list):
                p[key] = [
                    _joint_row(ln, joint_views or {}, acc.hosts if acc else None) if isinstance(ln, dict) else ln for ln in p[key]
                    if not isinstance(ln, dict) or (
                        (not blocked or str(ln.get("host")) not in blocked)
                        and all(_target_visible(ln.get(k), my_pools, mcp) for k in ("host", "shared", "id"))
                        and (my_pools is None or not isinstance(ln.get("shared"), str)
                             or ln["shared"] == DOMAIN or ln["shared"] in my_pools or CLP.is_colab_pool_id(ln["shared"]))
                    )
                ]
    p = _localize_project_alert(p, lang)
    c = p.get("compute")
    if not isinstance(c, dict):
        return p
    if my_pools is not None and acc is None and "pools" in c:
        c = dict(c, pools=[x for x in c["pools"] if x in my_pools])
    if my_pools is not None and "pool_job_limits" in c:
        limits = c["pool_job_limits"]
        c = dict(c, pool_job_limits={i: n for i, n in limits.items() if i in my_pools} if isinstance(limits, dict) else {})
    if my_pools is not None and "joint_groups" in c:
        from . import pool as PO
        if "pool_groups" in c:
            ready = {pid for group in c["joint_groups"] for pid in group if pid in my_pools}
            groups = [ids for group in c["pool_groups"] if (ids := [x for x in group if x in my_pools])]
            c = dict(c, **PO.submission_options(groups, ready))
        else:
            c = dict(c, joint_groups=[ids for group in c["joint_groups"] if len(ids := [x for x in group if x in my_pools]) >= 2])
    if blocked or mcp is not None:
        c = dict(c)
        if blocked:
            for k in ("static_hosts", "pool_hosts", "borrowed_hosts", "hosts", "configured", "stale"):
                if isinstance(c.get(k), list):
                    c[k] = [x for x in c[k] if str(x) not in blocked]
        if mcp is not None:
            if isinstance(c.get("colab_pools"), list):
                c["colab_pools"] = [x for x in c["colab_pools"] if CLP.target_allowed(str(x), mcp)]
            for k in ("configured", "stale", "effective"):
                if isinstance(c.get(k), list):
                    c[k] = [x for x in c[k] if _target_visible(str(x), my_pools, mcp)]
    if acc is None:
        return {**p, "compute": c}
    mp = my_pools or set()
    nc = dict(c)
    nc["static_hosts"] = [x for x in c.get("static_hosts") or [] if str(x) in acc.allowed]
    nc["pools"] = [x for x in c.get("pools") or [] if str(x) in mp]
    nc["pool_hosts"] = [x for x in c.get("pool_hosts") or [] if str(x) in acc.hosts]
    nc["borrowed_hosts"] = [x for x in c.get("borrowed_hosts") or [] if str(x) in acc.hosts]
    nc["hosts"] = [x for x in c.get("hosts") or [] if str(x) in acc.hosts]
    if isinstance(c.get("configured"), list):
        keep = set(nc["static_hosts"]) | {f"pool:{x}" for x in nc["pools"]} | set(nc["pools"]) | set(nc.get("colab_pools") or []) | set(nc.get("stale") or [])
        if len(mp) == 1 and nc["pools"]:
            keep.add("pool")
        nc["configured"] = [x for x in c["configured"] if str(x) in keep]
    return {**p, "compute": nc}


def _admin_detail_hosts(who: Ident, snap: dict | None, vis_hosts: set[str]) -> set[str]:
    """管理员视角下允许保留各人项目占用明细的主机 ID 集合（唯一实现，#550）：
    严格限定为管理员具有管理权的可见公共主机、算力池主机、临时主机与本人主机（复用 can_manage_host，配置优先于快照）；
    他人显式共享给管理员的个人独立主机（owner 非空且非当前管理员）不在其中，继续按仅本人项目脱敏。"""
    if full_view(who):
        return vis_hosts
    cfg_by_id: dict[str, dict] = {}
    try:
        for h in user_hosts():
            if h.get("id"):
                cfg_by_id[str(h["id"])] = h
    except ConfigError:
        pass
    snap_by_id = {
        str(h["id"]): h
        for h in ((snap or {}).get("hosts") or [])
        if isinstance(h, dict) and h.get("id")
    }
    out: set[str] = set()
    for hid in vis_hosts:
        ref = cfg_by_id.get(hid) or snap_by_id.get(hid)
        if ref is None or CP.caps_of_entry(ref).source == "ephemeral" or can_manage_host(who, ref):
            out.add(hid)
    return out


def _host_projects(h: Mapping[str, Any]) -> set[str]:
    """提取单台主机快照上本机实际出现的项目 ID（不含跨主机汇总的 status.share，防止共享 worker_home 串入纯私有项目，#550）。"""
    pids: set[str] = set()
    for r in h.get("done") or []:
        if isinstance(r, dict) and r.get("project"):
            pids.add(str(r["project"]))
    st = h.get("status")
    if not isinstance(st, dict):
        return pids
    for key in ("running", "external", "waiting", "queues", "todo", "voided"):
        for item in st.get(key) or []:
            if isinstance(item, dict) and item.get("project"):
                pids.add(str(item["project"]))
    for ln in (st.get("plan") or {}).get("lanes") or []:
        if isinstance(ln, dict) and ln.get("project"):
            pids.add(str(ln["project"]))
    for gp in st.get("gpu_procs") or []:
        if isinstance(gp, dict) and gp.get("project"):
            pids.add(str(gp["project"]))
    return pids


def _admin_private_projects(snap: dict | None, own_projects: set[str], detail_hosts: set[str]) -> set[str]:
    """计算仅在非 detail_hosts（隐藏私有主机 + 他人个人共享机）上出现的纯私有项目集合（唯一实现，#550），
    供 _clean_host（裁剪共享 worker_home 公共机的 status.share）与 _clean_sched 共用。"""
    if not isinstance(snap, dict):
        return set()
    pub_projs: set[str] = set()
    priv_projs: set[str] = set()
    for h in snap.get("hosts") or []:
        if not isinstance(h, dict) or not h.get("id"):
            continue
        if str(h["id"]) in detail_hosts:
            pub_projs |= _host_projects(h)
        else:
            priv_projs |= _host_projects(h)
    for hid, rows in (snap.get("occ") or {}).items():
        if not isinstance(rows, list):
            continue
        target = pub_projs if str(hid) in detail_hosts else priv_projs
        for r in rows:
            if isinstance(r, dict) and not r.get("pool_plan") and r.get("p"):
                target.add(str(r["p"]))
    for x in snap.get("regs") or []:
        if not isinstance(x, dict):
            continue
        target = pub_projs if str(x.get("host")) in detail_hosts else priv_projs
        for q in x.get("queues") or []:
            if isinstance(q, dict) and q.get("project"):
                target.add(str(q["project"]))
    return priv_projs - pub_projs - own_projects


def _clean_sched_flag(flag, allowed_hosts: set[str]):
    """过滤调度项 focus / paused 中不可见主机的 hosts 与 by 引用（#550）。"""
    if not isinstance(flag, dict):
        return flag
    hs = flag.get("hosts")
    if not isinstance(hs, list):
        return dict(flag)
    kept = [h for h in hs if str(h) in allowed_hosts]
    if not kept:
        return None
    nf = {**flag, "hosts": kept}
    if isinstance(flag.get("by"), dict):
        nf["by"] = {k: v for k, v in flag["by"].items() if str(k) in allowed_hosts}
    return nf


def _clean_sched_flags(row: dict, allowed_hosts: set[str]) -> None:
    """只更新调度行的投影副本，撤权后不能从暂停与优先标记恢复主机名。"""
    for key in ("focus", "paused"):
        if key in row:
            row[key] = _clean_sched_flag(row[key], allowed_hosts)


def _attach_sched_totals(row: dict, snap_totals: Mapping[str, Any]) -> None:
    """透传本人调度行有效的 totals 独立副本；原行缺失或非法时回退 snap.projects 兜底，两者均无效则剥离脏字段（#1131）。"""
    cloned = DB.clone_project_totals(row.get("totals"))
    if cloned is not None:
        row["totals"] = cloned
        return
    pid = str(row.get("id") or "")
    fb = DB.clone_project_totals(snap_totals.get(pid)) if pid else None
    if fb is not None:
        row["totals"] = fb
    else:
        row.pop("totals", None)


def _merge_sched_host_totals(raw_by_host: object, allowed_hosts: set[str]) -> dict[str, Any] | None:
    """按允许主机集合（detail_hosts）从内部原始精度 totals_by_host 精确合并非本人项目 totals（#1131）。
    无任何有效可见主机记录时返回 None，绝不回退全量 totals 或 snap.projects。"""
    if not isinstance(raw_by_host, Mapping) or not allowed_hosts:
        return None
    picked = [
        cloned
        for hid, raw in raw_by_host.items()
        if isinstance(hid, str) and hid and hid in allowed_hosts
        and (cloned := DB.clone_project_totals(raw, keep_precision=True)) is not None
        and (cloned["gpu_h"] > 0.0 or cloned["cpu_h"] > 0.0 or cloned["jobs"] > 0)
    ]
    if not picked:
        return None
    merged = DB.merge_project_totals(picked)
    if merged["gpu_h"] <= 0.0 and merged["cpu_h"] <= 0.0 and merged["jobs"] <= 0:
        return None
    return cast(dict[str, Any], merged)


class _ScopedDict(dict):
    """带进程内隐式查看者上下文的字典子类：JSON 序列化与 dict 等值比较零额外字段，仅供 U.view 二次投影核对查看者归属（#1151）。"""
    __slots__ = ("_viewer",)

    def __init__(self, data: Mapping[str, Any], viewer: str | None = None):
        super().__init__(data)
        self._viewer = viewer


def _hidden_sched_counts(snap: dict, detail_hosts: set[str], pool_only: bool) -> tuple[dict, dict, dict]:
    """扣掉仅出现在不可见主机上的行。联合清单的另一份副本仍可见时保留。"""
    hidden: set[str] = set()
    priv_cards: dict[str, float] = {}
    priv_queued: dict[str, int] = {}
    priv_waiting: dict[str, int] = {}
    for h in snap.get("hosts") or []:
        if not isinstance(h, dict) or not h.get("id") or str(h["id"]) in detail_hosts or CP.caps_of_entry(h).source == "ephemeral":
            continue
        st = h.get("status")
        if not isinstance(st, dict):
            continue
        if pool_only and not (h.get("pool_id") or (st.get("share") or {}).get("pool")):
            continue
        for r in (st.get("share") or {}).get("run") or []:
            if isinstance(r, (list, tuple)) and len(r) >= 2 and r[0]:
                pid = str(r[0])
                priv_cards[pid] = priv_cards.get(pid, 0.0) + float(r[1] or 0)
        hidden.add(str(h["id"]))
    if hidden:
        entries = {h["id"]: h for h in snap.get("hosts") or () if h.get("id")}
        rows = PV.QueueRows(entries)
        scope = hidden | detail_hosts
        counts = rows.counts(scope, set())
        visible = rows.counts(detail_hosts, set())
        for pid, (queued, waiting) in counts.items():
            q, w = visible.get(pid, (0, 0))
            if queued > q:
                priv_queued[pid] = queued - q
            if waiting > w:
                priv_waiting[pid] = waiting - w
    return priv_cards, priv_queued, priv_waiting


def _sched_rows(base: dict, projects: list[dict]) -> dict:
    """汇总只计本次投影可见的项目。"""
    if "unique_queued" in base:
        base = dict(base, unique_queued=sum(p.get("queued") or 0 for p in projects))
    return dict(base, projects=projects)


def _clean_sched(sc: dict | None, own_projects: set[str], *, keep_others: bool = False,
                 detail_hosts: set[str] | None = None, vis_hosts: set[str] | None = None,
                 snap: dict | None = None, exclude_projs: set[str] | None = None,
                 viewer_key: str | None = None) -> dict | None:
    """调度卡投影的唯一实现（#441/#455/#479/#550/#832/#1131，管理员与普通用户共用）：
    - 普通用户（keep_others=False）：projects 仅保留 id in own_projects，并基于全站活跃人员附纯匿名 people_n（有自定义权重时附 people_w）及竞争期活跃人数 cpeople_n / 竞争期活跃总权重 cpeople_w，不泄露他人身份与明细；
    - 管理员（keep_others=True）：按可见公共/算力池主机范围（detail_hosts）保留各人各项目的权重、卡·时与排队明细，
      排除仅在他人私有主机或他人个人共享机上运行的项目，扣减非 detail_hosts 的 cards/queued/waiting 贡献，并裁剪 focus/paused 中不可见主机引用；
      本人项目保留完整 totals，非本人项目仅按 detail_hosts 从内部 totals_by_host 精确合并，零历史私有机泄露；所有投影结果一律剥离内部 totals_by_host。"""
    if not isinstance(sc, dict):
        return sc
    arch_comp_raw = sc.get("_arch_comp")
    arch_comp: dict[Any, tuple[float, float]] = arch_comp_raw if isinstance(arch_comp_raw, dict) else {}
    corrupt_raw = sc.get("_corrupt_pks")
    corrupt_pks: set[Any] = set(corrupt_raw) if isinstance(corrupt_raw, (list, set, tuple)) else set()
    sc_base = {k: v for k, v in sc.items() if k not in ("_arch_comp", "_corrupt_pks")}
    all_ps = [p for p in (sc.get("projects") or []) if isinstance(p, dict)]
    snap_totals: dict[str, Any] = {}
    if isinstance(snap, dict):
        for sp in snap.get("projects") or []:
            if isinstance(sp, dict) and sp.get("id") and "totals" in sp:
                snap_totals[str(sp["id"])] = sp["totals"]
    contended = bool(sc.get("contended"))
    act_pw: dict = {}
    cact_pw: dict = {}
    cact_entries: dict[Any, tuple[float, float]] = {}
    for p in all_ps:
        pk = p.get("pk")
        v = p.get("pw", 1)
        pw = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 1.0
        busy = bool(p.get("cards") or p.get("queued") or p.get("waiting"))
        gpu_busy = bool(p["gpu_active"]) if "gpu_active" in p else busy
        if ((p.get("use") or 0) > 0.005 or busy) and pk not in act_pw:
            act_pw[pk] = pw
        if ((p.get("puse") or 0) > 0.005 or (contended and gpu_busy)) and pk not in cact_pw:
            cact_pw[pk] = pw
            pv = p.get("puse")
            pf = float(pv) if isinstance(pv, (int, float)) and not isinstance(pv, bool) and math.isfinite(pv) else 0.0
            cact_entries[pk] = (pf, pw)
    already_redacted = bool(sc.get("redacted")) or (
        "people_n" in sc and (
            int(sc.get("people_n") or 0) > len(act_pw)
            or int(sc.get("cpeople_n") or 0) > len(cact_pw)
        )
    )
    if already_redacted:
        prev_viewer = getattr(sc, "_viewer", None)
        if not keep_others:
            proven_same = (
                (viewer_key is not None and prev_viewer == viewer_key)
                or (prev_viewer is None and bool(all_ps) and all(p.get("id") in own_projects for p in all_ps))
            )
            if proven_same:
                rows = []
                for p in all_ps:
                    np = dict(p)
                    np.pop("totals_by_host", None)
                    if vis_hosts is not None:
                        _clean_sched_flags(np, vis_hosts)
                    _attach_sched_totals(np, snap_totals)
                    rows.append(np)
                return _ScopedDict({**_sched_rows(sc_base, rows), "redacted": True}, viewer=viewer_key)
        out_zero = {k: v for k, v in sc_base.items() if k not in ("people_w", "redacted")}
        if keep_others:
            return {**_sched_rows(out_zero, []), "people_n": 0, "cpeople_n": 0, "cpeople_w": 0.0, "crank_n": 0}
        return _ScopedDict({**_sched_rows(out_zero, []), "people_n": 0, "cpeople_n": 0, "cpeople_w": 0.0, "crank_n": 0, "redacted": True}, viewer=viewer_key)

    people_n = len(act_pw)
    has_pw = any(abs(v - 1.0) >= 1e-6 for v in act_pw.values())
    has_upstream_crank = (
        isinstance(sc.get("crank_n"), int)
        and not isinstance(sc.get("crank_n"), bool)
        and all("crank" in p for p in all_ps)
    )
    up_cn = sc.get("cpeople_n")
    up_cw = sc.get("cpeople_w")
    if (has_upstream_crank
            and isinstance(up_cn, int) and not isinstance(up_cn, bool) and up_cn >= 0
            and isinstance(up_cw, (int, float)) and not isinstance(up_cw, bool) and math.isfinite(up_cw) and up_cw >= 0):
        cpeople_n = up_cn
        cpeople_w = round(float(up_cw), 3)
    else:
        cpeople_n = len(cact_pw)
        cpeople_w = round(sum(cact_pw.values()), 3)
    all_ranks = {} if has_upstream_crank else fair_ranks(cact_entries)
    all_crank_n = int(sc["crank_n"]) if has_upstream_crank else (len(cact_entries) if len(cact_entries) >= 2 else 0)
    extra_sc = {
        **({"people_w": round(sum(act_pw.values()), 3)} if has_pw else {}),
        "cpeople_n": cpeople_n,
        "cpeople_w": cpeople_w,
        "crank_n": all_crank_n,
    }
    if not keep_others:
        rows = []
        for p in all_ps:
            if p.get("id") not in own_projects:
                continue
            np = dict(p)
            np.pop("totals_by_host", None)
            if not has_upstream_crank:
                np["crank"] = all_ranks.get(p.get("pk")) if all_crank_n >= 2 else None
            if vis_hosts is not None:
                _clean_sched_flags(np, vis_hosts)
            _attach_sched_totals(np, snap_totals)
            rows.append(np)
        return _ScopedDict({**_sched_rows(sc_base, rows), "people_n": people_n, **extra_sc, "redacted": True}, viewer=viewer_key)
    if detail_hosts is None or snap is None:
        rows = []
        for p in all_ps:
            np = dict(p)
            np.pop("totals_by_host", None)
            if not has_upstream_crank:
                np["crank"] = all_ranks.get(p.get("pk")) if all_crank_n >= 2 else None
            if str(p.get("id") or "") in own_projects:
                _attach_sched_totals(np, snap_totals)
            else:
                np.pop("totals", None)
            rows.append(np)
        return {**_sched_rows(sc_base, rows), "people_n": people_n, **extra_sc}

    exclude = _admin_private_projects(snap, own_projects, detail_hosts) if exclude_projs is None else exclude_projs
    pool_only = bool(sc.get("pool_only"))
    priv_cards, priv_queued, priv_waiting = _hidden_sched_counts(snap, detail_hosts, pool_only)

    from . import fleet as F

    detail_entries = [
        h for h in (snap.get("hosts") or [])
        if isinstance(h, dict) and h.get("id") and str(h["id"]) in detail_hosts
        and CP.caps_of_entry(h).source != "ephemeral"
        and (not pool_only or bool(h.get("pool_id") or ((h.get("status") or {}).get("share") or {}).get("pool")))
    ]
    vis_gpu_run, vis_gpu_wait = F.scope_gpu_active_projects(detail_entries)
    vis_gpu_active = vis_gpu_run | vis_gpu_wait
    own_hosts = vis_hosts if vis_hosts is not None else detail_hosts
    kept_ps = []
    gpu_active_changed = False
    for p in all_ps:
        pid = str(p.get("id") or "")
        if not pid or pid in exclude:
            continue
        np = dict(p)
        raw_bh = np.pop("totals_by_host", None)
        allowed_h = own_hosts if pid in own_projects else detail_hosts
        _clean_sched_flags(np, allowed_h)
        if pid not in own_projects:
            if pid in priv_cards and isinstance(np.get("cards"), (int, float)):
                np["cards"] = round(max(0.0, float(np["cards"]) - priv_cards[pid]), 2)
            if pid in priv_queued and isinstance(np.get("queued"), int):
                np["queued"] = max(0, np["queued"] - priv_queued[pid])
            if pid in priv_waiting and isinstance(np.get("waiting"), int):
                np["waiting"] = max(0, np["waiting"] - priv_waiting[pid])
            if "gpu_active" in np:
                new_ga = bool(np["gpu_active"]) and pid in vis_gpu_active
                if bool(np["gpu_active"]) != new_ga:
                    gpu_active_changed = True
                np["gpu_active"] = new_ga
            merged_tot = _merge_sched_host_totals(raw_bh, detail_hosts)
            if merged_tot is not None:
                np["totals"] = merged_tot
            else:
                np.pop("totals", None)
        else:
            _attach_sched_totals(np, snap_totals)
        kept_ps.append(np)
    if has_upstream_crank and not exclude and not priv_cards and not priv_queued and not priv_waiting and not gpu_active_changed:
        return {**_sched_rows(sc_base, kept_ps), "people_n": people_n, **extra_sc, "crank_n": all_crank_n}
    vis_entries: dict[Any, tuple[float, float]] = {}
    for pk_a, pair_a in arch_comp.items():
        if pk_a in corrupt_pks:
            continue
        if isinstance(pair_a, (list, tuple)) and len(pair_a) == 2:
            pv_a, pw_a = pair_a
            if isinstance(pv_a, (int, float)) and isinstance(pw_a, (int, float)) and math.isfinite(pv_a) and math.isfinite(pw_a) and pw_a > 0:
                vis_entries[pk_a] = (float(pv_a), float(pw_a))
    for np in kept_ps:
        pk = np.get("pk")
        if pk in corrupt_pks:
            continue
        v = np.get("pw", 1)
        pw = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 1.0
        busy = bool(np.get("cards") or np.get("queued") or np.get("waiting"))
        gpu_busy = bool(np["gpu_active"]) if "gpu_active" in np else busy
        if ((np.get("puse") or 0) > 0.005 or (contended and gpu_busy)) and pk not in vis_entries:
            pv = np.get("puse")
            pf = float(pv) if isinstance(pv, (int, float)) and not isinstance(pv, bool) and math.isfinite(pv) else 0.0
            vis_entries[pk] = (pf, pw)
    vis_ranks = fair_ranks(vis_entries)
    vis_crank_n = len(vis_entries) if len(vis_entries) >= 2 else 0
    for np in kept_ps:
        np["crank"] = vis_ranks.get(np.get("pk")) if vis_crank_n >= 2 else None
    vis_cpeople_n = len(vis_entries)
    vis_cpeople_w = round(sum(w for _, w in vis_entries.values()), 3)
    return {**_sched_rows(sc_base, kept_ps), "people_n": people_n, **extra_sc,
            "cpeople_n": vis_cpeople_n, "cpeople_w": vis_cpeople_w, "crank_n": vis_crank_n}


def _clean_admin_wake(wake: list | None, adm_projs: set[str], hidden: set[str], *, my_colab_pools: set[str] | None = None) -> list:
    """管理员快照 wake 裁剪：仅保留系统级及命中 admin_projects 且不在隐藏主机或未授权 Colab 池上的唤醒消息。"""
    out: list = []
    for w in wake or []:
        if not isinstance(w, dict) or w.get("what") == "maintenance":
            continue
        if w.get("host"):
            from . import colabpool as CLP
            if str(w["host"]) in hidden or not CLP.target_allowed(str(w["host"]), my_colab_pools):
                continue
        job = w.get("job")
        if isinstance(job, (list, tuple)) and job and job[0] and job[0] not in adm_projs:
            continue
        ps = w.get("projects")
        if isinstance(ps, list) and ps:
            kept = [p for p in ps if p in adm_projs]
            if not kept:
                continue
            out.append({**w, "projects": kept})
        else:
            out.append(w)
    return out


def _occ_now(snap: dict | None) -> float:
    """按快照 generated 提取确定性基准时刻（同快照 ETag 一致）。"""
    gen = (snap or {}).get("generated")
    return float(gen) if isinstance(gen, (int, float)) and not isinstance(gen, bool) and math.isfinite(gen) else time.time()


def _occ_since(snap: dict | None, days: float) -> float:
    """按快照 generated 计算 occ 时间窗起点，保证同一快照与同一 days 产物与 ETag 确定一致（#528）。"""
    return _occ_now(snap) - float(days) * 86400.0


def _occ_pin_plans(snap: dict | None, vis_hosts: set[str], vis_pools: set[str] | frozenset[str] | None = None) -> set[tuple[str | None, str | None]]:
    """收集等待表首屏（可见池 queue.items 与可见主机 waiting 已排位项）中有预计开跑时刻的 (project, name) 保底集合，
    防止高排位晚开跑任务因超出首屏未来时间窗而被隐藏（#1253）。"""
    pins: set[tuple[str | None, str | None]] = set()
    if not isinstance(snap, dict):
        return pins
    pool_filter = set(vis_pools) if vis_pools is not None else None
    for p in (snap.get("pool") or {}).get("pools") or []:
        if not isinstance(p, dict):
            continue
        if pool_filter is not None and p.get("id") not in pool_filter:
            continue
        for w in (p.get("queue") or {}).get("items") or []:
            if isinstance(w, dict) and w.get("name") and _fin(w.get("start")) and not w.get("hold"):
                pins.add((w.get("project"), str(w["name"])))
    for h in snap.get("hosts") or []:
        if not isinstance(h, dict) or str(h.get("id") or "") not in vis_hosts:
            continue
        for w in ((h.get("status") or {}).get("waiting") or []):
            if isinstance(w, dict) and w.get("name") and isinstance(w.get("pos"), dict) and _fin(w.get("start")) and not w.get("hold"):
                pins.add((w.get("project"), str(w["name"])))
    return pins


def _view_scope(who: Ident, snap: dict | None, acc: Access | None = None) -> tuple[set[str], set[str], set[str], Access | None, set[str]]:
    """计算当前查看者在全局快照中的唯一可见范围（#528，view / view_host_series / view_occ / project_events_view 共用）：
    返回 (own_projects, vis_hosts, occ_hosts, acc_or_none, hidden)。"""
    if who.role == "admin":
        adm_projs = set(PJ.registered()) if full_view(who) else admin_projects(who)
        hidden = set() if full_view(who) else _host_visibility(who, snap, adm_projs)[0]
        vis_hosts = {str(h.get("id")) for h in (snap or {}).get("hosts") or []
                     if isinstance(h, dict) and h.get("id") and str(h.get("id")) not in hidden}
        return adm_projs, vis_hosts, vis_hosts, None, hidden
    acc = acc or access(who, snap)
    vis_hosts = {str(h.get("id")) for h in (snap or {}).get("hosts") or []
                 if isinstance(h, dict) and h.get("id") and str(h.get("id")) in acc.hosts}
    return acc.projects, vis_hosts, acc.hosts, acc, acc.hidden


def _storage_hosts(who: Ident, acc: Access, pools: dict | None = None) -> set[str]:
    """存储路径和用量只给仍获授权的主机。历史项目车道只提供状态可见性。"""
    from . import pool as PO
    try:
        usable = acc.allowed | PO.user_pool_hosts(who, pools)
    except ConfigError:
        usable = acc.allowed
    return (usable & acc.hosts) - acc.hidden


def _domain_sources(who: Ident, snap: dict, acc: Access | None) -> list[dict]:
    """仅当前配置授权的主挂载、附加挂载与独立机，旧车道不能恢复已撤权限。"""
    dk = snap.get("disk") or {}
    if not dk.get("domains") and dk.get("domain_id") in (None, DK.LEGACY_DOMAIN):
        return [dk] if dk else []
    configured = {h["id"]: h for h in active_hosts()}
    if who.role == "admin":
        usable = {hid for hid, h in configured.items() if not is_other_private_host(h, who)}
    else:
        usable = _storage_hosts(who, acc or access(who, snap))
    allowed = set()
    for hid in usable:
        h = configured.get(hid)
        if not h:
            continue
        if CP.host_caps(h).home[0] == "shared":
            allowed.add(storage.storage_domain_id(h))
            allowed.update(h.get("read_storage") or ())
        elif CP.host_caps(h).home[0] == "local":
            allowed.add("local:" + hid)
    shared = [d for d in DK.shared_views(dk) if d.get("domain_id") in allowed or d.get("domain_id") == DK.LEGACY_DOMAIN]
    local = [d for d in dk.get("domains", ()) if d.get("kind") == "local" and d.get("domain_id") in allowed
             and d.get("domain_id") == "local:" + str(d.get("host"))]
    # 外挂盘挂点可能回退到个人目录。受限视图也不返回全机工作目录总量。
    for d in local:
        full = who.role == "admin" and can_manage_host(who, configured[d["host"]])
        if not full:
            d = {k: v for k, v in d.items() if k not in ("ext_mounts", "work_b")}
        shared.append(dict(d, full=full))
    return shared


def personal_disk(who: Ident, snap: dict) -> dict | None:
    """旧命令只展示第一块获准的共享盘。管理员同样只投影本人。"""
    base = next((d for d in _domain_sources(who, snap, None) if d.get("kind") != "local"), None)
    return DK.person_storage(person_of(who.name)[0], {**snap, "disk": base}, user=who.name) if base else None


def _view_disk(who: Ident, snap: dict | None, own_projs: set[str], *, acc: Access | None = None,
               person: str | None = None, lite: bool = False, domain: str | None = None) -> dict | None:
    dk = (snap or {}).get("disk")
    if not snap or not isinstance(dk, dict) or not dk.get("domains") and not dk.get("domain_id"):
        if domain and (domain != DK.LEGACY_DOMAIN or not dk):
            raise Denied(404, "存储项不可见或不存在")
        return _view_one_disk(who, snap, own_projs, acc=acc, person=person, lite=lite)
    domains = _domain_sources(who, snap, acc)
    base = next((d for d in domains if d.get("kind") != "local" and (not domain or d.get("domain_id") == domain)), None)
    if domain and not base:
        raise Denied(404, "存储项不可见或不存在")
    if not domains:
        return None
    out = _view_one_disk(who, {**snap, "disk": base}, own_projs, acc=acc, person=person, lite=lite) if base else {}
    return {**(out or {}), "domains": [DK.domain_summary(d) for d in domains]}


def storage_views(who: Ident, snap: dict, domain: str | None) -> list[dict]:
    """先裁剪，再构树、检索、分页。内部标志只供查询和管理操作使用。"""
    projects, _, _, acc, _ = _view_scope(who, snap)
    person, _ = person_of(who.name)
    hosts = {h["id"]: h for h in snap.get("hosts", ())}
    configured = {h["id"]: h for h in active_hosts()}
    views = []
    for src in _domain_sources(who, snap, acc):
        key = src.get("domain_id") or DK.LEGACY_DOMAIN
        if domain and key != domain:
            continue
        full = who.role == "admin"
        if src.get("kind") == "local":
            hid = src["host"]
            e, cfg = hosts.get(hid), configured.get(hid)
            if not e or not cfg or is_other_private_host(e, who):
                continue
            full = src["full"]
            d = DK.local_view(src, e, cfg, None if full else projects, viewer=who.name)
        else:
            d = _view_one_disk(who, {**snap, "disk": src}, projects, acc=acc, person=person)
            if not d:
                continue
            wh = DK._worker_home_dirs(src.get("root"), list(hosts.values()), domain_id=key, snap_wh_dirs=src.get("worker_home_dirs"),
                                      public_dirs=src.get("public_dirs"))
            d["worker_home_dirs"] = sorted(wh)
            d["owners_set"] = DK.settings(domain_id=key)["owners"]
            if full:
                accounts = _read()["users"]
                d["owners"] = [dict(o, mine=not o.get("public") and o["name"] in accounts
                                    and all(d["owners_set"].get(seg, o["name"]) == o["name"] for seg in o.get("dirs", ())))
                               for o in d.get("owners", [])]
            else:
                d["owners"] = [dict(o, mine=not o.get("public")) for o in d.get("owners", [])]
        d.update(domain_id=key, full=full, projects_visible=projects)
        views.append(d)
    if domain and not views:
        raise Denied(404, "存储项不可见或不存在")
    return views


def _view_one_disk(who: Ident, snap: dict | None, own_projs: set[str], *, acc: Access | None = None,
               person: str | None = None, lite: bool = False) -> dict | None:
    """共享盘视图投影的唯一内部实现（#528、#938，view 与 view_disk 共用）：
    管理员保留完整共享盘（ours 按 own_projs 过滤）；普通用户经 disk.person_storage 仅留本人部分、只读脱敏公共资源分组与可见 scanner/ours；
    lite=True 且存在 hist 或 owners[].units 时剥离全部条目（含本人与公共分组）的重型明细并标 detail_omitted=True。"""
    if not snap:
        return None
    dk = snap.get("disk")
    if who.role == "admin":
        if not isinstance(dk, dict):
            return dk
        if isinstance(dk.get("ours"), dict):
            ours = dk["ours"]
            d = {
                **dk,
                "ours": {
                    **ours,
                    "dirs": [x for x in ours.get("dirs") or [] if isinstance(x, dict) and x.get("p") in own_projs],
                    "projects": {k: v for k, v in (ours.get("projects") or {}).items() if k in own_projs},
                },
            }
        else:
            d = dict(dk)
    else:
        acc = acc or access(who, snap)
        d = DK.person_storage(person, snap, user=who.name)
        if isinstance(d, dict) and isinstance(dk, dict):
            totals = DK.member_totals(snap, _storage_hosts(who, acc))
            if totals:
                d["by_person"] = totals
            if dk.get("scanner") in acc.hosts:
                d["scanner"] = dk["scanner"]
            if isinstance(dk.get("ours"), dict) and "owners" in d:
                # 旧项目登记不能在改归和快照刷新之间重新暴露目录。
                allowed = acc.projects
                if dk.get("domain_id") and dk.get("root"):
                    # 未归属的旧项目以登记主人为准，显式改归实时生效。
                    before = dk.get("owners_set") or {}
                    current = DK.settings(domain_id=dk["domain_id"])["owners"]
                    dirs = {seg for o in d.get("owners", []) if not o.get("public") for seg in o.get("dirs", [])}
                    hidden = (set(before) | set(current)) - dirs
                    allowed = {pid for pid, p in dk["ours"].get("projects", {}).items() if pid in acc.projects and
                               not any(DK.shared_top_dir(r, dk["root"], allow_nested=True) in hidden for r in p.get("roots") or ())}
                d["ours"] = {
                    "dirs": [x for x in dk["ours"].get("dirs") or [] if x.get("p") in allowed],
                    "projects": {k: v for k, v in (dk["ours"].get("projects") or {}).items() if k in allowed},
                }
    if isinstance(d, dict):
        d.pop("domains", None)
    if lite and isinstance(d, dict):
        has_hist = "hist" in d
        has_units = isinstance(d.get("owners"), list) and any(isinstance(o, dict) and "units" in o for o in d["owners"])
        if has_hist or has_units:
            d = dict(d)
            d.pop("hist", None)
            if has_units:
                d["owners"] = [
                    {k: v for k, v in o.items() if k != "units"} if isinstance(o, dict) else o
                    for o in d["owners"]
                ]
            d["detail_omitted"] = True
    return d


def view_disk(who: Ident, snap: dict | None, acc: Access | None = None, *, lite: bool = False, domain: str | None = None) -> dict | None:
    """共享盘视图的唯一公开投影（GET /api/disk/detail.json 与 users.view 共用，#528）。"""
    if not snap:
        return None
    if who.role == "admin":
        d = _view_disk(who, snap, admin_projects(who), lite=lite, domain=domain)
    else:
        acc = acc or access(who, snap)
        person, _ = person_of(who.name)
        d = _view_disk(who, snap, acc.projects, acc=acc, person=person, lite=lite, domain=domain)
    if isinstance(d, dict) and isinstance(d.get("colors"), dict) and d["colors"]:
        pcols = _build_person_colors(snap, d["colors"].keys())
        if pcols:
            d = {**d, "colors": {k: pcols.get(k, v) for k, v in d["colors"].items()}}
    return d


def view_host_series(who: Ident, snap: dict | None, hid: str, acc: Access | None = None, *,
                     range_key: str | None = None) -> dict | None:
    """单机 24h 原始曲线与共享主机分桶历史按需投影（GET /api/host/<id>/series.json，#528）：
    与 users.view() 共享 _view_scope 可见主机判定，不可见或不存在统一返回 None（路由层回 404 防枚举）。"""
    if not snap or not hid:
        return None
    own, vis_hosts, _, acc, hidden = _view_scope(who, snap, acc)
    shid = str(hid)
    if shid not in vis_hosts:
        return None
    h = next((x for x in snap.get("hosts") or [] if isinstance(x, dict) and str(x.get("id")) == shid), None)
    if h is None:
        return None
    if range_key is not None:
        from . import pool as PO
        if shid in hidden or (acc and shid not in acc.allowed) or not h.get("shared_board") or range_key not in PO.POOL_SERIES_RANGES:
            return None
        admin = who.role == "admin" and shid in _admin_detail_hosts(who, snap, {shid})
        res = PO.resource_series(shid, snap, [shid], range_key, admin, own, {})
        return _attach_series_person_colors(snap, res)
    ser = h.get("series")
    return {"id": shid, "series": list(ser) if isinstance(ser, list) else [], "generated": snap.get("generated")}


def _add_person_name(target: set[str], val: Any) -> None:
    """将合法非空成员名加入集合（排除共享盘「公共」与通用匿名占位词）。"""
    if isinstance(val, str):
        s = val.strip()
        if s and s not in ("公共", "*", "其他成员", "他人", "其他/已退池"):
            target.add(s)


def _collect_occ_people(occ: Mapping[str, Any] | None, target: set[str]) -> None:
    if not isinstance(occ, Mapping):
        return
    for rows in occ.values():
        if not isinstance(rows, list):
            continue
        for r in rows:
            if isinstance(r, Mapping):
                _add_person_name(target, r.get("person"))


def _collect_host_people(hosts: Any, target: set[str]) -> None:
    if not isinstance(hosts, list):
        return
    for h in hosts:
        if not isinstance(h, Mapping):
            continue
        _add_person_name(target, h.get("holder"))
        for row in (h.get("shared_board") or {}).get("user_stats") or ():
            _add_person_name(target, row.get("name"))
        b = h.get("borrow")
        if isinstance(b, Mapping):
            _add_person_name(target, b.get("by"))
        st = h.get("status")
        if not isinstance(st, Mapping):
            continue
        for key in ("running", "external", "waiting", "plan", "gpu_procs"):
            rows = st.get(key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                _add_person_name(target, row.get("person"))
                pos = row.get("pos")
                if isinstance(pos, Mapping):
                    _add_person_name(target, pos.get("behind_person"))


def _collect_view_people(out: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """从已投影脱敏的视图响应中分别收集合法可见的白名单规范人员名与账号名（绝不读取原始未裁剪快照，也不把规范人名与账号名混为一谈）。"""
    vis_people: set[str] = set()
    vis_accounts: set[str] = set()
    _collect_host_people(out.get("hosts"), vis_people)
    _collect_occ_people(out.get("occ"), vis_people)
    pmeta = out.get("proj_meta")
    if isinstance(pmeta, Mapping):
        for m in pmeta.values():
            if isinstance(m, Mapping):
                _add_person_name(vis_people, m.get("person"))
    for acc_row in out.get("accounts") or ():
        if isinstance(acc_row, Mapping):
            _add_person_name(vis_people, acc_row.get("person"))
            _add_person_name(vis_accounts, acc_row.get("name"))
    sched_obj = out.get("sched")
    if isinstance(sched_obj, Mapping):
        for p in sched_obj.get("projects") or ():
            if isinstance(p, Mapping):
                _add_person_name(vis_people, p.get("person"))
    pool_obj = out.get("pool")
    if isinstance(pool_obj, Mapping):
        for p in pool_obj.get("pools") or ():
            if not isinstance(p, Mapping):
                continue
            for r in p.get("user_stats") or ():
                if isinstance(r, Mapping):
                    _add_person_name(vis_people, r.get("name"))
                    _add_person_name(vis_accounts, r.get("user"))
            for m in p.get("members") or ():
                _add_person_name(vis_accounts, m)
            mw = p.get("member_weights")
            if isinstance(mw, Mapping):
                for k in mw:
                    _add_person_name(vis_accounts, k)
            q = p.get("queue")
            if isinstance(q, Mapping):
                for w in q.get("items") or ():
                    if isinstance(w, Mapping):
                        _add_person_name(vis_people, w.get("person"))
                        pos = w.get("pos")
                        if isinstance(pos, Mapping):
                            _add_person_name(vis_people, pos.get("behind_person"))
    for cp in out.get("colab_pools") or ():
        if not isinstance(cp, Mapping):
            continue
        _add_person_name(vis_accounts, cp.get("owner"))
        for m in cp.get("members") or ():
            _add_person_name(vis_accounts, m)
        for ms in cp.get("member_stats") or ():
            if isinstance(ms, Mapping):
                _add_person_name(vis_accounts, ms.get("user"))
        cmw = cp.get("member_weights")
        if isinstance(cmw, Mapping):
            for k in cmw:
                _add_person_name(vis_accounts, k)
        ds = cp.get("drive_summary")
        if isinstance(ds, Mapping):
            for u in ds.get("by_user") or ():
                if isinstance(u, Mapping):
                    _add_person_name(vis_accounts, u.get("user"))
                    _add_person_name(vis_accounts, u.get("name"))
    dk = out.get("disk")
    if isinstance(dk, Mapping):
        _add_person_name(vis_people, dk.get("person"))
        for o in dk.get("owners") or ():
            if isinstance(o, Mapping) and o.get("person") and not o.get("public"):
                _add_person_name(vis_people, o.get("name"))
        for bp in dk.get("by_person") or ():
            if isinstance(bp, Mapping):
                _add_person_name(vis_people, bp.get("name"))
        dk_cols = dk.get("colors")
        if isinstance(dk_cols, Mapping):
            for k in dk_cols:
                _add_person_name(vis_people, k)
    fl = out.get("fleet")
    if isinstance(fl, Mapping):
        for s in fl.get("servers") or ():
            if isinstance(s, Mapping):
                _add_person_name(vis_people, s.get("holder"))
                b = s.get("borrow")
                if isinstance(b, Mapping):
                    _add_person_name(vis_people, b.get("by"))
        fl_people = fl.get("people")
        if isinstance(fl_people, list):
            for fp in fl_people:
                if isinstance(fp, Mapping):
                    _add_person_name(vis_people, fp.get("name"))
                else:
                    _add_person_name(vis_people, fp)
        elif isinstance(fl_people, Mapping):
            for k in fl_people:
                _add_person_name(vis_people, k)
    return vis_people, vis_accounts


_ACTIVE_OCC_WINDOW_S = 7 * 86400


def active_people(
    snap: Mapping[str, Any] | None,
    *,
    aliases: Mapping[str, str] | None = None,
    project_people: Mapping[str, str | None] | None = None,
) -> set[str]:
    """统一收集当前活跃成员规范人名集合（唯一实现，#1266）：
    包含有在跑/排队/推演、近 7 天占用（occ）或有当前活跃项目的成员，供 _base_people_context 与 overview.collect 共用。"""
    if not isinstance(snap, Mapping):
        return set()
    from . import fleet as F

    alias_cf = {
        k.strip().casefold(): v.strip()
        for k, v in (aliases or {}).items()
        if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
    }
    proj_resolver = _ProjectPeople(cast(dict, snap))
    proj_map = {str(k): v.strip() for k, v in (project_people or {}).items() if k and isinstance(v, str) and v.strip()}
    active: set[str] = set()

    def _add_p(val: Any) -> None:
        if isinstance(val, str):
            s = val.strip()
            if s and s != F.ADMIN_PERSON and not s.startswith("账号 "):
                _add_person_name(active, s)

    def _add_acct(val: Any) -> None:
        if isinstance(val, str) and (s := val.strip()):
            _add_p(alias_cf.get(s.casefold(), s))

    def _add_proj(pid: Any) -> None:
        if not isinstance(pid, str) or not pid.strip():
            return
        ps = proj_map.get(pid)
        if ps:
            _add_p(ps)
            return
        resolved = proj_resolver.person(pid, admin=True)
        if resolved:
            _add_p(resolved)

    # 1. 在跑 / 排队 / 外部进程 / 推演（主机视图）
    for h in snap.get("hosts") or ():
        if not isinstance(h, Mapping):
            continue
        st = h.get("status")
        if not isinstance(st, Mapping):
            continue
        for key in ("running", "external", "waiting", "gpu_procs"):
            rows = st.get(key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                _add_p(row.get("person"))
                _add_proj(row.get("project"))
                pos = row.get("pos")
                if isinstance(pos, Mapping):
                    _add_p(pos.get("behind_person"))
        plan = st.get("plan")
        if isinstance(plan, Mapping):
            for ln in plan.get("lanes") or ():
                if isinstance(ln, Mapping):
                    _add_p(ln.get("person"))
                    _add_proj(ln.get("project"))
        elif isinstance(plan, list):
            for row in plan:
                if isinstance(row, Mapping):
                    _add_p(row.get("person"))
                    _add_proj(row.get("project"))

    # 2. 近 7 天占用（occ）
    raw_gen = snap.get("generated")
    cutoff = float(raw_gen) - _ACTIVE_OCC_WINDOW_S if isinstance(raw_gen, (int, float)) and not isinstance(raw_gen, bool) else None
    occ = snap.get("occ")
    if isinstance(occ, Mapping):
        for rows in occ.values():
            if not isinstance(rows, list):
                continue
            for r in rows:
                if not isinstance(r, Mapping):
                    continue
                t1 = r.get("t1")
                if cutoff is not None and isinstance(t1, (int, float)) and not isinstance(t1, bool) and float(t1) < cutoff:
                    continue
                _add_p(r.get("person"))
                _add_proj(r.get("p"))

    # 3. 当前活跃（未归档）项目
    for p in snap.get("projects") or ():
        if not isinstance(p, Mapping):
            continue
        _add_p(p.get("person"))
        if p.get("id"):
            _add_proj(p.get("id"))
        else:
            _add_acct(p.get("owner"))

    # 4. 调度卡中在跑 / 排队 / 仍有份额的项目
    sched_obj = snap.get("sched")
    if isinstance(sched_obj, Mapping):
        for sp in sched_obj.get("projects") or ():
            if not isinstance(sp, Mapping):
                continue
            if (
                sp.get("gpu_active")
                or (sp.get("cards") or 0) > 0
                or (sp.get("queued") or 0) > 0
                or (sp.get("waiting") or 0) > 0
                or (sp.get("use") or 0) > 0
            ):
                _add_p(sp.get("person"))
                _add_proj(sp.get("id"))

    # 5. 共有算力池在跑 / 排队成员
    pool_obj = snap.get("pool")
    if isinstance(pool_obj, Mapping):
        for p in pool_obj.get("pools") or ():
            if not isinstance(p, Mapping):
                continue
            for r in p.get("user_stats") or ():
                if isinstance(r, Mapping) and (
                    r.get("active")
                    or (r.get("running") or 0) > 0
                    or (r.get("queued") or 0) > 0
                    or (r.get("gpus") or 0) > 0
                ):
                    if isinstance(r.get("name"), str) and str(r.get("name")).strip():
                        _add_p(r.get("name"))
                    else:
                        _add_acct(r.get("user"))
            q = p.get("queue")
            if isinstance(q, Mapping):
                for w in q.get("items") or ():
                    if isinstance(w, Mapping):
                        _add_p(w.get("person"))
                        _add_proj(w.get("project"))
                        pos = w.get("pos")
                        if isinstance(pos, Mapping):
                            _add_p(pos.get("behind_person"))

    # 6. 活跃 Colab 池成员
    for cp in snap.get("colab_pools") or ():
        if not isinstance(cp, Mapping):
            continue
        for ms in cp.get("member_stats") or ():
            if isinstance(ms, Mapping) and (
                ms.get("active")
                or (ms.get("running") or 0) > 0
                or (ms.get("queued") or 0) > 0
            ):
                _add_acct(ms.get("user"))

    return active


def _base_people_context(
    snap: Mapping[str, Any] | None = None,
    *,
    disk_colors: Mapping[str, Any] | None = None,
    extra_people: Iterable[str] = (),
    reserved_colors: Iterable[str] = (),
    project_people: Mapping[str, str | None] | None = None,
) -> tuple[set[str], dict[str, str], Mapping[str, Any] | None, list[str], set[str]]:
    """构造与查看者无关的全组稳定规范基线人名池、账号→人员别名表、共享盘已有色、手填项目占用色与当前活跃优先成员（唯一实现，#1251、#1266）。"""
    from . import fleet as F

    base: set[str] = set()
    aliases: dict[str, str] = {}
    reserved: list[str] = [c for c in reserved_colors if isinstance(c, str) and c.strip()]
    for name in F.registered_people():
        _add_person_name(base, name)
    for name in extra_people:
        _add_person_name(base, name)
    users_dict = _read()["users"]
    links = people_of(users_dict)
    for acct in users_dict:
        person, err = links.get(acct, (None, None))
        if person and not err:
            _add_person_name(base, person)
            aliases[acct] = person
        else:
            _add_person_name(base, acct)
    alias_cf = {k.casefold(): v for k, v in aliases.items()}
    existing: Mapping[str, Any] | None = disk_colors if isinstance(disk_colors, Mapping) else None
    if isinstance(existing, Mapping):
        for k in existing:
            _add_person_name(base, k)
    priority: set[str] = set()
    if isinstance(snap, Mapping):
        dk = snap.get("disk")
        if existing is None and isinstance(dk, Mapping):
            raw_cols = dk.get("colors")
            if isinstance(raw_cols, Mapping):
                existing = raw_cols
                for k in raw_cols:
                    _add_person_name(base, k)
        for p in snap.get("projects") or ():
            if isinstance(p, Mapping):
                mc = p.get("color")
                if isinstance(mc, str) and mc.strip():
                    reserved.append(mc.strip())
        snap_people, snap_accounts = _collect_view_people(snap)
        for name in snap_people:
            _add_person_name(base, name)
        for acct in snap_accounts:
            target = alias_cf.get(acct.casefold(), acct)
            _add_person_name(base, target)
        priority = active_people(snap, aliases=aliases, project_people=project_people)
        base |= priority
    return base, aliases, existing, reserved, priority


def resolve_all_person_colors(
    *,
    snap: Mapping[str, Any] | None = None,
    disk_colors: Mapping[str, Any] | None = None,
    extra_people: Iterable[str] = (),
    reserved_colors: Iterable[str] = (),
    project_people: Mapping[str, str | None] | None = None,
) -> dict[str, str]:
    """供 overview.collect 等内部全组协调使用的全量人员主色表（绝不直接下发普通用户，视图下发必须走 _build_person_colors 裁剪）。"""
    base, aliases, existing, reserved, priority = _base_people_context(
        snap, disk_colors=disk_colors, extra_people=extra_people,
        reserved_colors=reserved_colors, project_people=project_people,
    )
    return resolve_person_colors(
        base, base, existing_colors=existing, aliases=aliases,
        reserved_colors=reserved, priority_people=priority,
    )


def _build_person_colors(
    snap: Mapping[str, Any] | None,
    visible_people: Iterable[str],
    visible_accounts: Iterable[str] = (),
) -> dict[str, str]:
    """基于全组稳定基线池计算无碰撞人员配色，并严格按 visible_people / visible_accounts 白名单裁剪返回（零泄露）。"""
    skip = ("公共", "*", "其他成员", "他人", "其他/已退池")
    vis_p = {s for p in visible_people if isinstance(p, str) and (s := p.strip()) and s not in skip}
    vis_a = {s for a in visible_accounts if isinstance(a, str) and (s := a.strip()) and s not in skip}
    if not vis_p and not vis_a:
        return {}
    base, aliases, existing, reserved, priority = _base_people_context(snap)
    return resolve_person_colors(
        base, vis_p, existing_colors=existing, aliases=aliases,
        visible_accounts=vis_a, reserved_colors=reserved, priority_people=priority,
    )


def _sync_view_disk_colors(out: dict[str, Any], pcols: Mapping[str, str]) -> None:
    """将视图中已可见的 disk.colors 条目同步为 person_colors 同源色（拷贝新 dict，绝不原地改共享 snap）。"""
    dk = out.get("disk")
    if not isinstance(dk, dict) or not isinstance(dk.get("colors"), dict) or not pcols:
        return
    synced = {k: pcols.get(k, v) for k, v in dk["colors"].items()}
    if synced != dk["colors"]:
        out["disk"] = {**dk, "colors": synced}


def _attach_series_person_colors(snap: Mapping[str, Any] | None, res: dict | None) -> dict | None:
    if not isinstance(res, dict):
        return res
    vis_p: set[str] = set()
    vis_a: set[str] = set()
    usage = res.get("usage")
    if isinstance(usage, Mapping):
        for m in usage.get("members") or ():
            if isinstance(m, Mapping) and not m.get("other"):
                _add_person_name(vis_p, m.get("label"))
                _add_person_name(vis_a, m.get("key"))
    res["person_colors"] = _build_person_colors(snap, vis_p, vis_a)
    return res


def view_pool_series(
    who: Ident,
    snap: dict | None,
    pid: str,
    range_key: str = "24h",
    acc: Access | None = None,
) -> dict | None:
    """算力池历史用量曲线按需投影（GET /api/pool/<id>/series.json?range=24h|7d|30d，#1153）：
    - 复用 pool.user_pools(who) 唯一池可见性判定，不可见或不存在统一返回 None（路由层回 404 防枚举）；
    - 管理员视角返回整池 4 维实测曲线 + Top-N 实名成员占用分解；
    - 普通用户保留本人和他人合计，另按当前池名单展示同池成员的占用曲线。"""
    from . import config as CF
    from . import pool as PO

    if not isinstance(snap, dict) or not pid or range_key not in PO.POOL_SERIES_RANGES:
        return None
    sp_root = snap.get("pool")
    if isinstance(sp_root, dict) and sp_root.get("error"):
        return None
    try:
        pm = CF.pools()
    except ConfigError:
        return None
    pcfg = pm.get(pid)
    if pcfg is None or (who.role == "admin" and not PO.pool_visible(who, pcfg)):
        return None
    if who.role == "admin":
        res = PO.pool_series(pid, snap, range_key=range_key, is_admin=True, own_projs=None, pcfg=pcfg)
        return _attach_series_person_colors(snap, res)
    allowed = PO.user_pools(who, pm)
    if pid not in allowed:
        return None
    eff_acc = acc if acc is not None else access(who, snap)
    cfg_hosts = pcfg.get("active_hosts", pcfg.get("hosts") or [])
    scoped = {**pcfg, "active_hosts": [h for h in cfg_hosts if h in eff_acc.hosts and h not in eff_acc.hidden]}
    res = PO.pool_series(pid, snap, range_key=range_key, is_admin=False, own_projs=eff_acc.projects, pcfg=scoped)
    return _attach_series_person_colors(snap, res)


def _pool_configs() -> dict:
    from . import config
    try:
        return config.pools()
    except ConfigError:
        return {}


def _visible_pools(who: Ident) -> dict:
    from . import pool as PO
    return PO.user_pools(who, _pool_configs())


def _admin_pool_filter(who: Ident, pool_map: dict) -> dict | None:
    """全景或没有私有池时保留历史池占用。日常视图同步裁剪主机引用与虚拟入口。"""
    if full_view(who):
        return None
    visible = {pid: p for pid, p in pool_map.items() if can_manage_pool(who, p)}
    return visible if len(visible) < len(pool_map) else None


def _overview_occ(snap, own, hosts, since, *, pools=None, detail=None, exclude=None, people=None, times=None,
                  plan_from: float | None = None, plan_until: float | None = None, plan_only: bool = False,
                  pin_plans: set[tuple[str | None, str | None]] | None = None, pin_hosts: bool = False, meta: dict | None = None):
    """内联与按需共用。池待领虚拟行按池成员资格授权，不从某台可见主机反推。"""
    raw = snap.get("occ")
    if not isinstance(raw, dict):
        if meta is not None:
            meta["plan_more"] = False
            meta["plan_end"] = None
        return {}
    slots = {p["host_id"] for p in (snap.get("pool") or {}).get("pools") or []
             if is_pool_id(p.get("host_id")) and (pools is None or p.get("id") in pools)}
    visible = {k: v for k, v in raw.items() if (k in slots if is_pool_id(k) else str(k) in hosts)}
    if meta is not None:
        from . import overview as OV
        # 先按完整分量选版，再只汇总可见物理机。分窗裁剪不改变计划状态。
        summaries: dict = {}
        versions = set()
        for h in PV.hosts(snap.get("hosts") or []):
            hid = h.get("id")
            if hid not in hosts or is_entry(hid):
                continue
            if summary := OV.occ_meta(h, visible.get(hid, [])):
                summaries[hid] = summary
                if version := PV.version(h.get("status") or {}):
                    versions.add(version)
        if versions:
            summaries["plan_version"] = next(iter(versions)) if len(versions) == 1 else PV.protocol.digest(sorted(versions))
        if summaries:
            meta["occ_meta"] = summaries
    if detail is None:
        people = people or _ProjectPeople(snap, pools)
        if times is None:
            times = {h["id"]: _RunTimes(h.get("status") or {}) for h in snap.get("hosts") or [] if h.get("id") in visible}
    return clean_occ(
        visible, own, now=snap.get("generated"), since=since, people=people, times=times,
        keep_others=detail | slots if detail is not None else False,
        exclude_projs=exclude, plan_from=plan_from, plan_until=plan_until,
        plan_only=plan_only, pin_plans=pin_plans, pin_hosts=pin_hosts, meta=meta, vis_pools=set(pools) if pools is not None else None,
    )


def occ_days(days) -> float:
    """请求和缓存键共用同一历史窗口。"""
    try:
        d = float(days)
    except (TypeError, ValueError):
        return 7.0
    return round(max(1.0, min(DB.USAGE_KEEP_S / 86400, d)), 3) if math.isfinite(d) else 7.0


def occ_needs_usage(days: float, project: str | None) -> bool:
    """查库和缓存失效用相同条件。仅推演时传零天。"""
    from . import overview as OV
    return project is not None or days * 86400 > OV.KEEP_S


def view_occ(who: Ident, snap: dict | None, days: float = 7, acc: Access | None = None, *,
             project: str | None = None, plan_only: bool = False, plan_from: float | None = None, plan_until: float | None = None) -> dict:
    """总览时间线占用按需投影（GET /api/overview/occ.json，#528/#550/#1253）：
    - 默认（plan_only=False）：days 钳位 [1, 30]，复用 _view_scope 与 clean_occ 同口径投影历史 + 在跑 + 未来推演（默认全量未来，也可传 plan_until）；
    - plan_only=True：仅流式返回 [plan_from, plan_until) 区间内的未来推演增量片段（零重复传输历史，无条数上限）；
    - 返回附带 plan_more 与 plan_end（严格按当前查看者可见主机/池计算）。"""
    from . import overview as OV
    d = occ_days(days)
    if project is not None:
        need_project_read(who, project)
        if project not in PJ.registered():
            raise Denied(404, "未登记的项目")
        if plan_only:
            raise Denied(400, "单项目历史不支持仅查推演")
        who = read_viewer(who, "all")
    days_out: int | float = int(d) if d.is_integer() else d
    pf = float(plan_from) if isinstance(plan_from, (int, float)) and not isinstance(plan_from, bool) and math.isfinite(plan_from) else None
    pu = float(plan_until) if isinstance(plan_until, (int, float)) and not isinstance(plan_until, bool) and math.isfinite(plan_until) else None
    if not snap:
        base_out: dict = {"occ": {}, "generated": None, "plan_more": False, "plan_end": None, "person_colors": {}}
        if plan_only:
            base_out["plan_only"] = True
        else:
            base_out["days"] = days_out
        if pf is not None:
            base_out["plan_from"] = pf
        if pu is not None:
            base_out["plan_until"] = pu
        return base_out
    own_projs, vis_hosts, occ_hosts, _, _ = _view_scope(who, snap, acc)
    since = None if plan_only else _occ_since(snap, d)
    meta: dict = {}
    if since is not None and occ_needs_usage(d, project):
        hosts = [h for h in snap.get("hosts") or [] if h["id"] in occ_hosts]
        rows = OV.occupancy(hosts, snap.get("projects") or [], since, now=_occ_now(snap), project=project)
        snap = {**snap, "occ": rows}
    if project is not None:
        cleaned = clean_occ({h: rows for h, rows in snap["occ"].items() if h in occ_hosts}, {project}, since=since,
                            vis_pools=None if full_view(who) else set(_visible_pools(who)))
    elif who.role == "admin":
        detail = _admin_detail_hosts(who, snap, vis_hosts)
        cleaned = _overview_occ(
            snap, own_projs, occ_hosts, since, detail=detail, pools=_admin_pool_filter(who, pools()),
            exclude=_admin_private_projects(snap, own_projs, detail),
            plan_from=pf, plan_until=pu, plan_only=plan_only, meta=meta,
        )
    else:
        cleaned = _overview_occ(
            snap, own_projs, occ_hosts, since, pools=_visible_pools(who),
            plan_from=pf, plan_until=pu, plan_only=plan_only, meta=meta,
        )
    vis_people: set[str] = set()
    _collect_occ_people(cleaned, vis_people)
    res: dict = {
        "occ": cleaned,
        **({"project": project, **project_permissions(who, project)} if project is not None else {}),
        **({"occ_meta": meta["occ_meta"]} if "occ_meta" in meta else {}),
        "generated": snap.get("generated"),
        "plan_more": bool(meta.get("plan_more")),
        "plan_end": meta.get("plan_end"),
        "person_colors": _build_person_colors(snap, vis_people),
    }
    if plan_only:
        res["plan_only"] = True
    else:
        res["days"] = days_out
    if pf is not None:
        res["plan_from"] = pf
    if pu is not None:
        res["plan_until"] = pu
    return res


def _filter_queue_member(rows: list[dict], value: str, people: _ProjectPeople, who: Ident) -> list[dict]:
    """只筛已投影行。账号按归属匹配，人员按显式绑定匹配，普通成员只能按账号查本人。"""
    kind, sep, name = value.partition(":")
    if not sep or kind not in ("account", "person"):
        kind, name = "", value
    name = name.strip()
    if not name:
        return []
    admin = who.role == "admin"
    if not kind:
        kind = "account" if name == who.name.lower() or (admin and _key(people.users, name)) else "person"
    if kind == "account":
        if admin:
            return [w for w in rows if (people.owner(w.get("project")) or "").strip().lower() == name]
        return [w for w in rows if not w.get("other") and name == who.name.lower()]

    def matches(w: dict) -> bool:
        if w.get("other"):
            person = w.get("person")
        else:
            owner = people.owner(w.get("project")) if admin else who.name
            key = _key(people.users, owner) if owner else None
            person = people.links.get(key or "", (None, None))[0]
        return bool(person and person.casefold() == name.casefold())

    return [w for w in rows if matches(w)]


def view_pool_queue(
    who: Ident,
    snap: dict | None,
    pid: str,
    *,
    offset: int = 0,
    limit: int | None = None,
    project: str | None = None,
    member: str | None = None,
    acc: Access | None = None,
) -> dict | None:
    """共有算力池等待表按需分页投影（GET /api/pool/<id>/queue.json，#1253）：
    - 复用 pool.user_pools(who) 唯一池可见性判定，不可见或池不存在返回 None（路由层回 404 防枚举）；
    - 复用 pool.pool_queue_all 唯一排序与连续 pool_rank，以及 overview.strip_paused_stuck 暂停去噪；
    - 严格先经管理员 _enrich_waiting_row 或普通用户 _waiting_rows/_anon_waiting 脱敏投影，再执行可选 project/member 筛选，零越权侧信道；
    - 管理员视角按需补齐本页项目 colors 与 proj_meta（普通用户绝不下发他人元数据）。"""
    from . import config as CF
    from . import overview as OV
    from . import pool as PO

    if not isinstance(snap, dict) or not pid:
        return None
    sp_root = snap.get("pool")
    if isinstance(sp_root, dict) and sp_root.get("error"):
        return None
    try:
        pm = CF.pools()
    except ConfigError:
        return None
    pcfg = pm.get(pid)
    if pcfg is None or (who.role == "admin" and not PO.pool_visible(who, pcfg)):
        return None
    is_admin = (who.role == "admin")
    allowed_pools: dict[str, dict]
    if is_admin:
        allowed_pools = pm
    else:
        allowed_pools = PO.user_pools(who, pm)
        if pid not in allowed_pools:
            return None

    eff_offset = max(0, int(offset))
    eff_limit = PO.POOL_QUEUE_ITEMS_MAX if limit is None else max(1, min(PO.POOL_QUEUE_PAGE_LIMIT_MAX, int(limit)))
    proj_flt = str(project).strip() if project else None
    mem_flt = str(member).strip().lower() if member else None

    raw_items = PO.pool_queue_all(pid, pcfg, snap)
    raw_hosts = snap.get("hosts") if isinstance(snap.get("hosts"), list) else ()
    raw_sched = snap.get("sched") if isinstance(snap.get("sched"), dict) else None
    tmp_pool = {"pools": [{"id": pid, "queue": {"items": raw_items}}]}
    _, cleaned_pool = OV.strip_paused_stuck([], sched_data=raw_sched, pool_data=tmp_pool, ref_hosts=raw_hosts)
    items_src = (cleaned_pool or tmp_pool)["pools"][0]["queue"]["items"]

    if is_admin:
        projected = [_enrich_waiting_row(w) for w in items_src if isinstance(w, dict)]
        people = _ProjectPeople(snap, pm) if mem_flt else None
        if proj_flt:
            projected = [w for w in projected if str(w.get("project") or "") == proj_flt]
    else:
        eff_acc = acc if acc is not None else access(who, snap)
        people = _ProjectPeople(snap, allowed_pools)
        projected = _waiting_rows(items_src, eff_acc.projects, people, None, eff_acc.hosts, set(allowed_pools), shared=pid)
        if proj_flt:
            projected = [w for w in projected if not w.get("other") and str(w.get("project") or "") == proj_flt]
    if mem_flt and people is not None:
        projected = _filter_queue_member(projected, mem_flt, people, who)

    total = len(projected)
    page = projected[eff_offset : eff_offset + eff_limit]
    has_more = (eff_offset + len(page)) < total
    out: dict = {
        "pool_id": pid,
        "items": _joint_labels(page, who.lang),
        "total": total,
        "offset": eff_offset,
        "limit": eff_limit,
        "has_more": has_more,
        "generated": snap.get("generated"),
    }
    if is_admin and page:
        own_projs, vis_hosts, _, _, _ = _view_scope(who, snap, acc)
        detail = _admin_detail_hosts(who, snap, vis_hosts)
        excl = _admin_private_projects(snap, own_projs, detail)
        page_pids = {str(w["project"]) for w in page if w.get("project")} - excl
        if page_pids:
            if isinstance(snap.get("colors"), dict):
                out["colors"] = {k: v for k, v in snap["colors"].items() if k in page_pids}
            out["proj_meta"] = _admin_proj_meta(snap, page_pids)
    return out


def _collect_view_projects(out: dict, base: set[str], *, raw_occ: dict | None = None) -> set[str]:
    """收集管理员可见资源视图（hosts / occ（含裁剪前完整 7 天公共/池主机 occ） / sched / pool / regs）中出现的所有项目 ID，供 colors 与 proj_meta 补齐（#550）。"""
    pids = set(base)
    for h in out.get("hosts") or []:
        if not isinstance(h, dict):
            continue
        pids |= _host_projects(h)
        b = h.get("borrow")
        if isinstance(b, dict):
            for p in b.get("for") or []:
                if p:
                    pids.add(str(p))
            for w in b.get("late") or []:
                if isinstance(w, dict) and w.get("project"):
                    pids.add(str(w["project"]))
    for occ_src in (out.get("occ"), raw_occ):
        if isinstance(occ_src, dict):
            for rows in occ_src.values():
                if isinstance(rows, list):
                    for r in rows:
                        if isinstance(r, dict) and r.get("p"):
                            pids.add(str(r["p"]))
    for p in (out.get("sched") or {}).get("projects") or []:
        if isinstance(p, dict) and p.get("id"):
            pids.add(str(p["id"]))
    for x in out.get("regs") or []:
        if isinstance(x, dict):
            for q in x.get("queues") or []:
                if isinstance(q, dict) and q.get("project"):
                    pids.add(str(q["project"]))
    for p in (out.get("pool") or {}).get("pools") or []:
        if isinstance(p, dict):
            for w in (p.get("queue") or {}).get("items") or []:
                if isinstance(w, dict) and w.get("project"):
                    pids.add(str(w["project"]))
    return pids


class _ProjectPeople:
    """每份响应复用一套项目归属。普通视图仅取显示名，绝不下发账号、项目键或标题。"""

    def __init__(self, snap: dict, pool_map: dict | None = None):
        self.projects = {p["id"]: p for p in snap.get("projects") or [] if isinstance(p, dict) and p.get("id")}
        for p in snap.get("archived") or ():
            if isinstance(p, dict) and p.get("id"):
                self.projects.setdefault(p["id"], p)
        self.sched = {p["id"]: p["person"] for p in (snap.get("sched") or {}).get("projects") or []
                      if isinstance(p, dict) and p.get("id") and p.get("person")}
        self.users = _read()["users"]
        self.links = people_of(self.users)
        self.owners: dict[str, str | None] = {}
        self.pools = pool_map or {}
        self.host_pool = {h: pid for pid, cfg in self.pools.items() for h in cfg.get("hosts") or []}
        for h in snap.get("hosts") or ():
            if isinstance(h, dict) and h.get("id"):
                self.host_pool.setdefault(h["id"], h.get("pool_id") or (h.get("caps") or {}).get("pool"))

    def owner(self, pid) -> str | None:
        if pid not in self.owners:
            self.owners[pid] = self.projects.get(pid, {}).get("owner") or owner_of(pid, self.users)
        return self.owners[pid]

    def person(self, pid, hid=None, shared=None, *, admin=False) -> str | None:
        if not pid:
            return None
        owner = self.owner(pid)
        account = _key(self.users, owner) if owner else None
        label = self.sched.get(pid) or self.links.get(account or "", (None, None))[0]
        if admin:
            return label or owner
        pool = shared if isinstance(shared, str) and shared != DOMAIN else self.host_pool.get(hid) or pool_id_of(hid)
        if pool:
            cfg = self.pools.get(pool)
            if not cfg or not owner or not _pool_member_account(owner, cfg, self.users):
                return None
        if not owner or not label or label.startswith("账号 ") or (label == owner and not self.links.get(account or "", (None, None))[0]):
            return None
        return label


def _pool_member_account(account: str, cfg: dict, users_map: dict | None = None) -> bool:
    if _is(account, cfg.get("owner")):
        return True
    if users_map is not None:
        key = _key(users_map, account)
        if not key:
            return False
        if users_map[key].get("role") == "admin":
            return not cfg.get("owner")
    members = cfg.get("members") or ()
    return "*" in members or account.strip().lower() in members


def pool_members(cfg: dict, users_map: dict) -> list[str]:
    """份额名单含池主。实验室池的隐式管理员仅在另配权重时展示。"""
    if not cfg.get("owner"):
        return effective_members(cfg.get("members") or (), users_map)
    return [name.lower() for name in users_map if _pool_member_account(name, cfg, users_map)]


def _joint_views(visible: set[str] | None, lang: str, projects: Iterable[dict]) -> dict:
    from . import joint
    if not joint.index_file().exists():
        return {}
    views = joint.views(visible, lang=lang)
    confirmed = {ln["joint"] for p in projects for ln in p.get("lanes") or ()
                 if ln.get("no_consumer_confirmed")}
    for rid, view in views.items():
        if view["joint_state"] == "blocked" and rid not in confirmed:
            view["joint_hint"] = i18n.t("cli.joint_checking", lang)
    return views


def _joint_row(row: dict, views: dict, hosts: set | None = None) -> dict:
    meta = row.get("joint")
    if not meta:
        return row
    rid = meta.get("id") if isinstance(meta, dict) else meta
    clean = {k: v for k, v in row.items() if k not in ("pools", "allowed_pools", "joint_fences", "fences", "hosts", "plan_meta")}
    clean.update(views.get(rid, dict(joint=rid, pools=[], joint_state="blocked")))
    if clean["joint_state"] != "blocked":
        clean.pop("no_consumer_confirmed", None)
    if rid not in views:
        for key in ("root", "queue", "jobs", "read_via", "where"):
            clean.pop(key, None)
    if hosts is not None and clean.get("read_via") not in hosts:
        clean.pop("read_via", None)
    # 授权可能先于项目快照撤回。旧车道不能再列出消费机。
    if clean["joint_state"] == "blocked":
        hosts = set()
    if hosts is not None:
        if "consumers" in clean:
            clean["consumers"] = [h for h in clean["consumers"] if h in hosts]
        if "consumer_spans" in clean:
            clean["consumer_spans"] = {h: span for h, span in clean["consumer_spans"].items() if h in hosts}
    return clean


def project_joint_view(snap: dict, viewer: Ident, hidden: set[str]) -> dict:
    """保留本人任务，先裁剪执行位置，再让项目统一过滤隐藏主机的告警、事件和历史。"""
    if not any(ln.get("joint") for key in ("lanes", "quiet") for ln in snap.get(key) or [] if isinstance(ln, dict)):
        return snap
    visible = None if full_view(viewer) else set(_visible_pools(viewer))
    acc = access(viewer) if viewer.role != "admin" else None
    hosts = acc.hosts if acc else None
    views = _joint_views(visible, viewer.lang, [snap])
    out = dict(snap)
    for key in ("lanes", "quiet"):
        if key in snap:
            out[key] = [_joint_row(ln, views, hosts) for ln in snap[key]]
    lanes = {ln["id"]: ln for ln in out.get("lanes") or [] if ln.get("joint")}
    if hosts is not None:
        hidden.update(h for ln in snap.get("lanes") or [] if ln.get("joint") for h in ln.get("consumers") or () if h not in hosts)
        hidden.update(h["id"] for h in snap.get("hosts") or () if h.get("pool_id") and h.get("id") not in (None, DOMAIN) and h["id"] not in hosts)
        if isinstance(snap.get("compute"), dict):
            comp = _clean_proj_compute({"compute": snap["compute"]}, acc=acc, my_pools=visible)["compute"]
            if isinstance(comp.get("effective"), list):
                comp["effective"] = [v for v in comp["effective"] if _target_visible(v, visible, None) and v not in hidden]
            if isinstance(comp.get("options"), list):
                comp["options"] = [o for o in comp["options"] if _target_visible(o.get("id"), visible, None) and o.get("id") not in hidden]
            out["compute"] = comp
    out["jobs"] = [dict(j) if j.get("lane") in lanes else j for j in snap.get("jobs") or []]
    for job in out["jobs"]:
        lane = lanes.get(job.get("lane"))
        if not lane:
            continue
        if hosts is not None:
            if job.get("host") and job["host"] != DOMAIN and job["host"] not in hosts:
                hidden.add(job.pop("host"))
            if isinstance(job.get("plan"), dict):
                job["plan"] = _clean_waiting_row(job["plan"], {snap.get("id")}, vis_hosts=hosts, vis_pools=visible)
        if visible is not None:
            for key in ("exec_pool", "wait_pool", "pool_id"):
                if job.get(key) not in visible:
                    job.pop(key, None)
        if job.get("status") == "queued" and job.get("wait_pool") not in lane["pools"]:
            job.pop("wait_pool", None)
        if job.get("status") == "queued" and not job.get("verify") and lane.get("joint_state") == "blocked":
            job.update(blocked_why=lane.get("joint_hint") or i18n.t("cli.joint_checking", viewer.lang), nofit_reason="no_consumer", plan=None)
        elif job.get("nofit_reason") == "no_consumer":
            job.pop("blocked_why", None)
            job.pop("nofit_reason", None)
        elif job.get("blocked_why") and job.get("nofit_reason") in ("model", "profile"):
            job["blocked_why"] = i18n.t("cli.joint_fit_" + job["nofit_reason"], viewer.lang)
        elif viewer.lang == "en" and job.get("blocked_why") and job.get("nofit_reason") == "nofit":
            job["blocked_why"] = i18n.t("cli.joint_spec", viewer.lang, count=job.get("ngpu") or job.get("gpu_n"), vram=job.get("vram_floor", 0))
    return out


def _view_reg_queues(rows: list[dict] | None, projects: set[str] | None, views: dict) -> list[dict] | None:
    if rows is None:
        return None
    out = []
    for q in rows:
        if projects is not None and q.get("project") not in projects:
            continue
        meta = q.get("joint")
        if meta and (meta.get("id") if isinstance(meta, dict) else meta) not in views:
            continue
        out.append(_joint_row(q, views))
    return out


def _admin_proj_meta(snap: dict, pids: set[str]) -> dict[str, dict]:
    """仅管理员可获取项目元数据，普通用户只在可见资源行上获取 person。"""
    people = _ProjectPeople(snap)
    return {pid: {"title": people.projects.get(pid, {}).get("title") or pid, "person": people.person(pid, admin=True)}
            for pid in sorted(pids)}


def _mark_omitted_cpu_occ(hosts: list[HostView], raw_occ: dict, lite_occ: dict) -> None:
    """lite 裁剪 occ 为 48h 后，若某可见主机在 7 天原始 occ 中存在纯 CPU 历史且裁剪后无纯 CPU 条目，
    标记 occ_cpu_omitted=True，防止纯 CPU 主机隐藏时间线入口导致无法触发 7 天按需加载（#528）。"""
    for h in hosts:
        hid = str(h.get("id") or "")
        if not hid:
            continue
        if any(isinstance(x, dict) and not x.get("g") for x in (lite_occ.get(hid) or [])):
            continue
        if any(isinstance(x, dict) and not x.get("g") for x in (raw_occ.get(hid) or [])):
            h["occ_cpu_omitted"] = True


def _ended_view(snap: dict, projects, *, my_colab_pools: set[str] | None = None) -> list[dict]:
    """刚结束的临时实例记录（#677，ephemeral.overview_hosts 出）只给看得到它所属项目且对绑定 Colab 池仍有成员权限的人（R1 P1-1）。"""
    return [
        _host_view_fields(e, _ENDED_KEYS, my_colab_pools)
        for e in snap.get("ephemeral_ended") or []
        if isinstance(e, dict) and e.get("project") in projects
        and (my_colab_pools is None or _host_colab_pool_allowed(e, my_colab_pools))
    ]


def _pause_view(snap: dict, vis_hosts: set[str], my_pools=None, acc: Access | None = None) -> dict:
    return {
        k: target_pause_view(r, acc.projects) if acc else r
        for k, r in (snap.get("target_pause") or {}).items()
        if ((my_pools is None or k in my_pools) if is_pool_id(k) else k in vis_hosts)}


def _pool_entries(pool_map: dict) -> list[str]:
    return sorted(p["host_id"] for p in pool_map.values() if p.get("hosts"))


def announcement_scope(who: Ident, snap: dict) -> dict:
    """独立接口、项目页与推送复用总览的可见主机、池入口与暂停裁剪。"""
    _, hosts, _, acc, _ = _view_scope(who, snap)
    entries = _pool_entries(_visible_pools(who)) if acc else None
    return {"hosts": [{"id": h} for h in hosts], "access": {"pools": entries or []},
            "target_pause": _pause_view(snap, hosts, entries, acc)}


def _view_admin(who: Ident, snap: dict, av_map, my_colab, occ_since, *, lite: bool, pool_module,
                colab_pools: list[dict] | None = None, my_colab_pools: set[str] | None = None) -> dict:
    """按管理员的项目范围和各主机的明细权限投影全局快照。"""
    adm_projs, vis_hosts, _, _, hidden = _view_scope(who, snap)
    detail_hosts = _admin_detail_hosts(who, snap, vis_hosts)
    shared_views = _member_boards(who, snap.get("hosts") or [], vis_hosts - detail_hosts)
    exclude_projs = _admin_private_projects(snap, adm_projs, detail_hosts)
    pool_map = pools()
    pool_view = pool_module.summary(snap.get("pool"), who, pool_map=pool_map, exclude_projs=exclude_projs)
    visible_map = _admin_pool_filter(who, pool_map)
    pool_ids = set(visible_map) if visible_map is not None else None
    joint_views = _joint_views(pool_ids, who.lang, snap.get("projects") or [])
    entries = _pool_entries(visible_map) if visible_map is not None else None
    if visible_map is not None:
        hidden.update(p["host_id"] for pid, p in pool_map.items() if pid not in visible_map)

    out = {k: v for k, v in snap.items() if k not in ("access", "host_notices", "notice_groups", "occ_meta")}
    out["scope"] = who.view_scope
    out["target_pause"] = _pause_view(snap, vis_hosts, entries)
    if av_map:
        out["avatars"] = av_map
    if my_colab is not None:
        out["my_colab"] = my_colab
    if colab_pools:
        out["colab_pools"] = colab_pools
    out["hosts"] = [
        _clean_host(h, adm_projs, admin=True, lite=lite, shared_views=shared_views,
                    keep_others=(str(h.get("id")) in detail_hosts), exclude_projs=exclude_projs,
                    vis_hosts=vis_hosts, vis_pools=pool_ids, my_colab_pools=my_colab_pools)
        for h in snap.get("hosts") or []
        if isinstance(h, dict) and str(h.get("id")) in vis_hosts
    ]
    if isinstance(snap.get("projects"), list):
        out["projects"] = [_clean_proj_compute(p, hidden=hidden, my_pools=pool_ids, my_colab_pools=my_colab_pools, lang=who.lang, joint_views=joint_views) for p in snap["projects"]
                           if isinstance(p, dict) and p.get("id") in adm_projs]
    if isinstance(snap.get("archived"), list):
        out["archived"] = [a for a in snap["archived"] if isinstance(a, dict) and a.get("id") in adm_projs]
    out["ephemeral_ended"] = _ended_view(snap, adm_projs, my_colab_pools=my_colab_pools)
    if isinstance(snap.get("regs"), list):
        out["regs"] = [
            {
                **x,
                "queues": _view_reg_queues(x.get("queues"), None if str(x.get("host")) in detail_hosts else adm_projs, joint_views),
            }
            for x in snap["regs"]
            if isinstance(x, dict) and str(x.get("host")) not in hidden
        ]
    if full_view(who):
        for key in ("projects", "archived"):
            out[key] = [{**p, **project_permissions(who, p["id"])} for p in out.get(key) or ()]
        configured = {h["id"]: h for h in user_hosts()}
        for h in out["hosts"]:
            ref = configured.get(h["id"], h)
            h.update(host_permissions(who, ref))
    raw_detail_occ: dict | None = None
    if isinstance(snap.get("occ"), dict):
        raw_detail_occ = {k: v for k, v in snap["occ"].items() if str(k) in detail_hosts or (is_pool_id(k) and str(k) not in hidden)}
        occ_plan_until = (_occ_now(snap) + VIEW_LITE_OCC_PLAN_HOURS * 3600.0) if lite else None
        pin_plans = _occ_pin_plans(snap, vis_hosts, pool_ids) if lite else None
        occ_meta: dict = {}
        out["occ"] = _overview_occ(
            snap, adm_projs, vis_hosts, occ_since, pools=visible_map, detail=detail_hosts, exclude=exclude_projs,
            plan_until=occ_plan_until, pin_plans=pin_plans, pin_hosts=lite, meta=occ_meta,
        )
        if "occ_meta" in occ_meta:
            out["occ_meta"] = occ_meta["occ_meta"]
        if lite:
            out["occ_days"] = VIEW_LITE_OCC_DAYS
            out["occ_plan_until"] = occ_plan_until
            out["occ_plan_more"] = bool(occ_meta.get("plan_more"))
            if occ_meta.get("plan_end") is not None:
                out["occ_plan_end"] = occ_meta["plan_end"]
            _mark_omitted_cpu_occ(out["hosts"], snap["occ"], out["occ"])
    if "sched" in snap:
        out["sched"] = _clean_sched(snap.get("sched"), adm_projs, keep_others=True,
                                    detail_hosts=detail_hosts, vis_hosts=vis_hosts, snap=snap,
                                    exclude_projs=exclude_projs, viewer_key=who.name.lower())
    if "pool" in snap:
        out["pool"] = pool_view
    vis_projs = _collect_view_projects(out, adm_projs, raw_occ=raw_detail_occ) - exclude_projs
    if isinstance(snap.get("colors"), dict):
        out["colors"] = {k: v for k, v in snap["colors"].items() if k in vis_projs}
    out["proj_meta"] = _admin_proj_meta(snap, vis_projs)
    users_dict = _read()["users"]
    if users_dict:
        links = people_of(users_dict)
        out["accounts"] = [
            {"name": k, "person": p if (p and not err) else None, "role": (users_dict.get(k) or {}).get("role") or "user"}
            for k in sorted(users_dict, key=str.lower)
            for p, err in (links.get(k, (None, None)),)
        ]
    if "disk" in snap:
        out["disk"] = _view_disk(who, snap, adm_projs, lite=lite)
    hidden_msgs = {m for hid, ms in (snap.get("host_notices") or {}).items()
                   if str(hid) in hidden for m in (ms or [])}
    # 过滤可见公共/算力池主机上属于他人项目的缺文件任务告警，避免在 notices/notice_groups 泄露他人任务名与路径（#479）
    for h in (snap.get("hosts") or []):
        if not isinstance(h, dict):
            continue
        hlbl = h.get("label") or h.get("id") or ""
        for w in ((h.get("status") or {}).get("waiting") or []):
            if isinstance(w, dict) and w.get("miss") and w.get("name") and w.get("project") and w.get("project") not in adm_projs:
                hidden_msgs.add(f"{hlbl} 的 {w['name']} {w.get('why') or ''}")
    if isinstance(snap.get("notices"), list):
        out["notices"] = [m for m in snap["notices"] if m not in hidden_msgs]
    out.pop("notice_groups", None)
    out.pop("host_notices", None)
    out.pop("host_active_projects", None)
    out.pop("user_notices", None)
    out.pop("user_notice_groups", None)
    if isinstance(snap.get("wake"), list):
        out["wake"] = _clean_admin_wake(snap["wake"], adm_projs, hidden, my_colab_pools=my_colab_pools)
    return out


_DOWN_WHY_KEYS = ("expired_external", "expired", "platform_down", "platform_up", "agent_down", "push_down", "ssh_down")


def _localize_health_why(h: dict, lang: str) -> None:
    hl = h.get("health")
    if not isinstance(hl, dict):
        return
    why = hl.get("why")
    if not isinstance(why, str) or not why:
        return
    if hl.get("state") == "renew" and h.get("op_kind"):
        kind = str(h["op_kind"])
        if kind == "maint":
            h["health"] = {**hl, "why": i18n.t("notify.op_maint_label", lang)}
        else:
            from . import fleetops as FO
            h["health"] = {**hl, "why": i18n.t("notify.op_running", lang, op=FO.op_name(kind, lang))}
        return
    if hl.get("state") == "down":
        for k in _DOWN_WHY_KEYS:
            if why == i18n.t("notify." + k, "zh-CN"):
                h["health"] = {**hl, "why": i18n.t("notify." + k, lang)}
                return
        if why.startswith("连不上（") and why.endswith("）"):
            h["health"] = {**hl, "why": i18n.t("notify.connection_error", lang, error=why[4:-1])}


def _localize_host(h: dict, lang: str, *, raw_host: Mapping[str, Any] | None = None) -> dict:
    from . import caps as CP
    out = dict(h)
    raw_tags_v = out.get("tags")
    raw_tags = raw_tags_v if isinstance(raw_tags_v, list) else []
    pl = out.get("pool_label")
    borrow = out.get("borrow") if isinstance(out.get("borrow"), dict) else None
    holder = borrow.get("holder") if borrow else None
    for tg in raw_tags:
        if isinstance(tg, dict) and tg.get("k") == "tenancy":
            txt = str(tg.get("text") or "")
            if not pl and txt.startswith("池·"):
                pl = txt[2:]
            if not holder and txt.startswith("借自 "):
                holder = txt[3:]
    if isinstance(out.get("caps"), dict) or "tags" in out or "unsupported" in out:
        ec = CP.caps_of_entry(out)
        rt = CP.host_runtime(raw_host if raw_host is not None else out)
        if "tags" in out:
            out["tags"] = CP.host_tags(ec, runtime=rt, pool_label=pl, holder=holder, lang=lang)
        if isinstance(out.get("unsupported"), dict) and out["unsupported"]:
            orig_unsup = out["unsupported"]
            tr_unsup = CP.host_unsupported(ec, runtime=rt, lang=lang)
            # 保留原始快照的支持/不支持键集，只翻译已存在不支持项的原因，避免白名单裁剪后误改判定。
            out["unsupported"] = {k: tr_unsup[k] if k in tr_unsup else v for k, v in orig_unsup.items()}
    _localize_health_why(out, lang)
    return out


def _localize_project_alert(p: dict, lang: str) -> dict:
    has_meta = "alert_msgs_i18n" in p or "pool_alerts_i18n" in p
    if not has_meta:
        return p
    pc = dict(p)
    metas = pc.pop("alert_msgs_i18n", None)
    pc.pop("pool_alerts_i18n", None)
    if lang != "zh-CN" and isinstance(metas, list) and isinstance(pc.get("alert_msgs"), list):
        pc["alert_msgs"] = [
            i18n.render_meta(metas[i] if i < len(metas) else None, lang, str(m))
            for i, m in enumerate(pc["alert_msgs"])
        ]
        if isinstance(pc.get("alert_items"), list):
            pc["alert_items"] = [
                {**it, "msg": i18n.render_meta(metas[i] if i < len(metas) else None, lang, str(it["msg"]))}
                if isinstance(it, dict) and isinstance(it.get("msg"), str)
                else it
                for i, it in enumerate(pc["alert_items"])
            ]
    return pc


def _localize_project_alerts(projects: list, lang: str) -> list:
    return [_localize_project_alert(p, lang) if isinstance(p, dict) else p for p in projects]


def _joint_labels(items: list[dict], lang: str) -> list[dict]:
    """只翻译联合清单的系统状态。避免把匿名行的原始阻塞详情写回响应。"""
    if lang != "en":
        return items
    out = []
    labels = {}
    for row in items:
        if row.get("joint"):
            reason = row.get("nofit_reason")
            key = "joint_fit_" + reason if reason in ("offline", "drain", "unknown", "model", "profile") else (
                "joint_nofit" if reason == "nofit" or row.get("state") == "nofit" else "joint_wait")
            if key not in labels:
                labels[key] = i18n.t("cli." + key, lang)
            row = dict(row, why=labels[key])
        out.append(row)
    return out


def _localize_view(out: dict, lang: str, *, raw_hosts: Iterable[Mapping[str, Any]] | None = None) -> dict:
    """按请求语言统一本地化总览视图的系统展示字段，并剥离内部 *_i18n 元数据（不修改原快照对象）。"""
    if isinstance(out.get("projects"), list):
        out["projects"] = _localize_project_alerts(out["projects"], lang)
    if isinstance(out.get("hostcheck"), dict):
        from . import hostcheck as HC
        out["hostcheck"] = HC.localize_view(out["hostcheck"], lang)
    fl = out.get("fleet")
    if isinstance(fl, dict) and isinstance(fl.get("ops"), dict):
        from . import fleetops as FO
        new_ops = FO.localize_ops_view(fl["ops"], lang)
        if new_ops is not fl["ops"]:
            out["fleet"] = {**fl, "ops": new_ops}
    if lang != "en":
        return out
    pool = out.get("pool")
    if isinstance(pool, dict) and pool.get("pools"):
        cards = []
        for card in pool["pools"]:
            queue = card.get("queue")
            if queue and queue.get("items"):
                card = dict(card, queue=dict(queue, items=_joint_labels(queue["items"], lang)))
            cards.append(card)
        out["pool"] = dict(pool, pools=cards)
    if isinstance(out.get("hosts"), list):
        raw_by_id = {
            str(rh["id"]): rh
            for rh in (raw_hosts or ())
            if isinstance(rh, Mapping) and rh.get("id") is not None
        }
        out["hosts"] = [
            _localize_host(h, lang, raw_host=raw_by_id.get(str(h.get("id"))) if h.get("id") is not None else None)
            if isinstance(h, dict) else h
            for h in out["hosts"]
        ]
    sv = out.get("server")
    if isinstance(sv, dict) and ("holder" in sv or "bad" in sv):
        from . import lease as LS
        say = LS.text(cast(Any, sv), lang=lang)
        if say:
            out["server"] = {**sv, "say": say}
    return out


def view(who: Ident, snap: dict, acc: Access | None = None, *, lite: bool = False) -> dict:
    """看的人能看到的全局快照（#17、#211、#236、#442、#479、#528）：
    - lite=False（缺省）：返回完整权限投影（兼容既有单测、file:// 离线导出与 CLI）；
    - lite=True（HTTP /、/overview.json、POST /collect）：剥离 hosts[].series（非空时标 series_omitted=True）、hosts[].status.plan / todo 换成汇总（#603）、
      将 occ 裁剪为近 48 小时（VIEW_LITE_OCC_DAYS=2，附 occ_days=2）、剥离 disk.owners[].units 与 disk.hist
      （标 detail_omitted=True），由 3 个带签名 LRU 与强 ETag/304 的只读按需接口补全。
    - 管理员保留运维管理字段（fleet、disk（仅 ours 按本人/无主项目裁剪）、pool（保留全池架构/成员/权重/主机水位与共享队列统计）、
      hostcheck、server、event_cats、event_kinds、lan、generated、avatars、my_colab），
      日常工作台数据严格按 admin_projects(who) 与可见主机（排除他人个人私有主机与非管理员项目 ephemeral 主机）投影脱敏：
      projects / archived / colors / regs / sched / occ / wake / notices 均收口，公共/池主机保留运维明细，他人共享的个人机经 _clean_host 脱敏；
      管理员快照严禁写入 access 字段（与 overview_js/app.js 角色切换判定严格对应，避免无限刷新）。
    - 普通用户按白名单取（VIEW_KEYS 原样；主机按 _view_scope 过滤并经 _clean_host 投影；occ 经 clean_occ 脱敏；
      共享盘经 disk.person_storage；服务器经 _self_fleet；共有池经 pool.summary；调度卡经 _clean_sched）。"""
    if not snap:
        return snap
    from .colab_pool.drive_plan import attach_history
    from . import announcements, util
    from . import colabpool as CLP
    from . import ephemeral as EP
    from . import overview as OV
    from . import pool as PO
    my_colab = EP.colab_view(who.name)
    my_colab_pools = None if full_view(who) else CLP.user_pool_ids(who)
    colab_pools = CLP.overview_pools_for_user(who, snap=snap)
    av_map = avatars_map(who)
    rep_summary = report_summary(see=lambda e: can_see_report(who, e))
    occ_since = _occ_since(snap, VIEW_LITE_OCC_DAYS) if lite else None
    raw_hosts = snap.get("hosts") if isinstance(snap.get("hosts"), list) else ()
    raw_sched = snap.get("sched") if isinstance(snap.get("sched"), dict) else None
    if who.role == "admin":
        out = _view_admin(
            who, snap, av_map, my_colab, occ_since, lite=lite, pool_module=PO,
            colab_pools=colab_pools, my_colab_pools=my_colab_pools,
        )
        if isinstance(out.get("hosts"), list):
            out["hosts"], out_pool = OV.strip_paused_stuck(
                out["hosts"], sched_data=raw_sched,
                pool_data=out.get("pool") if isinstance(out.get("pool"), dict) else None,
                ref_hosts=raw_hosts,
            )
            if out_pool is not None:
                out["pool"] = out_pool
        out["colab_invitation_count"] = len(CLP.invitations(who))
        out["reports_summary"] = rep_summary
        out = attach_history(out, who)
        vis_p, vis_a = _collect_view_people(out)
        out["person_colors"] = _build_person_colors(snap, vis_p, vis_a)
        _sync_view_disk_colors(out, out["person_colors"])
        out.update(announcements.announcements_view(who, util.now(), overview_data=out))
        return observation(_localize_view(out, who.lang, raw_hosts=raw_hosts))
    _, vis_hosts, _, acc, hidden = _view_scope(who, snap, acc)
    assert acc is not None
    person, _ = person_of(who.name)
    pm = _pool_configs()
    u_pools = PO.user_pools(who, pm)
    my_pool_ids = set(u_pools)
    joint_views = _joint_views(my_pool_ids, who.lang, snap.get("projects") or [])
    my_pools = _pool_entries(u_pools)
    people = _ProjectPeople(snap, u_pools)
    pool_view = PO.summary(snap.get("pool"), who, acc, pool_map=pm, people=people)
    shared_views = _member_boards(who, raw_hosts, acc.allowed, people)
    times = {h["id"]: _RunTimes(h.get("status") or {}) for h in snap.get("hosts") or [] if h.get("id") in vis_hosts}
    out = {k: snap[k] for k in VIEW_KEYS if k in snap}
    out["target_pause"] = _pause_view(snap, vis_hosts, my_pools, acc)
    out.update(notices=[], wake=[], hostcheck=None,
               event_cats=[c for c in snap.get("event_cats") or EVENT_CATS if c[0] not in FLEET_CATS],
               access={"own": sorted(acc.projects), "hosts": sorted(acc.allowed), "pools": my_pools})
    storage_hosts = _storage_hosts(who, acc, u_pools)
    # 自动接入机退出清单后，机主仍能查看本人历史快照。
    storage_hosts.update(h["id"] for h in raw_hosts or () if member_owner(h) == who.name.lower())
    out["hosts"] = [_clean_host(h, acc.projects, lite=lite, show_storage=h["id"] in storage_hosts, vis_hosts=acc.hosts, vis_pools=my_pool_ids, my_colab_pools=my_colab_pools,
                                shared_views=shared_views, people=people, times=times[h["id"]]) for h in snap.get("hosts") or [] if str(h.get("id")) in vis_hosts]
    out["projects"] = [_clean_proj_compute(p, acc=acc, my_pools=my_pool_ids, my_colab_pools=my_colab_pools, lang=who.lang, joint_views=joint_views) for p in snap.get("projects") or [] if p.get("id") in acc.projects]
    out["archived"] = [a for a in snap.get("archived") or [] if a.get("id") in acc.projects]
    out["ephemeral_ended"] = _ended_view(snap, acc.projects, my_colab_pools=my_colab_pools)
    out["colors"] = {k: v for k, v in (snap.get("colors") or {}).items() if k in acc.projects}
    out["regs"] = [{**x, "queues": _view_reg_queues(x.get("queues"), acc.projects, joint_views)}
                   for x in snap.get("regs") or [] if x.get("host") not in hidden
                   and _target_visible(x.get("host"), my_pool_ids, my_colab_pools)
                   and (x.get("host") in acc.hosts or any(q.get("project") in acc.projects for q in x.get("queues") or []))]
    for reg in out["regs"]:
        if reg.get("host") == DOMAIN or (reg.get("host") not in storage_hosts and not is_entry(reg.get("host"))):
            reg.pop("home", None)
    occ = snap.get("occ")
    if isinstance(occ, dict):
        occ_plan_until = (_occ_now(snap) + VIEW_LITE_OCC_PLAN_HOURS * 3600.0) if lite else None
        pin_plans = _occ_pin_plans(snap, acc.hosts, my_pool_ids) if lite else None
        occ_meta: dict = {}
        out["occ"] = _overview_occ(
            snap, acc.projects, acc.hosts, occ_since, pools=u_pools, people=people, times=times,
            plan_until=occ_plan_until, pin_plans=pin_plans, pin_hosts=lite, meta=occ_meta,
        )
        if "occ_meta" in occ_meta:
            out["occ_meta"] = occ_meta["occ_meta"]
        if lite:
            out["occ_days"] = VIEW_LITE_OCC_DAYS
            out["occ_plan_until"] = occ_plan_until
            out["occ_plan_more"] = bool(occ_meta.get("plan_more"))
            if occ_meta.get("plan_end") is not None:
                out["occ_plan_end"] = occ_meta["plan_end"]
            _mark_omitted_cpu_occ(out["hosts"], occ, out["occ"])
    else:
        out["occ"] = {}
    sv = snap.get("server")
    standby_say = STANDBY_SAY if who.lang == "zh-CN" else i18n.t("errors.standby_view", who.lang)
    out["server"] = {"role": sv.get("role"), "say": standby_say if sv.get("role") == "standby" else ""} if isinstance(sv, dict) else None
    if isinstance(snap.get("sched"), dict):
        out["sched"] = _clean_sched(snap.get("sched"), acc.projects, vis_hosts=acc.hosts, snap=snap, viewer_key=who.name.lower())
    out["disk"] = _view_disk(who, snap, acc.projects, acc=acc, person=person, lite=lite)
    out["fleet"] = _self_fleet(snap.get("fleet"), person, snap, acc)
    out["hosts"], out_pool = OV.strip_paused_stuck(
        out["hosts"], sched_data=raw_sched,
        pool_data=pool_view if isinstance(pool_view, dict) else None,
        ref_hosts=raw_hosts,
    )
    out["pool"] = out_pool if out_pool is not None else pool_view
    if av_map:
        out["avatars"] = av_map
    if my_colab is not None:
        out["my_colab"] = my_colab
    if colab_pools:
        out["colab_pools"] = colab_pools
    out["colab_invitation_count"] = len(CLP.invitations(who))
    out["reports_summary"] = rep_summary
    out = attach_history(out, who)
    vis_p, vis_a = _collect_view_people(out)
    out["person_colors"] = _build_person_colors(snap, vis_p, vis_a)
    _sync_view_disk_colors(out, out["person_colors"])
    out.update(announcements.announcements_view(who, util.now(), overview_data=out))
    return observation(_localize_view(out, who.lang, raw_hosts=raw_hosts))


def visible_ephemeral(who: Ident | None, snap: dict | None, project: str | None = None) -> list[dict]:
    """返回当前用户可见的在线临时实例快照条目（唯一实现，#690 U9 / S4）：
    - who is None：返回全部在线临时实例；
    - 登录用户须有本人项目在用，绑定池时还须是池成员。管理员可看同卡各人明细，普通成员只看本人明细；
    - 传了 project 时进一步限定为该项目的在线临时实例。"""
    raw = (snap or {}).get("hosts") or []
    ephs = [e for e in raw if isinstance(e, dict) and e.get("id") and CP.caps_of_entry(e).source == "ephemeral"]
    if not ephs:
        return []
    if who is None or full_view(who):
        return [_host_view_fields(e, _HOST_KEYS, None) for e in ephs
                if not project or project in ephemeral_projects(e)]
    from . import colabpool as CLP
    admin = who.role == "admin"
    projs = admin_projects(who) if admin else set(visible_project_owners(who))
    if project:
        projs = projs & {project}
    if not projs:
        return []
    mcp = CLP.user_pool_ids(who)
    rows = []
    for e in ephs:
        if not _host_colab_pool_allowed(e, mcp) or not (ephemeral_projects(e) & projs):
            continue
        row = _clean_host(e, projs, admin=admin, keep_others=admin, my_colab_pools=mcp)
        # 临时实例清单只从 worker 取公共根，不放宽通用状态白名单。
        st = e.get("status")
        status = row.get("status")
        if isinstance(status, dict) and isinstance(st, dict) and isinstance(st.get("public_root"), str):
            status["public_root"] = st["public_root"]
        rows.append(dict(row))
    return rows


def check_host_feature(hid: str, feature: str, *, who: Ident | None = None, snap: dict | None = None) -> str | None:
    """检查目标主机是否支持能力 feature（唯一实现，#690 U9）：
    - 仅当目标不在 hosts.toml 但在快照中为当前用户可见的在线临时实例，或已在 hosts.toml 中时，
      经 caps.supports(caps, feature, runtime=...) 返回自然中文不支持原因；
    - 支持或目标未知/无权查看时返回 None（交由原有不存在/权限逻辑处理，绝不泄露他人临时实例）。"""
    sid = str(hid or "").strip()
    if not sid:
        return None
    snap = snapshot() if snap is None else snap
    cfg_host = next((h for h in all_hosts() if str(h.get("id")) == sid), None)
    if cfg_host is not None:
        if who is not None and is_other_private_host(cfg_host, who):
            return None
        se = next((e for e in (snap or {}).get("hosts") or [] if isinstance(e, dict) and str(e.get("id")) == sid), None)
        ok, why = CP.supports(CP.host_caps(cfg_host), feature, runtime=CP.host_runtime(se))
        return None if ok else why
    eph = next((e for e in visible_ephemeral(who, snap) if str(e.get("id")) == sid), None)
    if eph is not None:
        ok, why = CP.supports(CP.caps_of_entry(eph), feature, runtime=CP.host_runtime(eph))
        return None if ok else why
    return None
