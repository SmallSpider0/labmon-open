"""一次采集：按配置在各主机上跑探针，汇成统一快照（snapshot.json），再渲染成数据内联的静态页（index.html）。

输出目录（看板上登记的项目目录里的 out/，projects.out_dir；#161 起 monitor.toml 的 out_dir 不再生效）：
    index.html      数据内联、定时自刷新，浏览器直接打开文件即可
    snapshot.json   本次快照（结构见 docs/schema.md），供其它程序读取
    .labmon/        历史曲线、进度采样等内部状态

快照只含统一结构：hosts / lanes / jobs / groups / alerts / history。页面与告警只读快照，不认识具体项目。
新增队列类型：在 probe.py 写采集函数，在这里的 QUEUE_PARSERS 登记同名解析函数，返回统一的 lane 与 jobs。
"""
from __future__ import annotations

import functools
import gzip
import hashlib
import json
import math
import os
import re
import shlex
import statistics
import struct
import subprocess
import sys
import threading
import time
import zlib
from collections import OrderedDict
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping, NamedTuple, NotRequired, Sequence, TypedDict, cast, overload

from . import plan_view as PV
from . import agent as AG
from . import caps as CP
from . import disk as DK
from . import ephemeral as EP
from . import failures as F
from . import fleetops as FO
from . import i18n
from . import lan as L
from . import lease as LS
from . import link as LK
from . import pool as PO
from . import projects as PJ
from . import renew as R
from . import store as DB
from . import users as U
from . import util
from .caps import HostCaps, caps_of_entry, host_caps, supports
from .config import AUTO_GROUP_RE, GIB, POOL_LABEL, STALE_PAD_S, STALE_S, ConfigError, effective_group_color, effective_project_color, fleet_server_for_host, fmt_dur, fmt_time, home_key, host_pool, host_quiet_offline, hosts_file, is_shared_host, norm_host_short, parse_time, pick_color, pools, reg_key, sched, stale_limit, user_hosts, with_queues, worker_on
from .fleet import state_file as fleet_state_file, worker_fresh
from .health import LEASE_WARN_H, job_needs_gpu, lease_end, link_step, tmp_space_notice
from ._probe_sample import PROBE_TIMEOUT, host_sample as _host_sample
from .probe_source import standalone as standalone_source
from .probe import aggregate_lane_waiting, par_dead_dep_stall
from .state import _lock as _state_lock, cached_json, file_sig, last_probe_path as _last_probe_path, load_json, probe_cleared_map as _cleared_map, project_state_lock as _project_state_lock, save_json, snapshot, state_dir, valid_probe_ts as _valid_probe_ts, write_atomic
from .worker.measure import UNACCT_FIELDS
from .worker import pure as WP
from .worker.pure import JOB_LIMIT_CODES, job_policy, clean_dep_pairs, list_key, norm_path, override_hit, path_key, probe_hashes
from .worker.sched import dur_tier
from .worker.pure import JOINT_ERRORS, joint_spec, DEAD_DEPS, DOMAIN, IDLE_REG_S, OVER_FRAC, OVER_MIN_S, SKEW_MIN_SAMPLES, SKEW_PROJ_RATIO, WAIT_STATE_MAP, base_name, clamp_progress_eta, clean_eta_hi, clean_eta_reasons, consumes, crash_views, dep_keys, is_hold, job_hints, list_path, merge_eta_reasons, mixed_gpu_clamp_ok, overrun_left, same_list, shm_small_warn, wait_state, waiting_gpu_n  # noqa: F401 — 与 worker 共用唯一实现

if TYPE_CHECKING:
    class _AgentHost(CP.HostConfig, total=False):
        """采集时附加临时主机的生命周期字段。"""
        grace_until: float | None
        phase: str | None
        handover_until: float | None
        want_stop: bool

    class _Suspension(TypedDict):
        start: float | None
        s: float
        last: float | None
        t: float
        log_t: NotRequired[float]
        log_s: NotRequired[float]
        resume_t: NotRequired[float]

    class _ProgressSkew(TypedDict):
        n: int
        med_s: float | None
        max_s: float | None
        prog_n: int
        skew_n: int
        skew_confirmed: bool
        clean: bool
        med_end: float | None
        med_proj_r: float | None

    class _CpuFit(TypedDict):
        avg: float
        peak: float
        give: float
        sug: int
        room: NotRequired[dict]

    _CpuFits = dict[tuple[str, str, str], list[tuple[dict, _CpuFit, str, str]]]
    _RamFits = dict[tuple[str, str], list[tuple[dict, dict, str, str]]]


HERE = Path(__file__).resolve().parent
SCHEMA = 2
PROG_KEEP = 6 * 3600           # 运行中任务的进度采样保留时长
RECENT = 30 * 60               # 按最近这么久的进度估速度
NOPROG_MIN_S = 30 * 60         # 一直没有有效进度更新（PROGRESS k/N，k>0）的任务（超估时）要已用这么久才报 noprogress（几分钟的短任务不打进度也无妨）
NOPROG_OVER_MULT = 2.0         # noprogress 触发长静默阶梯升级的最低估时倍数（已用 >= 2 倍预计时长，或超出预计满 NOPROG_OVER_CAP_S，#339）
NOPROG_OVER_CAP_S = 2 * 3600   # 长估时任务触发 noprogress 静默阶梯升级的超额兜底（超出预计满 2 小时即满足严重超估时，#339）
SILENT_TIERS = ((3600, "1h"), (2 * 3600, "2h"), (4 * 3600, "4h"), (8 * 3600, "8h"))  # 长静默阶梯升级档位（noprogress 与 log_silent 共用，8h 封顶防刷屏，#339）
IDLE_GRACE_S = 5 * 60         # 保活与任务都不在要连续这么久才报空闲关机风险（避开任务之间、拉起保活前的空档）
# 告警给谁看（#142，维护者 11-10 定：很多告警是给实验会话的，不都在看板上显眼列）：
# user 要用户处理（只有用户能做，或机器出了要人看的事）；agent 只给实验会话（会话自己能处理）；both 两边都要（page 给用户写人话，msg 给会话写操作）
AUDIENCE = ("user", "agent", "both")
REG_GONE_S = 2 * STALE_S      # 登记“暂时看不到”不算没了（#614）：在用主机的登记取自它的 worker 状态，比共享盘上的登记文件最多晚 STALE_S，全局快照再晚至多一轮
REG_KEEP_S = 24 * 3600        # 从快照消失的登记，按上次见到的主机保留车道记忆的常规时限
SHARED_DEAD_GRACE_S = 120     # 共享队列联合登记同步、worker 升级/拉起或瞬时不可达的宽限（秒，#1265）：连续至少 2 轮且满此窗仍无在线 worker 才报 lock_dead


# ---------------- 探针 ----------------
def probe_spec(cfg: dict, host: dict) -> dict:
    explicit: dict[str, str] = {}
    target = [q for q in cfg["queues"] if (q["read_via"] or q["host"]) == host["id"]]
    if any(AG._is_wildcard_queue(q) for q in target):
        for q in cfg["queues"]:
            if not AG._is_wildcard_queue(q):
                path = list_path(q["root"], q["jobs"])
                explicit.setdefault(path_key(path), path)
    return {"mounts": [m["path"] for m in host["mounts"]],
            "checks": [{k: c[k] for k in ("id", "if", "cmd", "detail", "timeout") if k in c} for c in host["checks"]],
            # 本机的队列，以及已归还主机上由本机经共享盘代读的队列（readonly：只读文件，PID 属于别的机器，不查进程；已确认全跑完的带 done_sig 短路，#164）；
            # 算力池里的（pool，#78）同样代读，但清单是刚从别处搬回池里的：那边手上在跑的还在跑，current 里放行的主机不是这台的照 #95 按在跑算
            "queues": [{k: v for k, v in q.items() if k not in ("label", "host", "read_via", "reg", "reg_gen", "reg_t", "reg_live", "reg_sleeping", "reg_stop", "reg_shared", "reg_home", "done_sig", "done_act")}
                       | ({"sleep_skip": True} if q.get("reg") else {})
                       | ({"check_idle": True} if cfg.get("_check_idle") and (q.get("reg") or q["discover"]) else {})
                       | ({"readonly": True} if q["read_via"] else {})
                       | ({"done_sig": q["done_sig"], "done_act": q.get("done_act")} if q["read_via"] and q.get("done_sig") else {})
                       | ({"pool": True} if is_shared_host(q["host"]) else {})
                       for q in target],
            # 所有主机上显式登记的清单：共享盘上别的主机登记过的，自动发现时也要跳过
            "explicit_jobs": sorted(explicit.values()),
            # worker 的状态：它在管、空着等资源的队列没有锁，不算掉了，显示它说的等待原因；被临时指令挡住的按暂停算
            "worker_status": host["worker_home"] + f"/hosts/{host['id']}/status.json", "worker_stale": STALE_S,
            "host": host["id"]}                  # current 里放行的主机不是这台时探针不查 PID（清单刚搬来、那台还在跑，#95）


def _reg_rank_ts(q: dict) -> float:
    """登记条目的可比时刻（epoch 秒，#843）：优先取 added_t，缺失时解析 added（兼容带时区偏移与旧版 naive），无有效时刻为 0。"""
    at = q.get("added_t")
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        return float(at)
    ts = parse_time(q.get("added"))
    return float(ts) if ts is not None else 0.0


def reg_queues(cfg: dict, regs: list[dict] | None, mem: dict, t: float, slow: set[str] | frozenset[str] = frozenset(),
               removed: set[tuple[str, str, str]] | frozenset[tuple[str, str, str]] = frozenset()) -> tuple[list[dict], dict]:
    """项目的车道从哪来（#94）：monitor.toml 的 [[queues]] 加上本项目在各主机上的 worker 登记（全局快照的 regs，overview._regs 读的），返回 (队列, 新的 mem)。
    同一条清单（目录 + 清单）以登记为准：主机取登记所在的那台，id 与 label 沿用 monitor.toml 的；只在登记里有的成为新车道，
    id 是「目录末级名/清单」（撞了接目录的短哈希），排在 monitor.toml 的后面，按看板第一次见到的先后（同时见到的按清单路径）编号。
    同一清单登记在两台（#88）取在用的、再取登记晚的；主机清单里没有的主机（unlisted）、这轮没读到的（queues 为 None）不算。
    登记没了的再按上次见到的主机留 REG_KEEP_S，之后 monitor.toml 写了的回到它写的主机，没写的收起。
    登记“暂时看不到”不算没了（reg_live 仍为真，#614）：清单在搬（worker add 换主机或交给共享清单入口），目的地 worker 的状态还没跟上时
    regs 里哪儿都没有它：上次见到不满 REG_GONE_S，或同一共享域（config.home_key，独立主机各自一个）里有 worker 慢的主机（slow：工作台快照 worker_slow，它的登记取自旧状态）。
    通配符队列不动：登记过的清单进探针的 explicit_jobs，自动发现跳过它们。
    同一清单两台都登记时比的登记时刻各是那台容器的时钟（状态里的 added_t、登记文件的 added），差几分钟，只在两份登记相隔较久时分得准。
    只在登记里有的车道带 reg（跑完久了收起，_quiet）、reg_t（在用主机上的登记时刻）与 reg_live（这一轮登记还在，或暂时看不到）；monitor.toml 写的、登记改了主机的也带 reg_live；登记了的都带 reg_stop（登记的停法：
    算力池借过的主机还掉后，池的清单（pool._ours）看板搬回池里，别的照报 returned_unfinished）。
    mem：{清单路径: {id（只在登记里有的车道定下的 id，之后一直沿用）, host, root, jobs, first, seen, reg_t, reg_stop}}（项目状态目录的 reg_lanes.json，看板的时刻）。"""
    # 旧车道记忆保留了盘符和目录大小写，沿用原来的车道名与首次发现时间。
    mem = {path_key(k): v for k, v in mem.items()}
    found: dict = {}
    for x in regs or []:
        if x.get("state") == "unlisted" or x.get("queues") is None:
            continue
        for q in x["queues"]:
            if q.get("project") != cfg["id"] or not q.get("root") or not q.get("jobs"):
                continue
            # 新旧：先比在不在用，同档内按 epoch 数值（优先 added_t，回退解析 added）比较，避免跨时区字符串字典序错排（#843）
            act = x.get("state") == "active"
            k, rank = list_key(q["root"], q["jobs"]), (act, _reg_rank_ts(q))
            if k in found and x.get("home") and x.get("home") == found[k][4] and bool(q.get("joint")) != bool(found[k][3].get("joint")):
                if q.get("joint"):
                    found[k] = (rank, x["host"], x.get("state"), q, x.get("home"))
                continue
            if k not in found or rank > found[k][0]:
                found[k] = (rank, x["host"], x.get("state"), q, x.get("home"))
    new = {}
    for k, (_, hid, st, q, xhome) in found.items():
        om = mem.get(k) or {}
        # 代读缓存跟随登记代次。迁盘、换归属、恢复使用和重新登记都从完整采集开始。
        gen = _project_hash([hid, st, xhome, q.get("added"), q.get("added_t"), q.get("joint"),
                             q.get("shared"), q.get("stop"), q.get("sleeping"), q.get("generation")])
        if (not (q.get("added") or q.get("added_t") or q.get("generation"))
                or any(q.get(field) for field in ("running", "starting", "waiting", "queued"))):
            gen = None
        keep_done = gen and om.get("reg_gen") == gen and om.get("done_sig")
        new[k] = {"id": om.get("id"), "host": hid, "root": q["root"], "jobs": q["jobs"], "first": om.get("first", t), "seen": t,
                  "reg_gen": gen, "reg_t": q.get("added_t"), "reg_stop": q.get("stop"),
                  "reg_shared": q.get("shared"),
                  **({"joint": q["joint"]} if "joint" in q else {}),
                  **({"reg_home": xhome} if hid == DOMAIN else {}),   # 域每个 worker_home 一份（#671 B4）：config.with_queues 按它补域的合成主机
                  "sleeping": bool(q.get("sleeping")),
                  **({"done_sig": om["done_sig"], "done_act": om.get("done_act")} if keep_done else {})}
    from .queuectl import removed_reg_key
    active_homes = {x["host"]: x["home"] for x in regs or [] if x.get("state") == "active" and x.get("home") and not x.get("standalone")}
    static_paths = {list_key(q.get("root"), q.get("jobs")) for q in cfg["queues"] if not q["discover"]}
    for k, m in mem.items():
        if k in new:
            continue
        hid = m["host"]
        marker = removed_reg_key(hid, active_homes.get(hid), k)
        removed_home = marker[1] if hid in active_homes and (marker in removed or m.get("removed_home") == marker[1]) else None
        if (removed_home and k not in static_paths) or t - m.get("seen", 0) <= REG_KEEP_S:
            new[k] = {**m, "removed_home": removed_home}
            for field in ("done_sig", "done_act", "reg_gen"):
                new[k].pop(field, None)
    # 登记视图里一项按 config.reg_key 认（域每块盘一项）：同一个 host 的几项不互相顶
    unread = {reg_key(cast(str, x.get("host")), x.get("home")) for x in regs or [] if x.get("queues") is None}
    home = {reg_key(x["host"], x["home"]): home_key({"id": x["host"], "worker_home": x["home"], "standalone": bool(x.get("standalone"))})
            for x in regs or [] if x.get("host") and x.get("home")}
    lag = {home[h] for h in slow if h in home}           # 有 worker 慢的主机的共享域（home_key：独立主机各自一个）：那台的登记取自旧状态，这里看不全
    # 项目的域盘按本轮看到的登记定（pool.domain_reg_homes，一个项目的域只在一块盘上，#699）：换盘后留在 REG_KEEP_S 里的旧车道不决定合成域主机在哪块盘
    dom_now = PO.domain_reg_homes(cfg["id"], {"regs": regs}) if regs is not None else {}
    dom_home = next(iter(dom_now.values())) if len(dom_now) == 1 else None

    def live_of(k: str | None, m: dict) -> bool:
        """这一轮登记还在，或暂时看不到（全局快照缺 regs、那台没读到、刚不见不满 REG_GONE_S、同一共享域有 worker 慢的主机）。"""
        rk = reg_key(m["host"], m.get("reg_home"))
        return not m.get("removed_home") and (k in found or regs is None or rk in unread
                or t - (m.get("seen") or 0) < REG_GONE_S or home.get(rk) in lag)

    def rh(m: dict) -> dict:
        """车道带的 reg_home（只有域的车道带）：项目这一轮的域盘，没看到时沿用车道自己记的。"""
        h = (dom_home or m.get("reg_home")) if m["host"] == DOMAIN else None
        return {**({"reg_home": h} if h else {}), **({"joint": m["joint"]} if "joint" in m else {})}
    out, used = [], set()
    for q in cfg["queues"]:
        k = None if q["discover"] else list_key(q.get("root"), q.get("jobs"))
        used.add(k)
        out.append(dict(q, host=new[k]["host"], reg_stop=new[k].get("reg_stop"), reg_shared=new[k].get("reg_shared"), **rh(new[k]),
                        reg_live=live_of(k, new[k])) if k in new else q)
    extra = sorted((k for k in new if k not in used), key=lambda k: (new[k]["first"], k))
    # 车道 id 定下来就记在 mem 里一直沿用（撞名的那条先没了，后一条也不改名：进度采样、挂起累计按 车道/任务 记）
    ids = {q["id"] for q in cfg["queues"]} | {new[k]["id"] for k in extra if new[k].get("id")}
    for k in extra:
        m = new[k]
        if not m.get("id") or m["id"] in {q["id"] for q in cfg["queues"]}:
            lid = os.path.basename(norm_path(m["root"])) + "/" + norm_path(m["jobs"])
            if lid in ids:
                lid += "@" + hashlib.sha1(path_key(m["root"]).encode()).hexdigest()[:6]
            ids.add(lid)
            new[k] = m = dict(m, id=lid)
        # reg：只在登记里有的车道，收起由 _quiet 判；reg_live：这一轮登记还在（确认撤登记或登记消失满 REG_GONE_S 为 False，收起见 _quiet，#164、#431、#463；
        # 暂时看不到的不误标为已摘，live_of）；reg_sleeping：worker 已将该登记转休眠
        live = live_of(k, m)
        out.append({"id": m["id"], "host": m["host"], "root": m["root"], "jobs": m["jobs"], "reg": True, "reg_gen": m.get("reg_gen"), "reg_t": m.get("reg_t"), "reg_live": live,
                    "reg_sleeping": bool(m.get("sleeping")) if k in found else False, "reg_stop": m.get("reg_stop"), "reg_shared": m.get("reg_shared"), **rh(m),
                    **({"done_sig": m["done_sig"], "done_act": m.get("done_act")} if m.get("done_sig") else {})})
    return out, new


def reg_sig(regs: list[dict] | None) -> dict[str, frozenset[tuple[str, str]]]:
    """各项目的登记此刻在哪（全局快照的 regs，reg_queues 认的那几项）：{项目: {(主机, 清单路径)}}。看板每轮全局采集后比上一轮，
    变了的项目（搬了、登记了、撤了，含算力池放到某台，#78）当场叫醒它的采集线程（serve.Overview.once），车道不用再等一个项目采集间隔才跟过去。"""
    out: dict = {}
    for x in regs or []:
        if x.get("state") == "unlisted" or x.get("queues") is None:
            continue
        for q in x["queues"]:
            if q.get("project") and q.get("root") and q.get("jobs"):
                out.setdefault(q["project"], set()).add((x["host"], list_key(q["root"], q["jobs"])))
    return {k: frozenset(v) for k, v in out.items()}


def lanes_cfg(cfg: dict, glob_snap: dict, sd: Path, t: float, save: bool = True, apply_scope: bool = True) -> dict:
    """这一轮采集用的配置：按全局快照的登记拼好车道（reg_queues），并统一按项目级可用算力范围（projects.compute_scope，#417）收口主机列表（config.with_queues）。
    sd：项目状态目录（.labmon/，reg_lanes.json 在这里）；save=False 只看不记（labmon check）；apply_scope=False 保留 monitor.toml 原写主机供 labmon check 校验权限。"""
    f = sd / "reg_lanes.json"
    from .queuectl import removed_regs
    regs = glob_snap.get("regs")
    filtered, removed = removed_regs(regs or [], t, grace=REG_GONE_S)
    with _state_lock(f):
        slow = {str(e["id"]) for e in glob_snap.get("hosts") or [] if e.get("id") and e.get("worker_slow")}
        old = load_json(f, {}) or {}
        qs, mem = reg_queues(cfg, filtered if regs is not None else None, old, t, slow, removed)
        if save and (mem != old or not f.exists()):
            save_json(f, mem)
    scope_hosts: list[str] | None = None
    running_hosts: set[str] | None = None
    pid = cfg.get("id")
    if apply_scope and pid and (PJ.compute(pid) is not None or user_hosts()):
        sc = PJ.compute_scope(pid)
        scope_hosts = list(dict.fromkeys([*sc["static_hosts"], *sc["pool_hosts"], *sc["borrowed_hosts"]]))
        # 登记已搬走但原主机上仍有本项目在跑的跨机任务时，将其纳入候选探测列表，交由 _prune_out_of_scope_hosts 按实际状态裁剪
        running_hosts = {
            str(e["id"]) for e in (glob_snap.get("hosts") or [])
            if e.get("id") and any(j.get("project") == pid for j in (e.get("status") or {}).get("running") or [])
        }
    result = with_queues(cfg, qs, scope_hosts=scope_hosts, extra_hosts=running_hosts, snap=glob_snap)
    if not any(q.get("reg") and q.get("read_via") for q in result["queues"]):
        return result
    busy = {list_key(j["root"], j.get("queue") or j["jobs"]) for e in glob_snap.get("hosts") or []
            for kind in ("running", "waiting", "starting") for j in (e.get("status") or {}).get(kind) or []
            if isinstance(j, dict) and j.get("root") and (j.get("queue") or j.get("jobs"))}
    for q in result["queues"]:
        if not q.get("reg") or not q.get("read_via"):
            continue
        if list_key(q["root"], q["jobs"]) in busy:
            q["reg_gen"] = None
        sig = q.get("done_sig")
        if sig and (not q.get("reg_gen") or sig.get("gen") != q["reg_gen"]
                    or sig.get("reader") != q["read_via"] or sig.get("hide") != q["hide_done_hours"]):
            q.pop("done_sig")
            q.pop("done_act", None)
    return result


def run_probe(cfg: dict, host: dict) -> tuple[dict | None, str | None]:
    spec = probe_spec(cfg, host)
    if "_sample_epoch" not in host:
        return _run_probe(host, spec)
    slot = _host_sample(state_dir(), host["id"])
    tag = (host["_sample_epoch"], host["ssh"], host.get("port"), host.get("worker_home"),
           host.get("owner"), host.get("ssh_key"), host.get("known_hosts"), host.get("python"), host.get("python_local"), tuple(spec["mounts"]))
    return slot.probe(tag, cfg["id"], spec, lambda request: _run_probe(host, request), host.get("_sample_stop"), L.SSH_BUSY)


def _run_probe(host: dict, spec: dict) -> tuple[dict | None, str | None]:
    # 首行是 JSON 字符串，余下字节交给同一个 --stdin 入口。按行分隔兼容 Windows 换行。
    bootstrap = "import json,sys;exec(json.loads(sys.stdin.buffer.readline()))"
    payload = json.dumps(standalone_source("probe.py"), ensure_ascii=False) + "\n" + json.dumps(spec, ensure_ascii=False, separators=(",", ":"))
    if host["ssh"]:
        try:
            cmd = L.host_ssh_argv(host) + [f"{host['python']} -c {shlex.quote(bootstrap)} --stdin"]
        except ConfigError as e:
            return None, str(e)
    else:
        cmd = [host.get("python_local") or sys.executable, "-c", bootstrap, "--stdin"]
    try:
        if host["ssh"]:
            r = L.ssh_run(
                cmd, retry_mux=True, background=True, input=payload,
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=PROBE_TIMEOUT)
        else:
            r = subprocess.run(
                cmd, input=payload, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=PROBE_TIMEOUT)
    except L.SshBusyError:
        return None, L.SSH_BUSY
    except subprocess.TimeoutExpired:
        return None, "探针超时"
    except OSError as e:
        return None, str(e)
    if r.returncode != 0:
        return None, (r.stderr.strip().splitlines() or [f"退出码 {r.returncode}"])[-1][:200]
    try:
        return json.loads(r.stdout.strip().splitlines()[-1]), None
    except (ValueError, IndexError):
        return None, "探针输出不是 JSON：" + r.stdout[-200:]


# ---------------- 队列解析（每种类型一个函数）----------------
_QLOG_LINE_RE = re.compile(r"(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[Zz]|[+-]\d\d:?\d\d)?) (开始|完成|失败) (\S+?)(?:（|\s|$)")


def _parse_queue_log(lines: list[str], tz_offset: int | float | None = None) -> dict:
    jobs: dict = {}
    for l in lines:
        m = _QLOG_LINE_RE.match(l)
        if not m:
            continue
        t = parse_time(m.group(1), tz_offset=tz_offset)
        if t is None:
            continue
        j = jobs.setdefault(m.group(3), {})
        if m.group(2) == "开始":
            j.update(start=t, end=None, rc=None)
        else:
            rc = re.search(r"退出码 (\d+)", l)
            j.update(end=t, rc=int(rc.group(1)) if rc else None)
    return jobs


def _dep_pending(lane: dict, jobs: Sequence[Mapping[str, Any]]) -> None:
    """按清单行名核对等待表，排除重复行和待核验行。共享车道合并后再核一次。"""
    bad = lane.get("bad")
    if not bad:
        lane.pop("dep_pending", None)
        return
    names = {j["id"] for j in jobs if j["status"] == "queued" and not j.get("verify")}
    lane["dep_pending"] = len(names)
    if names.difference(bad):
        lane["active_wait"] = True


def parse_gpu_queue(raw: dict, t: float, *, tz_offset: int | float | None = None) -> tuple[dict, list[dict]]:
    eff_tz = tz_offset if tz_offset is not None else raw.get("tz_offset")
    log = _parse_queue_log(raw.get("log_tail", []), tz_offset=eff_tz)
    marks = raw.get("marks", {})
    curs = {c["name"]: c for c in raw.get("current") or [] if c.get("alive")}   # 在跑的（并行清单有几个，#147）
    wk = raw.get("worker") or {}
    durs, plan = wk.get("dur") or {}, wk.get("plan") or {}   # worker 的 duration 算的预计时长、推演出的预计开始与结束（不归 worker 管的队列没有）
    jobs = []
    for j in raw.get("jobs", []):
        name = j["name"]
        lj = log.get(name, {})
        cmd = j.get("cmd")
        h = job_hints(cmd) if cmd is not None else None
        ngpu = j.get("ngpu")
        if ngpu is None and h is not None:
            ngpu = h["ngpu"]
        row = {"id": name, "est_min": j.get("est_min"), "dur": durs.get(name), "plan": plan.get(name), "ngpu": ngpu}
        if tag := j.get("tag") or (h and h["tag"]):
            row["_est_tag"] = tag
        if aid := DB.row_attempt_id(j) or DB.row_attempt_id(curs.get(name, {})):
            row["attempt_id"] = aid
        if h and (h["deps"] or h["deps_any"]):
            row["_raw_deps"] = {"deps": h["deps"], "deps_any": h["deps_any"]}
        if f"{name}.done" in marks or f"{name}.failed" in marks:
            row["status"] = "done" if f"{name}.done" in marks else "failed"
            if row["status"] == "failed":
                row["failure_mtime"] = F.marker_time(raw, name)
            row["end_ts"] = lj.get("end") or marks.get(f"{name}.done") or marks.get(f"{name}.failed")
            row["start_ts"] = lj.get("start") if lj.get("start") and lj["start"] <= row["end_ts"] else None
            if row["status"] == "failed" and lj.get("rc") in (130, 137, 143):
                row["killed"] = lj["rc"]                 # 被信号终止（Ctrl-C / kill -9 / kill），不是程序自己出错
        elif name in curs:
            cur = curs[name]
            row["status"] = "running"
            if cur.get("pool"):
                row.update(exec_pool=cur["pool"], generation=cur.get("generation"))
            row["where"] = cur.get("host")               # current 里放行的主机（#95），_lane 定画到哪台
            # 运行中任务优先采用探针远端算好的可靠 epoch cur["t0"]，避免旧版 naive log_tail 跨时区错偏覆盖（#843）
            row["start_ts"] = cur.get("t0") or lj.get("start") or t
            m = re.search(r"(\d+)/(\d+)", cur.get("progress_line") or "")
            if m and int(m.group(2)) > 0:
                row["progress"] = [int(m.group(1)), int(m.group(2))]
            row["last_line"] = cur.get("last_line")
            row["log_mtime"] = cur.get("log_mtime")
            raw_ph = cur.get("phase")
            if isinstance(raw_ph, str):
                try:
                    norm_ph = EP.normalize_phase(raw_ph)
                except EP.EphemeralError:
                    norm_ph = None
                if norm_ph and norm_ph != "grace":
                    row["phase"] = norm_ph
            if cur.get("stopped"):
                row["suspended"] = True                  # 任务进程被 SIGSTOP 挂起（kill -CONT 恢复）
        else:
            row["status"] = "queued"
            if f"{name}.verify" in marks:              # 算力池共享队列里退出结果未知、等项目方核对后重试的行（#581）：还会跑，但不排、没有预计时刻
                row["verify"] = True
        jobs.append(row)
    lane = {"alive": bool(raw.get("lock_alive")), "pid": raw.get("lock_pid"), "state_dir": raw.get("state_dir"), "logs_dir": raw.get("logs_dir"),
            "paused": raw.get("paused") if not raw.get("lock_alive") else None,
            "managed": raw.get("worker") is not None, "waiting": wk.get("wait"), "held": wk.get("held"), "held_t": wk.get("held_t"), "dep": wk.get("dep"), "head": wk.get("head"), "bad": wk.get("bad") or {}, "stuck": wk.get("stuck"),
            **({"win_deadlock": True} if wk.get("win_deadlock") else {}),
            "cpu_wait": wk.get("cpu"),      # 队首一直因 CPU 被挡满 10 分钟（worker 定）后已挡的秒数
            **({"per_host": wk["per_host"]} if "per_host" in wk else {}),
            "par": wk.get("par") or 1, "running_n": sum(j["status"] == "running" for j in jobs)}   # 清单声明的并行数与此刻在跑几行（#147）
    _dep_pending(lane, jobs)
    # PID 尚未确认或收尾还没清 current 的共享认领也占格。
    if any(c.get("attempt") for c in raw.get("current") or ()):
        lane["claimed"] = True
    if wk.get("cycles"):
        lane["cycles"] = wk["cycles"]
    if wk.get("active_wait") and wk.get("dep") in DEAD_DEPS:
        lane["active_wait"] = True
    ers = None if lane["paused"] else clean_eta_reasons(wk.get("eta_reasons"))
    if ers:
        lane["eta_reasons"] = ers
    eh = None if lane["paused"] else clean_eta_hi(wk.get("eta_hi"))
    if eh is not None:
        lane["eta_hi"] = eh
    return lane, jobs


def parse_ephemeral_queue(raw: dict, t: float, *, tz_offset: int | float | None = None) -> tuple[dict, list[dict]]:
    """解析推模式临时主机上报的任务列表（ephemeral.as_probe，#213、#576、#740）。"""
    online = bool(raw.get("online"))
    phase = raw.get("phase") if online else None
    jobs = []
    for j in raw.get("jobs") or []:
        row: dict = {
            **({"attempt_id": j["attempt_id"]} if DB.row_attempt_id(j) else {}),
            "id": j["id"], "status": j["status"], "est_min": j.get("est_min"),
            "dur": None, "plan": None,
            "start_ts": j.get("start_ts"), "end_ts": j.get("end_ts"),
            "last_line": j.get("last_line"), "log_mtime": j.get("log_mtime"),
        }
        if j.get("no_gpu"):
            row["ngpu"] = 0
            row["no_gpu"] = True
        elif j.get("gpus"):
            row["ngpu"] = len(j["gpus"])
        if j["status"] == "running" and phase:
            row["phase"] = EP.job_phase(j, phase)
        if j.get("progress"):
            row["progress"] = j["progress"]
            if j.get("progress_backfilled"):
                row["progress_backfilled"] = True
        if j.get("artifact_dir"):
            row["artifact_dir"] = j["artifact_dir"]
        if j.get("fail_reason"):
            row["fail_reason"] = j["fail_reason"]
        if j["status"] == "failed" and j.get("rc") in (130, 137, 143):
            row["killed"] = j["rc"]
        jobs.append(row)
    lane = {
        "alive": online, "pid": None, "state_dir": None, "logs_dir": None,
        "paused": None, "managed": True, "waiting": None, "held": None, "held_t": None,
        "dep": None, "head": None, "bad": {}, "stuck": None, "cpu_wait": None,
        "par": 1, "running_n": sum(j["status"] == "running" for j in jobs),
        "ephemeral": True, "instance_id": raw.get("instance_id"),
        "phase": phase,
    }
    return lane, jobs


QUEUE_PARSERS = {"gpu_queue": parse_gpu_queue, "ephemeral": parse_ephemeral_queue}


# ---------------- 主体 ----------------
def _group_of(name: str, groups: list[dict], auto: bool = False) -> str | None:
    for g in groups:
        if ("prefix" in g and name.startswith(g["prefix"])) or ("match" in g and re.search(g["match"], name)):
            return g["id"]
    if auto:
        m = AUTO_GROUP_RE.match(name)
        if m:
            return m.group(0)                       # 自动分组的 id 即前缀本身（如 x5_），不会与配置里的 id 撞
    return None


def _last_act(q: dict, raw: dict) -> float:
    """车道最后一次活动（日志、锁、完成标记；没有为 0，0 任务未启动清单不取登记时刻，避免误触 no_work:）：收起判定与“暂时没实验”起点同一口径。"""
    return float(raw.get("activity") or max((raw.get("marks") or {}).values(), default=0) or 0)


def _sleeping_of(q: dict, raw: dict | None) -> bool:
    """这条队列此刻是不是已休眠（#164）：在用主机有探针现场结果时只认现场（raw.sleeping / raw.worker.sleeping），
    不因 worker 状态过期（raw.worker 为 None）误回退旧快照的 reg_sleeping；共享清单入口下的（池与域的共享队列）只看 raw.sleeping；其余才退回 reg_sleeping。"""
    if is_shared_host(q.get("host")):
        return bool(raw.get("sleeping")) if raw is not None else bool(q.get("reg_sleeping"))
    if raw is not None:
        return bool(raw.get("sleeping") or (raw.get("worker") or {}).get("sleeping"))
    return bool(q.get("reg_sleeping"))


def _quiet(q: dict, raw: dict | None, returned: bool, t: float, *, stale: bool = False) -> bool:
    """不是 monitor.toml 写明的车道（只在登记里有的、通配符自动发现的）收不收起（#117、#164、#431、#463）：
    - 这一轮没有这条清单的数据（刚登记、探针还没读到）：不收；
    - 探针已确认休眠短路（raw.sleeping）或只读历史队列确认全跑完短路（readonly_done）：立即收起；
    - 已摘登记且仅有失联缓存：立即收起；
    - 队列进程还在跑（已归还无代读除外）：不收；
    - 清单里还有在跑的任务：不收；
    - 已摘登记（reg_live 为 False）且无锁、无在跑任务（即便磁盘残留废弃清单仍有 queued/failed 行或目录已删导致 jobs_err）：立即收起；
    - 清单里还有排队的任务（现场读到的待办优先于任何旧休眠标记）：不收；
    - 其余情况下若已休眠（含算力池休眠）：立即收起；
    - 探针正文读取失败（jobs_err）：对在管清单与自动发现队列不误判为空清单或已跑完而收起；
    - 0 个任务的空清单：不出车道，立即收起；
    - 已归还主机上没有未完成也没有失败任务：立即收起；
    - 其余（在用主机上登记还在、有任务的，或有失败任务的，或自动发现的）：最后一次活动早于 hide_done_hours 的收起。"""
    if raw is None:
        return False
    removed = q.get("reg") and not q.get("reg_live", True)
    if raw.get("sleeping") or raw.get("readonly_done") or (removed and stale):
        return True
    if raw.get("lock_alive") and not (returned and not q.get("read_via")):
        return False
    jobs = QUEUE_PARSERS[q["type"]](raw, t)[1]
    if any(j["status"] == "running" for j in jobs):
        return False
    if removed:
        return True
    if any(j["status"] == "queued" for j in jobs):
        return False
    if _sleeping_of(q, raw):
        return True
    if raw.get("jobs_err"):
        return False
    if "jobs" in raw and not jobs:
        return True
    if returned and "jobs" in raw and not any(j["status"] == "failed" for j in jobs):
        return True
    act = _last_act(q, raw)
    return not act or t - act > q["hide_done_hours"] * 3600


def _is_done_lane(q: dict, raw: dict | None, returned: bool, t: float) -> bool:
    """不是 monitor.toml 写明的车道是否已全成功跑完（无在跑、排队、失败，锁不在）：不占“车道 N”编号并在项目页折起（#164）。"""
    if not (q.get("reg") or q.get("discover")) or raw is None:
        return False
    if raw.get("lock_alive") and not (returned and not q.get("read_via")):
        return False
    jobs = QUEUE_PARSERS[q["type"]](raw, t)[1]
    return bool(jobs) and all(j["status"] == "done" for j in jobs)


def _lane_specs(cfg: dict, raw_by_host: dict, t: float, *, stale_hosts: set[str] | frozenset[str] = frozenset()) -> tuple[list[dict], float, list[dict]]:
    """配置里的队列 → 车道规格、收起的车道里最晚的一次活动（_no_work 用；没有收起的为 0）、收起的只在登记里有的车道 [{host, root, queue, last, sleeping}]
    （快照的 quiet：项目「管理」抽屉逐条清单里不列这些，#121、#164；last 是最后一次活动，没有为 0；sleeping：worker 已转休眠）。
    通配符队列按探针发现的清单展开；展开出的与只在登记里有的车道按 _quiet 收起，monitor.toml 写明的一直显示。
    车道是一台主机上的一条队列（一次一行；清单写了 `# labmon: par=N` 的同时跑至多 N 行，#147），不绑定实验（跑什么看任务归的计划项）。车道名在这里定：
    同一台主机上照配置顺序叫“车道 1”“车道 2”，写了 label（用途）的接在后面；收起的不占号，24 小时内全成功跑完的登记/自动发现车道标 done_lane 也不占号（叫“已跑完”）。页面、告警都用它。"""
    returned = {h["id"]: h["returned"] for h in cfg["hosts"]}
    out, last, hid = [], 0.0, []

    def keep(q: dict, raw: dict | None) -> None:
        nonlocal last
        ret = bool(returned[q["host"]])
        is_stale = (q.get("read_via") or q["host"]) in stale_hosts
        if _quiet(q, raw, ret, t, stale=is_stale):
            act = _last_act(q, raw) if raw else 0.0
            # 失联主机的旧缓存收起记录不计入 no_work 活动起点，防止离线回退触发虚假完工（#1505）
            if not (is_stale and not ret):
                last = max(last, act)
            if q.get("reg"):
                hid.append({"host": q["host"], "root": q["root"], "queue": q["jobs"], "last": round(act),
                            "sleeping": _sleeping_of(q, raw), **({"joint": q["joint"]["id"]} if q.get("joint") else {})})
        else:
            out.append((q, _is_done_lane(q, raw, ret, t)))
    for q in cfg["queues"]:
        found = ((raw_by_host.get(q.get("read_via") or q["host"]) or {}).get("queues") or {})
        if q.get("reg"):
            keep(q, found.get(q["id"]))
        elif not q["discover"]:
            out.append((q, False))
        else:
            for qid in sorted(k for k in found if k.startswith(q["id"] + ":")):
                keep(dict(q, id=qid), found[qid])
    n: dict = {}
    res = []
    for q, done_lane in out:
        if done_lane:
            res.append(dict(q, name="已跑完" + (f" {q['label']}" if q.get("label") else ""), done_lane=True))
        else:
            n[q["host"]] = n.get(q["host"], 0) + 1
            res.append(dict(q, name=f"车道 {n[q['host']]}" + (f" {q['label']}" if q.get("label") else "")))
    return res, last, hid


def _sync_returned_done(cfg: dict, raw_by_host: dict, sd: Path, t: float) -> None:
    """只缓存代读登记里已经收起、非空且全成功的队列。活跃池沿用原有收起时限。"""
    f = sd / "reg_lanes.json"
    if not f.exists():
        return
    returned = {h["id"]: bool(h["returned"]) for h in cfg["hosts"]}
    with _state_lock(f):
        if not f.exists():
            return
        mem = load_json(f, {}) or {}
        changed = False
        for q in cfg["queues"]:
            if not (q.get("reg") and q.get("read_via") and not q.get("discover")):
                continue
            k = list_key(q.get("root"), q.get("jobs"))
            m = mem.get(k)
            if not isinstance(m, dict) or m.get("host") != q["host"] or (q.get("reg_gen") and m.get("reg_gen") != q["reg_gen"]):
                continue
            raw = ((raw_by_host.get(q["read_via"]) or {}).get("queues") or {}).get(q["id"]) or {}
            if raw.get("readonly_done") and q.get("done_sig"):
                continue
            ret = returned.get(q["host"], False)
            sig = raw.get("done_sig")
            if (sig and q.get("reg_gen") and not raw.get("jobs_err") and not raw.get("current") and not raw.get("worker")
                    and not raw.get("lock_pid") and not raw.get("failures")
                    and not any(name.endswith((".failed", ".verify")) for name in raw.get("marks") or {})
                    and _is_done_lane(q, raw, ret, t) and _quiet(q, raw, ret, t)):
                sig = dict(sig, reader=q["read_via"], hide=q["hide_done_hours"], gen=q["reg_gen"])
                act = round(_last_act(q, raw))
                if m.get("done_sig") != sig or m.get("done_act") != act:
                    mem[k] = dict(m, done_sig=sig, done_act=act)
                    changed = True
            elif "done_sig" in m:
                mem[k] = {kk: vv for kk, vv in m.items() if kk not in ("done_sig", "done_act")}
                changed = True
        if changed:
            save_json(f, mem)


def _prune_dead_reg_lanes(cfg: dict, probes: dict, sd: Path, t: float) -> None:
    """采集收尾及时淘汰 reg_lanes.json（#431）：对本轮已确认 reg=True、reg_live=False、
    本轮实时探针读到结果且被 _quiet() 收起的条目直接移除，使其下一轮退出 queues/explicit_jobs 与范围外主机探测。
    失联期间收起的车道先留登记记忆，主机恢复时仍能探测并展示确实在跑的任务。"""
    f = sd / "reg_lanes.json"
    if not f.exists():
        return
    returned = {h["id"]: bool(h["returned"]) for h in cfg["hosts"]}
    dead: dict[str, str] = {}
    for q in cfg["queues"]:
        if not (q.get("reg") and not q.get("reg_live", True)):
            continue
        src = q.get("read_via") or q["host"]
        p = (probes.get(src) or (None,))[0]
        raw = ((p or {}).get("queues") or {}).get(q["id"])
        if raw is None:
            continue
        if _quiet(q, raw, returned.get(q["host"], False), t):
            dead[list_key(q.get("root"), q.get("jobs"))] = q["host"]
    if not dead:
        return
    with _state_lock(f):
        if not f.exists():
            return
        mem = load_json(f, {}) or {}
        changed = False
        for k, hid in dead.items():
            m = mem.get(k)
            if isinstance(m, dict) and m.get("host") == hid:
                del mem[k]
                changed = True
        if changed:
            save_json(f, mem)


KEEP_LONG_S = 30 * 86400


def _long_term(state: dict, snap: dict, hist: list[dict], cfg: dict, t: float) -> None:
    """时间线看长期要的几样（存 30 天）：采集在跑的区间（没采的时段页面标灰，不当成主机空闲），
    各主机每小时的平均 GPU 利用率（逐次采样只留 history_hours）：吃满程度，即逐次采样的 busy（worker 的近 10 分钟平均，只有保活时按 0，#51）
    再按小时平均；worker 不在、没有 busy 的那几次不记。11-17 之前的小时行是探针瞬时值、含保活，存满 30 天自然滚出。
    同时按小时平均 CPU 占用百分比（cpu_pct，#208）存 30 天供长窗口时间线叠画。"""
    gap = max(3 * cfg["interval"], 600)
    if "spans" not in state:                        # 第一次：用现有的逐次采样（history_hours 内）补出区间与每小时利用率
        state["spans"], state["util_h"], state["cpu_h"] = [], {}, {}
        for x in sorted((x for x in hist if x["t"] < t), key=lambda x: x["t"]):
            _add_util(state["util_h"], x.get("host"), x.get("busy"), x["t"])
            _add_hourly(state["cpu_h"], x.get("host"), x.get("cpu_pct"), x["t"])
            sp = state["spans"]
            if sp and x["t"] - sp[-1][1] <= gap:
                sp[-1][1] = round(x["t"])
            else:
                sp.append([round(x["t"]), round(x["t"])])
    elif "cpu_h" not in state:                      # #208 部署那次的迁移：旧 state.json 缺 cpu_h 时从已有 history 回填；各活跃项目采过一轮后（2026-12-27）可删
        state["cpu_h"] = {}
        for x in sorted((x for x in hist if x["t"] < t), key=lambda x: x["t"]):
            _add_hourly(state["cpu_h"], x.get("host"), x.get("cpu_pct"), x["t"])
    spans = state["spans"]
    if spans and t - spans[-1][1] <= gap:
        spans[-1][1] = round(t)
    else:
        spans.append([round(t), round(t)])
    state["spans"] = [s for s in spans if s[1] >= t - KEEP_LONG_S]
    snap["spans"] = state["spans"]
    uh, ch = state.setdefault("util_h", {}), state.setdefault("cpu_h", {})
    for h in snap["hosts"]:
        rec = next((x for x in reversed(hist) if x.get("host") == h["id"] and x["t"] == t), None)
        _add_util(uh, h["id"], (rec or {}).get("busy"), t)
        _add_hourly(ch, h["id"], (rec or {}).get("cpu_pct"), t)
    for k in uh:
        uh[k] = [r for r in uh[k] if r[0] >= t - KEEP_LONG_S]
    for k in ch:
        ch[k] = [r for r in ch[k] if r[0] >= t - KEEP_LONG_S]
    snap["util_hourly"] = {k: [[r[0], round(r[1] / r[2], 1)] for r in v] for k, v in uh.items()}
    snap["cpu_hourly"] = {k: [[r[0], round(r[1] / r[2], 1)] for r in v] for k, v in ch.items()}


def _add_hourly(store: dict, host: str | None, val: float | None, t: float) -> None:
    if not host or val is None:
        return
    rows = store.setdefault(host, [])
    hr = int(t // 3600 * 3600)
    if rows and rows[-1][0] == hr:
        rows[-1][1] += val
        rows[-1][2] += 1
    else:
        rows.append([hr, val, 1])


def _add_util(uh: dict, host: str | None, util: list[float | None] | None, t: float) -> None:
    u = [v for v in util or [] if v is not None]
    if u:
        _add_hourly(uh, host, sum(u) / len(u), t)


class _RoundState:
    """一轮独占的工作副本。每个代际检查点仍在叶子锁下核对原子替换，变更才重读。"""

    def __init__(self, sd: Path) -> None:
        self.path = sd / "state.json"
        self.sig: tuple | None = None
        self.data: dict = {}
        self.saved: tuple | None = None

    def read_locked(self) -> dict:
        sig = file_sig(self.path)
        if sig != self.sig:
            raw = load_json(self.path, {})
            self.data = raw if isinstance(raw, dict) else {}
            self.sig = sig
        return self.data


def build(
    cfg: dict,
    probes: dict,
    out_dir: Path,
    lan: Mapping[str, object] | None = None,
    glob_snap: dict | None = None,
    *,
    t: float | None = None,
    ephs: list[dict] | None = None,
    start_cleared: Mapping[str, float] | None = None,
    disk: _RoundState | None = None,
) -> dict:
    """项目快照。probes：各主机的 (探针结果, 错误)；lan：lan.gather 给的内网状态，不在内网时远程主机这轮没探（沿用上次的数据，不计连不上）；
    glob_snap：工作台的全局快照（collect 读好的，不给就读一次）；start_cleared：collect 启动探测前记录的 probe_cleared 代际快照（#1505）。
    步骤：主机（_hosts）→ 采样历史（_history）→ 队列到车道与任务（_lanes）→ 计划项（_groups）→ 主机级告警（_host_alerts）→ 暂时没实验（_no_work）。
    状态（进度采样、挂起、分段、自动归组的配色、各主机的连通状态）在 out_dir/.labmon/state.json，这里读一次、最后写一次。"""
    t = time.time() if t is None else float(t)
    sd = out_dir / ".labmon"
    sd.mkdir(parents=True, exist_ok=True)
    disk = disk or _RoundState(sd)
    with _project_state_lock(sd):
        state = disk.read_locked()
    disk_cleared = _cleared_map(state)
    cleared0 = dict(start_cleared) if start_cleared is not None else disk_cleared
    cleared_hids = _cleared_since(disk_cleared, cleared0)
    probes = dict(probes)
    for hid in cleared_hids:
        if hid in probes:
            probes[hid] = (None, "主机已重置，忽略本轮旧探针")
    hist_legacy = sd / "history.jsonl"
    hist = DB.read_history(cfg["id"], since=t - cfg["history_hours"] * 3600, legacy_path=hist_legacy)

    snap: dict = {"schema": SCHEMA, "id": cfg["id"], "title": cfg["title"], "generated": t, "refresh": cfg["refresh"], "interval": cfg["interval"], "hosts": [], "lanes": [], "jobs": [],
                  "groups": [], "alerts": [], "markers": cfg["markers"]}

    glob_snap = snapshot() if glob_snap is None else glob_snap   # 工作台的全局快照（上一轮的）：借来的主机现在怎样（borrow.check 算好的）、同机别的项目在 worker 上跑什么
    snap["project_color"] = effective_project_color(cfg, glob_snap.get("colors"))
    new_rows: list[dict] = []
    raw_by_host = _hosts(
        cfg, probes, lan is not None and not lan["ok"], glob_snap, snap, state, hist, sd, t, new_rows,
        start_cleared=cleared0, cleared_hids=cleared_hids, disk=disk,
    )
    _drop_late_cleared(sd, probes, raw_by_host, snap, state, hist, new_rows, cleared0, cleared_hids, t, disk)
    _history(cfg, snap, state, hist, hist_legacy, t, new_rows)
    snap["gpu_mine"] = gpu_mine(cfg["id"], [h["id"] for h in snap["hosts"]], glob_snap, t)
    ratios, quiet = _lanes(cfg, snap, state, raw_by_host, t, glob_snap, ephs=ephs)
    _prune_out_of_scope_hosts(snap, cfg["id"], glob_snap)
    _sync_returned_done(cfg, {hid: raw_by_host.get(hid) for hid, (p, err) in probes.items() if p and not err}, sd, t)
    _prune_dead_reg_lanes(cfg, probes, sd, t)
    _groups(cfg, snap, state, ratios)
    _host_alerts(cfg, snap, state, hist, glob_snap, t)
    for wake in crash_wakes(glob_snap.get("hosts", []), t):
        if cfg["id"] in wake["projects"]:
            snap["alerts"].append(dict(alert(wake["key"], "agent", wake["msg"]), until=wake["until"]))
    _ephemeral_alerts(cfg, snap, raw_by_host, t)
    _task_lease_alerts(cfg, snap, glob_snap, state, raw_by_host, t)
    _est_low_alerts(snap)
    _no_work(cfg, snap, glob_snap, quiet, t, state=state)
    state.pop("idle_regs", None)                     # #164 已改由 worker 自动休眠，删除旧 idle_regs: 状态字段
    _storage(cfg, snap, glob_snap, t)
    if lan is not None and not lan["ok"]:
        snap["lan"] = lan
    _wait_gone(cfg, snap, out_dir, t, glob_snap=glob_snap)
    snap["totals"] = DB.project_usage_totals(
        projects=[cfg["id"]],
        hosts=(glob_snap or {}).get("hosts"),
        now=t,
    ).get(cfg["id"], DB.empty_project_totals())
    snap["thresholds"] = {"stale_s": stale_limit(cfg["interval"], cfg["alerts"]["stale_min"])}      # 页面据此标“数据过期”，与 labmon wait 同一门槛
    with _project_state_lock(sd):
        current = disk.read_locked()
        if current is not state:
            _merge_cleared_hosts(state, current, cleared0)
        save_json(disk.path, state)
        if current is state and _cleared_map(state) == cleared0:
            disk.saved = file_sig(disk.path)
    return snap


def crash_wakes(hosts: list[dict], t: float) -> list[dict]:
    """只提醒预约所属项目，按实例去重，剩余秒数变化不重复唤醒。"""
    wakes = []
    for entry in hosts:
        if not worker_fresh(entry):
            continue
        skew = entry.get("clock_skew") or 0
        for h in crash_views(entry["status"].get("crash_hold"), t + skew):
            until = h["until"] - skew
            options = "可延长 1 次 +10 分钟或提前释放" if h["can_extend"] else "已延长 10 分钟，可提前释放"
            msg = (f"{entry['id']} 的 {h['queue']} / {h['name']} 启动后失败，已为你保留 15 分钟修复缓冲期"
                   f"至 {fmt_time(until, date=False)}（{options}）。修好后直接 labmon queue retry 即可优先续跑。"
                   f"预约 {h['id']}")
            msg = i18n.Notice(msg, "notify.crash_hold", {"host": entry["id"], "queue": h["queue"], "job": h["name"],
                                                           "at": fmt_time(until, date=False)})
            wakes.append(dict(key=h["id"], projects=[h["project"]], msg=msg, until=until))
    return wakes


def _host_cpu(cg: dict, prev: dict | None, t: float, w_entry: dict | None) -> dict | None:
    """一台主机的 CPU 实时占用摘要（项目快照 hosts[].cpu，#208）：
    优先复用工作台全局快照里新鲜的 worker 状态（fleet.worker_fresh：内网、未掉线且 worker_up，读 info.cpu_used / cpu_quota / nproc / press.thr 与 throttle），
    没有 worker 或状态不新鲜时退回探针 cgroup 的 cpu_usage_ns 差分与 cpu_quota。
    占用百分比统一按 0–100% 封顶：有容器配额时 min(100, used / quota * 100)，无配额时按可用核数（nproc）换算。"""
    st = cast(dict, w_entry)["status"] if worker_fresh(w_entry) else None
    info = (st or {}).get("info") or {}
    used = info.get("cpu_used")
    if used is None and prev and cg.get("cpu_usage_ns") and t > prev["t"]:
        used = max(0.0, (cg["cpu_usage_ns"] - prev["cpu_ns"]) / 1e9 / (t - prev["t"]))
    quota = info.get("cpu_quota") if st else cg.get("cpu_quota")
    cpus = info.get("nproc") if st else None
    denom = quota if quota and quota > 0 else (cpus if cpus and cpus > 0 else None)
    pct = round(min(100.0, max(0.0, float(used) / float(denom) * 100.0)), 1) if used is not None and denom else None
    thr = (info.get("press") or {}).get("thr") if st else None
    th = st.get("throttle") if st else None
    if used is None and quota is None and cpus is None and thr is None:
        return None
    out: dict = {"used": round(float(used), 2) if used is not None else None,
                 "quota": round(float(quota), 2) if quota is not None else None,
                 "cpus": int(cpus) if cpus else None,
                 "pct": pct}
    if thr is not None:
        out["thr"] = round(float(thr), 1)
    if th:
        out["throttled"] = True
        out["throttle_alert"] = bool(th.get("alert"))
        if th.get("for") is not None:
            out["throttle_for"] = th["for"]
    return out


def _owner_can_see_pool(pid: str, pool_id: str, pool_map: dict[str, dict]) -> bool:
    """项目主人是否有权查看共有池 pool_id：无主项目（归管理员）、管理员项目与该池成员可见，其余不透传池名（#251）。"""
    owner = U.owner_of(pid)
    if not owner:
        return True
    role = ((U._read()["users"].get(owner) or {}).get("role")) or "user"
    return PO.member(U.Ident(owner, role, frozenset(), "internal", ""), pool_id, pool_map=pool_map)


def _owner_is_admin(pid: str) -> bool:
    """项目主人是否为管理员（无主项目默认归管理员）。"""
    owner = U.owner_of(pid)
    if not owner:
        return True
    return ((U._read()["users"].get(owner) or {}).get("role") or "user") == "admin"


_PROBE_CLOCK_TOL_S = 120.0
_PROBE_MAX_AGE_S = 86400.0
_BOOT_GEN_SRCS = frozenset({"平台纳管", "平台登记", "换人", "换节点", "开机", "自动抢卡"})


def _host_gen_bounds(w_entry: Mapping[str, Any] | None, boot_rec: Mapping[str, Any] | None) -> float | None:
    """提取主机当前生命周期代际的最晚已知起点（boot.json 新作业创建/纳管时刻、全局 worker 容器启动时刻）。"""
    bounds: list[float] = []
    if isinstance(boot_rec, Mapping) and not boot_rec.get("dropped"):
        if boot_rec.get("created"):
            c_ts = _valid_probe_ts(parse_time(str(boot_rec["created"])))
            if c_ts is not None:
                bounds.append(c_ts)
        if boot_rec.get("src") in _BOOT_GEN_SRCS:
            b_ts = _valid_probe_ts(boot_rec.get("t"))
            if b_ts is not None:
                bounds.append(b_ts)
    if isinstance(w_entry, Mapping):
        w_info = (w_entry.get("status") or {}).get("info") if isinstance(w_entry.get("status"), Mapping) else None
        for raw_ts in ((w_info or {}).get("started") if isinstance(w_info, Mapping) else None, w_entry.get("started")):
            s_ts = _valid_probe_ts(raw_ts)
            if s_ts is not None:
                bounds.append(s_ts)
    return max(bounds) if bounds else None


def _load_last_probe(
    last_path: Path,
    hid: str,
    *,
    sd: Path,
    w_entry: Mapping[str, Any] | None,
    boot_rec: Mapping[str, Any] | None,
    now: float,
    max_age_s: float | None = _PROBE_MAX_AGE_S,
    disk: _RoundState | None = None,
) -> dict | None:
    """唯一读取 last_probe_<hid>.json 的入口：拦截被清理、早于主机当前代际或明显过期的僵尸缓存（#1505）。"""
    if not last_path.exists():
        return None
    with _project_state_lock(sd):
        if not last_path.exists():
            return None
        disk_state = (disk or _RoundState(sd)).read_locked()
        try:
            mtime = last_path.stat().st_mtime
        except OSError:
            return None
        p = load_json(last_path, None)
    if not isinstance(p, dict):
        return None
    p_t = _valid_probe_ts(p.get("t"))
    cleared_ts = _cleared_map(disk_state).get(hid)
    if cleared_ts is not None:
        # mtime 与 cleared_ts 同取本机时钟，严格拦截清理前落盘的旧文件；p_t 叠加容差兼容远端时钟略慢的新探针
        if p_t is None or p_t + _PROBE_CLOCK_TOL_S < cleared_ts or mtime < cleared_ts - 1.0:
            return None
    gen_ts = _host_gen_bounds(w_entry, boot_rec)
    if gen_ts is not None and (p_t is None or p_t + _PROBE_CLOCK_TOL_S < gen_ts):
        return None
    if max_age_s is not None and (p_t is None or now - p_t > max_age_s):
        return None
    return p


def _cleared_since(disk_cleared: Mapping[str, float], start_cleared: Mapping[str, float]) -> set[str]:
    return {hid for hid, dts in disk_cleared.items() if dts > start_cleared.get(hid, 0.0)}


def _save_last_probe(sd: Path, last_path: Path, hid: str, p: dict, start_cleared: float, disk: _RoundState | None = None) -> bool:
    """仅当本轮探测开始后未发生该主机的生命周期清理时才落盘新探针，防止并发复活旧缓存（#1505）。
    返回 True 表示已落盘，False 表示期间发生清理已拒绝旧探针。"""
    with _project_state_lock(sd):
        disk_cleared = _cleared_map((disk or _RoundState(sd)).read_locked()).get(hid, 0.0)
        if disk_cleared > start_cleared:
            return False
        save_json(last_path, p)
    return True


def _drop_late_cleared(
    sd: Path,
    probes: dict,
    raw_by_host: dict,
    snap: dict,
    state: dict,
    hist: list[dict],
    new_rows: list[dict],
    start_cleared: Mapping[str, float],
    cleared_hids: set[str],
    t: float,
    disk: _RoundState,
) -> None:
    """在 _hosts() 之后、下游消费之前复查 probe_cleared，剔除期间刚被重置主机的在途探针数据与主机级告警。"""
    with _project_state_lock(sd):
        disk_state = (disk or _RoundState(sd)).read_locked()
    late = _cleared_since(_cleared_map(disk_state), start_cleared) - cleared_hids
    if not late:
        return
    cleared_hids.update(late)
    _merge_cleared_hosts(state, disk_state, start_cleared)
    for hid in late:
        raw_by_host[hid] = None
        if hid in probes:
            probes[hid] = (None, "主机已重置，忽略本轮旧探针")
    new_rows[:] = [r for r in new_rows if r.get("host") not in late]
    hist[:] = [r for r in hist if not (r.get("t") == t and r.get("host") in late)]
    for hd in snap["hosts"]:
        if hd.get("id") not in late:
            continue
        hd["ok"] = False
        hd["stale"] = False
        hd["last_ok"] = None
        hd["error"] = "主机已重置，忽略本轮旧探针"
        for k in ("gpu", "cgroup", "mounts", "checks", "gpu_procs", "platform_fault", "op_kind", "op_label"):
            hd.pop(k, None)
    snap["alerts"] = [
        a for a in snap["alerts"]
        if not (
            len((parts := str(a.get("key") or "").split(":"))) > 1
            and parts[0] in ("host_down", "disk_low", "host_expiring")
            and parts[1] in late
        )
    ]


def _merge_cleared_hosts(state: dict, disk_state: object, start_cleared: Mapping[str, float]) -> None:
    """build 写回 state.json 前合并并发发生的 probe_cleared 与已重置的 hosts[hid]，避免旧内存覆盖清理结果。"""
    disk_cleared = _cleared_map(disk_state)
    if not disk_cleared:
        return
    disk_hosts = disk_state.get("hosts") if isinstance(disk_state, Mapping) else None
    merged_cleared = _cleared_map(state)
    hosts = state.setdefault("hosts", {})
    for hid, dts in disk_cleared.items():
        if dts > merged_cleared.get(hid, 0.0):
            merged_cleared[hid] = dts
        if dts > start_cleared.get(hid, 0.0):
            if isinstance(disk_hosts, Mapping) and hid in disk_hosts:
                hosts[hid] = disk_hosts[hid]
            else:
                hosts.pop(hid, None)
    state["probe_cleared"] = merged_cleared


def _hosts(
    cfg: dict, probes: dict, lan_off: bool, glob_snap: dict, snap: dict, state: dict, hist: list[dict], sd: Path, t: float,
    new_rows: list[dict] | None = None, *, start_cleared: Mapping[str, float] | None = None,
    cleared_hids: set[str] | None = None, disk: _RoundState | None = None,
) -> dict:
    """各主机：探针结果到 snap["hosts"]（GPU、cgroup、挂载点、自定义检查），连不上的沿用同代未过期的 last_probe_*.json 并标过期，
    已归还的只留一张标注卡片；这一轮的采样追加到 hist；连通状态（link_step）与磁盘余量的告警。返回各主机的探针原始结果（车道按它读队列）。"""
    hstate, alerts = state.setdefault("hosts", {}), snap["alerts"]
    raw_by_host = {}
    w_hosts = {e["id"]: e for e in glob_snap.get("hosts", [])}
    lent = {e["id"]: e["borrow"] for e in glob_snap.get("hosts", []) if e.get("borrow")}   # 借来的主机：没有就用主机清单里记的
    busy = {e["id"]: e["busy"] for e in glob_snap.get("hosts", []) if e.get("busy")}       # 各卡的吃满程度（工作台那一轮 overview.gpu_busy 算好的，#51）
    busy_ops = FO.busy_ops()
    cur_op: dict | None = None
    renew_st: dict | None = None
    grace_loaded = False
    boots: dict[str, Any] = {}
    boots_loaded = False
    previous: dict[str, dict] | None = None
    cleared0 = start_cleared if start_cleared is not None else _cleared_map(state)
    cleared_set = cleared_hids if cleared_hids is not None else set()

    def _boot_rec(hid: str) -> Mapping[str, Any] | None:
        nonlocal boots, boots_loaded
        if not boots_loaded:
            raw_b = FO.boot()
            boots = raw_b if isinstance(raw_b, dict) else {}
            boots_loaded = True
        rec = boots.get(hid)
        return rec if isinstance(rec, Mapping) else None

    faults = FO.auto_recover_state()["platform_fault"]
    owner_admin = _owner_is_admin(cfg["id"])
    try:
        pm = pools()
    except ConfigError:
        pm = {}
    for h in cfg["hosts"]:
        p, err = probes[h["id"]]
        last_path = _last_probe_path(sd, h["id"])
        w_entry = w_hosts.get(h["id"]) or {}
        if h.get("pool"):
            # 算力池（#24）：一张小卡，没有 GPU 与挂载点；连没连上看代读池车道的那台（q 的 read_via）
            rv = next((q["read_via"] for q in cfg["queues"] if q["host"] == h["id"] and q.get("read_via")), None)
            snap["hosts"].append({"id": h["id"], "label": h["label"], "pool": True, "ok": bool(rv) and probes.get(rv, (None,))[0] is not None,
                                  "error": None if rv else "没有在用的自用主机代读池里的清单"})
            raw_by_host[h["id"]] = None
            continue
        if h.get("reader_only"):
            # 只替算力池代读、不是本项目的主机：读到的只用来解析池车道，不进项目快照（主机卡、采样历史、告警都不要）
            if h["id"] in cleared_set:
                raw_by_host[h["id"]] = None
                continue
            if p is None:
                p = _load_last_probe(
                    last_path, h["id"], sd=sd, w_entry=w_entry, disk=disk,
                    boot_rec=_boot_rec(h["id"]) if last_path.exists() else None, now=t,
                )
            elif not _save_last_probe(sd, last_path, h["id"], p, cleared0.get(h["id"], 0.0), disk):
                cleared_set.add(h["id"])
                probes[h["id"]] = (None, "主机已重置，忽略本轮旧探针")
                p = None
            raw_by_host[h["id"]] = p
            continue
        hcaps = host_caps(h)
        if hcaps.link == "push":
            if h["id"] in cleared_set:
                p, err = None, "主机已重置，忽略本轮旧探针"
            hd, rec, online = _push_host_sample(h, hcaps, p, err, busy, alerts, raw_by_host, t, hstate.setdefault(h["id"], {}))
            if online:
                if new_rows is not None and _should_persist_hist(
                    hist, rec, cfg["interval"],
                    gpu_idle_util=(cfg.get("alerts") or {}).get("gpu_idle_util"),
                    raw_util=True,
                ):
                    new_rows.append(rec)
                hist.append(rec)
            CP.attach_caps(hd, h)
            snap["hosts"].append(hd)
            continue
        if h["returned"]:
            # 已归还：只留一张标注卡片；没有代读主机的队列沿用归还前最后一次采到的同代快照（未清理且未跨代）
            if h["id"] in cleared_set:
                raw_by_host[h["id"]] = None
            else:
                hstate.setdefault(h["id"], {}).update(fails=0, down=None)
                raw_by_host[h["id"]] = _load_last_probe(
                    last_path, h["id"], sd=sd, w_entry=w_entry, disk=disk,
                    boot_rec=_boot_rec(h["id"]) if last_path.exists() else None, now=t, max_age_s=None,
                )
            short = norm_host_short(h.get("short"), str(h["id"]))
            rhd: dict = {"id": h["id"], "label": h["label"], **({"short": short} if short else {}), "ok": False, "returned": h["returned"], "error": "已归还"}
            if h.get("out_of_scope"):
                rhd["out_of_scope"] = True
            CP.attach_caps(rhd, h, pool_map={})
            snap["hosts"].append(rhd)
            continue
        # 消费在途探针前先按 probe_cleared 校验并落盘；期间发生生命周期重置则视作本轮未采到且不触发告警（#1505）
        if h["id"] not in cleared_set and p is not None:
            if not _save_last_probe(sd, last_path, h["id"], p, cleared0.get(h["id"], 0.0), disk):
                cleared_set.add(h["id"])
                probes[h["id"]] = (None, "主机已重置，忽略本轮旧探针")
                p, err = None, "主机已重置，忽略本轮旧探针"
        if h["id"] in cleared_set:
            hd, _ = _probe_host_card(h, hcaps, None, err or "主机已重置，忽略本轮旧探针", lent, None, owner_admin, w_hosts, pm, cfg)
            hd["stale"] = False
            hd["last_ok"] = None
            raw_by_host[h["id"]] = None
            _src_h = {**h, **({"borrow": hd["borrow"]} if hd.get("borrow") else {}), **({"lease_end": hd["lease_end"]} if "lease_end" in hd else {})}
            CP.attach_caps(hd, _src_h, pool_map=pm if hd.get("pool_id") else {}, pool_label=hd.get("pool_label"), holder=(hd.get("borrow") or {}).get("holder"))
            snap["hosts"].append(hd)
            continue
        hs = hstate.setdefault(h["id"], {})           # 连通状态（health.link_step 记的 fails / since / down）与 idle_since
        fid = str((w_entry.get("platform") or {}).get("fleet_id") or h.get("fleet_server") or "")
        if not fid:
            fs = fleet_server_for_host(h)
            if fs is not None:
                fid = str(fs["id"])
        bop = busy_ops.get(h["id"]) or (busy_ops.get(fid) if fid else None)
        grace: dict | None = None
        local_busy = err == L.SSH_BUSY
        if p is None and not local_busy and not bop and not (lan_off and LK.needs_lan(h, caps=hcaps)):
            if not grace_loaded:
                cur_op = FO.op()
                renew_st = FO.R.state()
                grace_loaded = True
            grace = FO.host_op_grace(h["id"], fid=fid or None, now=t, last_ok=hs.get("last_ok"),
                                     cur_op=cur_op, renew_st=renew_st)
        had_down = bool(hs.get("down"))
        # 掉线判定与工作台同一处（link_step：连续至少 2 次、持续 DOWN_S 秒连不上才算）；
        # 在途平台操作期间暂停计数；交接宽限期（host_op_grace）内推进计数但暂不落新的 hs["down"] 抑制误报，宽限期满仍离线自动升级（#562/#1150）
        if not local_busy and not (p is None and bop):
            step = link_step(hs, None if lan_off and LK.needs_lan(h, caps=hcaps) else p is not None, t)
            if step == "down" and grace is None:
                hs["down"] = err
        if p is not None:
            hs["last_ok"] = round(t, 3)
        show_grace = grace is not None and (not had_down or grace.get("phase") == "handoff")
        show_op = bop or ({"kind": grace["kind"], "label": grace["label"]} if show_grace and grace is not None else None)
        hd, le = _probe_host_card(h, hcaps, p, err, lent, show_op, owner_admin, w_hosts, pm, cfg)
        if p is None:
            p = _load_last_probe(
                last_path, h["id"], sd=sd, w_entry=w_entry, disk=disk,
                boot_rec=_boot_rec(h["id"]) if last_path.exists() else None, now=t,
            )                                              # 同代且未过期的缓存才回退显示，并标明过期
            hd["stale"] = p is not None
            hd["last_ok"] = p["t"] if p else None
        raw_by_host[h["id"]] = p
        if not local_busy and not hd["ok"] and faults:
            sid = fid or h["id"]
            if fault := FO.host_fault(sid, faults):
                hd["platform_fault"] = fault
        if hs.get("down") and not bop and not show_grace and not hd.get("platform_fault"):
            if down := host_down_alert(hcaps, h, fails=hs["fails"], since=hs["since"], err=hs["down"] if local_busy else err):
                alerts.append(down)
        if hcaps.platform_ops == "remind" and le is not None:
            exp_a = host_expiring_lease_alert(h["id"], h["label"], float(le), t)
            if exp_a is not None:
                alerts.append(exp_a)
        rec = {"t": t, "host": h["id"], "ok": hd["ok"]}
        if p:
            _probe_resources(h, p, hd, rec, w_hosts, busy, hist, t, project=None if owner_admin else cfg["id"])
            _probe_mounts(h, hcaps, p, hd, rec, alerts, hs)
            # 自定义检查
            ck = {c["id"]: c for c in p.get("checks") or []}
            hd["checks"] = [{"id": c["id"], "label": c["label"], **{k: ck.get(c["id"], {}).get(k) for k in
                                                                   ("state", "out", "detail")}} for c in h["checks"]]
        if local_busy:
            # 旧读数只展示，不入历史。通过代际检查后才沿用上次连通状态，不能把缺样算成掉线或恢复。
            if p is not None:
                if previous is None:
                    previous = {x["id"]: x for x in (cached_json(sd.parent / "snapshot.json") or {}).get("hosts", [])}
                prev = previous.get(h["id"], {})
                hd.update(ok=prev.get("ok", not hs.get("fails")), error=prev.get("error", hs.get("down")))
        else:
            if new_rows is not None and _should_persist_hist(hist, rec, cfg["interval"], gpu_idle_util=(cfg.get("alerts") or {}).get("gpu_idle_util")):
                new_rows.append(rec)
            hist.append(rec)
        _attach_worker_summary(h, hd, w_hosts)
        _src_h = {**h, **({"borrow": hd["borrow"]} if hd.get("borrow") else {}), **({"lease_end": hd["lease_end"]} if "lease_end" in hd else {})}
        CP.attach_caps(
            hd,
            _src_h,
            pool_map=pm if hd.get("pool_id") else {},
            pool_label=hd.get("pool_label"),
            holder=(hd.get("borrow") or {}).get("holder"),
        )
        snap["hosts"].append(hd)
    return raw_by_host


def _push_host_sample(h: dict, hcaps: HostCaps, p: dict | None, err: str | None, busy: dict, alerts: list[dict],
                      raw_by_host: dict, t: float, hs: dict | None = None) -> tuple[dict, dict, bool]:
    # 推模式临时主机（#213、#366）：数据来自服务端状态文件，不走 SSH/link_step，掉线与云盘统一归并到 host_down / disk_low（#715）
    online = bool(p and p.get("online"))
    released = (not online) and bool(p and p.get("released"))
    release_reason = cast(dict, p).get("release_reason") if released else None
    grace_until = p.get("grace_until") if (p and online) else None
    cp_id = h.get("colab_pool") or (p.get("colab_pool") if p else None)
    short = norm_host_short(h.get("short"), str(h["id"]))
    hd = {"id": h["id"], "label": h["label"], **({"short": short} if short else {}), "ephemeral": True,
          **({"colab_pool": str(cp_id)} if cp_id else {}),
          "project": p.get("project") if p else None,
          "ok": online,
          "released": released, "releasing": bool(p and p.get("releasing")), "release_reason": release_reason,
          "grace_until": grace_until,
          "phase": EP.effective_phase(p.get("phase"), online=online, grace_until=grace_until) if p else None,
          "handover_until": p.get("handover_until") if (p and online) else None,
          "want_stop": bool(p.get("want_stop")) if (p and online) else False,
          "error": None if (online or released) else (p.get("down_reason") or err or "已离线" if p else err),
          "instance_id": p.get("instance_id") if p else None,
          "started_at": p.get("started_at") if p else None,
          "ttl_end": (p.get("ttl_end") if p.get("ttl_end") is not None else EP.ttl_end(p.get("started_at"))) if (p and online) else None,
          "down_at": p.get("down_at") if (p and not online) else None,
          "accel": p.get("accel") if p else None,
          "spec": p.get("spec") if p else None,      # 规格（#677，ephemeral.spec_of）：页面经 common.js ephemeralSpec 分组
          "cu_rate": p.get("cu_rate") if p else None}
    if p and p.get("running_n") is not None:
        hd["running_n"] = int(p["running_n"])
    if p and p.get("age") is not None:
        hd["age"] = p["age"]
    raw_by_host[h["id"]] = p
    rec = {"t": t, "host": h["id"], "ok": online}
    if p:
        gp = p.get("gpu") or []
        cg = p.get("cgroup") or {}
        hd.update(gpus=gp, gpu_procs=[], cgroup=cg, loadavg=None)
        bi = {b["i"]: b for b in busy.get(h["id"]) or []}
        if bi:
            hd["busy"] = [bi.get(g.get("index"), {"i": g.get("index")}) for g in gp]
        if online:
            if any(b.get("m10") is not None for b in bi.values()):
                rec["busy"] = [bi.get(g.get("index"), {}).get("m10") for g in gp]
            rec.update(util=[g.get("util") for g in gp],
                       mem=[g.get("mem_used") for g in gp], ram=cg.get("mem_rss"))
            cpu_pct = p.get("cpu_pct")
            cpu_cnt = p.get("cpu_count")
            if cpu_pct is not None:
                rec["cpu_pct"] = round(min(100.0, max(0.0, float(cpu_pct))), 1)
                used_c = round(rec["cpu_pct"] / 100.0 * cpu_cnt, 2) if cpu_cnt else None
                hd["cpu"] = {"used": used_c, "quota": float(cpu_cnt) if cpu_cnt else None,
                             "cpus": (int(cpu_cnt) if cpu_cnt == int(cpu_cnt) else round(float(cpu_cnt), 4)) if cpu_cnt else None,
                             "pct": rec["cpu_pct"]}
                hd["cpu_pct"] = rec["cpu_pct"]
        hd["mounts"] = []
        for s in p.get("storage") or []:
            tot_gb = float(s.get("total_gb") or 0.0)
            av_gb = float(s.get("avail_gb") or 0.0)
            kind = s.get("kind") or "local"
            min_gb = EP.CLOUD_LOW_GB if kind == "cloud" else None
            md = {"path": s["path"], "label": s.get("label") or s["path"], "kind": kind,
                  "total_gb": tot_gb, "avail_gb": av_gb,
                  "used_pct": max(0.0, min(100.0, (1.0 - av_gb / tot_gb) * 100.0)) if tot_gb > 0 else None,
                  "min_gb": min_gb}
            hd["mounts"].append(md)
            if online:
                rec.setdefault("disk", {})[md["path"]] = round(av_gb, 2)
                if kind == "cloud" and _mount_low(hs, md):
                    alerts.append(disk_low_alert(hcaps, h["id"], h["label"], md["path"], md["label"], av_gb, min_gb=EP.CLOUD_LOW_GB))
        hd["checks"] = []
    return hd, rec, online


def _probe_host_card(h: dict, hcaps: HostCaps, p: dict | None, err: str | None, lent: dict, bop: dict | None,
                     owner_admin: bool, w_hosts: dict, pm: dict, cfg: dict) -> tuple[dict, float | None]:
    """先按本轮探针结果标注连通状态、借用、平台操作、租期与可见的池信息，再由调用方回退到上次采样。"""
    short = norm_host_short(h.get("short"), str(h["id"]))
    hd: dict = {"id": h["id"], "label": h["label"], **({"short": short} if short else {}), "ok": p is not None, "error": err, "quiet_offline": host_quiet_offline(h), "borrow": lent.get(h["id"]) or h.get("borrow")}
    if hcaps.source == "ephemeral":
        hd.update({
            "ephemeral": True,
            "transport": "agent",
            "mode": "agent",
            "project": h.get("project"),
            "instance_id": h.get("instance_id"),
            "started_at": h.get("started_at"),
            "ttl_end": h.get("ttl_end") if h.get("ttl_end") is not None else EP.ttl_end(h.get("started_at")),
            "accel": h.get("accel"),
            "spec": h.get("spec"),
            "cu_rate": h.get("cu_rate"),
            "released": False,
            "releasing": bool(h.get("releasing")),
            "release_reason": None,
            "grace_until": h.get("grace_until"),
            "phase": h.get("phase"),
            "handover_until": h.get("handover_until"),
            "artifact_dir": h.get("artifact_dir"),
            "want_stop": bool(h.get("want_stop")),
            **({"colab_pool": str(h["colab_pool"])} if h.get("colab_pool") else {}),
        })
    if bop:
        ov = FO.op_view(bop["kind"], admin=owner_admin, label_override=bop.get("label"))
        hd["op_kind"], hd["op_label"] = ov["kind"], ov["label"]
    if h.get("out_of_scope"):
        hd["out_of_scope"] = True
    le = (w_hosts.get(h["id"]) or {}).get("lease_end")
    if le is None and h.get("lease_until"):
        le = lease_end(None, None, h.get("lease_until"))
    if le is not None:
        hd["lease_end"] = le
    hp = host_pool(h["id"], pm) if pm else None
    if hp and _owner_can_see_pool(cfg["id"], hp["id"], pm):
        hd["pool_id"], hd["pool_label"] = hp["id"], hp["label"]
    return hd, le


def _probe_resources(h: dict, p: dict, hd: dict, rec: dict, w_hosts: dict, busy: dict, hist: list[dict], t: float,
                     *, project: str | None) -> None:
    """用 worker 补齐探针的 GPU 信息，仅将本轮有效的资源采样写入历史记录。"""
    gp = [dict(g) for g in (p.get("gpu") or [])]
    we = w_hosts.get(h["id"])
    wst = we["status"] if worker_fresh(we) else None
    info = (wst or {}).get("info") or {}
    stale = bool(info.get("gpus_stale") or p.get("gpus_stale"))
    if stale:
        gp = []
        hd["gpus_stale"] = True
    for key in ("gpu_error", "gpu_backend"):
        if info.get(key) or p.get(key):
            hd[key] = info.get(key) or p[key]
    if (wst or {}).get("gpu_procs_ok", p.get("gpu_procs_ok")) is False:
        hd["gpu_procs_ok"] = False
    bi = {b["i"]: b for b in busy.get(h["id"]) or [] if not stale}
    if wst:
        wg_list = (wst.get("info") or {}).get("gpus") or []
        ru = set((wst.get("room") or {}).get("unacct") or ())
        if not gp and wg_list:
            # 复用 worker 的卡表，过期数据只供展示。
            gp = [{
                "index": wg.get("i", idx),
                "uuid": wg.get("uuid"),
                "name": wg.get("name") or "",
                "util": None if stale else wg.get("util"),
                "mem_used": wg.get("used"),
                "mem_total": wg.get("total"),
                "temp": None,
                "power": None,
                "power_limit": None,
            } for idx, wg in enumerate(wg_list)]
        positions, _ = _gpu_positions(gp, wst)
        worker_busy = bi
        bi = {}
        for wg in wg_list:
            uid = wg.get("uuid")
            if uid not in positions:
                continue
            g = gp[positions[uid]]
            g.update({k: wg[k] for k in ("backend", *UNACCT_FIELDS) if k in wg})
            if uid in ru:
                g["unacct_paused"] = True
            if wg.get("i") in worker_busy:
                bi[g["index"]] = dict(worker_busy[wg["i"]], i=g["index"])
    cg = p.get("cgroup") or {}
    procs = p.get("gpu_procs") or []
    if project and procs:
        # 探针按宿主机 PID 查容器命令行。仅保留同一张卡上、两侧 PID 一致的本项目进程详情。
        rows = (wst or {}).get("gpu_procs") if hd["ok"] else None
        own = {(r["uuid"], r["pid"]) for r in rows or ()
               if r.get("owner") == "job" and r.get("project") == project and r.get("uuid") and r.get("pid") and r["pid"] == r.get("hpid")}
        procs = [r if (r.get("gpu_uuid"), r.get("pid")) in own else
                 {"pid": None, "cmd": "", "mem": r.get("mem"), "gpu_uuid": r.get("gpu_uuid")} for r in procs]
    hd.update(gpus=gp, gpu_procs=procs, cgroup=cg, loadavg=p.get("loadavg"))
    if bi:
        hd["busy"] = [bi.get(g.get("index"), {"i": g.get("index")}) for g in gp]     # 与 gpus 一一对应；页面上 utilText 出字
    if hd["ok"]:
        if any(b.get("m10") is not None for b in bi.values()):   # 各卡近 10 分钟的吃满程度（worker 刚起、样本不够时没有）：时间线主机行的浅底、利用率小图、每小时平均与 gpu_idle 都按它
            rec["busy"] = [bi.get(g.get("index"), {}).get("m10") for g in gp]
        rec.update(util=[] if stale else [g.get("util") for g in gp], mem=[] if stale else [g.get("mem_used") for g in gp],
                   cpu_ns=cg.get("cpu_usage_ns"), cpu_quota=cg.get("cpu_quota"), ram=cg.get("mem_rss"))
        prev = next((x for x in reversed(hist) if x.get("host") == h["id"] and x.get("cpu_ns")), None)
        cpu = _host_cpu(cg, prev, t, w_hosts.get(h["id"]))
        if cpu:
            hd["cpu"] = cpu
            if cpu.get("pct") is not None:
                rec["cpu_pct"] = cpu["pct"]
    hd["cpu_pct"] = rec.get("cpu_pct")


def _mount_low(hs: dict | None, md: dict, max_pct: float | None = None) -> bool:
    lows = hs.setdefault("disk_low", {}) if hs is not None else {}
    path = md["path"]
    limit = md.get("min_gb")
    active = path in lows
    # 文件系统可能有保留块，可用空间与实际占用率分别按探针原值判断。
    low = limit is not None and md["avail_gb"] < DK.low_limit(limit, active)
    if max_pct is not None and md["used_pct"] is not None:
        total = md["total_gb"]
        margin = DK.low_limit(total * (100 - max_pct) / 100, active)
        low |= md["used_pct"] > 100 - margin * 100 / total
    if low:
        lows[path] = True
        return True
    lows.pop(path, None)
    return False


def _probe_mounts(h: dict, hcaps: HostCaps, p: dict, hd: dict, rec: dict, alerts: list[dict], hs: dict | None = None) -> None:
    """汇总探针挂载点和临时主机补报的存储，记录可用空间并检查余量。"""
    hd["mounts"] = []
    for m in h["mounts"]:
        d = (p.get("mounts") or {}).get(m["path"])
        if not d:
            continue
        md = {"path": m["path"], "label": m["label"], "total_gb": d["total"] / GIB, "avail_gb": d["avail"] / GIB,          # 探针给字节；页面与告警一律 GiB
              "used_pct": d["used"] / d["total"] * 100 if d["total"] else None, "min_gb": m.get("min_gb")}
        hd["mounts"].append(md)
        if hd["ok"]:
            rec.setdefault("disk", {})[m["path"]] = round(md["avail_gb"], 2)
        if hd["ok"] and _mount_low(hs, md, m.get("max_used_pct")):
            alerts.append(disk_low_alert(hcaps, h["id"], h["label"], m["path"], m["label"], md["avail_gb"], min_gb=m.get("min_gb")))
    if hcaps.source == "ephemeral":
        seen_mp = {m["path"] for m in hd["mounts"]}
        for s in h.get("storage") or []:
            sp = s.get("path")
            if not sp or sp in seen_mp:
                continue
            seen_mp.add(sp)
            tot_gb = float(s.get("total_gb") or 0.0)
            av_gb = float(s.get("avail_gb") or 0.0)
            skind = s.get("kind") or "local"
            min_gb = EP.CLOUD_LOW_GB if skind == "cloud" else None
            md = {"path": sp, "label": s.get("label") or sp, "kind": skind,
                  "total_gb": tot_gb, "avail_gb": av_gb,
                  "used_pct": max(0.0, min(100.0, (1.0 - av_gb / tot_gb) * 100.0)) if tot_gb > 0 else None,
                  "min_gb": min_gb}
            hd["mounts"].append(md)
            if hd["ok"]:
                rec.setdefault("disk", {})[sp] = round(av_gb, 2)
                if skind == "cloud" and _mount_low(hs, md):
                    alerts.append(disk_low_alert(hcaps, h["id"], h["label"], sp, md["label"], av_gb, min_gb=EP.CLOUD_LOW_GB))


def _attach_worker_summary(h: dict, hd: dict, w_hosts: dict) -> None:
    # 透传脱敏运行态摘要（纯布尔/数字，绝不含他人任务名或路径，#690 U3a / #723），供项目页 hostState() 与工作台 100% 等价
    we_state = w_hosts.get(h["id"])
    if hd["ok"] and isinstance(we_state, dict) and not we_state.get("error") and not we_state.get("lan_off"):
        hd["worker_up"] = bool(we_state.get("worker_up"))
        if we_state.get("worker_slow"):
            hd["worker_slow"] = True
        if we_state.get("age") is not None:
            hd["age"] = we_state["age"]
        if we_state.get("status") is None and not we_state.get("worker_up") and not we_state.get("worker_slow"):
            hd["worker_none"] = True
        wst_s = we_state.get("status") if we_state.get("worker_up") and isinstance(we_state.get("status"), dict) else None
        if wst_s is not None:
            hd["running_n"] = len(wst_s.get("running") or []) + len(wst_s.get("external") or [])
            if any(isinstance(o, dict) and o.get("kind") == "drain" for o in (wst_s.get("overrides") or [])):
                hd["draining"] = True
            if (wst_s.get("gate") or {}).get("on"):
                hd["mem_gate"] = True
            for src in (wst_s, we_state.get("work_disk") or {}):
                dg = src.get("disk_gate") or {}
                if dg.get("on"):
                    hd["disk_gate"] = True
                    if dg.get("tmp"):
                        hd["disk_tmp"] = True
                        if dg.get("tmp_space"):
                            hd["tmp_space"] = dg["tmp_space"]
                    break


HISTORY_WINDOW_S = 24 * 3600
HISTORY_MAX_PTS = 360
HISTORY_KEYS = ("t", "host", "ok", "util", "busy", "mem", "cpu_pct", "ram", "disk")


def _downsample_history(rows: list[dict], t: float, *, window_s: int = HISTORY_WINDOW_S, max_pts: int = HISTORY_MAX_PTS) -> tuple[list[dict], int | None]:
    """对项目快照 snap["history"] 按主机保真降采样（#504）：
    - 先按 window_s（默认 24h）过滤并裁剪到 HISTORY_KEYS；
    - 所有主机点数均 <= max_pts 时原样返回 (recent, None)，零损失；
    - 任一主机点数超过 max_pts 时，仅对超限主机按 step = max(60, window_s // max_pts) 分桶：
      同桶内 ok!=False 正常点合并为 1 条（t 取桶末点，util/busy/mem 按同卡位、cpu_pct 与 disk 按同挂载点求 1 位小数均值，ram 取整型均值）；
      仅含 ok==False 的掉线桶保留 1 条 ok=False 断档点；每台主机始终保留最新 1 条原始采样。"""
    recent = [{k: x[k] for k in HISTORY_KEYS if x.get(k) is not None}
              for x in rows if x.get("t") is not None and t - x["t"] <= window_s]
    by_host: dict[str | None, list[dict]] = {}
    for x in recent:
        by_host.setdefault(x.get("host"), []).append(x)
    if not any(len(pts) > max_pts for pts in by_host.values()):
        return recent, None

    step = max(60, int(window_s // max_pts))
    out: list[dict] = []
    for h, pts in by_host.items():
        pts = sorted(pts, key=lambda x: x["t"])
        if len(pts) <= max_pts:
            out.extend(pts)
            continue
        buckets: dict[int, list[dict]] = {}
        for p in pts:
            buckets.setdefault(int(p["t"] // step), []).append(p)
        h_out: list[dict] = []
        for b in sorted(buckets):
            bpts = buckets[b]
            ok_pts = [p for p in bpts if p.get("ok") is not False]
            if not ok_pts:
                h_out.append({"t": bpts[-1]["t"], "host": h, "ok": False})
                continue
            agg: dict = {"t": ok_pts[-1]["t"], "host": h, "ok": True}
            for lk in ("util", "busy", "mem"):
                lists = [p[lk] for p in ok_pts if isinstance(p.get(lk), list) and p[lk]]
                if lists:
                    width = max(len(v) for v in lists)
                    avg_list = []
                    for i in range(width):
                        vals = [v[i] for v in lists if i < len(v) and v[i] is not None]
                        avg_list.append(round(sum(vals) / len(vals), 1) if vals else 0.0)
                    agg[lk] = avg_list
            cpus = [p["cpu_pct"] for p in ok_pts if p.get("cpu_pct") is not None]
            if cpus:
                agg["cpu_pct"] = round(sum(cpus) / len(cpus), 1)
            rams = [p["ram"] for p in ok_pts if p.get("ram") is not None]
            if rams:
                agg["ram"] = int(round(sum(rams) / len(rams)))
            disks = [p["disk"] for p in ok_pts if isinstance(p.get("disk"), dict) and p["disk"]]
            if disks:
                m_vals: dict[str, list[float]] = {}
                for d in disks:
                    for mp, val in d.items():
                        if val is not None:
                            m_vals.setdefault(mp, []).append(val)
                if m_vals:
                    agg["disk"] = {mp: round(sum(vs) / len(vs), 1) for mp, vs in m_vals.items()}
            h_out.append(agg)
        last = pts[-1]
        if h_out and h_out[-1]["t"] == last["t"]:
            h_out[-1] = last
        else:
            h_out.append(last)
        out.extend(h_out)
    out.sort(key=lambda x: x["t"])
    return out, step


HISTORY_MIN_GAP_S = 30


def _hist_gpu_active_mask(rec: dict, thresh: float, *, raw_util: bool = False) -> tuple[bool, ...]:
    """逐卡 GPU 活跃布尔掩码（_hist_gpu_active、_should_persist_hist 与 _compact_history_rows 共用唯一口径，#542/#889）：
    raw_util=True（按时计费临时实例，无 ka.sh 保活）优先看瞬时 util，避免 10 分钟滑窗 m10 与收紧后的空转窗口叠加延迟止损（#726）。"""
    if not rec.get("ok"):
        return ()
    vals = (rec.get("util") or rec.get("busy")) if raw_util else (rec.get("busy") or rec.get("util"))
    if not vals:
        return ()
    return tuple((u or 0) >= thresh for u in vals)


def _hist_gpu_active(rec: dict, thresh: float, *, raw_util: bool = False, idxs: list[int] | tuple[int, ...] | None = None) -> bool:
    """判断一条历史采样是否达到 GPU 活跃阈值（委托 _hist_gpu_active_mask 唯一口径，#542/#889）：
    idxs=None 检查整机任意卡；idxs 给定仅检查该任务绑定卡下标集合（任 1 张卡 >= thresh 即活跃）。"""
    mask = _hist_gpu_active_mask(rec, thresh, raw_util=raw_util)
    if not mask:
        return False
    if idxs is None:
        return any(mask)
    return any(mask[i] for i in idxs if 0 <= i < len(mask))


def _should_persist_hist(
    hist: list[dict],
    rec: dict,
    interval: float,
    *,
    gpu_idle_util: float | None = None,
    raw_util: bool = False,
) -> bool:
    """判断本轮单机采样是否应追加落盘到 SQLite history 表（写入防抖，#542/#511/#889）：
    - hist 中无该主机记录、ok 状态翻转、或任意单卡 GPU 活跃状态跨过 gpu_idle_util 阈值时立即落盘（避免吞掉多卡单任务活跃脉冲）；
    - 否则距该主机最后一条历史记录至少间隔 min(HISTORY_MIN_GAP_S, max(5, interval // 2)) 秒才落盘；
    - 跳过落盘时本轮内存 hist 仍照常保留 rec，不影响 _long_term、当前快照与下轮 cpu_ns 差分。"""
    hid = rec.get("host")
    last = next((x for x in reversed(hist) if x.get("host") == hid), None)
    if last is None:
        return True
    if bool(last.get("ok")) != bool(rec.get("ok")):
        return True
    if gpu_idle_util is not None and _hist_gpu_active_mask(rec, gpu_idle_util, raw_util=raw_util) != _hist_gpu_active_mask(last, gpu_idle_util, raw_util=raw_util):
        return True
    min_gap = min(HISTORY_MIN_GAP_S, max(5, int(interval) // 2))
    try:
        return float(rec["t"]) - float(last["t"]) >= min_gap
    except (KeyError, TypeError, ValueError):
        return True


def _compact_history_rows(
    rows: list[dict],
    t: float,
    *,
    keep_s: float,
    step: int,
    gpu_idle_util: float | None = None,
    raw_util_hosts: set[str] | frozenset[str] = frozenset(),
) -> list[dict]:
    """按主机最小步长 step 保真压实历史采样行（#542/#511/#889）：
    - 仅保留 t >= t - keep_s 的有效行；
    - 每台主机按 step 分桶保留同桶最新 1 条原始完整行（完整保留 cpu_ns/cpu_quota/ram/disk/busy/util/mem 等字段）；
    - 若同桶内任意单卡出现越过 gpu_idle_util 阈值的活跃点，按 (桶, 卡下标) 保留最新活跃点，避免多卡机上卡 0 忙把卡 1–3 的活跃脉冲压没；
    - 强制保留每台主机的 ok 状态翻转前后点与最新 2 条完整原始行。"""
    cutoff = t - keep_s
    by_host: dict = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        rt = r.get("t")
        if not isinstance(rt, (int, float)) or isinstance(rt, bool) or rt < cutoff:
            continue
        by_host.setdefault(r.get("host"), []).append(r)

    out: list[dict] = []
    step_eff = max(1, int(step))
    for hid, pts in by_host.items():
        pts.sort(key=lambda x: x["t"])
        n = len(pts)
        if n <= 2:
            out.extend(pts)
            continue
        use_raw = hid in raw_util_hosts
        keep_idx: set[int] = {n - 1, n - 2}
        bucket_last: dict[int, int] = {}
        bucket_active_last: dict[tuple[int, int], int] = {}
        for i, p in enumerate(pts):
            b = int(p["t"] // step_eff)
            bucket_last[b] = i
            if gpu_idle_util is not None:
                mask = _hist_gpu_active_mask(p, gpu_idle_util, raw_util=use_raw)
                for ci, act in enumerate(mask):
                    if act:
                        bucket_active_last[(b, ci)] = i
            if i > 0 and bool(p.get("ok")) != bool(pts[i - 1].get("ok")):
                keep_idx.add(i - 1)
                keep_idx.add(i)
        keep_idx.update(bucket_last.values())
        keep_idx.update(bucket_active_last.values())
        out.extend(pts[i] for i in sorted(keep_idx))
    out.sort(key=lambda x: x["t"])
    return out


def _maybe_compact_history(cfg: dict, hist: list[dict], project_key: str, t: float, rows_to_append: list[dict]) -> bool:
    """检测到项目历史（如旧超密 history.jsonl 迁移后）单机超密时，自动保真压实并单事务写回 SQLite（#542/#511）。
    正常密度立即返回 False 零开销；返回 True 表示已含本轮新行写库完成。"""
    keep_s = float(cfg["history_hours"]) * 3600.0
    step = max(HISTORY_MIN_GAP_S, min(int(cfg["interval"]), 60))
    per_host_limit = max(1200, int(keep_s // step) + 200)
    counts: dict = {}
    for x in hist:
        if isinstance(x, dict):
            h = x.get("host")
            counts[h] = counts.get(h, 0) + 1
    if not any(c > per_host_limit for c in counts.values()):
        return False

    gpu_idle_util = (cfg.get("alerts") or {}).get("gpu_idle_util")
    disk_rows = DB.read_history(project_key, since=t - keep_s)
    extra = list(rows_to_append)
    cur_seen = {(r.get("host"), r.get("t")) for r in extra if isinstance(r, dict)}
    for r in hist:
        if isinstance(r, dict) and r.get("t") == t and (r.get("host"), r.get("t")) not in cur_seen:
            extra.append(r)
            cur_seen.add((r.get("host"), r.get("t")))
    seen_tail = {(r.get("host"), r.get("t")) for r in disk_rows if isinstance(r, dict)}
    merged = list(disk_rows)
    for r in extra:
        if isinstance(r, dict) and (r.get("host"), r.get("t")) not in seen_tail:
            merged.append(r)
            seen_tail.add((r.get("host"), r.get("t")))
    raw_util_hosts = frozenset(h["id"] for h in cfg.get("hosts") or () if supports(host_caps(h), "gpu_idle_tight")[0])
    slim = _compact_history_rows(merged, t, keep_s=keep_s, step=step, gpu_idle_util=gpu_idle_util, raw_util_hosts=raw_util_hosts)
    if len(slim) >= len(merged) * 0.9:
        return False
    DB.replace_history(project_key, slim)
    hist[:] = slim
    return True


def _history(cfg: dict, snap: dict, state: dict, hist: list[dict], hist_path: Path | None, t: float, new_rows: list[dict] | None = None) -> None:
    """采样历史：写入内置 SQLite history 表（超密历史自动保真压实，否则增量追加并按 history_hours 索引裁剪，零全文件重写），
    长期的区间与每小时利用率（_long_term），快照里带近 24 小时的（超限时保真降采样）。"""
    project_key = str(cfg.get("id") or "") or (f"__path__:{hist_path.parent}" if hist_path is not None else "__anon__")
    rows_to_append = hist if new_rows is None else new_rows
    if not _maybe_compact_history(cfg, hist, project_key, t, rows_to_append):
        if rows_to_append:
            DB.append_history(project_key, rows_to_append, keep_s=cfg["history_hours"] * 3600, t=t, legacy_path=hist_path)
    _long_term(state, snap, hist, cfg, t)
    snap["history"], hist_step = _downsample_history(hist, t)
    if hist_step is not None:
        snap["history_step"] = hist_step
    else:
        snap.pop("history_step", None)


def _lanes(cfg: dict, snap: dict, state: dict, raw_by_host: dict, t: float, glob_snap: dict | None = None, *, ephs: list[dict] | None = None) -> tuple[dict, float]:
    """队列 → 车道与任务（每条队列一次 _lane），然后收拾状态（只为运行中的任务留进度采样、挂起记录留 3 天、见过分段的留 200 个）、
    全部完成的预计时刻、失败尝试。返回各计划项同类任务的 实际/估时（_groups 写进计划项）与收起的车道里最晚的一次活动（_no_work 用）。"""
    try:
        all_pm = pools()
    except ConfigError:
        all_pm = {}
    try:
        all_hs = PO.CF.all_hosts()
    except ConfigError:
        all_hs = []
    work = {"prog": state.setdefault("progress", {}),                # 运行中任务的进度采样
            "segs": state.setdefault("segments", {}),                # 多段任务：各运行中任务当前这一段从何时、第几步开始
            "multi": set(state.get("multiseg", [])),                 # 见过分段（进度回退或总步数变）的分组与任务名
            "prog_hist": state.setdefault("prog_hist", {}),          # 同类任务近期已完成进度档案（#980：偏斜识别与历史校验夹逼）
            "skew_alerts": {},                                       # (lane_id, cls) -> where 本轮待校验 progress_skew 候选
            "susp": state.setdefault("suspended", {}),               # 各任务被挂起的累计秒数：从耗时与速度里扣掉
            "shared_dead": state.setdefault("shared_dead", {}),      # 共享队列不可达去抖状态（#1265）：避开 worker 升级/拉起短暂间隙单轮误报 lock_dead
            "ratios": {},                                            # 计划项 → {同类名: 实际/估时}，任务里汇，计划项里取
            "running": set(),                                        # 运行中任务的 车道/任务 键
            "hcfg": {h["id"]: h for h in cfg["hosts"]},
            "worker_board_t": _valid_probe_ts((glob_snap or {}).get("generated")),
            "regs": (glob_snap or {}).get("regs") or [],
            "pool_map": all_pm,
            "all_hosts": all_hs,
            "wst": PV.by_host({e["id"]: e for e in (glob_snap or {}).get("hosts") or [] if e.get("id")})}   # 工作台快照里各台（共享车道按池内各台的状态合，_shared_view）
    stale_hosts = {h["id"] for h in snap["hosts"] if h.get("stale")}
    specs, quiet, snap["quiet"] = _lane_specs(cfg, raw_by_host, t, stale_hosts=stale_hosts)
    work["lane_host"] = {q["id"]: q.get("host") for q in specs}
    work["previous_nofit"] = state.pop("joint_nofit", {})
    work["joint_nofit"] = {}
    for q in specs:
        _lane(q, cfg, snap, raw_by_host, work, t)
    if work["joint_nofit"]:
        state["joint_nofit"] = work["joint_nofit"]
    # 先回填物理历史，再统一去重，避免混合车道把已归并的 done 任务重新补回来。
    _backfill_ephemeral_done(cfg, snap, work, t)
    _project_colab_pool_lanes(cfg, snap, work, t, ephs=ephs)
    _lane_dep_alerts(cfg, snap, work)
    _state_dir_dup_alerts(snap, work)
    _emit_skew_alerts(snap, work)
    for k in list(work["prog"]):                       # 只为运行中的任务保留进度采样
        if k not in work["running"]:
            del work["prog"][k]
    for k in list(work["segs"]):                       # 同步清理非运行任务的分段与上次进度记录，防止 state.json 长期累积
        if k not in work["running"]:
            del work["segs"][k]
    for k in list(work["susp"]):                       # 挂起记录留到任务结束后记完账（3 天足够）
        if t - work["susp"][k]["t"] > 3 * 86400:
            del work["susp"][k]
    active_shared = {q["id"] for q in specs if q.get("reg_shared")}
    for k in list(work["shared_dead"]):
        if k not in active_shared:
            del work["shared_dead"][k]
    _recompute_all_done_ts(snap, t)
    eph_hids = {hid for hid, hc in work["hcfg"].items() if host_caps(hc).source == "ephemeral"}
    snap["attempts"] = _attempts(snap, cfg["id"], t, eph_hids=eph_hids)
    state["multiseg"] = sorted(work["multi"])[-200:]
    if len(work["prog_hist"]) > 200:
        keep_cls = sorted(work["prog_hist"], key=lambda c: max((r.get("t", 0) for r in work["prog_hist"][c] or ()), default=0))[-200:]
        state["prog_hist"] = {c: work["prog_hist"][c] for c in keep_cls}
    return work["ratios"], quiet


def _project_colab_pool_lanes(cfg: dict, snap: dict, work: dict, t: float, *, ephs: list[dict] | None = None) -> None:
    """将项目主人当前有权访问的 Colab 池原生 SQLite 队列投影为统一项目车道与任务，
    并按 (host_id, job_name, attempt_id) 精准抑制物化单任务重复展示，保留同机空转租约与其他正常车道（#1169/P2-02）。"""
    from . import colabpool as CLP
    from . import users as U

    pid = str(cfg.get("id") or "")
    if not pid:
        return
    owner = U.owner_of(pid)
    # 复用单次采集的 ephs 或只读缓存，绝不二次调 EP.project_hosts() 推进状态（P2-09）
    eph_recs = list(ephs) if ephs is not None else [r for r in EP._load_all_cached() if r.get("project") == pid]
    pool_hosts, cp_lanes, cp_jobs, mat_targets = CLP.project_lanes_and_jobs(
        pid,
        owner=owner,
        groups=list(cfg.get("groups") or []),
        auto_groups=bool(cfg.get("auto_groups")),
        eph_recs=eph_recs,
        t=t,
    )
    if mat_targets:
        CLP.strip_materialized_lanes(snap, mat_targets, eph_recs=eph_recs, running_keys=work["running"])
    if not cp_lanes:
        return
    existing_hids = {h["id"] for h in snap["hosts"]}
    for ph in pool_hosts:
        if ph["id"] not in existing_hids:
            snap["hosts"].append(ph)
            existing_hids.add(ph["id"])
        work["hcfg"].setdefault(ph["id"], ph)
    snap["lanes"].extend(cp_lanes)
    snap["jobs"].extend(cp_jobs)
    add_pool_failures(snap, pid)
    for j in cp_jobs:
        if j["status"] == "running":
            work["running"].add(f"{j['lane']}/{j['id']}")


def _prune_out_of_scope_hosts(snap: dict, pid: str | None = None, glob_snap: dict | None = None) -> None:
    """仅在范围外主机仍有未完成车道、跨机在跑/排队任务、全局 worker 状态中的本项目运行中任务（含单元申请 slot），
    或在用主机因探针失败未读到车道状态（missing 且非 returned）时保留在 snap['hosts'] 中，
    彻底清除已确认无活跃任务的历史僵尸主机及其孤儿车道（#417、#431）。"""
    active_job_hosts = {
        ln["host"] for ln in snap["lanes"]
        if ln.get("host") and (ln.get("unfinished") or (ln.get("missing") and not ln.get("returned")))
    }
    active_job_hosts |= {j["host"] for j in snap["jobs"] if j.get("host") and j.get("status") in ("running", "queued")}
    if pid and glob_snap:
        for e in glob_snap.get("hosts") or []:
            if e.get("id") and any(j.get("project") == pid for j in (e.get("status") or {}).get("running") or []):
                active_job_hosts.add(str(e["id"]))
    drop = {h["id"] for h in snap["hosts"]
            if h.get("out_of_scope") and not h.get("pool") and caps_of_entry(h).source != "ephemeral" and h["id"] not in active_job_hosts}
    if not drop:
        return
    snap["hosts"] = [h for h in snap["hosts"] if h["id"] not in drop]
    snap["lanes"] = [ln for ln in snap["lanes"] if ln.get("host") not in drop]
    snap["history"] = [x for x in snap.get("history", []) if x.get("host") not in drop]
    snap["alerts"] = [a for a in snap["alerts"]
                      if not any(a["key"] == f"host_down:{hid}" or a["key"].startswith(f"host_down:{hid}:")
                                 or a["key"].startswith(f"disk_low:{hid}:") or a["key"].startswith(f"host_expiring:{hid}:")
                                 for hid in drop)]


def _state_dir_dup_alerts(snap: dict, work: dict) -> None:
    """采集侧兜底告警（#314）：同一项目同文件系统域内若有 2 条及以上不同 (root, queue) 的未归还活跃车道共用同一规整 state_dir，
    产出 state_dir_dup:<norm_state_dir> 告警（to='agent'），提醒摘除多余登记或修改清单旁 .env 中的 QUEUE_STATE。"""
    hcfg = work["hcfg"]
    by_dir: dict[tuple[tuple, str], dict[str, dict]] = {}
    for ln in snap["lanes"]:
        if ln.get("returned") or ln.get("type") == "ephemeral" or not ln.get("state_dir"):
            continue
        hid = ln.get("host") or ""
        hc = hcfg.get(hid)
        if hc and hc.get("worker_home"):
            scope = home_key(hc)
        elif hc and host_caps(hc).home[0] == "local":
            scope = ("host", str(hid), "")
        else:
            scope = ("shared", "")
        st_norm = path_key(ln["state_dir"])
        lp = list_key(ln["root"], ln["queue"]) if ln.get("root") and ln.get("queue") else str(ln.get("id") or "")
        by_dir.setdefault((scope, st_norm), {}).setdefault(lp, ln)
    seen_st: set[str] = set()
    for (scope, st_norm), items in by_dir.items():
        if len(items) < 2:
            continue
        uniq = list(items.values())
        who = "、".join(
            f"{(hcfg.get(ln['host']) or {}).get('label', ln['host'])} {ln['label']}"
            + (f"（{list_path(ln['root'], ln['queue'])}）" if ln.get("root") and ln.get("queue") else "")
            for ln in uniq
        )
        key = f"state_dir_dup:{st_norm}" if st_norm not in seen_st else f"state_dir_dup:{st_norm}:{scope[1]}"
        seen_st.add(st_norm)
        snap["alerts"].append(alert(
            key, "agent",
            i18n.Notice(f"检测到 {len(uniq)} 条不同车道共用同一状态目录 {norm_path(uniq[0]['state_dir'])}：{who}。"
                        f"共用状态目录会导致 current 与完成标记互相覆盖、时间线重复显示，请用 labmon worker rm 摘除多余登记，或修改清单旁 .env 中的 QUEUE_STATE 后重新登记",
                        "notify.state_dir_dup", {"count": len(uniq), "path": norm_path(uniq[0]["state_dir"])}),
        ))


def _row_gpu_count(r: dict) -> int | None:
    """从 running/done/SQLite usage 行按真实上游契约提取占卡数（#889 PR3）：
    真实 usage_rec / done[] 中 r['gpu'] 为字符串卡型名，卡数存于 len(gpus) / ngpu / len(g) / gpu_n；仅 int 时兼容旧字段。"""
    if not isinstance(r, dict):
        return None
    gpus = r.get("gpus")
    if isinstance(gpus, list):
        return len(gpus)
    ngpu = r.get("ngpu")
    if isinstance(ngpu, int) and not isinstance(ngpu, bool) and ngpu >= 0:
        return ngpu
    g_list = r.get("g")
    if isinstance(g_list, list):
        return len(g_list)
    gn = r.get("gpu_n")
    if isinstance(gn, int) and not isinstance(gn, bool) and gn >= 0:
        return gn
    g_raw = r.get("gpu")
    if isinstance(g_raw, int) and not isinstance(g_raw, bool) and g_raw >= 0:
        return g_raw
    return None


def _pick_best_job_row(rows: list[dict], lroot: str | None, lqueue: str | None, *, t_key: str = "t0") -> dict | None:
    """在同项目同名候选记录中按 (root, queue) 精确过滤并取最新一条（唯一实现，#889/#980）。"""
    if not rows:
        return None
    if lroot and lqueue:
        exact: list[dict] = []
        unscoped: list[dict] = []
        for r in rows:
            rr, rq = r.get("root"), r.get("queue")
            if rr and rq:
                if same_list({"root": rr, "jobs": rq}, lroot, lqueue):
                    exact.append(r)
            else:
                unscoped.append(r)
        if exact:
            rows = exact
        elif unscoped:
            rows = unscoped
        else:
            return None
    return max(rows, key=lambda r: float(r.get(t_key) or r.get("t1") or r.get("t") or 0))


def _find_running_worker_job(j: dict, pid: str, work: dict, cand_hids: list[str],
                             lroot: str | None, lqueue: str | None) -> tuple[str | None, dict | None, dict | None]:
    """按候选主机顺序与 (root, queue) 从 work['wst'] 定位运行中 worker 记录（唯一实现，#889/#980）。"""
    wst = work.get("wst") or {}
    for hid in cand_hids:
        we = wst.get(hid)
        if not isinstance(we, dict):
            continue
        st = we.get("status")
        if not isinstance(st, dict):
            continue
        cands = [
            r for r in list(st.get("running") or ()) + list(st.get("external") or ())
            if isinstance(r, dict) and r.get("project") == pid and r.get("name") == j.get("id")
        ]
        hit = _pick_best_job_row(cands, lroot, lqueue, t_key="t0")
        if hit is not None:
            return hid, we, hit
    return None, None, None


def _enrich_job_gpu(j: dict, ng: int | None, q: dict, lane: dict, pid: str, work: dict,
                    plan: dict | None = None) -> str | None:
    """将运行中与历史任务的多卡占用及逐卡显存字段合入项目页 snap['jobs']（唯一实现，#889）；
    运行中任务若命中工作台主机，返回命中的真实执行主机 ID 供 _job_times 核对混型号 GPU。"""
    wst = work.get("wst") or {}
    lroot, lqueue = lane.get("root") or q.get("root"), lane.get("queue") or q.get("jobs")
    cand_hids: list[str] = []
    for hid in [j.get("host"), q.get("host"), *(lane.get("consumers") or ())]:
        if hid and str(hid) not in cand_hids:
            cand_hids.append(str(hid))

    exec_host: str | None = None
    if j.get("status") == "running":
        matched_hid, matched_e, matched_j = _find_running_worker_job(j, pid, work, cand_hids, lroot, lqueue)
        if matched_j is not None:
            exec_host = matched_hid
            if lane.get("joint") and matched_j.get("joint") == lane["joint"] and matched_j.get("pool"):
                j.update(exec_pool=matched_j["pool"], host=matched_hid)
            if DB.row_attempt_id(matched_j):
                j.setdefault("attempt_id", matched_j["attempt_id"])
            info_gpus = (((matched_e or {}).get("status") or {}).get("info") or {}).get("gpus") or []
            uuid_to_i = {
                str(g["uuid"]): g["i"]
                for g in info_gpus
                if isinstance(g, dict) and g.get("uuid") and g.get("i") is not None
            }
            raw_gpus_val = matched_j.get("gpus")
            raw_gpus = [u for u in (raw_gpus_val or []) if u is not None] if isinstance(raw_gpus_val, list) else []
            mapped = [uuid_to_i[str(u)] if str(u) in uuid_to_i else u for u in raw_gpus]
            if mapped and all(isinstance(x, int) and not isinstance(x, bool) for x in mapped):
                mapped = sorted(mapped)
            if mapped:
                j["gpus"] = mapped
            gn = matched_j.get("gpu_n")
            orig_ng = matched_j.get("ngpu")
            if not (isinstance(orig_ng, int) and not isinstance(orig_ng, bool) and orig_ng >= 0):
                orig_ng = ng if (isinstance(ng, int) and not isinstance(ng, bool) and ng >= 0) else None
            if isinstance(gn, int) and not isinstance(gn, bool) and gn >= 0:
                j["gpu_n"] = max(gn, len(raw_gpus_val) if isinstance(raw_gpus_val, list) else 0, orig_ng or 0)
            elif isinstance(raw_gpus_val, list):
                j["gpu_n"] = max(len(raw_gpus_val), orig_ng or 0)
            u = cast(dict, matched_j.get("use")) if isinstance(matched_j.get("use"), dict) else {}
            if isinstance(u.get("vram"), (int, float)) and not isinstance(u.get("vram"), bool):
                j["vram"] = u["vram"]
            if isinstance(u.get("vram_peak"), (int, float)) and not isinstance(u.get("vram_peak"), bool):
                j["vram_peak"] = u["vram_peak"]
            if isinstance(u.get("vram_card_peak"), (int, float)) and not isinstance(u.get("vram_card_peak"), bool):
                j["vram_card_peak"] = u["vram_card_peak"]
            vb = u.get("vram_by")
            if isinstance(vb, dict) and vb:
                mapped_vb = {
                    str(uuid_to_i.get(str(k), k)): v
                    for k, v in vb.items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                }
                if mapped_vb:
                    j["vram_by"] = mapped_vb
    elif j.get("status") in ("done", "failed"):
        done_cands: list[dict] = []
        for hid in cand_hids:
            we = wst.get(hid)
            if not isinstance(we, dict):
                continue
            for r in we.get("done") or []:
                if isinstance(r, dict) and r.get("project") == pid and r.get("name") == j.get("id"):
                    done_cands.append(r)
        hit = _pick_best_job_row(done_cands, lroot, lqueue, t_key="t1")
        if hit is None:
            uc = work.get("usage_done")
            if uc is None:
                uc = {}
                try:
                    for uh, ur in DB.query_usage(project=pid, st_in=("done", "failed")):
                        nm = ur.get("n") or ur.get("name")
                        if nm:
                            uc.setdefault(str(nm), []).append((str(uh), ur))
                except Exception:  # noqa: BLE001 — 单测未初始化 DB 时安全跳过
                    pass
                work["usage_done"] = uc
            urows = uc.get(str(j.get("id") or "")) or []
            if urows:
                cand_set = set(cand_hids)
                pref_rows = [r for uh, r in urows if uh in cand_set]
                hit = _pick_best_job_row(pref_rows, lroot, lqueue, t_key="t") if pref_rows else None
                if hit is None:
                    hit = _pick_best_job_row([r for _, r in urows], lroot, lqueue, t_key="t")
        if hit is not None:
            if DB.row_attempt_id(hit) and hit.get("t1", hit.get("t")) == j.get("end_ts"):
                j.setdefault("attempt_id", hit["attempt_id"])
            if isinstance(hit.get("vram_peak"), (int, float)) and not isinstance(hit.get("vram_peak"), bool):
                j["vram_peak"] = hit["vram_peak"]
            if isinstance(hit.get("vram_card_peak"), (int, float)) and not isinstance(hit.get("vram_card_peak"), bool):
                j["vram_card_peak"] = hit["vram_card_peak"]
            gcnt = _row_gpu_count(hit)
            if j.get("gpu_n") is None and gcnt is not None:
                j["gpu_n"] = gcnt

    if j.get("gpu_n") is None:
        if isinstance(ng, int) and not isinstance(ng, bool) and ng >= 0:
            j["gpu_n"] = ng
        elif isinstance(j.get("gpus"), list):
            j["gpu_n"] = len(j["gpus"])
        elif isinstance(plan, dict) and isinstance(plan.get("gpus"), list):
            j["gpu_n"] = len(plan["gpus"])
    return exec_host


def _lane_location(where: str) -> str:
    """只翻译自动编号的车道，保留主机名与自定义标签。"""
    match = re.search(r"(?<!\S)车道 (\d+)\b", where)
    if not match:
        return where
    return i18n.notice("lane_at", prefix=where[:match.start()], number=match[1], suffix=where[match.end():])


def _verify_alert(q: dict, job: str, where: str, pid: str) -> dict:
    queue = q.get("jobs")
    retry = f"labmon queue retry {q['host']} {queue} --project {pid} --job {job}"
    return alert(f"verify:{pid}:{q['id']}:{job}", "agent",
                 i18n.notice("verify", queue=queue, job=job, where=_lane_location(where), retry=retry))


def _failure_alert(j: dict, lane: dict, key: str, where: str, pid: str, *, detail: str | None = None, tail: str = "") -> dict:
    """物理机和原生池共用失败提示，保留车道归属供物化去重与成员裁剪。"""
    name = j["id"]
    host = lane["host"]
    if detail is None:
        queue = lane.get("queue") or "<清单>"
        detail = f"；要重跑请执行 labmon queue retry {host} {queue} --project {pid} --job {name}"
    reason = f"任务被终止（退出码 {j['killed']}）" if j.get("killed") else "任务失败"
    text = f"{reason}：{name}（{where}）{detail}{tail}"
    msg = i18n.Notice(text, "notify.killed" if j.get("killed") else "notify.failed",
                      {"job": name, "where": _lane_location(where), "code": j.get("killed")})
    return alert(key, "agent", msg) | {
        "host": host, "lane": lane["id"], "job": name,
    }


def add_pool_failures(snap: dict, pid: str) -> None:
    """物化归并完成后按可见的原生尝试补告警，重建成员视图时保留已有升级状态。"""
    lanes = {ln["id"]: ln for ln in snap["lanes"] if ln.get("type") == "colab_pool"}
    if not lanes:
        return
    alerts = snap.setdefault("alerts", [])
    seen = {a.get("key") for a in alerts}
    for j in snap["jobs"]:
        lane = lanes.get(j.get("lane"))
        if lane and j.get("status") == "failed":
            key = F.alert_key(j, lane, {})
            if key not in seen:
                alerts.append(_failure_alert(j, lane, key, lane["id"], pid) | {"pool_id": lane["host"]})
                seen.add(key)


def _lane_job(j: dict, ng: int | None, q: dict, lane: dict, cfg: dict, work: dict, alerts: list[dict],
              t: float, where: str, host_ok: bool, hp: dict | None, plans: dict,
              host_art: str | None, host_is_eph: bool, host_storage: list[dict] | None) -> None:
    """单条任务归组、耗时/进度推演、用卡与显存补全及失败告警（从 _lane 纯拆分，#897/#980）。"""
    j["lane"] = q["id"]
    if host_art and not j.get("artifact_dir"):
        j["artifact_dir"] = host_art
    away = j.pop("where", None)                    # current 里放行的主机（#95）：清单搬走前那台放的，那台接着跑完手上这几格
    if j["status"] == "running" and away and away != q["host"]:
        j["host"] = away                           # 运行中的这一格在哪台跑（#100）：车道仍按登记，项目页把它画到那台、标「在 X 上跑完」
    j["hold"] = is_hold(j["id"])
    j["group"] = None if j["hold"] else _group_of(j["id"], cfg["groups"], cfg["auto_groups"])
    if j["status"] == "failed":
        raw = ((hp or {}).get("queues") or {}).get(q["id"]) or {}
        failed_key = F.alert_key(j, lane, raw)
    exec_host = _enrich_job_gpu(j, ng, q, lane, cfg["id"], work, plan=plans.get(j["id"]))
    _job_times(j, q["id"], cfg["id"], cfg["alerts"], work, alerts, t, where, fresh=host_ok, exec_host=exec_host)
    if j["status"] == "failed":
        art = j.get("artifact_dir")
        lane_hc = work["hcfg"].get(q["host"])
        can_retry = supports(host_caps(lane_hc), "job_retry")[0] if lane_hc is not None else (q["type"] != "ephemeral")
        if q["type"] == "ephemeral" or not can_retry:
            why = f"：{j['fail_reason']}" if j.get("fail_reason") else ""
            grace_until = (hp or {}).get("grace_until") if host_ok else None
            grace_s = ""
            if grace_until is not None and float(grace_until) > t:
                grace_s = f"；实例正处于失败保修窗（剩余约 {fmt_dur(float(grace_until) - t)}，可原地接管修 bug 或点「停止实例」提前止损）"
            hp_storage = (hp or {}).get("storage")
            vol = EP.artifact_vol(art, hp_storage) if art else None
            art_text = EP.artifact_vol_text(art, hp_storage) if art else ""
            if art_text and not grace_s and vol and vol["persistent"]:
                tail = f"；产物目录 {art_text}（确认旧实例已离线后可在新实例从 ckpt/latest.pt 续跑）"
            elif art_text:
                tail = f"；产物目录 {art_text}"
            else:
                tail = ""
            alerts.append(_failure_alert(j, lane, failed_key, where, cfg["id"], detail=why + grace_s + tail))
        else:
            art_tail = f"；产物目录 {EP.artifact_vol_text(art, host_storage)}" if (host_is_eph and art) else ""
            alerts.append(_failure_alert(j, lane, failed_key, where, cfg["id"], tail=art_tail))


def summarize_lane_jobs(
    lane: dict[str, Any],
    jobs: Sequence[Mapping[str, Any]],
    *,
    ngpu_by_idx: Sequence[int | None] | None = None,
    plans: Mapping[str, Any] | None = None,
) -> int:
    """按车道内当前任务列表重算车道聚合计数与 ETA 字段（唯一实现，供 _lane 与 strip_materialized_lanes 共用，R4 P2-1）。"""
    unfinished = sum(j.get("status") in ("running", "queued") for j in jobs)
    running_n = sum(j.get("status") == "running" for j in jobs)
    if ngpu_by_idx is not None:
        pl_map = plans or {}
        # 未完成里不用卡的（#73、#312）：占位任务（hold）、清单行声明不用卡（ngpu == 0，复用 worker.queue.hints），
        # 或 worker 推演里这一条用哪几张卡写的是 []（在跑的是开跑时分到的卡，排队的是推演里 place 选的）。
        # 其余（清单未声明不用卡且推演里没有的：排不上、不归 worker 管、worker 不在）照旧当要卡；gpu_idle 只数要卡的
        no_gpu = sum(
            j.get("status") in ("running", "queued") and (
                bool(j.get("hold")) or ng == 0 or (pl_map.get(str(j.get("id") or "")) or {}).get("gpus") == []
            )
            for j, ng in zip(jobs, ngpu_by_idx)
        )
    else:
        no_gpu = sum(
            j.get("status") in ("running", "queued") and not job_needs_gpu(j)
            for j in jobs
        )
    ends = [j.get("eta_ts") for j in jobs if j.get("status") in ("running", "queued")]
    lane["holding"] = any((bool(j.get("hold")) or j.get("suspended")) and j.get("status") == "running" for j in jobs)
    lane["has_hold"] = any(bool(j.get("hold")) and j.get("status") in ("running", "queued") for j in jobs)
    lane["overrun"] = any(j.get("overrun_min") for j in jobs)     # 当前任务已超估时：本车道完成时间偏早
    # 临时主机还在准备（provisioning/staging/grace，#576）：这条车道的完成时刻未知，项目级“全部完成”也跟着未知
    lane["prep"] = any(j.get("status") == "running" and not EP.is_running_phase(j.get("phase")) for j in jobs)
    lane.update(
        total=len(jobs),
        done=sum(j.get("status") == "done" for j in jobs),
        failed=sum(j.get("status") == "failed" for j in jobs),
        unfinished=unfinished,
        no_gpu=no_gpu,
        eta_ts=max(cast(list[float], ends)) if unfinished and None not in ends and not lane.get("paused") else None,   # 有推演不出的（stuck）就不写
    )
    if "running_n" in lane:
        lane["running_n"] = running_n
    _dep_pending(lane, jobs)
    if "running" in lane and isinstance(lane["running"], int):
        lane["running"] = running_n
    if "queued" in lane and isinstance(lane["queued"], int):
        lane["queued"] = sum(j.get("status") == "queued" for j in jobs)
    if lane.get("paused") or not unfinished:
        lane.pop("eta_reasons", None)
    eh = None if (lane.get("paused") or not unfinished or lane.get("prep") or lane.get("eta_ts") is None) else clean_eta_hi(lane.get("eta_hi"), lane["eta_ts"])
    if eh is not None:
        lane["eta_hi"] = eh
    else:
        lane.pop("eta_hi", None)
    return unfinished


def _lane(q: dict, cfg: dict, snap: dict, raw_by_host: dict, work: dict, t: float) -> None:
    """一条队列：按它的类型解析成车道与任务（QUEUE_PARSERS），各任务的归组与时间（_job_times），车道的汇总（总数、完成、未完成、预计完成）；
    已归还主机的队列由别的主机代读或冻在归还前；失败、队列进程不在、借用约定或外租到期截止挡住不会再放（host_cut）、归还后还有任务没跑完的告警。"""
    alerts, hcfg = snap["alerts"], work["hcfg"]
    src = q.get("read_via") or q["host"]                 # 实际读数据的主机（已归还的经共享盘由别的主机代读）
    hp = raw_by_host.get(src)
    raw: DB.JsonRow | None = ((hp or {}).get("queues") or {}).get(q["id"])
    host_ok = next((x["ok"] and not x.get("stale") for x in snap["hosts"] if x["id"] in (src, q["host"])), False)     # 只替池代读的主机不在快照里：看池那张卡
    returned = hcfg[q["host"]]["returned"]
    where = f"{hcfg[q['host']]['label']} {q['name']}"     # 告警里指明车道：主机名 + 车道名
    lane = {"id": q["id"], "label": q["name"], "host": q["host"], "type": q["type"], "stale": not host_ok and not returned and q["type"] != "ephemeral",
            **({"done_lane": True} if q.get("done_lane") else {})}
    if not q["discover"]:                                  # 页面按 root、queue 认 worker 事件（等待原因、队列结束）属于哪条车道
        lane.update(root=q.get("root"), queue=q.get("jobs"))
    if returned:
        lane.update(returned=returned, read_via=q.get("read_via"))
        if not q.get("read_via"):
            lane["frozen_at"] = hp["t"] if hp and hp.get("t") else None   # 归还前最后一次采到的时刻
    if q.get("joint"):
        lane["joint"] = q["joint"]["id"]
    if raw is None:
        lane.update(missing=True, alive=False, total=0, done=0, unfinished=0)
        snap["lanes"].append(lane)
        return
    if returned and not q.get("read_via"):
        raw = dict(raw, lock_alive=False, worker=None, current=[dict(c, alive=False) for c in raw.get("current") or []])
    if q["discover"] and raw.get("discovered"):
        lane.update(root=raw["discovered"].get("root"), queue=raw["discovered"].get("jobs"))
    tz_off = (hp or {}).get("tz_offset")
    raw_in = dict(raw, tz_offset=tz_off) if (tz_off is not None and raw.get("tz_offset") is None) else raw
    info, jobs = QUEUE_PARSERS[q["type"]](raw_in, t)
    if (hp or {}).get("sync_cached"):
        lane["sync_cached"] = True
    for field in ("retry_seq", "state_id", "initial_ids", "marker_identity", "jobs_err"):
        if field in raw:
            lane[field] = raw[field]
    if raw.get("fs_skew"):
        info["fs_skew"] = raw["fs_skew"]
    lane.update(info)
    if not lane.get("managed") and q.get("reg_live") and not returned and worker_on(work["wst"].get(q["host"])):
        # 登记在这台（或正搬过来）、这台 worker 进程在（#614）：状态慢（#599）、登记刚搬来状态还没跟上都算在管，不是队列进程不在；
        # 锁只有 PID，可能是别的容器写的（共享模式各台认领都改写它，整条搬家后留着原主机的），这里不凭它下结论
        lane["managed"] = True
    sv = _shared_view(q, work["wst"], t, regs=work.get("regs"), project=cfg["id"],
                      pool_map=work.get("pool_map"), all_hosts=work.get("all_hosts")) if q.get("reg_shared") else None
    if sv is not None:                               # 算力池共享队列（#581）：池内各台逐行认领，一条逻辑车道；预计时刻按各台 plan 合（在跑的取所在那台，积压只有推演机推）
        _apply_shared_view(q, lane, jobs, sv, cfg, work)
    else:
        from . import overview as OV
        entry = work["wst"].get(q["host"]) or {}
        _private_plan(lane, jobs, entry, cfg["id"])
        OV.clean_renew_lane(lane, entry)
        wk_bd = (raw_in.get("worker") or {}).get("bad_deps")
        if not lane.get("paused") and wk_bd:
            work.setdefault("bad_deps", {})[q["id"]] = wk_bd
    if not lane.get("stale") and not lane.get("paused") and not lane.get("sync_cached") and not raw.get("jobs_err"):
        _joint_limits(dict(q, project=cfg["id"]), lane, jobs, raw, work, alerts, t)
    if lane.get("held") and not lane.get("paused") and not any(j["status"] == "running" for j in jobs):
        lane["paused"] = lane["waiting"]          # 被临时指令挡住（drain、本项目暂停、续租截止、约定归还）：按暂停算，不报空转（约定归还/外租截止挡住的另报 host_cut）
    if not lane.get("paused") and not returned:
        _par_hint(q, lane, cfg, work, alerts, where)
    if lane.get("cpu_wait"):                     # 队首一直因 CPU 被挡满 10 分钟（阈值在 worker）：只报给这条车道的项目
        alerts.append(alert(f"cpu:{q['id']}", "agent", i18n.Notice(
            f"{where} 因 CPU 被挡 {lane['cpu_wait'] // 60} 分钟：{lane['waiting']}", "notify.cpu_blocked",
            {"where": _lane_location(where), "minutes": lane["cpu_wait"] // 60})))
    lane["started"] = "activity" not in raw or raw["activity"] is not None   # 从没启动过（预先登记的队列）
    plans = {j["id"]: j.get("plan") for j in jobs}      # worker 推演里的这一条（_job_times 取走，_queued_times 还要按车道排）
    ngpu_by_idx = [j.pop("ngpu", None) for j in jobs]   # 清单行声明的用卡数（#312，转由 _enrich_job_gpu 统一规约写入 gpu_n）
    host_art = (work["hcfg"].get(q["host"]) or {}).get("artifact_dir")
    host_is_eph = bool(work["hcfg"].get(q["host"]) and host_caps(work["hcfg"][q["host"]]).source == "ephemeral")
    host_storage = (work["hcfg"].get(q["host"]) or {}).get("storage") or (hp or {}).get("storage")
    for j, ng in zip(jobs, ngpu_by_idx):
        _lane_job(j, ng, q, lane, cfg, work, alerts, t, where, host_ok, hp, plans, host_art, host_is_eph, host_storage)
    for j in jobs if sv is not None else ():
        if j.get("verify"):                           # 待核验（#581）：只给实验会话，不进红色告警计数；同一行几台都看见也只有这一个 key
            alerts.append(_verify_alert(q, j["id"], where, cfg["id"]))
    _queued_times(jobs, plans, t, cfg["id"], lane.get("par") or 1, exact=sv is not None or bool(lane.get("plan_version")))
    snap["jobs"].extend(jobs)
    work["running"] |= {f"{q['id']}/{j['id']}" for j in jobs if j["status"] == "running"}
    unfinished = summarize_lane_jobs(lane, jobs, ngpu_by_idx=ngpu_by_idx, plans=plans)
    snap["lanes"].append(lane)
    cut_a = (
        host_cut_alert(q, where, unfinished, lane["waiting"], next(x for x in snap["hosts"] if x["id"] == q["host"]), hcfg[q["host"]])
        if (not returned and lane.get("held") == "deadline" and unfinished) else None
    )
    dead_cond = bool(
        not returned and cut_a is None and host_ok and unfinished
        and not lane["alive"] and not lane["managed"] and lane["started"] and not lane.get("paused")
    )
    suppressed = (
        _shared_lock_dead_suppressed(q, lane, sv, work, cfg, t, dead_cond=dead_cond, host_ok=host_ok)
        if (sv is not None and not returned) else False
    )
    if returned:
        if sv is not None:
            work.setdefault("shared_dead", {}).pop(q["id"], None)
        if unfinished:
            left = f"{hcfg[q['host']]['label']} 已归还，{q['name']} 还有 {unfinished} 个任务没跑完"
            # key 带主机与归还时刻（#129）：搬到别的主机、那台又还掉是新的一件；归还期间不变
            alerts.append(alert(f"returned_unfinished:{q['id']}:{q['host']}:{int(returned)}", "both",
                                f"{left}：把这条清单 labmon worker add 到别的在用主机（车道跟着登记走，monitor.toml 不用改）",
                                i18n.notice("returned", host=hcfg[q["host"]]["label"], queue=_lane_location(q["name"]), count=unfinished)))
    elif cut_a is not None:
        alerts.append(cut_a)
    elif dead_cond and not suppressed and not any(j.get("nofit_reason") == "no_consumer" for j in jobs):
        alerts.append(_lock_dead_alert(q, lane, where, unfinished))


def _lock_dead_alert(q: dict, lane: dict, where: str, unfinished: int) -> dict:
    """构造 lock_dead 告警（唯一实现，#129/#1265）：
    - key 保留已有契约：存在有效锁 PID 时带 :<pid>，否则不带；
    - 文案绝不裸露 PID None，并区分共享队列、worker 托管队列与传统 gpu_queue.sh 锁进程。"""
    raw_pid = lane.get("pid")
    pid = raw_pid if (raw_pid and not isinstance(raw_pid, bool) and str(raw_pid).strip()) else None
    key = f"lock_dead:{q['id']}" + (f":{pid}" if pid is not None else "")
    if lane.get("shared") or q.get("reg_shared"):
        msg = f"{where} 当前没有在线 worker 托管该共享队列，还有 {unfinished} 个任务没跑"
    elif pid is not None:
        msg = f"{where} 的队列进程不在（PID {pid}），还有 {unfinished} 个任务没跑"
    elif q.get("reg") or q.get("reg_live"):
        msg = f"{where} 的托管 worker 未运行，还有 {unfinished} 个任务没跑"
    else:
        msg = f"{where} 的队列进程不在，还有 {unfinished} 个任务没跑"
    return alert(key, "agent", i18n.Notice(msg, "notify.lock_dead", {"where": _lane_location(where), "count": unfinished}))


def _shared_pool_relaunching(q: dict, sv: dict, work: dict, t: float) -> float | None:
    """返回共享队列所属池成员主机在 SHARED_DEAD_GRACE_S 宽限窗内经 overview.relaunch 成功拉起的最新时间戳，无则返回 None（#1265）。"""
    relaunch_map = work.get("relaunch")
    if relaunch_map is None:
        raw = load_json(state_dir() / "relaunch.json", {})
        relaunch_map = raw if isinstance(raw, dict) else {}
        work["relaunch"] = relaunch_map
    if not relaunch_map:
        return None
    pid = q.get("reg_shared")
    cands: set[str] = set(sv.get("consumers") or ())
    pm = work.get("pool_map") or {}
    if pid and pid in pm:
        cands.update(str(h) for h in (pm[pid].get("hosts") or ()) if h)
    latest: float | None = None
    for hid in cands:
        rec = relaunch_map.get(hid)
        if not isinstance(rec, dict) or rec.get("rc") != 0:
            continue
        rt = rec.get("t")
        if isinstance(rt, (int, float)) and not isinstance(rt, bool):
            rt_f = float(rt)
            # overview.relaunch 以 round(time.time()) 落盘，允许至多 5 秒并发/取整超前
            if -5.0 <= t - rt_f < SHARED_DEAD_GRACE_S and (latest is None or rt_f > latest):
                latest = rt_f
    return latest


def _shared_lock_dead_suppressed(
    q: dict,
    lane: dict,
    sv: dict,
    work: dict,
    cfg: dict,
    t: float,
    *,
    dead_cond: bool,
    host_ok: bool,
) -> bool:
    """共享队列 lock_dead 去抖状态机（#1265）：
    - 池内有在线 worker（sv['up']）或因非成员阻挡托管（lane['managed']）时清零不可达计时，并记录是否处于新鲜在线态（sv['fresh_up']）；
    - 从新鲜在线态进入不可达，或失联期间发生更新的 overview.relaunch 成功拉起（latest_rt > rec['relaunch_t']）时，
      均按 SHARED_DEAD_GRACE_S 宽限（连续至少 2 轮且满窗）再报 lock_dead；同一次拉起仅记一次，超窗仍未上线照报；
    - 新联合清单有在线候选时从登记起等 joint_scope 同步；其余从未在线或由慢转停且无新拉起的队列立即告警。"""
    sdead = work.setdefault("shared_dead", {})
    qid = q["id"]
    rec = sdead.get(qid)
    if not isinstance(rec, dict):
        rec = {}
        sdead[qid] = rec
    if sv.get("up") or lane.get("managed"):
        rec.pop("down_since", None)
        rec.pop("down_n", None)
        if sv.get("fresh_up"):
            rec["was_fresh"] = True
            rec["fresh_t"] = t
        else:
            rec["was_fresh"] = False
        return False
    if not dead_cond:
        if host_ok:
            rec.pop("down_since", None)
            rec.pop("down_n", None)
        return False
    prev_rt = rec.get("relaunch_t")
    prev_rt_f = float(prev_rt) if isinstance(prev_rt, (int, float)) and not isinstance(prev_rt, bool) else 0.0
    latest_rt = _shared_pool_relaunching(q, sv, work, t)
    if latest_rt is not None and latest_rt > prev_rt_f:
        rec["relaunch_t"] = latest_rt
        rec["down_since"] = min(latest_rt, t)
        rec["down_n"] = 1
        return True
    down_since = rec.get("down_since")
    # 首次托管前，登记可能比 joint_scope 先到。每轮核对候选，避免宽限掩盖中途停机。
    reg_t = _valid_probe_ts(q.get("reg_t")) if q.get("joint") else None
    if reg_t is not None and -5.0 <= t - reg_t < SHARED_DEAD_GRACE_S and "was_fresh" not in rec and prev_rt is None:
        candidates = (work["wst"].get(h) for h in sv.get("consumers") or ())
        if not any(worker_on(e) and not e.get("error") and WP.joint_capable((e.get("status") or {}).get("caps"))
                   for e in candidates):
            return False
        if down_since is None:
            rec["down_since"] = min(reg_t, t)
            rec["down_n"] = 1
            return True
    if isinstance(down_since, (int, float)) and not isinstance(down_since, bool):
        since = float(down_since)
        if t < since:
            rec["down_since"] = t
            rec["down_n"] = 1
            return True
        down_n = int(rec.get("down_n") or 0) + 1
        rec["down_n"] = down_n
        return down_n < 2 or (t - since) < SHARED_DEAD_GRACE_S
    fresh_t = rec.get("fresh_t")
    fresh_win = max(2.0 * SHARED_DEAD_GRACE_S, 2.0 * float(cfg.get("interval") or 120))
    recently_fresh = (
        bool(rec.get("was_fresh"))
        and isinstance(fresh_t, (int, float))
        and not isinstance(fresh_t, bool)
        and 0 <= t - float(fresh_t) <= fresh_win
    )
    if recently_fresh:
        rec["down_since"] = t
        rec["down_n"] = 1
        return True
    return False


def _private_plan(lane: dict, jobs: list[dict], entry: dict, project: str) -> None:
    """有全局版本时替换探针自带的私有预测，缺行也不能回退到另一轮。"""
    st = entry.get("status") or {}
    version = PV.version(st)
    if not version or not lane.get("root") or not lane.get("queue") or lane.get("returned"):
        return
    lane["plan_version"] = version
    matches = [ln for ln in (st.get("plan") or {}).get("lanes") or ()
               if not ln.get("shared") and ln.get("project") == project and ln.get("root")
               and same_list({"root": ln["root"], "jobs": ln.get("queue")}, lane["root"], lane["queue"])]
    plans = {j["name"]: j for ln in matches for j in ln.get("jobs") or ()}
    for field in ("stuck", "eta_hi", "eta_reasons"):
        lane.pop(field, None)
        for ln in matches:
            if ln.get(field):
                lane[field] = ln[field]
    offset = PV.clock_skew(entry)
    for job in jobs:
        if job["status"] in ("running", "queued"):
            row = plans.get(job["id"])
            if row and job["status"] == "queued":
                row = PV.queued_times(row, offset)
            job["plan"] = row


def _no_consumer(q: dict, lane: dict, jobs: list[dict], work: dict, alerts: list[dict]) -> None:
    """同一登记只记一次。重读、倒退或缺少全局时刻都不升级。"""
    key = "no_consumer:" + q["joint"]["id"]
    at = _valid_probe_ts(work.get("worker_board_t"))
    first = work.get("previous_nofit", {}).get(key, {}).get("first") or at
    if first is not None:
        work["joint_nofit"][key] = dict(first=first)
    confirmed = at is not None and first is not None and at > first
    lane["no_consumer_confirmed"] = confirmed
    why = i18n.t("cli.joint_blocked" if confirmed else "cli.joint_checking", "zh-CN")
    for job in jobs:
        job.update(nofit_reason="no_consumer", blocked_why=why, plan=None)
    if confirmed:
        alerts.append(alert(key, "both", i18n.notice("joint_blocked", jobs=q["jobs"])))


def _joint_limits(q: dict, lane: dict, jobs: list[dict], raw: dict, work: dict, alerts: list[dict], t: float) -> None:
    """无消费池、规格和时长阻塞均需持续两轮才唤醒。未决认领与待核验行不参加。"""
    from . import joint
    from .worker_history import lane_admission
    rid = (q.get("joint") or {}).get("id")
    consumers = lane.get("consumers", [q.get("host")])
    if rid and not consumers and "joint_views" not in work:
        work["joint_views"] = joint.views()
    blocked = rid and not consumers and work["joint_views"].get(rid, {}).get("joint_state") == "blocked"
    entries = work.get("wst", {})
    source_id = q.get("reg_shared")
    if not rid and not any(job_policy((entries.get(h) or {}).get("status") or {}, {"shared": source_id}).get("max_job_min")
                           for h in consumers):
        return
    pending = {r["name"] for r in raw.get("current") or ()}
    queued = [j for j in jobs if j["status"] == "queued" and j["id"] not in pending and not j.get("verify") and not is_hold(j["id"])]
    if not queued:
        return
    if blocked:
        return _no_consumer(q, lane, queued, work, alerts)
    evidence = {}
    if q.get("project") and q.get("root") and q.get("jobs"):
        evidence = lane_admission(entries, consumers, q["project"], q["root"], q["jobs"])
    affected = []
    source = {j["name"]: j for j in raw.get("jobs") or ()}
    for job in queued:
        name = job["id"]
        hints = job_hints(source.get(name, {}).get("cmd") or "")
        floor = hints.get("vram") or 0
        gpu_n = job.get("ngpu")
        check = PO.joint_spec_key(joint_spec(hints), rid, name) if rid else ()
        minutes = max(evidence.get(name) or 0, hints.get("est_min") or 0) or None
        reason, why = PO.joint_capacity(entries, consumers, gpu_n, floor, t, check,
                                        project=q.get("project"), name=name, admit_min=minutes, source=source_id)
        if reason in JOB_LIMIT_CODES:
            affected.append((job, why))
            job.update(plan=None, nofit_reason=reason, code=reason)
            for field in ("pos", "est_host", "start", "end"):
                job.pop(field, None)
            continue
        if not reason or not rid:
            continue
        job.update(nofit_reason=reason, plan=None, vram_floor=floor)
        if reason not in PO.JOINT_NOFIT:
            continue
        key = f"{rid}:{name}"
        spec = [gpu_n, floor, reason]
        old = work["previous_nofit"].get(key) or {}
        at = work["worker_board_t"] or t
        first = old.get("first", at) if old.get("spec") == spec else at
        work["joint_nofit"][key] = dict(first=first, spec=spec)
        if at > first:
            job["blocked_why"] = why
            notice = (i18n.notice("joint_" + reason, job=name) if reason in JOINT_ERRORS else
                      i18n.notice("joint_spec", job=name, count=gpu_n, vram=f"{floor:g}"))
            alerts.append(alert(f"nofit:{key}", "both", notice))

    if affected:
        key = "job_limit:" + str(rid or q["id"])
        at = work["worker_board_t"] or t
        old = work["previous_nofit"].get(key, {})
        previous = old.get("since", {})
        since = {j["id"]: previous.get(j["id"], at) for j, _ in affected}
        work["joint_nofit"][key] = dict(since=since)
        confirmed = 0
        for job, why in affected:
            if at > since[job["id"]]:
                job["blocked_why"] = why
                confirmed += 1
        if confirmed:
            alerts.append(alert(key, "both", i18n.notice("job_limit", queue=q["jobs"], count=confirmed)))
        if len(affected) == sum(j["status"] == "queued" for j in jobs):
            lane.update(stuck="暂无符合时长要求的执行池", waiting=affected[0][1])
            lane.pop("eta_hi", None)


def _apply_shared_view(q: dict, lane: dict, jobs: list[dict], sv: dict, cfg: dict, work: dict) -> None:
    """把池内合并的等待与推演结果写回共享车道和各任务。"""
    from . import overview as OV
    paused = bool(lane.get("paused"))
    stuck_val = None if (paused and OV.is_paused_stuck_reason(sv["stuck"])) else sv["stuck"]
    lane.update(pool=True, shared=q["reg_shared"], managed=sv["up"], alive=False, per_host=sv.get("per_host"), par=sv["par"] or lane.get("par") or 1,
                waiting=None if paused else sv["waiting"], dep=None if paused else sv["dep"],
                head=None if paused else sv["head"], bad={} if paused else sv["bad"],
                cpu_wait=None if paused else sv["cpu_wait"], stuck=stuck_val, consumers=sv["consumers"])
    if sv.get("plan_version"):
        lane["plan_version"] = sv["plan_version"]
    if sv.get("consumer_spans"):
        lane["consumer_spans"] = sv["consumer_spans"]
    if not paused and sv.get("eta_reasons"):
        lane["eta_reasons"] = sv["eta_reasons"]
    else:
        lane.pop("eta_reasons", None)
    if not paused and sv.get("eta_hi") is not None:
        lane["eta_hi"] = sv["eta_hi"]
    else:
        lane.pop("eta_hi", None)
    if not paused and sv["cycles"]:
        lane["cycles"] = sv["cycles"]
    else:
        lane.pop("cycles", None)
    if not paused and sv.get("win_deadlock"):
        lane["win_deadlock"] = True
    else:
        lane.pop("win_deadlock", None)
    if not paused and sv.get("active_wait") and sv.get("dep") in DEAD_DEPS:
        lane["active_wait"] = True
    else:
        lane.pop("active_wait", None)
    if not paused and sv.get("bad_deps"):
        work.setdefault("bad_deps", {})[q["id"]] = sv["bad_deps"]
    nm = None if sv["up"] else PO.member_block(q["reg_shared"], cfg["id"])
    if nm:                                       # 项目主人已不是池成员：池内各台不领它（pool.claim_sources），写明原因，不报队列进程不在
        lane.update(managed=True, waiting=None if lane.get("paused") else nm)
    for j in jobs:
        j["plan"] = sv["plans"].get(j["id"]) if j["status"] in ("running", "queued") and not j.get("verify") else None
        if j["status"] == "running" and PO.frozen_claim(j.get("where"), work.setdefault("claims", PO.claim_view())):
            j["frozen"] = True                    # 认领它的主机失联满 10 分钟、看板没说归还：所有权冻结，别的主机不动它（与 queue retry --force 同一门槛）


def _lane_supports(ln: dict, hcfg: dict, snap_hosts: dict[str, dict], feature: str) -> tuple[bool, str]:
    """判断快照车道所属主机是否支持某项能力（统一走 caps.supports，避免绕过能力表的手写判断，#869）。"""
    hid = str(ln.get("host") or "")
    if hid in hcfg:
        hc = host_caps(hcfg[hid])
    elif hid in snap_hosts:
        hc = caps_of_entry(snap_hosts[hid])
    elif ln.get("type") == "ephemeral":
        hc = host_caps({"id": hid, "ephemeral": True})
    else:
        return True, ""
    return supports(hc, feature)


def _dep_stall_retry_plan(
    deps: list[tuple[str, str]], cfg: dict, snap: dict, failed_lanes: dict[str, list[dict]],
    hcfg: dict, snap_hosts: dict[str, dict], lanes_by_id: dict[str, dict], labels: dict[str, str],
    usage_cache: dict | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """为并行窗口 failed 死依赖停摆生成上游恢复方案，返回 (可执行的 queue retry 命令列表, 不支持 job_retry 的上游恢复说明列表, 已确认失败的本项目上游)。

    规则（#869）：
    - 当内存态 bad_deps 可用时，仅扫描 dep == "failed" 的阻塞任务收集 after= 硬依赖，绝不把混合窗口中 dep == "missing" 的任务（含跨项目缺失依赖）塞进 queue retry；
    - 同项目上游统一复用 waits._job_state_core 归并项目级最终状态（快照未收录时按需查一次 SQLite usage），仅对有效终态仍为 failed 的上游定位重跑车道（排除旧车道残余 failed 但新车道已 done/running/queued 的同名任务，及找不到的 missing 任务）；
    - failed_lanes 仅含现役（非 returned）失败车道；跨多条现役失败车道且可重跑与不可重跑能力混合时，以 core["lane"]（最新终态所在现役车道）的能力为准；
    - 经 caps.supports(..., "job_retry") 筛选可重跑上游，绝不为推模式临时实例或已归还主机生成不可执行的 labmon queue retry；
    - 同一可重跑上游车道内的全部已定位失败上游完整展开为多个 --job（绝不截断），已知唯一 root 时带 --root 消歧；
    - 跨项目或存在多个可重跑现役目录同时失败歧义时保留上游位置占位符，绝不把下游车道硬套给上游任务。"""
    from . import waits as WT                    # waits 经 overview 在上层 import 本模块，这里延迟 import

    pid = cfg["id"]
    resolved: dict[tuple[str, str, str, str], list[str]] = {}
    non_retry_by_host: dict[str, tuple[list[str], str]] = {}
    unresolved: list[tuple[str, str]] = []
    confirmed = []
    for dp, dn in deps:
        if dp == pid:
            core = WT._job_state_core(snap, dn, [], lanes=lanes_by_id, labels=labels)
            if core["st"] == "missing":
                # 若同项目上游所在车道已收进 quiet，按需懒查一次 SQLite usage 复核终态，避免混在窗口里的已收起失败上游被静默漏掉
                if usage_cache is not None and not usage_cache.get("loaded"):
                    usage_cache["loaded"] = True
                    by_name: dict[str, list[tuple[str, dict]]] = {}
                    for h, r in DB.query_usage(project=pid, st_in=("done", "failed", "unknown")):
                        nm = r.get("n") or r.get("name")
                        if nm:
                            by_name.setdefault(nm, []).append((h, r))
                    usage_cache["by_name"] = by_name
                rows = (usage_cache.get("by_name") or {}).get(dn, []) if usage_cache is not None else []
                if rows:
                    core = WT._job_state_core(snap, dn, rows, lanes=lanes_by_id, labels=labels)
            if core["st"] != "failed":
                # 经唯一实现归并后有效终态已非 failed（done/running/queued/blocked 或快照与历史均不存在的 missing），
                # 绝不选中旧车道残留 failed 误导重跑，也不为 missing 任务生成不可执行的 queue retry
                continue
            confirmed.append(dn)
            up_lns = [x for x in failed_lanes.get(dn) or [] if x.get("host")]
            retry_lns = []
            no_retry_lns = []
            for x in up_lns:
                ok, why = _lane_supports(x, hcfg, snap_hosts, "job_retry")
                if not ok:
                    no_retry_lns.append((x, why))
                elif x.get("queue"):
                    retry_lns.append(x)
            if retry_lns and no_retry_lns:
                core_ln = core.get("lane")
                if isinstance(core_ln, dict) and core_ln.get("host") and not core_ln.get("returned"):
                    c_ok, c_why = _lane_supports(core_ln, hcfg, snap_hosts, "job_retry")
                    if not c_ok:
                        retry_lns = []
                        no_retry_lns = [(core_ln, c_why)]
                    else:
                        no_retry_lns = []
            if no_retry_lns and not retry_lns:
                uh_uniq = list(dict.fromkeys((str(x["host"]), why) for x, why in no_retry_lns))
                if len(uh_uniq) == 1:
                    uh, why = uh_uniq[0]
                    entry = non_retry_by_host.setdefault(uh, ([], why))
                    if dn not in entry[0]:
                        entry[0].append(dn)
                else:
                    uh_s = "、".join(uh for uh, _ in uh_uniq)
                    why = uh_uniq[0][1]
                    entry = non_retry_by_host.setdefault(uh_s, ([], why))
                    if dn not in entry[0]:
                        entry[0].append(dn)
            elif retry_lns and not no_retry_lns:
                uniq = {(str(x["host"]), str(x.get("root") or ""), str(x["queue"])): x for x in retry_lns}
                if len(uniq) == 1:
                    uh, ur, uq = next(iter(uniq))
                    resolved.setdefault((uh, ur, uq, pid), []).append(dn)
                else:
                    unresolved.append((dp, dn))
            else:
                unresolved.append((dp, dn))
        else:
            unresolved.append((dp, dn))

    retry_cmds: list[str] = []
    for (uh, ur, uq, up), names in resolved.items():
        root_arg = f" --root {shlex.quote(ur)}" if ur else ""
        job_args = " ".join(f"--job {n}" for n in names)
        retry_cmds.append(f"labmon queue retry {uh} {uq} --project {up}{root_arg} {job_args}")
    if len(unresolved) == 1:
        dp, dn = unresolved[0]
        retry_cmds.append(f"labmon queue retry <上游主机|pool> <上游清单> --project {dp} --job {dn}")
    elif unresolved:
        retry_cmds.append("labmon queue retry <上游主机|pool> <上游清单> --project <上游项目> --job <上游任务>")

    non_retry_hints: list[str] = []
    for uh, (dns, why) in non_retry_by_host.items():
        why_s = f"（{why}）" if why else ""
        non_retry_hints.append(f"上游 {'、'.join(dns)} 位于 {uh}{why_s}，请重新拉起实例或重新提交该上游任务")

    if not retry_cmds and not non_retry_hints:
        retry_cmds.append("labmon queue retry <上游主机|pool> <上游清单> --project <上游项目> --job <上游任务>")
    return retry_cmds, non_retry_hints, confirmed


def _stall_dependencies(ln: dict, snap: dict, bad_deps: dict[str, str] | None) -> tuple[list[tuple[str, str]], list[str]]:
    """按清单顺序收集失败阻塞任务的硬依赖，另列缺失依赖的任务名。"""
    if bad_deps:
        scan_names = {n for n, d in bad_deps.items() if d == "failed"}
        missing_bad_names = sorted(n for n, d in bad_deps.items() if d == "missing")
    else:
        scan_names = set((ln.get("bad") or {}).keys())
        missing_bad_names = []
    deps: list[tuple[str, str]] = []
    seen_dep: set[tuple[str, str]] = set()
    for j in snap.get("jobs") or []:
        if j.get("lane") != ln.get("id") or j.get("id") not in scan_names:
            continue
        for d in j.get("deps") or []:
            if not isinstance(d, (list, tuple)) or len(d) < 2:
                continue
            if len(d) >= 3 and d[2] == "any":       # afterany= 上游失败亦算满足，不是导致 failed 死依赖的上游
                continue
            k = (str(d[0]), str(d[1]))
            if k not in seen_dep:
                seen_dep.add(k)
                deps.append(k)
    return deps, missing_bad_names


def _lane_dep_alerts(cfg: dict, snap: dict, work: dict) -> None:
    """所有车道汇总完毕后统一生成 dep: 告警（#869）：可跨车道定位上游失败任务所在真实清单，生成准确的处置指引。"""
    alerts, hcfg = snap["alerts"], work["hcfg"]
    snap_hosts = {str(h["id"]): h for h in snap.get("hosts") or [] if isinstance(h, dict) and h.get("id")}
    labels = {hid: h.get("label") or hid for hid, h in snap_hosts.items()}
    lanes_by_id = {ln["id"]: ln for ln in snap["lanes"] if ln.get("id") is not None}
    failed_lanes: dict[str, list[dict]] = {}
    for j in snap["jobs"]:
        if j.get("status") == "failed" and not j.get("from_usage") and j.get("lane") in lanes_by_id:
            fln = lanes_by_id[j["lane"]]
            if fln.get("returned"):
                continue
            failed_lanes.setdefault(j["id"], []).append(fln)
    bad_deps_map = work.get("bad_deps") or {}
    usage_cache: dict = {"loaded": False, "by_name": {}}
    for ln in snap["lanes"]:
        if ln.get("missing") or ln.get("dep") not in DEAD_DEPS:
            continue
        hlabel = (hcfg.get(ln.get("host")) or {}).get("label") or ln.get("host") or ""
        where = f"{hlabel} {ln.get('label') or ln.get('id')}"
        stall = par_dead_dep_stall(ln)
        deps, missing_bad = _stall_dependencies(ln, snap, bad_deps_map.get(ln["id"])) if ln["dep"] == "failed" else ([], [])
        upstream = [name for _, name in deps if name in failed_lanes]
        if stall:
            q_host = ln.get("host") or "<主机|pool>"
            q_file = ln.get("queue") or "<清单>"
            q_root = str(ln.get("root") or "")
            rm_root_arg = f" --root {shlex.quote(q_root)}" if q_root else ""
            behind_s = f"，连带堵死后段 {stall['behind']} 行无法放行" if stall["behind"] else ""
            kind_s = "依赖死锁" if stall["dep"] == "cycle" else "不可自愈依赖"
            rm_base = f"labmon queue rm {q_host} {q_file} --project {cfg['id']}{rm_root_arg}"
            rm_cmd = f"{rm_base} --job <阻塞任务> --cascade-after --dry-run（确认预览后去掉 --dry-run 执行移除，或用多个 --job 指定完整待删依赖闭包）"
            if stall["dep"] == "failed":
                retry_cmds, non_retry_hints, upstream = _dep_stall_retry_plan(
                    deps, cfg, snap, failed_lanes, hcfg, snap_hosts, lanes_by_id, labels, usage_cache=usage_cache,
                )
                miss_tail = f"；另请核对 {'、'.join(missing_bad)} 所等缺失上游的清单是否已登记" if missing_bad else ""
                if retry_cmds and non_retry_hints:
                    fix = f"请按需执行 {'、'.join(retry_cmds)}，且{'；'.join(non_retry_hints)}{miss_tail}；或按需执行 {rm_cmd} / 修改清单中的 after="
                elif non_retry_hints:
                    fix = f"{'；'.join(non_retry_hints)}{miss_tail}；或按需执行 {rm_cmd} / 修改清单中的 after="
                else:
                    fix = f"请按需执行 {'、'.join(retry_cmds)}、{rm_cmd} 或修改清单中的 after={miss_tail}"
            elif stall["dep"] == "cycle":
                cyc_seed = (ln.get("cycles") or [None])[0] or "<阻塞任务>"
                cyc_rm = f"{rm_base} --job {cyc_seed} --cascade-after --dry-run（确认预览后去掉 --dry-run 执行移除，或用多个 --job 指定完整待删依赖闭包）"
                fix = f"请先用 {cyc_rm}，或修改清单中的 after= 与任务顺序"
            else:
                fix = f"请核对上游清单是否已登记，或按需执行 {rm_cmd} / 修改清单中的 after="
            # key 升级为 dep:<qid>:<head>:stall:<dep>：cycle 仍以 :cycle 结尾兼容 cycle_wake_key 去重，
            # failed/missing 从局部阻塞恶化为 0/par 整车道停摆时形成新 key 再次唤醒 labmon wait（#869）
            alerts.append(alert(
                f"dep:{ln['id']}:{ln.get('head')}:stall:{ln['dep']}", "agent",
                i18n.Notice(f"{where} {stall['bad_n']} 行因{kind_s}受阻（0/{stall['par']} 整条车道停摆{behind_s}）：{ln['waiting']}；{fix}",
                            "notify.dep_stall", {"where": _lane_location(where), "count": stall["bad_n"], "par": stall["par"]}),
            ) | {"lane": ln["id"]})
        else:
            # key 带队首与依赖状态（#129）：处理完这一个、下一个队首又等不来是新的一件，6 小时内也叫醒；同一个队首卡着时不变
            alerts.append(alert(f"dep:{ln['id']}:{ln.get('head')}:{ln['dep']}", "agent", i18n.Notice(
                f"{where} 卡在依赖上：{ln['waiting']}", "notify.dep", {"where": _lane_location(where), "job": ln.get("head") or ln["id"]})) | {"lane": ln["id"]})
        # 混有缺失或跨项目依赖时保留独立提醒。只关联当前项目尚在场的失败任务。
        if upstream and not missing_bad and all(project == cfg["id"] for project, _ in deps):
            alerts[-1]["failed_after"] = upstream


def _silent_tier(silent_s: float, min_s: float = 0.0) -> str | None:
    """按运行中日志静默秒数返回最高的阶梯标签（1h / 2h / 4h / 8h），仅取严格大于 min_s 的档位；未达门槛返回 None。
    noprogress（严重超估时 + 长静默）与 log_silent 共用唯一实现，避免重复告警或无限刷屏（#339）。"""
    tier = None
    for sec, tag in SILENT_TIERS:
        if sec > min_s and silent_s >= sec:
            tier = tag
    return tier


def host_skew(entry: dict, board_t: float) -> float:
    """执行机时钟减看板时钟。优先用实测偏差，缺失时沿用多卡按 worker 状态时间折算的口径。"""
    if not entry or caps_of_entry(entry).source == "ephemeral":
        return 0.0  # push 入口已按 client_t 校时
    skew = entry.get("clock_skew")
    if isinstance(skew, (int, float)) and not isinstance(skew, bool):
        return skew
    if entry.get("error") or entry.get("worker_up") is False:
        return 0.0
    st_t = (entry.get("status") or {}).get("t")
    return st_t - board_t if isinstance(st_t, (int, float)) and not isinstance(st_t, bool) else 0.0


def _job_times(j: dict, lane_id: str, pid: str, al_cfg: dict, work: dict, alerts: list[dict], t: float, where: str, fresh: bool = True, *, exec_host: str | None = None) -> None:
    """一个任务的时间：预计时长（worker 的 duration，没有就清单估时）与同类的 实际/估时（汇到计划项）；跑完的实际耗时（不含挂起）；
    运行中的已用、进度与速度、预计结束（_segment_eta，退路是估时）、日志不更新与一直没有进度行（noprogress，where 是告警里的车道）的告警；排队的预计开始与结束按车道另算（_queued_times）。
    写了依赖（after=、afterany=）的带上推演里的 deps（[[项目, 任务(, "any")]]，时间线画连线）与其中还没满足的 wait（页面写“等 X 跑完”）；
    占位任务的预计结束也取 worker 推演的：写了依赖的是它等的任务预计结束里最晚的（worker 的 dep_end），时长来源写“等 X、Y 跑完”；
    没有推演（不归 worker 管）时按估时猜。
    fresh：这一轮读到了数据；探针失败、车道用的是上一次的（build 里的 last_probe）时为 False，已用时间与日志静默照常长，
    日志不更新与 noprogress 按它算不准，不报（主机掉线另有 host_down；整个离开内网时 collect 另外整体过滤）。"""
    key = f"{lane_id}/{j['id']}"
    d, pl, raw_deps = j.pop("dur") or {}, j.pop("plan"), j.pop("_raw_deps", None)   # 预计时长：worker 的 duration（同类历史、实际/估时比值），没有就用清单估时
    j["dur_min"] = d.get("min", j["est_min"])
    j["dur_src"] = d.get("src") or ("清单估时" if j["est_min"] is not None else None)
    plan_deps = bool(pl and pl.get("deps"))
    if plan_deps:
        j["deps"] = pl["deps"]
        if pl.get("wait"):
            j["wait"] = pl["wait"]           # 其中此刻还没满足的：页面写“等 X”只用它（#587）
        if j["hold"] and pl.get("t1"):
            j["dur_min"] = (pl["t1"] - pl["t0"]) / 60
            j["dur_src"] = "等 %s 跑完" % "、".join(d[1] if d[0] == pid else f"{d[0]} 的 {d[1]}" for d in pl["deps"])
    elif raw_deps:
        # 无推演结果（已完成/失败、暂停/卡住/待核验、共享清单非推演态或不归 worker 管的队列）：
        # 经唯一 worker.pure.dep_keys 静态解析 deps，只用于时间线依赖连线与悬停说明，不写 wait、不改占位任务时长推演
        j["deps"] = [[p, n, "any"] if a else [p, n] for p, n, a in dep_keys(raw_deps, pid)]
    if d.get("k") is not None:                 # 各类任务的 实际/估时 汇到计划项（页面只看计划项的 ratios）
        x = work["ratios"].setdefault(j["group"], {}).setdefault(d["cls"], {"cls": d["cls"], "k": d["k"], "src": j["dur_src"], "open": False})
        x["open"] |= j["status"] in ("running", "queued")
    if j["status"] in ("done", "failed") and j.get("start_ts") and j.get("end_ts"):
        j["actual_min"] = (j["end_ts"] - j["start_ts"]) / 60
        sr = work["susp"].get(key)
        if sr and sr.get("start") == j["start_ts"] and sr["s"] > 0:
            j["actual_min"] = max(0.0, j["actual_min"] - sr["s"] / 60)   # 实际耗时不含挂起
        if j["status"] == "done" and not j.get("hold"):
            _record_prog_hist(j, key, lane_id, where, work, t, fresh)
    elif j["status"] == "queued" and fresh and not j.get("hold"):
        cls = base_name(j["id"])
        work.setdefault("skew_alerts", {}).setdefault((lane_id, cls), where)
    elif j["status"] == "running":
        in_prep = bool(j.get("phase") and not EP.is_running_phase(j.get("phase")))
        # 采样与日志用执行机时钟，挂起区间与预计结束保留看板时钟。
        hid = exec_host or j.get("host") or (work.get("lane_host") or {}).get(lane_id)
        entry = (work.get("wst") or {}).get(hid) or {}
        skew = host_skew(entry, work.get("worker_board_t") or t)
        host_t = t + skew
        sr = _suspend_track(work["susp"], key, j, t, skew=skew, paused=bool(j.get("suspended") or in_prep), prep=in_prep)
        el = max(1.0, host_t - j["start_ts"] - sr["s"])             # 已用时间不含挂起与非 running 准备阶段
        j["elapsed_min"] = el / 60
        seg = None
        if in_prep:
            # 临时主机非 running 阶段（provisioning/staging/grace，#576）：暂停进度采样、速度/ETA 推演与 noprogress 告警，
            # 保留后续 log_silent 告警（避免准备期下载卡死永久静音）；切回 running 后恢复 ETA 推演与停滞判定
            j["speed"] = []
            # 阶段边界隔开进度采样：切回 running 后的速度只从这一刻起算，不把准备耗时摊进速度与剩余（#576 审查）；
            # 段的 seen（noprogress）与段数 k 保留，平均速度起点挪到此刻、此时的步数
            pkey = f"{j['lane']}/{j['id']}"
            work["prog"].pop(pkey, None)
            pseg = work["segs"].get(pkey)
            if pseg and pseg.get("run") == j.get("start_ts"):
                pseg["t0"], pseg["i0"], pseg["s0"] = host_t, int((pseg.get("last") or [0, 0])[0]), round(float(sr["s"]), 1)
            j["eta_source"] = f"阶段：{EP.phase_label(j['phase'])}（暂不推演 ETA）"
            j["remaining_min"] = None
            j["eta_ts"] = None
        else:
            pr = j.get("progress")
            prev_seg = work["segs"].get(key)
            prev_last_ts = prev_seg.get("last_ts") if (prev_seg and prev_seg.get("run") == j.get("start_ts")) else None
            # 采样点累计挂起量取 log_mtime 对应时刻的 log_s（不含采样后才发生的挂起，#980 P1-B）
            sample_sus = cast(Mapping[str, float], sr)["log_s"] if (j.get("log_mtime") and sr.get("log_t") == j.get("log_mtime") and sr.get("log_s") is not None) else sr["s"]
            samples, seg = _progress_samples(work["prog"], work["segs"], j, host_t, sample_sus)
            new_sample = bool(seg and seg.get("last_ts") is not None and seg.get("last_ts") != prev_last_ts)
            if pr is None and seg and j.get("start_ts") is not None and j["start_ts"] != t and seg.get("run") == j["start_ts"]:
                # 本轮进度行被高频 \r 进度条刷出日志尾部窗口时，沿用同次运行上次真实采到的进度；不追加伪造采样或刷新时间戳
                prev = samples[-1][1:3] if samples else seg.get("last")
                if prev:
                    pr = j["progress"] = [int(prev[0]), int(prev[1])]
            j["speed"] = _speeds(samples, seg)
            if seg and seg["k"] > 1:
                work["multi"] |= {j["id"]} | ({j["group"]} if j["group"] else set())
            is_multi = j["id"] in work["multi"] or (j["group"] in work["multi"] if j["group"] else False) or bool(pr and pr[0] >= pr[1])
            floor = j["dur_min"]                   # 整个任务的时长兜底
            est = _segment_eta(pr, samples, seg, el, floor, is_multi, host_t, hold=j["hold"], paused=sr["s"] - (seg or {}).get("sus0", sr["s"]))
            if not j["hold"]:
                est = _apply_progress_skew(j, seg, el, est, d, work, lane_id, where, t, fresh, new_sample=new_sample, exec_host=exec_host)
            if est:
                rem, j["eta_source"], rate = est
                if rate is not None:
                    j["rate_per_min"] = rate
                if j["eta_source"] == "已超估时":
                    j["overrun_min"] = (el - floor * 60) / 60
            elif j["hold"]:
                # 没写依赖、超了估时的占位任务同 worker 的 run_end：剩余按 overrun_left，不当“马上结束”
                e = (j["est_min"] or 0) * 60
                rem = (max(0.0, pl["t1"] - t) if pl and pl.get("t1") else overrun_left(el) if e and el > e and not plan_deps
                       else max(0.0, e - el))
                j["eta_source"] = j["dur_src"] if plan_deps else "暂停（等条件放行，时长按估时猜）"
            elif j["dur_min"] is not None:
                # 超了估时又看不出进度：剩余按 overrun_left（已用的 20%、至少 10 分钟，与 worker 的 run_end 同一口径），不写 0（#138）
                rem = j["dur_min"] * 60 - el if j["dur_min"] * 60 >= el else overrun_left(el)
                j["eta_source"] = j["dur_src"] if j["dur_min"] * 60 >= el else "已超估时"
                if j["dur_min"] * 60 < el:
                    j["overrun_min"] = (el - j["dur_min"] * 60) / 60   # 页面据此显示“超估时 +N 分”，而不是停在 100%
            else:
                rem, j["eta_source"] = 0.0, "无估时"
            j["remaining_min"] = rem / 60
            j["eta_ts"] = t + rem
        _job_progress_alerts(j, al_cfg, alerts, t, where, fresh, in_prep, sr, el, seg, host_t)


def _job_progress_alerts(j: dict, al_cfg: dict, alerts: list[dict], t: float, where: str, fresh: bool,
                         in_prep: bool, sr: _Suspension, el: float, seg: dict | None, host_t: float) -> None:
    """按本轮采样和挂起时长判断无进度与日志静默告警。"""
    # key 带这一次的开跑时刻（#129）：重跑后又卡住是新的一件；开跑时刻只是这一轮的现在（日志与 current 都没有）时不带，免得每轮变
    run = f":{int(j['start_ts'])}" if j.get("start_ts") and j["start_ts"] != t else ""
    # 运行中有效静默时长：非 running 准备阶段非进程挂起，log_silent 阶梯按真实日志静默计（不把准备期扣成 0）；
    # running 阶段扣除本次 log_mtime 之后累计的挂起/准备时长，且仅在已知开跑时刻、未挂起、非占位时计（#339、#576）
    raw_silent = max(0.0, host_t - j["log_mtime"]) if j.get("log_mtime") else 0.0
    if in_prep:
        wall_el = max(1.0, host_t - j["start_ts"]) if j.get("start_ts") else raw_silent
        silent_s = min(wall_el, raw_silent) if run and j.get("log_mtime") and not j.get("suspended") and not j["hold"] else 0.0
    else:
        sus_after_log = max(0.0, sr["s"] - sr.get("log_s", sr["s"]))
        silent_s = min(el, max(0.0, raw_silent - sus_after_log)) if run and j.get("log_mtime") and not j.get("suspended") and not j["hold"] else 0.0
    if fresh and not in_prep and j.get("overrun_min") and not (seg or {}).get("seen") and not j.get("suspended") and el >= NOPROG_MIN_S:
        # 超了折算估时、这一次一直没见过有效步进（k>0）：看板估不出到哪了，让漏写进度行或只打 0/1 假壳的任务暴露（#68、#534）。占位任务不设 overrun_min
        dur_s = (j["dur_min"] or 0.0) * 60
        over_s = j["overrun_min"] * 60
        severe = (dur_s > 0 and el >= dur_s * NOPROG_OVER_MULT) or over_s >= NOPROG_OVER_CAP_S
        tier = _silent_tier(silent_s) if severe else None
        if tier:
            text = (f"任务 {j['id']}（{where}）已跑 {fmt_dur(el)}，超出预计 {fmt_dur(over_s)}，且日志已连续静默 {fmt_dur(silent_s)}（无有效进度更新，疑似卡死）；"
                    "请立即通过 labmon status 核查 CPU 与日志末尾，确认卡死且不再推进时可用 labmon queue kill 受控终止并排查，避免继续阻塞依赖或同批等待")
        else:
            text = (f"任务 {j['id']}（{where}）已跑 {fmt_dur(el)}，超出预计 {fmt_dur(over_s)}，这一次的日志里一直没有有效进度更新（PROGRESS k/N，k>0），"
                    "看板估不出它到哪了、何时跑完；先看它还在不在干活（工作台运行中任务展开看 CPU 与日志末尾），"
                    "还没开跑的同类任务先给脚本补上随步骤推进的进度行（docs/worker.md「进度行」）")
        key = f"noprogress:{j['id']}{run}" + (f":{tier}" if tier else "")
        alerts.append(alert(key, "agent", i18n.Notice(text, "notify.progress", {"job": j["id"], "minutes": round(over_s / 60)})))
    if fresh and al_cfg["log_silent_min"] and raw_silent > al_cfg["log_silent_min"] * 60:
        tier = _silent_tier(silent_s, al_cfg["log_silent_min"] * 60)
        key = f"log_silent:{j['id']}{run}:{tier}" if tier else f"log_silent:{j['id']}{run}"
        extra_hint = "（长静默升级提醒：请核查是否卡死，确认卡死可用 labmon queue kill 受控终止）" if tier else ""
        text = f"任务 {j['id']} 的日志已 {raw_silent / 60:.0f} 分钟没更新{extra_hint}"
        alerts.append(alert(key, "agent", i18n.Notice(text, "notify.silent", {"job": j["id"], "minutes": f"{raw_silent / 60:.0f}"})))


def _par_hint(q: dict, lane: dict, cfg: dict, work: dict, alerts: list[dict], where: str) -> None:
    """调 par 提示（#671 PR3）：清单的并行窗口占满、还有行没开跑，领它的台此刻还能再放行时出 par:<项目>:<车道>:<现在的 par> 只给实验会话。
    数据是 worker 推演写在 plan 车道上的 more（forecast.par_hints：本机清单由所在那台出，共享清单由这个池的积压推演机合各台的出），这里只从出它的那台找出来写成一句；
    key 带现在的 par：同一个 par 一直可调只叫醒一次，调过以后还能再加是新的一件。早多少按推演比，只是估计，真放行照样过加行门槛。"""
    root, jobs, pid = lane.get("root"), lane.get("queue"), q.get("reg_shared")
    if not root or not jobs:
        return
    # 只读出这条提示的那台：本机清单是登记它的主机；共享清单是这个池、本项目这条的积压推演机（shared_lists 的 fc）。
    # 别的主机上同路径的清单（独立主机目录可以相同）、别的项目、别的池的提示不套到这条上
    st = lambda e: (e.get("status") or {}) if e.get("worker_up") and not e.get("error") else {}       # worker 不在、读失败的不算
    projected = PV.by_host(work["wst"])
    srcs = [st(projected.get(q["host"]) or {})] if not pid else [
        st(e) for _, e in sorted(projected.items())
        if any(x.get("fc") and x.get("pool") == pid and x.get("project") == cfg["id"] and same_list(x, root, jobs) for x in st(e).get("shared_lists") or ())
        or any(ln.get("fc") and ln.get("shared") == pid and ln.get("project") == cfg["id"] and ln.get("root")
               and same_list({"root": ln["root"], "jobs": ln.get("queue")}, root, jobs)
               for ln in (st(e).get("plan") or {}).get("lanes") or ())]
    h = next((ln["more"] for s in srcs for ln in (s.get("plan") or {}).get("lanes") or []
              if ln.get("more") and ln.get("project") == cfg["id"] and ln.get("root") and same_list({"root": ln["root"], "jobs": ln.get("queue")}, root, jobs)), None)
    if not h:
        return
    hcfg = work["hcfg"]
    per = "、".join(f"{(hcfg.get(x) or {}).get('label') or x} {n} 行" for x, n in sorted(h["hosts"].items()))
    a, b = h.get("from"), h.get("to")
    gain = (f"按推演这 {h['left']} 行约 {fmt_time(a)} 跑完，调到 {h['n']} 后约 {fmt_time(b)}" if a and b
            else f"按推演调到 {h['n']} 后这 {h['left']} 行约 {fmt_time(b)} 跑完（现在的推演排不出何时跑完）" if b
            else "调后何时跑完推演排不出（有行放不下或在等别处）")
    caveat = ("共享清单的积压推演不建模留卡与屏障回填、卡的利用率、加行门槛等（docs/worker.md「积压推演不建模的约束」）"
              if q.get("reg_shared") else "推演按此刻的空卡与余量")
    alerts.append(alert(
        f"par:{cfg['id']}:{q['id']}:{h['par']}", "agent",
        i18n.Notice(f"{where} 并行窗口已占满（par={h['par']}，还有 {h['left']} 行没开跑），此刻还能再放：{per}。"
                    f"要多跑就执行 labmon queue par {q['host']} {jobs} {h['n']} --project {cfg['id']} --root {root}；{gain}。"
                    f"只是估计：{caveat}，真放行照样过加行门槛（卡吃满、容器限流时不加行）",
                    "notify.parallel", {"where": _lane_location(where), "par": h["par"], "left": h["left"], "target": h["n"]})))


def _shared_view(q: dict, wst: dict, t: float, *, regs: list[dict] | None = None, project: str | None = None,
                 pool_map: dict[str, dict] | None = None, all_hosts: list[dict] | None = None) -> dict:
    """算力池共享车道（#581）按领这个池的各台（池内成员与同共享盘借来的主机，#671）的 worker 状态（工作台快照，没过期、pure.consumes 认它在领这个池的）合出来的：
    plans {任务: 推演里的那一条}：在跑的取认领它的那台（run 条），没认领的只取连通分量选定版本；
    waiting / dep / head / bad / cpu_wait 统一经 probe.aggregate_lane_waiting(..., shared=True) 确定性规约（隔离单机 held，#869）、
    stuck 推演里排不上的原因、par（shared_lists 的）；
    consumers / consumer_spans 经 pool.shared_consumer_view 复用 pool.claim_sources / worker.pure.consumes 算出的真实消费主机列表及 [since, returned] 参与窗口（含同池/同盘已归还主机，#875）；
    up 有没有一台在管：池内成员在领这个池（consumes）、worker 进程在的（config.worker_on：新鲜或慢）就算，共享登记是全池的，
    刚切到共享还没列进 shared_lists、或 worker 慢状态没跟上时照样有人接（#614）；按这条的项目问 consumes（状态 shared_scope）：借来只领别的项目的、来源已撤只收尾的不算；推演与等待原因只取状态新鲜的。
    认领行冻结不按这一轮哪台读到了状态判（探针一轮出错、刚出池都会读不到），按 pool.frozen_claim（与 queue retry --force 同一门槛）。"""
    wst = PV.by_host(wst)
    pid = q["reg_shared"]
    proj = q.get("project") or project
    plans: dict = {}
    consumers, consumer_spans = PO.shared_consumer_view(
        pid, proj, wst, regs=regs, pool_map=pool_map, hosts=all_hosts, include_returned=True, joint=q.get("joint"),
    )
    wait_items: list[dict] = []
    out = {"plans": plans, "waiting": None, "dep": None, "head": None, "bad": {}, "cycles": [], "bad_deps": {},
           "win_deadlock": False, "active_wait": False, "cpu_wait": None, "stuck": None, "par": None, "up": False, "fresh_up": False,
           "consumers": consumers, "consumer_spans": consumer_spans, "eta_reasons": [], "eta_hi": None}
    reg_h = CP.norm_shared_home_path(q.get("reg_home"))
    cons_homes: set[str] = {reg_h} if reg_h else set()

    for hid, e in sorted(wst.items()):
        st = e.get("status") or {}
        if not worker_on(e) or e.get("error") or not consumes(st, pid, proj if q.get("joint") else None, joint=q.get("joint")):
            continue
        eh = CP.shared_home_of_entry(e)
        if reg_h and eh and reg_h != eh:
            continue
        if eh:
            cons_homes.add(eh)
        sl = next((x for x in st.get("shared_lists") or [] if same_list(x, q.get("root"), q.get("jobs"))), None)
        if consumes(st, pid, proj if q.get("joint") else q.get("project"), joint=q.get("joint")):   # 会读这个项目的共享登记才算在管：借来只领别的项目的、来源已撤只收尾的不算（#671）
            out["up"] = True
            if e.get("worker_up"):
                out["fresh_up"] = True
        if q.get("joint") and (not sl or sl.get("joint") != q["joint"]["id"] or hid not in consumers):
            continue
        if sl is None or not e.get("worker_up"):
            continue
        out["par"] = out["par"] or sl.get("par")
        if "per_host" in sl:
            out["per_host"] = sl["per_host"]
        for w in st.get("waiting") or []:
            if w.get("root") and same_list({"root": w["root"], "jobs": w.get("queue")}, q.get("root"), q.get("jobs")):
                wait_items.append(w)
    for hid, e in sorted(wst.items()):
        if not e.get("worker_up") or e.get("error"):
            continue
        st = e.get("status") or {}
        if cons_homes and CP.shared_home_of_entry(e) not in cons_homes:
            continue
        for ln in (st.get("plan") or {}).get("lanes") or ():
            if q.get("joint") and ln.get("joint") != q["joint"]["id"]:
                continue
            legacy = not ln.get("shared") and consumes(st, pid, proj, joint=q.get("joint")) and any(
                x.get("fc") and x.get("pool", pid) == pid and same_list(x, q.get("root"), q.get("jobs"))
                for x in st.get("shared_lists") or ())
            if not ((ln.get("shared") == pid or legacy) and proj in (None, ln.get("project")) and ln.get("root")
                    and same_list({"root": ln["root"], "jobs": ln.get("queue")}, q.get("root"), q.get("jobs"))):
                continue
            if version := PV.version(st):
                out["plan_version"] = version
            if ln.get("stuck"):
                out["stuck"] = ln["stuck"]
            if ln.get("eta_reasons"):
                out["eta_reasons"] = clean_eta_reasons(ln["eta_reasons"])
            if ln.get("eta_hi") is not None:
                out["eta_hi"] = clean_eta_hi(ln.get("eta_hi"))
            for j in ln.get("jobs") or ():
                if q.get("joint") and not j.get("run") and j.get("host") not in consumers:
                    continue
                if j.get("run"):
                    plans[j["name"]] = j
                elif j["name"] not in plans:
                    plans[j["name"]] = PV.queued_times(j, PV.clock_skew(e))
    wait_items = [w for w in wait_items if w.get("code") not in JOB_LIMIT_CODES]
    agg = aggregate_lane_waiting(wait_items, shared=True)
    out.update(waiting=agg["wait"], dep=agg["dep"], head=agg["head"], bad=agg["bad"], cycles=agg["cycles"],
               bad_deps=agg["bad_deps"], win_deadlock=agg["win_deadlock"], active_wait=agg["active_wait"], cpu_wait=agg["cpu"])
    return out


def _queued_times(jobs: list[dict], plans: dict, t: float, pid: str, par: int = 1, exact: bool = False) -> None:
    """一条车道上排队任务的预计开始与结束：取 worker 推演的（同机各项目一起排），再与这一轮对齐（#64）。
    推演用的在跑任务结束是看板上一轮写的 eta.json（整分钟取整），又是几分钟前算的；运行中的条却是这一轮按进度算的（_job_times），
    原样拼在一起，同一车道上前后两条就重叠或留缝。串行车道一次只跑一个，所以按推演顺序（在跑的在前）走一遍：
    推演里接着前一个开始的（t0 等于前一个推演的 t1：被它挡着）跟着前一个挪，可前可后；不是接着的（等资源、等依赖）不提前，
    只在会和前一个重叠时往后挪；都不早于现在（推演之后该开始还没开始的从现在算）。结束跟着开始挪，
    写了依赖的占位任务结束跟着它等的任务，不随它自己开始晚了往后挪：等的都是这条车道上还没跑完的（pid 是本项目、这一轮定下了结束）时，
    取它们这一轮的结束与它自己的开始里最晚的，往前拉时不留推演的旧结束（#86）；等别的车道、别的项目的，或等的在这条车道上已跑完
    （同名的可能在别处重跑，还会跑的盖过以前的结果，见 Worker.dep_state），这里不知道那边这一轮的结束，仍取 max(推演的结束, 开始)。不归 worker 管的队列没有推演，排队的不写预计时间。
    并行清单（par>1，或运行中调小了 par、在跑的还不止一行，#147）不对齐：几格怎么接、谁等谁只有 worker 的推演（simulate 的窗口）算得对，
    看板照搬推演的时刻，仅旧探针单独展示时把该开始还没开始的从现在算（结束跟着挪）。推演按看板每轮写的 eta.json 重算，落后的至多一轮采集。
    有权威版本的车道（exact）直接使用原始时刻。共享车道在跑的在认领它的那台，积压只在积压推演机的推演里排了一次（已按全池 par 等别处在跑的行），不再按单机串行接一遍。"""
    run = [j for j in jobs if j["status"] == "running"]
    queued = sorted((j for j in jobs if j["status"] == "queued" and plans.get(j["id"])), key=lambda j: plans[j["id"]]["t0"])
    if par > 1 or len(run) > 1 or exact:
        for j in queued:
            pl = plans[j["id"]]
            j["plan_start_ts"] = s = pl["t0"] if exact else max(pl["t0"], t)
            j["eta_ts"] = pl["t1"] if exact else pl["t1"] and (max(pl["t1"], s) if j["hold"] and pl.get("deps") else pl["t1"] + s - pl["t0"])
            if pl.get("after"):
                j["after"] = pl["after"]
        return
    pt1, end = None, None          # 前一个：推演里的结束、这一轮定下的结束
    ends = {}                      # 这条车道上没跑完的：这一轮定下的结束
    for j in run:
        pt1, end = (plans.get(j["id"]) or {}).get("t1"), j.get("eta_ts")
        ends[j["id"]] = end
    for j in queued:
        pl = plans[j["id"]]
        s = pl["t0"] + (end - pt1 if pt1 is not None and end is not None and abs(pl["t0"] - pt1) <= 1 else 0)
        s = max(s, t, end or t)
        j["plan_start_ts"] = s
        if pl["t1"] and j["hold"] and pl.get("deps"):
            same = all(d[0] == pid and ends.get(d[1]) for d in pl["deps"])
            j["eta_ts"] = max([s] + [ends[d[1]] for d in pl["deps"]]) if same else max(pl["t1"], s)
        else:
            j["eta_ts"] = pl["t1"] and pl["t1"] + s - pl["t0"]
        ends[j["id"]] = j["eta_ts"]
        if pl.get("after"):
            j["after"] = pl["after"]          # 等到谁跑完才轮到它（[[项目, 任务]]），时间线在空档上写
        pt1, end = pl["t1"], j["eta_ts"]

def _recompute_all_done_ts(snap: dict, t: float) -> None:
    """按当前车道重算项目级 all_done_ts / eta_reasons / eta_hi（唯一实现，供 _lanes 与查看者视图重算共用）。"""
    busy = [ln for ln in (snap.get("lanes") or ()) if isinstance(ln, dict) and ln.get("unfinished")]
    # 有意暂停的车道没有 ETA，不计；临时主机还在准备的车道完成时刻未知，整个项目的“全部完成”也写未知（#576 审查）
    prep = any(ln.get("prep") and not ln.get("paused") for ln in busy)
    snap["all_done_ts"] = None if prep else max((ln["eta_ts"] for ln in busy if ln.get("eta_ts")), default=None)
    snap.pop("eta_reasons", None)
    snap.pop("eta_hi", None)
    if not prep:
        all_end = cast(float | None, snap["all_done_ts"])
        dom = [ln.get("eta_reasons") for ln in busy if not ln.get("paused") and ln.get("eta_reasons") and (
            all_end is None or (ln.get("eta_ts") is not None and (ln["eta_ts"] - t) >= 0.85 * max(0.0, all_end - t))
        )]
        proj_ers = merge_eta_reasons(dom)
        if proj_ers:
            snap["eta_reasons"] = proj_ers
        if all_end is not None and any(not ln.get("paused") and ln.get("eta_hi") for ln in busy):
            hi_cand = max((ln.get("eta_hi") or ln["eta_ts"] for ln in busy if not ln.get("paused") and ln.get("eta_ts") is not None), default=None)
            proj_hi = clean_eta_hi(hi_cand, all_end)
            if proj_hi is not None:
                snap["eta_hi"] = proj_hi


PROJECT_JOB_STATES = ("done", "failed", "running", "queued", "unknown")


def project_job_counts(jobs: list[dict]) -> dict[str, int]:
    """采集计划项与在线首屏按同一组状态计数，其他状态也计入总数。"""
    counts = dict.fromkeys(PROJECT_JOB_STATES, 0)
    for job in jobs:
        status = job.get("status")
        if status in PROJECT_JOB_STATES:
            counts[status] += 1
    return {"total": len(jobs), **counts}


def project_lite_projection(view: dict, *, window_s: int = 48 * 3600) -> dict:
    """只裁剪已授权的完整视图。窗口锚定采集时间，版本与完整视图一致。"""
    jobs = view.get("jobs") or []
    since = (view.get("generated") or 0) - window_s
    lanes = {lane["id"]: dict(total=0, done=0, active=0) for lane in view.get("lanes") or [] if "id" in lane}
    by_group: dict[str, list[dict]] = {}
    deps: set[str] = set()
    included = []
    for j in jobs:
        done = j.get("status") == "done"
        if (lane := j.get("lane")) is not None:
            if lane not in lanes:
                lanes[lane] = dict(total=0, done=0, active=0)
            lanes[lane]["total"] += 1
            lanes[lane]["done" if done else "active"] += 1
        if (gid := j.get("group")) is not None:
            by_group.setdefault(gid, []).append(j)
        keep = not done or any(j.get(k) is not None and j[k] >= since for k in ("start_ts", "end_ts", "log_mtime"))
        included.append(keep)
        if keep:
            for key in ("deps", "wait"):
                deps.update(name for p, name in clean_dep_pairs(j.get(key)) if p == view.get("id"))

    groups = []
    for g in view.get("groups") or []:
        members = by_group.get(g["id"], [])
        # 与 page.js 的 buildGroupFinMap 一致，取所有正结束时间中的最大值。
        fin = max((j.get("end_ts") or 0 for j in members), default=0)
        groups.append({**g, **project_job_counts(members), "fin_ts": max(0, fin)})
    kept = []
    for j, keep in zip(jobs, included):
        if keep:
            kept.append(j)
        elif j.get("id") in deps:
            ref = {k: j[k] for k in ("id", "lane", "host", "group", "hold", "status", "start_ts", "end_ts") if k in j}
            kept.append(dict(ref, dep_ref=True))
    curves = ("history", "util_hourly", "cpu_hourly")
    meta = dict(window_s=window_s, timeline_since=since, jobs_total=len(jobs), jobs_included=len(kept),
                jobs_omitted=len(jobs) - len(kept), history_omitted=any(view.get(k) for k in curves),
                lane_job_counts=lanes, kpi_jobs=project_job_counts([j for j in jobs if not j.get("hold")]))
    lite = {k: v for k, v in view.items() if k not in curves}
    lite.update(jobs=kept, groups=groups, lite=True, lite_meta=meta)
    return lite


def _groups(cfg: dict, snap: dict, state: dict, ratios: dict, *, prev_groups: dict[str, dict] | None = None) -> None:
    """计划项（唯一实现，供 collect.build 与查看者视图重算共用）：配置的在前，自动归组的按首次出现排在后面（颜色记在状态里不随顺序变）；各项的状态、任务计数、实际/估时、预计完成。"""
    groups = cfg["groups"]
    ids = {g["id"] for g in groups}
    colors = state.setdefault("auto_group_colors", {})
    fixed = {g["color"] for g in groups if g.get("color")}
    auto_groups = []
    by_group: dict[str, list[DB.JsonRow]] = {}
    for j in snap["jobs"]:
        gid = j.get("group")
        if gid or gid in ids:
            by_group.setdefault(gid, []).append(j)
        if gid and gid not in ids:
            ids.add(gid)
            prev_a = (prev_groups or {}).get(gid) or {}
            auto_groups.append({
                "id": gid,
                "label": prev_a.get("label") or (gid + "*"),
                "color": prev_a.get("color") or pick_color(colors, gid, fixed),
                "auto": True,
            })
    all_groups = groups + auto_groups
    pcol = snap.get("project_color")
    for g in all_groups:
        gid = g["id"]
        prev_g = (prev_groups or {}).get(gid) or {}
        js = by_group.get(gid, [])
        st = project_job_counts(js)
        marked = False
        dw = g.get("done_when")
        if isinstance(dw, dict) and dw.get("file") and dw.get("pattern") and dw.get("src"):
            try:
                marked = re.search(dw["pattern"], Path(dw["file"]).read_text(encoding="utf-8"), re.M) is not None
            except OSError:
                pass
        elif prev_g.get("done_when") and prev_g.get("status") == "完成":
            marked = True
        has_dw = bool(dw or prev_g.get("done_when"))
        if marked and not (st["running"] or st["queued"] or st["unknown"]):   # 队列里还有任务或结果未确认时不误报完成
            status = "完成"
        elif st["running"]:
            status = "运行中"
        elif st["queued"]:
            status = "排队中"
        elif js:
            status = "有失败" if st["failed"] else "结果待确认" if st["unknown"] else ("跑完待汇总" if has_dw else "完成")
        else:
            status = "未排队"
        unfinished = [j for j in js if j.get("status") in ("running", "queued")]
        ends = [j.get("eta_ts") for j in unfinished]
        gcol, _ = effective_group_color(g, len(all_groups), pcol)
        dw_view = (
            {"file": Path(dw["src"]).name, "pattern": dw["pattern"]}
            if (isinstance(dw, dict) and dw.get("src"))
            else (dw if isinstance(dw, dict) else prev_g.get("done_when"))
        )
        snap["groups"].append({"id": gid, "label": g.get("label") or prev_g.get("label") or gid, "color": gcol, "status": status, "auto": g.get("auto", False),
                               "done_when": dw_view,   # 待汇总时页面提示勾哪里：monitor.toml 里写的那个文件（读的是登记目录里的副本）
                               **st, "ratios": sorted(ratios.get(gid, {}).values(), key=lambda x: x["cls"]),   # 各类任务的 实际/估时；open：这类还有没跑完的（页面的范围只算这些）
                               "eta_ts": max(cast(list[float], ends)) if unfinished and None not in ends else None})   # 与车道同一口径：有推演不出的就不写


def _host_alerts(cfg: dict, snap: dict, state: dict, hist: list[dict], glob_snap: dict, t: float) -> None:
    """主机级告警：GPU 空转（还有任务未完成、利用率却一直低，写明各车道在做什么）、CPU 持续被限流且本项目有超核的任务、开跑核数给少给多（只给会话）、drain 挡住本项目的任务、空闲关机风险（when_idle 检查）。"""
    al_cfg, alerts, hstate = cfg["alerts"], snap["alerts"], state.setdefault("hosts", {})
    fits: _CpuFits = {}                                     # (how, 类按什么认, 类) → [(运行中任务, cpu_fit, 在哪, 哪台)]：cpu_low:、cpu_high: 跨主机合并（_cpu_fit_alerts）
    ram_fits: _RamFits = {}                                 # (类按什么认, 类) → [(运行中任务, ram_fit, 在哪, 哪台)]：ram_high: 跨主机合并（_ram_fit_alerts，#873）
    vram_fits: _RamFits = {}
    spec_rates: dict[str, float] | None = None    # 仅在按时计费临时主机缺 cu_rate 时惰性查询近 30 天规格速率（S7，#726）
    lane_host_map = {ln["id"]: ln["host"] for ln in snap["lanes"]}
    gpu_jobs_by_host: dict[str, list[dict]] = {}
    for j in snap["jobs"]:
        if j.get("status") == "running" and job_needs_gpu(j):
            hid = j.get("host") or lane_host_map.get(j.get("lane"))
            if hid:
                gpu_jobs_by_host.setdefault(hid, []).append(j)
    shared_lanes = [ln for ln in snap["lanes"] if (ln.get("shared") or ln.get("pool")) and not ln.get("stale") and ln.get("root") and ln.get("queue")]
    shared_by_sq = {(ln.get("shared"), list_key(ln["root"], ln["queue"])): ln for ln in shared_lanes if ln.get("shared")}
    shared_by_q = {list_key(ln["root"], ln["queue"]): ln for ln in shared_lanes}
    snap_host_ids = {hd["id"] for hd in snap["hosts"]}

    def _collect_fits(st_dict: dict | None, h_label: str, local_by_q: dict) -> None:
        for r in (st_dict or {}).get("running") or []:
            if r.get("kind") != "queue" or r.get("project") != cfg["id"]:
                continue
            lp = list_key(r.get("root"), r.get("queue"))
            lane = local_by_q.get(lp)
            if lane is None and (shared_by_sq or shared_by_q):
                sh = r.get("shared")
                lane = (shared_by_sq.get((sh, lp)) if sh else None) or shared_by_q.get(lp)
            if lane is None:
                continue
            where = f"{h_label} {lane['label']}"
            f = r.get("cpu_fit")
            if f and f.get("sug"):
                # 类连同来源（by：tag 还是去种子号的名字）认：tag 恰好等于另一类的名字时不合并（#99）。
                # 还没升级的 worker 不给 cls：按任务名各报一条（by 记 job；部署拉起新 worker 后就没有了）
                by, cls = (f.get("by") or "name", f["cls"]) if f.get("cls") else ("job", r["name"])
                fits.setdefault((f["how"], by, cls), []).append((r, f, where, h_label))
            rf = r.get("ram_fit")
            if rf and rf.get("sug"):
                by, cls = (rf.get("by") or "name", rf["cls"]) if rf.get("cls") else ("job", r["name"])
                ram_fits.setdefault((by, cls), []).append((r, rf, where, h_label))
            vf = r.get("vram_fit")
            if vf:
                vram_fits.setdefault((vf["by"], vf["cls"]), []).append((r, vf, where, h_label))

    for hd in snap["hosts"]:
        if not hd["ok"] or hd.get("stale") or hd.get("pool"):
            continue
        hcaps = caps_of_entry(hd)
        tight_idle = supports(hcaps, "gpu_idle_tight")[0]
        lanes = [ln for ln in snap["lanes"] if ln["host"] == hd["id"]]
        spec_rates, hs, st, all_proj_run_gpu = _gpu_idle_alerts(
            cfg, snap, glob_snap, hist, hstate, t, hd, lanes, lane_host_map, tight_idle, spec_rates, al_cfg, alerts,
            state.get("segments", {}), gpu_jobs_by_host.get(hd["id"], []),
        )
        if hcaps.runner != "worker":
            continue
        _worker_alerts(cfg, snap, hd, hs, st, lanes, all_proj_run_gpu, t, alerts, _collect_fits)

    if shared_by_sq or shared_by_q:
        # 项目仅配共享算力池（物理成员机不在 snap["hosts"] 中，如 reader_only）时，从全局在线 worker 状态补采共享清单的资源调优建议
        for e in glob_snap.get("hosts", []):
            ehid = e.get("id")
            if not ehid or ehid in snap_host_ids or e.get("error") or e.get("ok") is False or not e.get("status"):
                continue
            if ("worker_up" in e or "worker_slow" in e) and not worker_on(e):
                continue
            _collect_fits(e.get("status"), e.get("label") or str(ehid), {})

    alerts.extend(_cpu_fit_alerts(fits))
    alerts.extend(_ram_fit_alerts(ram_fits))
    alerts.extend(_ram_fit_alerts(vram_fits, vram=True))


def _recent_gpu_progress(j: dict | None, segments: dict, t: float, win: float, skew: float) -> bool:
    """只认可本次运行、本段内实际增加的步数。首采非零也会写 seen 和 last_ts。"""
    if not j or not job_needs_gpu(j) or j.get("start_ts") is None or j.get("suspended") or not EP.is_running_phase(j.get("phase")):
        return False
    seg = segments.get(f"{j['lane']}/{j['id']}") or {}
    ts = seg.get("last_ts")
    if seg.get("run") != j["start_ts"] or not seg.get("advanced"):
        return False
    if not isinstance(ts, (int, float)) or ts <= 0 or ts < j["start_ts"]:
        return False
    board_ts = ts - skew
    return t - win < board_ts <= t


def _gpu_idle_alerts(cfg: dict, snap: dict, glob_snap: dict, hist: list[dict], hstate: dict, t: float, hd: dict,
                     lanes: list[dict], lane_host_map: dict, tight_idle: bool, spec_rates: dict | None,
                     al_cfg: dict, alerts: list[dict], segments: dict, running_gpu_jobs: list[dict]) -> tuple[dict | None, dict, dict | None, list[dict]]:
    """判断一台主机的 GPU 空转，返回本轮复用的规格速率、主机状态、worker 状态和本项目用卡任务。"""
    # 占位、暂停、队首在等依赖的车道不算：卡空着是在等别的任务（依赖等不来另有 dep 告警）；不用卡的任务（车道的 no_gpu，#73）不算：卡本来就不用
    gpu_left = {ln["id"]: ln.get("unfinished", 0) - ln.get("no_gpu", 0) for ln in lanes}
    unfinished = sum(gpu_left[ln["id"]] for ln in lanes if not ln.get("holding") and not ln.get("paused") and not ln.get("dep"))
    # 按时/按 CU 计费临时实例（#690 S7 / #726 / #786）：
    # 经唯一 ephemeral.phase_gpu_idle_mode 判定阶段豁免模式：
    # - "prep"（provisioning/staging/grace）：豁免 gpu_idle；
    # - "postprocess"（显式收尾阶段）：仅在 EP.POSTPROCESS_MAX_S（默认 20 分钟）硬上限内豁免，超时立即恢复常规 gpu_idle 告警防空烧；
    # - "running"（含多路混排只要存在任意 running 要卡任务）：绝不豁免。
    phase_mode = EP.phase_gpu_idle_mode(hd.get("phase"), running_gpu_jobs) if tight_idle else "running"
    if tight_idle:
        if EP._valid_cu_rate(hd.get("cu_rate")) is None and spec_rates is None:
            spec_rates = EP.spec_cu_rates(t)
        eff_min, _cu_rate, rate_desc = EP.gpu_idle_threshold(hd, al_cfg["gpu_idle_min"], spec_rates=spec_rates)
    else:
        eff_min, rate_desc = float(al_cfg["gpu_idle_min"]), ""
    win = eff_min * 60
    hs = hstate.setdefault(hd["id"], {})
    inst_since, in_prep_phase, postprocess_expired, postprocess_elapsed_s = _idle_phase(
        hd, hs, tight_idle, unfinished, running_gpu_jobs, phase_mode, t,
    )
    if tight_idle:
        # 按时计费临时实例按“最后一次活跃/非 ok 之后的连续低利用率尾段”判断空转时长（#726）：
        # 既不受较大采集间隔（如 interval=180s > win/2）截断边界点的困扰，也不被单点采样误触发
        host_pts = [x for x in hist if x.get("host") == hd["id"] and x["t"] >= inst_since]
        low_tail: list[dict] = []
        for x in reversed(host_pts):
            if not x.get("ok") or _hist_gpu_active(x, al_cfg["gpu_idle_util"], raw_util=True):
                break
            low_tail.append(x)
        low_tail.reverse()
        recent = [x for x in host_pts if t - x["t"] <= win and x.get("ok")]
    else:
        low_tail = []
        recent = [x for x in hist if x.get("host") == hd["id"] and t - x["t"] <= win + 60 and x["t"] >= inst_since and x.get("ok")]
    # 记录主机从空闲（无待办要卡任务）切入有要卡任务的时刻（#491）：刚切入未满 win 秒时不拿提交前空闲保活历史顶锅；
    # 旧状态缺键时 hs.get("work_since") 为 None（非 0），ws==0 → work_long==True，不压制已持续空转的老项目首轮告警
    if not unfinished or in_prep_phase:
        hs["work_since"] = 0
    elif postprocess_expired:
        hs["work_since"] = 0
    elif hs.get("work_since") == 0:
        hs["work_since"] = round(t)
    ws = hs.get("work_since") or 0
    work_long = True if postprocess_expired else (not ws or t - ws >= win)
    # 去保活实时利用率守门（#491）：常驻主机看 worker 去保活 now（仅保活时为 0）；
    # 按时计费临时实例无 ka.sh 保活，直接看客户端实时 util，与 raw_util=True 历史口径一致（#726）
    if tight_idle:
        now_active = any((g.get("util") or 0) >= al_cfg["gpu_idle_util"] for g in hd.get("gpus") or ())
    else:
        now_active = any((b.get("now") or 0) >= al_cfg["gpu_idle_util"] for b in hd.get("busy") or ())
    # 外部活跃占卡默认整卡暂停放新任务，或全为 MPS 逻辑卡（不采集实时利用率，util 为 None，#114）：不报 gpu_idle 异常，免得反复叫醒 labmon wait
    all_unacct = bool(hd.get("gpus")) and all(g.get("unacct_paused") for g in hd["gpus"])
    all_mps = bool(hd.get("gpus")) and all(g.get("backend") == "mps" for g in hd["gpus"])
    if tight_idle:
        win_slack = min(150.0, win * 0.25)
        idle_hist_ok = bool(len(low_tail) >= 2 and t - low_tail[0]["t"] >= win - win_slack)
    else:
        idle_hist_ok = bool(
            recent and t - recent[0]["t"] >= win - 150
            and all(not _hist_gpu_active(x, al_cfg["gpu_idle_util"]) for x in recent)
        )
    # 工作台快照里这台 worker 的状态（多卡按任务绑定卡集合判活、/dev/shm 提示与 CPU 限流共用，#889）
    entry = next((e for e in glob_snap.get("hosts", []) if e.get("id") == hd["id"]), {})
    st = entry.get("status") if not entry.get("error") else None
    skew = host_skew(entry, glob_snap.get("generated") or t)
    hd_gpus = hd.get("gpus") or []
    hd_busy = hd.get("busy") or []
    all_proj_run_gpu: list[dict] = [
        j for j in (st.get("running") or ())
        if isinstance(j, dict) and j.get("project") == cfg["id"]
        and not is_hold(j.get("name")) and (j.get("gpus") or ())
    ] if isinstance(st, dict) else []
    proj_run_gpu: list[dict] = all_proj_run_gpu if (not tight_idle and len(hd_gpus) > 1) else []
    # 多卡常驻主机有本项目在跑 GPU 任务时：按每个任务的绑定卡集合整体判活（任 1 张卡活跃即整任务活跃，PP 气泡不误报；
    # 仅当该任务全部绑定卡持续低载满 gpu_idle_min 且任务已运行满 win 才报警；不同任务彼此独立，#889）
    missing = (hd.get("gpus_stale") or hd.get("gpu_procs_ok") is False or
               any(g.get("backend") == "rocm" and g.get("util") is None for g in hd_gpus))
    if proj_run_gpu and not missing:
        _multi_gpu_idle_alerts(hd, hs, cast(dict, st), hd_gpus, hd_busy, proj_run_gpu, snap, lane_host_map,
                               in_prep_phase, recent, win, t, al_cfg, alerts, segments, skew)
    else:
        hs.pop("gpu_idle_jobs", None)
        idle_gpu = bool(unfinished and not in_prep_phase and hd.get("gpus") and not all_unacct and not all_mps and not missing and not now_active and work_long and idle_hist_ok)
        used = bool(recent) and _hist_gpu_active(recent[-1], al_cfg["gpu_idle_util"], raw_util=tight_idle)
        # 整机只有一个告警键，并发时不能让一个任务的步进掩盖另一个任务停滞。计费机只补提示。
        advancing = bool(running_gpu_jobs) and (any if tight_idle else all)(
            _recent_gpu_progress(j, segments, t, win, skew) for j in running_gpu_jobs
        )
        since = _idle_stretch(hs, idle_gpu, used, win, t, advancing=advancing and not tight_idle)
        if since is not None:
            _append_gpu_idle_alert(hd, lanes, gpu_left, snap, t + skew, postprocess_expired, postprocess_elapsed_s,
                                   tight_idle, rate_desc, eff_min, unfinished, al_cfg, since, alerts, advancing)
    return spec_rates, hs, st, all_proj_run_gpu


def _idle_phase(hd: dict, hs: dict, tight_idle: bool, unfinished: int, running_gpu_jobs: list[dict],
                phase_mode: str, t: float) -> tuple[float, bool, bool, float]:
    """更新实例和收尾计时，返回历史起点、阶段豁免、收尾是否超时与已用秒数。"""
    # 同 host_id 更换 instance_id 时重置空转段、切入时刻、收尾计时与历史起点，避免旧实例去重键吞掉新实例空转告警或旧历史误顶锅（#726、#786）
    inst_id = hd.get("instance_id") if tight_idle else None
    if inst_id:
        if hs.get("instance_id") and hs["instance_id"] != inst_id:
            hs["gpu_idle"] = None
            hs["work_since"] = 0
            hs["inst_since"] = round(t)
            hs["postprocess_jobs"] = None
            hs["postprocess_exempt"] = False
        hs["instance_id"] = inst_id
    inst_since = (hs.get("inst_since") or 0) if inst_id else 0
    # 显式 postprocess 收尾阶段硬时长上限计时（#786）：按单个任务的运行身份保留收尾起点，
    # 绝不因同机其他并行任务结束或切换而重置仍在收尾任务的计时；
    # 有效豁免期内免报 gpu_idle；任一收尾任务超时后立即解除豁免且不再追加 work_since 宽限，当轮即可恢复 gpu_idle 告警。
    hs.pop("postprocess_since", None)
    hs.pop("postprocess_key", None)
    old_pp = cast(dict[str, int], hs.get("postprocess_jobs")) if isinstance(hs.get("postprocess_jobs"), dict) else {}
    was_pp_exempt = bool(hs.get("postprocess_exempt"))
    postprocess_expired = False
    postprocess_elapsed_s = 0.0
    if tight_idle and unfinished:
        new_pp: dict[str, int] = {}
        for j in running_gpu_jobs:
            if j.get("phase") == "postprocess":
                st_s = str(round(float(j["start_ts"]))) if j.get("start_ts") is not None else ""
                rk = f"{j.get('lane') or ''}/{j['id']}:{st_s}"
                new_pp[rk] = int(old_pp.get(rk) or round(t))
        if not running_gpu_jobs and hd.get("phase") == "postprocess":
            new_pp["__host__"] = int(old_pp.get("__host__") or round(t))
        hs["postprocess_jobs"] = new_pp or None
        if phase_mode == "postprocess" and new_pp:
            oldest_pp = min(new_pp.values())
            postprocess_elapsed_s = max(0.0, t - float(oldest_pp))
            if postprocess_elapsed_s >= EP.POSTPROCESS_MAX_S:
                postprocess_expired = True
                in_prep_phase = False
                hs["postprocess_exempt"] = False
            else:
                in_prep_phase = True
                hs["postprocess_exempt"] = True
        else:
            hs["postprocess_exempt"] = False
            in_prep_phase = (phase_mode == "prep")
            if was_pp_exempt and not in_prep_phase:
                # 从 postprocess 正常退出切回 running：给新 running 阶段重置 work_since，避免收尾期低利用率历史立刻误顶锅
                hs["work_since"] = round(t)
    else:
        hs["postprocess_jobs"] = None
        hs["postprocess_exempt"] = False
        in_prep_phase = (phase_mode == "prep")
    return inst_since, in_prep_phase, postprocess_expired, postprocess_elapsed_s


def _gpu_positions(hd_gpus: list[dict], st: dict) -> tuple[dict[str, int], dict[str, int]]:
    """按 UUID 对齐历史采样中的卡位置和告警展示的卡号。"""
    idx2pos = {g.get("index"): pos for pos, g in enumerate(hd_gpus) if g.get("index") is not None}
    u2pos: dict[str, int] = {}
    u2idx: dict[str, int] = {}
    for pos, g in enumerate(hd_gpus):
        if g.get("uuid"):
            u2pos[g["uuid"]] = pos
            if g.get("index") is not None:
                u2idx[g["uuid"]] = int(g["index"])
    for g in ((st.get("info") or {}).get("gpus") or ()):
        if isinstance(g, dict) and g.get("uuid") and g.get("i") is not None:
            gi = int(g["i"])
            u2idx.setdefault(g["uuid"], gi)
            if gi in idx2pos and not hd_gpus[idx2pos[gi]].get("uuid"):
                u2pos.setdefault(g["uuid"], idx2pos[gi])
    return u2pos, u2idx


def _idle_job_indexes(snap: dict, hd: dict, lane_host_map: dict, proj_run_gpu: list[dict]) -> tuple[
    dict[str, dict], dict[str, str], dict[tuple[str, str], dict], dict[str, list[dict]], dict[str, int],
]:
    # 关联 snap["jobs"] 中的运行中行：同步识别 SIGSTOP 挂起态（suspended）与显式阶段（phase=prep/postprocess），
    # 严格按清单路径隔离同名任务，杜绝同机不同清单同名任务状态/挂起/收尾与告警键互串（#889）
    lane_by_id = {ln["id"]: ln for ln in snap["lanes"]}
    lane_id_by_lp: dict[str, str] = {}
    for ln in snap["lanes"]:
        if ln.get("root") and ln.get("queue"):
            lane_id_by_lp.setdefault(list_key(ln["root"], ln["queue"]), str(ln["id"]))
    snap_run_by: dict[tuple[str, str], dict] = {}
    snap_run_by_name_list: dict[str, list[dict]] = {}
    for sj in snap["jobs"]:
        if sj.get("status") != "running":
            continue
        sj_host = sj.get("host") or lane_host_map.get(sj.get("lane"))
        if sj_host != hd["id"]:
            ln_s = lane_by_id.get(sj.get("lane"))
            if not (ln_s and (ln_s.get("shared") or ln_s.get("pool"))):
                continue
        sid = str(sj.get("id") or "")
        if not sid:
            continue
        ln_s = lane_by_id.get(sj.get("lane")) or {}
        if ln_s.get("root") and ln_s.get("queue"):
            snap_run_by[(list_key(ln_s["root"], ln_s["queue"]), sid)] = sj
        snap_run_by_name_list.setdefault(sid, []).append(sj)
    run_name_cnt: dict[str, int] = {}
    for j in proj_run_gpu:
        jn = str(j.get("name") or "")
        run_name_cnt[jn] = run_name_cnt.get(jn, 0) + 1
    return lane_by_id, lane_id_by_lp, snap_run_by, snap_run_by_name_list, run_name_cnt


def _multi_gpu_idle_alerts(hd: dict, hs: dict, st: dict, hd_gpus: list[dict], hd_busy: list[dict], proj_run_gpu: list[dict],
                           snap: dict, lane_host_map: dict, in_prep_phase: bool, recent: list[dict], win: float,
                           t: float, al_cfg: dict, alerts: list[dict], segments: dict, skew: float) -> None:
    """逐任务检查所有绑定卡，保留仍在运行的任务的空转计时。"""
    u2pos, u2idx = _gpu_positions(hd_gpus, st)
    lane_by_id, lane_id_by_lp, snap_run_by, snap_run_by_name_list, run_name_cnt = _idle_job_indexes(
        snap, hd, lane_host_map, proj_run_gpu,
    )
    job_states = cast(dict[str, dict], hs.get("gpu_idle_jobs")) if isinstance(hs.get("gpu_idle_jobs"), dict) else {}
    live_jkeys: set[str] = set()
    busy_by_i = {b.get("i"): b for b in hd_busy if isinstance(b, dict) and b.get("i") is not None}
    for j in proj_run_gpu:
        jname = str(j.get("name") or "")
        jt0 = float(j["t0"]) if isinstance(j.get("t0"), (int, float)) and not isinstance(j.get("t0"), bool) else 0.0
        jgpus = list(j.get("gpus") or ())
        card_pos = sorted({u2pos[u] for u in jgpus if u in u2pos})
        if not card_pos:
            card_pos = list(range(len(hd_gpus)))
        lp_j = list_key(j.get("root"), j.get("queue")) if j.get("root") and j.get("queue") else None
        if lp_j:
            scope_tag = lane_id_by_lp.get(lp_j) or f"q-{hashlib.sha1(lp_j.encode()).hexdigest()[:8]}"
            sj = snap_run_by.get((lp_j, jname))
        else:
            if j.get("key"):
                scope_tag = f"k-{hashlib.sha1(str(j['key']).encode()).hexdigest()[:8]}"
            elif run_name_cnt.get(jname, 0) > 1:
                scope_tag = f"g{'_'.join(str(p) for p in card_pos)}"
            else:
                scope_tag = None
            cands_sj = snap_run_by_name_list.get(jname) or ()
            sj = cands_sj[0] if (run_name_cnt.get(jname, 0) == 1 and len(cands_sj) == 1) else None
        jkey = f"{scope_tag}:{jname}:{round(jt0)}" if scope_tag else f"{jname}:{round(jt0)}"
        live_jkeys.add(jkey)
        jst = job_states.setdefault(jkey, {})
        # 挂起任务（worker use.sus_on 或 snap["jobs"] suspended）不误报 gpu_idle
        if j.get("suspended") or bool((j.get("use") or {}).get("sus_on")) or bool((sj or {}).get("suspended")):
            continue
        # 准备/收尾阶段豁免与 20 分钟硬上限（对齐 1 卡分支与 #786）：
        j_phase = (sj or {}).get("phase") or hd.get("phase")
        j_pmode = EP.phase_gpu_idle_mode(j_phase, []) if j_phase else "running"
        if in_prep_phase or j_pmode == "prep":
            jst.pop("pp_since", None)
            continue
        if j_pmode == "postprocess":
            pp_s = int(jst.get("pp_since") or round(t))
            jst["pp_since"] = pp_s
            if t - float(pp_s) < EP.POSTPROCESS_MAX_S:
                continue
        else:
            if jst.pop("pp_since", None) is not None:
                jst["pp_end"] = round(t)
        bound_gpus = [hd_gpus[p] for p in card_pos if p < len(hd_gpus)]
        if bound_gpus and (all(g.get("unacct_paused") for g in bound_gpus) or all(g.get("backend") == "mps" for g in bound_gpus)):
            continue
        job_now_active = any(
            ((((busy_by_i.get(hd_gpus[p].get("index")) if p < len(hd_gpus) else None)
               or (hd_busy[p] if p < len(hd_busy) else {})).get("now")) or 0) >= al_cfg["gpu_idle_util"]
            for p in card_pos
        )
        # 开跑和最近步进共用同一执行机偏差，历史利用率和收尾期限均为看板时间。
        jt0_board = min(t, jt0 - skew) if jt0 else jt0
        pp_end = float(jst.get("pp_end") or 0.0)
        jt0_eff = max(jt0_board, pp_end) if jt0_board else pp_end
        j_recent = [x for x in recent if not jt0_eff or x["t"] >= jt0_eff - 60]
        run_long = (not jt0_eff) or (t - jt0_eff >= win)
        j_hist_ok = bool(
            run_long and j_recent and t - j_recent[0]["t"] >= win - 150
            and all(not _hist_gpu_active(x, al_cfg["gpu_idle_util"], idxs=card_pos) for x in j_recent)
        )
        job_idle = bool(not job_now_active and j_hist_ok)
        job_used = bool(j_recent) and _hist_gpu_active(j_recent[-1], al_cfg["gpu_idle_util"], idxs=card_pos)
        jsince = _idle_stretch(jst, job_idle, job_used, win, t, advancing=_recent_gpu_progress(sj, segments, t, win, skew))
        if jsince is not None:
            c_idxs = sorted({u2idx[u] for u in jgpus if u in u2idx} or {hd_gpus[p].get("index", p) for p in card_pos if p < len(hd_gpus)})
            c_label = "GPU " + ",".join(str(i) for i in c_idxs)
            ln_lbl = (lane_by_id.get(scope_tag) or {}).get("label") if scope_tag else None
            host_tag = f"{hd['label']}（{ln_lbl}）" if ln_lbl else hd["label"]
            akey = f"gpu_idle:{hd['id']}:{scope_tag}:{jname}:{jsince}" if scope_tag else f"gpu_idle:{hd['id']}:{jname}:{jsince}"
            alerts.append(alert(
                akey, "agent",
                i18n.Notice(f"{host_tag} 任务 {jname}（{c_label}）：全部绑定卡 GPU 利用率（近 10 分钟平均，只有保活时按 0）"
                            f"已 {al_cfg['gpu_idle_min']} 分钟低于 {al_cfg['gpu_idle_util']:.0f}%，请检查是否死锁或卡住",
                            "notify.gpu_job_idle", {"host": hd["label"], "job": jname, "cards": c_label,
                                                    "minutes": al_cfg["gpu_idle_min"], "util": f"{al_cfg['gpu_idle_util']:.0f}"}),
            ))
    hs["gpu_idle_jobs"] = {k: v for k, v in job_states.items() if k in live_jkeys}
    hs["gpu_idle"] = None


def _append_gpu_idle_alert(hd: dict, lanes: list[dict], gpu_left: dict, snap: dict, host_t: float,
                           postprocess_expired: bool, postprocess_elapsed_s: float, tight_idle: bool,
                           rate_desc: str, eff_min: float, unfinished: int, al_cfg: dict, since: int | None,
                           alerts: list[dict], advancing: bool) -> None:
    # 写明各车道当前在做什么，便于判断是有意让出 GPU 还是卡住了
    why = []
    for ln in lanes:
        if ln.get("unfinished") and not gpu_left[ln["id"]]:
            continue                      # 只剩不用卡的任务的车道与 GPU 空着无关，不列
        j = next((x for x in snap["jobs"] if x["lane"] == ln["id"] and x["status"] == "running"
                  and (x.get("host") or ln["host"]) == hd["id"]), None)
        if ln.get("paused"):
            why.append(f"{ln['label']} 已暂停")
        elif j is None:
            why.append((f"{ln['label']} 等待中：{ln['waiting']}" if ln.get("waiting") else f"{ln['label']} 没有运行中的任务")
                       if ln.get("unfinished") else None)
        elif j.get("suspended"):
            why.append(f"{j['id']} 被挂起")
        elif j.get("hold"):
            why.append(f"{j['id']} 暂停中")
        elif j.get("log_mtime"):
            why.append(f"{j['id']} 日志 {max(0, host_t - j['log_mtime']) / 60:.0f} 分钟前更新")
    why = [w for w in why if w]
    if postprocess_expired:
        why.insert(0, f"收尾阶段（postprocess）已持续 {postprocess_elapsed_s / 60:.0f} 分钟，超过 {EP.POSTPROCESS_MAX_MIN} 分钟上限")
    if tight_idle:
        if advancing:
            why.insert(0, "有任务进度仍在推进，请核查是否退回 CPU 执行或占卡等待 I/O")
        res_s = _gpu_idle_res_summary(hd)
        rate_s = f"（{rate_desc}，门槛按 CU 速率收紧至 {eff_min:g} 分钟）" if rate_desc else f"（按时计费，门槛收紧至 {eff_min:g} 分钟）"
        head = (f"{hd['label']}{rate_s}：还有 {unfinished} 个{'要用卡的' if any(ln.get('no_gpu') for ln in lanes) else ''}任务未完成，"
                f"GPU 利用率已 {eff_min:g} 分钟低于 {al_cfg['gpu_idle_util']:.0f}%"
                + (f"，{res_s}" if res_s else "")
                + (f"（{'；'.join(why)}）" if why else ""))
        page_why = f"，{'；'.join(why)}" if why else ""
        page_res = f"，{res_s}" if res_s else ""
        page_msg = (f"{hd['label']} GPU 空转：已 {eff_min:g} 分钟低于 {al_cfg['gpu_idle_util']:.0f}%{page_res}"
                    f"（剩 {unfinished} 个任务{page_why}），不用就停实例免烧 CU")
        agent_msg = f"{head}。先检查任务是否卡住或未用到 GPU；无需继续就执行 labmon colab stop 停实例（或看板「停止实例」）止损"
        page_msg = i18n.Notice(page_msg, "notify.gpu_idle", {"host": hd["label"], "minutes": f"{eff_min:g}",
                                                             "util": f"{al_cfg['gpu_idle_util']:.0f}", "count": unfinished})
        alerts.append(alert(f"gpu_idle:{hd['id']}:{since}", "both", agent_msg, page_msg))
    else:
        alerts.append(alert(f"gpu_idle:{hd['id']}:{since}", "agent", i18n.Notice(
                            f"{hd['label']}：还有 {unfinished} 个{'要用卡的' if any(ln.get('no_gpu') for ln in lanes) else ''}任务未完成，"
                            f"GPU 利用率（近 10 分钟平均，只有保活时按 0）已 {al_cfg['gpu_idle_min']} 分钟低于 {al_cfg['gpu_idle_util']:.0f}%"
                            + (f"（{'；'.join(why)}）" if why else ""), "notify.gpu_host_idle",
                            {"host": hd["label"], "count": unfinished, "minutes": al_cfg["gpu_idle_min"],
                             "util": f"{al_cfg['gpu_idle_util']:.0f}"})))


def _worker_alerts(cfg: dict, snap: dict, hd: dict, hs: dict, st: dict | None, lanes: list[dict],
                   all_proj_run_gpu: list[dict], t: float, alerts: list[dict], _collect_fits: Callable[[dict | None, str, dict], None]) -> None:
    """检查共享内存、CPU 限流、排空与空闲关机风险，收集跨主机合并的资源建议。"""
    shm_w = shm_small_warn((st.get("info") or {}).get("rootfs"), running=all_proj_run_gpu) if isinstance(st, dict) else None
    if shm_w:
        alerts.append(alert(f"shm_small:{hd['id']}", "user", i18n.Notice(f"{hd['label']}：{shm_w}", "notify.shm", {"host": hd["label"]})))
    # CPU 被配额限流（#39）：worker 判的（Worker.throttle，门槛只在那边），持续满时本项目有超核的任务才报；key 带这一段的起点，同一段只叫醒一次
    th = (st or {}).get("throttle")
    over = [o for o in (th or {}).get("over") or [] if o.get("project") == cfg["id"]] if (th or {}).get("alert") else []
    if over:
        who = "、".join(f"{o['name']} 实测 {o['cores']:g} 核（给 {o['give']} 核）" for o in over)
        thr = "" if cast(dict, th).get("thr") is None else f" {cast(dict, th)['thr']:g}%"
        say = f"{hd['label']}：容器 CPU 被配额限流{thr}（已持续 {fmt_dur(cast(dict, th)['for'])}），本项目超核的任务：{who}"
        alerts.append(alert(f"throttle:{hd['id']}:{cast(dict, th)['since']}", "both",
                            f"{say}。没设的 OMP/MKL/OPENBLAS 线程数 worker 已缺省成 $LABMON_CPUS，仍超核的是别处写死了：查代码、.env 与清单行前缀里的线程数与进程数"
                            "（OMP_NUM_THREADS 等、torch.set_num_threads、DataLoader num_workers、进程池；按 nproc 取的是宿主机的核数），改成按 $LABMON_CPUS；"
                            "确实要更多核就在清单那一行写 cpus=，下次放行按它记账",
                            i18n.Notice(say, "notify.throttle", {"host": hd["label"], "rate": thr,
                                                                "jobs": ", ".join(o["name"] for o in over)})))
    # worker 判断核数是否合适、手写内存和显存是否偏高。本项目的清单任务才报，只给会话。
    # 车道按清单认（目录 + 清单，list_key），同时支持共有池/同盘域共享清单车道（lane.host 为 pool/pool:<id>/domain）。
    # 按类（cls：tag，否则去种子号同名）跨主机合并、循环后一起报（#91）
    by_q = {list_key(ln["root"], ln["queue"]): ln for ln in lanes if ln.get("root") and ln.get("queue")}
    _collect_fits(st, hd["label"], by_q)
    # drain 是整台主机的（续租预备、跑完就还、别的会话手动下的）：挡住本项目的任务时报一次，免得会话一直睡着不知道
    dr = [ln for ln in lanes if ln.get("held") == "drain" and ln.get("unfinished")]
    if dr:
        ht = max((ln.get("held_t") or 0 for ln in dr), default=0)   # 这条 drain 下的时刻（#129）：撤了再下是新的一件
        alerts.append(alert(f"drain:{hd['id']}" + (f":{ht}" if ht else ""), "agent", i18n.Notice(
                            f"{hd['label']} 不放新任务（{dr[0]['waiting']}），本项目还有 "
                            f"{sum(ln['unfinished'] for ln in dr)} 个任务在等；drain 管整台主机，可能是续租预备、跑完就还或别的会话下的，看工作台的临时指令",
                            "notify.drain", {"host": hd["label"], "count": sum(ln["unfinished"] for ln in dr)})))
    # 空闲关机风险：卡上有进程、或有任务在跑就不算空闲。任务看本项目的车道，同机别的项目的经工作台快照里 worker 的状态看
    # （刚起来还没占卡的也算）；暂停占位不算，它不占卡、只能靠保活。
    ids = {ln["id"] for ln in lanes}
    wrun = (st or {}).get("running") or []
    busy = (any(ln.get("alive") for ln in lanes) or bool(hd.get("gpu_procs")) or any(not j.get("hold") for j in wrun)
            or any(g.get("unacct_paused") for g in hd.get("gpus") or [])
            or any(j["status"] == "running" and not j["hold"] and j["lane"] in ids for j in snap["jobs"]))
    hcfg = next(h for h in cfg["hosts"] if h["id"] == hd["id"])
    idle = [c for c, cd in zip(hcfg["checks"], hd.get("checks") or []) if c.get("when_idle") and cd.get("state") == "fail" and not busy]
    # 队列跑完到 worker 拉起保活之间有约半分钟空档，平台按空闲关机要几个小时：连续空闲 IDLE_GRACE_S 才报
    hs["idle_since"] = (hs.get("idle_since") or t) if idle else None
    for c in idle if hs["idle_since"] and t - hs["idle_since"] >= IDLE_GRACE_S else []:
        idle_say = i18n.notice("idle", host=hd["label"], reason=c["when_idle"])
        alerts.append(alert(f"idle:{hd['id']}:{c['id']}", "both",
                            f"{idle_say}：先看本项目没跑的任务为什么没放（项目页车道状态、labmon worker status {hd['id']}），"
                            f"worker 不在就 labmon worker start {hd['id']}；保活由 worker 管，不自己 ka.sh start", idle_say))


def _gpu_idle_res_summary(hd: dict) -> str:
    """提炼临时实例 gpu_idle 告警的精简资源现场摘要（仅复用快照既有 cpu_pct 与 gpus 显存，单位 MiB → GiB，#848）。"""
    parts: list[str] = []
    cpu_val = hd.get("cpu_pct")
    if cpu_val is None and isinstance(hd.get("cpu"), dict):
        cpu_val = hd["cpu"].get("pct")
    if isinstance(cpu_val, (int, float)) and not isinstance(cpu_val, bool) and math.isfinite(cpu_val):
        pct = min(100.0, max(0.0, float(cpu_val)))
        parts.append(f"CPU {pct:.0f}%")
    valid_gpus: list[tuple[float, float]] = []
    for g in hd.get("gpus") or ():
        if not isinstance(g, dict):
            continue
        u, tot = g.get("mem_used"), g.get("mem_total")
        if (isinstance(u, (int, float)) and not isinstance(u, bool) and math.isfinite(u) and u >= 0
                and isinstance(tot, (int, float)) and not isinstance(tot, bool) and math.isfinite(tot) and tot > 0):
            valid_gpus.append((float(u), float(tot)))
    if valid_gpus:
        if all((u / 1024.0) < 0.5 or (u / tot) < 0.03 for u, tot in valid_gpus):
            parts.append("显存已释放")
        else:
            used_gib = sum(u for u, _ in valid_gpus) / 1024.0
            tot_gib = sum(tot for _, tot in valid_gpus) / 1024.0
            tot_s = f"{tot_gib:.0f}" if tot_gib >= 10.0 else f"{round(tot_gib, 1):g}"
            parts.append(f"显存 {used_gib:.1f}/{tot_s} GiB")
    return "、".join(parts)


def _idle_stretch(hs: dict, idle: bool, used: bool, gap: float, t: float, *, advancing: bool) -> int | None:
    """GPU 空转的这一段从何时起（gpu_idle: 的 key 带它，#129）：条件第一次成立时记下（看板状态里这台的 gpu_idle.since）。
    idle 是整个窗口都低于门槛（_host_alerts 的条件），一个超线样本就让它假上 gpu_idle_min 分钟，不能拿它的否定判结束（Codex 审 #133）；
    所以只在 GPU 真用起来（used：最新一个采样过了门槛）时记 off，连续满 gap（gpu_idle_min）才算这一段结束，中途又有低于门槛的采样就清掉 off。
    门槛两侧短暂来回仍是同一段、同一个 key，labmon wait 不重复叫醒；GPU 真用起来过一阵再空转是新的一段，6 小时内也叫醒。
    返回此刻这一段的起点（不在空转为 None）。"""
    if advancing:  # 常驻任务恢复步进，下一次停滞满窗用新键唤醒会话
        hs["gpu_idle"] = None
        return None
    gi = hs.get("gpu_idle") or {}
    if gi.get("off") and t - gi["off"] >= gap:
        gi = {}
    if idle:
        gi = {"since": gi.get("since") or round(t)}
    elif gi and used:
        gi["off"] = gi.get("off") or round(t)
    elif gi:
        gi.pop("off", None)
    hs["gpu_idle"] = gi or None
    return gi.get("since") if idle else None


def _cpu_fit_alerts(fits: _CpuFits) -> list[dict]:
    """开跑核数给少、给多的告警（只给会话，#46）：同一个项目同一类（tag，否则去种子号同名）的合成一条，跨主机（#91）。
    key cpu_low:<来源>:<类>、cpu_high:<来源>:<类>（来源 tag 或 name，旧 worker 没给类的是 job:<任务名>）不带任务名：同类后面的任务接着被判出来时
    key 不变，消失后 6 小时内再出现不再叫醒（waits._new_alerts，#88）；带来源，tag 恰好等于另一类的名字时两类不共用去冗余记录（#99）。
    给少了的建议值 worker 已按各台的配额、同机别的任务已记的核与同类几条同时在跑封顶（cpu_budget，#112）：各台的值不同时按主机分写，
    并写出各台配额多少、别的任务记了多少（照取最大值写，在配额小的那台上照做会超）。
    fits 由 _host_alerts 收集：(how, 类按什么认, 类) → [(运行中任务, cpu_fit, 在哪, 哪台)]。"""
    out = []
    for (how, by, cls), xs in fits.items():
        names = ", ".join(x[0]["name"] for x in xs)
        if len(xs) == 1:
            subj = f"任务 {xs[0][0]['name']}（{xs[0][2]}）"
        else:                                     # 按主机车道列：本机 车道 1：a_s1、a_s2；别的主机 车道 2：a_s3
            who = "；".join(f"{w}：{'、'.join(x[0]['name'] for x in xs if x[2] == w)}" for w in dict.fromkeys(x[2] for x in xs))
            subj = f"{'同 tag' if by == 'tag' else '同类'} {cls} 的 {len(xs)} 个任务（{who}）"

        def rng(k: Literal["avg", "peak"]) -> str:                               # 几个任务的平均核数、峰值：一样的写一个，否则写范围
            a, b = min(x[1][k] for x in xs), max(x[1][k] for x in xs)
            return f"{a:.1f}" if round(a, 1) == round(b, 1) else f"{a:.1f}–{b:.1f}"
        give = "、".join(f"{g:g}" for g in sorted({x[1]["give"] for x in xs}))
        if how == "low":
            best = {}                             # 各台建议值最大的那一份（同一台同类的封顶相同，give 不同时 2 倍不同）
            for x in xs:
                if x[3] not in best or x[1]["sug"] > best[x[3]]["sug"]:
                    best[x[3]] = x[1]
            sugs = {f["sug"] for f in best.values()}
            advice = ", ".join(f"{host}: cpus={fit['sug']}" for host, fit in best.items())
            write = f"写 cpus={sugs.pop()}" if len(sugs) == 1 else "按主机写 " + "、".join(f"{h} 上 cpus={f['sug']}" for h, f in best.items())
            room = "；".join(_cpu_room_text(h if len(best) > 1 else "这台", f["room"]) for h, f in best.items() if f.get("room"))
            full = any(f.get("room") and f["sug"] >= f["room"]["per"] for f in best.values())   # 建议值已到每条最多能给的
            out.append(alert(f"cpu_low:{by}:{cls}", "agent",
                             i18n.Notice(f"{subj}近 10 分钟均用 {rng('avg')}/{give} 核且卡利用率 <50%：核数可能偏少。"
                                         f"未开跑同类{write}" + (f"（{room}{'，已达上限' if full else ''}）" if room else "")
                                         + "，按 $LABMON_CPUS 设线程，在跑不必停（见 alerts.md）",
                                         "notify.cpu_low", {"jobs": names, "avg": rng("avg"), "give": give.replace("、", ", "), "suggest": advice})))
        else:
            sug = max(x[1]["sug"] for x in xs)
            hint = "、".join(f"{c:g}" for c in sorted({x[0]["cpus"] for x in xs if x[0].get("cpus") is not None})) or "?"
            out.append(alert(f"cpu_high:{by}:{cls}", "agent",
                             i18n.Notice(f"{subj}清单 cpus={hint}（给 {give} 核），1 分钟峰值仅 {rng('peak')} 核：写多了。"
                                         f"同类跑满几次后自动按实测记账，一般不必改；想立即让出核可改为 cpus={sug} 或删 cpus=，在跑不必停（见 alerts.md）",
                                         "notify.cpu_high", {"jobs": names, "hint": hint.replace("、", ", "), "give": give.replace("、", ", "),
                                                             "peak": rng("peak"), "suggest": sug})))
    return out


def _ram_fit_alerts(ram_fits: _RamFits, *, vram: bool = False) -> list[dict]:
    """手写内存或显存偏高提醒（只给实验会话）：同项目同类跨主机合并，不进工作台红点与系统通知。"""
    out = []
    for (by, cls), xs in ram_fits.items():
        names = ", ".join(x[0]["name"] for x in xs)
        if len(xs) == 1:
            subj = f"任务 {xs[0][0]['name']}（{xs[0][2]}）"
        else:
            who = "；".join(f"{w}：{'、'.join(x[0]['name'] for x in xs if x[2] == w)}" for w in dict.fromkeys(x[2] for x in xs))
            subj = f"{'同 tag' if by == 'tag' else '同类'} {cls} 的 {len(xs)} 个任务（{who}）"
        a, b = min(x[1]["peak"] for x in xs), max(x[1]["peak"] for x in xs)
        pk_s = f"{a:.1f}" if round(a, 1) == round(b, 1) else f"{a:.1f}–{b:.1f}"
        field = "vram" if vram else "ram"
        rams = "、".join(f"{v:g}" for v in sorted({x[1][field] for x in xs}))
        if vram:
            clues = "".join(f"{r['name'] + ' ' if len(xs) > 1 else ''}独用期间平均 GPU 利用率约 {f['util_mean']:g}%。"
                            for r, f, _, _ in xs if f.get("util_mean") is not None)
            values = ", ".join(f"{r['name']}: {f['util_mean']:g}%" for r, f, _, _ in xs if f.get("util_mean") is not None)
            out.append(alert(f"vram_high:{by}:{cls}", "agent",
                             i18n.Notice(f"{subj}手写单卡 vram={rams} GiB，实测单卡峰值 {pk_s} GiB。{clues}"
                                         "请核对后续阶段与同族历史，再下调未开跑同类变体的 vram=。在跑任务不必停（见 alerts.md）",
                                         "notify.vram_high", {"jobs": names, "hint": rams.replace("、", ", "), "peak": pk_s,
                                                              "util": i18n.notice("vram_util", values=values) if values else ""})))
            continue
        sug = max(x[1]["sug"] for x in xs)
        out.append(alert(f"ram_high:{by}:{cls}", "agent",
                         i18n.Notice(f"{subj}手写 ram={rams} GiB，稳定运行满 30 分钟实测峰值仅 {pk_s} GiB：提示偏高。"
                                     f"建议将未开跑同类清单下调为 ram={sug} 或删 ram=（避免影响同机排队），在跑任务不必停（见 alerts.md）",
                                     "notify.ram_high", {"jobs": names, "hint": rams.replace("、", ", "), "peak": pk_s, "suggest": sug})))
    return out


def _cpu_room_text(where: str, rm: dict) -> str:
    """cpu_low: 里一台的核预算（worker 的 cpu_budget）：配额、同类几条同时在跑、别的任务已记的、labmon 之外占的、每条最多几核。"""
    bits = [f"{where}配额 {rm['cap']} 核" if where == "这台" else f"{where} 配额 {rm['cap']} 核"]
    if rm.get("same", 1) > 1:
        bits.append(f"同类 {rm['same']} 条同时在跑")
    if rm.get("other", 0) >= 0.1:
        bits.append(f"别的任务记了 {rm['other']:g} 核")
    if rm.get("out", 0) >= 0.1:
        bits.append(f"labmon 之外{'与给对方的预留' if rm.get('kept') else ''}占 {rm['out']:g} 核")
    return "，".join(bits) + f"，每条最多 {rm['per']} 核"


NO_WORK_WAKE_S = 86400   # 项目跑空后这么久内给实验会话那条 no_work:（未挂 wait 且未领走时由 _wait_gone 升级提醒项目主人，#43/#1146）


def _lease_estimate(j: dict, leases: Sequence[R.TaskLease | None], state: dict, prev: dict,
                    t: float, host_t: float) -> tuple[dict | None, str]:
    """推演和进度均已算完。进度必须是同次运行、同一段的两次真步进，重复采样不计数。"""
    running = j["status"] == "running"
    elapsed = j.get("elapsed_min") if running else None
    src = j.get("dur_src") or ""
    duration = j.get("dur_min")
    history = src and dur_tier({"src": src, "min": duration}) >= 3 and (duration or 0) > (elapsed or 0)
    if not history:
        duration, src = j.get("est_min"), "清单估时"
    if not running:
        start = j.get("plan_start_ts")
        eta = j.get("eta_ts") if start and (history or j.get("dur_src") == src) else None
        return R.task_lease_risk(leases, t, duration, plan_start_ts=start, eta_ts=eta), src

    key = f"{j['lane']}/{j['id']}"
    seg = (state.get("segments") or {}).get(key) or {}
    sample = seg.get("last_ts")
    eta_src = j.get("eta_source") or ""
    progress = (eta_by_progress(eta_src) and eta_src != "进度（停了一阵）") or eta_src == "进度（按历史校验）"
    if (progress and seg.get("advanced") and sample and 0 <= host_t - sample < STALE_S
            and len((state.get("progress") or {}).get(key) or []) >= 2 and (j.get("remaining_min") or 0) > 0):
        risk = R.task_lease_risk(leases, t, j["elapsed_min"] + j["remaining_min"],
                                 elapsed_min=elapsed, eta_ts=j["eta_ts"])
        if not risk:
            return None, eta_src
        identity = [seg["run"], seg["k"], risk["kind"]]
        old = prev.get(key) or {}
        confirmed = (old.get("identity") == identity and FO._same_period(old.get("end"), risk["lease_end"])
                     and (sample > old["sample"] or old["confirmed"]))
        state.setdefault("lease_progress", {})[key] = dict(identity=identity, end=risk["lease_end"], sample=sample, confirmed=confirmed)
        if confirmed:
            return risk, eta_src
        # 首次外推越线时，独立的同类或清单估时若已明确超限，仍立即提示。
        if not duration or duration <= j["elapsed_min"]:
            return None, eta_src
    return R.task_lease_risk(leases, t, duration, elapsed_min=elapsed), src


def _task_notice(page: str, lane: str, rows: list[tuple], risk: dict) -> str:
    """沿用租期判定和页面原文，只取推送需要的字段。"""
    if risk["kind"] == "long":
        action = i18n.notice("task_long", hours=f"{risk['limit_s'] / 3600:g}")
    elif risk["kind"] == "unknown":
        action = i18n.notice("task_unknown")
    else:
        action = i18n.notice("task_running" if risk["running"] else "task_queued")
    jobs = ", ".join(r[1] for r in rows[:3]) + (f" … ({len(rows)})" if len(rows) > 3 else "")
    return i18n.Notice(page, "notify.task", {"lane": _lane_location(lane), "jobs": jobs, "at": fmt_time(risk["cutoff_ts"]), "action": action})


def _timed_task(j: dict) -> bool:
    """租期和估时提醒只看可计时的真实任务。"""
    return (j["status"] in ("running", "queued") and _is_real_job(j)
            and not (j.get("verify") or j.get("suspended") or j.get("frozen"))
            and EP.is_running_phase(j.get("phase") or None))


def _est_low_alerts(snap: dict) -> None:
    """单项目内按规范清单和同类归并。每条待跑行最多参与有标签和无标签两次计数。"""
    lanes = {ln["id"]: ln for ln in snap["lanes"]}
    scopes = {lid: F.queue_scope(ln) for lid, ln in lanes.items()
              if not any(ln.get(k) for k in ("stale", "sync_cached", "returned", "missing", "done_lane", "paused"))}
    queued: dict[tuple, dict] = {}
    running: dict[tuple, dict] = {}
    severe: dict[tuple, dict] = {}
    for j in snap["jobs"]:
        tag = j.pop("_est_tag", None) or j.get("tag")
        scope = scopes.get(j["lane"])
        if not scope or not _timed_task(j) or j.get("paused"):
            continue
        name = base_name(j["id"])
        key = (scope, name, tag)
        est = j.get("est_min")
        if j["status"] == "queued":
            queued.setdefault((scope, name, None), {})[j["id"]] = est
            if tag:
                queued.setdefault(key, {})[j["id"]] = est
            continue
        elapsed = j.get("elapsed_min") or 0
        if not isinstance(est, (int, float)) or isinstance(est, bool) or not math.isfinite(est) or est <= 0:
            continue
        if elapsed < 1.5 * est or elapsed - est < 60:
            continue
        # 同类取已跑最久的一条，覆盖所有仍低估的待跑行。无待跑时单独保留严重偏差样本。
        if key not in running or elapsed > running[key]["elapsed_min"]:
            running[key] = j
        if elapsed >= 2 * est and elapsed - est >= 120:
            severe[key] = j

    for key, job in running.items():
        count = sum(e is None or e < job["elapsed_min"] for e in queued.get(key, {}).values())
        if not count:
            if key not in severe:
                continue
            job = severe[key]
        scope, name, tag = key
        cls = f"tag:{tag}:{name}" if tag else f"name:{name}"
        queue = lanes[job["lane"]].get("queue") or job["lane"]
        action = i18n.notice("est_pending", count=count) if count else i18n.notice("est_review")
        msg = i18n.notice("est_low", queue=queue, job=job["id"], estimate=f"{job['est_min']:g}",
                          elapsed=f"{job['elapsed_min']:.0f}", action=action)
        snap["alerts"].append(alert(f"est_low:{scope}:{cls}", "agent", msg))


def _task_lease_alerts(cfg: dict, snap: dict, glob: dict, state: dict, probes: dict, t: float) -> None:
    prev = state.pop("lease_progress", {})
    windows = FO.task_lease_windows(glob, t)
    if not windows:
        return
    hosts = {h["id"]: h for h in glob["hosts"]}
    board_t = glob.get("generated") or t
    clocks = {hid: t + host_skew(e, board_t) for hid, e in hosts.items()}
    readers = {q["id"]: q.get("read_via") or q["host"] for q in cfg["queues"]}
    lanes = {ln["id"]: ln for ln in snap["lanes"]}
    scopes = {}
    for lid, lane in lanes.items():
        reader = readers.get(lid, lane["host"])
        probe = probes.get(reader)
        if (not probe or clocks.get(reader, t) - (probe.get("t") or t) >= STALE_S
                or any(lane.get(k) for k in ("stale", "sync_cached", "returned", "missing", "done_lane"))
                or (lane.get("paused") and lane.get("held") != "deadline")):
            continue
        scopes[lid] = F.queue_scope(lane)
    paused = _project_pause(cfg["id"], glob)
    if paused and paused.get("hosts") is None:
        return
    # 平台与容器上报的到期秒数可能略有偏差。同一期沿用首次提醒的键，文案仍按最新边界计算。
    periods = state["lease_periods"] = {k: end for k, end in state.get("lease_periods", {}).items() if end > t}
    groups: dict[tuple, list[tuple[str, str, dict, str]]] = {}
    for j in snap["jobs"]:
        if j["lane"] not in scopes or not _timed_task(j):
            continue
        lane = lanes[j["lane"]]
        seg = (state.get("segments") or {}).get(f"{j['lane']}/{j['id']}") if j["status"] == "running" else None
        hid = j.get("host") or (seg or {}).get("host") or lane["host"]
        host_t = clocks.get(hid, t)
        overrides = ((hosts.get(hid) or {}).get("status") or {}).get("overrides") or ()
        if (paused and hid in paused["hosts"]) or override_hit(
                overrides, cfg["id"], host_t, kinds=("pause", "target_pause"), shared=lane.get("shared")):
            continue
        window = windows.get(hid)
        if lane.get("shared") and j["status"] == "queued":
            spans = lane.get("consumer_spans") or {}
            ids = [h for h in lane["consumers"] if not (spans.get(h) or [None, None])[1]]
            leases = R.task_candidates(ids, hosts, windows, j.get("gpu_n"))
        else:
            if not window or (j.get("start_ts") and j["start_ts"] < window.end - window.period - 60):
                continue
            leases = [window]
        risk, source = _lease_estimate(j, leases, state, prev, t, host_t)
        if not risk:
            continue
        kind = risk["kind"]
        scope = scopes[j["lane"]]
        period = "task"
        if kind != "long":
            slot = f"{scope}:{hid}:{j.get('gpu_n')}" if lane.get("shared") else scope
            if not FO._same_period(periods.get(slot), risk["lease_end"]):
                periods[slot] = risk["lease_end"]
            period = str(round(periods[slot]))
        key = f"task_lease:{scope}:{j['id']}:{kind}:{period}"
        group = (j["lane"], kind, risk["running"], risk["cutoff_ts"], risk["limit_s"])
        groups.setdefault(group, []).append((key, j["id"], risk, source))
    for (lid, *_), rows in groups.items():
        key, name, risk, source = rows[0]
        page = f"{lanes[lid]['label']}　" + R.task_lease_message([r[1] for r in rows], risk)
        detail = R.task_lease_detail(risk, source)
        queue = lanes[lid].get("queue") or lid
        msg = f"清单 {queue}　{page}" + (f"以 {name} 为例，" if len(rows) > 1 else "") + detail
        item = alert(key, "both", msg, _task_notice(page, lanes[lid]["label"], rows, risk))
        if len(rows) > 1:
            item["task_keys"] = [r[0] for r in rows]
        snap["alerts"].append(item)


def _ephemeral_alerts(cfg: dict, snap: dict, raw_by_host: dict, t: float) -> None:
    """推模式临时主机告警（#213、#561、#715）：
    - host_down:<主机>:<实例>（to=both）：运行中失联/被回收（取代旧 ephemeral_down）；
    - host_expiring:<主机>:<实例>（to=both）：在线且连续运行满 22h（距 24h 上限 ≤ 2h），或在跑任务预计结束明显越过 24h 释放线（取代旧 ephemeral_ttl_warn）；
    - ephemeral_dup（to=agent）：同项目多实例重复 job_id；
    - ephemeral_unmonitored（to=both）：项目主人的 Colab 活跃数连续两次同步都多于看板在线临时主机数（EP.unmonitored_colab，#676）；
    - colab_budget（to=both）：本项目有在线 Colab 实例时，项目主人的 CU 按当前速率撑不到在跑任务的预计结束，或余额低于 EP.COLAB_LOW_CU（EP.colab_budget，#700）。
      key 按成立的条件种类（short、low），条件不变不重复叫醒；摘要过时或速率为 0（同步早于开机）不报。"""
    alerts = snap["alerts"]
    lane_host = {ln["id"]: ln["host"] for ln in snap["lanes"]}
    for hd in snap["hosts"]:
        if caps_of_entry(hd).source != "ephemeral" or hd.get("released"):
            continue
        p = raw_by_host.get(hd["id"]) or {}
        if not hd.get("ok"):
            if p.get("release_in_grace"):
                continue
            if p.get("releasing"):
                msg = i18n.notice("release", host=hd["label"])
                alerts.append(alert(f"host_down:{hd['id']}:{p.get('instance_id') or 'none'}", "both", msg, msg))
                continue
            lost = p.get("lost_jobs") or []
            if not lost:
                continue
            names = "、".join(x["id"] for x in lost)
            arts = list(dict.fromkeys(x["artifact_dir"] for x in lost if x.get("artifact_dir")))
            storage = p.get("storage") or hd.get("mounts") or []
            art_vols = [(a, EP.artifact_vol(a, storage)) for a in arts]
            art_s = f"；产物目录：{'、'.join(EP.artifact_vol_text(a, storage) for a in arts)}" if arts else ""
            all_local = bool(art_vols) and all(v and not v["persistent"] for _, v in art_vols)
            why = hd.get("error") or "失联超时"
            page_msg = f"{hd['label']} 失联（{why}），中断：{names}{art_s}"
            if all_local:
                agent_msg = (
                    f"{page_msg}。产物在容器本地盘，实例销毁会丢失；先核实旧实例及任务已停"
                    "（必要时 labmon colab stop 止损），还能连就先拷回本地产物，"
                    "确认离线后再在新实例重跑并将重要产物写入 Google Drive"
                )
            else:
                agent_msg = f"{page_msg}。确认旧实例离线后，在新 Colab 实例挂载云盘从 ckpt/latest.pt 续跑"
            iid = p.get("instance_id") or "none"
            page_msg = i18n.Notice(page_msg, "notify.lost", {"host": hd["label"], "jobs": ", ".join(x["id"] for x in lost),
                                                         "paths": ", ".join(arts) or "—"})
            alerts.append(alert(f"host_down:{hd['id']}:{iid}", "both", agent_msg, page_msg))
            continue
        end_ts = hd.get("ttl_end") if hd.get("ttl_end") is not None else EP.ttl_end(hd.get("started_at"))
        if end_ts is None:
            continue
        end_f = float(end_ts)
        left_s = end_f - t
        near_limit = left_s <= EP.TTL_WARN_LEFT_S
        running_on_host = [
            j for j in snap["jobs"]
            if j.get("status") == "running" and (j.get("host") or lane_host.get(j.get("lane"))) == hd["id"]
        ]
        over_jobs = [
            j for j in running_on_host
            if j.get("eta_ts") is not None and j.get("eta_source") != "无估时"
            and float(j["eta_ts"]) > end_f + EP.TTL_OVERRUN_MARGIN_S
        ]
        if not (near_limit or over_jobs):
            continue
        max_h_s = f"{EP.MAX_RUN_HOURS:g}h"
        reasons: list[str] = []
        if left_s <= 0:
            reasons.append(f"已达 {max_h_s} 参考上限（参考释放时刻 {fmt_time(end_f)}）")
        elif near_limit:
            run_s = max(0.0, t - float(hd["started_at"])) if hd.get("started_at") else max(0.0, EP.MAX_RUN_S - left_s)
            reasons.append(f"已连续运行 {fmt_dur(run_s)}，距 {max_h_s} 参考释放（{fmt_time(end_f)}）仅剩 {fmt_dur(left_s)}")
        if over_jobs:
            names = "、".join(j["id"] for j in over_jobs)
            max_eta = max(float(j["eta_ts"]) for j in over_jobs)
            reasons.append(f"在跑任务 {names} 预计 {fmt_time(max_eta)} 结束，将越过 {max_h_s} 参考释放线（{fmt_time(end_f)}）约 {fmt_dur(max_eta - end_f)}")
        art_src = over_jobs or running_on_host
        arts = list(dict.fromkeys(j["artifact_dir"] for j in art_src if j.get("artifact_dir")))
        if not arts and hd.get("artifact_dir"):
            arts = [hd["artifact_dir"]]
        storage = p.get("storage") or hd.get("mounts") or []
        art_vols = [(a, EP.artifact_vol(a, storage)) for a in arts]
        art_s = f"；产物目录：{'、'.join(EP.artifact_vol_text(a, storage) for a in arts)}" if arts else ""
        has_local = any(v and not v["persistent"] for _, v in art_vols)
        head = f"{hd['label']} 临近 {max_h_s} 释放：{'；'.join(reasons)}"
        if has_local:
            page_msg = f"{head}{art_s}。本地盘产物会随销毁丢失，同步到 Drive 或拷回，勿开新任务"
            agent_msg = f"{head}{art_s}。产物位于容器本地盘，实例销毁即丢失，尽快同步至 Google Drive 或拷回本机，勿在该实例再开新任务"
        else:
            page_msg = f"{head}。确认 checkpoint 已存 Drive，勿开新任务"
            agent_msg = f"{head}{art_s}。确认 checkpoint 已同步至 Google Drive，勿在该实例再开新任务；跑不完就准备新开 Colab 实例挂载云盘续跑"
        iid = hd.get("instance_id") or p.get("instance_id") or "none"
        alerts.append(alert(f"host_expiring:{hd['id']}:{iid}", "both", agent_msg, i18n.Notice(page_msg, "notify.expiring", {"host": hd["label"]})))
    for jid, xs in sorted(EP.duplicate_jobs(cfg["id"], t).items()):
        hosts_s = "、".join(f"{x['label']}（{x['instance_id']}）" for x in xs)
        arts = list(dict.fromkeys(x["artifact_dir"] for x in xs if x.get("artifact_dir")))
        art_s = f"（产物目录 {'、'.join(arts)}）" if arts else ""
        alerts.append(alert(
            f"ephemeral_dup:{cfg['id']}:{jid}", "agent",
            i18n.Notice(f"同项目多个临时实例同时在跑任务 {jid}（{hosts_s}）{art_s}：存在云盘并发写入冲突风险，请核对并停止重复实例",
                        "notify.ephemeral_dup", {"job": jid}),
        ))
    for um in EP.unmonitored_colab(cfg["id"], t):
        extra = um["active"] - um["online"]
        head = (f"Colab 上有 {um['active']} 台实例在计费，看板只在线 {um['online']} 台：{extra} 台没接上看板"
                f"（{fmt_time(um['since'])} 起连续同步都多，最近一次 {fmt_time(um['updated'])}），可能卡在接入监控之前空烧额度")
        page_msg = (f"Colab 多出 {extra} 台未纳管（计费 {um['active']} 台，在线 {um['online']} 台，"
                    f"{fmt_time(um['since'])} 起），让会话补挂监控或 labmon colab stop 停掉")
        agent_msg = (f"{head}。在本机按各会话（-s）核对是哪台没上报：本会话开的、训练还在跑就用 "
                     f"{EP.COLAB_RELAY_HINT} 补挂；"
                     f"卡住或不再需要的 labmon colab stop -s <会话> 止损；不是本会话开的先问用户。"
                     f"处理完 labmon colab sync 一次，活跃数不再多于在线数告警即消失")
        alerts.append(alert(f"ephemeral_unmonitored:{um['user']}:{round(um['since'])}", "both", agent_msg, i18n.Notice(page_msg, "notify.unmonitored", {"count": extra})))
    cb = EP.colab_budget(cfg["id"], snap, t, rates=False) if any(
        (caps_of_entry(h).source == "ephemeral" and h.get("ok")) or h.get("colab_pool")
        for h in snap["hosts"]
    ) else None
    if cb and (cb["short"] or cb["low"]):
        kinds = [k for k in ("short", "low") if cb[k]]
        # 项目告警进项目快照，看得到这个项目的管理员也看得到：只写结论，不写余额、速率这些个人数字（只本人可见，见 labmon status 的「Colab 额度」段）
        why = ([f"按当前速率撑不到本项目在跑 Colab 任务的预计结束 {fmt_time(cb['run_end'])}"] if cb["short"] else []) \
            + ([f"余额低于 {EP.COLAB_LOW_CU:g} CU"] if cb["low"] else [])
        head = f"Colab 额度告急：{'；'.join(why)}"
        page_msg = f"{head}，去充值或停掉不急的实例"
        agent_msg = (f"{head}。数字看 labmon status 的「Colab 额度」段；先让在跑任务把 checkpoint 存到 Drive，别再往 Colab 加新任务；"
                     f"告诉用户充值，或停掉不急的实例（labmon colab stop -s <会话>）。用户充值后 labmon colab sync 一次，数字够了告警即消失")
        alerts.append(alert(f"colab_budget:{cb['user']}:{'+'.join(kinds)}", "both", agent_msg, i18n.Notice(page_msg, "notify.budget", {})))


def _worker_has_work(pid: str, st: dict) -> bool:
    """跑空判定包含占位任务和暂停等待项。"""
    return any(j.get("project") == pid for k in ("running", "waiting") for j in st.get(k) or ())


def _no_work(cfg: dict, snap: dict, glob_snap: dict, quiet: float, t: float, *, state: dict | None = None) -> None:
    """暂时没实验：清单里没有待办，worker 上也没有本项目在跑、在等的（单元不进车道，经工作台快照看）。往清单里加任务就接着跑，不用做什么。
    起点取跑完的任务与收起的车道（quiet：_lane_specs 给的最后一次活动）里最晚的；
    对本轮已由新鲜探针确认过的完工起点（state["no_work_last"]）在同一次空闲期内保持单调不回退，
    避免某台机短暂失联（stale）把 key 回退到更早完工时刻而触发重复推送（#1505）。
    这时主机的事（连不上、磁盘余量、空闲关机风险）不归它报：主机仍由工作台和在用它的项目盯着，没在用这台的会话不被叫醒。"""
    wjobs = any(_worker_has_work(cfg["id"], e.get("status") or {}) for e in glob_snap.get("hosts", []))
    stale_hosts = {h["id"] for h in snap.get("hosts") or [] if h.get("stale")}
    lane_host = {ln["id"]: ln.get("host") for ln in snap.get("lanes") or []}
    fresh_ends = [
        j.get("end_ts") or 0 for j in snap["jobs"]
        if (j.get("host") or lane_host.get(j.get("lane"))) not in stale_hosts
    ]
    prev_last = _valid_probe_ts(state.get("no_work_last")) or 0.0 if state is not None else 0.0
    last = max(fresh_ends + [quiet, prev_last])
    snap["no_work_since"] = None if wjobs or any(ln.get("unfinished") for ln in snap["lanes"]) else last or t
    if state is not None:
        if snap["no_work_since"] is None:
            state.pop("no_work_last", None)
        elif last:
            state["no_work_last"] = last
    if snap["no_work_since"]:
        snap["alerts"] = [
            a for a in snap["alerts"]
            if not is_host_link_down(a)
            and not (a["key"].startswith("host_expiring:") and a.get("to") == "agent")
            and a["key"].split(":")[0] not in ("disk_low", "idle")
        ]
        # 跑空了叫醒实验会话一次（#43/#1146：正常挂着 wait 时只给会话，未挂 wait 且未领走时由 _wait_gone 升级提醒项目主人）；key 带起点，这一段空着只报一次，加了任务再跑空才再报
        since = snap["no_work_since"]
        # 从没跑过任务的（刚登记）不算跑空：起点每轮都是现在，不报；空了一天以上的不再报（快照里的旧任务过了保留期，起点会往前挪）
        if last and t - since < NO_WORK_WAKE_S:
            snap["alerts"].append(alert(f"no_work:{round(since)}", "agent",
                                        i18n.notice("no_work", at=fmt_time(since), project=cfg["id"])))


def recompute_view_derived_state(snap: dict, cfg: dict | None, t: float) -> None:
    """在查看者视图裁剪或无主项目补建 Colab 池车道/任务后，直接复用 _groups / _recompute_all_done_ts / _no_work 唯一实现同步重算派生状态（R1 P2-1 / R3 P1-2）。"""
    pid = str((cfg or {}).get("id") or snap.get("id") or snap.get("project") or "")

    # 1. 直接复用 _groups 唯一实现重算计划项
    if "groups" in snap or (cfg and cfg.get("groups")):
        prev_list = [g for g in (snap.get("groups") or ()) if isinstance(g, dict) and g.get("id")]
        prev_by_id = {str(g["id"]): g for g in prev_list}
        base_groups: list[dict] = []
        seen_ids: set[str] = set()
        for cg in (cfg or {}).get("groups") or ():
            gid = str(cg["id"])
            seen_ids.add(gid)
            base_groups.append(cg)
        for pg in prev_list:
            if not pg.get("auto") and str(pg["id"]) not in seen_ids:
                seen_ids.add(str(pg["id"]))
                base_groups.append(pg)
        view_state = {
            "auto_group_colors": {
                gid: str(pg["color"]) for gid, pg in prev_by_id.items() if pg.get("auto") and pg.get("color")
            }
        }
        view_ratios = {
            gid: {str(r.get("cls", i)): r for i, r in enumerate(pg.get("ratios") or ()) if isinstance(r, dict)}
            for gid, pg in prev_by_id.items()
            if pg.get("ratios")
        }
        snap["groups"] = []
        _groups({"id": pid, "groups": base_groups}, snap, view_state, view_ratios, prev_groups=prev_by_id)

    # 2. 直接复用 _recompute_all_done_ts 唯一实现重算 all_done_ts
    if "all_done_ts" in snap:
        _recompute_all_done_ts(snap, t)

    # 3. 直接复用 _no_work 唯一实现重算 no_work_since 与跑空告警
    if "no_work_since" in snap or "alerts" in snap:
        vis_hids = {str(h.get("id") or "") for h in (snap.get("hosts") or ()) if isinstance(h, dict)}
        glob_raw = snapshot()
        vis_glob = {
            "hosts": [
                e for e in ((glob_raw or {}).get("hosts") or ())
                if isinstance(e, dict) and str(e.get("id") or "") in vis_hids
            ]
        }
        had_alerts = isinstance(snap.get("alerts"), list)
        orig_alerts = list(snap["alerts"]) if had_alerts else []
        had_nw_alert = any(isinstance(a, dict) and str(a.get("key") or "").startswith("no_work:") for a in orig_alerts)
        prev_nw = snap.get("no_work_since")
        quiet = float(prev_nw) if (had_nw_alert and isinstance(prev_nw, (int, float))) else 0.0
        snap["alerts"] = [
            a for a in orig_alerts
            if not (isinstance(a, dict) and str(a.get("key") or "").startswith("no_work:"))
        ]
        _no_work({"id": pid}, snap, vis_glob, quiet, t)
        if not had_alerts:
            snap.pop("alerts", None)


def dir_name(name: str) -> str:
    """项目根下一个目录在文字里的叫法（disk.project_storage 的 name）：「.」是项目根本层的文件，空串是还没拆开时的整个项目目录。页面上 dirName（page.js）同一口径。"""
    return i18n.notice("write_root") if name == "." else i18n.notice("write_all") if not name else name


def _legacy_disk_person(st: DK.ProjectStorage, glob_snap: dict) -> str | None:
    """无显式项目主人（历史管理员项目）解析其在共享盘上的归属人名。"""
    from . import fleet as F
    try:
        leg = F.legacy_person(F.conf())
    except Exception:  # noqa: BLE001 — fleet 配置异常时不阻塞项目采集
        leg = None
    if leg:
        return leg
    dk = (glob_snap or {}).get("disk")
    if not isinstance(dk, dict):
        return None
    sr = (dk.get("root") or "").strip().rstrip("/") if isinstance(dk.get("root"), str) else ""
    if not sr:
        return None
    raw_owners = dk.get("owners_set")
    owners_map: dict[str, str] = (
        {str(k): str(v) for k, v in raw_owners.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(raw_owners, dict) else {}
    )
    names = [n for n in (dk.get("names") or ()) if isinstance(n, str)]
    known_names = {n.strip() for n in names if n.strip()}
    pub_dirs = dk.get("public_dirs") if isinstance(dk.get("public_dirs"), (list, tuple)) else None
    pub_cf = {str(d).casefold() for d in (pub_dirs if pub_dirs is not None else DK.default_public_dirs(sr))}
    found: set[str] = set()
    for r in st.get("roots") or ():
        if isinstance(r, str) and r.startswith(sr + "/"):
            top = r[len(sr) + 1:].split("/", 1)[0]
            if not top or DK._is_split_public(top, owners_map.get(top), pub_cf, known_names):
                continue
            o = DK.owner_of(top, owners_map, names, pub_dirs)
            if o and o != DK.PUBLIC and o in known_names:
                found.add(o)
    return next(iter(found)) if len(found) == 1 else None


def _person_disk_burst_alert(cfg: dict, snap: dict, st: DK.ProjectStorage, glob_snap: dict) -> dict | None:
    """跨目录个人 burst:<本人> 同步至本人名下关联共享盘的活跃项目实验会话（to='agent'，key=disk_person:<项目>）：
    单项目已触发 disk:<项目> 时不重复报；空闲（no_work_since）或未关联共享盘项目不触发；
    复用 disk.person_storage 唯一归属与告警过滤实现，绝不串报他人告警。"""
    if (st["burst"] and st["d24"]) or snap.get("no_work_since") or not st.get("roots"):
        return None
    dk = (glob_snap or {}).get("disk")
    if not isinstance(dk, dict) or not (dk.get("alerts") or ()):
        return None
    pid = cfg["id"]
    acct = U.owner_of(pid)
    if acct:
        person, _ = U.person_of(acct)
        ps = DK.person_storage(person, glob_snap, user=acct)
    else:
        person = _legacy_disk_person(st, glob_snap)
        ps = DK.person_storage(person, glob_snap) if person else None
    if not isinstance(ps, dict):
        return None
    burst_al = next(
        (a for a in (ps.get("alerts") or ()) if isinstance(a, dict) and isinstance(a.get("key"), str) and a["key"].startswith("burst:")),
        None,
    )
    if not burst_al:
        return None
    who = burst_al["key"].split(":", 1)[1]
    owner_entry = next((o for o in (ps.get("owners") or ()) if isinstance(o, dict) and not o.get("public")), None)
    d24 = owner_entry.get("d24") if isinstance(owner_entry, dict) else None
    free = (ps.get("df") or {}).get("free") if isinstance(ps.get("df"), dict) else None
    if free is None:
        free = st.get("free")
    if isinstance(d24, (int, float)) and d24 > 0:
        head = (f"{who} 名下共享盘近 24 小时 +{gb(float(d24))} GiB"
                + (f"，全盘剩 {gb(float(free))} GiB（按这个速度约 {float(free) / float(d24):.1f} 天占满）"
                   if isinstance(free, (int, float)) and free >= 0 else ""))
    else:
        head = str(burst_al.get("msg") or f"{who} 名下共享盘近 24 小时暴涨")
        if isinstance(free, (int, float)) and free >= 0 and "剩" not in head:
            head += f"（全盘剩 {gb(float(free))} GiB）"
    msg = (head + "（来自名下共享盘其他目录或未拆分子目录，本项目单目录未超线）：请跑 labmon disk --me 排查大缓存或大中间权重，"
           "可重算缓存放 $LABMON_CACHE（用 needs= 声明），训完即评的大中间权重写本机 $LABMON_SCRATCH 并评完清理，"
           "暂停后续继续大写入的排队任务；删结果、旧 checkpoint 前先问用户")
    return alert(f"disk_person:{pid}", "agent", i18n.Notice(msg, "notify.disk_person"))


def _storage(cfg: dict, snap: dict, glob_snap: dict, t: float) -> None:
    """本项目的存储（disk.project_storage，取工作台上一轮的全局快照）进快照的 storage（项目页「本项目占用」、labmon disk 读它）；
    共享盘上本项目近 24 小时涨得快（burst，与按人的 burst: 同一条线）报 disk:<项目>，两边都给；
    若本项目关联了共享盘、处于活跃态且未触发 disk:<项目>，但其归属成员存在全局 burst:<本人> 告警，则追加只给会话的 disk_person:<项目> 提醒；
    单个任务跑的期间本项目目录净增超过 bigwrite_gb（big）报 bigwrite:<任务>:<结束时刻>，只给实验会话，结束 24 小时内报（#53）；
    并行的几个同项目任务用的是同一组扫描、量出来是同一个数，按 grp 合成一条（key 取最早结束的那个，_job_writes 定）。
    项目暂时没实验时照报 disk:/bigwrite:（是项目自己的目录在涨，不是主机的事）。"""
    views = DK.project_views(cfg["id"], glob_snap, cfg.get("queues"))
    st = snap["storage"] = views[0][1]
    for scoped, usage in views:
        _shared_alerts(cfg, snap, scoped, usage, t, multiple=len(views) > 1)
    seen_keys = {a["key"] for a in snap["alerts"]}
    for hid, sw in (st.get("standalone") or {}).items():
        root = sw.get("root") or "work"
        ak = f"disk_low:{hid}:{root}"
        if ak in seen_keys:
            continue
        dg = sw.get("disk_gate") or {}
        free, warn_gb, quota_gb, wb = sw.get("free"), sw.get("warn_gb"), sw.get("quota_gb"), sw.get("work_b")
        low = bool(dg.get("on")) or (free is not None and warn_gb and free < warn_gb * GIB) or (quota_gb and wb is not None and wb >= 0.85 * quota_gb * GIB)
        if not low:
            continue
        if dg.get("tmp_space"):
            short = i18n.notice("disk_tmp_space", host=sw.get("label") or hid, detail=tmp_space_notice(dg["tmp_space"]))
            full = str(short)
        elif dg.get("tmp"):
            short = i18n.notice("disk_tmp", host=sw.get("label") or hid)
            full = f"{short}；请检查本地临时盘的 inode 余量和写权限"
        elif dg.get("on"):
            short = i18n.notice("disk_gate", host=sw.get("label") or hid)
            full = f"{sw.get('label') or hid}：{dg.get('why') or short}；可用 labmon worker clean {hid} --project {cfg['id']} 预览清理自管缓存，删 projects/ 旧产物前先问用户"
        elif quota_gb and wb is not None and wb >= 0.85 * quota_gb * GIB:
            short = i18n.notice("disk_quota", host=sw.get("label") or hid, used=gb(wb), quota=f"{quota_gb:g}")
            full = f"{short}：请运行 labmon disk 查看各目录与可回收项，先清理缓存（labmon worker clean {hid} --project {cfg['id']}），删旧产物前先问用户"
        else:
            short = i18n.notice("disk_free", host=sw.get("label") or hid, free=gb(cast(float, free)), limit=f"{warn_gb:g}")
            full = f"{short}：请运行 labmon disk 查看占用并清理缓存（labmon worker clean {hid} --project {cfg['id']}），低于停止线将暂停放新任务"
        snap["alerts"].append(alert(ak, "both", full, short))
        seen_keys.add(ak)


def _shared_alerts(cfg: dict, snap: dict, glob_snap: dict, st: DK.ProjectStorage, t: float, *, multiple: bool) -> None:
    start = len(snap["alerts"])
    if st["burst"] and st["d24"]:
        top = max(st["dirs"], key=lambda d: d["d24"] or 0, default=None)
        head = (f"共享盘上本项目近 24 小时 +{gb(st['d24'])} GiB" + (f"（{dir_name(top['name'])} +{gb(top['d24'])} GiB）" if top and top["d24"] > 0 else "")
                + (f"，共享盘剩 {gb(cast(float, st['free']))} GiB，按这个速度约 {cast(float, st['free']) / st['d24']:.1f} 天占满" if st.get("free") else ""))
        snap["alerts"].append(alert(f"disk:{cfg['id']}", "agent",
                                    head + "：能重算的缓存放 $LABMON_CACHE（用 needs= 声明），不再用的中间结果清掉；删结果、旧 checkpoint 前先问用户",
                                    i18n.Notice(head, "notify.project_disk", {"delta": gb(st["d24"])})))
    else:
        person_al = _person_disk_burst_alert(cfg, snap, st, glob_snap)
        if person_al is not None:
            snap["alerts"].append(person_al)
    for key, js in write_groups([j for j in st["jobs"] if j["big"] and t - j["t1"] < 86400]):
        snap["alerts"].append(alert(f"bigwrite:{key}", "agent", i18n.notice("bigwrite", usage=write_text(js))))
    if multiple:
        domain = glob_snap["disk"]["domain_id"]
        for item in snap["alerts"][start:]:
            item["key"] += ":" + domain
            message = i18n.Notice(f"[{domain}] {item['msg']}", "notify.disk_domain",
                                  {"domain": domain, "message": item.get("page") or item["msg"]})
            item["msg"] = message
            item["_i18n"]["msg"] = message.to_meta()


def gb(b: float) -> str:
    """共享盘上的量的文字（字节换 GiB 的数字，不带单位）：10 GiB 以内一位小数，再大取整（disk:、bigwrite: 告警与 labmon disk 共用；页面上 GB、dGB）。"""
    return f"{b / GIB:.1f}" if abs(b) < 10 * GIB else f"{b / GIB:.0f}"


def write_groups(jobs: list[dict]) -> list[tuple[str, list[dict]]]:
    """storage.jobs 按 grp 合成几组（并行的几个同项目任务用的是同一组扫描、量出来是同一个数，disk._job_writes 定 grp）：
    [(组的 key「任务:结束时刻」, 组里的任务按结束先后)]，新结束的组在前（bigwrite: 告警与 labmon disk 共用）。"""
    groups: dict = {}
    for j in jobs:
        groups.setdefault(j.get("grp") or f"{j['name']}:{j['t1']}", []).append(j)
    for js in groups.values():
        js.sort(key=lambda j: j["t1"])
    return sorted(groups.items(), key=lambda kv: -kv[1][-1]["t1"])


def write_text(js: list[dict]) -> i18n.Notice:
    """一组任务（write_groups 的一项）的写入量一句：谁跑的这段时间本项目在共享盘上净增多少、大头、同期还有几个本项目任务（bigwrite: 与 labmon disk 共用）。"""
    j, top = js[0], (js[0]["top"] or [None])[0]
    names = i18n.notice_parts([x["name"] for x in js[:3]], separator="list_parts")
    if len(js) > 3:
        names = i18n.notice("write_names", names=names, count=len(js))
    more = max(cast(int, x["with"]) for x in js) - (len(js) - 1)
    largest = i18n.notice("write_top", path=dir_name(top[0]), size=gb(top[1])) if top and top[1] > 0 else ""
    return i18n.notice("write_up" if j["b"] >= 0 else "write_down", names=names, size=gb(abs(j["b"])),
                       top=largest, more=i18n.notice("write_more", count=more) if more > 0 else "")


TUNING_ALERT_PREFIXES = ("vram_high:", "ram_high:", "cpu_high:", "est_low:", "par:", "bigwrite:", "disk:", "disk_person:")
# 页面升级不等于手机推送。新告警须确认需要人工处理后才加入。
OWNER_PUSH_PREFIXES = (
    F.PREFIX, "verify:", "dep:", "lock_dead:", "no_consumer:", "nofit:", "job_limit:", "returned_unfinished:",
    "state_dir_dup:", "host_down:", "host_cut:", "host_expiring:", "task_lease:", "disk_low:",
    "ephemeral_dup:", "ephemeral_unmonitored:", "colab_budget:", "gpu_idle:", "throttle:", "shm_small:",
    "noprogress:", "log_silent:",
)
NO_WAIT_NOTE = i18n.notice("wait_note")
NO_WORK_UNATTACHED_PAGE = i18n.notice("finished")


def _prev_no_work_page(since: float) -> i18n.Notice:
    """上一批跑完仍未送达会话。"""
    return i18n.notice("previous", at=fmt_time(since))


def _is_real_job(j: Mapping[str, Any]) -> bool:
    """是否为真实实验任务（排除 worker 暂停占位行 name=None 与人工 hold 占位任务，复用唯一 is_hold，#1146）。"""
    if j.get("hold"):
        return False
    name = j.get("id") or j.get("name") or ""
    return bool(name) and not is_hold(str(name))


def _project_pause(pid: str, glob: dict | None) -> dict | None:
    for sp in ((glob or {}).get("sched") or {}).get("projects") or []:
        if isinstance(sp, dict) and sp.get("id") == pid and isinstance(sp.get("paused"), dict):
            return sp["paused"]
    return None


def _project_work_state(cfg: dict, snap: dict, glob_snap: dict | None, t: float) -> tuple[bool, bool]:
    """判定项目的真实活跃状态与全暂停状态，返回 (has_real_active, proj_paused)（#1146）：
    - has_real_active：存在非 hold 真实在跑任务，或非全局暂停时存在未暂停且含真实待办的车道/具名未拦等待项；
    - proj_paused：无真实在跑任务且（处于项目级全局暂停，或非空闲但全部待办均已暂停）。
    排除 worker 状态目录 paused 产生的 name=None 占位行及人工 hold 占位任务；部分主机暂停时保留他机真实活跃判定。"""
    pid = cfg["id"]
    hosts = (glob_snap or {}).get("hosts") or []
    jobs = snap.get("jobs") or []
    if (
        any(j.get("status") == "running" and _is_real_job(j) for j in jobs)
        or any(j.get("project") == pid and _is_real_job(j) for e in hosts for j in (e.get("status") or {}).get("running") or [])
    ):
        return True, False
    global_paused = False
    try:
        if pid in (sched(t).get("pause") or {}):
            global_paused = True
    except ConfigError:
        pass
    if not global_paused:
        ps = _project_pause(pid, glob_snap)
        global_paused = ps is not None and ps.get("hosts") is None
    if global_paused:
        return False, True
    if snap.get("no_work_since"):
        return False, False
    real_unfinished_lanes = {
        str(j["lane"]) for j in jobs
        if j.get("status") in ("running", "queued") and _is_real_job(j) and j.get("lane") is not None
    }
    has_real_lane = any(
        ln.get("unfinished") and not ln.get("paused")
        and (
            str(ln.get("id")) in real_unfinished_lanes
            or (not ln.get("holding") and not any(j.get("lane") == ln.get("id") for j in jobs))
        )
        for ln in snap.get("lanes") or []
    )
    has_real_waiting = any(
        w.get("project") == pid and not w.get("held") and _is_real_job(w)
        for e in hosts for w in (e.get("status") or {}).get("waiting") or []
    )
    if has_real_lane or has_real_waiting:
        return True, False
    return False, True


def _wait_gone_page(item: dict, *, is_nw: bool) -> tuple[str, dict | None]:
    """为 _wait_gone 升级生成展示文案 page 及其同步的 _i18n.page 元数据。"""
    if is_nw:
        prev_s = item.get("prev_no_work_since")
        page = _prev_no_work_page(float(prev_s)) if isinstance(prev_s, (int, float)) else NO_WORK_UNATTACHED_PAGE
        return page, page.to_meta() if isinstance(page, i18n.Notice) else None
    raw_meta = item.get("_i18n")
    meta_map = raw_meta if isinstance(raw_meta, dict) else {}
    has_page = bool(item.get("page"))
    base = item.get("page") if has_page else (item.get("msg") or "")
    base_str = base if isinstance(base, str) else str(base)
    src_meta = meta_map.get("page") if has_page else meta_map.get("msg")
    if NO_WAIT_NOTE in base_str:
        if isinstance(base, i18n.Notice) and (bm := base.to_meta()):
            return base, bm
        return base_str, src_meta if isinstance(src_meta, dict) else None
    base_i18n: object = base if isinstance(base, i18n.Notice) else base_str
    if not isinstance(base_i18n, i18n.Notice):
        restored = i18n.notice_from_meta(src_meta, base_str)
        if restored is not None:
            base_i18n = restored
    page = i18n.notice("wait", message=base_i18n, note=NO_WAIT_NOTE)
    return page, page.to_meta()


def _wait_gone(cfg: dict, snap: dict, out_dir: Path, t: float, glob_snap: dict | None = None) -> None:
    """wait 活跃状态与未送达告警升级：
    1. 正常在跑无异常时不再产生红色未挂告警与定时手机推送，仅在快照写只读状态 wait_gone_since
       （仅当曾挂过 wait、存在真实非暂停活跃任务且满 WAIT_GONE_S 无活跃 wait 时置值，供前端温和灰标展示）；
    2. 通过 waits.sync_collect_state 暂存未领走的 pending_no_work，失败清账在快照发布之后；
    3. 当项目曾挂过 wait 且此刻无活跃 wait（满 waits.WAIT_ALERT_GRACE_S）时，将尚未被会话领走（waits.alert_delivered 为 False）的告警升级：
       - 全暂停项目压制非 no_work 噪音升级，但有效未送达的 no_work（含上一批短暂跑空后新任务已开始的情形）仍单独兜底升级；
       - no_work:<起点> 升为 to="both"（标 wait_escalated=True），page 明确提示实验已跑完但 AI 会话未收到；
       - 除 TUNING_ALERT_PREFIXES 中的调优建议外，其余 to="agent" 告警升为 to="both"（标 wait_escalated=True），page 末尾附注未挂 labmon wait 提醒；
       - to="both" 告警在原 page 末尾附注同一提醒（同 key 不重复推两条）；
       msg 保持原给会话文案不变，重挂 wait 领走后自动恢复。"""
    from . import waits as WT                     # waits 经 overview 在上层 import 本模块，这里只能延迟 import
    pid = cfg["id"]
    no_work_alert = next((a for a in snap["alerts"] if str(a.get("key") or "").startswith("no_work:")), None)
    cur_keys = {str(a.get("key") or "") for a in snap["alerts"] if a.get("key")}
    st, active = WT.sync_collect_state(
        pid, out_dir,
        no_work_alert=no_work_alert,
        no_work_since=snap.get("no_work_since"),
        no_work_wake_s=NO_WORK_WAKE_S,
        t=t,
    )
    # 用同一套规则预判升级，不把构建中的快照写进送达记录。
    WT.reconcile_snapshot(out_dir, st, snap, prune=False)
    pnw = st.get("pending_no_work")
    if no_work_alert is None and isinstance(pnw, dict):
        pnw_key = str(pnw.get("key") or "")
        pnw_since = pnw.get("since")
        if (pnw_key and pnw_key not in cur_keys and isinstance(pnw_since, (int, float))
                and not WT.alert_delivered(st, pnw_key, t)):
            snap["alerts"].append(
                alert(pnw_key, "agent", i18n.Notice(
                    str(pnw.get("msg") or f"上一批实验于 {fmt_time(float(pnw_since))} 跑完"),
                    "notify.batch_done", {"at": fmt_time(float(pnw_since))}))
                | {"prev_no_work_since": float(pnw_since)}
            )
    has_real_active, proj_paused = _project_work_state(cfg, snap, glob_snap, t)
    snap["wait_gone_since"] = WT.gone_since(out_dir, t, pid=pid, st=st, active=active) if has_real_active else None
    if WT.unattached_since(out_dir, t, pid=pid, st=st, active=active) is None:
        return
    cycle_map = WT.lane_cycle_map(snap) if any(
        str(a.get("key") or "").startswith("dep:") and str(a.get("key") or "").endswith(":cycle")
        for a in snap["alerts"]
    ) else {}
    for i, a in enumerate(snap["alerts"]):
        to = a.get("to")
        if to not in ("agent", "both"):
            continue
        key = str(a.get("key") or "")
        if key.startswith(TUNING_ALERT_PREFIXES):
            continue  # 只供会话调优，不随未挂 wait 升级。
        is_nw = key.startswith("no_work:")
        if proj_paused and not is_nw:
            continue
        wkey = WT.alert_wait_key(a, snap, cycle_map)
        if all(WT.alert_delivered(st, k, t) for k in a.get("task_keys") or [wkey]):
            continue
        page, page_meta = _wait_gone_page(a, is_nw=is_nw)
        upd: dict = {**a, "page": page}
        if to == "agent":
            upd["to"] = "both"
            upd["wait_escalated"] = True
        meta = dict(a["_i18n"]) if isinstance(a.get("_i18n"), dict) else {}
        if page_meta:
            meta["page"] = page_meta
        else:
            meta.pop("page", None)
        if meta:
            upd["_i18n"] = meta
        else:
            upd.pop("_i18n", None)
        snap["alerts"][i] = upd


def is_host_link_down(a: dict) -> bool:
    """判断一条告警是否为常驻主机（SSH/Agent）链路掉线告警（host_down:<主机>，to='user'；#690 U8 / #715）。
    工作台 overview.health 已另行推送与展示，项目侧 push_owner / alert_msgs / _no_work 跳过；
    推模式临时实例运行中失联（host_down:<主机>:<实例>，to='both'）携带中断任务与续跑目录，不跳过。"""
    return (a.get("key") or "").startswith("host_down:") and a.get("to") == "user"


def host_down_alert(caps: HostCaps, h: dict, *, fails: int, since: float, err: str | None) -> dict | None:
    """按主机能力 caps.link 生成常驻主机统一 host_down:<主机> 告警（唯一实现，#690 U8 + S3 / #715）。"""
    if host_quiet_offline(h):
        return None
    at = fmt_time(since, date=False)
    hid, label = h["id"], h["label"]
    detail = i18n.notice("host_down_detail", error=err) if err else ""
    key = "host_down_agent" if caps.link == "agent" else "host_down_ssh"
    msg = i18n.notice(key, label=label, fails=fails, at=at, detail=detail)
    return alert(f"host_down:{hid}", "user", msg)


def host_expiring_lease_alert(hid: str, label: str, lease_end_ts: float, t: float) -> dict | None:
    """外租短租主机（caps.platform_ops == 'remind'）临期预警 host_expiring:<主机>:<6h|24h>:<到期时刻>（to='agent'，#715）。
    复用 health.LEASE_WARN_H 分档；用户侧已由 overview.health 推送 host_lease 与工作台 alertsOf 展示，不重复推手机。"""
    max_h, min_h = max(LEASE_WARN_H), min(LEASE_WARN_H)
    left_s = lease_end_ts - t
    if left_s > max_h * 3600:
        return None
    tier = f"{min_h}h" if left_s <= min_h * 3600 else f"{max_h}h"
    left_txt = f"已过到期时刻（{fmt_time(lease_end_ts)}）" if left_s <= 0 else f"距到期（{fmt_time(lease_end_ts)}）仅剩 {fmt_dur(left_s)}"
    msg = (f"外租主机 {label} 临近到期（{left_txt}）：请尽快将产物与日志回传本机或持久存储并逐项核对，"
           f"勿再投跑不完的长任务；如需继续使用请联系用户在外平台续租并更新到期时间（labmon host edit {hid} --until …），"
           f"退租后执行 labmon host return {hid}")
    return alert(f"host_expiring:{hid}:{tier}:{round(lease_end_ts)}", "agent", i18n.Notice(msg, "notify.expiring", {"host": label}))


def host_cut_alert(q: dict, where: str, unfinished: int, waiting: str, hd: dict, h_cfg: dict) -> dict | None:
    """车道队首被截止挡住不会再放行时的统一 host_cut 告警（唯一实现，#690 U8 / #715）：
    - 借来主机：borrow.late 非空（约定归还是最早截止）发 host_cut:<车道>:<主机>[:<借用起点>]，复用 borrow.late_do / late_say；
    - 按时计费临时机：提醒核对回排与释放，避免持续计费。
    - 外租短租主机（caps.platform_ops == 'remind' 且 caps.deadline，非借来）：发 host_cut:<车道>:<主机>[:<到期时刻>]；
    - SCM 预备续租截止（续租后主机还会回来）：返回 None。"""
    head = f"{where} 还有 {unfinished} 个任务不会在这台放行：{waiting}"
    params = {"where": _lane_location(where), "count": unfinished}
    bw = hd.get("borrow") or {}
    if bw.get("late"):
        ep = f"{q['host']}:{round(bw['since'])}" if bw.get("since") else q["host"]
        return alert(f"host_cut:{q['id']}:{ep}", "both", f"{head}；{bw.get('late_do')}", i18n.Notice(f"{head}；{bw.get('late_say')}", "notify.cut", params))
    hcaps = host_caps(h_cfg)
    if not bw and hcaps.source == "ephemeral" and hcaps.billing == "hourly":
        msg = f"{head}；临时机租期不足，等待期间仍按时计费，请核对任务是否已重排、空闲实例是否已释放"
        return alert(f"host_cut:{q['id']}:{q['host']}", "both", msg, i18n.Notice(msg, "notify.cut", params))
    if not bw and hcaps.platform_ops == "remind" and hcaps.deadline:
        le = hd.get("lease_end")
        if le is None and h_cfg.get("lease_until"):
            le = lease_end(None, None, h_cfg.get("lease_until"))
        ep = f"{q['host']}:{round(le)}" if le else q["host"]
        agent_msg = (f"{head}；外租主机到期前跑不完，不会在这台放行：请把清单换到其他可用主机（labmon worker add），"
                     f"或请用户在外平台续租并更新到期时间（labmon host edit {q['host']} --until …）")
        page_msg = f"{head}；外租主机到期前跑不完，可在外平台续租并更新到期时间，或由实验会话换到其他主机"
        return alert(f"host_cut:{q['id']}:{ep}", "both", agent_msg, i18n.Notice(page_msg, "notify.cut", params))
    return None


def disk_low_alert(caps: HostCaps, hid: str, label: str, path: str, mount_label: str, avail_gb: float,
                   *, min_gb: float | None = None) -> dict:
    """按主机能力生成统一 disk_low:<主机>:<路径> 告警（唯一实现，#690 U8 / #715，合并旧 ephemeral_disk_low）。"""
    if caps.link == "push":
        lim = min_gb if min_gb is not None else EP.CLOUD_LOW_GB
        low = f"临时主机 {label} 云盘 {mount_label} 仅剩 {avail_gb:.2f} GiB（低于 {lim:g} GiB）"
        return alert(
            f"disk_low:{hid}:{path}", "agent",
            i18n.Notice(f"{low}：请及时清理云盘上旧 checkpoint 或已无用的归档，避免训练回写失败（严禁对 Google Drive 跑 du/find）",
                        "notify.cloud_low", {"host": label, "mount": mount_label, "free": f"{avail_gb:.2f}", "limit": f"{lim:g}"}),
        )
    low = i18n.notice("low", host=label, mount=mount_label, free=f"{avail_gb:.1f}")
    if caps.disk_scan == "work":
        return alert(
            f"disk_low:{hid}:{path}", "both",
            f"{low}：请运行 labmon disk 查看占用并清理缓存（labmon worker clean {hid}），删结果、旧 checkpoint 前先问用户（不跑 du、find）",
            low,
        )
    return alert(
        f"disk_low:{hid}:{path}", "both",
        f"{low}：先清本项目能重算的中间文件；删结果、旧 checkpoint 前先问用户，不是本项目的告诉用户、不动别人的文件"
        "（是谁占的：本地盘看工作台主机页“本地盘”一行，共享盘看组内服务器页「共享盘」；不跑 du、find）",
        low,
    )


def session_first(item: dict) -> bool:
    """会话可先处理的双端告警，保持原受众及唤醒键。"""
    return (item.get("to") == "both" and not item.get("wait_escalated")
            and item["key"].startswith(("gpu_idle:", "throttle:", "host_cut:", "colab_budget:")))


def alert(key: str, to: str, msg: str, page: str | None = None) -> dict:
    """一条项目告警（#142）：key 稳定（labmon wait 按它只报一次）；to 给谁看（AUDIENCE）；msg 给实验会话（labmon wait、命令行）的那份，
    写会话照着做的操作；page 给用户（看板页面）的那份，写人话，只在 to="both" 且两份不同时给，缺省页面上也用 msg。"""
    if to not in AUDIENCE:
        raise ValueError(f"告警 {key} 的受众写错了：{to}")
    out: dict = {"key": key, "to": to, "msg": msg}
    if page is not None:
        out["page"] = page
    meta: dict[str, object] = {}
    if isinstance(msg, i18n.Notice) and (m := msg.to_meta()):
        meta["msg"] = m
    if isinstance(page, i18n.Notice) and (pm := page.to_meta()):
        meta["page"] = pm
    if meta:
        out["_i18n"] = meta
    return out


def localize_alert(item: dict, lang: str) -> dict:
    """按请求语言渲染单条项目告警并剥离内部 _i18n 元数据（不修改原字典）。"""
    meta = item.get("_i18n")
    out = {k: v for k, v in item.items() if k != "_i18n"} if "_i18n" in item else dict(item)
    if lang != "zh-CN" and isinstance(meta, dict):
        if "msg" in meta and isinstance(out.get("msg"), str):
            out["msg"] = i18n.render_meta(meta["msg"], lang, out["msg"])
        if "page" in meta and isinstance(out.get("page"), str):
            out["page"] = i18n.render_meta(meta["page"], lang, out["page"])
            # 只有页面摘要可翻译时，英文快照复用摘要，保留落盘的会话操作原文。
            if "msg" not in meta:
                out["msg"] = out["page"]
    return out


def alert_display_text(item: dict, lang: str = "zh-CN") -> str:
    """返回告警对页面/用户展示的文案（page 优先，缺省 msg），按 lang 渲染。"""
    meta = item.get("_i18n") if isinstance(item.get("_i18n"), dict) else None
    if "page" in item and item.get("page"):
        raw = str(item["page"])
        return i18n.render_meta(meta.get("page"), lang, raw) if meta else raw
    raw = str(item.get("msg") or "")
    return i18n.render_meta(meta.get("msg"), lang, raw) if meta else raw


if TYPE_CHECKING:
    @overload
    def user_alerts(alerts: list[dict], keys: Literal[False] = False) -> list[str]: ...

    @overload
    def user_alerts(alerts: list[dict], keys: Literal[True]) -> list[tuple[str, str]]: ...


def user_alerts(alerts: list[dict], keys: bool = False) -> Sequence[str | tuple[str, str]]:
    """页面上显眼列的告警文字（算告警数、进红框）：给用户的（to 不是 agent），文字取 page，没有就是 msg。
    只给实验会话的不列，页面上收在折叠的「给实验会话的提示」里（common.js 的 alertBox）。
    工作台的项目摘要（serve.proj_info）用它，页面上的 forUser（common.js）同一口径。keys：返回 (key, 文字)（推给项目主人按 key 去重，#167）。"""
    return [(a["key"], a.get("page") or a["msg"]) if keys else a.get("page") or a["msg"] for a in alerts if a.get("to") != "agent"]


MINE_WIN_S = 86400


def gpu_mine(pid: str, hids: list[str], glob_snap: dict, t: float) -> dict | None:
    """这个项目近 MINE_WIN_S 秒的平均 GPU 利用率（#51）：各任务所用卡的平均利用率（worker 的 util_mean：跑完的取工作台存的用量记录的 u，
    在跑的取全局快照 running[].use，worker 不在时只算到状态最后写的时刻），按累计卡秒在窗口内的时间比例加权，旧行依次回退 cards 和用卡张数。同卡有别的任务时 util_mean 是整卡合计。
    返回 {util 平均 %, card_s 卡·秒, n 任务数}；窗口里没有用卡的任务为 None。"""
    t0, acc, w, n = t - MINE_WIN_S, 0.0, 0.0, 0
    # 按 (主机, 任务, 开始时刻) 认一次运行：刚跑完的用量行已写、状态里还在 running 时只算一遍，用量行盖过在跑的（#54 审查）。
    # 在跑的算到现在；worker 不在（状态过期）的只算到状态最后写的时刻，停机后的时间不算
    one = {(e["id"], j.get("root"), j.get("queue"), j.get("name"), round(j.get("t0") or 0)): (j, j.get("t0"), t if e.get("worker_up", True) else e["status"].get("t"),
                                                           (j.get("use") or {}).get("util_mean"))
           for e in glob_snap.get("hosts", []) if e["id"] in hids for j in (e.get("status") or {}).get("running") or [] if j.get("project") == pid}
    one.update({(h, r.get("root"), r.get("queue"), r.get("n"), round(r.get("s") or 0)): (r, r.get("s"), r.get("t"), r.get("u"))
                for h, r in DB.query_usage(hosts=hids, project=pid, since_t=t0)})
    for row, s0, s1, u in one.values():
        if u is None or s0 is None or s1 is None:
            continue
        d = min(s1, t) - max(s0, t0)
        if d <= 0:
            continue
        seconds = DB.measured_gpu_seconds(row)
        if seconds is not None:
            weight = seconds * d / (s1 - s0)
        else:
            cards = row.get("cards")
            weight = d * (cards if cards is not None else len(row.get("gpus") or row.get("g") or []))
        if weight > 0:
            acc, w, n = acc + u * weight, w + weight, n + 1
    return {"util": round(acc / w, 1), "card_s": round(w), "n": n} if w else None


def _backfill_ephemeral_done(cfg: dict, snap: dict, work: dict, t: float) -> None:
    """按 host_id 从 SQLite usage 表回填 hide_done_hours 窗口内临时主机的历史 done 任务（#816）：
    同名 host_id 换新 instance_id 时 rec['jobs']（推模式）或容器本地盘（临时 Agent 模式）会重置，
    回填历史 done 任务进入 D.jobs 并按 (id, start_ts) 去重合并，使 GPU 曲线、D.jobs、attempts 与 laneGaps 按 host_id 完全对齐。"""
    eph_hids = {hid for hid, hc in work["hcfg"].items() if host_caps(hc).source == "ephemeral"}
    lanes_by_host: dict[str, list[dict]] = {}
    for ln in snap["lanes"]:
        if ln.get("missing") or ln.get("pool"):
            continue
        hid = ln.get("host")
        if hid and (ln.get("type") == "ephemeral" or hid in eph_hids):
            lanes_by_host.setdefault(hid, []).append(ln)
    if not lanes_by_host:
        return
    hide_s = float(cfg.get("hide_done_hours") or 24) * 3600.0
    rows = DB.query_usage(hosts=list(lanes_by_host), project=cfg["id"], since_t=t - hide_s, st_in=("done",))
    if not rows:
        return
    lane_meta = {ln["id"]: (hid, str(ln.get("root") or ""), str(ln.get("queue") or "")) for hid, lns in lanes_by_host.items() for ln in lns}
    exist_entries: dict[tuple[str, str, str, str], list[tuple[float, str | None]]] = {}
    for j in snap["jobs"]:
        meta = lane_meta.get(j.get("lane"))
        if not meta or not j.get("id"):
            continue
        s_val = j.get("start_ts")
        if s_val is not None:
            hid, l_root, l_queue = meta
            exist_entries.setdefault((hid, l_root, l_queue, str(j["id"])), []).append((float(s_val), DB.row_attempt_id(j)))
    for hid, r in rows:
        h_lanes = lanes_by_host.get(hid)
        if not h_lanes:
            continue
        jid = str(r.get("n") or "").strip()
        s_raw, t_raw = r.get("s"), r.get("t")
        if not jid or s_raw is None or t_raw is None:
            continue
        s0, e1 = float(s_raw), float(t_raw)
        if e1 < s0:
            s0 = e1
        r_root, r_queue = str(r.get("root") or ""), str(r.get("queue") or "")
        r_aid = DB.row_attempt_id(r)
        prev_entries = exist_entries.setdefault((hid, r_root, r_queue, jid), [])
        if any((r_aid == p_aid) if (r_aid and p_aid) else (abs(ps - s0) <= 5.0) for ps, p_aid in prev_entries):
            continue
        prev_entries.append((s0, r_aid))
        target_ln = next(
            (ln for ln in h_lanes if ln.get("root") == r.get("root") and ln.get("queue") == r.get("queue")),
            h_lanes[0],
        )
        hold = is_hold(jid)
        job_row: dict = {
            "id": jid,
            "lane": target_ln["id"],
            "status": "done",
            "est_min": r.get("est_min"),
            "start_ts": s0,
            "end_ts": e1,
            "actual_min": round(max(0.0, e1 - s0) / 60.0, 2),
            "hold": hold,
            "group": None if hold else _group_of(jid, cfg["groups"], cfg["auto_groups"]),
            "last_line": None,
            "log_mtime": None,
            **({"attempt_id": r["attempt_id"]} if DB.row_attempt_id(r) else {}),
            "from_usage": True,
        }
        if r.get("ngpu") == 0:
            job_row["no_gpu"] = True
        snap["jobs"].append(job_row)
        target_ln["total"] = int(target_ln.get("total") or 0) + 1
        target_ln["done"] = int(target_ln.get("done") or 0) + 1


def _attempts(snap: dict, pid: str, t: float, *, eph_hids: set[str] | None = None) -> list[dict]:
    """失败的尝试（任务后来重跑成功也留着）：时间线画成细红条，解释那段时间车道上发生了什么。
    经 SQLite usage 复合索引查询本项目用量记录（存 30 天），按主机、目录、清单对到本项目的车道。
    交回算力池的车道（#99）：车道主机是 pool，跑过的行记在实际跑的那几台下，各台都看；失败的尝试带上那台（host），
    跑完、失败的任务没有 host 的按最后一次的行补上那台，项目页把它们画在那台下面（#89：已经跑过的按实际跑的主机画）。"""
    root_lanes = [ln for ln in snap["lanes"] if ln.get("root")]
    if not root_lanes:
        return []
    has_pool = any(ln.get("pool") for ln in root_lanes)
    q_hosts = None if has_pool else list(dict.fromkeys(ln["host"] for ln in root_lanes if ln.get("host")))
    all_rows = DB.query_usage(hosts=q_hosts, project=pid, st_in=("done", "failed") if has_pool else ("failed",))   # 只用失败的（池车道另要跑完的认最后一台）：不解析别的行
    # Colab 的实际目录随租约变化，失败记录按不可变尝试关联逻辑车道。
    cp_lanes = {ln["id"] for ln in root_lanes if ln.get("type") == "colab_pool"}
    by_attempt = {(j.get("host"), j["id"], j["attempt_id"]): j["lane"] for j in snap["jobs"]
                  if j.get("attempt_id") and j["lane"] in cp_lanes}
    rows_by_host: dict[str, list[dict]] = {}
    rows_by_pool: dict[str, list[tuple[str, dict]]] = {}
    for h, r in all_rows:
        lid = by_attempt.get((h, r.get("n"), DB.row_attempt_id(r))) if by_attempt else None
        if lid:
            rows_by_pool.setdefault(lid, []).append((h, r))
        else:
            rows_by_host.setdefault(h, []).append(r)
    eph_set = (
        set(eph_hids or ())
        | {h["id"] for h in snap.get("hosts") or [] if h.get("id") and caps_of_entry(h).source == "ephemeral"}
        | {ln["host"] for ln in root_lanes if ln.get("host") and ln.get("type") == "ephemeral"}
    )
    lanes_by_host: dict[str, list[dict]] = {}
    for ln in root_lanes:
        if not ln.get("pool") and ln.get("host"):
            lanes_by_host.setdefault(ln["host"], []).append(ln)
    out, last = [], {}
    for ln in root_lanes:
        if ln["id"] in cp_lanes:
            mine = rows_by_pool.get(ln["id"], [])
        elif ln.get("pool"):
            mine = [(h, r) for h, r in all_rows if (r.get("root"), r.get("queue")) == (ln["root"], ln["queue"])]
        else:
            lh = ln["host"]
            h_lanes = lanes_by_host.get(lh) or []
            if lh in eph_set and h_lanes and ln is h_lanes[0]:
                # 临时主机按 host_id 兜底：未命中本机其他车道 (root, queue) 的历史失败行归入首条临时车道，与 done 回填对齐（#816）
                other_rqs = {(ol.get("root"), ol.get("queue")) for ol in h_lanes[1:]}
                mine = [(lh, r) for r in rows_by_host.get(lh) or ()
                        if (r.get("root"), r.get("queue")) == (ln["root"], ln["queue"])
                        or (r.get("root"), r.get("queue")) not in other_rqs]
            else:
                mine = [(lh, r) for r in rows_by_host.get(lh) or () if (r.get("root"), r.get("queue")) == (ln["root"], ln["queue"])]
        out += [{"name": r["n"], "lane": ln["id"], "t0": r["s"], "t1": r["t"], **({"host": h} if ln.get("pool") else {})}
                for h, r in mine if r.get("st") == "failed" and r["t"] >= t - KEEP_LONG_S]
        if ln.get("pool"):
            last.update({(ln["id"], r["n"]): (h, r.get("pool")) for h, r in sorted(mine, key=lambda x: x[1]["t"]) if r.get("st") in ("done", "failed")})   # 最后一次的那台
    joint_ids = {ln["id"] for ln in root_lanes if ln.get("joint")}
    for j in snap["jobs"]:
        if j["status"] in ("done", "failed") and not j.get("host") and (j["lane"], j["id"]) in last:
            j["host"], exec_pool = last[(j["lane"], j["id"])]
            if exec_pool and j["lane"] in joint_ids:
                j["exec_pool"] = exec_pool
    return out


def eta_by_progress(src: str | None) -> bool:
    """运行中任务的预计结束是不是真正按日志进度外推出来的（近期速度、进度、进度（停了一阵））：
    overview._to_worker 据此写进 eta.json 的 prog，worker 的 run_tot 只把这些算作“按进度估”，
    避免把没有进度行时看板回写的估时（开始 + 预计时长）当成按进度估的回声（#149）；
    被历史校验夹逼后的“进度（按历史校验）”不计入，避免失衡进度污染 run_tot 与拼卡 _eta_live（#980）。"""
    return src in ("近期速度", "进度", "进度（停了一阵）")


SKEW_WINDOW = 6                # 偏斜判定观察窗口（取最近 6 条已完成样本，#980）
PROG_HIST_KEEP = 12            # 每类任务在 state.json["prog_hist"] 中保留的近期已完成样本上限（#980）
SKEW_END_FRAC = 0.75           # 正常退出时最终进度 k/N < 0.75 视为「未满即退」偏斜样本（#980）
SKEW_ALERT_COOLDOWN_S = 24 * 3600  # 仅因已完成样本保留 progress_skew 提醒的窗口（#980）


def _prog_hist_sort_key(r: dict) -> tuple[int, int, str]:
    """已完成进度档案的稳定时间序键（按结束时刻、开跑时刻、唯一运行标识升序，#980）。"""
    return (int(r.get("t") or 0), int(r.get("run") or 0), str(r.get("id") or ""))


def _is_skew_sample(rec: dict) -> bool:
    """单条已完成进度样本是否呈现刻度偏斜（未满即退或运行期线性外推严重高估，#980）。"""
    end, pr = rec.get("end"), rec.get("proj_r")
    return (isinstance(end, (int, float)) and not isinstance(end, bool) and end < SKEW_END_FRAC) or (
        isinstance(pr, (int, float)) and not isinstance(pr, bool) and pr > SKEW_PROJ_RATIO
    )


def analyze_progress_skew(samples: list[dict] | None) -> _ProgressSkew:
    """分析某类任务近期已完成进度样本（state['prog_hist'][cls]），返回统计与偏斜判定（#980）。"""
    valid = [s for s in (samples or ()) if isinstance(s, dict)
             and isinstance(s.get("min"), (int, float)) and not isinstance(s.get("min"), bool)
             and math.isfinite(s["min"]) and s["min"] > 0][-SKEW_WINDOW:]
    if not valid:
        return {"n": 0, "med_s": None, "max_s": None, "prog_n": 0, "skew_n": 0,
                "skew_confirmed": False, "clean": False, "med_end": None, "med_proj_r": None}
    mins = [float(s["min"]) for s in valid]
    prog_rows = [s for s in valid if not s.get("multi") and (s.get("end") is not None or s.get("proj_r") is not None)]
    skew_rows = [s for s in prog_rows if _is_skew_sample(s)]
    recovered = len(prog_rows) >= 2 and not _is_skew_sample(prog_rows[-1]) and not _is_skew_sample(prog_rows[-2])
    skew_confirmed = (not recovered and len(prog_rows) >= SKEW_MIN_SAMPLES
                      and len(skew_rows) >= 2 and len(skew_rows) * 2 >= len(prog_rows))
    clean = (not skew_confirmed and len(prog_rows) >= SKEW_MIN_SAMPLES
             and (len(skew_rows) == 0 or (len(prog_rows) >= 4 and len(skew_rows) * 3 < len(prog_rows))))
    low_ends = [float(s["end"]) for s in skew_rows if isinstance(s.get("end"), (int, float)) and s["end"] < SKEW_END_FRAC]
    high_projs = [float(s["proj_r"]) for s in skew_rows if isinstance(s.get("proj_r"), (int, float)) and s["proj_r"] > SKEW_PROJ_RATIO]
    return {
        "n": len(valid), "med_s": statistics.median(mins) * 60.0, "max_s": max(mins) * 60.0,
        "prog_n": len(prog_rows), "skew_n": len(skew_rows),
        "skew_confirmed": skew_confirmed, "clean": clean,
        "med_end": statistics.median(low_ends) if low_ends else None,
        "med_proj_r": statistics.median(high_projs) if high_projs else None,
    }


def _record_prog_hist(j: dict, key: str, lane_id: str, where: str, work: dict, t: float, fresh: bool) -> None:
    """记录正常完成任务（done）的进度档案供后续偏斜识别与历史校验夹逼（#980）。"""
    actual_min = j.get("actual_min")
    start_ts = j.get("start_ts")
    if actual_min is None or actual_min <= 0 or not start_ts:
        return
    cls = base_name(j["id"])
    rows = work.setdefault("prog_hist", {}).setdefault(cls, [])
    run = int(start_ts)
    end_t = int(j.get("end_ts") or t)
    seg = work["segs"].get(key)
    same_run = bool(seg and seg.get("run") is not None and abs(float(seg["run"]) - float(start_ts)) <= 2.0)
    # 归档执行主机只认任务实跑物理机或同次运行 seg["host"]，绝不用搬迁后车道当前登记主机（#980 P1-1）
    raw_host = j.get("host") or (seg.get("host") if same_run else None)
    host_val = raw_host if (raw_host and not is_shared_host(raw_host)) else None
    rec_id = f"{lane_id}/{j['id']}@{run}"
    is_multi = bool(same_run and seg.get("k", 1) > 1)
    end_frac, proj_r = None, None
    if not is_multi:
        # 仅消费非回填的真实终态进度；绝不把运行中快照 seg["last"] 或 _norm_jobs 回填进度冒充终态（#980 P1-2）
        pr = None if j.get("progress_backfilled") else j.get("progress")
        if pr and len(pr) >= 2 and pr[1] > 0 and 0 < pr[0] <= pr[1]:
            end_frac = round(float(pr[0]) / float(pr[1]), 4)
        pms = seg.get("proj_mins") if same_run else None
        if pms:
            proj_r = round(float(statistics.median(pms)) / float(actual_min), 3)
    existing = next((r for r in rows if isinstance(r, dict) and r.get("id") == rec_id), None)
    if existing is None:
        # 匿名旧盘记录迁移：按落盘值严格精确相等，且仅在唯一命中时认领（#980 P2）
        am_r = round(float(actual_min), 2)
        cands = [
            r for r in rows if isinstance(r, dict) and not r.get("id")
            and r.get("run") == run and r.get("t") == end_t
            and r.get("min") == am_r and r.get("end") == end_frac
        ]
        if len(cands) == 1:
            existing = cands[0]
    if existing is not None:
        if not existing.get("id"):
            existing["id"] = rec_id
        if is_multi:
            existing["multi"] = True
            existing["end"] = None
            existing["proj_r"] = None
        elif not existing.get("multi"):
            if end_frac is not None and existing.get("end") is None:
                existing["end"] = end_frac
            if proj_r is not None and existing.get("proj_r") is None:
                existing["proj_r"] = proj_r
        if host_val and not existing.get("host"):
            existing["host"] = host_val
    else:
        rows[:] = sorted((r for r in rows if isinstance(r, dict)), key=_prog_hist_sort_key)[-PROG_HIST_KEEP:]
        new_key = (end_t, run, rec_id)
        if len(rows) < PROG_HIST_KEEP or new_key > _prog_hist_sort_key(rows[0]):
            rec = {"id": rec_id, "run": run, "min": round(float(actual_min), 2), "end": end_frac, "proj_r": proj_r, "t": end_t}
            if is_multi:
                rec["multi"] = True
            if host_val:
                rec["host"] = host_val
            rows.append(rec)
            rows.sort(key=_prog_hist_sort_key)
            del rows[:-PROG_HIST_KEEP]
    entry = (work.get("wst") or {}).get(host_val) or {}
    host_t = t + host_skew(entry, work.get("worker_board_t") or t)
    if fresh and host_t - float(j.get("end_ts") or host_t) <= SKEW_ALERT_COOLDOWN_S:
        work.setdefault("skew_alerts", {}).setdefault((lane_id, cls), where)


def _host_gpus_info(work: dict, cur_host: str | None) -> tuple[dict, list[dict]]:
    """取出物理机最新 worker status 与含型号的 GPU 列表（供夹逼型号校验共用，#980 P1）。"""
    st = ((work.get("wst") or {}).get(cur_host) or {}).get("status") or {}
    gs = [g for g in ((st.get("info") or {}).get("gpus") or ()) if isinstance(g, dict) and g.get("name")]
    return st, gs


def _dur_matches_host(d: dict, cur_host: str | None, lane_h: str | None, work: dict,
                      j: dict | None = None) -> bool:
    """核对 worker duration 夹逼摘要（hist_n/hist_max）是否匹配当前任务真实执行物理机/GPU 型号（#980 P1）。"""
    if not (d.get("same") and (d.get("hist_n") or 0) >= SKEW_MIN_SAMPLES and d.get("min")):
        return False
    if not cur_host or is_shared_host(cur_host):
        return False
    hh, hg = d.get("hist_host"), d.get("hist_gpu")
    _, gs = _host_gpus_info(work, cur_host)
    if hh:
        return hh == cur_host and mixed_gpu_clamp_ok(gs, (j or {}).get("gpus"), (j or {}).get("gpu_n"), None, bool(d.get("hist_cpu")))
    if hg:
        if not gs:
            return cur_host == lane_h
        return mixed_gpu_clamp_ok(gs, (j or {}).get("gpus"), (j or {}).get("gpu_n"), hg, False)
    return cur_host == lane_h and len({g["name"] for g in gs}) <= 1


def _apply_progress_skew(j: dict, seg: dict | None, el: float, est: tuple[float, str, float | None] | None,
                         d: dict, work: dict, lane_id: str, where: str, t: float, fresh: bool, *, new_sample: bool = False, exec_host: str | None = None) -> tuple[float, str, float | None] | None:
    """对线性进度外推做历史耗时校验/夹逼，并登记偏斜诊断提醒与运行期线性外推跟踪（#980）。"""
    cls = base_name(j["id"])
    rows = work.get("prog_hist", {}).get(cls) or []
    sk = analyze_progress_skew(rows)
    if fresh:
        work.setdefault("skew_alerts", {}).setdefault((lane_id, cls), where)
    lane_h = (work.get("lane_host") or {}).get(lane_id)
    cur_host = exec_host or j.get("host") or (seg.get("host") if seg else None) or lane_h
    if seg is not None and cur_host and not is_shared_host(cur_host) and not seg.get("host"):
        seg["host"] = cur_host
    if not est or not eta_by_progress(est[1]):
        return est
    pr = j.get("progress")
    last_ts = seg.get("last_ts") if seg is not None else None
    if (new_sample and seg is not None and seg.get("k", 1) <= 1 and pr and pr[1] > 0
            and pr[0] / pr[1] <= 0.85 and last_ts is not None and est[2] and est[2] > 0
            and seg.get("proj_ts") != last_ts):
        # 历史投影严格锚定新采样时刻的有效已用时长与速度，不受下轮重采或 left(r) 防归零重锚定污染（#980 P1-4）
        run_t0 = float(seg["run"]) if seg.get("run") is not None else float(j.get("start_ts") or last_ts)
        sample_el = float(last_ts) - run_t0 - float(seg.get("sus0") or 0.0)
        if sample_el >= 60.0:
            rem_at_sample = (float(pr[1]) - float(pr[0])) / (float(est[2]) / 60.0)
            pms = seg.setdefault("proj_mins", [])
            pms.append(round((sample_el + rem_at_sample) / 60.0, 2))
            del pms[:-30]
            seg["proj_ts"] = last_ts
    skew_c, clean_h = sk["skew_confirmed"], sk["clean"]
    if _dur_matches_host(d, cur_host, lane_h, work, j):
        h_med = float(d["min"]) * 60.0
        h_max = float(d.get("hist_max") or d["min"]) * 60.0
        h_n = int(d["hist_n"])
    else:
        _, gs = _host_gpus_info(work, cur_host)
        mixed_host = len({g["name"] for g in gs}) > 1
        same_host = [] if mixed_host else [
            float(r["min"]) for r in rows
            if isinstance(r, dict) and cur_host and not is_shared_host(cur_host) and r.get("host") == cur_host
            and isinstance(r.get("min"), (int, float)) and not isinstance(r.get("min"), bool)
            and math.isfinite(r["min"]) and r["min"] > 0
        ]
        if len(same_host) >= SKEW_MIN_SAMPLES:
            h_med = statistics.median(same_host) * 60.0
            h_max = max(same_host) * 60.0
            h_n = len(same_host)
            if cur_host == lane_h and d.get("min") and float(d["min"]) * 60.0 > h_med:
                h_med = float(d["min"]) * 60.0
                h_max = max(h_max, h_med)
        else:
            if clean_h:
                j["eta_verified"] = True
            return est
    clamped_rem, hit = clamp_progress_eta(el, est[0], h_med, h_max, h_n, skew_confirmed=skew_c, clean_progress_hist=clean_h)
    if hit:
        return (clamped_rem, "进度（按历史校验）", est[2])
    if clean_h:
        j["eta_verified"] = True
    return est


def _emit_skew_alerts(snap: dict, work: dict) -> None:
    """在本轮全部任务入账后，按最新 prog_hist 统一判定并发出 progress_skew:<车道>:<类> 诊断提醒（#980）。"""
    ph = work.get("prog_hist") or {}
    for (lane_id, cls), where in sorted(work.get("skew_alerts", {}).items()):
        sk = analyze_progress_skew(ph.get(cls))
        if not sk["skew_confirmed"]:
            continue
        me, mp = sk.get("med_end"), sk.get("med_proj_r")
        if me is not None and mp is not None:
            why = f"近 {sk['prog_n']} 次已完成样本中 {sk['skew_n']} 次存在进度刻度偏斜（常见在 {me:.0%} 即正常退出，且线性外推偏大约 {mp:.1f}×）"
        elif me is not None:
            why = f"近 {sk['prog_n']} 次已完成样本中 {sk['skew_n']} 次在进度仅约 {me:.0%} 时即正常退出"
        else:
            why = f"近 {sk['prog_n']} 次已完成样本中 {sk['skew_n']} 次出现进度刻度失衡或尾部瞬跳（运行期线性外推偏大约 {mp:.1f}×）"
        snap["alerts"].append(alert(
            f"progress_skew:{lane_id}:{cls}", "agent",
            i18n.Notice(f"{where} 的同类任务 {cls} {why}，导致线性 ETA 显著高估（看板已按历史实测自动夹逼）。"
                        "请调整脚本的 PROGRESS k/N 刻度使其与真实墙钟耗时大致同权，轻收尾/验证/导出折叠为 1–2 步"
                        "（见 skills/lab-experiments/lists.md「Progress lines (required)」）；连续跑完 2 条正常样本后本提醒自动解除",
                        "notify.progress_skew", {"where": _lane_location(where), "group": cls})))


def _segment_eta(pr: Sequence[int] | None, samples: Sequence[Sequence[float]], seg: dict | None, el: float, floor: float | None, is_multi: bool, t: float,
                 hold: bool = False, paused: float = 0.0) -> tuple[float, str, float | None] | None:
    """运行中任务的剩余秒数：返回 (剩余, 来源, 速度 步/分钟) 或 None（交给估时、无估时等后备）。

    PROGRESS 只当作当前这一段的进度：有近期速度用近期速度，否则按这一段里第一个采样到最新采样的平均速度外推。
    第一段从第一个步数 > 0 的采样算起，不按任务开始时刻：开头加载、预热可能长时间不打进度（Issue #14：开头 102 分钟不打，
    按任务开始外推把预计结束推到 31～88 小时后），一行进度报出的步数也分不清是开头没做活还是做了没打。
    第一段只有一个步数 > 0 的采样时按 估时 − 已用；没有估时或已超估时按 overrun_left（已用的 20%、至少 10 分钟，与 worker 的
    run_end 同一口径），不按已用时间外推（Issue #17：开头静默比估时还长时同样出尖峰）。下一轮有了第二个采样就换成平均速度。
    返回的剩余都从 t 起算：按速度外推的（近期速度、进度）剩余步数是最后一个采样时的，从那个采样的时刻起算再扣掉到 t 的这段，
    日志隔一阵才打一行时预计结束不随采集轮次往后漂、新进度来了再跳回（#140；外推的结束已过还在跑时剩下的步数从现在起算，不写 0）；paused 是最后一个采样之后被挂起的秒数，不算在扣掉的这段里。
    多段任务（见过分段、同组任务分过段，或进度已到头仍在跑）剩余至少是 整个任务估时 − 已用，后面还没打进度的段不会被漏掉；
    刚换段还没有速度时也用它。进度停了（不打进度的段，如核对、审计）不再按比例外推，改用估时；没有估时才按平均速度（起点同上）。"""
    first = not seg or (seg["k"] == 1 and seg["i0"] == 0)
    gap = [b[0] - a[0] for a, b in zip(samples, samples[1:])]
    stale = (len(samples) >= 2 or not first) and bool(samples) and t - samples[-1][0] > max(600, 3 * (statistics.median(gap) if gap else 0))
    recent = None if stale else _recent_rate(samples, t, seg)
    a = next((x for x in samples if x[1] > 0), None) if first else [cast(dict, seg)["t0"], cast(dict, seg)["i0"]]   # 平均速度的起点
    d = None
    if pr and a and samples and pr[0] > a[1] and samples[-1][0] > a[0]:
        raw_d = samples[-1][0] - a[0]
        a_sus = _samp_sus(seg, a[0]) if first else float((seg or {}).get("s0") or 0.0)
        sus_d = max(0.0, _samp_sus(seg, samples[-1][0]) - a_sus)
        eff_d = raw_d - sus_d
        d = eff_d if eff_d > 0 else None   # 平均速度的有效运行跨度（秒，扣除采样间挂起，#980 P1-3）
    # 第一段只有一个步数 > 0 的采样。采样修剪空了（日志 PROG_KEEP 以上没更新、进度还在）不算：那不是进度刚开始，交给估时等后备
    single = first and bool(pr) and cast("Sequence[int]", pr)[0] > 0 and d is None and bool(samples)
    over = (overrun_left(el), f"剩余按已用的 {OVER_FRAC:.0%}（进度刚开始）", None)   # 它又没有估时或已超估时
    out = None
    # 剩余步数是最后一个采样时的：按速度外推的从那时起算，换成从现在起的剩余（#140：不随轮次往后漂）；其间挂起的不算在跑。
    # 外推的结束已过、任务还在跑（最后一次进度之后变慢了）时不写 0（同 #138：预计结束总是“现在”，后面的任务每轮往后滑），
    # 剩下的步数按这个速度从现在起算
    since = max(0.0, t - samples[-1][0] - paused) if samples else 0.0
    left: Callable[[float], float] = lambda r: r - since if r > since else r   # noqa: E731
    if pr and recent:
        out = (left((pr[1] - pr[0]) / recent), "近期速度", recent * 60)
    elif pr and not stale:
        if d:
            out = (left(d * (pr[1] - pr[0]) / (pr[0] - cast("Sequence[float]", a)[1])), "进度", (pr[0] - cast("Sequence[float]", a)[1]) / d * 60)
        elif single:
            out = (floor * 60 - el, "估时（进度刚开始）", None) if floor and floor * 60 > el else over
    if out and is_multi and floor and floor * 60 - el > out[0]:
        out = (floor * 60 - el, "估时（多段任务，进度只算当前这段）", out[2])
    if out is None and pr and (stale or is_multi) and not hold:
        if floor:
            # 超了估时：剩余按 overrun_left，不写 0（否则预计结束总是“现在”，后面的任务每轮往后滑，#138）
            out = (floor * 60 - el, "估时（这段不打进度）" if stale else "估时（刚换段）", None) if floor * 60 >= el else (overrun_left(el), "已超估时", None)
        elif d:
            out = (d * (pr[1] - pr[0]) / (pr[0] - cast("Sequence[float]", a)[1]), "进度（停了一阵）", None)
        elif single:
            out = over
    return out


def _progress_samples(prog: dict, segs: dict, j: dict, t: float, sus: float = 0.0) -> tuple[list[list[float]], dict | None]:
    """记下运行中任务这一次的进度（时刻取日志最后修改时间），返回 (这一段的全部采样 [[t, i, n], ...], 这一段的起点)。

    一个任务可以分几段各打各的 PROGRESS（如先训练一组、核对，再训练另一组）。进度回退或总步数变了就算换了一段：
    采样清空，段起点记为新段第一次看到的 (时刻, 步数)，第几段记在 k。这一次运行里实际出现过有效步进（k > 0）才记 seen（noprogress 告警看它，
    仅打 0/1 假壳或一直卡在 0/N 不置位，#534）；同时在 last 记下本轮真实解析到的最新进度 [i, n]（含 0/N 供界面展示，不随 PROG_KEEP 采样修剪丢失，随 seg 按 run 重建自动清零）。
    sus 是这一次运行到此刻累计挂起的秒数（_suspend_track）：记下新采样时的那份 sus0，_segment_eta 据此扣掉最后一个采样之后挂起的时长。"""
    key = f"{j['lane']}/{j['id']}"
    ss = prog.setdefault(key, [])
    seg = segs.get(key)
    start_ts = j.get("start_ts")
    if not seg or start_ts is None or seg.get("run") != start_ts:
        if seg or start_ts is None:                               # 新的一次运行（如失败后重跑）或缺失 start_ts：第一段从任务开始算
            ss.clear()
        # 第一次见到这个任务：已有采样（升级前留下的）就从最早那个采样算起，它一定在当前这段里
        seg = segs[key] = ({"run": start_ts, "t0": ss[0][0], "i0": ss[0][1], "k": 1} if ss else
                           {"run": start_ts, "t0": t if start_ts is None else start_ts, "i0": 0, "k": 1})
    if ss and "last" not in seg:
        seg["last"] = [int(ss[-1][1]), int(ss[-1][2])]
    pr = j.get("progress")
    last = seg.get("last")
    if (pr and pr[0] > 0) or any(x[1] > 0 for x in ss) or (last and last[0] > 0):
        seg["seen"] = True
    elif seg.get("seen") and seg.get("k", 1) <= 1 and seg.get("i0", 0) <= 0 and (last is not None or pr is not None):
        # 迁移升级前仅见过 0/1 或 0/N 就置 seen=True 的旧 state.json 记录（#534）：第一段步数单调不减，
        # 未换段（k<=1 且 i0<=0）且当前/历史进度全为 0 说明从未出现有效步进，自动清除旧假真；
        # 已换段（k>1）或无 last/ss 且本轮无进度行（升级前超 PROG_KEEP 的老状态）保留不变，不误伤真进度任务。
        seg.pop("seen", None)
    if pr:
        pr_pair = [int(pr[0]), int(pr[1])]
        ts = j.get("log_mtime") or t
        sus_r = round(float(sus), 1)
        prev = ss[-1][1:3] if ss else seg.get("last")
        if prev and (prev[1] != pr_pair[1] or pr_pair[0] < prev[0]):  # 总步数变了或进度回退：换了一段，重新采
            ss.clear()
            seg.update(t0=ts, i0=pr_pair[0], s0=sus_r, k=seg["k"] + 1)
            for dk in ("last", "last_ts", "proj_mins", "proj_ts", "sus_by_t"):
                seg.pop(dk, None)
        # 首采和换段只建立基线。采样修剪空后仍用 last 区分真步进和同行刷新。
        if (ss and ss[-1][1] != pr_pair[0] and ts > ss[-1][0]) or (not ss and seg.get("last") != pr_pair):
            seg["advanced"] = bool(seg.get("last") and pr_pair[0] > seg["last"][0]
                                   and not j.get("progress_backfilled") and ts > seg.get("last_ts", 0))
            ss.append([ts, pr_pair[0], pr_pair[1]])
            seg["sus0"] = sus
            seg["last_ts"] = ts
            if sus_r > 0:
                seg.setdefault("sus_by_t", {})[str(round(ts, 3))] = sus_r
        seg["last"] = pr_pair
    ss[:] = [x for x in ss if t - x[0] <= PROG_KEEP][-300:]
    if seg.get("sus_by_t"):
        keep_ts = {str(round(x[0], 3)) for x in ss}
        seg["sus_by_t"] = {k: v for k, v in seg["sus_by_t"].items() if k in keep_ts}
    return ss, seg


def _suspend_track(susp: dict[str, _Suspension], key: str, j: dict, t: float, *, skew: float = 0, paused: bool | None = None, prep: bool = False) -> _Suspension:
    """累计运行中任务被挂起或处于临时主机非 running 准备阶段的时长。刚发现挂起时，从日志最后更新算起（挂起后日志不再写，最多多算一个日志间隔）；
    刚发现处于准备阶段且尚未有进度时，从 start_ts 起算的准备时长一并扣除，防止进入 running 后把准备期混入已用时长与速度推演（#576）；
    之后相邻两次采集都看到挂起/准备，就把这段间隔记上。同时记下最近一次看到的 log_mtime 与当时累计挂起秒数（log_t / log_s），
    供 _job_times 扣除日志最后更新之后的挂起区间（#339）；记上的一段跨过日志最后更新时，之前那部分同步记进 log_s，
    静默时长只扣日志之后的部分（如首次采到即在准备阶段、准备期里还写过日志，#576 审查）。"""
    sr = cast("_Suspension", susp.get(key))  # 缺失或重跑时由下方 created 分支先补齐
    created = not sr or sr.get("start") != j["start_ts"]
    if created:                                              # 新的一次运行（如失败后重跑）：重新计
        sr = susp[key] = cast("_Suspension", {"start": j["start_ts"], "s": 0.0, "last": None, "t": t})
    mt = j.get("log_mtime")
    if mt and sr.get("log_t") != mt:                        # 必须在累加本轮挂起前记 log_s，使首次发现挂起的那段也算在 log_mtime 之后
        sr["log_t"] = mt
        sr["log_s"] = sr["s"]
    is_paused = bool(j.get("suspended")) if paused is None else bool(paused)
    def add(t_from: float) -> None:
        # 记上 t_from → t 这段；其中落在日志最后更新之前的部分同步记进 log_s，静默只扣日志之后的那部分（#576 审查）
        span = t - t_from
        if mt and sr.get("log_t") == mt:
            sr["log_s"] = sr.get("log_s", 0.0) + min(span, max(0.0, mt - skew - t_from))
        sr["s"] += span

    if is_paused:
        if sr["last"] is not None:
            add(sr["last"])
        elif prep:
            # 仅在本次运行首次采集即处于准备阶段（created=True）才从 start_ts 起扣；带 0/N 这类还没步进的进度也算没开跑（#576 审查）；
            # 运行中途动态切到非 running 阶段时绝不回扣历史已跑时长，仅从本轮起记录准备起点（#576）
            pr0 = j.get("progress")
            if created and j.get("start_ts") and t + skew > j["start_ts"] and not (pr0 and pr0[0] > 0):
                add(j["start_ts"] - skew)
        elif mt and j["start_ts"] < mt < t + skew:
            resume_floor = sr.get("resume_t")
            if resume_floor is None and sr.get("s", 0.0) > 0:
                resume_floor = sr.get("t")
            t0_sus = max(mt - skew, float(resume_floor or 0.0))
            if t0_sus < t:
                sr["s"] += t - t0_sus
        sr["last"] = t
    else:
        if sr["last"] is not None:
            sr["resume_t"] = t
        sr["last"] = None
    sr["t"] = t
    return sr


def _samp_sus(seg: dict | None, ts: float) -> float:
    """采样时刻 ts 对应的累计挂起秒数（存于 seg['sus_by_t']，不改变 work['prog'] 3 元组契约，#980 P1-3）。"""
    return float(((seg or {}).get("sus_by_t") or {}).get(str(round(ts, 3)), 0.0))


def _speeds(ss: Sequence[Sequence[float]], seg: dict | None = None) -> list[list[float]]:
    """相邻两次采样之间的速度（步 / 分钟，扣除区间挂起），供页面画速度曲线。"""
    out = []
    for a, b in zip(ss, ss[1:]):
        dt = (b[0] - a[0]) - max(0.0, _samp_sus(seg, b[0]) - _samp_sus(seg, a[0]))
        if dt > 20:
            out.append([b[0], round((b[1] - a[1]) / dt * 60, 3)])
    return out


def _recent_rate(ss: Sequence[Sequence[float]], t: float, seg: dict | None = None) -> float | None:
    """最近 RECENT 秒内的平均速度（步 / 秒，扣除区间挂起）；有效跨度不足 5 分钟或没有前进时返回 None。"""
    rs = [x for x in ss if t - x[0] <= RECENT]
    if len(rs) >= 2 and rs[-1][1] > rs[0][1]:
        dt = (rs[-1][0] - rs[0][0]) - max(0.0, _samp_sus(seg, rs[-1][0]) - _samp_sus(seg, rs[0][0]))
        if dt >= 300:
            return (rs[-1][1] - rs[0][1]) / dt
    return None


_JS_SLOT = re.compile(r"/\*__JS:([A-Za-z0-9_./-]+\.js)__\*/")
_I18N_SLOT = re.compile(r"/\*__I18N:([a-z0-9_-]+)__\*/")
_LOGIN_COMMON_SLOT = "/*__LOGIN_COMMON__*/"
_LOGIN_CORE_RE = re.compile(r"/\*__LOGIN_CORE_START__\*/([\s\S]*?)/\*__LOGIN_CORE_END__\*/")
_PAGE_TEMPLATES = ("overview.html", "page.html")
_STYLE_SLOT = "<style>/*__CSS__*/</style>"
_SCRIPT_RE = re.compile(r"<script>([\s\S]*?)</script>")
_ASSET_PREFIX_SLOT = "__LABMON_ASSET_PREFIX__"
_ASSET_LOCK = threading.Lock()
_ASSET_CHECK_S = 2.0
_asset_clock = time.monotonic
_AssetSig = tuple[tuple[int, int, int] | None, ...]


class _AssetBundle(NamedTuple):
    assets: Mapping[str, tuple[bytes, bytes, str]]
    shells: Mapping[tuple[str, str], str]
    ui_version: str
    inline: Mapping[str, str]


class AssetSnapshot(NamedTuple):
    sig: _AssetSig
    bundle: _AssetBundle
    check_at: float


_ASSET_CACHE: AssetSnapshot | None = None


_PY_SLOT = re.compile(r"/\*__PY:([a-z_]+)__\*/(?:null|\[\])")


def _py_consts() -> dict[str, str]:
    """页面脚本里 /*__PY:<名>__*/ 后的 null 或 [] 换成的 Python 常量（JSON）：后端唯一定义的取值表，页面不另写一份（#657、#690 U4、#812、#859）。"""
    from .caps import feature_meta
    from .push import all_cats_meta
    from .records import REPORT_PENDING_LABEL, REPORT_TRIAGE
    from .worker.pure import wait_states_meta
    return {
        "report_triage": json.dumps({"statuses": [list(x) for x in REPORT_TRIAGE], "pending": REPORT_PENDING_LABEL}, ensure_ascii=False),
        "feature_meta": json.dumps(feature_meta(), ensure_ascii=False),
        "push_cats": json.dumps(all_cats_meta(), ensure_ascii=False),
        "wait_states": json.dumps(wait_states_meta(), ensure_ascii=False),
    }


def _read_pkg_js(rel: str) -> str:
    p = (HERE / rel).resolve()
    if not p.is_relative_to(HERE) or not p.is_file():
        raise FileNotFoundError(f"找不到内联脚本：{rel}")
    consts = _py_consts()
    return _PY_SLOT.sub(lambda m: _script_json(consts[m.group(1)]), p.read_text(encoding="utf-8"))


def _i18n_script(scope: str, language: str | None = None) -> str:
    """生成单语或双语词典脚本（按页分域，先于或后于 common.js 执行均可自动合并进唯一 I18N 表）。"""
    def encode(bundle: dict) -> str:
        return _script_json(json.dumps(bundle, ensure_ascii=False, separators=(",", ":")))

    root = HERE / "locales"
    payload = encode(i18n.frontend_bundle(root, scope=scope, language=language))
    canon = f"window.__LABMON_I18N_CANON__={encode(i18n.canonical_bundle(root, scope, language))};" if language else ""
    return canon + (
        "(function(d){var w=window;if(typeof w.registerI18n==='function'){w.registerI18n(d);}"
        "else{var g=w.__LABMON_I18N__||(w.__LABMON_I18N__={});"
        "for(var l in d){var b=g[l]||(g[l]={});for(var n in d[l])b[n]=d[l][n];}}})"
        f"({payload});"
    )


def _login_common_js(common_src: str) -> str:
    """从唯一 common.js 提取登录页必需的极简运行时（I18N 注册、esc、api/postJSON、mkStore 与双语切换）。"""
    parts = [m.group(1).strip() for m in _LOGIN_CORE_RE.finditer(common_src)]
    if not parts:
        raise ValueError("common.js 缺少登录底座边界标记")
    return "\n".join(parts)


def _inline_js(html: str, read_js: Callable[[str], str] = _read_pkg_js) -> str:
    """把模板里的 /*__JS:...__*/、/*__I18N:...__*/ 与登录极简底座替换成对应脚本原文（单文件渲染，file:// 打开也可用）。"""
    out = _JS_SLOT.sub(lambda m: read_js(m.group(1)), html)
    out = _I18N_SLOT.sub(lambda m: _i18n_script(m.group(1)), out)
    if _LOGIN_COMMON_SLOT in out:
        out = out.replace(_LOGIN_COMMON_SLOT, _login_common_js(read_js("common.js")))
    return out


def _asset_sources() -> list[Path]:
    """版本指纹、静态资源与两种页面缓存共用的运行期源文件。"""
    pages = [(HERE / tpl).with_suffix(ext) for tpl in _PAGE_TEMPLATES for ext in (".html", ".css")]
    locales = [p for lang in i18n.SUPPORTED_LANGS for p in sorted((HERE / "locales" / lang).glob("*.json"))]
    return [*pages, *locales, HERE / "login.html", HERE / "common.js", *sorted((HERE / "page_js").glob("*.js")), *sorted((HERE / "overview_js").glob("*.js"))]


def _page_css(tpl: str) -> str:
    return (HERE / tpl).with_suffix(".css").read_text(encoding="utf-8")


def _data_init_scripts(head_js: str) -> str:
    """HTTP 拆分模式将内联 DATA 放进 application/json 脚本标签，初始化脚本用 JSON.parse 读取，跳过 JS 字面量 AST 解析（#519）。"""
    init_js = head_js.replace("/*__DATA__*/null", 'JSON.parse(document.getElementById("labmon-data").textContent)', 1)
    return (
        '<script id="labmon-data" type="application/json">/*__DATA__*/null</script>\n'
        f"<script>\n{init_js}\n</script>"
    )


def _compute_ui_version(sources: list[Path] | None = None) -> str:
    """按全部前端静态资源与页面模板内容计算 12 位短哈希（#559）：仅前端变更时改变，纯后端部署不变。"""
    h = hashlib.sha256()
    for p in sources if sources is not None else _asset_sources():
        try:
            rel = p.relative_to(HERE).as_posix()
        except ValueError:
            rel = p.name
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    h.update(json.dumps(_py_consts(), sort_keys=True).encode("utf-8"))     # 注入页面的后端常量变了也算前端变了
    h.update(json.dumps({"scopes": i18n.PAGE_I18N_SCOPES, "login_common": i18n.LOGIN_COMMON_KEYS, "canonical": i18n.CANONICAL_KEYS}, sort_keys=True).encode("utf-8"))
    return h.hexdigest()[:12]


# 只在普通代码状态整理空白。字符串、正则、模板文本和 CSS 转义均原样复制。
_LINE_END = re.compile(r"[\r\n\u2028\u2029]")
_QUOTED = r"'(?:[^'\\]++|\\.)*'" + '|' + r'"(?:[^"\\]++|\\.)*"'
_JS_TOKEN = re.compile(_QUOTED + r"|//[^\r\n\u2028\u2029]*|/\*.*?\*/|\s+|[\w$]+|\+\+|--|=>|\?\.|.", re.S)
_JS_REGEX = re.compile(r"/(?:[^/\\[\r\n\u2028\u2029]++|\\.|\[(?:[^\]\\\r\n\u2028\u2029]++|\\.)*\])+/[dgimsuvy]*")
_TEMPLATE_PART = re.compile(r"(?:[^$`\\]++|\$(?!\{)|\\.)*(?:`|\$\{)", re.S)
_CSS_TOKEN = re.compile(_QUOTED + r"|url\((?:[^()'\"\\]++|\\.)*\)|\\.|/\*.*?\*/|[ \t\r\n\f]+|[^/'\"\\u \t\r\n\f]+|.", re.I | re.S)
_JS_PREFIX = frozenset("return throw case delete void typeof new in instanceof yield await else do of default".split())
_JS_OPERATORS = frozenset("[ = => , ; : ? ! ~ + - * / % & | ^ < >".split())
_JS_CONTROL = frozenset("if while for with switch catch".split())


def _light_minify(source: str, ext: str) -> str:
    """HTTP 资产轻压缩。注释不能粘连词元，含换行的 JS 注释也参与自动分号插入。"""
    js = ext == "js"
    match = (_JS_TOKEN if js else _CSS_TOKEN).match
    out: list[str] = []
    pending = prev = ""
    controls: list[bool] = []
    blocks: list[bool] = []
    templates: list[int] = []  # 每层模板插值开始时的大括号深度
    expression = True
    pos = 0
    while pos < len(source):
        m = match(source, pos)
        assert m
        token = m[0]
        start, pos = pos, m.end()
        if token in ("'", '"'):
            return source
        if token.startswith("/*") or (js and token.startswith("//")):
            if js:
                if _LINE_END.search(token):
                    pending = "\n"
                elif not pending:
                    pending = " "
            elif (not pending and out and out[-1][-1] not in "{}:;,(" and pos < len(source)
                  and source[pos] not in " \t\r\n\f{}:;,)"):
                # CSS 注释分隔词元但不产生后代选择器，紧邻两侧时保留空边界。
                pending = "/**/"
            continue
        if token[0] in " \t\r\n\f" or (js and token.isspace()):
            if _LINE_END.search(token) or pending == "\n":
                pending = "\n"
            else:
                pending += token
            continue
        if pending and out:
            out.append(pending)
        pending = ""
        if js:
            if token == "`" or (token == "}" and templates and templates[-1] == len(blocks)):
                if token == "}":
                    templates.pop()
                part = _TEMPLATE_PART.match(source, pos)
                if not part:
                    return source
                pos = part.end()
                token = source[start:pos]
                expression = token.endswith("${")
                if expression:
                    templates.append(len(blocks))
            elif token == "/" and expression:
                literal = _JS_REGEX.match(source, start)
                if literal:
                    token, pos = literal[0], literal.end()
                expression = literal is None
            elif token == "(":
                controls.append(prev in _JS_CONTROL)
                expression = True
            elif token == ")":
                expression = bool(controls and controls.pop())
            elif token == "{":
                # 语句块结束可接正则，对象字面量结束则可接除法。
                blocks.append(prev in ("", ")", "else", "do", "try", "finally", ";", "{", "}"))
                expression = True
            elif token == "}":
                expression = bool(blocks and blocks.pop())
            elif token not in ("++", "--"):
                expression = (token in _JS_PREFIX and prev not in (".", "?.")) or token in _JS_OPERATORS
            prev = token
        out.append(token)
    return "".join(out)


_LAZY_OVERVIEW_MODULES = (
    "ov-help",
    "ov-account",
    "ov-sched",
    "ov-storage",
    "ov-fleet",
    "ov-fleetops",
    "ov-fleetgrab",
    "ov-project",
    "ov-colab",
    "ov-announce",
)
_LAZY_OVERVIEW_SET = frozenset(_LAZY_OVERVIEW_MODULES)


def _build_static_assets() -> _AssetBundle:
    """HTTP 壳、带内容哈希的预压缩资源（含独立按页分域 i18n 词典）与离线模板共用同一批脚本和样式。"""
    read_js = functools.cache(_read_pkg_js)
    inline: dict[str, str] = {}
    assets: dict[str, tuple[bytes, bytes, str]] = {}
    ui_ver = _compute_ui_version()

    def put(stem: str, ext: str, text: str) -> str:
        raw = _light_minify(text, ext).encode("utf-8")
        h = hashlib.sha256(raw).hexdigest()[:12]
        name = f"{stem}.{h}.{ext}"
        mime = "application/javascript" if ext == "js" else "text/css"
        assets[name] = (raw, gzip.compress(raw, compresslevel=9, mtime=0), mime + "; charset=utf-8")
        return name

    def make_shell(raw_html: str, css: str, scripts: list[str], head_js: str) -> str:
        tags = [f'<meta name="labmon-ui-version" content="{ui_ver}">',
                f'<link rel="stylesheet" href="{_ASSET_PREFIX_SLOT}{css}">']
        tags.extend(f'<script src="{_ASSET_PREFIX_SLOT}{name}" defer></script>' for name in scripts)
        shell = raw_html.replace(_STYLE_SLOT, "\n".join(tags), 1)
        return _SCRIPT_RE.sub(lambda _: _data_init_scripts(head_js), shell, count=1)

    common_name = put("common", "js", read_js("common.js"))
    shells: dict[tuple[str, str], str] = {}

    for tpl in _PAGE_TEMPLATES:
        stem = Path(tpl).stem
        raw = (HERE / tpl).read_text(encoding="utf-8")
        script = _SCRIPT_RE.search(raw)
        if not script or _STYLE_SLOT not in raw:
            raise ValueError(f"{tpl} 缺少页面脚本或样式占位符")
        body = script.group(1)
        prefix = "ov" if stem == "overview" else "pg"
        entries = [("common", common_name) if rel == "common.js"
                   else (f"{prefix}-{Path(rel).stem}", put(f"{prefix}-{Path(rel).stem}", "js", read_js(rel)))
                   for rel in _JS_SLOT.findall(body)]
        if stem == "overview":
            sync_scripts = [name for mod, name in entries if mod not in _LAZY_OVERVIEW_SET]
            lazy_urls = {mod: _ASSET_PREFIX_SLOT + name for mod, name in entries if mod in _LAZY_OVERVIEW_SET}
        else:
            sync_scripts = [name for _, name in entries]
            lazy_urls = {}
        style = _page_css(tpl)
        inline[tpl] = _inline_js(raw, read_js).replace(_STYLE_SLOT, f"<style>{style}</style>", 1)
        css = put(stem, "css", style)
        dictionaries = {lang: put(f"i18n-{stem}-{lang}", "js", _i18n_script(stem, lang)) for lang in i18n.SUPPORTED_LANGS}
        urls = {lang: _ASSET_PREFIX_SLOT + name for lang, name in dictionaries.items()}
        head_js = _I18N_SLOT.sub("", _JS_SLOT.sub("", body)).strip()
        head_js += f"\nwindow.__LABMON_I18N_ASSETS__ = {json.dumps(urls)};"
        if lazy_urls:
            head_js += f"\nwindow.__LABMON_LAZY_MODULES__ = {json.dumps(lazy_urls)};"
        for lang, name in dictionaries.items():
            shells[tpl, lang] = make_shell(raw, css, [name, *sync_scripts], head_js)

    # 登录前无法访问 /assets/，登录页始终内联极简运行时与 login 词典。
    inline["login.html"] = _inline_js((HERE / "login.html").read_text(encoding="utf-8"), read_js)
    return _AssetBundle(MappingProxyType(assets), MappingProxyType(shells), ui_ver, MappingProxyType(inline))


def _source_sig() -> _AssetSig:
    return tuple(file_sig(p) for p in _asset_sources())


def asset_snapshot() -> AssetSnapshot:
    """窗口内无锁读。仅冷启动等待构建，更新期间其他请求沿用已发布的整包。"""
    global _ASSET_CACHE
    current = _ASSET_CACHE
    if current is not None and _asset_clock() < current.check_at:
        return current
    if not _ASSET_LOCK.acquire(blocking=current is None):
        assert current is not None
        return current
    try:
        if _ASSET_CACHE is not current and _ASSET_CACHE is not None:
            return _ASSET_CACHE
        sig = _source_sig()
        if current is not None and current.sig == sig:
            bundle = current.bundle
        else:
            # 部署可能在指纹计算和打包之间改写文件，复核通过才发布。
            try:
                bundle = _build_static_assets()
            except FileNotFoundError:
                if current is None:
                    raise
                return current
            if _source_sig() != sig:
                if current is not None:
                    return current
                raise RuntimeError("构建期间前端资源发生变化")
        _ASSET_CACHE = AssetSnapshot(sig, bundle, _asset_clock() + _ASSET_CHECK_S)
        return _ASSET_CACHE
    finally:
        _ASSET_LOCK.release()


def asset_sig(snapshot: AssetSnapshot | None = None) -> _AssetSig:
    """首屏缓存键与渲染使用同一份已发布签名。"""
    return (snapshot or asset_snapshot()).sig


def _asset_bundle() -> _AssetBundle:
    return asset_snapshot().bundle


def static_assets() -> Mapping[str, tuple[bytes, bytes, str]]:
    return _asset_bundle().assets


def ui_version() -> str:
    return _asset_bundle().ui_version


@functools.lru_cache(maxsize=4)
def pwa_icon_png(size: int = 192) -> bytes:
    """纯标准库生成与 favicon 同款的 labmon PNG 图标（供 apple-touch-icon 与 Web App Manifest 共用，#1111）。"""
    def chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xffffffff)

    def in_rrect(x: float, y: float, rx: float, ry: float, rw: float, rh: float, r: float) -> bool:
        if x < rx or x > rx + rw or y < ry or y > ry + rh:
            return False
        dx = max(rx + r - x, 0.0, x - (rx + rw - r))
        dy = max(ry + r - y, 0.0, y - (ry + rh - r))
        return dx * dx + dy * dy <= r * r

    bg = (0x37, 0x8A, 0xDD)
    fg = (0xFF, 0xFF, 0xFF)
    dim = (0x93, 0xBF, 0xEE)  # #fff 55% 叠加在 #378ADD 上
    dot = (0x5D, 0xCA, 0xA5)
    rows = bytearray()
    for py in range(size):
        rows.append(0)
        y = (py + 0.5) * 32.0 / size
        for px in range(size):
            x = (px + 0.5) * 32.0 / size
            if (x - 22.75) ** 2 + (y - 10.0) ** 2 <= 2.6 * 2.6:
                rows.extend(dot)
            elif in_rrect(x, y, 7.0, 15.0, 4.5, 10.0, 1.5) or in_rrect(x, y, 13.75, 10.0, 4.5, 15.0, 1.5):
                rows.extend(fg)
            elif in_rrect(x, y, 20.5, 18.0, 4.5, 7.0, 1.5):
                rows.extend(dim)
            else:
                rows.extend(bg)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b"")


@functools.lru_cache(maxsize=1)
def pwa_manifest() -> bytes:
    """轻量 Web App Manifest 字节（与 serve.py / 离线预览共用，相对路径兼容反代前缀，#1111）。"""
    return json.dumps({
        "name": "labmon 工作台",
        "short_name": "labmon",
        "start_url": "./",
        "scope": "./",
        "display": "standalone",
        "background_color": "#f4f5f7",
        "theme_color": "#378ADD",
        "icons": [{"src": "apple-touch-icon.png", "sizes": "192x192", "type": "image/png", "purpose": "any"}],
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _inline_template(tpl: str) -> str:
    return _asset_bundle().inline[tpl]


def _page_shell(tpl: str, asset_prefix: str | None, snapshot: AssetSnapshot | None, lang: str) -> str:
    if asset_prefix is not None and tpl in _PAGE_TEMPLATES:
        shells = (snapshot or asset_snapshot()).bundle.shells
        return shells[tpl, lang].replace(_ASSET_PREFIX_SLOT, asset_prefix)
    return _inline_template(tpl)


def _script_json(raw_json: str) -> str:
    """脚本内的 JSON 不能提前结束标签。"""
    return raw_json.replace("<", "\\u003c")


def fill_raw(html: str, slot: str, raw_json: str) -> str:
    """把页面里的 /*__<slot>__*/null 换成已序列化的 JSON 字符串（第一处，仅做 < -> \\u003c 安全转义，#524）。"""
    return html.replace(f"/*__{slot}__*/null", _script_json(raw_json), 1)


def fill(html: str, slot: str, data: Any, *, compact: bool = False) -> str:
    """把页面里的 /*__<slot>__*/null 换成数据（第一处）：数据里的 < 一律写成 \\u003c，任务名、日志里的 </script>、<!-- 都不能让浏览器提前结束脚本。
    DATA 在渲染时填（render_page，HTTP 拆分模式传 compact=True 省去冗余空格）；ME（看板账号，#160）由看板服务发页面时按请求填（serve.Handler._me_packed）。"""
    dump = json.dumps(data, ensure_ascii=False, separators=(",", ":")) if compact else json.dumps(data, ensure_ascii=False)
    return fill_raw(html, slot, dump)


def render_page_raw(tpl: str, raw_json: str, title: str | None = None, asset_prefix: str | None = None, *,
                    snapshot: AssetSnapshot | None = None, lang: str = "zh-CN") -> str:
    """用已序列化的 JSON 字符串填充页面模板（跳过 json.dumps），供 HTTP 首屏 HTML 缓存复用响应字节（#524）。"""
    html = fill_raw(_page_shell(tpl, asset_prefix, snapshot, lang), "DATA", raw_json)
    if title:
        html = html.replace("<title>labmon</title>", f"<title>{_esc(title)}</title>", 1)
    return html


def _normalize_waiting_rows(rows: list[Any]) -> list[Any]:
    """离线导出/渲染 overview.html 时对未规范化的旧快照等待行按唯一实现补齐 state 与 gpu_n（不原地修改入参，#859）。"""
    if not any(isinstance(w, dict) and (w.get("state") not in WAIT_STATE_MAP or w.get("gpu_n") is None) for w in rows):
        return rows
    out = []
    for w in rows:
        if not isinstance(w, dict):
            out.append(w)
            continue
        nw = dict(w)
        if nw.get("state") not in WAIT_STATE_MAP:
            nw["state"] = wait_state(nw)
        if nw.get("gpu_n") is None:
            gn = waiting_gpu_n(nw)
            if gn is not None:
                nw["gpu_n"] = gn
        out.append(nw)
    return out


def _normalize_run_rows(rows: list[Any]) -> list[Any]:
    """按唯一实现 users.norm_job_hold 补齐离线快照中 running / external 的布尔 hold 字段，不原地修改输入。"""
    out = None
    for i, j in enumerate(rows):
        if not isinstance(j, dict):
            continue
        nj = U.norm_job_hold(j)
        if nj is not j:
            if out is None:
                out = list(rows)
            out[i] = nj
    return out if out is not None else rows


def _normalize_overview_waiting(data: dict) -> dict:
    """确保渲染给 overview.html 的数据（含离线旧快照导出）里所有 waiting / pool.queue.items 与 running / external 均已经唯一实现规范化。"""
    if not isinstance(data, dict):
        return data
    changed = False
    out = data
    hosts = data.get("hosts")
    if isinstance(hosts, list):
        nhosts = None
        for i, h in enumerate(hosts):
            st = h.get("status") if isinstance(h, dict) else None
            if not isinstance(st, dict):
                continue
            nst = None
            ws = st.get("waiting")
            if isinstance(ws, list):
                nws = _normalize_waiting_rows(ws)
                if nws is not ws:
                    nst = {**st, "waiting": nws}
            for rk in ("running", "external"):
                rs = st.get(rk)
                if isinstance(rs, list):
                    nrs = _normalize_run_rows(rs)
                    if nrs is not rs:
                        nst = {**(nst or st), rk: nrs}
            if nst is not None:
                if nhosts is None:
                    nhosts = list(hosts)
                nhosts[i] = {**h, "status": nst}
        if nhosts is not None:
            out = {**out, "hosts": nhosts}
            changed = True
    pool_d = data.get("pool")
    if isinstance(pool_d, dict) and isinstance(pool_d.get("pools"), list):
        npools = None
        for i, p in enumerate(pool_d["pools"]):
            q = p.get("queue") if isinstance(p, dict) else None
            items = q.get("items") if isinstance(q, dict) else None
            if isinstance(items, list):
                nitems = _normalize_waiting_rows(items)
                if nitems is not items:
                    if npools is None:
                        npools = list(pool_d["pools"])
                    npools[i] = {**p, "queue": {**cast(dict, q), "items": nitems}}
        if npools is not None:
            out = {**(out if changed else data), "pool": {**pool_d, "pools": npools}}
    return out


def render_page(tpl: str, data: dict, title: str | None = None, asset_prefix: str | None = None, *, lang: str = "zh-CN") -> str:
    """把模板（page.html / overview.html / login.html）渲染成静态页：
    - asset_prefix 为 None（默认，file:// 离线导出与预览）：单文件内联所有脚本与样式；
    - asset_prefix 非空（HTTP 服务模式，如 'assets/' 或 '../../assets/'，#460、#519）：拆出带内容哈希的静态 JS/CSS，内联紧凑 JSON DATA、ME 和词典地址表。"""
    if tpl == "overview.html" and isinstance(data, dict):
        data = _normalize_overview_waiting(data)
        if asset_prefix is None:
            data = DK.attach_offline_storage(data, now=data.get("generated"))
    dump = json.dumps(data, ensure_ascii=False, separators=(",", ":")) if asset_prefix is not None else json.dumps(data, ensure_ascii=False)
    return render_page_raw(tpl, dump, title=title, asset_prefix=asset_prefix, lang=lang)


def write_page(tpl: str, data: dict, f: Path, title: str | None = None) -> Path:
    """render_page 渲染、原子写入 f（state.write_atomic）。"""
    write_atomic(f, render_page(tpl, data, title))
    return f


def render(snap: dict, out_dir: Path) -> Path:
    return write_page("page.html", snap, out_dir / "index.html", snap["title"])


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _project_hash(data: object) -> str:
    return PJ.ver_of(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _project_parts(snap: dict) -> dict[str, dict]:
    """每个字段只进入一个分区。新增展示字段默认归摘要，公告和权限在合成总版本时加入。"""
    parts: dict[str, dict] = {"jobs": {}, "timeline": {}, "resources": {}, "summary": {}}
    for key, value in snap.items():
        if key in ("generated", "content_rev", "revisions", "announcements", "announcements_all", "owner", "can_manage", "readonly"):
            continue
        # 连续采集区间的右端点及从未跑过任务时的空闲起点都随心跳前进。
        if key == "spans" and value:
            value = [*value[:-1], value[-1][:1]]
        elif key == "no_work_since" and value and snap.get("spans") and round(value) == snap["spans"][-1][1]:
            value = True
        if key in ("jobs", "lanes", "groups"):
            parts["jobs"][key] = value
        elif key in ("history", "history_step", "util_hourly", "cpu_hourly"):
            parts["resources"][key] = value
        elif key in ("attempts", "markers", "spans", "events"):
            parts["timeline"][key] = value
        else:
            parts["summary"][key] = value
    return parts


def project_revisions(snap: dict, *, base: dict | None = None, scope: tuple = ()) -> None:
    """为待发布快照或独立的查看者投影写版本。只重算内容变化的分区，任务大列表只哈希一次。"""
    parts = _project_parts(snap)
    previous = _project_parts(base) if base else {}
    old = (base or {}).get("revisions") or {}

    def section(name: str, jobs: str | None = None) -> str:
        if (isinstance(old, dict) and isinstance(old.get(name), str) and
                (jobs is None or jobs == old.get("jobs")) and parts[name] == previous.get(name)):
            return old[name]
        return _project_hash((jobs, parts[name]))

    jobs = section("jobs")
    rev = {"jobs": jobs, "summary": section("summary", jobs), "timeline": section("timeline", jobs),
           "resources": section("resources")}
    snap["revisions"] = rev
    snap["content_rev"] = _project_hash((rev, scope, snap.get("announcements"), snap.get("announcements_all")))


class _IdleStamp(NamedTuple):
    inputs: tuple
    state_sig: tuple
    snap_sig: tuple
    cleared: dict[str, float]
    rev: str


# 仅缓存签名与清理水位，不持有大快照、任务、用户数据或原始探针。
_IDLE: OrderedDict[Path, _IdleStamp] = OrderedDict()
_IDLE_LOCK = threading.Lock()


def _idle_probe_sig(h: dict, p: dict, threshold: float) -> str:
    """空闲期只合并连续资源读数。进程、清单、检查、设备身份、容量与逐卡活跃跃迁仍逐轮比较。"""
    sample = dict(p)
    sample.pop("loadavg", None)
    sample["cgroup"] = {k: v for k, v in (p.get("cgroup") or {}).items()
                        if k not in ("cpu_usage_ns", "mem_used", "mem_rss")}
    cards = p.get("gpu") or []
    sample["gpu"] = [{k: v for k, v in g.items() if k not in ("temp", "power", "util")} for g in cards]
    sample["active"] = _hist_gpu_active_mask({"ok": True, "util": [g.get("util") for g in cards]}, threshold)
    # 同盘其他项目持续写入也会引起余量波动。挂载消失、容量变化和越线仍破短路。
    if h.get("mounts"):
        alerts: list[dict] = []
        _probe_mounts(h, host_caps(h), p, {"ok": True}, {}, alerts)
        sample["mounts"] = {path: d["total"] for path, d in (p.get("mounts") or {}).items()}
        sample["mount_alerts"] = [a["key"] for a in alerts]
    return cast(str, probe_hashes(sample)[0])


def _idle_storage(st: dict) -> dict:
    """全盘扫描时刻、余量与预计用尽时间独立于项目变动，告警由 _storage 按本轮值判定。"""
    return {k: v for k, v in st.items() if k not in ("at", "free", "eta", "eta7")}


def _cache_idle(out: Path, stamp: _IdleStamp) -> None:
    with _IDLE_LOCK:
        _IDLE[out] = stamp
        _IDLE.move_to_end(out)
        if len(_IDLE) > 128:
            _IDLE.popitem(last=False)


def _idle_inputs(cfg: dict, probes: dict, glob: dict, out: Path, t: float) -> tuple | None:
    """核对本项目的现场输入。运行态、待结算、失联或读不全时一律走完整构建。"""
    from . import colabpool as CLP
    from . import waits as WT
    from .overview import status_active_projects

    pid = cfg["id"]
    hosts = {h["id"]: h for h in cfg["hosts"]}
    workers = []
    for e in glob.get("hosts") or ():
        st = e.get("status") or {}
        if _worker_has_work(pid, st) or pid in status_active_projects(st):
            return None
        if e.get("id") in hosts:
            summary: dict = {"ok": True}
            _attach_worker_summary(hosts[e["id"]], summary, {e["id"]: e})
            summary.pop("age", None)
            workers.append((e["id"], summary, _host_gen_bounds(e, None), e.get("error"), e.get("lan_off"),
                            e.get("borrow"), e.get("lease_end"), AG._status_running_sig(st), AG._status_queues_sig(st),
                            st.get("overrides"), st.get("gpu_procs"), st.get("external"), (st.get("throttle") or {}).get("alert"),
                            _hist_gpu_active_mask({"ok": True, "busy": [b.get("m10") for b in e.get("busy") or ()]}, cfg["alerts"]["gpu_idle_util"]),
                            (st.get("info") or {}).get("rootfs"), (st.get("room") or {}).get("unacct")))
    if any(pid in w["projects"] for w in crash_wakes(glob.get("hosts", []), t)):
        return None
    samples = {}
    for hid, (p, err) in probes.items():
        if hosts[hid].get("pool") or hosts[hid].get("returned"):
            continue
        if err or not p or p.get("errors") or not isinstance(p.get("queues"), dict):
            return None
        if any(q.get("current") or q.get("lock_alive") or q.get("jobs_err") or q.get("failures")
               or any(k.endswith((".failed", ".verify")) for k in q.get("marks") or ()) for q in p["queues"].values()):
            return None
        samples[hid] = _idle_probe_sig(hosts[hid], p, cfg["alerts"]["gpu_idle_util"])
    for q in cfg["queues"]:
        src = q["read_via"] or q["host"]
        if src not in samples:
            return None
        found = probes[src][0]["queues"]
        if not q["discover"] and q["id"] not in found:
            return None
        if q.get("reg") or q["discover"]:
            rows = (v for k, v in found.items() if k.startswith(q["id"] + ":")) if q["discover"] else (found[q["id"]],)
            if any(t - _last_act(q, raw) <= q["hide_done_hours"] * 3600 and not raw.get("sleeping") for raw in rows):
                return None
    sf = WT.state_file(out)
    st_wait = {}
    if file_sig(sf):
        st_wait = cached_json(sf)
        if st_wait is None or any(st_wait.get(k) for k in ("failure_pending", "failure_verify", "pending_no_work")):
            return None
        # push_owner 在发布后补记空首轮。只从缓存的顶层副本去掉基线，保留实际回执和等待状态。
        st_wait.pop("push_initialized", None)
        if st_wait.get("escalated_pushed") == {}:
            st_wait.pop("escalated_pushed")
    if CLP.unfinished_block_reason(pid) or DB.has_unsettled_usage(pid) or FO.busy_ops():
        return None
    files = [hosts_file(), PJ.cfg_file(pid), PJ.root() / pid / "meta.json", fleet_state_file("boot.json")]
    files.extend(Path(g["done_when"]["file"]) for g in cfg["groups"] if g.get("done_when"))
    return (PJ.ver_of(repr((cfg, samples, workers))), effective_project_color(cfg, glob.get("colors")),
            tuple(file_sig(path) for path in files), U.perm_sig(), DK.owners_sig(), st_wait,
            DB.colab_queue_sig(), DB.project_events_sig(pid, list(hosts)), DB.usage_rev())


def _reuse_idle(old: _IdleStamp, cfg: dict, out: Path, glob: dict, t: float, interval: float) -> dict | None:
    path = out / "snapshot.json"
    if file_sig(path) != old.snap_sig:
        return None
    snap = cached_json(path)
    if not snap or snap.get("content_rev") != old.rev or not all(
        (snap.get("revisions") or {}).get(k) for k in ("summary", "jobs", "timeline", "resources")
    ):
        return None
    # 为下一轮留足一个间隔。命令行直接读磁盘 generated，不能只给看板线程续期。
    age = t - snap["generated"]
    limit = min(300, snap["thresholds"]["stale_s"] - STALE_PAD_S, PJ.FRESH_S - STALE_PAD_S)
    if age < 0 or age + interval > limit:
        return None
    check: dict = {"alerts": [], "no_work_since": snap["no_work_since"]}
    _storage(cfg, check, glob, t)
    if check["alerts"] or _idle_storage(check["storage"]) != _idle_storage(snap["storage"]):
        return None
    sd = out / ".labmon"
    with _project_state_lock(sd):
        if file_sig(sd / "state.json") != old.state_sig or file_sig(path) != old.snap_sig:
            return None
    return snap


def _remember_idle(out: Path, snap: dict, inputs: tuple | None, disk: _RoundState, sig: tuple | None, cleared: dict) -> None:
    if inputs is None or not disk.saved or not sig or not snap.get("no_work_since") or not snap.get("content_rev"):
        return
    if (snap["alerts"] or snap["gpu_mine"] or any(j["status"] != "done" for j in snap["jobs"])
            or any(ln.get("unfinished") or ln.get("missing") or ln.get("stale") for ln in snap["lanes"])):
        return
    _cache_idle(out, _IdleStamp(inputs, disk.saved, sig, cleared, snap["content_rev"]))


def collect(cfg: dict, out_dir: Path | None = None, use_ssh: bool = True, *, write_html: bool = True,
            force: bool = False, interval: float | None = None, stopped: Callable[[], bool] | None = None) -> dict:
    """采一次、写快照与页面。out_dir 缺省是看板上这个项目的输出目录（projects.out_dir，看板服务与 labmon collect 写同一处）。
    write_html=False 由看板后台导出页面，稳态空闲项目可复用上次发布。force 用于唤醒轮，interval 为线程实际间隔。
    备用时（服务租约在别的看板服务手里，#163）报 ConfigError：看板线程与 labmon collect 都经这里。"""
    LS.need("采集")
    out_dir = Path(out_dir or PJ.out_dir(cfg["id"])).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    from . import waits as WT
    glob_snap = snapshot()                             # 工作台上一轮的全局快照：本项目的登记（车道按它）、借来的主机、同机别的项目
    now = util.now()
    ephs = EP.project_hosts(cfg["id"], now, hide_s=cfg["hide_done_hours"] * 3600)
    # 在线临时 Agent 主机（C4 统一 worker）须在 lanes_cfg 之前进入 cfg["hosts"]，
    # 否则 with_queues 认不出该主机（临时主机不进 hosts.toml）会把 glob_snap["regs"] 里该机登记的真实 gpu_queue 车道滤掉（#786）
    if ephs:
        pre_hs = list(cfg["hosts"])
        pre_seen = {h["id"] for h in pre_hs}
        for rec in ephs:
            if not (EP._is_agent_rec(rec) and rec.get("state") == "online"):
                continue
            hid = rec["host_id"]
            eph_cfg = cast("_AgentHost", EP._agent_host_cfg(rec))
            eph_cfg.update({
                "grace_until": rec.get("grace_until"),
                "phase": EP.effective_phase(rec.get("phase"), online=True, grace_until=rec.get("grace_until")),
                "handover_until": rec.get("handover_until"),
                "want_stop": bool(rec.get("want_stop")),
            })
            if hid in pre_seen:
                pre_hs = [({**x, **eph_cfg} if x["id"] == hid else x) for x in pre_hs]
            else:
                pre_hs.append(eph_cfg)
                pre_seen.add(hid)
        cfg = dict(cfg, hosts=pre_hs)
    cfg = lanes_cfg(cfg, glob_snap, out_dir / ".labmon", now)
    if ephs:
        ehs = list(cfg["hosts"])
        eqs = list(cfg["queues"])
        seen_h = {h["id"] for h in ehs}
        for rec in ephs:
            hid = rec["host_id"]
            is_ag_online = EP._is_agent_rec(rec) and rec.get("state") == "online"
            if hid in seen_h:
                if is_ag_online:
                    # lanes_cfg 可能已按 glob_snap["regs"] 补了骨架主机条目：就地补全临时 Agent 配置字段，确保 host_caps 与探针正确
                    eph_cfg = EP._agent_host_cfg(rec)
                    eph_cfg.update({
                        "grace_until": rec.get("grace_until"),
                        "phase": EP.effective_phase(rec.get("phase"), online=True, grace_until=rec.get("grace_until")),
                        "handover_until": rec.get("handover_until"),
                        "want_stop": bool(rec.get("want_stop")),
                    })
                    ehs = [({**x, **eph_cfg} if x["id"] == hid else x) for x in ehs]
                else:
                    # 临时实例已结束但 lanes_cfg 曾从旧快照补了骨架项与旧 queue 队列：
                    # 统一降级为已结束临时主机并替换其旧非 ephemeral 队列，防止误走 SSH 或丢失结束/失联摘要（#739）
                    ehs = [({**x, "label": rec.get("label") or hid, "ephemeral": True, "ssh": None, "returned": None,
                             "transport": None, "mode": None, "worker_home": ""} if x["id"] == hid else x) for x in ehs]
                    eqs = [q for q in eqs if not (q.get("host") == hid and q.get("type") != "ephemeral")]
                    if not any(q.get("id") == f"ephemeral:{hid}" for q in eqs):
                        eqs.append({"id": f"ephemeral:{hid}", "host": hid, "root": f"ephemeral/{hid}", "jobs": EP.EPHEMERAL_QUEUE,
                                    "type": "ephemeral", "discover": False, "reg": True, "reg_live": True,
                                    "hide_done_hours": cfg["hide_done_hours"], "read_via": None, "label": ""})
                continue
            seen_h.add(hid)
            if is_ag_online:
                eph_cfg = cast("_AgentHost", EP._agent_host_cfg(rec))
                eph_cfg.update({
                    "grace_until": rec.get("grace_until"),
                    "phase": EP.effective_phase(rec.get("phase"), online=True, grace_until=rec.get("grace_until")),
                    "handover_until": rec.get("handover_until"),
                    "want_stop": bool(rec.get("want_stop")),
                })
                ehs.append(eph_cfg)
            else:
                push_h: dict[str, Any] = {
                    "id": hid, "label": rec.get("label") or hid, "ephemeral": True, "ssh": None, "returned": None,
                    "mounts": [], "checks": [], "shared": [], "worker_home": "",
                }
                if rec.get("colab_pool"):
                    push_h["colab_pool"] = rec["colab_pool"]
                ehs.append(push_h)
                eqs.append({"id": f"ephemeral:{hid}", "host": hid, "root": f"ephemeral/{hid}", "jobs": EP.EPHEMERAL_QUEUE,
                            "type": "ephemeral", "discover": False, "reg": True, "reg_live": True,
                            "hide_done_hours": cfg["hide_done_hours"], "read_via": None, "label": ""})
        cfg = dict(cfg, hosts=ehs, queues=eqs)
    sd = out_dir / ".labmon"
    sd.mkdir(parents=True, exist_ok=True)
    if not write_html:
        cfg = dict(cfg, _check_idle=True)
    disk = _RoundState(sd)
    with _IDLE_LOCK:
        old = _IDLE.pop(out_dir, None)
    with _project_state_lock(sd):
        if old and old.state_sig == file_sig(disk.path):
            start_cleared = old.cleared
        else:
            old = None
            start_cleared = _cleared_map(disk.read_locked())
    caps_by_id = {h["id"]: host_caps(h) for h in cfg["hosts"]}
    live = {h["id"]: h for h in cfg["hosts"] if not h["returned"] and not h.get("pool") and caps_by_id[h["id"]].link == "ssh"}     # 算力池、临时主机与 Agent 主机都不走 SSH 探测
    if live and not write_html and not force:
        epoch = (file_sig(hosts_file()), file_sig(fleet_state_file("boot.json")))
        entries = {e["id"]: e for e in glob_snap.get("hosts", ())}
        live = {k: dict(h, _sample_stop=stopped, _sample_epoch=(epoch, start_cleared.get(k), _host_gen_bounds(entries.get(k), None))) for k, h in live.items()}
    lan, probes = L.gather(live, lambda h: run_probe(cfg, h) if (use_ssh or not h["ssh"]) else (None, "未连接（--no-ssh）"),
                           lambda k: use_ssh and LK.needs_lan(live[k])) if live else ({"ok": True, "since": None}, {})     # 本机不在内网：不连，也不算探针失败
    active_agent_hids: set[str] = set()
    verify = None
    for h in cfg["hosts"]:
        if not h["returned"] and not h.get("pool") and caps_by_id[h["id"]].link == "agent":
            active_agent_hids.add(h["id"])
            if verify is None:
                verify = bool((cached_json(WT.state_file(out_dir), {}) or {}).get("failure_verify"))
            probes[h["id"]] = AG.probe_for_project(cfg, h, now, verify_failures=True) if verify else AG.probe_for_project(cfg, h, now)
    AG.unregister_project(str(cfg["id"]), keep_hids=active_agent_hids)
    probes.update({h["id"]: (None, "已归还") for h in cfg["hosts"] if h["returned"]})     # 不再连接
    probes.update({h["id"]: (None, POOL_LABEL) for h in cfg["hosts"] if h.get("pool")})
    probes.update({h["id"]: EP.as_probe(h["id"], now) for h in cfg["hosts"] if caps_by_id[h["id"]].link == "push"})
    t = util.now()
    inputs = None
    if not write_html and lan["ok"] and not ephs:
        inputs = _idle_inputs(cfg, probes, glob_snap, out_dir, t)
        if old and not force and inputs == old.inputs:
            reused = _reuse_idle(old, cfg, out_dir, glob_snap, t, interval or cfg["interval"])
            if reused is not None:
                _cache_idle(out_dir, old)
                return reused
    snap = build(cfg, probes, out_dir, lan, glob_snap, t=t, ephs=ephs, start_cleared=start_cleared, disk=disk)
    if not lan["ok"]:                                  # 数据是离开内网前的：仅过滤依赖内网旧探针的告警，保留出站 Agent 与推模式临时主机的新鲜告警（#213、#402、#715）
        remote_ids = {hid for hid, c in caps_by_id.items() if c.link in ("agent", "push")}
        ssh_ids = {hid for hid, c in caps_by_id.items() if c.link == "ssh"}
        push_online_hosts = {h["id"] for h in snap["hosts"] if h["id"] in remote_ids and h.get("ok")}
        lane_host = {ln["id"]: ln.get("host") for ln in snap["lanes"]}
        push_online_jobs = {j["id"] for j in snap["jobs"] if lane_host.get(j.get("lane")) in push_online_hosts}

        def _keep_offline(a: dict) -> bool:
            parts = a["key"].split(":")
            kind = parts[0]
            if kind in ("log_silent", "noprogress"):
                return len(parts) > 1 and parts[1] in push_online_jobs
            if kind == "gpu_idle":
                return len(parts) > 1 and parts[1] in push_online_hosts
            if kind == "host_down":
                return not (is_host_link_down(a) and len(parts) > 1 and parts[1] in ssh_ids)
            return True

        snap["alerts"] = [a for a in snap["alerts"] if _keep_offline(a)]
    project_revisions(snap)
    sig = WT.publish_snapshot(out_dir, snap)
    _remember_idle(out_dir, snap, inputs, disk, sig, start_cleared)
    if write_html:
        render(snap, out_dir)
    return snap
