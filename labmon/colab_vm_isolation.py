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
                 is_cpu_only=payload.get("is_cpu_only") is True,
                 execution_gen=payload.get("gen", payload.get("lease_gen")),
                 workspace_protocol=2 if capable else 1, sync_mode=payload.get("sync_mode"), attempt_id=payload["attempt_id"], lease_id=payload["lease_id"],
                 lease_gen=payload.get("gen", payload.get("lease_gen")), guard_state="active",
                 compute_state="starting", result_state="unknown", require_drive_sync=bool(payload.get("require_drive_sync")),
                 project=payload.get("project"), submitted_by=payload.get("submitted_by"), jobs_name=payload.get("jobs_name"),
                 idle_release_s=payload.get("idle_release_s", state.get("idle_release_s", 0)),
                 ckpt_dir=payload["ckpt_dir"])
    for key in ("workspace_id", "forced_end", "stop_requested", "stop_groups", "withdrawn_at", "cleaned_ids", "cleaned_roots",
                "cleaned", "drain_confirmed", "idle_since", "rescue_started", "guard_reason", "task_limit", "terminal", "cursor", "takeover_until"):
        state.pop(key, None)
    if payload.get("task_deadline_s"):
        state["task_limit"] = now + payload["task_deadline_s"]


def cancel_guard_summary(launch, prepare, gen, records, target=None):
    """看门狗发出和看板接收共用相同的字段、笔数和长度上限。"""
    if not isinstance(launch, str) or len(launch) > 128:
        return {}
    recent = ()
    if isinstance(records, dict):
        recent = [(target, records.get(target))] if target else list(records.items())[-4:]
    cancelled = {k: v for k, v in recent if isinstance(k, str) and len(k) <= 128 and type(v) is int}
    return {"cancel_guard": dict(launch=launch, prepare=str(prepare or "")[:128],
                                 gen=gen if type(gen) is int else None, cancelled=cancelled)}


def prepare_summary(state, target=None):
    """心跳只回传最近四笔，供给端可单查目标。"""
    if state.get("release_claimed") or not (state.get("cancelled_prepares") or state.get("prepare")):
        return {}
    return cancel_guard_summary(state.get("vm_launch_op_id"), state.get("prepare"),
                                state.get("prepare_gen"), state.get("cancelled_prepares"), target)


def _cancel_clear(reply, aid):
    slots = reply.get("slots", [])
    if reply.get("release_claimed") or not isinstance(slots, list):
        return False
    # 回执外层尝试号指撤销对象，实例快照外层尝试号指当前槽。
    if reply.get("state") != "prepare_cancelled" and reply.get("attempt_id") == aid and reply.get("cleaned") is not True:
        return False
    return all(isinstance(s, dict) and s.get("attempt_id") and s["attempt_id"] != aid for s in slots)


def cancel_proven(reply, launch, aid, gen):
    """仅接受原启动号的目标代次记录，当前准备、活跃槽和释放声明均优先阻断。"""
    proof = reply.get("cancel_guard")
    if not isinstance(proof, dict) or not _cancel_clear(reply, aid):
        return False
    records = proof.get("cancelled")
    if not isinstance(records, dict) or type(records.get(aid)) is not int:
        return False
    return (bool(launch) and proof.get("launch") == launch and type(gen) is int and gen > 0
            and records[aid] == gen and isinstance(proof.get("prepare"), str) and proof["prepare"] != aid)


def guard_report(state, now):
    out = {k: state[k] for k in ("guard_version", "guard_state", "result_state", "guard_reason") if k in state}
    out.update(prepare_summary(state))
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


def verify_archive(root, state, slot, *, allow_source=False):
    """源与目标只能有一处持有启动时登记的工作区。已记隔离后不允许退回源目录。"""
    import labmon_agent as agent
    iid, aid, gen = state["instance_id"], state["attempt_id"], state["execution_gen"]
    isolated = state.get("isolated_gen", gen)
    if (not re.fullmatch(r"[a-zA-Z0-9_-]+", iid) or not agent._ATTEMPT_ID_RE.fullmatch(aid)
            or type(gen) is not int or type(isolated) is not int or isolated != gen
            or type(state["lease_gen"]) is not int or not 0 < gen < state["lease_gen"]
            or type(state.get("job_id")) is not int or state["job_id"] <= 0 or not state.get("vm_launch_op_id")
            or any(slot.get(k) != state[k] for k in ("attempt_id", "lease_id", "lease_gen", "submitted_by", "project"))):
        raise ValueError("隔离身份非法")
    base = root.parent.parent.resolve()
    source = base / "leases" / aid
    target = base / "rescue" / iid / aid / str(gen)
    try:
        source.lstat()
    except FileNotFoundError:
        current = target
    else:
        if not allow_source or "isolated_gen" in state or os.path.lexists(target):
            raise ValueError("隔离后原目录仍存在")
        current = source
    stat = current.stat()
    if (source.parent.resolve() != source.parent or current.resolve() != current
            or (stat.st_dev, stat.st_ino) != slot.get("workspace_id")
            or Path(slot["lease_dir"]) != source or state["ckpt_dir"] != str(source / "ckpt")
            or any(Path(slot[k + "_dir"]) != source / k or (current / k).resolve() != current / k
                   or not (current / k).is_dir() for k in ("work", "out", "ckpt"))
            or not slot.get("submitted_by")):
        raise ValueError("无法证明租约目录归属")
    if current == target:
        _check_manifest(target / "manifest.json", state)
    return source, target, current == target


def _manifest_identity(state):
    fields = {k: state[k] for k in DRIVE_KEYS + ("execution_gen", "submitted_by", "project")}
    fields["reset_gen"] = state["lease_gen"]
    return fields


def _check_manifest(path, state, *, sync=False):
    if path.is_symlink() or not path.is_file():
        raise ValueError("缺少隔离清单或路径改道")
    with path.open(encoding="utf-8") as stream:
        data = json.load(stream)
        if not isinstance(data, dict) or any(k not in data or type(data[k]) is not type(v) or data[k] != v
                                            for k, v in _manifest_identity(state).items()):
            raise ValueError("隔离清单身份不匹配")
        if sync:
            os.fsync(stream.fileno())


def _prepare_manifest(path, state):
    if os.path.lexists(path):
        _check_manifest(path, state, sync=True)
        return
    manifest = _manifest_identity(state)
    manifest.update(isolated_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    rc=state.get("rc"), result_state=state.get("result_state"))
    with path.open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream)
        stream.flush()
        os.fsync(stream.fileno())


def archive_attempt(root, state, slot, *, sync_dir):
    """清单已写可续移，目录已移可补回执。冲突或归属不明时保留现场。"""
    source, target, moved = verify_archive(root, state, slot, allow_source=True)
    if "isolated_gen" in state:
        return
    if not moved:
        parent = source.parent.parent
        for key in target.parent.relative_to(parent).parts:
            parent = parent / key
            parent.mkdir(mode=0o700, exist_ok=True)
            if parent.resolve() != parent or parent.stat().st_dev != slot["workspace_id"][0]:
                raise ValueError("隔离目录不能改道或跨盘")
            sync_dir(parent.parent)
        if any(parent.iterdir()):
            raise ValueError("隔离目标冲突")
        _prepare_manifest(source / "manifest.json", state)
        sync_dir(source)
        source.rename(target)
    sync_dir(target.parent)
    sync_dir(source.parent)
