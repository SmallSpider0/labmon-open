"""项目人工介入待办。按项目文件锁串行记账与投递，避免并发重复推送。"""
from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from pathlib import Path

from . import lease, service, users, util, waits
from .state import cached_json, load_json_strict, save_json
from .worker.osutil import file_lock

REASONS = {"auth_or_external": "授权或外部操作", "decision_gate": "等待决策",
           "stalled": "进展停滞", "safety_stop": "安全暂停"}
HOLDINGS = {"blocked": "warn", "partial": "info"}
TTL = 86400


def _key(body: dict) -> str:
    key = body.get("key")
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", key):
        raise users.Denied(400, "key 限 1–64 个英文字母、数字或 . _ : -")
    return key


def _fields(body: dict) -> dict:
    if body.keys() - {"key", "reason", "holding", "summary", "ask"}:
        raise users.Denied(400, "只接受 key、reason、holding、summary 和 ask，严重度由服务端决定")
    reason, holding = body.get("reason"), body.get("holding")
    if not isinstance(reason, str) or reason not in REASONS:
        raise users.Denied(400, "未知的人工介入事由")
    if not isinstance(holding, str) or holding not in HOLDINGS:
        raise users.Denied(400, "holding 只能是 blocked 或 partial")
    fields = dict(reason=reason, holding=holding, severity=HOLDINGS[holding])
    for name, limit in (("summary", 80), ("ask", 120)):
        raw = body.get(name)
        text = " ".join(raw.split()) if isinstance(raw, str) else ""
        if not 1 <= len(text) <= limit or not text.isprintable():
            raise users.Denied(400, f"{name} 限 1–{limit} 个可显示字符")
        fields[name] = text
    return fields


def _path(out: Path) -> Path:
    return waits.state_file(out).with_name("escalations.json")


def _expired(item: dict, now: float) -> bool:
    return item["status"] == "open" and now - item["updated_at"] >= TTL


def _load(path: Path, now: float) -> dict:
    state = load_json_strict(path, {"items": {}, "push_times": []})
    state["push_times"] = [t for t in state["push_times"] if now - t < 3600]
    for item in state["items"].values():
        if _expired(item, now):
            item.update(status="expired", pending_push=False)
    return state


def _deliver(item: dict, times: list[float], now: float, *, retry: bool = False, duplicate: bool = False) -> None:
    owner = users.owner_of(item["project"])
    prefs = service.push_view(owner, now=now) if owner else {}
    if prefs.get("error"):
        item.update(delivery_result="failed", suppressed_reason="bad_config", pending_push=False)
        return
    if not prefs.get("escalate_push"):
        code = "escalate_disabled"
    elif duplicate:
        item.update(delivery_result="deduped", suppressed_reason="already_open")
        return
    elif len(times) >= 2:
        code = "rate_limited"
    elif retry and prefs["dnd_active"]:
        return
    else:
        msg = f"[{item['project']}] 等待人工处理：{item['summary']}\n需要确认：{item['ask']}（{REASONS[item['reason']]}）"
        item.update(delivery_result="failed", suppressed_reason="send_failed", pending_push=False)
        assert owner
        service.notify([msg], cat="project_alert", to=[owner], severity=item["severity"], now=now, escalation=item)
        item["pending_push"] = item["suppressed_reason"] == "dnd"
        if item["delivery_result"] == "sent":
            item["last_pushed_at"] = util.now()
            times.append(item["last_pushed_at"])
        return
    item.update(delivery_result="suppressed", suppressed_reason=code, pending_push=False)


def change(pid: str, out: Path, body: dict, who: str, guard: Callable[[], None], *, resolve: bool = False) -> dict:
    key = _key(body)
    if resolve and body.keys() != {"key"}:
        raise users.Denied(400, "处理待办只接受 key")
    fields = {} if resolve else _fields(body)
    path = _path(out)
    if resolve and not path.exists():
        raise users.Denied(404, "没有这条人工介入待办")
    with file_lock(path.with_suffix(".lock")):
        lease.need("更新人工介入待办")
        guard()
        now = util.now()
        state = _load(path, now)
        items = state["items"]
        item = items.get(key)
        active = item is not None and item["status"] == "open"
        if resolve:
            if not item:
                raise users.Denied(404, "没有这条人工介入待办")
            if active:
                item.update(status="resolved", updated_at=now, resolved_at=now, resolved_by=who, pending_push=False)
            result: dict = dict(already_resolved=not active)
        else:
            upgrade = active and item["holding"] == "partial" and fields["holding"] == "blocked"
            if not active:
                item = items[key] = dict(id=uuid.uuid4().hex, key=key, project=pid, status="open",
                                         created_at=now, resolved_at=None, resolved_by=None,
                                         last_pushed_at=None, pending_push=False)
            item.update(fields, updated_at=now)
            duplicate = active and (item["last_pushed_at"] is not None or not upgrade)
            _deliver(item, state["push_times"], now, duplicate=duplicate)
            result = {k: item[k] for k in ("id", "reason", "holding", "severity", "delivery_result", "suppressed_reason")}
        if not resolve or active or state != cached_json(path):
            save_json(path, state)
        return dict(ok=True, key=key, status=item["status"], escalation=item, **result)


def rows(out: Path, *, only_open: bool = False, retry: bool = False) -> list[dict]:
    """空项目和无变化的读取不建目录、不加写锁。备用只在响应中投影过期状态。"""
    path = _path(out)
    state = cached_json(path)
    if not state:
        return []
    now = util.now()
    items = state["items"].values()
    if any(_expired(i, now) or (retry and i["pending_push"]) for i in items):
        if lease.primary():
            with file_lock(path.with_suffix(".lock")):
                now = util.now()
                current = _load(path, now)
                if retry:
                    for item in current["items"].values():
                        if item["pending_push"]:
                            _deliver(item, current["push_times"], now, retry=True)
                if current != cached_json(path) and lease.primary():
                    save_json(path, current)
        else:
            current = _load(path, now)
        items = current["items"].values()
    return [i for i in items if not only_open or i["status"] == "open"]
