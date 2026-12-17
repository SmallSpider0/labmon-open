"""受限供给端心跳携带准备许可和交付回执。所有写入都沿用心跳的主节点事务。"""
from __future__ import annotations

import re
import secrets

from .. import store as DB
from ..colab_drive_sync import DriveSyncError, delivery_proof
from . import drive_plan as DP
from .guard import delivery_deadline
from .attempts import _enter_releasing_in_tx, _is_project_archived, _update_attempt_meta_in_tx
from .model import (GRAB_LAUNCH_GRACE_S, ColabPoolError, _json_loads_dict, _queue_outbox_in_tx,
                    colab_pool_owner, is_pool_owned_session, _sessions_snapshot_trustworthy)
from .pools import _is_member_in_conn

_KEYS = ("instance_id", "attempt_id", "job_id", "lease_id", "lease_gen", "vm_launch_op_id")


def _owner_binding(conn, pid, fid, now):
    """池主只登记本人子目录，不授予自己额外 ACL。"""
    owner = colab_pool_owner(pid)
    if not isinstance(fid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", fid):
        return
    if conn.execute("SELECT 1 FROM colab_drive_shares WHERE pool_id=? AND user=?", (pid, owner)).fetchone():
        return
    conn.execute("""INSERT INTO colab_drive_shares(pool_id,user,binding_id,state,updated_at,folder_id,web_view_link)
                    VALUES(?,?,?,'shared',?,?,?)""", (pid, owner, secrets.token_hex(16), now, fid, DP.web_link(fid)))
    DB.colab_bump_gen(conn)


def _assignment(conn, pid, card, shares, now):
    if card.get("identity_conflict") or card.get("sync_mode") != "auto" or card["state"] in ("warm_idle", "releasing") or not card.get("attempt_id"):
        return None
    sub = card["submitted_by"]
    if not _is_member_in_conn(conn, pid, sub):
        return None
    row = conn.execute("""SELECT l.meta_json,j.status,j.current_attempt_id FROM colab_leases l
                          JOIN colab_jobs j ON j.pool_id=l.pool_id AND j.job_id=?
                          WHERE l.pool_id=? AND l.lease_id=? AND l.instance_id=? AND l.project=?
                          AND j.project=l.project AND l.holder=? AND j.submitted_by=l.holder""",
                       (card["job_id"], pid, card["lease_id"], card["instance_id"], card["project"], sub)).fetchone()
    if not row:
        return None
    plan = _json_loads_dict(row[0]).get("drive_plan") or {}
    binding = shares.get(sub.lower())
    if not DP.matches(plan, binding):
        return None
    stage = card.get("drive_stage", "running")
    if stage == "preparing":
        if card.get("prepare_failed") or now >= card["prepare_until"] or _is_project_archived(card["project"]):
            return None
        if card["state"] == "launching":
            if row[1] != "queued":
                return None
        elif card["state"] != "start_pending" or row[1] != "running" or row[2] != card["attempt_id"]:
            return None
    elif card["state"] == "launching" or now >= delivery_deadline(card):
        return None
    keys = _KEYS + ("session_name", "submitted_by", "project", "job_name", "jobs_name", "origin_op_id",
                    "endpoint", "adopted", "assigned_at")
    job = {k: card.get(k) for k in keys}
    job.update(plan, pool_id=pid, folder_id=binding["folder_id"], drive_stage=stage,
               lease_gen=card.get("reset_gen") or card["lease_gen"], verified=card.get("drive_verified", False))
    if stage == "preparing" and card["state"] == "start_pending":
        job["previous_gen"] = card["lease_gen"]-1
    until = card.get("prepare_until") or card.get("delivery_until")
    if until:
        job["remaining_s"] = max(0, until-now)
    return job


def _prepared(card, grab, receipt, now):
    cwd = receipt.get("cwd_rel")
    if not isinstance(cwd, str) or len(cwd) > 255:
        return False
    hot = card["state"] == "start_pending"
    payload = card["start_op_payload" if hot else "prepared_launch"]
    try:
        DP.materialize(payload, cwd)
    except (ColabPoolError, DriveSyncError):
        return False
    card.update(drive_stage="ready")
    card.pop("prepare_until", None)
    if hot:
        card["start_deadline"] = now+120
    else:
        card["launch_deadline"] = now+GRAB_LAUNCH_GRACE_S
        grab["control_gen"] += 1
        _queue_outbox_in_tx(grab, "launch_worker", card.pop("prepared_launch"), card["launch_op_id"], now)
    return True


def _verified(conn, card, receipt, now):
    fid, gen = receipt.get("folder_id"), receipt.get("generation")
    if (not isinstance(fid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", fid)
            or not isinstance(gen, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", gen)
            or not isinstance(receipt.get("final_gen"), str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", receipt["final_gen"])
            or card.get("result_state") == "confirmed"):
        return False
    proof = delivery_proof(fid, gen, receipt["final_gen"])
    if card.get("drive_verified") == proof:
        return False

    def merge(meta):
        meta["drive_result"] = dict(version=1, state="finalizing", folder_id=fid, generation=gen, verified_at=now)
        return True

    if not _update_attempt_meta_in_tx(conn, card["attempt_id"], merge):
        return False
    card["drive_verified"] = proof
    return True


def rollback_prepare(card):
    """保留待撤销身份，恢复物理代次。未收到 VM 确认前禁止调度。"""
    card.update(state="reconcile_hold", hold_from="cancel_prepare", reconcile_reason="等待实例确认撤销输入准备",
                cancel_prepare={k: card.get(k) for k in _KEYS}, lease_gen=card["lease_gen"]-1,
                lease_id=card.get("previous_lease_id"), result_state="not_required")


def _exchange_cancel(pid, name, card, receipts, jobs, now, grab, events):
    pending = card["cancel_prepare"]
    if (not pending["vm_launch_op_id"] or pending["vm_launch_op_id"] != card.get("vm_launch_op_id")
            or pending["instance_id"] != card.get("instance_id") or pending["lease_gen"] != card["lease_gen"]+1):
        return False
    if any(isinstance(r, dict) and r.get("state") == "prepare_cancelled"
           and all(r.get(k) == pending[k] for k in _KEYS) for r in receipts):
        for key in ("hold_from", "reconcile_reason", "cancel_prepare"):
            card.pop(key, None)
        if card.pop("release_after_cancel", False):
            _enter_releasing_in_tx(pid, colab_pool_owner(pid), name, card, grab, now,
                                   reason=card.pop("release_reason"), events=events if events is not None else [])
        else:
            card.update(state="warm_idle", idle_since=now, warm_agent_ready=True)
        return True
    jobs.append(dict(pending, pool_id=pid, mode="auto", drive_stage="cancel_prepare", session_name=name,
                     previous_gen=card["lease_gen"], endpoint=card.get("endpoint"),
                     origin_op_id=card.get("origin_op_id"), adopted=card.get("adopted")))
    return False


def exchange(conn, pid, grab, hb, body, now, jobs, events=None):
    if not hb.get("sync_protocol") or grab.get("lease_frozen"):
        return False
    # 在写事务内复核，避免心跳入盘后新增的待核对任务或缺失卡被漏掉。
    if not _sessions_snapshot_trustworthy(hb.get("sessions_ok", True), hb.get("sessions") or [],
                                          ambiguous=bool(hb.get("sessions_ambiguous")), grab=grab,
                                          inflight=bool(hb.get("inflight_ops")))[0]:
        return False
    if hb.get("drive_share_ready"):
        _owner_binding(conn, pid, body.get("owner_folder_id"), now)
    shares = DP.bindings(conn, pid) if hb.get("drive_sync_ready") else None
    receipts = body.get("sync_receipts")
    receipts = receipts[:16] if isinstance(receipts, list) else []
    changed = False
    for name, card in grab["warm_cards"].items():
        if not is_pool_owned_session(name, grab, pool_id=pid) or card.get("missing_count"):
            continue
        if card["state"] == "reconcile_hold" and card.get("hold_from") == "cancel_prepare":
            if not card.get("identity_conflict"):
                changed |= _exchange_cancel(pid, name, card, receipts, jobs, now, grab, events)
            continue
        if shares is None:
            continue
        job = _assignment(conn, pid, card, shares, now)
        if not job:
            continue
        for item in receipts:
            if not isinstance(item, dict) or not all(item.get(k) == job[k] for k in _KEYS):
                continue
            if job["drive_stage"] == "preparing" and item.get("state") == "invalid_input":
                card["prepare_failed"] = True
                changed = True
                break
            if job["drive_stage"] == "preparing" and item.get("state") == "ready":
                changed |= _prepared(card, grab, item, now)
                break
            if job["drive_stage"] != "preparing" and item.get("state") == "verified":
                changed |= _verified(conn, card, item, now)
                job["verified"] = card.get("drive_verified", False)
        else:
            jobs.append(job)
    return changed


def mark_not_started(conn, card, now):
    """仅在确认未执行时调用，解绑前结束自动同步尝试。"""
    if card.get("sync_mode") != "auto" or not card.get("attempt_id"):
        return

    def mark(meta):
        meta["drive_result"] = dict(version=1, state="not_started", updated_at=now)
        return True

    _update_attempt_meta_in_tx(conn, card["attempt_id"], mark)


def cancel_preparation(conn, card, now, *, stopped=False):
    """尚未投递启动。结束本次预约，恢复物理实例原代次，不向上一单发 reset。"""
    from .attempts import _record_attempt_finish_in_tx
    msg = "启动前已取消" if stopped else "输入准备失败或超时，请检查授权、目录绑定与项目包"
    hot = card["state"] != "launching"
    if hot:
        aid = card["attempt_id"]
        # 撤权已误写重置代次时，先还原准备预约的代次。
        if card.get("reset_attempt_id") == aid and card.get("reset_gen") == card["lease_gen"]:
            card["lease_gen"] -= 1
            for key in ("reset_attempt_id", "reset_lease_id", "reset_gen", "reset_release", "reset_since"):
                card.pop(key, None)
        _record_attempt_finish_in_tx(conn, aid, status="killed" if stopped else "failed",
                                     rc=143 if stopped else 125, last_line=msg, now=now)

        mark_not_started(conn, card, now)
        rollback_prepare(card)
    else:
        conn.execute("UPDATE colab_leases SET state='released', released_at=? WHERE lease_id=? AND state='active'",
                     (now, card["lease_id"]))
        conn.execute("""UPDATE colab_jobs SET status='failed', rc=125, last_line=?, end_ts=?, updated_at=?
                        WHERE job_id=? AND status='queued'""", (msg, now, now, card["job_id"]))
        for key in ("vm_launch_op_id", "vm_init_attempt_id", "lease_id", "lease_gen"):
            card.pop(key, None)
    DP.clear(card)
    for key in ("start_op_payload", "start_deadline", "pending_job", "launch_op_id", "launch_deadline"):
        card.pop(key, None)
    if not hot:
        card["state"] = "warm_idle"
    card.update(job_id=None, attempt_id=None, idle_since=now, result_state="not_required",
                last_launch_error=msg, warm_agent_ready=hot)
    DB.colab_bump_gen(conn)


def inspect_delivery(conn, pid, card, now):
    if card.get("sync_mode") != "auto":
        return False
    if card.get("drive_stage") == "preparing":
        if card.get("prepare_failed") or not _assignment(conn, pid, card, DP.bindings(conn, pid), now):
            cancel_preparation(conn, card, now)
            return True
    elif now >= delivery_deadline(card) and card.get("drive_stage") not in ("expired", "confirmed"):
        card["delivery_until"] = delivery_deadline(card)
        card["drive_stage"] = "expired"
        record_stage(conn, card, now)
        return True
    return False


def record_lost(conn, card, now):
    """实例已确认消失，未双确认的交付无法再推进。"""
    if isinstance(card, dict) and card.get("sync_mode") == "auto":
        if card.get("drive_stage") == "preparing":
            mark_not_started(conn, card, now)
        else:
            record_stage(conn, dict(card, drive_stage="expired"), now)


def record_stage(conn, card, now):
    """交付确认必须同时出现供给端核验回执和本代看门狗确认。"""
    if card.get("sync_mode") != "auto" or not card.get("attempt_id"):
        return
    if card.get("result_state") == "confirmed" and card.get("drive_verified"):
        state = "confirmed"
    elif card.get("drive_stage") == "expired" or now >= delivery_deadline(card):
        state = "expired"
    elif card.get("sync_failed"):
        state = "rescuing"
    else:
        state = card.get("drive_stage", "running")
        if state not in ("running", "pushing_ckpt", "finalizing", "pushing_out"):
            return

    def merge(meta):
        old = meta.get("drive_result") or {}
        if old.get("state") in ("confirmed", "expired", "not_started", state):
            return False
        if state == "confirmed" and not old.get("folder_id"):
            return False
        meta["drive_result"] = dict(old, version=1, state=state, updated_at=now)
        if state in ("rescuing", "expired"):
            meta["drive_result"]["error_code"] = card.get("guard_reason") or "result_unconfirmed"
        DB.colab_bump_gen(conn)
        return True

    _update_attempt_meta_in_tx(conn, card["attempt_id"], merge)
