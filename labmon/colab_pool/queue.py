"""原生队列操作、受控终止与日志读取。"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from .. import fleetgrab as FG
from .. import projects as PJ
from .. import store as DB
from .. import util
from ..config import project_pauses
from ..records import log_events, retry_audit
from ..state import load_json
from ..worker import ops as WOPS
from ..worker import pure as WP

from . import drive_plan as DP, reservations as R
from .reservations import _reindex_positions
from .attempts import (
    _mark_card_resetting_in_tx, stopping_lease, _build_kill_stages, _enter_releasing_in_tx, _online_pool_agent_host, _require_project_active,
    _LogSource, _read_live_tail, save_before_stop, _set_attempt_kill_stage_in_tx, record_attempt_finish,
)
from .model import (
    _parse_and_validate_line, _queue_hints, _reparse_queued_job,
    _refresh_unsubmitted_task_targets, _pool_effective_targets, _is_cpu_only_hints, job_targets, normalize_job_gpu,
    slot_items, ColabPoolError, KILL_STAGE_LABELS, LOG_MAX_BYTES, LOG_MAX_LINES, _actor_name, _blank_colab_grab,
    _canonical_user, _json_dumps, _json_loads_dict, _launching_job_ids, _mapping_or_empty, _max_batch_lines,
    _norm_colab_grab, _provider_row, _save_grab_in_tx, _truncate_utf8_tail, colab_pool_owner,
    SNAPSHOT_CUT, clean_log, split_colab_target,
)
from .pools import (
    _POOL_SELECT, _ensure_pool_row_in_tx, _is_member_in_conn, _pool_grab, _require_member_in_tx,
    ensure_migrated, need_pool_member, need_card_release, is_owner, user_pool_ids,
)
from .leases import cancel_launch_in_tx, launch_write_tx, current_idle_policy, reconcile_reset_ack, settle_start_stop
from .provider import flush_pool_side_effects

if TYPE_CHECKING:
    from ..config import Actor


def _build_queue_text(par: int, rows: Sequence[tuple[str, str]]) -> str:
    """将 SQLite 队列行还原为清单文本以复用 worker.ops.check_cycle 纯校验规则。"""
    lines: list[str] = []
    if par > 1:
        lines.append(f"# labmon: par={par}")
    for _name, line_txt in rows:
        lines.append(line_txt)
    return "\n".join(lines) + ("\n" if lines else "")


def _check_queue_cycle(
    project: str,
    par: int,
    rows: Sequence[tuple[str, str, str]],
) -> str | None:
    """复用 worker.ops.check_cycle 按真实并行数 par 检查显式依赖环和串行顺序环。"""
    text = _build_queue_text(par, [(r[0], r[1]) for r in rows])
    done = {r[0] for r in rows if r[2] == "done"}
    failed = {r[0] for r in rows if r[2] in ("failed", "killed")}
    running = {r[0] for r in rows if r[2] in ("running", "stopping")}
    return WOPS.check_cycle(text, project, done=done, failed=failed, running=running)


def _norm_jobs_name(jobs: str) -> str:
    from .. import queuectl as QCTL
    try:
        return QCTL.validate_new_queue_name(jobs)
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e


def _default_root(pool_id: str, project: str) -> str:
    return f"/{pool_id}/{project}"


def _clean_logical_root(pool_id: str, project: str, root: str | None) -> str:
    if not root:
        return _default_root(pool_id, project)
    r = root.strip()
    if any(c in r for c in ("\x00", "\r", "\n")) or ".." in WP.path_parts(r):
        raise ColabPoolError(400, f"清单目录 root 无效：{root}")
    return WP.norm_path(r)


def queue_new(
    who: Actor | None,
    project: str,
    pool_id: str,
    jobs: str,
    *,
    root: str | None = None,
    par: int | float | str = 1,
    env_from: str | None = None,
    gpu: str | None = None,
    stop: str | None = None,
    snap: dict[str, Any] | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """在 Colab 池中新建原生 SQLite 队列（0 台在线 VM 可用；明确拒绝 --env-from）。"""
    from .. import queuectl as QCTL

    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    if gpu is not None:
        gpu = normalize_job_gpu(gpu)
    if env_from:
        raise ColabPoolError(400, "Colab 池原生队列不支持 --env-from（运行时环境由池实例按项目配置注入）")
    try:
        par_val = QCTL.validate_par(par)
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e
    if stop is not None and stop not in ("boundary", "term"):
        raise ColabPoolError(400, f"非法的停止策略 stop：{stop}（仅支持 boundary 或 term）")
    nj = _norm_jobs_name(jobs)
    nr = _clean_logical_root(pid, project, root)

    owner = colab_pool_owner(pid)
    assert owner is not None
    actor = _actor_name(who) or _canonical_user(owner)
    now = util.now() if t is None else float(t)

    with PJ._reg_locked():
        _require_project_active(project)
        if why := PJ.check_compute_target(project, pid, who=who, snap=snap):
            raise ColabPoolError(403, why)
        with DB.colab_write_tx("新建 Colab 池原生队列") as conn:
            _ensure_pool_row_in_tx(conn, owner, t=now)
            _require_member_in_tx(conn, pid, who)
            exists = conn.execute(
                "SELECT 1 FROM colab_queues WHERE pool_id = ? AND project = ? AND jobs_name = ?",
                (pid, project, nj),
            ).fetchone()
            if exists is not None:
                raise ColabPoolError(409, f"{pid} 上已存在项目 {project} 的队列 {nj}")
            conn.execute(
                "INSERT INTO colab_queues(pool_id, project, jobs_name, root, par, stop_policy, created_by, created_at, updated_at, default_gpu) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (pid, project, nj, nr, par_val, stop, actor, now, now, gpu),
            )
            DB.colab_bump_gen(conn, pool_id=pid)

    extra = f"（par={par_val}）" if par_val > 1 else ""
    if gpu:
        extra += f"（默认 gpu={gpu}）"
    msg = f"{actor} 在 Colab 池 {pid} 新建原生队列 {nj}{extra}"
    log_events([{
        "kind": "queue_edit", "host": pid, "project": project,
        "action": "new", "actor": actor, "queue": f"{nr}/{nj}",
        "par": par_val, "msg": msg,
    }])
    return {
        "ok": True, "host": pid, "root": nr, "jobs": nj, "env": None,
        "project": project, "par": par_val, "backend": "colab_pool", "gpu": gpu,
        "out": f"[labmon] {msg}\n",
    }


def _load_queue_rows_in_conn(conn: sqlite3.Connection, queue_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT j.job_id, j.name, j.line, j.cmd, j.pos, j.status, j.requeue_on_stop, j.submitted_by, "
        "j.current_attempt_id, j.last_host, j.rc, j.start_ts, j.end_ts, j.est_min, j.gpu_n, "
        "j.hints_json, j.log_tail, j.last_line, j.log_mtime, j.artifact_dir, j.updated_at, a.instance_id, a.meta_json, "
        "(SELECT a2.meta_json FROM colab_attempts a2 WHERE a2.job_id = j.job_id AND a2.pool_id = j.pool_id ORDER BY a2.start_ts DESC, a2.rowid DESC LIMIT 1) "
        "FROM colab_jobs j LEFT JOIN colab_attempts a ON j.current_attempt_id = a.attempt_id "
        "WHERE j.queue_id = ? ORDER BY j.pos ASC, j.job_id ASC",
        (queue_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        # 当前 attempt 优先；--requeue 清空 current_attempt_id 后按最近一次带独立停止操作身份的 attempt 保留四阶段查询
        am = _json_loads_dict(r[22]) if r[22] else (_json_loads_dict(r[23]) if r[23] else {})
        has_stop_op = bool(am.get("stop_op_id") or am.get("kill_requested") or am.get("budget_stopped"))
        ks = (str(am.get("kill_stage") or "") or None) if has_stop_op else None
        kr = bool(am.get("kill_release"))
        sop_id = str(am.get("stop_op_id") or "") or None
        out.append({
            "job_id": int(r[0]), "name": str(r[1]), "line": str(r[2]), "cmd": str(r[3]),
            "pos": int(r[4]), "status": str(r[5]), "requeue_on_stop": bool(r[6]),
            "submitted_by": str(r[7] or ""), "attempt_id": r[8], "host": r[9], "rc": r[10],
            "start_ts": r[11], "end_ts": r[12], "est_min": r[13], "gpu_n": r[14],
            "hints": _json_loads_dict(r[15]), "log_tail": r[16], "last_line": r[17],
            "log_mtime": r[18], "artifact_dir": r[19], "updated_at": float(r[20] or 0.0),
            "instance_id": r[21],
            **({"kill_stage": ks, "kill_stages": _build_kill_stages(ks, release=kr)} if ks else {}),
            **({"stop_op_id": sop_id} if (ks and sop_id) else {}),
        })
    return out


def _queue_display(conn, pid, project, jlist, who):
    rows_out: list[dict[str, Any]] = []
    counts = {"total": len(jlist), "pending": 0, "running": 0, "done": 0, "failed": 0, "verify": 0}
    for idx, jr in enumerate(jlist, start=1):
        st = jr["status"]
        if st == "queued":
            st_disp = "pending"
            counts["pending"] += 1
        elif st in ("running", "stopping"):
            st_disp = "running"
            counts["running"] += 1
        elif st == "done":
            st_disp = "done"
            counts["done"] += 1
        elif st in ("failed", "killed"):
            st_disp = "failed"
            counts["failed"] += 1
        else:
            st_disp = "verify"
            counts["verify"] += 1
        rows_out.append({
            "lineno": idx, "job_id": jr["job_id"],
            "name": jr["name"],
            "gpu": "CPU" if _is_cpu_only_hints(jr["hints"]) else jr["hints"].get("gpu"),
            "vram": jr["hints"].get("vram"),
            "line": jr["line"],
            "raw": jr["line"],
            "status": st_disp,
            "raw_status": st,
            "host": jr["host"],
            "submitted_by": jr["submitted_by"],
            "attempt_id": jr["attempt_id"],
            "rc": jr["rc"],
            **({"kill_stage": jr["kill_stage"], "kill_stages": jr["kill_stages"]} if jr.get("kill_stage") else {}),
            **({"stop_op_id": jr["stop_op_id"]} if jr.get("stop_op_id") else {}),
        })
    _project_queue_rows(conn, pid, project, jlist, who, rows_out)
    return rows_out, counts


def _project_queue_rows(conn, pid, project, jlist, who, rows_out):
    prow = _provider_row(conn, pid)
    grab = _norm_colab_grab(_json_loads_dict(prow[0] if prow else "{}").get("grab"))
    cards = DB.launching_jobs(grab)
    running = {c["cancel_running"] for c in grab["warm_cards"].values() if c.get("cancel_running")}
    denial = _queue_denial(pid, who, project)
    for row in rows_out:
        if row["raw_status"] == "queued":
            card = cards.get(row["job_id"])
            row.update(reservation_fields(card))
            row["actions"] = waiting_actions(denial, who, row["submitted_by"], row["reservation_state"],
                                             blocked=bool(card and R.downstream(jlist, project, [row["name"]])))
        elif row["raw_status"] == "running" and row["attempt_id"] in running:
            row.update(reservation_fields(None, running=True))


def queue_ls(
    who: Actor | None,
    project: str,
    *,
    pool_id: str | None = None,
    jobs: str | None = None,
    root: str | None = None,
) -> list[dict[str, Any]]:
    """列出项目在 Colab 池中的原生队列（0 台在线 VM 正常返回；严格按池成员过滤；明确 1-based 行号与原始行）。"""
    ensure_migrated()
    target_pid: str | None = None
    eff_jobs = jobs
    if pool_id is not None:
        cp_pool, cp_jobs = split_colab_target(pool_id)
        if jobs and cp_jobs and WP.norm_path(jobs.strip()) != WP.norm_path(cp_jobs.strip()):
            raise ColabPoolError(400, f"目标清单冲突：{pool_id} 与 --jobs {jobs} 不一致")
        target_pid = need_pool_member(cp_pool, who)
        eff_jobs = jobs or cp_jobs
    allowed_pids: set[str] | None = None if who is None else user_pool_ids(who)
    norm_j = WP.norm_path(eff_jobs.strip()) if eff_jobs else None
    norm_r = WP.norm_path(root.strip()) if root else None

    with DB.colab_read_conn() as conn:
        if conn is None:
            return []
        clauses = ["project = ?"]
        params: list[Any] = [project]
        if target_pid is not None:
            clauses.append("pool_id = ?")
            params.append(target_pid)
        # 备机只读旧库，全部备份升级到 v7 后可删缺列分支。
        gpu_col = "default_gpu" if DB.has_queue_gpu(conn) else "NULL"
        qrows = conn.execute(
            f"SELECT queue_id, pool_id, jobs_name, root, par, stop_policy, {gpu_col} FROM colab_queues "
            f"WHERE {' AND '.join(clauses)} ORDER BY pool_id ASC, queue_id ASC",
            params,
        ).fetchall()
        out: list[dict[str, Any]] = []
        pauses = project_pauses()
        for qid, pid, jname, qroot, par, _stop, gpu in qrows:
            pids = str(pid)
            if allowed_pids is not None and pids not in allowed_pids:
                continue
            if norm_j and WP.norm_path(str(jname)) != norm_j:
                continue
            if norm_r and WP.path_key(str(qroot)) != WP.path_key(norm_r):
                continue
            jlist = _load_queue_rows_in_conn(conn, int(qid))
            rows_out, counts = _queue_display(conn, pids, project, jlist, who)
            out.append({
                "host": pids,
                "root": str(qroot),
                "jobs": str(jname),
                "project": project,
                "pool": pids,
                "par": int(par), "gpu": gpu,
                "backend": "colab_pool",
                "paused": pauses.reason(pids, project),
                "counts": counts,
                "rows": rows_out,
            })
        DP.attach([r for q in out for r in q["rows"]], project, who)
        return out


def _get_queue_in_conn(conn: sqlite3.Connection, pool_id: str, project: str, jobs: str) -> tuple[int, str, int]:
    nj = WP.norm_path(jobs.strip())
    row = conn.execute(
        "SELECT queue_id, root, par FROM colab_queues WHERE pool_id = ? AND project = ? AND jobs_name = ?",
        (pool_id, project, nj),
    ).fetchone()
    if row is None:
        raise ColabPoolError(
            404,
            f"Colab 池 {pool_id} 中尚未建队列 {nj}（项目 {project}）；请先执行：labmon queue new {pool_id} {nj} --project {project}",
        )
    return int(row[0]), str(row[1]), int(row[2])


def _target_blocks(conn, pid, rows):
    pool = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
    allowed = _pool_effective_targets(pool, _pool_grab(pool)[1])
    return {r["name"]: reason for r in rows if (reason := job_targets(r["hints"], allowed)[1])}


def _queue_feedback(msg, blocked):
    return {"target_blocks": blocked,
            "out": f"[labmon] {msg}\n" + "".join(f"{name} 暂无法开卡，{why}\n" for name, why in blocked.items())}


def queue_add(
    who: Actor | None,
    project: str,
    pool_id: str,
    jobs: str,
    lines: list[str],
    *,
    before: str | None = None,
    snap: dict[str, Any] | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """向 Colab 池原生队列追加（或 --before 插前）任务行：事务内按真实 par 防环、复核成员与项目生命周期（P1-02/P1-15/P1-18）。"""
    from .. import queuectl as QCTL

    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    if not isinstance(lines, list) or not lines:
        raise ColabPoolError(400, "至少提供一条任务行")
    max_b = _max_batch_lines()
    if len(lines) > max_b:
        raise ColabPoolError(400, f"单次最多追加 {max_b} 条任务行")
    try:
        before_name = QCTL.validate_job_name(before) if before else None
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e

    parsed: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for lno, raw_ln in enumerate(lines, start=1):
        it = _parse_and_validate_line(raw_ln, lineno=lno)
        if it["name"] in seen:
            raise ColabPoolError(409, f"第 {lno} 行与第 {seen[it['name']]} 行重名：{it['name']}")
        seen[it["name"]] = lno
        parsed.append(it)
    if before_name and before_name in seen:
        raise ColabPoolError(400, f"插前目标 {before_name} 不能与本次新增任务同名")

    actor = _actor_name(who) or _canonical_user(colab_pool_owner(pid) or "")
    now = util.now() if t is None else float(t)
    nj = WP.norm_path(jobs.strip())

    with PJ._reg_locked():
        _require_project_active(project)
        with DB.colab_write_tx("向 Colab 池队列追加任务") as conn:
            _require_member_in_tx(conn, pid, who)
            qid, qroot, par = _get_queue_in_conn(conn, pid, project, nj)
            existing = _load_queue_rows_in_conn(conn, qid)
            ex_names = {r["name"] for r in existing}
            dup = [it["name"] for it in parsed if it["name"] in ex_names]
            if dup:
                raise ColabPoolError(409, f"队列 {nj} 已存在同名任务：{'、'.join(dup[:5])}")

            insert_idx = len(existing)
            if before_name is not None:
                pos_map = {r["name"]: idx for idx, r in enumerate(existing)}
                if before_name not in pos_map:
                    raise ColabPoolError(404, f"找不到插前目标任务：{before_name}")
                insert_idx = pos_map[before_name]

            # 事务内按真实 par 校验依赖环和串行顺序
            combined_rows: list[tuple[str, str, str]] = [(r["name"], r["line"], r["status"]) for r in existing]
            for off, it in enumerate(parsed):
                combined_rows.insert(insert_idx + off, (it["name"], it["line"], "queued"))
            cyc = _check_queue_cycle(project, par, combined_rows)
            if cyc:
                raise ColabPoolError(400, f"写入后将导致依赖成环或并行死锁：{cyc}")

            new_ids: list[int] = []
            _queue_hints(conn, qid, parsed)
            blocked = _target_blocks(conn, pid, parsed)
            for it in parsed:
                hints = it["hints"]
                cur = conn.execute(
                    "INSERT INTO colab_jobs(queue_id, pool_id, project, name, line, cmd, pos, status, "
                    "submitted_by, est_min, gpu_n, hints_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 0, 'queued', ?, ?, ?, ?, ?, ?)",
                    (
                        qid, pid, project, it["name"], it["line"], it["cmd"],
                        actor, hints.get("est_min"), hints.get("ngpu"),
                        _json_dumps(hints), now, now,
                    ),
                )
                assert cur.lastrowid is not None
                new_ids.append(int(cur.lastrowid))

            ordered_ids = [r["job_id"] for r in existing]
            ordered_ids[insert_idx:insert_idx] = new_ids
            _reindex_positions(conn, qid, ordered_ids)
            conn.execute("UPDATE colab_queues SET updated_at = ? WHERE queue_id = ?", (now, qid))
            DB.colab_bump_gen(conn, pool_id=pid)
            total = len(ordered_ids)

    added = [it["name"] for it in parsed]
    pos_txt = f"（插在 {before_name} 前）" if before_name else ""
    msg = f"{actor} 向 {pid} 的 {nj} 追加 {len(added)} 条任务{pos_txt}：{'、'.join(added[:5])}" + (f" 等 {len(added)} 条" if len(added) > 5 else "")
    log_events([{
        "kind": "queue_edit", "host": pid, "project": project,
        "action": "add", "actor": actor, "queue": f"{qroot}/{nj}",
        "jobs": added, "msg": msg,
    }])
    FG.notify_grab_wake()
    return {
        "ok": True, "host": pid, "root": qroot, "jobs": nj, "project": project,
        "job_ids": dict(zip(added, new_ids)), "added": added, "before": before_name, "total": total, "backend": "colab_pool",
        **_queue_feedback(msg, blocked),
    }


def _action(reason=None, *, confirm=False, visible=True):
    """只描述新动作。已受理请求的幂等重放不再给出第二个入口。"""
    return dict(allowed=reason is None, reason=reason, confirm=confirm, visible=visible)


def _queue_denial(pid, who, project, release=False):
    from .. import lease, users
    if not project or not isinstance(who, users.Ident):
        return "没有可操作的任务"
    try:
        users._require_scope(who, "project")
        if not lease.primary():
            return "备用看板仅可查看，请切换到主看板"
        users.need_queue_host_manage(who, pid, release=release)
        (need_card_release if release else need_pool_member)(pid, who)
        users.need_project(who, project)
    except (users.Denied, ColabPoolError) as exc:
        return exc.msg
    return None


_CANCEL_HINT = "任务正在启动实例中，不能直接移除，请用 labmon queue rm --cancel-reservation 申请撤单"
_CHANGED = "排队任务已变化，请刷新后重新确认"
_CANCEL_MESSAGES = {
    "removed": "已取消预约并移除任务",
    "cancel_pending": "已停止后续启动，正在核验原任务是否运行",
    "provider_offline": "已停止后续启动。供给端离线，暂时无法确认原任务是否运行",
    "running_confirmed": "任务已启动，未移除。如需停单，请确认后使用 labmon queue kill",
    "review_required": "预约身份、执行或结果证据待核对，已停止后续启动并保留隔离",
    "lease_frozen": "主备切换中，已停止后续启动，等待解冻后核验",
    "identity_conflict": "实例身份冲突，已停止后续启动并保留隔离",
    "launch_unverified": "原启动结果无法核实，已停止后续启动并保留隔离",
    "result_protected": "任务结果仍需保护，已停止后续启动并保留隔离",
}


def _cancel_denial(who, submitter):
    if who is not None and getattr(who, "role", None) != "admin" and (_actor_name(who) or "").lower() != submitter.lower():
        return "普通成员只能取消自己提交的预约"
    return None


def reservation_fields(card, *, running=False):
    if running:
        state, reason = "running_confirmed", _CANCEL_MESSAGES["running_confirmed"]
    elif not card:
        state, reason = "queued", None
    elif card.get("launch_cancel"):
        state, reason = "cancel_pending", "撤单核验中，已停止后续启动"
    elif card.get("state") == "reconcile_hold":
        state, reason = "reconcile_hold", "冷启动待核对"
    elif any(card.get(k) for k in ("launch_claimed", "launch_retry", "launch_control_gen", "process_started")):
        state, reason = "launching", "冷启动中"
    else:
        state = "reserved"
        reason = "正在准备本次输入与断点" if card.get("drive_stage") == "preparing" else "已预约，即将上卡"
    return dict(reservation_state=state, reservation_reason=reason)


def _cancel_action(why, state, blocked):
    visible = not why
    code = "forbidden" if why else None
    if visible and state == "cancel_pending":
        why, code = "撤单核验中", "cancel_pending"
    elif visible and blocked:
        why, code = "请先处理依赖该任务的下游任务", "has_dependents"
    action = _action(why, confirm=True, visible=visible)
    if code:
        action["reason_code"] = code
    return action


def waiting_actions(denial, who, submitter, state, *, blocked=False):
    reserved = state != "queued"
    move = "已预约，暂不可移动或重排" if reserved else None
    remove = "已预约，请取消预约并移除" if reserved else None
    actions = dict(move=_action(denial or move, visible=not denial),
                   remove=_action(denial or remove, confirm=True, visible=not denial))
    if reserved:
        actions["cancel_reservation"] = _cancel_action(denial or _cancel_denial(who, submitter), state, blocked)
    for op in ("move", "remove"):
        if denial or reserved:
            actions[op]["reason_code"] = "forbidden" if denial else "reserved"
    return actions


def _review_reason(grab, jid):
    if grab.get("lease_frozen"):
        return "lease_frozen"
    card = DB.launching_jobs(grab).get(jid, {})
    for code in ("identity_conflict", "launch_unverified"):
        if card.get(code):
            return code
    return "result_protected" if card.get("result_state") != "unknown" else "review_required"


def _cancel_feedback(result, pid, grab, now, jid):
    from .. import agent
    code = result
    if result == "review_required":
        code = _review_reason(grab, jid)
    elif result == "cancel_pending" and not agent.provider_status(pid, t=now).get("online"):
        code = "provider_offline"
    msg = _CANCEL_MESSAGES[code]
    return dict(result=result, reason_code=code, reason=msg, out=f"[labmon] {msg}\n")


def _check_removed(conn, pid, project, jid, qid, name, who):
    prior = conn.execute("""SELECT holder FROM colab_leases WHERE pool_id=? AND project=? AND state='released'
                AND json_extract(meta_json,'$.reserved_job_id')=? AND json_extract(meta_json,'$.cancel_queue')=?
                AND json_extract(meta_json,'$.cancel_name')=?""", (pid, project, jid, qid, name)).fetchone()
    if not prior or _cancel_denial(who, prior[0]):
        raise ColabPoolError(409, _CHANGED)


def _cancel_one(conn, channels, pid, who, project, nj, name, jid, now):
    qid, root, _ = _get_queue_in_conn(conn, pid, project, nj)
    rows = _load_queue_rows_in_conn(conn, qid)
    target = next((r for r in rows if r["name"] == name), None)
    pool = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
    state, grab = _pool_grab(pool)
    remaining = len(rows)
    if not target:
        _check_removed(conn, pid, project, jid, qid, name, who)
        result = "removed"
    elif target["job_id"] != jid:
        raise ColabPoolError(409, _CHANGED)
    elif denial := _cancel_denial(who, target["submitted_by"]):
        raise ColabPoolError(403, denial)
    elif target["status"] == "running":
        result = "running_confirmed"
    else:
        card = DB.launching_jobs(grab).get(jid)
        if not card or not card.get("pending_job") or target["status"] != "queued":
            raise ColabPoolError(409, _CHANGED)
        if (card.get("launch_cancel") or {}).get("source", "queue") != "queue":
            raise ColabPoolError(409, "成员撤权已受理，等待核验原预约")
        if R.downstream(rows, project, [name]):
            raise ColabPoolError(409, "仍有未完成任务通过 after= 依赖该任务，请先处理下游任务")
        result = cancel_launch_in_tx(conn, pid, grab, card, now, channels, source="queue")
        _save_grab_in_tx(conn, pid, state, grab, now)
        remaining -= int(result == "removed")
    return dict(ok=True, host=pid, root=root, jobs=nj, project=project, job_id=jid, backend="colab_pool",
                removed=[name] if result == "removed" else [], cascaded=[], dry_run=False, remaining=remaining,
                **_cancel_feedback(result, pid, grab, now, jid))


def _cancel_reservation(pid, who, project, nj, names, job_id, now):
    from .. import users
    if type(job_id) is not int or job_id <= 0:
        raise ColabPoolError(400, "取消预约须提供原任务 job_id 正整数")
    if isinstance(who, users.Ident):
        if reason := _queue_denial(pid, who, project):
            raise ColabPoolError(403, reason)
    with launch_write_tx("取消 Colab 冷启动预约", now) as (conn, channels):
        _require_member_in_tx(conn, pid, who)
        res = _cancel_one(conn, channels, pid, who, project, nj, names[0], job_id, now)
    flush_pool_side_effects(pid, t=now)
    log_events([dict(kind="queue_edit", host=pid, project=project, action="rm", actor=_actor_name(who),
                     queue=f"{res['root']}/{nj}", jobs=names, msg=res["reason"])])
    FG.notify_grab_wake()
    return res


def queue_rm(
    who: Actor | None,
    project: str,
    pool_id: str,
    jobs: str,
    job_names: list[str],
    *,
    job_id: int | None = None,
    cancel_reservation: bool = False,
    cascade_after: bool = False,
    dry_run: bool = False,
    force: bool = False,
    t: float | None = None,
) -> dict[str, Any]:
    """从 Colab 池原生队列移除未运行任务：复用 worker.pure.after_closure 对齐强/软依赖语义，且保留 colab_attempts 历史（P1-14/P1-16）。"""
    from .. import queuectl as QCTL

    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    if not isinstance(job_names, list) or not job_names:
        raise ColabPoolError(400, "至少指定一个要移除的任务名")
    max_b = _max_batch_lines()
    if len(job_names) > max_b:
        raise ColabPoolError(400, f"单次最多移除 {max_b} 条任务")
    try:
        clean_names = list(dict.fromkeys(QCTL.validate_job_name(n) for n in job_names))
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e

    nj = WP.norm_path(jobs.strip())
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(colab_pool_owner(pid) or "")

    if cancel_reservation:
        if len(job_names) != 1 or cascade_after or dry_run or force:
            raise ColabPoolError(400, "取消预约仅支持单个任务，不能与 --cascade-after、--dry-run 或 --force 合用")
        return _cancel_reservation(pid, who, project, nj, clean_names, job_id, now)

    with DB.colab_write_tx("从 Colab 池队列移除任务") as conn:
        _require_member_in_tx(conn, pid, who)
        qid, qroot, _par = _get_queue_in_conn(conn, pid, project, nj)
        existing = _load_queue_rows_in_conn(conn, qid)
        by_name = {r["name"]: r for r in existing}
        missing = [n for n in clean_names if n not in by_name]
        if missing:
            raise ColabPoolError(404, f"队列 {nj} 中找不到任务：{'、'.join(missing[:5])}")

        if job_id is not None:
            target = by_name[clean_names[0]]
            if len(clean_names) != 1 or target["job_id"] != job_id or target["status"] != "queued":
                raise ColabPoolError(409, "排队任务已变化，请刷新后重新确认")

        downstream = R.downstream(existing, project, clean_names)
        prow = _provider_row(conn, pid)
        grab = _norm_colab_grab(_json_loads_dict(prow[0] if prow else "{}").get("grab"))
        reserved = _launching_job_ids(grab)
        if any(by_name[n]["job_id"] in reserved for n in clean_names + (list(downstream) if cascade_after else [])):
            raise ColabPoolError(409, _CANCEL_HINT)
        if downstream and not cascade_after:
            raise ColabPoolError(
                409,
                "清单内仍有未完成任务通过 after= 依赖待删任务，禁止漏删下游："
                + "、".join(downstream)
                + "（如需一并移除失败任务及全部 after= 下游，请加 --cascade-after）",
            )

        targets = set(clean_names) | (set(downstream) if cascade_after else set())
        ordered_targets = [r["name"] for r in existing if r["name"] in targets]

        busy_hit = [n for n in ordered_targets if by_name[n]["status"] in ("running", "stopping")]
        if busy_hit:
            raise ColabPoolError(409, f"任务正在运行或停止确认中，不能直接移除：{'、'.join(busy_hit)}（请先等待停止确认）")
        if not force:
            verify_hit = [n for n in ordered_targets if by_name[n]["status"] == "verify"]
            if verify_hit:
                raise ColabPoolError(409, f"任务处于待核验状态：{'、'.join(verify_hit)}（核对后可加 --force 移除）")
        if not dry_run:
            R.delete_rows(conn, qid, existing, {by_name[n]["job_id"] for n in ordered_targets}, now)
            DB.colab_bump_gen(conn, pool_id=pid)
        remaining = len(existing) - len(ordered_targets)

    cascaded = [n for n in ordered_targets if n not in clean_names]
    prefix = "[dry-run] 将" if dry_run else ""
    msg = f"{actor} {prefix}从 {pid} 的 {nj} 移除 {len(ordered_targets)} 条任务：{'、'.join(ordered_targets[:5])}"
    if not dry_run:
        log_events([{
            "kind": "queue_edit", "host": pid, "project": project,
            "action": "rm", "actor": actor, "queue": f"{qroot}/{nj}",
            "jobs": ordered_targets, "msg": msg,
        }])
    return {
        "ok": True, "host": pid, "root": qroot, "jobs": nj, "project": project,
        "removed": ordered_targets, "cascaded": cascaded, "dry_run": dry_run,
        "remaining": remaining, "backend": "colab_pool",
        "out": f"[labmon] {msg}\n",
    }


def _check_before_deps_guard(
    moving: list[dict[str, Any]],
    project: str,
    local_names: set[str],
    done_names: set[str],
    failed_names: set[str],
    before_name: str | None,
    *,
    snap: dict[str, Any] | None = None,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    t: float | None = None,
) -> None:
    """与文件队列同口径：带未满足 after=/afterany= 依赖的行禁止 --before 插队（由调用方在写事务前预取 board_jobs 防锁序反转，P1-R09/P2-4）。"""
    if not before_name:
        return
    term_names = done_names | failed_names
    eff_board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = board_jobs
    needed_projs: set[str] = set()
    for r in moving:
        for dp, dn, any_ok in WP.dep_keys(r.get("hints") or {}, project):
            if dp == project and dn in local_names:
                continue
            needed_projs.add(dp)
    if needed_projs and eff_board_jobs is None:
        from .. import waits as W
        from ..state import snapshot as _board_snapshot
        eff_snap = snap if snap is not None else _board_snapshot()
        eff_board_jobs = W.board_deps_snapshot(eff_snap, projects=needed_projs, t=t).get("jobs") or {}

    for r in moving:
        unmet = []
        for dp, dn, any_ok in WP.dep_keys(r.get("hints") or {}, project):
            if dp == project and dn in local_names:
                if (any_ok and dn in term_names) or (not any_ok and dn in done_names):
                    continue
                unmet.append(str(dn))
                continue
            entry = (eff_board_jobs or {}).get((dp, dn))
            st = str(entry.get("st") or "") if isinstance(entry, Mapping) else ""
            if (any_ok and st in ("done", "failed")) or (not any_ok and st == "done"):
                continue
            unmet.append(str(dn) if dp == project else f"{dp}/{dn}")
        if unmet:
            raise ColabPoolError(400, f"任务 {r['name']} 仍有未完成依赖（{'、'.join(unmet)}），禁止 --before {before_name} 插队")


def _prefetch_move_deps(
    now: float,
    before_name: str | None,
    project: str,
    src_pid: str,
    src_nj: str,
    clean_names: list[str],
    snap: dict[str, Any] | None,
) -> dict[tuple[str, str], Mapping[str, Any]]:
    # 写事务开启前预取跨清单/跨机依赖快照，彻底消除 _MIGRATE_LOCK 与 SQLite 写锁的锁序反转
    pre_board_jobs: dict[tuple[str, str], Mapping[str, Any]] = {}
    if before_name:
        pre_needed: set[str] = set()
        with DB.colab_read_conn() as rconn:
            if rconn is not None:
                qrow_r = rconn.execute(
                    "SELECT queue_id FROM colab_queues WHERE pool_id = ? AND project = ? AND jobs_name = ?",
                    (src_pid, project, src_nj),
                ).fetchone()
                if qrow_r is not None:
                    rrows = _load_queue_rows_in_conn(rconn, int(qrow_r[0]))
                    r_local = {r["name"] for r in rrows}
                    r_by = {r["name"]: r for r in rrows}
                    for n in clean_names:
                        rr = r_by.get(n)
                        if rr is None:
                            continue
                        for dp, dn, _any_ok in WP.dep_keys(rr.get("hints") or {}, project):
                            if dp == project and dn in r_local:
                                continue
                            pre_needed.add(dp)
        if pre_needed:
            from .. import waits as W
            from ..state import snapshot as _board_snapshot
            eff_snap = snap if snap is not None else _board_snapshot()
            pre_board_jobs = dict(W.board_deps_snapshot(eff_snap, projects=pre_needed, t=now).get("jobs") or {})
    return pre_board_jobs


def _refresh_moved_intents(conn, pid, moving, grab, now):
    if not grab.get("tasks"):
        return
    ids = {r["job_id"] for r in moving}
    if not any(t.get("job_id") in ids for t in grab["tasks"]):
        return
    row = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
    ps, current = _pool_grab(row)
    if _refresh_unsubmitted_task_targets(conn, pid, current, _pool_effective_targets(row, current), round(now)):
        _save_grab_in_tx(conn, pid, ps, current, now)


def queue_move(
    who: Actor | None,
    project: str,
    from_pool: str,
    from_jobs: str,
    to_pool: str,
    to_jobs: str,
    job_names: list[str],
    *,
    before: str | None = None,
    snap: dict[str, Any] | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """Colab 池内原子重排或同 SQLite 后端跨队列挪行（跨池只允许本人移动，保留原提交者）。"""
    from .. import queuectl as QCTL

    ensure_migrated()
    src_pid = need_pool_member(from_pool, who)
    dst_pid = need_pool_member(to_pool, who)
    if not isinstance(job_names, list) or not job_names:
        raise ColabPoolError(400, "至少指定一个要挪动的任务名")
    max_b = _max_batch_lines()
    if len(job_names) > max_b:
        raise ColabPoolError(400, f"单次最多挪动 {max_b} 条任务")
    try:
        clean_names = list(dict.fromkeys(QCTL.validate_job_name(n) for n in job_names))
        before_name = QCTL.validate_job_name(before) if before else None
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e

    src_nj = WP.norm_path(from_jobs.strip())
    dst_nj = WP.norm_path(to_jobs.strip())
    same_q = (src_pid == dst_pid and src_nj == dst_nj)
    if same_q and before_name and before_name in clean_names:
        raise ColabPoolError(400, f"插前目标 {before_name} 不能在被挪动任务列表里")

    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(colab_pool_owner(src_pid) or "")

    pre_board_jobs = _prefetch_move_deps(now, before_name, project, src_pid, src_nj, clean_names, snap)

    with PJ._reg_locked():
        _require_project_active(project)
        with DB.colab_write_tx("移动 Colab 池队列任务") as conn:
            _require_member_in_tx(conn, src_pid, who)
            _require_member_in_tx(conn, dst_pid, who)
            sqid, sqroot, spar = _get_queue_in_conn(conn, src_pid, project, src_nj)
            srows = _load_queue_rows_in_conn(conn, sqid)
            s_by = {r["name"]: r for r in srows}
            missing = [n for n in clean_names if n not in s_by]
            if missing:
                raise ColabPoolError(404, f"源队列 {src_nj} 找不到任务：{'、'.join(missing[:5])}")
            moving = [s_by[n] for n in clean_names]
            if src_pid != dst_pid and (not _actor_name(who) or any(r["submitted_by"].lower() != actor.lower() for r in moving)):
                raise ColabPoolError(403, "跨池只能移动本人提交的任务，请由原提交者操作")
            bad_st = [r["name"] for r in moving if r["status"] != "queued"]
            if bad_st:
                raise ColabPoolError(409, f"仅待跑（queued）任务可移动/重排，以下任务状态不符：{'、'.join(bad_st)}")
            # 严禁移动/重排正在 launching 启动预留中的任务，杜绝突破目标队列 par 或清单/跨池错绑
            prow_src = _provider_row(conn, src_pid)
            src_grab = _norm_colab_grab(_json_loads_dict(prow_src[0]).get("grab")) if prow_src else _blank_colab_grab()
            launching_jids = _launching_job_ids(src_grab)
            in_launch = [r["name"] for r in moving if int(r["job_id"]) in launching_jids]
            if in_launch:
                raise ColabPoolError(409, f"任务正在启动预留中，暂不可移动/重排：{'、'.join(in_launch)}")
            done_src = {r["name"] for r in srows if r["status"] == "done"}
            failed_src = {r["name"] for r in srows if r["status"] in ("failed", "killed")}
            _check_before_deps_guard(
                moving, project, set(s_by.keys()), done_src, failed_src, before_name,
                snap=snap, board_jobs=pre_board_jobs, t=now,
            )

            blocked = {}
            if same_q:
                mv_set = set(clean_names)
                kept = [r for r in srows if r["name"] not in mv_set]
                ins = len(kept)
                if before_name is not None:
                    kpos = {r["name"]: i for i, r in enumerate(kept)}
                    if before_name not in kpos:
                        raise ColabPoolError(404, f"找不到插前目标任务：{before_name}")
                    ins = kpos[before_name]
                reordered = kept[:ins] + moving + kept[ins:]
                cyc = _check_queue_cycle(project, spar, [(r["name"], r["line"], r["status"]) for r in reordered])
                if cyc:
                    raise ColabPoolError(400, f"重排后将导致依赖成环或并行死锁：{cyc}")
                _reindex_positions(conn, sqid, [r["job_id"] for r in reordered])
                conn.execute("UPDATE colab_queues SET updated_at = ? WHERE queue_id = ?", (now, sqid))
                DB.colab_bump_gen(conn, pool_id=src_pid)
                dqroot = sqroot
            else:
                dqid, dqroot, dpar = _get_queue_in_conn(conn, dst_pid, project, dst_nj)
                drows = _load_queue_rows_in_conn(conn, dqid)
                d_names = {r["name"] for r in drows}
                dup = [n for n in clean_names if n in d_names]
                if dup:
                    raise ColabPoolError(409, f"目标队列 {dst_nj} 已存在同名任务：{'、'.join(dup[:5])}")
                ins = len(drows)
                if before_name is not None:
                    dpos = {r["name"]: i for i, r in enumerate(drows)}
                    if before_name not in dpos:
                        raise ColabPoolError(404, f"目标队列 {dst_nj} 找不到插前目标任务：{before_name}")
                    ins = dpos[before_name]
                combined = drows[:ins] + moving + drows[ins:]
                cyc = _check_queue_cycle(project, dpar, [(r["name"], r["line"], r["status"]) for r in combined])
                if cyc:
                    raise ColabPoolError(400, f"移入目标队列后将导致依赖成环或并行死锁：{cyc}")
                _queue_hints(conn, dqid, moving, reparse=True)
                blocked = _target_blocks(conn, dst_pid, moving)
                for r in moving:
                    # 跨池只清空旧池展示缓存，历史 colab_attempts 留原池
                    if src_pid != dst_pid:
                        conn.execute(
                            "UPDATE colab_jobs SET queue_id = ?, pool_id = ?, "
                            "current_attempt_id = NULL, last_host = NULL, rc = NULL, start_ts = NULL, end_ts = NULL, "
                            "log_tail = NULL, last_line = NULL, log_mtime = NULL, artifact_dir = NULL, updated_at = ? "
                            "WHERE job_id = ?",
                            (dqid, dst_pid, now, r["job_id"]),
                        )
                    else:
                        conn.execute(
                            "UPDATE colab_jobs SET queue_id = ?, pool_id = ?, updated_at = ? WHERE job_id = ?",
                            (dqid, dst_pid, now, r["job_id"]),
                        )
                _refresh_moved_intents(conn, src_pid, moving, src_grab, now)
                _reindex_positions(conn, dqid, [r["job_id"] for r in combined])
                _reindex_positions(conn, sqid, [r["job_id"] for r in srows if r["name"] not in set(clean_names)])
                conn.execute("UPDATE colab_queues SET updated_at = ? WHERE queue_id IN (?, ?)", (now, sqid, dqid))
                if dst_pid != src_pid:
                    DB.colab_bump_gen(conn, pool_id=dst_pid)
                DB.colab_bump_gen(conn, pool_id=src_pid)

    msg = f"{actor} 将 {len(clean_names)} 条任务从 {src_pid}:{src_nj} 移至 {dst_pid}:{dst_nj}"
    if src_pid != dst_pid:
        msg += "。请在目标池单独准备源码和输入，历史断点不跨池迁移"
    log_events([{
        "kind": "queue_edit", "host": dst_pid, "project": project,
        "action": "move", "actor": actor, "queue": f"{dqroot}/{dst_nj}",
        "jobs": clean_names, "msg": msg,
    }])
    FG.notify_grab_wake()
    return {
        "ok": True, "project": project,
        "from": {"host": src_pid, "root": sqroot, "jobs": src_nj},
        "to": {"host": dst_pid, "root": dqroot, "jobs": dst_nj},
        "moved": clean_names, "before": before_name, "backend": "colab_pool",
        **_queue_feedback(msg, blocked),
    }


def queue_par(
    who: Actor | None,
    project: str,
    pool_id: str,
    jobs: str,
    par: int | float | str,
    *,
    t: float | None = None,
) -> dict[str, Any]:
    """调整 Colab 池原生队列并行度 par（复用 worker.ops.check_cycle 校验依赖环和串行顺序）。"""
    from .. import queuectl as QCTL

    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    try:
        par_val = QCTL.validate_par(par)
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e
    nj = WP.norm_path(jobs.strip())
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(colab_pool_owner(pid) or "")

    with PJ._reg_locked():
        _require_project_active(project)
        with DB.colab_write_tx("调整 Colab 池队列并行数") as conn:
            _require_member_in_tx(conn, pid, who)
            qid, qroot, old_par = _get_queue_in_conn(conn, pid, project, nj)
            rows = _load_queue_rows_in_conn(conn, qid)
            cyc = _check_queue_cycle(project, par_val, [(r["name"], r["line"], r["status"]) for r in rows])
            if cyc:
                raise ColabPoolError(400, f"调整 par={par_val} 后将触发依赖死锁：{cyc}")
            conn.execute("UPDATE colab_queues SET par = ?, updated_at = ? WHERE queue_id = ?", (par_val, now, qid))
            DB.colab_bump_gen(conn, pool_id=pid)

    msg = f"{actor} 将 {pid} 的 {nj} 并行数调整为 par={par_val}（原 par={old_par}）"
    log_events([{
        "kind": "queue_edit", "host": pid, "project": project,
        "action": "par", "actor": actor, "queue": f"{qroot}/{nj}",
        "old_par": old_par, "par": par_val, "msg": msg,
    }])
    return {
        "ok": True, "host": pid, "root": qroot, "jobs": nj, "project": project,
        "old_par": old_par, "par": par_val, "backend": "colab_pool",
        "out": f"[labmon] {msg}\n",
    }


@dataclass(frozen=True)
class _StopTarget:
    """一次停止请求命中的执行身份，贯穿登记、派发和确认。"""

    pid: str
    job_id: int
    aid: str | None
    host: str | None
    instance: str | None
    actor: str
    job_name: str


def _find_kill_target_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    project: str,
    jname: str,
    jobs: str | None,
    attempt_id: str | None,
    norm_r: str | None,
    actor: str,
) -> tuple[_StopTarget, str, str, str]:
    """按项目、清单与执行身份唯一定位运行中或停止中的任务。"""
    clauses = ["j.pool_id = ?", "j.project = ?", "j.name = ?"]
    params: list[Any] = [pid, project, jname]
    if jobs:
        clauses.append("q.jobs_name = ?")
        params.append(WP.norm_path(jobs.strip()))
    rows = conn.execute(
        "SELECT j.job_id, j.status, j.current_attempt_id, j.last_host, q.jobs_name, q.root, a.instance_id "
        "FROM colab_jobs j JOIN colab_queues q ON j.queue_id = q.queue_id "
        "LEFT JOIN colab_attempts a ON j.current_attempt_id = a.attempt_id "
        f"WHERE {' AND '.join(clauses)}",
        params,
    ).fetchall()
    if norm_r is not None:
        rows = [r for r in rows if WP.path_key(str(r[5])) == norm_r]
    if not rows:
        raise ColabPoolError(404, f"Colab 池 {pid} 中找不到任务 {jname}")
    killable = [r for r in rows if r[1] in ("running", "stopping")]
    if not killable:
        st = rows[0][1]
        if st == "queued":
            prow = _provider_row(conn, pid)
            if prow and rows[0][0] in _launching_job_ids(_norm_colab_grab(_json_loads_dict(prow[0]).get("grab"))):
                raise ColabPoolError(409, _CANCEL_HINT)
            raise ColabPoolError(409, f"任务 {jname} 尚未开跑（queued），请改用 labmon queue rm 移除")
        raise ColabPoolError(409, f"任务 {jname} 当前状态为 {st}，无需终止")
    if len(killable) > 1:
        qnames = "、".join(str(r[4]) for r in killable)
        raise ColabPoolError(409, f"多条队列同时在跑同名任务 {jname}（{qnames}），请通过 {pid}:<清单名> 指定清单")
    job_id = int(killable[0][0])
    prev_job_st = str(killable[0][1])
    aid = str(killable[0][2]) if killable[0][2] else None
    if attempt_id and aid != attempt_id:
        raise ColabPoolError(409, "任务已重新执行，请刷新后重新确认")
    stop_host = str(killable[0][3]) if killable[0][3] else None
    qjobs = str(killable[0][4])
    qroot = str(killable[0][5])
    stop_inst = str(killable[0][6]) if killable[0][6] else None
    target = _StopTarget(pid, job_id, aid, stop_host, stop_inst, actor, jname)
    return target, prev_job_st, qjobs, qroot


def checked_kill_target(conn, pid, who, project, jname, jobs, attempt_id, norm_r, actor, release):
    """视图与停止事务共同校验成员身份、当前执行尝试和提交者。"""
    _require_member_in_tx(conn, pid, who)
    out = _find_kill_target_in_tx(
        conn, pid, project, jname, jobs, attempt_id, norm_r, actor,
    )
    if not release and not is_owner(pid, who) and getattr(who, "role", None) != "admin":
        submitter = conn.execute("SELECT submitted_by FROM colab_jobs WHERE job_id=?", (out[0].job_id,)).fetchone()
        if not submitter or str(submitter[0]).lower() != actor.lower():
            raise ColabPoolError(403, "普通成员只能停止自己提交的任务")
    return out


def _mark_stopping_in_tx(
    conn: sqlite3.Connection,
    target: _StopTarget,
    now: float,
    requeue: bool,
    release: bool,
    prev_job_st: str,
) -> tuple[bool, bool, str | None, str | None]:
    """仅沿用重复请求的回排意图，释卡以本次授权为准。"""
    lease_id = None
    prev_rq_row = conn.execute("SELECT requeue_on_stop FROM colab_jobs WHERE job_id = ?", (target.job_id,)).fetchone()
    prev_requeue = bool(prev_rq_row and int(prev_rq_row[0] or 0) == 1)
    stop_op_id: str | None = None
    if target.aid:
        am_pre_row = conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (target.aid,)).fetchone()
        am_pre = _json_loads_dict(am_pre_row[0]) if am_pre_row else {}
        stop_op_id = str(am_pre.get("stop_op_id") or "").strip() or None
    # kill_release 只记录历史。重复停单不重新授予整机权限。
    eff_release = bool(release)
    eff_requeue = bool(requeue or (prev_job_st == "stopping" and prev_requeue))
    conn.execute(
        "UPDATE colab_jobs SET status = 'stopping', requeue_on_stop = ?, updated_at = ? "
        "WHERE job_id = ? AND status IN ('running', 'stopping')",
        (1 if eff_requeue else 0, now, target.job_id),
    )
    if target.aid:
        lease_id = stopping_lease(conn, target.aid, now)
        conn.execute(
            "UPDATE colab_attempts SET status = 'stopping' WHERE attempt_id = ? AND status = 'running'",
            (target.aid,),
        )
        stop_op_id = _set_attempt_kill_stage_in_tx(conn, target.aid, "accepted", release=eff_release, stop_op_id=stop_op_id, now=now)
    return eff_release, eff_requeue, lease_id, stop_op_id


def matches_stop_target(target, card):
    if not isinstance(card, dict) or str(card.get("host_id") or "") != target.host:
        return False
    if target.instance and card.get("instance_id") and str(card["instance_id"]) != target.instance:
        return False
    c_aid = str(card.get("attempt_id") or card.get("reset_attempt_id") or "").strip()
    if target.aid and c_aid and c_aid != target.aid:
        return False
    return True


def need_slot_stop(vm, card, release):
    if not release and card.get("release_kind") == "manual":
        raise ColabPoolError(409, "该任务已申请整机释卡，正在排空")
    from .card_lifecycle import recovery_protected
    if vm.get("recovery") or vm.get("cancel_release") or (release and recovery_protected(vm)):
        raise ColabPoolError(409, "保卡重接中，暂不能释卡")
    if release and vm.get("rescue_owner"):
        raise ColabPoolError(409, "本机保留未交付结果，请仅停止本任务")
    if release and card.get("shared_slot"):
        raise ColabPoolError(409, "还有其他槽位，请仅停止本任务")


def _prepare_card_stop_in_tx(
    conn: sqlite3.Connection,
    target: _StopTarget,
    now: float,
    release: bool,
    lease_id: str | None,
    has_live_agent: bool,
    rel_events: list[dict[str, Any]],
) -> tuple[str | None, int, bool]:
    """相同停止意图沿用重置代次，显式释卡先排空，离线时登记异常释卡。"""
    reset_gen = 1
    need_flush_release = False
    prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (target.pid,)).fetchone()
    if prow is not None:
        p_owner = str(prow[1])
        pstate, grab = _pool_grab(prow)
        for sname, card in slot_items(grab):
            if not matches_stop_target(target, card):
                continue
            need_slot_stop(grab["warm_cards"][sname], card, release)
            if release:
                card["release_kind"] = "manual"
            if settle_start_stop(conn, target.pid, grab, sname, card, now, rel_events, release=release):
                _save_grab_in_tx(conn, target.pid, pstate, grab, now)
                return lease_id, 0, card.get("state") == "releasing"
            if card.get("drive_stage") == "preparing" and card.get("state") == "start_pending":
                from .sync import cancel_preparation
                cancel_preparation(conn, target.pid, card, now, stopped=True, vm=grab["warm_cards"][sname])
                if release:
                    card.update(release_after_cancel=True, release_reason="准备期间取消并释卡")
                _save_grab_in_tx(conn, target.pid, pstate, grab, now)
                return lease_id, 0, False
            already_stopping_same = (
                card.get("state") in ("resetting", "draining_release", "releasing")
                and (not target.aid or str(card.get("reset_attempt_id") or "") == target.aid)
            )
            prev_card_rel = bool(card.get("reset_release")) or card.get("state") in ("draining_release", "releasing")
            if already_stopping_same and (bool(release) == prev_card_rel):
                # 相同停止意图幂等复用既有 reset_gen 与 stop_op_id，绝不重增代次导致先发 reset 被作废
                reset_gen = int(card.get("reset_gen") or card.get("lease_gen") or 1)
            else:
                reset = _mark_card_resetting_in_tx(conn, card, hid=target.host, now=now, release=release,
                                                    aid=target.aid, lid=lease_id)
                reset_gen = reset["gen"]
            lease_id = card.get("reset_lease_id") or lease_id
            if release:
                reason_rel = f"{target.actor} 停止任务 {target.job_name} 并释放热卡（--release）"
                if has_live_agent and card.get("state") != "releasing":
                    # 两阶段显式释卡先置 draining_release 等 Agent 排空与同步完成，绝不先发 Provider stop
                    card["state"] = "draining_release"
                    card["release_reason"] = reason_rel
                    card["release_deadline"] = card.get("rescue_hard_until", round(now + 60.0, 3))
                    card["agent_drained"] = False
                    card["abnormal_release"] = False
                elif card.get("state") != "releasing":
                    card["abnormal_release"] = True
                    card["agent_drained"] = False
                    _enter_releasing_in_tx(
                        target.pid, p_owner, sname, card, grab, now,
                        reason=f"{reason_rel}（Agent 当前离线，异常强制释卡并记录证据）",
                        events=rel_events,
                    )
                    need_flush_release = True
            _save_grab_in_tx(conn, target.pid, pstate, grab, now)
            break
    return lease_id, reset_gen, need_flush_release


def _dispatch_kill(
    target: _StopTarget,
    now: float,
    release: bool,
    lease_id: str | None,
    reset_gen: int,
    dispatch_fn: Callable[..., dict[str, Any]] | None,
    stop_fn: Callable[..., dict[str, Any]] | None,
    ep_host_pre: dict[str, Any] | None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """事务外派发重置或停止请求，区分清理确认与排空确认。"""
    confirmed = False
    stage = "accepted"
    if target.host:
        reset_payload = {
            **current_idle_policy(target.pid),
            "pool_id": target.pid,
            "instance_id": target.instance,
            "lease_id": lease_id or f"lease-{target.aid or target.host}",
            "attempt_id": target.aid or f"att-{target.job_id}",
            "gen": reset_gen,
            "release": bool(release),
            "reason": f"{target.actor} {'停止并释卡' if release else '保卡停单'} {target.job_name}",
            "who": target.actor,
        }
        use_reset = dispatch_fn is not None or (stop_fn is None and ep_host_pre is not None)
        if use_reset:
            if dispatch_fn is not None:
                r_res = dispatch_fn(target.host, "pool_lease_reset", reset_payload)
            else:
                from .. import link as LK
                assert ep_host_pre is not None
                r_res = LK.link_for(ep_host_pre).op("pool_lease_reset", reset_payload)
            if not isinstance(r_res, Mapping) or not r_res.get("ok"):
                err_msg = str((r_res.get("error") if isinstance(r_res, Mapping) else None) or "热卡重置指令失败")
                raise ColabPoolError(
                    409,
                    f"任务 {target.job_name} 停止未确认（实例 {target.host}：{err_msg}）；已保持 stopping 与 releasing 租约，请稍后重试",
                )
            rdata = _mapping_or_empty(r_res.get("data"))
            result = reconcile_reset_ack(target.host, reset_payload, rdata, util.now())
            if result.get("accepted"):
                if "settled_stopping" in result:
                    confirmed, stage = True, "cleaned"
                elif result.get("drained_releasing"):
                    confirmed = result["stage"] == "released"
                    stage = "released" if confirmed else "cleaned"
                elif result.get("stage") in ("exited", "cleaned", "sync_failed"):
                    stage = "exited"
            return confirmed, stage, result
        else:
            if not release and stop_fn is None:
                # 对托管热卡/Agent 实例，默认保卡模式通道不可用严禁回落整机 want_stop 杀卡；仅非 Agent 的旧 push/attach 单进程回落 request_stop_for_attempt
                from .. import ephemeral as EP
                ep_rec_k = load_json(EP._file(target.host), None)
                is_agent_or_warm = isinstance(ep_rec_k, Mapping) and bool(
                    ep_rec_k.get("mode") == "agent"
                    or ep_rec_k.get("colab_pool")
                )
                if is_agent_or_warm:
                    raise ColabPoolError(
                        409,
                        f"任务 {target.job_name} 保卡停单未送达：实例 {target.host} 的 Agent 通道当前不可用；已保持 stopping 待重试，如需释卡请由池主或池内管理员使用 --release",
                    )
            if stop_fn is not None:
                res_stop = stop_fn(target.host, instance_id=target.instance, attempt_id=target.aid, who=target.actor, t=now)
            else:
                from .. import ephemeral as EP
                res_stop = EP.request_stop_for_attempt(target.host, instance_id=target.instance, attempt_id=target.aid, who=target.actor, t=now)
            if not isinstance(res_stop, Mapping) or res_stop.get("error"):
                err_msg = str(res_stop.get("error") if isinstance(res_stop, Mapping) else "停止请求失败")
                raise ColabPoolError(
                    409,
                    f"任务 {target.job_name} 停止未确认（实例 {target.host}：{err_msg}）；已保持 stopping 与 releasing 租约，请稍后重试 kill 或等待实例退出确认",
                )
            confirmed = bool(res_stop.get("confirmed"))
            if confirmed:
                stage = "released" if release else "cleaned"
    else:
        confirmed = True
        stage = "released" if release else "cleaned"
    return confirmed, stage, None


def _finish_unbound_kill(target: _StopTarget, now: float, requeue: bool) -> str:
    """没有执行尝试时复核回排授权。"""
    with DB.colab_write_tx("确认 Colab 池任务终止") as conn:
        j_chk = conn.execute(
            "SELECT requeue_on_stop, submitted_by FROM colab_jobs WHERE job_id = ? AND status = 'stopping'",
            (target.job_id,),
        ).fetchone()
        can_req = bool(
            j_chk is not None
            and int(j_chk[0] or 0) == 1
            and (not j_chk[1] or _is_member_in_conn(conn, target.pid, str(j_chk[1])))
        )
        if requeue and can_req:
            actual_status = "queued"
            conn.execute(
                "UPDATE colab_jobs SET status = 'queued', requeue_on_stop = 0, current_attempt_id = NULL, "
                "last_host = NULL, rc = NULL, start_ts = NULL, end_ts = NULL, updated_at = ? "
                "WHERE job_id = ? AND status = 'stopping'",
                (now, target.job_id),
            )
            _reparse_queued_job(conn, target.pid, target.job_id)
        else:
            actual_status = "killed"
            conn.execute(
                "UPDATE colab_jobs SET status = 'killed', requeue_on_stop = 0, rc = 143, end_ts = ?, updated_at = ? "
                "WHERE job_id = ? AND status = 'stopping'",
                (now, now, target.job_id),
            )
        DB.colab_bump_gen(conn, pool_id=target.pid)
    return actual_status


def queue_kill(
    who: Actor | None,
    project: str,
    pool_id: str,
    job: str,
    *,
    jobs: str | None = None,
    root: str | None = None,
    requeue: bool = False,
    release: bool = False,
    attempt_id: str | None = None,
    stop_fn: Callable[..., dict[str, Any]] | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """受控终止 Colab 池中的运行中任务（P1-06 / #1171 / P0-03 / P1-11 / P2-03）：
    - 默认 release=False「仅停此单（保卡续跑）」：在线热卡经 pool_lease_reset 重置回 warm_idle 秒接下一兼容单；
      通道不可用时保持 stopping/resetting 待重试，绝不静默升级为整机 want_stop；
    - 池主或池内管理员显式 release=True 时先排空并同步。离线或超时仍需核验身份和交付状态。
    - 持久化并清晰返回 4 态反馈：accepted（停止已受理）/ exited（进程已退）/ cleaned（收尾完成）/ released（释卡已确认）。"""
    from .. import queuectl as QCTL

    ensure_migrated()
    pid = need_card_release(pool_id, who) if release else need_pool_member(pool_id, who)
    try:
        jname = QCTL.validate_job_name(job)
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(colab_pool_owner(pid) or "")
    norm_r = WP.path_key(WP.norm_path(root.strip())) if root else None

    rel_events: list[dict[str, Any]] = []
    reset_gen = 1
    need_flush_release = False
    local_status = None
    ep_host_pre: dict[str, Any] | None = None

    with DB.colab_write_tx("标记 Colab 池任务停止中") as conn:
        target, prev_job_st, qjobs, qroot = checked_kill_target(
            conn, pid, who, project, jname, jobs, attempt_id, norm_r, actor, release,
        )
        aid, stop_host, stop_inst = target.aid, target.host, target.instance
        # 读取已有停止意图与独立 stop_op_id，重复停单保留回排意图，释卡须本次明确授权
        release, requeue, lease_id, stop_op_id = _mark_stopping_in_tx(conn, target, now, requeue, release, prev_job_st)
        if stop_host:
            ep_host_pre = _online_pool_agent_host(stop_host, stop_inst, t=now) if (dispatch_fn is None and stop_fn is None) else None
            has_live_agent = (dispatch_fn is not None) or (ep_host_pre is not None)
            lease_id, reset_gen, need_flush_release = _prepare_card_stop_in_tx(
                conn, target, now, release, lease_id, has_live_agent, rel_events)
            if not reset_gen:
                local_status = conn.execute("SELECT status FROM colab_jobs WHERE job_id=?", (target.job_id,)).fetchone()[0]
        DB.colab_bump_gen(conn, pool_id=pid)

    if rel_events:
        log_events(rel_events, now)
    if need_flush_release:
        flush_pool_side_effects(pid, t=now)

    # 阶段 2：优先派发 pool_lease_reset；保卡模式通道不可用严禁静默升级为整机 want_stop
    if reset_gen and ep_host_pre and aid and stop_host:
        save_before_stop(pid, stop_host, stop_inst, aid, now)
    if reset_gen:
        confirmed, stage, receipt = _dispatch_kill(
            target, now, release, lease_id, reset_gen, dispatch_fn, stop_fn, ep_host_pre)
    else:
        confirmed, stage, receipt = True, "cleaned", {"job_status": local_status}

    # 租约回执已在核验代次的事务内结转。仅非租约停止保留原结转入口。
    actual_status = "stopping"
    if receipt is None and aid and stage in KILL_STAGE_LABELS:
        with DB.colab_write_tx("持久化 Colab 任务停止阶段") as conn:
            _set_attempt_kill_stage_in_tx(conn, aid, stage, release=release, now=now)
    if confirmed:
        if receipt is not None:
            actual_status = str(receipt.get("job_status") or "killed")
        elif aid:
            fin_res = record_attempt_finish(aid, status="killed", rc=143, t=now)
            actual_status = str(fin_res.get("job_status") or "killed")
        else:
            actual_status = _finish_unbound_kill(target, now, requeue)

    actual_requeued = bool(confirmed and actual_status == "queued")
    mode = "release" if release else "keep_card"
    stages = _build_kill_stages(stage, release=release)
    mode_txt = "停止并释卡" if release else "仅停此单（保卡续跑）"
    state_txt = (
        f"{stages['label']}（{'已重新排队' if actual_requeued else '已终止'}）"
        if confirmed else f"{stages['label']}，等待实例{'释放确认' if release else '退出并回 warm_idle'}（stopping）"
    )
    msg = f"{actor} 终止 Colab 池 {pid} 任务 {jname}（{mode_txt}）：{state_txt}"
    log_events([{
        "kind": "kill", "host": pid, "project": project,
        "job": jname, "actor": actor, "queue": f"{qroot}/{qjobs}", "msg": msg,
    }])
    return {
        "ok": True, "host": pid, "project": project, "jobs": qjobs,
        "job": jname, "requeue": actual_requeued, "release": bool(release),
        "mode": mode, "stage": stages["current"], "stages": stages,
        **({"stop_op_id": stop_op_id} if stop_op_id else {}),
        "confirmed": confirmed, "status": actual_status,
        "backend": "colab_pool",
        "out": f"[labmon] {msg}\n",
    }


def queue_retry(
    who: Actor | None,
    project: str,
    pool_id: str,
    jobs: str,
    *,
    job_names: list[str] | None = None,
    all_failed: bool = False,
    force: bool = False,
    t: float | None = None,
) -> dict[str, Any]:
    """将 Colab 池中失败/被杀/待核验任务重置回 queued（P1-06/P1-15/P1-16）：
    - 旧执行仍有未释放租约或 stopping 状态时禁止重跑；
    - 事务内按真实 par 跑完整防环校验，拒绝制造依赖环；
    - 清空当前行日志展示缓存但保留 colab_attempts 历史。"""
    from .. import queuectl as QCTL

    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    if bool(job_names) == bool(all_failed):
        raise ColabPoolError(400, "queue retry 必须二选一指定 --job <任务名> 或 --all-failed")
    if force and all_failed:
        raise ColabPoolError(400, "--force 仅允许配合显式 --job 使用，不能与 --all-failed 同用")
    clean_names: list[str] = []
    if job_names:
        try:
            clean_names = list(dict.fromkeys(QCTL.validate_job_name(n) for n in job_names))
        except QCTL.QueueError as e:
            raise ColabPoolError(e.code, e.msg) from e

    nj = WP.norm_path(jobs.strip())
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(colab_pool_owner(pid) or "")

    with PJ._reg_locked():
        _require_project_active(project)
        with DB.colab_write_tx("重跑 Colab 池队列任务") as conn:
            _require_member_in_tx(conn, pid, who)
            qid, qroot, par = _get_queue_in_conn(conn, pid, project, nj)
            existing = _load_queue_rows_in_conn(conn, qid)
            by_name = {r["name"]: r for r in existing}
            if all_failed:
                # 仅重跑原提交者仍是当前池成员的失败/终止任务，避免撤权取消的任务被批量重新排队
                target_rows = [
                    r for r in existing
                    if r["status"] in ("failed", "killed")
                    and (not r["submitted_by"] or _is_member_in_conn(conn, pid, r["submitted_by"]))
                ]
            else:
                missing = [n for n in clean_names if n not in by_name]
                if missing:
                    raise ColabPoolError(404, f"队列 {nj} 找不到任务：{'、'.join(missing[:5])}")
                target_rows = [by_name[n] for n in clean_names]
                for r in target_rows:
                    if r["status"] in ("running", "stopping"):
                        raise ColabPoolError(409, f"任务 {r['name']} 正在运行或停止确认中，不能重跑")
                    if r["status"] == "queued":
                        raise ColabPoolError(409, f"任务 {r['name']} 已经在排队中，无需重跑")
                    if r["status"] == "done":
                        raise ColabPoolError(409, f"任务 {r['name']} 已成功完成，不能重跑")
                    if r["status"] == "verify" and not force:
                        raise ColabPoolError(409, f"任务 {r['name']} 处于待核验状态，确认未重复后请加 --force 重跑")
                    if r["submitted_by"] and not _is_member_in_conn(conn, pid, r["submitted_by"]):
                        raise ColabPoolError(
                            409,
                            f"任务 {r['name']} 的原提交者 {r['submitted_by']} 已不在 Colab 池 {pid} 中，不能重跑；请由当前成员重新添加",
                        )

            # 校验目标任务无未释放租约与未终态尝试
            for r in target_rows:
                open_l = conn.execute(
                    "SELECT lease_id, state FROM colab_leases WHERE job_id = ? AND state IN ('active', 'releasing')",
                    (r["job_id"],),
                ).fetchone()
                if open_l is not None:
                    raise ColabPoolError(409, f"任务 {r['name']} 的旧租约 {open_l[0]} 仍为 {open_l[1]}，旧执行未确认结束前禁止重跑")
                open_a = conn.execute(
                    "SELECT attempt_id, status FROM colab_attempts WHERE job_id = ? AND status IN ('running', 'stopping')",
                    (r["job_id"],),
                ).fetchone()
                if open_a is not None:
                    raise ColabPoolError(409, f"任务 {r['name']} 的旧尝试 {open_a[0]} 仍为 {open_a[1]}，禁止重跑")

            # 在清空旧尝试的同一事务中留取告警身份。冷卡准备失败或排队时撤权只有结束时间。
            retried_attempts = {
                r["name"]: {"attempt_id": r["attempt_id"], "end_ts": r["end_ts"]}
                for r in target_rows
            }
            retried = list(retried_attempts)
            if retried:
                # 事务内按真实 par 检查重跑后完整任务集是否成环或并行死锁
                after_rows = [
                    (r["name"], r["line"], "queued" if r["name"] in retried_attempts else r["status"])
                    for r in existing
                ]
                cyc = _check_queue_cycle(project, par, after_rows)
                if cyc:
                    raise ColabPoolError(400, f"重跑后将导致依赖成环或并行死锁：{cyc}")

                _queue_hints(conn, qid, target_rows, reparse=True)
                qs = ",".join("?" for _ in retried)
                conn.execute(
                    f"UPDATE colab_jobs SET status = 'queued', requeue_on_stop = 0, current_attempt_id = NULL, "
                    f"last_host = NULL, rc = NULL, start_ts = NULL, end_ts = NULL, "
                    f"log_tail = NULL, last_line = NULL, log_mtime = NULL, artifact_dir = NULL, updated_at = ? "
                    f"WHERE queue_id = ? AND name IN ({qs})",
                    [now, qid, *retried],
                )
                conn.execute("UPDATE colab_queues SET updated_at = ? WHERE queue_id = ?", (now, qid))
                DB.colab_bump_gen(conn, pool_id=pid)

    msg = (
        f"{actor} 重跑了 {pid} 的 {nj} 中 {len(retried)} 条任务：{'、'.join(retried[:5])}"
        if retried else f"{pid} 的 {nj} 中没有可重跑的失败任务"
    )
    audit = {}
    if retried:
        audit = retry_audit(log_events, {
            "kind": "queue_edit", "host": pid, "project": project,
            "action": "retry", "jobs": retried, "actor": actor, "queue": f"{qroot}/{nj}", "msg": msg,
        })
    return {
        **audit, "ok": True, "host": pid, "root": qroot, "jobs": nj, "project": project,
        "retried": retried, "retried_attempts": retried_attempts, "backend": "colab_pool",
        "out": f"[labmon] {msg}\n",
    }


def queue_log(
    who: Actor | None,
    project: str,
    pool_id: str,
    jobs: str,
    job: str,
    *,
    lines: int = 200,
    attempt_id: str | None = None,
    t: float | None = None,
    live_log_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """读取 Colab 池原生队列任务尾日志（P1-16 / P2-07 / #1171）：
    - 严守 64 KiB / 1000 行上限与池成员对象权限围栏；
    - 按 attempt_id 定位当前在线 Colab 池实例实时拉取尾日志；
    - 实例已释放/离线时返回 SQLite 已留存尾日志或明确离线提示，绝不让看板扛长期日志归档。"""
    from .. import queuectl as QCTL

    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    try:
        jname = QCTL.validate_job_name(job)
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e
    n_lines = max(1, min(int(lines), LOG_MAX_LINES))
    nj = WP.norm_path(jobs.strip()) if jobs and jobs.strip() else ""

    att_host: str | None = None
    att_inst: str | None = None
    att_jobs: str = nj
    att_meta: dict[str, Any] = {}
    raw_text = ""
    eff_status = "unknown"
    eff_aid: str | None = attempt_id
    qroot = ""

    with DB.colab_read_conn() as conn:
        if conn is None:
            raise ColabPoolError(404, f"Colab 池 {pid} 中找不到队列 {nj or '(未指定)'}")
        jrow = None
        if nj:
            qid, qroot, _par = _get_queue_in_conn(conn, pid, project, nj)
            jrow = conn.execute(
                "SELECT job_id, status, log_tail, last_line, current_attempt_id FROM colab_jobs "
                "WHERE queue_id = ? AND name = ?",
                (qid, jname),
            ).fetchone()
            if jrow is None and not attempt_id:
                raise ColabPoolError(404, f"队列 {nj} 中找不到任务 {jname}")
        elif not attempt_id:
            raise ColabPoolError(400, "缺少清单名 jobs 或 attempt_id")

        eff_status = str(jrow[1]) if jrow is not None else "unknown"
        eff_aid = attempt_id or (str(jrow[4]) if (jrow is not None and jrow[4]) else None)

        if eff_aid:
            arow = conn.execute(
                "SELECT status, log_text, last_line, host_id, instance_id, jobs_name, meta_json FROM colab_attempts "
                "WHERE attempt_id = ? AND pool_id = ? AND project = ? AND job_name = ? "
                "AND (? = '' OR jobs_name = '' OR jobs_name = ?)",
                (eff_aid, pid, project, jname, nj, nj),
            ).fetchone()
            if arow is None:
                raise ColabPoolError(404, f"找不到任务 {jname} 的执行尝试 {eff_aid}")
            eff_status = str(arow[0])
            job_tail = (jrow[2] or jrow[3]) if jrow and jrow[4] == eff_aid else None
            raw_text = str(arow[1] or job_tail or arow[2] or "")
            att_host = str(arow[3]) if arow[3] else None
            att_inst = str(arow[4]) if arow[4] else None
            att_jobs = str(arow[5] or nj or "jobs.txt")
            att_meta = _json_loads_dict(arow[6])

    # 在线 VM 可能已在跑下一单。只有当前活跃尝试可走实时通道。
    active = eff_status in ("running", "stopping")
    log_source = _LogSource(att_host if active else None, att_inst, eff_aid, att_jobs, att_meta)
    source, online, live_truncated, raw_text = _read_live_tail(log_source, raw_text, t, live_log_fn, jname, n_lines, project)
    raw_text = clean_log(raw_text)
    offline_notice: str | None = None
    raw_lines = WP.log_lines(raw_text)
    truncated_lines = len(raw_lines) > n_lines
    line_sliced = "\n".join(raw_lines[-n_lines:]) if raw_lines else ""
    sliced, truncated_bytes = _truncate_utf8_tail(line_sliced, LOG_MAX_BYTES)
    truncated = bool(live_truncated or truncated_lines or truncated_bytes)

    if source == "sqlite_cache":
        offline_notice = "实时日志暂不可用，显示最近一次尾日志快照" if active else "本次执行已结束，显示留存的尾日志快照"
        truncated |= raw_text.startswith(SNAPSHOT_CUT)
    if not sliced:
        if eff_aid and att_host and not online:
            notice = f"[labmon] 任务 {jname}（尝试 {eff_aid}，状态：{eff_status}）没有已留存尾日志，实例可能已释放或离线，或本次租约已清理"
            source = "offline"
        else:
            notice = f"[labmon] 任务 {jname}（状态：{eff_status}）暂无已采集日志"
        text_out = notice
        out_txt = notice + "\n"
    else:
        text_out = sliced
        out_txt = sliced + ("\n" if not sliced.endswith("\n") else "")
    return {
        "ok": True, "host": pid, "root": qroot, "jobs": nj or att_jobs, "project": project,
        "job": jname, "status": eff_status, "attempt_id": eff_aid,
        "source": source, "online": online,
        **({"offline_notice": offline_notice} if offline_notice else {}),
        "text": text_out, "truncated": truncated, "backend": "colab_pool",
        "out": out_txt,
    }


def _unfinished_block_in_conn(conn: sqlite3.Connection, pid: str, now: float) -> str | None:
    lrows = conn.execute(
        "SELECT pool_id, host_id, state FROM colab_leases WHERE project = ? "
        "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))",
        (pid, now),
    ).fetchall()
    jrows = conn.execute(
        "SELECT pool_id, status, COUNT(*) FROM colab_jobs "
        "WHERE project = ? AND status IN ('queued', 'running', 'stopping', 'verify') GROUP BY pool_id, status",
        (pid,),
    ).fetchall()
    parts: list[str] = []
    if lrows:
        hosts_s = "、".join(sorted({f"{r[0]}({r[1]})" for r in lrows}))
        parts.append(f"Colab 池仍有未释放卡槽租约（{hosts_s}）")
    if jrows:
        run_n = sum(int(r[2]) for r in jrows if r[1] in ("running", "stopping"))
        q_n = sum(int(r[2]) for r in jrows if r[1] in ("queued", "verify"))
        sub = []
        if run_n:
            sub.append(f"{run_n} 个在跑")
        if q_n:
            sub.append(f"{q_n} 个未完成")
        pools_s = "、".join(sorted({str(r[0]) for r in jrows}))
        parts.append(f"Colab 池队列（{pools_s}）还有 {'、'.join(sub)}")
    return "；".join(parts) if parts else None


def unfinished_block_reason(pid: str, *, allowed_pools: set[str] | None = None) -> str | None:
    """核对项目 pid 在 Colab 池中是否仍有未完成任务或活跃/释放中租约（供归档与删项目门禁共用）。"""
    ensure_migrated()
    now = util.now()
    with DB.colab_read_conn() as conn:
        if conn is None:
            return None
        if allowed_pools is None:
            return _unfinished_block_in_conn(conn, pid, now)
        if not allowed_pools:
            return None
        qs = ",".join("?" for _ in allowed_pools)
        ps = sorted(allowed_pools)
        lrows = conn.execute(
            f"SELECT pool_id, host_id, state FROM colab_leases WHERE project = ? AND pool_id IN ({qs}) "
            "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))",
            [pid, *ps, now],
        ).fetchall()
        jrows = conn.execute(
            f"SELECT pool_id, status, COUNT(*) FROM colab_jobs "
            f"WHERE project = ? AND pool_id IN ({qs}) AND status IN ('queued', 'running', 'stopping', 'verify') GROUP BY pool_id, status",
            [pid, *ps],
        ).fetchall()
        parts: list[str] = []
        if lrows:
            hosts_s = "、".join(sorted({f"{r[0]}({r[1]})" for r in lrows}))
            parts.append(f"Colab 池仍有未释放卡槽租约（{hosts_s}）")
        if jrows:
            run_n = sum(int(r[2]) for r in jrows if r[1] in ("running", "stopping"))
            q_n = sum(int(r[2]) for r in jrows if r[1] in ("queued", "verify"))
            sub = ([f"{run_n} 个在跑"] if run_n else []) + ([f"{q_n} 个未完成"] if q_n else [])
            pools_s = "、".join(sorted({str(r[0]) for r in jrows}))
            parts.append(f"Colab 池队列（{pools_s}）还有 {'、'.join(sub)}")
        return "；".join(parts) if parts else None


def remove_project(pid: str) -> None:
    """永久删除项目时在主节点事务内重检无活跃工作后，清理其已释放租约与空队列（保留历史尝试与账本，P1-18/P2-01）。"""
    now = util.now()
    with DB.colab_write_tx("清理已删项目的 Colab 池队列") as conn:
        blk = _unfinished_block_in_conn(conn, pid, now)
        if blk:
            raise ColabPoolError(409, f"项目 {pid} 无法清理：{blk}")
        affected = conn.execute("SELECT pool_id FROM colab_queues WHERE project=? UNION SELECT pool_id FROM colab_leases WHERE project=?", (pid, pid)).fetchall()
        conn.execute("DELETE FROM colab_leases WHERE project = ? AND state IN ('released', 'expired')", (pid,))
        conn.execute("DELETE FROM colab_queues WHERE project = ?", (pid,))
        for pool_id, in affected:
            DB.colab_bump_gen(conn, pool_id=pool_id)
