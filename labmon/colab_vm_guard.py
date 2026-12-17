"""按需下发的 Colab 实例看门狗。仅依赖标准库和本机已解包的 worker。"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time
import urllib.parse
import urllib.request

VERSION = 1
IDENTITY = ("instance_id", "attempt_id", "lease_id", "lease_gen")
RESULT_RESCUE_S = 1500
RESULT_RESCUE_HARD_S = 1800


def identity(state):
    return tuple(state.get(k) for k in IDENTITY)


@contextlib.contextmanager
def locked(root):
    import fcntl
    with (root / "guard.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read_guard_state(root):
    return json.loads((root / "guard.json").read_text(encoding="utf-8"))


def publish_guard_state(root, state):
    tmp = root / "guard.tmp"
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(root / "guard.json")


def guard_report(state, now):
    out = {k: state[k] for k in ("guard_version", "guard_state", "result_state", "guard_reason") if k in state}
    out["sync_protocol"] = 1
    if state.get("sync_mode") == "auto":
        out["drive_stage"] = state.get("drive_stage", "running")
    if state.get("rescue_started") is not None:
        elapsed = now - state["rescue_started"]
        out.update(rescue_rem_s=max(0, int(RESULT_RESCUE_S - elapsed)),
                   rescue_hard_rem_s=max(0, int(RESULT_RESCUE_HARD_S - elapsed)))
    return out


def delivery(state, reader):
    """借用原 Agent 零等待的交付判断；同代已确认或发现标记后即使文件丢失也不能降级。"""
    if state.get("sync_mode") == "off":
        return "not_required"
    if state.get("result_state") == "confirmed":
        return "confirmed"
    ckpt = Path(reader.ckpt_dir)
    required = state.get("require_drive_sync") or any((ckpt / f).exists() for f in (".sync_state.json", ".sync_token"))
    if not required:
        return "not_required"
    state["require_drive_sync"] = True
    ds = reader._read_drive_sync_state() or {}
    if ds.get("stage") == "error" or ds.get("ckpt_err_kind"):
        return "failed"
    if len({ds.get(k) or "" for k in ("observed_token", "committed_token", "final_token")}) != 1:
        return "pending"
    ok, _ = reader._wait_drive_sync_converged(state["attempt_id"], strict_aid=True)
    if state.get("sync_mode") == "auto":
        if not ok or not ds.get("final_gen") or not state.get("delivery_accepted"):
            return "failed" if state.get("drive_error") else "pending"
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
        with (ckpt / ".sync_token").open(encoding="utf-8") as stream:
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


def _terminal_usage(path, state):
    if state.get("terminal"):
        return True
    try:
        with path.open("rb") as stream:
            stream.seek(state.get("cursor", 0))
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                state["cursor"] = stream.tell()
                row = json.loads(line)
                if row.get("attempt_id") == state["attempt_id"] and "rc" in row and row.get("t1"):
                    state["terminal"] = True
                    return True
    except (OSError, ValueError):
        pass
    return False


def _compute_still_live(reader, state):
    """stop 只通知 worker 退出，旧快照可能永久保留。复核本机 worker 与本代任务组。"""
    from worker import common, osutil
    if common.alive(common.read_pid(os.path.join(reader._host_dir(), "worker.pid")), ("labmon_worker",)):
        return True
    # worker 退出后再取最后一份快照，避免漏掉停机期间刚登记的任务。
    for job in (reader._read_status_local() or {}).get("running", []):
        pid = job.get("pid")
        if job.get("attempt_id") != state["attempt_id"] or not isinstance(pid, int) or pid <= 1:
            return True
        start = common.pstart(pid)
        if start is not None and job.get("pstart") and start != job["pstart"]:
            continue
        if osutil.is_pgrp_alive(pid):
            return True
    return False


def inspect_attempt(state):
    reader = _reader(state)
    if state.get("forced_end"):
        if _compute_still_live(reader, state):
            return "running", "unknown"
        return "ended", state["result_state"] if state.get("cleaned") else delivery(state, reader)
    status = reader._read_status_local()
    if status and (status.get("running") or status.get("waiting")):
        return "running", "unknown"
    if state.get("cleaned"):
        return "ended", state["result_state"]
    if state.get("drain_confirmed"):
        return "ended", delivery(state, reader)
    if not status or not _terminal_usage(Path(reader._host_dir()) / "usage.jsonl", state):
        return "unknown", "unknown"
    if reader._inspect_live_queues(status)[0] or any(not q.get("empty") for q in status.get("queues", [])):
        return "running", "unknown"
    return "ended", delivery(state, reader)


def decide_release(state, evidence, *, now_mono):
    compute, result = evidence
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
            if (result == "pending" and not state.get("drive_error")
                    and state.get("guard_state") != "rescuing"
                    and now_mono < min(start + RESULT_RESCUE_S, state.get("progress_until", start+180))):
                state["guard_state"] = "active"
                if state.get("drive_stage") not in ("pushing_ckpt", "pushing_out"):
                    state["drive_stage"] = "finalizing"
                return False
            state["drive_stage"] = "rescuing" if now_mono < start + RESULT_RESCUE_HARD_S else "expired"
    if result not in ("confirmed", "not_required"):
        state.pop("idle_since", None)
        state.update(guard_state="rescuing", guard_reason=state.get("guard_reason") or "result_unconfirmed")
        start = state.setdefault("rescue_started", now_mono)
        return now_mono >= start + RESULT_RESCUE_HARD_S and now_mono >= state.get("takeover_until", 0)
    state["guard_state"] = "idle"
    for key in ("guard_reason", "rescue_started", "takeover_until"):
        state.pop(key, None)
    start = state.setdefault("idle_since", now_mono)
    return now_mono >= max(start + state["idle_release_s"] + 120, state.get("prepare_until", 0))


def claim_release(root, expected, *, now_mono, inspect=inspect_attempt, immediate=False):
    """与启动受理共用文件锁。先占释放权，再做网络请求。"""
    with locked(root):
        state = read_guard_state(root)
        if identity(state) != expected or state.get("release_claimed") or now_mono < state.get("prepare_until", 0):
            return False
        before = state.copy()
        evidence = inspect(state)
        due = decide_release(state, evidence, now_mono=now_mono)
        if due or (immediate and evidence[0] == "ended" and evidence[1] in ("confirmed", "not_required")):
            state.update(release_claimed=True, guard_state="releasing")
            if immediate:
                state["provider_claim_until"] = now_mono + 60
        if state != before:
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
    status = reader._read_status_local() or {}
    jobs = status.get("running", [])
    for row in jobs:
        if row.get("attempt_id") != state["attempt_id"] or not row.get("pstart"):
            return False
    script = Path(reader.worker_home) / "labmon_worker.py"
    env = dict(os.environ, LABMON_HOME=reader.worker_home, LABMON_DATA_ROOT=str(script.parent.parent))
    env.pop("TBE_RUNTIME_ADDR", None)
    cmd = [sys.executable, str(script)]
    if jobs:
        subprocess.run(cmd + ["override", "add", "drain", "--host", reader.host_id], timeout=20, env=env)
    for row in jobs:
        if not agent._kill_pgrp(row["pid"], pstart=row["pstart"], worker_home=reader.worker_home):
            return False
    # 使用该实例独立目录的 worker 停止入口，让 worker 自行收回保活。
    return subprocess.run(cmd + ["stop", "--host", reader.host_id], timeout=20, env=env).returncode == 0


def _check_runtime_limit(root, now):
    with locked(root):
        state = read_guard_state(root)
        if state.get("release_claimed") or state.get("compute_state") == "ended":
            return
        if now < min(state["board_seen"] + 3600, state.get("task_limit", float("inf"))):
            return
        state["stop_requested"] = True
        state["guard_reason"] = "runtime_limit"
        publish_guard_state(root, state)
    if stop_owned_compute(state):
        with locked(root):
            cur = read_guard_state(root)
            if identity(cur) == identity(state):
                cur["forced_end"] = True
                publish_guard_state(root, cur)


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
    stop_owned_compute(state)


def _cancel_prepare(root, state, aid):
    """持有看门狗锁，等独立同步进程退出后才确认撤销。同一物理代次拒绝迟到的旧请求。"""
    import fcntl
    if not aid or state.get("prepare") not in (None, aid):
        return False
    path = root.parent.parent / ("drive-" + state["instance_id"] + ".lock")
    with path.open("a", encoding="utf-8") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        state.pop("prepare", None)
        state.pop("prepare_until", None)
        cancelled = state.setdefault("cancelled_prepares", [])
        if aid not in cancelled:
            cancelled.append(aid)
        publish_guard_state(root, state)
        return True


def update_control(root, request, now):
    """接管必须命中启动身份和当前租约。仅在常规抢救窗内登记，绝不滚动延长硬窗。"""
    with locked(root):
        state = read_guard_state(root)
        if (identity(state) != identity(request) or state.get("vm_launch_op_id") != request.get("vm_launch_op_id")
                or state.get("release_claimed")):
            return False
        cancel = request.get("drive_action") == "cancel_prepare"
        if request.get("prepare") or cancel:
            if (not state.get("cleaned") or state.get("guard_state") != "idle"
                    or request.get("next_gen") != state["lease_gen"]+1 or state.get("stop_requested")):
                return False
            if state.get("compute_state") != "ended":
                return False
            if cancel:
                return _cancel_prepare(root, state, request.get("cancel_attempt_id"))
            if request["prepare"] in state.get("cancelled_prepares", ()):
                return False
            if state.get("prepare") != request["prepare"]:
                if now < state.get("prepare_until", 0):
                    return False
                state.update(prepare=request["prepare"], prepare_until=now+420)
        elif request.get("drive_action"):
            if state.get("sync_mode") != "auto" or state.get("cleaned") or state.get("result_state") == "confirmed":
                return False
            if now >= state.get("rescue_started", float("inf")) + RESULT_RESCUE_HARD_S:
                return False
            action = request["drive_action"]
            if action == "failed":
                state["drive_error"] = True
                if request.get("guard_reason") == "drive_auth_expired":
                    state["guard_reason"] = "drive_auth_expired"
            elif action == "checkpointed":
                state.pop("drive_error", None)
                state.pop("progress_until", None)
                if state.get("guard_reason") == "drive_auth_expired":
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
                state.update(drive_stage=action, progress_until=now+360)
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
                state["guard_reason"] = "result_unconfirmed"
        else:
            return False
        publish_guard_state(root, state)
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
                if claim_release(root, identity(state), now_mono=now):
                    break
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            time.sleep(5)
        _release_runtime(root)


def _bind(state, payload, now):
    for key in ("prepare", "prepare_until", "cancelled_prepares", "autonomous_timeout", "drive_error", "drive_stage", "delivery_accepted", "progress_until"):
        state.pop(key, None)
    state.update(sync_mode=payload.get("sync_mode"), attempt_id=payload["attempt_id"], lease_id=payload["lease_id"],
                 lease_gen=payload.get("gen", payload.get("lease_gen")), guard_state="active",
                 compute_state="starting", result_state="unknown", require_drive_sync=bool(payload.get("require_drive_sync")),
                 project=payload.get("project"), submitted_by=payload.get("submitted_by"),
                 idle_release_s=payload.get("idle_release_s", state.get("idle_release_s", 0)),
                 ckpt_dir=payload["ckpt_dir"])
    for key in ("cleaned", "drain_confirmed", "idle_since", "rescue_started", "guard_reason", "task_limit", "terminal", "cursor", "takeover_until"):
        state.pop(key, None)
    if payload.get("task_deadline_s"):
        state["task_limit"] = now + payload["task_deadline_s"]


def guarded_class(base, root):
    class GuardedEphemeralAgent(base):
        def _enqueue_pool_op(self, op, p):
            with self._lease_cv, locked(root):
                state = read_guard_state(root)
                if state.get("release_claimed") or state.get("stop_requested") or state["instance_id"] != self.instance_id:
                    return {"ok": False, "rc": 2, "error": "实例已进入止损释放，禁止接单"}
                old = self._active_lease or self._pending_lease or self._last_lease_identity or {}
                if state["lease_gen"] != self._lease_gen or any(
                    old.get(k) and old[k] != state[k] for k in ("lease_id", "attempt_id")
                ):
                    return {"ok": False, "rc": 2, "error": "看门狗租约代次不匹配"}
                if (op == "pool_lease_start" and p.get("sync_mode") == "auto" and p["gen"] > self._lease_gen
                        and (state.get("prepare") != p["attempt_id"] or self._mono() >= state.get("prepare_until", 0))):
                    return {"ok": False, "rc": 2, "error": "本代输入尚未准备"}
                ack = super()._enqueue_pool_op(op, dict(p, sync_wait=False))
                if ack.get("ok") and not ack["data"].get("idempotent"):
                    if op == "pool_lease_start":
                        _bind(state, dict(p, ckpt_dir=os.path.join(self._safe_lease_dir(p["attempt_id"]), "ckpt")), self._mono())
                    else:
                        state.update(lease_gen=p["gen"], compute_state="resetting")
                        if p.get("autonomous_timeout"):
                            state["autonomous_timeout"] = True
                    publish_guard_state(root, state)
                return ack

        def _cleanup_lease_dir(self, ldir, work_dir=None):
            marked_cleaned = False
            expected = None
            with self._lease_cv, locked(root):
                state = read_guard_state(root)
                al = self._active_lease or self._pending_lease or self._last_lease_identity or {}
                cur = (self.instance_id, al.get("attempt_id"), al.get("lease_id"), self._lease_gen)
                if identity(state) == cur and not state.get("release_claimed"):
                    result = "confirmed" if state.get("result_state") == "confirmed" else delivery(state, _reader(state))
                    if result not in ("confirmed", "not_required"):
                        return False, "交付状态未确认，拒绝清理租约目录"
                    state["drain_confirmed"] = True
                    decide_release(state, ("ended", result), now_mono=self._mono())
                    state["cleaned"] = True
                    publish_guard_state(root, state)
                    marked_cleaned = True
                    expected = cur
            ok, err = super()._cleanup_lease_dir(ldir, work_dir=work_dir)
            if not ok and marked_cleaned:
                with self._lease_cv, locked(root):
                    state = read_guard_state(root)
                    if identity(state) == expected and not state.get("release_claimed"):
                        state.pop("cleaned", None)
                        publish_guard_state(root, state)
            return ok, err

        def _build_ephemeral_meta(self):
            with self._lease_cv, locked(root):
                meta = super()._build_ephemeral_meta()
                pl = meta["pool_lease"]
                state = read_guard_state(root)
                if identity(pl) == identity(state):
                    before = state.copy()
                    if state.get("autonomous_timeout"):
                        pl.update(autonomous_timeout=True, prev_gen=state["lease_gen"]-1)
                    if pl["stage"] == "start_failed" and pl.get("start_safe") and not state.get("release_claimed"):
                        state.update(cleaned=True, compute_state="ended", result_state="not_required", guard_state="idle")
                        state.setdefault("idle_since", self._mono())
                    if pl["stage"] == "sync_failed" and not state.get("release_claimed") and state.get("sync_mode") != "auto":
                        state["drain_confirmed"] = True
                        decide_release(state, ("ended", "failed"), now_mono=self._mono())
                    if pl["stage"] == "cleaned" and not state.get("release_claimed"):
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
                            state.setdefault("idle_since", self._mono())
                    if state != before:
                        publish_guard_state(root, state)
                    pl.update(guard_report(state, self._mono()))
                return meta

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
            with locked(root):
                state = read_guard_state(root)
                state["board_seen"] = self._mono()
                publish_guard_state(root, state)
            return super()._on_sync_response(resp)

        def _wait_drive_sync_converged(self, expected_aid="", strict_aid=False):
            current = read_guard_state(root)
            if current.get("sync_mode") == "off" and (not expected_aid or expected_aid == current["attempt_id"]):
                return True, ""
            if current.get("sync_mode") == "auto" and expected_aid and self._lease_stage != "exited":
                return False, "任务进程尚未确认退出"
            if not expected_aid:
                return super()._wait_drive_sync_converged(expected_aid, strict_aid)
            while True:
                with locked(root):
                    state = read_guard_state(root)
                    if state["attempt_id"] != expected_aid or state.get("release_claimed"):
                        return False, "本代已结束"
                    state["drain_confirmed"] = True
                    state["require_drive_sync"] = True
                    result = delivery(state, _reader(state))
                    expired = decide_release(state, ("ended", result), now_mono=self._mono())
                    publish_guard_state(root, state)
                self._wake_sync.set()
                if result == "confirmed":
                    return True, ""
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
        state.update(board_seen=now, guard_version=VERSION)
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


def main():
    root = Path(__file__).resolve().parent
    if sys.argv[1] == "watch":
        guard_loop(root)
        return 0
    state = read_guard_state(root)
    sys.path.insert(0, state["worker_home"])
    os.environ.pop("TBE_RUNTIME_ADDR", None)
    import labmon_agent as agent
    return agent.main(sys.argv[2:], ephemeral_cls=guarded_class(agent.EphemeralAgent, root))


if __name__ == "__main__":
    sys.exit(main())
