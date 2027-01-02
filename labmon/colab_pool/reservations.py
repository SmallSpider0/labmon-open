"""冷启动预约的任务身份、队列依赖与撤单结转。"""
from __future__ import annotations

import sqlite3
from typing import Sequence

from ..worker import pure as WP


def identity(pid, card):
    """预约轮次与交付身份一起固定。只读复探序号可前进。"""
    keys = ("job_id", "launch_op_id", "launch_control_gen", "vm_launch_op_id", "vm_init_attempt_id", "instance_id", "host_id", "session_name", "endpoint",
            "attempt_id", "lease_id", "lease_gen", "project", "submitted_by", "jobs_name", "job_name")
    pj = card["pending_job"]
    return dict(pool_id=pid, queue_id=pj.get("queue_id"), prev_instance_id=pj.get("prev_instance_id"),
                launch_retry=card.get("launch_retry", 0),
                **{key: card.get(key) for key in keys})


def matches(pid, card):
    intent = card.get("launch_cancel")
    return bool(intent and intent["identity"] == identity(pid, card))


def downstream(rows, project, names):
    parsed = [(i, r["name"], r["cmd"], r["line"]) for i, r in enumerate(rows)]
    done = {r["name"] for r in rows if r["status"] == "done"}
    return WP.after_closure(parsed, project, names, done=done)


def _reindex_positions(conn: sqlite3.Connection, queue_id: int, ordered_ids: Sequence[int]) -> None:
    for idx, jid in enumerate(ordered_ids, start=1):
        conn.execute("UPDATE colab_jobs SET pos = ? WHERE job_id = ?", (idx * 10, jid))


def _preserve_delivery_ids(conn, ids):
    """只从尚存的外键补齐旧版自动同步计划。旧库和备份均升级后可删。"""
    qs = ",".join("?" for _ in ids)
    conn.execute(f"""UPDATE colab_attempts SET meta_json=json_set(meta_json,'$.origin_job_id',job_id)
                     WHERE job_id IN ({qs}) AND meta_json NOT LIKE '%"origin_job_id"%'
                     AND CASE WHEN json_valid(meta_json) THEN json_extract(meta_json,'$.drive_plan.mode') END='auto'""",
                 tuple(ids))


def delete_rows(conn, qid, rows, ids, now):
    _preserve_delivery_ids(conn, ids)
    conn.executemany("DELETE FROM colab_jobs WHERE queue_id=? AND job_id=?", [(qid, jid) for jid in ids])
    _reindex_positions(conn, qid, [r["job_id"] for r in rows if r["job_id"] not in ids])
    conn.execute("UPDATE colab_queues SET updated_at=? WHERE queue_id=?", (now, qid))


def _queue_lines(conn, qid):
    cursor = conn.execute("SELECT job_id,name,cmd,line,status FROM colab_jobs WHERE queue_id=? ORDER BY pos,job_id", (qid,))
    return [dict(zip(("job_id", "name", "cmd", "line", "status"), row)) for row in cursor]


def has_dependents(conn, card):
    pj = card.get("pending_job") or {}
    return bool(pj.get("queue_id") and downstream(_queue_lines(conn, pj["queue_id"]), pj["project"], [pj["job_name"]]))


def finish(conn, pid, card, now, *, lost=False):
    """调用前已重验原任务和租约。等待期间新增了强依赖，保留原行，禁止重新执行。"""
    if not matches(pid, card):
        return False
    jid, qid = card["job_id"], card["pending_job"]["queue_id"]
    revoked = card["launch_cancel"]["source"] != "queue"
    if not revoked:
        rows = _queue_lines(conn, qid)
        if not downstream(rows, card["project"], [card["job_name"]]):
            # 沿原租约保留最小回执，重放不按同名新行推断成功。
            conn.execute("""UPDATE colab_leases SET meta_json=json_set(meta_json,'$.cancel_queue',?,'$.cancel_name',?)
                            WHERE pool_id=? AND lease_id=? AND state='active'""", (qid, card["job_name"], pid, card["lease_id"]))
            delete_rows(conn, qid, rows, {jid}, now)
            return True
        if not lost:
            return False
    msg = "成员已移出 Colab 池，待跑任务已自动取消" if revoked else "实例已消失，撤单任务有下游依赖，已保留记录"
    conn.execute("""UPDATE colab_jobs SET status='killed',rc=143,end_ts=?,requeue_on_stop=0,last_line=?,updated_at=?
                    WHERE queue_id=? AND job_id=? AND status='queued'""", (now, msg, now, qid, jid))
    return True
