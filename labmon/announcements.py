"""公告只存手工内容。维护和暂停按请求时刻投影，读取不触发清理或推送。"""
from __future__ import annotations

import secrets
import sys
import threading
from urllib.parse import urlsplit

from . import i18n, lease, maint, service, state, users, util
from .agent import HOST_ID_RE
from .config import ConfigError, is_pool_id, pool_id_of
from .worker.osutil import lock_file, unlock_file

LEVELS = ("urgent", "warn", "info")
_FIELDS = {"level", "title", "body", "starts_at", "ends_at", "scope", "link", "dismissible"}
_PUSH_INTERVAL = 60


def _path():
    return state.state_dir() / "announcements.json"


def _read() -> dict:
    try:
        data = state.load_json_strict(_path(), {})
        if not isinstance(data.get("items", {}), dict):
            raise ValueError
        for key, row in data.get("items", {}).items():
            if row["id"] != key or set(row) != _FIELDS | {"id", "by", "created_at"} or not _epoch(row["created_at"]):
                raise ValueError
            _validate(row, None)
        pending = data.get("pending", {})
        if not _epoch(data.get("last_push", 0)) or not isinstance(pending, dict) or pending.keys() - data.get("items", {}).keys():
            raise ValueError
        return data
    except (ValueError, KeyError, TypeError, OSError, users.Denied) as exc:
        raise ConfigError("公告文件读取失败，请管理员检查 announcements.json") from exc


def _manual() -> list[dict]:
    try:
        return list(_read().get("items", {}).values())
    except ConfigError:
        return []  # 损坏时仍能查看看板和系统横幅，写入必须严格读。


def _safe_link(link: str) -> bool:
    if not link:
        return True
    if any(c.isspace() or not c.isprintable() or c == "\\" for c in link):
        return False
    if link.startswith(("#/", "/")):
        return not link.startswith("//")
    try:
        url = urlsplit(link)
        return url.scheme in ("http", "https") and bool(url.hostname) and url.username is None
    except ValueError:
        return False


def _epoch(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value < 253402300800


def _validate(row: dict, now: float | None) -> None:
    for key, limit in (("title", 80), ("body", 500), ("link", 2048), ("scope", 160)):
        value = row[key]
        if not isinstance(value, str) or len(value) > limit or any(
                not c.isprintable() and c not in "\r\n\t" for c in value):
            raise users.Denied(400, f"{key} 须为不超过 {limit} 字的文本")
        row[key] = value.strip()
    if not row["body"] or row["level"] not in LEVELS or not isinstance(row["dismissible"], bool):
        raise users.Denied(400, "请填写公告正文并检查级别和可关闭选项")
    if not _safe_link(row["link"]):
        raise users.Denied(400, "链接仅支持 #/、站内路径或 HTTP(S) 地址")
    scope = row["scope"]
    host = scope.removeprefix("host:")
    host_ok = host != scope and not is_pool_id(host) and HOST_ID_RE.fullmatch(host)
    if scope != "all" and not (scope.startswith("pool:") and is_pool_id(scope) or host_ok):
        raise users.Denied(400, "范围请填 all、pool:<id> 或 host:<id>")
    start, end = row["starts_at"], row["ends_at"]
    if not _epoch(start) or (end is not None and not _epoch(end)):
        raise users.Denied(400, "公告时间须为 Unix 秒")
    if end is not None and end <= max(start, now or 0):
        raise users.Denied(400, "到期时间必须晚于开始时间和当前时间")
    if row["level"] == "urgent":
        if end is None or end - start > maint.MAX_S:
            raise users.Denied(400, "紧急公告必须设置到期时间，最长 24 小时")
        row["dismissible"] = False


def _scope(target: str) -> str:
    pid = pool_id_of(target)
    return f"pool:{pid}" if pid else f"host:{target}"


def _visible(scope: str, who: users.Ident, view: dict) -> bool:
    if scope == "all" or who.role == "admin":
        return True
    if scope.startswith("pool:"):
        return any(_scope(k) == scope for k in view.get("access", {}).get("pools", []))
    return any(_scope(h["id"]) == scope for h in view.get("hosts", []))


def _recipients(scope: str) -> list[str]:
    snap = state.snapshot()
    names = []
    for name, account in users._read()["users"].items():
        who = users.Ident(name, account["role"], frozenset(), "token", "")
        view = {} if scope == "all" else users.announcement_scope(who, snap)
        if _visible(scope, who, view):
            names.append(name)
    return names


def _ready(data: dict, now: float) -> bool:
    return now - data.get("last_push", -_PUSH_INTERVAL) >= _PUSH_INTERVAL


def _send(row: dict, recipients: list[str]) -> None:
    if recipients:
        msg = i18n.notice("announcement", heading=row["title"] or i18n.notice("ann_default"), body=row["body"])
        service.notify([msg], to=recipients, cat="project_alert")


def push_due() -> None:
    """主节点采集后处理定时推送。按发送时权限选人，先落盘去重，再交给通知通道。"""
    if not _path().exists() or not lease.primary():
        return
    with state._lock(_path()):
        data = _read()
        now = util.now()
        pending = data.get("pending", {})
        if not pending or not _ready(data, now):
            return
        row = next((data["items"][k] for k in pending if _active(data["items"][k], now)), None)
        if row is None:
            return
        recipients = _recipients(row["scope"])
        del pending[row["id"]]
        data["last_push"] = now
        lease.need("推送定时公告")
        state.save_json(_path(), data)
    _send(row, recipients)


def change(who: users.Ident, action: str, fields: dict) -> dict:
    """仅管理员在主节点修改。发布时登记推送，按受众过滤并跨请求节流。"""
    users._require_scope(who, "admin", admin=True)
    lease.need("修改公告")
    with state._lock(_path()):
        now = util.now()
        data = _read()
        items = data.setdefault("items", {})
        fields = fields.copy()
        if action == "add":
            key = secrets.token_hex(10)
            row = dict(id=key, by=who.name, created_at=now, starts_at=now, ends_at=None,
                       level="info", title="", body="", link="", scope="all", dismissible=True)
        else:
            key = fields.pop("id", None)
            if not isinstance(key, str) or key not in items:
                raise users.Denied(404, "没有这条手工公告")
            row = items[key]
        notify = fields.pop("notify", False) if action == "add" else False
        if not isinstance(notify, bool) or fields.keys() - _FIELDS or (action == "remove" and fields):
            raise users.Denied(400, "请检查公告字段")
        if action == "remove":
            del items[key]
            data.get("pending", {}).pop(key, None)
        else:
            row.update(fields)
            _validate(row, now)
            items[key] = row
        recipients = []
        if notify and row["starts_at"] > now:
            data.setdefault("pending", {})[key] = True
        elif notify:
            if not _ready(data, now):
                raise users.Denied(429, "公告推送间隔至少一分钟，请稍后再发")
            recipients = _recipients(row["scope"])
            data["last_push"] = now
        lease.need("修改公告")
        state.save_json(_path(), data)
    _send(row, recipients)
    return {"ok": True, "id": key}


def _active(row: dict, now: float) -> bool:
    return row["starts_at"] <= now and (row["ends_at"] is None or now < row["ends_at"])


def _targets(who: users.Ident, snap: dict, rows: list[dict], now: float) -> dict:
    scoped = any(r["scope"] != "all" and _active(r, now) for r in rows)
    return users.announcement_scope(who, snap) if snap.get("target_pause") or scoped else {}


_PAUSE_RULES_LOCK = threading.Lock()
_PAUSE_RULES_CACHE: dict[object, tuple[tuple, tuple[tuple[str, float | None], ...]]] = {}


def _pause_rules(directory, snap_sig):
    """按快照签名缓存不可变暂停规则元组，仅签名一致时写回，截止时间仍逐次判断。"""
    with _PAUSE_RULES_LOCK:
        hit = _PAUSE_RULES_CACHE.get(directory)
        if hit is not None and hit[0] == snap_sig:
            return hit[1]
    snap_path = directory / "snapshot.json"
    snap = state.cached_json(snap_path)
    pauses = snap.get("target_pause") if isinstance(snap, dict) else None
    rules = tuple((k, r.get("until")) for k, r in (pauses or {}).items() if isinstance(r, dict))
    if state.file_sig(snap_path) == snap_sig:
        with _PAUSE_RULES_LOCK:
            _PAUSE_RULES_CACHE[directory] = (snap_sig, rules)
            while len(_PAUSE_RULES_CACHE) > 2:
                _PAUSE_RULES_CACHE.pop(next(iter(_PAUSE_RULES_CACHE)))
    return rules


def cache_sig(who: users.Ident | None = None, *, snap_sig: tuple | None = None) -> tuple:
    """总览另有文件签名。项目只跟随可见公告、暂停目标及期限，不能漏掉同一目标的续期。"""
    now = util.now()
    sig = state.file_sig(_path())
    rows = _manual() if sig else []
    if who:
        view = _targets(who, state.snapshot(), rows, now)
        pauses = view.get("target_pause") or {}
        pause_items = tuple((k, r.get("until")) for k, r in pauses.items() if _paused(r, now))
    else:
        directory = state.state_dir()
        snap_sig = snap_sig or state.file_sig(directory / "snapshot.json")
        view = {}
        rules = _pause_rules(directory, snap_sig) if snap_sig else ()
        pause_items = tuple((k, until) for k, until in rules if _paused({"until": until}, now))
    active = tuple(r for r in rows if _active(r, now) and (not who or _visible(r["scope"], who, view)))
    return (sig if not who or who.role == "admin" else None, active, maint.active(now), pause_items)


def _paused(rule: dict, now: float) -> bool:
    return rule.get("until") is None or rule["until"] > now


def _system(source: str, scope: str, title: str, body: str, end: float | None) -> dict:
    return dict(id=f"{source}:{scope}:{end}", source=source, level="warn", title=title, body=body,
                starts_at=None, ends_at=end, scope=scope, link="", created_at=0, dismissible=False)


def announcements_view(who: users.Ident, now: float, *, overview_data: dict | None = None) -> dict:
    """传入 users.view 已裁剪的数据。独立接口只构造同口径的可见目标，避免重算整页。"""
    rows = _manual()
    view = overview_data
    if view is None or (who.role != "admin" and "access" not in view):
        snap = state.snapshot() if view is None else view
        view = _targets(who, snap, rows, now)
    active = []
    admin = who.role == "admin"
    for row in rows:
        if _active(row, now) and _visible(row["scope"], who, view):
            item = dict(row, source="manual")
            if not admin:
                item.pop("by", None)
            active.append(item)
    if current := maint.active(now):
        automatic = current.by == "hostmaint"
        body = i18n.t("notify.maint_auto" if automatic else "notify.maint_body", who.lang)
        notice = _system("maint", "all", i18n.t("notify.maint_title", who.lang), body, None if automatic else current.until)
        if automatic:
            # 命令行按公告 ID 去重，每次重启都要能提醒。
            notice["id"] = f"maint:all:hostmaint:{current.started}"
        active.append(notice)
    for target, rule in (view.get("target_pause") or {}).items():
        scope = _scope(target)
        if _paused(rule, now) and _visible(scope, who, view):
            title = i18n.t("notify.paused_pool" if is_pool_id(target) else "notify.paused_host", who.lang)
            active.append(_system("target_pause", scope, title, i18n.t("notify.paused_body", who.lang, target=target), rule.get("until")))
    active.sort(key=lambda r: (LEVELS.index(r["level"]), r["source"] == "manual", -r["created_at"]))
    result = {"announcements": active}
    if admin:
        result["announcements_all"] = sorted(rows, key=lambda r: -r["created_at"])
    return result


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
