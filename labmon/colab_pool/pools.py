"""个人状态迁移、池配置、成员授权与池级账本查询。"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from .. import config as CF
from .. import fleetgrab as FG
from .. import lease as LS
from .. import store as DB
from .. import util
from ..records import log_events
from ..state import file_sig, load_json

from . import sharing
from .guard import guard_view, provider_health
from .model import (
    DEFAULT_CONCURRENCY_MODE, INFLIGHT_GRAB_STATES, CU_LEDGER_NOTE, CU_UNIT_SCALE, ColabPoolError, DEFAULT_IDLE_RELEASE_S, DEFAULT_MAX_CONCURRENT,
    DEFAULT_TIMEOUT_MIN, GPU_ORDER_MAX, LABEL_MAX, MAX_CONCURRENT_LIMIT, MAX_IDLE_RELEASE_S, MAX_TIMEOUT_MIN,
    USER_ID_RE, WARM_CARD_ACTIVE_STATES, _DENIED_MSG, _LEGACY_COLAB_KEYS, _MIGRATED_DIR_SIG, _MIGRATE_LOCK, _SHARED_PROVIDER_KEYS,
    _concurrency_summary, _record_session_cap, _actor_name, _canonical_user, _clean_str, _find_legacy_file, _finite_float, _is_valid_legacy_colab_dict,
    _json_dumps, _json_loads_dict, _json_loads_list, _legacy_users_dir, _card_attempts, _card_submitter, _norm_colab_grab,
    _pool_effective_targets, _pool_requires_drive_sync_from_ps, _provider_row,
    _refresh_unsubmitted_task_targets, _save_grab_in_tx, _sync_pstate_drive_views, _write_provider_state_in_tx,
    canonical_pool_id, colab_pool_id, colab_pool_owner, is_colab_pool_id, is_pool_owned_session,
    normalize_colab_targets, normalize_drive_summary,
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
    return {"grab": {"concurrency_mode": DEFAULT_CONCURRENCY_MODE}}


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
        conn.execute(
            "INSERT OR IGNORE INTO colab_pool_members(pool_id, user, role, added_at, added_by) VALUES (?, ?, 'owner', ?, ?)",
            (pid, canon_owner, t, canon_owner),
        )
    else:
        conn.execute(
            "INSERT OR IGNORE INTO colab_pool_members(pool_id, user, role, added_at, added_by) VALUES (?, ?, 'owner', ?, ?)",
            (pid, str(row[0]), t, str(row[0])),
        )
    return pid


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

    for k in _LEGACY_COLAB_KEYS:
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

    if "balance_updated" not in out and out.get("balance") is not None and isinstance(out.get("updated"), (int, float)):
        out["balance_updated"] = float(out["updated"])
    if "metrics_updated" not in out and (out.get("active") is not None or out.get("rate") is not None):
        if isinstance(out.get("updated"), (int, float)):
            out["metrics_updated"] = float(out["updated"])
    return out


def ensure_migrated() -> int:
    """可删（#1169 存量迁移，2027-06-01 后可删）：主节点自动无损迁入 ephemeral/users/*.json 至 SQLite v5。
    - 备机只读直接跳过；
    - 同事务记录源指纹 `colab_migrated_src:<pid>`，若提交后改名前崩溃，重启遇同源仅重试改名绝不重复合并；
    - 改名失败不缓存目录签名，保留下次自动重试资格。"""
    if not LS.primary():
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
        merged_count = 0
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
                merged_count += 1
            if merged_count > 0:
                DB.colab_bump_gen(conn, kind="balance")
                DB.colab_bump_gen(conn, kind="queue")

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


_POOL_SELECT = (
    "SELECT pool_id, owner, label, max_concurrent, gpu_order, high_mem, default_timeout_min, "
    "default_max_cu, idle_release_s, provider_state, members_ver, created_at, updated_at FROM colab_pools"
)


def _pool_grab(row: tuple[Any, ...]) -> tuple[dict[str, Any], dict[str, Any]]:
    """解析 _POOL_SELECT 完整池行，返回可在当前事务内合并的状态及抢卡记录。"""
    state = _json_loads_dict(row[9])
    return state, _norm_colab_grab(state.get("grab"))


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
    """成员共享按人统计，明细隐去其他提交者的项目和任务。"""
    name = _actor_name(viewer)
    if name and not is_owner(ledger["pool_id"], viewer):
        for row in ledger["rows"]:
            if row["user"].lower() != name.lower():
                row.update(project=None, job_name=None)
    return ledger


def _row_to_pool(
    conn: sqlite3.Connection,
    row: tuple[Any, ...],
    *,
    include_ledger: bool = False,
    for_viewer: Actor | str | None = None,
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
    viewer_name = _actor_name(for_viewer)
    is_viewer_owner = (viewer_name is None) or (viewer_name.lower() == str(owner).lower())
    exposed_ps = synced_ps if is_viewer_owner else _shared_provider_summary(synced_ps, drive_sum)

    q_cnt = conn.execute("SELECT COUNT(*) FROM colab_queues WHERE pool_id = ?", (pid,)).fetchone()
    j_rows = conn.execute(
        "SELECT status, COUNT(*) FROM colab_jobs WHERE pool_id = ? GROUP BY status",
        (pid,),
    ).fetchall()
    counts = {str(st): int(cnt) for st, cnt in j_rows}
    now = util.now()
    grab = _norm_colab_grab(synced_ps.get("grab"))
    eff_targets = _pool_effective_targets(row, grab)
    host_summary = pool_host_summary(str(pid), pstate=synced_ps, t=now, is_viewer_owner=is_viewer_owner)
    if not is_viewer_owner:
        host_summary["provider_info"].pop("configured", None)
    lease_cnt = conn.execute(
        "SELECT COUNT(*) FROM colab_leases WHERE pool_id = ? "
        "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))",
        (pid, now),
    ).fetchone()
    out: dict[str, Any] = {
        "pool_id": str(pid),
        "owner": str(owner),
        "label": str(label or f"{owner} 的 Colab 池"),
        "virtual": False,
        "is_owner": is_viewer_owner,
        "role": "owner" if is_viewer_owner else "member",
        "members": members,
        **_member_fairness(conn, str(pid), now, members, raw_ps),
        "member_details": [
            {"user": str(r[0]), "role": str(r[1]), "added_at": float(r[2]), "added_by": str(r[3])}
            for r in m_rows
        ],
        "members_ver": int(mver or 1),
        "shared": len(members) >= 2,
        **_concurrency_summary(int(max_c), grab),
        "gpu_order": [str(x) for x in _json_loads_list(gpu_order_s) if isinstance(x, str)],
        "high_mem": bool(high_mem),
        "effective_targets": eff_targets,
        "default_timeout_min": int(def_to),
        "default_max_cu": float(def_cu) if def_cu is not None else None,
        "idle_release_s": int(idle_s),
        "require_drive_sync": raw_ps.get("require_drive_sync") if isinstance(raw_ps.get("require_drive_sync"), bool) else None,
        "effective_require_drive_sync": _pool_requires_drive_sync_from_ps({**raw_ps, **host_summary["provider_info"]}),
        "provider_state": exposed_ps,
        **sharing.capabilities(host_summary["provider_info"]),
        "host_summary": host_summary,
        "drive_summary": drive_sum,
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
) -> dict[str, Any]:
    canon = _canonical_user(owner)
    pid = colab_pool_id(canon)
    members = [canon]
    synced_ps, drive_sum = _sync_pstate_drive_views(dict(pstate or {}), members)
    v_grab = _norm_colab_grab(synced_ps.get("grab") or _new_pool_state()["grab"])
    v_targets = normalize_colab_targets(v_grab.get("targets"), strict=False) or [{"accel": "T4", "high_mem": False}]
    out: dict[str, Any] = {
        "pool_id": pid,
        "owner": canon,
        "label": f"{canon} 的 Colab 池",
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
        "effective_targets": v_targets,
        "default_timeout_min": DEFAULT_TIMEOUT_MIN,
        "default_max_cu": None,
        "idle_release_s": DEFAULT_IDLE_RELEASE_S,
        "provider_state": synced_ps,
        "host_summary": pool_host_summary(pid, pstate=synced_ps),
        "drive_summary": drive_sum,
        "queues_count": 0,
        "job_counts": {"queued": 0, "running": 0, "stopping": 0, "done": 0, "failed": 0, "verify": 0},
        "active_leases": 0,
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
        DB.colab_bump_gen(conn)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        return _row_to_pool(conn, row)


def get_pool(
    pool_id: str,
    *,
    include_ledger: bool = False,
    default_if_missing: bool = False,
    for_viewer: Actor | str | None = None,
) -> dict[str, Any] | None:
    """只读读取指定 Colab 池（必要时在主节点先自动无损迁移存量个人文件）。"""
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    with DB.colab_read_conn() as conn:
        if conn is not None:
            row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if row is not None:
                return _row_to_pool(conn, row, include_ledger=include_ledger, for_viewer=for_viewer)
    owner = colab_pool_owner(pid)
    assert owner is not None
    legacy = _read_legacy_provider_state(owner)
    if legacy is not None:
        return _virtual_default_pool(owner, legacy, include_ledger=include_ledger)
    if default_if_missing:
        return _virtual_default_pool(owner, include_ledger=include_ledger)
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


def need_pool_member(pool_id: object, who: Actor | str | None) -> str:
    """对象级权限校验（防枚举 403）：非池成员一律抛 ColabPoolError(403)，返回规范 pool_id。"""
    if not isinstance(pool_id, str) or not is_colab_pool_id(pool_id.strip()):
        if who is not None:
            raise ColabPoolError(403, _DENIED_MSG)
        raise ColabPoolError(400, f"Colab 池标识格式不对：{pool_id!r}")
    pid = canonical_pool_id(pool_id)
    if who is not None and not is_member(pid, who):
        raise ColabPoolError(403, _DENIED_MSG)
    return pid


def need_pool_owner(pool_id: object, who: Actor | str | None) -> str:
    """对象级池主权限校验（防枚举 403）：仅池主可改配置与增删成员。"""
    if not isinstance(pool_id, str) or not is_colab_pool_id(pool_id.strip()):
        if who is not None:
            raise ColabPoolError(403, _DENIED_MSG)
        raise ColabPoolError(400, f"Colab 池标识格式不对：{pool_id!r}")
    pid = canonical_pool_id(pool_id)
    if who is not None and not is_owner(pid, who):
        raise ColabPoolError(403, _DENIED_MSG)
    return pid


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


def list_pools_for_user(who: Actor | str, *, include_ledger: bool = False) -> list[dict[str, Any]]:
    """列出 who 为成员的全部 Colab 池。"""
    uname = _actor_name(who)
    if not uname:
        return []
    ensure_migrated()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    with DB.colab_read_conn() as conn:
        if conn is not None:
            rows = conn.execute(
                "SELECT p.pool_id, p.owner, p.label, p.max_concurrent, p.gpu_order, p.high_mem, "
                "p.default_timeout_min, p.default_max_cu, p.idle_release_s, p.provider_state, "
                "p.members_ver, p.created_at, p.updated_at "
                "FROM colab_pools p "
                "JOIN colab_pool_members m ON p.pool_id = m.pool_id "
                "WHERE LOWER(m.user) = ? "
                "ORDER BY CASE WHEN LOWER(p.owner) = ? THEN 0 ELSE 1 END, p.pool_id ASC",
                (uname.lower(), uname.lower()),
            ).fetchall()
            for row in rows:
                p = _row_to_pool(conn, row, include_ledger=include_ledger, for_viewer=who)
                seen.add(p["pool_id"])
                out.append(p)
    if USER_ID_RE.fullmatch(uname):
        own_pid = colab_pool_id(uname)
        if own_pid not in seen:
            legacy = _read_legacy_provider_state(uname)
            # 新用户尚未写库且无旧文件时也返回只读虚拟默认 1 人池（零写库、备机安全，与 user_pool_ids 口径对齐）
            out.insert(0, _virtual_default_pool(uname, legacy, include_ledger=include_ledger))
    return out


def can_manage_weights(who: Actor | str | None) -> bool:
    """管理员代改权重须同时具有管理员角色和实际权限。"""
    return getattr(who, "role", None) == "admin" and "admin" in getattr(who, "scopes", ())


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
    """更新 Colab 池配置（管理员仅可代改权重，挂主备租约）。"""
    ensure_migrated()
    if not isinstance(body, Mapping):
        raise ColabPoolError(400, "请求体须为 JSON 对象")
    delegated = can_manage_weights(who) and not is_owner(pool_id, who) and set(body) == {"member_weights"}
    pid = need_pool_owner(pool_id, None if delegated else who)
    owner = colab_pool_owner(pid)
    assert owner is not None
    now = util.now() if t is None else float(t)

    updates: dict[str, Any] = {}
    if "label" in body:
        lbl = _clean_str(body["label"], "label", LABEL_MAX)
        updates["label"] = lbl or f"{_canonical_user(owner)} 的 Colab 池"
    if "concurrency_mode" in body and body["concurrency_mode"] not in ("auto", "manual"):
        raise ColabPoolError(400, "concurrency_mode 须为 auto 或 manual")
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
        if delegated and _provider_row(conn, pid) is None:
            raise ColabPoolError(403, _DENIED_MSG)
        _ensure_pool_row_in_tx(conn, owner, t=now)
        if "concurrency_mode" in body or "max_concurrent" in updates:
            current = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            ps, grab = _pool_grab(current)
            mode = body.get("concurrency_mode", grab["concurrency_mode"])
            if mode != grab["concurrency_mode"] or updates.get("max_concurrent", current[3]) != current[3]:
                grab["concurrency_mode"] = mode
                _record_session_cap(grab, None, now)
                for task in grab["tasks"]:
                    if task.get("status") in INFLIGHT_GRAB_STATES and task.get("attempt"):
                        task["attempt"]["cap_reset"] = True
                _save_grab_in_tx(conn, pid, ps, grab, now)
        if updates:
            sets = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(
                f"UPDATE colab_pools SET {sets}, updated_at = ? WHERE pool_id = ?",
                [*updates.values(), now, pid],
            )
            DB.colab_bump_gen(conn)
        if new_req_drive is not None or "member_weights" in body:
            prow_d = _provider_row(conn, pid)
            pstate_d = _json_loads_dict(prow_d[0] if prow_d else "{}")
            if new_req_drive is not None:
                pstate_d["require_drive_sync"] = new_req_drive
            if "member_weights" in body:
                pstate_d["member_weights"] = _checked_weights(conn, pid, body["member_weights"])
            _write_provider_state_in_tx(conn, pid, pstate_d, updated_at=now)
            DB.colab_bump_gen(conn)
        if new_targets is not None:
            prow = _provider_row(conn, pid)
            pstate = _json_loads_dict(prow[0] if prow else "{}")
            grab = _norm_colab_grab(pstate.get("grab"))
            grab["targets"] = new_targets
            grab["ineligible_tiers"] = {}
            _refresh_unsubmitted_task_targets(grab, new_targets, round(now))
            _save_grab_in_tx(conn, pid, pstate, grab, now)
        elif "gpu_order" in updates or "high_mem" in updates:
            # 未显式设置 grab.targets 时，修改 gpu_order/high_mem 同样刷新未提交 waiting 任务的目标档位
            row_eff = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if row_eff is not None:
                pstate, grab = _pool_grab(row_eff)
                if not grab.get("targets"):
                    eff_t = _pool_effective_targets(row_eff, grab)
                    grab["ineligible_tiers"] = {}
                    if _refresh_unsubmitted_task_targets(grab, eff_t, round(now)) > 0:
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        res = {"pool_id": pid} if delegated else _row_to_pool(conn, row, for_viewer=who)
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
                DB.colab_bump_gen(conn)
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
    DB.colab_bump_gen(conn)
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
                except U.Denied:
                    email = None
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


def leave_pool(pool_id, *, who):
    pid = need_pool_member(pool_id, who)
    name = _actor_name(who) or ""
    if is_owner(pid, who):
        raise ColabPoolError(409, "池主不能退出自己的池")
    now = util.now()
    with DB.colab_write_tx("退出 Colab 池") as conn:
        _require_member_in_tx(conn, pid, who)
        _, targets = _revoke_member_in_tx(conn, pid, name.lower(), now)
    _notify_stop_targets(targets, actor=name, now=now)
    log_events([{"kind": "pool", "host": pid, "who": name, "msg": "已退出 Colab 池"}])
    return {"ok": True}


def _revoke_member_in_tx(
    conn: sqlite3.Connection,
    pool_id: str,
    target_lower: str,
    now: float,
) -> tuple[bool, list[tuple[str, str | None, str | None]]]:
    """在写事务内原子撤权并处置该成员在池内的全部任务（P1-02）：
    - queued/verify 立即标为 killed（不再可领跑、不阻挡项目归档）；
    - running 转为 stopping，对应尝试置 stopping、租约置 releasing，返回待通知停机的实例清单。"""
    cur = conn.execute(
        "DELETE FROM colab_pool_members WHERE pool_id = ? AND LOWER(user) = ? AND role != 'owner'",
        (pool_id, target_lower),
    )
    removed = cur.rowcount > 0
    if removed:
        sharing.set_share_target_in_tx(conn, pool_id, target_lower, None, now, leaving=True)
    # 取消该成员待跑/待核验任务，并清除已处于 stopping 任务的 requeue 标记防退出后回排队
    c_q = conn.execute(
        "UPDATE colab_jobs SET status = 'killed', rc = 143, end_ts = ?, requeue_on_stop = 0, "
        "last_line = COALESCE(last_line, '成员已移出 Colab 池，待跑任务已自动取消'), updated_at = ? "
        "WHERE pool_id = ? AND LOWER(submitted_by) = ? AND status IN ('queued', 'verify')",
        (now, now, pool_id, target_lower),
    )
    c_sp = conn.execute(
        "UPDATE colab_jobs SET requeue_on_stop = 0, updated_at = ? "
        "WHERE pool_id = ? AND LOWER(submitted_by) = ? AND status = 'stopping' AND requeue_on_stop != 0",
        (now, pool_id, target_lower),
    )
    # 正在跑的任务进入 stopping 中间态，保留租约释放追踪
    running_rows = conn.execute(
        "SELECT j.job_id, j.current_attempt_id, j.last_host, a.instance_id "
        "FROM colab_jobs j LEFT JOIN colab_attempts a ON j.current_attempt_id = a.attempt_id "
        "WHERE j.pool_id = ? AND LOWER(j.submitted_by) = ? AND j.status = 'running'",
        (pool_id, target_lower),
    ).fetchall()
    stop_targets: list[tuple[str, str | None, str | None]] = []
    for jid, aid, lhost, inst_id in running_rows:
        conn.execute(
            "UPDATE colab_jobs SET status = 'stopping', requeue_on_stop = 0, updated_at = ? "
            "WHERE job_id = ? AND status = 'running'",
            (now, int(jid)),
        )
        if aid:
            conn.execute(
                "UPDATE colab_attempts SET status = 'stopping' WHERE attempt_id = ? AND status = 'running'",
                (str(aid),),
            )
            conn.execute(
                "UPDATE colab_leases SET state = 'releasing', heartbeat_at = ? "
                "WHERE attempt_id = ? AND state = 'active'",
                (now, str(aid)),
            )
        if lhost:
            stop_targets.append((str(lhost), str(inst_id) if inst_id else None, str(aid) if aid else None))
    # 若被移除成员有处于 start_pending 的已预约热卡，同步作废待启动意图并转 resetting 防止后续重派
    prow_rm = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pool_id,)).fetchone()
    if prow_rm is not None and (removed or stop_targets):
        pstate_rm, grab_rm = _pool_grab(prow_rm)
        revoked_aids = {str(a) for _, _, a in stop_targets if a}
        grab_changed_rm = (pstate_rm.get("member_weights") or {}).pop(target_lower, None) is not None
        cards = (grab_rm.get("warm_cards") or {}).values()
        attempts = _card_attempts(conn, pool_id, cards)
        for card in cards:
            if not isinstance(card, dict) or card.get("state") != "start_pending":
                continue
            c_aid = str(card.get("attempt_id") or "")
            c_sub = (_card_submitter(card, attempts) or "").lower()
            if (c_aid and c_aid in revoked_aids) or (c_sub and c_sub == target_lower):
                r_gen = int(card.get("lease_gen") or 1) + 1
                card["state"] = "resetting"
                card["lease_gen"] = r_gen
                card["reset_attempt_id"] = c_aid
                card["reset_lease_id"] = str(card.get("lease_id") or f"lease-{c_aid or card.get('host_id')}")
                card["reset_gen"] = r_gen
                card["reset_release"] = False
                card["reset_since"] = round(now, 3)
                card.pop("start_op_payload", None)
                card.pop("start_deadline", None)
                grab_changed_rm = True
        if grab_changed_rm:
            _save_grab_in_tx(conn, pool_id, pstate_rm, grab_rm, now)
    if removed or c_q.rowcount > 0 or c_sp.rowcount > 0 or stop_targets:
        conn.execute(
            "UPDATE colab_pools SET members_ver = members_ver + 1, updated_at = ? WHERE pool_id = ?",
            (now, pool_id),
        )
        DB.colab_bump_gen(conn)
    return removed, stop_targets


def _notify_stop_targets(targets: Sequence[tuple[str, str | None, str | None]], *, actor: str, now: float) -> None:
    if not targets:
        return
    from .. import ephemeral as EP
    for hid, inst_id, aid in targets:
        try:
            EP.request_stop_for_attempt(hid, instance_id=inst_id, attempt_id=aid, who=actor, t=now)
        except Exception:  # noqa: BLE001 — 撤权事务已收敛为 stopping，通知失败可由后续停机/重试收尾
            pass


def remove_member(pool_id: str, member: str, *, who: Actor | str | None, t: float | None = None) -> dict[str, Any]:
    """从 Colab 池移除成员（仅池主可操作，同事务处置其待跑与在跑任务，撤权即时生效）。"""
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    if not isinstance(member, str) or not member.strip():
        raise ColabPoolError(400, "缺少要移除的成员账号名")
    target = member.strip()
    owner = colab_pool_owner(pid)
    assert owner is not None
    if target.lower() == owner.lower():
        raise ColabPoolError(409, "不能将池主本人移出自己的 Colab 池")
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(owner)

    with DB.colab_write_tx("移除 Colab 池成员") as conn:
        _ensure_pool_row_in_tx(conn, owner, t=now)
        _removed, stop_targets = _revoke_member_in_tx(conn, pid, target.lower(), now)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        res = _row_to_pool(conn, row, for_viewer=who)
    _notify_stop_targets(stop_targets, actor=actor, now=now)
    log_events([{"kind": "pool", "host": pid, "who": actor, "msg": f"{actor} 将 {target} 移出 Colab 池 {pid}"}])
    return res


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
        "SELECT 1 FROM colab_drive_shares WHERE pool_id=? AND (managed_permission=1 OR op_id IS NOT NULL OR uncertain_email IS NOT NULL OR state='revoke_failed')",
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


def remove_user_memberships(user: str) -> None:
    """删除用户账号时同步撤权其在其他池的成员与待跑任务，并安全清理已空闲的自有池定义（保留历史账本与尝试，P1-01/P2-01）。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user.strip()):
        return
    uname = user.strip()
    pid = colab_pool_id(uname)
    now = util.now()
    stop_targets: list[tuple[str, str | None, str | None]] = []
    with DB.colab_write_tx("清理已删用户的 Colab 池成员授权") as conn:
        # 锁内二次核对自有池无未完成任务或活跃租约
        blk = _pool_unfinished_reason_in_conn(conn, pid, now)
        if blk:
            raise ColabPoolError(409, blk)
        # 在其作为普通成员加入的所有其他池中执行完整撤权（取消待跑、在跑置 stopping）
        other_pools = conn.execute(
            "SELECT pool_id FROM colab_pool_members WHERE LOWER(user) = ? AND pool_id != ?",
            (uname.lower(), pid),
        ).fetchall()
        for (opid,) in other_pools:
            _rem, st = _revoke_member_in_tx(conn, str(opid), uname.lower(), now)
            stop_targets.extend(st)
        conn.execute("DELETE FROM account_google WHERE user=?", (uname,))
        conn.execute("DELETE FROM colab_pool_invites WHERE user=? OR pool_id=?", (uname, pid))
        conn.execute("UPDATE colab_drive_shares SET retired=1 WHERE user=?", (uname,))
        # 池主注销后只留目录隔离标记，不能让同名池重新投递旧任务。
        conn.execute("""UPDATE colab_drive_shares SET retired=1, desired_email=NULL, granted_email=NULL,
                     accepted_invite=NULL, state='revoked', next_retry_at=NULL, permission_id=NULL,
                     error_code=NULL WHERE pool_id=?""", (pid,))
        # 清理自有空池定义与已结束租约；colab_attempts 与 colab_cu_ledger 独立保留不级联销毁
        conn.execute("DELETE FROM colab_leases WHERE pool_id = ? AND state IN ('released', 'expired')", (pid,))
        conn.execute("DELETE FROM colab_queues WHERE pool_id = ?", (pid,))
        conn.execute("DELETE FROM colab_pool_members WHERE LOWER(user) = ? OR pool_id = ?", (uname.lower(), pid))
        conn.execute("DELETE FROM colab_pools WHERE pool_id = ?", (pid,))
        DB.colab_bump_gen(conn)
    from .. import agent
    if agent.provider_token_info(pid):
        agent.revoke_provider_token(pid, by=uname)
    _notify_stop_targets(stop_targets, actor=uname, now=now)
    # 仅主节点执行旧文件清理
    if LS.primary():
        lf = _find_legacy_file(uname)
        if lf is not None:
            try:
                lf.unlink()
            except OSError:
                pass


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
                synced_ps, _ = _sync_pstate_drive_views(_json_loads_dict(row[0]), members)
                return synced_ps
    legacy = _read_legacy_provider_state(owner)
    if legacy is not None:
        synced_ps, _ = _sync_pstate_drive_views(legacy, [_canonical_user(owner)])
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
    pid = need_pool_member(pool_id, who)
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
        norm = normalize_drive_summary(summary, members, at=now)
        pstate["drive_summary"] = norm
        if isinstance(pstate.get("drive"), Mapping):
            dr = dict(pstate["drive"])
            dr["pool_summary"] = norm
            pstate["drive"] = dr
        _write_provider_state_in_tx(conn, pid, pstate, updated_at=now)
        DB.colab_bump_gen(conn, kind="balance")
    return norm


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
    pid = need_pool_member(pool_id, who)
    with DB.colab_read_conn() as conn:
        if conn is None:
            return _empty_cu_ledger(pid)
        return _visible_ledger(_cu_ledger_in_conn(conn, pid, since=since, until=until, limit=limit), who)


def pool_host_summary(
    pool_id: str,
    *,
    pstate: Mapping[str, Any] | None = None,
    t: float | None = None,
    is_viewer_owner: bool = True,
) -> dict[str, Any]:
    """生成附带在总览池卡中的轻量供给侧与抢卡摘要（零敏感字段）。"""
    from .. import agent as AG
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else float(t)
    pstat = AG.provider_status(pid, t=now)
    grab = _norm_colab_grab((pstate or {}).get("grab"))
    sessions = pstat.get("sessions") or []
    adoptable = [
        s for s in sessions
        if isinstance(s, Mapping) and str(s.get("name") or "") not in ("", "?") and not is_pool_owned_session(s.get("name"), grab, pool_id=pid)
    ]
    active_tasks = [x for x in grab["tasks"] if x.get("status") not in FG.TERMINAL_STATUSES]
    counts = {
        "waiting": sum(1 for x in active_tasks if x.get("status") == "waiting"),
        "submitting": sum(1 for x in active_tasks if x.get("status") in ("submitting", "running")),
        "paused": sum(1 for x in active_tasks if x.get("status") == "paused"),
        "attention": sum(1 for x in active_tasks if x.get("status") in FG.ATTENTION_STATUSES),
    }
    adoptable_items = [
        {
            "name": str(s["name"]),
            "accel": str(s.get("accel") or "CPU"),
            "high_mem": bool(s.get("high_mem")),
            "status": str(s.get("status") or "ACTIVE"),
            "host_id": s.get("host_id"),
            "instance_id": s.get("instance_id"),
        }
        for s in adoptable
    ]
    return {
        **guard_view(pid, grab, provider_health(pstat, now=now), is_owner=is_viewer_owner),
        "provider_info": {
            **sharing.capabilities(pstat),
            "guard_version": pstat.get("guard_version") or 0,
            "sessions_complete": bool(pstat.get("sessions_complete")),
            "online": bool(pstat["online"]),
            "reconciled": bool(pstat["reconciled"]),
            "last_seen": pstat.get("last_seen"),
            "configured": bool(pstat.get("configured")),
        },
        "warm_cards_count": sum(1 for c in (grab.get("warm_cards") or {}).values() if isinstance(c, Mapping) and c.get("state") == "warm_idle"),
        "active_cards_count": sum(1 for c in (grab.get("warm_cards") or {}).values() if isinstance(c, Mapping) and c.get("state") in WARM_CARD_ACTIVE_STATES),
        "adoptable_sessions_count": len(adoptable_items),
        "adoptable_sessions": adoptable_items,
        "grab_summary": counts,
    }
