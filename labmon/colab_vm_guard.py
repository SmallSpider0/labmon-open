"""按需下发的 Colab 实例看门狗。仅依赖标准库和本机已解包的 worker。"""
from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
from pathlib import Path
import runpy
import subprocess
import sys
import time
import urllib.parse
import urllib.request

from .colab_vm_isolation import (  # noqa: F401 — 导出 cancel_proven 供远端 guard 模块读取
    DRIVE_KEYS, IDENTITY, RESULT_RESCUE_HARD_S, RESULT_RESCUE_S, _bind, _sync_dir, archive_attempt,
    cancel_proven as cancel_proven, disk_block, prepare_summary, guard_report, guard_slot, guard_slots, identity, verify_archive,
)

VERSION = 1
PREPARE_CANCEL_PROTOCOL = 2
PUBLIC_PROTOCOL = 1
RECOVERY_PROTOCOL = 1
RECOVERY_CANCEL_PROTOCOL = 1
RECOVERY_TTL = 180
PROOF_TTL = 90
RECOVERY_KEYS = (*DRIVE_KEYS, "host_id", "session_name", "endpoint", "project", "submitted_by", "execution_gen", "reset_gen")
RECOVERY_REQUEST = (*RECOVERY_KEYS, "recovery_op_id", "generation")


def recovery_protected(*records):
    """任一记录仍在恢复或要求保卡时，禁止释卡。"""
    return any(record.get("recovery") or record.get("recovery_keep") for record in records)


@contextlib.contextmanager
def locked(root):
    import fcntl
    with (root / "guard.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read_guard_state(root):
    return json.loads((root / "guard.json").read_text(encoding="utf-8"))


def _append_slot(vm, payload, now):
    for key in ("prepare", "prepare_until", "prepare_append", "prepare_gen"):
        vm.pop(key, None)
    if not vm.get("slot_states"):
        first = dict(vm, shared=True)
        first.pop("cancelled_prepares", None)
        vm["slot_states"] = {first["attempt_id"]: first}
    slot = {k: vm[k] for k in ("instance_id", "host_id", "worker_home", "vm_launch_op_id",
                                "guard_version", "idle_release_s", "board_seen")}
    slot["shared"] = True
    _bind(slot, payload, now)
    vm["slot_states"][slot["attempt_id"]] = slot


def _project_slots(vm):
    slots = guard_slots(vm)
    pending = [s for s in slots if not s.get("cleaned")]
    # 末槽清理后沿用其身份接下一租约。仍有邻槽时不对外声明整机空闲。
    if not pending:
        last = vm["slot_states"].get(vm.pop("last_cleaned", None)) or max(slots, key=lambda s: s.get("cleaned_at", 0))
        if vm.get("rescue_owner"):
            last["rescue_owner"] = vm["rescue_owner"]
        last["board_seen"] = vm["board_seen"]
        last["idle_release_s"] = vm["idle_release_s"]
        last["control_seen"] = vm.get("control_seen", 0)
        for key in ("guard_pid", "agent_pid", "agent_starttime", "release_claimed", "provider_claim_until",
                    "prepare", "prepare_until", "prepare_append", "prepare_gen", "cancelled_prepares"):
            if key in vm:
                last[key] = vm[key]
        last["cleaned_ids"] = list(vm["slot_states"])
        last["cleaned_roots"] = [_work_dir(slot) for slot in slots]
        last["stop_groups"] = [job for slot in slots for job in slot.get("stop_groups", [])]
        vm.clear()
        vm.update(last)
        vm.pop("shared", None)
        return
    first = pending[0]
    for key in (*IDENTITY, "project", "submitted_by", "ckpt_dir", "require_drive_sync", "sync_mode",
                "compute_state", "guard_state", "result_state"):
        vm[key] = first.get(key)
    if vm.get("release_claimed"):
        vm["guard_state"] = "fallback" if vm.get("guard_reason") == "release_failed" else "releasing"


def publish_guard_state(root, state):
    if state.get("slot_states"):
        _project_slots(state)
    tmp = root / "guard.tmp"
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(root / "guard.json")


def _delivery_failed(state):
    return state.get("drive_error") or state.get("guard_reason") in ("drive_auth_expired", "missing_target")


def delivery(state, reader):
    """借用原 Agent 零等待的交付判断；同代已确认或发现标记后即使文件丢失也不能降级。"""
    if state.get("sync_mode") == "off":
        return "not_required"
    if state.get("result_state") == "confirmed":
        return "confirmed"
    ckpt = Path(reader.ckpt_dir)
    required = state.get("sync_mode") == "auto" or state.get("require_drive_sync") or any((ckpt / f).exists() for f in (".sync_state.json", ".sync_token"))
    if not required:
        return "not_required"
    state["require_drive_sync"] = True
    ds = reader._read_drive_sync_state() or {}
    error = ds.get("stage") == "error"
    if error or ds.get("ckpt_err_kind"):
        if state.get("sync_mode") == "auto" and (
                ds.get("attempt_id") not in (None, state["attempt_id"]) or ds.get("run_id") not in (None, state.get("instance_id"))):
            return "pending"
        if (state.get("sync_mode") == "auto" and not _delivery_failed(state)
                and (not error or ds.get("err_retryable") is True)
                and (not ds.get("ckpt_err_kind") or ds.get("ckpt_err_retryable") is True)):
            state["drive_stage"] = "finalizing"
            return "pending"
        return "failed"
    if len({ds.get(k) or "" for k in ("observed_token", "committed_token", "final_token")}) != 1:
        return "pending"
    ok, _ = reader._wait_drive_sync_converged(state["attempt_id"], strict_aid=True)
    if state.get("sync_mode") == "auto":
        if not ok or not ds.get("final_gen") or not state.get("delivery_accepted"):
            return "failed" if _delivery_failed(state) else "pending"
        if state["delivery_accepted"] != ds["final_gen"]:
            return "pending"
    return "confirmed" if ok else "pending"


def drive_status(state):
    """仅向受管供给端返回本代小文件，不经 Agent 快照传递目录标识。"""
    if state.get("sync_mode") != "auto" or state.get("cleaned"):
        return {}
    ckpt = Path(state["ckpt_dir"])
    result = {"sync_mode": "auto", "drive_stage": state.get("drive_stage", "running")}
    try:
        with (ckpt / ".sync_token").open(encoding="utf-8", errors="replace") as stream:
            result["observed_token"] = stream.read(129).strip()
    except FileNotFoundError:
        result["observed_token"] = ""
    try:
        ds = json.loads((ckpt / ".sync_state.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return result
    if ds.get("attempt_id") != state["attempt_id"] or ds.get("run_id") != state["instance_id"]:
        return result
    result.update(committed_token=ds.get("committed_token"), ckpt_err_kind=ds.get("ckpt_err_kind"))
    if (ds.get("stage") == "ok" and ds.get("final_ok") is True and not ds.get("ckpt_err_kind")
            and result["observed_token"] == ds.get("committed_token") == ds.get("final_token")
            and ds.get("final_gen") and (not ds.get("last_gen") or ds["last_gen"] == ds["final_gen"])):
        result.update(receipt=ds.get("receipt"), final_gen=ds["final_gen"])
    return result


def _reader(state):
    import labmon_agent as agent
    obj = object.__new__(agent.EphemeralAgent)
    obj.host_id = state["host_id"]
    obj.worker_home = state["worker_home"]
    obj.instance_id = state["instance_id"]
    obj.interval = 5
    obj.sync_wait = 0
    obj.ckpt_dir = state["ckpt_dir"]
    return obj


def _work_dir(state):
    return os.path.join(os.path.dirname(state["ckpt_dir"]), "work")


def _vm_compute_state(vm, reader, status):
    """整机放行需同时核对所有进程组、等待项、清单快照与实时登记。"""
    import labmon_agent as agent
    slots = guard_slots(vm)
    retired = set(vm.get("cleaned_roots", ()))
    retired.update(_work_dir(s) for s in slots if s.get("cleaned") or s.get("withdrawn_at") is not None)
    if not agent._valid_slot_status(status):
        return "unknown"
    if not reader._vm_queues_clear(status, retired):
        return "running"
    online = reader._worker_running()
    if vm.get("forced_end") and not vm.get("cleaned") and not vm.get("slot_states") and online:
        return "running"
    return agent._slot_compute_state(
        status, vm["attempt_id"], shared=False, work_dir=_work_dir(vm), worker_alive=online,
        terminal=True, retired=retired, cleaned_ids=vm.get("cleaned_ids") or vm.get("slot_states", ()),
        groups=[job for slot in slots for job in slot.get("stop_groups", ())])


def _gpu_observed(status):
    info = status.get("info", {})
    return (not isinstance(info, dict) or info.get("gpus") or status.get("gpu_procs")
            or any(job.get("gpus") for job in status.get("running", ())))


def _attempt_status(state, reader, require_empty):
    """单槽恢复须排空队列。曾观测到的 GPU 分配不能被后续空快照抹掉。"""
    import labmon_agent as agent
    status = reader._read_status_local()
    valid = agent._valid_slot_status(status)
    if valid and state.get("is_cpu_only") is True and _gpu_observed(status):
        state["gpu_used"] = True
    if require_empty and (not valid or status.get("running") or status.get("waiting")):
        raise ValueError("执行队列未排空")
    return status


def inspect_attempt(state, *, require_empty=False):
    import labmon_agent as agent
    reader = _reader(state)
    status = _attempt_status(state, reader, require_empty)
    cleaned = state.get("cleaned")
    shared = state.get("shared")
    terminal = cleaned or state.get("drain_confirmed") or agent._terminal_usage(Path(reader._host_dir()) / "usage.jsonl", state)
    if not cleaned and (terminal or state.get("forced_end") or state.get("withdrawn_at") is not None):
        jobs = agent._slot_evidence(status if agent._valid_slot_status(status) else {}, state["attempt_id"], state, _work_dir(state))
        if not reader._remember_slot_groups(jobs, state.setdefault("stop_groups", []), state["attempt_id"]):
            return "unknown", "unknown"
    if shared:
        compute = agent._slot_compute_state(
            status, state["attempt_id"], shared=True, work_dir=_work_dir(state), worker_alive=reader._worker_running(),
            terminal=terminal, withdrawn_at=state.get("withdrawn_at"), groups=state.get("stop_groups", ()),
            retired={_work_dir(state)} if cleaned else ())
    elif not terminal and not state.get("forced_end"):
        compute = "running" if status and (status.get("running") or status.get("waiting")) else "unknown"
    else:
        compute = _vm_compute_state(state, reader, status)
    if compute != "ended":
        return compute, state["result_state"] if cleaned else "unknown"
    return "ended", state["result_state"] if cleaned else delivery(state, reader)


def _record_progress(state, action, now):
    advancing = action == "pushing_out" and state.get("progress_action") == "pushing_ckpt"
    if "progress_until" not in state or advancing:
        until = min(now + 360, state["rescue_started"] + RESULT_RESCUE_S)
        state.update(progress_action=action, progress_until=until)


def _waiting_delivery(state, now):
    start = state.setdefault("rescue_started", now)
    return (not _delivery_failed(state) and state.get("guard_state") != "rescuing"
            and now < min(start + RESULT_RESCUE_S, state.get("progress_until", start + 180)))


def decide_release(state, evidence, *, now_mono, immediate=False):
    """返回整机释放许可。单槽交付截止只结束等待，仍保留原租约。"""
    compute, result = evidence
    if state.get("isolated_gen"):
        return False
    if state.get("result_state") == "confirmed":
        result = "confirmed"
    state.update(compute_state=compute, result_state=result)
    if compute != "ended":
        state.pop("idle_since", None)
        return False
    if state.get("sync_mode") == "auto":
        if result == "confirmed":
            state["drive_stage"] = "confirmed"
        else:
            start = state.setdefault("rescue_started", now_mono)
            # 运行中开始的断点上传从计算结束起计时。
            if result == "pending" and state.get("drive_stage") == "pushing_ckpt":
                _record_progress(state, "pushing_ckpt", start)
            if result == "pending" and _waiting_delivery(state, now_mono):
                state["guard_state"] = "active"
                if state.get("drive_stage") not in ("pushing_ckpt", "pushing_out"):
                    state["drive_stage"] = "finalizing"
                return False
    if result not in ("confirmed", "not_required"):
        state.pop("idle_since", None)
        state.update(guard_state="rescuing", guard_reason=state.get("guard_reason") or "result_unconfirmed")
        start = state.setdefault("rescue_started", now_mono)
        state["delivery_expired"] = now_mono >= start + RESULT_RESCUE_HARD_S
        if state.get("sync_mode") == "auto":
            state["drive_stage"] = "expired" if state["delivery_expired"] else "rescuing"
        return False
    state["guard_state"] = "idle"
    state.pop("sync_fail_count", None)
    for key in ("guard_reason", "rescue_started", "delivery_expired", "takeover_until", "progress_until", "progress_action", "drive_error"):
        state.pop(key, None)
    # 计算结束不代表已清理，只有供给端持许可终检时才可认领。
    return not recovery_protected(state) and immediate and evidence[1] in ("confirmed", "not_required")


def control_age(state, now):
    """跨机器只传持续时长，时钟来自本 VM。"""
    return max(0, now - max(state["board_seen"], state.get("control_seen", 0)))


def claim_release(root, expected, *, now_mono, inspect=inspect_attempt, immediate=False, offline_s=None, cancel_identity=None):
    """与启动受理共用文件锁。先占释放权，再做网络请求。"""
    with locked(root):
        state = read_guard_state(root)
        if identity(state) != expected or state.get("release_claimed") or now_mono < state.get("prepare_until", 0):
            return False
        if offline_s is not None and control_age(state, now_mono) < offline_s:
            return False
        if cancel_identity is not None:
            return immediate and offline_s is None and _claim_cancel(root, state, expected, cancel_identity, now_mono)
        return _claim_ordinary(root, state, now_mono, inspect, immediate)


def _claim_ordinary(root, state, now_mono, inspect, immediate):
    ready = immediate and not state.get("rescue_owner") and not recovery_protected(state)
    changed = False
    for slot in guard_slots(state):
        before = dict(slot, stop_groups=list(slot.get("stop_groups", []))) if "stop_groups" in slot else slot.copy()
        try:
            evidence = inspect(slot)
        except (OSError, ValueError):
            evidence = ("unknown", "unknown")
        ready &= decide_release(slot, evidence, now_mono=now_mono, immediate=immediate)
        changed |= slot != before
    if ready and state.get("slot_states") and inspect is inspect_attempt:
        # 逐槽判定只覆盖已知任务，抢占整机释放权前再检查无法归属的进程与等待项。
        reader = _reader(state)
        ready = _vm_compute_state(state, reader, reader._read_status_local()) == "ended"
    if ready:
        state.update(release_claimed=True, guard_state="releasing")
        if immediate:
            state["provider_claim_until"] = now_mono + 60
    if changed or ready:
        publish_guard_state(root, state)
    return bool(state.get("release_claimed"))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def unassign_current_runtime(*, timeout=5.0):
    addr = os.environ.get("TBE_RUNTIME_ADDR", "")
    if not addr or any(c in addr for c in "/@?#") or any(c.isspace() for c in addr):
        return False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    req = urllib.request.Request("http://" + addr + "/unassign", method="POST")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (OSError, ValueError):
        return False


def stop_owned_compute(state):
    import labmon_agent as agent
    reader = _reader(state)
    status = reader._read_status_local()
    shared = state.get("shared")
    if shared:
        state["withdrawn_at"] = reader._withdraw_slot(_work_dir(state), state.get("withdrawn_at"))
        if not agent._valid_slot_status(status):
            return False
        jobs = agent._slot_evidence(status, state["attempt_id"], state, _work_dir(state))
        return reader._stop_slot_groups(jobs, state.setdefault("stop_groups", []), aid=state["attempt_id"])
    if status is not None and not agent._valid_slot_status(status):
        return False
    script = Path(reader.worker_home) / "labmon_worker.py"
    env = dict(os.environ, LABMON_HOME=reader.worker_home, LABMON_DATA_ROOT=str(script.parent.parent))
    env.pop("TBE_RUNTIME_ADDR", None)
    cmd = [sys.executable, str(script)]
    if status and status.get("running"):
        subprocess.run(cmd + ["override", "add", "drain", "--host", reader.host_id], timeout=20, env=env)
    slots = {s["attempt_id"]: s for s in guard_slots(state) if not s.get("cleaned")}
    if not reader._stop_vm_groups(status or {}, slots):
        return False
    # 使用该实例独立目录的 worker 停止入口，让 worker 自行收回保活。
    return subprocess.run(cmd + ["stop", "--host", reader.host_id], timeout=20, env=env).returncode == 0


def _check_runtime_limit(root, now):
    # 与接单、清理共用文件锁。停止命令返回前不允许更换实例或绑定下一租约。
    with locked(root):
        vm = read_guard_state(root)
        # 探测未通过时旧任务可能仍在运行。保卡只拦整机释放，计算截止照常生效。
        if vm.get("release_claimed"):
            return
        for slot in guard_slots(vm):
            if slot.get("compute_state") == "ended" or slot.get("cleaned"):
                continue
            if control_age(vm, now) < 3600 and now < slot.get("task_limit", float("inf")):
                continue
            slot.update(stop_requested=True, guard_reason="runtime_limit")
            publish_guard_state(root, vm)
            current = read_guard_state(root)
            if current.get("release_claimed") or identity(guard_slot(current, slot["attempt_id"])) != identity(slot):
                return
            try:
                if stop_owned_compute(slot):
                    slot["forced_end"] = True
            except (OSError, ValueError, subprocess.SubprocessError):
                # 即使本次停止失败，进程证据也随本槽保留。
                pass
            finally:
                publish_guard_state(root, vm)


def _release_runtime(root, wait=time.sleep):
    for _ in range(2):
        if unassign_current_runtime():
            wait(5)
            break
        wait(2)
    with locked(root):
        state = read_guard_state(root)
        state.update(guard_state="fallback", guard_reason="release_failed")
        publish_guard_state(root, state)
        try:
            stop_owned_compute(state)
        finally:
            publish_guard_state(root, state)


@contextlib.contextmanager
def _drive_lock(root, iid):
    """与受管同步进程共用实例互斥。调用方已持有 guard.lock，禁止反向等待。"""
    import fcntl
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", iid):
        raise ValueError("非法实例标识")
    path = root.parent.parent / ("drive-" + iid + ".lock")
    with os.fdopen(os.open(str(path), os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "w") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _reject(report, code):
    if report is not None:
        report["reject_code"] = code
    return False


def _cancel_marker(root, aid, gen):
    if not isinstance(aid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", aid):
        raise ValueError("准备身份无效")
    marker = root.parent.parent / "leases" / aid / "public.json"
    if marker.exists():
        ref = json.loads(marker.read_text(encoding="utf-8"))
        if ref.get("attempt_id") != aid or ref.get("lease_gen") != gen:
            raise ValueError("公共资源身份已变化")
        return marker


def _cancel_targets(state, aid, gen, now, append):
    old = state.get("prepare")
    prev = state.get("prepare_gen")
    if not old:
        return {aid: gen}, None
    if old == aid:
        if prev not in (None, gen) or append is not None and bool(state.get("prepare_append")) != append:
            return {}, "generation_changed"
        return {aid: gen}, None
    until = state.get("prepare_until")
    if type(prev) is not int or prev <= 0 or type(until) not in (int, float) or not 0 < until <= now:
        return {}, "other_prepare"
    return {old: prev, aid: gen}, None


def _publish_cancel(root, state, targets, report):
    try:
        markers = [_cancel_marker(root, aid, gen) for aid, gen in targets.items()]
    except (ValueError, OSError):
        return _reject(report, "identity_mismatch")
    for marker in markers:
        if marker:
            marker.unlink()
    for key in ("prepare", "prepare_until", "prepare_append", "prepare_gen"):
        state.pop(key, None)
    cancelled = state.setdefault("cancelled_prepares", {})
    if isinstance(cancelled, list):
        # 存量单槽只记录尝试号，保留迟到拦截。本代结束后由 _bind 清空。
        cancelled = state["cancelled_prepares"] = dict.fromkeys(cancelled)
    cancelled.update(targets)
    publish_guard_state(root, state)
    return True


def _cancel_replay(cancelled, aid, gen, report):
    # 存量列表没有代次，只能拦迟到准备。本次仍须持写锁重新核验。
    if not isinstance(cancelled, dict) or cancelled.get(aid) is None:
        return None
    return cancelled[aid] == gen or _reject(report, "generation_changed")


def _compat_check(root, request):
    """双锁内重新读盘。旧代实例全部换租后可删。"""
    vm = read_guard_state(root)
    if (identity(vm) != identity(request) or not all(identity(vm))
            or not vm.get("vm_launch_op_id") or vm["vm_launch_op_id"] != request.get("vm_launch_op_id")):
        return "identity_mismatch"
    if type(vm["lease_gen"]) is not int or vm["lease_gen"] + 1 != request["next_gen"]:
        return "generation_changed"
    if (not _idle_generation(vm, request) or vm.get("cleaned") is not True
            or any(vm.get(k) for k in ("shared", "stop_requested", "release_claimed", "prepare_append"))
            or recovery_protected(vm) or request.get("append_slot") or request.get("release_after_cancel")):
        return "guard_compat_unsafe"
    return _compat_compute(root, vm)


def _compat_compute(root, vm):
    try:
        if not _live_guard(root, vm):
            return "guard_not_live"
        sys.path.insert(0, vm["worker_home"])
        try:
            compute, _ = inspect_attempt(vm, require_empty=True)
        finally:
            sys.path.pop(0)
    except (ImportError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return "guard_state_unknown"
    if compute != "ended":
        return "guard_state_unknown" if compute == "unknown" else "guard_compat_unsafe"


def _cancel_prepare(root, state, aid, gen, *, now=0, append=None, report=None, compat=None):
    """调用方持看门狗锁。独立写入者退出后，一并封住已过期的旧准备与目标。"""
    if not aid or type(gen) is not int or gen <= 0:
        return _reject(report, "identity_mismatch")
    replay = _cancel_replay(state.get("cancelled_prepares"), aid, gen, report)
    if replay is not None:
        return replay
    targets, error = _cancel_targets(state, aid, gen, now, append)
    if error:
        return _reject(report, error)
    if any(s.get("attempt_id") in targets for s in guard_slots(state)):
        return _reject(report, "prepare_active")
    with _drive_lock(root, state["instance_id"]) as acquired:
        if not acquired:
            return _reject(report, "drive_writer_busy")
        if compat is not None:
            error = _compat_check(root, compat)
            if error:
                return _reject(report, error)
        return _publish_cancel(root, state, targets, report)


def _stop_blocks_start(vm):
    """未清理的止损槽阻止接单。末槽强停后，须再次核实整机才撤销旧代门禁。"""
    if any(s.get("stop_requested") and not s.get("cleaned") for s in guard_slots(vm)):
        return True
    if not vm.get("slot_states") and vm.get("stop_requested"):
        if vm.get("guard_state") != "idle" or inspect_attempt(vm)[0] != "ended":
            return True
        vm.pop("stop_requested", None)
    return False


def _idle_generation(vm, request):
    return (not vm.get("slot_states") and vm.get("cleaned") and vm.get("guard_state") == "idle"
            and request.get("next_gen") == vm["lease_gen"] + 1 and vm.get("compute_state") == "ended")


def _cancel_control(root, vm, request, now, report, *, compat=False):
    append = bool(request.get("append_slot"))
    if not compat and not append and (_stop_blocks_start(vm) or not _idle_generation(vm, request)):
        return _reject(report, "prepare_active")
    return _cancel_prepare(root, vm, request.get("cancel_attempt_id"), request.get("next_gen"),
                           now=now, append=append, report=report, compat=request if compat else None)


def compat_cancel(root, request, report, digest):
    """仅供前代实例一次性撤销。存量换租后可删，绝不进入其他控制分支。"""
    import hashlib
    with locked(root):
        if hashlib.sha256((root / "guard.py").read_bytes()).hexdigest() != digest:
            return _reject(report, "guard_protocol_unknown")
        vm = read_guard_state(root)
        now = time.monotonic()
        vm["control_seen"] = now
        return _cancel_control(root, vm, request, now, report, compat=True)


def _append_ready(vm, request):
    live = [s for s in guard_slots(vm) if not s.get("cleaned")]
    return (live and all(s.get("lease_id") == request.get("lease_id")
                         and s.get("compute_state") in ("starting", "running") for s in live)
            and request.get("next_gen") == max(s["lease_gen"] for s in live)+1
            and request["prepare"] not in {s["attempt_id"] for s in guard_slots(vm)})


def _vacate_prepare(root, vm, now):
    """换单与撤销共用过期准备清理，写入未结束时不覆盖原标记。"""
    if not vm.get("prepare"):
        return now >= vm.get("prepare_until", 0)
    until = vm.get("prepare_until")
    if type(until) not in (int, float) or not 0 < until <= now:
        return False
    return _cancel_prepare(root, vm, vm["prepare"], vm.get("prepare_gen"), now=now)


def _reserve_prepare(root, vm, request, now):
    if (vm.get("isolation_protocol") and disk_block(root)) or _stop_blocks_start(vm):
        return False
    append = bool(request.get("append_slot"))
    ready = _append_ready if append else _idle_generation
    if not ready(vm, request) or request["prepare"] in vm.get("cancelled_prepares", ()):
        return False
    if vm.get("prepare") == request["prepare"]:
        return vm.get("prepare_gen") == request["next_gen"]
    if not _vacate_prepare(root, vm, now):
        return False
    budget = max(300, request.get("public_prepare_s", 0))
    vm.update(prepare=request["prepare"], prepare_until=now+budget+120, prepare_append=append, prepare_gen=request["next_gen"])
    return True


def update_control(root, request, now, *, report=None):
    """接管必须命中启动身份和当前租约。仅在常规抢救窗内登记，绝不滚动延长硬窗。"""
    with locked(root):
        vm = read_guard_state(root)
        state = guard_slot(vm, request.get("attempt_id"))
        if (vm.get("release_claimed") or identity(state) != identity(request) or state.get("vm_launch_op_id") != request.get("vm_launch_op_id")
                or state.get("release_claimed")):
            return _reject(report, "identity_mismatch")
        vm["control_seen"] = now
        cancel = request.get("drive_action") == "cancel_prepare"
        if cancel:
            return _cancel_control(root, vm, request, now, report)
        if request.get("prepare"):
            if not _reserve_prepare(root, vm, request, now):
                return False
            state = vm
        elif request.get("drive_action") == "revoke":
            if (state.get("isolation_protocol") != 1 or state.get("sync_mode") != "auto"
                    or state.get("cleaned") or state.get("result_state") not in ("pending", "failed")
                    or state.get("compute_state") != "ended" or not state.get("delivery_expired")
                    or now < state.get("rescue_started", float("inf")) + RESULT_RESCUE_HARD_S
                    or any(not state.get(k) or state[k] != request.get(k) for k in DRIVE_KEYS + ("execution_gen",))
                    or state["execution_gen"] >= state["lease_gen"]):
                return False
            state.update(sync_revoked=state["lease_gen"], rc=request.get("rc"))
        elif request.get("drive_action"):
            if state.get("sync_revoked") or state.get("sync_mode") != "auto" or state.get("cleaned") or state.get("result_state") == "confirmed":
                return False
            if now >= state.get("rescue_started", float("inf")) + RESULT_RESCUE_HARD_S:
                return False
            action = request["drive_action"]
            if action == "failed":
                state["drive_error"] = True
                state["sync_fail_count"] = state.get("sync_fail_count", 0) + 1
                if request.get("guard_reason") in ("drive_auth_expired", "missing_target"):
                    state["guard_reason"] = request["guard_reason"]
            elif action == "checkpointed":
                state.pop("drive_error", None)
                state.pop("sync_fail_count", None)
                if state.get("guard_reason") in ("drive_auth_expired", "missing_target"):
                    state.pop("guard_reason", None)
                state["drive_stage"] = "running" if state.get("compute_state") == "running" else "finalizing"
            elif action == "accept":
                if state.get("compute_state") != "ended" or not request.get("final_gen"):
                    return False
                current = drive_status(state)
                receipt = current.get("receipt") or {}
                if (current.get("final_gen") != request["final_gen"]
                        or any(not request.get(k) or request[k] != receipt.get(k) for k in ("generation", "folder_id"))):
                    return False
                state["delivery_accepted"] = request["final_gen"]
                state.pop("drive_error", None)
            elif action in ("pushing_ckpt", "pushing_out"):
                if action == "pushing_out" and state.get("compute_state") != "ended":
                    return False
                # 退出后只认首次上传和断点转最终产物。重试、断点回执均不能续期。
                if state.get("compute_state") != "ended":
                    state["drive_stage"] = action
                elif _waiting_delivery(state, now):
                    state["drive_stage"] = action
                    _record_progress(state, action, now)
            else:
                return False
        elif request.get("limit"):
            state["task_limit"] = now
        elif state.get("guard_state") == "rescuing":
            if request.get("missing_target"):
                state["guard_reason"] = "missing_target"
            elif request.get("takeover"):
                end = state["rescue_started"] + RESULT_RESCUE_HARD_S
                if now >= end:
                    return False
                state["takeover_until"] = min(now + 120, end)
                state.setdefault("guard_reason", "result_unconfirmed")
        else:
            return False
        publish_guard_state(root, vm)
        return True


def guard_loop(root):
    import fcntl
    with (root / "guard.pid").open("a+", encoding="utf-8") as pidfile:
        fcntl.flock(pidfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pidfile.seek(0)
        pidfile.truncate()
        pidfile.write(str(os.getpid()))
        pidfile.flush()
        with locked(root):
            state = read_guard_state(root)
            sys.path.insert(0, state["worker_home"])
            _reader(state)
            state["guard_pid"] = os.getpid()
            publish_guard_state(root, state)
        while True:
            try:
                now = time.monotonic()
                state = read_guard_state(root)
                if state.get("release_claimed"):
                    if now < state.get("provider_claim_until", 0):
                        time.sleep(5)
                        continue
                    break
                _check_runtime_limit(root, now)
                claim_release(root, identity(state), now_mono=now)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            time.sleep(5)
        _release_runtime(root)


def _record_board_contact(root, resp, now):
    with locked(root):
        state = read_guard_state(root)
        state["board_seen"] = now
        if resp.get("idle_release_s") is not None:
            state["idle_release_s"] = resp["idle_release_s"]
            if resp.get("idle_elapsed_s") is not None:
                state["idle_since"] = state["board_seen"] - resp["idle_elapsed_s"]
            else:
                state.pop("idle_since", None)
        publish_guard_state(root, state)


def _archive_attempt(root, state, slot):
    archive_attempt(root, state, slot, sync_dir=_sync_dir)


def guarded_class(base, root):
    class GuardedEphemeralAgent(base):
        _private_workspace = hasattr(base, "_prepare_slot_cleanup")

        def _enqueue_pool_op(self, op, p):
            with self._lease_cv, locked(root):
                state = read_guard_state(root)
                if op == "pool_lease_start" and (state.get("rescue_owner") and state["rescue_owner"] != p.get("submitted_by")
                                                  or state.get("isolation_protocol") and disk_block(root)):
                    return {"ok": False, "rc": 2, "data": {"unexecuted": True}, "error": "实例保留未确认结果或磁盘余量不足"}
                if (state.get("release_claimed") or state["instance_id"] != self.instance_id
                        or (op == "pool_lease_start" and _stop_blocks_start(state))):
                    return {"ok": False, "rc": 2, "error": "实例已进入止损释放，禁止接单"}
                vm = state
                aid = p.get("attempt_id")
                if op == "pool_lease_reset":
                    if (recovery_protected(vm) or vm.get("rescue_owner")) and p.get("release"):
                        return {"ok": False, "rc": 2, "error": "实例保留未确认结果，禁止释卡"}
                    state = guard_slot(vm, aid)
                    old = self._active_slots.get(aid) or self._completed_slots.get(aid) or self._last_lease_identity or {}
                    if not self._active_slots and p.get("release") and not (
                            state.get("cleaned") and state.get("compute_state") == "ended"
                            and state.get("result_state") in ("not_required", "confirmed")):
                        return {"ok": False, "rc": 2, "error": "缺少本代清理或交付证明"}
                else:
                    old = self._active_lease or self._last_lease_identity or {}
                if not state or state["lease_gen"] != old.get("lease_gen", self._lease_gen) or any(
                    old.get(k) and old[k] != state[k] for k in ("lease_id", "attempt_id")
                ):
                    return {"ok": False, "rc": 2, "error": "看门狗租约代次不匹配"}
                if (op == "pool_lease_start" and p.get("sync_mode") == "auto" and aid not in self._slot_ops
                        and (bool(state.get("prepare_append")) != bool(p.get("append_slot")) or state.get("prepare") != p["attempt_id"]
                             or state.get("prepare_gen") != p.get("gen") or self._mono() >= state.get("prepare_until", 0))):
                    return {"ok": False, "rc": 2, "error": "本代输入尚未准备"}
                ack = super()._enqueue_pool_op(op, dict(p, sync_wait=False))
                if ack.get("ok"):
                    vm["control_seen"] = self._mono()
                    if p.get("idle_release_s") is not None:
                        vm["idle_release_s"] = p["idle_release_s"]
                    if ack["data"].get("idempotent"):
                        publish_guard_state(root, vm)
                        return ack
                    if op == "pool_lease_start":
                        vm.pop("cancelled_recovery", None)
                        vm.pop("cancel_identity", None)
                        vm.pop("cancel_verified_mono", None)
                        vm.pop("recovery_keep", None)
                        vm.pop("recovery", None)
                        bind = _append_slot if p.get("append_slot") else _bind
                        bind(vm, dict(p, ckpt_dir=os.path.join(self._safe_lease_dir(aid), "ckpt")), self._mono())
                    else:
                        # 同代撤权后原同步目录可能已移走，重试仍由 Agent 重新核实进程退出。
                        if state.get("sync_revoked") != p["gen"]:
                            state["compute_state"] = "ended" if state.get("cleaned") else "resetting"
                        state["lease_gen"] = p["gen"]
                        if p.get("autonomous_timeout"):
                            state["autonomous_timeout"] = True
                    publish_guard_state(root, vm)
                return ack

        def _prepare_workspace(self, slot, *, cold=False):
            path = super()._prepare_workspace(slot, cold=cold)
            if slot.get("workspace_id"):
                with locked(root):
                    vm = read_guard_state(root)
                    current = guard_slot(vm, slot["attempt_id"])
                    if current.get("attempt_id") != slot["attempt_id"] or vm.get("release_claimed"):
                        raise ValueError("登记工作区时租约已变化")
                    current["workspace_id"] = slot["workspace_id"]
                    publish_guard_state(root, vm)
            return path

        def _register_lease_queue(self, aid, *args):
            with locked(root):
                vm = read_guard_state(root)
                slot = guard_slot(vm, aid)
                if vm.get("release_claimed") or slot.get("attempt_id") != aid or slot.get("stop_requested"):
                    raise RuntimeError("租约已停止，禁止再次登记")
                return super()._register_lease_queue(aid, *args)

        def _remember_slot_groups(self, jobs, groups, aid):
            # 看门狗与 Agent 同一份持久化证据，进程重启或另一端先读到空快照也不能绕过。
            with locked(root):
                vm = read_guard_state(root)
                slot = guard_slot(vm, aid)
                if slot.get("attempt_id") != aid or slot.get("cleaned"):
                    return False
                for group in slot.get("stop_groups", []):
                    if group not in groups:
                        groups.append(group)
                valid = super()._remember_slot_groups(jobs, groups, aid)
                if groups != slot.get("stop_groups", []):
                    slot["stop_groups"] = groups
                    publish_guard_state(root, vm)
                return valid

        def _prepare_slot_cleanup(self, aid, al, expected, reason):
            with self._lease_cv, locked(root):
                vm = read_guard_state(root)
                state = guard_slot(vm, aid)
                if (not state.get("delivery_expired") or state.get("isolation_protocol") != 1
                        or state.get("sync_mode") != "auto" or state.get("compute_state") != "ended"
                        or state.get("result_state") not in ("pending", "failed") or vm.get("release_claimed")
                        or identity(state) != expected or self._active_slots.get(aid, {}).get("lease_gen") != expected[-1]
                        or vm.get("rescue_owner", al.get("submitted_by")) != al.get("submitted_by")
                        or state.get("stop_groups", []) != al.get("stop_groups", [])):
                    return False, reason
                if state.get("sync_revoked") != expected[-1]:
                    return None, "等待供给端撤销同步授权"
                if any(not s.get("cleaned") and s.get("submitted_by") != state.get("submitted_by") for s in guard_slots(vm)):
                    return None, "等待其他成员的槽位清理"
                with _drive_lock(root, self.instance_id) as acquired:
                    if not acquired:
                        return None, "等待旧同步退出"
                    _archive_attempt(root, state, al)
                    state["isolated_gen"] = state["execution_gen"]
                    vm["rescue_owner"] = state["submitted_by"]
                    publish_guard_state(root, vm)
                    return True, ""

        def _cleanup_lease_dir(self, ldir, work_dir=None, *, expected):
            aid = os.path.basename(ldir)
            with self._lease_cv, locked(root):
                vm = read_guard_state(root)
                state = guard_slot(vm, aid)
                al = self._active_slots.get(aid) or {}
                cur = (self.instance_id, al.get("attempt_id"), al.get("lease_id"), al.get("lease_gen"))
                if expected != cur or identity(state) != expected or vm.get("release_claimed"):
                    return False, "租约已变化，拒绝清理"
                if any(group not in al.get("stop_groups", []) for group in state.get("stop_groups", [])):
                    return False, "看门狗发现新的进程组，须重新核实退出"
                isolated = state.get("isolated_gen")
                if isolated:
                    if os.path.lexists(ldir) or state.get("sync_revoked") != expected[-1]:
                        return False, "隔离后发现原目录或租约变化"
                    try:
                        verify_archive(root, state, al)
                    except (OSError, ValueError):
                        return False, "隔离目录或清单核验失败"
                    result = state["result_state"]
                else:
                    result = "confirmed" if state.get("result_state") == "confirmed" else delivery(state, _reader(state))
                if not isolated and result not in ("confirmed", "not_required"):
                    return False, "交付状态未确认，拒绝清理租约目录"
                if vm.get("slot_states"):
                    vm["last_cleaned"] = aid
                state.update(drain_confirmed=True, cleaned=True, cleaned_at=self._mono())
                if isolated:
                    state.update(guard_state="idle", compute_state="ended")
                    state.pop("stop_requested", None)
                else:
                    decide_release(state, ("ended", result), now_mono=self._mono())
                if state.get("shared"):
                    al["guard_report"] = guard_report(state, self._mono())
                publish_guard_state(root, vm)
                # 从清理授权到真实删除共用文件锁，其他进程不能在中途切换代次。
                if isolated:
                    return True, ""
                ok, err = super()._cleanup_lease_dir(ldir, work_dir=work_dir)
                if not ok:
                    guard_slot(vm, aid).pop("cleaned", None)
                elif not state.get("stop_requested"):
                    return ok, err
                elif vm.get("slot_states"):
                    state.pop("stop_requested", None)
                elif _stop_blocks_start(vm):
                    return False, "止损后整机尚未排空，禁止复用"
                publish_guard_state(root, vm)
                return ok, err

        def _build_ephemeral_meta(self):
            with self._lease_cv, locked(root):
                meta = super()._build_ephemeral_meta()
                pl = meta["pool_lease"]
                pl["recovery_cancel_protocol"] = RECOVERY_CANCEL_PROTOCOL
                pl["recovery_protocol"] = RECOVERY_PROTOCOL
                vm = read_guard_state(root)
                changed = False
                disk = disk_block(root) if vm.get("isolation_protocol") else None
                for item in [pl] + pl.get("active_slots", []) + pl.get("completed_slots", []):
                    if disk is not None:
                        item["disk_block"] = disk
                    state = guard_slot(vm, item.get("attempt_id"))
                    if identity(item) != identity(state):
                        continue
                    before = state.copy()
                    if state.get("autonomous_timeout"):
                        item.update(autonomous_timeout=True, prev_gen=state["lease_gen"]-1)
                    if item.get("stage") == "start_failed" and item.get("start_safe") and not state.get("release_claimed"):
                        state.update(cleaned=True, compute_state="ended", result_state="not_required", guard_state="idle")
                    if item.get("stage") == "sync_failed" and not state.get("release_claimed") and state.get("sync_mode") != "auto":
                        state["drain_confirmed"] = True
                        decide_release(state, ("ended", "failed"), now_mono=self._mono())
                    if item.get("stage") == "cleaned" and not state.get("release_claimed"):
                        if state.get("result_state") == "unknown" and not state.get("require_drive_sync"):
                            state["result_state"] = "not_required"
                        state["cleaned"] = True
                        state["compute_state"] = "ended"
                        if state.get("result_state") in ("confirmed", "not_required"):
                            state["guard_state"] = "idle"
                            for key in ("guard_reason", "rescue_started", "takeover_until"):
                                state.pop(key, None)
                            if state.get("sync_mode") == "auto" and state.get("result_state") == "confirmed":
                                state["drive_stage"] = "confirmed"
                    changed |= state != before
                    item.update(guard_report(state, self._mono()))
                    if not self._private_workspace:
                        item.pop("isolation_protocol", None)
                pl.update(prepare_summary(vm))
                if changed:
                    publish_guard_state(root, vm)
                return meta

        def _wait_vm_delivery(self, slots):
            if read_guard_state(root).get("rescue_owner"):
                return False, "本机尚有未交付产物"
            return super()._wait_vm_delivery(slots)

        def _check_pool_deadlines(self):
            with self._lease_cv:
                state = read_guard_state(root)
                if not state.get("release_claimed"):
                    if self._warm_state == "warm_idle" and self._mono() < state.get("prepare_until", 0):
                        return False
                    unconfirmed = (
                        state.get("guard_state") == "rescuing"
                        or (
                            (state.get("sync_mode") == "auto" or state.get("require_drive_sync"))
                            and state.get("result_state") not in ("confirmed", "not_required")
                        )
                    )
                    if self._warm_state != "busy" and unconfirmed:
                        return False
            return super()._check_pool_deadlines()

        def _on_sync_response(self, resp):
            _record_board_contact(root, resp, self._mono())
            return super()._on_sync_response(resp)

        def _on_poll_response(self, resp):
            _record_board_contact(root, resp, self._mono())
            return super()._on_poll_response(resp)

        def _wait_drive_sync_converged(self, expected_aid="", strict_aid=False):
            current = guard_slot(read_guard_state(root), expected_aid)
            if current.get("sync_mode") == "off" and (not expected_aid or expected_aid == current["attempt_id"]):
                return True, ""
            if current.get("sync_mode") == "auto" and expected_aid and self._active_slots.get(expected_aid, {}).get("stage", self._lease_stage) != "exited":
                return False, "任务进程尚未确认退出"
            if not expected_aid:
                return super()._wait_drive_sync_converged(expected_aid, strict_aid)
            while True:
                with locked(root):
                    vm = read_guard_state(root)
                    state = guard_slot(vm, expected_aid)
                    if state.get("attempt_id") != expected_aid or vm.get("release_claimed"):
                        return False, "本代已结束"
                    state["drain_confirmed"] = True
                    state["require_drive_sync"] = True
                    result = delivery(state, _reader(state))
                    decide_release(state, ("ended", result), now_mono=self._mono())
                    expired = state.get("delivery_expired", False)
                    publish_guard_state(root, vm)
                self._wake_sync.set()
                if result == "confirmed":
                    return True, ""
                if not expired and len(self._active_slots) > 1:
                    # 同步在供给端继续，让出执行器处理邻槽的停止与超时。
                    return None, ""
                if expired or self._stop.wait(5):
                    return False, "本代交付未确认"

    return GuardedEphemeralAgent


def start(root, bundle, payload):
    """在远端内核启动单实例看门狗，等就绪后才允许拉起 Agent。"""
    with locked(root):
        if (root / "guard.json").exists():
            state = read_guard_state(root)
            if identity(state) != identity(payload) or state.get("release_claimed"):
                raise ValueError("实例已有其他租约")
            if state.get("guard_pid") and state["vm_launch_op_id"] == payload["vm_launch_op_id"]:
                import fcntl
                with (root / "guard.pid").open(encoding="utf-8") as pf:
                    try:
                        fcntl.flock(pf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        if int(pf.read()) == state["guard_pid"] and state.get("agent_pid"):
                            return state["guard_pid"]
            raise ValueError("实例启动中，等待复核")
        runpy.run_path(bundle)["extract_bundle"](bundle, payload["worker_home"])
        now = time.monotonic()
        state = {k: payload[k] for k in ("instance_id", "vm_launch_op_id", "host_id", "worker_home", "idle_release_s")}
        state.update(board_seen=now, guard_version=VERSION, accel=payload.get("accel"), high_mem=payload.get("high_mem"))
        _bind(state, payload, now)
        publish_guard_state(root, state)
        env = {k: os.environ[k] for k in ("PATH", "HOME", "TBE_RUNTIME_ADDR", "LANG") if k in os.environ}
        proc = subprocess.Popen([sys.executable, str(root / "guard.py"), "watch"], env=env, start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        if proc.poll() is not None:
            break
        if read_guard_state(root).get("guard_pid") == proc.pid:
            return proc.pid
        time.sleep(.05)
    raise ValueError("看门狗未就绪")


def _live_guard(root, state):
    import fcntl
    with (root / "guard.pid").open(encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return int(handle.read()) == state["guard_pid"]
    return False


def _recovery_matches(state, request):
    keys = ("instance_id", "host_id", "attempt_id", "lease_id", "job_id", "vm_launch_op_id",
            "project", "submitted_by", "execution_gen")
    return (not any(state.get(k) for k in ("shared", "slot_states", "release_claimed", "prepare"))
            and request["reset_gen"] == request["lease_gen"] == request["execution_gen"]+1
            and state["lease_gen"] in (request["execution_gen"], request["reset_gen"])
            and all(state.get(k) and state[k] == request[k] and type(state[k]) is type(request[k]) for k in keys))


def _recovery_compute(state):
    import labmon_agent as agent
    compute, result = inspect_attempt(state, require_empty=True)
    terminal = bool(state.get("terminal") or state.get("drain_confirmed"))
    # 只认冷启时的物理档位和本代绑定，恢复请求不能自报免检。
    cpu = state.get("accel") == "CPU" and state.get("is_cpu_only") is True and not state.get("gpu_used")
    if not terminal or compute != "ended" or (not cpu and not agent._check_vram_zero()[0]):
        raise ValueError("尚未证实任务退出或显存排空")
    return compute, result


def _recovery_evidence(root, state, request):
    if not _recovery_matches(state, request):
        raise ValueError("原租约已变更")
    used = state.get("gpu_used")
    try:
        compute, result = _recovery_compute(state)
    except (OSError, ValueError):
        # 探测、接管或结算复核失败时，只补记已发现的用卡证据。
        if not used and state.get("gpu_used"):
            publish_guard_state(root, dict(read_guard_state(root), gpu_used=True))
        raise
    decide_release(state, (compute, result), now_mono=time.monotonic())
    proof = {k: request[k] for k in RECOVERY_REQUEST}
    proof.update(guard_report(state, time.monotonic()))
    cleaned = state.get("cleaned")
    return dict(proof, agent_absent=False, terminal=True, compute_state=compute, gpu_clear=True, single_slot=True,
                release_claimed=False, recovery_protocol=RECOVERY_PROTOCOL,
                stage="cleaned" if cleaned else "exited", warm_state="warm_idle" if cleaned else "resetting")


def _check_previous_agent(state):
    pid = state.get("agent_pid")
    if type(pid) is not int or pid <= 1 or not state.get("agent_starttime"):
        raise ValueError("原进程身份不完整")
    try:
        Path("/proc/{}/stat".format(pid)).stat()
    except FileNotFoundError:
        Path("/proc/self/stat").stat()
        return
    raise ValueError("原进程仍在或进程号已被复用")


def _self_starttime():
    return int(Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19])


def _cancel_binding(state, request):
    previous = state.get("recovery")
    binding = [request["recovery_op_id"], request["generation"]]
    if previous and (previous[0] != binding[0] or previous[1] > binding[1]):
        raise ValueError("原恢复身份已变化")
    if not request.get("cancel_probe_id") or type(binding[1]) is not int:
        raise ValueError("缺少取消核验身份")
    return binding


def _cancel_evidence(root, state, request):
    _check_previous_agent(state)
    _verify_recovery_workspace(root, dict(state, lease_gen=request["reset_gen"]))
    held = state.get("drive_stage") == "expired" or any(state.get(k) for k in (
        "rescue_owner", "isolated_gen", "isolation_gen", "sync_revoked", "result_held", "sync_failed", "delivery_expired"))
    proof = _recovery_evidence(root, state, request)
    return dict(proof, recovery_cancel_protocol=RECOVERY_CANCEL_PROTOCOL, agent_absent=True,
                cancel_probe_id=request["cancel_probe_id"], sync_mode=state.get("sync_mode"), result_held=held)


def cancel_probe(root, request):
    """先封住原操作的迟到接管。探测失败仍保卡，不启动进程或清理目录。"""
    with locked(root):
        state = read_guard_state(root)
        if not _live_guard(root, state) or not _recovery_matches(state, request):
            raise ValueError("无法确认原看门狗")
        binding = _cancel_binding(state, request)
        state.update(cancelled_recovery=binding, recovery=binding, recovery_keep=True)
        state.pop("cancel_identity", None)
        publish_guard_state(root, state)
        proof = _cancel_evidence(root, state, request)
        state["cancel_verified_mono"] = time.monotonic()
        state["cancel_identity"] = {k: request[k] for k in (*RECOVERY_KEYS, "generation", "cancel_probe_id")}
        publish_guard_state(root, state)
        return proof


def _claim_cancel(root, state, expected, request, now):
    if not request or request != state.get("cancel_identity") or identity(state) != expected:
        return False
    if not 0 <= now - state.get("cancel_verified_mono", -PROOF_TTL) < PROOF_TTL:
        return False
    binding = state.get("cancelled_recovery")
    if not binding or binding != state.get("recovery") or binding[1] != request["generation"]:
        return False
    if not _live_guard(root, state) or not _recovery_matches(state, request):
        return False
    proof = _cancel_evidence(root, state, dict(request, recovery_op_id=binding[0]))
    required = "not_required" if state.get("sync_mode") == "off" else "confirmed"
    if proof["result_held"] or proof["result_state"] != required or state.get("sync_mode") not in ("auto", "off", "legacy"):
        return False
    state.pop("recovery")
    state.pop("recovery_keep")
    state.update(release_claimed=True, guard_state="releasing", provider_claim_until=now + 60)
    publish_guard_state(root, state)
    return True


def _claim_recovery(root, request, *, start):
    """探测与接管分别在原锁下核验。未提交清理前不以任何形式运行旧清单。"""
    with locked(root):
        state = read_guard_state(root)
        if not _live_guard(root, state) or not _recovery_matches(state, request):
            raise ValueError("无法确认原看门狗")
        if state.get("cancelled_recovery"):
            raise ValueError("原恢复已永久取消")
        _check_previous_agent(state)
        binding = [request["recovery_op_id"], request["generation"]]
        previous = state.get("recovery")
        if previous and previous[0] == binding[0] and previous[1] > binding[1]:
            raise ValueError("恢复探测已过期")
        if start and previous != binding:
            raise ValueError("恢复代次不匹配")
        state.update(recovery_keep=True, recovery=binding)
        publish_guard_state(root, state)
        _verify_recovery_workspace(root, dict(state, lease_gen=request["reset_gen"]))
        proof = _recovery_evidence(root, state, request)
        if start:
            state.update(agent_pid=os.getpid(), agent_starttime=_self_starttime(), lease_gen=request["reset_gen"])
        publish_guard_state(root, state)
        return dict(proof, agent_absent=not start)


def _recovery_slot(root, state):
    aid = state["attempt_id"]
    directory = root.parent.parent / "leases" / aid
    slot = {k: state[k] for k in ("attempt_id", "lease_id", "lease_gen", "submitted_by", "project")}
    slot.update(lease_dir=str(directory), stop_groups=state.get("stop_groups", []),
                workspace_id=tuple(state["workspace_id"]), stage="exited")
    for name in ("work", "out", "ckpt"):
        slot[name + "_dir"] = str(directory / name)
    verify_archive(root, state, slot, allow_source=True)
    return slot


def _verify_recovery_workspace(root, state):
    if not state.get("cleaned") or state.get("isolated_gen"):
        _recovery_slot(root, state)
    elif os.path.lexists(root.parent.parent / "leases" / state["attempt_id"]):
        raise ValueError("原工作区尚未清理")


def _recover_cleanup(root, obj, state, proof):
    """目录必须命中启动时记录的设备号和 inode。未交付时只走同代撤权隔离。"""
    if state.get("cleaned"):
        return
    slot = _recovery_slot(root, state)
    aid = slot["attempt_id"]
    obj._active_slots[aid] = slot
    expected = identity(state)
    if proof["result_state"] not in ("confirmed", "not_required"):
        ok, _ = obj._prepare_slot_cleanup(aid, slot, expected, "等待同代撤权")
        if not ok:
            return
    obj._withdraw_slot(slot["work_dir"])
    obj._clear_pool_drain()
    ok, _ = obj._cleanup_lease_dir(slot["lease_dir"], work_dir=slot["work_dir"], expected=expected)
    if ok:
        obj._active_slots.clear()


def _resume_agent(obj, response, state):
    obj.http.set_token(response["agent_token"])
    obj._last_lease_identity = {k: state[k] for k in ("attempt_id", "lease_id", "lease_gen", "project")}
    obj._lease_stage = "cleaned"
    return obj.run_ephemeral()


def _recovery_sync(obj, proof):
    try:
        return obj.http.request("POST", "/api/agent/sync", body={"recovery_receipt": proof}, timeout=15)
    except (OSError, ValueError, http.client.HTTPException):
        return 0, {}


def _recovery_loop(root, obj, request, wait):
    admitted = False
    deadline = time.monotonic()+175
    while time.monotonic() < deadline:
        with locked(root):
            state = read_guard_state(root)
            if state.get("agent_pid") != os.getpid() or not _live_guard(root, state):
                return 2
            _verify_recovery_workspace(root, state)
            proof = _recovery_evidence(root, state, request)
            publish_guard_state(root, state)
        if not admitted:
            proof["stage"] = "exited"
        code, response = _recovery_sync(obj, proof)
        if code in (401, 403, 409):
            return 2
        if code == 200 and response.get("agent_token") and state.get("cleaned"):
            return _resume_agent(obj, response, state)
        if code == 200:
            admitted = response.get("reconciling") is True
            if admitted and response.get("cleanup") is True:
                _recover_cleanup(root, obj, state, proof)
        wait(5)
    return 2


def recover_agent(root, agent, state, request, *, wait=time.sleep):
    """凭据从专用管道读取，核验前只提交回执，不进入常规同步与轮询循环。"""
    _claim_recovery(root, request, start=True)
    cls = guarded_class(agent.EphemeralAgent, root)
    url = request["board_url"]
    token = request.pop("recovery_token")
    obj = cls([url], state["project"], state["host_id"], "", agent_token=token,
              instance_id=state["instance_id"], colab_pool=request["pool_id"], lease_gen=request["reset_gen"],
              worker_dir=os.path.dirname(state["worker_home"]), worker_home=state["worker_home"], keep_vm=True,
              idle_release_s=state["idle_release_s"], accel=state.get("accel"), high_mem=state.get("high_mem"))
    obj.http = agent._HttpClient([url], token, redirect_handler=_NoRedirect())
    return _recovery_loop(root, obj, request, wait)


def main():
    root = Path(__file__).resolve().parent
    if sys.argv[1] == "watch":
        guard_loop(root)
        return 0
    state = read_guard_state(root)
    sys.path.insert(0, state["worker_home"])
    os.environ.pop("TBE_RUNTIME_ADDR", None)
    import labmon_agent as agent
    if sys.argv[1] == "cancel_probe":
        print(json.dumps(cancel_probe(root, json.load(sys.stdin))))
        return 0
    if sys.argv[1] == "probe":
        print(json.dumps(_claim_recovery(root, json.load(sys.stdin), start=False)))
        return 0
    if sys.argv[1] == "recover":
        return recover_agent(root, agent, state, json.load(sys.stdin))
    return agent.main(sys.argv[2:], ephemeral_cls=guarded_class(agent.EphemeralAgent, root))


if __name__ == "__main__":
    sys.exit(main())
