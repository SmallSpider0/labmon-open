"""Drive 心跳、容量、目录和走势的白名单校验。读写快照与客户端缓存共用。"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, cast

from . import colab_drive_sync as CDS
from .ephemeral_fields import EphemeralError, HOST_ID_RE, _fnum, _clean_text, _num

DRIVE_KEYS = ("total_gb", "used_gb", "trash_gb", "free_gb")
DRIVE_FULL_PCT = 90.0            # labmon status：Drive 用量到这个百分比提示回收站占多少（#700）
DRIVE_SCAN_COOL_S = 45 * 60                  # 45 分钟默认扫描冷却（LABMON_DRIVE_SCAN_COOL_S 可覆盖，#712）
DRIVE_SHARED_DIRS = CDS.asset_categories("personal")
DRIVE_SHARED_SET = frozenset(DRIVE_SHARED_DIRS)
DRIVE_SCAN_SCOPES = frozenset({"full", "labmon_only"})
DRIVE_PROJECTS_MAX = 64                      # 仅限制明细行数，保留项目精确总量
DRIVE_HISTORY_KEEP_S = 30 * 86400            # Drive 走势保留 30 天（#712）
DRIVE_HISTORY_STEP_S = 3600                  # 常规每小时记 1 点（#712）
DRIVE_HISTORY_MIN_GAP_S = 300                # 显著变动时最短追加间隔 5 分钟（#712）
DRIVE_HISTORY_DELTA_GB = 0.06                # 约 64 MiB（#712）
DRIVE_HISTORY_MAX = 200                      # 最多保留 200 个走势点（#712）
DRIVE_SYNC_STAGES = frozenset({"idle", "pulling", "pushing_ckpt", "pushing_out", "ok", "error"})
DRIVE_SYNC_ERR_KINDS = frozenset({"auth", "rate_limit", "network", "fence", "seqlock", "manifest", "io", "other"})
POOL_USERS_MAX = 256
POOL_PROJECTS_PER_USER_MAX = 128
DRIVE_PUBLIC_DIRS = CDS.asset_categories("detail")
SUBDIR_LIMIT = 20


def _rank_subdirs(ordered, keep=None):
    """按字节排名或保留合并后入选的名字，其余连同匿名项只计一次。"""
    if keep is None:
        names = [row["name"] for row in ordered if row["name"] != "其他"]
        keep = set(names[:SUBDIR_LIMIT])
    top, rest = [], []
    for row in ordered:
        if row["name"] in keep and row["name"] != "其他":
            top.append(row)
        else:
            rest.append(row)
    if rest:
        top.append(dict(name="其他", bytes=sum(r["bytes"] for r in rest), files=sum(r["files"] for r in rest)))
    return top


def _dir_counts(item):
    def count(value):
        return value if type(value) is int and 0 <= value < 2**63 else 0

    return {k: count(item.get(k)) for k in ("bytes", "files")}


def _dir_order(row):
    return row["name"] == "其他", -row["bytes"], row["name"]


def _subdirs(children, rank):
    if isinstance(children, dict):
        children = list(children.values())
    parts = {}
    for child in children if isinstance(children, list) else ():
        if not isinstance(child, dict):
            continue
        key = child.get("name")
        if not isinstance(key, str) or not CDS._IDENT_RE.fullmatch(key):
            key = "其他"
        part = parts.setdefault(key, dict(name=key, bytes=0, files=0))
        for k, v in _dir_counts(child).items():
            part[k] += v
    ordered = sorted(parts.values(), key=_dir_order)
    return _rank_subdirs(ordered) if rank else ordered


def _visible_dir(name, public, visible):
    if not isinstance(name, str):
        return False
    if name == "其他":
        return True
    return bool(CDS._IDENT_RE.fullmatch(name)) and (not public or name in visible)


def drive_dirs(rows, *, public=False, rank=True, member=False):
    """采集与读写快照共用的目录白名单、排序及长尾合并。"""
    visible = CDS.asset_categories("member") if member else DRIVE_PUBLIC_DIRS
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if not _visible_dir(name, public, visible):
            continue
        children = [] if public and name == "其他" else row.get("subdirs")
        result.append(dict(name=name, subdirs=_subdirs(children, rank), **_dir_counts(row)))
    return sorted(result, key=_dir_order)[:POOL_PROJECTS_PER_USER_MAX]


def merge_dirs(personal, pooled):
    """本人两处同名目录合并显示，沿用子目录排序和长尾口径。"""
    merged = {}
    for row in personal + pooled:
        group = merged.setdefault(row["name"], dict(name=row["name"], bytes=0, files=0, subdirs=[]))
        group["bytes"] += row["bytes"]
        group["files"] += row["files"]
        group["subdirs"].extend(row["subdirs"])
    return drive_dirs(merged.values())


def owner_summary(summary):
    """看板与本机预演共用。成员只保留总量和在池状态。"""
    safe = {k: summary[k] for k in ("shared", "trash", "at", "truncated", "incoming_bytes") if k in summary}
    safe["by_user"] = {name: dict(bytes=row["bytes"], in_pool=row.get("in_pool", True),
                                 **({"incoming_bytes": row["incoming_bytes"]} if "incoming_bytes" in row else {}))
                       for name, row in summary.get("by_user", {}).items()}
    return safe


def _compact_row(row, keep):
    children = row.get("subdirs") or []
    if len(children) <= SUBDIR_LIMIT:
        return
    row["subdirs"] = _rank_subdirs(children, keep)


def _subdir_names(rows):
    return {c["name"] for c in merge_dirs(rows, [])[0]["subdirs"]}


def _compact_subdirs(scan, pool, owner):
    """先按合并字节确定入选名称，再分别压缩两侧。未知池主时保留各候选的并集。"""
    users = pool.get("by_user", {})
    for key in ("project_dirs", "shared_dirs"):
        local = {r["name"]: r for r in scan.get(key, [])}
        selected = {k: _subdir_names([r]) for k, r in local.items()}
        sources = users.items() if key == "project_dirs" else [(owner, pool)]
        _compact_sources(key, sources, local, selected, owner)
        for name, row in local.items():
            _compact_row(row, selected[name])


def _compact_sources(key, sources, local, selected, owner):
    for user, source in sources:
        for row in source.get(key, []):
            name = row["name"]
            keep = _subdir_names([row])
            if name in local and (not owner or user.lower() == owner.lower()):
                combined = _subdir_names([local[name], row])
                keep.update(combined)
                selected[name].update(combined)
            _compact_row(row, keep)


def _smallest_first(groups):
    rows = [(row, group[key]) for group in groups for key in ("project_dirs", "shared_dirs")
            for row in group.get(key, [])]
    rows.sort(key=lambda pair: (pair[0]["bytes"], pair[0]["name"]))
    return rows


@dataclass(frozen=True)
class _DetailBudget:
    max_bytes: int
    compact: bool

    @property
    def separator(self):
        return 1 if self.compact else 2

    def size(self, obj):
        separators = (",", ":") if self.compact else None
        return len(json.dumps(obj, ensure_ascii=False, separators=separators).encode())

    def trim_rows(self, groups, excess):
        rows = _smallest_first(groups)
        for row, _ in rows:
            if excess <= 0:
                return True
            if row.get("subdirs"):
                excess -= self.size(row["subdirs"]) - 2
                row["subdirs"] = []
        for row, group_rows in rows:
            if excess <= 0:
                return True
            excess -= self.size(row) + (0 if len(group_rows) == 1 else self.separator)
            group_rows.remove(row)
        return excess <= 0

    def trim_users(self, pool, groups, owner, payload):
        users = pool.get("by_user", {})
        for group in groups:
            for key in ("projects", "project_dirs", "shared_dirs"):
                group.pop(key, None)
        if self.size(payload) <= self.max_bytes:
            return
        pool["by_user_truncated"] = True
        excess = self.size(payload) - self.max_bytes
        for user in sorted(users, key=lambda u: (u.lower() == owner.lower(), users[u]["bytes"], u)):
            if excess <= 0:
                break
            row = users.pop(user)
            excess -= self.size({user: row}) - 2 + (0 if not users else self.separator)
            if "other" in pool:
                previous = pool["other"]
                pool["other"] += row["bytes"]
                excess += self.size(pool["other"]) - self.size(previous)


def _prepare_details(scan, pool, owner):
    for key, field in (("projects_bytes", "project_dirs"), ("shared_bytes", "shared_dirs")):
        if field in scan and key not in scan:
            scan[key] = sum(row["bytes"] for row in scan[field])
    _compact_subdirs(scan, pool, owner)


def trim_drive_details(payload, scan, pool, budget, *, owner="", compact=False):
    """客户端上报和看板存储共用。先去重复映射、再舍弃小目录明细，最后逐行裁剪。"""
    limit = _DetailBudget(budget, compact)
    if limit.size(payload) <= budget:
        return
    users = pool.get("by_user", {})
    groups = [scan, pool, *users.values()]
    for group in groups:
        if "project_dirs" in group:
            group.pop("projects", None)
    if limit.size(payload) <= budget:
        return
    if scan:
        _prepare_details(scan, pool, owner)
        if limit.size(payload) <= budget:
            return
    _truncate_details(payload, scan, pool, owner, groups, limit)


def _truncate_details(payload, scan, pool, owner, groups, limit):
    users = pool.get("by_user", {})
    scan["truncated"] = True
    if pool:
        pool["truncated"] = True
        pool.setdefault("users_bytes", sum(u["bytes"] for u in users.values()))
    if limit.trim_rows(groups, limit.size(payload) - limit.max_bytes):
        return
    limit.trim_users(pool, groups, owner, payload)


def normalize_dirs(raw, out):
    # 持久化和传输时保留合并候选，按查看者合并后再排前 20。
    if raw.get("truncated") is True:
        out["truncated"] = True
    for key in ("project_dirs", "shared_dirs"):
        if isinstance(raw.get(key), list):
            out[key] = drive_dirs(raw[key], public=key == "shared_dirs", rank=False)


def copy_folder_id(raw, out):
    fid = raw.get("folder_id")
    if CDS.valid_drive_id(fid):
        out["folder_id"] = fid


def _nonneg_int(val: object, label: str, *, allow_none: bool = False) -> int | None:
    if val is None:
        if allow_none:
            return None
        raise ValueError(f"{label} 不能为空")
    if type(val) is int and val >= 0:
        return val
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or val < 0:
        raise ValueError(f"{label} 须为非负整数")
    return int(round(float(val)))


def _user_projects(uname, projects):
    projs: dict[str, int] = {}
    for pname, pval in list(projects.items())[:POOL_PROJECTS_PER_USER_MAX]:
        if isinstance(pname, str) and CDS._IDENT_RE.fullmatch(pname):
            pb = _nonneg_int(pval, f"pool_summary.by_user.{uname}.projects.{pname}")
            assert pb is not None
            projs[pname] = pb
    return projs


def _user_summary(uname, uobj):
    if not isinstance(uname, str) or not CDS._IDENT_RE.fullmatch(uname):
        raise ValueError(f"pool_summary.by_user 用户名不合法：{uname!r}")
    if not isinstance(uobj, dict):
        raise ValueError(f"pool_summary.by_user.{uname} 须为对象")
    ub = _nonneg_int(uobj.get("bytes", 0), f"pool_summary.by_user.{uname}.bytes")
    assert ub is not None
    in_pool = uobj.get("in_pool", True)
    if not isinstance(in_pool, bool):
        raise ValueError(f"pool_summary.by_user.{uname}.in_pool 须为布尔值")
    entry: dict[str, Any] = {"bytes": ub, "in_pool": in_pool}
    if isinstance(uobj.get("projects"), dict):
        entry["projects"] = _user_projects(uname, uobj["projects"])
    if "incoming_bytes" in uobj:
        entry["incoming_bytes"] = _nonneg_int(uobj["incoming_bytes"], "incoming_bytes")
    copy_folder_id(uobj, entry)
    normalize_dirs(uobj, entry)
    return entry


def _pool_users(raw_users):
    if raw_users is None:
        raw_users = {}
    if not isinstance(raw_users, dict):
        raise ValueError("pool_summary.by_user 须为对象")
    if len(raw_users) > POOL_USERS_MAX:
        raise ValueError(f"pool_summary.by_user 最多 {POOL_USERS_MAX} 项")
    return {name: _user_summary(name, row) for name, row in raw_users.items()}


def normalize_pool_drive_summary(raw: object) -> dict[str, Any] | None:
    """服务端白名单校验池 Drive 按人 + 共用资产汇总（供 _norm_drive_scan 复用）。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("pool_summary 须为对象")
    shared = _nonneg_int(raw.get("shared", 0), "pool_summary.shared")
    assert shared is not None
    trash = _nonneg_int(raw.get("trash"), "pool_summary.trash", allow_none=True)
    other = _nonneg_int(raw.get("other", 0), "pool_summary.other")
    assert other is not None
    by_user = _pool_users(raw.get("by_user"))
    out: dict[str, Any] = {
        "shared": shared,
        "by_user": by_user,
        "trash": trash,
        "other": other,
        "total": shared + other + sum(u["bytes"] for u in by_user.values()),
    }
    normalize_dirs(raw, out)
    if "incoming_bytes" in raw:
        out["incoming_bytes"] = _nonneg_int(raw["incoming_bytes"], "incoming_bytes")
    if "users_bytes" in raw:
        out["users_bytes"] = _nonneg_int(raw["users_bytes"], "pool_summary.users_bytes")
    if raw.get("by_user_truncated") is True:
        out["by_user_truncated"] = True
    if isinstance(raw.get("pool_root"), str) and raw["pool_root"].strip():
        out["pool_root"] = CDS.sanitize_rel_path(raw["pool_root"])[:128]
    return out


def _sync_labels(raw, out):
    st = raw.get("stage")
    if isinstance(st, str) and st.strip().lower() in DRIVE_SYNC_STAGES:
        out["stage"] = st.strip().lower()
    for k, lim in (("observed_token", 128), ("committed_token", 128), ("final_token", 128), ("final_gen", 96), ("token", 128), ("last_gen", 96), ("run_id", 96), ("attempt_id", 96)):
        v = raw.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()[:lim]
    for k in ("err_kind", "ckpt_err_kind"):
        ek = raw.get(k)
        if isinstance(ek, str) and ek.strip().lower() in DRIVE_SYNC_ERR_KINDS:
            out[k] = ek.strip().lower()


def _norm_drive_sync(raw: object) -> dict | None:
    """校验临时 Agent 心跳上报的 Google Drive 同步状态（唯一实现，#1172）：仅收白名单字段，绝不含令牌。"""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    _sync_labels(raw, out)
    if isinstance(raw.get("final_ok"), bool):
        out["final_ok"] = raw["final_ok"]
    upd = _fnum(raw.get("updated_at"))
    if upd is not None and upd >= 0:
        out["updated_at"] = round(upd, 3)
    return out or None


def _scan_projects(raw_proj):
    if raw_proj is None:
        raw_proj = {}
    if not isinstance(raw_proj, dict):
        raise EphemeralError(400, "drive.scan.projects 须为对象")
    if len(raw_proj) > DRIVE_PROJECTS_MAX:
        raise EphemeralError(400, f"drive.scan.projects 最多 {DRIVE_PROJECTS_MAX} 项")
    projects: dict[str, float] = {}
    for k, v in raw_proj.items():
        if not isinstance(k, str) or not HOST_ID_RE.fullmatch(k):
            raise EphemeralError(400, f"drive.scan.projects 项目名不合法：{k!r}")
        nv = _num(v, f"drive.scan.projects.{k}", lo=0.0, hi=1e9, allow_none=False)
        projects[k] = round(nv, 3)
    return projects


def _scan_shared(raw_shared):
    if raw_shared is None:
        raw_shared = {}
    if not isinstance(raw_shared, dict):
        raise EphemeralError(400, "drive.scan.shared 须为对象")
    for k in raw_shared:
        if not isinstance(k, str) or k not in DRIVE_SHARED_SET:
            raise EphemeralError(400, f"drive.scan.shared 仅支持白名单目录，不接受：{k!r}")
    shared: dict[str, float] = {}
    for k in DRIVE_SHARED_DIRS:
        if k in raw_shared and raw_shared[k] is not None:
            nv = _num(raw_shared[k], f"drive.scan.shared.{k}", lo=0.0, hi=1e9, allow_none=False)
            shared[k] = round(nv, 3)
        else:
            shared[k] = 0.0
    return shared


def _copy_bytes(raw, out, keys):
    for key in keys:
        if type(raw.get(key)) is int and 0 <= raw[key] < 2**63:
            out[key] = raw[key]


def _scan_details(raw, res):
    normalize_dirs(raw, res)
    _copy_bytes(raw, res, ("projects_bytes", "shared_bytes"))
    if raw.get("pool_summary") is not None:
        try:
            ps = normalize_pool_drive_summary(raw["pool_summary"])
        except ValueError as exc:
            raise EphemeralError(400, str(exc)) from None
        if ps is not None:
            res["pool_summary"] = ps


def _norm_drive_scan(raw: object, *, max_at: float | None = None) -> dict | None:
    """校验脱敏后的 Google Drive 占用分布汇总（唯一实现，#712）：严格白名单，绝不接收非白名单目录或私有文件名。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EphemeralError(400, "drive.scan 须为对象或 null")
    scope = raw.get("scope")
    if not isinstance(scope, str) or scope not in DRIVE_SCAN_SCOPES:
        raise EphemeralError(400, "drive.scan.scope 只接受 full 或 labmon_only")
    sat = _num(raw.get("at"), "drive.scan.at", lo=0.0, allow_none=False)
    if max_at is not None and sat > max_at:
        sat = max_at
    projects = _scan_projects(raw.get("projects"))
    shared = _scan_shared(raw.get("shared"))
    other_gb = _num(raw.get("other_drive_gb"), "drive.scan.other_drive_gb", lo=0.0, hi=1e9)
    trashed_gb = _num(raw.get("trashed_gb"), "drive.scan.trashed_gb", lo=0.0, hi=1e9)
    res: dict[str, Any] = {
        "at": round(sat, 3),
        "scope": scope,
        "projects": projects,
        "shared": shared,
        "other_drive_gb": round(other_gb, 3) if other_gb is not None else None,
        "trashed_gb": round(trashed_gb, 3) if trashed_gb is not None else None,
    }
    _scan_details(raw, res)
    return res


def _history_point(item):
    if not isinstance(item, dict):
        return None
    ts = _fnum(item.get("t"))
    if ts is None or ts <= 0:
        return None
    pt: dict = {"t": round(ts)}
    has_val = False
    for k in ("used_gb", "trash_gb", "free_gb", "total_gb"):
        v = _fnum(item.get(k))
        if v is not None and v >= 0:
            pt[k] = round(v, 2)
            has_val = True
        else:
            pt[k] = None
    return pt if has_val else None


def _norm_drive_history(raw: object) -> list[dict]:
    """宽容校验落盘的 Drive 历史走势点列表（丢弃损坏项，按时刻升序，最多保留 DRIVE_HISTORY_MAX 项，#712）。"""
    if not isinstance(raw, list):
        return []
    pts = [p for item in raw if (p := _history_point(item))]
    pts.sort(key=lambda x: x["t"])
    return pts[-DRIVE_HISTORY_MAX:]


def _history_changed(pt, last):
    return any(
        abs((pt[k] or 0.0) - (last.get(k) or 0.0)) >= DRIVE_HISTORY_DELTA_GB
        for k in ("used_gb", "trash_gb", "total_gb")
    )


def _append_drive_history(prev_hist: list[dict], dr: dict, t: float) -> list[dict]:
    """服务端维护个人 Drive 历史走势点（唯一实现，#712）：保留近 30 天、最多 DRIVE_HISTORY_MAX 点；
    每小时记 1 点，或 used/trash/total 变动 >= DRIVE_HISTORY_DELTA_GB（约 64 MiB）时追加/更新。"""
    cutoff = t - DRIVE_HISTORY_KEEP_S
    hist = [dict(p) for p in prev_hist if p["t"] >= cutoff]
    if dr.get("used_gb") is None and dr.get("total_gb") is None:
        return hist[-DRIVE_HISTORY_MAX:]
    pt = {
        "t": round(t),
        "used_gb": dr.get("used_gb"),
        "trash_gb": dr.get("trash_gb"),
        "free_gb": dr.get("free_gb"),
        "total_gb": dr.get("total_gb"),
    }
    _record_point(hist, pt)
    return hist[-DRIVE_HISTORY_MAX:]


def _record_point(hist, pt):
    if not hist:
        hist.append(pt)
        return
    last = hist[-1]
    dt = pt["t"] - last["t"]
    if dt < 0:
        return
    changed = _history_changed(pt, last)
    if dt >= DRIVE_HISTORY_STEP_S or (changed and dt >= DRIVE_HISTORY_MIN_GAP_S):
        hist.append(pt)
    elif changed:
        hist[-1] = pt


def _merge_scan(raw, out, prev, at):
    max_at = (at + 60.0) if at is not None else None
    if raw.get("scan") is not None:
        out["scan"] = _norm_drive_scan(raw["scan"], max_at=max_at)
    elif "scan" not in raw and isinstance(prev, dict) and prev.get("remote") == out["remote"] and isinstance(prev.get("scan"), dict):
        try:
            out["scan"] = _norm_drive_scan(prev["scan"])
        except EphemeralError:
            pass


def _quota_fields(raw):
    out: dict = {"remote": _clean_text(raw.get("remote"), "drive.remote", 64)}
    for k in DRIVE_KEYS:
        v = _num(raw.get(k), f"drive.{k}", lo=0.0, hi=1e9)
        out[k] = round(v, 2) if v is not None else None
    _copy_bytes(raw, out, ("total_bytes", "used_bytes", "trash_bytes"))
    return out


def _norm_drive(raw: object, *, at: float | None, prev: dict | None = None, keep_history: bool = False) -> dict | None:
    """个人 Drive 额度与脱敏占用分布（labmon colab sync 经本机纯 Python Drive v3 推来，#700、#712、#1239）：
    {remote, total_gb, used_gb, trash_gb, free_gb, at, scan?, history?}，GiB；null 清掉。
    prev：同远端旧记录，本次未带 scan 时沿用旧 scan；keep_history：读落盘文件时保留已存的 history。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EphemeralError(400, "drive 须为对象或 null")
    out = _quota_fields(raw)
    if all(out[k] is None for k in DRIVE_KEYS):
        return None
    a = _num(at, "drive.at", lo=0.0) if at is not None else None
    out["at"] = round(a, 3) if a is not None else None
    _merge_scan(raw, out, prev, a)
    if keep_history:
        hist = _norm_drive_history(raw.get("history"))
        if hist:
            out["history"] = hist
    return out


def drive_patch(body, prev_dr, t):
    """在池写事务中合并同一远端的扫描结果与走势。"""
    patch = dict(body)
    raw_dr = body["drive"]
    dr = _norm_drive(raw_dr, at=t, prev=prev_dr)
    if dr is not None:
        same_remote = isinstance(prev_dr, dict) and prev_dr.get("remote") == dr.get("remote")
        prev_hist = _norm_drive_history(cast(dict, prev_dr).get("history")) if same_remote else []
        dr["history"] = _append_drive_history(prev_hist, dr, t)
        ps_cand = raw_dr.get("pool_summary") if isinstance(raw_dr, dict) else None
        if ps_cand is None and isinstance(dr.get("scan"), dict):
            ps_cand = dr["scan"].pop("pool_summary", None)
        if ps_cand is not None or ("scan" in raw_dr and raw_dr["scan"] is None):
            patch.setdefault("drive_summary", ps_cand)
    patch["drive"] = dr
    return patch


def drive_text(dr: dict | None, fmt_time) -> str | None:
    """Drive 额度的一行（labmon status，#700）：总、已用、回收站、剩余与读数时刻；用量到 DRIVE_FULL_PCT 提示回收站占多少。"""
    if not dr or dr.get("total_gb") is None:
        return None
    tot, used, trash, free = dr["total_gb"], dr.get("used_gb"), dr.get("trash_gb"), dr.get("free_gb")
    s = f"Drive（{dr.get('remote') or '?'}）：共 {tot:.1f} GiB" + (f"，已用 {used:.1f}" if used is not None else "") \
        + (f"（其中回收站 {trash:.1f}）" if trash else "") + (f"，剩 {free:.1f} GiB" if free is not None else "") \
        + (f"；{fmt_time(dr['at'])} 读数" if dr.get("at") else "")
    return s + _capacity_warning(tot, free, trash)


def _capacity_warning(tot, free, trash):
    pct = (tot - free) / tot * 100 if tot and free is not None else None
    if pct is not None and pct >= DRIVE_FULL_PCT:
        return f"；已用 {pct:.0f}%，快满了" + (f"，回收站占 {trash:.1f} GiB（清空可腾出）" if trash else "")
    return ""
