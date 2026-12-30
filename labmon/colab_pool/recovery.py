"""托管单槽的保卡对账。仅心跳响应携带一次性授权，池内只记身份和进度。"""
from __future__ import annotations

import json
import secrets

from ..colab_vm_guard import RECOVERY_KEYS, RECOVERY_PROTOCOL
from . import card_lifecycle

RECOVERY_TTL = 180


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
    if card.get("recovery"):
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


def _retry(progress, now, code):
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
        if now - progress["verified_at"] > 90:
            _retry(progress, now, "stale")
            return True
        job.update(phase="agent_pending", **exchange.issue(pid, request, now))
        progress["phase"] = "agent_pending"
    progress.update(sent_at=now, retry_at=now + (RECOVERY_TTL if "recovery_token" in job else 90))
    exchange.jobs.append(job)
    return True


class Exchange:
    """只存放本轮心跳的返回值，不挂到供给侧持久队列。"""
    def __init__(self, body, *, issue, eligible, index, statuses):
        self.issue, self.eligible, self.index = issue, eligible, index
        self.statuses = statuses
        self.enabled = negotiated(body)
        items = body.get("recovery_receipts")
        self.receipts = [r for r in items[:64] if isinstance(r, dict) and isinstance(r.get("receipt_id"), str)
                         and len(r["receipt_id"]) <= 64] if isinstance(items, list) else []
        self.jobs: list[dict] = []
        self.acks: list[str] = []

    def reply(self):
        if not self.enabled:
            return {}
        return dict(recovery_protocol=RECOVERY_PROTOCOL, recovery_assignments=self.jobs, recovery_ack_ids=self.acks)

    def _ready(self, live, name, card):
        remote = live.get(name, {})
        return (self.enabled and bool(card.get("endpoint")) and remote.get("endpoint") == card["endpoint"]
                and str(remote.get("status", "")).upper() in self.statuses
                and all(not remote.get(k) or remote[k] == card.get(k) for k in ("instance_id", "host_id")))

    def apply(self, conn, pid, grab, hb, now):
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
            if ready and (card.get("state") == "reconcile_hold" or card.get("recovery")):
                changed |= self._visit(conn, pid, grab, card, now)
        return changed

    def _visit(self, conn, pid, grab, card, now):
        if not self.eligible(conn, pid, grab, card, now):
            return False
        begin(card, now)
        return _advance(card, pid, card["recovery"], self, now)


def accept(card, request, proof, now):
    """仅受限同步有权推进到核验态，探测与接管不能互作回执。"""
    progress = card.get("recovery") or {}
    if progress.get("phase") not in ("agent_pending", "reconciling") or now >= progress["retry_at"]:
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
    keys = ("host_id", "instance_id", "session_name", "vm_launch_op_id", "endpoint", "lease_id", "lease_gen", "project", "submitted_by")
    return (card.get("state") == "warm_idle" and card.get("recovery_keep") and not card.get("attempt_id")
            and card.get("cleaned_attempt_id") == request["attempt_id"]
            and _match(card, {k: request[k] for k in keys}))


def awaiting_sync(card, request):
    progress = card.get("recovery") or {}
    return (progress.get("phase") == "handoff_pending" and handoff_matches(card, request)
            and _match(request, _request(progress)))


def await_handoff(card, now):
    # 和清理同事务提交。原授权到期后仍可按原身份换代探测，不重做结算。
    card["recovery"]["phase"] = "handoff_pending"
    card.update(recovery_keep=True, idle_since=now, warm_agent_ready=False)


def confirm_handoff(card, pl, now):
    """普通同步已匹配租约四元组。迟到的普通同步也可结束尚在退避的探测。"""
    progress = card["recovery"]
    if not handoff_matches(card, progress) or pl.get("stale") or pl.get("drained") or pl.get("active_slots"):
        return False
    if not cleaned(pl) or pl.get("instance_id") != progress["instance_id"] or pl.get("keepalive_idle") is False:
        return False
    card.pop("recovery")
    card.update(idle_since=now, warm_agent_ready=True)
    return True
