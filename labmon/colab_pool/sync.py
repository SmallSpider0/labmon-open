"""受限供给端心跳携带准备许可和交付回执。所有写入都沿用心跳的主节点事务。"""
from __future__ import annotations

import logging
import secrets

from .. import store as DB
from .. import colab_sync_receipts as SR
from ..colab_drive_sync import DriveSyncError, public_key, delivery_proof, valid_delivery
from . import drive_plan as DP
from ..colab_vm_guard import DRIVE_KEYS
from .card_lifecycle import START_FIELDS
from .guard import refresh_idle_agent, delivery_deadline, freeze_card, isolation_ready
from .attempts import settle_stopped_in_tx, record_stage, mark_not_started, rollback_prepare, clear_reset, _enter_releasing_in_tx, _is_project_archived, _update_attempt_meta_in_tx
from .model import (rollback_instance, stop_kind, remove_cleaned_slot, slot_items, GRAB_LAUNCH_GRACE_S, ColabPoolError, _json_loads_dict, _queue_outbox_in_tx,
                    colab_pool_owner, is_pool_owned_session, _sessions_snapshot_trustworthy)
from .pools import _is_member_in_conn

def _owner_binding(conn, pid, fid, now):
    """只接受供给端体检过的本人目录。退休的绑定不能凭同名或同目录复活。"""
    from . import sharing
    owner = colab_pool_owner(pid)
    row = sharing._one(conn, "pool_id=? AND user=?", (pid, owner), "personal")
    try:
        link = DP.web_link(fid)
    except ColabPoolError:
        return
    if row:
        if not row["retired"]:
            return
        if row["state"] != "revoked" or row["retired"] != 1:
            return
        if row["folder_id"] == fid or conn.execute(
                "SELECT 1 FROM colab_retired_owner_dirs WHERE pool_id=? AND folder_id=?", (pid, fid)).fetchone():
            if row["error_code"] != "binding_conflict":
                row.update(error_code="binding_conflict")
                sharing._save(conn, row, now)
            return
        if row["folder_id"]:
            conn.execute("INSERT OR IGNORE INTO colab_retired_owner_dirs VALUES(?,?)", (pid, row["folder_id"]))
        conn.execute("DELETE FROM colab_drive_shares WHERE pool_id=? AND user=?", (pid, owner))
    conn.execute("""INSERT INTO colab_drive_shares(pool_id,user,binding_id,generation,state,updated_at,folder_id,web_view_link)
                    VALUES(?,?,?,?,'shared',?,?,?)""",
                 (pid, owner, secrets.token_hex(16), row["generation"] + 1 if row else 1, now, fid, link))
    DB.colab_bump_gen(conn, pool_id=pid)


def _assignment_plan(conn, pid, card, stage):
    """仅已结束计算的交付可脱离队列。拼卡的物理租约当前槽可能已经改变。"""
    jid, aid, sub = card["job_id"], card["attempt_id"], card["submitted_by"]
    cold = card["state"] == "launching"
    if cold:
        row = conn.execute("""SELECT meta_json FROM colab_leases WHERE pool_id=? AND lease_id=?
                              AND instance_id=? AND project=? AND holder=? AND state='active'""",
                           (pid, card["lease_id"], card["instance_id"], card["project"], sub)).fetchone()
    else:
        row = conn.execute(f"""SELECT a.meta_json,a.job_id,a.status,l.attempt_id,a.host_id,({DB.COLAB_FINISHED})
                              FROM colab_attempts a
                              JOIN colab_leases l ON l.pool_id=a.pool_id AND l.host_id=a.host_id AND l.instance_id=a.instance_id
                              WHERE a.pool_id=? AND a.attempt_id=? AND a.instance_id=? AND a.project=?
                              AND a.submitted_by=? AND l.lease_id=?""",
                           (pid, aid, card["instance_id"], card["project"], sub, card["lease_id"])).fetchone()
    if not row:
        return None, "identity_mismatch"
    meta = _json_loads_dict(row[0])
    plan = meta.get("drive_plan") or {}
    if cold:
        expected = "queued"
        if meta.get("reserved_job_id") != jid:
            return None, "identity_mismatch"
    else:
        _, linked_id, status, lease_attempt, host, finished = row
        expected = "verify" if status == "unknown" else status
        origin = meta.get("origin_job_id", linked_id)
        if origin is None:
            return None, "origin_job_missing"
        # 旧版单槽由租约反查，拼卡已有独立槽绑定。旧尝试全部结束后可删回退。
        lease = meta.get("origin_lease_id", meta.get("lease_id"))
        same_lease = lease == card["lease_id"] if lease is not None else lease_attempt == aid
        if type(origin) is not int or origin != jid or linked_id not in (None, jid) or not same_lease:
            return None, "identity_mismatch"
        if finished and card.get("compute_state") == "ended" and stage in ("finalizing", "pushing_out", "rescuing"):
            from .leases import _card_matches_pool_lease_identity
            if not _card_matches_pool_lease_identity(card, hid=host, iid=card["instance_id"], pl_aid=aid,
                                                     pl_lid=card["lease_id"], pl_gen=meta.get("lease_gen"), upload=True):
                return None, "identity_mismatch"
            if (meta.get("drive_result") or {}).get("state") in ("expired", "confirmed", "not_started"):
                return None, "job_state_ineligible"
            return plan, None
        if linked_id is None:
            return None, "job_deleted"
    job = conn.execute("SELECT status,current_attempt_id,project,submitted_by FROM colab_jobs WHERE pool_id=? AND job_id=?",
                       (pid, jid)).fetchone()
    if not job:
        return None, "job_deleted"
    if job[2] != card["project"] or job[3] != sub or job[1] != (None if cold else aid):
        return None, "identity_mismatch"
    if job[0] != expected or (stage == "preparing" and not cold and job[0] != "running"):
        return None, "job_state_ineligible"
    return plan, None


def _assignment(conn, pid, card, shares, now):
    def reject(reason):
        logging.getLogger(__name__).debug("同步未授权 reason=%s", reason)

    if card.get("identity_conflict") or not card.get("attempt_id"):
        return reject("identity_mismatch")
    stage = card.get("drive_stage", "running")
    if (card.get("sync_mode") != "auto" or card["state"] in ("warm_idle", "releasing")
            or card.get("result_state") == "confirmed" or stage in ("confirmed", "expired")
            or (stage == "ready" and card["state"] == "start_pending" and not card.get("drive_verified")
                and card.get("compute_state") not in ("running", "ended"))):
        return reject("job_state_ineligible")
    sub = card["submitted_by"]
    if not _is_member_in_conn(conn, pid, sub):
        return reject("member_revoked")
    plan, reason = _assignment_plan(conn, pid, card, stage)
    if plan is None:
        return reject(reason)
    binding = shares.get(sub.lower())
    if (plan.get("mode") != "auto" or not DP.matches(plan, binding)
            or (stage == "preparing" and not DP.public_matches(plan, binding))):
        return reject("binding_changed")
    if stage == "preparing":
        if now >= card["prepare_until"]:
            return reject("deadline_expired")
        if card["state"] not in ("launching", "start_pending") or card.get("prepare_failed") or _is_project_archived(card["project"]):
            return reject("job_state_ineligible")
    elif card["state"] == "launching":
        return reject("job_state_ineligible")
    elif now >= delivery_deadline(card):
        return reject("deadline_expired")
    keys = DRIVE_KEYS + ("session_name", "submitted_by", "project", "job_name", "jobs_name", "origin_op_id",
                    "endpoint", "adopted", "attach_by", "assigned_at")
    job = {k: card.get(k) for k in keys}
    job.update(plan if stage == "preparing" else DP.personal_plan(plan), pool_id=pid, folder_id=binding["folder_id"], drive_stage=stage,
               lease_gen=card.get("reset_gen") or card["lease_gen"], verified=card.get("drive_verified", False))
    if card.get("shared_slot"):
        job["shared_slot"] = True
    if card.get("prev_instance_id") and card["state"] == "launching":
        job["prev_instance_id"] = card["prev_instance_id"]
    if stage == "preparing" and card["state"] == "start_pending":
        job["previous_gen"] = card["lease_gen"]-1
        if (card.get("start_binding") or {}).get("append"):
            job["append_slot"] = True
    until = card.get("prepare_until") or card.get("delivery_until")
    if until:
        job["remaining_s"] = max(0, until-now)
    return job


def _prepared(card, grab, receipt, now, key=None):
    cwd = receipt.get("cwd_rel")
    if not isinstance(cwd, str) or len(cwd) > 255:
        return False
    hot = card["state"] == "start_pending"
    payload = card["start_op_payload" if hot else "prepared_launch"]
    try:
        DP.materialize(payload, cwd)
    except (ColabPoolError, DriveSyncError):
        return False
    if key:
        payload["public_key"] = key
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
    if not valid_delivery(receipt) or card.get("result_state") == "confirmed":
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


def _exchange_cancel(pid, name, card, receipts, jobs, now, grab, events):
    append = bool(card.get("append_cancel"))
    pending = card["append_cancel" if append else "cancel_prepare"]
    if (not pending["vm_launch_op_id"] or pending["vm_launch_op_id"] != card.get("vm_launch_op_id")
            or pending["instance_id"] != card.get("instance_id") or (not append and pending["lease_gen"] != card["lease_gen"]+1)):
        return False
    if any(r["state"] == "prepare_cancelled" and SR.matches(r, pending) for r in receipts):
        if append:
            card.pop("append_cancel")
            if not card.get("release_after_cancel") and not card.get("hold_after_cancel"):
                return True
        for key in ("hold_from", "reconcile_reason", "cancel_prepare"):
            card.pop(key, None)
        if card.pop("hold_after_cancel", False):
            freeze_card(card, "start_failed", "热卡连续启动失败，待核对环境")
        elif card.pop("release_after_cancel", False) and stop_kind(card) == "manual":
            _enter_releasing_in_tx(pid, colab_pool_owner(pid), name, card, grab, now,
                                   reason=card.pop("release_reason"), events=events if events is not None else [])
        else:
            card.pop("release_reason", None)
            card.update(state="warm_idle", idle_since=now)
            refresh_idle_agent(card, now)
        return True
    jobs.append(dict(pending, pool_id=pid, mode="auto", drive_stage="cancel_prepare", session_name=name,
                     previous_gen=pending["lease_gen"]-1, append_slot=append, shared_slot=append, endpoint=card.get("endpoint"),
                     origin_op_id=card.get("origin_op_id"), adopted=card.get("adopted"), attach_by=card.get("attach_by")))
    return False


def _revoke_delivery(conn, pid, card, hb, jobs):
    """只发撤权指令，不下发目录或可用于上传的计划。旧端停在原地。"""
    if card.get("recovery") and card["recovery"]["phase"] != "reconciling":
        return False
    if (not isolation_ready(hb, card)
            or card.get("state") != "reconcile_hold" or card.get("hold_from") != "result_unconfirmed"
            or card.get("compute_state") != "ended" or card.get("sync_mode") != "auto"
            or card.get("result_state") == "confirmed" or card.get("reset_release")
            or not card.get("execution_gen") or card.get("reset_gen") != card.get("lease_gen")
            or not all(card.get(k) for k in DRIVE_KEYS) or not card.get("submitted_by")):
        return False
    row = conn.execute("SELECT rc,meta_json FROM colab_attempts WHERE pool_id=? AND attempt_id=? AND instance_id=? "
                       "AND submitted_by=? AND project=?", (pid, card["attempt_id"], card["instance_id"],
                                                           card["submitted_by"], card["project"])).fetchone()
    if not row:
        return False
    meta = _json_loads_dict(row[1])
    if (meta.get("lease_gen") != card["execution_gen"] or meta.get("origin_job_id") != card["job_id"]
            or meta.get("origin_lease_id") != card["lease_id"]):
        return False
    job = {k: card.get(k) for k in DRIVE_KEYS + ("execution_gen", "session_name", "endpoint", "origin_op_id",
                                                "adopted", "attach_by", "shared_slot")}
    jobs.append(dict(job, pool_id=pid, mode="auto", drive_stage="revoke", rc=row[0]))
    changed = card.get("isolation_gen") != card["reset_gen"]
    card["isolation_gen"] = card["reset_gen"]
    return changed


def _settled(item, plan):
    if not plan or not SR.matches(item, plan) or plan.get("drive_stage") == "revoke":
        return True
    if item["state"] == "verified":
        return valid_delivery(item) and plan.get("verified") == delivery_proof(
            item["folder_id"], item["generation"], item["final_gen"])
    return plan.get("drive_stage") != ("cancel_prepare" if item["state"] == "prepare_cancelled" else "preparing")


def exchange(conn, pid, grab, hb, body, now, jobs, events=None, *, deferred=None, acknowledged=None):
    """跳过返回 None，完成则返回是否改动池状态。暂不能核对的尝试不视为撤销。"""
    if (not hb.get("sync_protocol") or grab.get("lease_frozen")
            or not hb.get("reconciled", True) or not hb.get("sessions_complete", True)):
        return None
    # 在写事务内复核，避免心跳入盘后新增的待核对任务或缺失卡被漏掉。
    if not _sessions_snapshot_trustworthy(hb.get("sessions_ok", True), hb.get("sessions") or [],
                                          ambiguous=bool(hb.get("sessions_ambiguous")), grab=grab,
                                          inflight=bool(hb.get("inflight_ops")))[0]:
        return None
    if deferred is None:
        deferred = set()
    if hb.get("drive_share_ready"):
        _owner_binding(conn, pid, body.get("owner_folder_id"), now)
        if hb.get("drive_public_ready"):
            from . import sharing
            if body.get("owner_folder_id") and sharing.shared_folder(conn, pid, colab_pool_owner(pid)) == body["owner_folder_id"]:
                sharing.bind_root(conn, pid, body.get("public_binding"), now)
    sync_ready = bool(hb.get("drive_sync_ready"))
    shares = DP.bindings(conn, pid) if sync_ready else None
    batch = SR.batch(body.get("sync_receipts"))
    receipts = [item for _, item in batch]
    changed = False
    for name, vm in grab["warm_cards"].items():
        if (vm.get("append_cancel") and is_pool_owned_session(name, grab, pool_id=pid)
                and not vm.get("missing_count") and not vm.get("identity_conflict")):
            changed |= _exchange_cancel(pid, name, vm, receipts, jobs, now, grab, events)
    for name, card in slot_items(grab):
        vm = grab["warm_cards"][name]
        if not is_pool_owned_session(name, grab, pool_id=pid) or vm.get("missing_count") or vm.get("identity_conflict"):
            for pending in (card, card.get("cancel_prepare"), vm.get("append_cancel")):
                if pending and pending.get("attempt_id"):
                    deferred.add(pending["attempt_id"])
            continue
        if card["state"] == "reconcile_hold" and card.get("hold_from") == "cancel_prepare":
            if card.get("cancel_prepare") and not card.get("identity_conflict"):
                changed |= _exchange_cancel(pid, name, card, receipts, jobs, now, grab, events)
            continue
        if card.get("drive_stage") == "expired":
            changed |= _revoke_delivery(conn, pid, card, hb, jobs)
            continue
        accept_only = bool(card.get("drive_verified") and card.get("drive_stage", "running") != "preparing")
        if not sync_ready and not accept_only:
            if card.get("sync_mode") == "auto" and card.get("attempt_id"):
                deferred.add(card["attempt_id"])
            continue
        if shares is None:
            shares = DP.bindings(conn, pid)
        job = _assignment(conn, pid, card, shares, now)
        if not job:
            continue
        if job.get("public") and not hb.get("drive_public_ready"):
            deferred.add(job["attempt_id"])
            continue
        if not sync_ready:
            jobs.append(job)
            continue
        for item in receipts:
            if not SR.matches(item, job):
                continue
            if job["drive_stage"] == "preparing" and item.get("state") == "invalid_input":
                card["prepare_failed"] = True
                changed = True
                break
            if job["drive_stage"] == "preparing" and item.get("state") == "ready":
                if not job.get("public") or item.get("public_key") == public_key(pid, job["public_binding"]):
                    if _prepared(card, grab, item, now, item["public_key"] if job.get("public") else None):
                        changed = True
                        break
                continue
            if job["drive_stage"] != "preparing" and item.get("state") == "verified":
                changed |= _verified(conn, card, item, now)
                job["verified"] = card.get("drive_verified", False)
        else:
            jobs.append(job)
    deferred.intersection_update(r["attempt_id"] for r in receipts)
    if acknowledged is not None:
        # 暂缓或仍在等待相应阶段的计划不能确认。已撤销的身份只结清本批原件。
        plans = {job["attempt_id"]: job for job in jobs}
        for index, item in batch:
            aid = item["attempt_id"]
            if aid not in deferred and _settled(item, plans.get(aid)):
                acknowledged.append(index)
    return changed


def cancel_preparation(conn, pid, card, now, *, stopped=False, vm=None):
    """尚未投递启动。结束本次预约，恢复物理实例原代次，不向上一单发 reset。"""
    from .attempts import _record_attempt_finish_in_tx
    msg = "启动前已取消" if stopped else "输入准备失败或超时，请检查授权、目录绑定与项目包"
    hot = card["state"] != "launching"
    if hot:
        aid = card["attempt_id"]
        # 撤权已误写重置代次时，先还原准备预约的代次。
        if card.get("reset_attempt_id") == aid and card.get("reset_gen") == card["lease_gen"]:
            card["lease_gen"] -= 1
            clear_reset(card)
        from .billing import record_compute_end
        record_compute_end(conn, aid, now, unexecuted=True)
        _record_attempt_finish_in_tx(conn, aid, status="killed" if stopped else "failed",
                                     rc=143 if stopped else 125, last_line=msg, now=now)

        mark_not_started(conn, card, now)
        rollback_prepare(card, vm=vm)
        if vm is not None:
            remove_cleaned_slot(vm, card)
            DB.colab_bump_gen(conn, pool_id=pid)
            return
    else:
        conn.execute("UPDATE colab_leases SET state='released', released_at=? WHERE lease_id=? AND state='active'",
                     (now, card["lease_id"]))
        conn.execute("""UPDATE colab_jobs SET status='failed', rc=125, last_line=?, end_ts=?, updated_at=?
                        WHERE job_id=? AND status='queued'""", (msg, now, now, card["job_id"]))
        for key in ("vm_launch_op_id", "vm_init_attempt_id", "lease_id", "lease_gen"):
            card.pop(key, None)
    DP.clear(card)
    for key in (*START_FIELDS, "pending_job", "launch_op_id", "launch_deadline"):
        card.pop(key, None)
    if not hot:
        rollback_instance(card)
        card["state"] = "warm_idle"
    card.update(job_id=None, attempt_id=None, idle_since=now, result_state="not_required",
                last_launch_error=msg, warm_agent_ready=False)
    DB.colab_bump_gen(conn, pool_id=pid)


def inspect_delivery(conn, pid, card, now, *, vm=None):
    if card.get("sync_mode") != "auto":
        return False
    if card.get("drive_stage") == "preparing":
        if card.get("prepare_failed") or not _assignment(conn, pid, card, DP.bindings(conn, pid), now):
            cancel_preparation(conn, pid, card, now, vm=vm)
            return True
    elif now >= delivery_deadline(card) and card.get("drive_stage") not in ("expired", "confirmed"):
        card["delivery_until"] = delivery_deadline(card)
        card["drive_stage"] = "expired"
        record_stage(conn, card, now)
        return True
    return False


def record_lost(conn, card, now):
    """移除热卡和结转该实例的计算、租约、交付共用调用方的事务。"""
    if isinstance(card, dict):
        settle_stopped_in_tx(conn, card.get("host_id"), card.get("instance_id"), now, removed=card)
