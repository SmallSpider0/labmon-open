"""看板按需只读查询与共用分页。入口按请求提供业务函数和缓存。"""
from __future__ import annotations

import json
import math
import re
from collections import Counter, OrderedDict
from pathlib import Path
from typing import Any, Callable, NamedTuple, Protocol, TypedDict, cast
from urllib.parse import parse_qs, unquote, urlsplit


class Viewer(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def role(self) -> str: ...
    @property
    def lang(self) -> str: ...
    @property
    def scopes(self) -> frozenset[str]: ...
    @property
    def view_scope(self) -> str: ...


class Route(Protocol):
    @property
    def scope(self) -> str | tuple[str, ...] | None: ...
    @property
    def admin(self) -> bool: ...


class Request(Protocol):
    path: str
    @property
    def _matched_route(self) -> Route | None: ...
    def _json(self, code: int, obj: object) -> None: ...
    def _send(self, code: int, body: str, ctype: str) -> None: ...
    def _send_packed(self, packed: Any, ctype: str, *, cache: str = ...) -> None: ...
    def _get_not_found(self, path: str) -> None: ...


class QueryRequest(Request, Protocol):
    def _series_range(self, default: str | None) -> str | None: ...


Cache = tuple[OrderedDict, int]


class Responses(NamedTuple):
    state_dir: Callable[[], Path]
    file_sig: Callable[[Path], tuple | None]
    now: Callable[[], float]
    visibility: Callable[..., tuple[tuple, tuple]]
    load: Callable[..., tuple[Any, Any]]
    pack: Callable[..., Any]
    storage: Callable[..., Any]
    observation: Callable[..., Any]


class Disk(NamedTuple):
    my_disk: Callable[..., dict]
    disk_query_params: Callable[[str], dict]
    disk_query: Callable[..., dict]
    cleanup_path: Callable[[str], Path]
    view_disk: Callable[..., Any]


class Occupancy(NamedTuple):
    occ_days: Callable[..., float]
    now: Callable[..., float]
    occ_needs_usage: Callable[..., bool]
    view_occ: Callable[..., Any]


class Series(NamedTuple):
    host_path: re.Pattern[str]
    pool_path: re.Pattern[str]
    queue_path: re.Pattern[str]
    default_limit: int
    max_limit: int
    signature: Callable[..., tuple]
    list_pools: Callable[..., dict]
    user_pools: Callable[..., Any]
    view_host_series: Callable[..., dict | None]
    view_pool_series: Callable[..., dict | None]
    view_pool_queue: Callable[..., dict | None]


class Records(NamedTuple):
    views: tuple[str, ...]
    read: Callable[..., list]
    signature: Callable[..., tuple]
    record_filter: Callable[..., Callable[[dict], bool]]
    event_view: Callable[..., Callable]


class QueryCaches(NamedTuple):
    disk: Cache
    occupancy: Cache
    host: Cache
    pool: Cache
    queue: Cache
    records: Cache


class ViewDeps(NamedTuple):
    response: Responses
    caches: QueryCaches
    snapshot: Callable[[], dict]
    config_error: type[Exception]
    usage_rev: Callable[[], Any]
    disk: Disk
    occ: Occupancy
    series: Series
    records: Records


class _Filters(TypedDict):
    host: str | None
    who: str | None
    q: str | None
    since: float
    view: str | None
    to: str | None
    ncat: str | None
    nres: str | None
    pending: bool
    see: Callable[[dict], bool]


def queue_page(qs: dict[str, list[str]], default: int, maximum: int, *, clamp: bool = False, strict: bool = False) -> tuple[int, int]:
    """项目明细严格校验，两个池沿用原来的上下限处理。"""
    def number(name: str, fallback: int, minimum: int) -> int:
        values = qs.get(name)
        if values is None:
            return fallback
        if len(values) != 1 or (strict and not re.fullmatch(r"[0-9]+", values[0])):
            raise ValueError(f"{name} 参数不合法")
        if not values[0].strip():
            return fallback
        try:
            value = int(values[0])
        except ValueError:
            raise ValueError(f"{name} 必须为整数") from None
        if value < minimum and not clamp:
            raise ValueError(f"{name} 不能小于 {minimum}")
        return max(value, minimum)

    offset, limit = number("offset", 0, 0), number("limit", default, 1)
    if strict and limit > maximum:
        raise ValueError(f"limit 不能大于 {maximum}")
    return offset, min(limit, maximum)


def get_api_disk(self: QueryRequest, who: Viewer, path: str, deps: ViewDeps) -> None:
    return self._json(200, deps.disk.my_disk(who, deps.snapshot()))


def get_disk_query(self: QueryRequest, who: Viewer, path: str, deps: ViewDeps) -> None:
    query = deps.disk.disk_query_params(urlsplit(self.path).query)
    public = path == "/api/disk/public"

    def parts(u: Viewer) -> tuple[tuple, tuple]:
        key, ver = deps.response.visibility(u)
        return (*key, path, tuple(sorted(query.items()))), (*ver, deps.response.file_sig(deps.disk.cleanup_path("cleanup.json")), int(deps.response.now()))

    def build(u: Viewer) -> Any:
        data = deps.disk.disk_query(u, deps.snapshot(), query, public=public)
        return deps.response.storage(u, json.dumps(deps.response.observation(data), ensure_ascii=False, separators=(",", ":")).encode())

    try:
        packed, _ = deps.response.load(*deps.caches.disk, who, parts, build, need="read")
    except (deps.config_error, OSError, ValueError):
        return self._json(503, {"error": "存储数据暂不可用"})
    if packed is None:
        return self._json(503, {"error": "存储数据暂不可用"})
    return self._send_packed(packed, "application/json")


def get_disk_detail(self: QueryRequest, who: Viewer, path: str, deps: ViewDeps) -> None:
    f = deps.response.state_dir() / "snapshot.json"
    r = self._matched_route
    domain = parse_qs(urlsplit(self.path).query).get("domain", [None])[0]

    def _parts(u: Viewer) -> tuple[tuple, tuple] | None:
        snap_sig = deps.response.file_sig(f)
        if snap_sig is None:
            return None
        key, ver = deps.response.visibility(u, snap_sig)
        return (*key, domain), ver

    def _build(u: Viewer) -> Any:
        snap = deps.snapshot()
        data = {"disk": deps.disk.view_disk(u, snap, lite=False, domain=domain), "generated": (snap or {}).get("generated")}
        raw = json.dumps(deps.response.observation(data), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return deps.response.storage(u, raw)

    packed, _ = deps.response.load(
        *deps.caches.disk, who, _parts, _build,
        need=r.scope if r else "read", admin=bool(r and r.admin),
    )
    if packed is None:
        return self._send(503, "{}", "application/json")
    return self._send_packed(packed, "application/json", cache="private, no-cache")


def get_overview_occ(self: QueryRequest, who: Viewer, path: str, deps: ViewDeps) -> None:
    f = deps.response.state_dir() / "snapshot.json"
    r = self._matched_route
    q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
    plan_only = (q.get("plan_only") or "").strip().lower() in ("1", "true", "yes")
    project = q.get("project")
    days = deps.occ.occ_days(q.get("days"))
    days_key = 0 if plan_only else days

    def _parse_float(key: str) -> float | None:
        raw_v = q.get(key)
        if raw_v is None:
            return None
        try:
            fv = float(raw_v)
            return fv if math.isfinite(fv) else None
        except (ValueError, TypeError):
            return None

    raw_fh = _parse_float("plan_from_h")
    raw_uh = _parse_float("plan_until_h")
    raw_ft = _parse_float("plan_from")
    raw_ut = _parse_float("plan_until")

    def _plan_bucket(snap_obj: dict | None) -> tuple[int | None, int | None, float | None, float | None]:
        now_t = deps.occ.now(snap_obj)
        fh: int | None = None
        if raw_fh is not None:
            fh = max(0, min(720, int(math.floor(raw_fh))))
        elif raw_ft is not None:
            fh = max(0, min(720, int(math.floor((raw_ft - now_t) / 3600.0))))
        uh: int | None = None
        if raw_uh is not None:
            if 0 < raw_uh <= 720:
                uh = int(math.ceil(raw_uh))
        elif raw_ut is not None:
            dh = (raw_ut - now_t) / 3600.0
            if dh <= 720:
                uh = max((fh or 0) + 1, int(math.ceil(dh)))
        if fh is not None and uh is not None and uh <= fh:
            uh = fh + 1
        eff_from = (now_t + fh * 3600.0) if fh is not None else None
        eff_until = (now_t + uh * 3600.0) if uh is not None else None
        return fh, uh, eff_from, eff_until

    def _parts(u: Viewer) -> tuple[tuple, tuple] | None:
        snap_sig = deps.response.file_sig(f)
        if snap_sig is None:
            return None
        vis_lkey, ver = deps.response.visibility(u, snap_sig)
        snap_obj = deps.snapshot() if (raw_ft is not None or raw_ut is not None) else None
        fh, uh, _, _ = _plan_bucket(snap_obj)
        if deps.occ.occ_needs_usage(days_key, project):
            ver = (*ver, deps.usage_rev())
        return (vis_lkey, project, days_key, plan_only, fh, uh), ver

    def _build(u: Viewer) -> Any:
        snap_obj = deps.snapshot()
        _, _, eff_from, eff_until = _plan_bucket(snap_obj)
        raw = json.dumps(
            deps.response.observation(deps.occ.view_occ(u, snap_obj, days=days, project=project, plan_only=plan_only, plan_from=eff_from, plan_until=eff_until)),
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        return deps.response.pack(raw)

    packed, _ = deps.response.load(
        *deps.caches.occupancy, who, _parts, _build,
        need=r.scope if r else "read", admin=bool(r and r.admin),
    )
    if packed is None:
        return self._send(503, "{}", "application/json")
    return self._send_packed(packed, "application/json", cache="private, no-cache")


def series_range(self: QueryRequest, default: str | None, ranges: dict[str, tuple[int, int]]) -> str | None:
    raw = parse_qs(urlsplit(self.path).query, keep_blank_values=True).get("range")
    if raw is None:
        return default
    return raw[0].strip() if len(raw) == 1 and raw[0].strip() in ranges else ""


def get_host_series(self: QueryRequest, who: Viewer, path: str, deps: ViewDeps) -> None:
    hm = deps.series.host_path.fullmatch(path)
    if not hm:
        return self._get_not_found(path)
    f = deps.response.state_dir() / "snapshot.json"
    if deps.response.file_sig(f) is None:
        return self._send(503, "{}", "application/json")
    r = self._matched_route
    hid = unquote(hm[1])
    range_key = self._series_range(None)
    if range_key == "":
        return self._json(400, {"error": "range 参数仅支持 24h、7d 或 30d"})
    missing_snap = False

    def _parts(u: Viewer) -> tuple[tuple, tuple] | None:
        nonlocal missing_snap
        snap_sig = deps.response.file_sig(f)
        if snap_sig is None:
            missing_snap = True
            return None
        vis_lkey, ver = deps.response.visibility(u, snap_sig)
        if range_key is not None and Path(hid).name == hid:
            ver = (ver, deps.series.signature(f.parent / "series", hid), deps.usage_rev())
        return (vis_lkey, hid, range_key), ver

    def _build(u: Viewer) -> Any | None:
        data = deps.series.view_host_series(u, deps.snapshot(), hid, range_key=range_key)
        if data is None:
            return None
        raw = json.dumps(deps.response.observation(data), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return deps.response.storage(u, raw) if range_key is not None else deps.response.pack(raw)

    packed, _ = deps.response.load(
        *deps.caches.host, who, _parts, _build,
        need=r.scope if r else "read", admin=bool(r and r.admin),
    )
    if packed is None:
        if missing_snap:
            return self._send(503, "{}", "application/json")
        return self._json(404, {"error": "没有这台主机或无权查看"})
    return self._send_packed(packed, "application/json", cache="private, no-cache")


def get_pool_series(self: QueryRequest, who: Viewer, path: str, deps: ViewDeps) -> None:
    pm_m = deps.series.pool_path.fullmatch(path)
    if not pm_m:
        return self._get_not_found(path)
    range_key = self._series_range("24h")
    if not range_key:
        return self._json(400, {"error": "range 参数仅支持 24h、7d 或 30d"})
    f = deps.response.state_dir() / "snapshot.json"
    if deps.response.file_sig(f) is None:
        return self._send(503, "{}", "application/json")
    r = self._matched_route
    pid = unquote(pm_m[1])
    missing_snap = False

    def _parts(u: Viewer) -> tuple[tuple, tuple] | None:
        nonlocal missing_snap
        snap_sig = deps.response.file_sig(f)
        if snap_sig is None:
            missing_snap = True
            return None
        vis_lkey, vis_ver = deps.response.visibility(u, snap_sig)
        ser_sigs: tuple = ()
        try:
            pm_cfg = deps.series.list_pools()
            pcfg = pm_cfg.get(pid) if (u.role == "admin" or pid in deps.series.user_pools(u, pm_cfg)) else None
            if pcfg:
                sdir = deps.response.state_dir() / "series"
                cfg_hs = pcfg["active_hosts"] if "active_hosts" in pcfg else (pcfg.get("hosts") or ())
                ser_sigs = tuple((hid, deps.series.signature(sdir, hid)) for hid in cfg_hs)
        except deps.config_error:
            ser_sigs = ()
        return (vis_lkey, pid, range_key), (vis_ver, ser_sigs, deps.usage_rev())

    def _build(u: Viewer) -> Any | None:
        data = deps.series.view_pool_series(u, deps.snapshot(), pid, range_key=range_key)
        if data is None:
            return None
        raw = json.dumps(deps.response.observation(data), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return deps.response.storage(u, raw)

    packed, _ = deps.response.load(
        *deps.caches.pool, who, _parts, _build,
        need=r.scope if r else "read", admin=bool(r and r.admin),
    )
    if packed is None:
        if missing_snap:
            return self._send(503, "{}", "application/json")
        return self._json(404, {"error": "没有这个算力池或无权查看"})
    return self._send_packed(packed, "application/json", cache="private, no-cache")


def get_pool_queue(self: QueryRequest, who: Viewer, path: str, deps: ViewDeps) -> None:
    pm_m = deps.series.queue_path.fullmatch(path)
    if not pm_m:
        return self._get_not_found(path)
    qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)

    try:
        offset, limit = queue_page(qs, deps.series.default_limit, deps.series.max_limit)
    except ValueError as x:
        return self._json(400, {"error": str(x)})
    proj_flt = ((qs.get("project") or [""])[0]).strip()[:128] or None
    mem_flt = ((qs.get("member") or [""])[0]).strip()[:128] or None

    f = deps.response.state_dir() / "snapshot.json"
    if deps.response.file_sig(f) is None:
        return self._send(503, "{}", "application/json")
    r = self._matched_route
    pid = unquote(pm_m[1])
    missing_snap = False

    def _parts(u: Viewer) -> tuple[tuple, tuple] | None:
        nonlocal missing_snap
        snap_sig = deps.response.file_sig(f)
        if snap_sig is None:
            missing_snap = True
            return None
        vis_lkey, vis_ver = deps.response.visibility(u, snap_sig)
        return (vis_lkey, u.lang, pid, offset, limit, proj_flt or "", (mem_flt or "").lower()), vis_ver

    def _build(u: Viewer) -> Any | None:
        data = deps.series.view_pool_queue(
            u, deps.snapshot(), pid, offset=offset, limit=limit,
            project=proj_flt, member=mem_flt,
        )
        if data is None:
            return None
        raw = json.dumps(deps.response.observation(data), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return deps.response.pack(raw)

    packed, _ = deps.response.load(
        *deps.caches.queue, who, _parts, _build,
        need=r.scope if r else "read", admin=bool(r and r.admin),
    )
    if packed is None:
        if missing_snap:
            return self._send(503, "{}", "application/json")
        return self._json(404, {"error": "没有这个算力池或无权查看"})
    return self._send_packed(packed, "application/json", cache="private, no-cache")


def get_records_json(self: QueryRequest, who: Viewer, path: str, deps: ViewDeps) -> None:
    q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
    try:
        n, before = min(int(q.get("limit") or 200), 1000), float(q["before"]) if q.get("before") else None
        since_q = float(q["since"]) if q.get("since") else None
        days_q = float(q["days"]) if q.get("days") else None
    except ValueError:
        return self._json(400, {"error": "limit、before、since、days 要写数字"})
    if since_q is not None and since_q < 0:
        return self._json(400, {"error": "since 不能为负数"})
    if days_q is not None and not (0 < days_q <= 365):
        return self._json(400, {"error": "days 要在 0 到 365 之间"})
    raw_view = q.get("view") or None
    if raw_view and raw_view not in deps.records.views:
        return self._json(400, {"error": f"view 只能是 {'、'.join(deps.records.views)}"})
    host_q, who_q, q_str, cat, has_cats = q.get("host") or None, q.get("who") or None, q.get("q") or None, q.get("cat") or None, "cats" in q
    project_q = (q.get("project") or "").strip() or None
    to_q, ncat_q, nres_q = q.get("to") or None, q.get("ncat") or None, q.get("nres") or None
    pending_raw = (q.get("pending") or "").strip().lower()
    if pending_raw not in ("", "0", "1", "true", "false"):
        return self._json(400, {"error": "pending 只能是 1 或 0"})
    pending_q = pending_raw in ("1", "true")
    cats_only_raw = (q.get("cats_only") or "").strip().lower()
    if cats_only_raw not in ("", "0", "1", "true", "false"):
        return self._json(400, {"error": "cats_only 只能是 1 或 0"})
    cats_only = cats_only_raw in ("1", "true")
    eff_view = raw_view or ("report" if cat == "report" else "all" if cat else "key")
    if since_q is not None:
        since_ts = since_q
        since_key: tuple = ("s", since_q)
    elif days_q is not None:
        now_min = (int(deps.response.now()) // 60) * 60
        since_ts = max(0.0, now_min - days_q * 86400)
        since_key = ("d", days_q, now_min)
    else:
        since_ts = 0.0
        since_key = ("all",)
    r = self._matched_route

    def _parts(u: Viewer) -> tuple[tuple, tuple]:
        vis_lkey, vis_ver = deps.response.visibility(u)
        n_key = 0 if cats_only else n
        before_key = None if cats_only else before
        cats_key = "only" if cats_only else ("1" if has_cats else "0")
        to_key = None if cats_only else to_q
        ncat_key = None if cats_only else ncat_q
        nres_key = None if cats_only else nres_q
        pending_key = False if cats_only else pending_q
        rkey = (vis_lkey, n_key, before_key, project_q, host_q, who_q, q_str, cat, eff_view, since_key, cats_key, to_key, ncat_key, nres_key, pending_key)
        return rkey, (deps.records.signature(), vis_ver)

    def _build(u: Viewer) -> Any:
        f = cast("_Filters", dict(host=host_q, who=who_q, q=q_str, since=since_ts, view=eff_view,
                 to=to_q, ncat=ncat_q, nres=nres_q, pending=pending_q, see=deps.records.record_filter(u, host_q, project_q)))
        if cats_only:
            cats = Counter()
            views = Counter()
            deps.records.read(**f, cat=cat, before=None, limit=None, out_cats=cats, out_views=views, cats_only=True)
            payload: dict = {
                "view": eff_view,
                "cats": cats,
                "views": views,
            }
        else:
            cats = Counter() if has_cats else None
            views = Counter() if has_cats else None
            rows = deps.records.read(**f, cat=cat, before=before, limit=n + 1, out_cats=cats, out_views=views)
            ev_v = deps.records.event_view(u)
            payload = {
                "rows": [ev_v(e) for e in rows[:n]],
                "more": len(rows) > n,
                "view": eff_view,
                "cats": cats,
                "views": views,
            }
        if since_ts > 0:
            payload["since"] = since_ts
        raw = json.dumps(deps.response.observation(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return deps.response.pack(raw)

    packed, _ = deps.response.load(
        *deps.caches.records, who, _parts, _build,
        need=r.scope if r else "read", admin=bool(r and r.admin),
    )
    assert packed is not None
    return self._send_packed(packed, "application/json", cache="private, no-cache")
