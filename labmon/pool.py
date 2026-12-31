"""共有型算力池（#212）：多组员共享多台常驻 [[hosts]] 服务器，单一入口（pool / pool:<id>）提交，池内各台按公平份额逐行认领。

核心机制（与 borrow.py 个人借卡解耦）：
- 配置来自 hosts.toml 的 [pools.<id>]（config.pools，热读取免重启），支持多池、同 worker_home 与单机单池互斥强校验，出站 Agent 主机不能入池；
- 池里的清单只登记在共享队列（hosts/<池>/shared，#581、#671），池内成员与同共享盘借来的主机由 worker 逐行认领，去哪台由开跑那一刻的真放行定，
  看板不落机、不搬清单（claim_sources 定谁领、tick 记失联与迁移、出池卡统计）；
- 主机掉线或 worker 失联满 POOL_DOWN_S：它认领着的行冻结（claim_view），可强制收回重跑或作废移除；
- 权限与隐私隔离：管理员可见所有池与明细，普通池成员仅见所属池聚合概况，非池成员不可见池概况。
"""
from __future__ import annotations

import hashlib
import json
import math
import posixpath
import tomllib
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Collection, NamedTuple, cast

from . import host_series as HS
from . import plan_view as PV
from . import caps as CP
from . import config as CF
from . import disk as DK
from . import health as HL
from . import i18n
from . import lease as LS
from . import projects as PJ
from . import renew as RN
from . import storage
from . import store as DB
from . import users as U
from . import util
from .records import tell
from .state import load_json, save_json, snapshot, state_dir
from .worker import pure as WP
from .worker.sched import _card_cap, card_fit
from .worker.common import CLAIM_CAP, DOMAIN_CAP, ovr_text
from .worker.keepalive import ka_card_stuck, ka_reclaim_vram
from .worker.pure import DEAD_DEPS, DOMAIN, POOL, _fin, admission_info, consumes, gpu_shares, is_hold, is_pool_id, list_path, norm_path, other_load, other_load_text, path_key, pick_share, pool_host_id, renew_resume, same_list, shared_wait_tier, target_pause_hit, wait_state, waiting_gpu_n  # noqa: F401

if TYPE_CHECKING:
    _GpuSegment = tuple[float, float, str, float]  # 起止秒、成员键、等效卡数
    _UsageBucket = tuple[str, list[float], list[float]]  # 显示名、卡秒、核秒
    _Scope = Callable[[str], dict]
    _Stop = Callable[[dict, str], tuple[int, str]]
    _Hosts = dict[str, dict]
    _Rows = list[tuple[str, dict]]
    _JobKey = tuple[str, str, str]  # 项目、清单路径、任务名
    _Tie = tuple[str, str, str]  # 项目、任务名、主机
    _Plan = dict[_JobKey, dict]
    _Stuck = dict[tuple[str, str], str]
    _Classifier = Callable[[int | None, str | None], tuple[str | None, str | None]]

POOL_DOWN_S = 10 * 60          # 可能认领共享清单的主机（池内、借来的、领域的自用主机，may_claim）连续掉线或 worker 失联满 10 分钟：它认领着的共享清单行冻结（claim_view）
POOL_QUEUE_ITEMS_MAX = 120     # 单池快照 queue.items 首屏保留的排队明细行数（保护 /overview.json 轮询热路径体积，后续经 /api/pool/<id>/queue.json 流式分页加载，#859/#1253）
POOL_QUEUE_PAGE_LIMIT_MAX = 500  # /api/pool/<id>/queue.json 单次分页上限（#1253）
UTIL_24H_MIN_COV_S = 3600      # 池级近 24h 平均 GPU 利用率最低采样覆盖门槛（1 小时，避免新机显示假 0%，#1151）
POOL_SERIES_RANGES: dict[str, tuple[int, int]] = {"24h": (600, 144), "7d": (3600, 168), "30d": (21600, 120)}  # 算力池历史曲线时间窗：(桶宽秒, 桶数)（#1153）
POOL_SERIES_TOP_GPU = 6        # 管理员成员历史占用 GPU 口径最多实名展示的 Top 成员数，其余归「其余合并」（#1153）
POOL_SERIES_TOP_CPU = 3        # 管理员成员历史占用 CPU 口径额外补入的 Top 成员数（与 GPU Top 合并去重，#1153）


def key(root: str, jobs: str, pid: str | None = None) -> str:
    """一条池清单的稳定键：传入池 id 时返回 池id|规整目录|规整清单（隔离不同共享盘域的同名路径），未传时返回 规整目录|规整清单。"""
    base = f"{posixpath.normpath(root or '')}|{posixpath.normpath(jobs or '')}"
    return f"{pid}|{base}" if pid else base


def state_file() -> Path:
    return state_dir() / "pool.json"


def live_hosts() -> set[str]:
    """看板眼里还可能在跑任务的主机：主机清单里没归还的，去掉可能认领共享清单的主机里掉线或 worker 失联满 POOL_DOWN_S 的（tick 记的 down_state）。
    queue retry 与 queue rm 的 --force 只作废不在这里面的主机认领的共享行：那台在线时行可能还在跑，要停先 queue kill。"""
    return claim_view()["live"]


def claim_view() -> dict[str, set[str]]:
    """看板认共享清单认领行所在主机的一份口径（#581）：{live: live_hosts, returned: 主机清单里标了归还的}，一轮里多次判定（frozen_claim）共用。"""
    hosts = CF.all_hosts()
    down = {h for h, st in ((load_json(state_file(), {}) or {}).get("down_state") or {}).items() if isinstance(st, dict) and st.get("down")}
    return {"live": {str(h["id"]) for h in hosts if not h.get("returned")} - down,
            "returned": {str(h["id"]) for h in hosts if h.get("returned")}}


def frozen_claim(hid: str | None, view: dict[str, set[str]] | None = None) -> bool:
    """看板口径下这台认领着的共享清单行是不是冻结（#581）：不在 live_hosts（认领它的主机掉线或 worker 失联满 POOL_DOWN_S、已从主机清单删掉）且没标归还
    （归还的由池内各台代收，不冻结）。项目页的「冻结」与重试、移除的 --force 共用 live_hosts；
    探针一轮出错、worker 刚停一会儿、主机刚出池都不算（worker 自己按读到的 peers 判，见 deps.list_state，只用于推演）。"""
    if not hid:
        return False
    v = claim_view() if view is None else view
    return hid not in v["live"] and hid not in v["returned"]


def claim_sources(h: dict, pool_map: dict[str, dict], regs: list[dict] | None = None, *, caps: Collection[str] | None = (), returning: bool = False,
                  scope: _Scope | None = None, joint: dict | None = None) -> list[dict]:
    """一台主机从哪几处共享清单逐行认领（#581、#671，唯一实现；overview._to_worker 写进它的 sched.json 的 claim，worker 的 shared_sources 读）：
    [{pool: 来源 id（池 id 或域 DOMAIN）, projects: 只领这些项目的行（排好序）或 None 不限}]。
    - 池内成员（config.host_pool，不是独立主机、不是自动接入的组员服务器）：领自己池的共享清单，项目主人已不是池成员的除外（_member_projects）；
    - 直接借来的组内服务器（borrow 不是 swap）：与池同一个 worker_home（config.home_key，共享盘上的清单锁、current 跨主机才认得）、
      worker 报了 CLAIM_CAP（caps：上一轮状态的；旧版 worker 不下发，免得它把借用来源当成整池来领）、还没进入归还阶段（returning：borrow.json 的要还、到了约定时间）时，
      领各池里仍有入池资格的项目的共享清单：regs（全局快照的登记视图，池伪主机下带 shared 的）里有共享清单、借给了它（borrow.for，不写为全部）、
      项目可用算力范围（projects.compute_scope 的 borrowed_hosts，scope(项目) 缺省现算）允许这台的。没有这样的项目不列这个池。
    - 域（DOMAIN，#671 B4）：不是出站 Agent 主机、报了 DOMAIN_CAP 时，同一 worker_home 的域登记（regs 里 host 为 DOMAIN、home 与它相同的）里有共享清单的项目，
      这台在项目可用算力里的（compute_scope 的 static_hosts：自用主机；借来的按上面同样的条件，在 borrowed_hosts 里、borrow.for 允许、没进归还阶段）就领。
      池内成员与借来的主机都可能同时领域里的项目。
    借用约束（给对方留的、对方回来用、约定前跑不完的不放）照旧由 worker 的真放行守住，这里不另判。"""
    hid = str(h.get("id"))
    if not may_claim(h):
        return []
    scope = scope or (lambda p: PJ.compute_scope(p))
    borrow = PJ._is_direct_borrow(h)
    bfor = (set(h["borrow"].get("for") or ()) or None) if borrow else None
    out = []
    hp = CF.host_pool(hid, pool_map)
    if hp:
        out.append({"pool": hp["id"], "projects": _member_projects(hp, regs)})
    elif borrow and not returning and CLAIM_CAP in (caps or ()):
        out += _borrow_sources(hid, bfor, CF.home_key(h), pool_map, regs, scope)
    if DOMAIN_CAP in (caps or ()) and CP.host_caps(h).link != "agent" and not (borrow and returning):
        ps = sorted(p for p in domain_projects(regs, CF.home_key(h)) if hid in (scope(p).get("static_hosts") or ())
                    or (borrow and (bfor is None or p in bfor) and hid in (scope(p).get("borrowed_hosts") or ())))
        if ps:
            out.append({"pool": DOMAIN, "projects": ps})
    if out and WP.PER_HOST_CAP not in (caps or ()):
        # 旧协议只能按项目撤销。保留显式空名单，避免旧执行端回退到整池认领。
        for src in out:
            qs = [q for reg in regs or () if src["pool"] != DOMAIN or (reg.get("home") and _dom_key(reg["home"]) == CF.home_key(h))
                  for q in reg.get("queues") or () if q.get("shared") == src["pool"] and not q.get("joint") and q.get("project")]
            blocked = {q["project"] for q in qs if q.get("per_host")}
            if blocked:
                projects = src["projects"]
                src["projects"] = sorted(({q["project"] for q in qs} if projects is None else set(projects)) - blocked)
    # 联合授权必须由调用方分流，不能混进项目级 claim。
    if hp and joint and WP.joint_capable(caps) and CP.supports(CP.host_caps(h, pool_map=pool_map), "joint_claim")[0]:
        out.extend(g for g in joint.get((CF.home_key(h), hid), ()) if g["pool"] == hp["id"])
    return out


def _ts_or_none(v: object) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str) and v.strip():
        return CF.parse_time(v.strip())
    return None


def _returned_matches_shared(h: dict, pid: str, project: str | None, pool_map: dict[str, dict],
                             regs: list[dict] | None) -> bool:
    """已归还主机 h 在归还前是否曾有权消费共享来源 pid 下的项目 project（供历史时间线空档归因用，#875）：
    严格要求具备有限归还时间戳，并复用 _proj_member / PJ._scope_actor + CF.host_users 权限边界，
    避免管理员归还的 borrow_for=None 私借机或无权池成员泄露进普通用户项目快照。"""
    hid = str(h.get("id") or "")
    if not hid or not may_claim(h):
        return False
    bw = cast(dict, h.get("borrow")) if isinstance(h.get("borrow"), dict) else {}
    if _ts_or_none(h.get("returned")) is None and _ts_or_none(bw.get("returned")) is None:
        return False
    hp = CF.host_pool(hid, pool_map)
    if hp and hp["id"] == pid:
        return not project or _proj_member(project, hp)
    if not PJ._is_direct_borrow(h):
        return False
    actor = PJ._scope_actor(project) if project else None
    if actor is not None and actor.role != "admin" and not CF.host_allows_user(h, actor.name):
        return False
    bfor = set(bw.get("for") or ()) or None
    if bfor is not None and project and project not in bfor:
        return False
    hk = CF.home_key(h)
    if pid == DOMAIN:
        return any(x.get("host") == DOMAIN and x.get("home") and _dom_key(x["home"]) == hk
                   and (not project or any(q.get("shared") == DOMAIN and q.get("project") == project for q in x.get("queues") or ()))
                   for x in regs or ())
    pcfg = pool_map.get(pid)
    if not pcfg or not pcfg.get("worker_home") or (project and not may_use_pool(actor, pcfg)):
        return False
    return CF.home_key({"id": pcfg["host_id"], "worker_home": pcfg["worker_home"]}) == hk


def shared_consumer_view(pid: str, project: str | None, wst: dict[str, dict] | None = None, *,
                         regs: list[dict] | None = None, pool_map: dict[str, dict] | None = None,
                         hosts: list[dict] | None = None, include_returned: bool = True, joint: dict | None = None) -> tuple[list[str], dict[str, list[float | None]]]:
    """会消费共享来源 pid（池 id 或 DOMAIN）下项目 project 的主机 id 列表与参与窗口 {hid: [since, returned]}（唯一实现，#875）：
    - 在用主机：直接复用 claim_sources（配置/权限/共享盘资格，含此刻掉线的池成员与尚未认领过任务的同盘借用机）
      与 worker.pure.consumes（工作台快照里在线 worker 实际在消费的来源）；
    - include_returned=True（项目页时间线观测）：同步纳入同池/同盘已归还主机并下发 [borrow.since, returned]，
      避免已归还借用机不在活跃清单或 snap["hosts"] 时导致前端扫描线误把归还前的单机掉线标成「全池掉线」。"""
    if not pid:
        return [], {}
    if pool_map is None:
        try:
            pm = CF.pools()
        except CF.ConfigError:
            pm = {}
    else:
        pm = pool_map
    if hosts is None:
        try:
            hs = CF.all_hosts() if include_returned else CF.active_hosts()
        except CF.ConfigError:
            hs = []
    else:
        hs = hosts
    wst = wst or {}
    if joint is not None:
        from .joint import projections
        grants = projections()
        ids = [str(h["id"]) for h in hs if not h.get("returned") and any(
            src.get("joint") == joint["id"] and src.get("project") == project
            for src in claim_sources(h, pm, caps=(wst.get(h["id"], {}).get("status") or {}).get("caps"), joint=grants))]
        return sorted(ids), {}
    out: set[str] = set()
    by_id: dict[str, dict] = {}
    scope_cache: dict[str, dict] = {}

    def _scope(p: str) -> dict:
        if p not in scope_cache:
            scope_cache[p] = PJ.compute_scope(p)
        return scope_cache[p]

    for h in hs:
        hid = str(h.get("id") or "")
        if not hid:
            continue
        by_id[hid] = h
        e = wst.get(hid) or {}
        st = e.get("status") or {}
        if h.get("returned"):
            if include_returned and _returned_matches_shared(h, pid, project, pm, regs):
                out.add(hid)
            continue
        if consumes(st, pid, project):
            out.add(hid)
            continue
        caps = st.get("caps") or ()
        returning = bool((e.get("borrow") or {}).get("returning") or (h.get("borrow") or {}).get("returning"))
        for src in claim_sources(h, pm, regs, caps=caps, returning=returning, scope=_scope):
            if src.get("pool") == pid and (src.get("projects") is None or (project and project in src["projects"])):
                out.add(hid)
                break
    for hid, e in wst.items():
        hid_s = str(hid)
        if hid_s in out or (by_id.get(hid_s) or {}).get("returned"):
            continue
        if consumes((e or {}).get("status") or {}, pid, project):
            out.add(hid_s)
    ordered = sorted(out)
    spans: dict[str, list[float | None]] = {}
    for hid in ordered:
        h = by_id.get(hid) or {}
        e = wst.get(hid) or {}
        bw = (e.get("borrow") if isinstance(e.get("borrow"), dict) else None) or (h.get("borrow") if isinstance(h.get("borrow"), dict) else None) or {}
        since_ts = _ts_or_none(bw.get("since"))
        ret_ts = _ts_or_none(h.get("returned"))
        if ret_ts is None:
            ret_ts = _ts_or_none(bw.get("returned"))
        if since_ts is not None or ret_ts is not None:
            spans[hid] = [since_ts, ret_ts]
    return ordered, spans


def shared_consumers(pid: str, project: str | None, wst: dict[str, dict] | None = None, *,
                     regs: list[dict] | None = None, pool_map: dict[str, dict] | None = None,
                     hosts: list[dict] | None = None, include_returned: bool = False) -> list[str]:
    """共享来源 pid 下项目 project 的消费主机 id 列表（委托 shared_consumer_view 唯一实现，#875）。"""
    return shared_consumer_view(pid, project, wst, regs=regs, pool_map=pool_map,
                                hosts=hosts, include_returned=include_returned)[0]


def may_claim(h: dict) -> bool:
    """这台可能从共享清单认领行吗（claim_sources 的前置条件，tick 的失联跟踪同一口径，#671）：独立主机、组员自动接入的不领，别的（池内、自用、借来）都可能领。"""
    return CP.host_caps(h).claim


def domain_projects(regs: list[dict] | None, hk: tuple) -> set[str]:
    """全局快照的登记视图里，worker_home 共享域 hk（config.home_key）的域登记（hosts/domain/shared，#671 B4）有共享清单的项目。"""
    return {str(q["project"]) for x in regs or [] if x.get("host") == DOMAIN and x.get("home")
            and _dom_key(x["home"]) == hk
            for q in x.get("queues") or [] if q.get("shared") == DOMAIN and "joint" not in q and q.get("project")}


def domain_hosts(project: str, *, scope: dict | None = None, home: str | None = None, hosts: list[dict] | None = None) -> list[dict]:
    """项目 project 在域里能用、会领它的域共享清单的在用主机（#671 B4，与 claim_sources 的域那条同一口径）：可用算力里的自用主机（static_hosts）
    与借给它的主机（borrowed_hosts），去掉独立主机、出站 Agent 主机、组员自动接入的。home 给了只留这块盘上的（会领这块盘上域登记的那几台）。"""
    sc = scope or PJ.compute_scope(project)
    ids = set(sc.get("static_hosts", ())) | set(sc.get("borrowed_hosts", ()))
    hk = _dom_key(home) if home else None
    return [h for h in (CF.active_hosts() if hosts is None else hosts) if str(h["id"]) in ids and may_claim(h)
            and (hk is None or CF.home_key(h) == hk)]


def _dom_key(home: str) -> tuple:
    return CF.home_key({"id": DOMAIN, "worker_home": home})


@contextmanager
def config_change(old: str, new: str) -> Iterator[None]:
    """在唯一配置写口识别成员、池归属和目录变化。未启用联合登记的盘不增加远端操作。"""
    from . import joint
    before, after = tomllib.loads(old), tomllib.loads(new)
    prev, curr = before.get("pools", {}), after.get("pools", {})
    keys = ("hosts", "owner", "members", "user_root_prefix")
    affected = {p for p in prev if any(prev[p].get(k) != curr.get(p, {}).get(k) for k in keys)}
    hs = {h["id"]: h for h in after.get("hosts", [])}
    changed = {h["id"] for h in before.get("hosts", []) if h != hs.get(h["id"])}
    affected.update(p for p, cfg in prev.items() if isinstance(cfg, dict) and changed.intersection(cfg.get("hosts", ())))
    with joint.change(pools=affected, deleted=prev.keys() - curr.keys()):
        yield
        from . import expand
        limits = {p for p in curr if prev.get(p, {}).get("max_job_min") != curr[p].get("max_job_min")}
        expand.invalidate(affected | limits | (curr.keys() - prev.keys()))


def submission_groups(sc: dict, pm: dict, who: CF.Actor | None = None) -> list[list[str]]:
    """按盘分组时保留未就绪池和单池盘。不能从可联合子集推断是否能默认选盘。"""
    groups: dict[tuple, list[str]] = {}
    for pid in sc["pools"]:
        pc = pm[pid]
        if who is None or may_use_pool(who, pc):
            key = _dom_key(pc["worker_home"]) if pc.get("worker_home") else (None, pid)
            groups.setdefault(key, []).append(pid)
    return [sorted(ids) for ids in groups.values()]


def submission_options(groups: list[list[str]], ready: Collection[str]) -> dict:
    """每个 pool_groups 分组对应一个自动选盘入口，joint_groups 只供显式选择子集。"""
    joint = [ids for group in groups if len(ids := [p for p in group if p in ready]) >= 2]
    mode = ("none" if not groups else "choose" if len(groups) > 1 else "single" if len(groups[0]) == 1
            else "joint" if joint == groups else "upgrade")
    return dict(pool_groups=groups, joint_groups=joint, pool_auto=mode)


def _submission_group(groups: list[list[str]], hid: str) -> list[str]:
    """裸入口必须能唯一选盘。具名入口只定位盘，不能缩小同盘范围。"""
    if hid == POOL:
        if len(groups) > 1:
            raise CF.ConfigError("可用算力池跨共享盘，请用 pool:<id> 选定共享盘，或用 domain --pools A,B 选择同盘池")
        return groups[0] if groups else []
    pid = WP.pool_id_of(hid)
    return next((group for group in groups if pid in group), [])


class Submission(NamedTuple):
    """已选目标只在请求内部传递。锁内核实身份与原范围，不随配置变化改投。"""
    pool_entry: str | None      # 原选盘入口，显式 domain 子集为 None
    configs: list[dict]
    actor: CF.Actor | None
    owner_key: list[str | None] | None
    eligibility: dict | None

    @property
    def entry(self) -> str:
        return DOMAIN if self.eligibility else WP.POOL_PREFIX + self.configs[0]["id"]

    @property
    def automatic(self) -> bool:
        return self.pool_entry is not None

    @property
    def auto_expand(self) -> bool:
        return self.eligibility is None

    def verify(self, project: str, who: U.Ident | None) -> None:
        from . import joint
        if who:
            U.need_project(who, project)
        if not PJ.cfg_file(project).is_file() or project in PJ.archived() or joint._owner_key(project) != self.owner_key:
            raise CF.ConfigError("项目或归属已变化，请刷新后重试")
        pm = CF.pools()
        scope = PJ.compute_scope(project, pool_map=pm)
        groups = submission_groups(scope, pm, who)
        ids = {pc["id"] for pc in self.configs}
        if self.pool_entry:
            valid = ids == set(_submission_group(groups, self.pool_entry))
        else:
            valid = ids <= {p for group in groups for p in group}
        if (not valid or PJ._scope_actor(project, strict=True) != self.actor
                or any(pm[pc["id"]] != pc for pc in self.configs)):
            raise CF.ConfigError("项目或可用算力已变化，请刷新后重试")


def _submission_pools(hid: str, who: U.Ident | None, sc: dict, pm: dict) -> list[str]:
    if hid != POOL and (who is None or who.role == "admin") and WP.pool_id_of(hid) not in pm:
        raise U.Denied(400, f"找不到算力池 {hid}（hosts.toml 尚未配置 [pools.<id>]）")
    pools = _submission_group(submission_groups(sc, pm, who), hid)
    if not pools:
        raise U.Denied(403, "没有可用的算力池或不在项目可用算力范围内")
    return pools


def submission_target(project: str, hid: str, pools: str | list[str] | None, who: U.Ident | None, snap: dict | None, *,
                      configured: tuple[list[dict], dict, dict] | None = None) -> Submission:
    """只用于新建与登记。普通域、旧清单管理和配置引用仍沿用原入口。"""
    from . import joint
    if who:
        U.need_project(who, project)
    if configured is None:
        hs, pm = CF.active_hosts(), CF.pools()
        sc = PJ.compute_scope(project, hosts=hs, pool_map=pm)
    else:
        hs, pm, sc = configured
    snap = snapshot() if snap is None else snap
    actor = PJ._scope_actor(project, strict=True)
    pool_entry = hid if pools is None else None
    if hid == POOL and who is None:
        raise U.Denied(403, "自动选池需要登录")
    owner_key = joint._owner_key(project)
    if pools is None:
        pools = _submission_pools(hid, who, sc, pm)
        if len(pools) == 1:
            pc = pm[pools[0]]
            if not pc.get("active_hosts"):
                raise CF.ConfigError("所选算力池目前没有在用主机")
            return Submission(hid, [pc], actor, owner_key, None)
    elig = joint_eligibility(project, pools, hosts=hs, pool_map=pm, scope=lambda _: sc,
                             snap=snap, caps=joint.worker_caps(snap))
    if who and not all(may_use_pool(who, pc) for pc in elig["configs"]):
        raise U.Denied(403, "联合范围含未授权或不存在的算力池")
    return Submission(pool_entry, elig["configs"], actor, owner_key, elig)


def limit_capable(entry: dict) -> bool:
    return bool(entry.get("worker_up") and CF.host_online(entry)
                and WP.JOB_GUARD_CAP in ((entry.get("status") or {}).get("caps") or ())
                and CP.supports(CP.caps_of_entry(entry), "pool_job_limit")[0])


def _limit_status(cfg: dict, entries: Mapping) -> dict:
    limit = WP.active_limit(cfg.get("max_job_min"))
    if not limit:
        return {}
    result = dict(max_job_min=limit, job_limit_status="pending")
    active = cfg.get("active_hosts") or []
    states = []
    borrowed = [h for h, e in entries.items() if h not in active
                and cfg["id"] in ((e.get("status") or {}).get("shared_pools") or ())]
    for h in [*active, *borrowed]:
        e = entries.get(h) or {}
        st = e.get("status") or {}
        if st.get("job_limit_error"):
            result["job_limit_status"] = "error"
            return result
        if e.get("worker_up") and not limit_capable(e):
            result["job_limit_status"] = "upgrade"
            return result
        rule = WP.job_policy(st, {"shared": cfg["id"]})
        states.append(limit_capable(e) and rule.get("max_job_min") == limit and st.get("job_limit_revision"))
    if active and all(states) and len(set(states[:len(active)])) == 1:
        result["job_limit_status"] = "active"
    return result


def joint_ready(sc: dict, chosen: dict, hs: list[dict], pm: dict, caps: Mapping[str, Collection[str]] | None) -> dict:
    """登记与同盘候选共用整池检查，不能只凭一台可用主机开放整个池。"""
    active = {str(h["id"]): h for h in hs if not h.get("returned")}
    permitted = set(sc["pool_hosts"])
    ready = {}
    for pid, pc in chosen.items():
        members = pc["active_hosts"]
        if members and all(hid in permitted and hid in active and CF.home_key(active[hid]) == _dom_key(pc["worker_home"])
                           and CP.supports(CP.host_caps(active[hid], pool_map=pm), "joint_claim")[0]
                           and (caps is None or (WP.joint_capable(caps.get(hid))
                                                and (not WP.active_limit(pc.get("max_job_min")) or WP.JOB_GUARD_CAP in caps[hid]))) for hid in members):
            ready[pid] = pc
    return ready


def joint_eligibility(project: str, requested: str | list[str], *, home: str | None = None,
                      root: str | None = None, jobs: str | None = None, env_from: str | None = None,
                      retired: Collection[str] = (), hosts: list[dict] | None = None,
                      pool_map: dict[str, dict] | None = None, snap: dict | None = None,
                      caps: Mapping[str, Collection[str]] | None = None, scope: _Scope | None = None) -> dict:
    """按项目主人求清单资格。只有复核已有登记才传原盘 home，此时允许收缩到零池。"""
    if not PJ.ID_RE.fullmatch(project) or not PJ.cfg_file(project).is_file() or project in PJ.archived():
        raise CF.ConfigError("联合清单需要有效项目")
    actor = PJ._scope_actor(project, strict=True)
    pm = CF.pools() if pool_map is None else pool_map
    hs = CF.active_hosts() if hosts is None else hosts
    sc = scope(project) if scope else PJ.compute_scope(project, hosts=hs, pool_map=pm)
    allowed = set(sc["pools"]) - set(retired)
    if isinstance(requested, str) and requested != "auto":
        requested = [p.strip() for p in requested.split(",")]
    try:
        ids = WP.joint_pools(sorted(allowed) if requested == "auto" and not home else requested)
    except ValueError as exc:
        raise CF.ConfigError(str(exc)) from exc
    chosen = {p: pm[p] for p in ids if p in allowed and p in pm and may_use_pool(actor, pm[p])
              and (not home or _dom_key(pm[p]["worker_home"]) == _dom_key(home))}
    if not home:
        if len(chosen) != len(ids):
            raise CF.ConfigError("联合范围含未授权或不存在的算力池")
        disks = {_dom_key(p["worker_home"]): p["worker_home"] for p in chosen.values()}
        if len(disks) != 1:
            raise CF.ConfigError("所选算力池跨共享盘，请用 --pools A,B 指定同盘池子集")
        home_key, target = next(iter(disks.items()))
        if set(domain_reg_homes(project, snap)) - {home_key}:
            raise CF.ConfigError("项目已有域登记在另一共享盘")
    else:
        target = home
    ready = joint_ready(sc, chosen, hs, pm, caps)
    if not home and len(ready) != len(ids):
        raise CF.ConfigError("请确认所选池都有在用主机，并请管理员升级池内所有 worker")
    result = {"home": target, "pools": list(ready), "hosts": {h: p for p, pc in ready.items() for h in pc["active_hosts"]},
              "configs": list(ready.values()), "actor": actor}
    if root is not None or jobs is not None or env_from is not None:
        from .queuectl import joint_fences
        result["fences"] = joint_fences(result, root or "", jobs or "", env_from=env_from)
    return result


def domain_reg_homes(project: str, snap: dict | None = None, root: str | None = None, jobs: str | None = None) -> dict[tuple, str]:
    """联合索引和全局快照里，项目 project 的域登记（hosts/domain/shared）在哪几块盘上：{home_key: worker_home}。
    给了 jobs 只看这条清单（root 给了按 same_list 比，没给按清单相对路径比）。"""
    snap = snapshot() if snap is None else snap
    from . import joint
    nj = norm_path(jobs.strip()) if jobs and not root else None

    def hit(q: dict) -> bool:
        if q.get("project") != project:
            return False
        if root and jobs:
            return same_list(q, root, jobs)
        return nj is None or norm_path(str(q.get("jobs") or "")) == nj
    return {_dom_key(x["home"]): x["home"] for x in joint.reg_rows(snap, project)
            if x.get("host") == DOMAIN and x.get("home") and any(hit(q) for q in x.get("queues") or [])}


def domain_home(project: str, *, new: bool = False, root: str | None = None, jobs: str | None = None,
                snap: dict | None = None, scope: dict | None = None, joint: str | list[str] | None = None,
                hosts: list[dict] | None = None) -> str:
    """项目 project 的域在哪块共享盘（唯一实现，#671 B4）。一个项目的域登记只在一块盘上（总控 2026-12-05 定，#699 方向 A）：
    - 看板上已有它的域登记：就是登记所在的那块盘。看、调已有清单（queue ls/par/retry/rm/move/kill、worker rm、页面撤回与搬走）都走它，不看眼下的可用算力；
      新建（new：queue new、worker add、搬进域）也只落在这块盘上，可用算力里已没有这块盘上的主机时报错，先撤掉或搬走旧的；
    - 还没有：按可用算力（domain_hosts），要都在同一块盘上。
    登记分在几块盘上（只会是快照没跟上时两次新建撞在一起）不猜：报错说清楚；看已有清单时给了 jobs、这条清单只在其中一块盘上的取那块，好把多出来的撤掉或搬走。
    定不了时报 ConfigError（调用方按 409 报）。"""
    snap = snapshot() if snap is None else snap
    if joint is not None:
        return joint_eligibility(project, joint, snap=snap)["home"]
    have = domain_reg_homes(project, snap)
    fix = f"先撤掉（labmon worker rm {DOMAIN} <目录> <清单> --project {project}）或搬到别的主机，刚撤的等下一轮采集（约 1 分钟）"
    if len(have) > 1:
        one = domain_reg_homes(project, snap, root, jobs) if jobs and not new else {}
        if len(one) == 1:
            return next(iter(one.values()))
        raise CF.ConfigError(f"项目 {project} 的{CF.DOMAIN_LABEL}登记分在几块共享盘上（{'、'.join(sorted(have.values()))}）：一个项目的域只能在一块盘上，"
                             f"{fix}" + (f"；清单 {jobs} 几块盘上都有，动不了" if jobs and not new else ""))
    if have and not new:
        return next(iter(have.values()))
    homes = {CF.home_key(h): h["worker_home"] for h in domain_hosts(project, scope=scope, hosts=hosts)}
    if have:
        hk, home = next(iter(have.items()))
        if hk in homes:
            return home
        raise CF.ConfigError(f"项目 {project} 的{CF.DOMAIN_LABEL}已登记在 {home}，可用算力里已没有这块盘上的主机"
                             + (f"（眼下在 {'、'.join(sorted(homes.values()))}）" if homes else "")
                             + f"：一个项目的域只能在一块盘上，要在别的盘上新建，{fix}")
    if not homes:
        raise CF.ConfigError(f"项目 {project} 的可用算力里没有共享盘上的主机（自用主机或借给它的主机），用不了域入口 {DOMAIN}：先在项目「管理 → 主机与队列 → 可用算力」勾上主机")
    if len(homes) > 1:
        raise CF.ConfigError(f"项目 {project} 能用的主机分在几个共享盘上（{'、'.join(sorted(homes.values()))}），域入口 {DOMAIN} 定不了是哪一个：直接登记到某一台主机")
    return next(iter(homes.values()))


def _borrow_sources(hid: str, bfor: set | None, hk: tuple, pool_map: dict[str, dict], regs: list[dict] | None, scope: _Scope) -> list[dict]:
    """直接借来的主机领哪几个池里的哪些项目（claim_sources 的借用那条）。"""
    out = []
    for pid, pcfg in pool_map.items():
        if CF.home_key({"id": pcfg["host_id"], "worker_home": pcfg["worker_home"]}) != hk:
            continue
        cand = {str(q["project"]) for x in regs or [] if x.get("host") == pcfg["host_id"] for q in x.get("queues") or []
                if q.get("shared") == pid and q.get("project")}
        ps = sorted(p for p in cand if (bfor is None or p in bfor) and _proj_member(p, pcfg) and hid in (scope(p).get("borrowed_hosts") or ()))
        if ps:
            out.append({"pool": pid, "projects": ps})
    return out


POOL_NOT_MEMBER = "项目主人已不是这个算力池的成员，池内各台不再认领；在跑的行照常跑完，要接着跑请换到自己能用的主机"


def _member_projects(pcfg: dict, regs: list[dict] | None) -> list[str] | None:
    """池内成员领这个池的哪些项目（claim_sources 用，#671 PR4a）：池里的共享清单都是成员（_proj_member）的项目时不限（None，新交的不等下一轮）；
    有项目主人已被移出成员的（迁移前就移出、或交了以后才移出），只列成员的项目：worker add 时核过成员，这里把“之后被移出”也挡住，
    与以前整条调度时 pool.tick 不给非成员落机同一口径。"""
    projs = {str(q["project"]) for x in regs or [] if x.get("host") == pcfg["host_id"] for q in x.get("queues") or []
             if q.get("shared") == pcfg["id"] and q.get("project")}
    ok = {p for p in projs if _proj_member(p, pcfg)}
    return None if ok == projs else sorted(ok)


def member_block(pid: str, project: str, pool_map: dict[str, dict] | None = None) -> str | None:
    """项目页共享车道的等待原因（collect 用）：项目主人已不是池 pid 的成员时池内各台不领它，返回 POOL_NOT_MEMBER；是成员或池已不在为 None。"""
    try:
        pcfg = (CF.pools() if pool_map is None else pool_map).get(pid)
    except CF.ConfigError:
        return None
    return POOL_NOT_MEMBER if pcfg and not _proj_member(str(project), pcfg) else None


# ---------- 成员、池主机与权限查询 ----------
def member(who: CF.Actor, pid: str | None = None, pool_map: dict[str, dict] | None = None) -> bool:
    """who 是否为共有池成员：pid 给定时核指定池，未给时核是否属于至少一个共有池。管理员仅能使用实验室池和本人池。"""
    pm = CF.pools() if pool_map is None else pool_map
    if pid is not None:
        p = pm.get(pid)
        return bool(p and may_use_pool(who, p))
    return any(may_use_pool(who, p) for p in pm.values())


def may_use_pool(who: CF.Actor | None, pool: dict) -> bool:
    """入口、项目算力范围和认领共用。无主项目只用实验室池。"""
    if who is None:
        return not pool.get("owner")
    if who.role == "admin":
        return U.can_manage_pool(who, pool)
    return U._pool_member_account(who.name.lower(), pool)


def pool_visible(who: CF.Actor, pool: dict) -> bool:
    """只读列表、历史和排队共用，不能据此授予入池或管理权。"""
    return U.full_view(who) or may_use_pool(who, pool)


def user_pools(who: CF.Actor, pool_map: dict[str, dict] | None = None) -> dict[str, dict]:
    """who 有权使用的所有共有池 {pid: cfg}（管理员为实验室池和本人池，普通用户为自己加入的池）。"""
    pm = CF.pools() if pool_map is None else pool_map
    return {pid: p for pid, p in pm.items() if may_use_pool(who, p)}


def user_pool_hosts(who: U.Ident, pool_map: dict[str, dict] | None = None) -> set[str]:
    """who 所属共有池中的所有常驻主机 id 集合（供只读查看与状态/拟合开放）。"""
    return {hid for p in user_pools(who, pool_map).values() for hid in p["hosts"]}


def exclusive_pool(hid: str, pool_map: dict[str, dict] | None = None) -> dict | None:
    """主机 hid 若属于某个 exclusive=True 的共有池，返回该池配置 dict；否则返回 None。"""
    p = CF.host_pool(hid, pool_map)
    return p if p and p.get("exclusive", True) else None


def locate(root: str, jobs: str, snap: dict | None = None, pid: str | None = None) -> str:
    """`labmon worker rm pool[:<id>]` 定位这条清单登记在哪个池入口（池伪主机 id）：池里的清单只登记在池的共享队列（#671 PR4a）。"""
    snap = snapshot() if snap is None else snap
    want_phid = pool_host_id(pid) if pid else None
    for x in (snap or {}).get("regs") or []:
        xh = x.get("host")
        if is_pool_id(xh) and (want_phid is None or xh == want_phid) and any(same_list(q, root, jobs) for q in x.get("queues") or []):
            return xh
    return want_phid or POOL


def reg_home(hid: str, root: str | None = None, jobs: str | None = None, snap: dict | None = None) -> str | None:
    """从快照 regs 里查目标主机/池入口 hid（优先精确匹配 root+jobs）对应的共享域 worker_home；找不到返回 None。
    用于强制删除命名池后，按残留登记的共享域精准代办 worker rm，避免跨共享域误连。"""
    snap = snapshot() if snap is None else snap
    fallback = None
    for x in (snap or {}).get("regs") or []:
        if str(x.get("host") or "") != str(hid):
            continue
        h = x.get("home") or None
        if root and jobs and any(same_list(q, root, jobs) for q in x.get("queues") or []):
            return h
        if fallback is None and h:
            fallback = h
    return fallback


def _has_override(st: dict, kind: str, t: float, *, skip_target: str | tuple[str, ...] | None = None) -> bool:
    skip = (skip_target,) if isinstance(skip_target, str) else tuple(skip_target or ())
    for o in st.get("overrides") or []:
        if o.get("kind") != kind:
            continue
        if skip and o.get("target") in skip:
            continue
        until = o.get("until")
        if until is None or until > t:
            return True
    return False


def _proj_member(pid_proj: str, pcfg: dict) -> bool:
    """按项目主人核入池资格，无主项目归实验室管理员。"""
    return may_use_pool(PJ._scope_actor(pid_proj), pcfg)


def _pool_entry(pcfg: dict, pool_map: dict[str, dict]) -> str:
    """对外展示的提交入口：全配置仅 1 个池时用默认入口 pool，多池时用 pool:<id>（或 pool）。"""
    return POOL if len(pool_map) <= 1 else pcfg["host_id"]


def tell_saved(pcfg: dict, *, create: bool, old_pool: dict | None = None,
               old_pools: dict[str, dict] | None = None, snap: dict | None = None) -> None:
    """共有池新建/修改成功后，经 records.tell 通知相关未归档项目的实验会话（#249）：
    仅通知项目主人有入池资格的未归档项目，严格不向非成员项目泄露；
    改池移除原成员时，若其名下未归档项目此刻在原池仍有没跑完的清单，仅发送脱敏提示告知原池已调整。"""
    try:
        pm = CF.pools()
    except CF.ConfigError:
        pm = {pcfg["id"]: pcfg}
    entry = _pool_entry(pcfg, pm)
    action = "新建" if create else "修改"
    hosts_txt = "、".join(pcfg["hosts"])
    if pcfg.get("exclusive", True):
        msg = f"{action}了共有算力池「{pcfg['label']}」（入口 {entry}，主机：{hosts_txt}，独占模式）：后续清单请改投 {entry}"
    else:
        msg = f"{action}了共有算力池「{pcfg['label']}」（入口 {entry}，主机：{hosts_txt}，开放模式）：可经 {entry} 提交，也可直投池内单机"
    # 独占池新增或改变投递入口时需要会话改投，仅改名称、配色等说明不打断等待。
    reroute = pcfg.get("exclusive", True) and (
        not old_pool or not old_pool.get("exclusive", True) or set(pcfg["hosts"]) != set(old_pool["hosts"])
        or entry != _pool_entry(old_pool, old_pools or {pcfg["id"]: old_pool})
    )
    active_projs: set[str] = set()
    if not create and old_pool:
        _, active_projs = _scan_pool_activity(pcfg["id"], snap=snap, pool_map=old_pools or {pcfg["id"]: old_pool})
    for proj_id in PJ.project_ids():
        if _proj_member(proj_id, pcfg):
            tell(proj_id, "pool", msg, quiet=not reroute)
        elif not create and old_pool and proj_id in active_projs and _proj_member(proj_id, old_pool):
            old_entry = _pool_entry(old_pool, old_pools or {pcfg["id"]: old_pool})
            tell(proj_id, "pool", f"共有算力池「{old_pool['label']}」（{old_entry}）已调整，当前账号已不在该池成员列表，请检查原池里还没跑完的清单")


def tell_removed(old_pool: dict, *, old_pools: dict[str, dict] | None = None) -> None:
    """共有池删除成功后，经 records.tell 仅通知原池成员或管理员名下未归档项目（#249）。"""
    old_entry = _pool_entry(old_pool, old_pools or {old_pool["id"]: old_pool})
    hosts_txt = "、".join(old_pool["hosts"])
    msg = f"移除了共有算力池「{old_pool['label']}」（原入口 {old_entry}，原主机：{hosts_txt}）：后续请改投其他可用主机或算力池"
    for proj_id in PJ.project_ids():
        if _proj_member(proj_id, old_pool):
            tell(proj_id, "pool", msg)


def _disk_gated(st: dict | None) -> bool:
    return bool(((st or {}).get("disk_gate") or {}).get("on"))


_DISK_WAIT = ("disk_gate", "匹配主机的磁盘闸门已触发，等待恢复")


def _sched_gpus(st: dict | None) -> list[dict]:
    if not st:
        return []
    return admission_info(st.get("info") or {}, st.get("gpu_procs_ok")).get("gpus") or []


def _host_gpu_card_flags(st: dict) -> dict:
    """提取一台在线主机每张物理卡的阻塞/留卡/独占/外部占用集合（_free_gpu_count、_card_sched_free_mb 与 _pool_next_free_ts 共用唯一实现，#1151）。"""
    gs = _sched_gpus(st)
    room = cast(dict, st.get("room")) if isinstance(st.get("room"), dict) else {}
    owner_raw = room.get("owner")
    owner_vals = owner_raw.keys() if isinstance(owner_raw, dict) else (owner_raw or ())
    owner_set = {str(x) for x in owner_vals if x is not None}
    unacct_set = {str(x) for x in (room.get("unacct") or ()) if x is not None}
    ka_stuck = (st.get("keepalive") or {}).get("stuck") if isinstance(st.get("keepalive"), dict) else None
    gpu_busy = cast(dict, st.get("gpu_busy")) if isinstance(st.get("gpu_busy"), dict) else {}
    u2i = {str(g.get("uuid")): (g.get("i") if g.get("i") is not None else pos)
           for pos, g in enumerate(gs) if isinstance(g, dict) and g.get("uuid") is not None}
    held_u: set[str] = set()
    held_idx: set[str] = set()
    hold_all = _disk_gated(st)
    # 留卡排空（原始 holds/gholds 含 excl=="host" 与脱敏 hold_summary）统一复用唯一实现 users.room_hold_summary，
    # 同时合并 room.hold_summary 以覆盖管理员 exclude_projs 视图中已从原始 holds/gholds 剥离的隐藏项，保证三视角 1:1 等价
    hold_items: list = list(room.get("hold_summary") or ())
    if room.get("holds") or room.get("gholds"):
        hold_items.extend(U.room_hold_summary(st, set(), show_others=True))
    for hs in hold_items:
        if not isinstance(hs, dict):
            continue
        cards = hs.get("cards") or ()
        if hs.get("all_cards") or hs.get("excl") == "host" or "*" in cards:
            hold_all = True
            break
        held_u.update(str(c) for c in cards if c)
        for ci in hs.get("card_indices") or ():
            if isinstance(ci, int) and not isinstance(ci, bool):
                held_idx.add(str(ci))
    busy: set[str] = set()
    excl_u: set[str] = set()
    ext_u: set[str] = set()
    host_excl_run = False
    for j in st.get("running") or []:
        if isinstance(j, dict) and not U.job_is_hold(j):
            if j.get("excl") == "host":
                host_excl_run = True
            jus = [str(u) for u in (j.get("gpus") or ()) if u is not None]
            busy.update(jus)
            if j.get("excl"):
                excl_u.update(jus)
    for j in st.get("external") or []:
        if isinstance(j, dict) and not U.job_is_hold(j):
            jus = [str(u) for u in (j.get("gpus") or ()) if u is not None]
            busy.update(jus)
            excl_u.update(jus)
            ext_u.update(jus)
    for g in st.get("gpu_procs") or []:
        if not isinstance(g, dict) or g.get("uuid") is None:
            continue
        uu = str(g["uuid"])
        own_k = g.get("owner")
        if own_k != "keepalive" or ka_card_stuck(ka_stuck, u2i.get(uu)):
            busy.add(uu)
            if own_k not in ("job", "other_job"):
                excl_u.add(uu)
                ext_u.add(uu)
    return {
        "gs": gs,
        "hold_all": hold_all,
        "host_excl_run": host_excl_run,
        "hard_u": owner_set | unacct_set | held_u,
        "hard_idx": owner_set | unacct_set | held_idx,
        "busy_u": busy,
        "excl_u": excl_u,
        "ext_u": ext_u,
        "ka_stuck": ka_stuck,
        "gpu_busy": gpu_busy,
    }


def _card_ka_stuck(g: dict, pos: int, gpu_busy: dict, ka_stuck: object) -> bool:
    uu = str(g["uuid"]) if g.get("uuid") is not None else ""
    idx = g.get("i") if g.get("i") is not None else pos
    bobj = gpu_busy.get(uu) or gpu_busy.get(str(idx)) or {}
    has_ka = bool(g.get("ka") or (isinstance(bobj, dict) and bobj.get("ka") is not None))
    return bool(has_ka and ka_card_stuck(ka_stuck, idx))


def _free_gpu_count(st: dict, fl: dict | None = None) -> int:
    """一台在线主机此刻空闲可调度的 GPU 卡数（不含占位与可控保活；同步排除 excl=='host' 整机独占、room.owner、room.unacct、
    keepalive.stuck、原始 room.holds/gholds 与脱敏 room.hold_summary，与 worker.pure.idle_gpu_cards 及 common.js:hostGpuCards 严格 1:1 同口径）。"""
    fl = _host_gpu_card_flags(st) if fl is None else fl
    gs = fl["gs"]
    if not gs or fl["hold_all"] or fl["host_excl_run"]:
        return 0
    blocked = fl["busy_u"] | fl["hard_u"]
    hard_idx = fl["hard_idx"]
    free_n = 0
    for pos, g in enumerate(gs):
        if not isinstance(g, dict):
            continue
        uu = str(g["uuid"]) if g.get("uuid") is not None else ""
        idx = g.get("i") if g.get("i") is not None else pos
        if g.get("unacct_paused") or (uu and uu in blocked) or str(idx) in hard_idx:
            continue
        if _card_ka_stuck(g, pos, fl["gpu_busy"], fl["ka_stuck"]):
            continue
        free_n += 1
    return free_n


SHAREABLE_MIN_MB = 4096  # 在跑可拼卡最低可分配显存门槛（4 GiB，与前端 POOL_SHARE_MIN_MB 同口径）


def _host_sched_free_cards(st: dict, fl: dict | None = None) -> list[tuple[bool, int]]:
    """列举一台在线非 drain 主机所有可调度卡的 (is_busy, avail_mb)（_card_sched_free_mb 与 _pool_card_free_stats 共用唯一实现，#1151/#1238）。
    与 _free_gpu_count 共用 _host_gpu_card_flags，优先采用 worker 权威记账 room.gpus（已扣减在跑任务显存记账、keep 与 vram_cap），
    并复用 worker.keepalive.ka_reclaim_vram 加回放行前可由 worker 停止的保活显存（受物理总显存扣 keep/unacct 与 vram_cap 封顶）；
    排除整机独占、独占卡、已占 MPS 卡、留卡排空、owner/unacct 与卡住的保活；在跑卡无法证实余量时保守跳过。"""
    fl = _host_gpu_card_flags(st) if fl is None else fl
    gs = fl["gs"]
    if not gs or fl["hold_all"] or fl["host_excl_run"]:
        return []
    hard_u, hard_idx = fl["hard_u"], fl["hard_idx"]
    busy_u, excl_u = fl["busy_u"], fl["excl_u"]
    room_raw = st.get("room")
    has_room = isinstance(room_raw, dict)
    room = cast(dict, room_raw) if has_room else {}
    rg_raw = room.get("gpus")
    rk_raw = room.get("keep")
    rc_raw = room.get("vram_cap")
    room_gpus = rg_raw if isinstance(rg_raw, dict) else None
    room_keep = rk_raw if isinstance(rk_raw, dict) else {}
    room_cap = rc_raw if isinstance(rc_raw, dict) else {}
    ka_rec = ka_reclaim_vram(st)
    ka_st_raw = st.get("keepalive")
    ka_st = cast(dict, ka_st_raw) if isinstance(ka_st_raw, dict) else {}
    ka_nonrec: dict[str, float] = {}
    if ka_st.get("ctl") is False:
        for proc in st.get("gpu_procs") or ():
            if isinstance(proc, dict) and proc.get("owner") == "keepalive" and proc.get("uuid") is not None:
                mb = _num_or_none(proc.get("mb"))
                if mb is not None and mb > 0:
                    uu_p = str(proc["uuid"])
                    ka_nonrec[uu_p] = ka_nonrec.get(uu_p, 0.0) + mb
    cards: list[tuple[bool, int]] = []
    for pos, g in enumerate(gs):
        if not isinstance(g, dict):
            continue
        uu = str(g["uuid"]) if g.get("uuid") is not None else ""
        idx = g.get("i") if g.get("i") is not None else pos
        if g.get("unacct_paused") or (uu and uu in hard_u) or str(idx) in hard_idx:
            continue
        if _card_ka_stuck(g, pos, fl["gpu_busy"], fl["ka_stuck"]):
            continue
        is_busy = bool(uu and uu in busy_u)
        if is_busy and (uu in excl_u or g.get("backend") == "mps" or g.get("exclusive") or g.get("excl")):
            continue
        tot = _num_or_none(g.get("total"))
        cap_v = _num_or_none(room_cap.get(uu)) if (has_room and uu) else None
        keep_v = _num_or_none(room_keep.get(uu)) if (has_room and uu) else None
        unacct_v = _num_or_none(g.get("unacct_mb"))
        avail_f: float | None = None
        if room_gpus is not None and uu and uu in room_gpus:
            rv = _num_or_none(room_gpus.get(uu))
            if rv is None or rv < 0:
                continue
            ka_mb = float(ka_rec.get(uu, 0.0))
            avail_f = rv + ka_mb
            if ka_mb > 0:
                ceil_v: float | None = None
                if tot is not None and tot > 0:
                    ceil_v = max(0.0, tot - max(0.0, keep_v or 0.0) - max(0.0, unacct_v or 0.0))
                if cap_v is not None and cap_v > 0:
                    ceil_v = cap_v if ceil_v is None else min(ceil_v, cap_v)
                if ceil_v is not None:
                    avail_f = min(avail_f, max(rv, ceil_v))
        elif not is_busy:
            # 仅对空闲卡在缺少 room.gpus[uu] 时按 min(total, vram_cap) - keep - unacct - 不可停保活 保守估算；
            # 在跑拼卡无 worker 显存记账时绝不按物理 used 虚报，保守跳过
            if tot is None or tot <= 0:
                continue
            eff_tot = min(tot, cap_v) if (cap_v is not None and cap_v > 0) else tot
            avail_f = max(0.0, eff_tot - max(0.0, keep_v or 0.0) - max(0.0, unacct_v or 0.0) - ka_nonrec.get(uu, 0.0))
        else:
            continue
        cards.append((is_busy, max(0, int(math.floor(avail_f)))))
    return cards


def maintaining(host: dict) -> bool:
    m = host.get("maintenance")
    return m.get("state") != "idle" if isinstance(m, dict) and m else bool(m)


class IdleCapacity(NamedTuple):
    """同一台主机的空卡数与已知可放显存。无显存门槛的长排队提示只看卡数。"""
    free: int
    mb: list[int]

    def match(self, n: int, need: float) -> int:
        count = sum(v >= need for v in self.mb) if need else self.free
        return count if count >= n else 0


def idle_capacity(st: dict, flags: dict) -> IdleCapacity:
    mb = [v for busy, v in _host_sched_free_cards(st, flags) if not busy]
    return IdleCapacity(_free_gpu_count(st, flags), mb)


def _card_sched_free_mb(st: dict, fl: dict | None = None) -> int | None:
    """一台在线非 drain 主机所有可调度卡（含空闲卡与非独占拼卡）的最大单卡可用显存（MiB，向下取整，#1151）。"""
    vals = [mb for _, mb in _host_sched_free_cards(st, fl=fl)]
    return max(vals) if vals else None


def _pool_gpu_models(pcfg: dict, by_host: dict[str, dict], hviews: list[dict]) -> list[dict]:
    """汇总池内在线未归还成员主机的 GPU 卡型与单卡显存容量（#1151）：
    返回 [{"name": 原始型号名, "total_mb": 单卡总显存 MiB, "count": 张数}, ...]（按张数降序）。"""
    online_ids = {str(h["id"]) for h in hviews if h.get("online") and not h.get("returned")}
    buckets: dict[tuple[str, int], list] = {}
    for hid in pcfg.get("hosts") or []:
        if str(hid) not in online_ids:
            continue
        st = (by_host.get(str(hid)) or {}).get("status")
        gs = ((st.get("info") or {}).get("gpus") or []) if isinstance(st, dict) else []
        for g in gs:
            if not isinstance(g, dict):
                continue
            name = str(g.get("name") or "").strip()
            tot_v = _num_or_none(g.get("total"))
            tot_mb = int(round(tot_v)) if (tot_v is not None and tot_v > 0) else 0
            if not name and tot_mb <= 0:
                continue
            gb_key = int(round(tot_mb / 1024.0)) if tot_mb > 0 else 0
            k = (name, gb_key)
            if k not in buckets:
                buckets[k] = [name, tot_mb, 1]
            else:
                buckets[k][2] += 1
                if tot_mb > buckets[k][1]:
                    buckets[k][1] = tot_mb
    rows = [{"name": nm, "total_mb": mb, "count": cnt} for nm, mb, cnt in buckets.values()]
    rows.sort(key=lambda r: (-int(r["count"]), -int(r["total_mb"]), str(r["name"])))
    return rows


def _pool_card_free_stats(
    pcfg: dict, by_host: dict[str, dict], hviews: list[dict],
    flags_by_host: dict[str, dict] | None = None,
) -> tuple[int | None, int, int | None]:
    """统计池内在线、未归还、非 drain 成员主机的单卡最大可用显存与在跑可拼卡余量（唯一实现，#1151/#1238）：
    返回 (max_card_free_mb, shareable_cards, shareable_max_free_mb)；
    复用 _host_sched_free_cards（含可回收保活显存），在跑可拼卡要求非独占/未锁卡且余量 >= SHAREABLE_MIN_MB（4 GiB）。"""
    sched_ids = {str(h["id"]) for h in hviews if h.get("online") and not h.get("returned") and not h.get("drain")}
    best_all: int | None = None
    share_n = 0
    best_share: int | None = None
    for hid in pcfg.get("hosts") or []:
        hid_s = str(hid)
        if hid_s not in sched_ids:
            continue
        st = (by_host.get(hid_s) or {}).get("status")
        if not isinstance(st, dict):
            continue
        fl = flags_by_host.get(hid_s) if flags_by_host is not None else None
        for is_busy, avail in _host_sched_free_cards(st, fl=fl):
            if best_all is None or avail > best_all:
                best_all = avail
            if is_busy and avail >= SHAREABLE_MIN_MB:
                share_n += 1
                if best_share is None or avail > best_share:
                    best_share = avail
    return best_all, share_n, best_share


def _pool_max_card_free_mb(pcfg: dict, by_host: dict[str, dict], hviews: list[dict],
                           flags_by_host: dict[str, dict] | None = None) -> int | None:
    """计算池内在线、未归还、非 drain 成员主机上可调度卡的最大单卡可用显存（MiB，#1151）。"""
    return _pool_card_free_stats(pcfg, by_host, hviews, flags_by_host=flags_by_host)[0]


def _build_host_eta_index(
    st: dict, t: float,
) -> tuple[dict[tuple[str, str, str, str], float], dict[tuple[str, str], list[tuple[str, str, float]]], dict[tuple[str, str], set[tuple[str, str]]], dict[tuple[str, str, str], dict]]:
    """为单台主机预建运行任务 ETA 索引：精确 (project, root, queue, name) 键、带清单身份的 (project, name) 候选表、全部在跑同名任务清单身份集（防无 t1 车道漏判 prog 歧义）及含 project 键的 queues.dur 索引（#1151）。"""
    plan_exact: dict[tuple[str, str, str, str], float] = {}
    plan_by_pn: dict[tuple[str, str], list[tuple[str, str, float]]] = {}
    run_lqs_by_pn: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for j in st.get("running") or ():
        if isinstance(j, dict) and j.get("name") and not U.job_is_hold(j):
            jp = str(j.get("project") or "")
            jn = str(j["name"])
            jr, jq = str(j.get("root") or ""), str(j.get("queue") or "")
            if jr or jq:
                run_lqs_by_pn.setdefault((jp, jn), set()).add((jr, jq))
    plan = st.get("plan")
    lanes = plan.get("lanes") if isinstance(plan, dict) else None
    for ln in (lanes if isinstance(lanes, list) else ()):
        if not isinstance(ln, dict):
            continue
        lp = str(ln.get("project") or "")
        lr = str(ln.get("root") or "")
        lq = str(ln.get("queue") or "")
        for pj in ln.get("jobs") or ():
            if not isinstance(pj, dict) or not pj.get("run") or not pj.get("name"):
                continue
            jn = str(pj["name"])
            if lr or lq:
                run_lqs_by_pn.setdefault((lp, jn), set()).add((lr, lq))
            tv = _num_or_none(pj.get("t1"))
            if tv is None or tv <= t:
                continue
            if lp and lr and lq:
                plan_exact.setdefault((lp, lr, lq, jn), tv)
            plan_by_pn.setdefault((lp, jn), []).append((lr, lq, tv))
    dur_idx: dict[tuple[str, str, str], dict] = {}
    for q in st.get("queues") or ():
        if isinstance(q, dict) and q.get("root") and q.get("jobs") and isinstance(q.get("dur"), dict):
            dur_idx[(str(q.get("project") or ""), str(q["root"]), str(q["jobs"]))] = q["dur"]
    return plan_exact, plan_by_pn, run_lqs_by_pn, dur_idx


def _job_eta_ts(
    j: dict, st: dict, t: float, *,
    eta_idx: tuple[dict[tuple[str, str, str, str], float], dict[tuple[str, str], list[tuple[str, str, float]]], dict[tuple[str, str], set[tuple[str, str]]], dict[tuple[str, str, str], dict]] | None = None,
) -> float | None:
    """读取单条在跑任务的未来预计结束时刻（严格核验完整任务身份防跨清单/跨项目串任务，无有效未来估计返回 None，#1151）：
    - 完整 (project, root, queue, name) 优先命中 plan.lanes 精确车道，防上游按 (project, name) 匹配的 prog 覆盖；
    - 其次复核 renew.eta_of（存在多清单同名在跑任务或 prog 清单身份冲突时拒绝使用，即使另一车道 t1 为空亦不漏判歧义）；
    - 再复核同 (project, root, queue) 的 queues.dur 与 est_min；仅在身份确实缺失且不与已知字段冲突的唯一候选时允许降级。"""
    def _valid(v: object) -> float | None:
        fv = _num_or_none(v)
        return fv if (fv is not None and fv > t) else None

    jname = str(j.get("name") or "")
    jproj = str(j.get("project") or "")
    jroot = str(j.get("root") or "")
    jq = str(j.get("queue") or "")
    plan_exact, plan_by_pn, run_lqs_by_pn, dur_idx = _build_host_eta_index(st, t) if eta_idx is None else eta_idx
    if jname and jproj and jroot and jq:
        exact_tv = plan_exact.get((jproj, jroot, jq, jname))
        if exact_tv is not None:
            return exact_tv
    cand = _valid(RN.eta_of(j))
    if cand is not None:
        prog_raw = j.get("prog")
        prog_obj = prog_raw if isinstance(prog_raw, dict) else {}
        p_root = str(prog_obj.get("root") or "")
        p_q = str(prog_obj.get("queue") or "")
        root_conflict = bool(jroot and p_root and p_root != jroot)
        q_conflict = bool(jq and p_q and p_q != jq)
        # 同项目下若存在多条不同清单的同名在跑任务（含 plan t1 缺失的车道），无清单身份的 prog 不可信，拒绝串用
        distinct_lqs = run_lqs_by_pn.get((jproj, jname), set()) if (jproj and jname) else set()
        ambiguous_prog = len(distinct_lqs) > 1 and not (p_root and p_q)
        if not root_conflict and not q_conflict and not ambiguous_prog:
            return cand
    if jname and (not jroot or not jq):
        # 仅当历史记录确实缺少 root 或 queue，且所有已知字段均一致的候选唯一时允许有限兜底
        cands = [
            tv for lr, lq, tv in plan_by_pn.get((jproj, jname), ())
            if (not jroot or not lr or lr == jroot) and (not jq or not lq or lq == jq)
        ]
        if len(cands) == 1:
            return cands[0]
    dur_map = dur_idx.get((jproj, jroot, jq)) if jname and jroot and jq else None
    return _duration_eta(j, dur_map, t)


def _duration_eta(j: dict, dur_map: dict | None, t: float) -> float | None:
    """校准时长优先于清单初估。展示传入零以保留真实超时，空卡预测只取未来时刻。"""
    t0 = _num_or_none(j.get("t0"))
    if t0 is None:
        return None
    d = dur_map.get(j.get("name")) if isinstance(dur_map, dict) else None
    for value in (d.get("min") if isinstance(d, dict) else None, j.get("est_min")):
        minutes = _num_or_none(value)
        if minutes is not None and minutes > 0:
            ts = t0 + minutes * 60
            if math.isfinite(ts) and ts > t:
                return ts
    return None


def _pool_next_free_ts(pcfg: dict, by_host: dict[str, dict], hviews: list[dict], t: float,
                       flags_by_host: dict[str, dict] | None = None) -> int | None:
    """满载（sched_free_gpus == 0）时计算池内预计最早空出首张可调度卡的时刻（向上取整保证严格晚于 t，#1151）：
    同卡多任务取最晚结束时刻，任一任务无有效未来估计或卡上存在未知外部进程/留卡/锁卡时忽略该卡，绝不胡编。"""
    sched_ids = {str(h["id"]) for h in hviews if h.get("online") and not h.get("returned") and not h.get("drain")}
    cands: list[float] = []
    for hid in pcfg.get("hosts") or []:
        hid_s = str(hid)
        if hid_s not in sched_ids:
            continue
        st = (by_host.get(hid_s) or {}).get("status")
        if not isinstance(st, dict):
            continue
        fl = flags_by_host.get(hid_s) if flags_by_host is not None else None
        fl = _host_gpu_card_flags(st) if fl is None else fl
        gs = fl["gs"]
        if not gs or fl["hold_all"]:
            continue
        runs = [j for j in (st.get("running") or []) if isinstance(j, dict) and not U.job_is_hold(j)]
        if not runs:
            continue
        eta_idx = _build_host_eta_index(st, t)
        hard_u, hard_idx, ext_u = fl["hard_u"], fl["hard_idx"], fl["ext_u"]
        for pos, g in enumerate(gs):
            if not isinstance(g, dict):
                continue
            uu = str(g["uuid"]) if g.get("uuid") is not None else ""
            idx = g.get("i") if g.get("i") is not None else pos
            if g.get("unacct_paused") or (uu and (uu in hard_u or uu in ext_u)) or str(idx) in hard_idx:
                continue
            if _card_ka_stuck(g, pos, fl["gpu_busy"], fl["ka_stuck"]):
                continue
            card_jobs = [j for j in runs if j.get("excl") == "host" or (uu and uu in {str(u) for u in (j.get("gpus") or ()) if u is not None})]
            if not card_jobs:
                continue
            etas: list[float] = []
            ok = True
            for j in card_jobs:
                ev = _job_eta_ts(j, st, t, eta_idx=eta_idx)
                if ev is None:
                    ok = False
                    break
                etas.append(ev)
            if ok and etas:
                cands.append(max(etas))
    return int(math.ceil(min(cands))) if cands else None


def _pool_far_end(pid: str, by_host: dict, t: float) -> float | None:
    """只取能从桶唯一归到本池的项目。发布机可能在池外。"""
    slot = pool_host_id(pid)
    return max((end for plan in PV.far_plans(by_host.values())
                for _, targets, end in plan.scoped_ends()
                if targets == {slot} and end is not None and end > t), default=None)


def _pool_drain_stats(
    pid: str, pcfg: dict, by_host: dict[str, dict], hviews: list[dict], t: float,
    *, regs: list[dict] | tuple[dict, ...] = (),
) -> tuple[int | None, bool]:
    """计算池级推演清队参考时刻与 prep 标记（唯一实现，#1238）：
    合并 (1) 池内在线未归还成员主机的非 proxy、非 prep 推演车道（含本机直投与本机在跑，排除他池未认领积压）
    与 (2) 经 _PoolQueueIndex + _pool_queue_plan 收集的完整未截断本池共享清单积压推演（含他人未认领共享队列与同盘代理推演机），
    向上取整严格晚于 t；仅作明细抽屉整体拥挤度参考，零泄露他人项目或任务明细。"""
    by_host = PV.by_host(by_host)
    online_ids = {str(h["id"]) for h in hviews if h.get("online") and not h.get("returned")}
    max_t1 = _pool_far_end(pid, by_host, t)
    drain_prep = False
    for hid in pcfg.get("hosts") or []:
        hid_s = str(hid)
        if hid_s not in online_ids:
            continue
        st = (by_host.get(hid_s) or {}).get("status")
        if not isinstance(st, dict):
            continue
        plan = st.get("plan")
        lanes = plan.get("lanes") if isinstance(plan, dict) else None
        for ln in (lanes if isinstance(lanes, list) else ()):
            if not isinstance(ln, dict) or ln.get("proxy"):
                continue
            shared = ln.get("shared")
            is_shared = bool(shared)
            other_pool_shared = bool(shared and shared != pid)
            if ln.get("prep"):
                if not other_pool_shared:
                    drain_prep = True
                continue
            jobs = ln.get("jobs")
            if isinstance(jobs, list) and jobs:
                for j in jobs:
                    if not isinstance(j, dict) or U.job_is_hold(j):
                        continue
                    if is_shared and not j.get("run"):
                        continue
                    tv = _num_or_none(PV.queued_times(j, PV.clock_skew(by_host[hid_s])).get("t1"))
                    if tv is not None and tv > t and (max_t1 is None or tv > max_t1):
                        max_t1 = tv
            elif not is_shared:
                ev = _num_or_none(ln.get("end"))
                if ev is not None:
                    ev -= PV.clock_skew(by_host[hid_s])
                if ev is not None and ev > t and (max_t1 is None or ev > max_t1):
                    max_t1 = ev
    index = _PoolQueueIndex(pid, pcfg, list(regs), by_host)
    ordered_consumers, plan_shared, _, _ = _pool_queue_plan(index, by_host)
    prep_lanes: set[tuple[str, str]] = set()
    for _, st in ordered_consumers:
        for ln in (st.get("plan") or {}).get("lanes") or ():
            if isinstance(ln, dict) and ln.get("shared") == pid and ln.get("prep"):
                drain_prep = True
                prep_lanes.add((str(ln.get("project") or ""), _list_pk(ln.get("root"), ln.get("queue"))))
    for (p, pk, n), v in plan_shared.items():
        if v.get("hold") or is_hold(n) or (p, pk) in prep_lanes:
            continue
        if index._is_skipped(p, pk, n) or index._pool_lane_held(p, pk):
            continue
        tv = v.get("t1")
        if tv is not None and tv > t and (max_t1 is None or tv > max_t1):
            max_t1 = tv
    return (int(math.ceil(max_t1)) if max_t1 is not None else None), drain_prep


def _pool_util_24h(pcfg: dict, by_host: dict[str, dict], hviews: list[dict], metric: str = "d1") -> tuple[float | None, int]:
    """复用主机 busy 聚合池级近 24h 平均算力或占卡率（仅计覆盖 >= UTIL_24H_MIN_COV_S 的非 MPS 卡，避免新机假 0%，#1151）。
    0 卡主机直接跳过；busy 含显式卡号 i 时严格按 i 匹配、绝不退回位置重复取样。"""
    online_ids = {str(h["id"]) for h in hviews if h.get("online") and not h.get("returned")}
    d1s: list[float] = []
    covs: list[int] = []
    for hid in pcfg.get("hosts") or []:
        if str(hid) not in online_ids:
            continue
        e = by_host.get(str(hid)) or {}
        busy_list = [b for b in (e.get("busy") or []) if isinstance(b, dict)]
        if not busy_list:
            continue
        st = e.get("status")
        gs = ((st.get("info") or {}).get("gpus") or []) if isinstance(st, dict) else []
        if not gs:
            continue
        by_i = {b.get("i"): b for b in busy_list if b.get("i") is not None}
        has_idx = bool(by_i)
        for pos, g in enumerate(gs):
            if not isinstance(g, dict) or g.get("backend") == "mps":
                continue
            idx = g.get("i") if g.get("i") is not None else pos
            b = by_i.get(idx) if has_idx else (busy_list[pos] if pos < len(busy_list) else None)
            if not isinstance(b, dict):
                continue
            d1 = _num_or_none(b.get(metric))
            cov = _num_or_none(b.get(metric + "cov"))
            if d1 is not None and cov is not None and cov >= UTIL_24H_MIN_COV_S:
                d1s.append(d1)
                covs.append(int(round(cov)))
    if not d1s:
        return None, 0
    return round(sum(d1s) / len(d1s), 1), min(covs)


def _shared_stats(pid: str, pcfg: dict, by_host: dict[str, dict], regs: list[dict], *,
                  hviews: list[dict] | None = None, now: float | None = None,
                  raw_items: list[dict] | None = None, rows: PV.QueueRows | None = None) -> dict:
    """池卡上共享队列的统计（#581）：还没跑完的共享清单几条（lists：池共享目录下没空、没休眠的登记）、
    池内各台此刻认领着几行（claims {主机: 行数}，状态 running 里所在清单在 shared_lists 的）、
    同共享盘借来的主机认领着的（aid {台数 n, 行数 rows}，#671：只给数，池卡对池成员可见，不带借用人与主机名）、
    还没认领的积压共几行（backlog：各台 todo 里这个池的共享清单去掉在跑、冻结与待核验的，按项目、清单路径、任务名去重，几台都列也只算一次）。"""
    claims: dict[str, int] = {}
    aid = {"n": 0, "rows": 0}
    rows = rows or PV.QueueRows(by_host)
    for hid in sorted(by_host):
        st = (by_host.get(hid) or {}).get("status") or {}
        if not consumes(st, pid):
            continue
        # 与 same_list 同一判法（规整后的清单文件键），先算成集合：最坏规模下逐行逐条比对是 O(在跑 × 清单)，占满 tick 的大头
        mine = {path_key(list_path(x["root"], x["jobs"])) for x in st.get("shared_lists") or [] if x.get("pool") == pid and x.get("root") and x.get("jobs")}
        n = sum(1 for j in st.get("running") or [] if j.get("root") and j.get("queue") and path_key(list_path(j["root"], j["queue"])) in mine)
        if hid not in pcfg["hosts"]:
            if n:
                aid["n"] += 1
                aid["rows"] += n
        elif n:
            claims[hid] = n
    lists = sum(1 for x in regs or [] if x.get("host") == pcfg["host_id"] for q in x.get("queues") or []
                if q.get("shared") and not q.get("empty") and not q.get("sleeping"))
    out = {"lists": lists, "claims": claims, "backlog": rows.backlog.get(pid, 0), **({"aid": aid} if aid["n"] else {})}
    if raw_items is None:
        raw_all = _collect_pool_queue_items(pid, pcfg, by_host, regs, hviews=hviews, now=now)
        items, total_n = _rank_pool_items([dict(x) for x in raw_all])
    else:
        raw_all = raw_items
        items, total_n = _rank_pool_items([dict(x) for x in raw_all])
    out["items"] = items
    waiting = [x for x in raw_all if not U.job_is_hold(x)]
    joint = [x for x in waiting if x.get("joint")]
    out.update(queued_total=len(waiting) - len(joint), joint_eligible=len(joint),
               joint_waiting=sum(x.get("wait_pool") == pid for x in joint))
    if total_n > len(items):
        out["items_total"] = total_n
        out["items_truncated"] = True
    return out


_WAIT_BLOCKED_STATES = frozenset(("dep_fail", "miss", "lease", "nofit", "nofit_scratch", "dep", "paused"))
_WAIT_BLOCKED_PRIO = {"dep_fail": 0, "miss": 1, "lease": 2, "nofit": 3, "nofit_scratch": 3, "dep": 4, "paused": 5}


def _list_pk(root: str | None, queue: str | None) -> str:
    return WP.list_key(root, queue) if root and queue else ""


def _num_or_none(v: object) -> float | None:
    """有限非布尔数值读取唯一入口（复用 worker.pure._fin，#1151）。"""
    return float(cast(float, v)) if _fin(v) else None


def pool_gpu_stats(hviews: list[dict]) -> dict:
    """计算共有算力池的可调度空卡总数、最大单机空卡数与按单机卡数规格分布（pool.tick 与测试共用唯一实现，#889/#1120）：
    - sched_free_gpus：在线且未处于 drain/维护、未归还成员主机的可调度空闲 GPU 总数；
    - max_free_gpus：在线且未处于 drain/维护、未归还成员主机中的最大单机空闲 GPU 数；
    - gpu_specs：按单机物理卡数降序汇总未归还成员机的规格分布
      [{gpus, total, online, sched, drain, offline, free_hosts, max_free}, ...]。"""
    max_free = 0
    sched_free = 0
    by_n: dict[int, dict] = {}
    for h in hviews or []:
        if not isinstance(h, dict) or h.get("returned"):
            continue
        online = bool(h.get("online"))
        drain = bool(h.get("drain"))
        fg = int(h.get("free_gpus") or 0) if online else 0
        if online and not drain and not h.get("disk_gate"):
            sched_free += fg
            max_free = max(max_free, fg)
        ng = int(h.get("gpus") or 0)
        if ng <= 0:
            continue
        row = by_n.setdefault(ng, {
            "gpus": ng, "total": 0, "online": 0, "sched": 0,
            "drain": 0, "offline": 0, "free_hosts": 0, "max_free": 0,
        })
        row["total"] += 1
        if online:
            row["online"] += 1
            if drain:
                row["drain"] += 1
            elif not h.get("disk_gate"):
                row["sched"] += 1
                if fg > 0:
                    row["free_hosts"] += 1
                if fg > row["max_free"]:
                    row["max_free"] = fg
        else:
            row["offline"] += 1
    specs = [by_n[n] for n in sorted(by_n, reverse=True)]
    return {"max_free_gpus": max_free, "sched_free_gpus": sched_free, "gpu_specs": specs}


def _pool_known_links(by_host: dict) -> set[str]:
    known_links: set[str] = set()
    for e in by_host.values():
        st = (e or {}).get("status")
        if not isinstance(st, dict):
            continue
        for k in ("running", "waiting"):
            for j in st.get(k) or []:
                if isinstance(j, dict) and j.get("link"):
                    known_links.add(str(j["link"]))
    try:
        known_links |= set(PJ.project_ids())
    except Exception:  # noqa: BLE001 — 单测或未初始化项目库时优雅回退
        pass
    return known_links


class _PoolQueueIndex:
    """单次汇总使用的共享清单、活跃消费者与任务状态索引。"""

    def __init__(self, pid: str, pcfg: dict, regs: list[dict], by_host: _Hosts) -> None:
        self.pid = pid
        self.pool_hosts = [str(h) for h in pcfg.get("hosts") or []]
        self.known_links: set[str] = set()
        self.shared_pks: set[str] = set()
        self.other_shared_pks: set[str] = set()
        self._registrations(pid, pcfg, regs)
        self.consumers: list[tuple[str, dict]] = []
        self.fc_hosts: set[str] = set()
        self.run_pn_all: set[tuple[str, str]] = set()
        self.run_pn_nopk: set[tuple[str, str]] = set()
        self.run_pkn: set[tuple[str, str, str]] = set()
        self.skip_pn_all: set[tuple[str, str]] = set()
        self.skip_pn_nopk: set[tuple[str, str]] = set()
        self.skip_pkn: set[tuple[str, str, str]] = set()
        self.resume_rule: dict[tuple[str, str], dict] = {}
        self.renewing: set[tuple[str, str]] = set()
        self.todo_held_seen: dict[tuple[str, str], list[str | None]] = {}
        self.pool_host_set = set(self.pool_hosts)
        self._scan_hosts(pid, by_host)

    def _registrations(self, pid: str, pcfg: dict, regs: list[dict]) -> None:
        for x in regs or []:
            is_this_pool = x.get("host") == pcfg["host_id"]
            for q in x.get("queues") or []:
                if isinstance(q, dict) and q.get("shared") and q.get("root") and q.get("jobs"):
                    pk = _list_pk(q["root"], q["jobs"])
                    if not pk:
                        continue
                    if is_this_pool or q.get("shared") == pid:
                        self.shared_pks.add(pk)
                    else:
                        self.other_shared_pks.add(pk)

    def _scan_hosts(self, pid: str, by_host: _Hosts) -> None:
        for hid in sorted(by_host):
            e = by_host.get(hid) or {}
            st = e.get("status")
            if not isinstance(st, dict):
                continue
            if hid in self.pool_host_set:
                for sl in st.get("shared_lists") or []:
                    if isinstance(sl, dict) and sl.get("pool") and sl.get("pool") != pid:
                        pk = _list_pk(sl.get("root"), sl.get("jobs"))
                        if pk:
                            self.other_shared_pks.add(pk)
                for ln in st.get("todo") or []:
                    if isinstance(ln, dict) and ln.get("shared") and ln.get("shared") != pid:
                        pk = _list_pk(ln.get("root"), ln.get("queue"))
                        if pk:
                            self.other_shared_pks.add(pk)
            if e.get("error") or not e.get("worker_up"):
                continue
            if not consumes(st, pid) and not (pid == DOMAIN and st.get("joint_scope")):
                continue
            self.consumers.append((hid, st))
            for sl in st.get("shared_lists") or []:
                if isinstance(sl, dict) and sl.get("pool") == pid:
                    pk = _list_pk(sl.get("root"), sl.get("jobs"))
                    if pk:
                        self.shared_pks.add(pk)
                    if sl.get("fc"):
                        self.fc_hosts.add(hid)
            for j in st.get("running") or []:
                if not isinstance(j, dict) or not j.get("name"):
                    continue
                p, n = str(j.get("project") or ""), str(j["name"])
                pk = _list_pk(j.get("root"), j.get("queue"))
                if not pk and not (j.get("shared") or j.get("joint")):
                    continue
                self.run_pn_all.add((p, n))
                if pk:
                    self.run_pkn.add((p, pk, n))
                else:
                    self.run_pn_nopk.add((p, n))
            for ln in st.get("todo") or []:
                if not isinstance(ln, dict) or ln.get("shared") != pid:
                    continue
                p = str(ln.get("project") or "")
                pk = _list_pk(ln.get("root"), ln.get("queue"))
                if pk:
                    self.shared_pks.add(pk)
                h_raw = ln.get("held")
                if h_raw == "deadline" and renew_resume(st.get("overrides") or (), (e.get("renew") or {}).get("forecast_window")):
                    self.renewing.add((p, pk))
                if h_raw == "pool_pause":
                    # 同一车道有多个消费者，显示最早可能恢复的那台，单台仍须满足全部限制。
                    rule = target_pause_hit(st.get("overrides") or (), p, st.get("t"), pid)
                    old = self.resume_rule.get((p, pk))
                    if rule and (not old or (rule.get("until") or math.inf) < (old.get("until") or math.inf)):
                        self.resume_rule[p, pk] = rule
                self.todo_held_seen.setdefault((p, pk), []).append(str(h_raw) if h_raw else None)
                for n in list(ln.get("frozen") or ()) + list(ln.get("verify") or ()) + list(ln.get("claimed") or ()):
                    sn = str(n)
                    self.skip_pn_all.add((p, sn))
                    if pk:
                        self.skip_pkn.add((p, pk, sn))
                    else:
                        self.skip_pn_nopk.add((p, sn))

    def held_state(self, p: str, pk: str, held: str) -> str:
        return "paused" if held == "deadline" and (p, pk) in self.renewing else wait_state({"held": held})

    def _pool_lane_held(self, p: str, pk: str, fallback: str | None = None) -> str | None:
        """汇总多消费者对同一共享清单的 held 状态：仅清单级 paused（共享状态目录哨兵文件）单点即全池生效；
        单机/局部指令（pause / drain / deadline）仅当所有活跃消费者均被挡住时才算全池暂停。"""
        vals = self.todo_held_seen.get((p, pk))
        if not vals:
            return str(fallback) if fallback else None
        if "paused" in vals:
            return "paused"
        if all(vals):
            for pref in ("pause", "pool_pause", "drain", "deadline"):
                if pref in vals:
                    return pref
            return vals[0]
        return None

    def _is_skipped(self, p: str, pk: str, n: str) -> bool:
        if pk:
            return (p, pk, n) in self.run_pkn or (p, pk, n) in self.skip_pkn or (p, n) in self.run_pn_nopk or (p, n) in self.skip_pn_nopk
        return (p, n) in self.run_pn_all or (p, n) in self.skip_pn_all


def _held_why(held_v: str, rule: dict | None) -> str:
    if held_v == "paused":
        return "清单已暂停（状态目录有 paused），恢复后继续认领"
    if held_v == "pause":
        return "项目已暂停，恢复后继续认领"
    if held_v == "pool_pause":
        return ovr_text(rule) if rule else "管理员已暂停放行，恢复后继续认领"
    if held_v == "deadline":
        return "临近截止时间，暂不放行新任务"
    return "池内节点均已暂停放行，恢复后继续认领"


JOINT_NOFIT = frozenset(("nofit", *WP.JOINT_ERRORS))


def joint_spec_key(spec: list, rid: str, name: str) -> tuple:
    """硬件相同的任务共用诊断。依赖历史画像的任务须逐行、逐机核实。"""
    if len(spec) > 2 and spec[2] == "model":
        return ("model",)
    if spec[0] and not spec[1]:
        return ("profile", rid, name, spec[3] if len(spec) > 3 else None)
    return ()


def _profile_status(st: dict, check: tuple, count: int) -> str:
    _, rid, name, tag = check
    for lane in st.get("todo") or ():
        if lane.get("joint") == rid:
            req = (lane.get("requirements") or {}).get(name)
            if req and len(req) == 4 and req[:2] == [count, 0] and req[3] == tag:
                return req[2]
    return "unknown"


def _card_limits(st: dict) -> list:
    caps = (st.get("room") or {}).get("vram_cap") or {}
    return [_card_cap(dict(total=v, vram_cap=_num_or_none(caps.get(c.get("uuid")))))
            if (v := _num_or_none(c.get("total"))) else 0 for c in _sched_gpus(st)]


def scratch_guard(hosts: Collection[str], entries: dict) -> dict:
    """旧消费者会忽略尾注。清单正文只在远端可见时，由写入端在锁内逐行检查。"""
    if not hosts or any(WP.SCRATCH_CAP not in ((entries.get(h, {}).get("status") or {}).get("caps") or ()) for h in hosts):
        return {"scratch_unsupported": True}
    return {}


def limit_context(project: str, hosts: dict, pm: dict, entries: dict) -> dict:
    """已授权候选的紧凑规格。角色按原主人，远端还须复核生效版本。"""
    if not any(WP.active_limit(pm.get(pid, {}).get("max_job_min")) for pid in hosts.values()):
        return {}
    from .overview import job_limit_projects
    exempt = project in job_limit_projects(U._read()["users"], [project])
    targets = {}
    for hid, pid in hosts.items():
        e = entries.get(hid, {})
        st = e.get("status") or {}
        limit = WP.active_limit(pm.get(pid, {}).get("max_job_min"))
        rule = WP.job_policy(st, {"shared": pid})
        if not e.get("worker_up") or not CF.host_online(e) or st.get("job_limit_error") or WP.active_limit(rule.get("max_job_min")) != limit:
            continue
        if limit and (not limit_capable(e) or not st.get("job_limit_revision")
                      or WP.limit_exempt(rule, project) != exempt):
            continue
        targets[hid] = dict(pool=pid, limit=limit, revision=st.get("job_limit_revision"), cards=_card_limits(st))
    if not targets:
        raise CF.ConfigError("没有就绪的执行主机，请检查 worker 在线状态、版本和单格时长策略同步")
    return dict(job_limit=dict(project=project, exempt=exempt, targets=targets))


def capacity_overrun(entries, hosts, project, name, lower, source=None):
    """仅在超限下界本身足以排除该池时标出来源。"""
    job = dict(project=project, name=name, shared=source, admit_min=lower)
    return any(WP.job_block((entries.get(h) or {}).get("status") or {}, job) == "job_too_long" for h in hosts)


def joint_capacity(by_host: _Hosts, consumers: Collection[str], gpu_n: int | None, floor: float,
                   now: float, check: tuple = (), *, matched: list[str] | None = None, project: str | None = None, name: str | None = None,
                   admit_min: float | None = None, context: dict | None = None, source: str | None = None) -> tuple[str | None, str | None]:
    """按单机有效容量判定，可记录首台匹配的主机。临时占用和失联不能证明永久不足。"""
    if check == ("model",):
        return "model", WP.JOINT_ERRORS["model"]
    if not consumers:
        return None, None
    time_block = None
    unknown = offline = drain = missing = gated = False
    for h in consumers:
        e = by_host.get(h) or {}
        st = e.get("status") or {}
        if not e.get("worker_up") or not CF.host_online(e) or (context and h not in context["targets"]):
            offline = True
            continue
        totals = _card_limits(st) if gpu_n else []
        if gpu_n and (not totals or (len(totals) >= gpu_n and not all(totals))):
            unknown = True
        if gpu_n and not card_fit(totals, gpu_n, floor):
            continue
        if project:
            code = (WP.job_limit_hit(context["targets"][h]["limit"], context["exempt"], is_hold(name), admit_min)
                    if context else WP.job_block(st, dict(name=name, project=project, admit_min=admit_min, shared=source)))
            if code:
                time_block = code
                continue
        if _disk_gated(st):
            gated = True
            continue
        if gpu_n and check:
            profile = _profile_status(st, check, gpu_n)
            if profile != "history":
                missing |= profile == "profile"
                unknown |= profile != "profile"
                continue
        if not _has_override(st, "drain", now):
            if matched is not None:
                matched.append(h)
            return None, None
        drain = True
    if gated:
        return _DISK_WAIT
    if drain:
        return "drain", "匹配规格的主机正在排空"
    if offline:
        return "offline", "有允许的主机离线，等待恢复"
    if unknown:
        return "unknown", "显存画像尚未确认，请填写每卡 vram 或等待采集" if check else "部分主机规格尚未确认"
    if missing:
        return "profile", WP.JOINT_ERRORS["profile"]
    if time_block:
        return time_block, WP.wait_state_info(time_block)["why"] if time_block in WP.JOB_LIMIT_CODES else "等待调度策略同步"
    spec = f"同机 {gpu_n} 张卡" + (f"，每卡至少 {floor:g} GiB，另留 1 GiB" if floor else "")
    return "nofit", f"所有允许池均无匹配主机，需要{spec}"


def _pool_gpu_classifier(index: _PoolQueueIndex, by_host: _Hosts, hviews: list[dict] | None, now: float | None) -> _Classifier:
    pid = index.pid
    # 计算池成员机与在线借用代领机的单机卡数能力，用于区分「全池无匹配卡数主机 (no_host)」与「匹配主机维护 (drain) / 离线 (offline)」（#889）；
    # 池外借用代领机与带受限 shared_scope 的主机按任务所属 project 经唯一 consumes(st, pid, project) 过滤，防跨项目能力误算
    now_ts = float(now) if now is not None else util.now()
    member_caps: list[tuple[str, int, bool, bool, dict | None]] = []
    if hviews is not None:
        for hv in hviews:
            if not isinstance(hv, dict) or hv.get("returned"):
                continue
            hid = str(hv.get("id") or "")
            e = by_host.get(hid) or {}
            st = e.get("status") if isinstance(e.get("status"), dict) else None
            ng = int(hv.get("gpus") or 0)
            if st and admission_info(st.get("info") or {}, st.get("gpu_procs_ok")).get("gpu_blocked"):
                ng = 0
            member_caps.append((hid, ng, bool(hv.get("online")), bool(hv.get("drain")), st))
    else:
        for hid in index.pool_hosts:
            e = by_host.get(hid) or {}
            st = e.get("status") if isinstance(e.get("status"), dict) else None
            online = bool(e and not e.get("error") and e.get("worker_up"))
            drain = bool(online and st is not None and _has_override(st, "drain", now_ts))
            ng = len(_sched_gpus(st))
            member_caps.append((hid, ng, online, drain, st))
    aid_caps: list[tuple[str, int, bool, dict]] = []
    for hid, st in index.consumers:
        if hid in index.pool_host_set:
            continue
        ng = len(_sched_gpus(st))
        if ng > 0:
            aid_caps.append((hid, ng, _has_override(st, "drain", now_ts), st))

    def _member_allows(st: dict | None, project: str | None) -> bool:
        """在线池成员机默认承接本池全部项目；仅当其显式上报受限 shared_scope 时按 consumes(st, pid, project) 过滤。"""
        if not isinstance(st, dict) or not isinstance(st.get("shared_scope"), dict):
            return True
        return consumes(st, pid, project) if project else consumes(st, pid, whole=True)

    def _aid_allows(st: dict, project: str | None) -> bool:
        """池外借用代领机严格按 consumes(st, pid, project)（缺 project 时要求 whole=True）判断能否承接该任务。"""
        return consumes(st, pid, project) if project else consumes(st, pid, whole=True)

    def _classify_gpu_nofit(gpu_n: int | None, project: str | None = None) -> tuple[str | None, str | None]:
        """当共享等待项需要 gpu_n > 0 张卡且当前无任何对该项目可见的在线可调度主机满足该卡数时，
        区分 drain（匹配规格主机维护/排空）、offline（匹配规格或未知规格离线主机）与 no_host（全池确无匹配卡数主机）。"""
        if not isinstance(gpu_n, int) or isinstance(gpu_n, bool) or gpu_n <= 0:
            return None, None
        proj = str(project) if project else None
        proj_aids = [(hid, ng, dr, st) for hid, ng, dr, st in aid_caps if _aid_allows(st, proj)]
        matches = [(dr, st) for _, ng, on, dr, st in member_caps if on and ng >= gpu_n and _member_allows(st, proj)]
        matches.extend((dr, st) for _, ng, dr, st in proj_aids if ng >= gpu_n)
        if any(not dr and not _disk_gated(st) for dr, st in matches):
            return None, None
        if any(_disk_gated(st) for _, st in matches):
            return _DISK_WAIT
        if matches:
            return "drain", f"匹配规格（需 {gpu_n} 卡）的主机当前处于维护/排空（drain），恢复放行后自动认领"
        if any(not on and ng >= gpu_n for _, ng, on, _, _ in member_caps):
            return "offline", f"匹配规格（需 {gpu_n} 卡）的主机当前离线，恢复上线后自动认领"
        if any((not on) and ng <= 0 for _, ng, on, _, _ in member_caps):
            return "offline", f"池内有主机离线（规格待恢复探测，需 {gpu_n} 卡），恢复上线后自动认领"
        known_gpus = [ng for _, ng, on, _, st in member_caps if ng > 0 and (not on or _member_allows(st, proj))]
        known_gpus.extend(ng for _, ng, _, _ in proj_aids if ng > 0)
        if known_gpus and max(known_gpus) < gpu_n:
            return "no_host", f"全池无匹配卡数主机（需 {gpu_n} 卡，池内单机最多 {max(known_gpus)} 卡）"
        return None, None

    return _classify_gpu_nofit


def _plan_evidence(ln, j):
    fields = WP.run_fields(j)
    fields.update({k: j[k] for k in ("share_gpu", "attempt", "attempt_id", "timeout_min") if k in j})
    fields.update({k: ln[k] for k in ("joint", "generation") if k in ln})
    return fields


def _pool_queue_plan(index: _PoolQueueIndex, by_host: _Hosts) -> tuple[_Rows, _Plan, _Stuck, int]:
    # 选版已完成。所有消费者仍提供真实等待信息，代理只读同盘的已选车道。
    plan_shared: dict[tuple[str, str, str], dict] = {}
    lane_stuck: dict[tuple[str, str], str] = {}
    by_host = PV.by_host(by_host)
    ordered_consumers = sorted((h, by_host[h]["status"]) for h, _ in index.consumers)
    cons_ids = {hid for hid, _ in ordered_consumers}
    homes = {home for hid in cons_ids if (home := CP.shared_home_of_entry(by_host.get(hid)))}
    for hid, e in sorted(by_host.items()):
        st = e.get("status") or {}
        if hid in cons_ids or e.get("error") or not e.get("worker_up") or (homes and CP.shared_home_of_entry(e) not in homes):
            continue
        if any(ln.get("proxy") and ln.get("shared") == index.pid for ln in (st.get("plan") or {}).get("lanes") or ()):
            ordered_consumers.append((hid, st))
    plan_seq = 0
    for hid, st in ordered_consumers:
        offset = PV.planner_skew(by_host[hid])
        for ln in (st.get("plan") or {}).get("lanes") or []:
            if not isinstance(ln, dict) or ln.get("shared") != index.pid:
                continue
            p = str(ln.get("project") or "")
            pk = _list_pk(ln.get("root"), ln.get("queue"))
            if ln.get("stuck") and (p, pk) not in lane_stuck:
                lane_stuck[(p, pk)] = str(ln["stuck"])
            for j in ln.get("jobs") or []:
                if not isinstance(j, dict) or j.get("run") or not j.get("name"):
                    continue
                n = str(j["name"])
                dk = (p, pk, n)
                if dk in plan_shared:
                    continue
                if j.get("host") and _disk_gated((by_host.get(j["host"]) or {}).get("status")):
                    j = dict(j, host=None, t0=None, t1=None, gpus=None)
                j = PV.queued_times(j, offset)
                plan_seq += 1
                plan_shared[dk] = {
                    "plan_version": PV.version(st),
                    "t0": _num_or_none(j.get("t0")),
                    "t1": _num_or_none(j.get("t1")),
                    "gpus": j.get("gpus"),
                    "est_host": str(j["host"]) if j.get("host") else None,
                    **({"est_end": True} if j.get("est_end") is True else {}),
                    "gpu_n": waiting_gpu_n(j),
                    "excl": j.get("excl"), **_plan_evidence(ln, j),
                    "hold": U.job_is_hold(j),
                    "wait": j.get("wait") if isinstance(j.get("wait"), list) and j.get("wait") else None,
                    "root": ln.get("root"),
                    "queue": ln.get("queue"),
                    "order": plan_seq,
                }
    return ordered_consumers, plan_shared, lane_stuck, plan_seq


def timeline_plan(pid: str, by_host: _Hosts):
    """与池队列共用选主、去重和已认领过滤，按预计开跑时刻输出 worker 推演视界内全部有效时段（#1253 取消 120 条硬上限，视图层按时间视窗流式下发）。"""
    by_host = PV.by_host(by_host)
    index = _PoolQueueIndex(pid, {}, [], by_host)
    _, plan, _, _ = _pool_queue_plan(index, by_host)
    rows = [
        (v["t0"], v["order"], p, n, v)
        for (p, pk, n), v in plan.items()
        if v["t0"] is not None and v["t1"] is not None and v["t1"] > v["t0"]
        and not is_hold(n) and not index._is_skipped(p, pk, n) and not index._pool_lane_held(p, pk)
    ]
    rows.sort(key=lambda r: (r[0], r[1]))
    for _, _, p, n, v in rows:
        yield p, n, v


def _pool_waiting(index: _PoolQueueIndex, by_host: _Hosts, ordered_consumers: _Rows) -> tuple[dict[_JobKey, _Rows], list[dict]]:
    # 3. 扫描池内成员主机与池外共享消费者（aid 借来代领机）的 waiting：
    #    - 正式成员机：在线时拆分 A 类（池共享清单，跨机去重）与 B 类（直投单机）；
    #      状态过期/异常（worker_up=False）但仍保留最后已知 status 时，不参与在线共享队列竞争，
    #      但保留其最后已知直投单机等待项并标记 stale=True，避免在总览与池页同时消失；
    #    - 池外共享消费者：仅在线时收集属于本池的 A 类共享等待项进 shared_cands，不收其非共享直投等待项。
    shared_cands: dict[tuple[str, str, str], list[tuple[str, dict]]] = {}
    direct_items: list[dict] = []
    scan_wait_hosts = list(index.pool_hosts) + [hid for hid, _ in ordered_consumers if hid not in index.pool_host_set]
    for hid in scan_wait_hosts:
        e = by_host.get(hid) or {}
        st = e.get("status")
        if not isinstance(st, dict):
            continue
        is_member = hid in index.pool_host_set
        online_ok = not e.get("error") and bool(e.get("worker_up"))
        if not is_member and not online_ok:
            continue
        for i, w in enumerate(st.get("waiting") or []):
            if not isinstance(w, dict) or not w.get("name"):
                continue
            p = str(w.get("project") or "")
            n = str(w["name"])
            pk = _list_pk(w.get("root"), w.get("queue"))
            is_shared = (w.get("shared") == index.pid) or (bool(pk) and pk in index.shared_pks)
            if is_shared:
                if not online_ok or index._is_skipped(p, pk, n):
                    continue
                shared_cands.setdefault((p, pk, n), []).append((hid, w))
            elif is_member and not w.get("shared") and not (pk and pk in index.other_shared_pks):
                st_code = wait_state(w)
                item = {
                    "kind": w.get("kind") or "queue",
                    **({"overrun": True} if w.get("overrun") else {}),
                    "project": w.get("project"),
                    "name": n,
                    "root": w.get("root"),
                    "queue": w.get("queue"),
                    "link": w.get("link") or (p if p in index.known_links else None),
                    "host": hid,
                    "est_host": None,
                    "shared": None,
                    "backlog": False,
                    "gpu_n": waiting_gpu_n(w),
                    "excl": w.get("excl"),
                    "est": w.get("est"),
                    "cpus": w.get("cpus"),
                    "io": w.get("io"),
                    "cpu_wait": w.get("cpu_wait"),
                    "miss": bool(w.get("miss")),
                    "held": w.get("held"),
                    "dep": w.get("dep"),
                    "pos": dict(w["pos"]) if isinstance(w.get("pos"), dict) else None,
                    "state": st_code,
                    "why": str(w.get("why") or ""),
                    "since": _num_or_none(w.get("since")),
                    "start": _num_or_none(w.get("start")),
                    **({"plan_version": v} if (v := PV.version(st)) else {}),
                    **({"hold": True} if U.job_is_hold(w) else {}),
                    **({"stale": True} if not online_ok else {}),
                }
                if not pk:
                    item["_request"] = PV.queue_key(None, hid, w, w, i)
                direct_items.append(item)
    return shared_cands, direct_items


def active_pool_member(hid: str, st: dict, members: set[str], view: dict, now: float) -> bool:
    """在线消费者中，正式成员仍可接单。摘要和 worker 状态任一阻断即排除。"""
    return (hid in members and not view.get("drain") and not view.get("returned")
            and view.get("online") is not False and not view.get("down") and not view.get("disk_gate")
            and not _disk_gated(st) and not _has_override(st, "drain", now))


def _has_active_pool_member(index: _PoolQueueIndex, hviews: list[dict] | None, now: float | None) -> bool:
    """是否存在至少一台在线、未归还、非 drain 且正在消费本池的正式成员机。"""
    now_ts = float(now) if now is not None else util.now()
    views = {hv.get("id"): hv for hv in hviews or () if isinstance(hv, dict)}
    return any(active_pool_member(hid, st, index.pool_host_set, views.get(hid, {}), now_ts)
               for hid, st in index.consumers)


def _shared_wait_item(index: _PoolQueueIndex, dk: _JobKey, cands: _Rows, plan_shared: _Plan,
                      lane_stuck: _Stuck, _classify_gpu_nofit: _Classifier,
                      *, has_active_member: bool = False) -> dict:
    p, pk, n = dk

    def _cand_key(pair: tuple[str, dict]) -> tuple[int, int, int, int, int, int, int, str]:
        ch, cw = pair
        tier = shared_wait_tier(cw)
        is_mem = ch in index.pool_host_set
        pos = cw.get("pos") if isinstance(cw.get("pos"), dict) else None
        return (
            0 if tier <= 2 else 1,
            0 if is_mem else 1,
            tier,
            0 if cw.get("code") != "pool_hold_other" else 1,
            0 if pos and pos.get("barrier") else 1,
            0 if ch in index.fc_hosts else 1,
            pos.get("n", 10**9) if pos else 10**9,
            ch,
        )

    cands.sort(key=_cand_key)
    rep_h, rep = cands[0]
    pinfo = plan_shared.get(dk) or {}
    active_cands = [pair for pair in cands if shared_wait_tier(pair[1]) <= 1] or cands
    sinces = [v for _, cw in active_cands if (v := _num_or_none(cw.get("since"))) is not None]
    since_v = min(sinces) if sinces else None
    start_v = pinfo.get("t0", _num_or_none(rep.get("start")))
    # 单机/局部指令（pause / drain / guest / deadline）不得在池内仍有其他未受阻活跃消费者时误提升为全池暂停
    rep_held = rep.get("held")
    local_only_held = (
        rep_held in ("pause", "pool_pause", "drain", "guest", "deadline")
        and (p, pk) in index.todo_held_seen
        and index._pool_lane_held(p, pk) is None
    )
    # 池外借用代领机不含 pool/pool_hosts 且常受 shared_scope 限制，其 pos 仅是单机局部排位；
    # 池内仍有活跃正式成员机时丢弃借用机 pos，避免局部 #1 插队或伪造全池屏障/预约排空。
    pos_untrusted = (rep_h not in index.pool_host_set) and has_active_member
    pos_v = None if (local_only_held or pos_untrusted) else (dict(rep["pos"]) if isinstance(rep.get("pos"), dict) else None)
    est_host = pinfo.get("est_host")
    if not est_host and not local_only_held and rep.get("code") != "pool_hold_other":
        if (pos_v and pos_v.get("barrier")) or rep.get("code") in ("xhost_wait", "xgpu_wait"):
            est_host = rep_h
    gpu_n = waiting_gpu_n(rep)
    if gpu_n is None:
        gpu_n = pinfo.get("gpu_n")
    excl = rep.get("excl") or pinfo.get("excl")
    if local_only_held:
        has_wait = bool(pinfo.get("wait"))
        st_code = "dep" if has_wait else "backlog"
        why_txt = "等待前置依赖完成" if has_wait else "共享队列待认领，按公平份额与空卡顺序自动认领"
        item_held = None
        item_dep = "wait" if has_wait else None
        is_bl = True
    else:
        st_code = wait_state(rep)
        if st_code == "lease" and (p, pk) in index.renewing:
            st_code = "paused"
        why_txt = str(rep.get("why") or "")
        if rep_held == "pool_pause" and (p, pk) in index.resume_rule:
            why_txt = ovr_text(index.resume_rule[p, pk])
        item_held = rep_held
        item_dep = rep.get("dep")
        is_bl = False
    nofit_reason = None
    if item_held not in ("paused", "pause", "pool_pause", "drain", "deadline") and not item_dep and not (False if local_only_held else bool(rep.get("miss"))):
        nr, nr_why = _classify_gpu_nofit(gpu_n, p or rep.get("project"))
        if nr is not None:
            nofit_reason = nr
            st_code = "paused" if nr == "disk_gate" else "nofit"
            why_txt = nr_why or why_txt
            is_bl = False
            pos_v = None
            est_host = None
            start_v = None
    return {
        "kind": rep.get("kind") or "queue",
        **({"overrun": True} if rep.get("overrun") and not rep.get("joint") else {}),
        "project": rep.get("project"),
        "name": n,
        "root": rep.get("root") or pinfo.get("root"),
        "queue": rep.get("queue") or pinfo.get("queue"),
        "link": rep.get("link") or (p if p in index.known_links else None),
        "host": None,
        "est_host": est_host,
        "shared": index.pid,
        "backlog": is_bl,
        "gpu_n": gpu_n,
        "excl": excl,
        "est": rep.get("est"),
        "cpus": rep.get("cpus"),
        "io": rep.get("io"),
        "cpu_wait": rep.get("cpu_wait"),
        "miss": False if local_only_held else bool(rep.get("miss")),
        "held": item_held,
        "dep": item_dep,
        "pos": pos_v,
        "state": st_code,
        **({"nofit_reason": nofit_reason} if nofit_reason else {}),
        "why": why_txt,
        "since": None if local_only_held else since_v,
        "start": start_v,
        **({"plan_version": pinfo["plan_version"]} if pinfo.get("plan_version") else {}),
        **({"hold": True} if U.job_is_hold(rep) else {}),
        **({"stuck": lane_stuck[(p, pk)]} if (p, pk) in lane_stuck else {}),
        "_ord": pinfo.get("order", 10**9),
    }


def _append_planned_jobs(index: _PoolQueueIndex, items: list[dict], seen_shared: set[_JobKey],
                         plan_shared: _Plan, lane_stuck: _Stuck, _classify_gpu_nofit: _Classifier) -> None:
    for dk, pinfo in plan_shared.items():
        p, pk, n = dk
        if dk in seen_shared or index._is_skipped(p, pk, n):
            continue
        seen_shared.add(dk)
        held_v = index._pool_lane_held(p, pk)
        has_wait = bool(pinfo.get("wait"))
        nofit_reason = None
        if held_v:
            st_code = index.held_state(p, pk, held_v)
            why_txt = _held_why(held_v, index.resume_rule.get((p, pk)))
            is_bl = False
        else:
            st_code = "dep" if has_wait else "backlog"
            why_txt = "等待前置依赖完成" if has_wait else "共享队列待认领，按公平份额与空卡顺序自动认领"
            is_bl = True
            if not has_wait:
                nr, nr_why = _classify_gpu_nofit(pinfo.get("gpu_n"), p)
                if nr is not None:
                    nofit_reason = nr
                    st_code = "paused" if nr == "disk_gate" else "nofit"
                    why_txt = nr_why or why_txt
                    is_bl = False
        items.append({
            "kind": "queue",
            "project": p or None,
            "name": n,
            "root": pinfo.get("root"),
            "queue": pinfo.get("queue"),
            "link": p if p in index.known_links else None,
            "host": None,
            "est_host": None if (held_v or nofit_reason) else pinfo.get("est_host"),
            "shared": index.pid,
            "backlog": is_bl,
            "gpu_n": pinfo.get("gpu_n"),
            "excl": pinfo.get("excl"),
            "est": None,
            "held": held_v,
            "dep": None if held_v else ("wait" if has_wait else None),
            "pos": None,
            "state": st_code,
            **({"nofit_reason": nofit_reason} if nofit_reason else {}),
            "why": why_txt,
            "since": None,
            "plan_version": pinfo["plan_version"],
            "start": None if (held_v and held_v != "pool_pause" and not (held_v == "deadline" and st_code == "paused") or nofit_reason) else pinfo.get("t0"),
            **({"hold": True} if (pinfo.get("hold") or is_hold(n)) else {}),
            **({"stuck": lane_stuck[(p, pk)]} if (p, pk) in lane_stuck else {}),
            "_ord": pinfo.get("order", 10**9),
        })


def _append_todo_jobs(index: _PoolQueueIndex, items: list[dict], seen_shared: set[_JobKey],
                      ordered_consumers: _Rows, lane_stuck: _Stuck, plan_seq: int) -> None:
    todo_seq = plan_seq
    for _, st in ordered_consumers:
        for ln in st.get("todo") or []:
            if not isinstance(ln, dict) or ln.get("shared") != index.pid:
                continue
            p = str(ln.get("project") or "")
            pk = _list_pk(ln.get("root"), ln.get("queue"))
            held_v = index._pool_lane_held(p, pk, ln.get("held"))
            for raw_n in ln.get("jobs") or []:
                n = str(raw_n)
                dk = (p, pk, n)
                if dk in seen_shared or index._is_skipped(p, pk, n):
                    continue
                seen_shared.add(dk)
                todo_seq += 1
                if held_v:
                    st_code = index.held_state(p, pk, held_v)
                    why_txt = _held_why(held_v, index.resume_rule.get((p, pk)))
                    is_bl = False
                else:
                    st_code = "backlog"
                    why_txt = "共享队列待认领，按公平份额与空卡顺序自动认领"
                    is_bl = True
                items.append({
                    "kind": "queue",
                    "project": p or None,
                    "name": n,
                    "root": ln.get("root"),
                    "queue": ln.get("queue"),
                    "link": p if p in index.known_links else None,
                    "host": None,
                    "est_host": None,
                    "shared": index.pid,
                    "backlog": is_bl,
                    "gpu_n": 0 if is_hold(n) else None,
                    "excl": None,
                    "est": None,
                    "held": held_v,
                    "pos": None,
                    "state": st_code,
                    "why": why_txt,
                    "since": None,
                    "start": None,
                    **({"hold": True} if is_hold(n) else {}),
                    **({"stuck": lane_stuck[(p, pk)]} if (p, pk) in lane_stuck else {}),
                    "_ord": todo_seq,
                })


def _rank_pool_items(items: list[dict], *, limit: int | None = POOL_QUEUE_ITEMS_MAX) -> tuple[list[dict], int]:
    # 6. 统一 4 档稳定排序：已排位（屏障优先 → pos.n）→ 有预计时刻的待认领项 → 其余等待/积压 → 阻塞/异常/暂停
    def _sort_key(x: dict) -> tuple[float, float, float, float, _Tie] | tuple[int, int, float, float, _Tie] | tuple[int, int, int, float, float, _Tie]:
        stc = x.get("state") or "other"
        pos = x.get("pos") if isinstance(x.get("pos"), dict) else None
        st_t = x["start"] if isinstance(x.get("start"), (int, float)) else 1e18
        sn_t = x["since"] if isinstance(x.get("since"), (int, float)) else 1e18
        ord_v = x.get("_ord", 10**9)
        tie = (str(x.get("project") or ""), str(x.get("name") or ""), str(x.get("host") or ""))
        if stc in _WAIT_BLOCKED_STATES and not pos:
            return (3, _WAIT_BLOCKED_PRIO.get(stc, 9), sn_t, ord_v, tie)
        if pos is not None:
            return (0, 0 if pos.get("barrier") else 1, pos.get("n", 10**9), st_t, sn_t, tie)
        if st_t < 1e18:
            return (1, st_t, sn_t, ord_v, tie)
        return (2, st_t, sn_t, ord_v, tie)

    items.sort(key=_sort_key)
    total_n = len(items)
    rank = 0
    out_items: list[dict] = []
    sliced = items if limit is None else items[:max(0, limit)]
    for x in sliced:
        x.pop("_ord", None)
        x.pop("_request", None)
        stc = x.get("state") or "other"
        if x.get("pos") is not None or stc not in _WAIT_BLOCKED_STATES:
            rank += 1
            x["pool_rank"] = rank
        else:
            x["pool_rank"] = None
        out_items.append(x)
    return out_items, total_n


def pool_queue_all(pid: str, pcfg: dict, snap: dict) -> list[dict]:
    """基于快照构建共有算力池 pid 的完整未截断、已去重且带连续 pool_rank 的排队明细（唯一实现，供 /api/pool/<id>/queue.json 分页复用，#1253）。"""
    by_host = {
        str(h["id"]): h
        for h in (snap.get("hosts") or [])
        if isinstance(h, dict) and h.get("id")
    }
    raw_regs = snap.get("regs")
    regs: list[dict] = [r for r in raw_regs if isinstance(r, dict)] if isinstance(raw_regs, list) else []
    p_snap = next(
        (p for p in ((snap.get("pool") or {}).get("pools") or []) if isinstance(p, dict) and p.get("id") == pid),
        None,
    )
    hviews = p_snap.get("hosts") if isinstance(p_snap, dict) and isinstance(p_snap.get("hosts"), list) else None
    gen = snap.get("generated")
    now = float(gen) if isinstance(gen, (int, float)) and not isinstance(gen, bool) and math.isfinite(gen) else None
    raw_items = _collect_pool_queue_items(pid, pcfg, by_host, regs, hviews=hviews, now=now)
    if raw_items:
        ranked, _ = _rank_pool_items(raw_items, limit=None)
        return ranked
    # 离线纯静态测试夹具可能仅在 snap["pool"] 预置 queue.items 而无 hosts[].status；无任何池主机状态时安全回退
    pool_hosts = pcfg.get("hosts") or []
    has_any_status = any(isinstance((by_host.get(str(hid)) or {}).get("status"), dict) for hid in pool_hosts)
    if not has_any_status and isinstance(p_snap, dict):
        q_items = (p_snap.get("queue") or {}).get("items")
        if isinstance(q_items, list):
            return [dict(x) for x in q_items if isinstance(x, dict)]
    return []


def _local_rules(pid, local, entries, project):
    for h in local:
        rule = (entries.get(h) or {}).get("status") or {}
        if WP.active_limit(rule.get("max_job_min")) and not WP.limit_exempt(rule, project):
            yield h, dict(rule, pool=pid)


GUARD_REASONS = {WP.TRIAL_WHY: "pool_guard_trial", WP.MAINTENANCE_WHY: "pool_guard_requeue",
                 WP.OVERRUN_WHY: "pool_guard_skipped"}


def guard_text(why, lang):
    key = GUARD_REASONS[why]
    return i18n.t("common." + key, lang) + i18n.t("common.pool_guard_recovery", lang)


def local_limit_wait(pid, move, cands, local, entries, project, reason=None, why=None):
    from .worker.move_state import move_block
    rules = dict(_local_rules(pid, local, entries, project))
    if not rules:
        return reason, why
    if code := move_block(next(iter(rules.values())), move, project):
        return code, WP.MAINTENANCE_WHY if move.get("maintenance") else WP.OVERRUN_WHY
    waits = [w for h, w in cands if h in rules and w.get("code") in (WP.CANARY_WAIT, "job_too_long")]
    if not reason and waits:
        # 只沿用固定安全文案，不能把某一台的私有诊断扩散到其他视图。
        code = "job_too_long" if any(w.get("code") == "job_too_long" for w in waits) else WP.CANARY_WAIT
        return code, next((w["why"] for w in waits if w.get("code") == code and w.get("why") in GUARD_REASONS),
                          WP.wait_state_info(code)["why"])
    return reason, why


def _joint_items(rows: PV.QueueRows, regs: list[dict], now: float | None) -> dict:
    """同一联合行先合并所有消费机，再按当前授权分发。分页和首屏使用同一份完整输入。"""
    if not rows.consumers:
        return {}
    from . import joint
    by_host = rows.hosts
    allowed: dict = {}
    bindings: dict = {}
    if joint.index_file().exists():
        for (_, hid), grants in joint.projections().items():
            for g in grants:
                if rows.generation.get(g["joint"]) == g["generation"]:
                    allowed.setdefault(g["joint"], {})[hid] = g["pool"]
                    bindings[g["joint"]] = (g["project"], g["path"])
    else:
        for rid, members in rows.consumers.items():
            allowed[rid] = {h: (by_host[h]["status"].get("share") or {}).get("pool") or by_host[h].get("pool_id")
                            for h, gen in members.items() if gen == rows.generation[rid]}
    index = _PoolQueueIndex(DOMAIN, {"host_id": DOMAIN}, regs, by_host)
    index.known_links = _pool_known_links(by_host)
    _, plan, stuck, order = _pool_queue_plan(index, by_host)
    out: dict = {}
    t = now if now is not None else util.now()
    # 同一份快照中相同登记、同池、同规格只判定一次。
    checks: dict = {}
    def capacity(rid, pid, members, count, floor, check):
        key = rid, pid, count, floor, check, minutes, is_hold(n)
        if key not in checks:
            checks[key] = joint_capacity(by_host, members, count, floor, t, check, project=p, name=n, admit_min=minutes)
        return checks[key]

    for (_, p, pk, n), row in rows.pending.items():
        lane = row["lane"]
        rid = lane.get("joint")
        hosts = allowed.get(rid)
        if not hosts or (rid in bindings and bindings[rid] != (p, pk)):
            continue
        key = p, pk, n
        cands = [(h, w) for h, w in row["waiting"] if h in hosts]
        dests = set(hosts.values())
        if cands:
            item = _shared_wait_item(index, key, cands, plan, stuck, _no_limit)
        else:
            order += 1
            info = plan.get(key) or dict(root=lane["root"], queue=lane["queue"], order=order, plan_version=None)
            items: list[dict] = []
            _append_planned_jobs(index, items, set(), {key: info}, stuck, _no_limit)
            if not items:
                continue
            item = items[0]
        owner = {w["wait_pool"] for _, w in cands if w.get("wait_pool") in dests}
        item.update(joint=rid, generation=rows.generation[rid], wait_pool=next(iter(owner)) if len(owner) == 1 else None)
        if row.get("migration"):
            item["migration"] = row["migration"]
        lower = row.get("admit_overrun_min")
        minutes = max(((row.get("todo") or {}).get("admission") or {}).get(n) or 0, lower or 0) or None
        req = ((row.get("todo") or {}).get("requirements") or {}).get(n)
        floor = req[1] if req else max((w.get("vram_floor", w.get("vram")) or 0 for _, w in cands), default=0)
        if req:
            item["gpu_n"] = req[0]
        check = joint_spec_key(req or [item.get("gpu_n"), floor], rid, n) if req or not item.get("est_host") else ()
        reason, why = capacity(rid, None, hosts, item.get("gpu_n"), floor, check)
        if reason and not item.get("dep") and not item.get("held"):
            state = reason if reason in WP.JOB_LIMIT_CODES else "nofit" if reason in JOINT_NOFIT else "paused" if reason in ("drain", "disk_gate") else "other"
            item.update(state=state, backlog=False, nofit_reason=reason, why=why, start=None, pos=None, est_host=None)
        elif not reason and item.get("state") in ("nofit", WP.CANARY_WAIT, *WP.JOB_LIMIT_CODES):
            # 单台放不下不能覆盖同登记的其他可用主机。
            item.update(state="backlog", backlog=True, why="等待允许池认领")
        for pid in dests:
            if pid:
                local = [h for h in hosts if hosts[h] == pid]
                local_reason, local_why = capacity(rid, pid, local, item.get("gpu_n"), floor, check)
                state = ("nofit" if local_reason in JOINT_NOFIT else "expected" if item.get("est_host") in local
                         else "shared" if len(dests) > 1 else "eligible")
                local_reason, local_why = local_limit_wait(pid, row.get("migration"), cands, local, by_host, p, local_reason, local_why)
                if local_reason in (*WP.JOB_LIMIT_CODES, WP.CANARY_WAIT):
                    overrun = lower and local_reason == "job_too_long" and capacity_overrun(by_host, local, p, n, lower)
                    if overrun:
                        local_why = WP.OVERRUN_WHY
                    out.setdefault(pid, []).append(dict(item, joint_status="skipped", state=local_reason,
                                                        **({"overrun": True} if overrun else {}),
                                                        why=local_why, start=None, pos=None, est_host=None))
                    continue
                out.setdefault(pid, []).append(dict(item, joint_status=state))
    return out


def _no_limit(gpu_n: int | None, project: str | None) -> tuple[None, None]:
    """联合行的硬件判定须等全部允许池汇总后进行。"""
    return None, None


def _collect_pool_queue_items(pid: str, pcfg: dict, by_host: dict[str, dict], regs: list[dict], *,
                              hviews: list[dict] | None = None, now: float | None = None,
                              joint_items: dict | None = None) -> list[dict]:
    """收集共有算力池 pid 的完整未截断、已去重排队项（供 _pool_queue_items 与 _pool_user_stats 共用）。"""
    by_host = PV.by_host(by_host)
    index = _PoolQueueIndex(pid, pcfg, regs, by_host)
    index.known_links = _pool_known_links(by_host)
    classify = _pool_gpu_classifier(index, by_host, hviews, now)
    ordered_consumers, plan_shared, lane_stuck, plan_seq = _pool_queue_plan(index, by_host)
    shared_cands, direct_items = _pool_waiting(index, by_host, ordered_consumers)

    # 每组共享等待项只保留一行，再依次补齐推演和待办中的积压。
    has_active_member = _has_active_pool_member(index, hviews, now)
    items: list[dict] = []
    seen_shared: set[tuple[str, str, str]] = set()
    for dk, cands in shared_cands.items():
        seen_shared.add(dk)
        items.append(_shared_wait_item(index, dk, cands, plan_shared, lane_stuck, classify,
                                       has_active_member=has_active_member))
    _append_planned_jobs(index, items, seen_shared, plan_shared, lane_stuck, classify)
    _append_todo_jobs(index, items, seen_shared, ordered_consumers, lane_stuck, plan_seq)
    items.extend(direct_items)
    if pid != DOMAIN:
        if joint_items is None:
            joint_items = _joint_items(PV.QueueRows(by_host), regs, now)
        items.extend(joint_items.get(pid, ()))
    return items


def _pool_queue_items(pid: str, pcfg: dict, by_host: dict[str, dict], regs: list[dict], *,
                      hviews: list[dict] | None = None, now: float | None = None) -> tuple[list[dict], int]:
    """汇总共有算力池 pid 的池级去重排队列表（唯一实现，#859）：
    - 合并两类来源：
      1) 池共享清单待认领任务（同一 (project, 规范清单路径, name) 全池去重只保留 1 行；优先取积压推演机 fc 的排位、
         预计落机主机 est_host 与预计开跑 start，并合入尚未进 waiting 但已在 todo/plan 中的待认领积压行，排除 running/frozen/verify）；
      2) 直投池内单台成员机的等待任务（标明绑定主机 host）；
    - 按「已排位（屏障优先 → pos.n）→ 有推演时刻的积压 → 其余积压/等待 → 被阻塞/异常/暂停项」稳定排序，
      为正常排队项编池级顺位 pool_rank，并在超 POOL_QUEUE_ITEMS_MAX 时截留返回 (items, total_n)。"""
    items = _collect_pool_queue_items(pid, pcfg, by_host, regs, hviews=hviews, now=now)
    return _rank_pool_items(items)


def _host_view(hid: str, hmap: dict[str, dict], by_host: dict[str, dict], t: float, *, fl: dict | None = None) -> dict:
    """构造单台池主机在全局快照 pool.pools[].hosts 中的只读摘要。"""
    e = by_host.get(hid)
    hc = hmap.get(hid) or {}
    label = (e or {}).get("label") or hc.get("label") or hid
    short = CF.norm_host_short((e or {}).get("short") or hc.get("short"), hid)
    returned = bool(hc.get("returned"))
    st = (e or {}).get("status") or {}
    online = bool(e and not returned and not e.get("error") and e.get("worker_up"))
    down = bool(e and not returned and (e.get("error") or not e.get("worker_up")))
    drain = bool(online and _has_override(st, "drain", t))
    deadline = bool(online and _has_override(st, "deadline", t, skip_target=("borrow", "lease")))
    lease_end = (e or {}).get("lease_end")
    gs = _sched_gpus(st)
    n_gpu = len(gs)
    vram_used_mb = int(round(sum(_num_or_none(g.get("used")) or 0.0 for g in gs if isinstance(g, dict)))) if (online and gs) else 0
    vram_total_mb = int(round(sum(_num_or_none(g.get("total")) or 0.0 for g in gs if isinstance(g, dict)))) if (online and gs) else 0
    free_g = _free_gpu_count(st, fl=fl) if online else 0
    ld = other_load(st, None) if online else {"running": 0, "queued": 0, "until": None}
    busy_list = (e or {}).get("busy") or []
    # 与页面 utilText 大字同口径：近 10 分钟优先，样本不够退回 1 小时、此刻（#665）
    vals = [b.get("m10") if b.get("m10") is not None else b.get("h1") if b.get("h1") is not None else b.get("now")
            for b in busy_list if isinstance(b, dict)]
    vals = [v for v in vals if v is not None]
    util = round(sum(vals) / len(vals), 1) if vals else None
    return {
        "id": hid, "label": label, **({"short": short} if short else {}), "returned": returned, "online": online, "down": down,
        **({"disk_gate": True} if _disk_gated(st) else {}),
        "drain": drain, "deadline": deadline, "lease_end": lease_end,
        "gpus": n_gpu, "free_gpus": free_g, "running": ld["running"], "queued": ld["queued"],
        "until": ld["until"], "util": util,
        "vram_used_mb": vram_used_mb, "vram_total_mb": vram_total_mb,
        **({"gpu_names": [str(g.get("name") or "") for g in gs if isinstance(g, dict) and g.get("name")]} if gs else {}),
    }


_StatsContext = tuple[dict, dict, dict | None, dict]


def stats_context() -> _StatsContext:
    """一轮采集的池、共享主机与累计用量复用人员映射和项目归属缓存。"""
    from . import fleet as F

    try:
        fcfg = F.conf()
    except CF.ConfigError:
        fcfg = None
    accounts = U._read().get("users") or {}
    return accounts, U.people_of(accounts), fcfg, {}


def shared_board(h: Mapping, entry: Mapping, t: float, *, context: _StatsContext | None = None,
                 pool_map: dict | None = None) -> dict | None:
    """每台共享独立机单独取本机负载和竞争账。同步权重不改变记账范围。"""
    caps = CP.caps_of_entry(entry)
    if h.get("returned") or not CP.supports(caps, "shared_board")[0]:
        return None
    members = CF.host_users(h)
    if caps.tenancy == "public" and not members:
        return None
    hid = entry["id"]
    pm = CF.pools() if pool_map is None else pool_map
    accounts, links, fcfg, owners = context or stats_context()
    policy = CF.host_weight_fields(h, pm, users_map=accounts)
    cfg = {"hosts": [hid], "members": members, "member_weights": policy["member_weights"]}
    by_host = {hid: dict(entry)}
    st = entry.get("status") or {}
    flags = {hid: _host_gpu_card_flags(st)}
    hv = _host_view(hid, {hid: dict(h)}, by_host, t, fl=flags[hid])
    shares = pool_shares(cfg, users_map=accounts, links=links)
    items = [w for w in st.get("waiting") or () if w.get("name") and not w.get("shared")] if hv["online"] else []
    stats, active, total, contended, crank_n, hl_h = _pool_user_stats(
        cfg, by_host, [hv], items, shares, users_map=accounts, links=links, fcfg=fcfg, owner_cache=owners)
    return {**hv, **_load_metrics(cfg, by_host, [hv], flags, t),
            **policy, "members": list(members), "custom_weights": bool(policy["member_weights"]), "user_stats": stats,
            "all_users": "*" in members, "member_count": len(U.effective_members(members, accounts)),
            "active_w": active, "total_w": total, "contended": contended, "crank_n": crank_n, "hl_h": hl_h}


def _load_metrics(cfg: dict, by_host: dict, views: list[dict], flags: dict, t: float) -> dict:
    """共有池与独立机共用同一组调度余量、负载和近一天指标。"""
    stats = pool_gpu_stats(views)
    free, n, share = _pool_card_free_stats(cfg, by_host, views, flags_by_host=flags)
    next_ts = _pool_next_free_ts(cfg, by_host, views, t, flags_by_host=flags) if not stats["sched_free_gpus"] else None
    alloc, alloc_cov = _pool_util_24h(cfg, by_host, views, "alloc_d1")
    util, util_cov = _pool_util_24h(cfg, by_host, views)
    return {"sched_free_gpus": stats["sched_free_gpus"], "max_free_gpus": stats["max_free_gpus"],
            "gpu_specs": stats["gpu_specs"], "max_card_free_mb": free, "shareable_cards": n,
            "shareable_max_free_mb": share, "next_free_ts": next_ts, "alloc_24h": alloc,
            "alloc_24h_cov": alloc_cov, "util_24h": util, "util_24h_cov": util_cov}


# ---------- 池成员权重份额分布 ----------
def fair_policies(pm: dict, accounts: dict, projects, caps: dict, fcfg=None) -> dict:
    """一次按真实主人判定各源池资格。版本只含稳定输入，各机下发时再裁剪项目。"""
    if not pm:
        return {}
    links = U.people_of(accounts)
    admins = set(U._admins({"users": accounts}))
    owners = {p: U.owner_of(p, accounts) for p in projects}
    ordinary = sorted(p for p, a in owners.items() if a and a not in admins)
    sole, legacy = _legacy_member(accounts, links, fcfg)
    policy, versions = {}, {}
    for pid, cfg in pm.items():
        if cfg.get("owner"):
            continue
        weights = CF.effective_weights(cfg, cfg.get("member_weights") or {}, users_map=accounts)
        exempt = sorted(p for p, a in owners.items() if (not a or a in admins)
                        and (not (a or sole) or str(a or sole).lower() not in weights))
        policy[pid] = dict(fair_exempt_projects=exempt, fair_legacy_projects=ordinary)
        if cfg.get("fair_epoch"):
            policy[pid]["fair_epoch"] = cfg["fair_epoch"]
        versions[pid] = [cfg.get("share_group"), sorted(cfg.get("members") or ()), weights, bool(cfg.get("admin_priority")),
                         cfg.get("worker_home"), exempt]
    for pid, doc in policy.items():
        if not pm[pid].get("share_group") or "fair_scope" in doc:
            continue
        sources = CF.pool_share_scope(pid, pm)
        hosts = {p: sorted(pm[p].get("active_hosts", pm[p]["hosts"])) for p in sources}
        if len(sources) < 2 or any(WP.FAIR_SCOPE_CAP not in caps.get(h, ()) for hs in hosts.values() for h in hs):
            continue
        epochs = {p: pm[p].get("fair_epoch") for p in sources}
        data = [hosts, epochs, [versions[p] for p in sources], owners, ordinary, legacy, links]
        revision = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]
        scope = dict(pools=sources, hosts=hosts, epochs=epochs, revision=revision)
        for p in sources:
            policy[p].update(fair_ready=revision, fair_scope=scope)
    return policy


def _share_state(pid, pm, by_host, policy):
    sources = CF.pool_share_scope(pid, pm)
    scope = policy.get("fair_scope")
    state = "single" if pm[pid].get("share_group") else "independent"
    if len(sources) > 1:
        state = "active" if scope else "unsupported"
    seen = False
    for src in sources:
        for hid in pm[src].get("active_hosts", pm[src]["hosts"]):
            e = by_host.get(hid) or {}
            st = e.get("status") or {}
            sh = st.get("share") or {}
            if e.get("stale") or e.get("error") or not e.get("worker_up") or not sh:
                if len(sources) > 1:
                    return "unavailable"
                continue
            seen = True
            if state != "unsupported" and (sh.get("pool") != src or sh.get("fair_scope") != scope
                                            or sh.get("fair_epoch") != pm[src].get("fair_epoch")):
                return "pending"
    return state if seen and pm[pid].get("active_hosts", pm[pid]["hosts"]) else "unavailable"


def pool_shares(pcfg: dict, *, users_map: dict | None = None, links: dict | None = None) -> list[dict]:
    """计算共有算力池的完整成员权重份额分布（tick 与前端份额条唯一后端来源，#455）：
    返回 [{"user": 小写账号, "name": 展示名（绑定人员名或账号名）, "weight": 正数权重, "pct": 占比百分比, "admin": bool}, ...]。
    成员范围：池主、显式 members（或 "*" 展开为全部已开通普通账号）+ member_weights 中显式设权的管理员账号。"""
    um = (U._read().get("users") or {}) if users_map is None else users_map
    nmap = U.people_of(um) if links is None else links
    info: dict[str, tuple[bool, str]] = {}
    for k, u in um.items():
        low = k.lower()
        person = nmap.get(k, (None, None))[0]
        info[low] = (u.get("role") == "admin", person or k)
    priority = {k.lower() for k in CF.priority_admins(pcfg, um)}
    ordered = [u for u in U.pool_members(pcfg, um) if u not in priority]
    mw = CF.effective_weights(pcfg, CF.check_member_weights(pcfg.get("member_weights"), "成员份额", pool=pcfg, users_map=um), users_map=um)
    if not pcfg.get("owner"):
        ordered = [u for u in ordered if not info[u][0] or u in mw]
    ordered.extend(sorted(mw.keys() - set(ordered)))
    rows = []
    for low in ordered:
        w = mw.get(low, 1)
        is_adm, disp = info[low]
        rows.append({"user": low, "name": disp, "weight": w, "admin": is_adm})
    tot = sum(float(r["weight"]) for r in rows)
    for r in rows:
        r["pct"] = round(100.0 * float(r["weight"]) / tot, 1) if tot > 0 else 0.0
    rows.sort(key=lambda r: (-float(r["weight"]), r["admin"], r["user"]))
    return rows


def _norm_weight_num(w: float) -> int | float:
    return int(round(w)) if abs(w - round(w)) < 1e-9 else round(w, 3)


def _alloc_rounded_gpus(raw_map: dict[str, float], *, decimals: int = 2) -> dict[str, float]:
    """按最大余额法将各成员原始占卡舍入至指定小数位（实时份额两位、历史曲线一位），保持总和等于真实 raw 合计且不放大未满卡。"""
    scale = 10 ** decimals
    tot_units = round(math.fsum(max(0.0, v) for v in raw_map.values()) * scale)
    floors: dict[str, int] = {}
    rems: list[tuple[float, str]] = []
    for k, v in raw_map.items():
        scaled = max(0.0, v) * scale
        fl = int(math.floor(scaled + 1e-9))
        floors[k] = fl
        rems.append((scaled - fl, k))
    rem_units = tot_units - sum(floors.values())
    if rem_units > 0:
        rems.sort(key=lambda x: (-x[0], x[1]))
        for _, k in rems[:rem_units]:
            floors[k] += 1
    elif rem_units < 0:
        rems.sort(key=lambda x: (x[0], x[1]))
        for _, k in rems[:-rem_units]:
            if floors[k] > 0:
                floors[k] -= 1
    return {k: round(u / scale, decimals) for k, u in floors.items()}


def _attach_pool_fair_ranks(
    pcfg: dict, sh: dict,
    rows_by_user: dict[str, dict], proj_pk_map: dict[str, str],
    active_pks: set[str], gpu_run_projs: set[str], gpu_wait_projs: set[str],
    proj_info_fn: Callable[[str | None], tuple[str, str, str, bool] | None],
    *, users_map: dict, links: dict, fcfg: dict | None,
    legacy_adm: str | None, legacy_pk: str | None, admin_p: str,
    pool_gpus: float,
) -> tuple[bool, int, float | None, bool]:
    """用本池 worker 严格同作用域 share（pick_share(..., strict_scope=True)）与唯一实现 fleet.fair_rank_state 计算本池各成员竞争期用量 puse、顺位 crank 与竞争态（#1151）。
    - 无匹配本池 share 时不伪造 puse=0.0 与虚假 #1，返回 (live_contended, 0, None, False)；
    - 当配置无显式 member_weights 且 worker share.person_weight 存在回退权重时同步展示权重，保证展示公式与排序一致；
    - 返回末项 weights_updated 指示是否由 share.person_weight 回退更新了展示权重（调用方同步重算 tot_w / active_w / deserved）。"""
    from . import fleet as F

    own_map = dict(proj_pk_map)
    if sh:
        raw_c = sh.get("cuse") if isinstance(sh.get("cuse"), dict) else sh.get("use")
        if isinstance(raw_c, dict):
            for proj_s in raw_c:
                ps = str(proj_s)
                if ps not in own_map and not ps.startswith("@"):
                    info = proj_info_fn(ps)
                    if info is not None:
                        own_map[ps] = info[2]
    pw_map = F.pool_person_weights(pcfg.get("member_weights"), fcfg, users_map=users_map, names=links)
    eff_pw: dict[str, float] = {k: float(v) for k, v in pw_map.items()}
    eligible = {r["pk"] for r in rows_by_user.values() if r["weight"]}
    if legacy_adm and legacy_pk and (rows_by_user.get(legacy_adm.lower()) or {}).get("weight"):
        eligible.add(legacy_pk)
    fr = F.fair_rank_state(sh, own_map, eff_pw, active_pks, gpu_run=gpu_run_projs, gpu_wait=gpu_wait_projs,
                           eligible_pks=eligible)
    contended = bool(fr["contended"])
    if not fr["has_share"]:
        for r in rows_by_user.values():
            r["crank"] = None
        return contended, 0, None, False
    puse_map: dict = fr["puse"]
    local = WP.person_use({"own": own_map}, {p: v for p, v in sh["local_cuse"].items() if _fin(v) and v >= 0}) if "local_cuse" in sh else puse_map
    ranks: dict = fr["ranks"]
    sh_pw: dict = fr["sh_pw"]
    crank_n = int(fr["crank_n"])
    hl_h: float | None = fr["hl_h"]
    weights_updated = False
    legacy_adm_low = legacy_adm.lower() if legacy_adm else None
    other_has_legacy_pk = bool(
        legacy_pk and any(u != legacy_adm_low and r.get("pk") == legacy_pk for u, r in rows_by_user.items())
    )
    need_extra_legacy = False
    for u, r in rows_by_user.items():
        eff_pk = r.get("pk")
        if u == legacy_adm_low and legacy_pk and eff_pk != legacy_pk and not other_has_legacy_pk:
            adm_used = puse_map.get(eff_pk, 0.0) > 0.005 or eff_pk in ranks or eff_pk in active_pks
            leg_used = puse_map.get(legacy_pk, 0.0) > 0.005 or legacy_pk in ranks or legacy_pk in active_pks
            if not adm_used and leg_used:
                eff_pk = legacy_pk
                r["pk"] = legacy_pk
            elif adm_used and leg_used:
                need_extra_legacy = True
        if r["weight"] and not pw_map and eff_pk and str(eff_pk) in sh_pw:
            nw = _norm_weight_num(sh_pw[str(eff_pk)])
            if nw != r["weight"]:
                r["weight"] = nw
                weights_updated = True
        if not r["weight"] or eff_pk in fr["corrupt_pks"]:
            r.update(crank=None, puse=None, local_puse=None)
            continue
        r["puse"] = round(max(0.0, float(puse_map.get(eff_pk, 0.0))), 3)
        r["local_puse"] = round(local.get(eff_pk, 0.0), 3)
        r["crank"] = ranks.get(eff_pk) if crank_n >= 2 else None
        r["cuse_sum"] = fr["cuse_sum"]
        if eff_pk in fr["comp_entries"] and fr["cpeople_w"]:
            r["deserved_pct"] = 100 * fr["comp_entries"][eff_pk][1] / fr["cpeople_w"]
        if eff_pk in fr["comp_entries"]:
            r["used_pct"] = 100 * r["puse"] / fr["cuse_sum"] if fr["cuse_sum"] else 0.0
    if need_extra_legacy and legacy_pk:
        leg_key = f"_{legacy_pk}"
        if leg_key not in rows_by_user:
            w_leg = eff_pw.get(legacy_pk) or sh_pw.get(legacy_pk) or 1.0
            rows_by_user[leg_key] = {
                "user": leg_key,
                "name": admin_p,
                "pk": legacy_pk,
                "gpus": 0.0,
                "running": 0,
                "queued": 0,
                "weight": _norm_weight_num(w_leg),
                "deserved": 0.0,
                "active": legacy_pk in active_pks,
                "admin": True,
                "puse": round(max(0.0, float(puse_map.get(legacy_pk, 0.0))), 3),
                "local_puse": round(local.get(legacy_pk, 0.0), 3),
                "crank": ranks.get(legacy_pk) if crank_n >= 2 else None,
            }
            weights_updated = True
    return contended, crank_n, hl_h, weights_updated


def _legacy_member(users_map: dict, links: dict, fcfg: dict | None) -> tuple[str | None, str | None]:
    from . import fleet as F

    admins = sorted(k for k, u in users_map.items() if isinstance(u, dict) and u.get("role") == "admin")
    legacy_p = F.legacy_person(fcfg)
    legacy_adm = U.person_account(legacy_p, links)
    if legacy_adm not in admins:
        legacy_adm = None
    if legacy_adm is None and len(admins) == 1:
        legacy_adm = admins[0]
    return legacy_adm, legacy_p


def _make_proj_member_resolver(
    users_map: dict,
    links: dict,
    fcfg: dict | None,
    *,
    legacy_adm: str | None,
    legacy_p: str | None,
    split_legacy_subject: bool,
    owner_cache: dict[str, tuple[str, str, str, bool]],
) -> Callable[[str | None], tuple[str, str, str, bool] | None]:
    """构造项目归属人解析器（实时统计、累计用量与历史曲线共用唯一实现，#1120/#1153）：
    返回 (user_key, display_name, person_share_key, is_admin) 或 None。"""
    from . import fleet as F

    def _resolve(proj_id: str | None) -> tuple[str, str, str, bool] | None:
        if not proj_id:
            return None
        pid_s = str(proj_id)
        if not split_legacy_subject:
            hit = owner_cache.get(pid_s)
            if hit is not None:
                return hit
        own = U.owner_of(pid_s, users_map)
        person_key = F.account_person(own, fcfg, names=links, users_map=users_map)
        pk = F.share_key(person_key)
        if own:
            ak = U._key(users_map, own)
            low = (ak or own).lower()
            linked_p = links.get(ak, (None, None))[0] if ak else None
            disp = str(linked_p or ak or own)
            is_adm = bool(ak and (users_map.get(ak) or {}).get("role") == "admin")
            res = (low, disp, pk, is_adm)
        elif legacy_adm is not None and not split_legacy_subject:
            linked_p = links.get(legacy_adm, (None, None))[0]
            disp = str(linked_p or legacy_p or legacy_adm)
            res = (legacy_adm.lower(), disp, pk, True)
        else:
            disp = str(legacy_p or F.ADMIN_PERSON)
            res = (f"_{pk}", disp, pk, True)
        if not split_legacy_subject:
            owner_cache[pid_s] = res
        return res

    return _resolve


def _split_legacy_subject(legacy_adm: str | None, legacy_pk: str, fcfg: dict | None, links: dict, pool_sts: list[dict],
                          raw_items: list[dict], sh: dict, users_map: dict) -> bool:
    from . import fleet as F
    # 未绑定单管理员若同时拥有本人项目与无主历史项目（双调度主体 pk），需在汇总实时占卡前就分属各自真实主体行，杜绝占卡错行
    split_legacy_subject = False
    if legacy_adm is not None:
        adm_own_pk = F.share_key(F.account_person(legacy_adm, fcfg, names=links, users_map=users_map))
        if adm_own_pk != legacy_pk:
            cand_projs: set[str] = set()
            for st_h in pool_sts:
                for j in st_h.get("running") or ():
                    if isinstance(j, dict) and j.get("project") and not U.job_is_hold(j):
                        cand_projs.add(str(j["project"]))
            for it in raw_items:
                if isinstance(it, dict) and it.get("project") and not U.job_is_hold(it):
                    cand_projs.add(str(it["project"]))
            raw_c_pre = (sh.get("cuse") if isinstance(sh.get("cuse"), dict) else sh.get("use")) if sh else None
            if isinstance(raw_c_pre, dict):
                cand_projs.update(str(k) for k in raw_c_pre if not str(k).startswith("@"))
            has_adm_own = False
            has_unowned = False
            for ps in cand_projs:
                o = U.owner_of(ps, users_map)
                if o is None:
                    has_unowned = True
                elif (U._key(users_map, o) or o).lower() == legacy_adm.lower():
                    has_adm_own = True
            split_legacy_subject = has_adm_own and has_unowned

    return split_legacy_subject


def _pool_online_shares(pcfg, by_host, hviews):
    pid = pcfg.get("id")
    online_ids = {str(h["id"]) for h in hviews if h.get("online")}
    pool_online_entries: list[dict] = []
    pool_sts: list[dict] = []
    for hid in pcfg.get("hosts") or []:
        hid_s = str(hid)
        if hid_s not in online_ids:
            continue
        e_h = by_host.get(hid_s)
        if isinstance(e_h, dict):
            pool_online_entries.append(e_h)
            st_h = e_h.get("status")
            if isinstance(st_h, dict):
                pool_sts.append(st_h)
    sh = pick_share(pool_sts, pid, strict_scope=True) if pool_sts else {}
    if pcfg.get("share_state") in ("pending", "unsupported", "unavailable"):
        sh = {}

    return pool_online_entries, pool_sts, sh


def _pool_user_stats(pcfg: dict, by_host: dict[str, dict], hviews: list[dict],
                     raw_items: list[dict], shares: list[dict], *, projects: list[dict] | None = None,
                     users_map: dict, links: dict, fcfg: dict | None,
                     owner_cache: dict[str, tuple[str, str, str, bool]]) -> tuple[list[dict], float, float, bool, int, float | None]:
    """按单池在线主机 running 与本池去重排队列表 raw_items 聚合每位成员的实时统计（唯一实现，#1120/#1151）：
    返回 (user_stats, active_w, total_w, contended, crank_n, hl_h)。
    - 复用 fleet.account_person / legacy_person / share_key / scope_gpu_active_projects / fair_rank_state，确保人员归属、配色键、单池 GPU 活跃竞争者、竞争态与顺位与 overview.sched_view 1:1 同源；
    - 占卡统一复用 worker.pure.gpu_shares：优先汇总同池在线主机 status.running[].cards，缺 cards 字段的老快照过滤失效 UUID 后回退调用 gpu_shares（缺显存容量时自动等分），跳过 hold/ext/sus_on/vrel，经 _alloc_rounded_gpus 按真实合计舍入两位小数（不放大未满卡）。"""
    from . import fleet as F

    pid = pcfg.get("id")  # 独立机的 share 不带池 ID，严格匹配 None。
    legacy_adm, legacy_p = _legacy_member(users_map, links, fcfg)
    admin_p = legacy_p or F.ADMIN_PERSON
    legacy_pk = F.share_key(admin_p)

    pool_online_entries, pool_sts, sh = _pool_online_shares(pcfg, by_host, hviews)
    split_legacy_subject = _split_legacy_subject(legacy_adm, legacy_pk, fcfg, links, pool_sts, raw_items, sh, users_map)
    pw_map_pre = F.pool_person_weights(pcfg.get("member_weights"), fcfg, users_map=users_map, names=links)
    _proj_member_info = _make_proj_member_resolver(
        users_map, links, fcfg,
        legacy_adm=legacy_adm, legacy_p=legacy_p,
        split_legacy_subject=split_legacy_subject, owner_cache=owner_cache,
    )

    rows_by_user: dict[str, dict] = {}
    for s in shares:
        u = str(s.get("user") or "").strip().lower()
        if not u:
            continue
        ak = U._key(users_map, u) or u
        pk = F.share_key(F.account_person(ak, fcfg, names=links, users_map=users_map))
        w_val = float(s.get("weight") or 1)
        rows_by_user[u] = {
            "user": u,
            "name": str(s.get("name") or u),
            "pk": pk,
            "gpus": 0.0,
            "running": 0,
            "queued": 0,
            "weight": _norm_weight_num(w_val),
            "deserved": 0.0,
            "active": False,
            "admin": bool(s.get("admin")),
        }

    def _ensure_row(info: tuple[str, str, str, bool]) -> dict:
        u, disp, pk, is_adm = info
        row = rows_by_user.get(u)
        if row is None:
            # 已撤权的在跑任务仍记实际占用，不再占一份默认权重。
            account = legacy_adm.lower() if legacy_adm and pk == legacy_pk else u
            weighted = account in (pcfg.get("member_weights") or {}) and not pcfg.get("admin_priority")
            w_val = float(pw_map_pre.get(pk, 1.0)) if is_adm and (not pid or pcfg.get("owner") or weighted) else 0.0
            row = {
                "user": u,
                "name": disp,
                "pk": pk,
                "gpus": 0.0,
                "running": 0,
                "queued": 0,
                "weight": _norm_weight_num(w_val),
                "deserved": 0.0,
                "active": False,
                "admin": is_adm,
            }
            rows_by_user[u] = row
        return row

    # 管理员即使没有运行任务也可展开名下项目，不挤占公平份额。
    for account in CF.priority_admins(pcfg, users_map):
        pk = F.share_key(F.account_person(account, fcfg, names=links, users_map=users_map))
        _ensure_row((account.lower(), links.get(account, (None, None))[0] or account, pk, True))

    def _count_job(info: tuple[str, str, str, bool], project: str, field: str) -> None:
        row = _ensure_row(info)
        row[field] += 1
        jobs = row.setdefault("projects", {}).setdefault(project, {"running": 0, "queued": 0})
        jobs[field] += 1
        raw_gpus.setdefault(info[0], 0.0)
        proj_pk_map[project] = info[2]

    raw_gpus: dict[str, float] = {u: 0.0 for u in rows_by_user}
    live_gpu_wait_users: set[str] = set()
    active_pks: set[str] = set()
    proj_pk_map: dict[str, str] = {}

    for st in pool_sts:
        info_obj = st.get("info")
        gs_obj = info_obj.get("gpus") if isinstance(info_obj, dict) else None
        gs = [g for g in (gs_obj if isinstance(gs_obj, list) else ()) if isinstance(g, dict) and g.get("uuid") is not None]
        all_uuids = [str(g["uuid"]) for g in gs]
        valid_uuids = set(all_uuids)
        runs_obj = st.get("running")
        host_runs: list[tuple[dict, tuple[str, str, str, bool] | None]] = []
        for j in (runs_obj if isinstance(runs_obj, list) else ()):
            if not isinstance(j, dict) or U.job_is_hold(j):
                continue
            proj = j.get("project")
            info = None if j.get("joint") and j.get("pool") != pid else _proj_member_info(proj)
            if info is not None:
                _count_job(info, str(proj), "running")
            host_runs.append((j, info))
        if not host_runs:
            continue
        need_fb = any(
            info is not None and ((c := _num_or_none(j.get("cards"))) is None or c < 0.0)
            for j, info in host_runs
        )
        fb_shares: dict[int, float] = {}
        if need_fb:
            fb_jobs: list[dict] = []
            fb_ids: list[int] = []
            for j, _ in host_runs:
                fb_ids.append(id(j))
                u_clean = j["use"] if isinstance(j.get("use"), dict) else {}
                if j.get("excl") == "host" and all_uuids:
                    fb_jobs.append({**j, "use": u_clean})
                else:
                    jg_obj = j.get("gpus")
                    jg_list = jg_obj if isinstance(jg_obj, list) else []
                    j_uuids = [str(u) for u in jg_list if u is not None and str(u) in valid_uuids]
                    fb_jobs.append({**j, "gpus": j_uuids, "use": u_clean})
            raw_fb = gpu_shares(fb_jobs, gs)
            fb_shares = {orig_id: raw_fb.get(id(fj), 0.0) for orig_id, fj in zip(fb_ids, fb_jobs)}
        for j, info in host_runs:
            if info is None:
                continue
            u_obj = j.get("use")
            if j.get("ext") or (u_obj.get("sus_on") if isinstance(u_obj, dict) else None) or j.get("vrel"):
                continue
            raw_c = _num_or_none(j.get("cards"))
            share_g = raw_c if raw_c is not None and raw_c >= 0.0 else fb_shares.get(id(j), 0.0)
            if share_g > 0.0:
                raw_gpus[info[0]] = raw_gpus.get(info[0], 0.0) + share_g

    for item in raw_items:
        if not isinstance(item, dict) or U.job_is_hold(item):
            continue
        if item.get("joint") and item.get("wait_pool") != pid:
            continue
        proj = item.get("project")
        info = _proj_member_info(proj)
        if info is None:
            continue
        _count_job(info, str(proj), "queued")

    # 与 overview.sched_view 共用唯一 GPU 活跃参与者构造器（含严格在线过滤、完整清单去重与纯 CPU 排除）
    gpu_run_projs, gpu_wait_projs = F.scope_gpu_active_projects(pool_online_entries, pool_id=pid)
    for proj_s in gpu_run_projs | gpu_wait_projs:
        info = _proj_member_info(proj_s)
        if info is None:
            continue
        proj_pk_map[proj_s] = info[2]
        active_pks.add(info[2])
        if proj_s in gpu_wait_projs:
            _ensure_row(info)
            raw_gpus.setdefault(info[0], 0.0)
            live_gpu_wait_users.add(info[0])

    # 只用已求值的算力范围。改过范围但仍在跑或排队的项目保留上面的实际计数。
    if pid is not None:
        host_ids = set(pcfg["hosts"])
        for project in projects or ():
            scope = project.get("compute") or {}
            if pid not in (scope.get("pools") or ()) and host_ids.isdisjoint(scope.get("hosts") or ()):
                continue
            info = _proj_member_info(project["id"])
            if info and info[0] in rows_by_user:
                rows_by_user[info[0]].setdefault("projects", {}).setdefault(project["id"], {"running": 0, "queued": 0})

    rounded_gpus = _alloc_rounded_gpus(raw_gpus)
    pool_gpus = float(sum(int(h.get("gpus") or 0) for h in hviews if h.get("online")))
    for u, r in rows_by_user.items():
        g_val = rounded_gpus.get(u, 0.0)
        r["gpus"] = g_val
        r["active"] = g_val > 0 or u in live_gpu_wait_users
    contended, crank_n, hl_h, _ = _attach_pool_fair_ranks(
        pcfg, sh, rows_by_user, proj_pk_map, active_pks, gpu_run_projs, gpu_wait_projs,
        _proj_member_info, users_map=users_map, links=links, fcfg=fcfg,
        legacy_adm=legacy_adm, legacy_pk=legacy_pk, admin_p=admin_p, pool_gpus=pool_gpus,
    )
    out_rows = list(rows_by_user.values())
    for row in out_rows:
        if row["admin"] and not row["weight"]:
            row["fair_exempt"] = True
    if pcfg.get("admin_priority"):
        for row in out_rows:
            if row["admin"]:
                row.update(admin_priority=True, weight=0, deserved_pct=0.0, crank=None)
    active_w, tot_w = _member_entitlements(out_rows, pool_gpus)
    out_rows.sort(key=lambda r: (not r.get("admin_priority"), -float(r["gpus"]), -int(r["queued"]),
                                 -int(r["running"]), -float(r["weight"]), str(r["user"])))
    return out_rows, active_w, tot_w, contended, crank_n, hl_h


def _fair_capacity(rows: list[dict], pool_gpus: float) -> float:
    """普通成员按权重分配优先管理员占用以外的容量。"""
    return max(0.0, pool_gpus - sum(float(r.get("gpus") or 0) for r in rows if r.get("admin_priority") or r.get("fair_exempt")))


def _member_entitlements(rows: list[dict], pool_gpus: float) -> tuple[float, float]:
    """采集与撤权后的旧快照投影共用同一份额分母。"""
    pool_gpus = _fair_capacity(rows, pool_gpus)
    tot_w = sum(float(r.get("weight") or 0) for r in rows)
    active_w = 0.0
    for r in rows:
        r["deserved"] = round(pool_gpus * float(r.get("weight") or 0) / tot_w, 1) if pool_gpus > 0 and tot_w > 0 else 0.0
        if r.get("active"):
            active_w += float(r.get("weight") or 0)
    return round(active_w, 3), round(tot_w, 3)


def _is_redacted_pool_stats(p: dict) -> bool:
    """判断单池字典 p 是否已经过普通成员视角投影脱敏（#1130 重复投影幂等与跨查看者隔离）。"""
    if "idle_other_count" in p:
        return True
    raw_stats_obj = p.get("user_stats")
    if isinstance(raw_stats_obj, list):
        return any(isinstance(r, dict) and (r.get("other") is True or r.get("self") is True) for r in raw_stats_obj)
    return False


def _redacted_self(p: dict, who_low: str) -> dict | None:
    """仅当脱敏池中唯一的本人行属于当前查看者时返回该行。"""
    rows = p.get("user_stats")
    if not isinstance(rows, list) or not _is_redacted_pool_stats(p):
        return None
    matches = [r for r in rows if isinstance(r, dict) and r.get("self") is True]
    if len(matches) == 1 and str(matches[0].get("user") or "").strip().lower() == who_low:
        return matches[0]
    return None


def _derive_my_stat(p: dict, who_low: str) -> dict | None:
    """从单池完整快照提取普通成员本人的单池统计 my_stat（严格零他人明细，#1120/#1130）。
    若老格式快照缺少 user_stats 列表，返回 None 避免伪造 0 占用统计（前端自然降级为待刷新）；
    若输入已是普通成员脱敏快照：同一查看者直接幂等保留原 my_stat，跨查看者返回 None 绝不泄露他人统计。"""
    raw_stats_obj = p.get("user_stats")
    if not isinstance(raw_stats_obj, list):
        return None
    if _is_redacted_pool_stats(p):
        prev_self = _redacted_self(p, who_low)
        if prev_self is None:
            return None
        ms_obj = p.get("my_stat")
        if isinstance(ms_obj, dict):
            return dict(ms_obj)
        w_raw = prev_self.get("weight")
        my_w = float(w_raw) if isinstance(w_raw, (int, float)) and not isinstance(w_raw, bool) and w_raw > 0 else 1.0
        d_val = round(max(0.0, float(prev_self.get("deserved") or 0.0)), 1)
        out_red: dict = {
            "gpus": round(max(0.0, float(prev_self.get("gpus") or 0.0)), 2),
            "running": max(0, int(prev_self.get("running") or 0)),
            "queued": max(0, int(prev_self.get("queued") or 0)),
            "weight": _norm_weight_num(my_w),
            "deserved_all": d_val,
            "deserved_active": d_val,
        }
        if _fin(prev_self.get("local_puse")):
            out_red["local_puse"] = prev_self["local_puse"]
        puse_r = prev_self.get("puse")
        if isinstance(puse_r, (int, float)) and not isinstance(puse_r, bool) and math.isfinite(puse_r):
            out_red["puse"] = round(max(0.0, float(puse_r)), 3)
        cn_r = p.get("crank_n")
        cn_v = int(cn_r) if isinstance(cn_r, int) and not isinstance(cn_r, bool) and cn_r >= 2 else 0
        cr_r = prev_self.get("crank")
        if cn_v >= 2 and isinstance(cr_r, int) and not isinstance(cr_r, bool) and cr_r >= 1:
            out_red["crank"] = cr_r
            out_red["crank_n"] = cn_v
        return out_red
    raw_stats: list[dict] = [r for r in raw_stats_obj if isinstance(r, dict)]
    me_row = next((r for r in raw_stats if str(r.get("user") or "").strip().lower() == who_low), None)
    shares_obj = p.get("shares")
    shares_list: list[dict] = [s for s in shares_obj if isinstance(s, dict)] if isinstance(shares_obj, list) else []
    me_share = next((s for s in shares_list if str(s.get("user") or "").strip().lower() == who_low), None)
    mw_obj = p.get("member_weights")
    mw_raw: dict = mw_obj if isinstance(mw_obj, dict) else {}
    mw_low = {str(k).strip().lower(): float(v) for k, v in mw_raw.items()
              if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0}
    w_cand = (me_row.get("weight") if me_row else None) or (me_share.get("weight") if me_share else None) or mw_low.get(who_low, 1.0)
    my_w = float(w_cand) if isinstance(w_cand, (int, float)) and not isinstance(w_cand, bool) and w_cand > 0 else 1.0
    my_gpus = round(max(0.0, float(me_row.get("gpus") or 0.0)), 2) if me_row else 0.0
    my_run = max(0, int(me_row.get("running") or 0)) if me_row else 0
    my_q = max(0, int(me_row.get("queued") or 0)) if me_row else 0
    pool_gpus = _fair_capacity(raw_stats, float(p.get("gpus") or 0))
    tw_obj = p.get("total_w")
    tot_w = float(tw_obj) if isinstance(tw_obj, (int, float)) and not isinstance(tw_obj, bool) and tw_obj > 0 else 0.0
    if tot_w <= 0:
        tot_w = sum(float(r.get("weight") or 1) for r in raw_stats)
    if tot_w <= 0:
        tot_w = sum(float(s.get("weight") or 1) for s in shares_list)
    if me_row is None and me_share is None and tot_w > 0:
        tot_w += my_w
    elif tot_w <= 0:
        tot_w = my_w
    deserved_all = round(pool_gpus * my_w / tot_w, 1) if pool_gpus > 0 and tot_w > 0 else 0.0
    aw_obj = p.get("active_w")
    aw = float(aw_obj) if isinstance(aw_obj, (int, float)) and not isinstance(aw_obj, bool) and aw_obj > 0 else 0.0
    if me_row is not None and "active" in me_row:
        me_active = bool(me_row.get("active"))
    else:
        me_active = my_gpus > 0
    eff_aw = (aw if aw > 0 else my_w) if me_active else (aw + my_w)
    if tot_w > 0 and eff_aw > tot_w:
        eff_aw = tot_w
    deserved_active = round(min(pool_gpus, pool_gpus * my_w / eff_aw), 1) if pool_gpus > 0 and eff_aw > 0 else 0.0
    out_ms: dict = {
        "gpus": my_gpus,
        "running": my_run,
        "queued": my_q,
        "weight": _norm_weight_num(my_w),
        "deserved_all": deserved_all,
        "deserved_active": deserved_active,
    }
    if me_row and _fin(me_row.get("local_puse")):
        out_ms.update({k: me_row[k] for k in ("local_puse", "used_pct", "deserved_pct", "cuse_sum") if _fin(me_row.get(k))})
    puse_raw = me_row.get("puse") if me_row is not None else None
    if isinstance(puse_raw, (int, float)) and not isinstance(puse_raw, bool) and math.isfinite(puse_raw):
        out_ms["puse"] = round(max(0.0, float(puse_raw)), 3)
    cn_raw = p.get("crank_n")
    cn_val = int(cn_raw) if isinstance(cn_raw, int) and not isinstance(cn_raw, bool) and cn_raw >= 2 else 0
    cr_raw = me_row.get("crank") if me_row is not None else None
    if cn_val >= 2 and isinstance(cr_raw, int) and not isinstance(cr_raw, bool) and cr_raw >= 1:
        out_ms["crank"] = cr_raw
        out_ms["crank_n"] = cn_val
    return out_ms


def _build_self_stat_row(who_low: str, ms: dict, me_row: dict | None, who_name: str) -> dict:
    """用 my_stat 唯一口径组装普通成员本人行（消除与 my_stat.deserved_all 的双口径漂移，彻底不带 pk/admin）。"""
    g_self = round(max(0.0, float(ms.get("gpus") or 0.0)), 2)
    w_raw = ms.get("weight")
    w_self = float(w_raw) if isinstance(w_raw, (int, float)) and not isinstance(w_raw, bool) and w_raw > 0 else 1.0
    is_act = bool(me_row.get("active")) if (me_row is not None and "active" in me_row) else (g_self > 0)
    disp = str((me_row.get("name") if me_row else None) or who_name or who_low)
    row_out: dict = {
        "self": True,
        "user": who_low,
        "name": disp,
        "gpus": g_self,
        "running": max(0, int(ms.get("running") or 0)),
        "queued": max(0, int(ms.get("queued") or 0)),
        "weight": _norm_weight_num(w_self),
        "deserved": round(max(0.0, float(ms.get("deserved_all") or 0.0)), 1),
        "active": is_act,
    }
    puse_v = ms.get("puse")
    if isinstance(puse_v, (int, float)) and not isinstance(puse_v, bool) and math.isfinite(puse_v):
        row_out["puse"] = round(max(0.0, float(puse_v)), 3)
    cr_v = ms.get("crank")
    if isinstance(cr_v, int) and not isinstance(cr_v, bool) and cr_v >= 1:
        row_out["crank"] = cr_v
    return row_out


def attach_member_usage(pool_data: dict, totals_by_host: Mapping, waits: list[tuple[str, str, float]], *,
                        context: _StatsContext | None = None) -> None:
    """只把本池主机桶计入本池成员。按任务累加等待分钟，最后换算秒。"""
    from . import fleet as F

    users, links, fcfg, owners = context or stats_context()
    legacy_adm, legacy_p = _legacy_member(users, links, fcfg)
    legacy_key = f"_{F.share_key(legacy_p or F.ADMIN_PERSON)}"
    resolvers = {
        split: _make_proj_member_resolver(
            users, links, fcfg, legacy_adm=legacy_adm, legacy_p=legacy_p,
            split_legacy_subject=split, owner_cache=owners,
        ) for split in (False, True)
    }
    rows_by_host: dict[str, dict] = {}
    for pool in pool_data["pools"]:
        rows = {r["user"]: r for r in pool.get("user_stats") or ()}
        for row in rows.values():
            row.update(gpu_h=0.0, cpu_h=0.0, avg_wait_s=None)
        for host in pool.get("hosts", [pool]):
            if not host.get("returned"):
                rows_by_host[host["id"]] = rows

    def member_row(hid: str, project: str) -> dict | None:
        rows = rows_by_host.get(hid)
        if not rows:
            return None
        # 沿用该池实时统计已拆出的历史主体行。
        member = resolvers[legacy_key in rows](project)
        return rows.get(member[0]) if member else None

    for pid, buckets in totals_by_host.items():
        for hid, bucket in buckets.items():
            if row := member_row(hid, pid):
                for key in ("gpu_h", "cpu_h"):
                    row[key] += bucket[key]
    for hid, pid, minutes in waits:
        if row := member_row(hid, pid):
            row.setdefault("_waits", []).append(minutes)
    for pool in pool_data["pools"]:
        for row in pool.get("user_stats") or ():
            for key in ("gpu_h", "cpu_h"):
                row[key] = round(row[key], 3)
            if samples := row.pop("_waits", None):
                row["avg_wait_s"] = round(math.fsum(samples) * 60 / len(samples), 1)


def _member_usage_fields(row: dict) -> dict:
    return {k: row[k] for k in ("gpu_h", "cpu_h", "avg_wait_s", "local_puse", "used_pct", "deserved_pct", "cuse_sum")
            if _fin(row.get(k)) or (k == "avg_wait_s" and k in row and row[k] is None)}


def _member_stats(p: dict, who_low: str, my_stat: dict | None, *, who_name: str = "", cfg: dict, people) -> list[dict] | None:
    """成员只看同池人员汇总。逐次核当前成员名单，已脱敏的视图不能跨查看者恢复身份。"""
    raw = p.get("user_stats")
    if not isinstance(raw, list):
        return None
    redacted = _is_redacted_pool_stats(p)
    me = next((r for r in raw if isinstance(r, dict) and str(r.get("user") or "").lower() == who_low), None)
    if redacted and (me is None or not me.get("self")):
        return None
    rows = [_build_self_stat_row(who_low, my_stat, me, who_name)] if my_stat else []
    if rows and me:
        rows[0].update(_member_usage_fields(me))
    for r in raw:
        if not isinstance(r, dict) or r is me:
            continue
        name = r.get("name")
        if redacted:
            if not r.get("other"):
                continue
        else:
            user = str(r.get("user") or "").lower()
            if not user or not U._pool_member_account(user, cfg, people.users):
                continue
            account = U._key(people.users, user)
            bound = people.links.get(account, (None, None))[0]
            if bound:
                name = bound
            elif name == (account or user):
                continue  # 上游未绑定时回落到账号，仅管理员可见
        if not isinstance(name, str) or not name:
            continue
        row = {k: r[k] for k in ("gpus", "queued", "running", "weight", "deserved", "puse", "crank") if _fin(r.get(k))}
        if r.get("admin_priority"):
            row["admin_priority"] = True
        rows.append({**row, **_member_usage_fields(r), "name": name, "other": True, "active": bool(r.get("active"))})
    rows.sort(key=lambda r: (not r.get("admin_priority"), -(r.get("gpus") or 0), -(r.get("queued") or 0), not r.get("self"), r["name"]))
    return rows


# ---------- 每轮主循环 ----------
def tick(hosts: list[dict], regs: list[dict], t: float, *, lan_ok: bool = True,
         pool_map: dict[str, dict] | None = None, context: _StatsContext | None = None,
         projects: list[dict] | None = None, rows: PV.QueueRows | None = None) -> dict | None:
    """共有型算力池每轮的看板一侧（overview.collect 调）：池里的清单只登记在共享队列（hosts/<池>/shared），由池内各台逐行认领，看板不落机、不搬（#671 PR4a）。
    这里只做两件事：记可能认领共享清单的主机的连续失联（claim_view 冻结认领行用；池与同盘域 domain 都要，没配池也记）、
    出全局快照 snap["pool"] = {pools: [...]}（主机水位、份额、共享队列统计）。未配置任何池时快照返回 None。"""
    all_h = {str(h["id"]): h for h in CF.all_hosts()}
    rows = rows or PV.QueueRows({e["id"]: e for e in hosts})
    by_host = {h: e for h, e in rows.hosts.items() if CP.caps_of_entry(e).source != "ephemeral"}
    pm_err = None
    if pool_map is None:
        try:
            pool_map = CF.pools()
        except CF.ConfigError as e:
            pool_map, pm_err = {}, str(e)

    pst = load_json(state_file(), {}) or {}
    down_state: dict[str, dict] = {k: dict(v) for k, v in (pst.get("down_state") or {}).items() if isinstance(v, dict)}

    # 可能认领共享清单行的主机（池内、借来的，以及同盘域 domain 的自用主机，#671：口径同 claim_sources 的 may_claim）连续失联状态
    # （复用 health.link_step 唯一实现，离网 ok=None 清零未判掉线的计数）：失联满 POOL_DOWN_S 的，它认领着的行在 claim_view 里冻结，可以强制作废认领。
    # 多记几台不认领的无妨：冻结只作用于它认领着的行
    all_pool_hids = {hid for p in pool_map.values() for hid in p["hosts"]} | {
        hid for hid, h in all_h.items() if not h.get("returned") and (may_claim(h) or PJ._is_direct_borrow(h))}
    for hid in all_pool_hids:
        e = by_host.get(hid)
        if not e:
            down_state.pop(hid, None)
            continue
        hs = down_state.setdefault(hid, {})
        ok = None if not lan_ok else bool(not e.get("error") and e.get("worker_up"))
        if HL.link_step(cast(HL.LinkState, hs), ok, t, down_s=POOL_DOWN_S) == "down":
            hs["down"] = f"主机离线/worker 失联满 {POOL_DOWN_S // 60} 分钟"
    down_state = {hid: st for hid, st in down_state.items()
                  if hid in all_pool_hids and (st.get("fails") or st.get("down"))}
    if LS.primary():
        save_json(state_file(), {"t": round(t), "down_state": down_state})
    if pm_err:
        return {"error": pm_err, "pools": []}
    if not pool_map:
        return None
    users_map, links, fcfg, owner_cache = context or stats_context()

    policies = fair_policies(pool_map, users_map, {*PJ.registered(), *(p["id"] for p in projects or ())},
                             {h: (e.get("status") or {}).get("caps") or () for h, e in by_host.items()}, fcfg)
    joint_items = _joint_items(rows, regs, t)
    unique: dict[tuple, set[str]] = {}
    out_pools: list[dict] = []
    flags_by_host: dict[str, dict] = {}
    for pid, pcfg in pool_map.items():
        for hid in pcfg["hosts"]:
            hid_s = str(hid)
            if hid_s not in flags_by_host:
                e_h = by_host.get(hid_s)
                hc_h = all_h.get(hid_s) or {}
                if e_h and not hc_h.get("returned") and not e_h.get("error") and e_h.get("worker_up") and isinstance(e_h.get("status"), dict):
                    flags_by_host[hid_s] = _host_gpu_card_flags(e_h["status"])
        hviews = [_host_view(hid, all_h, by_host, t, fl=flags_by_host.get(str(hid))) for hid in pcfg["hosts"]]
        sources = CF.pool_share_scope(pid, pool_map)
        state = _share_state(pid, pool_map, by_host, policies.get(pid, {}))
        pcfg = {**pcfg, "share_state": state}
        shares = pool_shares(pcfg, users_map=users_map, links=links)
        pcfg = {**pcfg, "member_weights": CF.effective_weights(pcfg, pcfg.get("member_weights") or {}, users_map=users_map)}
        raw_items = _collect_pool_queue_items(pid, pcfg, by_host, regs, hviews=hviews, now=t, joint_items=joint_items)
        home = next((CP.shared_home_of_entry(by_host[h]) for h in pcfg["hosts"] if h in by_host), None)
        for x in raw_items:
            if not U.job_is_hold(x):
                unique.setdefault(x.get("_request") or PV.queue_key(home, x.get("host"), x, x), set()).add(pid)
        q_stats = _shared_stats(pid, pcfg, by_host, regs, hviews=hviews, now=t, raw_items=raw_items, rows=rows)
        u_stats, active_w, total_w, contended, crank_n, hl_h = _pool_user_stats(
            pcfg, by_host, hviews, raw_items, shares, projects=projects,
            users_map=users_map, links=links, fcfg=fcfg, owner_cache=owner_cache,
        )
        gpu_models = _pool_gpu_models(pcfg, by_host, hviews)
        drain_ts, drain_prep = _pool_drain_stats(pid, pcfg, by_host, hviews, t, regs=regs)
        out_pools.append({
            "share_group": pcfg.get("share_group"), "share_state": state,
            **({"fair_epoch": pcfg["fair_epoch"]} if pcfg.get("fair_epoch") else {}),
            "share_pools": sources, "share_pool_count": len(sources),
            "id": pid,
            "host_id": pcfg["host_id"],
            "label": pcfg["label"],
            "exclusive": pcfg["exclusive"],
            "auto_renew": pcfg.get("auto_renew"),
            **_limit_status(pcfg, by_host),
            "admin_priority": bool(pcfg.get("admin_priority")),
            "members": list(pcfg["members"]),
            "member_weights": dict(pcfg.get("member_weights") or {}),
            "shares": shares,
            "active_w": active_w,
            "total_w": total_w,
            "contended": contended,
            "crank_n": crank_n,
            "hl_h": hl_h,
            "user_stats": u_stats,
            "hosts": hviews,
            "online": sum(1 for h in hviews if h["online"]),
            "total": sum(1 for h in hviews if not h["returned"]),
            "gpus": sum(h["gpus"] for h in hviews if h["online"]),
            "free_gpus": sum(h["free_gpus"] for h in hviews if h["online"]),
            **_load_metrics(pcfg, by_host, hviews, flags_by_host, t),
            "gpu_models": gpu_models,
            "drain_ts": drain_ts,
            "drain_prep": drain_prep,
            "running": sum(h["running"] for h in hviews if h["online"]),
            "queued": sum(h["queued"] for h in hviews if h["online"]),
            "queue": q_stats,
        })
    # 分页前按可见池组合和项目汇总，查看时按当前项目权限计数。
    buckets: dict[tuple, dict[str, int]] = {}
    for (_, project, _, _), ids in unique.items():
        counts = buckets.setdefault(tuple(sorted(ids)), {})
        counts[project or ""] = counts.get(project or "", 0) + 1
    return {"pools": out_pools, "unique_queued": len(unique), "_queue_counts": list(buckets.items())}


def _visible_count(source: dict, rows: list[dict], own: set[str], *, who_low: str | None = None) -> dict:
    if "unique_queued" not in source:
        return {}
    visible = {p["id"] for p in rows}
    if "_queue_counts" in source:
        total = mine = 0
        complete = True
        for ids, counts in source["_queue_counts"]:
            if not visible.intersection(ids):
                continue
            if isinstance(counts, int):  # 旧快照只有各池组合总数，不能推断个人排队
                total += counts
                complete = False
            else:
                total += sum(counts.values())
                mine += sum(n for project, n in counts.items() if project in own)
        return {"unique_queued": total, **({"my_unique_queued": mine} if complete else {})}
    pools = source.get("pools") or []
    if len(visible) == len(pools):
        out = {"unique_queued": source["unique_queued"]}
        if who_low and pools and "my_unique_queued" in source and all(_redacted_self(p, who_low) for p in pools):
            out["my_unique_queued"] = source["my_unique_queued"]
        return out
    return {}


def _scan_pool_activity(pid: str, *, snap: dict | None = None,
                        pool_map: dict[str, dict] | None = None) -> tuple[int, set[str]]:
    """共有算力池 pid 还没跑完的清单的唯一扫描实现：返回 (条数, 涉及项目集合)。按全局快照的登记：池共享队列里没空、没休眠的。"""
    snap = snapshot() if snap is None else snap
    if not isinstance(snap, dict):
        return 0, set()
    if pool_map is None:
        try:
            pool_map = CF.pools()
        except CF.ConfigError:
            pool_map = {}
    pcfg = pool_map.get(pid)
    phid = pcfg["host_id"] if pcfg else pool_host_id(pid)
    regs = snap.get("regs") or []
    keys: set[str] = set()
    projs: set[str] = set()
    for q in [q for x in regs if x.get("host") == phid for q in x.get("queues") or [] if q.get("shared")]:
        if q.get("root") and q.get("jobs") and not q.get("empty") and not q.get("sleeping"):
            keys.add(key(q["root"], q["jobs"]))
            if q.get("project"):
                projs.add(str(q["project"]))
    # 只余这一池可认领时，删除或换盘沿用原有未完成清单的阻拦。
    from .joint import last_consumer
    for reg in last_consumer(pid):
        keys.add(key(reg["root"], reg["jobs"]))
        projs.add(reg["project"])
    return len(keys), projs


def pool_activity(pid: str, *, snap: dict | None = None, pool_map: dict[str, dict] | None = None) -> dict:
    """共有算力池 pid 还没跑完的清单条数 {lists}（save_pool 换共享域、remove_pool 与 manage_data 共用）。"""
    n, _ = _scan_pool_activity(pid, snap=snap, pool_map=pool_map)
    return {"lists": n}


def _host_busy_why(hid: str, snap: dict | None) -> str:
    """检查常驻主机 hid 当前是否有在跑/排队任务、未完成登记队列，或状态/队列无法核实（manage_data 与 demote_fleet_server 共用，#434）。"""
    if not isinstance(snap, dict):
        return "无法读取主机任务状态"
    e = next((x for x in (snap.get("hosts") or []) if isinstance(x, dict) and str(x.get("id") or "") == hid and CP.caps_of_entry(x).source != "ephemeral"), None)
    if e is not None:
        if e.get("error") or e.get("stale") or not isinstance(e.get("status"), dict):
            return "无法读取主机任务状态（离线或采集失败）"
        st = e["status"]
        running = [j for j in (st.get("running") or []) if isinstance(j, dict)]
        waiting = [w for w in (st.get("waiting") or []) if isinstance(w, dict)]
        if running or waiting:
            parts = []
            if running:
                parts.append(f"{len(running)} 个在跑")
            if waiting:
                parts.append(f"{len(waiting)} 个排队")
            return f"主机上仍有 {' / '.join(parts)} 任务"
    for x in snap.get("regs") or []:
        if not isinstance(x, dict) or str(x.get("host") or "") != hid:
            continue
        if x.get("queues") is None or x.get("stale"):
            return "无法读取主机登记队列状态"
        active_qs = [q for q in x["queues"] if isinstance(q, dict) and not q.get("empty") and not q.get("sleeping")]
        if active_qs:
            return f"主机上仍有 {len(active_qs)} 条未完成登记队列"
    return ""


def _stop_worker_for_mode_switch(h: dict, reason: str, *, stop_fn: _Stop | None = None, strict: bool = False) -> str:
    """在 member_auto 与常驻 [[hosts]] 之间切换权限/保活模式时，停止旧模式 worker（写 auto:<reason>，不中断在跑任务），
    交由下一轮 overview.relaunch 按新模式自动重新拉起或恢复仅监控（#434）。
    strict=True（旧 worker 在跑或状态不可读时）若不在内网或停止失败直接抛 ConfigError 中止操作，防旧模式进程遗留。"""
    from . import lan as L
    from . import workerctl as W
    if stop_fn is None and not L.check()["ok"]:
        if strict:
            raise CF.ConfigError(f"当前不在内网，无法停止 {h.get('id')} 上的旧模式 worker，已中止操作（恢复内网后重试）")
        return "（当前不在内网，未切换远端旧 worker 进程）"
    try:
        rc, out = stop_fn(h, reason) if stop_fn is not None else W.stop_managed_worker(h, reason)
        if rc == 0:
            return "（已平滑停止旧模式 worker，不中断在跑任务）"
        tail = ((out or "").strip().splitlines() or [f"退出码 {rc}"])[-1][:120]
        if strict:
            raise CF.ConfigError(f"未能停止 {h.get('id')} 上的旧模式 worker（{tail}），已中止操作以防旧模式进程遗留")
        return f"（切换旧 worker 进程未完成：{tail}）"
    except CF.ConfigError:
        if strict:
            raise
        return "（切换旧 worker 进程未完成）"
    except OSError as x:
        if strict:
            raise CF.ConfigError(f"未能停止 {h.get('id')} 上的旧模式 worker（{x}），已中止操作以防旧模式进程遗留") from x
        return f"（切换旧 worker 进程未完成：{x}）"


def promote_fleet_server(sid: str, *, confirmed: bool, by: str, snap: dict | None = None, stop_fn: _Stop | None = None) -> dict:
    """将 [[fleet.servers]] 中在线、未借用、尚未登记为 [[hosts]] 的组内服务器一键登记为常驻主机（#434，POST /api/fleet/promote 唯一实现）：
    - 严格过 lease.need 与 HOSTS_LOCK；
    - 要求显式 confirmed=True（遵守组内他人服务器“已说好”规则）；
    - 自动继承模板/_guest_tpl → [fleet] → [[fleet.servers]] 的 python/data_root/worker_home/ka_bin/shared/lease_days 及 ssh/port/label（复用 config.fleet_host_label），
      沿用组内 known_hosts，设 worker="auto"、share="pool"；
    - 若目标原为 member_auto 且快照显示旧 worker 在跑或状态不可读（error/stale/status=None），先于锁外严格停止旧 worker（auto:promote，不中断在跑任务），
      确认停止成功后再二次加锁复核并写入 [[hosts]]，失败则中止，避免旧 LABMON_RESTRICT_PROJECTS=1 / LABMON_NO_KA=1 进程滞留；
    - 复用 config.add_host(..., allow_fleet_id=True) 原子落盘并记 config 审计事件，清理 sent/relaunch 缓存。"""
    LS.need("将组内服务器登记为常驻主机")
    sid = str(sid or "").strip()
    if not sid:
        raise CF.ConfigError("服务器 id 不能为空")
    if confirmed is not True:
        raise CF.ConfigError("将组内服务器登记为常驻主机前，须先确认已与持有人说好（confirmed=true）")
    from . import fleet as F
    from . import fleetops as FO
    from . import overview as O
    snap_cur = snapshot() if snap is None else snap
    snap_e = next((x for x in ((snap_cur or {}).get("hosts") or []) if isinstance(x, dict) and str(x.get("id") or "") == sid), None)

    def _validate_locked() -> tuple[dict | None, dict, str]:
        hf = CF.hosts_file()
        if not hf.exists():
            raise CF.ConfigError("主机清单不存在")
        raw = CF._read_toml(hf)
        raw_hosts = [dict(h) for h in raw.get("hosts") or [] if isinstance(h, dict) and h.get("id")]
        fcfg = raw.get("fleet") or {}
        servers = [dict(s) for s in fcfg.get("servers") or [] if isinstance(s, dict) and s.get("id")]
        s = next((x for x in servers if str(x["id"]) == sid), None)
        if not s:
            raise CF.ConfigError(f"组内服务器里没有 {sid}")
        if F.borrowed(s):
            raise CF.ConfigError(f"{sid} 当前处于借用中，请先归还后再登记为常驻主机")
        if sid in FO.busy():
            raise CF.ConfigError(f"{sid} 正在执行平台操作，请等操作结束后再登记为常驻主机")
        ms = CF.member_manage_state(s, raw_hosts)
        if ms.get("hosted"):
            raise CF.ConfigError(f"{sid} 已登记在常驻主机 [[hosts]] 中")
        if not s.get("ssh"):
            raise CF.ConfigError(f"组内服务器 {sid} 缺少 ssh 地址")
        old_member_h = None
        if ms.get("on") and ms.get("account"):
            # 所有 member_auto 启动时均带 LABMON_NO_KA=1（普通账号另带 LABMON_RESTRICT_PROJECTS=1），升格常驻前需停止旧 worker 切换运行模式
            old_member_h = CF.member_host(s, raw_hosts, cast(str, ms["account"]), fcfg)
        tpl = CF._guest_tpl(raw_hosts)
        entry: dict = {}
        inherit_keys = ("python", "data_root", "worker_home", "ka_bin", "shared", "lease_days")
        for k in inherit_keys:
            if tpl.get(k) is not None:
                entry[k] = tpl[k]
        for src in (fcfg, s):
            for k in inherit_keys:
                if src.get(k) is not None:
                    entry[k] = src[k]
            if src.get("home") is not None and src.get("worker_home") is None:
                entry["worker_home"] = src["home"]
            if src.get("ka") is not None and src.get("ka_bin") is None:
                entry["ka_bin"] = src["ka"]
        if entry.get("lease_days") is None:
            entry["lease_days"] = F.DEFAULT_LEASE_DAYS
        entry.update({
            "id": sid,
            "label": CF.fleet_host_label(s),
            "ssh": str(s["ssh"]),
            "port": int(s.get("port") or CF.PORT),
            "known_hosts": str(F.state_file("known_hosts")),
            "platform_kind": "scm",
            "worker": "auto",
            "share": "pool",
        })
        hd = CF.host_defaults(dict(entry))
        if not CF.share_host(hd):
            raise CF.ConfigError(f"{sid} 的 SSH 地址为本机或回环地址，不可登记为共有算力池常驻主机")
        holder = str(s.get("holder") or "").strip()
        who_tag = f"（持有人 {holder}）" if holder else ""
        why = f"{by} 将组内服务器 {sid}{who_tag} 登记为常驻主机（share=pool，已与持有人确认）"
        storage.inherit_domain(entry, tpl, write=True)
        return old_member_h, entry, why

    with CF.HOSTS_LOCK:
        old_member_h, entry, why = _validate_locked()
    switch_note = ""
    if old_member_h is not None:
        need_strict = bool(
            snap_e is not None
            and (snap_e.get("worker_up") or snap_e.get("error") or snap_e.get("stale") or not isinstance(snap_e.get("status"), dict))
        )
        if need_strict:
            # 先在锁外严格确认停掉旧 member_auto worker，失败直接中止且不写 [[hosts]]
            switch_note = _stop_worker_for_mode_switch(old_member_h, "promote", stop_fn=stop_fn, strict=True)
        elif snap_e is None:
            switch_note = _stop_worker_for_mode_switch(old_member_h, "promote", stop_fn=stop_fn, strict=False)
    with CF.HOSTS_LOCK:
        _, entry, why = _validate_locked()
        CF.add_host(entry, why, allow_fleet_id=True)
    O.clear_sent(sid)
    O.clear_relaunch(sid)
    return {
        "id": sid,
        "msg": f"已将组内服务器 {sid} 登记为常驻主机（share=pool），可在算力池中勾选入池{switch_note}",
        "host": entry,
    }


def demote_fleet_server(sid: str, *, by: str, snap: dict | None = None, stop_fn: _Stop | None = None) -> dict:
    """将源自 [[fleet.servers]]、已不在任何共有算力池且无活跃任务的常驻 [[hosts]] 一键撤回（#434，POST /api/fleet/demote 唯一实现）：
    - 严格过 lease.need 与 HOSTS_LOCK；
    - 校验目标同时属于 [[fleet.servers]] 与 [[hosts]]、不在任何共有算力池中、无在途平台操作、且无在跑/排队任务或未完成队列（状态/队列不可读时拒撤回）；
    - 只要旧常驻 worker 正在运行（worker_up=True），无论撤回后回落仅监控还是 member_auto（含管理员与普通用户），
      均先于锁外严格停止旧常驻 worker（auto:demote），确认停止成功后再二次加锁复核并移除 [[hosts]]，失败中止保留 [[hosts]]；
    - 复用 config.remove_host 原子移除并记 config 审计事件，清理 sent/relaunch 缓存。"""
    LS.need("撤回组内服务器的常驻主机登记")
    sid = str(sid or "").strip()
    if not sid:
        raise CF.ConfigError("服务器 id 不能为空")
    from . import fleetops as FO
    from . import overview as O
    snap = snapshot() if snap is None else snap
    snap_e = next((x for x in ((snap or {}).get("hosts") or []) if isinstance(x, dict) and str(x.get("id") or "") == sid), None)
    worker_up = bool(snap_e is not None and snap_e.get("worker_up"))

    def _validate_locked() -> tuple[dict, dict]:
        hf = CF.hosts_file()
        if not hf.exists():
            raise CF.ConfigError("主机清单不存在")
        raw = CF._read_toml(hf)
        raw_hosts = [dict(h) for h in raw.get("hosts") or [] if isinstance(h, dict) and h.get("id")]
        fcfg = raw.get("fleet") or {}
        servers = [dict(s) for s in fcfg.get("servers") or [] if isinstance(s, dict) and s.get("id")]
        s = next((x for x in servers if str(x["id"]) == sid), None)
        if not s:
            raise CF.ConfigError(f"{sid} 不是源自组内服务器，不能在此撤回常驻登记")
        if sid in FO.busy():
            raise CF.ConfigError(f"{sid} 正在执行平台操作，请等操作结束后再撤回常驻登记")
        old_h = next((h for h in raw_hosts if str(h["id"]) == sid), None)
        if old_h is None:
            raise CF.ConfigError(f"{sid} 当前未登记在常驻主机 [[hosts]] 中")
        try:
            pm = CF.pools(raw)
        except CF.ConfigError:
            pm = {}
            for pid, pval in (raw.get("pools") or {}).items():
                if isinstance(pval, dict):
                    pm[str(pid)] = {"id": str(pid), "label": str(pval.get("label") or pid),
                                    "hosts": [str(x) for x in (pval.get("hosts") or [])]}
        for pcfg in pm.values():
            if sid in pcfg["hosts"]:
                raise CF.ConfigError(f"{sid} 仍在算力池「{pcfg['label']}」中，请先将其移出算力池后再撤回常驻登记")
        busy_why = _host_busy_why(sid, snap)
        if busy_why:
            raise CF.ConfigError(f"{sid} 暂不可撤回常驻登记：{busy_why}，请等任务结束或恢复核实后再试")
        return s, old_h

    with CF.HOSTS_LOCK:
        s, old_h = _validate_locked()
    switch_note = ""
    if worker_up:
        # 无论撤回后回落仅监控还是 member_auto（均需切换 LABMON_NO_KA=1 / LABMON_RESTRICT_PROJECTS=1），先于锁外严格停止旧常驻 worker
        switch_note = _stop_worker_for_mode_switch(old_h, "demote", stop_fn=stop_fn, strict=True)
    with CF.HOSTS_LOCK:
        s, _ = _validate_locked()
        holder = str(s.get("holder") or "").strip()
        who_tag = f"（持有人 {holder}）" if holder else ""
        why = f"{by} 撤回组内服务器 {sid}{who_tag} 的常驻主机登记"
        CF.remove_host(sid, why)
    O.clear_sent(sid)
    O.clear_relaunch(sid)
    return {
        "id": sid,
        "msg": f"已撤回 {sid} 的常驻主机登记（恢复按组内服务器管理）{switch_note}",
    }


def _manage_hosts(raw_hosts: list[dict], who: U.Ident | None, host_to_pool: _Hosts,
                  fleet_by_id: _Hosts, snap: dict, snap_by_id: _Hosts) -> list[dict]:
    hosts_out: list[dict] = []
    for raw_h in raw_hosts:
        h = dict(raw_h)
        if h.get("borrow_until"):
            h["borrow"] = {"holder": h.get("borrow_from"), "swap": True}
        hd = CF.host_defaults(h)
        if CF.is_other_private_host(hd, who):
            continue
        hid = hd["id"]
        returned = bool(hd.get("returned"))
        hc = CP.host_caps(hd)
        standalone = hc.home[0] == "local"
        borrowed = bool(hd.get("borrow"))
        shared_ok = CF.share_host(hd)
        why = ""
        if returned:
            why = "主机已归还"
        elif not shared_ok:
            why = "本机或回环 SSH 不可入池"
        else:
            ok_join, join_why = CP.supports(hc, "pool_join")
            if not ok_join:
                why = join_why
        owner_pool = host_to_pool.get(hid)
        fsrc = fleet_by_id.get(hid)
        from_fleet = fsrc is not None
        demote_why = ""
        can_demote = False
        if from_fleet and owner_pool is None:
            busy_why = _host_busy_why(hid, snap)
            if busy_why:
                demote_why = f"{busy_why}，暂不可撤回常驻"
            else:
                can_demote = True
        se_info = ((snap_by_id.get(hid) or {}).get("status") or {}).get("info")
        se_gpus = (se_info.get("gpus") or []) if isinstance(se_info, dict) else []
        ngpus = len(se_gpus) if isinstance(se_info, dict) else None
        gpu_names = [str(g.get("name") or "") for g in se_gpus if isinstance(g, dict) and g.get("name")]
        hosts_out.append({
            "id": hid,
            "label": hd.get("label") or hid,
            **({"short": hd["short"]} if hd.get("short") else {}),
            "shared_root": DK.shared_root_for(hd),
            "worker_home": hd["worker_home"],
            "gpus": ngpus,
            **({"gpu_names": gpu_names} if gpu_names else {}),
            "returned": returned,
            "standalone": standalone,
            "borrow": borrowed,
            "share_host": shared_ok,
            "eligible": not why,
            "why": why,
            "pool_id": owner_pool["id"] if owner_pool else None,
            "pool_label": owner_pool["label"] if owner_pool else None,
            "from_fleet": from_fleet,
            "fleet_holder": str(fsrc.get("holder") or "") if fsrc else "",
            "can_demote": can_demote,
            "demote_why": demote_why,
        })
    return hosts_out


def manage_data(snap: dict | None = None, *, who: U.Ident | None = None) -> dict:
    """管理员 GUI 新建/编辑算力池所需的候选数据（GET /api/pools/options，仅内网管理员调用，绝不下发给普通用户）。
    实时读取 hosts.toml 与 users.json，返回当前池定义（含 user_root_prefix）、候选 [[hosts]]（含 worker_home、已归属池、是否源自组内及可撤回状态；
    自动排除他人个人私有主机，#479）、尚未接入 [[hosts]] 的 [[fleet.servers]] 组内服务器只读摘要与可登记状态（复用 config.member_manage_state，零 SSH）与已开通普通账号列表。"""
    snap = snapshot() if snap is None else snap
    hf = CF.hosts_file()
    raw = CF._read_toml(hf) if hf.exists() else {}
    pool_error = None
    try:
        pm = CF.pools(raw)
    except CF.ConfigError as e:
        pm, pool_error = {}, str(e)
    if who is not None:
        pm = {pid: p for pid, p in pm.items() if pool_visible(who, p)}
    host_to_pool: dict[str, dict] = {}
    for pcfg in pm.values():
        for hid in pcfg["hosts"]:
            host_to_pool[hid] = pcfg
    fleet_raw = [dict(s) for s in (raw.get("fleet") or {}).get("servers") or [] if isinstance(s, dict) and s.get("id")]
    fleet_by_id = {str(s["id"]): s for s in fleet_raw}
    raw_hosts = [dict(h) for h in raw.get("hosts") or [] if isinstance(h, dict) and h.get("id")]
    snap_by_id = {str(e["id"]): e for e in (snap or {}).get("hosts") or [] if isinstance(e, dict) and e.get("id")}
    hosts_out = _manage_hosts(raw_hosts, who, host_to_pool, fleet_by_id, snap, snap_by_id)
    pools_out: list[dict] = []
    users_map = U._read()["users"]
    for pid, pcfg in pm.items():
        act = pool_activity(pid, snap=snap, pool_map=pm)
        pools_out.append({
            "share_group": pcfg.get("share_group"), "share_pools": CF.pool_share_scope(pid, pm),
            **(U.management_fields(pcfg.get("owner"), U.can_manage_pool(who, pcfg)) if U.full_view(who) else {}),
            "id": pid,
            "host_id": pcfg["host_id"],
            "label": pcfg["label"],
            "hosts": list(pcfg["hosts"]),
            "members": list(pcfg["members"]),
            "member_weights": CF.effective_weights(pcfg, pcfg.get("member_weights") or {}, users_map=users_map, keep_unknown=True),
            "exclusive": bool(pcfg["exclusive"]),
            "auto_renew": pcfg.get("auto_renew"),
            **_limit_status(pcfg, snap_by_id),
            "admin_priority": bool(pcfg.get("admin_priority")),
            "worker_home": pcfg["worker_home"],
            "user_root_prefix": pcfg.get("user_root_prefix"),
            "lists": act["lists"],
        })
    links = U.people_of(users_map)
    users_out = [
        {"name": k, "fleet_person": links.get(k, (None, None))[0]}
        for k, u in sorted(users_map.items(), key=lambda x: x[0].lower())
        if u.get("role") != "admin"
    ]
    admins_out = [
        {"name": k, "fleet_person": links.get(k, (None, None))[0]}
        for k, u in sorted(users_map.items(), key=lambda x: x[0].lower())
        if u.get("role") == "admin"
    ]
    fleet_out: list[dict] = []
    if fleet_raw:
        for s in fleet_raw:
            sid = str(s["id"])
            ms = CF.member_manage_state(s, raw_hosts, links=links, snap_e=snap_by_id.get(sid))
            if ms.get("hosted"):
                continue
            st_code = ms.get("state")
            can_promote = False
            if st_code == "borrowed":
                fstate, fstatus = "borrowed", "借用中"
                _, fwhy = CP.supports(
                    CP.host_caps({"id": sid, "borrow": {"holder": s.get("holder"), "since": 1}}, pool_map={}),
                    "pool_join",
                )
            elif ms.get("on"):
                fstate, fstatus = "member", "仅本人调度"
                fwhy = "已接入持有人本人调度，尚未登记为常驻主机（可点击右侧「登记为常驻」以加入算力池）"
                can_promote = bool(s.get("ssh"))
            elif st_code == "opt_out":
                fstate, fstatus = "monitor_only", "仅监控"
                fwhy = "仅监控，尚未登记为常驻主机（可点击右侧「登记为常驻」以加入算力池）"
                can_promote = bool(s.get("ssh"))
            else:
                fstate, fstatus = "no_account", "仅监控"
                fwhy = "仅监控（持有人未开通看板账号），尚未登记为常驻主机（可点击右侧「登记为常驻」以加入算力池）"
                can_promote = bool(s.get("ssh"))
            fleet_out.append({
                "id": sid,
                "label": s.get("label") or sid,
                "holder": str(s.get("holder") or ""),
                "pool": str(s.get("pool") or ""),
                "state": fstate,
                "status": fstatus,
                "why": fwhy,
                "can_manage": bool(ms.get("can_toggle")),
                "can_promote": can_promote,
            })
    return {"pools": pools_out, "hosts": hosts_out, "fleet_servers": fleet_out, "users": users_out, "admins": admins_out, "error": pool_error}


# ---------- 权限裁剪与命令行状态排版 ----------
_USER_POOL_KEYS: tuple[str, ...] = (
    "max_job_min", "job_limit_status",
    "id", "host_id", "label", "exclusive", "auto_renew",
    "hosts", "online", "total", "gpus", "free_gpus", "sched_free_gpus",
    "max_free_gpus", "gpu_specs", "gpu_models", "max_card_free_mb",
    "shareable_cards", "shareable_max_free_mb",
    "next_free_ts", "drain_ts", "drain_prep", "alloc_24h", "alloc_24h_cov", "util_24h", "util_24h_cov", "running", "queued",
    "active_w", "total_w", "contended", "crank_n", "hl_h", "share_pool_count", "share_state",
)


def member_stats_view(p: dict, who_low: str, who_name: str, cfg: dict, people) -> dict:
    """共有池和单机表都只保留本人和当前成员的只读统计。"""
    np: dict = {}
    ms = _derive_my_stat(p, who_low)
    if ms is not None:
        np["my_stat"] = ms
    stats = _member_stats(p, who_low, ms, who_name=who_name, cfg=cfg, people=people)
    if stats is not None:
        np["user_stats"] = stats
        np["idle_other_count"] = sum(1 for r in stats if r.get("other") and not (r.get("active") or r.get("gpus") or r.get("queued")))
    return np


def _current_scope(p: dict, pm: dict) -> dict[str, Any]:
    """保存后到下次采集前，旧快照不能继续显示已经退出的来源和顺位。"""
    pid = p["id"]
    if pid not in pm or "share_pools" not in p or _is_redacted_pool_stats(p):
        return p
    cfg = pm[pid]
    sources = CF.pool_share_scope(pid, pm)
    if (sources == p["share_pools"] and cfg.get("share_group") == p.get("share_group")
            and cfg.get("fair_epoch") == p.get("fair_epoch")
            and cfg.get("members") == p.get("members")
            and bool(cfg.get("admin_priority")) == bool(p.get("admin_priority"))
            and (cfg.get("member_weights") or {}) == (p.get("member_weights") or {})):
        return p
    out: dict[str, Any] = dict(p, share_group=cfg.get("share_group"), share_pools=sources, share_pool_count=len(sources),
               share_state="pending", contended=False, crank_n=0, admin_priority=bool(cfg.get("admin_priority")))
    if p.get("user_stats"):
        out["user_stats"] = [{k: v for k, v in r.items() if k not in ("puse", "local_puse", "crank", "used_pct", "deserved_pct", "cuse_sum")}
                             for r in p["user_stats"]]
    return out


def summary(snap_pool: dict | None, who: U.Ident, acc: U.Access | None = None,
            pool_map: dict[str, dict] | None = None, *, people=None, exclude_projs: set[str] | None = None) -> dict | None:
    """按查看者身份投影全局快照的 pool 字段（users.view 唯一实现，#212/#479/#550/#859/#1120/#1130）：
    - 管理员保留所有共有池的完整视图（主机水位、成员列表、权重分布、user_stats、共享队列统计与全量排队明细，返回浅拷贝不原地改原对象）；
    - 普通池成员只看同池各人用量与权重，排队行逐项脱敏，不返回成员账号列表与他人项目明细；
    - 非池成员返回 None（不可见池概况）。"""
    if not isinstance(snap_pool, dict):
        return None
    if who.role == "admin":
        if pool_map is None:
            pool_map = CF.pools()
        out = {k: v for k, v in snap_pool.items() if k not in ("_queue_counts", "unique_queued", "my_unique_queued")}
        raw_adm = snap_pool.get("pools")
        if isinstance(raw_adm, list):
            pools_adm = []
            accounts = U._read()["users"]
            for p in raw_adm:
                if not isinstance(p, dict):
                    continue
                cfg = pool_map.get(str(p.get("id") or ""), p)
                if not pool_visible(who, cfg):
                    continue
                p = _current_scope(p, pool_map)
                np = dict(p)
                np.pop("fair_epoch", None)
                np["admin_priority"] = bool(p.get("admin_priority"))
                if U.full_view(who):
                    np.update(U.management_fields(cfg.get("owner"), U.can_manage_pool(who, cfg)))
                if _is_redacted_pool_stats(np):
                    np.pop("my_stat", None)
                    np.pop("idle_other_count", None)
                    np.pop("user_stats", None)
                else:
                    us_obj = p.get("user_stats")
                    if isinstance(us_obj, list):
                        allowed = CF.weight_users(cfg, users_map=accounts)
                        rows = []
                        revoked = False
                        for r in us_obj:
                            if not isinstance(r, dict):
                                continue
                            if r.get("user") not in allowed and not (r.get("admin_priority") and r.get("user") == f'_{r.get("pk")}'):
                                revoked = True
                                # 退池前的快照仍有旧权重，只保留实际任务与占用。
                                if not any((r.get(k) or 0) > 0 for k in ("running", "gpus", "queued")):
                                    continue
                                r = {**r, "weight": 0}
                            rows.append({**r, "projects": {k: v for k, v in (r.get("projects") or {}).items()
                                                           if not exclude_projs or k not in exclude_projs}})
                        np["user_stats"] = rows
                        if revoked:
                            np["active_w"], np["total_w"] = _member_entitlements(np["user_stats"], p.get("gpus") or 0)
                            np["shares"] = pool_shares(cfg, users_map=accounts)
                            np["member_weights"] = CF.effective_weights(cfg, cfg.get("member_weights") or {}, users_map=accounts)
                            np["members"] = list(cfg.get("members") or ())
                q_obj = p.get("queue")
                if isinstance(q_obj, dict):
                    nq = dict(q_obj)
                    q_items = nq.get("items")
                    if isinstance(q_items, list):
                        nq["items"] = [U._enrich_waiting_row(w) for w in q_items if isinstance(w, dict)]
                    np["queue"] = nq
                pools_adm.append(np)
            out["pools"] = pools_adm
            out.update(_visible_count(snap_pool, pools_adm, U.admin_projects(who, accounts)))
        return out
    if snap_pool.get("error"):
        return None
    pm = CF.pools() if pool_map is None else pool_map
    allowed_ids = set(user_pools(who, pm))
    people = people or U._ProjectPeople({}, pm)
    if not allowed_ids:
        return None
    eff_acc = acc if acc is not None else U.access(who)
    own_projs = eff_acc.projects
    vis_hosts = eff_acc.hosts
    who_low = who.name.lower()
    who_name = who.name
    try:
        p_name, p_err = U.person_of(who.name)
        if p_name and not p_err:
            who_name = str(p_name)
    except Exception:  # noqa: BLE001 — 纯单测或未初始化用户库时安全回退账号名
        pass
    pools_out = []
    raw_pools = snap_pool.get("pools")
    for p in (raw_pools if isinstance(raw_pools, list) else ()):
        if not isinstance(p, dict) or p.get("id") not in allowed_ids:
            continue
        p = _current_scope(p, pm)
        np = {k: p[k] for k in _USER_POOL_KEYS if k in p}
        if "share_pools" in p:
            np["share_pools"] = [s for s in p["share_pools"] if s in allowed_ids]
        cfg = pm[p["id"]]
        np["admin_priority"] = bool(p.get("admin_priority"))
        visible = set(cfg.get("hosts") or ()) & vis_hosts
        if "hosts" in p:
            np["hosts"] = [h for h in p["hosts"] if h.get("id") in visible]
        np.update(member_stats_view(p, who_low, who_name, cfg, people))
        q_obj = p.get("queue")
        if isinstance(q_obj, dict):
            nq = {k: q_obj[k] for k in ("lists", "backlog", "queued_total", "joint_eligible", "joint_waiting", "items_total", "items_truncated") if k in q_obj}
            if isinstance(q_obj.get("aid"), dict):
                nq["aid"] = {k: v for k, v in q_obj["aid"].items() if k in ("n", "rows") and _fin(v)}
            if isinstance(q_obj.get("claims"), dict):
                nq["claims"] = {k: v for k, v in q_obj["claims"].items() if k in visible and _fin(v)}
            if isinstance(q_obj.get("items"), list):
                items = [w for w in q_obj["items"] if isinstance(w, dict)]
                nq["items"] = U._waiting_rows(items, own_projs, people, None, vis_hosts, allowed_ids, shared=p["id"])
            np["queue"] = nq
        pools_out.append(np)
    return {"pools": pools_out, **_visible_count(snap_pool, pools_out, own_projs, who_low=who_low)} if pools_out else None


# ---------- 算力池历史用量曲线（GET /api/pool/<id>/series.json，#1153） ----------
def _pool_series_window(now: float, range_key: str) -> tuple[int, int, int, float, int, list[int], list[float]]:
    """计算算力池历史曲线对齐的时间桶边界：(bucket_s, n_buckets, start_ts, now_cap, end_ts, ts_list, bucket_eff_s)。
    24h 按 10 分钟 144 桶，7d 按 1 小时 168 桶，30d 按 6 小时 120 桶；全程使用同一浮点 now_cap 做采样过滤、重叠切分与有效时长计算，仅对外输出取整 end_ts。"""
    bucket_s, n_buckets = POOL_SERIES_RANGES[range_key]
    floor_end = int(now // bucket_s) * bucket_s
    ceil_end = floor_end + bucket_s if (now - floor_end) >= 10.0 else floor_end
    start_ts = ceil_end - n_buckets * bucket_s
    now_cap = min(float(ceil_end), max(float(start_ts), float(now)))
    ts_list = [start_ts + i * bucket_s for i in range(n_buckets)]
    eff_s = [max(0.0, min(float(t0 + bucket_s), now_cap) - float(t0)) for t0 in ts_list]
    return bucket_s, n_buckets, start_ts, now_cap, int(round(now_cap)), ts_list, eff_s


def _host_series_meta(snap_host: dict | None) -> tuple[float | None, frozenset[int]]:
    """从快照主机条目提取 CPU 额定核数与 MPS 卡索引集合（MPS 卡不参与去保活 GPU 利用率均值，同 _pool_util_24h 口径）。"""
    st = (snap_host or {}).get("status")
    info = st.get("info") if isinstance(st, dict) else None
    if not isinstance(info, dict):
        return None, frozenset()
    cap_raw = _num_or_none(info.get("cpu_quota"))
    if cap_raw is None or cap_raw <= 0:
        cap_raw = _num_or_none(info.get("nproc"))
    cpu_cap = cap_raw if (cap_raw is not None and cap_raw > 0) else None
    mps_idxs: set[int] = set()
    for pos, g in enumerate(info.get("gpus") or ()):
        if isinstance(g, dict) and g.get("backend") == "mps":
            mps_idxs.add(pos)
    return cpu_cap, frozenset(mps_idxs)


class _HostBucket(NamedTuple):
    cards: int
    gpu: tuple[float, ...]
    vram: tuple[float, float] | None
    cpu: float | None
    cpu_cap: float | None
    mem: tuple[float, float] | None


def _host_bucket(brows: list[dict], mps_idxs: frozenset[int]) -> _HostBucket:
    cards = 0
    # GPU 去保活利用率（复用 series 中每卡第 4 项 gpu_busy.m10，与 overview.gpu_busy / _pool_util_24h 同口径）
    per_card_m10: dict[int, list[float]] = {}
    vram_u_list: list[float] = []
    vram_t_list: list[float] = []
    caps: list[float] = []
    cpu_list: list[float] = []
    mem_u_list: list[float] = []
    mem_t_list: list[float] = []
    for r in brows:
        gs = r.get("gpu")
        if isinstance(gs, list) and gs:
            cards = len(gs)
            ru, rt = 0.0, 0.0
            has_vt = False
            for pos, g in enumerate(gs):
                if not isinstance(g, (list, tuple)):
                    continue
                if len(g) >= 2:
                    gu, gt = _num_or_none(g[0]), _num_or_none(g[1])
                    if gu is not None and gt is not None and gt > 0:
                        ru += max(0.0, gu)
                        rt += gt
                        has_vt = True
                if pos not in mps_idxs and len(g) >= 4:
                    m10 = _num_or_none(g[3])
                    if m10 is not None:
                        per_card_m10.setdefault(pos, []).append(max(0.0, min(100.0, m10)))
            if has_vt and rt > 0:
                vram_u_list.append(ru)
                vram_t_list.append(rt)
        cv = _num_or_none(r.get("cpu"))
        if cv is not None and cv >= 0:
            cpu_list.append(cv)
            if (cap := _num_or_none(r.get("cpu_cap"))) and cap > 0:
                caps.append(cap)
        # 内存口径严格对齐单机曲线（r.anon ?? r.mem）
        mv = _num_or_none(r.get("anon"))
        if mv is None:
            mv = _num_or_none(r.get("mem"))
        ml = _num_or_none(r.get("lim"))
        if mv is not None and ml is not None and ml > 0:
            mem_u_list.append(max(0.0, mv))
            mem_t_list.append(ml)
    return _HostBucket(
        cards, tuple(sum(vals) / len(vals) for vals in per_card_m10.values()),
        (sum(vram_u_list) / len(vram_u_list) / 1024, sum(vram_t_list) / len(vram_t_list) / 1024) if vram_t_list else None,
        sum(cpu_list) / len(cpu_list) if cpu_list else None,
        sum(caps) / len(caps) if caps and len(caps) == len(cpu_list) else None,
        (sum(mem_u_list) / len(mem_u_list), sum(mem_t_list) / len(mem_t_list)) if mem_t_list else None,
    )


def _host_bucket_index(row: dict, start: int, step: int, n: int) -> int | None:
    t = _num_or_none(row.get("t")) if isinstance(row, dict) else None
    if t is None or not start <= t <= start + step * n:
        return None
    return min(n - 1, int((t - start) // step))


def _bucket_host_rows(rows: list[dict], start: int, step: int, n: int, mps: frozenset[int]
                      ) -> dict[int, _HostBucket | list[dict]]:
    """只留尾桶原始样本，每次按快照截止时刻重算。保持文件内桶首次出现顺序及末次采样卡数。"""
    groups: dict[int, list[dict]] = {}
    for row in rows:
        if (idx := _host_bucket_index(row, start, step, n)) is not None:
            groups.setdefault(idx, []).append(row)
    return {i: group if i == n - 1 else _host_bucket(group, mps) for i, group in groups.items()}


@lru_cache(maxsize=64)
def _read_pool_host_series(path: Path, sig: tuple, start: int, step: int, n: int, mps: frozenset[int]
                           ) -> dict[int, _HostBucket | list[dict]]:
    """文件签名、窗口或 MPS 卡位变化才重扫；快照回退不进缓存。"""
    if (step, n) == POOL_SERIES_RANGES["30d"]:
        # 月窗覆盖整份文件，顺读时每凑齐一桶就释放原始行。跨桶乱序时回退到完整分组。
        packed: dict[int, _HostBucket | list[dict]] = {}
        with closing(HS.iter_window(path.parent, path.name, start)) as rows:
            for idx, group in groupby(rows, lambda r: _host_bucket_index(r, start, step, n)):
                if idx is None:
                    continue
                if idx in packed:
                    break
                packed[idx] = list(group) if idx == n - 1 else _host_bucket(list(group), mps)
            else:
                return packed
    return _bucket_host_rows(HS.read_window(path.parent, path.name, start), start, step, n, mps)


def _aggregate_pool_metrics(
    host_ids: list[str],
    by_host: dict[str, dict],
    start_ts: int,
    now_cap: float,
    bucket_s: int,
    n_buckets: int,
    ts_list: list[int],
    *, scoped_rows: dict[str, list[dict]] | None = None,
) -> tuple[dict, dict, int, dict[str, int]]:
    """聚合池内成员主机 4 维实测历史曲线（先单机单桶平均、再跨机汇总，空桶用 None 断线不伪造 0）。"""
    # 按桶累计：每桶记录各主机聚合结果，避免不同主机采样密度差异造成加权偏斜
    gpu_card_vals: list[list[float]] = [[] for _ in range(n_buckets)]
    vram_used_sum: list[float] = [0.0] * n_buckets
    vram_tot_sum: list[float] = [0.0] * n_buckets
    vram_has: list[bool] = [False] * n_buckets
    cpu_used_sum: list[float] = [0.0] * n_buckets
    cpu_cap_sum: list[float] = [0.0] * n_buckets
    cpu_n: list[int] = [0] * n_buckets
    cpu_cap_n: list[int] = [0] * n_buckets
    mem_used_sum: list[float] = [0.0] * n_buckets
    mem_tot_sum: list[float] = [0.0] * n_buckets
    mem_has: list[bool] = [False] * n_buckets
    hosts_seen: list[set[str]] = [set() for _ in range(n_buckets)]
    sampled_cards: dict[str, int] = {}
    end_limit = min(float(start_ts + n_buckets * bucket_s), now_cap)
    # 截止点恰好落在完整窗口右端时归入末桶，其余整点均归入下一桶。
    visible = min(n_buckets, max(1, int((end_limit - start_ts) // bucket_s) + 1))
    sdir = state_dir() / "series"

    for hid in host_ids:
        snap_h = by_host.get(hid)
        cpu_cap, mps = _host_series_meta(snap_h)
        path = sdir / hid
        if scoped_rows is not None:
            groups = _bucket_host_rows(scoped_rows[hid], start_ts, bucket_s, visible, mps)
        elif sig := HS.series_signature(sdir, hid):
            groups = _read_pool_host_series(path, sig, start_ts, bucket_s, visible, mps)
        else:
            raw = (snap_h or {}).get("series")
            if not isinstance(raw, list):
                continue
            groups = _bucket_host_rows(raw, start_ts, bucket_s, visible, mps)
        for idx, group in groups.items():
            bucket = _host_bucket([r for r in group if r["t"] <= end_limit], mps) if isinstance(group, list) else group
            if bucket.cards:
                sampled_cards[hid] = bucket.cards
            gpu_card_vals[idx].extend(bucket.gpu)
            if bucket.vram:
                vram_used_sum[idx] += bucket.vram[0]
                vram_tot_sum[idx] += bucket.vram[1]
                vram_has[idx] = True
            if bucket.cpu is not None:
                cpu_used_sum[idx] += bucket.cpu
                cpu_n[idx] += 1
                if (capacity := bucket.cpu_cap or cpu_cap) is not None:
                    cpu_cap_sum[idx] += capacity
                    cpu_cap_n[idx] += 1
            if bucket.mem:
                mem_used_sum[idx] += bucket.mem[0]
                mem_tot_sum[idx] += bucket.mem[1]
                mem_has[idx] = True
            if bucket.gpu or bucket.vram or bucket.cpu is not None or bucket.mem:
                hosts_seen[idx].add(hid)

    gpu_arr: list[float | None] = []
    vram_pct: list[float | None] = []
    vram_used: list[float | None] = []
    vram_total: list[float | None] = []
    cpu_pct: list[float | None] = []
    cpu_used: list[float | None] = []
    cpu_total: list[float | None] = []
    mem_pct: list[float | None] = []
    mem_used: list[float | None] = []
    mem_total: list[float | None] = []
    hosts_n: list[int] = []
    covered = 0

    for i in range(n_buckets):
        hn = len(hosts_seen[i])
        hosts_n.append(hn)
        if hn > 0:
            covered += 1
        gvs = gpu_card_vals[i]
        gpu_arr.append(round(sum(gvs) / len(gvs), 1) if gvs else None)
        if vram_has[i] and vram_tot_sum[i] > 0:
            vu, vt = round(vram_used_sum[i], 1), round(vram_tot_sum[i], 1)
            vram_used.append(vu)
            vram_total.append(vt)
            vram_pct.append(round(min(100.0, 100.0 * vram_used_sum[i] / vram_tot_sum[i]), 1))
        else:
            vram_used.append(None)
            vram_total.append(None)
            vram_pct.append(None)
        if cpu_n[i] > 0:
            cu = round(cpu_used_sum[i], 1)
            cpu_used.append(cu)
            if cpu_cap_n[i] == cpu_n[i] and cpu_cap_sum[i] > 0:
                ct = round(cpu_cap_sum[i], 1)
                cpu_total.append(ct)
                cpu_pct.append(round(100.0 * cpu_used_sum[i] / cpu_cap_sum[i], 1))
            else:
                cpu_total.append(None)
                cpu_pct.append(None)
        else:
            cpu_used.append(None)
            cpu_total.append(None)
            cpu_pct.append(None)
        if mem_has[i] and mem_tot_sum[i] > 0:
            mu, mt = round(mem_used_sum[i], 1), round(mem_tot_sum[i], 1)
            mem_used.append(mu)
            mem_total.append(mt)
            mem_pct.append(round(min(100.0, 100.0 * mem_used_sum[i] / mem_tot_sum[i]), 1))
        else:
            mem_used.append(None)
            mem_total.append(None)
            mem_pct.append(None)

    def _avg_peak(vals: list[float | None]) -> tuple[float | None, float | None, int | None, int | None]:
        pts = [(i, v) for i, v in enumerate(vals) if v is not None]
        if not pts:
            return None, None, None, None
        avg_v = round(sum(v for _, v in pts) / len(pts), 1)
        pk_i, pk_v = max(pts, key=lambda x: x[1])
        return avg_v, pk_v, ts_list[pk_i], pk_i

    g_avg, g_pk, g_pk_ts, _ = _avg_peak(gpu_arr)
    v_avg, v_pk, v_pk_ts, v_pk_i = _avg_peak(vram_pct)
    c_u_avg, c_u_pk, c_u_pk_ts, c_u_pk_i = _avg_peak(cpu_used)
    c_p_avg, c_p_pk, c_p_pk_ts, c_p_pk_i = _avg_peak(cpu_pct)
    m_avg, m_pk, m_pk_ts, m_pk_i = _avg_peak(mem_pct)

    metrics = {
        "gpu": gpu_arr,
        "vram_pct": vram_pct,
        "vram_used": vram_used,
        "vram_total": vram_total,
        "cpu_pct": cpu_pct,
        "cpu_used": cpu_used,
        "cpu_total": cpu_total,
        "mem_pct": mem_pct,
        "mem_used": mem_used,
        "mem_total": mem_total,
        "hosts_n": hosts_n,
    }
    summary_obj = {
        "gpu": {"avg": g_avg, "peak": g_pk, "peak_ts": g_pk_ts},
        "vram": {
            "avg_pct": v_avg, "peak_pct": v_pk,
            "peak_used": vram_used[v_pk_i] if v_pk_i is not None else None,
            "peak_total": vram_total[v_pk_i] if v_pk_i is not None else None,
            "peak_ts": v_pk_ts,
        },
        "cpu": {
            "avg_used": c_u_avg, "avg_pct": c_p_avg,
            "peak_used": c_u_pk,
            "peak_used_ts": c_u_pk_ts,
            "peak_pct": c_p_pk,
            "peak_pct_ts": c_p_pk_ts,
            "peak_pct_used": cpu_used[c_p_pk_i] if c_p_pk_i is not None else None,
            "peak_ts": c_p_pk_ts if c_p_pk_ts is not None else c_u_pk_ts,
        },
        "mem": {
            "avg_pct": m_avg, "peak_pct": m_pk,
            "peak_used": mem_used[m_pk_i] if m_pk_i is not None else None,
            "peak_total": mem_total[m_pk_i] if m_pk_i is not None else None,
            "peak_ts": m_pk_ts,
        },
    }
    return metrics, summary_obj, covered, sampled_cards


def _overlap_add(arr: list[float], lo: float, hi: float, rate: float, start_ts: int, bucket_s: int) -> None:
    """将窗口内单段占用按重叠秒数切分，累计卡秒或核秒。"""
    for i in range(int((lo - start_ts) // bucket_s), math.ceil((hi - start_ts) / bucket_s)):
        b0 = start_ts + i * bucket_s
        arr[i] += rate * (min(hi, b0 + bucket_s) - max(lo, b0))


def _pool_host_gpu_meta(host: dict, fallback_count: int) -> tuple[dict[str, int], int]:
    """优先读当前物理卡，离线时依次取池摘要、窗口内最近的卡列表。"""
    info = (host.get("status") or {}).get("info") or {}
    gpus = info.get("gpus")
    if isinstance(gpus, list):
        return {g["uuid"]: g.get("i", i) for i, g in enumerate(gpus) if g.get("uuid")}, len(gpus)
    return {}, fallback_count


def _sweep_gpu_segments(segments: list[_GpuSegment], cap: int) -> Iterator[_GpuSegment]:
    """按事件切开重叠区间。同卡超额按基础占比分摊，缺卡号时复用同一扫描封顶整机。"""
    events = [(t, entering, i) for i, (lo, hi, _, _) in enumerate(segments)
              for t, entering in ((lo, True), (hi, False))]
    active: dict[int, tuple[str, float]] = {}
    prev = 0.0
    for t, entering, i in sorted(events):
        if t > prev and active:
            total = math.fsum(rate for _, rate in active.values())
            scale = cap / total if total > cap else 1.0
            if len(active) == 1:
                key, rate = next(iter(active.values()))
                yield prev, t, key, rate * scale
            else:
                by_key: dict[str, float] = {}
                for key, rate in active.values():
                    by_key[key] = by_key.get(key, 0.0) + rate * scale
                for key, rate in by_key.items():
                    yield prev, t, key, rate
        if entering:
            active[i] = segments[i][2], segments[i][3]
        else:
            del active[i]
        prev = t


def _host_gpu_segments(slots: dict[int | str | None, list[_GpuSegment]], cap: int) -> Iterator[_GpuSegment]:
    """卡槽明确时直接逐卡积分；整机占位或新旧卡号混用时再按主机容量分摊。"""
    mapped = (seg for slot, rows in slots.items() if slot is not None for seg in _sweep_gpu_segments(rows, 1))
    if None in slots or len(slots) > cap:
        yield from _sweep_gpu_segments([*mapped, *slots.get(None, [])], cap)
    else:
        yield from mapped


def _pack_usage_series(gpu_s: list[float], cpu_s: list[float], eff_s: list[float], gpu: list[float]) -> dict:
    """累计量用未舍入的积分，CPU 保留原有精度。"""
    return {
        "gpu_h": round(sum(gpu_s) / 3600.0, 2),
        "cpu_h": round(sum(cpu_s) / 3600.0, 2),
        "gpu": gpu,
        "cpu": [round(v / dt, 2) if dt else 0.0 for v, dt in zip(cpu_s, eff_s)],
    }


def _round_usage_buckets(buckets: dict[str, _UsageBucket], eff_s: list[float]) -> dict[str, list[float]]:
    """各展示项只参与一次分配，普通视角的他人合计再从分配结果相加。"""
    out = {k: [0.0] * len(eff_s) for k in buckets}
    for i, dt in enumerate(eff_s):
        if dt:
            raw = {k: gs[i] / dt for k, (_, gs, _) in buckets.items() if gs[i] > 0}
            for k, v in _alloc_rounded_gpus(raw, decimals=1).items():
                out[k][i] = v
    return out


def _aggregate_pool_usage(
    host_ids: list[str],
    by_host: dict[str, dict],
    start_ts: int,
    bucket_s: int,
    n_buckets: int,
    eff_s: list[float],
    now_cap: float,
    *,
    is_admin: bool,
    own_projs: set[str] | None,
    cfg: dict,
    counts: dict[str, int],
) -> dict:
    """按物理卡积分成员历史占用。任务过滤、去重、占核与缺失份额复用项目累计用量口径。"""
    buckets: dict[str, _UsageBucket] = {}
    from . import fleet as F
    try:
        fcfg = F.conf()
    except CF.ConfigError:
        fcfg = None
    users_map = U._read().get("users") or {}
    links = U.people_of(users_map)
    legacy_adm, legacy_p = _legacy_member(users_map, links, fcfg)
    resolve_member = _make_proj_member_resolver(
        users_map, links, fcfg,
        legacy_adm=legacy_adm if is_admin else None, legacy_p=legacy_p,
        split_legacy_subject=False, owner_cache={},
    )

    own_set = own_projs or set()

    meta = {hid: _pool_host_gpu_meta(by_host.get(hid) or {}, counts.get(hid, 0)) for hid in host_ids}
    segments: dict[str, dict[int | str | None, list[_GpuSegment]]] = {hid: {} for hid in host_ids}

    # 同一请求内每个项目只做一次成员可见性判定，不跨查看者复用。
    @lru_cache(maxsize=256)
    def member_label(proj: str) -> tuple[str, str] | None:
        info = resolve_member(proj)
        if info is None:
            return None
        ukey, disp, _, _ = info
        if not is_admin:
            if proj in own_set:
                ukey, disp = "", "我的"
            elif not cfg or not U._pool_member_account(ukey, cfg, users_map) or not links.get(U._key(users_map, ukey) or "", (None, None))[0]:
                ukey, disp = "*", "其余合并"
        return ukey, disp

    def add(hid: str, row: Mapping, tots: list[DB._TotalsRow], start: float, end: float, gpu_end: float) -> None:
        lo, hi = max(start, start_ts), min(end, now_cap)
        if not tots or hi <= lo:
            return
        label = member_label(tots[0][0])
        if label is None:
            return
        ukey, disp = label
        entry = buckets.get(ukey)
        if entry is None:
            entry = (disp, [0.0] * n_buckets, [0.0] * n_buckets)
            buckets[ukey] = entry
        wall_h = (end - start) / 3600
        cpu_h = sum(r[3] for r in tots)
        if cpu_h:
            _overlap_add(entry[2], lo, hi, cpu_h / wall_h, start_ts, bucket_s)
        hi = min(hi, gpu_end)
        gpu_h = sum(r[2] for r in tots)
        uuid_idx, cap = meta[hid]
        if hi <= lo or not gpu_h or not cap:
            return
        # 实计卡秒已扣让卡尾段，按截窗前的用卡区间均摊。旧行仍按完整墙钟折算。
        gpu_wall_h = (gpu_end - start) / 3600 if DB.measured_gpu_seconds(row) is not None else wall_h
        avg_cards = gpu_h / gpu_wall_h
        cards = _num_or_none(row.get("cards"))
        if cards is None or cards < 0:
            cards = avg_cards
        uuids = row.get("g") or row.get("gpus") or ()
        slots = set(row.get("gi") or (uuid_idx.get(u, u) for u in uuids))
        ngpu = max(row.get("ngpu") or 0, len(uuids), len(slots))
        # 整机独占的卡数可超过任务实际绑定的卡数；卡号不全时也按主机总量处理。
        if not slots or len(slots) < ngpu or row.get("excl") == "host" or (cards > len(slots) and cards >= cap):
            segments[hid].setdefault(None, []).append((lo, hi, ukey, avg_cards))
        else:
            rate = min(1.0, avg_cards / ngpu)
            for slot in slots:
                segments[hid].setdefault(slot, []).append((lo, hi, ukey, rate))

    if host_ids:
        for hid, row in DB.query_usage(hosts=host_ids, since_t=float(start_ts), order_by=None):
            s_val = _num_or_none(row.get("s") if row.get("s") is not None else row.get("t0"))
            t_val = _num_or_none(row.get("t") if row.get("t") is not None else row.get("t1"))
            if s_val is None and t_val is not None:
                min_v = _num_or_none(row.get("min"))
                if min_v is not None and min_v > 0.0:
                    s_val = t_val - min_v * 60.0
            if s_val is None or t_val is None or t_val <= s_val:
                continue
            tail = _num_or_none(row.get("v_tail")) or 0
            release = t_val - tail * 60
            gpu_end = release if tail > 0 and not row.get("v_back") and release > s_val else t_val
            add(hid, row, DB.usage_row_totals(row), s_val, t_val, gpu_end)

    entries = [by_host[hid] for hid in host_ids if hid in by_host]
    for hid, j, info_h, host_now, accel in DB.iter_active_running_jobs(entries, now_cap):
        end = min(host_now, now_cap)
        t0 = _num_or_none(j.get("t0"))
        if t0 is None or end <= t0:
            continue
        vrel = _num_or_none(j.get("vrel"))
        gpu_end = min(end, vrel) if vrel and vrel > t0 else end
        add(hid, j, DB.running_job_totals(j, info_h, end, accel=accel), t0, end, gpu_end)

    for hid, slots in segments.items():
        for lo, hi, key, rate in _host_gpu_segments(slots, meta[hid][1]):
            _overlap_add(buckets[key][1], lo, hi, rate, start_ts, bucket_s)
    return _usage_view(buckets, eff_s, is_admin)


def _usage_view(buckets: dict[str, _UsageBucket], eff_s: list[float], is_admin: bool) -> dict:
    """管理员合并长尾后分配，普通用户将已分配的实名成员与匿名余量汇总为 others。"""
    n_buckets = len(eff_s)
    if not is_admin:
        zero = [0.0] * n_buckets
        rounded = _round_usage_buckets(buckets, eff_s)
        _, my_g, my_c = buckets.pop("", ("我的", zero, zero))
        mine = _pack_usage_series(my_g, my_c, eff_s, rounded.pop("", zero))
        other_g = [math.fsum(col) for col in zip(*(v[1] for v in buckets.values()))] or zero
        other_c = [math.fsum(col) for col in zip(*(v[2] for v in buckets.values()))] or zero
        other_gpu = [round(math.fsum(col), 1) for col in zip(*rounded.values())] or zero
        members = [{"label": label, **_pack_usage_series(gs, cs, eff_s, rounded[k])}
                   for k, (label, gs, cs) in buckets.items() if k != "*" and (any(gs) or any(cs))]
        members.sort(key=lambda r: (-r["gpu_h"], -r["cpu_h"], r["label"]))
        return {"scope": "user", "mine": mine, "others": _pack_usage_series(other_g, other_c, eff_s, other_gpu),
                "members": members}

    # 管理员视角：按 GPU 累计为主序（再补 CPU Top），超多人归入「其余合并」
    active_items: list[tuple[str, str, list[float], list[float], float, float]] = []
    for ukey, (disp, gs_arr, cs_arr) in buckets.items():
        gh_tot = sum(gs_arr) / 3600.0
        ch_tot = sum(cs_arr) / 3600.0
        if gh_tot > 0 or ch_tot > 0:
            active_items.append((ukey, disp, gs_arr, cs_arr, gh_tot, ch_tot))
    active_items.sort(key=lambda x: (-x[4], -x[5], x[1], x[0]))
    top_gpu_keys = {x[0] for x in active_items[:POOL_SERIES_TOP_GPU]}
    by_cpu = sorted(active_items, key=lambda x: (-x[5], -x[4], x[1], x[0]))
    top_cpu_keys = {x[0] for x in by_cpu[:POOL_SERIES_TOP_CPU] if x[5] > 1e-6}
    keep_keys = top_gpu_keys | top_cpu_keys
    kept = [x for x in active_items if x[0] in keep_keys]
    rest = [x for x in active_items if x[0] not in keep_keys]
    shown = {k: buckets[k] for k, *_ in kept}
    if rest:
        oth_g = [sum(x[2][i] for x in rest) for i in range(n_buckets)]
        oth_c = [sum(x[3][i] for x in rest) for i in range(n_buckets)]
        shown["__others__"] = ("其余合并", oth_g, oth_c)
    rounded = _round_usage_buckets(shown, eff_s)
    members_out = [{"key": k, "label": label, **({"other": True} if k == "__others__" else {}),
                    **_pack_usage_series(gs, cs, eff_s, rounded[k])}
                   for k, (label, gs, cs) in shown.items()]
    return {"scope": "admin", "members": members_out}


def pool_series(
    pid: str,
    snap: dict | None,
    *,
    range_key: str = "24h",
    is_admin: bool = True,
    own_projs: set[str] | None = None,
    pcfg: dict | None = None,
) -> dict | None:
    """构建算力池按需历史用量曲线（GET /api/pool/<id>/series.json，唯一实现，#1153）：
    零新增采集，复用池成员主机曲线、store.query_usage 30 天任务明细与快照 running；
    普通用户视角保留 mine 和 others，同时只给同池其他成员的显示名及曲线。"""
    if not isinstance(snap, dict) or not pid or range_key not in POOL_SERIES_RANGES:
        return None
    snap_pools = (snap.get("pool") or {}).get("pools") if isinstance(snap.get("pool"), dict) else None
    sp = next((p for p in (snap_pools if isinstance(snap_pools, list) else ()) if isinstance(p, dict) and str(p.get("id") or "") == pid), None)
    if pcfg is None and sp is None:
        return None
    host_ids: list[str] = []
    seen_h: set[str] = set()
    if pcfg is not None:
        # 优先复用 config.pools() 已排除已归还主机的 active_hosts，确保配置态与快照态一致（P2-3）
        cfg_hosts = pcfg["active_hosts"] if "active_hosts" in pcfg else (pcfg.get("hosts") or ())
        for hid in cfg_hosts:
            hs = str(hid)
            if hs and hs not in seen_h:
                seen_h.add(hs)
                host_ids.append(hs)
    if sp is not None:
        returned_ids = {str(h.get("id")) for h in sp.get("hosts") or () if isinstance(h, dict) and h.get("returned")}
        if host_ids:
            host_ids = [hid for hid in host_ids if hid not in returned_ids]
        elif pcfg is None:
            for h in sp.get("hosts") or ():
                if isinstance(h, dict) and h.get("id") and not h.get("returned"):
                    hs = str(h["id"])
                    if hs not in seen_h:
                        seen_h.add(hs)
                        host_ids.append(hs)
    return resource_series(pid, snap, host_ids, range_key, is_admin, own_projs, pcfg or {}, sp)


def resource_series(pid: str, snap: dict, host_ids: list[str], range_key: str, is_admin: bool,
                    own_projs: set[str] | None, cfg: dict, sp: dict | None = None) -> dict:
    """仅聚合调用者已核准的主机。独立机不借用同名池的成员或卡数。"""
    by_host = {
        str(e["id"]): e
        for e in snap.get("hosts") or ()
        if isinstance(e, dict) and e.get("id") and CP.caps_of_entry(e).source != "ephemeral"
    }
    gen_val = _num_or_none(snap.get("generated"))
    now = gen_val if gen_val is not None else util.now()
    bucket_s, n_buckets, start_ts, now_cap, end_ts, ts_list, eff_s = _pool_series_window(now, range_key)
    metrics, summary_obj, covered, counts = _aggregate_pool_metrics(host_ids, by_host, start_ts, now_cap, bucket_s, n_buckets, ts_list)
    # 离线摘要的 0 可能只是缺少状态，此时保留实测卡数；明确的空卡列表由主机状态裁定。
    counts.update({h["id"]: h["gpus"] for h in (sp or {}).get("hosts") or () if isinstance(h, dict) and h.get("id") and h.get("gpus")})
    usage_obj = _aggregate_pool_usage(
        host_ids, by_host, start_ts, bucket_s, n_buckets, eff_s, now_cap,
        is_admin=is_admin, own_projs=own_projs, cfg=cfg, counts=counts,
    )
    return {
        "id": pid,
        "range": range_key,
        "generated": snap.get("generated"),
        "start": start_ts,
        "end": end_ts,
        "bucket_s": bucket_s,
        "ts": ts_list,
        "hosts_total": len(host_ids),
        "covered_buckets": covered,
        "metrics": metrics,
        "summary": summary_obj,
        "usage": usage_obj,
    }


def queue_text(p: dict) -> str:
    """池的共享队列一句话（#581、#671）：CLI（status_text）与页面池卡（overview_js 的 poolQueueText 同一说法）用。p 是 snap.pool.pools[] 的一项。"""
    q = (p or {}).get("queue") or {}
    bits = [f"共享清单 {q.get('lists') or 0} 条"]
    if q.get("claims"):
        bits.append("认领中 " + "、".join(f"{h} {n} 行" for h, n in sorted(q["claims"].items())))
    if q.get("aid"):
        bits.append(f"借来的卡 {q['aid']['n']} 台认领 {q['aid']['rows']} 行")
    if q.get("backlog"):
        bits.append(f"积压 {q['backlog']} 行")
    return "；".join(bits)


def status_text(pcfg: dict, snap: dict | None, *, own: bool = False, projects: set[str] | None = None, now: float | None = None) -> str:
    """`labmon worker status pool[:<id>]` 排版输出：池摘要、共享队列统计、各主机在线/空卡/负载、池里的共享清单、当前份额摘要。
    own=True 或传了 projects 时只列允许项目的清单（他人清单仅列聚合计数），主机负载用脱敏 other_load_text，绝不泄露他人项目名与路径。"""
    now = util.now() if now is None else now
    snap = snap or {}
    pid, phid = pcfg["id"], pcfg["host_id"]
    mode = "独占（仅经池入口提交）" if pcfg.get("exclusive", True) else "开放（允许直投单台）"
    lines = [f"算力池 {pcfg['label']}（{phid}，{mode}）：共 {len(pcfg['active_hosts'])} 台在用主机"]
    sp = next((p for p in (snap.get("pool") or {}).get("pools") or [] if p.get("id") == pid), None)
    if sp:
        lines.append("共享队列（池内各台逐行认领）：" + queue_text(sp))
    by_host = {e["id"]: e for e in snap.get("hosts") or [] if CP.caps_of_entry(e).source != "ephemeral"}
    for hid in pcfg["hosts"]:
        e = by_host.get(hid)
        if not e:
            lines.append(f"  主机 {hid}：未在用或已归还")
            continue
        if e.get("error"):
            lines.append(f"  主机 {hid}：连不上（{e['error']}）")
            continue
        if not e.get("worker_up"):
            lines.append(f"  主机 {hid}：worker 未运行")
            continue
        st = e.get("status") or {}
        gs = (st.get("info") or {}).get("gpus") or []
        free_g = _free_gpu_count(st)
        drain = "，drain 中" if _has_override(st, "drain", now) else ""
        ld = other_load(st, None)
        ld_txt = other_load_text(ld, now=now, show_until=True) or "空闲"
        lines.append(f"  主机 {hid}：在线，空 {free_g}/{len(gs)} 张卡{drain}；{ld_txt}")
    lists = [q for x in snap.get("regs") or [] if x.get("host") == phid for q in x.get("queues") or []
             if q.get("shared") and q.get("root") and q.get("jobs") and not q.get("empty") and not q.get("sleeping")]
    restrict = own or projects is not None
    mine = [q for q in lists if not restrict or q.get("project") in (projects or set())]
    other_n = len(lists) - len(mine)
    if mine:
        lines.append(f"共享清单（{len(mine)} 条）：")
        lines += [f"  {q.get('project')} {q['root']}/{q['jobs']}" for q in mine]
        if other_n:
            lines.append(f"  （另有 {other_n} 条他人清单）")
    else:
        lines.append(f"共享清单：{other_n} 条（他人）" if other_n else "共享清单：无")
    sc = snap.get("sched") or {}
    projs = sc.get("projects") or []
    if projs:
        if restrict:
            mine_p = [p for p in projs if p.get("id") in (projects or set())]
            if mine_p:
                bits = "；".join(f"{p['id']} 近期 {p.get('use', 0):.1f} 卡·时（占 {p.get('cards', 0):g} 卡）" for p in mine_p)
                lines.append(f"本人项目份额：{bits}")
        else:
            top = sorted(projs, key=lambda p: -(p.get("use") or 0))[:6]
            bits = "；".join(f"{p.get('person') or p['id']} {p.get('use', 0):.1f} 卡·时" for p in top)
            lines.append(f"近期份额（半衰期 {sc.get('half_life_h', 24):g}h）：{bits}")
    return "\n".join(lines) + "\n"
