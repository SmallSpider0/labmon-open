"""托管单槽的保卡对账。仅心跳响应携带一次性授权，池内只记身份和进度。"""
from __future__ import annotations

import json
import secrets

from ..colab_vm_guard import RECOVERY_KEYS, RECOVERY_PROTOCOL, RECOVERY_TTL, RECOVERY_CANCEL_PROTOCOL
from . import card_lifecycle, dispatch_queue
from .card_lifecycle import cancelled, PROOF_TTL, original_identity, supports_cancel


def negotiated(peer):
    version = peer.get("recovery_protocol")
    return type(version) is int and version == RECOVERY_PROTOCOL and type(peer.get("guard_version")) is int and peer["guard_version"] == 1


def _same_attempt(conn, pid, card):
    """物理租约、执行代次和原提交者均由库内记录交叉验证。"""
    row = conn.execute("""
        SELECT a.meta_json, a.status, l.state, j.current_attempt_id, j.status
        FROM colab_attempts a JOIN colab_leases l ON l.pool_id=a.pool_id AND l.host_id=a.host_id
          AND l.instance_id=a.instance_id AND l.attempt_id=a.attempt_id
        JOIN colab_jobs j ON j.pool_id=a.pool_id AND j.job_id=a.job_id
          AND j.project=a.project AND j.submitted_by=a.submitted_by
        WHERE a.pool_id=? AND a.host_id=? AND a.instance_id=? AND a.attempt_id=? AND a.job_id=?
          AND a.project=? AND a.submitted_by=? AND l.lease_id=? AND l.project=a.project AND l.holder=a.submitted_by
          AND NOT EXISTS (SELECT 1 FROM colab_attempts b WHERE b.host_id=a.host_id
            AND b.attempt_id!=a.attempt_id AND b.status IN ('running','stopping'))
        """, (pid, card["host_id"], card["instance_id"], card["attempt_id"], card["job_id"],
              card["project"], card["submitted_by"], card["lease_id"])).fetchone()
    if not row:
        return False
    meta = json.loads(row[0])
    if meta.get("kill_release") or meta.get("lease_gen") != card["execution_gen"]:
        return False
    if row[1] == "stopping":
        return row[2:] == ("releasing", card["attempt_id"], "stopping")
    return row[1] in ("done", "failed", "killed") and row[2] == "released"


def candidate(conn, pid, card):
    if not card_lifecycle.recovery_candidate(card):
        return False
    if card["state"] == "warm_idle":
        progress = card["recovery"]
        return handoff_matches(card, progress) and _same_attempt(conn, pid, progress)
    if not all(card.get(k) for k in RECOVERY_KEYS):
        return False
    if not all(type(card[k]) is int and card[k] > 0 for k in ("execution_gen", "lease_gen", "reset_gen", "job_id")):
        return False
    if card.get("recovery") and not _match(card["recovery"], _identity(card)):
        return False
    return (card["lease_gen"] == card["reset_gen"] == card["execution_gen"] + 1
            and card.get("reset_attempt_id") == card["attempt_id"] and card.get("reset_lease_id") == card["lease_id"]
            and _same_attempt(conn, pid, card))


def _identity(card):
    return {k: card[k] for k in RECOVERY_KEYS}


def begin(card, now):
    if card.get("recovery") or card.get("cancel_release"):
        return False
    card["recovery"] = dict(_identity(card), recovery_op_id=secrets.token_hex(16), phase="probe_pending",
                            generation=1, requested_at=now, retry_at=now, retry_count=0)
    return True


def _match(proof, expected):
    return all(type(proof.get(k)) is type(v) and proof[k] == v for k, v in expected.items())


def _request(progress):
    return dict(_identity(progress), generation=progress["generation"], recovery_op_id=progress["recovery_op_id"])


def _probe_ready(proof, *, absent=True):
    return (negotiated(proof) and proof.get("agent_absent") is absent and proof.get("release_claimed") is False
            and proof.get("compute_state") == "ended" and proof.get("gpu_clear") is True
            and proof.get("terminal") is True and proof.get("single_slot") is True)


def _cancel(card, now, baseline):
    p = card["recovery"]
    if cancelled(p):
        return False
    phase = p["phase"]
    sent = p.pop("sent_at", None)
    until = now
    if sent is not None and phase != "probe_verified":
        ttl = PROOF_TTL if phase == "probe_pending" else RECOVERY_TTL
        until = max(now, sent + ttl, p["retry_at"])
    p.update(cancel_from=phase, phase="cancel_pending", cancelled_at=now, cancel_reason="member_revoked",
             cancel_after=until, generation=p["generation"] + 1, cancel_generation=p["generation"] + 1, provider_baseline=baseline, warned=False,
             retry_count=0, retry_at=max(until, now + dispatch_queue.CANCEL_PHASES[0][0]), diagnostic="waiting")
    for key in ("verified_at", "last_error_code"):
        p.pop(key, None)
    if not original_identity(card, p):
        p["last_error_code"] = "identity_conflict"
    return True


def cancel_for_member(grab, target_lower, now, baseline):
    revoked = []
    for card in grab["warm_cards"].values():
        p = card.get("recovery") or {}
        if str(p.get("submitted_by") or "").lower() == target_lower and _cancel(card, now, baseline):
            revoked.append(p)
    return revoked


def inspect_cancel_in_tx(conn, pid, grab, card, now, events, *, revoked_baseline=None):
    """旧池仅在正式成员确已缺失时补登记。超时只影响诊断和下一次核验。"""
    p = card.get("recovery") or card.get("cancel_release")
    if not p:
        return False
    before = p.copy()
    if not cancelled(p):
        if revoked_baseline is None:
            return False
        _cancel(card, now, revoked_baseline)
    if p["phase"] == "cancel_verified" and not card_lifecycle.fresh_cancel(p, now):
        _retry_cancel(p, now, "stale", immediate=True)
    for seconds, phase in dispatch_queue.CANCEL_PHASES:
        if now >= p["cancelled_at"] + seconds:
            p["diagnostic"] = phase
    if p.get("diagnostic") == "attention" and not p["warned"] and p["phase"] == "cancel_pending":
        p["warned"] = True
        events.append(dict(kind="grab", host=pid, msg="取消保卡重接已超过 10 分钟，原实例仍在计费"))
    return before != p


def _retry_cancel(p, now, code, *, immediate=False):
    count = p["retry_count"] + 1
    delay = 0 if immediate else min(300, 5 * 2 ** min(count, 6))
    if not p.get("release_confirmed"):
        p["generation"] += 1
    p.update(phase="cancel_pending", retry_count=count, last_error_code=code, retry_at=now + delay)
    for key in ("sent_at", "release_verified_at", "cancel_probe_id", "verified_generation"):
        p.pop(key, None)


def _retry(progress, now, code):
    if cancelled(progress):
        return
    count = progress["retry_count"] + 1
    progress.update(phase="probe_pending", generation=progress["generation"]+1, retry_count=count,
                    last_error_code=code, retry_at=now + min(300, 5 * 2**min(count, 6)))
    progress.pop("sent_at", None)


def _accept_probe(card, progress, receipt, now):
    if not _probe_ready(receipt):
        _retry(progress, now, "unverified")
        return
    card.update(recovery_protocol=RECOVERY_PROTOCOL)
    progress.update(phase="probe_verified", retry_at=now, verified_at=now)
    progress.pop("last_error_code", None)


def _advance(card, pid, progress, exchange, now):
    request = _request(progress)
    if cancelled(progress):
        return False
    if progress["phase"] == "probe_pending" and "sent_at" in progress and now < progress["retry_at"]:
        for receipt in exchange.receipts:
            if _match(receipt, request):
                exchange.acks.append(receipt["receipt_id"])
                _accept_probe(card, progress, receipt, now)
                return True
    if now < progress["retry_at"]:
        return False
    if progress["phase"] in ("agent_pending", "reconciling", "handoff_pending") or (
            progress["phase"] == "probe_pending" and "sent_at" in progress):
        _retry(progress, now, "timeout")
        return True
    return _assign(pid, progress, request, card, now, exchange)


def _assign(pid, progress, request, card, now, exchange):
    job = dict(request, pool_id=pid, phase=progress["phase"])
    for k in ("origin_op_id", "adopted", "attach_by"):
        if k in card:
            job[k] = card[k]
    if progress["phase"] == "probe_verified":
        if now - progress["verified_at"] > PROOF_TTL:
            _retry(progress, now, "stale")
            return True
        job.update(phase="agent_pending", **exchange.issue(pid, request, now))
        progress["phase"] = "agent_pending"
    progress.update(sent_at=now, retry_at=now + (RECOVERY_TTL if "recovery_token" in job else PROOF_TTL))
    exchange.jobs.append(job)
    return True


def _exclusive_attempt(conn, pid, card, p):
    if not original_identity(card, p) or not _same_attempt(conn, pid, p):
        return False
    return not conn.execute("""
        SELECT 1 FROM colab_leases WHERE (host_id=? OR instance_id=?) AND state IN ('active','releasing')
        AND lease_id!=? UNION ALL
        SELECT 1 FROM colab_attempts WHERE instance_id=? AND status IN ('running','stopping') AND attempt_id!=?
        """, (p["host_id"], p["instance_id"], p["lease_id"], p["instance_id"], p["attempt_id"])).fetchone()


def _delivery_allowed(conn, card, p, now):
    if any(card.get(k) for k in ("rescue_owner", "isolated_gen", "isolation_gen", "sync_revoked", "sync_failed", "result_held")):
        return False
    if card_lifecycle.slot_result_release_decision(card, now=now) != "allow" or card.get("drive_stage") == "expired":
        return False
    row = conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id=?", (p["attempt_id"],)).fetchone()
    meta = json.loads(row[0])
    mode = (meta.get("drive_plan") or {}).get("mode")
    if not mode or mode != p.get("vm_mode") or card.get("sync_mode", mode) != mode:
        return False
    return _matching_delivery(mode, card, p, meta)


def _matching_delivery(mode, card, p, meta):
    if mode == "off":
        return p.get("vm_result") == "not_required" and card.get("result_state") == "not_required"
    if p.get("vm_result") != "confirmed":
        return False
    if mode == "auto":
        if card.get("attempt_id"):
            return bool(card.get("drive_verified") and card.get("result_state") == "confirmed")
        result = meta.get("drive_result") or {}
        return result.get("state") == "confirmed" and bool(result.get("folder_id") and result.get("verified_at"))
    return mode == "legacy" and card.get("result_state") == "confirmed"


def _cancel_block(conn, pid, grab, card, p, now, status, environment):
    if not supports_cancel(status):
        return "provider_upgrade"
    if not _exclusive_attempt(conn, pid, card, p):
        return "identity_conflict"
    blocked = environment(pid, grab, card, p, now, status)
    if blocked:
        return blocked
    if any(card.get(k) for k in ("pending_job", "active_attempt_ids", "active_slots", "slot_states", "cancel_prepare", "append_cancel",
                                 "stop_requested", "manual_stop", "reset_release", "token_revoked", "revoked",
                                 "shared_slot", "local_busy", "identity_conflict", "missing_count", "release_claimed")):
        return "occupied"
    return None


def cancel_release_ready(conn, pid, grab, card, now, status, *, environment, releasing=False):
    """登记、视图和领取时都查原尝试。交付确认不得从已清空的热卡字段推断。"""
    p = card.get("cancel_release" if releasing else "recovery") or {}
    if not conn or not card_lifecycle.fresh_cancel(p, now):
        return False
    if releasing:
        if not p.get("release_confirmed") or card.get("release_kind") != "manual" or card.get("state") != "releasing":
            return False
    elif not card_lifecycle.cancel_projection(card, p["generation"], now):
        return False
    return not _cancel_block(conn, pid, grab, card, p, now, status, environment) and _delivery_allowed(conn, card, p, now)


def cancel_identity(p):
    return dict(_identity(p), generation=p["generation"], cancel_probe_id=p["cancel_probe_id"])


def _accept_cancel(conn, card, p, receipt, now):
    if not supports_cancel(receipt):
        _retry_cancel(p, now, "vm_upgrade")
        return
    p["recovery_cancel_protocol"] = RECOVERY_CANCEL_PROTOCOL
    if not _probe_ready(receipt) or receipt.get("isolated_gen") or receipt.get("result_held"):
        _retry_cancel(p, now, "unverified")
        return
    if receipt.get("sync_mode") not in ("off", "auto", "legacy") or receipt.get("result_state") not in (
            "not_required", "confirmed", "failed", "pending", "unknown"):
        _retry_cancel(p, now, "result_unconfirmed")
        return
    p.update(vm_result=receipt["result_state"], vm_mode=receipt["sync_mode"])
    if card.get("attempt_id"):
        card["compute_state"] = "ended"
    if not _delivery_allowed(conn, card, p, now):
        _retry_cancel(p, now, "result_unconfirmed")
        return
    p.update(phase="cancel_verified", release_verified_at=p["sent_at"], verified_generation=p["generation"],
             retry_at=p["sent_at"] + PROOF_TTL, retry_count=0)
    p.pop("last_error_code", None)


def _cancel_candidate(conn, pid, card):
    if card.get("cancel_release"):
        return card.get("state") == "releasing" and card.get("release_kind") == "manual"
    return candidate(conn, pid, card)


def _probe_cancel(conn, pid, grab, card, now, exchange, p):
    if p["phase"] == "cancel_verified" or now < p["cancel_after"]:
        return
    block = _cancel_block(conn, pid, grab, card, p, now, exchange.status, exchange.environment)
    if block or not _cancel_candidate(conn, pid, card):
        p["last_error_code"] = block or "identity_conflict"
        return
    if "sent_at" in p:
        if now >= p["retry_at"]:
            _retry_cancel(p, now, "timeout")
            return
        match = dict(_request(p), cancel_probe_id=p["cancel_probe_id"])
        for receipt in exchange.receipts:
            if _match(receipt, match):
                exchange.acks.append(receipt["receipt_id"])
                _accept_cancel(conn, card, p, receipt, now)
                break
    elif now >= p["retry_at"]:
        p.update(sent_at=now, retry_at=now + PROOF_TTL, cancel_probe_id=secrets.token_hex(16))
        job = dict(_request(p), phase="cancel_probe", pool_id=pid, cancel_probe_id=p["cancel_probe_id"],
                   recovery_cancel_protocol=RECOVERY_CANCEL_PROTOCOL)
        for key in ("origin_op_id", "adopted", "attach_by"):
            if key in card:
                job[key] = card[key]
        exchange.jobs.append(job)


class Exchange:
    """只存放本轮心跳的返回值，不挂到供给侧持久队列。"""
    def __init__(self, body, *, issue, eligible, index, statuses, inspect, environment):
        self.inspect, self.environment = inspect, environment
        self.issue, self.eligible, self.index = issue, eligible, index
        self.statuses = statuses
        self.enabled = negotiated(body)
        self.cancel_enabled = self.enabled and supports_cancel(body)
        items = body.get("recovery_receipts")
        self.receipts = [r for r in items[:64] if isinstance(r, dict) and isinstance(r.get("receipt_id"), str)
                         and len(r["receipt_id"]) <= 64] if isinstance(items, list) else []
        self.jobs: list[dict] = []
        self.acks: list[str] = []

    def reply(self):
        if not self.enabled:
            return {}
        return dict(recovery_protocol=RECOVERY_PROTOCOL, recovery_cancel_protocol=int(self.cancel_enabled), recovery_assignments=self.jobs, recovery_ack_ids=self.acks)

    def _ready(self, live, name, card):
        remote = live.get(name, {})
        return (self.enabled and bool(card.get("endpoint")) and remote.get("endpoint") == card["endpoint"]
                and str(remote.get("status", "")).upper() in self.statuses
                and all(not remote.get(k) or remote[k] == card.get(k) for k in ("instance_id", "host_id")))

    def apply(self, conn, pid, grab, hb, now, events=None):
        self.events = events if events is not None else []
        self.status = dict(hb, online=True, recovery_cancel_protocol=int(self.cancel_enabled))
        if hb.get("sessions_ambiguous") or not hb.get("sessions_complete") or hb.get("inflight_ops"):
            return False
        live = self.index(hb["sessions"], grab["warm_cards"])
        if live is None:
            return False
        changed = False
        for name, card in grab["warm_cards"].items():
            ready = self._ready(live, name, card)
            if bool(card.get("recovery_provider")) != ready:
                card["recovery_provider"] = ready
                changed = True
            if ready and (card.get("state") == "reconcile_hold" or card.get("recovery") or card.get("cancel_release")):
                changed |= self._visit(conn, pid, grab, card, now)
        return changed

    def _visit(self, conn, pid, grab, card, now):
        changed = self.inspect(conn, pid, grab, card, now, self.events)
        p = card.get("recovery") or card.get("cancel_release")
        if cancelled(p):
            before = p.copy()
            _probe_cancel(conn, pid, grab, card, now, self, p)
            return changed or before != p
        if not self.eligible(conn, pid, grab, card, now):
            return False
        begin(card, now)
        return _advance(card, pid, card["recovery"], self, now)


def accept(card, request, proof, now):
    """仅受限同步有权推进到核验态，探测与接管不能互作回执。"""
    progress = card.get("recovery") or {}
    if cancelled(progress) or progress.get("phase") not in ("agent_pending", "reconciling") or now >= progress["retry_at"]:
        return False
    if not _match(request, _request(progress)):
        return False
    if not _match(proof, request) or not _probe_ready(proof, absent=False):
        return False
    if proof.get("stage") not in (("exited", "cleaned") if progress["phase"] == "reconciling" else ("exited",)):
        return False
    progress["phase"] = "reconciling"
    if card["state"] == "warm_idle":
        return True
    card.update(compute_state="ended")
    if type(proof.get("isolation_protocol")) is int:
        card["isolation_protocol"] = proof["isolation_protocol"]
    return True


def cleanup_allowed(card, proof):
    """交付缺证只能等待同代撤权隔离，不能用收尾回执自证已经上传。"""
    result = proof.get("result_state")
    if card.get("sync_mode") == "auto":
        if result == "confirmed":
            return bool(card.get("drive_verified"))
        return result in ("pending", "failed") and card.get("isolation_gen") == card["reset_gen"]
    return result == "confirmed" or (result == "not_required" and card.get("sync_mode") == "off")


def cleaned(proof):
    return proof.get("stage") == "cleaned" and proof.get("guard_state") == "idle" and proof.get("warm_state") == "warm_idle"


def handoff_matches(card, request):
    """清理已撤去任务绑定，只能沿原物理租约和末次清理身份续接。"""
    return (card.get("state") == "warm_idle" and card.get("recovery_keep") and not card.get("attempt_id")
            and original_identity(card, request))


def awaiting_sync(card, request):
    progress = card.get("recovery") or {}
    return (not cancelled(progress) and progress.get("phase") == "handoff_pending" and handoff_matches(card, request)
            and _match(request, _request(progress)))


def await_handoff(card, now):
    # 和清理同事务提交。原授权到期后仍可按原身份换代探测，不重做结算。
    progress = card["recovery"]
    progress.update(phase="handoff_pending", handoff_generation=progress["generation"])
    card.update(recovery_keep=True, idle_since=now, warm_agent_ready=False)


def confirm_handoff(card, pl, now):
    """普通同步已匹配租约四元组。迟到的普通同步也可结束尚在退避的探测。"""
    progress = card["recovery"]
    if cancelled(progress) or not handoff_matches(card, progress) or pl.get("stale") or pl.get("drained") or pl.get("active_slots"):
        return False
    if not cleaned(pl) or pl.get("instance_id") != progress["instance_id"] or pl.get("keepalive_idle") is False:
        return False
    card.pop("recovery")
    card.update(idle_since=now, warm_agent_ready=True)
    return True
