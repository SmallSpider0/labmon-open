"""受控队列 API 与操作引擎（#304）：权限隔离、路径围栏、跨项目互斥、语法/环校验、远端 flock 原子读写与操作审计。

底层仍以共享盘/服务器上的 .txt 清单为唯一真相源（看板重启或断网时 worker 仍可独立运行）。
解析口径完全复用 labmon/worker/pure.py 与 labmon/worker/ops.py，传输经 labmon/link.py 统一分发。
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from contextlib import nullcontext
from functools import partial
from typing import TYPE_CHECKING, Callable, Iterator, Literal, Protocol, cast, overload

from . import agent as AG
from . import caps as CP
from . import config as CF
from . import disk as DK
from . import joint as JT
from . import i18n
from . import lease as LS
from . import link as LK
from . import pool as PO
from . import projects as PJ
from . import state as ST
from . import storage
from .storage import projects_dir
from . import users as U
from . import waits as WA
from . import workerctl as W
from .records import log_events, retry_audit
from .state import snapshot
from .util import clip_line, now
from .worker import common as WC
from .worker import ops as WOPS
from .worker import osutil as WOS
from .worker import pure as WP
from .worker import queue as WQ

if TYPE_CHECKING:
    class _Worker(Protocol):
        def __call__(self, sub: str, hid: str, rest: list[str], /, *, project: str, stop: str | None,
                     own: bool, who: U.Ident | None) -> dict: ...

QUEUE_MAX_BYTES = 256 * 1024   # POST /api/queue/{add,rm,move,par,new,kill,retry} 请求体上限（256 KiB）
MAX_BATCH_LINES = 500          # 单次批量追加/移除/挪行上限
MAX_NAME_LEN = 128             # 单个任务名长度上限
_QUEUE_SEG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class QueueError(Exception):
    """队列受控操作拒绝或失败：code 为 HTTP 状态码（400/403/404/409/502/504），msg 为中文说明。"""

    def __init__(self, code: int, msg: str, *, maybe: bool = False) -> None:
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.maybe = maybe        # 前面有一台代办主机连接中途断了（ssh 255），那次可能已在远端做成：这个拒绝不算“明确没做”（move_jobs 的 _apply 按内容再核）


# ---------- 路径围栏、跨项目互斥与用户目录围栏 ----------
def check_queue_path(root: str, jobs: str) -> tuple[str, str]:
    """校验并规整 (root, jobs) 路径（复用 worker.pure 跨平台路径规则，防 .. 穿越、相对 root、绝对 jobs 与控制字符）。"""
    if not isinstance(root, str) or not root.strip():
        raise QueueError(400, "缺少清单目录 root")
    if not isinstance(jobs, str) or not jobs.strip():
        raise QueueError(400, "缺少清单文件 jobs")
    for label, val in (("root", root), ("jobs", jobs)):
        if "\x00" in val or "\r" in val or "\n" in val:
            raise QueueError(400, f"{label} 包含非法控制字符")
    r_raw, j_raw = root.strip(), jobs.strip()
    if not WP.is_abs_path(r_raw):
        raise QueueError(400, f"清单目录 root 必须是绝对路径：{r_raw}")
    if ".." in WP.path_parts(r_raw):
        raise QueueError(400, f"清单目录 root 不允许包含 .. 路径穿越：{r_raw}")
    if WP.has_path_anchor(j_raw):
        raise QueueError(400, f"清单文件 jobs 必须是相对 root 的路径：{j_raw}")
    if ".." in WP.path_parts(j_raw):
        raise QueueError(400, f"清单文件 jobs 不允许包含 .. 路径穿越：{j_raw}")
    nr = WP.norm_path(r_raw)
    if bad := WP.sensitive_root_reason(nr):
        raise QueueError(400, bad)
    nj = WP.norm_path(j_raw)
    if nj in ("", ".", "/"):
        raise QueueError(400, f"清单文件 jobs 路径无效：{j_raw}")
    joined = WP.list_path(nr, nj)
    if not WP.path_under(joined, nr) or WP.path_key(joined) == WP.path_key(nr):
        raise QueueError(400, f"清单文件 {j_raw} 逃逸出目录 {nr}")
    return nr, nj


def check_cross_project(root: str, jobs: str, project: str, snap: dict | None = None, *,
                        home: str | None = None, host: str | None = None, standalone: bool = False) -> None:
    """跨项目互斥校验：同一文件系统作用域内同一规整 (root, jobs) 只允许归属一个项目，冲突抛 409。
    - 独立主机（standalone=True）：文件系统不共享，仅比对同一 host；
    - 共享盘主机（给了 home）：检查本机登记，跨主机按 worker_home 区分共享域。"""
    nr, nj = check_queue_path(root, jobs)
    snap = snapshot() if snap is None else snap
    projects = U.conflicting_projects(snap or {}, nr, nj, project, host=host, home=home, standalone=standalone)
    others = sorted(str(p) for p in projects if p)
    if others:
        raise QueueError(409, f"清单 {nr}/{nj} 已登记在项目 {'、'.join(others)} 名下，禁止跨项目共用同一清单")


def raise_add_conflict(out: str) -> None:
    """将远端 worker add 锁内拒绝的状态目录冲突（#314）或跨项目登记冲突（#304）统一转为 HTTP 409。"""
    msg = (out or "").strip()
    if not msg:
        return
    if ("状态目录" in msg and "QUEUE_STATE" in msg) or "禁止跨项目登记同一清单" in msg:
        raise QueueError(409, msg)


def pool_for_target(hid: str, *, who: U.Ident | None = None) -> dict | None:
    """返回主机或池入口所属的共有池配置 dict；不属于共有池返回 None。"""
    if not hid:
        return None
    try:
        if CF.is_entry(hid):
            return CF.resolve_pool(str(hid), who=who)
        return CF.host_pool(str(hid))
    except CF.ConfigError:
        return None


def _host_cfg_for(hid: str | None) -> dict | None:
    if not hid or CF.is_entry(hid):
        return None
    for h in CF.all_hosts():
        if str(h.get("id")) == str(hid):
            return h
    from . import ephemeral as EP
    return EP.active_agent_host(str(hid))


class _DiskDirConflict(QueueError):
    """无法生成个人目录。"""

    def __init__(self, who: U.Ident) -> None:
        msg = "请先核对共享盘个人目录归属" if who.role == "admin" else "请联系管理员核对目录归属和绑定人员"
        super().__init__(409 if who.role == "admin" else 403, f"无法确定默认项目目录，{msg}")


def _legacy_member(who: U.Ident, root: str | None, target: str | None = None, *, account: str | None = None) -> storage.MemberDirs:
    """旧共享盘的一级目录归属，保留模板后缀和已认领的其他本人目录。"""
    account = account or who.name
    person = U.person_of(account)[0]
    if root and target and DK.disk_dir_relation(target, root, account, person) == "self":
        if directory := DK.shared_top_dir(target, root, allow_nested=True):
            return storage.MemberDirs(directory, (), "discovered")
    directory = DK.person_disk_dir(account, person, root=root)
    if not directory:
        raise _DiskDirConflict(who)
    return storage.MemberDirs(directory, (), "new")


def allow_outside_root(who: U.Ident | None, h: dict) -> bool:
    # 临时 worker 按项目授权，工作区可独立于实例本地的状态与日志目录。
    if CP.host_caps(h).is_ephemeral_worker:
        return True
    return storage.allow_outside_root(h, CF.host_owner(h), who.name if who else None)


def _directory_hosts(pool_cfg: dict | None, hc: dict | None, host_map: dict | None = None) -> list[dict]:
    """池以在用成员的配置为准，不随代办机在线顺序切换目录。"""
    ids = (pool_cfg or {}).get("active_hosts") or (pool_cfg or {}).get("hosts")
    if not ids:
        return [hc] if hc else []
    by_id = host_map if host_map is not None else {str(h["id"]): h for h in CF.all_hosts()}
    if hc and hc.get("id"):
        by_id = {**by_id, str(hc["id"]): hc}
    return [by_id[k] for k in ids if k in by_id] or ([hc] if hc else [])


def _foreign_root(who: U.Ident, path: str, hosts: list[dict], *, account: str | None = None) -> str | None:
    """路径所属的一级目录归他人时返回其共享盘根。"""
    account = account or who.name
    for root in dict.fromkeys(DK.shared_root_for(h, path) for h in hosts if not storage.storage_domain_id(h)):
        if root and DK.disk_dir_relation(path, root, account, U.person_of(account)[0]) == "other":
            return root
    return None


def domain_fence_pools(project: str | None, *, hosts: list[dict] | None = None) -> list[dict]:
    """域内会领该项目的主机所在池，包含未显式配置模板的池。"""
    if not project:
        return []
    hs = PO.domain_hosts(project) if hosts is None else hosts
    pm = CF.pools()
    fps = {p["id"]: p for h in hs if (p := CF.host_pool(str(h["id"]), pm))}
    return [fps[k] for k in sorted(fps)]


def _directory_targets(pool_cfg: dict | None, hc: dict | None, hid: str | None,
                       project: str | None, *, home: str | None, host_map: dict | None = None) -> Iterator[tuple[dict | None, list[dict]]]:
    """域入口在目标盘上依次应用各池和未入池主机的规则，单机和池入口只解析一次。"""
    if hid != WP.DOMAIN or pool_cfg is not None:
        # 快照不公开自定义模板。取回同一台主机的配置，避免按标准布局重算旧围栏。
        if hc and "status" in hc and "user_root_prefix" not in hc:
            hc = _host_cfg_for(hc.get("id")) or hc
        yield pool_cfg, _directory_hosts(pool_cfg, hc, host_map)
        return
    if not project:
        return
    hosts = PO.domain_hosts(project, home=home)
    pooled = set()
    for fp in domain_fence_pools(project, hosts=hosts):
        pooled.update(fp["hosts"])
        yield fp, _directory_hosts(fp, None)
    for h in hosts:
        if h["id"] not in pooled:
            yield None, [h]


def _target_dirs(who: U.Ident, pool_cfg: dict | None, hosts: list[dict], enforce: bool, *,
                 target: str | None = None, account: str | None = None, strict: bool = False) -> storage.ProjectDirs:
    """按实际主机装配目录证据，默认引导和授权共用同一份投影。"""
    account = account or who.name
    hc = hosts[0] if hosts and not pool_cfg else None
    named = next((h for h in hosts if storage.storage_domain_id(h)), None)
    template = (pool_cfg or {}).get("user_root_prefix") or next(
        (h["user_root_prefix"] for h in hosts if h.get("user_root_prefix")), "")
    person = U.person_of(account)[0] if template else None
    if named:
        try:
            member = DK.member_dirs(account, named)
        except ValueError as e:
            raise _DiskDirConflict(who) from e
        return storage.project_dirs(account, "共享盘", shared=storage.public_root(named), member=member,
                                    template=template, person=person)
    if hc and CP.host_caps(hc).home[0] == "local" and (CF.is_personal_host(hc) or CF.is_public_standalone(hc)):
        label = "个人共享主机" if CF.is_personal_host(hc) else "公共固定主机"
        dr = str(hc.get("data_root") or CF.STANDALONE_DATA_ROOT)
        if dr.startswith("~/") and CP.host_caps(hc).link == "agent":
            rep = AG.reported_data_root(str(hc["id"]))
            if rep and WP.is_abs_path(rep):
                dr = rep
        return storage.project_dirs(account, f"{label}「{hc.get('label') or hc.get('id')}」", work=dr,
                                    outside=not strict and account == who.name and allow_outside_root(who, hc), template=template, person=person,
                                    member=_legacy_member(who, None, account=account) if "{disk_dir}" in template else None)

    # 可删：旧共享盘全部迁入命名域并核实原工作子目录后，移除旧模板和子目录兼容。
    mounts = [(h, root) for h in hosts if (root := DK.shared_root_for(h, h.get("data_root")))]
    if not template:
        for h, root in mounts:
            if WP.path_key(h.get("data_root")) == WP.path_key(root):
                return storage.project_dirs(account, "共享盘", shared=root, member=_legacy_member(who, root, target, account=account))
    if enforce and not strict and who.role == "admin":
        return storage.ProjectDirs()
    if template:
        label = f"共有算力池「{pool_cfg.get('label') or pool_cfg.get('id')}」" if pool_cfg else "共享盘主机"
        member = None
        if "{disk_dir}" in template:
            root = next((r for h in hosts if (r := DK.shared_root_for(h, template))), None)
            direct = root and DK.shared_top_dir(WP.norm_path(template), root, allow_nested=True) == "{disk_dir}"
            member = _legacy_member(who, root, target if direct else None, account=account)
        return storage.project_dirs(account, label, template=template, person=person, member=member)
    for h, root in mounts:
        if not pool_cfg:
            relation = DK.disk_dir_relation(h["data_root"], root, account, U.person_of(account)[0])
            if relation == "self" or (relation is None and (enforce or CF.host_owner(h) == account.lower())):
                continue
        return storage.project_dirs(account, "共享盘", template=WP.list_path(root, "{disk_dir}"),
                                    member=_legacy_member(who, root, target, account=account))
    return storage.ProjectDirs()


def joint_fences(eligibility: dict, root: str, jobs: str, *, env_from: str | None = None, require_all: bool = False) -> list[str]:
    """只按项目主人的身份展开每个池的实际目录。保留全部前缀，供登记锁内逐一复核实盘。"""
    nr, nj = check_queue_path(root, jobs)
    who = eligibility["actor"]
    fences: list[str] = []
    for pool in eligibility["configs"]:
        hosts = _directory_hosts(pool, None)
        if not who:
            if require_all or pool.get("user_root_prefix") or any(h.get("user_root_prefix") or storage.storage_domain_id(h) for h in hosts):
                raise QueueError(403, "请先为项目指定目录所属账号")
            continue
        dirs = _target_dirs(who, pool, hosts, enforce=False, target=nr)
        if require_all and not dirs.prefix:
            raise QueueError(403, "联合清单缺少目录围栏")
        if dirs.prefix and dirs.prefix not in fences:
            if any(not (WP.path_under(dirs.prefix, f) or WP.path_under(f, dirs.prefix)) for f in fences):
                raise QueueError(403, "所选算力池没有共同可用的项目目录")
            fences.append(dirs.prefix)
        for path in (nr, WP.list_path(nr, nj), env_from):
            if path and _foreign_root(who, path, hosts):
                raise _DiskDirConflict(who)
    for prefix in fences:
        try:
            storage.project_fence(storage.ProjectDirs(prefix, "联合清单"), nr, create=True)
        except ValueError as exc:
            raise QueueError(403, str(exc)) from exc
        if env_from and not WP.path_under(env_from, prefix):
            raise QueueError(403, "源 .env 超出联合清单目录范围")
    return fences


def user_root_prefix_for(who: U.Ident | None, *, pool_cfg: dict | None = None,
                         host_cfg: dict | None = None, hid: str | None = None, project: str | None = None,
                         enforce: bool = True, host_map: dict | None = None, home: str | None = None,
                         preview: bool = False) -> tuple[str | None, str, bool]:
    """返回（个人前缀、目标说明、是否必须有子目录）。enforce=False 用于默认引导，管理员也按本人展开。"""
    dirs = project_layout(who, pool_cfg=pool_cfg, host_cfg=host_cfg, hid=hid, project=project,
                          home=home, host_map=host_map, enforce=enforce, preview=preview)
    return dirs.prefix, dirs.label, dirs.child


def project_layout(who: U.Ident | None, *, pool_cfg: dict | None = None, host_cfg: dict | None = None,
                   hid: str | None = None, project: str | None = None, home: str | None = None,
                   host_map: dict | None = None, enforce: bool = False, preview: bool = False) -> storage.ProjectDirs:
    """初始化、清单推导和列表共用。旧主机没有个人前缀时只用唯一工作根。"""
    roots: set[str] = set()
    hc = host_cfg if host_cfg is not None else _host_cfg_for(hid)
    for pcfg, hosts in _directory_targets(pool_cfg, hc, hid, project, home=home, host_map=host_map):
        if who:
            try:
                dirs = _target_dirs(who, pcfg, hosts, enforce)
            except _DiskDirConflict:
                if preview:  # 列表省略冲突的目录，实际创建仍报错。
                    return storage.ProjectDirs()
                raise
            if dirs.prefix:
                return dirs
        roots.update(str(h["data_root"]) for h in hosts if h.get("data_root"))
    return storage.ProjectDirs(work=roots.pop() if len(roots) == 1 else "")


def _registered_work_root(account: str, h: dict, project: str | None, root: str, snap: dict | None) -> bool:
    """旧独立机登记只能证明本机本人项目的那个根，访客始终使用个人目录。"""
    if not project or U.is_non_owner_personal(account, h) or U.owner_of(project) != account:
        return False
    current = snapshot() if snap is None else snap
    return any(q.get("project") == project and WP.path_key(q.get("root")) == WP.path_key(root)
               for reg in (current or {}).get("regs") or []
               if reg.get("host") == h.get("id") and reg.get("standalone") and not reg.get("stale")
               for q in reg.get("queues") or [])


def _directory_account(who: U.Ident, project: str | None, root: str, jobs: str | None, *,
                       existing: bool, source: str | None) -> str:
    """操作权限始终按 who。只有快照中的清单或运行任务才按项目主人展开目录。"""
    if not project or not (existing or source):
        return who.name
    owner = U.owner_of(project)
    if not owner or owner == who.name:
        return who.name
    if who.role != "admin":
        raise QueueError(403, f"项目 {project} 不属于你")
    # 评估、搬登记的路径来自请求，不能仅凭项目名切换到他人目录。
    if source and not (jobs and _resolve_reg(who, project, source, jobs, root=root, allow_missing=True)):
        return who.name
    return owner


def check_user_root_fence(who: U.Ident | None, root: str, pool_cfg: dict | None = None, *,
                          host_cfg: dict | None = None, hid: str | None = None, project: str | None = None,
                          jobs: str | None = None, home: str | None = None, require_child: bool = False, automatic: bool = False,
                          snap: dict | None = None, init_base: bool = False,
                          existing: bool = False, registered_source: str | None = None,
                          directory_account: str | None = None, fences: list[str] | None = None) -> tuple[str | None, bool]:
    """对实际目标逐个核归属与目录围栏，越界抛 403。返回已核前缀及子目录要求，供远端实盘复核。
    新建与新登记要有子目录。清单根在挂载点上时也核相对路径，防止通过 jobs 写入别人目录。"""
    fence: tuple[str | None, bool] = (None, False)
    if who is None:
        return fence
    if WP.is_win_relative(root) or WP.is_win_relative(jobs):
        raise QueueError(400, "清单路径不能依赖当前盘符或盘内当前目录")
    nr = WP.norm_path(root)
    account = directory_account or _directory_account(who, project, nr, jobs, existing=existing, source=registered_source)
    # 仅全景只读排障按项目主人核验旧根登记，不继承机主的根外访问权。
    registered_account = account if existing and U.full_view(who) else who.name
    path = WP.list_path(nr, jobs) if jobs else nr
    hc = host_cfg if host_cfg is not None else _host_cfg_for(hid)
    for pcfg, hosts in _directory_targets(pool_cfg, hc, hid, project, home=home):
        if directory_account:
            if not hosts or _foreign_root(who, path, hosts, account=directory_account):
                raise QueueError(403, "无法确认原主人目录")
        elif (automatic or who.role != "admin") and (shared := _foreign_root(who, path, hosts)):
            own = WP.list_path(shared, _legacy_member(who, shared).primary)
            if who.role == "admin" or WP.path_under(path, own):
                raise _DiskDirConflict(who)
            raise QueueError(403, f"该共享盘目录属于其他成员，请使用本人目录 {projects_dir(own)}/<项目>/")
        dirs = _target_dirs(who, pcfg, hosts, enforce=True, target=nr, account=account, strict=bool(directory_account))
        try:
            pref, child = storage.project_fence(dirs, nr, create=require_child, init_base=init_base,
                                                registered=None if directory_account else lambda: _registered_work_root(registered_account, hosts[0], project, nr, snap))
        except ValueError as e:
            raise QueueError(403, str(e)) from e
        if directory_account and not pref:
            raise QueueError(403, "缺少原主人目录围栏")
        if pref and fences is not None and pref not in fences:
            fences.append(pref)
        if pref and (not fence[0] or len(pref) > len(fence[0])):
            fence = pref, child
    return fence


# ---------- 写前强校验（复用 worker/queue.py 与 worker/deps.py） ----------
def validate_job_name(name: str) -> str:
    """校验单个任务名（复用 worker/common.py 的 NAME_RE 唯一合法字符集口径）。"""
    if not isinstance(name, str) or not name.strip():
        raise QueueError(400, "任务名不能为空")
    clean = name.strip()
    if "\x00" in clean or "\r" in clean or "\n" in clean:
        raise QueueError(400, "任务名包含非法控制字符")
    if len(clean) > MAX_NAME_LEN:
        raise QueueError(400, f"任务名超过 {MAX_NAME_LEN} 字符上限：{clean[:32]}…")
    if clean in (".", "..") or WC.NAME_RE.search(clean):
        raise QueueError(400, f"任务名「{clean}」含非法字符（仅允许字母、数字、_、.、-，且不能是 . 或 ..）")
    return clean


def validate_line(line: str, *, is_pool: bool = False) -> dict:
    """校验单条任务行（复用 worker.queue.parse_jobs 与 job_of / hints 唯一解析器）。"""
    if not isinstance(line, str):
        raise QueueError(400, "任务行必须是字符串")
    if "\r" in line or "\n" in line or "\x00" in line:
        raise QueueError(400, "任务行不允许包含换行符或空字节（请按条分别传入）")
    clean = line.strip()
    if not clean:
        raise QueueError(400, "不允许提交空行作为任务")
    if clean.startswith("#"):
        raise QueueError(400, f"不允许提交纯注释行作为任务：{clean[:60]}")
    if "|" not in clean:
        raise QueueError(400, f"任务行缺少分隔符 `|`（格式应为 `任务名 | 命令`）：{clean[:60]}")
    raw_name, raw_cmd = clean.split("|", 1)
    name = validate_job_name(raw_name)
    cmd = raw_cmd.strip()
    if not cmd:
        raise QueueError(400, f"任务「{name}」缺少执行命令")
    parsed = WQ.parse_jobs(clean)
    if len(parsed) != 1 or parsed[0][0] != name:
        raise QueueError(400, f"任务行语法无法被 worker 解析：{clean[:60]}")
    job = WQ.job_of(*parsed[0])
    if job.get("scratch_error"):
        raise QueueError(400, str(job["scratch_error"]))
    if is_pool and job.get("gang"):
        raise QueueError(400, f"共有算力池清单不支持成组任务（gang=）：{name}")
    return {"name": name, "cmd": cmd, "line": clean, "job": job}


def validate_par(par: str | float) -> int:
    """校验清单并行数 par：必须为 1..worker.common.PAR_MAX 的正整数。"""
    if isinstance(par, bool):
        raise QueueError(400, f"并行数 par 必须是 1..{WC.PAR_MAX} 的正整数")
    try:
        val = int(par)
    except (TypeError, ValueError):
        raise QueueError(400, f"并行数 par 必须是 1..{WC.PAR_MAX} 的正整数：{par!r}") from None
    if isinstance(par, float) and par != val:
        raise QueueError(400, f"并行数 par 必须是整数：{par!r}")
    if val < 1 or val > WC.PAR_MAX:
        raise QueueError(400, f"并行数 par 超出允许范围（1..{WC.PAR_MAX}）：{val}")
    return val


def validate_per_host(value: object) -> int:
    try:
        return WP.check_per_host(value)
    except ValueError as exc:
        raise QueueError(400, str(exc)) from exc


def rewrite_par_header(text: str, par: int | None = None, per_host: int | None = None) -> str:
    """原子更新清单头部 `# labmon: par=N`（直接复用 worker.ops.rewrite_par_header 唯一实现）。"""
    return WOPS.rewrite_par_header(text, par, per_host)


def validate_new_queue_name(jobs: str) -> str:
    """校验新建清单文件名：相对路径、无路径穿越与控制字符、段名安全、必须以 .txt 结尾。"""
    if not isinstance(jobs, str) or not jobs.strip():
        raise QueueError(400, "缺少新清单文件名")
    if "\x00" in jobs or "\r" in jobs or "\n" in jobs:
        raise QueueError(400, "清单文件名包含非法控制字符")
    raw = jobs.strip()
    if WP.has_path_anchor(raw):
        raise QueueError(400, f"新清单文件名必须是相对路径：{raw}")
    parts = WP.path_parts(raw)
    if not parts or ".." in parts:
        raise QueueError(400, f"新清单文件名不允许包含 .. 路径穿越：{raw}")
    nj = WP.norm_path(raw)
    if nj in ("", ".", "/"):
        raise QueueError(400, f"新清单文件名无效：{raw}")
    for seg in WP.path_parts(nj):
        if seg in (".", "..") or not _QUEUE_SEG_RE.fullmatch(seg):
            raise QueueError(400, f"新清单文件名含非法字符「{seg}」（仅允许字母、数字、_、.、-）")
    if not nj.endswith(".txt") or nj == ".txt" or nj.endswith("/.txt"):
        raise QueueError(400, f"新清单文件名必须以 .txt 结尾：{nj}")
    return nj


def external_run_dirs(data_root: str, project: str, root: str, jobs: str) -> tuple[str, str, str]:
    """独立主机与临时 Agent 主机原地直跑外置运行目录（复用唯一实现 worker.pure.external_run_dirs，#422/#739）。"""
    return WP.external_run_dirs(data_root, project, root, jobs)


def build_env_text(jobs: str, base_env: str | None = None, *,
                   state_dir: str | None = None, logs_dir: str | None = None) -> tuple[str, str, str]:
    """生成新清单配套 .env 内容与独立的 QUEUE_STATE / QUEUE_LOGS 路径（复用唯一实现 worker.pure.rewrite_queue_env）。
    若提供 base_env（--env-from），复用其余环境变量并强制重写为与原清单隔离的新目录。"""
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", jobs[:-4]).strip("_") or "queue"
    state_rel = state_dir or f"results/_queue_{stem}"
    logs_rel = logs_dir or f"results/_logs_{stem}"
    if base_env:
        old_st, old_lg = WOS.queue_dirs("", base_env)
        if old_st and WP.path_key(old_st) == WP.path_key(state_rel):
            state_rel = f"{state_rel}_new"
        if old_lg and WP.path_key(old_lg) == WP.path_key(logs_rel):
            logs_rel = f"{logs_rel}_new"
    return WP.rewrite_queue_env(base_env, state_rel, logs_rel)


def check_local_cycle(text: str, project: str, *, done: set[str] | None = None, failed: set[str] | None = None,
                      running: set[str] | None = None) -> str | None:
    """检查单份清单内未完成任务的 after=/afterany= 依赖是否成环或并行窗口占满死锁（直接复用 worker.ops.check_cycle 唯一实现）。"""
    return WOPS.check_cycle(text, project, done=done or (), failed=failed or (), running=running or ())


# ---------- 已登记队列解析与远端执行 ----------
_RECENT_REG_TTL = 90.0
_RECENT_REGS_LOCK = threading.Lock()
_RECENT_REGS: dict[tuple[str, str, str], dict] = {}   # (state_dir, host, list_path_key) -> entry


def _merge_reg_into_regs(regs: list, entry: dict) -> None:
    """将单条新建队列登记原地合入快照 regs 列表（去重，不破坏既有条目）。"""
    hid = str(entry["host"])
    q = dict(entry["queue"])
    nr, nj = q["root"], q["jobs"]
    rk = CF.reg_key(hid, entry.get("home"))            # 域 domain 每个 worker_home 一项（config.reg_key）
    row = next((x for x in regs if isinstance(x, dict) and CF.reg_key(str(x.get("host") or ""), x.get("home")) == rk), None)
    if row is not None:
        qs = row.get("queues")
        if not isinstance(qs, list):
            qs = []
            row["queues"] = qs
        for i, cur in enumerate(qs):
            if isinstance(cur, dict) and WP.same_list(cur, nr, nj):
                qs[i] = {**cur, **q}
                for flag in ("auto_expand", "pool_locked"):
                    if not q.get(flag):
                        qs[i].pop(flag, None)
                return
        qs.append(q)
        return
    new_row: dict = {
        "host": hid,
        "label": entry.get("label") or hid,
        **({"short": entry["short"]} if entry.get("short") else {}),
        "state": "pool" if entry.get("is_pool") else "active",
        "returned": None,
        "home": entry.get("home"),
        "standalone": bool(entry.get("standalone")),
        "stale": False,
        "t": q.get("added_t"),
        "queues": [q],
    }
    if entry.get("is_pool") and entry.get("pool_id"):
        new_row["pool_id"] = entry["pool_id"]
    elif entry.get("platform_pool"):
        new_row["pool"] = entry["platform_pool"]
    regs.append(new_row)


def record_reg(snap: dict | None, *, host: str, root: str, jobs: str, project: str,
               home: str | None = None, standalone: bool = False, label: str | None = None,
               short: str | None = None,
               is_pool: bool = False, pool_id: str | None = None,
               platform_pool: str | None = None, stop: str | None = None, joint: dict | None = None,
               now: float | None = None, auto_expand: bool = False, persist: bool = True, per_host: int | None = None) -> None:
    """worker add / queue new 登记成功后立即同步写入内存快照、磁盘 snapshot.json 与短期保护窗口（#471、#560），
    确保紧随其后的 queue add / par / rm / ls / move / log 零延迟命中，且不被远端未刷新前的旧采集覆盖。"""
    t = time.time() if now is None else float(now)
    nr, nj = WP.norm_path(root), WP.norm_path(jobs)
    q_entry: dict = {
        "root": nr,
        "jobs": nj,
        "project": project,
        "stop": stop,
        "gpus": None,
        "empty": True,
        "sleeping": False,
        "added_t": int(t),
    }
    if per_host:
        q_entry["per_host"] = per_host
    if joint is not None:
        q_entry["joint"] = WP.joint_meta(joint)
    if is_pool and pool_id:
        if pool_id != WP.DOMAIN and joint is None:
            q_entry["auto_expand" if auto_expand else "pool_locked"] = True
        q_entry["shared"] = pool_id                 # 池里的清单只登记在共享队列（#671 PR4a），与采集到的共享登记同一个样子
    sd_key = str(ST.state_dir())
    norm_short = CF.norm_host_short(short, str(host)) if not is_pool else None
    entry = {
        "t": t,
        "host": str(host),
        "label": label or str(host),
        **({"short": norm_short} if norm_short else {}),
        "home": home,
        "standalone": bool(standalone),
        "is_pool": bool(is_pool),
        "pool_id": pool_id,
        "platform_pool": platform_pool,
        "queue": q_entry,
    }
    k = (sd_key, CF.reg_key(str(host), home), WP.path_key(WP.list_path(nr, nj)))
    with _RECENT_REGS_LOCK:
        _RECENT_REGS[k] = entry

    if isinstance(snap, dict):
        regs = snap.get("regs")
        if not isinstance(regs, list):
            regs = []
            snap["regs"] = regs
        _merge_reg_into_regs(regs, entry)

    if not persist:
        return
    snap_path = ST.state_dir() / "snapshot.json"
    with ST._lock(snap_path):
        if snap_path.exists():
            disk = ST.load_json(snap_path, None)
            if isinstance(disk, dict):
                regs = disk.get("regs")
                if not isinstance(regs, list):
                    regs = []
                    disk["regs"] = regs
                _merge_reg_into_regs(regs, entry)
                ST.save_json(snap_path, disk)


def removed_reg_key(host: str, home: str | None, path: str) -> tuple[str, str, str]:
    """一次撤登记仅影响目标主机、共享盘及清单。"""
    return host, str(home or "").rstrip("/"), WP.path_key(path)


def _write_removed_reg(host: str, home: str | None, root: str, jobs: str, *, remove: bool) -> None:
    f = ST.state_dir() / "removed_regs.json"
    key = removed_reg_key(host, home, WP.list_path(root, jobs))
    k = json.dumps(key, ensure_ascii=False)
    with ST._lock(f):
        old = ST.load_json(f, {}) or {}
        if remove:
            old[k] = {"t": now()}
            ST.save_json(f, old)
        elif k in old:
            del old[k]
            ST.save_json(f, old)


def removed_regs(regs: list[dict], t: float, *, grace: float, confirm: bool = False) -> tuple[list[dict], set[tuple[str, str, str]]]:
    """用成功撤登记的记录过滤旧快照。真实采集确认撤掉后，再给项目端留一个宽限窗口。"""
    f = ST.state_dir() / "removed_regs.json"
    with ST._lock(f):
        old = ST.load_json(f, {}) or {}
        if not old:
            return regs, set()
        active = {tuple(json.loads(k)): m for k, m in old.items()}
        by_host: dict[tuple[str, str], set[tuple[str, str, str]]] = {}
        for k in active:
            by_host.setdefault((k[0], k[1]), set()).add(k)
        out = []
        for x in regs:
            if x.get("queues") is None or x.get("standalone"):
                out.append(x)
                continue
            key = removed_reg_key(x["host"], x.get("home"), "")
            keys = by_host.get(key[:2])
            if not keys:
                out.append(x)
                continue
            keyed = [(removed_reg_key(x["host"], x.get("home"), WP.list_path(q.get("root"), q.get("jobs"))), q) for q in x["queues"]]
            if confirm and not x.get("stale"):
                for k in keys.difference(k for k, _ in keyed):
                    m = active[k]
                    if t > m["t"] and "confirmed" not in m:
                        active[k] = {**m, "confirmed": t}
            out.append({**x, "queues": [q for k, q in keyed if k not in active]})
        if confirm:
            saved = {json.dumps(k, ensure_ascii=False): m for k, m in active.items()
                     if m.get("confirmed") is None or t - m["confirmed"] < grace}
            if saved != old:
                ST.save_json(f, saved)
        return out, set(active)


def forget_reg(host: str, root: str, jobs: str, *, home: str | None = None, peer_only: bool = False,
               remember_removal: bool = False, prune_snapshot: bool = False) -> None:
    """撤登记（worker rm）或同共享盘搬移登记（worker add，peer_only=True）后清除短期保护窗口中的对应条目。
    在用共享盘主机成功撤登记时（remember_removal）持久记录摘除，重新登记成功时清除该记录。"""
    try:
        nr, nj = WP.norm_path(root), WP.norm_path(jobs)
    except Exception:
        return
    sd_key = str(ST.state_dir())
    h_norm = home.rstrip("/") if isinstance(home, str) and home else None
    with _RECENT_REGS_LOCK:
        for k, entry in list(_RECENT_REGS.items()):
            if k[0] != sd_key or not WP.same_list(entry["queue"], nr, nj):
                continue
            if peer_only:
                if not h_norm or entry.get("standalone"):
                    continue
                eh = entry.get("home")
                eh_norm = eh.rstrip("/") if isinstance(eh, str) and eh else None
                if eh_norm == h_norm and k[1] != str(host):
                    _RECENT_REGS.pop(k, None)
            elif k[1] == CF.reg_key(str(host), home):
                _RECENT_REGS.pop(k, None)
    if remember_removal or peer_only:
        _write_removed_reg(host, home, nr, nj, remove=remember_removal)
    if prune_snapshot:
        path = ST.state_dir() / "snapshot.json"
        with ST._lock(path):
            disk = ST.load_json(path, None)
            if isinstance(disk, dict) and disk.get("regs"):
                disk["regs"], _ = removed_regs(disk["regs"], now(), grace=0)
                ST.save_json(path, disk)


def merge_recent_regs(regs: list[dict], now: float | None = None, *, prune: bool = True) -> list[dict]:
    """供 overview 合并短期新登记：仅当 prune=True 且本轮非 stale 真实远端读取已确认该登记（本机已上报，
    或非独立共享盘清单已出现在同 worker_home 其他非独立主机）时清除保护项；stale 旧快照与落盘锁内 prune=False 均不提前消费。"""
    t = time.time() if now is None else float(now)
    sd_key = str(ST.state_dir())
    with _RECENT_REGS_LOCK:
        for k, entry in list(_RECENT_REGS.items()):
            if t - float(entry.get("t") or 0) > _RECENT_REG_TTL:
                _RECENT_REGS.pop(k, None)
                continue
            if k[0] != sd_key:
                continue
            hid = str(entry["host"])
            rk = CF.reg_key(hid, entry.get("home"))
            q = entry["queue"]
            nr, nj = q["root"], q["jobs"]
            e_sa = bool(entry.get("standalone"))
            eh = entry.get("home")
            eh_norm = eh.rstrip("/") if isinstance(eh, str) and eh else None
            already = False
            fresh = False
            moved_elsewhere = False
            for x in regs:
                if not isinstance(x, dict):
                    continue
                xh = str(x.get("host") or "")
                x_stale = bool(x.get("stale"))
                if CF.reg_key(xh, x.get("home")) == rk:
                    for cur in x.get("queues") or []:
                        if isinstance(cur, dict) and WP.same_list(cur, nr, nj):
                            already = True
                            if (cur.get("project") == q["project"] and cur.get("shared") == q.get("shared")
                                    and any(cur.get(k) != q.get(k) for k in ("auto_expand", "pool_locked"))
                                    and (x_stale or (x.get("t") or 0) < entry["t"])):
                                for flag in ("auto_expand", "pool_locked"):
                                    if q.get(flag):
                                        cur[flag] = True
                                    else:
                                        cur.pop(flag, None)
                                break
                            if not x_stale:
                                fresh = True
                            break
                elif prune and not e_sa and eh_norm and not x_stale and not x.get("standalone"):
                    xhm = x.get("home")
                    if isinstance(xhm, str) and xhm and xhm.rstrip("/") == eh_norm:
                        for cur in x.get("queues") or []:
                            if isinstance(cur, dict) and WP.same_list(cur, nr, nj):
                                moved_elsewhere = True
                                break
            if already:
                if prune and fresh:
                    _RECENT_REGS.pop(k, None)
            elif moved_elsewhere:
                _RECENT_REGS.pop(k, None)
            else:
                _merge_reg_into_regs(regs, entry)
    return regs


def _reg_pool_id(reg_host: str, q: dict) -> str | None:
    """登记所属的算力池 id：池里的清单只登记在池入口下（共享队列的带 shared: <池 id>，#671 PR4a）；不在池入口下的、域 domain 的共享清单为 None。"""
    if q.get("shared") == WP.DOMAIN:
        return None
    return q.get("shared") or (WP.pool_id_of(reg_host) if WP.is_pool_id(reg_host) else None)


def pool_running_hosts(project: str | None, pid: str, snap: dict | None = None, *,
                       exclude: set[str] | None = None, who: U.Ident | None = None,
                       log: dict | None = None) -> list[str]:
    """返回全局快照中此刻正在运行（可选限定项目 project）且共享来源 shared == pid 的物理宿主机 id 列表（去重保序，唯一实现，#902）。
    用于共有算力池成员机退池收尾、同共享盘借用机代领、已移除算力池/移出成员的孤儿任务受控终止、暂停/恢复定位与 _snap_running_names 在跑防删判定。"""
    if not pid:
        return []
    snap = snapshot() if snap is None else snap
    skip = exclude or set()
    out: list[str] = []
    seen: set[str] = set()
    for e in (snap or {}).get("hosts") or []:
        if not isinstance(e, dict) or not e.get("id"):
            continue
        eh = str(e["id"])
        if eh in skip or eh in seen:
            continue
        if who is not None and CF.is_other_private_host(_host_cfg_for(eh), who):
            continue
        st = e.get("status") or {}
        if any(
            isinstance(j, dict) and j.get("shared") == pid and (project is None or j.get("project") == project)
            and (log is None or (j.get("name") == log["job"] and WP.same_list(
                {"root": j.get("root"), "jobs": j.get("queue")}, log["root"], log["jobs"])))
            for j in st.get("running") or ()
        ):
            seen.add(eh)
            out.append(eh)
    return out


def pool_paused_hosts(project: str, pid: str, snap: dict | None = None, *,
                      exclude: set[str] | None = None,
                      who: U.Ident | None = None) -> list[str]:
    """返回全局快照中挂着本项目单机 pause 覆盖、且明确归属算力池 pid 的物理宿主机 id 列表（去重保序，唯一实现，#902）。
    供 `resume --host pool[:<id>]` 在 `pause --now` 停掉在跑任务后仍能找回退池成员机与已删孤儿池宿主机解除暂停：
    - 复用 projects.host_ovr 与 users.pause_ok 口径（排除 global/once；普通用户仅命中本人所下暂停，管理员不限 by）；
    - 双重安全护栏：宿主机须非 is_other_private_host 且非独立盘主机；
    - 精准池关联（严禁仅凭共享盘 worker_home 相同扩大范围，防止同盘他池或单机暂停被误撤）：
      1) 暂停条目显式记录 pool 时，严格要求 pool == pid；
      2) 兼容无 pool 字段的旧暂停：仅当主机此刻仍在按本项目范围认领该池（worker.pure.consumes(st, pid, project)）或仍在跑本项目 shared == pid 时才命中。"""
    if not project or not pid:
        return []
    snap = snapshot() if snap is None else snap
    skip = exclude or set()
    paused_ids: list[str] = []
    seen_p: set[str] = set()
    for eh, kind, _by in PJ.host_ovr(project, snap or {}):
        eh_s = str(eh or "")
        if kind != "pause" or not eh_s or eh_s in skip or eh_s in seen_p:
            continue
        seen_p.add(eh_s)
        paused_ids.append(eh_s)
    if not paused_ids:
        return []
    snap_hosts = {str(e.get("id")): e for e in (snap or {}).get("hosts") or [] if isinstance(e, dict) and e.get("id")}
    out: list[str] = []
    for eh in paused_ids:
        e = snap_hosts.get(eh)
        if not isinstance(e, dict):
            continue
        hc = _host_cfg_for(eh)
        if who is not None and CF.is_other_private_host(hc, who):
            continue
        if e.get("standalone") or (hc is not None and CP.host_caps(hc).home[0] != "shared"):
            continue
        st = e.get("status") or {}
        p_ovrs = [
            o for o in st.get("overrides") or ()
            if isinstance(o, dict) and o.get("kind") == "pause" and o.get("target") == project
            and not o.get("global") and not o.get("once")
        ]
        if not p_ovrs:
            continue
        tagged = [o.get("pool") for o in p_ovrs if o.get("pool")]
        if tagged:
            matched = pid in tagged
        else:
            in_running = any(
                isinstance(j, dict) and j.get("project") == project and j.get("shared") == pid
                for j in st.get("running") or ()
            )
            matched = WP.consumes(st, pid, project) or in_running
        if not matched:
            continue
        if who is not None and who.role != "admin" and not U.pause_ok(who, project, eh, snap):
            continue
        out.append(eh)
    return out


def pool_project_regs(project: str, pid: str, snap: dict | None = None, *,
                      root: str | None = None, jobs: str | None = None) -> list[dict]:
    """返回全局快照 regs 中属于项目 project 且归属算力池 pid 的残留登记列表（唯一实现，#902）。
    用于已移除算力池或移出成员残留清单的只读查看/查日志/删待跑行/移出收尾判定。"""
    if not project or not pid:
        return []
    snap = snapshot() if snap is None else snap
    phid = WP.pool_host_id(pid) if WP.POOL_ID_RE.fullmatch(pid) else None
    norm_j = WP.norm_path(jobs.strip()) if jobs and not root else None
    out: list[dict] = []
    for x in (snap or {}).get("regs") or []:
        if not isinstance(x, dict):
            continue
        xh = str(x.get("host") or "")
        xhome = x.get("home") or None
        for q in x.get("queues") or []:
            if not isinstance(q, dict) or q.get("project") != project:
                continue
            qr, qj = q.get("root"), q.get("jobs")
            if not (qr and qj):
                continue
            qpid = _reg_pool_id(xh, q)
            if qpid != pid and (not phid or xh != phid):
                continue
            if root and jobs:
                if not WP.same_list(q, root, jobs):
                    continue
            elif norm_j:
                if WP.norm_path(str(qj)) != norm_j:
                    continue
            out.append({"host": xh, "home": xhome, "root": str(qr), "jobs": str(qj), "queue": q})
    return out


def resolve_pool_target(who: U.Ident | None, project: str, hid: str, *,
                        snap: dict | None = None,
                        allow_orphan_running: bool = False,
                        allow_orphan_reg: bool = False,
                        allow_orphan_paused: bool = False,
                        root: str | None = None, jobs: str | None = None) -> dict:
    """解析共有算力池入口（pool / pool:<id>）对应的在配池、退池/借用收尾宿主机与已删孤儿池收尾目标（唯一实现，#902）。
    - 正常有权池：经 config.resolve_pool 解析，并仅在管理员或项目主人本人视角下并入快照中仍在跑本项目 shared==pid 任务的退池/借用代领宿主机（draining_hosts）；
      allow_orphan_paused=True（resume）时同步并入明确归属该池（pause 条目带 pool==pid 或仍在认领该池）的退池暂停宿主机（pool_paused_hosts）；
    - 已移除算力池或非成员收尾：仅在 allow_orphan_running / allow_orphan_reg / allow_orphan_paused 为真、普通用户严格先过 users.need_project(who, project) 且命中本项目自身运行任务/残留登记/本人池暂停时放行（orphan=True）；
    - 未命中时普通用户统一回 403（多有权池裸 pool 歧义除外仍回 400），绝不泄露池是否存在、他人项目或任何宿主机名。"""
    snap = snapshot() if snap is None else snap
    pcfg: dict | None = None
    res_err: CF.ConfigError | None = None
    try:
        pcfg = CF.resolve_pool(str(hid), who=who)
    except CF.ConfigError as e:
        res_err = e
    if pcfg is not None:
        active = [str(x) for x in (pcfg.get("active_hosts") or [])]
        can_drain = (who is None or who.role == "admin" or (bool(project) and U.can_write_project(who, project)))
        draining = pool_running_hosts(project, pcfg["id"], snap, exclude=set(active), who=who) if (can_drain and project) else []
        if allow_orphan_paused and can_drain and project:
            draining = draining + pool_paused_hosts(
                project, pcfg["id"], snap, exclude=set(active) | set(draining), who=who,
            )
        return {
            "pcfg": pcfg,
            "pool_id": pcfg["id"],
            "host_id": pcfg["host_id"],
            "orphan": False,
            "active_hosts": active,
            "draining_hosts": draining,
            "target_hosts": active + draining,
            "regs": [],
        }
    pid = WP.pool_id_of(str(hid))
    if pid and (allow_orphan_running or allow_orphan_reg or allow_orphan_paused):
        if who is not None and who.role != "admin":
            try:
                U.need_project(who, project)
            except U.Denied as e:
                raise QueueError(e.code, e.msg) from e
        draining = pool_running_hosts(project, pid, snap, who=who) if (allow_orphan_running and project) else []
        regs = pool_project_regs(project, pid, snap, root=root, jobs=jobs) if (allow_orphan_reg and project) else []
        if allow_orphan_paused and project:
            draining = draining + pool_paused_hosts(project, pid, snap, exclude=set(draining), who=who)
        if draining or (allow_orphan_reg and regs):
            return {
                "pcfg": None,
                "pool_id": pid,
                "host_id": WP.pool_host_id(pid),
                "orphan": True,
                "active_hosts": [],
                "draining_hosts": draining,
                "target_hosts": draining,
                "regs": regs if allow_orphan_reg else [],
            }
    if who is not None and who.role != "admin":
        if res_err is not None and str(hid) == WP.POOL:
            raise QueueError(400, str(res_err)) from res_err
        raise QueueError(403, f"你没有使用算力池 {hid} 的权限或尚未配置可用算力池")
    if res_err is not None:
        raise QueueError(400, str(res_err)) from res_err
    raise QueueError(404, f"未配置算力池 {hid}")


def expand_override_hosts(who: U.Ident | None, project: str, host_ids: list[str], *,
                          verb: str, snap: dict | None = None) -> tuple[list[str], set[str], dict[str, str]]:
    """展开 pause/resume/focus/unfocus 的 --host 列表（唯一实现，#902）：返回 (展开后的主机列表, 退池/孤儿池收尾宿主机集合, 来源池映射 {host: pool_id})。
    仅 pause / resume 对算力池入口走 resolve_pool_target(..., allow_orphan_running=True, allow_orphan_paused=(verb == 'resume'))
    纳入退池与孤儿池在跑及暂停收尾宿主机，并记录每台由池入口展开的主机来源池（同时显式点名为单机时不标池）；
    focus / unfocus 沿用 config.expand_pool_hosts，不对已删孤儿池开放。"""
    if verb not in ("pause", "resume"):
        try:
            return CF.expand_pool_hosts(host_ids, who=who), set(), {}
        except CF.ConfigError as e:
            raise QueueError(400, str(e)) from e
    snap = snapshot() if snap is None else snap
    out: list[str] = []
    seen: set[str] = set()
    draining_set: set[str] = set()
    pool_map: dict[str, str] = {}
    explicit_hosts: set[str] = set()
    for raw in host_ids:
        hid = str(raw)
        if WP.is_pool_id(hid) or hid.startswith(WP.POOL_PREFIX):
            pt = resolve_pool_target(
                who, project, hid, snap=snap,
                allow_orphan_running=True,
                allow_orphan_paused=(verb == "resume"),
            )
            if not pt["target_hosts"]:
                pcfg = pt["pcfg"]
                label = f"算力池「{pcfg['label']}」（{pcfg['host_id']}）" if pcfg else f"算力池 {pt['host_id']}"
                raise QueueError(409, f"{label}目前没有在用主机")
            for x in pt["active_hosts"]:
                if x not in explicit_hosts:
                    pool_map.setdefault(x, pt["pool_id"])
                if x not in seen:
                    seen.add(x)
                    out.append(x)
            for x in pt["draining_hosts"]:
                draining_set.add(x)
                if x not in explicit_hosts:
                    pool_map.setdefault(x, pt["pool_id"])
                if x not in seen:
                    seen.add(x)
                    out.append(x)
        else:
            explicit_hosts.add(hid)
            pool_map.pop(hid, None)
            if hid not in seen:
                seen.add(hid)
                out.append(hid)
    return out, draining_set, pool_map


def _entry_target(who: U.Ident | None, project: str, hid: str, *, new: bool = False, root: str | None = None, jobs: str | None = None,
                  snap: dict | None = None, allow_orphan: bool = False) -> tuple[dict | None, str | None]:
    """命令里的 host 是共享清单入口时它指向哪（#671 B4、#902）：(池配置, 域的 worker_home)。
    池统一委托 resolve_pool_target（allow_orphan=True 时允许命中本项目在已删/退成员孤儿池的残留登记，返回 (None, None)）；
    域走 pool.domain_home（一个项目的域只在一块盘上：已有登记就是那块盘，new 新建也只能落在那里；定不了 409）。不是入口的为 (pool_for_target 所属的池, None)。"""
    if not CF.is_entry(hid):
        return pool_for_target(hid, who=who), None
    if hid == WP.DOMAIN:
        try:
            return None, PO.domain_home(project, new=new, root=root, jobs=jobs, snap=snap)
        except CF.ConfigError as e:
            raise QueueError(409, str(e)) from e
    pt = resolve_pool_target(
        who, project, hid, snap=snap,
        allow_orphan_reg=allow_orphan and not new,
        root=root, jobs=jobs,
    )
    return pt["pcfg"], None


def _converted(project: str, hid: str | None, pcfg: dict | None, who: U.Ident | None) -> dict[str, dict]:
    """旧池入口只认从本池转换、仍获本池授权的清单。原生联合清单没有这个别名。"""
    if not hid or not hid.startswith(WP.POOL_PREFIX) or not pcfg or not JT.index_file().exists():
        return {}
    pid = pcfg["id"]
    home = pcfg["worker_home"].rstrip("/")
    disk = JT._index().get(home)
    if not disk or not JT._valid(disk) or (who and not PO.may_use_pool(who, pcfg)):
        return {}
    out = {}
    for rid, item in disk["lists"].items():
        reg = item["reg"]
        if (reg["project"] != project or item.get("source") != WP.shared_key(pcfg["host_id"])
                or pid not in reg["joint"]["pools"] or pid in item["retired"]
                or pid not in disk.get("grants", {}).get(rid, {}).get("hosts", {}).values()):
            continue
        if not out and pid not in PJ.compute_scope(project)["pools"]:
            raise QueueError(403, "原池已不在项目算力范围，请用 domain 核对")
        out[rid] = dict(reg, shared=WP.DOMAIN)
    return out


def _queue_regs(snap: dict, project: str, hid: str | None, pcfg: dict | None, who: U.Ident | None) -> Iterator[dict]:
    if not hid or hid == WP.DOMAIN:
        yield from JT.reg_rows(snap, project)
        return
    aliases = _converted(project, hid, pcfg, who)
    if aliases and pcfg:
        yield dict(host=WP.DOMAIN, home=pcfg["worker_home"], queues=list(aliases.values()), converted=True)
    yield from snap.get("regs") or []


def _host_matches(reg_host: str, reg_q: dict, want_host: str, pcfg: dict | None,
                  dom_home: str | None = None, reg_home: str | None = None) -> bool:
    if reg_host == WP.DOMAIN or want_host == WP.DOMAIN:   # 域每个 worker_home 一份，一个项目只在一块盘上（_entry_target 定的 dom_home）：只认那块盘上的
        return reg_host == want_host and bool(dom_home) and str(reg_home or "").rstrip("/") == str(dom_home).rstrip("/")
    if reg_host == want_host:
        return True
    if pcfg is not None:
        pid = pcfg["id"]
        phid = pcfg["host_id"]
        if reg_host == phid or (pid == WP.POOL and reg_host == WP.POOL):
            return True
    elif WP.is_pool_id(want_host):
        pid = WP.pool_id_of(want_host)
        if pid and (reg_host == WP.pool_host_id(pid) or (pid == WP.POOL and reg_host == WP.POOL)):
            return True
    return False


if TYPE_CHECKING:
    @overload
    def _resolve_reg(who: U.Ident | None, project: str, hid: str, jobs: str, *,
                     root: str | None = None, snap: dict | None = None,
                     allow_missing: Literal[False] = False, allow_orphan: bool = False, fence_viewer: U.Ident | None = None, directory_account: str | None = None) -> dict: ...

    @overload
    def _resolve_reg(who: U.Ident | None, project: str, hid: str, jobs: str, *,
                     root: str | None = None, snap: dict | None = None,
                     allow_missing: bool, allow_orphan: bool = False, fence_viewer: U.Ident | None = None, directory_account: str | None = None) -> dict | None: ...


def _resolve_reg(who: U.Ident | None, project: str, hid: str, jobs: str, *,
                 root: str | None = None, snap: dict | None = None,
                 allow_missing: bool = False, allow_orphan: bool = False, fence_viewer: U.Ident | None = None, directory_account: str | None = None) -> dict | None:
    """定位已登记队列并核对项目归属、路径围栏与用户目录围栏。
    allow_missing=True 时仅当入口校验通过且快照 regs 中既无同项目也无他项目匹配时返回 None（供 --env-from 受控回退读盘复用）。
    allow_orphan=True 时允许对已移除算力池/非成员的本项目残留登记执行只读/收尾操作（queue log/rm/move --from）。"""
    if not project or not PJ.ID_RE.fullmatch(project):
        raise QueueError(400, "缺少或非法的项目 id")
    if not hid:
        raise QueueError(400, "缺少主机或算力池标识")
    if not jobs or not isinstance(jobs, str):
        raise QueueError(400, "缺少清单文件名 jobs")
    if root is not None:
        check_queue_path(root, jobs)
    elif "\x00" in jobs or "\r" in jobs or "\n" in jobs or WP.has_path_anchor(jobs) or ".." in WP.path_parts(jobs):
        raise QueueError(400, f"清单文件 jobs 路径无效：{jobs}")

    snap = snapshot() if snap is None else snap
    want_pool_entry = CF.is_entry(hid)
    if not want_pool_entry and (why := U.check_host_feature(hid, "queue", who=who, snap=snap)):
        raise QueueError(400, why)
    pcfg, dom_home = _entry_target(who, project, hid, root=root, jobs=jobs, snap=snap, allow_orphan=allow_orphan)
    if who is not None and not want_pool_entry:
        if who.role == "admin":
            try:
                U.need_host(who, hid)
                U.need_host_project(who, hid, project)
            except U.Denied as e:
                raise QueueError(e.code, e.msg) from e
        else:
            hc = next((h for h in CF.user_hosts() if str(h.get("id")) == str(hid)), None)
            if CF.is_other_private_host(hc, who):
                raise QueueError(403, f"主机 {hid} 是他人的个人私有主机，仅归机主本人独占使用")

    norm_j = WP.norm_path(jobs.strip())
    matches: list[tuple[bool, dict]] = []
    foreign: list[str] = []
    rows = _queue_regs(snap, project, hid, pcfg, fence_viewer or who)
    for x in rows:
        xh = str(x.get("host") or "")
        xhome = x.get("home") or None
        x_stale = bool(x.get("stale"))
        for q in x.get("queues") or []:
            qr, qj, qp = q.get("root"), q.get("jobs"), q.get("project")
            if not (qr and qj):
                continue
            if not x.get("converted") and not _host_matches(xh, q, hid, pcfg if want_pool_entry else None, dom_home, xhome):
                continue
            hit = WP.same_list(q, root, jobs) if root else (WP.norm_path(str(qj)) == norm_j)
            if not hit:
                continue
            if qp == project:
                matches.append((x_stale, {
                    **({"joint": q["joint"]} if "joint" in q else {}),
                    "host": xh, "root": str(qr), "jobs": str(qj), "project": project,
                    "pool": _reg_pool_id(xh, q), "home": xhome, "standalone": bool(x.get("standalone")),
                    "is_pool": bool(WP.is_shared_host(xh)),
                    "shared": q.get("shared") or None,   # 共享清单的登记（算力池或域，#581、#671 B4）：清单逐行由几台认领
                    "registered": True,
                }))
            elif qp:
                foreign.append(str(qp))

    if WP.is_pool_id(hid) and any(m.get("joint") for _, m in matches) and (len(matches) > 1 or foreign):
        raise QueueError(409, "旧池入口匹配不唯一，请用 domain 和 --root 指明清单")
    if not matches:
        if foreign:
            if who is not None and who.role != "admin":
                raise QueueError(403, f"清单 {jobs} 不属于你的项目 {project}")
            raise QueueError(409, f"清单 {jobs} 已登记在项目 {'、'.join(sorted(set(foreign)))} 名下，与指定项目 {project} 不符")
        if allow_missing:
            return None
        code = 403 if (who is not None and who.role != "admin") else 404
        raise QueueError(code, f"看板上未找到项目 {project} 在 {hid} 上的队列登记 {jobs}（请先 worker add 登记，或等下一轮采集。联合清单请用 domain）")

    # 同清单在池入口与某台主机上同时出现（登记刚搬、快照还没跟上）时优先取非池主机；同级冲突优先取非 stale 项（#853）
    uniq: dict[tuple[str, str], tuple[bool, dict]] = {}
    for m_stale, m in matches:
        k = (WP.path_key(m["root"]), WP.path_key(m["jobs"]))
        prev = uniq.get(k)
        if prev is None:
            uniq[k] = (m_stale, m)
        else:
            prev_stale, prev_m = prev
            prev_sh, new_sh = WP.is_shared_host(prev_m["host"]), WP.is_shared_host(m["host"])
            if (prev_sh and not new_sh) or (prev_sh == new_sh and prev_stale and not m_stale):
                uniq[k] = (m_stale, m)
    if len(uniq) > 1:
        dirs = "、".join(sorted({m["root"] for _, m in uniq.values()}))
        raise QueueError(400, f"匹配到多条同名清单 {jobs}（目录：{dirs}），请用 --root 明确指定目录")

    chosen = next(iter(uniq.values()))[1]
    if who is not None and not WP.is_shared_host(chosen["host"]):
        if who.role == "admin":
            try:
                U.need_host(who, chosen["host"])
                U.need_host_project(who, chosen["host"], project)
            except U.Denied as e:
                raise QueueError(e.code, e.msg) from e
        else:
            hc = next((h for h in CF.user_hosts() if str(h.get("id")) == str(chosen["host"])), None)
            if CF.is_other_private_host(hc, who):
                raise QueueError(403, f"主机 {chosen['host']} 是他人的个人私有主机，仅归机主本人独占使用")
    if directory_account and (foreign or chosen["host"] != hid or any(stale or row != chosen for stale, row in matches)):
        raise QueueError(409, "清单登记不唯一或已过期")
    _check_registered(fence_viewer or who, chosen, snap, pcfg, directory_account=directory_account)
    return chosen


def _check_registered(who: U.Ident | None, chosen: dict, snap: dict | None, pcfg: dict | None = None, *, directory_account: str | None = None) -> None:
    """已登记的读写、列表及环境来源共用同一检查，并把命中前缀交给实际操作的 worker。"""
    project = chosen["project"]
    nr, nj = check_queue_path(chosen["root"], chosen["jobs"])
    chosen["root"], chosen["jobs"] = nr, nj
    if "joint" in chosen:
        if chosen["host"] != WP.DOMAIN:
            raise QueueError(409, "无法核实联合登记")
        if who:
            U.need_project_read(who, project)
        fences = JT.read_fences(chosen)
        chosen["joint_id"] = chosen["joint"]["id"]
        chosen["joint_fences"] = fences
        if fences:
            chosen.update(user_fence=max(fences, key=len), user_fence_child=True)
        return
    if chosen.get("registered"):
        check_cross_project(nr, nj, project, snap, home=chosen["home"], host=chosen["host"], standalone=chosen.get("standalone", False))
    hid = WP.pool_host_id(chosen["pool"]) if chosen["pool"] else chosen["host"]
    eff_pool = pcfg or pool_for_target(hid, who=None if U.full_view(who) else who)
    fences: list[str] = []
    prefix, child = check_user_root_fence(who, nr, eff_pool, hid=chosen["host"], project=project, jobs=nj,
                                          home=chosen["home"], snap=snap, existing=True, directory_account=directory_account,
                                          require_child=bool(directory_account), fences=fences)
    if directory_account:
        if not fences:
            raise QueueError(403, "无法核实原主人目录")
        chosen["joint_fences"] = fences
    if prefix:
        chosen.update(user_fence=prefix, user_fence_child=child)


def _queue_path_spec(reg: dict) -> dict:
    return {k: reg[k] for k in ("root", "jobs", "user_fence", "user_fence_child", "joint_fences", "joint_id") if k in reg}


def _snap_running_names(snap: dict | None, root: str, jobs: str, *,
                        host: str | None = None, home: str | None = None,
                        standalone: bool = False) -> set[str]:
    """从全局快照中查该清单此刻正在运行的任务名集合（用于写前快速拦截），按主机或共享盘域隔离。"""
    reg_meta: dict[str, tuple[str | None, bool, bool]] = {}
    for x in (snap or {}).get("regs") or []:
        xh = str(x.get("host") or "")
        if xh:
            x_stale = bool(x.get("stale"))
            if xh in reg_meta and not reg_meta[xh][2] and x_stale:
                continue
            xhome = x.get("home")
            reg_meta[xh] = (xhome.rstrip("/") if isinstance(xhome, str) and xhome else None, bool(x.get("standalone")), x_stale)

    wh_norm = home.rstrip("/") if isinstance(home, str) and home else None
    pool_hosts: set[str] | None = None
    if host and (CF.is_entry(host)):
        pcfg = pool_for_target(host)
        pool_hosts = set(pcfg.get("hosts") or ()) if pcfg else set()
        pool_pid = WP.pool_id_of(host) if WP.is_pool_id(host) else (WP.DOMAIN if host == WP.DOMAIN else None)
        if pool_pid:
            # 复用 pool_running_hosts 并入退池成员机、同盘借用代领机与已删孤儿池仍在跑 shared==pool_pid 任务的宿主机（#902）
            pool_hosts.update(pool_running_hosts(None, pool_pid, snap))

    out: set[str] = set()
    for e in (snap or {}).get("hosts") or []:
        eh = str(e.get("id") or "")
        ehome_raw = e.get("home")
        ehome = ehome_raw.rstrip("/") if isinstance(ehome_raw, str) and ehome_raw else reg_meta.get(eh, (None, False))[0]
        e_sa = bool(e.get("standalone")) or reg_meta.get(eh, (None, False))[1]
        if standalone:
            if host and eh != str(host):
                continue
        elif wh_norm:
            if e_sa:
                continue
            if ehome and ehome != wh_norm:
                continue
            if not ehome and host and eh != str(host) and (pool_hosts is None or eh not in pool_hosts):
                continue
        elif host:
            if pool_hosts is not None:
                if eh not in pool_hosts:
                    continue
            elif eh != str(host):
                continue
        st = e.get("status") or {}
        for j in (st.get("running") or []) + (st.get("external") or []):
            if j.get("name") and WP.same_list({"root": j.get("root"), "jobs": j.get("queue")}, root, jobs):
                out.add(str(j["name"]))
    return out


def _peer_queues(src: dict, snap: dict | None) -> list[list[str]]:
    """收集与 src 处于同一文件系统域的其他已登记清单列表，供远端抽取或重排扫描同域磁盘依赖状态。"""
    src_host = str(src.get("host") or "")
    src_sa = bool(src.get("standalone"))
    src_home = cast(str, src.get("home")).rstrip("/") if isinstance(src.get("home"), str) and src.get("home") else None
    src_r, src_j = WP.norm_path(str(src["root"])), WP.norm_path(str(src["jobs"]))

    peer_queues: list[list[str]] = []
    seen_peers: set[tuple[str, str, str]] = set()
    for x in JT.reg_rows(snap):
        xh = str(x.get("host") or "")
        x_sa = bool(x.get("standalone"))
        home = x.get("home")
        xhome = home.rstrip("/") if isinstance(home, str) and home else None
        if src_sa:
            if xh != src_host:
                continue
        elif src_home:
            if x_sa or (xhome and xhome != src_home):
                continue
        elif xh != src_host:
            continue
        for q in x.get("queues") or []:
            qp, qr, qj = q.get("project"), q.get("root"), q.get("jobs")
            if not (qp and qr and qj):
                continue
            nr, nj = WP.norm_path(str(qr)), WP.norm_path(str(qj))
            if WP.path_key(nr) == WP.path_key(src_r) and WP.path_key(nj) == WP.path_key(src_j):
                continue
            k = (str(qp), nr, nj)
            if k not in seen_peers:
                seen_peers.add(k)
                peer_queues.append([str(qp), nr, nj])
    return peer_queues


def _dep_status_context(
    src: dict,
    snap: dict | None,
    *,
    projects: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict:
    """汇总项目级/跨项目依赖完成状态上下文（同域其他已登记清单 + 看板 waits.job_state 快照），
    供 --before 依赖护栏在跨清单/跨项目场景下与 worker.deps.Worker.dep_state 同口径判定。
    提供 projects 时仅按 (p, t) 复合索引查询目标项目 usage 与对应项目快照，避免全表扫描无关项目。"""
    peer_queues = _peer_queues(src, snap)

    proj_filter: list[str] | None = None
    if projects is not None:
        proj_filter = sorted({str(p) for p in projects if p})
        if not proj_filter:
            return {
                "peer_queues": peer_queues,
                "board_done": [],
                "board_failed": [],
                "board_pending": [],
                "board_priority": [],
            }

    # 复用看板唯一跨主机依赖聚合 waits.board_deps_snapshot（唯一实现表 #89/#97）汇总 done/failed/pending 任务
    board = WA.board_deps_snapshot(snap, projects=proj_filter)
    board_done: list[list[str]] = []
    board_failed: list[list[str]] = []
    board_pending: list[list[str]] = []
    board_jobs: list[list] = []
    for (pid, nm), item in sorted(board.get("jobs", {}).items()):
        st = item.get("st")
        if st == "done":
            board_done.append([pid, nm])
        elif st == "failed":
            board_failed.append([pid, nm])
        elif st == "pending":
            board_pending.append([pid, nm])
        if st in ("done", "failed", "pending"):
            board_jobs.append([pid, nm, dict(item)])
    return {
        "peer_queues": peer_queues,
        "board_done": board_done,
        "board_failed": board_failed,
        "board_pending": board_pending,
        "board_jobs": board_jobs,
        "board_t": float(board.get("t") or 0.0),
    }


def _run_remote(hid: str, home: str | None, op: str, spec: dict, *, ssh_fn: CF.SshRunner | None = None,
                who: U.Ident | None = None, snap: dict | None = None, priority: dict[str, int] | None = None,
                clock: Callable[[], float] = time.monotonic) -> dict:
    """只读列表和日志每组候选共用 20 秒，单台含补传至多 12 秒。"""
    deadline = clock() + 20.0 if op in ("queue_ls", "job_log") else None
    try:
        cands = W.via_candidates(hid, home, fallback_peers=True, who=who, snap=snap, priority=priority)
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    last_err = ""
    # 前一台连接断了（LinkTransportError）再换下一台：断在远端已执行之后的话，下一台看到的是做过之后的清单，
    # 它给的拒绝不能当成“明确没做”，带上 maybe 交给调用方按内容核（move_jobs 的 _apply）；报错文字照常，交互操作再补一句提醒
    def refused(code: int, msg: str) -> QueueError:
        if not last_err or deadline is not None:
            return QueueError(code, msg)
        return QueueError(code, f"{msg}（先前经 {last_err.split('：')[0]} 的那次连接中途断开，可能已经做成，请先核对清单）", maybe=True)
    if spec.get("maintenance"):
        cands = [h for h in cands if h["id"] == spec["maintenance"]["via"] and CP.supports(CP.host_caps(h), "maintenance_retry")[0]]
        if len(cands) != 1:
            raise QueueError(403, "代办机资格已变化")
    for cand in cands:
        lk = LK.SSHLink(cand, CP.host_caps(cand)) if ssh_fn is not None else LK.link_for(cand)
        try:
            timeout = 8.0 if spec.get("maintenance") else None
            if deadline is not None:
                timeout = min(12.0, deadline - clock())
                if timeout <= 0:
                    break
            return lk.op(op, spec, ssh_fn=ssh_fn, timeout=timeout, clock=clock)
        except (OSError, UnicodeError) as e:
            if op != "queue_retry":
                raise
            raise QueueError(502, "重跑回执读取失败，操作可能已生效，请先核对清单", maybe=True) from e
        except LK.LinkTransportError as e:
            # 重跑会消费失败标记。断连后第二台可能清掉刚产生的新失败。
            if op == "queue_retry":
                raise QueueError(502, f"{e.msg}，重跑结果不明，请先核对清单", maybe=True) from e
            last_err = e.msg
            continue
        except LK.LinkError as e:
            if e.maybe:
                raise QueueError(e.code, e.msg, maybe=True) from e
            raise refused(e.code, e.msg) from e
    if deadline is not None and clock() >= deadline:
        raise QueueError(504, "读取队列或日志超时（总计 20 秒），请稍后重试")
    raise QueueError(502, f"无法连接目标主机或代办主机：{last_err or hid}")


# ---------- 四个受控队列操作 ----------
def _read_queue_groups(who: U.Ident | None, project: str, found: list[dict], snap: dict | None, ssh_fn: CF.SshRunner | None) -> list[dict]:
    # 按共享域/主机分组批量读，减少 SSH 次数
    groups: dict[tuple[str, str], list[dict]] = {}
    for it in found:
        gkey = ("home", it["home"].rstrip("/")) if it["home"] and not it.get("standalone") else ("host", it["host"])
        groups.setdefault(gkey, []).append(it)

    joint_views = {}
    allowed_hosts = allowed_pools = None
    if any(it.get("joint") for it in found):
        allowed_hosts = U.access(who, snap).hosts if who and who.role != "admin" else None
        allowed_pools = set(PO.user_pools(who)) if who else None
        joint_views = JT.views(allowed_pools, lang=who.lang if who else "zh-CN")
    queues_out: list[dict] = []
    for _gk, items in groups.items():
        rep = items[0]
        res = _run_remote(rep["host"], rep["home"], "queue_ls",
                          {"items": [_queue_path_spec(it) for it in items]},
                          ssh_fn=ssh_fn, who=who)
        by_rj = {(r["root"], r["jobs"]): r for r in res.get("items") or []}
        for it in items:
            raw = by_rj.get((it["root"], it["jobs"])) or {}
            snap_run = _snap_running_names(
                snap, it["root"], it["jobs"],
                host=it["host"], home=it["home"], standalone=it.get("standalone", False),
            )
            rows = []
            counts = {"total": 0, "pending": 0, "running": 0, "done": 0, "failed": 0, "verify": 0}
            for row in raw.get("rows") or []:
                st = "running" if row["name"] in snap_run else row["status"]
                rows.append({"name": row["name"], "status": st, "line": row["line"],
                             **({"host": row["host"]} if st == "running" and row.get("host")
                                and (not it.get("joint") or allowed_hosts is None or row["host"] in allowed_hosts) else {})})
                if it.get("joint") and row.get("pending_start"):
                    rows[-1]["pending_start"] = True
                if (it.get("joint") and st == "running" and row.get("exec_pool")
                        and (allowed_pools is None or row["exec_pool"] in allowed_pools)):
                    rows[-1].update(exec_pool=row["exec_pool"], generation=row.get("generation"))
                counts["total"] += 1
                counts[st] = counts.get(st, 0) + 1
            queues_out.append({
                **joint_views.get(it.get("joint_id"), {}),
                "host": it["host"], "root": it["root"], "jobs": it["jobs"],
                "project": project, "pool": it["pool"], "par": raw.get("par", 1), "per_host": raw.get("per_host"),
                "error": raw.get("error"), "rows": rows, "counts": counts,
            })
    return queues_out


def _call_colab_pool(fn, *args, **kwargs):
    from . import colabpool as CLP
    try:
        return fn(*args, **kwargs)
    except CLP.ColabPoolError as e:
        raise QueueError(e.code, e.msg) from e
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e


def _format_ls_queues(project: str, queues_out: list[dict], *, show_all: bool = False, full: bool = False, lang: str = "zh-CN") -> dict:
    lines_out = []
    if not queues_out:
        lines_out.append(f"项目 {project} 当前没有匹配的已登记队列")
    else:
        for q in queues_out:
            tag = f" [{q['pool']}]" if q.get("backend") == "colab_pool" else (f" [pool:{q['pool']}]" if q.get("pool") else "")
            if q.get("joint"):
                tag = " " + i18n.t("cli.joint_label", lang) + " " + ",".join(q["pools"]) + f" par={q['par']}"
                if q.get("joint_hint"):
                    lines_out.append(q["joint_hint"])
            if q.get("per_host"):
                tag += ("" if q.get("joint") else f" par={q['par']}") + f" per_host={q['per_host']}"
            c = q["counts"]
            vtxt = f" / 待核验 {c['verify']}" if c.get("verify") else ""
            done = f"完成 {c['done']}" if show_all or not c["done"] else f"已完成 {c['done']} 条（加 --all 查看全部）"
            if q.get("joint"):
                lines_out.append(f"[{q['host']}{tag}] {q['root']}/{q['jobs']}  " + i18n.t("cli.joint_counts", lang, **c))
            else:
                lines_out.append(f"[{q['host']}{tag}] {q['root']}/{q['jobs']}（共 {c['total']}：待跑 {c['pending']} / 在跑 {c['running']} / {done} / 失败 {c['failed']}{vtxt}）")
            if q.get("gpu"):
                lines_out.append(f"  默认 gpu={q['gpu']}")
            if q.get("error"):
                lines_out.append(f"  ! {q['error']}")
            for r in q["rows"]:
                if r["status"] == "done" and not show_all:
                    continue
                at = f"@{r['host']}" if r.get("host") and (WP.is_shared_host(q["host"]) or q.get("backend") == "colab_pool") else ""
                line = r["line"] if full else clip_line(r["line"], 160)
                status = i18n.t("cli.joint_pending_start", lang) if r.get("pending_start") else r["status"]
                lines_out.append(f"  [{status}{at}] {line}")
    return {"ok": True, "project": project, "queues": queues_out, "out": "\n".join(lines_out) + "\n"}


def ls_queues(who: U.Ident | None, project: str, *, host: str | None = None, jobs: str | None = None,
              root: str | None = None, snap: dict | None = None, ssh_fn: CF.SshRunner | None = None,
              show_all: bool = False, full: bool = False) -> dict:
    """列出项目已登记队列及任务行状态（按共享域合并单条 SSH 读取；支持 Colab 池 SQLite 队列 0 VM 列出）。"""
    from . import colabpool as CLP
    if not project or not PJ.ID_RE.fullmatch(project):
        raise QueueError(400, "缺少或非法的项目 id")
    fence_viewer = who
    if U.full_view(who):
        who = None  # 排障跳过使用权筛选，目录围栏仍按真实身份与登记归属核对。
    if host and CLP.is_colab_pool_entry(host):
        cp_pool, cp_jobs = _call_colab_pool(CLP.split_colab_target, host)
        if jobs and cp_jobs and WP.norm_path(jobs.strip()) != WP.norm_path(cp_jobs.strip()):
            raise QueueError(400, f"目标清单冲突：{host} 与 --jobs {jobs} 不一致")
        cp_queues = _call_colab_pool(CLP.queue_ls, who, project, pool_id=cp_pool, jobs=jobs or cp_jobs, root=root)
        return _format_ls_queues(project, cp_queues, show_all=show_all, full=full)
    if root is not None and jobs is not None:
        check_queue_path(root, jobs)
    elif root is not None:
        if "\x00" in root or "\r" in root or "\n" in root or not WP.is_abs_path(root) or ".." in WP.path_parts(root):
            raise QueueError(400, f"清单目录 root 无效：{root}")
    elif jobs is not None:
        if "\x00" in jobs or "\r" in jobs or "\n" in jobs or WP.has_path_anchor(jobs) or ".." in WP.path_parts(jobs):
            raise QueueError(400, f"清单文件 jobs 无效：{jobs}")

    snap = snapshot() if snap is None else snap
    want_pool = bool(host and (CF.is_entry(host)))
    pcfg, dom_home = _entry_target(who, project, host, root=root, jobs=jobs, snap=snap, allow_orphan=True) if host else (None, None)
    if who is not None and host and not want_pool:
        if who.role == "admin":
            try:
                U.need_host(who, host)
                U.need_host_project(who, host, project)
            except U.Denied as e:
                raise QueueError(e.code, e.msg) from e
        else:
            hc = next((h for h in CF.user_hosts() if str(h.get("id")) == str(host)), None)
            if CF.is_other_private_host(hc, who):
                raise QueueError(403, f"主机 {host} 是他人的个人私有主机，仅归机主本人独占使用")

    norm_j = WP.norm_path(jobs.strip()) if jobs else None
    norm_r = WP.norm_path(root.strip()) if root else None
    cfg_by_id = {str(h.get("id")): h for h in CF.user_hosts() if h.get("id")} if who is not None else {}
    adm_projs = U.admin_projects(who) if (who is not None and who.role == "admin") else None
    blocked_personal = False
    found_by_key: dict[tuple[str, str, str], tuple[bool, dict]] = {}
    rows = _queue_regs(snap, project, host, pcfg, fence_viewer)
    for x in rows:
        xh = str(x.get("host") or "")
        xhome = x.get("home") or None
        x_stale = bool(x.get("stale"))
        for q in x.get("queues") or []:
            if q.get("project") != project:
                continue
            qr, qj = q.get("root"), q.get("jobs")
            if not (qr and qj):
                continue
            if host and not x.get("converted") and not _host_matches(xh, q, host, pcfg if want_pool else None, dom_home, xhome):
                continue
            if who is not None and not U.may_host(who, xh):
                qp = _reg_pool_id(xh, q)
                if who.role == "admin" or not (qp and (PO.member(who, qp) or (WP.is_pool_id(xh) and U.can_write_project(who, project)))):
                    continue
            if adm_projs is not None and not WP.is_shared_host(xh) and not U.can_host_project(who, cfg_by_id.get(xh), project, own_projs=adm_projs):
                blocked_personal = True
                continue
            if norm_r and norm_j:
                if not WP.same_list(q, norm_r, norm_j):
                    continue
            elif norm_r:
                if WP.path_key(str(qr)) != WP.path_key(norm_r):
                    continue
            elif norm_j:
                if WP.norm_path(str(qj)) != norm_j:
                    continue
            nr_q, nj_q = WP.norm_path(str(qr)), WP.norm_path(str(qj))
            fk = (CF.reg_key(xh, xhome), WP.path_key(nr_q), WP.path_key(nj_q))
            prev_it = found_by_key.get(fk)
            if prev_it is None or (prev_it[0] and not x_stale):
                found_by_key[fk] = (x_stale, {
                    "host": xh, "root": nr_q, "jobs": nj_q,
                    **({"joint": q["joint"]} if "joint" in q else {}),
                    "project": project, "pool": _reg_pool_id(xh, q), "home": xhome,
                    "standalone": bool(x.get("standalone")),
                })
    found = [it for _, it in found_by_key.values()]
    if host and WP.is_pool_id(host) and jobs and any(m.get("joint") for m in found) and len(found) > 1:
        raise QueueError(409, "旧池入口匹配不唯一，请用 domain 和 --root 指明清单")
    if (host and host.startswith(WP.POOL_PREFIX) and jobs and not found and JT.index_file().exists()
            and (not who or U.can_write_project(who, project))):
        if any(WP.same_list(r, root, jobs) if root else WP.norm_path(r["jobs"]) == norm_j
               for disk in JT._index().values() for r in JT._committed(disk, project)):
            raise QueueError(403, "该池不能定位这份联合清单，请用 domain 核对")
    if blocked_personal and not found:
        raise QueueError(403, "在他人共享的个人主机上只能操作你自己名下的项目")

    for reg in found:
        _check_registered(fence_viewer, reg, snap)
    queues_out = _read_queue_groups(who, project, found, snap, ssh_fn)
    if not host:
        queues_out.extend(_call_colab_pool(CLP.queue_ls, who, project, jobs=jobs, root=root))
    return _format_ls_queues(project, queues_out, show_all=show_all, full=full, lang=fence_viewer.lang if fence_viewer else "zh-CN")


def _task_lease_warnings(target: dict, items: list[dict], snap: dict, t: float) -> list[dict]:
    from . import fleetops as FO, renew as R
    windows = FO.task_lease_windows(snap, t)
    if not windows:
        return []
    hosts = {e["id"]: e for e in snap["hosts"]}
    shared = target.get("shared") or target.get("pool")
    ids = PO.shared_consumers(shared, target["project"], hosts, regs=snap.get("regs")) if shared else [target["host"]]
    groups: dict[str, list[dict]] = {}
    for item in items:
        job = item["job"]
        if WP.is_hold(item["name"]) or not job.get("est_min"):
            continue
        candidates = R.task_candidates(ids, hosts, windows, job.get("ngpu")) if shared else [windows.get(target["host"])]
        risk = R.task_lease_risk(candidates, t, job["est_min"])
        if risk:
            groups.setdefault(risk["kind"], []).append({"name": item["name"], **risk})
    return [{"kind": kind, "count": len(rows), "tasks": rows,
             "message": R.task_lease_message([row["name"] for row in rows], rows[0])}
            for kind, rows in groups.items()]


def execution_hosts(project: str, target: dict, snap: dict, pm: dict) -> dict:
    hid = target["host"]
    src = target.get("shared") or WP.source_of(hid)
    entries = {e["id"]: e for e in snap.get("hosts") or ()}
    if src == WP.DOMAIN:
        if target.get("joint"):
            hosts = {h: g["pool"] for (_, h), grants in JT.projections().items() for g in grants
                     if g["joint"] == target["joint"]["id"] and g["project"] == project}
        else:
            hosts = {h["id"]: (CF.host_pool(h["id"], pm) or {}).get("id")
                     for h in PO.domain_hosts(project, home=target.get("home"))}
    elif src:
        hosts = {h: src for h in pm.get(src, {}).get("active_hosts", ())}
        hosts.update({h: src for h in PO.shared_consumers(src, project, entries, pool_map=pm, regs=snap.get("regs"))})
    else:
        hosts = {hid: (CF.host_pool(hid, pm) or {}).get("id")}
    return hosts


def per_host_ready(project: str, target: dict, snap: dict) -> bool:
    pm = CF.pools()
    src = target.get("shared") or WP.source_of(target["host"])
    if src in pm:
        # 首次登记时也要核对能代领该项目的借用机。
        reg = dict(host=pm[src]["host_id"], queues=[dict(shared=src, project=project)])
        snap = dict(snap, regs=[reg])
    hosts = execution_hosts(project, target, snap, pm)
    if target.get("joint"):
        elig = PO.joint_eligibility(project, target["joint"]["pools"], home=target["home"], snap=snap)
        hosts.update(elig["hosts"])
    return bool(hosts) and set(hosts) <= JT.per_host_workers(snap)


def job_limits(project: str, target: dict, snap: dict, items: list[dict] | None = None) -> dict:
    pm = CF.pools()
    scratch = any(it["job"].get("scratch") for it in items or ())
    limited = any(pc.get("max_job_min") for pc in pm.values())
    if items is not None and not (limited or scratch):
        return {}
    src = target.get("shared") or WP.source_of(target["host"])
    hosts = execution_hosts(project, target, snap, pm)
    entries = {e["id"]: e for e in snap.get("hosts") or ()}
    if not hosts and src and (limited or scratch):
        raise QueueError(409, "当前没有获授权的执行主机")
    guard = PO.scratch_guard(hosts, entries) if scratch or items is None else {}
    if scratch and guard:
        raise QueueError(409, WP.SCRATCH_UPGRADE)
    if not limited:
        return guard
    try:
        spec = PO.limit_context(project, hosts, pm, entries)

        if spec and items:
            from .worker import sched
            # 看板用量缺少采集时的共享盘标识。这里只核声明下限，实测由写入端在锁内读取同盘全部来源。
            for item in items:
                job = item["job"]
                minutes = job.get("est_min")
                if minutes and not WP.is_hold(item["name"]) and not sched.accepts_job(spec["job_limit"], job, minutes):
                    raise CF.ConfigError("任务没有同时满足硬件与单格时长上限的主机，请核实 est_min 或改投其他池")
        return {**spec, **guard}
    except CF.ConfigError as exc:
        raise QueueError(409, str(exc)) from exc


def add_jobs(who: U.Ident | None, project: str, host: str, jobs: str, lines: list[str], *,
             root: str | None = None, before: str | None = None, snap: dict | None = None, ssh_fn: CF.SshRunner | None = None) -> dict:
    """向已登记队列原子追加（或 --before 插前）任务行：语法/重名/成环全校验 + flock 原子替换 + 审计日志。"""
    from . import colabpool as CLP
    if host and CLP.is_colab_pool_entry(host):
        return _call_colab_pool(CLP.queue_add, who, project, host, jobs, lines, before=before, snap=snap)
    try:
        LS.need("修改队列清单")
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    if not isinstance(lines, list) or not lines:
        raise QueueError(400, "至少提供一条任务行")
    if len(lines) > MAX_BATCH_LINES:
        raise QueueError(400, f"单次最多追加 {MAX_BATCH_LINES} 条任务行")
    before_name = validate_job_name(before) if before else None

    snap = snapshot() if snap is None else snap
    target = _resolve_reg(who, project, host, jobs, root=root, snap=snap)
    parsed_items: list[dict] = []
    seen_names: set[str] = set()
    for ln in lines:
        it = validate_line(ln, is_pool=target["is_pool"])
        if it["name"] in seen_names:
            raise QueueError(409, f"本次提交内包含重名任务：{it['name']}")
        seen_names.add(it["name"])
        parsed_items.append(it)
    if before_name and before_name in seen_names:
        raise QueueError(400, f"插前目标 {before_name} 不能与本次新增任务同名")

    # 写前快速校验新行自身无自环/互环
    pre_cyc = check_local_cycle("\n".join(it["line"] for it in parsed_items), project)
    if pre_cyc:
        raise QueueError(400, f"新增任务之间存在依赖成环：{pre_cyc}")

    warnings = _task_lease_warnings(target, parsed_items, snap, now())
    res = _run_remote(target["host"], target["home"], "queue_add", {
        **job_limits(project, target, snap, parsed_items),
        **_queue_path_spec(target), "project": project,
        "items": [{"name": it["name"], "line": it["line"]} for it in parsed_items],
        "before": before_name,
    }, ssh_fn=ssh_fn, who=who)

    added = res.get("added") or [it["name"] for it in parsed_items]
    actor = who.name if who else "system"
    pos = f"（插在 {before_name} 前）" if before_name else ""
    msg = f"{actor} 向 {target['host']} 的 {target['jobs']} 追加 {len(added)} 条任务{pos}：{'、'.join(added[:5])}" + (f" 等 {len(added)} 条" if len(added) > 5 else "")
    log_events([{
        "kind": "queue_edit", "host": target["host"], "project": project,
        "action": "add", "actor": actor, "queue": f"{target['root']}/{target['jobs']}",
        "jobs": added, "msg": msg,
    }])
    return {
        "ok": True, "host": target["host"], "root": target["root"], "jobs": target["jobs"],
        **({"warnings": warnings} if warnings else {}),
        "project": project, "added": added, "before": before_name, "total": res.get("total"),
        "out": f"[labmon] {msg}\n",
    }


def _force_queue_args(target: dict, force: bool) -> dict:
    if not force:
        return {}
    if not target.get("shared"):
        raise QueueError(409, f"--force 只用于算力池共享清单里所在主机失联或已归还的行；{target['jobs']} 不是共享清单")
    return {"force": True, "alive": sorted(PO.live_hosts())}


def _forced_details(forced: list[dict]) -> str:
    return "、".join(
        f"{f.get('name')}（{f.get('host') or '?'}，{f.get('attempt') or '旧行'}"
        + (f"，留下退出码 {f['rc']}" if f.get("rc") else "") + "）"
        for f in forced
    )


def rm_jobs(who: U.Ident | None, project: str, host: str, jobs: str, job_names: list[str], *,
            job_id: int | None = None, cascade_after: bool = False, dry_run: bool = False, force: bool = False,
            root: str | None = None, snap: dict | None = None, ssh_fn: CF.SshRunner | None = None) -> dict:
    """在清单锁内移除任务，可级联、预览或作废共享清单的失联认领。"""
    from . import colabpool as CLP
    if host and CLP.is_colab_pool_entry(host):
        return _call_colab_pool(
            CLP.queue_rm, who, project, host, jobs, job_names,
            job_id=job_id, cascade_after=cascade_after, dry_run=dry_run, force=force,
        )
    if not dry_run:
        try:
            LS.need("修改队列清单")
        except CF.ConfigError as e:
            raise QueueError(409, str(e)) from e
    if not isinstance(job_names, list) or not job_names:
        raise QueueError(400, "至少指定一个要移除的任务名")
    if len(job_names) > MAX_BATCH_LINES:
        raise QueueError(400, f"单次最多移除 {MAX_BATCH_LINES} 条任务")
    clean_names = list(dict.fromkeys(validate_job_name(n) for n in job_names))

    snap = snapshot() if snap is None else snap
    target = _resolve_reg(who, project, host, jobs, root=root, snap=snap, allow_orphan=True)
    force_args = _force_queue_args(target, force)
    if not force:
        snap_run = _snap_running_names(
            snap, target["root"], target["jobs"],
            host=target["host"], home=target["home"], standalone=target.get("standalone", False),
        )
        busy = [n for n in clean_names if n in snap_run]
        if busy:
            raise QueueError(409, f"任务正在运行中，禁止删除：{'、'.join(busy)}")

    res = _run_remote(target["host"], target["home"], "queue_rm", {
        **_queue_path_spec(target), "project": project,
        "names": clean_names,
        **({"shared": True} if target.get("shared") else {}),
        **({"cascade_after": True} if cascade_after else {}),
        **({"dry_run": True} if dry_run else {}),
        **force_args,
    }, ssh_fn=ssh_fn, who=who)
    if dry_run and res.get("dry_run") is not True:
        raise QueueError(502, "远端未确认 --dry-run 预览模式，请先升级远端 worker 包后重试")

    removed = list(res.get("removed") or clean_names)
    cascaded = list(res.get("cascaded") or [])
    cleaned_marks = list(res.get("cleaned_marks") or [])
    forced = [f for f in res.get("forced") or [] if isinstance(f, dict)]
    actor = who.name if who else "system"
    extra = []
    if cascaded:
        extra.append(f"含级联展开 {len(cascaded)} 条：{'、'.join(cascaded[:5])}" + (f" 等 {len(cascaded)} 条" if len(cascaded) > 5 else ""))
    if cleaned_marks:
        extra.append(f"{'将清理' if dry_run else '已清理'} {len(cleaned_marks)} 个状态标记：{'、'.join(cleaned_marks[:5])}" + (f" 等 {len(cleaned_marks)} 个" if len(cleaned_marks) > 5 else ""))
    if forced:
        action = "将强制作废认领并移除" if dry_run else "已强制作废认领并移除"
        extra.append(f"{action}：{_forced_details(forced)}")
    tail = f"（{'；'.join(extra)}）" if extra else ""
    if dry_run:
        msg = (f"[dry-run] 将从 {target['host']} 的 {target['jobs']} 移除 {len(removed)} 条任务："
               f"{'、'.join(removed[:5])}" + (f" 等 {len(removed)} 条" if len(removed) > 5 else "")
               + f"{tail}；未做实际改动")
    else:
        msg = (f"{actor} 从 {target['host']} 的 {target['jobs']} 移除 {len(removed)} 条任务："
               f"{'、'.join(removed[:5])}" + (f" 等 {len(removed)} 条" if len(removed) > 5 else "") + tail)
        log_events([{
            "kind": "queue_edit", "host": target["host"], "project": project,
            "action": "rm_force" if forced else "rm", "actor": actor, "queue": f"{target['root']}/{target['jobs']}",
            "jobs": removed, "msg": msg,
            **({"forced": forced} if forced else {}),
            **({"cascaded": cascaded} if cascaded else {}),
            **({"cleaned_marks": cleaned_marks} if cleaned_marks else {}),
        }])
    return {
        "ok": True, "dry_run": bool(dry_run),
        "host": target["host"], "root": target["root"], "jobs": target["jobs"],
        "project": project, "removed": removed, "cascaded": cascaded,
        "cleaned_marks": cleaned_marks, "forced": forced, "remaining": res.get("remaining"),
        "out": f"[labmon] {msg}\n",
    }


def retry_registered(who: U.Ident | None, project: str, target: dict, clean_names: list[str], snap: dict, *,
                     force: bool = False, all_failed: bool = False, ssh_fn: CF.SshRunner | None = None,
                     maintenance: dict | None = None) -> dict:
    """普通重跑和已确认的代操作共用在跑检查、路径和远端写入。"""
    force_args = _force_queue_args(target, force)
    if clean_names and not force:              # --force 收回的行在失联主机的旧状态里还显示在跑：只按远端锁内的 current 与 live_hosts 判
        snap_run = _snap_running_names(
            snap, target["root"], target["jobs"],
            host=target["host"], home=target["home"], standalone=target.get("standalone", False),
        )
        busy = [n for n in clean_names if n in snap_run]
        if busy:
            raise QueueError(409, f"任务正在运行中，禁止重跑：{'、'.join(busy)}")

    return _run_remote(target["host"], target["home"], "queue_retry", {
        **job_limits(project, target, snap),
        **_queue_path_spec(target), "project": project,
        "names": clean_names, "all_failed": bool(all_failed),
        **({"shared": True} if target.get("shared") else {}),
        **force_args, **({"maintenance": maintenance} if maintenance else {}),
    }, ssh_fn=ssh_fn, who=who)


def retry_jobs(who: U.Ident | None, project: str, host: str, jobs: str,
               job_names: list[str] | None = None, *, all_failed: bool = False, force: bool = False,
               root: str | None = None, snap: dict | None = None, ssh_fn: CF.SshRunner | None = None) -> dict:
    """受控重跑已登记队列中的失败任务（#409）：
    - 在远端清单 flock 内校验任务在清单中、未运行、未 .done 且存在 .failed 或待核验 .verify（all_failed=True 时只扫全表 .failed）；
    - force=True 只配具体任务名。联合清单仅允许人工确认进程已退出的未决启动，普通共享清单限主机失联满 POOL_DOWN_S 或已归还的认领行，
      在锁内删掉它在 current 里那一行收回重排，旧 owner 回来时核不到自己的行、结果作废（attempt 隔离），另记 retry_force 审计；
    - 复用 worker.ops.check_cycle 复核恢复待跑后的依赖无环；
    - 预留代次并唤醒，原子移走 .failed、清理 .verify 及旧 .rc，退出时再次唤醒，成功后记审计。"""
    try:
        LS.need("修改队列清单")
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    has_names = bool(job_names)
    if all_failed and has_names:
        raise QueueError(400, "不能同时指定任务名与 --all-failed")
    if force and all_failed:
        raise QueueError(400, "--force 只能和具体任务名一起用")
    clean_names: list[str] = []
    if not all_failed:
        if not isinstance(job_names, list) or not job_names:
            raise QueueError(400, "至少指定一个要重跑的任务名，或使用 --all-failed")
        if len(job_names) > MAX_BATCH_LINES:
            raise QueueError(400, f"单次最多重跑 {MAX_BATCH_LINES} 条任务")
        clean_names = list(dict.fromkeys(validate_job_name(n) for n in job_names))

    from . import colabpool as CLP
    if host and CLP.is_colab_pool_entry(host):
        return _call_colab_pool(
            CLP.queue_retry, who, project, host, jobs,
            job_names=clean_names or None, all_failed=all_failed, force=force,
        )
    if host and not CF.is_entry(host) and (why := U.check_host_feature(host, "job_retry", who=who, snap=snap)):
        raise QueueError(400, why)

    snap = snapshot() if snap is None else snap
    target = _resolve_reg(who, project, host, jobs, root=root, snap=snap)
    res = retry_registered(who, project, target, clean_names, snap, force=force, all_failed=all_failed, ssh_fn=ssh_fn)
    retried = res["retried"]
    forced = res.get("forced", [])
    actor = who.name if who else "system"
    if not retried:
        msg = f"{target['host']} 的 {target['jobs']} 当前没有可重跑的失败任务"
        return {
            "ok": True, "host": target["host"], "root": target["root"], "jobs": target["jobs"],
            "project": project, "retried": [], "all_failed": bool(all_failed),
            "out": f"[labmon] {msg}\n",
        }
    msg = (f"{actor} 重跑 {target['host']} 的 {target['jobs']} 中 {len(retried)} 条失败任务：{'、'.join(retried[:5])}"
           + (f" 等 {len(retried)} 条" if len(retried) > 5 else ""))
    if forced:                                 # 收回的认领行另写清楚从哪台、第几次认领收回，那台留没留下退出码
        msg += ("；已人工确认旧进程退出，收回未决启动：" if target.get("joint_id") else "；其中收回失联主机上的认领行：") + _forced_details(forced)
    audit = retry_audit(log_events, {
        "kind": "queue_edit", "host": target["host"], "project": project,
        "action": "retry_force" if forced else "retry", "actor": actor, "queue": f"{target['root']}/{target['jobs']}",
        "jobs": retried, "msg": msg, **({"forced": forced} if forced else {}),
    })
    return {
        **audit, "ok": True, "host": target["host"], "root": target["root"], "jobs": target["jobs"],
        **{k: res[k] for k in ("state_dir", "previous_mtimes") if k in res},
        "project": project, "retried": retried, "retry_seq": res["retry_seq"], "state_id": res["state_id"], "initial_ids": res.get("initial_ids", {}), "all_failed": bool(all_failed), "forced": forced,
        "out": f"[labmon] {msg}\n",
    }


def _reorder_jobs(who: U.Ident | None, project: str, src: dict, dst: dict, clean_names: list[str],
                  before_name: str | None, snap: dict | None, ssh_fn: CF.SshRunner | None) -> dict:
    if before_name and before_name in clean_names:
        raise QueueError(400, f"插前目标 {before_name} 不能与被重排任务同名")
    snap_run = _snap_running_names(
        snap, src["root"], src["jobs"],
        host=src["host"], home=src["home"], standalone=src.get("standalone", False),
    )
    busy = [n for n in clean_names if n in snap_run]
    if busy:
        raise QueueError(409, f"任务正在运行中，禁止重排：{'、'.join(busy)}")
    if before_name and before_name in snap_run:
        raise QueueError(409, f"任务 {before_name} 已在运行，不能插在它前面")

    dep_ctx = _dep_status_context(src, snap) if before_name else {}
    res = _run_remote(src["host"], src["home"], "queue_reorder", {
        **_queue_path_spec(src), "project": project,
        "names": clean_names, "before": before_name,
        **dep_ctx,
    }, ssh_fn=ssh_fn, who=who)
    changed = bool(res.get("changed"))
    actor = who.name if who else "system"
    pos = f"插到 {before_name} 前" if before_name else "移至清单末尾"
    summary = "、".join(clean_names[:5]) + (f" 等 {len(clean_names)} 条" if len(clean_names) > 5 else "")
    if changed:
        msg = f"{actor} 重排 {src['host']}:{src['jobs']} 的 {len(clean_names)} 条任务（{pos}）：{summary}"
        log_events([{
            "kind": "queue_edit", "host": src["host"], "project": project,
            "action": "reorder", "actor": actor,
            "queue": f"{src['root']}/{src['jobs']}",
            "jobs": clean_names, "before": before_name, "msg": msg,
        }])
    else:
        msg = f"{src['host']}:{src['jobs']} 任务顺序无变化（{pos}）：{summary}"
    return {
        "ok": True, "project": project,
        "from": {"host": src["host"], "root": src["root"], "jobs": src["jobs"]},
        "to": {"host": dst["host"], "root": dst["root"], "jobs": dst["jobs"]},
        "moved": clean_names, "before": before_name,
        "reordered": True, "changed": changed,
        "out": f"[labmon] {msg}\n",
    }


class _QueueMove:
    """一次跨清单挪行。预检、幂等核对和回滚都使用同一批源清单原行。"""

    def __init__(self, who: U.Ident | None, project: str, src: dict, dst: dict, clean_names: list[str],
                 before_name: str | None, ssh_fn: CF.SshRunner | None) -> None:
        self.who = who
        self.project = project
        self.src = src
        self.dst = dst
        self.clean_names = clean_names
        self.before_name = before_name
        self.ssh_fn = ssh_fn

    def _preflight(self, snap: dict | None) -> list[dict]:
        snap_run = _snap_running_names(
            snap, self.src["root"], self.src["jobs"],
            host=self.src["host"], home=self.src["home"], standalone=self.src.get("standalone", False),
        )
        busy = [n for n in self.clean_names if n in snap_run]
        if busy:
            raise QueueError(409, f"源任务正在运行中，禁止挪行：{'、'.join(busy)}")

        peer_queues = _peer_queues(self.src, snap) if self.before_name else None

        # 步骤 1：在源清单锁内预检并抽取原行（只读）。算力池共享清单（#581）的源在校验都过了之后，再进同一把锁剪掉（步骤 1b）：
        # 池内各台随时在这把锁里认领，先写目标再删源的话，中间被认领的行会两边都跑
        self.cut = bool(self.src.get("shared"))
        self.ext_spec = {
            **_queue_path_spec(self.src), "names": self.clean_names, "project": self.project,
            **({"peer_queues": peer_queues} if peer_queues is not None else {}),
        }
        self.ext = _run_remote(self.src["host"], self.src["home"], "queue_extract", self.ext_spec, ssh_fn=self.ssh_fn, who=self.who)
        self.raw_lines = self.ext.get("lines") or []
        d_done = {(x[0], x[1]) for x in (self.ext.get("disk_done") or ())}
        d_failed = {(x[0], x[1]) for x in (self.ext.get("disk_failed") or ())}
        d_pending = {(x[0], x[1]) for x in (self.ext.get("disk_pending") or ())}

        self.actor = self.who.name if self.who else "system"
        self.where_src, self.where_dst = f"{self.src['host']}:{self.src['jobs']}", f"{self.dst['host']}:{self.dst['jobs']}"
        self.want = {n: (ln or "").strip() for n, ln in zip(self.clean_names, self.raw_lines)}   # 挪的每一行按内容认：名称 + 整行

        parsed_items: list[dict] = []
        for ln in self.raw_lines:
            parsed_items.append(validate_line(ln, is_pool=self.dst["is_pool"]))

        # 复用 #291 口径：若指定了 before 且被迁行自身带未完成 after=/afterany= 依赖，禁止插前
        if self.before_name:
            if self.before_name in self.clean_names:
                raise QueueError(400, f"插前目标 {self.before_name} 不能与被迁任务同名")
            item_deps = [(it["name"], WP.dep_keys(it["job"], self.project)) for it in parsed_items]
            dep_projs = {p for _, keys in item_deps for p, _, _ in keys}
            if dep_projs:
                dep_ctx = _dep_status_context(self.src, snap, projects=dep_projs)
                bjobs = {(x[0], x[1]): x[2] for x in (dep_ctx.get("board_jobs") or ())} or None
                dep_idx = WP.merge_dep_state(
                    dep_ctx.get("board_done"), dep_ctx.get("board_failed"), dep_ctx.get("board_pending"),
                    d_done, d_failed, d_pending,
                    board_jobs=bjobs,
                    board_t=float(dep_ctx.get("board_t") or 0.0),
                    local_marks=set(d_done) | set(d_failed),
                )
                dep_blocked = []
                for it_name, keys in item_deps:
                    for p, dn, anyok in keys:
                        st = dep_idx.get((p, dn))
                        satisfied = (st == "done") or (anyok and st == "failed")
                        if not satisfied:
                            dep_blocked.append(it_name)
                            break
                if dep_blocked:
                    raise QueueError(
                        400,
                        f"被迁任务 {'、'.join(dep_blocked)} 带有未完成的 after=/afterany= 依赖，禁止使用 --before 插到 {self.before_name} 前面（防止逆序阻塞或成环）",
                    )
        self._check_destination()
        return parsed_items

    def _check_destination(self) -> None:
        # 步骤 1a：只读预检目标清单，动源之前把目标会拒的先拒掉：清单在不在、同名行（整行一字不差且还没跑的算上次已挪过，
        # 写入时不重写；内容不同、在跑、已结束的拒绝）、插前锚点。成环等只有写入时才知道的，写入拒了共享清单源照样写回
        rows = self._rows(self.dst)
        if rows is None:
            raise QueueError(502, f"读不了目标清单 {self.where_dst}，没有挪：请确认清单存在、主机连得上后重试")
        clash = [n for n in self.clean_names if n in rows and rows[n] != (self.want[n], "pending")]
        if clash:
            raise QueueError(409, f"目标清单 {self.where_dst} 里已有同名任务（内容不同，或在跑、已结束），没有挪：{'、'.join(clash)}")
        if self.before_name and self.before_name not in rows:
            raise QueueError(404, f"找不到插前目标任务：{self.before_name}")
        if self.before_name and rows[self.before_name][1] != "pending":
            raise QueueError(409, f"任务 {self.before_name} 已在运行或已结束，不能插在它前面")

    def _rows(self, reg: dict) -> dict | None:
        """只读读一份清单：{任务: (整行, 状态)}；连不上、读不了 None。"""
        try:
            res = _run_remote(reg["host"], reg["home"], "queue_ls", {"items": [_queue_path_spec(reg)]},
                              ssh_fn=self.ssh_fn, who=self.who)
        except QueueError:
            return None
        it = (res.get("items") or [{}])[0]
        if it.get("error"):
            return None
        rows: dict = {}
        for r in it.get("rows") or []:
            rows.setdefault(r.get("name"), ((r.get("line") or "").strip(), r.get("status")))
        return rows

    def _seen(self, reg: dict, kind: str) -> str:
        """按内容只读核一份清单里这几行：写入（add）整行一字不差地都在算做成了、一行都没有（同名但内容不同的不是这次写的）算没做；
        删除（rm、剪）这几个名字都不在了算做成了、整行原样都还在算没做；其余（只有一部分、读不了）不知道。"""
        rows = self._rows(reg)
        if rows is None:
            return "unknown"
        ident = sum(1 for n, ln in self.want.items() if n in rows and rows[n][0] == ln)
        named = sum(1 for n in self.want if n in rows)
        if kind == "add":
            return "done" if ident == len(self.want) else "refused" if not ident else "unknown"
        return "done" if not named else "refused" if ident == len(self.want) else "unknown"

    def _apply(self, reg: dict, op: str, spec: dict, kind: str) -> tuple[str, QueueError | None, dict]:
        """挪行的一步写（剪源、写目标、写回源、删源）：done 做成了、refused 没做（远端明确拒了，或核过没做）、unknown 不知道。
        写入带 same_ok、删除带 expect，都按内容幂等；回包丢了（502）原样再发一次，再发还不成就按内容只读核一遍
        （旧版 Agent 不认这两个参数时，再发会报同名已在或找不到，靠这一遍不误判）；核不清就是不知道。"""
        def _call() -> dict:
            return _run_remote(reg["host"], reg["home"], op, spec, ssh_fn=self.ssh_fn, who=self.who)
        try:
            return "done", None, _call()
        except QueueError as e:
            if e.code != 502 and not e.maybe:     # maybe：先前一台连接断了才换到这台拒的，那次可能已做成，同回包丢了一样再发、按内容核
                return "refused", e, {}
        try:
            return "done", None, _call()
        except QueueError as e:
            return self._seen(reg, kind), e, {}

    def _unresolved(self, msg: str, code: int = 502) -> QueueError:
        """挪到一半、这几行在哪确定不了（或两边都有）：报错带原行，同时记一条队列改动记录（原行、源与目标清单），
        不看返回值的调用方也能从「记录」里找回。"""
        log_events([{
            "kind": "queue_edit", "hosts": sorted({self.src["host"], self.dst["host"]}), "project": self.project,
            "action": "move_unresolved", "actor": self.actor,
            "from_queue": f"{self.src['root']}/{self.src['jobs']}", "to_queue": f"{self.dst['root']}/{self.dst['jobs']}",
            "jobs": self.clean_names, "msg": f"挪行没收尾，要人核对（{self.where_src} → {self.where_dst}）：{msg}", "detail": "\n".join(self.raw_lines),
        }])
        return QueueError(code, msg)

    def _restore(self, why: str, maybe: bool = False) -> QueueError:
        """共享清单源已剪掉（maybe：剪的那一步结果确定不了）、后面一步失败：按预读的原行写回源清单，各回原位置（anchors）。
        写回按内容幂等：整行原样已在的不重写（没剪）；写不回也核不清就把原行写进报错并记录，绝不静默丢任务。"""
        anchors = self.ext.get("anchors") or {}
        st, e, res = self._apply(self.src, "queue_add", {
            **_queue_path_spec(self.src), "project": self.project, "restore": True, "same_ok": True,
            "items": [{"name": n, "line": ln, "before": anchors.get(n)} for n, ln in zip(self.clean_names, self.raw_lines)],
        }, "add")
        code = 502 if maybe else 409
        if st == "done":
            if res.get("added"):
                return QueueError(code, f"{why}；已把剪下的行写回源清单 {self.where_src}（各回原位置）")
            return QueueError(code, f"{why}；按整行核对过，这几行都在源清单 {self.where_src} 原处，没有挪")
        return self._unresolved(f"{why}；剪下的行写回源清单 {self.where_src} 时也出错（{e.msg if e else '结果确定不了'}）：请核对源清单，"
                                "没有这几行就按原位置补回：" + " | ".join(self.raw_lines))

    def _transfer(self, parsed_items: list[dict]) -> None:
        # _apply 仅在成功时可能没有异常，解包后需在失败分支显式收窄 e。
        # 步骤 1b：共享清单的源在清单锁内再核一遍（没被认领、没标完、没待核验，行文本还是预读的原样）后剪掉。
        # 远端明确拒了的没剪；回包丢了先原样再发、按内容核，还确定不了就按预读的原行写回（整行原样已在的不重写）
        if self.cut:
            st, e, _ = self._apply(self.src, "queue_extract", dict(self.ext_spec, cut=True, expect=self.raw_lines), "rm")
            if st == "refused" and cast(QueueError, e).code == 502:
                raise QueueError(502, f"从源清单剪下这几行时出错（{cast(QueueError, e).msg}）；按整行核对过，源清单没动，没有挪") from e
            if st == "refused":
                raise cast(QueueError, e)
            if st == "unknown":
                raise self._restore(f"从源清单剪下这几行时出错（{cast(QueueError, e).msg}）", maybe=True) from e

        # 步骤 2：写入目标清单（整份原子替换；按内容幂等，回包丢了原样再发、按内容核）。明确没写进去：共享清单源写回，别的源本来没动；
        # 确定不了：不写回也不删源，报错带原行并记录，免得同一行两边都能放行
        st, e, _ = self._apply(self.dst, "queue_add", {
            **_queue_path_spec(self.dst), **self.limit_spec, "project": self.project, "same_ok": True,
            "items": [{"name": it["name"], "line": it["line"]} for it in parsed_items],
            "before": self.before_name,
        }, "add")
        if st == "refused":
            if self.cut:
                raise self._restore(f"写入目标清单 {self.where_dst} 失败（{cast(QueueError, e).msg}）") from e
            raise cast(QueueError, e)
        if st == "unknown":
            raise self._unresolved(f"写入目标清单 {self.where_dst} 时回包丢了（{cast(QueueError, e).msg}），再发一次、按整行核对也确定不了写进去没有：" + (
                f"源清单 {self.where_src} 里这几行已剪下。请先核对目标清单：有这几行就不用管；没有就把它们补回源清单：" + " | ".join(self.raw_lines)
                if self.cut else "源清单没动。请先核对目标清单：有这几行就从源清单删掉它们（labmon queue rm），免得两边都跑；没有就重试")) from e

        # 步骤 3：从源清单删掉原样的这几行（共享清单源在步骤 1b 已剪掉）：只删整行一字不差的，已经不在的算删过；
        # 删不掉或确定不了就报错带原行并记录（任务已在目标清单，绝不静默两边都跑）
        if not self.cut:
            st, e, _ = self._apply(self.src, "queue_rm", {
                **_queue_path_spec(self.src), "names": self.clean_names, "expect": self.want,
            }, "rm")
            if st != "done":
                raise self._unresolved(
                    f"任务已写入目标清单 {self.where_dst}，但从源清单 {self.where_src} 移除{'失败' if st == 'refused' else '的结果确定不了'}（{cast(QueueError, e).msg}）；"
                    f"请检查两份清单并清理重复行（任务：{'、'.join(self.clean_names)}）",
                    cast(QueueError, e).code if st == "refused" and cast(QueueError, e).code < 500 else 502) from e

    def _run(self, snap: dict | None) -> dict:
        parsed_items = self._preflight(snap)
        self.limit_spec = job_limits(self.project, self.dst, snap or {}, parsed_items)
        if self.limit_spec:
            _run_remote(self.dst["host"], self.dst["home"], "queue_add", {
                **_queue_path_spec(self.dst), **self.limit_spec, "project": self.project, "preview": True,
                "same_ok": True, "before": self.before_name, "items": [{"name": it["name"], "line": it["line"]} for it in parsed_items],
            }, ssh_fn=self.ssh_fn, who=self.who)
        self._transfer(parsed_items)
        # 步骤 4：审计日志
        pos = f"（插在 {self.before_name} 前）" if self.before_name else ""
        msg = (f"{self.actor} 将 {len(self.clean_names)} 条任务从 {self.src['host']}:{self.src['jobs']} 挪到 {self.dst['host']}:{self.dst['jobs']}{pos}："
               f"{'、'.join(self.clean_names[:5])}" + (f" 等 {len(self.clean_names)} 条" if len(self.clean_names) > 5 else ""))
        log_events([{
            "kind": "queue_edit", "hosts": sorted({self.src["host"], self.dst["host"]}), "project": self.project,
            "action": "move", "actor": self.actor,
            "from_queue": f"{self.src['root']}/{self.src['jobs']}", "to_queue": f"{self.dst['root']}/{self.dst['jobs']}",
            "jobs": self.clean_names, "msg": msg,
        }])
        return {
            "ok": True, "project": self.project,
            "from": {"host": self.src["host"], "root": self.src["root"], "jobs": self.src["jobs"]},
            "to": {"host": self.dst["host"], "root": self.dst["root"], "jobs": self.dst["jobs"]},
            "moved": self.clean_names, "before": self.before_name,
            "out": f"[labmon] {msg}\n",
        }


def move_jobs(who: U.Ident | None, project: str, from_host: str, from_jobs: str, to_host: str, to_jobs: str,
              job_names: list[str], *, from_root: str | None = None, to_root: str | None = None,
              before: str | None = None, snap: dict | None = None, ssh_fn: CF.SshRunner | None = None) -> dict:
    """同项目跨清单安全挪行（如把被挡住的行挪进共享清单）与同清单内原子重排（#400）：
    - 当源/目标指向同一清单（或同共享盘文件）时，走单次远端 flock 原子重排（worker.ops queue_reorder）：
      核对未运行/未结束、--before 锚点与未完成依赖护栏、过 worker.ops.check_cycle（含 par_window_blocks）后原子落盘并记审计；
    - 跨清单时：
      1. 校验源/目标同项目归属、权限与路径围栏；
      2. 在源清单锁内预检并抽取原行，核对均未跑/未结束；若指定 before 且被迁行带未完 after=/afterany= 依赖则硬拒 400（复用 #291 口径）；
      3. 只读预检目标清单（在不在、同名行按名称 + 整行核对、插前锚点），算力池共享清单的源接着在锁内剪掉；
      4. 原子写入目标清单（校验重名与成环；共享清单源写不进去就按原位置写回）；
      5. 再从源清单删掉原样的这几行；
      每一步写都按内容幂等（写入 same_ok、删除 expect），回包丢了原样再发一次、再按内容核，确定不了就报错带原行并记一条 move_unresolved，绝不静默丢任务或两边都跑；
      6. 记录看板审计日志。"""
    from . import colabpool as CLP
    from_cp = bool(from_host and CLP.is_colab_pool_entry(from_host))
    to_cp = bool(to_host and CLP.is_colab_pool_entry(to_host))
    if from_cp != to_cp:
        raise QueueError(400, "不支持跨后端（文件队列与 Colab 池 SQLite 队列之间）移动任务，请在新目标重新添加并在原队列移除")
    if from_cp and to_cp:
        return _call_colab_pool(
            CLP.queue_move, who, project, from_host, from_jobs, to_host, to_jobs, job_names,
            before=before, snap=snapshot() if snap is None else snap,
        )
    try:
        LS.need("修改队列清单")
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    if not isinstance(job_names, list) or not job_names:
        raise QueueError(400, "至少指定一个要挪动的任务名")
    if len(job_names) > MAX_BATCH_LINES:
        raise QueueError(400, f"单次最多挪动 {MAX_BATCH_LINES} 条任务")
    clean_names = list(dict.fromkeys(validate_job_name(n) for n in job_names))
    before_name = validate_job_name(before) if before else None

    snap = snapshot() if snap is None else snap
    src = _resolve_reg(who, project, from_host, from_jobs, root=from_root, snap=snap, allow_orphan=True)
    dst = _resolve_reg(who, project, to_host, to_jobs, root=to_root, snap=snap)
    same_file = (
        (src["host"] == dst["host"] and WP.same_list(src, dst["root"], dst["jobs"]))
        or (
            not src.get("standalone") and not dst.get("standalone")
            and bool(src["home"] and dst["home"])
            and src["home"].rstrip("/") == dst["home"].rstrip("/")
            and WP.same_list(src, dst["root"], dst["jobs"])
        )
    )
    if same_file:
        return _reorder_jobs(who, project, src, dst, clean_names, before_name, snap, ssh_fn)
    return _QueueMove(who, project, src, dst, clean_names, before_name, ssh_fn)._run(snap)


def parse_queue_target(spec: str) -> tuple[str, str]:
    """解析 <host|pool|pool:<id>|colab:<owner>>:<jobs> 目标写法（queue move 的 --from/--to 与 queue new 的 --env-from 共用）。"""
    s = (spec or "").strip()
    if s.startswith("colab:"):
        parts = s.split(":", 2)
        if len(parts) == 3 and parts[1].strip() and parts[2].strip():
            return f"colab:{parts[1].strip()}", parts[2].strip()
        if len(parts) == 2 and parts[1].strip():
            raise ValueError(f"目标缺少清单文件名：{spec}（Colab 池应写为 colab:<账号名>:<清单文件名>，如 {spec}:jobs.txt）")
        raise ValueError(f"目标格式不对：{spec}（应为 <主机|pool|pool:<id>|colab:<账号名>>:<清单文件名>）")
    if s.startswith("pool:"):
        parts = s.split(":", 2)
        if len(parts) == 3 and parts[1] and parts[2]:
            return f"pool:{parts[1]}", parts[2]
        if len(parts) == 2 and parts[1]:
            p1 = parts[1].strip()
            try:
                pm = CF.pools()
            except CF.ConfigError:
                pm = {}
            if p1 in pm or (".txt" not in p1 and "/" not in p1):
                raise ValueError(f"目标缺少清单文件名：{spec}（命名池应写为 pool:<id>:<清单文件名>，如 {spec}:jobs.txt）")
            return "pool", p1
        raise ValueError(f"目标格式不对：{spec}（应为 <主机|pool|pool:<id>>:<清单文件名>）")
    host, sep, jobs = s.partition(":")
    if not sep or not host.strip() or not jobs.strip():
        raise ValueError(f"目标格式不对：{spec}（应为 <主机|pool|pool:<id>>:<清单文件名>）")
    return host.strip(), jobs.strip()


def set_par(who: U.Ident | None, project: str, host: str, jobs: str, par: str | float | None = None, *, per_host: int | None = None,
            root: str | None = None, snap: dict | None = None, ssh_fn: CF.SshRunner | None = None) -> dict:
    """原子更新已登记清单头部 `# labmon: par=N`（走同一套死锁/并行窗口校验 + flock 原子替换 + 审计）。"""
    from . import colabpool as CLP
    if host and CLP.is_colab_pool_entry(host):
        if per_host is not None:
            raise QueueError(400, "原生队列不支持 --per-host")
        return _call_colab_pool(CLP.queue_par, who, project, host, jobs, par)
    try:
        LS.need("修改队列清单")
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    if who and per_host is not None:
        U.need_project(who, project)
    changes = {}
    if par is not None:
        changes["par"] = validate_par(par)
    if per_host is not None:
        changes["per_host"] = validate_per_host(per_host)
    if not changes:
        raise QueueError(400, "请指定 par 或 per_host")
    snap = snapshot() if snap is None else snap
    target = _resolve_reg(who, project, host, jobs, root=root, snap=snap)
    with CF.HOSTS_LOCK if per_host is not None else nullcontext():
        if per_host and not per_host_ready(project, target, snap):
            raise QueueError(409, WP.PER_HOST_UPGRADE)
        res = _run_remote(target["host"], target["home"], "queue_par", {
            **_queue_path_spec(target), "project": project, **changes,
        }, ssh_fn=ssh_fn, who=who)
        if per_host is not None:
            if "per_host" not in res or res["per_host"] != (per_host or None):
                raise QueueError(409, WP.PER_HOST_UPGRADE)
            if target.get("joint"):
                JT.update_limit(target["home"], target["joint"]["id"], bool(per_host))
            else:
                _record_limit(target, res["per_host"])

    old_par = int(res.get("old_par") or 1)
    return record_par(who, project, target, old_par, res["par"], res.get("old_per_host"), res.get("per_host"))


def _record_limit(target: dict, limit: int | None) -> None:
    """热改后同步登记视图，避免下一轮资格下发仍按旧上限授权。"""
    path = ST.state_dir() / "snapshot.json"
    key = CF.reg_key(target["host"], target["home"])
    with ST._lock(path):
        disk = ST.load_json(path, {}) or {}
        for r in disk.get("regs") or ():
            if CF.reg_key(r["host"], r.get("home")) != key:
                continue
            for q in r.get("queues") or ():
                if q.get("project") == target["project"] and WP.same_list(q, target["root"], target["jobs"]):
                    q["per_host"] = limit
                    ST.save_json(path, disk)
                    return


def record_par(who: U.Ident | None, project: str, target: dict, old_par: int | None, par_val: int,
               old_per_host: int | None = None, per_host: int | None = None) -> dict:
    """登记回执丢失后无法还原旧并发数，审计只写已知值。"""
    actor = who.name if who else "system"
    msg = f"{actor} 将 {target['host']} 的 {target['jobs']} 并行数调整为 par={par_val}"
    if per_host or old_per_host:
        msg += f"，per_host={per_host or 0}"
    if old_par is not None:
        msg += f"（原 par={old_par}）"
    log_events([{
        "kind": "queue_edit", "host": target["host"], "project": project,
        "action": "par", "actor": actor, "queue": f"{target['root']}/{target['jobs']}",
        "old_par": old_par, "par": par_val, "old_per_host": old_per_host, "per_host": per_host, "msg": msg,
    }])
    return {
        "ok": True, "host": target["host"], "root": target["root"], "jobs": target["jobs"],
        "project": project, "old_par": old_par, "par": par_val, "old_per_host": old_per_host, "per_host": per_host,
        "out": f"[labmon] {msg}\n",
    }


def _resolve_queue_target(
    who: U.Ident | None,
    project: str,
    hid: str,
    *,
    snap: dict | None = None,
    for_write: bool = False,
    nj_raw: str = "",
    check_may_host: bool = False,
    submission: PO.Submission | None = None,
) -> dict:
    """解析并校验新建队列或未登记 --env-from 回退读盘的目标主机/池/域及其权限与围栏元数据（唯一实现，#887）。"""
    eligibility = submission.eligibility if submission else None
    want_pool = CF.is_entry(hid)
    if not want_pool and (why := U.check_host_feature(hid, "queue", who=who, snap=snap)):
        raise QueueError(400, why)
    hc: dict | None = None
    data_root: str | None = None
    host_data_root: str | None = None
    allow_outside = False
    non_owner_personal = False
    eff_pool: dict | None = None
    if hid == WP.DOMAIN:                     # 域（#671 B4）：登记在项目的域盘（pool.domain_home new：已有登记的那块盘，没有时按可用算力）下的 hosts/domain/shared
        if eligibility:
            target_home = eligibility["home"]
            eff_pool = max(eligibility["configs"], key=lambda pc: len(project_layout(
                eligibility["actor"], pool_cfg=pc).prefix or ""))
        else:
            _, target_home = _entry_target(who, project, hid, new=True, snap=snap)
        target_hid, standalone = WP.DOMAIN, False
    elif want_pool:
        try:
            pcfg = submission.configs[0] if submission else CF.resolve_pool(hid, who=who)
        except CF.ConfigError as e:
            raise QueueError(400, str(e)) from e
        if pcfg is None:
            if who is not None and who.role != "admin":
                raise QueueError(403, f"你没有使用算力池 {hid} 的权限或尚未配置可用算力池")
            raise QueueError(404, f"未配置算力池 {hid}")
        if who is not None and (for_write or who.role != "admin") and not PO.may_use_pool(who, pcfg):
            raise QueueError(403, f"你没有使用算力池 {hid} 的权限")
        if not pcfg.get("active_hosts"):
            raise QueueError(409, f"算力池「{cast(dict, pcfg)['label']}」（{cast(dict, pcfg)['host_id']}）目前没有在用主机")
        target_hid = pcfg["host_id"]
        target_home = pcfg.get("worker_home")
        standalone = False
        eff_pool = pcfg
    else:
        if for_write and (ep := PO.exclusive_pool(hid)):
            raise QueueError(
                400,
                f"主机 {hid} 属于独占共有算力池「{ep['label']}」（{ep['host_id']}），禁止直接新建登记到单台；"
                f"请改用：labmon queue new {ep['host_id']} {nj_raw} --project {project}",
            )
        if check_may_host and who is not None and who.role != "admin" and not U.may_host(who, hid):
            raise QueueError(403, f"你没有使用主机 {hid} 的权限")
        hc = next((h for h in CF.active_hosts() if str(h["id"]) == hid), None)
        if hc is None:
            from . import ephemeral as EP
            hc = EP.active_agent_host(hid)
        if hc is None:
            raw_h = next((h for h in CF.user_hosts() if str(h.get("id")) == hid), None)
            if raw_h is not None and CF.is_other_private_host(raw_h, who):
                holder = raw_h.get("member_holder") or CF.host_owner(raw_h) or "他人"
                raise QueueError(403, f"主机 {hid} 是 {holder} 的个人私有主机，不能给他人项目使用")
            raise QueueError(404, f"主机清单中没有在用主机 {hid}")
        if CF.is_other_private_host(hc, who):
            holder = hc.get("member_holder") or CF.host_owner(hc) or "他人"
            raise QueueError(403, f"主机 {hid} 是 {holder} 的个人私有主机，不能给他人项目使用")
        try:
            U.need_host_project(who, hid, project, host_cfg=hc)
        except U.Denied as e:
            raise QueueError(e.code, e.msg) from e
        if CF.is_personal_host(hc):
            from . import overview as O
            allowed = O._host_allowed_projects(hc)
            if allowed is not None and project not in allowed:
                raise QueueError(403, f"主机 {hid} 仅限机主及已授权成员名下的项目使用，不能登记项目 {project}")
        target_hid = str(hc["id"])
        target_home = hc.get("worker_home")
        hc_caps = CP.host_caps(hc)
        standalone = hc_caps.home[0] != "shared"
        eff_pool = pool_for_target(target_hid, who=who)
        non_owner_personal = U.is_non_owner_personal(who, hc)
        if standalone and hc.get("data_root"):
            host_data_root = str(hc["data_root"])
            allow_outside = allow_outside_root(who, hc)
            if not allow_outside:
                data_root = host_data_root

    if not submission and (err := PJ.check_compute_target(project, target_hid, who=who, snap=snap)):
        raise QueueError(403, err)

    host_urp = None if want_pool else (hc.get("user_root_prefix") if hc else None)
    return {
        "target_hid": target_hid,
        "target_home": target_home,
        "standalone": standalone,
        "want_pool": want_pool,
        "eff_pool": eff_pool,
        "hc": hc,
        "data_root": data_root,
        "host_data_root": host_data_root,
        "allow_outside": allow_outside,
        "non_owner_personal": non_owner_personal,
        "host_urp": host_urp,
    }


def _infer_project_root(
    who: U.Ident | None,
    project: str,
    target_hid: str,
    target_home: str | None,
    *,
    standalone: bool,
    eff_pool: dict | None,
    hc: dict | None,
    snap: dict | None,
    source: dict | None = None,
    ssh_fn: CF.SshRunner | None = None,
    purpose: str = "新清单",
) -> tuple[str, bool]:
    """按同文件系统作用域内该项目唯一登记目录或目标主机/池/域规范目录推导项目根目录（唯一实现，#887）。"""
    dirs = project_layout(who, pool_cfg=eff_pool, host_cfg=hc, hid=target_hid, project=project, home=target_home)
    if source and dirs.reuse(source["root"]):
        return source["root"], bool(source.get("auto_inferred"))
    cand_roots: set[str] = set()
    wh_norm = target_home.rstrip("/") if isinstance(target_home, str) and target_home else None
    for x in JT.reg_rows(snap, project):
        xh = str(x.get("host") or "")
        x_sa = bool(x.get("standalone"))
        if standalone:
            if xh != target_hid:
                continue
        elif wh_norm:
            if x_sa:
                continue
            xhome = x.get("home")
            if isinstance(xhome, str) and xhome and xhome.rstrip("/") != wh_norm:
                continue
        for q in x.get("queues") or []:
            if q.get("project") == project and q.get("root"):
                candidate = WP.norm_path(str(q["root"]))
                if dirs.reuse(candidate):
                    cand_roots.add(candidate)
    if len(cand_roots) == 1:
        return next(iter(cand_roots)), False
    if cand_roots:
        hint = f"（当前有多个目录：{'、'.join(sorted(cand_roots))}）"
        raise QueueError(400, f"请用 --root 明确指定{purpose}所在目录{hint}")

    base = dirs.base()
    if base.startswith("~/") and standalone and hc and CP.host_caps(hc).link == "ssh":
        # 只有首次推导需要远端 HOME。Agent 已在目录投影时使用上报的绝对工作根。
        rc, out = (ssh_fn or W.ssh)(hc, 'printf "%s\\n" "$HOME"')
        home = out.strip()
        if rc or not WP.is_abs_path(home) or "\n" in home:
            raise QueueError(400, "无法确定目标机家目录，请用 --root 指定项目的绝对路径")
        base = WP.list_path(home, base[2:])
    sample_root = WP.list_path(base, project) if base else None
    if sample_root and WP.is_abs_path(sample_root):
        return sample_root, True
    hint = (
        f"（例如 --root {sample_root}；尚未建目录可先运行：labmon project init {target_hid} {project}）"
        if sample_root else f"（尚未建目录可先运行：labmon project init {target_hid} {project}）"
    )
    raise QueueError(400, f"请用 --root 明确指定{purpose}所在目录{hint}")


def _check_standalone_data_root(nr: str, data_root: str | None, host_urp: str | None) -> None:
    """独立主机绝对路径 data_root 围栏校验（唯一实现，#422/#887；~ 开头路径交由远端 resolve=True 实盘校验）。"""
    if data_root and WP.is_abs_path(data_root):
        urp_chk = host_urp if (isinstance(host_urp, str) and not host_urp.strip().startswith("~")) else None
        if not (isinstance(host_urp, str) and host_urp.strip().startswith("~")):
            if not WP.standalone_root_inside(nr, data_root, user_root_prefix=urp_chk):
                raise QueueError(400, WP.standalone_root_hint(data_root))


def _resolve_env_disk_fallback(
    who: U.Ident | None,
    project: str,
    src_host: str,
    src_jobs: str,
    *,
    root: str | None = None,
    snap: dict | None = None,
    check_may_host: bool = True,
    ssh_fn: CF.SshRunner | None = None,
) -> dict:
    """--env-from 未命中已登记队列时的受控磁盘回退解析（唯一实现，#887）：
    严格核验源文件名 .txt 后缀、源主机/池/域使用权与能力、项目可用算力范围、路径围栏、用户目录围栏、独立机 data_root 围栏与跨项目互斥。"""
    if not project or not PJ.ID_RE.fullmatch(project):
        raise QueueError(400, "缺少或非法的项目 id")
    if not isinstance(src_jobs, str) or not src_jobs.strip():
        raise QueueError(400, f"--env-from 清单路径无效：{src_jobs}")
    if "\x00" in src_jobs or "\r" in src_jobs or "\n" in src_jobs:
        raise QueueError(400, f"--env-from 清单路径包含非法控制字符：{src_jobs}")
    j_raw = src_jobs.strip()
    if WP.has_path_anchor(j_raw) or ".." in WP.path_parts(j_raw):
        raise QueueError(400, f"--env-from 清单路径无效：{src_jobs}")
    nj_chk = WP.norm_path(j_raw)
    if not nj_chk.endswith(".txt") or nj_chk == ".txt" or nj_chk.endswith("/.txt"):
        raise QueueError(400, f"未登记的 --env-from 源清单必须以 .txt 结尾（会自动读取同目录配套 .env）：{src_jobs}")

    ctx = _resolve_queue_target(who, project, src_host.strip(), snap=snap, for_write=False, check_may_host=check_may_host)
    target_hid = ctx["target_hid"]
    target_home = ctx["target_home"]
    standalone = ctx["standalone"]
    want_pool = ctx["want_pool"]
    eff_pool = ctx["eff_pool"]
    hc = ctx["hc"]

    eff_root = root.strip() if isinstance(root, str) and root.strip() else None
    auto_inferred = False
    if not eff_root:
        eff_root, auto_inferred = _infer_project_root(
            who, project, target_hid, target_home,
            standalone=standalone, eff_pool=eff_pool, hc=hc, snap=snap,
            purpose="源清单", ssh_fn=ssh_fn,
        )

    nr, nj = check_queue_path(eff_root, j_raw)
    user_fence, user_fence_child = check_user_root_fence(
        who, nr, eff_pool, host_cfg=None if want_pool else hc, hid=target_hid, project=project, home=target_home, jobs=nj, snap=snap,
    )
    _check_standalone_data_root(nr, ctx["data_root"], ctx["host_urp"])
    check_cross_project(nr, nj, project, snap, home=target_home, host=target_hid, standalone=standalone)

    return {
        "host": target_hid,
        "root": nr,
        "jobs": nj,
        "project": project,
        "pool": (eff_pool["id"] if eff_pool else None),
        "home": target_home,
        "standalone": standalone,
        "registered": False,
        "auto_inferred": auto_inferred,
        "data_root": ctx["data_root"],
        "user_root_prefix": ctx["host_urp"],
        "user_fence": user_fence,
        "user_fence_child": bool(user_fence_child),
    }


def _resolve_env_source(who: U.Ident | None, project: str, env_from: str, *,
                        root: str | None = None, snap: dict | None = None,
                        default_host: str | None = None, ssh_fn: CF.SshRunner | None = None) -> dict:
    """定位 --env-from 指定的同项目已有清单（支持 `<jobs>` 或 `<host|pool|pool:<id>|domain>:<jobs>`）。
    优先匹配当前已登记队列（命中他项目直接 403/409 拒绝）；未命中登记时，按同项目目录围栏与完整权限校验受控回退到磁盘 .env（#887）。"""
    if not isinstance(env_from, str) or not env_from.strip():
        raise QueueError(400, "--env-from 不能为空")
    if "\x00" in env_from or "\r" in env_from or "\n" in env_from:
        raise QueueError(400, "--env-from 包含非法控制字符")
    raw = env_from.strip()
    snap = snapshot() if snap is None else snap
    if ":" in raw:
        try:
            sh, sj = parse_queue_target(raw)
        except ValueError as e:
            raise QueueError(400, str(e)) from e
        from . import colabpool as CLP
        if CLP.is_colab_pool_entry(sh):
            raise QueueError(400, "不支持从 Colab 池原生队列复用 --env-from")
        if not CF.is_entry(sh) and (why := U.check_host_feature(sh, "queue", who=who, snap=snap)):
            raise QueueError(400, why)
        if who is not None and who.role != "admin":
            if CF.is_entry(sh) and sh != WP.DOMAIN:      # 域按项目判（上面 need_project 之外不再按主机核）
                try:
                    pcfg = CF.resolve_pool(sh, who=who)
                except CF.ConfigError as e:
                    raise QueueError(400, str(e)) from e
                if pcfg is None or not PO.member(who, pcfg["id"]):
                    raise QueueError(403, f"你没有使用源算力池 {sh} 的权限")
            elif not U.may_host(who, sh):
                raise QueueError(403, f"你没有使用源主机 {sh} 的权限")
        reg = _resolve_reg(who, project, sh, sj, root=root, snap=snap, allow_missing=True)
        if reg is not None:
            return reg
        return _resolve_env_disk_fallback(who, project, sh, sj, root=root, snap=snap, ssh_fn=ssh_fn)

    if WP.has_path_anchor(raw) or ".." in WP.path_parts(raw):
        raise QueueError(400, f"--env-from 清单路径无效：{raw}")
    if root is not None:
        check_queue_path(root, raw)
    norm_j = WP.norm_path(raw)
    norm_r = WP.norm_path(root.strip()) if root else None
    matches: list[tuple[bool, dict]] = []
    foreign: list[str] = []
    for x in JT.reg_rows(snap):
        xh = str(x.get("host") or "")
        xhome = x.get("home") or None
        x_stale = bool(x.get("stale"))
        for q in x.get("queues") or []:
            qr, qj, qp = q.get("root"), q.get("jobs"), q.get("project")
            if not (qr and qj):
                continue
            if WP.norm_path(str(qj)) != norm_j:
                continue
            if qp == project:
                if who is not None:
                    if who.role != "admin":
                        if not U.may_host(who, xh):
                            qpool = _reg_pool_id(xh, q)
                            if not (qpool and PO.member(who, qpool)):
                                continue
                    elif not WP.is_shared_host(xh):
                        if not U.may_host(who, xh) or not U.can_host_project(who, _host_cfg_for(xh), project):
                            continue
                matches.append((x_stale, {
                    **({"joint": q["joint"]} if "joint" in q else {}),
                    "host": xh, "root": WP.norm_path(str(qr)), "jobs": WP.norm_path(str(qj)),
                    "project": project, "pool": _reg_pool_id(xh, q), "home": xhome,
                    "standalone": bool(x.get("standalone")),
                    "registered": True,
                }))
            elif qp:
                if not norm_r or WP.same_list(q, norm_r, raw):
                    foreign.append(str(qp))
    if not matches:
        if foreign:
            if who is not None and who.role != "admin":
                raise QueueError(403, f"源清单 {raw} 不属于你的项目 {project}")
            raise QueueError(409, f"源清单 {raw} 登记在项目 {'、'.join(sorted(set(foreign)))} 名下，不能跨项目复用 .env")
        if default_host:
            return _resolve_env_disk_fallback(who, project, default_host, raw, root=root, snap=snap, ssh_fn=ssh_fn)
        code = 403 if (who is not None and who.role != "admin") else 404
        raise QueueError(code, f"未找到项目 {project} 的源清单 {raw}（用于 --env-from）")

    uniq: dict[tuple[str, str], tuple[bool, dict]] = {}
    for m_stale, m in matches:
        k = (WP.path_key(m["root"]), WP.path_key(m["jobs"]))
        prev = uniq.get(k)
        if prev is None:
            uniq[k] = (m_stale, m)
        else:
            prev_stale, prev_m = prev
            prev_sh, new_sh = WP.is_shared_host(prev_m["host"]), WP.is_shared_host(m["host"])
            if (prev_sh and not new_sh) or (prev_sh == new_sh and prev_stale and not m_stale):
                uniq[k] = (m_stale, m)
    if len(uniq) > 1 and norm_r:
        nr_k = WP.path_key(norm_r)
        filtered = {k: v for k, v in uniq.items() if k[0] == nr_k}
        if filtered:
            uniq = filtered
    if len(uniq) > 1:
        dirs = "、".join(sorted({m["root"] for _, m in uniq.values()}))
        raise QueueError(400, f"匹配到多条源清单 {raw}（目录：{dirs}），请用 --root 或 <主机>:<清单> 明确指定")
    chosen = next(iter(uniq.values()))[1]
    _check_registered(who, chosen, snap)
    return chosen


class _NewQueueTarget:
    """保留目标解析时的主机、共享盘和围栏信息，供新建、登记和回滚共用。"""

    def __init__(self, tctx: dict) -> None:
        self.hid = tctx["target_hid"]
        self.home = tctx["target_home"]
        self.standalone = tctx["standalone"]
        self.want_pool = tctx["want_pool"]
        self.eff_pool = tctx["eff_pool"]
        self.hc = tctx["hc"]
        self.data_root = tctx["data_root"]
        self.host_data_root = tctx["host_data_root"]
        self.allow_outside = tctx["allow_outside"]
        self.non_owner_personal = tctx["non_owner_personal"]
        self.host_urp = tctx["host_urp"]


def _new_queue_root(who: U.Ident | None, project: str, root: str | None, src_reg: dict | None,
                    snap: dict | None, target: _NewQueueTarget, ssh_fn: CF.SshRunner | None) -> tuple[str, bool, str | None]:
    if isinstance(root, str) and root.strip():
        return root.strip(), False, None
    if src_reg and src_reg["host"] != target.hid:
        if (src_reg.get("standalone") or target.standalone or not src_reg.get("home") or not target.home
                or src_reg["home"].rstrip("/") != target.home.rstrip("/")):
            src_reg = None
    inferred, automatic = _infer_project_root(
        who, project, target.hid, target.home, standalone=target.standalone,
        eff_pool=target.eff_pool, hc=target.hc, snap=snap, source=src_reg, ssh_fn=ssh_fn,
    )
    return inferred, automatic, inferred if automatic else None


def _read_new_queue_env(who: U.Ident | None, src_reg: dict | None, ssh_fn: CF.SshRunner | None) -> str | None:
    base_env: str | None = None
    if src_reg:
        env_spec = _queue_path_spec(src_reg)
        if not src_reg.get("registered", True):
            env_spec["strict_env"] = True
            if src_reg.get("data_root"):
                env_spec["data_root"] = src_reg["data_root"]
            if src_reg.get("user_root_prefix"):
                env_spec["user_root_prefix"] = src_reg["user_root_prefix"]
        env_res = _run_remote(src_reg["host"], src_reg["home"], "queue_read_env", env_spec, ssh_fn=ssh_fn, who=who)
        if env_res.get("exists"):
            base_env = env_res.get("text")
        elif not src_reg.get("registered", True):
            src_env_rel = re.sub(r"\.txt$", ".env", src_reg["jobs"])
            hint = (
                "（目录为自动推断，可核对清单文件名或用 --root 明确指定旧清单所在目录）"
                if src_reg.get("auto_inferred")
                else "（请确认旧清单配套 .env 仍在磁盘上，或去掉 --env-from 新建空 .env）"
            )
            raise QueueError(
                404,
                f"未找到未登记源清单 {src_reg['host']}:{src_reg['jobs']} 的磁盘 .env 文件（{src_reg['root']}/{src_env_rel}）{hint}",
            )
    return base_env


def _build_new_queue_env(project: str, nr: str, nj: str, base_env: str | None, target: _NewQueueTarget) -> tuple[str, str, str, dict | None]:
    external_runs: dict | None = None
    if target.standalone and target.allow_outside and target.host_data_root:
        fb_env, fb_st, fb_lg = build_env_text(nj, base_env)
        ext_st, ext_lg, ext_slug = external_run_dirs(target.host_data_root, project, nr, nj)
        # 无论 data_root 是绝对路径还是 ~，一律交由执行端按 os.path.realpath 精确判定是否在 projects/ 之外（防符号链接误判）
        env_text, state_rel, logs_rel = build_env_text(nj, base_env, state_dir=ext_st, logs_dir=ext_lg)
        external_runs = {
            "data_root": target.host_data_root,
            "project": project,
            "slug": ext_slug,
            "fallback_env_text": fb_env,
            "fallback_state": fb_st,
            "fallback_logs": fb_lg,
        }
    else:
        env_text, state_rel, logs_rel = build_env_text(nj, base_env)
    return env_text, state_rel, logs_rel, external_runs


def _register_new_queue(who: U.Ident | None, project: str, hid: str, nr: str, nj: str, stop: str | None,
                        target: _NewQueueTarget, ssh_fn: CF.SshRunner | None, wfn: _Worker) -> None:
    def _rollback() -> None:
        try:
            _run_remote(target.hid, target.home, "queue_rollback_new", {"root": nr, "jobs": nj}, ssh_fn=ssh_fn, who=who)
        except Exception:
            pass

    try:
        wres = wfn("add", hid, [nr, nj], project=project, stop=stop,
                   own=bool(who and (who.role != "admin" or target.non_owner_personal)), who=who)
    except Exception:
        _rollback()
        raise
    if not isinstance(wres, dict) or int(wres.get("rc", 1)) != 0:
        _rollback()
        detail = (wres.get("usage") or wres.get("err") or wres.get("out") or "worker add 登记失败").strip() if isinstance(wres, dict) else "worker add 登记失败"
        raise_add_conflict(detail)
        code = 400 if (isinstance(wres, dict) and wres.get("usage")) else 409
        raise QueueError(code, f"新建清单后自动登记失败，已回滚清理新建文件：{detail}")


def submission_target(who: U.Ident | None, project: str, hid: str, pools: str | list[str] | None,
                      snap: dict | None) -> PO.Submission:
    try:
        return PO.submission_target(project, hid, pools, who, snap)
    except CF.ConfigError as exc:
        raise QueueError(409, str(exc)) from exc


def registration_receipt(target: PO.Submission, who: U.Ident | None, reg: dict | None = None) -> dict:
    lang = who.lang if who else "zh-CN"
    if reg:
        view = JT.views(set(PO.user_pools(who)) if who else None, lang=lang)[reg["joint"]["id"]]
        limits = {p["id"]: p["max_job_min"] for p in target.configs if p.get("max_job_min")}
        return dict(host=WP.DOMAIN, entry=target.entry, **view, **({"limits": limits} if limits else {}))
    pc = target.configs[0]
    return dict(host=pc["host_id"], entry=target.entry, auto_expand=target.auto_expand,
                **({"max_job_min": pc["max_job_min"]} if pc.get("max_job_min") else {}))


def registration_note(target: PO.Submission, who: U.Ident | None) -> str:
    key = "cli.pool_auto_joint" if target.automatic and target.eligibility else "cli.queue_entry"
    return i18n.t(key, who.lang if who else "zh-CN", entry=target.entry) + "\n"


def new_queue(who: U.Ident | None, project: str, host: str, jobs: str, *,
              root: str | None = None, par: int = 1, per_host: int | None = None, env_from: str | None = None, gpu: str | None = None,
              stop: str | None = None, snap: dict | None = None, pools: str | list[str] | None = None,
              ssh_fn: CF.SshRunner | None = None, worker_fn: _Worker | None = None) -> dict:
    """受控新建清单与配套 .env 并自动完成 worker add 登记（防覆盖、路径围栏、跨项目互斥与失败回滚）。"""
    from . import api as API
    from . import colabpool as CLP
    if pools is not None and host != WP.DOMAIN:
        raise QueueError(400, "--pools 仅用于 queue new domain 或 worker add domain")
    if host and isinstance(host, str) and CLP.is_colab_pool_entry(host.strip()):
        if per_host is not None:
            raise QueueError(400, "原生队列不支持 --per-host")
        return _call_colab_pool(
            CLP.queue_new, who, project, host.strip(), jobs,
            root=root, par=par, env_from=env_from, stop=stop, snap=snap, gpu=gpu,
        )
    if gpu is not None:
        raise QueueError(400, "--gpu 仅用于 Colab 池队列")
    try:
        LS.need("修改队列清单")
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    if not project or not PJ.ID_RE.fullmatch(project):
        raise QueueError(400, "缺少或非法的项目 id")
    if bad := API.unknown_project(project, require=True):
        raise QueueError(404 if "没有项目" in bad else 409, bad)
    if not host or not isinstance(host, str) or not host.strip():
        raise QueueError(400, "缺少目标主机或算力池标识")
    hid = host.strip()
    par_val = validate_par(par)
    if per_host is not None:
        if who:
            U.need_project(who, project)
        per_host = validate_per_host(per_host) or None
    if stop is not None and stop not in ("boundary", "term"):
        raise QueueError(400, f"非法的停止策略 stop：{stop}（仅支持 boundary 或 term）")
    nj_raw = validate_new_queue_name(jobs)

    snap = snapshot() if snap is None else snap
    submission = submission_target(who, project, hid, pools, snap) if WP.is_pool_id(hid) or pools is not None else None
    eligibility = submission.eligibility if submission else None
    if submission:
        hid = submission.entry
    tctx = _resolve_queue_target(who, project, hid, snap=snap, for_write=True, nj_raw=nj_raw, submission=submission)
    target = _NewQueueTarget(tctx)

    src_reg = _resolve_env_source(who, project, env_from, root=root, snap=snap, default_host=hid, ssh_fn=ssh_fn) if env_from else None

    actor_id = eligibility["actor"] if eligibility else who
    eff_root, auto_inferred, inferred_root = _new_queue_root(actor_id, project, root, src_reg, snap, target, ssh_fn)
    nr, nj = check_queue_path(eff_root, nj_raw)
    env_path = None
    if eligibility:
        if src_reg:
            if src_reg.get("standalone") or (src_reg.get("home") or "").rstrip("/") != target.home.rstrip("/"):
                raise QueueError(403, "联合清单只能复用同盘的环境文件")
            env_path = WP.list_path(src_reg["root"], re.sub(r"\.txt$", ".env", src_reg["jobs"]))
        fences = joint_fences(eligibility, nr, nj, env_from=env_path)
        if src_reg:
            src_reg["joint_fences"] = list(dict.fromkeys([*src_reg.get("joint_fences", []), *fences]))
        user_fence, user_fence_child = max(fences, key=len, default=None), True
    else:
        user_fence, user_fence_child = check_user_root_fence(
            who, nr, target.eff_pool, host_cfg=None if target.want_pool else target.hc, hid=target.hid, project=project,
            jobs=nj, home=target.home, require_child=True, automatic=auto_inferred, snap=snap,
        )
        _check_standalone_data_root(nr, target.data_root, target.host_urp)
        check_cross_project(nr, nj, project, snap, home=target.home, host=target.hid, standalone=target.standalone)

    base_env = _read_new_queue_env(who, src_reg, ssh_fn)
    env_text, state_rel, logs_rel, external_runs = _build_new_queue_env(project, nr, nj, base_env, target)
    if per_host and not eligibility and not per_host_ready(project, dict(host=target.hid, home=target.home), snap):
        raise QueueError(409, WP.PER_HOST_UPGRADE)
    jobs_text = rewrite_par_header("", par_val, per_host) if par_val > 1 or per_host else ""
    env_rel = re.sub(r"\.txt$", ".env", nj)

    new_spec: dict = {
        "root": nr, "jobs": nj, "jobs_text": jobs_text, "env_text": env_text,
        "data_root": target.data_root, "user_root_prefix": target.host_urp,
        "user_fence": user_fence, "user_fence_child": user_fence_child,
    }
    if external_runs is not None:
        new_spec["external_runs"] = external_runs
    receipt = {}
    if submission and eligibility:
        try:
            reg = JT.register(project, nr, nj, eligibility["pools"], who=who, create=new_spec,
                              env_from=env_path, stop=stop, submission=submission)
        except CF.ConfigError as exc:
            raise QueueError(409, str(exc)) from exc
        receipt = registration_receipt(submission, who, reg)
    else:
        wfn = worker_fn or API.worker
        with CF.HOSTS_LOCK if submission else nullcontext(), PJ._reg_locked() if submission else nullcontext():
            if submission:
                try:
                    submission.verify(project, who)
                except CF.ConfigError as exc:
                    raise QueueError(409, str(exc)) from exc
                receipt = registration_receipt(submission, who)
                if not worker_fn:
                    wfn = partial(API.worker, _locked_submission=submission)
            try:
                new_res = _run_remote(target.hid, target.home, "queue_new", new_spec, ssh_fn=ssh_fn, who=who)
            except QueueError as e:
                if auto_inferred and e.code == 404:
                    raise QueueError(
                        400,
                        f"请用 --root 明确指定新清单所在目录（规范目录 {inferred_root} 尚未初始化，例如 --root {inferred_root}；尚未建目录可先运行：labmon project init {target.hid} {project}）",
                    ) from e
                raise
            if isinstance(new_res, dict):
                if new_res.get("queue_state"):
                    state_rel = str(new_res["queue_state"])
                if new_res.get("queue_logs"):
                    logs_rel = str(new_res["queue_logs"])

            _register_new_queue(who, project, hid, nr, nj, stop, target, ssh_fn, wfn)

            record_reg(
                snap,
                host=target.hid,
                root=nr,
                jobs=nj,
                project=project,
                home=target.home,
                standalone=target.standalone,
                label=(CF.DOMAIN_LABEL if hid == WP.DOMAIN else target.eff_pool["label"] if target.want_pool else (target.hc.get("label") or target.hid)),
                short=(None if target.want_pool else (target.hc.get("short") if target.hc else None)),
                is_pool=target.want_pool,
                pool_id=(WP.DOMAIN if hid == WP.DOMAIN else target.eff_pool["id"] if target.want_pool and target.eff_pool else None),
                platform_pool=(None if target.want_pool else (target.hc.get("platform_pool") if target.hc else None)),
                stop=stop, auto_expand=bool(submission and submission.auto_expand), per_host=per_host,
            )

    actor = who.name if who else "system"
    src_desc = f"{src_reg['host']}:{src_reg['jobs']}" if src_reg else None
    extra = f"（复用 {src_desc} 的 .env，par={par_val}）" if src_desc else (f"（par={par_val}）" if par_val > 1 else "")
    msg = f"{actor} 在 {target.hid} 新建并登记清单 {nr}/{nj}{extra}（QUEUE_STATE={state_rel}，QUEUE_LOGS={logs_rel}）"
    log_events([{
        "kind": "queue_edit", "host": target.hid, "project": project,
        "action": "new", "actor": actor, "queue": f"{nr}/{nj}",
        "par": par_val, "old_per_host": None, "per_host": per_host, "env_from": src_desc, "msg": msg,
    }])
    return {
        "ok": True, "host": target.hid, "root": nr, "jobs": nj, "env": env_rel,
        "project": project, "par": par_val, "old_per_host": None, "per_host": per_host, "queue_state": state_rel, "queue_logs": logs_rel,
        "env_from": src_desc, **receipt,
        "out": (i18n.t("cli.joint_created", who.lang if who else "zh-CN", jobs=nj, par=par_val) + "\n" if eligibility else f"[labmon] {msg}\n")
               + (registration_note(submission, who) if submission else ""),
    }


def _kill_down(hid: str, e: dict) -> str:
    """受控终止时这台的 worker 收不了请求的原因：进程在、只是这一轮慢（config.worker_slow，#599）时状态里的在跑任务是旧的，等它写完状态再终止。"""
    if not e.get("error") and e.get("worker_slow"):
        return f"主机 {hid} 的 worker 这一轮慢、状态还没更新，请等它写完状态再试"
    return f"主机 {hid} 当前离线或 worker 未运行"


def _kill_targets(who: U.Ident | None, project: str, hid: str, snap: dict | None,
                  want_pool: bool) -> tuple[dict | None, str | None, str | None, set[str], list[str], str]:
    pcfg: dict | None = None
    pool_id: str | None = None
    pool_host: str | None = None
    active_set: set[str] = set()
    if hid == WP.DOMAIN:                       # 域（#671 B4）：在会领这个项目域清单的那几台上找：可用算力里、在它的域盘上（pool.domain_home、domain_hosts）
        # 再加上快照里在跑本项目域行、在这块盘上的主机：已从可用算力里去掉、还在收尾的主机上的行照样终止得了
        _, dom_home = _entry_target(who, project, hid, snap=snap)
        dk = CF.home_key({"id": WP.DOMAIN, "worker_home": dom_home})
        target_hosts = list(dict.fromkeys([str(h["id"]) for h in PO.domain_hosts(project, home=dom_home)] + [
            str(e["id"]) for e in (snap or {}).get("hosts") or [] if e.get("id") and e.get("home")
            and CF.home_key({"id": WP.DOMAIN, "worker_home": e["home"]}) == dk
            and any(isinstance(j, dict) and j.get("project") == project and j.get("shared") == WP.DOMAIN for j in (e.get("status") or {}).get("running") or [])]))
        if not target_hosts and any(q.get("project") == project and q.get("joint")
                                    for x in JT.reg_rows(snap, project) for q in x.get("queues") or []):
            raise QueueError(409, "没有找到正在运行的联合任务，请刷新清单状态")
        if not target_hosts:
            raise QueueError(409, f"项目 {project} 的可用算力里没有 {dom_home} 这块盘上的主机，也没有在跑它的域任务的主机")
        target_label = CF.DOMAIN_LABEL
        active_set = set(target_hosts)
    elif want_pool:
        pt = resolve_pool_target(who, project, hid, snap=snap, allow_orphan_running=True)
        pcfg = pt["pcfg"]
        pool_id = pt["pool_id"]
        pool_host = pt["host_id"]
        active_set = set(pt["active_hosts"])
        target_hosts = pt["target_hosts"]
        if not target_hosts:
            raise QueueError(409, f"算力池「{cast(dict, pcfg)['label']}」（{cast(dict, pcfg)['host_id']}）目前没有在用主机")
        target_label = f"算力池「{pcfg['label']}」（{pcfg['host_id']}）" if pcfg else f"算力池 {pool_host}"
    else:
        target_hosts = [hid]
        target_label = f"主机 {hid}"
        active_set = {hid}

    if who is not None:
        try:
            if pcfg is not None:
                U.need_host(who, pcfg["host_id"])
            elif not want_pool:
                U.need_host(who, hid)
                U.need_host_project(who, hid, project)
        except U.Denied as e:
            raise QueueError(e.code, e.msg) from e
    return pcfg, pool_id, pool_host, active_set, target_hosts, target_label


def _locate_kill_job(who: U.Ident | None, project: str, hid: str, snap: dict | None, want_pool: bool,
                     job_name: str, norm_r: str | None) -> tuple[dict, int, str, dict | None, str | None]:
    pcfg, pool_id, pool_host, active_set, target_hosts, target_label = _kill_targets(who, project, hid, snap, want_pool)
    snap_hosts = {str(e.get("id")): e for e in (snap or {}).get("hosts") or []}
    aliases = _converted(project, hid, pcfg, who)
    if aliases and pcfg:
        target_hosts = list(dict.fromkeys(target_hosts + [
            h for h, e in snap_hosts.items() if (e.get("home") or e.get("worker_home") or "").rstrip("/") == pcfg["worker_home"].rstrip("/")
            and any(j.get("joint") in aliases for j in (e.get("status") or {}).get("running") or [])]))
    matches: list[dict] = []
    waiting_hosts: list[str] = []
    foreign_projs: set[str] = set()
    for th in target_hosts:
        e = snap_hosts.get(th)
        if not isinstance(e, dict):
            continue
        in_active = th in active_set
        st = e.get("status") or {}
        for j in st.get("running") or []:
            if not isinstance(j, dict) or j.get("name") != job_name:
                continue
            if hid == WP.DOMAIN and j.get("shared") != WP.DOMAIN:   # 域只认域清单的行
                continue
            if pool_id and j.get("joint"):
                reg = aliases.get(j["joint"])
                if (not reg or not pcfg or not j.get("root") or not j.get("queue")
                        or (e.get("home") or e.get("worker_home") or "").rstrip("/") != pcfg["worker_home"].rstrip("/")
                        or not WP.same_list(reg, j["root"], j["queue"])):
                    continue
            elif pool_id and not in_active and j.get("shared") != pool_id:   # 退池/借用/孤儿池收尾宿主机只认该池 shared==pool_id 的行，不碰同机其他任务
                continue
            jr = WP.norm_path(str(j["root"])) if j.get("root") else None
            if norm_r and jr and WP.path_key(jr) != WP.path_key(norm_r):
                continue
            if j.get("project") == project:
                matches.append({"host": th, "entry": e, "job": j, "root": jr, "queue": j.get("queue"), "draining": not in_active})
            elif j.get("project") and in_active:
                foreign_projs.add(str(j["project"]))
        if in_active:
            for w in st.get("waiting") or []:
                if isinstance(w, dict) and w.get("project") == project and w.get("name") == job_name:
                    if th not in waiting_hosts and (not w.get("joint") or not who or U.may_host(who, th)):
                        waiting_hosts.append(th)

    if not matches:
        if waiting_hosts:
            raise QueueError(409, f"任务 {job_name} 当前在 {'、'.join(waiting_hosts)} 排队中而非运行中；如需移除待跑任务请改用 labmon queue rm")
        if foreign_projs and (who is None or who.role == "admin"):
            raise QueueError(409, f"{target_label} 上运行中的任务 {job_name} 属于项目 {'、'.join(sorted(foreign_projs))}，不属于项目 {project}")
        if not want_pool:
            e0 = snap_hosts.get(hid)
            if e0 and (e0.get("error") or not e0.get("worker_up")):
                raise QueueError(409, f"{_kill_down(hid, e0)}，无法经 worker 受控终止任务 {job_name}")
        hint = "，联合清单请用 domain 核对" if pool_id else ""
        raise QueueError(404, f"{target_label} 上未找到项目 {project} 正在运行的任务 {job_name}{hint}")

    if len(matches) > 1:
        if pool_id and any(m["job"].get("joint") for m in matches):
            raise QueueError(409, "旧池入口匹配不唯一，请用 domain 和 --root 指明清单")
        if who and any(m["job"].get("joint") and not U.may_host(who, m["host"]) for m in matches):
            raise QueueError(400, "有多个同名任务，请用 --root 指定清单目录")
        hints = "、".join(f"{m['host']}:{m['root'] or '?'}" for m in matches)
        raise QueueError(400, f"匹配到多个正在运行的同名任务 {job_name}（{hints}），请指定具体主机或 --root 消歧")

    chosen = matches[0]
    th = chosen["host"]
    e = chosen["entry"]
    j = chosen["job"]
    hidden = j.get("joint") and who and not U.may_host(who, th)
    if hidden and (e.get("error") or not e.get("worker_up") or not isinstance(j.get("pid"), int) or j["pid"] <= 1):
        raise QueueError(409, "暂时无法停止联合任务，请刷新状态后重试")
    if e.get("error") or not e.get("worker_up"):
        raise QueueError(409, f"{_kill_down(th, e)}，无法经 worker 受控终止任务 {job_name}")
    pid = j.get("pid")
    if not isinstance(pid, int) or pid <= 1:
        raise QueueError(409, f"主机 {th} 上任务 {job_name} 缺少有效的运行进程 PID，无法下发终止")

    if j.get("joint"):
        target = _resolve_reg(who, project, WP.DOMAIN, j["queue"], root=chosen["root"], snap=snap)
        if target.get("joint_id") != j["joint"]:
            raise QueueError(409, "联合登记已变化，请刷新后重试")
    elif chosen["root"]:
        eff_pool = pcfg or (pool_for_target(WP.pool_host_id(pool_id)) if pool_id else pool_for_target(th, who=who))
        check_user_root_fence(who, chosen["root"], eff_pool, hid=th, project=project, snap=snap, existing=True)

    hc = next((CF.host_defaults(h) for h in CF.active_hosts() if str(h.get("id")) == th), None) or _host_cfg_for(th)
    target_home = (hc or {}).get("worker_home") or e.get("home") or (pcfg.get("worker_home") if pcfg else None)
    if hidden and not target_home:
        raise QueueError(409, "暂时无法停止联合任务，请刷新状态后重试")
    if not target_home:
        raise QueueError(409, f"无法确定主机 {th} 的 worker_home，无法写入终止请求")
    return chosen, pid, target_home, pcfg, pool_host


def kill_job(who: U.Ident | None, project: str, host: str, job: str, *,
             requeue: bool = False, release: bool = False, root: str | None = None, attempt_id: str | None = None,
             snap: dict | None = None, ssh_fn: CF.SshRunner | None = None, actor_override: str | None = None) -> dict:
    """受控终止单个正在运行的任务（#340 / #1171）：校验主租约、权限隔离、快照定位运行实例（算力池共享清单的行定位到认领它的那台），
    Colab 池默认仅停此单保卡续跑（release=True 停止并释卡）；常驻主机向 hosts/<host>/kills.json 写入控制请求。"""
    try:
        LS.need("终止运行中任务")
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    if not project or not PJ.ID_RE.fullmatch(project):
        raise QueueError(400, "缺少或非法的项目 id")
    if not host or not isinstance(host, str) or not host.strip():
        raise QueueError(400, "缺少目标主机或算力池标识")
    hid = host.strip()
    job_name = validate_job_name(job)
    norm_r: str | None = None
    if root is not None and str(root).strip():
        r_raw = str(root).strip()
        if "\x00" in r_raw or "\r" in r_raw or "\n" in r_raw or not WP.is_abs_path(r_raw) or ".." in WP.path_parts(r_raw):
            raise QueueError(400, f"清单目录 root 无效：{root}")
        norm_r = WP.norm_path(r_raw)

    from . import colabpool as CLP
    if CLP.is_colab_pool_entry(hid):
        # 统一经 split_colab_target 解析 colab:<owner>[:<jobs>]（P2-3）
        cp_pool, cp_jobs = _call_colab_pool(CLP.split_colab_target, hid)
        return _call_colab_pool(
            CLP.queue_kill, who, project, cp_pool, job_name,
            jobs=cp_jobs, root=norm_r, requeue=requeue, release=release, attempt_id=attempt_id,
        )
    if release:
        raise QueueError(400, "--release 仅适用于 Colab 池热卡任务（colab:<owner>），常驻主机不支持释卡")

    want_pool = CF.is_entry(hid)
    if not want_pool and (why := U.check_host_feature(hid, "job_kill", who=who, snap=snap)):
        raise QueueError(400, why)
    if who is not None and who.role != "admin":
        try:
            U.need_project(who, project)
        except U.Denied as e:
            raise QueueError(e.code, e.msg) from e
    snap = snapshot() if snap is None else snap
    chosen, pid, target_home, pcfg, pool_host = _locate_kill_job(who, project, hid, snap, want_pool, job_name, norm_r)
    th = chosen["host"]
    j = chosen["job"]

    actor = actor_override or (who.name if who else "system")
    now = time.time()
    req = {
        "id": uuid.uuid4().hex[:12],
        "project": project,
        "name": job_name,
        "pid": pid,
        "t0": j.get("t0"),
        "root": chosen["root"],
        "queue": chosen["queue"],
        "requeue": bool(requeue),
        "by": actor,
        "t": now,
    }
    hidden = j.get("joint") and who and not U.may_host(who, th)
    try:
        res = _run_remote(th, target_home, "queue_kill", {
            "worker_home": target_home, "host": th, "req": req,
        }, ssh_fn=ssh_fn, who=who)
    except QueueError as exc:
        if hidden:
            raise QueueError(exc.code, "停止请求未确认，请先刷新清单状态", maybe=exc.maybe) from exc
        raise

    mode_txt = "按作废重排（不写 .failed）" if requeue else "记为人工终止（写 .failed，不自动重拉）"
    if pcfg and chosen.get("draining"):
        via_txt = f"（经 {pcfg['host_id']} 退池收尾定位到主机 {th}）"
    elif pcfg:
        via_txt = f"（经 {pcfg['host_id']} 定位到主机 {th}）"
    elif pool_host:
        via_txt = f"（经 {pool_host} 收尾定位到主机 {th}）"
    else:
        via_txt = ""
    dedup_txt = "（已有相同的待处理终止请求）" if res.get("dedup") else ""
    msg = f"{actor} 下发受控终止 {th}:{job_name}（项目 {project}，PID {pid}，{mode_txt}）{via_txt}{dedup_txt}"
    log_events([{
        "kind": "kill", "host": th, "project": project,
        "action": "kill", "actor": actor, "name": job_name,
        "pid": pid, "requeue": bool(requeue),
        "queue": f"{chosen['root']}/{chosen['queue']}" if chosen["root"] and chosen["queue"] else None,
        "msg": msg,
    }])
    if hidden and who:
        return dict(ok=True, host=WP.DOMAIN, project=project, job=job_name, requeue=requeue,
                    dedup=bool(res.get("dedup")), out=i18n.t("cli.joint_kill", who.lang) + "\n")
    return {
        "ok": True, "host": th, "project": project, "job": job_name,
        "pid": pid, "t0": j.get("t0"), "root": chosen["root"], "queue": chosen["queue"],
        "requeue": bool(requeue), "dedup": bool(res.get("dedup")),
        "out": f"[labmon] {msg}；worker 将向进程组发 SIGTERM（宽限 10s 未退再发 SIGKILL）\n",
    }


def graceful_stop_job(hid: str, job: dict, *, actor: str = "auto_renew", home: str | None = None,
                      caps: list[str] | tuple[str, ...] | set[str] | None = None, ssh_fn: CF.SshRunner | None = None) -> dict:
    """续租前受控优雅停单个在跑任务（#908，复用 kills.json 通道与 worker 既有 stop_job）：
    - 强制过主租约 LS.need()；
    - 严格仅允许显式声明 --stop term 或 --stop file:<path> 的任务，boundary 一律拒绝；
    - 统一 fail-closed 核对目标 worker 是否已报 GRACE_STOP_CAP（gstop1），缺能力或旧 worker 一律跳过不误强杀；
    - 下发 mode='grace_stop', requeue=True 请求，由 worker 调 stop_job 退出后干净 requeued 不落 .verify。"""
    from .worker import common as _WC
    LS.need("续租优雅停")
    stop_mode = str((job or {}).get("stop") or "boundary").strip()
    if stop_mode != "term" and not stop_mode.startswith("file:"):
        return {"ok": False, "skipped": "boundary", "reason": f"任务停法为 {stop_mode}，不提前打断"}
    if not isinstance(caps, (list, tuple, set)) or _WC.GRACE_STOP_CAP not in caps:
        return {"ok": False, "skipped": "old_worker", "reason": "目标主机 worker 尚未支持续租前受控优雅停（gstop1），需先更新 worker"}
    pid = (job or {}).get("pid")
    if not isinstance(pid, int) or pid <= 1:
        return {"ok": False, "skipped": "no_pid", "reason": "缺少有效的运行进程 PID"}
    project = str((job or {}).get("project") or "")
    job_name = str((job or {}).get("name") or "")
    if not project or not job_name:
        return {"ok": False, "skipped": "invalid_job", "reason": "缺少项目或任务名"}
    hc = next((CF.host_defaults(h) for h in CF.active_hosts() if str(h.get("id")) == str(hid)), None) or _host_cfg_for(str(hid))
    target_home = home or (hc or {}).get("worker_home")
    if not target_home:
        return {"ok": False, "skipped": "no_home", "reason": f"无法确定主机 {hid} 的 worker_home"}
    req = {
        "id": uuid.uuid4().hex[:12],
        "project": project,
        "name": job_name,
        "pid": pid,
        "t0": job.get("t0"),
        "root": WP.norm_path(str(job["root"])) if job.get("root") else None,
        "queue": job.get("queue"),
        "requeue": True,
        "mode": "grace_stop",
        "by": actor,
        "t": time.time(),
    }
    res = _run_remote(str(hid), target_home, "queue_kill", {
        "worker_home": target_home, "host": str(hid), "req": req,
    }, ssh_fn=ssh_fn, who=None)
    msg = f"续租前优雅停 {hid}:{job_name}（项目 {project}，PID {pid}，停法 {stop_mode}，退出后重排）"
    log_events([{
        "kind": "auto_renew", "host": str(hid), "project": project,
        "actor": actor, "name": job_name, "pid": pid, "requeue": True,
        "msg": msg,
    }])
    return {"ok": True, "host": str(hid), "project": project, "job": job_name, "stop": stop_mode, "dedup": bool(res.get("dedup"))}


JOB_LOG_MAX_BYTES = WOPS.JOB_LOG_MAX_BYTES  # 读取受限任务日志单次字节上限（64 KiB）


def read_job_log(who: U.Ident | None, project: str, host: str, jobs: str, job: str, *,
                 root: str | None = None, lines: int = 200, attempt_id: str | None = None,
                 snap: dict | None = None, ssh_fn: CF.SshRunner | None = None) -> dict:
    """读取已登记队列下指定任务的受限日志尾部（经 link.py 与 worker/ops.py 唯一实现，严守队列归属与日志目录围栏，#402/#725）。"""
    fence_viewer = who
    if U.full_view(who):
        who = None
    job_name = validate_job_name(job)
    if isinstance(lines, bool) or not isinstance(lines, int) or lines < 1 or lines > 1000:
        raise QueueError(400, "lines 必须是 1..1000 之间的整数")
    from . import colabpool as CLP
    if host and isinstance(host, str) and CLP.is_colab_pool_entry(host.strip()):
        cp_pool, cp_jobs = _call_colab_pool(CLP.split_colab_target, host.strip())
        return _call_colab_pool(
            CLP.queue_log, who, project, cp_pool, jobs or (cp_jobs or ""), job_name,
            lines=lines, attempt_id=attempt_id,
        )
    if host and not CF.is_entry(host) and (why := U.check_host_feature(host, "job_log", who=who, snap=snap)):
        raise QueueError(400, why)
    snap = snapshot() if snap is None else snap
    target = _resolve_reg(who, project, host, jobs, root=root, snap=snap, allow_orphan=True, fence_viewer=fence_viewer)
    log_spec: dict = {
        **_queue_path_spec(target), "job": job_name,
        "lines": lines, "max_bytes": JOB_LOG_MAX_BYTES,
    }
    hc = _host_cfg_for(target["host"])
    if hc and CP.host_caps(hc).home[0] != "shared" and hc.get("data_root"):
        _, _, slug = external_run_dirs(str(hc["data_root"]), project, target["root"], target["jobs"])
        log_spec["data_root"] = str(hc["data_root"])
        log_spec["ext_run_rel"] = f"runs/{project}/{slug}"
    priority = None
    if WP.is_pool_id(target["host"]):
        pool = pool_for_target(target["host"], who=who) or {}
        priority = {str(h): 1 for h in pool.get("hosts") or ()}
        running = pool_running_hosts(project, target["pool"], snap, log=log_spec)
        priority.update(dict.fromkeys(running, 0))
    res = _run_remote(target["host"], target["home"], "job_log", log_spec, ssh_fn=ssh_fn, who=who,
                      snap=snap, priority=priority)
    out_lines = cast(list[str], res.get("lines")) if isinstance(res.get("lines"), list) else []
    return {
        "ok": True,
        "project": project,
        "host": target["host"],
        "root": target["root"],
        "jobs": target["jobs"],
        "job": job_name,
        "size": res.get("size", 0),
        "truncated": bool(res.get("truncated")),
        "lines": out_lines,
        "text": "\n".join(out_lines) + ("\n" if out_lines else ""),
    }
