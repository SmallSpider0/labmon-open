"""受限供给端心跳携带准备许可和交付回执。所有写入都沿用心跳的主节点事务。"""
from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass

from .. import store as DB
from .. import colab_sync_receipts as SR
from ..colab_drive_sync import DriveSyncError, public_key, delivery_proof, valid_delivery
from . import drive_plan as DP
from ..colab_vm_guard import DRIVE_KEYS, PREPARE_CANCEL_PROTOCOL
from ..colab_vm_isolation import cancel_proven
from .card_lifecycle import START_FIELDS
from ..state import load_json
from . import attempts, card_lifecycle, dispatch_queue, guard, model
from .guard import delivery_deadline, isolation_ready
from .attempts import settle_stopped_in_tx, record_stage, mark_not_started, rollback_prepare, clear_reset, _is_project_archived, _update_attempt_meta_in_tx
from .model import (rollback_instance, remove_cleaned_slot, slot_items, GRAB_LAUNCH_GRACE_S, ColabPoolError, _json_loads_dict, _queue_outbox_in_tx,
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
            if not guard._card_matches_pool_lease_identity(card, hid=host, iid=card["instance_id"], pl_aid=aid,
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

    if card.get("launch_cancel") or card.get("identity_conflict") or card_lifecycle.cancelled(card.get("recovery")) or not card.get("attempt_id"):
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
    card.pop("prepare_dispatched", None)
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


_REASONS = {
    **{code: error.message for code, error in SR.CANCEL_ERRORS.items()},
    "sync_unavailable": "供给端不支持撤销，等待实例确认",
    "provider_unverified": "等待供给端核对实例",
    "agent_unverified": "等待实例报告空闲",
    "attempt_unverified": "待核对原任务是否启动",
    "occupied": "仍有租约或任务",
    "protected": "待核对结果或停机状态",
    "release_pending": "等待停卡许可",
}


def cancel_message(progress):
    reason = _REASONS.get(progress.get("last_error_code"), "等待实例确认")
    if progress["phase"] == "attention":
        return "撤销准备超时，" + reason
    detail = SR.CANCEL_ERRORS.get(progress.get("last_error_code"))
    if not progress.get("proof") and (detail and detail.immediate or progress.get("last_error_code") == "sync_unavailable"):
        return "撤销准备受阻，" + reason
    if progress["phase"] == "verifying":
        return "正在复核撤销，" + reason
    if progress["phase"] == "blocked":
        return "撤销准备受阻，" + reason
    return "已撤销准备，" + reason if progress.get("proof") else "正在撤销输入准备"


def _phase(age, confirmed):
    phase = next((key for seconds, key in reversed(dispatch_queue.CANCEL_PHASES) if age >= seconds), "pending")
    return "cancelled" if confirmed and phase in ("pending", "verifying") else phase


def _pause_cancel(p, code, now):
    if p["cancel_mode"] != "probe_only":
        p["retry_at"] = now + SR.PROBE_DELAY
    p.update(cancel_mode="probe_only", cancel_block=code)
    return code


def _report_mode(p, remote, now):
    """通道瞬断不解除原写入限制。只读复核需命中本轮阻塞原因。"""
    code, count = remote["code"], remote["count"]
    step, cap = remote.get("last_step"), remote.get("capability")
    if step in SR.CANCEL_STEPS:
        p["last_step"] = step
    p["retry_count"] = max(p["retry_count"], count)
    if p["cancel_mode"] == "probe_only":
        if (remote.get("ready") is True and code == p["cancel_block"] and step == "guard_inspect"
                and cap in ("native", "legacy_generation") and now >= p["retry_at"]):
            p.update(cancel_mode="normal", cancel_block=None, retry_at=now)
            return None
        return p["cancel_block"] or code
    if cap in SR.CAPABILITIES:
        p.update(cancel_capability=cap, cancel_protocol={"native": 2, "legacy_generation": 1}.get(cap, 0))
    if SR.probe_only(code, count):
        return _pause_cancel(p, code, now)
    if now >= p["retry_at"]:
        p["retry_at"] = now + remote["delay"]
    return code


def _compat_decision(card, p, remote, code, now):
    """在看板写事务内签发单次授权。重复回报旧序号不消耗下一次。"""
    if p["cancel_capability"] != "legacy_generation":
        return code
    if p["cancel_mode"] != "compat" and code not in ("guard_legacy_blocked", "cancel_proof_missing"):
        return code
    if card.get("release_after_cancel"):
        return _pause_cancel(p, "guard_release_pending", now)
    if any(card.get(k) for k in ("append_cancel", "attempt_id", "slot_states", "stop_requested")):
        return _pause_cancel(p, "guard_compat_unsafe", now)
    if not remote or remote.get("capability") != "legacy_generation":
        return code
    if remote.get("last_step") not in ("guard_reserve", "guard_compat"):
        return code
    if p["compat_attempts"] >= SR.COMPAT_LIMIT:
        return _pause_cancel(p, "guard_compat_limit", now)
    p.update(cancel_mode="compat", compat_attempts=p["compat_attempts"]+1, retry_at=now, cancel_block=None)
    return code


def _cancel_plan(card, remote, now):
    p = card["cancel_progress"]
    code = p["cancel_block"] or p["last_error_code"]
    ticket = p["compat_attempts"] if p["cancel_mode"] == "compat" else 0
    if remote and remote.get("compat_ticket", 0) != ticket:
        remote = None
    if remote:
        code = _report_mode(p, remote, now)
    code = _compat_decision(card, p, remote, code, now)
    fields = dict(cancel_mode=p["cancel_mode"])
    if p["cancel_mode"] == "compat":
        fields.update(compat_ticket=p["compat_attempts"], previous_lease_id=card.get("lease_id"),
                      cleaned_attempt_id=card.get("cleaned_attempt_id"))
    elif p["cancel_mode"] == "probe_only":
        fields.update(cancel_block=p["cancel_block"] or code, cancel_capability=p["cancel_capability"],
                      probe_wait_s=min(SR.PROBE_DELAY, max(0, int(p["retry_at"]-now))))
    return fields, code if code in SR.CANCEL_ERRORS else None


def _observe(card, now, reason):
    progress = card["cancel_progress"]
    phase = _phase(now - progress["started_at"], progress["proof"])
    if reason != progress["last_error_code"]:
        progress.update(last_error_code=reason, last_progress_at=now)
    progress["phase"] = phase
    if card.get("hold_from") == "cancel_prepare":
        card["reconcile_reason"] = cancel_message(progress)


def _remote_errors(body):
    items = body.get("cancel_errors")
    for item in items[:SR.LIMIT] if isinstance(items, list) else ():
        if (isinstance(item, dict) and isinstance(item.get("code"), str) and item["code"] in SR.CANCEL_ERRORS
                and type(item.get("count")) is int and type(item.get("delay")) is int
                and type(item.get("compat_ticket", 0)) is int and type(item.get("lease_gen")) is int
                and 0 < item["count"] and 0 <= item["delay"] <= SR.PROBE_DELAY):
            yield item


def _identity_error(pid, grab, name, card, pending):
    if (not _cancel_owned(pid, grab, name, card) or not all(pending.get(k) for k in SR.DRIVE_KEYS)
            or any(card.get(k) != pending[k] for k in ("instance_id", "vm_launch_op_id"))):
        return "identity_mismatch"
    if card.get("append_cancel"):
        if card.get("lease_id") != pending["lease_id"]:
            return "identity_mismatch"
    elif (card.get("hold_from"), pending["lease_gen"]) != ("cancel_prepare", (card.get("lease_gen") or 0)+1):
        return "generation_changed"


def _cancel_owned(pid, grab, name, card):
    return (model.is_pool_owned_session(name, grab, pool_id=pid) and card.get("host_id")
            and not any(card.get(k) for k in ("missing_count", "identity_conflict", "orphan")))


def _unexecuted(conn, pid, card, pending):
    row = conn.execute(
        "SELECT meta_json FROM colab_attempts WHERE pool_id=? AND attempt_id=? AND host_id=? AND instance_id=? "
        "AND status IN ('failed','killed') AND end_ts=start_ts",
        (pid, pending["attempt_id"], card["host_id"], pending["instance_id"])).fetchone()
    meta = model._json_loads_dict(row[0]) if row else {}
    return (meta.get("origin_lease_id") == pending["lease_id"] and meta.get("origin_job_id") == pending["job_id"]
            and meta.get("lease_gen") == pending["lease_gen"] and (meta.get("drive_result") or {}).get("state") == "not_started")


def _current_report(rec, source):
    if not isinstance(rec, dict):
        return False
    return source is None or all(source.get(k) == rec.get(k) for k in ("instance_id", "pool_lease", "last_seen"))


def _agent_record(pid, card, now, source):
    from .. import agent, ephemeral
    hid, iid = card["host_id"], card["instance_id"]
    rec = load_json(ephemeral._file(hid), {})
    if not _current_report(rec, source):
        return {}
    seen = rec.get("last_seen", 0)
    if (rec.get("colab_pool") != pid or rec.get("instance_id") != iid or rec.get("host_id") != hid
            or seen <= max(card["cancel_progress"]["agent_last_seen_at_start"], card.get("channel_lost_at") or 0) or now-seen > agent.AGENT_STALE_S
            or guard._online_pool_agent_host(hid, iid, t=now) is None):
        return {}
    return rec


def _agent_proof(rec, pending):
    pl = rec.get("pool_lease") or {}
    return (not pl.get("stale") and pl.get("pool_id") == rec.get("colab_pool")
            and pl.get("instance_id") == pending["instance_id"] and pl.get("guard_version") == 1
            and cancel_proven(dict(pl, slots=pl.get("active_slots", [])), pending["vm_launch_op_id"],
                              pending["attempt_id"], pending["lease_gen"]))


def _idle_candidate(card, rec):
    idle = card_lifecycle.cancel_idle_projection(card)
    idle["warm_agent_ready"] = True
    pl = rec.get("pool_lease") or {}
    # 存量撤销卡曾丢失清理尝试号。只按本实例同租约同代清理回报补回，仍须通过空卡复核。
    if (not idle.get("cleaned_attempt_id") and idle.get("lease_id") and pl.get("stage") == "cleaned"
            and all(pl.get(k) == idle[k] for k in ("lease_id", "lease_gen"))):
        idle["cleaned_attempt_id"] = pl.get("attempt_id")
    return idle


def _finish_cancel(review, name, card, idle):
    release = card.get("release_after_cancel")
    if release:
        if model.stop_kind(card) != "manual":
            return "release_pending"
        reason = card.get("release_reason") or "准备期间取消并释卡"
        if not attempts._enter_releasing_in_tx(review.pid, model.colab_pool_owner(review.pid), name, idle,
                                               review.grab, review.now, reason=reason, events=review.events, manual=True):
            return "release_pending"
    elif card.get("hold_after_cancel") or idle.get("start_fail_count", 0) >= 3:
        guard.freeze_card(idle, "start_failed", "热卡连续启动失败，待核对环境")
    else:
        idle["idle_since"] = idle.get("idle_since") or review.now
    card.clear()
    card.update(idle)


@dataclass
class _CancelReview:
    conn: object
    pid: str
    grab: dict
    now: float
    events: list
    provider: dict
    live: dict
    occupied: set
    source: dict | None
    receipts: list
    jobs: list | None
    deferred: set | None
    errors: list

    def _provider_error(self, name, card):
        session = self.live.get(name)
        if not session or model.session_conflict(card, session) or self.provider.get("inflight_ops"):
            return "provider_unverified"
        base = card["cancel_progress"]["provider_baseline"]
        if model._has_provider_baseline(base) and not model._is_sample_after_provider_baseline(
                base, **model._norm_provider_baseline(self.provider)):
            return "provider_unverified"
        if session.get("local_busy") is not False or session.get("guard_state") != "idle":
            return "prepare_active"

    def _can_transition(self, card, idle):
        if card.get("state") == "warm_idle" and card.get("append_cancel"):
            return card_lifecycle.card_eligibility(idle, now=self.now).outcome == "releasable"
        return card_lifecycle.transition(card, "prepare_cancelled", now=self.now,
                                         evidence=dict(idle_verified=True, cancel_verified=True)).allowed

    def _settle(self, name, card, rec):
        if card.get("append_cancel") and card.get("attempt_id") and not card.get("release_after_cancel"):
            # 邻槽仍在，撤去追加门禁不改变整机状态或当前槽的租约。
            card.pop("append_cancel")
            card.pop("cancel_progress")
            return
        if error := self._provider_error(name, card):
            return error
        if self.occupied.intersection((card["host_id"], card["instance_id"])):
            return "occupied"
        idle = _idle_candidate(card, rec)
        if not rec or not guard._idle_hold_ready(idle, rec, self.live[name], self.provider, self.occupied, self.now, dispatch=False):
            return "agent_unverified"
        if not self._can_transition(card, idle):
            return "protected"
        return _finish_cancel(self, name, card, idle)

    def _exchange_cancel(self, name, card, pending):
        error = _identity_error(self.pid, self.grab, name, card, pending)
        if not error:
            error = self._verification_error(name, card, pending)
        if error:
            self._defer(pending)
            return error
        progress = card["cancel_progress"]
        rec = _agent_record(self.pid, card, self.now, self.source)
        if progress["proof"] != pending:
            if not self._confirmed(rec, pending):
                return self._resend(name, card, pending)
            progress.update(proof=dict(pending), acknowledged_at=self.now, last_progress_at=self.now)
        return self._settle(name, card, rec)

    def _defer(self, pending):
        if self.deferred is not None:
            self.deferred.add(pending.get("attempt_id"))

    def _verification_error(self, name, card, pending):
        session = self.live.get(name)
        if session and (model.session_conflict(card, session) or session.get("host_id") not in (None, card["host_id"])):
            return "identity_mismatch"
        if not _unexecuted(self.conn, self.pid, card, pending):
            return "attempt_unverified"

    def _confirmed(self, rec, pending):
        return _agent_proof(rec, pending) or any(
            r["state"] == "prepare_cancelled" and SR.matches(r, pending)
            and cancel_proven(r, pending["vm_launch_op_id"], pending["attempt_id"], pending["lease_gen"]) for r in self.receipts)

    def _plan(self, name, card, pending):
        remote = next((e for e in self.errors if e.get("attempt_id") == pending["attempt_id"]
                       and e.get("lease_gen") == pending["lease_gen"]), None)
        fields, code = _cancel_plan(card, remote, self.now)
        append = bool(card.get("append_cancel"))
        self.jobs.append(dict(pending, pool_id=self.pid, mode="auto", drive_stage="cancel_prepare", session_name=name,
                              previous_gen=pending["lease_gen"]-1, append_slot=append, shared_slot=append,
                              **fields, **{k: card.get(k) for k in ("endpoint", "origin_op_id", "adopted", "attach_by")}))
        return code

    def _resend(self, name, card, pending):
        if self.provider.get("sync_protocol") != 1 or self.provider.get("prepare_cancel_protocol") != PREPARE_CANCEL_PROTOCOL:
            self._defer(pending)
            return "sync_unavailable"
        code = self._plan(name, card, pending) if self.jobs is not None else card["cancel_progress"]["last_error_code"]
        for receipt in self.receipts:
            if receipt["state"] == "prepare_cancelled" and receipt["attempt_id"] == pending["attempt_id"]:
                self._defer(pending)
                if SR.matches(receipt, pending):
                    return "cancel_proof_missing"
                return "generation_changed" if receipt.get("lease_gen") != pending["lease_gen"] else "identity_mismatch"
        if code in SR.CANCEL_ERRORS:
            return code
        return None if self.live else "provider_unverified"

    def apply(self, name, card):
        pending = card_lifecycle.pending_cancel(card)
        before = dict(card, cancel_progress=dict(card.get("cancel_progress") or {}))
        if not card.get("cancel_progress"):
            card["cancel_progress"] = self._legacy_progress(card, pending)
        reason = self._exchange_cancel(name, card, pending)
        if "cancel_progress" in card:
            _observe(card, self.now, reason)
            self._warn_once(card["cancel_progress"])
        return before != card

    def _legacy_progress(self, card, pending):
        # 旧卡没有撤销起点。空闲可能早于预约数小时，按未执行回执的看板时间续算。
        row = self.conn.execute("SELECT meta_json FROM colab_attempts WHERE pool_id=? AND attempt_id=?",
                                (self.pid, pending.get("attempt_id"))).fetchone()
        meta = model._json_loads_dict(row[0]) if row else {}
        ts = (meta.get("drive_result") or {}).get("updated_at")
        return attempts.cancel_baseline(card, self.pid, ts if type(ts) in (float, int) and 0 < ts <= self.now else self.now)

    def _warn_once(self, progress):
        if progress["phase"] == "attention" and not progress["warned"]:
            progress["warned"] = True
            self.events.append(dict(kind="grab", host=self.pid, msg=cancel_message(progress)))


def _cancel_sessions(pid, grab, now, provider):
    from .. import agent
    status = agent.provider_status(pid, t=now, strict_read=True) if provider is None else dict(provider)
    status.setdefault("online", True)
    status.setdefault("pool_id", pid)
    live = model.reconciled_sessions(status, grab["warm_cards"])
    if status["pool_id"] != pid or model.session_changes_blocked(status, grab, pid) or not model.web_sample_ready(pid, grab, status):
        live = {}
    return status, live or {}


def reconcile_cancellations(conn, pid, grab, now, events, *, source=None, provider=None, receipts=(), jobs=None, deferred=None, body=None):
    """只在原写事务内调用。心跳、巡检和实例回报共用同一入口。"""
    candidates = [(name, c) for name, c in grab["warm_cards"].items()
                  if card_lifecycle.pending_cancel(c)
                  and (source is None or source.get("host_id") == c.get("host_id"))]
    if not candidates or grab.get("lease_frozen"):
        return False
    status, live = _cancel_sessions(pid, grab, now, provider)
    review = _CancelReview(conn, pid, grab, now, events if events is not None else [], status, live,
                           guard._occupied_identities(conn, pid), source, list(receipts), jobs,
                           deferred, list(_remote_errors(body or {})))
    changed = False
    for name, card in candidates:
        changed |= review.apply(name, card)
    return changed


def cancel_exchange_result(changed, conn, pid, grab, now, events, provider):
    """旧端不交换同步计划，仍核验实例证明，不能把跳过交换当作回执授权。"""
    if changed is None:
        return reconcile_cancellations(conn, pid, grab, now, events, provider=provider)
    return changed


def _can_revoke_delivery(conn, pid, card):
    from . import recovery
    p = card.get("recovery")
    if recovery.cancelled(p):
        return recovery.original_identity(card, p) and recovery.candidate(conn, pid, card)
    return not p or p["phase"] == "reconciling"


def _revoke_delivery(conn, pid, card, hb, jobs):
    """只发撤权指令，不下发目录或可用于上传的计划。旧端停在原地。"""
    if not _can_revoke_delivery(conn, pid, card):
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


def _cancel_identities(grab):
    # 同批可能既有旧回执又有正确回执，结转会移除卡上的原身份。
    rows = (card_lifecycle.pending_cancel(c) for c in grab["warm_cards"].values())
    return {row["attempt_id"]: row for row in rows if row and row.get("attempt_id")}


def _settled(item, plan, cancellations):
    if item["state"] == "prepare_cancelled":
        target = cancellations.get(item["attempt_id"])
        return not target or (not plan and SR.matches(item, target))
    if not plan or not SR.matches(item, plan) or plan.get("drive_stage") == "revoke":
        return True
    if item["state"] == "verified":
        return valid_delivery(item) and plan.get("verified") == delivery_proof(
            item["folder_id"], item["generation"], item["final_gen"])
    return plan.get("drive_stage") != "preparing"


def _withdraw_prepare(card, hb):
    """有过下发的计划先收回许可，再等下一份空闲采样。不能用派发前的采样证明写入已结束。"""
    intent = card.get("launch_cancel")
    if (not intent or card.get("drive_stage") != "preparing" or not card.get("prepare_dispatched", True)
            or "withdrawn" in intent):
        return False
    intent["withdrawn"] = model._norm_provider_baseline(hb)
    return True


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
    cancellations = _cancel_identities(grab)
    changed = reconcile_cancellations(conn, pid, grab, now, events, provider=hb, receipts=receipts,
                                     jobs=jobs, deferred=deferred, body=body)
    for name, card in slot_items(grab):
        vm = grab["warm_cards"][name]
        if not is_pool_owned_session(name, grab, pool_id=pid) or vm.get("missing_count") or vm.get("identity_conflict"):
            for pending in (card, card.get("cancel_prepare"), vm.get("append_cancel")):
                if pending and pending.get("attempt_id"):
                    deferred.add(pending["attempt_id"])
            continue
        changed |= _withdraw_prepare(card, hb)
        if card.get("hold_from") == "cancel_prepare":
            continue
        if card.get("drive_stage") == "expired" or card_lifecycle.cancelled(card.get("recovery")):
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
            if job["drive_stage"] == "preparing" and card.get("prepare_dispatched") is False:
                card["prepare_dispatched"] = True
                changed = True
            jobs.append(job)
    deferred.intersection_update(r["attempt_id"] for r in receipts)
    if acknowledged is not None:
        # 暂缓或仍在等待相应阶段的计划不能确认。已撤销的身份只结清本批原件。
        plans = {job["attempt_id"]: job for job in jobs}
        for index, item in batch:
            aid = item["attempt_id"]
            if aid not in deferred and _settled(item, plans.get(aid), cancellations):
                acknowledged.append(index)
    return changed


def _cancel_hot(conn, pid, card, vm, now, stopped, msg):
    from .attempts import _record_attempt_finish_in_tx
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
    rollback_prepare(card, vm=vm, pid=pid, now=now)


def cancel_preparation(conn, pid, card, now, *, stopped=False, vm=None, requeue=False):
    """尚未投递启动。结束本次预约，恢复物理实例原代次，不向上一单发 reset。"""
    msg = "启动前已取消" if stopped else "输入准备失败或超时，请检查授权、目录绑定与项目包"
    hot = card["state"] != "launching"
    if hot:
        _cancel_hot(conn, pid, card, vm, now, stopped, msg)
        if vm is not None and vm is not card:
            remove_cleaned_slot(vm, card)
            DB.colab_bump_gen(conn, pool_id=pid)
            return
    else:
        conn.execute("UPDATE colab_leases SET state='released', released_at=? WHERE lease_id=? AND state='active'",
                     (now, card["lease_id"]))
        if requeue:
            msg = "项目已暂停，已撤销启动预约"
            card["idle_since"] = card.get("first_idle_at") or card.get("created_at") or now
        else:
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
    card.update(job_id=None, attempt_id=None, idle_since=card.get("idle_since") or now, result_state="not_required",
                last_launch_error=msg, warm_agent_ready=False)
    DB.colab_bump_gen(conn, pool_id=pid)


def inspect_delivery(conn, pid, card, now, *, vm=None):
    if card.get("launch_cancel") or card.get("sync_mode") != "auto":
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


def record_lost(conn, card, now, *, grab=None, pid=None):
    """移除热卡和结转该实例的计算、租约、交付共用调用方的事务。"""
    if isinstance(card, dict):
        if card.get("launch_cancel"):
            from . import reservations
            from .model import _queue_cancel_in_tx
            if not (grab and reservations.finish(conn, pid, card, now, lost=True)):
                raise ColabPoolError(409, "撤单身份已变化，保留隔离")
            _queue_cancel_in_tx(grab, card["launch_op_id"])
        settle_stopped_in_tx(conn, card.get("host_id"), card.get("instance_id"), now, removed=card)
