"""SCM 平台（思腾合力）客户端：无头续租与恢复用。接口记录见 docs/platform_scm.md。

- 平台密码与登录令牌是“秘密”（secret，#164）：macOS 放钥匙串，Linux 放 600 权限的文件（~/.config/labmon/secrets/）。
  密码由维护者在看板服务那台机器上放一次：labmon secret set platform（不回显、不进命令行参数）。
  登录时取出后按页面同样的方式 RSA 加密（PKCS#1 v1.5，公钥取自平台前端 js/app.*.js），只发给平台；原文不打印、不写日志。
- 平台会话由主看板低频探活并在临期、掉线或平台操作按需时自动取码完成无感续登；按失败类型区分确定性错误立即硬熔断与瞬态故障长间隔（1h → 2h → 4h，最多 3 次）退避自愈，防异地登录高频互踢。
- 共用账号下有别人的作业：动手前核对作业名、资源池、端口（与主机清单一致）才会停止或提交。
- 别让平台当成脚本封号：请求头与网页一致（浏览器 UA、Origin、Referer），一次续租只登录一次，
  步骤之间像人点按钮一样隔几秒，等待时 20 秒查一次列表，出错不自动重试。
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import http.client
import http.cookiejar
import math
import inspect
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import fmt_time, host_ssh_key
from .state import write_atomic
from .util import now as board_now

SECRETS = {"platform": "labmon-platform", "platform-token": "labmon-platform-token"}   # 种类 → 钥匙串的服务名（已有条目接着用）
SECRET_NAMES = {"platform": "平台密码", "platform-token": "平台登录令牌"}
SSH_SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")   # ssh_keys/<owner>/<host_id> 的合法目录与文件名段
TOKEN_TTL = 48 * 3600                            # 登录令牌（JWT）的有效期：存成秘密，看板服务重启后接着用，免得重复登录
PORTS = (10000, 20000)                           # 平台前端对主机端口的校验范围
NAME_RE = re.compile(r"^[0-9A-Za-z_~-]{1,32}$")   # 平台前端对作业名的校验（^[0-9a-zA-Z-_\\~]*$，去掉反斜杠，限长）
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
PAGE = "/algorithmDeveloped/jobManagement"       # 作业管理页：网页发请求时的 Referer


class PlatformError(Exception):
    def __init__(self, msg: str = "", *, http_status: int | None = None) -> None:
        super().__init__(msg)
        self.http_status = http_status


def is_http_404(exc: BaseException) -> bool:
    """精确判定 PlatformError 是否属于 HTTP 404（优先校验 http_status，无状态码时仅匹配消息开头 404，绝不误匹配路径中含 404 的作业 ID，#1150）。"""
    if not isinstance(exc, PlatformError) or isinstance(exc, (AuthError, Refused, TransientError)):
        return False
    code = getattr(exc, "http_status", None)
    if code is not None:
        return int(code) == 404
    return bool(re.match(r"^(?:HTTP\s+Error\s+)?404(?:\b|$)", str(exc).strip(), re.I))


class AuthError(PlatformError):
    """令牌失效（HTTP 401 或 code -2）：同一账号只保留一个登录，网页上有人登录就会把这里顶下线。"""


class Refused(PlatformError):
    """平台明确拒绝了这次请求（code 不是 0）：请求到了、没生效，不同于网络出错时不知道生效没有。"""


class TransientError(PlatformError):
    """瞬态平台或网络故障（网络超时/连接重置/DNS、HTTP 429/5xx、维护页非 JSON、偶发验证码空值等），自动续登可按长间隔有限次退避自愈。"""

    def __init__(self, msg: str = "", *, http_status: int | None = None, retry_after: int = 0) -> None:
        super().__init__(msg, http_status=http_status)
        self.retry_after = retry_after


def retry_after(exc: Exception) -> int:
    """平台限流等待下限，兼容秒数和 HTTP 日期。"""
    if isinstance(exc, TransientError):
        return exc.retry_after
    if not isinstance(exc, urllib.error.HTTPError) or exc.code != 429:
        return 0
    value = str((exc.headers or {}).get("Retry-After") or "").strip()
    try:
        if value.isdecimal():
            return int(value)
        return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - board_now()))
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


# ---------- RSA（只用标准库） ----------
def _der(b: bytes, i: int) -> tuple[int, int, int]:
    """读一个 DER 元素：返回 (tag, 内容起点, 内容终点)。"""
    tag, n = b[i], b[i + 1]
    i += 2
    if n & 0x80:
        k = n & 0x7F
        n = int.from_bytes(b[i:i + k], "big")
        i += k
    return tag, i, i + n


def rsa_public_key(b64: str) -> tuple[int, int]:
    """SubjectPublicKeyInfo（MIIB… 的 base64）→ (n, e)。"""
    b = base64.b64decode(b64)
    _, s, _ = _der(b, 0)                 # SEQUENCE
    _, _, e1 = _der(b, s)                # AlgorithmIdentifier
    _, s2, e2 = _der(b, e1)              # BIT STRING，首字节是未用位数
    k = b[s2 + 1:e2]
    _, s3, _ = _der(k, 0)                # RSAPublicKey SEQUENCE
    _, a, ae = _der(k, s3)
    _, c, ce = _der(k, ae)
    return int.from_bytes(k[a:ae], "big"), int.from_bytes(k[c:ce], "big")


def rsa_encrypt(key: tuple[int, int], text: str) -> str:
    """PKCS#1 v1.5 加密，结果 base64，与 JSEncrypt.encrypt 相同。"""
    n, e = key
    k = (n.bit_length() + 7) // 8
    m = text.encode()
    if len(m) > k - 11:
        raise PlatformError("密码太长，RSA 加密不了")
    ps = b""
    while len(ps) < k - 3 - len(m):
        ps += bytes(x for x in secrets.token_bytes(k) if x)
    em = b"\x00\x02" + ps[:k - 3 - len(m)] + b"\x00" + m
    return base64.b64encode(pow(int.from_bytes(em, "big"), e, n).to_bytes(k, "big")).decode()


# ---------- 秘密（平台密码、平台登录令牌；#164） ----------
def _file_store() -> bool:
    """存在文件里（Linux；给了 LABMON_SECRETS 的不论平台）还是 macOS 钥匙串。"""
    return bool(os.environ.get("LABMON_SECRETS")) or sys.platform != "darwin"


def _off() -> bool:
    """测试用 LABMON_NO_KEYCHAIN：不碰真的秘密存放处（钥匙串、~/.config/labmon/secrets）；给了 LABMON_SECRETS（临时目录）的照常用它。"""
    return bool(os.environ.get("LABMON_NO_KEYCHAIN")) and not os.environ.get("LABMON_SECRETS")


def secrets_root() -> Path:
    """秘密文件根目录（缺省 ~/.config/labmon/secrets，LABMON_SECRETS 改；不在 state_root 下，冷备天然不含秘密）。"""
    return Path(os.environ.get("LABMON_SECRETS") or "~/.config/labmon/secrets").expanduser()


def secret_file(kind: str, user: str) -> Path:
    """文件后端的一份秘密：<目录>/<种类>/<账号>，目录 700、文件 600（目录缺省 ~/.config/labmon/secrets，LABMON_SECRETS 改）。"""
    if kind not in SECRETS or not user or "/" in user or user.startswith("."):
        raise PlatformError(f"秘密的种类或账号不对：{kind} {user!r}")
    return secrets_root() / kind / user


def secret(kind: str, user: str) -> str | None:
    """取一份秘密（kind 是 SECRETS 的键）：macOS 钥匙串，Linux 600 权限的文件；没有返回 None。原文不打印、不写日志。"""
    if _off():
        return None
    if _file_store():
        try:
            return secret_file(kind, user).read_text(encoding="utf-8").rstrip("\n") or None
        except FileNotFoundError:
            return None
    r = subprocess.run(["security", "find-generic-password", "-s", SECRETS[kind], "-a", user, "-w"], capture_output=True, text=True)
    return r.stdout.rstrip("\n") or None if r.returncode == 0 else None


def set_secret(kind: str, user: str, value: str) -> None:
    """存一份秘密（覆盖旧的）。文件后端先建 700 的目录，文件一建出来就是 600（state.write_atomic 的 mode）。"""
    if _off():
        return
    if _file_store():
        f = secret_file(kind, user)
        f.parent.mkdir(parents=True, exist_ok=True)
        for d in (f.parent.parent, f.parent):
            os.chmod(d, 0o700)
        write_atomic(f, value, mode=0o600)
        return
    subprocess.run(["security", "add-generic-password", "-U", "-s", SECRETS[kind], "-a", user, "-w", value], capture_output=True, text=True)


def del_secret(kind: str, user: str) -> None:
    if _off():
        return
    if _file_store():
        secret_file(kind, user).unlink(missing_ok=True)
        return
    subprocess.run(["security", "delete-generic-password", "-s", SECRETS[kind], "-a", user], capture_output=True, text=True)


def password(user: str) -> str:
    """平台密码（平台操作登录时取，只发给平台）；没放过就报怎么放。"""
    pw = secret("platform", user)
    if not pw:
        raise PlatformError(f"没有平台账号 {user} 的密码：在看板服务这台机器上跑 labmon secret set platform 放一次后再试")
    return pw


def prompt_secret(kind: str, user: str, ask: Callable[[str], str] | None = None) -> str:
    """labmon secret set：在终端输入一份秘密存起来，不回显、不进命令行参数与日志；返回存在哪的一句话。
    钥匙串交给 security 自己提示输入（-w 不带值）；文件后端用 getpass 输两遍、对上了才写。"""
    name = SECRET_NAMES[kind]
    if _off():
        raise PlatformError("设着 LABMON_NO_KEYCHAIN（测试用），不碰真的秘密存放处")
    if not _file_store():
        r = subprocess.run(["security", "add-generic-password", "-U", "-s", SECRETS[kind], "-a", user, "-w"])
        if r.returncode:
            raise PlatformError(f"security 没存成（退出码 {r.returncode}）")
        return f"{name}（{user}）存进了钥匙串（服务名 {SECRETS[kind]}）"
    ask = ask or getpass.getpass
    v = ask(f"{name}（{user}）：")
    if not v:
        raise PlatformError("没输入，什么都没存")
    if ask("再输一遍：") != v:
        raise PlatformError("两遍不一样，什么都没存")
    set_secret(kind, user, v)
    return f"{name}（{user}）存进了 {secret_file(kind, user)}（600 权限）"


# ---------- 外部机专用 SSH 密钥对（零私钥上传，#114） ----------
def _ssh_seg(val: str, what: str) -> str:
    s = str(val or "").strip()
    if not SSH_SEG_RE.fullmatch(s) or ".." in s:
        raise PlatformError(f"{what}格式不对：{val!r}")
    return s


def ssh_key_owner(owner: str | None) -> str:
    """外部机密钥目录的归属段：普通用户取小写账号名，管理员/未指定归属取 _admin。"""
    s = str(owner or "").strip().lower()
    return _ssh_seg(s, "密钥归属账号") if s else "_admin"


def ssh_key_path(owner: str | None, host_id: str) -> Path:
    """外部机专用 Ed25519 私钥路径：<LABMON_SECRETS>/ssh_keys/<owner>/<host_id>（目录 0700，私钥 0600，绝不进状态目录与冷备）。"""
    return secrets_root() / "ssh_keys" / ssh_key_owner(owner) / _ssh_seg(host_id, "主机 id")


def ssh_auth_cmd(pubkey: str) -> str:
    """用户在目标机粘贴一次即可授权看板专用公钥的一行命令。"""
    q = shlex.quote(pubkey.strip())
    return f"mkdir -p ~/.ssh && chmod 700 ~/.ssh && printf '%s\\n' {q} >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"


_SSH_KEY_TYPES = (
    "ssh-ed25519", "ssh-rsa", "ssh-dss",
    "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com",
)


def _ssh_fingerprint(pub_path: Path) -> str | None:
    """纯 Python 计算 OpenSSH 公钥 SHA256 指纹（与 ssh-keygen -lf 输出格式 SHA256:<base64去尾=> 100% 一致，免子进程 fork，#518）。"""
    try:
        text = pub_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        blob_b64: str | None = None
        if parts[0] in _SSH_KEY_TYPES or parts[0].startswith(("ssh-", "ecdsa-", "sk-")):
            blob_b64 = parts[1]
        else:
            for i, tok in enumerate(parts[:-1]):
                if tok in _SSH_KEY_TYPES or tok.startswith(("ssh-", "ecdsa-", "sk-")):
                    blob_b64 = parts[i + 1]
                    break
        if not blob_b64:
            continue
        try:
            blob = base64.b64decode(blob_b64, validate=True)
        except ValueError:
            return None
        if not blob:
            return None
        digest = hashlib.sha256(blob).digest()
        return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")
    return None


def ssh_key_info(owner: str | None, host_id: str) -> dict[str, str | None] | None:
    """读取已有外部机专用公钥与 SHA256 指纹（只读公钥，绝不返回私钥内容或路径）；不存在返回 None。"""
    if _off():
        return None
    priv = ssh_key_path(owner, host_id)
    pub = priv.with_name(priv.name + ".pub")
    if not (priv.is_file() and pub.is_file()):
        return None
    pubkey = pub.read_text(encoding="utf-8").strip()
    if not pubkey:
        return None
    return {"pubkey": pubkey, "fingerprint": _ssh_fingerprint(pub), "auth_cmd": ssh_auth_cmd(pubkey)}


def ensure_ssh_key(owner: str | None, host_id: str, *, rotate: bool = False) -> dict[str, str | None]:
    """在隔离秘密目录下按 (owner, host_id) 生成或读取专用 Ed25519 密钥对（目录 0700、私钥 0600）。
    零私钥上传：私钥永不离开看板机、不回显、不进日志与冷备；返回 {pubkey, fingerprint, auth_cmd}。"""
    if _off():
        raise PlatformError("设着 LABMON_NO_KEYCHAIN（测试用），不碰真的秘密存放处")
    priv = ssh_key_path(owner, host_id)
    pub = priv.with_name(priv.name + ".pub")
    base = secrets_root()
    ssh_dir = base / "ssh_keys"
    owner_dir = priv.parent
    owner_dir.mkdir(parents=True, exist_ok=True)
    for d in (base, ssh_dir, owner_dir):
        os.chmod(d, 0o700)
    if not rotate and priv.is_file() and pub.is_file():
        os.chmod(priv, 0o600)
        info = ssh_key_info(owner, host_id)
        if info:
            return info
    own_seg = ssh_key_owner(owner)
    hid_seg = _ssh_seg(host_id, "主机 id")
    tmp = owner_dir / f".{hid_seg}.{secrets.token_hex(4)}.tmp"
    tmp_pub = tmp.with_name(tmp.name + ".pub")
    try:
        r = subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", f"labmon:{own_seg}:{hid_seg}", "-f", str(tmp), "-q"],
            capture_output=True, text=True, timeout=30,
        )
        if r.returncode != 0:
            raise PlatformError(f"生成 SSH 密钥失败：{(r.stderr or r.stdout).strip() or f'退出码 {r.returncode}'}")
        os.chmod(tmp, 0o600)
        os.chmod(tmp_pub, 0o644)
        os.replace(tmp, priv)
        os.replace(tmp_pub, pub)
    finally:
        tmp.unlink(missing_ok=True)
        tmp_pub.unlink(missing_ok=True)
    info = ssh_key_info(owner, host_id)
    if not info:
        raise PlatformError("生成了 SSH 密钥但读不到公钥")
    return info


def del_ssh_key(owner: str | None, host_id: str) -> bool:
    """销毁外部机专用 SSH 密钥对（私钥与公钥一并 unlink，空目录顺手清理）。"""
    if _off():
        return False
    priv = ssh_key_path(owner, host_id)
    pub = priv.with_name(priv.name + ".pub")
    removed = False
    for f in (priv, pub):
        if f.exists() or f.is_symlink():
            f.unlink(missing_ok=True)
            removed = True
    try:
        if priv.parent.is_dir() and not any(priv.parent.iterdir()):
            priv.parent.rmdir()
    except OSError:
        pass
    return removed


def ssh_identity(h: dict | None) -> str | None:
    """主机配置 → 传给 lan.ssh_argv 的专用私钥路径（唯一实现）：
    仅当 ssh_key == "managed" 时返回路径（即使文件尚未生成也返回路径，配合 IdentitiesOnly=yes 绝不回退试看板宿主 ~/.ssh/ 里的维护者个人密钥）。"""
    if not h or host_ssh_key(h) != "managed":
        return None
    return str(ssh_key_path(h.get("owner"), str(h["id"])))


# ---------- 接口 ----------
def token_exp(token: str | None, at: float | None = None) -> float | None:
    """JWT 的到期时刻（payload 的 exp）；解不出来就按登录时刻加 48 小时。"""
    try:
        seg = token.split(".")[1]  # pyright: ignore[reportOptionalMemberAccess]  缺失时由下方 AttributeError 分支回退
        exp = json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4))).get("exp")
        if exp:
            return float(exp)
    except (AttributeError, IndexError, ValueError, TypeError):
        pass
    return at + TOKEN_TTL if at else None


def save_session(cli: "Client", user: str, at: float) -> None:
    """登录令牌存成秘密（与密码同一处），看板服务重启后接着用；同一账号只保留一个登录。"""
    set_secret("platform-token", user, json.dumps({"base": cli.base, "token": cli.token, "user_id": cli.user_id, "at": round(at)}))


def load_session(base: str, user: str, now: float | None = None) -> tuple["Client", float] | None:
    """存着的还没到期的令牌 → (客户端, 登录时刻)；没有、过期或不是这个平台的返回 None。"""
    try:
        d = json.loads(secret("platform-token", user) or "")
    except ValueError:
        return None
    exp = token_exp(d.get("token"), d.get("at"))
    if d.get("base") != base.rstrip("/") or not d.get("token") or not exp or exp - 600 < (time.time() if now is None else now):
        drop_session(user)
        return None
    cli = Client(base)
    cli.token, cli.user_id = d["token"], d.get("user_id")
    return cli, float(d.get("at") or 0)


def drop_session(user: str) -> None:
    del_secret("platform-token", user)


JOB_PAGE_SIZE = 50
STOP_TIMEOUT = 90  # /workManage/stop 停多卡容器常耗时超过默认 30s，单处透传更宽裕超时而不改默认 30s
CLOCK_OFFSET_MAX_S = 86400  # 允许校准的最大平台时钟偏差（±24h，过滤明显异常的 HTTP Date 头）


def _valid_clock_offset(offset_s: Any) -> float | None:
    if isinstance(offset_s, bool) or not isinstance(offset_s, (int, float)):
        return None
    val = float(offset_s)
    if not math.isfinite(val) or abs(val) > CLOCK_OFFSET_MAX_S:
        return None
    return val


def _header_date(headers: Any) -> str:
    if headers is None:
        return ""
    get = getattr(headers, "get", None)
    if callable(get):
        raw = get("Date")
        if raw is None and isinstance(headers, dict):
            raw = next((v for k, v in headers.items() if str(k).lower() == "date"), None)
        return str(raw or "").strip()
    return ""


def _parse_clock_offset(headers: Any, *, now: float | None = None) -> float | None:
    """从 HTTP 响应头 Date 解析平台与本机时钟偏移（server_ts - local_ts，秒）；缺头、非法或超限返回 None。"""
    raw = _header_date(headers)
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
    except (ValueError, TypeError, OverflowError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        server_ts = dt.timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return None
    local_ts = board_now() if now is None else float(now)
    return _valid_clock_offset(server_ts - local_ts)


def clock_offset(cli: Any) -> float | None:
    """读取客户端当前有效的平台时钟偏移（server_ts - local_ts，秒），缺省或非法返回 None。"""
    return _valid_clock_offset(getattr(cli, "clock_offset_s", None))


def adjusted_submit_time(cli: Any, local_t: float, fallback_offset_s: float | None = None) -> float:
    """将本机提交时刻 local_t 换算到平台时钟坐标系（唯一实现，#1503）：
    优先使用 cli.clock_offset_s（含 0.0），其次使用 fallback_offset_s，均不可用时原样返回 local_t。"""
    offset = clock_offset(cli)
    if offset is None:
        offset = _valid_clock_offset(fallback_offset_s)
    return float(local_t) if offset is None else float(local_t) + offset


class JobPage(list[dict]):
    """保留分页证据。单独的后续页永远不能作为完整列表。"""

    def __init__(self, data: dict, page_num: int = 1, page_size: int = JOB_PAGE_SIZE) -> None:
        page = data.get("page")
        nested = page if isinstance(page, dict) else {}
        rows = data.get("workManageVOList", data.get("list", nested.get("workManageVOList", nested.get("list"))))
        super().__init__(rows if isinstance(rows, list) else [])
        self.page_num = page_num
        self.page_size = page_size
        self.total: int | None = None
        self.pages: int | None = None
        self.response_page_num: int | None = None
        self.meta_conflict = not isinstance(rows, list)
        eff_size = max(1, min(page_size, JOB_PAGE_SIZE))
        try:
            totals = _page_values("total", data, nested)
            pages = _page_values("pages", data, nested)
            numbers = _page_values("pageNum", data, nested)
            if len(totals) > 1 or len(pages) > 1 or len(numbers) > 1:
                self.meta_conflict = True
            if len(totals) == 1:
                self.total = next(iter(totals))
            if len(pages) == 1:
                self.pages = next(iter(pages))
            if len(numbers) == 1:
                self.response_page_num = next(iter(numbers))
                if self.response_page_num != page_num:
                    self.meta_conflict = True
            self.truncated = (
                page_num != 1 or not isinstance(rows, list) or bool(numbers - {1})
                or bool(totals - {len(self)}) or bool(pages - ({1} if self else {0, 1}))
                or (not totals and len(self) >= eff_size)
            )
        except (ValueError, TypeError, OverflowError):
            self.meta_conflict = True
            self.truncated = True


def _page_values(key: str, *data: dict) -> set[int]:
    return {int(d[key]) for d in data if d.get(key) not in (None, "")}


def jobs_truncated(rows: list[dict]) -> bool:
    """没有分页信息的普通列表，满页时无法证明已经列全。"""
    return getattr(rows, "truncated", len(rows) >= JOB_PAGE_SIZE)


def job_id(row: dict) -> str | None:
    """平台作业 id 在列表和本地缓存中可为数字或字符串。"""
    jid = row.get("id")
    return None if jid in (None, "") else str(jid)


_SUBMIT_ID_KEYS = ("id", "workTaskId", "taskId", "jobId")
_SUBMIT_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
_SUBMIT_HEX_ID_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")
_SUBMIT_MIN_INT_ID = 100_000
_SUBMIT_ID_NOISE = frozenset({
    "ok", "success", "succeed", "succeeded", "done", "created", "submitted", "accepted",
    "running", "true", "false", "null", "none", "nil", "yes", "no", "error", "fail", "failed",
})


def submitted_job_id(resp: Any) -> str | None:
    """从 addWorkTask 返回的 data 提取可验证的新作业 id；无明确 id 时返回 None。
    - 字典显式 ID 键（_SUBMIT_ID_KEYS）可靠提取，拦截 0/负数/噪声词；
    - 标量整数拦截受影响行数/HTTP 状态码等小整数（< _SUBMIT_MIN_INT_ID）；
    - 标量字符串仅接受长数字（≥6 位）或合理形态的作业 ID（≥8 位含数字，或 ≥16 位纯 hex），排除通用状态词。"""
    if isinstance(resp, dict):
        for k in _SUBMIT_ID_KEYS:
            v = resp.get(k)
            if v in (None, "") or isinstance(v, bool):
                continue
            if isinstance(v, int):
                if v > 0:
                    return str(v)
                continue
            s = str(v).strip()
            if not s or not _SUBMIT_ID_RE.match(s) or s.lower() in _SUBMIT_ID_NOISE:
                continue
            if s.lstrip("-").isdigit():
                try:
                    if int(s) <= 0:
                        continue
                except ValueError:
                    continue
            return s
        return None
    if isinstance(resp, int) and not isinstance(resp, bool):
        return str(resp) if resp >= _SUBMIT_MIN_INT_ID else None
    if isinstance(resp, str):
        s = resp.strip()
        if not s or not _SUBMIT_ID_RE.match(s) or s.lower() in _SUBMIT_ID_NOISE:
            return None
        if s.lstrip("-").isdigit():
            try:
                v_int = int(s)
            except ValueError:
                return None
            return s if not s.startswith("-") and len(s) >= 6 and v_int >= _SUBMIT_MIN_INT_ID else None
        if (len(s) >= 8 and any(ch.isdigit() for ch in s)) or _SUBMIT_HEX_ID_RE.fullmatch(s):
            return s
    return None


def unique_jobs(rows: Iterable[dict]) -> list[dict]:
    """同一作业保留最后读到的一行，缺 id 的行各自保留。"""
    return list({job_id(row) or i: row for i, row in enumerate(rows)}.values())


@dataclass
class JobInventory:
    """受控多页查询的唯一聚合结果（全账号/单池/按名范围互不冒充）。"""

    rows: list[dict]
    history_complete: bool
    pages_read: int
    total: int | None = None
    reason: str | None = None
    task_name: str = ""
    pool_name: str = ""
    pool_fallback_used: bool = False

    def exact(self, *, task_name: str | None = None, pool_name: str | None = None) -> list[dict]:
        """在结果侧严格按作业名与资源池精确过滤（防平台子串模糊匹配或忽略 poolName）。"""
        want_name = self.task_name if task_name is None else task_name
        want_pool = self.pool_name if pool_name is None else pool_name
        return [
            r for r in self.rows
            if (not want_name or r.get("taskName") == want_name)
            and (not want_pool or r.get("poolName") == want_pool)
        ]


def supported_kwargs(fn: Any) -> set[str] | None:
    """返回调用对象支持的关键字集合；含 **kwargs 或无法解析签名时返回 None。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return None
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return None
    return set(sig.parameters)


def _call_jobs_meta(cli: Any, task_name: str = "", *, pool_name: str = "",
                    page_num: int = 1, page_size: int = JOB_PAGE_SIZE) -> tuple[list[dict], bool]:
    """兼容真实 Client.jobs 与旧签名 stub 客户端；返回 (页列表, 是否实际向服务端传了 pool_name)。"""
    fn = cli.jobs
    supported = supported_kwargs(fn)
    kw: dict[str, Any] = {}
    if pool_name and (supported is None or "pool_name" in supported):
        kw["pool_name"] = pool_name
    if page_num != 1:
        if supported is not None and "page_num" not in supported:
            raise TypeError("stub jobs 不支持 page_num")
        kw["page_num"] = page_num
    if page_size != JOB_PAGE_SIZE and (supported is None or "page_size" in supported):
        kw["page_size"] = page_size
    args = (task_name,) if task_name else ()
    try:
        return fn(*args, **kw), ("pool_name" in kw)
    except TypeError:
        # 仅在 Mock.side_effect 签名窄于 spec 时回退可安全省略的可选过滤参数；绝不静默丢弃 page_num > 1
        if "page_size" in kw:
            kw.pop("page_size")
            try:
                return fn(*args, **kw), ("pool_name" in kw)
            except TypeError:
                pass
        if "pool_name" in kw:
            kw.pop("pool_name")
            return fn(*args, **kw), False
        raise


def _call_jobs(cli: Any, task_name: str = "", *, pool_name: str = "",
               page_num: int = 1, page_size: int = JOB_PAGE_SIZE) -> list[dict]:
    """兼容真实 Client.jobs 与旧签名 stub 客户端（如 jobs(task_name="", page_num=1)）。"""
    return _call_jobs_meta(cli, task_name, pool_name=pool_name, page_num=page_num, page_size=page_size)[0]


def _page_meta(page: list[dict], page_size: int) -> tuple[int | None, int | None, int | None, bool, bool]:
    if isinstance(page, JobPage):
        return page.total, page.pages, page.response_page_num, page.meta_conflict, page.truncated
    return None, None, None, False, jobs_truncated(page)


def _job_inventory_once(cli: Any, *, task_name: str = "", pool_name: str = "",
                        max_pages: int = 2, page_size: int = JOB_PAGE_SIZE,
                        human: Callable[[], None] | None = None,
                        cursor: dict | None = None,
                        stop_if: Callable[[list[dict]], bool] | None = None) -> tuple[JobInventory, bool]:
    limit = max(1, int(max_pages))
    eff_size = max(1, min(page_size, JOB_PAGE_SIZE))
    all_rows: list[dict] = []
    seen_ids: set[str] = set()
    prev_ids: set[str] = set()
    pages_read = 0
    total: int | None = None
    pages: int | None = None
    anomaly: str | None = None
    reached_end = False
    sent_pool = False

    previous = dict(cursor or {})
    if cursor is not None:
        cursor.clear()
    skipped = 0
    for request in range(1, limit + 1):
        page_num = request + skipped
        if page_num > 1 and human is not None:
            human()
        try:
            page, used_pool = _call_jobs_meta(cli, task_name, pool_name=pool_name, page_num=page_num, page_size=page_size)
        except TypeError:
            anomaly = "客户端不支持分页查询"
            break
        if page_num == 1:
            sent_pool = used_pool
        if not isinstance(page, list):
            anomaly = "作业列表返回格式异常"
            break
        pages_read += 1
        p_total, p_pages, p_resp_num, p_conflict, p_trunc = _page_meta(page, page_size)
        cur_ids = {jid for r in page if isinstance(r, dict) and (jid := job_id(r)) is not None}

        if page_num == 1:
            total, pages = p_total, p_pages
            all_rows.extend(r for r in page if isinstance(r, dict))
            seen_ids |= cur_ids
            prev_ids = cur_ids
            if not p_trunc:
                rows = unique_jobs(all_rows)
                return JobInventory(rows=rows, history_complete=True, pages_read=1,
                                    total=total if total is not None else len(rows),
                                    reason=None, task_name=task_name, pool_name=pool_name), sent_pool
            if p_conflict:
                anomaly = "分页元数据异常或冲突"
                break
            if not page:
                anomaly = "首页为空但分页元数据指示仍有后续页"
                break
            # 跨轮始终重读首页。查询范围、首页顺序或总量变化时从头核验。
            prefix = previous.get("rows") or []
            if (prefix and previous.get("query") == [task_name, pool_name, page_size]
                    and (total, pages) == (previous.get("total"), previous.get("pages"))
                    and len(page) == eff_size and len(prefix) % eff_size == 0
                    and list(map(job_id, prefix[:eff_size])) == list(map(job_id, page))):
                skipped = len(prefix) // eff_size - 1
                all_rows.extend(prefix[eff_size:])
                seen_ids.update(str(r["id"]) for r in prefix)
            if stop_if is not None and stop_if(unique_jobs(all_rows)):
                rows = unique_jobs(all_rows)
                return JobInventory(rows=rows, history_complete=False, pages_read=1,
                                    total=total, reason="已命中目标，停止继续翻页",
                                    task_name=task_name, pool_name=pool_name), sent_pool
            continue

        if p_conflict or (p_resp_num is not None and p_resp_num != page_num):
            anomaly = "服务端返回重复或异常页码"
            break
        if page and cur_ids and (cur_ids == prev_ids or (len(cur_ids) == len(page) and cur_ids <= seen_ids)
                                 or (cursor is not None and cur_ids & seen_ids)):
            anomaly = "服务端翻页返回重复数据"
            break
        if total is not None and p_total is not None and p_total != total:
            anomaly = "翻页期间作业总数变化"
        elif total is None and p_total is not None:
            total = p_total
        if pages is not None and p_pages is not None and p_pages != pages:
            anomaly = "翻页期间作业总页数变化"
        elif pages is None and p_pages is not None:
            pages = p_pages

        all_rows.extend(r for r in page if isinstance(r, dict))
        seen_ids |= cur_ids
        prev_ids = cur_ids
        if not page or len(page) < eff_size or (pages is not None and page_num >= pages):
            reached_end = True
            break
        if total is not None and len(unique_jobs(all_rows)) >= total:
            reached_end = True
            break
        if stop_if is not None and stop_if(unique_jobs(all_rows)):
            break

    rows = unique_jobs(all_rows)
    if anomaly is not None:
        return JobInventory(rows=rows, history_complete=False, pages_read=pages_read,
                            total=total, reason=anomaly, task_name=task_name, pool_name=pool_name), sent_pool
    complete = (
        reached_end
        and (total is None or len(rows) == total)
        and (pages is None or pages_read + skipped >= pages)
    )
    if (cursor is not None and not reached_end and pages_read == limit
            and len(seen_ids) == len(rows) == (pages_read + skipped) * eff_size):
        cursor.update(query=[task_name, pool_name, page_size], rows=rows, total=total, pages=pages)
    reason = None if complete else f"历史记录超过单次读取上限（已读 {pages_read} 页）"
    return JobInventory(rows=rows, history_complete=complete, pages_read=pages_read,
                        total=total, reason=reason, task_name=task_name, pool_name=pool_name), sent_pool


def job_inventory(cli: Any, *, task_name: str = "", pool_name: str = "",
                  max_pages: int = 2, page_size: int = JOB_PAGE_SIZE,
                  human: Callable[[], None] | None = None,
                  stop_if: Callable[[list[dict]], bool] | None = None,
                  cursor: dict | None = None,
                  pool_fallback: bool = False) -> JobInventory:
    """受控读取最多 max_pages 页作业并去重合并（唯一多页聚合入口）。
    防服务端重复返回首页或翻页期间元数据冲突；不把未读完的历史伪装成完整集合。
    stop_if：可选早停断言，每页合并去重后若返回 True 则不再继续翻页（保留 history_complete=False）。
    cursor：回迁专用，续查已核验的整页，首页与按名回退也计入本轮预算。
    pool_fallback：当实际向服务端传了 pool_name 且返回无任何目标池行时，受控回退一次仅按 task_name 查询，
    保留 task_name / pool_name 范围由调用方经 exact() 在客户端严格精确过滤（防中文/括号 poolName 服务端过滤失效）。"""
    if cursor is not None and cursor.get("fallback"):
        inv, sent_pool = JobInventory([], False, 0), True
    else:
        inv, sent_pool = _job_inventory_once(
            cli, task_name=task_name, pool_name=pool_name, cursor=cursor,
            max_pages=max_pages, page_size=page_size, human=human, stop_if=stop_if,
        )
    need_fb = (
        not any(r.get("poolName") == pool_name for r in inv.rows)
        or (inv.history_complete and not inv.exact(task_name=task_name, pool_name=pool_name))
    )
    if pool_fallback and sent_pool and task_name and pool_name and need_fb:
        if human is not None and inv.pages_read:
            human()
        fb_pages = max(2, max_pages) if cursor is None else max_pages - inv.pages_read
        if cursor is not None and fb_pages <= 1:
            cursor.clear()
            cursor["fallback"] = True
            inv.history_complete = False
            inv.reason = "待下一轮按作业名复核"
            return inv
        fb, _ = _job_inventory_once(
            cli, task_name=task_name, pool_name="", cursor=cursor,
            max_pages=fb_pages, page_size=page_size, human=human, stop_if=stop_if,
        )
        if cursor:
            cursor["fallback"] = True
        return JobInventory(
            rows=fb.rows, history_complete=fb.history_complete,
            pages_read=inv.pages_read + fb.pages_read, total=fb.total,
            reason=fb.reason, task_name=task_name, pool_name=pool_name,
            pool_fallback_used=True,
        )
    return inv


class Client:
    def __init__(self, base: str, timeout: float = 30) -> None:
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.token: str | None = None
        self._retry_until = 0.0
        self.clock_offset_s: float | None = None
        self.user_id: str | int | None = None
        self.http = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.http.addheaders = [("User-Agent", UA), ("Accept-Language", "zh-CN,zh;q=0.9")]

    def _record_clock(self, headers: Any) -> None:
        offset = _parse_clock_offset(headers)
        if offset is not None:
            self.clock_offset_s = offset

    def _open(self, req: str | urllib.request.Request, timeout: float) -> Any:
        left = math.ceil(self._retry_until - time.monotonic())
        if left > 0:
            raise TransientError("平台限流，请稍后重试", http_status=429, retry_after=left)
        try:
            resp = self.http.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            self._record_clock(exc.headers)
            code = exc.code
            if code == 401:
                self.token = None
                raise AuthError("平台登录已失效（HTTP 401）", http_status=code) from None
            if code == 429 or 500 <= code <= 599:
                delay = retry_after(exc)
                if delay:
                    self._retry_until = time.monotonic() + delay
                raise TransientError(f"平台请求失败：{exc}", http_status=code, retry_after=delay) from None
            raise PlatformError(f"平台请求失败：{exc}", http_status=code) from None
        self._record_clock(getattr(resp, "headers", None))
        return resp

    def _get(self, url: str) -> str:
        try:
            with self._open(url, self.timeout) as r:
                return r.read().decode("utf-8", "replace")
        except (OSError, http.client.HTTPException) as e:
            raise TransientError(f"{url} 请求失败：{e}") from None

    def call(self, method: str, path: str, body: dict[str, Any] | None = None, *,
             timeout: float | None = None) -> Any:
        hdr = {"Content-Type": "application/json;charset=UTF-8", "Accept": "application/json, text/plain, */*",
               "Origin": self.base, "Referer": self.base + (PAGE if self.token else "/login")}
        if self.token:
            hdr["Authorization"] = self.token
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else (b"" if method == "POST" else None)
        req = urllib.request.Request(self.base + "/api" + path, data=data, method=method, headers=hdr)
        req_timeout = self.timeout if timeout is None else timeout
        try:
            with self._open(req, req_timeout) as r:
                d = json.loads(r.read())
        except (OSError, http.client.HTTPException) as e:
            raise TransientError(f"{path} 请求失败：{e}") from None
        except ValueError:
            raise TransientError(f"{path} 返回的不是 JSON") from None
        if str(d.get("code")) == "-2":
            raise AuthError(f"平台登录已失效（{d.get('msg') or '令牌失效'}）：可能有人在网页上登录了这个账号")
        if str(d.get("code")) != "0":
            raise Refused(f"{path}：{d.get('msg') or d.get('code')}")
        return d.get("data")

    def public_key(self) -> tuple[int, int]:
        html = self._get(self.base + "/")
        m = re.search(r'src="?(/?js/app[.\w]*\.js)', html)
        if not m:
            raise TransientError("平台首页里找不到 js/app.*.js")
        js = self._get(self.base + "/" + m.group(1).lstrip("/"))
        k = re.search(r"MI[A-Za-z0-9+/]{100,}={0,2}", js)        # SubjectPublicKeyInfo 的 base64
        if not k:
            raise TransientError("平台前端里找不到 RSA 公钥")
        return rsa_public_key(k.group(0))

    def captcha(self) -> str:
        d = self.call("GET", "/user/captchaImage")
        code = d.get("verifyCode") if isinstance(d, dict) else d
        if not code:
            raise TransientError("没取到验证码")
        return str(code)

    def login(self, user: str, password: str, code: str) -> None:
        d = self.call("POST", "/user/login", {"loginName": user, "passWord": rsa_encrypt(self.public_key(), password),
                                              "verifyCode": code, "time": fmt_time(time.time(), year=True, sec=True)})
        self.token = (d or {}).get("token")
        self.user_id = (d or {}).get("userId")
        if not self.token:
            raise PlatformError("登录返回里没有令牌")

    def jobs(self, task_name: str = "", *, pool_name: str = "", page_num: int = 1,
             page_size: int = JOB_PAGE_SIZE) -> JobPage:
        """按页查作业，默认每页 50 条。需要补页的调用方负责控制请求间隔。"""
        d = self.call("POST", "/workManage/list", {
            "adminFlag": 1,
            "pageReq": {"pageNum": page_num, "pageSize": page_size},
            "poolName": pool_name,
            "taskName": task_name,
        })
        return JobPage(d or {}, page_num, page_size)

    def roles(self, jid: str | int) -> list[dict]:
        return (self.call("GET", f"/workManage/getWorkTaskInfo/{jid}") or {}).get("workTaskRoleVOList") or []

    def stop(self, jid: str | int, *, timeout: float | None = None) -> None:
        self.call("POST", f"/workManage/stop?id={jid}", timeout=STOP_TIMEOUT if timeout is None else timeout)

    def clone(self, jid: str | int) -> dict:
        return self.call("POST", f"/workManage/clone?id={jid}")

    def submit(self, clone: dict) -> Any:
        return self.call("POST", "/submitWork/addWorkTask", submit_body(clone))

    # 提交向导里填下拉框用的只读接口（字段取自平台前端，见 docs/platform_scm.md）
    def pools(self) -> list[dict]:
        """各资源池（每行 poolId、poolName、host、specificationId、specificationName、quantityAvailable）。"""
        return self.call("GET", "/submitWork/getResourcePool/1") or []

    def specs(self, pool_id: str | int, *, timeout: float | None = None) -> list[dict]:
        """池里的规格：specificationId、specificationName、quantityAvailable、specificationAmount、isSchedule、queueNum。"""
        return self.call("GET", f"/submitWork/getResourceSpecification/{urllib.parse.quote(str(pool_id))}", timeout=timeout) or []

    def volumes(self) -> list[dict]:
        """账号能挂的存储卷：fullPath、volumeName。"""
        if not self.user_id:
            raise PlatformError("登录信息里没有 userId，读不了存储卷：重新登录一次")
        return self.call("POST", f"/dataManage/volumeByUserList/{self.user_id}") or []

    def image_repos(self, size: int = 50) -> list[dict]:
        """镜像仓库（id、depositoryName）第一页。"""
        return (self.call("POST", "/imageManage/queryArtifactsAndTags", {"page": {"pageNum": 1, "pageSize": size}}) or {}).get("rows") or []

    def image_tags(self, repo_id: str | int, size: int = 50) -> list[dict]:
        """一个仓库的标签（fullPath、tagName）第一页。"""
        body = {"repositoriesId": repo_id, "page": {"pageNum": 1, "pageSize": size}}
        return (self.call("POST", "/imageManage/queryArtifactsAndTags", body) or {}).get("rows") or []


def submit_body(c: dict[str, Any]) -> dict[str, Any]:
    """克隆结果 → 提交向导最后一步发出的请求体（字段对应见 docs/platform_scm.md）。"""
    body = {k: v for k, v in c.items() if k not in ("minFail", "minSuccess", "cloneStorageVolumeVOList", "cloneTaskRoleVOList")}
    body["storageVolumeAddDTOList"] = c.get("cloneStorageVolumeVOList") or []
    roles = []
    for r in c.get("cloneTaskRoleVOList") or []:
        roles.append({**{k: v for k, v in r.items() if k != "cloneTaskHostPortDTOList"},
                      "poolId": c.get("poolId"), "taskHostPortAddDTOList": r.get("cloneTaskHostPortDTOList") or []})
    body["taskRoleAddDTOList"] = roles
    return body


def clone_port_ok(c: dict, port: str | int) -> bool:
    return any(str(p.get("containerPort")) == "22" and str(p.get("hostPort")) == str(port)
               for r in c.get("cloneTaskRoleVOList") or [] for p in r.get("cloneTaskHostPortDTOList") or [])


def roles_port_ok(roles: list[dict], port: str | int) -> bool:
    return str(port) in roles_ssh_ports(roles)


def roles_ssh_ports(roles: list[dict]) -> set[str]:
    def pm(r: dict[str, Any]) -> dict[str, str | int]:
        m = r.get("portMap") or {}
        if isinstance(m, str):
            try:
                m = json.loads(m)
            except ValueError:
                m = {}
        return m
    return {str(port) for r in roles if (port := pm(r).get("22")) not in (None, "")}
