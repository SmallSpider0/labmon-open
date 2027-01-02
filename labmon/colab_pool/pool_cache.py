"""池视图的版本边界。复用调用方的数据库连接与供给判定，不反向依赖调度模块。"""
from __future__ import annotations

import hashlib
import json
from functools import lru_cache

from . import quota


VISIBLE_WHERE = " WHERE ? OR pool_id IN (SELECT pool_id FROM colab_pool_members WHERE LOWER(user)=?)"


def versions(db, conn, ids, *, balance=False):
    """全局与已分池次数之差覆盖旧写者及无池号的更新。"""
    domain = "colab_balance" if balance else "colab_pools"
    keys = (domain, domain + ":scoped", *(f"{domain}:{pid}" for pid in ids))
    total, scoped, *gens = db._get_gens(conn, keys)
    return total - scoped, tuple(zip(ids, gens))


def health(status):
    """在线、对账、冻结及短暂列表故障的静默期均由供给侧判定。"""
    return tuple(bool(status.get(k)) for k in (
        "online", "reconciled", "provider_frozen", "quiet_session_failure", "reconcile_failed",
    ))


def supply(status, fields, *, owner=True):
    """手工会话、能力及错误也影响展示。心跳时间、采样身份和探测时间不入签名。"""
    keys = ("configured", "guard_version", "isolation_protocol", "sessions_complete", "sessions_ok",
            "sessions_ambiguous", "sessions_error", "unnamed_session_count", "sessions", "colab_cli",
            "drive_available", "inflight_ops", *fields)
    data = {k: status.get(k) for k in keys if k != "drive_checked_at"}
    stats = status.get("stats_health") if owner else None
    if stats:
        data["stats_health"] = (stats["status"], stats["issue"], [
            (stats[k]["status"], stats[k]["error_kind"]) if stats[k] else None for k in ("usage", "drive")
        ])
    if data.get("colab_cli"):
        data["colab_cli"] = {k: v for k, v in data["colab_cli"].items() if k != "checked_at"}
    return health(status), hashlib.sha256(json.dumps(data, sort_keys=True).encode()).digest()


def queue_sig(db, pid):
    """心跳仅比较本池业务，计费和另一池并发提交不唤醒采集。"""
    with db.colab_read_conn() as conn:
        return versions(db, conn, (pid,)) if conn is not None else db.colab_queue_sig()


def project_sig(db, project, pauses=None):
    """项目空闲复用也要发现首条队列和最后一条队列的删除。"""
    with db.colab_read_conn() as conn:
        if conn is None:
            return db.colab_queue_sig()
        ids = tuple(r[0] for r in conn.execute(
            "SELECT pool_id FROM colab_queues WHERE project=? UNION SELECT pool_id FROM colab_leases "
            "WHERE project=? AND state IN ('active','releasing') ORDER BY pool_id", (project, project)))
        reasons = tuple(pauses.reason(pid, project) for pid in ids) if pauses is not None else ()
        return versions(db, conn, ids), reasons


def viewer_sig(db, user, full, own, status, sharing, now, pauses=None):
    """第一项是展示版本，后续项供权限复核。管理员全景覆盖所有池，包括尚未写库的个人默认池。"""
    with db.colab_read_conn() as conn:
        if conn is None:
            return ((db.colab_queue_sig(), supply(status(own, t=now), sharing.FIELDS)), ())
        conn.execute("BEGIN")
        try:
            # 项目修订和资源 ETag 只认本人所属池的成员版本。全景额外可见的池只扩大展示范围。
            memberships = tuple(conn.execute(
                "SELECT pool_id,members_ver FROM colab_pools" + VISIBLE_WHERE + " ORDER BY pool_id",
                (False, user.lower())))
            shares = ()
            if db._has_table(conn, "colab_drive_shares"):
                shares = tuple(conn.execute(
                    f"SELECT pool_id,binding_id,generation,state FROM {sharing.share_view(conn)} "
                    "WHERE user=? ORDER BY pool_id,binding_id", (user,)))
            visible = {pid for pid, _ in memberships}
            if full:
                visible.update(pid for pid, in conn.execute("SELECT pool_id FROM colab_pools"))
            ids = tuple(sorted(visible | {own}))
            queue = versions(db, conn, ids)
            expired = tuple(conn.execute(
                "SELECT lease_id FROM colab_leases WHERE state='active' AND expires_at<=? "
                f"AND pool_id IN ({','.join('?' for _ in ids)}) ORDER BY lease_id", (now, *ids)))
        finally:
            conn.rollback()
    providers = tuple(supply(status(pid, t=now), sharing.FIELDS, owner=pid == own) for pid in ids)
    paused = (tuple(pauses.global_projects), tuple(k for k in pauses.pools if k[0] in ids)) if pauses is not None else ((), ())
    return (queue, expired, providers, paused), memberships, shares


@lru_cache(maxsize=128)
def _usage_samples(db, db_id, queue, balance, decode):
    """按库和可见池代次缓存时间判定所需的三个字段，避免轮询时反复解析整池。"""
    ids = tuple(pid for pid, _ in queue[1])
    with db.colab_read_conn() as conn:
        if conn is None:
            return ()
        rows = conn.execute(f"SELECT provider_state FROM colab_pools WHERE pool_id IN ({','.join('?' for _ in ids)}) ORDER BY pool_id", ids)
        samples = (decode(raw) for raw, in rows)
        return tuple({k: ps.get(k) for k in ("updated", "rate", "active")} for ps in samples)


def balance_sig(db, user, pools, now, decode):
    """邀请到达时尚无成员行，撤销邀请也要刷新总览。"""
    with db.colab_read_conn() as conn:
        if conn is None or len(pools) < 3:
            return db.colab_sig()
        # 计费与队列用同一批可见池，含管理员未加入的池。
        queue = pools[0][0]
        ids = tuple(pid for pid, _ in queue[1])
        invites = ()
        if db._has_table(conn, "colab_pool_invites"):
            invites = tuple(conn.execute("SELECT invite_id FROM colab_pool_invites WHERE user=? ORDER BY invite_id", (user,)))
        balance = versions(db, conn, ids, balance=True)
        db_id = db.db_ident(conn)
    samples = _usage_samples(db, db_id, queue, balance, decode)
    # 实例结束由实例和业务代次覆盖，此处只看自然过期，不把逐秒增长的 age_s 放进签名。
    expired = tuple(bool(quota.colab_sync_stale(ps, 0, now)) for ps in samples)
    return balance, invites, expired


def instances(records, ep, now, visible=None, leased=()):
    """保留参与供给和计费的实例状态。在线仅看是否越过超时线，离线才用结束时刻。"""
    from .ownership import is_colab_instance
    active = {id(r) for r in ep._active_agent_records(records, now)}
    result = []
    for r in records:
        host, pid = r.get("host_id"), r.get("colab_pool") or r.get("personal_pool")
        if host not in leased and not is_colab_instance(r):
            continue
        if visible is not None and pid and pid not in visible and host not in leased:
            # 跨池仅共享在线实测单价，其他池的心跳和结束时间与本次展示无关。
            if id(r) in active and r.get("cu_rate"):
                result.append((ep.rec_accel(r), r["cu_rate"]))
            continue
        ended = None if r.get("state") == "online" else r.get("down_at") or r.get("last_seen")
        result.append((host, r.get("instance_id"), id(r) in active, r.get("label"), ep.rec_spec(r),
                       r.get("cu_rate"), r.get("started_at") or r.get("first_seen"), ended))
    return tuple(result)
