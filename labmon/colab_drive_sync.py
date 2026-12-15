#!/usr/bin/env python3
"""独立零依赖纯 Python Google Drive REST API v3 同步与 4-Pass Seqlock 断点引擎（#1172）。

设计约束：
- 仅使用 Python 3.8+ 标准库，绝不导入 labmon 内部包，绝不打进 worker_zipapp；
- 按需懒下发至远端 VM `/tmp/labmon/drive_sync.py` 并做内容校验缓存；
- 仅在内存中消费短寿命 OAuth2 `access_token`（通过一次性环境文件或环境变量注入，绝不接收 `refresh_token`），
  日志与异常消息一律脱敏；
- 支持个人盘与 Shared Drive、按文件 ID 与 manifest 管理防 Drive 重名、408/429/限流 403/5xx 有界指数退避、
  401 刷新回调重试、MD5/size 增量跳过、小文件 multipart/related、大文件 16 MiB 308 分块断点续传；
- 4-Pass Seqlock + Manifest 一致性协议（Pass 0 清理 `.purge_remote` → 稳定偶数代次硬链快照 → Pass 1 载荷传至不可变
  generation 并复核 → Pass 2 原子提交 `_manifest.json` 与 `.sync_token` → Pass 3 裁剪大权重），中途崩溃保旧代、同代幂等；
- 单包自动解压严格用 `os.path.commonpath` 校验路径与链接目标防穿越，不触碰 `LABMON_SHARED` 语义；
- 双层共享目录路径围栏（`<pool_root>/shared/{datasets,weights,envs}/` 与 `<pool_root>/users/<user>/projects/<proj>/`），
  支持任意多位互信成员，严禁越界读写他人目录。
"""
from __future__ import annotations

import concurrent.futures
import datetime
import hashlib
import http.client
import json
import os
import random
import re
import shutil
import socket
import ssl
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
FOLDER_MIME = "application/vnd.google-apps.folder"
USER_AGENT = "labmon-drive-sync/1.0 Python-urllib"

MULTIPART_MAX_BYTES = 4 * 1024 * 1024      # <= 4 MiB 走单次 multipart/related（含 0 字节文件）
RESUMABLE_CHUNK_BYTES = 16 * 1024 * 1024   # 16 MiB 分块（256 KiB 整数倍）
IO_BUF_BYTES = 4 * 1024 * 1024
DEFAULT_WORKERS = 4
DEFAULT_TIMEOUT_SEC = 120
MAX_RETRIES = 6

MANIFEST_NAME = "_manifest.json"
OUT_MANIFEST_NAME = "_out_manifest.json"
GENERATIONS_DIR = "generations"
SYNC_STATE_FILE = ".sync_state.json"
TOKEN_ENV_KEY = "LABMON_DRIVE_ACCESS_TOKEN"

SHARED_ASSET_CATEGORIES = ("datasets", "weights", "envs")
_SHARED_ASSET_SET = frozenset(SHARED_ASSET_CATEGORIES)
_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_TOKEN_GEN_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".tar", ".zip")

SleepFn = Callable[[float], None]
ClockFn = Callable[[], float]
TokenProvider = Callable[[bool], str]


class DriveSyncError(RuntimeError):
    """带错误分类的 Drive 同步异常，便于写入 .sync_state.json 随 Agent 心跳上报。"""

    def __init__(self, message: str, *, kind: str = "other") -> None:
        super().__init__(message)
        self.kind = kind


def _utc_now() -> float:
    return datetime.datetime.now(datetime.timezone.utc).timestamp()


class _No308RedirectHandler(urllib.request.HTTPRedirectHandler):
    """阻止 urllib 将 Google Drive 的 HTTP 308 Resume Incomplete 当成重定向处理。"""

    def http_error_308(self, req: Any, fp: Any, code: int, msg: Any, headers: Any) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_No308RedirectHandler())


def _q_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def sanitize_rel_path(raw: str) -> str:
    """规范化 Drive 相对路径（允许带 `remote:` 前缀），拒绝 `.`、`..` 与控制字符。"""
    text = (raw or "").strip()
    if ":" in text:
        text = text.split(":", 1)[1]
    if any(ord(ch) < 32 for ch in text):
        raise DriveSyncError("Drive 路径包含非法控制字符", kind="fence")
    cleaned = text.replace("\\", "/").strip("/")
    if not cleaned:
        return ""
    parts = [seg for seg in cleaned.split("/") if seg]
    if any(seg in (".", "..") for seg in parts):
        raise DriveSyncError(f"非法 Drive 路径（禁止目录穿越）：{raw!r}", kind="fence")
    return "/".join(parts)


def strip_remote_prefix(remote_spec: str) -> List[str]:
    """将 `gdrive:pool/users/alice/projects/p1` 转为路径段列表。"""
    rel = sanitize_rel_path(remote_spec)
    return rel.split("/") if rel else []


def validate_ident(value: str, label: str = "名称") -> str:
    v = (value or "").strip()
    if not _IDENT_RE.fullmatch(v):
        raise DriveSyncError(f"非法{label}：{value!r}", kind="fence")
    return v


def enforce_user_fence(
    remote_spec: str,
    *,
    pool_root: str = "",
    user: str = "",
    write: bool = True,
    allow_shared_write: bool = False,
) -> List[str]:
    """双层共享目录路径围栏（维护者修订 #1172）：
    - 共用资产层：`<pool_root>/shared/{datasets,weights,envs}/...`
    - 个人隔离层：`<pool_root>/users/<user>/...`（推荐 `<pool_root>/users/<user>/projects/<proj>/...`）
    未传 `pool_root` 且未传 `user` 时为单人自由模式，仅做路径穿越校验；
    传入 `pool_root` 与 `user` 时严格限制成员读写边界，绝不硬编码人数上限。
    """
    segs = strip_remote_prefix(remote_spec)
    pr_raw = (pool_root or "").strip()
    u_raw = (user or "").strip()
    if not pr_raw and not u_raw:
        return segs
    if not pr_raw or not u_raw:
        raise DriveSyncError("路径围栏须同时提供 pool_root 与 user", kind="fence")
    root_segs = strip_remote_prefix(pr_raw)
    if not root_segs:
        raise DriveSyncError("pool_root 不能为空", kind="fence")
    u = validate_ident(u_raw, "成员用户名")
    if len(segs) < len(root_segs) or segs[:len(root_segs)] != root_segs:
        raise DriveSyncError(f"路径越出池根目录围栏：{remote_spec!r}", kind="fence")
    sub = segs[len(root_segs):]
    if len(sub) >= 2 and sub[0] == "users" and sub[1] == u:
        return segs
    if len(sub) >= 2 and sub[0] == "shared" and sub[1] in _SHARED_ASSET_SET:
        if not write or allow_shared_write:
            return segs
        raise DriveSyncError(
            f"共享资产目录只读，默认禁止直接写入：{remote_spec!r}（仅显式共享上传允许写 shared/）",
            kind="fence",
        )
    raise DriveSyncError(
        f"路径围栏拒绝访问：{remote_spec!r}（成员 {u} 仅允许访问 {pr_raw}/users/{u}/... 与只读 {pr_raw}/shared/...）",
        kind="fence",
    )


def compute_file_md5_and_size(path: Path) -> Tuple[str, int]:
    h = hashlib.md5()
    total = 0
    with open(path, "rb") as fp:
        while True:
            buf = fp.read(IO_BUF_BYTES)
            if not buf:
                break
            h.update(buf)
            total += len(buf)
    return h.hexdigest(), total


def redact_secrets(text: str, secrets_seq: Iterable[str] = ()) -> str:
    """脱敏输出中的 Bearer 令牌与显式敏感串。"""
    out = _BEARER_RE.sub(r"\1<REDACTED>", text or "")
    for sec in secrets_seq:
        if sec and len(sec) >= 6 and sec in out:
            out = out.replace(sec, "<REDACTED>")
    return out


def _is_retryable_http(code: int, body_text: str) -> bool:
    if code in (408, 429, 500, 502, 503, 504):
        return True
    if code == 403:
        low = (body_text or "").lower()
        return any(
            k in low
            for k in (
                "ratelimitexceeded",
                "userratelimitexceeded",
                "sharingratelimitexceeded",
                "backenderror",
                "internalerror",
                "quotaexceeded",
            )
        )
    return False


def _http_err_kind(code: int, body_text: str) -> str:
    if code == 401:
        return "auth"
    if code == 429 or (code == 403 and _is_retryable_http(code, body_text)):
        return "rate_limit"
    if code in (408, 500, 502, 503, 504):
        return "network"
    return "other"


def _retry_delay(attempt: int, retry_after: Optional[str] = None) -> float:
    if retry_after:
        try:
            val = float(retry_after.strip())
            if val > 0:
                return min(32.0, val)
        except ValueError:
            pass
    return min(32.0, (1.5 ** attempt) + random.uniform(0.1, 0.8))


def _atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp"
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    try:
        with open(tmp, "wb") as fp:
            fp.write(raw)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def write_sync_state(
    state_path: Optional[Path],
    *,
    stage: str,
    last_gen: str = "",
    token: str = "",
    err_kind: str = "",
    final_ok: Optional[bool] = None,
    clock: ClockFn = _utc_now,
) -> None:
    """原子更新 VM 本地同步状态文件（绝不写入任何令牌），供 EphemeralAgent 15s 心跳上报。"""
    if state_path is None:
        return
    prev: Dict[str, Any] = {}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev = loaded
        except (OSError, ValueError):
            prev = {}
    doc: Dict[str, Any] = {
        "stage": stage,
        "last_gen": last_gen or str(prev.get("last_gen") or ""),
        "token": token or str(prev.get("token") or ""),
        "err_kind": err_kind,
        "updated_at": round(float(clock()), 3),
    }
    if final_ok is not None:
        doc["final_ok"] = bool(final_ok)
    elif "final_ok" in prev and stage not in ("pushing_out", "error"):
        doc["final_ok"] = bool(prev["final_ok"])
    try:
        _atomic_write_json(state_path, doc)
    except OSError:
        pass


def _path_under(base_dir: Path, target_path: Path) -> bool:
    """基于 os.path.commonpath 的严格路径包含校验，防相对/符号链接穿越。"""
    base_real = os.path.realpath(str(base_dir))
    target_real = os.path.realpath(str(target_path))
    try:
        return os.path.commonpath([base_real, target_real]) == base_real
    except ValueError:
        return False


def _validate_archive_member_path(dest_dir: Path, member_name: str) -> Path:
    raw = (member_name or "").replace("\\", "/")
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise DriveSyncError(f"归档成员包含非法绝对路径：{member_name!r}", kind="io")
    parts = [p for p in raw.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise DriveSyncError(f"归档成员包含目录穿越：{member_name!r}", kind="io")
    target = dest_dir.joinpath(*parts) if parts else dest_dir
    if not _path_under(dest_dir, target):
        raise DriveSyncError(f"归档成员越出目标目录：{member_name!r}", kind="io")
    return target


def safe_extract_archive(archive_path: Path, dest_dir: Path) -> int:
    """安全解压单包（`.tar`/`.tar.gz`/`.tgz`/`.tar.bz2`/`.tar.xz`/`.zip`），严格用 os.path.commonpath 防路径与链接穿越。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    name_low = archive_path.name.lower()
    extracted = 0
    if name_low.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            infos = zf.infolist()
            for info in infos:
                # 检查 zip 内部 unix symlink 标志（0o120000）
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == 0o120000:
                    raise DriveSyncError(f"禁止解压包含符号链接的 zip 成员：{info.filename!r}", kind="io")
                target = _validate_archive_member_path(dest_dir, info.filename)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                if not _path_under(dest_dir, target):
                    raise DriveSyncError(f"解压目标越界：{info.filename!r}", kind="io")
                with zf.open(info, "r") as src_fp, open(target, "wb") as dst_fp:
                    shutil.copyfileobj(src_fp, dst_fp, length=IO_BUF_BYTES)
                extracted += 1
        return extracted

    if any(name_low.endswith(sfx) for sfx in (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")):
        with tarfile.open(archive_path, "r:*") as tf:
            members = tf.getmembers()
            # 第一遍全量静态核验，拒绝任何越界路径、非法链接或特殊设备文件（避免半途污染目录）
            for m in members:
                if m.isdev() or m.isfifo():
                    raise DriveSyncError(f"禁止解压设备或特殊文件：{m.name!r}", kind="io")
                target = _validate_archive_member_path(dest_dir, m.name)
                if m.issym() or m.islnk():
                    link_raw = (m.linkname or "").replace("\\", "/")
                    if not link_raw or link_raw.startswith("/") or re.match(r"^[A-Za-z]:", link_raw):
                        raise DriveSyncError(f"禁止绝对链接目标：{m.name!r} -> {m.linkname!r}", kind="io")
                    link_base = target.parent if m.issym() else dest_dir
                    link_target = Path(os.path.normpath(os.path.join(str(link_base), link_raw)))
                    if not _path_under(dest_dir, link_target):
                        raise DriveSyncError(f"链接目标越出解压目录：{m.name!r} -> {m.linkname!r}", kind="io")
            # 第二遍逐个安全写出
            for m in members:
                target = _validate_archive_member_path(dest_dir, m.name)
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif m.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src_fp = tf.extractfile(m)
                    if src_fp is not None:
                        with src_fp, open(target, "wb") as dst_fp:
                            shutil.copyfileobj(src_fp, dst_fp, length=IO_BUF_BYTES)
                        extracted += 1
                elif m.issym():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    os.symlink(m.linkname, target)
                    extracted += 1
                elif m.islnk():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    link_src = _validate_archive_member_path(dest_dir, m.linkname)
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    os.link(link_src, target)
                    extracted += 1
        return extracted

    raise DriveSyncError(f"不支持自动解压的文件格式：{archive_path.name}", kind="io")


class DriveV3Client:
    """线程安全的纯标准库 Google Drive REST API v3 客户端。"""

    def __init__(
        self,
        access_token: str = "",
        root_folder_id: str = "",
        team_drive: str = "",
        *,
        token_provider: Optional[TokenProvider] = None,
        opener: Optional[urllib.request.OpenerDirector] = None,
        timeout: int = DEFAULT_TIMEOUT_SEC,
        max_workers: int = DEFAULT_WORKERS,
        multipart_max_bytes: int = MULTIPART_MAX_BYTES,
        resumable_chunk_bytes: int = RESUMABLE_CHUNK_BYTES,
        sleep: SleepFn = time.sleep,
        clock: ClockFn = _utc_now,
    ) -> None:
        self._token_lock = threading.RLock()
        self._token_provider = token_provider
        self._seen_tokens: Set[str] = set()
        tok = (access_token or "").strip()
        if not tok and token_provider is not None:
            tok = (token_provider(False) or "").strip()
        if not tok:
            raise DriveSyncError("缺少 Google Drive 短寿命 access_token", kind="auth")
        self.access_token = tok
        self._seen_tokens.add(tok)
        self.team_drive = (team_drive or "").strip()
        self.root_id = self.team_drive or (root_folder_id or "").strip() or "root"
        self.opener = opener or _build_opener()
        self.timeout = int(timeout)
        self.max_workers = max(1, int(max_workers))
        self.multipart_max_bytes = max(0, int(multipart_max_bytes))
        self.resumable_chunk_bytes = max(1, int(resumable_chunk_bytes))
        self.sleep = sleep
        self.clock = clock

        self._lock = threading.RLock()
        self._children_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._folder_id_cache: Dict[Tuple[str, str], str] = {}

    def _current_token(self) -> str:
        with self._token_lock:
            return self.access_token

    def _refresh_token_after_401(self, failed_token: str) -> bool:
        if self._token_provider is None:
            return False
        with self._token_lock:
            if self.access_token != failed_token and self.access_token:
                return True
            fresh = (self._token_provider(True) or "").strip()
            if not fresh:
                return False
            self.access_token = fresh
            self._seen_tokens.add(fresh)
            return True

    def _auth_headers(self, extra: Optional[Dict[str, str]] = None) -> Tuple[str, Dict[str, str]]:
        tok = self._current_token()
        hdrs = {
            "Authorization": f"Bearer {tok}",
            "User-Agent": USER_AGENT,
        }
        if extra:
            hdrs.update(extra)
        return tok, hdrs

    def _redact(self, text: str) -> str:
        with self._token_lock:
            tokens = tuple(self._seen_tokens)
        return redact_secrets(text, tokens)

    def _request_raw(
        self,
        method: str,
        url: str,
        *,
        data: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        allow_codes: Sequence[int] = (200, 201, 204),
        retries: int = MAX_RETRIES,
    ) -> Tuple[int, Dict[str, str], bytes]:
        last_err: Optional[Exception] = None
        refreshed_401 = False
        attempt = 0
        while True:
            used_tok, hdrs = self._auth_headers(headers)
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            try:
                with self.opener.open(req, timeout=self.timeout) as resp:
                    status = int(resp.getcode() or 200)
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    body = resp.read()
                    if status in allow_codes:
                        return status, resp_headers, body
                    body_txt = body.decode("utf-8", errors="replace")[:500]
                    if status == 401 and not refreshed_401 and self._refresh_token_after_401(used_tok):
                        refreshed_401 = True
                        continue
                    if _is_retryable_http(status, body_txt) and attempt < retries:
                        self.sleep(_retry_delay(attempt, resp_headers.get("retry-after")))
                        attempt += 1
                        continue
                    raise DriveSyncError(
                        self._redact(f"Drive API {method} HTTP {status}: {body_txt}"),
                        kind=_http_err_kind(status, body_txt),
                    )
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
                try:
                    body = exc.read() or b""
                except Exception:
                    body = b""
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                if status in allow_codes:
                    return status, resp_headers, body
                body_txt = body.decode("utf-8", errors="replace")[:500]
                if status == 401 and not refreshed_401 and self._refresh_token_after_401(used_tok):
                    refreshed_401 = True
                    continue
                if _is_retryable_http(status, body_txt) and attempt < retries:
                    self.sleep(_retry_delay(attempt, resp_headers.get("retry-after")))
                    attempt += 1
                    continue
                raise DriveSyncError(
                    self._redact(f"Drive API {method} HTTP {status}: {body_txt}"),
                    kind=_http_err_kind(status, body_txt),
                ) from None
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                ssl.SSLError,
                TimeoutError,
                socket.timeout,
                OSError,
            ) as exc:
                last_err = exc
                if attempt < retries:
                    self.sleep(_retry_delay(attempt))
                    attempt += 1
                    continue
                raise DriveSyncError(
                    self._redact(f"Drive API {method} 网络异常: {exc}"),
                    kind="network",
                ) from None
            if attempt > retries:
                break
        raise DriveSyncError(
            self._redact(f"Drive API {method} 重试耗尽: {last_err}"),
            kind="network",
        )

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        payload: Optional[Dict[str, Any]] = None,
        allow_codes: Sequence[int] = (200, 201),
    ) -> Dict[str, Any]:
        data = None
        headers: Dict[str, str] = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=UTF-8"
        _, _, body = self._request_raw(method, url, data=data, headers=headers, allow_codes=allow_codes)
        return json.loads(body.decode("utf-8")) if body else {}

    def _list_params(self, q: str, page_token: str = "") -> Dict[str, str]:
        params = {
            "q": q,
            "fields": "nextPageToken,files(id,name,mimeType,size,md5Checksum,modifiedTime)",
            "pageSize": "1000",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if self.team_drive:
            params["corpora"] = "drive"
            params["driveId"] = self.team_drive
        if page_token:
            params["pageToken"] = page_token
        return params

    def list_children(self, parent_id: str, *, use_cache: bool = True) -> Dict[str, Dict[str, Any]]:
        """列出目录直接非回收站子项，按名称去重（目录优先，否则 modifiedTime 最新胜出）。"""
        if use_cache:
            with self._lock:
                cached = self._children_cache.get(parent_id)
                if cached is not None:
                    return dict(cached)

        q = f"'{_q_escape(parent_id)}' in parents and trashed = false"
        all_items: List[Dict[str, Any]] = []
        page_token = ""
        while True:
            qs = urllib.parse.urlencode(self._list_params(q, page_token))
            data = self._request_json("GET", f"{DRIVE_API_BASE}/files?{qs}")
            all_items.extend(data.get("files") or [])
            page_token = str(data.get("nextPageToken") or "")
            if not page_token:
                break

        by_name: Dict[str, Dict[str, Any]] = {}
        for item in all_items:
            name = str(item.get("name") or "")
            if not name:
                continue
            prev = by_name.get(name)
            if prev is None:
                by_name[name] = item
                continue
            prev_is_dir = prev.get("mimeType") == FOLDER_MIME
            cur_is_dir = item.get("mimeType") == FOLDER_MIME
            if cur_is_dir and not prev_is_dir:
                by_name[name] = item
            elif cur_is_dir == prev_is_dir:
                if str(item.get("modifiedTime") or "") > str(prev.get("modifiedTime") or ""):
                    by_name[name] = item

        with self._lock:
            self._children_cache[parent_id] = dict(by_name)
            for name, item in by_name.items():
                if item.get("mimeType") == FOLDER_MIME and item.get("id"):
                    self._folder_id_cache[(parent_id, name)] = str(item["id"])
        return by_name

    def find_child(
        self,
        parent_id: str,
        name: str,
        *,
        prefer_folder: bool = False,
        use_cache: bool = True,
    ) -> Optional[Dict[str, Any]]:
        if use_cache:
            with self._lock:
                cached = self._children_cache.get(parent_id)
                if cached is not None and name in cached:
                    return cached[name]
                if prefer_folder and (parent_id, name) in self._folder_id_cache:
                    return {"id": self._folder_id_cache[(parent_id, name)], "name": name, "mimeType": FOLDER_MIME}

        q = f"'{_q_escape(parent_id)}' in parents and name = '{_q_escape(name)}' and trashed = false"
        qs = urllib.parse.urlencode(self._list_params(q))
        data = self._request_json("GET", f"{DRIVE_API_BASE}/files?{qs}")
        files = list(data.get("files") or [])
        if not files:
            return None
        if prefer_folder:
            folders = [f for f in files if f.get("mimeType") == FOLDER_MIME]
            if folders:
                files = folders
        files.sort(key=lambda f: str(f.get("modifiedTime") or ""), reverse=True)
        chosen = files[0]
        if chosen.get("id"):
            with self._lock:
                if chosen.get("mimeType") == FOLDER_MIME:
                    self._folder_id_cache[(parent_id, name)] = str(chosen["id"])
                if parent_id in self._children_cache:
                    self._children_cache[parent_id][name] = chosen
        return chosen

    def ensure_folder(self, parent_id: str, name: str) -> str:
        with self._lock:
            cached = self._folder_id_cache.get((parent_id, name))
            if cached:
                return cached
            existing = self.find_child(parent_id, name, prefer_folder=True)
            if existing and existing.get("mimeType") == FOLDER_MIME and existing.get("id"):
                fid = str(existing["id"])
                self._folder_id_cache[(parent_id, name)] = fid
                return fid
            qs = urllib.parse.urlencode({"supportsAllDrives": "true", "fields": "id,name,mimeType"})
            created = self._request_json(
                "POST",
                f"{DRIVE_API_BASE}/files?{qs}",
                payload={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
            )
            fid = str(created["id"])
            self._folder_id_cache[(parent_id, name)] = fid
            if parent_id in self._children_cache:
                self._children_cache[parent_id][name] = created
            return fid

    def resolve_path(self, segments: Sequence[str], *, use_cache: bool = True) -> Optional[Dict[str, Any]]:
        if not segments:
            return {"id": self.root_id, "name": "", "mimeType": FOLDER_MIME}
        cur_id = self.root_id
        cur_item: Optional[Dict[str, Any]] = None
        for idx, seg in enumerate(segments):
            is_last = idx == len(segments) - 1
            cur_item = self.find_child(cur_id, seg, prefer_folder=not is_last, use_cache=use_cache)
            if not cur_item or not cur_item.get("id"):
                return None
            if not is_last and cur_item.get("mimeType") != FOLDER_MIME:
                return None
            cur_id = str(cur_item["id"])
        return cur_item

    def ensure_dir_path(self, segments: Sequence[str]) -> str:
        cur_id = self.root_id
        for seg in segments:
            cur_id = self.ensure_folder(cur_id, seg)
        return cur_id

    def delete_item(self, file_id: str, parent_id: Optional[str] = None, name: Optional[str] = None) -> None:
        qs = urllib.parse.urlencode({"supportsAllDrives": "true"})
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id, safe='')}?{qs}"
        status, _, _ = self._request_raw("DELETE", url, allow_codes=(200, 204, 403, 404))
        if status == 403:
            # Shared Drive 无永久删除权限时降级移入回收站
            self._request_json("PATCH", url, payload={"trashed": True}, allow_codes=(200, 204, 404))
        with self._lock:
            self._children_cache.pop(file_id, None)
            if parent_id and name:
                self._folder_id_cache.pop((parent_id, name), None)
                if parent_id in self._children_cache:
                    self._children_cache[parent_id].pop(name, None)

    def delete_path(self, segments: Sequence[str]) -> bool:
        if not segments:
            return False
        parent = self.resolve_path(segments[:-1], use_cache=False)
        if not parent or not parent.get("id"):
            return False
        target = self.find_child(str(parent["id"]), segments[-1], use_cache=False)
        if not target or not target.get("id"):
            return False
        self.delete_item(str(target["id"]), parent_id=str(parent["id"]), name=segments[-1])
        return True

    def download_bytes(self, file_id: str) -> bytes:
        qs = urllib.parse.urlencode({"alt": "media", "supportsAllDrives": "true", "acknowledgeAbuse": "true"})
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id, safe='')}?{qs}"
        _, _, body = self._request_raw("GET", url, allow_codes=(200,))
        return body

    def download_file(self, item: Dict[str, Any], dest_path: Path) -> None:
        file_id = str(item["id"])
        remote_size = int(item["size"]) if item.get("size") is not None else None
        remote_md5 = str(item.get("md5Checksum") or "").lower()

        if dest_path.is_file():
            try:
                local_size = dest_path.stat().st_size
                if remote_size is not None and local_size == remote_size:
                    if not remote_md5:
                        return
                    local_md5, _ = compute_file_md5_and_size(dest_path)
                    if local_md5 == remote_md5:
                        return
            except OSError:
                pass

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        qs = urllib.parse.urlencode({"alt": "media", "supportsAllDrives": "true", "acknowledgeAbuse": "true"})
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id, safe='')}?{qs}"

        refreshed_401 = False
        last_err: Optional[Exception] = None
        attempt = 0
        while True:
            tmp_path = dest_path.parent / f".{dest_path.name}.{uuid.uuid4().hex[:8]}.part"
            used_tok, hdrs = self._auth_headers()
            req = urllib.request.Request(url, headers=hdrs, method="GET")
            try:
                written = 0
                with self.opener.open(req, timeout=self.timeout) as resp, open(tmp_path, "wb") as out_fp:
                    while True:
                        chunk = resp.read(IO_BUF_BYTES)
                        if not chunk:
                            break
                        out_fp.write(chunk)
                        written += len(chunk)
                if remote_size is not None and written != remote_size:
                    raise DriveSyncError(
                        f"下载字节不完整（{dest_path.name}）：收到 {written}，预期 {remote_size}",
                        kind="network",
                    )
                os.replace(tmp_path, dest_path)
                return
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
                try:
                    body_txt = (exc.read() or b"").decode("utf-8", errors="replace")[:400]
                except Exception:
                    body_txt = ""
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                tmp_path.unlink(missing_ok=True)
                if status == 401 and not refreshed_401 and self._refresh_token_after_401(used_tok):
                    refreshed_401 = True
                    continue
                if _is_retryable_http(status, body_txt) and attempt < MAX_RETRIES:
                    self.sleep(_retry_delay(attempt, resp_headers.get("retry-after")))
                    attempt += 1
                    continue
                raise DriveSyncError(
                    self._redact(f"Drive 下载 HTTP {status} ({dest_path.name}): {body_txt}"),
                    kind=_http_err_kind(status, body_txt),
                ) from None
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                ssl.SSLError,
                TimeoutError,
                socket.timeout,
                OSError,
                DriveSyncError,
            ) as exc:
                tmp_path.unlink(missing_ok=True)
                last_err = exc
                if attempt < MAX_RETRIES:
                    self.sleep(_retry_delay(attempt))
                    attempt += 1
                    continue
                raise DriveSyncError(
                    self._redact(f"Drive 下载失败 ({dest_path.name}): {exc}"),
                    kind="network",
                ) from None
        raise DriveSyncError(self._redact(f"Drive 下载失败 ({dest_path.name}): {last_err}"), kind="network")

    def download_tree(
        self,
        folder_id: str,
        dest_dir: Path,
        *,
        exclude_top_dirs: Sequence[str] = (),
        exclude_file_fn: Optional[Callable[[str], bool]] = None,
    ) -> List[Path]:
        """递归下载目录下全部二进制文件到 dest_dir，返回已下载文件路径列表。"""
        dest_dir.mkdir(parents=True, exist_ok=True)
        excl_top = set(exclude_top_dirs)
        tasks: List[Tuple[Dict[str, Any], Path]] = []

        def _walk(fid: str, local_dir: Path, depth: int, rel_prefix: str) -> None:
            children = self.list_children(fid, use_cache=False)
            for name, item in sorted(children.items()):
                mime = str(item.get("mimeType") or "")
                rel = f"{rel_prefix}/{name}" if rel_prefix else name
                if mime == FOLDER_MIME:
                    if depth == 0 and name in excl_top:
                        continue
                    sub_dir = local_dir / name
                    sub_dir.mkdir(parents=True, exist_ok=True)
                    _walk(str(item["id"]), sub_dir, depth + 1, rel)
                elif mime.startswith("application/vnd.google-apps."):
                    continue
                else:
                    if exclude_file_fn and exclude_file_fn(rel):
                        continue
                    target = _validate_archive_member_path(dest_dir, rel)
                    tasks.append((item, target))

        _walk(folder_id, dest_dir, 0, "")
        if not tasks:
            return []
        if self.max_workers <= 1 or len(tasks) == 1:
            for item, target in tasks:
                self.download_file(item, target)
            return [target for _, target in tasks]
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            futs = [pool.submit(self.download_file, item, target) for item, target in tasks]
            for fut in concurrent.futures.as_completed(futs):
                fut.result()
        return [target for _, target in tasks]

    def _upload_multipart_bytes(
        self,
        parent_id: str,
        name: str,
        file_bytes: bytes,
        existing_id: Optional[str],
    ) -> Dict[str, Any]:
        boundary = f"labmon_{uuid.uuid4().hex}"
        meta = {} if existing_id else {"name": name, "parents": [parent_id]}
        meta_bytes = json.dumps(meta, ensure_ascii=False).encode("utf-8")
        body = (
            f"--{boundary}\r\n"
            "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        ).encode("utf-8") + meta_bytes + (
            f"\r\n--{boundary}\r\n"
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

        qs = urllib.parse.urlencode({
            "uploadType": "multipart",
            "supportsAllDrives": "true",
            "fields": "id,name,mimeType,size,md5Checksum,modifiedTime",
        })
        if existing_id:
            method = "PATCH"
            url = f"{DRIVE_UPLOAD_BASE}/files/{urllib.parse.quote(existing_id, safe='')}?{qs}"
        else:
            method = "POST"
            url = f"{DRIVE_UPLOAD_BASE}/files?{qs}"

        _, _, resp_body = self._request_raw(
            method,
            url,
            data=body,
            headers={
                "Content-Type": f"multipart/related; boundary={boundary}",
                "Content-Length": str(len(body)),
            },
        )
        res = json.loads(resp_body.decode("utf-8"))
        with self._lock:
            self._children_cache.setdefault(parent_id, {})[name] = res
        return res

    def upload_bytes(
        self,
        parent_id: str,
        name: str,
        data: bytes,
        *,
        existing_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """以 multipart 原子创建或按 ID 原地更新小文件内容（manifest / .sync_token 共用）。"""
        eid = existing_id
        if eid is None:
            children = self.list_children(parent_id, use_cache=True)
            ex = children.get(name)
            if ex and ex.get("mimeType") != FOLDER_MIME and ex.get("id"):
                eid = str(ex["id"])
        return self._upload_multipart_bytes(parent_id, name, data, eid)

    def _query_resumable_offset(self, upload_url: str, total_size: int) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
        """向 Google Drive 查询当前 resumable 会话已确认落盘的字节偏移。"""
        status, hdrs, body = self._request_raw(
            "PUT",
            upload_url,
            data=b"",
            headers={
                "Content-Length": "0",
                "Content-Range": f"bytes */{total_size}",
            },
            allow_codes=(200, 201, 308, 404, 410),
            retries=3,
        )
        if status in (200, 201):
            return total_size, json.loads(body.decode("utf-8"))
        if status == 308:
            rng = hdrs.get("range", "")
            if rng.startswith("bytes=") and "-" in rng:
                try:
                    return int(rng.split("-", 1)[1]) + 1, None
                except ValueError:
                    pass
            return 0, None
        return None, None

    def _upload_resumable(
        self,
        parent_id: str,
        name: str,
        local_path: Path,
        file_size: int,
        existing_id: Optional[str],
    ) -> Dict[str, Any]:
        qs = urllib.parse.urlencode({
            "uploadType": "resumable",
            "supportsAllDrives": "true",
            "fields": "id,name,mimeType,size,md5Checksum,modifiedTime",
        })
        cur_existing_id = existing_id
        for session_try in range(3):
            if session_try > 0 and cur_existing_id is None:
                # 404/410 重建会话前刷新远端目录，防止前次会话实际已落盘造成重名文件
                found = self.find_child(parent_id, name, use_cache=False)
                if found and found.get("mimeType") != FOLDER_MIME and found.get("id"):
                    cur_existing_id = str(found["id"])
            if cur_existing_id:
                init_method = "PATCH"
                init_url = f"{DRIVE_UPLOAD_BASE}/files/{urllib.parse.quote(cur_existing_id, safe='')}?{qs}"
                meta: Dict[str, Any] = {}
            else:
                init_method = "POST"
                init_url = f"{DRIVE_UPLOAD_BASE}/files?{qs}"
                meta = {"name": name, "parents": [parent_id]}

            meta_bytes = json.dumps(meta, ensure_ascii=False).encode("utf-8")
            _, init_hdrs, _ = self._request_raw(
                init_method,
                init_url,
                data=meta_bytes,
                headers={
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-Upload-Content-Type": "application/octet-stream",
                    "X-Upload-Content-Length": str(file_size),
                },
            )
            upload_url = init_hdrs.get("location")
            if not upload_url:
                raise DriveSyncError(f"Drive 续传会话缺少 Location 头：{name}", kind="network")

            finished = self._stream_resumable_chunks(upload_url, local_path, file_size, name)
            if finished is not None:
                return finished
        raise DriveSyncError(f"Drive 分块续传重建会话次数耗尽：{name}", kind="network")

    def _stream_resumable_chunks(
        self,
        upload_url: str,
        local_path: Path,
        file_size: int,
        name: str,
    ) -> Optional[Dict[str, Any]]:
        """发送 resumable 分块并处理 308 进度推进、失败偏移对账与 404/410 重建信号（返回 None 表示需重建会话）。"""
        offset = 0
        stalled_retries = 0
        with open(local_path, "rb") as fp:
            while offset < file_size:
                fp.seek(offset)
                chunk = fp.read(self.resumable_chunk_bytes)
                if not chunk:
                    break
                end_byte = offset + len(chunk) - 1
                chunk_hdrs = {
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end_byte}/{file_size}",
                }
                prev_offset = offset
                chunk_done = False
                for attempt in range(MAX_RETRIES + 1):
                    try:
                        status, resp_hdrs, resp_body = self._request_raw(
                            "PUT",
                            upload_url,
                            data=chunk,
                            headers=chunk_hdrs,
                            allow_codes=(200, 201, 308, 404, 410),
                            retries=0,
                        )
                        if status in (200, 201):
                            return json.loads(resp_body.decode("utf-8"))
                        if status == 308:
                            rng = resp_hdrs.get("range", "")
                            if rng.startswith("bytes=") and "-" in rng:
                                try:
                                    offset = int(rng.split("-", 1)[1]) + 1
                                except ValueError:
                                    offset = end_byte + 1
                            else:
                                offset = end_byte + 1
                            stalled_retries = 0
                            chunk_done = True
                            break
                        if status in (404, 410):
                            return None
                    except DriveSyncError as exc:
                        if exc.kind == "auth":
                            raise
                        stalled_retries += 1
                        if attempt >= MAX_RETRIES or stalled_retries > MAX_RETRIES:
                            raise
                        self.sleep(_retry_delay(attempt))
                        new_off, finished_meta = self._query_resumable_offset(upload_url, file_size)
                        if finished_meta is not None:
                            return finished_meta
                        if new_off is None:
                            return None
                        if new_off > prev_offset:
                            stalled_retries = 0
                        offset = new_off
                        chunk_done = True
                        break
                if not chunk_done:
                    raise DriveSyncError(f"Drive 分块续传停滞：{name}", kind="network")
        raise DriveSyncError(f"Drive 分块续传结束但未收到服务端确认：{name}", kind="network")

    def upload_file(
        self,
        local_path: Path,
        parent_id: str,
        remote_name: Optional[str] = None,
        *,
        existing_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """上传单文件（MD5+size 一致跳过；小文件 multipart，大文件 16 MiB 308 分块续传）。"""
        name = remote_name or local_path.name
        local_md5, file_size = compute_file_md5_and_size(local_path)
        children = self.list_children(parent_id, use_cache=True)
        existing = children.get(name)
        eid = existing_id
        if eid is None and existing and existing.get("mimeType") != FOLDER_MIME and existing.get("id"):
            eid = str(existing["id"])
        if existing and existing.get("mimeType") != FOLDER_MIME and existing.get("id"):
            rem_size = int(existing["size"]) if existing.get("size") is not None else -1
            rem_md5 = str(existing.get("md5Checksum") or "").lower()
            if rem_size == file_size and rem_md5 and rem_md5 == local_md5:
                return existing

        if file_size <= self.multipart_max_bytes:
            res = self._upload_multipart_bytes(parent_id, name, local_path.read_bytes(), eid)
        else:
            res = self._upload_resumable(parent_id, name, local_path, file_size, eid)
        with self._lock:
            self._children_cache.setdefault(parent_id, {})[name] = res
        return res

    def upload_files(
        self,
        pairs: Sequence[Tuple[Path, str, str]],
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """并发上传 `(local_path, parent_id, remote_name)`，返回 `{(parent_id, remote_name): meta}`。"""
        if not pairs:
            return {}
        results: Dict[Tuple[str, str], Dict[str, Any]] = {}
        if self.max_workers <= 1 or len(pairs) == 1:
            for lp, pid, rname in pairs:
                results[(pid, rname)] = self.upload_file(lp, pid, rname)
            return results
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            fmap = {pool.submit(self.upload_file, lp, pid, rname): (pid, rname) for lp, pid, rname in pairs}
            for fut in concurrent.futures.as_completed(fmap):
                results[fmap[fut]] = fut.result()
        return results


# ---------------------------------------------------------------------------
# 4-Pass Seqlock + Manifest 一致性断点协议与三大同步动作
# ---------------------------------------------------------------------------

def _is_ckpt_meta_rel(rel_posix: str) -> bool:
    name = rel_posix.rsplit("/", 1)[-1]
    return rel_posix == ".sync_token" or name in ("ckpt_meta.json", "stage_state.json", ".complete", ".seq")


def _is_control_or_temp(name: str) -> bool:
    return name.endswith(".tmp") or name in (".purge_remote", ".prune_ckpt", SYNC_STATE_FILE)


def _link_or_copy(sp: Path, dp: Path) -> None:
    dp.parent.mkdir(parents=True, exist_ok=True)
    if dp.exists():
        dp.unlink()
    try:
        os.link(sp, dp)
    except OSError:
        shutil.copy2(sp, dp)


def _stat_key(p: Path) -> Optional[Tuple[int, int, int]]:
    if not p.exists():
        return None
    st = p.stat()
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def _read_seq_file(d: Path) -> Optional[int]:
    sp = d / ".seq"
    if not sp.is_file():
        return None
    try:
        raw = sp.read_text(encoding="utf-8", errors="ignore").strip()
        return int(raw) if raw else None
    except (OSError, ValueError):
        return -1  # 损坏或写半截按奇数忙碌处理


def _snapshot_ckpt_dir(
    d: Path,
    dst_d: Path,
    *,
    max_tries: int = 10,
    retry_delay: float = 0.5,
    sleep: SleepFn = time.sleep,
) -> Optional[int]:
    """对含 ckpt_meta.json（或 .seq）的槽位目录做 Seqlock 稳定偶数代次硬链快照。
    返回确认的偶数代次（无 seq 字段时返回 0）；超过重试仍未稳定返回 None。"""
    for _ in range(max_tries):
        if list(d.glob("*.tmp")):
            sleep(retry_delay)
            continue
        seq_before = _read_seq_file(d)
        if seq_before is not None and (seq_before < 0 or seq_before % 2 == 1):
            sleep(retry_delay)
            continue
        watched_names = sorted(
            fn for fn in os.listdir(d)
            if os.path.isfile(d / fn) and not _is_control_or_temp(fn)
        )
        before = {fn: _stat_key(d / fn) for fn in watched_names}
        if dst_d.exists():
            shutil.rmtree(dst_d, ignore_errors=True)
        dst_d.mkdir(parents=True, exist_ok=True)
        for fn in watched_names:
            sp = d / fn
            if sp.is_file():
                _link_or_copy(sp, dst_d / fn)
        after = {fn: _stat_key(d / fn) for fn in watched_names}
        seq_after = _read_seq_file(d)
        if before != after or list(d.glob("*.tmp")) or seq_after != seq_before:
            sleep(retry_delay)
            continue
        meta_snap = dst_d / "ckpt_meta.json"
        if meta_snap.is_file():
            try:
                meta = json.loads(meta_snap.read_text(encoding="utf-8-sig"))
                if not isinstance(meta, dict):
                    raise ValueError("meta not dict")
            except Exception:
                sleep(retry_delay)
                continue
            meta_seq = meta.get("seq")
            if isinstance(meta_seq, int) and not isinstance(meta_seq, bool):
                if meta_seq % 2 == 1 or (seq_before is not None and meta_seq != seq_before):
                    sleep(retry_delay)
                    continue
            if (dst_d / "ckpt.pt").is_file() and "ckpt_size" in meta:
                if (dst_d / "ckpt.pt").stat().st_size != int(meta["ckpt_size"]):
                    sleep(retry_delay)
                    continue
            if (dst_d / "ckpt_log.jsonl").is_file() and "log_size" in meta:
                if (dst_d / "ckpt_log.jsonl").stat().st_size != int(meta["log_size"]):
                    sleep(retry_delay)
                    continue
            files_spec = meta.get("files")
            if isinstance(files_spec, dict):
                mismatch = False
                for rel_name, expected_sz in files_spec.items():
                    fp = dst_d / str(rel_name)
                    if not fp.is_file() or fp.stat().st_size != int(expected_sz):
                        mismatch = True
                        break
                if mismatch:
                    sleep(retry_delay)
                    continue
            if seq_before is not None:
                return seq_before
            return int(meta_seq) if isinstance(meta_seq, int) and not isinstance(meta_seq, bool) else 0
        return seq_before or 0
    return None


def _compute_generation_id(snap: Path, sync_token: str, file_hashes: Dict[str, Tuple[str, int]]) -> str:
    """确定不可变 generation ID：优先复用 .sync_token（规范化），无则按快照文件指纹生成，保证同代重复提交幂等。"""
    tok = (sync_token or "").strip()
    if tok:
        cleaned = _TOKEN_GEN_RE.sub("-", tok).strip(".-")[:48]
        if cleaned:
            digest = hashlib.sha256(tok.encode("utf-8")).hexdigest()[:8]
            return f"tok-{cleaned}-{digest}"
    h = hashlib.sha256()
    for rel in sorted(file_hashes):
        md5_hex, sz = file_hashes[rel]
        h.update(f"{rel}:{sz}:{md5_hex}\n".encode("utf-8"))
    return f"gen-{h.hexdigest()[:16]}"


def _load_remote_manifest(
    client: DriveV3Client,
    ckpt_root_id: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    children = client.list_children(ckpt_root_id, use_cache=False)
    item = children.get(MANIFEST_NAME)
    if not item or item.get("mimeType") == FOLDER_MIME or not item.get("id"):
        return None, None
    mid = str(item["id"])
    try:
        raw = client.download_bytes(mid)
        obj = json.loads(raw.decode("utf-8"))
        if isinstance(obj, dict) and isinstance(obj.get("files"), dict):
            return obj, mid
    except Exception:
        return None, mid
    return None, mid


def _restore_from_manifest(
    client: DriveV3Client,
    manifest: Dict[str, Any],
    ckpt_dest_dir: Path,
) -> int:
    """按 _manifest.json 中记录的文件 ID 精准恢复完整一代断点（免疫重名与半途崩溃污染）。"""
    files_map = manifest.get("files")
    if not isinstance(files_map, dict):
        return 0
    tasks: List[Tuple[Dict[str, Any], Path]] = []
    for rel, info in sorted(files_map.items()):
        if not isinstance(rel, str) or not isinstance(info, dict) or not info.get("id"):
            continue
        if rel.endswith(".tmp") or rel.rsplit("/", 1)[-1] == ".purge_remote":
            continue
        target = _validate_archive_member_path(ckpt_dest_dir, rel)
        item = {
            "id": str(info["id"]),
            "name": target.name,
            "size": info.get("size"),
            "md5Checksum": info.get("md5"),
        }
        tasks.append((item, target))
    if not tasks:
        return 0
    if client.max_workers <= 1 or len(tasks) == 1:
        for item, target in tasks:
            client.download_file(item, target)
        return len(tasks)
    with concurrent.futures.ThreadPoolExecutor(max_workers=client.max_workers) as pool:
        futs = [pool.submit(client.download_file, item, target) for item, target in tasks]
        for fut in concurrent.futures.as_completed(futs):
            fut.result()
    return len(tasks)


def action_pull(client: DriveV3Client, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """拉取代码/资产（可选单包安全解压）并按 manifest 恢复最新完整断点。"""
    pool_root = str(cfg.get("pool_root") or "")
    user = str(cfg.get("user") or "")
    remote_spec = str(cfg.get("remote_spec") or "")
    dest_dir = Path(cfg.get("dest_dir") or "/content/work")
    ckpt_remote_spec = str(cfg.get("ckpt_remote_spec") or "")
    ckpt_dest_dir = Path(cfg.get("ckpt_dest_dir") or "") if cfg.get("ckpt_dest_dir") else None
    auto_extract = bool(cfg.get("auto_extract", False))
    state_path = (ckpt_dest_dir / SYNC_STATE_FILE) if ckpt_dest_dir else None

    write_sync_state(state_path, stage="pulling", clock=client.clock)
    try:
        pulled_files: List[Path] = []
        if remote_spec:
            src_segs = enforce_user_fence(remote_spec, pool_root=pool_root, user=user, write=False)
            dest_dir.mkdir(parents=True, exist_ok=True)
            src_item = client.resolve_path(src_segs)
            if not src_item or not src_item.get("id"):
                raise DriveSyncError(f"Drive 源路径不存在：{remote_spec}", kind="io")
            if src_item.get("mimeType") == FOLDER_MIME:
                pulled_files = client.download_tree(
                    str(src_item["id"]),
                    dest_dir,
                    exclude_top_dirs=("_colab_results", "_checkpoints"),
                )
            else:
                target = _validate_archive_member_path(dest_dir, str(src_item["name"]))
                client.download_file(src_item, target)
                pulled_files = [target]
            if auto_extract and len(pulled_files) == 1:
                only = pulled_files[0]
                if any(only.name.lower().endswith(sfx) for sfx in _ARCHIVE_SUFFIXES):
                    safe_extract_archive(only, dest_dir)

        restored_tok = ""
        restored_gen = ""
        if ckpt_remote_spec and ckpt_dest_dir is not None:
            ckpt_segs = enforce_user_fence(ckpt_remote_spec, pool_root=pool_root, user=user, write=False)
            ckpt_dest_dir.mkdir(parents=True, exist_ok=True)
            ckpt_item = client.resolve_path(ckpt_segs)
            if ckpt_item and ckpt_item.get("mimeType") == FOLDER_MIME and ckpt_item.get("id"):
                manifest, _ = _load_remote_manifest(client, str(ckpt_item["id"]))
                if manifest is not None:
                    _restore_from_manifest(client, manifest, ckpt_dest_dir)
                    restored_gen = str(manifest.get("generation") or "")
                    restored_tok = str(manifest.get("sync_token") or "")
                    if restored_tok:
                        (ckpt_dest_dir / ".sync_token").write_text(restored_tok + "\n", encoding="utf-8")
                else:
                    client.download_tree(
                        str(ckpt_item["id"]),
                        ckpt_dest_dir,
                        exclude_file_fn=lambda rel: rel.endswith(".tmp") or rel.rsplit("/", 1)[-1] == ".purge_remote",
                    )
                tok_p = ckpt_dest_dir / ".sync_token"
                if not restored_tok and tok_p.is_file():
                    restored_tok = tok_p.read_text(encoding="utf-8", errors="ignore").strip()[:128]
        write_sync_state(state_path, stage="ok", last_gen=restored_gen, token=restored_tok, err_kind="", clock=client.clock)
        return {"marker": "SYNC_IN_OK", "token": restored_tok, "generation": restored_gen, "files": len(pulled_files)}
    except DriveSyncError as exc:
        write_sync_state(state_path, stage="error", err_kind=exc.kind, clock=client.clock)
        raise
    except Exception as exc:
        write_sync_state(state_path, stage="error", err_kind="other", clock=client.clock)
        raise DriveSyncError(client._redact(str(exc)), kind="other") from None


def _build_ckpt_snapshot(
    src: Path,
    snap: Path,
    *,
    max_tries: int,
    retry_delay: float,
    sleep: SleepFn,
) -> Tuple[int, str, Dict[str, Tuple[str, int]]]:
    """构建一致硬链快照并计算全部文件 MD5 与大小，返回 (max_seq, sync_token, {rel: (md5, size)})。"""
    max_seq = 0
    for root, _dirs, files in os.walk(src):
        d = Path(root)
        rel = d.relative_to(src)
        dst_d = snap / rel
        if (d / "ckpt_meta.json").is_file() or (d / ".seq").is_file():
            seq = _snapshot_ckpt_dir(d, dst_d, max_tries=max_tries, retry_delay=retry_delay, sleep=sleep)
            if seq is None:
                raise DriveSyncError(f"断点目录在快照窗口内持续写入未收敛：{rel}", kind="seqlock")
            if seq > max_seq:
                max_seq = seq
        else:
            dst_d.mkdir(parents=True, exist_ok=True)
            for fn in files:
                if _is_control_or_temp(fn):
                    continue
                _link_or_copy(d / fn, dst_d / fn)

    sync_token = ""
    tok_snap = snap / ".sync_token"
    if tok_snap.is_file():
        sync_token = tok_snap.read_text(encoding="utf-8", errors="ignore").strip()[:128]

    file_hashes: Dict[str, Tuple[str, int]] = {}
    for root, _dirs, files in os.walk(snap):
        d = Path(root)
        rel_dir = d.relative_to(snap).as_posix()
        for fn in sorted(files):
            fp = d / fn
            if not fp.is_file():
                continue
            rel_posix = fn if rel_dir in ("", ".") else f"{rel_dir}/{fn}"
            if rel_posix == ".sync_token":
                continue
            file_hashes[rel_posix] = compute_file_md5_and_size(fp)
    return max_seq, sync_token, file_hashes


def _manifest_matches_snapshot(
    manifest: Optional[Dict[str, Any]],
    gen_id: str,
    file_hashes: Dict[str, Tuple[str, int]],
) -> bool:
    if not manifest or manifest.get("generation") != gen_id:
        return False
    mfiles = manifest.get("files")
    if not isinstance(mfiles, dict) or set(mfiles.keys()) != set(file_hashes.keys()):
        return False
    for rel, (md5_hex, sz) in file_hashes.items():
        rec = mfiles.get(rel)
        if not isinstance(rec, dict) or not rec.get("id"):
            return False
        if int(rec.get("size", -1)) != sz:
            return False
        if rec.get("md5") and str(rec["md5"]).lower() != md5_hex:
            return False
    return True


def _prune_remote_weights(
    client: DriveV3Client,
    src: Path,
    ckpt_segs: List[str],
    ckpt_root_id: str,
    manifest: Dict[str, Any],
    manifest_id: Optional[str],
) -> Optional[str]:
    """Pass 3：仅对含 `.prune_ckpt` 或 `.complete` 且本地 `ckpt.pt` 已删的槽位裁剪远端大权重并更新 manifest。"""
    prune_rels: Set[str] = set()
    for m in src.rglob(".prune_ckpt"):
        if not (m.parent / "ckpt.pt").exists():
            prune_rels.add((m.parent / "ckpt.pt").relative_to(src).as_posix())
    for m in src.rglob(".complete"):
        cand = m.parent / "checkpoint" / "ckpt.pt"
        if not cand.exists():
            prune_rels.add(cand.relative_to(src).as_posix())
    if not prune_rels:
        return manifest_id
    mfiles = manifest.get("files")
    changed = False
    for rel_f in sorted(prune_rels):
        if isinstance(mfiles, dict) and rel_f in mfiles:
            rec = mfiles.pop(rel_f)
            if isinstance(rec, dict) and rec.get("id"):
                try:
                    client.delete_item(str(rec["id"]))
                except Exception:
                    pass
            changed = True
        try:
            client.delete_path(ckpt_segs + [s for s in rel_f.split("/") if s])
        except Exception:
            pass
    if changed:
        res = client.upload_bytes(
            ckpt_root_id,
            MANIFEST_NAME,
            json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            existing_id=manifest_id,
        )
        manifest_id = str(res.get("id") or manifest_id or "")
    return manifest_id


def action_push_ckpt(client: DriveV3Client, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """4-Pass Seqlock + Manifest 一致性断点推送（中途崩溃保旧代、同代重复提交幂等）。"""
    pool_root = str(cfg.get("pool_root") or "")
    user = str(cfg.get("user") or "")
    ckpt_remote_spec = str(cfg.get("ckpt_remote_spec") or "")
    src = Path(cfg.get("ckpt_src_dir") or "/content/work/checkpoints")
    snap = Path(cfg.get("snap_dir") or f"{src}._snap_{uuid.uuid4().hex[:6]}")
    max_tries = int(cfg.get("seqlock_tries") or 10)
    retry_delay = float(cfg.get("seqlock_delay") or 0.5)
    state_path = src / SYNC_STATE_FILE

    ckpt_segs = enforce_user_fence(ckpt_remote_spec, pool_root=pool_root, user=user, write=True)
    if not src.is_dir() or not any(p.name != SYNC_STATE_FILE for p in src.iterdir()):
        return {"marker": "CKPT_SYNC_EMPTY", "generation": "", "token": ""}

    write_sync_state(state_path, stage="pushing_ckpt", clock=client.clock)
    if snap.exists():
        shutil.rmtree(snap, ignore_errors=True)
    snap.mkdir(parents=True, exist_ok=True)
    try:
        # Pass 0：清理显式重置槽位（.purge_remote）
        purged_prefixes: List[str] = []
        for marker in sorted(src.rglob(".purge_remote")):
            rel = marker.parent.relative_to(src).as_posix()
            if rel and rel != ".":
                purged_prefixes.append(rel + "/")
                client.delete_path(ckpt_segs + [s for s in rel.split("/") if s])
            marker.unlink(missing_ok=True)

        # 构建稳定偶数代次硬链快照
        seq_val, sync_token, file_hashes = _build_ckpt_snapshot(
            src, snap, max_tries=max_tries, retry_delay=retry_delay, sleep=client.sleep,
        )
        gen_id = _compute_generation_id(snap, sync_token, file_hashes)

        ckpt_root_id = client.ensure_dir_path(ckpt_segs)
        prev_manifest, manifest_id = _load_remote_manifest(client, ckpt_root_id)

        # 若未触发重置且远端 manifest 已提交完全一致的同一代，则幂等确认并仅执行 Pass 3 裁剪
        if not purged_prefixes and _manifest_matches_snapshot(prev_manifest, gen_id, file_hashes):
            assert prev_manifest is not None
            manifest_id = _prune_remote_weights(client, src, ckpt_segs, ckpt_root_id, prev_manifest, manifest_id)
            write_sync_state(state_path, stage="ok", last_gen=gen_id, token=sync_token, err_kind="", clock=client.clock)
            return {"marker": "CKPT_SYNC_OK", "generation": gen_id, "token": sync_token, "idempotent": True}

        gens_root_id = client.ensure_folder(ckpt_root_id, GENERATIONS_DIR)
        gen_folder_id = client.ensure_folder(gens_root_id, gen_id)

        payload_pairs: List[Tuple[Path, str, str]] = []
        meta_pairs: List[Tuple[Path, str, str]] = []
        pair_to_rel: Dict[Tuple[str, str], str] = {}

        for rel_posix in sorted(file_hashes):
            fp = snap / rel_posix
            rel_parts = rel_posix.split("/")
            parent_id = gen_folder_id
            for seg in rel_parts[:-1]:
                parent_id = client.ensure_folder(parent_id, seg)
            client.list_children(parent_id, use_cache=True)
            fn = rel_parts[-1]
            pair_to_rel[(parent_id, fn)] = rel_posix
            if _is_ckpt_meta_rel(rel_posix):
                meta_pairs.append((fp, parent_id, fn))
            else:
                payload_pairs.append((fp, parent_id, fn))

        # Pass 1：先将载荷传至不可变 generation 目录并复核
        uploaded_payload = client.upload_files(payload_pairs)
        uploaded_meta = client.upload_files(meta_pairs)

        manifest_files: Dict[str, Dict[str, Any]] = {}
        all_uploaded = dict(uploaded_payload)
        all_uploaded.update(uploaded_meta)
        for key, rel_posix in pair_to_rel.items():
            res = all_uploaded.get(key)
            if not res or not res.get("id"):
                raise DriveSyncError(f"上传复核失败，缺少文件 ID：{rel_posix}", kind="manifest")
            local_md5, local_sz = file_hashes[rel_posix]
            if res.get("size") is not None and int(res["size"]) != local_sz:
                raise DriveSyncError(f"上传复核大小不一致：{rel_posix}", kind="manifest")
            rem_md5 = str(res.get("md5Checksum") or "").lower()
            if rem_md5 and rem_md5 != local_md5:
                raise DriveSyncError(f"上传复核 MD5 不一致：{rel_posix}", kind="manifest")
            manifest_files[rel_posix] = {
                "id": str(res["id"]),
                "size": local_sz,
                "md5": local_md5,
                "generation": gen_id,
            }

        # Pass 2：所有载荷与元信息均已落入不可变 generation 后，最后提交 _manifest.json 与 .sync_token
        new_manifest: Dict[str, Any] = {
            "version": 1,
            "generation": gen_id,
            "prev_generation": str(prev_manifest.get("generation") or "") if prev_manifest else "",
            "sync_token": sync_token,
            "seq": seq_val,
            "committed_at": round(float(client.clock()), 3),
            "files": manifest_files,
        }
        try:
            m_res = client.upload_bytes(
                ckpt_root_id,
                MANIFEST_NAME,
                json.dumps(new_manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                existing_id=manifest_id,
            )
            manifest_id = str(m_res.get("id") or manifest_id or "")
            if sync_token:
                client.upload_bytes(ckpt_root_id, ".sync_token", (sync_token + "\n").encode("utf-8"))
        except DriveSyncError as exc:
            raise DriveSyncError(str(exc), kind="manifest") from None

        # Pass 3：裁剪已完成或标记 .prune_ckpt 槽位的大权重
        _prune_remote_weights(client, src, ckpt_segs, ckpt_root_id, new_manifest, manifest_id)
        write_sync_state(state_path, stage="ok", last_gen=gen_id, token=sync_token, err_kind="", clock=client.clock)
        return {"marker": "CKPT_SYNC_OK", "generation": gen_id, "token": sync_token, "idempotent": False}
    except DriveSyncError as exc:
        write_sync_state(state_path, stage="error", err_kind=exc.kind, clock=client.clock)
        raise
    except Exception as exc:
        write_sync_state(state_path, stage="error", err_kind="other", clock=client.clock)
        raise DriveSyncError(client._redact(str(exc)), kind="other") from None
    finally:
        shutil.rmtree(snap, ignore_errors=True)


def action_push_out(client: DriveV3Client, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """汇总日志与输出产物上传，最后原子提交最终清单；清单失败绝不误报交付成功。"""
    pool_root = str(cfg.get("pool_root") or "")
    user = str(cfg.get("user") or "")
    allow_shared = bool(cfg.get("allow_shared_write", False))
    dest_remote_spec = str(cfg.get("dest_remote_spec") or "")
    base_dir = Path(cfg.get("base_dir") or "/content/work")
    out_dir = Path(cfg.get("out_dir")) if cfg.get("out_dir") else (base_dir / "output")
    log_file = Path(cfg.get("log_file")) if cfg.get("log_file") else (base_dir / "job.log")
    ckpt_dir = Path(cfg.get("ckpt_dir")) if cfg.get("ckpt_dir") else None
    state_path = (ckpt_dir / SYNC_STATE_FILE) if ckpt_dir else None

    dest_segs = enforce_user_fence(
        dest_remote_spec, pool_root=pool_root, user=user, write=True, allow_shared_write=allow_shared,
    )
    stage = base_dir / f"._drive_out_stage_{uuid.uuid4().hex[:6]}"
    write_sync_state(state_path, stage="pushing_out", final_ok=False, clock=client.clock)
    stage.mkdir(parents=True, exist_ok=True)
    try:
        if log_file.is_file():
            shutil.copy2(log_file, stage / log_file.name)
        if out_dir.is_dir() and any(out_dir.iterdir()):
            def _copy_link(src_s: str, dst_s: str) -> str:
                _link_or_copy(Path(src_s), Path(dst_s))
                return dst_s

            shutil.copytree(out_dir, stage / "output", copy_function=_copy_link, dirs_exist_ok=True)

        dest_root_id = client.ensure_dir_path(dest_segs)
        upload_pairs: List[Tuple[Path, str, str]] = []
        pair_to_rel: Dict[Tuple[str, str], Tuple[str, str, int]] = {}

        for root, _dirs, files in os.walk(stage):
            d = Path(root)
            rel_dir = d.relative_to(stage).as_posix()
            if not files:
                continue
            parent_id = dest_root_id
            if rel_dir and rel_dir != ".":
                for seg in rel_dir.split("/"):
                    parent_id = client.ensure_folder(parent_id, seg)
            client.list_children(parent_id, use_cache=True)
            for fn in sorted(files):
                fp = d / fn
                if fp.is_file():
                    rel_posix = fn if rel_dir in ("", ".") else f"{rel_dir}/{fn}"
                    md5_hex, sz = compute_file_md5_and_size(fp)
                    upload_pairs.append((fp, parent_id, fn))
                    pair_to_rel[(parent_id, fn)] = (rel_posix, md5_hex, sz)

        uploaded = client.upload_files(upload_pairs)
        files_meta: Dict[str, Dict[str, Any]] = {}
        for key, (rel_posix, md5_hex, sz) in pair_to_rel.items():
            res = uploaded.get(key)
            if not res or not res.get("id"):
                raise DriveSyncError(f"产物上传复核失败：{rel_posix}", kind="manifest")
            files_meta[rel_posix] = {"id": str(res["id"]), "size": sz, "md5": md5_hex}

        # 最后提交最终产物清单；失败必抛错且 final_ok=False
        out_manifest = {
            "version": 1,
            "complete": True,
            "committed_at": round(float(client.clock()), 3),
            "files": files_meta,
        }
        try:
            client.upload_bytes(
                dest_root_id,
                OUT_MANIFEST_NAME,
                json.dumps(out_manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            )
        except DriveSyncError as exc:
            raise DriveSyncError(f"提交最终产物清单失败：{exc}", kind="manifest") from None

        write_sync_state(state_path, stage="ok", err_kind="", final_ok=True, clock=client.clock)
        return {"marker": "SYNC_OUT_OK", "files": len(files_meta)}
    except DriveSyncError as exc:
        write_sync_state(state_path, stage="error", err_kind=exc.kind, final_ok=False, clock=client.clock)
        raise
    except Exception as exc:
        write_sync_state(state_path, stage="error", err_kind="other", final_ok=False, clock=client.clock)
        raise DriveSyncError(client._redact(str(exc)), kind="other") from None
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def run_action(payload: Dict[str, Any], *, opener: Optional[urllib.request.OpenerDirector] = None) -> Dict[str, Any]:
    """统一执行入口：令牌优先取内存环境变量 TOKEN_ENV_KEY，其次取 payload，执行完立即擦除。"""
    action = str(payload.get("action") or "").strip()
    token = (os.environ.pop(TOKEN_ENV_KEY, "") or str(payload.pop("access_token", "") or "")).strip()
    client = DriveV3Client(
        access_token=token,
        root_folder_id=str(payload.get("root_folder_id") or ""),
        team_drive=str(payload.get("team_drive") or ""),
        opener=opener,
        max_workers=int(payload.get("max_workers") or DEFAULT_WORKERS),
    )
    if action == "pull":
        return action_pull(client, payload)
    if action == "push_ckpt":
        return action_push_ckpt(client, payload)
    if action == "push_out":
        return action_push_out(client, payload)
    raise DriveSyncError(f"未知同步动作：{action!r}", kind="other")


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            raise DriveSyncError("输入载荷须为 JSON 对象", kind="other")
        res = run_action(payload)
        print(json.dumps({"ok": True, **res}, ensure_ascii=True))
        return 0
    except DriveSyncError as exc:
        print(json.dumps({"ok": False, "error": str(exc), "kind": exc.kind}, ensure_ascii=True))
        return 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": redact_secrets(str(exc)), "kind": "other"}, ensure_ascii=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
