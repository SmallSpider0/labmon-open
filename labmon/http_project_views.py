"""在线项目页、查看者投影和按需明细。"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Callable, NamedTuple, Protocol, TypeVar
from urllib.parse import parse_qs, urlsplit

from .http_views import Cache, Request, Responses, Viewer, queue_page


_Viewer = TypeVar("_Viewer", bound=Viewer)


class Project(Protocol):
    id: str
    out: Path
    @property
    def cfg(self) -> dict: ...
    def snapshot(self) -> dict | None: ...


class PageRequest(Request, Protocol):
    _lang: str
    _page_version: str
    @property
    def entry(self) -> str: ...
    def _route(self) -> tuple[str, Project | None, str]: ...
    def _redirect(self, to: str) -> None: ...
    def _get_project_events(self, who: Any, proj: Any) -> None: ...
    def _waiting_page(self, who: Any) -> None: ...
    def _me_packed(self, who: Any) -> tuple[str, tuple]: ...
    def _send_page(self, packed: Any) -> None: ...


class Projection(NamedTuple):
    owner_of: Callable[..., Any]
    read_viewer: Callable[..., Any]
    permissions: Callable[..., dict]
    need_read: Callable[..., Any]
    pools_sig: Callable[..., tuple]
    filter_snapshot: Callable[..., dict]
    localize_alert: Callable[..., dict]
    announcements: Callable[..., dict]
    announcements_sig: Callable[..., tuple]
    revisions: Callable[..., Any]
    lite: Callable[..., dict]
    job_states: tuple[str, ...]
    pending: Callable[..., list[dict]]
    version: Callable[..., str]


class Assets(NamedTuple):
    asset_snapshot: Callable[[], Any]
    asset_sig: Callable[..., tuple]
    render_page_raw: Callable[..., str]
    fill_raw: Callable[..., str]


class ProjectCaches(NamedTuple):
    get: Callable[..., Any]
    put: Callable[..., None]
    perm_sig: Callable[..., tuple]
    raw: Callable[..., bytes]
    view: Cache
    snap: Cache
    events: Cache
    html: Cache


class ProjectDeps(NamedTuple):
    response: Responses
    caches: ProjectCaches
    view: Projection
    assets: Assets
    projection: Callable[..., dict]
    snap_entry: Callable[..., tuple[Any, Any, str | None]]
    event_hosts: Callable[..., Any]
    events_sig: Callable[..., tuple]
    events: Callable[..., dict]


def _project_scope(deps: ProjectDeps, viewer: Viewer, pid: str) -> tuple:
    """展示版本不包含凭据、全局队列代次或其他账号的变化。"""
    return viewer.name, viewer.role, viewer.lang, sorted(viewer.scopes), deps.view.owner_of(pid), deps.view.pools_sig(viewer)[1:]


def project_projection(deps: ProjectDeps, snap: dict, viewer: Viewer, pid: str) -> dict:
    """在线项目页与 JSON 共用的查看者视图，基础快照只读。"""
    view = deps.view.filter_snapshot(snap, deps.view.read_viewer(viewer, "all"))
    view.update(deps.view.permissions(viewer, pid))
    if isinstance(view.get("alerts"), list):
        view["alerts"] = [deps.view.localize_alert(a, viewer.lang) if isinstance(a, dict) else a for a in view["alerts"]]
    view.pop("announcements_all", None)
    view.update(deps.view.announcements(viewer, deps.response.now()))
    view = deps.response.observation(view)
    deps.view.revisions(view, base=snap, scope=_project_scope(deps, viewer, pid))
    return view


def _project_jobs(view: dict, query: dict) -> dict:
    """先筛选再定位。定位与分页共用明细表顺序，等序项沿用快照次序。"""
    lane, group, status = query.get("lane"), query.get("group"), query.get("status")
    term = query.get("q", "").casefold()
    offset, limit = query["offset"], query["limit"]
    rows = []
    for j in view["jobs"]:
        if (lane and j.get("lane") != lane) or (group and j.get("group") != group):
            continue
        if status == "active":
            if j.get("status") == "done":
                continue
        elif status and status != "all" and j.get("status") != status:
            continue
        if term and not any(term in str(j.get(k) or "").casefold() for k in
                            ("id", "cmd", "command", "reason", "fail_reason", "last_line", "artifact_dir")):
            continue
        rows.append(j)
    order = {"running": 0, "failed": 1, "queued": 2, "done": 4}
    rows.sort(key=lambda j: (order.get(j.get("status"), 3), -(j.get("end_ts") or 0) if j.get("status") == "done" else 0))
    index = None
    if "focus_id" in query:
        focus = query["focus_lane"], query["focus_id"]
        index = next((i for i, j in enumerate(rows) if (j.get("lane"), j.get("id")) == focus), None)
        if index is not None:
            offset = index // limit * limit
    rev = view["revisions"]["jobs"]
    return dict(jobs_rev=rev, total=len(rows), offset=offset, limit=limit, has_more=offset + limit < len(rows),
                items=rows[offset:offset + limit], focus_index=index, rev_mismatch="rev" in query and query["rev"] != rev)


def _project_resources(view: dict) -> dict:
    """曲线只附主机标识与显示名，瞬时读数仍从首屏读取。"""
    hosts = [{k: h[k] for k in ("id", "label") if k in h} for h in view.get("hosts") or []]
    return dict(resources_rev=view["revisions"]["resources"], hosts=hosts, history=view.get("history") or [],
                history_step=view.get("history_step"), util_hourly=view.get("util_hourly") or {}, cpu_hourly=view.get("cpu_hourly") or {})


def proj_snap_entry(deps: ProjectDeps, proj: Project, viewer: _Viewer, *, kind: str = "snapshot.json",
                    query: dict | None = None) -> tuple[_Viewer, Any | None, str | None]:
    """按当前项目归属、权限、池、公告和语言复核，返回最新身份及同一投影的响应和标题。"""
    path = proj.out / "snapshot.json"
    pending: list[dict] = []
    pending_sig: tuple = ()

    def _view_version(u: Viewer) -> tuple:
        return (deps.response.file_sig(path), u.lang, deps.caches.perm_sig(who=u, include_queue=True), deps.view.owner_of(proj.id),
                u.scopes, deps.view.announcements_sig(u), pending_sig)

    def _parts(u: Viewer) -> tuple[tuple, tuple] | None:
        nonlocal pending, pending_sig
        deps.view.need_read(u, proj.id)
        pending = deps.view.pending(proj.out, only_open=True)
        # 待办字段均为标量，补推只改投递结果也要刷新快照。
        pending_sig = tuple(tuple(item.items()) for item in pending)
        version = _view_version(u)
        if version[0] is None:
            return None
        # 分页条件放入版本，同一查看者翻页只覆盖上一页。
        key = (str(path), u.name, u.role, u.lang, u.view_scope, kind)
        return key, (*version, tuple(query.items()) if query else None)

    def _build(u: Viewer) -> tuple[Any, str | None] | None:
        vkey = (str(path), u.name, u.role, u.lang, u.view_scope)
        vver = _view_version(u)
        if vver[0] is None:
            return None
        view = deps.caches.get(deps.caches.view[0], vkey, vver)
        if view is None:
            snap = proj.snapshot()
            if not snap:
                return None
            try:
                view = deps.projection(dict(snap, escalations=pending), u, proj.id)
            except ValueError:
                # 已解析但无法投影的快照同样不可用，绝不将基础数据打包下发。
                return None
            if _view_version(u) == vver:
                deps.caches.put(deps.caches.view[0], vkey, vver, view, deps.caches.view[1])
        payload = view
        tag = None
        if kind == "lite":
            payload = deps.view.lite(view)
        elif kind in ("jobs.json", "resources.json"):
            payload = dict(id=proj.id, generated=view.get("generated"), content_rev=view["content_rev"], **deps.view.permissions(u, proj.id))
            if kind == "jobs.json":
                assert query is not None
                payload.update(_project_jobs(view, query))
            else:
                payload.update(_project_resources(view))
                # 资源条件请求只验证曲线，心跳及其他分区的变化不触发重传。
                tag = deps.view.version(repr((proj.id, _project_scope(deps, u, proj.id), payload["resources_rev"])))
        raw = json.dumps(deps.response.observation(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return deps.response.pack(raw, etag_base=tag, weak=tag is not None), view.get("title") or None

    result, fresh = deps.response.load(*deps.caches.snap, viewer, _parts, _build, need="read")
    return (fresh, *result) if result is not None else (fresh, None, None)


def _project_jobs_query(deps: ProjectDeps, qs: dict[str, list[str]]) -> dict:
    offset, limit = queue_page(qs, 12, 200, strict=True)
    query: dict = {"offset": offset, "limit": limit}
    for name in ("lane", "group", "status", "q", "focus_lane", "focus_id", "rev"):
        if name in qs:
            if len(qs[name]) != 1:
                raise ValueError(f"{name} 参数不合法")
            query[name] = qs[name][0]
    if query.get("status") and query["status"] not in (*deps.view.job_states, "active", "all"):
        raise ValueError("status 参数不合法")
    if ("focus_lane" in query or "focus_id" in query) and not (query.get("focus_lane") and query.get("focus_id")):
        raise ValueError("focus_lane 和 focus_id 须同时提供")
    return query


def get_project_events(self: PageRequest, who: Viewer, proj: Project, deps: ProjectDeps) -> None:
    q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
    days: int | float = 30
    if "days" in q:
        try:
            d = float(q["days"])
            if math.isfinite(d):
                days = max(1, min(30, d))
        except (ValueError, TypeError):
            pass
    sd = deps.response.state_dir()
    proj_snap_path = proj.out / "snapshot.json"
    days_key = round(float(days), 3)
    r = self._matched_route

    def _parts(u: Viewer) -> tuple[tuple, tuple]:
        ps_sig = deps.response.file_sig(proj_snap_path)
        ov_sig = deps.response.file_sig(sd / "snapshot.json")
        ps = proj.snapshot() or {}
        ev_hosts = deps.event_hosts(ps, deps.view.owner_of(proj.id), admin=u.role == "admin")
        rec_sig = deps.events_sig(proj.id, ev_hosts, include_usage=(days > 7))
        vis_lkey, vis_ver = deps.response.visibility(u, ov_sig)
        ekey = (vis_lkey, proj.id, str(proj_snap_path), days_key)
        return ekey, (u.lang, ps_sig, rec_sig, vis_ver)

    def _build(u: Viewer) -> Any:
        deps.view.need_read(u, proj.id)
        out_ev = deps.events(proj, days=days, who=u)
        out_ev.update(deps.view.permissions(u, proj.id))
        raw = json.dumps(deps.response.observation(out_ev), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return deps.response.storage(u, raw)

    packed, _ = deps.response.load(
        *deps.caches.events, who, _parts, _build,
        need=r.scope if r else "read", admin=bool(r and r.admin),
    )
    assert packed is not None
    return self._send_packed(packed, "application/json", cache="private, no-cache")


def get_project_page(self: PageRequest, who: Viewer, path: str, deps: ProjectDeps) -> None:
    _, proj, rest = self._route()
    if proj is None:
        return self._get_not_found(path)
    if not path.endswith("/") and rest == "":
        return self._redirect(path.rsplit("/", 1)[-1] + "/")        # /p/<id> → <id>/：相对地址，反代加了前缀也对（#165）
    if rest == "events.json":
        return self._get_project_events(who, proj)
    if rest not in ("", "index.html", "snapshot.json", "jobs.json", "resources.json"):
        return self._send(404, "not found", "text/plain; charset=utf-8")
    if rest.endswith(".json"):
        qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        kind = "lite" if rest == "snapshot.json" and qs.get("lite") == ["1"] else rest
        try:
            query = _project_jobs_query(deps, qs) if kind == "jobs.json" else None
        except ValueError as x:
            return self._json(400, {"error": str(x)})
        _, packed, _ = deps.snap_entry(proj, who, kind=kind, query=query)
        if packed is None:
            return self._send(503, "{}", "application/json")
        return self._send_packed(packed, "application/json", cache="private, no-cache")
    who, packed, snap_title = deps.snap_entry(proj, viewer=who, kind="lite")
    if packed is None:
        return self._waiting_page(who)
    title = snap_title or proj.cfg.get("title") or proj.id
    me_json, me_sig = self._me_packed(who)
    snapshot = deps.assets.asset_snapshot()
    self._page_version = snapshot.bundle.ui_version
    shell_sig = deps.assets.asset_sig(snapshot)
    hkey = ("page", str(proj.out / "snapshot.json"), who.name, who.role, self.entry, self._lang)
    hver = (self._lang, packed[2], title, me_sig, shell_sig)
    hpacked = deps.caches.get(deps.caches.html[0], hkey, hver)
    if hpacked is None:
        page = deps.assets.render_page_raw(
            "page.html", deps.caches.raw(packed).decode("utf-8"), title=title,
            asset_prefix="../../assets/", snapshot=snapshot, lang=self._lang,
        )
        html = deps.assets.fill_raw(page, "ME", me_json)
        hpacked = deps.response.pack(html.encode("utf-8"))
        deps.caches.put(deps.caches.html[0], hkey, hver, hpacked, deps.caches.html[1])
    return self._send_page(hpacked)
