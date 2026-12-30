"""看板接口的客户端（#162）：命令行里会动东西的命令（wait、check、collect、worker、pause 等、project、borrow、host）都经 call 发到看板服务，
不再读写本机状态、不直接写主机清单、不直接 ssh。只用标准库。

    ~/.config/labmon/client.toml（LABMON_CLIENT 可改）    [[servers]] 依次试：url（内网入口在前；公网入口带 TX 上的路径前缀），可选 ca（内网入口的证书，钉住）、
                                                         cert + key（TX 要的客户端证书）。没有这个文件时连本机的内网入口（config.lan_url：看板服务就在这台时不用写）
    client.token（client.toml 旁边，600）                  命令行的令牌（labmon login 建的 project 令牌）；环境变量 LABMON_TOKEN 优先
    admin.token（同上）                                    labmon login --admin 建的 admin 令牌（默认 1 小时，内网可加 --never-expire 长期有效）：要管理员的命令先用它

重试：做两遍也没事的请求（读、长轮询）连不上（含 502/503/504）就退避重试（1、2、4…最多 15 秒一次），直到 patience 秒；会改东西的只在请求根本没送到
（连接被拒、找不到主机）时重试，回话断在半路的不重试、照实报“不知道做成没有”。备用的看板服务（#163）回 409 standby：没做，接着试下一个地址。
几个地址都不通抛 Unreachable。
令牌只放在 Authorization 头里，不打印、不进地址。
每个请求带 X-Labmon-Client: <这份命令行的提交>（HEADER，dist.version，#167）：看板据此说“该 labmon update 了”，#199 的最低客户端版本也按它认。
labmon update（update）：从看板取与它同一版本的 wheel 装上（GET /api/client/wheel，dist.py）。
"""
from __future__ import annotations

import contextlib
import getpass
import hashlib
import http.client
import http.cookiejar
import ipaddress
import json
import os
import socket
import ssl
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Iterator, Mapping, TypedDict, cast
from urllib.parse import quote, urlsplit

from . import config, i18n
from . import dist
from .cli_contract import QUEUE_MAX_BYTES, request_bytes
from .reply_contract import unique_reply_fields
from .state import write_atomic
from .worker import osutil

if TYPE_CHECKING:
    from argparse import ArgumentParser
    from email.message import Message

    class _Server(TypedDict):
        url: str
        ctx: ssl.SSLContext | None

PATIENCE = 15        # 一次性命令连不上最多再试这么久（秒），之后退出码 2
UPDATE_RETRY_S = 300  # wait 与供给端自动更新的尝试间隔
BACKOFF_MAX = 15     # 退避最长一次
RETRY = (502, 503, 504)        # 做两遍也没事的请求：这几个都重试
HEADER = config.CLIENT_HEADER
COMMIT_HEADER = config.COMMIT_HEADER
SKILL_CHANGED_HEADER = config.SKILL_CHANGED_HEADER

_STALE_HINTED = False          # 同一进程内经响应头自动提示客户端/skill 落后最多打印一次（#432）
_SUPPRESS_STALE = 0            # wait / check / update 等显式处理更新提示的入口嵌套抑制计数
_LAST_SERVER: str | None = None   # 最近一次 call() / _download_wheel() 成功响应 2xx 的入口 URL（由主节点调用方读取以绑定 /api/me，零路由硬编码，#867）

CLIENT_OUTDATED = 426
CLIENT_OUTDATED_RC = 5
CLIENT_OUTDATED_REASON = "client_outdated"


SHELLS = {"sh", "bash", "zsh", "dash", "fish", "ksh", "mksh", "tcsh", "csh", "login", "env", "nohup", "timeout", "setsid", "sudo", "su", "script", "xargs", "time", "labmon",
          "sandbox-exec", "bwrap", "codex-linux-sandbox", "codex-linux-san",  # Linux /proc 中进程名可能截到 15 字节
          "stdbuf", "unbuffer", "nice", "ionice"}
_WIN_SHELLS = SHELLS | {"cmd", "powershell", "pwsh", "wsl", "conhost"}
SESSION_ENV = ("LABMON_SESSION", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")  # 只用会话级标识，同一终端可有多个对话


_WinSnapshot = dict[int, tuple[int, str]]


def _proc(pid: int, snapshot: _WinSnapshot | None = None) -> tuple[int, str, str] | None:
    """返回父进程、命令名、启动时刻，读不到为 None。Windows 查快照，Linux 读 /proc，其余问 ps。"""
    if os.name == "nt":
        tree = osutil.win_proc_tree() if snapshot is None else snapshot
        if pid not in tree:
            return None
        ppid, exe = tree[pid]
        start = osutil.win_proc_start_ft(pid)
        return (ppid, exe.lower().removesuffix(".exe"), str(start)) if start is not None else None
    try:
        st = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        name, rest = st[st.index("(") + 1:st.rindex(")")], st[st.rindex(")") + 2:].split()
        return int(rest[1]), name, rest[19]
    except (OSError, ValueError, IndexError):
        pass
    try:
        out = subprocess.run(["ps", "-o", "ppid=,lstart=,comm=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout.split()
        return int(out[0]), Path(" ".join(out[6:])).name, " ".join(out[1:6])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def _session_ancestor() -> str | None:
    """跳过短命的 shell 与包装进程，取第一个会话宿主。"""
    snapshot = osutil.win_proc_tree() if os.name == "nt" else None
    # Windows 直接从快照找父进程，避免 getppid 再枚举一遍。
    pid = snapshot.get(os.getpid(), (0, ""))[0] if snapshot is not None else os.getppid()
    shells = _WIN_SHELLS if snapshot is not None else SHELLS
    seen = set()
    for _ in range(12):
        if pid <= 1 or pid in seen:
            break
        seen.add(pid)
        p = _proc(pid, snapshot)
        if p is None:
            break
        if p[1].lstrip("-") not in shells:
            return f"proc:{socket.gethostname()}:{pid}:{p[2]}"
        pid = p[0]
    return None


def session_id() -> str | None:
    """这条命令属于哪个会话（labmon wait 带给看板，一个项目只让一个会话等，#142）：只发 16 位哈希。
    依次取 SESSION_ENV；都没有时从父进程往上跳过 shell、沙箱与命令包装进程，取第一个别的祖先（Codex 的进程、用户的终端），
    按 (主机名, PID, 启动时刻) 算：同一会话每次重挂、自动更新后 exec 都一样，同时挂的 wait 与 wait --job 也一样。取不出为 None（看板不挡也不占）。"""
    raw = next((f"env:{os.environ[k]}" for k in SESSION_ENV if os.environ.get(k)), None) or _session_ancestor()
    return hashlib.sha256(raw.encode()).hexdigest()[:16] if raw else None


def login_hint(admin: bool = False) -> str:
    """看板回 401（没带令牌、令牌不认）时接在原因后面的那句：下一步谁做、跑哪条（#191）。经 call 进 Failed.msg，命令行各处打原因时都带上。
    admin：要管理员的命令（先用 admin.token，1 小时过期），指到 labmon login --admin。"""
    if os.environ.get("LABMON_TOKEN"):
        return i18n.cli("env_token", path=token_file(admin))
    if admin:
        return i18n.cli("admin_login", file=token_file(True))
    return i18n.cli("login", file=token_file())


class Unreachable(Exception):
    """几个地址都连不上（或会改东西的请求回话断在半路：lost 为真，不知道做成没有）。"""

    def __init__(self, msg: str, lost: bool = False) -> None:
        super().__init__(msg)
        self.lost = lost


class Failed(Exception):
    """看板回了错（4xx、别的 5xx）：code 是状态码，msg 是它说的原因，data 是回话的 JSON。"""

    def __init__(self, code: int, msg: str, data: dict | None = None) -> None:
        super().__init__(msg)
        self.code, self.msg, self.data = code, msg, data or {}


def ca_hint(reasons: Iterable[object]) -> str:
    """连不上的原因里有证书校验没过（CERTIFICATE_VERIFY_FAILED）时接在后面的那句（#96）：向谁要哪张证书、写到哪。call、login、取更新包共用；别的原因回空串。"""
    if not any("CERTIFICATE_VERIFY_FAILED" in str(r) for r in reasons):
        return ""
    ca = conf_file().parent / "ca" / "ca.crt"    # 存到哪与 ca 写什么同一个路径（LABMON_CLIENT 改了目录时也对得上）
    return i18n.cli("ca", path=ca, config=conf_file(), certificate=ca)


def conf_file() -> Path:
    return Path(os.environ.get("LABMON_CLIENT") or "~/.config/labmon/client.toml").expanduser()


def token_file(admin: bool = False) -> Path:
    return conf_file().parent / ("admin.token" if admin else "client.token")


def admin_meta_file() -> Path:
    """admin.token 的旁记元数据路径（权限 600，只记到期时刻与对应 admin.token 的 mtime_ns，绝不存令牌原文）。"""
    return token_file(True).with_name("admin.token.meta")


def _save_admin_meta(tok_path: Path, until: float | int | None) -> None:
    meta = admin_meta_file()
    try:
        mtime = tok_path.stat().st_mtime_ns
    except OSError:
        if until is None:
            meta.unlink(missing_ok=True)
        return
    write_atomic(meta, json.dumps({"until": until, "mtime": mtime}) + "\n", mode=0o600)


def admin_expired_hint(now: float | None = None) -> str | None:
    """admin.token 已过期时返回明确提示；长期有效（until 为 None）、未过期、无旁记、或 admin.token 已被外部替换（mtime_ns 不一致）返回 None。"""
    f = token_file(True)
    try:
        if not f.read_text(encoding="utf-8").strip():
            return None
        mtime = f.stat().st_mtime_ns
        meta = json.loads(admin_meta_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("mtime") != mtime:
        return None
    until = meta.get("until")
    if until is None or isinstance(until, bool) or not isinstance(until, (int, float)):
        return None
    if (time.time() if now is None else now) < until:
        return None
    return i18n.cli("expired", time=config.fmt_time(until), file=f)


def has_valid_admin_token(now: float | None = None) -> bool:
    """本地是否存在非空且未过期的 admin.token（供 worker start/stop/limit 等双路径命令自动兼容管理员习惯，不误拦普通用户）。"""
    if os.environ.get("LABMON_TOKEN"):
        return False
    f = token_file(True)
    try:
        if not f.read_text(encoding="utf-8").strip():
            return False
    except OSError:
        return False
    return admin_expired_hint(now) is None


def servers() -> list[_Server]:
    """要试的地址 [{url, ctx}]，按 client.toml 的顺序；没有 client.toml 时是本机的内网入口。写错抛 config.ConfigError。"""
    f = conf_file()
    if not f.is_file():
        url, ctx = config.lan_url(config.PORT)
        return [{"url": url, "ctx": ctx}]
    try:
        d = tomllib.loads(f.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as e:
        raise config.ConfigError(i18n.cli("read", file=f, error=e)) from e
    out: list[_Server] = []
    for s in d.get("servers") or []:
        if not isinstance(s, dict) or not str(s.get("url") or "").startswith(("http://", "https://")):
            raise config.ConfigError(i18n.cli("url", file=f, value=f'{s!r}'))
        ctx = None
        if s["url"].startswith("https://"):
            ctx = config.pinned(str(Path(s["ca"]).expanduser())) if s.get("ca") else ssl.create_default_context()
            if s.get("cert"):
                ctx.load_cert_chain(str(Path(s["cert"]).expanduser()), str(Path(s["key"]).expanduser()) if s.get("key") else None)
        out.append({"url": s["url"].rstrip("/"), "ctx": ctx})
    if not out:
        raise config.ConfigError(i18n.cli("no_servers", file=f))
    return out


def token(admin: bool = False) -> str | None:
    """这次用哪个令牌：LABMON_TOKEN；要管理员的先 admin.token，再 client.token。"""
    if os.environ.get("LABMON_TOKEN"):
        return os.environ["LABMON_TOKEN"].strip()
    for f in ([token_file(True)] if admin else []) + [token_file()]:
        try:
            t = f.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if t:
            return t
    return None


def opener(ctx: ssl.SSLContext | None = None, *handlers: urllib.request.BaseHandler) -> urllib.request.OpenerDirector:
    """连看板服务的 opener（命令行、tools/deploy.py、冷备 backup pull 共用，#195）：一律直连，不走环境变量（HTTPS_PROXY、HTTP_PROXY、ALL_PROXY）
    与 macOS 系统设置里的代理。看板的地址是内网入口或 TX 上的公网入口，都不该经本机的代理（Claude 应用里 HTTPS_PROXY 指向 Clash、NO_PROXY 没有
    10.x 时，连内网入口握手被代理断掉）。ctx：HTTPS 用的证书上下文（None 按系统的 CA）；handlers 另加的（登录时的 Cookie）。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), *([urllib.request.HTTPSHandler(context=ctx)] if ctx else []), *handlers)


def _disconnect_reason(error: object, data: bytes | None) -> str:
    if isinstance(error, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)) or getattr(error, "winerror", None) in (10053, 10054):
        if data and len(data) >= QUEUE_MAX_BYTES // 2:
            return f"连接中断，请求体为 {len(data)} 字节，可能超过服务端上限，请先核对提交结果"
        return "连接中断"
    return str(error) or type(error).__name__


def _once(srv: _Server, method: str, path: str, body: dict[str, Any] | None, headers: dict[str, str], timeout: float,
          op: urllib.request.OpenerDirector | None = None) -> tuple[int, dict[str, Any] | None, Message | dict[str, str]]:
    """发一次：返回 (状态码, JSON 或 None, 响应头)；请求没送到抛 _Down(sent=False)，发出去之后回话断了、超时了抛 _Down(sent=True)。"""
    hd = {"Accept": "application/json", HEADER: dist.version(), **headers, **i18n.cli_headers()}
    data = None
    if method in ("POST", "PUT", "PATCH", "DELETE"):
        hd["Content-Type"] = "application/json"
        data = request_bytes(body if body is not None else {})
    req = urllib.request.Request(srv["url"] + path, data=data, method=method, headers=hd)
    try:
        # 跳转后的建连失败不能证明原写请求未送达。登录流程显式传入自己的 opener。
        handlers = (_NoRedirect(),) if data is not None or path.startswith(("/api/maintenance/", "/api/me?primary=")) else ()
        with (op or opener(srv["ctx"], *handlers)).open(req, timeout=timeout) as r:
            raw, code, rh = r.read(), r.status, r.headers
    except urllib.error.HTTPError as e:
        code, rh = e.code, e.headers or {}
        try:
            raw = e.read()
        except (http.client.HTTPException, OSError):    # 错误的回话体没收全：状态码已经拿到，照它处理（仅幂等请求退避重试），只是没有原因那句
            raw = b""
    except urllib.error.URLError as e:
        # urllib 也会包装发送请求体时的断连。只有明确的建连前失败允许重发写请求。
        unsent = isinstance(e.reason, (ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError))
        raise _Down(not unsent, _disconnect_reason(e.reason, data)) from e
    except (http.client.HTTPException, OSError) as e:  # 发出去之后等回话时断了、超时了
        raise _Down(True, _disconnect_reason(e, data)) from e
    try:
        hook = unique_reply_fields if code == 409 or path in ("/api/queue/retry", "/api/queue/add") or path.startswith(("/api/maintenance/", "/api/me?primary=")) else None
        js = json.loads(raw, object_pairs_hook=hook) if raw else None
    except (ValueError, RecursionError):
        js = None
    return code, js, rh


@contextlib.contextmanager
def suppress_stale_hint() -> Iterator[None]:
    """在已显式处理更新提示的入口（wait / check / update）内抑制 call() 的自动 stderr 提示，避免重复打印两遍（#432）。"""
    global _SUPPRESS_STALE
    _SUPPRESS_STALE += 1
    try:
        yield
    finally:
        _SUPPRESS_STALE -= 1


def _maybe_stale_hint(headers: Message | Mapping[str, str]) -> None:
    """从服务端统一响应头检测版本与 skill 落后，复用 stale_hint() 仅在 stderr 打印一次（绝不污染 stdout）。"""
    global _STALE_HINTED
    if _STALE_HINTED or _SUPPRESS_STALE > 0 or not headers:
        return
    commit = headers.get(COMMIT_HEADER)
    if not commit:
        return
    changes = dist.decode_skill_header(headers.get(SKILL_CHANGED_HEADER))
    if hint := stale_hint(commit, changes):
        _STALE_HINTED = True
        print(f"[labmon] {hint}", file=sys.stderr)


class _Down(Exception):
    def __init__(self, sent: bool, why: str) -> None:
        super().__init__(why)
        self.sent, self.why = sent, why


def _http_error_message(code: int, js: dict[str, Any] | None) -> str:
    detail = js.get("error") if isinstance(js, dict) else None
    msg = detail if isinstance(detail, str) and detail else f"HTTP {code}"
    if code == 413:
        msg = "HTTP 413 请求体过大" + (f"：{msg}" if msg != "HTTP 413" else "，请缩小请求或拆分提交")
    return msg


def call(method: str, path: str, body: dict[str, Any] | None = None, *, admin: bool = False, timeout: float = 60, patience: float = PATIENCE, idem: bool | None = None,
         headers: dict | None = None, token_path: Path | None = None, only: str | None = None, auth_token: str | None = None) -> dict:
    """发到看板接口，回 JSON。几个地址依次试；连不上按模块说明退避重试到 patience 秒（0 是各试一遍就算）。
    idem：做两遍也没事（缺省 GET 是）；4xx 与别的 5xx 抛 Failed，都不通抛 Unreachable。
    only：只发到 client.toml 里这一个地址（调用方自己轮换入口时用，如 colab relay 的心跳交给 EphemeralTracker 轮换，#577）。
    auth_token：显式覆盖本次请求的 Bearer 令牌（如临时 Agent 预注册失败回滚时使用绑定单实例的 agent_token），绝不打印、不落盘。"""
    idem = method == "GET" if idem is None else idem
    global _LAST_SERVER
    _LAST_SERVER = None
    hd = dict(headers or {})
    if auth_token is None and admin and token_path is None and not os.environ.get("LABMON_TOKEN"):
        if expired := admin_expired_hint():
            raise Failed(401, expired)
    try:
        if auth_token is not None:
            tok = auth_token.strip()
        else:
            tok = token(admin) if token_path is None else token_path.read_text(encoding="utf-8").strip()
    except OSError as e:     # 指定的令牌文件读不了，和看板不认令牌一样是凭据问题（401），调用方按认证失败处理（#658）
        raise Failed(401, i18n.cli("read_token", file=token_path, error=e.strerror)) from e
    if tok:
        hd["Authorization"] = f"Bearer {tok}"
    try:
        srvs = servers()
    except config.ConfigError as e:
        raise Failed(0, str(e)) from e
    if only is not None:
        srvs = [s for s in srvs if s["url"] == only]
        if not srvs:
            raise Failed(0, i18n.cli("no_url", url=only))
    t0, wait, why = time.time(), 1.0, {}
    while True:
        standby = None
        standby_count = 0
        for s in srvs:
            try:
                code, js, rh = _once(s, method, path, body, hd, timeout)
            except _Down as d:
                if d.sent and not idem:
                    raise Unreachable(i18n.cli("lost", url=s['url'], reason=d.why), lost=True) from d
                why[s["url"]] = d.why
                continue
            # 只有明确的备用回执证明本次未执行。混有业务字段时，写操作不得换地址重发。
            if (code == 409 and isinstance(js, dict) and js.get("standby") is True
                    and (idem or (js.keys() <= {"standby", "error"} and isinstance(js.get("error", ""), str)))):
                why[s["url"]] = i18n.cli("standby", reason=js.get('error'))
                standby_count += 1
                standby = standby or js
                continue
            if idem and code in RETRY:
                why[s["url"]] = f"HTTP {code}" + (f"：{js.get('error')}" if isinstance(js, dict) and js.get("error") else "")
                continue
            if 200 <= code < 300:
                _LAST_SERVER = s["url"]
                _maybe_stale_hint(rh)
                return js if isinstance(js, dict) else {}
            msg = _http_error_message(code, js)
            uncertain = 300 <= code < 400 or code in RETRY or (code == 409 and (not isinstance(js, dict) or "standby" in js))
            if not idem and uncertain and "核对" not in msg:
                msg += i18n.cli("uncertain")
            if code == 401 and token_path is None and auth_token is None:
                msg += "；" + login_hint(admin)
            raise Failed(code, msg, js if isinstance(js, dict) else None)
        if standby and standby_count == len(srvs):   # 都连上了、都是备用：再试也一样
            raise Failed(409, standby.get("error") or i18n.cli("standby_default"), standby)
        if time.time() - t0 + wait > patience:
            raise Unreachable(i18n.cli("unreachable", details="；".join(f"{u}：{w}" for u, w in why.items())) + ca_hint(why.values()))
        time.sleep(wait)
        wait = min(wait * 2, BACKOFF_MAX)


def run(method: str, path: str, body: dict[str, Any] | None = None, *, admin: bool = False, ap: ArgumentParser | None = None, timeout: float = 600, as_json: bool = False,
        token_path: Path | None = None) -> int:
    """命令行一条命令走接口：回话 {rc, out, err} 原样打出、按 rc 退出；usage 是参数错（ap.error，退出码 2）。
    as_json：标准输出改打回话的 data（只读命令的 --json，#52），err 照打。看板回了错打它的原因、退出 3（要管理员的命令未指定 token_path 且 403 时加一句该怎么办）；连不上退出 2。"""
    try:
        r = call(method, path, body, admin=admin, timeout=timeout, token_path=token_path)
    except Failed as e:
        print(f"[labmon] {e.msg}" + (i18n.cli("admin_hint") if admin and token_path is None and e.code == 403 else ""), file=sys.stderr)
        return 3
    except Unreachable as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 2
    if r.get("usage") and ap is not None:
        ap.error(r["usage"])
    if not as_json and r.get("announcements"):
        from .cli_notice import hint
        hint(r)
    sys.stdout.write(json.dumps(r.get("data"), ensure_ascii=False, indent=1) + "\n" if as_json else r.get("out") or "")
    sys.stdout.flush()
    sys.stderr.write(r.get("err") or "")
    return int(r.get("rc") or 0)


def login(name: str | None = None, admin: bool = False, *, never_expire: bool = False) -> int:
    """labmon login：问名字与口令（不回显、不进参数），在第一个连得上的入口登录、建一个令牌、退出；令牌原文只写进令牌文件（600）。
    缺省建 project 令牌（client.token）；--admin 建 admin 令牌（admin.token，不覆盖 client.token，默认 1 小时，内网配 --never-expire 可长期有效）。"""
    if never_expire and not admin:
        print(i18n.cli("never"), file=sys.stderr)
        return 2
    try:
        srvs = servers()
    except config.ConfigError as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 3
    try:
        name = name or input(i18n.cli("username")).strip()
        pw = getpass.getpass(i18n.cli("password"))
    except (KeyboardInterrupt, EOFError):
        print(i18n.cli("cancelled"), file=sys.stderr)
        return 3
    why = []
    for s in srvs:
        jar = http.cookiejar.CookieJar()
        op = opener(s["ctx"], urllib.request.HTTPCookieProcessor(jar))
        try:
            code, js, _ = _once(s, "POST", "/api/login", {"name": name, "password": pw}, {}, 30, op)
        except _Down as d:
            why.append(f"{s['url']}：{d.why}")
            continue
        if code != 200:
            if isinstance(js, dict) and js.get("need_setup"):
                setup_url = f"{s['url']}/login?setup&name={quote(name, safe='')}"
                retry_cmd = "labmon login" + (" --admin" if admin else "") + (" --never-expire" if (admin and never_expire) else "")
                print(i18n.cli("setup_info", reason=js.get("error") or i18n.cli("setup_reason"),
                               url=setup_url, command=retry_cmd), file=sys.stderr)
                return 3
            if isinstance(js, dict) and js.get("setup_expired"):
                print(
                    f"[labmon] {js.get('error') or i18n.t('errors.expired', i18n.cli_lang())}",
                    file=sys.stderr,
                )
                return 3
            print(i18n.cli("login_failed", url=s['url'], reason=(js or {}).get('error') or f'HTTP {code}'), file=sys.stderr)
            return 3
        try:
            label = f"CLI ({socket.gethostname()})"
            payload: dict[str, Any] = {"name": label, "scopes": ["admin" if admin else "project"]}
            if admin and never_expire:
                payload["never_expire"] = True
            code, js, _ = _once(s, "POST", "/api/tokens/add", payload, {}, 30, op)
            if code != 200:
                print(i18n.cli("token_failed", reason=(js or {}).get('error') or f'HTTP {code}'), file=sys.stderr)
                try:
                    _once(s, "POST", "/api/logout", {}, {}, 5, op)
                except _Down:
                    pass
                return 3
            f = token_file(admin)
            js_d = cast(dict, js)
            # 成功回执由 /api/tokens/add 提供，_once 本身也能返回空响应。
            write_atomic(f, js_d["token"] + "\n", mode=0o600)
            if admin:
                _save_admin_meta(f, js_d.get("until"))
        except _Down as d:
            print(i18n.cli("token_lost", reason=d.why), file=sys.stderr)
            return 2
        try:
            _once(s, "POST", "/api/logout", {}, {}, 5, op)
        except _Down:
            pass
        if admin and js_d.get("until") is None:
            print(i18n.cli("signed_admin", url=s['url'], user=name, token=js_d['name'], scopes='、'.join(js_d['scopes']), path=f))
        else:
            until = i18n.cli("until", time=config.fmt_time(js_d['until'])) if js_d.get("until") else ""
            print(i18n.cli("signed", url=s['url'], user=name, token=js_d['name'], scopes='、'.join(js_d['scopes']), until=until, path=f))
        hint = stale_hint(js_d.get("commit"))
        if hint:
            print(f"[labmon] {hint}")
        return 0
    print("[labmon] " + i18n.cli("unreachable", details="；".join(why)) + ca_hint(why), file=sys.stderr)
    return 2


def stale_hint(server_commit: str | None, skill_changes: list[str] | None = None) -> str | None:
    """看板在跑的提交与这份命令行不同时的那句（labmon login、labmon check、labmon wait 共用）：
    看板发的 wheel 装的叫它 labmon update；含 skill 变更时点出变更节并展开待重读文件（仓库直跑模式仅在有 skill 变更时提示）。"""
    mine = dist.version()
    if not server_commit or server_commit == mine:
        return None
    changes = [c for c in (skill_changes or []) if isinstance(c, str) and c]
    if changes:
        shown = dist.skill_changes_text(changes)
        if dist.installed():
            paths = dist.skill_read_paths(changes)
            target = ("、".join(paths[:4]) + (f" 等 {len(paths)} 个文件" if len(paths) > 4 else "")) if paths else str(dist.skill_entry() / "SKILL.md")
            return i18n.cli("skill_installed", server=dist.short(server_commit), mine=dist.short(mine), changes=shown, paths=target)
        rels = dist.skill_read_paths(changes, include_base=False)
        target = ("、".join(rels[:4]) + (f" 等 {len(rels)} 个文件" if len(rels) > 4 else "")) if rels else "SKILL.md"
        return i18n.cli("skill_repo", server=dist.short(server_commit), mine=dist.short(mine), changes=shown, paths=target)
    if not dist.installed():
        return None
    return i18n.cli("stale", server=dist.short(server_commit), mine=dist.short(mine))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: urllib.request.Request, fp: object, code: int, msg: str, headers: Message, newurl: str) -> None:
        return None


def _download_wheel(source: tuple[str, Iterable[_Server]] | None = None) -> tuple[str, bytes, str]:
    """从首个能用的入口读取更新包。备用入口回 409 standby 时接着试。"""
    global _LAST_SERVER
    _LAST_SERVER = None
    try:
        if source is None:
            srvs = servers()
            tok = token()
        else:
            tok, srvs = source
    except (config.ConfigError, OSError) as e:
        raise Failed(0, str(e)) from e
    why = []
    for srv in srvs:
        req = urllib.request.Request(srv["url"] + "/api/client/wheel", headers={HEADER: dist.version(), **i18n.cli_headers()})
        if tok:
            req.add_unredirected_header("Authorization", f"Bearer {tok}")
        try:
            with opener(srv["ctx"], _NoRedirect()).open(req, timeout=60) as r:
                name = r.headers.get_filename() or ""
                commit = r.headers.get(COMMIT_HEADER) or ""
                if not dist.wheel_name_ok(name, commit):
                    raise Failed(0, i18n.cli("wheel"))
                _LAST_SERVER = srv["url"]
                return name, r.read(), commit
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise Failed(401, login_hint()) from e
            if e.code not in (409, *RETRY):
                raise Failed(e.code, i18n.cli("wheel_http", code=e.code)) from e
            why.append(f"{srv['url']}：HTTP {e.code}")
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            why.append(f"{srv['url']}：{getattr(e, 'reason', e)}")
    raise Unreachable(i18n.cli("download", details="；".join(why)) + ca_hint(why))


def install_update(expected: str | None = None, auto: bool = False, *, force_skill: bool = False,
                   source: tuple[str, Iterable[_Server]] | None = None) -> tuple[str, dist.Installed | None]:
    """从看板安装更新包。自动更新时下载必须与刚收到的主看板响应同一版本。已是这一版时回 None（labmon update、wait、供给端共用）。
    source 同时指定令牌和可信入口，供给端不得回退读取普通用户令牌。
    auto（wait 的自动更新）：这一版最近装不上、还没到再试的时候（dist.failed_wait），不下载、抛 Unavailable（#18）。装不上记下、装成清掉。"""
    global _LAST_SERVER
    _LAST_SERVER = None
    if auto and (why := dist.failed_wait(expected)):
        raise dist.Unavailable(why)
    name, data, commit = _download_wheel(source) if source is not None else _download_wheel()
    if expected and commit != expected:
        raise dist.Unavailable(i18n.cli("wheel_version"))
    if commit == dist.version():
        return commit, None
    with dist.update_temp_dir() as d:
        wheel_path = d / name
        wheel_path.write_bytes(data)
        try:
            got = dist.install_wheel(wheel_path, commit, force_skill=force_skill)
        except (OSError, subprocess.SubprocessError, dist.Unavailable) as e:
            with contextlib.suppress(OSError):  # 数据目录不可写时保留原安装错误
                dist.note_failure(commit, e)
            raise
    dist.clear_failure()
    return commit, got


def update(*, force_skill: bool = False) -> int:
    """从看板取更新包。只在新版本安装成功后切换命令，并在结尾显式打印各客户端 skill 入口体检结果并自动同步精确公网入口（#867）。"""
    if not dist.installed():
        print(i18n.cli("install"), file=sys.stderr)
        return 3
    global _LAST_SERVER
    _LAST_SERVER = None
    with suppress_stale_hint():
        try:
            commit, got = install_update(force_skill=force_skill)
        except Unreachable as e:
            print(f"[labmon] {e}", file=sys.stderr)
            return 2
        except Failed as e:
            print(f"[labmon] {e.msg}", file=sys.stderr)
            return 3
        except (OSError, subprocess.SubprocessError, dist.Unavailable) as e:
            print(i18n.cli("install_error", reason=e), file=sys.stderr)
            return 3
    wheel_srv = _LAST_SERVER
    if got is None:
        print(i18n.cli("current", version=dist.short(commit)))
        for note in dist.ensure_skill(force=force_skill):       # 补齐缺失/修断链；--force-skill 一键覆盖旧副本
            print(f"[labmon] {note}")
    else:
        print(i18n.cli("updated", version=dist.short(commit)))
        for note in got.notes:
            print(f"[labmon] {note}")
        mine = dist.skill_of(dist.HERE)
        if got.skill and mine.is_dir() and (changes := dist.skill_changes(mine, got.skill)):
            print(f"[labmon] {dist.skill_note(changes, dist.version(), commit, '在跑的会话请先重挂 labmon wait', old_dir=mine, new_dir=got.skill)}")
        if not dist.path_entry_points_to_fixed(got.path_entry, got.fixed):
            print(i18n.cli("path", fixed=got.fixed, path=got.path_entry))
    for line in dist.skill_status_lines():
        print(f"[labmon] {line}")
    if note := public_sync_note(sync_public_server_from_board(only=wheel_srv)):
        print(f"[labmon] {note}")
    return 0


_PRIVATE_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fc00::/7"),
)
_LOCAL_SUFFIXES = (".local", ".lan", ".lab", ".internal", ".home.arpa")


def _is_public_url(url: str) -> bool:
    """判断 client.toml 中的入口根地址是否为公网 HTTPS 入口（供 labmon url 拼接 Colab LABMON_URL 兜底，排除回环/私网/内网主机名）。"""
    if not url.startswith("https://"):
        return False
    host = (urlsplit(url).hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost":
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." in host and not host.endswith(_LOCAL_SUFFIXES)
    return not (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or any(ip in net for net in _PRIVATE_NETS))


def maintenance_primary() -> str:
    """只探测内网候选。主备与实际权限均由该入口确认，后续请求固定到同一地址。"""
    for srv in servers():
        url = srv["url"]
        parts = urlsplit(url)
        if (not parts.hostname or parts.username or parts.query or parts.fragment
                or _is_public_url(parts._replace(scheme="https").geturl())):
            continue
        try:
            me = call("GET", "/api/me?primary=1", admin=True, only=url, patience=0, timeout=4)
        except Unreachable:
            continue
        except Failed as exc:
            if exc.code == 409 and exc.data.get("standby") is True:
                continue
            raise
        if me.get("entry") == "lan" and me.get("maintenance_retry") is True:
            return url
    raise Failed(403, i18n.cli("maintenance_lan"))


def _clean_push_url(raw: object, *, require_public: bool = False) -> str | None:
    """校验并规范化可用于 Colab LABMON_URL 的 https:// 入口根地址：
    拒绝非字符串、空白/控制字符、逗号、query/fragment、userinfo 凭据与非法主机/端口；
    require_public=True 时另复用 _is_public_url() 排除回环/私网/内网主机名。"""
    if not isinstance(raw, str) or not raw:
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() for c in raw) or "," in raw or "?" in raw or "#" in raw:
        return None
    u = raw.rstrip("/")
    if not u.startswith("https://"):
        return None
    sp = urlsplit(u)
    if sp.scheme != "https" or sp.username is not None or sp.password is not None or sp.query or sp.fragment:
        return None
    if {"..", "."} & set(sp.path.split("/")):
        return None
    if config.host_pair(sp.netloc, 443) is None:
        return None
    try:
        port = sp.port
    except ValueError:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    if require_public and not _is_public_url(u):
        return None
    return u


def _has_same_host_prefixed(pub: str, local_urls: list[str]) -> bool:
    """判断 local_urls 中是否已有与 pub 同 scheme + 同 (host, port) 且带非空路径前缀的入口（复用 dist.server_url_key，#863、#867）。"""
    pub_k = dist.server_url_key(pub)
    if pub_k is None or pub_k[2]:
        return False
    for u in local_urls:
        k = dist.server_url_key(u)
        if k is not None and k[0] == pub_k[0] and k[1] == pub_k[1] and k[2]:
            return True
    return False


def sync_public_server(board_urls: object, *, path: Path | None = None) -> tuple[str, str] | None:
    """将已认证主看板返回的精确公网入口无损同步到本地 client.toml（安全门槛层；读写、URL 归一、残缺升级与双重校验统一复用 dist.merge_client_servers，#867）。
    安全边界：仅信任 board_urls.public_exact is True 且通过 _clean_push_url(..., require_public=True) 的合法公网 https:// 地址；
    仅当目标 client.toml 已存在且含 [[servers]] 时更新（绝不为宿主机新建文件）；异常一律静默降级返回 None。"""
    if not isinstance(board_urls, dict) or board_urls.get("public_exact") is not True:
        return None
    pub = _clean_push_url(board_urls.get("public"), require_public=True)
    if pub is None:
        return None
    f = conf_file() if path is None else Path(path)
    try:
        actions = dist.merge_client_servers(
            f, [(pub, None)],
            create=False, upgrade_bare=True, backup=False, require_existing_servers=True,
        )
    except (dist.Unavailable, OSError, UnicodeError):
        return None
    for act, url, _ in actions:
        if act in ("added", "upgraded"):
            return act, url
    return None


def public_sync_note(res: tuple[str, str] | None, *, path: Path | None = None) -> str | None:
    """生成脱敏的本地公网入口同步提示（仅输出文件路径，不回显带路径前缀的公网 URL）。"""
    if not res:
        return None
    f = conf_file() if path is None else Path(path)
    verb = "更新" if res[0] == "upgraded" else "补齐"
    return f"已自动{verb}公网入口到 {f}"


def sync_public_server_from_board(*, timeout: float = 3, path: Path | None = None, only: str | None = None) -> tuple[str, str] | None:
    """短超时（patience=0）拉取一次主看板 GET /api/me?primary=1 并同步精确公网入口到本地 client.toml（update 与旧看板 wait 共用，#867）。
    - 新版看板对 GET /api/me?primary=1 在备用节点回 409 standby，自动轮转至主节点；
    - 配合调用方传入 only（来自刚响应 /api/wait 或 /api/client/wheel 的主节点 URL），即使面对忽略查询串的旧版看板也能精准绑定主节点；
    - 本机无 client.toml 或无令牌直接短路不发请求；网络/鉴权/写盘失败静默降级返回 None。"""
    f = conf_file() if path is None else Path(path)
    try:
        if not f.is_file() or not token():
            return None
    except OSError:
        return None
    target = only
    if target is not None:
        try:
            if not any(s["url"] == target for s in servers()):
                target = None
        except (config.ConfigError, OSError):
            return None
    with suppress_stale_hint():
        try:
            me = call("GET", "/api/me?primary=1", timeout=timeout, patience=0, only=target)
        except (Unreachable, Failed):
            return None
    return sync_public_server(me.get("board_urls") if isinstance(me, dict) else None, path=f)


def urls(pid: str | None = None, *, srvs: list[_Server] | None = None) -> list[str]:
    """看板入口链接的唯一生成实现（每个入口一个，按 client.toml 顺序）：传入 pid 返回项目页链接，省略则返回看板根地址。"""
    items = servers() if srvs is None else srvs
    return [f"{s['url']}/p/{pid}/" for s in items] if pid else [f"{s['url']}/" for s in items]


def url_info(pid: str | None = None) -> dict:
    """labmon url [project] 的完整入口信息（#435、#851、#863）：复用 urls() 生成本地入口链接，再合并服务端下发的推模式边缘入口与公网入口。
    若本机有令牌，以短超时（patience=0）拉取 GET /api/me 读取 ephemeral_urls 与 board_urls；连不上或未登录时静默降级，保持离线可用。
    当 board_urls.public_exact 为假（仅域名/IP 缺子路径前缀）且本地 client.toml 已有同主机（同 scheme+netloc）带路径前缀的公网入口时，
    不将缺前缀的残缺地址拼入 labmon_url。
    labmon_url 按「ephemeral_urls → 本地公网 HTTPS 入口 → board_urls.public（合法公网 https://）」保序去重拼接。"""
    srvs = servers()
    page_urls = urls(pid, srvs=srvs)
    pub_urls = [u for s in srvs if (u := _clean_push_url(s["url"], require_public=True)) is not None]
    ephemeral: list[str] = []
    board_pub: list[str] = []
    if token():
        try:
            me = call("GET", "/api/me", timeout=3, patience=0)
        except (Unreachable, Failed):
            me = {}
        if isinstance(me, dict):
            raw = me.get("ephemeral_urls")
            if isinstance(raw, list):
                ephemeral = list(dict.fromkeys(
                    u for x in raw if (u := _clean_push_url(x)) is not None
                ))
            b_urls = me.get("board_urls")
            if isinstance(b_urls, dict):
                if (pub := _clean_push_url(b_urls.get("public"), require_public=True)) is not None:
                    pub_exact = bool(b_urls.get("public_exact"))
                    if pub_exact or not _has_same_host_prefixed(pub, pub_urls):
                        board_pub = [pub]
    merged = list(dict.fromkeys([*ephemeral, *pub_urls, *board_pub]))
    return {"project": pid, "urls": page_urls, "ephemeral_urls": ephemeral, "labmon_url": ",".join(merged)}
