"""共享盘：组里各服务器挂的同一块 NFS（各台的 /root/data1）。看板这边只读：
- 总量与剩余：自用主机 worker 每轮读的 statvfs（取最新的一台）；
- 按目录的用量：拿着扫描租约的那台 worker 轮流扫出的索引（labmon_worker.Disk，<worker 目录>/disk/index.json，变了才取回）。
这里做归属（一级目录 → 人）、增量与增速、历史与告警，给「组内服务器 · 共享盘」、人员抽屉、主机页与项目页用；
组内服务器上的 GPU 负载也按这张归属表归人（whose）。

    状态目录 overview/fleet/disk/：
        index.json    最近一次取回的索引
        owners.json   计量归属 owners、提醒线 limits 和独立的存储域成员绑定 storage
        scans.jsonl   各单位每扫一次一行 {t, u, b}；某时刻的占用按前后两次线性插值（留 35 天）
        hours.jsonl   每小时一行：df 总量、已用、剩余与各人占用（留 1 年）
        state.json    取回的索引在服务器上的修改时刻、已报过的告警（恢复后再报）、名单里各人的颜色（定下后不随排名变）
"""
from __future__ import annotations

import bisect
from collections import OrderedDict
from collections.abc import Callable, Container, Iterable, Mapping, Sequence
import copy
import hashlib
import json
import math
import re
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple, TypedDict

from .i18n import notice
from . import caps as CP
from . import fleet as F
from . import storage
from . import util
from . import store as DB
from .config import GIB, ConfigError, active_hosts, all_hosts, hosts_file, is_personal_host, is_shared_host, pools, resolve_person_colors
from .storage import DEFAULT_WORKER_HOME_DIR, PUBLIC_RES_DIRS, mount_roots, shared_mount_for
from .records import log_events
from .state import append_row, file_sig, iter_rows, load_json, load_json_strict, save_json, snapshot, state_root
from .worker import pure as WP

if TYPE_CHECKING:
    from .users import Ident

_Series = list[tuple[float, float]]
_Running = tuple[str, str | None, str | None, float | None]
_WriteResult = tuple[float, list[tuple[str, float]], float | None, float | None, int, tuple[tuple[str, float, float], ...]]


class DiskSettings(TypedDict):
    owners: dict[str, str]
    limits: dict[str, float]


class _Capacity(TypedDict):
    total: float
    free: float
    used: float
    t: float


class _Reclaimable(TypedDict):
    u: str
    path: str
    project: str
    kind: Literal["project", "cache", "scratch"]
    b: int
    idle_days: int
    m: float | None


class _WorkProject(TypedDict):
    b: int
    m: float | None
    d24: float
    top: list[list[str | float | None]]
    dir: str
    cache: int
    scratch: int
    active: bool
    idle_days: int
    reclaimable: bool


class WorkDisk(TypedDict):
    host: str | None
    label: str | None
    root: str
    total: float | None
    free: float | None
    used: float | None
    work_b: int | None
    t: float | None
    pending: int
    warn_gb: float | None
    stop_gb: float | None
    quota_gb: float | None
    low: bool
    quota_warn: bool
    disk_gate: DB.JsonRow | None
    dirs: list[DB.JsonRow]
    projects: dict[str, _WorkProject]
    common: dict[str, int]
    reclaimable: list[_Reclaimable]


class ProjectStorage(TypedDict):
    roots: list[str]
    b: float
    d24: float | None
    d7: float | None
    pending: int
    burst: bool
    dirs: list[DB.JsonRow]
    gone: list[DB.JsonRow]
    jobs: list[DB.JsonRow]
    at: float | None
    free: float | None
    total: float | None
    eta: float | None
    eta7: float | None
    warn_gb: float | None
    burst_gb: float | None
    bigwrite_gb: float | None
    local: dict[str, DB.JsonRow]
    standalone: dict[str, DB.JsonRow]


_VIEW_CACHE_LOCK = threading.Lock()
_VIEW_CACHE_MAX = 4
# disk_dir -> (ver_sig, aggregated_view_dict)：仅缓存轻量聚合结果，不把 35 天 scans.jsonl 钉进 _ROWS_CACHE（#530）
_VIEW_CACHE: OrderedDict[str, tuple[tuple[object, ...], DB.JsonRow]] = OrderedDict()

WARN_GB = 30            # 剩余低于这么多 GiB 告警（[fleet.disk] warn_gb 可改）
BIGWRITE_GB = 5         # 一个任务跑的期间它的项目目录在共享盘上净增超过这么多 GiB，给实验会话提示（bigwrite_gb，#53）
JOBS_S = 7 * 86400      # 任务写入量算多久以内结束的
JOB_WAIT_S = 86400      # 任务结束后项目目录下还有单位没重扫的，最多等这么久就按已扫到的算
SOON_D = 3              # 按近 24 小时的速度不到这么多天就满，且剩余已低于 SOON_FREE，告警（soon_days）
SOON_FREE = 0.2
BURST_GB = 30           # 一人近 24 小时增长超过这么多 GiB，且超过剩余的 BURST_FREE，告警（burst_gb）
BURST_FREE = 0.1
COLD = WP.COLD_BUCKET                # 分龄（7、30、90、365 天）从第几档起算“90 天没改过”
RECLAIM_DAYS = 14       # 独立主机本地工作盘闲置可回收提示门槛（天）：超过 14 天未修改 + 无活跃队列 + >= 1 GiB（#114）
RECLAIM_MIN_B = GIB     # 独立主机闲置可回收提示最小体积（1 GiB）
SCANS_KEEP = 35 * 86400
HOURS_KEEP = 366 * 86400
LIST_S = 600            # worker 多久列一次目录（删掉的目录在两次之间消失）
USER_ALERT_COOL_S = 6 * 3600   # 共享盘个人超线/暴涨定向推送冷却（秒，#489）：恢复后短时间内再次越线不重复轰炸
PUBLIC = "公共"


def shared_top_dir(path: str | None, root: str | None, *, allow_nested: bool = False) -> str | None:
    """提取路径在共享盘 root 下的首级目录名：
    - allow_nested=False（缺省，供 default_public_dirs 使用）：仅匹配直接位于根下一级的 <root>/<dir>，
      排除 <root>/<person>/labmon 等个人子目录，避免误把个人目录归为公共；
    - allow_nested=True（供 _worker_home_dirs 脱敏使用）：同时匹配多级路径 <root>/<dir>/... 对应的共享盘一级根，
      防止 worker_home 置于公共目录子路径（如 <root>/weights/sys_wk）下时泄露内部路径或 top。"""
    if not isinstance(path, str) or not isinstance(root, str):
        return None
    wh = path.strip().rstrip("/")
    rt = root.strip().rstrip("/")
    if not wh or not rt or not wh.startswith(rt + "/"):
        return None
    rel = wh[len(rt) + 1:].strip("/")
    if not rel:
        return None
    if not allow_nested and "/" in rel:
        return None
    top = rel.split("/", 1)[0].strip()
    if not top or top in (".", ".."):
        return None
    return top


def shared_root_for(h: DB.JsonRow, path: str | None = None) -> str | None:
    """取包含指定路径的共享挂载点。未指定路径时先匹配 data_root，再用首个公共挂载点。"""
    cfg = h
    if "status" in h and "shared" not in h:
        cfg = next((c for c in all_hosts() if c["id"] == h.get("id")), h)
    if not _is_shared_host(h if "status" in h else None, cfg):
        return None
    return shared_mount_for(cfg.get("shared"), h.get("data_root"), path)


def _shared_roots_and_worker_homes(root: str | None = None,
                                   hosts: list[DB.JsonRow] | None = None, *, domain_id: str | None = None
                                   ) -> tuple[list[str], list[tuple[str, list[str]]], list[str]]:
    """汇齐共享盘根目录集合，以及配置态/快照态共享盘主机与算力池的实际 worker_home（唯一实现，排除独立机与遍历顺序依赖）。"""
    fixed_root = root.strip().rstrip("/") if isinstance(root, str) and root.strip() else None
    roots: list[str] = [fixed_root] if fixed_root else []
    cfg_hosts: list[DB.JsonRow] = []
    try:
        cfg_hosts = list(all_hosts())
    except Exception:
        cfg_hosts = []
    cfg_by_id = {str(h.get("id")): h for h in cfg_hosts if isinstance(h, dict) and h.get("id") is not None}

    wh_items: list[tuple[str, list[str]]] = []
    for h in [*(hosts or []), *cfg_hosts]:
        if not isinstance(h, dict):
            continue
        is_entry = "status" in h
        hcfg = cfg_by_id.get(str(h.get("id"))) if is_entry and h.get("id") is not None else (None if is_entry else h)
        if domain_id and (storage.storage_domain_id(h) or storage.storage_domain_id(hcfg or {}) or LEGACY_DOMAIN) != domain_id:
            continue
        if not _is_shared_host(h if is_entry else None, hcfg):
            continue
        sh = h.get("shared") if h.get("shared") is not None else (hcfg.get("shared") if hcfg else None)
        h_roots = mount_roots(sh)
        if not fixed_root:
            for r in h_roots:
                if r not in roots:
                    roots.append(r)
        wh = h.get("worker_home") if h.get("worker_home") is not None else (hcfg.get("worker_home") if hcfg else None)
        if wh:
            wh_items.append((wh, h_roots))

    pool_whs: list[str] = []
    try:
        from .config import pools
        for p in pools().values():
            if domain_id and not any((storage.storage_domain_id(cfg_by_id.get(hid, {})) or LEGACY_DOMAIN) == domain_id
                                     for hid in p.get("hosts", ())):
                continue
            wh = p.get("worker_home")
            if wh:
                pool_whs.append(wh)
    except Exception:
        pass
    return roots, wh_items, pool_whs


def _is_split_public(top: str, owner: str | None, pub_cf: set[str], known_names: set[str] | None = None) -> bool:
    """判断 owners.json 中的 top -> owner 是否为「将默认公共目录单独拆出为非人独立目录」：
    top 命中默认公共目录（不区分大小写）、owner 与 top 完全一致且未精确命中已登记人员名。"""
    if not isinstance(top, str) or not isinstance(owner, str):
        return False
    t_clean, o_clean = top.strip(), owner.strip()
    if not t_clean or not o_clean or o_clean != t_clean:
        return False
    if t_clean.casefold() not in pub_cf:
        return False
    return o_clean not in (known_names or ())


def default_public_dirs(root: str | None = None, hosts: list[DB.JsonRow] | None = None, *, domain_id: str | None = None) -> tuple[str, ...]:
    """共享盘默认归入「公共」的一级目录名集合（唯一实现）：
    包含 PUBLIC_RES_DIRS（envs/datasets/weights）、DEFAULT_WORKER_HOME_DIR（labmon），
    以及当前配置共享盘主机与算力池直接位于共享盘根下一级的 worker_home 目录名。"""
    roots, wh_items, pool_whs = _shared_roots_and_worker_homes(root, hosts, domain_id=domain_id)
    return public_dirs_for(root, roots, wh_items, pool_whs)


def public_dirs_for(root: str | None, roots: list[str], wh_items: list[tuple[str, list[str]]],
                    pool_whs: list[str]) -> tuple[str, ...]:
    """由已知挂载和工作目录生成公共目录，离线预检无需加载本机配置。"""
    dirs: list[str] = [*PUBLIC_RES_DIRS, DEFAULT_WORKER_HOME_DIR]
    seen_low = {d.lower() for d in dirs}

    def _add(seg: str | None) -> None:
        if seg and seg.lower() not in seen_low:
            seen_low.add(seg.lower())
            dirs.append(seg)

    fixed_root = root.strip().rstrip("/") if isinstance(root, str) and root.strip() else None
    for wh, h_roots in wh_items:
        match_roots = [fixed_root] if fixed_root else (h_roots or roots)
        for r in match_roots:
            _add(shared_top_dir(wh, r, allow_nested=False))
    for wh in pool_whs:
        for r in roots:
            _add(shared_top_dir(wh, r, allow_nested=False))
    return tuple(dirs)


def _worker_home_dirs(root: str | None = None, hosts: list[DB.JsonRow] | None = None, *,
                      domain_id: str | None = None, snap_wh_dirs: tuple[str, ...] | list[str] | set[str] | None = None,
                      public_dirs: tuple[str, ...] | list[str] | set[str] | None = None) -> set[str]:
    """提取需要折叠脱敏的系统 worker_home 一级目录根集合（小写，唯一实现，#938）：
    1. 始终包含 DEFAULT_WORKER_HOME_DIR（labmon）；
    2. 直接从共享盘主机与算力池的实际 worker_home 路径（含一级与多级子路径）提取共享盘一级根，
       与 PUBLIC_RES_DIRS（envs/datasets/weights）重名时仍优先脱敏；
    3. 合并快照内部字段 worker_home_dirs（覆写/离线态一致）；
    4. 仅当历史旧快照不含 worker_home_dirs 时，按 public_dirs - PUBLIC_RES_DIRS 兜底兼容自定义一级 worker_home。"""
    out = {DEFAULT_WORKER_HOME_DIR.casefold()}
    fixed_root = root.strip().rstrip("/") if isinstance(root, str) and root.strip() else None
    roots, wh_items, pool_whs = _shared_roots_and_worker_homes(root, hosts, domain_id=domain_id)
    for wh, h_roots in wh_items:
        match_roots = [fixed_root] if fixed_root else (h_roots or roots)
        for r in match_roots:
            seg = shared_top_dir(wh, r, allow_nested=True)
            if seg:
                out.add(seg.casefold())
    for wh in pool_whs:
        for r in roots:
            seg = shared_top_dir(wh, r, allow_nested=True)
            if seg:
                out.add(seg.casefold())
    if isinstance(snap_wh_dirs, (list, tuple, set)):
        for d in snap_wh_dirs:
            if isinstance(d, str) and d.strip():
                out.add(d.strip().casefold())
    elif public_dirs is not None:
        res_cf = {d.casefold() for d in PUBLIC_RES_DIRS}
        for d in public_dirs:
            if isinstance(d, str):
                s = d.strip().casefold()
                if s and s not in res_cf:
                    out.add(s)
    return out


def _sanitize_public_owner(entry: DB.JsonRow, wh_dirs_cf: set[str],
                           explicit_owners: dict[str, str] | None = None) -> DB.JsonRow | None:
    """将共享盘「公共」分组裁剪脱敏为普通用户只读投影（唯一实现，绝不原地修改共享快照，#938）：
    1. 排除 owners.json 在快照刷新前已改归他人或单独拆出的非公共目录；
    2. 系统 worker_home（labmon 及配置的一级 worker_home）折叠为单条一级汇总单位并剥离全部子路径与 top，防泄露主机名或他人项目标识；
    3. 根目录散文件（.）强制剥离 top，各 unit 错误信息脱敏为通用短文；
    4. 剥离管理员提醒线/超线管理态（limit=None, over=False）。"""
    removed_dirs = {
        seg for seg, own in (explicit_owners or {}).items()
        if seg and seg != "." and own != PUBLIC
    }
    raw_dirs = [d.strip() for d in (entry.get("dirs") or []) if isinstance(d, str) and d.strip()]
    dirs = [d for d in raw_dirs if d not in removed_dirs]
    if raw_dirs and not dirs:
        return None
    had_removed = any(d in removed_dirs for d in raw_dirs)

    out = {
        "name": PUBLIC,
        "person": False,
        "public": True,
        "dirs": dirs,
        "b": entry.get("b") or 0,
        "n": entry.get("n") or 0,
        "m": entry.get("m"),
        "cold": entry.get("cold") or 0,
        "d24": entry.get("d24") or 0,
        "d7": entry.get("d7") or 0,
        "t0": entry.get("t0"),
        "pending": entry.get("pending") or 0,
        "limit": None,
        "over": False,
        "spark": [list(pt) for pt in (entry.get("spark") or []) if isinstance(pt, (list, tuple)) and len(pt) == 2],
    }

    if isinstance(entry.get("units"), list):
        kept_units: list[DB.JsonRow] = []
        wh_groups: dict[str, list[DB.JsonRow]] = {}
        raw_pending = 0
        raw_done_units: list[DB.JsonRow] = []
        raw_all_units: list[DB.JsonRow] = []
        for u in entry["units"]:
            if not isinstance(u, dict):
                continue
            u_str = str(u.get("u") or "").strip()
            top = u_str.split("/", 1)[0] if u_str else "."
            if top in removed_dirs:
                continue
            raw_all_units.append(u)
            if u.get("b") is None:
                raw_pending += 1
            else:
                raw_done_units.append(u)
            if top.casefold() in wh_dirs_cf or (top != "." and top not in PUBLIC_RES_DIRS):
                wh_groups.setdefault(top, []).append(u)
                continue
            kept_units.append({
                "u": u_str or ".",
                "b": u.get("b"),
                "n": u.get("n"),
                "m": u.get("m"),
                "cold": u.get("cold") or 0,
                "d24": u.get("d24") or 0,
                "d7": u.get("d7") or 0,
                "t": u.get("t"),
                "s": u.get("s"),
                "due": u.get("due"),
                "err": "扫描出错" if u.get("err") else None,
                **{k: u[k] for k in ("history_since", "partial", "omitted") if k in u and top in PUBLIC_RES_DIRS},
                **({"children": [{k: c[k] for k in ("name", "b", "n", "m", "cold", "is_dir", "external", "symlink") if k in c}
                                 for c in u["children"]]} if "children" in u and top in PUBLIC_RES_DIRS else {}),
                "top": [] if top == "." else [list(x) for x in (u.get("top") or [])[:5] if isinstance(x, (list, tuple))],
            })
        for wh_top, items in wh_groups.items():
            done = [x for x in items if x.get("b") is not None]
            t_vals = [x["t"] for x in done if x.get("t") is not None]
            m_vals = [x["m"] for x in done if x.get("m") is not None]
            kept_units.append({
                "u": wh_top,
                "b": sum(x["b"] for x in done) if done else None,
                "n": sum(x.get("n") or 0 for x in done) if done else None,
                "m": max(m_vals) if m_vals else None,
                "cold": sum(x.get("cold") or 0 for x in done),
                "d24": sum(x.get("d24") or 0 for x in items),
                "d7": sum(x.get("d7") or 0 for x in items),
                "t": min(t_vals) if t_vals else None,
                "s": None,
                "due": None,
                "err": "部分子目录扫描出错" if any(x.get("err") for x in items) else None,
                "top": [],
            })
        kept_units.sort(key=lambda x: -(x["b"] if x.get("b") is not None else -1))
        out["units"] = kept_units
        if had_removed:
            if not kept_units and not dirs:
                return None
            out["b"] = sum(x["b"] for x in raw_done_units)
            out["n"] = sum(x.get("n") or 0 for x in raw_done_units)
            m_all = [x["m"] for x in raw_done_units if x.get("m") is not None]
            out["m"] = max(m_all) if m_all else None
            out["cold"] = sum(x.get("cold") or 0 for x in raw_done_units)
            out["d24"] = sum(x.get("d24") or 0 for x in raw_all_units)
            out["d7"] = sum(x.get("d7") or 0 for x in raw_all_units)
            t_all = [x["t"] for x in raw_done_units if x.get("t") is not None]
            out["t0"] = min(t_all) if t_all else None
            out["pending"] = raw_pending
    return out


LEGACY_DOMAIN = "@shared"
_INDEX_LOCK = threading.Lock()


def _f(name: str, scope: str = "") -> Path:
    # 域名区分大小写，文件系统未必区分。任何外来字符串都不直接拼路径。
    prefix = "domains/" + scope.encode().hex() + "/" if scope else ""
    return F.state_file("disk/" + prefix + name)


def _default_domain(*, pin: bool = False) -> str:
    """首次接入命名域时，按旧索引的扫描者和根绑定原文件，以后配置重排不迁移历史。"""
    path = _f("default.json")
    saved = load_json_strict(path, {})
    if saved:
        return saved["domain"]
    hosts = [h for h in all_hosts() if _is_shared_host(None, h)]
    keys = [storage.storage_domain_id(h) or LEGACY_DOMAIN for h in hosts]
    if not any(k != LEGACY_DOMAIN for k in keys):
        return LEGACY_DOMAIN
    old = load_json(_f("index.json"), {})
    root = old.get("root")
    matches = [k for h, k in zip(hosts, keys) if not root or shared_root_for(h) == root]
    key = next((k for h, k in zip(hosts, keys) if h.get("id") == old.get("host") and k in matches),
               matches[0] if matches else LEGACY_DOMAIN)
    if pin:
        save_json(path, {"domain": key})
    return key


def _scope(domain_id: str | None, *, pin: bool = False) -> str:
    return domain_id if domain_id and domain_id != _default_domain(pin=pin) else ""


def shared_views(disk: dict) -> list[dict]:
    """默认盘完整字段只存一份。其余共享域随快照保留原始聚合，出站须经用户投影。"""
    if not disk:
        return []
    return ([disk] if disk.get("df") or "domains" not in disk else []) + [
        d for d in disk.get("domains", ()) if d.get("kind") == "shared" and d.get("domain_id") != disk.get("domain_id")]



def _rows(name: str, scope: str = "") -> list[DB.JsonRow]:
    """scans.jsonl、hours.jsonl：流式 iter_rows 读取，不把长保留期原始扫描行钉进 _ROWS_CACHE（#530）。"""
    return list(iter_rows(_f(name, scope)))


def seen(domain_id: str | None = None) -> int:
    """已取回的索引在服务器上的修改时刻：采集时没变就不再传。"""
    return int(load_json(_f("state.json", _scope(domain_id)), {}).get("mtime") or 0)


def absorb(part: str, t: float, domain_id: str | None = None, *, root: str | None = None) -> None:
    if not part.strip():
        return
    with _INDEX_LOCK:
        _absorb(part, t, _scope(domain_id, pin=True), root)


def _absorb(part: str, t: float, scope: str, root: str | None) -> None:
    """采集取回的一段（第一行是服务器上索引的修改时刻，后面是索引，没变时为空）：存下索引，各单位新扫的一次记进 scans.jsonl。
    新出现的单位（不是拆开来的）从上次见到索引时算 0，消失的（删掉了）记一次 0，增量才不漏掉新建与删除。"""
    head, _, body = part.strip().partition("\n")
    if not body.strip():
        return
    try:
        ix = json.loads(body)
    except ValueError:
        return
    if root and ix.get("root") and WP.path_key(root) != WP.path_key(ix["root"]):
        return
    old = load_json(_f("index.json", scope), {})
    if (ix.get("t") or 0) < (old.get("t") or 0):
        return
    ou, nu, split = old.get("units") or {}, ix.get("units") or {}, set(ix.get("split") or [])
    # 刚拆开、还没列过的目录（扫得太慢、新登记的项目根；上一份索引里它下面还没有单位）：下面的单位是原来那个拆出来的，不算新建。
    # 不只比相邻两份索引的 split：worker 拆开时先并进 split、去掉父单位，子单位要等下一次列目录，看板可能在中间取回一份（PR #56 审查）。
    # 代价是原来空着的目录拆开后第一次新建的不从 0 算，只漏一次。
    fresh = [s for s in split if not any(o.startswith(s + "/") for o in ou)]
    born = lambda u: ou and u not in ou and not any(u.startswith(s + "/") for s in fresh)
    rows = []
    for u, r in nu.items():
        if r.get("t") is None or r.get("b") is None or (ou.get(u) or {}).get("t") == r["t"]:
            continue
        if born(u) and old.get("t"):
            rows.append({"t": old["t"], "u": u, "b": 0})
        elif r.get("pt") and r.get("pb") is not None and (ou.get(u) or {}).get("t") != r["pt"]:
            rows.append({"t": r["pt"], "u": u, "b": r["pb"]})       # 中间漏取过一次
        rows.append({"t": r["t"], "u": u, "b": r["b"]})
    gone = ix.get("listed") or ix.get("t") or t
    for u, r in ou.items():
        if u not in nu and u not in split and r.get("b") is not None:
            rows += [{"t": max(r["t"], gone - LIST_S), "u": u, "b": r["b"]}, {"t": gone, "u": u, "b": 0}]
    for row in sorted(rows, key=lambda r: r["t"]):
        append_row(_f("scans.jsonl", scope), row, SCANS_KEEP, t)
    save_json(_f("index.json", scope), ix)
    st = load_json(_f("state.json", scope), {})
    st["mtime"] = int(head.strip() or 0) if head.strip().isdigit() else 0
    save_json(_f("state.json", scope), st)


def _at(ser: _Series, t: float) -> float:
    """[(t, b)] 按时刻排好：t 时的占用（两次之间线性插值，第一次以前按第一次，最后一次以后按最后一次）。"""
    k = bisect.bisect_left(ser, (t, -1))
    if k == 0:
        return ser[0][1]
    if k == len(ser):
        return ser[-1][1]
    (t0, b0), (t1, b1) = ser[k - 1], ser[k]
    return b0 + (b1 - b0) * (t - t0) / (t1 - t0) if t1 > t0 else b1


def _series(scope: str = "") -> dict[str, _Series]:
    by: dict[str, _Series] = {}
    for r in iter_rows(_f("scans.jsonl", scope)):
        by.setdefault(r["u"], []).append((r["t"], r["b"]))
    return {u: sorted(v) for u, v in by.items()}


def owners_sig() -> tuple[int, int, int] | None:
    """共享盘归属与提醒线配置文件（owners.json）的文件签名（唯一出口，供 disk._view_sig 与 serve 响应缓存键共用，#938）。"""
    return file_sig(_f("owners.json"))


def _metering_key(data: dict, field: str) -> str:
    legacy = "dirs" if field == "owners" else "quotas"
    return legacy if legacy in data and field not in data else field


def _metering(data: dict) -> DiskSettings:
    return {"owners": data.get(_metering_key(data, "owners")) or {},
            "limits": data.get(_metering_key(data, "limits")) or {}}


class _DomainInfo(NamedTuple):
    root: str
    reserved: set[str]
    single: bool
    scanners: set[str]


def _domain_info(domain: str) -> _DomainInfo:
    from . import config as C
    cfg = C._read_toml(hosts_file())
    domains = cfg.get("storage", {})
    row = domains.get(domain)
    if not row:
        raise ValueError(f"未定义的存储域 {domain}")
    root = row["root"]
    reserved = _worker_home_dirs(root, domain_id=domain)
    if home := shared_top_dir(row["worker_home"], root, allow_nested=True):
        reserved.add(home.casefold())
    # 只认扫描主机的主存储域，read_storage 可含同路径的其他域。
    scanners = {h["id"] for h in cfg.get("hosts", ()) if h.get("id") and storage.storage_domain_id(h) == domain}
    return _DomainInfo(root, reserved, len(domains) == 1, scanners)


def _read_owners() -> dict:
    """涉及授权或残留核验时，坏文件不能当作没有绑定。"""
    try:
        return load_json_strict(_f("owners.json"), {})
    except (ValueError, OSError) as e:
        raise ConfigError("无法读取 owners.json，请管理员修复后重试") from e


def _metering_data(data: dict, domain_id: str | None, *, write: bool = False) -> dict:
    if not _scope(domain_id, pin=write):
        return data
    if write:
        return data.setdefault("storage", {}).setdefault(domain_id, {})
    return data.get("storage", {}).get(domain_id, {})


def settings(*, domain_id: str | None = None) -> DiskSettings:
    """旧接口只读计量字段。指定域时用已确认绑定补齐计量归属，显式改归仍优先。"""
    from . import users as U
    data = load_json(_f("owners.json"), {}) if domain_id is None else _read_owners()
    result = _metering(_metering_data(data, domain_id))
    if domain_id and domain_id != LEGACY_DOMAIN:
        reserved = _domain_info(domain_id).reserved
        users = U._read()["users"]
        bound = storage.member_owners(data, domain_id, users, U.people_of(users), reserved)
        result["owners"] = {**bound, **result["owners"]}
    return result


def member_references(account: str) -> list[str]:
    try:
        return storage.member_references(_read_owners(), account)
    except ValueError as e:
        raise ConfigError("无法核对 owners.json 的存储域成员绑定，请管理员修复后重试") from e


def set_member_dirs(account: str, domain_id: str, primary: str | None, aliases: list[str] | None = None,
                    *, who: Ident) -> None:
    """主节点管理员整组确认，primary=None 解绑。与建号、删号同序持锁。"""
    from . import lease
    from . import users as U
    from .config import HOSTS_LOCK

    domain = storage.member_domain(domain_id)
    with HOSTS_LOCK:
        U.recheck(who, "admin", admin=True)
        lease.need("修改存储域成员目录")
        reserved: set[str] = set()
        uid = None
        if primary is not None:
            reserved = _domain_info(domain).reserved
            uid = U.account_uid(account)

        def change(data: dict) -> None:
            storage.update_member_dirs(data, domain, account, uid, primary, [] if aliases is None else aliases, reserved)

        F.edit_state("disk/owners.json", change, strict=True)


def member_dirs(account: str, host_or_domain: str | Mapping, *, snap: DB.JsonRow | None = None) -> storage.MemberDirs:
    """为唯一解析器装配账号、域与磁盘证据。快照和旧归属只参与未绑定时的候选发现。"""
    from . import users as U
    domain = storage.member_domain(host_or_domain)
    info = _domain_info(domain)
    users = U._read()["users"]
    key = U._key(users, account)
    if not key:
        raise ValueError("请指定已有账号")
    data = _read_owners()

    def discover() -> Mapping[str, str]:
        person, error = U.people_of(users)[key]
        if error:
            raise ValueError(error)
        return _disk_dir_owners(snap, info.root, key, person, discovery=_metering(_metering_data(data, domain))["owners"],
                                domain=info, domain_id=domain)[0]

    return storage.resolve_member_dirs(key, domain, data=data, user=users[key], reserved=info.reserved, discover=discover)


def _disk_dir_owners(snap: DB.JsonRow | None, root: str | None, user: str,
                     person: str | None, *, top: str | None = None,
                     discovery: dict[str, str] | None = None,
                     domain: _DomainInfo | None = None, domain_id: str | None = None) -> tuple[dict[str, Literal["self", "other"]], str | None]:
    """按归属索引的口径区分本人和他人的一级目录。显式改归优先于旧快照。"""
    from .users import people_of

    def _valid_seg(seg: object) -> str | None:
        if not isinstance(seg, str):
            return None
        s = seg.strip()
        if discovery is not None and s != seg:
            return None
        if not s or s in (".", "..") or "/" in s or "\\" in s or "\x00" in s:
            return None
        return s

    cur_snap = snapshot() if snap is None else snap
    dk = (cur_snap or {}).get("disk") if isinstance(cur_snap, dict) else None
    disk = dk if isinstance(dk, dict) else {}
    if domain_id and disk.get("domains"):
        disk = next((d for d in shared_views(disk) if d.get("domain_id") == domain_id), {})
    if root and disk.get("root") and WP.path_key(root) != WP.path_key(disk["root"]):
        disk = {}
    if domain is not None:
        scanner = disk.get("scanner")
        if not disk.get("root") or not isinstance(scanner, str) or scanner not in domain.scanners:
            disk = {}
    pub_cf = {d.casefold() for d in default_public_dirs(root or disk.get("root"), domain_id=domain_id)}
    people = people_of()
    known_names = set(_names(F.conf()))
    known_names.update(fp.strip() for fp, _ in people.values() if fp)
    if person:
        known_names.add(person.strip())
    names = sorted(known_names)
    accounts = {account.casefold() for account in people}
    accounts.add(user.strip().casefold())
    known_cf = {n.casefold() for n in names}
    allow_user = _allow_user_owner(user, person, known_cf, people_map=people)
    # 旧围栏原先只读取 owners，不能把新增的计量来源或成员绑定送进旧围栏。
    source = (load_json(_f("owners.json"), {}).get("owners") or {}) if discovery is None else discovery
    owners_map = {key.strip(): own.strip() for key, own in source.items()
                  if _valid_seg(key) and isinstance(own, str) and own.strip()}

    # 快照只提供候选目录。保留仅在快照中记录的异名映射，已撤销的显式归属不再使用。
    explicit = set(owners_map)
    # 旧计量表没有域 ID。多域时只有同域扫描证实的目录才能成为候选。
    segments = explicit.copy() if domain is None or domain.single else set()
    previous = disk.get("owners_set") or {}
    for entry in disk.get("owners") or ():
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        for d in entry.get("dirs") or ():
            seg = _valid_seg(d)
            if not seg or (top and seg != top):
                continue
            segments.add(seg)
            key = seg.casefold()
            if seg in previous or seg in explicit:
                continue
            if entry.get("public") or name == PUBLIC:
                if discovery is not None:
                    owners_map[seg] = PUBLIC
                continue
            if not isinstance(name, str) or not name.strip() or name.casefold() == key:
                continue
            if discovery is not None or (key not in pub_cf and key not in accounts and key not in known_cf):
                owners_map.setdefault(seg, name.strip())

    def relation(seg: str) -> Literal["self", "other"] | None:
        name = owner_of(seg, owners_map, names, pub_cf)
        if name == PUBLIC or _is_split_public(seg, owners_map.get(seg), pub_cf, known_names):
            return None
        personal = name.casefold() in known_cf
        if _match_owner_kind(name, (seg,), is_person=personal, person=person, user=user, allow_user=allow_user,
                             explicit_owners=owners_map, known_names=known_names, pub_cf=pub_cf):
            return "self"
        if personal or name.casefold() in accounts or seg in owners_map:
            return "other"
        return None

    out: dict[str, Literal["self", "other"]] = {}
    for candidate in [top] if top else sorted(segments):
        kind = relation(candidate)
        if kind:
            out[candidate] = kind
        elif discovery is not None:
            out[candidate] = "other"
    if discovery is not None:
        # 公共和未认领的已有目录也占位。无扫描记录时仍检查账号名与他人登记名的冲突。
        fallback = user.strip().lower()
        for seg in explicit - segments:
            if relation(seg) != "self":
                out[seg] = "other"
        if relation(fallback) != "self" and not any(s.casefold() == fallback for s in segments):
            out[fallback] = "other"
        return out, None
    if not top:
        # 同一来源内按账号、人员、目录名排序，不依赖扫描顺序。
        own = [seg for seg, kind in out.items() if kind == "self"]
        if own:
            account = user.strip().lower()
            bound = (person or "").strip().lower()
            return out, min(own, key=lambda seg: (seg not in explicit, seg.lower() != account, seg.lower() != bound, seg))
        for raw in (user, person):
            fallback = _valid_seg(raw)
            if fallback and relation(fallback.lower()) == "self":
                return out, fallback.lower()
    return out, None


def disk_dir_relation(path: str, root: str, user: str, person: str | None) -> Literal["self", "other"] | None:
    """只认共享根下的一级目录。公共、拆出及未认领目录不算他人的个人目录。"""
    top = shared_top_dir(path, root, allow_nested=True)
    if not top:
        return None
    owners, _ = _disk_dir_owners(None, root, user, person, top=top)
    return owners.get(top)


def person_disk_dir(user: str, person: str | None = None, *, snap: DB.JsonRow | None = None, root: str | None = None) -> str | None:
    """仅推荐新建目录，依次考虑显式归属、快照和可用的账号或人员名。"""
    _, default = _disk_dir_owners(snap, root, user, person)
    return default


def _set_metering(field: Literal["owners", "limits"], key: str, value: str | float | None, domain_id: str | None) -> tuple[DiskSettings, object]:
    """只改指定字段，保留旧文件的字段名、成员绑定与未知扩展。"""
    if domain_id is not None and domain_id != LEGACY_DOMAIN:
        if not isinstance(domain_id, str):
            raise ValueError("存储域 ID 无效")
        _domain_info(storage.member_domain(domain_id))

    def change(data: dict) -> tuple[DiskSettings, object]:
        data = _metering_data(data, domain_id, write=True)
        target = _metering_key(data, field)
        if data.get(target) is None:
            data[target] = {}
        entries = data[target]
        was = entries.pop(key, None)
        if value is not None:
            entries[key] = value
        return _metering(data), was

    return F.edit_state("disk/owners.json", change, strict=True)


def set_owner(top: str, owner: str | None, *, domain_id: str | None = None) -> DiskSettings:
    """一级目录归给谁（人名、「公共」或目录名本身以拆出独立目录）；owner 为空就回到缺省（默认公共目录归「公共」，其余与名字对得上的人，否则目录名本身）。"""
    top = (top or "").strip().strip("/")
    if not top or "/" in top:
        raise ValueError(f"要写共享盘根下的一级目录名：{top or '（空）'}")
    s, was = _set_metering("owners", top, (owner or "").strip() or None, domain_id)
    now = s["owners"].get(top)
    if now != was:
        log_events([{"kind": "config", "who": now or was, "msg": f"共享盘目录 {top} 归到 {now or '缺省'}（原来 {was or '缺省'}）"}])
    return s


def set_limit(name: str, gb: str | float | None, *, domain_id: str | None = None) -> DiskSettings:
    """这人的提醒线（GiB）：超过时标红、记事件，并定向提醒本人非管理员账号（带冷却去重，#489）；gb 为空就去掉。"""
    s, was = _set_metering("limits", name, None if gb is None or gb == "" else float(gb), domain_id)
    now, gib = s["limits"].get(name), (lambda x: "没有" if x is None else f"{x:g} GiB")
    if now != was:
        log_events([{"kind": "config", "who": name, "msg": f"{name} 在共享盘上的提醒线改为 {gib(now)}（原来 {gib(was)}）"}])
    return s


def _names(cfg: DB.JsonRow | None) -> list[str]:
    """人员名单里的名字（一级目录名与它不分大小写对上就归这人）。"""
    names = set(F.registered_people()) | {s["holder"] for s in (cfg or {}).get("servers", [])}
    names.update(F.host_holder(h, cfg) for h in all_hosts() if h.get("platform_job"))
    names.add(F.legacy_person(cfg))
    return sorted(names - {None})


def owner_of(top: str, owners: dict[str, str], names: list[str],
             public_dirs: Sequence[str] | set[str] | None = None) -> str:
    if top in owners:
        return owners[top]
    if top == ".":
        return PUBLIC
    pubs = default_public_dirs() if public_dirs is None else public_dirs
    if top.lower() in {d.lower() for d in pubs}:
        return PUBLIC
    return {n.lower(): n for n in names}.get(top.lower(), top)


def whose(cfg: DB.JsonRow | None, hosts: list[DB.JsonRow]) -> Callable[[Iterable[str | None]], str | None]:
    """按路径归人的函数（组内服务器的 GPU 负载用）：依次看给的工作目录与命令行，第一个落在共享盘一级目录下、
    且这个目录归到名单里的人的，就是这人；都对不上返回 None。hosts：主机清单里的主机（取共享盘挂载点）。"""
    first = next((h for h in hosts if h.get("shared")), {})
    root = shared_mount_for(first.get("shared"), first.get("data_root"))
    if not root:
        return lambda texts: None
    owners, names = settings(domain_id=storage.storage_domain_id(first))["owners"], _names(cfg)
    pub_dirs = default_public_dirs(root, hosts)
    pat = re.compile(re.escape(root.rstrip("/")) + r"/([^/\s'\"]+)")

    def f(texts: Iterable[str | None]) -> str | None:
        for x in texts:
            for top in pat.findall(x or ""):
                o = owner_of(top, owners, names, pub_dirs)
                if o in names:
                    return o
        return None
    return f


def _is_local_host(e: DB.JsonRow | None, hcfg: DB.JsonRow | None = None) -> bool:
    """按唯一能力模型判定主机是否使用常驻本机工作盘（home[0] == 'local'，配置态与快照态合并兜底）。"""
    return (bool(e) and CP.caps_of_entry(e).home[0] == "local") or (bool(hcfg) and CP.host_caps(hcfg).home[0] == "local")


def _is_shared_host(e: DB.JsonRow | None, hcfg: DB.JsonRow | None = None) -> bool:
    """按唯一能力模型判定主机是否挂载共享集群盘（仅 home[0] == 'shared'，同时排除独立本机盘与临时实例盘，#739）。"""
    if e and CP.caps_of_entry(e).home[0] != "shared":
        return False
    if hcfg and CP.host_caps(hcfg).home[0] != "shared":
        return False
    return bool(e or hcfg)


def _shared_hosts(hosts: list[DB.JsonRow], hc: dict[str, DB.JsonRow] | None = None) -> list[DB.JsonRow]:
    """筛出共享集群盘主机，防止独立本机盘与临时实例盘混入集群「共享盘」容量与历史曲线。"""
    hc = {h["id"]: h for h in active_hosts()} if hc is None else hc
    return [e for e in hosts if _is_shared_host(e, hc.get(e.get("id")))]


def _df(hosts: list[DB.JsonRow], ix: DB.JsonRow) -> _Capacity | None:
    """总量与剩余（字节）：最新的一台非独立自用主机读的 statvfs；都没有就用索引里扫描者记的。"""
    best: _Capacity | None = None
    for e in _shared_hosts(hosts):
        st = e.get("status") or {}
        disks = (st.get("info") or {}).get("disk") or []
        root = shared_mount_for(e.get("shared"), e.get("data_root"))
        d = next((d for d in disks if root and d.get("path") == root), None)
        if not d and (not storage.storage_domain_id(e) or len(disks) == 1 and not disks[0].get("path")):
            d = next(iter(disks), None)
        if d and (not best or st.get("t", 0) > best["t"]):
            best = {"total": d["total"] * GIB, "free": d["free"] * GIB, "used": (d["total"] - d["free"]) * GIB, "t": st.get("t", 0)}
    return best or ix.get("df")


def _eta(rows: list[DB.JsonRow], df: _Capacity, since: float) -> float | None:
    """按 since 以来 df 已用的增长速度（最小二乘斜率），剩余还够几天；不涨就是 None。"""
    pts = [(r["t"] / 86400, r["used"]) for r in rows if r["t"] >= since] + [(df["t"] / 86400, df["used"])]
    if len(pts) < 6 or pts[-1][0] - pts[0][0] < 0.25:
        return None
    mx, my = sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts)
    slope = sum((x - mx) * (y - my) for x, y in pts) / sum((x - mx) ** 2 for x, _ in pts)
    return round(df["free"] / slope, 1) if slope > 0.05 * GIB else None


def _norm_user_prefixes(shared_root: str, raw_prefixes: Iterable[object]) -> tuple[str, ...]:
    """规整并按具体度降序排列落在 shared_root 下、且至少含 1 个静态路径段的用户前缀模板（排除纯通配 /r/{user}）。"""
    sr = shared_root.strip().rstrip("/")
    if not sr:
        return ()
    cands: list[tuple[int, int, str]] = []
    seen: set[str] = set()
    for raw in raw_prefixes:
        if not isinstance(raw, str) or not raw.strip():
            continue
        urp = WP.norm_path(raw.strip()).rstrip("/")
        if not urp.startswith(sr + "/") or urp in seen:
            continue
        u_segs = [seg for seg in urp[len(sr) + 1:].split("/") if seg]
        if not u_segs or any(seg in (".", "..") for seg in u_segs):
            continue
        static_n = sum(1 for seg in u_segs if not any(ph in seg for ph in WP.USER_PREFIX_PLACEHOLDERS))
        if static_n < 1:
            continue
        seen.add(urp)
        cands.append((static_n, len(u_segs), urp))
    cands.sort(key=lambda x: (-x[0], -x[1], x[2]))
    return tuple(urp for _, _, urp in cands)


def _shared_user_prefixes(shared_root: str) -> tuple[str, ...]:
    """收集 hosts.toml 中落在 shared_root 下的共有池多层 user_root_prefix 模板。"""
    try:
        pm = pools()
    except (ConfigError, Exception):
        return ()
    return _norm_user_prefixes(shared_root, (p.get("user_root_prefix") for p in pm.values() if isinstance(p, dict)))


def _collapse_same_project_roots(roots: Iterable[str]) -> list[str]:
    """对同一项目收齐的多个候选根去冗余：仅当祖先根与子目录同属该项目时保留更外层项目根，绝不合并不同项目。"""
    kept: list[str] = []
    for r in sorted({x.rstrip("/") for x in roots if isinstance(x, str) and x.rstrip("/")}, key=lambda s: (len(s), s)):
        if any(r == a or r.startswith(a + "/") for a in kept):
            continue
        kept.append(r)
    return sorted(kept)


def shared_project_root(
    path: str | None,
    shared_root: str | None,
    *,
    prefixes: Sequence[str] | None = None,
) -> str | None:
    """校验共享盘路径，按池前缀和 worker 共用的目录规则识别项目根。"""
    if not isinstance(path, str) or not isinstance(shared_root, str):
        return None
    sr = shared_root.strip().rstrip("/")
    p = path.strip().rstrip("/")
    if not sr or "\\" in p or "\x00" in p or not p.startswith(sr + "/"):
        return None
    if any(seg in (".", "..") for seg in p[len(sr) + 1:].split("/")):
        return None
    pref_list = _shared_user_prefixes(sr) if prefixes is None else _norm_user_prefixes(sr, prefixes)
    return WP.project_root(p, sr, pref_list)


def _allow_user_owner(
    user: str | None,
    person: str | None,
    known_names_cf: Container[str],
    *,
    people_map: dict[str, tuple[str | None, str | None]] | None = None,
) -> bool:
    """判定账号名 user 是否允许在共享盘上作为非人目录归属（person_storage 与 _index_shared_project_roots 共用唯一防撞名实现）：
    仅当 user 非空、与 person 不同（不分大小写）、不在已登记人员名单 known_names_cf 中，
    且不是其他任何账号绑定的 fleet_person 时返回 True。"""
    u_cf = user.strip().casefold() if isinstance(user, str) and user.strip() else None
    p_cf = person.strip().casefold() if isinstance(person, str) and person.strip() else None
    if not u_cf or u_cf == p_cf or u_cf in known_names_cf:
        return False
    if people_map is None:
        try:
            from .users import people_of
            people_map = people_of()
        except Exception:
            people_map = {}
    for acct, (fp, _) in people_map.items():
        if not fp or acct.casefold() == u_cf:
            continue
        if fp.strip().casefold() == u_cf:
            return False
    return True


def _match_owner_kind(
    oname: str,
    dirs: Sequence[str],
    *,
    is_person: bool | None,
    person: str | None,
    user: str | None,
    allow_user: bool,
    explicit_owners: dict[str, str],
    known_names: set[str],
    pub_cf: set[str],
) -> Literal["person", "user"] | None:
    """判定共享盘归属条目（或单个一级目录）是否归属 (person, user)（person_storage 与 _index_shared_project_roots 共用唯一实现）：
    返回 'person'（命中人员归属）、'user'（经防撞名放行命中账号同名非人目录）或 None（拒绝，含默认公共/拆出公共/撞名/改归他人）。"""
    oname_clean = oname.strip()
    if not oname_clean or oname_clean == PUBLIC:
        return None
    oname_cf = oname_clean.casefold()
    p_cf = person.strip().casefold() if isinstance(person, str) and person.strip() else None
    u_cf = user.strip().casefold() if isinstance(user, str) and user.strip() else None
    clean_dirs = [seg.strip() for seg in dirs if isinstance(seg, str) and seg.strip()]
    chk_segs = clean_dirs or [oname_clean]
    # 非人员条目若属于默认公共目录（含管理员显式设 owner==dir 拆出的独立公共目录），绝不允许被成员或同名普通账号认领
    if is_person is False:
        if any(_is_split_public(seg, explicit_owners.get(seg), pub_cf, known_names) for seg in chk_segs):
            return None
        if any(seg.casefold() in pub_cf and explicit_owners.get(seg) is None for seg in chk_segs):
            return None
    want_cf = {x for x in (p_cf, u_cf) if x}

    def _owned_by_other(seg: str) -> bool:
        cur_own = explicit_owners.get(seg)
        if cur_own is not None:
            if _is_split_public(seg, cur_own, pub_cf, known_names):
                return True
            return cur_own == PUBLIC or cur_own.casefold() not in want_cf
        return seg.casefold() in pub_cf

    if p_cf and oname_cf == p_cf:
        if is_person is False and oname_clean not in known_names:
            return None
        if any(_owned_by_other(seg) for seg in clean_dirs):
            return None
        return "person"
    if allow_user and u_cf and oname_cf == u_cf and not is_person:
        if any(_owned_by_other(seg) for seg in chk_segs):
            return None
        return "user"
    return None


def _is_shared_queue_target(
    hid: object,
    snap_hosts: dict[str, DB.JsonRow],
    hc: dict[str, DB.JsonRow],
    *,
    entry: DB.JsonRow | None = None,
    q_type: object = None,
    q_backend: object = None,
) -> bool:
    """按唯一能力模型判定队列/登记目标主机是否属于共享盘（_reg_shared_roots 与 _fallback_project_storage 共用，排除独立机、临时实例与 Colab 池）。"""
    if q_type == "ephemeral" or q_backend == "colab_pool":
        return False
    if entry is not None:
        caps = CP.caps_of_entry(entry)
        if entry.get("standalone") or caps.home[0] == "local" or caps.source == "ephemeral":
            return False
    if not isinstance(hid, str) or not hid.strip():
        return False
    h = hid.strip()
    if h.startswith("colab:"):
        return False
    if is_shared_host(h):
        return True
    e = snap_hosts.get(h)
    hcfg = hc.get(h)
    if e is not None or hcfg is not None:
        return _is_shared_host(e, hcfg)
    return False


def _reg_shared_roots(
    regs: Sequence[DB.JsonRow] | None,
    shared_root: str,
    *,
    hosts: Sequence[DB.JsonRow] | None = None,
    hc: dict[str, DB.JsonRow] | None = None,
    prefixes: Sequence[str] | None = None,
) -> list[tuple[str, str]]:
    """从全局登记视图 regs 提取共享盘项目根 [(proj_root, pid)]（按能力模型排除独立机、临时机、Colab 池与 unlisted）。"""
    if not regs or not shared_root:
        return []
    snap_hosts = {str(e["id"]): e for e in (hosts or ()) if isinstance(e, dict) and e.get("id")}
    hc_all = {h["id"]: h for h in all_hosts()}
    if hc:
        hc_all.update(hc)
    pref_list = _shared_user_prefixes(shared_root) if prefixes is None else prefixes
    out: list[tuple[str, str]] = []
    for x in regs:
        if not isinstance(x, dict):
            continue
        if x.get("state") == "unlisted" or x.get("queues") is None:
            continue
        if not _is_shared_queue_target(x.get("host"), snap_hosts, hc_all, entry=x):
            continue
        for q in x.get("queues") or ():
            if not isinstance(q, dict):
                continue
            pid = q.get("project")
            pr = shared_project_root(q.get("root"), shared_root, prefixes=pref_list)
            if isinstance(pid, str) and pid and pr:
                out.append((pr, pid))
    return out


def _host_shared_roots(
    hosts: Sequence[DB.JsonRow],
    shared_root: str,
    *,
    prefixes: Sequence[str] | None = None,
) -> list[tuple[str, str]]:
    """从共享盘主机快照的 queues / shared_lists / running / waiting 提取共享盘项目根 [(proj_root, pid)]。"""
    if not hosts or not shared_root:
        return []
    pref_list = _shared_user_prefixes(shared_root) if prefixes is None else prefixes
    out: list[tuple[str, str]] = []
    for e in hosts:
        st = e.get("status") or {}
        for key in ("queues", "shared_lists", "running", "waiting"):
            for item in st.get(key) or ():
                if not isinstance(item, dict):
                    continue
                pid = item.get("project")
                pr = shared_project_root(item.get("root"), shared_root, prefixes=pref_list)
                if isinstance(pid, str) and pid and pr:
                    out.append((pr, pid))
    return out


def _index_shared_project_roots(
    units: dict[str, DB.JsonRow],
    shared_root: str,
    *,
    owners_map: dict[str, str],
    names: list[str],
    pub_dirs: Sequence[str],
    base: str | None,
    cfg: DB.JsonRow | None,
    prefixes: Sequence[str] | None = None,
) -> list[tuple[str, str]]:
    """从共享盘扫描索引的 <shared_root>/<owner>/projects/<pid>（及 users/<user>/projects/<pid>）结构识别已登记项目根。
    先按 owner_of 解析 owners.json 显式个人归属覆盖再排公共目录，并复用 person_storage 防撞名归属判定，绝不把他人同名目录或公共目录误挂到本项目。"""
    sr = shared_root.strip().rstrip("/")
    if not sr or not units:
        return []
    from . import projects as PJ
    from . import users as U
    reg_pids = set(PJ.project_ids())
    if not reg_pids:
        return []
    pub_cf = {d.casefold() for d in pub_dirs}
    known_names = {n.strip() for n in names if isinstance(n, str) and n.strip()}
    known_names_cf = {n.casefold() for n in known_names}
    explicit_owners = {
        top.strip(): own.strip()
        for top, own in owners_map.items()
        if isinstance(top, str) and top.strip() and isinstance(own, str) and own.strip()
    }
    try:
        people_map = U.people_of()
    except Exception:
        people_map = {}
    leg = F.legacy_person(cfg)
    leg_cf = leg.casefold() if leg else None
    base_norm = base.rstrip("/") if isinstance(base, str) and base.strip() else None
    owner_cache: dict[str, tuple[str | None, str | None, bool]] = {}

    def _pid_owner(pid: str) -> tuple[str | None, str | None, bool]:
        if pid not in owner_cache:
            acct = U.owner_of(pid)
            person = U.person_of(acct)[0] if acct else None
            allow = _allow_user_owner(acct, person, known_names_cf, people_map=people_map) if acct else False
            owner_cache[pid] = (acct, person, allow)
        return owner_cache[pid]

    pref_list = _shared_user_prefixes(sr) if prefixes is None else prefixes
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_u in units:
        if not isinstance(raw_u, str):
            continue
        u = raw_u[:-2] if raw_u.endswith("/.") else raw_u
        pr = shared_project_root(u, sr, prefixes=pref_list)
        if not pr or pr in seen:
            continue
        parts = pr[len(sr) + 1:].split("/")
        if len(parts) == 3 and parts[1] == "projects":
            top, pid, user_seg = parts[0], parts[2], None
        elif len(parts) == 4 and parts[0] == "users" and parts[2] == "projects":
            top, pid, user_seg = parts[0], parts[3], parts[1]
        else:
            continue
        if pid not in reg_pids:
            continue
        explicit_own = explicit_owners.get(top)
        if _is_split_public(top, explicit_own, pub_cf, known_names):
            continue
        dir_owner = owner_of(top, explicit_owners, names, pub_dirs)
        if dir_owner == PUBLIC or (explicit_own is None and top.casefold() in pub_cf):
            continue
        acct, person, allow_user = _pid_owner(pid)
        if user_seg is not None:
            if not acct or user_seg.casefold() != acct.casefold():
                continue
        elif acct:
            if _match_owner_kind(
                dir_owner, (top,),
                is_person=(dir_owner in known_names),
                person=person, user=acct, allow_user=allow_user,
                explicit_owners=explicit_owners, known_names=known_names, pub_cf=pub_cf,
            ) is None:
                continue
        else:
            is_base = bool(base_norm and f"{sr}/{top}" == base_norm)
            if not is_base and (not leg_cf or dir_owner.casefold() != leg_cf):
                continue
        seen.add(pr)
        out.append((pr, pid))
    return out


def _view_sig(hosts: list[DB.JsonRow], t: float, cfg: DB.JsonRow, df: _Capacity,
              regs: Sequence[DB.JsonRow] | None = None, scope: str = "") -> tuple[object, ...]:
    """构造 disk.view() 轻量聚合缓存的版本签名，覆盖全部输入文件与宿主参数（#530）。"""
    from . import projects as PJ
    from . import users as U
    sh = _shared_hosts(hosts)
    dc = cfg.get("disk") or {}
    us_sig = DB.usage_sig()
    sh_sig = tuple(
        (
            e.get("id"),
            e.get("worker_home"),
            tuple(e.get("shared") or ()) if isinstance(e.get("shared"), (list, tuple)) else e.get("shared"),
            us_sig,
            tuple(sorted((((e.get("status") or {}).get("storage") or {}).get("projects") or {}).items())),
            tuple((q.get("project"), q.get("root")) for k in ("queues", "shared_lists", "waiting") for q in (e.get("status") or {}).get(k) or ()),
            tuple((j.get("project"), j.get("name"), j.get("t0"), j.get("root")) for j in (e.get("status") or {}).get("running") or ()),
            (((e.get("status") or {}).get("disk") or {}).get("mine"),
             ((e.get("status") or {}).get("disk") or {}).get("now"),
             ((e.get("status") or {}).get("disk") or {}).get("yield")),
        )
        for e in sh
    )
    regs_sig = tuple(
        (x.get("host"), x.get("state"), bool(x.get("standalone")),
         tuple((q.get("project"), q.get("root")) for q in x.get("queues") or () if isinstance(q, dict)))
        for x in (regs or ()) if isinstance(x, dict)
    )
    proj_sig = tuple((pid, U.owner_of(pid)) for pid in PJ.project_ids())
    cfg_sig = (
        tuple(sorted(s["holder"] for s in cfg.get("servers", []) if s.get("holder"))),
        cfg.get("legacy_person"),
        dc.get("warn_gb", WARN_GB),
        dc.get("soon_days", SOON_D),
        dc.get("burst_gb", BURST_GB),
        dc.get("bigwrite_gb", BIGWRITE_GB),
    )
    return (
        file_sig(_f("index.json", scope)),
        file_sig(_f("scans.jsonl", scope)),
        file_sig(_f("hours.jsonl", scope)),
        owners_sig(),
        file_sig(_f("state.json", scope)),
        file_sig(F.state_file("people.json")),
        file_sig(state_root() / "users.json"),
        file_sig(hosts_file()),
        (df.get("total"), df.get("used"), df.get("free"), df.get("t")),
        round(t),
        sh_sig,
        regs_sig,
        proj_sig,
        cfg_sig,
    )


def _compute_view(hosts: list[DB.JsonRow], t: float, cfg: DB.JsonRow, *, ix: DB.JsonRow, df: _Capacity,
                  persist_hours: bool, domain_id: str | None = None, scope: str = "", regs: Sequence[DB.JsonRow] | None = None) -> DB.JsonRow:
    """共享盘聚合视图唯一计算实现（view 与 update 共用）：流式读取 scans.jsonl / hours.jsonl 并经 SQLite usage 索引查询，不钉死 _ROWS_CACHE（#530/#511）。"""
    root, units = ix.get("root") or "", ix.get("units") or {}
    sets, names = settings(domain_id=domain_id), _names(cfg)
    if not root and hosts:
        root = shared_mount_for(hosts[0].get("shared"), hosts[0].get("data_root")) or ""
    pub_dirs = default_public_dirs(root, hosts, domain_id=domain_id)
    wh_dirs = sorted(_worker_home_dirs(root, hosts, domain_id=domain_id))
    ser, now = _series(scope), t
    by: dict = {}
    grow: dict[str, tuple[float, ...]] = {}                                # 各单位近 24 小时、7 天的增量（按人与按项目共用）
    dead: dict[str, tuple[float, float]] = {}                                # 删掉的单位：最后一次是 0，增量里算负的
    for u, r in units.items():
        rel = u[len(root):].lstrip("/") if u.startswith(root) else u
        top = rel.split("/", 1)[0] or "."
        o = by.setdefault(owner_of(top, sets["owners"], names, pub_dirs), {"dirs": set(), "units": []})
        o["dirs"].add(top)
        s = ser.get(u)
        g = grow[u] = tuple((r["b"] - _at(s, now - w)) if s and r.get("b") is not None else 0 for w in (86400, 7 * 86400))
        o["units"].append({"u": rel, "b": r.get("b"), "n": r.get("n"), "m": r.get("m"), "cold": sum((r.get("age") or [])[COLD:]),
                           "d24": g[0], "d7": g[1], "t": r.get("t"), "s": r.get("s"), "due": r.get("due"),
                           "err": r.get("err"), "top": (r.get("top") or [])[:5],
                           "history_since": s[0][0] if s else None,
                           **{k: r[k] for k in ("children", "omitted", "partial") if k in r}})
    for u, s in ser.items():
        if u not in units and s[-1][1] == 0 and s[-1][0] >= now - 7 * 86400:
            rel = u[len(root):].lstrip("/") if u.startswith(root) else u
            top = rel.split("/", 1)[0] or "."
            g = dead[u] = (-_at(s, now - 86400), -_at(s, now - 7 * 86400))
            o = by.get(owner_of(top, sets["owners"], names, pub_dirs))
            if o is not None:
                o.setdefault("gone", []).append({"u": rel, "d24": g[0], "d7": g[1]})
    hrs = _rows("hours.jsonl", scope)
    out = []
    for name, o in by.items():
        us, gone = sorted(o["units"], key=lambda x: -(x["b"] or 0)), o.get("gone", [])
        done = [x for x in us if x["b"] is not None]
        lim = sets["limits"].get(name)
        b = sum(x["b"] for x in done)
        out.append({"name": name, "person": name in names, "public": name == PUBLIC, "dirs": sorted(o["dirs"]), "b": b,
                    "n": sum(x["n"] or 0 for x in done), "m": max((x["m"] or 0 for x in done), default=0) or None,
                    "cold": sum(x["cold"] for x in done), "d24": sum(x["d24"] for x in us + gone), "d7": sum(x["d7"] for x in us + gone),
                    "t0": min((x["t"] for x in done), default=None), "pending": len(us) - len(done), "limit": lim,
                    "over": bool(lim and b > lim * GIB), "units": us,
                    "spark": [[r["t"], (r.get("own") or {}).get(name)] for r in hrs[-30 * 24::24] if (r.get("own") or {}).get(name) is not None]})
    out.sort(key=lambda x: -x["b"])
    if persist_hours and (not hrs or t - hrs[-1]["t"] >= 3600):
        own = {o["name"]: o["b"] for o in out}
        new_hr = {"t": round(t), "total": df["total"], "used": df["used"], "free": df["free"], "own": own}
        append_row(_f("hours.jsonl", scope), new_hr, HOURS_KEEP, t)
        hrs.append(new_hr)
    scanned = sum(o["b"] for o in out)
    dc = cfg.get("disk") or {}
    scan = next((e["status"]["disk"] for e in _shared_hosts(hosts) if ((e.get("status") or {}).get("disk") or {}).get("mine")), None) or {}   # 拿着租约在扫的那台
    v: DB.JsonRow = {"root": root, "scanner": ix.get("host"), "at": ix.get("t"), "df": df, "owners": out,
         "eta": _eta(hrs, df, t - 86400), "eta7": _eta(hrs, df, t - 7 * 86400),
         "units": len(units), "pending": sum(o["pending"] for o in out), "unscanned": max(0, df["used"] - scanned),
         "d24": sum(g[0] for g in grow.values()) + sum(g[0] for g in dead.values()),
         "d7": sum(g[1] for g in grow.values()) + sum(g[1] for g in dead.values()), "cold": sum(o["cold"] for o in out),
         "hist": [[r["t"], r["used"]] for r in hrs if r["t"] >= t - 30 * 86400],
         "warn_gb": dc.get("warn_gb", WARN_GB), "soon_days": dc.get("soon_days", SOON_D), "burst_gb": dc.get("burst_gb", BURST_GB),
         "bigwrite_gb": dc.get("bigwrite_gb", BIGWRITE_GB), "names": names, "owners_set": sets["owners"],
         "public_dirs": sorted(pub_dirs), "worker_home_dirs": wh_dirs,
         "now": scan.get("now"), "yield": scan.get("yield")}       # 正在扫的单位；共享盘慢、推迟中的说明
    v.update(domain_id=domain_id or LEGACY_DOMAIN, kind="shared", sampled_at=t)
    v["ours"] = _ours(hosts, units, ser, grow, dead, t, v, regs=regs, cfg=cfg)
    return v


def domain_summary(d: dict) -> dict:
    return {k: d[k] for k in ("domain_id", "kind", "df", "at", "pending", "units", "eta", "eta7",
                              "warn_gb", "host", "work_b", "ext_mounts") if k in d}


def _domain_targets(members: list[dict]) -> set[str]:
    ids = {e["id"] for e in members}
    return ids | {WP.pool_host_id(pid) for pid, pool in pools().items() if ids.intersection(pool.get("hosts", ()))}


def _in_domain(row: dict, targets: set[str], homes: set[str]) -> bool:
    if row.get("host") == WP.DOMAIN:
        return (row.get("home") or row.get("worker_home")) in homes
    return row.get("host") in targets


def _domains(hosts: list[dict], t: float, cfg: dict | None, regs: Sequence[dict] | None, *,
             persist: bool, per_user: dict[str, list[str]] | None = None, reserved_colors: Iterable[str] = (),
             priority_people: Iterable[str] = ()) -> tuple[dict | None, list[str]]:
    default = _default_domain(pin=persist)
    groups: dict[str, list[dict]] = {}
    hc = {h["id"]: h for h in active_hosts()}
    for h in _shared_hosts(hosts, hc):
        key = storage.storage_domain_id(h) or storage.storage_domain_id(hc.get(h["id"], {})) or LEGACY_DOMAIN
        groups.setdefault(key, []).append(h)
    if not groups and not hosts:
        groups[default] = []
    messages: list[str] = []
    shared = []
    for key, members in groups.items():
        scoped = regs
        if key != LEGACY_DOMAIN and regs:
            targets = _domain_targets(members)
            homes = {str(h["worker_home"]) for h in members if h.get("worker_home")}
            scoped = [r for r in regs if _in_domain(r, targets, homes)]
        scope = "" if key == default else key
        if persist:
            v, msgs = _update_one(members, t, cfg, per_user, domain_id=key, scope=scope, regs=scoped,
                                  reserved_colors=reserved_colors, priority_people=priority_people)
            messages.extend(msgs)
        else:
            v = _view_one(members, t, cfg, domain_id=key, scope=scope, regs=scoped)
        if v:
            shared.append(v)
    shared.sort(key=lambda d: d["domain_id"] != default)
    result = dict(shared[0]) if shared else {}
    domains = [domain_summary(shared[0]), *shared[1:]] if shared else []
    for e in hosts:
        if not _is_local_host(e, hc.get(e["id"])):
            continue
        wd = e.get("work_disk") or host_work_disk(e, hc.get(e["id"]), t)
        if wd:
            work = ((e.get("status") or {}).get("storage") or {}).get("work") or {}
            domains.append({"domain_id": "local:" + e["id"], "kind": "local", "host": e["id"],
                            "df": {k: wd.get(k) for k in ("total", "used", "free")}, "at": wd.get("t"),
                            "pending": wd.get("pending"), "work_b": wd.get("work_b"),
                            **({"ext_mounts": work["ext_mounts"]} if work.get("ext_mounts") else {})})
    if not domains:
        return None, messages
    result["domains"] = domains
    return result, messages


def view(hosts: list[DB.JsonRow], t: float | None = None, cfg: DB.JsonRow | None = None, *,
         regs: Sequence[DB.JsonRow] | None = None) -> DB.JsonRow | None:
    return _domains(hosts, util.now() if t is None else t, cfg, regs, persist=False)[0]


def update(hosts: list[DB.JsonRow], t: float | None = None, cfg: DB.JsonRow | None = None,
           per_user: dict[str, list[str]] | None = None, *, regs: Sequence[DB.JsonRow] | None = None,
           reserved_colors: Iterable[str] = (), priority_people: Iterable[str] = ()) -> tuple[DB.JsonRow | None, list[str]]:
    return _domains(hosts, util.now() if t is None else t, cfg, regs, persist=True, per_user=per_user,
                    reserved_colors=reserved_colors, priority_people=priority_people)


def _view_one(hosts: list[DB.JsonRow], t: float | None = None, cfg: DB.JsonRow | None = None, *,
         domain_id: str | None, scope: str, regs: Sequence[DB.JsonRow] | None = None) -> DB.JsonRow | None:
    """只读共享盘聚合视图（无副作用）：按逻辑键（状态目录）+ 输入文件 file_sig 缓存轻量聚合结果 dict，返回深拷贝防调用方污染（#530）。"""
    t = time.time() if t is None else t
    cfg = cfg if cfg is not None else (F.conf() or {})
    ix = load_json(_f("index.json", scope), {})
    df = _df(hosts, ix)
    if not df:
        return None
    lkey = str(_f("", scope))
    ver = _view_sig(hosts, t, cfg, df, regs=regs, scope=scope)
    with _VIEW_CACHE_LOCK:
        hit = _VIEW_CACHE.get(lkey)
        if hit is not None and hit[0] == ver:
            _VIEW_CACHE.move_to_end(lkey)
            return copy.deepcopy(hit[1])
    v = _compute_view(hosts, t, cfg, ix=ix, df=df, persist_hours=False, domain_id=domain_id, scope=scope, regs=regs)
    st = load_json(_f("state.json", scope), {})
    raw_cols = st.get("colors") or {}
    person_names = [o["name"] for o in v["owners"] if o.get("person")]
    v["colors"] = _sync_disk_colors(raw_cols, person_names)
    if _view_sig(hosts, t, cfg, df, regs=regs, scope=scope) == ver:
        with _VIEW_CACHE_LOCK:
            _VIEW_CACHE[lkey] = (ver, v)
            _VIEW_CACHE.move_to_end(lkey)
            while len(_VIEW_CACHE) > _VIEW_CACHE_MAX:
                _VIEW_CACHE.popitem(last=False)
    return copy.deepcopy(v)


def _sync_disk_colors(
    raw_cols: Mapping[str, str],
    person_names: Iterable[str],
    *,
    reserved_colors: Iterable[str] = (),
    priority_people: Iterable[str] = (),
) -> dict[str, str]:
    """将共享盘人员配色统一收口到全站唯一 24 色无碰撞算法（自动迁出历史旧色板与旧灰、避开手填项目色，活跃优先占前 12 主色，未认领目录不分配）。"""
    vis = {str(n).strip() for n in person_names if isinstance(n, str) and str(n).strip()}
    for k in raw_cols:
        if isinstance(k, str) and k.strip() and k.strip() != PUBLIC:
            vis.add(k.strip())
    if not vis:
        return {}
    base = set(F.registered_people()) | vis
    return resolve_person_colors(
        base, vis, existing_colors=raw_cols, reserved_colors=reserved_colors, priority_people=priority_people,
    )


def sync_colors(disk_view: DB.JsonRow | None, person_colors: Mapping[str, str]) -> None:
    """将本轮汇总的权威全站人员主色回写到共享盘视图与 disk/state.json（保证与 users.view / 首项目主色同源且下轮不跳色，#1266）。"""
    if not isinstance(disk_view, dict) or not isinstance(disk_view.get("colors"), dict) or not person_colors:
        return
    synced = {k: person_colors.get(k, v) for k, v in disk_view["colors"].items()}
    if synced != disk_view["colors"]:
        disk_view["colors"] = synced
    scope = _scope(disk_view.get("domain_id"))
    st = load_json(_f("state.json", scope), {})
    if isinstance(st, dict) and st.get("colors") != synced:
        st["colors"] = synced
        save_json(_f("state.json", scope), st)
        with _VIEW_CACHE_LOCK:
            _VIEW_CACHE.pop(str(_f("", scope)), None)


def _update_one(hosts: list[DB.JsonRow], t: float | None = None, cfg: DB.JsonRow | None = None,
           per_user: dict[str, list[str]] | None = None, *,
           domain_id: str | None, scope: str, regs: Sequence[DB.JsonRow] | None = None,
           reserved_colors: Iterable[str] = (),
           priority_people: Iterable[str] = ()) -> tuple[DB.JsonRow | None, list[str]]:
    """页面数据（snapshot 的 disk）与要弹通知的消息。每小时记一行历史；告警只在刚出现时报，恢复后再报。
    per_user 非空时，将 burst:<人> / over:<人> 首次触发定向写入对应非管理员账号（带冷却防抖，#489）。"""
    t = time.time() if t is None else t
    cfg = cfg if cfg is not None else (F.conf() or {})
    ix = load_json(_f("index.json", scope), {})
    df = _df(hosts, ix)
    if not df:
        return None, []
    v = _compute_view(hosts, t, cfg, ix=ix, df=df, persist_hours=True, domain_id=domain_id, scope=scope, regs=regs)
    st = load_json(_f("state.json", scope), {})
    raw_cols = st.get("colors") or {}
    person_names = [o["name"] for o in v["owners"] if o["person"]]
    cols = _sync_disk_colors(raw_cols, person_names, reserved_colors=reserved_colors, priority_people=priority_people)
    if cols != raw_cols:
        st["colors"] = cols
        save_json(_f("state.json", scope), st)
    v["colors"] = cols
    msgs = _alerts(v, t, per_user=per_user, scope=scope)
    return v, msgs


def _ours(hosts: list[DB.JsonRow], units: dict[str, DB.JsonRow], ser: dict[str, _Series], grow: dict[str, tuple[float, ...]],
          gone: dict[str, tuple[float, float]], t: float, v: DB.JsonRow, *,
          regs: Sequence[DB.JsonRow] | None = None, cfg: DB.JsonRow | None = None) -> DB.JsonRow | None:
    """共享盘上各项目目录的汇总（主机页共享盘条、项目页占用与 disk:/bigwrite: 告警共用）：
    综合 worker 上报的 storage.projects、共享盘主机 queues/shared_lists/running/waiting、全局登记视图 regs、
    近 7 天共享主机清单用量记录及索引中已登记且归属一致的 <shared_root>/<owner>/projects/<pid> 目录结构，
    确保所有共享盘成员项目（不仅限于单台机 data_root 前缀）都能准确归属到项目。"""
    hc = {h["id"]: h for h in active_hosts()}
    sh = _shared_hosts(hosts, hc)
    base = next(((hc[e["id"]].get("data_root") or "").rstrip("/") for e in sh if e["id"] in hc and hc[e["id"]].get("data_root")), None)
    if not base:
        return None
    root_p = (v.get("root") or "").rstrip("/")
    if not root_p:
        root_p = next(
            (str(s).strip().rstrip("/") for e in sh
             for s in ((hc.get(e["id"]) or {}).get("shared") or e.get("shared") or ())
             if isinstance(s, str) and s.strip()),
            "",
        )
    prefixes = _shared_user_prefixes(root_p) if root_p else ()
    projects: dict[str, str] = {}

    def _add_proj_root(d: str | None, p: object) -> None:
        if not isinstance(d, str) or not d.strip() or not isinstance(p, str) or not p:
            return
        dn = d.rstrip("/")
        if not dn:
            return
        # 同一项目若已有祖先项目根（如 worker storage.projects 已给出精确根，队列位于其子目录），不重复追加子目录根
        if any(ep == p and (dn == ed or dn.startswith(ed + "/")) for ed, ep in projects.items()):
            return
        if dn not in projects:
            for ed in [k for k, ep in projects.items() if ep == p and k.startswith(dn + "/")]:
                del projects[ed]
            projects[dn] = p

    for e in sh:
        for d, p in (((e.get("status") or {}).get("storage") or {}).get("projects") or {}).items():
            # 旧 worker 可能只报到个人目录，不能让它覆盖更精确的登记根。
            _add_proj_root(shared_project_root(d, root_p, prefixes=prefixes) if root_p else d, p)
    for d, p in _host_shared_roots(sh, root_p, prefixes=prefixes):
        _add_proj_root(d, p)
    for d, p in _reg_shared_roots(regs, root_p, hosts=hosts, hc=hc, prefixes=prefixes):
        _add_proj_root(d, p)
    sh_ids = [e["id"] for e in sh if e.get("id")]
    all_rows = [
        dict(r, host=hid)
        for hid, r in DB.query_usage(hosts=sh_ids, since_t=t - JOBS_S, require_root=True)
    ] if sh_ids else []                                     # 只认清单任务：单元申请没有 root
    if root_p:
        for r in all_rows:
            rp = r.get("p")
            pr = shared_project_root(r.get("root"), root_p, prefixes=prefixes)
            _add_proj_root(pr, rp)
        for d, p in _index_shared_project_roots(
            units, root_p,
            owners_map=v.get("owners_set") or {},
            names=v.get("names") or [],
            pub_dirs=v.get("public_dirs") or (),
            base=base, cfg=cfg, prefixes=prefixes,
        ):
            _add_proj_root(d, p)
    roots: dict[str, set[str]] = {}
    for d, p in projects.items():
        roots.setdefault(p, set()).add(d.rstrip("/"))
    proj_items = sorted(projects.items(), key=lambda kv: -len(kv[0]))
    of = lambda u: next((p for d, p in proj_items if u == d or u.startswith(d + "/")), None)   # noqa: E731
    dirs, pend = [], {}
    for u, r in units.items():
        p = of(u)
        if not u.startswith(base + "/") and p is None:
            continue
        if r.get("b") is None:
            pend[p] = pend.get(p, 0) + 1
            continue
        d24, d7 = grow.get(u, (0, 0))
        if u.startswith(base + "/"):
            uname = u[len(base) + 1:]
        else:
            uname = u[len(root_p) + 1:] if root_p and u.startswith(root_p + "/") else u
        dirs.append({"u": u, "name": uname, "b": r["b"], "t": r.get("t"), "p": p, "d24": d24, "d7": d7,
                     "n": r.get("n"), "m": r.get("m"), "top": (r.get("top") or [])[:5]})
    rows = [r for r in all_rows if r.get("p") in roots]
    running = [(e["id"], j.get("project"), j.get("name"), j.get("t0")) for e in sh for j in (e.get("status") or {}).get("running") or []]
    out = {}
    for p, rs in roots.items():
        mine = [x for x in dirs if x["p"] == p]
        gn = [{"u": u, "d24": a, "d7": b} for u, (a, b) in gone.items() if of(u) == p]
        d24 = sum(x["d24"] for x in mine + gn)
        out[p] = {"roots": sorted(rs), "b": sum(x["b"] for x in mine), "d24": d24, "d7": sum(x["d7"] for x in mine + gn),
                  "pending": pend.get(p, 0), "burst": _burst(d24, v), "gone": gn,
                  "jobs": _job_writes(p, sorted(rs), ser, units, rows, running, t, v["bigwrite_gb"])}
    return {"base": base, "dirs": sorted(dirs, key=lambda x: -x["b"]), "projects": out}


def low_limit(limit: float, active: bool) -> float:
    """余量回升 5%（最多 10 GiB）才解除低余量告警。"""
    return limit + min(limit * .05, 10) if active else limit


def _burst(d24: float, v: DB.JsonRow, active: bool = False) -> bool:
    """近 24 小时涨得太快（按人的 burst: 与按项目的 disk: 告警同一条线）：超过 burst_gb，且超过剩余的 BURST_FREE。"""
    return d24 > max(v["burst_gb"] * GIB, BURST_FREE * v["df"]["free"]) * (.95 if active else 1)


def _write(sers: Sequence[tuple[str, _Series]], s: float, e: float, live: Container[str] = ()) -> _WriteResult:
    """[s, e] 这段时间项目目录的净增：每个单位取开跑前最后一次扫描到结束后第一次扫描之差，加起来。
    开跑前还没有的单位只在它从 0 算起（看板记了新建，absorb 的 born）时按 0 起算；拆出来的、结束以后才建的算不了，跳过；
    结束以后还没重扫的记进 pend（最后一次是 0 的只有已不在索引里（不在 live）才算删掉了、之后一直是 0）。返回 (净增, [(单位, 增量)], 最早用到的扫描时刻, 最晚的, pend, 用到的那组扫描)。时刻都是 worker 写的（索引与用量行同一口径）。"""
    tot, parts, lo, hi, pend, used = 0, [], None, None, 0, []
    for u, sr in sers:
        k0 = bisect.bisect_right(sr, (s, math.inf)) - 1
        if k0 >= 0:
            t0, b0 = sr[k0]
        elif sr[0][1] == 0 and sr[0][0] <= e:
            t0, b0 = sr[0]
        else:
            continue
        k1 = bisect.bisect_left(sr, (e, -1))
        if k1 < len(sr):
            t1, b1 = sr[k1]
        elif sr[-1][1] == 0 and u not in live:     # 删掉了：之后一直是 0
            t1, b1 = sr[-1]
        else:
            pend += 1
            continue
        if b1 != b0:
            tot += b1 - b0
            parts.append((u, b1 - b0))
            used.append((u, t0, t1))
            lo, hi = min(lo or t0, t0), max(hi or t1, t1)
    return tot, parts, lo, hi, pend, tuple(sorted(used))


def _job_writes(p: str, roots: list[str], ser: dict[str, _Series], units: Container[str], rows: list[DB.JsonRow],
                running: Sequence[_Running], t: float, big_gb: float) -> list[DB.JsonRow]:
    """项目 p 近 JOBS_S 内结束的任务各写了多少（_write：项目根下各单位开跑前与跑完那次重扫之差；worker 在任务跑完时提前重扫，Worker.disk_ends）。
    rows 是工作台存的用量记录（_keep_usage 的行加 host），running 是各主机在跑的 (主机, 项目, 任务, 开跑)。
    同一段时间本项目别的任务写的也在里面，with 记同期还有几个本项目任务（用量记录与在跑的）。还有单位没重扫的标 pending，等满 JOB_WAIT_S 就按已有的算；
    big：算完了、净增超过 big_gb GiB（collect 据此给实验会话 bigwrite: 提示）。用的是同一组扫描的几个任务（并行的）量出来是同一个数，
    grp 记其中最早结束的那个（「名字:结束时刻」），collect 按它合成一条。只留净增 64 MiB 以上或还在等重扫的，近的在前，最多 30 个。
    只看此刻索引里的单位（units）与删掉了的（最后一次是 0）：拆开以前整个扫的旧单位不再扫，不算等重扫。"""
    sers = [(u, sr) for u, sr in ser.items() if any(u == r or u.startswith(r + "/") for r in roots) and (u in units or sr[-1][1] == 0)]
    name = lambda u: next((u[len(r) + 1:] for r in roots if u == r or u.startswith(r + "/")), u)   # noqa: E731
    mine = sorted((r for r in rows if r.get("p") == p), key=lambda r: r["t"])
    out, grp = [], {}
    for r in mine:
        tot, parts, lo, hi, pend, used = _write(sers, r["s"], r["t"], units)
        wait = pend > 0 and t - r["t"] < JOB_WAIT_S
        if abs(tot) < 64 * 2 ** 20 and not wait:
            continue
        a, z = lo or r["s"], hi or r["t"]
        n = sum(1 for o in mine if o is not r and o["s"] < z and o["t"] > a) + sum(1 for _, q, _, s0 in running if q == p and (s0 or 0) < z)
        out.append({"name": r.get("n"), "host": r["host"], "t0": r["s"], "t1": r["t"], "st": r.get("st"), "b": tot,
                    "top": [[name(u), d] for u, d in sorted(parts, key=lambda x: -x[1])[:3]], "from": lo, "to": hi,
                    "pending": pend, "wait": wait, "with": n, "big": not wait and tot > big_gb * GIB,
                    "grp": grp.setdefault(used, f"{r.get('n')}:{r['t']}") if used else f"{r.get('n')}:{r['t']}"})
    return sorted(out, key=lambda x: -x["t1"])[:30]


def _alerts(v: DB.JsonRow, t: float, per_user: dict[str, list[str]] | None = None, *, scope: str = "") -> list[str]:
    """快满、某人暴涨弹管理员通知；超过提醒线记事件。burst:<人> 与 over:<人> 首次触发时经 users.person_notify_accounts 定向提醒本人非管理员账号
    （带 USER_ALERT_COOL_S 冷却防阈值边界抖动轰炸，同一人不重复，#489）。都记进组内事件，同一件事恢复以前不重报。v["alerts"] 是此刻还成立的。"""
    df, free = v["df"], v["df"]["free"]
    cur: dict[str, tuple[str, bool]] = {}
    st = load_json(_f("state.json", scope), {})
    was = set(st.get("alerts") or [])
    if free < low_limit(v["warn_gb"], "low" in was) * GIB:
        cur["low"] = (notice("disk_low_alert", free=f"{free / GIB:.0f}", limit=v["warn_gb"]), True)
    factor = 1.05 if "soon" in was else 1
    if v["eta"] is not None and v["eta"] < v["soon_days"] * factor and free < SOON_FREE * df["total"] * factor:
        cur["soon"] = (notice("disk_soon_alert", days=v["eta"], free=f"{free / GIB:.0f}"), True)
    prefix = f"[{v['domain_id']}] " if v.get("domain_id") not in (None, LEGACY_DOMAIN) else ""
    if prefix:
        cur = {k: (notice("prefixed_notice", prefix=prefix, msg=m), n) for k, (m, n) in cur.items()}
    for o in v["owners"]:
        title = {"name": o["name"], "prefix": prefix}
        if _burst(o["d24"], v, "burst:" + o["name"] in was):
            cur["burst:" + o["name"]] = (notice("burst", title="burst_title", title_params=title,
                                                delta=f"{o['d24'] / GIB:.0f}", days=f"{free / o['d24']:.1f}", free=f"{free / GIB:.0f}"), True)
        if o["over"]:
            cur["over:" + o["name"]] = (notice("over", title="over_title", title_params=title,
                                               used=f"{o['b'] / GIB:.0f}", limit=f"{o['limit']:g}"), False)
    evs = [{"kind": "disk", "who": k.split(":", 1)[1] if ":" in k else None, "msg": m} for k, (m, _) in cur.items() if k not in was]
    log_events(evs, t)
    if per_user is not None:
        from .users import person_notify_accounts
        raw_un = st.get("user_notified")
        un: dict[str, float] = {k: float(ts) for k, ts in raw_un.items()
                                if isinstance(ts, (int, float)) and t - float(ts) < USER_ALERT_COOL_S} if isinstance(raw_un, dict) else {}
        for k, (m, _) in cur.items():
            if k in was or ":" not in k:
                continue
            kind, who = k.split(":", 1)
            if kind not in ("burst", "over"):
                continue
            if k in un and t - un[k] < USER_ALERT_COOL_S:
                continue
            accts = person_notify_accounts(who)
            if accts:
                for acct in accts:
                    per_user.setdefault(acct, []).append(m)
                un[k] = round(t)
        if un:
            st["user_notified"] = un
        else:
            st.pop("user_notified", None)
    recent = {k: ts for k, ts in st.get("admin_notified", {}).items() if t - ts < USER_ALERT_COOL_S}
    fresh = {k: m for k, (m, n) in cur.items() if n and k not in was and k not in recent}
    st["admin_notified"] = {**recent, **dict.fromkeys(fresh, t)}
    st["alerts"] = sorted(cur)
    save_json(_f("state.json", scope), st)
    v["alerts"] = [{"key": k, "msg": m, "notify": n} for k, (m, n) in cur.items()]
    return list(fresh.values())


def _work_projects(work: dict, local: dict) -> Iterable[tuple[str, dict, dict, int, int, int]]:
    """工作目录与临时目录独立采样，允许项目仅有缓存或临时文件。"""
    rows = work.get("projects") or {}
    for pid in sorted(set(rows) | set(local)):
        wp, lp = rows.get(pid) or {}, local.get(pid) or {}
        yield pid, wp, lp, int(wp.get("b") or 0), int(lp.get("cache") or 0), int(lp.get("scratch") or 0)


def public_disk_gate(gate: dict) -> dict:
    """项目和受限主机只投影准入状态、原因类别与整盘阈值。"""
    return {k: v for k, v in gate.items() if k not in ("work_gb", "why")}


def host_work_disk(e: DB.JsonRow, hcfg: DB.JsonRow | None = None, t: float | None = None) -> WorkDisk | None:
    """独立主机本地工作盘汇总（唯一实现，overview._annotate、disk.project_storage、页面与 labmon disk 共用，#114）：
    区分共享盘与独立机本地工作盘；计算各项目占用、公共目录占用、磁盘闸门与 14 天闲置可回收候选（>= 1 GiB 且无活跃队列），绝不自动删 projects/ 产物。"""
    if not _is_local_host(e, hcfg):
        return None
    t = time.time() if t is None else t
    st = e.get("status") or {}
    info = st.get("info") or {}
    d0 = next(iter(info.get("disk") or []), None)
    sg = st.get("storage") or {}
    wk = sg.get("work") or {}
    loc = sg.get("local") or {}
    if not d0 and not wk and not loc:
        return None
    total = d0["total"] * GIB if d0 and d0.get("total") is not None else None
    free = d0["free"] * GIB if d0 and d0.get("free") is not None else None
    used = (total - free) if total is not None and free is not None else None
    root = wk.get("root") or (d0.get("path") if d0 else None) or (hcfg or {}).get("data_root") or e.get("data_root") or ""
    warn_gb = (hcfg or {}).get("disk_warn_gb") if hcfg and hcfg.get("disk_warn_gb") is not None else e.get("disk_warn_gb")
    stop_gb = (hcfg or {}).get("disk_stop_gb") if hcfg and hcfg.get("disk_stop_gb") is not None else e.get("disk_stop_gb")
    quota_gb = (hcfg or {}).get("disk_quota_gb") if hcfg and hcfg.get("disk_quota_gb") is not None else e.get("disk_quota_gb")
    active_p = {j.get("project") for k in ("running", "waiting") for j in st.get(k) or [] if j.get("project")}
    active_p.update(q.get("project") for q in st.get("queues") or [] if q.get("project") and not q.get("empty") and not q.get("sleeping"))
    projects: dict[str, _WorkProject] = {}
    reclaimable: list[_Reclaimable] = []
    # 从 storage.projects（{物理路径: 项目 id}）建反向索引，避免仅凭项目 ID 猜测目录名
    reg_dir_by_pid = {}
    root_clean = root.rstrip("/")
    for rpath, rpid in (sg.get("projects") or {}).items():
        if rpid and rpath and rpid not in reg_dir_by_pid:
            rp = str(rpath).rstrip("/")
            reg_dir_by_pid[rpid] = rp[len(root_clean) + 1:] if root_clean and rp.startswith(root_clean + "/") else rp
    for pid, wp, lp, b, cache_b, scratch_b in _work_projects(wk, loc):
        m = wp.get("m")
        is_act = pid in active_p
        idle_days = int((t - m) // 86400) if m and t > m else 0
        # 优先使用 WorkDisk.summary 记录的真实目录 dir 或登记映射，绝不盲目用 pid 反推物理路径
        rel_dir = wp.get("dir") or reg_dir_by_pid.get(pid) or f"projects/{pid}"
        full_dir = rel_dir if WP.is_abs_path(rel_dir) else f"{root_clean}/{rel_dir}" if root_clean else rel_dir
        rec_proj = not WP.is_win_relative(rel_dir) and (not is_act) and bool(m) and (t - m >= RECLAIM_DAYS * 86400) and (b >= RECLAIM_MIN_B)
        if rec_proj:
            reclaimable.append({"u": rel_dir, "path": full_dir, "project": pid, "kind": "project",
                                "b": b, "idle_days": idle_days, "m": m})
        lm = lp.get("m") or m
        l_idle = int((t - lm) // 86400) if lm and t > lm else 0
        if (not is_act) and cache_b >= RECLAIM_MIN_B and (not lm or t - lm >= RECLAIM_DAYS * 86400):
            reclaimable.append({"u": f".tmp/cache/{pid}", "path": f"{root_clean}/.tmp/cache/{pid}", "project": pid, "kind": "cache",
                                "b": cache_b, "idle_days": l_idle, "m": lm})
        if (not is_act) and scratch_b >= RECLAIM_MIN_B and (not lm or t - lm >= RECLAIM_DAYS * 86400):
            reclaimable.append({"u": f".tmp/jobs/{pid}", "path": f"{root_clean}/.tmp/jobs/{pid}", "project": pid, "kind": "scratch",
                                "b": scratch_b, "idle_days": l_idle, "m": lm})
        projects[pid] = {
            "b": b, "m": m, "d24": wp.get("d24") or 0, "top": wp.get("top") or [],
            "dir": rel_dir, "cache": cache_b, "scratch": scratch_b, "active": is_act,
            "idle_days": idle_days, "reclaimable": rec_proj,
        }
    reclaimable.sort(key=lambda x: -x["b"])
    common = wk.get("common") or {}
    dirs: list[DB.JsonRow] = [
        {"u": v["dir"], "name": pid, "p": pid, "b": v["b"], "d24": v["d24"], "m": v["m"]}
        for pid, v in projects.items() if v["b"] > 0
    ] + [
        {"u": k, "name": k, "p": None, "b": int(b), "d24": None, "m": None}
        for k, b in common.items() if (b or 0) > 0
    ]
    dirs.sort(key=lambda x: -x["b"])
    work_b = wk.get("b")
    low = bool(free is not None and warn_gb and warn_gb > 0 and free < warn_gb * GIB)
    quota_warn = bool(quota_gb and quota_gb > 0 and work_b is not None and work_b >= quota_gb * 0.9 * GIB)
    return {
        "host": e.get("id"), "label": e.get("label") or e.get("id"), "root": root,
        "total": total, "free": free, "used": used, "work_b": work_b,
        "t": wk.get("t"), "pending": wk.get("pending") or 0,
        "warn_gb": warn_gb, "stop_gb": stop_gb, "quota_gb": quota_gb,
        "low": low, "quota_warn": quota_warn,
        "disk_gate": st.get("disk_gate"),
        "dirs": dirs, "projects": projects, "common": common,
        "reclaimable": reclaimable,
    }


def _fallback_project_storage(
    pid: str,
    dk: DB.JsonRow,
    snap: DB.JsonRow,
    hc: dict[str, DB.JsonRow],
    queues: Sequence[DB.JsonRow] | None = None,
) -> tuple[list[str], list[DB.JsonRow], float, float | None, float | None, int, bool] | None:
    """当全局快照 disk.ours 尚未收录 pid（如新登记队列尚未刷新或仅含 owners 索引）时，按 queues / regs / 共享主机队列补齐 roots 与已扫单位。"""
    sr = (dk.get("root") or "").strip().rstrip("/") if isinstance(dk.get("root"), str) else ""
    if not sr:
        return None
    snap_hosts_list = snap.get("hosts") or []
    snap_hosts_by_id = {str(e["id"]): e for e in snap_hosts_list if isinstance(e, dict) and e.get("id")}
    hc_all = {h["id"]: h for h in all_hosts()}
    hc_all.update(hc)
    prefixes = _shared_user_prefixes(sr)
    fb_roots: set[str] = set()
    for q in queues or ():
        if isinstance(q, dict) and q.get("project") in (None, pid):
            if not _is_shared_queue_target(
                q.get("host"), snap_hosts_by_id, hc_all,
                q_type=q.get("type"), q_backend=q.get("backend"),
            ):
                continue
            pr = shared_project_root(q.get("root"), sr, prefixes=prefixes)
            if pr:
                fb_roots.add(pr)
    for pr, p in _reg_shared_roots(snap.get("regs"), sr, hosts=snap_hosts_list, hc=hc_all, prefixes=prefixes):
        if p == pid:
            fb_roots.add(pr)
    sh = _shared_hosts(snap_hosts_list, hc_all)
    for pr, p in _host_shared_roots(sh, sr, prefixes=prefixes):
        if p == pid:
            fb_roots.add(pr)
    if not fb_roots:
        return None
    roots = _collapse_same_project_roots(fb_roots)
    rel = lambda u: next((u[len(r) + 1:] for r in roots if u == r or u.startswith(r + "/")), u)   # noqa: E731
    dirs: list[DB.JsonRow] = []
    pend = 0
    for o in dk.get("owners") or ():
        if not isinstance(o, dict) or o.get("public"):
            continue
        for u in o.get("units") or ():
            if not isinstance(u, dict) or not isinstance(u.get("u"), str):
                continue
            full = sr + "/" + u["u"].lstrip("/")
            if not any(full == r or full.startswith(r + "/") for r in roots):
                continue
            if u.get("b") is None:
                pend += 1
                continue
            dirs.append({"path": full, "name": rel(full), **{k: u.get(k) for k in ("b", "d24", "d7", "n", "m", "t", "top")}})
    dirs.sort(key=lambda d: -(d.get("b") or 0))
    b = sum(float(d.get("b") or 0) for d in dirs)
    d24: float | None = sum(float(d.get("d24") or 0) for d in dirs) if dirs else 0.0
    d7: float | None = sum(float(d.get("d7") or 0) for d in dirs) if dirs else 0.0
    burst = bool(d24 and isinstance(dk.get("df"), dict) and dk["df"].get("free") is not None and dk.get("burst_gb") is not None and _burst(d24, dk))
    return roots, dirs, b, d24, d7, pend, burst


def project_views(pid: str, snap: dict, queues: Sequence[dict] | None) -> list[tuple[dict, ProjectStorage]]:
    """队列和回退查找只在各自主域内执行。同路径不同挂载也不能共用项目历史。"""
    dk = snap.get("disk") or {}
    views = shared_views(dk)
    if len(views) <= 1 and (not views or views[0].get("domain_id") in (None, LEGACY_DOMAIN)):
        return [(snap, _project_storage(pid, snap, queues=queues))]
    out = []
    for d in views:
        members = [h for h in snap.get("hosts", ()) if _is_shared_host(h)
                   and (storage.storage_domain_id(h) or LEGACY_DOMAIN) == d.get("domain_id")]
        targets = _domain_targets(members)
        homes = {str(h["worker_home"]) for h in members if h.get("worker_home")}
        scoped = dict(snap, disk=d, hosts=members + [h for h in snap.get("hosts", ()) if not _is_shared_host(h)],
                      regs=[r for r in snap.get("regs") or () if _in_domain(r, targets, homes)])
        selected = [q for q in queues or () if _in_domain(q, targets, homes)]
        st = _project_storage(pid, scoped, queues=selected)
        # 本地缓存沿用按主机汇总的契约，不能因选择另一共享盘而丢失。
        st["local"] = {h["id"]: loc for h in snap.get("hosts", ())
                       if (loc := (((h.get("status") or {}).get("storage") or {}).get("local") or {}).get(pid))}
        out.append((scoped, st))
    related = [pair for pair in out if pair[1]["roots"]]
    return related or out[:1] or [(snap, _project_storage(pid, snap, queues=queues))]


def project_storage(pid: str, snap: DB.JsonRow | None = None, *,
                    queues: Sequence[DB.JsonRow] | None = None) -> ProjectStorage:
    return project_views(pid, snapshot() if snap is None else snap, queues)[0][1]


def _project_storage(pid: str, snap: DB.JsonRow | None = None, *,
                    queues: Sequence[DB.JsonRow] | None = None) -> ProjectStorage:
    """项目 pid 的存储（项目快照的 storage：项目页「本项目占用」、labmon disk 读它，#53；字段见 docs/schema.md）。都是字节与 epoch 秒：
    共享盘上的项目根 roots、合计 b、近 24 小时 d24 与 7 天 d7（含删掉的）、还没扫到的单位数 pending、涨得快不快 burst（disk: 告警），
    项目根下各一级目录 dirs（name 是相对项目根的路径：「.」是项目根本层的文件，空串是还没拆开时的整个项目目录）、删掉的 gone、
    近来结束的任务的写入量 jobs（_job_writes）；共享盘整块的 at（扫描索引的时刻）、free、total、eta（按近 24 小时约几天满）、eta7、warn_gb、burst_gb、bigwrite_gb；
    各主机本地盘的缓存与单格临时 local；独立主机本地工作盘 standalone（#114）。"""
    snap = snap if snap is not None else snapshot()
    dk = (snap or {}).get("disk") or {}
    ours = dk.get("ours") or {}
    pr = (ours.get("projects") or {}).get(pid) or {}
    hc = {h["id"]: h for h in active_hosts()}
    if pr:
        roots = pr.get("roots") or []
        rel = lambda u: next((u[len(r) + 1:] for r in roots if u == r or u.startswith(r + "/")), u)   # noqa: E731
        dirs = [{"path": d["u"], "name": rel(d["u"]), **{k: d.get(k) for k in ("b", "d24", "d7", "n", "m", "t", "top")}}
                for d in ours.get("dirs") or [] if d["p"] == pid]
        b = pr.get("b", sum(d["b"] for d in dirs))
        d24 = pr.get("d24")
        d7 = pr.get("d7")
        pending = pr.get("pending", 0)
        burst = bool(pr.get("burst"))
    else:
        fb = _fallback_project_storage(pid, dk, snap or {}, hc, queues=queues)
        if fb is not None:
            roots, dirs, b, d24, d7, pending, burst = fb
        else:
            roots, dirs, b, d24, d7, pending, burst = [], [], 0, None, None, 0, False
        rel = lambda u: next((u[len(r) + 1:] for r in roots if u == r or u.startswith(r + "/")), u)   # noqa: E731
    local = {h["id"]: loc for h in (snap or {}).get("hosts") or [] for loc in [(((h.get("status") or {}).get("storage") or {}).get("local") or {}).get(pid)] if loc}
    standalone: dict[str, DB.JsonRow] = {}
    t = (snap or {}).get("generated") or time.time()
    for h in (snap or {}).get("hosts") or []:
        if not _is_local_host(h, hc.get(h.get("id"))):
            continue
        st = h.get("status") or {}
        wd = h.get("work_disk") or host_work_disk(h, hc.get(h.get("id")), t)
        if not wd:
            continue
        has_pid = (pid in (wd.get("projects") or {})
                   or any(q.get("project") == pid for q in st.get("queues") or [])
                   or any(j.get("project") == pid for k in ("running", "waiting") for j in st.get(k) or []))
        if not has_pid:
            continue
        pe = (wd.get("projects") or {}).get(pid) or {}
        dg = wd["disk_gate"]
        standalone[h["id"]] = {
            "host": h["id"], "label": wd["label"], "root": wd["root"],
            "free": wd["free"], "total": wd["total"], "work_b": wd["work_b"],
            "warn_gb": wd["warn_gb"], "stop_gb": wd["stop_gb"], "quota_gb": wd["quota_gb"],
            "low": wd.get("low", False), "quota_warn": wd.get("quota_warn", False),
            "disk_gate": public_disk_gate(dg) if dg else None, "t": wd["t"], "pending": wd["pending"],
            "b": pe.get("b", 0), "m": pe.get("m"), "d24": pe.get("d24", 0), "top": pe.get("top") or [],
            "cache": pe.get("cache", 0), "scratch": pe.get("scratch", 0),
            "reclaimable": [r for r in wd.get("reclaimable") or [] if r.get("project") == pid],
        }
    df = dk.get("df") or {}
    return {"roots": roots, "b": b, "d24": d24, "d7": d7,
            "pending": pending, "burst": burst, "dirs": dirs,
            "gone": [{"path": g["u"], "name": rel(g["u"]), "d24": g["d24"], "d7": g["d7"]} for g in pr.get("gone") or []],
            "jobs": pr.get("jobs") or [],
            "at": dk.get("at"), "free": df.get("free"), "total": df.get("total"), "eta": dk.get("eta"), "eta7": dk.get("eta7"),
            "warn_gb": dk.get("warn_gb"), "burst_gb": dk.get("burst_gb"), "bigwrite_gb": dk.get("bigwrite_gb"),
            "local": local, "standalone": standalone}


# 普通用户可见的共享盘字段白名单（#17、#211）：总盘概况与提醒线；不含全组 names、owners_set、正在扫的路径 now 与全组聚合量
VIEW_DISK = ("domain_id", "kind", "sampled_at", "root", "df", "eta", "eta7", "hist", "warn_gb", "soon_days", "burst_gb", "at", "units", "pending", "yield")
VIEW_DISK_ALERTS = ("low", "soon")


def _merge_owner_entries(entries: list[DB.JsonRow], display_name: str) -> DB.JsonRow:
    """将归属同一用户的多个 owners 条目（如 fleet_person 目录与账号同名目录）合并为单条汇总（返回新对象，绝不原地修改共享快照）。"""
    if len(entries) == 1:
        e0 = dict(entries[0])
        if isinstance(e0.get("dirs"), list):
            e0["dirs"] = list(e0["dirs"])
        if isinstance(e0.get("units"), list):
            e0["units"] = [dict(u) for u in e0["units"]]
        return e0
    dirs = sorted({d for o in entries for d in (o.get("dirs") or []) if isinstance(d, str)})
    b = sum(o.get("b") or 0 for o in entries)
    n = sum(o.get("n") or 0 for o in entries)
    cold = sum(o.get("cold") or 0 for o in entries)
    d24 = sum(o.get("d24") or 0 for o in entries)
    d7 = sum(o.get("d7") or 0 for o in entries)
    m = max((o.get("m") or 0 for o in entries), default=0) or None
    t0s = [o["t0"] for o in entries if o.get("t0") is not None]
    t0 = min(t0s) if t0s else None
    pending = sum(o.get("pending") or 0 for o in entries)
    lim = next((o.get("limit") for o in entries if o.get("limit") is not None), None)
    over = any(o.get("over") for o in entries) or bool(lim and b > lim * GIB)
    spark_map: dict[int, float] = {}
    for o in entries:
        for pt in o.get("spark") or []:
            if isinstance(pt, (list, tuple)) and len(pt) == 2 and pt[1] is not None:
                spark_map[pt[0]] = spark_map.get(pt[0], 0) + pt[1]
    out = {
        "name": display_name,
        "person": any(o.get("person") for o in entries),
        "public": False,
        "dirs": dirs,
        "b": b,
        "n": n,
        "m": m,
        "cold": cold,
        "d24": d24,
        "d7": d7,
        "t0": t0,
        "pending": pending,
        "limit": lim,
        "over": over,
        "spark": [[ts, val] for ts, val in sorted(spark_map.items())],
    }
    if any("units" in o for o in entries):
        units = [dict(u) for o in entries for u in (o.get("units") or [])]
        units.sort(key=lambda x: -(x.get("b") or 0))
        out["units"] = units
    return out


def member_totals(snap: DB.JsonRow, usable: set[str]) -> list[DB.JsonRow]:
    """仅同盘可用主机授权。目录名也可能是 owners.name，严格只读人员分组。"""
    if not usable:
        return []
    dk = snap["disk"]
    root = str(dk.get("root") or "").rstrip("/")
    configured = {h["id"]: h for h in active_hosts() if h.get("id") in usable}
    entries = {h["id"]: h for h in snap.get("hosts") or () if h.get("id") in usable}
    for hid in usable:
        h, cfg = entries.get(hid), configured.get(hid)
        if not _is_shared_host(h, cfg) or (h or {}).get("returned") or (cfg or {}).get("returned"):
            continue
        mounts = (cfg or {}).get("shared", (h or {}).get("shared"))
        key = dk.get("domain_id")
        source = cfg or h or {}
        if key and key != LEGACY_DOMAIN and key not in (storage.storage_domain_id(source), *source.get("read_storage", ())):
            continue
        if root and root in mount_roots(mounts):
            break
    else:
        return []
    totals: dict[str, int] = {}
    names = set(dk.get("names") or [])
    for o in dk.get("owners") or ():
        if not isinstance(o, dict) or o.get("public"):
            continue
        name, size = o.get("name"), o.get("b")
        if not isinstance(name, str) or not name or name == PUBLIC or type(size) is not int or size < 0:
            continue
        if o.get("person", name in names) is True and (not names or name in names):
            totals[name] = totals.get(name, 0) + size
    return [{"name": k, "b": v} for k, v in sorted(totals.items(), key=lambda pair: (-pair[1], pair[0]))]


def person_storage(person: str | None, snap: DB.JsonRow | None = None, *, user: str | None = None) -> DB.JsonRow | None:
    """共享盘按人投影（#211、#549、#938，users.view / users.view_disk 与 api.my_disk 共用唯一实现）：
    保留总盘白名单字段（VIEW_DISK）与总盘告警（low、soon），本人名下 owners 条目、本人颜色与本人告警（burst:<人>、over:<人>），
    并按严格白名单额外投影唯一公共分组（o.get("public") is True 且归属 PUBLIC，经 _sanitize_public_owner 脱敏：
    系统 worker_home 折叠为一级汇总且剥离 top，根目录散文件剥离 top，无管理员提醒线）；
    若传入登录账号名 user，除匹配 person 外，在严格防撞名越权前提下兼顾匹配未被归属给他人或「公共」的一级账号同名目录
    （非 public、非已登记人员 o["person"]/snap["disk"]["names"]、不是其他账号的 fleet_person、且未被 owners.json 显式归属给他人或公共）；
    严格屏蔽他人目录、未认领非公共目录、管理员拆出目录、全组名单 names、归属表 owners_set、public_dirs 与正在扫描的路径 now。"""
    snap = snapshot() if snap is None else snap
    dk = (snap or {}).get("disk")
    if not isinstance(dk, dict):
        return None
    d = {k: dk[k] for k in VIEW_DISK if k in dk}
    if "df" not in d and "error" in dk:
        d["error"] = "共享盘暂时不可用"
    p_clean = person.strip() if isinstance(person, str) and person.strip() else None
    u_clean = user.strip() if isinstance(user, str) and user.strip() else None

    known_names = {n.strip() for n in (dk.get("names") or []) if isinstance(n, str) and n.strip()}
    known_names_cf = {n.casefold() for n in known_names}
    explicit_owners: dict[str, str] = {}
    domain = dk.get("domain_id")
    try:
        current = settings(domain_id=domain)["owners"] if domain else _metering(_read_owners())["owners"]
    except (ConfigError, ValueError):
        return d
    previous = dk.get("owners_set") or {}
    for src in (previous, current):
        if isinstance(src, dict):
            for top, own in src.items():
                if isinstance(top, str) and isinstance(own, str) and own.strip():
                    explicit_owners[top.strip()] = own.strip()

    # 撤销显式归属或成员绑定之后不能继续信任旧快照里的归属。
    revoked = set(previous) - set(current)
    explicit_owners.update({seg: "" for seg in revoked})
    allow_user = _allow_user_owner(u_clean, p_clean, known_names_cf)

    pub_raw = dk.get("public_dirs") if isinstance(dk.get("public_dirs"), (list, tuple)) else None
    pub_cf = {str(x).casefold() for x in (pub_raw or default_public_dirs(dk.get("root")))}

    snap_hosts = snap.get("hosts") if isinstance(snap, dict) else None
    wh_dirs_cf = _worker_home_dirs(dk.get("root"), snap_hosts, domain_id=domain, snap_wh_dirs=dk.get("worker_home_dirs"), public_dirs=pub_raw)
    by_person: list[DB.JsonRow] = []
    by_user: list[DB.JsonRow] = []
    pub_entry: dict | None = None
    for o in dk.get("owners") or []:
        if not isinstance(o, dict) or not isinstance(o.get("name"), str):
            continue
        oname = o["name"].strip()
        if o.get("public") is True:
            if pub_entry is None and oname == PUBLIC:
                pub_entry = o
            continue
        if o.get("public"):
            continue
        dirs = [seg.strip() for seg in (o.get("dirs") or []) if isinstance(seg, str) and seg.strip()]
        if any(seg.casefold() in wh_dirs_cf or seg in revoked for seg in dirs):
            continue
        kind = _match_owner_kind(
            oname, dirs,
            is_person=o.get("person"),
            person=p_clean, user=u_clean, allow_user=allow_user,
            explicit_owners=explicit_owners, known_names=known_names, pub_cf=pub_cf,
        )
        if kind == "person":
            by_person.append(o)
        elif kind == "user":
            by_user.append(o)

    mine = by_person + by_user
    names = {o["name"] for o in mine}
    if p_clean:
        names.add(p_clean)
    owners_out: list[DB.JsonRow] = []
    if mine:
        display = by_person[0]["name"] if by_person else mine[0]["name"]
        d["person"] = display
        merged = _merge_owner_entries(mine, display)
        for unit in merged.get("units", ()):
            if unit.get("err"):
                unit["err"] = "扫描出错"
        owners_out.append(merged)
    elif p_clean:
        d["person"] = p_clean
    if pub_entry is not None:
        sanitized_pub = _sanitize_public_owner(pub_entry, wh_dirs_cf, explicit_owners)
        if sanitized_pub is not None:
            owners_out.append(sanitized_pub)
    d["owners"] = owners_out
    cols = {k: v for k, v in (dk.get("colors") or {}).items() if any(k.casefold() == n.casefold() for n in names)}
    if cols:
        d["colors"] = cols
    cf = {n.casefold() for n in names}
    d["alerts"] = [a for a in dk.get("alerts") or []
                   if a.get("key") in VIEW_DISK_ALERTS
                   or (isinstance(a.get("key"), str) and ":" in a["key"]
                       and a["key"].split(":", 1)[0] in ("burst", "over")
                       and a["key"].split(":", 1)[1].casefold() in cf)]
    return d


# 目录树只消费已经过查看者裁剪的扫描单位。路径只用于内存分组，绝不作为文件系统参数。
def _node_id(domain: str, path: tuple[str, ...]) -> str:
    return "n_" + hashlib.sha256(json.dumps([domain, *path]).encode()).hexdigest()[:24]


def _tree_stats(rows: list[dict], now: float, sampled: float) -> dict:
    done = [r for r in rows if r.get("b") is not None]
    pending = len(rows) - len(done)
    times = [r["t"] for r in done if r.get("t")]
    if not done:
        coverage = "pending"
    elif pending or any(r.get("err") or r.get("partial") or r.get("omitted") for r in done):
        coverage = "partial"
    elif times and min(times) < now - 7 * 86400:
        coverage = "stale"
    else:
        coverage = "complete"
    out = {"pending": pending, "coverage": coverage, "t": min(times, default=None),
           "m": max((r.get("m") or 0 for r in done), default=0) or None}
    for k in ("b", "cold", "n"):
        out[k] = sum(r[k] for r in done) if done and all(r.get(k) is not None for r in done) else None
    for key, days in (("d24", 1), ("d7", 7)):
        ok = done and not pending and all(r.get(key) is not None and r.get("history_since") is not None
                                         and r["history_since"] <= sampled - days * 86400 and r.get("t", 0) and
                                         r["t"] >= now - days * 86400 for r in done)
        out[key] = sum(r[key] for r in done) if ok else None
    return out


def _children(row: dict) -> list[dict]:
    # 旧 top 只是占用的分解，绝不能再次参与父级计量。
    if "children" in row:
        children = row["children"]
    else:
        children = [dict(name=x[0], b=x[1], m=x[2] if len(x) > 2 else None, partial=True)
                    for x in row.get("top") or () if isinstance(x, (tuple, list)) and len(x) >= 2]
    return [dict(c, t=row.get("t"), partial=bool(c.get("partial") or row.get("partial") or row.get("err")))
            for c in children if isinstance(c.get("name"), str) and c["name"] not in ("", ".", "..")
            and (row.get("local_kind") or "/" not in str(c["name"])) and isinstance(c.get("b"), (int, float))]


_PUBLIC_META_PREFIXES = ("readme", "manifest", "backup-manifest", "license", "changelog")
_PUBLIC_DOC_SUFFIXES = (".md", ".txt", ".json", ".tsv", ".csv", ".yml", ".yaml", ".toml", ".log")


def _is_public_meta_file(name: str) -> bool:
    """判断公共资源根目录下的普通文件是否为说明/清单元文件（隐藏点文件或常见文档/清单前缀）。"""
    low = name.strip().casefold()
    if not low or low.startswith("."):
        return True
    return any(low.startswith(p) for p in _PUBLIC_META_PREFIXES)


def _normalize_public_resource(node: dict, category: str) -> dict | None:
    """过滤公共资源画廊中的元文件与散落非环境文件，并兼容旧快照的 envs 同盘软链。"""
    name = str(node.get("name") or "")
    is_dir = bool(node.get("is_dir"))
    external = bool(node.get("external"))
    symlink = bool(node.get("symlink"))
    if not is_dir and not external and not symlink and _is_public_meta_file(name):
        return None
    if category == "envs" and not is_dir and not external and not symlink:
        # 可删：各 worker 升级并刷新全部旧版 index.json 后移除旧快照同盘软链兜底。
        if node.get("b") == 0 and not name.strip().casefold().endswith(_PUBLIC_DOC_SUFFIXES):
            symlink = True
        else:
            return None
    out = dict(node)
    if symlink and not external:
        out["symlink"] = True
    return out


def storage_tree(d: dict, now: float) -> dict:
    """一次按前缀归并，单位只贡献一次。下钻行、公共资源和标记白名单共用同一批节点。"""
    domain = d.get("domain_id") or LEGACY_DOMAIN
    wh = set(d.get("worker_home_dirs") or ())
    groups: dict[tuple[str, ...], list[dict]] = {(): []}
    meta: dict[tuple[str, ...], dict] = {(): {"name": "全盘", "kind": "root"}}
    names = {"misc": "系统与未归属", "public": "公共资源"}
    seen = set()

    def add(path: tuple[str, ...], row: dict, start: int = 0) -> None:
        for i in range(start, len(path) + 1):
            key = path[:i]
            groups.setdefault(key, []).append(row)
            if key and key not in meta:
                name = key[-1]
                kind = "directory"
                if i == 1:
                    kind = "projects" if name == "projects" else name if name in names else "person"
                    name = names.get(name, name.removeprefix("person:"))
                elif name == ".":
                    kind, name = "files", "本层文件"
                elif key[0] == "public" and i == 2:
                    kind = "category"
                elif key[0] == "public" and i == 3:
                    kind = "resource"
                elif name == "projects":
                    kind = "projects"
                elif key[-2] == "projects":
                    kind = "project"
                meta[key] = {"name": name, "kind": kind}

    for owner in d.get("owners", ()):
        for row in owner.get("units", ()):
            rel = row["u"]
            if rel in seen:
                continue
            seen.add(rel)
            parts = tuple(rel.split("/"))
            top = parts[0]
            public = (owner.get("public") and owner.get("name") == PUBLIC and top in PUBLIC_RES_DIRS
                      and top.casefold() not in wh and d.get("owners_set", {}).get(top, PUBLIC) == PUBLIC)
            if not d.get("full", True) and owner.get("public") and not public:
                continue
            start = 0
            if public:
                path = ("public", *parts)
            elif row.get("local_kind"):
                group = owner["local_group"]
                path = (group, row["name"] if group == "projects" else rel)
                if row["local_kind"] == "directory":
                    # 外链直接挂在成员下，只把热盘行交给祖先求和。
                    start = len(path)
                    add((group,), row)
                    for link in row.get("ext", ()):
                        child = (group, rel + "/" + link["name"])
                        add(child, dict(link, t=row.get("t")), len(child))
                        meta[child] = dict(name=link["name"], kind="directory", is_dir=link.get("is_dir"),
                                           external=True, partial=bool(link.get("partial")))
                    extra = row.get("ext_b", 0) - sum(c["b"] for c in row.get("ext", ()))
                    if extra > 0 or row.get("ext_partial") and not row.get("ext"):
                        child = (group, rel + "/")
                        add(child, dict(b=extra, t=row.get("t"), partial=True), len(child))
                        meta[child] = dict(name="其余外链" if extra else "待扫描外链", kind="other", external=True, partial=True)
                    if not row["b"]:
                        continue
                meta[path] = dict(name=row["name"], kind=row["local_kind"])
            elif top.casefold() not in wh and (owner.get("person") or owner.get("mine")) and top != ".":
                path = ("person:" + owner["name"], *(parts[1:] if len(owner["dirs"]) == 1 else parts))
            else:
                path = ("misc", *parts)
            # 标准根本层的单文件也可引用。其余 /. 保留为本层合计，不展示文件名。
            flat_public = public and parts == (top, ".")
            if flat_public:
                path = path[:-1]
            if row.get("top") and "children" not in row:
                row = dict(row, partial=True)
            add(path, row, start)
            if row.get("b") is None or (parts[-1] == "." and not flat_public):
                continue
            children = _children(row)
            if public and len(path) == 2 and "children" not in row:
                children = []
            for c in children:
                child = (*path, c["name"])
                add(child, c, len(child))
                meta[child]["is_dir"] = c.get("is_dir")
                if c.get("symlink"):
                    meta[child]["symlink"] = True
            remainder = row["b"] - sum(c["b"] for c in children if not c.get("external"))
            if remainder > 0 and (children or flat_public):
                child = (*path, "")
                add(child, {"b": remainder, "t": row.get("t"), "partial": True}, len(child))
                meta[child] = {"name": "其余占用", "kind": "other"}

    nodes: dict[str, dict] = {}
    children_by_id: dict[str, list[dict]] = {}
    resources = []
    for path, rows in groups.items():
        key = _node_id(domain, path)
        node: dict = dict(meta[path], node_id=key, has_children=False, **_tree_stats(rows, now, d.get("sampled_at") or now))
        if node["kind"] == "person" and d.get("kind") == "local":
            node["owner"] = node["name"]
            links = [r for r in rows if "ext_b" in r]
            if links:
                node.update(ext_b=sum(r["ext_b"] for r in links), ext_partial=any(r["ext_partial"] for r in links))
        if node["kind"] in ("person", "project", "projects", "misc") and d.get("kind") == "local":
            changes = [r["d24"] for r in rows if r.get("d24") is not None]
            if changes:
                node["d24"] = sum(changes)
        nodes[key] = node
        if path:
            parent = _node_id(domain, path[:-1])
            nodes[parent]["has_children"] = True
            children_by_id.setdefault(parent, []).append(node)
        if node["kind"] == "resource":
            node.setdefault("is_dir", True)
            rel = "/".join(path[1:])
            # 资源卡片展示目标的真实占用，树图只展示本盘分量。
            if rows[0].get("external"):
                node["external"] = True
            if rows[0].get("symlink"):
                node["symlink"] = True
            item = _normalize_public_resource(node, path[1])
            if item is not None:
                resources.append(dict(item, category=path[1], relative_path=rel, path="$LABMON_PUBLIC/" + rel, domain_id=domain))
            if node.get("external"):
                node.update(b=0, n=0, cold=0, m=None)
    root = _node_id(domain, ())
    if (d.get("partial") or d.get("unscanned")) and nodes[root]["coverage"] == "complete":
        nodes[root]["coverage"] = "partial"
    return {"root": root, "nodes": nodes, "children": children_by_id, "resources": resources}


def _local_account(row: dict) -> str | None:
    parts = WP.path_parts(row.get("dir") or "")
    return parts[1] if len(parts) >= 4 and parts[0] == "users" and parts[2] == "projects" else None


def local_by_person(cfg: Mapping, work: dict) -> bool:
    """独享机沿用项目视图。旧心跳已有成员项目路径时也按人归组。"""
    return ("users" in work or not is_personal_host(cfg)
            or any(_local_account(r) for r in (work.get("projects") or {}).values()))


def _local_owners(work: dict, local: dict, cfg: dict, projects: set[str] | None, viewer: str | None) -> list[dict]:
    """项目以登记主人为准，旧项目按目录兜底。目录归属不授予项目权限。"""
    from . import users as U
    grouped = local_by_person(cfg, work)
    accounts = U._read()["users"] if grouped else {}
    groups: dict[str | None, dict] = {}

    def bucket(name: str | None) -> list:
        if name not in groups:
            group = "person:" + name if name else ("misc" if grouped else "projects")
            groups[name] = dict(name=name or ("系统与未归属" if grouped else "项目"), person=bool(name),
                                local_group=group, units=[])
        return groups[name]["units"]

    for pid, r, loc, b, cache, scratch in _work_projects(work, local):
        if projects is not None and pid not in projects:
            continue
        name = None
        if grouped:
            name = U.owner_of(pid, accounts)
            if not name and (raw := _local_account(r)):
                name = U._key(accounts, raw) or raw
            if projects is not None and viewer and name != viewer:
                continue
        top: list = list(r.get("top") or ())
        for label, size, mt in ((".tmp 缓存", cache, loc.get("cache_m", loc.get("m"))), (".tmp 临时", scratch, loc.get("m"))):
            if size > 0:
                top.append([label, size, mt])
        top.sort(key=lambda x: -x[1])
        changed = max(r.get("m") or 0, loc.get("m") or 0) or None
        bucket(name).append(dict(u="projects/" + pid, name=pid, local_kind="project", b=b + cache + scratch,
                                 m=changed, t=work.get("t"), top=top, d24=r.get("d24")))
    for raw, user in work.get("users", {}).items():
        account = U._key(accounts, raw)
        if projects is not None and (not account or account != viewer):
            continue
        if not (user.get("b") or user.get("ext") or user.get("ext_b") or user.get("ext_partial")):
            continue
        row = dict(user, u="users/" + raw, name="未登记目录", local_kind="directory", t=work.get("t"))
        if user.get("ext") or "ext_b" in user or user.get("ext_partial"):
            links = user.get("ext") or ()
            row.update(ext_b=user.get("ext_b", sum(c["b"] for c in links)),
                       ext_partial=bool(user.get("ext_partial") or any(c.get("partial") for c in links)))
        bucket(account or raw).append(row)
    return list(groups.values())


def local_view(src: dict, e: dict, cfg: dict, projects: set[str] | None, *, viewer: str | None = None) -> dict:
    """工作盘没有共享盘扫描索引，只展示心跳已有的资源和获准项目、成员目录。"""
    sg = (e.get("status") or {}).get("storage") or {}
    work = sg.get("work") or {}
    root = storage.public_root(cfg)
    wh = {DEFAULT_WORKER_HOME_DIR}
    for h in (cfg, e):
        if seg := shared_top_dir(h.get("worker_home"), root, allow_nested=True):
            wh.add(seg.casefold())
    valid = bool(root and WP.path_key(work.get("root") or "") == WP.path_key(root))
    units = [u for u in work.get("public_units", ()) if valid and u["u"].split("/")[0].casefold() not in wh]
    owners: list[dict] = [{"name": PUBLIC, "public": True, "units": units}]
    if valid:
        owners.extend(_local_owners(work, sg.get("local") or {}, cfg, projects, viewer))
    measured = sum(u.get("b") or 0 for o in owners for u in o["units"])
    if projects is not None:
        src = dict(src, work_b=measured)
        src.pop("ext_mounts", None)
    elif valid and work.get("b") is not None:
        remainder = work["b"] - measured
        if remainder > 0:
            row = dict(u="其余占用", b=remainder, t=work.get("t"), partial=True)
            misc = next((o for o in owners if o.get("local_group") == "misc"), None)
            if misc:
                misc["units"].append(row)
            else:
                owners.append(dict(name="系统与未归属", units=[row]))
    return dict(src, kind="local", full=projects is None, owners=owners, root=root, worker_home_dirs=sorted(wh), partial=bool(
        not valid or "public_units" not in work or work.get("public_partial") or work.get("pending")))


REF_WINDOW = 90 * 86400
COVERAGE_NOTE = "仅覆盖近 90 天已登记任务的显式引用，不含代码硬编码与 SSH 直接读取。旧任务可能缺少记录，清理前请与使用者确认。"
COOPERATION = "协作读写、直接新建不覆写"


def _task_key(host: str, row: dict) -> str:
    parts = [host, row.get("project"), row.get("name"), row.get("root"), row.get("queue"),
             row.get("attempt_id"), row.get("t0"), row.get("t1")]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def keep_public_refs(hid: str, rows: list[dict], t: float) -> None:
    """在用量入库锁内保留最小历史，避免留存命令或将用量库整体延长至 90 天。"""
    if not any(isinstance(r, dict) and any(r.get(k) for k in ("public_refs", "cmd", "needs", "public", "line")) for r in rows):
        return
    h = next((h for h in active_hosts() if h["id"] == hid), None)
    if not h or CP.host_caps(h).home[0] == "ephemeral":
        return
    key = "local:" + hid if _is_local_host(None, h) else storage.storage_domain_id(h) or LEGACY_DOMAIN
    root = storage.public_root(h)
    incoming = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("project") or row.get("proxy") or not (t - REF_WINDOW <= (row.get("t1") or 0) <= t + 300):
            continue
        refs = WP.public_refs(row, root)
        if refs:
            incoming[_task_key(hid, row)] = {"t": row["t1"], "project": row["project"], "refs": refs}
    if not incoming:
        return
    path = _f("references.json", key)
    old = load_json_strict(path, {})
    if any(old.get(k) != v for k, v in incoming.items()):
        save_json(path, {k: r for k, r in {**old, **incoming}.items() if r["t"] >= t - REF_WINDOW})


def reference_hints(d: dict, snap: dict, now: float) -> dict[str, dict]:
    """每个任务对同一资源只算一次。成员只统计有权查看的项目。"""
    from . import users as U
    key = d["domain_id"]
    tasks = load_json_strict(_f("references.json", key), {})
    for h in snap.get("hosts", ()):
        hid = h["id"]
        if _is_local_host(h):
            host_key = "local:" + hid
        elif _is_shared_host(h):
            host_key = storage.storage_domain_id(h) or LEGACY_DOMAIN
        else:
            continue
        if host_key != key:
            continue
        st = h.get("status") or {}
        for kind in ("running", "waiting", "queues", "shared_lists", "done"):
            active = kind != "done"
            for row in (st if active else h).get(kind) or ():
                if not isinstance(row, dict) or not row.get("project") or row.get("proxy"):
                    continue
                refs = WP.public_refs(row, d.get("root") or "")
                if not refs:
                    continue
                ts = (st.get("t") or snap.get("generated") or row.get("t0")) if active else row.get("t1")
                if ts:
                    # 同一共享清单可同时出现在多台机器的等待状态中。
                    identity = _task_key("" if active and row.get("shared") else hid, row)
                    tasks[identity] = dict(project=row["project"], t=ts, refs=refs,
                                           active=active and ts >= now - WP.STALE_S)
    out: dict[str, dict] = {}
    people: dict[str, str | None] = {}
    users = U._read()["users"]
    for r in tasks.values():
        pid = r["project"]
        if r["t"] < now - REF_WINDOW or (not d["full"] and pid not in d["projects_visible"]):
            continue
        if pid not in people:
            people[pid] = U.owner_of(pid, users)
        for rel in r["refs"]:
            item = out.setdefault(rel, dict(active_refs=0, recent_refs=0, last_ref_at=0, ref_projects=set(), ref_users=set()))
            item["recent_refs"] += 1
            item["active_refs"] += int(bool(r.get("active")))
            item["last_ref_at"] = max(item["last_ref_at"], r["t"])
            item["ref_projects"].add(pid)
            if people[pid]:
                item["ref_users"].add(people[pid])
    for item in out.values():
        for field in ("ref_projects", "ref_users"):
            item[field] = sorted(item[field])[:32]
    return out


def public_resources(d: dict, snap: dict, now: float) -> list[dict]:
    public = [o for o in d.get("owners", ()) if o.get("public")]
    resources = storage_tree(dict(d, owners=public), now)["resources"]
    paths = {r["relative_path"] for r in resources}
    hints = reference_hints(d, snap, now)
    marks = load_json_strict(_f("cleanup.json"), {}).get(d["domain_id"], {})
    note = COVERAGE_NOTE + ("" if d["full"] else "仅显示本人项目的线索。")
    for r in resources:
        rel = r["relative_path"]
        r.update(hints.get(rel) or dict(active_refs=0, recent_refs=0, last_ref_at=None, ref_projects=[], ref_users=[]))
        r.update(coverage_note=note, cleanup=None)
        if mark := marks.get(rel):
            replacement = mark.get("replacement")
            r["cleanup"] = dict(mark, remaining_days=max(0, math.ceil((mark["retain_until"] - now) / 86400)),
                                replacement=replacement if replacement in paths else "")
    return sorted(resources, key=lambda r: -(r.get("b") or 0))


def attach_offline_storage(snap: dict, now: float | None = None) -> dict:
    """仅在静态离线导出时为 snap['disk'] 浅拷贝补入 tree 与 public_resources，不修改原 snap（避免膨胀在线 snapshot.json / API）。
    尊重 d['full']；未显式声明时仅在含管理员字段（owners_set 或 names）时视作完整视图，用户裁剪视图默认 full=False（不含 misc/labmon）。"""
    d = snap.get("disk")
    if not isinstance(d, dict) or ("tree" in d and "public_resources" in d):
        return snap
    if not d.get("owners") and not d.get("df"):
        return snap
    ts = util.now() if now is None else now
    dom_id = d.get("domain_id") or LEGACY_DOMAIN
    full = bool(d["full"]) if "full" in d else ("owners_set" in d or "names" in d)
    owners = d.get("owners") or []
    if not full:
        owners = [dict(o, mine=not o.get("public")) if isinstance(o, dict) and "mine" not in o else o for o in owners]
    wh = _worker_home_dirs(d.get("root"), snap.get("hosts"), domain_id=dom_id,
                           snap_wh_dirs=d.get("worker_home_dirs"), public_dirs=d.get("public_dirs"))
    proj = {
        **d,
        "domain_id": dom_id,
        "full": full,
        "owners": owners,
        "worker_home_dirs": sorted(wh),
        "projects_visible": set(d.get("projects_visible") or ()),
    }
    out = dict(d)
    if "tree" not in out:
        out["tree"] = storage_tree(proj, ts)
    if "public_resources" not in out:
        out["public_resources"] = public_resources(proj, snap, ts)
    return {**snap, "disk": out}


def mark_cleanup(who: Ident, body: dict) -> dict:
    """只改标记。过期也保留，撤销由管理员操作。"""
    from . import lease, users as U
    from .config import HOSTS_LOCK
    key, rel = body.get("domain"), body.get("relative_path")
    days, action = body.get("retain_days", 14), body.get("action")
    reason, replacement = body.get("reason", ""), body.get("replacement", "")
    if (not isinstance(key, str) or not key or not isinstance(rel, str) or not rel or action not in ("mark", "cancel")
            or type(days) is not int or not 7 <= days <= 30 or not all(isinstance(v, str) and len(v) <= 240 for v in (reason, replacement))):
        raise ValueError("请指定存储域、资源、标记或撤销操作，缓冲期为 7–30 天")
    with HOSTS_LOCK:
        who = U.recheck(who, "admin", admin=True)
        d = U.storage_views(who, snapshot(), key)[0]
        now = int(util.now())
        visible = {r["relative_path"] for r in storage_tree(d, now)["resources"]}
        if not d["full"] or rel not in visible:
            raise U.Denied(404, "存储项不可见或不存在")
        if action == "mark" and (not reason.strip() or replacement and replacement not in visible):
            raise ValueError("请填写原因，替代资源须在同域资源列表中")

        def change(data: dict) -> dict:
            lease.need("修改公共资源待清理标记")
            marks = data.setdefault(key, {})
            if action == "cancel":
                marks.pop(rel, None)
                return {"cleanup": None}
            marks[rel] = dict(marked_at=now, retain_until=now + days * 86400, retain_days=days,
                              marked_by=who.name, reason=reason.strip(), replacement=replacement)
            return {"cleanup": marks[rel]}
        return F.edit_state("disk/cleanup.json", change, strict=True)
