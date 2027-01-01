"""本机 Google Drive OAuth 短寿命令牌刷新、双层共享目录与 `labmon colab drive` CLI（#1172/#1239）。

职责边界：
- 本模块仅在本机（或共享池供给侧主机）运行，绝不打进 worker_zipapp，也绝不在看板服务端持久化个人 Google OAuth 凭据；
- `google-colab-cli` 仅负责 Colab 算力运行时，Google Drive 全部能力统一走纯 Python Drive-only OAuth（只申请
  https://www.googleapis.com/auth/drive，由 `drive_oauth.py` 维护两级桌面 OAuth Client ID 与本机 0600 凭据）；
- `refresh_token`、`client_secret` 永不离开本机：`DriveAuthProvider` 按真实过期时间在内存刷新短寿命 `access_token`
  （真 Singleflight 合并普通与强制刷新并共享失败、严格校验真实到期时间与最小剩余寿命、仅向 VM 内存下发短寿命 access_token）；
- 按需懒下发独立单文件 `labmon/colab_drive_sync.py` 至远端 `/tmp/labmon/drive_sync.py` 并按 SHA-256 校验缓存；
- 维护池双层目录规范（`<pool_root>/shared/{datasets,weights,envs}/` 与 `<pool_root>/users/<user>/projects/<proj>/`），
  支持任意多位互信成员（无人数硬上限）、支持成员侧 `--root-folder-id` 与快捷方式映射，提供按人 + 共用资产空间汇总及
  8 KiB 请求体预算裁剪（绝不连带阻断 CU 同步，对齐 #1169/#1173）。
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime
import hashlib
import inspect
import json
import os
import re
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, TypeVar

from . import colab_cli as CC
from . import colab_drive_sync as CDS
from . import colab_launch as CL
from . import colab_relay as CR
from . import drive_oauth as DO
from . import ephemeral as EP
from . import util
from .state import state_root, write_atomic, load_json
from . import colab_drive_client, colab_drive_fields
from .colab_drive_client import (
    DRIVE_SCAN_MAX_ENTRIES, DRIVE_SCAN_TIMEOUT_S, POOL_ASSETS, DriveScanCache, ScanReader,
    _drive_roots, _entry_is_dir, _entry_size_bytes, member_folders, quota_fields,
)
from .colab_drive_fields import (
    DRIVE_PROJECTS_MAX, DRIVE_PUBLIC_DIRS, DRIVE_SCAN_SCOPES, DRIVE_SHARED_DIRS, DRIVE_SHARED_SET,
    POOL_PROJECTS_PER_USER_MAX, POOL_USERS_MAX, copy_folder_id, merge_dirs, owner_summary, trim_drive_details,
    drive_dirs,
)
from .ephemeral_fields import HOST_ID_RE
from .worker.pure import GIB

# 保留本机 Drive 的公开入口，调用方迁到字段和扫描模块后可删。
apply_pool_membership = colab_drive_client.apply_pool_membership
normalize_dirs = colab_drive_fields.normalize_dirs
normalize_pool_drive_summary = colab_drive_fields.normalize_pool_drive_summary

OAUTH_TOKEN_URL = DO.DEFAULT_TOKEN_URI
REMOTE_SYNC_SCRIPT = "/tmp/labmon/drive_sync.py"
DEFAULT_MIN_TTL_S = 600.0
DEFAULT_SYNC_TIMEOUT_S = 300.0
SYNC_IDLE_TIMEOUT_S = 60.0
DEFAULT_OAUTH_TIMEOUT_S = DO.DEFAULT_OAUTH_TIMEOUT_S
DRIVE_API_TIMEOUT_S = 30
DRIVE_CLEANUP_TIMEOUT_S = 60                     # 纯 Python Drive v3 清空回收站超时（秒，#768/#1239）

_T = TypeVar("_T")
_FRAC_SEC_RE = re.compile(r"(\.\d{6})\d+")
_KNOWN_AUTH_CODES = frozenset({
    "login_required", "oauth_client_missing", "token_expired", "scope_unknown", "scope_insufficient",
    "binding_conflict", "policy", "network", "rate_limit", "unknown",
})


class DriveAuthError(DO.DriveOAuthError):
    """本机 Google Drive OAuth 凭据或刷新失败（带脱敏稳定错误码）。"""

    def __init__(self, message: str, *, code: Optional[str] = None) -> None:
        eff_code = code if code is not None else (message if message in _KNOWN_AUTH_CODES else "login_required")
        super().__init__(message, code=eff_code)


def _check_managed_auth(managed_check, auth):
    if managed_check is not None and not managed_check(auth):
        raise DriveAuthError("drive_auth_upgrade_required", code="scope_insufficient")


class _InflightRefresh:
    """单次在途刷新状态，供并发普通刷新与强制刷新共享结果与异常（真 Singleflight）。"""

    def __init__(self, *, forced: bool) -> None:
        self.forced = forced
        self.done = threading.Event()
        self.error: Optional[BaseException] = None


def parse_iso_expiry(raw: str) -> Optional[float]:
    """解析 OAuth2 的 RFC3339 / RFC3339Nano 过期时间戳为 UTC Unix 秒。"""
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = _FRAC_SEC_RE.sub(r"\1", text)
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


class _LocalDriveOpener:
    """本机每次请求读取短缓存代理，VM 继续使用自身网络。"""

    def __init__(self, provider: DriveAuthProvider) -> None:
        self.provider = provider

    def open(self, *args: Any, **kwargs: Any) -> Any:
        timeout = kwargs.get("timeout")
        deadline = time.monotonic() + timeout if timeout is not None else None
        opener = DO.oauth_opener_for_env(self.provider._proc_env(deadline))
        if deadline is not None:
            kwargs["timeout"] = deadline - time.monotonic()
            if kwargs["timeout"] <= 0:
                raise TimeoutError("等待代理超时")
        return opener.open(*args, **kwargs)


def drive_scope_level(scopes: Any) -> str:
    granted = set(scopes.split() if isinstance(scopes, str) else scopes or ())
    base = DO.DRIVE_SCOPE
    if base in granted:
        return "full"
    return "app_only" if base + ".file" in granted else "none"


def has_local_drive_auth(token_path: Optional[Path] = None) -> bool:
    """纯本地判断是否存在已登录的 Google Drive OAuth 凭据（零网络调用）。"""
    return DO.has_local_token(token_path)


class DriveAuthProvider:
    """本机纯 Python Google Drive 短寿命 access_token 提供者（零外部同步依赖、零 refresh_token 出本机）。

    特性：
    - 唯一凭据源为本机 `~/.config/labmon/drive_oauth.json`（由 `labmon colab drive-login` 签发，仅含 Drive scope）；
    - 按真实到期时间与 min_ttl_s 校验复用，绝不伪造有效期，绝不返回过期令牌；
    - 真 Singleflight：普通刷新与并发强制刷新均共享同一在途刷新结果与失败；
    - `export_vm_auth()` 严格校验当前登录的 Drive-only 最小权限与短寿命上限（≤3700s），
      仅输出白名单 `{access_token, root_folder_id, team_drive, expires_at}`，绝不含 `refresh_token` / `client_secret`；
    - 刷新命中 `invalid_grant` 时抛出 `DriveAuthError(..., code="token_expired")` 与一键重登/发布应用提示。
    """

    def __init__(
        self,
        *,
        token_path: Optional[Path] = None,
        client_path: Optional[Path] = None,
        board_fetcher: Optional[Callable[[], Optional[Mapping[str, Any]]]] = None,
        credential_source: Optional[Callable[[], Dict[str, Any]]] = None,
        env: Optional[Dict[str, str]] = None,
        root_folder_id: Optional[str] = None,
        team_drive: str = "",
        min_ttl_s: float = DEFAULT_MIN_TTL_S,
        oauth_timeout_s: float = DEFAULT_OAUTH_TIMEOUT_S,
        opener: Optional[urllib.request.OpenerDirector] = None,
        clock: Callable[[], float] = util.now,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.token_path = token_path
        self.client_path = client_path
        self.board_fetcher = board_fetcher
        self.credential_source = credential_source
        self.quota_project = ""
        self.granted_scopes: Any = None
        self._explicit_env = dict(env) if env is not None else None
        self._override_root_folder_id = (root_folder_id or "").strip()
        self._team_drive = (team_drive or "").strip()
        self.min_ttl_s = max(0.0, float(min_ttl_s))
        self.oauth_timeout_s = max(1.0, float(oauth_timeout_s))
        self._opener = opener
        self._clock = clock
        self._sleep = sleep

        self._lock = threading.Lock()
        self._cached: Optional[Dict[str, Any]] = None
        self._revision = b""
        self._rejected = b""
        self._inflight: Optional[_InflightRefresh] = None
        self._secrets: List[str] = []

    def _proc_env(self, deadline: Optional[float] = None) -> Dict[str, str]:
        return CC.process_env(self._explicit_env, deadline=deadline)

    def _note_secrets(self, *vals: str) -> None:
        with self._lock:
            for v in vals:
                s = (v or "").strip()
                if s and len(s) >= 6 and s not in self._secrets:
                    self._secrets.append(s)

    def redact(self, text: str) -> str:
        with self._lock:
            secs = tuple(self._secrets)
        return CDS.redact_secrets(text, secs)

    def _is_fresh(self, auth: Optional[Dict[str, Any]], now: float, min_ttl: float) -> bool:
        if not auth or not auth.get("access_token"):
            return False
        exp = auth.get("expires_at")
        return isinstance(exp, (int, float)) and (float(exp) - now) >= min_ttl

    def _refresh_from_credential_source(self, now: float, need_ttl: float) -> Tuple[Dict[str, Any], Any, None]:
        assert self.credential_source is not None
        try:
            data = self.credential_source()
        except DriveAuthError:
            raise
        except DO.DriveOAuthError as exc:
            raise DriveAuthError(self.redact(str(exc)), code=exc.code) from None
        except Exception:
            raise DriveAuthError("获取 Google Drive 凭据失败。", code="login_required") from None
        tok = str(data.get("access_token") or "").strip()
        exp = data.get("expires_at")
        if not tok or not isinstance(exp, (int, float)) or isinstance(exp, bool) or (float(exp) - now) < need_ttl:
            raise DriveAuthError("刷新后的 Google Drive access_token 剩余有效期不足，请重新运行 `labmon colab drive-login`。", code="login_required")
        return {
            "access_token": tok,
            "root_folder_id": self._override_root_folder_id or str(data.get("root_folder_id") or "").strip(),
            "team_drive": self._team_drive or str(data.get("team_drive") or "").strip(),
            "expires_at": round(float(exp), 3),
        }, data.get("scope", data.get("granted_scopes")), None

    def _request_update(self, tok_obj: Dict[str, Any], deadline: Optional[float]) -> Dict[str, Any]:
        refresh_token = str(tok_obj.get("refresh_token") or "").strip()
        client_id = str(tok_obj.get("client_id") or "").strip()
        client_secret = str(tok_obj.get("client_secret") or "").strip()
        token_uri = str(tok_obj.get("token_uri") or OAUTH_TOKEN_URL).strip() or OAUTH_TOKEN_URL
        if not refresh_token:
            raise DriveAuthError(
                "本机 Google Drive 凭据缺少 refresh_token，请重新运行 `labmon colab drive-login`。",
                code="login_required",
            )
        if not client_id or not client_secret:
            try:
                resolved, _src = DO.resolve_oauth_client(
                    client_path=self.client_path,
                    board_fetcher=self.board_fetcher,
                )
            except DO.DriveOAuthError as exc:
                raise DriveAuthError(str(exc), code=exc.code) from None
            client_id = resolved["client_id"]
            client_secret = resolved["client_secret"]
            token_uri = resolved.get("token_uri") or token_uri
            self._note_secrets(client_secret)
        opener = self._opener or DO.oauth_opener_for_env(self._proc_env(deadline))
        try:
            fresh_tok, fresh_exp, new_scope = DO.refresh_access_token(
                client_id=client_id,
                client_secret=client_secret,
                refresh_token=refresh_token,
                token_uri=token_uri,
                opener=opener,
                clock=self._clock,
                sleep=self._sleep,
                timeout=self.oauth_timeout_s, deadline=deadline,
            )
        except DO.DriveOAuthError as exc:
            if exc.code == "timeout":
                raise CDS.DriveSyncError("刷新授权超时", kind="timeout") from None
            raise DriveAuthError(self.redact(str(exc)), code=exc.code) from None
        updates = {
            "access_token": fresh_tok,
            "expires_at": round(float(fresh_exp), 3),
            "client_id": client_id,
            "client_secret": client_secret,
            "token_uri": token_uri,
            "updated_at": round(float(self._clock()), 3),
        }
        if new_scope:
            updates["scope"] = new_scope
        return updates

    def _do_refresh(self, tok_obj: Optional[Dict[str, Any]], *, force_refresh: bool, need_ttl: float,
                    deadline: Optional[float]) -> Tuple[Dict[str, Any], Any, Optional[Dict[str, Any]]]:
        """从快照计算短寿命凭据、权限和待写字段。网络请求全程不持锁。"""
        now = float(self._clock())
        if self.credential_source is not None:
            return self._refresh_from_credential_source(now, need_ttl)

        if not tok_obj:
            try:
                DO.resolve_oauth_client(client_path=self.client_path, board_fetcher=self.board_fetcher)
            except DO.DriveOAuthError as exc:
                raise DriveAuthError(str(exc), code=exc.code) from None
            raise DriveAuthError(
                "本机尚未完成 Google Drive 授权，请运行 `labmon colab drive-login` 完成登录。",
                code="login_required",
            )

        access_token = str(tok_obj.get("access_token") or "").strip()
        saved_scope = str(tok_obj.get("scope") or "").strip() or None
        exp_raw = tok_obj.get("expires_at")
        expiry_ts: Optional[float] = (
            float(exp_raw) if isinstance(exp_raw, (int, float)) and not isinstance(exp_raw, bool)
            else parse_iso_expiry(str(tok_obj.get("expiry") or ""))
        )
        self._note_secrets(access_token, str(tok_obj.get("refresh_token") or ""), str(tok_obj.get("client_secret") or ""))

        root_folder_id = self._override_root_folder_id or str(tok_obj.get("root_folder_id") or "").strip()
        team_drive = self._team_drive or str(tok_obj.get("team_drive") or "").strip()

        updates = None
        valid_disk = bool(access_token) and expiry_ts is not None and (expiry_ts - now) >= need_ttl and bool(saved_scope)
        if not force_refresh and valid_disk:
            assert expiry_ts is not None
            fresh_tok, fresh_exp = access_token, expiry_ts
            eff_scope = saved_scope
        else:
            updates = self._request_update(tok_obj, deadline)
            fresh_tok, fresh_exp = updates["access_token"], updates["expires_at"]
            eff_scope = updates.get("scope") or saved_scope

        now_after = float(self._clock())
        if not fresh_tok or (fresh_exp - now_after) < need_ttl:
            rem = round(fresh_exp - now_after, 1)
            raise DriveAuthError(
                f"刷新后的 Google Drive access_token 剩余有效期不足（剩 {rem}s < 要求 {need_ttl:g}s），拒绝使用",
                code="login_required",
            )
        return {
            "access_token": fresh_tok,
            "root_folder_id": root_folder_id,
            "team_drive": team_drive,
            "expires_at": round(float(fresh_exp), 3),
        }, eff_scope, updates

    def _drop_cache(self) -> None:
        self._cached = None
        self.granted_scopes = None
        self._revision = b""
        self._secrets.clear()

    def _snapshot(self) -> Optional[Dict[str, Any]]:
        """持实例锁调用。其他进程的退出、换号和刷新都会使本实例的旧缓存失效。"""
        if self.credential_source is not None:
            return None
        snapshot = DO.load_local_token(self.token_path)
        if self._cached and DO.token_revision(snapshot) != self._revision:
            self._drop_cache()
        return snapshot

    @property
    def scope_level(self) -> str:
        with self._lock:
            self._snapshot()
            if not self._cached or self._cached["expires_at"] <= self._clock():
                return "none"
            return drive_scope_level(self.granted_scopes)

    def _managed_scope(self) -> bool:
        return bool(self._cached and self._cached["expires_at"] > self._clock() and self.managed_scopes(self.granted_scopes))

    def managed_scope(self) -> bool:
        with self._lock:
            self._snapshot()
            return self._managed_scope()

    def managed_login(self, access_token: str) -> bytes:
        """核对令牌与权限属于当前登录，供体检客户端固定账号。"""
        with self._lock:
            snapshot = self._snapshot()
            if not self._cached or self._cached["access_token"] != access_token:
                raise DriveAuthError("本机 Drive 授权已变更，请重试。", code="binding_conflict" if snapshot else "login_required")
            if not self._managed_scope():
                raise DriveAuthError(
                    "当前 Google Drive 凭据不符合 Drive-only 最小权限要求，请运行 `labmon colab drive-login`。",
                    code="scope_insufficient",
                )
            return DO.login_identity(snapshot)

    def export_vm_auth(self, **kwargs: Any) -> Dict[str, Any]:
        """导出仅用于远端 VM 内存消费的短寿命 access_token（严格校验 Drive-only scope 与 ≤3700s 有效期）。"""
        auth = self.local_auth(**kwargs)
        self.managed_login(auth["access_token"])
        if auth["expires_at"] - float(self._clock()) > 3700:
            raise DriveAuthError("拒绝向 VM 下发超长寿命令牌", code="policy")
        return {
            "access_token": str(auth["access_token"]),
            "root_folder_id": str(auth.get("root_folder_id") or ""),
            "team_drive": str(auth.get("team_drive") or ""),
            "expires_at": float(auth["expires_at"]),
        }

    def _finish_refresh(self, flight: _InflightRefresh, snapshot: Optional[Dict[str, Any]],
                        need_ttl: float, deadline: Optional[float]) -> Dict[str, Any]:
        auth, scopes, updates = self._do_refresh(
            snapshot, force_refresh=flight.forced, need_ttl=need_ttl, deadline=deadline,
        )
        commit = (DO.commit_local_refresh(snapshot, updates, token_path=self.token_path)
                  if snapshot else contextlib.nullcontext(None))
        # 先取实例锁，再取文件锁。发布缓存与条件写回共用一个临界区。
        with self._lock:
            try:
                with commit as current:
                    self._revision = DO.token_revision(current)
                    self._cached = auth
                    self.granted_scopes = scopes
                    if auth["access_token"] not in self._secrets:
                        self._secrets.append(auth["access_token"])
            except DO.DriveOAuthError as exc:
                raise DriveAuthError(str(exc), code=exc.code) from None
            self._rejected = b""
            self._inflight = None
            flight.done.set()
        return dict(auth)

    def local_auth(
        self,
        *,
        force_refresh: bool = False,
        min_ttl_s: Optional[float] = None,
        stale_token: Optional[str] = None,
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        """获取本机短寿命凭据（真 Singleflight + 严格白名单零 refresh_token/client_secret）。"""
        need_ttl = self.min_ttl_s if min_ttl_s is None else max(0.0, float(min_ttl_s))
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                raise CDS.DriveSyncError("获取授权超时", kind="timeout")
            snapshot = None
            with self._lock:
                flight = self._inflight
                is_leader = flight is None
                if flight is None:
                    had_cache = self._cached is not None
                    snapshot = self._snapshot()
                    if had_cache and not snapshot and self.credential_source is None:
                        raise DriveAuthError("本机 Drive 授权已失效，请检查登录状态。")
                    if stale_token and snapshot and snapshot.get("access_token") != stale_token:
                        # 401 针对旧令牌，不能强制刷新另一进程刚写入的新授权。
                        force_refresh = False
                    if self._cached and self._is_fresh(self._cached, float(self._clock()), need_ttl):
                        if not force_refresh or (stale_token and self._cached["access_token"] != stale_token):
                            return dict(self._cached)
                    # 401 后若刷新失败，下一次不能从原文件重新捡回仍在有效期内的旧令牌。
                    revision = DO.token_revision(snapshot)
                    if force_refresh:
                        self._rejected = revision
                    flight = _InflightRefresh(forced=force_refresh or bool(revision and revision == self._rejected))
                    self._drop_cache()
                    self._inflight = flight

            if not is_leader:
                if not flight.done.wait(None if deadline is None else deadline - time.monotonic()):
                    raise CDS.DriveSyncError("等待授权超时", kind="timeout")
                if flight.error is not None:
                    raise flight.error
                # 唤醒时可能已经退出或换号，重新核对磁盘后才能复用结果。
                if flight.forced:
                    force_refresh = False
                continue

            try:
                return self._finish_refresh(flight, snapshot, need_ttl, deadline)
            except BaseException as exc:
                with self._lock:
                    self._drop_cache()
                    flight.error = exc
                    self._inflight = None
                    flight.done.set()
                raise

    def checked_auth(self) -> Dict[str, Any]:
        auth = self.local_auth()
        if not self.granted_scopes:
            auth = self.local_auth(force_refresh=True)
        return auth

    def make_token_provider(self) -> CDS.TokenProvider:
        with self._lock:
            last_tok = [self._cached["access_token"] if self._cached else ""]

        def _provide(force_refresh: bool) -> str:
            auth = self.local_auth(force_refresh=force_refresh, stale_token=last_tok[0] if force_refresh else None)
            tok = str(auth["access_token"])
            last_tok[0] = tok
            return tok

        return _provide

    @staticmethod
    def managed_scopes(scopes: Any) -> bool:
        scopes = scopes or ()
        scopes = scopes.split() if isinstance(scopes, str) else scopes
        base = "https://www.googleapis.com/auth/"
        return drive_scope_level(scopes) == "full" and set(scopes) <= {
            base + "drive", base + "drive.file", base + "drive.readonly", base + "userinfo.email",
            base + "userinfo.profile", "openid", "email", "profile",
        }

    def run_with_auth(self, fn: Callable[[Dict[str, Any]], _T], *, managed_check: Any = None,
                      deadline: Optional[float] = None) -> _T:
        """执行依赖短寿命令牌的操作；遇 401（kind='auth'）自动强制刷新一次并重试。"""
        def authorize(**kw: Any) -> Dict[str, Any]:
            auth = self.export_vm_auth(deadline=deadline, **kw)
            _check_managed_auth(managed_check, auth)
            return auth

        auth = authorize(force_refresh=False)
        try:
            return fn(auth)
        except CDS.DriveSyncError as exc:
            if exc.kind != "auth":
                raise
            fresh = authorize(force_refresh=True, stale_token=str(auth.get("access_token") or ""))
            return fn(fresh)


# ---------------------------------------------------------------------------
# 双层共享目录规范、按人 + 共用资产空间汇总与 8 KiB 请求预算控制（对齐 #1169/#1173）
# ---------------------------------------------------------------------------

def pool_shared_path(pool_root: str, category: str, *rest: str) -> str:
    """构造池共用资产层路径：`<pool_root>/shared/{datasets,weights,envs}/...`。"""
    root = CDS.sanitize_rel_path(pool_root)
    if not root:
        raise CDS.DriveSyncError("pool_root 不能为空", kind="fence")
    cat = (category or "").strip()
    if cat not in CDS.SYNC_ASSETS:
        raise CDS.DriveSyncError(
            f"共享资产目录仅支持 {'/'.join(CDS.SYNC_ASSETS)}，收到：{category!r}",
            kind="fence",
        )
    parts = [root, "shared", cat]
    for seg in rest:
        s = CDS.sanitize_rel_path(seg, allow_remote_prefix=False)
        if s:
            parts.append(s)
    return "/".join(parts)


def pool_user_project_path(pool_root: str, user: str, project: str, *rest: str) -> str:
    """构造池个人隔离层路径：`<pool_root>/users/<user>/projects/<proj>/...`（支持任意多位成员）。"""
    return pool_user_path(pool_root, user, "projects", CDS.validate_ident(project, "项目名"), *rest)


def pool_user_path(pool_root, user, *rest):
    root = CDS.sanitize_rel_path(pool_root)
    if not root:
        raise CDS.DriveSyncError("pool_root 不能为空", kind="fence")
    parts = [root, "users", CDS.validate_ident(user, "成员用户名")]
    for seg in rest:
        s = CDS.sanitize_rel_path(seg, allow_remote_prefix=False)
        if s:
            parts.append(s)
    return "/".join(parts)


def drive_identity(about):
    """Google 账号标识只在本机作散列比对。"""
    user = about.get("user")
    pid = user.get("permissionId") if isinstance(user, dict) else None
    return CDS.permission_identity(pid)


def count_shared_dir(group, category, tail, size, is_dir):
    """不展示的分类合为一行，禁止透传其子目录名。"""
    if category in DRIVE_PUBLIC_DIRS:
        count_drive_dir(group, category, tail, size, is_dir)
    elif not is_dir:
        count_drive_dir(group, "其他", (), size, False)


def count_drive_dir(group, name, tail, size, is_dir):
    """父目录计全部文件，子目录只按第一段计数。末段文件名绝不进入分组。"""
    row = group.setdefault(name, {"name": name, "bytes": 0, "files": 0, "subdirs": {}})
    if not is_dir:
        row["bytes"] += size
        row["files"] += 1
    if tail and (is_dir or len(tail) > 1):
        child = tail[0] if CDS._IDENT_RE.fullmatch(tail[0]) else "其他"
        part = row["subdirs"].setdefault(child, {"name": child, "bytes": 0, "files": 0})
        if not is_dir:
            part["bytes"] += size
            part["files"] += 1


def aggregate_pool_drive_usage(
    entries: Sequence[Dict[str, Any]],
    *,
    pool_root: str,
    members: Optional[Iterable[str]] = None,
    trashed_bytes: Optional[int] = None,
    scan_root: str = "",
    entries_relative_to_root: bool = False,
    owner: str = "",
) -> Optional[Dict[str, Any]]:
    """沿用现有 Drive 文件列表按双层目录汇总池空间占用（零新增慢递归，支持任意多位成员，对齐 #1169/#1173）。

    - 统一按 `scan_root`（如相对根 `""` 或 `"labmon"`）计算相对路径；若 `scan_root` 未覆盖 `pool_root`，
      返回 `None`（绝不生成虚假全零汇总）；
    - 识别 `<pool_root>/users/<user>` 空目录保留 0 字节记录，确保离池残留空目录可见；
    - 严格区分 `members=None`（未知成员集合，默认 `in_pool=True`）与 `members=[]`（显式空集合，全部 `in_pool=False`）；
    - 超出 `POOL_USERS_MAX` 的长尾用户并入 `other` 与 `by_user_truncated=True`，与服务端上限对齐。
    """
    norm_root = CDS.sanitize_rel_path(pool_root)
    norm_scan = CDS.sanitize_rel_path(scan_root) if scan_root else ""
    root_segs = norm_root.split("/") if norm_root else []
    scan_segs = norm_scan.split("/") if norm_scan else []

    if entries_relative_to_root:
        rel_root_segs: List[str] = []
    elif scan_segs:
        if len(root_segs) < len(scan_segs) or root_segs[:len(scan_segs)] != scan_segs:
            return None
        rel_root_segs = root_segs[len(scan_segs):]
    else:
        rel_root_segs = root_segs

    member_set: Optional[set] = None
    if members is not None:
        member_set = {CDS.validate_ident(m, "成员用户名") for m in members if str(m or "").strip()}

    shared_by_cat: Dict[str, int] = {k: 0 for k in POOL_ASSETS}
    shared_by_cat["other"] = 0
    incoming: Dict[str, int] = {}
    by_user_bytes: Dict[str, int] = {}
    by_user_projs: Dict[str, dict] = {}
    folder_rows = []
    public: dict = {}
    other_bytes = 0

    for item in entries:
        if not isinstance(item, dict):
            continue
        raw_path = item.get("Path") if isinstance(item.get("Path"), str) else (
            item.get("path") if isinstance(item.get("path"), str) else item.get("Name") or item.get("name") or ""
        )
        parts = str(raw_path).split("/")
        if any(not part or part in (".", "..") or "\\" in part for part in parts):
            continue
        if rel_root_segs:
            if len(parts) < len(rel_root_segs) or parts[:len(rel_root_segs)] != rel_root_segs:
                continue
            sub = parts[len(rel_root_segs):]
        else:
            sub = parts
        if not sub:
            continue

        is_dir = _entry_is_dir(item)
        sz = 0 if is_dir else _entry_size_bytes(item)
        depth = len(sub) - int(not is_dir)
        if sub[0] == "shared" and depth >= 2:
            cat = sub[1]
            count_shared_dir(public, cat, sub[2:], sz, is_dir)
            if cat not in POOL_ASSETS:
                cat = "other"
            shared_by_cat[cat] = shared_by_cat.get(cat, 0) + sz
        elif sub[0] == "users" and depth >= 2 and CDS._IDENT_RE.fullmatch(sub[1]):
            uname = sub[1]
            if is_dir and len(sub) == 2:
                folder_rows.append(dict(item, Path="/".join(sub)))
            by_user_bytes[uname] = by_user_bytes.get(uname, 0) + sz
            if depth >= 3 and sub[2] == "incoming":
                incoming[uname] = incoming.get(uname, 0) + sz
            if depth >= 4 and sub[2] == "projects" and (CDS._IDENT_RE.fullmatch(sub[3]) or sub[3] == "其他"):
                count_drive_dir(by_user_projs.setdefault(uname, {}), sub[3], sub[4:], sz, is_dir)
        else:
            other_bytes += sz

    sorted_users = sorted(by_user_bytes, key=lambda u: (u.lower() != owner.lower(), -by_user_bytes[u], u))
    kept_users = sorted_users[:POOL_USERS_MAX]
    overflow_users = sorted_users[POOL_USERS_MAX:]
    overflow_bytes = sum(by_user_bytes[u] for u in overflow_users)

    by_user: Dict[str, Dict[str, Any]] = {}
    folders = member_folders(folder_rows)
    for uname in kept_users:
        projs = by_user_projs.get(uname, {}) if folders.get(uname, True) else {}
        dirs = drive_dirs(projs.values(), rank=False)
        in_pool = True if member_set is None else (uname in member_set)
        by_user[uname] = {
            "bytes": int(by_user_bytes[uname]),
            "in_pool": in_pool,
            "projects": {r["name"]: r["bytes"] for r in dirs},
            "project_dirs": dirs,
        }
        if uname in incoming:
            by_user[uname]["incoming_bytes"] = incoming[uname]
        copy_folder_id({"folder_id": folders.get(uname)}, by_user[uname])
    shared_total = sum(shared_by_cat.values())
    users_total = sum(u["bytes"] for u in by_user.values())
    total_other = int(other_bytes + overflow_bytes)
    trash_val = int(trashed_bytes) if isinstance(trashed_bytes, int) and not isinstance(trashed_bytes, bool) and trashed_bytes >= 0 else None
    res: Dict[str, Any] = {
        "pool_root": norm_root,
        "shared": int(shared_total),
        "incoming_bytes": sum(incoming.values()),
        "shared_by_cat": shared_by_cat,
        "shared_dirs": drive_dirs(public.values(), public=True, rank=False),
        "users_bytes": users_total + overflow_bytes,
        "by_user": by_user,
        "trash": trash_val,
        "other": total_other,
        "total": int(shared_total + users_total + total_other),
    }
    if any(len(group) > POOL_PROJECTS_PER_USER_MAX for group in by_user_projs.values()):
        res["truncated"] = True
    if overflow_users:
        res["by_user_truncated"] = True
    return res


def local_pool_owner(pool):
    """CLI 不推断成员顺序，只认本机设置中绑定的池主目录。"""
    from .colab_drive_setup import config_path
    from .colab_pool.model import colab_pool_id
    for user, row in pool.get("by_user", {}).items():
        if not row.get("folder_id") or not CDS._IDENT_RE.fullmatch(user):
            continue
        pid = colab_pool_id(user)
        cfg = load_json(config_path(pid), {})
        if (isinstance(cfg, dict) and cfg.get("pool_id") == pid and cfg.get("owner_id") == row["folder_id"]
                and cfg.get("pool_root") == pool.get("pool_root")):
            return user
    return ""


def preview_drive(drive, owner):
    """预演与看板用相同的成员汇总和同名目录归并。"""
    scan = dict(drive.get("scan") or {})
    pool = scan.get("pool_summary") or {}
    if "pool_summary" in drive:
        drive = dict(drive, pool_summary=owner_summary(drive["pool_summary"] or {}))
    if not pool:
        return drive
    mine = pool.get("by_user", {}).get(owner, {})
    scan["project_dirs"] = merge_dirs(scan.get("project_dirs", []), mine.get("project_dirs", []))
    scan["shared_dirs"] = merge_dirs(scan.get("shared_dirs", []), pool.get("shared_dirs", []))
    scan["pool_summary"] = owner_summary(pool)
    return dict(drive, scan=scan)


def fit_colab_payload_budget(payload: Dict[str, Any], *, max_bytes: int = EP.COLAB_MAX_BYTES, owner="") -> Dict[str, Any]:
    """按 client.py 实际 UTF-8 JSON 编码字节数裁剪可选 Drive 明细，保留精确总量。"""
    budget = max(512, int(max_bytes) - 64)
    raw = json.dumps(payload, ensure_ascii=False)
    if len(raw.encode()) <= budget:
        return payload
    out = json.loads(raw)
    drive = out.get("drive") or {}
    scan = drive.get("scan")
    if isinstance(scan, dict):
        trim_drive_details(out, scan, scan.get("pool_summary") or {}, budget, owner=owner)
        if len(json.dumps(out, ensure_ascii=False).encode()) > budget:
            drive["scan"] = None
    return out


def _project_dir(sub, depth):
    return depth >= 2 and sub[0] == "projects" and (HOST_ID_RE.fullmatch(sub[1]) or sub[1] == "其他")


def _count_personal_entry(item, scope, projects, public, shared_b):
    """按白名单累计目录，返回未分类字节数。"""
    is_dir = _entry_is_dir(item)
    sz = 0 if is_dir else _entry_size_bytes(item)
    sub = str(item.get("Path") or "").split("/")
    if scope == "full":
        if sub[0] != "labmon":
            return sz
        sub = sub[1:]
    depth = len(sub) - int(not is_dir)
    if _project_dir(sub, depth):
        count_drive_dir(projects, sub[1], sub[2:], sz, is_dir)
    elif depth >= 1 and sub[0] in DRIVE_SHARED_SET:
        shared_b[sub[0]] += sz
        count_shared_dir(public, sub[0], sub[1:], sz, is_dir)
    elif scope == "full":
        return sz
    return 0


def _personal_totals(entries, scope, live_bytes):
    projects: dict = {}
    public: dict = {}
    shared_b: dict[str, int] = {k: 0 for k in DRIVE_SHARED_DIRS}
    other_b = 0
    for item in entries:
        if not isinstance(item, dict):
            continue
        other_b += _count_personal_entry(item, scope, projects, public, shared_b)
    projects_b = sum(row["bytes"] for row in projects.values())
    if scope == "labmon_only":
        categorized_b = projects_b + sum(shared_b.values())
        other_gb = round(max(0, live_bytes - categorized_b) / GIB, 3) if live_bytes is not None else None
    else:
        other_gb = round(other_b / GIB, 3)
    return projects, public, shared_b, projects_b, other_gb


def _personal_summary(entries, scope, at, trashed_bytes, live_bytes, *, rank):
    projects, public, shared_b, projects_b, other_gb = _personal_totals(entries, scope, live_bytes)
    proj_b = {name: row["bytes"] for name, row in projects.items()}
    sorted_projs = sorted(proj_b.items(), key=lambda kv: (-kv[1], kv[0]))
    kept_projs = sorted_projs[:DRIVE_PROJECTS_MAX]
    out: dict[str, Any] = {
        "at": round(util.now() if at is None else float(at), 3),
        "scope": scope,
        "projects": {k: round(b / GIB, 3) for k, b in kept_projs if k != "其他"},
        "projects_bytes": projects_b,
        "shared_bytes": sum(row["bytes"] for row in public.values()),
        "project_dirs": drive_dirs(projects.values(), rank=rank)[:DRIVE_PROJECTS_MAX],
        "shared_dirs": drive_dirs(public.values(), public=True, rank=rank),
        "shared": {k: round(shared_b[k] / GIB, 3) for k in DRIVE_SHARED_DIRS},
        "other_drive_gb": other_gb,
        "trashed_gb": round(trashed_bytes / GIB, 3) if trashed_bytes is not None else None,
    }
    if len(projects) > DRIVE_PROJECTS_MAX:
        out["truncated"] = True
    return out


def aggregate_drive_entries(
    entries: list[dict],
    *,
    scope: str = "full",
    at: float | None = None,
    trashed_bytes: int | None = None,
    live_bytes: int | None = None,
    pool_root: str | None = None,
    pool_members: Iterable[str] | None = None,
    separate_pool: bool = False,
) -> dict:
    """本机内存脱敏聚合 Drive 文件树条目（唯一实现，#712/#1239）：
    - 保留白名单空目录；Size < 0（Google Docs/Sheets 等原生文档）按 0 计；
    - 严格白名单：仅输出 labmon/projects/<proj>（按体积降序最多 64 项）、共享层 datasets/weights/envs/cache/tmp-transfer、
      other_drive_gb 与 trashed_gb；不保留文件名或其他目录名；
    - scope == 'labmon_only' 时，条目路径视为相对 labmon/，other_drive_gb 按 max(0, live - labmon_total) 推算（无 live 则 None）。"""
    if scope not in DRIVE_SCAN_SCOPES:
        raise ValueError(f"非法 scope：{scope!r}")
    out = _personal_summary(entries, scope, at, trashed_bytes, live_bytes, rank=not pool_root)
    if pool_root and not separate_pool:
        ps = aggregate_pool_drive_usage(
            entries,
            pool_root=pool_root,
            members=pool_members,
            trashed_bytes=trashed_bytes,
            scan_root="labmon" if scope == "labmon_only" else "",
        )
        if ps is not None:
            out["pool_summary"] = ps
    return out


def scan_drive_breakdown(
    client: Any,
    *,
    at: float | None = None,
    trashed_bytes: int | None = None,
    live_bytes: int | None = None,
    timeout: float = DRIVE_SCAN_TIMEOUT_S,
    max_entries: int = DRIVE_SCAN_MAX_ENTRIES,
    quiet: bool = False,
    pool_root: str | None = None,
    pool_members: Iterable[str] | None = None,
    drive_targets: dict | None = None,
    roots: dict | None = None,
    verified_root_id: str | None = None,
    owner: str = "",
) -> dict | None:
    """仅扫描白名单及有绑定的任务交付目录，共用超时和条目上限。"""
    path = CDS.sanitize_rel_path(pool_root) if pool_root else ""
    root = CDS.scan_pool_root(path, bound=bool(verified_root_id and roots and roots.get(path) == verified_root_id))
    deadline = time.monotonic() + timeout

    reader = ScanReader(client, deadline, max_entries)
    try:
        if roots is None:
            roots = _drive_roots(client, root, deadline)
        personal = reader.read("labmon", roots["labmon"])
        out = aggregate_drive_entries(personal, scope="labmon_only", at=at, trashed_bytes=trashed_bytes,
                                      live_bytes=live_bytes, pool_root=root, separate_pool=True)
        if root:
            entries = reader.read(root, roots[root], pool=True)
            reader.add_targets(entries, drive_targets)
            out["pool_summary"] = aggregate_pool_drive_usage(
                entries, pool_root=root, members=pool_members, trashed_bytes=trashed_bytes, entries_relative_to_root=True, owner=owner,
            )
        return out
    except (DriveAuthError, CDS.DriveSyncError, OSError, ValueError):
        if not quiet:
            print("[labmon] Google Drive 占用扫描失败，沿用上次缓存", file=sys.stderr)
        return None


def _quota_client(provider, opener, timeout, refresh=None):
    auth = provider.local_auth(force_refresh=False)
    return CDS.DriveV3Client(
        access_token=str(auth["access_token"]),
        root_folder_id=str(auth.get("root_folder_id") or ""),
        team_drive=str(auth.get("team_drive") or ""),
        token_provider=refresh if refresh is not None else provider.make_token_provider(),
        timeout=int(max(5.0, float(timeout))),
        sleep=provider._sleep,
        opener=opener or provider._opener or _LocalDriveOpener(provider),
    )


def _quota_session(auth_provider, opener, quiet, raise_errors):
    provider = auth_provider if auth_provider is not None else DriveAuthProvider(opener=opener)
    if auth_provider is None and not has_local_drive_auth():
        return None
    # 扫描途中若发生换证，本轮结果与回退缓存都要弃用，下轮重新核对账号。
    rotated = False
    provide = provider.make_token_provider()

    def refresh(force):
        nonlocal rotated
        rotated = True
        return provide(force)

    try:
        client = _quota_client(provider, opener, DRIVE_API_TIMEOUT_S, refresh)
        about = client.get_about_quota()
        rotated = False
        return provider, client, about, lambda: rotated
    except DriveAuthError as exc:
        if raise_errors:
            raise
        if not quiet:
            print(f"[labmon] 读取 Google Drive 额度失败：{provider.redact(str(exc))}", file=sys.stderr)
        return None
    except (CDS.DriveSyncError, OSError, ValueError):
        if raise_errors:
            raise
        if not quiet:
            print("[labmon] 未读到 Google Drive 额度，跳过", file=sys.stderr)
        return None


def _bound_root(pool_root, binding):
    path = CDS.sanitize_rel_path(pool_root) if pool_root else ""
    if binding and (not path or not binding.get("root_folder_id") or
                    CDS.sanitize_rel_path(binding.get("pool_root", path)) != path):
        return None
    return CDS.scan_pool_root(path, bound=bool(binding))


@dataclass
class _QuotaScan:
    """一次额度采样绑定一个账号、扫描范围和截止时刻。"""

    client: Any
    provider: Any
    rotated: Callable[[], bool]
    identity: str
    root: str
    binding: dict | None
    members: Iterable[str] | None
    targets: dict | None
    at: float
    deadline: float
    max_entries: int
    quiet: bool

    def _scan(self, scan_fn, roots, live_b, trashed_b):
        options: dict[str, Any] = {}
        if self.root:
            options["pool_root"] = self.root
            if self.binding:
                options["verified_root_id"] = self.binding["root_folder_id"]
        if self.members is not None:
            options["pool_members"] = self.members
        try:
            return scan_fn(
                self.client, at=self.at, trashed_bytes=trashed_b, live_bytes=live_b,
                timeout=self.deadline - time.monotonic(), max_entries=self.max_entries, quiet=self.quiet,
                roots=roots, drive_targets=self.targets, owner=(self.binding or {}).get("pool_id", "").partition(":")[2], **options,
            )
        except (DriveAuthError, CDS.DriveSyncError, OSError, ValueError) as exc:
            if not self.quiet:
                print(f"[labmon] Google Drive 占用扫描失败：{self.provider.redact(str(exc))}，沿用上次缓存", file=sys.stderr)
            return None

    def breakdown(self, out, live_b, force, cool_s, scan_fn):
        try:
            roots = _drive_roots(self.client, self.root, self.deadline)
        except (DriveAuthError, CDS.DriveSyncError, OSError, ValueError):
            return out
        if self.rotated():
            return out
        if self.binding and roots.get(self.root) != self.binding.get("root_folder_id"):
            return None
        cache = DriveScanCache(self.identity, self.client.root_id, roots, self.root, self.targets)
        trashed_b = out["trash_bytes"]
        result = None
        if cache.due(live_b, self.at, force, cool_s):
            result = self._scan(scan_fn, roots, live_b, trashed_b)
            if self.rotated():
                return out
            if result is not None:
                cache.save(result, live_b, self.at)
        out["scan"] = result if result is not None else cache.fallback(self.members, trashed_b)
        return out


def read_drive_quota(
    *,
    raise_errors: bool = False,
    quiet: bool = False,
    scan: bool = False,
    now: float | None = None,
    cool_s: float | None = None,
    auth_provider: Any = None,
    opener: Any = None,
    scan_timeout: float = DRIVE_SCAN_TIMEOUT_S,
    max_entries: int = DRIVE_SCAN_MAX_ENTRIES,
    pool_root: str | None = None,
    pool_members: Iterable[str] | None = None,
    drive_targets: dict | None = None,
    scan_fn=scan_drive_breakdown,
    binding: dict | None = None,
) -> dict | None:
    """本机纯 Python Drive v3 读取 Google Drive 账号额度与门控占用分布（唯一实现，#700/#712/#1239）：
    1. 复用本机 ~/.config/labmon/drive_oauth.json（未登录时静默跳过，不阻塞 CU 同步）；
    2. 用 about 的 permissionId 和真实目录 ID 隔离缓存，算 live = max(0, used - trashed)；
    3. 仅当无本地缓存、|live - last_live| >= 64 MiB 且满冷却（默认 45 分钟）或 scan=True（--scan-drive）时，
       触发一次纯 Python Drive v3 列表扫描并在本机内存脱敏聚合；失败只沿用同身份、同根的缓存。"""
    session = _quota_session(auth_provider, opener, quiet, raise_errors)
    if session is None:
        return None
    provider, client, about, rotated = session
    fields = quota_fields(about, quiet)
    if fields is None:
        return None
    out, live_b = fields
    t = util.now() if now is None else float(now)
    identity = drive_identity(about)
    deadline = time.monotonic() + scan_timeout
    out["scan"] = None  # 显式清除未经本次身份和目录校验的旧明细。
    if not identity or (binding and binding.get("identity") != identity):
        return out if not binding else None
    root = _bound_root(pool_root, binding)
    if root is None:
        return None
    request = _QuotaScan(
        client=client, provider=provider, rotated=rotated, identity=identity, root=root, binding=binding,
        members=pool_members, targets=drive_targets, at=t, deadline=deadline, max_entries=max_entries, quiet=quiet,
    )
    return request.breakdown(out, live_b, scan, cool_s, scan_fn)


def drive_cleanup_cli(
    sync: Callable[..., int], *,
    colab_bin: str | None = None,
    colab_auth: str | None = None,
    auth_provider: Any = None,
    opener: Any = None,
    timeout: float = DRIVE_CLEANUP_TIMEOUT_S,
) -> int:
    """本机 CLI `labmon colab drive-cleanup`（#768/#1239）：纯 Python Drive v3 清空个人 Google Drive 回收站，
    成功后自动调用 `sync_colab_usage()` 刷新看板额度。全程纯本机执行，绝不上传 Google 凭据。"""
    provider = auth_provider if auth_provider is not None else DriveAuthProvider(opener=opener)
    try:
        client = _quota_client(provider, opener, timeout)
        client.empty_trash()
    except (DriveAuthError, CDS.DriveSyncError, OSError, ValueError) as exc:
        print(f"[labmon] 清空 Google Drive 回收站失败：{provider.redact(str(exc))}", file=sys.stderr)
        return 3
    print("[labmon] 已清空 Google Drive 回收站，正在同步最新额度…")
    return sync(colab_bin=colab_bin, colab_auth=colab_auth)


def usage_payload(read_quota, parsed, *, dry_run, quiet_drive, scan_drive, pool_root, pool_members):
    """按本机绑定读取额度，预览脱敏和请求体裁剪共用同一份读数。"""
    payload = dict(parsed)
    dq_kw: dict[str, Any] = {"quiet": quiet_drive}
    if scan_drive:
        dq_kw["scan"] = True
    if pool_root:
        from .colab_drive_setup import scan_binding
        dq_kw["pool_root"] = pool_root
        if binding := scan_binding(pool_root):
            dq_kw["binding"] = binding
    if pool_members is not None:
        dq_kw["pool_members"] = pool_members
    drive = read_quota(**dq_kw)
    if drive:
        owner = local_pool_owner((drive.get("scan") or {}).get("pool_summary") or {})
        payload["drive"] = preview_drive(drive, owner) if dry_run else drive
        payload = fit_colab_payload_budget(payload, max_bytes=EP.COLAB_MAX_BYTES, owner=owner)
    return payload, drive


# ---------------------------------------------------------------------------
# 按需懒下发 colab_drive_sync.py（SHA-256 校验缓存）与远端安全执行
# ---------------------------------------------------------------------------

def sync_script_info() -> Tuple[bytes, str]:
    """读取独立单文件 labmon/colab_drive_sync.py 原文及 SHA-256 校验值。"""
    return CR.script_info(CDS.__file__)


def _run_sync_process(script_path, env, data, deadline, idle, heartbeat):
    """在 VM 内核中逐行接收进度。CLI 断开后也要回收停滞的子进程，释放同步锁。"""
    import json
    import select
    import subprocess
    import sys
    import time

    left = deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired("drive_sync", 0)
    data["deadline_s"] = max(0, left - 1)
    idle_until = time.monotonic() + idle
    result = None
    with subprocess.Popen([sys.executable, script_path], env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps(data).encode())
            proc.stdin.close()
            pending = b""
            while True:
                remaining = min(deadline, idle_until) - time.monotonic()
                if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
                    raise subprocess.TimeoutExpired("drive_sync", left)
                # read1 不等填满缓冲区，半行不刷新空闲计时。
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    break
                *lines, pending = (pending + chunk).split(b"\n")
                for line in lines:
                    if line == heartbeat.encode():
                        print(heartbeat, flush=True)
                        idle_until = time.monotonic() + idle
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        result = obj
            proc.wait(timeout=max(0, min(deadline, idle_until) - time.monotonic()))
        finally:
            if proc.poll() is None:
                proc.kill()
    if result is None:
        result = {"ok": False, "error": "drive_sync 无有效结果", "kind": "other"}
    result["rc"] = proc.returncode
    return result


def _build_remote_stub(
    *,
    env_path: Optional[str],
    payload: Dict[str, Any],
    script_path: str,
    expected_sha: str,
    script_zb64: Optional[str],
) -> str:
    """构造送进远端 kernel 的轻量执行片段：
    - 绝不包含 access_token 明文，仅从一次性 env_path 读入内存后立刻 unlink；
    - 核对 script_path 的 SHA-256：若缺失或不匹配且本次未携带源码，返回 need_script=True 由本机懒下发；
    - 通过子进程 stdin 传非敏感 payload，内存 env 传 LABMON_DRIVE_ACCESS_TOKEN。
    """
    return (
        "exec(%r)\n"
        "%s\n"
        "def _labmon_drive_exec(env_path, payload_json, script_path, expected_sha, script_zb64):\n"
        "    import json, os, subprocess, time\n"
        "    started = time.monotonic()\n"
        "    env = dict(os.environ)\n"
        "    if env_path:\n"
        "        try:\n"
        "            with open(env_path, 'r', encoding='utf-8') as fh:\n"
        "                env.update(json.load(fh))\n"
        "        finally:\n"
        "            try:\n"
        "                os.unlink(env_path)\n"
        "            except OSError:\n"
        "                pass\n"
        "    cached = install_verified_script(script_path, expected_sha, script_zb64)\n"
        "    if not env_path or not cached:\n"
        "        out = {'ok': cached, 'need_script': not cached}\n"
        "        print(%r); print(json.dumps(out, ensure_ascii=True)); print(%r)\n"
        "        return\n"
        "    data = json.loads(payload_json)\n"
        "    deadline = started + data['deadline_s']\n"
        "    idle = %r if data.get('automatic') else data['deadline_s']\n"
        "    try:\n"
        "        res = _run_sync_process(script_path, env, data, deadline, idle, %r)\n"
        "    except subprocess.TimeoutExpired:\n"
        "        res = {'ok': False, 'kind': 'timeout', 'error': 'timeout'}\n"
        "    print(%r); print(json.dumps(res, ensure_ascii=True)); print(%r)\n"
        "_labmon_drive_exec(%s, %s, %s, %s, %s)\n"
        "del _labmon_drive_exec, _run_sync_process\n"
    ) % (
        CR.remote_source(("install_verified_script",)),
        inspect.getsource(_run_sync_process),
        CR._BEGIN_MARK, CR._END_MARK,
        SYNC_IDLE_TIMEOUT_S, CDS.SYNC_HEARTBEAT,
        CR._BEGIN_MARK, CR._END_MARK,
        ascii(env_path),
        ascii(json.dumps({"deadline_s": DEFAULT_SYNC_TIMEOUT_S, **payload}, ensure_ascii=True)),
        ascii(script_path),
        ascii(expected_sha),
        ascii(script_zb64),
    )


def _check_payload_fence(action: str, payload: Dict[str, Any]) -> None:
    """本机侧第一道双层目录围栏校验（与 VM 侧 enforce_user_fence 形成双端围栏）。"""
    pool_root = str(payload.get("pool_root") or "")
    user = str(payload.get("user") or "")
    if payload.get("automatic"):
        for key in ("remote_spec", "ckpt_remote_spec", "dest_remote_spec"):
            if payload.get(key):
                CDS.enforce_user_fence(payload[key], pool_root=pool_root, user=user, write=True)
    if action in ("pull", "prepare"):
        if payload.get("ckpt_remote_spec") and not str(payload.get("ckpt_dest_dir") or "").strip():
            raise CDS.DriveSyncError("指定了 --ckpt-remote 时必须同时提供 --ckpt-dir", kind="io")
        if payload.get("remote_spec"):
            CDS.enforce_user_fence(str(payload["remote_spec"]), pool_root=pool_root, user=user, write=False)
        if payload.get("ckpt_remote_spec"):
            CDS.enforce_user_fence(str(payload["ckpt_remote_spec"]), pool_root=pool_root, user=user, write=False)
    elif action == "push_ckpt":
        CDS.enforce_user_fence(str(payload.get("ckpt_remote_spec") or ""), pool_root=pool_root, user=user, write=True)
    elif action == "push_out":
        CDS.enforce_user_fence(
            str(payload.get("dest_remote_spec") or ""),
            pool_root=pool_root,
            user=user,
            write=True,
            allow_shared_write=bool(payload.get("allow_shared_write", False)),
        )


def _retry_path(config, server, iid, aid):
    key = json.dumps([config or "", server, iid, aid]).encode()
    return state_root() / "colab_host" / "retry" / hashlib.sha256(key).hexdigest()


def _push_description(payload):
    """只允许原尝试目录和用户项目下的明确目标。不得保存凭据或任意上传参数。"""
    keys = ("dest_remote_spec", "base_dir", "out_dir", "ckpt_dir", "log_file", "run_id", "attempt_id", "pool_root", "user")
    data = {k: payload[k] for k in keys if isinstance(payload.get(k), str) and payload[k]}
    aid = data.get("attempt_id", "")
    if (payload.get("allow_shared_write") or payload.get("root_folder_id") or not data.get("run_id")
            or not re.fullmatch(r"[a-zA-Z0-9_-]+", aid) or not data.get("user") or not data.get("pool_root")):
        return None
    root = Path("/tmp/labmon/leases") / aid
    if data.get("ckpt_dir") != str(root / "ckpt") or data.get("out_dir") != str(root / "out"):
        return None
    for k in ("base_dir", "log_file"):
        if k in data and (".." in Path(data[k]).parts or root not in Path(data[k]).parents):
            return None
    if not data.get("base_dir") or not data.get("dest_remote_spec"):
        return None
    _check_payload_fence("push_out", data)
    return data


def pending_push(config, server, status, pool_root, members):
    path = _retry_path(config, server, status["instance_id"], status["attempt_id"])
    rec = load_json(path, None)
    if not rec or not isinstance(rec.get("upload"), dict):
        return None
    data = _push_description(rec["upload"])
    if not data or data["run_id"] != status["instance_id"] or data["attempt_id"] != status["attempt_id"]:
        return None
    if (data["pool_root"] != pool_root or data["user"] != status.get("submitted_by")
            or data["user"] not in members or not status.get("project")):
        return None
    prefix = pool_user_project_path(pool_root, data["user"], status["project"])
    dst = CDS.sanitize_rel_path(data["dest_remote_spec"])
    if dst == prefix or dst.startswith(prefix + "/"):
        return data
    return None


def sync_timeout(action, payload):
    return CDS.PUBLIC_PREPARE_S if action == "prepare" and payload.get("public") else DEFAULT_SYNC_TIMEOUT_S


def run_remote_drive_action(
    action: str,
    payload: Dict[str, Any],
    *,
    auth_provider: DriveAuthProvider,
    colab_bin: Optional[str] = None,
    colab_config: Optional[str] = None,
    colab_auth: Optional[str] = None,
    server: Optional[str] = None,
    runner: Optional[CR.Runner] = None,
    timeout: float = DEFAULT_SYNC_TIMEOUT_S,
    script_path: str = REMOTE_SYNC_SCRIPT,
    managed_check=None,
    on_step: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """经 #1168 安全通道在远端 Colab VM 执行 Drive 同步动作（按需懒下发 + SHA-256 缓存 + 401 刷新重试）。"""
    managed = bool(payload.get("automatic"))
    if managed != (managed_check is not None) or (managed and not server):
        raise DriveAuthError("缺少受管租约")
    if managed:
        timeout = min(timeout, sync_timeout(action, payload))
    deadline = time.monotonic() + timeout
    _check_payload_fence(action, payload)
    exe = EP.find_colab_bin(colab_bin)
    run = CR._default_runner if runner is None else runner
    script_bytes, sha = sync_script_info()
    script_zb64: Optional[str] = None

    def _invoke(auth: Dict[str, Any]) -> Dict[str, Any]:
        nonlocal script_zb64
        safe_payload = dict(payload)
        safe_payload["action"] = action
        safe_payload.pop("access_token", None)
        if not safe_payload.get("root_folder_id"):
            safe_payload["root_folder_id"] = str(auth.get("root_folder_id") or "")
        safe_payload["team_drive"] = str(auth.get("team_drive") or "")
        env = {CDS.TOKEN_ENV_KEY: str(auth["access_token"])}

        if managed and script_zb64 is None:
            # 缓存命中也只探测，不携带凭据、不启动同步。正式执行仍复核 SHA。
            if on_step:
                on_step("need_script")
            probe = CR.exec_source_with_env(
                run, exe, lambda _: _build_remote_stub(env_path=None, payload={}, script_path=script_path,
                                                        expected_sha=sha, script_zb64=None),
                entry="drive_check", colab_config=colab_config, colab_auth=colab_auth, server=server, timeout=15, deadline=deadline,
            )
            if probe.get("need_script"):
                script_zb64 = base64.b64encode(zlib.compress(script_bytes, 9)).decode("ascii")
            elif not probe.get("ok"):
                raise CR.ProbeError("同步脚本探测失败", "transient")

        def build_source(env_path):
            # 为 VM 回收子进程和 CLI 取回结果留出时间。跨机器只传剩余秒数。
            left = deadline - time.monotonic() - CR.ENV_CLEANUP_RESERVE_S
            return _build_remote_stub(env_path=env_path, payload=dict(safe_payload, deadline_s=max(0, left - 3)),
                                      script_path=script_path, expected_sha=sha, script_zb64=script_zb64)

        for attempt in range(2):
            # 探测和脚本补发期间都可能收到撤权心跳。
            _check_managed_auth(managed_check, auth)
            res = CR.exec_source_with_env(
                run,
                exe,
                build_source,
                env=env,
                entry="drive_sync",
                colab_config=colab_config,
                colab_auth=colab_auth,
                server=server,
                timeout=timeout, idle_timeout=SYNC_IDLE_TIMEOUT_S if managed else None,
                deadline=deadline, on_step=on_step,
            )
            if res.get("need_script") and attempt == 0 and script_zb64 is None:
                script_zb64 = base64.b64encode(zlib.compress(script_bytes, 9)).decode("ascii")
                continue
            if not res.get("ok"):
                err_msg = auth_provider.redact(str(res.get("error") or "远端 Drive 同步失败"))
                raise CDS.DriveSyncError(err_msg, kind=str(res.get("kind") or "other"),
                                         retryable=res.get("retryable") is True, status=res.get("status"))
            return res
        raise CDS.DriveSyncError("懒下发 drive_sync.py 后仍未完成执行", kind="other")

    if managed:
        return auth_provider.run_with_auth(_invoke, managed_check=managed_check, deadline=deadline)
    retry = _push_description(payload) if server and action == "push_out" else None
    if not retry:
        return auth_provider.run_with_auth(_invoke)
    path = _retry_path(colab_config, server, retry["run_id"], retry["attempt_id"])
    with CC.session_guard(colab_config, server, deadline=deadline):
        write_atomic(path, json.dumps({"upload": retry}), mode=0o600)
        result = auth_provider.run_with_auth(_invoke)
        # 传输完成时断点可能已推进，只有原尝试的最终回执才能撤销补传。
        if (result.get("ok") is True and result.get("final_ok") is True and result.get("stage") == "ok"
                and all(result.get(k) == retry[k] for k in ("run_id", "attempt_id"))):
            path.unlink(missing_ok=True)
        return result


def local_client(auth_provider, opener, payload):
    auth = auth_provider.local_auth(force_refresh=False)
    root_fid = str(payload.get("root_folder_id") or auth.get("root_folder_id") or "")
    return CDS.DriveV3Client(
        access_token=str(auth["access_token"]),
        quota_project=auth_provider.quota_project,
        strict_paths=bool(payload.get("personal_root") or payload.get("public_binding")),
        root_folder_id=root_fid,
        team_drive=str(auth.get("team_drive") or ""),
        token_provider=auth_provider.make_token_provider(),
        opener=opener or _LocalDriveOpener(auth_provider),
        max_workers=int(payload.get("max_workers") or CDS.DEFAULT_WORKERS),
    )


def run_local_drive_action(
    action: str,
    payload: Dict[str, Any],
    *,
    auth_provider: DriveAuthProvider,
    opener: Optional[urllib.request.OpenerDirector] = None,
) -> Dict[str, Any]:
    """在本机直接运行纯 Python Drive v3 同步（支持成员本机双向取放共享文件夹资产/产物）。"""
    _check_payload_fence(action, payload)
    client = local_client(auth_provider, opener, payload)
    root_fid = client.root_id
    if payload.get("personal_root") and action in ("push_input", "pull", "ls") and (action in ("push_input", "ls") or payload.get("fetch")):
        client.get_folder_capabilities(root_fid)
    if action == "ls" and payload.get("public_binding"):
        binding = CDS.bind_public(client, None, payload["public_binding"])
        if root_fid != binding["shared_id"] or client.get_folder_capabilities(root_fid).get("name") != "shared":
            raise CDS.DriveSyncError("公共目录绑定不符", kind="binding_conflict")
        entries = []
        for category in CDS.SYNC_ASSETS:
            if payload.get("category") and category != payload["category"]:
                continue
            for entry in client.list_dir_entries(folder_id=binding["shared_category_ids"][category]):
                resource = category + "/" + entry["name"]
                try:
                    CDS.public_assets([resource])
                except CDS.DriveSyncError:
                    continue
                entries.append(dict(entry, category=category, name=resource, **payload["usage"].get(resource, {})))
        return dict(ok=True, path="shared", entries=entries)
    if action == "ls":
        rel = str(payload.get("relative_dir") or "").strip()
        segs = rel.split("/") if rel else []
        entries = client.list_dir_entries(segs)
        return {"ok": True, "path": rel, "entries": entries}
    if action == "push_input":
        return CDS.action_push_input(client, payload)
    if action == "pull":
        return CDS.action_pull(client, payload)
    if action == "push_ckpt":
        return CDS.action_push_ckpt(client, payload)
    if action == "push_out":
        return CDS.action_push_out(client, payload)
    raise CDS.DriveSyncError(f"未知同步动作：{action!r}", kind="other")


# 供共享池供给侧 `labmon colab host`（#1170/#1171）调用的同步钩子契约
def sync_remote_pull(
    *,
    auth_provider: DriveAuthProvider,
    remote_spec: str,
    dest_dir: str = "/content/work",
    ckpt_remote_spec: str = "",
    ckpt_dest_dir: str = "",
    pool_root: str = "",
    user: str = "",
    root_folder_id: str = "",
    auto_extract: bool = False,
    colab_bin: Optional[str] = None,
    colab_config: Optional[str] = None,
    colab_auth: Optional[str] = None,
    server: Optional[str] = None,
    runner: Optional[CR.Runner] = None,
    timeout: float = DEFAULT_SYNC_TIMEOUT_S,
) -> Dict[str, Any]:
    return run_remote_drive_action(
        "pull",
        {
            "remote_spec": remote_spec,
            "dest_dir": dest_dir,
            "ckpt_remote_spec": ckpt_remote_spec,
            "ckpt_dest_dir": ckpt_dest_dir,
            "pool_root": pool_root,
            "user": user,
            "root_folder_id": root_folder_id,
            "auto_extract": auto_extract,
        },
        auth_provider=auth_provider,
        colab_bin=colab_bin,
        colab_config=colab_config,
        colab_auth=colab_auth,
        server=server,
        runner=runner,
        timeout=timeout,
    )


def sync_remote_push_ckpt(
    *,
    auth_provider: DriveAuthProvider,
    ckpt_src_dir: str,
    ckpt_remote_spec: str,
    pool_root: str = "",
    user: str = "",
    run_id: str = "",
    attempt_id: str = "",
    root_folder_id: str = "",
    colab_bin: Optional[str] = None,
    colab_config: Optional[str] = None,
    colab_auth: Optional[str] = None,
    server: Optional[str] = None,
    runner: Optional[CR.Runner] = None,
    timeout: float = DEFAULT_SYNC_TIMEOUT_S,
) -> Dict[str, Any]:
    return run_remote_drive_action(
        "push_ckpt",
        {
            "ckpt_src_dir": ckpt_src_dir,
            "ckpt_remote_spec": ckpt_remote_spec,
            "pool_root": pool_root,
            "user": user,
            "run_id": run_id,
            "attempt_id": attempt_id,
            "root_folder_id": root_folder_id,
        },
        auth_provider=auth_provider,
        colab_bin=colab_bin,
        colab_config=colab_config,
        colab_auth=colab_auth,
        server=server,
        runner=runner,
        timeout=timeout,
    )


def sync_remote_push_out(
    *,
    auth_provider: DriveAuthProvider,
    dest_remote_spec: str,
    base_dir: str = "/content/work",
    out_dir: Optional[str] = None,
    log_file: Optional[str] = None,
    ckpt_dir: Optional[str] = None,
    run_id: str = "",
    attempt_id: str = "",
    pool_root: str = "",
    user: str = "",
    root_folder_id: str = "",
    colab_bin: Optional[str] = None,
    colab_config: Optional[str] = None,
    colab_auth: Optional[str] = None,
    server: Optional[str] = None,
    runner: Optional[CR.Runner] = None,
    timeout: float = DEFAULT_SYNC_TIMEOUT_S,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "dest_remote_spec": dest_remote_spec,
        "base_dir": base_dir,
        "pool_root": pool_root,
        "user": user,
        "run_id": run_id,
        "attempt_id": attempt_id,
        "root_folder_id": root_folder_id,
    }
    if out_dir:
        payload["out_dir"] = out_dir
    if log_file:
        payload["log_file"] = log_file
    if ckpt_dir:
        payload["ckpt_dir"] = ckpt_dir
    return run_remote_drive_action(
        "push_out",
        payload,
        auth_provider=auth_provider,
        colab_bin=colab_bin,
        colab_config=colab_config,
        colab_auth=colab_auth,
        server=server,
        runner=runner,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# 客户端 CLI：`labmon colab drive {pull, push-ckpt, push-out}`
# ---------------------------------------------------------------------------

def _add_common_drive_args(ap: argparse.ArgumentParser) -> None:
    CL.add_colab_args(ap)
    ap.add_argument("--root-folder-id", default="", help="可选：覆盖 Drive 根目录文件夹 ID（用于访问原生共享文件夹）")
    ap.add_argument("--pool-root", default="", help="可选：共享池 Drive 根目录（与 --user 成对启用双端路径围栏）")
    ap.add_argument("--user", default="", help="可选：成员用户名（与 --pool-root 成对启用双端路径围栏）")
    ap.add_argument("--run-id", default="", help="可选：当前实例运行标识（与临时 Agent instance_id 对齐，用于释卡握手确认）")
    ap.add_argument("--local", action="store_true", help="在本机直接同步（不经 Colab VM，供成员本机双向取放）")
    ap.add_argument("--workers", type=int, default=CDS.DEFAULT_WORKERS, help="并发传输线程数（默认 4）")
    ap.add_argument("--timeout", type=float, default=DEFAULT_SYNC_TIMEOUT_S, help="单次远端同步超时秒数（默认 300）")


PUBLIC_COMMANDS = {"publish": "发布成员投放", "reject": "拒绝成员投放", "withdraw": "撤回本人投放",
                   "submissions": "列出公共资源提交", "policy": "设置公共资源协作策略"}


def build_drive_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="labmon colab drive",
        description="纯 Python Google Drive v3 同步与 4-Pass Seqlock 断点协议（短寿命 access_token 仅驻留内存，零 refresh_token 出本机）",
    )
    sub = ap.add_subparsers(dest="action", required=True)

    for action, help_text in PUBLIC_COMMANDS.items():
        command = sub.add_parser(action, help=help_text)
        command.add_argument("pool_id")
        command.add_argument("--json", action="store_true")
        if action == "policy":
            from .colab_pool.contributions import POLICIES
            command.add_argument("policy", choices=POLICIES)
            command.add_argument("--admin", action="store_true", help="使用当前池主的管理员令牌")
        elif action != "submissions":
            command.add_argument("resource")
            if action != "withdraw":
                command.add_argument("--from", dest="user", required=True)

    for action in ("push", "fetch"):
        personal = sub.add_parser(action, help="直传轻量源码或投放公共资源" if action == "push" else "取回本次产物和完整日志")
        personal.add_argument("pool_id")
        if action == "push":
            mode = personal.add_mutually_exclusive_group(required=True)
            mode.add_argument("--project")
            mode.add_argument("--public", metavar="分类/名称", help="上传单文件或目录，追加公共资源版本")
        else:
            personal.add_argument("--project", required=True)
        personal.add_argument("--json", action="store_true")
        if action == "push":
            personal.add_argument("source", type=Path)
            personal.add_argument("--drive")
        else:
            personal.add_argument("--job", type=int, required=True)
            personal.add_argument("--attempt-id")
            personal.add_argument("--dst", type=Path, required=True)

    p_ls = sub.add_parser("ls", help="列出本人共享 Drive 目录内容（纯 Python Drive v3）")
    p_ls.add_argument("pool_id")
    p_ls.add_argument("--project", default=None, help="可选：按项目定位到 projects/<项目> 子目录")
    p_ls.add_argument("--path", default=None, help="可选：相对本人共享根目录的子路径")
    p_ls.add_argument("--public", action="store_true", help="列出本池只读公共资源")
    p_ls.add_argument("--category", choices=CDS.SYNC_ASSETS, help="只列出指定的公共分类")
    p_ls.add_argument("--json", action="store_true")

    p_pull = sub.add_parser("pull", help="从 Drive 拉取工作目录/资产并按 manifest 恢复最新完整断点")
    _add_common_drive_args(p_pull)
    p_pull.add_argument("--pool", help="本机拉取时自动定位本人共享目录")
    p_pull.add_argument("--src", default="", help="Drive 源路径（如 pool/users/alice/projects/p1 或 pool/shared/datasets/ds.tar）")
    p_pull.add_argument("--dst", default="/content/work", help="目标工作目录（默认 /content/work）")
    p_pull.add_argument("--ckpt-remote", default="", help="可选：Drive 断点目录路径（须同时指定 --ckpt-dir）")
    p_pull.add_argument("--ckpt-dir", default="", help="可选：本地/VM 断点目录路径")
    p_pull.add_argument("--extract", action="store_true", help="拉取单包（.tar/.tar.gz/.zip）后安全自动解压（严格防路径穿越）")

    p_ckpt = sub.add_parser("push-ckpt", help="按 4-Pass Seqlock + Manifest 一致性协议推送断点至 Drive")
    _add_common_drive_args(p_ckpt)
    p_ckpt.add_argument("--ckpt-dir", required=True, help="本地/VM 断点源目录（含 ckpt_meta.json / .sync_token）")
    p_ckpt.add_argument("--ckpt-remote", required=True, help="Drive 目标断点目录路径")
    p_ckpt.add_argument("--attempt-id", default="", help="可选：当前池租约 attempt_id（开启 require_drive_sync 时写入 .sync_state.json 用于收敛校验）")

    p_out = sub.add_parser("push-out", help="上传最终产物与日志并原子提交最终清单（清单失败或空产物不误报成功）")
    _add_common_drive_args(p_out)
    p_out.add_argument("--dst-remote", required=True, help="Drive 目标产物目录路径")
    p_out.add_argument("--base-dir", default="/content/work", help="作业根目录（默认 /content/work）")
    p_out.add_argument("--out-dir", default=None, help="可选：输出产物目录（默认 <base-dir>/output）")
    p_out.add_argument("--log", dest="log_file", default=None, help="可选：作业日志路径（默认 <base-dir>/job.log）")
    p_out.add_argument("--ckpt-dir", default=None, help="可选：断点目录（用于写入 .sync_state.json 随 Agent 上报与释卡握手）")
    p_out.add_argument("--attempt-id", default="", help="可选：当前池租约 attempt_id（开启 require_drive_sync 时写入 .sync_state.json 用于收敛校验）")
    return ap


_UPGRADE = "本机 Google Drive 授权范围不足，请运行 `labmon colab drive-login` 完成完整 Drive 读写授权；也可通过本人共享目录网页直链应急查看。"


def resolve_pool_drive(pid, provider, *, push=False, public=False):
    from . import client
    try:
        rows = client.call("GET", "/api/colab/pools", timeout=30)["pools"]
    except (client.Failed, client.Unreachable):
        raise DriveAuthError("无法获取本人目录，请检查看板登录") from None
    pool = next((p for p in rows if p["pool_id"] == pid), {})
    drive = pool.get("my_drive") or {}
    if public:
        drive = pool.get("public_drive") or {}
        if not pool.get("drive_public_ready") or not drive:
            raise DriveAuthError("公共目录尚未就绪，请核对成员资格与只读授权")
        binding = CDS.public_binding(drive)
        drive = dict(folder_id=binding["shared_id"], public_binding=binding, usage=drive.get("usage", {}))
    elif drive.get("state") != "shared" or not CDS.valid_drive_id(drive.get("folder_id")):
        raise DriveAuthError("个人目录尚未共享，请运行 labmon colab pools")
    provider.checked_auth()
    if provider.scope_level != "full" or (push and pool.get("drive_scope_level") == "app_only"):
        raise DriveAuthError(_UPGRADE, code="scope_insufficient")
    return drive


def _package_input(source, tmp):
    source, tmp = CDS.win_long_path(source), CDS.win_long_path(tmp)
    limit = 100 << 20
    if source.is_symlink():
        raise DriveAuthError("源码不能是链接")
    if source.is_file() and source.name.lower().endswith((".tar", ".tar.gz", ".tgz", ".zip")):
        if source.stat().st_size > limit:
            raise DriveAuthError("源码包超过 100 MiB，大资产请在 VM 内下载")
        CDS.safe_extract_archive(source, tmp / "src")
        source = tmp / "src"
    if not source.is_dir():
        raise DriveAuthError("请指定源码目录或单个 tar、tgz、tar.gz、zip 包")
    skip = {"jobs.txt", "jobs.env", ".state", ".logs", ".git", ".venv", "venv", "__pycache__", ".env", ".cache", ".ssh", ".aws", ".config",
            ".pytest_cache", ".mypy_cache", "node_modules", "output", "outputs", "results", "data", "datasets",
            "weights", "credentials.json", "token.json", ".netrc", "id_rsa", "id_ed25519", *CDS.MANAGED_TOP_DIRS}
    package = tmp / "source.tar.gz"
    count = total = 0
    with tarfile.open(package, "w:gz", dereference=True) as archive:
        for base, dirs, files in os.walk(source):
            root = Path(base)
            dirs[:] = sorted(d for d in dirs if d not in skip and root / d != tmp and not (root / d).is_symlink())
            for name in sorted(files):
                fp = root / name
                if (name in skip or name.startswith(".env.") or fp.is_symlink() or not fp.is_file()
                        or name.lower().endswith((".key", ".pem", ".p12", ".pt", ".pth", ".safetensors", ".whl", ".pyc"))):
                    continue
                total += fp.stat().st_size
                count += 1
                if total > limit or count > 50000:
                    raise DriveAuthError("轻量源码限 100 MiB 和 5 万个文件，大资产请在 VM 内下载或构建")
                archive.add(fp, arcname=fp.relative_to(source).as_posix(), recursive=False)
    if not count or package.stat().st_size > limit:
        raise DriveAuthError("没有可上传源码或压缩包超过 100 MiB")
    print(f"将直传 {count} 个文件，共 {total} 字节", file=sys.stderr)
    return package


def _personal_command(a, provider, opener):
    from . import client
    try:
        public = a.action == "ls" and a.public
        drive = resolve_pool_drive(a.pool_id, provider, push=a.action == "push", public=public)
        payload = dict(personal_root=not public, root_folder_id=drive["folder_id"])
        if public:
            payload.update(public_binding=drive["public_binding"], category=a.category, usage=drive["usage"])
        if a.action == "ls":
            rel = ""
            if a.path:
                rel = CDS.strict_relative(a.path)
            elif a.project:
                rel = "projects/" + CDS.validate_ident(a.project, "项目名")
            payload["relative_dir"] = rel
            out = run_local_drive_action("ls", payload, auth_provider=provider, opener=opener)
            if a.json:
                print(json.dumps(out, ensure_ascii=False))
            else:
                entries = out.get("entries") or []
                if not entries:
                    print("（空目录）")
                else:
                    for item in entries:
                        mark = "/" if item.get("is_dir") else ""
                        sz = "-" if item.get("is_dir") else f"{item.get('size', 0)} B"
                        print(f"{item['name']}{mark}\t{sz}")
            return 0
        project = CDS.validate_ident(a.project, "项目名")
        with tempfile.TemporaryDirectory(dir=CDS.win_long_path(Path(tempfile.gettempdir()))) as tmp:
            if a.action == "push":
                rel = CDS.managed_input_dir(a.drive if a.drive is not None else "projects/" + project)
                payload.update(relative_dir=rel, package=str(_package_input(a.source, Path(tmp))))
                action = "push_input"
            else:
                query = dict(project=project, job_id=str(a.job))
                if a.attempt_id:
                    query["attempt_id"] = a.attempt_id
                url = "/api/colab/pools/" + urllib.parse.quote(a.pool_id, safe=":") + "/result?"
                row = client.call("GET", url + urllib.parse.urlencode(query), timeout=30)
                result = row["drive_result"]
                if result["state"] != "confirmed":
                    raise DriveAuthError("本次产物尚未确认交付，状态为 " + result["state"])
                payload.update(fetch=True, remote_spec=CDS.strict_relative(result["relative_dir"]),
                               job_id=a.job, attempt_id=a.attempt_id or row["attempt_id"], dest_dir=str(a.dst),
                               generation=result["generation"], folder_id=result["folder_id"], run_id=result["run_id"])
                action = "pull"
            out = run_local_drive_action(action, payload, auth_provider=provider, opener=opener)
            if a.action == "push":
                hint = "drive=" + payload["relative_dir"]
                notice = "同卡同项目可能复用已有输入，需更新时请等旧工作区释放"
                print(json.dumps(dict(out, queue_hint=hint, notice=notice), ensure_ascii=False) if a.json else
                      f"已直传本人项目源码。清单参数 {hint}。{notice}")
            else:
                print(json.dumps(out, ensure_ascii=False) if a.json else "已取回本次产物与完整日志")
            return 0
    except (OSError, DriveAuthError, CDS.DriveSyncError, client.Failed, client.Unreachable) as exc:
        print(provider.redact(str(exc)), file=sys.stderr)
        return 1


def _personal_pull(pid, payload, provider):
    drive = resolve_pool_drive(pid, provider)
    for key in ("remote_spec", "ckpt_remote_spec"):
        raw = payload[key]
        if not raw:
            continue
        rel = CDS.sanitize_rel_path(raw, allow_remote_prefix=False)
        if not rel or raw.startswith(("/", "\\")) or CDS.strip_remote_name(raw) != raw:
            raise CDS.DriveSyncError("请使用个人目录下的相对路径", kind="fence")
        path = pool_user_path("pool", "self", rel)
        payload[key] = "/".join(CDS.enforce_user_fence(path, pool_root="pool", user="self", write=False)[3:])
    payload.update(personal_root=True, root_folder_id=drive["folder_id"])


def drive_cli(
    argv: Sequence[str],
    *,
    auth_provider: Optional[DriveAuthProvider] = None,
    runner: Optional[CR.Runner] = None,
    opener: Optional[urllib.request.OpenerDirector] = None,
) -> int:
    """成员直传、目录查看与显式同步命令的统一入口。"""
    ap = build_drive_parser()
    a = ap.parse_args(list(argv))
    if a.action == "ls" and (a.public and (a.path is not None or a.project is not None) or a.category and not a.public):
        ap.error("--public 仅可搭配 --category 与 --json，--category 须与 --public 同用")
    if a.action == "push" and a.public is not None and a.drive is not None:
        ap.error("--drive 仅用于 --project")
    if a.action in PUBLIC_COMMANDS or a.action == "push" and a.public is not None:
        from . import colab_public
        return colab_public.command(a, auth_provider or DriveAuthProvider(), opener)
    if a.action in ("push", "fetch", "ls"):
        return _personal_command(a, auth_provider or DriveAuthProvider(), opener)
    provider = auth_provider or DriveAuthProvider(root_folder_id=a.root_folder_id or None)

    if a.action == "pull":
        if not a.src and not a.ckpt_remote:
            ap.error("pull 至少须提供 --src 或 --ckpt-remote 之一")
        if a.ckpt_remote and not a.ckpt_dir:
            ap.error("指定 --ckpt-remote 时必须同时提供 --ckpt-dir")
        act = "pull"
        payload: Dict[str, Any] = {
            "remote_spec": a.src,
            "dest_dir": a.dst,
            "ckpt_remote_spec": a.ckpt_remote,
            "ckpt_dest_dir": a.ckpt_dir,
            "auto_extract": bool(a.extract),
            "pool_root": a.pool_root,
            "user": a.user,
            "root_folder_id": a.root_folder_id,
            "max_workers": a.workers,
        }
    elif a.action == "push-ckpt":
        act = "push_ckpt"
        payload = {
            "ckpt_src_dir": a.ckpt_dir,
            "ckpt_remote_spec": a.ckpt_remote,
            "pool_root": a.pool_root,
            "user": a.user,
            "run_id": a.run_id,
            "attempt_id": a.attempt_id,
            "root_folder_id": a.root_folder_id,
            "max_workers": a.workers,
        }
    else:
        act = "push_out"
        payload = {
            "dest_remote_spec": a.dst_remote,
            "base_dir": a.base_dir,
            "out_dir": a.out_dir,
            "log_file": a.log_file,
            "ckpt_dir": a.ckpt_dir,
            "run_id": a.run_id,
            "attempt_id": a.attempt_id,
            "root_folder_id": a.root_folder_id,
            "pool_root": a.pool_root,
            "user": a.user,
            "max_workers": a.workers,
        }

    try:
        if act == "pull" and a.pool:
            if not a.local or a.root_folder_id or a.pool_root or a.user:
                ap.error("--pool 仅配合 --local 使用，由看板提供本人根目录")
            _personal_pull(a.pool, payload, provider)
        if a.local:
            res = run_local_drive_action(act, payload, auth_provider=provider, opener=opener)
        else:
            res = run_remote_drive_action(
                act,
                payload,
                auth_provider=provider,
                colab_bin=a.colab_bin,
                colab_config=a.colab_config,
                colab_auth=a.colab_auth,
                server=a.server,
                runner=runner,
                timeout=a.timeout,
            )
    except (DriveAuthError, CDS.DriveSyncError) as exc:
        print(f"[labmon] {provider.redact(str(exc))}", file=sys.stderr)
        return 2 if isinstance(exc, CDS.DriveSyncError) and exc.kind in ("fence", "io") else 3
    except (CR.ProbeError, FileNotFoundError) as exc:
        print(f"[labmon] {provider.redact(str(exc))}", file=sys.stderr)
        return 3

    print(json.dumps(res, ensure_ascii=False))
    return 0
