"""池成员 Drive 授权。期望与在途事实分开保存，单池串行，事务外投递。"""
from __future__ import annotations

import json
import secrets

from .. import colab_drive_sync as DS, store as DB

OPS = {"drive_grant", "drive_revoke"}
TRANSIENT_ERRORS = frozenset({"network", "rate_limit"})
ERRORS = {"recipient_invalid", "policy", "binding_conflict", "external_access",
          "scope_unknown", "scope_insufficient", "login_required", "oauth_client_missing", "token_expired",
          "permission_conflict", "setup_required", "unknown"} | TRANSIENT_ERRORS
# 池主重登 drive-login、补齐团队/本机 OAuth 客户端或瞬态网络恢复后可自动重试的错误码（唯一定义）
RETRYABLE_ERRORS = TRANSIENT_ERRORS | frozenset({
    "setup_required", "login_required",
    "oauth_client_missing", "token_expired", "scope_unknown", "scope_insufficient",
})
SETUP_CODES = ERRORS | {"ready", "pending", "upgrade_required", "no_project", "api_disabled", "project_denied",
                        "scan_incomplete", "enable_pending", "dependencies_missing", "quota_denied"}
HOST_PROTOCOLS = dict(drive_share_protocol=1, drive_public_protocol=1, sync_protocol=1)
FIELDS = ("drive_public_protocol", "drive_public_ready", "drive_public_code", "sync_protocol", "drive_sync_ready", "drive_scope_level", "drive_share_ready", "drive_setup_code", "drive_checked_at", "drive_share_protocol")
# 离池撤权记录唯一过滤口径（member_management 与池主快照 revocations_count 共用）
REVOCATION_WHERE = (
    "s.pool_id=? AND (s.state IN ('revoke_pending','revoking','revoke_failed','granting') "
    "OR s.error_code='external_access') "
    "AND NOT EXISTS (SELECT 1 FROM colab_pool_members m WHERE m.pool_id=s.pool_id AND m.user=s.user)"
)


def revocations_count(conn, pid: str) -> int:
    """统计指定池的离池撤权记录数（与 member_management 的 revocations 列表严格同口径）。"""
    if conn is None or not DB._has_table(conn, "colab_drive_shares"):
        return 0
    row = conn.execute(f"SELECT COUNT(*) FROM {share_view(conn)} s WHERE {REVOCATION_WHERE}", (pid,)).fetchone()
    return int(row[0]) if row else 0


def _public_code(public, code, error):
    if not public:
        return "upgrade_required"
    # 旧供给端在基础体检提前失败时也会填入升级提示。
    if isinstance(error, str) and error in SETUP_CODES and error != "upgrade_required":
        return error
    return "unknown" if code == "ready" else code


def capabilities(raw, *, connected=None):
    # 区分「从未接入供给端」与「曾接入的旧版待升级」：未连入过时不误标 upgrade_required
    unconnected = connected is False or (
        connected is None
        and "last_seen" in raw
        and raw.get("last_seen") is None
        and not raw.get("online")
        and raw.get("drive_share_protocol") != 1
        and raw.get("drive_checked_at") in (None, 0)
        and raw.get("drive_setup_code") in (None, "", "setup_required")
    )
    if unconnected:
        return dict(drive_public_protocol=0, drive_public_ready=False, drive_public_code="setup_required", sync_protocol=0, drive_sync_ready=False, drive_share_protocol=0, drive_scope_level="none",
                    drive_setup_code="setup_required", drive_share_ready=False, drive_checked_at=0)
    protocol = int(raw.get("drive_share_protocol") == 1)
    scope = raw.get("drive_scope_level")
    level = scope if protocol and scope in ("full", "app_only") else "none"
    code = raw.get("drive_setup_code")
    if not protocol:
        code = "upgrade_required"
    elif not isinstance(code, str) or code not in SETUP_CODES:
        code = "unknown"
    checked = raw.get("drive_checked_at")
    ready = level != "none" and code == "ready" and raw.get("drive_share_ready") is True
    sync = int(raw.get("sync_protocol") == 1)
    public = int(raw.get("drive_public_protocol") == 1)
    error = raw.get("drive_public_code")
    return dict(drive_public_protocol=public, drive_public_ready=bool(public and ready and raw.get("drive_public_ready") is True),
                drive_public_code=_public_code(public, code, error),
                sync_protocol=sync, drive_sync_ready=bool(sync and ready and level == "full" and raw.get("drive_sync_ready") is True),
                drive_share_protocol=protocol, drive_scope_level=level, drive_setup_code=code,
                drive_share_ready=ready,
                drive_checked_at=checked if isinstance(checked, (int, float)) and 0 < checked < 1e12 else 0)


def host_report(previous):
    """先按旧协议核实就绪位，再声明本机当前支持的协议，绝不对自身残留 upgrade_required。"""
    cached = capabilities(previous)
    merged = {**cached, **HOST_PROTOCOLS}
    if merged["drive_setup_code"] == "upgrade_required":
        merged["drive_setup_code"] = "pending"
        merged.pop("drive_public_code", None)
    elif merged["drive_public_code"] == "upgrade_required":
        merged.pop("drive_public_code", None)
    return capabilities(merged)


def share_view(conn):
    return "colab_all_shares" if DB._has_table(conn, "colab_public_shares") else "colab_drive_shares"


_TABLE = {"personal": "colab_drive_shares", "public": "colab_public_shares"}


def _one(conn, where, values, scope=None):
    table = _TABLE[scope] if scope else share_view(conn)
    cur = conn.execute(f"SELECT * FROM {table} WHERE " + where, values)
    row = cur.fetchone()
    if row:
        result = dict(zip((c[0] for c in cur.description), row))
        result.setdefault("scope", scope or "personal")
        return result


def shared_folder(conn, pid, user):
    """仅返回当前已完成共享且未退役的成员目录。"""
    if not DB._has_table(conn, "colab_drive_shares"):
        return None
    row = _one(conn, "pool_id=? AND user=? COLLATE NOCASE", (pid, user), "personal")
    if row and row["state"] == "shared" and not row["retired"] and not row["error_code"]:
        return row["folder_id"]
    return None


def _save(conn, r, now):
    r["updated_at"] = now
    cols = ",".join(f"{k}=:{k}" for k in r if k not in ("pool_id", "user", "scope"))
    conn.execute(f"UPDATE {_TABLE[r['scope']]} SET {cols} WHERE pool_id=:pool_id AND user=:user", r)
    DB.colab_bump_gen(conn, pool_id=r["pool_id"], kind="balance")


def _reconcile(r, now):
    target = r["desired_email"]
    if r["op_id"]:
        return
    r.update(next_retry_at=None, attempts=0, error_code=None)
    if r["uncertain_email"] and (r["uncertain_email"] != target or r["retired"] == 1):
        r.update(granted_email=r["uncertain_email"], managed_permission=1, uncertain_email=None)
    if r["granted_email"] and (r["granted_email"] != target or r["retired"] or not r["permission_id"]):
        r.update(state="revoke_pending", next_retry_at=now)
    elif target and r["retired"] == 1:
        # 同名重建不能继承旧目录。保留墓碑，等待池主移走历史目录。
        r.update(state="grant_failed", error_code="binding_conflict")
    elif not target:
        r.update(state="revoked" if not r["accepted_invite"] else "needs_email")
    elif target == r["granted_email"] and r["permission_id"]:
        r.update(state="shared")
    else:
        r.update(state="grant_pending", next_retry_at=now)


def set_share_target_in_tx(conn, pid, user, email, now, *, accepted=None, leaving=False):
    _target(conn, pid, user, email, now, accepted, leaving, "personal")
    if root := DB.colab_public_root(conn, pid):
        _target(conn, pid, user, email, now, accepted, leaving, "public", root["shared_id"])


def public_root_matches(pid, raw):
    """供给端丢失本地配置后重新体检，也不能静默更换看板已绑定的目录。"""
    try:
        binding = DS.public_binding(raw)
    except DS.DriveSyncError:
        return False
    with DB.colab_read_conn() as conn:
        old = DB.colab_public_root(conn, pid) if conn is not None else None
    return not old or old == binding


def bind_root(conn, pid, raw, now):
    """首次体检补齐已有成员的期望授权，拒绝静默更换绑定。"""
    try:
        binding = DS.public_binding(raw)
    except DS.DriveSyncError:
        return
    old = DB.colab_public_root(conn, pid)
    if old:
        return
    conn.execute("INSERT INTO colab_public_roots VALUES(?,?)", (pid, json.dumps(binding)))
    for name, email, invite in conn.execute("""
            SELECT m.user,s.desired_email,s.accepted_invite FROM colab_pool_members m
            LEFT JOIN colab_drive_shares s ON m.pool_id=s.pool_id AND m.user=s.user
            WHERE m.pool_id=? AND m.role='member'""", (pid,)):
        _target(conn, pid, name, email, now, invite, False, "public", binding["shared_id"])
    DB.colab_bump_gen(conn, pool_id=pid, kind="balance")


def _target(conn, pid, user, email, now, accepted, leaving, scope, folder=None):
    r = _one(conn, "pool_id=? AND user=?", (pid, user), scope)
    if not r:
        conn.execute(f"""INSERT INTO {_TABLE[scope]}(pool_id,user,binding_id,state,updated_at,folder_id)
                        VALUES(?,?,?,'needs_email',?,?)""", (pid, user, secrets.token_hex(16), now, folder))
        r = _one(conn, "pool_id=? AND user=?", (pid, user), scope)
    elif r["desired_email"] != email or leaving or accepted:
        r["generation"] += 1
        # 退池或换号与旧代次提交失效同事务，保留已取得最终许可的名称。
        if scope == "personal":
            conn.execute("""DELETE FROM colab_public_submissions WHERE pool_id=? AND user=?
                            AND state IN ('pending','approved','failed','copying')""", (pid, user))
    if accepted or leaving:
        r["accepted_invite"] = accepted
    r["desired_email"] = email
    _reconcile(r, now)
    _save(conn, r, now)


def retry_share(conn, pid, user, now):
    from .model import ColabPoolError
    r = _one(conn, "pool_id=? AND user=? AND state IN ('grant_failed','revoke_failed')", (pid, user))
    if not r:
        raise ColabPoolError(409, "当前没有可重试的目录操作")
    if r["retired"] == 1 and r["state"] == "grant_failed":
        r.update(binding_id=secrets.token_hex(16), folder_id=None, web_view_link=None, retired=2)
    r.update(state=r["state"].replace("failed", "pending"), next_retry_at=now, error_code=None)
    _save(conn, r, now)
    return {"ok": True}


def _due(conn, pid, now, heartbeat=None):
    heartbeat = heartbeat or {}
    current = _one(conn, "pool_id=? AND state IN ('granting','revoking')", (pid,))
    if current:
        return current
    for action in ("revoke", "grant"):
        enabled = heartbeat.get("drive_public_ready" if action == "grant" else "drive_public_protocol")
        row = _one(conn, "pool_id=? AND state IN (?,?) AND next_retry_at<=? ORDER BY next_retry_at LIMIT 1",
                   (pid, action+"_pending", action+"_failed", now), None if enabled else "personal")
        if row:
            return row
    return None


def dispatch(pid, heartbeat, now):
    from .. import agent
    if not heartbeat.get("drive_share_ready"):
        return
    with DB.colab_read_conn() as conn:
        if conn is None or not DB._has_table(conn, "colab_drive_shares"):
            return
        r = _due(conn, pid, now, heartbeat)
    if not r:
        return
    if not r["op_id"]:
        with DB.colab_write_tx("登记目录操作") as conn:
            r = _due(conn, pid, now, heartbeat)
            if not r:
                return
            if not r["op_id"]:
                grant = r["state"].startswith("grant")
                if not grant and r["scope"] == "public" and _retain_reader(conn, r, now):
                    return
                r.update(op_id="share-"+secrets.token_hex(16), op_generation=r["generation"],
                         op_email=r["desired_email"] if grant else r["granted_email"],
                         state="granting" if grant else "revoking", next_retry_at=None)
                _save(conn, r, now)
    agent.provider_enqueue(pid, _op(r), dict(binding_id=r["binding_id"], generation=r["op_generation"]), op_id=r["op_id"], t=now)


def _retain_reader(conn, r, now):
    """同一邮箱只对应一条公共权限，最后一位使用者才撤销。"""
    other = _one(conn, """pool_id=? AND user<>? AND folder_id=? AND desired_email=? COLLATE NOCASE
                          AND state='shared' AND permission_id=?""",
                 (r["pool_id"], r["user"], r["folder_id"], r["granted_email"], r["permission_id"]), "public")
    if not other:
        return False
    if r["managed_permission"]:
        other["managed_permission"] = 1
        _save(conn, other, now)
    r.update(granted_email=None, permission_id=None, managed_permission=0)
    _reconcile(r, now)
    _save(conn, r, now)
    return True


def _op(r):
    return "drive_grant" if r["state"] == "granting" else "drive_revoke"


def materialize(pid, cmd):
    with DB.colab_read_conn() as conn:
        r = _one(conn, "pool_id=? AND op_id=?", (pid, cmd["op_id"])) if conn else None
    if (not r or cmd["op"] != _op(r) or cmd["payload"].get("generation") != r["op_generation"]
            or cmd["payload"].get("binding_id") != r["binding_id"]):
        return None
    payload = dict(scope=r["scope"], binding_id=r["binding_id"], generation=r["op_generation"], user=r["user"],
                   google_email=r["op_email"], folder_id=r["folder_id"], permission_id=r["permission_id"],
                   managed_permission=bool(r["managed_permission"]), fresh_only=r["retired"] == 2,
                   previous_attempt=bool(r["uncertain_email"]))
    if cmd["op"] == "drive_grant" and r["generation"] != r["op_generation"]:
        payload["reconcile_only"] = True
    return {**cmd, "payload": payload}


def _record_grant(r, body):
    from .model import ColabPoolError
    fid, perm = body.get("folder_id"), body.get("permission_id")
    if not all(DS.valid_drive_id(v) for v in (fid, perm)):
        raise ColabPoolError(400, "缺少目录或权限标识")
    if r["folder_id"] and r["folder_id"] != fid:
        raise ColabPoolError(409, "目录绑定不一致")
    from .drive_plan import web_link
    r.update(folder_id=fid, uncertain_email=None, web_view_link=web_link(fid),
             permission_id=perm, granted_email=r["op_email"], managed_permission=int(body.get("managed_permission") is True))
    if r["retired"] == 2:
        r["retired"] = 0


def apply_ack(pid, body, now):
    from .model import ColabPoolError
    oid = body.get("op_id")
    if not isinstance(oid, str) or not oid:
        raise ColabPoolError(400, "缺少操作标识")
    with DB.colab_write_tx("确认目录授权") as conn:
        r = _one(conn, "pool_id=? AND op_id=?", (pid, oid))
        if not r:
            if conn.execute("SELECT 1 FROM colab_all_shares WHERE pool_id=? AND last_op=?", (pid, oid)).fetchone():
                return
            raise ColabPoolError(403, "目录操作不属于当前池或已经结束")
        if (body["op"] != _op(r) or body.get("binding_id") != r["binding_id"]
                or body.get("generation") != r["op_generation"]):
            raise ColabPoolError(409, "目录操作代次不一致")
        grant = body["op"] == "drive_grant"
        stale = r["generation"] != r["op_generation"]
        r.update(last_op=oid, op_id=None)
        if body.get("ok") is True:
            if grant:
                if not (stale and body.get("absent") is True):
                    _record_grant(r, body)
            else:
                if body.get("folder_id") != r["folder_id"] or body.get("permission_id") != r["permission_id"]:
                    raise ColabPoolError(409, "撤权绑定不一致")
                r.update(granted_email=None, permission_id=None, managed_permission=0)
            _reconcile(r, now)
            if body.get("external_access"):
                r["error_code"] = "external_access"
        else:
            code = body.get("error_code")
            code = code if isinstance(code, str) and code in ERRORS else "unknown"
            if grant and body.get("uncertain") is True:
                # 写入结果未知，先按原目标对账。不得无依据删除外部权限。
                fid = body.get("folder_id")
                if not DS.valid_drive_id(fid) or r["folder_id"] not in (None, fid):
                    raise ColabPoolError(409, "未确认的授权缺少原目录绑定")
                r.update(uncertain_email=r["op_email"], folder_id=fid)
                if r["desired_email"] != r["op_email"] or r["retired"] == 1:
                    r.update(granted_email=r["op_email"], managed_permission=1, uncertain_email=None)
                    grant = False
                if code == "unknown":
                    code = "network"
            if grant and stale:
                _reconcile(r, now)
            else:
                retry = code in RETRYABLE_ERRORS
                r.update(state="grant_failed" if grant else "revoke_failed", error_code=code,
                         next_retry_at=now+min(900, 30*2**min(r["attempts"], 5)) if retry else None,
                         attempts=r["attempts"]+1)
        r.update(op_generation=None, op_email=None)
        _save(conn, r, now)
