"""WSL 看板与同机 Windows 计划任务之间的固定协议。"""
from __future__ import annotations

import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Callable

from . import hostcheck, lease, state, util
from .worker.common import WIN_MAINT_ROOT, boot_id, win_maint_proof

ROOT = Path(WIN_MAINT_ROOT)
TTL = 300
EXCLUDE_DRIVERS = True
PAUSE_DAYS = 35
TERMINAL = ("completed", "expired", "failed")
PHASES = ("accepted", "searching", "downloading", "installing", "reboot_required", "rebooting", "post_boot") + TERMINAL
ERRORS = ("policy_managed", "pause_unverified", "pending", "stop_timeout", "interactive", "scan_incomplete",
          "download_failed", "install_failed", "interrupted", "reboot_failed", "executor_failed")


def ready(hid: str, host: dict, win: dict, t: float) -> bool:
    """Windows 任务安装时绑定主机 id，核对同一 WSL 内核或 Windows 启动探针及本机心跳。"""
    if not hostcheck.enabled() or not win.get("win_ok") or not win.get("boot"):
        return False
    cap = state.load_json(ROOT / "outbox/capability.json", {})
    # 一轮采集可跨过多次心跳，以读完文件的时间核验。
    t = max(t, util.now())
    st = host.get("status") or {}
    bid = st.get("boot_id")
    same_vm = bool(isinstance(bid, str) and bid and not bid.startswith("b:") and bid == boot_id())
    proof = win_maint_proof(cap, hid)
    same_win_host = proof is not None and proof == win_maint_proof(st.get("win_maint_cap"), hid)
    return bool(isinstance(cap, dict) and cap.get("version") == 1 and cap.get("host") == hid == st.get("host")
                and cap.get("name") == win.get("name") and win.get("name")
                and type(cap.get("at")) is int and 0 <= t - cap["at"] <= 180
                and type(cap.get("boot")) is int and abs(cap["boot"] - win["boot"]) <= 5
                and (same_vm or same_win_host))


def ticket(action: str, t: float) -> dict:
    if action not in ("install_and_reboot", "refresh_pause"):
        raise ValueError("未知维护动作")
    return {"action": action, "nonce": secrets.token_hex(16), "expires_at": int(t) + TTL,
            "exclude_drivers": EXCLUDE_DRIVERS, "pause_days": PAUSE_DAYS}


def submit(request: dict, *, before_write: Callable[[], None] | None = None) -> None:
    now = util.now()
    if not lease.recent_primary(now) or not 0 < request["expires_at"] - now <= TTL:
        raise ValueError("维护票据已失效")
    lease.need("维护出票")
    if before_write:
        before_write()
    state.save_json(ROOT / "inbox/request.json", request)


def conflicts(e: dict) -> bool:
    """回执或已交的请求比本地记录更新。旧窗口的终态会留在发件箱。"""
    nonce = e.get("ticket_id")
    since = int(max(e["created_at"], e["window_start"]))
    r = state.load_json_strict(ROOT / "outbox/result.json", {})
    phase = r.get("phase")
    if r:
        if phase not in PHASES or not r.get("nonce"):
            return True
        if r["nonce"] != nonce:
            if phase not in TERMINAL or (r.get("started_at") or r.get("finished_at") or 0) >= since:
                return True
        elif e.get("phase") in PHASES:
            prev = e["phase"]
            if (prev in TERMINAL and phase != prev) or PHASES.index(phase) < PHASES.index(prev):
                return True
    req = state.load_json_strict(ROOT / "inbox/request.json", {})
    return bool(req.get("nonce") and req["nonce"] != nonce and (req.get("expires_at") or 0) - TTL >= since)


def receipt(nonce: str | None) -> dict:
    if not nonce:
        return {}
    r = state.load_json(ROOT / "outbox/result.json", {})
    if not isinstance(r, dict) or r.get("nonce") != nonce or r.get("phase") not in PHASES:
        return {}
    if r["phase"] in TERMINAL:
        if type(r.get("finished_at")) is not int or type(r.get("reboot_required")) is not bool:
            return {}
        if r["phase"] == "completed" and (type(r.get("installed")) is not int or r.get("failed") != 0
                                          or type(r.get("old_boot")) is not int or type(r.get("pause_verified")) is not bool
                                          or (r["reboot_required"] and (type(r.get("new_boot")) is not int
                                                                      or r["new_boot"] <= r["old_boot"]))):
            return {}
    if r.get("error") not in ERRORS:
        r["error"] = None
    return r


def request_stop(nonce: str, *, retry: bool = False) -> None:
    if not re.fullmatch("[0-9a-f]{32}", nonce) or receipt(nonce).get("phase") != "reboot_required":
        raise ValueError("重启请求已失效")
    unit = "labmon-maint-stop-" + nonce
    if retry:
        # 可能已启动单元、尚未来得及记受理。重投也用同一单元名，由 systemd 排他。
        result = subprocess.run(["/usr/bin/systemctl", "--user", "is-active", unit],
                                capture_output=True, text=True, timeout=10)
        if result.stdout.strip() == "active":
            return
        if receipt(nonce).get("phase") != "reboot_required":
            raise ValueError("重启请求已失效")
    lease.need("维护停服")
    # 等到辅助进程启动才记受理，不等待停服和重启完成。
    subprocess.run(["/usr/bin/systemd-run", "--user", "--collect", "--property=Type=exec", "--unit=" + unit,
                    sys.executable, "-I", str(Path(__file__).resolve().parents[1] / "tools/wsl/maint-stop.py"), nonce],
                   check=True, timeout=10)
