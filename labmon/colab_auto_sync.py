"""供给端租约同步执行器。心跳只交换元数据，文件经独立 VM 同步进程直连 Drive。"""
from __future__ import annotations

import concurrent.futures
import hashlib
import random
import re
import threading

from . import colab_cli as CC, colab_drive as CD, colab_drive_sync as DS, colab_relay as CR
from .colab_vm_guard import DRIVE_KEYS, IDENTITY
from .colab_vm_isolation import cancel_proven
from . import colab_sync_receipts as SR, util
from .colab_pool.model import session_index


UPDATE_DEFER_S = 120.0
UPDATE_DEFER_MAX_FAILS = 3
_FINISHING_STAGES = frozenset(("preparing", "cancel_prepare", "pushing_ckpt", "finalizing", "pushing_out"))
_VERIFY_SKIP_REASONS = frozenset(("final_ok_false", "verify_mismatch", "invalid_delivery",
                                  "unreconciled", "provider_stopping", "grant_missing", "deadline_expired",
                                  "grant_replaced", "grant_changed"))


def _guard_failure(exc, step):
    if isinstance(exc, CR.ProbeError):
        kind = exc.kind
        if kind in ("stop_identity", "stop_endpoint", "stop_missing"):
            return "identity_mismatch"
        return {"timeout": "guard_timeout", "auth": "guard_auth_error", "stop_changed": "generation_changed",
                "stop_guard_version": "guard_protocol_unknown", "guard_reply_invalid": "guard_reply_invalid",
                "guard_request_invalid": "guard_request_invalid", "guard_state_unknown": "guard_state_unknown"
                }.get(kind, "guard_transport_error")
    if isinstance(exc, TimeoutError):
        return "session_lock_busy" if step == "guard_lock" else "guard_timeout"
    if isinstance(exc, OSError):
        return "guard_transport_error"
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return "guard_request_invalid"
    return "remote_error"


def _proven(job, reply):
    return cancel_proven(reply, job["vm_launch_op_id"], job["attempt_id"], job["lease_gen"])


def _failure_reason(exc):
    """只有明确的交付故障才回报，控制通道和本地锁异常只退避。"""
    if isinstance(exc, CD.DriveAuthError):
        if exc.code in ("network", "rate_limit"):
            return None
        return "missing_target" if exc.code == "binding_conflict" else "drive_auth_expired"
    if not isinstance(exc, DS.DriveSyncError) or exc.retryable or exc.kind == "busy":
        return None
    if exc.kind == "binding_conflict":
        return "missing_target"
    if exc.kind in ("auth", "permission_conflict") or exc.status == 403:
        return "drive_auth_expired"
    return "result_unconfirmed"


_ASSIGNMENT = (*IDENTITY, "pool_id", "session_name", "vm_launch_op_id", "binding_id", "binding_generation",
               "folder_id", "relative_dir", "job_id", "submitted_by", "project", "endpoint",
               "public", "public_binding", "public_generation")


def _same_assignment(current, job):
    return current is not None and all(current.get(k) == job.get(k) for k in _ASSIGNMENT)


def _pending(receipt, job):
    if not job or job.get("drive_stage") in ("expired", "confirmed", "revoke"):
        return False
    if not SR.matches(receipt, job):
        return False
    if receipt["state"] == "prepare_cancelled" and not _proven(job, receipt):
        return False
    if receipt["state"] == "ready" and job.get("public"):
        if receipt.get("public_key") != DS.public_key(job["pool_id"], job["public_binding"]):
            return False
    if receipt["state"] == "verified":
        return (job["drive_stage"] not in ("preparing", "cancel_prepare")
                and _same_assignment(receipt.get("assignment"), job) and DS.valid_delivery(receipt))
    return job["drive_stage"] == ("cancel_prepare" if receipt["state"] == "prepare_cancelled" else "preparing")


def _saved_receipt(local, job):
    receipt = ((local.get("slot_receipts") or {}).get(job["attempt_id"]) if job.get("shared_slot")
               else local.get("sync_receipt"))
    return receipt if receipt and _pending(receipt, job) else None


def _same_grant(current, job):
    """普通续期沿用授权，撤销、暂停或切换准备阶段后不再沿用。"""
    return (_same_assignment(current, job)
            and all(current.get(k) == job.get(k) for k in ("cancel_mode", "compat_ticket", "release_after_cancel",
                                                          "previous_lease_id", "cleaned_attempt_id", "cancel_block"))
            and (current["drive_stage"] == "revoke") == (job["drive_stage"] == "revoke")
            and (current["drive_stage"] == "cancel_prepare") == (job["drive_stage"] == "cancel_prepare")
            and (current["drive_stage"] == "preparing") == (job["drive_stage"] == "preparing"))


def _wire_receipt(receipt):
    return {k: v for k, v in receipt.items() if k != "assignment"}


def _same_stage(current, job):
    return (_same_assignment(current, job) and current.get("_grant") is job.get("_grant")
            and all(current.get(k) == job.get(k) for k in ("verified", "drive_stage")))


def _sync_key(job):
    name = job["session_name"]
    return (name, job["attempt_id"]) if job.get("shared_slot") else name


def error_summary(exc):
    kind = getattr(exc, "kind", getattr(exc, "code", "other"))
    if kind not in ("timeout", "network", "auth", "busy", "manifest", "binding_conflict", "conflict",
                    "io", "fence", "permission_conflict", "seqlock", "rate_limit", "transient", "limited", "kernel_blocked"):
        kind = "other"
    cls = type(exc).__name__
    if cls not in ("DriveSyncError", "DriveAuthError", "ProbeError", "TimeoutError", "OSError", "ValueError"):
        cls = "Exception"
    return f"error={cls} kind={kind}"


class _SyncLog:
    """只接受本地步骤名。会话名、池名和远端返回的错误码都不直接写入日志。"""

    def __init__(self, job, attempt):
        def tag(key):
            return hashlib.sha256(job[key].encode()).hexdigest()[:8]

        self.prefix = f"Drive pool={tag('pool_id')} session={tag('session_name')} attempt={attempt}"
        self.start = util.monotonic()
        self.stage = {"preparing": "prepare", "cancel_prepare": "cancel_prepare", "revoke": "revoke",
                      "running": "push_ckpt"}.get(job["drive_stage"], "push_out")
        self.step = "guard_lock"

    def __call__(self, step, exc=None, reason=None):
        from .colab_host import _host_log
        if step not in (*SR.CANCEL_STEPS, "guard_progress", "guard_verify",
                        "guard_accept", "guard_fail", "writer", "auth", "upload", "exec", "cleanup",
                        "report", "transfer_done", "verify_skip", "verified", "done"):
            step = "other"
        if step != "cleanup":
            self.step = step
        elapsed = util.monotonic() - self.start
        detail = ""
        if exc is not None:
            detail = " " + error_summary(exc)
        if reason in _VERIFY_SKIP_REASONS:
            detail += f" reason={reason}"
        _host_log(f"{self.prefix} stage={self.stage} step={step} elapsed_s={elapsed:.2f}{detail}")


class AutoSync:
    def __init__(self, host):
        self.host = host
        self.lock = threading.Lock()
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="colab-sync")
        self.active = set()
        self.current = {}
        self.rotation = SR.Rotation()
        self.error_rotation = SR.Rotation()
        self.retry = {}
        self._finishing_since = {}
        self.writers = [threading.Lock() for _ in range(64)]

    def _is_finishing_locked(self, key, job, local, now):
        saved = _saved_receipt(local.get(job["session_name"], {}), job)
        stage = job.get("drive_stage")
        count = self.retry.get(key, (0, 0))[0]
        state_tag = None
        if saved is not None:
            state = saved.get("state")
            if state == "verified" and count < UPDATE_DEFER_MAX_FAILS:
                state_tag = "verified"
            elif state in ("ready", "prepare_cancelled"):
                state_tag = state
        elif stage in _FINISHING_STAGES and count < UPDATE_DEFER_MAX_FAILS:
            # 需要 Drive 的过渡态在 runtime 缺失时不阻断热更新，避免体检退避饿死升级。
            if stage == "cancel_prepare" or self.host.sharing.runtime is not None:
                state_tag = stage
        if state_tag is None:
            self._finishing_since.pop(key, None)
            return False
        prev = self._finishing_since.get(key)
        if prev is None or prev[0] != state_tag:
            self._finishing_since[key] = (state_tag, now)
            return True
        return (now - prev[1]) < UPDATE_DEFER_S

    def _has_pending_work_locked(self, now=None):
        if self.active:
            return True
        if not self.current:
            self._finishing_since.clear()
            return False
        now = util.monotonic() if now is None else now
        local = self.host.state.managed_sessions()
        for k in [k for k in self._finishing_since if k not in self.current]:
            self._finishing_since.pop(k, None)
        busy = False
        for key, job in self.current.items():
            if self._is_finishing_locked(key, job, local, now):
                busy = True
        return busy

    def has_pending_work(self, *, locked=False, now=None):
        if locked:
            return self._has_pending_work_locked(now=now)
        with self.lock:
            return self._has_pending_work_locked(now=now)

    def _active_on(self, name):
        return any((key[0] if isinstance(key, tuple) else key) == name for key in self.active)

    def blocks_launch_check(self, name):
        """仅已完成输入准备、等看板收回执的计划不再占用实例。"""
        with self.lock:
            if self._active_on(name):
                return True
            if not self.current:
                return False
            local = self.host.state.managed_sessions().get(name, {})
            return any(job.get("drive_stage") != "preparing" or not _saved_receipt(local, job)
                       for job in self.current.values() if job.get("session_name") == name)

    def blocks_delivery_check(self, name):
        # 单槽接管整机；共享槽在同步执行或短时收尾确认期间跳过交付巡检，保留并发 legacy 槽抢救能力。
        with self.lock:
            if name in self.current or self._active_on(name):
                return True
            shared = [(key, job) for key, job in self.current.items() if isinstance(key, tuple) and key[0] == name]
            if not shared:
                return False
            now = util.monotonic()
            local = self.host.state.managed_sessions()
            return any(self._is_finishing_locked(key, job, local, now) for key, job in shared)

    def has_slot(self, name, aid):
        with self.lock:
            return name in self.current or (name, aid) in self.current

    def receipts(self):
        with self.lock:
            return [_wire_receipt(r) for r in self.rotation.take(self.host.state.managed_sessions(), self.current)]

    def _consume_receipts(self, local, plans, sent, deferred):
        """只清本轮已上报、已结清或撤销的回执。传输授权另按本地会话复核。"""
        def keep(receipt, key):
            return (receipt["attempt_id"] in deferred or (sent is not None and _wire_receipt(receipt) not in sent)
                    or _pending(receipt, plans.get(key)))

        for name, here in local.items():
            slots = here.get("slot_receipts") or {}
            pending = {aid: r for aid, r in slots.items() if keep(r, (name, aid))}
            updates = {}
            plan = plans.get(name) or {}
            hold = plan.get("attempt_id") if plan.get("drive_stage") == "cancel_prepare" else None
            if here.get("cancel_hold") != hold and here.get("cancel_hold") not in deferred:
                updates["cancel_hold"] = hold
            if pending != slots:
                updates["slot_receipts"] = pending
            if here.get("sync_receipt") and not keep(here["sync_receipt"], name):
                updates["sync_receipt"] = None
            if updates:
                self.host.state.note_managed_session(name, updates)

    @staticmethod
    def _paused(job, deferred):
        # 错代回执不能消费。看板仍明确下发本代撤销时，按本机身份复核后重试。
        return (job.get("mode") != "auto" or job.get("drive_stage") in ("expired", "confirmed")
                or (job.get("attempt_id") in deferred and job.get("drive_stage") != "cancel_prepare"))

    def _allowed_jobs(self, jobs, sessions, deferred):
        """本地会话身份只决定能否执行，不能用于推断看板已消费回执。"""
        host = self.host
        local = host.state.managed_sessions()
        cards = {**{job["session_name"]: job for job in jobs if job.get("pool_id") == host.pool_id}, **host._session_cards()}
        indexed = session_index(sessions, cards) or {}
        allowed = {}
        for job in jobs:
            name = job["session_name"]
            here = local.get(name, {})
            endpoint = here.get("endpoint") or job.get("endpoint")
            if self._paused(job, deferred):
                continue
            cold = job["drive_stage"] == "preparing" and "previous_gen" not in job
            if (not host._is_owned_locally(name, job, cold) or not endpoint or endpoint != indexed.get(name, {}).get("endpoint")
                    or not job.get("vm_launch_op_id") or job.get("pool_id") != host.pool_id):
                continue
            if not cold and (here.get("launch_op_id") != job["vm_launch_op_id"] or here.get("instance_id") != job["instance_id"]):
                continue
            if indexed[name].get("name") == "?":
                host._remember_endpoint(name, endpoint, cards)
            allowed[_sync_key(job)] = dict(job, deadline=util.monotonic()+job.get("remaining_s", 1800))
        return allowed

    def reconcile(self, jobs, sessions, *, sent=None, deferred=()):
        """None 暂停授权并保留回执，已确认的列表才可结清旧计划。"""
        host = self.host
        allowed = self._allowed_jobs(jobs, sessions, deferred) if jobs and host.reconciled else {}
        with self.lock:
            if jobs is None or not host.reconciled:
                self.current = {}
                self.retry.clear()
                self._finishing_since.clear()
                return
            for key, job in allowed.items():
                previous = self.current.get(key)
                job["_grant"] = previous.get("_grant") if _same_grant(previous, job) else object()
            self.retry = {name: value for name, value in self.retry.items()
                          if name in allowed and _same_stage(self.current.get(name), allowed[name])}
            self._finishing_since = {name: value for name, value in self._finishing_since.items() if name in allowed}
            self.current = allowed
            # 与上传落盘串行，避免旧快照覆盖刚写入的邻槽回执。
            local = host.state.managed_sessions()
            self._consume_receipts(local, {_sync_key(job): job for job in jobs}, sent, deferred)
            for name, job in sorted(allowed.items(), key=lambda pair: pair[1]["drive_stage"] == "running"):
                pending = _saved_receipt(local.get(job["session_name"], {}), job)
                if pending and (job["drive_stage"] in ("preparing", "cancel_prepare") or
                                pending["state"] == "verified" and job.get("verified") != self.proof(pending)):
                    continue
                accept_only = bool(pending and pending["state"] == "verified" and job.get("verified") == self.proof(pending))
                board_verified = bool(job.get("verified") and job["drive_stage"] != "preparing")
                # 重启首检期间尚无可执行传输的客户端；纯收尾确认不访问 Drive，允许直接执行 guard_accept。
                if (host.sharing.runtime is None and job["drive_stage"] not in ("cancel_prepare", "revoke")
                        and not accept_only and not board_verified):
                    continue
                if job.get("probe_wait_s") or name in self.active or util.monotonic() < self.retry.get(name, (0, 0))[1]:
                    continue
                self.active.add(name)
                self.pool.submit(self._work, name, job)

    @staticmethod
    def proof(receipt):
        return DS.delivery_proof(receipt["folder_id"], receipt["generation"], receipt["final_gen"])

    def _authorization_failure(self, job):
        current = self.current.get(_sync_key(job))
        if not self.host.reconciled:
            return "unreconciled"
        if self.host.stop_ev.is_set():
            return "provider_stopping"
        if current is None:
            return "grant_missing"
        if not util.monotonic() < min(current["deadline"], job["deadline"]):
            return "deadline_expired"
        if current.get("_grant") is not job.get("_grant"):
            return "grant_replaced"
        if not _same_grant(current, job):
            return "grant_changed"
        return None

    def _authorized(self, job, log=None):
        reason = self._authorization_failure(job)
        if reason and log:
            log("verify_skip", reason=reason)
        return reason is None

    def _work(self, key, job):
        name = job["session_name"]
        failed = "grant_changed"
        retry_at = 0.0
        log = _SyncLog(job, self.retry.get(key, (0, 0))[0] + 1)
        try:
            log("guard_lock")
            with CC.session_guard(self.host.colab_config, name, deadline=min(job["deadline"], util.monotonic()+10)):
                if self._authorized(job):
                    failed = self.step(job, log)
        except Exception as exc:
            log(log.step, exc)
            failed = _guard_failure(exc, log.step)
            if isinstance(exc, CR.ProbeError):
                retry_at = exc.next_retry_at
            reason = _failure_reason(exc)
            if not reason or not self._authorized(job):
                return
            if job["drive_stage"] == "preparing":
                if isinstance(exc, DS.DriveSyncError) and exc.kind in ("manifest", "binding_conflict", "conflict", "io", "fence"):
                    self._receipt(job, "invalid_input")
            elif job["drive_stage"] not in ("cancel_prepare", "revoke"):
                try:
                    with CC.session_guard(self.host.colab_config, name, deadline=min(job["deadline"], util.monotonic()+10)):
                        if not self._authorized(job) or not _same_stage(self.current.get(key), job):
                            return
                        log("guard_fail")
                        self.host._vm_status(name, self._identity(job), deadline=job["deadline"],
                                             drive_action="failed", guard_reason=reason)
                except Exception as report_error:
                    log("guard_fail", report_error)
        finally:
            self._record_retry(key, job, failed, log.step, retry_at)

    def _record_retry(self, key, job, failed, step, retry_at=0):
        with self.lock:
            self.active.discard(key)
            if not _same_stage(self.current.get(key), job):
                self.retry.pop(key, None)
                return
            count = self.retry.get(key, (0, 0))[0]+1 if failed else 0
            delay = (5, 15, 30, 60, 120)[min(count, 5)-1]*random.uniform(.9, 1.1) if count else 30
            if job["drive_stage"] == "cancel_prepare" and (SR.probe_only(failed, count) or job.get("cancel_mode") == "probe_only"):
                delay = SR.PROBE_DELAY
            delay = max(delay, retry_at - util.now())
            self.retry[key] = count, util.monotonic() + delay, failed, step, job.get("_capability"), job.get("_ready")

    @staticmethod
    def _identity(job):
        return dict(job, launch_op_id=job["vm_launch_op_id"])

    def _receipt(self, job, state, *, log=None, **fields):
        info = {k: job[k] for k in DRIVE_KEYS}
        if state != "prepare_cancelled":
            info.update({k: job[k] for k in SR.BINDING if k in job})
        receipt = dict(info, state=state, **fields)
        name = job["session_name"]
        with self.lock:
            if not self._authorized(job, log):
                return False
            if state == "verified":
                # 计划绑定的成员根与产物目录是两个不同的 folder_id。前者只留在本地。
                receipt["assignment"] = {k: job.get(k) for k in _ASSIGNMENT}
            if job.get("shared_slot"):
                saved = dict(self.host.state.managed_sessions().get(name, {}).get("slot_receipts") or {})
                saved[job["attempt_id"]] = receipt
                self.host.state.note_managed_session(name, dict(slot_receipts=saved))
            else:
                self.host.state.note_managed_session(name, dict(sync_receipt=receipt))
        return True

    @staticmethod
    def _matches_vm(job, status):
        return (not status.get("release_claimed") and status.get("sync_mode") == "auto"
                and all(job[k] == status.get(k) for k in (*IDENTITY, "submitted_by", "project", "vm_launch_op_id")))

    def _save_output(self, job, result, probe, log=None):
        if result.get("final_ok") is not True:
            if log:
                log("verify_skip", reason="final_ok_false")
            return
        if not self._authorized(job, log):
            return
        if not (result.get("marker") == "SYNC_OUT_OK" and result.get("stage") == "ok"
                and result.get("run_id") == job["instance_id"] and result.get("member_folder_id") == job["folder_id"]
                and all(result.get(k) == job[k] for k in ("attempt_id", "lease_id", "lease_gen", "vm_launch_op_id", "job_id"))
                and DS.valid_delivery(result)):
            fresh = probe(self._identity(job), "guard_verify", inspect_drive=True)
            receipt = fresh.get("receipt") or {}
            if (not self._matches_vm(job, fresh) or fresh.get("compute_state") != "ended"
                    or receipt.get("job_id") != job["job_id"]
                    or any(receipt.get(k) != result.get(k) for k in ("folder_id", "generation"))):
                if log:
                    log("verify_skip", reason="verify_mismatch")
                return
            result = dict(receipt, final_gen=fresh.get("final_gen"))
            if not DS.valid_delivery(result):
                if log:
                    log("verify_skip", reason="invalid_delivery")
                return
        saved = self._receipt(job, "verified", log=log, **{k: result[k] for k in ("final_gen", "folder_id", "generation")})
        if saved and log:
            log("verified")

    def _discard_rejected(self, job, proof):
        name = job["session_name"]
        with self.lock:
            current = self.current.get(_sync_key(job))
            if not self._authorized(job) or current.get("verified") != proof:
                return
            local = self.host.state.managed_sessions().get(name, {})
            saved = _saved_receipt(local, current)
            if not saved or saved["state"] != "verified" or self.proof(saved) != proof:
                return
            if job.get("shared_slot"):
                slots = dict(local["slot_receipts"])
                del slots[job["attempt_id"]]
                self.host.state.note_managed_session(name, dict(slot_receipts=slots))
            else:
                self.host.state.note_managed_session(name, dict(sync_receipt=None))

    def cancel_errors(self):
        """只回传原尝试、代次和短码，禁止回传异常原文。"""
        with self.lock:
            pending = {}
            for key, job in self.current.items():
                retry = self.retry.get(key)
                if job["drive_stage"] != "cancel_prepare" or not retry or len(retry) < 3 or retry[2] not in SR.CANCEL_ERRORS:
                    continue
                item = dict(attempt_id=job["attempt_id"], lease_gen=job["lease_gen"], code=retry[2],
                            count=retry[0], delay=max(0, min(300, int(retry[1]-util.monotonic()))))
                if len(retry) >= 6:
                    item.update(last_step=retry[3], capability=retry[4], ready=retry[5] is True,
                                compat_ticket=job.get("compat_ticket", 0))
                pending[key] = item
            return self.error_rotation.rotate(pending, {})

    @staticmethod
    def _reservation_error(job, prev, control, cancel):
        if job.get("append_slot"):
            if prev.get("lease_id") != job["lease_id"]:
                return "identity_mismatch"
            if not cancel and prev.get("guard_state") != "active":
                return "prepare_active"
            control["append_slot"] = True
        elif prev.get("lease_gen") != job["previous_gen"]:
            return "generation_changed"
        elif prev.get("guard_state") != "idle":
            return "prepare_active"

    def _reserve(self, job, local, vm_status):
        prev = vm_status(local, "guard_inspect")
        if job.get("public") and prev.get("drive_public_protocol") != 1:
            raise DS.DriveSyncError("热卡需更新公共资源协议", kind="conflict")
        control = dict(prepare=job["attempt_id"])
        if job.get("public"):
            control["public_prepare_s"] = DS.PUBLIC_PREPARE_S
        if error := self._reservation_error(job, prev, control, False):
            return error
        if not self._authorized(job):
            return "grant_changed"
        ack = vm_status(dict(local, **prev), "guard_reserve", next_gen=job["lease_gen"], **control)
        if not ack.get("accepted"):
            return "guard_rejected"

    def _save_cancel(self, job, reply, log):
        if not _proven(job, reply):
            return "cancel_proof_missing"
        if log:
            log("receipt")
        try:
            saved = self._receipt(job, "prepare_cancelled", cancel_guard=reply["cancel_guard"])
        except (OSError, ValueError, TypeError):
            return "receipt_store_failed"
        if not saved:
            return "receipt_store_failed" if self._authorized(job) else "grant_changed"
        if log:
            log("done")

    def _compat_control(self, job, local, prev, control):
        ticket = job["compat_ticket"]
        if (type(ticket) is not int or not 1 <= ticket <= SR.COMPAT_LIMIT or job.get("append_slot")
                or job.get("release_after_cancel") or job["_capability"] != "legacy_generation"):
            return "guard_compat_unsafe"
        if (prev.get("slots") or prev.get("stop_requested") or prev.get("cleaned") is not True
                or prev.get("compute_state") != "ended" or prev.get("guard_live") is not True):
            return "guard_compat_unsafe"
        # 同一看板授权在本机也只消费一次，包括丢包后重启和重复心跳。
        binding = [job[k] for k in DRIVE_KEYS]
        used = local.get("compat_used") or {}
        if used.get("binding") == binding and used["ticket"] >= ticket:
            return "guard_compat_failed"
        self.host.state.note_managed_session(job["session_name"], dict(compat_used=dict(binding=binding, ticket=ticket)))
        control["compat_cancel"] = True

    def _cancel_write(self, job, local, prev, vm_status, control, log):
        if job.get("cancel_mode") == "compat":
            if not job.get("compat_ticket"):
                return "guard_request_invalid"
            if log:
                log("guard_compat")
            if error := self._compat_control(job, local, prev, control):
                return error
        if not self._authorized(job):
            return "grant_changed"
        step = "guard_compat" if control.get("compat_cancel") else "guard_reserve"
        ack = vm_status(dict(local, **prev), step, drive_action="cancel_prepare", **control)
        if ack.get("accepted") is True:
            return self._save_cancel(job, ack, log)
        code = ack.get("reject_code")
        if isinstance(code, str) and code in SR.CANCEL_ERRORS:
            return code
        if ack.get("accepted") is not False:
            return "guard_reply_invalid"
        if job["_capability"] == "legacy_generation":
            return "guard_compat_failed" if control.get("compat_cancel") else "guard_legacy_blocked"
        return "guard_rejected"

    @staticmethod
    def _cancel_identity(job, prev):
        if (prev.get("release_claimed") or prev.get("instance_id") != job["instance_id"]
                or prev.get("vm_launch_op_id") != job["vm_launch_op_id"]):
            return "identity_mismatch"
        if job.get("cancel_mode") == "compat":
            if not job.get("previous_lease_id") or job["previous_lease_id"] != prev.get("lease_id"):
                return "identity_mismatch"
            if job.get("cleaned_attempt_id") and job["cleaned_attempt_id"] != prev.get("attempt_id"):
                return "identity_mismatch"
        proof = prev.get("cancel_guard") or {}
        records = proof.get("cancelled", {}) if isinstance(proof, dict) else None
        if not isinstance(records, dict):
            return "guard_reply_invalid"
        known = records.get(job["attempt_id"])
        if known is not None and known != job["lease_gen"]:
            return "generation_changed"

    @staticmethod
    def _probe_result(job, cap):
        code = job["cancel_block"]
        job["_ready"] = cap != job.get("cancel_capability") or code in (
            "guard_auth_error", "guard_timeout", "guard_transport_error", "guard_reply_invalid",
            "remote_error", "guard_not_live", "identity_mismatch", "generation_changed")
        return code

    def _cancel(self, job, local, vm_status, log):
        control = dict(cancel_attempt_id=job["attempt_id"], next_gen=job["lease_gen"])
        job.update(_ready=False, _capability=None)
        if job.get("cancel_mode") not in (None, "normal", "probe_only", "compat"):
            return "guard_request_invalid"
        prev = vm_status(local, "guard_inspect", cancel_attempt_id=job["attempt_id"])
        cap = prev.get("prepare_cancel_capability")
        job["_capability"] = cap if cap in SR.CAPABILITIES else "unknown"
        if cap in ("unsupported", "legacy_list"):
            return "guard_cancel_unsupported"
        if cap not in ("native", "legacy_generation"):
            return "guard_protocol_unknown"
        if error := self._cancel_identity(job, prev):
            return error
        if error := self._reservation_error(job, prev, control, True):
            return error
        if _proven(job, prev):
            return self._save_cancel(job, prev, log)
        if prev.get("guard_live") is False and prev.get("guard_pid"):
            return "guard_not_live"
        if job.get("cancel_mode") == "probe_only":
            return self._probe_result(job, cap)
        # 旧端遇到未过期的其他准备只会拒收，等待过期再消耗兼容授权。
        if cap == "legacy_generation" and prev.get("other_prepare_live"):
            return "other_prepare"
        return self._cancel_write(job, local, prev, vm_status, control, log)

    def step(self, job, log=None):
        host = self.host
        name = job["session_name"]

        def vm_status(identity, step, **control):
            if log:
                log(step)
            return host._vm_status(name, identity, deadline=job.get("deadline"), **control)

        local = host.state.managed_sessions().get(name, {})
        # reconcile 已替换旧授权。进入同一会话锁后，旧线程不能再发起上传。
        if job["drive_stage"] == "revoke":
            if self._authorized(job):
                vm_status(self._identity(job), "guard_reserve", drive_action="revoke", job_id=job["job_id"],
                          execution_gen=job["execution_gen"], rc=job.get("rc"))
            return
        saved = _saved_receipt(local, job)
        if job["drive_stage"] == "cancel_prepare":
            return self._cancel(job, local, vm_status, log)
        if job["drive_stage"] == "preparing":
            if saved:
                return
            if "previous_gen" in job:
                error = self._reserve(job, local, vm_status)
                if error:
                    return error
            ready = self._transfer(job, "prepare", log)
            if ready.get("marker") == "SYNC_IN_OK" and self._authorized(job):
                fields = {}
                if job.get("public"):
                    if ready.get("public_key") != DS.public_key(job["pool_id"], job["public_binding"]):
                        raise DS.DriveSyncError("公共缓存未就绪", kind="conflict")
                    fields["public_key"] = ready["public_key"]
                self._receipt(job, "ready", cwd_rel=ready["cwd_rel"], **fields)
            return
        expected = self._identity(job)

        def accept(receipt):
            proof = self.proof(receipt)
            if self._authorized(job) and self.current.get(_sync_key(job), {}).get("verified") == proof:
                if log:
                    log.stage = "push_out"
                ack = vm_status(expected, "guard_accept", drive_action="accept", final_gen=receipt["final_gen"],
                                generation=receipt["generation"], folder_id=receipt["folder_id"])
                if ack.get("accepted") is False:
                    self._discard_rejected(job, proof)

        if saved and saved["state"] == "verified":
            accept(saved)
            return
        status = vm_status(expected, "guard_inspect", inspect_drive=True)
        if not self._matches_vm(job, status):
            return
        if not job.get("shared_slot"):
            host.state.note_managed_session(name, {**{k: job[k] for k in (*IDENTITY, "submitted_by", "project")},
                                                   "sync_mode": status["sync_mode"], "last_guard_state": status.get("guard_state")})
        ended = status.get("compute_state") == "ended"
        if not ended and status.get("compute_state") != "running":
            return
        token = status.get("observed_token") or ""
        if token and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", token):
            raise DS.DriveSyncError("断点版本标识不合法", retryable=False)
        receipt = status.get("receipt")
        if ended and receipt and receipt.get("job_id") == job["job_id"]:
            candidate = dict(receipt, final_gen=status.get("final_gen"))
            if DS.valid_delivery(candidate) and job.get("verified") == self.proof(candidate):
                accept(candidate)
                return
            # 重启后只剩 VM 标记时，重新走幂等清单核验，不从任务可写目录直接采信结果链接。
        if token and (token != status.get("committed_token") or status.get("ckpt_err_kind")):
            if host.sharing.runtime is None:
                return
            if log:
                log.stage = "push_ckpt"
            if not vm_status(expected, "guard_progress", drive_action="pushing_ckpt").get("accepted"):
                return
            self._transfer(job, "push_ckpt", log)
            vm_status(expected, "guard_progress", drive_action="checkpointed")
        if ended and self._authorized(job):
            if host.sharing.runtime is None:
                return
            if log:
                log.stage = "push_out"
            if not vm_status(expected, "guard_progress", drive_action="pushing_out").get("accepted"):
                return
            result = self._transfer(job, "push_out", log)
            self._save_output(job, result, vm_status, log)

    def _transfer(self, job, action, log=None):
        from .colab_host import _session_runner
        host = self.host
        if not job.get("folder_id"):
            raise DS.DriveSyncError("缺少个人目录绑定", kind="binding_conflict")
        provider, config = host.sharing.runtime
        user = job["submitted_by"]
        dest = CD.pool_user_path(config["pool_root"], user, DS.strict_relative(job["relative_dir"]))
        root = "/tmp/labmon/leases/" + DS.validate_ident(job["attempt_id"])
        args = {k: job[k] for k in ("job_id", "attempt_id", "vm_launch_op_id", "lease_gen", "lease_id", "assigned_at",
                                    "jobs_name", "folder_id", "pull", "previous_gen") if k in job}
        args.update(automatic=True, user=user, project=job["project"], pool_root=config["pool_root"], quota_project=config["quota_project"],
                    users_id=config["users_id"], pool_folder_id=config["root_folder_id"], run_id=job["instance_id"])
        if action in ("prepare", "push_ckpt"):
            args.update(remote_spec=dest, ckpt_remote_spec=DS.remote_ckpt_dir(dest, job["job_id"]))
            args["ckpt_dest_dir" if action == "prepare" else "ckpt_src_dir"] = root+"/ckpt"
        else:
            args.update(dest_remote_spec=dest+"/runs/"+str(job["job_id"]), base_dir=root+"/work", out_dir=root+"/out",
                        log_file=root+"/work/.logs/"+DS.strict_relative(job["job_name"])+".log", ckpt_dir=root+"/ckpt")

        if action == "prepare" and job.get("public"):
            binding = DS.public_binding(config)
            if not host.sharing.report.get("drive_public_ready") or binding != job.get("public_binding"):
                raise DS.DriveSyncError("公共目录绑定已变化", kind="binding_conflict")
            args.update(pool_id=host.pool_id, public=DS.public_assets(job["public"]), public_binding=binding)
        deadline = min(job["deadline"], util.monotonic() + CD.sync_timeout(action, args))
        verified_auth = None

        def authorized(auth):
            nonlocal verified_auth
            if not self._authorized(job):
                return False
            # 同次传输只复用这份凭据的账号核验。租约逐次检查，401 换证后重查账号。
            if auth is verified_auth:
                return True
            client = DS.DriveV3Client(auth["access_token"], quota_project=config["quota_project"], timeout=10,
                                      strict_paths=True, managed=True, deadline=deadline,
                                      opener=provider._opener or CD._LocalDriveOpener(provider))
            info = client._request_json("GET", DS.DRIVE_API_BASE+"/about?fields=user(permissionId)")
            if CD.drive_identity(info) != config["identity"]:
                raise CD.DriveAuthError("同步账号已切换", code="identity_changed")
            verified_auth = auth
            return self._authorized(job)

        writer = self.writers[hash(dest) % len(self.writers)]
        if log:
            log("writer")
        if not writer.acquire(timeout=max(0, deadline - util.monotonic())):
            raise TimeoutError("等待同步写锁超时")
        try:
            if log:
                log("auth")
            timeout = deadline - util.monotonic()
            if timeout <= CR.ENV_CLEANUP_RESERVE_S:
                raise TimeoutError("同步授权到期")
            if not self._authorized(job):
                raise ValueError("同步授权到期")
            result = CD.run_remote_drive_action(action, args, auth_provider=provider, server=job["session_name"],
                                                runner=_session_runner(host, job["session_name"], job),
                                                colab_config=host.colab_config,
                                                colab_auth=host.colab_auth, timeout=timeout,
                                                colab_bin=host.colab_bin, managed_check=authorized, on_step=log)
            if log:
                log("transfer_done" if action == "push_out" else "done")
            return result
        finally:
            writer.release()
