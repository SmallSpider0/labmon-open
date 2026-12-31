"""主机能力模型、功能需求声明与展示标签（唯一实现，#690 U1 / #704）。

核心约定：
- `HostCaps` 仅包含由配置/快照静态决定的冻结能力字段，不改 hosts.toml / monitor.toml 配置格式；
- `HostRuntime` 独立承载运行时探测特征（`os`、`accel`），与静态 `HostCaps` 严格分界，
  保证配置态与 `overview._host_entry()` 快照态 100% 等价：`host_caps(cfg) == caps_of_entry(_host_entry(cfg))`；
- `FEATURE_NEEDS` 与 `supports(caps, feature)` 集中登记每个主机功能所需能力及不支持时的自然中文原因；
- `host_tags(caps)` 服务端一处生成展示标签（至多 4 个，固定顺序：归属 → 期限 → 盘 → 连通 → 系统，
  常见默认“共享盘常驻自用机”返回空列表）；
- `CAP_PROFILES` 覆盖全部正交主机档案（含换人借用），供矩阵元测试与真实上游集成断言复用。
"""
from __future__ import annotations

import json
import shlex
from dataclasses import dataclass
from typing import Any, Callable, Mapping, TypedDict

from . import config as CF, i18n, storage
from .worker.amd import has_rocm
from .worker.pure import FAIR_SCOPE_CAP as FAIR_SCOPE_CAP  # noqa: F401
from .worker.pure import PER_HOST_CAP as PER_HOST_CAP  # noqa: F401
from .worker.pure import JOINT_CAP as JOINT_CAP  # noqa: F401

SOURCES = ("hosts", "member", "guest", "ephemeral")
LINKS = ("ssh", "agent", "push")
RUNNERS = ("worker", "external")
DISK_SCANS = ("shared", "work", "none")
LIFETIMES = ("owned", "leased", "ttl")
BILLINGS = ("none", "hourly")
PLATFORM_OPS = ("scm", "remind", "none")
TENANCIES = ("public", "personal", "owner_shared", "member_auto", "borrowed", "ephemeral", "colab_pool")
KEEPALIVES = ("own", "none")

MAX_HOST_TAGS = 4
TAG_ORDER = ("tenancy", "lifetime", "disk", "link", "sys")

LINK_LABELS: dict[str, str] = {
    "ssh": "SSH 长连接",
    "agent": "客户端直连",
    "push": "主动上报",
}

# 与 agent.ALLOWED_OPS 对齐的操作集合（tests/test_caps.py 断言 AGENT_OPS >= agent.ALLOWED_OPS 防漂移）
AGENT_OPS: frozenset[str] = frozenset({
    "fetch",
    "put",
    "probe",
    "ping",
    "probe_now",
    "worker_start",
    "worker_stop",
    "worker_cmd",
    "override",
    "reset_hist",
    "clear_stopped",
    "clear_overrides",
    "project_init",
    "queue_ls",
    "queue_add",
    "queue_rm",
    "queue_reorder",
    "queue_extract",
    "queue_par",
    "queue_read_env",
    "queue_new",
    "queue_rollback_new",
    "queue_kill",
    "queue_retry",
    "job_log",
    "project_worker_state",
    "sync_put",
})

SSH_OPS: frozenset[str] = AGENT_OPS | frozenset({"ssh_direct"})

# 推模式临时实例当前仅支持远程停止实例；临时 Agent 模式运行统一 worker，支持全部 AGENT_OPS 与远程停止实例（#690 C4 / #739）；
# Colab 池互信热卡复用专用白名单 op（仅对 colab_pool 能力档案开放，绝不扩大常驻机权限，#1171）
PUSH_OPS: frozenset[str] = frozenset({"stop"})
EPHEMERAL_AGENT_OPS: frozenset[str] = AGENT_OPS | PUSH_OPS
COLAB_POOL_OPS: frozenset[str] = frozenset({"pool_lease_start", "pool_lease_reset"})
COLAB_POOL_AGENT_OPS: frozenset[str] = EPHEMERAL_AGENT_OPS | COLAB_POOL_OPS


class _HostId(TypedDict):
    id: str


class _HostTraits(_HostId, storage.HostStorage, total=False):
    """允许展示的静态字段。连接参数只能放在 HostConfig，内部字段只能放在 HostEntry。"""
    label: str
    short: str | None
    transport: str
    platform_kind: str
    standalone: bool
    quiet_offline: bool
    share: str
    owner: str | None
    member_account: str | None
    member_holder: str | None
    data_root: str | None
    data_root_defaulted: bool
    borrow: dict | None
    lease_until: str | None
    lease_days: float | None
    allow_outside_root: bool
    disk_warn_gb: float | None
    disk_stop_gb: float | None
    tmp_stop_gb: float | None
    disk_quota_gb: float | None
    cpu_quota: float | None
    mem_quota_gb: float | None
    vram_quota_gb: float | None
    mps_vram_gb: float | None
    allow_shared_gpu: bool
    all_users: bool
    weight_pool: str | None
    weight_pool_label: str | None
    member_weights: dict[str, int | float]
    ephemeral: bool
    colab_pool: str | None
    personal_pool: str | None
    colab_instance: bool
    mode: str
    project: str
    instance_id: str | None
    started_at: float | None
    ttl_end: float | None
    accel: str | None
    spec: str
    cu_rate: float | None
    storage: list[dict]


class HostConfig(_HostTraits, total=False):
    """user_hosts / host_defaults 和临时 Agent 宿主配置。连接与授权字段仅限配置态。"""
    maint_window: str
    maint_before_days: int
    maint_dashboard: bool
    maint_win_task: bool
    maint_auto: bool
    maint_security: bool
    worker_home: str | None
    ssh: str | None
    port: int
    ssh_key: str
    known_hosts: str
    users: list[str]
    weight_local: bool
    member_auto: bool
    member_restrict: bool
    platform: str
    platform_job: str
    platform_pool: str
    platform_holder: str
    fleet_server: str
    worker: str
    python: str
    ka_bin: str
    local_dir: str
    user_root_prefix: str
    mounts: list
    checks: list
    returned: str | float | None  # user_hosts 保留时间原文，项目配置解析后为时间戳。
    borrow_from: str
    borrow_until: str
    borrow_returned: str
    artifact_dir: str | None
    pushed_by: str | None


class HostDisplayFields(_HostTraits, total=False):
    """允许投影的快照字段，任务、借用与状态等复合字段仍须由 users._clean_host 裁剪。"""
    host_kind: str
    shared_count: int
    shared_board: dict
    maintenance: dict
    can_share: bool
    pool_id: str
    pool_label: str
    pool_exclusive: bool
    caps: dict
    tags: list[dict]
    unsupported: dict[str, str]
    status: dict | None
    status_error: str | None
    error: str | None
    log: list[str]
    done: list[dict]
    lan_off: bool
    auto: bool
    worker_alive: bool | None
    worker_slow: bool
    worker_up: bool
    stopped: str | None
    stopped_blocks: bool
    clock: int | None
    age: float
    series: list
    busy: list[dict]
    lw: dict | None
    work_disk: dict | None
    platform: dict | None
    lease_end: float | None
    health: dict
    platform_fault: dict
    op_kind: str
    op_label: str
    auto_res: dict | None
    renew: dict | None
    released: bool
    releasing: bool
    release_reason: str | None
    grace_until: float | None
    handover_until: float | None
    phase: str | None
    want_stop: bool
    stop_by: str | None
    stop_at: float | None


class HostEntry(HostDisplayFields, total=False):
    """常驻与临时机快照。这里新增的内部字段不会自动进入用户视图。"""
    worker_home: str | None
    win_maint_ready: bool
    dep_last: dict
    clock_skew: int
    home: str
    down_at: float | None
    lost_jobs: list
    drive_sync: dict[str, Any] | None


@dataclass(frozen=True)
class HostCaps:
    """主机静态能力结构（冻结不可变，配置态与快照态严格等价）。"""
    source: str                 # "hosts" | "member" | "guest" | "ephemeral"
    link: str                   # "ssh" | "agent" | "push"
    ops: frozenset[str]         # 本通道支持的操作集合
    runner: str                 # "worker" | "external"
    home: tuple[str, str]       # ("shared", norm_wh) | ("local", hid) | ("ephemeral", hid)
    disk_scan: str              # "shared" | "work" | "none"
    claim: bool                 # 能否从算力池/同盘域共享清单逐行认领
    lifetime: str               # "owned" | "leased" | "ttl"
    deadline: bool              # 是否有自动/约定截止准入期限
    billing: str                # "none" | "hourly"
    platform_ops: str           # "scm" | "remind" | "none"
    tenancy: str                # "public" | "personal" | "owner_shared" | "member_auto" | "borrowed" | "ephemeral" | "colab_pool"
    keepalive: str              # "own" | "none"
    pool: str | None            # 所属共有算力池 id，不属于任何池为 None

    @property
    def is_ephemeral_worker(self) -> bool:
        return self.source == "ephemeral" and self.runner == "worker"


@dataclass(frozen=True)
class HostRuntime:
    """主机运行时探测特征（独立于静态 HostCaps，随状态采集变化）。"""
    os: str | None = None       # "linux" | "darwin" | "windows" | None
    accel: str | None = None    # "cuda" | "rocm" | "mps" | "tpu" | "cpu" | None
    win_maint_ready: bool = False
    gpu_error: str | None = None
    recovery_cancel_protocol: int = 0
    recovery_ready: bool = False
    isolation_ready: bool = False


def caps_to_dict(caps: HostCaps) -> dict:
    """将 HostCaps 转为稳定、可直接 JSON 序列化的字典（供快照与接口使用）。"""
    return {
        "source": caps.source,
        "link": caps.link,
        "ops": sorted(caps.ops),
        "runner": caps.runner,
        "home": list(caps.home),
        "disk_scan": caps.disk_scan,
        "claim": caps.claim,
        "lifetime": caps.lifetime,
        "deadline": caps.deadline,
        "billing": caps.billing,
        "platform_ops": caps.platform_ops,
        "tenancy": caps.tenancy,
        "keepalive": caps.keepalive,
        "pool": caps.pool,
    }


def caps_from_dict(d: Mapping[str, Any]) -> HostCaps:
    """从 caps_to_dict 产出的字典还原冻结 HostCaps。"""
    raw_home = d["home"]
    if not isinstance(raw_home, (list, tuple)) or len(raw_home) != 2:
        raise ValueError(f"非法 caps.home：{raw_home!r}")
    return HostCaps(
        source=str(d["source"]),
        link=str(d["link"]),
        ops=frozenset(str(x) for x in d["ops"]),
        runner=str(d["runner"]),
        home=(str(raw_home[0]), str(raw_home[1])),
        disk_scan=str(d["disk_scan"]),
        claim=bool(d["claim"]),
        lifetime=str(d["lifetime"]),
        deadline=bool(d["deadline"]),
        billing=str(d["billing"]),
        platform_ops=str(d["platform_ops"]),
        tenancy=str(d["tenancy"]),
        keepalive=str(d["keepalive"]),
        pool=str(d["pool"]) if d.get("pool") else None,
    )


def norm_shared_home_path(path: str | None) -> str | None:
    """将共享盘路径规整为与 caps.home[1] / config.home_key 一致的格式（空串返回 None）。"""
    if not isinstance(path, str) or not path.strip():
        return None
    return CF._norm_win_path(path.strip()).rstrip("/")


def _shared_home_path(raw_home: object) -> str | None:
    """只接收共享域二元组，独立机和临时机的第二项是主机名。"""
    if isinstance(raw_home, (list, tuple)) and len(raw_home) == 2 and raw_home[0] == "shared":
        return norm_shared_home_path(raw_home[1])
    return None


def _norm_shared_home(h: Mapping[str, Any]) -> str:
    wh = norm_shared_home_path(h.get("worker_home"))
    if wh:
        return wh
    # 用户投影不带连接配置，重算池归属时沿用原有共享域。
    caps = h.get("caps")
    if isinstance(caps, Mapping):
        home = _shared_home_path(caps.get("home"))
        if home:
            return home
    dr = norm_shared_home_path(h.get("data_root"))
    if dr:
        return dr + "/" + storage.DEFAULT_WORKER_HOME_DIR
    return "/data/labmon/labmon"


def _resolve_pool_id(hid: str, h: Mapping[str, object], pool_map: dict[str, dict] | None) -> str | None:
    raw_pid = h.get("pool_id") if pool_map is None else None
    if isinstance(raw_pid, str) and raw_pid.strip():
        return raw_pid.strip()
    if not hid:
        return None
    if pool_map is not None:
        hp = CF.host_pool(hid, pool_map)
        return str(hp["id"]) if hp else None
    try:
        hp = CF.host_pool(hid)
    except CF.ConfigError:
        return None
    return str(hp["id"]) if hp else None


def is_ephemeral_agent(rec: Mapping[str, object] | None) -> bool:
    """临时实例记录、宿主配置与快照对 Agent 模式的唯一判定。"""
    return isinstance(rec, Mapping) and any(str(rec.get(k) or "").strip().lower() == "agent" for k in ("transport", "mode"))


def _derive_caps(h: Mapping[str, Any] | None, *, from_entry: bool, pool_map: dict[str, dict] | None = None,
                 fleet_servers: list[dict] | None = None) -> HostCaps:
    if h is None:
        h = HostConfig(id="")
    hid = str(h.get("id") or h.get("host_id") or "")
    raw_cp = h.get("colab_pool")
    cp_id = raw_cp.strip() if isinstance(raw_cp, str) and raw_cp.strip() else None
    is_virtual_cp = bool(
        cp_id
        or str(h.get("type") or "") == "colab_pool"
        or (hid.startswith("colab:") and len(hid) > 6)
    )
    if h.get("ephemeral") or is_virtual_cp:
        is_eph_agent = is_ephemeral_agent(h)
        return HostCaps(
            source="ephemeral",
            link="agent" if is_eph_agent else "push",
            ops=COLAB_POOL_AGENT_OPS if (is_eph_agent and is_virtual_cp) else (EPHEMERAL_AGENT_OPS if is_eph_agent else PUSH_OPS),
            runner="worker" if is_eph_agent else "external",
            home=("ephemeral", hid),
            disk_scan="none",
            claim=False,
            lifetime="ttl",
            deadline=True,
            billing="hourly",
            platform_ops="none",
            tenancy="colab_pool" if is_virtual_cp else "ephemeral",
            keepalive="none",
            pool=None,
        )

    borrow = h.get("borrow")
    if not isinstance(borrow, dict):
        borrow = None
    direct_borrow = bool(borrow and not borrow.get("swap"))
    is_ma = CF._is_member_host(h)
    source = "member" if is_ma else "guest" if direct_borrow else "hosts"

    tr = CF.host_transport(h)
    ops = AGENT_OPS if tr == "agent" else SSH_OPS
    standalone = CF.is_standalone(h)
    pk = CF.host_platform(h, fleet_servers=fleet_servers)

    home = ("local", hid) if standalone else ("shared", _norm_shared_home(h))
    # 直接借来（guest）与组员自动接入机（member）不扫全组共享盘（workerctl.py:789）；独立机扫本机工作盘
    disk_scan = "work" if standalone else ("none" if (direct_borrow or is_ma) else "shared")
    claim = not (standalone or is_ma or tr == "agent")

    has_lease_days = bool(h.get("lease_days"))
    if "lease_until" in h:
        # 配置态或新快照显式携带 lease_until（含 None）时直接按它判，不把 health() 由 lease_days 算出的 lease_end 误当绝对截止
        has_lease_until = bool(h.get("lease_until"))
    else:
        # 仅兼容旧快照（缺 lease_until 键且无相对租期 lease_days）的非 SCM 租期截止回退
        has_lease_until = bool(from_entry and pk != "scm" and not has_lease_days and h.get("lease_end"))
    has_borrow_until = bool(borrow and (borrow.get("until") or borrow.get("cutoff")))

    lifetime = (
        "leased"
        if (pk in ("scm", "other") or direct_borrow or has_borrow_until or has_lease_until or has_lease_days)
        else "owned"
    )
    deadline = bool(direct_borrow or has_borrow_until or (pk != "scm" and has_lease_until))
    platform_ops = "scm" if pk == "scm" else "remind" if pk == "other" else "none"

    if is_ma:
        tenancy = "member_auto"
    elif borrow:
        tenancy = "borrowed"
    else:
        tenancy = CF.host_kind(h)

    keepalive = "own" if (not standalone and not is_ma and pk == "scm") else "none"
    # config.pools() 拒绝一切带 borrow 的主机（含直接借来与换人借用）入池
    pool = None if (standalone or is_ma or bool(borrow)) else _resolve_pool_id(hid, h, pool_map)

    return HostCaps(
        source=source,
        link=tr,
        ops=ops,
        runner="worker",
        home=home,
        disk_scan=disk_scan,
        claim=claim,
        lifetime=lifetime,
        deadline=deadline,
        billing="none",
        platform_ops=platform_ops,
        tenancy=tenancy,
        keepalive=keepalive,
        pool=pool,
    )


def host_caps(h: Mapping[str, Any] | None, *, pool_map: dict[str, dict] | None = None,
              fleet_servers: list[dict] | None = None) -> HostCaps:
    """从主机配置字典（host_defaults 后或原始配置，以及临时主机条目）推出冻结静态能力结构（唯一实现）。"""
    # config 的原始 TOML 和推模式心跳仍为动态字典，进入推导后按配置字段读取。
    return _derive_caps(h, from_entry=False, pool_map=pool_map, fleet_servers=fleet_servers)


CAPS_DICT_KEYS = frozenset({
    "source", "link", "ops", "runner", "home", "disk_scan", "claim",
    "lifetime", "deadline", "billing", "platform_ops", "tenancy", "keepalive", "pool",
})


def caps_of_entry(entry: Mapping[str, Any] | None, *, pool_map: dict[str, dict] | None = None) -> HostCaps:
    """从快照主机条目（overview._host_entry / ephemeral.overview_hosts）推出等价静态能力结构（唯一实现）。
    若条目已携带结构化 caps 且未显式指定 pool_map（且未出现后补写的 pool_id 与 caps.pool 不一致），直接还原；
    否则按统一规则推导，保证与 host_caps(cfg) 严格等价。"""
    if entry is None:
        entry = HostEntry(id="")
    raw_caps = entry.get("caps")
    if isinstance(raw_caps, Mapping) and pool_map is None and raw_caps.get("source") and CAPS_DICT_KEYS.issubset(raw_caps):
        raw_pid = entry.get("pool_id")
        pid = raw_pid.strip() if isinstance(raw_pid, str) and raw_pid.strip() else None
        if pid is None or raw_caps.get("pool") == pid:
            return caps_from_dict(raw_caps)
    return _derive_caps(entry, from_entry=True, pool_map=pool_map)


def borrow_text(b: dict | None) -> str:
    """借来的主机那一句（labmon host list、labmon borrow 列表、labmon status 的主机行共用）。"""
    if not b:
        return ""
    if b.get("swap"):
        head = "换给自己借来的"
    else:
        who = f"借 {b['holder']}" if b.get("holder") else "借用主机"
        head = f"{who}（{CF.fmt_time(b['since'])} 起）" if b.get("since") else who
    return head + (f"，约定 {CF.fmt_time(b['until'])} 还" if b.get("until") else "") \
        + (f"，只给 {'、'.join(b['for'])} 用" if b.get("for") else "")


def lease_text(h: dict, fallback_end: float | None = None) -> str:
    """主机行的租期说明。项目快照缺时刻时沿用全局快照，约定归还时间由 borrow_text 单列。"""
    end = h.get("lease_end") or fallback_end
    if not end:
        return ""
    when = CF.fmt_time(end)
    caps = caps_of_entry(h)
    if caps.tenancy == "borrowed" or h.get("borrow"):
        return f"主机租期到 {when}"
    if caps.platform_ops == "remind":
        return f"外租到期 {when}"
    if caps.platform_ops == "scm":
        return f"租期到 {when}（续租重启容器，非收回）"
    return f"租期到 {when}"


def shared_home_of_entry(entry: Mapping[str, Any] | None) -> str | None:
    """从主机快照条目提取共享盘域路径（非共享盘或无共享盘元数据返回 None，唯一实现）。
    优先复用 caps_of_entry(entry).home；若快照仅含精简 caps.home 同样按共享盘口径规整，
    不向缺少 caps/worker_home/data_root 的空条目伪造默认路径。"""
    if not isinstance(entry, Mapping) or not entry:
        return None
    raw_caps = entry.get("caps")
    if isinstance(raw_caps, Mapping):
        if CAPS_DICT_KEYS.issubset(raw_caps):
            home = caps_of_entry(entry).home
            return home[1] if home[0] == "shared" and home[1] else None
        raw_home = raw_caps.get("home")
        if isinstance(raw_home, (list, tuple)) and len(raw_home) == 2:
            return _shared_home_path(raw_home)
    if not any(entry.get(k) for k in ("worker_home", "data_root")):
        return None
    home = caps_of_entry(entry).home
    return home[1] if home[0] == "shared" and home[1] else None


# ---------------- 主机配置 → worker 环境变量（唯一实现，#690 U5a / #714） ----------------

ENV_PATH_KEYS: frozenset[str] = frozenset({
    "KA_BIN",
    "LABMON_DATA_ROOT",
    "LABMON_SHARED_ROOT",
    "LABMON_PUBLIC_ROOT",
    "LABMON_LOCAL",
    "LABMON_USER_ROOT_PREFIX",
    "LABMON_USER_FENCE",
})


def host_env(
    h: Mapping[str, Any] | None,
    *,
    user_fence: str | None = None,
    user_fence_child: bool = False,
    caps: HostCaps | None = None,
) -> dict[str, str]:
    """主机配置到 worker 环境变量的结构化唯一实现（#690 U5a / #714）：
    消费 host_caps(h) 推导路径、保活禁用、项目受限、独立机围栏与资源配额；
    SSH（host_env_sh）、Agent 通道（agent.py）与 Agent 客户端（labmon_agent.py）统一共用此口径。"""
    h = h or {}
    c = host_caps(h) if caps is None else caps
    env: dict[str, str] = {}
    is_member = c.source == "member"
    is_eph_worker = c.is_ephemeral_worker
    is_local = c.home[0] == "local"
    is_non_shared = is_local or is_eph_worker
    if not is_member and not is_eph_worker and h.get("ka_bin"):
        env["KA_BIN"] = str(h["ka_bin"])
    if h.get("data_root"):
        env["LABMON_DATA_ROOT"] = str(h["data_root"])
    root = storage.public_root(h, home_kind=c.home[0])
    if c.home[0] != "ephemeral" or root:
        env["LABMON_PUBLIC_ROOT"] = root
    if c.home[0] == "shared" and root:
        env["LABMON_SHARED_ROOT"] = root
        mounts = storage.shared_roots(h)
        if len(mounts) > 1:
            env["LABMON_SHARED_MOUNTS"] = json.dumps(mounts)
    if h.get("local_dir"):
        env["LABMON_LOCAL"] = str(h["local_dir"])
    if is_member or is_eph_worker:
        env["LABMON_NO_KA"] = "1"
    if h.get("member_restrict") or is_eph_worker or (is_local and c.tenancy in ("personal", "owner_shared", "member_auto")):
        env["LABMON_RESTRICT_PROJECTS"] = "1"
    if is_non_shared:
        env["LABMON_STANDALONE"] = "1"
        if is_eph_worker or h.get("allow_outside_root"):
            env["LABMON_ALLOW_OUTSIDE_ROOT"] = "1"
        if is_local and h.get("user_root_prefix"):
            env["LABMON_USER_ROOT_PREFIX"] = str(h["user_root_prefix"])
    if h.get("allow_shared_gpu"):
        env["LABMON_ALLOW_SHARED_GPU"] = "1"
    if h.get("cpu_quota") is not None:
        env["LABMON_CPU_QUOTA"] = str(h["cpu_quota"])
    if h.get("mem_quota_gb") is not None:
        env["LABMON_MEM_QUOTA_GB"] = str(h["mem_quota_gb"])
    if h.get("vram_quota_gb") is not None:
        env["LABMON_VRAM_QUOTA_GB"] = str(h["vram_quota_gb"])
    if h.get("mps_vram_gb") is not None:
        env["LABMON_MPS_VRAM_GB"] = str(h["mps_vram_gb"])
    if isinstance(user_fence, str) and user_fence.strip():
        env["LABMON_USER_FENCE"] = user_fence.strip()
        if user_fence_child:
            env["LABMON_USER_FENCE_CHILD"] = "1"
    return env


def host_env_sh(
    h: Mapping[str, Any] | None,
    *,
    user_fence: str | None = None,
    user_fence_child: bool = False,
    caps: HostCaps | None = None,
) -> str:
    """将 host_env(...) 格式化为 SSH `env ...` 安全参数串（路径类键走 config.shell_path 支持 ~/ 展开，其余走 shlex.quote）。"""
    env = host_env(h, user_fence=user_fence, user_fence_child=user_fence_child, caps=caps)
    return " ".join(
        f"{k}={CF.shell_path(v) if k in ENV_PATH_KEYS else shlex.quote(v)}"
        for k, v in env.items()
    )


def host_runtime(entry: Mapping[str, Any] | None) -> HostRuntime:
    """从快照主机条目提取运行时特征（os / accel），与静态 HostCaps 严格解耦。"""
    if not isinstance(entry, Mapping):
        return HostRuntime()
    st = entry.get("status")
    raw_info = st.get("info") if isinstance(st, dict) else None
    info = raw_info if isinstance(raw_info, dict) else {}

    os_name: str | None = None
    raw_os = info.get("os")
    if isinstance(raw_os, str) and raw_os.lower() in ("linux", "darwin", "windows"):
        os_name = raw_os.lower()
    elif entry.get("ephemeral"):
        os_name = "linux"
    elif any(k in info for k in ("gpus", "nproc", "mem", "started")):
        os_name = "linux"

    accel: str | None = None
    gpus = info.get("gpus") if isinstance(info.get("gpus"), list) else None
    if entry.get("ephemeral"):
        raw_acc = str(entry.get("accel") or "").strip().lower()
        if "tpu" in raw_acc:
            accel = "tpu"
        elif gpus:
            accel = "cuda"
        elif raw_acc == "cpu":
            accel = "cpu"
        elif raw_acc:
            accel = "cuda"
    elif has_rocm(info):
        accel = "rocm"
    elif gpus is not None:
        if any(isinstance(g, dict) and g.get("backend") == "mps" for g in gpus):
            accel = "mps"
        elif gpus:
            accel = "cuda"
        elif not info.get("gpus_stale") and not info.get("gpu_error"):
            accel = "cpu"

    error = None
    if accel == "rocm":
        error = info.get("gpu_error")
        if not error and (info.get("gpus_stale") or not gpus):
            error = "invalid"
        if not error and (not isinstance(st, dict) or st.get("gpu_procs_ok") is not True):
            error = "process_unavailable"
    return HostRuntime(os=os_name, accel=accel, gpu_error=error, win_maint_ready=entry.get("win_maint_ready") is True,
                       recovery_cancel_protocol=int(type(entry.get("recovery_cancel_protocol")) is int and entry["recovery_cancel_protocol"] == 1),
                       recovery_ready=entry.get("recovery_ready") is True,
                       isolation_ready=entry.get("isolation_ready") is True)


def _cap_notice(key: str, **params: object) -> i18n.Notice:
    zh = i18n.t("caps." + key, "zh-CN", **params)
    return i18n.Notice(zh, "caps." + key, params)


def _cap_text(key: str, lang: str, **params: object) -> str:
    return i18n.t("caps." + key, lang, **params)


def host_tags(caps: HostCaps, *, runtime: HostRuntime | None = None,
              pool_label: str | None = None, holder: str | None = None,
              lang: str = "zh-CN") -> list[dict]:
    """服务端一处生成展示标签（Q11）：固定顺序（归属 → 期限 → 盘 → 连通 → 系统），至多 4 个。
    常见默认“共享盘常驻自用机”（public、无池、无外租/截止/计费、共享盘、SSH、Linux+CUDA 或未知系统）返回空列表。"""
    tags: list[dict] = []

    def _add(k: str, text_key: str, tip_key: str, **params: object) -> None:
        tags.append({"k": k, "text": _cap_text(text_key, lang, **params), "tip": _cap_text(tip_key, lang, **params)})

    # 1. 归属（tenancy）
    if caps.pool:
        pl = (pool_label or caps.pool).strip()
        _add("tenancy", "tag_pool", "tag_pool_tip", pool=pl)
    elif caps.tenancy == "borrowed":
        who = (holder or "").strip()
        pad = _cap_text("tag_borrowed_who_pad", lang, who=who) if who else ""
        tags.append({
            "k": "tenancy",
            "text": _cap_text("tag_borrowed_who", lang, who=who) if who else _cap_text("tag_borrowed", lang),
            "tip": _cap_text("tag_borrowed_tip", lang, who=pad),
        })
    elif caps.tenancy == "member_auto":
        _add("tenancy", "tag_member_auto", "tag_member_auto_tip")
    elif caps.tenancy == "personal":
        _add("tenancy", "tag_personal", "tag_personal_tip")
    elif caps.tenancy == "owner_shared":
        _add("tenancy", "tag_owner_shared", "tag_owner_shared_tip")
    elif caps.tenancy == "colab_pool":
        _add("tenancy", "tag_colab_pool", "tag_colab_pool_tip")
    elif caps.tenancy == "ephemeral":
        _add("tenancy", "tag_ephemeral", "tag_ephemeral_tip")

    # 2. 期限（lifetime）
    if caps.lifetime == "ttl" or caps.billing == "hourly":
        _add("lifetime", "tag_ttl", "tag_ttl_tip")
    elif caps.platform_ops == "remind":
        _add(
            "lifetime",
            "tag_external_deadline" if caps.deadline else "tag_external",
            "tag_external_deadline_tip" if caps.deadline else "tag_external_tip",
        )
    elif caps.deadline:
        _add("lifetime", "tag_deadline", "tag_deadline_tip")

    # 3. 盘（disk）
    if caps.home[0] == "ephemeral":
        _add("disk", "tag_disk_eph", "tag_disk_eph_tip")
    elif caps.home[0] == "local":
        _add("disk", "tag_disk_local", "tag_disk_local_tip")

    # 4. 连通（link）
    if caps.link == "agent":
        _add("link", "tag_link_agent", "tag_link_agent_tip")
    elif caps.link == "push":
        _add("link", "tag_link_push", "tag_link_push_tip")

    # 5. 系统提示（sys，来自运行时特征）
    if runtime is not None:
        if runtime.os == "windows":
            _add("sys", "tag_sys_win", "tag_sys_win_tip")
        elif runtime.os == "darwin" and runtime.accel == "mps":
            _add("sys", "tag_sys_mps", "tag_sys_mps_tip")
        elif runtime.os == "darwin":
            _add("sys", "tag_sys_mac", "tag_sys_mac_tip")
        elif runtime.accel == "rocm":
            _add("sys", "tag_sys_rocm", "tag_sys_rocm_tip")
        elif runtime.accel == "tpu":
            _add("sys", "tag_sys_tpu", "tag_sys_tpu_tip")
        elif runtime.accel == "cpu":
            _add("sys", "tag_sys_cpu", "tag_sys_cpu_tip")

    return tags[:MAX_HOST_TAGS]


def attach_caps(entry: HostEntry | dict, src: Mapping[str, Any] | None = None, *,
                pool_map: dict[str, dict] | None = None,
                pool_label: str | None = None,
                holder: str | None = None,
                runtime: HostRuntime | None = None) -> HostCaps:
    """将唯一静态能力 caps 与服务端展示标签 tags 写入/刷新到快照主机条目（唯一实现，#690 U2）。
    - 传入 src（原始配置字典）时按 host_caps(src, pool_map=...) 推导；
    - src 为 None（如 borrow.check 变更 borrow 或 collect 补写 pool_id 后就地刷新）时按 entry 当前字段重新推导，
      不复用 entry 上可能已陈旧的 caps。"""
    c = host_caps(src, pool_map=pool_map) if src is not None else _derive_caps(entry, from_entry=True, pool_map=pool_map)
    pl = pool_label or entry.get("pool_label")
    if not pl and c.pool:
        if pool_map is not None and c.pool in pool_map:
            pl = (pool_map[c.pool] or {}).get("label")
        else:
            try:
                hp = CF.host_pool(str(entry.get("id") or ""), pool_map)
            except CF.ConfigError:
                hp = None
            if hp:
                pl = hp.get("label")
    borrow = entry.get("borrow") if isinstance(entry.get("borrow"), dict) else None
    who = holder if holder is not None else (borrow.get("holder") if borrow else None)
    rt = host_runtime(entry) if runtime is None else runtime
    entry["caps"] = caps_to_dict(c)
    entry["tags"] = host_tags(c, runtime=rt, pool_label=pl, holder=who)
    entry["unsupported"] = host_unsupported(c, runtime=rt)
    return c


# ---------------- 功能需求表 FEATURE_NEEDS 与 supports ----------------

@dataclass(frozen=True)
class FeatureSpec:
    """单项功能的能力需求声明（供 supports、页面「这台能做什么」与文档核对共用）。"""
    label: str
    desc: str
    check: Callable[[HostCaps, HostRuntime | None], tuple[bool, str]]


def external_host_caps(c: HostCaps) -> bool:
    """外部主机写接口与离线静默共用的能力条件。"""
    return c.source == "hosts" and c.platform_ops != "scm" and c.home[0] == "local" and not c.pool


def _need_worker(caps: HostCaps, key: str) -> tuple[bool, str]:
    return (True, "") if caps.runner == "worker" else (False, _cap_notice(key))


def _check_deps_cross_host(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker":
        return False, _cap_notice("unsup_deps_cross_eph")
    return True, ""


def _check_gang_cross_host(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or caps.source == "ephemeral":
        return False, _cap_notice("unsup_gang_eph")
    if caps.home[0] != "shared":
        return False, _cap_notice("unsup_gang_local")
    if caps.pool is not None:
        return False, _cap_notice("unsup_gang_pool")
    return True, ""


def _check_pool_claim(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.claim:
        return True, ""
    if caps.source == "ephemeral":
        return False, _cap_notice("unsup_pool_claim_eph")
    if caps.link == "agent":
        return False, _cap_notice("unsup_pool_claim_agent")
    if caps.source == "member":
        return False, _cap_notice("unsup_pool_claim_member")
    return False, _cap_notice("unsup_pool_claim_local")


def _check_pool_join(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or caps.source == "ephemeral":
        return False, _cap_notice("unsup_pool_join_eph")
    if caps.link == "agent":
        return False, _cap_notice("unsup_pool_join_agent")
    if caps.home[0] != "shared":
        return False, _cap_notice("unsup_pool_join_local")
    if caps.source == "member":
        return False, _cap_notice("unsup_pool_join_member")
    if caps.tenancy == "borrowed":
        return False, _cap_notice("unsup_pool_join_guest" if caps.source == "guest" else "unsup_pool_join_swap")
    return True, ""


def _check_pause(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or "override" not in caps.ops:
        return False, _cap_notice("unsup_pause")
    return True, ""


def _check_job_kill(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or "queue_kill" not in caps.ops:
        return False, _cap_notice("unsup_job_kill")
    return True, ""


def _check_job_retry(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or "queue_retry" not in caps.ops:
        return False, _cap_notice("unsup_job_retry")
    return True, ""


def _check_job_log(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if "job_log" not in caps.ops:
        return False, _cap_notice("unsup_job_log")
    return True, ""


def _check_deadline_admit(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker":
        return False, _cap_notice("unsup_deadline_worker")
    if not caps.deadline:
        return False, _cap_notice("unsup_deadline_none")
    return True, ""


def _check_fair_share(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or caps.tenancy in ("ephemeral", "colab_pool"):
        return False, _cap_notice("unsup_fair_eph")
    if caps.home[0] != "shared":
        return False, _cap_notice("unsup_fair_local")
    return True, ""


def _check_platform_renew(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.platform_ops == "scm":
        return True, ""
    if caps.platform_ops == "remind":
        return False, _cap_notice("unsup_renew_remind")
    if caps.source == "ephemeral":
        return False, _cap_notice("unsup_renew_eph")
    return False, _cap_notice("unsup_renew_owned")


def _check_platform_grab(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.platform_ops != "scm" or caps.link != "ssh":
        if caps.platform_ops == "remind":
            return False, _cap_notice("unsup_grab_remind")
        if caps.source == "ephemeral":
            return False, _cap_notice("unsup_grab_eph")
        return False, _cap_notice("unsup_grab_other")
    if caps.tenancy == "borrowed":
        return False, _cap_notice("unsup_grab_borrowed")
    if caps.pool is not None:
        return False, _cap_notice("unsup_grab_pool")
    return True, ""


def _check_lease_remind(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.lifetime in ("leased", "ttl"):
        return True, ""
    return False, _cap_notice("unsup_lease_owned")


def _check_rocm(caps: HostCaps, rt: HostRuntime | None) -> tuple[bool, str]:
    if not rt or rt.accel != "rocm" or caps.tenancy == "borrowed" or caps.source == "ephemeral":
        return False, _cap_notice("unsup_rocm")
    if rt.gpu_error:
        key = {"cli_missing": "unsup_rocm_cli", "process_unavailable": "unsup_rocm_process"}
        return False, _cap_notice(key.get(rt.gpu_error, "unsup_rocm_sample"))
    return True, ""


def _check_keepalive(caps: HostCaps, rt: HostRuntime | None) -> tuple[bool, str]:
    if rt and rt.accel == "rocm":
        return False, _cap_notice("unsup_ka_rocm")
    if caps.keepalive != "own":
        if caps.source == "member":
            return False, _cap_notice("unsup_ka_member")
        if caps.source == "ephemeral":
            return False, _cap_notice("unsup_ka_eph")
        if caps.home[0] == "local":
            return False, _cap_notice("unsup_ka_local")
        return False, _cap_notice("unsup_ka_other")
    if rt is not None and rt.os == "windows":
        return False, _cap_notice("unsup_ka_win")
    if rt is not None and rt.accel == "mps":
        return False, _cap_notice("unsup_ka_mps")
    return True, ""


def _check_disk_scan_shared(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.disk_scan == "shared":
        return True, ""
    if caps.source == "guest":
        return False, _cap_notice("unsup_scan_shared_guest")
    if caps.source == "member":
        return False, _cap_notice("unsup_scan_shared_member")
    if caps.disk_scan == "work":
        return False, _cap_notice("unsup_scan_shared_work")
    return False, _cap_notice("unsup_scan_shared_eph")


def _check_disk_scan_work(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.disk_scan == "work":
        return True, ""
    if caps.source in ("guest", "member"):
        return False, _cap_notice("unsup_scan_work_guest")
    if caps.disk_scan == "shared":
        return False, _cap_notice("unsup_scan_work_shared")
    return False, _cap_notice("unsup_scan_work_eph")


def _check_scratch_expire(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.source == "ephemeral" or caps.home[0] == "ephemeral":
        return False, _cap_notice("unsup_scratch_eph")
    if caps.runner != "worker":
        return False, _cap_notice("unsup_scratch_worker")
    if caps.home[0] != "local" or caps.disk_scan != "work":
        return False, _cap_notice("unsup_scratch_shared")
    return True, ""


def _check_worker_ctrl(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or "worker_start" not in caps.ops:
        return False, _cap_notice("unsup_worker_ctrl")
    return True, ""


def _check_fleet_usage(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.tenancy == "colab_pool":
        return False, _cap_notice("unsup_usage_colab_pool")
    if caps.runner != "worker" or caps.tenancy == "ephemeral":
        return False, _cap_notice("unsup_usage_eph")
    if caps.tenancy == "personal":
        return False, _cap_notice("unsup_usage_personal")
    if caps.tenancy == "owner_shared":
        return False, _cap_notice("unsup_usage_owner_shared")
    if caps.tenancy == "member_auto":
        return False, _cap_notice("unsup_usage_member")
    if caps.source == "guest":
        return False, _cap_notice("unsup_usage_guest")
    return True, ""


def _check_gpu_idle_tight(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.billing == "hourly":
        return True, ""
    return False, _cap_notice("unsup_idle_tight")


def _maintenance_public(c: HostCaps) -> bool:
    return c.source == "hosts" and c.tenancy == "public" and c.link == "ssh"


def _check_maintenance(c: HostCaps, rt: HostRuntime | None) -> tuple[bool, str]:
    if c.source != "hosts" or c.tenancy == "borrowed" or c.runner != "worker" or not {"fetch", "override"} <= c.ops:
        return False, _cap_notice("unsup_maint")
    return True, ""


FEATURE_NEEDS: dict[str, FeatureSpec] = {
    "host_maint": FeatureSpec("主机维护", "预约截止并等待任务自然排空", _check_maintenance),
    "win_maint_task": FeatureSpec("Windows 自动更新", "本地看板宿主的独立维护任务",
        lambda c, rt: (True, "") if _check_maintenance(c, rt)[0] and c.tenancy == "public" and rt and rt.win_maint_ready
        else (False, _cap_notice("unsup_win_maint"))),
    "shared_board": FeatureSpec(
        "共享主机看板", "在算力池页汇总多人共享的独立主机",
        lambda c, _rt: (True, "") if c.home[0] == "local" and c.tenancy in ("public", "owner_shared")
        and not c.pool else (False, _cap_notice("unsup_shared_board")),
    ),
    "platform_fault": FeatureSpec(
        "平台故障待修",
        "记录 SCM 主机的故障待修状态，暂停普通掉线提醒",
        lambda c, _rt: (True, "") if c.link == "ssh" and c.platform_ops == "scm" else (False, _cap_notice("unsup_platform_fault")),
    ),
    "queue": FeatureSpec(
        "清单排队与多车道",
        "通过 worker 登记清单文件并按 par 并行调度",
        lambda c, _rt: _need_worker(c, "unsup_queue"),
    ),
    "per_host1": FeatureSpec(
        "清单单机并发上限",
        "按清单限制每台主机同时认领的行数，执行端须声明 per_host1",
        lambda c, _rt: _need_worker(c, "unsup_queue") if c.tenancy != "colab_pool" else (False, _cap_notice("unsup_per_host1")),
    ),
    "deps_local": FeatureSpec(
        "同机任务依赖（after=）",
        "在同一台主机上按 after= 依赖自动顺序放行",
        lambda c, _rt: _need_worker(c, "unsup_deps_local"),
    ),
    "deps_cross_host": FeatureSpec(
        "跨主机任务依赖（after=）",
        "跨多台主机（含共享盘、独立 SSH、出站 Agent 与临时实例上游）经共享盘或看板中转 deps_board 追踪 after= 前置任务状态",
        _check_deps_cross_host,
    ),
    "needs_local": FeatureSpec(
        "本地依赖缓存（needs=）",
        "开跑前将大文件拷贝到本地盘并校验完整性",
        lambda c, _rt: _need_worker(c, "unsup_needs_local"),
    ),
    "gang_local": FeatureSpec(
        "同机成组起跑（gang=）",
        "同机多任务按 gang= 预留资源并同步起跑",
        lambda c, _rt: _need_worker(c, "unsup_gang_local_eph"),
    ),
    "gang_cross_host": FeatureSpec(
        "跨主机成组起跑（gang=）",
        "跨多台共享盘主机同步起跑与联动终止",
        _check_gang_cross_host,
    ),
    "joint_claim": FeatureSpec(
        "联合清单授权",
        "共有池成员可接收清单级授权，另需 worker 声明联合协议",
        lambda c, rt: _check_pool_join(c, rt) if c.pool else (False, _cap_notice("unsup_joint_claim")),
    ),
    "pool_fair_scope": FeatureSpec(
        "同盘公平份额互通",
        "共有池成员可互通公平用量，另需组内在用 worker 均声明互通协议",
        lambda c, rt: _check_pool_join(c, rt) if c.pool else (False, _cap_notice("unsup_pool_fair_scope")),
    ),
    "pool_auto_migrate": FeatureSpec(
        "短时池自动移池",
        "联合清单在起步期确认严重低估且有合规长时池时自动停下重排",
        lambda c, rt: FEATURE_NEEDS["joint_claim"].check(c, rt),
    ),
    "pool_job_limit": FeatureSpec(
        "单格任务时长上限",
        "共有池成员和代领主机按执行池限长，同类先试跑一条，超限后拦截后续同类",
        _check_pool_claim,
    ),
    "pool_claim": FeatureSpec(
        "共享清单逐行认领",
        "从算力池或同盘域（domain）共享队列自动逐行认领任务",
        _check_pool_claim,
    ),
    "quiet_offline": FeatureSpec(
        "离线静默",
        "保留离线状态，关闭掉线和恢复提醒",
        lambda c, rt: (True, "") if external_host_caps(c) else (False, _cap_notice("unsup_quiet_offline")),
    ),
    "pool_join": FeatureSpec(
        "加入共有算力池",
        "作为常驻共享盘节点加入 [pools.*] 共有算力池",
        _check_pool_join,
    ),
    "pause": FeatureSpec(
        "暂停 / 优先 / drain 临时指令",
        "按项目或主机下发 pause / focus / drain 调度指令",
        _check_pause,
    ),
    "target_pause": FeatureSpec(
        "管理员暂停放行",
        "按主机或所属算力池暂停新任务，可指定放行项目",
        lambda c, rt: (False, _cap_notice("unsup_target_pause_eph")) if c.source == "ephemeral" else _check_pause(c, rt),
    ),
    "crash_hold": FeatureSpec(
        "修复缓冲期",
        "在失败主机延长或提前释放多卡、整机独占任务的修复预约",
        _check_pause,
    ),
    "job_kill": FeatureSpec(
        "单任务受控终止（queue kill）",
        "通过看板或 CLI 终止单个运行中任务",
        _check_job_kill,
    ),
    "job_retry": FeatureSpec(
        "失败任务受控重跑（queue retry）",
        "清除失败/冻结标记使任务重新进入排队",
        _check_job_retry,
    ),
    "maintenance_retry": FeatureSpec(
        "运维代操作",
        "内网管理员代为重跑公共资源上的单条失败任务",
        lambda c, rt: _check_job_retry(c, rt) if _maintenance_public(c)
        else (False, _cap_notice("unsup_maintenance")),
    ),
    "maintenance_kill": FeatureSpec(
        "运维代终止",
        "内网管理员代为终止公共资源上的单条在跑任务",
        lambda c, rt: _check_job_kill(c, rt) if _maintenance_public(c)
        else (False, _cap_notice("unsup_maintenance")),
    ),
    "job_log": FeatureSpec(
        "在线查看任务日志（queue log）",
        "远程读取指定任务的完整或尾部日志",
        _check_job_log,
    ),
    "admit_resource": FeatureSpec(
        "显存 / 内存 / CPU 自动准入",
        "按历史用量估计与实时余量决定是否放行",
        lambda c, _rt: _need_worker(c, "unsup_admit_resource"),
    ),
    "deadline_admit": FeatureSpec(
        "到期前截止准入",
        "在租期或借用截止前自动拦截预计跑不完的任务",
        _check_deadline_admit,
    ),
    "fair_share": FeatureSpec(
        "跨主机公平份额",
        "按项目与人员权重跨主机衰减累计卡时并公平排位",
        _check_fair_share,
    ),
    "platform_renew": FeatureSpec(
        "平台续租与开关机",
        "经看板对 SCM 平台服务器执行续租、开关机与换人",
        _check_platform_renew,
    ),
    "platform_grab": FeatureSpec(
        "目标池自动抢卡",
        "对 SCM 非借用、非共有算力池主机创建一次性跨池先开后停抢卡任务",
        _check_platform_grab,
    ),
    "task_lease": FeatureSpec(
        "SCM 长任务提醒",
        "按周期租期提醒项目主人和实验会话核查任务断点",
        lambda c, _rt: (True, "") if c.platform_ops == "scm" and c.source == "hosts" and c.tenancy != "borrowed"
        else (False, _cap_notice("unsup_task_lease")),
    ),
    "lease_remind": FeatureSpec(
        "租期 / 时长到期提醒",
        "在到期前按阈值推送续租或保存产物提醒",
        _check_lease_remind,
    ),
    "rocm_gpu": FeatureSpec(
        "AMD GPU 调度",
        "通过 AMD SMI 核实显存和进程后按物理卡放行",
        _check_rocm,
    ),
    "keepalive": FeatureSpec(
        "worker 自动 GPU 保活",
        "空闲时自动启保活、任务要卡时自动停保活",
        _check_keepalive,
    ),
    "disk_scan_shared": FeatureSpec(
        "共享盘用量扫描",
        "按项目与人员周期扫描集群共享盘目录与增长告警",
        _check_disk_scan_shared,
    ),
    "disk_scan_work": FeatureSpec(
        "本机工作盘扫描与闸门",
        "扫描独立主机工作目录并在余量过低时暂停放行",
        _check_disk_scan_work,
    ),
    "scratch1": FeatureSpec(
        "任务暂存预算",
        "按 scratch= 声明和临时盘有效余量放行，需新版 worker 和可用的临时盘采样",
        lambda c, rt: _need_worker(c, "unsup_scratch_budget"),
    ),
    "scratch_expire": FeatureSpec(
        "过期单格临时目录自动回收",
        "持久独立机每小时后台检查 .tmp/jobs，仅回收目录与内容均超过 7 天未改且无活跃引用的单格残留（临时实例与共享盘主机不启用）",
        _check_scratch_expire,
    ),
    "worker_ctrl": FeatureSpec(
        "远程启停 / 限流 worker",
        "经看板或 CLI 部署、重启、停止或按 tag 限流 worker",
        _check_worker_ctrl,
    ),
    "worker_alert": FeatureSpec(
        "worker 持续异常推送",
        "worker 异常、资源停止放行、GPU 采样失败或反复 OOM 时通知管理员或机主",
        lambda c, rt: (False, _cap_notice("unsup_worker_alert_eph")) if c.source == "ephemeral" else _need_worker(c, "unsup_worker_alert_noworker"),
    ),
    "compute_scope": FeatureSpec(
        "项目可用算力范围管控",
        "在项目「可用算力」中勾选或排除目标主机",
        lambda c, _rt: (
            (False, _cap_notice("unsup_compute_scope"))
            if (c.runner != "worker" or c.source == "ephemeral")
            else (True, "")
        ),
    ),
    "fleet_usage": FeatureSpec(
        "纳入组内使用记录",
        "按小时采样记录整机与按人实验占比进组内使用记录（仅公共固定机与 SCM 自用机，严格排除个人机与临时实例）",
        _check_fleet_usage,
    ),
    "task_env": FeatureSpec(
        "统一任务环境变量（$LABMON_PROJ / $LABMON_PUBLIC / $LABMON_SHARED / 硬件自省）",
        "统一 worker 执行端为任务注入只读项目、公共资源和共享盘路径及硬件自省变量（LABMON_GPU_TYPE / LABMON_VRAM_GIB / LABMON_RAM_GIB；推模式 Notebook track / attach 不拉起子进程）",
        lambda c, _rt: (
            (True, "")
            if c.runner == "worker"
            else (False, _cap_notice("unsup_task_env"))
        ),
    ),
    "colab_drive_share": FeatureSpec(
        "Colab 池个人目录授权", "由池主供给端按实际授权范围执行",
        lambda c, rt: (True, "") if c.tenancy == "colab_pool" else (False, _cap_notice("unsup_colab_drive_share")),
    ),
    "colab_drive_public": FeatureSpec(
        "Colab 池公共资源", "按清单在本机复用本池只读缓存，需供给端和公共授权就绪",
        lambda c, rt: FEATURE_NEEDS["colab_drive_sync"].check(c, rt),
    ),
    "colab_drive_sync": FeatureSpec(
        "Colab 池自动同步", "受管租约按供给端能力、成员绑定和本次计划执行",
        lambda c, rt: FEATURE_NEEDS["colab_warm_reuse"].check(c, rt),
    ),
    "colab_pool_admission": FeatureSpec(
        "Colab 池寿命与 CU 准入", "按物理卡寿命、池余额和成员近七天用量检查新申请与派单",
        lambda c, rt: FEATURE_NEEDS["colab_warm_reuse"].check(c, rt),
    ),
    "colab_vm_slots": FeatureSpec(
        "Colab 同卡任务隔离", "仅受管实例上报槽位协议后可用，调度仍按单任务派发",
        lambda c, rt: FEATURE_NEEDS["colab_warm_reuse"].check(c, rt),
    ),
    "agent_auto_update": FeatureSpec(
        "Agent 自动更新", "常驻 Agent 通过 HTTPS 更新控制进程，保留在跑的实验",
        lambda c, _rt: ((True, "") if c.link == "agent" and c.source != "ephemeral"
                        else (False, _cap_notice("unsup_agent_auto_update"))),
    ),
    "recovery_cancel_protocol": FeatureSpec(
        "Colab 取消保卡重接", "供给端和看门狗均支持无凭据核验后才可手动释卡",
        lambda c, rt: (FEATURE_NEEDS["colab_runtime_guard"].check(c, rt) if rt and rt.recovery_cancel_protocol == 1
                       else (False, _cap_notice("unsup_colab_agent_recovery"))),
    ),
    "colab_agent_recovery": FeatureSpec(
        "Colab 热卡保卡重接", "供给端和实例均支持恢复协议时，可重接受限通道核对原租约",
        lambda c, rt: (FEATURE_NEEDS["colab_warm_reuse"].check(c, rt) if rt and rt.recovery_ready
                       else (False, _cap_notice("unsup_colab_agent_recovery"))),
    ),
    "colab_result_isolation": FeatureSpec(
        "Colab 未交付产物隔离", "供给端和受管实例均确认隔离协议后才可保留本地结果并复用",
        lambda c, rt: (FEATURE_NEEDS["colab_runtime_guard"].check(c, rt) if rt and rt.isolation_ready
                       else (False, _cap_notice("unsup_colab_result_isolation"))),
    ),
    "colab_prepare_cancel": FeatureSpec(
        "Colab 输入准备撤销", "按启动号和代次核验撤销记录，已核实的旧版单槽可限次兼容撤销",
        lambda c, rt: FEATURE_NEEDS["colab_runtime_guard"].check(c, rt),
    ),
    "colab_runtime_guard": FeatureSpec(
        "Colab 池独立看门狗",
        "托管实例按租约代次保护结果并限时释放，实际启用以实例上报为准",
        lambda c, rt: FEATURE_NEEDS["colab_warm_reuse"].check(c, rt),
    ),
    "colab_warm_reuse": FeatureSpec(
        "Colab 池互信热卡连续复用",
        "仅对 Colab 池托管临时 Agent 实例开放 pool_lease_start / pool_lease_reset，支持单卡连跑池内多成员任务并做显存/目录/断点重置",
        lambda c, _rt: (
            (True, "")
            if (c.tenancy == "colab_pool" and c.link == "agent" and COLAB_POOL_OPS.issubset(c.ops))
            else (False, _cap_notice("unsup_colab_warm_reuse"))
        ),
    ),
    "gpu_idle_tight": FeatureSpec(
        "按 CU 速率收紧 GPU 空转告警",
        "按时/按 CU 计费临时实例启用收紧版 gpu_idle 门槛并附止损释放建议",
        _check_gpu_idle_tight,
    ),
}


def supports(caps: HostCaps, feature: str, *, runtime: HostRuntime | None = None, lang: str = "zh-CN") -> tuple[bool, str]:
    """查询能力 caps 是否支持功能 feature（唯一实现）：返回 (是否支持, 不支持原因)。
    支持 FEATURE_NEEDS 登记项及动态操作键 `queue_ops:<op>`；未知功能名直接抛出 KeyError。"""
    if feature.startswith("queue_ops:"):
        op = feature.split(":", 1)[1].strip()
        if not op:
            raise KeyError(f"空队列操作名：{feature!r}")
        if op in caps.ops:
            return True, ""
        link_name = _cap_text("link_" + caps.link, lang) if caps.link in LINK_LABELS else caps.link
        return False, _cap_text("unsup_queue_op", lang, link=link_name, op=op)
    spec = FEATURE_NEEDS.get(feature)
    if spec is None:
        raise KeyError(f"未在 FEATURE_NEEDS 登记的功能：{feature!r}")
    ok, why = spec.check(caps, runtime)
    if ok:
        return True, ""
    if not why:
        return False, _cap_text("unsup_default", lang, label=spec.label)
    if isinstance(why, i18n.Notice) and lang != "zh-CN":
        return False, why.render(lang)
    return False, str(why) if lang != "zh-CN" else why


def host_features(caps: HostCaps, *, runtime: HostRuntime | None = None, lang: str = "zh-CN") -> list[dict]:
    """按 FEATURE_NEEDS 顺序生成主机能力明细列表（唯一实现，#690 U4）：
    每项为 {key, label, desc, ok, why}，供主机详情「这台能做什么」、API 与集成测试复用。"""
    out: list[dict] = []
    for key, spec in FEATURE_NEEDS.items():
        ok, why = supports(caps, key, runtime=runtime, lang=lang)
        out.append({
            "key": key,
            "label": spec.label,
            "desc": spec.desc,
            "ok": ok,
            "why": why,
        })
    return out


def host_unsupported(caps: HostCaps, *, runtime: HostRuntime | None = None, lang: str = "zh-CN") -> dict[str, str]:
    """仅返回不支持项的 {feature_key: 原因}（唯一实现，#690 U4）：
    随 attach_caps 写入快照主机条目（不含时间戳、零 ETag 抖动），前端结合 feature_meta() 还原完整能力清单与禁用提示。"""
    out: dict[str, str] = {}
    for key in FEATURE_NEEDS:
        ok, why = supports(caps, key, runtime=runtime, lang=lang)
        if not ok:
            out[key] = why
    return out


def feature_meta() -> list[dict]:
    """返回 FEATURE_NEEDS 的只读元数据列表 [{k, label, desc}, ...]（供 tools/gen_web_meta.py 生成静态资源）。"""
    return [
        {"k": key, "label": spec.label, "desc": spec.desc}
        for key, spec in FEATURE_NEEDS.items()
    ]


# 正交主机档案在文档能力矩阵表头中的短名（顺序与 CAP_PROFILES 严格一致）
CAP_PROFILE_SHORT: dict[str, str] = {
    "scm_self": "自用集群机",
    "member_auto": "组员自动机",
    "guest_borrow": "同盘借来机",
    "swap_borrow": "换人借用机",
    "pub_standalone_ssh": "公共独立 SSH",
    "personal_agent_mac": "个人 Agent Mac",
    "personal_agent_win": "个人共享 Win",
    "leased_other": "外租独立机",
    "pool_member": "算力池成员",
    "colab_ephemeral": "Colab 临时机",
    "colab_agent": "Colab(Agent)",
    "colab_pool": "Colab 池实例",
    "rocm_linux": "AMD Linux",
    "rocm_windows": "AMD Win",
    "rocm_partial": "AMD 缺进程",
}


def render_caps_matrix_md() -> str:
    """由 FEATURE_NEEDS + CAP_PROFILES + supports() 单源生成 Markdown 主机能力对照表（#690 U4 防漂移）。"""
    profiles = list(CAP_PROFILES.values())
    headers = ["功能（`FEATURE_NEEDS`）"] + [CAP_PROFILE_SHORT.get(p.name, p.label) for p in profiles]
    lines = [
        "| " + " | ".join(headers) + " |",
        "| --- | " + " | ".join([":---:"] * len(profiles)) + " |",
    ]
    prof_caps = [
        (
            host_caps(p.cfg, pool_map=p.pool_map),
            host_runtime({**p.cfg, "status": p.runtime_status}),
        )
        for p in profiles
    ]
    for key, spec in FEATURE_NEEDS.items():
        cells = [f"`{key}` {spec.label}"]
        for c, rt in prof_caps:
            ok, _ = supports(c, key, runtime=rt)
            cells.append("✓" if ok else "—")
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


# ---------------- 标准能力档案夹具 CAP_PROFILES ----------------

@dataclass(frozen=True)
class CapProfile:
    """正交主机能力档案（供矩阵元测试与真实上游集成断言复用）。"""
    name: str
    label: str
    cfg: HostConfig
    pool_map: dict[str, dict] | None = None
    runtime_status: dict | None = None
    pool_label: str | None = None
    holder: str | None = None


_SAMPLE_POOL_MAP: dict[str, dict] = {
    "main": {
        "id": "main",
        "host_id": "pool:main",
        "label": "公共池",
        "hosts": ["srv-pool-1"],
        "active_hosts": ["srv-pool-1"],
        "members": ["*"],
        "exclusive": True,
        "worker_home": "/data/labmon/labmon",
        "member_weights": {},
    },
}

CAP_PROFILES: dict[str, CapProfile] = {
    "scm_self": CapProfile(
        name="scm_self",
        label="共享盘常驻自用机（常见默认）",
        cfg={
            "id": "srv-self",
            "label": "srv-self（A6000）",
            "ssh": "u@10.0.0.1",
            "platform_kind": "scm",
            "platform": "http://192.0.2.10/",
            "platform_job": "job-self",
            "lease_days": 7,
            "data_root": "/data/labmon",
            "worker_home": "/data/labmon/labmon",
        },
        runtime_status={"info": {"nproc": 16, "gpus": [{"i": 0, "uuid": "GPU-1", "name": "A6000"}]}},
    ),
    "member_auto": CapProfile(
        name="member_auto",
        label="组员本人自动接入机",
        cfg={
            "id": "srv-member",
            "label": "srv-member（Bob）",
            "ssh": "u@10.0.0.2",
            "platform_kind": "scm",
            "lease_days": 7,
            "share": "private",
            "users": ["bob"],
            "member_auto": True,
            "member_account": "bob",
            "member_holder": "Bob",
            "data_root": "/data/labmon",
            "worker_home": "/data/labmon/labmon",
        },
        runtime_status={"info": {"nproc": 16, "gpus": [{"i": 0, "uuid": "GPU-2", "name": "A6000"}]}},
    ),
    "guest_borrow": CapProfile(
        name="guest_borrow",
        label="同盘借来机",
        cfg={
            "id": "srv-borrow",
            "label": "srv-borrow（借 Carol）",
            "ssh": "u@10.0.0.3",
            "platform_kind": "scm",
            "lease_days": 7,
            "data_root": "/data/labmon",
            "worker_home": "/data/labmon/labmon",
            "borrow": {"holder": "Carol", "since": 1700000000.0, "until": 1700028800.0, "for": ["proj-a"], "light": False},
        },
        runtime_status={"info": {"nproc": 16, "gpus": [{"i": 0, "uuid": "GPU-3", "name": "A6000"}]}},
        holder="Carol",
    ),
    "swap_borrow": CapProfile(
        name="swap_borrow",
        label="换人方式借用的共享盘主机",
        cfg={
            "id": "srv-swap",
            "label": "srv-swap（换自 Dave）",
            "ssh": "u@10.0.0.5",
            "platform_kind": "scm",
            "platform": "http://192.0.2.10/",
            "platform_job": "job-swap",
            "lease_days": 7,
            "data_root": "/data/labmon",
            "worker_home": "/data/labmon/labmon",
            "borrow": {"holder": "Dave", "since": None, "until": 1700028800.0, "for": None, "swap": True},
        },
        runtime_status={"info": {"nproc": 16, "gpus": [{"i": 0, "uuid": "GPU-S", "name": "A6000"}]}},
        holder="Dave",
    ),
    "pub_standalone_ssh": CapProfile(
        name="pub_standalone_ssh",
        label="公共固定独立 SSH 主机",
        cfg={
            "id": "ext-pub",
            "label": "ext-pub（4090）",
            "ssh": "u@203.0.113.10",
            "standalone": True,
            "platform_kind": "none",
            "share": "private",
            "users": ["alice", "bob"],
            "data_root": "/srv/labmon",
        },
        runtime_status={"info": {"nproc": 32, "gpus": [{"i": 0, "uuid": "GPU-4", "name": "RTX 4090"}]}},
    ),
    "personal_agent_mac": CapProfile(
        name="personal_agent_mac",
        label="个人 Agent macOS（Apple Silicon MPS）",
        cfg={
            "id": "mac-bob",
            "label": "Bob Mac",
            "transport": "agent",
            "standalone": True,
            "platform_kind": "none",
            "share": "private",
            "owner": "bob",
            "users": ["bob"],
            "data_root": "~/.local/share/labmon/work",
        },
        runtime_status={
            "info": {
                "os": "darwin",
                "nproc": 12,
                "gpus": [{"i": 0, "uuid": "mps-0", "name": "Apple Silicon (MPS)", "backend": "mps"}],
            },
        },
    ),
    "personal_agent_win": CapProfile(
        name="personal_agent_win",
        label="个人共享 Agent Windows 主机",
        cfg={
            "id": "win-bob",
            "label": "Bob Win",
            "transport": "agent",
            "standalone": True,
            "platform_kind": "none",
            "share": "private",
            "owner": "bob",
            "users": ["bob", "alice"],
            "data_root": "D:/labmon",
        },
        runtime_status={
            "info": {
                "os": "windows",
                "nproc": 16,
                "gpus": [{"i": 0, "uuid": "GPU-W", "name": "RTX 4080"}],
            },
        },
    ),
    "leased_other": CapProfile(
        name="leased_other",
        label="外平台租用独立 SSH 主机",
        cfg={
            "id": "rent-a",
            "label": "外租 4090",
            "ssh": "u@203.0.113.20",
            "standalone": True,
            "platform_kind": "other",
            "lease_until": "2026-12-20 18:00",
            "share": "private",
            "data_root": "/root/labmon",
        },
        runtime_status={"info": {"nproc": 16, "gpus": [{"i": 0, "uuid": "GPU-R", "name": "RTX 4090"}]}},
    ),
    "pool_member": CapProfile(
        name="pool_member",
        label="共有算力池成员主机",
        cfg={
            "id": "srv-pool-1",
            "label": "srv-pool-1（A6000）",
            "ssh": "u@10.0.0.4",
            "platform_kind": "scm",
            "platform": "http://192.0.2.10/",
            "platform_job": "job-pool",
            "lease_days": 7,
            "share": "pool",
            "users": ["*"],
            "data_root": "/data/labmon",
            "worker_home": "/data/labmon/labmon",
        },
        pool_map=_SAMPLE_POOL_MAP,
        runtime_status={"info": {"nproc": 16, "gpus": [{"i": 0, "uuid": "GPU-P", "name": "A6000"}]}},
        pool_label="公共池",
    ),
    "colab_ephemeral": CapProfile(
        name="colab_ephemeral",
        label="Colab 主动上报临时实例",
        cfg={
            "id": "colab-l4-1",
            "label": "Colab L4",
            "ephemeral": True,
            "project": "proj-a",
            "accel": "L4",
            "spec": "L4",
            "cu_rate": 1.96,
            "started_at": 1700000000.0,
            "ttl_end": 1700086400.0,
        },
        runtime_status={"info": {"nproc": 12, "gpus": [{"i": 0, "uuid": "GPU-C", "name": "NVIDIA L4"}]}},
    ),
    "colab_agent": CapProfile(
        name="colab_agent",
        label="Colab 临时 Agent 统一 worker 实例",
        cfg={
            "id": "colab-a100-1",
            "label": "Colab A100（worker）",
            "ephemeral": True,
            "transport": "agent",
            "mode": "agent",
            "project": "proj-a",
            "worker_home": "/tmp/labmon/colab-a100-1/labmon",
            "data_root": "/tmp/labmon/colab-a100-1",
            "accel": "A100",
            "spec": "A100",
            "cu_rate": 11.77,
            "started_at": 1700000000.0,
            "ttl_end": 1700086400.0,
        },
        runtime_status={"info": {"os": "linux", "nproc": 12, "gpus": [{"i": 0, "uuid": "GPU-CA", "name": "NVIDIA A100-SXM4-40GB"}]}},
    ),
    "colab_pool": CapProfile(
        name="colab_pool",
        label="Colab 池托管临时 Agent 实例",
        cfg={
            "id": "colab-pool-a100-1",
            "label": "Colab 池 A100",
            "ephemeral": True,
            "colab_pool": "colab:alice",
            "transport": "agent",
            "mode": "agent",
            "project": "proj-a",
            "worker_home": "/tmp/labmon/colab-pool-a100-1/labmon",
            "data_root": "/tmp/labmon/colab-pool-a100-1",
            "accel": "A100",
            "spec": "A100",
            "cu_rate": 11.77,
            "started_at": 1700000000.0,
            "ttl_end": 1700086400.0,
        },
        runtime_status={"info": {"os": "linux", "nproc": 12, "gpus": [{"i": 0, "uuid": "GPU-CP", "name": "NVIDIA A100-SXM4-40GB"}]}},
    ),
}

# 静态接入形态相同，仅 GPU 遥测与系统不同。
def _rocm_profile(name: str, base: str, system: str, ok: bool) -> CapProfile:
    cfg = CAP_PROFILES[base].cfg.copy()
    cfg.update(id=name.replace("_", "-"), label=CAP_PROFILE_SHORT[name])
    card = {"i": 1, "name": "AMD Instinct MI300X", "uuid": "rocm-test", "backend": "rocm",
            "total": 196608, "free": 196608, "used": 0, "util": None}
    return CapProfile(name, CAP_PROFILE_SHORT[name], cfg,
                      runtime_status={"info": {"os": system, "nproc": 16, "gpus": [card]}, "gpu_procs_ok": ok})


CAP_PROFILES.update(
    rocm_linux=_rocm_profile("rocm_linux", "pub_standalone_ssh", "linux", True),
    rocm_windows=_rocm_profile("rocm_windows", "personal_agent_win", "windows", True),
    rocm_partial=_rocm_profile("rocm_partial", "pub_standalone_ssh", "linux", False),
)
