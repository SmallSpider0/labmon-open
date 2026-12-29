"""Colab 租约身份、隔离回执与同盘归档。随看门狗合成单文件下发。"""
import datetime
import json
import os
from pathlib import Path
import re

DRIVE_KEYS = ("instance_id", "attempt_id", "job_id", "lease_id", "lease_gen", "vm_launch_op_id")
IDENTITY = ("instance_id", "attempt_id", "lease_id", "lease_gen")
RESULT_RESCUE_S = 1500
RESULT_RESCUE_HARD_S = 1800


def identity(state):
    return tuple(state.get(k) for k in IDENTITY)


def guard_slots(state):
    """同一把锁下持久化所有槽的交付证据，旧实例沿用根记录。"""
    return list(state["slot_states"].values()) if state.get("slot_states") else [state]


def guard_slot(state, aid):
    if state.get("slot_states"):
        return state["slot_states"].get(aid, {})
    return state


def _bind(state, payload, now):
    for key in ("prepare", "prepare_until", "prepare_append", "prepare_gen", "cancelled_prepares", "autonomous_timeout",
                "drive_error", "sync_fail_count", "drive_stage", "delivery_expired", "delivery_accepted", "progress_until", "progress_action"):
        state.pop(key, None)
    for key in ("sync_revoked", "isolated_gen", "rc"):
        state.pop(key, None)
    capable = type(payload.get("job_id")) is int and payload["job_id"] > 0 and payload.get("submitted_by")
    state.update(isolation_protocol=1 if capable else 0, job_id=payload.get("job_id"),
                 execution_gen=payload.get("gen", payload.get("lease_gen")),
                 workspace_protocol=2 if capable else 1, sync_mode=payload.get("sync_mode"), attempt_id=payload["attempt_id"], lease_id=payload["lease_id"],
                 lease_gen=payload.get("gen", payload.get("lease_gen")), guard_state="active",
                 compute_state="starting", result_state="unknown", require_drive_sync=bool(payload.get("require_drive_sync")),
                 project=payload.get("project"), submitted_by=payload.get("submitted_by"), jobs_name=payload.get("jobs_name"),
                 idle_release_s=payload.get("idle_release_s", state.get("idle_release_s", 0)),
                 ckpt_dir=payload["ckpt_dir"])
    for key in ("forced_end", "stop_requested", "stop_groups", "withdrawn_at", "cleaned_ids", "cleaned_roots",
                "cleaned", "drain_confirmed", "idle_since", "rescue_started", "guard_reason", "task_limit", "terminal", "cursor", "takeover_until"):
        state.pop(key, None)
    if payload.get("task_deadline_s"):
        state["task_limit"] = now + payload["task_deadline_s"]


def guard_report(state, now):
    out = {k: state[k] for k in ("guard_version", "guard_state", "result_state", "guard_reason") if k in state}
    out["sync_protocol"] = 1
    if state.get("isolation_protocol") == 1:
        out["isolation_protocol"] = 1
    if state.get("isolated_gen"):
        out.update(isolated_gen=state["isolated_gen"], job_id=state["job_id"], vm_launch_op_id=state["vm_launch_op_id"])
    if state.get("sync_mode") == "auto":
        out["sync_fail_count"] = state.get("sync_fail_count", 0)
        out["drive_stage"] = state.get("drive_stage", "running")
    if state.get("rescue_started") is not None:
        elapsed = now - state["rescue_started"]
        out.update(rescue_rem_s=max(0, int(RESULT_RESCUE_S - elapsed)),
                   rescue_hard_rem_s=max(0, int(RESULT_RESCUE_HARD_S - elapsed)))
    return out


def disk_block(root):
    """隔离目录与租约同盘。按整数可用字节判定，临界值仍可接单。"""
    try:
        stat = os.statvfs(root.parent.parent)
    except OSError:
        return "unknown"
    total = stat.f_blocks * stat.f_frsize
    if total <= 0:
        return "unknown"
    return "low" if stat.f_bavail * stat.f_frsize < max(10 << 30, (total + 9) // 10) else ""


def _sync_dir(directory):
    fd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def archive_attempt(root, state, slot, *, sync_dir):
    """整份租约原子移交。目标冲突、跨盘、路径改道或清单落盘失败都停止，不复制或删除。"""
    import labmon_agent as agent
    iid, aid, gen = state["instance_id"], state["attempt_id"], state["execution_gen"]
    if (not re.fullmatch(r"[a-zA-Z0-9_-]+", iid) or not agent._ATTEMPT_ID_RE.fullmatch(aid)
            or type(gen) is not int or not 0 < gen < state["lease_gen"]):
        raise ValueError("隔离身份非法")
    base = root.parent.parent.resolve()
    source = base / "leases" / aid
    stat = source.stat()
    if (source.resolve() != source or (stat.st_dev, stat.st_ino) != slot.get("workspace_id")
            or Path(slot["lease_dir"]) != source or state["ckpt_dir"] != str(source / "ckpt")
            or any(Path(slot[k + "_dir"]) != source / k or (source / k).resolve() != source / k
                   or not (source / k).is_dir() for k in ("work", "out", "ckpt"))
            or not slot.get("submitted_by") or slot["submitted_by"] != state.get("submitted_by")
            or slot["project"] != state.get("project")):
        raise ValueError("无法证明租约目录归属")
    parent = base
    for key, reuse in (("rescue", True), (iid, True), (aid, False)):
        parent = parent / key
        parent.mkdir(mode=0o700, exist_ok=reuse)
        if parent.resolve() != parent or parent.stat().st_dev != stat.st_dev:
            raise ValueError("隔离目录不能改道或跨盘")
        sync_dir(parent.parent)
    manifest = {k: state.get(k) for k in DRIVE_KEYS + ("execution_gen", "rc", "result_state", "submitted_by", "project")}
    manifest.update(isolated_at=datetime.datetime.now(datetime.timezone.utc).isoformat(), reset_gen=state["lease_gen"])
    with (source / "manifest.json").open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream)
        stream.flush()
        os.fsync(stream.fileno())
    sync_dir(source)
    source.rename(parent / str(gen))
    sync_dir(parent)
    sync_dir(source.parent)
