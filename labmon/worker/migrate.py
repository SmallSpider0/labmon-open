"""联合清单的早期移池。沿用认领锁序，保留原行，直到进程组退出才释放 current。"""
import contextlib
import json
import os
import signal

from . import common as C
from . import fit
from .forecast_room import host_can_hold
from . import measure
from .move_state import identity
from . import pure as P
from . import queue as Q
from . import runtime as RT


def receiver(worker, j, q, host, pool, bindings, projected, now, model):
    paths = C.Paths(host)
    st, _ = fit.fit_status(paths, host, now)
    if (not st or os.path.exists(paths.stopped) or host in worker.gone or st.get("host") != host or st["t"] > now + 5
            or P.MIGRATE_CAP not in st.get("caps", ())
            or not host_can_hold(st, q["shared"], j["project"], *P.pool_hold_key(q, j["name"]),
                                 now=now, dur_min=projected, joint_q=q, admit_min=projected,
                                 requeue=True)):
        return False
    fh = fit.FitHost(host, st, worker.hist, {}, worker.hist_resets)
    # 快照生成后刚下发的排空、暂停和租期也要生效。
    fh.ovr = fh.ovr + json.loads(C.read(paths.overrides, "[]", True)) + C.sched_ovr(paths.sched, now)
    pol = fh.pol
    grant = next((g for g in pol.get("joint", ()) if g["joint"] == q["key"]), None)
    lane = dict(q, _grant=grant)
    if (not grant or pol.get("pool") != pool or pol.get("job_limit_error")
            or not Q._wait_authorized(lane, host, Q._joint_snapshot())
            or (pol.get("max_job_min") or 0) != q["_migration_limits"][pool]
            or st.get("job_limit_revision") != pol.get("job_limit_revision")):
        return False
    r, e, x = fh.req(lane, j["name"], j["cmd"], j["project"])
    x.update(admit_min=max(r.get("admit_min") or 0, projected), dur=projected, cut=projected)
    if (P.per_host_full(q.get("per_host"), sum(c[3] == host for c in bindings))
            or RT.canary_block(r.get("_canary"), {P.base_name(n) for n in Q.pool_claims(lane, bindings)})):
        return False
    if any(g.get("name") != model for g in fh.info.get("gpus", ())):
        return False
    return fh.open(r, e, x, now)[0] is not None


def destination(worker, j, q, projected, now, model):
    pol = worker.policy(persist=False)
    limits = q.get("_migration_limits") or {}
    if (pol.get("job_limit_error") or limits.get(j["pool"]) != j["pool_max_job_min"]
            or P.run_limits(pol, j)["pool_max_job_min"] != j["pool_max_job_min"]):
        return
    text = C.read(q["jobs_path"], strict=True)
    q["per_host"] = P.list_per_host(text)
    marks = set(os.listdir(q["state"]))
    if ("paused" in marks or Q.marked(marks, j["name"])
            or Q.job_cmd(q, j["name"], Q.parse_jobs(text)) != j["cmd"]):
        return
    bindings = Q.joint_current(q)
    cur = next((c for c in bindings if c[1] == j["pid"] and Q.is_claim(c, j["name"], j["pid"], worker.host, j["attempt"])), None)
    if not cur or bindings[cur]["pool"] != j["pool"] or bindings[cur]["generation"] != j["generation"]:
        return
    worker.reload_hist()
    for host, pool in sorted(q["_hosts"].items()):
        if j.get("migration") and j["migration"]["target_pool"] != pool:
            continue
        if pool == j["pool"] or (limits[pool] and limits[pool] < projected):
            continue
        try:
            if receiver(worker, j, q, host, pool, bindings, projected, now, model):
                return pool
        except Q._JOINT_ERRORS:
            continue


def _live(worker, j):
    return (j.get("pstart") is not None and C.pstart(j["pid"]) == j["pstart"]
            and not worker._has_exit_file(j) and worker.alive_job(j))


def _current(j, cursor, evidence, started):
    # 等锁、写历史或重启期间可能已经换段。只能按同一批进度发信号。
    age = C.time.time() - started
    return (0 <= age <= 30 and evidence["equiv_run_min"] * 60 + age <= 3600
            and not RT.read_steps(j, dict(cursor)))


def stage(rec):
    """调用方持清单锁。未发信号的预测只写入移池日志，不发布事件和准入下界。"""
    row = rec["row"]
    moves = Q.read_moves(row["joint"])
    # 正文被改过的旧行不再参与准入。持有新认领时才可覆盖其旧日志。
    if (old := moves.get(row["name"])) and old["row"]["attempt"] >= row["attempt"]:
        raise OSError("已有移池记录")
    moves[row["name"]] = rec
    C.write(Q.move_path(row["joint"]), json.dumps(moves))


def _resolve(q, cur, preparing=None):
    """清单锁内撤回准备记录。只有本轮持锁者能证明最后一次写盘后仍未调用信号。"""
    rec = Q.moving(q, cur)
    if not rec or (rec.get("unsent") is not True and rec != preparing):
        return rec
    row = rec["row"]
    name, pid, _, host, attempt = cur
    binding = next((v for c, v in Q.joint_current(q).items()
                    if c[1] == pid and Q.is_claim(c, name, pid, host, attempt)), None)
    if not binding:
        return  # 已被隔离，旧持有者不能改写新认领的记录。
    if binding["generation"] != row["generation"] or binding["pool"] != row["pool"]:
        raise OSError("移池认领已变化")
    Q.drop_move(q, name)


def committed(q, cur):
    """接管或代收时，持锁读到准备中说明原持锁者已退出发信号流程。"""
    if q.get("joint"):
        with Q.list_lock(q, required=True):
            return _resolve(q, cur)


def _discard(worker, j):
    if not j.get("_move_preparing"):
        return
    q = j["q"]
    cur = (j["name"], j["pid"], j["t0"], worker.host, j["attempt"])
    if j.get("killing") or j.get("stopping"):
        rec = Q.moving(q, cur)
    else:
        rec = _resolve(q, cur, j["_move_preparing"])
    if rec:
        restore(j, rec)
    j.pop("_move_preparing")


def _retry_discard(worker, j):
    if j.get("_move_preparing"):
        try:
            with Q.list_lock(j["q"], required=True):
                _discard(worker, j)
        except OSError:
            return False
    return True


def restore(j, rec):
    """进入信号调用后即使快照落后也保留重排意图。"""
    row = rec["row"]
    j.update(migration=row["migration"], stopping=True, pstart=rec["pstart"],
             overrun_triggered=True, overrun_at=row["overrun_at"],
             _move_pending=row, _move_model=rec["model"], pool_max_job_min=row["pool_max_job_min"])


def _prepare(worker, j, now, mn, evidence, model, pool):
    q = j["q"]
    cursor = {k: j["_steps"][k] for k in ("inode", "offset", "step", "total")}
    if not _current(j, cursor, evidence, now):
        return
    evidence.update(state="stopping", from_pool=j["pool"], target_pool=pool, attempt=j["attempt"])
    row = RT.overrun_row(worker, j, now, worker._job_mono_elapsed(j, mn))
    row.update(migration=evidence, joint=q["key"], generation=j["generation"])
    rec = dict(row=row, identity=identity(row, j["cmd"]), model=model, cursor=cursor, pid=j["pid"], pstart=j["pstart"],
               since=j.get("since", j["t0"]), unsent=True)
    j["_move_preparing"] = rec
    worker.usage_add(rec)
    # 写盘期间目标可能排空，授权、进度和原进程也可能变化。
    moves = Q.read_moves(q["key"])
    if (moves.get(j["name"]) != rec or not Q._wait_authorized(q, worker.host, Q._joint_snapshot())
            or not _live(worker, j) or not _current(j, cursor, evidence, now)):
        return
    # 重启看不到调用栈，必须在信号前持久化“可能已发”。当前进程仍可在调用前撤回。
    rec.pop("unsent")
    moves[j["name"]] = rec
    C.write(Q.move_path(q["key"]), json.dumps(moves))
    fresh = Q._joint_recheck(q, worker.host)
    if (j.get("killing") or j.get("stopping") or fresh["_moves"].get(j["name"]) != rec
            or destination(worker, j, fresh, evidence["projected_min"], C.time.time(), model) != pool
            or not Q._wait_authorized(q, worker.host, Q._joint_snapshot())
            or not _live(worker, j) or not _current(j, cursor, evidence, now)):
        return
    j.pop("_move_preparing")
    restore(j, rec)
    return row


def check(worker, j, now, mn):
    if (j.get("timeout_min") or j.get("fenced") or j.get("state_gone") or j.get("void")
            or j.get("gang") or j.get("hold") or P.is_hold(j["name"]) or P.MIGRATE_CAP not in C.CAPS):
        return
    row = j.get("_move_pending")
    if row:
        # 可能已发送，只在原观测仍新鲜时重试。
        evidence, model = row["migration"], j["_move_model"]
        if mn < j.get("_move_retry", 0) or now - row["overrun_at"] > 30:
            return
        j["_move_retry"] = mn + 5
    else:
        evidence = None if j.get("stopping") else RT.sample(j, mn, measure.job_sus(j, now))
        if not evidence:
            return
        models = P.job_gpu_models(worker.info.get("gpus"), j["gpus"])
        if not models or len(set(models)) != 1:
            return
        model = models[0]
    q = j["q"]
    try:
        with contextlib.ExitStack() as locks:
            Q.joint_locks(locks)
            locks.enter_context(Q.list_lock(q, required=True))
            fresh = Q._joint_recheck(q, worker.host)
            pool = destination(worker, j, fresh, evidence["projected_min"], now, model)
            if not pool or not _live(worker, j) or not Q._wait_authorized(q, worker.host, Q._joint_snapshot()):
                return
            if not row:
                locks.callback(_discard, worker, j)
                row = _prepare(worker, j, now, mn, evidence, model, pool)
                if not row:
                    return
            else:
                rec = fresh["_moves"].get(j["name"])
                if (not rec or rec["row"] != row or rec["pid"] != j["pid"]
                        or not _current(j, rec["cursor"], evidence, row["overrun_at"])):
                    return
            worker.send_signal(j, signal.SIGTERM)
            mn = C.time.monotonic()
            worker._arm_kill(j, True, "worker", now, "migrate", mono_now=mn)
            worker._persist_runtime(j, now, mn)
            RT.publish(worker, j, row)
            j.pop("_move_pending", None)
    except Q._JOINT_ERRORS as exc:
        worker.wlog("自动移池暂缓：%s" % exc)


def may_escalate(worker, j, lead_up):
    try:
        cur = (j["name"], j["pid"], j["t0"], worker.host, j["attempt"])
        return (Q.joint_binding(j["q"], cur)["generation"] == j["generation"]
                and (not lead_up or C.pstart(j["pid"]) == j["pstart"]))
    except OSError:
        return False


def check_limits(worker, j, now, mn):
    """处理移池和超限记录，只有仍需硬终止时才返回超时依据和运行时长。"""
    if not _retry_discard(worker, j):
        return
    if j.get("_move_pending") and not j.get("killing"):
        check(worker, j, now, mn)
        return
    if j.get("killing") or (not j.get("timeout_min") and (not j.get("pool_max_job_min") or j.get("overrun_triggered"))):
        return
    elapsed = worker._job_mono_elapsed(j, mono_now=mn)
    due = RT.due(j, elapsed, mn)
    if not due and not RT.reached(j):
        if j.get("_steps"):
            check(worker, j, now, mn)
        return
    # 主任务已写出 .rc 或已自然退出/PID 已复用：交给 settle() 按自然结束+孤儿清理处理，绝不误标 timeout_hit（P1-J）
    if worker._has_exit_file(j) or worker._pid_reused(j) or not worker.alive_job(j):
        return
    if RT.reached(j):
        worker._publish_overrun(j, now, mn)
    if not due:
        return
    return due, elapsed


def publish_pending(worker, j, now):
    """移池和超限记录写完后才能移出运行队列。"""
    if not _retry_discard(worker, j):
        return False
    if j.get("_move_pending"):
        try:
            RT.publish(worker, j, j["_move_pending"])
        except OSError:
            return False
    if j.get("_pending_overrun"):
        worker._publish_overrun(j, now, C.time.monotonic())
        if j.get("_pending_overrun"):
            return False
    return True


def restore_claim(job, q, cur):
    job.update(Q.joint_binding(q, cur))
    move = Q.moving(q, cur) if job.get("killing") else committed(q, cur)
    if move:
        restore(job, move)
