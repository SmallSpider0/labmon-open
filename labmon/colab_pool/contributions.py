"""公共资源提交与发布许可。事务只处理绑定和状态，文件内容不经过看板。"""
from __future__ import annotations

import hashlib
import json
import secrets

from .. import colab_drive_sync as DS, store as DB, util
from . import drive_plan, sharing
from .model import ColabPoolError, _actor_name, _json_loads_dict, _provider_row, canonical_pool_id, colab_pool_owner

POLICIES = ("auto_append", "submit", "owner_only")
CONFLICT = "正式资源已存在或正在发布，请使用新版本名"
ERRORS = {
    "conflict": CONFLICT,
    "binding_conflict": "目录、来源或文件身份变化，请检查重名和快捷方式",
    "permission_conflict": "无法确认池主所有权或公共区只读权限",
    "manifest": "复制内容校验失败",
    "transfer": "传输中断，请检查网络、权限和可用空间",
    "uncertain": "发布结果待核对，请池主核对正式目录",
}
_BUSY = 24 * 3600


def policy(state):
    return state.get("public_policy", POLICIES[0])


def view(conn, pid, state, viewer=None):
    items = []
    if conn is not None and DB._has_table(conn, "colab_public_submissions"):
        rows = conn.execute("""SELECT user,resource,state,updated_at,error FROM colab_public_submissions
            WHERE pool_id=? AND state!='published' AND (? IS NULL OR user=?)
            ORDER BY updated_at,user,resource""", (pid, viewer, viewer))
        items = [dict(user=u, resource=r, state=s, updated_at=t, error=e) for u, r, s, t, e in rows]
    return dict(public_policy=policy(state), public_submissions=items)


def _binding(conn, pid, user, mode):
    owner = colab_pool_owner(pid)
    if user.lower() != owner and mode == "owner_only":
        raise ColabPoolError(403, "本池仅允许池主添加公共资源")
    entries = drive_plan.bindings(conn, pid)
    entry = entries.get(user.lower())
    host = entries.get(owner)
    if not entry or not host or not host.get("public_binding") or not entry.get("public_binding"):
        raise ColabPoolError(403, "成员资格或公共目录授权无效")
    if (not drive_plan.ready(entry) or not drive_plan.ready(host)
            or sharing.shared_folder(conn, pid, user) != entry["folder_id"]
            or sharing.shared_folder(conn, pid, owner) != host["folder_id"]):
        raise ColabPoolError(403, "个人目录尚未就绪")
    identity = None
    if user.lower() != owner:
        permission = conn.execute("""SELECT s.permission_id FROM colab_drive_shares s
            JOIN colab_public_shares p ON s.pool_id=p.pool_id AND s.user=p.user
            JOIN account_google a ON a.user=s.user
            WHERE s.pool_id=? AND s.user=? AND a.google_email=s.desired_email
            AND s.desired_email=s.granted_email AND p.granted_email=s.granted_email
            AND s.permission_id=p.permission_id""", (pid, user)).fetchone()
        if not permission or not permission[0]:
            raise ColabPoolError(403, "个人目录与公共区授权账号不一致")
        identity = DS.permission_identity(permission[0])
    # 不对外返回绑定原值或邮箱。重新入池即使仍用同一目录也不能发布此前的投放。
    data = json.dumps([entry, host, identity], sort_keys=True).encode()
    return dict(identity=identity, user=entry["user"], folder_id=entry["folder_id"], public_binding=entry["public_binding"],
                binding=hashlib.sha256(data).hexdigest(), public_policy=mode, is_owner=user.lower() == owner)


def _file_id(body, key):
    value = body.get(key)
    if not DS.valid_drive_id(value):
        raise ColabPoolError(400, "文件标识不合法")
    return value


def _submit(conn, pid, user, resource, mode, body, now):
    info = _binding(conn, pid, user, mode)
    if body["action"] == "prepare":
        return info
    if info["is_owner"] or body.get("binding") != info["binding"]:
        raise ColabPoolError(409, "目录授权已变化，请重新提交")
    conn.execute("""INSERT INTO colab_public_submissions(pool_id,user,resource,binding,source_id,state,updated_at)
                    VALUES(?,?,?,?,?,'pending',?)""",
                 (pid, info["user"], resource, info["binding"], _file_id(body, "source_id"), now))
    return dict(state="pending", public_policy=mode)


def need_approval(conn, pid, user, mode, row):
    info = _binding(conn, pid, user, mode)
    if info["is_owner"] or not row or row["binding"] != info["binding"] or row["state"] not in ("pending", "failed"):
        raise ColabPoolError(409, "提交不存在、已失效或当前状态不可批准")


def _approve(conn, pid, user, resource, mode, row, now):
    need_approval(conn, pid, user, mode, row)
    conn.execute("""UPDATE colab_public_submissions SET state='approved',error=NULL,updated_at=?
                    WHERE pool_id=? AND user=? AND resource=?""", (now, pid, user, resource))
    return dict(state="approved")


def _begin(conn, pid, user, resource, mode, publisher, row, now):
    info = _binding(conn, pid, user, mode)
    if publisher != "owner":
        if info["is_owner"] or mode == "owner_only" or (mode == "submit" and (not row or row["state"] != "approved")):
            raise ColabPoolError(403, "当前策略不允许自动发布")
    if conn.execute("""SELECT 1 FROM colab_public_submissions WHERE pool_id=?
                       AND state IN ('copying','finalizing')""", (pid,)).fetchone():
        raise ColabPoolError(409, "本池已有发布进行中，请稍后重试")
    if info["is_owner"]:
        if row:
            raise ColabPoolError(409, CONFLICT)
        conn.execute("""INSERT INTO colab_public_submissions(pool_id,user,resource,binding,state,updated_at)
                        VALUES(?,?,?,?,'pending',?)""", (pid, user, resource, info["binding"], now))
    elif (not row or row["binding"] != info["binding"] or
          row["state"] not in ("pending", "approved") and not (row["state"] == "failed" and publisher == "owner")):
        raise ColabPoolError(409, "提交不存在或已失效")
    prefix = "own:" if publisher == "owner" else ("apv:" if row and row["state"] == "approved" else "auto:")
    claim = prefix + secrets.token_hex(16)
    conn.execute("""UPDATE colab_public_submissions SET claim=?,publisher=?,state='copying',updated_at=?,error=NULL
                    WHERE pool_id=? AND user=? AND resource=?""", (claim, publisher, now, pid, user, resource))
    owner = colab_pool_owner(pid)
    return dict(info, claim=claim, source_id=row["source_id"] if row else None,
                owner=owner, owner_folder_id=sharing.shared_folder(conn, pid, owner))


def _finish(conn, key, row, mode, publisher, body, now):
    pid, user, resource = key
    if not row or not row["claim"] or row["claim"] != body.get("claim") or row["publisher"] != publisher:
        raise ColabPoolError(409, "发布许可已失效")
    action = body["action"]
    state, target, error = row["state"], row["target_id"], None
    if action == "commit" and state == "copying":
        info = _binding(conn, pid, user, mode)
        claim = str(row["claim"] or "")
        allowed = (publisher == "owner"
                   or mode == "auto_append" and claim.startswith(("auto:", "apv:"))
                   or mode == "submit" and claim.startswith("apv:"))
        if info["binding"] != row["binding"] or not allowed:
            raise ColabPoolError(409, "目录授权或发布策略已变化")
        state, target = "finalizing", _file_id(body, "target_id")
        if target == row["source_id"]:
            raise ColabPoolError(409, "正式副本不能沿用投放文件")
        # 名称从这一刻起保留。即使移动回执丢失，也不能让其他同名项阻塞后续队列。
        conn.execute("""UPDATE colab_public_submissions SET state='failed',error=?,updated_at=?
                        WHERE pool_id=? AND resource=? AND state IN ('pending','approved')""", (CONFLICT, now, pid, resource))
    elif action == "done" and state in ("finalizing", "uncertain") and target == body.get("target_id"):
        state = "published"
    elif action == "fail" and state in ("copying", "finalizing"):
        if state == "finalizing":
            # 最后一次移动的回包可能丢失。保留名称，禁止另一提交重新占用。
            state, error = "uncertain", ERRORS["uncertain"]
        elif user.lower() == colab_pool_owner(pid):
            conn.execute("DELETE FROM colab_public_submissions WHERE pool_id=? AND user=? AND resource=?", key)
            return dict(state="failed")
        else:
            state, error = "failed", ERRORS.get(str(body.get("reason")), ERRORS["transfer"])
    else:
        raise ColabPoolError(409, "发布步骤或目标不匹配")
    conn.execute("""UPDATE colab_public_submissions SET state=?,target_id=?,error=?,updated_at=?
                    WHERE pool_id=? AND user=? AND resource=?""", (state, target, error, now, *key))
    return dict(state=state)


def need_actor(owner, actor, action):
    if not actor or (actor != owner and action not in ("prepare", "submit", "withdraw")):
        raise ColabPoolError(403, "仅池主可处理提交")


def need_user(actor, user, action):
    if not isinstance(user, str) or not user or (action in ("prepare", "submit", "withdraw") and user.lower() != actor):
        raise ColabPoolError(403, "不能代他人提交或撤回")


def need_drop(row):
    if not row or row["state"] not in ("pending", "approved", "failed", "copying"):
        raise ColabPoolError(409, "没有可撤回或拒绝的提交")


def need_available(conn, pid, resource):
    if conn.execute("""SELECT 1 FROM colab_public_submissions WHERE pool_id=? AND resource=?
                       AND state IN ('published','finalizing','uncertain')""", (pid, resource)).fetchone():
        raise ColabPoolError(409, CONFLICT)


def check_submission(conn, pid, actor, action, item, mode):
    """用与写事务相同的检查预判当前投放，绑定值不进入响应。"""
    user, resource = item["user"], item["resource"]
    need_actor(colab_pool_owner(pid), actor, action)
    need_user(actor, user, action)
    if action != "approve":
        return need_drop(item)
    need_available(conn, pid, resource)
    row = conn.execute("SELECT binding,state FROM colab_public_submissions WHERE pool_id=? AND user=? AND resource=?",
                       (pid, user, resource)).fetchone()
    need_approval(conn, pid, user, mode, dict(binding=row[0], state=row[1]) if row else None)


def run(pool_id, body, *, who=None, provider_id=None):
    """身份只取路由已验证的登录人或供给端令牌。"""
    pid = canonical_pool_id(pool_id)
    action = body.get("action")
    try:
        resource, = DS.public_assets([body.get("resource")])
    except DS.DriveSyncError as exc:
        raise ColabPoolError(400, str(exc)) from exc
    owner = colab_pool_owner(pid)
    actor = (_actor_name(who) or "").lower()
    publisher = "owner"
    if provider_id:
        if action not in ("begin", "commit", "done", "fail"):
            raise ColabPoolError(403, "供给端仅可自动发布")
        publisher = "provider:" + provider_id
    else:
        need_actor(owner, actor, action)
    user = body.get("user", actor)
    need_user(actor, user, action)
    key = pid, user, resource
    with DB.colab_write_tx("处理公共资源提交") as conn:
        now = util.now()
        pool = _provider_row(conn, pid)
        if not pool:
            raise ColabPoolError(403, "池不存在或无权访问")
        mode = policy(_json_loads_dict(pool[0]))
        if action in ("begin", "prepare"):
            expired = conn.execute("""UPDATE colab_public_submissions SET
                state=CASE state WHEN 'copying' THEN 'failed' ELSE 'uncertain' END,
                error=CASE state WHEN 'copying' THEN '发布超时' ELSE ? END
                WHERE pool_id=? AND state IN ('copying','finalizing') AND updated_at<?""",
                (ERRORS["uncertain"], pid, now-_BUSY))
            if expired.rowcount:
                DB.colab_bump_gen(conn, pool_id=pid)
        cur = conn.execute("SELECT * FROM colab_public_submissions WHERE pool_id=? AND user=? AND resource=?", key)
        raw = cur.fetchone()
        row = dict(zip((c[0] for c in cur.description), raw)) if raw else None
        if action in ("withdraw", "reject"):
            need_drop(row)
            conn.execute("DELETE FROM colab_public_submissions WHERE pool_id=? AND user=? AND resource=?", key)
            out = dict(state="withdrawn" if action == "withdraw" else "rejected")
        elif action in ("approve", "prepare", "submit", "begin"):
            need_available(conn, pid, resource)
            if action == "approve":
                out = _approve(conn, pid, user, resource, mode, row, now)
            elif action == "begin":
                out = _begin(conn, pid, user, resource, mode, publisher, row, now)
            elif row:
                raise ColabPoolError(409, "已有同名提交，请先撤回或使用新版本名")
            else:
                out = _submit(conn, pid, user, resource, mode, body, now)
        else:
            out = _finish(conn, key, row, mode, publisher, body, now)
        if action != "prepare":
            DB.colab_bump_gen(conn, pool_id=pid)
        return dict(ok=True, **out)
