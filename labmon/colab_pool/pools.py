"""个人状态迁移、池配置、成员授权与池级账本查询。"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from pathlib import Path
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Sequence

from .. import colab_cli as CC
from .. import config as CF
from .. import lease as LS
from .. import store as DB
from .. import util
from ..records import log_events
from ..state import file_sig, load_json

from . import contributions, pool_cache, quota, sharing
from .guard import guard_view, provider_health
from .ownership import ACTIVE_FIELDS, is_colab_pool_id, metrics_watermark
from .model import (
    GRAB_TERMINAL, _POOL_SELECT,
    DEFAULT_PACK_POLICY, PACK_POLICIES, GRAB_DEFAULT_SETTINGS, INFLIGHT_GRAB_STATES, CU_LEDGER_NOTE, CU_UNIT_SCALE, ColabPoolError, DEFAULT_IDLE_RELEASE_S, DEFAULT_MAX_CONCURRENT,
    COLAB_ACCEL_SPECS, _TARGET_ACCEL_CANON, normalize_colab_grab_settings,
    DEFAULT_TIMEOUT_MIN, GPU_ORDER_MAX, LABEL_MAX, MAX_CONCURRENT_LIMIT, MAX_IDLE_RELEASE_S, MAX_TIMEOUT_MIN,
    USER_ID_RE, WARM_CARD_ACTIVE_STATES, _DENIED_MSG, _LEGACY_COLAB_KEYS, _MIGRATED_DIR_SIG, _MIGRATE_LOCK, _SHARED_PROVIDER_KEYS,
    POOL_CU_LIMITS, _concurrency_summary, _record_session_cap, _actor_name, _canonical_user, _clean_str,
    _clear_tier_transient_streak, _find_legacy_file, _finite_float, _is_valid_legacy_colab_dict,
    _json_dumps, _json_loads_dict, _json_loads_list, _legacy_users_dir, _norm_colab_grab,
    _pool_effective_targets, _pool_requires_drive_sync_from_ps, _provider_row,
    _refresh_unsubmitted_task_targets, _save_grab_in_tx, _sync_pstate_drive_views, _write_provider_state_in_tx,
    canonical_pool_id, colab_pool_id, colab_pool_owner, manual_sessions, unnamed_session_count,
    grab_attention_reason, instance_leases, normalize_colab_targets, normalize_drive_summary, observe_instances,
)

if TYPE_CHECKING:
    from ..config import Actor


def _file_stat_id(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
        return (int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))
    except OSError:
        return None


def _rename_migrated_file(path: Path, expected_stat: tuple[int, int, int]) -> bool:
    """复核主节点角色与文件身份后原子改名为 *.migrated；返回是否完成改名。"""
    if not LS.primary():
        return False
    cur_stat = _file_stat_id(path)
    if cur_stat is None:
        return True
    if cur_stat != expected_stat:
        return False
    dst = path.with_name(path.name + DB.MIGRATED_SUFFIX)
    if dst.exists():
        dst = path.with_name(f"{path.name}{DB.MIGRATED_SUFFIX}.{int(util.now())}")
    try:
        os.replace(path, dst)
        return True
    except OSError:
        return False


def _new_pool_state() -> dict[str, Any]:
    return {"grab": {"concurrency_mode": "auto"}}


def _ensure_pool_row_in_tx(conn: sqlite3.Connection, owner: str, *, label: str | None = None, t: float) -> str:
    """在写事务内确保 colab:<owner> 与池主成员行存在，返回规范 pool_id。"""
    canon_owner = _canonical_user(owner)
    pid = colab_pool_id(canon_owner)
    row = conn.execute("SELECT owner FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
    if row is None:
        eff_label = label or f"{canon_owner} 的 Colab 池"
        conn.execute(
            "INSERT INTO colab_pools(pool_id, owner, label, max_concurrent, gpu_order, high_mem, "
            "default_timeout_min, default_max_cu, idle_release_s, provider_state, members_ver, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, '[]', 0, ?, NULL, ?, ?, 1, ?, ?)",
            (pid, canon_owner, eff_label, DEFAULT_MAX_CONCURRENT, DEFAULT_TIMEOUT_MIN, DEFAULT_IDLE_RELEASE_S,
             _json_dumps(_new_pool_state()), t, t),
        )
    member = canon_owner if row is None else str(row[0])
    created = conn.execute(
        "INSERT OR IGNORE INTO colab_pool_members(pool_id, user, role, added_at, added_by) VALUES (?, ?, 'owner', ?, ?)",
        (pid, member, t, member),
    )
    if created.rowcount:
        DB.colab_bump_gen(conn, pool_id=pid)
    return pid


def _merge_legacy_active(out, existing, legacy, legacy_upd, had_existing_state):
    # 旧文件的余额可能较新，活跃采样却更早。四项一起迁入，缺失的告警字段不沿用。
    if "active" in legacy:
        seen = legacy.get("active_at")
        if seen is None:
            seen = legacy_upd
        if not had_existing_state or (type(seen) in (int, float) and seen > metrics_watermark(existing)):
            out.update({key: legacy.get(key) for key in ACTIVE_FIELDS})
            out["active_at"] = seen


def _init_legacy_timestamps(out: dict[str, Any]) -> None:
    if "balance_updated" not in out and out.get("balance") is not None and isinstance(out.get("updated"), (int, float)):
        out["balance_updated"] = float(out["updated"])
    if "metrics_updated" not in out and (out.get("active") is not None or out.get("rate") is not None):
        if isinstance(out.get("updated"), (int, float)):
            out["metrics_updated"] = float(out["updated"])


def _merge_legacy_provider_state(
    existing: dict[str, Any],
    legacy: dict[str, Any],
    *,
    had_existing_state: bool,
) -> dict[str, Any]:
    """将旧版 ephemeral/users/<user>.json 无损合并进 provider_state：
    - 区分「键不存在」与「用户明确清空（键存在且值为 None/空）」，绝不复活 SQLite 中已清空的 drive/subscription；
    - 已有较新状态时不被旧文件回写覆盖；首次迁入同步初始化 balance_updated 与 metrics_updated。"""
    out = dict(existing)
    existing_upd = out.get("updated")
    legacy_upd = legacy.get("updated")
    if had_existing_state:
        prefer_legacy = (
            isinstance(legacy_upd, (int, float))
            and isinstance(existing_upd, (int, float))
            and legacy_upd > existing_upd
        )
    else:
        prefer_legacy = True

    _merge_legacy_active(out, existing, legacy, legacy_upd, had_existing_state)
    for k in _LEGACY_COLAB_KEYS.difference(ACTIVE_FIELDS):
        if k not in legacy:
            continue
        lv = legacy[k]
        if lv is None:
            continue
        if k in out:
            # 键已显式存在（包括用户明确置 None 清空）：仅当旧文件明确更新时才覆盖
            if prefer_legacy and out[k] is not None:
                out[k] = lv
        elif not had_existing_state or prefer_legacy:
            out[k] = lv

    _init_legacy_timestamps(out)
    return out


def ensure_migrated() -> int:
    """可删（#1169 存量迁移，2027-06-01 后可删）：主节点自动无损迁入 ephemeral/users/*.json 至 SQLite v5。
    - 备机只读直接跳过；
    - 同事务记录源指纹 `colab_migrated_src:<pid>`，若提交后改名前崩溃，重启遇同源仅重试改名绝不重复合并；
    - 改名失败不缓存目录签名，保留下次自动重试资格。"""
    if DB._NO_IMPORT.get() or not LS.primary():
        return 0
    udir = _legacy_users_dir()
    dkey = str(udir)
    dsig = file_sig(udir)
    if dsig is None or not udir.is_dir():
        _MIGRATED_DIR_SIG.pop(dkey, None)
        return 0
    with _MIGRATE_LOCK:
        if _MIGRATED_DIR_SIG.get(dkey) == dsig:
            return 0
        try:
            files = sorted(p for p in udir.glob("*.json") if p.is_file() and not DB.is_migrated_file(p.name))
        except OSError:
            return 0
        if not files:
            _MIGRATED_DIR_SIG[dkey] = dsig
            return 0
        t = util.now()
        candidates: list[tuple[Path, str, dict[str, Any], tuple[int, int, int], str]] = []
        for f in files:
            stem = f.stem
            if not USER_ID_RE.fullmatch(stem):
                continue
            sid = _file_stat_id(f)
            if sid is None:
                continue
            try:
                raw_bytes = f.read_bytes()
                raw = json.loads(raw_bytes.decode("utf-8"))
            except (OSError, ValueError):
                continue
            if not _is_valid_legacy_colab_dict(raw):
                continue
            sha = hashlib.sha256(raw_bytes).hexdigest()
            src_sig = f"{sid[0]}:{sid[1]}:{sid[2]}:{sha}"
            candidates.append((f, stem, raw, sid, src_sig))
        if not candidates:
            _MIGRATED_DIR_SIG[dkey] = dsig
            return 0

        to_rename: list[tuple[Path, tuple[int, int, int]]] = []
        with DB.colab_write_tx("迁移存量个人 Colab 状态至 Colab 池") as conn:
            for f, stem, raw, sid, src_sig in candidates:
                pid = colab_pool_id(_canonical_user(stem))
                meta_row = conn.execute(
                    "SELECT val FROM store_meta WHERE key = ?",
                    (f"colab_migrated_src:{pid}",),
                ).fetchone()
                if meta_row is not None and str(meta_row[0]) == src_sig:
                    # 上次事务已提交、仅改名未完成：绝不再合并旧内容，只重试改名
                    to_rename.append((f, sid))
                    continue
                had_row = _provider_row(conn, pid)
                _ensure_pool_row_in_tx(conn, stem, t=t)
                cur_ps = _json_loads_dict(had_row[0]) if had_row is not None else _new_pool_state()
                merged = _merge_legacy_provider_state(cur_ps, raw, had_existing_state=(had_row is not None and bool(cur_ps)))
                _write_provider_state_in_tx(conn, pid, merged, updated_at=t)
                conn.execute(
                    "INSERT INTO store_meta(key, val) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET val = excluded.val",
                    (f"colab_migrated:{pid}", str(round(t))),
                )
                conn.execute(
                    "INSERT INTO store_meta(key, val) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET val = excluded.val",
                    (f"colab_migrated_src:{pid}", src_sig),
                )
                to_rename.append((f, sid))
                DB.colab_bump_gen(conn, pool_id=pid, kind="balance")
                DB.colab_bump_gen(conn, pool_id=pid, kind="queue")

        all_renamed = True
        for f, sid in to_rename:
            if not _rename_migrated_file(f, sid):
                all_renamed = False
        if all_renamed:
            _MIGRATED_DIR_SIG[dkey] = file_sig(udir)
        else:
            _MIGRATED_DIR_SIG.pop(dkey, None)
        return len(to_rename)


def _read_legacy_provider_state(owner: str) -> dict[str, Any] | None:
    """备机或未迁移时的只读回退：从旧版 ephemeral/users/<owner>.json 读取原始字典。"""
    p = _find_legacy_file(owner)
    if p is None:
        return None
    raw = load_json(p, None)
    return dict(raw) if _is_valid_legacy_colab_dict(raw) else None


def _pool_grab(row: tuple[Any, ...]) -> tuple[dict[str, Any], dict[str, Any]]:
    """解析 _POOL_SELECT 完整池行，返回可在当前事务内合并的状态及抢卡记录。"""
    state = _json_loads_dict(row[9])
    return state, _norm_colab_grab(state.get("grab"))


def _owner_drive_summary(state, summary):
    """池主可看成员总数，不能经任一嵌套旧字段读到成员项目。仅修改读路径的副本。"""
    from .. import colab_drive_fields as CD
    safe = CD.owner_summary(summary)
    if state.get("drive_summary") is not None:
        state["drive_summary"] = safe
    drive = state.get("drive")
    if isinstance(drive, dict):
        if "pool_summary" in drive:
            drive["pool_summary"] = safe
        if isinstance(drive.get("scan"), dict):
            drive["scan"] = {k: v for k, v in drive["scan"].items() if k != "pool_summary"}
    return safe


def _drive_view(state, summary, owner, viewer, members, folder_id=None):
    """所有读接口共用两区投影。成员只取本人目录与本池公共目录。"""
    from .. import colab_drive_fields as CD

    drive = state.get("drive") or {}
    scan = drive.get("scan") or {}
    total, used = drive.get("total_gb"), drive.get("used_gb")
    if used is None and total is not None and drive.get("free_gb") is not None:
        used = max(0, total - drive["free_gb"])
    # 与 colabDriveMetrics 一致，使用率四舍五入后达到 85%。
    high = bool(total and used is not None and int(100 * used / total + 0.5) >= 85)
    users = summary["by_user"]
    mine = next((v for k, v in users.items() if k.lower() == viewer.lower()), {})
    storage = dict(space_low=high, projects=mine.get("project_dirs", []), shared_dirs=summary.get("shared_dirs", []))
    if viewer.lower() != owner.lower():
        verified = folder_id and folder_id == mine.get("folder_id")
        if verified and "incoming_bytes" in mine:
            storage["incoming_bytes"] = mine["incoming_bytes"]
        storage["projects"] = CD.drive_dirs(storage["projects"]) if verified else []
        storage["shared_dirs"] = CD.drive_dirs(storage["shared_dirs"], public=True, member=True)
        if summary.get("truncated"):
            storage["truncated"] = True
        return {"at": summary.get("at")}, storage
    safe = _owner_drive_summary(state, summary)
    if "incoming_bytes" in safe:
        storage["incoming_bytes"] = safe["incoming_bytes"]
    totals = safe["by_user"]
    if not drive and not state.get("drive_summary"):
        return safe, None

    def personal(key, legacy):
        if key in scan:
            return scan[key]
        return CD.drive_dirs([dict(name=k, bytes=round(v * CF.GIB)) for k, v in (scan.get(legacy) or {}).items()],
                             public=legacy == "shared")

    local = personal("project_dirs", "projects")
    public = personal("shared_dirs", "shared")
    storage["projects"] = CD.merge_dirs(local, storage["projects"])
    storage["shared_dirs"] = CD.merge_dirs(public, storage["shared_dirs"])
    others = [dict(user=k, **v) for k, v in totals.items() if k.lower() != owner.lower()]
    known = {u.lower() for u in totals}
    others.extend(dict(user=u, bytes=0, in_pool=True) for u in members if u.lower() != owner.lower() and u.lower() not in known
                  and not summary.get("truncated"))
    if len(members) > 1 or others:
        storage["members"] = others
    if scan.get("truncated") or summary.get("truncated"):
        storage["truncated"] = True
    projects_b = scan.get("projects_bytes", sum(row["bytes"] for row in local)) + mine.get("bytes", 0)
    shared_b = scan.get("shared_bytes", sum(row["bytes"] for row in public)) + (summary["shared"] if state.get("drive_summary") else 0)
    members_b = sum(row["bytes"] for row in others)
    if "users_bytes" in summary:
        members_b = max(members_b, summary["users_bytes"] - mine.get("bytes", 0))
    trash = round(drive["trash_gb"] * CF.GIB) if drive.get("trash_gb") is not None else summary["trash"]
    used_b = round(used * CF.GIB) if used is not None else None
    used_b = drive.get("used_bytes", used_b)
    trash = drive.get("trash_bytes", trash)
    total_b = drive.get("total_bytes", round(total * CF.GIB) if total is not None else None)
    storage.update(total_bytes=total_b, used_bytes=used_b,
                   projects_bytes=projects_b, members_bytes=members_b, shared_bytes=shared_b, trash_bytes=trash,
                   other_bytes=max(0, used_b - projects_b - members_b - shared_b - trash) if used_b is not None else None,
                   history=CD._norm_drive_history(drive.get("history")))
    return safe, storage


def _pool_usage_fields(ps, grab, now, *, owner, obs=None, conn=None, user=None):
    """总览复用批量观测，单池读取按同一归属合并结束证据。过期数值仅供池主核对。"""
    fields = {k: ps.get(k) for k in ("rate", "active", "updated") if owner or k in ps}
    if not ps.get("updated"):
        return dict(fields, sync_stale=None) if owner else fields
    if obs is None:
        from .. import ephemeral as EP
        obs = observe_instances(user, EP._load_all_cached(), instance_leases(conn, now) if conn else {})
    if obs.ended is not None and obs.ended > (ps.get("last_ended_at") or 0):
        ps = dict(ps, last_ended_at=obs.ended)
    # 释机判定只区分全空和仍有在线实例，手工实例和热卡重叠时也只记一次。
    live = bool(obs.online) or any(c.get("state") in WARM_CARD_ACTIVE_STATES for c in grab["warm_cards"].values())
    stale = quota.colab_sync_stale(ps, int(live), now)
    if owner:
        return dict(fields, sync_stale=stale)
    return {} if stale else fields


def _shared_provider_summary(pstate: Mapping[str, Any], drive_sum: dict[str, Any]) -> dict[str, Any]:
    """池详情共享字段清单（不包含池主个人原始订阅/账单/Drive 扫描明细）。"""
    out: dict[str, Any] = {k: pstate.get(k) for k in _SHARED_PROVIDER_KEYS if k in pstate}
    out["drive_summary"] = drive_sum
    return out


def _member_fairness(
    conn: sqlite3.Connection, pid: str, now: float, members: Sequence[str], pstate: Mapping[str, Any],
) -> dict[str, dict[str, float]]:
    """成员名保留登记大小写。仅计本池任务已拆账的 CU，排除个人、外部及池空闲费用。"""
    weights = pstate.get("member_weights") or {}
    ledger = _cu_ledger_in_conn(conn, pid, since=now - 7 * 86400, until=now, limit=0)
    usage: dict[str, float] = {}
    for user, amounts in ledger["by_user"].items():
        key = user.lower()
        usage[key] = usage.get(key, 0.0) + amounts["pool_job"]
    return {
        "member_weights": {u: float(weights.get(u.lower(), 1)) for u in members},
        "member_cu_7d": {u: round(usage.get(u.lower(), 0.0), 4) for u in members},
    }


def _visible_ledger(ledger: dict[str, Any], viewer: Actor | str | None) -> dict[str, Any]:
    """成员共享按人统计，明细隐去其他提交者的项目、任务和尝试标识。"""
    name = _actor_name(viewer)
    if name and getattr(viewer, "role", None) != "admin":
        for row in ledger["rows"]:
            if row["user"].lower() != name.lower():
                row.update(project=None, job_name=None, attempt_id=None)
    return ledger


def _pool_has_custom_config(
    owner: str,
    label: str,
    max_c: int,
    gpu_order: Sequence[str],
    high_mem: bool,
    def_to: int,
    def_cu: float | None,
    idle_s: int,
    raw_ps: Mapping[str, Any],
    grab: Mapping[str, Any],
) -> bool:
    """判定池主是否保存过任意非默认策略（供总览与前端唯一区分未激活空壳个人池）。"""
    default_label = f"{_canonical_user(owner)} 的 Colab 池"
    clean_label = str(label or "").strip()
    if clean_label and clean_label != default_label:
        return True
    if grab.get("pack_policy") != DEFAULT_PACK_POLICY:
        return True
    if int(max_c) != DEFAULT_MAX_CONCURRENT:
        return True
    if list(gpu_order) or bool(high_mem):
        return True
    if int(def_to) != DEFAULT_TIMEOUT_MIN or def_cu is not None or int(idle_s) != DEFAULT_IDLE_RELEASE_S:
        return True
    if any(raw_ps.get(k) for k in POOL_CU_LIMITS) or isinstance(raw_ps.get("require_drive_sync"), bool):
        return True
    if isinstance(raw_ps.get("member_weights"), Mapping) and bool(raw_ps["member_weights"]):
        return True
    if contributions.policy(raw_ps) != contributions.POLICIES[0] or grab.get("targets"):
        return True
    gset = normalize_colab_grab_settings(grab.get("settings"))
    return int(grab.get("settings_rev") or 0) > 0 or any(gset.get(k) != v for k, v in GRAB_DEFAULT_SETTINGS.items())


def launch_diagnostics(card):
    fields = CC.probe_fields(card)
    first = CC.probe_fields(dict(probe_stage=card.get("launch_probe_first_stage"), probe_cause=card.get("launch_probe_first_cause")))
    fields.update(launch_probe_first_stage=first["probe_stage"], launch_probe_first_cause=first["probe_cause"])
    for key in ("launch_probe_count", "launch_lost_count", "probe_error_count"):
        value = card.get(key, 0)
        fields[key] = value if type(value) is int and value >= 0 else None
    return fields


_PRIVATE_PROBE = {*launch_diagnostics({}), "last_probe_error", "last_probe_error_at", "launch_retry", "launch_unverified"}


def project_launch_card(card, owner):
    """热卡详情直接复制快照，按查看者裁剪，池主也要复核历史字段。"""
    if isinstance(card.get("pending_job"), dict):
        card["pending_job"] = {k: v for k, v in card["pending_job"].items() if k not in ("line", "cmd")}
    for key in ("launch_probe_prior", "launch_probe_pending", "launch_probe_retired", "launch_cancel",
                "launch_not_sent", "cancel_running", "prepare_dispatched", "prepared_launch"):
        card.pop(key, None)
    if not owner:
        for key in list(card):
            if key.startswith("launch_probe_") or key in _PRIVATE_PROBE:
                card.pop(key)
    elif card.get("launch_op_id") or _PRIVATE_PROBE.intersection(card):
        card.update(launch_diagnostics(card))
        detail = card.get("last_probe_error")
        if detail and detail != "probe_error":
            card["last_probe_error"] = CC.failure_summary(str(detail), CC.summary_kind(str(detail)) or "probe_error")


def _hide_launch_internal(state):
    """仅裁剪请求视图，保留事务重验所需的原始证明。"""
    grab = state.get("grab") or {}
    supply = grab.get("supply") or {}
    supply.pop("launch_alerts", None)
    supply.pop("alerted_at", None)
    for card in (grab.get("warm_cards") or {}).values():
        project_launch_card(card, True)


def _row_to_pool(
    conn: sqlite3.Connection,
    row: tuple[Any, ...],
    *,
    include_ledger: bool = False,
    for_viewer: Actor | str | None = None,
    t: float | None = None,
    overview_states: dict | None = None,
) -> dict[str, Any]:
    (pid, owner, label, max_c, gpu_order_s, high_mem, def_to, def_cu, idle_s, pstate_s, mver, created_at, updated_at) = row
    m_rows = conn.execute(
        "SELECT user, role, added_at, added_by FROM colab_pool_members WHERE pool_id = ? "
        "ORDER BY CASE WHEN role='owner' THEN 0 ELSE 1 END, LOWER(user) ASC",
        (pid,),
    ).fetchall()
    members = [str(r[0]) for r in m_rows]
    if owner not in members:
        members.insert(0, str(owner))
    raw_ps = _json_loads_dict(pstate_s)
    synced_ps, drive_sum = _sync_pstate_drive_views(raw_ps, members)
    from .. import users as U
    viewer_name = _actor_name(for_viewer)
    joined = bool(viewer_name and viewer_name.lower() in {m.lower() for m in members})
    if for_viewer is not None and not U.full_view(for_viewer) and not joined:
        raise ColabPoolError(403, _DENIED_MSG)
    is_viewer_owner = (viewer_name is None) or (viewer_name.lower() == str(owner).lower())
    folder_id = None if is_viewer_owner else sharing.shared_folder(conn, pid, viewer_name)
    drive_sum, storage = _drive_view(synced_ps, drive_sum, owner, viewer_name or owner, members, folder_id)
    exposed_ps = synced_ps if is_viewer_owner else _shared_provider_summary(synced_ps, drive_sum)

    q_cnt = conn.execute("SELECT COUNT(*) FROM colab_queues WHERE pool_id = ?", (pid,)).fetchone()
    j_rows = conn.execute(
        "SELECT status, COUNT(*) FROM colab_jobs WHERE pool_id = ? GROUP BY status",
        (pid,),
    ).fetchall()
    counts = {str(st): int(cnt) for st, cnt in j_rows}
    now = util.now() if t is None else t
    grab = _norm_colab_grab(synced_ps.get("grab"))
    if not is_viewer_owner and overview_states is None:
        exposed_ps.update(_pool_usage_fields(raw_ps, grab, now, owner=False, conn=conn, user=owner))
    if for_viewer is not None and is_viewer_owner:
        _hide_launch_internal(exposed_ps)
    from .. import agent as AG
    pstat = AG.provider_status(str(pid), t=now)
    if overview_states is not None:
        overview_states[str(pid)] = (synced_ps if is_viewer_owner else raw_ps, grab, pstat)
    gpu_order = [str(x) for x in _json_loads_list(gpu_order_s) if isinstance(x, str)]
    eff_targets = _pool_effective_targets({"gpu_order": gpu_order, "high_mem": high_mem}, grab)
    host_summary = pool_host_summary(str(pid), conn=conn, targets=eff_targets, grab=grab, t=now, is_viewer_owner=is_viewer_owner, pstat=pstat)
    if not is_viewer_owner:
        host_summary["provider_info"].pop("configured", None)
        host_summary["provider_info"].pop("colab_cli", None)
    lease_cnt = conn.execute(
        "SELECT COUNT(*) FROM colab_leases WHERE pool_id = ? "
        "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))",
        (pid, now),
    ).fetchone()
    out: dict[str, Any] = {
        "pool_id": str(pid),
        "owner": str(owner),
        "label": str(label or f"{owner} 的 Colab 池"),
        **contributions.view(conn, pid, raw_ps, None if is_viewer_owner else viewer_name),
        "virtual": False,
        "is_owner": is_viewer_owner,
        "role": "owner" if is_viewer_owner else ("member" if joined else "observer"),
        "members": members,
        **_member_fairness(conn, str(pid), now, members, raw_ps),
        "member_details": [
            {"user": str(r[0]), "role": str(r[1]), "added_at": float(r[2]), "added_by": str(r[3])}
            for r in m_rows
        ],
        "members_ver": int(mver or 1),
        "shared": len(members) >= 2,
        **_concurrency_summary(int(max_c), grab),
        "gpu_order": gpu_order,
        "high_mem": bool(high_mem),
        "accel_specs": COLAB_ACCEL_SPECS,
        "effective_targets": eff_targets,
        "default_timeout_min": int(def_to),
        **{k: raw_ps.get(k) for k in POOL_CU_LIMITS},
        "default_max_cu": float(def_cu) if def_cu is not None else None,
        "idle_release_s": int(idle_s),
        "require_drive_sync": raw_ps.get("require_drive_sync") if isinstance(raw_ps.get("require_drive_sync"), bool) else None,
        "effective_require_drive_sync": _pool_requires_drive_sync_from_ps({**raw_ps, **host_summary["provider_info"]}),
        "provider_state": exposed_ps,
        **sharing.capabilities(host_summary["provider_info"]),
        "host_summary": host_summary,
        "drive_summary": drive_sum,
        "drive_storage": storage,
        "queues_count": int(q_cnt[0]) if q_cnt else 0,
        "job_counts": {
            "queued": counts.get("queued", 0),
            "running": counts.get("running", 0) + counts.get("stopping", 0),
            "stopping": counts.get("stopping", 0),
            "done": counts.get("done", 0),
            "failed": counts.get("failed", 0) + counts.get("killed", 0),
            "verify": counts.get("verify", 0),
        },
        "active_leases": int(lease_cnt[0]) if lease_cnt else 0,
        "created_at": float(created_at),
        "updated_at": float(updated_at),
    }
    if is_viewer_owner:
        inv_cnt = (
            conn.execute("SELECT COUNT(*) FROM colab_pool_invites WHERE pool_id = ?", (pid,)).fetchone()
            if DB._has_table(conn, "colab_pool_invites")
            else None
        )
        out["pending_invites_count"] = int(inv_cnt[0]) if inv_cnt else 0
        out["revocations_count"] = sharing.revocations_count(conn, str(pid))
        out["has_custom_config"] = _pool_has_custom_config(
            str(owner), str(label or ""), int(max_c), gpu_order, bool(high_mem),
            int(def_to), float(def_cu) if def_cu is not None else None, int(idle_s), raw_ps, grab,
        )
    if include_ledger:
        out["cu_summary"] = _visible_ledger(_cu_ledger_in_conn(conn, str(pid), limit=50), for_viewer)
    return out


def _empty_cu_ledger(pool_id: str) -> dict[str, Any]:
    return {
        "pool_id": pool_id,
        "estimated": True,
        "note": CU_LEDGER_NOTE,
        "total_cu": 0.0,
        "by_kind": {"pool_job": 0.0, "pool_idle": 0.0, "personal": 0.0, "external": 0.0},
        "by_user": {},
        "rows": [],
    }


def _virtual_default_pool(
    owner: str,
    pstate: dict[str, Any] | None = None,
    *,
    include_ledger: bool = False,
    t: float | None = None,
    overview_states: dict | None = None,
) -> dict[str, Any]:
    canon = _canonical_user(owner)
    pid = colab_pool_id(canon)
    members = [canon]
    synced_ps, drive_sum = _sync_pstate_drive_views(dict(pstate or {}), members)
    drive_sum, storage = _drive_view(synced_ps, drive_sum, canon, canon, members)
    v_grab = _norm_colab_grab(synced_ps.get("grab") or _new_pool_state()["grab"])
    from .. import agent as AG
    pstat = AG.provider_status(pid, t=t)
    if overview_states is not None:
        overview_states[pid] = (synced_ps, v_grab, pstat)
    v_targets = _pool_effective_targets(None, v_grab)
    out: dict[str, Any] = {
        "pool_id": pid,
        "owner": canon,
        "label": f"{canon} 的 Colab 池",
        **contributions.view(None, pid, synced_ps),
        "virtual": True,
        "is_owner": True,
        "role": "owner",
        "members": members,
        "member_weights": {canon: 1.0},
        "member_cu_7d": {canon: 0.0},
        "member_details": [{"user": canon, "role": "owner", "added_at": 0.0, "added_by": canon}],
        "members_ver": 1,
        "shared": False,
        **_concurrency_summary(DEFAULT_MAX_CONCURRENT, v_grab),
        "gpu_order": [],
        "high_mem": False,
        "accel_specs": COLAB_ACCEL_SPECS,
        "effective_targets": v_targets,
        "default_timeout_min": DEFAULT_TIMEOUT_MIN,
        **dict.fromkeys(POOL_CU_LIMITS),
        "default_max_cu": None,
        "idle_release_s": DEFAULT_IDLE_RELEASE_S,
        "provider_state": synced_ps,
        "host_summary": pool_host_summary(pid, grab=v_grab, t=t, pstat=pstat),
        "drive_summary": drive_sum,
        "drive_storage": storage,
        "queues_count": 0,
        "job_counts": {"queued": 0, "running": 0, "stopping": 0, "done": 0, "failed": 0, "verify": 0},
        "active_leases": 0,
        "pending_invites_count": 0,
        "revocations_count": 0,
        "has_custom_config": False,
        "created_at": 0.0,
        "updated_at": 0.0,
    }
    out.update(sharing.capabilities(out["host_summary"]["provider_info"]))
    if include_ledger:
        out["cu_summary"] = _empty_cu_ledger(pid)
    return out


def ensure_pool(owner: str, *, label: str | None = None, t: float | None = None) -> dict[str, Any]:
    """确保指定账号的默认 1 人 Colab 池存在并返回池字典。"""
    ensure_migrated()
    now = util.now() if t is None else float(t)
    with DB.colab_write_tx("初始化 Colab 池") as conn:
        pid = _ensure_pool_row_in_tx(conn, owner, label=label, t=now)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        return _row_to_pool(conn, row)


def get_pool(
    pool_id: str,
    *,
    include_ledger: bool = False,
    default_if_missing: bool = False,
    for_viewer: Actor | str | None = None,
    t: float | None = None,
) -> dict[str, Any] | None:
    """只读读取指定 Colab 池（必要时在主节点先自动无损迁移存量个人文件）。"""
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    with DB.colab_read_conn() as conn:
        if conn is not None:
            row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if row is not None:
                return _row_to_pool(conn, row, include_ledger=include_ledger, for_viewer=for_viewer, t=t)
    owner = colab_pool_owner(pid)
    assert owner is not None
    if for_viewer is not None and not is_owner(pid, for_viewer):
        return None
    legacy = _read_legacy_provider_state(owner)
    if legacy is not None:
        return _virtual_default_pool(owner, legacy, include_ledger=include_ledger, t=t)
    if default_if_missing:
        return _virtual_default_pool(owner, include_ledger=include_ledger, t=t)
    return None


def is_owner(pool_id: str, who: Actor | str | None) -> bool:
    """判断 who 是否为该 Colab 池的池主。"""
    if who is None:
        return True
    uname = _actor_name(who)
    if not uname or not is_colab_pool_id(pool_id):
        return False
    owner = colab_pool_owner(pool_id)
    return owner is not None and owner.lower() == uname.lower()


def _is_member_in_conn(conn: sqlite3.Connection, pool_id: str, uname: str) -> bool:
    if is_owner(pool_id, uname):
        return True
    row = conn.execute(
        "SELECT 1 FROM colab_pool_members WHERE pool_id = ? AND LOWER(user) = ?",
        (pool_id, uname.lower()),
    ).fetchone()
    return row is not None


def _require_member_in_tx(conn: sqlite3.Connection, pool_id: str, who: Actor | str | None) -> None:
    """在 SQLite 写事务内重验当前成员资格，消除检查与写入之间的撤权竞态窗口（P1-02）。"""
    if who is None:
        return
    uname = _actor_name(who)
    if not uname or not _is_member_in_conn(conn, pool_id, uname):
        raise ColabPoolError(403, _DENIED_MSG)


def is_member(pool_id: str, who: Actor | str | None) -> bool:
    """判断 who 是否为该 Colab 池的合法成员（池主本人永远是自己池的成员；其他账号须在 colab_pool_members 中）。"""
    if who is None:
        return True
    uname = _actor_name(who)
    if not uname or not is_colab_pool_id(pool_id):
        return False
    if is_owner(pool_id, uname):
        return True
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    with DB.colab_read_conn() as conn:
        if conn is None:
            return False
        return _is_member_in_conn(conn, pid, uname)


def need_pool_member(pool_id: object, who: Actor | str | None, *, require_existing: bool = False) -> str:
    """对象级权限校验（防枚举 403）：非池成员一律抛 ColabPoolError(403)，返回规范 pool_id。"""
    if not isinstance(pool_id, str) or not is_colab_pool_id(pool_id.strip()):
        if who is not None:
            raise ColabPoolError(403, _DENIED_MSG)
        raise ColabPoolError(400, f"Colab 池标识格式不对：{pool_id!r}")
    pid = canonical_pool_id(pool_id)
    if who is not None and not is_member(pid, who):
        raise ColabPoolError(403, _DENIED_MSG)
    if require_existing:
        ensure_migrated()
        with DB.colab_read_conn() as conn:
            if conn is None or _provider_row(conn, pid) is None:
                raise ColabPoolError(404, f"找不到 Colab 池 {pid}")
    return pid


def need_pool_read(pool_id: object, who: Actor | str | None) -> str:
    """全景排障只放行已登记的池，不改变成员校验与写事务。"""
    from .. import users as U
    if U.full_view(who) and isinstance(pool_id, str) and is_colab_pool_id(pool_id):
        pid = canonical_pool_id(pool_id)
        with DB.colab_read_conn() as conn:
            if conn is not None and _provider_row(conn, pid) is not None:
                return pid
    return need_pool_member(pool_id, who)


def need_pool_owner(pool_id: object, who: Actor | str | None) -> str:
    """对象级池主权限校验（防枚举 403）：仅池主可改配置与增删成员。"""
    if not isinstance(pool_id, str) or not is_colab_pool_id(pool_id.strip()):
        if who is not None:
            raise ColabPoolError(403, _DENIED_MSG)
        raise ColabPoolError(400, f"Colab 池标识格式不对：{pool_id!r}")
    pid = canonical_pool_id(pool_id)
    from .. import users as U
    if who is not None and not U.can_manage_pool(who, pid):
        raise ColabPoolError(403, _DENIED_MSG)
    return pid


def need_card_release(pool_id, who):
    """仅池主或已加入该池的管理员可整机释卡。"""
    if who is None or (getattr(who, "role", None) != "admin" and not is_owner(pool_id, who)):
        raise ColabPoolError(403, "仅池主或管理员可释放整张热卡，普通成员请仅停止自己的任务")
    return need_pool_member(pool_id, who)


def user_pool_ids(who: Actor | str) -> set[str]:
    """返回账号 who 有权访问的全部 Colab 池 ID（含本人默认 1 人池与受邀加入的多人共享池）。"""
    uname = _actor_name(who)
    if not uname:
        return set()
    ensure_migrated()
    out: set[str] = set()
    if USER_ID_RE.fullmatch(uname):
        out.add(colab_pool_id(uname))
    with DB.colab_read_conn() as conn:
        if conn is not None:
            rows = conn.execute(
                "SELECT pool_id FROM colab_pool_members WHERE LOWER(user) = ?",
                (uname.lower(),),
            ).fetchall()
            for (pid,) in rows:
                out.add(str(pid))
    return out


def list_pools_for_user(who: Actor | str, *, include_ledger: bool = False, t: float | None = None) -> list[dict[str, Any]]:
    """默认列出成员池，全景另含已登记的其他池。"""
    return _list_pools_for_user(who, include_ledger, t)


def _list_pools_for_user(who: Actor | str, include_ledger: bool, t: float | None, overview_states: dict | None = None) -> list[dict[str, Any]]:
    """原始状态只交给本次总览计算，不写进公开池对象。"""
    from .. import users as U
    uname = _actor_name(who)
    if not uname:
        return []
    ensure_migrated()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    with DB.colab_read_conn() as conn:
        if conn is not None:
            rows = conn.execute(
                _POOL_SELECT + pool_cache.VISIBLE_WHERE + " ORDER BY CASE WHEN LOWER(owner) = ? THEN 0 ELSE 1 END, pool_id ASC",
                (U.full_view(who), uname.lower(), uname.lower()),
            ).fetchall()
            for row in rows:
                p = _row_to_pool(conn, row, include_ledger=include_ledger, for_viewer=who, t=t, overview_states=overview_states)
                seen.add(p["pool_id"])
                out.append(p)
    if USER_ID_RE.fullmatch(uname):
        own_pid = colab_pool_id(uname)
        if own_pid not in seen:
            legacy = _read_legacy_provider_state(uname)
            # 新用户尚未写库且无旧文件时也返回只读虚拟默认 1 人池（零写库、备机安全，与 user_pool_ids 口径对齐）
            out.insert(0, _virtual_default_pool(uname, legacy, include_ledger=include_ledger, t=t, overview_states=overview_states))
    if U.full_view(who):
        for pool in out:
            pool.update(U.management_fields(pool["owner"], U.can_manage_pool(who, pool["pool_id"])))
    return out


def _checked_weights(conn: sqlite3.Connection, pid: str, raw: object) -> dict[str, int | float]:
    if not isinstance(raw, dict) or any(v is None for v in raw.values()):
        raise ColabPoolError(400, "member_weights 须为账号到正数权重的映射")
    try:
        weights = CF.check_member_weights(raw, "Colab 池")
    except (CF.ConfigError, OverflowError) as exc:
        raise ColabPoolError(400, "成员权重须为大于 0 且不超过 1000 的数字，账号不可重复") from exc
    if any(w <= 0 for w in weights.values()):
        raise ColabPoolError(400, "成员权重保留三位小数后须大于 0")
    # 默认值 1 会被配置校验器省略，成员资格须对原始键逐一检查。
    members = {str(r[0]).lower() for r in conn.execute("SELECT user FROM colab_pool_members WHERE pool_id = ?", (pid,))}
    members.add(str(colab_pool_owner(pid)).lower())
    if any(k.strip().lower() not in members for k in raw):
        raise ColabPoolError(400, "权重仅限池主及已加入的成员")
    return weights


def update_pool_config(pool_id: str, body: Mapping[str, Any], *, who: Actor | str | None, t: float | None = None) -> dict[str, Any]:
    """更新 Colab 池配置（仅池主，挂主备租约）。"""
    ensure_migrated()
    if not isinstance(body, Mapping):
        raise ColabPoolError(400, "请求体须为 JSON 对象")
    pid = need_pool_owner(pool_id, who)
    owner = colab_pool_owner(pid)
    assert owner is not None
    now = util.now() if t is None else float(t)

    updates: dict[str, Any] = {}
    if "public_policy" in body and body["public_policy"] not in contributions.POLICIES:
        raise ColabPoolError(400, "公共资源策略须为 " + "、".join(contributions.POLICIES))
    if "label" in body:
        lbl = _clean_str(body["label"], "label", LABEL_MAX)
        updates["label"] = lbl or f"{_canonical_user(owner)} 的 Colab 池"
    if "pack_policy" in body and body["pack_policy"] not in PACK_POLICIES:
        raise ColabPoolError(400, "pack_policy 须为 pool、same_user 或 off")
    if "concurrency_mode" in body and body["concurrency_mode"] != "auto":
        raise ColabPoolError(400, "concurrency_mode 已废弃，Colab 池统一自动探测，请仅配置 max_concurrent")
    if "max_concurrent" in body:
        mc = body["max_concurrent"]
        if isinstance(mc, bool) or not isinstance(mc, int) or mc < 1 or mc > MAX_CONCURRENT_LIMIT:
            raise ColabPoolError(400, f"max_concurrent 须为 1–{MAX_CONCURRENT_LIMIT} 的整数")
        updates["max_concurrent"] = mc
    if "gpu_order" in body:
        raw_go = body["gpu_order"]
        if not isinstance(raw_go, list) or len(raw_go) > GPU_ORDER_MAX:
            raise ColabPoolError(400, f"gpu_order 须为不超过 {GPU_ORDER_MAX} 项的字符串列表")
        cleaned_go: list[str] = []
        for g in raw_go:
            gs = _clean_str(g, "gpu_order[]", 32, required=True)
            assert gs is not None
            if gs.lower() not in _TARGET_ACCEL_CANON:
                raise ColabPoolError(400, f"gpu_order 不支持机型 {gs}")
            gs = _TARGET_ACCEL_CANON[gs.lower()]
            if gs not in cleaned_go:
                cleaned_go.append(gs)
        updates["gpu_order"] = _json_dumps(cleaned_go)
    if "high_mem" in body:
        if not isinstance(body["high_mem"], bool):
            raise ColabPoolError(400, "high_mem 须为布尔值")
        updates["high_mem"] = 1 if body["high_mem"] else 0
    if "default_timeout_min" in body:
        tm = body["default_timeout_min"]
        if isinstance(tm, bool) or not isinstance(tm, int) or tm < 1 or tm > MAX_TIMEOUT_MIN:
            raise ColabPoolError(400, f"default_timeout_min 须为 1–{MAX_TIMEOUT_MIN} 的整数")
        updates["default_timeout_min"] = tm
    limits = {k: _finite_float(body[k], k, lo=0) or None for k in POOL_CU_LIMITS if k in body}
    if "default_max_cu" in body:
        updates["default_max_cu"] = _finite_float(body["default_max_cu"], "default_max_cu", lo=0.1, hi=100_000.0)
    if "idle_release_s" in body:
        irs = body["idle_release_s"]
        if isinstance(irs, bool) or not isinstance(irs, int) or irs < 0 or irs > MAX_IDLE_RELEASE_S:
            raise ColabPoolError(400, f"idle_release_s 须为 0–{MAX_IDLE_RELEASE_S} 的整数")
        updates["idle_release_s"] = irs
    new_targets: list[dict[str, Any]] | None = None
    if "targets" in body:
        new_targets = normalize_colab_targets(body["targets"], strict=True)
    new_req_drive: bool | None = None
    if "require_drive_sync" in body:
        if not isinstance(body["require_drive_sync"], bool):
            raise ColabPoolError(400, "require_drive_sync 须为布尔值")
        new_req_drive = body["require_drive_sync"]

    with DB.colab_write_tx("更新 Colab 池配置") as conn:
        _ensure_pool_row_in_tx(conn, owner, t=now)
        if "pack_policy" in body or "max_concurrent" in updates:
            current = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            ps, grab = _pool_grab(current)
            cap_changed = updates.get("max_concurrent", current[3]) != current[3]
            if cap_changed:
                _record_session_cap(grab, None, now)
                for task in grab["tasks"]:
                    if task.get("status") in INFLIGHT_GRAB_STATES and task.get("attempt"):
                        task["attempt"]["cap_reset"] = True
            policy = body.get("pack_policy", grab["pack_policy"])
            if cap_changed or policy != grab["pack_policy"]:
                grab["pack_policy"] = policy
                _save_grab_in_tx(conn, pid, ps, grab, now)
        if updates:
            sets = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(
                f"UPDATE colab_pools SET {sets}, updated_at = ? WHERE pool_id = ?",
                [*updates.values(), now, pid],
            )
            DB.colab_bump_gen(conn, pool_id=pid)
        if limits or new_req_drive is not None or "member_weights" in body or "public_policy" in body:
            prow_d = _provider_row(conn, pid)
            pstate_d = _json_loads_dict(prow_d[0] if prow_d else "{}")
            if limits:
                DB.colab_bump_gen(conn, pool_id=pid, kind="balance")
            pstate_d.update(limits)
            if "public_policy" in body:
                pstate_d["public_policy"] = body["public_policy"]
            if new_req_drive is not None:
                pstate_d["require_drive_sync"] = new_req_drive
            if "member_weights" in body:
                pstate_d["member_weights"] = _checked_weights(conn, pid, body["member_weights"])
            _write_provider_state_in_tx(conn, pid, pstate_d, updated_at=now)
            DB.colab_bump_gen(conn, pool_id=pid)
        if new_targets is not None or "gpu_order" in updates or "high_mem" in updates:
            row_eff = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            pstate, grab = _pool_grab(row_eff)
            if new_targets is not None or not grab.get("targets"):
                if new_targets is not None:
                    grab["targets"] = new_targets
                grab["ineligible_tiers"] = {}
                _clear_tier_transient_streak(grab)
                _refresh_unsubmitted_task_targets(conn, pid, grab, _pool_effective_targets(row_eff, grab), round(now))
                _save_grab_in_tx(conn, pid, pstate, grab, now)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        res = _row_to_pool(conn, row, for_viewer=who)
    actor = _actor_name(who) or owner
    log_events([{"kind": "pool", "host": pid, "who": actor, "msg": f"{actor} 更新了 Colab 池 {pid} 的配置"}])
    return res


def add_member(pool_id: str, member: str, *, who, t=None) -> dict[str, Any]:
    """仅发邀请，重复提交返回同一标识。"""
    from .. import users as U
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    if not who:
        raise ColabPoolError(403, _DENIED_MSG)
    if not isinstance(member, str) or not USER_ID_RE.fullmatch(member.strip()):
        raise ColabPoolError(400, "成员账号名不合法")
    now = util.now() if t is None else t
    with U._edit(write=False) as d:
        name = U._key(d["users"], member.strip())
        owner = U._key(d["users"], colab_pool_owner(pid) or "")
        if not name or not owner:
            raise ColabPoolError(404, "找不到看板账号")
        with DB.colab_write_tx("邀请 Colab 池成员") as conn:
            _ensure_pool_row_in_tx(conn, owner, t=now)
            if _is_member_in_conn(conn, pid, name):
                raise ColabPoolError(409, "已经是正式成员")
            cur = conn.execute("INSERT OR IGNORE INTO colab_pool_invites VALUES(?,?,?,?,?)",
                               (secrets.token_hex(16), pid, name, owner, now))
            if cur.rowcount:
                DB.colab_bump_gen(conn, pool_id=pid)
            iid, = conn.execute("SELECT invite_id FROM colab_pool_invites WHERE pool_id=? AND user=?", (pid, name)).fetchone()
    if cur.rowcount:
        log_events([{"kind": "pool", "host": pid, "who": owner, "msg": "已发出 Colab 池邀请"}])
    return dict(invite_id=iid, pool_id=pid, user=name, status="pending")


def invitations(who) -> list[dict]:
    with DB.colab_read_conn() as conn:
        if conn is None or not DB._has_table(conn, "colab_pool_invites"):
            return []
        return [dict(invite_id=i, pool_id=p, label=label, invited_at=t, status="pending")
                for i, p, label, t in conn.execute("""SELECT invite_id,pool_id,label,i.created_at FROM colab_pool_invites i
                    JOIN colab_pools USING(pool_id) WHERE i.user=? ORDER BY i.created_at""", (_actor_name(who),))]


def _take_invite(conn, pid, iid, name):
    row = conn.execute("SELECT user,invited_by FROM colab_pool_invites WHERE pool_id=? AND invite_id=?", (pid, iid)).fetchone()
    if not row:
        raise ColabPoolError(409, "邀请已经结束")
    if name is not None and row[0].lower() != name.lower():
        raise ColabPoolError(403, _DENIED_MSG)
    conn.execute("DELETE FROM colab_pool_invites WHERE invite_id=?", (iid,))
    DB.colab_bump_gen(conn, pool_id=pid)
    return row


def accept_invite(pool_id, invite_id, *, who, google_email=None, t=None):
    from .. import users as U
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else t
    with U._edit(write=False) as d:
        name = U._key(d["users"], _actor_name(who) or "")
        if not name:
            raise ColabPoolError(403, _DENIED_MSG)
        with DB.colab_write_tx("确认加入 Colab 池") as conn:
            if not invite_id:
                raise ColabPoolError(400, "缺少邀请标识")
            done = conn.execute("""SELECT state FROM colab_drive_shares WHERE pool_id=? AND user=?
                                   AND accepted_invite=?""", (pid, name, invite_id)).fetchone()
            joined = not done
            if joined:
                _, actor = _take_invite(conn, pid, invite_id, name)
                if google_email is None:
                    row = conn.execute("SELECT google_email FROM account_google WHERE user=?", (name,)).fetchone()
                    google_email = row[0] if row else None
                try:
                    email = U.normalize_google_email(google_email)
                except U.Denied as exc:
                    raise ColabPoolError(400, exc.msg) from None
                if not email:
                    raise ColabPoolError(400, "请填写有效的 Google 邮箱")
                U._save_google_email(conn, name, email, now)
                conn.execute("INSERT INTO colab_pool_members(pool_id,user,role,added_at,added_by) VALUES(?,?,'member',?,?)",
                             (pid, name, now, actor))
                conn.execute("UPDATE colab_pools SET members_ver=members_ver+1,updated_at=? WHERE pool_id=?", (now, pid))
                sharing.set_share_target_in_tx(conn, pid, name, email, now, accepted=invite_id)
                done = conn.execute("SELECT state FROM colab_drive_shares WHERE pool_id=? AND user=?", (pid, name)).fetchone()
    if joined:
        log_events([{"kind": "pool", "host": pid, "who": name, "msg": "已接受 Colab 池邀请"}])
    return dict(ok=True, pool_id=pid, membership="active", drive_share=dict(state=done[0]))


def decline_invite(pool_id, invite_id, *, who):
    pid = canonical_pool_id(pool_id)
    with DB.colab_write_tx("拒绝 Colab 池邀请") as conn:
        _take_invite(conn, pid, invite_id, _actor_name(who) or "")
    log_events([{"kind": "pool", "host": pid, "who": _actor_name(who), "msg": "已拒绝 Colab 池邀请"}])
    return {"ok": True}


def withdraw_invite(pool_id, invite_id, *, who):
    pid = need_pool_owner(pool_id, who)
    with DB.colab_write_tx("撤回 Colab 池邀请") as conn:
        _take_invite(conn, pid, invite_id, None)
    log_events([{"kind": "pool", "host": pid, "who": _actor_name(who), "msg": "已撤回 Colab 池邀请"}])
    return {"ok": True}


def retry_share(pool_id, member, *, who):
    pid = need_pool_owner(pool_id, who)
    with DB.colab_write_tx("重试目录授权") as conn:
        return sharing.retry_share(conn, pid, member, util.now())


def _pool_unfinished_reason_in_conn(conn: sqlite3.Connection, pool_id: str, now: float) -> str | None:
    """检查池内（含任意成员）是否仍有未完成任务或活跃/释放中租约（供删池主预检，P1-01）。"""
    lrows = conn.execute(
        "SELECT host_id, project, state FROM colab_leases WHERE pool_id = ? "
        "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))",
        (pool_id, now),
    ).fetchall()
    jrows = conn.execute(
        "SELECT status, COUNT(*) FROM colab_jobs "
        "WHERE pool_id = ? AND status IN ('queued', 'running', 'stopping', 'verify') GROUP BY status",
        (pool_id,),
    ).fetchall()
    parts: list[str] = []
    if DB._has_table(conn, "colab_drive_shares") and conn.execute(
        f"SELECT 1 FROM {sharing.share_view(conn)} WHERE pool_id=? AND (managed_permission=1 OR op_id IS NOT NULL OR uncertain_email IS NOT NULL OR state='revoke_failed')",
        (pool_id,),
    ).fetchone():
        parts.append("请先移出成员并等待 Drive 撤权完成")
    if lrows:
        hs = "、".join(sorted({f"{r[0]}({r[1]})" for r in lrows}))
        parts.append(f"仍有活跃/释放中卡槽租约（{hs}）")
    if jrows:
        tot = sum(int(r[1]) for r in jrows)
        parts.append(f"仍有 {tot} 条未完成任务")
    return f"Colab 池 {pool_id} " + "、".join(parts) + "，请先终止或清理后再删除该账号" if parts else None


def user_delete_block_reason(user: str) -> str | None:
    """删除账号前预检其自有 Colab 池（含其他成员任务与租约），存在未完成工作时拒绝删账号（P1-01）。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user.strip()):
        return None
    ensure_migrated()
    pid = colab_pool_id(user.strip())
    now = util.now()
    with DB.colab_read_conn() as conn:
        if conn is None:
            return None
        return _pool_unfinished_reason_in_conn(conn, pid, now)


def get_provider_state(owner: str) -> dict[str, Any]:
    """读取用户对应 1 人/多人 Colab 池的 provider_state（实时刷新 Drive 摘要 in_pool）。"""
    if not isinstance(owner, str) or not USER_ID_RE.fullmatch(owner):
        return {}
    ensure_migrated()
    pid = colab_pool_id(owner)
    with DB.colab_read_conn() as conn:
        if conn is not None:
            row = conn.execute("SELECT provider_state, owner FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
            if row is not None:
                m_rows = conn.execute("SELECT user FROM colab_pool_members WHERE pool_id = ?", (pid,)).fetchall()
                members = [str(r[0]) for r in m_rows] or [str(row[1])]
                synced_ps, ds = _sync_pstate_drive_views(_json_loads_dict(row[0]), members)
                _owner_drive_summary(synced_ps, ds)
                return synced_ps
    legacy = _read_legacy_provider_state(owner)
    if legacy is not None:
        synced_ps, ds = _sync_pstate_drive_views(legacy, [_canonical_user(owner)])
        _owner_drive_summary(synced_ps, ds)
        return synced_ps
    return {}


def save_drive_summary(
    pool_id: str,
    summary: Mapping[str, Any],
    *,
    who: Actor | str | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """在写事务内增量更新池级 Drive 按人聚合摘要（不覆盖并发同步的余额字段，供 #1172 调用）。"""
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    owner = colab_pool_owner(pid)
    assert owner is not None
    now = util.now() if t is None else float(t)
    with DB.colab_write_tx("更新 Colab 池 Drive 摘要") as conn:
        _ensure_pool_row_in_tx(conn, owner, t=now)
        _require_member_in_tx(conn, pid, who)
        row = _provider_row(conn, pid)
        pstate = _json_loads_dict(row[0] if row else "{}")
        m_rows = conn.execute("SELECT user FROM colab_pool_members WHERE pool_id = ?", (pid,)).fetchall()
        members = [str(r[0]) for r in m_rows] or [_canonical_user(owner)]
        norm = normalize_drive_summary(summary, members, at=now, owner=owner)
        pstate["drive_summary"] = norm
        if isinstance(pstate.get("drive"), Mapping):
            dr = dict(pstate["drive"])
            dr["pool_summary"] = norm
            pstate["drive"] = dr
        _write_provider_state_in_tx(conn, pid, pstate, updated_at=now)
        DB.colab_bump_gen(conn, pool_id=pid, kind="balance")
    return _owner_drive_summary(pstate, norm)


def _cu_ledger_in_conn(
    conn: sqlite3.Connection,
    pool_id: str,
    *,
    since: float | None = None,
    until: float | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    clauses = ["pool_id = ?"]
    params: list[Any] = [pool_id]
    if since is not None:
        clauses.append("t1 >= ?")
        params.append(float(since))
    if until is not None:
        clauses.append("t0 <= ?")
        params.append(float(until))
    where = " AND ".join(clauses)
    agg_rows = conn.execute(
        f"SELECT kind, user, SUM(CAST(ROUND(cu * {CU_UNIT_SCALE}) AS INTEGER)) FROM colab_cu_ledger WHERE {where} GROUP BY kind, user",
        params,
    ).fetchall()
    by_kind_u: dict[str, int] = {k: 0 for k in ("pool_job", "pool_idle", "personal", "external")}
    by_user_u: dict[str, dict[str, int]] = {}
    total_u = 0
    for kind, user, units in agg_rows:
        ks = str(kind)
        us = str(user or "")
        u = int(units or 0)
        if ks in by_kind_u:
            by_kind_u[ks] += u
        total_u += u
        if us:
            ub = by_user_u.setdefault(us, {"pool_job": 0, "pool_idle": 0, "personal": 0, "external": 0, "total": 0})
            if ks in ub:
                ub[ks] += u
            ub["total"] += u

    by_kind = {k: round(u / float(CU_UNIT_SCALE), 4) for k, u in by_kind_u.items()}
    by_user = {us: {k: round(u / float(CU_UNIT_SCALE), 4) for k, u in d.items()} for us, d in by_user_u.items()}
    total_cu = round(total_u / float(CU_UNIT_SCALE), 4)

    raw_rows = [] if not limit else conn.execute(
        f"SELECT id, t0, t1, kind, user, project, job_name, attempt_id, host_id, cu, weight, rate_est, estimated "
        f"FROM colab_cu_ledger WHERE {where} ORDER BY t1 DESC, id DESC LIMIT ?",
        [*params, max(0, min(int(limit), 1000))],
    ).fetchall()
    rows = [
        {
            "id": int(r[0]), "t0": float(r[1]), "t1": float(r[2]), "kind": str(r[3]),
            "user": str(r[4]), "project": r[5], "job_name": r[6], "attempt_id": r[7],
            "host_id": r[8], "cu": round(float(r[9]), 4), "weight": float(r[10]),
            "rate_est": float(r[11]) if r[11] is not None else None,
            "estimated": bool(r[12]),
        }
        for r in raw_rows
    ]
    return {
        "pool_id": pool_id,
        "estimated": True,
        "note": CU_LEDGER_NOTE,
        "total_cu": total_cu,
        "by_kind": by_kind,
        "by_user": by_user,
        "rows": rows,
    }


def cu_ledger(
    pool_id: str,
    *,
    who: Actor | str | None = None,
    since: float | None = None,
    until: float | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """查询指定 Colab 池的按人 CU 拆账明细与汇总（任意多成员聚合，防枚举鉴权）。"""
    ensure_migrated()
    pid = need_pool_read(pool_id, who)
    with DB.colab_read_conn() as conn:
        if conn is None:
            return _empty_cu_ledger(pid)
        return _visible_ledger(_cu_ledger_in_conn(conn, pid, since=since, until=until, limit=limit), who)


def pool_host_summary(
    pool_id: str,
    *,
    pstate: Mapping[str, Any] | None = None,
    t: float | None = None,
    is_viewer_owner: bool = True, conn=None, targets=None, grab=None, pstat=None,
) -> dict[str, Any]:
    """生成附带在总览池卡中的轻量供给侧与抢卡摘要（零敏感字段）。"""
    from .. import agent as AG
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else float(t)
    pstat = pstat if pstat is not None else AG.provider_status(pid, t=now)
    if grab is None:
        grab = _norm_colab_grab((pstate or {}).get("grab"))
    sessions = pstat.get("sessions") or []
    manual = manual_sessions(pid, grab, pstat, conn=conn, targets=targets, owner=is_viewer_owner)
    active_tasks = [x for x in grab["tasks"] if x.get("status") not in GRAB_TERMINAL]
    gview = guard_view(pid, grab, provider_health(pstat, now=now), now=now, is_owner=is_viewer_owner)
    prov_on = bool(gview["provider_online"])
    frozen = bool(grab.get("lease_frozen"))
    counts = {
        "waiting": sum(1 for x in active_tasks if x.get("status") == "waiting"),
        "submitting": sum(1 for x in active_tasks if x.get("status") in ("submitting", "running")),
        "paused": sum(1 for x in active_tasks if x.get("status") == "paused"),
        "attention": sum(
            1 for x in active_tasks
            if grab_attention_reason(x, now=now, provider_online=prov_on, lease_frozen=frozen)
        ),
    }
    adoptable_items = [s for s in manual if s["source"] == "cli"]
    seen_provider = bool(pstat.get("online")) or pstat.get("last_seen") is not None
    prov_info: dict[str, Any] = {
        **sharing.capabilities(pstat),
        "guard_version": (pstat.get("guard_version") or 0) if seen_provider else pstat.get("guard_version"),
        "sessions_complete": bool(pstat.get("sessions_complete")),
        "online": bool(pstat["online"]),
        "reconciled": bool(pstat["reconciled"]),
        "last_seen": pstat.get("last_seen"),
        "configured": bool(pstat.get("configured")),
    }
    if is_viewer_owner:
        prov_info.update({k: pstat.get(k) for k in ("stats_health", "sessions_ambiguous", "sessions_error", "unnamed_session_count",
                                                  "unreconciled_since", "offline_latched")})
        if pstat.get("sessions_ok"):
            prov_info["unnamed_session_count"] = unnamed_session_count(sessions, grab["warm_cards"])
    if is_viewer_owner and isinstance(pstat.get("colab_cli"), Mapping):
        prov_info["colab_cli"] = dict(pstat["colab_cli"])
    return {
        **gview,
        **({"stats_health": prov_info["stats_health"]} if is_viewer_owner else {}),
        "provider_info": prov_info,
        "warm_cards_count": sum(1 for c in (grab.get("warm_cards") or {}).values() if isinstance(c, dict) and c.get("state") == "warm_idle"),
        "active_cards_count": sum(1 for c in (grab.get("warm_cards") or {}).values() if isinstance(c, dict) and c.get("state") in WARM_CARD_ACTIVE_STATES),
        "manual_sessions": manual,
        "adoptable_sessions_count": len(adoptable_items),
        "adoptable_sessions": adoptable_items,
        "grab_summary": counts,
    }
