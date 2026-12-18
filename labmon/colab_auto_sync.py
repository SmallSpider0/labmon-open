"""供给端租约同步执行器。心跳只交换元数据，文件经独立 VM 同步进程直连 Drive。"""
from __future__ import annotations

import concurrent.futures
import hashlib
import random
import re
import threading
import time

from . import colab_cli as CC, colab_drive as CD, colab_drive_sync as DS, colab_relay as CR
from .colab_vm_guard import IDENTITY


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


def _same_assignment(current, job):
    return current is not None and all(current.get(k) == job.get(k) for k in (
        *IDENTITY, "vm_launch_op_id", "binding_id", "binding_generation", "folder_id", "relative_dir",
        "job_id", "submitted_by", "project", "endpoint"))


def _same_stage(current, job):
    return _same_assignment(current, job) and all(current.get(k) == job.get(k) for k in ("verified", "drive_stage"))


def _sync_key(job):
    name = job["session_name"]
    return (name, job["attempt_id"]) if job.get("shared_slot") else name


class _SyncLog:
    """只接受本地步骤名。会话名、池名和远端返回的错误码都不直接写入日志。"""

    def __init__(self, job, attempt):
        def tag(key):
            return hashlib.sha256(job[key].encode()).hexdigest()[:8]

        self.prefix = f"Drive pool={tag('pool_id')} session={tag('session_name')} attempt={attempt}"
        self.start = time.monotonic()
        self.stage = {"preparing": "prepare", "cancel_prepare": "cancel_prepare",
                      "running": "push_ckpt"}.get(job["drive_stage"], "push_out")
        self.step = "guard"

    def __call__(self, step, exc=None):
        from .colab_host import _host_log
        if step not in ("guard", "writer", "auth", "need_script", "upload", "exec", "cleanup", "report", "done"):
            step = "other"
        if step != "cleanup":
            self.step = step
        elapsed = time.monotonic() - self.start
        detail = ""
        if exc is not None:
            kind = getattr(exc, "kind", getattr(exc, "code", "other"))
            if kind not in ("timeout", "network", "auth", "busy", "manifest", "binding_conflict", "conflict",
                            "io", "fence", "permission_conflict", "seqlock", "rate_limit", "transient", "limited"):
                kind = "other"
            cls = type(exc).__name__
            if cls not in ("DriveSyncError", "DriveAuthError", "ProbeError", "TimeoutError", "OSError", "ValueError"):
                cls = "Exception"
            detail = f" error={cls} kind={kind}"
        _host_log(f"{self.prefix} stage={self.stage} step={step} elapsed_s={elapsed:.2f}{detail}")


class AutoSync:
    def __init__(self, host):
        self.host = host
        self.lock = threading.Lock()
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="colab-sync")
        self.active = set()
        self.current = {}
        self.retry = {}
        self.writers = [threading.Lock() for _ in range(64)]

    def receipts(self):
        return [receipt for r in self.host.state.managed_sessions().values()
                for receipt in [r.get("sync_receipt"), *(r.get("slot_receipts") or {}).values()] if receipt][:16]

    def reconcile(self, jobs, sessions):
        """只信任最新获准的会话、端点和租约，不从磁盘上的旧计划自行派发。"""
        host = self.host
        endpoints = {s["name"]: s.get("endpoint") for s in sessions}
        local = host.state.managed_sessions()
        allowed = {}
        for job in jobs:
            name = job["session_name"]
            here = local.get(name, {})
            endpoint = here.get("endpoint") or job.get("endpoint")
            if job.get("mode") != "auto" or job.get("drive_stage") == "expired":
                continue
            if (not host._is_owned_locally(name, job) or not endpoint or endpoint != endpoints.get(name)
                    or not job.get("vm_launch_op_id") or job.get("pool_id") != host.pool_id):
                continue
            cold = job["drive_stage"] == "preparing" and "previous_gen" not in job
            if not cold and (here.get("launch_op_id") != job["vm_launch_op_id"] or here.get("instance_id") != job["instance_id"]):
                continue
            allowed[_sync_key(job)] = dict(job, deadline=time.monotonic()+job.get("remaining_s", 1800))
        with self.lock:
            self.retry = {name: value for name, value in self.retry.items()
                          if name in allowed and _same_stage(self.current.get(name), allowed[name])}
            self.current = allowed
            for name, here in local.items():
                if here.get("slot_receipts"):
                    pending = {aid: r for aid, r in here["slot_receipts"].items()
                               if (j := allowed.get((name, aid))) and j["lease_gen"] == r["lease_gen"]
                               and ((r["state"] == "verified" and j.get("verified") != self.proof(r))
                                    or (r["state"] == "ready" and j["drive_stage"] == "preparing")
                                    or (r["state"] == "prepare_cancelled" and j["drive_stage"] == "cancel_prepare"))}
                    if pending != here["slot_receipts"]:
                        host.state.note_managed_session(name, dict(slot_receipts=pending))
                receipt = here.get("sync_receipt")
                if receipt and receipt["state"] == "prepare_cancelled" and name not in allowed:
                    host.state.note_managed_session(name, {"sync_receipt": None})
                elif receipt and name in allowed and (allowed[name]["attempt_id"] != receipt["attempt_id"]
                        or receipt["lease_gen"] != allowed[name]["lease_gen"]
                        or receipt["state"] == "ready" and allowed[name]["drive_stage"] != "preparing"
                        or receipt["state"] == "verified" and allowed[name].get("verified") == self.proof(receipt)):
                    host.state.note_managed_session(name, {"sync_receipt": None})
            if not host.reconciled:
                return
            for name, job in sorted(allowed.items(), key=lambda pair: pair[1]["drive_stage"] == "running"):
                # 重启首检期间只有上次体检报告，尚无可执行传输的客户端。
                if host.sharing.runtime is None and host.sharing.report["drive_sync_ready"] and job["drive_stage"] != "cancel_prepare":
                    continue
                here = local.get(job["session_name"], {})
                pending = (here.get("slot_receipts") or {}).get(job["attempt_id"]) or here.get("sync_receipt") or {}
                if pending.get("attempt_id") == job["attempt_id"] and job["drive_stage"] == "preparing":
                    continue
                if name in self.active or time.monotonic() < self.retry.get(name, (0, 0))[1]:
                    continue
                self.active.add(name)
                self.pool.submit(self._work, name, job)

    @staticmethod
    def proof(receipt):
        return DS.delivery_proof(receipt["folder_id"], receipt["generation"], receipt["final_gen"])

    def _authorized(self, job):
        now = self.current.get(_sync_key(job))
        return (self.host.reconciled and not self.host.stop_ev.is_set() and now is not None
                and time.monotonic() < min(now["deadline"], job["deadline"])
                and (now["drive_stage"] == "cancel_prepare") == (job["drive_stage"] == "cancel_prepare")
                and (now["drive_stage"] == "preparing") == (job["drive_stage"] == "preparing")
                and _same_assignment(now, job))

    def _work(self, key, job):
        name = job["session_name"]
        failed = False
        log = _SyncLog(job, self.retry.get(key, (0, 0))[0] + 1)
        try:
            if job["drive_stage"] in ("preparing", "cancel_prepare"):
                log("guard")
            with CC.session_guard(self.host.colab_config, name, deadline=min(job["deadline"], time.monotonic()+10)):
                if self._authorized(job):
                    self.step(job, log)
        except Exception as exc:
            log(log.step, exc)
            failed = True
            reason = _failure_reason(exc)
            if not reason or not self._authorized(job):
                return
            if job["drive_stage"] == "preparing":
                if isinstance(exc, DS.DriveSyncError) and exc.kind in ("manifest", "binding_conflict", "conflict", "io", "fence"):
                    self._receipt(job, "invalid_input")
            elif job["drive_stage"] != "cancel_prepare":
                try:
                    with CC.session_guard(self.host.colab_config, name, deadline=min(job["deadline"], time.monotonic()+10)):
                        if not self._authorized(job) or not _same_stage(self.current.get(key), job):
                            return
                        self.host._vm_status(name, self._identity(job), deadline=job["deadline"],
                                             drive_action="failed", guard_reason=reason)
                except Exception as report_error:
                    log("report", report_error)
        finally:
            with self.lock:
                self.active.discard(key)
                if _same_stage(self.current.get(key), job):
                    count = self.retry.get(key, (0, 0))[0]+1 if failed else 0
                    delay = (5, 15, 30, 60, 120)[min(count, 5)-1]*random.uniform(.9, 1.1) if count else 30
                    self.retry[key] = count, time.monotonic() + delay
                else:
                    self.retry.pop(key, None)

    @staticmethod
    def _identity(job):
        return dict(job, launch_op_id=job["vm_launch_op_id"])

    def _receipt(self, job, state, **fields):
        info = {k: job[k] for k in (*IDENTITY, "vm_launch_op_id", "job_id")}
        receipt = dict(info, state=state, **fields)
        name = job["session_name"]
        if job.get("shared_slot"):
            with self.lock:
                saved = dict(self.host.state.managed_sessions().get(name, {}).get("slot_receipts") or {})
                saved[job["attempt_id"]] = receipt
                self.host.state.note_managed_session(name, dict(slot_receipts=saved))
        else:
            self.host.state.note_managed_session(name, dict(sync_receipt=receipt))

    def step(self, job, log=None):
        host = self.host
        name = job["session_name"]

        def vm_status(identity, **control):
            if log:
                log.step = "guard"
            return host._vm_status(name, identity, deadline=job.get("deadline"), **control)

        local = host.state.managed_sessions().get(name, {})
        cancel = job["drive_stage"] == "cancel_prepare"
        if cancel or job["drive_stage"] == "preparing":
            if not cancel and (local.get("sync_receipt") or {}).get("attempt_id") == job["attempt_id"]:
                return
            if cancel or "previous_gen" in job:
                prev = vm_status(local)
                append = bool(job.get("append_slot"))
                # 追加使用所有活跃槽的最大代次，首槽仍是看门狗控制身份。
                if not append and (prev.get("lease_gen") != job["previous_gen"] or prev.get("guard_state") != "idle"):
                    return
                control = (dict(drive_action="cancel_prepare", cancel_attempt_id=job["attempt_id"])
                           if cancel else dict(prepare=job["attempt_id"]))
                if append:
                    if prev.get("lease_id") != job["lease_id"] or (not cancel and prev.get("guard_state") != "active"):
                        return
                    control["append_slot"] = True
                ack = vm_status(dict(local, **prev), next_gen=job["lease_gen"], **control)
                if not ack.get("accepted"):
                    return
                if cancel:
                    self._receipt(job, "prepare_cancelled")
                    if log:
                        log("done")
                    return
            ready = self._transfer(job, "prepare", log)
            if ready.get("marker") == "SYNC_IN_OK" and self._authorized(job):
                self._receipt(job, "ready", cwd_rel=ready["cwd_rel"])
            return
        expected = self._identity(job)
        status = vm_status(expected, inspect_drive=True)
        if (status.get("release_claimed") or status.get("sync_mode") != "auto"
                or any(job[k] != status.get(k) for k in (*IDENTITY, "submitted_by", "project", "vm_launch_op_id"))):
            return
        if not job.get("shared_slot"):
            host.state.note_managed_session(name, {**{k: job[k] for k in (*IDENTITY, "submitted_by", "project")},
                                                   "last_guard_state": status.get("guard_state")})
        ended = status.get("compute_state") == "ended"
        if not ended and status.get("compute_state") != "running":
            return
        token = status.get("observed_token") or ""
        if token and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", token):
            raise DS.DriveSyncError("断点版本标识不合法", retryable=False)
        receipt = status.get("receipt")
        if ended and receipt and receipt.get("job_id") == job["job_id"]:
            if job.get("verified") == self.proof(dict(receipt, final_gen=status["final_gen"])):
                vm_status(expected, drive_action="accept", final_gen=status["final_gen"],
                          generation=receipt["generation"], folder_id=receipt["folder_id"])
                return
            saved = (local.get("slot_receipts") or {}).get(job["attempt_id"]) or local.get("sync_receipt") or {}
            if (saved.get("state") == "verified" and all(job[k] == saved.get(k) for k in IDENTITY)
                    and self.proof(saved) == self.proof(dict(receipt, final_gen=status["final_gen"]))):
                return
            # 重启后只剩 VM 标记时，重新走幂等清单核验，不从任务可写目录直接采信结果链接。
        if token and (token != status.get("committed_token") or status.get("ckpt_err_kind")):
            if log:
                log.stage = "push_ckpt"
            if not vm_status(expected, drive_action="pushing_ckpt").get("accepted"):
                return
            self._transfer(job, "push_ckpt", log)
            vm_status(expected, drive_action="checkpointed")
        if ended and self._authorized(job):
            if log:
                log.stage = "push_out"
            if not vm_status(expected, drive_action="pushing_out").get("accepted"):
                return
            result = self._transfer(job, "push_out", log)
            if not result.get("final_ok") or not self._authorized(job):
                return
            fresh = vm_status(expected, inspect_drive=True)
            receipt = fresh.get("receipt") or {}
            if (all(job[k] == fresh.get(k) for k in IDENTITY) and receipt.get("job_id") == job["job_id"]
                    and all(receipt.get(k) == result.get(k) for k in ("folder_id", "generation"))):
                self._receipt(job, "verified", final_gen=fresh["final_gen"], folder_id=receipt["folder_id"],
                              generation=receipt["generation"])

    def _transfer(self, job, action, log=None):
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

        deadline = min(job["deadline"], time.monotonic() + CD.DEFAULT_SYNC_TIMEOUT_S)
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
        if not writer.acquire(timeout=max(0, deadline - time.monotonic())):
            raise TimeoutError("等待同步写锁超时")
        try:
            if log:
                log("auth")
            timeout = deadline - time.monotonic()
            if timeout <= CR.ENV_CLEANUP_RESERVE_S:
                raise TimeoutError("同步授权到期")
            if not self._authorized(job):
                raise ValueError("同步授权到期")
            result = CD.run_remote_drive_action(action, args, auth_provider=provider, server=job["session_name"],
                                                runner=host.runner, colab_config=host.colab_config, timeout=timeout,
                                                colab_bin=host.colab_bin, managed_check=authorized, on_step=log)
            if log:
                log("done")
            return result
        finally:
            writer.release()
