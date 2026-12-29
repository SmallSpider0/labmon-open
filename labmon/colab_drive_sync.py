#!/usr/bin/env python3
"""独立零依赖纯 Python Google Drive REST API v3 同步与 4-Pass Seqlock 断点引擎（#1172）。

设计约束：
- 仅使用 Python 3.8+ 标准库，绝不导入 labmon 内部包，绝不打进 worker_zipapp；
- 按需懒下发至远端 VM `/tmp/labmon/drive_sync.py` 并做 SHA-256 内容校验缓存；
- 仅在内存中消费短寿命 OAuth2 `access_token`，日志与异常消息一律脱敏；
- 支持个人盘、Shared Drive（优先显式 root_folder_id）与 Drive 文件夹快捷方式（shortcutDetails.targetId）；
- 唯一 308 Range 解析、严格前进停滞上限、跨分块递增退避、非幂等创建对账防重名、MD5 流式下载校验；
- 不可变 generation（必含内容指纹、严禁原地覆盖已提交文件）、4-Pass Seqlock 严密快照、独立暂存恢复与物理权重回收；
- 单包独立暂存安全解压（os.path.commonpath 防穿越 + 恢复普通文件可执行位），不触碰 LABMON_SHARED 语义；
- 双层共享目录路径围栏（`<pool_root>/shared/{datasets,weights,envs}/` 与 `<pool_root>/users/<user>/...`），支持任意多位成员。
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import datetime
import hashlib
import http.client
import io
import json
import ntpath
import os
import random
import re
import shutil
import socket
import ssl
import sys
import tarfile
import tempfile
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
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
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
PUBLIC_PREPARE_S = 1200
FREE_RESERVE = 128 << 20
SYNC_STATE_FILE = ".sync_state.json"
TOKEN_ENV_KEY = "LABMON_DRIVE_ACCESS_TOKEN"
SYNC_HEARTBEAT = "__LABMON_SYNC_HB__"
INSTANCE_ENV_KEY = "LABMON_INSTANCE_ID"
ATTEMPT_ENV_KEY = "LABMON_ATTEMPT_ID"
MANAGED_TOP_DIRS = ("_colab_results", "_checkpoints", "checkpoints", "runs", GENERATIONS_DIR)

# 同步权限与用量展示独立，成员只看本池统计，未公开的分类只合计大小。
SHARED_ASSET_CATEGORIES = {
    "datasets": dict(sync=True, personal=True, pool=True, detail=True, member=True),
    "weights": dict(sync=True, personal=True, pool=True, detail=False, member=False),
    "envs": dict(sync=True, personal=True, pool=True, detail=False, member=False),
    "cache": dict(sync=False, personal=True, pool=True, detail=True, member=True),
    "tmp-transfer": dict(sync=False, personal=True, pool=False, detail=False, member=False),
}


def asset_categories(attr):
    return tuple(k for k, flags in SHARED_ASSET_CATEGORIES.items() if flags[attr])


SYNC_ASSETS = asset_categories("sync")
_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_REMOTE_PREFIX_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}:")
_TOKEN_GEN_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".tar", ".zip")

SleepFn = Callable[[float], None]
ClockFn = Callable[[], float]
TokenProvider = Callable[[bool], str]


# 本文件须能单独下发，不能导入 labmon.dist。本机打包也复用这里的路径规则。
def strip_win_long_prefix(raw: str) -> str:
    """还原盘符或 UNC 路径，供真实路径比较使用。"""
    if raw[:4] in ("\\\\?\\", "\\??\\"):
        if raw[4:8].upper() == "UNC\\":
            return "\\\\" + raw[8:]
        if raw[5:6] == ":":
            return raw[4:]
    return raw


def win_long_path(path: Path, *, win: Optional[bool] = None) -> Path:
    """在拼接临时文件名之前统一根路径。扩展路径要求绝对路径且不解析点段。"""
    if win is None:
        win = os.name == "nt"
    if not win:
        return path
    raw = strip_win_long_prefix(str(path).replace("/", "\\"))
    if os.name == "nt":
        raw = os.path.abspath(raw)
    raw = ntpath.normpath(raw)
    if raw.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + raw[2:])
    if raw[1:3] == ":\\":
        return Path("\\\\?\\" + raw)
    return Path(raw)


VM_ROOT = win_long_path(Path("/tmp/labmon"))


def _display_paths(text: str) -> str:
    """同时处理直接拼入的路径和 OSError 中经 repr 转义的路径。"""
    for slash in ("\\\\", "\\"):
        for prefix in (slash * 2 + "?" + slash, slash + "??" + slash):
            text = text.replace(prefix + "UNC" + slash, slash * 2).replace(prefix, "")
    return text


def _silent() -> None:
    pass


def _heartbeat(monotonic: ClockFn) -> Callable[[], None]:
    """每次 VM 同步独立节流。仅在有进展时发固定行，绝不输出文件信息。"""
    lock = threading.Lock()
    last = monotonic()

    def progress() -> None:
        nonlocal last
        with lock:
            now = monotonic()
            if now - last >= 15:
                print(SYNC_HEARTBEAT, flush=True)
                last = now

    return progress


class DriveSyncError(RuntimeError):
    """带错误分类、可重试标记与 Retry-After 的 Drive 同步异常。"""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "other",
        retryable: bool = False,
        retry_after: Optional[str] = None,
        status: Optional[int] = None,
    ) -> None:
        super().__init__(_display_paths(message))
        self.kind = kind
        self.retryable = retryable
        self.retry_after = retry_after
        self.status = status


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


def strip_remote_name(raw: str) -> str:
    """仅剥离路径起始处合法的 `remote:` 前缀，保留普通路径中带冒号的文件名（如 `pool/exp/12:30.ckpt`）。"""
    text = (raw or "").strip()
    m = _REMOTE_PREFIX_RE.match(text)
    if m:
        return text[m.end():]
    return text


def sanitize_rel_path(raw: str, *, allow_remote_prefix: bool = True) -> str:
    """规范化 Drive 相对路径，拒绝 `.`、`..` 与控制字符。"""
    text = strip_remote_name(raw) if allow_remote_prefix else (raw or "").strip()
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
    rel = sanitize_rel_path(remote_spec, allow_remote_prefix=True)
    return rel.split("/") if rel else []


def scan_pool_root(root: str, *, bound=False) -> str:
    """已核验的绑定可使用自定义根。个人统计子树不能与池根重叠。"""
    if root in ("labmon", "labmon_pool"):
        return root
    if root.startswith("labmon/"):
        return "" if root.split("/")[1] in (*asset_categories("personal"), "projects") else root
    return root if bound else ""


def strict_relative(value: str) -> str:
    """个人根以下的原始路径必须已规范，禁止先折叠再校验。"""
    if (not value or value.strip() != value or re.search(r"[:\\\x00-\x1f\x7f]", value)
            or any(x in ("", ".", "..") for x in value.split("/"))):
        raise DriveSyncError("请指定本人目录内的相对子目录", kind="fence")
    return sanitize_rel_path(value, allow_remote_prefix=False)


def managed_input_dir(value: str) -> str:
    """上传目标必须能原样用作清单的一项 drive=，none 仅作关闭开关。"""
    if value == "none" or re.search(r"[\s,]", value):
        raise DriveSyncError("托管输入目录不能含空白、逗号或使用保留字 none", kind="fence")
    return strict_relative(value)


def public_assets(items):
    """公共资源只认正式分类下的单层文件或目录，清单与 VM 共用。"""
    if not isinstance(items, list) or not 1 <= len(items) <= 32:
        raise DriveSyncError("public= 须声明 1 至 32 项资源", kind="fence")
    seen = set()
    for item in items:
        category, _, name = (item if isinstance(item, str) else "").partition("/")
        if (category not in SYNC_ASSETS or not _IDENT_RE.fullmatch(name)
                or name in ("none", "shared", "users", "cache", "tmp-transfer", *MANAGED_TOP_DIRS) or item in seen):
            raise DriveSyncError("public= 须为不重复的 分类/名称，分类限 " + "、".join(SYNC_ASSETS), kind="fence")
        seen.add(item)
    return items


def public_source(item):
    """列表与准备只接受目录和能按原格式下载的普通文件。"""
    mime = item.get("mimeType") or ""
    return mime == FOLDER_MIME or bool(mime and not mime.startswith("application/vnd.google-apps.") and "size" in item)


def permission_identity(permission_id):
    """仅对比账号标识摘要。"""
    return hashlib.sha256(permission_id.encode()).hexdigest() if valid_drive_id(permission_id) else ""


def valid_drive_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value))


def public_binding(config):
    """仅传递经体检的目录身份，不能将供给端本地配置发给成员或任务。"""
    if not isinstance(config, dict):
        raise DriveSyncError("缺少公共目录绑定", kind="binding_conflict")
    shared = config.get("shared_id")
    ids = config.get("shared_category_ids")
    if not isinstance(ids, dict) or set(ids) != set(SYNC_ASSETS):
        raise DriveSyncError("缺少公共分类绑定", kind="binding_conflict")
    values = [shared, *ids.values()]
    if (not all(valid_drive_id(v) for v in values)
            or len(set(values)) != len(values)):
        raise DriveSyncError("公共目录绑定无效", kind="binding_conflict")
    return dict(shared_id=shared, shared_category_ids=dict(ids))


def bind_public(client, parent, config, *, setup=False):
    """从池根定位公共区。成员只有公共目录权限，查询时直接从已绑定的公共 ID 开始。"""
    bound = public_binding(config) if not setup or "shared_id" in config or "shared_category_ids" in config else {}
    shared = (client.strict_folder(parent, "shared", bound=bound.get("shared_id", ""), create=setup)
              if parent else bound["shared_id"])
    categories = {name: client.strict_folder(shared, name, bound=bound.get("shared_category_ids", {}).get(name, ""),
                                              create=setup) for name in SYNC_ASSETS}
    return public_binding(dict(shared_id=shared, shared_category_ids=categories))


def remote_ckpt_dir(dest: str, job_id: int) -> str:
    """自动同步只认任务分区。重试沿用任务编号，绝不回退到项目旧断点。"""
    if type(job_id) is not int or job_id <= 0:
        raise DriveSyncError("自动同步缺少有效任务编号", kind="fence")
    return f"{dest}/checkpoints/{job_id}"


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
    - 个人隔离层：`<pool_root>/users/<user>/...`（标准推荐 `<pool_root>/users/<user>/projects/<proj>/...`）
    """
    segs = strip_remote_prefix(remote_spec)
    pr_raw = (pool_root or "").strip()
    u_raw = (user or "").strip()
    if write and (allow_shared_write or any(a == "shared" and b in SYNC_ASSETS for a, b in zip(segs, segs[1:]))):
        raise DriveSyncError("公共资源只允许通过 drive push --public 追加新版本", kind="fence")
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
    if not write and len(sub) >= 2 and sub[0] == "shared" and sub[1] in SYNC_ASSETS:
        return segs
    raise DriveSyncError(
        f"路径围栏拒绝访问：{remote_spec!r}（成员 {u} 仅允许访问 {pr_raw}/users/{u}/... 与只读 {pr_raw}/shared/...）",
        kind="fence",
    )


def compute_file_md5_and_size(path: Path, progress: Callable[[], None] = _silent) -> Tuple[str, int]:
    h = hashlib.md5()
    total = 0
    with open(win_long_path(path), "rb") as fp:
        while True:
            buf = fp.read(IO_BUF_BYTES)
            if not buf:
                break
            h.update(buf)
            total += len(buf)
            progress()
    return h.hexdigest(), total


def redact_secrets(text: str, secrets_seq: Iterable[str] = ()) -> str:
    """脱敏输出中的 Bearer 令牌与显式敏感串。"""
    out = _BEARER_RE.sub(r"\1<REDACTED>", text or "")
    for sec in secrets_seq:
        if sec and len(sec) >= 6 and sec in out:
            out = out.replace(sec, "<REDACTED>")
    return _display_paths(out)


def _is_retryable_http(code: int, body_text: str) -> bool:
    if code in (408, 429, 500, 502, 503, 504):
        return True
    if code == 403:
        low = (body_text or "").lower()
        if "storagequotaexceeded" in low:
            return False  # 存储空间耗尽需人工清理，不能按限流退避。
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


def parse_308_range(headers: Dict[str, str], total_size: int) -> Tuple[Optional[int], bool]:
    """唯一 HTTP 308 Range 解析函数（数据分块与偏移查询共用）。

    按 Google Drive 官方协议：
    - 缺失 Range 头表示服务端尚未确认收到任何字节 -> 返回 `(0, True)`，绝不推定整块成功；
    - 合法 `bytes=0-<last>` 且 `0 <= last < total_size` -> 返回 `(last + 1, True)`；
    - 非法格式或越界 -> 返回 `(None, False)`。
    """
    rng = (headers.get("range") or "").strip()
    if not rng:
        return 0, True
    m = re.fullmatch(r"bytes=0-(\d+)", rng)
    if not m:
        return None, False
    last_byte = int(m.group(1))
    if last_byte < 0 or last_byte >= total_size:
        return None, False
    return last_byte + 1, True


def _pick_preferred_item(items: Sequence[Dict[str, Any]], *, prefer_folder: bool = False) -> Optional[Dict[str, Any]]:
    """同名条目择优唯一实现（list_children 与 find_child 共用）。"""
    if not items:
        return None
    cands = list(items)
    if prefer_folder:
        folders = [f for f in cands if _effective_mime(f) == FOLDER_MIME]
        if folders:
            cands = folders
    cands.sort(key=lambda f: (_effective_mime(f) == FOLDER_MIME, str(f.get("modifiedTime") or ""), str(f.get("id") or "")), reverse=True)
    return cands[0]


def _effective_mime(item: Dict[str, Any]) -> str:
    mime = str(item.get("mimeType") or "")
    if mime == SHORTCUT_MIME:
        sd = item.get("shortcutDetails")
        if isinstance(sd, dict) and sd.get("targetMimeType"):
            return str(sd["targetMimeType"])
    return mime


def _resolve_shortcut(item: Dict[str, Any]) -> Dict[str, Any]:
    """若条目是 Google Drive 快捷方式，展开目标 targetId 与 targetMimeType。"""
    if str(item.get("mimeType") or "") != SHORTCUT_MIME:
        return item
    sd = item.get("shortcutDetails")
    if not isinstance(sd, dict) or not sd.get("targetId"):
        return item
    out = dict(item)
    out["id"] = str(sd["targetId"])
    if sd.get("targetMimeType"):
        out["mimeType"] = str(sd["targetMimeType"])
    return out


def _atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    path = win_long_path(path)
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
    committed_token: Optional[str] = None,
    run_id: Optional[str] = None,
    attempt_id: Optional[str] = None,
    err_kind: str = "",
    err_retryable: Optional[bool] = None,
    final_ok: Optional[bool] = None,
    final_token: Optional[str] = None,
    final_gen: Optional[str] = None,
    ckpt_err_kind: Optional[str] = None,
    prune_pending: Optional[bool] = None,
    receipt=None,
    clock: ClockFn = _utc_now,
) -> None:
    """原子更新 VM 本地同步状态文件（绝不写入任何令牌）。

    - 严禁未传 run_id 时继承旧实例的 run_id；
    - 任何非最终交付成功（pull / push_ckpt / error）一律将 final_ok 置 False、final_token 与 final_gen 清空；
    - ckpt_err_kind 记录未恢复的断点同步错误，仅在传 ckpt_err_kind=""（断点同步/恢复成功）时清除，push-out 不得抹除。
    """
    if state_path is None:
        return
    state_path = win_long_path(state_path)
    prev: Dict[str, Any] = {}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev = loaded
        except (OSError, ValueError):
            prev = {}
    eff_run_id = (run_id if run_id is not None else (os.environ.get(INSTANCE_ENV_KEY) or "")).strip()
    eff_aid = (attempt_id if attempt_id is not None else (os.environ.get(ATTEMPT_ENV_KEY) or "")).strip()
    if ckpt_err_kind is not None:
        eff_ckpt_err = ckpt_err_kind.strip()
    else:
        eff_ckpt_err = str(prev.get("ckpt_err_kind") or "").strip()
    doc: Dict[str, Any] = {
        "stage": stage,
        "last_gen": last_gen or str(prev.get("last_gen") or ""),
        "committed_token": committed_token if committed_token is not None else str(prev.get("committed_token") or ""),
        "run_id": eff_run_id,
        **({"attempt_id": eff_aid} if eff_aid else {}),
        "err_kind": err_kind,
        "ckpt_err_kind": eff_ckpt_err,
        "final_ok": bool(final_ok) if final_ok is not None else False,
        "final_token": (final_token or "").strip() if final_ok is True else "",
        "final_gen": (final_gen or "").strip() if final_ok is True else "",
        "updated_at": round(float(clock()), 3),
    }
    # 转述未恢复的断点错误时一并保留其重试属性，新的传输错误独立判定。
    if eff_ckpt_err:
        inherited = prev.get("ckpt_err_kind") == eff_ckpt_err and prev.get("ckpt_err_retryable") is True
        doc["ckpt_err_retryable"] = (err_retryable if ckpt_err_kind and err_retryable is not None else inherited)
    if stage == "error":
        doc["err_retryable"] = err_retryable if err_retryable is not None else bool(
            ckpt_err_kind and err_kind == eff_ckpt_err and doc.get("ckpt_err_retryable"))
    if receipt and final_ok:
        doc["receipt"] = receipt
    if prune_pending is not None:
        doc["prune_pending"] = bool(prune_pending)
    elif "prune_pending" in prev and stage not in ("ok",):
        doc["prune_pending"] = bool(prev["prune_pending"])
    try:
        _atomic_write_json(state_path, doc)
        if final_ok and json.loads(state_path.read_text(encoding="utf-8")) != doc:
            raise DriveSyncError("本代交付状态复核失败", kind="io")
    except OSError:
        if final_ok is True:
            raise DriveSyncError("最终交付标记写入失败", kind="other") from None


def _path_under(base_dir: Path, target_path: Path) -> bool:
    """基于 os.path.commonpath 的严格路径包含校验，防相对/符号链接穿越。"""
    base_real = strip_win_long_prefix(os.path.realpath(str(win_long_path(base_dir))))
    target_real = strip_win_long_prefix(os.path.realpath(str(win_long_path(target_path))))
    try:
        return os.path.commonpath([base_real, target_real]) == base_real
    except ValueError:
        return False


def _validate_archive_member_path(dest_dir: Path, member_name: str) -> Path:
    raw = (member_name or "").replace("\\", "/")
    if not raw or re.search(r"[\x00-\x1f\x7f]", raw) or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise DriveSyncError(f"归档成员包含非法绝对路径：{member_name!r}", kind="io")
    parts = [p for p in raw.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise DriveSyncError(f"归档成员包含目录穿越：{member_name!r}", kind="io")
    target = dest_dir.joinpath(*parts) if parts else dest_dir
    if not _path_under(dest_dir, target):
        raise DriveSyncError(f"归档成员越出目标目录：{member_name!r}", kind="io")
    return target


def _safe_file_mode(raw_mode: int) -> Optional[int]:
    """仅恢复安全普通文件权限（保留可执行位，剔除 setuid/setgid/sticky）。"""
    perm = raw_mode & 0o777
    if perm == 0:
        return None
    return perm


def _assert_safe_dest_path(dest_dir: Path, rel: Path, *, is_dir: bool = False) -> Path:
    """校验目标路径及所有祖先目录均不穿过符号链接且严格落在 dest_dir 内部，防已有目录 symlink 逃逸。"""
    parts = [p for p in rel.parts if p and p != "."]
    if any(p == ".." for p in parts):
        raise DriveSyncError(f"目标路径包含目录穿越：{rel}", kind="io")
    cur = dest_dir
    for idx, part in enumerate(parts):
        cur = cur / part
        is_last = idx == len(parts) - 1
        if cur.is_symlink():
            if not is_last or is_dir or not _path_under(dest_dir, cur):
                raise DriveSyncError(f"目标路径包含符号链接，拒绝越界写入：{cur}", kind="io")
    if not _path_under(dest_dir, cur.parent if parts else dest_dir):
        raise DriveSyncError(f"目标父目录越出目标根：{cur}", kind="io")
    if (is_dir or not cur.is_symlink()) and not _path_under(dest_dir, cur):
        raise DriveSyncError(f"目标路径越出目标根：{cur}", kind="io")
    return cur


def _merge_dir_into(stage_dir: Path, dest_dir: Path) -> None:
    """将独立暂存目录内容安全发布至 dest_dir：先全量校验目标路径防已有目录 symlink 逃逸，再执行写盘。"""
    stage_dir, dest_dir = win_long_path(stage_dir), win_long_path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    # 阶段 1：写盘前全量预检所有目标目录与目标文件，任何一处遇越界/目录 symlink 立即中止（零部分写入）
    for root, dirs, files in os.walk(stage_dir):
        rel = Path(root).relative_to(stage_dir)
        _assert_safe_dest_path(dest_dir, rel, is_dir=True)
        for dname in dirs:
            dp = Path(root) / dname
            _assert_safe_dest_path(dest_dir, rel / dname, is_dir=not dp.is_symlink())
        for fname in files:
            _assert_safe_dest_path(dest_dir, rel / fname, is_dir=False)
    # 阶段 2：校验全部通过后发布至 dest_dir
    for root, dirs, files in os.walk(stage_dir):
        rel = Path(root).relative_to(stage_dir)
        cur_dst = _assert_safe_dest_path(dest_dir, rel, is_dir=True)
        cur_dst.mkdir(parents=True, exist_ok=True)
        for dname in dirs:
            dp = Path(root) / dname
            if dp.is_symlink():
                dst_link = _assert_safe_dest_path(dest_dir, rel / dname, is_dir=False)
                if dst_link.exists() or dst_link.is_symlink():
                    dst_link.unlink()
                os.symlink(os.readlink(dp), dst_link)
        for fname in files:
            sp = Path(root) / fname
            dp = _assert_safe_dest_path(dest_dir, rel / fname, is_dir=False)
            if sp.is_symlink():
                if dp.exists() or dp.is_symlink():
                    dp.unlink()
                os.symlink(os.readlink(sp), dp)
            else:
                os.replace(sp, dp)


def _atomic_replace_dir(
    stage: Path,
    dest_dir: Path,
    *,
    preserve_names: Sequence[str] = (SYNC_STATE_FILE,),
) -> None:
    """保留原目录内指定状态文件后，将同级暂存目录 stage 可回滚原子切换至 dest_dir（唯一实现）。"""
    stage, dest_dir = win_long_path(stage), win_long_path(dest_dir)
    if dest_dir.is_dir():
        for pname in preserve_names:
            src_p = dest_dir / pname
            if src_p.is_file():
                shutil.copy2(src_p, stage / pname)
    backup = dest_dir.parent / f".{dest_dir.name}.bak_{uuid.uuid4().hex[:8]}"
    moved_old = False
    try:
        if dest_dir.exists():
            os.replace(dest_dir, backup)
            moved_old = True
        os.replace(stage, dest_dir)
    except OSError:
        if moved_old and backup.exists() and not dest_dir.exists():
            try:
                os.replace(backup, dest_dir)
            except OSError:
                pass
        raise
    if moved_old:
        shutil.rmtree(backup, ignore_errors=True)


def safe_extract_archive(archive_path: Path, dest_dir: Path, progress: Callable[[], None] = _silent) -> int:
    """在独立暂存目录完成全量核验与解压后再发布，严防路径/链接穿越并恢复普通文件可执行权限。"""
    archive_path, dest_dir = win_long_path(archive_path), win_long_path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    name_low = archive_path.name.lower()
    budget = min(4 << 30, shutil.disk_usage(dest_dir).free - FREE_RESERVE)
    seen = set()
    files = set()
    dirs = set()
    is_zip = name_low.endswith(".zip")
    if not is_zip and not name_low.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")):
        raise DriveSyncError("不支持的归档格式", kind="io")
    try:
        with tempfile.TemporaryDirectory(dir=dest_dir.parent) as tmp, (
            zipfile.ZipFile(archive_path) if is_zip else tarfile.open(archive_path, "r:*")
        ) as archive:
            stage = Path(tmp)
            entries = []
            total = 0
            for entry in (archive.infolist() if is_zip else archive):
                if is_zip:
                    path, directory, size = entry.orig_filename, entry.is_dir(), entry.file_size
                    mode = entry.external_attr >> 16
                    valid = (mode & 0o170000) in (0, 0o040000 if directory else 0o100000)
                else:
                    path, directory, size = entry.name, entry.isdir(), entry.size
                    mode, valid = entry.mode, directory or entry.isfile()
                target = _validate_archive_member_path(stage, path)
                total += size
                if (len(seen) >= 50000 or size < 0 or size > (2 << 30) or total > budget):
                    raise DriveSyncError("归档展开超出文件数、大小或可用空间限制", kind="io")
                if (not valid or target in seen or target in files or set(target.parents) & files
                        or not directory and (target == stage or target in dirs)):
                    raise DriveSyncError("归档存在链接、特殊文件、重名或路径冲突", kind="io")
                seen.add(target)
                dirs.update(target.parents)
                (dirs if directory else files).add(target)
                entries.append((entry, target, directory, size, mode))
            if not files:
                raise DriveSyncError("归档没有普通文件", kind="io")
            # ZipFile.open 与 TarFile.extractfile 均返回二进制流。
            open_binary = archive.open if is_zip else archive.extractfile
            for entry, target, directory, size, mode in entries:
                if directory:
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with open_binary(entry) as src, target.open("xb") as dst:
                    while True:
                        chunk = src.read(IO_BUF_BYTES)
                        if not chunk:
                            break
                        size -= len(chunk)
                        if size < 0:
                            raise DriveSyncError("归档成员实际长度超限", kind="io")
                        dst.write(chunk)
                        progress()
                    if size:
                        raise DriveSyncError("归档成员内容不完整", kind="io")
                if mode & 0o111:
                    target.chmod(_safe_file_mode(mode) or 0o755)
            _merge_dir_into(stage, dest_dir)
            return len(files)
    except (OSError, EOFError, zipfile.BadZipFile, tarfile.TarError, RuntimeError) as exc:
        if isinstance(exc, DriveSyncError):
            raise
        raise DriveSyncError("归档损坏或不可读取", kind="io") from None


class _UploadBody:
    """http.client 每次 sendall 返回后才取下一块，首次预读不算进展。"""

    def __init__(self, data: bytes, progress: Callable[[], None]) -> None:
        self._buf = io.BytesIO(data)
        self._size = len(data)
        self._progress = progress
        self._reported = 0

    def __len__(self) -> int:
        return self._size

    def read(self, n: int = -1) -> bytes:
        sent = self._buf.tell()
        if sent > self._reported:
            self._reported = sent
            self._progress()
        return self._buf.read(n)


class DriveV3Client:
    """线程安全的纯标准库 Google Drive REST API v3 客户端。"""

    def __init__(
        self,
        access_token: str = "",
        root_folder_id: str = "",
        team_drive: str = "",
        *,
        quota_project: str = "",
        strict_paths: bool = False,
        token_provider: Optional[TokenProvider] = None,
        opener: Any = None,
        timeout: int = DEFAULT_TIMEOUT_SEC,
        deadline: Optional[float] = None,
        managed: bool = False,
        progress: Callable[[], None] = _silent,
        max_workers: int = DEFAULT_WORKERS,
        multipart_max_bytes: int = MULTIPART_MAX_BYTES,
        resumable_chunk_bytes: int = RESUMABLE_CHUNK_BYTES,
        sleep: SleepFn = time.sleep,
        clock: ClockFn = _utc_now,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.quota_project = quota_project
        self.strict_paths = strict_paths
        self.reject_shortcuts = strict_paths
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
        # 同时配置 Shared Drive 与 root_folder_id 时优先使用显式子目录 root_folder_id
        self.root_id = (root_folder_id or "").strip() or self.team_drive or "root"
        self.opener = opener or _build_opener()
        # 每次同步独享客户端，绑定目录、清单核验和并发传输共用同一个单调截止时间。
        self.deadline = deadline
        self.progress = progress
        self.timeout = min(int(timeout), 20) if managed else int(timeout)
        self.stream_timeout = min(int(timeout), 90) if managed else int(timeout)
        self.max_retries = 1 if managed else MAX_RETRIES
        self.max_workers = max(1, int(max_workers))
        self.multipart_max_bytes = max(0, int(multipart_max_bytes))
        self.resumable_chunk_bytes = max(1, int(resumable_chunk_bytes))
        self.sleep = sleep
        self.clock = clock
        self._monotonic = monotonic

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
        if self.quota_project:
            hdrs["X-Goog-User-Project"] = self.quota_project
        if extra:
            hdrs.update(extra)
        return tok, hdrs

    def _redact(self, text: str) -> str:
        with self._token_lock:
            tokens = tuple(self._seen_tokens)
        return redact_secrets(text, tokens)

    def _effective_deadline(self, deadline: Optional[float]) -> Optional[float]:
        if deadline is None:
            return self.deadline
        return deadline if self.deadline is None else min(deadline, self.deadline)

    def _req_timeout(self, deadline: Optional[float] = None, *, stream=False) -> float:
        limit = float(self.stream_timeout if stream else self.timeout)
        deadline = self._effective_deadline(deadline)
        if deadline is None:
            return limit
        rem = float(deadline) - float(self._monotonic())
        if rem <= 0:
            raise DriveSyncError("Drive API 请求超出截止时间", kind="timeout", retryable=False)
        return min(limit, rem)

    def _sleep_before_retry(self, delay: float, deadline: Optional[float] = None) -> None:
        deadline = self._effective_deadline(deadline)
        if deadline is not None:
            rem = float(deadline) - float(self._monotonic())
            if rem <= 0 or delay >= rem:
                raise DriveSyncError("Drive API 重试超出截止时间", kind="timeout", retryable=False)
        self.sleep(delay)

    def _response_chunks(self, resp: Any, deadline: Optional[float] = None) -> Iterable[bytes]:
        # read1 有数据就返回，慢链路无需等满整个缓冲区。
        read = getattr(resp, "read1", resp.read) if self.progress is not _silent else resp.read
        while True:
            chunk = read(IO_BUF_BYTES)
            self._req_timeout(deadline)
            if not chunk:
                # HTTPResponse.read1 与整包 read() 不同，提前断流时不会自动报错。
                if getattr(resp, "length", None):
                    raise http.client.IncompleteRead(b"", resp.length)
                return
            self.progress()
            yield chunk

    def _request_raw(
        self,
        method: str,
        url: str,
        *,
        data: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        allow_codes: Sequence[int] = (200, 201, 204),
        retries: int = MAX_RETRIES,
        idempotent: Optional[bool] = None,
        deadline: Optional[float] = None,
    ) -> Tuple[int, Dict[str, str], bytes]:
        deadline = self._effective_deadline(deadline)
        retries = min(retries, self.max_retries)
        is_idemp = (method.upper() != "POST") if idempotent is None else bool(idempotent)
        eff_retries = (min(retries, 3) if self.strict_paths else retries) if is_idemp else 0
        last_err: Optional[Exception] = None
        refreshed_401 = False
        attempt = 0
        while True:
            used_tok, hdrs = self._auth_headers(headers)
            # 每次重试从头发送。可读对象必须显式给出长度，否则 urllib 会改用 chunked。
            payload: Any = data
            if data:
                hdrs["Content-Length"] = str(len(data))
                if self.progress is not _silent:
                    payload = _UploadBody(data, self.progress)
            req = urllib.request.Request(url, data=payload, headers=hdrs, method=method)
            try:
                req_timeout = self._req_timeout(deadline, stream=method == "PUT" and bool(data))
                with self.opener.open(req, timeout=req_timeout) as resp:
                    status = int(resp.getcode() or 200)
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    body = resp.read() if self.progress is _silent else b"".join(self._response_chunks(resp, deadline))
                    self._req_timeout(deadline)
                    if status in allow_codes:
                        if 200 <= status < 300:
                            self.progress()
                        return status, resp_headers, body
                    body_txt = body.decode("utf-8", errors="replace")[:500]
                    if status == 401 and not refreshed_401 and self._refresh_token_after_401(used_tok):
                        refreshed_401 = True
                        self._req_timeout(deadline)
                        continue
                    retryable = _is_retryable_http(status, body_txt)
                    ra = resp_headers.get("retry-after")
                    if retryable and attempt < eff_retries:
                        self._sleep_before_retry(_retry_delay(attempt, ra), deadline)
                        attempt += 1
                        continue
                    raise DriveSyncError(
                        self._redact(f"Drive API {method} HTTP {status}: {body_txt}"),
                        kind=_http_err_kind(status, body_txt),
                        retryable=retryable,
                        retry_after=ra,
                        status=status,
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
                self._req_timeout(deadline)
                if status in allow_codes:
                    return status, resp_headers, body
                body_txt = body.decode("utf-8", errors="replace")[:500]
                if status == 401 and not refreshed_401 and self._refresh_token_after_401(used_tok):
                    refreshed_401 = True
                    self._req_timeout(deadline)
                    continue
                retryable = _is_retryable_http(status, body_txt)
                ra = resp_headers.get("retry-after")
                if retryable and attempt < eff_retries:
                    self._sleep_before_retry(_retry_delay(attempt, ra), deadline)
                    attempt += 1
                    continue
                raise DriveSyncError(
                    self._redact(f"Drive API {method} HTTP {status}: {body_txt}"),
                    kind=_http_err_kind(status, body_txt),
                    retryable=retryable,
                    retry_after=ra,
                    status=status,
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
                if deadline is not None and float(self._monotonic()) >= float(deadline):
                    raise DriveSyncError(
                        self._redact(f"Drive API {method} 请求超时: {exc}"),
                        kind="timeout",
                        retryable=False,
                    ) from None
                if attempt < eff_retries:
                    self._sleep_before_retry(_retry_delay(attempt), deadline)
                    attempt += 1
                    continue
                raise DriveSyncError(
                    self._redact(f"Drive API {method} 网络异常: {exc}"),
                    kind="network",
                    retryable=True,
                ) from None
        raise DriveSyncError(self._redact(f"Drive API {method} 重试耗尽: {last_err}"), kind="network", retryable=True)

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        payload: Optional[Dict[str, Any]] = None,
        allow_codes: Sequence[int] = (200, 201),
        idempotent: Optional[bool] = None,
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        data = None
        headers: Dict[str, str] = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=UTF-8"
        _, _, body = self._request_raw(
            method, url, data=data, headers=headers, allow_codes=allow_codes, idempotent=idempotent, deadline=deadline,
        )
        return json.loads(body.decode("utf-8")) if body else {}

    def _list_params(self, q: str, page_token: str = "") -> Dict[str, str]:
        params = {
            "q": q,
            "fields": "nextPageToken,files(id,name,mimeType,size,md5Checksum,modifiedTime,shortcutDetails(targetId,targetMimeType))",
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

    def _list_all_query(self, q: str, *, deadline: Optional[float] = None) -> List[Dict[str, Any]]:
        all_items: List[Dict[str, Any]] = []
        page_token = ""
        while True:
            self._req_timeout(deadline)
            qs = urllib.parse.urlencode(self._list_params(q, page_token))
            data = self._request_json("GET", f"{DRIVE_API_BASE}/files?{qs}", deadline=deadline)
            for item in data.get("files") or []:
                if self.reject_shortcuts and item.get("mimeType") == SHORTCUT_MIME:
                    raise DriveSyncError("拒绝沿快捷方式越出目录", kind="binding_conflict")
                all_items.append(item)
            if deadline is not None and float(self._monotonic()) >= float(deadline):
                raise DriveSyncError("Drive API 列表分页超出截止时间", kind="timeout", retryable=False)
            page_token = str(data.get("nextPageToken") or "")
            if not page_token:
                break
        return all_items

    def list_children_raw(self, parent_id: str, *, deadline: Optional[float] = None,
                          names: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        """保留同名条目。传入白名单时由 Drive 端按父目录和名称筛选。"""
        q = f"'{_q_escape(parent_id)}' in parents and trashed = false"
        if names is not None:
            if not names:
                return []
            q += " and (" + " or ".join(f"name = '{_q_escape(name)}'" for name in names) + ")"
        return self._list_all_query(q, deadline=deadline)

    def list_children(self, parent_id: str, *, use_cache: bool = True) -> Dict[str, Dict[str, Any]]:
        """列出目录直接非回收站子项，按名称去重（共用唯一择优规则）。"""
        if use_cache:
            with self._lock:
                cached = self._children_cache.get(parent_id)
                if cached is not None:
                    return dict(cached)

        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for item in self.list_children_raw(parent_id):
            name = str(item.get("name") or "")
            if name:
                grouped.setdefault(name, []).append(item)

        by_name: Dict[str, Dict[str, Any]] = {}
        for name, group in grouped.items():
            if self.strict_paths and (len(group) != 1 or "/" in name or strict_relative(name) != name):
                raise DriveSyncError("个人目录中存在重名或非法文件名", kind="binding_conflict")
            chosen = _pick_preferred_item(group, prefer_folder=False)
            if chosen is not None:
                by_name[name] = chosen

        with self._lock:
            self._children_cache[parent_id] = dict(by_name)
            for name, item in by_name.items():
                resolved = _resolve_shortcut(item)
                if resolved.get("mimeType") == FOLDER_MIME and resolved.get("id"):
                    self._folder_id_cache[(parent_id, name)] = str(resolved["id"])
        return by_name

    def find_child(
        self,
        parent_id: str,
        name: str,
        *,
        prefer_folder: bool = False,
        use_cache: bool = True,
        deadline: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        if use_cache:
            with self._lock:
                cached = self._children_cache.get(parent_id)
                if cached is not None and name in cached:
                    return cached[name]
                if prefer_folder and (parent_id, name) in self._folder_id_cache:
                    return {"id": self._folder_id_cache[(parent_id, name)], "name": name, "mimeType": FOLDER_MIME}

        files = self.list_children_raw(parent_id, names=[name], deadline=deadline)
        if self.strict_paths and len(files) > 1:
            raise DriveSyncError("同名文件或目录无法消歧", kind="binding_conflict")
        chosen = _pick_preferred_item(files, prefer_folder=prefer_folder)
        if chosen and chosen.get("id"):
            resolved = _resolve_shortcut(chosen)
            with self._lock:
                if resolved.get("mimeType") == FOLDER_MIME and resolved.get("id"):
                    self._folder_id_cache[(parent_id, name)] = str(resolved["id"])
                if parent_id in self._children_cache:
                    self._children_cache[parent_id][name] = chosen
        return chosen

    def get_folder_capabilities(self, fid: str, *, require_trashed: bool = False) -> Dict[str, Any]:
        query = urllib.parse.urlencode(dict(supportsAllDrives="true",
            fields="id,name,parents,mimeType,trashed,webViewLink,capabilities(canAddChildren,canShare)"))
        data = self._request_json("GET", f"{DRIVE_API_BASE}/files/{urllib.parse.quote(fid, safe='')}?{query}")
        if data.get("mimeType") != FOLDER_MIME or data.get("trashed", False) is not require_trashed or data.get("id") != fid:
            raise DriveSyncError("目录绑定失效", kind="binding_conflict")
        return data

    def strict_folder(self, parent: str, name: str, *, bound: str = "", fresh=False, create=True,
                      allow_missing_bound=False, on_created: Optional[Callable[[str], None]] = None) -> str:
        """只查直接子目录，拒绝重名和快捷方式。撤权可在已绑定目录无同名项时取空串，按原 ID 核验。"""
        q = f"'{_q_escape(parent)}' in parents and name = '{_q_escape(name)}' and trashed = false"
        created = ""
        creates = min(3, self.max_retries + 1)
        for attempt in range(creates + 1):
            items = self._list_all_query(q)
            if items:
                fid = str(items[0]["id"])
                if (len(items) != 1 or items[0]["mimeType"] != FOLDER_MIME or (bound and fid != bound)
                        or (fresh and fid != created) or (created and fid != created)):
                    raise DriveSyncError("目录绑定冲突", kind="binding_conflict")
                return fid
            if bound and allow_missing_bound and not create:
                return ""
            if bound or not create or created or attempt == creates:
                raise DriveSyncError("无法确认原目录", kind="binding_conflict")
            try:
                obj = self._request_json("POST", DRIVE_API_BASE + "/files?supportsAllDrives=true&fields=id",
                                         payload=dict(name=name, mimeType=FOLDER_MIME, parents=[parent]))
                created = obj["id"]
                if on_created:
                    on_created(created)
            except DriveSyncError as exc:
                if not exc.retryable:
                    raise
                self._sleep_before_retry(_retry_delay(attempt, exc.retry_after))
        raise DriveSyncError("目录创建未确认", kind="network")

    @staticmethod
    def _acl_url(fid: str) -> str:
        return f"{DRIVE_API_BASE}/files/{urllib.parse.quote(fid, safe='')}/permissions"

    def list_permissions(self, folder_id: str) -> List[Dict[str, Any]]:
        params = dict(supportsAllDrives="true", pageSize="100",
                      fields="nextPageToken,permissions(id,type,role,emailAddress,deleted,permissionDetails(inherited,role))")
        out = []
        while True:
            data = self._request_json("GET", self._acl_url(folder_id)+"?"+urllib.parse.urlencode(params))
            out.extend(p for p in data.get("permissions", []) if not p.get("deleted"))
            if not data.get("nextPageToken"):
                return out
            params["pageToken"] = data["nextPageToken"]

    @staticmethod
    def _recipient(rows, email, permission_id=None):
        matches = [p for p in rows if (p.get("emailAddress") or "").casefold() == email.casefold()
                   or (permission_id and p["id"] == permission_id)]
        if not matches:
            return None
        p = matches[0]
        if (len(matches) != 1 or p.get("type") != "user" or (permission_id and p["id"] != permission_id)
                or (p.get("emailAddress") or "").casefold() != email.casefold()
                or any(d.get("inherited") for d in p.get("permissionDetails", []))):
            raise DriveSyncError("权限来源或身份冲突", kind="permission_conflict")
        return p

    def ensure_user_permission(self, folder_id, email, *, role="writer", started=False, before_create=None, reconcile_only=False):
        """不确定写入先查实际权限，已存在的外部写权限不接管。"""
        if role not in ("writer", "reader"):
            raise DriveSyncError("不支持的共享角色", kind="permission_conflict")
        expected = None
        for attempt in range(5):
            rows = self.list_permissions(folder_id)
            if role == "reader":
                self.check_reader(rows, email)
            existing = self._recipient(rows, email, expected)
            if existing:
                if existing["role"] != role:
                    raise DriveSyncError("已存在其他角色", kind="permission_conflict")
                return dict(permission_id=existing["id"], managed_permission=started)
            if reconcile_only:
                return dict(absent=True)
            if attempt == 4 or expected:
                raise DriveSyncError("无法确认授权结果", kind="network", retryable=True)
            if not started and before_create:
                before_create()
            started = True
            try:
                created = self._request_json("POST", self._acl_url(folder_id)+"?supportsAllDrives=true&fields=id",
                                             payload=dict(type="user", role=role, emailAddress=email))
                expected = created["id"]
            except DriveSyncError as exc:
                if not exc.retryable or attempt == 3:
                    raise
                self._sleep_before_retry(_retry_delay(attempt, exc.retry_after))
        raise DriveSyncError("授权未确认", kind="network")

    @staticmethod
    def check_reader(rows, email, *, all_nonowners=False):
        for p in rows:
            if (all_nonowners and p.get("role") != "owner" or p.get("type") in ("anyone", "group", "domain") or
                    email and (p.get("emailAddress") or "").casefold() == email.casefold()):
                if p.get("role") != "reader" or any(d.get("role", "reader") != "reader" for d in p.get("permissionDetails", [])):
                    raise DriveSyncError("存在外部权限，无法确认公共区只读", kind="permission_conflict")

    def remove_user_permission(self, folder_id, permission_id, *, email, managed, role="writer"):
        rows = self.list_permissions(folder_id)
        target = self._recipient(rows, email, permission_id)
        if target and managed:
            if role not in ("writer", "reader") or target["role"] != role:
                raise DriveSyncError("权限已被外部修改", kind="permission_conflict")
            url = self._acl_url(folder_id)+"/"+urllib.parse.quote(target["id"], safe="")+"?supportsAllDrives=true"
            self._request_raw("DELETE", url, allow_codes=(204, 404))
            rows = self.list_permissions(folder_id)
            if self._recipient(rows, email, permission_id):
                raise DriveSyncError("撤权未确认", kind="network", retryable=True)
        return dict(external_access=any(p.get("type") in ("anyone", "group", "domain")
                                        or (p.get("emailAddress") or "").casefold() == email.casefold() for p in rows))

    def ensure_folder(self, parent_id: str, name: str) -> str:
        """创建或复用目录：非幂等 POST 遇网络/5xx 回包丢失时先对账再重试，防重复建同名目录。"""
        with self._lock:
            cached = self._folder_id_cache.get((parent_id, name))
            if cached:
                return cached
            if self.strict_paths:
                fid = self.strict_folder(parent_id, name)
                self._folder_id_cache[(parent_id, name)] = fid
                self._children_cache.pop(parent_id, None)
                return fid
            existing = self.find_child(parent_id, name, prefer_folder=True)
            if existing:
                resolved = _resolve_shortcut(existing)
                if resolved.get("mimeType") == FOLDER_MIME and resolved.get("id"):
                    fid = str(resolved["id"])
                    self._folder_id_cache[(parent_id, name)] = fid
                    return fid
            qs = urllib.parse.urlencode({"supportsAllDrives": "true", "fields": "id,name,mimeType"})
            url = f"{DRIVE_API_BASE}/files?{qs}"
            for attempt in range(self.max_retries + 1):
                try:
                    created = self._request_json(
                        "POST",
                        url,
                        payload={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
                        idempotent=False,
                    )
                    fid = str(created["id"])
                    self._folder_id_cache[(parent_id, name)] = fid
                    if parent_id in self._children_cache:
                        self._children_cache[parent_id][name] = created
                    return fid
                except DriveSyncError as exc:
                    if not exc.retryable or attempt >= self.max_retries:
                        raise
                    self._sleep_before_retry(_retry_delay(attempt, exc.retry_after))
                    reconciled = self.find_child(parent_id, name, prefer_folder=True, use_cache=False)
                    if reconciled:
                        res = _resolve_shortcut(reconciled)
                        if res.get("mimeType") == FOLDER_MIME and res.get("id"):
                            fid = str(res["id"])
                            self._folder_id_cache[(parent_id, name)] = fid
                            return fid
            raise DriveSyncError(f"创建目录失败：{name}", kind="network")

    def resolve_path(
        self,
        segments: Sequence[str],
        *,
        use_cache: bool = True,
        deadline: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        if not segments:
            return {"id": self.root_id, "name": "", "mimeType": FOLDER_MIME}
        cur_id = self.root_id
        cur_item: Optional[Dict[str, Any]] = None
        for idx, seg in enumerate(segments):
            is_last = idx == len(segments) - 1
            raw_item = self.find_child(cur_id, seg, prefer_folder=not is_last, use_cache=use_cache, deadline=deadline)
            if not raw_item or not raw_item.get("id"):
                return None
            cur_item = _resolve_shortcut(raw_item)
            if not is_last and cur_item.get("mimeType") != FOLDER_MIME:
                if self.strict_paths:
                    raise DriveSyncError("路径中的目录被文件占用", kind="binding_conflict")
                return None
            cur_id = str(cur_item["id"])
        return cur_item

    def ensure_dir_path(self, segments: Sequence[str]) -> str:
        cur_id = self.root_id
        for seg in segments:
            cur_id = self.ensure_folder(cur_id, seg)
        return cur_id

    def delete_item(self, file_id: str, parent_id: Optional[str] = None, name: Optional[str] = None) -> None:
        """删除条目：先按常规退避重试限流 403；仅对非限流权限 403 降级移入回收站。"""
        qs = urllib.parse.urlencode({"supportsAllDrives": "true"})
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id, safe='')}?{qs}"
        try:
            self._request_raw("DELETE", url, allow_codes=(200, 204, 404))
        except DriveSyncError as exc:
            if exc.status == 403 and not exc.retryable:
                self._request_json("PATCH", url, payload={"trashed": True}, allow_codes=(200, 204, 404))
            else:
                raise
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

    def get_file_meta(self, file_id: str) -> Dict[str, Any]:
        """按 ID 复核归属、位置及上传回包缺失的校验字段。"""
        qs = urllib.parse.urlencode({"supportsAllDrives": "true", "fields": "id,name,mimeType,size,md5Checksum,modifiedTime,parents,ownedByMe,trashed"})
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id, safe='')}?{qs}"
        return self._request_json("GET", url)

    def get_about_quota(self) -> Dict[str, Any]:
        """纯 Python Drive v3 读取账号存储配额与身份（GET /about?fields=storageQuota,user(permissionId)）。"""
        qs = urllib.parse.urlencode({"fields": "storageQuota,user(permissionId)"})
        return self._request_json("GET", f"{DRIVE_API_BASE}/about?{qs}")

    def empty_trash(self) -> None:
        """纯 Python Drive v3 清空个人 Google Drive 回收站（DELETE /files/trash）。"""
        self._request_raw("DELETE", f"{DRIVE_API_BASE}/files/trash", allow_codes=(200, 204), idempotent=True)

    def list_dir_entries(self, segments: Sequence[str] = (), *, folder_id=None) -> List[Dict[str, Any]]:
        """列出指定相对路径下的直接子项（目录排前、名称升序，供 `labmon colab drive ls` 复用）。"""
        public = folder_id is not None
        if segments:
            target = self.resolve_path(segments, use_cache=False)
            if not target or not target.get("id"):
                raise DriveSyncError(f"Drive 目录不存在：{'/'.join(segments)}", kind="io")
            if target.get("mimeType") != FOLDER_MIME:
                sz = int(target["size"]) if target.get("size") is not None else 0
                return [{
                    "name": str(target.get("name") or segments[-1]),
                    "id": str(target["id"]),
                    "is_dir": False,
                    "size": sz,
                    "modified_time": str(target.get("modifiedTime") or ""),
                }]
            folder_id = str(target["id"])
        else:
            folder_id = folder_id or self.root_id
        rows: List[Dict[str, Any]] = []
        for name, item in self.list_children(folder_id, use_cache=False).items():
            resolved = _resolve_shortcut(item)
            is_dir = resolved.get("mimeType") == FOLDER_MIME
            if public and not public_source(resolved):
                continue
            sz_raw = resolved.get("size")
            try:
                sz = int(sz_raw) if sz_raw is not None and not is_dir else 0
            except (TypeError, ValueError):
                sz = 0
            rows.append({
                "name": name,
                "id": str(resolved.get("id") or ""),
                "is_dir": is_dir,
                "size": max(0, sz),
                "modified_time": str(item.get("modifiedTime") or ""),
            })
        rows.sort(key=lambda r: (not r["is_dir"], r["name"].lower(), r["name"]))
        return rows

    def scan_root_id(self, segments: Sequence[str], *, deadline: float, parent: str = "") -> str:
        """扫描只接受唯一真实目录，缓存和遍历共用同一次解析结果。"""
        target = parent or self.root_id
        for name in segments:
            rows = self.list_children_raw(target, names=[name], deadline=deadline)
            if not rows:
                return ""
            if len(rows) != 1 or rows[0].get("mimeType") != FOLDER_MIME or not rows[0].get("id"):
                raise DriveSyncError("扫描根目录不唯一或不是目录", kind="not_dir")
            target = str(rows[0]["id"])
        return target

    def _list_subtree_bfs(
        self,
        start_id: str,
        *,
        max_entries: int,
        deadline: float,
        names_for: Optional[Callable[[str], Optional[Sequence[str]]]],
    ) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        out: List[Dict[str, Any]] = []
        queue: List[Tuple[str, str]] = [(start_id, "")]
        seen_dirs: Set[str] = {start_id}
        while queue:
            if float(self._monotonic()) >= deadline:
                return None, "timeout"
            cur_id, prefix = queue.pop(0)
            try:
                names = names_for(prefix) if names_for else None
                children = self.list_children_raw(cur_id, deadline=deadline, names=names)
            except DriveSyncError as exc:
                if exc.kind == "timeout" or float(self._monotonic()) >= deadline:
                    return None, "timeout"
                return None, "error"
            if float(self._monotonic()) >= deadline:
                return None, "timeout"
            for item in children:
                name = str(item.get("name") or "")
                is_dir = item.get("mimeType") == FOLDER_MIME
                if item.get("mimeType") == SHORTCUT_MIME or (names is not None and (not is_dir or name not in names)):
                    continue
                # Drive 允许名称包含分隔符。只替换展示段，实际下钻始终按 ID。
                if not name or "/" in name or "\\" in name or name in (".", ".."):
                    name = "其他"
                rel = f"{prefix}/{name}" if prefix else name
                raw_sz = item.get("size")
                try:
                    sz = int(raw_sz) if raw_sz is not None and not is_dir else 0
                except (TypeError, ValueError):
                    sz = 0
                out.append({"Path": rel, "ID": item.get("id"), "Size": sz, "IsDir": is_dir})
                if len(out) > max_entries:
                    return None, "too_large"
                cid = str(item.get("id") or "")
                if is_dir and cid and cid not in seen_dirs:
                    seen_dirs.add(cid)
                    queue.append((cid, rel))
        if float(self._monotonic()) >= deadline:
            return None, "timeout"
        return out, None

    def list_tree_entries(
        self,
        root_segments: Sequence[str] = (),
        *,
        max_entries: int = 100000,
        timeout_s: float = 30.0,
        names_for: Optional[Callable[[str], Optional[Sequence[str]]]] = None,
        start_id: Optional[str] = None,
    ) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        """按名称逐级定位，只遍历指定子树，不跟随快捷方式或枚举个人盘根目录。"""
        deadline = float(self._monotonic()) + max(0.001, float(timeout_s))
        if not root_segments and start_id is None and self.root_id == "root":
            return None, "missing_root"
        try:
            target = self.scan_root_id(root_segments, deadline=deadline) if start_id is None else start_id
        except DriveSyncError as exc:
            if exc.kind == "timeout" or float(self._monotonic()) >= deadline:
                return None, "timeout"
            return None, "not_dir" if exc.kind == "not_dir" else "error"
        if not target:
            return None, "not_found"
        return self._list_subtree_bfs(target, max_entries=max_entries, deadline=deadline, names_for=names_for)

    def download_bytes(self, file_id: str) -> bytes:
        qs = urllib.parse.urlencode({"alt": "media", "supportsAllDrives": "true", "acknowledgeAbuse": "true"})
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id, safe='')}?{qs}"
        _, _, body = self._request_raw("GET", url, allow_codes=(200,))
        return body

    def download_file(self, item: Dict[str, Any], dest_path: Path) -> None:
        """下载文件：流式同步计算 MD5 与长度，双重校验通过后才 os.replace 发布。"""
        dest_path = win_long_path(dest_path)
        resolved = _resolve_shortcut(item)
        file_id = str(resolved["id"])
        remote_size = int(resolved["size"]) if resolved.get("size") is not None else None
        remote_md5 = str(resolved.get("md5Checksum") or "").lower()

        if dest_path.is_file():
            try:
                local_size = dest_path.stat().st_size
                if remote_size is not None and local_size == remote_size:
                    if not remote_md5:
                        return
                    local_md5, _ = compute_file_md5_and_size(dest_path, self.progress)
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
                h_md5 = hashlib.md5()
                limit = self._req_timeout(stream=bool(remote_size and remote_size > self.multipart_max_bytes))
                with self.opener.open(req, timeout=limit) as resp, open(tmp_path, "wb") as out_fp:
                    for chunk in self._response_chunks(resp):
                        out_fp.write(chunk)
                        h_md5.update(chunk)
                        written += len(chunk)
                if remote_size is not None and written != remote_size:
                    raise DriveSyncError(
                        f"下载字节不完整（{dest_path.name}）：收到 {written}，预期 {remote_size}",
                        kind="network",
                        retryable=True,
                    )
                if remote_md5 and h_md5.hexdigest() != remote_md5:
                    raise DriveSyncError(
                        f"下载 MD5 校验失败（{dest_path.name}）：实际 {h_md5.hexdigest()} != 预期 {remote_md5}",
                        kind="manifest",
                        retryable=False,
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
                if _is_retryable_http(status, body_txt) and attempt < self.max_retries:
                    self._sleep_before_retry(_retry_delay(attempt, resp_headers.get("retry-after")))
                    attempt += 1
                    continue
                raise DriveSyncError(
                    self._redact(f"Drive 下载 HTTP {status} ({dest_path.name}): {body_txt}"),
                    kind=_http_err_kind(status, body_txt),
                    retryable=_is_retryable_http(status, body_txt),
                    status=status,
                ) from None
            except DriveSyncError as exc:
                tmp_path.unlink(missing_ok=True)
                if exc.retryable and attempt < self.max_retries:
                    last_err = exc
                    self._sleep_before_retry(_retry_delay(attempt, exc.retry_after))
                    attempt += 1
                    continue
                raise
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                ssl.SSLError,
                TimeoutError,
                socket.timeout,
                OSError,
            ) as exc:
                tmp_path.unlink(missing_ok=True)
                if isinstance(exc, (FileNotFoundError, NotADirectoryError)) and exc.filename in (str(tmp_path), str(dest_path)):
                    raise DriveSyncError(f"下载目标路径不可用：{dest_path}", kind="io") from None
                last_err = exc
                if attempt < self.max_retries:
                    self._sleep_before_retry(_retry_delay(attempt))
                    attempt += 1
                    continue
                raise DriveSyncError(
                    self._redact(f"Drive 下载失败 ({dest_path.name}): {exc}"),
                    kind="network",
                    retryable=True,
                ) from None
        raise DriveSyncError(self._redact(f"Drive 下载失败 ({dest_path.name}): {last_err}"), kind="network")

    def download_tree(
        self,
        folder_id: str,
        dest_dir: Path,
        *,
        exclude_top_dirs: Sequence[str] = (),
        exclude_rel_prefixes: Sequence[str] = (),
        exclude_file_fn: Optional[Callable[[str], bool]] = None,
        reserve=None,
    ) -> List[Path]:
        """递归下载目录下全部二进制文件到 dest_dir，返回已下载文件路径列表。"""
        dest_dir = win_long_path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        excl_top = set(exclude_top_dirs)
        excl_prefixes = tuple(p.strip("/") for p in exclude_rel_prefixes if p.strip("/"))
        tasks: List[Tuple[Dict[str, Any], Path]] = []

        def _is_excluded_rel(rel: str) -> bool:
            for pref in excl_prefixes:
                if rel == pref or rel.startswith(pref + "/"):
                    return True
            return False

        def _walk(fid: str, local_dir: Path, depth: int, rel_prefix: str, visited: Set[str]) -> None:
            children = self.list_children(fid, use_cache=False)
            for name, raw_item in sorted(children.items()):
                item = _resolve_shortcut(raw_item)
                mime = str(item.get("mimeType") or "")
                rel = f"{rel_prefix}/{name}" if rel_prefix else name
                if _is_excluded_rel(rel):
                    continue
                if mime == FOLDER_MIME:
                    if depth == 0 and name in excl_top:
                        continue
                    cid = str(item.get("id") or "")
                    if not cid or cid in visited:
                        continue
                    sub_dir = _assert_safe_dest_path(dest_dir, Path(rel), is_dir=True)
                    sub_dir.mkdir(parents=True, exist_ok=True)
                    _walk(cid, sub_dir, depth + 1, rel, visited | {cid})
                elif mime.startswith("application/vnd.google-apps."):
                    if reserve:
                        raise DriveSyncError("公共目录含不支持下载的云端文件", kind="binding_conflict")
                    continue
                else:
                    if exclude_file_fn and exclude_file_fn(rel):
                        continue
                    target = _validate_archive_member_path(dest_dir, rel)
                    _assert_safe_dest_path(dest_dir, Path(rel), is_dir=False)
                    tasks.append((item, target))

        _walk(folder_id, dest_dir, 0, "", {folder_id})
        if reserve:
            reserve(sum(int(item["size"]) for item, _ in tasks))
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
        *, create_only=False,
    ) -> Dict[str, Any]:
        """multipart 上传：非幂等 POST 遇回包丢失先对账远端再决定是否重试，绝不制造重名文件。"""
        expected_md5 = hashlib.md5(file_bytes).hexdigest()
        expected_size = len(file_bytes)
        qs = urllib.parse.urlencode({
            "uploadType": "multipart",
            "supportsAllDrives": "true",
            "fields": "id,name,mimeType,size,md5Checksum,modifiedTime",
        })
        cur_eid = existing_id
        for attempt in range(self.max_retries + 1):
            boundary = f"labmon_{uuid.uuid4().hex}"
            meta = {} if cur_eid else {"name": name, "parents": [parent_id]}
            meta_bytes = json.dumps(meta, ensure_ascii=False).encode("utf-8")
            body = (
                f"--{boundary}\r\n"
                "Content-Type: application/json; charset=UTF-8\r\n\r\n"
            ).encode("utf-8") + meta_bytes + (
                f"\r\n--{boundary}\r\n"
                "Content-Type: application/octet-stream\r\n\r\n"
            ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
            if cur_eid:
                method = "PATCH"
                url = f"{DRIVE_UPLOAD_BASE}/files/{urllib.parse.quote(cur_eid, safe='')}?{qs}"
            else:
                method = "POST"
                url = f"{DRIVE_UPLOAD_BASE}/files?{qs}"
            try:
                _, _, resp_body = self._request_raw(
                    method,
                    url,
                    data=body,
                    headers={
                        "Content-Type": f"multipart/related; boundary={boundary}",
                    },
                    retries=0,
                    idempotent=bool(cur_eid),
                )
                res = json.loads(resp_body.decode("utf-8"))
                with self._lock:
                    self._children_cache.setdefault(parent_id, {})[name] = res
                return res
            except DriveSyncError as exc:
                if not exc.retryable or attempt >= self.max_retries:
                    raise
                self._sleep_before_retry(_retry_delay(attempt, exc.retry_after))
                if cur_eid is None:
                    # 非幂等 POST 响应丢失：先刷新对账是否已经落盘，避免重复 POST 制造重名
                    found = self.find_child(parent_id, name, use_cache=False)
                    if found and found.get("mimeType") != FOLDER_MIME and found.get("id"):
                        rem_sz = int(found["size"]) if found.get("size") is not None else -1
                        rem_md5 = str(found.get("md5Checksum") or "").lower()
                        if rem_sz == expected_size and rem_md5 == expected_md5:
                            with self._lock:
                                self._children_cache.setdefault(parent_id, {})[name] = found
                            return found
                        if create_only:
                            raise DriveSyncError("暂存文件冲突", kind="binding_conflict")
                        cur_eid = str(found["id"])
        raise DriveSyncError(f"multipart 上传重试耗尽：{name}", kind="network")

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
        """向 Google Drive 查询当前 resumable 会话已确认落盘的字节偏移（复用唯一 parse_308_range）。"""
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
            off, ok = parse_308_range(hdrs, total_size)
            return (off if ok else None), None
        return None, None

    def _init_resumable_session(
        self,
        parent_id: str,
        name: str,
        file_size: int,
        existing_id: Optional[str],
    ) -> str:
        qs = urllib.parse.urlencode({
            "uploadType": "resumable",
            "supportsAllDrives": "true",
            "fields": "id,name,mimeType,size,md5Checksum,modifiedTime",
        })
        if existing_id:
            init_method = "PATCH"
            init_url = f"{DRIVE_UPLOAD_BASE}/files/{urllib.parse.quote(existing_id, safe='')}?{qs}"
            meta: Dict[str, Any] = {}
        else:
            init_method = "POST"
            init_url = f"{DRIVE_UPLOAD_BASE}/files?{qs}"
            meta = {"name": name, "parents": [parent_id]}
        meta_bytes = json.dumps(meta, ensure_ascii=False).encode("utf-8")
        # resumable 初始化请求仅分配会话 URI 不落盘最终文件，可安全按可重试错误有限重试
        _, init_hdrs, _ = self._request_raw(
            init_method,
            init_url,
            data=meta_bytes,
            headers={
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": "application/octet-stream",
                "X-Upload-Content-Length": str(file_size),
            },
            idempotent=True,
        )
        upload_url = init_hdrs.get("location")
        if not upload_url:
            raise DriveSyncError(f"Drive 续传会话缺少 Location 头：{name}", kind="network")
        return upload_url

    def _upload_resumable(
        self,
        parent_id: str,
        name: str,
        local_path: Path,
        file_size: int,
        local_md5: str,
        existing_id: Optional[str],
        *, create_only=False,
    ) -> Dict[str, Any]:
        cur_existing_id = existing_id
        for session_try in range(3):
            if session_try > 0 and cur_existing_id is None:
                found = self.find_child(parent_id, name, use_cache=False)
                if found and found.get("mimeType") != FOLDER_MIME and found.get("id"):
                    rem_sz = int(found["size"]) if found.get("size") is not None else -1
                    rem_md5 = str(found.get("md5Checksum") or "").lower()
                    if rem_sz == file_size and rem_md5 == local_md5:
                        return found
                    if create_only:
                        raise DriveSyncError("暂存文件冲突", kind="binding_conflict")
                    cur_existing_id = str(found["id"])
            upload_url = self._init_resumable_session(parent_id, name, file_size, cur_existing_id)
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
        """发送 resumable 分块：唯一 308 解析、仅突破历史最高已确认偏移 max_confirmed 才清停滞计数。"""
        offset = 0
        max_confirmed = 0
        stalled = 0
        with open(local_path, "rb") as fp:
            while offset < file_size:
                fp.seek(offset)
                chunk = fp.read(self.resumable_chunk_bytes)
                if not chunk:
                    break
                end_byte = offset + len(chunk) - 1
                chunk_hdrs = {
                    "Content-Type": "application/octet-stream",
                    "Content-Range": f"bytes {offset}-{end_byte}/{file_size}",
                }
                try:
                    status, resp_hdrs, resp_body = self._request_raw(
                        "PUT",
                        upload_url,
                        data=chunk,
                        headers=chunk_hdrs,
                        allow_codes=(200, 201, 308, 404, 410),
                        retries=0,
                    )
                except DriveSyncError as exc:
                    if not exc.retryable:
                        raise
                    stalled += 1
                    if stalled > MAX_RETRIES:
                        raise
                    self._sleep_before_retry(_retry_delay(stalled - 1, exc.retry_after))
                    new_off, finished_meta = self._query_resumable_offset(upload_url, file_size)
                    if finished_meta is not None:
                        return finished_meta
                    if new_off is None:
                        return None
                    if new_off > max_confirmed:
                        self.progress()
                        max_confirmed = new_off
                        stalled = 0
                    offset = new_off
                    continue

                if status in (200, 201):
                    return json.loads(resp_body.decode("utf-8"))
                if status in (404, 410):
                    return None
                if status == 308:
                    next_off, ok = parse_308_range(resp_hdrs, file_size)
                    if not ok or next_off is None:
                        stalled += 1
                        if stalled > MAX_RETRIES:
                            raise DriveSyncError(f"Drive 续传 308 Range 异常：{name}", kind="network")
                        self._sleep_before_retry(_retry_delay(stalled - 1))
                        q_off, finished_meta = self._query_resumable_offset(upload_url, file_size)
                        if finished_meta is not None:
                            return finished_meta
                        if q_off is None:
                            return None
                        if q_off > max_confirmed:
                            self.progress()
                            max_confirmed = q_off
                            stalled = 0
                        offset = q_off
                    elif next_off > max_confirmed:
                        self.progress()
                        max_confirmed = next_off
                        stalled = 0
                        offset = next_off
                    else:
                        # 未突破历史最高偏移（含 4->0->4->0 往返振荡与无 Range）：严格计入停滞上限
                        stalled += 1
                        if stalled > MAX_RETRIES:
                            raise DriveSyncError(f"Drive 续传停滞无进展（偏移 {next_off}/{file_size}）：{name}", kind="network")
                        self._sleep_before_retry(_retry_delay(stalled - 1))
                        offset = next_off
        raise DriveSyncError(f"Drive 分块续传结束但未收到服务端确认：{name}", kind="network")

    def upload_file(
        self,
        local_path: Path,
        parent_id: str,
        remote_name: Optional[str] = None,
        *,
        existing_id: Optional[str] = None,
        protected_ids: Optional[Set[str]] = None,
        create_only: bool = False,
        on_created: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """上传单文件（MD5+size 一致跳过；保护已提交 ID 严禁原地覆盖；小文件 multipart、大文件 308 续传）。"""
        local_path = win_long_path(local_path)
        name = remote_name or local_path.name
        local_md5, file_size = compute_file_md5_and_size(local_path, self.progress)
        if create_only and existing_id:
            raise DriveSyncError("新建文件不能指定已有目标", kind="binding_conflict")
        children = {} if create_only else self.list_children(parent_id, use_cache=True)
        existing = children.get(name)
        eid = existing_id
        if eid is None and existing and existing.get("mimeType") != FOLDER_MIME and existing.get("id"):
            eid = str(existing["id"])
        if existing and existing.get("mimeType") != FOLDER_MIME and existing.get("id"):
            rem_size = int(existing["size"]) if existing.get("size") is not None else -1
            rem_md5 = str(existing.get("md5Checksum") or "").lower()
            if rem_size == file_size and rem_md5 and rem_md5 == local_md5:
                return existing
        if eid and protected_ids and eid in protected_ids:
            raise DriveSyncError(f"拒绝原地覆盖已提交不可变文件 ID：{eid}（{name}）", kind="manifest")

        if file_size <= self.multipart_max_bytes:
            res = self._upload_multipart_bytes(parent_id, name, local_path.read_bytes(), eid, create_only=create_only)
        else:
            res = self._upload_resumable(parent_id, name, local_path, file_size, local_md5, eid, create_only=create_only)
        if create_only:
            if on_created and res.get("id"):
                on_created(res["id"])
            _check_uploaded_meta(self, res, name, file_size, local_md5)
        with self._lock:
            self._children_cache.setdefault(parent_id, {})[name] = res
        return res

    def upload_files(
        self,
        pairs: Sequence[Tuple[Path, str, str]],
        *,
        protected_ids: Optional[Set[str]] = None,
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """并发上传 `(local_path, parent_id, remote_name)`，返回 `{(parent_id, remote_name): meta}`。"""
        if not pairs:
            return {}
        results: Dict[Tuple[str, str], Dict[str, Any]] = {}
        if self.max_workers <= 1 or len(pairs) == 1:
            for lp, pid, rname in pairs:
                results[(pid, rname)] = self.upload_file(lp, pid, rname, protected_ids=protected_ids)
            return results
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            fmap = {
                pool.submit(self.upload_file, lp, pid, rname, protected_ids=protected_ids): (pid, rname)
                for lp, pid, rname in pairs
            }
            for fut in concurrent.futures.as_completed(fmap):
                results[fmap[fut]] = fut.result()
        return results


# ---------------------------------------------------------------------------
# 4-Pass Seqlock + 不可变 Generation Manifest 协议与三大同步动作
# ---------------------------------------------------------------------------

def _is_ckpt_meta_rel(rel_posix: str) -> bool:
    name = rel_posix.rsplit("/", 1)[-1]
    return rel_posix == ".sync_token" or name in ("ckpt_meta.json", "stage_state.json", ".complete", ".seq")


def _is_control_or_temp(name: str) -> bool:
    return name.endswith(".tmp") or name in (".purge_remote", ".prune_ckpt", SYNC_STATE_FILE)


_MUTABLE_SNAPSHOT_NAMES = frozenset({".seq", ".sync_token", ".complete", "ckpt_meta.json", "stage_state.json"})
_MUTABLE_SNAPSHOT_EXTS = frozenset({".json", ".jsonl", ".txt", ".log", ".toml", ".yaml", ".yml", ".csv", ".tsv"})


def _should_copy_snapshot(sp: Path) -> bool:
    """原地可能被覆写的控制/元数据/日志文件及 <= 4 MiB 小文件一律独立复制，防硬链被后续写入篡改快照。"""
    if sp.name in _MUTABLE_SNAPSHOT_NAMES or sp.suffix.lower() in _MUTABLE_SNAPSHOT_EXTS:
        return True
    try:
        return sp.stat().st_size <= MULTIPART_MAX_BYTES
    except OSError:
        return True


def _link_or_copy(sp: Path, dp: Path, *, copy_mutable: bool = False) -> None:
    dp.parent.mkdir(parents=True, exist_ok=True)
    if dp.exists():
        dp.unlink()
    if copy_mutable and _should_copy_snapshot(sp):
        shutil.copy2(sp, dp)
        return
    try:
        os.link(sp, dp)
    except OSError:
        shutil.copy2(sp, dp)


def _stat_key(p: Path) -> Optional[Tuple[int, int, int]]:
    if not p.exists():
        return None
    st = p.stat()
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def _read_seq_file(d: Path) -> Tuple[bool, Optional[int]]:
    """严格区分：不存在 `(False, None)`；空/损坏/负数/奇数 `(True, -1)`；合法偶数 `(True, val)`。"""
    sp = d / ".seq"
    if not sp.is_file():
        return False, None
    try:
        raw = sp.read_text(encoding="utf-8", errors="ignore").strip()
        if not raw:
            return True, -1
        val = int(raw)
        if val < 0 or val % 2 == 1:
            return True, -1
        return True, val
    except (OSError, ValueError):
        return True, -1


def _list_slot_files(d: Path) -> List[str]:
    return sorted(
        fn for fn in os.listdir(d)
        if os.path.isfile(d / fn) and not _is_control_or_temp(fn)
    )


def _is_explicitly_pruned_slot(d: Path) -> bool:
    return (
        (d / ".prune_ckpt").is_file()
        or (d / ".purge_remote").is_file()
        or (d / ".complete").is_file()
        or (d.parent / ".complete").is_file()
    )


def _snapshot_ckpt_dir(
    d: Path,
    dst_d: Path,
    *,
    max_tries: int = 10,
    retry_delay: float = 0.5,
    sleep: SleepFn = time.sleep,
) -> Optional[int]:
    """Seqlock 稳定偶数代次硬链快照：前后重新枚举文件集合、严验声明文件存在性与大小。"""
    d, dst_d = win_long_path(d), win_long_path(dst_d)
    for _ in range(max_tries):
        if list(d.glob("*.tmp")):
            sleep(retry_delay)
            continue
        has_seq, seq_before = _read_seq_file(d)
        if has_seq and (seq_before is None or seq_before < 0):
            sleep(retry_delay)
            continue
        names_before = _list_slot_files(d)
        before = {fn: _stat_key(d / fn) for fn in names_before}
        if dst_d.exists():
            shutil.rmtree(dst_d, ignore_errors=True)
        dst_d.mkdir(parents=True, exist_ok=True)
        for fn in names_before:
            sp = d / fn
            if sp.is_file():
                _link_or_copy(sp, dst_d / fn, copy_mutable=True)
        names_after = _list_slot_files(d)
        after = {fn: _stat_key(d / fn) for fn in names_after}
        has_seq_after, seq_after = _read_seq_file(d)
        if names_before != names_after or before != after or list(d.glob("*.tmp")) or (has_seq, seq_before) != (has_seq_after, seq_after):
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
                if meta_seq < 0 or meta_seq % 2 == 1 or (has_seq and meta_seq != seq_before):
                    sleep(retry_delay)
                    continue
            if "ckpt_size" in meta and meta["ckpt_size"] is not None:
                pt_p = dst_d / "ckpt.pt"
                if pt_p.is_file():
                    if pt_p.stat().st_size != int(meta["ckpt_size"]):
                        sleep(retry_delay)
                        continue
                elif not _is_explicitly_pruned_slot(d):
                    sleep(retry_delay)
                    continue
            if "log_size" in meta and meta["log_size"] is not None:
                lg_p = dst_d / "ckpt_log.jsonl"
                if not lg_p.is_file() or lg_p.stat().st_size != int(meta["log_size"]):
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
            if has_seq and seq_before is not None:
                return seq_before
            return int(meta_seq) if isinstance(meta_seq, int) and not isinstance(meta_seq, bool) else 0
        return seq_before or 0
    return None


def _compute_generation_id(sync_token: str, file_hashes: Dict[str, Tuple[str, int]]) -> str:
    """不可变 generation ID 始终同时包含原始未清洗 token 摘要与完整内容指纹，彻底避免碰撞。"""
    h = hashlib.sha256()
    for rel in sorted(file_hashes):
        md5_hex, sz = file_hashes[rel]
        h.update(f"{rel}:{sz}:{md5_hex}\n".encode("utf-8"))
    content_hash = h.hexdigest()[:16]
    tok = (sync_token or "").strip()
    if tok:
        tok_hash = hashlib.sha256(tok.encode("utf-8")).hexdigest()[:10]
        cleaned = _TOKEN_GEN_RE.sub("-", tok).strip(".-")[:24]
        return f"tok-{cleaned}-{tok_hash}-{content_hash}" if cleaned else f"tok-{tok_hash}-{content_hash}"
    return f"gen-{content_hash}"


def _load_manifest_by_name(
    client: DriveV3Client,
    folder_id: str,
    manifest_name: str, *, tree_root=None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """读取远端清单文件：不存在返回 `(None, None)`；存在但下载或结构损坏必须抛出（保留原始 kind）。"""
    children = client.list_children(folder_id, use_cache=False)
    item = children.get(manifest_name)
    if client.strict_paths and item and _effective_mime(item) == FOLDER_MIME:
        raise DriveSyncError("清单位置被目录占用", kind="manifest")
    if not item or _effective_mime(item) == FOLDER_MIME or not item.get("id"):
        return None, None
    mid = str(_resolve_shortcut(item)["id"])
    raw = client.download_bytes(mid)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise DriveSyncError(f"远端清单 {manifest_name} JSON 损坏：{exc}", kind="manifest") from None
    if not isinstance(obj, dict) or not isinstance(obj.get("files"), dict):
        raise DriveSyncError(f"远端清单 {manifest_name} 结构非法", kind="manifest")
    _verify_manifest_tree(client, tree_root or folder_id, obj)
    return obj, mid


def valid_delivery(receipt):
    """供给端与看板共用的产物目录及两份代次格式。"""
    return valid_drive_id(receipt.get("folder_id")) and all(
        isinstance(receipt.get(k), str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", receipt[k])
        for k in ("generation", "final_gen"))


def delivery_proof(folder_id, generation, final_gen):
    """心跳以摘要绑定两份清单代次，不把目录标识留在卡片。"""
    return hashlib.sha256(json.dumps([folder_id, generation, final_gen]).encode()).hexdigest()


def _verify_manifest_tree(client, root, manifest):
    """只信任由本目录逐级查到的不可变代次，不能直接采用清单内的外部文件 ID。"""
    if not client.strict_paths or not manifest:
        return
    directories = {}
    for rel, info in manifest["files"].items():
        fid, size, md5 = _validate_manifest_entry(rel, info)
        gen = strict_relative(info.get("generation") or manifest.get("generation") or "")
        if "/" in gen:
            raise DriveSyncError("代次无效", kind="manifest")
        parent = root
        for name in [GENERATIONS_DIR, gen, *strict_relative(rel).split("/")]:
            if parent not in directories:
                directories[parent] = client.list_children(parent, use_cache=False)
            item = directories[parent].get(name)
            if not item:
                raise DriveSyncError("代次文件不存在或不可读", kind="manifest")
            parent = item["id"]
        if parent != fid or item.get("md5Checksum") != md5 or int(item.get("size", -1)) != size:
            raise DriveSyncError("清单文件归属或校验不符", kind="manifest")


def _load_remote_manifest(
    client: DriveV3Client,
    ckpt_root_id: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    return _load_manifest_by_name(client, ckpt_root_id, MANIFEST_NAME)


def _read_ckpt_snapshot(ckpt_dir: Optional[Path]) -> Tuple[str, str, str, str]:
    """读取当前断点目录的 (last_gen, committed_token, observed_token, ckpt_err_kind) 快照。"""
    if ckpt_dir is None:
        return "", "", "", ""
    last_gen, committed_tok, obs_tok, ckpt_err = "", "", "", ""
    sp = ckpt_dir / SYNC_STATE_FILE
    if sp.is_file():
        try:
            raw = json.loads(sp.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                last_gen = str(raw.get("last_gen") or "").strip()
                committed_tok = str(raw.get("committed_token") or "").strip()[:128]
                ckpt_err = str(raw.get("ckpt_err_kind") or "").strip()
                if "ckpt_err_kind" not in raw and str(raw.get("stage") or "").strip() == "error":
                    ckpt_err = str(raw.get("err_kind") or "error").strip()
        except (OSError, ValueError):
            pass
    tp = ckpt_dir / ".sync_token"
    if tp.is_file():
        try:
            obs_tok = tp.read_text(encoding="utf-8", errors="ignore").strip()[:128]
        except OSError:
            pass
    return last_gen, committed_tok, obs_tok, ckpt_err


def _slot_declares_missing_ckpt(d: Path) -> bool:
    """判断槽位目录是否已删 ckpt.pt 但 ckpt_meta.json 仍声明 ckpt_size。"""
    if (d / "ckpt.pt").exists():
        return False
    mp = d / "ckpt_meta.json"
    if not mp.is_file():
        return False
    try:
        meta = json.loads(mp.read_text(encoding="utf-8-sig"))
        return isinstance(meta, dict) and meta.get("ckpt_size") is not None
    except (OSError, ValueError):
        return False


def _collect_pruned_slots(src: Path) -> List[str]:
    """收集所有已裁剪大权重（.prune_ckpt 或待持久化的缺权重 .purge_remote）的槽位相对路径（根槽位用 '.' 表示）。"""
    out: Set[str] = set()
    for m in src.rglob(".prune_ckpt"):
        if not (m.parent / "ckpt.pt").exists():
            rel = m.parent.relative_to(src).as_posix()
            out.add(rel if rel else ".")
    for m in src.rglob(".purge_remote"):
        if _slot_declares_missing_ckpt(m.parent):
            rel = m.parent.relative_to(src).as_posix()
            out.add(rel if rel else ".")
    return sorted(out)


def _is_valid_manifest_rel(rel: Any, *, allow_seq: bool = True) -> bool:
    """唯一清单相对路径合法性判定（push-ckpt / push-out / _validate_manifest_entry 共用）。"""
    if not isinstance(rel, str) or not rel.strip():
        return False
    parts = rel.split("/")
    if any(not p or p in (".", "..") for p in parts):
        return False
    base = parts[-1]
    if _is_control_or_temp(base):
        return False
    if not allow_seq and base in (".seq", ".sync_token"):
        return False
    return True


def _rel_matches_purge(rel: str, purge_scopes: Sequence[str]) -> bool:
    """判断相对路径是否命中任意 .purge_remote 清理作用域（'.' 表示根槽位全树历史对象）。"""
    for scope in purge_scopes:
        if scope == "." or rel.startswith(scope):
            return True
    return False


def _validate_manifest_entry(rel: Any, info: Any) -> Tuple[str, int, str]:
    """唯一清单条目严格校验（供恢复与幂等比对共用）：拒绝非法路径/控制或临时文件名及缺失 id/size/md5。"""
    if not isinstance(rel, str) or not rel.strip() or not isinstance(info, dict):
        raise DriveSyncError(f"清单条目结构非法：{rel!r}", kind="manifest")
    if not _is_valid_manifest_rel(rel):
        raise DriveSyncError(f"清单包含非法控制或临时文件路径：{rel!r}", kind="manifest")
    fid = str(info.get("id") or "").strip()
    raw_sz = info.get("size")
    md5_hex = str(info.get("md5") or "").strip().lower()
    if not fid or isinstance(raw_sz, bool) or not isinstance(raw_sz, int) or raw_sz < 0 or not re.fullmatch(r"[0-9a-f]{32}", md5_hex):
        raise DriveSyncError(f"清单条目缺少有效 id/size/md5：{rel!r}", kind="manifest")
    return fid, raw_sz, md5_hex


def _restore_from_manifest(
    client: DriveV3Client,
    manifest: Dict[str, Any],
    dest_dir: Path,
    *,
    atomic_replace: bool = True,
    preserve_names: Sequence[str] = (SYNC_STATE_FILE,),
    allow_empty: bool = False,
) -> int:
    """按清单文件 ID 全量下载并校验 MD5/size。

    - 清单中任意文件条目非法（控制/临时文件、缺少有效 id/size/md5）直接报错，绝不跳过；
    - `atomic_replace=True`（断点恢复）：默认拒绝空 files 替换已有目录；全检并还原 pruned_slots 标记后执行可回滚原子切换；
    - `atomic_replace=False`（产物拉取）：仅覆盖清单受管文件，绝不清空目标目录（如 /content/work）下无关代码与断点。
    """
    dest_dir = win_long_path(dest_dir)
    files_map = manifest.get("files")
    if not isinstance(files_map, dict):
        raise DriveSyncError("远端清单缺少 files 映射", kind="manifest")
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    stage = dest_dir.parent / f".{dest_dir.name}.restore_{uuid.uuid4().hex[:8]}"
    stage.mkdir(parents=True, exist_ok=True)
    try:
        tasks: List[Tuple[Dict[str, Any], Path]] = []
        for rel, info in sorted(files_map.items()):
            fid, raw_sz, md5_hex = _validate_manifest_entry(rel, info)
            target = _validate_archive_member_path(stage, rel)
            tasks.append(({"id": fid, "name": target.name, "size": raw_sz, "md5Checksum": md5_hex}, target))

        if atomic_replace and not tasks and not allow_empty and not bool(manifest.get("allow_empty")):
            if dest_dir.exists() and any(p.name not in preserve_names for p in dest_dir.iterdir()):
                raise DriveSyncError("远端断点清单 files 为空，未经授权拒绝替换已有断点目录", kind="manifest")

        if client.max_workers <= 1 or len(tasks) <= 1:
            for item, target in tasks:
                client.download_file(item, target)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=client.max_workers) as pool:
                futs = [pool.submit(client.download_file, item, target) for item, target in tasks]
                for fut in concurrent.futures.as_completed(futs):
                    fut.result()

        # 还原已裁剪槽位标记（支持根槽位 '.' 与子目录槽位，确保 裁剪 -> 恢复 -> 再次推送 闭环）
        pruned_slots = manifest.get("pruned_slots")
        if isinstance(pruned_slots, list):
            for slot_rel in pruned_slots:
                if not isinstance(slot_rel, str) or not slot_rel.strip():
                    continue
                cleaned = slot_rel.strip()
                s_dir = stage if cleaned == "." else _validate_archive_member_path(stage, cleaned)
                s_dir.mkdir(parents=True, exist_ok=True)
                (s_dir / ".prune_ckpt").write_text("", encoding="utf-8")

        if not atomic_replace:
            _merge_dir_into(stage, dest_dir)
            return len(tasks)

        # 断点目录恢复：写入 .sync_token 并复用唯一可回滚原子目录切换
        tok = str(manifest.get("sync_token") or "").strip()
        if tok:
            (stage / ".sync_token").write_text(tok + "\n", encoding="utf-8")
        _atomic_replace_dir(stage, dest_dir, preserve_names=preserve_names)
        return len(tasks)
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


def _check_uploaded_meta(
    client: DriveV3Client,
    res: Optional[Dict[str, Any]],
    rel_posix: str,
    local_sz: int,
    local_md5: str,
) -> str:
    """强制校验上传回包的 id、size 与 md5Checksum；缺 size 或 md5 时按 ID 调 files.get 补查，仍缺失或不符则拒绝提交。"""
    if not res or not res.get("id"):
        raise DriveSyncError(f"上传复核失败，缺少文件 ID：{rel_posix}", kind="manifest")
    fid = str(res["id"])
    meta = res
    if meta.get("size") is None or not str(meta.get("md5Checksum") or "").strip():
        meta = client.get_file_meta(fid)
    raw_sz = meta.get("size")
    rem_md5 = str(meta.get("md5Checksum") or "").strip().lower()
    if raw_sz is None or not rem_md5:
        raise DriveSyncError(f"上传复核失败，远端缺少 size 或 md5Checksum：{rel_posix}", kind="manifest")
    if int(raw_sz) != local_sz:
        raise DriveSyncError(f"上传复核大小不一致：{rel_posix}", kind="manifest")
    if rem_md5 != local_md5:
        raise DriveSyncError(f"上传复核 MD5 不一致：{rel_posix}", kind="manifest")
    return fid


def action_pull(client: DriveV3Client, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """拉取工作目录/资产（排除独立协议管理子树、按需消费 _out_manifest.json 与安全解压）并按 manifest 恢复断点。"""
    pool_root = str(cfg.get("pool_root") or "")
    user = str(cfg.get("user") or "")
    remote_spec = str(cfg.get("remote_spec") or "")
    dest_dir = win_long_path(Path(cfg.get("dest_dir") or "/content/work"))
    ckpt_remote_spec = str(cfg.get("ckpt_remote_spec") or "")
    ckpt_dest_raw = str(cfg.get("ckpt_dest_dir") or "").strip()
    if ckpt_remote_spec and not ckpt_dest_raw:
        raise DriveSyncError("指定了 --ckpt-remote 时必须同时提供 --ckpt-dir", kind="io")
    ckpt_dest_dir = win_long_path(Path(ckpt_dest_raw)) if ckpt_dest_raw else None
    automatic = bool(cfg.get("automatic"))
    cwd_rel = "."
    auto_extract = automatic or bool(cfg.get("auto_extract", False))
    state_path = (ckpt_dest_dir / SYNC_STATE_FILE) if ckpt_dest_dir else None
    _, _, _, prev_ckpt_err = _read_ckpt_snapshot(ckpt_dest_dir)

    write_sync_state(state_path, stage="pulling", clock=client.clock)
    try:
        pulled_count = 0
        if remote_spec:
            src_segs = enforce_user_fence(remote_spec, pool_root=pool_root, user=user, write=False)
            dest_dir.mkdir(parents=True, exist_ok=True)
            src_item = client.resolve_path(src_segs)
            if not src_item or not src_item.get("id"):
                if automatic and client.strict_paths:
                    client.get_folder_capabilities(client.root_id)
                    write_sync_state(state_path, stage="ok", committed_token="", ckpt_err_kind="")
                    return dict(marker="SYNC_IN_OK", input_state="missing", files=0, cwd_rel=".")
                raise DriveSyncError(f"Drive 源路径不存在：{remote_spec}", kind="io")
            if src_item.get("mimeType") == FOLDER_MIME:
                folder_id = str(src_item["id"])
                om, _ = _load_manifest_by_name(client, folder_id, OUT_MANIFEST_NAME)
                if cfg.get("fetch"):
                    if folder_id != cfg["folder_id"]:
                        raise DriveSyncError("结果目录已变更", kind="binding_conflict")
                    if not om or om.get("attempt_id") != cfg["attempt_id"]:
                        hist = client.resolve_path(src_segs + ["attempts", validate_ident(cfg["attempt_id"])])
                        om, _ = _load_manifest_by_name(client, hist["id"], OUT_MANIFEST_NAME, tree_root=folder_id) if hist else (None, None)
                    if (not om or not om.get("complete") or not om.get("files")
                            or any(om.get(k) != cfg[k] for k in ("job_id", "attempt_id", "generation", "run_id"))):
                        raise DriveSyncError("本次交付清单未通过核验", kind="manifest")
                if automatic and om:
                    raise DriveSyncError("项目输入不能指向产物目录", kind="fence")
                if om is not None:
                    # 产物拉取仅覆盖清单受管文件，绝不清空目标目录（如 /content/work）无关代码与断点
                    pulled_count = _restore_from_manifest(client, om, dest_dir, atomic_replace=False, preserve_names=())
                    pulled_files = [dest_dir / rel for rel in sorted(om["files"].keys())]
                else:
                    # 参照断点恢复：存在未提交 generations/ 却缺 _out_manifest.json 时报错，绝不静默返回 0 文件
                    if not bool(cfg.get("include_managed_dirs")):
                        top_children = client.list_children(str(src_item["id"]), use_cache=False)
                        if GENERATIONS_DIR in top_children:
                            raise DriveSyncError("远端产物目录存在未提交的 generations/ 但缺少 _out_manifest.json", kind="manifest")
                    extra_excl: List[str] = []
                    if ckpt_remote_spec:
                        c_segs = strip_remote_prefix(ckpt_remote_spec)
                        if len(c_segs) > len(src_segs) and c_segs[:len(src_segs)] == src_segs:
                            extra_excl.append("/".join(c_segs[len(src_segs):]))
                    excl_dirs = () if bool(cfg.get("include_managed_dirs")) else MANAGED_TOP_DIRS
                    pulled_files = client.download_tree(
                        str(src_item["id"]),
                        dest_dir,
                        exclude_top_dirs=excl_dirs,
                        exclude_rel_prefixes=extra_excl,
                    )
                    pulled_count = len(pulled_files)
            else:
                if automatic or cfg.get("fetch"):
                    raise DriveSyncError("项目或交付路径必须是目录", kind="binding_conflict")
                target = _validate_archive_member_path(dest_dir, str(src_item["name"]))
                _assert_safe_dest_path(dest_dir, Path(str(src_item["name"])), is_dir=False)
                client.download_file(src_item, target)
                pulled_files = [target]
                pulled_count = 1
            if auto_extract and len(pulled_files) == 1:
                only = pulled_files[0]
                if automatic and only.parent == dest_dir and len(list(dest_dir.iterdir())) == 1 and only.name.lower().endswith((".tar.gz", ".tgz", ".tar", ".zip")):
                    with tempfile.TemporaryDirectory(dir=dest_dir.parent) as tmp:
                        expanded = Path(tmp) / "src"
                        safe_extract_archive(only, expanded, client.progress)
                        items = list(expanded.iterdir())
                        if len(items) == 1 and items[0].is_dir():
                            cwd_rel = strict_relative(items[0].name)
                        _atomic_replace_dir(expanded, dest_dir, preserve_names=())
                elif not automatic and any(only.name.lower().endswith(sfx) for sfx in _ARCHIVE_SUFFIXES):
                    safe_extract_archive(only, dest_dir, client.progress)

        restored_tok = ""
        restored_gen = ""
        restored_ckpt = False
        if ckpt_remote_spec and ckpt_dest_dir is not None:
            ckpt_segs = enforce_user_fence(ckpt_remote_spec, pool_root=pool_root, user=user, write=False)
            ckpt_dest_dir.mkdir(parents=True, exist_ok=True)
            ckpt_item = client.resolve_path(ckpt_segs)
            if ckpt_item and ckpt_item.get("mimeType") == FOLDER_MIME and ckpt_item.get("id"):
                ckpt_fid = str(ckpt_item["id"])
                manifest, _ = _load_remote_manifest(client, ckpt_fid)
                if manifest is not None:
                    _restore_from_manifest(client, manifest, ckpt_dest_dir, atomic_replace=True)
                    restored_gen = str(manifest.get("generation") or "")
                    restored_tok = str(manifest.get("sync_token") or "")
                    restored_ckpt = True
                else:
                    # 只有手动指定的目录可读取旧直传文件，自动任务不认领历史同名子目录。
                    children = client.list_children(ckpt_fid, use_cache=False)
                    if GENERATIONS_DIR in children:
                        raise DriveSyncError("远端断点存在未提交的 generations/ 但缺少 _manifest.json", kind="manifest")
                if manifest is None and not automatic:
                    legacy_stage = ckpt_dest_dir.parent / f".{ckpt_dest_dir.name}.restore_{uuid.uuid4().hex[:8]}"
                    legacy_stage.mkdir(parents=True, exist_ok=True)
                    try:
                        dl_files = client.download_tree(
                            ckpt_fid,
                            legacy_stage,
                            exclude_top_dirs=(GENERATIONS_DIR,),
                            exclude_file_fn=lambda rel: rel.endswith(".tmp") or rel.rsplit("/", 1)[-1] == ".purge_remote",
                        )
                        if dl_files or not (ckpt_dest_dir.exists() and any(p.name != SYNC_STATE_FILE for p in ckpt_dest_dir.iterdir())):
                            _atomic_replace_dir(legacy_stage, ckpt_dest_dir)
                            tok_p = ckpt_dest_dir / ".sync_token"
                            if tok_p.is_file():
                                restored_tok = tok_p.read_text(encoding="utf-8", errors="ignore").strip()[:128]
                            restored_ckpt = True
                    finally:
                        if legacy_stage.exists():
                            shutil.rmtree(legacy_stage, ignore_errors=True)
        if restored_ckpt:
            write_sync_state(
                state_path, stage="ok", last_gen=restored_gen, committed_token=restored_tok,
                err_kind="", ckpt_err_kind="", clock=client.clock,
            )
        elif prev_ckpt_err:
            write_sync_state(
                state_path, stage="error", err_kind=prev_ckpt_err,
                ckpt_err_kind=prev_ckpt_err, clock=client.clock,
            )
        else:
            write_sync_state(
                state_path, stage="ok", last_gen=restored_gen, committed_token=restored_tok,
                err_kind="", ckpt_err_kind=None, clock=client.clock,
            )
        return {"marker": "SYNC_IN_OK", "cwd_rel": cwd_rel, "token": restored_tok, "generation": restored_gen, "files": pulled_count}
    except DriveSyncError as exc:
        write_sync_state(state_path, stage="error", err_kind=exc.kind, err_retryable=exc.retryable, clock=client.clock)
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
    progress: Callable[[], None] = _silent,
) -> Tuple[int, str, Dict[str, Tuple[str, int]]]:
    """全树硬链快照并校验顶层 .sync_token 窗口前后一致，任何扫描异常立即中止。"""
    src, snap = win_long_path(src), win_long_path(snap)
    tok_src = src / ".sync_token"

    def _raise_walk_err(err: OSError) -> None:
        raise DriveSyncError(f"扫描断点目录失败：{err}", kind="io")

    for _ in range(max_tries):
        if snap.exists():
            shutil.rmtree(snap, ignore_errors=True)
        snap.mkdir(parents=True, exist_ok=True)
        tok_key_before = _stat_key(tok_src)
        tok_before = tok_src.read_text(encoding="utf-8", errors="ignore").strip()[:128] if tok_src.is_file() else ""
        max_seq = 0
        for root, _dirs, files in os.walk(src, onerror=_raise_walk_err):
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
                    _link_or_copy(d / fn, dst_d / fn, copy_mutable=True)
        tok_key_after = _stat_key(tok_src)
        tok_after = tok_src.read_text(encoding="utf-8", errors="ignore").strip()[:128] if tok_src.is_file() else ""
        if tok_key_before != tok_key_after or tok_before != tok_after:
            sleep(retry_delay)
            continue

        file_hashes: Dict[str, Tuple[str, int]] = {}
        for root, _dirs, files in os.walk(snap, onerror=_raise_walk_err):
            d = Path(root)
            rel_dir = d.relative_to(snap).as_posix()
            for fn in sorted(files):
                fp = d / fn
                if not fp.is_file():
                    continue
                rel_posix = fn if rel_dir in ("", ".") else f"{rel_dir}/{fn}"
                if rel_posix == ".sync_token" or not _is_valid_manifest_rel(rel_posix):
                    continue
                file_hashes[rel_posix] = compute_file_md5_and_size(fp, progress)
        return max_seq, tok_after, file_hashes
    raise DriveSyncError("顶层 .sync_token 在快照窗口内持续变化未稳定", kind="seqlock")


def _manifest_matches_snapshot(
    manifest: Optional[Dict[str, Any]],
    gen_id: str,
    sync_token: str,
    file_hashes: Dict[str, Tuple[str, int]],
) -> bool:
    if not manifest or manifest.get("generation") != gen_id:
        return False
    if str(manifest.get("sync_token") or "").strip() != (sync_token or "").strip():
        return False
    mfiles = manifest.get("files")
    if not isinstance(mfiles, dict) or set(mfiles.keys()) != set(file_hashes.keys()):
        return False
    for rel, (md5_hex, sz) in file_hashes.items():
        try:
            _fid, rec_sz, rec_md5 = _validate_manifest_entry(rel, mfiles.get(rel))
        except DriveSyncError:
            return False
        if rec_sz != sz or rec_md5 != md5_hex:
            return False
    return True


def _ensure_remote_sync_token(client: DriveV3Client, ckpt_root_id: str, sync_token: str) -> None:
    """核对并按需补写远端派生 .sync_token（确保清单已提交但 token 失败后幂等重试可补齐）。"""
    if not sync_token:
        return
    children = client.list_children(ckpt_root_id, use_cache=False)
    tok_item = children.get(".sync_token")
    expected = (sync_token + "\n").encode("utf-8")
    if tok_item and _effective_mime(tok_item) != FOLDER_MIME and tok_item.get("id"):
        tid = str(_resolve_shortcut(tok_item)["id"])
        try:
            cur = client.download_bytes(tid).decode("utf-8", errors="ignore").strip()
            if cur == sync_token:
                return
        except DriveSyncError as exc:
            if exc.kind in ("auth", "timeout"):
                raise
        client.upload_bytes(ckpt_root_id, ".sync_token", expected, existing_id=tid)
    else:
        client.upload_bytes(ckpt_root_id, ".sync_token", expected)


def _find_generation_file_ids(
    client: DriveV3Client,
    ckpt_root_id: str,
    *,
    rel_files: Set[str],
    rel_prefixes: Sequence[str],
    protected_ids: Set[str],
) -> List[str]:
    """扫描 generations/ 下全部历史 generation，找出匹配目标路径/前缀且不被当前 manifest 依赖的真实文件 ID。"""
    gens_dir = client.find_child(ckpt_root_id, GENERATIONS_DIR, prefer_folder=True, use_cache=False)
    if not gens_dir or _effective_mime(gens_dir) != FOLDER_MIME or not gens_dir.get("id"):
        return []
    gens_id = str(_resolve_shortcut(gens_dir)["id"])
    found_ids: List[str] = []

    def _walk(fid: str, prefix: str, visited: Set[str]) -> None:
        for item in client.list_children_raw(fid):
            resolved = _resolve_shortcut(item)
            name = str(resolved.get("name") or "")
            iid = str(resolved.get("id") or "")
            if not name or not iid:
                continue
            rel = f"{prefix}/{name}" if prefix else name
            if resolved.get("mimeType") == FOLDER_MIME:
                if iid in visited:
                    continue
                _walk(iid, rel, visited | {iid})
            else:
                if iid in protected_ids:
                    continue
                if rel in rel_files or _rel_matches_purge(rel, rel_prefixes):
                    found_ids.append(iid)

    for g_item in client.list_children_raw(gens_id):
        g_res = _resolve_shortcut(g_item)
        gid = str(g_res.get("id") or "")
        if g_res.get("mimeType") == FOLDER_MIME and gid and gid not in (ckpt_root_id, gens_id):
            _walk(gid, "", {ckpt_root_id, gens_id, gid})
    return found_ids


def _reclaim_remote_objects(
    client: DriveV3Client,
    src: Path,
    ckpt_segs: List[str],
    ckpt_root_id: str,
    cur_manifest: Dict[str, Any],
    manifest_id: Optional[str],
    prev_manifest: Optional[Dict[str, Any]],
    purge_markers: Sequence[Tuple[Path, str]],
    *, clean_legacy: bool,
) -> Tuple[Optional[str], List[str]]:
    """物理回收 Pass 0（.purge_remote）与 Pass 3（.prune_ckpt / .complete）目标文件 ID，失败保留可重试信息。"""
    mfiles = cur_manifest.get("files") if isinstance(cur_manifest.get("files"), dict) else {}
    prune_rels: Set[str] = set()
    for m in src.rglob(".prune_ckpt"):
        if not (m.parent / "ckpt.pt").exists():
            prune_rels.add((m.parent / "ckpt.pt").relative_to(src).as_posix())
    for m in src.rglob(".complete"):
        cand = m.parent / "checkpoint" / "ckpt.pt"
        if not cand.exists():
            prune_rels.add(cand.relative_to(src).as_posix())
    purge_prefixes = [pref for _, pref in purge_markers if pref]

    # 1. 先确保当前 manifest 已移除待裁剪大权重并持久化（保障删除前现行 manifest 不依赖目标对象）
    manifest_changed = False
    for rel_f in sorted(prune_rels):
        if isinstance(mfiles, dict) and rel_f in mfiles:
            mfiles.pop(rel_f, None)
            manifest_changed = True
    pruned_slots = _collect_pruned_slots(src)
    cur_pruned_raw = cur_manifest.get("pruned_slots")
    cur_pruned = sorted(str(x) for x in cur_pruned_raw if isinstance(x, str)) if isinstance(cur_pruned_raw, list) else []
    if pruned_slots != cur_pruned:
        if pruned_slots:
            cur_manifest["pruned_slots"] = pruned_slots
        else:
            cur_manifest.pop("pruned_slots", None)
        manifest_changed = True
    if manifest_changed:
        m_res = client.upload_bytes(
            ckpt_root_id,
            MANIFEST_NAME,
            json.dumps(cur_manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            existing_id=manifest_id,
        )
        manifest_id = str(m_res.get("id") or manifest_id or "")

    if not prune_rels and not purge_prefixes:
        return manifest_id, []

    protected_ids: Set[str] = {
        str(rec["id"]) for rec in (mfiles.values() if isinstance(mfiles, dict) else ())
        if isinstance(rec, dict) and rec.get("id")
    }
    target_ids: List[str] = []
    seen_ids: Set[str] = set()
    if prev_manifest and isinstance(prev_manifest.get("files"), dict):
        for rel, rec in prev_manifest["files"].items():
            if not isinstance(rec, dict) or not rec.get("id"):
                continue
            fid = str(rec["id"])
            if fid in protected_ids or fid in seen_ids:
                continue
            if rel in prune_rels or _rel_matches_purge(str(rel), purge_prefixes):
                seen_ids.add(fid)
                target_ids.append(fid)
    for fid in _find_generation_file_ids(
        client, ckpt_root_id, rel_files=prune_rels, rel_prefixes=purge_prefixes, protected_ids=protected_ids,
    ):
        if fid not in seen_ids:
            seen_ids.add(fid)
            target_ids.append(fid)

    errors: List[str] = []
    for fid in target_ids:
        try:
            client.delete_item(fid)
        except DriveSyncError as exc:
            if exc.kind in ("auth", "timeout"):
                raise
            errors.append(f"{fid}:{exc.kind}")
    # 自动同步的任务目录可能与旧直传子目录重名。
    for rel_f in sorted(prune_rels) if clean_legacy else ():
        try:
            client.delete_path(ckpt_segs + [s for s in rel_f.split("/") if s])
        except DriveSyncError as exc:
            if exc.kind in ("auth", "timeout"):
                raise
            errors.append(f"{rel_f}:{exc.kind}")
    for marker_p, pref in purge_markers:
        rel_dir = "" if pref == "." else pref.rstrip("/")
        try:
            if clean_legacy and pref == ".":
                # 根槽位 .purge_remote：兼容清理旧直传根级游离文件（绝不删根目录、_manifest.json、.sync_token 与 generations/）
                for child in client.list_children_raw(ckpt_root_id):
                    cname = str(child.get("name") or "")
                    cid = str(child.get("id") or "")
                    if not cid or cid in protected_ids or cname in (MANIFEST_NAME, ".sync_token", GENERATIONS_DIR):
                        continue
                    client.delete_item(cid)
            elif clean_legacy and rel_dir:
                client.delete_path(ckpt_segs + [s for s in rel_dir.split("/") if s])
            if not errors:
                # 若槽位已删权重但元数据仍声明 ckpt_size，消耗 .purge_remote 前先落盘 .prune_ckpt，保后续重推不报 seqlock
                if _slot_declares_missing_ckpt(marker_p.parent):
                    (marker_p.parent / ".prune_ckpt").write_text("", encoding="utf-8")
                marker_p.unlink(missing_ok=True)
        except DriveSyncError as exc:
            if exc.kind in ("auth", "timeout"):
                raise
            errors.append(f"{rel_dir or '.'}:{exc.kind}")
    return manifest_id, errors


def _stable_tree(root):
    if root.is_symlink():
        raise DriveSyncError("禁止同步链接目录", kind="fence")
    entries = {}
    for item in root.rglob("*"):
        if item.is_symlink() or not (item.is_dir() or item.is_file()):
            raise DriveSyncError("拒绝同步链接或特殊文件", kind="fence")
        if item.is_file():
            entries[item] = _stat_key(item)
    return entries


def _check_lease(cfg):
    if not cfg.get("automatic") or not cfg.get("vm_launch_op_id"):
        return
    path = (VM_ROOT / "guard") / validate_ident(cfg["run_id"]) / "guard.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("slot_states") and not state.get("release_claimed"):
        state = state["slot_states"].get(cfg["attempt_id"], {})
    if (state.get("release_claimed") or state.get("instance_id") != cfg["run_id"]
            or any(state.get(k) != cfg[k] for k in ("attempt_id", "lease_id", "lease_gen", "vm_launch_op_id"))
            or state.get("submitted_by") != (cfg.get("user") or cfg["submitted_by"]) or state.get("project") != cfg.get("project")
            or state.get("sync_mode") != "auto" or state.get("cleaned") or state.get("sync_revoked")
            or (state.get("isolation_protocol") and state.get("job_id") != cfg.get("job_id"))
            or time.monotonic() >= state.get("rescue_started", float("inf")) + 1800):
        raise DriveSyncError("租约身份或交付窗口已变更", kind="fence")


def _manual_destination(client, cfg, spec):
    """显式根 ID 也要核对祖先。托管路径已经由 _bind_personal_root 按 ID 锁定。"""
    parts = enforce_user_fence(spec, pool_root=cfg.get("pool_root") or "", user=cfg.get("user") or "",
                               allow_shared_write=bool(cfg.get("allow_shared_write")))
    if not cfg.get("automatic"):
        if not client.reject_shortcuts:
            # 手工补传仍能修复旧断点清单，但不得复用之前读取时解析过的快捷方式。
            with client._lock:
                client.reject_shortcuts = True
                client._folder_id_cache.clear()
                client._children_cache.clear()
        fid = client.root_id
        while fid and fid != "root":
            meta = client.get_file_meta(fid)
            if (meta.get("id") != fid or meta.get("mimeType") != FOLDER_MIME or meta.get("trashed")
                    or meta.get("name") == "shared"):
                raise DriveSyncError("手工同步不能写入公共目录或未核实的目录", kind="fence")
            parents = meta.get("parents") or []
            fid = parents[0] if parents else ""
    return parts


def action_push_ckpt(client: DriveV3Client, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """4-Pass Seqlock + 不可变 Generation Manifest 断点推送（中途崩溃保旧代、同代幂等、真实物理回收）。"""
    ckpt_remote_spec = str(cfg.get("ckpt_remote_spec") or "")
    src = win_long_path(Path(cfg.get("ckpt_src_dir") or "/content/work/checkpoints"))
    snap = win_long_path(Path(cfg.get("snap_dir") or f"{src}._snap_{uuid.uuid4().hex[:6]}"))
    if _path_under(src, snap):
        raise DriveSyncError(f"快照暂存目录不能位于源断点目录内部：{snap}", kind="io")
    max_tries = int(cfg.get("seqlock_tries") or 10)
    retry_delay = float(cfg.get("seqlock_delay") or 0.5)
    run_id = str(cfg.get("run_id") or os.environ.get(INSTANCE_ENV_KEY) or "").strip() or None
    attempt_id = str(cfg.get("attempt_id") or os.environ.get(ATTEMPT_ENV_KEY) or "").strip() or None
    state_path = src / SYNC_STATE_FILE

    ckpt_segs = _manual_destination(client, cfg, ckpt_remote_spec)
    if not src.is_dir() or not any(p.name != SYNC_STATE_FILE for p in src.iterdir()):
        return {"marker": "CKPT_SYNC_EMPTY", "generation": "", "token": ""}

    base_generation = _read_ckpt_snapshot(src)[0]
    if cfg.get("automatic"):
        _check_lease(cfg)
        _stable_tree(src)
    write_sync_state(state_path, stage="pushing_ckpt", run_id=run_id, attempt_id=attempt_id, clock=client.clock)
    try:
        purge_markers: List[Tuple[Path, str]] = []
        for marker in sorted(src.rglob(".purge_remote")):
            rel = marker.parent.relative_to(src).as_posix()
            purge_markers.append((marker, (rel + "/") if rel and rel != "." else "."))

        seq_val, sync_token, file_hashes = _build_ckpt_snapshot(
            src, snap, max_tries=max_tries, retry_delay=retry_delay, sleep=client._sleep_before_retry, progress=client.progress,
        )
        gen_id = _compute_generation_id(sync_token, file_hashes)

        ckpt_root_id = client.ensure_dir_path(ckpt_segs)
        prev_manifest, manifest_id = _load_remote_manifest(client, ckpt_root_id)

        if not purge_markers and _manifest_matches_snapshot(prev_manifest, gen_id, sync_token, file_hashes):
            assert prev_manifest is not None
            _ensure_remote_sync_token(client, ckpt_root_id, sync_token)
            manifest_id, prune_errs = _reclaim_remote_objects(
                client, src, ckpt_segs, ckpt_root_id, prev_manifest, manifest_id, prev_manifest, (),
                clean_legacy=not cfg.get("automatic"),
            )
            write_sync_state(
                state_path, stage="ok", last_gen=gen_id, committed_token=sync_token,
                run_id=run_id, attempt_id=attempt_id, err_kind="", ckpt_err_kind="",
                final_ok=False, prune_pending=bool(prune_errs), clock=client.clock,
            )
            return {
                "marker": "CKPT_SYNC_OK", "generation": gen_id, "token": sync_token,
                "idempotent": True, "prune_errors": prune_errs,
            }

        if cfg.get("automatic") and (prev_manifest or {}).get("generation", "") != base_generation:
            # 跳过恢复的首个断点仍可接替同任务更早的尝试。断网丢失 ACK 时也允许本尝试补交。
            previous = prev_manifest or {}
            prior = previous.get("assigned_at", previous.get("committed_at", float("inf")))
            fresh_start = not base_generation and cfg.get("pull") is False and prior < cfg["assigned_at"]
            if not fresh_start and previous.get("attempt_id") != attempt_id:
                raise DriveSyncError("同一任务的断点已由其他尝试推进", kind="conflict")
        # 收集所有已提交文件 ID 作为不可变保护集合，禁止任何原地覆盖
        protected_ids: Set[str] = set()
        if prev_manifest and isinstance(prev_manifest.get("files"), dict):
            for rec in prev_manifest["files"].values():
                if isinstance(rec, dict) and rec.get("id"):
                    protected_ids.add(str(rec["id"]))

        gens_root_id = client.ensure_folder(ckpt_root_id, GENERATIONS_DIR)
        gen_folder_id = client.ensure_folder(gens_root_id, gen_id)

        payload_pairs: List[Tuple[Path, str, str]] = []
        meta_pairs: List[Tuple[Path, str, str]] = []
        pair_to_rel: Dict[Tuple[str, str], str] = {}
        manifest_files: Dict[str, Dict[str, Any]] = {}
        for rel_posix in sorted(file_hashes):
            old = (prev_manifest or {}).get("files", {}).get(rel_posix)
            if client.strict_paths and old and (old["md5"], old["size"]) == file_hashes[rel_posix]:
                manifest_files[rel_posix] = old
                continue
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

        # Pass 1：载荷传至不可变 generation 并逐文件复核 size & MD5
        uploaded_payload = client.upload_files(payload_pairs, protected_ids=protected_ids)
        uploaded_meta = client.upload_files(meta_pairs, protected_ids=protected_ids)

        all_uploaded = dict(uploaded_payload)
        all_uploaded.update(uploaded_meta)
        for key, rel_posix in pair_to_rel.items():
            local_md5, local_sz = file_hashes[rel_posix]
            fid = _check_uploaded_meta(client, all_uploaded.get(key), rel_posix, local_sz, local_md5)
            manifest_files[rel_posix] = {"id": fid, "size": local_sz, "md5": local_md5, "generation": gen_id}

        pruned_slots_init = _collect_pruned_slots(src)
        # Pass 2：最后提交 _manifest.json（唯一权威提交点）与派生 .sync_token（保留 auth 等原始错误 kind）
        new_manifest: Dict[str, Any] = {
            "version": 1,
            "generation": gen_id,
            "prev_generation": str(prev_manifest.get("generation") or "") if prev_manifest else "",
            "sync_token": sync_token,
            "seq": seq_val,
            "committed_at": round(float(client.clock()), 3),
            "files": manifest_files,
        }
        if cfg.get("automatic"):
            _check_lease(cfg)
            if _load_remote_manifest(client, ckpt_root_id)[0] != prev_manifest:
                raise DriveSyncError("并发断点提交冲突", kind="conflict")
            new_manifest.update(attempt_id=attempt_id, assigned_at=cfg["assigned_at"])
        if pruned_slots_init:
            new_manifest["pruned_slots"] = pruned_slots_init
        m_res = client.upload_bytes(
            ckpt_root_id,
            MANIFEST_NAME,
            json.dumps(new_manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            existing_id=manifest_id,
        )
        manifest_id = str(m_res.get("id") or manifest_id or "")
        if client.strict_paths and _load_remote_manifest(client, ckpt_root_id)[0] != new_manifest:
            raise DriveSyncError("断点清单未收敛", kind="manifest")
        _ensure_remote_sync_token(client, ckpt_root_id, sync_token)

        # Pass 0/3 物理回收：新清单已提交后安全删除不再被依赖的旧权重/被清空槽位
        manifest_id, prune_errs = _reclaim_remote_objects(
            client, src, ckpt_segs, ckpt_root_id, new_manifest, manifest_id, prev_manifest, purge_markers,
            clean_legacy=not cfg.get("automatic"),
        )
        write_sync_state(
            state_path, stage="ok", last_gen=gen_id, committed_token=sync_token,
            run_id=run_id, attempt_id=attempt_id, err_kind="", ckpt_err_kind="",
            final_ok=False, prune_pending=bool(prune_errs), clock=client.clock,
        )
        return {
            "marker": "CKPT_SYNC_OK", "generation": gen_id, "token": sync_token,
            "idempotent": False, "prune_errors": prune_errs,
        }
    except DriveSyncError as exc:
        write_sync_state(
            state_path, stage="error", run_id=run_id, attempt_id=attempt_id,
            err_kind=exc.kind, err_retryable=exc.retryable, ckpt_err_kind=exc.kind, clock=client.clock,
        )
        raise
    except Exception as exc:
        write_sync_state(
            state_path, stage="error", run_id=run_id, attempt_id=attempt_id,
            err_kind="other", err_retryable=False, ckpt_err_kind="other", clock=client.clock,
        )
        raise DriveSyncError(client._redact(str(exc)), kind="other") from None
    finally:
        shutil.rmtree(snap, ignore_errors=True)


def _verified_output(cfg, receipt, final_gen):
    """仅自动上传回读清单成功后返回，成员根和产物目录分别核对。"""
    if not receipt or not final_gen:
        return {}
    return dict(final_gen=final_gen, job_id=receipt["job_id"], member_folder_id=cfg.get("folder_id"),
                **{k: cfg[k] for k in ("lease_id", "lease_gen", "vm_launch_op_id") if k in cfg})


def action_push_out(client: DriveV3Client, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """汇总日志与输出产物上传，严禁空交付误报成功，逐文件校验 MD5/size 并提交绑定 run_id 的最终清单。"""
    allow_empty = bool(cfg.get("allow_empty", False))
    dest_remote_spec = str(cfg.get("dest_remote_spec") or "")
    base_dir = win_long_path(Path(cfg.get("base_dir") or "/content/work"))
    explicit_out = cfg.get("out_dir")
    explicit_log = cfg.get("log_file")
    out_dir = win_long_path(Path(explicit_out)) if explicit_out else (base_dir / "output")
    log_file = win_long_path(Path(explicit_log)) if explicit_log else (base_dir / "job.log")
    ckpt_dir = win_long_path(Path(cfg.get("ckpt_dir"))) if cfg.get("ckpt_dir") else None
    run_id = str(cfg.get("run_id") or os.environ.get(INSTANCE_ENV_KEY) or "").strip() or None
    attempt_id = str(cfg.get("attempt_id") or os.environ.get(ATTEMPT_ENV_KEY) or "").strip() or None
    state_path = (ckpt_dir / SYNC_STATE_FILE) if ckpt_dir else None

    dest_segs = _manual_destination(client, cfg, dest_remote_spec)
    # 临时暂存目录统一建在系统 /tmp 下（脱离 base_dir/out_dir 源树，防 --out-dir 指向 base_dir 或祖先时递归复制自身）
    stage = Path(tempfile.mkdtemp(prefix="labmon_drive_out_", dir=win_long_path(Path(tempfile.gettempdir()))))
    # P0-1 & R2-P1：上传前固定当前断点快照（含未恢复的 ckpt_err_kind），防旧产物覆盖新断点或抹除未恢复的断点同步错误
    snap_gen, snap_committed_tok, snap_obs_tok, snap_ckpt_err = _read_ckpt_snapshot(ckpt_dir)
    write_sync_state(
        state_path,
        stage="error" if snap_ckpt_err else "pushing_out",
        run_id=run_id,
        attempt_id=attempt_id,
        err_kind=snap_ckpt_err,
        ckpt_err_kind=snap_ckpt_err if snap_ckpt_err else None,
        final_ok=False,
        clock=client.clock,
    )
    try:
        if explicit_out and not out_dir.is_dir():
            raise DriveSyncError(f"指定的输出产物目录不存在：{out_dir}", kind="io")
        if explicit_log and not log_file.is_file():
            raise DriveSyncError(f"指定的作业日志文件不存在：{log_file}", kind="io")

        if cfg.get("automatic"):
            _check_lease(cfg)
            if not _path_under(base_dir, log_file) or log_file.is_symlink() or not _is_valid_manifest_rel(log_file.name):
                raise DriveSyncError("任务日志路径异常", kind="fence")
            before = _stable_tree(out_dir), _stat_key(log_file)
        if log_file.is_file() and _is_valid_manifest_rel(log_file.name, allow_seq=False):
            shutil.copy2(log_file, stage / log_file.name)
        if out_dir.is_dir() and any(out_dir.iterdir()):
            def _copy_link(src_s: str, dst_s: str) -> str:
                _link_or_copy(Path(src_s), Path(dst_s), copy_mutable=True)
                return dst_s

            def _ignore_stage(cur: str, names: List[str]) -> Set[str]:
                cur_p = Path(cur)
                ignored: Set[str] = set()
                for n in names:
                    if n == stage.name or n.startswith("labmon_drive_out_"):
                        ignored.add(n)
                    elif not (cur_p / n).is_dir() and not _is_valid_manifest_rel(n, allow_seq=False):
                        ignored.add(n)
                return ignored

            shutil.copytree(out_dir, stage / "output", copy_function=_copy_link, ignore=_ignore_stage, dirs_exist_ok=True)

        upload_pairs: List[Tuple[Path, str, str]] = []
        pair_to_rel: Dict[Tuple[str, str], Tuple[str, str, int]] = {}
        staged_files: List[Tuple[Path, str]] = []
        for root, _dirs, files in os.walk(stage):
            root_p = Path(root)
            rel_dir = root_p.relative_to(stage).as_posix()
            for fn in sorted(files):
                fp = root_p / fn
                if not fp.is_file():
                    continue
                rel_posix = fn if rel_dir in ("", ".") else f"{rel_dir}/{fn}"
                if not _is_valid_manifest_rel(rel_posix, allow_seq=False):
                    continue
                staged_files.append((fp, rel_posix))
        if not staged_files and not allow_empty:
            raise DriveSyncError("未发现任何可交付的产物或日志文件，拒绝提交空清单", kind="io")

        dest_root_id = client.ensure_dir_path(dest_segs)
        prev_om, prev_om_id = _load_manifest_by_name(client, dest_root_id, OUT_MANIFEST_NAME)
        protected_ids: Set[str] = set()
        if prev_om and isinstance(prev_om.get("files"), dict):
            for rec in prev_om["files"].values():
                if isinstance(rec, dict) and rec.get("id"):
                    protected_ids.add(str(rec["id"]))

        out_hashes: Dict[str, Tuple[str, int]] = {}
        staged_by_rel: Dict[str, Path] = {}
        for fp, rel_posix in staged_files:
            out_hashes[rel_posix] = compute_file_md5_and_size(fp, client.progress)
            staged_by_rel[rel_posix] = fp

        # P0-3：最终产物复用不可变 generations/<out_gen_id>/ 与 protected_ids，禁止原地覆盖旧产物清单引用的文件
        out_gen_id = _compute_generation_id((attempt_id if cfg.get("automatic") else run_id) or "", out_hashes)
        gens_root_id = client.ensure_folder(dest_root_id, GENERATIONS_DIR)
        gen_folder_id = client.ensure_folder(gens_root_id, out_gen_id)

        for rel_posix in sorted(out_hashes):
            fp = staged_by_rel[rel_posix]
            rel_parts = rel_posix.split("/")
            parent_id = gen_folder_id
            for seg in rel_parts[:-1]:
                parent_id = client.ensure_folder(parent_id, seg)
            client.list_children(parent_id, use_cache=True)
            md5_hex, sz = out_hashes[rel_posix]
            upload_pairs.append((fp, parent_id, rel_parts[-1]))
            pair_to_rel[(parent_id, rel_parts[-1])] = (rel_posix, md5_hex, sz)

        uploaded = client.upload_files(upload_pairs, protected_ids=protected_ids)
        files_meta: Dict[str, Dict[str, Any]] = {}
        for key, (rel_posix, md5_hex, sz) in pair_to_rel.items():
            fid = _check_uploaded_meta(client, uploaded.get(key), rel_posix, sz, md5_hex)
            files_meta[rel_posix] = {"id": fid, "size": sz, "md5": md5_hex, "generation": out_gen_id}

        # 最后提交最终产物清单（保留 auth 等原始错误 kind，绝不吞掉 401）
        out_manifest: Dict[str, Any] = {
            "version": 1,
            "complete": True,
            "generation": out_gen_id,
            "prev_generation": str(prev_om.get("generation") or "") if prev_om else "",
            "run_id": run_id or "",
            "committed_at": round(float(client.clock()), 3),
            "files": files_meta,
        }
        receipt = None
        if cfg.get("automatic"):
            _check_lease(cfg)
            if before != (_stable_tree(out_dir), _stat_key(log_file)):
                raise DriveSyncError("输出或日志仍在写入", kind="io")
            out_manifest.update(version=2, attempt_id=attempt_id, job_id=cfg["job_id"], assigned_at=cfg["assigned_at"])
            hist = client.ensure_dir_path(dest_segs + ["attempts", validate_ident(attempt_id or "")])
            old, old_id = _load_manifest_by_name(client, hist, OUT_MANIFEST_NAME, tree_root=dest_root_id)
            if old and old.get("generation") == out_gen_id and old.get("files") == files_meta:
                out_manifest["committed_at"] = old["committed_at"]
                out_manifest["prev_generation"] = old["prev_generation"]
            if old != out_manifest:
                client.upload_bytes(hist, OUT_MANIFEST_NAME, json.dumps(out_manifest).encode(), existing_id=old_id)
            if _load_manifest_by_name(client, hist, OUT_MANIFEST_NAME, tree_root=dest_root_id)[0] != out_manifest:
                raise DriveSyncError("尝试清单核验失败", kind="manifest")
            receipt = dict(folder_id=dest_root_id, generation=out_gen_id, job_id=cfg["job_id"])
        if not receipt or (prev_om or {}).get("assigned_at", 0) <= cfg["assigned_at"]:
            if out_manifest != prev_om:
                client.upload_bytes(dest_root_id, OUT_MANIFEST_NAME, json.dumps(out_manifest).encode(), existing_id=prev_om_id)
            if receipt and _load_manifest_by_name(client, dest_root_id, OUT_MANIFEST_NAME)[0] != out_manifest:
                raise DriveSyncError("产物清单复核失败", kind="manifest")
        _check_lease(cfg)
        # P0-1 & R2-P1：提交前复核断点未变更且不存在未恢复的断点错误，否则严禁清错或置 final_ok=True
        now_gen, now_committed_tok, now_obs_tok, now_ckpt_err = _read_ckpt_snapshot(ckpt_dir)
        pending_ckpt_err = now_ckpt_err or snap_ckpt_err
        ckpt_unchanged = (
            now_gen == snap_gen
            and now_committed_tok == snap_committed_tok
            and now_obs_tok == snap_obs_tok
        )
        can_finalize = ckpt_unchanged and now_obs_tok == now_committed_tok and not pending_ckpt_err
        eff_final_gen = ""
        if can_finalize:
            # 无 4-Pass Seqlock 断点时落本轮已提交产物代次 out_gen_id，保 strict_aid 门禁非空；有断点时严格保留断点代次与 token
            eff_final_gen = snap_gen or ("" if snap_obs_tok else out_gen_id)
            write_sync_state(
                state_path, stage="ok", run_id=run_id, attempt_id=attempt_id, err_kind="",
                final_ok=True, final_token=snap_obs_tok, final_gen=eff_final_gen, receipt=receipt, clock=client.clock,
            )
        elif pending_ckpt_err:
            write_sync_state(
                state_path, stage="error", run_id=run_id, attempt_id=attempt_id, err_kind=pending_ckpt_err,
                ckpt_err_kind=pending_ckpt_err, final_ok=False, final_token="", final_gen="", clock=client.clock,
            )
        else:
            write_sync_state(
                state_path, stage="ok", run_id=run_id, attempt_id=attempt_id, err_kind="",
                final_ok=False, final_token="", final_gen="", clock=client.clock,
            )
        return {
            "marker": "SYNC_OUT_OK", "folder_id": dest_root_id,
            "files": len(files_meta),
            "generation": out_gen_id,
            "run_id": run_id or "",
            "attempt_id": attempt_id or "",
            "stage": "error" if pending_ckpt_err else "ok",
            "final_ok": can_finalize, **_verified_output(cfg, receipt, eff_final_gen),
        }
    except DriveSyncError as exc:
        write_sync_state(
            state_path, stage="error", run_id=run_id, attempt_id=attempt_id,
            err_kind=exc.kind, err_retryable=exc.retryable, final_ok=False, clock=client.clock,
        )
        raise
    except Exception as exc:
        write_sync_state(
            state_path, stage="error", run_id=run_id, attempt_id=attempt_id,
            err_kind="other", final_ok=False, clock=client.clock,
        )
        raise DriveSyncError(client._redact(str(exc)), kind="other") from None
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def action_push_input(client, cfg):
    """只更新约定的单个源码包，保留历史断点、产物及手工输入。"""
    directory = client.ensure_dir_path(strict_relative(cfg["relative_dir"]).split("/"))
    children = client.list_children(directory, use_cache=False)
    name = "source.tar.gz"
    if set(children).difference(MANAGED_TOP_DIRS, {name}) or children.get(name, {}).get("mimeType") == FOLDER_MIME:
        raise DriveSyncError("已有手工输入，请选用独立的 --drive 子目录", kind="conflict")
    path = win_long_path(Path(cfg["package"]))
    md5, size = compute_file_md5_and_size(path)
    _check_uploaded_meta(client, client.upload_file(path, directory, name), name, size, md5)
    return dict(marker="SYNC_INPUT_OK", bytes=size, relative_dir=cfg["relative_dir"])


def _shared_input(cfg, state):
    """仅复用仍在运行的同用户、同项目、同 Drive 来源输入。断点始终独立恢复。"""
    if not state or not state.get("prepare_append") or not cfg.get("submitted_by"):
        return None
    for slot in (state.get("slot_states") or {"first": state}).values():
        if (slot.get("workspace_protocol") != 1 or slot.get("cleaned") or slot.get("sync_mode") != "auto"
                or slot.get("project") != cfg["project"] or slot.get("submitted_by") != cfg["submitted_by"]):
            continue
        marker = VM_ROOT / "leases" / validate_ident(slot["attempt_id"]) / "input.json"
        if marker.is_file():
            source = json.loads(marker.read_text(encoding="utf-8"))
            if source["folder_id"] == cfg["folder_id"] and source["remote_spec"] == cfg["remote_spec"]:
                return source["cwd_rel"]
    return None


def public_key(pid, binding):
    """仅对池和目录身份取固定长度的路径键，不读取文件内容。"""
    data = json.dumps([pid, public_binding(binding)], sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()[:32]


def _cache_path(base, rel):
    path = base / rel
    if path.resolve() != VM_ROOT.resolve() / path.relative_to(VM_ROOT):
        raise DriveSyncError("公共缓存路径不能经链接改道", kind="fence")
    return path


def _cache_mode(path, writable=False):
    if path.is_dir():
        for parent, dirs, files in os.walk(path):
            if writable or Path(parent) != path:
                os.chmod(parent, 0o755 if writable else 0o555)
            if not writable:
                for name in files:
                    os.chmod(os.path.join(parent, name), 0o444)
    elif not writable:
        path.chmod(0o444)


class _PublicCache:
    """持池锁检查、下载、发布。租约和引用记录共用一个文件，清理租约即释放硬链接。"""

    def __init__(self, cfg):
        self.binding = public_binding(cfg["public_binding"])
        self.key = public_key(cfg["pool_id"], self.binding)
        self.items = public_assets(cfg["public"])
        self.root = _cache_path(VM_ROOT, "public/" + self.key)
        self.state = _cache_path(VM_ROOT, "public-state/" + self.key)
        self.refs = _cache_path(self.state, "refs")
        self.index = _cache_path(self.state, "ready.json")
        self.refs.mkdir(parents=True, exist_ok=True)
        self.ready = {}
        self.active = set(self.items)

    def load(self):
        if self.index.exists():
            self.ready = json.loads(self.index.read_text(encoding="utf-8"))
        for ref in self.refs.iterdir():
            if not ref.is_file() or ref.is_symlink():
                raise DriveSyncError("缓存引用无法核实", kind="fence")
            if ref.stat().st_nlink == 1:
                ref.unlink()
            else:
                self.active.update(public_assets(json.loads(ref.read_text(encoding="utf-8"))["items"]))

    @contextlib.contextmanager
    def writing(self, path):
        """仅发布或移出条目时临时开放父目录写权限。"""
        self.root.mkdir(parents=True, exist_ok=True)
        if not path.parent.exists():
            self.root.chmod(0o755)
            try:
                path.parent.mkdir()
            finally:
                self.root.chmod(0o555)
        path.parent.chmod(0o755)
        try:
            yield
        finally:
            path.parent.chmod(0o555)

    def evict(self, item):
        path = _cache_path(self.root, public_assets([item])[0])
        if path.exists():
            trash = self.state / ("discard-" + uuid.uuid4().hex)
            with self.writing(path):
                if path.is_dir():
                    path.chmod(0o755)
                os.replace(path, trash)
            if trash.is_dir():
                _cache_mode(trash, writable=True)
                shutil.rmtree(trash)
            else:
                trash.unlink()
        self.ready.pop(item, None)
        _atomic_write_json(self.index, self.ready)

    def reserve(self, size):
        candidates = sorted(self.ready.keys() - self.active, key=lambda item: self.ready[item]["last_used_at"])
        for item in [*candidates, None]:
            if shutil.disk_usage(self.state).free >= size + FREE_RESERVE:
                return
            if item is None:
                raise DriveSyncError("公共缓存空间不足，使用中的资源已保留", kind="io")
            self.evict(item)

    def fetch(self, client, cfg, item):
        category, name = item.split("/")
        parent = self.binding["shared_category_ids"][category]
        src = client.find_child(parent, name, use_cache=False)
        if not src or src.get("name") != name or src.get("mimeType") == SHORTCUT_MIME:
            raise DriveSyncError("公共资源不存在或绑定无效", kind="binding_conflict")
        folder = src["mimeType"] == FOLDER_MIME
        if not public_source(src):
            raise DriveSyncError("公共资源须为目录或普通文件", kind="binding_conflict")
        path = _cache_path(self.root, item)
        record = self.ready.get(item)
        if record and path.exists():
            if (record["source_id"] != src["id"] or folder != path.is_dir()
                    or not folder and (path.stat().st_size != int(src["size"]) or record.get("md5") != src.get("md5Checksum"))):
                raise DriveSyncError("公共资源已变化，请使用新的版本名称", kind="binding_conflict")
            record["last_used_at"] = client.clock()
            return
        if path.exists() or record:
            raise DriveSyncError("公共缓存缺少完整就绪记录", kind="conflict")
        with tempfile.TemporaryDirectory(dir=self.state) as tmp:
            target = Path(tmp) / "item"
            if folder:
                client.download_tree(src["id"], target, reserve=self.reserve)
            else:
                self.reserve(int(src["size"]))
                client.download_file(src, target)
            client._req_timeout()
            _check_prepare_identity(cfg)
            _cache_mode(target)
            with self.writing(path):
                os.replace(target, path)
                try:
                    if folder:
                        path.chmod(0o555)
                    self.ready[item] = dict(source_id=src["id"], md5=src.get("md5Checksum"), last_used_at=client.clock())
                    _atomic_write_json(self.index, self.ready)
                except OSError:
                    # 索引落盘失败时收回本次副本，下一次准备仍可重试。
                    _cache_mode(path, writable=True)
                    os.replace(path, target)
                    raise

    def prepare(self, client, cfg, stage):
        import fcntl
        with _cache_path(self.state, "cache.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _check_prepare_identity(cfg)
            bind_public(client, cfg["pool_folder_id"], self.binding)
            self.load()
            for item in self.items:
                self.fetch(client, cfg, item)
            _atomic_write_json(self.index, self.ready)
            marker = stage / "public.json"
            _atomic_write_json(marker, dict(key=self.key, items=self.items, attempt_id=cfg["attempt_id"],
                                           lease_id=cfg["lease_id"], lease_gen=cfg["lease_gen"]))
            os.link(marker, self.refs / uuid.uuid4().hex)
        return self.key


def _prepare(client, cfg):
    """仅向尚未启动的本代目录原子发布，重复准备不叠加旧输入。"""
    lease = (VM_ROOT / "leases") / validate_ident(cfg["attempt_id"])
    lease.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=lease.parent) as tmp:
        stage = Path(tmp)
        work = stage / "work"
        for path in (work, stage / "out", stage / "ckpt"):
            path.mkdir()
        result = dict(marker="SYNC_IN_OK", cwd_rel=".", input_state="skipped")
        if cfg.get("pull"):
            shared = _shared_input(cfg, _check_prepare_identity(cfg))
            args = dict(cfg, dest_dir=str(work), ckpt_dest_dir=str(stage / "ckpt"))
            if shared:
                args["remote_spec"] = ""
            result = action_pull(client, args)
            if shared:
                result.update(cwd_rel=shared, input_state="shared")
            source = dict(folder_id=cfg.get("folder_id"), remote_spec=cfg["remote_spec"],
                          cwd_rel=result["cwd_rel"], shared=bool(shared))
            (stage / "input.json").write_text(json.dumps(source), encoding="utf-8")
        if cfg.get("public"):
            result["public_key"] = _PublicCache(cfg).prepare(client, cfg, stage)
        write_sync_state(stage / "ckpt" / SYNC_STATE_FILE, stage="ok", run_id=cfg["run_id"],
                         attempt_id=cfg["attempt_id"], clock=client.clock)
        jobs = strict_relative(cfg["jobs_name"])
        for rel in (jobs, re.sub(r"\.txt$", ".env", jobs), ".logs", ".state"):
            if (work / rel).exists():
                raise DriveSyncError("项目输入占用了受管清单或日志路径", kind="conflict")
        client._req_timeout()
        _check_prepare_identity(cfg)
        _atomic_replace_dir(stage, lease, preserve_names=())
        return result


def _check_prepare_identity(cfg):
    script = (VM_ROOT / "guard") / validate_ident(cfg["run_id"]) / "guard.json"
    if cfg.get("previous_gen") is None:
        if script.exists():
            raise DriveSyncError("实例已启动，拒绝重新准备", kind="fence")
        return
    state = json.loads(script.read_text(encoding="utf-8"))
    # 追加以所有在跑尝试中的最大代次签发，根记录只是首条任务的投影。
    valid = (state.get("prepare_gen") == cfg.get("lease_gen") == cfg["previous_gen"] + 1
             if state.get("prepare_append") else state.get("cleaned") and state["lease_gen"] == cfg["previous_gen"])
    if (state.get("release_claimed") or not valid
            or state.get("vm_launch_op_id") != cfg["vm_launch_op_id"] or state.get("prepare") != cfg["attempt_id"]
            or time.monotonic() >= state["prepare_until"]):
        raise DriveSyncError("上一租约未清理或准备已过期", kind="fence")
    return state


def _bind_personal_root(client, cfg):
    """凭真实父子链锁定本人根，后续任何操作均不能走共享层。"""
    root = strip_remote_prefix(cfg["pool_root"])
    user = validate_ident(cfg["user"])
    parent = client.root_id
    for seg in root:
        parent = client.strict_folder(parent, seg, create=False)
    if parent != cfg["pool_folder_id"]:
        raise DriveSyncError("池目录绑定已变更", kind="binding_conflict")
    users = client.strict_folder(parent, "users", bound=cfg["users_id"])
    client.root_id = client.strict_folder(users, user, bound=cfg["folder_id"])
    for key in ("remote_spec", "ckpt_remote_spec", "dest_remote_spec"):
        if cfg.get(key):
            parts = enforce_user_fence(cfg[key], pool_root=cfg["pool_root"], user=user, write=True)
            cfg[key] = strict_relative("/".join(parts[len(root)+2:]))
    cfg.update(pool_root="", user="", submitted_by=user)


def _managed_action(client, action, cfg):
    """供给端重启时上一个 VM 子进程可能还在传输，跨进程锁随进程退出释放。"""
    import fcntl
    iid = validate_ident(cfg["run_id"])
    VM_ROOT.mkdir(parents=True, exist_ok=True)
    with (VM_ROOT / ("drive-" + iid + ".lock")).open("a", encoding="utf-8") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DriveSyncError("本实例已有同步在执行", kind="busy") from None
        if action == "prepare":
            _check_prepare_identity(cfg)
        elif action in ("push_ckpt", "push_out"):
            if not cfg.get("vm_launch_op_id"):
                raise DriveSyncError("受管同步缺少启动身份", kind="fence")
            _check_lease(cfg)
        else:
            raise DriveSyncError("受管同步动作无效", kind="fence")
        _bind_personal_root(client, cfg)
        if action in ("prepare", "push_ckpt") and cfg.get("ckpt_remote_spec") != remote_ckpt_dir(
                cfg["remote_spec"], cfg["job_id"]):
            raise DriveSyncError("断点目录与任务编号不符", kind="fence")
        if action == "prepare":
            return _prepare(client, cfg)
        if action == "push_ckpt":
            return action_push_ckpt(client, cfg)
        return action_push_out(client, cfg)


def run_action(payload: Dict[str, Any], *, opener: Optional[urllib.request.OpenerDirector] = None,
               monotonic: Callable[[], float] = time.monotonic, progress: Callable[[], None] = _silent) -> Dict[str, Any]:
    """统一执行入口：令牌优先取内存环境变量 TOKEN_ENV_KEY，其次取 payload，执行完立即擦除。"""
    action = str(payload.get("action") or "").strip()
    token = (os.environ.pop(TOKEN_ENV_KEY, "") or str(payload.pop("access_token", "") or "")).strip()
    budget = payload.get("deadline_s")
    deadline = monotonic() + float(budget) if budget is not None else None
    client = DriveV3Client(
        access_token=token, deadline=deadline, monotonic=monotonic, progress=progress, managed=bool(payload.get("automatic")),
        root_folder_id=str(payload.get("root_folder_id") or ""),
        team_drive=str(payload.get("team_drive") or ""),
        opener=opener, strict_paths=bool(payload.get("automatic")), quota_project=payload.get("quota_project", ""),
        max_workers=int(payload.get("max_workers") or DEFAULT_WORKERS),
    )
    if payload.get("automatic"):
        return _managed_action(client, action, payload)
    if action == "pull":
        return action_pull(client, payload)
    if action == "push_ckpt":
        return action_push_ckpt(client, payload)
    if action == "push_out":
        return action_push_out(client, payload)
    raise DriveSyncError(f"未知同步动作：{action!r}", kind="other")


def main(monotonic: ClockFn = time.monotonic) -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            raise DriveSyncError("输入载荷须为 JSON 对象", kind="other")
        progress = _heartbeat(monotonic) if payload.get("automatic") else _silent
        res = run_action(payload, monotonic=monotonic, progress=progress)
        print(json.dumps({"ok": True, **res}, ensure_ascii=True))
        return 0
    except DriveSyncError as exc:
        print(json.dumps({"ok": False, "error": str(exc), "kind": exc.kind,
                          "retryable": exc.retryable, "status": exc.status}, ensure_ascii=True))
        return 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": redact_secrets(str(exc)), "kind": "other"}, ensure_ascii=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
