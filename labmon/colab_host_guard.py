"""池主本机的连接恢复、按需防休眠和离线止损。"""
from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import urllib.parse

from .colab_pool.card_lifecycle import recovery_protected


class PollConnection:
    def __init__(self):
        self.lock = threading.Lock()
        self.cancelled = -1
        self.active = None

    def cancel(self, generation):
        with self.lock:
            self.cancelled = max(generation, self.cancelled)
            if self.active and self.active[0] == generation:
                conn = self.active[1]
                sock = self.active[2] or conn.sock
                if sock:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                conn.close()

    def request(self, url, headers, context, timeout, generation):
        parts = urllib.parse.urlsplit(url)
        conn = (http.client.HTTPSConnection(parts.netloc, context=context, timeout=min(timeout, 8))
                if parts.scheme == "https" else http.client.HTTPConnection(parts.netloc, timeout=min(timeout, 8)))
        try:
            with self.lock:
                if generation <= self.cancelled:
                    return 0, {}
                self.active = (generation, conn, None)
            conn.connect()
            with self.lock:
                if generation <= self.cancelled or not conn.sock:
                    return 0, {}
                self.active = (generation, conn, conn.sock)
                conn.sock.settimeout(timeout)
                conn.auto_open = 0
            conn.request("GET", parts.path + "?" + parts.query, headers=headers)
            with conn.getresponse() as response:
                return response.status, json.loads(response.read() or b"{}")
        except (http.client.HTTPException, OSError, ValueError):
            return 0, {}
        finally:
            with self.lock:
                if self.active and self.active[1] is conn:
                    self.active = None
            conn.close()


class RecoveryMonitor:
    def __init__(self, cancel):
        self.cancel = cancel
        self.generation = 0
        self.pending = threading.Event()
        self.previous = None
        self.failed = False
        self.reason = "启动"
        self.lock = threading.RLock()

    def begin_reconcile(self):
        with self.lock:
            self.pending.clear()
            # 本轮即将重采，上一轮的断线不应让首个成功的对账再触发一次恢复。
            self.failed = False
            return self.generation, self.reason

    def request_recovery(self, reason):
        with self.lock:
            if self.pending.is_set():
                return
            self.generation += 1
            self.reason = reason
            self.pending.set()
            self.cancel(generation=self.generation - 1)

    def observe_clocks(self, wall, mono):
        prev = self.previous
        self.previous = (wall, mono)
        jump = bool(prev and abs((wall - prev[0]) - (mono - prev[1])) >= 10)
        if jump:
            self.request_recovery("时钟跳变")
        return jump

    def note_board_result(self, code, *, valid):
        with self.lock:
            if valid and self.failed:
                self.request_recovery("看板恢复")
            self.failed = not valid


class SleepInhibitor:
    def __init__(self, spawn=None):
        self.spawn = spawn or subprocess.Popen
        self.enabled = sys.platform == "darwin" or spawn is not None
        self.proc = None
        self.lock = threading.Lock()

    def update(self, active_count):
        with self.lock:
            if self.proc and self.proc.poll() is not None:
                self.proc.wait()
                self.proc = None
            if self.enabled and active_count and not self.proc:
                self.proc = self.spawn(["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())])
            elif not active_count and self.proc:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
                self.proc = None

    def close(self):
        self.update(0)


OFFLINE_STOP_S = 3600


def same_recovery(local, request):
    return (local.get("recovery_keep") in (None, False, request.get("attempt_id"))
            and local.get("attempt_id") in (None, request.get("attempt_id"))
            and local.get("lease_id") in (None, request.get("lease_id"))
            and local.get("lease_gen") in (None, request.get("execution_gen"), request.get("reset_gen")))


def cancel_stop(local, payload):
    request = payload.get("cancel_identity")
    if not isinstance(request, dict) or payload.get("release_kind") != "manual":
        return False
    if not all(request.get(k) for k in ("cancel_probe_id", "generation", "execution_gen", "reset_gen")):
        return False
    if request.get("vm_launch_op_id") != local.get("launch_op_id"):
        return False
    if not same_recovery(local, request):
        return False
    return (all(request.get(k) and request[k] == payload.get(k) for k in (
                "host_id", "instance_id", "session_name", "endpoint", "vm_launch_op_id", "attempt_id", "lease_id", "lease_gen"))
            and all(local.get(k) == request[k] for k in ("instance_id", "host_id", "endpoint")))


def cancel_matches(status, request):
    return (type(status.get("recovery_cancel_protocol")) is int and status["recovery_cancel_protocol"] == 1
            and status.get("cancel_identity") == request and status.get("attempt_id") == request["attempt_id"]
            and status.get("lease_id") == request["lease_id"]
            and status.get("lease_gen") in (request["execution_gen"], request["reset_gen"]))


def stop_lease_matches(local, payload, status, keys):
    """接管锁优先。收编或补登记的会话需要指令带齐整组租约身份。"""
    if "cancel_identity" in payload:
        return cancel_stop(local, payload) and cancel_matches(status, payload["cancel_identity"])
    if recovery_protected(status) or status.get("cancel_identity"):
        return False
    if local.get("adopted") or not local.get("guard_version"):
        if any(payload.get(k) is None for k in keys):
            return False
    return all(payload.get(k) is None or status.get(k) == payload[k] for k in keys)


class ProviderWatchdog:
    def __init__(self, threshold=OFFLINE_STOP_S):
        self.threshold = max(OFFLINE_STOP_S, threshold)
        self.offline_since = None
        self.google_seen = None

    def observe_board(self, *, ok, mono):
        if ok:
            self.offline_since = None
        elif self.offline_since is None:
            self.offline_since = mono

    def observe_google(self, *, ok, mono):
        self.google_seen = mono if ok else None

    def due(self, now):
        return self.offline_since is not None and now - self.offline_since >= self.threshold

    def decide(self, session, *, now):
        age = session.get("control_age_s")
        if (recovery_protected(session) or not self.due(now) or self.google_seen is None or now - self.google_seen > 60
                or not isinstance(age, (float, int)) or not age >= self.threshold
                or session.get("local_busy") or session.get("control_active")):
            return "hold"
        if session.get("compute_state") == "ended":
            return "stop" if session.get("result_state") in ("confirmed", "not_required") else "rescue"
        return "limit" if session.get("compute_state") == "running" else "hold"
