"""推模式轻量临时主机（Google Colab、Kaggle 等无固定 SSH 与实验室共享盘的算力节点，#213）。

状态存放在 <状态目录>/ephemeral/<host_id>.json，绝不写入 hosts.toml，也不写入 labmon/disk.py。
- 入口：POST /api/ephemeral/push（serve.ROUTES：project 作用域、归属校验、128 KiB 请求体上限、主备租约）。
- 生命周期：以服务端时钟与 last_seen 判定 online → down（重启宽限取 max(last_seen, deploy.RUNNING["started"])）；
  心跳超时或退出时若仍有 running 任务，自动结转为 failed 并经 overview._keep_usage 写入 SQLite usage 表；
  已结束实例统一保留 7 天展示，满 7 天自动隐藏并清理状态文件与曲线文件（usage 保留 30 天）。
- 协同与隔离：检测同项目多在线实例同时 running 相同 job_id 返回 warnings 并产 ephemeral_dup: 告警；
  云盘剩余低于 CLOUD_LOW_GB（1 GiB）标红并产项目级会话告警 disk_low:。
"""
from __future__ import annotations

import calendar
import functools
import hashlib
from collections import OrderedDict
import datetime
from .worker.osutil import file_lock
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Literal, Mapping, Protocol, Sequence, cast, overload

from . import host_series as HS
from . import caps as CP
from . import colab_cli as CC
from .colab_drive_sync import asset_categories
from .colab_pool.slot_reap import lease_snapshot
from .caps import is_ephemeral_agent as _is_agent_rec
from . import deploy as DP
from . import lease as LS
from . import projects as PJ
from . import store as DB
from . import util
from .config import GIB, POOL, all_hosts, fmt_dur, fmt_time, pick_color
from .records import log_events
from .state import file_sig, load_json, save_json, state_dir, state_root
from .worker import pure as WP
from .worker.pure import overrun_left

if TYPE_CHECKING:
    from .config import Actor

    _Buckets = list[tuple[float, float, str, str]]
    _Span = tuple[float, float, int, float | None, str, str, str, float | None, str]
    _UnionSpans = dict[tuple[str, str, str], list[tuple[float, float, float | None]]]

    class _Channel(Protocol):
        cond: threading.Condition
        instance_id: str | None
        closed: bool
        stop_requested: bool

    class _AgentAPI(Protocol):
        """注册流程接收延迟加载的 Agent 模块，只依赖下列操作。"""
        def token_info(self, hid: str) -> dict | None: ...
        def revoke_token(self, hid: str) -> bool: ...
        def clear_host(self, hid: str) -> None: ...
        def issue_ephemeral_token(self, hid: str, *, project: str, instance_id: str, by: str, t: float) -> tuple[str, dict]: ...
        def _chan(self, hid: str) -> _Channel: ...
        def set_put(self, hid: str, put_files: dict) -> bool: ...

EPHEMERAL_QUEUE = "ephemeral"
HOST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
INSTANCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
USER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
RESERVED_HOSTS = frozenset({POOL, "__local__", "all"})

TTL_DEFAULT = 180
TTL_MIN = 90
TTL_MAX = 600
HANDOVER_DEFAULT_S = 600
HANDOVER_MAX_S = 3600
NEXT_HEARTBEAT_S = 30
PUSH_MAX_BYTES = 128 * 1024
COLAB_MAX_BYTES = 8 * 1024
CLEANUP_MAX_BYTES = 8 * 1024
MIN_PUSH_GAP_S = 5.0
MAX_ACTIVE_PER_PROJECT = 5
STORAGE_MAX = 4
GPUS_MAX = 16
JOBS_MAX = 128
LABEL_MAX = 60
ACCEL_MAX = 32
LAST_LINE_MAX = 200
RELEASE_REASON_MAX = 120
ARTIFACT_DIR_MAX = 256
CLOUD_LOW_GB = 1.0
MAX_RUN_HOURS = 24.0
MAX_RUN_S = int(MAX_RUN_HOURS * 3600)
TTL_WARN_LEFT_S = 2 * 3600
TTL_OVERRUN_MARGIN_S = 15 * 60
PURGE_S = 7 * 86400
OVERVIEW_HIDE_S = PURGE_S
OVERVIEW_LOST_HIDE_S = PURGE_S
COLAB_SYNC_STALE_S = 1800        # 个人 Colab 同步快照满 30 分钟算过时（colab_sync_stale，#520）
COLAB_LOW_CU = 20.0              # colab_budget：余额低于这么多 CU 算偏低（约 A100 1.5 小时、L4 4 小时，#700）
SPEC_RATE_DAYS = 30              # colab_budget：规格的 CU/hr 回看最近这么多天的用量行（spec_cu_rates，#700）
CU_LOT_TTL_DAYS = 90             # 一批 CU 发放后多久到期（天）：Colab 公开说明是 90 天（以 Colab 页面为准，#700、#742）
CU_LOT_TTL_S = CU_LOT_TTL_DAYS * 86400
SUB_MONTHLY_CU_MAX = 100_000.0   # 月度订阅单期赠额校验上限（#742）
CU_GRANT_TOL = 1.0               # 两次同步之间余额上升超过这么多 CU 才记一批发放（读数两位小数，期间消耗按速率估有误差）
CU_LOTS_MAX = 24                 # 批次账最多留几批（按月发放约两年），多了把最早的两批并成一批
DRIVE_FULL_PCT = 90.0            # labmon status：Drive 用量到这个百分比提示回收站占多少（#700）
DRIVE_API_TIMEOUT_S = 30
DRIVE_CLEANUP_TIMEOUT_S = 60                     # 纯 Python Drive v3 清空回收站超时（秒，#768/#1239）
DRIVE_SHARED_DIRS = asset_categories("personal")
DRIVE_SHARED_SET = frozenset(DRIVE_SHARED_DIRS)
DRIVE_SCAN_SCOPES = frozenset({"full", "labmon_only"})
DRIVE_SCAN_DELTA_BYTES = 64 * 1024 * 1024    # 64 MiB：live = used - trashed 变动满此门槛才触发重扫（#712）
DRIVE_SCAN_COOL_S = 45 * 60                  # 45 分钟默认扫描冷却（LABMON_DRIVE_SCAN_COOL_S 可覆盖，#712）
DRIVE_SCAN_TIMEOUT_S = 30                    # Drive v3 列表扫描独立短超时（秒，#712/#1239）
DRIVE_SCAN_MAX_ENTRIES = 50_000              # 个人与池目录共用条目上限
DRIVE_PROJECTS_MAX = 64                      # 仅限制明细行数，保留项目精确总量
DRIVE_HISTORY_KEEP_S = 30 * 86400            # Drive 走势保留 30 天（#712）
DRIVE_HISTORY_STEP_S = 3600                  # 常规每小时记 1 点（#712）
DRIVE_HISTORY_MIN_GAP_S = 300                # 显著变动时最短追加间隔 5 分钟（#712）
DRIVE_HISTORY_DELTA_GB = 0.06                # 约 64 MiB（#712）
DRIVE_HISTORY_MAX = 200                      # 最多保留 200 个走势点（#712）
COLAB_SYNC_EVERY_S = 900.0       # 本机长跑命令（keepalive、relay）顺带同步 CU 余额的间隔（PeriodicSync，#700）：小于判过时的 30 分钟
UNMONITORED_GAP_S = 600          # ephemeral_unmonitored：首次偏高后要再隔满 10 分钟的一次同步仍偏高才报（避开开卡空档与 --unassign-delay 300 宽限，#676）

JOB_STATUSES = frozenset({"running", "done", "failed"})
STORAGE_KINDS = frozenset({"cloud", "local"})
PHASES = WP.PHASES
PHASE_SET = WP.PHASE_SET
PHASE_LABELS = {
    "provisioning": "抢卡中",
    "staging": "准备中",
    "running": "运行中",
    "postprocess": "收尾中",
    "grace": "保修中",
}
DRIVE_SYNC_STAGES = frozenset({"idle", "pulling", "pushing_ckpt", "pushing_out", "ok", "error"})
DRIVE_SYNC_ERR_KINDS = frozenset({"auth", "rate_limit", "network", "fence", "seqlock", "manifest", "io", "other"})
POSTPROCESS_MAX_MIN = 20                     # postprocess 收尾阶段 gpu_idle 豁免硬时长上限（分钟，#786）：防忘切回或卡死无限空烧 CU
POSTPROCESS_MAX_S = POSTPROCESS_MAX_MIN * 60

_LOCK = threading.Lock()
_READ_CACHE_LOCK = threading.Lock()
_EP_DIR_CACHE: OrderedDict[str, tuple[tuple[int, int, int], tuple[tuple[str, tuple[int, int, int] | None], ...], tuple[dict, ...]]] = OrderedDict()
_EP_FILE_CACHE: OrderedDict[str, tuple[tuple[int, int, int], dict | None]] = OrderedDict()


COLAB_RELAY_HINT = "labmon colab relay -s <会话> --pid <PID> [--log <PATH>] --project <项目ID> --host-id <主机> --job <任务ID>"
COLAB_LAUNCH_RETIRED = (
    "旧式手动直连开卡（labmon colab launch）已停用。请改用托管 Colab 池，依次执行：\n"
    "labmon update\n"
    "labmon colab host install --pool colab:<你的账号>\n"
    "labmon queue new colab:<你的账号> jobs.txt\n"
    "追加任务用 labmon queue add colab:<你的账号> jobs.txt"
)


class EphemeralError(Exception):
    """临时主机上报校验或状态异常，带 HTTP 状态码。"""

    def __init__(self, code: int, msg: str) -> None:
        super().__init__(msg)
        self.code = code
        self.msg = msg


def _dir() -> Path:
    return state_dir() / "ephemeral"


def _file(hid: str) -> Path:
    return _dir() / f"{hid}.json"


def _root_for(hid: str) -> str:
    return f"ephemeral/{hid}"


@contextmanager
def _locked() -> Iterator[None]:
    """ephemeral 状态目录读改写的进程内与跨进程互斥锁。"""
    with _LOCK:
        with file_lock(_dir() / ".lock"):
            yield


def normalize_phase(raw: object, *, allow_none: bool = True) -> str | None:
    """校验并规范化临时主机心跳 phase（唯一实现位于 worker.pure.normalize_phase，#576、#786）：
    允许 provisioning/staging/running/postprocess/grace，大小写不敏感。"""
    try:
        return WP.normalize_phase(raw, allow_none=allow_none)
    except ValueError as e:
        raise EphemeralError(400, str(e)) from None


def effective_phase(raw_phase: str | None, *, online: bool, grace_until: float | None = None) -> str | None:
    """统一判定临时主机有效 phase（唯一实现，#576）：离线为 None；grace 仅由有效 grace_until 派生；其余合法值透传，省略默认 running。"""
    if not online:
        return None
    if grace_until is not None:
        return "grace"
    if raw_phase in PHASE_SET and raw_phase != "grace":
        return raw_phase
    return "running"


def is_running_phase(phase: str | None) -> bool:
    """判断阶段是否处于正式运行态（唯一实现，#576）：省略或 running 视为运行态，非 running 阶段暂停 noprogress 与 ETA 推演。"""
    return phase is None or phase == "running"


def job_phase(j: dict, inst_phase: str | None) -> str | None:
    """一路在跑任务的有效阶段（唯一实现，#684）：实例离线为 None、失败保修（grace）随实例；
    任务行自报的合法阶段优先（grace 只由实例的 grace_until 派生，任务行报的不算），旧客户端不报的随实例。"""
    if inst_phase is None or inst_phase == "grace":
        return inst_phase
    ph = j.get("phase")
    return ph if ph in PHASE_SET and ph != "grace" else inst_phase


def phase_label(phase: str | None) -> str:
    """返回阶段的中文展示标签（唯一实现，#576）。"""
    return PHASE_LABELS.get(phase or "running", str(phase or "运行中"))


def phase_gpu_idle_mode(host_phase: str | None, running_gpu_jobs: Iterable[dict] | None = ()) -> str:
    """统一判定一台主机此刻对 gpu_idle 的阶段豁免模式（唯一实现，#786）：
    - "prep"：处于 provisioning / staging / grace 准备或保修阶段，豁免 gpu_idle；
    - "postprocess"：处于显式收尾阶段，仅在 POSTPROCESS_MAX_S 硬时长上限内豁免 gpu_idle，超时恢复告警；
    - "running"：正式运行态（含多路混排只要存在任意 running 要卡任务），绝不豁免 gpu_idle。"""
    if host_phase in ("provisioning", "staging", "grace"):
        return "prep"
    jobs = list(running_gpu_jobs or ())
    if jobs:
        if any(is_running_phase(j.get("phase")) for j in jobs):
            return "running"
        if any(j.get("phase") == "postprocess" for j in jobs):
            return "postprocess"
        return "prep"
    if host_phase == "postprocess":
        return "postprocess"
    return "running"


HIGH_RAM_GB = 40.0
SPEC_UNKNOWN = "未知规格"
_SPEC_VENDOR = re.compile(r"^(NVIDIA|Tesla)\s+", re.I)
HIGH_RAM_SUFFIX = " 高内存"

# S7（#690 Q14 / #726）：按时/按 CU 计费临时实例 gpu_idle 收紧分档（CU/hr 下限 → 收紧后空转门槛分钟数）
GPU_IDLE_TIERS: tuple[tuple[float, float], ...] = (
    (10.0, 5.0),    # 高耗档（A100 / H100 等 ≥10 CU/hr）
    (3.0, 8.0),     # 中耗档（L4 / V100 等 3–10 CU/hr）
    (0.0, 10.0),    # 常规档（T4 等 <3 CU/hr）
)
_HIGH_CU_ACCEL_RE = re.compile(r"(?:^|[^A-Za-z0-9]|\d+x)(H100|H200|B200|A100)\b", re.I)
_MID_CU_ACCEL_RE = re.compile(r"(?:^|[^A-Za-z0-9]|\d+x)(L4|V100|A10G|A10|L40S?|RTX\s*4090|RTX\s*5090)\b", re.I)
_CLOUD_REMOTE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,31}:")
_DRIVE_MOUNT_PREFIXES = ("/content/drive", "/gdrive")


def cu_spec_key(spec: str) -> str:
    """计费查询复用推模式型号识别，保留多卡数量与高内存档。"""
    from .labmon_ephemeral import detect_accel
    base = spec.removesuffix(HIGH_RAM_SUFFIX).strip()
    if not base:
        return ""
    count = re.match(r"^(\d+x)\s*", base, re.I)
    name = base[count.end():] if count else base
    short = detect_accel([{"name": spec_of(name)}])
    return (count.group(1).lower() if count else "") + short + (HIGH_RAM_SUFFIX if spec.endswith(HIGH_RAM_SUFFIX) else "")


def effective_cu_rate(hd: dict | None, *, spec_rates: dict[str, float] | None = None) -> tuple[float | None, str]:
    """解析临时实例的有效 CU/hr 速率与展示说明（唯一实现，#690 S7 / #726）：
    1. 实例上报的 cu_rate（经 _valid_cu_rate 校验 > 0）；
    2. 未上报时取同规格最近观测速率（spec_rates[spec]）；
    3. 均缺失时返回 (None, 规格或加速器名)，绝不伪造实测速率数字。"""
    hd = hd or {}
    rate = _valid_cu_rate(hd.get("cu_rate"))
    if rate is not None:
        return rate, f"约 {rate:g} CU/hr"
    spec = str(hd.get("spec") or "").strip()
    if not spec:
        accel = rec_accel(hd)
        spec = spec_of(accel, rec_mem_gb(hd)) if accel else ""
    if spec and spec_rates:
        key = cu_spec_key(spec)
        sr = _valid_cu_rate(spec_rates.get(key)) or _valid_cu_rate(spec_rates.get(spec))
        if sr is None and not spec.endswith(HIGH_RAM_SUFFIX) and rec_mem_gb(hd) is None and not hd.get("spec"):
            sr = _valid_cu_rate(spec_rates.get(key + HIGH_RAM_SUFFIX))
        if sr is not None:
            return sr, f"约 {sr:g} CU/hr"
    label = spec or rec_accel(hd)
    return None, (label if label and label != SPEC_UNKNOWN else "")


def gpu_idle_threshold(
    hd: dict | None,
    base_min: float,
    *,
    spec_rates: dict[str, float] | None = None,
) -> tuple[float, float | None, str]:
    """按 CU/hr 速率收紧临时实例的 gpu_idle 空转门槛（唯一实现，#690 S7 / #726）：
    返回 (有效门槛分钟数, 有效 CU/hr 速率或 None, 速率/规格描述)。
    收紧后的门槛始终不超过项目配置的 base_min（且不低于 1 分钟）：
    - 高耗档（≥10 CU/hr，或 H100/A100/B200 等）：min(base_min, 5)；
    - 中耗档（≥3 CU/hr，或 L4/V100/A10G 等）：min(base_min, 8)；
    - 常规档（其余 GPU 临时实例）：min(base_min, 10)。"""
    hd = hd or {}
    rate, desc = effective_cu_rate(hd, spec_rates=spec_rates)
    tight = GPU_IDLE_TIERS[-1][1]
    if rate is not None:
        for lo, mins in GPU_IDLE_TIERS:
            if rate >= lo:
                tight = mins
                break
    else:
        gpu_names = [str(g.get("name") or "") for g in hd.get("gpus") or () if isinstance(g, dict)]
        accel = " ".join(filter(None, (str(hd.get("accel") or ""), str(hd.get("spec") or ""), rec_accel(hd), *gpu_names)))
        if _HIGH_CU_ACCEL_RE.search(accel):
            tight = GPU_IDLE_TIERS[0][1]
        elif _MID_CU_ACCEL_RE.search(accel):
            tight = GPU_IDLE_TIERS[1][1]
    eff = max(1.0, min(float(base_min), tight))
    return eff, rate, desc


def _norm_vol_path(p: str) -> str:
    s = p.strip().replace("\\", "/")
    while len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    return s


def _path_under(path: str, prefix: str, *, case_insensitive: bool = False) -> bool:
    a = path.lower() if case_insensitive else path
    b = prefix.lower() if case_insensitive else prefix
    if b == "/":
        return a.startswith("/")
    return a == b or a.startswith(b + "/")


def artifact_vol(artifact_dir: str | None, storage: list[dict] | None = None) -> dict | None:
    """判定临时实例任务产物目录落在 Google Drive 还是容器本地盘（唯一实现，#690 S8 / #726）：
    - 优先按实例上报的 storage / mounts（{kind: "cloud"|"local", path}）做路径段边界最长前缀匹配；
    - 未传 storage 或未命中时按规则兜底：/content/drive（含子路径）或云盘远端前缀（如 drive:...）归为 "drive"，
      其余路径归为 "local"；
    - 返回 {vol: "drive"|"local", persistent: bool, label: str, hint: str}；空路径返回 None。"""
    if not isinstance(artifact_dir, str) or not artifact_dir.strip():
        return None
    raw = artifact_dir.strip()
    vol: str | None = None
    if _CLOUD_REMOTE_RE.match(raw):
        vol = "drive"
    else:
        norm = _norm_vol_path(raw)
        best_len = -1
        for item in storage or ():
            if not isinstance(item, dict):
                continue
            sp = item.get("path")
            sk = item.get("kind")
            if not isinstance(sp, str) or not sp.strip() or sk not in STORAGE_KINDS:
                continue
            snp = _norm_vol_path(sp)
            if _path_under(norm, snp) and len(snp) > best_len:
                best_len = len(snp)
                vol = "drive" if sk == "cloud" else "local"
        # 已知 Google Drive 子挂载路径（如 /content/drive/...）参与同一最长前缀比对，
        # 避免客户端未传 --drive-root 时默认上报的 /content 本地父目录覆盖真实 Drive 子路径（#726）
        for pfx in _DRIVE_MOUNT_PREFIXES:
            snp = _norm_vol_path(pfx)
            if _path_under(norm, snp, case_insensitive=True) and len(snp) >= best_len:
                best_len = len(snp)
                vol = "drive"
        if vol is None:
            vol = "local"
    if vol == "drive":
        return {
            "vol": "drive",
            "persistent": True,
            "label": "Google Drive",
            "hint": "实例释放后保留",
        }
    return {
        "vol": "local",
        "persistent": False,
        "label": "容器本地盘",
        "hint": "实例销毁即丢失，请先同步至 Drive 或拷回本机再释放",
    }


def artifact_vol_text(artifact_dir: str | None, storage: list[dict] | None = None, *, short: bool = False) -> str:
    """将产物目录与落盘位置格式化为统一中文说明（唯一实现，#690 S8 / #726）。"""
    info = artifact_vol(artifact_dir, storage)
    if info is None:
        return ""
    raw = str(artifact_dir).strip()
    if short:
        tag = "Drive · 释放后保留" if info["persistent"] else "本地盘 · 销毁即丢失"
        return f"{raw}（{tag}）"
    return f"{raw}（{info['label']}，{info['hint']}）"


def rec_mem_gb(rec: Mapping[str, Any]) -> float | None:
    """临时主机记录里的实例内存上限（GiB），没报或为 0 时为 None。"""
    mem = rec.get("mem") if isinstance(rec, Mapping) else None
    lim = mem.get("limit_gb") if isinstance(mem, dict) else None
    if isinstance(lim, bool) or not isinstance(lim, (int, float)) or not math.isfinite(float(lim)) or lim <= 0:
        return None
    return round(float(lim), 2)


def spec_of(accel: str | None, mem_gb: float | None = None) -> str:
    """临时实例的规格名（唯一实现，#677）：抢卡随机分配、关掉开不回来，历史与分组按规格不按实例名。
    规格 = 客户端上报的 accel（L4、2xT4、TPU v5e-1、CPU…，去掉 NVIDIA / Tesla 前缀、空白合一，空为“未知规格”），内存上限 ≥ HIGH_RAM_GB 时加“ 高内存”。"""
    a = _SPEC_VENDOR.sub("", " ".join(str(accel or "").split())) or SPEC_UNKNOWN
    if isinstance(mem_gb, (int, float)) and not isinstance(mem_gb, bool) and math.isfinite(float(mem_gb)) and float(mem_gb) >= HIGH_RAM_GB:
        return a + HIGH_RAM_SUFFIX
    return a


def rec_accel(rec: Mapping[str, Any]) -> str:
    """一条临时主机记录的加速器型号（唯一入口）：上报的 accel，旧客户端没报时取首卡型号；都没有为空串。
    规格（rec_spec）、实时用量与终态用量行（_record_usage）都经它取，实例结束后仍归同一规格。"""
    accel = str(rec.get("accel") or "").strip()
    if not accel:
        g0 = (rec.get("gpus") or [None])[0]
        accel = str(g0.get("name") or "").strip() if isinstance(g0, dict) else ""
    return accel


def rec_spec(rec: Mapping[str, Any]) -> str:
    """一条临时主机记录的规格名（spec_of 的记录入口）。"""
    return spec_of(rec_accel(rec), rec_mem_gb(rec))


if TYPE_CHECKING:
    @overload
    def _clean_text(raw: object, label: str, limit: int, *, required: Literal[True], truncate: bool = False) -> str: ...

    @overload
    def _clean_text(raw: object, label: str, limit: int, *, required: bool = False, truncate: bool = False) -> str | None: ...


def _clean_text(raw: object, label: str, limit: int, *, required: bool = False, truncate: bool = False) -> str | None:
    if raw is None:
        if required:
            raise EphemeralError(400, f"缺少 {label}")
        return None
    if not isinstance(raw, str):
        raise EphemeralError(400, f"{label} 须为字符串")
    if "\x00" in raw or any(0xD800 <= ord(c) <= 0xDFFF for c in raw):
        raise EphemeralError(400, f"{label} 含非法字符")
    text = " ".join(raw.replace("\r", "\n").splitlines()).strip()
    text = "".join(c for c in text if ord(c) >= 32)
    if required and not text:
        raise EphemeralError(400, f"{label} 不能为空")
    if len(text) > limit:
        if truncate:
            return text[:limit]
        raise EphemeralError(400, f"{label} 长度不能超过 {limit} 字符")
    return text or None


if TYPE_CHECKING:
    @overload
    def _num(val: object, label: str, *, lo: float | None = None, hi: float | None = None, allow_none: Literal[False]) -> float: ...

    @overload
    def _num(val: object, label: str, *, lo: float | None = None, hi: float | None = None, allow_none: bool = True) -> float | None: ...


def _num(val: object, label: str, *, lo: float | None = None, hi: float | None = None, allow_none: bool = True) -> float | None:
    if val is None:
        if allow_none:
            return None
        raise EphemeralError(400, f"缺少 {label}")
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise EphemeralError(400, f"{label} 须为数字")
    x = float(val)
    if not math.isfinite(x):
        raise EphemeralError(400, f"{label} 须为有限数字")
    if lo is not None and x < lo:
        raise EphemeralError(400, f"{label} 不能小于 {lo}")
    if hi is not None and x > hi:
        raise EphemeralError(400, f"{label} 不能大于 {hi}")
    return x


def _norm_gpus(raw: object, hid: str) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > GPUS_MAX:
        raise EphemeralError(400, f"gpus 须为不超过 {GPUS_MAX} 项的列表")
    out: list[dict] = []
    seen: set[int] = set()
    for pos, g in enumerate(raw):
        if not isinstance(g, dict):
            raise EphemeralError(400, "gpus 列表项须为对象")
        idx_raw = g.get("index", g.get("i", pos))
        if isinstance(idx_raw, bool) or not isinstance(idx_raw, int) or idx_raw < 0 or idx_raw >= 64:
            raise EphemeralError(400, "GPU index 须为非负整数")
        if idx_raw in seen:
            continue
        seen.add(idx_raw)
        uuid = _clean_text(g.get("uuid"), "GPU uuid", 96) or f"ephemeral-{hid}-gpu-{idx_raw}"
        name = _clean_text(g.get("name"), "GPU name", 96, truncate=True) or "GPU"
        util = _num(g.get("util"), "GPU util", lo=0.0, hi=100.0)
        mem_used = _num(g.get("mem_used", g.get("used")), "GPU mem_used", lo=0.0)
        mem_total = _num(g.get("mem_total", g.get("total")), "GPU mem_total", lo=0.0)
        temp = _num(g.get("temp"), "GPU temp", lo=-50.0, hi=200.0)
        power = _num(g.get("power"), "GPU power", lo=0.0)
        power_limit = _num(g.get("power_limit"), "GPU power_limit", lo=0.0)
        m10 = _num(g.get("m10"), "GPU m10", lo=0.0, hi=100.0)
        h1 = _num(g.get("h1"), "GPU h1", lo=0.0, hi=100.0)
        cov = _num(g.get("cov"), "GPU cov", lo=0.0, hi=86400.0)
        out.append({
            "index": idx_raw, "uuid": uuid, "name": name, "util": util,
            "mem_used": mem_used or 0.0, "mem_total": mem_total or 0.0,
            "temp": temp, "power": power, "power_limit": power_limit,
            "m10": round(m10, 1) if m10 is not None else None,
            "h1": round(h1, 1) if h1 is not None else None,
            "cov": int(round(cov)) if cov is not None else 0,
        })
    return out


def _norm_mem(raw: object) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EphemeralError(400, "mem 须为对象")
    used = _num(raw.get("used_gb"), "mem.used_gb", lo=0.0)
    limit = _num(raw.get("limit_gb"), "mem.limit_gb", lo=0.0)
    if used is None and limit is None:
        return None
    return {"used_gb": round(used or 0.0, 2), "limit_gb": round(limit or 0.0, 2)}


def _norm_storage(raw: object) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise EphemeralError(400, "storage 须为列表")
    if len(raw) > STORAGE_MAX:
        raise EphemeralError(400, f"storage 最多上报 {STORAGE_MAX} 个挂载点")
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise EphemeralError(400, "storage 列表项须为对象")
        kind = item.get("kind")
        if kind not in STORAGE_KINDS:
            raise EphemeralError(400, "storage[].kind 只接受 cloud 或 local")
        path = _clean_text(item.get("path"), "storage[].path", 256, required=True)
        if path in seen:
            continue
        seen.add(path)
        label = _clean_text(item.get("label"), "storage[].label", LABEL_MAX, truncate=True) or path
        total_gb = _num(item.get("total_gb"), "storage[].total_gb", lo=0.0, allow_none=False)
        avail_gb = _num(item.get("avail_gb"), "storage[].avail_gb", lo=0.0, allow_none=False)
        out.append({
            "kind": kind, "label": label, "path": path,
            "total_gb": round(total_gb, 2), "avail_gb": round(avail_gb, 2),
        })
    return out


def _cal_ts(val: object, offset: float, t: float) -> float | None:
    x = _num(val, "时间戳")
    if x is None:
        return None
    cal = x + offset
    return min(cal, t + 5.0)


def _job_run_times(j: dict, prev: dict, st: str, offset: float, t: float) -> tuple[bool, float | None, float | None]:
    raw_start_ts = _cal_ts(j.get("start_ts"), offset, t)
    if raw_start_ts is None and j.get("elapsed_s") is not None:
        el = _num(j.get("elapsed_s"), "elapsed_s", lo=0.0)
        raw_start_ts = t - cast(float, el)
    # 同一 instance_id 的同一任务：仅在延续同一次运行（原非终态、超时误结转后重连、或同终态幂等重试）
    # 时锚定已落盘的 start_ts 与峰值；若原已正常终态而本次重新进入 running/queued，或同终态携带明显晚于上次 end_ts（加 10s 网络/时钟抖动容差）的 start_ts（未及报 running 的极短重跑），视为新一轮运行。
    prev_end = prev.get("end_ts")
    base_ts = prev_end if prev_end is not None else prev.get("start_ts")
    rerun_bound = (float(base_ts) + 10.0) if base_ts is not None else None
    same_terminal_retry = bool(
        prev.get("status") == st
        and (
            st not in ("done", "failed")
            or raw_start_ts is None
            or rerun_bound is None
            or raw_start_ts <= rerun_bound
        )
    )
    same_run = bool(
        prev and (
            prev.get("status") not in ("done", "failed")
            or prev.get("timeout_settled")
            or same_terminal_retry
        )
    )
    if same_run and prev.get("start_ts") is not None:
        start_ts = float(prev["start_ts"])
    else:
        start_ts = raw_start_ts
    if same_run and st in ("done", "failed") and prev.get("status") == st and prev.get("end_ts") is not None and not prev.get("timeout_settled"):
        end_ts = float(prev["end_ts"])
    else:
        end_ts = _cal_ts(j.get("end_ts"), offset, t)
    if st == "running":
        if start_ts is None:
            start_ts = t
        end_ts = None
    elif st in ("done", "failed"):
        if end_ts is None:
            end_ts = (prev.get("end_ts") if same_run else None) or t
        if start_ts is None:
            start_ts = end_ts
        if start_ts > end_ts:
            start_ts = end_ts
    return same_run, start_ts, end_ts


def _norm_jobs(raw: object, prev_jobs: dict[str, dict], offset: float, t: float) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise EphemeralError(400, "jobs 须为列表")
    if len(raw) > JOBS_MAX:
        raise EphemeralError(400, f"jobs 最多上报 {JOBS_MAX} 项")
    out: list[dict] = []
    seen: set[str] = set()
    for j in raw:
        if not isinstance(j, dict):
            raise EphemeralError(400, "jobs 列表项须为对象")
        jid = _clean_text(j.get("id"), "jobs[].id", 128, required=True)
        if jid in seen:
            raise EphemeralError(400, f"jobs[] 里任务 id 重复：{jid}")
        seen.add(jid)
        st = j.get("status")
        if st not in JOB_STATUSES:
            raise EphemeralError(400, f"任务 {jid} 的 status 须为 running/done/failed（排队队列请改用 `labmon queue new colab:<池主> jobs.txt`）")
        gpus_raw = j.get("gpus")
        if gpus_raw is None:
            gpus: list[int] = []
        elif isinstance(gpus_raw, list) and all(not isinstance(x, bool) and isinstance(x, int) and 0 <= x < 64 for x in gpus_raw):
            gpus = list(dict.fromkeys(gpus_raw))
        else:
            raise EphemeralError(400, f"任务 {jid} 的 gpus 须为非负整数列表")
        aid = _clean_text(j.get("attempt_id"), "jobs[].attempt_id", 128)
        prev = prev_jobs.get(jid) or {}
        if aid and aid != DB.row_attempt_id(prev):
            prev = {}
        same_run, start_ts, end_ts = _job_run_times(j, prev, cast(str, st), offset, t)
        rc = j.get("rc")
        if rc is not None and (isinstance(rc, bool) or not isinstance(rc, int)):
            raise EphemeralError(400, f"任务 {jid} 的 rc 须为整数或 null")
        est_min = _num(j.get("est_min"), "est_min", lo=0.0, hi=100800.0)
        prog_raw = j.get("progress")
        progress = None
        if prog_raw is not None:
            if (isinstance(prog_raw, list) and len(prog_raw) == 2
                    and all(not isinstance(x, bool) and isinstance(x, int) for x in prog_raw)
                    and prog_raw[0] >= 0 and prog_raw[1] > 0):
                progress = [prog_raw[0], prog_raw[1]]
            else:
                raise EphemeralError(400, f"任务 {jid} 的 progress 须为 [已完成步数, 总步数]")
        try:
            j_phase = normalize_phase(j.get("phase")) if st == "running" else None   # 每路自报的阶段（#684），只对在跑的行有意义
        except EphemeralError as e:
            raise EphemeralError(400, f"任务 {jid} 的 {e.msg}") from e
        last_line = _clean_text(j.get("last_line"), "last_line", LAST_LINE_MAX, truncate=True)
        log_mtime = _cal_ts(j.get("log_mtime"), offset, t)
        prog_backfilled = False
        if same_run and st in ("done", "failed"):
            # 只给终态归档回填末行与进度；运行中缺省按客户端本轮为准（切回 running 时客户端会显式清掉准备期进度，#576/#578 审查）
            if progress is None and prev.get("progress") is not None:
                progress = list(prev["progress"])
                prog_backfilled = True
            if last_line is None and prev.get("last_line") is not None:
                last_line = prev["last_line"]
                if log_mtime is None and prev.get("log_mtime") is not None:
                    log_mtime = float(prev["log_mtime"])
        artifact_dir = _clean_text(j.get("artifact_dir"), "artifact_dir", ARTIFACT_DIR_MAX)
        if artifact_dir is None:
            artifact_dir = prev.get("artifact_dir")
        util_mean = _num(j.get("util_mean"), "util_mean", lo=0.0, hi=100.0)
        if same_run and util_mean is None and st in ("done", "failed") and prev.get("util_mean") is not None:
            util_mean = float(prev["util_mean"])
        vram_peak = _num(j.get("vram_peak"), "vram_peak", lo=0.0)
        prev_vp = prev.get("vram_peak") if same_run else None
        if prev_vp is not None:
            vram_peak = max(float(prev_vp), vram_peak) if vram_peak is not None else float(prev_vp)
        ram_peak = _num(j.get("ram_peak"), "ram_peak", lo=0.0)
        prev_rp = prev.get("ram_peak") if same_run else None
        if prev_rp is not None:
            ram_peak = max(float(prev_rp), ram_peak) if ram_peak is not None else float(prev_rp)
        row = {
            "id": jid, "status": st, "gpus": gpus,
            "start_ts": round(start_ts, 3) if start_ts is not None else None,
            "end_ts": round(end_ts, 3) if end_ts is not None else None,
            "rc": rc, "est_min": est_min, "progress": progress,
            "last_line": last_line,
            "log_mtime": round(log_mtime, 3) if log_mtime is not None else None,
            "artifact_dir": artifact_dir,
            "util_mean": round(util_mean, 1) if util_mean is not None else None,
            "vram_peak": round(vram_peak, 1) if vram_peak is not None else None,
            "ram_peak": round(ram_peak, 2) if ram_peak is not None else None,
        }
        if aid or (same_run and DB.row_attempt_id(prev)):
            row["attempt_id"] = aid or prev["attempt_id"]
        no_gpu_explicit = (len(gpus) == 0) if gpus_raw is not None else bool(same_run and prev.get("no_gpu"))
        if j_phase is not None:
            row["phase"] = j_phase
        if no_gpu_explicit:
            row["no_gpu"] = True
        # 可删（2026-12-20）：保留部署前旧 batch --par 落盘的共享主机/同卡标志，防终态心跳误记独占峰值
        if same_run and prev.get("with_host"):
            row["with_host"] = True
        if same_run and prev.get("with_gpu"):
            row["with_gpu"] = True
        if prog_backfilled:
            row["progress_backfilled"] = True
        out.append(row)
    return out


def _gpu_idx_map(rec: Mapping[str, Any]) -> tuple[dict[str, int], dict[int, str], dict[int, float]]:
    """从记录中取出 uuid→index、index→uuid、index→util 映射。"""
    hid = rec["host_id"]
    u2i, i2u, i2util = {}, {}, {}
    for g in rec.get("gpus") or []:
        idx = g["index"]
        uuid = g.get("uuid") or f"ephemeral-{hid}-gpu-{idx}"
        u2i[uuid] = idx
        i2u[idx] = uuid
        if g.get("util") is not None:
            i2util[idx] = float(g["util"])
    return u2i, i2u, i2util


def _drop_usage_rows(hid: str, keys: set[DB._UsageDelKey] | set[tuple[int, str, str, str]]) -> None:
    """从 SQLite usage 表中移除指定主机的 (round(s), n, root, queue) 行，供超时误结转后重连修正或更新终态。"""
    if not keys:
        return
    DB.drop_usage_rows(hid, keys)


def _legacy_shared_flags(j: dict, peers: list[dict], t: float) -> tuple[bool, bool]:
    """可删（2026-12-20）：识别部署前 7 天内落盘的旧 batch --par 并行记录的共享主机/同卡标志，
    避免超时结转、同 host 替换、终态上报或在线展示把整机内存/整卡显存峰值误归单任务并污染 worker 资源估计。"""
    with_host = bool(j.get("with_host"))
    with_gpu = bool(j.get("with_gpu"))
    if with_host and with_gpu:
        return True, True
    s0 = j.get("start_ts")
    if s0 is None:
        return with_host, with_gpu
    e0 = j.get("end_ts") if j.get("status") != "running" else None
    a0, b0 = float(s0), float(e0 if e0 is not None else t)
    if b0 < a0:
        b0 = a0
    jg = set(j.get("gpus") or [])
    jid = j.get("id")
    for o in peers:
        if not isinstance(o, dict) or o is j or o.get("status") == "queued":
            continue
        if o.get("id") == jid and o.get("start_ts") == s0:
            continue
        os0 = o.get("start_ts")
        if os0 is None:
            continue
        oe0 = o.get("end_ts") if o.get("status") != "running" else None
        a1, b1 = float(os0), float(oe0 if oe0 is not None else t)
        if b1 < a1:
            b1 = a1
        if min(b0, b1) - max(a0, a1) > 2.0:
            with_host = True
            if jg and (jg & set(o.get("gpus") or [])):
                with_gpu = True
                break
    return with_host, with_gpu


def _record_usage(rec: dict, jobs: list[dict], t: float, *, replace: bool = False,
                  extra_replace: set[DB._UsageDelKey] | None = None) -> None:
    """将终态任务写入工作台 SQLite usage 表，完全复用 overview._keep_usage；replace=True 或 extra_replace 时在同一事务内原子替换同 key 旧行。"""
    if not jobs and not extra_replace:
        return
    from . import overview as O

    hid, pid = rec["host_id"], rec["project"]
    u2i, i2u, i2util = _gpu_idx_map(rec)
    root = _root_for(hid)
    mem_gb = rec_mem_gb(rec)
    peers = [x for x in (rec.get("jobs") or []) if isinstance(x, dict)] + [x for x in jobs if isinstance(x, dict)]
    rows: list[dict] = []
    rep_keys: set[DB._UsageDelKey] = set(extra_replace or ())
    for j in jobs:
        if j["status"] not in ("done", "failed"):
            continue
        with_host, with_gpu = _legacy_shared_flags(j, peers, t)
        s0 = j.get("start_ts") or j.get("end_ts") or t
        e1 = j.get("end_ts") or t
        if e1 < s0:
            s0 = e1
        g_uuids = []
        for gi in j.get("gpus") or []:
            u = i2u.get(gi) or f"ephemeral-{hid}-gpu-{gi}"
            u2i.setdefault(u, gi)
            g_uuids.append(u)
        utils = [i2util[gi] for gi in j.get("gpus") or [] if gi in i2util]
        gpu_util = None if with_gpu else (
            j["util_mean"] if j.get("util_mean") is not None else (round(sum(utils) / len(utils), 1) if utils else None)
        )
        rc_str = "0" if j["status"] == "done" else str(j["rc"] if j.get("rc") is not None else 1)
        t0_i = round(s0)
        rep_keys.add((t0_i, j["id"], root, EPHEMERAL_QUEUE, DB.row_attempt_id(j)))
        row: dict = {
            "t0": t0_i, "t1": round(e1), "name": j["id"], "project": pid,
            "root": root, "queue": EPHEMERAL_QUEUE, "gpus": g_uuids, "rc": rc_str,
            "wait": 0.0, "gpu_util": gpu_util,
        }
        if j.get("no_gpu"):
            row["gpu"] = "CPU"  # 区分显式不用卡与未上报卡号
        if DB.row_attempt_id(j):
            row["attempt_id"] = j["attempt_id"]
            row["t0"] = s0
            if row["t1"] < s0:
                row["t1"] = e1
        if not with_gpu and j.get("vram_peak") is not None:
            row["vram_peak"] = j["vram_peak"]
        if not with_host and j.get("ram_peak") is not None:
            row["ram_peak"] = j["ram_peak"]
        if rec_accel(rec):
            row["accel"] = rec_accel(rec)
        if rec.get("cu_rate") is not None:
            row["cu_rate"] = rec["cu_rate"]
        if mem_gb is not None:
            row["mem_gb"] = mem_gb               # 规格的内存档位（#677，spec_of）
        if j.get("timeout_settled") and rec.get("instance_id"):
            row["timeout_inst"] = rec["instance_id"]
        rows.append(row)
    if rows or extra_replace:
        eff_keys = rep_keys if (replace or extra_replace) else None
        if rows:
            O._keep_usage(state_dir(), hid, rows, t, u2i, replace_keys=eff_keys)
        elif extra_replace:
            _drop_usage_rows(hid, extra_replace)


def _settle_running_usage(rec: dict, running_jobs: list[dict], *, end_ts: float, reason: str, t: float) -> list[dict]:
    """在剥离或改写终态前，将仍为 running 的任务按停机时刻结转为 failed 并写入 SQLite usage 表（复用 _record_usage）。"""
    if not running_jobs:
        return []
    finalized = [dict(j, status="failed", end_ts=round(end_ts, 3), rc=-1, fail_reason=reason) for j in running_jobs]
    _record_usage(rec, finalized, t, replace=True)
    return finalized


def _load_all_unlocked() -> list[dict]:
    d = _dir()
    if not d.is_dir():
        return []
    out: list[dict] = []
    for f in sorted(d.glob("*.json")):
        rec = load_json(f, None)
        if isinstance(rec, dict) and rec.get("host_id") and rec.get("project"):
            out.append(rec)
    return out


def _load_all_cached_with_sig() -> tuple[tuple | None, tuple[dict, ...]]:
    """无锁只读缓存（绝不争抢 flock 排他锁，#518）：
    写路径均经 write_atomic 原子替换，读路径仅按目录与单文件 file_sig 缓存，返回 (dir_and_files_sig, recs_tuple)。"""
    d = _dir()
    dkey = str(d)
    dsig = file_sig(d)
    if dsig is None or not d.is_dir():
        with _READ_CACHE_LOCK:
            _EP_DIR_CACHE.pop(dkey, None)
        return None, ()
    with _READ_CACHE_LOCK:
        hit = _EP_DIR_CACHE.get(dkey)
    if hit is not None and hit[0] == dsig:
        same = True
        for fname, fsig in hit[1]:
            if file_sig(d / fname) != fsig:
                same = False
                break
        if same:
            with _READ_CACHE_LOCK:
                if dkey in _EP_DIR_CACHE:
                    _EP_DIR_CACHE.move_to_end(dkey)
            return (dsig, hit[1]), hit[2]
    try:
        files = sorted(d.glob("*.json"))
    except OSError:
        return None, ()
    fsigs: list[tuple[str, tuple[int, int, int] | None]] = []
    recs: list[dict] = []
    for f in files:
        fkey = str(f)
        fsig = file_sig(f)
        fsigs.append((f.name, fsig))
        if fsig is None:
            continue
        with _READ_CACHE_LOCK:
            fhit = _EP_FILE_CACHE.get(fkey)
            if fhit is not None and fhit[0] == fsig:
                _EP_FILE_CACHE.move_to_end(fkey)
                rec = fhit[1]
            else:
                fhit = None
                rec = None
        if fhit is None:
            raw = load_json(f, None)
            rec = raw if isinstance(raw, dict) and raw.get("host_id") and raw.get("project") else None
            if file_sig(f) == fsig:
                with _READ_CACHE_LOCK:
                    _EP_FILE_CACHE[fkey] = (fsig, rec)
                    _EP_FILE_CACHE.move_to_end(fkey)
                    while len(_EP_FILE_CACHE) > 256:
                        _EP_FILE_CACHE.popitem(last=False)
        if rec is not None:
            recs.append(rec)
    fsigs_t = tuple(fsigs)
    recs_t = tuple(recs)
    if file_sig(d) == dsig:
        with _READ_CACHE_LOCK:
            _EP_DIR_CACHE[dkey] = (dsig, fsigs_t, recs_t)
            _EP_DIR_CACHE.move_to_end(dkey)
            while len(_EP_DIR_CACHE) > 16:
                _EP_DIR_CACHE.popitem(last=False)
    return (dsig, fsigs_t), recs_t


def _load_all_cached() -> tuple[dict, ...]:
    """只读读取全部临时主机记录（走目录与文件 file_sig 缓存，零 flock）。"""
    return _load_all_cached_with_sig()[1]


def _unlink_ephemeral_state(hid: str) -> None:
    """删除临时主机状态文件与曲线文件（含关联临时 Agent 令牌与通道），明确保留 SQLite usage 表中的用量历史。"""
    from . import agent as AG
    try:
        _file(hid).unlink(missing_ok=True)
    except OSError:
        pass
    try:
        HS.remove_series(state_dir() / "series", hid, sharded=False)
    except OSError:
        pass
    try:
        AG.revoke_token(hid)
        AG.clear_host(hid)
    except Exception:  # noqa: BLE001
        pass


def _agent_host_cfg(rec: Mapping[str, Any]) -> CP.HostConfig:
    """将临时 Agent 记录转为标准主机配置字典（绝不写入 hosts.toml，供 agent / workerctl / queuectl / overview / collect 共用）。"""
    hid = str(rec["host_id"])
    dr = str(rec.get("data_root") or f"/tmp/labmon/{hid}")
    wh = str(rec.get("worker_home") or f"{dr.rstrip('/')}/labmon")
    ld = str(rec.get("local_dir") or f"{dr.rstrip('/')}/local")
    started_at = rec.get("started_at") or rec.get("first_seen")
    cfg: CP.HostConfig = {
        "id": hid,
        "label": rec.get("label") or hid,
        "ephemeral": True,
        "transport": "agent",
        "mode": "agent",
        "project": str(rec["project"]),
        "instance_id": str(rec.get("instance_id") or ""),
        "worker_home": wh,
        "data_root": dr,
        "local_dir": ld,
        "started_at": started_at,
        "ttl_end": ttl_end(started_at),
        "accel": rec.get("accel"),
        "spec": rec_spec(rec),
        "cu_rate": rec.get("cu_rate"),
        "storage": list(rec.get("storage") or []),
        "artifact_dir": rec.get("artifact_dir"),
        "pushed_by": rec.get("pushed_by"),
        "python": rec.get("python") or "python3",
        "ssh": None,
        "returned": None,
        "allow_outside_root": True,
        "mounts": [],
        "checks": [],
        "shared": [],
    }
    if rec.get("colab_pool"):
        cfg["colab_pool"] = str(rec["colab_pool"])
    return cfg


def active_agent_hosts(t: float | None = None) -> list[dict]:
    """返回当前在线且未超时的全部临时 Agent 主机配置字典（走无锁只读 file_sig 缓存）。"""
    t = time.time() if t is None else float(t)
    return [dict(_agent_host_cfg(rec)) for rec in _active_agent_records(_load_all_cached(), t)]


def _active_agent_records(records: Iterable[dict], t: float) -> Iterator[dict]:
    """主机清单和池预算共用在线判定，返回只读缓存记录。"""
    started = float(DP.RUNNING.get("started") or 0)
    for rec in records:
        if rec.get("state") == "online" and _is_agent_rec(rec) and t <= _online_deadline(rec, started):
            yield rec


def active_agent_host(hid: str, t: float | None = None) -> dict | None:
    """按 host_id 查找在线且未超时的临时 Agent 主机配置字典；不存在、非 Agent 模式、已超时或已释放返回 None。"""
    if not isinstance(hid, str) or not HOST_ID_RE.fullmatch(hid):
        return None
    rec = load_json(_file(hid), None)
    if not isinstance(rec, dict) or rec.get("state") != "online" or not _is_agent_rec(rec):
        return None
    t = time.time() if t is None else float(t)
    started = float(DP.RUNNING.get("started") or 0)
    if t > _online_deadline(rec, started):
        return None
    return dict(_agent_host_cfg(rec))


def auth_agent_host(hid: str, *, instance_id: str | None = None) -> dict | None:
    """按 host_id 查找可鉴权并允许重新同步的临时 Agent 主机配置字典（#739）：
    释卡待确认时只允许收尾同步。常规心跳只要未释放、未主动关闭、且（若指定）instance_id 匹配，
    即使因网络或看板中断超过心跳 TTL（180s）也允许凭有效未过期令牌重新同步恢复在线。"""
    if not isinstance(hid, str) or not HOST_ID_RE.fullmatch(hid):
        return None
    rec = load_json(_file(hid), None)
    if not isinstance(rec, dict) or not _is_agent_rec(rec):
        return None
    if rec.get("released") or (rec.get("closing") and rec.get("state") != "releasing"):
        return None
    if instance_id and rec.get("instance_id") != instance_id:
        return None
    return dict(_agent_host_cfg(rec), releasing=rec.get("state") == "releasing")


def _clean_abs_dir(raw: object, label: str, default: str) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    val = _clean_text(raw, label, 256, required=True)
    assert val is not None
    if ".." in val.replace("\\", "/").split("/"):
        raise EphemeralError(400, f"{label} 不能包含 .. 路径穿越")
    if not val.startswith("/"):
        raise EphemeralError(400, f"{label} 必须是绝对路径：{val}")
    return val.rstrip("/") or "/"


def _agent_registration_ids(body: dict, who_role: str) -> tuple[str, str, str]:
    """校验注册请求中的项目、主机与实例标识。"""
    if not isinstance(body, dict):
        raise EphemeralError(400, "请求体须为 JSON 对象")

    pid = _clean_text(body.get("project"), "project", 64, required=True)
    assert pid is not None
    try:
        PJ.require(pid)
    except PJ.Refused as e:
        raise EphemeralError(e.code, e.msg) from e
    if pid in PJ.archived():
        raise EphemeralError(409, f"项目 {pid} 已归档，不能注册临时 Agent 主机")

    hid = _clean_text(body.get("host_id"), "host_id", 64, required=True)
    assert hid is not None
    if not HOST_ID_RE.fullmatch(hid) or hid.lower() in RESERVED_HOSTS:
        raise EphemeralError(400, f"host_id {hid!r} 不合法：仅允许字母、数字及 _ . -，字母或数字开头，最长 64 字符且不能用保留名")
    if any(str(h.get("id")).lower() == hid.lower() for h in all_hosts()):
        if who_role != "admin":
            raise EphemeralError(409, f"临时主机标识 {hid} 不可用，请换一个标识")
        raise EphemeralError(409, f"host_id {hid} 与主机清单 hosts.toml 中的已有主机重名，请换一个临时主机标识")

    iid = _clean_text(body.get("instance_id"), "instance_id", 64, required=True)
    assert iid is not None
    if not INSTANCE_ID_RE.fullmatch(iid):
        raise EphemeralError(400, f"instance_id {iid!r} 不合法")
    return pid, hid, iid


def _can_change_instance(viewer, rec) -> bool:
    """在实例锁内复核看板请求。内部供给协议另有实例凭证。"""
    from . import users as U
    return viewer is None or U.can_manage_host(viewer, _agent_host_cfg(rec))


def _prepare_agent_instance_unlocked(hid: str, pid: str, iid: str, who: str | None, who_role: str,
                                     t: float, AG: _AgentAPI, *, colab_pool_val: str | None = None, viewer=None) -> tuple[dict | None, bool]:
    """检查重名和配额，处理旧实例接替，返回同项目旧记录与是否重连。"""
    recs = _expire_unlocked(t)
    old = next((r for r in recs if r["host_id"].lower() == hid.lower()), None)
    if old and not _can_change_instance(viewer, old):
        raise EphemeralError(403 if who_role == "admin" else 409, "临时主机标识不可用，请换一个标识")
    if old and old.get("state") == "releasing":
        raise EphemeralError(409, "临时主机尚未确认释卡，请先核实计费状态")
    if old and old["host_id"] != hid:
        if old.get("project") != pid:
            if who_role != "admin":
                from . import users as U
                if U.owner_of(old["project"]) != who:
                    raise EphemeralError(409, f"临时主机标识 {hid} 不可用，请换一个标识")
            elif old.get("state") == "online":
                raise EphemeralError(409, f"临时主机 {hid} 与项目 {old['project']} 在线主机 {old['host_id']} 标识冲突（大小写不同），不能重名注册")
        raise EphemeralError(409, f"临时主机标识 {hid} 与已有主机 {old['host_id']} 仅大小写不同，请保持一致或换一个标识")

    raw_old = old
    if old and old.get("project") != pid:
        if who_role != "admin":
            from . import users as U
            if U.owner_of(old["project"]) != who:
                raise EphemeralError(409, f"临时主机标识 {hid} 不可用，请换一个标识")
        if old.get("state") == "online":
            same_pool_idle = bool(
                colab_pool_val
                and old.get("colab_pool") == colab_pool_val
                and not any(isinstance(j, dict) and j.get("status") == "running" for j in (old.get("jobs") or []))
            )
            if not same_pool_idle:
                raise EphemeralError(409, f"临时主机 {hid} 正归属项目 {old['project']} 在线使用，不能重名注册")
        old = None

    active_same = [r for r in recs if r.get("project") == pid and r.get("state") == "online" and r["host_id"].lower() != hid.lower()]
    if len(active_same) >= MAX_ACTIVE_PER_PROJECT:
        raise EphemeralError(429, f"项目 {pid} 活跃临时主机已达上限 {MAX_ACTIVE_PER_PROJECT} 台，请等待旧实例退出或离线后再接入")

    same_inst = bool(old and old.get("instance_id") == iid)
    if not same_inst and raw_old is not None:
        end_old = float(raw_old.get("down_at") or t) if raw_old.get("state") == "online" else float(raw_old.get("down_at") or raw_old.get("last_seen") or t)
        _record_colab_ended_unlocked(raw_old, end_old)
    if old and not same_inst:
        old_running = [j for j in old.get("jobs") or [] if j.get("status") == "running"]
        if old_running:
            finalized = [dict(j, status="failed", end_ts=round(t, 3), rc=-1,
                              fail_reason="同名临时主机已被新实例接替") for j in old_running]
            _record_usage(old, finalized, t, replace=True)
    # 只要不是同项目同实例重连（含跨项目接替已离线同名 host_id），一律无条件清理旧通道与旧状态文件，
    # 防止旧项目的状态、日志、pending 指令、probe_specs 或在途 poll 跨实例/跨项目残留（#739）
    if not same_inst:
        if raw_old is not None or AG.token_info(hid) is not None:
            AG.revoke_token(hid)
        AG.clear_host(hid)
    return old, same_inst


def _init_agent_channel_unlocked(hid: str, pid: str, iid: str, who: str | None, t: float, AG: _AgentAPI) -> tuple[str, dict]:
    """为注册的实例颁发令牌并重置通道。"""
    raw_tok, tok_sum = AG.issue_ephemeral_token(
        hid, project=pid, instance_id=iid, by=who or "ephemeral", t=t,
    )
    ch = AG._chan(hid)
    with ch.cond:
        ch.instance_id = iid
        ch.closed = False
        ch.stop_requested = False
    return raw_tok, tok_sum


def _registration_channel_unlocked(hid: str, pid: str, iid: str, who: str | None, t: float, AG: _AgentAPI,
                                   eff_started_at: float | None, rec: dict) -> tuple[str, dict, float | None, dict]:
    # 令牌颁发、通道停止标志重置与初始 sched.json 置于同一 ephemeral 锁临界区内，
    # 防止并发注册同一 host_id 时旧请求在锁外覆盖新实例的令牌与通道配置（#739）
    raw_tok, tok_sum = _init_agent_channel_unlocked(hid, pid, iid, who, t, AG)
    end_ts = ttl_end(eff_started_at)
    from . import overview as OV
    # 复用唯一 _build_sched_ctx + _to_worker 生成完整初始调度/历史载荷（含项目 pause/focus/weight/allowed_projects/lease_deadline/hist_shared），
    # 确保新临时实例在 worker 启动首轮 tick 前即遵守全局暂停与跨机历史修正（#739）
    sw, pm_init, fcfg_init, _ = OV._build_sched_ctx([], t)
    _, for_host = OV._to_worker([], t, sw, {}, pool_map=pm_init, fcfg=fcfg_init)
    init_put = for_host(dict(_agent_host_cfg(rec)))
    AG.set_put(hid, init_put)
    return raw_tok, tok_sum, end_ts, init_put


def register_agent(
    body: dict,
    *,
    who: str | None = None,
    who_role: str = "admin",
    viewer=None,
    t: float | None = None,
) -> tuple[dict, bool]:
    """为托管池或通用临时主机注册 Agent 并颁发绑定 (host_id, instance_id, project) 的临时 Agent 令牌（#690 C4 / #739）。

    - 严格过主备租约、项目存在/归档、host_id 命名与防重名/跨项目抢占、单项目活跃配额（MAX_ACTIVE_PER_PROJECT）；
    - 状态仅落盘在 ephemeral/<host_id>.json（mode='agent'），绝不写入 hosts.toml；
    - 预置初始 sched.json（allowed_projects=[pid]、standalone=True、lease_deadline=ttl_end），
      确保远端统一 worker 首轮即受项目隔离与 24h TTL 截止准入约束。"""
    from . import agent as AG
    LS.need("注册临时 Agent 主机")
    t = time.time() if t is None else float(t)
    pid, hid, iid = _agent_registration_ids(body, who_role)
    label = _clean_text(body.get("label"), "label", LABEL_MAX, truncate=True) or hid
    ttl_raw = _num(body.get("ttl_s"), "ttl_s")
    ttl_s = int(max(TTL_MIN, min(TTL_MAX, round(ttl_raw)))) if ttl_raw is not None else TTL_DEFAULT
    client_t = _num(body.get("client_t"), "client_t", lo=0.0)
    offset = (t - client_t) if client_t is not None else 0.0
    raw_started_at = _cal_ts(body.get("started_at"), offset, t)
    eff_started_at = float(raw_started_at) if raw_started_at is not None else round(t, 3)

    data_root = _clean_abs_dir(body.get("data_root"), "data_root", f"/tmp/labmon/{hid}")
    worker_home = _clean_abs_dir(body.get("worker_home"), "worker_home", f"{data_root}/labmon")
    local_dir = _clean_abs_dir(body.get("local_dir"), "local_dir", f"{data_root}/local")
    py_bin = _clean_text(body.get("python"), "python", 256) or "python3"
    gpus = _norm_gpus(body.get("gpus"), hid)
    mem = _norm_mem(body.get("mem"))
    storage = _norm_storage(body.get("storage"))
    raw_accel = _clean_text(body.get("accel"), "accel", ACCEL_MAX, truncate=True)
    raw_cu_rate = _num(body.get("cu_rate"), "cu_rate", lo=0.0, hi=10_000.0)
    artifact_dir = _clean_text(body.get("artifact_dir"), "artifact_dir", ARTIFACT_DIR_MAX)
    raw_phase = normalize_phase(body.get("phase"))
    raw_colab_pool = body.get("colab_pool")
    colab_pool_val: str | None = None
    if raw_colab_pool is not None:
        from . import colabpool as CLP
        try:
            colab_pool_val = CLP.need_pool_member(raw_colab_pool, who)
        except CLP.ColabPoolError as e:
            raise EphemeralError(e.code, e.msg) from e
    materialized_job = body.get("materialized_job")
    expected_launch_op_id = _clean_text(body.get("expected_launch_op_id"), "expected_launch_op_id", 80)

    with _locked():
        old, same_inst = _prepare_agent_instance_unlocked(hid, pid, iid, who, who_role, t, AG, colab_pool_val=colab_pool_val, viewer=viewer)

        # same_inst 成立时，旧记录必定存在且实例编号一致。
        first_seen = cast(dict, old).get("first_seen", round(t, 3)) if same_inst else round(t, 3)
        if same_inst and cast(dict, old).get("started_at") is not None:
            eff_started_at = float(cast(dict, old)["started_at"])
        eff_accel = raw_accel if raw_accel is not None else (cast(dict, old).get("accel") if same_inst else None)
        eff_cu_rate = round(raw_cu_rate, 2) if raw_cu_rate is not None else (cast(dict, old).get("cu_rate") if same_inst else None)
        bind = _resolve_instance_binding(
            hid, pid, iid, who,
            explicit_pool=colab_pool_val,
            old=old if same_inst else None,
            materialized_job=materialized_job,
        )

        # 铁律 2（P0-Q04/P1-R02）：仅同实例且同项目/同池/同物化任务/同启动凭证 expected_launch_op_id 才保留旧 synced_once 与 jobs
        same_binding = (
            same_inst
            and isinstance(old, dict)
            and str(old.get("project") or "") == pid
            and (old.get("colab_pool") or None) == bind.get("colab_pool")
            and (old.get("materialized_job") or None) == bind.get("materialized_job")
            and (old.get("expected_launch_op_id") or None) == expected_launch_op_id
        )
        rec = {
            "host_id": hid,
            "project": pid,
            "instance_id": iid,
            "label": label,
            "mode": "agent",
            "transport": "agent",
            "worker_home": worker_home,
            "data_root": data_root,
            "local_dir": local_dir,
            "python": py_bin,
            "ttl_s": ttl_s,
            "state": "online",
            "synced_once": bool(cast(dict, old).get("synced_once")) if same_binding else False,
            "expected_launch_op_id": expected_launch_op_id,
            "phase": effective_phase(raw_phase, online=True),
            "closing": False,
            "released": False,
            "release_reason": None,
            "grace_until": None,
            "handover_until": None,
            "want_stop": False,
            "stop_by": None,
            "stop_at": None,
            "down_at": None,
            "down_reason": None,
            "lost_jobs": [],
            "first_seen": first_seen,
            "started_at": round(eff_started_at, 3),
            "accel": eff_accel,
            "cu_rate": eff_cu_rate,
            "last_seen": round(t, 3),
            "last_push_t": round(t, 3),
            "client_offset": round(offset, 3),
            "gpus": gpus,
            "cpu_pct": None,
            "cpu_count": None,
            "mem": mem,
            "storage": storage,
            "artifact_dir": artifact_dir,
            "jobs": list(cast(dict, old).get("jobs") or []) if same_binding else [],
            "pushed_by": who,
            **bind,
        }
        save_json(_file(hid), rec)
        raw_tok, tok_sum, end_ts, init_put = _registration_channel_unlocked(hid, pid, iid, who, t, AG, eff_started_at, rec)

    log_events([{
        "kind": "host_up",
        "host": hid,
        "project": pid,
        "ephemeral": True,
        "instance_id": iid,
        "same_inst": same_inst,
        "msg": f"临时 Agent 主机 {label}（{iid}）已注册接入统一 worker",
    }], t)
    resp = {
        "ok": True,
        "server_t": round(t, 3),
        "host_id": hid,
        "instance_id": iid,
        "project": pid,
        "label": label,
        "worker_home": worker_home,
        "data_root": data_root,
        "local_dir": local_dir,
        "ttl_end": end_ts,
        "sync_interval": AG.SYNC_INTERVAL_S,
        "agent_token": raw_tok,
        "token_prefix": tok_sum.get("prefix"),
        "cancel_unsynced": True,
        "init_put": init_put,
    }
    if "hist_shared.json" in init_put:
        resp["hist_shared"] = init_put["hist_shared.json"]
    return resp, True


def _agent_worker_status(hid: str, pid: str, rec: dict, status: dict | None, meta: dict, offset: float,
                         t: float) -> tuple[list[dict], dict | None, int | None, float | None, list[dict]]:
    # 从真实 worker status.json 同步 GPU / 内存 / CPU 与在跑任务摘要，供 running_for_project / duplicate_jobs / colab_budget / 超时结转共用
    gpus = list(rec.get("gpus") or [])
    if not gpus and status is None and meta.get("gpus"):
        gpus = _norm_gpus(meta["gpus"], hid)
    mem = rec.get("mem")
    cpu_count = rec.get("cpu_count")
    cpu_pct = rec.get("cpu_pct")
    jobs = list(rec.get("jobs") or [])
    if isinstance(status, dict):
        info = cast(dict, status.get("info")) if isinstance(status.get("info"), dict) else {}
        raw_gs = info.get("gpus") if isinstance(info.get("gpus"), list) else None
        if raw_gs is not None:
            gpus = [{
                "index": int(g.get("i", idx)),
                "uuid": str(g.get("uuid") or f"ephemeral-{hid}-gpu-{idx}"),
                "name": str(g.get("name") or "GPU"),
                "util": g.get("util"),
                "mem_used": float(g.get("used") or 0.0),
                "mem_total": float(g.get("total") or 0.0),
                "temp": g.get("temp"),
                "power": g.get("power"),
                "power_limit": g.get("power_limit"),
                "m10": None,
                "h1": None,
                "cov": 0,
            } for idx, g in enumerate(raw_gs) if isinstance(g, dict)]
        raw_mem = info.get("mem")
        if isinstance(raw_mem, dict) and raw_mem.get("limit"):
            mem = {
                "used_gb": round(float(raw_mem.get("used") or 0.0), 2),
                "limit_gb": round(float(raw_mem.get("limit") or 0.0), 2),
            }
        if isinstance(info.get("nproc"), (int, float)) and info["nproc"] > 0:
            cpu_count = info["nproc"]
        if isinstance(info.get("cpu_used"), (int, float)) and cpu_count:
            cpu_pct = round(min(100.0, max(0.0, float(info["cpu_used"]) / float(cpu_count) * 100.0)), 1)
        uuid_to_idx = {g["uuid"]: g["index"] for g in gpus}
        art_def = meta.get("artifact_dir") or rec.get("artifact_dir")
        run_map: dict[tuple[str, str | None], dict] = {}
        for rj in status.get("running") or []:
            if not isinstance(rj, dict) or not rj.get("name"):
                continue
            if rj.get("project") and rj.get("project") != pid:
                continue
            rname = str(rj["name"])
            r_gpus = [uuid_to_idx[u] for u in (rj.get("gpus") or []) if u in uuid_to_idx]
            raw_tail = rj.get("tail")
            tail_lines = [str(x) for x in raw_tail if x is not None] if isinstance(raw_tail, list) else []
            raw_log_tail = "\n".join(tail_lines) if tail_lines else (str(rj["log_tail"]) if isinstance(rj.get("log_tail"), str) and rj["log_tail"] else None)
            raw_last = (tail_lines[-1] if tail_lines else None) or (str(rj["last_line"]) if isinstance(rj.get("last_line"), str) and rj["last_line"] else None)
            if rec.get("colab_pool"):
                from .colab_pool.attempts import _extract_ephemeral_job_log
                raw_log_tail, raw_last = _extract_ephemeral_job_log({"log_tail": raw_log_tail, "last_line": raw_last})
            elif raw_log_tail and len(raw_log_tail.encode("utf-8", errors="ignore")) > 64 * 1024:
                raw_log_tail = raw_log_tail.encode("utf-8", errors="ignore")[-(64 * 1024):].decode("utf-8", errors="ignore")
            run_map[(rname, DB.row_attempt_id(rj))] = {
                "id": rname,
                **({"attempt_id": rj["attempt_id"]} if DB.row_attempt_id(rj) else {}),
                "status": "running",
                **({"no_gpu": True} if rj.get("gpus") == [] else {}),
                "gpus": r_gpus,
                "start_ts": round(float(rj.get("t0") or t) + offset, 3) if rj.get("t0") else round(t, 3),
                "end_ts": None,
                "rc": None,
                "est_min": rj.get("est_min"),
                "progress": None,
                "last_line": raw_last,
                **({"log_tail": raw_log_tail} if raw_log_tail else {}),
                "log_mtime": round(t, 3) if (raw_last or raw_log_tail) else None,
                "artifact_dir": art_def,
                "util_mean": None,
                "vram_peak": None,
                "ram_peak": None,
            }
        # 保留既有非 running 记录，已不在 running 列表里的旧 running 标记移除（终态已由 worker usage.jsonl 上报）
        kept_old = [j for j in jobs if j.get("status") != "running" and (j.get("id"), DB.row_attempt_id(j)) not in run_map]
        jobs = (kept_old + list(run_map.values()))[-JOBS_MAX:]
    return gpus, mem, cpu_count, cpu_pct, jobs


def _merge_agent_usage(pid: str, rec: dict, jobs: list[dict], gpus: list[dict], usage: list[dict], meta: dict, offset: float) -> list[dict]:
    uuid_to_idx = {g["uuid"]: g["index"] for g in gpus}
    art_def = meta.get("artifact_dir") or rec.get("artifact_dir")
    done_map: dict[tuple[str, int | str], dict] = {}
    other_jobs: list[dict] = []
    for j in jobs:
        if j.get("status") in ("done", "failed", "unknown") and j.get("id"):
            done_map[(str(j["id"]), DB.row_attempt_id(j) or round(float(j.get("start_ts") or j.get("end_ts") or 0)))] = j
        else:
            other_jobs.append(j)
    is_pool_rec = bool(rec.get("colab_pool"))
    prev_logs_by_aid: dict[str, tuple[str | None, str | None]] = {}
    prev_logs_by_id: dict[str, tuple[str | None, str | None]] = {}
    for pj in list(rec.get("jobs") or []) + list(jobs or []):
        if isinstance(pj, dict) and pj.get("id"):
            lt = pj.get("log_tail") if isinstance(pj.get("log_tail"), str) and pj["log_tail"] else None
            ll = pj.get("last_line") if isinstance(pj.get("last_line"), str) and pj["last_line"] else None
            if lt or ll:
                paid = DB.row_attempt_id(pj)
                if paid:
                    prev_logs_by_aid[paid] = (lt, ll)
                elif not is_pool_rec:
                    prev_logs_by_id[str(pj["id"])] = (lt, ll)
    for row in usage:
        if not WP.usage_result(row):
            continue
        if row.get("project") and str(row.get("project")) != pid:
            continue
        rname = str(row.get("name") or "").strip()
        t0_raw, t1_raw = row.get("t0"), row.get("t1")
        if not rname or t0_raw is None or t1_raw is None:
            continue
        try:
            s0 = round(float(t0_raw) + offset, 3)
            e1 = round(float(t1_raw) + offset, 3)
        except (TypeError, ValueError):
            continue
        is_unk = WP.usage_unknown(row)
        rc_raw = row.get("rc")
        is_ok = (not is_unk) and ((str(rc_raw) == "0") or (rc_raw is None and row.get("kind") == "slot"))
        if is_unk:
            rc_val: int | None = None
        else:
            try:
                rc_val = int(rc_raw) if rc_raw is not None else (0 if is_ok else 1)
            except (TypeError, ValueError):
                rc_val = 0 if is_ok else 1
        r_gpus = [uuid_to_idx[u] for u in (row.get("gpus") or []) if u in uuid_to_idx]
        new_st = "unknown" if is_unk else "done" if is_ok else "failed"
        r_aid = DB.row_attempt_id(row)
        if is_pool_rec and r_aid and not (math.isfinite(s0) and math.isfinite(e1) and s0 <= e1):
            continue
        dkey: tuple[str, int | str] = (rname, r_aid or round(s0))
        prev = done_map.get(dkey)
        if prev is not None:
            prev_st = prev.get("status")
            if prev_st in ("done", "failed") and new_st == "unknown":
                continue
            prev_end = float(prev.get("end_ts") or 0)
            if is_pool_rec and r_aid and prev_st == new_st and not is_unk:
                # 同一次执行的重复终态按最早有效截止合并，普通同名任务仍按最新记录展示。
                if s0 <= prev_end <= e1:
                    continue
            elif (prev_st == "unknown") == (new_st == "unknown") and prev_end > e1:
                continue
        if r_aid:
            prev_lt, prev_ll = prev_logs_by_aid.get(r_aid, (None, None))
        elif is_pool_rec:
            prev_lt, prev_ll = (None, None)
        else:
            prev_lt, prev_ll = prev_logs_by_id.get(rname, (None, None))
        row_tail = row.get("tail")
        row_lt = ("\n".join(str(x) for x in row_tail if x is not None) if isinstance(row_tail, list) and row_tail else None) or (
            str(row["log_tail"]) if isinstance(row.get("log_tail"), str) and row["log_tail"] else None
        ) or prev_lt
        row_ll = (str(row["last_line"]) if isinstance(row.get("last_line"), str) and row["last_line"] else None) or (
            str(row_tail[-1]) if isinstance(row_tail, list) and row_tail else None
        ) or prev_ll
        if is_pool_rec:
            from .colab_pool.attempts import _extract_ephemeral_job_log
            row_lt, row_ll = _extract_ephemeral_job_log({"log_tail": row_lt, "last_line": row_ll})
        done_map[dkey] = {
            **({"attempt_id": row["attempt_id"]} if DB.row_attempt_id(row) else {}),
            "id": rname,
            "status": new_st,
            **({"no_gpu": True} if row.get("gpus") == [] else {}),
            "gpus": r_gpus,
            "start_ts": s0,
            "end_ts": e1,
            "rc": rc_val,
            "root": row.get("root"),
            "queue": row.get("queue"),
            "artifact_dir": row.get("artifact_dir") or art_def,
            **({"log_tail": row_lt} if row_lt else {}),
            **({"last_line": row_ll} if row_ll else {}),
            "util_mean": row.get("gpu_util"),
            "vram_peak": row.get("vram_peak"),
            "ram_peak": row.get("ram_peak"),
        }
    done_sorted = sorted(done_map.values(), key=lambda x: (float(x.get("end_ts") or 0), str(x.get("id") or "")))
    jobs = (done_sorted + other_jobs)[-JOBS_MAX:]
    return jobs


def merge_slot_jobs(rec, projects, status, usage, meta, now):
    """其他槽位只并入池事务副本，避免将邻槽日志写入原项目的临时实例记录。"""
    offset = float(rec.get("client_offset") or 0)
    jobs = list(rec.get("jobs") or [])
    for pid in set(projects.values()) - {rec["project"]}:
        source = dict(rec, jobs=[])
        gpus, _, _, _, running = _agent_worker_status(rec["host_id"], pid, source, status, meta, offset, now)
        rows = _merge_agent_usage(pid, source, running, gpus, usage, meta, offset)
        jobs.extend(row for row in rows if projects.get(DB.row_attempt_id(row)) == pid)
    rec["jobs"] = jobs


def _norm_drive_sync(raw: object) -> dict | None:
    """校验临时 Agent 心跳上报的 Google Drive 同步状态（唯一实现，#1172）：仅收白名单字段，绝不含令牌。"""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    st = raw.get("stage")
    if isinstance(st, str) and st.strip().lower() in DRIVE_SYNC_STAGES:
        out["stage"] = st.strip().lower()
    for k, lim in (("observed_token", 128), ("committed_token", 128), ("final_token", 128), ("final_gen", 96), ("token", 128), ("last_gen", 96), ("run_id", 96), ("attempt_id", 96)):
        v = raw.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()[:lim]
    for k in ("err_kind", "ckpt_err_kind"):
        ek = raw.get(k)
        if isinstance(ek, str) and ek.strip().lower() in DRIVE_SYNC_ERR_KINDS:
            out[k] = ek.strip().lower()
    if isinstance(raw.get("final_ok"), bool):
        out["final_ok"] = raw["final_ok"]
    upd = _fnum(raw.get("updated_at"))
    if upd is not None and upd >= 0:
        out["updated_at"] = round(upd, 3)
    return out or None


def _agent_resources(rec: dict, meta: dict, gpus: list[dict]) -> tuple[list[dict], str | None, float | None, str | None]:
    storage = rec.get("storage") or []
    if "storage" in meta and isinstance(meta["storage"], list):
        try:
            storage = _norm_storage(meta["storage"])
        except EphemeralError:
            pass
    accel = rec.get("accel")
    if isinstance(meta.get("accel"), str) and meta["accel"].strip():
        accel = meta["accel"].strip()[:ACCEL_MAX]
    elif not accel and gpus:
        accel = gpus[0].get("name")
    cu_rate = rec.get("cu_rate")
    if meta.get("cu_rate") is not None:
        try:
            v = _num(meta.get("cu_rate"), "cu_rate", lo=0.0, hi=10_000.0)
            if v is not None:
                cu_rate = round(v, 2)
        except EphemeralError:
            pass
    artifact_dir = rec.get("artifact_dir")
    if isinstance(meta.get("artifact_dir"), str) and meta["artifact_dir"].strip():
        artifact_dir = meta["artifact_dir"].strip()[:ARTIFACT_DIR_MAX]
    return storage, accel, cu_rate, artifact_dir


def _agent_runtime_paths(hid: str, rec: dict, meta: dict) -> tuple[str, str, str, str]:
    # 预颁发 --agent-token 场景下，客户端启动时可能指定自定义 --worker-dir/--worker-home：
    # 同步回服务端实例记录，确保后续 worker_run_out / override_one / queue_kill / stop 始终指向实际目录（#739）
    data_root = str(rec.get("data_root") or f"/tmp/labmon/{hid}")
    worker_home = str(rec.get("worker_home") or f"{data_root}/labmon")
    local_dir = str(rec.get("local_dir") or f"{data_root}/local")
    py_bin = str(rec.get("python") or "python3")
    for key, cur_val in (("data_root", data_root), ("worker_home", worker_home), ("local_dir", local_dir)):
        raw_dir = meta.get(key)
        if isinstance(raw_dir, str) and raw_dir.strip():
            try:
                clean_dir = _clean_abs_dir(raw_dir, key, cur_val)
            except EphemeralError:
                clean_dir = cur_val
            if key == "data_root":
                data_root = clean_dir
            elif key == "worker_home":
                worker_home = clean_dir
            else:
                local_dir = clean_dir
    if isinstance(meta.get("python"), str) and meta["python"].strip():
        try:
            clean_py = _clean_text(meta["python"], "python", 256)
            if clean_py:
                py_bin = clean_py
        except EphemeralError:
            pass
    return data_root, worker_home, local_dir, py_bin


class _AgentTiming:
    """按客户端时差校准实例时间，判断阶段变化和离线恢复是否需要立即刷新。"""

    def __init__(self, rec: dict, meta: dict, closing: bool, offset: float, t: float) -> None:
        raw_grace = meta.get("grace_until")
        self.grace_until: float | None = None
        if not closing and isinstance(raw_grace, (int, float)) and not isinstance(raw_grace, bool) and float(raw_grace) > 0:
            self.grace_until = round(min(float(raw_grace) + offset, t + MAX_RUN_S), 3)
        raw_ho = meta.get("handover_until")
        self.handover_until: float | None = None
        if not closing and self.grace_until is None and isinstance(raw_ho, (int, float)) and not isinstance(raw_ho, bool):
            cal_hu = float(raw_ho) + offset
            if cal_hu > t:
                self.handover_until = round(min(cal_hu, t + HANDOVER_MAX_S), 3)
        raw_phase = None
        if isinstance(meta.get("phase"), str) and meta["phase"].strip().lower() in PHASE_SET:
            raw_phase = meta["phase"].strip().lower()
        self.eff_phase = effective_phase(raw_phase, online=(not closing), grace_until=self.grace_until)

        old_started_at = rec.get("started_at")
        self.started_at = old_started_at
        if meta.get("started_at") is not None:
            try:
                cal_st = _cal_ts(meta.get("started_at"), offset, t)
            except EphemeralError:
                cal_st = None
            if cal_st is not None and (self.started_at is None or cal_st < float(self.started_at)):
                self.started_at = round(cal_st, 3)

        self.old_state = rec.get("state")
        old_down_at = rec.get("down_at")
        old_phase = rec.get("phase")
        old_grace = rec.get("grace_until") is not None
        old_ho = rec.get("handover_until") is not None
        self.was_down = self.old_state != "online" or old_down_at is not None
        self.recovered_from_down = (not closing) and self.was_down
        self.wake = (
            closing
            or self.recovered_from_down
            or (self.eff_phase != old_phase)
            or ((self.grace_until is not None) != old_grace)
            or ((self.handover_until is not None) != old_ho)
            or (self.started_at != old_started_at)
        )


def _decode_drop_keys(raw: object) -> set[DB._UsageDelKey]:
    out: set[DB._UsageDelKey] = set()
    for item in raw if isinstance(raw, list) else ():
        if isinstance(item, (list, tuple)) and len(item) >= 4:
            if len(item) >= 5:
                out.add((int(item[0]), str(item[1]), str(item[2]), str(item[3]), str(item[4]) if item[4] is not None else None))
            else:
                out.add((int(item[0]), str(item[1]), str(item[2]), str(item[3])))
    return out


def clear_pending_drop_keys(hid: str, instance_id: str | None, cleared: set[DB._UsageDelKey]) -> None:
    """SQLite 替换事务成功落盘后清除已消费的 pending_drop_keys，确保 DB 失败重试时不会丢失待撤销键。"""
    if not cleared:
        return
    with _locked():
        rec = load_json(_file(hid), None)
        if not isinstance(rec, dict) or not _is_agent_rec(rec):
            return
        if instance_id and str(rec.get("instance_id") or "") != str(instance_id):
            return
        cur = _decode_drop_keys(rec.get("pending_drop_keys"))
        rem = cur - set(cleared)
        if rem == cur:
            return
        rec = dict(rec)
        if rem:
            rec["pending_drop_keys"] = [list(k) for k in sorted(rem, key=lambda x: (x[0], x[1], x[2], x[3], str(x[4] if len(x) >= 5 else "")))]
        else:
            rec.pop("pending_drop_keys", None)
        save_json(_file(hid), rec)


def _undo_agent_timeout(hid: str, pid: str, rec: dict, jobs: list[dict], *, defer: bool = False) -> tuple[list[dict], set[DB._UsageDelKey]]:
    iid = str(rec.get("instance_id") or "")
    root = _root_for(hid)
    settled_to_drop: set[DB._UsageDelKey] = set()
    for j in rec.get("jobs") or []:
        if isinstance(j, dict) and j.get("timeout_settled") and j.get("id") and j.get("start_ts") is not None:
            settled_to_drop.add((round(float(j["start_ts"])), str(j["id"]), root, EPHEMERAL_QUEUE, DB.row_attempt_id(j)))
    if iid:
        for _, r in DB.query_usage(host=hid, project=pid, queue=EPHEMERAL_QUEUE, timeout_inst=iid):
            if r.get("s") is not None and r.get("n"):
                settled_to_drop.add((round(float(r["s"])), str(r["n"]), str(r.get("root") or root), EPHEMERAL_QUEUE, DB.row_attempt_id(r)))
    if settled_to_drop and not defer:
        DB.drop_usage_rows(hid, settled_to_drop)
        settled_to_drop = set()
    jobs = [j for j in jobs if not (isinstance(j, dict) and j.get("timeout_settled"))]
    return jobs, settled_to_drop


def _log_agent_sync(hid: str, pid: str, rec: dict, timing: _AgentTiming, t: float) -> None:
    down_at, released = rec["down_at"], rec["released"]
    lost_jobs, release_reason = rec["lost_jobs"], rec["release_reason"]
    closing = rec["closing"]
    if closing and down_at is not None and rec["state"] != "releasing":
        _record_colab_ended_unlocked(rec, float(down_at))
        if timing.old_state in ("online", "releasing") and released and not lost_jobs:
            label = str(rec.get("label") or hid)
            iid = str(rec.get("instance_id") or "")
            close_tail = f"：{release_reason}" if release_reason and release_reason != "已正常释放" else ""
            log_events([{
                "kind": "ephemeral_closed",
                "host": hid,
                "project": pid,
                "ephemeral": True,
                "instance_id": iid,
                "msg": f"临时 Agent 主机 {label}（{iid}）已释放关机{close_tail}",
            }], float(down_at))
    if timing.recovered_from_down:
        label = str(rec.get("label") or hid)
        iid = str(rec.get("instance_id") or "")
        log_events([{
            "kind": "host_up",
            "host": hid,
            "project": pid,
            "ephemeral": True,
            "instance_id": iid,
            "same_inst": True,
            "msg": f"临时 Agent 主机 {label}（{iid}）已恢复同步上线",
        }], t)


def _norm_pool_lease_meta(raw: object, *, nested: bool = False) -> dict | None:
    """白名单规范化 Colab 池热卡租约状态摘要（#1171 / P0-E / P1-B / P1-E）。"""
    if not isinstance(raw, dict):
        return None
    ws = str(raw.get("warm_state") or "").strip()
    if ws not in ("warm_idle", "starting", "busy", "start_failed", "start_uncertain", "resetting", "reset_blocked", "releasing"):
        return None
    out: dict = {"warm_state": ws}
    for k in ("pool_id", "instance_id", "lease_id", "attempt_id", "project", "stage", "reset_error", "work_dir", "jobs_name"):
        v = raw.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()[:256]
    from .colab_pool.guard import guard_fields
    out.update(guard_fields(raw, lease_meta=True))
    for ik in ("lease_gen", "prev_gen"):
        iv = raw.get(ik)
        if isinstance(iv, int) and not isinstance(iv, bool):
            out[ik] = max(0, int(iv))
    for bk in ("keepalive_idle", "start_safe", "drained", "autonomous_timeout"):
        bv = raw.get(bk)
        if isinstance(bv, bool):
            out[bk] = bv
    dl = raw.get("deadlines")
    if isinstance(dl, dict):
        out["deadlines"] = {
            dk: round(float(dl[dk]), 1)
            for dk in ("idle_rem_s", "task_rem_s", "release_rem_s")
            if isinstance(dl.get(dk), (int, float)) and not isinstance(dl.get(dk), bool)
        }
    if not nested and isinstance(raw.get("active_slots"), list):
        if type(raw.get("slot_protocol")) is int and raw["slot_protocol"] == 1:
            out["slot_protocol"] = 1
        for key in ("active_slots", "completed_slots"):
            items = raw.get(key)
            out[key] = [s for item in items if (s := _norm_pool_lease_meta(item, nested=True))
                        and s.get("attempt_id") and s.get("instance_id") == out.get("instance_id")] if isinstance(items, list) else []
        out["active_attempt_ids"] = [s["attempt_id"] for s in out["active_slots"]]
    return out


def sync_agent_state(
    hid: str,
    *,
    status: dict | None = None,
    meta: dict | None = None,
    usage: list[dict] | None = None,
    client_clock: int | None = None,
    instance_id: str | None = None,
    defer_drop: bool = False,
    defer_pool_sync: bool = False,
    t: float | None = None,
) -> dict | None:
    """将 /api/agent/sync 收到的统一 worker 状态与临时实例生命周期元数据同步至 ephemeral/<hid>.json（#690 C4 / #739）。
    传入 instance_id 时在锁内原子核对：若同名主机已被新实例接替，不覆写任何状态并返回 stale_instance=True。"""
    t = time.time() if t is None else float(t)
    meta = meta if isinstance(meta, dict) else {}
    with _locked():
        rec = load_json(_file(hid), None)
        if not isinstance(rec, dict) or not _is_agent_rec(rec):
            return None
        if instance_id and str(rec.get("instance_id") or "") != str(instance_id):
            return {"stale_instance": True, "project": str(rec.get("project") or ""), "want_stop": False, "closing": False, "wake": False}
        pid = str(rec["project"])
        offset = (t - float(client_clock)) if isinstance(client_clock, (int, float)) else float(rec.get("client_offset") or 0.0)
        closing = bool(meta.get("closing"))
        if closing and meta.get("cancel_if_unsynced") and rec.get("synced_once"):
            raise EphemeralError(409, f"临时主机 {hid} 已收到远端同步并可能已启动 worker，保留本次注册与令牌")
        released_raw = meta.get("released")
        if released_raw is not None and not isinstance(released_raw, bool):
            raise EphemeralError(400, "released 须为布尔值")
        managed = rec.get("managed_release") or meta.get("managed_release") is True
        pending = closing and released_raw is False and meta.get("release_pending") is not False and not meta.get("cancel_if_unsynced")
        if rec.get("closing") and (rec.get("state") != "releasing" or not closing or
                                   (not pending and (managed or released_raw is not True))):
            raise EphemeralError(409, "实例已进入收尾，只接受本次释卡确认")
        if managed and closing and released_raw is not False:
            raise EphemeralError(409, "托管实例须由供给侧确认释卡")
        release_reason_raw = _clean_text(meta.get("release_reason"), "release_reason", RELEASE_REASON_MAX, truncate=True) if meta.get("release_reason") else None

        prev_running = [
            j for j in list(rec.get("jobs") or []) + list(rec.get("unmatched_running") or [])
            if isinstance(j, dict) and j.get("status") == "running" and j.get("id")
        ]
        gpus, mem, cpu_count, cpu_pct, jobs = _agent_worker_status(hid, pid, rec, status, meta, offset, t)
        # 将本轮 worker 上报的终态 usage 摘要合入 rec["jobs"]，确保关闭后 ephemeral_ended[].done 仍完整保留最近跑完记录（#739）
        if usage:
            jobs = _merge_agent_usage(pid, rec, jobs, gpus, usage, meta, offset)
        unmatched_running: list[dict] = []
        if prev_running:
            present = {(j.get("id"), DB.row_attempt_id(j)) for j in jobs if isinstance(j, dict)}
            present_ids = {j.get("id") for j in jobs if isinstance(j, dict) and j.get("status") in ("done", "failed", "unknown")}
            seen_u: set[tuple[str, str | None]] = set()
            for pj in prev_running:
                paid = DB.row_attempt_id(pj)
                uk = (str(pj["id"]), paid)
                if uk in seen_u:
                    continue
                missing = ((pj["id"], paid) not in present) if paid else (
                    pj["id"] not in present_ids and not any(j.get("id") == pj["id"] and j.get("status") == "running" for j in jobs)
                )
                if missing:
                    seen_u.add(uk)
                    if closing:
                        jobs.append(dict(pj))
                    else:
                        unmatched_running.append(dict(pj))
        storage, accel, cu_rate, artifact_dir = _agent_resources(rec, meta, gpus)
        data_root, worker_home, local_dir, py_bin = _agent_runtime_paths(hid, rec, meta)
        timing = _AgentTiming(rec, meta, closing, offset, t)

        # 超时转 down 后同实例恢复同步（或直接发 closing=True 正常收尾）：撤销 _expire_unlocked 写入的 timeout_inst 合成失败用量行，
        # 防止真实 worker 上报的真实 root/queue 终态行与旧合成行并存造成双份统计（#739）
        drop_usage_keys: set[DB._UsageDelKey] = _decode_drop_keys(rec.get("pending_drop_keys"))
        if timing.old_state == "down" and (not closing or released_raw is not False or pending):
            jobs, newly_dropped = _undo_agent_timeout(hid, pid, rec, jobs, defer=defer_drop)
            drop_usage_keys |= newly_dropped
        if drop_usage_keys and not defer_drop:
            DB.drop_usage_rows(hid, drop_usage_keys)
            drop_usage_keys = set()

        state = "online"
        down_at = down_reason = None
        lost_jobs: list[dict] = []
        released = False
        release_reason = None
        if closing:
            state = "releasing" if pending else "down"
            down_at = rec["down_at"] if pending and rec.get("down_at") is not None else round(t, 3)
            still_running = [j for j in jobs if j.get("status") == "running"]
            if pending:
                down_reason = release_reason_raw or "释卡未确认，实例可能仍在计费，请核对 colab stop"
                if still_running:
                    lost_jobs = [{"id": j["id"], "artifact_dir": j.get("artifact_dir")} for j in still_running]
                    jobs = [
                        dict(j, status="unknown", end_ts=down_at, rc=None)
                        if j.get("status") == "running" else j
                        for j in jobs
                    ]
            elif still_running and released_raw is False:
                down_reason = "临时主机退出时仍有任务未完成"
                lost_jobs = [{"id": j["id"], "artifact_dir": j.get("artifact_dir")} for j in still_running]
                usage_rec = dict(rec, gpus=gpus, accel=accel, cu_rate=cu_rate, mem=mem, jobs=jobs)
                finalized = _settle_running_usage(usage_rec, still_running, end_ts=down_at, reason=down_reason, t=t)
                fmap = {id(oj): fj for oj, fj in zip(still_running, finalized)}
                jobs = [fmap.get(id(j), j) for j in jobs]
            else:
                released = released_raw is not False
                release_reason = release_reason_raw or ("已正常释放" if released else None)
                if not released:
                    down_reason = release_reason_raw or "守护进程已退出（未释放计费实例）"
                if still_running:
                    usage_rec = dict(rec, gpus=gpus, accel=accel, cu_rate=cu_rate, mem=mem, jobs=jobs)
                    _settle_running_usage(
                        usage_rec, still_running, end_ts=down_at,
                        reason=release_reason or down_reason or "临时主机已关闭", t=t,
                    )
                jobs = [j for j in jobs if j.get("status") != "running"]

        want_stop = bool(rec.get("want_stop")) and not closing
        if "pool_lease" in meta:
            pool_lease = _norm_pool_lease_meta(meta["pool_lease"])
        elif pool_lease := rec.get("pool_lease"):
            pool_lease["stale"] = True  # 缺报时只留作日志对账，不能据此解冻。
        rec = dict(rec)
        rec.update({
            "state": state,
            "managed_release": bool(managed),
            "drained": meta.get("drained") is not False,
            "release_pending": bool(meta.get("release_pending")),
            "synced_once": bool(rec.get("synced_once")) or (not closing),
            "phase": timing.eff_phase,
            "closing": closing,
            "released": released,
            "release_reason": release_reason,
            "grace_until": timing.grace_until,
            "handover_until": timing.handover_until,
            "want_stop": want_stop,
            "stop_by": rec.get("stop_by") if want_stop else None,
            "stop_at": rec.get("stop_at") if want_stop else None,
            "down_at": down_at,
            "down_reason": down_reason,
            "lost_jobs": lost_jobs,
            "accel": accel,
            "cu_rate": cu_rate,
            "started_at": timing.started_at,
            "last_seen": round(t, 3),
            "last_push_t": round(t, 3),
            "client_offset": round(offset, 3),
            "gpus": gpus,
            "cpu_pct": cpu_pct,
            "cpu_count": cpu_count,
            "mem": mem,
            "storage": storage,
            "artifact_dir": artifact_dir,
            "drive_sync": _norm_drive_sync(meta.get("drive_sync")) if "drive_sync" in meta else rec.get("drive_sync"),
            "pool_lease": lease_snapshot(pool_lease),
            "data_root": data_root,
            "worker_home": worker_home,
            "local_dir": local_dir,
            "python": py_bin,
            "jobs": jobs,
            "unmatched_running": unmatched_running,
            "pending_drop_keys": [list(k) for k in sorted(drop_usage_keys, key=lambda x: (x[0], x[1], x[2], x[3], str(x[4] if len(x) >= 5 else "")))],
        })
        save_json(_file(hid), rec)
        _log_agent_sync(hid, pid, rec, timing, t)
        stop_confirm = ((hid, str(rec.get("instance_id") or "") or None, t)
                        if closing and _is_release_confirmed(rec) else None)
        pool_sync_rec = dict(rec, pool_lease=pool_lease) if rec.get("colab_pool") else None
        res = {
            "project": pid, "want_stop": want_stop, "closing": closing,
            "releasing": pending, "wake": timing.wake,
            "drop_usage_keys": drop_usage_keys,
        }
        if defer_pool_sync:
            res["_pool_sync_rec"] = pool_sync_rec
            res["_stop_confirm"] = stop_confirm
    if not defer_pool_sync:
        if pool_sync_rec is not None:
            from . import colabpool as CLP
            result = CLP.on_ephemeral_agent_synced(pool_sync_rec, t=t)
            if result.get("completed_slot_acks"):
                res["completed_slot_acks"] = result["completed_slot_acks"]
        if stop_confirm is not None:
            from . import colabpool as CLP
            CLP.confirm_instance_stopped(stop_confirm[0], stop_confirm[1], t=stop_confirm[2])
    return res


def sync_pool_attempt_binding(
    hid: str,
    instance_id: str | None,
    *,
    job_id: int | None,
    attempt_id: str | None,
    materialized_job: str | None = None,
    project: str | None = None,
    lease_id: str | None = None,
    clear_stale_jobs: bool = True,
) -> bool:
    """阶段 B / 热卡跨租约切换回填 pool_job_id、attempt_id、lease_id 与 project 至 ephemeral/<hid>.json，并隔离旧租约历史防串账（P0-A / P1-D）。"""
    if not hid or not HOST_ID_RE.fullmatch(hid):
        return False
    with _locked():
        rec = load_json(_file(hid), None)
        if not isinstance(rec, dict) or not _is_agent_rec(rec):
            return False
        if instance_id and rec.get("instance_id") != instance_id:
            return False
        changed = False
        prev_aid = rec.get("attempt_id")
        if project and rec.get("project") != project:
            rec["project"] = str(project)
            changed = True
        if job_id is not None and rec.get("pool_job_id") != job_id:
            rec["pool_job_id"] = int(job_id)
            changed = True
        if attempt_id is not None and rec.get("attempt_id") != attempt_id:
            rec["attempt_id"] = str(attempt_id) if attempt_id else None
            changed = True
            if clear_stale_jobs and attempt_id and prev_aid != attempt_id:
                old_jobs = list(rec.get("jobs") or [])
                rec["jobs"] = [j for j in old_jobs if isinstance(j, dict) and DB.row_attempt_id(j) == attempt_id]
        if lease_id is not None and rec.get("lease_id") != lease_id:
            rec["lease_id"] = str(lease_id) if lease_id else None
            changed = True
        if materialized_job is not None and rec.get("materialized_job") != materialized_job:
            rec["materialized_job"] = str(materialized_job) if materialized_job else None
            changed = True
        if changed:
            save_json(_file(hid), rec)
        return changed


def _revoke_closed_unlocked(hid: str, instance_id: str | None, token_hash: str | None = None) -> None:
    """调用方持有临时机锁且已核对实例，令牌和通道一并回收。"""
    from . import agent as AG
    AG.revoke_token(hid, token_hash=token_hash, instance_id=instance_id)
    AG.clear_host(hid)


def _is_release_confirmed(rec: Mapping[str, Any]) -> bool:
    """判断临时实例是否已确认释放停机（唯一判定：state=='down' 且 released is True，供推模式/Agent/人工确认清理共用，R3 P1-1/P2-1）。"""
    return rec.get("state") == "down" and bool(rec.get("released"))


def _read_release_rec(hid: str, *, strict_read: bool) -> dict | None:
    fp = _file(hid)
    if strict_read:
        if not fp.exists():
            return None
        raw = json.loads(fp.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"临时实例状态文件格式损坏：{fp.name}")
        return raw
    raw = load_json(fp, None)
    return raw if isinstance(raw, dict) else None


def _can_confirm_release(
    rec: dict | None,
    instance_id: str,
    *,
    pool_id: str | None,
    provider_stopped: bool,
    force_undrained: bool,
) -> tuple[bool, str]:
    """核对 (instance_id, pool_id) 并判定是否允许确认释放（供给侧停机确认支持收口仍为 online 或未确认 down 的托管实例）。"""
    if not rec or not _is_agent_rec(rec) or rec.get("instance_id") != instance_id:
        return False, ""
    if pool_id is not None and rec.get("colab_pool") != pool_id:
        return False, ""
    st = rec.get("state")
    if _is_release_confirmed(rec):
        return False, ""
    if provider_stopped:
        if pool_id is None:
            return False, ""
        if st == "releasing":
            drained = bool(rec.get("drained"))
            if not drained and not force_undrained:
                return False, ""
            return True, "已停止" if drained else "已停止（部分日志未完全同步）"
        if st in ("online", "down"):
            return True, "已停止"
        return False, ""
    if not rec.get("managed_release") or st != "releasing":
        return False, ""
    drained = bool(rec.get("drained"))
    if not drained and not force_undrained:
        return False, ""
    return True, "已停止" if drained else "已停止（部分日志未完全同步）"


def _confirm_release_unlocked(hid: str, rec: dict, *, reason: str, t: float) -> None:
    """在 ephemeral 锁内把已确认释放的实例落盘为已释放、清理运行态字段、吊销令牌并补记关闭事件。"""
    timing = _AgentTiming(rec, {}, True, 0, t)
    down_at = float(rec["down_at"]) if rec.get("state") == "down" and rec.get("down_at") is not None else t
    running_jobs = [j for j in (rec.get("jobs") or []) if isinstance(j, dict) and j.get("status") == "running"]
    _settle_running_usage(rec, running_jobs, end_ts=down_at, reason=reason, t=t)
    clean_jobs = [j for j in (rec.get("jobs") or []) if not (isinstance(j, dict) and j.get("status") == "running")]
    rec.update(
        state="down",
        closing=True,
        released=True,
        release_pending=False,
        phase=None,
        grace_until=None,
        handover_until=None,
        want_stop=False,
        stop_by=None,
        stop_at=None,
        down_at=down_at,
        down_reason=None,
        release_reason=reason,
        lost_jobs=[],
        unmatched_running=[],
        jobs=clean_jobs,
    )
    save_json(_file(hid), rec)
    _revoke_closed_unlocked(hid, rec.get("instance_id"))
    _log_agent_sync(hid, rec["project"], rec, timing, t)


def confirm_managed_release(
    hid: str,
    instance_id: str,
    *,
    pool_id: str | None = None,
    provider_stopped: bool = False,
    force_undrained: bool = False,
    strict_read: bool = False,
    t: float | None = None,
) -> bool:
    """供给侧确认对应会话 stop/reclaimed/消失后调用。按 (host_id, instance_id[, pool_id]) 精确核对，拒绝迟到、跨实例或重复确认。
    默认要求 managed_release 且 state=='releasing' 且 drained=True；
    仅当 Agent 排空失败退出可传 force_undrained=True；托管池供给侧确认实例已停机时传 pool_id + provider_stopped=True，
    可将仍为 online 或未确认 down 的同池同实例立即退役并唤醒工作台刷新。
    传 strict_read=True 时文件存在但读取/解析失败必须原样抛错（严禁被 load_json 吞成 False 误清补偿队列，P1-Q07）。"""
    from .util import now
    LS.need("确认托管临时机释卡")
    if not instance_id or not HOST_ID_RE.fullmatch(hid):
        return False
    want_pool = str(pool_id).strip() or None if pool_id is not None else None
    t = now() if t is None else t
    with _locked():
        rec = _read_release_rec(hid, strict_read=strict_read)
        ok, _ = _can_confirm_release(
            rec, instance_id, pool_id=want_pool, provider_stopped=provider_stopped, force_undrained=force_undrained,
        )
        if not ok:
            return False
    # 先在剥离 running 任务前结转池尝试与租约，保留 killed(143) 所需的末行日志与 strict_read 重试语义
    from . import colabpool as CLP
    CLP.confirm_instance_stopped(hid, instance_id, strict_read=strict_read, t=t)
    with _locked():
        rec = _read_release_rec(hid, strict_read=strict_read)
        ok, reason = _can_confirm_release(
            rec, instance_id, pool_id=want_pool, provider_stopped=provider_stopped, force_undrained=force_undrained,
        )
        if not ok or rec is None:
            return False
        _confirm_release_unlocked(hid, rec, reason=reason, t=t)
    from . import fleetops as FO
    FO.notify_overview_wake()
    return True


def finalize_closed_agent(
    hid: str,
    *,
    instance_id: str | None = None,
    token_hash: str | None = None,
) -> None:
    """在 ephemeral 锁内原子吊销已关闭临时 Agent 实例的令牌并清理通道（#739）：
    仅当磁盘当前记录仍属于本次关闭的 instance_id 且 closing=True 时执行清理，
    彻底杜绝旧实例关闭收尾误清并发新注册同名主机通道与令牌的竞态。"""

    with _locked():
        rec = load_json(_file(hid), None)
        if not isinstance(rec, dict) or not _is_agent_rec(rec):
            return
        if instance_id and str(rec.get("instance_id") or "") != str(instance_id):
            return
        if not rec.get("closing") or rec.get("state") == "releasing":
            return
        _revoke_closed_unlocked(hid, instance_id, token_hash)


def _online_deadline(rec: dict, started: float) -> float:
    """计算在线临时主机的有效心跳超时截止时刻（唯一实现，#578、#739）：
    普通运行中严格按 max(last_seen, started) + ttl_s；无 running 且临时 Agent 处于 --keep-vm 交棒待命期时延至 handover_until（上限 HANDOVER_MAX_S）。"""
    last_seen = float(rec.get("last_seen") or 0)
    ttl_s = float(rec.get("ttl_s") or TTL_DEFAULT)
    ref = max(last_seen, started) if started else last_seen
    base = ref + ttl_s
    hu = rec.get("handover_until")
    if hu is None or isinstance(hu, bool) or rec.get("grace_until") is not None:
        return base
    if any(j.get("status") == "running" for j in rec.get("jobs") or []):
        return base
    try:
        hu_f = float(hu)
    except (TypeError, ValueError):
        return base
    if not math.isfinite(hu_f):
        return base
    return max(base, min(hu_f, ref + HANDOVER_MAX_S))


def _strip_legacy_queued(jobs: list[dict] | None) -> list[dict]:
    """可删（2026-12-20）：过滤 C5 部署前 7 天内落盘的旧 batch queued 记录（满 PURGE_S 自动清理后可删）。"""
    return [j for j in (jobs or []) if isinstance(j, dict) and j.get("status") != "queued"]


def _expire_unlocked(t: float) -> list[dict]:
    """在持有锁的情况下推进状态机：TTL/交棒超时结转、满 7 天自动清理（保留 SQLite usage 表中的用量历史）。"""
    started = float(DP.RUNNING.get("started") or 0)
    kept: list[dict] = []
    for rec in _load_all_unlocked():
        hid = rec["host_id"]
        if rec.get("state") == "online":
            if t > _online_deadline(rec, started):
                was_handover = rec.get("handover_until") is not None
                rec = dict(rec)
                rec["state"] = "down"
                rec["released"] = False
                rec["release_reason"] = None
                rec["grace_until"] = None
                rec["phase"] = None
                rec["handover_until"] = None
                rec["down_at"] = round(t, 3)
                unmatched = [j for j in rec.get("unmatched_running") or [] if isinstance(j, dict) and j.get("id")]
                running = [j for j in rec.get("jobs") or [] if j.get("status") == "running"]
                rec["unmatched_running"] = []
                if running or unmatched:
                    rec["down_reason"] = "失联超时（临时主机可能已失联或被回收）"
                    lost = []
                    new_jobs = []
                    for j in _strip_legacy_queued(rec.get("jobs")):
                        if j.get("status") == "running":
                            fj = dict(j, status="failed", end_ts=round(t, 3), rc=-1,
                                      timeout_settled=True,
                                      fail_reason="临时主机失联超时（可能已失联或被回收）")
                            new_jobs.append(fj)
                            lost.append({"id": fj["id"], "artifact_dir": fj.get("artifact_dir")})
                        else:
                            new_jobs.append(j)
                    for uj in unmatched:
                        fj = dict(uj, status="unknown", end_ts=round(t, 3), rc=None)
                        new_jobs.append(fj)
                        lost.append({"id": fj["id"], "artifact_dir": fj.get("artifact_dir")})
                    rec["jobs"] = new_jobs
                    rec["lost_jobs"] = lost
                    settled_fail = [j for j in new_jobs if j.get("timeout_settled")]
                    if settled_fail:
                        _record_usage(rec, settled_fail, t)
                    names = "、".join(x["id"] for x in lost)
                    log_events([{
                        "kind": "host_down", "host": hid, "project": rec["project"],
                        "ephemeral": True, "instance_id": rec.get("instance_id"),
                        "msg": f"临时主机 {rec.get('label') or hid} 失联超时离线，中断任务：{names}",
                    }], t)
                elif was_handover:
                    rec["jobs"] = _strip_legacy_queued(rec.get("jobs"))
                    rec["down_reason"] = "交棒等待超时，实例可能仍在计费，请确认已 colab stop"
                    rec["lost_jobs"] = []
                else:
                    rec["jobs"] = _strip_legacy_queued(rec.get("jobs"))
                    rec["down_reason"] = None
                    rec["lost_jobs"] = []
                save_json(_file(hid), rec)
                _record_colab_ended_unlocked(rec, rec["down_at"])
        if rec.get("state") == "down":
            down_t = float(rec.get("down_at") or rec.get("last_seen") or 0)
            if t - down_t >= PURGE_S:
                if down_t > 0:
                    _record_colab_ended_unlocked(rec, down_t)
                _unlink_ephemeral_state(hid)
                continue
        if rec.get("jobs"):
            rec["jobs"] = _strip_legacy_queued(rec.get("jobs"))
        kept.append(rec)
    return kept


def tick(t: float | None = None) -> list[dict]:
    """推进所有临时主机状态机（TTL 超时结转 + 7 天清理），返回仍保留的临时主机记录。"""
    t = time.time() if t is None else float(t)
    with _locked():
        return _expire_unlocked(t)


def _dup_running_unlocked(recs: list[dict], pid: str, cur_iid: str, cur_jobs: list[dict]) -> list[str]:
    """检测同一项目其他在线实例是否正在跑相同 job_id。"""
    running_ids = {j["id"] for j in cur_jobs if j.get("status") == "running"}
    if not running_ids:
        return []
    others: set[str] = set()
    for r in recs:
        if r.get("project") != pid or r.get("state") != "online" or r.get("instance_id") == cur_iid:
            continue
        for j in r.get("jobs") or []:
            if j.get("status") == "running":
                others.add(j["id"])
    return sorted(running_ids & others)


def duplicate_jobs(pid: str, t: float | None = None) -> dict[str, list[dict]]:
    """返回项目 pid 下被 >= 2 个在线临时实例同时 running 的任务：{job_id: [{host_id, label, instance_id, artifact_dir}]}。"""
    t = time.time() if t is None else float(t)
    by_job: dict[str, list[dict]] = {}
    for r in tick(t):
        if r.get("project") != pid or r.get("state") != "online":
            continue
        for j in r.get("jobs") or []:
            if j.get("status") == "running":
                by_job.setdefault(j["id"], []).append({
                    "host_id": r["host_id"], "label": r.get("label") or r["host_id"],
                    "instance_id": r["instance_id"], "artifact_dir": j.get("artifact_dir"),
                })
    return {jid: xs for jid, xs in by_job.items() if len({x["instance_id"] for x in xs}) > 1}


def _push_ids(body: dict, who_role: str) -> tuple[str, str, str]:
    if not isinstance(body, dict):
        raise EphemeralError(400, "请求体须为 JSON 对象")

    pid = _clean_text(body.get("project"), "project", 64, required=True)
    try:
        PJ.require(pid)
    except PJ.Refused as e:
        raise EphemeralError(e.code, e.msg) from e
    if pid in PJ.archived():
        raise EphemeralError(409, f"项目 {pid} 已归档，不能上报临时主机状态")

    hid = _clean_text(body.get("host_id"), "host_id", 64, required=True)
    if not HOST_ID_RE.fullmatch(hid) or hid.lower() in RESERVED_HOSTS:
        raise EphemeralError(400, f"host_id {hid!r} 不合法：仅允许字母、数字及 _ . -，字母或数字开头，最长 64 字符且不能用保留名")
    if any(str(h.get("id")).lower() == hid.lower() for h in all_hosts()):
        if who_role != "admin":
            raise EphemeralError(409, f"临时主机标识 {hid} 不可用，请换一个标识")
        raise EphemeralError(409, f"host_id {hid} 与主机清单 hosts.toml 中的已有主机重名，请换一个临时主机标识")

    iid = _clean_text(body.get("instance_id"), "instance_id", 64, required=True)
    if not INSTANCE_ID_RE.fullmatch(iid):
        raise EphemeralError(400, f"instance_id {iid!r} 不合法")
    return pid, hid, iid


class _PushReport:
    """单次推送的心跳数据。先校验上报字段，取锁后再与旧实例比对。"""

    def __init__(self, body: dict, hid: str, t: float) -> None:
        self.label = _clean_text(body.get("label"), "label", LABEL_MAX, truncate=True) or hid
        ttl_raw = _num(body.get("ttl_s"), "ttl_s")
        self.ttl_s = int(max(TTL_MIN, min(TTL_MAX, round(ttl_raw)))) if ttl_raw is not None else TTL_DEFAULT

        self.closing = body.get("closing", False)
        if not isinstance(self.closing, bool):
            raise EphemeralError(400, "closing 须为布尔值")
        self.released_raw = body.get("released")
        if self.released_raw is not None and not isinstance(self.released_raw, bool):
            raise EphemeralError(400, "released 须为布尔值")
        self.release_reason_raw = _clean_text(body.get("release_reason"), "release_reason", RELEASE_REASON_MAX, truncate=True)

        client_t = _num(body.get("client_t"), "client_t", lo=0.0)
        self.offset = (t - client_t) if client_t is not None else 0.0

        self.gpus = _norm_gpus(body.get("gpus"), hid)
        self.cpu_pct = _num(body.get("cpu_pct"), "cpu_pct", lo=0.0, hi=100.0)
        self.cpu_count = _num(body.get("cpu_count"), "cpu_count", lo=0.0, hi=1024.0)
        if self.cpu_count is not None and self.cpu_count <= 0.0:
            raise EphemeralError(400, "cpu_count 须大于 0")
        self.mem = _norm_mem(body.get("mem"))
        self.storage = _norm_storage(body.get("storage"))
        self.raw_started_at = _cal_ts(body.get("started_at"), self.offset, t)
        self.raw_grace_until = _num(body.get("grace_until"), "grace_until", lo=0.0)
        self.raw_phase = normalize_phase(body.get("phase"))
        self.raw_accel = _clean_text(body.get("accel"), "accel", ACCEL_MAX, truncate=True)
        self.raw_cu_rate = _num(body.get("cu_rate"), "cu_rate", lo=0.0, hi=10_000.0)

    def _check_transition(self, body: dict, old: dict | None, same_inst: bool, t: float) -> bool:
        # 若为同一已关闭实例的 closing 重试，复用原 client_offset 保持时间戳完全幂等
        self.eff_offset = float(cast(dict, old)["client_offset"]) if (same_inst and cast(dict, old).get("closing") and self.closing and cast(dict, old).get("client_offset") is not None) else self.offset
        self.prev_jobs = {j["id"]: j for j in (cast(dict, old).get("jobs") or [])} if same_inst else {}
        self.jobs = _norm_jobs(body.get("jobs"), self.prev_jobs, self.eff_offset, t)
        self.incoming_ids = {j["id"] for j in self.jobs}

        # 预计算保修截止与阶段，供节流放行与 wake 统一判定（#570、#576、#740）
        has_running = any(j["status"] == "running" for j in self.jobs)
        self.grace_until: float | None = None
        if not self.closing and self.raw_grace_until is not None and any(j["status"] == "failed" for j in self.jobs) and not has_running:
            self.grace_until = round(min(self.raw_grace_until + self.eff_offset, t + MAX_RUN_S), 3)
        self.eff_phase = effective_phase(self.raw_phase, online=(not self.closing), grace_until=self.grace_until)
        old_phase = effective_phase(
            cast(dict, old).get("phase"),
            online=(cast(dict, old).get("state") == "online"),
            grace_until=cast(dict, old).get("grace_until") if cast(dict, old).get("state") == "online" else None,
        ) if same_inst else None

        # 检查任务状态是否发生关键跃迁（终态跃迁、running 切换、阶段切换、保修进入或退出与 closing 均放行 5s 节流）
        terminal_changed = any(
            j["status"] in ("done", "failed") and (
                (self.prev_jobs.get(j["id"]) or {}).get("status") != j["status"]
                or DB.row_attempt_id(j) != DB.row_attempt_id(self.prev_jobs.get(j["id"]) or {}))
            for j in self.jobs
        )
        running_changed = {(j["id"], j.get("phase"), DB.row_attempt_id(j)) for j in self.jobs if j["status"] == "running"} != {
            (jid, pj.get("phase"), DB.row_attempt_id(pj)) for jid, pj in self.prev_jobs.items() if pj.get("status") == "running"
        }
        prev_grace_on = (cast(dict, old).get("grace_until") is not None) if same_inst else False
        state_changed = (
            terminal_changed
            or running_changed
            or ((self.grace_until is not None) != prev_grace_on)
            or bool(same_inst and self.eff_phase != old_phase)
        )
        if same_inst and cast(dict, old).get("state") == "online" and not self.closing and not state_changed:
            if t - float(cast(dict, old).get("last_push_t") or 0) < MIN_PUSH_GAP_S:
                raise EphemeralError(429, f"上报过于频繁：单台临时主机最短间隔 {int(MIN_PUSH_GAP_S)} 秒")
        return state_changed

    def _recover(self, hid: str, pid: str, iid: str, old: dict | None, same_inst: bool,
                 t: float, wake: bool) -> tuple[bool, set[DB._UsageDelKey]]:
        # 超时转 down 后重连或新实例复用同名 host_id 上线：允许在未 closing 时恢复 online；
        # 同 instance_id 重连时撤销此前超时误结转的 usage 记录；若超时后曾被清理（old is None），
        # 后续同任务重连或上报终态时亦从 usage.jsonl 识别同起点 rc=-1 误结转行并替换。
        came_up = old is not None and old.get("state") == "down" and not self.closing
        settled_to_drop: set[DB._UsageDelKey] = set()
        root = _root_for(hid)
        if same_inst:
            for j in self.jobs:
                if j["id"] not in self.incoming_ids:
                    continue
                pj = self.prev_jobs.get(j["id"]) or {}
                if DB.row_attempt_id(pj) != DB.row_attempt_id(j):
                    continue
                if pj.get("timeout_settled") and pj.get("start_ts") is not None:
                    settled_to_drop.add((round(float(pj["start_ts"])), j["id"], root, EPHEMERAL_QUEUE, DB.row_attempt_id(pj)))
        elif old is None:
            existing = [
                r for _, r in DB.query_usage(host=hid, project=pid, queue=EPHEMERAL_QUEUE, timeout_inst=iid)
            ]
            if existing:
                for j in self.jobs:
                    js = j.get("start_ts")
                    if js is None:
                        continue
                    for r in existing:
                        if (DB.row_attempt_id(r) == DB.row_attempt_id(j) and r.get("n") == j["id"] and r.get("root") == root
                                and abs(float(r.get("s") or 0) - float(js)) <= 5.0):
                            settled_to_drop.add((round(float(r.get("s") or 0)), j["id"], root, EPHEMERAL_QUEUE, DB.row_attempt_id(r)))
        if came_up:
            wake = True
            up_msg = f"临时主机 {self.label}（{iid}）恢复心跳" if same_inst else f"临时主机 {self.label}（{iid}）新实例上线"
            log_events([{
                "kind": "host_up", "host": hid, "project": pid,
                "ephemeral": True, "instance_id": iid, "same_inst": same_inst,
                "msg": up_msg,
            }], t)
        return wake, settled_to_drop

    def _record(self, hid: str, pid: str, iid: str, who: str | None, old: dict | None, same_inst: bool, t: float) -> dict:
        jobs = self.jobs
        down_at = None
        down_reason = None
        lost_jobs: list[dict] = []
        state = "online"
        released = False
        release_reason = None
        if self.closing:
            state = "down"
            down_at = cast(dict, old).get("down_at") if (same_inst and cast(dict, old).get("closing") and cast(dict, old).get("down_at")) else round(t, 3)
            still_running = [j for j in jobs if j["status"] == "running"]
            if still_running:
                down_reason = "临时主机退出时仍有任务未完成"
                new_jobs = []
                for j in jobs:
                    if j["status"] == "running":
                        fj = dict(j, status="failed", end_ts=round(t, 3), rc=-1, fail_reason=down_reason)
                        new_jobs.append(fj)
                        lost_jobs.append({"id": fj["id"], "artifact_dir": fj.get("artifact_dir")})
                    else:
                        new_jobs.append(j)
                jobs = new_jobs
            else:
                released = self.released_raw is not False
                if released:
                    prev_reason = cast(dict, old).get("release_reason") if (same_inst and cast(dict, old).get("closing")) else None
                    release_reason = self.release_reason_raw or prev_reason or "已正常释放"

        # same_inst 成立时，旧记录必定存在且实例编号一致。
        first_seen = cast(dict, old).get("first_seen", round(t, 3)) if same_inst else round(t, 3)
        if same_inst and cast(dict, old).get("started_at") is not None:
            eff_started_at = float(cast(dict, old)["started_at"])
        elif self.raw_started_at is not None:
            eff_started_at = self.raw_started_at
        else:
            eff_started_at = float(first_seen)
        eff_accel = self.raw_accel if self.raw_accel is not None else (cast(dict, old).get("accel") if same_inst else None)
        eff_cu_rate = round(self.raw_cu_rate, 2) if self.raw_cu_rate is not None else (cast(dict, old).get("cu_rate") if same_inst else None)
        # 远程停止指令仅对同一在线 instance_id 生效；closing=True 或换新 instance_id 时自动清除
        want_stop = bool(cast(dict, old).get("want_stop")) if (same_inst and not self.closing) else False
        stop_by = cast(dict, old).get("stop_by") if want_stop else None
        stop_at = cast(dict, old).get("stop_at") if want_stop else None

        rec = {
            "host_id": hid,
            "project": pid,
            "instance_id": iid,
            "label": self.label,
            "ttl_s": self.ttl_s,
            "state": state,
            "phase": self.eff_phase,
            "closing": self.closing,
            "released": released,
            "release_reason": release_reason,
            "grace_until": self.grace_until,
            "handover_until": None,
            "want_stop": want_stop,
            "stop_by": stop_by,
            "stop_at": stop_at,
            "down_at": down_at,
            "down_reason": down_reason,
            "lost_jobs": lost_jobs,
            "first_seen": first_seen,
            "started_at": round(eff_started_at, 3),
            "accel": eff_accel,
            "cu_rate": eff_cu_rate,
            "last_seen": round(t, 3),
            "last_push_t": round(t, 3),
            "client_offset": round(self.eff_offset, 3),
            "gpus": self.gpus,
            "cpu_pct": round(self.cpu_pct, 1) if self.cpu_pct is not None else None,
            "cpu_count": (int(self.cpu_count) if self.cpu_count == int(self.cpu_count) else round(self.cpu_count, 4)) if self.cpu_count is not None else None,
            "mem": self.mem,
            "storage": self.storage,
            "jobs": jobs,
            "pushed_by": who,
            **_resolve_instance_binding(
                hid, pid, iid, who,
                explicit_pool=None,
                old=old if same_inst else None,
            ),
        }
        return rec


def _push_instance_unlocked(hid: str, pid: str, iid: str, who: str | None, who_role: str, t: float,
                            closing: bool, viewer=None) -> tuple[list[dict], dict | None, dict | None, bool]:
    recs = _expire_unlocked(t)
    old = next((r for r in recs if r["host_id"].lower() == hid.lower()), None)
    if old and not _can_change_instance(viewer, old):
        raise EphemeralError(403 if who_role == "admin" else 409, "临时主机标识不可用，请换一个标识")
    # 按大小写不敏感语义检查标识冲突（兼容 macOS 大小写不敏感状态卷，防跨项目覆盖）
    if old and old.get("state") == "releasing":
        raise EphemeralError(409, "临时主机尚未确认释卡，请先核实计费状态")
    if old and old["host_id"] != hid:
        if old.get("project") != pid:
            if who_role != "admin":
                from . import users as U
                if U.owner_of(old["project"]) != who:
                    raise EphemeralError(409, f"临时主机标识 {hid} 不可用，请换一个标识")
            elif old.get("state") == "online":
                raise EphemeralError(409, f"临时主机 {hid} 与项目 {old['project']} 在线主机 {old['host_id']} 标识冲突（大小写不同），不能重名上报")
        raise EphemeralError(409, f"临时主机标识 {hid} 与已有主机 {old['host_id']} 仅大小写不同，请保持一致或换一个标识")

    # 防止跨项目抢占 host_id（记录 raw_old 以便后续接替已离线旧 agent 时清理旧令牌与通道）
    raw_old = old
    if old and old.get("project") != pid:
        if who_role != "admin":
            from . import users as U
            if U.owner_of(old["project"]) != who:
                raise EphemeralError(409, f"临时主机标识 {hid} 不可用，请换一个标识")
        if old.get("state") == "online":
            raise EphemeralError(409, f"临时主机 {hid} 正归属项目 {old['project']} 在线使用，不能重名上报")
        old = None

    # 单项目活跃临时主机配额（5 台）
    active_same = [r for r in recs if r.get("project") == pid and r.get("state") == "online" and r["host_id"].lower() != hid.lower()]
    if not closing and len(active_same) >= MAX_ACTIVE_PER_PROJECT:
        raise EphemeralError(429, f"项目 {pid} 活跃临时主机已达上限 {MAX_ACTIVE_PER_PROJECT} 台，请等待旧实例退出或离线后再接入")

    same_inst = bool(old and old.get("instance_id") == iid)
    return recs, raw_old, old, same_inst


def _retire_push_predecessor(hid: str, old: dict | None, same_inst: bool, raw_old: dict | None, t: float) -> None:
    if not same_inst and raw_old is not None:
        end_old = float(raw_old.get("down_at") or t) if raw_old.get("state") == "online" else float(raw_old.get("down_at") or raw_old.get("last_seen") or t)
        _record_colab_ended_unlocked(raw_old, end_old)
    if old and not same_inst:
        old_running = [j for j in old.get("jobs") or [] if j.get("status") == "running"]
        if old_running:
            finalized = [dict(j, status="failed", end_ts=round(t, 3), rc=-1,
                              fail_reason="同名临时主机已被新实例接替") for j in old_running]
            _record_usage(old, finalized, t, replace=True)
    if not same_inst and _is_agent_rec(raw_old):
        from . import agent as AG
        AG.revoke_token(hid)
        AG.clear_host(hid)


def push(body: dict, *, who: str | None = None, who_role: str = "admin", viewer=None, t: float | None = None) -> tuple[dict, bool]:
    """处理 POST /api/ephemeral/push 心跳上报。返回 (响应体含 project 键, 是否触发立即刷新)。"""
    LS.need("上报临时主机状态")
    t = time.time() if t is None else float(t)
    pid, hid, iid = _push_ids(body, who_role)
    report = _PushReport(body, hid, t)
    closing = report.closing
    with _locked():
        recs, raw_old, old, same_inst = _push_instance_unlocked(hid, pid, iid, who, who_role, t, closing, viewer=viewer)
        # 已优雅 closing=True 关闭的同一实例：忽略乱序迟到的非 closing 心跳，防止把已结束任务翻活
        if same_inst and cast(dict, old).get("closing") and not closing:
            return {
                "ok": True,
                "server_t": round(t, 3),
                "host_id": hid,
                "next_s": NEXT_HEARTBEAT_S,
                "warnings": [],
                "project": pid,
            }, False

        state_changed = report._check_transition(body, old, same_inst, t)
        # 同名 host_id 换新 instance_id：先结转旧实例残留 running 任务为 failed；若原为临时 Agent 记录则同时吊销旧令牌并清通道（#739）
        wake = old is None or not same_inst or closing or state_changed
        _retire_push_predecessor(hid, old, same_inst, raw_old, t)
        wake, settled_to_drop = report._recover(hid, pid, iid, old, same_inst, t, wake)
        rec = report._record(hid, pid, iid, who, old, same_inst, t)
        down_at, released, lost_jobs = rec["down_at"], rec["released"], rec["lost_jobs"]
        release_reason, jobs = rec["release_reason"], rec["jobs"]
        state, want_stop = rec["state"], rec["want_stop"]
        save_json(_file(hid), rec)
        stop_confirm: tuple[str, str | None, float] | None = None
        if closing and down_at is not None:
            _record_colab_ended_unlocked(rec, float(down_at))
            if _is_release_confirmed(rec):
                stop_confirm = (hid, iid, float(down_at))
            if old is not None and old.get("state") == "online" and same_inst and released and not lost_jobs:
                close_tail = f"：{release_reason}" if release_reason and release_reason != "已正常释放" else ""
                log_events([{
                    "kind": "ephemeral_closed", "host": hid, "project": pid,
                    "ephemeral": True, "instance_id": iid,
                    "msg": f"临时主机 {report.label}（{iid}）已释放关机{close_tail}",
                }], float(down_at))
        # merge_jobs 保留的历史终态（本轮没上报、状态也没变）已在 usage 表里：不再每轮整批交给 _keep_usage 开写事务（#578 适配 #625）
        _record_usage(rec, [j for j in jobs if j["id"] in report.incoming_ids or (report.prev_jobs.get(j["id"]) or {}).get("status") != j["status"]],
                      t, replace=bool(settled_to_drop), extra_replace=settled_to_drop or None)

        dups = _dup_running_unlocked([r for r in recs if r["host_id"].lower() != hid.lower()], pid, iid, jobs) if state == "online" else []
        warnings = [f"duplicate_job:{jid}" for jid in dups]

    if stop_confirm is not None:
        from . import colabpool as CLP
        CLP.confirm_instance_stopped(stop_confirm[0], stop_confirm[1], t=stop_confirm[2])

    resp: dict = {
        "ok": True,
        "server_t": round(t, 3),
        "host_id": hid,
        "next_s": NEXT_HEARTBEAT_S,
        "warnings": warnings,
        "project": pid,
    }
    if want_stop and state == "online":
        resp["action"] = "stop"
    return resp, wake


def ttl_end(started_at: float | None, *, max_hours: float = MAX_RUN_HOURS) -> float | None:
    """在线临时主机 24h 参考释放时刻（唯一实现，#561）：started_at + max_hours * 3600。"""
    if started_at is None or isinstance(started_at, bool) or isinstance(max_hours, bool):
        return None
    try:
        s = float(started_at)
        mh = float(max_hours)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(s) and math.isfinite(mh)) or s <= 0.0 or mh < 0.0:
        return None
    return round(s + mh * 3600.0, 3)


def _job_eta(j: dict, prog_map: dict, pid: str, t: float, *, phase: str | None = None) -> tuple[float, dict]:
    """为总览时间线计算临时主机上运行中任务的预计结束时刻；非 running 阶段（#576）不推演结束，占用条只画到现在。"""
    s0 = float(j.get("start_ts") or t)
    if not is_running_phase(phase):
        return max(t, s0), {}
    pj = prog_map.get((pid, j["id"]))
    if pj and pj.get("eta_ts"):
        return float(pj["eta_ts"]), {}
    est = j.get("est_min")
    if est is not None and est > 0:
        el = max(0.0, t - s0)
        return (s0 + est * 60.0, {}) if est * 60.0 >= el else (t + overrun_left(el), {"est_overrun": True})
    return max(t + 600.0, s0 + 600.0), {"est_end": True}


def _done_rows(rec: Mapping[str, Any], proj_ids: set[str]) -> list[dict]:
    """一条临时主机记录里跑完（done/failed）的任务，做成工作台「最近跑完」的行（在线主机条目与结束记录共用，最多 60 条）。"""
    hid, pid = rec["host_id"], rec["project"]
    _, i2u, _ = _gpu_idx_map(rec)
    root = _root_for(hid)
    out: list[dict] = []
    for j in rec.get("jobs") or []:
        if j["status"] not in ("done", "failed"):
            continue
        s0 = j.get("start_ts") or j.get("end_ts") or rec["last_seen"]
        e1 = j.get("end_ts") or rec["last_seen"]
        out.append({
            **({"attempt_id": j["attempt_id"]} if DB.row_attempt_id(j) else {}),
            "min": round(max(0.0, e1 - s0) / 60.0, 1), "kind": "ephemeral",
            "root": j.get("root") or root, "queue": j.get("queue") or EPHEMERAL_QUEUE, "project": pid, "name": j["id"],
            "rc": "0" if j["status"] == "done" else str(j["rc"] if j.get("rc") is not None else 1),
            "gpus": [i2u.get(gi) or f"ephemeral-{hid}-gpu-{gi}" for gi in j.get("gpus") or []],
            "link": pid if pid in proj_ids else None,
            "t0": round(s0), "t1": round(e1),
            "artifact_dir": j.get("artifact_dir"),
        })
    return out[-60:]


def _attach_colab_pool(entry: CP.HostEntry | dict[str, Any], rec: Mapping[str, Any]) -> None:
    if rec.get("colab_pool"):
        entry["colab_pool"] = str(rec["colab_pool"])
    elif rec.get("personal_pool") and _is_colab_rec(rec):
        entry["personal_pool"] = str(rec["personal_pool"])


def _release_in_grace(rec: Mapping[str, Any], now: float) -> bool:
    from .colab_pool.guard import release_in_grace
    from .colab_pool.model import _json_loads_dict, managed_unconfirmed_cards

    pid, down = rec.get("colab_pool"), rec.get("down_at")
    if rec.get("state") != "releasing" or not pid or not rec.get("managed_release") or down is None:
        return False
    with DB.colab_read_conn() as conn:
        row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (pid,)).fetchone() if conn else None
    grab = _json_loads_dict(row[0]).get("grab", {}) if row else {}
    for card in managed_unconfirmed_cards(grab, pool_id=pid):
        if card.get("host_id") == rec["host_id"] and card.get("instance_id") == rec["instance_id"]:
            return release_in_grace(dict(card, releasing_since=min(down, card.get("releasing_since", down))), now=now)
    return False


def _ended_entry(rec: Mapping[str, Any], proj_ids: set[str], t: float | None = None) -> CP.HostEntry:
    """已结束（已释放或心跳超时离线）的临时实例在工作台上的记录（#677）：关掉的实例开不回来，不再作为主机条目，
    只留规格、项目、结束原因、中断的任务与跑完的任务；进快照 ephemeral_ended，不进 hosts / occ / 可见主机集合。"""
    from . import caps as CP

    released = bool(rec.get("released"))
    # 字段名与项目快照的临时主机条目（collect 的 ephemeral 分支）一致，页面的 hostState / ephemeralUptime / ephemeralSpec 直接复用
    entry: CP.HostEntry = {
        "id": rec["host_id"], "label": rec.get("label") or rec["host_id"], "project": rec["project"], "ephemeral": True,
        "spec": rec_spec(rec), "accel": rec.get("accel"), "instance_id": rec.get("instance_id"),
        "started_at": rec.get("started_at") or rec.get("first_seen"),
        "down_at": rec.get("down_at") or rec.get("last_seen"),
        "released": released,
        "releasing": rec.get("state") == "releasing",
        "release_reason": rec.get("release_reason") if released else None,
        "error": None if released else (rec.get("down_reason") or "临时主机已离线"),
        "lost_jobs": [] if released else list(rec.get("lost_jobs") or []),
        "cu_rate": rec.get("cu_rate"),
        "done": _done_rows(rec, proj_ids),
    }
    if _is_agent_rec(rec):
        entry.update({"transport": "agent", "mode": "agent"})
    if _release_in_grace(rec, time.time() if t is None else t):
        entry["error"] = "正在释卡"
    _attach_colab_pool(entry, rec)
    CP.attach_caps(entry)
    return entry


def _single_job_use(
    j: dict,
    *,
    gpus: list[dict],
    cpu_used: float | None,
    mem: dict | None,
    t: float,
    shared_host: bool = False,
    shared_gpu: bool = False,
) -> dict:
    """推模式单任务在跑时的资源用量（#740：收薄后推模式仅单任务直报；shared_* 为 2026-12-20 可删的旧并行记录只读保护）。"""
    jg = set(j.get("gpus") or [])
    vram_now = sum(g["mem_used"] for g in gpus if g["index"] in jg) if jg else 0.0
    vram_pk = max(float(j["vram_peak"]), vram_now) if j.get("vram_peak") is not None else vram_now
    ram_now = mem["used_gb"] if mem else None
    ram_pk = (max(float(j["ram_peak"]), ram_now) if (j.get("ram_peak") is not None and ram_now is not None)
              else (float(j["ram_peak"]) if j.get("ram_peak") is not None else ram_now))
    return {
        "t": t, "nproc": None,
        "util_mean": None if shared_gpu else j.get("util_mean"),
        "cores": None if shared_host else cpu_used,
        "ram": None if shared_host else ram_now,
        "ram_peak": None if shared_host else (round(ram_pk, 2) if ram_pk is not None else None),
        "vram": None if shared_gpu else (vram_now if jg else 0.0),
        "vram_peak": None if shared_gpu else (round(vram_pk, 1) if jg else 0.0),
    }


def _push_info(rec: dict, gpus: list, started_at: float | None) -> dict:
    """推模式与临时 Agent 首份状态到达前共用的资源视图。"""
    mem = rec.get("mem")
    cpu_pct = rec.get("cpu_pct")
    nproc = rec.get("cpu_count")
    cpu_used = round(cpu_pct / 100.0 * (nproc or 1), 2) if cpu_pct is not None else None
    return {
        "gpus": [{
            "i": g["index"], "uuid": g["uuid"], "name": g["name"],
            "total": g["mem_total"], "used": g["mem_used"],
            "free": max(0.0, g["mem_total"] - g["mem_used"]), "util": g["util"],
        } for g in gpus],
        "nproc": nproc,
        "mem": {"used": mem["used_gb"], "limit": mem["limit_gb"], "anon": mem["used_gb"], "src": "ephemeral"} if mem else None,
        "cpu_quota": float(nproc) if nproc else None,
        "cpu_used": cpu_used,
        "started": started_at,
        "press": {"thr": None, "psi": None, "nfs": None, "disk": None},
    }


def _push_status(rec: dict, hid: str, pid: str, started_at: float | None, eff_phase: str | None,
                 gpus: list, prog: dict, proj_ids: set[str], t: float) -> dict:
    """构造推模式主机的精简状态与任务推演。"""
    _, i2u, _ = _gpu_idx_map(rec)
    info = _push_info(rec, gpus, started_at)
    root = _root_for(hid)
    running_rows = []
    plan_jobs = []
    prep = False
    clean_jobs = _strip_legacy_queued(rec.get("jobs"))
    for j in clean_jobs:
        if j["status"] == "running":
            jph = job_phase(j, eff_phase)
            prep = prep or not is_running_phase(jph)
            eta_ts, marks = _job_eta(j, prog, pid, t, phase=jph)
            pj = prog.get((pid, j["id"]))
            g_uuids = [i2u.get(gi) or f"ephemeral-{hid}-gpu-{gi}" for gi in j.get("gpus") or []]
            sh_host, sh_gpu = _legacy_shared_flags(j, clean_jobs, rec["last_seen"])
            use = _single_job_use(
                j, gpus=gpus, cpu_used=info["cpu_used"], mem=rec.get("mem"), t=rec["last_seen"],
                shared_host=sh_host, shared_gpu=sh_gpu,
            )
            running_rows.append({
                **({"attempt_id": j["attempt_id"]} if DB.row_attempt_id(j) else {}),
                "kind": "ephemeral", "root": root, "queue": EPHEMERAL_QUEUE, "project": pid,
                "name": j["id"], "pid": 0, "gpus": g_uuids, "tag": None, "hold": False,
                "stop": None, "cmd": None, "est": None, "acct": None, "log": None,
                "tail": [j["last_line"]] if j.get("last_line") else [],
                "est_min": j.get("est_min"), "excl": None, "wait": 0.0,
                "link": pid if pid in proj_ids else None,
                "t0": j.get("start_ts") or rec["last_seen"],
                "artifact_dir": j.get("artifact_dir"),
                "phase": jph,
                "use": use,
                **({"prog": {k: v for k, v in pj.items() if k != "id"}} if pj else {}),
            })
            plan_jobs.append({
                **({"attempt_id": j["attempt_id"]} if DB.row_attempt_id(j) else {}),
                "name": j["id"], "t0": round(j.get("start_ts") or rec["last_seen"]),
                "t1": round(eta_ts), **marks, "gpus": list(j.get("gpus") or []), "run": True,
            })
    st = {
        "t": rec["last_seen"], "pid": 0, "host": hid, "ephemeral": True,
        "info": info, "gpu_procs": [], "overrides": [], "waiting": [], "external": [],
        "running": running_rows,
        "queues": [{"root": root, "jobs": EPHEMERAL_QUEUE, "project": pid, "empty": (not running_rows), "ephemeral": True}],
        "plan": {"t": rec["last_seen"], "lanes": [{"root": root, "queue": EPHEMERAL_QUEUE, "project": pid, "kind": "ephemeral",
                                                   "stuck": None, "stuck_dep": None, "jobs": plan_jobs,
                                                   "prep": prep}]} if plan_jobs else {"t": rec["last_seen"], "lanes": []},
        "gpu_busy": {
            g["uuid"]: {"now": g["util"], "m10": g.get("m10"), "h1": g.get("h1"), "cov": int(g.get("cov") or 0)}
            for g in gpus if g.get("util") is not None
        },
        "share": None, "disk": None, "storage": None, "keepalive": None, "kafight": None, "watchdogs": None, "throttle": None,
    }
    return st


def _append_agent_regs(out_regs: list[dict], hid: str, pid: str, h_cfg: Mapping[str, Any],
                       entry: Mapping[str, Any], raw_ag: dict | None) -> None:
    q_rows: list[dict] = []
    st_cur = entry.get("status") or {}
    for q in st_cur.get("queues") or []:
        if isinstance(q, dict) and q.get("root") and q.get("jobs"):
            q_rows.append({
                "root": q["root"],
                "jobs": q["jobs"],
                "project": q.get("project") or pid,
                "stop": q.get("stop"),
                "gpus": q.get("gpus"),
                "empty": bool(q.get("empty")),
                "paused": q.get("paused"),
                "sleeping": bool(q.get("sleeping")),
            })
    if not q_rows and isinstance(raw_ag, dict):
        for q in raw_ag.get("regs") or []:
            if isinstance(q, dict) and q.get("root") and q.get("jobs"):
                q_rows.append({
                    "root": q["root"],
                    "jobs": q["jobs"],
                    "project": q.get("project") or pid,
                    "stop": q.get("stop"),
                    "gpus": q.get("gpus"),
                })
    if q_rows:
        out_regs.append({
            "host": hid,
            "home": h_cfg["worker_home"],
            "standalone": True,
            "ephemeral": True,
            "queues": q_rows,
        })


def _overview_cu_rates(records: list[dict], t: float) -> dict[str, float | None]:
    """仅给在线卡片补单价，每池查一次账本，估价不写回实例与用量。"""
    from .colab_pool.billing import _pool_observed_cu_rates_in_conn, _resolve_running_cu_rate
    missing = [r for r in records if r["state"] == "online" and not _valid_cu_rate(r.get("cu_rate")) and rec_accel(r)]
    if not missing:
        return {}
    specs = spec_cu_rates(t)
    pools: dict[str, dict[str, float]] = {}
    rates: dict[str, float | None] = {}
    with DB.colab_read_conn() as conn:
        for rec in missing:
            pool = rec.get("colab_pool") or rec.get("personal_pool") or ""
            if pool and pool not in pools:
                pools[pool] = _pool_observed_cu_rates_in_conn(conn, pool)
            rates[rec["host_id"]] = _resolve_running_cu_rate(ep_rec=rec, pool_obs_rates=pools.get(pool), spec_rates=specs)[0]
    return rates


def overview_hosts(
    projects: list[dict],
    prog: dict,
    colors: dict,
    t: float,
    *,
    put_fn: Callable[[dict], dict] | None = None,
    out_regs: list[dict] | None = None,
) -> tuple[list[dict], list[dict]]:
    """为 overview.collect 构造临时主机：返回 (在线实例的主机条目, 刚结束实例的记录)。
    - 推模式（mode != 'agent'）：构造同构精简 status、plan.lanes、series；
    - 临时 Agent 模式（mode == 'agent'，#690 C4 / #739）：直接复用 AG.fetch_overview、overview._host_entry 与 _annotate，
      输出真实统一 worker 状态，并可选将登记表并入 out_regs 供 queuectl / collect.lanes_cfg 发现。
    已结束的只在 OVERVIEW_HIDE_S（已释放）/ OVERVIEW_LOST_HIDE_S（中断了任务）内留一条 _ended_entry 记录，不再作为主机（#677）。"""
    from . import agent as AG
    from . import caps as CP
    from . import overview as O

    proj_ids = {p["id"] for p in projects}
    active_ids = [p["id"] for p in projects if p.get("id")]
    out: list[dict] = []
    ended: list[dict] = []
    sd = state_dir()
    records = tick(t)
    rates = _overview_cu_rates(records, t)
    for rec in records:
        hid, pid = rec["host_id"], rec["project"]
        if rec["state"] != "online":
            down_t = float(rec.get("down_at") or rec.get("last_seen") or 0)
            limit = OVERVIEW_LOST_HIDE_S if rec.get("lost_jobs") else OVERVIEW_HIDE_S
            if rec["state"] == "releasing" or t - down_t < limit:
                pick_color(colors, pid, active=O._active_color_list(colors, active_ids, exclude=pid))
                ended.append(dict(_ended_entry(rec, proj_ids, t)))
            continue
        pick_color(colors, pid, active=O._active_color_list(colors, active_ids, exclude=pid))
        started_at = rec.get("started_at") or rec.get("first_seen")
        eff_phase = effective_phase(rec.get("phase"), online=True, grace_until=rec.get("grace_until"))
        want_stop = bool(rec.get("want_stop"))

        if _is_agent_rec(rec):
            h_cfg: dict[str, Any] = dict(_agent_host_cfg(rec))
            put_map = put_fn(h_cfg) if put_fn is not None else None
            raw_ag, err_ag = AG.fetch_overview(h_cfg, put=put_map, t=t)
            entry = O._host_entry(h_cfg, raw_ag, err_ag, False, None, sd, t)
            O._annotate(entry, h_cfg, projects, prog, colors, t)
            # 只补展示资源，不把启动中的 worker 判为在线，也不生成虚拟任务。
            if entry.get("status") is None and rec.get("gpus") and not entry.get("stopped") and entry.get("worker_alive") is not False:
                entry["status"] = {"info": _push_info(rec, rec["gpus"], started_at)}
            entry.update({
                "ephemeral": True,
                "transport": "agent",
                "mode": "agent",
                "project": pid,
                "instance_id": rec["instance_id"],
                "started_at": started_at,
                "ttl_end": ttl_end(started_at),
                "accel": rec.get("accel"),
                "spec": rec_spec(rec),
                "cu_rate": rates.get(hid, rec.get("cu_rate")),
                "released": False,
                "releasing": False,
                "release_reason": None,
                "grace_until": rec.get("grace_until"),
                "phase": eff_phase,
                "handover_until": rec.get("handover_until"),
                "want_stop": want_stop,
                "stop_by": rec.get("stop_by") if want_stop else None,
                "stop_at": rec.get("stop_at") if want_stop else None,
                "storage": rec.get("storage") or [],
                "drive_sync": rec.get("drive_sync"),
                "home": h_cfg["worker_home"],
                "health": {"state": "ok", "fails": 0, "since": None, "why": None},
            })
            _attach_colab_pool(entry, rec)
            CP.attach_caps(entry, h_cfg)
            if out_regs is not None:
                _append_agent_regs(out_regs, hid, pid, h_cfg, entry, raw_ag)
            out.append(dict(entry))
            continue

        gpus = rec.get("gpus") or []
        st = _push_status(rec, hid, pid, started_at, eff_phase, gpus, prog, proj_ids, t)
        entry = {
            "id": hid, "label": rec.get("label") or hid, "ephemeral": True,
            "project": pid, "instance_id": rec["instance_id"],
            "started_at": started_at, "ttl_end": ttl_end(started_at),
            "accel": rec.get("accel"), "spec": rec_spec(rec), "cu_rate": rates.get(hid, rec.get("cu_rate")),
            "released": False, "releasing": False, "release_reason": None,
            "grace_until": rec.get("grace_until"),
            "phase": eff_phase,
            "want_stop": want_stop,
            "stop_by": rec.get("stop_by") if want_stop else None,
            "stop_at": rec.get("stop_at") if want_stop else None,
            "error": None,
            "status_error": None, "status": st, "log": [], "done": _done_rows(rec, proj_ids),
            "lan_off": False, "auto": False, "platform": None, "borrow": None,
            "clock": round(t), "stopped": None, "age": round(max(0.0, t - rec["last_seen"]), 1),
            "worker_up": True,
            "storage": rec.get("storage") or [],
            "health": {"state": "ok", "fails": 0, "since": None, "why": None},
        }
        _attach_colab_pool(entry, rec)
        CP.attach_caps(entry)
        rows = O._series(entry, st, t, sharded=False)
        entry["series"] = O._thin(rows)
        if gpus:
            entry["busy"] = O.gpu_busy(st, rows)
        out.append(entry)
    return out, ended


def project_hosts(pid: str, t: float | None = None, hide_s: float = 24 * 3600) -> list[dict]:
    """返回项目 pid 应注入采集的临时主机记录（在线的，或离线未超过 hide_s 的）。"""
    t = time.time() if t is None else float(t)
    out: list[dict] = []
    for rec in tick(t):
        if rec.get("project") != pid:
            continue
        if rec["state"] == "online":
            out.append(rec)
        else:
            down_t = float(rec.get("down_at") or rec.get("last_seen") or 0)
            if rec["state"] == "releasing" or t - down_t <= hide_s:
                out.append(rec)
    return out


def as_probe(hid: str, t: float | None = None) -> tuple[dict | None, str | None]:
    """将临时主机状态转换为与 probe.py 同构的原始探针字典，供 collect.build 复用。"""
    t = time.time() if t is None else float(t)
    recs = tick(t)
    rec = next((r for r in recs if r["host_id"] == hid), None)
    if rec is None:
        return None, "临时主机状态已清理"
    online = rec["state"] == "online"
    released = (not online) and bool(rec.get("released"))
    release_reason = rec.get("release_reason") if released else None
    mem = rec.get("mem")
    cgroup = {}
    if mem:
        used_b = int(mem["used_gb"] * GIB)
        lim_b = int(mem["limit_gb"] * GIB)
        cgroup = {"mem_rss": used_b, "mem_used": used_b, "mem_limit": lim_b}
    storage = rec.get("storage") or []
    mounts = {
        s["path"]: {
            "total": int(s["total_gb"] * GIB),
            "avail": int(s["avail_gb"] * GIB),
            "used": int(max(0.0, s["total_gb"] - s["avail_gb"]) * GIB),
        } for s in storage
    }
    started_at = rec.get("started_at") or rec.get("first_seen")
    eff_phase = effective_phase(rec.get("phase"), online=online, grace_until=rec.get("grace_until") if online else None)
    clean_jobs = _strip_legacy_queued(rec.get("jobs"))
    probe = {
        "t": rec["last_seen"],
        "project": rec.get("project"),
        "ephemeral": True,
        **({"colab_pool": str(rec["colab_pool"])} if rec.get("colab_pool") else {}),
        "online": online,
        "releasing": rec["state"] == "releasing",
        "released": released,
        "release_reason": release_reason,
        "grace_until": rec.get("grace_until") if online else None,
        "phase": eff_phase,
        "handover_until": rec.get("handover_until") if (online and _is_agent_rec(rec)) else None,
        "want_stop": bool(online and rec.get("want_stop")),
        "running_n": sum(1 for j in clean_jobs if j.get("status") == "running") if online else 0,
        "age": round(max(0.0, t - rec["last_seen"]), 1),
        "instance_id": rec["instance_id"],
        "started_at": started_at,
        "ttl_end": ttl_end(started_at) if online else None,
        "accel": rec.get("accel"),
        "spec": rec_spec(rec),
        "cu_rate": rec.get("cu_rate"),
        "down_at": rec.get("down_at"),
        "down_reason": None if released else rec.get("down_reason"),
        "lost_jobs": [] if released else (rec.get("lost_jobs") or []),
        "gpu": rec.get("gpus") or [],
        "gpu_procs": [],
        "cgroup": cgroup,
        "cpu_pct": rec.get("cpu_pct"),
        "cpu_count": rec.get("cpu_count"),
        "storage": storage,
        "mounts": mounts,
        "checks": [],
        "queues": {
            f"ephemeral:{hid}": {
                "ephemeral": True,
                "online": online,
                "released": released,
                "phase": eff_phase,
                "par": 1,
                "instance_id": rec["instance_id"],
                "activity": rec["last_seen"],
                "jobs": clean_jobs,
            }
        },
    }
    if _release_in_grace(rec, t):
        probe.update(release_in_grace=True, down_reason="正在释卡")
        return probe, "正在释卡"
    return probe, (None if (online or released) else (rec.get("down_reason") or "临时主机已离线"))


def is_ephemeral(hid: str) -> bool:
    """判断 host_id 是否为已落盘的临时主机。"""
    return bool(hid and HOST_ID_RE.fullmatch(hid) and _file(hid).is_file())


def online_for_project(pid: str, t: float | None = None) -> list[dict]:
    """返回项目 pid 当前在线的临时主机（归档前核对用）。"""
    t = time.time() if t is None else float(t)
    return [r for r in tick(t) if r.get("project") == pid and r.get("state") == "online"]


def running_for_project(pid: str, t: float | None = None) -> list[dict]:
    """返回项目 pid 当前在线且有 running 任务的临时主机（永久删除前 check_project_idle 核对用）。"""
    return [r for r in online_for_project(pid, t) if any(j.get("status") == "running" for j in r.get("jobs") or [])]


def is_cleanable_rec(rec: Mapping[str, Any]) -> bool:
    """临时主机记录是否允许普通/自动/项目删除清理的唯一判定：在线与释卡待确认（releasing）期间均保留可追踪记录。"""
    return rec.get("state") not in ("online", "releasing")


def remove_project(pid: str) -> None:
    """项目永久删除时清理该项目的可清理临时主机状态文件（保留未确认释放的 releasing 记录，不动 usage 历史）。"""
    with _locked():
        for rec in _load_all_unlocked():
            if rec.get("project") == pid and is_cleanable_rec(rec):
                end_t = float(rec.get("down_at") or rec.get("last_seen") or 0)
                if end_t > 0:
                    _record_colab_ended_unlocked(rec, end_t)
                _unlink_ephemeral_state(rec["host_id"])


def _blank_colab() -> dict:
    return {
        "balance": None,
        "rate": None,
        "active": None,
        "updated": None,
        "expire_at": None,
        "subscription": None,
        "last_ended_at": None,
        "active_at": None,
        "over_since": None,
        "over_project": None,
        "drive": None,
        "ledger": None,
    }


def _has_colab_data(d: dict) -> bool:
    """判断个人 Colab 摘要字典是否包含有效已同步数据、到期日或 Google Drive 额度。"""
    dr = d.get("drive")
    has_drive = isinstance(dr, dict) and any(dr.get(k) is not None for k in DRIVE_KEYS)
    return (
        d.get("balance") is not None
        or d.get("rate") is not None
        or (d.get("active") is not None and d["active"] > 0)
        or d.get("updated") is not None
        or bool(d.get("expire_at"))
        or bool(d.get("subscription"))
        or has_drive
    )


def _is_colab_rec(rec: Mapping[str, Any]) -> bool:
    """判断临时主机记录是否为 Colab 实例（供服务端个人 Colab 视图归集）。"""
    hid = str(rec.get("host_id") or rec.get("id") or "")     # 项目快照的主机条目用 id
    label = str(rec.get("label") or "")
    return hid.lower().startswith("colab") or "colab" in label.lower() or bool(rec.get("accel"))


DRIVE_KEYS = ("total_gb", "used_gb", "trash_gb", "free_gb")


def _norm_drive_scan(raw: object, *, max_at: float | None = None) -> dict | None:
    """校验脱敏后的 Google Drive 占用分布汇总（唯一实现，#712）：严格白名单，绝不接收非白名单目录或私有文件名。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EphemeralError(400, "drive.scan 须为对象或 null")
    scope = raw.get("scope")
    if not isinstance(scope, str) or scope not in DRIVE_SCAN_SCOPES:
        raise EphemeralError(400, "drive.scan.scope 只接受 full 或 labmon_only")
    sat = _num(raw.get("at"), "drive.scan.at", lo=0.0, allow_none=False)
    if max_at is not None and sat > max_at:
        sat = max_at
    raw_proj = raw.get("projects")
    if raw_proj is None:
        raw_proj = {}
    if not isinstance(raw_proj, dict):
        raise EphemeralError(400, "drive.scan.projects 须为对象")
    if len(raw_proj) > DRIVE_PROJECTS_MAX:
        raise EphemeralError(400, f"drive.scan.projects 最多 {DRIVE_PROJECTS_MAX} 项")
    projects: dict[str, float] = {}
    for k, v in raw_proj.items():
        if not isinstance(k, str) or not HOST_ID_RE.fullmatch(k):
            raise EphemeralError(400, f"drive.scan.projects 项目名不合法：{k!r}")
        nv = _num(v, f"drive.scan.projects.{k}", lo=0.0, hi=1e9, allow_none=False)
        projects[k] = round(nv, 3)
    raw_shared = raw.get("shared")
    if raw_shared is None:
        raw_shared = {}
    if not isinstance(raw_shared, dict):
        raise EphemeralError(400, "drive.scan.shared 须为对象")
    for k in raw_shared:
        if not isinstance(k, str) or k not in DRIVE_SHARED_SET:
            raise EphemeralError(400, f"drive.scan.shared 仅支持白名单目录，不接受：{k!r}")
    shared: dict[str, float] = {}
    for k in DRIVE_SHARED_DIRS:
        if k in raw_shared and raw_shared[k] is not None:
            nv = _num(raw_shared[k], f"drive.scan.shared.{k}", lo=0.0, hi=1e9, allow_none=False)
            shared[k] = round(nv, 3)
        else:
            shared[k] = 0.0
    other_gb = _num(raw.get("other_drive_gb"), "drive.scan.other_drive_gb", lo=0.0, hi=1e9)
    trashed_gb = _num(raw.get("trashed_gb"), "drive.scan.trashed_gb", lo=0.0, hi=1e9)
    res: dict[str, Any] = {
        "at": round(sat, 3),
        "scope": scope,
        "projects": projects,
        "shared": shared,
        "other_drive_gb": round(other_gb, 3) if other_gb is not None else None,
        "trashed_gb": round(trashed_gb, 3) if trashed_gb is not None else None,
    }
    from . import colab_drive as CD
    CD.normalize_dirs(raw, res)
    for key in ("projects_bytes", "shared_bytes"):
        if type(raw.get(key)) is int and 0 <= raw[key] < 2**63:
            res[key] = raw[key]
    if raw.get("pool_summary") is not None:
        try:
            ps = CD.normalize_pool_drive_summary(raw["pool_summary"])
        except ValueError as exc:
            raise EphemeralError(400, str(exc)) from None
        if ps is not None:
            res["pool_summary"] = ps
    return res


def _norm_drive_history(raw: object) -> list[dict]:
    """宽容校验落盘的 Drive 历史走势点列表（丢弃损坏项，按时刻升序，最多保留 DRIVE_HISTORY_MAX 项，#712）。"""
    if not isinstance(raw, list):
        return []
    pts: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        ts = _fnum(item.get("t"))
        if ts is None or ts <= 0:
            continue
        pt: dict = {"t": round(ts)}
        has_val = False
        for k in ("used_gb", "trash_gb", "free_gb", "total_gb"):
            v = _fnum(item.get(k))
            if v is not None and v >= 0:
                pt[k] = round(v, 2)
                has_val = True
            else:
                pt[k] = None
        if has_val:
            pts.append(pt)
    pts.sort(key=lambda x: x["t"])
    return pts[-DRIVE_HISTORY_MAX:]


def _append_drive_history(prev_hist: list[dict], dr: dict, t: float) -> list[dict]:
    """服务端维护个人 Drive 历史走势点（唯一实现，#712）：保留近 30 天、最多 DRIVE_HISTORY_MAX 点；
    每小时记 1 点，或 used/trash/total 变动 >= DRIVE_HISTORY_DELTA_GB（约 64 MiB）时追加/更新。"""
    cutoff = t - DRIVE_HISTORY_KEEP_S
    hist = [dict(p) for p in prev_hist if p["t"] >= cutoff]
    if dr.get("used_gb") is None and dr.get("total_gb") is None:
        return hist[-DRIVE_HISTORY_MAX:]
    pt = {
        "t": round(t),
        "used_gb": dr.get("used_gb"),
        "trash_gb": dr.get("trash_gb"),
        "free_gb": dr.get("free_gb"),
        "total_gb": dr.get("total_gb"),
    }
    if not hist:
        hist.append(pt)
        return hist
    last = hist[-1]
    dt = pt["t"] - last["t"]
    if dt < 0:
        return hist[-DRIVE_HISTORY_MAX:]
    changed = any(
        abs((pt[k] or 0.0) - (last.get(k) or 0.0)) >= DRIVE_HISTORY_DELTA_GB
        for k in ("used_gb", "trash_gb", "total_gb")
    )
    if dt >= DRIVE_HISTORY_STEP_S or (changed and dt >= DRIVE_HISTORY_MIN_GAP_S):
        hist.append(pt)
    elif changed:
        hist[-1] = pt
    return hist[-DRIVE_HISTORY_MAX:]


def _norm_drive(raw: object, *, at: float | None, prev: dict | None = None, keep_history: bool = False) -> dict | None:
    """个人 Drive 额度与脱敏占用分布（labmon colab sync 经本机纯 Python Drive v3 推来，#700、#712、#1239）：
    {remote, total_gb, used_gb, trash_gb, free_gb, at, scan?, history?}，GiB；null 清掉。
    prev：同远端旧记录，本次未带 scan 时沿用旧 scan；keep_history：读落盘文件时保留已存的 history。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EphemeralError(400, "drive 须为对象或 null")
    out: dict = {"remote": _clean_text(raw.get("remote"), "drive.remote", 64)}
    for k in DRIVE_KEYS:
        v = _num(raw.get(k), f"drive.{k}", lo=0.0, hi=1e9)
        out[k] = round(v, 2) if v is not None else None
    for key in ("total_bytes", "used_bytes", "trash_bytes"):
        if type(raw.get(key)) is int and 0 <= raw[key] < 2**63:
            out[key] = raw[key]
    if all(out[k] is None for k in DRIVE_KEYS):
        return None
    a = _num(at, "drive.at", lo=0.0) if at is not None else None
    out["at"] = round(a, 3) if a is not None else None
    max_at = (a + 60.0) if a is not None else None
    if raw.get("scan") is not None:
        out["scan"] = _norm_drive_scan(raw["scan"], max_at=max_at)
    elif "scan" not in raw and isinstance(prev, dict) and prev.get("remote") == out["remote"] and isinstance(prev.get("scan"), dict):
        try:
            out["scan"] = _norm_drive_scan(prev["scan"])
        except EphemeralError:
            pass
    if keep_history:
        hist = _norm_drive_history(raw.get("history"))
        if hist:
            out["history"] = hist
    return out


def _fnum(v: object) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) else None


def _norm_ledger(raw: object) -> dict | None:
    """落盘的 CU 批次账（_ledger_apply 写的）读回来时校验：{since, bal, at, lots: [{t, cu, pre}]}，坏了当没开始记账。"""
    if not isinstance(raw, dict) or _fnum(raw.get("since")) is None or _fnum(raw.get("bal")) is None or _fnum(raw.get("at")) is None:
        return None
    lots = []
    for x in raw.get("lots") or []:
        if not isinstance(x, dict) or _fnum(x.get("cu")) is None or x["cu"] <= 0:
            continue
        pre = x.get("pre") is True
        lt = None if pre else _fnum(x.get("t"))
        if not pre and lt is None:
            continue
        item = {"t": lt, "cu": float(x["cu"]), "pre": pre}
        gap = _fnum(x.get("gap"))
        if not pre and gap is not None and gap >= 0:
            item["gap"] = round(gap)
        lots.append(item)
    return {"since": float(raw["since"]), "bal": float(raw["bal"]), "at": float(raw["at"]), "lots": lots[:CU_LOTS_MAX]}


def _take_cu(lots: list[dict], amount: float) -> None:
    """从最早的一批起扣 amount CU（先用最早的一批；记账前那批最早）。原地改。"""
    for x in lots:
        if amount <= 0:
            break
        d = min(x["cu"], amount)
        x["cu"] -= d
        amount -= d


def _ledger_apply(led: dict | None, bal: float, rate: float | None, prev_rate: float | None, t: float) -> dict:
    """按这次同步的余额记 CU 批次账（唯一实现，#700；Colab 没有查批次与到期日的接口，只能从余额变化推）：
    - 还没开始记账：现有余额来源不明，记成一批“记账前余额”（pre，到期日用手填的 expire_at），从此刻起记；
    - 两次同步之间余额上升超过 CU_GRANT_TOL：记一批发放，时刻取两次同步的中点，数额 = 升幅 + 这段时间的消耗
      （两端速率取小的乘时长，消耗先从旧批里扣）；同步间隔很长时发放日与数额都是约数；
    - 其余变化（消耗、到期作废、读数误差）按先用最早的一批扣减，最后把各批之和对齐到这次的余额。"""
    if not led:
        return {"since": t, "bal": bal, "at": t, "lots": [{"t": None, "cu": bal, "pre": True}] if bal > 0 else []}
    lots = [dict(x) for x in led["lots"]]
    burn = min(rate or 0.0, prev_rate or 0.0) * max(0.0, t - led["at"]) / 3600
    rise = bal - led["bal"]
    if rise > CU_GRANT_TOL:
        _take_cu(lots, burn)
        lots.append({"t": round((led["at"] + t) / 2), "cu": rise + burn, "pre": False, "gap": round(max(0.0, t - led["at"]))})
    total = sum(x["cu"] for x in lots)
    if total > bal:
        _take_cu(lots, total - bal)
    elif total < bal:
        if lots:
            lots[-1]["cu"] += bal - total
        else:
            lots.append({"t": round(t), "cu": bal, "pre": False})
    lots = [dict(x, cu=round(x["cu"], 2)) for x in lots if x["cu"] >= 0.005]
    while len(lots) > CU_LOTS_MAX:
        a, b = lots[0], lots[1]
        lots[:2] = [dict(a, cu=round(a["cu"] + b["cu"], 2))]
    return {"since": led["since"], "bal": bal, "at": t, "lots": lots}


def _legacy_colab_lots(d: dict, t: float) -> list[dict]:
    """未配置月度订阅（或订阅超额兜底）时的原 CU 批次账视图（#700）。"""
    led = d.get("ledger")
    if led:
        raw = led["lots"]
    else:
        raw = [{"t": None, "cu": d["balance"], "pre": True}] if d.get("balance") else []
    out = []
    for x in raw:
        exp = (_day_end(d["expire_at"]) if d.get("expire_at") else None) if x["pre"] else x["t"] + CU_LOT_TTL_S
        if exp is not None and exp <= t:
            continue
        out.append({"cu": x["cu"], "exp": exp, "exp_date": time.strftime("%Y-%m-%d", time.localtime(exp)) if exp is not None else None,
                    "pre": x["pre"]})
    return out


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    return divmod(total, 12)[0], divmod(total, 12)[1] + 1


def _grant_date(day: datetime.date, grant_day: int, offset: int = 0) -> datetime.date:
    y, m = _shift_month(day.year, day.month, offset)
    return datetime.date(y, m, min(grant_day, calendar.monthrange(y, m)[1]))


def _subscription_mode(sub: dict) -> Any:
    return sub.get("expiry_mode", "monthly")


def apply_monthly_reset(ps: dict, previous: float | None, old_rate: float | None, t0: float, t1: float) -> bool:
    """只在发放日及随后三天识别一次异常下降，按余额样本时间判断，允许延迟同步。"""
    sub = ps.get("subscription")
    if previous is None or not isinstance(sub, dict) or _subscription_mode(sub) != "monthly":
        return False
    balance = ps["balance"]
    quota = sub.get("monthly_cu")
    if not isinstance(quota, (int, float)) or quota <= 0:
        return False
    # 两端取高速率，避免停机后速率归零把正常消耗算成清零。
    burn = max(old_rate or 0, ps.get("rate") or 0) * (t1 - t0) / 3600
    if balance > quota or round(previous - balance, 2) <= max(5, quota * 0.1, 3 * burn):
        return False
    day = datetime.date.fromtimestamp(t1)
    grant, _ = _subscription_cycle(day, sub["grant_day"])
    if (day - grant).days > 3 or grant.isoformat() < (sub.get("start_date") or ""):
        return False
    if ps.get("monthly_reset_date") == grant.isoformat():
        return False
    ps["monthly_reset_date"] = grant.isoformat()
    # 以当期发放日重建余额基准，旧批次不再占用超额兜底。
    grant_t = datetime.datetime.combine(grant, datetime.time.min).timestamp()
    ledger = _ledger_apply(None, balance, None, None, t1)
    for lot in ledger["lots"]:
        lot.update(t=grant_t, pre=False)
    ps["ledger"] = ledger
    return True


def _subscription_cycle(day: datetime.date, grant_day: int) -> tuple[datetime.date, datetime.date]:
    """发放日（含短月对齐日）零点进入新一期。下期仍按原配置日算，避免月末逐月提前。"""
    current = _grant_date(day, grant_day)
    if day < current:
        return _grant_date(day, grant_day, -1), current
    return current, _grant_date(day, grant_day, 1)


def colab_lots(d: dict, t: float) -> list[dict]:
    """个人摘要里的 CU 各批（唯一实现，页面、labmon status、告警与续航共用，#700、#742）：
    按 FIFO 先用顺序返回 [{cu, exp, exp_date, pre, (sub?, grant_date?)}]，已过期的不列。
    - 已配置月度订阅（subscription）且 balance > 0：
      1) 以余额采样时刻还原有效订阅批（不早于 start_date）。默认按月重置仅取当期，90d 模式按发放后 90 天计算。
      2) 短间隔（≤ 2 天）且远离发放日的加量包保留原到期日。按月重置先分配订阅额度，其余按从新到旧分配。
      3) 超额部分沿用 ledger / expire_at 兜底，按查询时刻过滤过期批次。
    - 未配置订阅：沿用既有 ledger / expire_at 批次账逻辑。"""
    sub = d.get("subscription")
    if not isinstance(sub, dict) or not sub.get("grant_day") or (_subscription_mode(sub) != "monthly" and not sub.get("monthly_cu")):
        return _legacy_colab_lots(d, t)
    bal = _fnum(d.get("balance"))
    if bal is None or bal < 0.005:
        return []
    grant_day = int(sub["grant_day"])
    raw_mcu = _fnum(sub.get("monthly_cu"))
    monthly_cu = float(raw_mcu) if (raw_mcu is not None and raw_mcu > 0) else None
    start_s = sub.get("start_date")
    start_d = None
    if isinstance(start_s, str) and start_s:
        try:
            start_d = datetime.date.fromisoformat(start_s)
        except ValueError:
            start_d = None
    monthly = _subscription_mode(sub) == "monthly"
    upd = _fnum(d.get("updated"))
    led = d.get("ledger")
    if monthly:
        # 单独上报速率也会推进 updated，不能给尚未同步的旧余额续期。
        upd = _fnum(d.get("balance_updated")) or (_fnum(led.get("at")) if isinstance(led, dict) else None) or upd
    ref_t = min(upd, t) if (upd is not None and upd > 0) else t
    ref_today = datetime.datetime.fromtimestamp(ref_t).date()
    sources: list[tuple[float, float, dict]] = []
    if monthly:
        periods = [_subscription_cycle(ref_today, grant_day)]
    else:
        # 90 天内最多有四期同时有效。
        grants = (_grant_date(ref_today, grant_day, -back) for back in range(5))
        periods = [(g, g + datetime.timedelta(days=CU_LOT_TTL_DAYS)) for g in grants]
    for gdate, exp_date in periods:
        if gdate > ref_today or (start_d is not None and gdate < start_d):
            continue
        if monthly:
            exp = datetime.datetime.combine(exp_date, datetime.time.min).timestamp()
        else:
            exp = _day_end(exp_date.isoformat())
        if exp is None or exp <= ref_t:
            continue
        g_ts = datetime.datetime(gdate.year, gdate.month, gdate.day).timestamp()
        lot_tpl: dict[str, Any] = {
            "exp": exp,
            "exp_date": exp_date.isoformat(),
            "grant_date": gdate.isoformat(),
            "pre": False,
            "sub": True,
        }
        if monthly:
            lot_tpl["expiry_mode"] = "monthly"
        sources.append((g_ts, bal if (monthly and monthly_cu is None) else float(monthly_cu or 0.0), lot_tpl))
    # 合并 ledger 中短间隔观测到且远离订阅发放日（> 2 天）的明确额外买包批次
    used_topup_ts: set[float] = set()
    if isinstance(led, dict) and isinstance(led.get("lots"), list) and (
        not monthly or (monthly_cu is not None and bal > monthly_cu) or not sources
    ):
        for x in led["lots"]:
            if not isinstance(x, dict) or x.get("pre"):
                continue
            lt = _fnum(x.get("t"))
            cu = _fnum(x.get("cu"))
            gap = _fnum(x.get("gap"))
            if lt is None or cu is None or cu < 0.005 or gap is None or gap > 2 * 86400:
                continue
            exp = lt + CU_LOT_TTL_S
            if exp <= ref_t or lt > ref_t + 60:
                continue
            lot_d = datetime.datetime.fromtimestamp(lt).date()
            if all(abs((lot_d - gd).days) > 2 for gd in _subscription_cycle(lot_d, grant_day)):
                used_topup_ts.add(lt)
                sources.append((lt, cu, {
                    "exp": exp,
                    "exp_date": time.strftime("%Y-%m-%d", time.localtime(exp)),
                    "pre": False,
                }))
    sources.sort(key=lambda item: (monthly and bool(item[2].get("sub")), item[0]), reverse=True)
    rem = round(bal, 2)
    alloc_lots: list[dict] = []
    for _sort_ts, cap, tpl in sources:
        if rem < 0.005:
            break
        take = round(min(rem, cap), 2)
        if take < 0.005:
            continue
        alloc_lots.append(dict(tpl, cu=take))
        rem = round(rem - take, 2)
    alloc_lots.reverse()
    merged = alloc_lots
    if rem >= 0.005:
        # 余额超出有效订阅与已识别买包总额（如早于首期 start_date 或长间隔未同步期间另买加量包）：退回 ledger / expire_at 兜底不丢数额
        extra: list[dict] = []
        need = rem
        for x in _legacy_colab_lots(d, ref_t):
            if need < 0.005:
                break
            if not x["pre"] and x["exp"] is not None and (x["exp"] - CU_LOT_TTL_S) in used_topup_ts:
                continue
            take = round(min(need, float(x["cu"])), 2)
            if take < 0.005:
                continue
            extra.append(dict(x, cu=take))
            need = round(need - take, 2)
        if need >= 0.005:
            exp_s = d.get("expire_at")
            exp = _day_end(exp_s) if exp_s else None
            if exp is not None and exp <= ref_t:
                exp, exp_s = None, None
            extra.append({"cu": need, "exp": exp, "exp_date": exp_s if exp is not None else None, "pre": True})
        merged = extra + alloc_lots
    # 按查询时刻 t 滤掉 ref_t 到 t 之间已到期的批次；无到期日的兜底批置前，其余按到期时刻升序（FIFO）
    live = [x for x in merged if x["exp"] is None or x["exp"] > t]
    return sorted(live, key=lambda x: (0, 0.0) if x["exp"] is None else (1, x["exp"]))


def _norm_date_str(raw: object, field: str) -> str | None:
    """严格校验可选 YYYY-MM-DD 日期字符串（None 或空串返回 None）。"""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise EphemeralError(400, f"{field} 须为 YYYY-MM-DD 日期字符串")
    s = raw.strip()
    if not s:
        return None
    if not DATE_RE.fullmatch(s):
        raise EphemeralError(400, f"{field} 日期格式须为 YYYY-MM-DD")
    try:
        datetime.date.fromisoformat(s)
    except ValueError as e:
        raise EphemeralError(400, f"{field} 不是有效日期：{s}") from e
    return s


def _norm_subscription(raw: object, *, compact: bool = False) -> dict | None:
    """校验订阅。紧凑格式仅在原字段缺失时省略模式，避免部分更新覆盖已有模式；按月重置允许不填 monthly_cu。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EphemeralError(400, "subscription 须为对象或 null")
    mode = _subscription_mode(raw)
    if mode not in ("90d", "monthly"):
        raise EphemeralError(400, "subscription.expiry_mode 须为 90d 或 monthly")
    gd = raw.get("grant_day")
    if isinstance(gd, bool) or not isinstance(gd, int) or gd < 1 or gd > 31:
        raise EphemeralError(400, "subscription.grant_day 须为 1–31 的整数")
    raw_mcu = raw.get("monthly_cu")
    if raw_mcu is None and mode == "monthly":
        mcu = None
    else:
        mcu = _num(raw_mcu, "subscription.monthly_cu", lo=0.0, hi=SUB_MONTHLY_CU_MAX, allow_none=False)
        if mcu is None or mcu <= 0:
            raise EphemeralError(400, "subscription.monthly_cu 须大于 0")
    sd = _norm_date_str(raw.get("start_date"), "subscription.start_date")
    result: dict[str, Any] = {"grant_day": gd, "monthly_cu": round(mcu, 2) if mcu is not None else None, "start_date": sd}
    if not compact or "expiry_mode" in raw:
        result["expiry_mode"] = mode
    return result


def _norm_expire_at(raw: object) -> str | None:
    """规范化用户填写的到期日/刷新日：接受 None、空串、YYYY-MM-DD 或 Unix 时间戳，统一存为 YYYY-MM-DD。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise EphemeralError(400, "expire_at 须为 YYYY-MM-DD 日期字符串或时间戳")
    if isinstance(raw, (int, float)):
        x = float(raw)
        if not math.isfinite(x) or x <= 0 or x >= 4102444800:
            raise EphemeralError(400, "expire_at 时间戳超出有效范围")
        return time.strftime("%Y-%m-%d", time.localtime(x))
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if not DATE_RE.fullmatch(s):
            raise EphemeralError(400, "expire_at 日期格式须为 YYYY-MM-DD")
        try:
            datetime.date.fromisoformat(s)
        except ValueError as e:
            raise EphemeralError(400, f"expire_at 不是有效日期：{s}") from e
        return s
    raise EphemeralError(400, "expire_at 须为 YYYY-MM-DD 日期字符串或时间戳")


def _read_colab_file(user: str) -> dict:
    """从统一 Colab 池 SQLite v5（主节点自动无损迁移旧 ephemeral/users/<user>.json，备机只读回退旧文件）读取账号 Colab 摘要。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user):
        return _blank_colab()
    from . import colabpool as CLP
    raw = CLP.get_provider_state(user)
    if not isinstance(raw, dict) or not raw:
        return _blank_colab()
    base = _blank_colab()
    for k in ("balance", "rate", "updated", "last_ended_at", "active_at", "over_since"):
        v = raw.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
            base[k] = float(v)
    act = raw.get("active")
    if isinstance(act, int) and not isinstance(act, bool) and act >= 0:
        base["active"] = act
    exp = raw.get("expire_at")
    if isinstance(exp, str) and DATE_RE.fullmatch(exp):
        base["expire_at"] = exp
    sub = raw.get("subscription")
    if isinstance(sub, dict):
        try:
            base["subscription"] = _norm_subscription(sub, compact=True)
        except EphemeralError:
            base["subscription"] = None
    op = raw.get("over_project")
    if isinstance(op, str) and PJ.ID_RE.fullmatch(op):
        base["over_project"] = op
    base["ledger"] = _norm_ledger(raw.get("ledger"))
    dr = raw.get("drive")
    try:
        base["drive"] = _norm_drive(dr, at=dr.get("at"), keep_history=True) if isinstance(dr, dict) else None
    except EphemeralError:
        base["drive"] = None
    ds = raw.get("drive_summary")
    if isinstance(ds, dict):
        base["drive_summary"] = ds
    return dict(base)


def _resolve_instance_binding(
    hid: str,
    pid: str,
    iid: str,
    who: str | None,
    *,
    explicit_pool: str | None = None,
    old: dict | None = None,
    materialized_job: Any = None,
) -> dict[str, Any]:
    """服务端统一解析临时实例与 Colab 池/个人池/物化任务的归属绑定（P1-05）：
    - 命中 SQLite 活跃卡槽租约（且 instance_id 一致）时权威绑定 colab_pool + billing_kind='pool' + attempt_id；
    - 显式传入 colab_pool 时绑定该池（billing_kind='pool'）；
    - 手工 launch/attach/relay 默认关联项目主人（或上报人）个人池 personal_pool 并保留 billing_kind='personal'。"""
    from . import colabpool as CLP
    from . import users as U

    out: dict[str, Any] = {}
    lease = CLP.active_lease_for_host(hid)
    if lease is not None:
        l_inst = lease.get("instance_id")
        if not l_inst or str(l_inst) == str(iid):
            out["colab_pool"] = lease["pool_id"]
            out["billing_kind"] = "pool"
            if lease.get("attempt_id"):
                out["attempt_id"] = lease["attempt_id"]
            if lease.get("job_id") is not None:
                out["pool_job_id"] = lease["job_id"]
                if isinstance(materialized_job, str) and materialized_job.strip():
                    out["materialized_job"] = materialized_job.strip()
                elif materialized_job is True:
                    out["materialized_job"] = True
            return out

    eff_pool = explicit_pool or (old.get("colab_pool") if isinstance(old, dict) else None)
    if isinstance(eff_pool, str) and CLP.is_colab_pool_id(eff_pool):
        out["colab_pool"] = CLP.canonical_pool_id(eff_pool)
        out["billing_kind"] = "pool"
        if isinstance(materialized_job, str) and materialized_job.strip():
            out["materialized_job"] = materialized_job.strip()
        elif materialized_job is True or (isinstance(old, dict) and old.get("materialized_job")):
            out["materialized_job"] = old.get("materialized_job") if isinstance(old, dict) and old.get("materialized_job") else True
        return out

    # 手动 Colab 实例默认关联个人池，保留 personal 计费类别且不改变既有 ephemeral 能力画像
    owner = U.owner_of(pid) or who
    if isinstance(owner, str) and USER_ID_RE.fullmatch(owner.strip()):
        out["personal_pool"] = CLP.colab_pool_id(owner.strip())
    out["billing_kind"] = "personal"
    return out


def _record_colab_ended_unlocked(rec: dict, ended_at: float) -> None:
    """在写锁内把已结束/将清理/被替换的临时实例未结算计费区间（及 Colab 实例的 last_ended_at）增量写入归属池（绝不覆盖并发余额/Drive，R3 P2-2）。"""
    if not isinstance(ended_at, (int, float)) or isinstance(ended_at, bool):
        return
    et = round(float(ended_at), 3)
    if not math.isfinite(et) or et <= 0:
        return
    if not LS.primary():
        return
    pid = rec.get("project")
    hid = str(rec.get("host_id") or "")
    if not pid and not rec.get("colab_pool"):
        return
    from . import colabpool as CLP
    from . import users as U
    lease_map = CLP.active_pool_hosts_map()
    cands: list[str] = []
    if hid and hid in lease_map:
        lp_owner = CLP.colab_pool_owner(lease_map[hid]["pool_id"])
        if lp_owner:
            cands.append(lp_owner)
    cp_owner = CLP.colab_pool_owner(rec.get("colab_pool") or rec.get("personal_pool"))
    if cp_owner:
        cands.append(cp_owner)
    owner = U.owner_of(pid) if pid else None
    if owner:
        cands.append(owner)
    pushed_by = rec.get("pushed_by")
    if isinstance(pushed_by, str) and pushed_by:
        cands.append(pushed_by)
    seen: set[str] = set()
    targets: list[str] = []
    for cand in cands:
        acc = U.account(cand)
        if acc is None or acc["name"] in seen:
            continue
        seen.add(acc["name"])
        if _belongs_to_user(rec, acc, lease_map=lease_map):
            targets.append(acc["name"])
    is_colab = _is_colab_rec(rec)
    s0_raw = rec.get("started_at") or rec.get("first_seen")
    s0 = float(s0_raw) if isinstance(s0_raw, (int, float)) and not isinstance(s0_raw, bool) and math.isfinite(float(s0_raw)) else et
    span = {
        "host_id": hid,
        "instance_id": str(rec.get("instance_id") or ""),
        "project": str(pid or "") or None,
        "colab_pool": str(rec.get("colab_pool") or "") or None,
        "billing_kind": str(rec.get("billing_kind") or "") or None,
        "started_at": round(min(s0, et), 3),
        "ended_at": et,
        "cu_rate": rec.get("cu_rate"),
    } if hid else None
    create_pool = bool(is_colab or rec.get("colab_pool") or rec.get("cu_rate") is not None)
    for u in targets:
        if not isinstance(u, str) or not USER_ID_RE.fullmatch(u):
            continue
        CLP.record_ended_instance(
            u,
            span,
            last_ended_at=(et if is_colab else None),
            create_if_missing=create_pool,
            t=et,
        )


def _user_colab_hosts_info(user: str) -> tuple[bool, float | None, int]:
    """无锁扫描缓存中的临时主机记录（单轮预加载租约映射），返回 (是否存在归属该用户的 Colab 实例, 最大结束时刻, 在线数)。"""
    from . import colabpool as CLP
    from . import users as U

    acc = U.account(user)
    if acc is None:
        return False, None, 0
    lease_map = CLP.active_pool_hosts_map()
    has_host = False
    max_ended: float | None = None
    live_n = 0
    for rec in _load_all_cached():
        if _is_colab_rec(rec) and _belongs_to_user(rec, acc, lease_map=lease_map):
            has_host = True
            if rec.get("state") == "online":
                live_n += 1
            else:
                end_t = rec.get("down_at") or rec.get("last_seen")
                if isinstance(end_t, (int, float)) and not isinstance(end_t, bool) and math.isfinite(float(end_t)) and float(end_t) > 0:
                    val = float(end_t)
                    if max_ended is None or val > max_ended:
                        max_ended = val
    return has_host, max_ended, live_n


def _user_used_colab_usage(user: str) -> bool:
    """无锁经 SQLite usage 复合索引检查是否存在归属该用户的 Colab 用量历史（全程无 flock，#511）。"""
    from . import users as U

    acc = U.account(user)
    if acc is None:
        return False
    is_admin = acc.get("role") == "admin"
    me = acc["name"]
    for pid in DB.colab_usage_projects(EPHEMERAL_QUEUE):
        owner = U.owner_of(pid)
        if owner == me or (owner is None and is_admin):
            return True
    return False


def colab_sync_stale(d: dict, live_n: int, t: float) -> dict | None:
    """个人 Colab 同步快照过时判定（唯一实现，#520、#676；页面 common.js colabSyncStale 只读这里算出的 sync_stale 拼文案）：
    只在快照记着非零速率或活跃数时判（已归零的静止快照不标过时）：
    - 条件 A（释机后未同步，reason="ended"）：本人在线 Colab 实例数为 0，且本人 Colab 实例最大结束时刻晚于上次同步；
    - 条件 B（时间兜底，reason="age"）：距上次同步已满 COLAB_SYNC_STALE_S。
    返回 {reason, age_s} 或 None。"""
    upd = d.get("updated")
    if upd is None or upd <= 0:
        return None
    if not ((d.get("rate") or 0) > 0 or (d.get("active") or 0) > 0):
        return None
    age = max(0.0, t - upd)
    if live_n == 0 and (d.get("last_ended_at") or 0) > upd:
        reason = "ended"
    elif age >= COLAB_SYNC_STALE_S:
        reason = "age"
    else:
        return None
    return {"reason": reason, "age_s": round(age)}


def colab_lot_view(d: dict, t: float) -> tuple[list[dict], dict | None, bool]:
    """个人与池视图共用批次、最近到期批次及记账前余额门控。"""
    lots = colab_lots(d, t)
    next_lot = next((x for x in lots if x["exp"] is not None), None)
    return lots, next_lot, any(x["pre"] for x in lots) or (not lots and not d.get("subscription"))


def colab_effective_expire_at(next_lot: Mapping | None, raw_expire_at: str | None, pre_open: bool) -> str | None:
    """优先展示最近批次，仅记账前余额仍有效时沿用手填日期。"""
    if next_lot and next_lot.get("exp_date"):
        return next_lot["exp_date"]
    return raw_expire_at if pre_open else None


def _colab_with_context(user: str, t: float | None = None, *, keep_ledger: bool = False) -> tuple[dict, bool]:
    """get_colab() 与 colab_view() 共用的无锁只读内部实现（#520）：
    合并落盘与现存已结束 Colab 实例的最大结束时间戳，派生只读 last_ended_at（绝不覆写 rate/active），
    并按此刻派生只读 sync_stale（colab_sync_stale，#676）。keep_ledger：留着原始批次账（colab_budget 要按同步时刻推续航），对外的视图不带。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user):
        return dict(_blank_colab(), sync_stale=None), False
    d = _read_colab_file(user)
    has_host, rec_ended, live_n = _user_colab_hosts_info(user)
    stored_end = d.get("last_ended_at")
    if rec_ended is not None:
        d["last_ended_at"] = round(max(stored_end, rec_ended), 3) if stored_end is not None else round(rec_ended, 3)
    t = time.time() if t is None else t
    d["sync_stale"] = colab_sync_stale(d, live_n, t)
    d["lots"], d["next_lot"], d["pre_open"] = colab_lot_view(d, t)
    if not keep_ledger:
        d.pop("ledger", None)
    return d, has_host


def get_colab(user: str) -> dict:
    """读取指定登录用户的个人 Colab 状态（ephemeral/users/<user>.json）并派生只读 last_ended_at；绝不写入 hosts.toml，全程无 flock。"""
    return _colab_with_context(user)[0]


@functools.lru_cache(maxsize=128)
def _has_saved_colab(user: str, db: DB.DbIdent | None, cp_sig: tuple) -> bool:
    """同一库、池版本和旧文件下只需解析一次个人摘要。"""
    return _has_colab_data(_read_colab_file(user))


def colab_sig(user: str, *, pools: tuple | None = None) -> tuple:
    """个人 colab_view(user) 依赖状态与 SQLite 版本号的轻量签名（零 flock，供 /overview.json 响应缓存键精确失效，#511/#1169）。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user):
        return ("invalid",)
    from . import colabpool as CLP
    cp_sig = CLP.colab_pools_sig(user, pools=pools)
    ep_sig = _load_all_cached_with_sig()[0]
    if _has_saved_colab(user, DB.db_ident(), cp_sig):
        return ("pool", cp_sig, ep_sig)
    return ("hosts", cp_sig, ep_sig, DB.usage_sig())


def colab_view(user: str) -> dict | None:
    """供 users.view 注入快照的个人 my_colab 字段：仅本人可见。
    自动判断该用户是否使用过 Colab（存在已保存的有效个人数据，或存在归属该用户的 Colab 临时主机/用量历史）；
    从未用过 Colab 的用户返回 None（总览自动隐藏）。"""
    d, has_host = _colab_with_context(user)
    if _has_colab_data(d) or has_host or _user_used_colab_usage(user):
        return d
    return None


def spec_cu_rates(t: float, days: int = SPEC_RATE_DAYS) -> dict[str, float]:
    """各规格最近观测到的 CU/hr（colab_budget 估排队任务用，#700）：最近 days 天 usage 里带 cu_rate 的 Colab 行，同规格取结束最晚的那条。
    只是 Google 的计价，不带项目与人，所以不按看的人筛。"""
    since = t - days * 86400
    with DB.USAGE_INDEX_LOCK:
        best = DB.usage_index("spec_cu_rates", dict, _add_spec_rates, any_keys=("cu_rate",))
        return {sp: rate for sp, (end, rate) in (best or {}).items() if end >= since}


def _add_spec_rates(best: dict[str, tuple[float, float]], rows: list[tuple[int, str, dict]]) -> None:
    # 延续原查询的下界窗口，不排除晚于快照的观测。同秒取后写入的行。
    for _, _, r in rows:
        if r.get("queue") != EPHEMERAL_QUEUE and not r.get("eph"):
            continue
        rate, e = _valid_cu_rate(r.get("cu_rate")), r.get("t")
        if not rate or isinstance(e, bool) or not isinstance(e, (int, float)):
            continue
        mem = r.get("mem_gb")
        sp = spec_of(r.get("accel"), mem if isinstance(mem, (int, float)) and not isinstance(mem, bool) else None)
        sp = cu_spec_key(sp)
        if sp != SPEC_UNKNOWN and (sp not in best or e >= best[sp][0]):
            best[sp] = (float(e), rate)


def _day_end(date_s: str | None) -> float | None:
    """YYYY-MM-DD 当天本地 23:59:59 的时刻（到期日当天还能用，与页面 colabExpireInfo 同口径）。"""
    try:
        d = datetime.datetime.strptime(str(date_s), "%Y-%m-%d")
    except ValueError:
        return None
    return d.replace(hour=23, minute=59, second=59).timestamp()


def _burn_until(lots: list[dict], rate: float | None, upd: float | None) -> tuple[float | None, float]:
    """按当前速率从同步时刻起逐批用（先用最早的一批），到期还没用完的那部分作废（#700）：返回 (用完的时刻, 作废的 CU)；没在计费为 (None, 0)。
    lots 要是同步那一刻的各批（colab_lots(d, upd)）：同步后才到期的那批在到期前照样撑着，不能先按此刻滤掉再从同步时刻算。"""
    if not rate or not upd:
        return None, 0.0
    cur, waste = upd, 0.0
    for x in lots:
        end = cur + x["cu"] / rate * 3600
        if x["exp"] is not None and end > x["exp"]:
            waste += (end - max(cur, x["exp"])) / 3600 * rate if cur < x["exp"] else x["cu"]
            end = max(cur, x["exp"])
        cur = end
    return cur, round(waste, 1)


def summarize_colab_budget_pools(pools: Sequence[Mapping[str, Any]]) -> dict | None:
    """将按 pool_id 分组计算出的各池预算摘要汇总为项目级 colab_budget（兼顾向后兼容与多池隔离，P1-13）。"""
    if not pools:
        return None
    # 主展示池优先选告警中（short/low）或有在线/排队的池
    primary = max(
        pools,
        key=lambda p: (
            2 if p.get("short") else (1 if p.get("low") else 0),
            1 if p.get("run_end") is not None else 0,
            int(p.get("queued_n") or 0),
            1 if p.get("balance") is not None else 0,
        ),
    )
    run_ends = [float(p["run_end"]) for p in pools if p.get("run_end") is not None]
    # 跨池同名未知估时任务按 pool_id 消歧，避免汇总去重丢失计数（P2-4）
    label_counts: dict[str, int] = {}
    for p in pools:
        for u in p.get("queued_unknown") or ():
            us = str(u)
            label_counts[us] = label_counts.get(us, 0) + 1
    unk: list[str] = []
    for p in pools:
        pid_s = str(p.get("pool_id") or "")
        for u in p.get("queued_unknown") or ():
            us = str(u)
            item = f"{pid_s}:{us}" if (pid_s and label_counts.get(us, 0) > 1 and not us.startswith(f"{pid_s}:")) else us
            unk.append(item)
    out = dict(primary)
    out["run_end"] = max(run_ends) if run_ends else None
    out["queued_n"] = sum(int(p.get("queued_n") or 0) for p in pools)
    out["queued_cu"] = round(sum(float(p.get("queued_cu") or 0.0) for p in pools), 1)
    out["queued_unknown"] = unk
    out["short"] = any(bool(p.get("short")) for p in pools)
    out["low"] = any(bool(p.get("low")) for p in pools)
    out["pools"] = [dict(p) for p in pools]
    return out


def colab_budget(pid: str, snap: dict, t: float, *, rates: bool = True) -> dict | None:
    """按 pool_id 分组计算本项目全部关联 Colab 池及手动实例的额度与续航预算（唯一实现，#700/#1169）：
    - 每个关联 Colab 池独立查询该池主余额、速率与续航，绝不把多池混用同一账户；
    - 0 台在线 VM 的 Colab 池原生排队任务同样计入 `queued_n`（有估时与可用速率算入 `queued_cu`，否则入 `queued_unknown`）。"""
    from . import colabpool as CLP
    from . import users as U

    owner = U.owner_of(pid)
    default_pool_id = CLP.colab_pool_id(owner) if (owner and USER_ID_RE.fullmatch(owner)) else None

    # 1. 收集所有涉及的池与主机归属
    phys_hosts: dict[str, dict] = {}
    host_pool: dict[str, str] = {}
    pool_ids: list[str] = []

    def _add_pool_id(p_raw: object) -> str | None:
        if not CLP.is_colab_pool_id(p_raw):
            return None
        cp = CLP.canonical_pool_id(p_raw)
        if owner and not CLP.is_member(cp, owner):
            return None
        if cp not in pool_ids:
            pool_ids.append(cp)
        return cp

    for ln in snap.get("lanes") or []:
        if ln.get("type") == "colab_pool":
            _add_pool_id(ln.get("host"))

    for h in snap.get("hosts") or []:
        if h.get("pool") and CLP.is_colab_pool_id(h.get("id")):
            _add_pool_id(h.get("id"))
            continue
        if CP.caps_of_entry(h).source == "ephemeral" and _is_colab_rec(h):
            hid = str(h["id"])
            phys_hosts[hid] = h
            cp_h = _add_pool_id(h.get("colab_pool")) or (default_pool_id if default_pool_id else None)
            if cp_h:
                if cp_h not in pool_ids:
                    pool_ids.append(cp_h)
                host_pool[hid] = cp_h

    if not pool_ids:
        if default_pool_id and pid in DB.colab_usage_projects(EPHEMERAL_QUEUE):
            pool_ids.append(default_pool_id)
        else:
            return None

    lane_by_id = {ln["id"]: ln for ln in snap.get("lanes") or [] if ln.get("id")}
    by_spec: dict[str, float] | None = None
    per_pool_results: list[dict[str, Any]] = []

    for pool_id in pool_ids:
        pool_owner = CLP.colab_pool_owner(pool_id)
        acc = U.account(pool_owner) if pool_owner else None
        if acc is None:
            continue
        d, _ = _colab_with_context(acc["name"], t, keep_ledger=True)
        bal, rate, upd = d.get("balance"), d.get("rate"), d.get("updated")
        until, waste = _burn_until(colab_lots(d, upd) if upd else [], rate, upd)
        d.pop("ledger", None)

        pool_phys = {hid: h for hid, h in phys_hosts.items() if host_pool.get(hid) == pool_id}
        run_end: float | None = None
        queued_cu = 0.0
        queued_n = 0
        unknown_items: list[tuple[str, str]] = []
        per_host: dict[str, dict[str, Any]] = {}

        for j in snap.get("jobs") or []:
            ln = lane_by_id.get(j.get("lane"))
            is_pool_lane = bool(ln and ln.get("type") == "colab_pool" and CLP.is_colab_pool_id(ln.get("host"))
                                and CLP.canonical_pool_id(ln.get("host")) == pool_id)
            hid = j.get("host") or (ln.get("host") if ln else None)
            h = pool_phys.get(str(hid)) if hid else None
            q_tag = str((ln.get("queue") or ln.get("id") or "") if ln else "")

            if h is not None and h.get("ok"):
                ph = per_host.setdefault(str(hid), {"run": t, "end": None, "unk": []})
                if j.get("status") == "running":
                    if j.get("eta_ts") is not None and j.get("eta_source") != "无估时":
                        run_end = max(run_end or 0.0, float(j["eta_ts"]))
                        ph["run"] = max(ph["run"], float(j["eta_ts"]))
                elif j.get("status") == "queued":
                    queued_n += 1
                    if j.get("plan_start_ts") is not None and j.get("eta_ts") is not None:
                        ph["end"] = max(ph["end"] or 0.0, float(j["eta_ts"]))
                    else:
                        ph["unk"].append((q_tag, str(j["id"])))
            elif is_pool_lane:
                # 0 台在线 VM 或无绑定物理主机时，原生池队列任务同样完整纳入预算统计（P1-13）
                if j.get("status") == "running":
                    if j.get("eta_ts") is not None and j.get("eta_source") != "无估时":
                        run_end = max(run_end or 0.0, float(j["eta_ts"]))
                elif j.get("status") == "queued":
                    queued_n += 1
                    est_m = j.get("est_min")
                    pool_r = _valid_cu_rate(rate)
                    if isinstance(est_m, (int, float)) and est_m > 0 and pool_r:
                        queued_cu += (float(est_m) / 60.0) * pool_r
                    else:
                        unknown_items.append((q_tag, str(j["id"])))

        for hid, ph in per_host.items():
            if ph["end"] is None:
                unknown_items.extend(ph["unk"])
                continue
            h = pool_phys[hid]
            r = _valid_cu_rate(h.get("cu_rate"))
            if not r and rates:
                by_spec = spec_cu_rates(t) if by_spec is None else by_spec
                r, _ = effective_cu_rate(h, spec_rates=by_spec)
            if r:
                queued_cu += max(0.0, ph["end"] - ph["run"]) / 3600 * r
                unknown_items.extend(ph["unk"])
            else:
                for j in snap.get("jobs") or []:
                    jln = lane_by_id.get(j.get("lane"))
                    if j.get("status") == "queued" and (j.get("host") or (jln or {}).get("host")) == hid:
                        unknown_items.append((str((jln.get("queue") or jln.get("id") or "") if jln else ""), str(j["id"])))

        # 同池跨清单重名未知估时任务按清单名消歧，避免丢计数（P2-4）
        name_cnt: dict[str, int] = {}
        for _qt, jn in unknown_items:
            name_cnt[jn] = name_cnt.get(jn, 0) + 1
        unknown = [f"{qt}:{jn}" if (qt and name_cnt.get(jn, 0) > 1) else jn for qt, jn in unknown_items]

        watch = bool(rate) and d.get("sync_stale") is None and any(h.get("ok") for h in pool_phys.values())
        per_pool_results.append({
            "user": acc["name"], "pool_id": pool_id,
            "balance": bal, "rate": rate, "updated": upd, "sync_stale": d.get("sync_stale"),
            "expire_at": d.get("expire_at"), "subscription": d.get("subscription"),
            "effective_expire_at": colab_effective_expire_at(d["next_lot"], d.get("expire_at"), d["pre_open"]),
            "until": until, "waste": waste, "next_lot": d["next_lot"], "pre_open": d["pre_open"],
            "run_end": run_end,
            "queued_n": queued_n, "queued_cu": round(queued_cu, 1), "queued_unknown": unknown,
            "short": watch and run_end is not None and until is not None and until < run_end,
            "low": watch and bal is not None and bal < COLAB_LOW_CU,
            "drive": d.get("drive"),
        })

    return summarize_colab_budget_pools(per_pool_results)


def colab_budget_text(b: dict, t: float) -> str:
    """colab_budget 的一句话：余额与同步时刻、速率、按速率约还能撑多久（status 与告警共用，#700）。"""
    if b.get("balance") is None:
        return "还没同步过余额（本机跑 labmon colab sync）"
    upd = b.get("updated")
    s = f"剩 {b['balance']:g} CU" + (f"（{fmt_time(upd)} 同步，{fmt_dur(max(0.0, t - upd))}前）" if upd else "")
    s += f"，速率 {b['rate']:g} CU/hr" if b.get("rate") else "，此刻没在计费"
    if b.get("until") is not None:
        left = b["until"] - t
        s += f"，约还能撑 {fmt_dur(left)}（到 {fmt_time(b['until'])}）" if left > 0 else "，已经撑不住了"
        if b.get("waste"):
            s += f"，其间约 {b['waste']:g} CU 来不及用就到期"
    nl = b.get("next_lot")
    if nl:
        tag = "（手填）" if nl["pre"] else ""
        approx = "" if nl.get("sub") else "约 "
        exp_lbl = "重置" if nl.get("expiry_mode") == "monthly" else "到期"
        s += f"；最近一批{approx}{nl['cu']:g} CU {nl['exp_date']} {exp_lbl}{tag}"
    return s


def drive_text(dr: dict | None) -> str | None:
    """Drive 额度的一行（labmon status，#700）：总、已用、回收站、剩余与读数时刻；用量到 DRIVE_FULL_PCT 提示回收站占多少。"""
    if not dr or dr.get("total_gb") is None:
        return None
    tot, used, trash, free = dr["total_gb"], dr.get("used_gb"), dr.get("trash_gb"), dr.get("free_gb")
    s = f"Drive（{dr.get('remote') or '?'}）：共 {tot:.1f} GiB" + (f"，已用 {used:.1f}" if used is not None else "") \
        + (f"（其中回收站 {trash:.1f}）" if trash else "") + (f"，剩 {free:.1f} GiB" if free is not None else "") \
        + (f"；{fmt_time(dr['at'])} 读数" if dr.get("at") else "")
    pct = (tot - free) / tot * 100 if tot and free is not None else None
    if pct is not None and pct >= DRIVE_FULL_PCT:
        s += f"；已用 {pct:.0f}%，快满了" + (f"，回收站占 {trash:.1f} GiB（清空可腾出）" if trash else "")
    return s


def _user_online(acc: dict, recs: Iterable[dict], *, lease_map: Mapping[str, dict] | None = None) -> list[dict]:
    """当前账号在线的临时主机记录（单轮预加载租约映射，唯一实现：save_colab 与 ephemeral_unmonitored 共用，#676）。"""
    if lease_map is None:
        from . import colabpool as CLP
        lease_map = CLP.active_pool_hosts_map()
    return [r for r in recs if r.get("state") == "online" and _belongs_to_user(r, acc, lease_map=lease_map)]


def _rec_active_t(rec: dict) -> float:
    """临时主机记录最近一次活动的时刻（最后心跳、离线、开机里取最晚的），挑 ephemeral_unmonitored 挂哪个项目用。"""
    ts = [rec.get(k) for k in ("last_seen", "down_at", "started_at")]
    return max([float(x) for x in ts if isinstance(x, (int, float)) and not isinstance(x, bool)] + [0.0])


def _own_projects(acc: dict) -> list[str]:
    """这人能挂 ephemeral_unmonitored 的项目：名下的、没归档的（管理员含无主项目，与 _belongs_to_user 同口径），按 id 排。"""
    from . import users as U

    return sorted(p for p in PJ.project_ids() if U.owner_of(p) == acc["name"] or (U.owner_of(p) is None and acc.get("role") == "admin"))


def _home_project(acc: dict, recs: Iterable[dict]) -> str | None:
    """ephemeral_unmonitored 挂在这人的哪个项目（#676）：Colab 实例记录里最近活动的那个；没有记录时取名下项目 id 最小的（管理员含无主项目）。
    save_colab 在一段偏高开始时算一次存进 over_project，这段期间不随心跳换项目。"""
    own = _own_projects(acc)
    mine = [r for r in recs if r.get("project") in own and _belongs_to_user(r, acc)]
    if mine:
        return max(mine, key=_rec_active_t)["project"]
    return own[0] if own else None


def unmonitored_colab(pid: str, t: float) -> list[dict]:
    """ephemeral_unmonitored 告警的判定（唯一实现，#676）：项目 pid 的主人（无主项目按各管理员）有没有 Colab 实例在计费却没接上看板。
    对每个账号要同时满足：
    - 至少两次带活跃数的 labmon colab sync 都是活跃数多于在线数：save_colab 记下首次偏高的 over_since 与最近一次带活跃数的 active_at，相隔满 UNMONITORED_GAP_S；
    - 此刻活跃数仍多于看板在线临时主机数（_user_online，补挂上了立刻不报）；
    - 活跃数那次观测没过时（colab_sync_stale 按 active_at 判，只同步了余额、速率不算新观测）；
    - pid 是这段偏高挂靠的项目（over_project；项目归档或换了主人、不再是这人的，按 _home_project 重挑），一人只挂一个项目。
    返回每个成立账号的 {user, active, online, since, updated}，没有就是空表。"""
    from . import users as U

    owner = U.owner_of(pid)
    names = [owner] if owner else U.admins()
    recs = _load_all_cached()
    out: list[dict] = []
    for name in names:
        acc = U.account(name)
        if acc is None:
            continue
        d, _ = _colab_with_context(acc["name"], t)
        since, seen, active = d.get("over_since"), d.get("active_at"), d.get("active")
        if since is None or seen is None or active is None or seen - since < UNMONITORED_GAP_S:
            continue
        if colab_sync_stale(dict(d, updated=seen), _user_colab_hosts_info(acc["name"])[2], t):
            continue
        online = len(_user_online(acc, recs))
        if active <= online:
            continue
        home = d.get("over_project")
        if home not in _own_projects(acc):
            home = _home_project(acc, recs)
        if home == pid:
            out.append({"user": acc["name"], "active": active, "online": online, "since": since, "updated": seen})
    return out


def _belongs_to_user(rec: dict, acc: dict, *, lease_map: Mapping[str, dict] | None = None) -> bool:
    """判断临时主机记录是否唯一归属当前账号计费（#1169）：
    - 命中活跃池租约时唯一归属该池池主（绝不与项目主人双重认领，P1-12）；
    - 其次按显式 colab_pool 或 personal_pool 池主归属；
    - 其余手动实例按项目主人归属。"""
    from . import colabpool as CLP
    me = acc["name"]
    hid = str(rec.get("host_id") or "")
    if hid:
        lmap = lease_map if lease_map is not None else CLP.active_pool_hosts_map()
        l_info = lmap.get(hid)
        if l_info is not None:
            l_inst = str(l_info.get("instance_id") or "")
            rec_iid = str(rec.get("instance_id") or "")
            # 同名 host_id 被新实例复用后，旧实例租约不得将新实例认领到旧池（P1-6）
            if not (l_inst and rec_iid and l_inst != rec_iid):
                l_owner = CLP.colab_pool_owner(l_info.get("pool_id"))
                return l_owner is not None and l_owner.lower() == me.lower()
    cp_raw = rec.get("colab_pool") or rec.get("personal_pool")
    if CLP.is_colab_pool_id(cp_raw):
        cp_owner = CLP.colab_pool_owner(cp_raw)
        return cp_owner is not None and cp_owner.lower() == me.lower()
    pid = rec.get("project")
    if not pid:
        return False
    from . import users as U
    owner = U.owner_of(pid)
    if owner is not None:
        return owner == me
    if acc.get("role") != "admin":
        return False
    pushed_by = rec.get("pushed_by")
    return pushed_by is None or pushed_by.lower() == me.lower()


def save_colab(user: str, body: dict, *, t: float | None = None, wake: list[str] | None = None) -> dict:
    """增量保存指定登录用户的 Colab 池账本与状态（写事务内按字段合并，单调余额基准共享 FIFO 与整数守恒拆账，#1169）。"""
    LS.need("保存个人 Colab 状态")
    t = time.time() if t is None else float(t)
    if not isinstance(body, dict):
        raise EphemeralError(400, "请求体须为 JSON 对象")
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user):
        raise EphemeralError(400, f"用户名 {user!r} 不合法")
    from . import colabpool as CLP

    with _locked():
        cur = _read_colab_file(user)
        patch: dict[str, Any] = {}
        usage_touched = False
        if "balance" in body:
            v = _num(body["balance"], "balance", lo=0.0, hi=1_000_000.0)
            patch["balance"] = round(v, 2) if v is not None else None
            if v is not None:
                usage_touched = True
        if "rate" in body:
            v = _num(body["rate"], "rate", lo=0.0, hi=10_000.0)
            patch["rate"] = round(v, 2) if v is not None else None
            if v is not None:
                usage_touched = True
        if "active" in body:
            v = body["active"]
            if v is None:
                patch["active"] = None
            elif isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 100:
                raise EphemeralError(400, "active 须为 0–100 的整数或 null")
            else:
                patch["active"] = v
                usage_touched = True
        if "expire_at" in body:
            patch["expire_at"] = _norm_expire_at(body["expire_at"])
        if "subscription" in body:
            patch["subscription"] = body["subscription"]  # 写事务内合并订阅字段后统一校验
        if "drive" in body:                       # Drive 额度与脱敏占用分布（纯 Python Drive v3，#700、#712、#1239）：自带时刻，不动 balance_updated
            prev_dr = cur.get("drive")
            raw_dr = body["drive"]
            dr = _norm_drive(raw_dr, at=t, prev=prev_dr)
            if dr is not None:
                same_remote = isinstance(prev_dr, dict) and prev_dr.get("remote") == dr.get("remote")
                prev_hist = _norm_drive_history(cast(dict, prev_dr).get("history")) if same_remote else []
                dr["history"] = _append_drive_history(prev_hist, dr, t)
                ps_cand = raw_dr.get("pool_summary") if isinstance(raw_dr, dict) else None
                if ps_cand is None and isinstance(dr.get("scan"), dict):
                    ps_cand = dr["scan"].pop("pool_summary", None)
                if ps_cand is not None or ("scan" in raw_dr and raw_dr["scan"] is None):
                    patch["drive_summary"] = ps_cand
            patch["drive"] = dr
        if "drive_summary" in body:
            patch["drive_summary"] = body["drive_summary"]
        if "updated" in body:
            v = _num(body["updated"], "updated", lo=0.0)
            patch["updated"] = round(min(v, t + 60.0), 3) if v is not None else None
        elif usage_touched:
            patch["updated"] = round(t, 3)

        from . import users as U
        acc = U.account(user)
        lease_map = CLP.active_pool_hosts_map()
        mine_online: list[dict] = []
        mine_all: list[dict] = []
        recs: list[dict] = []
        if acc is not None:
            recs = _expire_unlocked(t)
            mine_all = [r for r in recs if _belongs_to_user(r, acc, lease_map=lease_map)]
            mine_online = [r for r in mine_all if r.get("state") == "online"]
        if "active" in body:
            seen = patch.get("updated") or cur.get("updated") or round(t, 3)
            patch["active_at"] = seen
            prev_home = cur.get("over_project")
            act_val = patch["active"]
            if acc is not None and act_val is not None and act_val > len(mine_online):
                if cur.get("over_since") is None or prev_home not in _own_projects(acc):
                    patch["over_since"] = cur.get("over_since") or seen
                    patch["over_project"] = _home_project(acc, recs)
            else:
                patch["over_since"] = None
                patch["over_project"] = None
            if wake is not None:
                wake.extend(x for x in {prev_home, patch.get("over_project", prev_home)} if x)

        def _fifo_in_tx(
            merged_ps: dict[str, Any],
            _old_bal: float | None,
            new_bal: float,
            _old_t: float | None,
            old_rate: float | None,
            sample_t: float,
        ) -> None:
            merged_ps["ledger"] = _ledger_apply(
                merged_ps.get("ledger"), new_bal, merged_ps.get("rate"), old_rate, sample_t,
            )

        try:
            saved_ps = CLP.save_provider_state(
                user, {}, patch=patch,
                explicit_updated=("updated" in body),
                active_recs=mine_all,
                fifo_fn=_fifo_in_tx if ("balance" in patch and patch["balance"] is not None) else None,
                t=t,
            )
        except CLP.ColabPoolError as e:
            raise EphemeralError(e.code, e.msg) from e

        if acc is not None:
            eff_act = saved_ps.get("active")
            eff_rate = saved_ps.get("rate")
            if "active" in body and "rate" in body and eff_act == 1 and eff_rate is not None and eff_rate > 0:
                if len(mine_online) == 1 and mine_online[0].get("cu_rate") is None:
                    rec: dict[str, Any] = dict(mine_online[0], cu_rate=eff_rate)
                    save_json(_file(rec["host_id"]), rec)
                    if wake is not None and rec.get("project"):
                        wake.append(rec["project"])
    res = get_colab(user)
    res["online_count"] = len(mine_online)
    return res


def remove_user_colab(user: str) -> None:
    """删除账号时同步清理其 Colab 池、成员授权与旧版个人 Colab 状态文件。
    不得持非重入 _LOCK 调用 remove_user_memberships（其内部会回调 request_stop_for_attempt 取 _LOCK，P1-1）。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user):
        return
    from . import colabpool as CLP
    CLP.remove_user_memberships(user)


def owner_project(hid: str) -> str | None:
    """读取已落盘临时主机所属的项目 id（供路由层权限校验使用）；不存在或标识非法时返回 None。"""
    if not isinstance(hid, str) or not HOST_ID_RE.fullmatch(hid):
        return None
    rec = load_json(_file(hid), None)
    if isinstance(rec, dict) and isinstance(rec.get("project"), str):
        return rec["project"]
    return None


def _mark_stop_unlocked(rec: dict, *, hid: str, who: str, t: float) -> tuple[dict, bool]:
    """在已持 _LOCK 内原子写入 want_stop 并唤醒 Agent 通道（request_stop 与 request_stop_for_attempt 共用，P1-3）。"""
    if not rec.get("want_stop"):
        rec = dict(rec)
        rec["want_stop"] = True
        rec["stop_by"] = who
        rec["stop_at"] = round(t, 3)
        save_json(_file(hid), rec)
        log_events([{
            "kind": "stop",
            "host": hid,
            "project": rec["project"],
            "who": who,
            "msg": f"{who} 下发临时主机 {rec.get('label') or hid} 远程停止指令（{'即时唤醒客户端通道' if _is_agent_rec(rec) else '30 秒内生效'}）",
        }], t)
    is_ag = _is_agent_rec(rec)
    if is_ag:
        from . import agent as AG
        AG.signal_ephemeral_stop(hid)
    return rec, is_ag


def request_stop(hid: str, *, who: str, instance_id: str | None = None, viewer=None, t: float | None = None) -> dict:
    """下发临时主机单向远程安全停止指令（走主备租约，等待下次心跳返回 action='stop' 生效）。"""
    LS.need("远程停止临时主机")
    t = time.time() if t is None else float(t)
    if not isinstance(hid, str) or not HOST_ID_RE.fullmatch(hid):
        raise EphemeralError(400, f"临时主机标识 {hid!r} 不合法")
    with _locked():
        recs = _expire_unlocked(t)
        rec = next((r for r in recs if r["host_id"] == hid), None)
        if rec is None:
            raise EphemeralError(404, f"找不到临时主机 {hid}")
        if not _can_change_instance(viewer, rec):
            raise EphemeralError(403, "无权停止这台临时主机")
        if instance_id and rec.get("instance_id") != instance_id:
            raise EphemeralError(409, "实例已更换，请刷新后重新确认")
        if rec.get("state") != "online":
            st_s = "已释放" if rec.get("released") else "已离线"
            raise EphemeralError(409, f"临时主机 {hid} 当前{st_s}，无需停止")
        rec, is_ag = _mark_stop_unlocked(rec, hid=hid, who=who, t=t)
    return {
        "ok": True,
        "host_id": hid,
        "project": rec["project"],
        "want_stop": True,
        "stop_by": rec.get("stop_by"),
        "stop_at": rec.get("stop_at"),
        "msg": (
            "已下发停止指令并唤醒客户端，将立即触发优雅终止并尝试释放实例"
            if is_ag
            else "已下发停止指令，将在 30 秒内触发优雅终止并尝试释放实例"
        ),
    }


def request_stop_for_attempt(
    hid: str,
    *,
    instance_id: str | None = None,
    attempt_id: str | None = None,
    who: str,
    t: float | None = None,
) -> dict[str, Any]:
    """在同一 _LOCK 临界区内按 (host_id, instance_id, attempt_id) 原子核对并写入停止指令（P1-3/P1-06）：
    - 实例不存在或 instance_id/attempt_id 不匹配时返回明确 error（杜绝锁释放间隙换实例误停）；
    - 实例已确认释放下线时返回 confirmed=True；
    - 实例在线时在同锁内原子写入 want_stop=True 并返回 confirmed=False, sent=True。"""
    LS.need("远程停止 Colab 池实例")
    from .util import now as _now
    t = _now() if t is None else float(t)
    if not isinstance(hid, str) or not HOST_ID_RE.fullmatch(hid):
        return {"confirmed": False, "sent": False, "error": f"临时主机标识 {hid!r} 不合法"}
    with _locked():
        recs = _expire_unlocked(t)
        rec = next((r for r in recs if r["host_id"] == hid), None)
        if rec is None:
            return {"confirmed": False, "sent": False, "error": f"找不到临时主机 {hid}（无法确认已停机）"}
        rec_iid = str(rec.get("instance_id") or "")
        if instance_id and rec_iid and rec_iid != str(instance_id):
            return {
                "confirmed": False, "sent": False,
                "error": f"实例编号不匹配（当前 {rec_iid} != 目标 {instance_id}），已拒绝误停新实例",
            }
        rec_aid = str(rec.get("attempt_id") or "")
        if attempt_id and rec_aid and rec_aid != str(attempt_id):
            return {
                "confirmed": False, "sent": False,
                "error": f"执行尝试编号不匹配（当前 {rec_aid} != 目标 {attempt_id}）",
            }
        # 必须具备明确的 instance_id 或 attempt_id 正向匹配证据，身份信息不足时一律拒绝停机防误杀新复用实例（终审 P1-2）
        inst_matched = bool(instance_id and rec_iid and rec_iid == str(instance_id))
        att_matched = bool(attempt_id and rec_aid and rec_aid == str(attempt_id))
        if not (inst_matched or att_matched):
            return {
                "confirmed": False, "sent": False,
                "error": f"缺少匹配的实例编号或执行尝试编号（无法核实 {hid} 仍为目标执行），已拒绝停机防误杀",
            }
        if rec.get("state") == "down" and rec.get("released"):
            return {"confirmed": True, "sent": False}
        if rec.get("state") == "releasing":
            return {"confirmed": False, "sent": True}
        if rec.get("state") != "online":
            return {"confirmed": False, "sent": False, "error": f"临时主机 {hid} 当前状态为 {rec.get('state')}，未确认释放"}
        _mark_stop_unlocked(rec, hid=hid, who=who, t=t)
        return {"confirmed": False, "sent": True}


def cleanup(
    host_id: str | None = None,
    *,
    project: str | None = None,
    who: str,
    who_role: str = "member",
    owned_projects: set[str] | None = None,
    confirm_released: bool = False,
    instance_id: str | None = None,
    viewer=None,
    t: float | None = None,
) -> dict:
    """清理已结束（已释放或已离线）的临时主机记录（走主备租约，活跃在线实例拦截不删，保留 usage.jsonl）。
    非托管实例若因释卡失败滞留 releasing，可在核实已停止后传 confirm_released=True 与匹配的 instance_id 确认释卡并清理。"""
    LS.need("清理临时主机记录")
    t = time.time() if t is None else float(t)
    hid = _clean_text(host_id, "host_id", 64, required=True) if host_id is not None else None
    if hid is not None and not HOST_ID_RE.fullmatch(hid):
        raise EphemeralError(400, f"临时主机标识 {hid!r} 不合法")
    pid = _clean_text(project, "project", 64, required=True) if project is not None else None
    inst = _clean_text(instance_id, "instance_id", 128, required=True) if instance_id is not None else None
    if confirm_released and (hid is None or inst is None):
        raise EphemeralError(400, "确认清理释卡未确认的临时主机必须同时指定 host_id 与 instance_id")

    single_resp: dict | None = None
    stop_confirms: list[tuple[str, str | None, float]] = []
    with _locked():
        recs = _expire_unlocked(t)
        if hid is not None:
            rec = next((r for r in recs if r["host_id"] == hid), None)
            if rec is None or (pid is not None and rec.get("project") != pid):
                raise EphemeralError(404, f"找不到临时主机 {hid}")
            if owned_projects is not None:
                if rec.get("project") not in owned_projects or not _can_change_instance(viewer, rec):
                    raise EphemeralError(403, f"无权清理项目 {rec.get('project')} 的临时主机 {hid}")
            elif who_role != "admin":
                raise EphemeralError(403, f"无权清理项目 {rec.get('project')} 的临时主机 {hid}")
            rec_inst = str(rec.get("instance_id") or "")
            if inst is not None and inst != rec_inst:
                raise EphemeralError(409, f"临时主机 {hid} 的实例标识不匹配（当前为 {rec_inst}），已拒绝清理")
            st = rec.get("state")
            if st == "online":
                raise EphemeralError(409, f"临时主机 {hid} 当前仍在线，请先停止或等待释放后再清理")
            if st == "releasing":
                if not confirm_released:
                    raise EphemeralError(
                        409,
                        f"临时主机 {hid}（实例 {rec_inst}）释卡未确认，请先核实已停止实例，再执行 "
                        f"`labmon colab cleanup {hid} --confirm-released --instance-id {rec_inst}` 确认清理",
                    )
                if rec.get("managed_release") and rec.get("drained"):
                    raise EphemeralError(409, f"临时主机 {hid} 为已排空的托管释放实例，须由供给侧按实例确认停止，不支持人工跳过确认")
                reason = "人工核实已停止实例" if not rec.get("managed_release") else "人工核实已停止实例（托管排空失败恢复）"
                _confirm_release_unlocked(hid, rec, reason=reason, t=t)
            end_t = float(rec.get("down_at") or rec.get("last_seen") or t)
            if confirm_released or _is_release_confirmed(rec):
                stop_confirms.append((hid, rec_inst or None, t if confirm_released else end_t))
            _record_colab_ended_unlocked(rec, end_t)
            _unlink_ephemeral_state(hid)
            label = rec.get("label") or hid
            log_events([{
                "kind": "end",
                "host": hid,
                "project": rec["project"],
                "who": who,
                "msg": f"{who} 清理已结束临时主机 {label}（{hid}）的看板记录（保留用量历史）",
            }], t)
            single_resp = {
                "ok": True,
                "removed": [hid],
                "projects": [rec["project"]],
                "skipped_online": [],
                "msg": f"已清理临时主机 {label}（保留用量历史）",
            }
        else:
            removed: list[str] = []
            affected: set[str] = set()
            skipped_online: list[str] = []
            events: list[dict] = []
            for rec in recs:
                rpid = rec.get("project")
                if pid is not None and rpid != pid:
                    continue
                if owned_projects is not None:
                    if rpid not in owned_projects or not _can_change_instance(viewer, rec):
                        continue
                elif who_role != "admin":
                    continue
                rhid = rec["host_id"]
                if not is_cleanable_rec(rec):
                    skipped_online.append(rhid)
                    continue
                end_t = float(rec.get("down_at") or rec.get("last_seen") or t)
                if _is_release_confirmed(rec):
                    stop_confirms.append((rhid, str(rec.get("instance_id") or "") or None, end_t))
                _record_colab_ended_unlocked(rec, end_t)
                _unlink_ephemeral_state(rhid)
                removed.append(rhid)
                if rpid:
                    affected.add(rpid)
                label = rec.get("label") or rhid
                events.append({
                    "kind": "end",
                    "host": rhid,
                    "project": rpid,
                    "who": who,
                    "msg": f"{who} 清理已结束临时主机 {label}（{rhid}）的看板记录（保留用量历史）",
                })
            if events:
                log_events(events, t)
    # 锁外统一收敛已确认释卡实例的 Colab 池尝试与租约，杜绝锁嵌套并保证 cleanup --confirm-released 不卡死 stopping/releasing（R3 P2-1）
    if stop_confirms:
        from . import colabpool as CLP
        for c_hid, c_iid, c_t in stop_confirms:
            CLP.confirm_instance_stopped(c_hid, c_iid, t=c_t)
    if single_resp is not None:
        return single_resp
    if removed:
        msg = f"已清理 {len(removed)} 台已结束临时主机（保留用量历史）"
        if skipped_online:
            msg += f"，已跳过 {len(skipped_online)} 台在线实例"
    elif skipped_online:
        msg = f"没有可清理的已结束临时主机（{len(skipped_online)} 台仍在线，已跳过）"
    else:
        msg = "没有可清理的已结束临时主机记录"
    return {
        "ok": True,
        "removed": removed,
        "projects": sorted(affected),
        "skipped_online": skipped_online,
        "msg": msg,
    }


_COLAB_NUM = r"((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)(?=$|[\s,;/)])"
_COLAB_BALANCE_RE = re.compile(
    r"(?:(?:^|\n)\s*(?:current\s+balance|compute\s+units?\s+balance|balance)"
    r"|\b(?:current|compute\s+units?)\s+balance)(?:\s*\([^)]*\))?\s*[:=]?\s*~?\s*" + _COLAB_NUM,
    re.IGNORECASE,
)
_COLAB_RATE_RE = re.compile(
    r"\b(?:(?:usage|consumption|burn|compute|current)\s+rate(?:\s*\([^)]*\))?\s*[:=]?"
    r"|rate(?:\s*\([^)]*\))?\s*[:=])\s*~?\s*" + _COLAB_NUM,
    re.IGNORECASE,
)
_COLAB_RATE_UNIT_RE = re.compile(r"(?<![0-9,.])" + _COLAB_NUM + r"\s*(?:compute\s+units?|cu)\s*/\s*(?:hr|hour|h)\b", re.IGNORECASE)
_COLAB_ACTIVE_RE = re.compile(r"(?:^|\n)\s*active\s+assignments(?:\s*\([^)]*\))?\s*[:=]?\s*([0-9]+)(?=$|\s)", re.IGNORECASE)
# 兼容匹配旧版/历史 google-colab-cli 的 colab login 报错文本
_COLAB_AUTH_ERR_RE = re.compile(
    r"not\s+logged\s+in|login\s+required|please\s+run\s+.*colab\s+login|oauth|unauthorized|unauthenticated|no\s+credentials|credentials\s+not\s+found|invalid_grant",
    re.IGNORECASE,
)


def find_colab_bin(explicit: str | None = None) -> str:
    """按 --colab-bin → PATH 中的 colab → ~/.local/bin/colab 顺序查找 google-colab-cli 可执行文件。"""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        resolved = shutil.which(explicit)
        if resolved:
            return resolved
        raise FileNotFoundError(f"指定的 colab 可执行文件不存在或不可执行：{explicit}")
    found = shutil.which("colab")
    if found:
        return found
    local_bin = Path("~/.local/bin/colab").expanduser()
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    raise FileNotFoundError(
        "未找到 google-colab-cli（colab 命令）。请在本机安装并登录：\n"
        "  pip install google-colab-cli   # 或 pipx install google-colab-cli\n"
        "  colab usage\n"
        "若已安装在其他路径，可用 --colab-bin /path/to/colab 指定。"
    )


def parse_colab_usage(text: str) -> dict:
    """解析 `colab usage` 输出中的 Current balance、Usage rate、Active assignments（先剥离 ANSI 转义码，支持千位分隔符与字段边界）。"""
    clean = CC.strip_traceback_frames(text)
    out: dict = {}
    m = _COLAB_BALANCE_RE.search(clean)
    if m:
        out["balance"] = round(float(m.group(1).replace(",", "")), 2)
    m = _COLAB_RATE_RE.search(clean) or _COLAB_RATE_UNIT_RE.search(clean)
    if m:
        out["rate"] = round(float(m.group(1).replace(",", "")), 2)
    m = _COLAB_ACTIVE_RE.search(clean)
    if m:
        out["active"] = int(m.group(1))
    return out


def _nonneg_bytes(val: object) -> int | None:
    """将 Drive API 返回的非负字节数（支持字符串或数值）转为 int；非法、bool 或负数返回 None。"""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val if val >= 0 else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            if s.isdecimal():
                return int(s)
            x = float(s)
        except ValueError:
            return None
    elif isinstance(val, float):
        x = val
    else:
        return None
    if not math.isfinite(x) or x < 0:
        return None
    return int(round(x))


def _drive_cache_file() -> Path:
    """客户端本机 Drive 门控扫描缓存文件（仅存脱敏汇总与门控水位，绝不存原始路径或凭据，#712）。"""
    return state_root() / "colab_drive_cache.json"


def _drive_scan_cool_s() -> float:
    raw = os.environ.get("LABMON_DRIVE_SCAN_COOL_S")
    if raw:
        try:
            v = float(raw)
            if math.isfinite(v) and v >= 0:
                return v
        except ValueError:
            pass
    return float(DRIVE_SCAN_COOL_S)


def _should_scan_drive(
    cache_entry: dict | None,
    live_bytes: int | None,
    *,
    now: float,
    force: bool = False,
    cool_s: float = DRIVE_SCAN_COOL_S,
    delta_bytes: int = DRIVE_SCAN_DELTA_BYTES,
) -> bool:
    """方案 D 门控扫描判定（唯一实现，#712）：
    1. 显式 --scan-drive（force=True）立即触发；
    2. 无 live_bytes 时不自动触发；
    3. 无有效本地缓存时触发首次扫描；
    4. |live - last_live| >= 64 MiB 且距上次扫描满冷却（默认 45 分钟）时触发。"""
    if force:
        return True
    if live_bytes is None:
        return False
    if not isinstance(cache_entry, dict) or not isinstance(cache_entry.get("scan"), dict):
        return True
    last_live = _nonneg_bytes(cache_entry.get("live_bytes"))
    last_at = _fnum(cache_entry.get("scanned_at"))
    if last_live is None or last_at is None:
        return True
    return abs(live_bytes - last_live) >= delta_bytes and (now - last_at) >= cool_s


def aggregate_drive_entries(
    entries: list[dict],
    *,
    scope: str = "full",
    at: float | None = None,
    trashed_bytes: int | None = None,
    live_bytes: int | None = None,
    pool_root: str | None = None,
    pool_members: Iterable[str] | None = None,
    separate_pool: bool = False,
) -> dict:
    """本机内存脱敏聚合 Drive 文件树条目（唯一实现，#712/#1239）：
    - 保留白名单空目录；Size < 0（Google Docs/Sheets 等原生文档）按 0 计；
    - 严格白名单：仅输出 labmon/projects/<proj>（按体积降序最多 64 项）、共享层 datasets/weights/envs/cache/tmp-transfer、
      other_drive_gb 与 trashed_gb；不保留文件名或其他目录名；
    - scope == 'labmon_only' 时，条目路径视为相对 labmon/，other_drive_gb 按 max(0, live - labmon_total) 推算（无 live 则 None）。"""
    if scope not in DRIVE_SCAN_SCOPES:
        raise ValueError(f"非法 scope：{scope!r}")
    from . import colab_drive as CD
    projects: dict = {}
    public: dict = {}
    shared_b: dict[str, int] = {k: 0 for k in DRIVE_SHARED_DIRS}
    other_b = 0
    for item in entries:
        if not isinstance(item, dict):
            continue
        is_dir = CD._entry_is_dir(item)
        sz = 0 if is_dir else CD._entry_size_bytes(item)
        sub = str(item.get("Path") or "").split("/")
        if scope == "full":
            if sub[0] != "labmon":
                other_b += sz
                continue
            sub = sub[1:]
        depth = len(sub) - int(not is_dir)
        if depth >= 2 and sub[0] == "projects" and (HOST_ID_RE.fullmatch(sub[1]) or sub[1] == "其他"):
            CD.count_drive_dir(projects, sub[1], sub[2:], sz, is_dir)
        elif depth >= 1 and sub[0] in DRIVE_SHARED_SET:
            shared_b[sub[0]] += sz
            CD.count_shared_dir(public, sub[0], sub[1:], sz, is_dir)
        elif scope == "full":
            other_b += sz
    proj_b = {name: row["bytes"] for name, row in projects.items()}
    sorted_projs = sorted(proj_b.items(), key=lambda kv: (-kv[1], kv[0]))
    kept_projs = sorted_projs[:DRIVE_PROJECTS_MAX]
    projects_b = sum(proj_b.values())
    if scope == "labmon_only":
        categorized_b = projects_b + sum(shared_b.values())
        other_gb = round(max(0, live_bytes - categorized_b) / GIB, 3) if live_bytes is not None else None
    else:
        other_gb = round(other_b / GIB, 3)
    out: dict[str, Any] = {
        "at": round(util.now() if at is None else float(at), 3),
        "scope": scope,
        "projects": {k: round(b / GIB, 3) for k, b in kept_projs if k != "其他"},
        "projects_bytes": projects_b,
        "shared_bytes": sum(row["bytes"] for row in public.values()),
        "project_dirs": CD.drive_dirs(projects.values(), rank=not pool_root)[:DRIVE_PROJECTS_MAX],
        "shared_dirs": CD.drive_dirs(public.values(), public=True, rank=not pool_root),
        "shared": {k: round(shared_b[k] / GIB, 3) for k in DRIVE_SHARED_DIRS},
        "other_drive_gb": other_gb,
        "trashed_gb": round(trashed_bytes / GIB, 3) if trashed_bytes is not None else None,
    }
    if len(projects) > DRIVE_PROJECTS_MAX:
        out["truncated"] = True
    if pool_root and not separate_pool:
        ps = CD.aggregate_pool_drive_usage(
            entries,
            pool_root=pool_root,
            members=pool_members,
            trashed_bytes=trashed_bytes,
            scan_root="labmon" if scope == "labmon_only" else "",
        )
        if ps is not None:
            out["pool_summary"] = ps
    return out


def _drive_roots(client, root, deadline):
    paths = ["labmon"]
    if root and root != "labmon":
        paths.append(root)
    return {path: client.scan_root_id(path.split("/"), deadline=deadline) for path in paths}


def _drive_scan_names(prefix, *, pool):
    """固定层只查目录名。动态层才列子项，非法成员名不下钻。"""
    from . import colab_drive as CD

    if not pool:
        return None if prefix else ("projects", *DRIVE_SHARED_DIRS)
    if not prefix:
        return ("users", "shared")
    if prefix == "shared":
        return sorted(CD.POOL_ASSETS)
    parts = prefix.split("/")
    if parts[0] == "users" and len(parts) == 2:
        return ("projects", "incoming") if HOST_ID_RE.fullmatch(parts[1]) else ()
    return None


def scan_drive_breakdown(
    client: Any,
    *,
    at: float | None = None,
    trashed_bytes: int | None = None,
    live_bytes: int | None = None,
    timeout: float = DRIVE_SCAN_TIMEOUT_S,
    max_entries: int = DRIVE_SCAN_MAX_ENTRIES,
    quiet: bool = False,
    pool_root: str | None = None,
    pool_members: Iterable[str] | None = None,
    drive_targets: dict | None = None,
    roots: dict | None = None,
    verified_root_id: str | None = None,
    owner: str = "",
) -> dict | None:
    """仅扫描白名单及有绑定的任务交付目录，共用超时和条目上限。"""
    from . import colab_drive as CD
    from . import colab_drive_sync as CDS

    path = CDS.sanitize_rel_path(pool_root) if pool_root else ""
    root = CDS.scan_pool_root(path, bound=bool(verified_root_id and roots and roots.get(path) == verified_root_id))
    deadline = time.monotonic() + timeout

    def read(path, fid, pool=False, custom=False):
        nonlocal max_entries
        if not fid:
            return []
        if time.monotonic() >= deadline:
            raise ValueError("扫描超时")
        entries, err = client.list_tree_entries(
            path.split("/"), start_id=fid, max_entries=max_entries, timeout_s=deadline - time.monotonic(),
            names_for=None if custom else lambda prefix: _drive_scan_names(prefix, pool=pool),
        )
        if err or entries is None or len(entries) > max_entries:
            raise ValueError("扫描未完成")
        max_entries -= len(entries)
        return entries

    try:
        if roots is None:
            roots = _drive_roots(client, root, deadline)
        personal = read("labmon", roots["labmon"])
        out = aggregate_drive_entries(personal, scope="labmon_only", at=at, trashed_bytes=trashed_bytes,
                                      live_bytes=live_bytes, pool_root=root, separate_pool=True)
        if root:
            entries = read(root, roots[root], pool=True)
            for user, fid in CD.member_folders(entries).items():
                if not fid or not drive_targets:
                    continue
                counted = {"projects", "incoming"}
                for path in sorted(set(drive_targets.get(fid, []))):
                    parts = CDS.strict_relative(path).split("/")
                    if any("/".join(parts[:i]) in counted for i in range(1, len(parts)+1)):
                        continue
                    target = client.scan_root_id(parts, parent=fid, deadline=deadline)
                    rows = read(path, target, custom=True)
                    size = sum(CD._entry_size_bytes(r) for r in rows if not CD._entry_is_dir(r))
                    entries.append(dict(Path=f"users/{user}/其他", Size=size))
                    counted.add(path)
            out["pool_summary"] = CD.aggregate_pool_drive_usage(
                entries, pool_root=root, members=pool_members, trashed_bytes=trashed_bytes, entries_relative_to_root=True, owner=owner,
            )
        return out
    except (CD.DriveAuthError, CDS.DriveSyncError, OSError, ValueError):
        if not quiet:
            print("[labmon] Google Drive 占用扫描失败，沿用上次缓存", file=sys.stderr)
        return None


def read_drive_quota(
    *,
    quiet: bool = False,
    scan: bool = False,
    now: float | None = None,
    cool_s: float | None = None,
    auth_provider: Any = None,
    opener: Any = None,
    scan_timeout: float = DRIVE_SCAN_TIMEOUT_S,
    max_entries: int = DRIVE_SCAN_MAX_ENTRIES,
    pool_root: str | None = None,
    pool_members: Iterable[str] | None = None,
    drive_targets: dict | None = None,
    binding: dict | None = None,
) -> dict | None:
    """本机纯 Python Drive v3 读取 Google Drive 账号额度与门控占用分布（唯一实现，#700/#712/#1239）：
    1. 复用本机 ~/.config/labmon/drive_oauth.json（未登录时静默跳过，不阻塞 CU 同步）；
    2. 用 about 的 permissionId 和真实目录 ID 隔离缓存，算 live = max(0, used - trashed)；
    3. 仅当无本地缓存、|live - last_live| >= 64 MiB 且满冷却（默认 45 分钟）或 scan=True（--scan-drive）时，
       触发一次纯 Python Drive v3 列表扫描并在本机内存脱敏聚合；失败只沿用同身份、同根的缓存。"""
    from . import colab_drive as CD
    from . import colab_drive_sync as CDS

    provider = auth_provider if auth_provider is not None else CD.DriveAuthProvider(opener=opener)
    if auth_provider is None and not CD.has_local_drive_auth():
        return None
    # 扫描途中若发生换证，本轮结果与回退缓存都要弃用，下轮重新核对账号。
    rotated = False
    provide = provider.make_token_provider()

    def refresh(force):
        nonlocal rotated
        rotated = True
        return provide(force)

    try:
        auth = provider.local_auth(force_refresh=False)
        client = CDS.DriveV3Client(
            access_token=str(auth["access_token"]),
            root_folder_id=str(auth.get("root_folder_id") or ""),
            team_drive=str(auth.get("team_drive") or ""),
            token_provider=refresh,
            timeout=DRIVE_API_TIMEOUT_S,
            sleep=provider._sleep,
            opener=opener or provider._opener or CD._LocalDriveOpener(provider),
        )
        about = client.get_about_quota()
        rotated = False
    except CD.DriveAuthError as exc:
        if not quiet:
            print(f"[labmon] 读取 Google Drive 额度失败：{provider.redact(str(exc))}", file=sys.stderr)
        return None
    except (CDS.DriveSyncError, OSError, ValueError):
        if not quiet:
            print("[labmon] 未读到 Google Drive 额度，跳过", file=sys.stderr)
        return None

    sq = about.get("storageQuota") if isinstance(about, dict) else None
    total_b = _nonneg_bytes(sq.get("limit")) if isinstance(sq, dict) else None
    if not isinstance(sq, dict) or total_b is None:
        if not quiet:
            print("[labmon] Google Drive 未返回有限总容量（limit），跳过 Drive 额度", file=sys.stderr)
        return None
    used_b = _nonneg_bytes(sq.get("usage"))
    if used_b is None:
        used_b = _nonneg_bytes(sq.get("usageInDrive"))
    trashed_b = _nonneg_bytes(sq.get("usageInDriveTrash"))
    free_b = max(0, total_b - used_b) if used_b is not None else None
    live_b = max(0, used_b - (trashed_b or 0)) if used_b is not None else None
    out: dict = {
        "remote": "drive",
        "total_bytes": total_b,
        "used_bytes": used_b,
        "trash_bytes": trashed_b,
        "total_gb": round(total_b / GIB, 2),
        "used_gb": round(used_b / GIB, 2) if used_b is not None else None,
        "trash_gb": round(trashed_b / GIB, 2) if trashed_b is not None else None,
        "free_gb": round(free_b / GIB, 2) if free_b is not None else None,
    }

    t = util.now() if now is None else float(now)
    identity = CD.drive_identity(about)
    deadline = time.monotonic() + scan_timeout
    out["scan"] = None  # 显式清除未经本次身份和目录校验的旧明细。
    if not identity or (binding and binding.get("identity") != identity):
        return out if not binding else None
    path = CDS.sanitize_rel_path(pool_root) if pool_root else ""
    if binding and (not path or not binding.get("root_folder_id") or
                    CDS.sanitize_rel_path(binding.get("pool_root", path)) != path):
        return None
    norm_pool_root = CDS.scan_pool_root(path, bound=bool(binding))
    try:
        roots = _drive_roots(client, norm_pool_root, deadline)
    except (CD.DriveAuthError, CDS.DriveSyncError, OSError, ValueError):
        return out
    if rotated:
        return out
    if binding and roots.get(norm_pool_root) != binding.get("root_folder_id"):
        return None
    key = json.dumps([identity, client.root_id, roots, norm_pool_root], sort_keys=True)
    cache_key = "v3:" + hashlib.sha256(key.encode()).hexdigest()
    targets_sig = hashlib.sha256(json.dumps(drive_targets or {}, sort_keys=True).encode()).hexdigest()
    cache_path = _drive_cache_file()
    cache_all = load_json(cache_path, {})
    if not isinstance(cache_all, dict):
        cache_all = {}
    cache_all = {k: v for k, v in cache_all.items() if k.startswith("v3:")}
    cached_entry = cache_all.get(cache_key) if isinstance(cache_all.get(cache_key), dict) else None
    if cached_entry and cached_entry.get("targets_sig") != targets_sig:
        cached_entry = None
    cached_scan: dict | None = None
    if isinstance(cached_entry, dict) and isinstance(cached_entry.get("scan"), dict):
        try:
            cached_scan = _norm_drive_scan(cached_entry["scan"])
        except EphemeralError:
            cached_entry = None
    if norm_pool_root and cached_scan is not None and not isinstance(cached_scan.get("pool_summary"), dict):
        cached_entry = cached_scan = None
    eff_cool = _drive_scan_cool_s() if cool_s is None else float(cool_s)
    scan_res: dict | None = None
    if _should_scan_drive(cached_entry, live_b, now=t, force=scan, cool_s=eff_cool):
        scan_kw: dict[str, Any] = {}
        if norm_pool_root:
            scan_kw["pool_root"] = norm_pool_root
            if binding:
                scan_kw["verified_root_id"] = binding["root_folder_id"]
        if pool_members is not None:
            scan_kw["pool_members"] = pool_members
        try:
            scan_res = scan_drive_breakdown(
                client, at=t, trashed_bytes=trashed_b, live_bytes=live_b,
                timeout=deadline - time.monotonic(), max_entries=max_entries, quiet=quiet,
                roots=roots, drive_targets=drive_targets, owner=(binding or {}).get("pool_id", "").partition(":")[2], **scan_kw,
            )
        except (CD.DriveAuthError, CDS.DriveSyncError, OSError, ValueError) as exc:
            if not quiet:
                print(f"[labmon] Google Drive 占用扫描失败：{provider.redact(str(exc))}，沿用上次缓存", file=sys.stderr)
            scan_res = None
        if rotated:
            return out
        if scan_res is not None:
            cache_all[cache_key] = {
                "live_bytes": live_b,
                "scanned_at": round(t, 3),
                "pool_root": norm_pool_root,
                "targets_sig": targets_sig,
                "scan": scan_res,
            }
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                save_json(cache_path, cache_all)
            except OSError:
                pass
    if scan_res is None and cached_scan is not None:
        scan_res = dict(cached_scan)
        if trashed_b is not None:
            scan_res["trashed_gb"] = round(trashed_b / GIB, 3)
        if isinstance(scan_res.get("pool_summary"), dict):
            scan_res["pool_summary"] = CD.apply_pool_membership(
                scan_res["pool_summary"], pool_members, trashed_bytes=trashed_b,
            )
    if scan_res is not None:
        out["scan"] = scan_res
    return out


def drive_cleanup_cli(
    *,
    colab_bin: str | None = None,
    colab_auth: str | None = None,
    auth_provider: Any = None,
    opener: Any = None,
    timeout: float = DRIVE_CLEANUP_TIMEOUT_S,
) -> int:
    """本机 CLI `labmon colab drive-cleanup`（#768/#1239）：纯 Python Drive v3 清空个人 Google Drive 回收站，
    成功后自动调用 `sync_colab_usage()` 刷新看板额度。全程纯本机执行，绝不上传 Google 凭据。"""
    from . import colab_drive as CD
    from . import colab_drive_sync as CDS

    provider = auth_provider if auth_provider is not None else CD.DriveAuthProvider(opener=opener)
    try:
        auth = provider.local_auth(force_refresh=False)
        client = CDS.DriveV3Client(
            access_token=str(auth["access_token"]),
            root_folder_id=str(auth.get("root_folder_id") or ""),
            team_drive=str(auth.get("team_drive") or ""),
            token_provider=provider.make_token_provider(),
            timeout=int(max(5.0, float(timeout))),
            sleep=provider._sleep,
            opener=opener or provider._opener or CD._LocalDriveOpener(provider),
        )
        client.empty_trash()
    except (CD.DriveAuthError, CDS.DriveSyncError, OSError, ValueError) as exc:
        print(f"[labmon] 清空 Google Drive 回收站失败：{provider.redact(str(exc))}", file=sys.stderr)
        return 3
    print("[labmon] 已清空 Google Drive 回收站，正在同步最新额度…")
    return sync_colab_usage(colab_bin=colab_bin, colab_auth=colab_auth)


def colab_subscription_cli(
    *,
    grant_day: int | None = None,
    monthly_cu: float | None = None,
    start_date: str | None = None,
    clear: bool = False,
) -> int:
    """本机 CLI `labmon colab subscription`：查看、设置或清除个人 Colab 月度订阅参数（#742）。"""
    from . import client

    try:
        if clear:
            resp = client.call("POST", "/api/ephemeral/colab", {"subscription": None})
            print("[labmon] 已清除个人 Colab 月度订阅配置，已回退原批次账/手动到期日模式。")
            return 0
        if grant_day is not None or monthly_cu is not None or start_date is not None:
            if grant_day is None:
                print("[labmon] 设置订阅须提供 --grant-day（1–31）。", file=sys.stderr)
                return 2
            sub = _norm_subscription({"grant_day": grant_day, "monthly_cu": monthly_cu, "start_date": start_date}, compact=True)
            assert sub is not None
            patch = {k: v for k, v in sub.items() if v is not None}
            resp = client.call("POST", "/api/ephemeral/colab", {"subscription": patch})
            c = resp.get("colab") if isinstance(resp, dict) else {}
        else:
            c = client.call("GET", "/api/ephemeral/colab")
    except EphemeralError as e:
        print(f"[labmon] 参数错误：{e.msg}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"[labmon] 请求看板失败：{e}", file=sys.stderr)
        return 3

    sub = c.get("subscription") if isinstance(c, dict) else None
    if sub:
        sd = f"，首期 {sub['start_date']}" if sub.get("start_date") else ""
        if _subscription_mode(sub) == "monthly":
            sd += "，按月重置"
        mcu_txt = f"发放 {sub['monthly_cu']:g} CU" if sub.get("monthly_cu") is not None else "未填月度额度"
        print(f"[labmon] 当前 Colab 月度订阅：每月 {sub['grant_day']} 日{mcu_txt}{sd}")
    else:
        print("[labmon] 当前未配置 Colab 月度订阅（可用 --grant-day <1-31> [--monthly-cu <CU>] [--start-date YYYY-MM-DD] 设置）。")
    lots = (c.get("lots") or []) if isinstance(c, dict) else []
    for x in lots:
        gd = f"{x['grant_date']} 发放 · " if x.get("grant_date") else ""
        exp_lbl = "重置" if x.get("expiry_mode") == "monthly" else "到期"
        exp = f"{x['exp_date']} {exp_lbl}" if x.get("exp_date") else "到期日未填"
        tag = "（订阅）" if x.get("sub") else ("（额外/记账前）" if x.get("pre") else "（批次账）")
        print(f"  - {gd}{x['cu']:g} CU · {exp}{tag}")
    return 0


def sync_colab_usage(*, colab_bin: str | None = None, colab_config: str | None = None, colab_auth: str | None = None,
                     dry_run: bool = False,
                     after_stop: bool = False, quiet_drive: bool = False,
                     scan_drive: bool = False, pool_root: str | None = None,
                     pool_members: Iterable[str] | None = None) -> int:
    """本机 CLI `labmon colab sync`：调用 `colab usage` 并推送个人 CU 摘要到看板（绝不上传 Google 凭据）。
    本机已登录 Google Drive OAuth 时顺带经纯 Python Drive v3 推 Drive 额度（read_drive_quota，#700/#1239；quiet_drive 不打 Drive 的提示）。
    活跃数多于看板在线数时提示：平时提示用 `labmon colab relay` 补挂监控；after_stop（`labmon colab stop` 收尾，#675）提示逐个停掉多出来的。"""
    from . import client, colab_relay as CR

    try:
        exe = find_colab_bin(colab_bin)
    except FileNotFoundError as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 3
    try:
        usage_argv = CR.build_colab_argv(exe, "usage", colab_config=colab_config, colab_auth=colab_auth)
    except ValueError as e:
        print(f"[labmon] 参数无效：{e}", file=sys.stderr)
        return 2
    try:
        proc = CC.run(usage_argv, timeout=30, deadline=time.monotonic() + CC.READ_DEADLINE_S)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[labmon] 执行 `{exe} usage` 失败：{CC.diagnostic(str(e), command='usage')}", file=sys.stderr)
        return 3
    combined = "\n".join(x for x in (proc.stdout, proc.stderr) if x).strip()
    clean_out = CC.strip_traceback_frames(combined)
    if proc.returncode != 0:
        if _COLAB_AUTH_ERR_RE.search(clean_out):
            print(
                "[labmon] 本机 google-colab-cli 尚未登录 Google 账号或登录已过期。\n"
                "请先在本机终端执行 `colab usage` 完成 OAuth 登录后重试（看板绝不托管个人 Google 凭据）。",
                file=sys.stderr,
            )
            return 3
        print(f"[labmon] `{exe} usage` 退出码 {proc.returncode}：{CC.diagnostic(clean_out)}", file=sys.stderr)
        return 3
    parsed = parse_colab_usage(clean_out)
    if not parsed:
        if _COLAB_AUTH_ERR_RE.search(clean_out):
            print(
                "[labmon] 本机 google-colab-cli 尚未登录 Google 账号。请先执行 `colab usage` 登录后重试。",
                file=sys.stderr,
            )
            return 3
        print(
            "[labmon] 无法从 `colab usage` 输出中解析 Current balance / Usage rate / Active assignments。",
            file=sys.stderr,
        )
        return 3
    if "rate" not in parsed:
        balance = f" Current balance: {parsed['balance']:.2f} CU" if "balance" in parsed else ""
        print(
            "[labmon] 提示：未从 `colab usage` 输出中解析到消耗速率（CU/hr）；"
            "若当前无活跃实例可忽略，否则请在本机核对命令输出。" + balance,
            file=sys.stderr,
        )
    payload = dict(parsed)
    dq_kw: dict[str, Any] = {"quiet": quiet_drive}
    if scan_drive:
        dq_kw["scan"] = True
    if pool_root:
        from .colab_drive_setup import scan_binding
        dq_kw["pool_root"] = pool_root
        if binding := scan_binding(pool_root):
            dq_kw["binding"] = binding
    if pool_members is not None:
        dq_kw["pool_members"] = pool_members
    drive = read_drive_quota(**dq_kw)
    if drive:
        from . import colab_drive as CD
        owner = CD.local_pool_owner((drive.get("scan") or {}).get("pool_summary") or {})
        payload["drive"] = CD.preview_drive(drive, owner) if dry_run else drive
        payload = CD.fit_colab_payload_budget(payload, max_bytes=COLAB_MAX_BYTES, owner=owner)
    if dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    try:
        resp = client.call("POST", "/api/ephemeral/colab", payload)
    except client.Failed as e:
        print(f"[labmon] 同步个人 Colab 摘要失败：{e.msg}", file=sys.stderr)
        return 3
    except client.Unreachable as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 2
    parts = []
    if "balance" in parsed:
        parts.append(f"剩余 {parsed['balance']} CU")
    if "rate" in parsed:
        parts.append(f"当前速率 {parsed['rate']} CU/hr")
    if "active" in parsed:
        parts.append(f"活跃 {parsed['active']} 台")
    if drive and drive.get("free_gb") is not None:
        parts.append(f"Drive 剩 {drive['free_gb']:g} GiB")
    summary = "，".join(parts)
    print(f"[labmon] 已同步个人 Colab 摘要（{summary}）。")
    active = parsed.get("active")
    online_count = None
    if isinstance(resp, dict):
        raw_oc = resp.get("online_count")
        if raw_oc is None and isinstance(resp.get("colab"), dict):
            raw_oc = resp["colab"].get("online_count")
        if isinstance(raw_oc, int) and not isinstance(raw_oc, bool):
            online_count = raw_oc
    if isinstance(active, int) and not isinstance(active, bool) and online_count is not None and active > online_count:
        if after_stop:
            print(
                f"[labmon] 提示：还有 {active} 台活跃 Colab 实例，看板仅在线 {online_count} 台；"
                "多出来的若不是别的会话在用，按各自的会话逐个执行 labmon colab stop [--colab-config <PATH>] [--colab-auth <oauth2|adc>] -s <会话> 止损"
            )
        else:
            print(
                f"[labmon] 提示：当前检测到 {active} 台活跃 Colab 实例，看板仅在线 {online_count} 台；"
                "若训练已在跑但未接入监控，在本机执行："
                f"{COLAB_RELAY_HINT}"
            )
    return 0


class PeriodicSync:
    """本机长跑的 Colab 命令顺带同步 CU 余额（唯一实现，#700）：`labmon colab keepalive` 与 `labmon colab relay` 每轮核对到远端还在时调 tick，
    距上次满 COLAB_SYNC_EVERY_S 就跑一次 sync_colab_usage（不打 Drive 的提示），实例在烧 CU 时看板上的余额与速率不过时；失败只打提示。
    首次在启动后一个间隔（launch 上线时已同步过一次）。"""

    def __init__(self, colab_bin: str | None, *, colab_config: str | None = None,
                 colab_auth: str | None = None,
                 every: float = COLAB_SYNC_EVERY_S, clock: Callable[[], float] = time.monotonic) -> None:
        self.colab_bin, self.colab_config, self.colab_auth, self.every, self.clock = (
            colab_bin, colab_config, colab_auth, float(every), clock,
        )
        self.next = clock() + self.every

    def tick(self) -> bool:
        if self.clock() < self.next:
            return False
        self.next = self.clock() + self.every
        kw: dict[str, Any] = {"colab_bin": self.colab_bin, "quiet_drive": True}
        if self.colab_config is not None:
            kw["colab_config"] = self.colab_config
        if self.colab_auth is not None:
            kw["colab_auth"] = self.colab_auth
        sync_colab_usage(**kw)
        return True


def cleanup_cli(
    *,
    host_id: str | None = None,
    project: str | None = None,
    all_ended: bool = False,
    confirm_released: bool = False,
    instance_id: str | None = None,
) -> int:
    """本机 CLI `labmon colab cleanup`：复用 POST /api/ephemeral/cleanup 清理已结束临时主机记录（保留 usage.jsonl）。"""
    from . import client

    if confirm_released and (not host_id or not instance_id):
        print("[labmon] 使用 --confirm-released 时必须同时指定临时主机标识与 --instance-id。", file=sys.stderr)
        return 2
    if not host_id and not project and not all_ended:
        print("[labmon] 请指定要清理的临时主机标识，或使用 --project <项目ID> / --all 清理已结束记录。", file=sys.stderr)
        return 2
    payload: dict = {}
    if host_id:
        payload["host_id"] = host_id
    if project:
        payload["project"] = project
    if confirm_released:
        payload["confirm_released"] = True
    if instance_id:
        payload["instance_id"] = instance_id
    try:
        res = client.call("POST", "/api/ephemeral/cleanup", payload)
    except client.Failed as e:
        print(f"[labmon] 清理临时主机失败：{e.msg}", file=sys.stderr)
        return 3
    except client.Unreachable as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 2
    msg = res.get("msg") if isinstance(res, dict) else None
    print(f"[labmon] {msg or '已完成清理。'}")
    return 0


USAGE_DAYS_ALLOWED = frozenset({7, 30})


def _valid_cu_rate(val: object) -> float | None:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    x = float(val)
    return x if math.isfinite(x) and x >= 0.0 else None


def _merge_instance_cu_spans(spans: list[tuple[float, float, float | None]]) -> list[tuple[float, float, float | None]]:
    """对同一实例的 (start, end, cu_rate) 区间做扫描线去重，避免并发重叠任务重复计费 CU。"""
    if not spans:
        return []
    pts = sorted({p for s, e, _ in spans for p in (s, e)})
    out: list[tuple[float, float, float | None]] = []
    for a, b in zip(pts, pts[1:]):
        if b <= a:
            continue
        rates = [r for s, e, r in spans if s <= a and e >= b]
        if not rates:
            continue
        valid = [r for r in rates if r is not None]
        chosen = max(valid) if valid else None
        if out and out[-1][1] == a and out[-1][2] == chosen:
            out[-1] = (out[-1][0], b, chosen)
        else:
            out.append((a, b, chosen))
    return out


def _usage_days(t: float, days: int) -> tuple[_Buckets, list[dict]]:
    today = datetime.datetime.fromtimestamp(t).date()
    start_day = today - datetime.timedelta(days=days - 1)
    buckets: _Buckets = []
    daily: list[dict] = []
    for i in range(days):
        d = start_day + datetime.timedelta(days=i)
        next_d = d + datetime.timedelta(days=1)
        # naive datetime.timestamp() 经本地 mktime 按各日期当天的本地时区规则（含夏令时切换）换算午夜边界
        d0 = datetime.datetime(d.year, d.month, d.day).timestamp()
        d1_ts = datetime.datetime(next_d.year, next_d.month, next_d.day).timestamp()
        ds = d.strftime("%Y-%m-%d")
        lb = d.strftime("%m-%d")
        buckets.append((d0, d1_ts, ds, lb))
        daily.append({"date": ds, "label": lb, "gpu_hours": 0.0, "cu": 0.0, "unrated_hours": 0.0, "jobs": 0})
    return buckets, daily


def _usage_spans(allowed_projects: set[str] | None, win_start: float, win_end: float) -> tuple[list[_Span], dict[str, tuple[int, str]]]:
    # 1) 收齐窗口内的任务区间：(s0, e1, 卡数, cu_rate, 状态, 实例名, accel, 内存上限, 项目)
    spans: list[_Span] = []
    for hid, r in DB.query_usage(ephemeral_only=True, ephemeral_queue=EPHEMERAL_QUEUE, projects=allowed_projects, since_t=win_start):
        pid = str(r.get("p") or "").strip()
        if not pid or (allowed_projects is not None and pid not in allowed_projects):
            continue
        s_raw, e_raw = r.get("s"), r.get("t")
        if isinstance(s_raw, bool) or isinstance(e_raw, bool) or not isinstance(s_raw, (int, float)) or not isinstance(e_raw, (int, float)):
            continue
        ngpu = r.get("ngpu")
        if isinstance(ngpu, bool) or not isinstance(ngpu, int) or ngpu < 0:
            ngpu = len(r.get("g") or [])
        mem_gb = r.get("mem_gb")
        mem_gb = float(mem_gb) if isinstance(mem_gb, (int, float)) and not isinstance(mem_gb, bool) and mem_gb > 0 else None
        spans.append((float(s_raw), float(e_raw), ngpu, _valid_cu_rate(r.get("cu_rate")), str(r.get("st") or "done"),
                      hid, str(r.get("accel") or "").strip(), mem_gb, pid))
    # 当前在线实例的实时任务（在线台数也按规格数，只数看的人有权看的项目）
    with _locked():
        live_recs = [rec for rec in _load_all_unlocked() if rec.get("state") == "online"]
    live_by_spec: dict[str, tuple[int, str]] = {}
    for rec in live_recs:
        pid = str(rec.get("project") or "").strip()
        if not pid or (allowed_projects is not None and pid not in allowed_projects):
            continue
        sp = rec_spec(rec)
        live_by_spec[sp] = (live_by_spec.get(sp, (0, ""))[0] + 1, rec_accel(rec))
        for j in rec.get("jobs") or []:
            if j.get("status") != "running":
                continue
            s_raw = j.get("start_ts")
            s0 = float(s_raw) if isinstance(s_raw, (int, float)) and not isinstance(s_raw, bool) else win_end
            spans.append((s0, win_end, len(j.get("gpus") or []), _valid_cu_rate(rec.get("cu_rate")), "running",
                          str(rec.get("host_id") or ""), rec_accel(rec), rec_mem_gb(rec), pid))
    return spans, live_by_spec


def _blank_usage_spec(spec: str, accel: str) -> dict:
    return {"spec": spec, "accel": accel, "gpu_hours": 0.0, "hours": 0.0, "cu": 0.0, "unrated_hours": 0.0,
            "jobs_done": 0, "jobs_failed": 0, "jobs_running": 0, "last_active": 0.0, "projects": {}}


def _usage_project(item: dict, pid: str) -> dict:
    pj = item["projects"].get(pid)
    if pj is None:
        pj = item["projects"][pid] = {"id": pid, "hours": 0.0, "gpu_hours": 0.0, "cu": 0.0, "unrated_hours": 0.0, "jobs": 0}
    return pj


def _usage_by_spec(spans: list[_Span], win_start: float, win_end: float, days: int, buckets: _Buckets,
                   daily: list[dict]) -> tuple[dict[str, dict], _UnionSpans, float, int, int, int]:
    # 2) 缺内存的行归到哪组：同一 accel 报了内存的全是高内存才并入高内存
    tiers: dict[str, set[bool]] = {}
    for x in spans:
        if x[7] is not None:
            tiers.setdefault(spec_of(x[6]), set()).add(x[7] >= HIGH_RAM_GB)

    def _spec(accel: str, mem_gb: float | None) -> str:
        if mem_gb is None and tiers.get(spec_of(accel)) == {True}:
            return spec_of(accel, HIGH_RAM_GB)
        return spec_of(accel, mem_gb)

    total_gpu_h = 0.0
    jobs_done = jobs_failed = jobs_running = 0
    by_spec: dict[str, dict] = {}
    union_spans: _UnionSpans = {}
    st_key = {"done": "jobs_done", "failed": "jobs_failed", "running": "jobs_running"}

    for s0, e1, cards, cu_rate, st, hid, accel, mem_gb, pid in spans:
        if e1 < s0:
            s0 = e1
        if e1 < win_start or s0 > win_end:
            continue
        cs, ce = max(s0, win_start), min(e1, win_end)
        n_cards = max(0, cards)
        gpu_h = max(0.0, ce - cs) / 3600.0 * n_cards
        total_gpu_h += gpu_h
        if st == "done":
            jobs_done += 1
        elif st == "failed":
            jobs_failed += 1
        elif st == "running":
            jobs_running += 1
        end_idx = days - 1
        for idx, (d0, d1_ts, _, _) in enumerate(buckets):
            if d0 <= ce < d1_ts:
                end_idx = idx
            if n_cards > 0:
                ov = min(ce, d1_ts) - max(cs, d0)
                if ov > 0:
                    daily[idx]["gpu_hours"] += (ov / 3600.0) * n_cards
        daily[end_idx]["jobs"] += 1

        spec = _spec(accel, mem_gb)
        item = by_spec.get(spec)
        if item is None:
            item = by_spec[spec] = _blank_usage_spec(spec, accel)
        item["gpu_hours"] += gpu_h
        if st in st_key:
            item[st_key[st]] += 1
        item["last_active"] = max(item["last_active"], ce)
        pj = _usage_project(item, pid)
        pj["gpu_hours"] += gpu_h
        pj["jobs"] += 1
        if ce > cs:
            union_spans.setdefault((spec, hid, pid), []).append((cs, ce, cu_rate))
    return by_spec, union_spans, total_gpu_h, jobs_done, jobs_failed, jobs_running


def _usage_costs(by_spec: dict[str, dict], union_spans: _UnionSpans, buckets: _Buckets, daily: list[dict]) -> tuple[float, float]:
    total_cu = 0.0
    unrated_h = 0.0
    # 3) 时长与 CU：同一实例同一项目的运行区间取并集（并发任务不重复计），再记到规格、项目与每日
    for (spec, _hid, pid), xs in union_spans.items():
        item = by_spec[spec]
        pj = _usage_project(item, pid)
        for a, b, rate in _merge_instance_cu_spans(xs):
            seg_h = (b - a) / 3600.0
            item["hours"] += seg_h
            pj["hours"] += seg_h
            if rate is not None:
                total_cu += seg_h * rate
                item["cu"] += seg_h * rate
                pj["cu"] += seg_h * rate
            else:
                unrated_h += seg_h
                item["unrated_hours"] += seg_h
                pj["unrated_hours"] += seg_h
            for idx, (d0, d1_ts, _, _) in enumerate(buckets):
                ov = min(b, d1_ts) - max(a, d0)
                if ov > 0:
                    dh = ov / 3600.0
                    if rate is not None:
                        daily[idx]["cu"] += dh * rate
                    else:
                        daily[idx]["unrated_hours"] += dh
    return total_cu, unrated_h


def usage_summary(who: Actor, *, days: int = 7, now: float | None = None) -> dict:
    """聚合近 days（7 或 30）天临时实例用量（#395、#677）：合并 SQLite usage 表中 queue == EPHEMERAL_QUEUE 的历史行与在线实时任务，
    严格按登录用户有权查看的项目过滤。明细按规格（spec_of）分组，不按实例名：抢卡随机分配、关掉的开不回来，实例名没有回看价值；
    每个规格给出被哪些项目用了多久、花了多少。纯 CPU 任务卡时为 0、时长照计；时长与 CU 按同一实例同一项目的运行区间并集算，
    避免并发任务重复计费；历史无 cu_rate 的单独计入 unrated_hours。
    缺内存上限的行（旧客户端、#677 前的用量行）：同一 accel 在窗口里报了内存的行全是高内存时并入高内存那组，否则归不带后缀的那组。"""
    from . import users as U

    if isinstance(days, bool) or days not in USAGE_DAYS_ALLOWED:
        raise EphemeralError(400, "days 只接受 7 或 30")
    t = float(time.time() if now is None else now)
    is_admin = getattr(who, "role", None) == "admin"
    allowed_projects = set(U.visible_project_owners(cast(U.Ident, who), include_unowned=is_admin, panoramic=True))

    buckets, daily = _usage_days(t, days)
    win_start = buckets[0][0]
    win_end = t
    spans, live_by_spec = _usage_spans(allowed_projects, win_start, win_end)
    by_spec, union_spans, total_gpu_h, jobs_done, jobs_failed, jobs_running = _usage_by_spec(
        spans, win_start, win_end, days, buckets, daily,
    )
    total_cu, unrated_h = _usage_costs(by_spec, union_spans, buckets, daily)

    for sp, (_n, accel) in live_by_spec.items():      # 在线但还没跑任务（准备中、待交棒）的规格也列出来
        if sp not in by_spec:
            by_spec[sp] = dict(_blank_usage_spec(sp, accel), last_active=win_end)

    for b in daily:
        b["gpu_hours"] = round(b["gpu_hours"], 2)
        b["cu"] = round(b["cu"], 2)
        b["unrated_hours"] = round(b["unrated_hours"], 2)

    r2 = lambda v: round(v, 2)  # noqa: E731
    specs = []
    for item in sorted(by_spec.values(), key=lambda x: (-x["cu"], -x["hours"], x["spec"])):
        specs.append({
            "spec": item["spec"], "accel": item["accel"],
            "hours": r2(item["hours"]), "gpu_hours": r2(item["gpu_hours"]),
            "cu": r2(item["cu"]), "unrated_hours": r2(item["unrated_hours"]),
            "jobs_done": item["jobs_done"], "jobs_failed": item["jobs_failed"], "jobs_running": item["jobs_running"],
            "online": live_by_spec.get(item["spec"], (0, ""))[0],
            "last_active": round(item["last_active"]),
            "projects": [{**pj, "hours": r2(pj["hours"]), "gpu_hours": r2(pj["gpu_hours"]), "cu": r2(pj["cu"]),
                          "unrated_hours": r2(pj["unrated_hours"])}
                         for pj in sorted(item["projects"].values(), key=lambda p: (-p["cu"], -p["hours"], p["id"]))],
        })

    return {
        "days": days,
        "since": round(win_start),
        "until": round(win_end),
        "total_hours": r2(sum(x["hours"] for x in by_spec.values())),
        "total_gpu_hours": r2(total_gpu_h),
        "total_cu": r2(total_cu),
        "unrated_hours": r2(unrated_h),
        "jobs_done": jobs_done,
        "jobs_failed": jobs_failed,
        "jobs_running": jobs_running,
        "daily": daily,
        "specs": specs,
    }
