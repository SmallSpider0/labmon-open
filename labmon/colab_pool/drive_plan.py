"""Colab 租约的固定同步计划、执行副本与本人结果投影。"""
from __future__ import annotations

import re
import shlex
import sqlite3

from .. import colab_drive_sync as DS, store as DB
from ..worker import pure as WP
from .model import (ColabPoolError, _actor_name, _json_loads_dict, _provider_row, _pool_requires_drive_sync_in_conn,
                    colab_pool_owner)

PIP_CACHE = "/tmp/labmon/pip-cache"


def hints(cmd):
    if "drive=" not in cmd and "pull=" not in cmd:
        return {}
    tail = cmd[len(WP.job_body(cmd)):].lstrip()
    out = {}
    for token in re.split(r"[,\s]+", tail[1:] if tail.startswith("#") else ""):
        key, sep, value = token.partition("=")
        if key not in ("drive", "pull") or not sep:
            continue
        if key in out or key == "pull" and value != "none":
            raise ColabPoolError(400, "同步提示重复或不合法，请使用 drive=相对子目录、drive=none 或 pull=none")
        try:
            out[key] = DS.strict_relative(value)
        except DS.DriveSyncError as exc:
            raise ColabPoolError(400, str(exc)) from None
    return out


def waiting(result):
    return result.get("state") in ("preparing", "running", "finalizing", "pushing_ckpt", "pushing_out", "rescuing")


def materialize(payload, cwd="."):
    """只修改发向 Agent 的单行副本。"""
    payload["env"] = {"PIP_CACHE_DIR": PIP_CACHE}
    if cwd == ".":
        return
    if "/" in DS.strict_relative(cwd):
        raise ColabPoolError(400, "解压工作目录只能是一个顶层目录")
    prefix = 'cd -- "$LABMON_WORK_DIR"/' + shlex.quote(cwd) + ' || exit 125; '
    if not payload["cmd"].startswith(prefix):
        payload["cmd"] = prefix + payload["cmd"]
        payload["line"] = payload["line"].partition("|")[0] + "| " + payload["cmd"]


def queue_env(work):
    return WP.rewrite_queue_env(f"export PIP_CACHE_DIR={PIP_CACHE}\n", work+"/.state", work+"/.logs")[0]


def bindings(conn, pid):
    """一次读取成员与绑定，未建共享表的只读旧库保留原成员名单。"""
    try:
        rows = conn.execute("""
            SELECT m.user,s.binding_id,s.generation,s.folder_id,s.state FROM colab_pool_members m
            LEFT JOIN colab_drive_shares s ON m.pool_id=s.pool_id AND m.user=s.user COLLATE NOCASE
            WHERE m.pool_id=?""", (pid,))
    except sqlite3.OperationalError:
        if DB._has_table(conn, "colab_drive_shares"):
            raise
        rows = conn.execute("SELECT user,NULL,NULL,NULL,NULL FROM colab_pool_members WHERE pool_id=?", (pid,))
    return {name.lower(): dict(user=name, binding_id=bid, binding_generation=gen, folder_id=fid, state=st)
            for name, bid, gen, fid, st in rows}


def scan_targets(pid, owner_folder_id):
    """供给端低频请求。只给当前绑定下的自定义交付根，不含文件或子项。"""
    with DB.colab_read_conn() as conn:
        if conn is None or not DB._has_table(conn, "colab_drive_shares"):
            return {}
        shares = bindings(conn, pid)
        owner = shares.get(colab_pool_owner(pid)) or {}
        if not owner_folder_id or owner.get("folder_id") != owner_folder_id or owner["state"] != "shared":
            return {}
        targets = {}
        rows = conn.execute("""SELECT submitted_by,meta_json FROM colab_attempts
                               WHERE pool_id=? AND meta_json LIKE '%"relative_dir"%'""", (pid,))
        for user, raw in rows:
            plan = _json_loads_dict(raw).get("drive_plan") or {}
            binding = shares.get(user.lower())
            path = plan.get("relative_dir")
            if (plan.get("mode") == "auto" and path and path.split("/")[0] != "projects"
                    and matches(plan, binding)):
                targets.setdefault(binding["folder_id"], set()).add(DS.strict_relative(path))
        return {fid: sorted(paths) for fid, paths in targets.items()}


def policy(conn, pid, now, ps=None):
    from .. import agent
    status = agent.provider_status(pid, t=now)
    if ps is None:
        row = _provider_row(conn, pid)
        ps = _json_loads_dict(row[0]) if row else {}
    if isinstance(ps.get("require_drive_sync"), bool):
        status = dict(status, require_drive_sync=ps["require_drive_sync"])
    required = _pool_requires_drive_sync_in_conn(conn, pid, ps=ps, status=status)
    # 心跳丢失或旧端接管时仍须识别已绑定的成员，避免降级成纯计算。
    return status, bindings(conn, pid), required


def plan_for(job, policy_data):
    status, shares, required = policy_data
    opts = job.get("hints") or {}
    if opts.get("invalid_drive"):
        job["drive_block_reason"] = "invalid_drive"
        return None
    if opts.get("drive") == "none":
        return dict(version=1, mode="off")
    if status.get("require_drive_sync") is False and not (opts.get("drive") or opts.get("pull")):
        return dict(version=1, mode="off" if status.get("sync_protocol") else "unavailable")
    name = job["submitted_by"].lower()
    binding = shares.get(name) or {}
    if not status.get("drive_sync_ready") or binding.get("state") != "shared" or not binding.get("folder_id"):
        if (opts.get("drive") or opts.get("pull") or status.get("drive_share_ready") or binding.get("folder_id")
                or required and status.get("sync_protocol")):
            job["drive_block_reason"] = ("drive_auth_upgrade_required" if status.get("drive_share_ready") and not status.get("drive_sync_ready")
                                         else "drive_binding_pending" if status.get("drive_sync_ready") else "drive_not_ready")
            return None
        return dict(version=1, mode="legacy" if required else "unavailable")
    return dict(version=1, mode="auto", pull=opts.get("pull") != "none",
                relative_dir=opts.get("drive") or "projects/" + job["project"],
                binding_id=binding["binding_id"], binding_generation=binding["binding_generation"])


def clear(card):
    for key in ("sync_mode", "drive_stage", "drive_verified", "delivery_until", "prepare_until", "previous_lease_id",
                "prepared_launch", "require_drive_sync", "prepare_failed"):
        card.pop(key, None)


def reserve(card, plan, now, *, hot):
    mode = plan["mode"]
    card.update(sync_mode=mode, require_drive_sync=mode in ("auto", "legacy"), result_state="unknown")
    for key in ("prepare_until", "delivery_until", "drive_stage", "drive_verified"):
        card.pop(key, None)
    if mode == "auto":
        card.update(drive_stage="preparing", prepare_until=now+300)
        card["start_deadline" if hot else "launch_deadline"] = now+300


def start_delivery(card, now):
    from ..colab_vm_guard import RESULT_RESCUE_HARD_S
    if card.get("sync_mode") == "auto":
        card.setdefault("delivery_until", now+RESULT_RESCUE_HARD_S)


def matches(plan, binding):
    return bool(binding and binding["state"] == "shared" and binding["folder_id"]
                and all(binding[k] == plan.get(k) for k in ("binding_id", "binding_generation")))


def valid_start(conn, pid, card):
    if card.get("sync_mode") != "auto":
        return True
    from .. import agent
    if card.get("drive_stage") != "ready" or not agent.provider_status(pid).get("drive_sync_ready"):
        return False
    if card.get("state") == "launching":
        row = conn.execute("SELECT meta_json FROM colab_leases WHERE pool_id=? AND lease_id=? AND state='active'",
                           (pid, card["lease_id"])).fetchone()
    else:
        row = conn.execute("SELECT a.meta_json FROM colab_attempts a JOIN colab_leases l ON l.pool_id=a.pool_id "
                           "AND l.host_id=a.host_id AND l.instance_id=a.instance_id WHERE l.pool_id=? AND l.lease_id=? "
                           "AND l.state='active' AND a.attempt_id=? AND a.status='running'",
                           (pid, card["lease_id"], card["attempt_id"])).fetchone()
    if not row:
        return False
    plan = _json_loads_dict(row[0]).get("drive_plan") or {}
    return matches(plan, bindings(conn, pid).get(card["submitted_by"].lower()))


def web_link(fid):
    if not isinstance(fid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", fid):
        raise ColabPoolError(400, "目录标识不合法")
    return "https://drive.google.com/drive/folders/" + fid


def _project(row, viewer):
    aid, jid, pid, project, user, iid, status, raw, bid, gen, shared, fid, member, host, name = row
    if not member and user.lower() != colab_pool_owner(pid):
        return None
    meta = _json_loads_dict(raw)
    plan = meta.get("drive_plan") or {}
    if plan.get("mode") not in ("auto", "off"):
        return None
    result = meta.get("drive_result") or {}
    state = result.get("state", "running")
    if plan["mode"] == "off":
        state = "off"
    elif state in ("running", "preparing") and status not in ("running", "stopping"):
        state = "finalizing"
    view = dict(state=state)
    if state in ("rescuing", "expired", "not_started"):
        view["error_code"] = result.get("error_code") or ("prepare_failed" if state == "not_started" else "result_unconfirmed")
    if state == "confirmed":
        view["confirmed_at"] = result.get("updated_at")
    private = (user.lower() == viewer.lower() and matches(plan, dict(binding_id=bid, binding_generation=gen,
                                                                     folder_id=fid, state=shared)))
    if private and state == "confirmed":
        link = web_link(result["folder_id"])
        view.update(relative_dir=f"{plan['relative_dir']}/runs/{jid}", folder_id=result["folder_id"],
                    webViewLink=link, web_url=link, generation=result["generation"], run_id=iid,
                    fetch_command=shlex.join(["labmon", "colab", "drive", "fetch", pid, "--project", project,
                                              "--job", str(jid), "--attempt-id", aid, "--dst", "./results"]))
    return dict(job_id=jid, attempt_id=aid, pool_id=pid, drive_result=view)


def results(project, viewer, *, attempts=(), pool=None, job_id=None, attempt_id=None, current=False, history=False):
    """对当前查看者一次批量回查。公共快照与等待游标都不保存目录。"""
    user = _actor_name(viewer)
    if not user:
        return {}
    args = [user.lower()]
    clause = """EXISTS (SELECT 1 FROM colab_pool_members v
                 WHERE v.pool_id=a.pool_id AND lower(v.user)=?)"""
    if not history:
        clause += " AND a.project=?"
        args.append(project)
    if current:
        clause += " AND EXISTS (SELECT 1 FROM colab_jobs j WHERE j.job_id=a.job_id AND j.current_attempt_id=a.attempt_id)"
    if pool:
        clause += " AND a.pool_id=? AND a.job_id=? AND lower(a.submitted_by)=?"
        args.extend([pool, job_id, user.lower()])
        if attempt_id:
            clause += " AND a.attempt_id=?"
            args.append(attempt_id)
        else:
            clause += " ORDER BY a.start_ts DESC,a.rowid DESC LIMIT 1"
    else:
        ids = sorted(set(x for x in attempts if x))
        if not ids:
            return {}
        clause += " AND a.attempt_id IN (" + ",".join("?" for _ in ids) + ")"
        args.extend(ids)
    with DB.colab_read_conn() as conn:
        if conn is None or not DB._has_table(conn, "colab_drive_shares"):
            return {}
        rows = conn.execute("""
            SELECT a.attempt_id,a.job_id,a.pool_id,a.project,a.submitted_by,a.instance_id,a.status,a.meta_json,
                   s.binding_id,s.generation,s.state,s.folder_id,m.user,a.host_id,a.job_name
            FROM colab_attempts a
            LEFT JOIN colab_drive_shares s ON s.pool_id=a.pool_id AND s.user=a.submitted_by
            LEFT JOIN colab_pool_members m ON m.pool_id=a.pool_id AND lower(m.user)=lower(a.submitted_by)
            WHERE """ + clause, args)
        return {(r[0], r[2], r[3], r[-2], r[5], r[-1]) if history else r[0]: v
                for r in rows if (not isinstance(attempts, dict) or r[-1] in attempts[r[0]])
                and (v := _project(r, user))}


def attach_history(view, viewer):
    """只改裁剪后主机的派生行，跨项目一次查回历史尝试（允许已重跑）。"""
    pending = []
    for host in (view.get("hosts") or []) + (view.get("ephemeral_ended") or []):
        if not host.get("done") or not host.get("colab_pool"):
            continue
        rows = host["done"] = [dict(row) for row in host["done"] if isinstance(row, dict)]
        for row in rows:
            row.pop("drive_result", None)
            aid = DB.row_attempt_id(row)
            if aid:
                pending.append(((aid, host["colab_pool"], row.get("project"), host["id"],
                                 host.get("instance_id"), row.get("name")), row))
    if pending:
        found = results(None, viewer, attempts=[k[0] for k, _ in pending], history=True)
        for key, row in pending:
            if key in found:
                row["drive_result"] = found[key]["drive_result"]
    return view


def attach(rows, project, viewer):
    found = results(project, viewer, current=True, attempts=[r.get("attempt_id") for r in rows])
    for r in rows:
        r.pop("drive_result", None)
        r.update(found.get(r.get("attempt_id"), {}))


def delivery_alerts(project, viewer):
    """仅给提交者的稳定告警键，沿用 wait 的写出后确认和去重。"""
    with DB.colab_read_conn() as conn:
        if conn is None or not DB._has_table(conn, "colab_drive_shares"):
            return {}
        rows = conn.execute("""
            SELECT a.attempt_id,a.job_id,a.job_name,a.meta_json
              FROM colab_attempts a JOIN colab_pool_members m
                ON m.pool_id=a.pool_id AND lower(m.user)=lower(a.submitted_by)
             WHERE a.project=? AND lower(a.submitted_by)=? AND a.meta_json LIKE '%"drive_result"%'
             ORDER BY a.start_ts DESC LIMIT 50""", (project, viewer.lower()))
        alerts = {}
        for aid, jid, name, raw in rows:
            result = _json_loads_dict(raw).get("drive_result") or {}
            state = result.get("state")
            if state in ("rescuing", "expired"):
                reason = "正在自动重试，已暂停复用" if state == "rescuing" else "抢救窗口到期，交付未确认"
                alerts[f"drive:{aid}:{state}"] = f"任务 {name}（编号 {jid}）产物与完整日志{reason}"
        return alerts
