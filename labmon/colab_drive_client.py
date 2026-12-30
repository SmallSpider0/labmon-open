"""本机 Drive 容量读数、目录扫描与按账号和根目录隔离的缓存。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any, Iterable

from . import colab_drive_sync as CDS
from .colab_drive_fields import DRIVE_SCAN_COOL_S, DRIVE_SHARED_DIRS, _norm_drive_scan
from .ephemeral_fields import EphemeralError, HOST_ID_RE, _fnum
from .state import load_json, save_json, state_root
from .worker.pure import GIB

DRIVE_SCAN_DELTA_BYTES = 64 * 1024 * 1024    # 64 MiB：live = used - trashed 变动满此门槛才触发重扫（#712）
DRIVE_SCAN_TIMEOUT_S = 30                    # Drive v3 列表扫描独立短超时（秒，#712/#1239）
DRIVE_SCAN_MAX_ENTRIES = 50_000              # 个人与池目录共用条目上限
POOL_ASSETS = CDS.asset_categories("pool")


def _nonneg_bytes(val: object) -> int | None:
    """将 Drive API 返回的非负字节数（支持字符串或数值）转为 int；非法、bool 或负数返回 None。"""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val if val >= 0 else None
    if isinstance(val, str):
        try:
            s = val.strip()
            if s.isdecimal():
                return int(s)
            return _rounded_bytes(float(s))
        except ValueError:
            return None
    return _rounded_bytes(val) if isinstance(val, float) else None


def _rounded_bytes(x: float) -> int | None:
    if not math.isfinite(x) or x < 0:
        return None
    return int(round(x))


def _drive_cache_file() -> Path:
    """客户端本机 Drive 门控扫描缓存文件（仅存脱敏汇总与门控水位，绝不存原始路径或凭据，#712）。"""
    return state_root() / "colab_drive_cache.json"


def _drive_scan_cool_s() -> float:
    raw = os.environ.get("LABMON_DRIVE_SCAN_COOL_S")
    if raw:
        try:
            v = float(raw)
            if math.isfinite(v) and v >= 0:
                return v
        except ValueError:
            pass
    return float(DRIVE_SCAN_COOL_S)


def _should_scan_drive(
    cache_entry: dict | None,
    live_bytes: int | None,
    *,
    now: float,
    force: bool = False,
    cool_s: float = DRIVE_SCAN_COOL_S,
    delta_bytes: int = DRIVE_SCAN_DELTA_BYTES,
) -> bool:
    """方案 D 门控扫描判定（唯一实现，#712）：
    1. 显式 --scan-drive（force=True）立即触发；
    2. 无 live_bytes 时不自动触发；
    3. 无有效本地缓存时触发首次扫描；
    4. |live - last_live| >= 64 MiB 且距上次扫描满冷却（默认 45 分钟）时触发。"""
    if force:
        return True
    if live_bytes is None:
        return False
    if not isinstance(cache_entry, dict) or not isinstance(cache_entry.get("scan"), dict):
        return True
    last_live = _nonneg_bytes(cache_entry.get("live_bytes"))
    last_at = _fnum(cache_entry.get("scanned_at"))
    if last_live is None or last_at is None:
        return True
    return abs(live_bytes - last_live) >= delta_bytes and (now - last_at) >= cool_s


def _entry_size_bytes(item: dict[str, Any]) -> int:
    raw_sz = item.get("Size") if "Size" in item else item.get("size")
    return _nonneg_bytes(raw_sz) or 0


def _entry_is_dir(item: dict[str, Any]) -> bool:
    if item.get("IsDir") is True:
        return True
    return str(item.get("mimeType") or "") == CDS.FOLDER_MIME


def apply_pool_membership(
    pool_summary: dict[str, Any],
    members: Iterable[str] | None,
    *,
    trashed_bytes: int | None = None,
) -> dict[str, Any]:
    """根据最新成员列表重算缓存命中池摘要的 in_pool 离池标记并刷新 trash 字节数。"""
    out = dict(pool_summary)
    if trashed_bytes is not None:
        out["trash"] = int(trashed_bytes)
    raw_users = out.get("by_user")
    if isinstance(raw_users, dict) and members is not None:
        member_set = {CDS.validate_ident(m, "成员用户名") for m in members if str(m or "").strip()}
        rebuilt: dict[str, dict[str, Any]] = {}
        for uname, uobj in raw_users.items():
            if isinstance(uobj, dict):
                rebuilt[uname] = dict(uobj, in_pool=(uname in member_set))
        out["by_user"] = rebuilt
    return out


def _gib(size):
    return round(size / GIB, 2) if size is not None else None


def quota_fields(about, quiet):
    sq = about.get("storageQuota") if isinstance(about, dict) else None
    total_b = _nonneg_bytes(sq.get("limit")) if isinstance(sq, dict) else None
    if not isinstance(sq, dict) or total_b is None:
        if not quiet:
            print("[labmon] Google Drive 未返回有限总容量（limit），跳过 Drive 额度", file=sys.stderr)
        return None
    used_b = _nonneg_bytes(sq.get("usage"))
    if used_b is None:
        used_b = _nonneg_bytes(sq.get("usageInDrive"))
    trashed_b = _nonneg_bytes(sq.get("usageInDriveTrash"))
    free_b = max(0, total_b - used_b) if used_b is not None else None
    live_b = max(0, used_b - (trashed_b or 0)) if used_b is not None else None
    out: dict = {
        "remote": "drive",
        "total_bytes": total_b,
        "used_bytes": used_b,
        "trash_bytes": trashed_b,
        "total_gb": _gib(total_b),
        "used_gb": _gib(used_b),
        "trash_gb": _gib(trashed_b),
        "free_gb": _gib(free_b),
    }
    return out, live_b


class DriveScanCache:
    """只接受当前目录绑定和交付目标下的完整扫描。"""

    def __init__(self, identity, root_id, roots, pool_root, drive_targets):
        key = json.dumps([identity, root_id, roots, pool_root], sort_keys=True)
        self.key = "v3:" + hashlib.sha256(key.encode()).hexdigest()
        self.targets_sig = hashlib.sha256(json.dumps(drive_targets or {}, sort_keys=True).encode()).hexdigest()
        self.pool_root = pool_root
        self.path = _drive_cache_file()
        raw = load_json(self.path, {})
        self.entries = {k: v for k, v in raw.items() if k.startswith("v3:")} if isinstance(raw, dict) else {}
        self.entry, self.scan = self._validated(self.entries.get(self.key))

    def _validated(self, entry):
        if not isinstance(entry, dict) or entry.get("targets_sig") != self.targets_sig:
            return None, None
        if not isinstance(entry.get("scan"), dict):
            return None, None
        try:
            scan = _norm_drive_scan(entry["scan"])
        except EphemeralError:
            return None, None
        if self.pool_root and scan is not None and not isinstance(scan.get("pool_summary"), dict):
            return None, None
        return entry, scan

    def due(self, live_bytes, now, force, cool_s):
        cool = _drive_scan_cool_s() if cool_s is None else float(cool_s)
        return _should_scan_drive(self.entry, live_bytes, now=now, force=force, cool_s=cool)

    def save(self, scan, live_bytes, now):
        self.entries[self.key] = {
            "live_bytes": live_bytes,
            "scanned_at": round(now, 3),
            "pool_root": self.pool_root,
            "targets_sig": self.targets_sig,
            "scan": scan,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            save_json(self.path, self.entries)
        except OSError:
            pass

    def fallback(self, pool_members, trashed_b):
        if self.scan is None:
            return None
        scan_res = dict(self.scan)
        if trashed_b is not None:
            scan_res["trashed_gb"] = round(trashed_b / GIB, 3)
        if isinstance(scan_res.get("pool_summary"), dict):
            scan_res["pool_summary"] = apply_pool_membership(
                scan_res["pool_summary"], pool_members, trashed_bytes=trashed_b,
            )
        return scan_res


def _drive_roots(client, root, deadline):
    paths = ["labmon"]
    if root and root != "labmon":
        paths.append(root)
    return {path: client.scan_root_id(path.split("/"), deadline=deadline) for path in paths}


def _drive_scan_names(prefix, *, pool):
    """固定层只查目录名。动态层才列子项，非法成员名不下钻。"""
    if not pool:
        return None if prefix else ("projects", *DRIVE_SHARED_DIRS)
    if not prefix:
        return ("users", "shared")
    if prefix == "shared":
        return sorted(POOL_ASSETS)
    parts = prefix.split("/")
    if parts[0] == "users" and len(parts) == 2:
        return ("projects", "incoming") if HOST_ID_RE.fullmatch(parts[1]) else ()
    return None


def member_folders(entries):
    """键为实际用户名。重名或无 ID 的目录只汇总占用。"""
    folders = {}
    for item in entries:
        if not _entry_is_dir(item):
            continue
        parts = item["Path"].split("/")
        if len(parts) == 2 and parts[0] == "users" and CDS._IDENT_RE.fullmatch(parts[1]):
            user = parts[1]
            folders[user] = None if user in folders else item.get("ID")
    return folders


class ScanReader:
    """所有根和交付目录共用同一截止时刻与条目余量。"""

    def __init__(self, client, deadline, max_entries):
        self.client = client
        self.deadline = deadline
        self.remaining = max_entries

    def read(self, path, fid, pool=False, custom=False):
        if not fid:
            return []
        if time.monotonic() >= self.deadline:
            raise ValueError("扫描超时")
        entries, err = self.client.list_tree_entries(
            path.split("/"), start_id=fid, max_entries=self.remaining, timeout_s=self.deadline - time.monotonic(),
            names_for=None if custom else lambda prefix: _drive_scan_names(prefix, pool=pool),
        )
        if err or entries is None or len(entries) > self.remaining:
            raise ValueError("扫描未完成")
        self.remaining -= len(entries)
        return entries

    def add_targets(self, entries, drive_targets):
        for user, fid in member_folders(entries).items():
            if fid and drive_targets:
                self._add_user_targets(entries, user, fid, drive_targets.get(fid, []))

    def _add_user_targets(self, entries, user, fid, targets):
        counted = {"projects", "incoming"}
        for path in sorted(set(targets)):
            parts = CDS.strict_relative(path).split("/")
            if any("/".join(parts[:i]) in counted for i in range(1, len(parts)+1)):
                continue
            target = self.client.scan_root_id(parts, parent=fid, deadline=self.deadline)
            rows = self.read(path, target, custom=True)
            size = sum(_entry_size_bytes(r) for r in rows if not _entry_is_dir(r))
            entries.append(dict(Path=f"users/{user}/其他", Size=size))
            counted.add(path)
