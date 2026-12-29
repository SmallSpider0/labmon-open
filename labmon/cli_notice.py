"""客户端公告展示与跨进程去重。"""
import sys

from . import i18n, state
from .worker.osutil import lock_file, unlock_file

LEVELS = ("urgent", "warn", "info")


def hint(response: dict) -> None:
    """多条命令并发时只提示一次。状态目录不可写或锁忙时不影响原命令。"""
    items = response.get("announcements")
    if not isinstance(items, list):
        return
    rows = [r for r in items if isinstance(r, dict)
            and r.get("level") in ("warn", "urgent") and isinstance(r.get("id"), str)]
    if not rows:
        return
    path = state.state_root() / "announcement_seen.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a", encoding="utf-8") as fh:
            token = lock_file(fh, nonblocking=True)
            try:
                seen = state.load_json(path, {})
                if not isinstance(seen, dict):
                    seen = {}
                fresh = [r for r in rows if r["id"] not in seen]
                if fresh:
                    seen.update({r["id"]: True for r in fresh})
                    state.save_json(path, seen)
                    for r in fresh:
                        print(i18n.cli("announcement", heading=r.get("title") or i18n.cli("ann_default"), body=r.get("body", "")), file=sys.stderr)
            finally:
                unlock_file(token)
    except (OSError, ValueError):
        pass
