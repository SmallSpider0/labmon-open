"""组内服务器：组里别人在用的服务器。平时只读探测（不进调度、不起 worker），看实际利用率，供分配参考；
在上面动手的只有两件：保活守护（fleet_guard.sh，登记记在容器的 /tmp/labmon-guard.state）开、停、重开看板登记的保活，
用户自行开启的保活持续空转、且配置的保活脚本能核实唯一进程组时停掉它换成看板保活（#10）；
以及用户说好后借来用（borrow.py：拉起 worker、临时指令写在共享盘的 worker 目录，还时清掉）。

主机清单（~/.config/labmon/hosts.toml）的 [fleet] 段：

    [fleet]
    interval = 600                  # 每台多久探一次（秒）。看板每分钟最多连一台，轮流来
    lease_days = 7                  # 平台作业每期天数：从容器启动时间算到期，到期前 24、6 小时提醒（相近到期的合成一条）
    private_pools = ["pool-private"]   # 组里专用的资源池
    private_max = 4                 # 专用池上限（按 GPU 卡数核算，单卡机等同台数）
    public_max = 2                  # 公用池全组最多占几张 GPU 卡（多开会被警告甚至强制关机）
    keepalive = ["keep_alive"]      # GPU 进程自己的命令行含这些字样就算保活（只看它自己，不看父进程：有人用 keepalive_guard.sh 包着真实验）
    keepalive_cmd = "KA_CALLER=labmon-fleet bash /root/data1/alice/keepalive-demo/bin/ka.sh"   # 开、停保活的命令（后接 start / stop / running）
    guard_idle_min = 60             # 保活守护：GPU 连着空闲（没有实验也没有保活）这么久就开保活，免得服务器被平台收回
    guard_watch_min = 5             # 开了保活后在服务器上盯这么久：有实验上来 20 秒内让出；之后靠探测发现、再停掉
    share = {vram = 0.3, util = 30, cpu = 0.3, mem = 0.3}   # 除保活外的实际占用都低于这些：算“可共享”（还能给别人并行用）

    [[fleet.servers]]               # 每台一条；id 跟着这台走（续租、换人都不变），holder 是现在的使用人
    id = "29-15158"
    holder = "CAROL"
    # job = "CAROL-2"                 # 平台作业名，缺省同 holder（看板换人时同名作业已在跑才加后缀并写这一行）
    ssh = "root@198.51.100.29"
    port = 15158
    pool = "pool-private"
    # guard = true                  # 保活守护开不开；不写的公用池开、专用池关（页面上「保活守护」里改）

    [[fleet.rules]]                 # 只写例外（可以一条都没有）：正则匹配 GPU 进程与各级父进程的命令行、工作目录
    match = "/root/demo_eval/"
    kind = "job"                    # job：给它起个好认的名字；keepalive：把它认作保活
    label = "demo_eval 评测"

归类：GPU 进程自己的命令行含 keepalive 里的字样就是保活，其余一律算实验（有人在用），名字取命令简称；规则只管例外。
页面上可以把一组负载点成“这是保活”，它的脚本就加进 keepalive。每组实验按路径归人（disk.whose，与「共享盘」同一张归属表），
对不上的算这台的使用人。使用记录把容器里找不到的进程和已确认的外部占卡计为“未识别”。

借用（borrow.py）：说好后把一台借来给自己的项目跑，块里写 borrow_since 等；借用中它也是调度主机，照样探测，保活守护不管它。

保活守护（guard_state、guard_act）：开了守护的服务器，GPU 连着空闲满 guard_idle_min 分钟，探完就开保活（ka_start，经 fleet_guard.sh：
开前当场再查一遍，开了以后在服务器上盯 guard_watch_min 分钟，有实验上来就让出）；盯的时间过了，探测发现 labmon 开的保活旁边又有了
别的负载，就停掉它（ka_stop）。看板登记的保活持续空转就重开（身份只比登记时记下的进程出生时钟）；发现自行开启的保活持续空转时，
只有配置脚本能明确核实归属才接管。重开时停了旧的、新的没开成（gap），下次探测直接再开一次。看板上手动「开保活」与续租后开保活也走 ka_start。

主机清单里写了 platform_job 的自用主机（worker 在管的）也列进来，状态取 worker 的 GPU 进程归属，算配额、不另外探；
使用记录（hours）每轮采集按 worker 状态记一次，口径与探针相同（from_worker）。

每台每次一条 ssh（复用连接，accept-new 记在状态目录的 known_hosts）跑 fleet_probe.sh：GPU 各卡与 5 秒利用率、
GPU 进程（宿主机 PID 经 /proc/<pid>/sched 对回容器 PID）与其父进程链、工作目录、容器的内存与 CPU。
状态目录 overview/fleet/：
    state.json         各台：上次探测、连通、容器启动时间、已发的租期提醒、当前小时的累计、最近一次的样本
    series/<id>.jsonl  每次探测一行（留 7 天；借用中的带 bw，算给对方的预留时不取）；自用主机每 interval 一行（record_mine）
    hours/<id>.jsonl   每小时一行（留 1 年）：各状态次数、可共享次数、实际用量之和、当时的使用人；借用中的那部分另记在 bw[借的人]
                       （同样的计数，算进行的总数）。自用主机也有一份（record_mine，样本取 worker 状态：from_worker）
    mine.json          自用主机当前小时的累计与上次写 series 的时刻（与 state.json 分开：_tick 会删掉不在 [[fleet.servers]] 里的键）
掉线、恢复、换容器（续租或重启）、新出现的未识别进程、租期提醒、保活守护开保活与让出记进看板的记录（records.log_events）。
掉线、换容器、租期提醒的判定与看板主机共用（health.link_step、container_step、lease_due）。
    known_hosts        这些服务器的 ssh 主机密钥（续租、开机换了容器后删掉旧的）
这里只管探测、归类、保活守护与状态文件；给页面算的数据在 fleetview.py，平台操作在 fleetops.py，自用主机当成一台在 fleetboot.mine。
"""
from __future__ import annotations
from typing import TYPE_CHECKING, Any, Callable, Container, Iterable, Mapping, Protocol, TypeGuard, TypeVar, cast

from .i18n import notice
from .worker.osutil import file_lock
import hashlib
import math
import os
import re
import shlex
import subprocess
import threading
import time
from functools import partial
from pathlib import Path

from . import lan as L
from . import lease as LS
from .config import GIB, LEGACY_POOL_KEYS, POOL, ConfigError, _read_toml, all_hosts, check_fleet_manage, check_legacy_pool, fmt_time, guest_host, host_defaults, hosts_file, is_pool_id, is_promoted_fleet, is_shared_host, member_manage_state, parse_time, set_fleet_keys  # noqa: F401
from .health import down_notice, lease_notice, lease_severity, up_notice, container_step, lease_due, link_quiet, link_step
from .health import lease_end as _lease_end
from .records import log_events
from .state import append_row, load_json, load_json_strict, save_json, snapshot, state_dir as _state_dir
from .worker.amd import has_rocm
from .worker.measure import UNACCT_FIELDS, unacct_vram
from .worker.plan_view import row_key
from .worker.pure import UNSPLIT_VRAM, _fin, admission_info, fair_person, fair_ranks, is_hold, mem_unevictable, person_use, proc_tree, script_arg, wait_state, waiting_gpu_n
from .worker.sched import contended_from

if TYPE_CHECKING:
    from .health import LinkState

    _T = TypeVar("_T")

    class SSH(Protocol):
        def __call__(self, s: dict, remote: str, /, *, input: str | None = None,
                     timeout: int = 60) -> tuple[int, str, str]: ...

    class _Fetch(Protocol):
        def __call__(self, s: dict, scan: float | None = None, /) -> tuple[str | None, str | None]: ...

HERE = Path(__file__).resolve().parent
PROBE = HERE / "fleet_probe.sh"
GUARD = HERE / "fleet_guard.sh"
GUARD_RETRY_S = 1800            # 保活守护没开成或尝试过重开：隔这么久再试
GUARD_ZERO_S = 600              # 至少两次有效探测、跨这么久一直无 GPU 活动才重开
DEFAULT_LEASE_DAYS = 7          # 平台作业默认每期天数（[fleet] 未显式配置时的唯一默认值）
TICK = 60                       # 看板每轮间隔；连不上的服务器隔这么久再试一次（掉线判定与看板主机同一规则：health.link_step）
MERGE_S = 2 * 3600              # 租期提醒：相差这么久以内到期的合成一条
LEASE_BOOT_TOL_S = 600          # boot.json created 比现有容器启动时间晚超此阈值（秒）才视为新一期作业，防同容器时钟偏差抖动
SERIES_KEEP = 7 * 86400
HOURS_KEEP = 366 * 86400
# 本地盘开机以来的新写入（续租、关机、换人会清空，#149）：组内服务器、自用主机与借来的同一个口径（local_writes）
LOCAL_ACK = 1.0                 # GiB：labmon 之外的新写入（加容器私有的 /dev/shm）到这么多，续租、关机、换人要勾「已确认」（fleetops._risk）
WROTE_DRIFT = 64 * 2 ** 20      # 字节：组内服务器根盘已用比上次扫路径时变了这么多才再扫（同 worker 的 LOCAL_DRIFT）
SCAN_S = 60                     # 探针扫路径最多跑这么久，超时这次算没扫完
SCAN_GAP = 3600                 # 两次扫路径至少隔这么久；没扫完的间隔翻倍，最长一天
SCAN_TOP = 8                    # 存下的目录取前这么多个，其余合成一项（同 worker 的 LOCAL_TOP）
STATES = ("job", "unknown", "keepalive", "idle", "down")     # 同一小时里取占多数的；一样多时按这个顺序
NAMES: dict[str | None, str] = {"job": "实验", "unknown": "未识别", "keepalive": "只有保活", "idle": "空闲", "down": "掉线"}
SHELLS = {"sh", "bash", "zsh", "dash", "fish", "tmux", "screen", "nohup", "setsid", "timeout", "sudo", "su", "login",
          "sshd:", "sshd", "sleep", "tini", "dumb-init", "env", "stdbuf", "nice", "ionice", "xargs", "parallel"}


def state_dir() -> Path:
    return _state_dir() / "fleet"


def state_file(name: str) -> Path:
    """组内服务器状态目录里的文件：boot.json（开机参数）、op.json（当前操作）、people.json、pools.json 等。"""
    return state_dir() / name


_EDIT_LOCK = threading.Lock()


def edit_state(name: str, fn: Callable[[dict[str, Any]], _T], *, strict: bool = False) -> _T:
    """读改写状态目录里的一个 JSON 文件（op.json、boot.json、people.json、grab.json 等；平台操作线程、HTTP 线程都会改）：
    fn(字典) 原地改，返回值原样返回。进程内用 _EDIT_LOCK，本机命令行登记人员与看板并行时也用文件锁。
    strict=True 时文件损坏抛出 ValueError，绝不静默覆盖为空字典。"""
    path = state_file(name)
    with _EDIT_LOCK:
        with file_lock(path.with_suffix(".lock")):
            d = load_json_strict(path, {}) if strict else load_json(path, {})
            out = fn(d)
            save_json(path, d)
            return out


# ---------- 配置 ----------
def conf(path: Path | None = None) -> dict | None:
    """读主机清单的 [fleet]；没有就返回 None。"""
    hf = path or hosts_file()
    if not hf.exists():
        return None
    d = _read_toml(hf)
    f = d.get("fleet")
    if not f:
        return None
    c = {"interval": 600, "lease_days": DEFAULT_LEASE_DAYS, "private_pools": [], "private_max": None, "public_max": None,
         "keepalive": ["keep_alive"], "keepalive_cmd": None, "guard_idle_min": 60, "guard_watch_min": 5,
         "auto_relogin": True, "auto_relogin_lead_h": 12, "auto_relogin_cool_min": 30,
         "pool_auto_renew": True,
         "auto_renew": False, "auto_renew_h": 24, "auto_renew_drain_h": 2,
         "force_warn_min": 60, "grace_stop_min": 40, "force_renew_min": 30,
         "auto_renew_ignore_mine_lw": False,
         "auto_recover": False, "auto_recover_min": 3, "auto_recover_cool_min": 30,
         **{k: v for k, v in f.items() if k not in ("servers", "rules", "share")}}
    for bk in ("auto_relogin", "pool_auto_renew", "auto_renew", "auto_renew_ignore_mine_lw", "auto_recover"):
        if not isinstance(c[bk], bool):
            raise ConfigError(f"{hf} 的 [fleet] {bk} 要是 true 或 false")
    for k, lo, hi, label in (("auto_relogin_lead_h", 1, 24, "临期自动续登提前量（小时）"),
                             ("auto_relogin_cool_min", 5, 240, "异地互踢续登冷却（分钟）"),
                             ("auto_renew_h", 0, 168, "温和自动续租窗口（小时）"),
                             ("auto_renew_drain_h", 0.25, 24, "硬排空提前量（小时）"),
                             ("force_warn_min", 0, 1440, "临期强续预警（分钟）"),
                             ("grace_stop_min", 0, 1440, "强续前优雅停（分钟）"),
                             ("force_renew_min", 0, 1440, "临期强续门槛（分钟）"),
                             ("auto_recover_min", 1, 60, "自动拉起连续失联门槛（分钟）"),
                             ("auto_recover_cool_min", 5, 240, "自动拉起核对冷却（分钟）")):
        v = c[k]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
            raise ConfigError(f"{hf} 的 [fleet] {k}（{label}）要在 {lo}–{hi} 之间")
    if c["force_warn_min"] < c["force_renew_min"]:
        raise ConfigError(f"{hf} 的 [fleet] force_warn_min（{c['force_warn_min']}）不能小于 force_renew_min（{c['force_renew_min']}）")
    if c["auto_renew_h"] > 0 and c["auto_renew_drain_h"] > c["auto_renew_h"]:
        if "auto_renew_drain_h" not in f:
            c["auto_renew_drain_h"] = max(0.25, c["auto_renew_h"])
        else:
            raise ConfigError(
                f"{hf} 的 [fleet] auto_renew_drain_h（{c['auto_renew_drain_h']}）不能大于 auto_renew_h（{c['auto_renew_h']}）"
            )
    win_min = c["auto_renew_h"] * 60
    if "grace_stop_min" not in f:
        fw, fr = c["force_warn_min"], c["force_renew_min"]
        if fw == 0 or win_min == 0:
            c["grace_stop_min"] = 0
        else:
            cap = min(fw, win_min)
            if c["grace_stop_min"] > cap or c["grace_stop_min"] < fr:
                c["grace_stop_min"] = cap if cap >= fr else 0
    elif c["grace_stop_min"] > 0:
        if c["grace_stop_min"] < c["force_renew_min"]:
            raise ConfigError(f"{hf} 的 [fleet] grace_stop_min（{c['grace_stop_min']}）不能小于 force_renew_min（{c['force_renew_min']}）")
        if c["force_warn_min"] > 0 and c["grace_stop_min"] > c["force_warn_min"]:
            raise ConfigError(f"{hf} 的 [fleet] grace_stop_min（{c['grace_stop_min']}）不能大于 force_warn_min（{c['force_warn_min']}）")
        if c["grace_stop_min"] > win_min:
            raise ConfigError(
                f"{hf} 的 [fleet] grace_stop_min（{c['grace_stop_min']}）不能大于温和自动续租窗口（{c['auto_renew_h']} 小时 = {win_min:g} 分钟）"
            )
    c["share"] = {"vram": 0.3, "util": 30, "cpu": 0.3, "mem": 0.3, **(f.get("share") or {})}
    c["servers"] = []
    for s in f.get("servers", []):
        miss = [k for k in ("id", "holder", "ssh", "port", "pool") if not s.get(k)]
        if miss:
            raise ConfigError(f"{hf} 的 [[fleet.servers]] 缺 {'、'.join(miss)}：{s}")
        s = {**s, "id": str(s["id"]), "holder": str(s["holder"])}
        if is_shared_host(s["id"]):
            raise ConfigError(f"{hf} 的 [[fleet.servers]] 不能叫 {s['id']}：它是共享清单入口（算力池或域）的保留 id")
        _legacy_pool_check(hf, s)
        s["job"] = str(s.get("job") or s["holder"])          # 平台作业名：缺省就是名字，同名作业已在跑时加了后缀
        s.setdefault("label", s["holder"])
        c["servers"].append(s)
    for h in d.get("hosts") or []:
        _legacy_pool_check(hf, {**h, "id": str(h.get("id"))})
    if len({s["id"] for s in c["servers"]}) != len(c["servers"]):
        raise ConfigError(f"{hf} 的 [[fleet.servers]] id 重复")
    c["rules"] = []
    for r in f.get("rules", []):
        if not r.get("match") or r.get("kind") not in ("job", "keepalive"):
            raise ConfigError(f"{hf} 的 [[fleet.rules]] 需要 match（正则）与 kind = \"job\" 或 \"keepalive\"：{r}")
        try:
            c["rules"].append({**r, "re": re.compile(r["match"])})
        except re.error as e:
            raise ConfigError(f"[[fleet.rules]] 的正则写错了：{r['match']}（{e}）") from None
    return c


def _legacy_pool_check(hf: Path, s: dict) -> None:
    """复用 config.check_legacy_pool 拦截旧借用型算力池字段（#212），校验可选共享分类（share，#114）与自动接入开关（manage，#224）。"""
    from .config import SHARE_MODES
    check_legacy_pool(hf, s)
    check_fleet_manage(hf, s)
    if "share" in s and s["share"] is not None and (not isinstance(s["share"], str) or s["share"] not in SHARE_MODES):
        raise ConfigError(f"{hf} 里 {s['id']} 的 share 只能写 {' / '.join(SHARE_MODES)}，写的是 {s['share']!r}")


def borrowed(s: dict) -> bool:
    """这一台组内服务器正借着（[[fleet.servers]] 写了 borrow_since、还没写 borrow_returned）。借用、保活守护、平台操作、曲线都按它认。"""
    return bool(s.get("borrow_since")) and not s.get("borrow_returned")


def borrower(s: dict, cfg: dict | None) -> str | None:
    """这一台（这次或上一次）借给了谁（borrow_by；只有 #70 上线前的借用没有它）。"""
    if not s.get("borrow_since"):
        return None
    return s.get("borrow_by") or legacy_person(cfg)


def legacy_person(cfg: dict | None) -> str | None:
    """组内默认管理员/原主人员名兜底（常设）：优先取 [fleet].me，否则从缺少 platform_holder 的自用机 platform_job 推导；
    供无主项目归属、单管理员权重映射、缺归属字段的自用主机/借用与磁盘归属统计共用。"""
    if (cfg or {}).get("me"):
        return str(cast(dict, cfg)["me"])
    job = next((h["platform_job"] for h in all_hosts() if h.get("platform_job") and not h.get("platform_holder")), None)
    return re.sub(r"-\d+$", "", str(job)) if job else None


def host_holder(host: dict, cfg: dict | None) -> str | None:
    """自用主机的组内人员归属。"""
    return host.get("platform_holder") or legacy_person(cfg)


def registered_people() -> dict:
    """读取已登记的组内人员名册。"""
    return load_json(state_file("people.json"), {})


def known_people(cfg: dict) -> set[str]:
    """组内名单及当前主机归属中的人员名。"""
    servers = cfg.get("servers") or []
    names = set(registered_people())
    names.update(s["holder"] for s in servers)
    names.update(borrower(s, cfg) for s in servers)
    names.update(host_holder(h, cfg) for h in all_hosts() if h.get("platform_job"))
    return {name for name in names if name}


ADMIN_PERSON = "管理员"        # 没有主人的项目（归管理员）在认不出管理员是谁（legacy_person 为空）时算在这个名下


def share_key(person: str) -> str:
    """人员名在 sched.json 的 owner 里的写法（#23）：名字的短哈希，共享盘上不写名字；worker 只拿它分组，看板自己知道是谁。"""
    return hashlib.sha256(person.encode()).hexdigest()[:12]


def account_person(account: str | None, cfg: dict | None = None, *,
                   names: dict | None = None, users_map: dict | None = None) -> str:
    """账号名 → 公平份额归属人员名（project_people 与 pool_person_weights 共用唯一实现，#23/#455）：
    - account 为 None（无主项目）归 legacy_person(cfg) or ADMIN_PERSON；
    - 否则按账号库原名查 people_of：已绑定取人员名，未绑定按账号自己算一人（「账号 <原账号名>」）。"""
    from .users import _key, _read, people_of              # 与 users 互相用到，放在函数里 import
    if not account:
        return legacy_person(cfg) or ADMIN_PERSON
    um = _read().get("users") if users_map is None else users_map
    k = _key(um or {}, account) or account
    nmap = people_of(um) if names is None else names
    return nmap.get(k, (None, None))[0] or f"账号 {k}"


def project_people(pids: Iterable[str], cfg: dict | None = None) -> dict[str, str]:
    """各项目算在谁名下（按人的公平份额，#23；同一人的几个项目合起来算一份）：项目主人（users.owner_of）绑着的组内人员（users.people_of）；
    没关联人员的账号按账号自己算一人（「账号 名字」）；没有主人的（归管理员，#167 之前的项目、主人账号已删的）取 legacy_person，再没有就是 ADMIN_PERSON。"""
    from .users import _read, owner_of, people_of          # 与 users 互相用到，放在函数里 import
    cfg = conf() if cfg is None else cfg
    owners = {p: owner_of(p) for p in pids}
    um = _read().get("users") if any(owners.values()) else {}
    names = people_of(um) if um else {}
    return {p: account_person(a, cfg, names=names, users_map=um) for p, a in owners.items()}


def pool_person_weights(member_weights: dict | None, cfg: dict | None = None, *,
                        users_map: dict | None = None, names: dict | None = None,
                        members: list[str] | dict | None = None) -> dict[str, int | float]:
    """算力池 member_weights（{账号名: 权重}）→ sched.json/fair_key 的 person_weight（{share_key: 权重}）唯一实现（#455）：
    - 复用 account_person + share_key，确保键与 sched.json 的 owner 100% 一致；
    - 忽略无效项，仅管理员保留显式 1；
    - 单管理员账号未绑定 fleet_person 且显式配置了权重时，若无其他账号占用管理员默认归属（legacy_person / ADMIN_PERSON），
      一并映射该默认归属的 share_key，使无 meta.owner 的历史管理员项目同样生效。"""
    if not isinstance(member_weights, dict) or not member_weights:
        return {}
    from .users import _key, _read, people_of
    um = (_read().get("users") or {}) if users_map is None else users_map
    nmap = people_of(um) if names is None else names
    admins = [k for k, u in um.items() if u.get("role") == "admin"]
    admin_p = legacy_person(cfg) or ADMIN_PERSON
    bound_people = {p for p, _ in nmap.values() if p}
    out: dict[str, int | float] = {}
    if members is not None:
        from .config import effective_weights
        member_weights = effective_weights(members, member_weights, users_map=um)
    for acct, w in member_weights.items():
        if not isinstance(w, (int, float)) or isinstance(w, bool) or not math.isfinite(w) or w <= 0 or w > 1000:
            continue
        fw = float(w)
        if abs(fw - 1.0) < 1e-9 and _key(um, str(acct)) not in admins:
            continue
        nv = int(round(fw)) if abs(fw - round(fw)) < 1e-9 else round(fw, 3)
        k = _key(um, str(acct))
        if not k:
            continue
        person = account_person(k, cfg, names=nmap, users_map=um)
        out[share_key(person)] = nv
        if len(admins) == 1 and k == admins[0] and person != admin_p and admin_p not in bound_people:
            out.setdefault(share_key(admin_p), nv)
    return out


def is_gpu_wait_item(w: object) -> bool:
    """判断单条等待/推演队列项是否属于参与 GPU 竞争的活跃 GPU 等待（pool 与 overview 共用唯一实现，#1151）。"""
    if not isinstance(w, dict) or w.get("stale") or w.get("held") or w.get("dep") or w.get("hold") or w.get("wait"):
        return False
    name = w.get("name")
    if name and is_hold(str(name)):
        return False
    if wait_state(w) == "nofit":
        return False
    if w.get("excl") == "host":
        return True
    gn = waiting_gpu_n(w)
    return gn is None or gn > 0


def scope_gpu_active_projects(
    host_entries: Iterable[dict],
    *,
    pool_id: str | None = None,
) -> tuple[set[str], set[str]]:
    """从一组主机条目中提取当前在线主机上的 GPU 在跑与活跃 GPU 等待项目集合（pool.tick、overview.sched_view 与 users._clean_sched 共用唯一实现，#1151）：
    - 严格跳过已归还、报错、陈旧或 worker_up=False 的离线主机，杜绝离线残留等待项混入竞争者；
    - waiting 与 plan.lanes 按完整规范化 (project, list_path_key, name) 去重，防止同项目异清单同名纯 CPU 任务遮蔽合法 GPU 任务；
    - pool_id 非空时仅采纳属于该池（或直投本机）的等待/推演/share.run 条目。"""
    gpu_run: set[str] = set()
    gpu_wait: set[str] = set()
    for e in host_entries:
        if not isinstance(e, dict) or e.get("returned") or e.get("error") or e.get("stale") or e.get("worker_up") is False:
            continue
        st = e.get("status")
        if not isinstance(st, dict):
            continue
        info = st.get("info")
        gs = [g for g in (info.get("gpus") or ()) if isinstance(g, dict)] if isinstance(info, dict) else []
        all_uuids = [str(g["uuid"]) for g in gs if g.get("uuid") is not None]
        valid_uuids = set(all_uuids)
        sh = st.get("share")
        exempt = set(sh.get("fair_exempt_projects") or ()) if isinstance(sh, dict) else set()
        for j in st.get("running") or ():
            if not isinstance(j, dict) or not j.get("project") or j.get("hold") or (j.get("name") and is_hold(str(j["name"]))):
                continue
            if j.get("fair_charge") is False or (pool_id and (j.get("joint") or "pool" in j) and j.get("pool") != pool_id):
                continue
            if j.get("excl") == "host" and (all_uuids or not gs):
                gpu_run.add(str(j["project"]))
                continue
            jg = j.get("gpus")
            if isinstance(jg, list) and any(u is not None and (not valid_uuids or str(u) in valid_uuids) for u in jg):
                gpu_run.add(str(j["project"]))
        if isinstance(sh, dict) and (pool_id is None or sh.get("pool") == pool_id):
            for r_item in sh.get("run") or ():
                if isinstance(r_item, (list, tuple)) and len(r_item) >= 2 and r_item[0] and _fin(r_item[1]) and float(r_item[1]) > 0:
                    if len(r_item) < 9 or r_item[8]:
                        gpu_run.add(str(r_item[0]))
        seen_wait: set[tuple[Any, str, Any]] = set()
        for w in st.get("waiting") or ():
            if not isinstance(w, dict) or not w.get("project"):
                continue
            if w.get("joint"):
                if not w.get("wait_pool") or (pool_id is not None and w["wait_pool"] != pool_id):
                    continue
            elif pool_id is not None and w.get("shared") and str(w.get("shared")) != pool_id:
                continue
            wp = str(w["project"])
            if w.get("name"):
                seen_wait.add(row_key(w, w))
            if wp not in exempt and is_gpu_wait_item(w):
                gpu_wait.add(wp)
        plan = st.get("plan")
        lanes = plan.get("lanes") if isinstance(plan, dict) else None
        for ln in (lanes if isinstance(lanes, list) else ()):
            if not isinstance(ln, dict) or not ln.get("project"):
                continue
            if ln.get("joint"):
                continue  # 预测落点不参与竞争记账。
            if pool_id is not None and ln.get("shared") and str(ln.get("shared")) != pool_id:
                continue
            lp = str(ln["project"])
            for j in ln.get("jobs") or ():
                if not isinstance(j, dict) or j.get("run"):
                    continue
                if j.get("name") and row_key(ln, j) in seen_wait:
                    continue
                if lp not in exempt and is_gpu_wait_item(j):
                    gpu_wait.add(lp)
    return gpu_run, gpu_wait


def fair_rank_state(
    sh: dict | None,
    own_map: Mapping[str, str],
    eff_pw: Mapping[str, float],
    active_pks: Iterable[Any],
    contended: bool = False,
    *,
    gpu_run: Iterable[str] | None = None,
    gpu_wait: Iterable[str] | None = None,
    priority_pks: Iterable[str] = (),
    eligible_pks: set | None = None,
) -> dict[str, Any]:
    """基于 worker 公平份额 share 计算竞争期用量 puse、有效总账面 cuse_sum、竞争人数/总权重 cpeople_n/cpeople_w、顺位 ranks 与半衰期 hl_h（pool.tick 与 overview.sched_view 共用唯一实现，#1151）。
    - 当 sh 为空（本作用域尚无有效 share）时明确返回 has_share=False（不伪造 0 用量与虚假并列 #1），同时仍按实时 gpu_run/gpu_wait 返回 contended；
    - 对 cuse/use 中非有限或负数值严格清洗，并将受污染人员标记至 corrupt_pks（禁止其以默认 0 用量获得虚假第 1 名），同时保证 cuse_sum 恒为合法有限值；
    - 参与者集合 = 全部有效竞争期用量 puse > 0.005 的人员（含仅剩已归档项目历史账面的成员）∪（竞争态下此刻有 GPU 活跃且账面未损坏的人员）；
    - 权重优先取 eff_pw（来自 pool_person_weights 显式配置），缺失时回退 share.person_weight，再回退 1.0。"""
    excluded = set(priority_pks)
    def eligible(pk):
        return pk not in excluded and (eligible_pks is None or pk in eligible_pks)

    live_contended = bool(contended)
    if gpu_run is not None or gpu_wait is not None:
        live_contended = live_contended or bool(contended_from({"own": dict(own_map)}, runs={p for p in set(gpu_run or ()) | set(gpu_wait or ()) if eligible(own_map.get(p))}))
    if not isinstance(sh, dict) or not sh:
        return {
            "has_share": False, "puse": {}, "ranks": {}, "crank_n": 0,
            "cpeople_n": 0, "cpeople_w": 0.0, "cuse_sum": 0.0, "hl_h": None, "contended": live_contended,
            "comp_entries": {}, "corrupt_pks": set(), "sh_pw": {},
        }
    hl_raw = sh.get("half_life_h")
    hl_h = float(cast(float, hl_raw)) if (_fin(hl_raw) and float(cast(float, hl_raw)) > 0) else 24.0
    raw_c = sh.get("cuse") if isinstance(sh.get("cuse"), dict) else sh.get("use")
    cuse_valid: dict[str, float] = {}
    corrupt_pks: set[Any] = set()
    if isinstance(raw_c, dict):
        for k, v in raw_c.items():
            ks = str(k)
            if _fin(v) and float(cast(float, v)) >= 0:
                cuse_valid[ks] = float(cast(float, v))
            else:
                corrupt_pks.add(fair_person(own_map, ks))
    puse_raw = person_use({"own": dict(own_map)}, cuse_valid) if cuse_valid else {}
    puse: dict[Any, float] = {k: (round(max(0.0, float(v)), 3) if _fin(v) else 0.0) for k, v in puse_raw.items()}
    for k, v in puse_raw.items():
        if not _fin(v):
            corrupt_pks.add(k)
    sh_pw_raw = sh.get("person_weight")
    sh_pw: dict[str, float] = {}
    if isinstance(sh_pw_raw, dict):
        for k, v in sh_pw_raw.items():
            if _fin(v) and float(cast(float, v)) > 0:
                sh_pw[str(k)] = float(cast(float, v))

    def _w_of(pk: Any) -> float:
        if pk is not None:
            v = eff_pw.get(pk)
            if _fin(v) and float(cast(float, v)) > 0:
                return float(cast(float, v))
            sv = sh_pw.get(str(pk))
            if sv is not None:
                return sv
        return 1.0

    eff_contended = bool(live_contended or sh.get("contended"))
    comp_entries: dict[Any, tuple[float, float]] = {}
    for pk, pv in puse.items():
        if pk in corrupt_pks:
            continue
        if pv > 0.005:
            comp_entries[pk] = (pv, _w_of(pk))
    if eff_contended:
        for pk in active_pks:
            if pk in corrupt_pks or pk in comp_entries:
                continue
            comp_entries[pk] = (puse.get(pk, 0.0), _w_of(pk))
    comp_entries = {pk: pair for pk, pair in comp_entries.items() if eligible(pk)}
    puse = {pk: pair[0] for pk, pair in comp_entries.items()}
    ranks = fair_ranks(comp_entries)
    crank_n = len(comp_entries) if len(comp_entries) >= 2 else 0
    raw_cuse_sum = sum(puse.values())
    cuse_sum = round(raw_cuse_sum, 3) if math.isfinite(raw_cuse_sum) else 0.0
    raw_cw = sum(w for _, w in comp_entries.values())
    cpeople_w = round(raw_cw, 3) if math.isfinite(raw_cw) else 0.0
    return {
        "has_share": True,
        "puse": puse,
        "ranks": ranks if crank_n >= 2 else {},
        "crank_n": crank_n,
        "cpeople_n": len(comp_entries),
        "cpeople_w": cpeople_w,
        "cuse_sum": cuse_sum,
        "hl_h": round(hl_h, 2),
        "contended": eff_contended,
        "comp_entries": comp_entries,
        "corrupt_pks": corrupt_pks,
        "sh_pw": sh_pw,
    }


# ---------- 探测 ----------
def _ssh_cmd(s: dict, *extra: str) -> list[str]:
    """连这一台的 ssh：复用看板的长连接，第一次连自动接受主机密钥。记在哪份文件只在这里定（#109）：服务器项带 known_hosts
    （自用主机，fleetboot.mine 给：主机清单写的或 ~/.ssh/known_hosts，与拉起 worker、实验会话裸 ssh 同一份）就记在那里，
    组内服务器与借来的记在状态目录。续租后等 ssh 的那次连接建起长连接，之后 worker 与看板复用它时不再核对密钥，所以必须记对文件。"""
    kh = s.get("known_hosts") or state_dir() / "known_hosts"
    if not s.get("known_hosts"):
        kh.parent.mkdir(parents=True, exist_ok=True)
    return L.ssh_argv(s["ssh"], s["port"], *extra, known_hosts=kh)


def ssh(s: dict, remote: str, input: str | None = None, timeout: int = 60, *, purpose: L.SshPurpose = "interactive") -> tuple[int, str, str]:
    """在这一台上跑一条命令，返回 (退出码, 标准输出, 标准错误)；ssh 本身连不上时退出码是 255。"""
    try:
        r = L.ssh_run(_ssh_cmd(s) + [remote], purpose=purpose, input=input, capture_output=True, text=True, timeout=timeout)
    except L.SshBusyError as exc:
        return 1, "", str(exc)
    except subprocess.TimeoutExpired:
        return 255, "", "ssh 超时"
    return r.returncode, r.stdout, r.stderr


def forget(s: dict) -> None:
    """续租、开机换了容器：关掉连旧容器的复用连接，删掉记下的旧主机密钥（新容器的密钥若不同，accept-new 会拒连）。
    只删这一台 host:port 的条目（22 端口的不带方括号），两份都删：状态目录的 known_hosts（组内服务器探测、等 ssh 用）；
    自用主机自己那份（s["known_hosts"]，fleetboot.mine 给：主机清单写的或 ~/.ssh/known_hosts）。新密钥由之后等 ssh 的那次连接记回
    _ssh_cmd 定的那份（#109）。"""
    subprocess.run(_ssh_cmd(s, "-O", "exit"), capture_output=True, timeout=20)
    host, port = s["ssh"].rsplit("@", 1)[-1], int(s["port"])
    for f in dict.fromkeys([str(state_dir() / "known_hosts"), *([str(s["known_hosts"])] if s.get("known_hosts") else [])]):
        subprocess.run(["ssh-keygen", "-R", f"[{host}]:{port}" if port != 22 else host, "-f", f], capture_output=True, timeout=20)


def fetch(s: dict, scan: float | None = None, timeout: int = 60, *, purpose: L.SshPurpose = "background") -> tuple[str | None, str | None]:
    """一条 ssh 跑探针，返回 (原文, 错误)。认作保活的字样（[fleet] keepalive）随命令传过去：探针只读这些保活进程树的 smaps。
    scan：顺带扫根盘这个时刻（开机）以后新写的路径（scan_due 定），探针最多多跑 SCAN_S 秒。"""
    env = f"LABMON_SCAN={int(scan)} LABMON_SCAN_S={SCAN_S} " if scan else ""
    try:
        rc, out, err = ssh(s, env + "bash -s -- " + shlex.join((conf() or {}).get("keepalive", [])),
                           PROBE.read_text(encoding="utf-8"), timeout + (SCAN_S + 15 if scan else 0), purpose=purpose)
    except UnicodeDecodeError as e:
        # 不替换探针中的路径、进程命令等结构字段；整份拒收，沿原失败记录推进轮询。
        return None, f"探针输出不是有效 UTF-8（字节位置 {e.start}–{e.end}），本次未采纳"
    if "@@ info" not in out:
        if "IDENTIFICATION HAS CHANGED" in err or "Host key verification failed" in err:
            return None, "主机密钥变了（多半在网页上续租或重启过）：详情页点「开保活」会先清掉旧密钥再连"
        return None, (err.strip().splitlines() or [f"ssh 失败（退出码 {rc}）"])[-1]
    return out, None


def _secs(s: str) -> int:
    """ps 的 time 列：[DD-]HH:MM:SS → 秒。"""
    d, _, hms = s.rpartition("-")
    parts = [int(x) for x in hms.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return (int(d) if d else 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def _num(s: str | None, default: float | None = None) -> float | None:
    try:
        return float(cast(str, s))  # 缺值沿用下方 TypeError 回退。
    except (TypeError, ValueError):
        return default


def _guard_identity(p1: int | None, reg_t: int, pgids: list[int], idents: dict) -> list[int | str] | None:
    """构造看板登记保活的空转身份（唯一实现，parse 与 analyze 共用，#889）：
    - 单组沿用 [p1, reg_t, pgid, birth]；
    - 多组按登记顺序写成 [p1, reg_t, "pg1,pg2", "b1,b2"]，与 _guard_stall / _guard_track / _guard_repair 及 fleet_guard.sh repair 端到端对齐。
    缺少容器出生时钟或任一目标进程组未通过出生时钟核对返回 None。"""
    if p1 is None or not pgids:
        return None
    pairs = []
    for pg in pgids:
        br = idents.get(str(pg))
        if br is None:
            br = idents.get(pg)
        if br is None:
            return None
        pairs.append((pg, br))
    if len(pairs) == 1:
        return [int(p1), reg_t, pairs[0][0], pairs[0][1]]
    return [int(p1), reg_t, ",".join(str(pg) for pg, _ in pairs), ",".join(str(br) for _, br in pairs)]


def parse(raw: str) -> dict:
    """探针输出 → 样本：info、各卡、利用率采样、CPU、GPU 进程、PID 对照、进程表。"""
    sec, cur = {}, None
    for line in raw.splitlines():
        if line.startswith("@@ "):
            cur = sec.setdefault(line[3:].strip(), [])
        elif cur is not None and line.strip():
            cur.append(line)
    info = dict((l.split(None, 1) + [""])[:2] for l in sec.get("info", []))
    smp: dict[str, Any] = {"clock": _num(info.get("clock")), "nproc": _num(info.get("nproc"))}
    bt, tck, p1 = _num(info.get("btime")), _num(info.get("tck")), _num(info.get("p1"))
    smp["started"] = round(bt + p1 / tck) if bt and tck and p1 is not None else None
    smp["btime"], smp["tck"] = bt, tck              # 进程出生时钟换成墙上时刻（analyze 的 ka_group）
    lim, use, ina, act = (_num(info.get(k)) for k in ("memlim", "memuse", "inact", "actf"))
    # 收不回的内存 = 用量 − 文件页（与 worker 共用 pure.mem_unevictable）
    smp["mem"] = {"limit": lim / GIB, "used": (use - (ina or 0)) / GIB,
                  "anon": mem_unevictable(use, act, ina) / GIB if ina is not None and act is not None else None} \
        if lim and use and lim < 2 ** 60 else None
    q = (info.get("cpuq") or "").split() or (info.get("cpumax") or "").split()
    smp["cpu_quota"] = round(int(q[0]) / int(q[1]), 2) if len(q) == 2 and q[0].isdigit() and q[1].isdigit() and int(q[0]) > 0 else None
    rt, rf, sh = ((info.get(k) or "").split() for k in ("root", "rootfs", "shm"))
    smp["root"] = {"total": int(rt[0]) * 1024 / GIB, "used": int(rt[1]) * 1024 / GIB} if len(rt) == 2 and rt[0].isdigit() and rt[1].isdigit() else None
    if smp["root"]:
        # 根盘是 overlay、比宿主机的盘（/etc/hosts 所在的）小一成以上（有配额）：已用就是开机以来写的；否则测不准（同 worker 的 rootfs_info）
        host = int(rf[1]) * 1024 / GIB if len(rf) == 2 and rf[1].isdigit() else None
        smp["root"].update(fs=rf[0] if rf else None, ok=bool(rf and rf[0] == "overlay" and host and smp["root"]["total"] < 0.9 * host))
        if len(sh) == 2 and sh[0] == "shm" and sh[1].isdigit():   # 容器私有的 /dev/shm（与宿主共用的 tmpfs 不算这台的）
            smp["root"]["shm"] = int(sh[1]) * 1024 / GIB
    smp["scan"] = _scan(sec["scan"]) if "scan" in sec else None
    cpu = (sec.get("cpu") or [""])[0].split()
    smp["cpu"] = round((int(cpu[2]) - int(cpu[0])) / (int(cpu[3]) - int(cpu[1])), 2) \
        if len(cpu) == 4 and all(x.isdigit() for x in cpu) and int(cpu[3]) > int(cpu[1]) else None
    samples, invalid_util = {}, set()
    for l in sec.get("util", []):
        p = [x.strip() for x in l.split(",")]
        if len(p) == 2 and p[0].isdigit():
            util = _num(p[1])
            if util is None:
                invalid_util.add(int(p[0]))
            else:
                samples.setdefault(int(p[0]), []).append(util)
    smp["gpus"] = []
    query_ok = sec.get("gpu_query") == ["0 0"] and "apps" in sec
    for l in sec.get("gpu", []):
        p = [x.strip() for x in l.split(",")]
        if len(p) == 6 and p[0].isdigit():
            ss = samples.get(int(p[0])) or []
            if not (p[1] and p[3].isdigit() and p[4].isdigit() and (ss or p[5].isdigit())):
                query_ok = False
            smp["gpus"].append({"i": int(p[0]), "uuid": p[1], "name": p[2], "used": _num(p[3], 0), "total": _num(p[4], 0),
                                "util": round(sum(ss) / len(ss), 1) if ss else _num(p[5]), "samples": ss,
                                "zero": int(p[0]) not in invalid_util and len(ss) >= 2 and all(x == 0 for x in ss)})
    smp["apps"] = []
    for l in sec.get("apps", []):
        p = [x.strip() for x in l.split(",")]
        if len(p) >= 2 and p[0].isdigit():
            smp["apps"].append({"hpid": int(p[0]), "mb": _num(p[1], 0), "uuid": p[2] if len(p) > 2 else None})
    # 空进程表与查询失败必须区分，抢卡停旧只接受本次两项查询均成功的样本。
    smp["gpu_procs_ok"] = (query_ok and bool(smp["gpus"]) and len(smp["gpus"]) == len(sec["gpu"])
                           and len(smp["apps"]) == len(sec["apps"]))
    smp["map"] = {}
    for l in sec.get("map", []):
        p = l.split(None, 2)
        if len(p) >= 2 and p[0].isdigit() and p[1].isdigit():
            smp["map"][int(p[1])] = (int(p[0]), p[2] if len(p) > 2 else None)
    smp["ps"] = {}
    for l in sec.get("ps", []):
        p = l.split(None, 6)
        if len(p) == 7 and p[0].isdigit() and p[1].isdigit():
            try:
                smp["ps"][int(p[0])] = {"ppid": int(p[1]), "etime": int(p[2]), "cpu_s": _secs(p[3]), "pcpu": _num(p[4], 0),
                                        "rss": int(p[5]) * 1024, "args": p[6]}
            except ValueError:
                continue
    smp["pss"] = {int(p[0]): int(p[1]) * 1024 for p in (l.split() for l in sec.get("pss", [])) if len(p) == 2 and p[0].isdigit() and p[1].isdigit()}
    smp["ka_groups"] = {int(p[0]): [int(p[1]), int(p[2])] for p in (l.split() for l in sec.get("ka_groups", []))
                        if len(p) == 3 and all(x.isdigit() for x in p)}
    smp["p1"] = int(cast(float, p1)) if smp["started"] is not None else None
    smp["guard"] = None              # labmon 开的保活（fleet_guard.sh 登记的：单卡单组，多卡逗号分隔 + 可选第 7 列卡号映射，#889）
    borns, idents, mismatch = {}, {}, False
    for l in sec.get("guard", []):
        p = l.split()
        if p[0] == "start" and len(p) >= 4 and p[1].isdigit() and p[3].isdigit():
            pgids = [int(x) for x in p[2].split(",") if x.isdigit()]
            if not pgids:
                continue
            borns, idents, mismatch = {}, {}, False
            raw_borns = p[5].split(",") if len(p) > 5 else []
            for idx_i, pg in enumerate(pgids):
                if idx_i < len(raw_borns) and raw_borns[idx_i].isdigit():
                    borns[pg] = int(raw_borns[idx_i])
            gpu_map = {}
            if len(p) > 6:
                for item in p[6].split(","):
                    parts = item.split(":")
                    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                        gpu_map[int(parts[0])] = {"pgid": int(parts[1]), "born": int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None}
            gobj = {"t": int(p[1]), "pgid": pgids[0], "until": int(p[3]), "by": p[4] if len(p) > 4 else None}
            if len(pgids) > 1 or gpu_map:
                gobj["pgids"] = pgids
            if gpu_map:
                gobj["gpus"] = gpu_map
            smp["guard"] = gobj
        elif smp["guard"] and p[0] in ("yield", "stop") and len(p) >= 2 and p[1].isdigit():
            smp["guard"]["end"] = {"t": int(p[1]), "how": p[0], "why": " ".join(p[2:]) or None}
        elif smp["guard"] and p[0] == "yield_card" and len(p) >= 3 and p[1].isdigit():
            smp["guard"]["last_yield"] = {"t": int(p[1]), "gpus": p[2]}
        elif smp["guard"] and p[0] == "proc" and len(p) == 3 and all(x.isdigit() for x in p[1:]):
            pid, birth = map(int, p[1:])
            # 身份只比出生时钟（开机以来的时钟数）：与登记时记下的对得上才是那个进程，PID 复用、时钟跳变都不影响。
            # 登记里没有出生时钟的（11-17 以前的脚本写的）认不出身份：照样让路、停，只是不自动重开
            if pid in borns and p1 is not None:
                if birth == borns[pid]:
                    idents[str(pid)] = birth
                else:
                    mismatch = True
    if smp["guard"] and not mismatch and p1 is not None:
        g = smp["guard"]
        if "pgids" in g:
            if idents:
                g["identities"] = dict(idents)
            ident = _guard_identity(int(p1), g["t"], g["pgids"], idents)
            if ident is not None:
                g["identity"] = ident
        else:
            ident = _guard_identity(int(p1), g["t"], [g["pgid"]], idents)
            if ident is not None:
                g["identity"] = ident
    return smp


def _scan(lines: list[str]) -> dict:
    """探针 scan 段 → {b, n, keys, top [[路径, 字节, 最近写入]], partial, err}（字节；没有 GNU find 的 err 为 nofind）。"""
    out = {"b": 0, "n": 0, "keys": 0, "top": [], "partial": False, "err": None}
    for l in lines:
        p = l.split(None, 3)
        if p[0] == "nofind":
            out["err"] = "nofind"
        elif p[0] == "total" and len(p) == 4 and all(x.isdigit() for x in p[1:]):
            out.update(b=int(p[1]) * 1024, n=int(p[2]), keys=int(p[3]))
        elif p[0] == "rc":
            out["partial"] = p[1:] == ["124"]
        elif len(p) == 4 and p[0].isdigit() and p[1].isdigit() and p[2].isdigit():
            out["top"].append([p[3], int(p[0]) * 1024, int(p[2]) or None])
    return out


def local_writes(root: dict | None, scan: dict | None, own: float | None = None) -> dict | None:
    """本地盘开机以来的新写入（续租、关机、换人会清空，#149）：组内服务器（探针的 root 与扫出的 wrote）、自用主机与借来的（worker 的 info.rootfs
    与 storage）同一个口径，页面、平台操作的确认、提醒都取它。root：{used, total, fs, ok, shm}（GiB）；scan：扫出的路径（字节：worker 的
    storage.wrote 或组内服务器的 wrote）；own：labmon 目录的占用（字节，组内服务器没有）。
    返回（GiB）：used 根盘已用（ok 时就是开机以来写的）、total、own、user = used − own（labmon 之外的）、shm、ok（测得准）、
    risk（测得准且 user + shm 到 LOCAL_ACK：续租、关机、换人要勾「已确认」）、scan（since 起算的时刻、b、n、top [[路径, GiB, 最近写入]]、
    more [其余几处, GiB]、t 扫的时刻、partial 没扫完、pending 还没扫的单位数、err）。没有根盘的量为 None。"""
    if not root or root.get("used") is None:
        return None
    own_g = (own or 0) / GIB
    user, shm, ok = max(0.0, root["used"] - own_g), root.get("shm") or 0.0, bool(root.get("ok"))
    out = {"used": round(root["used"], 3), "total": root.get("total") and round(root["total"], 1), "own": round(own_g, 3) if own is not None else None,
           "user": round(user, 3), "shm": round(shm, 3) or None, "ok": ok, "risk": ok and user + shm >= LOCAL_ACK, "scan": None}
    if scan:
        g = lambda b: round((b or 0) / GIB, 3)  # noqa: E731
        out["scan"] = {"since": scan.get("since"), "t": scan.get("t"), "b": g(scan.get("b")), "n": scan.get("n"),
                       "top": [[x[0], g(x[1]), x[2] if len(x) > 2 else None] for x in scan.get("top") or []],
                       "more": [(scan.get("more") or [0, 0])[0], g((scan.get("more") or [0, 0])[1])],
                       "partial": bool(scan.get("partial")), "pending": scan.get("pending") or 0, "err": scan.get("err")}
    return out


def lw_text(lw: dict | None, verb: str = "续租") -> str:
    """local_writes 过了门槛（risk）时的一句话：写了多少、大头在哪、verb（续租、关机、换人）会清空。平台操作的确认（fleetops._risk）与
    预备续租的提醒（renew.check）共用；页面上是 lwText（overview.html）。没过门槛为空串。"""
    if not lw or not lw.get("risk"):
        return ""
    top = "、".join((p[:-2] or "/") + "（本层）" if p.endswith("/.") else p for p, *_ in ((lw.get("scan") or {}).get("top") or [])[:3])
    return (f"本地盘开机以来 labmon 之外写了 {lw['user'] + (lw.get('shm') or 0):.1f} GiB" + (f"（{top}）" if top else "")
            + f"，{verb}会清空，要留的先挪到共享盘")


def server_lw(st: dict) -> dict | None:
    """组内服务器的 local_writes：总量取最近一次探测的，路径取扫出的（换了容器的旧结果不要）。组内页（fleetview）与平台操作的确认（fleetops._probe）共用。"""
    a, w = st.get("sample") or {}, st.get("wrote")
    return local_writes(a.get("root"), w if w and w.get("started") == a.get("started") else None) if a else None


def scan_due(s: dict, st: dict, t: float) -> float | None:
    """这一次探测要不要顺带扫路径（维护者 11-10 允许扫别人的，#149），要就返回开机时刻（探针只数它以后新写的）。
    只扫根盘测得准（overlay + 配额）、知道开机时刻、没在借用（扫出来的混着我们的）的；对方在跑实验照样扫（维护者 11-10 定，#155：开销实测不到 1 秒）；
    这个容器还没扫过（已用不到 WROTE_DRIFT 的不扫），或根盘已用比上次扫时变了 WROTE_DRIFT；两次至少隔 SCAN_GAP，没扫完的间隔翻倍、最长一天；
    扫不了的（没有 GNU find）这个容器不再扫。"""
    a = st.get("sample") or {}
    r, started = a.get("root") or {}, a.get("started")
    if borrowed(s) or not r.get("ok") or not started:
        return None
    w, used = st.get("wrote") or {}, r["used"] * GIB
    if w.get("started") != started:
        return started if used >= WROTE_DRIFT else None
    if w.get("err") or t - w["t"] < min(86400, SCAN_GAP * 2 ** (w.get("fails") or 0)):
        return None
    return started if w.get("partial") or abs(used - w["used"]) > WROTE_DRIFT else None


def _wrote(sc: dict, a: dict, old: dict | None, t: float) -> dict:
    """探针扫出的路径存进这台的状态（wrote，字节）：前 SCAN_TOP 个目录，其余合成 more；没扫完的记 partial、fails 加一（scan_due 的间隔翻倍）。"""
    top = sc["top"][:SCAN_TOP]
    old = old if old and old.get("started") == a["started"] else {}
    return {"t": round(t), "started": a["started"], "since": a["started"], "used": round(a["root"]["used"] * GIB), "b": sc["b"], "n": sc["n"], "top": top,
            "more": [max(0, sc["keys"] - len(top)), max(0, sc["b"] - sum(x[1] for x in top))], "partial": sc["partial"], "err": sc["err"],
            "fails": (old.get("fails") or 0) + 1 if sc["partial"] else 0}


# ---------- 归类 ----------
def _exe(args: str) -> str:
    return os.path.basename((args.split() or [""])[0]).lstrip("-")


def _shell(args: str) -> bool:
    return _exe(args) in SHELLS or ".vscode-server" in args or args.startswith("sshd:")


def _spawn(args: str) -> bool:
    return "multiprocessing" in args and " -c " in f" {args} "


def _script(args: str) -> tuple[str | None, list[str]]:
    """命令行跑的是什么（照命令行里的写法）与其后的参数：python 取模块或脚本，shell 取脚本，别的取程序本身。
    python -c、光一个 python 或 shell 返回 None。"""
    t = args.split()
    exe, rest = _exe(args), t[1:]
    if re.fullmatch(r"python[\d.]*", exe):
        i = 0
        while i < len(rest) and rest[i].startswith("-") and rest[i] not in ("-m", "-c"):
            i += 1
        if i < len(rest) and rest[i] == "-m" and i + 1 < len(rest):
            return rest[i + 1], rest[i + 2:]
        return (rest[i], rest[i + 1:]) if i < len(rest) and rest[i] != "-c" else (None, [])
    if exe in SHELLS:
        return (rest[0], rest[1:]) if rest and not rest[0].startswith("-") else (None, [])
    return (t[0], rest) if t else (None, [])


def _abs_script(args: str, cwd: str | None) -> str | None:
    """python 跑的脚本写的是相对路径时，按进程工作目录还原的完整路径（只做 normpath：看板这边解不开对方的符号链接）；
    不是 python、-m 或 -c、没有脚本、已是绝对路径、不知道工作目录的为 None。选项跳过与路径还原复用 pure.script_arg（与 worker 共用）。
    探针 fleet_probe.sh 的 script_abs 是同一条规则（探针在未必有 Python 的镜像里跑）。"""
    t = args.split()
    if not cwd or not t or not re.fullmatch(r"python[\d.]*", _exe(args)):
        return None
    sa = script_arg(t, cwd)
    if not sa or sa[0] == "-c" or sa[0].startswith("-m "):
        return None
    raw = t[sa[1] - 1]
    return None if raw == "-" or raw.startswith("/") else sa[0]


def brief(args: str) -> str:
    """命令行的简称：python 取模块或脚本名，再带上 --config 的文件名。"""
    if not args.split():
        return ""
    tok, more = _script(args)
    if not tok:
        exe = _exe(args)
        return "python -c …" if re.fullmatch(r"python[\d.]*", exe) and " -c " in f" {args} " else exe
    name = os.path.basename(tok).lstrip("-")
    cfg = next((os.path.basename(more[k + 1]) for k in range(len(more) - 1) if more[k] in ("--config", "--cfg", "--config-file")), None)
    return (name + (f" · {cfg}" if cfg else ""))[:90]


def _chain(ps: dict, pid: int | None) -> list[int]:
    out = []
    while pid in ps and pid not in out and cast(int, pid) > 1:
        out.append(pid)
        pid = ps[pid]["ppid"]
    return out


def classify(own: str, text: str, cfg: dict, alt: str | None = None) -> tuple[str, str | None, str | None]:
    """(类别, 规则给的名字, 命中的规则)。own 是 GPU 进程自己的命令行，text 再加上父进程链与目录。alt：相对路径的脚本按工作目录还原的完整路径
    （_abs_script）：规则与保活字样另拿它比一遍（原命令行照旧比，带锚点的规则不受影响），相对路径起的与写完整路径起的同一脚本归类一样（#29）。
    顺序：规则命中自己的命令行 → 自己的命令行含保活字样 → 规则命中父进程链或目录 → 其余都算实验（有人在用）。
    保活字样排在“规则按父进程命中”之前：实验守护脚本（如 demo_eval 的 keepalive_guard.sh）拉起的保活，父进程带着项目路径，
    按父进程算会把纯保活误判成实验。"""
    mine = [own] + ([alt] if alt else [])
    for r in cfg["rules"]:
        if any(r["re"].search(x) for x in mine):
            return r["kind"], r.get("label"), r["match"]
    if any(k in x for k in cfg["keepalive"] for x in mine):
        return "keepalive", None, None
    for r in cfg["rules"]:
        if r["re"].search(text):
            return r["kind"], r.get("label"), r["match"]
    return "job", None, None


def keepalive_word(w: dict) -> str | None:
    """推导把一组负载标记为保活时要写入 [fleet] keepalive 的匹配关键字（唯一实现，mark_keepalive 与页面确认弹窗共用）。"""
    ch = w.get("chain") or []
    if not ch:
        return None
    return _abs_script(ch[-1], w.get("cwd")) or _script(ch[-1])[0]


def mark_keepalive(sid: str, pid: int) -> str:
    """页面上把这台的一组负载认作保活：它的 GPU 进程跑的脚本加进主机清单的 [fleet] keepalive，再立刻探一次才生效。返回加进去的字样。
    照命令行里的写法；python 跑的相对路径按这组的工作目录写成完整路径（_abs_script）：以后写完整路径、相对路径起的同一脚本都认（#29）。"""
    w = next((w for w in ((_load_state().get(sid) or {}).get("sample") or {}).get("work", []) if w.get("pid") == pid), None)
    if not w or not w.get("chain"):
        raise ConfigError(f"{sid} 上已经没有这组负载，刷新再看")
    word = keepalive_word(w)
    if not word:
        raise ConfigError("认不出它跑的脚本，请在主机清单里加一条 [[fleet.rules]]（match 写正则，kind = \"keepalive\"）")
    # 该操作沿用产生上方探测样本的组内配置。
    cfg = cast(dict, conf())
    if word not in cfg["keepalive"]:
        who = " ".join(filter(None, [next((x["holder"] for x in cfg["servers"] if x["id"] == sid), None), sid]))
        set_fleet_keys({"keepalive": [*cfg["keepalive"], word]}, f"把 {who} 上的 {word} 认作保活")
    return word


def analyze(smp: dict, cfg: dict) -> dict:
    """把 GPU 进程按“最上层的非 shell 父进程”归成一组组负载并归类，算出这台的状态与除保活外的实际用量。"""
    ps, groups, ka_gpu = smp["ps"], {}, set()
    group_uuids = {}
    missing_uuid = False
    for a in smp["apps"]:
        uu = a.get("uuid")
        if not uu:
            missing_uuid = True
        pid, cwd = smp["map"].get(a["hpid"], (None, None))
        if pid is None and a["hpid"] in ps:              # 新内核在容器里直接给容器 PID
            pid = a["hpid"]
        ch = _chain(ps, pid)
        if not ch:
            k_grp = ("h", a["hpid"])
            g = groups.setdefault(k_grp, {"kind": "unknown", "label": f"宿主机 PID {a['hpid']}（容器里找不到）",
                                          "rule": None, "top": None, "mb": 0, "n": 0, "names": [], "cwd": None, "chain": [], "gpids": []})
            g["mb"] += a["mb"]
            g["n"] += 1
            if uu:
                group_uuids.setdefault(k_grp, set()).add(uu)
            continue
        top = next((p for p in reversed(ch) if not _shell(ps[p]["args"])), ch[0])
        name = next((p for p in ch if not _spawn(ps[p]["args"])), ch[0])
        kind, label, rule = classify(ps[pid]["args"], "\n".join(ps[p]["args"] for p in ch) + "\n" + (cwd or ""), cfg, _abs_script(ps[pid]["args"], cwd))
        if kind == "keepalive":
            ka_gpu.add(pid)
        g = groups.setdefault(top, {"kind": kind, "label": label, "rule": rule, "top": top, "mb": 0, "n": 0, "names": [], "cwd": cwd,
                                    "chain": [ps[p]["args"][:300] for p in reversed(ch)], "gpids": []})
        g["kind"] = min(g["kind"], kind, key=STATES.index)       # 一组里有实验就算实验
        g["mb"] += a["mb"]
        g["n"] += 1
        if uu:
            group_uuids.setdefault(top, set()).add(uu)
        if pid not in g["gpids"]:                                # 这组的 GPU 进程（容器 PID）：借用前逐个核对保活是不是 ka.sh 管的（borrow.begin）
            g["gpids"].append(pid)
        nm = brief(ps[name]["args"])
        if nm not in g["names"]:
            g["names"].append(nm)
    work = []
    work_uuids = []
    for k_grp, g in groups.items():
        t = ps.get(g["top"]) if g["top"] else None
        w = {**g, "label": g["label"] or (brief(t["args"]) if t else g["label"]), "args": t["args"] if t else None,
             "etime": t["etime"] if t else None, "cpu_s": t["cpu_s"] if t else None, "pid": g["top"] if t else None,
             "mb": round(g["mb"])}
        work.append(w)
        work_uuids.append((w, group_uuids.get(k_grp) or set()))
    work.sort(key=lambda w: (STATES.index(w["kind"]), -w["mb"]))
    w_uu_map = {id(w): us for w, us in work_uuids}
    # 平均值可能四舍五入到零。每张卡都要有至少两条明确的零样本。
    gs = smp["gpus"]
    # 借前探针没有本机绑定任务，空进程表仍要核对整卡占用。
    unacct = unacct_vram(gs, smp["apps"])
    zero_cards = len(gs) if all(card.get("zero") for card in gs) else 0
    g = smp.get("guard")
    if g:                                                # labmon 开的保活还在不在（支持单卡单组与多卡多组，#889）
        pgids = g.get("pgids") or ([g["pgid"]] if g.get("pgid") else [])
        live_pgs = {pg for pg in pgids if any(k in (ps.get(pg) or {}).get("args", "") for k in cfg["keepalive"])}
        g = cast(dict[str, Any], {**g, "running": not g.get("end") and bool(live_pgs)})
        if "pgids" in g and live_pgs:
            live_ord = [pg for pg in pgids if pg in live_pgs]
            ident = _guard_identity(smp.get("p1"), g["t"], live_ord, g.get("identities") or {})
            if ident is not None:
                g["identity"] = ident
            else:
                g.pop("identity", None)
        for w in work:
            w["ours"] = g["running"] and w["kind"] == "keepalive" and w["pid"] in live_pgs
        if g["running"] and g.get("identity") and all(w.get("ours") for w in work) and zero_cards:
            g["zero_cards"] = zero_cards
    # 多卡逐卡空闲、局部冲突与非本看板负载判定（仅当 >= 2 张卡且所有 GPU/进程均带 UUID 时启用，单卡及缺失 UUID 维持整机口径，#889）
    card_idle, card_yield, card_non_ours = None, None, None
    card_ka_uuids: set[str] = set()
    if len(gs) > 1 and not missing_uuid and all(card.get("uuid") for card in gs):
        card_idle, card_yield, card_non_ours = [], [], []
        for card in gs:
            uu, ci = card["uuid"], card["i"]
            on_card = [w for w in work if uu in w_uu_map.get(id(w), ())]
            if not on_card:
                card_idle.append(ci)
            else:
                if all(w.get("kind") == "keepalive" for w in on_card):
                    card_ka_uuids.add(uu)
                has_non_ours = any(not w.get("ours") for w in on_card)
                if has_non_ours:
                    card_non_ours.append(ci)
                if any(w.get("ours") for w in on_card) and has_non_ours:
                    card_yield.append(ci)
    elif len(gs) == 1 and gs[0].get("uuid") and work and all(w.get("kind") == "keepalive" for w in work):
        card_ka_uuids.add(gs[0]["uuid"])
    manual_guard = None
    if not (g or {}).get("running") and zero_cards and work and all(w["kind"] == "keepalive" for w in work):
        p1 = smp.get("p1")
        by_pid = smp.get("ka_groups") or {}
        groups = [by_pid.get(pid) for pid in sorted(ka_gpu)]
        target = None
        if p1 is not None and groups and all(group and group == groups[0] and group[0] > 1 and group[1] >= p1 for group in groups):
            target = [p1, "manual", *cast(list[int], groups[0]), zero_cards]
        signature = target or ["manual", p1, zero_cards, [[pid, by_pid.get(pid)] for pid in sorted(ka_gpu)]]
        manual_guard = {"identity": signature, "target": target}
    # GPU 上只有保活、不是看板登记的：单组记 ka_group，多卡多组（都在同一借用时段起来）记 ka_group.multi 供归还后补登记（#102/#889）
    ka_group = None
    if work and all(w["kind"] == "keepalive" and not w.get("ours") for w in work) and smp.get("btime") and smp.get("tck"):
        grp = sorted({tuple(smp.get("ka_groups", {}).get(pid) or ()) for pid in ka_gpu if len(smp.get("ka_groups", {}).get(pid) or ()) == 2})
        if len(grp) == 1:
            one = grp[0]
            ka_group = {"pgid": one[0], "birth": one[1], "t": round(smp["btime"] + one[1] / smp["tck"])}
        elif len(grp) > 1 and len(gs) > 1:
            ts = [round(smp["btime"] + b / smp["tck"]) for _, b in grp]
            ka_group = {"pgid": grp[0][0], "birth": grp[0][1], "t": min(ts), "t_max": max(ts), "multi": [[pg, b] for pg, b in grp]}
    kinds = {w["kind"] for w in work}
    st = next((k for k in STATES if k in kinds), "idle")
    # 保活：GPU 上认作保活的进程整棵进程树（同 worker 的 proc_tree）。内存扣各进程 PSS（探针的 pss 段；按规则认作保活、探针没读的按 RSS），
    # 同 worker 扣保活的口径（#29：RSS 会把父子共享的页重复相加，扣多了）；CPU 扣 ps 的 %CPU（进程整个生命期的平均，worker 算的是这一段）
    ka = set(proc_tree(ps, ka_gpu))
    ka_cpu = sum(ps[p]["pcpu"] for p in ka) / 100
    ka_mem = sum(smp.get("pss", {}).get(p, ps[p]["rss"]) for p in ka) / GIB
    vt = sum(g["total"] for g in smp["gpus"]) or None
    vr = sum(w["mb"] for w in work if w["kind"] != "keepalive")
    util = round(sum(g["util"] or 0 for g in smp["gpus"]) / len(smp["gpus"]), 1) if smp["gpus"] else None
    ur = util if vr else 0
    cr = max(0.0, smp["cpu"] - ka_cpu) if smp["cpu"] is not None else None
    m = smp["mem"]
    mr = max(0.0, m["used"] - ka_mem) if m else None
    ma = max(0.0, m["anon"] - ka_mem) if m and m["anon"] is not None else None     # 不算页缓存的：给对方留多少按它算（borrow.reserve_for）
    # 可共享的内存也按不算页缓存的（活跃页缓存收得回，读过大文件不算在用；与借用的预留同口径，11-10 急修）；探针没送 anon 时退回含页缓存的
    share = shareable(vr, vt, ur, cr, smp["cpu_quota"], mr if ma is None else ma, m["limit"] if m else None, cfg)
    vscode = any(".vscode-server" in x["args"] for x in ps.values())
    terms = sum(1 for x in ps.values() if re.match(r"sshd: \S+@pts/", x["args"]))
    return {"state": st, "work": work, "gpu_procs_ok": smp.get("gpu_procs_ok", False), "util": util, "util_real": ur, "vram": sum(g["used"] for g in smp["gpus"]), "vram_total": vt,
            "vram_real": vr, "vram_ka": sum(w["mb"] for w in work if w["kind"] == "keepalive"), "cpu": smp["cpu"], "cpu_real": cr,
            "cpu_quota": smp["cpu_quota"], "nproc": smp["nproc"], "mem": m, "mem_real": mr, "mem_anon": ma, "share": bool(share),
            "gpus": [{**{k: g[k] for k in ("i", "uuid", "name", "used", "total", "util")},
                      **({"unacct_busy": True, "unacct_kind": u["kind"], "unacct_mb": u["deduct"]}
                         if (u := unacct.get(g["uuid"])) and u.get("busy") else {}),
                      **({"ka": True} if g.get("uuid") in card_ka_uuids else {})} for g in smp["gpus"]],
            "started": smp["started"], "root": smp["root"], "vscode": vscode, "terms": terms, "guard": g, "manual_guard": manual_guard, "ka_group": ka_group, "mem_ka": ka_mem if m else None,
            **({"card_idle": card_idle} if card_idle is not None else {}),
            **({"card_yield": card_yield} if card_yield else {}),
            **({"card_non_ours": card_non_ours} if card_non_ours else {}),
            "scan": smp.get("scan")}


def shareable(vr: float, vt: float | None, ur: float | None, cr: float | None, cq: float | None, mr: float | None, ml: float | None, cfg: dict) -> bool:
    """可共享（还能给别人并行用）：除保活外的显存、利用率、CPU、内存都低于 [fleet] share 的阈值。探针（analyze）与自用主机（from_worker）共用。
    mr 是收不回的内存（不算页缓存：探针传 mem_anon，自用主机传 worker 的 mem.anon，即 mem_unevictable；没有时退回含页缓存的）。"""
    s = cfg["share"]
    return bool(vt and vr / vt < s["vram"] and (ur or 0) < s["util"]
                and (cr is None or not cq or cr / cq < s["cpu"])
                and (mr is None or not ml or mr / ml < s["mem"]))


def worker_fresh(e: dict | None) -> TypeGuard[dict]:
    """工作台快照里这台主机的 worker 状态新不新鲜（本机在内网、没掉线、有状态且未过 STALE_S）：
    自用主机（fleetboot.mine）与借用中的组内服务器（fleetview.view）共用同一门槛（#174）。"""
    return bool(e and e.get("status") and (e.get("health") or {}).get("state") != "down"
                and e.get("worker_up") and not e.get("lan_off"))


def _gpu_usage(gpus: list[dict], kinds: set[str], vr: float, util: float | None) -> tuple[str, float, float | None]:
    """逐卡补上进程表看不到的占用。差额只计入整机非保活用量，不分摊给任务，也不复用查询失败时的旧值。"""
    active = False
    for g in gpus:
        kind = g.get("unacct_kind")
        vr += g.get("vram_est_mb") or 0
        if kind in UNSPLIT_VRAM:
            kinds.add("job")
        elif kind == "external" or (not kind and g.get("unacct_busy")):
            kinds.add("unknown")
        else:
            continue
        active = True
        vr += g.get("unacct_mb") or 0
    return next((k for k in STATES if k in kinds), "idle"), vr, util if vr or active else 0


def from_worker(st: dict, cfg: dict | None, holder: str | None = None, *, job_owner: str | None = None) -> dict:
    """自用主机与借用中组内服务器的 worker 状态换成与 analyze 同形的样本（使用记录与组内页用），结合进程与逐卡归属，按 STATES 的先后取；
    labmon 的任务与容器里找得到的 labmon 之外的 GPU 进程都算实验（探针：找得到、不是保活的一律算实验），对不回容器的（pid 为空）算未识别，
    命令行含 keep_alive 的算保活（worker 认的字样，同 [fleet] keepalive 的缺省；worker 不 import 本包，另加的字样与规则它不认）。
    只有 CPU 的任务、占位任务不占 GPU，不算实验。CPU 与内存取整个容器的（worker 状态里没有保活进程树单独的量：mem_ka 为 None），只用来判可共享。
    work：GPU 进程归成一组组负载（worker 的任务按任务名一组，保活一组，labmon 之外的每个进程一组），不带 pid（页面上不出「这是保活」：
    worker 认保活不看 [fleet] keepalive）。job_owner：借用中 labmon 任务的兜底归属（路径对不上共享盘时算借用方，对方进程仍归 holder）。
    root：worker 量的容器根盘（info.rootfs：已用、总量、测不测得准、容器私有的 /dev/shm，与探针同形）。
    fleetboot.mine 给平台操作用的 state（有任务在跑就算 job、labmon 之外的一律未识别）是另一回事，不用这个。"""
    info, gp = st.get("info") or {}, st.get("gpu_procs") or []
    is_ka = lambda p: p.get("owner") == "keepalive" or bool(p.get("ka"))  # noqa: E731
    kind = lambda p: "keepalive" if is_ka(p) else "job" if p.get("owner") == "job" or p.get("pid") is not None else "unknown"  # noqa: E731
    kinds = {kind(p) for p in gp}
    gs = info.get("gpus") or []
    vt = sum(g.get("total") or 0 for g in gs) or None
    vr = sum(p.get("mb") or 0 for p in gp if not is_ka(p))
    readings = [g["util"] for g in gs if g.get("util") is not None]
    util = round(sum(readings) / len(readings), 1) if readings else None
    state, vr, ur = _gpu_usage(admission_info(info).get("gpus") or [], kinds, vr, util)
    rocm = has_rocm(info)
    verified = not rocm and not admission_info(info, st.get("gpu_procs_ok")).get("gpu_blocked") and not any(
        g.get("unacct_kind") == "unavailable" for g in gs)
    m = info.get("mem") or {}
    cr, mr = info.get("cpu_used"), m.get("used")
    mu = m.get("anon") if m.get("anon") is not None else mr      # 可共享按不算页缓存的（同 analyze，11-10 急修）
    runs, groups = {j.get("name"): j for j in st.get("running") or []}, {}
    for p in gp:
        k = kind(p)
        pk = p.get("hpid") if p.get("hpid") is not None else p.get("pid")
        key, label = (("job", p.get("job")), p.get("job")) if p.get("owner") == "job" else (("ka",), "保活") if k == "keepalive" \
            else (("p", pk), f"labmon 之外：{p.get('comm') or '进程'}") if k == "job" else (("p", pk), f"宿主机 PID {p.get('hpid')}（容器里找不到）")
        j = runs.get(p.get("job")) if p.get("owner") == "job" else None
        who = (job_owner or holder) if p.get("owner") == "job" else holder
        g = groups.setdefault(key, {"kind": k, "label": label, "mb": 0, "n": 0, "names": [], "cwd": j and j.get("root"),
                                    "etime": round(st["t"] - j["t0"]) if j and j.get("t0") and st.get("t") else None, **({"owner": who} if k == "job" else {})})
        g["mb"] += p.get("mb") or 0
        g["n"] += 1
    work = sorted(({**g, "mb": round(g["mb"])} for g in groups.values()), key=lambda w: (STATES.index(w["kind"]), -w["mb"]))
    return {**({"gpu_backend": "rocm"} if rocm else {}), "state": state, "work": work, "util": util, "util_real": ur, "vram": sum(g.get("used") or 0 for g in gs),
            "vram_total": vt, "vram_real": vr, "vram_ka": sum(p.get("mb") or 0 for p in gp if is_ka(p)),
            "cpu": cr, "cpu_real": cr, "cpu_quota": info.get("cpu_quota"), "nproc": info.get("nproc"), "mem": m or None, "mem_real": mr, "mem_ka": None,
            "share": bool(cfg) and verified and shareable(vr, vt, ur, cr, info.get("cpu_quota"), mu, m.get("limit"), cfg),
            # 各卡带上 worker 的吃满程度（gpu_busy：只有保活时按 0 的近 10 分钟、1 小时平均，#51）：组内页卡片与抽屉上的利用率按它（页面 fUtil、fCardU）；
            # 同步标注逐卡仅保活标志 ka，使多卡混合保活（如 1 忙 3 保活）与探针样本保持同一口径（#889）
            "gpus": [{**{k: g.get(k) for k in ("i", "uuid", "name", "used", "total", "util")},
                      **{k: g[k] for k in ("backend", *UNACCT_FIELDS) if k in g},
                      "busy": (st.get("gpu_busy") or {}).get(g.get("uuid")),
                      **({"ka": True} if (
                          ((st.get("gpu_busy") or {}).get(g.get("uuid")) or {}).get("ka") is not None
                          or (g.get("uuid") and any(p.get("uuid") == g.get("uuid") and is_ka(p) for p in gp)
                              and not any(p.get("uuid") == g.get("uuid") and not is_ka(p) for p in gp))
                      ) else {})} for g in gs],
            "root": info.get("rootfs"), "started": info.get("started")}


# ---------- 记录 ----------
def _event(kind: str, sid: str, msg: str, t: float, who: str | None = None, **extra: object) -> None:
    log_events([{"kind": kind, "host": sid, "who": who, "msg": msg, **extra}], t)


HOUR_NUMS = ("n", "sh", "uj", "vj", "cr", "mr", "nr")     # 小时行（与 bw 里每人一份）的计数；c 是各状态次数


def _add(acc: dict, a: dict | None) -> None:
    for k in HOUR_NUMS:
        acc.setdefault(k, 0)
    k = a["state"] if a else "down"
    acc["n"] += 1
    c = acc.setdefault("c", {})
    c[k] = c.get(k, 0) + 1
    if a:
        acc["sh"] += a["share"]
        if k == "job":
            acc["uj"] += a["util_real"] or 0
            acc["vj"] += a["vram_real"] or 0
        if a["cpu_real"] is not None and a["mem_real"] is not None:
            acc["cr"] += a["cpu_real"]
            acc["mr"] += a["mem_real"]
            acc["nr"] += 1


def _roll_hour(sid: str, st: dict, t: float) -> None:
    """整点落历史：st 里的累计已不是 t 这一小时的，就写进 hours/<id>.jsonl 并从 st 去掉。一台一小时只有一行。
    _hour 每次计样本前调；清单里删掉的服务器（关机删登记）没有样本，_tick 每轮替它调（#632）。"""
    acc = st.get("acc")
    if acc and acc["h"] != int(t // 3600 * 3600):
        append_row(state_dir() / "hours" / f"{sid}.jsonl", acc, HOURS_KEEP, t)
        st.pop("acc")


def _merge_acc(dst: dict, src: dict) -> None:
    """同一台同一小时的两份累计合成一份：数值相加，按人拆的 bw 与各状态计数 c 逐层相加；h、holder 留 dst 的。"""
    for k, v in src.items():
        if isinstance(v, dict):
            _merge_acc(dst.setdefault(k, {}), v)
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and k != "h":
            dst[k] = dst.get(k, 0) + v


def _take_acc(sid: str, st: dict, acc: dict, t: float) -> None:
    """把这台在另一处记的累计接过来（组内服务器的 state.json 与自用主机的 mine.json 之间，换给自己、自用主机换给别人时同一个 id 换了地方，#632）：
    同一小时的合成一份，不同小时的早的那份照常整点写出、晚的接着用。一台一小时只留一份、只写一行。"""
    cur = st.get("acc")
    if not cur:
        st["acc"] = acc
    elif cur["h"] == acc["h"]:
        _merge_acc(cur, acc)
    else:
        old, st["acc"] = sorted((cur, acc), key=lambda x: x["h"])
        _roll_hour(sid, {"acc": old}, t)


def _hour(st: dict, s: dict, a: dict | None, t: float, by: str | list[str] | None = None) -> None:
    """计入当前小时；进了新的一小时就把上一小时写进 hours/<id>.jsonl（_roll_hour）。a 为 None 是掉线。
    by：借用中（单人）或公共固定机此刻在跑 GPU 实验的人（多人列表），这次样本另计进 acc["bw"][人]（行的总数照旧是整台的；按人统计时这部分算给对应的人，见 fleetview._parts）。"""
    _roll_hour(s["id"], st, t)
    acc = st.get("acc")
    if not acc:
        acc = {"h": int(t // 3600 * 3600), "holder": s.get("holder"), "c": {}}
    acc["holder"] = s.get("holder")
    _add(acc, a)
    if by:
        names = [by] if isinstance(by, str) else list(by)
        for name in names:
            if name:
                _add(acc.setdefault("bw", {}).setdefault(name, {}), a)
    st["acc"] = acc


def record_mine(xs: list[dict], t: float, cfg: dict) -> None:
    """自用主机记进使用记录（每轮全局采集后调）：xs 是 fleetboot.mine 给了快照的各行。掉线记掉线；没有新鲜样本的（本机不在内网、
    worker 状态过期或停了）不记，等同探针的“没探到”。当前小时的累计在 mine.json（_tick 会删掉 state.json 里不在 [[fleet.servers]] 的键）；
    同一个 id 在两处换了地方（换给自己、自用主机换给别人）这里把累计接过来合成一份（_take_acc），归还了不再用的整点写出后去掉（#632）。
    逐次样本 series/<id>.jsonl 与探针同形（_series_row），每台每 interval 最多一行（与探针同样的密度；上次写的时刻记在 series_t），
    组内页抽屉的曲线读它；小时行照旧每轮记。"""
    mine_ids = {x["id"] for x in xs}
    xs = [x for x in xs if x.get("sample") or x.get("state") == "down"]
    sf, mf = state_file("state.json"), state_file("mine.json")
    if not xs and not mf.exists():
        return
    with file_lock(state_dir() / "lock"):
        sts, fsts = load_json(mf, {}), _load_state()
        fleet_ids = {s["id"] for s in cfg["servers"]}
        moved = False
        for k in list(sts):                          # 不再是自用主机的：同一个 id 成了组内服务器的，累计交给 state.json；都不是的（已归还），整点写出后去掉
            if k in mine_ids:
                continue
            acc = sts[k].pop("acc", None)
            if acc and k in fleet_ids:
                _take_acc(k, fsts.setdefault(k, {}), acc, t)
                moved = True
            elif acc:
                sts[k]["acc"] = acc
                _roll_hour(k, sts[k], t)
            if not sts[k].get("acc"):
                sts.pop(k)
        for k in mine_ids & set(fsts):               # 组内服务器换给自己、同一个 id 接成自用主机：_tick 留着的这一小时累计接过来
            if acc := fsts[k].pop("acc", None):
                _take_acc(k, sts.setdefault(k, {}), acc, t)
                moved = True
            if not fsts[k]:
                fsts.pop(k)
        for x in xs:
            st, a = sts.setdefault(x["id"], {}), None if x.get("state") == "down" else x["sample"]
            _hour(st, x, a, t, by=x.get("by"))
            if t - st.get("series_t", 0) >= cfg["interval"]:
                append_row(state_dir() / "series" / f"{x['id']}.jsonl", _series_row(a, t), SERIES_KEEP, t)
                st["series_t"] = round(t)
        save_json(mf, sts)
        if moved:
            save_json(sf, fsts)


def accs() -> dict:
    """各台当前小时还没写进 hours 的累计：{id: acc}（组内服务器在 state.json，自用主机在 mine.json）。"""
    return {k: v["acc"] for d in (load_json(state_file("mine.json"), {}), _load_state()) for k, v in d.items() if v.get("acc")}


def _brief_work(a: dict, but_ours: bool = False) -> str:
    """GPU 上在跑什么（给记录、提示看）：缺省不算保活；but_ours 时只去掉 labmon 开的那个保活（这人自己的保活也算）。"""
    w = [x for x in a.get("work", []) if (not x.get("ours") if but_ours else x["kind"] != "keepalive")]
    return "、".join(f"{x['label']}" for x in w[:2]) + (f" 等 {len(w)} 组" if len(w) > 2 else "")


def _link_silenced(s: dict, t: float) -> bool:
    from . import maint
    from .config import fleet_host_id, maintenance_hosts
    paused = maintenance_hosts(draining=True)
    return bool(maint.until(t) or s["id"] in paused or (paused and fleet_host_id(s) in paused))


def record(s: dict, raw: str | None, err: str | None, cfg: dict, st: dict, t: float, *, suppress_up: bool = False) -> list[str]:
    """一次探测的结果：更新这台的状态、写曲线与小时累计、记事件。返回要弹通知的消息（只有掉线与恢复；suppress_up 时仅记 fleet_up 事件、不返恢复推送）。"""
    from . import fleetops as FO

    if err == L.SSH_BUSY:
        # 只推进轮询，缺样打断连续空闲证据，保留上次实测时间和连通计数。
        st.update(ssh_busy_at=t, error=err, idle_since=None)
        st.pop("idle_cards", None)
        st.pop("guard_zero", None)
        return []
    st.pop("ssh_busy_at", None)
    out, prev = [], st.get("last")
    st["last"] = t
    a = None
    if raw is not None:
        try:
            a = analyze(parse(raw), cfg)
        except Exception as x:  # noqa: BLE001 — 解析出错当作这次没探到，不影响别的服务器
            err = notice("probe_parse_err", reason=x)
    sc = a.pop("scan", None) if a else None
    # sc 只会从非空样本取出。
    if sc and cast(dict, a)["started"] and cast(dict, a).get("root"):      # 顺带扫了路径（scan_due）：存下，不进样本
        st["wrote"] = _wrote(sc, cast(dict, a), st.get("wrote"), t)
    label = f"{s['holder']}（{s['id']}）"
    if a is None:
        st["error"] = err
        st["idle_since"] = None
        st.pop("idle_cards", None)
        step = link_step(cast("LinkState", st), False, t)
        maintenance = step in ("down", "retry") and _link_silenced(s, t)
        if step == "down" or (step == "retry" and not maintenance):
            from .config import fleet_host_id
            last_ok = (st.get("sample") or {}).get("t") if isinstance(st.get("sample"), dict) else None
            if FO.host_op_grace(s["id"], fid=fleet_host_id(s), now=t, last_ok=last_ok) is None:
                boots = load_json(state_file("boot.json"), {})
                boot_rec = boots.get(s["id"]) if isinstance(boots, dict) else None
                end = lease_end(st, cfg, boot_rec=boot_rec)
                why = notice("expired") if end and t >= end - 3600 else notice("connection_error", error=err)
                st["down"] = why
                msg = down_notice(label, st["since"], why)
                if step == "down":
                    _event("fleet_down", s["id"], msg, t, s["holder"])
                quiet = link_quiet(cast("LinkState", st), step, maintenance)
                if not quiet and not FO.host_fault(s["id"]):
                    out.append(msg)
    else:
        FO.clear_host_fault(s["id"])
        if link_step(cast("LinkState", st), True, t, prior_ok=suppress_up) == "up":
            msg = up_notice(label, t - st["since"])
            _event("fleet_up", s["id"], msg, t, s["holder"])
            if not link_quiet(cast("LinkState", st), "up", _link_silenced(s, t)) and not suppress_up:
                out.append(msg)
        if a["started"] and st.get("started") != a["started"]:
            st.pop("guard_repair_at", None)
        ev = container_step(cast("LinkState", st), a["started"], label)
        if ev:
            log_events([{"host": s["id"], "who": s["holder"], **ev}], t)
        st["error"] = None
        if not st.get("down"):
            st["since"] = None
        seen = st.setdefault("seen", [])
        for w in a["work"]:
            if w["kind"] == "unknown" and w["label"] not in seen:     # 未识别的只记事件，不弹通知
                seen.append(w["label"])
                _event("fleet_unknown", s["id"], f"{label} 有未识别的 GPU 进程：{w['label']}（{w['mb'] / 1024:.1f} GiB）", t, s["holder"])
        st["seen"] = seen[-50:]
        if a["state"] == "job" and not borrowed(s):    # 借着期间 GPU 上的是我们的任务：last_job 只记主人的（算力池按它判主人空闲了多久，#25）
            st["last_job"] = t
        # 连着空闲从哪次探测起（保活守护按它计时）；两次探测隔得太久（看板停过、离开内网）就从这次重新算
        fresh_gap = bool(prev and t - prev <= 2.5 * cfg["interval"])
        keep = a["state"] == "idle" and fresh_gap
        st["idle_since"] = (st.get("idle_since") if keep else None) or round(t) if a["state"] == "idle" else None
        if a.get("card_idle") is not None:
            old_ic = (st.get("idle_cards") or {}) if fresh_gap else {}
            non_ours = set(a.get("card_non_ours") or ())
            # 若任一原先空闲的卡刚出现真实非本看板保活的新进程（基于 analyze 逐卡 on_card 精确判定），
            # 重置其余闲卡计时，防止多卡模型并行加载期撞上旧阈值被立即起保活，且看板自开保活绝不误清零其余闲卡计时（#889）
            if old_ic and any(str(k).isdigit() and int(k) in non_ours for k in old_ic):
                old_ic = {}
            ic = {str(ci): old_ic.get(str(ci)) or round(t) for ci in a["card_idle"]}
            if ic:
                st["idle_cards"] = ic
            else:
                st.pop("idle_cards", None)
        else:
            st.pop("idle_cards", None)
        g = a.get("guard") or {}
        if (g.get("end") or {}).get("how") == "yield" and st.get("guard_logged") != g["end"]["t"]:     # 服务器上盯着的那段时间里让出的
            st["guard_logged"] = g["end"]["t"]
            _event("guard_yield", s["id"], f"{label} 上有了 {_brief_work(a, True) or '别的 GPU 进程'}，{g.get('by') or '看板'}开的保活已让出", t, s["holder"])
        elif g.get("last_yield") and st.get("guard_logged") != g["last_yield"]["t"]:
            st["guard_logged"] = g["last_yield"]["t"]
            _event("guard_yield", s["id"], f"{label} 卡 {g['last_yield']['gpus']} 上有了 {_brief_work(a, True) or '别的 GPU 进程'}，{g.get('by') or '看板'}在对应卡开的保活已让出", t, s["holder"])
        st["sample"] = {**a, "t": round(t, 3)}
    _guard_track(s, st, cfg, t, a, prev)
    if a is not None or st.get("down"):              # 连不上但还没判掉线的那次不计，免得网络抖一下就记成掉线
        # 探针没有本机绑定信息。只补使用记录，不改保活守护与平台操作读的进程状态。
        if a and any(g.get("unacct_busy") for g in a["gpus"]):
            state, vr, ur = _gpu_usage(a["gpus"], {a["state"]}, a["vram_real"], a["util"])
            a = dict(a, state=state, vram_real=vr, util_real=ur, share=False)
        _hour(st, s, a, t, borrower(s, cfg) if borrowed(s) else None)
        append_row(state_dir() / "series" / f"{s['id']}.jsonl", _series_row(a, t, borrowed(s)), SERIES_KEEP, t)
    return out


def _series_row(a: dict | None, t: float, bw: bool = False) -> dict:
    """series/<id>.jsonl 的一行（探针与自用主机共用）：a 为 None 是掉线。bw：借用中，用量里有我们的（算给对方的预留时不取）。"""
    row = {"t": round(t), "st": a["state"] if a else "down", **({"bw": 1} if bw else {})}
    if a:
        r2 = lambda v: round(v, 2) if v is not None else None  # noqa: E731
        m = a.get("mem")
        row.update(u=a["util"], ur=a["util_real"], v=a["vram"], vr=a["vram_real"], vt=a["vram_total"], c=a["cpu"], cr=a["cpu_real"],
                   cq=a["cpu_quota"], m=r2(m["used"]) if m else None, ml=r2(m["limit"]) if m else None, mr=r2(a["mem_real"]),
                   ma=r2(a.get("mem_anon")), sh=a["share"], mk=r2(a.get("mem_ka")))
    return row


# ---------- 保活守护 ----------
def guard_on(s: dict, cfg: dict) -> bool:
    """这一台开没开保活守护：清单里写了 guard 就照它，没写的公用池开、专用池关。"""
    return bool(s["guard"]) if "guard" in s else s["pool"] not in cfg["private_pools"]


def _guard_stall(a: dict) -> dict | None:
    """这一轮样本里的空转身份（采样计时与决策共用一份）：看板登记的保活、所有卡都为零（zero_cards），或用户自行开启的（manual_guard）。"""
    g = a.get("guard") or {}
    if g.get("zero_cards"):
        identity = [*g["identity"], g["zero_cards"]]
        # 服务器上盯着的那段（until 之前）归远端看门狗管，过了才由探测重开
        return {"identity": identity, "target": identity, "at": g["until"]}
    return a.get("manual_guard")


def _guard_track(s: dict, st: dict, cfg: dict, t: float, a: dict | None, prev: float | None) -> None:
    """保存这一轮连续零利用率的起点。新容器、进程、卡数、缺样或任何活动都打断旧证据。
    停了没开成的缺口（guard_gap）只在见到肯定的变化时清：换了容器、GPU 上有了负载、借用中、关了守护；没探到的那次不动它。"""
    gap = st.get("guard_gap")
    if gap and (borrowed(s) or is_promoted_fleet(s) or not guard_on(s, cfg) or a and (a["state"] != "idle" or a["started"] != gap.get("container"))):
        st.pop("guard_gap")
    stall = _guard_stall(a or {})
    if not stall or borrowed(s) or is_promoted_fleet(s) or not guard_on(s, cfg):
        st.pop("guard_zero", None)
        return
    z = st.get("guard_zero") or {}
    identity = stall["identity"]
    if z.get("identity") != identity or z.get("container") != cast(dict, a)["started"] or prev is None or not 0 <= t - prev <= 2.5 * cfg["interval"]:
        st["guard_zero"] = {"identity": identity, "container": cast(dict, a)["started"], "since": t}


def _guard_repair(st: dict, stall: dict, t: float, managed: bool) -> dict | None:
    """空转的那一次判定（看板登记的与用户自行开启的共用）：同一保活的连续有效样本满 GUARD_ZERO_S 才作数，不到返回 None。
    作数时返回同一种形状 {act, status, fail, at, since, identity, why} 里用得上的几项：act 是 repair（重开）、warn（认不了归属，只提醒）
    或没有（退避中）；status、fail 是上次没成的那条。尝试过重开隔 GUARD_RETRY_S 再试，停了没开成（guard_gap）的不等。
    managed：这台配了保活脚本（只对用户自行开启的有意义：看板登记的本来就是经它开的）。"""
    z = st.get("guard_zero")
    if not z or z.get("identity") != stall["identity"] or t < stall.get("at", 0) or t - z["since"] < GUARD_ZERO_S:
        return None
    warning, target = z.get("warning"), stall["target"]
    shown = warning or st.get("guard_fail")
    out = {"status": "fail", "fail": shown} if shown else {}
    if not target or not managed:
        return out if warning else {"act": "warn", "why": "无法确认唯一的保活进程组" if managed else "未配置这台的保活脚本"}
    at = 0 if st.get("guard_gap") else st.get("guard_repair_at", t - GUARD_RETRY_S) + GUARD_RETRY_S
    if t < at:
        return {**out, "at": at} if out else None
    return {**out, "act": "repair", "since": z["since"], "identity": target}


def guard_state(s: dict, st: dict, cfg: dict, t: float, busy: bool = False) -> dict:
    """保活守护的判定（唯一一处）：这一台现在怎样、要不要动手。页面的状态与 guard_act 都取它。
    status：ours（labmon 开的保活在跑）、wait（GPU 连着空闲，计时中）、fail（上次没开成，隔一阵再试）、
    busy（有人在用，或在做平台操作）、off（没开守护）、down（掉线、上次没探到）、borrowed（借来在用：保活由 worker 停启，守护不管）、
    worker（自用主机，fleetboot.mine 的行：保活一直由 worker 停启，守护从来不管它；#58 以前它的行没有 guard，页面当作没探到）。
    since：GPU 连着空闲从几点起（没开守护的也给，页面写现状）。
    act：yield（服务器上盯的时间已过，有了别的负载；关了守护也照样让）；repair（保活持续空转）、warn（自行开启的保活空转但无法核实）；
    start（空闲满 guard_idle_min 分钟，或上次重开停了旧的、新的没开成：gap，下次探测直接开）。
    按这个顺序判一次：让路 → 关守护、平台操作 → 空转 → 停了没开成 → 空闲计时。"""
    if s.get("mine") or is_promoted_fleet(s):
        return {"on": False, "status": "worker"}
    a, on = st.get("sample") or {}, guard_on(s, cfg)
    if borrowed(s):
        return {"on": on, "status": "borrowed"}
    if st.get("down") or st.get("error") or not a:
        return {"on": on, "status": "down"}
    g, work = a.get("guard") or {}, a.get("work") or []
    reg = {"on": on, "status": "ours", "t": g["t"], "by": g.get("by"), "until": g["until"]} if g.get("running") else None
    ours = reg if any(w.get("ours") for w in work) else None          # 看板开的保活占着 GPU
    card_yield = a.get("card_yield") or []
    if reg and t >= g["until"] and not busy:
        if card_yield:                                                # 多卡仅让出冲突卡的看板保活，不撤其余闲卡（#889）
            return {**(ours or {"on": on, "status": "busy"}), "act": "yield", "what": _brief_work(a, True), "gpus": list(card_yield)}
        if a.get("card_idle") is None and any(not w.get("ours") for w in work):
            return {**(ours or {"on": on, "status": "busy"}), "act": "yield", "what": _brief_work(a, True)}
    ad = None if busy else _adopt_due(s, st, a)
    if ad:                                            # 关了守护也认：保活是 labmon 借用期间开的，登记了才有人替对方让路（#102）
        return {"on": on, "status": "busy", **ad}
    if not on:
        return ours or {"on": on, "status": "off", "since": st.get("idle_since")}
    if busy:
        return ours or {"on": on, "status": "busy", "why": "在做平台操作"}
    stall = _guard_stall(a)
    rep = _guard_repair(st, stall, t, stall is not a.get("manual_guard") or bool(ka_cmd(s, cfg))) if stall else None
    if rep:
        return {**(reg or {"on": on, "status": "busy"}), **rep}
    gap = st.get("guard_gap")
    if gap and not reg and a.get("state") == "idle":
        return {"on": on, "status": "fail", "fail": st.get("guard_fail") or gap, "since": gap["t"], "at": gap["t"], "act": "start"}
    # 多卡部分闲卡补开保活（闲哪张保哪张，#889）：不因他卡有实验或已有部分卡在保活而漏管其余长期空闲卡
    fail = st.get("guard_fail")
    ic = st.get("idle_cards") if a.get("card_idle") is not None else None
    if ic and a.get("state") != "idle":
        due_gpus = sorted(int(k) for k, ts in ic.items() if str(k).isdigit() and t >= ts + cfg["guard_idle_min"] * 60)
        if due_gpus and not (fail and t - fail["t"] < GUARD_RETRY_S):
            c_since = min(ic[str(ci)] for ci in due_gpus)
            return {**(ours or {"on": on, "status": "busy"}), "since": c_since, "at": c_since + cfg["guard_idle_min"] * 60, "act": "start", "gpus": due_gpus}
    if ours:
        return ours
    if reg and not work and st.get("guard_zero"):     # 自己登记的进程还在、没占 GPU：等齐样本后重开，免得普通 start 反复收到“已经在跑”
        return {"on": on, "status": "busy", "why": "保活进程尚未占用 GPU"}
    since = st.get("idle_since")
    if a.get("state") != "idle" or not since:
        return {"on": on, "status": "busy"}
    out = {"on": on, "since": since, "at": since + cfg["guard_idle_min"] * 60}
    if fail and t - fail["t"] < GUARD_RETRY_S:
        return {**out, "status": "fail", "fail": fail, "at": fail["t"] + GUARD_RETRY_S}
    return {**out, "status": "wait", **({"act": "start"} if t >= out["at"] else {})}


def _adopt_due(s: dict, st: dict, a: dict) -> dict | None:
    """还掉以后补登记（#102/#889）：这台借过又还了（borrow_returned），GPU 上只有保活进程组、看板没登记、组长在上次借用期间
    （前后各留 60 秒）起来，这个身份还没试过（st 的 guard_adopt）。是就给 adopt 动作：fleet_guard.sh 在现场按 ka.sh 的
    事件日志核对是不是这台的 worker 拉起的，认得出才登记成看板的保活。不是借用期间起来的（对方自己的）不动。"""
    kg = a.get("ka_group")
    since, back = parse_time(s.get("borrow_since")), parse_time(s.get("borrow_returned"))
    t_hi = kg.get("t_max", kg["t"]) if kg else None
    if not (kg and since and back) or not (since - 60 <= kg["t"] and cast(float, t_hi) <= back + 60):
        return None
    key = kg["multi"] if kg.get("multi") else [kg["pgid"], kg["birth"]]
    if (st.get("guard_adopt") or {}).get("key") == key:
        return None
    return {"act": "adopt", "identity": key, "span": [round(since), round(back)]}


def ka_env(s: dict) -> str:
    """一台组内服务器上保活的配置 ka.env 在哪（借来时 worker 用的那份：主机模板的 ka_bin，没写是 worker_home/keepalive/bin，同 worker 的 KA_BIN）。"""
    hf = hosts_file()
    h = host_defaults(guest_host(s, _read_toml(hf).get("hosts", []) if hf.exists() else []))
    return (h.get("ka_bin") or h["worker_home"].rstrip("/") + "/keepalive/bin").rstrip("/") + "/ka.env"


def ka_adopt(s: dict, cfg: dict, since: float, until: float, mine: dict | None = None, ssh_fn: SSH | None = None) -> tuple[str, str]:
    """把卡上借用期间这台 worker 开的保活登记成看板的保活（fleet_guard.sh 的 adopt：不动进程，现场核对身份；borrow.finish 与补登记共用，#102/#889）。
    mine：worker 状态的 keepalive.mine（单卡 {g, born}，多卡另带 by_gpu），有就按它认，没有就按 ka.sh 的事件日志认。返回 (ok | no | unsure | busy | fail | ssh, 说明)。"""
    ident = []
    if mine and isinstance(mine.get("by_gpu"), dict) and mine["by_gpu"]:
        items = [f"{k}:{v['g']}:{v['born']}" for k, v in sorted(mine["by_gpu"].items(), key=lambda kv: int(kv[0]))
                 if str(k).isdigit() and isinstance(v, dict) and v.get("g") and v.get("born") is not None]
        if items:
            ident = ["multi", ",".join(items)]
    elif mine and mine.get("g") and mine.get("born") is not None:
        ident = [mine["g"], mine["born"]]
    return _guard_run(s, cfg, ["adopt", int(cfg["guard_watch_min"] * 60), "借用归还", ka_env(s), "labmon-worker:" + str(s["id"]),
                               round(since), round(until), *ident], ssh_fn)


def ka_cmd(s: dict, cfg: dict) -> str | None:
    """这一台开、停保活的命令（唯一一处）：服务器自己写的优先，否则 [fleet] 段的；都没写是 None。"""
    return s.get("keepalive_cmd") or cfg.get("keepalive_cmd")


def _guard_run(s: dict, cfg: dict, args: list[str | int], ssh_fn: SSH | None = None) -> tuple[str, str]:
    """在这一台上跑 fleet_guard.sh（一条 ssh，脚本经标准输入送去）。返回 (ok | busy | fail | unmanaged | gap | ssh, 说明)：
    gap 是重开时停了旧的、新的没开成，ssh 是连不上。"""
    cmd = ka_cmd(s, cfg)
    if not cmd:
        return "fail", "[fleet] 没写 keepalive_cmd"
    rc, out, err = (ssh_fn or ssh)(s, "bash -s -- " + shlex.join([cast(str, args[0]), cmd, *map(str, args[1:])]), input=GUARD.read_text(encoding="utf-8"), timeout=120)
    res, note = ((out.strip().splitlines() or [""])[-1].split(None, 1) + ["", ""])[:2]
    if res in ("ok", "busy", "fail", "unmanaged", "gap", "no", "unsure"):
        return res, note
    tail = (err or out).strip().splitlines()
    return ("ssh" if rc == 255 else "fail"), tail[-1] if tail else f"退出码 {rc}"


def ka_start(s: dict, cfg: dict, by: str, ssh_fn: SSH | None = None, gpus: list[int] | None = None) -> tuple[str, str]:
    """在这一台上开保活（守护、手动、续租后都走这里；gpus 可选指定多卡空闲卡号列表，#889）：已在跑不重开（ok already）、GPU 上还有进程不开（busy N）、
    开了（ok start 进程组）以后在服务器上盯 guard_watch_min 分钟，有实验上来就让出。by：谁开的，记在服务器上。"""
    extra = [",".join(str(int(i)) for i in gpus)] if gpus else []
    return _guard_run(s, cfg, ["start", int(cfg["guard_watch_min"] * 60), by, *extra], ssh_fn)


def ka_stop(s: dict, cfg: dict, why: str, ssh_fn: SSH | None = None, gpus: list[int] | None = None) -> tuple[str, str]:
    """停掉 labmon 在这一台上开的（或指定卡上的，#889）保活（进程组对得上才停）：ok stopped / ok gone（已经不在）/ ok notours（不是我们开的）。"""
    extra = [",".join(str(int(i)) for i in gpus)] if gpus else []
    return _guard_run(s, cfg, ["stop", why, *extra], ssh_fn)


def guard_act(s: dict, st: dict, cfg: dict, t: float, busy: bool, ssh_fn: SSH | None = None) -> tuple[str | None, list[str]]:
    """探完一台后按 guard_state 开、重开或让出。返回 (动作, 要弹的通知：只有没开成，连着失败只弹一次；停了没开成的每次都弹)。"""
    g = guard_state(s, st, cfg, t, busy)
    label = f"{s['holder']}（{s['id']}）"
    act = g.get("act")

    def warn(why: str) -> tuple[None, list[str]]:
        zero = st["guard_zero"]
        if zero.get("warning"):
            return None, []
        msg = f"{label} 保活空转：自开保活持续空转（{why}），核对保活脚本"
        zero["warning"] = {"msg": msg}
        _event("guard_fail", s["id"], msg, t, s["holder"])
        return None, [msg]

    if act == "warn":
        return warn(g["why"])
    if act == "adopt":
        res, note = ka_adopt(s, cfg, *g["span"], ssh_fn=ssh_fn)
        if res in ("busy", "ssh"):                   # GPU 上有别的进程、查不到、连不上：下次探测再看
            return None, []
        st["guard_adopt"] = {"key": g["identity"], "t": round(t), "res": res}   # 同一个身份只试一次
        if res == "ok":
            if note.startswith("adopt"):
                _event("guard_adopt", s["id"], f"{label} 卡上的保活是借用期间 labmon 的 worker 开的，已登记成看板的保活"
                       f"（盯 {cfg['guard_watch_min']} 分钟，之后靠探测：有实验上来就让出）", t, s["holder"])
            return "adopt", []
        if res == "no":                              # 没有保活了、有几个、不是借用期间起来的：就是对方的，不动
            return None, []
        msg = f"{label} 保活未接管：借用期间起的保活未登记成看板保活（{note}），{s['holder']} 跑实验时不会自动停，需核对"
        _event("guard_fail", s["id"], msg, t, s["holder"])
        return None, [msg]
    if act in ("start", "repair"):
        repair = act == "repair"

        def delay(why: str) -> tuple[None, list[str]]:
            key = [act, g["since"]]
            deferred = st.get("guard_delay") or {}
            if deferred.get("key") != key:
                deferred = st["guard_delay"] = {"key": key, "reasons": []}
            if why not in deferred["reasons"]:
                deferred["reasons"].append(why)
                _event("guard_delay", s["id"], f"{label} 延后{'重开' if repair else '开'}保活：{why}，下次探测再看", t, s["holder"])
            return None, []

        manual = repair and g["identity"][1] == "manual"
        if repair:
            res, note = _guard_run(s, cfg, ["repair", int(cfg["guard_watch_min"] * 60), "守护", *g["identity"]], ssh_fn)
            if res != "busy":
                st["guard_repair_at"] = round(t)
        else:
            res, note = ka_start(s, cfg, "守护", ssh_fn, gpus=g.get("gpus"))
        if res == "busy":
            return delay(note if repair and not note.isdecimal() else "启动前复查时 GPU 上又有了进程")
        gap = st.pop("guard_gap", None)            # 有它的这次是“停了没开成”之后的那一次快速再试：真试了就只给这一次
        if res == "unmanaged":
            return warn(note)
        st.pop("guard_delay", None)
        if res == "ok":
            st.pop("guard_fail", None)
            if note.startswith("start"):
                minutes = round((t - g["since"]) / 60)
                if gap:
                    msg = f"{label} 上次停了空转的保活、新的没开起来，守护这次{'重开' if repair else '补开'}了保活"
                elif manual:
                    msg = f"{label} 连着 {minutes} 分钟没测到 GPU 活动，守护已停掉自行开启的空转保活并开启看板保活"
                elif repair:
                    msg = f"{label} 连着 {minutes} 分钟没测到 GPU 活动，守护重开了空转的保活"
                elif g.get("gpus"):
                    gs_s = ",".join(str(i) for i in g["gpus"])
                    msg = f"{label} 卡 {gs_s} 连着空了 {minutes} 分钟，守护开了保活"
                else:
                    msg = f"{label} 的 GPU 连着空了 {minutes} 分钟，守护开了保活"
                _event("guard_restart" if repair or gap else "guard_start", s["id"],
                       f"{msg}（盯 {cfg['guard_watch_min']} 分钟，有实验上来就让出）", t, s["holder"])
                return "start", []
            return "already", []                   # 探完才出现的保活也要刷新样本，不另记一条启动
        if res == "gap" and not gap:               # 旧的停了、新的没开成：GPU 上此刻没有保活，下次探测直接再开（不等空闲计时与退避）
            why = f"停掉了{'自行开启的' if manual else ''}空转保活，新的没开起来：{note}"
            st["guard_gap"] = {"t": round(t), "msg": why, "container": (st.get("sample") or {}).get("started")}
            st["guard_fail"] = {"t": round(t), "msg": why}
            msg = f"{label} 保活中断：{why}"
            _event("guard_fail", s["id"], msg + "（下次探测直接再开）", t, s["holder"])
            return "fail", [msg]
        first = "guard_fail" not in st
        st["guard_fail"] = {"t": round(t), "msg": note}
        msg = f"{label} {'重开' if repair else '开'}保活失败：{note}"
        _event("guard_fail", s["id"], msg + f"（{GUARD_RETRY_S // 60} 分钟后再试）", t, s["holder"])
        return "fail", [msg] if first else []
    if g.get("act") == "yield":
        res, note = ka_stop(s, cfg, g["what"], ssh_fn, gpus=g.get("gpus"))
        gs_tag = f"卡 {','.join(str(i) for i in g['gpus'])} " if g.get("gpus") else ""
        if res == "ok" and note == "stopped":
            _event("guard_yield", s["id"], f"{label} {gs_tag}上有了 {g['what']}，停掉了{g.get('by') or '看板'}开的保活", t, s["holder"])
            return "yield", []
        if res != "ok":
            _event("guard_fail", s["id"], f"{label} {gs_tag}上有了 {g['what']}，没能停掉{g.get('by') or '看板'}开的保活：{note}", t, s["holder"])
    return None, []


def guard_conf(cfg: dict | None) -> dict:
    """页面上「保活守护」要的设置：空闲多久开、开后盯多久（每台开没开在各台的 guard_state 里）。"""
    if not cfg:
        return {}
    return {"idle_min": cfg["guard_idle_min"], "watch_min": cfg["guard_watch_min"]}


def set_guard(sid: str | None = None, on: bool | None = None, idle_min: int | str | None = None, watch_min: int | str | None = None) -> None:
    """页面上改保活守护：某一台开或关（写进它的 [[fleet.servers]] 块），或空闲多久开、开后盯多久（写进 [fleet]）。改动进记录。"""
    cfg = conf() or {}
    if sid is not None:
        s = next((x for x in cfg.get("servers", []) if x["id"] == sid), None)
        if not s:
            raise ConfigError(f"组内服务器里没有 {sid}")
        set_fleet_keys({"guard": bool(on)}, f"{'打开' if on else '关掉'} {s['holder']}（{sid}）的保活守护", sid=sid)
        return
    keys = {}
    for k, v, lo, hi, name in (("guard_idle_min", idle_min, cfg.get("interval", 600) // 60, 24 * 60, "空闲多久开"),
                               ("guard_watch_min", watch_min, 0, 60, "开后盯多久")):
        if v is None:
            continue
        try:
            v = int(v)
        except (TypeError, ValueError):
            raise ConfigError(f"{name}要写整数分钟") from None
        if not lo <= v <= hi:
            raise ConfigError(f"{name}要在 {lo}–{hi} 分钟之间")
        keys[k] = v
    if keys:
        set_fleet_keys(keys, "改保活守护的时间")


def set_member_manage(sid: str, on: bool, by: str, *, stop_fn: Callable[[str], tuple[int, str]] | None = None,
                      clear_relaunch_fn: Callable[[str], None] | None = None,
                      clear_stopped_fn: Callable[[str], tuple[bool, str]] | None = None) -> dict:
    """单台组员服务器一键切换「接入调度 / 仅监控（停 worker）」（#224/#236，POST /api/fleet/manage 调用）：
    - 过 lease.need 主备守门；
    - 仅适用于已开通看板账号、未在 [[hosts]] 显式配置且未借出的 [[fleet.servers]]；
    - 严格与 worker 代码部署分离：本路由绝不上传或替换 worker 代码（代码推送与升级仍仅限管理员在内网经 /api/worker/start 执行）；
    - 切为仅监控（on=False）：先尝试经 stop_managed_worker 停掉该台 worker（仅停进程并记 auto:monitor 标记，在跑任务继续跑完；连不上不阻塞退出），再落盘 manage = false；
    - 切回接入调度或恢复拉起（on=True）：清除 manage 键恢复默认自动接入，清 relaunch 冷却与已下发缓存，并尽力清除远端/共享盘 hosts/<id>/stopped 停用标记，
      交由主服务后台 overview.relaunch 按已部署代码自动拉起。"""
    LS.need("切换服务器接入调度")
    if not isinstance(on, bool):
        raise ConfigError("on 参数须为 true（接入调度）或 false（仅监控）")
    hf = hosts_file()
    if not hf.exists():
        raise ConfigError("主机清单不存在")
    raw = _read_toml(hf)
    hosts_raw = [dict(h) for h in raw.get("hosts") or []]
    cfg = conf(hf) or {}
    s = next((x for x in cfg.get("servers", []) if x["id"] == sid), None)
    if not s:
        raise ConfigError(f"组内服务器里没有 {sid}")
    ms = member_manage_state(s, hosts_raw)
    if ms["hosted"]:
        raise ConfigError(f"{sid} 已在主机清单 [[hosts]] 单独配置，请直接在 [[hosts]] 管理")
    if borrowed(s):
        raise ConfigError(f"{sid} 当前处于借用中，请先归还后再切换调度接入")
    if not ms["account"]:
        raise ConfigError(f"{s['holder']} 尚未开通看板账号（或账号关联异常），服务器保持只读，不能开启调度接入")

    from . import overview as O
    from . import workerctl as W
    from .state import snapshot

    clear_rl = clear_relaunch_fn or O.clear_relaunch
    name = f"{s['holder']}（{sid}）"
    if not on:
        stop_note = ""
        if ms["on"]:
            if stop_fn is not None or L.check()["ok"]:
                try:
                    if stop_fn is not None:
                        rc, out = stop_fn(sid)
                    else:
                        rc, out = W.stop_managed_worker(W.host_conf(sid), "monitor")
                    if rc == 0:
                        stop_note = "已停止 worker（在跑任务继续跑完，不再放新任务）"
                    else:
                        tail = ((out or "").strip().splitlines() or [f"退出码 {rc}"])[-1][:120]
                        stop_note = f"未能停止远端 worker（{tail}），已先撤出受管列表"
                except (ConfigError, OSError) as x:
                    stop_note = f"未能停止远端 worker（{x}），已先撤出受管列表"
            else:
                stop_note = "当前不在内网未连远端停 worker，已撤出受管列表"
        set_fleet_keys({"manage": False}, f"{by} 将 {name} 切为仅监控（退出调度）", sid=sid)
        O.clear_sent(sid)
        msg = f"{name} 已切为仅监控，保留只读监控" + (f"；{stop_note}" if stop_note else "")
        return {"id": sid, "on": False, "msg": msg, "manage": member_manage_state({**s, "manage": False}, hosts_raw)}

    set_fleet_keys({"manage": None}, f"{by} 将 {name} 重新接入本人调度", sid=sid)
    clear_rl(sid)
    O.clear_sent(sid)
    clear_note, cleared_ok = "", False
    if clear_stopped_fn is not None:
        try:
            cleared_ok, why = clear_stopped_fn(sid)
            if not cleared_ok and why:
                clear_note = f"（清理旧停用标记未成功：{why}）"
        except (ConfigError, OSError) as x:
            clear_note = f"（清理旧停用标记未成功：{x}）"
    elif L.check()["ok"]:
        try:
            cleared_ok, why = W.clear_stopped(sid)
            if not cleared_ok and why:
                clear_note = f"（清理旧停用标记未成功：{why}）"
        except (ConfigError, OSError) as x:
            clear_note = f"（清理旧停用标记未成功：{x}）"
    s_on = {k: v for k, v in s.items() if k != "manage"}
    snap_e = next((dict(e) for e in (snapshot() or {}).get("hosts") or [] if e.get("id") == sid), None)
    if snap_e is not None and cleared_ok:
        snap_e["stopped"] = None
        snap_e["stopped_blocks"] = False
    msg = f"{name} 已重新接入本人调度，主服务将在下一轮采集自动拉起 worker（不动已有实验与自开保活）{clear_note}"
    return {"id": sid, "on": True, "msg": msg, "manage": member_manage_state(s_on, hosts_raw, snap_e=snap_e)}


def holder_notify_accounts(s: dict) -> list[str]:
    """未入共有算力池的组内服务器持有人定向推送账号（唯一实现，fleet / fleetops 共用，#486/#489）：
    - 自用机（mine）由管理员全局通知覆盖，不重复定向发；
    - 已加入共有算力池（config.host_pool）的服务器由管理员统一运维，绝不打扰普通成员；
    - 经 users.person_notify_accounts 排除管理员账号，避免「持有人即管理员」收到两份推送。"""
    if not s or s.get("mine"):
        return []
    from .config import fleet_host_id, host_pool
    try:
        sid = str(s["id"])
        hid = fleet_host_id(s)
        if host_pool(sid) is not None or (hid and hid != sid and host_pool(hid) is not None):
            return []
    except ConfigError:
        pass
    from .users import person_notify_accounts
    return person_notify_accounts(s.get("holder"))


def _link_accounts(s: dict) -> list[str]:
    """组内机的链路提醒合并持有人、机主和活跃成员。管理员已走全局通知。"""
    from .config import active_hosts, fleet_host_id
    from .health import active_host_projects
    from .users import admins, host_project_users

    names = holder_notify_accounts(s)
    try:
        hid = fleet_host_id(s)
        h = next((h for h in active_hosts() if h["id"] == hid), None)
    except ConfigError:
        return names
    if h:
        _, affected = host_project_users(h, active_host_projects(hid, snapshot()), lease_notice=True)
        names.extend(affected)
    admin = set(admins())
    return [name for name in dict.fromkeys(names) if name not in admin]


def notify_tick(groups: dict[str, list[str]], per_user: dict[str, list[str]]) -> None:
    """组内服务器一轮 tick 产出的通知唯一分发入口（serve.Fleet.tick / fleetops._probe / fleetview.show 共用，#489）：
    - host_lease（掉线/恢复/租期）与 fleet_ops（保活守护失败/接管异常）按类别分别推给管理员；
    - per_user（持有人及活跃成员定向提醒）按 host_lease 推给对应非管理员账号。"""
    from .service import notify
    for cat in ("host_lease", "fleet_ops"):
        msgs = (groups or {}).get(cat) or []
        if msgs:
            notify(msgs, cat=cat)
    for acct, umsgs in (per_user or {}).items():
        if umsgs:
            notify(umsgs, to=[acct], cat="host_lease")


def _valid_ts(v: object) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0:
        return float(v)
    return None


def effective_started(st: dict | None, *, host: dict | None = None, boot_rec: dict | None = None,
                      started: float | None = None) -> float | None:
    """一台组内服务器的有效容器启动时间（epoch 秒，唯一实现，#904）：
    按实时性与单调性融合探针缓存 st['started']、新鲜 worker 快照（经 worker_fresh 校验）与未关机的 boot.json['created']：
    1. 实时容器源（新鲜 worker 与探针）：worker 新鲜时优先采信其 info.started，
       但若探针已抓到明显更新的容器（差超 60 秒，说明全局快照滞后一轮），保持探针值绝不倒退；
    2. 平台开机/续租记录（boot_rec['created']，跳过 dropped）：当尚无实时基准，或 created 明显晚于当前基准
       （超 LEASE_BOOT_TOL_S=600 秒）时采信，避免同容器时钟偏差引起抖动或旧 boot 倒退覆盖新容器。"""
    base = _valid_ts((st or {}).get("started"))
    w_ts = _valid_ts(started)
    if w_ts is None and worker_fresh(host):
        w_ts = _valid_ts(((host.get("status") or {}).get("info") or {}).get("started"))
    if w_ts is not None and (base is None or w_ts >= base - 60):
        base = w_ts
    if isinstance(boot_rec, dict) and not boot_rec.get("dropped") and boot_rec.get("created"):
        b_ts = _valid_ts(parse_time(str(boot_rec["created"])))
        if b_ts is not None and (base is None or b_ts > base + LEASE_BOOT_TOL_S):
            base = b_ts
    return base


def lease_end(st: dict | None, cfg: dict | None, *, host: dict | None = None, boot_rec: dict | None = None,
              started: float | None = None) -> float | None:
    """组内服务器的租期到期时刻（唯一实现，#904）：先经 effective_started 求有效容器启动时间，再复用 health.lease_end 计算。"""
    return _lease_end(effective_started(st, host=host, boot_rec=boot_rec, started=started), (cfg or {}).get("lease_days"))


def _advance_started(st: dict, started: float | None) -> bool:
    """单调推进组内服务器状态中的容器启动时间（sync_started 与 lease_notices 共用，#904）：
    仅在首次写入或晚于旧值超 60 秒时更新 st['started']，并同步清空旧期 warned、lease_end 与旧容器守护状态，
    防止换容器后旧期已发提醒残留并吞掉新一期租期提醒。"""
    ts = _valid_ts(started)
    if ts is None:
        return False
    old = _valid_ts(st.get("started"))
    if old is not None and ts <= old + 60:
        return False
    st["started"] = round(ts)
    st["warned"] = []
    st.pop("lease_end", None)
    st.pop("guard_repair_at", None)
    st.pop("guard_gap", None)
    st.pop("guard_zero", None)
    return True


def sync_started(sid: str, started: float | None) -> bool:
    """续租/自动拉起/换人新作业运行后，在 fleet 同一 state.json 锁下原子同步该组内服务器的 started（唯一实现，#904）：
    复用 _advance_started 仅在首次写入或晚于旧值超 60 秒时推进，同时清空旧期已发租期提醒 warned、旧 lease_end 与旧容器守护空转状态，
    杜绝 mine_up 分支或 _probe 失败窗口内残留旧容器租期误触发提醒或重复自动续租。"""
    ts = _valid_ts(started)
    if not sid or ts is None:
        return False
    with file_lock(state_dir() / "lock"):
        sts = _load_state()
        st = sts.setdefault(str(sid), {})
        if not _advance_started(st, ts):
            return False
        _save_state(sts)
        return True


def lease_notices(cfg: dict, sts: dict, t: float, per_user: dict[str, list[str]] | None = None,
                  *, hosts: list[dict] | None = None, boots: dict | None = None) -> list[str]:
    """组内服务器的租期提醒（判定在 health.lease_due，与看板主机共用：到期前 24、6 小时各一次，已进 6 小时内的不再报 24；
    同一轮里相近到期（MERGE_S 内）的合成一条）。
    优先融合新鲜 worker 快照（hosts，缺省读全局快照）与未关机的 boot.json created（经唯一实现 effective_started / lease_end），
    避免已接入 worker 或刚续租/拉起后在探针滞后窗口内仍按旧 st['started'] 误发旧租期提醒（#904）。
    per_user 非空时，对未入共有算力池的组内服务器按单台生成独立提醒写入 per_user[持有人非管理员账号]（不泄露他人主机，#489）。"""
    srv = cfg["servers"]
    snap_hosts = hosts if hosts is not None else ((snapshot() or {}).get("hosts") or [])
    by_id = {str(e["id"]): e for e in snap_hosts if isinstance(e, dict) and e.get("id")}
    boot_map = boots if boots is not None else load_json(state_file("boot.json"), {})
    if not isinstance(boot_map, dict):
        boot_map = {}
    ends = []
    for s in srv:
        sid = s["id"]
        st = sts.get(sid)
        eff = effective_started(st, host=by_id.get(sid), boot_rec=boot_map.get(sid))
        end = _lease_end(eff, cfg.get("lease_days"))
        if eff is not None:
            if st is None:
                st = sts.setdefault(sid, {})
            # 确认已进入明显更新的新容器（差超 60 秒）时复用 _advance_started 同步推进 st['started'] 并清旧期 warned/guard_*，
            # 既防止后续 worker 暂失联倒流误报，又避免旧 warned 残留吞掉新一期 24h 提醒
            _advance_started(st, eff)
        ends.append((st if st is not None else {}, end))
    out = []
    for grp in lease_due(ends, t, MERGE_S):
        from . import i18n
        items: list[str] = [
            i18n.notice("fleet_lease_item", holder=srv[i]["holder"], hours=f"{(ends[i][1] - t) / 3600:.0f}", at=fmt_time(ends[i][1]))
            for i in grp
        ]
        msg = i18n.notice("fleet_lease_due", severity=lease_severity(ends[grp[0]][1], t), items=i18n.notice_parts(items, separator="list_parts"))
        for i in grp:
            _event("lease", srv[i]["id"], msg, t, srv[i]["holder"])
            if per_user is not None:
                accts = holder_notify_accounts(srv[i])
                if accts:
                    hmsg = lease_notice(f"{srv[i]['holder']}（{srv[i]['id']}）", ends[i][1], t, "contact")
                    for acct in accts:
                        per_user.setdefault(acct, []).append(hmsg)
        out.append(msg)
    return out


def _load_state() -> dict:
    return load_json(state_dir() / "state.json", {})


def _save_state(sts: dict) -> None:
    state_dir().mkdir(parents=True, exist_ok=True)
    save_json(state_dir() / "state.json", sts)


def tick(t: float | None = None, fetch_fn: _Fetch | None = None, cfg: dict | None = None, force: str | None = None, ssh_fn: SSH | None = None, busy: Container[str] = (),
         *, groups: dict[str, list[str]] | None = None, per_user: dict[str, list[str]] | None = None,
         suppress_up: bool = False) -> list[str]:
    """看板每分钟调一次：最多探一台（到期最久的；刚连不上的隔一分钟再试，确认掉线后回到正常间隔），探完按保活守护开保活或让出，
    再看租期提醒。返回要弹的通知（保持 list[str] 兼容）；groups / per_user 给了时同步按类别（host_lease / fleet_ops）与持有人定向拆分（#489）。
    force：立即探这一台（页面上点的）。busy：正在做平台操作的服务器（fleetops.busy()，调用方给）：不探（停机那几分钟不算掉线），
    守护也不动它。fetch_fn、ssh_fn：测试替换用（只换了 fetch_fn 时不动手）。
    suppress_up：仅用于保活步骤已确认 SSH 连通后的复探，成功时抑制当前被探主机的「恢复连接」推送（仍记 fleet_up 事件并清 down 状态），绝不影响其他主机的租期提醒或保活守护异常推送（#808）。
    这台看板服务是备用（服务租约，#163）时什么都不做：看板线程、命令行 labmon fleet probe、平台操作后的探测都经这里。"""
    if not LS.primary():
        return []
    cfg = cfg if cfg is not None else conf()
    if not cfg or not cfg["servers"]:
        return []
    probe = fetch_fn is not None or L.check(t)["ok"]     # 本机不在内网：不探（不记连不上、不报掉线），租期照常提醒
    fetch_one = fetch_fn or (partial(fetch, purpose="interactive") if force else fetch)
    with file_lock(state_dir() / "lock"):            # 看板线程与命令行 labmon fleet probe 不同时改状态
        return _tick(time.time() if t is None else t, fetch_one, cfg, force, probe, fetch_fn is None,
                     ssh_fn or (ssh if fetch_fn is None else None), busy, groups=groups, per_user=per_user,
                     suppress_up=suppress_up)


def _tick(t: float, fetch_fn: _Fetch, cfg: dict, force: str | None, probe: bool = True, lan: bool = False, ssh_fn: SSH | None = None, busy: Container[str] = (),
          *, groups: dict[str, list[str]] | None = None, per_user: dict[str, list[str]] | None = None,
          suppress_up: bool = False) -> list[str]:
    sts = _load_state()
    for k in [k for k in sts if k not in {s["id"] for s in cfg["servers"]}]:
        acc = sts.pop(k).get("acc")                  # 清单里删掉的服务器（关机删登记、换了 id）：探测状态丢掉，
        st = {"acc": acc} if acc else {}             # 这一小时没满的用量留着：同一小时按原地址开回来接着累加，到整点照常写进历史（#632）
        _roll_hour(k, st, t)
        if st:
            sts[k] = st
    out = []

    def _emit_link(srv: dict, msgs: list[str]) -> None:
        if not msgs:
            return
        out.extend(msgs)
        if groups is not None:
            groups.setdefault("host_lease", []).extend(msgs)
        if per_user is not None:
            for acct in _link_accounts(srv):
                per_user.setdefault(acct, []).extend(msgs)

    def due(s: dict[str, Any]) -> float:
        st = sts.get(s["id"]) or {}
        if "ssh_busy_at" in st:
            return t - st["ssh_busy_at"] - TICK
        gap = TICK if st.get("fails") and not st.get("down") else cfg["interval"]
        return t - st.get("last", 0) - gap
    pick = next((s for s in cfg["servers"] if s["id"] == force), None) if force else \
        max((s for s in cfg["servers"] if s["id"] not in busy and due(s) >= -1), key=due, default=None)
    if pick and probe:
        scan = None if force else scan_due(pick, sts.get(pick["id"]) or {}, t)   # 点的、平台操作要的立即探测不顺带扫（要快）
        raw, err = fetch_fn(pick, scan) if scan else fetch_fn(pick)
        if raw is not None or not lan or err == L.SSH_BUSY or L.check(t)["ok"]:        # 连不上时先看是不是刚离开内网：是就不记
            st = sts.setdefault(pick["id"], {})
            _emit_link(pick, record(pick, raw, err, cfg, st, t, suppress_up=suppress_up))
            if ssh_fn and raw is not None:
                act, more = guard_act(pick, st, cfg, t, pick["id"] in busy, ssh_fn)
                if more:
                    out.extend(more)
                    if groups is not None:
                        groups.setdefault("fleet_ops", []).extend(more)
                if act in ("start", "already", "adopt"):   # 已确认保活占 GPU、登记了：再探一次，页面马上看到
                    raw, err = fetch_fn(pick)
                    _emit_link(pick, record(pick, raw, err, cfg, st, t + 1, suppress_up=suppress_up))
    lmsgs = lease_notices(cfg, sts, t, per_user=per_user)
    if lmsgs:
        out.extend(lmsgs)
        if groups is not None:
            groups.setdefault("host_lease", []).extend(lmsgs)
    _save_state(sts)
    return out
