"""纯 Python Google Drive OAuth 2.0（RFC 8252 + PKCE S256）客户端与两级 Client ID 自动发现（#1239）。

职责与凭据边界（唯一实现）：
- 仅申请 Google Drive 读写权限（https://www.googleapis.com/auth/drive），绝不申请 Colab 执行权限；
- 两级桌面应用 OAuth Client ID 自动发现：
  1. 本机优先：~/.config/labmon/drive_oauth_client.json（可用 LABMON_DRIVE_OAUTH_CLIENT 覆盖，兼容 Google Cloud 原始 installed JSON 与扁平 JSON）；
  2. 看板团队级自动拉取：GET /api/colab/drive-oauth-client?for=cli（仅已登录成员按需拉取，看板只存客户端标识，绝不存任何用户 refresh_token）；
- 个人 refresh_token 严格保存在各自本机 ~/.config/labmon/drive_oauth.json（0600，可用 LABMON_DRIVE_OAUTH_TOKEN 覆盖），永不上传看板、永不下发 VM；
- 服务端团队客户端配置保存于 state_root()/colab_drive_oauth_client.json（0600，已入 backup.SKIP 不进冷备）；页面查询仅返脱敏 client_id_masked，绝不回显明文 client_secret。
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import html
import http.server
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Sequence, Tuple

from . import colab_cli as CC
from . import colab_drive_sync as CDS
from . import i18n
from . import lease as LS
from . import util
from .state import _lock as _state_lock, load_json, state_root, write_atomic
from .worker.osutil import file_lock

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
DEFAULT_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
DEFAULT_OAUTH_TIMEOUT_S = 20.0
DEFAULT_LOGIN_TIMEOUT_S = 300.0

BOARD_CLIENT_FILENAME = "colab_drive_oauth_client.json"
ENV_CLIENT_PATH = "LABMON_DRIVE_OAUTH_CLIENT"
ENV_TOKEN_PATH = "LABMON_DRIVE_OAUTH_TOKEN"

_ALLOWED_AUTH_HOSTS = frozenset({"accounts.google.com"})
_ALLOWED_TOKEN_HOSTS = frozenset({"oauth2.googleapis.com", "www.googleapis.com"})
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,256}$")
_CLIENT_SECRET_RE = re.compile(r"^[^\s\x00-\x1f\x7f]{6,256}$")
_APP_NAME_MAX = 80
_BOARD_CACHE_LOCK = threading.Lock()
_BOARD_CLIENT_CACHE: Optional[Tuple[float, Dict[str, Any]]] = None
_BOARD_CACHE_TTL_S = 60.0

INVALID_GRANT_GUIDE = (
    "Google Drive 授权已过期或被撤销（invalid_grant）。"
    "请运行 `labmon colab drive-login`（约 3 秒重登）。"
    "若每 7 天反复过期，请管理员或自建者在 Google Auth Platform 点一次「发布应用（跳过付费验证）」"
    "或改用 Google Workspace 内部应用，即可永久免 7 天过期。"
)


def _cli_lang(lang: Optional[str] = None) -> str:
    return lang if lang in i18n.SUPPORTED_LANGS else i18n.resolve_lang()


def first_login_browser_hint(app_name: str = "", *, lang: Optional[str] = None) -> str:
    """新成员首次浏览器授权未验证应用警告的中英双语统一安心引导（CLI、看板与 skill 同源口径）。"""
    nm = (app_name or "").strip()
    if _cli_lang(lang) == "en":
        target = nm or "app"
        return (
            "First-time Google Drive authorization guide:\n"
            "  1. Why the warning: This self-hosted desktop OAuth app hasn't gone through Google commercial review, so \"unverified app\" is expected.\n"
            "  2. Is it safe: Your token stays locally (mode 0600), is never uploaded to the dashboard, cannot be read by owners/admins, and can be revoked anytime in your Google Account permissions.\n"
            f"  3. What to click: Verify the app name \"{target}\", then click \"Advanced → Go to {target} (unsafe) → Continue\" (first time only)."
        )
    target = f"转至 {nm}（不安全）" if nm else "转至应用（不安全）"
    label = nm or "应用"
    return (
        "首次 Google Drive 授权说明：\n"
        "  1. 为什么弹警告：课题组自建桌面授权应用未走 Google 商业审核，弹出「未验证应用」属正常现象。\n"
        "  2. 安不安全：授权凭据仅以 0600 权限存在你本机，绝不上传看板，池主和管理员均无法获取，随时可在 Google 账号权限页一键撤销。\n"
        f"  3. 怎么点：核对应用名「{label}」后，点左下角「高级 → {target}→ 继续」（仅首次需要，后续长期免重复确认）。"
    )


def _default_board_auth_notifier(authorized: bool) -> None:
    """静默回传账号级脱敏 Drive 授权布尔态至看板（绝不上传任何 token/凭据字段，失败不影响本地操作）。"""
    if os.environ.get("LABMON_NO_KEYCHAIN") == "1" and not (os.environ.get("LABMON_CLIENT") or "").strip():
        return
    from . import client as CL
    from .config import ConfigError
    try:
        # 复用 client 现有令牌与入口解析：宿主机无 client.toml 但已有本机令牌时照常走默认本机入口
        if not CL.token():
            return
        CL.call("POST", "/api/account/drive-auth", {"authorized": bool(authorized)}, timeout=10, patience=0)
    except (CL.Failed, CL.Unreachable, ConfigError, OSError):
        return


class DriveOAuthError(RuntimeError):
    """纯 Python Google Drive OAuth 配置、登录或刷新异常（带脱敏稳定错误码）。"""

    def __init__(self, message: str, *, code: str = "login_required") -> None:
        super().__init__(message)
        self.code = code


def _no_keychain_blocked(explicit: Optional[Path], env_key: str) -> bool:
    return explicit is None and os.environ.get("LABMON_NO_KEYCHAIN") == "1" and not (os.environ.get(env_key) or "").strip()


def local_client_path(override: Optional[Path] = None) -> Path:
    """本机桌面 OAuth Client ID 配置文件路径（默认 ~/.config/labmon/drive_oauth_client.json）。"""
    if override is not None:
        return Path(override).expanduser()
    raw = (os.environ.get(ENV_CLIENT_PATH) or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path("~/.config/labmon/drive_oauth_client.json").expanduser()


def local_token_path(override: Optional[Path] = None) -> Path:
    """本机个人 Google Drive OAuth 凭据路径（默认 ~/.config/labmon/drive_oauth.json，0600）。"""
    if override is not None:
        return Path(override).expanduser()
    raw = (os.environ.get(ENV_TOKEN_PATH) or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path("~/.config/labmon/drive_oauth.json").expanduser()


def board_client_path() -> Path:
    """看板服务端团队级桌面 OAuth Client ID 配置文件路径（已入 backup.SKIP 不进冷备）。"""
    return state_root() / BOARD_CLIENT_FILENAME


def mask_client_id(client_id: str) -> str:
    """脱敏展示 client_id（仅保留首尾少量字符，不泄露完整标识）。"""
    cid = (client_id or "").strip()
    if not cid:
        return ""
    if len(cid) <= 14:
        return cid[:3] + "…" + cid[-3:] if len(cid) > 6 else "***"
    return f"{cid[:6]}…{cid[-6:]}"


def _clean_app_name(raw: object) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("app_name 须为字符串")
    name = " ".join(raw.strip().split())
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError("app_name 含非法控制字符")
    return name[:_APP_NAME_MAX]


def _validate_oauth_uri(raw: object, default_uri: str, allowed_hosts: frozenset[str], label: str, *, allow_custom_uri: bool = False) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default_uri
    if not isinstance(raw, str):
        raise ValueError(f"{label} 须为字符串")
    val = raw.strip()
    parsed = urllib.parse.urlsplit(val)
    if allow_custom_uri:
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"{label} 格式不合法")
        return val
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in allowed_hosts:
        raise ValueError(f"{label} 仅允许 Google 官方 HTTPS 端点")
    return val


def parse_oauth_client_payload(raw: object, *, allow_custom_uri: bool = False) -> Dict[str, str]:
    """唯一解析并校验桌面应用 OAuth Client 配置（兼容 Google Cloud 原始 installed JSON 与扁平 JSON）。"""
    obj: Any = raw
    if isinstance(obj, str):
        text = obj.strip()
        if not text:
            raise ValueError("OAuth 客户端配置 JSON 不能为空")
        try:
            obj = json.loads(text)
        except ValueError:
            raise ValueError("OAuth 客户端配置不是合法 JSON") from None
    if not isinstance(obj, Mapping):
        raise ValueError("OAuth 客户端配置须为 JSON 对象")

    if isinstance(obj.get("raw_json"), str) and obj["raw_json"].strip():
        nested = parse_oauth_client_payload(obj["raw_json"], allow_custom_uri=allow_custom_uri)
        app_override = _clean_app_name(obj.get("app_name")) if obj.get("app_name") is not None else ""
        if app_override:
            nested["app_name"] = app_override
        return nested

    app_name_top = _clean_app_name(obj.get("app_name")) if obj.get("app_name") is not None else ""
    if "web" in obj and "installed" not in obj and not obj.get("client_id"):
        raise ValueError("检测到「Web 应用」凭据，请在 Google Cloud 控制台创建「桌面应用（Desktop app）」类型的 OAuth 客户端")
    inner: Mapping[str, Any] = obj["installed"] if isinstance(obj.get("installed"), Mapping) else obj

    cid = str(inner.get("client_id") or "").strip()
    csec = str(inner.get("client_secret") or "").strip()
    if not cid or not _CLIENT_ID_RE.fullmatch(cid):
        raise ValueError("client_id 缺失或格式不合法")
    if not csec or not _CLIENT_SECRET_RE.fullmatch(csec):
        raise ValueError("client_secret 缺失或格式不合法")
    auth_uri = _validate_oauth_uri(inner.get("auth_uri"), DEFAULT_AUTH_URI, _ALLOWED_AUTH_HOSTS, "auth_uri", allow_custom_uri=allow_custom_uri)
    token_uri = _validate_oauth_uri(inner.get("token_uri"), DEFAULT_TOKEN_URI, _ALLOWED_TOKEN_HOSTS, "token_uri", allow_custom_uri=allow_custom_uri)
    app_name = app_name_top or _clean_app_name(inner.get("app_name"))
    out = {
        "client_id": cid,
        "client_secret": csec,
        "auth_uri": auth_uri,
        "token_uri": token_uri,
    }
    if app_name:
        out["app_name"] = app_name
    return out


def format_public_client_summary(record: Optional[Mapping[str, Any]], *, can_manage: bool = False) -> Dict[str, Any]:
    """生成看板页面与常规 GET 接口的脱敏摘要（绝不含明文 client_secret 或完整 client_id）。"""
    if not record or not str(record.get("client_id") or "").strip():
        return {
            "configured": False,
            "client_id_masked": "",
            "app_name": "",
            "updated_at": None,
            "updated_by": None,
            "can_manage": bool(can_manage),
        }
    return {
        "configured": True,
        "client_id_masked": mask_client_id(str(record["client_id"])),
        "app_name": str(record.get("app_name") or ""),
        "updated_at": record.get("updated_at"),
        "updated_by": record.get("updated_by"),
        "can_manage": bool(can_manage),
    }


def load_board_client_record() -> Optional[Dict[str, Any]]:
    """只读加载看板服务端落盘的团队桌面 OAuth Client 配置；损坏或缺失返回 None。"""
    p = board_client_path()
    if not p.is_file():
        return None
    raw = load_json(p, None)
    if not isinstance(raw, dict):
        return None
    try:
        parsed = parse_oauth_client_payload(raw)
    except ValueError:
        return None
    return {
        **parsed,
        "updated_at": raw.get("updated_at"),
        "updated_by": raw.get("updated_by"),
    }


def get_board_client(*, include_secret: bool = False, can_manage: bool = False) -> Dict[str, Any]:
    """看板 GET /api/colab/drive-oauth-client 的唯一读实现。"""
    rec = load_board_client_record()
    summary = format_public_client_summary(rec, can_manage=can_manage)
    if not include_secret or not rec:
        return summary
    return {
        **summary,
        "client_id": rec["client_id"],
        "client_secret": rec["client_secret"],
        "auth_uri": rec["auth_uri"],
        "token_uri": rec["token_uri"],
    }


def save_board_client(raw: object, *, updated_by: str) -> Dict[str, Any]:
    """看板管理员保存团队桌面 OAuth Client 配置（走主备租约门控 + 0600 原子写，返脱敏摘要）。"""
    LS.need("保存团队 Google Drive OAuth 客户端配置")
    parsed = parse_oauth_client_payload(raw)
    record: Dict[str, Any] = {
        **parsed,
        "updated_at": round(float(util.now()), 3),
        "updated_by": str(updated_by or "").strip()[:64] or "admin",
    }
    p = board_client_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(p, json.dumps(record, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    return format_public_client_summary(record, can_manage=True)


def clear_board_client() -> Dict[str, Any]:
    """看板管理员清除团队桌面 OAuth Client 配置（走主备租约门控）。"""
    LS.need("清除团队 Google Drive OAuth 客户端配置")
    p = board_client_path()
    try:
        p.unlink(missing_ok=True)
    except OSError:
        pass
    return format_public_client_summary(None, can_manage=True)


def save_local_client(raw: object, *, client_path: Optional[Path] = None, allow_custom_uri: bool = False) -> Tuple[Path, Dict[str, str]]:
    """校验并将本机桌面 OAuth Client 配置以 0600 原子保存到 ~/.config/labmon/drive_oauth_client.json。"""
    parsed = parse_oauth_client_payload(raw, allow_custom_uri=allow_custom_uri)
    dst = local_client_path(client_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(dst, json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    return dst, parsed


def load_local_client(client_path: Optional[Path] = None, *, allow_custom_uri: bool = False) -> Optional[Dict[str, str]]:
    """只读读取本机 ~/.config/labmon/drive_oauth_client.json；无文件时返回 None。"""
    if _no_keychain_blocked(client_path, ENV_CLIENT_PATH):
        return None
    p = local_client_path(client_path)
    if not p.is_file():
        return None
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise DriveOAuthError(f"无法读取本机 OAuth 客户端配置 {p}：{exc}", code="oauth_client_missing") from None
    try:
        return parse_oauth_client_payload(text, allow_custom_uri=allow_custom_uri)
    except ValueError as exc:
        raise DriveOAuthError(f"本机 OAuth 客户端配置 {p} 无效：{exc}", code="oauth_client_missing") from None


def _default_board_client_fetcher() -> Optional[Dict[str, Any]]:
    from . import client as CL
    try:
        resp = CL.call("GET", "/api/colab/drive-oauth-client?for=cli", timeout=15)
    except (CL.Failed, CL.Unreachable, OSError):
        return None
    return resp if isinstance(resp, dict) else None


def invalidate_board_client_cache() -> None:
    global _BOARD_CLIENT_CACHE
    with _BOARD_CACHE_LOCK:
        _BOARD_CLIENT_CACHE = None


def resolve_oauth_client(
    *,
    client_path: Optional[Path] = None,
    board_fetcher: Optional[Callable[[], Optional[Mapping[str, Any]]]] = None,
    allow_board: bool = True,
    allow_custom_uri: bool = False,
) -> Tuple[Dict[str, str], str]:
    """两级桌面 OAuth Client ID 自动发现唯一实现：
    1. 优先读本机 ~/.config/labmon/drive_oauth_client.json（或 LABMON_DRIVE_OAUTH_CLIENT）；
    2. 本机未配时，自动向已登录看板 GET /api/colab/drive-oauth-client?for=cli 拉取团队配置。
    返回 (client_dict, source)，source 为 'local' 或 'board'。
    """
    local_cfg = load_local_client(client_path, allow_custom_uri=allow_custom_uri)
    if local_cfg is not None:
        return local_cfg, "local"

    if allow_board:
        global _BOARD_CLIENT_CACHE
        raw_board: Optional[Mapping[str, Any]] = None
        if board_fetcher is not None:
            raw_board = board_fetcher()
        else:
            now = float(util.now())
            with _BOARD_CACHE_LOCK:
                if _BOARD_CLIENT_CACHE is not None and now - _BOARD_CLIENT_CACHE[0] < _BOARD_CACHE_TTL_S:
                    raw_board = dict(_BOARD_CLIENT_CACHE[1])
            if raw_board is None:
                fetched = _default_board_client_fetcher()
                if isinstance(fetched, dict) and fetched.get("configured") and fetched.get("client_id"):
                    with _BOARD_CACHE_LOCK:
                        _BOARD_CLIENT_CACHE = (now, dict(fetched))
                raw_board = fetched
        if isinstance(raw_board, Mapping) and raw_board.get("configured") is True and raw_board.get("client_id"):
            try:
                parsed = parse_oauth_client_payload(raw_board, allow_custom_uri=allow_custom_uri)
                return parsed, "board"
            except ValueError:
                pass

    raise DriveOAuthError(
        "未找到 Google Drive OAuth 桌面客户端配置。"
        "管理员可在看板「#/colab」顶部一次性配置团队桌面 OAuth Client ID（全组零配置即用）；"
        "个人自建用户请从 Google Cloud 控制台下载桌面应用 JSON 后运行 "
        "`labmon colab drive-login --client-file <下载的JSON路径>`。",
        code="oauth_client_missing",
    )


@contextlib.contextmanager
def _token_lock(p: Path) -> Iterator[None]:
    # 锁文件随路径保留，授权文件原子替换或删除后，各进程仍锁同一个文件。
    lock = p.with_name(p.name + ".lock")
    with _state_lock(Path(os.path.normcase(lock.resolve()))), file_lock(lock):
        yield


def _read_local_token(p: Path) -> Optional[Dict[str, Any]]:
    raw = load_json(p, None)
    if not isinstance(raw, dict):
        return None
    if not str(raw.get("refresh_token") or "").strip() and not str(raw.get("access_token") or "").strip():
        return None
    return raw


def load_local_token(token_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """短锁内读取授权快照。缺失、不可读或损坏时均不得复用内存凭据。"""
    if _no_keychain_blocked(token_path, ENV_TOKEN_PATH):
        return None
    p = local_token_path(token_path)
    try:
        if not p.is_file():
            return None
        with _token_lock(p):
            return _read_local_token(p)
    except OSError:
        return None


def has_local_token(token_path: Optional[Path] = None) -> bool:
    return load_local_token(token_path) is not None


def token_revision(data: Optional[Mapping[str, Any]]) -> bytes:
    """内存只保存快照指纹，旧格式也能检测账号、权限或令牌变化。"""
    if not data:
        return b""
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).digest()


def login_identity(data: Optional[Mapping[str, Any]]) -> bytes:
    """同一次登录的正常刷新不改变目录绑定身份。"""
    if not data:
        return b""
    return token_revision(dict(generation=data.get("generation"),
                               credential=data.get("refresh_token") or data.get("access_token")))


def _write_local_token(p: Path, data: Mapping[str, Any]) -> None:
    write_atomic(p, json.dumps(dict(data), ensure_ascii=False, indent=2) + "\n", mode=0o600)


def save_local_token(data: Mapping[str, Any], *, token_path: Optional[Path] = None) -> Path:
    """每次登录独立换代，即使同一账号重新取得完全相同的凭据。"""
    p = local_token_path(token_path)
    try:
        with _token_lock(p):
            _write_local_token(p, dict(data, generation=secrets.token_hex(16)))
    except OSError:
        raise DriveOAuthError("保存本机 Drive 授权失败，请检查文件权限。", code="save_failed") from None
    return p


@contextlib.contextmanager
def commit_local_refresh(snapshot: Mapping[str, Any], updates: Optional[Mapping[str, Any]],
                         *, token_path: Optional[Path] = None) -> Iterator[Dict[str, Any]]:
    """锁内复核整个快照，写回后只允许调用方发布内存缓存。网络刷新须在进入前完成。"""
    p = local_token_path(token_path)
    try:
        with _token_lock(p):
            current = _read_local_token(p)
            if not current:
                raise DriveOAuthError("本机 Drive 授权已失效，请检查登录状态。")
            if current != snapshot:
                raise DriveOAuthError("本机 Drive 授权已变更，请重试。", code="binding_conflict")
            if updates:
                current.update(updates)
                _write_local_token(p, current)
            yield current
    except OSError:
        raise DriveOAuthError("更新本机 Drive 授权失败，请检查文件权限。") from None


def clear_local_token(*, token_path: Optional[Path] = None) -> bool:
    """仅凭据已不存在时幂等成功，删除或加锁失败均不得通知看板已退出。"""
    p = local_token_path(token_path)
    try:
        with _token_lock(p):
            try:
                p.unlink()
            except FileNotFoundError:
                return False
            return True
    except OSError:
        raise DriveOAuthError("删除本机 Drive 授权失败，请检查文件权限或占用后重试。", code="logout_failed") from None


def make_pkce_pair() -> Tuple[str, str]:
    """生成 RFC 7636 PKCE S256 (code_verifier, code_challenge)。"""
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_auth_url(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    auth_uri: str = DEFAULT_AUTH_URI,
    scope: str = DRIVE_SCOPE,
) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
        "access_type": "offline",
        "prompt": "consent",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    sep = "&" if "?" in auth_uri else "?"
    return auth_uri + sep + urllib.parse.urlencode(params)


def oauth_opener_for_env(penv: Mapping[str, str]) -> urllib.request.OpenerDirector:
    """按给定环境变量构建 OAuth/Drive HTTP opener；空代理 dict 严格隔离宿主机 os.environ。"""
    proxies: Dict[str, str] = {}
    if penv.get("HTTPS_PROXY") or penv.get("https_proxy"):
        proxies["https"] = penv.get("HTTPS_PROXY") or penv.get("https_proxy") or ""
    if penv.get("HTTP_PROXY") or penv.get("http_proxy"):
        proxies["http"] = penv.get("HTTP_PROXY") or penv.get("http_proxy") or ""
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies), CDS._No308RedirectHandler())


def _default_opener(env: Optional[Dict[str, str]] = None) -> urllib.request.OpenerDirector:
    return oauth_opener_for_env(CC.process_env(env))


def _is_invalid_grant(status: int, detail: str) -> bool:
    if status != 400:
        return False
    low = (detail or "").lower()
    if "invalid_grant" in low:
        return True
    try:
        parsed = json.loads(detail)
        return isinstance(parsed, dict) and str(parsed.get("error") or "").lower() == "invalid_grant"
    except ValueError:
        return False


def _post_token_endpoint(
    token_uri: str,
    form: Mapping[str, str],
    *,
    timeout: float = DEFAULT_OAUTH_TIMEOUT_S,
    opener: Optional[urllib.request.OpenerDirector] = None,
    sleep: Callable[[float], None] = time.sleep,
    deadline: Optional[float] = None,
) -> Dict[str, Any]:
    http_opener = opener or _default_opener()
    body = urllib.parse.urlencode(form).encode("utf-8")
    last_err = ""
    for attempt in range(3):
        if attempt:
            if deadline is not None and time.monotonic() + attempt >= deadline:
                raise DriveOAuthError("刷新授权等待超时", code="timeout")
            sleep(float(attempt))
        remaining = timeout if deadline is None else min(timeout, deadline - time.monotonic())
        if remaining <= 0:
            raise DriveOAuthError("刷新授权等待超时", code="timeout")
        req = urllib.request.Request(
            token_uri,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": CDS.USER_AGENT},
            method="POST",
        )
        try:
            with http_opener.open(req, timeout=remaining) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, dict):
                raise DriveOAuthError("OAuth 令牌端点响应格式不合法", code="login_required")
            return data
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            try:
                detail = (exc.read() or b"").decode("utf-8", errors="replace")[:400]
            except Exception:
                detail = ""
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            if _is_invalid_grant(code, detail):
                raise DriveOAuthError(INVALID_GRANT_GUIDE, code="token_expired") from None
            # 服务端和代理都可能回显表单或凭据，只返回状态码和已知诊断。
            last_err = f"HTTP {code}"
            if code in (400, 401, 403):
                raise DriveOAuthError(f"Google OAuth 令牌请求失败（{last_err}）", code="login_required") from None
        except DriveOAuthError:
            raise
        except Exception:
            last_err = "无法取得有效响应"
    raise DriveOAuthError(f"Google OAuth 网络请求失败：{last_err or '未知错误'}", code="network")


def exchange_code(
    *,
    client: Mapping[str, str],
    code: str,
    code_verifier: str,
    redirect_uri: str,
    opener: Optional[urllib.request.OpenerDirector] = None,
    clock: Callable[[], float] = util.now,
    sleep: Callable[[float], None] = time.sleep,
    timeout: float = DEFAULT_OAUTH_TIMEOUT_S,
) -> Dict[str, Any]:
    """用授权码 + PKCE code_verifier 换取 access_token 与 refresh_token。"""
    csec = str(client["client_secret"])
    data = _post_token_endpoint(
        str(client.get("token_uri") or DEFAULT_TOKEN_URI),
        {
            "client_id": str(client["client_id"]),
            "client_secret": csec,
            "code": code,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=timeout,
        opener=opener,
        sleep=sleep,
    )
    access_token = str(data.get("access_token") or "").strip()
    refresh_token = str(data.get("refresh_token") or "").strip()
    exp_in = data.get("expires_in")
    if not access_token or not isinstance(exp_in, (int, float)) or isinstance(exp_in, bool) or exp_in <= 0:
        raise DriveOAuthError("Google OAuth 响应缺少合法 access_token 或 expires_in", code="login_required")
    if not refresh_token:
        raise DriveOAuthError(
            "Google 未返回 refresh_token，请重试 `labmon colab drive-login` 并在授权页勾选全部 Google Drive 权限。",
            code="login_required",
        )
    scope = str(data.get("scope") or "").strip()
    granted = set(scope.split())
    if DRIVE_SCOPE not in granted:
        raise DriveOAuthError(
            "授权页未勾选完整的 Google Drive 读写权限，请重新运行 `labmon colab drive-login` 并勾选 Google Drive 权限。",
            code="scope_insufficient",
        )
    now = float(clock())
    return {
        "schema": 1,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": round(now + float(exp_in), 3),
        "scope": scope,
        "token_type": str(data.get("token_type") or "Bearer"),
        "client_id": str(client["client_id"]),
        "client_secret": csec,
        "token_uri": str(client.get("token_uri") or DEFAULT_TOKEN_URI),
        "app_name": str(client.get("app_name") or ""),
        "updated_at": round(now, 3),
    }


def refresh_access_token(
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    token_uri: str = DEFAULT_TOKEN_URI,
    opener: Optional[urllib.request.OpenerDirector] = None,
    clock: Callable[[], float] = util.now,
    sleep: Callable[[float], None] = time.sleep,
    timeout: float = DEFAULT_OAUTH_TIMEOUT_S,
    deadline: Optional[float] = None,
) -> Tuple[str, float, Optional[str]]:
    """直刷 Google OAuth2 token 端点获取短寿命 access_token（命中 invalid_grant 抛出 token_expired）。"""
    data = _post_token_endpoint(
        token_uri or DEFAULT_TOKEN_URI,
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=timeout, deadline=deadline,
        opener=opener,
        sleep=sleep,
    )
    tok = str(data.get("access_token") or "").strip()
    exp_in = data.get("expires_in")
    if not tok or not isinstance(exp_in, (int, float)) or isinstance(exp_in, bool) or exp_in <= 0:
        raise DriveOAuthError("OAuth 响应缺少合法 access_token 或 expires_in", code="login_required")
    scope = str(data.get("scope") or "").strip() or None
    return tok, float(clock()) + float(exp_in), scope


def _callback_html(title: str, body: str, *, ok: bool) -> bytes:
    color, dark = ("#15803d", "#4cc38a") if ok else ("#b91c1c", "#ff6b6b")
    page = (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title>"
        "<style>:root{color-scheme:light dark;background:#f4f5f7;color:#1f2937}"
        "body{font-family:system-ui,-apple-system,sans-serif;max-width:520px;margin:64px auto;padding:0 20px}"
        f"h1{{font-size:20px;color:{color}}}p{{line-height:1.6}}"
        "@media (prefers-color-scheme: dark){:root{background:#121519;color:#e6e8ec}"
        f"h1{{color:{dark}}}}}</style></head>"
        f"<body><h1>{html.escape(title)}</h1><p>{html.escape(body)}</p></body></html>"
    )
    return page.encode("utf-8")


def run_pkce_login(
    *,
    client: Mapping[str, str],
    client_source: str = "local",
    token_path: Optional[Path] = None,
    no_browser: bool = False,
    timeout_s: float = DEFAULT_LOGIN_TIMEOUT_S,
    open_browser: Optional[Callable[[str], Any]] = None,
    on_auth_url: Optional[Callable[[str, int], None]] = None,
    opener: Optional[urllib.request.OpenerDirector] = None,
    clock: Callable[[], float] = util.now,
    sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """启动 127.0.0.1 随机端口回环回调服务器完成纯 Python PKCE S256 授权并 0600 落盘。"""
    verifier, challenge = make_pkce_pair()
    expected_state = secrets.token_urlsafe(32)
    result_box: Dict[str, Any] = {}
    done = threading.Event()

    class _CallbackHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — 禁止打印含 code/state 的请求 URL
            return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            got_state = (qs.get("state") or [""])[0]
            got_err = (qs.get("error") or [""])[0]
            got_code = (qs.get("code") or [""])[0]
            if not got_state or not hmac.compare_digest(got_state, expected_state):
                body = _callback_html("授权校验失败", "安全校验参数（state）不匹配，请回到终端重新运行 labmon colab drive-login。", ok=False)
                self.send_response(400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if got_err:
                result_box["error"] = got_err
                body = _callback_html("已取消授权", f"Google 返回错误：{got_err}。可关闭本页并按需重试。", ok=False)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                done.set()
                return
            if not got_code:
                body = _callback_html("授权未完成", "未收到授权码（code），请回到终端重试。", ok=False)
                self.send_response(400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            result_box["code"] = got_code
            body = _callback_html("Google Drive 授权成功", "已收到授权，正在本机完成保存。现在可以安全关闭此页面并返回终端。", ok=True)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            done.set()

    httpd = http.server.HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    port = int(httpd.server_address[1])
    redirect_uri = f"http://127.0.0.1:{port}/callback"
    auth_url = build_auth_url(
        client_id=str(client["client_id"]),
        redirect_uri=redirect_uri,
        state=expected_state,
        code_challenge=challenge,
        auth_uri=str(client.get("auth_uri") or DEFAULT_AUTH_URI),
    )

    srv_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    srv_thread.start()
    try:
        if on_auth_url is not None:
            on_auth_url(auth_url, port)
        if not no_browser:
            opener_fn = open_browser or webbrowser.open
            try:
                opener_fn(auth_url)
            except Exception:
                pass
        if not done.wait(timeout=max(1.0, float(timeout_s))):
            raise DriveOAuthError(f"等待浏览器授权回调超时（>{int(timeout_s)}s），请重新运行 `labmon colab drive-login`。", code="login_required")
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv_thread.join(timeout=2.0)

    if result_box.get("error"):
        raise DriveOAuthError(f"Google 授权未完成（{result_box['error']}），请重试 `labmon colab drive-login`。", code="login_required")
    code = str(result_box.get("code") or "")
    token_data = exchange_code(
        client=client,
        code=code,
        code_verifier=verifier,
        redirect_uri=redirect_uri,
        opener=opener,
        clock=clock,
        sleep=sleep,
    )
    token_data["client_source"] = client_source
    saved_path = save_local_token(token_data, token_path=token_path)
    return {
        "ok": True,
        "token_path": str(saved_path),
        "client_source": client_source,
        "client_id_masked": mask_client_id(str(client["client_id"])),
        "app_name": str(client.get("app_name") or ""),
        "scope": token_data["scope"],
        "expires_at": token_data["expires_at"],
    }


def drive_auth_status(
    *,
    client_path: Optional[Path] = None,
    token_path: Optional[Path] = None,
    board_fetcher: Optional[Callable[[], Optional[Mapping[str, Any]]]] = None,
    clock: Callable[[], float] = util.now,
) -> Dict[str, Any]:
    """只读查看本机 Google Drive OAuth 客户端来源与登录态（零明文凭据）。"""
    client_source = "none"
    client_masked = ""
    app_name = ""
    try:
        cfg, src = resolve_oauth_client(client_path=client_path, board_fetcher=board_fetcher)
        client_source = src
        client_masked = mask_client_id(cfg["client_id"])
        app_name = cfg.get("app_name") or ""
    except DriveOAuthError:
        pass

    tok = load_local_token(token_path)
    now = float(clock())
    logged_in = bool(tok and str(tok.get("refresh_token") or "").strip())
    exp = tok.get("expires_at") if isinstance(tok, dict) else None
    rem_s = round(float(exp) - now, 1) if isinstance(exp, (int, float)) and not isinstance(exp, bool) else None
    scope = str(tok.get("scope") or "") if isinstance(tok, dict) else ""
    if not client_masked and isinstance(tok, dict) and tok.get("client_id"):
        client_masked = mask_client_id(str(tok["client_id"]))
    if not app_name and isinstance(tok, dict) and tok.get("app_name"):
        app_name = str(tok["app_name"])
    return {
        "logged_in": logged_in,
        "client_source": client_source,
        "client_id_masked": client_masked,
        "app_name": app_name,
        "has_full_drive_scope": DRIVE_SCOPE in set(scope.split()),
        "token_path": str(local_token_path(token_path)),
        "client_path": str(local_client_path(client_path)),
        "access_token_ttl_s": rem_s,
    }


def drive_login_cli(
    argv: Sequence[str],
    *,
    client_path: Optional[Path] = None,
    token_path: Optional[Path] = None,
    board_fetcher: Optional[Callable[[], Optional[Mapping[str, Any]]]] = None,
    notify_board_auth: Optional[Callable[[bool], Any]] = None,
    prompt_enter: Optional[Callable[[str], Any]] = None,
    lang: Optional[str] = None,
    open_browser: Optional[Callable[[str], Any]] = None,
    opener: Optional[urllib.request.OpenerDirector] = None,
    clock: Callable[[], float] = util.now,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """`labmon colab drive-login` 统一 CLI 入口（纯 Python PKCE 本地回调，零外部同步依赖）。"""
    resolved_lang = _cli_lang(lang)
    is_en = resolved_lang == "en"
    notifier = notify_board_auth or _default_board_auth_notifier

    def _safe_notify(authorized: bool) -> None:
        try:
            notifier(bool(authorized))
        except (OSError, RuntimeError):
            pass

    ap = argparse.ArgumentParser(
        prog="labmon colab drive-login",
        description="纯 Python Google Drive OAuth 登录（仅申请 Drive 权限，凭据以 0600 保存在本机，绝不上传看板）",
    )
    ap.add_argument("--client-file", default=None, help="导入从 Google Cloud 下载的桌面应用 OAuth 客户端 JSON 并保存至本机（0600）")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器，仅打印授权链接（适合远程终端/SSH 端口转发）")
    ap.add_argument("--logout", action="store_true", help="清除本机已保存的 Google Drive 登录凭据（保留本机 OAuth 客户端配置）")
    ap.add_argument("--status", action="store_true", help="仅查看本机 Google Drive OAuth 客户端来源与登录态（零明文）")
    ap.add_argument("--timeout", type=float, default=DEFAULT_LOGIN_TIMEOUT_S, help="等待浏览器回调超时秒数（默认 300）")
    ap.add_argument("--json", action="store_true", help="输出脱敏结构化 JSON")
    a = ap.parse_args(list(argv))

    if a.logout:
        try:
            removed = clear_local_token(token_path=token_path)
        except DriveOAuthError as exc:
            if a.json:
                print(json.dumps(dict(ok=False, logged_out=False, code=exc.code, error=str(exc)), ensure_ascii=False))
            else:
                print(f"[labmon] {exc}", file=sys.stderr)
            return 1
        _safe_notify(False)
        res = {"ok": True, "logged_out": True, "removed": removed, "token_path": str(local_token_path(token_path))}
        if a.json:
            print(json.dumps(res, ensure_ascii=False))
        elif is_en:
            print("[labmon] Cleared local Google Drive token." if removed else "[labmon] No local Google Drive token found.")
        else:
            print("[labmon] 已清除本机 Google Drive 授权凭据。" if removed else "[labmon] 本机当前无已保存的 Google Drive 授权凭据。")
        return 0

    if a.status:
        st = drive_auth_status(client_path=client_path, token_path=token_path, board_fetcher=board_fetcher, clock=clock)
        if a.json:
            print(json.dumps(st, ensure_ascii=False))
        else:
            src_txt = {"local": "本机配置", "board": "看板团队配置", "none": "未配置"}.get(st["client_source"], st["client_source"])
            login_txt = "已登录（Drive 完整读写）" if st["logged_in"] and st["has_full_drive_scope"] else ("已登录（权限待补齐）" if st["logged_in"] else "未登录")
            masked_part = f"（{st['client_id_masked']}）" if st["client_id_masked"] else ""
            print(f"[labmon] Google Drive OAuth：{login_txt} · 客户端来源：{src_txt}{masked_part}")
            if not st["logged_in"]:
                print("[labmon] 运行 `labmon colab drive-login` 完成本机授权。")
        return 0 if st["logged_in"] and st["has_full_drive_scope"] else 1

    if a.client_file:
        src_p = Path(a.client_file).expanduser()
        if not src_p.is_file():
            print(f"[labmon] 找不到指定的 OAuth 客户端 JSON 文件：{src_p}", file=sys.stderr)
            return 2
        try:
            raw_text = src_p.read_text(encoding="utf-8")
            saved_c, _ = save_local_client(raw_text, client_path=client_path)
        except (OSError, ValueError) as exc:
            print(f"[labmon] 导入 OAuth 客户端 JSON 失败：{exc}", file=sys.stderr)
            return 2
        if not a.json:
            print(f"[labmon] 已将桌面应用 OAuth 客户端配置保存至 {saved_c}（0600）。")

    try:
        client, source = resolve_oauth_client(client_path=client_path, board_fetcher=board_fetcher)
    except DriveOAuthError as exc:
        if a.json:
            print(json.dumps({"ok": False, "code": exc.code, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"[labmon] {exc}", file=sys.stderr)
        return 2

    hint_text = first_login_browser_hint(client.get("app_name", ""), lang=resolved_lang)
    should_prompt = (not a.no_browser) and (not a.json) and (prompt_enter is not None or (sys.stdin is not None and sys.stdin.isatty()))
    hint_printed = False
    if should_prompt:
        src_lbl = ("local config" if source == "local" else "dashboard team config") if is_en else ("本机配置" if source == "local" else "看板团队配置")
        if is_en:
            print(f"[labmon] Starting Google Drive OAuth with {src_lbl} ({mask_client_id(client['client_id'])}).", flush=True)
            prompt_msg = "[labmon] Press Enter to open the browser when ready... (Ctrl+C to cancel) "
        else:
            print(f"[labmon] 使用{src_lbl}的桌面 OAuth 客户端（{mask_client_id(client['client_id'])}）发起 Google Drive 授权。", flush=True)
            prompt_msg = "[labmon] 看清楚后按回车打开浏览器...（Ctrl+C 取消）"
        print(hint_text, flush=True)
        hint_printed = True
        try:
            (prompt_enter or input)(prompt_msg)
        except (KeyboardInterrupt, EOFError):
            print("[labmon] Cancelled." if is_en else "\n[labmon] 已取消授权。", file=sys.stderr, flush=True)
            return 130

    def _on_url(url: str, port: int) -> None:
        stream = sys.stderr if a.json else sys.stdout
        if not hint_printed:
            src_lbl = ("local config" if source == "local" else "dashboard team config") if is_en else ("本机配置" if source == "local" else "看板团队配置")
            if is_en:
                print(f"[labmon] Starting Google Drive OAuth with {src_lbl} ({mask_client_id(client['client_id'])}).", file=stream, flush=True)
            else:
                print(f"[labmon] 使用{src_lbl}的桌面 OAuth 客户端（{mask_client_id(client['client_id'])}）发起 Google Drive 授权。", file=stream, flush=True)
            print(hint_text, file=stream, flush=True)
        if a.no_browser:
            if is_en:
                print(f"[labmon] Open this URL in your browser (use `ssh -L {port}:127.0.0.1:{port}` over SSH):", file=stream, flush=True)
            else:
                print(f"[labmon] 请在浏览器打开以下链接完成授权（远程终端可先做 SSH 端口转发 `ssh -L {port}:127.0.0.1:{port}`）：", file=stream, flush=True)
            print(url, file=stream, flush=True)
        else:
            if is_en:
                print("[labmon] Opening browser; if it does not launch automatically, open this URL:", file=stream, flush=True)
            else:
                print("[labmon] 正在打开浏览器完成授权；若未自动弹出，请手动打开以下链接：", file=stream, flush=True)
            print(url, file=stream, flush=True)

    try:
        res = run_pkce_login(
            client=client,
            client_source=source,
            token_path=token_path,
            no_browser=bool(a.no_browser),
            timeout_s=a.timeout,
            open_browser=open_browser,
            on_auth_url=_on_url,
            opener=opener,
            clock=clock,
            sleep=sleep,
        )
    except DriveOAuthError as exc:
        if a.json:
            print(json.dumps({"ok": False, "code": exc.code, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"[labmon] {exc}", file=sys.stderr)
        return 1

    _safe_notify(True)
    if a.json:
        print(json.dumps(res, ensure_ascii=False))
    elif is_en:
        print(f"[labmon] Google Drive authorized. Token saved to {res['token_path']} (mode 0600, never uploaded to the dashboard).")
        print("[labmon] Next: pool owners run `labmon colab drive-setup --pool colab:<you>`; shared-pool members can run `labmon colab drive push/fetch/ls`.")
    else:
        print(f"[labmon] Google Drive 授权成功，凭据已保存至 {res['token_path']}（0600，绝不上传看板）。")
        print("[labmon] 下一步：池主运行 `labmon colab drive-setup --pool colab:<你的账号>`；共享池成员可直接运行 `labmon colab drive push/fetch/ls`。")
    return 0


def drive_status_cli(
    argv: Sequence[str],
    *,
    client_path: Optional[Path] = None,
    token_path: Optional[Path] = None,
    board_fetcher: Optional[Callable[[], Optional[Mapping[str, Any]]]] = None,
    clock: Callable[[], float] = util.now,
) -> int:
    """`labmon colab drive-status` 快捷入口（复用 drive_login_cli --status）。"""
    return drive_login_cli(
        ["--status", *list(argv)],
        client_path=client_path,
        token_path=token_path,
        board_fetcher=board_fetcher,
        clock=clock,
    )
