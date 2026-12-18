"""WSL 看板与同机 Windows 计划任务之间的固定协议。"""
from __future__ import annotations

import re
import secrets
import subprocess
import sys
from pathlib import Path

from . import hostcheck, lease, state, util
from .worker.common import boot_id

ROOT = Path("/mnt/c/ProgramData/labmon-maint")
TTL = 300
EXCLUDE_DRIVERS = True
PAUSE_DAYS = 35
PHASES = ("accepted", "searching", "downloading", "installing", "reboot_required", "rebooting",
          "post_boot", "completed", "expired", "failed")
ERRORS = ("policy_managed", "pause_unverified", "pending", "stop_timeout", "interactive", "scan_incomplete",
          "download_failed", "install_failed", "interrupted", "reboot_failed", "executor_failed")


def ready(hid: str, host: dict, win: dict, t: float) -> bool:
    """Windows 任务安装时绑定主机 id，另核对当前 WSL 启动周期及 Windows 开机时刻。"""
    if not hostcheck.enabled() or not win.get("win_ok") or not win.get("boot"):
        return False
    cap = state.load_json(ROOT / "outbox/capability.json", {})
    st = host.get("status") or {}
    bid = st.get("boot_id")
    return bool(isinstance(cap, dict) and cap.get("version") == 1 and cap.get("host") == hid == st.get("host")
                and cap.get("name") == win.get("name") and win.get("name")
                and type(cap.get("at")) is int and 0 <= t - cap["at"] <= 180
                and type(cap.get("boot")) is int and abs(cap["boot"] - win["boot"]) <= 5
                and bid and not bid.startswith("b:") and bid == boot_id())


def ticket(action: str, t: float) -> dict:
    if action not in ("install_and_reboot", "refresh_pause"):
        raise ValueError("未知维护动作")
    return {"action": action, "nonce": secrets.token_hex(16), "expires_at": int(t) + TTL,
            "exclude_drivers": EXCLUDE_DRIVERS, "pause_days": PAUSE_DAYS}


def submit(request: dict) -> None:
    now = util.now()
    if not lease.recent_primary(now) or not 0 < request["expires_at"] - now <= TTL:
        raise ValueError("维护票据已失效")
    lease.need("维护出票")
    state.save_json(ROOT / "inbox/request.json", request)


def receipt(nonce: str | None) -> dict:
    if not nonce:
        return {}
    r = state.load_json(ROOT / "outbox/result.json", {})
    if not isinstance(r, dict) or r.get("nonce") != nonce or r.get("phase") not in PHASES:
        return {}
    if r["phase"] in ("completed", "failed", "expired"):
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


def request_stop(nonce: str) -> None:
    if not re.fullmatch("[0-9a-f]{32}", nonce) or receipt(nonce).get("phase") != "reboot_required":
        raise ValueError("重启请求已失效")
    lease.need("维护停服")
    subprocess.run(["/usr/bin/systemd-run", "--user", "--collect", "--no-block", "--unit=labmon-maint-stop",
                    sys.executable, "-I", str(Path(__file__).resolve().parents[1] / "tools/wsl/maint-stop.py"), nonce],
                   check=True, timeout=10)
