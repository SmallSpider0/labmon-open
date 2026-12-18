"""固定用户单元。停服确认过期后仍未重启就恢复看板。"""
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from labmon import state, winmaint  # noqa: E402


def control(*args):
    return subprocess.run(["/usr/bin/systemctl", "--user", *args, "labmon.service"],
                          check=True, timeout=120, capture_output=True, text=True).stdout.strip()


def stop(nonce):
    if not re.fullmatch("[0-9a-f]{32}", nonce) or winmaint.receipt(nonce).get("phase") != "reboot_required":
        return
    try:
        control("stop")
        if control("show", "-p", "ActiveState", "--value") != "inactive":
            return
        if winmaint.receipt(nonce).get("phase") != "reboot_required":
            return
        state.save_json(winmaint.ROOT / "inbox/stopped.json", {"nonce": nonce, "expires_at": int(time.time()) + 60})
        time.sleep(180)
    finally:
        control("start")


if __name__ == "__main__":
    stop(sys.argv[1])
