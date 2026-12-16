"""统一 Colab 池模型与 SQLite v5 原生队列底座（唯一实现，#1169）。

核心设计：
- 个人 Colab 与多人共享 Colab 池统一为单一概念 `colab:<owner>`：
  默认 `[owner]` 为 1 人池，池主可自由增删任意多位互信成员（无 2 人上限）；
- 池定义、成员关系、原生队列（0 台在线 VM 可完整读写）、执行尝试（attempt_id）、
  卡槽租约与按人 CU 整数守恒拆账统一落盘至 labmon.db Schema v5；
- 首次读写时在主节点自动将存量 `ephemeral/users/<user>.json` 无损迁入对应 1 人池，
  源指纹同事务落盘防重复合并，事务提交后复核主节点与文件身份再改名为 `*.migrated`；
- 池级 Drive 摘要预留 `shared`（公共资产字节数）、`by_user`（`users/<user>/` 字节数与 `in_pool` 离池标记）
  及 `trash`（回收站字节数），供后续 Drive 同步与前端占比条复用；
- 对象级权限收口：池主管成员与配置；仅池成员可查看与提交，非成员（含非成员管理员）一律 403 防枚举。
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import random
import re
import secrets
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Sequence, cast

from . import fleetgrab as FG
from . import lease as LS
from . import projects as PJ
from . import store as DB
from . import util
from .config import GIB
from .records import log_events
from .state import file_sig, load_json, read_rows_since, state_dir
from .worker import ops as WOPS
from .worker import pure as WP

if TYPE_CHECKING:
    from .config import Actor

COLAB_POOL_PREFIX = "colab:"
USER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
COLAB_POOL_RE = re.compile(r"^colab:[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

DEFAULT_MAX_CONCURRENT = 1
MAX_CONCURRENT_LIMIT = 16
DEFAULT_TIMEOUT_MIN = 360
MAX_TIMEOUT_MIN = 1440
DEFAULT_IDLE_RELEASE_S = 300
MAX_IDLE_RELEASE_S = 3600
LABEL_MAX = 60
GPU_ORDER_MAX = 16
DRIVE_SUMMARY_MAX_BYTES = 8192
DRIVE_BYTES_MAX = 1 << 62
LOG_MAX_BYTES = 64 * 1024
CU_UNIT_SCALE = 10000
CU_LEDGER_NOTE = "按余额差分与区间实测权重整数守恒估算，不与任务用量历史重复累计"

CU_LEDGER_KINDS = frozenset({"pool_job", "pool_idle", "personal", "external"})
JOB_STATUSES = frozenset({"queued", "running", "stopping", "done", "failed", "killed", "verify"})
UNFINISHED_STATUSES = frozenset({"queued", "running", "stopping", "verify"})
LEASE_ACTIVE_STATES = frozenset({"active", "releasing"})
LEASE_ALL_STATES = frozenset({"active", "releasing", "released", "expired"})
KILL_STAGE_LABELS: dict[str, str] = {
    "accepted": "停止已受理",
    "exited": "进程已退",
    "cleaned": "收尾完成",
    "released": "释卡已确认",
}
LOG_MAX_LINES = 1000
_UNSET_BAL = object()

_LEGACY_COLAB_KEYS = frozenset({
    "balance", "rate", "active", "updated", "expire_at", "subscription",
    "last_ended_at", "active_at", "over_since", "over_project", "drive", "ledger",
    "drive_summary", "balance_updated", "metrics_updated",
})
_SHARED_PROVIDER_KEYS = ("balance", "rate", "active", "expire_at", "updated", "balance_updated", "metrics_updated")

_MIGRATE_LOCK = threading.Lock()
_MIGRATED_DIR_SIG: dict[str, tuple[int, int, int] | None] = {}
_MEM_WM_LOCK = threading.Lock()
_MEM_WATERMARKS: dict[tuple[str, str], dict[str, Any]] = {}
_DENIED_MSG = "无权访问该 Colab 池或池不存在"


def _mem_watermark(pid: str | None) -> dict[str, Any]:
    """读取进程内采样水位线缓存（稳定在线心跳零 SQLite 写盘时仍拦截迟到空快照，P2-V01）。"""
    if not pid:
        return {}
    key = (str(state_dir()), str(pid))
    with _MEM_WM_LOCK:
        cur = _MEM_WATERMARKS.get(key)
        return dict(cur) if cur else {}


def _persisted_provider_watermark(pid: str | None) -> dict[str, Any]:
    """读取持久化在磁盘的 Provider 状态文件采样水位线（看板重启后不回退，同时维持稳定心跳零 SQLite 写盘，P0-N01）。"""
    if not pid:
        return {}
    try:
        from . import agent as AG
        st = AG.provider_status(pid)
    except Exception:  # noqa: BLE001 — 严格读盘由上层入口把关，辅助水印读失败回退空
        return {}
    raw_obs = st.get("observed_at")
    obs = float(raw_obs) if isinstance(raw_obs, (int, float)) and not isinstance(raw_obs, bool) and float(raw_obs) > 0 else 0.0
    sseq = int(st.get("sample_seq") or 0)
    if obs <= 0.0 and sseq <= 0:
        return {}
    return {
        "last_consumed_snapshot_seq": int(st.get("snapshot_seq") or 0),
        "last_observed_at": obs,
        "last_sample_seq": sseq,
        "last_sample_provider": str(st.get("provider_id") or "").strip() or None,
        "last_sample_boot": str(st.get("boot_id") or "").strip() or None,
        "sample_key": str(st.get("sample_key") or "").strip() or None,
        "seen_samples": list(st.get("seen_samples") or []),
    }


def _norm_provider_baseline(raw: object) -> dict[str, Any]:
    """归一化供给侧同源逻辑基线 {boot_id, sample_seq, observed_at}（绝不混入看板墙钟，P1-2）。"""
    if isinstance(raw, Mapping):
        bid = str(raw.get("boot_id") or "").strip()[:40] or None
        raw_seq = raw.get("sample_seq")
        sseq = int(raw_seq) if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq > 0 else 0
        raw_obs = raw.get("observed_at")
        obs = round(float(raw_obs), 6) if isinstance(raw_obs, (int, float)) and not isinstance(raw_obs, bool) and float(raw_obs) > 0 else 0.0
        return {"boot_id": bid, "sample_seq": sseq, "observed_at": obs}
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and float(raw) > 0:
        return {"boot_id": None, "sample_seq": 0, "observed_at": round(float(raw), 6)}
    return {"boot_id": None, "sample_seq": 0, "observed_at": 0.0}


def _has_provider_baseline(base: Mapping[str, Any] | None) -> bool:
    b = _norm_provider_baseline(base)
    return bool(int(b["sample_seq"]) > 0 or float(b["observed_at"]) > 0.0)


def _merge_provider_baseline(prev: object, nxt: object) -> dict[str, Any]:
    """合并两个供给侧同源基线：同 boot_id 取最大 (sample_seq, observed_at)，新 boot_id 取代旧代次。"""
    a = _norm_provider_baseline(prev)
    b = _norm_provider_baseline(nxt)
    a_has = bool(a["boot_id"] or a["sample_seq"] > 0 or a["observed_at"] > 0.0)
    b_has = bool(b["boot_id"] or b["sample_seq"] > 0 or b["observed_at"] > 0.0)
    if not b_has:
        return a
    if not a_has:
        return b
    if a["boot_id"] and b["boot_id"] and a["boot_id"] != b["boot_id"]:
        return b
    return {
        "boot_id": b["boot_id"] or a["boot_id"],
        "sample_seq": max(int(a["sample_seq"]), int(b["sample_seq"])),
        "observed_at": round(max(float(a["observed_at"]), float(b["observed_at"])), 6),
    }


def _provider_sample_baseline(
    pid: str | None,
    grab: Mapping[str, Any],
    *,
    boot_id: str | None = None,
    sample_seq: int | None = None,
    observed_at: float | None = None,
) -> dict[str, Any]:
    """汇总当前已知的供给侧同源基线（仅取供给侧自身汇报过的 boot_id / sample_seq / observed_at，零看板墙钟）。"""
    base = _norm_provider_baseline(None)
    for src in (grab, _mem_watermark(pid), _persisted_provider_watermark(pid)):
        if not isinstance(src, Mapping):
            continue
        sb = {
            "boot_id": str(src.get("last_sample_boot") or "").strip()[:40] or None,
            "sample_seq": int(src.get("last_sample_seq") or 0),
            "observed_at": float(src.get("last_observed_at") or 0.0),
        }
        base = _merge_provider_baseline(base, sb)
    explicit = _norm_provider_baseline({
        "boot_id": boot_id,
        "sample_seq": sample_seq,
        "observed_at": observed_at,
    })
    return _merge_provider_baseline(base, explicit)


def _ack_provider_baseline(pid: str | None, grab: Mapping[str, Any], body: Mapping[str, Any] | None) -> dict[str, Any]:
    """从非 sessions ACK 中提取供给侧附带的同源坐标并与三源水位合并。"""
    if not isinstance(body, Mapping):
        return _provider_sample_baseline(pid, grab)
    raw_bid = body.get("provider_boot_id") or body.get("boot_id")
    raw_seq = body.get("provider_sample_seq") if "provider_sample_seq" in body else body.get("sample_seq")
    raw_obs = body.get("provider_observed_at") if "provider_observed_at" in body else body.get("observed_at")
    return _provider_sample_baseline(
        pid,
        grab,
        boot_id=str(raw_bid).strip()[:40] if isinstance(raw_bid, str) and raw_bid.strip() else None,
        sample_seq=int(raw_seq) if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq > 0 else None,
        observed_at=float(raw_obs) if isinstance(raw_obs, (int, float)) and not isinstance(raw_obs, bool) and float(raw_obs) > 0 else None,
    )


def _is_sample_after_provider_baseline(
    base: Mapping[str, Any] | None,
    *,
    boot_id: str | None,
    sample_seq: int | None,
    observed_at: float | None,
    reconciled: bool = True,
) -> bool:
    """判断一次供给侧快照是否严格晚于给定供给侧同源基线（纯同源因果，彻底杜绝跨机墙钟比较，P1-2）。"""
    b = _norm_provider_baseline(base)
    b_boot = b.get("boot_id")
    b_seq = int(b.get("sample_seq") or 0)
    b_obs = float(b.get("observed_at") or 0.0)
    c_boot = str(boot_id or "").strip()[:40] or None
    c_seq = int(sample_seq) if isinstance(sample_seq, int) and not isinstance(sample_seq, bool) and sample_seq > 0 else 0
    c_obs = float(observed_at) if isinstance(observed_at, (int, float)) and not isinstance(observed_at, bool) and float(observed_at) > 0 else 0.0
    if b_boot and c_boot and b_boot != c_boot:
        return bool(reconciled and (c_seq > 0 or c_obs > 0.0))
    if b_seq > 0:
        if c_seq > 0:
            if c_seq <= b_seq:
                return False
            if b_obs > 0.0 and c_obs > 0.0 and c_obs < b_obs:
                return False
            return True
        # 仅当对方未带 sample_seq 时退回同源供给侧 observed_at 比较
        return bool(b_obs > 0.0 and c_obs > b_obs)
    if b_obs > 0.0:
        return bool(c_obs > b_obs)
    return False


def _is_sample_before_provider_baseline(
    base: Mapping[str, Any] | None,
    *,
    boot_id: str | None,
    sample_seq: int | None,
    observed_at: float | None,
) -> bool:
    """判断快照是否严格早于热卡诞生时的供给侧同源基线（同 boot_id 下序号或同源时钟倒退）。"""
    b = _norm_provider_baseline(base)
    b_boot = b.get("boot_id")
    b_seq = int(b.get("sample_seq") or 0)
    b_obs = float(b.get("observed_at") or 0.0)
    c_boot = str(boot_id or "").strip()[:40] or None
    if b_boot and c_boot and b_boot != c_boot:
        return False
    c_seq = int(sample_seq) if isinstance(sample_seq, int) and not isinstance(sample_seq, bool) and sample_seq > 0 else 0
    c_obs = float(observed_at) if isinstance(observed_at, (int, float)) and not isinstance(observed_at, bool) and float(observed_at) > 0 else 0.0
    if b_seq > 0 and c_seq > 0:
        return c_seq < b_seq
    if b_obs > 0.0 and c_obs > 0.0:
        return c_obs < b_obs
    return False


def _mark_session_stopped_in_tx(
    grab: dict[str, Any],
    sname: str,
    now: float,
    *,
    pid: str | None = None,
    stop_base: Mapping[str, Any] | None = None,
) -> None:
    """记录已确认停止会话的同源供给侧基线墓碑，阻止停卡前迟到 sessions ACK 复活已删热卡（P1-V10 / P1-2）。"""
    sn = str(sname or "").strip()
    if not sn:
        return
    base = _norm_provider_baseline(stop_base) if stop_base is not None else _provider_sample_baseline(pid, grab)
    entry = {**base, "marked_at": round(float(now), 3)}
    rs = grab.setdefault("recently_stopped", {})
    rs[sn] = entry
    if len(rs) > 64:
        def _sort_key(kv: tuple[str, Any]) -> float:
            v = kv[1]
            if isinstance(v, Mapping):
                return float(v.get("marked_at") or v.get("observed_at") or 0.0)
            return float(v or 0.0)
        ordered = sorted(rs.items(), key=_sort_key)
        grab["recently_stopped"] = dict(ordered[-64:])


def _same_sample_stream(src: Mapping[str, Any], provider_id: str | None, boot_id: str | None) -> bool:
    """判断水位来源与当前采样是否属于同一 (provider_id, boot_id) 供给侧会话流（跨重启/换机换 boot_id 后重置时钟流）。"""
    last_prov = str(src.get("last_sample_provider") or "").strip()
    last_boot = str(src.get("last_sample_boot") or "").strip()
    return (
        (not provider_id or not last_prov or str(provider_id) == last_prov)
        and (not boot_id or not last_boot or str(boot_id) == last_boot)
    )


def _update_mem_watermark(
    pid: str | None,
    *,
    snapshot_seq: int | None = None,
    observed_at: float | None = None,
    sample_seq: int | None = None,
    provider_id: str | None = None,
    boot_id: str | None = None,
) -> None:
    if not pid:
        return
    key = (str(state_dir()), str(pid))
    with _MEM_WM_LOCK:
        cur = _MEM_WATERMARKS.setdefault(key, {
            "last_consumed_snapshot_seq": 0,
            "last_observed_at": 0.0,
            "last_sample_seq": 0,
            "last_sample_provider": None,
            "last_sample_boot": None,
        })
        same_stream = _same_sample_stream(cur, provider_id, boot_id)
        if snapshot_seq is not None and int(snapshot_seq) > int(cur.get("last_consumed_snapshot_seq") or 0):
            cur["last_consumed_snapshot_seq"] = int(snapshot_seq)
        if observed_at is not None and (not same_stream or float(observed_at) > float(cur.get("last_observed_at") or 0.0)):
            cur["last_observed_at"] = round(float(observed_at), 6)
        if sample_seq is not None and int(sample_seq) > 0:
            if not same_stream or int(sample_seq) > int(cur.get("last_sample_seq") or 0):
                cur["last_sample_seq"] = int(sample_seq)
        elif not same_stream:
            cur["last_sample_seq"] = 0
        if not same_stream or not cur.get("last_sample_provider"):
            if provider_id:
                cur["last_sample_provider"] = str(provider_id)
        if not same_stream or not cur.get("last_sample_boot"):
            if boot_id:
                cur["last_sample_boot"] = str(boot_id)


class ColabPoolError(Exception):
    """Colab 池配置、权限或原生队列操作错误，附带 HTTP 状态码。"""

    def __init__(self, code: int, msg: str) -> None:
        super().__init__(msg)
        self.code = int(code)
        self.msg = str(msg)


# ==============================================================================
# 标识符解析与基础校验
# ==============================================================================

def _max_batch_lines() -> int:
    from . import queuectl as QCTL
    return int(QCTL.MAX_BATCH_LINES)


def _cu_grant_tol() -> float:
    from . import ephemeral as EP
    return float(EP.CU_GRANT_TOL)


def is_colab_pool_entry(hid: object) -> bool:
    """判断入口字符串是否以 colab: 开头（供 config.is_entry 统一识别）。"""
    return isinstance(hid, str) and hid.startswith(COLAB_POOL_PREFIX)


def is_colab_pool_id(hid: object) -> bool:
    """判断字符串是否为合法的 colab:<owner> 池标识。"""
    return isinstance(hid, str) and bool(COLAB_POOL_RE.fullmatch(hid))


def colab_pool_owner(hid: object) -> str | None:
    """从 colab:<owner> 提取 owner 部分，非法返回 None。"""
    if not is_colab_pool_id(hid):
        return None
    return cast(str, hid)[len(COLAB_POOL_PREFIX):]


def colab_pool_id(owner: str) -> str:
    """按账号名构造规范化 Colab 池 ID（colab:<owner_lower>）。"""
    if not isinstance(owner, str) or not USER_ID_RE.fullmatch(owner.strip()):
        raise ColabPoolError(400, f"Colab 池主账号名不合法：{owner!r}")
    return f"{COLAB_POOL_PREFIX}{owner.strip().lower()}"


def canonical_pool_id(hid: object) -> str:
    """校验并规范化 colab:<owner> 入口字符串，非法抛 400。"""
    if not isinstance(hid, str) or not is_colab_pool_id(hid.strip()):
        raise ColabPoolError(400, f"Colab 池标识格式不对：{hid!r}（应为 colab:<账号名>）")
    s = hid.strip()
    return f"{COLAB_POOL_PREFIX}{s[len(COLAB_POOL_PREFIX):].lower()}"


def split_colab_target(raw: object) -> tuple[str, str | None]:
    """统一拆分 Colab 池目标（支持 colab:<owner> 与 colab:<owner>:<jobs> 消歧格式，P2-3）。"""
    if not isinstance(raw, str):
        raise ColabPoolError(400, f"Colab 池标识格式不对：{raw!r}")
    s = raw.strip()
    if not is_colab_pool_entry(s):
        raise ColabPoolError(400, f"Colab 池标识格式不对：{raw!r}")
    parts = s.split(":", 2)
    pool_raw = f"{parts[0]}:{parts[1]}" if len(parts) >= 2 else s
    pool_id = canonical_pool_id(pool_raw)
    jobs_part: str | None = None
    if len(parts) == 3:
        jp = parts[2].strip()
        if not jp:
            raise ColabPoolError(400, f"Colab 池目标缺少清单名：{raw!r}")
        jobs_part = jp
    return pool_id, jobs_part


def target_allowed(val: object, allowed_pools: set[str] | frozenset[str] | None) -> bool:
    """判断任意主机/车道/池标识是否允许在 allowed_pools 集合内访问（唯一实现，供 users 与 colabpool 共用，R4 P1-1）：
    - allowed_pools is None 或目标非 colab: 入口 → 放行；
    - colab: 入口统一经 split_colab_target 解析出 pool_id 并核对是否在 allowed_pools 中。"""
    if allowed_pools is None or not isinstance(val, str) or not val or not is_colab_pool_entry(val):
        return True
    try:
        cp_id, _jobs = split_colab_target(val)
    except ColabPoolError:
        return False
    return cp_id in allowed_pools


def _actor_name(who: Actor | str | None) -> str | None:
    if who is None:
        return None
    if isinstance(who, str):
        return who.strip() or None
    return getattr(who, "name", None) or None


def _canonical_user(name: str) -> str:
    """优先对齐 users.json 中的规范大小写账号名，不存在时保留原去空串。"""
    clean = name.strip()
    from . import users as U
    acc = U.account(clean)
    return acc["name"] if acc is not None else clean


def _legacy_users_dir() -> Path:
    return state_dir() / "ephemeral" / "users"


def _legacy_user_file(owner: str) -> Path:
    return _legacy_users_dir() / f"{owner}.json"


def _is_valid_legacy_colab_dict(raw: object) -> bool:
    return isinstance(raw, dict) and bool(set(raw.keys()) & _LEGACY_COLAB_KEYS)


def is_pending_legacy_colab_file(root: Path, p: Path) -> bool:
    """判断 p 是否为 overview/ephemeral/users/ 下尚未迁入 SQLite 的有效个人 Colab JSON（供 backup.py 使用）。"""
    try:
        parts = p.relative_to(root).parts
    except ValueError:
        return False
    if len(parts) != 4 or parts[:3] != ("overview", "ephemeral", "users"):
        return False
    name = parts[3]
    if not name.endswith(".json") or DB.is_migrated_file(name):
        return False
    stem = p.stem
    if not USER_ID_RE.fullmatch(stem):
        return False
    raw = load_json(p, None)
    return _is_valid_legacy_colab_dict(raw)


def _find_legacy_file(owner: str) -> Path | None:
    """按大小写无关定位存量 ephemeral/users/<owner>.json（跳过已迁移文件）。"""
    d = _legacy_users_dir()
    if not d.is_dir():
        return None
    direct = d / f"{owner}.json"
    if direct.is_file() and not DB.is_migrated_file(direct.name):
        return direct
    want = owner.lower()
    for p in sorted(d.glob("*.json")):
        if not DB.is_migrated_file(p.name) and p.stem.lower() == want and p.is_file():
            return p
    return None


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _json_loads_dict(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except ValueError:
        return {}


def _json_loads_list(raw: object) -> list[Any]:
    if not isinstance(raw, str) or not raw:
        return []
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else []
    except ValueError:
        return []


def _nonneg_int(val: object, label: str) -> int:
    """严格校验非负整数（拒绝 bool、浮点如 1.5、负数与溢出值）。"""
    if isinstance(val, bool) or not isinstance(val, int):
        raise ColabPoolError(400, f"{label} 须为非负整数")
    if val < 0 or val > DRIVE_BYTES_MAX:
        raise ColabPoolError(400, f"{label} 须为合法范围内的非负整数")
    return int(val)


def _finite_float(val: object, label: str, *, lo: float | None = None, hi: float | None = None, allow_none: bool = True) -> float | None:
    if val is None:
        if allow_none:
            return None
        raise ColabPoolError(400, f"缺少 {label}")
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ColabPoolError(400, f"{label} 须为数字")
    x = float(val)
    if not math.isfinite(x):
        raise ColabPoolError(400, f"{label} 须为有限数字")
    if lo is not None and x < lo:
        raise ColabPoolError(400, f"{label} 不能小于 {lo}")
    if hi is not None and x > hi:
        raise ColabPoolError(400, f"{label} 不能大于 {hi}")
    return x


def _clean_str(val: object, label: str, limit: int, *, required: bool = False) -> str | None:
    if val is None:
        if required:
            raise ColabPoolError(400, f"缺少 {label}")
        return None
    if not isinstance(val, str):
        raise ColabPoolError(400, f"{label} 须为字符串")
    if "\x00" in val or any(0xD800 <= ord(c) <= 0xDFFF for c in val):
        raise ColabPoolError(400, f"{label} 含非法字符")
    s = " ".join(val.replace("\r", "\n").splitlines()).strip()
    s = "".join(c for c in s if ord(c) >= 32)
    if required and not s:
        raise ColabPoolError(400, f"{label} 不能为空")
    if len(s) > limit:
        raise ColabPoolError(400, f"{label} 长度不能超过 {limit} 字符")
    return s or None


def _truncate_utf8_tail(text: str, max_bytes: int = LOG_MAX_BYTES) -> tuple[str, bool]:
    """按 UTF-8 字节上限截取尾部日志，避免截断多字节字符，返回 (sliced, truncated)。"""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, False
    tail = raw[-max_bytes:]
    # 跳过 UTF-8 续字节（10xxxxxx）
    i = 0
    while i < len(tail) and (tail[i] & 0xC0) == 0x80:
        i += 1
    return tail[i:].decode("utf-8", errors="replace"), True


# ==============================================================================
# 池级 Drive 按人聚合摘要结构（#1169 维护者修订 #2，供 #1172 / #1173 复用）
# ==============================================================================

def normalize_drive_summary(
    raw: object,
    members: Iterable[str],
    *,
    drive: Mapping[str, Any] | None = None,
    at: float | None = None,
) -> dict[str, Any]:
    """规整池级 Drive 摘要结构（唯一实现，#1169）：
    - `shared`：公共资产占用字节数（严格 int >= 0）；
    - `by_user`：`{user: {"bytes": int, "in_pool": bool}}`，用户名规范去重（防大小写重复），
      对象条目必含显式 `bytes`，`in_pool` 实时对照当前池成员集合计算（离池残留标 False）；
    - `trash`：回收站字节数（严格 int >= 0）；
    - `at`：采集时间戳（可选）。
    """
    member_lowers = {str(m).lower() for m in members if m}
    shared_b = 0
    trash_b = 0
    by_user: dict[str, dict[str, Any]] = {}
    seen_lowers: set[str] = set()
    ts_val: float | None = at

    if isinstance(raw, Mapping):
        if raw.get("shared") is not None:
            shared_b = _nonneg_int(raw["shared"], "drive_summary.shared")
        if raw.get("trash") is not None:
            trash_b = _nonneg_int(raw["trash"], "drive_summary.trash")
        if raw.get("at") is not None:
            ts_val = _finite_float(raw["at"], "drive_summary.at", lo=0.0)
        raw_bu = raw.get("by_user")
        if raw_bu is not None:
            if isinstance(raw_bu, Mapping):
                for uname, uval in raw_bu.items():
                    if not isinstance(uname, str) or not USER_ID_RE.fullmatch(uname.strip()):
                        raise ColabPoolError(400, f"drive_summary.by_user 用户名不合法：{uname!r}")
                    uk_norm = _canonical_user(uname.strip())
                    lk = uk_norm.lower()
                    if lk in seen_lowers:
                        raise ColabPoolError(400, f"drive_summary.by_user 存在重复用户名：{uname.strip()}")
                    seen_lowers.add(lk)
                    if isinstance(uval, Mapping):
                        if "bytes" not in uval or uval["bytes"] is None:
                            raise ColabPoolError(400, f"drive_summary.by_user.{uk_norm} 缺少 bytes 字段")
                        ub = _nonneg_int(uval["bytes"], f"drive_summary.by_user.{uk_norm}.bytes")
                    else:
                        ub = _nonneg_int(uval, f"drive_summary.by_user.{uk_norm}")
                    by_user[uk_norm] = {"bytes": ub, "in_pool": lk in member_lowers}
            elif isinstance(raw_bu, list):
                for item in raw_bu:
                    if not isinstance(item, Mapping):
                        raise ColabPoolError(400, "drive_summary.by_user 列表项须为对象")
                    uname = item.get("user")
                    if not isinstance(uname, str) or not USER_ID_RE.fullmatch(uname.strip()):
                        raise ColabPoolError(400, f"drive_summary.by_user 用户名不合法：{uname!r}")
                    uk_norm = _canonical_user(uname.strip())
                    lk = uk_norm.lower()
                    if lk in seen_lowers:
                        raise ColabPoolError(400, f"drive_summary.by_user 存在重复用户名：{uname.strip()}")
                    seen_lowers.add(lk)
                    if "bytes" not in item or item["bytes"] is None:
                        raise ColabPoolError(400, f"drive_summary.by_user.{uk_norm} 缺少 bytes 字段")
                    ub = _nonneg_int(item["bytes"], f"drive_summary.by_user.{uk_norm}.bytes")
                    by_user[uk_norm] = {"bytes": ub, "in_pool": lk in member_lowers}
            else:
                raise ColabPoolError(400, "drive_summary.by_user 须为对象或列表")
    elif raw is not None:
        raise ColabPoolError(400, "drive_summary 须为对象或 null")

    if raw is None and isinstance(drive, Mapping):
        t_gb = drive.get("trash_gb")
        if isinstance(t_gb, (int, float)) and not isinstance(t_gb, bool) and math.isfinite(float(t_gb)) and t_gb >= 0:
            trash_b = int(round(float(t_gb) * GIB))
        scan = drive.get("scan")
        if isinstance(scan, Mapping):
            sc_shared = scan.get("shared")
            if isinstance(sc_shared, Mapping):
                tot_gb = sum(
                    float(v) for v in sc_shared.values()
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) and v >= 0
                )
                shared_b = int(round(tot_gb * GIB))
        if ts_val is None and isinstance(drive.get("at"), (int, float)):
            ts_val = float(drive["at"])

    out_sum: dict[str, Any] = {
        "shared": shared_b,
        "by_user": by_user,
        "trash": trash_b,
        "at": round(ts_val, 3) if ts_val is not None else None,
    }
    was_truncated = bool(isinstance(raw, Mapping) and (raw.get("truncated") or raw.get("by_user_truncated")))
    if was_truncated:
        out_sum["truncated"] = True
    # 对齐 #1172 的 8 KiB 请求体预算策略：支持任意多位成员及历史离池残留，超预算时按字节降序保头并标 truncated（P2-3/P2-5）
    if len(_json_dumps(out_sum).encode("utf-8")) > DRIVE_SUMMARY_MAX_BYTES and by_user:
        ordered = sorted(by_user.items(), key=lambda kv: (-int(kv[1]["bytes"]), kv[0].lower()))
        kept_bu: dict[str, dict[str, Any]] = {}
        out_sum = {"shared": shared_b, "by_user": kept_bu, "trash": trash_b, "at": out_sum["at"], "truncated": True}
        for uk, uv in ordered:
            kept_bu[uk] = uv
            if len(_json_dumps(out_sum).encode("utf-8")) > DRIVE_SUMMARY_MAX_BYTES:
                del kept_bu[uk]
                break
    return out_sum


def _recompute_drive_in_pool(pstate: dict[str, Any], members: Sequence[str]) -> dict[str, Any]:
    """根据当前池成员实时刷新池级 Drive 摘要（含嵌套 drive.pool_summary）的 in_pool 离池标记。"""
    raw_sum = pstate.get("drive_summary")
    dr = pstate.get("drive") if isinstance(pstate.get("drive"), Mapping) else None
    if raw_sum is None and isinstance(dr, Mapping) and dr.get("pool_summary") is not None:
        raw_sum = dr.get("pool_summary")
    try:
        norm = normalize_drive_summary(raw_sum, members, drive=dr)
    except ColabPoolError:
        norm = normalize_drive_summary(None, members, drive=dr)
    return norm


def _sync_pstate_drive_views(pstate: dict[str, Any], members: Sequence[str]) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回同步更新了顶层 drive_summary 与嵌套 drive.pool_summary 的浅拷贝及规整摘要。"""
    ps = dict(pstate)
    drive_sum = _recompute_drive_in_pool(ps, members)
    if "drive_summary" in ps and ps["drive_summary"] is not None:
        ps["drive_summary"] = drive_sum
    if isinstance(ps.get("drive"), Mapping):
        dr_copy = dict(ps["drive"])
        if dr_copy.get("pool_summary") is not None:
            dr_copy["pool_summary"] = drive_sum
        ps["drive"] = dr_copy
    return ps, drive_sum


# ==============================================================================
# 存量 ephemeral/users/<user>.json 自动无损迁入 SQLite v5（可删：2027-06-01 后可删）
# ==============================================================================

def _file_stat_id(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
        return (int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))
    except OSError:
        return None


def _rename_migrated_file(path: Path, expected_stat: tuple[int, int, int]) -> bool:
    """复核主节点角色与文件身份后原子改名为 *.migrated；返回是否完成改名。"""
    if not LS.primary():
        return False
    cur_stat = _file_stat_id(path)
    if cur_stat is None:
        return True
    if cur_stat != expected_stat:
        return False
    dst = path.with_name(path.name + DB.MIGRATED_SUFFIX)
    if dst.exists():
        dst = path.with_name(f"{path.name}{DB.MIGRATED_SUFFIX}.{int(util.now())}")
    try:
        os.replace(path, dst)
        return True
    except OSError:
        return False


def _ensure_pool_row_in_tx(conn: sqlite3.Connection, owner: str, *, label: str | None = None, t: float) -> str:
    """在写事务内确保 colab:<owner> 与池主成员行存在，返回规范 pool_id。"""
    canon_owner = _canonical_user(owner)
    pid = colab_pool_id(canon_owner)
    row = conn.execute("SELECT owner FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
    if row is None:
        eff_label = label or f"{canon_owner} 的 Colab 池"
        conn.execute(
            "INSERT INTO colab_pools(pool_id, owner, label, max_concurrent, gpu_order, high_mem, "
            "default_timeout_min, default_max_cu, idle_release_s, provider_state, members_ver, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, '[]', 0, ?, NULL, ?, '{}', 1, ?, ?)",
            (pid, canon_owner, eff_label, DEFAULT_MAX_CONCURRENT, DEFAULT_TIMEOUT_MIN, DEFAULT_IDLE_RELEASE_S, t, t),
        )
        conn.execute(
            "INSERT OR IGNORE INTO colab_pool_members(pool_id, user, role, added_at, added_by) VALUES (?, ?, 'owner', ?, ?)",
            (pid, canon_owner, t, canon_owner),
        )
    else:
        conn.execute(
            "INSERT OR IGNORE INTO colab_pool_members(pool_id, user, role, added_at, added_by) VALUES (?, ?, 'owner', ?, ?)",
            (pid, str(row[0]), t, str(row[0])),
        )
    return pid


def _merge_legacy_provider_state(
    existing: dict[str, Any],
    legacy: dict[str, Any],
    *,
    had_existing_state: bool,
) -> dict[str, Any]:
    """将旧版 ephemeral/users/<user>.json 无损合并进 provider_state：
    - 区分「键不存在」与「用户明确清空（键存在且值为 None/空）」，绝不复活 SQLite 中已清空的 drive/subscription；
    - 已有较新状态时不被旧文件回写覆盖；首次迁入同步初始化 balance_updated 与 metrics_updated。"""
    out = dict(existing)
    existing_upd = out.get("updated")
    legacy_upd = legacy.get("updated")
    if had_existing_state:
        prefer_legacy = (
            isinstance(legacy_upd, (int, float))
            and isinstance(existing_upd, (int, float))
            and legacy_upd > existing_upd
        )
    else:
        prefer_legacy = True

    for k in _LEGACY_COLAB_KEYS:
        if k not in legacy:
            continue
        lv = legacy[k]
        if lv is None:
            continue
        if k in out:
            # 键已显式存在（包括用户明确置 None 清空）：仅当旧文件明确更新时才覆盖
            if prefer_legacy and out[k] is not None:
                out[k] = lv
        elif not had_existing_state or prefer_legacy:
            out[k] = lv

    if "balance_updated" not in out and out.get("balance") is not None and isinstance(out.get("updated"), (int, float)):
        out["balance_updated"] = float(out["updated"])
    if "metrics_updated" not in out and (out.get("active") is not None or out.get("rate") is not None):
        if isinstance(out.get("updated"), (int, float)):
            out["metrics_updated"] = float(out["updated"])
    return out


def ensure_migrated() -> int:
    """可删（#1169 存量迁移，2027-06-01 后可删）：主节点自动无损迁入 ephemeral/users/*.json 至 SQLite v5。
    - 备机只读直接跳过；
    - 同事务记录源指纹 `colab_migrated_src:<pid>`，若提交后改名前崩溃，重启遇同源仅重试改名绝不重复合并；
    - 改名失败不缓存目录签名，保留下次自动重试资格。"""
    if not LS.primary():
        return 0
    udir = _legacy_users_dir()
    dkey = str(udir)
    dsig = file_sig(udir)
    if dsig is None or not udir.is_dir():
        _MIGRATED_DIR_SIG.pop(dkey, None)
        return 0
    with _MIGRATE_LOCK:
        if _MIGRATED_DIR_SIG.get(dkey) == dsig:
            return 0
        try:
            files = sorted(p for p in udir.glob("*.json") if p.is_file() and not DB.is_migrated_file(p.name))
        except OSError:
            return 0
        if not files:
            _MIGRATED_DIR_SIG[dkey] = dsig
            return 0
        t = util.now()
        candidates: list[tuple[Path, str, dict[str, Any], tuple[int, int, int], str]] = []
        for f in files:
            stem = f.stem
            if not USER_ID_RE.fullmatch(stem):
                continue
            sid = _file_stat_id(f)
            if sid is None:
                continue
            try:
                raw_bytes = f.read_bytes()
                raw = json.loads(raw_bytes.decode("utf-8"))
            except (OSError, ValueError):
                continue
            if not _is_valid_legacy_colab_dict(raw):
                continue
            sha = hashlib.sha256(raw_bytes).hexdigest()
            src_sig = f"{sid[0]}:{sid[1]}:{sid[2]}:{sha}"
            candidates.append((f, stem, raw, sid, src_sig))
        if not candidates:
            _MIGRATED_DIR_SIG[dkey] = dsig
            return 0

        to_rename: list[tuple[Path, tuple[int, int, int]]] = []
        merged_count = 0
        with DB.colab_write_tx("迁移存量个人 Colab 状态至 Colab 池") as conn:
            for f, stem, raw, sid, src_sig in candidates:
                pid = colab_pool_id(_canonical_user(stem))
                meta_row = conn.execute(
                    "SELECT val FROM store_meta WHERE key = ?",
                    (f"colab_migrated_src:{pid}",),
                ).fetchone()
                if meta_row is not None and str(meta_row[0]) == src_sig:
                    # 上次事务已提交、仅改名未完成：绝不再合并旧内容，只重试改名
                    to_rename.append((f, sid))
                    continue
                had_row = conn.execute(
                    "SELECT provider_state FROM colab_pools WHERE pool_id = ?",
                    (pid,),
                ).fetchone()
                cur_ps = _json_loads_dict(had_row[0]) if had_row is not None else {}
                _ensure_pool_row_in_tx(conn, stem, t=t)
                merged = _merge_legacy_provider_state(cur_ps, raw, had_existing_state=(had_row is not None and bool(cur_ps)))
                conn.execute(
                    "UPDATE colab_pools SET provider_state = ?, updated_at = ? WHERE pool_id = ?",
                    (_json_dumps(merged), t, pid),
                )
                conn.execute(
                    "INSERT INTO store_meta(key, val) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET val = excluded.val",
                    (f"colab_migrated:{pid}", str(round(t))),
                )
                conn.execute(
                    "INSERT INTO store_meta(key, val) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET val = excluded.val",
                    (f"colab_migrated_src:{pid}", src_sig),
                )
                to_rename.append((f, sid))
                merged_count += 1
            if merged_count > 0:
                DB.colab_bump_gen(conn, kind="balance")
                DB.colab_bump_gen(conn, kind="queue")

        all_renamed = True
        for f, sid in to_rename:
            if not _rename_migrated_file(f, sid):
                all_renamed = False
        if all_renamed:
            _MIGRATED_DIR_SIG[dkey] = file_sig(udir)
        else:
            _MIGRATED_DIR_SIG.pop(dkey, None)
        return len(to_rename)


def _read_legacy_provider_state(owner: str) -> dict[str, Any] | None:
    """备机或未迁移时的只读回退：从旧版 ephemeral/users/<owner>.json 读取原始字典。"""
    p = _find_legacy_file(owner)
    if p is None:
        return None
    raw = load_json(p, None)
    return dict(raw) if _is_valid_legacy_colab_dict(raw) else None


# ==============================================================================
# 池查询、配置更新与任意多成员管理
# ==============================================================================

_POOL_SELECT = (
    "SELECT pool_id, owner, label, max_concurrent, gpu_order, high_mem, default_timeout_min, "
    "default_max_cu, idle_release_s, provider_state, members_ver, created_at, updated_at FROM colab_pools"
)


def _shared_provider_summary(pstate: Mapping[str, Any], drive_sum: dict[str, Any]) -> dict[str, Any]:
    """池详情共享字段清单（不包含池主个人原始订阅/账单/Drive 扫描明细）。"""
    out: dict[str, Any] = {k: pstate.get(k) for k in _SHARED_PROVIDER_KEYS if k in pstate}
    out["drive_summary"] = drive_sum
    return out


def _row_to_pool(
    conn: sqlite3.Connection,
    row: tuple[Any, ...],
    *,
    include_ledger: bool = False,
    for_viewer: Actor | str | None = None,
) -> dict[str, Any]:
    (pid, owner, label, max_c, gpu_order_s, high_mem, def_to, def_cu, idle_s, pstate_s, mver, created_at, updated_at) = row
    m_rows = conn.execute(
        "SELECT user, role, added_at, added_by FROM colab_pool_members WHERE pool_id = ? "
        "ORDER BY CASE WHEN role='owner' THEN 0 ELSE 1 END, LOWER(user) ASC",
        (pid,),
    ).fetchall()
    members = [str(r[0]) for r in m_rows]
    if owner not in members:
        members.insert(0, str(owner))
    raw_ps = _json_loads_dict(pstate_s)
    synced_ps, drive_sum = _sync_pstate_drive_views(raw_ps, members)
    viewer_name = _actor_name(for_viewer)
    is_viewer_owner = (viewer_name is None) or (viewer_name.lower() == str(owner).lower())
    exposed_ps = synced_ps if is_viewer_owner else _shared_provider_summary(synced_ps, drive_sum)

    q_cnt = conn.execute("SELECT COUNT(*) FROM colab_queues WHERE pool_id = ?", (pid,)).fetchone()
    j_rows = conn.execute(
        "SELECT status, COUNT(*) FROM colab_jobs WHERE pool_id = ? GROUP BY status",
        (pid,),
    ).fetchall()
    counts = {str(st): int(cnt) for st, cnt in j_rows}
    now = util.now()
    host_summary = pool_host_summary(str(pid), pstate=synced_ps, t=now)
    lease_cnt = conn.execute(
        "SELECT COUNT(*) FROM colab_leases WHERE pool_id = ? "
        "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))",
        (pid, now),
    ).fetchone()
    out: dict[str, Any] = {
        "pool_id": str(pid),
        "owner": str(owner),
        "label": str(label or f"{owner} 的 Colab 池"),
        "members": members,
        "member_details": [
            {"user": str(r[0]), "role": str(r[1]), "added_at": float(r[2]), "added_by": str(r[3])}
            for r in m_rows
        ],
        "members_ver": int(mver or 1),
        "shared": len(members) >= 2,
        "max_concurrent": int(max_c),
        "gpu_order": [str(x) for x in _json_loads_list(gpu_order_s) if isinstance(x, str)],
        "high_mem": bool(high_mem),
        "default_timeout_min": int(def_to),
        "default_max_cu": float(def_cu) if def_cu is not None else None,
        "idle_release_s": int(idle_s),
        "require_drive_sync": raw_ps.get("require_drive_sync") if isinstance(raw_ps.get("require_drive_sync"), bool) else None,
        "effective_require_drive_sync": _pool_requires_drive_sync_from_ps(raw_ps),
        "provider_state": exposed_ps,
        "host_summary": host_summary,
        "drive_summary": drive_sum,
        "queues_count": int(q_cnt[0]) if q_cnt else 0,
        "job_counts": {
            "queued": counts.get("queued", 0),
            "running": counts.get("running", 0) + counts.get("stopping", 0),
            "stopping": counts.get("stopping", 0),
            "done": counts.get("done", 0),
            "failed": counts.get("failed", 0) + counts.get("killed", 0),
            "verify": counts.get("verify", 0),
        },
        "active_leases": int(lease_cnt[0]) if lease_cnt else 0,
        "created_at": float(created_at),
        "updated_at": float(updated_at),
    }
    if include_ledger:
        out["cu_summary"] = _cu_ledger_in_conn(conn, str(pid), limit=50)
    return out


def _empty_cu_ledger(pool_id: str) -> dict[str, Any]:
    return {
        "pool_id": pool_id,
        "estimated": True,
        "note": CU_LEDGER_NOTE,
        "total_cu": 0.0,
        "by_kind": {"pool_job": 0.0, "pool_idle": 0.0, "personal": 0.0, "external": 0.0},
        "by_user": {},
        "rows": [],
    }


def _virtual_default_pool(
    owner: str,
    pstate: dict[str, Any] | None = None,
    *,
    include_ledger: bool = False,
) -> dict[str, Any]:
    canon = _canonical_user(owner)
    pid = colab_pool_id(canon)
    members = [canon]
    synced_ps, drive_sum = _sync_pstate_drive_views(dict(pstate or {}), members)
    out: dict[str, Any] = {
        "pool_id": pid,
        "owner": canon,
        "label": f"{canon} 的 Colab 池",
        "members": members,
        "member_details": [{"user": canon, "role": "owner", "added_at": 0.0, "added_by": canon}],
        "members_ver": 1,
        "shared": False,
        "max_concurrent": DEFAULT_MAX_CONCURRENT,
        "gpu_order": [],
        "high_mem": False,
        "default_timeout_min": DEFAULT_TIMEOUT_MIN,
        "default_max_cu": None,
        "idle_release_s": DEFAULT_IDLE_RELEASE_S,
        "provider_state": synced_ps,
        "host_summary": pool_host_summary(pid, pstate=synced_ps),
        "drive_summary": drive_sum,
        "queues_count": 0,
        "job_counts": {"queued": 0, "running": 0, "stopping": 0, "done": 0, "failed": 0, "verify": 0},
        "active_leases": 0,
        "created_at": 0.0,
        "updated_at": 0.0,
    }
    if include_ledger:
        out["cu_summary"] = _empty_cu_ledger(pid)
    return out


def ensure_pool(owner: str, *, label: str | None = None, t: float | None = None) -> dict[str, Any]:
    """确保指定账号的默认 1 人 Colab 池存在并返回池字典。"""
    ensure_migrated()
    now = util.now() if t is None else float(t)
    with DB.colab_write_tx("初始化 Colab 池") as conn:
        pid = _ensure_pool_row_in_tx(conn, owner, label=label, t=now)
        DB.colab_bump_gen(conn)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        return _row_to_pool(conn, row)


def get_pool(
    pool_id: str,
    *,
    include_ledger: bool = False,
    default_if_missing: bool = False,
    for_viewer: Actor | str | None = None,
) -> dict[str, Any] | None:
    """只读读取指定 Colab 池（必要时在主节点先自动无损迁移存量个人文件）。"""
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    with DB.colab_read_conn() as conn:
        if conn is not None:
            row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if row is not None:
                return _row_to_pool(conn, row, include_ledger=include_ledger, for_viewer=for_viewer)
    owner = colab_pool_owner(pid)
    assert owner is not None
    legacy = _read_legacy_provider_state(owner)
    if legacy is not None:
        return _virtual_default_pool(owner, legacy, include_ledger=include_ledger)
    if default_if_missing:
        return _virtual_default_pool(owner, include_ledger=include_ledger)
    return None


def is_owner(pool_id: str, who: Actor | str | None) -> bool:
    """判断 who 是否为该 Colab 池的池主。"""
    if who is None:
        return True
    uname = _actor_name(who)
    if not uname or not is_colab_pool_id(pool_id):
        return False
    owner = colab_pool_owner(pool_id)
    return owner is not None and owner.lower() == uname.lower()


def _is_member_in_conn(conn: sqlite3.Connection, pool_id: str, uname: str) -> bool:
    if is_owner(pool_id, uname):
        return True
    row = conn.execute(
        "SELECT 1 FROM colab_pool_members WHERE pool_id = ? AND LOWER(user) = ?",
        (pool_id, uname.lower()),
    ).fetchone()
    return row is not None


def _require_member_in_tx(conn: sqlite3.Connection, pool_id: str, who: Actor | str | None) -> None:
    """在 SQLite 写事务内重验当前成员资格，消除检查与写入之间的撤权竞态窗口（P1-02）。"""
    if who is None:
        return
    uname = _actor_name(who)
    if not uname or not _is_member_in_conn(conn, pool_id, uname):
        raise ColabPoolError(403, _DENIED_MSG)


def is_member(pool_id: str, who: Actor | str | None) -> bool:
    """判断 who 是否为该 Colab 池的合法成员（池主本人永远是自己池的成员；其他账号须在 colab_pool_members 中）。"""
    if who is None:
        return True
    uname = _actor_name(who)
    if not uname or not is_colab_pool_id(pool_id):
        return False
    if is_owner(pool_id, uname):
        return True
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    with DB.colab_read_conn() as conn:
        if conn is None:
            return False
        return _is_member_in_conn(conn, pid, uname)


def need_pool_member(pool_id: object, who: Actor | str | None) -> str:
    """对象级权限校验（防枚举 403）：非池成员一律抛 ColabPoolError(403)，返回规范 pool_id。"""
    if not isinstance(pool_id, str) or not is_colab_pool_id(pool_id.strip()):
        if who is not None:
            raise ColabPoolError(403, _DENIED_MSG)
        raise ColabPoolError(400, f"Colab 池标识格式不对：{pool_id!r}")
    pid = canonical_pool_id(pool_id)
    if who is not None and not is_member(pid, who):
        raise ColabPoolError(403, _DENIED_MSG)
    return pid


def need_pool_owner(pool_id: object, who: Actor | str | None) -> str:
    """对象级池主权限校验（防枚举 403）：仅池主可改配置与增删成员。"""
    if not isinstance(pool_id, str) or not is_colab_pool_id(pool_id.strip()):
        if who is not None:
            raise ColabPoolError(403, _DENIED_MSG)
        raise ColabPoolError(400, f"Colab 池标识格式不对：{pool_id!r}")
    pid = canonical_pool_id(pool_id)
    if who is not None and not is_owner(pid, who):
        raise ColabPoolError(403, _DENIED_MSG)
    return pid


def user_pool_ids(who: Actor | str) -> set[str]:
    """返回账号 who 有权访问的全部 Colab 池 ID（含本人默认 1 人池与受邀加入的多人共享池）。"""
    uname = _actor_name(who)
    if not uname:
        return set()
    ensure_migrated()
    out: set[str] = set()
    if USER_ID_RE.fullmatch(uname):
        out.add(colab_pool_id(uname))
    with DB.colab_read_conn() as conn:
        if conn is not None:
            rows = conn.execute(
                "SELECT pool_id FROM colab_pool_members WHERE LOWER(user) = ?",
                (uname.lower(),),
            ).fetchall()
            for (pid,) in rows:
                out.add(str(pid))
    return out


def list_pools_for_user(who: Actor | str, *, include_ledger: bool = False) -> list[dict[str, Any]]:
    """列出 who 为成员的全部 Colab 池。"""
    uname = _actor_name(who)
    if not uname:
        return []
    ensure_migrated()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    with DB.colab_read_conn() as conn:
        if conn is not None:
            rows = conn.execute(
                "SELECT p.pool_id, p.owner, p.label, p.max_concurrent, p.gpu_order, p.high_mem, "
                "p.default_timeout_min, p.default_max_cu, p.idle_release_s, p.provider_state, "
                "p.members_ver, p.created_at, p.updated_at "
                "FROM colab_pools p "
                "JOIN colab_pool_members m ON p.pool_id = m.pool_id "
                "WHERE LOWER(m.user) = ? "
                "ORDER BY CASE WHEN LOWER(p.owner) = ? THEN 0 ELSE 1 END, p.pool_id ASC",
                (uname.lower(), uname.lower()),
            ).fetchall()
            for row in rows:
                p = _row_to_pool(conn, row, include_ledger=include_ledger, for_viewer=who)
                seen.add(p["pool_id"])
                out.append(p)
    if USER_ID_RE.fullmatch(uname):
        own_pid = colab_pool_id(uname)
        if own_pid not in seen:
            legacy = _read_legacy_provider_state(uname)
            # 新用户尚未写库且无旧文件时也返回只读虚拟默认 1 人池（零写库、备机安全，与 user_pool_ids 口径对齐，R2 P2-2）
            out.insert(0, _virtual_default_pool(uname, legacy, include_ledger=include_ledger))
    return out


def update_pool_config(pool_id: str, body: Mapping[str, Any], *, who: Actor | str | None, t: float | None = None) -> dict[str, Any]:
    """更新 Colab 池配置（仅池主可改；挂主备租约）。"""
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    if not isinstance(body, Mapping):
        raise ColabPoolError(400, "请求体须为 JSON 对象")
    owner = colab_pool_owner(pid)
    assert owner is not None
    now = util.now() if t is None else float(t)

    updates: dict[str, Any] = {}
    if "label" in body:
        lbl = _clean_str(body["label"], "label", LABEL_MAX)
        updates["label"] = lbl or f"{_canonical_user(owner)} 的 Colab 池"
    if "max_concurrent" in body:
        mc = body["max_concurrent"]
        if isinstance(mc, bool) or not isinstance(mc, int) or mc < 1 or mc > MAX_CONCURRENT_LIMIT:
            raise ColabPoolError(400, f"max_concurrent 须为 1–{MAX_CONCURRENT_LIMIT} 的整数")
        updates["max_concurrent"] = mc
    if "gpu_order" in body:
        raw_go = body["gpu_order"]
        if not isinstance(raw_go, list) or len(raw_go) > GPU_ORDER_MAX:
            raise ColabPoolError(400, f"gpu_order 须为不超过 {GPU_ORDER_MAX} 项的字符串列表")
        cleaned_go: list[str] = []
        for g in raw_go:
            gs = _clean_str(g, "gpu_order[]", 32, required=True)
            assert gs is not None
            if gs not in cleaned_go:
                cleaned_go.append(gs)
        updates["gpu_order"] = _json_dumps(cleaned_go)
    if "high_mem" in body:
        if not isinstance(body["high_mem"], bool):
            raise ColabPoolError(400, "high_mem 须为布尔值")
        updates["high_mem"] = 1 if body["high_mem"] else 0
    if "default_timeout_min" in body:
        tm = body["default_timeout_min"]
        if isinstance(tm, bool) or not isinstance(tm, int) or tm < 1 or tm > MAX_TIMEOUT_MIN:
            raise ColabPoolError(400, f"default_timeout_min 须为 1–{MAX_TIMEOUT_MIN} 的整数")
        updates["default_timeout_min"] = tm
    if "default_max_cu" in body:
        updates["default_max_cu"] = _finite_float(body["default_max_cu"], "default_max_cu", lo=0.1, hi=100_000.0)
    if "idle_release_s" in body:
        irs = body["idle_release_s"]
        if isinstance(irs, bool) or not isinstance(irs, int) or irs < 0 or irs > MAX_IDLE_RELEASE_S:
            raise ColabPoolError(400, f"idle_release_s 须为 0–{MAX_IDLE_RELEASE_S} 的整数")
        updates["idle_release_s"] = irs
    new_targets: list[dict[str, Any]] | None = None
    if "targets" in body:
        new_targets = normalize_colab_targets(body["targets"], strict=True)
    new_req_drive: bool | None = None
    if "require_drive_sync" in body:
        if not isinstance(body["require_drive_sync"], bool):
            raise ColabPoolError(400, "require_drive_sync 须为布尔值")
        new_req_drive = body["require_drive_sync"]

    with DB.colab_write_tx("更新 Colab 池配置") as conn:
        _ensure_pool_row_in_tx(conn, owner, t=now)
        if updates:
            sets = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(
                f"UPDATE colab_pools SET {sets}, updated_at = ? WHERE pool_id = ?",
                [*updates.values(), now, pid],
            )
            DB.colab_bump_gen(conn)
        if new_req_drive is not None:
            prow_d = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
            pstate_d = _json_loads_dict(prow_d[0] if prow_d else "{}")
            pstate_d["require_drive_sync"] = new_req_drive
            conn.execute(
                "UPDATE colab_pools SET provider_state = ?, updated_at = ? WHERE pool_id = ?",
                (_json_dumps(pstate_d), now, pid),
            )
            DB.colab_bump_gen(conn)
        if new_targets is not None:
            prow = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
            pstate = _json_loads_dict(prow[0] if prow else "{}")
            grab = _norm_colab_grab(pstate.get("grab"))
            grab["targets"] = new_targets
            grab["ineligible_tiers"] = {}
            _refresh_unsubmitted_task_targets(grab, new_targets, round(now))
            _save_grab_in_tx(conn, pid, pstate, grab, now)
        elif "gpu_order" in updates or "high_mem" in updates:
            # 未显式设置 grab.targets 时，修改 gpu_order/high_mem 同样刷新未提交 waiting 任务的目标档位（P2-04）
            row_eff = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if row_eff is not None:
                pstate = _json_loads_dict(row_eff[9])
                grab = _norm_colab_grab(pstate.get("grab"))
                if not grab.get("targets"):
                    eff_t = _pool_effective_targets(row_eff, grab)
                    grab["ineligible_tiers"] = {}
                    if _refresh_unsubmitted_task_targets(grab, eff_t, round(now)) > 0:
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        res = _row_to_pool(conn, row, for_viewer=who)
    actor = _actor_name(who) or owner
    log_events([{"kind": "pool", "host": pid, "who": actor, "msg": f"{actor} 更新了 Colab 池 {pid} 的配置"}])
    return res


def add_member(pool_id: str, member: str, *, who: Actor | str | None, t: float | None = None) -> dict[str, Any]:
    """向 Colab 池添加互信成员（仅池主可操作，支持任意多位成员、无 2 人上限，#1169）。"""
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    if not isinstance(member, str) or not USER_ID_RE.fullmatch(member.strip()):
        raise ColabPoolError(400, f"成员账号名不合法：{member!r}")
    from . import users as U
    acc = U.account(member.strip())
    if acc is None:
        raise ColabPoolError(404, f"找不到看板账号 {member.strip()}")
    canon_member = acc["name"]
    owner = colab_pool_owner(pid)
    assert owner is not None
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(owner)

    with DB.colab_write_tx("添加 Colab 池成员") as conn:
        _ensure_pool_row_in_tx(conn, owner, t=now)
        exists = conn.execute(
            "SELECT 1 FROM colab_pool_members WHERE pool_id = ? AND LOWER(user) = ?",
            (pid, canon_member.lower()),
        ).fetchone()
        if exists is None:
            conn.execute(
                "INSERT INTO colab_pool_members(pool_id, user, role, added_at, added_by) "
                "VALUES (?, ?, 'member', ?, ?)",
                (pid, canon_member, now, actor),
            )
            conn.execute(
                "UPDATE colab_pools SET members_ver = members_ver + 1, updated_at = ? WHERE pool_id = ?",
                (now, pid),
            )
            DB.colab_bump_gen(conn)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        res = _row_to_pool(conn, row, for_viewer=who)
    log_events([{"kind": "pool", "host": pid, "who": actor, "msg": f"{actor} 将 {canon_member} 加入 Colab 池 {pid}"}])
    return res


def _revoke_member_in_tx(
    conn: sqlite3.Connection,
    pool_id: str,
    target_lower: str,
    now: float,
) -> tuple[bool, list[tuple[str, str | None, str | None]]]:
    """在写事务内原子撤权并处置该成员在池内的全部任务（P1-02）：
    - queued/verify 立即标为 killed（不再可领跑、不阻挡项目归档）；
    - running 转为 stopping，对应尝试置 stopping、租约置 releasing，返回待通知停机的实例清单。"""
    cur = conn.execute(
        "DELETE FROM colab_pool_members WHERE pool_id = ? AND LOWER(user) = ? AND role != 'owner'",
        (pool_id, target_lower),
    )
    removed = cur.rowcount > 0
    # 取消该成员待跑/待核验任务，并清除已处于 stopping 任务的 requeue 标记防退出后回排队（P1-2）
    c_q = conn.execute(
        "UPDATE colab_jobs SET status = 'killed', rc = 143, end_ts = ?, requeue_on_stop = 0, "
        "last_line = COALESCE(last_line, '成员已移出 Colab 池，待跑任务已自动取消'), updated_at = ? "
        "WHERE pool_id = ? AND LOWER(submitted_by) = ? AND status IN ('queued', 'verify')",
        (now, now, pool_id, target_lower),
    )
    c_sp = conn.execute(
        "UPDATE colab_jobs SET requeue_on_stop = 0, updated_at = ? "
        "WHERE pool_id = ? AND LOWER(submitted_by) = ? AND status = 'stopping' AND requeue_on_stop != 0",
        (now, pool_id, target_lower),
    )
    # 正在跑的任务进入 stopping 中间态，保留租约释放追踪
    running_rows = conn.execute(
        "SELECT j.job_id, j.current_attempt_id, j.last_host, a.instance_id "
        "FROM colab_jobs j LEFT JOIN colab_attempts a ON j.current_attempt_id = a.attempt_id "
        "WHERE j.pool_id = ? AND LOWER(j.submitted_by) = ? AND j.status = 'running'",
        (pool_id, target_lower),
    ).fetchall()
    stop_targets: list[tuple[str, str | None, str | None]] = []
    for jid, aid, lhost, inst_id in running_rows:
        conn.execute(
            "UPDATE colab_jobs SET status = 'stopping', requeue_on_stop = 0, updated_at = ? "
            "WHERE job_id = ? AND status = 'running'",
            (now, int(jid)),
        )
        if aid:
            conn.execute(
                "UPDATE colab_attempts SET status = 'stopping' WHERE attempt_id = ? AND status = 'running'",
                (str(aid),),
            )
            conn.execute(
                "UPDATE colab_leases SET state = 'releasing', heartbeat_at = ? "
                "WHERE attempt_id = ? AND state = 'active'",
                (now, str(aid)),
            )
        if lhost:
            stop_targets.append((str(lhost), str(inst_id) if inst_id else None, str(aid) if aid else None))
    # P1-C：若被移除成员有处于 start_pending 的已预约热卡，同步作废待启动意图并转 resetting 防止后续重派
    prow_rm = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pool_id,)).fetchone()
    if prow_rm is not None and (removed or stop_targets):
        pstate_rm = _json_loads_dict(prow_rm[9])
        grab_rm = _norm_colab_grab(pstate_rm.get("grab"))
        revoked_aids = {str(a) for _, _, a in stop_targets if a}
        grab_changed_rm = False
        for card in (grab_rm.get("warm_cards") or {}).values():
            if not isinstance(card, dict) or card.get("state") != "start_pending":
                continue
            c_aid = str(card.get("attempt_id") or "")
            sop = card.get("start_op_payload") if isinstance(card.get("start_op_payload"), Mapping) else {}
            c_sub = str(card.get("submitted_by") or sop.get("submitted_by") or "").strip().lower()
            if (c_aid and c_aid in revoked_aids) or (c_sub and c_sub == target_lower):
                r_gen = int(card.get("lease_gen") or 1) + 1
                card["state"] = "resetting"
                card["lease_gen"] = r_gen
                card["reset_attempt_id"] = c_aid
                card["reset_lease_id"] = str(card.get("lease_id") or f"lease-{c_aid or card.get('host_id')}")
                card["reset_gen"] = r_gen
                card["reset_release"] = False
                card["reset_since"] = round(now, 3)
                card.pop("start_op_payload", None)
                card.pop("start_deadline", None)
                grab_changed_rm = True
        if grab_changed_rm:
            _save_grab_in_tx(conn, pool_id, pstate_rm, grab_rm, now)
    if removed or c_q.rowcount > 0 or c_sp.rowcount > 0 or stop_targets:
        conn.execute(
            "UPDATE colab_pools SET members_ver = members_ver + 1, updated_at = ? WHERE pool_id = ?",
            (now, pool_id),
        )
        DB.colab_bump_gen(conn)
    return removed, stop_targets


def _notify_stop_targets(targets: Sequence[tuple[str, str | None, str | None]], *, actor: str, now: float) -> None:
    if not targets:
        return
    from . import ephemeral as EP
    for hid, inst_id, aid in targets:
        try:
            EP.request_stop_for_attempt(hid, instance_id=inst_id, attempt_id=aid, who=actor, t=now)
        except Exception:  # noqa: BLE001 — 撤权事务已收敛为 stopping，通知失败可由后续停机/重试收尾
            pass


def remove_member(pool_id: str, member: str, *, who: Actor | str | None, t: float | None = None) -> dict[str, Any]:
    """从 Colab 池移除成员（仅池主可操作，同事务处置其待跑与在跑任务，撤权即时生效）。"""
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    if not isinstance(member, str) or not member.strip():
        raise ColabPoolError(400, "缺少要移除的成员账号名")
    target = member.strip()
    owner = colab_pool_owner(pid)
    assert owner is not None
    if target.lower() == owner.lower():
        raise ColabPoolError(409, "不能将池主本人移出自己的 Colab 池")
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(owner)

    with DB.colab_write_tx("移除 Colab 池成员") as conn:
        _ensure_pool_row_in_tx(conn, owner, t=now)
        _removed, stop_targets = _revoke_member_in_tx(conn, pid, target.lower(), now)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        res = _row_to_pool(conn, row, for_viewer=who)
    _notify_stop_targets(stop_targets, actor=actor, now=now)
    log_events([{"kind": "pool", "host": pid, "who": actor, "msg": f"{actor} 将 {target} 移出 Colab 池 {pid}"}])
    return res


def _pool_unfinished_reason_in_conn(conn: sqlite3.Connection, pool_id: str, now: float) -> str | None:
    """检查池内（含任意成员）是否仍有未完成任务或活跃/释放中租约（供删池主预检，P1-01）。"""
    lrows = conn.execute(
        "SELECT host_id, project, state FROM colab_leases WHERE pool_id = ? "
        "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))",
        (pool_id, now),
    ).fetchall()
    jrows = conn.execute(
        "SELECT status, COUNT(*) FROM colab_jobs "
        "WHERE pool_id = ? AND status IN ('queued', 'running', 'stopping', 'verify') GROUP BY status",
        (pool_id,),
    ).fetchall()
    parts: list[str] = []
    if lrows:
        hs = "、".join(sorted({f"{r[0]}({r[1]})" for r in lrows}))
        parts.append(f"仍有活跃/释放中卡槽租约（{hs}）")
    if jrows:
        tot = sum(int(r[1]) for r in jrows)
        parts.append(f"仍有 {tot} 条未完成任务")
    return f"Colab 池 {pool_id} " + "、".join(parts) + "，请先终止或清理后再删除该账号" if parts else None


def user_delete_block_reason(user: str) -> str | None:
    """删除账号前预检其自有 Colab 池（含其他成员任务与租约），存在未完成工作时拒绝删账号（P1-01）。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user.strip()):
        return None
    ensure_migrated()
    pid = colab_pool_id(user.strip())
    now = util.now()
    with DB.colab_read_conn() as conn:
        if conn is None:
            return None
        return _pool_unfinished_reason_in_conn(conn, pid, now)


def remove_user_memberships(user: str) -> None:
    """删除用户账号时同步撤权其在其他池的成员与待跑任务，并安全清理已空闲的自有池定义（保留历史账本与尝试，P1-01/P2-01）。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user.strip()):
        return
    uname = user.strip()
    pid = colab_pool_id(uname)
    now = util.now()
    stop_targets: list[tuple[str, str | None, str | None]] = []
    with DB.colab_write_tx("清理已删用户的 Colab 池成员授权") as conn:
        # 锁内二次核对自有池无未完成任务或活跃租约
        blk = _pool_unfinished_reason_in_conn(conn, pid, now)
        if blk:
            raise ColabPoolError(409, blk)
        # 在其作为普通成员加入的所有其他池中执行完整撤权（取消待跑、在跑置 stopping）
        other_pools = conn.execute(
            "SELECT pool_id FROM colab_pool_members WHERE LOWER(user) = ? AND pool_id != ?",
            (uname.lower(), pid),
        ).fetchall()
        for (opid,) in other_pools:
            _rem, st = _revoke_member_in_tx(conn, str(opid), uname.lower(), now)
            stop_targets.extend(st)
        # 清理自有空池定义与已结束租约；colab_attempts 与 colab_cu_ledger 独立保留不级联销毁
        conn.execute("DELETE FROM colab_leases WHERE pool_id = ? AND state IN ('released', 'expired')", (pid,))
        conn.execute("DELETE FROM colab_queues WHERE pool_id = ?", (pid,))
        conn.execute("DELETE FROM colab_pool_members WHERE LOWER(user) = ? OR pool_id = ?", (uname.lower(), pid))
        conn.execute("DELETE FROM colab_pools WHERE pool_id = ?", (pid,))
        DB.colab_bump_gen(conn)
    _notify_stop_targets(stop_targets, actor=uname, now=now)
    # 仅主节点执行旧文件清理
    if LS.primary():
        lf = _find_legacy_file(uname)
        if lf is not None:
            try:
                lf.unlink()
            except OSError:
                pass


# ==============================================================================
# Provider State、Drive 摘要与按人 CU 整数守恒拆账（colab_cu_ledger）
# ==============================================================================

def get_provider_state(owner: str) -> dict[str, Any]:
    """读取用户对应 1 人/多人 Colab 池的 provider_state（实时刷新 Drive 摘要 in_pool）。"""
    if not isinstance(owner, str) or not USER_ID_RE.fullmatch(owner):
        return {}
    ensure_migrated()
    pid = colab_pool_id(owner)
    with DB.colab_read_conn() as conn:
        if conn is not None:
            row = conn.execute("SELECT provider_state, owner FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
            if row is not None:
                m_rows = conn.execute("SELECT user FROM colab_pool_members WHERE pool_id = ?", (pid,)).fetchall()
                members = [str(r[0]) for r in m_rows] or [str(row[1])]
                synced_ps, _ = _sync_pstate_drive_views(_json_loads_dict(row[0]), members)
                return synced_ps
    legacy = _read_legacy_provider_state(owner)
    if legacy is not None:
        synced_ps, _ = _sync_pstate_drive_views(legacy, [_canonical_user(owner)])
        return synced_ps
    return {}


def _overlap_s(a0: float, a1: float, b0: float, b1: float) -> float:
    lo = max(a0, b0)
    hi = min(a1, b1)
    return max(0.0, hi - lo)


def _allocate_cu_units(total_cu: float, weights: Sequence[float]) -> list[float]:
    """万分之一 CU 整数单位 + 最大余数法分配（P1-11）：
    保证所有桶非负且 sum(units) == round(total_cu * 10000) 严格守恒（任意多桶小额 100% 无损）。"""
    total_units = int(round(float(total_cu) * CU_UNIT_SCALE))
    n = len(weights)
    if total_units <= 0 or n == 0:
        return [0.0] * n
    clean_w = [max(0.0, float(w)) for w in weights]
    sum_w = sum(clean_w)
    if sum_w <= 0.0:
        return [0.0] * n
    exacts = [total_units * (w / sum_w) for w in clean_w]
    floors = [int(math.floor(e)) for e in exacts]
    rems = [e - f for e, f in zip(exacts, floors)]
    left = total_units - sum(floors)
    if left > 0:
        order = sorted(range(n), key=lambda i: (-rems[i], -clean_w[i], i))
        for idx in order[:left]:
            floors[idx] += 1
    assert all(u >= 0 for u in floors) and sum(floors) == total_units
    return [u / float(CU_UNIT_SCALE) for u in floors]


def _merge_spans(spans: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged: list[list[float]] = []
    for a, b in ordered:
        if b <= a:
            continue
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(x[0], x[1]) for x in merged]


def _estimate_uncovered_tail_cu(
    s0: float,
    s1: float,
    ledger_cu: float,
    ledger_t1: float | None,
    *,
    rate: Any = None,
    prev_provisional: float = 0.0,
) -> float:
    """统一计算已结束 attempt 未被余额账本覆盖尾段 (max_t1, end_ts] 的暂估 CU（_settle_cu_delta_in_tx 与 _reconcile_attempt_cu_in_tx 唯一实现）。"""
    cov_t = max(s0, float(ledger_t1)) if ledger_t1 is not None else s0
    uncov_s = max(0.0, s1 - cov_t)
    if uncov_s <= 0.0:
        return 0.0
    if isinstance(rate, (int, float)) and not isinstance(rate, bool) and math.isfinite(float(rate)) and float(rate) > 0.0:
        return round((uncov_s / 3600.0) * float(rate), 4)
    if ledger_cu > 0.0 and cov_t > s0:
        inferred_rate = ledger_cu / ((cov_t - s0) / 3600.0)
        return round((uncov_s / 3600.0) * inferred_rate, 4)
    return round(max(0.0, float(prev_provisional or 0.0) - max(0.0, ledger_cu)), 4)


def _clear_covered_provisional_in_tx(conn: sqlite3.Connection, pid: str, covered_until: float) -> None:
    """余额有效推进至 covered_until（含零差额或零分摊采样）时，统一清零已被覆盖的已结束 attempt 尾段暂估占用。"""
    rows = conn.execute(
        "SELECT attempt_id, meta_json FROM colab_attempts "
        "WHERE pool_id = ? AND status IN ('done', 'failed', 'killed', 'unknown') "
        "AND end_ts IS NOT NULL AND end_ts <= ?",
        (pid, covered_until + 1e-3),
    ).fetchall()
    for aid_c, mraw_c in rows:
        am_c = _json_loads_dict(mraw_c)
        if am_c.get("cu_estimated") is True or float(am_c.get("provisional_cu") or 0.0) > 0.0:
            am_c["cu_estimated"] = False
            am_c["provisional_cu"] = 0.0
            am_c["reconciled_at"] = round(covered_until, 3)
            conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (_json_dumps(am_c), str(aid_c)))


def _settle_cu_delta_in_tx(
    conn: sqlite3.Connection,
    pool_id: str,
    owner: str,
    *,
    t0: float,
    t1: float,
    delta_cu: float,
    active_count: int | None,
    active_recs: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """按余额差分与区间实测权重将 delta_cu 以万分之一 CU 整数守恒拆账至 colab_cu_ledger（不写 usage 表）。"""
    if round(delta_cu * CU_UNIT_SCALE) <= 0 or t1 <= t0:
        return []

    # 1. 收集区间内池内任务尝试（pool_job）：速率、占用区间与已认领集合统一按 (host_id, instance_id) 区分（终审 P1-3）
    att_rows = conn.execute(
        "SELECT attempt_id, project, job_name, host_id, instance_id, submitted_by, start_ts, end_ts, meta_json "
        "FROM colab_attempts WHERE pool_id = ? AND start_ts < ? AND (end_ts IS NULL OR end_ts > ?)",
        (pool_id, t1, t0),
    ).fetchall()

    rec_rate_by_inst: dict[tuple[str, str], float] = {}
    rec_rate_by_host: dict[str, float] = {}
    for r in active_recs:
        hid = str(r.get("host_id") or "")
        riid = str(r.get("instance_id") or "")
        cr = r.get("cu_rate")
        if hid and isinstance(cr, (int, float)) and not isinstance(cr, bool) and cr > 0:
            rec_rate_by_inst[(hid, riid)] = float(cr)
            if not riid:
                rec_rate_by_host[hid] = float(cr)

    buckets: list[dict[str, Any]] = []
    job_spans_by_inst: dict[tuple[str, str], list[tuple[float, float]]] = {}
    covered_spans_by_inst: dict[tuple[str, str], list[tuple[float, float]]] = {}
    online_at_t1: set[tuple[str, str]] = set()

    for aid, proj, jname, hid, aiid, sub_by, st0, st1, mjson in att_rows:
        s0 = float(st0)
        s1 = float(st1) if st1 is not None else t1
        ov = _overlap_s(t0, t1, s0, s1)
        if ov <= 0:
            continue
        meta = _json_loads_dict(mjson)
        hs = str(hid or "")
        iid_s = str(aiid or "")
        ikey = (hs, iid_s)
        rate_w = None
        for rk in ("rate_delta", "cu_rate"):
            rv = meta.get(rk)
            if isinstance(rv, (int, float)) and not isinstance(rv, bool) and math.isfinite(float(rv)) and rv > 0:
                rate_w = float(rv)
                break
        if rate_w is None and hs:
            rate_w = rec_rate_by_inst.get(ikey)
            if rate_w is None and not iid_s:
                rate_w = rec_rate_by_host.get(hs)
        eff_rate = rate_w if rate_w is not None else 1.0
        w = (ov / 3600.0) * eff_rate
        user_attr = str(sub_by or owner)
        if hs:
            span = (max(t0, s0), min(t1, s1))
            job_spans_by_inst.setdefault(ikey, []).append(span)
            covered_spans_by_inst.setdefault(ikey, []).append(span)
            if st1 is None or float(st1) >= t1:
                online_at_t1.add(ikey)
        buckets.append({
            "kind": "pool_job",
            "user": user_attr,
            "project": str(proj or "") or None,
            "job_name": str(jname or "") or None,
            "attempt_id": str(aid),
            "host_id": hs or None,
            "weight": w,
            "rate_est": rate_w,
        })

    # 2. 收集区间内池租约空转部分（pool_idle）：按 (host_id, instance_id) 合并租约区间并减去同实例 pool_job 并集时长
    lease_rows = conn.execute(
        "SELECT host_id, instance_id, acquired_at, released_at, expires_at, state, meta_json FROM colab_leases "
        "WHERE pool_id = ? AND acquired_at < ? AND (released_at IS NULL OR released_at > ?)",
        (pool_id, t1, t0),
    ).fetchall()
    lease_spans_by_inst: dict[tuple[str, str], list[tuple[float, float]]] = {}
    lease_rate_by_inst: dict[tuple[str, str], float | None] = {}
    for lhid, liid, acq, rel, exp_at, lstate, lmjson in lease_rows:
        hid_s = str(lhid)
        liid_s = str(liid or "")
        lkey = (hid_s, liid_s)
        # 区间终点统一取实际有效释放与到期边界 min(released_at, expires_at, t1)（P1-5）
        end_bounds = [t1]
        if rel is not None:
            end_bounds.append(float(rel))
        if exp_at is not None:
            end_bounds.append(float(exp_at))
        ls0 = max(t0, float(acq))
        ls1 = min(end_bounds)
        if ls1 <= ls0:
            continue
        still_active_at_t1 = (
            lstate in LEASE_ACTIVE_STATES
            and rel is None
            and (exp_at is None or float(exp_at) > t1)
        )
        if still_active_at_t1:
            online_at_t1.add(lkey)
        lease_spans_by_inst.setdefault(lkey, []).append((ls0, ls1))
        covered_spans_by_inst.setdefault(lkey, []).append((ls0, ls1))
        lmeta = _json_loads_dict(lmjson)
        lr = lmeta.get("cu_rate")
        if isinstance(lr, (int, float)) and not isinstance(lr, bool) and lr > 0:
            lease_rate_by_inst[lkey] = float(lr)

    for lkey, lspans in lease_spans_by_inst.items():
        hid_s, liid_s = lkey
        merged_lease = _merge_spans(lspans)
        merged_job = _merge_spans(job_spans_by_inst.get(lkey) or ())
        total_lease_s = sum(b - a for a, b in merged_lease)
        busy_s = sum(_overlap_s(la, lb, ja, jb) for la, lb in merged_lease for ja, jb in merged_job)
        idle_s = max(0.0, total_lease_s - busy_s)
        if idle_s > 1.0:
            rate_est = lease_rate_by_inst.get(lkey) or rec_rate_by_inst.get(lkey) or (rec_rate_by_host.get(hid_s) if not liid_s else None)
            eff_r = rate_est if rate_est is not None else 1.0
            buckets.append({
                "kind": "pool_idle",
                "user": owner,
                "project": None,
                "job_name": None,
                "attempt_id": None,
                "host_id": hid_s,
                "weight": (idle_s / 3600.0) * eff_r,
                "rate_est": rate_est,
            })

    # 3. 收集区间内池主手动实例或租约释放后仍在线的受管池实例残余时段（按 (host_id, instance_id) 区间去重，R2 P2-1）
    for r in active_recs:
        hid_s = str(r.get("host_id") or "")
        riid_s = str(r.get("instance_id") or "")
        if not hid_s:
            continue
        rkey = (hid_s, riid_s)
        s0 = float(r.get("started_at") or r.get("created_at") or t0)
        end_r = r.get("ended_at") or r.get("down_at")
        if r.get("state") == "online":
            s1 = t1
            # t1 时刻仍在线的受管实例一律计入 online_at_t1，防止租约释放后仍在线的尾段被误判为 external
            if s0 <= t1:
                if riid_s:
                    online_at_t1.discard((hid_s, ""))
                    online_at_t1.add(rkey)
                elif not any(h == hid_s for h, _ in online_at_t1):
                    online_at_t1.add(rkey)
        elif isinstance(end_r, (int, float)):
            s1 = float(end_r)
        else:
            s1 = t1
        r0 = max(t0, s0)
        r1 = min(t1, s1)
        if r1 <= r0:
            continue
        # 仅按同 (host_id, instance_id)（以及无 instance_id 历史记录）减除已计费时段，绝不跨新旧不同 instance_id 互相吞并
        cov_spans: list[tuple[float, float]] = []
        if riid_s:
            cov_spans.extend(covered_spans_by_inst.get(rkey) or ())
            cov_spans.extend(covered_spans_by_inst.get((hid_s, "")) or ())
        else:
            for (ch, _), csp in covered_spans_by_inst.items():
                if ch == hid_s:
                    cov_spans.extend(csp)
        merged_cov = _merge_spans(cov_spans)
        covered_s = sum(_overlap_s(r0, r1, ca, cb) for ca, cb in merged_cov)
        rem_s = max(0.0, (r1 - r0) - covered_s)
        covered_spans_by_inst.setdefault(rkey, []).append((r0, r1))
        if rem_s <= 1.0:
            continue
        # 若显式标记为池实例，或该同 (host_id, instance_id) 在本区间内承接过池任务/租约，其剩余在线尾段归入 pool_idle
        is_pool_rec = (
            (r.get("billing_kind") == "pool")
            or (r.get("colab_pool") == pool_id and r.get("billing_kind") != "personal")
            or bool(cov_spans)
        )
        cr = r.get("cu_rate")
        rate_est = float(cr) if isinstance(cr, (int, float)) and not isinstance(cr, bool) and cr > 0 else None
        if rate_est is None:
            rate_est = lease_rate_by_inst.get(rkey)
        eff_r = rate_est if rate_est is not None else 1.0
        buckets.append({
            "kind": "pool_idle" if is_pool_rec else "personal",
            "user": owner,
            "project": None if is_pool_rec else (str(r.get("project") or "") or None),
            "job_name": None,
            "attempt_id": None,
            "host_id": hid_s,
            "weight": (rem_s / 3600.0) * eff_r,
            "rate_est": rate_est,
        })

    # 4. 外部手工会话残差（external，只读保护）：仅比对 t1 时刻在线受控实例数，避免区间内先后运行多机掩盖外部会话
    extra_n = max(0, int(active_count) - len(online_at_t1)) if active_count is not None else 0
    if extra_n > 0:
        base_n = max(1, len(online_at_t1)) if buckets else 1
        avg_w = (sum(b["weight"] for b in buckets) / base_n) if buckets else ((t1 - t0) / 3600.0)
        buckets.append({
            "kind": "external",
            "user": owner,
            "project": None,
            "job_name": None,
            "attempt_id": None,
            "host_id": None,
            "weight": max(1e-6, avg_w * extra_n),
            "rate_est": None,
        })
    elif not buckets:
        buckets.append({
            "kind": "external",
            "user": owner,
            "project": None,
            "job_name": None,
            "attempt_id": None,
            "host_id": None,
            "weight": max(1e-6, (t1 - t0) / 3600.0),
            "rate_est": None,
        })

    # 5. 万分之一 CU 整数单位 + 最大余数法严守恒分配（P1-11）
    allocated = _allocate_cu_units(delta_cu, [b["weight"] for b in buckets])

    inserted: list[dict[str, Any]] = []
    for b, cu_val in zip(buckets, allocated):
        if cu_val <= 0:
            continue
        conn.execute(
            "INSERT INTO colab_cu_ledger(pool_id, t0, t1, kind, user, project, job_name, attempt_id, "
            "host_id, cu, weight, rate_est, estimated, meta_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
            (
                pool_id, round(t0, 3), round(t1, 3), b["kind"], b["user"],
                b["project"], b["job_name"], b["attempt_id"], b["host_id"],
                cu_val, round(b["weight"], 6), b["rate_est"], _json_dumps({"note": CU_LEDGER_NOTE}),
            ),
        )
        inserted.append({**b, "cu": cu_val, "t0": round(t0, 3), "t1": round(t1, 3), "estimated": True})
    # P1-09 / P2-D：余额差分实际落账后，按单次 GROUP BY 批量刷新关联 attempt 的对账进度（仅账本覆盖过 end_ts 才清暂估，未覆盖尾段保留 provisional_cu）
    settled_aids = sorted({str(b["attempt_id"]) for b, cu_val in zip(buckets, allocated) if cu_val > 0 and b.get("attempt_id")})
    if settled_aids:
        rate_by_aid = {
            str(b["attempt_id"]): float(b["rate_est"])
            for b, cu_val in zip(buckets, allocated)
            if cu_val > 0 and b.get("attempt_id") and isinstance(b.get("rate_est"), (int, float)) and float(b["rate_est"]) > 0
        }
        ph = ",".join("?" for _ in settled_aids)
        led_totals = {
            str(r[0]): (round(float(r[1] or 0.0), 4), float(r[2]) if r[2] is not None else None)
            for r in conn.execute(
                f"SELECT attempt_id, COALESCE(SUM(cu), 0.0), MAX(t1) FROM colab_cu_ledger WHERE attempt_id IN ({ph}) GROUP BY attempt_id",
                settled_aids,
            ).fetchall()
            if r[0] is not None
        }
        att_rows_s = conn.execute(
            f"SELECT attempt_id, status, start_ts, end_ts, meta_json FROM colab_attempts WHERE attempt_id IN ({ph})",
            settled_aids,
        ).fetchall()
        for aid_s, a_st, st0, st1, am_raw in att_rows_s:
            aid_k = str(aid_s)
            tot_cu, led_max_t1 = led_totals.get(aid_k, (0.0, None))
            am = _json_loads_dict(am_raw)
            am["reconciled_cu"] = tot_cu
            am["reconciled_at"] = round(t1, 3)
            is_fin = st1 is not None and str(a_st) in ("done", "failed", "killed", "unknown")
            if is_fin:
                s0 = float(st0 or t0)
                s1 = max(s0, float(st1))
                if led_max_t1 is not None and led_max_t1 >= s1 - 1e-3:
                    am["cu_estimated"] = False
                    am["provisional_cu"] = 0.0
                else:
                    am["cu_estimated"] = True
                    r_v = am.get("cu_rate") or am.get("rate_delta") or rate_by_aid.get(aid_k)
                    am["provisional_cu"] = _estimate_uncovered_tail_cu(
                        s0, s1, tot_cu, led_max_t1, rate=r_v, prev_provisional=float(am.get("provisional_cu") or 0.0),
                    )
            else:
                am["cu_estimated"] = True
            res_v = float(am.get("reserved_cu") or 0.0)
            if res_v > 0.0:
                am["cu_diff"] = round(tot_cu - res_v, 4)
            conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (_json_dumps(am), aid_k))
    return inserted


def save_provider_state(
    owner: str,
    pstate: dict[str, Any],
    *,
    patch: Mapping[str, Any] | None = None,
    explicit_updated: bool = False,
    prev_balance: float | None = None,
    prev_updated: float | None = None,
    prev_rate: float | None = None,
    active_recs: Sequence[Mapping[str, Any]] = (),
    fifo_fn: Callable[[dict[str, Any], float | None, float, float | None, float | None, float], None] | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """在 SQLite 写事务内读取最新 provider_state，按字段增量合并并按单调高水位余额基准触发 FIFO 与整数守恒拆账（P1-10/P2-06）。"""
    ensure_migrated()
    now = util.now() if t is None else float(t)
    canon_owner = _canonical_user(owner)
    grant_tol = _cu_grant_tol()

    with DB.colab_write_tx("保存 Colab 池账本与状态") as conn:
        pid = _ensure_pool_row_in_tx(conn, canon_owner, t=now)
        m_rows = conn.execute("SELECT user FROM colab_pool_members WHERE pool_id = ?", (pid,)).fetchall()
        members = [str(r[0]) for r in m_rows] or [canon_owner]
        row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
        cur_ps = _json_loads_dict(row[0] if row else "{}")

        # 事务内读取权威高水位余额采样基准（绝不回退，杜绝乱序样本导致 CU 重复入账，P1-10）
        cur_hwm_bal = cur_ps.get("balance_hwm", cur_ps.get("balance"))
        cur_hwm_t = cur_ps.get("balance_updated")
        if cur_hwm_t is None and cur_hwm_bal is not None and isinstance(cur_ps.get("updated"), (int, float)):
            cur_hwm_t = float(cur_ps["updated"])
        cur_rate = cur_ps.get("rate")

        merged = dict(cur_ps)
        src = patch if patch is not None else pstate
        has_balance_key = ("balance" in src)
        has_balance_in_req = (has_balance_key and src["balance"] is not None)
        req_ts = src.get("updated") if isinstance(src.get("updated"), (int, float)) else now
        req_t = float(req_ts)

        is_older_sample = isinstance(cur_hwm_t, (int, float)) and req_t < float(cur_hwm_t)
        is_same_sample = isinstance(cur_hwm_t, (int, float)) and req_t == float(cur_hwm_t)

        # 判断余额样本是否推进高水位结算基准；显式传 {"balance": None} 保留清空展示态语义（不动 balance_hwm 且不生成虚假账本，R1 P2-2）
        balance_settled = False
        delta_cu = 0.0
        settle_t0: float | None = None
        if has_balance_key and src["balance"] is None:
            if not (explicit_updated and is_older_sample):
                merged["balance"] = None
        elif has_balance_in_req:
            new_bal_f = float(src["balance"])
            if not is_older_sample and not is_same_sample:
                balance_settled = True
                if isinstance(cur_hwm_bal, (int, float)) and isinstance(cur_hwm_t, (int, float)) and req_t > float(cur_hwm_t):
                    settle_t0 = float(cur_hwm_t)
                    if new_bal_f < float(cur_hwm_bal):
                        delta_cu = float(cur_hwm_bal) - new_bal_f
                    elif new_bal_f > float(cur_hwm_bal) + grant_tol:
                        req_rate = src.get("rate") if isinstance(src.get("rate"), (int, float)) else cur_rate
                        eff_r = min(float(req_rate or 0.0), float(cur_rate or 0.0))
                        delta_cu = eff_r * (req_t - float(cur_hwm_t)) / 3600.0
                merged["balance"] = new_bal_f
                merged["balance_hwm"] = new_bal_f
                merged["balance_updated"] = req_t
            elif is_older_sample and not explicit_updated and now < float(cur_hwm_t or 0.0):
                # 仅当调用方未传显式 updated 且直接以更早墙钟 t 重置展示态时同步展示值，但高水位基准仍不回退
                merged["balance"] = new_bal_f

        # 合并非余额字段（按独立 metrics_updated 拒绝乱序旧 rate/active 样本；余额与 Drive 互不覆盖，P2-1）
        cur_m_t = cur_ps.get("metrics_updated")
        is_older_metrics = isinstance(cur_m_t, (int, float)) and req_t < float(cur_m_t)
        allow_clock_reset_metrics = bool(not explicit_updated and now < float(cur_m_t or 0.0) and ("balance" in src))
        skip_stale_metrics = bool((explicit_updated and (is_older_sample or is_older_metrics)) or (is_older_metrics and not allow_clock_reset_metrics))
        for k, v in src.items():
            if k in ("balance", "balance_hwm", "balance_updated", "updated", "metrics_updated"):
                continue
            if skip_stale_metrics and k in ("rate", "active", "active_at"):
                continue
            if k == "drive_summary":
                if v is not None:
                    merged["drive_summary"] = normalize_drive_summary(v, members, at=now)
                else:
                    merged["drive_summary"] = None
            elif k == "drive":
                if isinstance(v, Mapping):
                    dv = dict(v)
                    if dv.get("pool_summary") is not None:
                        norm_ds = normalize_drive_summary(dv["pool_summary"], members, at=now)
                        dv["pool_summary"] = norm_ds
                        merged["drive_summary"] = norm_ds
                    merged["drive"] = dv
                else:
                    merged["drive"] = v
            else:
                merged[k] = v

        # 仅在有效推进高水位的余额变化时同步推进 FIFO 账本（与按人拆账共享同一有效余额样本）
        if balance_settled and fifo_fn is not None:
            fifo_fn(
                merged,
                float(cur_hwm_bal) if isinstance(cur_hwm_bal, (int, float)) else None,
                float(merged["balance"]),
                float(cur_hwm_t) if isinstance(cur_hwm_t, (int, float)) else None,
                float(cur_rate) if isinstance(cur_rate, (int, float)) else None,
                req_t,
            )

        if ("active" in src or "rate" in src) and not skip_stale_metrics:
            cur_m_upd = merged.get("metrics_updated")
            if not isinstance(cur_m_upd, (int, float)) or req_t >= float(cur_m_upd):
                merged["metrics_updated"] = req_t

        cur_u = merged.get("updated")
        if not skip_stale_metrics:
            if is_older_sample and not explicit_updated and now < float(cur_hwm_t or 0.0):
                merged["updated"] = req_t
            elif balance_settled or ("active" in src) or ("rate" in src) or (cur_u is None):
                if not isinstance(cur_u, (int, float)) or req_t > float(cur_u):
                    merged["updated"] = req_t

        pending_spans = [
            dict(x) for x in (merged.get("pending_inst_spans") or ())
            if isinstance(x, Mapping) and x.get("host_id")
        ]
        # 余额推进高水位结算后自动裁剪已完全 <= req_t 的待结算实例区间（零 Schema 变更，R3 P2-2）
        if balance_settled:
            kept_spans = [
                sp for sp in pending_spans
                if not isinstance(sp.get("ended_at"), (int, float)) or float(sp["ended_at"]) > req_t
            ]
            if kept_spans:
                merged["pending_inst_spans"] = kept_spans[-200:]
            else:
                merged.pop("pending_inst_spans", None)

        synced_ps, _ = _sync_pstate_drive_views(merged, members)
        conn.execute(
            "UPDATE colab_pools SET provider_state = ?, updated_at = ? WHERE pool_id = ?",
            (_json_dumps(synced_ps), now, pid),
        )

        if balance_settled and settle_t0 is not None and delta_cu > 0:
            new_act = synced_ps.get("active")
            combined_recs: list[Mapping[str, Any]] = list(active_recs)
            if pending_spans:
                combined_recs.extend(pending_spans)
            _settle_cu_delta_in_tx(
                conn, pid, canon_owner,
                t0=settle_t0, t1=req_t,
                delta_cu=delta_cu,
                active_count=int(new_act) if isinstance(new_act, int) else None,
                active_recs=combined_recs,
            )
        if balance_settled:
            _clear_covered_provisional_in_tx(conn, pid, req_t)
        DB.colab_bump_gen(conn, kind="balance")
    return synced_ps


def record_ended_instance(
    owner: str,
    span: Mapping[str, Any] | None,
    *,
    last_ended_at: float | None = None,
    create_if_missing: bool = False,
    t: float | None = None,
) -> None:
    """持久化已结束/将清理/被替换的临时实例计费区间与 last_ended_at（备机静默跳过、零 Schema 变更，R3 P2-2）。"""
    if not LS.primary():
        return
    if not isinstance(owner, str) or not USER_ID_RE.fullmatch(owner):
        return
    ensure_migrated()
    now = util.now() if t is None else float(t)
    canon_owner = _canonical_user(owner)
    pid = colab_pool_id(canon_owner)

    with DB.colab_write_tx("记录已结束临时实例待结算计费区间") as conn:
        row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            if not create_if_missing:
                return
            _ensure_pool_row_in_tx(conn, canon_owner, t=now)
            row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
        cur_ps = _json_loads_dict(row[0] if row else "{}")
        changed = False

        if isinstance(last_ended_at, (int, float)) and not isinstance(last_ended_at, bool):
            et = round(float(last_ended_at), 3)
            prev_end = cur_ps.get("last_ended_at")
            if not isinstance(prev_end, (int, float)) or et > float(prev_end):
                cur_ps["last_ended_at"] = et
                changed = True

        if isinstance(span, Mapping):
            hid = str(span.get("host_id") or "")
            iid = str(span.get("instance_id") or "")
            s0 = span.get("started_at")
            e1 = span.get("ended_at")
            if (
                hid
                and isinstance(s0, (int, float)) and not isinstance(s0, bool)
                and isinstance(e1, (int, float)) and not isinstance(e1, bool)
            ):
                s0_f = round(float(s0), 3)
                e1_f = round(float(e1), 3)
                cur_hwm_t = cur_ps.get("balance_updated")
                if e1_f > s0_f and (not isinstance(cur_hwm_t, (int, float)) or e1_f > float(cur_hwm_t)):
                    cr = span.get("cu_rate")
                    cu_r = round(float(cr), 4) if isinstance(cr, (int, float)) and not isinstance(cr, bool) and cr > 0 else None
                    entry: dict[str, Any] = {
                        "host_id": hid,
                        "instance_id": iid,
                        "project": str(span.get("project") or "") or None,
                        "colab_pool": str(span.get("colab_pool") or "") or None,
                        "billing_kind": str(span.get("billing_kind") or "") or None,
                        "started_at": s0_f,
                        "ended_at": e1_f,
                        "cu_rate": cu_r,
                        "state": "down",
                    }
                    raw_list = [dict(x) for x in (cur_ps.get("pending_inst_spans") or ()) if isinstance(x, Mapping) and x.get("host_id")]
                    # 裁剪已完全落在最新余额高水位之前的旧区间
                    if isinstance(cur_hwm_t, (int, float)):
                        raw_list = [
                            x for x in raw_list
                            if not isinstance(x.get("ended_at"), (int, float)) or float(x["ended_at"]) > float(cur_hwm_t)
                        ]
                    merged_hit = False
                    for idx, ex in enumerate(raw_list):
                        if str(ex.get("host_id") or "") == hid and str(ex.get("instance_id") or "") == iid:
                            ex_s0 = float(ex.get("started_at") or s0_f)
                            ex_e1 = float(ex.get("ended_at") or e1_f)
                            ex["started_at"] = round(min(ex_s0, s0_f), 3)
                            ex["ended_at"] = round(max(ex_e1, e1_f), 3)
                            if cu_r is not None:
                                ex["cu_rate"] = cu_r
                            if entry["colab_pool"]:
                                ex["colab_pool"] = entry["colab_pool"]
                            if entry["billing_kind"]:
                                ex["billing_kind"] = entry["billing_kind"]
                            raw_list[idx] = ex
                            merged_hit = True
                            break
                    if not merged_hit:
                        raw_list.append(entry)
                    cur_ps["pending_inst_spans"] = raw_list[-200:]
                    changed = True

        if changed:
            conn.execute(
                "UPDATE colab_pools SET provider_state = ?, updated_at = ? WHERE pool_id = ?",
                (_json_dumps(cur_ps), now, pid),
            )
            DB.colab_bump_gen(conn, kind="balance")


def save_drive_summary(
    pool_id: str,
    summary: Mapping[str, Any],
    *,
    who: Actor | str | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """在写事务内增量更新池级 Drive 按人聚合摘要（不覆盖并发同步的余额字段，供 #1172 调用）。"""
    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    owner = colab_pool_owner(pid)
    assert owner is not None
    now = util.now() if t is None else float(t)
    with DB.colab_write_tx("更新 Colab 池 Drive 摘要") as conn:
        _ensure_pool_row_in_tx(conn, owner, t=now)
        _require_member_in_tx(conn, pid, who)
        row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
        pstate = _json_loads_dict(row[0] if row else "{}")
        m_rows = conn.execute("SELECT user FROM colab_pool_members WHERE pool_id = ?", (pid,)).fetchall()
        members = [str(r[0]) for r in m_rows] or [_canonical_user(owner)]
        norm = normalize_drive_summary(summary, members, at=now)
        pstate["drive_summary"] = norm
        if isinstance(pstate.get("drive"), Mapping):
            dr = dict(pstate["drive"])
            dr["pool_summary"] = norm
            pstate["drive"] = dr
        conn.execute(
            "UPDATE colab_pools SET provider_state = ?, updated_at = ? WHERE pool_id = ?",
            (_json_dumps(pstate), now, pid),
        )
        DB.colab_bump_gen(conn, kind="balance")
    return norm


def _cu_ledger_in_conn(
    conn: sqlite3.Connection,
    pool_id: str,
    *,
    since: float | None = None,
    until: float | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    clauses = ["pool_id = ?"]
    params: list[Any] = [pool_id]
    if since is not None:
        clauses.append("t1 >= ?")
        params.append(float(since))
    if until is not None:
        clauses.append("t0 <= ?")
        params.append(float(until))
    where = " AND ".join(clauses)
    agg_rows = conn.execute(
        f"SELECT kind, user, SUM(CAST(ROUND(cu * {CU_UNIT_SCALE}) AS INTEGER)) FROM colab_cu_ledger WHERE {where} GROUP BY kind, user",
        params,
    ).fetchall()
    by_kind_u: dict[str, int] = {k: 0 for k in ("pool_job", "pool_idle", "personal", "external")}
    by_user_u: dict[str, dict[str, int]] = {}
    total_u = 0
    for kind, user, units in agg_rows:
        ks = str(kind)
        us = str(user or "")
        u = int(units or 0)
        if ks in by_kind_u:
            by_kind_u[ks] += u
        total_u += u
        if us:
            ub = by_user_u.setdefault(us, {"pool_job": 0, "pool_idle": 0, "personal": 0, "external": 0, "total": 0})
            if ks in ub:
                ub[ks] += u
            ub["total"] += u

    by_kind = {k: round(u / float(CU_UNIT_SCALE), 4) for k, u in by_kind_u.items()}
    by_user = {us: {k: round(u / float(CU_UNIT_SCALE), 4) for k, u in d.items()} for us, d in by_user_u.items()}
    total_cu = round(total_u / float(CU_UNIT_SCALE), 4)

    raw_rows = conn.execute(
        f"SELECT id, t0, t1, kind, user, project, job_name, attempt_id, host_id, cu, weight, rate_est, estimated "
        f"FROM colab_cu_ledger WHERE {where} ORDER BY t1 DESC, id DESC LIMIT ?",
        [*params, max(1, min(int(limit), 1000))],
    ).fetchall()
    rows = [
        {
            "id": int(r[0]), "t0": float(r[1]), "t1": float(r[2]), "kind": str(r[3]),
            "user": str(r[4]), "project": r[5], "job_name": r[6], "attempt_id": r[7],
            "host_id": r[8], "cu": round(float(r[9]), 4), "weight": float(r[10]),
            "rate_est": float(r[11]) if r[11] is not None else None,
            "estimated": bool(r[12]),
        }
        for r in raw_rows
    ]
    return {
        "pool_id": pool_id,
        "estimated": True,
        "note": CU_LEDGER_NOTE,
        "total_cu": total_cu,
        "by_kind": by_kind,
        "by_user": by_user,
        "rows": rows,
    }


def cu_ledger(
    pool_id: str,
    *,
    who: Actor | str | None = None,
    since: float | None = None,
    until: float | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """查询指定 Colab 池的按人 CU 拆账明细与汇总（任意多成员聚合，防枚举鉴权）。"""
    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    with DB.colab_read_conn() as conn:
        if conn is None:
            return _empty_cu_ledger(pid)
        return _cu_ledger_in_conn(conn, pid, since=since, until=until, limit=limit)


# ==============================================================================
# 项目生命周期门禁、执行尝试（attempt_id）与卡槽租约（colab_leases）状态机
# ==============================================================================

def _is_project_archived(project: str) -> bool:
    return project in PJ.archived()


def _require_project_active(project: str) -> None:
    """确认项目已登记且未归档（P1-18：归档/删除后拒绝新增工作与租约）。"""
    from . import api as API
    if not project or not PJ.ID_RE.fullmatch(project):
        raise ColabPoolError(400, "缺少或非法的项目 id")
    if bad := API.unknown_project(project, require=True):
        raise ColabPoolError(404 if "没有项目" in bad else 409, bad)
    if _is_project_archived(project):
        raise ColabPoolError(409, f"项目 {project} 已归档，禁止新增或修改队列工作")


def _expire_stale_leases_in_tx(conn: sqlite3.Connection, pool_id: str, now: float) -> int:
    """将已超过 expires_at 的活跃租约统一按真实到期时刻置为 expired，并联动未结束尝试转 stopping（P1-4/P1-5）。"""
    exp_rows = conn.execute(
        "SELECT lease_id, attempt_id, expires_at FROM colab_leases "
        "WHERE pool_id = ? AND state = 'active' AND expires_at IS NOT NULL AND expires_at <= ?",
        (pool_id, now),
    ).fetchall()
    if not exp_rows:
        return 0
    for lid, aid, exp_at in exp_rows:
        eff_rel = float(exp_at) if exp_at is not None else now
        conn.execute(
            "UPDATE colab_leases SET state = 'expired', released_at = COALESCE(released_at, ?) WHERE lease_id = ?",
            (eff_rel, str(lid)),
        )
        if aid:
            aid_s = str(aid)
            conn.execute(
                "UPDATE colab_attempts SET status = 'stopping' WHERE attempt_id = ? AND status = 'running'",
                (aid_s,),
            )
            conn.execute(
                "UPDATE colab_jobs SET status = 'stopping', updated_at = ? "
                "WHERE current_attempt_id = ? AND status = 'running'",
                (now, aid_s),
            )
    DB.colab_bump_gen(conn)
    return len(exp_rows)


def _expire_stale_leases_committed(pool_id: str, now: float) -> int:
    """在独立小事务内先行提交到期租约与关联尝试的 stopping 收敛，防止后续签租抛 409 回滚导致永久占槽（终审 P1-1）。"""
    with DB.colab_write_tx("收敛已到期的 Colab 池卡槽租约") as conn:
        return _expire_stale_leases_in_tx(conn, pool_id, now)


def _check_pool_capacity_in_tx(
    conn: sqlite3.Connection,
    pool_id: str,
    host_id: str,
    now: float,
    *,
    allow_upgrade_idle_host: bool = False,
    expected_launch_op_id: str | None = None,
    grab: Mapping[str, Any] | None = None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
) -> tuple[int, str | None]:
    """铁律 3 全池唯一容量守门（与 _occupied_pool_slots_in_conn 完全同源）：
    检查 max_concurrent（计入 active/releasing 租约 + 未收尾尝试 + 无租约 releasing/launching 热卡 + 在途抢卡任务，P0-V04/P1-Q02）
    及同 host_id 唯一活跃租约约束（带 reserved/launch_op_id 的预留租约仅在 expected_launch_op_id 精确匹配时才允许升级，P1-02）。"""
    _expire_stale_leases_in_tx(conn, pool_id, now)
    prow = conn.execute("SELECT max_concurrent, provider_state FROM colab_pools WHERE pool_id = ?", (pool_id,)).fetchone()
    max_c = int(prow[0]) if prow else DEFAULT_MAX_CONCURRENT
    eff_grab = grab if grab is not None else (_norm_colab_grab(_json_loads_dict(prow[1]).get("grab")) if prow else _blank_colab_grab())

    existing_att = conn.execute(
        "SELECT attempt_id, status FROM colab_attempts WHERE host_id = ? AND status IN ('running', 'stopping') LIMIT 1",
        (host_id,),
    ).fetchone()
    if existing_att is not None:
        raise ColabPoolError(
            409,
            f"实例 {host_id} 仍有未确认收尾的执行尝试（{existing_att[0]}，状态 {existing_att[1]}），禁止重复签发",
        )

    existing_host = conn.execute(
        "SELECT lease_id, pool_id, job_id, state, meta_json FROM colab_leases "
        "WHERE host_id = ? AND state IN ('active', 'releasing')",
        (host_id,),
    ).fetchone()
    if existing_host is not None:
        e_lid, e_pid, e_jid, e_st, e_meta_s = existing_host
        e_meta = _json_loads_dict(e_meta_s)
        res_op = str(e_meta.get("launch_op_id") or "").strip()
        is_reserved = bool(e_meta.get("reserved")) or bool(res_op)
        if allow_upgrade_idle_host and str(e_pid) == pool_id and e_jid is None and str(e_st) == "active":
            if (not is_reserved) or (expected_launch_op_id is not None and res_op == str(expected_launch_op_id)):
                return max_c, str(e_lid)
        raise ColabPoolError(409, f"实例 {host_id} 已有未释放租约（{e_lid}，状态 {e_st}），禁止重复签发")

    occupied = _occupied_pool_slots_in_conn(
        conn, pool_id, eff_grab, now,
        include_inflight_grabs=True,
        exclude_host_id=host_id,
        exclude_task_ids=exclude_task_ids,
    )
    if occupied >= max_c:
        raise ColabPoolError(409, f"Colab 池 {pool_id} 已达最大并发槽位上限（max_concurrent={max_c}，含在途抢卡、释放中与未确认收尾热卡）")
    return max_c, None


def _build_kill_stages(stage: str, *, release: bool) -> dict[str, Any]:
    """构造保卡/释卡停单 4 态反馈（停止已受理 / 进程已退 / 收尾完成 / 释卡已确认，#1171）。"""
    order = ("accepted", "exited", "cleaned", "released") if release else ("accepted", "exited", "cleaned")
    cur = stage if stage in order else order[0]
    idx = order.index(cur)
    return {
        "current": cur,
        "label": KILL_STAGE_LABELS.get(cur, cur),
        "release": bool(release),
        "steps": [
            {"stage": s, "label": KILL_STAGE_LABELS[s], "done": i <= idx}
            for i, s in enumerate(order)
        ],
    }


def _resolve_effective_cu_rate(
    accel: object,
    *,
    cu_rate: object = None,
    rate_delta: object = None,
    spec_rates: dict[str, float] | None = None,
) -> tuple[float | None, str]:
    """统一复用 ephemeral.effective_cu_rate 解析有效 CU/hr 速率与来源（唯一实现，P1-H / P2-04；无观测速率绝不伪造）。"""
    from . import ephemeral as EP
    hd: dict[str, Any] = {}
    if accel:
        hd["accel"] = str(accel)
    if isinstance(cu_rate, (int, float)) and not isinstance(cu_rate, bool) and math.isfinite(float(cu_rate)) and float(cu_rate) > 0:
        hd["cu_rate"] = float(cu_rate)
        r, _ = EP.effective_cu_rate(hd, spec_rates=spec_rates)
        return r, "reported"
    eff_specs = dict(spec_rates or {})
    if isinstance(rate_delta, (int, float)) and not isinstance(rate_delta, bool) and math.isfinite(float(rate_delta)) and float(rate_delta) > 0:
        if accel:
            eff_specs.setdefault(str(accel), float(rate_delta))
            eff_specs.setdefault(_ACCEL_CANON.get(str(accel).strip().lower(), str(accel).strip().upper()), float(rate_delta))
        else:
            return float(rate_delta), "spec_observed"
    r, _ = EP.effective_cu_rate(hd, spec_rates=eff_specs or None)
    if r is None and isinstance(rate_delta, (int, float)) and not isinstance(rate_delta, bool) and math.isfinite(float(rate_delta)) and float(rate_delta) > 0:
        return float(rate_delta), "spec_observed"
    return (r, "spec_observed") if r is not None else (None, "unknown")


def _pool_defaults_in_conn(conn: sqlite3.Connection, pid: str) -> tuple[int, float | None, int]:
    """读取池级默认超时（分钟）、默认单任务 CU 上限与空闲释放秒数（P2-04）。"""
    row = conn.execute(
        "SELECT default_timeout_min, default_max_cu, idle_release_s FROM colab_pools WHERE pool_id = ?",
        (pid,),
    ).fetchone()
    if row is None:
        return DEFAULT_TIMEOUT_MIN, None, DEFAULT_IDLE_RELEASE_S
    def_tm = int(row[0]) if row[0] is not None and int(row[0]) > 0 else DEFAULT_TIMEOUT_MIN
    def_cu = float(row[1]) if isinstance(row[1], (int, float)) and float(row[1]) > 0 else None
    idle_s = int(row[2]) if row[2] is not None else DEFAULT_IDLE_RELEASE_S
    return def_tm, def_cu, idle_s


def _effective_job_limits(
    hints: Mapping[str, Any] | None,
    *,
    default_timeout_min: int | float | None = None,
    default_max_cu: float | None = None,
) -> tuple[float | None, float | None]:
    """合并任务行尾提示与池默认配置（任务显式提示优先，缺失时继承池默认值，P2-04）。"""
    h = hints if isinstance(hints, Mapping) else {}
    raw_tm = h.get("timeout_min")
    if isinstance(raw_tm, (int, float)) and not isinstance(raw_tm, bool) and math.isfinite(float(raw_tm)) and float(raw_tm) > 0:
        tm_v: float | None = float(raw_tm)
    elif isinstance(default_timeout_min, (int, float)) and not isinstance(default_timeout_min, bool) and float(default_timeout_min) > 0:
        tm_v = float(default_timeout_min)
    else:
        tm_v = None
    cu_v = _job_max_cu(h)
    if cu_v is None and isinstance(default_max_cu, (int, float)) and not isinstance(default_max_cu, bool) and math.isfinite(float(default_max_cu)) and float(default_max_cu) > 0:
        cu_v = float(default_max_cu)
    return tm_v, cu_v


def _pool_balance_cu_in_conn(conn: sqlite3.Connection, pid: str) -> float | None:
    row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
    if row is None:
        return None
    ps = _json_loads_dict(row[0])
    bal = ps.get("balance")
    if isinstance(bal, (int, float)) and not isinstance(bal, bool) and math.isfinite(float(bal)) and float(bal) >= 0.0:
        return float(bal)
    return None


def _reserved_cu_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    now: float,
    *,
    grab: Mapping[str, Any] | None = None,
    exclude_attempt_id: str | None = None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
) -> float:
    """汇总当前池内所有并发预留 CU（活跃/释放中租约 + 在途抢卡任务 new 预留，P1-08）。"""
    rows = conn.execute(
        "SELECT attempt_id, meta_json FROM colab_leases WHERE pool_id = ? "
        "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))",
        (pid, now),
    ).fetchall()
    total = 0.0
    for aid, mjson in rows:
        if exclude_attempt_id and aid and str(aid) == exclude_attempt_id:
            continue
        meta = _json_loads_dict(mjson)
        rcu = meta.get("reserved_cu")
        if isinstance(rcu, (int, float)) and not isinstance(rcu, bool) and math.isfinite(float(rcu)) and float(rcu) > 0.0:
            total += float(rcu)
    eff_grab = grab
    bal_updated: float | None = None
    has_balance = False
    prow = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
    if prow is not None:
        ps_d = _json_loads_dict(prow[0])
        if eff_grab is None:
            eff_grab = _norm_colab_grab(ps_d.get("grab"))
        has_balance = isinstance(ps_d.get("balance"), (int, float)) and not isinstance(ps_d.get("balance"), bool)
        # P1-H：仅以真实余额刷新时间戳 balance_updated 判定对账边界（绝不以仅更新 rate/active 的 updated 误清暂估占用）
        bu = ps_d.get("balance_updated")
        if isinstance(bu, (int, float)) and not isinstance(bu, bool):
            bal_updated = float(bu)
        elif has_balance:
            bal_updated = 0.0
    if isinstance(eff_grab, Mapping):
        for gt in eff_grab.get("tasks") or []:
            if not isinstance(gt, Mapping):
                continue
            if str(gt.get("status") or "") not in ("submitting", "running", "handoff", "needs_reconcile"):
                continue
            if exclude_task_ids and str(gt.get("id") or "") in exclude_task_ids:
                continue
            att = gt.get("attempt") if isinstance(gt.get("attempt"), Mapping) else {}
            if att.get("refused"):
                continue
            rcu = att.get("reserved_cu")
            if isinstance(rcu, (int, float)) and not isinstance(rcu, bool) and math.isfinite(float(rcu)) and float(rcu) > 0.0:
                total += float(rcu)
    # P1-H：余额滞后期间，将尚未被真实余额差分对账的近期已结案 attempt 的 provisional_cu 保留为占用，防基于旧余额超订
    if bal_updated is not None:
        unrec_rows = conn.execute(
            "SELECT attempt_id, meta_json FROM colab_attempts "
            "WHERE pool_id = ? AND status IN ('done', 'failed', 'killed', 'unknown') AND end_ts IS NOT NULL AND end_ts > ?",
            (pid, bal_updated + 1e-3),
        ).fetchall()
        for u_aid, u_mjson in unrec_rows:
            if exclude_attempt_id and str(u_aid) == exclude_attempt_id:
                continue
            um = _json_loads_dict(u_mjson)
            if um.get("cu_estimated") is True:
                pcu = um.get("provisional_cu")
                if isinstance(pcu, (int, float)) and not isinstance(pcu, bool) and math.isfinite(float(pcu)) and float(pcu) > 0.0:
                    total += float(pcu)
    return round(total, 6)


def _job_max_cu(hints: Mapping[str, Any] | None) -> float | None:
    if not isinstance(hints, Mapping):
        return None
    raw = hints.get("max_cu")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)) and float(raw) > 0.0:
        return float(raw)
    return None


def _reserve_cu_check_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    max_cu: float | None,
    now: float,
    *,
    grab: Mapping[str, Any] | None = None,
    exclude_attempt_id: str | None = None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
    balance_cu: Any = _UNSET_BAL,
    reserved_cu: float | None = None,
) -> tuple[bool, float, str]:
    """分配/绑定/抢卡前做并发 CU 余额预留防超订（支持候选筛选单次预取防 N+1 查询，#1171 / P1-08 / P2-02）。"""
    if max_cu is None or max_cu <= 0.0:
        return True, 0.0, ""
    need = round(float(max_cu), 4)
    bal = _pool_balance_cu_in_conn(conn, pid) if balance_cu is _UNSET_BAL else balance_cu
    if bal is not None:
        reserved = (
            float(reserved_cu)
            if reserved_cu is not None
            else _reserved_cu_in_conn(conn, pid, now, grab=grab, exclude_attempt_id=exclude_attempt_id, exclude_task_ids=exclude_task_ids)
        )
        avail = max(0.0, float(bal) - reserved)
        if avail + 1e-6 < need:
            return False, 0.0, f"Colab 池 {pid} 可用 CU 余额不足（可用 {avail:.2f} < 需预留 {need:.2f}，池余额 {float(bal):.2f}，已并发预留 {reserved:.2f}）"
    return True, need, ""


def _job_matches_card(job: Mapping[str, Any], card: Mapping[str, Any] | None) -> bool:
    """统一校验待跑任务与目标 Colab 卡的 CPU/GPU 类型、GPU 数量、型号与 high_mem 要求（#1171 / P1-M）。"""
    hints = job.get("hints") if isinstance(job.get("hints"), Mapping) else {}
    if hints.get("gpu_conflict"):
        return False
    raw_ngpu = hints.get("ngpu", 1)
    ngpu = int(raw_ngpu) if isinstance(raw_ngpu, (int, float)) and not isinstance(raw_ngpu, bool) else 1
    # Colab 池单实例最多 1 张 GPU：ngpu > 1 的多卡任务绝不匹配任何单卡 Colab
    if ngpu > 1:
        return False
    want_gpu = hints.get("gpu")
    wg_low = want_gpu.strip().lower() if isinstance(want_gpu, str) and want_gpu.strip() else ""
    if wg_low in ("none", "cpu") and ngpu >= 1:
        return False
    if wg_low and wg_low not in ("none", "cpu") and ngpu == 0:
        return False
    if not isinstance(card, Mapping):
        return True
    card_acc = str(card.get("accel") or "CPU").strip()
    card_canon = _ACCEL_CANON.get(card_acc.lower(), card_acc.upper())
    is_cpu_card = (card_canon == "CPU")
    if wg_low:
        if wg_low in ("none", "cpu"):
            if not is_cpu_card:
                return False
        else:
            want_canon = _ACCEL_CANON.get(wg_low, str(want_gpu).strip().upper())
            if card_canon != want_canon:
                return False
    elif ngpu >= 1 and is_cpu_card:
        # 未写 gpu= 但任务需要 GPU（缺省 ngpu=1），绝不匹配纯 CPU 卡
        return False
    if hints.get("high_mem") is True and not bool(card.get("high_mem")):
        return False
    return True


def _reconcile_attempt_cu_in_tx(
    conn: sqlite3.Connection,
    attempt_id: str,
    *,
    now: float,
    actual_cu: float | None = None,
) -> dict[str, Any]:
    """尝试结束时做 CU 对账（P1-09）：
    - 严禁将终态暂估值写入 colab_cu_ledger（避免与后续余额差分拆账重复累计，破坏万分之一 CU 整数守恒）；
    - 实测账本已覆盖则记为最终 reconciled_cu；尚无实测账本时仅把 provisional_cu 存于 attempt.meta_json，待余额差分同步自动覆盖。"""
    row = conn.execute(
        "SELECT pool_id, project, job_name, host_id, submitted_by, start_ts, end_ts, meta_json "
        "FROM colab_attempts WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    if row is None:
        return {}
    pid, proj, jname, hid, sub, st0, st1, mjson = row
    meta = _json_loads_dict(mjson)
    s0 = float(st0 or now)
    s1 = max(s0, float(st1 or now))
    led_row = conn.execute(
        "SELECT COALESCE(SUM(cu), 0.0), MAX(t1) FROM colab_cu_ledger WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    ledger_cu = float(led_row[0] or 0.0) if led_row else 0.0
    ledger_t1 = float(led_row[1]) if (led_row and led_row[1] is not None) else None
    rate = meta.get("cu_rate") or meta.get("rate_delta")
    rate_f = float(rate) if isinstance(rate, (int, float)) and not isinstance(rate, bool) and float(rate) > 0 else None
    est_cu = round(((s1 - s0) / 3600.0) * rate_f, 4) if rate_f else 0.0
    if isinstance(actual_cu, (int, float)) and not isinstance(actual_cu, bool) and math.isfinite(float(actual_cu)) and float(actual_cu) >= 0:
        reconciled = round(float(actual_cu), 4)
        provisional_tail = 0.0
        estimated_flag = False
    elif ledger_cu > 0.0 and ledger_t1 is not None and ledger_t1 >= s1 - 1e-3:
        reconciled = round(ledger_cu, 4)
        provisional_tail = 0.0
        estimated_flag = False
    elif ledger_cu > 0.0:
        # P1-H / P2：复用唯一尾段暂估函数，确保「先部分到账再结束」与「先结束再部分到账」口径 100% 一致
        reconciled = round(ledger_cu, 4)
        provisional_tail = _estimate_uncovered_tail_cu(
            s0, s1, ledger_cu, ledger_t1, rate=rate_f, prev_provisional=float(meta.get("provisional_cu") or 0.0),
        )
        estimated_flag = True
    else:
        reconciled = est_cu
        provisional_tail = est_cu
        estimated_flag = True
    reserved = float(meta.get("reserved_cu") or 0.0)
    if reconciled > 0.0 or reserved > 0.0 or meta.get("max_cu"):
        meta["provisional_cu"] = provisional_tail
        meta["reconciled_cu"] = reconciled
        meta["cu_estimated"] = estimated_flag
        meta["reconciled_at"] = round(now, 3)
        if reserved > 0.0:
            meta["cu_diff"] = round(reconciled - reserved, 4)
        conn.execute(
            "UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?",
            (_json_dumps(meta), attempt_id),
        )
    return {"reconciled_cu": reconciled, "provisional_cu": provisional_tail, "cu_estimated": estimated_flag, "reserved_cu": reserved, "max_cu": meta.get("max_cu")}


def _is_cpu_only_hints(hints: Mapping[str, Any] | None) -> bool:
    """判定任务提示是否声明纯 CPU（唯一实现，覆盖 ngpu==0、gpus==0、gpu='cpu'/'none'、accel='CPU'、is_cpu_only；绝不把设备编号 gpu='0' 误判为纯 CPU）。"""
    if not isinstance(hints, Mapping):
        return False
    if hints.get("is_cpu_only") is True:
        return True
    acc = str(hints.get("accel") or "").strip().upper()
    if acc == "CPU":
        return True
    gpu_val = hints.get("gpu")
    if isinstance(gpu_val, str) and gpu_val.strip().upper() in ("CPU", "NONE"):
        return True
    for k in ("ngpu", "gpus"):
        if k not in hints or hints[k] is None:
            continue
        v = hints[k]
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v == 0:
            return True
        if isinstance(v, str) and v.strip() == "0":
            return True
    return False


def record_attempt_start(
    pool_id: str,
    project: str,
    jobs_name: str,
    job_name: str,
    *,
    host_id: str,
    instance_id: str | None = None,
    attempt_id: str | None = None,
    submitted_by: str | None = None,
    rate_delta: float | None = None,
    cu_rate: float | None = None,
    accel: str | None = None,
    expires_at: float | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """将池内 queued 任务原子 CAS 置为 running 并签发唯一 colab_attempts 与 colab_leases（P1-02/P1-06/P1-07/P1-18）。"""
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else float(t)
    aid = attempt_id or f"att-{uuid.uuid4().hex[:12]}"
    lid = f"lease-{uuid.uuid4().hex[:12]}"
    meta: dict[str, Any] = {}
    if rate_delta is not None and rate_delta > 0:
        meta["rate_delta"] = float(rate_delta)
    if cu_rate is not None and cu_rate > 0:
        meta["cu_rate"] = float(cu_rate)
    if accel and isinstance(accel, str) and accel.strip():
        meta["accel"] = _ACCEL_CANON.get(accel.strip().lower(), accel.strip())

    with PJ._reg_locked():
        _require_project_active(project)
        _expire_stale_leases_committed(pid, now)
        with DB.colab_write_tx("记录 Colab 池任务启动") as conn:
            qrow = conn.execute(
                "SELECT queue_id FROM colab_queues WHERE pool_id = ? AND project = ? AND jobs_name = ?",
                (pid, project, jobs_name),
            ).fetchone()
            if qrow is None:
                raise ColabPoolError(404, f"找不到 Colab 池队列 {pid} {jobs_name}")
            jrow = conn.execute(
                "SELECT job_id, submitted_by, status, hints_json FROM colab_jobs WHERE queue_id = ? AND name = ?",
                (int(qrow[0]), job_name),
            ).fetchone()
            if jrow is None:
                raise ColabPoolError(404, f"队列 {jobs_name} 中没有任务 {job_name}")
            job_id = int(jrow[0])
            sub = submitted_by or str(jrow[1] or colab_pool_owner(pid) or "")
            j_hints = _json_loads_dict(jrow[3])
            def_tm, def_cu, _ = _pool_defaults_in_conn(conn, pid)
            eff_tm, max_cu_v = _effective_job_limits(j_hints, default_timeout_min=def_tm, default_max_cu=def_cu)
            # 写事务内重新核对提交者当前仍是池成员（防止撤权后继续领跑，P1-02）
            _require_member_in_tx(conn, pid, sub)
            cu_ok, res_cu, cu_why = _reserve_cu_check_in_conn(conn, pid, max_cu_v, now, exclude_attempt_id=aid)
            if not cu_ok:
                raise ColabPoolError(409, cu_why)
            if eff_tm is not None:
                meta["timeout_min"] = eff_tm
            if max_cu_v is not None:
                meta["max_cu"] = max_cu_v
            if res_cu > 0.0:
                meta["reserved_cu"] = res_cu
            if "accel" not in meta:
                h_acc = j_hints.get("accel")
                if isinstance(h_acc, str) and h_acc.strip():
                    meta["accel"] = _ACCEL_CANON.get(h_acc.strip().lower(), h_acc.strip())
                elif _is_cpu_only_hints(j_hints):
                    meta["accel"] = "CPU"
            # 确认任务没有未释放租约与活跃尝试
            open_lease = conn.execute(
                "SELECT lease_id, state FROM colab_leases WHERE job_id = ? AND state IN ('active', 'releasing')",
                (job_id,),
            ).fetchone()
            if open_lease is not None:
                raise ColabPoolError(409, f"任务 {job_name} 仍有未释放旧租约（{open_lease[0]}，{open_lease[1]}），禁止重复启动")
            open_att = conn.execute(
                "SELECT attempt_id, status FROM colab_attempts WHERE job_id = ? AND status IN ('running', 'stopping')",
                (job_id,),
            ).fetchone()
            if open_att is not None:
                raise ColabPoolError(409, f"任务 {job_name} 已有未结束执行尝试（{open_att[0]}，{open_att[1]}），禁止重复启动")

            # 条件 CAS：仅允许 queued -> running
            cur = conn.execute(
                "UPDATE colab_jobs SET status = 'running', requeue_on_stop = 0, current_attempt_id = ?, "
                "last_host = ?, rc = NULL, start_ts = ?, end_ts = NULL, "
                "log_tail = NULL, last_line = NULL, log_mtime = NULL, artifact_dir = NULL, updated_at = ? "
                "WHERE job_id = ? AND status = 'queued'",
                (aid, host_id, now, now, job_id),
            )
            if cur.rowcount != 1:
                raise ColabPoolError(409, f"任务 {job_name} 当前状态为 {jrow[2]}，不能启动新尝试")

            _max_c, reuse_lid = _check_pool_capacity_in_tx(conn, pid, host_id, now, allow_upgrade_idle_host=True)
            try:
                conn.execute(
                    "INSERT INTO colab_attempts(attempt_id, job_id, pool_id, project, jobs_name, job_name, "
                    "host_id, instance_id, submitted_by, status, start_ts, meta_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)",
                    (aid, job_id, pid, project, jobs_name, job_name, host_id, instance_id, sub, now, _json_dumps(meta)),
                )
            except sqlite3.IntegrityError as e:
                raise ColabPoolError(409, f"执行尝试 {aid} 或活跃尝试冲突：{e}") from e

            if reuse_lid is not None:
                lid = reuse_lid
                conn.execute(
                    "UPDATE colab_leases SET project = ?, job_id = ?, attempt_id = ?, instance_id = COALESCE(?, instance_id), "
                    "holder = ?, heartbeat_at = ?, expires_at = COALESCE(?, expires_at), meta_json = ? "
                    "WHERE lease_id = ? AND state = 'active'",
                    (project, job_id, aid, instance_id, sub, now, expires_at, _json_dumps(meta), reuse_lid),
                )
            else:
                conn.execute(
                    "INSERT INTO colab_leases(lease_id, pool_id, project, job_id, attempt_id, host_id, "
                    "instance_id, holder, state, acquired_at, heartbeat_at, expires_at, meta_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
                    (lid, pid, project, job_id, aid, host_id, instance_id, sub, now, now, expires_at, _json_dumps(meta)),
                )
            DB.colab_bump_gen(conn)
    return {"attempt_id": aid, "lease_id": lid, "job_id": job_id, "pool_id": pid, "host_id": host_id}


def _record_attempt_finish_in_tx(
    conn: sqlite3.Connection,
    attempt_id: str,
    *,
    status: str,
    rc: int | None = None,
    log_text: str | None = None,
    last_line: str | None = None,
    artifact_dir: str | None = None,
    now: float,
) -> dict[str, Any]:
    """在已有 SQLite 写事务内幂等 CAS 结束执行尝试并释放卡槽租约（供 record_attempt_finish 与终态热卡单事务原子回收共用，P1-N03）。"""
    arow = conn.execute(
        "SELECT job_id, pool_id, project, job_name, status, rc FROM colab_attempts WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    if arow is None:
        raise ColabPoolError(404, f"找不到执行尝试 {attempt_id}")
    job_id = int(arow[0]) if arow[0] is not None else None
    old_st = str(arow[4])
    # CAS：仅允许 running/stopping 迁入终态，绝不改写已终态尝试
    cur = conn.execute(
        "UPDATE colab_attempts SET status = ?, rc = ?, end_ts = ?, "
        "log_text = COALESCE(?, log_text), last_line = COALESCE(?, last_line), "
        "log_mtime = CASE WHEN ? IS NOT NULL THEN ? ELSE log_mtime END, "
        "artifact_dir = COALESCE(?, artifact_dir) "
        "WHERE attempt_id = ? AND status IN ('running', 'stopping')",
        (status, rc, now, log_text, last_line, last_line, now, artifact_dir, attempt_id),
    )
    if cur.rowcount == 0:
        return {
            "attempt_id": attempt_id, "job_id": job_id, "status": old_st,
            "rc": arow[5], "already_finished": True,
        }
    conn.execute(
        "UPDATE colab_leases SET state = 'released', released_at = ? "
        "WHERE attempt_id = ? AND state IN ('active', 'releasing')",
        (now, attempt_id),
    )
    final_job_st: str | None = None
    if job_id is not None:
        jrow = conn.execute(
            "SELECT status, requeue_on_stop, submitted_by FROM colab_jobs WHERE job_id = ? AND current_attempt_id = ?",
            (job_id, attempt_id),
        ).fetchone()
        if jrow is not None and str(jrow[0]) in ("running", "stopping"):
            sub_still_member = (not jrow[2]) or _is_member_in_conn(conn, str(arow[1]), str(jrow[2]))
            # P1-11：按已持久化停止意图（stopping + requeue_on_stop）统一折算终态，消除 worker 先报 failed 导致 --requeue 失效的竞态
            if str(jrow[0]) == "stopping" and status == "failed":
                status = "killed"
                conn.execute("UPDATE colab_attempts SET status = 'killed' WHERE attempt_id = ?", (attempt_id,))
            if str(jrow[0]) == "stopping" and int(jrow[1] or 0) == 1 and status == "killed" and sub_still_member:
                final_job_st = "queued"
                conn.execute(
                    "UPDATE colab_jobs SET status = 'queued', requeue_on_stop = 0, current_attempt_id = NULL, "
                    "last_host = NULL, rc = NULL, start_ts = NULL, end_ts = NULL, "
                    "log_tail = NULL, last_line = NULL, log_mtime = NULL, artifact_dir = NULL, updated_at = ? "
                    "WHERE job_id = ? AND current_attempt_id = ?",
                    (now, job_id, attempt_id),
                )
            else:
                job_st = "verify" if status == "unknown" else status
                final_job_st = job_st
                conn.execute(
                    "UPDATE colab_jobs SET status = ?, requeue_on_stop = 0, rc = ?, end_ts = ?, "
                    "log_tail = COALESCE(?, log_tail), last_line = COALESCE(?, last_line), "
                    "log_mtime = CASE WHEN ? IS NOT NULL THEN ? ELSE log_mtime END, "
                    "artifact_dir = COALESCE(?, artifact_dir), updated_at = ? "
                    "WHERE job_id = ? AND current_attempt_id = ?",
                    (job_st, rc, now, log_text, last_line, last_line, now, artifact_dir, now, job_id, attempt_id),
                )
    cu_rec = _reconcile_attempt_cu_in_tx(conn, attempt_id, now=now)
    DB.colab_bump_gen(conn)
    return {
        "attempt_id": attempt_id, "job_id": job_id, "status": status,
        "job_status": final_job_st or status, "rc": rc, "already_finished": False,
        **({"cu_reconcile": cu_rec} if cu_rec else {}),
    }


def record_attempt_finish(
    attempt_id: str,
    *,
    status: str,
    rc: int | None = None,
    log_text: str | None = None,
    last_line: str | None = None,
    artifact_dir: str | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """幂等 CAS 结束执行尝试并释放对应卡槽租约（已终态尝试不可逆转或覆盖，P1-07/P1-16）。"""
    if status not in ("done", "failed", "killed", "unknown"):
        raise ColabPoolError(400, f"非法的尝试终态：{status}")
    now = util.now() if t is None else float(t)
    with DB.colab_write_tx("记录 Colab 池任务结束") as conn:
        return _record_attempt_finish_in_tx(
            conn, attempt_id,
            status=status, rc=rc, log_text=log_text, last_line=last_line, artifact_dir=artifact_dir, now=now,
        )


def _extract_ephemeral_job_log(job_rec: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    """从 EphemeralAgent 任务记录中提取并截断多行日志文本与最后一行（供运行中增量同步与终态落账共用，P2-2）。"""
    if not isinstance(job_rec, Mapping):
        return None, None
    raw_text = job_rec.get("log_text")
    if not isinstance(raw_text, str) or not raw_text:
        raw_tail = job_rec.get("log_tail")
        if isinstance(raw_tail, str) and raw_tail:
            raw_text = raw_tail
        else:
            tail_v = job_rec.get("tail")
            if isinstance(tail_v, list):
                lines = [str(x).rstrip("\r\n") for x in tail_v if x is not None and str(x).strip()]
                raw_text = "\n".join(lines) if lines else None
            elif isinstance(tail_v, str) and tail_v:
                raw_text = tail_v
            else:
                raw_text = None
    log_text: str | None = None
    if isinstance(raw_text, str) and raw_text.strip():
        log_text, _ = _truncate_utf8_tail(raw_text, LOG_MAX_BYTES)
    raw_last = job_rec.get("last_line")
    last_line = str(raw_last).strip()[:500] if isinstance(raw_last, str) and raw_last.strip() else None
    if last_line is None and log_text:
        for ln in reversed(log_text.splitlines()):
            s = ln.strip()
            if s:
                last_line = s[:500]
                break
    if log_text is None and last_line:
        log_text = last_line
    return log_text, last_line


def confirm_instance_stopped(
    host_id: str,
    instance_id: str | None = None,
    *,
    strict_read: bool = False,
    t: float | None = None,
) -> int:
    """实例终态/关闭确认回调：优先采用 ephemeral 记录中的真实完成终态（done/failed/rc）与任务日志，无终态才兜底 killed(143)，并释放全部活跃/释放中租约（P1-06/P1-N03/P1-V08/P2-2）。"""
    if not host_id or not LS.primary():
        return 0
    now = util.now() if t is None else float(t)
    finished = 0
    with DB.colab_read_conn() as conn:
        if conn is None:
            return 0
        a_rows = conn.execute(
            "SELECT attempt_id, instance_id, job_name FROM colab_attempts WHERE host_id = ? AND status IN ('stopping', 'running')",
            (host_id,),
        ).fetchall()
    ep_jobs_by_aid: dict[str, dict[str, Any]] = {}
    ep_any_jobs_by_aid: dict[str, dict[str, Any]] = {}
    if a_rows:
        from . import ephemeral as EP
        ep_path = EP._file(host_id)
        if strict_read:
            ep_rec: Any = None
            if ep_path.exists():
                ep_rec = json.loads(ep_path.read_text(encoding="utf-8"))
                if not isinstance(ep_rec, dict):
                    raise ValueError(f"ephemeral 记录格式损坏：{ep_path.name}")
        else:
            try:
                ep_rec = load_json(ep_path, None)
            except Exception:  # noqa: BLE001
                ep_rec = None
        if isinstance(ep_rec, dict) and (not instance_id or ep_rec.get("instance_id") == instance_id):
            for j in ep_rec.get("jobs") or []:
                if not isinstance(j, Mapping):
                    continue
                jaid = str(DB.row_attempt_id(j) or "").strip()
                # P0-A：实例停机确认仅按 attempt_id 精确匹配终态与日志，池任务严禁无身份按任务名回退防跨租约串账
                if not jaid:
                    continue
                ep_any_jobs_by_aid[jaid] = dict(j)
                if str(j.get("status") or "") in ("done", "failed", "killed"):
                    ep_jobs_by_aid[jaid] = dict(j)
    matched: list[tuple[str, str]] = []
    for aid, a_inst, jname in a_rows:
        if instance_id and a_inst and str(a_inst) != str(instance_id):
            continue
        matched.append((str(aid), str(jname or "")))
    for aid, _jname in matched:
        ep_j = ep_jobs_by_aid.get(aid)
        if ep_j is not None:
            st_real = str(ep_j.get("status") or "killed")
            rc_real = ep_j.get("rc")
            log_t, last_l = _extract_ephemeral_job_log(ep_j)
            res = record_attempt_finish(
                aid,
                status=st_real if st_real in ("done", "failed", "killed", "unknown") else "killed",
                rc=int(rc_real) if isinstance(rc_real, int) and not isinstance(rc_real, bool) else (0 if st_real == "done" else 143),
                log_text=log_t,
                last_line=last_l,
                artifact_dir=str(ep_j.get("artifact_dir")) if ep_j.get("artifact_dir") else None,
                t=now,
            )
        else:
            log_t, last_l = _extract_ephemeral_job_log(ep_any_jobs_by_aid.get(aid))
            res = record_attempt_finish(aid, status="killed", rc=143, log_text=log_t, last_line=last_l, t=now)
        if not res.get("already_finished"):
            finished += 1
    # 同时释放该实例下已确认下线的空转/active/releasing 租约，并统一推进带停止意图的 attempt 至 released（P2-C）
    with DB.colab_write_tx("收敛已下线实例的 Colab 池租约") as conn:
        if instance_id:
            rel_aids = [
                str(r[0]) for r in conn.execute(
                    "SELECT attempt_id FROM colab_attempts WHERE host_id = ? AND (instance_id IS NULL OR instance_id = ?)",
                    (host_id, instance_id),
                ).fetchall()
            ]
            cur = conn.execute(
                "UPDATE colab_leases SET state = 'released', released_at = COALESCE(released_at, ?) "
                "WHERE host_id = ? AND (instance_id IS NULL OR instance_id = ?) "
                "AND state IN ('releasing', 'active')",
                (now, host_id, instance_id),
            )
        else:
            rel_aids = [
                str(r[0]) for r in conn.execute(
                    "SELECT attempt_id FROM colab_attempts WHERE host_id = ?",
                    (host_id,),
                ).fetchall()
            ]
            cur = conn.execute(
                "UPDATE colab_leases SET state = 'released', released_at = COALESCE(released_at, ?) "
                "WHERE host_id = ? AND state IN ('releasing', 'active')",
                (now, host_id),
            )
        for ra in rel_aids:
            _set_attempt_kill_stage_in_tx(conn, ra, "released", now=now, require_stop_intent=True)
        if cur.rowcount > 0:
            DB.colab_bump_gen(conn)
    return finished


def acquire_lease(
    pool_id: str,
    project: str,
    host_id: str,
    *,
    holder: str = "",
    instance_id: str | None = None,
    job_id: int | None = None,
    attempt_id: str | None = None,
    expires_at: float | None = None,
    cu_rate: float | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """为池内 VM 签发卡槽租约（强制校验成员、项目非归档、max_concurrent 与同主机唯一活跃租约，P1-02/P1-07/P1-18）。"""
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    owner = colab_pool_owner(pid)
    assert owner is not None
    now = util.now() if t is None else float(t)
    lid = f"lease-{uuid.uuid4().hex[:12]}"
    meta = {"cu_rate": float(cu_rate)} if cu_rate is not None and cu_rate > 0 else {}
    eff_holder = holder or owner
    with PJ._reg_locked():
        _require_project_active(project)
        _expire_stale_leases_committed(pid, now)
        with DB.colab_write_tx("获取 Colab 池卡槽租约") as conn:
            _ensure_pool_row_in_tx(conn, owner, t=now)
            _require_member_in_tx(conn, pid, eff_holder)
            _check_pool_capacity_in_tx(conn, pid, host_id, now)
            conn.execute(
                "INSERT INTO colab_leases(lease_id, pool_id, project, job_id, attempt_id, host_id, "
                "instance_id, holder, state, acquired_at, heartbeat_at, expires_at, meta_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
                (lid, pid, project, job_id, attempt_id, host_id, instance_id, eff_holder, now, now, expires_at, _json_dumps(meta)),
            )
            DB.colab_bump_gen(conn)
    return {"lease_id": lid, "pool_id": pid, "project": project, "host_id": host_id, "state": "active"}


def release_lease(lease_id: str, *, state: str = "released", t: float | None = None) -> bool:
    """幂等 CAS 转换卡槽租约状态（已 released/expired 不可逆转回 releasing，释放/过期时联动未结束尝试转 stopping，P1-4/P1-5）。"""
    if state not in ("released", "expired", "releasing"):
        raise ColabPoolError(400, f"非法租约状态：{state}")
    now = util.now() if t is None else float(t)
    with DB.colab_write_tx("释放 Colab 池卡槽租约") as conn:
        if state == "releasing":
            cur = conn.execute(
                "UPDATE colab_leases SET state = 'releasing', heartbeat_at = ? "
                "WHERE lease_id = ? AND state = 'active'",
                (now, lease_id),
            )
        else:
            lrow = conn.execute(
                "SELECT attempt_id, expires_at FROM colab_leases WHERE lease_id = ? AND state IN ('active', 'releasing')",
                (lease_id,),
            ).fetchone()
            if lrow is None:
                return False
            aid = str(lrow[0]) if lrow[0] else None
            exp_at = float(lrow[1]) if lrow[1] is not None else None
            eff_rel = min(now, exp_at) if (state == "expired" and exp_at is not None) else now
            cur = conn.execute(
                "UPDATE colab_leases SET state = ?, released_at = COALESCE(released_at, ?), heartbeat_at = ? "
                "WHERE lease_id = ? AND state IN ('active', 'releasing')",
                (state, eff_rel, now, lease_id),
            )
            if cur.rowcount > 0 and aid:
                conn.execute(
                    "UPDATE colab_attempts SET status = 'stopping' WHERE attempt_id = ? AND status = 'running'",
                    (aid,),
                )
                conn.execute(
                    "UPDATE colab_jobs SET status = 'stopping', updated_at = ? "
                    "WHERE current_attempt_id = ? AND status = 'running'",
                    (now, aid),
                )
        if cur.rowcount > 0:
            DB.colab_bump_gen(conn)
            return True
    return False


def active_pool_hosts_map(*, t: float | None = None) -> dict[str, dict[str, Any]]:
    """一次查询返回当前全部未过期活跃/释放中租约的 host_id -> 租约绑定映射（P1-05/P2-08 单轮加载）。"""
    now = util.now() if t is None else float(t)
    with DB.colab_read_conn() as conn:
        if conn is None:
            return {}
        rows = conn.execute(
            "SELECT host_id, pool_id, project, job_id, attempt_id, instance_id, holder, state, lease_id "
            "FROM colab_leases WHERE state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?))",
            (now,),
        ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for hid, pid, proj, jid, aid, inst_id, holder, st, lid in rows:
        if hid:
            out[str(hid)] = {
                "host_id": str(hid), "pool_id": str(pid), "project": str(proj),
                "job_id": int(jid) if jid is not None else None,
                "attempt_id": str(aid) if aid else None,
                "instance_id": str(inst_id) if inst_id else None,
                "holder": str(holder or ""), "state": str(st), "lease_id": str(lid),
            }
    return out


def active_lease_for_host(host_id: str, *, t: float | None = None) -> dict[str, Any] | None:
    """查询指定 host_id 当前有效的池卡槽租约绑定（供 ephemeral 服务端统一解析归属，P1-05）。"""
    if not host_id:
        return None
    now = util.now() if t is None else float(t)
    with DB.colab_read_conn() as conn:
        if conn is None:
            return None
        row = conn.execute(
            "SELECT host_id, pool_id, project, job_id, attempt_id, instance_id, holder, state, lease_id "
            "FROM colab_leases WHERE host_id = ? "
            "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?))) LIMIT 1",
            (host_id, now),
        ).fetchone()
    if row is None:
        return None
    hid, pid, proj, jid, aid, inst_id, holder, st, lid = row
    return {
        "host_id": str(hid), "pool_id": str(pid), "project": str(proj),
        "job_id": int(jid) if jid is not None else None,
        "attempt_id": str(aid) if aid else None,
        "instance_id": str(inst_id) if inst_id else None,
        "holder": str(holder or ""), "state": str(st), "lease_id": str(lid),
    }


def active_pool_hosts(pool_id: str) -> set[str]:
    """返回当前持有该 Colab 池未过期活跃/释放中租约的 VM host_id 集合。"""
    if not is_colab_pool_id(pool_id):
        return set()
    pid = canonical_pool_id(pool_id)
    now = util.now()
    with DB.colab_read_conn() as conn:
        if conn is None:
            return set()
        rows = conn.execute(
            "SELECT DISTINCT host_id FROM colab_leases WHERE pool_id = ? "
            "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))",
            (pid, now),
        ).fetchall()
        return {str(r[0]) for r in rows if r[0]}


def pool_for_project(pid: str, owner: str | None = None) -> str | None:
    """查找项目 pid 关联的 Colab 池 ID（优先项目队列所在池，其次项目主人默认池）。"""
    ensure_migrated()
    with DB.colab_read_conn() as conn:
        if conn is not None:
            row = conn.execute(
                "SELECT pool_id FROM colab_queues WHERE project = ? ORDER BY updated_at DESC LIMIT 1",
                (pid,),
            ).fetchone()
            if row and row[0]:
                return str(row[0])
            lrow = conn.execute(
                "SELECT pool_id FROM colab_leases WHERE project = ? ORDER BY acquired_at DESC LIMIT 1",
                (pid,),
            ).fetchone()
            if lrow and lrow[0]:
                return str(lrow[0])
    if owner and USER_ID_RE.fullmatch(owner):
        return colab_pool_id(owner)
    return None


# ==============================================================================
# 原生 SQLite 队列后端（0 台在线 VM 完整支持 new/add/ls/rm/move/par/kill/retry/log）
# ==============================================================================

def _parse_and_validate_line(line: str, *, lineno: int | None = None) -> dict[str, Any]:
    """复用 queuectl.validate_line 与 worker.pure 解析规则校验 Colab 池任务行，明确拒绝 gang=，带行号报错。"""
    from . import queuectl as QCTL
    prefix = f"第 {lineno} 行：" if lineno is not None else ""
    try:
        parsed = QCTL.validate_line(line, is_pool=True)
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, f"{prefix}{e.msg}") from e
    job = parsed.get("job") or {}
    if job.get("gang"):
        raise ColabPoolError(400, f"{prefix}Colab 池队列不支持成组起跑（gang=）")
    hints = {
        k: job.get(k) for k in (
            "ngpu", "vram", "ram", "tag", "excl", "share_gpu",
            "est_min", "cpus", "io", "gpu", "high_mem", "timeout_min", "max_cu",
            "needs", "deps", "deps_any",
        )
        if job.get(k) is not None
    }
    return {"name": parsed["name"], "cmd": parsed["cmd"], "line": parsed["line"], "hints": hints}


def _build_queue_text(par: int, rows: Sequence[tuple[str, str]]) -> str:
    """将 SQLite 队列行还原为清单文本以复用 worker.ops.check_cycle 纯校验规则。"""
    lines: list[str] = []
    if par > 1:
        lines.append(f"# labmon: par={par}")
    for _name, line_txt in rows:
        lines.append(line_txt)
    return "\n".join(lines) + ("\n" if lines else "")


def _check_queue_cycle(
    project: str,
    par: int,
    rows: Sequence[tuple[str, str, str]],
) -> str | None:
    """复用 worker.ops.check_cycle 按真实并行数 par 检查同队列环与并行窗口死锁。"""
    text = _build_queue_text(par, [(r[0], r[1]) for r in rows])
    done = {r[0] for r in rows if r[2] == "done"}
    failed = {r[0] for r in rows if r[2] in ("failed", "killed")}
    running = {r[0] for r in rows if r[2] in ("running", "stopping")}
    return WOPS.check_cycle(text, project, done=done, failed=failed, running=running)


def _norm_jobs_name(jobs: str) -> str:
    from . import queuectl as QCTL
    try:
        return QCTL.validate_new_queue_name(jobs)
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e


def _default_root(pool_id: str, project: str) -> str:
    return f"/{pool_id}/{project}"


def _clean_logical_root(pool_id: str, project: str, root: str | None) -> str:
    if not root:
        return _default_root(pool_id, project)
    r = root.strip()
    if any(c in r for c in ("\x00", "\r", "\n")) or ".." in WP.path_parts(r):
        raise ColabPoolError(400, f"清单目录 root 无效：{root}")
    return WP.norm_path(r)


def queue_new(
    who: Actor | None,
    project: str,
    pool_id: str,
    jobs: str,
    *,
    root: str | None = None,
    par: int | float | str = 1,
    env_from: str | None = None,
    stop: str | None = None,
    snap: dict[str, Any] | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """在 Colab 池中新建原生 SQLite 队列（0 台在线 VM 可用；明确拒绝 --env-from）。"""
    from . import queuectl as QCTL

    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    if env_from:
        raise ColabPoolError(400, "Colab 池原生队列不支持 --env-from（运行时环境由池实例按项目配置注入）")
    try:
        par_val = QCTL.validate_par(par)
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e
    if stop is not None and stop not in ("boundary", "term"):
        raise ColabPoolError(400, f"非法的停止策略 stop：{stop}（仅支持 boundary 或 term）")
    nj = _norm_jobs_name(jobs)
    nr = _clean_logical_root(pid, project, root)

    owner = colab_pool_owner(pid)
    assert owner is not None
    actor = _actor_name(who) or _canonical_user(owner)
    now = util.now() if t is None else float(t)

    with PJ._reg_locked():
        _require_project_active(project)
        if why := PJ.check_compute_target(project, pid, who=who, snap=snap):
            raise ColabPoolError(403, why)
        with DB.colab_write_tx("新建 Colab 池原生队列") as conn:
            _ensure_pool_row_in_tx(conn, owner, t=now)
            _require_member_in_tx(conn, pid, who)
            exists = conn.execute(
                "SELECT 1 FROM colab_queues WHERE pool_id = ? AND project = ? AND jobs_name = ?",
                (pid, project, nj),
            ).fetchone()
            if exists is not None:
                raise ColabPoolError(409, f"{pid} 上已存在项目 {project} 的队列 {nj}")
            conn.execute(
                "INSERT INTO colab_queues(pool_id, project, jobs_name, root, par, stop_policy, created_by, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (pid, project, nj, nr, par_val, stop, actor, now, now),
            )
            DB.colab_bump_gen(conn)

    extra = f"（par={par_val}）" if par_val > 1 else ""
    msg = f"{actor} 在 Colab 池 {pid} 新建原生队列 {nj}{extra}"
    log_events([{
        "kind": "queue_edit", "host": pid, "project": project,
        "action": "new", "actor": actor, "queue": f"{nr}/{nj}",
        "par": par_val, "msg": msg,
    }])
    return {
        "ok": True, "host": pid, "root": nr, "jobs": nj, "env": None,
        "project": project, "par": par_val, "backend": "colab_pool",
        "out": f"[labmon] {msg}\n",
    }


def _load_queue_rows_in_conn(conn: sqlite3.Connection, queue_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT j.job_id, j.name, j.line, j.cmd, j.pos, j.status, j.requeue_on_stop, j.submitted_by, "
        "j.current_attempt_id, j.last_host, j.rc, j.start_ts, j.end_ts, j.est_min, j.gpu_n, "
        "j.hints_json, j.log_tail, j.last_line, j.log_mtime, j.artifact_dir, j.updated_at, a.instance_id, a.meta_json, "
        "(SELECT a2.meta_json FROM colab_attempts a2 WHERE a2.job_id = j.job_id ORDER BY a2.start_ts DESC, a2.rowid DESC LIMIT 1) "
        "FROM colab_jobs j LEFT JOIN colab_attempts a ON j.current_attempt_id = a.attempt_id "
        "WHERE j.queue_id = ? ORDER BY j.pos ASC, j.job_id ASC",
        (queue_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        # P2-C：当前 attempt 优先；--requeue 清空 current_attempt_id 后按最近一次带独立停止操作身份的 attempt 保留四阶段查询
        am = _json_loads_dict(r[22]) if r[22] else (_json_loads_dict(r[23]) if r[23] else {})
        has_stop_op = bool(am.get("stop_op_id") or am.get("kill_requested") or am.get("budget_stopped"))
        ks = (str(am.get("kill_stage") or "") or None) if has_stop_op else None
        kr = bool(am.get("kill_release"))
        sop_id = str(am.get("stop_op_id") or "") or None
        out.append({
            "job_id": int(r[0]), "name": str(r[1]), "line": str(r[2]), "cmd": str(r[3]),
            "pos": int(r[4]), "status": str(r[5]), "requeue_on_stop": bool(r[6]),
            "submitted_by": str(r[7] or ""), "attempt_id": r[8], "host": r[9], "rc": r[10],
            "start_ts": r[11], "end_ts": r[12], "est_min": r[13], "gpu_n": r[14],
            "hints": _json_loads_dict(r[15]), "log_tail": r[16], "last_line": r[17],
            "log_mtime": r[18], "artifact_dir": r[19], "updated_at": float(r[20] or 0.0),
            "instance_id": r[21],
            **({"kill_stage": ks, "kill_stages": _build_kill_stages(ks, release=kr)} if ks else {}),
            **({"stop_op_id": sop_id} if (ks and sop_id) else {}),
        })
    return out


def queue_ls(
    who: Actor | None,
    project: str,
    *,
    pool_id: str | None = None,
    jobs: str | None = None,
    root: str | None = None,
) -> list[dict[str, Any]]:
    """列出项目在 Colab 池中的原生队列（0 台在线 VM 正常返回；严格按池成员过滤；明确 1-based 行号与原始行）。"""
    ensure_migrated()
    target_pid: str | None = None
    eff_jobs = jobs
    if pool_id is not None:
        cp_pool, cp_jobs = split_colab_target(pool_id)
        if jobs and cp_jobs and WP.norm_path(jobs.strip()) != WP.norm_path(cp_jobs.strip()):
            raise ColabPoolError(400, f"目标清单冲突：{pool_id} 与 --jobs {jobs} 不一致")
        target_pid = need_pool_member(cp_pool, who)
        eff_jobs = jobs or cp_jobs
    allowed_pids: set[str] | None = None if who is None else user_pool_ids(who)
    norm_j = WP.norm_path(eff_jobs.strip()) if eff_jobs else None
    norm_r = WP.norm_path(root.strip()) if root else None

    with DB.colab_read_conn() as conn:
        if conn is None:
            return []
        clauses = ["project = ?"]
        params: list[Any] = [project]
        if target_pid is not None:
            clauses.append("pool_id = ?")
            params.append(target_pid)
        qrows = conn.execute(
            f"SELECT queue_id, pool_id, jobs_name, root, par, stop_policy FROM colab_queues "
            f"WHERE {' AND '.join(clauses)} ORDER BY pool_id ASC, queue_id ASC",
            params,
        ).fetchall()
        out: list[dict[str, Any]] = []
        for qid, pid, jname, qroot, par, _stop in qrows:
            pids = str(pid)
            if allowed_pids is not None and pids not in allowed_pids:
                continue
            if norm_j and WP.norm_path(str(jname)) != norm_j:
                continue
            if norm_r and WP.path_key(str(qroot)) != WP.path_key(norm_r):
                continue
            jlist = _load_queue_rows_in_conn(conn, int(qid))
            rows_out: list[dict[str, Any]] = []
            counts = {"total": len(jlist), "pending": 0, "running": 0, "done": 0, "failed": 0, "verify": 0}
            for idx, jr in enumerate(jlist, start=1):
                st = jr["status"]
                if st == "queued":
                    st_disp = "pending"
                    counts["pending"] += 1
                elif st in ("running", "stopping"):
                    st_disp = "running"
                    counts["running"] += 1
                elif st == "done":
                    st_disp = "done"
                    counts["done"] += 1
                elif st in ("failed", "killed"):
                    st_disp = "failed"
                    counts["failed"] += 1
                else:
                    st_disp = "verify"
                    counts["verify"] += 1
                rows_out.append({
                    "lineno": idx,
                    "name": jr["name"],
                    "line": jr["line"],
                    "raw": jr["line"],
                    "status": st_disp,
                    "raw_status": st,
                    "host": jr["host"],
                    "submitted_by": jr["submitted_by"],
                    "attempt_id": jr["attempt_id"],
                    "rc": jr["rc"],
                    **({"kill_stage": jr["kill_stage"], "kill_stages": jr["kill_stages"]} if jr.get("kill_stage") else {}),
                    **({"stop_op_id": jr["stop_op_id"]} if jr.get("stop_op_id") else {}),
                })
            out.append({
                "host": pids,
                "root": str(qroot),
                "jobs": str(jname),
                "project": project,
                "pool": pids,
                "par": int(par),
                "backend": "colab_pool",
                "counts": counts,
                "rows": rows_out,
            })
        return out


def _get_queue_in_conn(conn: sqlite3.Connection, pool_id: str, project: str, jobs: str) -> tuple[int, str, int]:
    nj = WP.norm_path(jobs.strip())
    row = conn.execute(
        "SELECT queue_id, root, par FROM colab_queues WHERE pool_id = ? AND project = ? AND jobs_name = ?",
        (pool_id, project, nj),
    ).fetchone()
    if row is None:
        raise ColabPoolError(
            404,
            f"Colab 池 {pool_id} 中尚未建队列 {nj}（项目 {project}）；请先执行：labmon queue new {pool_id} {nj} --project {project}",
        )
    return int(row[0]), str(row[1]), int(row[2])


def _reindex_positions(conn: sqlite3.Connection, queue_id: int, ordered_ids: Sequence[int]) -> None:
    for idx, jid in enumerate(ordered_ids, start=1):
        conn.execute("UPDATE colab_jobs SET pos = ? WHERE job_id = ?", (idx * 10, jid))


def queue_add(
    who: Actor | None,
    project: str,
    pool_id: str,
    jobs: str,
    lines: list[str],
    *,
    before: str | None = None,
    snap: dict[str, Any] | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """向 Colab 池原生队列追加（或 --before 插前）任务行：事务内按真实 par 防环、复核成员与项目生命周期（P1-02/P1-15/P1-18）。"""
    from . import queuectl as QCTL

    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    if not isinstance(lines, list) or not lines:
        raise ColabPoolError(400, "至少提供一条任务行")
    max_b = _max_batch_lines()
    if len(lines) > max_b:
        raise ColabPoolError(400, f"单次最多追加 {max_b} 条任务行")
    try:
        before_name = QCTL.validate_job_name(before) if before else None
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e

    parsed: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for lno, raw_ln in enumerate(lines, start=1):
        it = _parse_and_validate_line(raw_ln, lineno=lno)
        if it["name"] in seen:
            raise ColabPoolError(409, f"第 {lno} 行与第 {seen[it['name']]} 行重名：{it['name']}")
        seen[it["name"]] = lno
        parsed.append(it)
    if before_name and before_name in seen:
        raise ColabPoolError(400, f"插前目标 {before_name} 不能与本次新增任务同名")

    actor = _actor_name(who) or _canonical_user(colab_pool_owner(pid) or "")
    now = util.now() if t is None else float(t)
    nj = WP.norm_path(jobs.strip())

    with PJ._reg_locked():
        _require_project_active(project)
        with DB.colab_write_tx("向 Colab 池队列追加任务") as conn:
            _require_member_in_tx(conn, pid, who)
            qid, qroot, par = _get_queue_in_conn(conn, pid, project, nj)
            existing = _load_queue_rows_in_conn(conn, qid)
            ex_names = {r["name"] for r in existing}
            dup = [it["name"] for it in parsed if it["name"] in ex_names]
            if dup:
                raise ColabPoolError(409, f"队列 {nj} 已存在同名任务：{'、'.join(dup[:5])}")

            insert_idx = len(existing)
            if before_name is not None:
                pos_map = {r["name"]: idx for idx, r in enumerate(existing)}
                if before_name not in pos_map:
                    raise ColabPoolError(404, f"找不到插前目标任务：{before_name}")
                insert_idx = pos_map[before_name]

            # 事务内按真实 par 执行唯一防环与并行窗口死锁检查（P1-15）
            combined_rows: list[tuple[str, str, str]] = [(r["name"], r["line"], r["status"]) for r in existing]
            for off, it in enumerate(parsed):
                combined_rows.insert(insert_idx + off, (it["name"], it["line"], "queued"))
            cyc = _check_queue_cycle(project, par, combined_rows)
            if cyc:
                raise ColabPoolError(400, f"写入后将导致依赖成环或并行死锁：{cyc}")

            new_ids: list[int] = []
            for it in parsed:
                hints = it.get("hints") or {}
                cur = conn.execute(
                    "INSERT INTO colab_jobs(queue_id, pool_id, project, name, line, cmd, pos, status, "
                    "submitted_by, est_min, gpu_n, hints_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 0, 'queued', ?, ?, ?, ?, ?, ?)",
                    (
                        qid, pid, project, it["name"], it["line"], it["cmd"],
                        actor, hints.get("est_min"), hints.get("ngpu"),
                        _json_dumps(hints), now, now,
                    ),
                )
                assert cur.lastrowid is not None
                new_ids.append(int(cur.lastrowid))

            ordered_ids = [r["job_id"] for r in existing]
            ordered_ids[insert_idx:insert_idx] = new_ids
            _reindex_positions(conn, qid, ordered_ids)
            conn.execute("UPDATE colab_queues SET updated_at = ? WHERE queue_id = ?", (now, qid))
            DB.colab_bump_gen(conn)
            total = len(ordered_ids)

    added = [it["name"] for it in parsed]
    pos_txt = f"（插在 {before_name} 前）" if before_name else ""
    msg = f"{actor} 向 {pid} 的 {nj} 追加 {len(added)} 条任务{pos_txt}：{'、'.join(added[:5])}" + (f" 等 {len(added)} 条" if len(added) > 5 else "")
    log_events([{
        "kind": "queue_edit", "host": pid, "project": project,
        "action": "add", "actor": actor, "queue": f"{qroot}/{nj}",
        "jobs": added, "msg": msg,
    }])
    return {
        "ok": True, "host": pid, "root": qroot, "jobs": nj, "project": project,
        "added": added, "before": before_name, "total": total, "backend": "colab_pool",
        "out": f"[labmon] {msg}\n",
    }


def queue_rm(
    who: Actor | None,
    project: str,
    pool_id: str,
    jobs: str,
    job_names: list[str],
    *,
    cascade_after: bool = False,
    dry_run: bool = False,
    force: bool = False,
    t: float | None = None,
) -> dict[str, Any]:
    """从 Colab 池原生队列移除未运行任务：复用 worker.pure.after_closure 对齐强/软依赖语义，且保留 colab_attempts 历史（P1-14/P1-16）。"""
    from . import queuectl as QCTL

    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    if not isinstance(job_names, list) or not job_names:
        raise ColabPoolError(400, "至少指定一个要移除的任务名")
    max_b = _max_batch_lines()
    if len(job_names) > max_b:
        raise ColabPoolError(400, f"单次最多移除 {max_b} 条任务")
    try:
        clean_names = list(dict.fromkeys(QCTL.validate_job_name(n) for n in job_names))
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e

    nj = WP.norm_path(jobs.strip())
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(colab_pool_owner(pid) or "")

    with DB.colab_write_tx("从 Colab 池队列移除任务") as conn:
        _require_member_in_tx(conn, pid, who)
        qid, qroot, _par = _get_queue_in_conn(conn, pid, project, nj)
        existing = _load_queue_rows_in_conn(conn, qid)
        by_name = {r["name"]: r for r in existing}
        missing = [n for n in clean_names if n not in by_name]
        if missing:
            raise ColabPoolError(404, f"队列 {nj} 中找不到任务：{'、'.join(missing[:5])}")

        # 唯一实现：复用 worker.pure.after_closure 计算同队列未完成强依赖（after=）下游，严格排除 afterany=（P1-14）
        parsed_rows = [(i, r["name"], r["cmd"], r["line"]) for i, r in enumerate(existing)]
        done_names = {r["name"] for r in existing if r["status"] == "done"}
        downstream = WP.after_closure(parsed_rows, project, clean_names, done=done_names)

        if downstream and not cascade_after:
            raise ColabPoolError(
                409,
                "清单内仍有未完成任务通过 after= 依赖待删任务，禁止漏删下游："
                + "、".join(downstream)
                + "（如需一并移除失败任务及全部 after= 下游，请加 --cascade-after）",
            )

        targets = set(clean_names) | (set(downstream) if cascade_after else set())
        ordered_targets = [r["name"] for r in existing if r["name"] in targets]

        busy_hit = [n for n in ordered_targets if by_name[n]["status"] in ("running", "stopping")]
        if busy_hit:
            raise ColabPoolError(409, f"任务正在运行或停止确认中，不能直接移除：{'、'.join(busy_hit)}（请先等待停止确认）")
        # 禁止移除已进入 launching 启动预留的任务，避免删除后同名重建导致阶段 B 错绑（P1-N02）
        prow_g = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
        grab_g = _norm_colab_grab(_json_loads_dict(prow_g[0] if prow_g else "{}").get("grab"))
        launching_jids = _launching_job_ids(grab_g)
        launch_hit = [n for n in ordered_targets if int(by_name[n]["job_id"]) in launching_jids]
        if launch_hit:
            raise ColabPoolError(409, f"任务正在启动实例中，不能直接移除：{'、'.join(launch_hit)}（请等待实例上线后再终止）")
        if not force:
            verify_hit = [n for n in ordered_targets if by_name[n]["status"] == "verify"]
            if verify_hit:
                raise ColabPoolError(409, f"任务处于待核验状态：{'、'.join(verify_hit)}（核对后可加 --force 移除）")
        if not dry_run:
            # 物理删除 colab_jobs 行；colab_attempts.job_id 为 ON DELETE SET NULL，执行历史与未结算账本完整保留（P1-16）
            qs = ",".join("?" for _ in ordered_targets)
            conn.execute(f"DELETE FROM colab_jobs WHERE queue_id = ? AND name IN ({qs})", [qid, *ordered_targets])
            rem_ids = [r["job_id"] for r in existing if r["name"] not in targets]
            _reindex_positions(conn, qid, rem_ids)
            conn.execute("UPDATE colab_queues SET updated_at = ? WHERE queue_id = ?", (now, qid))
            DB.colab_bump_gen(conn)
        remaining = len(existing) - len(ordered_targets)

    cascaded = [n for n in ordered_targets if n not in clean_names]
    prefix = "[dry-run] 将" if dry_run else ""
    msg = f"{actor} {prefix}从 {pid} 的 {nj} 移除 {len(ordered_targets)} 条任务：{'、'.join(ordered_targets[:5])}"
    if not dry_run:
        log_events([{
            "kind": "queue_edit", "host": pid, "project": project,
            "action": "rm", "actor": actor, "queue": f"{qroot}/{nj}",
            "jobs": ordered_targets, "msg": msg,
        }])
    return {
        "ok": True, "host": pid, "root": qroot, "jobs": nj, "project": project,
        "removed": ordered_targets, "cascaded": cascaded, "dry_run": dry_run,
        "remaining": remaining, "backend": "colab_pool",
        "out": f"[labmon] {msg}\n",
    }


def _check_before_deps_guard(
    moving: list[dict[str, Any]],
    project: str,
    local_names: set[str],
    done_names: set[str],
    failed_names: set[str],
    before_name: str | None,
    *,
    snap: dict[str, Any] | None = None,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    t: float | None = None,
) -> None:
    """与文件队列同口径：带未满足 after=/afterany= 依赖的行禁止 --before 插队（由调用方在写事务前预取 board_jobs 防锁序反转，P1-R09/P2-4）。"""
    if not before_name:
        return
    term_names = done_names | failed_names
    eff_board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = board_jobs
    needed_projs: set[str] = set()
    for r in moving:
        for dp, dn, any_ok in WP.dep_keys(r.get("hints") or {}, project):
            if dp == project and dn in local_names:
                continue
            needed_projs.add(dp)
    if needed_projs and eff_board_jobs is None:
        from . import waits as W
        from .state import snapshot as _board_snapshot
        eff_snap = snap if snap is not None else _board_snapshot()
        eff_board_jobs = W.board_deps_snapshot(eff_snap, projects=needed_projs, t=t).get("jobs") or {}

    for r in moving:
        unmet = []
        for dp, dn, any_ok in WP.dep_keys(r.get("hints") or {}, project):
            if dp == project and dn in local_names:
                if (any_ok and dn in term_names) or (not any_ok and dn in done_names):
                    continue
                unmet.append(str(dn))
                continue
            entry = (eff_board_jobs or {}).get((dp, dn))
            st = str(entry.get("st") or "") if isinstance(entry, Mapping) else ""
            if (any_ok and st in ("done", "failed")) or (not any_ok and st == "done"):
                continue
            unmet.append(str(dn) if dp == project else f"{dp}/{dn}")
        if unmet:
            raise ColabPoolError(400, f"任务 {r['name']} 仍有未完成依赖（{'、'.join(unmet)}），禁止 --before {before_name} 插队")


def queue_move(
    who: Actor | None,
    project: str,
    from_pool: str,
    from_jobs: str,
    to_pool: str,
    to_jobs: str,
    job_names: list[str],
    *,
    before: str | None = None,
    snap: dict[str, Any] | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """Colab 池内原子重排或同 SQLite 后端跨队列挪行（跨池挪行同步重绑提交者与清旧展示缓存，P1-02/P1-15/P2-07）。"""
    from . import queuectl as QCTL

    ensure_migrated()
    src_pid = need_pool_member(from_pool, who)
    dst_pid = need_pool_member(to_pool, who)
    if not isinstance(job_names, list) or not job_names:
        raise ColabPoolError(400, "至少指定一个要挪动的任务名")
    max_b = _max_batch_lines()
    if len(job_names) > max_b:
        raise ColabPoolError(400, f"单次最多挪动 {max_b} 条任务")
    try:
        clean_names = list(dict.fromkeys(QCTL.validate_job_name(n) for n in job_names))
        before_name = QCTL.validate_job_name(before) if before else None
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e

    src_nj = WP.norm_path(from_jobs.strip())
    dst_nj = WP.norm_path(to_jobs.strip())
    same_q = (src_pid == dst_pid and src_nj == dst_nj)
    if same_q and before_name and before_name in clean_names:
        raise ColabPoolError(400, f"插前目标 {before_name} 不能在被挪动任务列表里")

    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(colab_pool_owner(src_pid) or "")

    # P1-R09：写事务开启前预取跨清单/跨机依赖快照，彻底消除 _MIGRATE_LOCK 与 SQLite 写锁的锁序反转
    pre_board_jobs: dict[tuple[str, str], Mapping[str, Any]] = {}
    if before_name:
        pre_needed: set[str] = set()
        with DB.colab_read_conn() as rconn:
            if rconn is not None:
                qrow_r = rconn.execute(
                    "SELECT queue_id FROM colab_queues WHERE pool_id = ? AND project = ? AND jobs_name = ?",
                    (src_pid, project, src_nj),
                ).fetchone()
                if qrow_r is not None:
                    rrows = _load_queue_rows_in_conn(rconn, int(qrow_r[0]))
                    r_local = {r["name"] for r in rrows}
                    r_by = {r["name"]: r for r in rrows}
                    for n in clean_names:
                        rr = r_by.get(n)
                        if rr is None:
                            continue
                        for dp, dn, _any_ok in WP.dep_keys(rr.get("hints") or {}, project):
                            if dp == project and dn in r_local:
                                continue
                            pre_needed.add(dp)
        if pre_needed:
            from . import waits as W
            from .state import snapshot as _board_snapshot
            eff_snap = snap if snap is not None else _board_snapshot()
            pre_board_jobs = dict(W.board_deps_snapshot(eff_snap, projects=pre_needed, t=now).get("jobs") or {})

    with PJ._reg_locked():
        _require_project_active(project)
        with DB.colab_write_tx("移动 Colab 池队列任务") as conn:
            _require_member_in_tx(conn, src_pid, who)
            _require_member_in_tx(conn, dst_pid, who)
            sqid, sqroot, spar = _get_queue_in_conn(conn, src_pid, project, src_nj)
            srows = _load_queue_rows_in_conn(conn, sqid)
            s_by = {r["name"]: r for r in srows}
            missing = [n for n in clean_names if n not in s_by]
            if missing:
                raise ColabPoolError(404, f"源队列 {src_nj} 找不到任务：{'、'.join(missing[:5])}")
            moving = [s_by[n] for n in clean_names]
            bad_st = [r["name"] for r in moving if r["status"] != "queued"]
            if bad_st:
                raise ColabPoolError(409, f"仅待跑（queued）任务可移动/重排，以下任务状态不符：{'、'.join(bad_st)}")
            # P1-R02：严禁移动/重排正在 launching 启动预留中的任务，杜绝突破目标队列 par 或清单/跨池错绑
            prow_src = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (src_pid,)).fetchone()
            src_grab = _norm_colab_grab(_json_loads_dict(prow_src[0]).get("grab")) if prow_src else _blank_colab_grab()
            launching_jids = _launching_job_ids(src_grab)
            in_launch = [r["name"] for r in moving if int(r["job_id"]) in launching_jids]
            if in_launch:
                raise ColabPoolError(409, f"任务正在启动预留中，暂不可移动/重排：{'、'.join(in_launch)}")
            done_src = {r["name"] for r in srows if r["status"] == "done"}
            failed_src = {r["name"] for r in srows if r["status"] in ("failed", "killed")}
            _check_before_deps_guard(
                moving, project, set(s_by.keys()), done_src, failed_src, before_name,
                snap=snap, board_jobs=pre_board_jobs, t=now,
            )

            if same_q:
                mv_set = set(clean_names)
                kept = [r for r in srows if r["name"] not in mv_set]
                ins = len(kept)
                if before_name is not None:
                    kpos = {r["name"]: i for i, r in enumerate(kept)}
                    if before_name not in kpos:
                        raise ColabPoolError(404, f"找不到插前目标任务：{before_name}")
                    ins = kpos[before_name]
                reordered = kept[:ins] + moving + kept[ins:]
                cyc = _check_queue_cycle(project, spar, [(r["name"], r["line"], r["status"]) for r in reordered])
                if cyc:
                    raise ColabPoolError(400, f"重排后将导致依赖成环或并行死锁：{cyc}")
                _reindex_positions(conn, sqid, [r["job_id"] for r in reordered])
                conn.execute("UPDATE colab_queues SET updated_at = ? WHERE queue_id = ?", (now, sqid))
                DB.colab_bump_gen(conn)
                dqroot = sqroot
            else:
                dqid, dqroot, dpar = _get_queue_in_conn(conn, dst_pid, project, dst_nj)
                drows = _load_queue_rows_in_conn(conn, dqid)
                d_names = {r["name"] for r in drows}
                dup = [n for n in clean_names if n in d_names]
                if dup:
                    raise ColabPoolError(409, f"目标队列 {dst_nj} 已存在同名任务：{'、'.join(dup[:5])}")
                ins = len(drows)
                if before_name is not None:
                    dpos = {r["name"]: i for i, r in enumerate(drows)}
                    if before_name not in dpos:
                        raise ColabPoolError(404, f"目标队列 {dst_nj} 找不到插前目标任务：{before_name}")
                    ins = dpos[before_name]
                combined = drows[:ins] + moving + drows[ins:]
                cyc = _check_queue_cycle(project, dpar, [(r["name"], r["line"], r["status"]) for r in combined])
                if cyc:
                    raise ColabPoolError(400, f"移入目标队列后将导致依赖成环或并行死锁：{cyc}")
                for r in moving:
                    # 跨池挪行同步重绑提交者为当前合法成员并清空旧池展示缓存，历史 colab_attempts 留原池
                    if src_pid != dst_pid:
                        conn.execute(
                            "UPDATE colab_jobs SET queue_id = ?, pool_id = ?, submitted_by = ?, "
                            "current_attempt_id = NULL, last_host = NULL, rc = NULL, start_ts = NULL, end_ts = NULL, "
                            "log_tail = NULL, last_line = NULL, log_mtime = NULL, artifact_dir = NULL, updated_at = ? "
                            "WHERE job_id = ?",
                            (dqid, dst_pid, actor, now, r["job_id"]),
                        )
                    else:
                        conn.execute(
                            "UPDATE colab_jobs SET queue_id = ?, pool_id = ?, updated_at = ? WHERE job_id = ?",
                            (dqid, dst_pid, now, r["job_id"]),
                        )
                _reindex_positions(conn, dqid, [r["job_id"] for r in combined])
                _reindex_positions(conn, sqid, [r["job_id"] for r in srows if r["name"] not in set(clean_names)])
                conn.execute("UPDATE colab_queues SET updated_at = ? WHERE queue_id IN (?, ?)", (now, sqid, dqid))
                DB.colab_bump_gen(conn)

    msg = f"{actor} 将 {len(clean_names)} 条任务从 {src_pid}:{src_nj} 移至 {dst_pid}:{dst_nj}"
    log_events([{
        "kind": "queue_edit", "host": dst_pid, "project": project,
        "action": "move", "actor": actor, "queue": f"{dqroot}/{dst_nj}",
        "jobs": clean_names, "msg": msg,
    }])
    return {
        "ok": True, "project": project,
        "from": {"host": src_pid, "root": sqroot, "jobs": src_nj},
        "to": {"host": dst_pid, "root": dqroot, "jobs": dst_nj},
        "moved": clean_names, "before": before_name, "backend": "colab_pool",
        "out": f"[labmon] {msg}\n",
    }


def queue_par(
    who: Actor | None,
    project: str,
    pool_id: str,
    jobs: str,
    par: int | float | str,
    *,
    t: float | None = None,
) -> dict[str, Any]:
    """调整 Colab 池原生队列并行度 par（复用 worker.ops.check_cycle 校验窗口死锁）。"""
    from . import queuectl as QCTL

    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    try:
        par_val = QCTL.validate_par(par)
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e
    nj = WP.norm_path(jobs.strip())
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(colab_pool_owner(pid) or "")

    with PJ._reg_locked():
        _require_project_active(project)
        with DB.colab_write_tx("调整 Colab 池队列并行数") as conn:
            _require_member_in_tx(conn, pid, who)
            qid, qroot, old_par = _get_queue_in_conn(conn, pid, project, nj)
            rows = _load_queue_rows_in_conn(conn, qid)
            cyc = _check_queue_cycle(project, par_val, [(r["name"], r["line"], r["status"]) for r in rows])
            if cyc:
                raise ColabPoolError(400, f"调整 par={par_val} 后将触发依赖死锁：{cyc}")
            conn.execute("UPDATE colab_queues SET par = ?, updated_at = ? WHERE queue_id = ?", (par_val, now, qid))
            DB.colab_bump_gen(conn)

    msg = f"{actor} 将 {pid} 的 {nj} 并行数调整为 par={par_val}（原 par={old_par}）"
    log_events([{
        "kind": "queue_edit", "host": pid, "project": project,
        "action": "par", "actor": actor, "queue": f"{qroot}/{nj}",
        "old_par": old_par, "par": par_val, "msg": msg,
    }])
    return {
        "ok": True, "host": pid, "root": qroot, "jobs": nj, "project": project,
        "old_par": old_par, "par": par_val, "backend": "colab_pool",
        "out": f"[labmon] {msg}\n",
    }


def _online_pool_agent_host(
    hid: str,
    instance_id: str | None = None,
    *,
    t: float | None = None,
) -> dict[str, Any] | None:
    """若目标 Colab 池临时 Agent 当前在线且 instance_id 匹配，返回可供 link_for 使用的宿主配置。"""
    if not hid:
        return None
    from . import agent as AG
    from . import ephemeral as EP
    rec = load_json(EP._file(hid), None)
    if not isinstance(rec, dict) or rec.get("state") != "online":
        return None
    if instance_id and rec.get("instance_id") and str(rec["instance_id"]) != str(instance_id):
        return None
    if not AG.is_online(hid, t=t):
        return None
    return EP.active_agent_host(hid, t=t)


def _update_attempt_meta_in_tx(
    conn: sqlite3.Connection,
    attempt_id: str,
    mutator: Callable[[dict[str, Any]], bool],
) -> dict[str, Any] | None:
    """在当前写事务内基于最新 meta_json 原子合并更新，避免旧快照覆盖中间写入字段（Lost Update）。"""
    if not attempt_id:
        return None
    row = conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
    if row is None:
        return None
    am = _json_loads_dict(row[0])
    if mutator(am):
        conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (_json_dumps(am), attempt_id))
    return am


def _set_attempt_kill_stage_in_tx(
    conn: sqlite3.Connection,
    attempt_id: str,
    stage: str,
    *,
    release: bool | None = None,
    stop_op_id: str | None = None,
    now: float,
    require_stop_intent: bool = True,
) -> str | None:
    """持久化推进并记录 attempt 的停止阶段（accepted -> exited -> cleaned -> released，P2-03 / P2-C）：
    - 仅对存在明确独立停止操作意图（stop_op_id/kill_requested/budget_stopped/stopping）或首次 accepted 推进阶段，
      自然结束后的空闲释卡绝不误标 cleaned；
    - 相同阶段重复上报保持原 kill_stage_at 不变。"""
    if not attempt_id or stage not in KILL_STAGE_LABELS:
        return stop_op_id
    ar = conn.execute("SELECT meta_json, status FROM colab_attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
    if ar is None:
        return stop_op_id
    am = _json_loads_dict(ar[0])
    a_st = str(ar[1] or "")
    has_intent = bool(
        am.get("stop_op_id")
        or am.get("kill_requested")
        or am.get("budget_stopped")
        or a_st == "stopping"
    )
    if require_stop_intent and stage != "accepted" and not has_intent:
        return str(am.get("stop_op_id") or "") or None
    eff_op = str(am.get("stop_op_id") or "").strip() or (str(stop_op_id).strip() if stop_op_id else "")
    if stage == "accepted" and not eff_op:
        eff_op = f"stop-{uuid.uuid4().hex[:12]}"
    order = ("accepted", "exited", "cleaned", "released")
    prev = str(am.get("kill_stage") or "")
    if prev in order and order.index(stage) <= order.index(prev):
        changed_meta = False
        if release is True and not am.get("kill_release"):
            am["kill_release"] = True
            changed_meta = True
        elif release is False and am.get("kill_release") is None:
            am["kill_release"] = False
            changed_meta = True
        if eff_op and not am.get("stop_op_id"):
            am["stop_op_id"] = eff_op
            changed_meta = True
        if changed_meta:
            conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (_json_dumps(am), attempt_id))
        return eff_op or None
    if stage == "accepted":
        am["kill_requested"] = True
    if eff_op:
        am["stop_op_id"] = eff_op
    am["kill_stage"] = stage
    if release is True:
        am["kill_release"] = True
    elif release is False and am.get("kill_release") is None:
        am["kill_release"] = False
    am["kill_stage_at"] = round(now, 3)
    conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (_json_dumps(am), attempt_id))
    return eff_op or None


def queue_kill(
    who: Actor | None,
    project: str,
    pool_id: str,
    job: str,
    *,
    jobs: str | None = None,
    root: str | None = None,
    requeue: bool = False,
    release: bool = False,
    stop_fn: Callable[..., dict[str, Any]] | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """受控终止 Colab 池中的运行中任务（P1-06 / #1171 / P0-03 / P1-11 / P2-03）：
    - 默认 release=False「仅停此单（保卡续跑）」：在线热卡经 pool_lease_reset 重置回 warm_idle 秒接下一兼容单；
      通道不可用时保持 stopping/resetting 待重试，绝不静默升级为整机 want_stop；
    - 显式 release=True「停止并释卡」：严守两阶段释放先后顺序——先派发 Agent pool_lease_reset(release=True) 排空并同步，
      待 Agent 上报 drained=True 或收尾截止时间到期后，才允许 Provider 物化并执行 colab stop；
    - 持久化并清晰返回 4 态反馈：accepted（停止已受理）/ exited（进程已退）/ cleaned（收尾完成）/ released（释卡已确认）。"""
    from . import queuectl as QCTL

    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    try:
        jname = QCTL.validate_job_name(job)
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(colab_pool_owner(pid) or "")
    norm_r = WP.path_key(WP.norm_path(root.strip())) if root else None

    stop_host: str | None = None
    stop_inst: str | None = None
    aid: str | None = None
    lease_id: str | None = None
    reset_gen = 1
    job_id = 0
    qjobs = ""
    qroot = ""
    rel_events: list[dict[str, Any]] = []
    need_flush_release = False
    ep_host_pre: dict[str, Any] | None = None

    with DB.colab_write_tx("标记 Colab 池任务停止中") as conn:
        _require_member_in_tx(conn, pid, who)
        clauses = ["j.pool_id = ?", "j.project = ?", "j.name = ?"]
        params: list[Any] = [pid, project, jname]
        if jobs:
            clauses.append("q.jobs_name = ?")
            params.append(WP.norm_path(jobs.strip()))
        rows = conn.execute(
            "SELECT j.job_id, j.status, j.current_attempt_id, j.last_host, q.jobs_name, q.root, a.instance_id "
            "FROM colab_jobs j JOIN colab_queues q ON j.queue_id = q.queue_id "
            "LEFT JOIN colab_attempts a ON j.current_attempt_id = a.attempt_id "
            f"WHERE {' AND '.join(clauses)}",
            params,
        ).fetchall()
        if norm_r is not None:
            rows = [r for r in rows if WP.path_key(str(r[5])) == norm_r]
        if not rows:
            raise ColabPoolError(404, f"Colab 池 {pid} 中找不到任务 {jname}")
        killable = [r for r in rows if r[1] in ("running", "stopping")]
        if not killable:
            st = rows[0][1]
            if st == "queued":
                raise ColabPoolError(409, f"任务 {jname} 尚未开跑（queued），请改用 labmon queue rm 移除")
            raise ColabPoolError(409, f"任务 {jname} 当前状态为 {st}，无需终止")
        if len(killable) > 1:
            qnames = "、".join(str(r[4]) for r in killable)
            raise ColabPoolError(409, f"多条队列同时在跑同名任务 {jname}（{qnames}），请通过 {pid}:<清单名> 指定清单")
        job_id = int(killable[0][0])
        prev_job_st = str(killable[0][1])
        aid = str(killable[0][2]) if killable[0][2] else None
        stop_host = str(killable[0][3]) if killable[0][3] else None
        qjobs = str(killable[0][4])
        qroot = str(killable[0][5])
        stop_inst = str(killable[0][6]) if killable[0][6] else None
        # P1-B / P1-I / P2-C：读取已有停止意图与独立 stop_op_id，重复停止绝不盲目递增代次、降级 release 或覆盖既有 requeue_on_stop
        prev_rq_row = conn.execute("SELECT requeue_on_stop FROM colab_jobs WHERE job_id = ?", (job_id,)).fetchone()
        prev_requeue = bool(prev_rq_row and int(prev_rq_row[0] or 0) == 1)
        prev_release = False
        stop_op_id: str | None = None
        if aid:
            am_pre_row = conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (aid,)).fetchone()
            am_pre = _json_loads_dict(am_pre_row[0]) if am_pre_row else {}
            prev_release = bool(am_pre.get("kill_release"))
            stop_op_id = str(am_pre.get("stop_op_id") or "").strip() or None
        eff_release = bool(release or (prev_job_st == "stopping" and prev_release))
        eff_requeue = bool(requeue or (prev_job_st == "stopping" and prev_requeue))
        release = eff_release
        requeue = eff_requeue
        conn.execute(
            "UPDATE colab_jobs SET status = 'stopping', requeue_on_stop = ?, updated_at = ? "
            "WHERE job_id = ? AND status IN ('running', 'stopping')",
            (1 if eff_requeue else 0, now, job_id),
        )
        if aid:
            lrow = conn.execute(
                "SELECT lease_id FROM colab_leases WHERE attempt_id = ? AND state IN ('active', 'releasing') LIMIT 1",
                (aid,),
            ).fetchone()
            if lrow is not None:
                lease_id = str(lrow[0])
            conn.execute(
                "UPDATE colab_attempts SET status = 'stopping' WHERE attempt_id = ? AND status = 'running'",
                (aid,),
            )
            stop_op_id = _set_attempt_kill_stage_in_tx(conn, aid, "accepted", release=eff_release, stop_op_id=stop_op_id, now=now)
            conn.execute(
                "UPDATE colab_leases SET state = 'releasing', heartbeat_at = ? "
                "WHERE attempt_id = ? AND state = 'active'",
                (now, aid),
            )
        if stop_host:
            ep_host_pre = _online_pool_agent_host(stop_host, stop_inst, t=now) if (dispatch_fn is None and stop_fn is None) else None
            has_live_agent = (dispatch_fn is not None) or (ep_host_pre is not None)
            prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if prow is not None:
                p_owner = str(prow[1])
                pstate = _json_loads_dict(prow[9])
                grab = _norm_colab_grab(pstate.get("grab"))
                for sname, card in (grab.get("warm_cards") or {}).items():
                    if not isinstance(card, dict) or str(card.get("host_id") or "") != stop_host:
                        continue
                    if stop_inst and card.get("instance_id") and str(card["instance_id"]) != stop_inst:
                        continue
                    c_aid = str(card.get("attempt_id") or card.get("reset_attempt_id") or "").strip()
                    if aid and c_aid and c_aid != aid:
                        continue
                    already_stopping_same = (
                        card.get("state") in ("resetting", "draining_release", "releasing")
                        and (not aid or str(card.get("reset_attempt_id") or "") == aid)
                    )
                    prev_card_rel = bool(card.get("reset_release")) or card.get("state") in ("draining_release", "releasing")
                    if already_stopping_same and (bool(eff_release) == prev_card_rel):
                        # 相同停止意图幂等复用既有 reset_gen 与 stop_op_id，绝不重增代次导致先发 reset 被作废
                        reset_gen = int(card.get("reset_gen") or card.get("lease_gen") or 1)
                    else:
                        reset_gen = int(card.get("lease_gen") or 1) + 1
                        card["lease_gen"] = reset_gen
                        card["reset_attempt_id"] = aid or c_aid
                        card["reset_lease_id"] = lease_id or str(card.get("lease_id") or "")
                        card["reset_gen"] = reset_gen
                        card["reset_release"] = bool(eff_release)
                        card["reset_since"] = round(now, 3)
                    card.pop("start_op_payload", None)
                    card.pop("start_deadline", None)
                    if release:
                        reason_rel = f"{actor} 停止任务 {jname} 并释放热卡（--release）"
                        if has_live_agent and card.get("state") != "releasing":
                            # P0-D：两阶段显式释卡先置 draining_release 等 Agent 排空与同步完成，绝不先发 Provider stop
                            card["state"] = "draining_release"
                            card["release_reason"] = reason_rel
                            card["release_deadline"] = round(now + 60.0, 3)
                            card["agent_drained"] = False
                            card["abnormal_release"] = False
                        elif card.get("state") != "releasing":
                            card["abnormal_release"] = True
                            card["agent_drained"] = False
                            _enter_releasing_in_tx(
                                pid, p_owner, sname, card, grab, now,
                                reason=f"{reason_rel}（Agent 当前离线，异常强制释卡并记录证据）",
                                events=rel_events,
                            )
                            need_flush_release = True
                    elif card.get("state") not in ("releasing", "draining_release"):
                        card["state"] = "resetting"
                    _save_grab_in_tx(conn, pid, pstate, grab, now)
                    break
        DB.colab_bump_gen(conn)

    if rel_events:
        log_events(rel_events, now)
    if need_flush_release:
        flush_pool_side_effects(pid, t=now)

    # 阶段 2：优先派发 pool_lease_reset；保卡模式通道不可用严禁静默升级为整机 want_stop（P1-11）
    confirmed = False
    stage = "accepted"
    keep_card_cleaned = False
    release_drained_now = False
    if stop_host:
        reset_payload = {
            "pool_id": pid,
            "instance_id": stop_inst,
            "lease_id": lease_id or f"lease-{aid or stop_host}",
            "attempt_id": aid or f"att-{job_id}",
            "gen": reset_gen,
            "release": bool(release),
            "reason": f"{actor} {'停止并释卡' if release else '保卡停单'} {jname}",
            "who": actor,
        }
        use_reset = dispatch_fn is not None or (stop_fn is None and ep_host_pre is not None)
        if use_reset:
            if dispatch_fn is not None:
                r_res = dispatch_fn(stop_host, "pool_lease_reset", reset_payload)
            else:
                from . import link as LK
                assert ep_host_pre is not None
                r_res = LK.link_for(ep_host_pre).op("pool_lease_reset", reset_payload)
            if not isinstance(r_res, Mapping) or not r_res.get("ok"):
                err_msg = str((r_res.get("error") if isinstance(r_res, Mapping) else None) or "热卡重置指令失败")
                raise ColabPoolError(
                    409,
                    f"任务 {jname} 停止未确认（实例 {stop_host}：{err_msg}）；已保持 stopping 与 releasing 租约，请稍后重试",
                )
            rdata = r_res.get("data") if isinstance(r_res.get("data"), Mapping) else {}
            r_stage = str(rdata.get("stage") or "accepted")
            if r_stage in KILL_STAGE_LABELS:
                stage = r_stage
            if not release and r_stage == "cleaned" and str(rdata.get("warm_state") or "") == "warm_idle":
                confirmed = True
                keep_card_cleaned = True
            elif release and r_stage == "cleaned" and str(rdata.get("warm_state") or "") == "releasing":
                release_drained_now = True
            elif release and r_stage == "released":
                confirmed = True
                release_drained_now = True
        elif not release and stop_fn is None:
            # P1-11：对托管热卡/Agent 实例，默认保卡模式通道不可用严禁回落整机 want_stop 杀卡；仅非 Agent 的旧 push/attach 单进程回落 request_stop_for_attempt
            from . import ephemeral as EP
            ep_rec_k = load_json(EP._file(stop_host), None)
            is_agent_or_warm = bool(
                (isinstance(ep_rec_k, Mapping) and ep_rec_k.get("mode") == "agent")
                or (isinstance(ep_rec_k, Mapping) and ep_rec_k.get("colab_pool"))
            )
            if is_agent_or_warm:
                raise ColabPoolError(
                    409,
                    f"任务 {jname} 保卡停单未送达：实例 {stop_host} 的 Agent 通道当前不可用；已保持 stopping 待重试，若需立即销毁实例请改用 --release",
                )
            res_stop = EP.request_stop_for_attempt(stop_host, instance_id=stop_inst, attempt_id=aid, who=actor, t=now)
            if not isinstance(res_stop, Mapping) or res_stop.get("error"):
                err_msg = str(res_stop.get("error") if isinstance(res_stop, Mapping) else "停止请求失败")
                raise ColabPoolError(
                    409,
                    f"任务 {jname} 停止未确认（实例 {stop_host}：{err_msg}）；已保持 stopping 与 releasing 租约，请稍后重试 kill 或等待实例退出确认",
                )
            confirmed = bool(res_stop.get("confirmed"))
            if confirmed:
                stage = "cleaned"
        else:
            if stop_fn is not None:
                res_stop = stop_fn(stop_host, instance_id=stop_inst, attempt_id=aid, who=actor, t=now)
            else:
                from . import ephemeral as EP
                res_stop = EP.request_stop_for_attempt(stop_host, instance_id=stop_inst, attempt_id=aid, who=actor, t=now)
            if not isinstance(res_stop, Mapping) or res_stop.get("error"):
                err_msg = str(res_stop.get("error") if isinstance(res_stop, Mapping) else "停止请求失败")
                raise ColabPoolError(
                    409,
                    f"任务 {jname} 停止未确认（实例 {stop_host}：{err_msg}）；已保持 stopping 与 releasing 租约，请稍后重试 kill 或等待实例退出确认",
                )
            confirmed = bool(res_stop.get("confirmed"))
            if confirmed:
                stage = "released" if release else "cleaned"
    else:
        confirmed = True
        stage = "released" if release else "cleaned"

    # 若 release=True 且同步 reset 已当场完成排空，此时才推进 draining_release -> releasing 下发 Provider stop（P0-03）
    if release_drained_now and stop_host:
        ev2: list[dict[str, Any]] = []
        with DB.colab_write_tx("排空完成后推进显式释卡下发 Provider stop") as conn:
            prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if prow is not None:
                p_owner = str(prow[1])
                pstate = _json_loads_dict(prow[9])
                grab = _norm_colab_grab(pstate.get("grab"))
                for sname, card in (grab.get("warm_cards") or {}).items():
                    if (
                        isinstance(card, dict)
                        and str(card.get("host_id") or "") == stop_host
                        and (not stop_inst or not card.get("instance_id") or str(card["instance_id"]) == stop_inst)
                        and card.get("state") == "draining_release"
                    ):
                        card["agent_drained"] = True
                        _enter_releasing_in_tx(
                            pid, p_owner, sname, card, grab, now,
                            reason=str(card.get("release_reason") or f"{actor} 停止任务 {jname} 并释放热卡"),
                            events=ev2,
                        )
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
                        break
        if ev2:
            log_events(ev2, now)
        flush_pool_side_effects(pid, t=now)

    # 阶段 3：推进持久化停止阶段，并在确认后提交终态（严格四元组匹配防误清，P0-02/P2-03）
    actual_status = "stopping"
    if aid and stage in KILL_STAGE_LABELS:
        with DB.colab_write_tx("持久化 Colab 任务停止阶段") as conn:
            _set_attempt_kill_stage_in_tx(conn, aid, stage, release=release, now=now)
    if confirmed:
        if aid:
            fin_res = record_attempt_finish(aid, status="killed", rc=143, t=now)
            actual_status = str(fin_res.get("job_status") or "killed")
            if keep_card_cleaned and stop_host:
                with DB.colab_write_tx("保卡停单收尾回收热卡为 warm_idle") as conn:
                    prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
                    if prow is not None:
                        pstate = _json_loads_dict(prow[9])
                        grab = _norm_colab_grab(pstate.get("grab"))
                        for card in (grab.get("warm_cards") or {}).values():
                            if (
                                isinstance(card, dict)
                                and str(card.get("host_id") or "") == stop_host
                                and (not stop_inst or not card.get("instance_id") or str(card["instance_id"]) == stop_inst)
                                and str(card.get("reset_attempt_id") or card.get("attempt_id") or "") == aid
                                and int(card.get("lease_gen") or 0) == reset_gen
                                and card.get("state") in ("busy", "resetting")
                            ):
                                card["state"] = "warm_idle"
                                card["warm_agent_ready"] = True
                                card["job_id"] = None
                                card["attempt_id"] = None
                                card.pop("reset_attempt_id", None)
                                card.pop("reset_lease_id", None)
                                card.pop("reset_gen", None)
                                card.pop("reset_release", None)
                                card.pop("launch_op_id", None)
                                card["idle_since"] = round(now, 3)
                                _save_grab_in_tx(conn, pid, pstate, grab, now)
                                break
        else:
            with DB.colab_write_tx("确认 Colab 池任务终止") as conn:
                j_chk = conn.execute(
                    "SELECT requeue_on_stop, submitted_by FROM colab_jobs WHERE job_id = ? AND status = 'stopping'",
                    (job_id,),
                ).fetchone()
                can_req = bool(
                    j_chk is not None
                    and int(j_chk[0] or 0) == 1
                    and (not j_chk[1] or _is_member_in_conn(conn, pid, str(j_chk[1])))
                )
                if requeue and can_req:
                    actual_status = "queued"
                    conn.execute(
                        "UPDATE colab_jobs SET status = 'queued', requeue_on_stop = 0, current_attempt_id = NULL, "
                        "last_host = NULL, rc = NULL, start_ts = NULL, end_ts = NULL, updated_at = ? "
                        "WHERE job_id = ? AND status = 'stopping'",
                        (now, job_id),
                    )
                else:
                    actual_status = "killed"
                    conn.execute(
                        "UPDATE colab_jobs SET status = 'killed', requeue_on_stop = 0, rc = 143, end_ts = ?, updated_at = ? "
                        "WHERE job_id = ? AND status = 'stopping'",
                        (now, now, job_id),
                    )
                DB.colab_bump_gen(conn)

    actual_requeued = bool(confirmed and actual_status == "queued")
    mode = "release" if release else "keep_card"
    stages = _build_kill_stages(stage, release=release)
    mode_txt = "停止并释卡" if release else "仅停此单（保卡续跑）"
    state_txt = (
        f"{stages['label']}（{'已重新排队' if actual_requeued else '已终止'}）"
        if confirmed else f"{stages['label']}，等待实例{'释放确认' if release else '退出并回 warm_idle'}（stopping）"
    )
    msg = f"{actor} 终止 Colab 池 {pid} 任务 {jname}（{mode_txt}）：{state_txt}"
    log_events([{
        "kind": "kill", "host": pid, "project": project,
        "job": jname, "actor": actor, "queue": f"{qroot}/{qjobs}", "msg": msg,
    }])
    return {
        "ok": True, "host": pid, "project": project, "jobs": qjobs,
        "job": jname, "requeue": actual_requeued, "release": bool(release),
        "mode": mode, "stage": stages["current"], "stages": stages,
        **({"stop_op_id": stop_op_id} if stop_op_id else {}),
        "confirmed": confirmed, "status": actual_status,
        "backend": "colab_pool",
        "out": f"[labmon] {msg}\n",
    }


def queue_retry(
    who: Actor | None,
    project: str,
    pool_id: str,
    jobs: str,
    *,
    job_names: list[str] | None = None,
    all_failed: bool = False,
    force: bool = False,
    t: float | None = None,
) -> dict[str, Any]:
    """将 Colab 池中失败/被杀/待核验任务重置回 queued（P1-06/P1-15/P1-16）：
    - 旧执行仍有未释放租约或 stopping 状态时禁止重跑；
    - 事务内按真实 par 跑完整防环校验，拒绝制造依赖环；
    - 清空当前行日志展示缓存但保留 colab_attempts 历史。"""
    from . import queuectl as QCTL

    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    if bool(job_names) == bool(all_failed):
        raise ColabPoolError(400, "queue retry 必须二选一指定 --job <任务名> 或 --all-failed")
    if force and all_failed:
        raise ColabPoolError(400, "--force 仅允许配合显式 --job 使用，不能与 --all-failed 同用")
    clean_names: list[str] = []
    if job_names:
        try:
            clean_names = list(dict.fromkeys(QCTL.validate_job_name(n) for n in job_names))
        except QCTL.QueueError as e:
            raise ColabPoolError(e.code, e.msg) from e

    nj = WP.norm_path(jobs.strip())
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(colab_pool_owner(pid) or "")

    with PJ._reg_locked():
        _require_project_active(project)
        with DB.colab_write_tx("重跑 Colab 池队列任务") as conn:
            _require_member_in_tx(conn, pid, who)
            qid, qroot, par = _get_queue_in_conn(conn, pid, project, nj)
            existing = _load_queue_rows_in_conn(conn, qid)
            by_name = {r["name"]: r for r in existing}
            if all_failed:
                # 仅重跑原提交者仍是当前池成员的失败/终止任务，避免撤权取消的任务被批量重新排队（P1-2）
                target_rows = [
                    r for r in existing
                    if r["status"] in ("failed", "killed")
                    and (not r["submitted_by"] or _is_member_in_conn(conn, pid, r["submitted_by"]))
                ]
            else:
                missing = [n for n in clean_names if n not in by_name]
                if missing:
                    raise ColabPoolError(404, f"队列 {nj} 找不到任务：{'、'.join(missing[:5])}")
                target_rows = [by_name[n] for n in clean_names]
                for r in target_rows:
                    if r["status"] in ("running", "stopping"):
                        raise ColabPoolError(409, f"任务 {r['name']} 正在运行或停止确认中，不能重跑")
                    if r["status"] == "queued":
                        raise ColabPoolError(409, f"任务 {r['name']} 已经在排队中，无需重跑")
                    if r["status"] == "done":
                        raise ColabPoolError(409, f"任务 {r['name']} 已成功完成，不能重跑")
                    if r["status"] == "verify" and not force:
                        raise ColabPoolError(409, f"任务 {r['name']} 处于待核验状态，确认未重复后请加 --force 重跑")
                    if r["submitted_by"] and not _is_member_in_conn(conn, pid, r["submitted_by"]):
                        raise ColabPoolError(
                            409,
                            f"任务 {r['name']} 的原提交者 {r['submitted_by']} 已不在 Colab 池 {pid} 中，不能重跑；请由当前成员重新添加",
                        )

            # 校验目标任务无未释放租约与未终态尝试（P1-06）
            for r in target_rows:
                open_l = conn.execute(
                    "SELECT lease_id, state FROM colab_leases WHERE job_id = ? AND state IN ('active', 'releasing')",
                    (r["job_id"],),
                ).fetchone()
                if open_l is not None:
                    raise ColabPoolError(409, f"任务 {r['name']} 的旧租约 {open_l[0]} 仍为 {open_l[1]}，旧执行未确认结束前禁止重跑")
                open_a = conn.execute(
                    "SELECT attempt_id, status FROM colab_attempts WHERE job_id = ? AND status IN ('running', 'stopping')",
                    (r["job_id"],),
                ).fetchone()
                if open_a is not None:
                    raise ColabPoolError(409, f"任务 {r['name']} 的旧尝试 {open_a[0]} 仍为 {open_a[1]}，禁止重跑")

            retried = [r["name"] for r in target_rows]
            retried_set = set(retried)
            if retried:
                # 事务内按真实 par 检查重跑后完整任务集是否成环或并行死锁（P1-15）
                after_rows = [
                    (r["name"], r["line"], "queued" if r["name"] in retried_set else r["status"])
                    for r in existing
                ]
                cyc = _check_queue_cycle(project, par, after_rows)
                if cyc:
                    raise ColabPoolError(400, f"重跑后将导致依赖成环或并行死锁：{cyc}")

                qs = ",".join("?" for _ in retried)
                conn.execute(
                    f"UPDATE colab_jobs SET status = 'queued', requeue_on_stop = 0, current_attempt_id = NULL, "
                    f"last_host = NULL, rc = NULL, start_ts = NULL, end_ts = NULL, "
                    f"log_tail = NULL, last_line = NULL, log_mtime = NULL, artifact_dir = NULL, updated_at = ? "
                    f"WHERE queue_id = ? AND name IN ({qs})",
                    [now, qid, *retried],
                )
                conn.execute("UPDATE colab_queues SET updated_at = ? WHERE queue_id = ?", (now, qid))
                DB.colab_bump_gen(conn)

    msg = (
        f"{actor} 重跑了 {pid} 的 {nj} 中 {len(retried)} 条任务：{'、'.join(retried[:5])}"
        if retried else f"{pid} 的 {nj} 中没有可重跑的失败任务"
    )
    if retried:
        log_events([{
            "kind": "queue_edit", "host": pid, "project": project,
            "action": "retry", "jobs": retried, "actor": actor, "queue": f"{qroot}/{nj}", "msg": msg,
        }])
    return {
        "ok": True, "host": pid, "root": qroot, "jobs": nj, "project": project,
        "retried": retried, "backend": "colab_pool",
        "out": f"[labmon] {msg}\n",
    }


def queue_log(
    who: Actor | None,
    project: str,
    pool_id: str,
    jobs: str,
    job: str,
    *,
    lines: int = 200,
    attempt_id: str | None = None,
    t: float | None = None,
    live_log_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """读取 Colab 池原生队列任务尾日志（P1-16 / P2-07 / #1171）：
    - 严守 64 KiB / 1000 行上限与池成员对象权限围栏；
    - 按 attempt_id 定位当前在线 Colab 池实例实时拉取尾日志；
    - 实例已释放/离线时返回 SQLite 已留存尾日志或明确离线提示，绝不让看板扛长期日志归档。"""
    from . import queuectl as QCTL

    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    try:
        jname = QCTL.validate_job_name(job)
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, e.msg) from e
    n_lines = max(1, min(int(lines), LOG_MAX_LINES))
    nj = WP.norm_path(jobs.strip()) if jobs and jobs.strip() else ""

    att_host: str | None = None
    att_inst: str | None = None
    att_jobs: str = nj
    att_meta: dict[str, Any] = {}
    raw_text = ""
    eff_status = "unknown"
    eff_aid: str | None = attempt_id
    qroot = ""

    with DB.colab_read_conn() as conn:
        if conn is None:
            raise ColabPoolError(404, f"Colab 池 {pid} 中找不到队列 {nj or '(未指定)'}")
        jrow = None
        if nj:
            qid, qroot, _par = _get_queue_in_conn(conn, pid, project, nj)
            jrow = conn.execute(
                "SELECT job_id, status, log_tail, last_line, current_attempt_id FROM colab_jobs "
                "WHERE queue_id = ? AND name = ?",
                (qid, jname),
            ).fetchone()
            if jrow is None and not attempt_id:
                raise ColabPoolError(404, f"队列 {nj} 中找不到任务 {jname}")
        elif not attempt_id:
            raise ColabPoolError(400, "缺少清单名 jobs 或 attempt_id")

        eff_status = str(jrow[1]) if jrow is not None else "unknown"
        eff_aid = attempt_id or (str(jrow[4]) if (jrow is not None and jrow[4]) else None)

        if attempt_id:
            arow = conn.execute(
                "SELECT status, log_text, last_line, host_id, instance_id, jobs_name, meta_json FROM colab_attempts "
                "WHERE attempt_id = ? AND pool_id = ? AND project = ? AND job_name = ? "
                "AND (? = '' OR jobs_name = '' OR jobs_name = ?)",
                (attempt_id, pid, project, jname, nj, nj),
            ).fetchone()
            if arow is None:
                raise ColabPoolError(404, f"找不到任务 {jname} 的执行尝试 {attempt_id}")
            eff_status = str(arow[0])
            raw_text = str(arow[1] or arow[2] or "")
            att_host = str(arow[3]) if arow[3] else None
            att_inst = str(arow[4]) if arow[4] else None
            att_jobs = str(arow[5] or nj or "jobs.txt")
            att_meta = _json_loads_dict(arow[6])
        elif eff_aid:
            arow = conn.execute(
                "SELECT log_text, last_line, host_id, instance_id, jobs_name, meta_json FROM colab_attempts "
                "WHERE attempt_id = ? AND (jobs_name = '' OR jobs_name = ?)",
                (eff_aid, nj),
            ).fetchone()
            att_txt = str(arow[0] or arow[1] or "") if arow is not None else ""
            if arow is not None:
                att_host = str(arow[2]) if arow[2] else None
                att_inst = str(arow[3]) if arow[3] else None
                att_jobs = str(arow[4] or nj or "jobs.txt")
                att_meta = _json_loads_dict(arow[5])
            raw_text = att_txt or (str(jrow[2]) if (jrow is not None and jrow[2]) else (str(jrow[3]) if (jrow is not None and jrow[3]) else ""))
        else:
            raw_text = ""

    # 若关联实例在线，优先实时向该 Colab 池实例拉取尾日志（严格复用 queuectl 外置运行目录边界与 64 KiB / 1000 行上限，P1-12）
    source = "sqlite_cache" if raw_text else "offline"
    online = False
    offline_notice: str | None = None
    live_truncated = False
    if eff_aid and att_host:
        ep_host = _online_pool_agent_host(att_host, att_inst, t=t)
        if ep_host is not None or live_log_fn is not None:
            eff_jobs_rel = str(att_meta.get("jobs_name") or att_jobs or "jobs.txt").strip() or "jobs.txt"
            lease_work = str(att_meta.get("work_dir") or "").strip()
            ep_dr = str(ep_host.get("data_root") or "").strip() if ep_host is not None else ""
            if not lease_work:
                if att_meta.get("warm_reuse"):
                    lease_work = f"/tmp/labmon/leases/{eff_aid}/work"
                elif ep_dr:
                    lease_work = f"{ep_dr.rstrip('/')}/work"
                else:
                    lease_work = f"/tmp/labmon/leases/{eff_aid}/work"
            log_spec: dict[str, Any] = {
                "root": lease_work,
                "jobs": eff_jobs_rel,
                "job": jname,
                "lines": n_lines,
                "max_bytes": LOG_MAX_BYTES,
                "attempt_id": eff_aid,
            }
            if ep_dr and not att_meta.get("warm_reuse"):
                _, _, slug = QCTL.external_run_dirs(ep_dr, project, lease_work, eff_jobs_rel)
                log_spec["data_root"] = ep_dr
                log_spec["ext_run_rel"] = f"runs/{project}/{slug}"
            from . import link as LK
            try:
                if live_log_fn is not None:
                    lres = live_log_fn(att_host, log_spec, instance_id=att_inst)
                else:
                    assert ep_host is not None
                    lres = LK.link_for(ep_host).op("job_log", log_spec, timeout=15.0, need_primary=False)
                if isinstance(lres, Mapping) and lres.get("ok") is not False:
                    llines = lres.get("lines")
                    if isinstance(llines, list):
                        raw_text = "\n".join(str(x) for x in llines)
                        live_truncated = bool(lres.get("truncated"))
                        source = "live"
                        online = True
                    elif isinstance(lres.get("text"), str):
                        raw_text = lres["text"]
                        live_truncated = bool(lres.get("truncated"))
                        source = "live"
                        online = True
                elif isinstance(lres, Mapping) and int(lres.get("code") or 0) in (400, 403):
                    raise ColabPoolError(int(lres["code"]), str(lres.get("error") or "尾日志读取被目录围栏拒绝"))
            except ColabPoolError:
                raise
            except LK.LinkTransportError:
                # 仅明确传输异常/离线回落缓存或离线提示（P1-L）
                online = False
            except LK.LinkError as le:
                if le.code in (400, 403):
                    raise ColabPoolError(le.code, le.msg) from le
                online = False
            except Exception:  # noqa: BLE001 — 其余非预期传输异常回落离线
                online = False

    raw_lines = raw_text.splitlines() if raw_text else []
    truncated_lines = len(raw_lines) > n_lines
    line_sliced = "\n".join(raw_lines[-n_lines:]) if raw_lines else ""
    sliced, truncated_bytes = _truncate_utf8_tail(line_sliced, LOG_MAX_BYTES)
    truncated = bool(live_truncated or truncated_lines or truncated_bytes)

    if not online and eff_aid and att_host:
        offline_notice = "实例已释放或离线，看板不提供长期日志归档"
    if not sliced:
        if eff_aid and att_host and not online:
            notice = f"[labmon] 任务 {jname}（尝试 {eff_aid}，状态：{eff_status}）所属 Colab 池实例 {att_host} 已释放或离线，且无已留存尾日志（看板不提供长期日志归档）"
            source = "offline"
        else:
            notice = f"[labmon] 任务 {jname}（状态：{eff_status}）暂无已采集日志"
        text_out = notice
        out_txt = notice + "\n"
    else:
        text_out = sliced
        out_txt = sliced + ("\n" if not sliced.endswith("\n") else "")
    return {
        "ok": True, "host": pid, "root": qroot, "jobs": nj or att_jobs, "project": project,
        "job": jname, "status": eff_status, "attempt_id": eff_aid,
        "source": source, "online": online,
        **({"offline_notice": offline_notice} if offline_notice else {}),
        "text": text_out, "truncated": truncated, "backend": "colab_pool",
        "out": out_txt,
    }


# ==============================================================================
# 统一只读状态投影：项目快照车道/任务、跨机依赖、归档/删项目租约核对、总览投影
# ==============================================================================

def _unfinished_block_in_conn(conn: sqlite3.Connection, pid: str, now: float) -> str | None:
    lrows = conn.execute(
        "SELECT pool_id, host_id, state FROM colab_leases WHERE project = ? "
        "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))",
        (pid, now),
    ).fetchall()
    jrows = conn.execute(
        "SELECT pool_id, status, COUNT(*) FROM colab_jobs "
        "WHERE project = ? AND status IN ('queued', 'running', 'stopping', 'verify') GROUP BY pool_id, status",
        (pid,),
    ).fetchall()
    parts: list[str] = []
    if lrows:
        hosts_s = "、".join(sorted({f"{r[0]}({r[1]})" for r in lrows}))
        parts.append(f"Colab 池仍有未释放卡槽租约（{hosts_s}）")
    if jrows:
        run_n = sum(int(r[2]) for r in jrows if r[1] in ("running", "stopping"))
        q_n = sum(int(r[2]) for r in jrows if r[1] in ("queued", "verify"))
        sub = []
        if run_n:
            sub.append(f"{run_n} 个在跑")
        if q_n:
            sub.append(f"{q_n} 个未完成")
        pools_s = "、".join(sorted({str(r[0]) for r in jrows}))
        parts.append(f"Colab 池队列（{pools_s}）还有 {'、'.join(sub)}")
    return "；".join(parts) if parts else None


def unfinished_block_reason(pid: str, *, allowed_pools: set[str] | None = None) -> str | None:
    """核对项目 pid 在 Colab 池中是否仍有未完成任务或活跃/释放中租约（供归档与删项目门禁共用）。"""
    ensure_migrated()
    now = util.now()
    with DB.colab_read_conn() as conn:
        if conn is None:
            return None
        if allowed_pools is None:
            return _unfinished_block_in_conn(conn, pid, now)
        if not allowed_pools:
            return None
        qs = ",".join("?" for _ in allowed_pools)
        ps = sorted(allowed_pools)
        lrows = conn.execute(
            f"SELECT pool_id, host_id, state FROM colab_leases WHERE project = ? AND pool_id IN ({qs}) "
            "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))",
            [pid, *ps, now],
        ).fetchall()
        jrows = conn.execute(
            f"SELECT pool_id, status, COUNT(*) FROM colab_jobs "
            f"WHERE project = ? AND pool_id IN ({qs}) AND status IN ('queued', 'running', 'stopping', 'verify') GROUP BY pool_id, status",
            [pid, *ps],
        ).fetchall()
        parts: list[str] = []
        if lrows:
            hosts_s = "、".join(sorted({f"{r[0]}({r[1]})" for r in lrows}))
            parts.append(f"Colab 池仍有未释放卡槽租约（{hosts_s}）")
        if jrows:
            run_n = sum(int(r[2]) for r in jrows if r[1] in ("running", "stopping"))
            q_n = sum(int(r[2]) for r in jrows if r[1] in ("queued", "verify"))
            sub = ([f"{run_n} 个在跑"] if run_n else []) + ([f"{q_n} 个未完成"] if q_n else [])
            pools_s = "、".join(sorted({str(r[0]) for r in jrows}))
            parts.append(f"Colab 池队列（{pools_s}）还有 {'、'.join(sub)}")
        return "；".join(parts) if parts else None


def remove_project(pid: str) -> None:
    """永久删除项目时在主节点事务内重检无活跃工作后，清理其已释放租约与空队列（保留历史尝试与账本，P1-18/P2-01）。"""
    now = util.now()
    with DB.colab_write_tx("清理已删项目的 Colab 池队列") as conn:
        blk = _unfinished_block_in_conn(conn, pid, now)
        if blk:
            raise ColabPoolError(409, f"项目 {pid} 无法清理：{blk}")
        conn.execute("DELETE FROM colab_leases WHERE project = ? AND state IN ('released', 'expired')", (pid,))
        conn.execute("DELETE FROM colab_queues WHERE project = ?", (pid,))
        DB.colab_bump_gen(conn)


def _match_group(name: str, groups: list[dict[str, Any]], auto_groups: bool) -> str | None:
    """复用 collect._group_of 唯一分组实现（P2-09：确保自动分组如 x1_hi -> x1_ 完全一致）。"""
    from . import collect as CL
    return CL._group_of(name, groups, auto_groups)


def _build_pool_host_entry(pool_id: str, label: str, t: float) -> dict[str, Any]:
    """构造虚拟 Colab 池主机快照条目（明确带 colab_pool + ephemeral + pool 标记，与 caps.py 等价，P2-03）。"""
    return {
        "id": pool_id,
        "label": label or pool_id,
        "pool": True,
        "ephemeral": True,
        "colab_pool": pool_id,
        "type": "colab_pool",
        "ok": True,
        "error": None,
        "stale": False,
        "last_ok": t,
        "returned": None,
        "gpus": [],
        "mounts": [],
        "checks": [],
    }


def strip_materialized_lanes(
    snap: dict[str, Any],
    mat_targets: set[Any],
    *,
    eph_recs: Sequence[Mapping[str, Any]] = (),
    running_keys: set[str] | None = None,
) -> None:
    """按 (host_id, instance_id, job_name, attempt_id[, start_ts, end_ts]) 精确去除已物化到临时机的重复单任务（P1-6/R2 P2-3）：
    - 严禁仅凭 host_id + job_name 去重：若租约带有 instance_id，必须与目标临时实例的 instance_id 一致才去重；
    - 历史终态尝试优先按非空 attempt_id 精确匹配；若上报任务缺 attempt_id，则须同实例、已处终态且执行时间落在历史尝试时间窗内，绝不误删同实例更晚启动或仍在运行的同名普通任务；
    - 仅当非池车道内全部任务均被去重时才隐藏该车道，绝不误删同机其他任务或新复用实例。"""
    if not mat_targets:
        return
    inst_by_host: dict[str, str] = {}
    for r in eph_recs:
        if isinstance(r, Mapping) and r.get("host_id") and r.get("instance_id"):
            inst_by_host[str(r["host_id"])] = str(r["instance_id"])
    for h in snap.get("hosts") or ():
        if isinstance(h, Mapping) and h.get("id") and h.get("instance_id"):
            inst_by_host.setdefault(str(h["id"]), str(h["instance_id"]))

    lane_by_id = {
        str(ln["id"]): ln for ln in (snap.get("lanes") or ())
        if isinstance(ln, Mapping) and ln.get("id") and ln.get("type") != "colab_pool"
    }

    def _is_mat_job(j: Mapping[str, Any]) -> bool:
        lid = str(j.get("lane") or "")
        ln = lane_by_id.get(lid)
        if ln is None:
            return False
        jh = str(j.get("host") or ln.get("host") or "")
        jid = str(j.get("id") or "")
        jaid = str(j.get("attempt_id")) if j.get("attempt_id") else None
        jinst = str(j.get("instance_id") or ln.get("instance_id") or inst_by_host.get(jh) or "")
        for target in mat_targets:
            if len(target) == 6:
                mh, minst, mj, maid, m_start, m_end = target
                is_hist = True
            else:
                mh, minst, mj, maid = target
                m_start = m_end = None
                is_hist = False
            if mh != jh or mj != jid:
                continue
            if maid is not None and jaid is not None and maid != jaid:
                continue
            if minst is not None and jinst and minst != jinst:
                continue
            # 必须具备明确的 instance_id 或 attempt_id 正向匹配证据，严禁降级为仅凭 (host_id, job_name) 去重（终审 P1-2）
            att_ok = bool(maid is not None and jaid is not None and maid == jaid)
            if att_ok:
                return True
            inst_ok = bool(minst is not None and jinst and minst == jinst)
            if not is_hist:
                if inst_ok and jaid is None:
                    return True
                if inst_ok and maid is None:
                    return True
                continue
            # 历史终态尝试且上报 job 缺 attempt_id：须同实例、job 已终态且时间窗命中，绝不去重 running 或更晚启动的同名普通任务
            if jaid is not None or not inst_ok or m_end is None:
                continue
            jst = str(j.get("status") or "")
            if jst in ("running", "queued", "stopping", ""):
                continue
            j_s0 = j.get("start_ts")
            if not isinstance(j_s0, (int, float)) or isinstance(j_s0, bool):
                continue
            tol_s = 60.0
            if m_start is not None and float(j_s0) < float(m_start) - tol_s:
                continue
            if float(j_s0) > float(m_end):
                continue
            j_s1 = j.get("end_ts")
            if isinstance(j_s1, (int, float)) and not isinstance(j_s1, bool) and float(j_s1) > float(m_end) + tol_s:
                continue
            return True
        return False

    lane_total: dict[str, int] = {}
    lane_dropped: dict[str, int] = {}
    kept_jobs: list[dict[str, Any]] = []
    dropped_keys: set[str] = set()
    for j in snap.get("jobs") or ():
        lid = str(j.get("lane") or "") if isinstance(j, Mapping) else ""
        if lid in lane_by_id:
            lane_total[lid] = lane_total.get(lid, 0) + 1
            if _is_mat_job(j):
                lane_dropped[lid] = lane_dropped.get(lid, 0) + 1
                dropped_keys.add(f"{lid}/{j.get('id')}")
                continue
        kept_jobs.append(j)
    drop_lids = {
        lid for lid, tot in lane_total.items()
        if tot > 0 and lane_dropped.get(lid, 0) == tot
    }
    if dropped_keys or drop_lids:
        snap["jobs"] = kept_jobs
        kept_lanes = [ln for ln in (snap.get("lanes") or ()) if str(ln.get("id") or "") not in drop_lids]
        snap["lanes"] = kept_lanes
        # 混合车道仅裁剪掉部分物化任务时，复用 collect.summarize_lane_jobs 唯一实现同步重算保留车道的聚合计数（R4 P2-1）
        partial_lids = {lid for lid, cnt in lane_dropped.items() if cnt > 0 and lid not in drop_lids}
        if partial_lids:
            from . import collect as CL
            jobs_by_lane: dict[str, list[dict[str, Any]]] = {}
            for j in kept_jobs:
                jlid = str(j.get("lane") or "") if isinstance(j, Mapping) else ""
                if jlid in partial_lids:
                    jobs_by_lane.setdefault(jlid, []).append(j)
            for ln in kept_lanes:
                if isinstance(ln, dict) and str(ln.get("id") or "") in partial_lids:
                    CL.summarize_lane_jobs(ln, jobs_by_lane.get(str(ln["id"]), ()))
        if running_keys is not None:
            running_keys.difference_update(
                {k for k in running_keys if k in dropped_keys or k.split("/", 1)[0] in drop_lids}
            )


def project_lanes_and_jobs(
    pid: str,
    *,
    owner: str | None,
    groups: list[dict[str, Any]],
    auto_groups: bool,
    eph_recs: Sequence[Mapping[str, Any]],
    t: float,
    allowed_pools: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], set[Any]]:
    """为项目快照构造 Colab 池统一只读投影（#1169）：
    - 严格权限收口：优先使用调用者实时 `allowed_pools`；未指定时仅投影项目主人当前所属池（无主项目不展开任何私人池，防管理员间串池，P1-03）；
    - 返回 `(pool_hosts, lanes, jobs, materialized_targets)`：
      `materialized_targets` 为精确匹配的 `(host_id, instance_id, job_name, attempt_id)` 集合，仅去除同实例物化单任务而不误删同机其他车道、空转租约或复用新实例（P1-6/P2-02）。"""
    ensure_migrated()
    with DB.colab_read_conn() as conn:
        if conn is None:
            return [], [], [], set()
        qrows = conn.execute(
            "SELECT q.queue_id, q.pool_id, q.jobs_name, q.root, q.par, p.label "
            "FROM colab_queues q JOIN colab_pools p ON q.pool_id = p.pool_id "
            "WHERE q.project = ? ORDER BY q.pool_id ASC, q.queue_id ASC",
            (pid,),
        ).fetchall()
        if not qrows:
            return [], [], [], set()

        if allowed_pools is not None:
            allowed = set(allowed_pools)
        elif owner:
            allowed = user_pool_ids(owner)
        else:
            # 无主项目预生成快照不写入任何私人 Colab 池，读取时由当前查看者按自身成员集合实时叠加（P1-03/P1-9）
            allowed = set()

        active_leases = conn.execute(
            "SELECT l.pool_id, l.host_id, l.job_id, l.attempt_id, l.instance_id, a.job_name "
            "FROM colab_leases l LEFT JOIN colab_attempts a ON l.attempt_id = a.attempt_id "
            "WHERE l.project = ? AND (l.state = 'releasing' OR (l.state = 'active' AND (l.expires_at IS NULL OR l.expires_at > ?)))",
            (pid, t),
        ).fetchall()
        # 活跃消费者严格仅取 active/releasing 租约；物化去重目标独立查询 colab_attempts（含租约已释放的终态尝试及时间窗，R2 P2-3）
        attempt_rows = conn.execute(
            "SELECT pool_id, host_id, instance_id, job_name, attempt_id, status, start_ts, end_ts "
            "FROM colab_attempts "
            "WHERE project = ? AND host_id IS NOT NULL AND host_id != '' AND job_name != ''",
            (pid,),
        ).fetchall()

        eph_by_hid = {str(r.get("host_id")): r for r in eph_recs if isinstance(r, Mapping) and r.get("host_id")}
        consumers_by_pool: dict[str, list[str]] = {}
        materialized_targets: set[Any] = set()
        active_lease_att_by_triple: dict[tuple[str, str | None, str], str | None] = {}

        for lpid, lhid, ljid, laid, linst, ajname in active_leases:
            lp = str(lpid)
            lh = str(lhid)
            if lp not in allowed:
                continue
            linst_s = str(linst) if linst else None
            er_cur = eph_by_hid.get(lh)
            cur_iid = str(er_cur.get("instance_id") or "") if er_cur is not None else ""
            # 若同名 host_id 已被新 instance_id 复用，旧租约不得认领新实例为消费者或去重目标（P1-6）
            if linst_s and cur_iid and linst_s != cur_iid:
                continue
            consumers_by_pool.setdefault(lp, [])
            if lh not in consumers_by_pool[lp]:
                consumers_by_pool[lp].append(lh)
            # 仅当租约绑定了具体任务与尝试（非空转租约），才将其登记为精准物化去重目标（P1-6/P2-02）
            if ljid is not None and ajname:
                att_s = str(laid) if laid else None
                materialized_targets.add((lh, linst_s, str(ajname), att_s))
                active_lease_att_by_triple[(lh, linst_s, str(ajname))] = att_s

        for apid, ahid, ainst, ajname, aaid, astatus, astart, aend in attempt_rows:
            ap = str(apid)
            ah = str(ahid)
            if ap not in allowed:
                continue
            ainst_s = str(ainst) if ainst else None
            er_cur = eph_by_hid.get(ah)
            cur_iid = str(er_cur.get("instance_id") or "") if er_cur is not None else ""
            # 若同名 host_id 已被新 instance_id 复用，历史尝试不得认领新实例为去重目标（P1-6/R2 P2-3）
            if ainst_s and cur_iid and ainst_s != cur_iid:
                continue
            att_s = str(aaid) if aaid else None
            if str(astatus or "") in ("running", "stopping"):
                materialized_targets.add((ah, ainst_s, str(ajname), att_s))
                active_lease_att_by_triple.setdefault((ah, ainst_s, str(ajname)), att_s)
            else:
                st_f = float(astart) if isinstance(astart, (int, float)) else None
                en_f = float(aend) if isinstance(aend, (int, float)) else None
                materialized_targets.add((ah, ainst_s, str(ajname), att_s, st_f, en_f))

        for r in eph_recs:
            rp = r.get("colab_pool")
            rh = str(r.get("host_id") or "")
            if isinstance(rp, str) and rp and rh and is_colab_pool_id(rp):
                canon_rp = canonical_pool_id(rp)
                if canon_rp in allowed:
                    if r.get("state") == "online":
                        consumers_by_pool.setdefault(canon_rp, [])
                        if rh not in consumers_by_pool[canon_rp]:
                            consumers_by_pool[canon_rp].append(rh)
                    # 仅针对活跃租约/活跃尝试补齐实例物化标记，严禁残留 materialized_job 为非活跃历史尝试生成 attempt_id=None 通配目标
                    mj = r.get("materialized_job")
                    r_inst = str(r.get("instance_id")) if r.get("instance_id") else None
                    if isinstance(mj, str) and mj:
                        if (rh, r_inst, mj) in active_lease_att_by_triple:
                            act_att = active_lease_att_by_triple[(rh, r_inst, mj)]
                            materialized_targets.add((rh, r_inst, mj, str(r.get("attempt_id")) if r.get("attempt_id") else act_att))
                        elif (rh, None, mj) in active_lease_att_by_triple:
                            act_att = active_lease_att_by_triple[(rh, None, mj)]
                            materialized_targets.add((rh, r_inst, mj, str(r.get("attempt_id")) if r.get("attempt_id") else act_att))

        pool_hosts_map: dict[str, dict[str, Any]] = {}
        lanes: list[dict[str, Any]] = []
        jobs: list[dict[str, Any]] = []

        for qid, pool_id, jname, qroot, par, plabel in qrows:
            p_str = str(pool_id)
            if p_str not in allowed:
                continue
            if p_str not in pool_hosts_map:
                pool_hosts_map[p_str] = _build_pool_host_entry(p_str, str(plabel or p_str), t)
            jrows = _load_queue_rows_in_conn(conn, int(qid))
            lid = f"{p_str}:{jname}"
            lane_jobs, counts = _project_lane_jobs(
                pid, lid, jrows, groups=groups, auto_groups=auto_groups, eph_by_hid=eph_by_hid, t=t,
            )
            cyc_err = _check_queue_cycle(pid, int(par), [(r["name"], r["line"], r["status"]) for r in jrows])
            lanes.append({
                "id": lid,
                "label": str(jname),
                "host": p_str,
                "type": "colab_pool",
                "root": str(qroot),
                "queue": str(jname),
                "pool": True,
                "shared": p_str,
                "managed": True,
                "alive": counts["running"] > 0,
                "missing": False,
                "stale": False,
                "started": bool(jrows),
                "paused": None,
                "waiting": cyc_err if cyc_err else (
                    "暂无在线 Colab VM，等待分配"
                    if (counts["unfinished"] > 0 and counts["running"] == 0 and not consumers_by_pool.get(p_str))
                    else None
                ),
                "dep": "cycle" if cyc_err else None,
                "par": int(par),
                "running_n": counts["running"],
                "bad": {},
                "cycles": [],
                "holding": False,
                "has_hold": any(j["hold"] and j["status"] in ("running", "queued") for j in lane_jobs),
                "prep": False,
                "overrun": False,
                "consumers": list(consumers_by_pool.get(p_str) or []),
                "total": len(lane_jobs),
                "done": counts["done"],
                "failed": counts["failed"],
                "unfinished": counts["unfinished"],
                "no_gpu": counts["no_gpu"],
                "eta_ts": None,
            })
            jobs.extend(lane_jobs)

        return list(pool_hosts_map.values()), lanes, jobs, materialized_targets


def _project_lane_jobs(
    pid: str,
    lid: str,
    jrows: list[dict[str, Any]],
    *,
    groups: list[dict[str, Any]],
    auto_groups: bool,
    eph_by_hid: dict[str, Mapping[str, Any]],
    t: float,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    lane_jobs: list[dict[str, Any]] = []
    counts = {"running": 0, "done": 0, "failed": 0, "unfinished": 0, "no_gpu": 0}
    for jr in jrows:
        raw_st = jr["status"]
        killed_rc = None
        verify_flag = False
        stopping_flag = False
        if raw_st == "killed":
            st_proj = "failed"
            killed_rc = jr["rc"] if jr["rc"] is not None else 143
        elif raw_st == "stopping":
            st_proj = "running"
            stopping_flag = True
        elif raw_st == "verify":
            st_proj = "queued"
            verify_flag = True
        else:
            st_proj = raw_st

        if st_proj == "running":
            counts["running"] += 1
            counts["unfinished"] += 1
        elif st_proj == "queued":
            counts["unfinished"] += 1
        elif st_proj == "done":
            counts["done"] += 1
        elif st_proj == "failed":
            counts["failed"] += 1

        hints = jr.get("hints") or {}
        is_h = WP.is_hold(jr["name"])
        ng = jr.get("gpu_n")
        if st_proj in ("running", "queued") and (is_h or ng == 0):
            counts["no_gpu"] += 1

        live_j = None
        if jr["host"] and jr["host"] in eph_by_hid and st_proj == "running":
            er = eph_by_hid[jr["host"]]
            er_inst = str(er.get("instance_id") or "")
            jr_inst = str(jr.get("instance_id") or "")
            if not (er_inst and jr_inst and er_inst != jr_inst):
                for ej in er.get("jobs") or []:
                    if isinstance(ej, Mapping) and ej.get("id") == jr["name"]:
                        # 若两边都有 attempt_id，须一致才合并实时进度（P1-6/P1-16）
                        ej_aid = ej.get("attempt_id")
                        if ej_aid and jr["attempt_id"] and str(ej_aid) != str(jr["attempt_id"]):
                            continue
                        live_j = ej
                        break

        start_ts = jr["start_ts"]
        end_ts = jr["end_ts"]
        est_min = jr["est_min"]
        actual_min = round((end_ts - start_ts) / 60.0, 2) if (start_ts is not None and end_ts is not None and end_ts >= start_ts) else None
        elapsed_min = round(max(0.0, t - start_ts) / 60.0, 2) if (st_proj == "running" and start_ts is not None) else None
        eta_ts = None
        rem_min = None
        if st_proj == "running" and start_ts is not None and est_min is not None and est_min > 0:
            est_end = start_ts + est_min * 60.0
            eta_ts = est_end if est_end > t else (t + WP.overrun_left(t - start_ts))
            rem_min = round(max(0.0, eta_ts - t) / 60.0, 2)

        deps_list: list[list[Any]] = []
        for dp, dn, any_ok in WP.dep_keys(hints, pid):
            deps_list.append([dp, dn, "any"] if any_ok else [dp, dn])

        j_obj: dict[str, Any] = {
            "id": jr["name"],
            "lane": lid,
            "group": _match_group(jr["name"], groups, auto_groups),
            "status": st_proj,
            "stopping": stopping_flag,
            "host": jr["host"],
            "hold": is_h,
            "killed": killed_rc,
            "suspended": False,
            "verify": verify_flag,
            "frozen": False,
            "submitted_by": jr["submitted_by"],
            "est_min": est_min,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "actual_min": actual_min,
            "elapsed_min": elapsed_min,
            "remaining_min": rem_min,
            "eta_ts": eta_ts,
            "progress": list(live_j["progress"]) if (live_j and live_j.get("progress")) else None,
            "last_line": (live_j.get("last_line") if live_j else None) or jr["last_line"],
            "log_mtime": (live_j.get("log_mtime") if live_j else None) or jr["log_mtime"],
            "artifact_dir": (live_j.get("artifact_dir") if live_j else None) or jr["artifact_dir"],
            "deps": deps_list or None,
        }
        if jr["attempt_id"]:
            j_obj["attempt_id"] = jr["attempt_id"]
        if ng is not None:
            j_obj["gpu_n"] = int(ng)
        lane_jobs.append(j_obj)
    return lane_jobs, counts


def filter_project_snapshot_for_viewer(snap: dict[str, Any], viewer: Actor | str | None) -> dict[str, Any]:
    """项目快照读取时统一成员视图过滤与按需重建（P1-03/P1-9）：
    - 按查看者当前实时成员集合裁剪未授权 colab:<owner> 主机、车道、任务、告警、stale、compute、事件与 colab_budget；
    - 即使查看者是管理员，也严格隐藏非其成员的私人 Colab 池明细；撤权后已有预生成快照立即收敛；
    - 无主项目（或多成员项目）预生成快照缺失当前查看者有权池时，从 SQLite 实时叠加其已授权 Colab 池车道与任务。"""
    if viewer is None or not isinstance(snap, dict):
        return snap
    allowed = user_pool_ids(viewer)
    out = dict(snap)

    # 1. 过滤 hosts（含虚拟池主机及绑定了未授权池的物理临时主机；复用唯一 target_allowed，R4 P1-1）
    from . import caps as CP
    kept_hosts: list[dict[str, Any]] = []
    hidden_hids: set[str] = set()
    for h in snap.get("hosts") or ():
        if not isinstance(h, Mapping):
            continue
        hid = str(h.get("id") or "")
        cp = h.get("colab_pool")
        if (
            not target_allowed(hid, allowed)
            or (isinstance(cp, str) and cp and not target_allowed(cp, allowed))
            or (not cp and CP.caps_of_entry(h).tenancy == "colab_pool")
        ):
            hidden_hids.add(hid)
            continue
        kept_hosts.append(dict(h))
    out["hosts"] = kept_hosts

    # 2. 过滤 lanes & jobs
    kept_lanes: list[dict[str, Any]] = []
    hidden_lids: set[str] = set()
    for ln in snap.get("lanes") or ():
        if not isinstance(ln, Mapping):
            continue
        lh = str(ln.get("host") or "")
        sh = ln.get("shared")
        if lh in hidden_hids or not target_allowed(lh, allowed) or (isinstance(sh, str) and is_colab_pool_entry(sh) and not target_allowed(sh, allowed)):
            hidden_lids.add(str(ln.get("id") or ""))
            continue
        kept_lanes.append(dict(ln))
    out["lanes"] = kept_lanes

    kept_jobs: list[dict[str, Any]] = []
    for j in snap.get("jobs") or ():
        if not isinstance(j, Mapping):
            continue
        jl = str(j.get("lane") or "")
        jh = str(j.get("host") or "")
        if jl in hidden_lids or jh in hidden_hids or not target_allowed(jh, allowed) or not target_allowed(jl, allowed):
            continue
        kept_jobs.append(dict(j))
    out["jobs"] = kept_jobs

    # 3. 无主项目或多成员项目：补建预生成快照中缺失的当前查看者有权 Colab 池车道与任务（P1-9）
    added_pool_data = False
    proj_id = snap.get("id") or snap.get("project")
    loaded_pcfg: dict[str, Any] | None = None
    if isinstance(proj_id, str) and proj_id and allowed:
        present_pools = {
            canonical_pool_id(ln.get("host"))
            for ln in kept_lanes
            if ln.get("type") == "colab_pool" and is_colab_pool_id(ln.get("host"))
        }
        missing_pools: set[str] = set()
        with DB.colab_read_conn() as conn:
            if conn is not None:
                q_pids = conn.execute(
                    "SELECT DISTINCT pool_id FROM colab_queues WHERE project = ?",
                    (proj_id,),
                ).fetchall()
                for (qp,) in q_pids:
                    qs = str(qp)
                    if qs in allowed and qs not in present_pools:
                        missing_pools.add(qs)
        if missing_pools:
            snap_ts = float(snap.get("generated") or snap.get("ts") or util.now())
            groups: list[dict[str, Any]] = []
            auto_groups = False
            try:
                loaded_pcfg = PJ.load_cfg(proj_id)
                groups = list(loaded_pcfg.get("groups") or [])
                auto_groups = bool(loaded_pcfg.get("auto_groups"))
            except Exception:  # noqa: BLE001 — 合成快照测试可能未落盘项目配置
                pass
            from . import ephemeral as EP
            eph_recs = [r for r in EP._load_all_cached() if r.get("project") == proj_id]
            p_hosts, p_lanes, p_jobs, p_mat = project_lanes_and_jobs(
                proj_id,
                owner=None,
                groups=groups,
                auto_groups=auto_groups,
                eph_recs=eph_recs,
                t=snap_ts,
                allowed_pools=missing_pools,
            )
            if p_mat:
                strip_materialized_lanes(out, p_mat, eph_recs=eph_recs)
                kept_lanes = out["lanes"]
                kept_jobs = out["jobs"]
            if p_lanes or p_hosts:
                added_pool_data = True
                exist_hids = {str(h.get("id") or "") for h in kept_hosts}
                for ph in p_hosts:
                    if ph["id"] not in exist_hids:
                        kept_hosts.append(ph)
                        exist_hids.add(ph["id"])
                exist_lids = {str(ln.get("id") or "") for ln in kept_lanes}
                for pl in p_lanes:
                    if pl["id"] not in exist_lids:
                        kept_lanes.append(pl)
                        exist_lids.add(pl["id"])
                kept_jobs.extend(p_jobs)
                out["hosts"] = kept_hosts
                out["lanes"] = kept_lanes
                out["jobs"] = kept_jobs

    # 4. 过滤 stale
    if isinstance(snap.get("stale"), list):
        out["stale"] = [s for s in snap["stale"] if str(s) not in hidden_hids and target_allowed(s, allowed)]

    # 5. 过滤 compute 中的未授权 colab:<owner>（并补齐重建的池）
    comp = snap.get("compute")
    if isinstance(comp, Mapping):
        c2 = dict(comp)
        if isinstance(c2.get("configured"), list):
            c2["configured"] = [x for x in c2["configured"] if target_allowed(x, allowed)]
        if isinstance(c2.get("effective"), list):
            c2["effective"] = [x for x in c2["effective"] if target_allowed(x, allowed)]
        if isinstance(c2.get("stale"), list):
            c2["stale"] = [x for x in c2["stale"] if str(x) not in hidden_hids and target_allowed(x, allowed)]
        if isinstance(c2.get("colab_pools"), list):
            c2["colab_pools"] = [x for x in c2["colab_pools"] if target_allowed(x, allowed)]
        if isinstance(c2.get("options"), list):
            c2["options"] = [o for o in c2["options"] if not isinstance(o, Mapping) or target_allowed(o.get("id"), allowed)]
        if added_pool_data:
            cur_cp = list(c2.get("colab_pools") or [])
            for ln in kept_lanes:
                lh = str(ln.get("host") or "")
                if ln.get("type") == "colab_pool" and lh and lh not in cur_cp:
                    cur_cp.append(lh)
            c2["colab_pools"] = cur_cp
        out["compute"] = c2

    # 6. 过滤与脱敏 colab_budget（按查看者执行池主/普通成员共享字段白名单，绝不向非池主泄露 subscription/drive 等个人明细，终审 P1-5）
    _SHARED_BUDGET_KEYS = (
        "user", "pool_id", "balance", "rate", "updated", "sync_stale",
        "expire_at", "until", "run_end", "queued_n", "queued_cu",
        "queued_unknown", "short", "low",
    )

    def _sanitize_budget_pool(entry: Mapping[str, Any]) -> dict[str, Any]:
        ep = entry.get("pool_id")
        if not ep and isinstance(entry.get("user"), str) and USER_ID_RE.fullmatch(entry["user"]):
            ep = colab_pool_id(entry["user"])
        if ep and is_colab_pool_id(ep) and is_owner(ep, viewer):
            return dict(entry)
        return {k: entry[k] for k in _SHARED_BUDGET_KEYS if k in entry}

    def _sanitize_budget(raw_cb: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(raw_cb, Mapping):
            return None
        from . import ephemeral as EP
        cb_pools = raw_cb.get("pools")
        if isinstance(cb_pools, list):
            vis_pools = [
                _sanitize_budget_pool(p) for p in cb_pools
                if isinstance(p, Mapping) and target_allowed(p.get("pool_id"), allowed)
            ]
            return EP.summarize_colab_budget_pools(vis_pools)
        if raw_cb.get("pool_id") and not target_allowed(raw_cb.get("pool_id"), allowed):
            return None
        return _sanitize_budget_pool(raw_cb)

    cb = snap.get("colab_budget")
    if isinstance(cb, Mapping):
        out["colab_budget"] = _sanitize_budget(cb)
    elif added_pool_data and isinstance(proj_id, str) and proj_id:
        from . import ephemeral as EP
        snap_ts = float(snap.get("generated") or snap.get("ts") or util.now())
        out["colab_budget"] = _sanitize_budget(EP.colab_budget(proj_id, out, snap_ts))

    # 7. 过滤与未授权池相关的告警与事件（P1-9：普通 wait 与页面均立即收敛）
    if isinstance(snap.get("alerts"), list):
        def _alert_allowed(al: object) -> bool:
            if not isinstance(al, Mapping):
                return True
            ah = str(al.get("host") or "")
            alane = str(al.get("lane") or "")
            apool = str(al.get("pool_id") or "")
            if ah and (ah in hidden_hids or not target_allowed(ah, allowed)):
                return False
            if alane and (alane in hidden_lids or not target_allowed(alane, allowed)):
                return False
            if apool and not target_allowed(apool, allowed):
                return False
            akey = str(al.get("key") or "")
            if akey:
                for pref in ("colab_budget:", "ephemeral_unmonitored:"):
                    if akey.startswith(pref):
                        rest = akey[len(pref):].split(":", 1)[0].strip()
                        if rest and USER_ID_RE.fullmatch(rest) and colab_pool_id(rest) not in allowed:
                            return False
                m_cp = re.search(r"(?:^|:)(colab:[A-Za-z0-9][A-Za-z0-9._-]{0,31})(?:$|:)", akey, re.I)
                if m_cp and canonical_pool_id(m_cp.group(1)) not in allowed:
                    return False
                parts = akey.split(":")
                if len(parts) >= 2 and parts[1] in hidden_hids:
                    return False
                if any(hl and hl in akey for hl in hidden_lids):
                    return False
            return True

        out["alerts"] = [al for al in snap["alerts"] if _alert_allowed(al)]

    if isinstance(snap.get("events"), list):
        out["events"] = [
            ev for ev in snap["events"]
            if not isinstance(ev, Mapping) or (str(ev.get("host") or "") not in hidden_hids and target_allowed(ev.get("host"), allowed))
        ]

    # 8. 若有池被隐藏或补建，重算 summary 及派生项目状态（groups、no_work_since、跑空告警、all_done_ts，R1 P2-1）
    if hidden_lids or hidden_hids or added_pool_data:
        if isinstance(out.get("summary"), Mapping):
            sm = dict(out["summary"])
            sm["total"] = len(kept_jobs)
            sm["running"] = sum(1 for j in kept_jobs if j.get("status") == "running")
            sm["queued"] = sum(1 for j in kept_jobs if j.get("status") == "queued")
            sm["done"] = sum(1 for j in kept_jobs if j.get("status") == "done")
            sm["failed"] = sum(1 for j in kept_jobs if j.get("status") == "failed")
            out["summary"] = sm
        if loaded_pcfg is None and isinstance(proj_id, str) and proj_id:
            try:
                loaded_pcfg = PJ.load_cfg(proj_id)
            except Exception:  # noqa: BLE001 — 合成快照测试可能未落盘项目配置
                loaded_pcfg = None
        from . import collect as CL
        snap_ts = float(out.get("generated") or out.get("ts") or util.now())
        CL.recompute_view_derived_state(out, loaded_pcfg, snap_ts)

    return out


def waits_deps_overlay(
    proj_filter: set[str] | None,
    *,
    t: float,
    allowed_pools: set[str] | None = None,
) -> tuple[dict[tuple[str, str], dict[str, Any]], list[dict[str, Any]]]:
    """为 waits.board_deps_snapshot 提供 Colab 池原生队列的跨机依赖状态与车道拓扑（P1-17）：
    - 对齐 worker/deps.py 契约：`deps` 存依赖全集（after= + afterany=），`deps_any` 存软依赖子集；
    - 跨清单重名按确定性规则消歧（活跃优先，同级按 updated_at DESC, queue_id ASC）；
    - 标明 `from_colab_sqlite=True` 供调用方确保最新 SQLite 终态不被旧项目快照 pending 覆盖。"""
    ensure_migrated()
    jobs_out: dict[tuple[str, str], dict[str, Any]] = {}
    rank_by_key: dict[tuple[str, str], tuple[int, float, int]] = {}
    lanes_out: list[dict[str, Any]] = []
    with DB.colab_read_conn() as conn:
        if conn is None:
            return jobs_out, lanes_out
        if proj_filter is not None:
            if not proj_filter:
                return jobs_out, lanes_out
            qs = ",".join("?" for _ in proj_filter)
            qrows = conn.execute(
                f"SELECT queue_id, pool_id, project, jobs_name, par FROM colab_queues "
                f"WHERE project IN ({qs}) ORDER BY queue_id ASC",
                sorted(proj_filter),
            ).fetchall()
        else:
            qrows = conn.execute(
                "SELECT queue_id, pool_id, project, jobs_name, par FROM colab_queues ORDER BY queue_id ASC"
            ).fetchall()

        for qid, pool_id, project, jname, par in qrows:
            p_str = str(pool_id)
            if allowed_pools is not None and p_str not in allowed_pools:
                continue
            proj = str(project)
            jlist = _load_queue_rows_in_conn(conn, int(qid))
            todo_names: list[str] = []
            deps_map: dict[str, list[list[str]]] = {}
            deps_any_map: dict[str, list[list[str]]] = {}
            for jr in jlist:
                k = (proj, jr["name"])
                st = jr["status"]
                hid = jr["host"] or p_str
                home = ("colab_pool", p_str)
                upd_ts = float(jr["updated_at"] or 0.0)
                if st in ("queued", "running", "stopping", "verify"):
                    todo_names.append(jr["name"])
                    # 契约对齐 worker/deps.py：deps 含全部依赖，deps_any 仅含软依赖子集（P1-17）
                    d_all: list[list[str]] = []
                    d_any: list[list[str]] = []
                    for dp, dn, any_ok in WP.dep_keys(jr.get("hints") or {}, proj):
                        d_all.append([dp, dn])
                        if any_ok:
                            d_any.append([dp, dn])
                    if d_all:
                        deps_map[jr["name"]] = d_all
                    if d_any:
                        deps_any_map[jr["name"]] = d_any
                    eta_v = None
                    if st in ("running", "stopping") and jr["start_ts"] is not None and jr["est_min"]:
                        eta_v = float(jr["start_ts"]) + float(jr["est_min"]) * 60.0
                    dep: dict[str, Any] = {
                        "st": "pending", "host": hid, "home": home,
                        "t1": None, "eta": eta_v, "held": None, "st_t": None,
                        "from_snap": True, "from_colab_sqlite": True, "updated_at": upd_ts,
                    }
                    if jr["attempt_id"]:
                        dep["attempt_id"] = jr["attempt_id"]
                    cand_rank = (2 if st in ("running", "stopping") else 1, upd_ts, -int(qid))
                    if k not in rank_by_key or cand_rank > rank_by_key[k]:
                        rank_by_key[k] = cand_rank
                        jobs_out[k] = dep
                elif st in ("done", "failed", "killed"):
                    t_end = float(jr["end_ts"]) if jr["end_ts"] is not None else (upd_ts or t)
                    dep_t: dict[str, Any] = {
                        "st": "done" if st == "done" else "failed",
                        "host": hid, "home": home,
                        "t1": t_end, "eta": None, "held": None, "st_t": None,
                        "from_snap": True, "from_colab_sqlite": True, "updated_at": upd_ts,
                    }
                    if jr["attempt_id"]:
                        dep_t["attempt_id"] = jr["attempt_id"]
                    cand_rank = (0, t_end, -int(qid))
                    if k not in rank_by_key or cand_rank > rank_by_key[k]:
                        rank_by_key[k] = cand_rank
                        jobs_out[k] = dep_t
            if todo_names:
                lanes_out.append({
                    "project": proj,
                    "host": p_str,
                    "home": ("colab_pool", p_str),
                    "jobs": todo_names,
                    "deps": deps_map,
                    "deps_any": deps_any_map,
                    "par": int(par),
                    "held": None,
                    "queue": str(jname),
                })
    return jobs_out, lanes_out


def waits_project_snapshot_overlay(
    pid: str,
    *,
    viewer_pools: set[str] | None = None,
    attempt_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """为 waits.job_state / JobWatch 提供实时 SQLite Colab 池任务、车道与历史尝试终态（P1-04/P1-16）。
    返回 `(lanes, jobs, attempts_by_id)`，严格按 viewer_pools 过滤。"""
    ensure_migrated()
    with DB.colab_read_conn() as conn:
        if conn is None:
            return [], [], {}
        qrows = conn.execute(
            "SELECT queue_id, pool_id, jobs_name, root, par FROM colab_queues WHERE project = ? ORDER BY queue_id ASC",
            (pid,),
        ).fetchall()
        lanes: list[dict[str, Any]] = []
        jobs: list[dict[str, Any]] = []
        attempts_by_id: dict[str, dict[str, Any]] = {}
        for qid, pool_id, jname, qroot, par in qrows:
            p_str = str(pool_id)
            if viewer_pools is not None and p_str not in viewer_pools:
                continue
            lid = f"{p_str}:{jname}"
            jlist = _load_queue_rows_in_conn(conn, int(qid))
            cyc = _check_queue_cycle(pid, int(par), [(r["name"], r["line"], r["status"]) for r in jlist])
            lanes.append({
                "id": lid, "label": str(jname), "host": p_str, "type": "colab_pool",
                "root": str(qroot), "queue": str(jname), "par": int(par),
                "dep": "cycle" if cyc else None, "waiting": cyc, "bad": {},
            })
            for jr in jlist:
                raw_st = jr["status"]
                if raw_st == "killed":
                    st_v = "failed"
                elif raw_st == "stopping":
                    st_v = "running"
                elif raw_st == "verify":
                    st_v = "unknown"
                else:
                    st_v = raw_st
                j_d: dict[str, Any] = {
                    "id": jr["name"], "lane": lid, "host": jr["host"] or p_str,
                    "status": st_v, "start_ts": jr["start_ts"], "end_ts": jr["end_ts"],
                    "rc": jr["rc"],
                }
                if jr["attempt_id"]:
                    j_d["attempt_id"] = jr["attempt_id"]
                jobs.append(j_d)
        # 按需查询历史尝试终态（即使任务已重跑 A2，查旧 A1 仍可返回准确终态，P1-16）
        if attempt_id:
            arow = conn.execute(
                "SELECT attempt_id, pool_id, job_name, host_id, status, rc, start_ts, end_ts, jobs_name "
                "FROM colab_attempts WHERE project = ? AND attempt_id = ?",
                (pid, attempt_id),
            ).fetchone()
            if arow is not None:
                ap_str = str(arow[1])
                if viewer_pools is None or ap_str in viewer_pools:
                    ast = str(arow[4])
                    st_map = "failed" if ast == "killed" else ("running" if ast == "stopping" else ast)
                    attempts_by_id[str(arow[0])] = {
                        "id": str(arow[2]),
                        "attempt_id": str(arow[0]),
                        "lane": f"{ap_str}:{arow[8]}" if arow[8] else ap_str,
                        "host": str(arow[3] or ap_str),
                        "status": st_map,
                        "rc": arow[5],
                        "start_ts": arow[6],
                        "end_ts": arow[7],
                    }
        return lanes, jobs, attempts_by_id


def _pool_waiting_preview(
    conn: sqlite3.Connection | None,
    pid: str,
    label: str,
    grab: Mapping[str, Any],
    *,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], int, dict[str, int]]:
    """返回 Colab 池当前排队与抢卡中任务预览及全量按人排队计数（对齐 waitingTable 行结构，零写锁）。"""
    if conn is None:
        return [], 0, {}
    by_user_rows = conn.execute(
        "SELECT LOWER(COALESCE(submitted_by, '')), COUNT(*) FROM colab_jobs "
        "WHERE pool_id = ? AND status IN ('queued', 'launching') "
        "GROUP BY LOWER(COALESCE(submitted_by, ''))",
        (pid,),
    ).fetchall()
    queued_by_user: dict[str, int] = {}
    total = 0
    for u_low, cnt in by_user_rows:
        c_i = int(cnt or 0)
        total += c_i
        if u_low:
            queued_by_user[str(u_low)] = c_i
    if total <= 0:
        return [], 0, queued_by_user
    launching_jids = _launching_job_ids(grab)
    pending_jids: set[int] = set(launching_jids)
    for wc in (grab.get("warm_cards") or {}).values():
        if not isinstance(wc, Mapping):
            continue
        if wc.get("state") in ("launching", "start_pending"):
            pj = wc.get("pending_job")
            if isinstance(pj, Mapping) and isinstance(pj.get("job_id"), int):
                pending_jids.add(int(pj["job_id"]))
            elif isinstance(wc.get("job_id"), int):
                pending_jids.add(int(wc["job_id"]))
    rows = conn.execute(
        "SELECT j.job_id, j.project, q.jobs_name, j.name, j.submitted_by, j.status, "
        "j.last_host, j.current_attempt_id, j.gpu_n, j.hints_json, j.created_at, j.updated_at "
        "FROM colab_jobs j JOIN colab_queues q ON j.queue_id = q.queue_id "
        "WHERE j.pool_id = ? AND j.status IN ('queued', 'launching') "
        "ORDER BY CASE WHEN j.status='launching' THEN 0 ELSE 1 END, j.queue_id ASC, j.pos ASC, j.job_id ASC LIMIT ?",
        (pid, max(1, int(limit))),
    ).fetchall()
    grab_by_job: dict[int, Mapping[str, Any]] = {}
    for t_item in grab.get("tasks") or []:
        if isinstance(t_item, Mapping) and t_item.get("status") not in FG.TERMINAL_STATUSES:
            jid = t_item.get("job_id")
            if isinstance(jid, int):
                grab_by_job[jid] = t_item
    items: list[dict[str, Any]] = []
    for r in rows:
        jid, proj, qname, jname, sub_by, st, lhost, aid, gpu_n, hints_s, cat, uat = r
        jid_i = int(jid)
        hints = _json_loads_dict(hints_s)
        gt = grab_by_job.get(jid_i)
        gt_st = str(gt.get("status") or "") if gt is not None else ""
        is_reserved = jid_i in pending_jids
        is_launching = str(st) == "launching" or is_reserved or gt_st in ("submitting", "running")
        accel = str(hints.get("gpu") or hints.get("accel") or (gt.get("accel") if gt else "") or "")
        if is_reserved:
            why = "任务正在启动预留中，即将上卡"
        elif is_launching:
            why = "正在申请新 Colab 实例"
        elif gt_st == "tripped":
            why = "自动抢卡已暂停，等待池主核对后恢复"
        elif gt_st == "paused":
            why = "自动抢卡已人工暂停"
        elif gt_st == "waiting":
            why = "正在自动巡检可用 Colab 实例"
        else:
            why = "等待可用 Colab 槽位"
        items.append({
            "job_id": jid_i,
            "project": str(proj),
            "queue": str(qname),
            "name": str(jname),
            "user": str(sub_by or ""),
            "status": "launching" if is_launching else "queued",
            "state": "launching" if is_launching else "wait",
            "locked": is_reserved or str(st) == "launching",
            "lock_reason": "任务正在启动预留中，暂不可调整或取消" if (is_reserved or str(st) == "launching") else None,
            "pool_id": pid,
            "pool_label": label,
            "pool_rank": 0,
            "host": str(lhost) if lhost else None,
            "attempt_id": str(aid) if aid else None,
            "gpu_n": int(gpu_n) if gpu_n is not None else 1,
            "accel": accel or None,
            "high_mem": bool(hints.get("high_mem")),
            "since": float(cat or uat or 0.0) or None,
            "why": why,
        })
    items.sort(key=lambda x: (0 if x["status"] == "launching" else 1))
    for idx, it in enumerate(items, 1):
        it["pool_rank"] = idx
    return items, total, queued_by_user


def _pool_warm_cards_preview(
    conn: sqlite3.Connection | None,
    pid: str,
    grab: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """提取在线/预热/运行中的热卡只读摘要列表（按真实 warm_cards 字段并关联 colab_attempts 补全）。"""
    raw_cards = [
        c for c in (grab.get("warm_cards") or {}).values()
        if isinstance(c, Mapping) and str(c.get("state") or "") not in ("released", "closed", "ended")
    ]
    att_by_id: dict[str, dict[str, Any]] = {}
    reuse_by_inst: dict[str, int] = {}
    reuse_by_host: dict[str, int] = {}
    if conn is not None and raw_cards:
        aids: list[str] = []
        inst_ids: set[str] = set()
        host_ids: set[str] = set()
        for c in raw_cards:
            pj = c.get("pending_job") if isinstance(c.get("pending_job"), Mapping) else {}
            aid = str(c.get("attempt_id") or pj.get("attempt_id") or "").strip()
            if aid:
                aids.append(aid)
            if c.get("instance_id"):
                inst_ids.add(str(c["instance_id"]))
            if c.get("host_id"):
                host_ids.add(str(c["host_id"]))
        if aids:
            qs = ",".join("?" for _ in aids)
            for r in conn.execute(
                f"SELECT attempt_id, project, jobs_name, job_name, submitted_by, status, start_ts, meta_json "
                f"FROM colab_attempts WHERE attempt_id IN ({qs})",
                aids,
            ).fetchall():
                am = _json_loads_dict(r[7])
                att_by_id[str(r[0])] = {
                    "project": str(r[1]) if r[1] else None,
                    "jobs_name": str(r[2]) if r[2] else None,
                    "job_name": str(r[3]) if r[3] else None,
                    "submitted_by": str(r[4]) if r[4] else None,
                    "status": str(r[5]) if r[5] else None,
                    "start_ts": float(r[6]) if r[6] is not None else None,
                    "kill_stage": str(am.get("kill_stage") or "") or None,
                }
        if inst_ids:
            qs = ",".join("?" for _ in inst_ids)
            for iid, cnt in conn.execute(
                f"SELECT instance_id, COUNT(*) FROM colab_attempts WHERE pool_id = ? AND instance_id IN ({qs}) GROUP BY instance_id",
                [pid, *inst_ids],
            ).fetchall():
                if iid:
                    reuse_by_inst[str(iid)] = int(cnt or 0)
        if host_ids:
            qs = ",".join("?" for _ in host_ids)
            for hid, cnt in conn.execute(
                f"SELECT host_id, COUNT(*) FROM colab_attempts WHERE pool_id = ? AND host_id IN ({qs}) GROUP BY host_id",
                [pid, *host_ids],
            ).fetchall():
                if hid:
                    reuse_by_host[str(hid)] = int(cnt or 0)
    out: list[dict[str, Any]] = []
    for c in raw_cards:
        st = str(c.get("state") or "") or "warm_idle"
        is_idle = st in ("warm_idle", "resetting")
        pj = c.get("pending_job") if isinstance(c.get("pending_job"), Mapping) else {}
        aid = None if is_idle else (str(c.get("attempt_id") or pj.get("attempt_id") or "").strip() or None)
        att = att_by_id.get(aid) if aid else None
        if is_idle:
            proj = jobs_n = job_n = sub_u = kstage = None
            att_st = None
        else:
            proj = c.get("project") or pj.get("project") or (att["project"] if att else None) or c.get("current_project")
            jobs_n = c.get("jobs_name") or pj.get("jobs_name") or (att["jobs_name"] if att else None) or c.get("current_jobs")
            job_n = c.get("job_name") or pj.get("job_name") or (att["job_name"] if att else None) or c.get("current_job")
            sub_u = c.get("submitted_by") or pj.get("submitted_by") or (att["submitted_by"] if att else None) or c.get("current_user")
            kstage = c.get("kill_stage") or (att["kill_stage"] if att else None)
            att_st = att["status"] if att else None
        hid = str(c["host_id"]) if c.get("host_id") else None
        iid = str(c["instance_id"]) if c.get("instance_id") else None
        explicit_rc = int(c.get("reuse_count") or 0)
        att_rc = reuse_by_inst.get(iid, 0) if iid else (reuse_by_host.get(hid, 0) if hid else 0)
        rc_val = max(explicit_rc, att_rc)
        out.append({
            "host_id": hid,
            "instance_id": iid,
            "session_name": c.get("session_name"),
            "accel": str(c.get("accel") or "CPU"),
            "high_mem": bool(c.get("high_mem")),
            "state": st,
            "reuse_count": rc_val,
            "project": proj,
            "jobs_name": jobs_n,
            "job_name": job_n,
            "submitted_by": sub_u,
            "current_project": proj,
            "current_jobs": jobs_n,
            "current_job": job_n,
            "current_user": sub_u,
            "attempt_id": aid,
            "attempt_status": att_st,
            "kill_stage": kstage,
            "started_at": c.get("assigned_at") or c.get("started_at") or (att["start_ts"] if att else None) or c.get("created_at"),
            "idle_since": c.get("idle_since"),
        })
    return out


def _grab_attention_view(grab: Mapping[str, Any]) -> dict[str, Any] | None:
    """提炼需人工关注的抢卡暂停/切主冻结/待核对状态（无内部术语），正常态返回 None。"""
    raw_tasks = [x for x in (grab.get("tasks") or []) if isinstance(x, Mapping)]
    att_tasks = [x for x in raw_tasks if x.get("status") in FG.ATTENTION_STATUSES]
    paused_tasks = [x for x in raw_tasks if x.get("status") == "paused"]
    frozen = bool(grab.get("lease_frozen"))
    tasks = att_tasks + paused_tasks
    if not tasks and not frozen:
        return None
    tripped = any(x.get("status") == "tripped" for x in att_tasks)
    reconcile = any(x.get("status") in ("needs_reconcile", "cleanup_failed") for x in att_tasks)
    paused_only = (not att_tasks) and (not frozen) and bool(paused_tasks)
    first_why = str((tasks[0].get("last_err") or tasks[0].get("last_note") or tasks[0].get("reason") or "") if tasks else "").strip()
    if tripped and reconcile:
        title = "自动抢卡已暂停，且有待核对的实例"
    elif tripped:
        title = "自动抢卡已暂停"
    elif reconcile:
        title = "有待核对的 Colab 实例"
    elif frozen:
        title = "主备切换后已冻结自动申请"
    else:
        title = "自动申请已暂停"
    default_msg = (
        "主备切换后已暂缓自动申请，请打开状态抽屉核实后解冻"
        if frozen else ("可随时打开自动申请状态抽屉查看原因并恢复" if paused_only else "请打开抢卡状态抽屉查看详情并恢复")
    )
    return {
        "tripped": tripped,
        "needs_reconcile": reconcile,
        "frozen": frozen,
        "paused": bool(paused_tasks),
        "paused_only": paused_only,
        "count": max(1, len(tasks)),
        "title": title,
        "msg": first_why or default_msg,
    }


def _pool_member_stats(
    members: Sequence[str],
    owner: str,
    cu_summary: Mapping[str, Any] | None,
    queued_by_user: Mapping[str, int],
    warm_cards: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """汇总池内每位成员的当前占卡、全量排队数与累计 CU（支持任意人数，不限 2 人）。"""
    by_user = (cu_summary or {}).get("by_user") or {}
    run_cnt: dict[str, int] = {}
    for wc in warm_cards:
        u = str(wc.get("submitted_by") or wc.get("current_user") or "").lower()
        if u and wc.get("state") in ("busy", "running", "start_pending", "launching"):
            run_cnt[u] = run_cnt.get(u, 0) + 1
    cu_by_low: dict[str, float] = {}
    for uk, uv in by_user.items():
        if isinstance(uv, Mapping):
            cu_by_low[str(uk).lower()] = round(float(uv.get("total") or 0.0), 4)
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    for m in members:
        low = str(m).lower()
        if low in seen:
            continue
        seen.add(low)
        rows.append({
            "user": str(m),
            "role": "owner" if low == owner.lower() else "member",
            "cu_total": cu_by_low.get(low, 0.0),
            "running": run_cnt.get(low, 0),
            "queued": int(queued_by_user.get(low, 0)),
        })
    rows.sort(key=lambda x: (0 if x["role"] == "owner" else 1, -x["cu_total"], -x["running"], x["user"].lower()))
    return rows


COLAB_SERIES_RANGES: dict[str, tuple[int, int]] = {
    "24h": (24, 3600),
    "7d": (28, 6 * 3600),
    "30d": (30, 86400),
}

_COLAB_ACCEL_VRAM_GIB: dict[str, float] = {
    "H100": 80.0,
    "A100-80GB": 80.0,
    "A100": 40.0,
    "L4": 24.0,
    "G4": 24.0,
    "V100": 16.0,
    "T4": 16.0,
}


def _infer_vram_total_gib(rec: Mapping[str, Any]) -> float | None:
    """按 usage 记录的显式总量或卡型推算单卡显存容量（GiB），用于显存峰值百分比兜底。"""
    vtot = rec.get("vram_total")
    if isinstance(vtot, (int, float)) and not isinstance(vtot, bool) and float(vtot) > 0:
        return float(vtot)
    raw_acc = str(rec.get("accel") or "").strip()
    if raw_acc:
        up = raw_acc.upper()
        for k, v in _COLAB_ACCEL_VRAM_GIB.items():
            if k in up:
                return v
    models = rec.get("gpu_models")
    if isinstance(models, list):
        for m in models:
            up = str(m or "").upper()
            if "A100" in up and "80" in up:
                return 80.0
            for k, v in _COLAB_ACCEL_VRAM_GIB.items():
                if k in up:
                    return v
    return None


def _subtract_spans(
    spans: Sequence[tuple[float, float]],
    exclude: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
    """将 spans 合并后扣除 exclude 区间，避免受管热卡同时出现于 usage/ephemeral 记录时双算。"""
    base = _merge_spans(spans)
    excl = _merge_spans(exclude)
    if not base or not excl:
        return base
    out: list[tuple[float, float]] = []
    for a, b in base:
        cur = a
        for ea, eb in excl:
            if eb <= cur:
                continue
            if ea >= b:
                break
            if ea > cur:
                out.append((cur, ea))
            cur = max(cur, eb)
            if cur >= b:
                break
        if cur < b:
            out.append((cur, b))
    return out


def _pool_manual_colab_recs(
    pid: str,
    owner: str,
    start_ts: float,
    end_ts: float,
    now: float,
) -> tuple[dict[str, list[tuple[float, float]]], list[dict[str, Any]], set[str]]:
    """扫描 EP._load_all_cached()，返回归属本池的真实 Colab 手工实例时间窗、记录列表与跨池 host_id 集合。"""
    from . import ephemeral as EP
    from . import users as U

    owner_acc = U.account(owner) or {"name": owner}
    lease_map = active_pool_hosts_map(t=now)
    pid_low = pid.lower()
    manual_wins: dict[str, list[tuple[float, float]]] = {}
    matched: list[dict[str, Any]] = []
    other_hids: set[str] = set()
    for rec in EP._load_all_cached():
        hid = str(rec.get("host_id") or "").strip()
        if not hid:
            continue
        rec_cp = str(rec.get("colab_pool") or "").strip().lower()
        if rec_cp:
            if rec_cp != pid_low:
                other_hids.add(hid)
                continue
        else:
            if not EP._is_colab_rec(rec):
                continue
            rec_pp = str(rec.get("personal_pool") or "").strip().lower()
            if rec_pp and rec_pp != pid_low:
                other_hids.add(hid)
                continue
            if rec_pp != pid_low and not EP._belongs_to_user(rec, owner_acc, lease_map=lease_map):
                other_hids.add(hid)
                continue
        w0_raw = rec.get("started_at") or rec.get("first_seen")
        w0 = float(w0_raw) if isinstance(w0_raw, (int, float)) and not isinstance(w0_raw, bool) else start_ts
        if rec.get("state") == "online":
            w1 = now
        else:
            w1_raw = rec.get("down_at") or rec.get("last_seen") or w0
            w1 = float(w1_raw) if isinstance(w1_raw, (int, float)) and not isinstance(w1_raw, bool) else w0
        if w1 >= start_ts and w0 <= end_ts:
            manual_wins.setdefault(hid, []).append((w0, max(w0, w1)))
            matched.append(rec)
    return manual_wins, matched, other_hids


def _pool_series_gpu_vram(
    pid: str,
    owner: str,
    start_ts: float,
    end_ts: float,
    step_s: int,
    n_slots: int,
    now: float,
    *,
    manual_wins: Mapping[str, Sequence[tuple[float, float]]] | None = None,
    manual_recs: Sequence[Mapping[str, Any]] = (),
    other_pool_hids: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[float | None], list[float | None], list[int], list[int]]:
    """按本池租约、尝试与归属手工实例时间窗采集 GPU 与显存利用率（优先 series/<hid>.jsonl，不足再查 DB.query_usage 与在线快照）。"""
    from . import users as U

    gpu_sum = [0.0] * n_slots
    gpu_cnt = [0] * n_slots
    vram_sum = [0.0] * n_slots
    vram_cnt = [0] * n_slots
    host_windows: dict[str, list[tuple[float, float]]] = {}
    pool_attempt_ids: set[str] = set()
    other_leased_hids: set[str] = set(other_pool_hids)
    with DB.colab_read_conn() as conn:
        if conn is not None:
            for l_pid, hid, acq, rel in conn.execute(
                "SELECT pool_id, host_id, acquired_at, released_at FROM colab_leases "
                "WHERE host_id IS NOT NULL "
                "AND (released_at IS NULL OR released_at >= ?) AND (acquired_at IS NULL OR acquired_at <= ?)",
                (start_ts, end_ts),
            ).fetchall():
                if not hid:
                    continue
                if str(l_pid or "").lower() != pid.lower():
                    other_leased_hids.add(str(hid))
                    continue
                w0 = float(acq) if acq is not None else start_ts
                w1 = float(rel) if rel is not None else now
                host_windows.setdefault(str(hid), []).append((w0, max(w0, w1)))
            for aid, hid, st0, st1 in conn.execute(
                "SELECT attempt_id, host_id, start_ts, end_ts FROM colab_attempts "
                "WHERE pool_id = ? AND (end_ts IS NULL OR end_ts >= ?) AND (start_ts IS NULL OR start_ts <= ?)",
                (pid, start_ts, end_ts),
            ).fetchall():
                if aid:
                    pool_attempt_ids.add(str(aid))
                if hid:
                    w0 = float(st0) if st0 is not None else start_ts
                    w1 = float(st1) if st1 is not None else now
                    host_windows.setdefault(str(hid), []).append((w0, max(w0, w1)))
    for m_hid, m_ws in (manual_wins or {}).items():
        host_windows.setdefault(str(m_hid), []).extend(m_ws)

    def _in_win(hid: str, rt: float) -> bool:
        wins = host_windows.get(hid)
        if not wins:
            return False
        return any(w0 <= rt <= w1 for w0, w1 in wins)

    sdir = state_dir() / "series"
    series_has_gpu: set[tuple[str, int]] = set()
    series_has_vram: set[tuple[str, int]] = set()
    for hid in sorted(host_windows):
        sf = sdir / f"{hid}.jsonl"
        if not sf.exists():
            continue
        for row in read_rows_since(sf, start_ts, ts_key="t"):
            rt = row.get("t")
            if isinstance(rt, bool) or not isinstance(rt, (int, float)):
                continue
            rtf = float(rt)
            if not _in_win(hid, rtf):
                continue
            idx = int((rtf - start_ts) // step_s)
            if not (0 <= idx < n_slots):
                continue
            gpus = row.get("gpu")
            if not isinstance(gpus, list) or not gpus:
                continue
            g_utils: list[float] = []
            v_pcts: list[float] = []
            for g in gpus:
                if not isinstance(g, list) or len(g) < 3:
                    continue
                u_val = g[3] if (len(g) > 3 and isinstance(g[3], (int, float)) and not isinstance(g[3], bool)) else g[2]
                if isinstance(u_val, (int, float)) and not isinstance(u_val, bool):
                    g_utils.append(max(0.0, min(100.0, float(u_val))))
                if isinstance(g[0], (int, float)) and isinstance(g[1], (int, float)) and float(g[1]) > 0:
                    v_pcts.append(max(0.0, min(100.0, 100.0 * float(g[0]) / float(g[1]))))
            if g_utils:
                gpu_sum[idx] += sum(g_utils) / len(g_utils)
                gpu_cnt[idx] += 1
                series_has_gpu.add((hid, idx))
            if v_pcts:
                vram_sum[idx] += sum(v_pcts) / len(v_pcts)
                vram_cnt[idx] += 1
                series_has_vram.add((hid, idx))

    owner_low = owner.lower()
    usage_has_gpu: set[tuple[str, int]] = set()
    usage_has_vram: set[tuple[str, int]] = set()
    for hid_raw, rec in DB.query_usage(ephemeral_only=True, since_t=start_ts):
        hid = str(hid_raw)
        rt = rec.get("t")
        if isinstance(rt, bool) or not isinstance(rt, (int, float)):
            continue
        rtf = float(rt)
        aid_r = str(rec.get("attempt_id") or "").strip()
        if aid_r:
            if aid_r not in pool_attempt_ids:
                continue
        elif _in_win(hid, rtf):
            pass
        else:
            # 兼容 7 天后 ephemeral JSON 已清理但 30 天 SQLite usage 仍在的池主历史手工 Colab 实例
            if hid in other_leased_hids or hid in host_windows:
                continue
            if not (hid.lower().startswith("colab") or bool(rec.get("accel"))):
                continue
            p_own = U.owner_of(str(rec.get("p") or "")) if rec.get("p") else None
            if not p_own or p_own.lower() != owner_low:
                continue
        if str(rec.get("accel") or "").strip().upper() == "CPU":
            continue
        idx = int((rtf - start_ts) // step_s)
        if not (0 <= idx < n_slots):
            continue
        if (hid, idx) not in series_has_gpu:
            gu = rec.get("u") if rec.get("u") is not None else rec.get("gpu_util")
            if isinstance(gu, (int, float)) and not isinstance(gu, bool):
                gpu_sum[idx] += max(0.0, min(100.0, float(gu)))
                gpu_cnt[idx] += 1
                usage_has_gpu.add((hid, idx))
        if (hid, idx) not in series_has_vram:
            vp = rec.get("vram_pct")
            if vp is None:
                vpk = rec.get("vram_peak")
                vtot = _infer_vram_total_gib(rec)
                if isinstance(vpk, (int, float)) and not isinstance(vpk, bool) and vtot and vtot > 0:
                    vp = min(100.0, 100.0 * float(vpk) / vtot)
            if isinstance(vp, (int, float)) and not isinstance(vp, bool):
                vram_sum[idx] += max(0.0, min(100.0, float(vp)))
                vram_cnt[idx] += 1
                usage_has_vram.add((hid, idx))

    # 在线或刚结束的手工实例若尚无 series/usage 样本，用其最近一次上报的 gpus 快照兜底
    for rec in manual_recs:
        hid = str(rec.get("host_id") or "").strip()
        if not hid or str(rec.get("accel") or "").strip().upper() == "CPU":
            continue
        lt = rec.get("last_seen")
        gpus = rec.get("gpus")
        if isinstance(lt, bool) or not isinstance(lt, (int, float)) or not isinstance(gpus, list) or not gpus:
            continue
        idx = int((float(lt) - start_ts) // step_s)
        if not (0 <= idx < n_slots):
            continue
        g_utils = [
            max(0.0, min(100.0, float(g["util"])))
            for g in gpus
            if isinstance(g, Mapping) and isinstance(g.get("util"), (int, float)) and not isinstance(g.get("util"), bool)
        ]
        v_pcts = [
            max(0.0, min(100.0, 100.0 * float(g["used"]) / float(g["total"])))
            for g in gpus
            if isinstance(g, Mapping)
            and isinstance(g.get("used"), (int, float)) and not isinstance(g.get("used"), bool)
            and isinstance(g.get("total"), (int, float)) and not isinstance(g.get("total"), bool)
            and float(g["total"]) > 0
        ]
        if g_utils and (hid, idx) not in series_has_gpu and (hid, idx) not in usage_has_gpu:
            gpu_sum[idx] += sum(g_utils) / len(g_utils)
            gpu_cnt[idx] += 1
        if v_pcts and (hid, idx) not in series_has_vram and (hid, idx) not in usage_has_vram:
            vram_sum[idx] += sum(v_pcts) / len(v_pcts)
            vram_cnt[idx] += 1

    gpu_vals: list[float | None] = [round(gpu_sum[i] / gpu_cnt[i], 1) if gpu_cnt[i] > 0 else None for i in range(n_slots)]
    vram_vals: list[float | None] = [round(vram_sum[i] / vram_cnt[i], 1) if vram_cnt[i] > 0 else None for i in range(n_slots)]
    return gpu_vals, vram_vals, gpu_cnt, vram_cnt


def colab_pool_series(
    pool_id: str,
    *,
    who: Actor | str | None = None,
    range_key: str = "24h",
    t: float | None = None,
) -> dict[str, Any]:
    """按需聚合 Colab 池 24h/7d/30d 历史趋势（按人 CU、总 CU、GPU/显存利用率，严格按池成员鉴权）。"""
    ensure_migrated()
    if range_key not in COLAB_SERIES_RANGES:
        raise ColabPoolError(400, "range 参数仅支持 24h、7d 或 30d")
    pid = need_pool_member(pool_id, who)
    n_slots, step_s = COLAB_SERIES_RANGES[range_key]
    now = util.now() if t is None else float(t)
    if range_key == "30d":
        tz_off = WP.local_tz_offset(now)
        local_day = int((now + tz_off) // 86400)
        end_ts = float((local_day + 1) * 86400 - tz_off)
    else:
        end_ts = float(int(now // step_s + 1) * step_s)
    start_ts = end_ts - n_slots * step_s
    ts_list = [start_ts + i * step_s for i in range(n_slots)]

    members: list[str] = []
    led_rows: list[tuple[Any, ...]] = []
    att_rows: list[tuple[Any, ...]] = []
    lease_rows: list[tuple[Any, ...]] = []
    win_end_cap = min(now, end_ts)
    with DB.colab_read_conn() as conn:
        if conn is not None:
            m_rows = conn.execute(
                "SELECT user FROM colab_pool_members WHERE pool_id = ? "
                "ORDER BY CASE WHEN role='owner' THEN 0 ELSE 1 END, LOWER(user) ASC",
                (pid,),
            ).fetchall()
            members = [str(r[0]) for r in m_rows]
            led_rows = conn.execute(
                "SELECT t0, t1, user, cu FROM colab_cu_ledger "
                "WHERE pool_id = ? AND t1 >= ? AND t0 <= ?",
                (pid, start_ts, end_ts),
            ).fetchall()
            att_rows = conn.execute(
                "SELECT a.start_ts, a.end_ts, a.submitted_by, a.meta_json, "
                "(SELECT l.meta_json FROM colab_leases l WHERE l.pool_id = a.pool_id AND l.attempt_id = a.attempt_id "
                "ORDER BY l.heartbeat_at DESC, l.acquired_at DESC, l.lease_id DESC LIMIT 1), "
                "j.hints_json, a.host_id "
                "FROM colab_attempts a LEFT JOIN colab_jobs j ON j.job_id = a.job_id "
                "WHERE a.pool_id = ? AND a.start_ts <= ? AND (a.end_ts IS NULL OR a.end_ts >= ?)",
                (pid, win_end_cap, start_ts),
            ).fetchall()
            lease_rows = conn.execute(
                "SELECT acquired_at, released_at, holder, meta_json, NULL, NULL, host_id FROM colab_leases "
                "WHERE pool_id = ? AND (attempt_id IS NULL OR attempt_id = '') "
                "AND acquired_at <= ? AND (released_at IS NULL OR released_at >= ?)",
                (pid, win_end_cap, start_ts),
            ).fetchall()

    owner = colab_pool_owner(pid) or ""
    if owner and owner.lower() not in {m.lower() for m in members}:
        members.insert(0, owner)
    member_low_map = {m.lower(): m for m in members}
    user_cu: dict[str, list[float]] = {m: [0.0] * n_slots for m in members}
    user_gh: dict[str, list[float]] = {m: [0.0] * n_slots for m in members}
    cu_tot = [0.0] * n_slots
    has_cu_slot = [False] * n_slots

    for r_t0, r_t1, r_u, r_cu in led_rows:
        t0, t1, cu_v = float(r_t0 or 0.0), float(r_t1 or 0.0), float(r_cu or 0.0)
        if cu_v <= 0 and t1 <= t0:
            continue
        raw_u = str(r_u or owner or "外部")
        uname = member_low_map.get(raw_u.lower(), raw_u)
        if uname not in user_cu:
            user_cu[uname] = [0.0] * n_slots
            user_gh[uname] = [0.0] * n_slots
        span = max(1.0, t1 - t0)
        i0 = max(0, int((t0 - start_ts) // step_s))
        i1 = min(n_slots - 1, int((max(t0, t1) - start_ts) // step_s))
        for i in range(i0, i1 + 1):
            b0, b1 = ts_list[i], ts_list[i] + step_s
            ov = _overlap_s(t0, max(t0 + 1.0, t1), b0, b1) if t1 > t0 else (1.0 if b0 <= t0 < b1 else 0.0)
            if ov <= 0:
                continue
            frac = min(1.0, ov / span) if t1 > t0 else 1.0
            part_cu = cu_v * frac
            user_cu[uname][i] += part_cu
            cu_tot[i] += part_cu
            has_cu_slot[i] = True

    # 按真实占卡区间（colab_attempts + 无 attempt 的独立 colab_leases）精确统计成员 GPU 时长，排除纯 CPU 任务，杜绝按余额采样窗 t0/t1 高估或重复累加
    managed_spans_by_host: dict[str, list[tuple[float, float]]] = {}
    for r_s, r_e, r_u, r_meta, r_lmeta, r_hints, r_hid in (*att_rows, *lease_rows):
        meta = _json_loads_dict(r_meta)
        lmeta = _json_loads_dict(r_lmeta)
        jhints = _json_loads_dict(r_hints)
        acc_val = str(meta.get("accel") or lmeta.get("accel") or jhints.get("accel") or "").strip().upper()
        if acc_val == "CPU" or (not acc_val and _is_cpu_only_hints(jhints)):
            continue
        a0 = max(float(r_s or 0.0), start_ts)
        a1 = min(float(r_e) if r_e is not None else win_end_cap, win_end_cap)
        if a1 <= a0:
            continue
        if r_hid:
            managed_spans_by_host.setdefault(str(r_hid), []).append((a0, a1))
        raw_u = str(r_u or owner or "外部")
        uname = member_low_map.get(raw_u.lower(), raw_u)
        if uname not in user_cu:
            user_cu[uname] = [0.0] * n_slots
            user_gh[uname] = [0.0] * n_slots
        i0 = max(0, int((a0 - start_ts) // step_s))
        i1 = min(n_slots - 1, int((a1 - start_ts) // step_s))
        for i in range(i0, i1 + 1):
            b0, b1 = ts_list[i], ts_list[i] + step_s
            ov = _overlap_s(a0, a1, b0, b1)
            if ov > 0:
                user_gh[uname][i] += ov / 3600.0

    # 将归属本池的真实 Colab 手工实例（personal_pool == pid / colab_pool == pid）纳入成员 GPU 时长与 GPU/显存趋势，按受管区间去重防双算
    from . import users as U
    manual_wins, manual_recs, other_pool_hids = _pool_manual_colab_recs(pid, owner, start_ts, end_ts, now)
    manual_spans_by_user_host: dict[tuple[str, str], list[tuple[float, float]]] = {}
    manual_rec_by_hid = {str(r.get("host_id") or ""): r for r in manual_recs if r.get("host_id")}
    owner_low = owner.lower()
    # 1) 来自 SQLite usage 的已完成手工 Colab 任务（严格排除带 attempt_id、纯 CPU 与跨池记录）
    for hid_raw, urec in DB.query_usage(ephemeral_only=True, since_t=start_ts):
        hid = str(hid_raw)
        if str(urec.get("attempt_id") or "").strip():
            continue
        if hid in other_pool_hids:
            continue
        m_rec = manual_rec_by_hid.get(hid)
        if m_rec is None:
            if not (hid.lower().startswith("colab") or bool(urec.get("accel"))):
                continue
            p_own = U.owner_of(str(urec.get("p") or "")) if urec.get("p") else None
            if not p_own or p_own.lower() != owner_low:
                continue
        acc_u = str(urec.get("accel") or (m_rec.get("accel") if m_rec else "") or "").strip().upper()
        if acc_u == "CPU" or (not acc_u and (urec.get("ngpu") == 0 or urec.get("gpus") == 0)):
            continue
        t_end = urec.get("t")
        if isinstance(t_end, bool) or not isinstance(t_end, (int, float)):
            continue
        t_start = urec.get("s")
        if isinstance(t_start, bool) or not isinstance(t_start, (int, float)):
            mins = float(urec.get("min") or 0.0)
            t_start = float(t_end) - max(0.0, mins * 60.0)
        a0 = max(float(t_start), start_ts)
        a1 = min(float(t_end), win_end_cap)
        if a1 <= a0:
            continue
        raw_u = str((m_rec.get("pushed_by") if m_rec else None) or owner or "外部")
        uname = member_low_map.get(raw_u.lower(), owner or raw_u)
        manual_spans_by_user_host.setdefault((uname, hid), []).append((a0, a1))
    # 2) 来自在线手工实例中尚未写入 usage 的运行中任务
    for m_rec in manual_recs:
        hid = str(m_rec.get("host_id") or "").strip()
        if not hid or str(m_rec.get("accel") or "").strip().upper() == "CPU":
            continue
        raw_u = str(m_rec.get("pushed_by") or owner or "外部")
        uname = member_low_map.get(raw_u.lower(), owner or raw_u)
        for j in m_rec.get("jobs") or []:
            if not isinstance(j, Mapping) or j.get("status") != "running":
                continue
            js = j.get("start_ts")
            if isinstance(js, bool) or not isinstance(js, (int, float)):
                continue
            a0 = max(float(js), start_ts)
            a1 = win_end_cap
            if a1 > a0:
                manual_spans_by_user_host.setdefault((uname, hid), []).append((a0, a1))
    for (uname, hid), raw_spans in manual_spans_by_user_host.items():
        deduped = _subtract_spans(raw_spans, managed_spans_by_host.get(hid, ()))
        if not deduped:
            continue
        if uname not in user_cu:
            user_cu[uname] = [0.0] * n_slots
            user_gh[uname] = [0.0] * n_slots
        for a0, a1 in deduped:
            i0 = max(0, int((a0 - start_ts) // step_s))
            i1 = min(n_slots - 1, int((a1 - start_ts) // step_s))
            for i in range(i0, i1 + 1):
                b0, b1 = ts_list[i], ts_list[i] + step_s
                ov = _overlap_s(a0, a1, b0, b1)
                if ov > 0:
                    user_gh[uname][i] += ov / 3600.0

    gpu_vals, vram_vals, gpu_cnt, vram_cnt = _pool_series_gpu_vram(
        pid, owner, start_ts, end_ts, step_s, n_slots, now,
        manual_wins=manual_wins, manual_recs=manual_recs, other_pool_hids=other_pool_hids,
    )
    cu_vals: list[float | None] = [round(cu_tot[i], 3) if has_cu_slot[i] else None for i in range(n_slots)]

    mem_series: list[dict[str, Any]] = []
    for uname, arr in user_cu.items():
        tot_u = round(sum(arr), 3)
        tot_gh = round(sum(user_gh[uname]), 2)
        in_pool = uname.lower() in member_low_map
        if tot_u > 0 or tot_gh > 0 or in_pool:
            mem_series.append({
                "key": uname,
                "label": uname,
                "in_pool": in_pool,
                "cu": [round(v, 3) for v in arr],
                "gpu_h": [round(v, 3) for v in user_gh[uname]],
                "total_cu": tot_u,
                "total_gpu_h": tot_gh,
            })
    mem_series.sort(key=lambda x: (-x["total_cu"], 0 if x["in_pool"] else 1, x["label"].lower()))

    def _agg(vals: list[float | None]) -> tuple[float | None, float | None, float | None]:
        valid = [(i, v) for i, v in enumerate(vals) if v is not None]
        if not valid:
            return None, None, None
        avg = round(sum(v for _, v in valid) / len(valid), 2)
        pk_i, pk_v = max(valid, key=lambda x: x[1])
        return avg, round(pk_v, 2), ts_list[pk_i]

    cu_avg, cu_pk, cu_pk_ts = _agg(cu_vals)
    g_avg, g_pk, g_pk_ts = _agg(gpu_vals)
    v_avg, v_pk, v_pk_ts = _agg(vram_vals)
    covered = sum(1 for i in range(n_slots) if has_cu_slot[i] or gpu_cnt[i] > 0 or vram_cnt[i] > 0)
    return {
        "pool_id": pid,
        "range": range_key,
        "bucket_s": step_s,
        "start": start_ts,
        "end": min(now, end_ts),
        "covered_buckets": covered,
        "ts": ts_list,
        "members": mem_series,
        "metrics": {
            "cu": cu_vals,
            "gpu": gpu_vals,
            "vram_pct": vram_vals,
        },
        "summary": {
            "cu": {"total": round(sum(cu_tot), 3), "avg": cu_avg, "peak": cu_pk, "peak_ts": cu_pk_ts},
            "gpu": {"avg": g_avg, "peak": g_pk, "peak_ts": g_pk_ts},
            "vram": {"avg_pct": v_avg, "peak_pct": v_pk, "peak_ts": v_pk_ts},
        },
    }


def overview_pools_for_user(who: Actor) -> list[dict[str, Any]]:
    """供 users.view 投影到 /overview.json 的 colab_pools 列表（严格仅本人所属池，绝不向非池主泄露订阅与个人明细）。"""
    from . import ephemeral as EP
    from . import users as U
    pools = list_pools_for_user(who, include_ledger=True)
    now = util.now()
    ep_recs = EP._load_all_cached()
    lease_map = active_pool_hosts_map(t=now)
    out: list[dict[str, Any]] = []
    with DB.colab_read_conn() as conn:
        for p in pools:
            pid = p["pool_id"]
            is_own = is_owner(pid, who)
            # 读取池主完整 provider_state 仅用于计算脱敏摘要（grab/sync_stale/最近到期时间戳），绝不把私密字段或 lots 泄给非池主
            raw_ps: dict[str, Any] = dict(p.get("provider_state") or {})
            if not is_own and conn is not None:
                prow = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
                if prow:
                    raw_ps = _json_loads_dict(prow[0])
            grab = _norm_colab_grab(raw_ps.get("grab"))
            hsum = p.get("host_summary") if isinstance(p.get("host_summary"), Mapping) else pool_host_summary(pid, pstate=raw_ps, t=now)
            waiting, waiting_total, queued_by_user = _pool_waiting_preview(conn, pid, p["label"], grab, limit=50)
            warm_cards = _pool_warm_cards_preview(conn, pid, grab)
            grab_att = _grab_attention_view(grab)
            member_stats = _pool_member_stats(p["members"], p["owner"], p.get("cu_summary"), queued_by_user, warm_cards)
            # 合并活跃热卡与归属本池/池主的在线手工实例（按 host_id 去重），并与已结束手工实例最大结束时刻对齐 colab_sync_stale
            live_hids: set[str] = set()
            live_anon = 0
            for wc in warm_cards:
                if wc.get("state") in ("busy", "running", "warm_idle", "start_pending", "launching"):
                    whid = str(wc.get("host_id") or "").strip()
                    if whid:
                        live_hids.add(whid)
                    else:
                        live_anon += 1
            owner_acc = U.account(p["owner"]) or {"name": p["owner"]}
            warm_hids = {str(wc.get("host_id") or "").strip() for wc in warm_cards if wc.get("host_id")}
            manual_online: list[dict[str, Any]] = []
            rec_ended: float | None = None
            for rec in ep_recs:
                is_pool_rec = str(rec.get("colab_pool") or "").strip().lower() == pid.lower()
                is_pers_rec = EP._is_colab_rec(rec) and str(rec.get("personal_pool") or "").strip().lower() == pid.lower()
                if not (is_pool_rec or EP._is_colab_rec(rec)):
                    continue
                if not (is_pool_rec or is_pers_rec or EP._belongs_to_user(rec, owner_acc, lease_map=lease_map)):
                    continue
                if rec.get("state") == "online":
                    ehid = str(rec.get("host_id") or "").strip()
                    if ehid:
                        live_hids.add(ehid)
                    else:
                        live_anon += 1
                    if ehid and ehid not in warm_hids:
                        manual_online.append({
                            "host_id": ehid,
                            "instance_id": rec.get("instance_id"),
                            "label": rec.get("label") or ehid,
                            "accel": rec.get("accel"),
                            "spec": EP.rec_spec(rec),
                            "cu_rate": rec.get("cu_rate"),
                            "started_at": rec.get("started_at") or rec.get("first_seen"),
                        })
                else:
                    end_t = rec.get("down_at") or rec.get("last_seen")
                    if isinstance(end_t, (int, float)) and not isinstance(end_t, bool) and math.isfinite(float(end_t)) and float(end_t) > 0:
                        val = float(end_t)
                        if rec_ended is None or val > rec_ended:
                            rec_ended = val
            live_n = len(live_hids) + live_anon
            ps_for_stale = raw_ps
            if rec_ended is not None and rec_ended > float(raw_ps.get("last_ended_at") or 0):
                ps_for_stale = dict(raw_ps, last_ended_at=rec_ended)
            sync_stale = EP.colab_sync_stale(ps_for_stale, live_n, now)
            lots = EP.colab_lots(raw_ps, now)
            next_lot = next((x for x in lots if x.get("exp") is not None), None)
            pre_open = any(x.get("pre") for x in lots) or (not lots and not raw_ps.get("subscription"))
            raw_expire_at = raw_ps.get("expire_at")
            eff_expire_at = (
                next_lot.get("exp_date")
                if (isinstance(next_lot, Mapping) and next_lot.get("exp_date"))
                else (raw_expire_at if pre_open else None)
            )
            eff_req_drive = _pool_requires_drive_sync_from_ps(raw_ps)
            raw_req_drive = raw_ps.get("require_drive_sync") if isinstance(raw_ps.get("require_drive_sync"), bool) else None
            pinfo_raw = hsum.get("provider_info")
            pinfo: dict[str, Any] | None = dict(pinfo_raw) if isinstance(pinfo_raw, Mapping) else None
            if pinfo is not None and not is_own:
                pinfo.pop("configured", None)
                pinfo.pop("has_token", None)
            item: dict[str, Any] = {
                "pool_id": pid,
                "owner": p["owner"],
                "label": p["label"],
                "members": p["members"],
                "members_ver": p.get("members_ver", 1),
                "shared": p["shared"],
                "is_owner": is_own,
                "max_concurrent": p["max_concurrent"],
                "gpu_order": p["gpu_order"],
                "high_mem": p["high_mem"],
                "default_timeout_min": p["default_timeout_min"],
                "default_max_cu": p["default_max_cu"],
                "idle_release_s": p["idle_release_s"],
                "require_drive_sync": raw_req_drive,
                "effective_require_drive_sync": eff_req_drive,
                "queues_count": p["queues_count"],
                "job_counts": p["job_counts"],
                "active_leases": p["active_leases"],
                "drive_summary": p["drive_summary"],
                "cu_summary": p.get("cu_summary"),
                "balance": raw_ps.get("balance"),
                "rate": raw_ps.get("rate"),
                "active": raw_ps.get("active"),
                "updated": raw_ps.get("updated"),
                "sync_stale": sync_stale,
                "expire_at": raw_expire_at if is_own else None,
                "effective_expire_at": eff_expire_at,
                "provider_online": hsum["provider_online"],
                "provider_info": pinfo,
                "warm_cards_count": hsum["warm_cards_count"],
                "warm_cards": warm_cards,
                "manual_online": manual_online,
                "adoptable_sessions_count": hsum["adoptable_sessions_count"],
                "adoptable_sessions": hsum.get("adoptable_sessions") or [],
                "grab_summary": hsum["grab_summary"],
                "grab_attention": grab_att,
                "waiting": waiting,
                "waiting_total": waiting_total,
                "member_stats": member_stats,
            }
            if is_own:
                item["lots"] = lots
                item["next_lot"] = next_lot
                item["pre_open"] = pre_open
                if isinstance(raw_ps.get("subscription"), Mapping):
                    item["subscription"] = dict(raw_ps["subscription"])
                if isinstance(raw_ps.get("drive"), Mapping):
                    item["drive"] = dict(raw_ps["drive"])
            out.append(item)
    return out


def viewer_pools_sig(who: Actor | str | None) -> tuple[Any, ...]:
    """查看者池成员版本与队列状态签名（不含余额噪声，供项目快照缓存键与 JobWatch 精准失效，P1-03/04/P2-08）。"""
    uname = _actor_name(who)
    if not uname:
        return (DB.colab_queue_sig(), ())
    with DB.colab_read_conn() as conn:
        if conn is None:
            return (DB.colab_queue_sig(), ())
        rows = conn.execute(
            "SELECT p.pool_id, p.members_ver FROM colab_pools p "
            "JOIN colab_pool_members m ON p.pool_id = m.pool_id "
            "WHERE LOWER(m.user) = ? ORDER BY p.pool_id ASC",
            (uname.lower(),),
        ).fetchall()
    return (DB.colab_queue_sig(), tuple((str(r[0]), int(r[1])) for r in rows))


def colab_pools_sig(user: str) -> tuple[Any, ...]:
    """供 /overview.json 缓存键使用的 Colab 池全量版本签名（零写锁）。"""
    lf = _find_legacy_file(user) if isinstance(user, str) and USER_ID_RE.fullmatch(user) else None
    return (DB.colab_sig(), viewer_pools_sig(user), file_sig(lf) if lf is not None else None)


# ==============================================================================
# Colab 池自动抢卡状态机（复用 fleetgrab 原语）、热卡收编与 401 失联空卡止损（#1170）
# ==============================================================================

VALID_COLAB_ACCELS: tuple[str, ...] = ("A100", "H100", "G4", "L4", "T4", "CPU", "v5e1", "v6e1")
_ACCEL_CANON: dict[str, str] = {x.lower(): x for x in VALID_COLAB_ACCELS}
MANAGED_SESSION_PREFIX = "labmon-pool-"
GRAB_SUBMIT_TIMEOUT_S = 180.0
GRAB_LAUNCH_GRACE_S = 240.0
GRAB_412_COOL_S = FG.POOL_COOL_S
GRAB_429_BASE_S = 60.0
GRAB_429_CAP_S = 900.0
GRAB_MAX_TARGETS = 8


def is_managed_session_name(name: object) -> bool:
    """判断会话名是否带有 labmon 托管池前缀（labmon-pool-*）。"""
    return isinstance(name, str) and name.startswith(MANAGED_SESSION_PREFIX)


def is_pool_owned_session(session_name: object, grab: Mapping[str, Any] | None) -> bool:
    """判断会话是否归属本池纳管（带 labmon-pool-* 前缀或已经用户明确一键收编）；绝不误操作未纳管个人手工会话。"""
    if not isinstance(session_name, str) or not session_name.strip():
        return False
    sname = session_name.strip()
    if is_managed_session_name(sname):
        return True
    adopted = grab.get("adopted_sessions") if isinstance(grab, Mapping) else None
    return isinstance(adopted, Mapping) and sname in adopted


def colab_tier_key(target: Mapping[str, Any]) -> str:
    """生成 Colab 档位唯一键（accel + high_mem）。"""
    acc = str(target.get("accel") or "CPU")
    hm = bool(target.get("high_mem"))
    return f"{acc}:{'hm' if hm else 'std'}"


def normalize_colab_targets(
    raw_targets: object = None,
    *,
    fallback_gpu_order: Sequence[str] = (),
    fallback_high_mem: bool = False,
    strict: bool = True,
) -> list[dict[str, Any]]:
    """归一化 Colab 池多档位目标数组 targets=[{accel, high_mem}]（唯一实现，#1170）。"""
    items: list[tuple[str, bool]] = []
    if raw_targets is not None:
        if not isinstance(raw_targets, list):
            if strict:
                raise ColabPoolError(400, "targets 须为档位对象数组")
            return []
        for idx, entry in enumerate(raw_targets, 1):
            if isinstance(entry, str):
                raw_acc, hm = entry.strip(), bool(fallback_high_mem)
            elif isinstance(entry, Mapping):
                raw_acc = str(entry.get("accel") or "").strip()
                raw_hm = entry.get("high_mem", False)
                if strict and not isinstance(raw_hm, bool):
                    raise ColabPoolError(400, f"第 {idx} 档 high_mem 须为布尔值")
                hm = bool(raw_hm)
            else:
                if strict:
                    raise ColabPoolError(400, f"第 {idx} 档配置格式无效")
                continue
            canon = _ACCEL_CANON.get(raw_acc.lower())
            if not canon:
                if strict:
                    raise ColabPoolError(400, f"第 {idx} 档不支持的加速器：{raw_acc!r}（支持 {'/'.join(VALID_COLAB_ACCELS)}）")
                continue
            items.append((canon, hm))
    else:
        for g in fallback_gpu_order:
            canon = _ACCEL_CANON.get(str(g or "").strip().lower())
            if canon:
                items.append((canon, bool(fallback_high_mem)))

    out: list[dict[str, Any]] = []
    seen: set[tuple[str, bool]] = set()
    for acc, hm in items:
        key = (acc, hm)
        if key in seen:
            if strict:
                raise ColabPoolError(400, f"targets 不能包含重复档位：{acc}（high_mem={hm}）")
            continue
        seen.add(key)
        out.append({"accel": acc, "high_mem": hm})
    if len(out) > GRAB_MAX_TARGETS:
        if strict:
            raise ColabPoolError(400, f"targets 最多配置 {GRAB_MAX_TARGETS} 档")
        out = out[:GRAB_MAX_TARGETS]
    if strict and raw_targets is not None and not out:
        raise ColabPoolError(400, "请至少指定 1 个合法加速器档位")
    return out


GRAB_PROCESSED_OPS_LIMIT = 200
GRAB_STOP_RETRY_BASE_S = 30.0
GRAB_STOP_RETRY_CAP_S = 300.0
GRAB_STOP_ALERT_STREAK = 3
GRAB_LAUNCH_FAIL_TRIP = 3


def _blank_colab_grab() -> dict[str, Any]:
    return {
        "schema": FG.SCHEMA_VERSION,
        "rev": 0,
        "settings_rev": 0,
        "settings": dict(FG.DEFAULT_SETTINGS),
        "lease_owner": None,
        "lease_frozen": False,
        "control_gen": 0,
        "last_consumed_snapshot_seq": 0,
        "last_observed_at": 0.0,
        "last_sample_seq": 0,
        "last_sample_provider": None,
        "last_sample_boot": None,
        "consumed_samples": [],
        "next_check_at": None,
        "last_check": None,
        "tier_cool": {},
        "ineligible_tiers": {},
        "rate_limit_until": None,
        "rate_limit_streak": 0,
        "error_streak": 0,
        "targets": [],
        "warm_cards": {},
        "adopted_sessions": {},
        "recently_stopped": {},
        "processed_ops": {},
        "suppressed_jobs": {},
        "pending_outbox": [],
        "pending_cancels": [],
        "pending_cleanups": [],
        "tasks": [],
    }


def _norm_colab_grab(raw: object) -> dict[str, Any]:
    st = _blank_colab_grab()
    if not isinstance(raw, Mapping):
        return st
    st["rev"] = int(raw.get("rev") or 0)
    st["settings_rev"] = int(raw.get("settings_rev") or 0)
    raw_set = raw.get("settings")
    if isinstance(raw_set, Mapping):
        st["settings"] = {
            "min_min": int(raw_set.get("min_min") or FG.DEFAULT_SETTINGS["min_min"]),
            "max_min": int(raw_set.get("max_min") or FG.DEFAULT_SETTINGS["max_min"]),
            "default_wait_h": raw_set.get("default_wait_h", FG.DEFAULT_SETTINGS["default_wait_h"]),
        }
    st["lease_owner"] = raw.get("lease_owner")
    st["lease_frozen"] = bool(raw.get("lease_frozen"))
    st["control_gen"] = int(raw.get("control_gen") or 0)
    st["last_consumed_snapshot_seq"] = int(raw.get("last_consumed_snapshot_seq") or 0)
    st["last_observed_at"] = float(raw.get("last_observed_at") or 0.0)
    st["last_sample_seq"] = int(raw.get("last_sample_seq") or 0)
    st["last_sample_provider"] = str(raw.get("last_sample_provider") or "").strip() or None
    st["last_sample_boot"] = str(raw.get("last_sample_boot") or "").strip() or None
    cs = raw.get("consumed_samples")
    st["consumed_samples"] = [str(x).strip() for x in cs if str(x or "").strip()][-64:] if isinstance(cs, list) else []
    st["next_check_at"] = raw.get("next_check_at")
    st["last_check"] = dict(raw["last_check"]) if isinstance(raw.get("last_check"), Mapping) else None
    st["tier_cool"] = dict(raw.get("tier_cool") or {}) if isinstance(raw.get("tier_cool"), Mapping) else {}
    st["ineligible_tiers"] = dict(raw.get("ineligible_tiers") or {}) if isinstance(raw.get("ineligible_tiers"), Mapping) else {}
    st["rate_limit_until"] = raw.get("rate_limit_until")
    st["rate_limit_streak"] = int(raw.get("rate_limit_streak") or 0)
    st["error_streak"] = int(raw.get("error_streak") or 0)
    st["targets"] = normalize_colab_targets(raw.get("targets"), strict=False) if raw.get("targets") else []
    st["warm_cards"] = {
        str(k): dict(v) for k, v in (raw.get("warm_cards") or {}).items()
        if isinstance(v, Mapping) and str(k).strip()
    } if isinstance(raw.get("warm_cards"), Mapping) else {}
    st["adopted_sessions"] = {
        str(k): dict(v) for k, v in (raw.get("adopted_sessions") or {}).items()
        if isinstance(v, Mapping) and str(k).strip()
    } if isinstance(raw.get("adopted_sessions"), Mapping) else {}
    rs_norm: dict[str, Any] = {}
    if isinstance(raw.get("recently_stopped"), Mapping):
        for k, v in (raw.get("recently_stopped") or {}).items():
            ks = str(k).strip()
            if not ks:
                continue
            if isinstance(v, Mapping):
                nb = _norm_provider_baseline(v)
                mk = v.get("marked_at")
                if isinstance(mk, (int, float)) and not isinstance(mk, bool):
                    nb["marked_at"] = round(float(mk), 3)
                rs_norm[ks] = nb
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                rs_norm[ks] = _norm_provider_baseline(v)
    st["recently_stopped"] = rs_norm
    st["processed_ops"] = {
        str(k): dict(v) for k, v in (raw.get("processed_ops") or {}).items()
        if isinstance(v, Mapping) and str(k).strip()
    } if isinstance(raw.get("processed_ops"), Mapping) else {}
    st["suppressed_jobs"] = {
        str(k): int(v) for k, v in (raw.get("suppressed_jobs") or {}).items()
        if str(k).strip().isdigit() and isinstance(v, (int, float)) and not isinstance(v, bool)
    } if isinstance(raw.get("suppressed_jobs"), Mapping) else {}
    po = raw.get("pending_outbox")
    st["pending_outbox"] = [dict(x) for x in po if isinstance(x, Mapping)] if isinstance(po, list) else []
    pcn = raw.get("pending_cancels")
    st["pending_cancels"] = [str(x).strip() for x in pcn if str(x or "").strip()][-128:] if isinstance(pcn, list) else []
    pc = raw.get("pending_cleanups")
    st["pending_cleanups"] = [dict(x) for x in pc if isinstance(x, Mapping)] if isinstance(pc, list) else []
    tasks = raw.get("tasks")
    st["tasks"] = [dict(x) for x in tasks if isinstance(x, Mapping)] if isinstance(tasks, list) else []
    return st


def _queue_cancel_in_tx(grab: dict[str, Any], op_id: str | None) -> None:
    """在 SQLite 写事务内原子登记待作废指令 op_id，同步移除尚未刷出的 pending_outbox 条目（P0-R02/P2-R01）。"""
    oid = str(op_id or "").strip()
    if not oid:
        return
    po = grab.setdefault("pending_outbox", [])
    po[:] = [x for x in po if str(x.get("op_id") or "") != oid]
    pcn = grab.setdefault("pending_cancels", [])
    if oid not in pcn:
        pcn.append(oid)
        if len(pcn) > 128:
            del pcn[:-128]


def _queue_outbox_in_tx(
    grab: dict[str, Any],
    op: str,
    payload: Mapping[str, Any],
    op_id: str,
    now: float,
    *,
    cancel_op_id: str | None = None,
) -> None:
    """在 SQLite 写事务内原子登记待下发指令（绝不含明文令牌，配合 flush_pool_side_effects 消除丢单窗口，P1-04/P1-N08）。"""
    safe_pl = {str(k): v for k, v in payload.items() if str(k) not in ("agent_token", "token", "secret")}
    po = grab.setdefault("pending_outbox", [])
    if cancel_op_id:
        _queue_cancel_in_tx(grab, cancel_op_id)
    if any(str(x.get("op_id") or "") == str(op_id) for x in po):
        return
    rec: dict[str, Any] = {
        "op_id": str(op_id),
        "op": str(op),
        "payload": safe_pl,
        "control_gen": int(grab.get("control_gen") or 0),
        "created_at": round(now, 3),
    }
    if cancel_op_id:
        rec["cancel_op_id"] = str(cancel_op_id)
    po.append(rec)


def _queue_cleanup_in_tx(grab: dict[str, Any], host_id: str | None, instance_id: str | None, now: float) -> None:
    """在 SQLite 写事务内原子登记待收尾补偿记录，防止删卡后事务外收尾失败导致永久占槽（P1-06/P1-N04）。"""
    hid = str(host_id or "").strip()
    if not hid:
        return
    iid = str(instance_id or "").strip() or None
    pc = grab.setdefault("pending_cleanups", [])
    if any(str(x.get("host_id") or "") == hid and (x.get("instance_id") or None) == iid for x in pc):
        return
    pc.append({"host_id": hid, "instance_id": iid, "created_at": round(now, 3)})


def _record_processed_op(grab: dict[str, Any], op_id: str, op: str, summary: Mapping[str, Any], ts: int) -> None:
    """持久化记录已处理回执 op_id（上限 200 条），杜绝重放回执误触发状态迁移或释卡（P0-02）。"""
    if not op_id:
        return
    pops = grab.setdefault("processed_ops", {})
    pops[str(op_id)] = {"at": ts, "op": str(op), "result": dict(summary)}
    if len(pops) > GRAB_PROCESSED_OPS_LIMIT:
        ordered = sorted(pops.items(), key=lambda kv: int((kv[1] or {}).get("at") or 0))
        grab["processed_ops"] = dict(ordered[-GRAB_PROCESSED_OPS_LIMIT:])


def _refresh_unsubmitted_task_targets(grab: dict[str, Any], new_targets: list[dict[str, Any]], ts: int) -> int:
    """修改池 targets 时同步刷新所有未提交的 waiting/paused/tripped 抢卡任务，保留已提交任务原规格供对账（P2-04）。"""
    updated = 0
    for gt in grab.get("tasks") or []:
        if gt.get("status") not in ("waiting", "paused", "tripped"):
            continue
        att = gt.get("attempt") if isinstance(gt.get("attempt"), Mapping) else None
        if att and att.get("submit_sent") and not att.get("refused"):
            continue
        gt["targets"] = copy.deepcopy(new_targets)
        gt["updated_at"] = ts
        gt["rev"] = int(gt.get("rev") or 0) + 1
        updated += 1
    return updated


def _pool_effective_targets(pool_row: tuple[Any, ...], grab: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_t = grab.get("targets")
    if isinstance(raw_t, list) and raw_t:
        norm = normalize_colab_targets(raw_t, strict=False)
        if norm:
            return norm
    gpu_order = [str(x) for x in _json_loads_list(pool_row[4]) if isinstance(x, str)]
    high_mem = bool(pool_row[5])
    derived = normalize_colab_targets(None, fallback_gpu_order=gpu_order, fallback_high_mem=high_mem, strict=False)
    return derived or [{"accel": "T4", "high_mem": high_mem}]


def _session_matches_targets(card: Mapping[str, Any], targets: Sequence[Mapping[str, Any]]) -> bool:
    if not targets:
        return True
    acc = _ACCEL_CANON.get(str(card.get("accel") or "").strip().lower())
    hm = bool(card.get("high_mem"))
    for t in targets:
        if t.get("accel") == acc and (not bool(t.get("high_mem")) or hm):
            return True
    return False


def _sessions_snapshot_trustworthy(
    sessions_ok: bool,
    sessions: Sequence[Mapping[str, Any]],
    *,
    ambiguous: bool = False,
) -> tuple[bool, str | None]:
    """判断 sessions 快照是否完整可信（可用于解除 needs_reconcile 或判定会话消失，P0-03）。"""
    if not sessions_ok:
        return False, "sessions_query_failed"
    if ambiguous or any(
        isinstance(s, Mapping) and str(s.get("name") or "").strip() == "?"
        for s in sessions
    ):
        return False, "ambiguous_orphan_sessions"
    return True, None


def _trim_colab_grab_tasks(grab: dict[str, Any]) -> None:
    tasks = grab.get("tasks") or []
    active = [t for t in tasks if t.get("status") not in FG.TERMINAL_STATUSES]
    done = [t for t in tasks if t.get("status") in FG.TERMINAL_STATUSES]
    if len(done) > FG.MAX_HISTORY:
        done.sort(key=lambda x: x.get("done_at") or x.get("updated_at") or x.get("created_at") or 0)
        done = done[-FG.MAX_HISTORY:]
    grab["tasks"] = active + done


def _save_grab_in_tx(conn: sqlite3.Connection, pid: str, pstate: dict[str, Any], grab: dict[str, Any], now: float) -> None:
    grab["rev"] = int(grab.get("rev") or 0) + 1
    _trim_colab_grab_tasks(grab)
    pstate["grab"] = grab
    conn.execute(
        "UPDATE colab_pools SET provider_state = ?, updated_at = ? WHERE pool_id = ?",
        (_json_dumps(pstate), now, pid),
    )
    DB.colab_bump_gen(conn)


def _new_managed_session_name(owner: str) -> str:
    slug = re.sub(r"[^a-z0-9]", "", owner.lower())[:12] or "pool"
    return f"{MANAGED_SESSION_PREFIX}{slug}-{secrets.token_hex(3)}"


def _new_host_id_for_session(session_name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]", "-", session_name).strip("-")[:48]
    if not slug or not slug[0].isalnum():
        slug = "colab-" + secrets.token_hex(3)
    return slug


def _notify_colab_grab(owner: str, msg: str) -> None:
    try:
        from . import service as SV
        SV.notify([msg], to=[owner], cat="host_lease")
    except Exception:  # noqa: BLE001 — 通知失败绝不阻断状态机
        pass


def _launching_job_ids(grab: Mapping[str, Any]) -> set[int]:
    """返回当前所有处于 launching 启动中热卡预占的 job_id 集合。"""
    out: set[int] = set()
    for card in (grab.get("warm_cards") or {}).values():
        if isinstance(card, Mapping) and card.get("state") == "launching":
            pj = card.get("pending_job")
            if isinstance(pj, Mapping) and isinstance(pj.get("job_id"), int):
                out.add(int(pj["job_id"]))
            elif isinstance(card.get("job_id"), int):
                out.add(int(card["job_id"]))
    return out


def _launching_queue_counts(grab: Mapping[str, Any]) -> dict[int, int]:
    """统计每条队列当前处于 launching 预占状态的任务数（计入队列 par 上限）。"""
    out: dict[int, int] = {}
    for card in (grab.get("warm_cards") or {}).values():
        if isinstance(card, Mapping) and card.get("state") == "launching":
            pj = card.get("pending_job")
            if isinstance(pj, Mapping) and isinstance(pj.get("queue_id"), int):
                qid = int(pj["queue_id"])
                out[qid] = out.get(qid, 0) + 1
    return out


def _prefetch_board_deps_for_pool(pid: str, now: float) -> dict[tuple[str, str], Mapping[str, Any]]:
    """在开启 SQLite 写事务之前预取本池 queued 任务引用的外部跨机/跨池依赖，彻底杜绝写事务内调用 waits 产生锁序反转（P1-N07）。"""
    needed_projs: set[str] = set()
    pool_keys: set[tuple[str, str]] = set()
    with DB.colab_read_conn() as conn:
        if conn is None:
            return {}
        for proj, name in conn.execute("SELECT project, name FROM colab_jobs WHERE pool_id = ?", (pid,)).fetchall():
            pool_keys.add((str(proj), str(name)))
        qrows = conn.execute(
            "SELECT project, hints_json FROM colab_jobs WHERE pool_id = ? AND status = 'queued'",
            (pid,),
        ).fetchall()
    for proj, hj in qrows:
        p_s = str(proj)
        for dp, dn, _any_ok in WP.dep_keys(_json_loads_dict(hj), p_s):
            if (dp, dn) not in pool_keys:
                needed_projs.add(dp)
    if not needed_projs:
        return {}
    try:
        from . import waits as W
        from .state import snapshot as _board_snapshot
        return dict(W.board_deps_snapshot(_board_snapshot(), projects=needed_projs, t=now).get("jobs") or {})
    except Exception:  # noqa: BLE001 — 跨机快照读取异常时保守视为未满足
        return {}


def _pool_dep_status_maps_in_conn(
    conn: sqlite3.Connection,
    pid: str,
) -> tuple[dict[tuple[int, str], str], dict[tuple[str, str], str]]:
    """加载池内所有任务状态映射用于依赖判断（同队列优先；跨清单同名严格复用 waits_deps_overlay 的 updated_at/end_ts 最新裁决语义，P1-N07）。"""
    by_q: dict[tuple[int, str], str] = {}
    by_proj: dict[tuple[str, str], str] = {}
    rank_by_proj: dict[tuple[str, str], tuple[int, float, int]] = {}
    rows = conn.execute(
        "SELECT queue_id, project, name, status, updated_at, end_ts FROM colab_jobs WHERE pool_id = ?",
        (pid,),
    ).fetchall()
    for qid, proj, jname, st, upd_at, end_ts in rows:
        qi = int(qid)
        qs = (qi, str(jname))
        ps = (str(proj), str(jname))
        st_s = str(st)
        by_q[qs] = st_s
        upd = float(upd_at or 0.0)
        if st_s in ("running", "stopping"):
            cand_rank = (2, upd, -qi)
        elif st_s in ("queued", "verify"):
            cand_rank = (1, upd, -qi)
        else:
            t_end = float(end_ts) if end_ts is not None else upd
            cand_rank = (0, t_end, -qi)
        prev_r = rank_by_proj.get(ps)
        if prev_r is None or cand_rank > prev_r:
            rank_by_proj[ps] = cand_rank
            by_proj[ps] = st_s
    return by_q, by_proj


def _deps_satisfied_for_job(
    qid: int,
    proj: str,
    hints: Mapping[str, Any],
    by_q: Mapping[tuple[int, str], str],
    by_proj: Mapping[tuple[str, str], str],
    *,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> bool:
    """校验任务 hints 中的 after=/afterany= 前置依赖是否已全部满足（事务内纯查表，零锁序反转，P1-08/P1-N07）。"""
    deps = WP.dep_keys(dict(hints), proj)
    if not deps:
        return True
    for dp, dn, any_ok in deps:
        st = by_q.get((qid, dn)) if dp == proj else None
        if st is None:
            st = by_proj.get((dp, dn))
        if st is not None:
            if any_ok:
                if st not in ("done", "failed", "killed"):
                    return False
            elif st != "done":
                return False
            continue
        entry = (board_jobs or {}).get((dp, dn))
        est = str(entry.get("st") or "") if isinstance(entry, Mapping) else ""
        if any_ok:
            if est not in ("done", "failed"):
                return False
        elif est != "done":
            return False
    return True


def _queue_busy_counts_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    grab: Mapping[str, Any] | None = None,
    *,
    include_inflight_grabs: bool = True,
    exclude_task_id: str | None = None,
) -> dict[int, int]:
    """统一统计池内每条队列当前占用数：running/stopping + launching + 可选在途 submitting/running/needs_reconcile 抢卡（P1-08/P1-N07）。"""
    busy: dict[int, int] = {}
    for qid, cnt in conn.execute(
        "SELECT queue_id, COUNT(*) FROM colab_jobs WHERE pool_id = ? AND status IN ('running', 'stopping') GROUP BY queue_id",
        (pid,),
    ).fetchall():
        busy[int(qid)] = int(cnt)
    if grab is not None:
        for qid, cnt in _launching_queue_counts(grab).items():
            busy[qid] = busy.get(qid, 0) + cnt
        if include_inflight_grabs:
            inflight_jids: list[int] = []
            for gt in grab.get("tasks") or []:
                if not isinstance(gt, Mapping):
                    continue
                if exclude_task_id and str(gt.get("id") or "") == exclude_task_id:
                    continue
                if gt.get("status") in ("submitting", "running", "handoff", "needs_reconcile") and isinstance(gt.get("job_id"), int):
                    inflight_jids.append(int(gt["job_id"]))
            if inflight_jids:
                qs = ",".join("?" for _ in inflight_jids)
                for qid, cnt in conn.execute(
                    f"SELECT queue_id, COUNT(*) FROM colab_jobs WHERE pool_id = ? AND status = 'queued' AND job_id IN ({qs}) GROUP BY queue_id",
                    [pid, *inflight_jids],
                ).fetchall():
                    busy[int(qid)] = busy.get(int(qid), 0) + int(cnt)
    return busy


def _row_to_sched_job(r: tuple[Any, ...], pid: str) -> dict[str, Any]:
    sub = str(r[7] or "")
    return {
        "job_id": int(r[0]),
        "queue_id": int(r[1]),
        "project": str(r[2]),
        "jobs_name": str(r[3]),
        "job_name": str(r[4]),
        "line": str(r[5]),
        "cmd": str(r[6]),
        "submitted_by": sub or (colab_pool_owner(pid) or ""),
        "created_at": float(r[8] or 0),
        "pos": int(r[9] or 0),
        "est_min": float(r[10]) if r[10] is not None else None,
        "hints": _json_loads_dict(r[11]),
        "par": int(r[12] or 1),
    }


def _replaceable_grab_task_ids_for_job(
    pid: str,
    grab: Mapping[str, Any] | None,
    job_id: int,
    *,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
) -> set[str]:
    """返回指定 job 对应可由在线热卡原子撤销的未投递在途抢卡任务 ID 集合（供候选筛选与最终预约共用，P1-G）。"""
    if not isinstance(grab, Mapping):
        return set()
    from . import agent as AG
    prov_st = AG.provider_status(pid)
    prov_inflight = frozenset(str(x) for x in (prov_st.get("inflight_ops") or []) if x)
    out: set[str] = set()
    for gt in grab.get("tasks") or []:
        if not isinstance(gt, Mapping) or gt.get("job_id") != job_id:
            continue
        gt_id = str(gt.get("id") or "")
        if not gt_id or gt_id in exclude_task_ids:
            continue
        if str(gt.get("status") or "") not in ("submitting", "running"):
            continue
        att_old = gt.get("attempt") if isinstance(gt.get("attempt"), Mapping) else None
        old_oid = str(att_old.get("op_id") or "").strip() if att_old else ""
        was_deliv = bool(
            (att_old and (att_old.get("last_delivered_at") or att_old.get("first_delivered_at")))
            or (old_oid and old_oid in prov_inflight)
            or (old_oid and AG.provider_op_was_delivered(pid, old_oid))
        )
        if not was_deliv:
            out.add(gt_id)
    return out


def _job_schedulable_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    job_id: int,
    *,
    grab: Mapping[str, Any] | None = None,
    exclude_job_ids: set[int] | frozenset[int] = frozenset(),
    include_inflight_grabs: bool = True,
    exclude_task_id: str | None = None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    card: Mapping[str, Any] | None = None,
    check_cu_budget: bool = True,
    now: float | None = None,
) -> dict[str, Any] | None:
    """复核指定 queued 任务当前是否合法且可立即调度（成员、项目未归档、队列 par、硬件兼容、CU 余额预留与前置依赖，P1-08/P1-N07/#1171）。"""
    excl = set(exclude_job_ids)
    if grab is not None:
        excl |= _launching_job_ids(grab)
    if job_id in excl:
        return None
    row = conn.execute(
        "SELECT j.job_id, j.queue_id, j.project, q.jobs_name, j.name, j.line, j.cmd, j.submitted_by, "
        "j.created_at, j.pos, j.est_min, j.hints_json, q.par "
        "FROM colab_jobs j JOIN colab_queues q ON j.queue_id = q.queue_id "
        "WHERE j.job_id = ? AND j.pool_id = ? AND j.status = 'queued'",
        (job_id, pid),
    ).fetchone()
    if row is None:
        return None
    job = _row_to_sched_job(row, pid)
    if _is_project_archived(job["project"]):
        return None
    if job["submitted_by"] and not _is_member_in_conn(conn, pid, job["submitted_by"]):
        return None
    if not _job_matches_card(job, card):
        return None
    if check_cu_budget:
        def_tm, def_cu, _ = _pool_defaults_in_conn(conn, pid)
        _, max_cu = _effective_job_limits(job["hints"], default_timeout_min=def_tm, default_max_cu=def_cu)
        if max_cu is not None:
            excl_tids = set(exclude_task_ids)
            if exclude_task_id:
                excl_tids.add(exclude_task_id)
            if not include_inflight_grabs and grab is not None:
                excl_tids |= _replaceable_grab_task_ids_for_job(pid, grab, job_id, exclude_task_ids=excl_tids)
            ok_cu, _, _ = _reserve_cu_check_in_conn(
                conn, pid, max_cu, util.now() if now is None else float(now),
                grab=grab, exclude_task_ids=excl_tids,
            )
            if not ok_cu:
                return None
    q_busy = _queue_busy_counts_in_conn(
        conn, pid, grab,
        include_inflight_grabs=include_inflight_grabs,
        exclude_task_id=exclude_task_id,
    )
    if q_busy.get(job["queue_id"], 0) >= job["par"]:
        return None
    by_q, by_proj = _pool_dep_status_maps_in_conn(conn, pid)
    if not _deps_satisfied_for_job(job["queue_id"], job["project"], job["hints"], by_q, by_proj, board_jobs=board_jobs):
        return None
    return job


def _next_queued_job_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    *,
    grab: Mapping[str, Any] | None = None,
    exclude_job_ids: set[int] | frozenset[int] = frozenset(),
    include_inflight_grabs: bool = True,
    exclude_task_id: str | None = None,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    card: Mapping[str, Any] | None = None,
    check_cu_budget: bool = True,
    now: float | None = None,
) -> dict[str, Any] | None:
    """按队列顺序 pos 优先挑选池内下一条可调度 queued 任务（严格遵守 par、硬件匹配、CU 预留、在途抢卡与 after=/afterany= 依赖，P1-08/P1-N07/#1171）。"""
    excl = set(exclude_job_ids)
    if grab is not None:
        excl |= _launching_job_ids(grab)
    rows = conn.execute(
        "SELECT j.job_id, j.queue_id, j.project, q.jobs_name, j.name, j.line, j.cmd, j.submitted_by, "
        "j.created_at, j.pos, j.est_min, j.hints_json, q.par "
        "FROM colab_jobs j JOIN colab_queues q ON j.queue_id = q.queue_id "
        "WHERE j.pool_id = ? AND j.status = 'queued' "
        "ORDER BY j.queue_id ASC, j.pos ASC, j.job_id ASC",
        (pid,),
    ).fetchall()
    if not rows:
        return None
    q_busy = _queue_busy_counts_in_conn(
        conn, pid, grab,
        include_inflight_grabs=include_inflight_grabs,
        exclude_task_id=exclude_task_id,
    )
    by_q, by_proj = _pool_dep_status_maps_in_conn(conn, pid)
    eff_now = util.now() if now is None else float(now)
    # P2-02 / P2-04 / P1-G：单次候选筛选仅预取一次池余额、预留总量、可撤销抢卡自占预留与池默认配置，杜绝 N+1 与自占预算误拒
    excl_tids = {exclude_task_id} if exclude_task_id else frozenset()
    def_tm, def_cu, _ = _pool_defaults_in_conn(conn, pid)
    bal_cu = _pool_balance_cu_in_conn(conn, pid) if check_cu_budget else None
    res_cu = _reserved_cu_in_conn(conn, pid, eff_now, grab=grab, exclude_task_ids=excl_tids) if (check_cu_budget and bal_cu is not None) else 0.0
    self_grab_cu_by_jid: dict[int, float] = {}
    if check_cu_budget and bal_cu is not None and not include_inflight_grabs and isinstance(grab, Mapping):
        from . import agent as AG
        prov_inflight_s = frozenset(str(x) for x in (AG.provider_status(pid).get("inflight_ops") or []) if x)
        for gt in grab.get("tasks") or []:
            if not isinstance(gt, Mapping) or gt.get("job_id") is None:
                continue
            gt_id = str(gt.get("id") or "")
            if gt_id in excl_tids or str(gt.get("status") or "") not in ("submitting", "running"):
                continue
            att_g = gt.get("attempt") if isinstance(gt.get("attempt"), Mapping) else {}
            if att_g.get("refused"):
                continue
            oid_g = str(att_g.get("op_id") or "").strip()
            was_d = bool(
                att_g.get("last_delivered_at") or att_g.get("first_delivered_at")
                or (oid_g and oid_g in prov_inflight_s)
                or (oid_g and AG.provider_op_was_delivered(pid, oid_g))
            )
            if not was_d:
                rcu_g = att_g.get("reserved_cu")
                if isinstance(rcu_g, (int, float)) and not isinstance(rcu_g, bool) and math.isfinite(float(rcu_g)) and float(rcu_g) > 0.0:
                    gjid = int(gt["job_id"])
                    self_grab_cu_by_jid[gjid] = self_grab_cu_by_jid.get(gjid, 0.0) + float(rcu_g)

    per_queue_best: dict[int, tuple[float, int, dict[str, Any]]] = {}
    queue_earliest_created: dict[int, float] = {}
    for r in rows:
        qid = int(r[1])
        ct = float(r[8] or 0)
        if qid not in queue_earliest_created or ct < queue_earliest_created[qid]:
            queue_earliest_created[qid] = ct
        if qid in per_queue_best:
            continue
        jid = int(r[0])
        if jid in excl:
            continue
        job = _row_to_sched_job(r, pid)
        if q_busy.get(qid, 0) >= job["par"]:
            continue
        if _is_project_archived(job["project"]):
            continue
        if job["submitted_by"] and not _is_member_in_conn(conn, pid, job["submitted_by"]):
            continue
        if not _job_matches_card(job, card):
            continue
        if check_cu_budget:
            _, max_cu = _effective_job_limits(job["hints"], default_timeout_min=def_tm, default_max_cu=def_cu)
            if max_cu is not None:
                eff_res_cu = max(0.0, res_cu - self_grab_cu_by_jid.get(jid, 0.0))
                ok_cu, _, _ = _reserve_cu_check_in_conn(
                    conn, pid, max_cu, eff_now, balance_cu=bal_cu, reserved_cu=eff_res_cu,
                )
                if not ok_cu:
                    continue
        if not _deps_satisfied_for_job(qid, job["project"], job["hints"], by_q, by_proj, board_jobs=board_jobs):
            continue
        per_queue_best[qid] = (queue_earliest_created[qid], qid, job)

    if not per_queue_best:
        return None
    best = min(per_queue_best.values(), key=lambda x: (x[0], x[1]))
    return best[2]


def _occupied_pool_slots_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    grab: Mapping[str, Any],
    now: float,
    *,
    include_inflight_grabs: bool = True,
    exclude_host_id: str | None = None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
) -> int:
    """铁律 3 全池唯一并发槽位占用计算（活跃/释放中租约 + 未确认收尾尝试 + 无租约 releasing/launching 热卡 + 可选在途抢卡任务，P0-R03/P0-V04/P1-Q02）。"""
    lease_rows = conn.execute(
        "SELECT host_id FROM colab_leases WHERE pool_id = ? "
        "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))",
        (pid, now),
    ).fetchall()
    lease_hosts = {str(r[0]) for r in lease_rows if r[0]}
    att_n = conn.execute(
        "SELECT COUNT(*) FROM colab_attempts a "
        "WHERE a.pool_id = ? AND a.status IN ('running', 'stopping') "
        "AND NOT EXISTS (SELECT 1 FROM colab_leases l WHERE l.attempt_id = a.attempt_id AND l.state IN ('active', 'releasing'))",
        (pid,),
    ).fetchone()
    inflight_grab_n = (
        sum(
            1 for t in (grab.get("tasks") or [])
            if isinstance(t, Mapping)
            and t.get("status") in ("submitting", "running", "handoff", "needs_reconcile")
            and str(t.get("id") or "") not in exclude_task_ids
        )
        if include_inflight_grabs
        else 0
    )
    # 尚未收到两阶段 stop 确认消失的 releasing 热卡以及 launching 热卡必须持续占槽，杜绝旧卡未停先开新卡或预留第二张热卡（P0-R03/P1-Q02）
    extra_card_n = 0
    for c in (grab.get("warm_cards") or {}).values():
        if not isinstance(c, Mapping):
            continue
        if str(c.get("state") or "") not in ("releasing", "draining_release", "launching", "resetting", "start_pending", "reconcile_hold"):
            continue
        chid = str(c.get("host_id") or "").strip()
        if exclude_host_id and chid == exclude_host_id:
            continue
        if chid and chid in lease_hosts:
            continue
        extra_card_n += 1
    return len(lease_rows) + int(att_n[0] if att_n else 0) + inflight_grab_n + extra_card_n


def _enter_releasing_in_tx(
    pid: str,
    owner: str,
    sname: str,
    card: dict[str, Any],
    grab: dict[str, Any],
    now: float,
    *,
    reason: str,
    events: list[dict[str, Any]],
    release_base: Mapping[str, Any] | None = None,
) -> str:
    """将托管/已收编热卡原子置为 releasing 并在同事务登记唯一 stop 指令（记录供给侧同源 release_prov_base 并作废旧 stop_op_id，P0-Q03/P1-05/P1-2）。"""
    prev_stop_op = str(card.get("stop_op_id") or "").strip() or None
    stop_op = f"stop-{secrets.token_hex(6)}"
    rel_ts = round(float(now), 6)
    eff_rel_base = _merge_provider_baseline(
        card.get("release_prov_base"),
        release_base if release_base is not None else _provider_sample_baseline(pid, grab),
    )
    card["state"] = "releasing"
    card["release_reason"] = reason
    if not card.get("releasing_since"):
        card["releasing_since"] = rel_ts
    card["releasing_at"] = rel_ts
    if _has_provider_baseline(eff_rel_base):
        card["release_prov_base"] = eff_rel_base
    card["stop_op_id"] = stop_op
    card["stop_fail_count"] = int(card.get("stop_fail_count") or 0)
    card["next_stop_retry_at"] = round(now + 60.0, 3)
    card.pop("pending_job", None)
    card.pop("launch_deadline", None)
    card.pop("launch_op_id", None)
    card.pop("process_started", None)
    grab["control_gen"] = int(grab.get("control_gen") or 0) + 1
    _queue_outbox_in_tx(
        grab,
        "stop",
        {
            "pool_id": pid,
            "session_name": sname,
            "host_id": card.get("host_id"),
            "instance_id": card.get("instance_id"),
            "reason": reason,
            "managed": is_managed_session_name(sname),
            "adopted": bool(card.get("adopted")),
        },
        stop_op,
        now,
        cancel_op_id=prev_stop_op,
    )
    events.append({
        "kind": "grab",
        "host": str(card.get("host_id") or pid),
        "who": owner,
        "msg": f"Colab 池 {pid} 对托管会话 {sname} 发起自动停卡：{reason}",
    })
    return stop_op


def record_grab_op_delivered(
    pool_id: str,
    op_id: str,
    delivered_at: float,
    *,
    provider_boot_id: str | None = None,
    provider_sample_seq: int | None = None,
    provider_observed_at: float | None = None,
) -> None:
    """点 4（P0-V05 / P1-2）：将每次投递/重投 `new` 的投递记录与供给侧同源基线 (boot_id, sample_seq, observed_at) 持久化到 SQLite 业务尝试记录中，彻底消除跨机墙钟比较。"""
    if not LS.primary():
        return
    oid = str(op_id or "").strip()
    if not oid:
        return
    pid = canonical_pool_id(pool_id)
    deliv_ts = round(float(delivered_at), 6)
    with DB.colab_write_tx("持久化记录 Colab 池抢卡指令投递基线") as conn:
        row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            return
        pstate = _json_loads_dict(row[0])
        grab = _norm_colab_grab(pstate.get("grab"))
        deliv_base = _provider_sample_baseline(
            pid,
            grab,
            boot_id=provider_boot_id,
            sample_seq=provider_sample_seq,
            observed_at=provider_observed_at,
        )
        updated = False
        for gt in grab.get("tasks") or []:
            att = gt.get("attempt") if isinstance(gt, dict) and isinstance(gt.get("attempt"), dict) else None
            if att is not None and str(att.get("op_id") or "").strip() == oid:
                if att.get("first_delivered_at") is None:
                    att["first_delivered_at"] = deliv_ts
                    updated = True
                prev_last = float(att.get("last_delivered_at") or 0.0)
                if deliv_ts > prev_last:
                    att["last_delivered_at"] = deliv_ts
                    updated = True
                merged_b = _merge_provider_baseline(att.get("prov_base"), deliv_base)
                if _has_provider_baseline(merged_b) and merged_b != att.get("prov_base"):
                    att["prov_base"] = merged_b
                    updated = True
        if updated:
            pstate["grab"] = grab
            conn.execute(
                "UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?",
                (_json_dumps(pstate), pid),
            )


def record_stop_op_delivered(
    pool_id: str,
    op_id: str,
    *,
    provider_boot_id: str | None = None,
    provider_sample_seq: int | None = None,
    provider_observed_at: float | None = None,
) -> None:
    """持久化记录 `stop` 指令投递/重投时刻的供给侧同源基线，杜绝停卡前迟到空快照提前删除 releasing 热卡（P1-2）。"""
    if not LS.primary():
        return
    oid = str(op_id or "").strip()
    if not oid:
        return
    pid = canonical_pool_id(pool_id)
    with DB.colab_write_tx("持久化记录 Colab 池停卡指令投递基线") as conn:
        row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            return
        pstate = _json_loads_dict(row[0])
        grab = _norm_colab_grab(pstate.get("grab"))
        deliv_base = _provider_sample_baseline(
            pid,
            grab,
            boot_id=provider_boot_id,
            sample_seq=provider_sample_seq,
            observed_at=provider_observed_at,
        )
        updated = False
        for card in (grab.get("warm_cards") or {}).values():
            if not isinstance(card, dict) or card.get("state") != "releasing":
                continue
            if str(card.get("stop_op_id") or "").strip() != oid:
                continue
            if not card.get("stop_delivered"):
                card["stop_delivered"] = True
                updated = True
            merged_b = _merge_provider_baseline(card.get("release_prov_base"), deliv_base)
            if _has_provider_baseline(merged_b) and merged_b != card.get("release_prov_base"):
                card["release_prov_base"] = merged_b
                updated = True
        if updated:
            pstate["grab"] = grab
            conn.execute(
                "UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?",
                (_json_dumps(pstate), pid),
            )


def _reserve_warm_card_launch_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    card: dict[str, Any],
    job: dict[str, Any],
    grab: dict[str, Any],
    now: float,
    *,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """阶段 A：独占签发空转预留租约（全新 instance_id + 仅对未投递且可原子撤销的旧抢卡释放占槽 + 不污染正常完成任务，P0-V01/P0-V04/P1-N01/P2-N01）。"""
    from . import agent as AG
    sname = str(card["session_name"])
    hid = str(card.get("host_id") or _new_host_id_for_session(sname))
    # 清单 1（P0-V01）：每次热卡启动/复用任务无条件分配全新唯一 instance_id，彻底隔离前任 Agent 令牌、旧 sync 与旧保活回执
    iid = f"inst-{secrets.token_hex(6)}"
    aid = f"att-{uuid.uuid4().hex[:12]}"
    jid = int(job["job_id"])
    sub = str(job["submitted_by"] or colab_pool_owner(pid) or "")

    qchk = conn.execute("SELECT status FROM colab_jobs WHERE job_id = ? AND status = 'queued'", (jid,)).fetchone()
    if qchk is None:
        return {"bound": False}
    # 点 3（P2-N01）：排除已在 exclude_task_ids 中的当前完成任务，避免正常抢卡成功被误写 cancel_requested/absorbed_by_session
    replaced_tasks = [
        gt for gt in (grab.get("tasks") or [])
        if isinstance(gt, dict)
        and gt.get("job_id") == jid
        and gt.get("status") not in FG.TERMINAL_STATUSES
        and str(gt.get("id") or "") not in exclude_task_ids
    ]
    prov_st = AG.provider_status(pid)
    prov_inflight = frozenset(str(x) for x in (prov_st.get("inflight_ops") or []) if x)
    # 点 3（P0-V04）：仅允许对明确未投递、不在 inflight_ops 且可原子撤销的旧抢卡释放原占槽；已投递/在途抢卡必须继续计入并发容量
    unpolled_replaceable: set[str] = set()
    for gt in replaced_tasks:
        gt_id = str(gt.get("id") or "")
        st = gt.get("status")
        if st in ("waiting", "paused", "tripped"):
            continue
        if st in ("submitting", "running"):
            att_old = gt.get("attempt") if isinstance(gt.get("attempt"), Mapping) else None
            old_oid = str(att_old.get("op_id") or "").strip() if att_old else ""
            was_deliv = bool(
                (att_old and (att_old.get("last_delivered_at") or att_old.get("first_delivered_at")))
                or (old_oid and old_oid in prov_inflight)
                or (old_oid and AG.provider_op_was_delivered(pid, old_oid))
            )
            if not was_deliv and gt_id:
                unpolled_replaceable.add(gt_id)
    excl_tids = set(exclude_task_ids) | unpolled_replaceable
    try:
        _max_c, reuse_lid = _check_pool_capacity_in_tx(
            conn, pid, hid, now,
            allow_upgrade_idle_host=True,
            grab=grab,
            exclude_task_ids=excl_tids,
        )
    except ColabPoolError as exc:
        return {"bound": False, "capacity_full": True, "reason": exc.msg}

    if not _job_matches_card(job, card):
        return {"bound": False, "card_mismatch": True, "reason": "热卡硬件规格与任务提示不兼容"}

    def_tm, def_cu, idle_s = _pool_defaults_in_conn(conn, pid)
    eff_tm, max_cu_v = _effective_job_limits(job.get("hints"), default_timeout_min=def_tm, default_max_cu=def_cu)
    cu_ok, res_cu, cu_why = _reserve_cu_check_in_conn(
        conn, pid, max_cu_v, now, grab=grab, exclude_attempt_id=aid, exclude_task_ids=excl_tids,
    )
    if not cu_ok:
        return {"bound": False, "budget_blocked": True, "reason": cu_why}

    op_id = f"launch-{secrets.token_hex(6)}"
    raw_res_acc = str(card.get("accel") or "").strip()
    res_acc = _ACCEL_CANON.get(raw_res_acc.lower(), raw_res_acc) if raw_res_acc else ""
    cu_r, cu_src = _resolve_effective_cu_rate(res_acc or card.get("accel"))
    res_meta_d: dict[str, Any] = {
        "session_name": sname, "reserved_job_id": jid, "launch_op_id": op_id, "reserved": True,
        "cu_rate_source": cu_src,
    }
    if res_acc:
        res_meta_d["accel"] = res_acc
    if cu_r is not None:
        res_meta_d["cu_rate"] = cu_r
    if eff_tm is not None:
        res_meta_d["timeout_min"] = eff_tm
    if max_cu_v is not None:
        res_meta_d["max_cu"] = max_cu_v
    if res_cu > 0.0:
        res_meta_d["reserved_cu"] = res_cu
    res_meta = _json_dumps(res_meta_d)
    if reuse_lid is not None:
        lid = reuse_lid
        conn.execute(
            "UPDATE colab_leases SET project = ?, instance_id = ?, holder = ?, heartbeat_at = ?, meta_json = ? "
            "WHERE lease_id = ? AND state = 'active'",
            (job["project"], iid, sub, now, res_meta, lid),
        )
    else:
        lid = f"lease-{uuid.uuid4().hex[:12]}"
        conn.execute(
            "INSERT INTO colab_leases(lease_id, pool_id, project, job_id, attempt_id, host_id, instance_id, holder, state, acquired_at, heartbeat_at, meta_json) "
            "VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, 'active', ?, ?, ?)",
            (lid, pid, job["project"], hid, iid, sub, now, now, res_meta),
        )

    init_gen = 1
    card.update(
        host_id=hid,
        instance_id=iid,
        lease_id=lid,
        lease_gen=init_gen,
        state="launching",
        idle_since=None,
        job_id=jid,
        attempt_id=aid,
        project=job["project"],
        jobs_name=job["jobs_name"],
        job_name=job["job_name"],
        assigned_at=round(now, 3),
        launch_op_id=op_id,
        vm_launch_op_id=op_id,
        vm_init_attempt_id=aid,
        launch_deadline=round(now + GRAB_LAUNCH_GRACE_S, 3),
        process_started=False,
        warm_agent_ready=False,
        pending_job={
            "job_id": jid,
            "queue_id": int(job["queue_id"]),
            "project": job["project"],
            "jobs_name": job["jobs_name"],
            "job_name": job["job_name"],
            "line": job["line"],
            "cmd": job["cmd"],
            "submitted_by": sub,
            "attempt_id": aid,
            "lease_id": lid,
            "lease_gen": init_gen,
            "timeout_min": eff_tm,
            "max_cu": max_cu_v,
            "par": int(job.get("par") or 1),
        },
    )

    ts = round(now)
    for gt in replaced_tasks:
        gt_id = str(gt.get("id") or "")
        st = gt.get("status")
        if st in ("waiting", "paused", "tripped"):
            gt["status"] = "cancelled"
            gt["done_at"] = ts
            gt["updated_at"] = ts
            gt["rev"] = int(gt.get("rev") or 0) + 1
            gt["last_note"] = f"已收编改绑热卡 {sname}，自动取消抢卡意图"
        elif st in ("submitting", "running"):
            att_old = gt.get("attempt") if isinstance(gt.get("attempt"), dict) else None
            old_op_id = str(att_old.get("op_id") or "").strip() if att_old else ""
            if old_op_id:
                _queue_cancel_in_tx(grab, old_op_id)
            if gt_id in unpolled_replaceable:
                # 尚未投递且已原子作废：直接终态 cancelled 彻底释放原占槽，不再残留 submitting 重复占槽（P0-V04）
                gt["status"] = "cancelled"
                gt["done_at"] = ts
                gt["updated_at"] = ts
                gt["rev"] = int(gt.get("rev") or 0) + 1
                gt["absorbed_by_session"] = sname
                gt["last_note"] = f"任务已改绑热卡 {sname}，未领取旧 new 已原子撤销"
                if att_old is not None:
                    att_old["submit_sent"] = False
                    att_old["refused"] = True
                    att_old["cancel_requested"] = True
            else:
                # 已投递/在途：将 cancel_requested 绑定到当前具体尝试 attempt，等待迟到回执收敛（P1-N01）
                gt["cancel_requested"] = True
                gt["cancel_op_id"] = old_op_id or None
                gt["absorbed_by_session"] = sname
                gt["updated_at"] = ts
                gt["rev"] = int(gt.get("rev") or 0) + 1
                gt["last_note"] = f"任务已改绑热卡 {sname}，在途分配迟到成功将自动转交下一任务或安全释卡"
                if att_old is not None:
                    att_old["cancel_requested"] = True

    data_root = f"/tmp/labmon/{hid}/{iid}"
    jobs_name = str(job["jobs_name"] or "jobs.txt").strip().lstrip("/")
    is_cpu_job = int((job.get("hints") or {}).get("ngpu", 1) or 0) == 0 or str(card.get("accel") or "CPU").strip().upper() == "CPU"
    # P0-D / P2-B：冷启同样携带 lease_dir 与 require_drive_sync，与热复用共用统一目录与同步契约
    req_drive = _pool_requires_drive_sync_in_conn(conn, pid)
    grab["control_gen"] = int(grab.get("control_gen") or 0) + 1
    _queue_outbox_in_tx(
        grab,
        "launch_worker",
        {
            "pool_id": pid,
            "session_name": sname,
            "host_id": hid,
            "instance_id": iid,
            "lease_id": lid,
            "lease_gen": init_gen,
            "lease_dir": f"/tmp/labmon/leases/{aid}",
            "require_drive_sync": req_drive,
            "project": job["project"],
            "jobs_name": job["jobs_name"],
            "job_name": job["job_name"],
            "job_id": jid,
            "attempt_id": aid,
            "cmd": job["cmd"],
            "line": job["line"],
            "par": int(job.get("par") or 1),
            "accel": str(card.get("accel") or "CPU"),
            "high_mem": bool(card.get("high_mem")),
            "idle_release_s": int(idle_s),
            "submitted_by": sub,
            "adopted": bool(card.get("adopted")),
            "data_root": data_root,
            "worker_home": f"{data_root}/labmon",
            "local_dir": f"{data_root}/local",
            # P2-B：统一冷启首单与热复用单的租约目录布局（/tmp/labmon/leases/<attempt_id>/{work,out,ckpt}），复位清理目录与实际工作目录严格一致
            "root": f"/tmp/labmon/leases/{aid}/work",
            "work_dir": f"/tmp/labmon/leases/{aid}/work",
            "out_dir": f"/tmp/labmon/leases/{aid}/out",
            "ckpt_dir": f"/tmp/labmon/leases/{aid}/ckpt",
            "jobs_file": f"/tmp/labmon/leases/{aid}/work/{jobs_name}",
            "is_cpu_only": is_cpu_job,
            **({"timeout_min": eff_tm, "task_deadline_s": round(float(eff_tm) * 60.0 + 30.0, 1)} if eff_tm is not None else {}),
            **({"max_cu": max_cu_v} if max_cu_v is not None else {}),
        },
        op_id,
        now,
    )
    return {
        "bound": True,
        "launching": True,
        "session_name": sname,
        "host_id": hid,
        "instance_id": iid,
        "attempt_id": aid,
        "lease_id": lid,
        "launch_op_id": op_id,
    }


def _resolve_board_url_for_ephemeral() -> str:
    """解析看板对 Colab 远端 Agent 可达的入口地址（优先 ephemeral_urls，其次 public_url）。"""
    try:
        from . import config as C
        srv = C.server()
        ep_urls = srv.get("ephemeral_urls") or []
        if ep_urls:
            return str(ep_urls[0]).rstrip("/")
        pub = srv.get("public_url")
        if pub:
            return str(pub).rstrip("/")
    except Exception:  # noqa: BLE001 — 未配置 [server] 时由 Provider 守护使用当前活跃看板地址兜底
        pass
    return ""


def _rollback_launch_reservation(
    pid: str,
    sname: str,
    hid: str,
    iid: str,
    now: float,
    *,
    reason: str,
    launch_op_id: str | None = None,
) -> None:
    """当 ephemeral.register_agent 失败时回滚预留租约：保留原 idle_since 绝不续命，连续 3 次失败即转 releasing 停卡并告警（P1-N05）。"""
    events: list[dict[str, Any]] = []
    notify_msg: tuple[str, str] | None = None
    with DB.colab_write_tx("回滚失败的 Colab 热卡启动预留") as conn:
        conn.execute(
            "UPDATE colab_leases SET state = 'released', released_at = COALESCE(released_at, ?) "
            "WHERE pool_id = ? AND host_id = ? AND job_id IS NULL AND state = 'active'",
            (now, pid, hid),
        )
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is not None:
            owner = str(row[1])
            pstate = _json_loads_dict(row[9])
            grab = _norm_colab_grab(pstate.get("grab"))
            card = (grab.get("warm_cards") or {}).get(sname)
            if isinstance(card, dict) and card.get("state") == "launching" and (
                not launch_op_id or str(card.get("launch_op_id") or "") == str(launch_op_id)
            ):
                fails = int(card.get("launch_fail_count") or 0) + 1
                card["launch_fail_count"] = fails
                card["last_launch_error"] = reason
                card["job_id"] = None
                card["attempt_id"] = None
                card.pop("pending_job", None)
                card.pop("launch_op_id", None)
                card.pop("launch_deadline", None)
                card.pop("process_started", None)
                if fails >= GRAB_LAUNCH_FAIL_TRIP:
                    _enter_releasing_in_tx(
                        pid, owner, sname, card, grab, now,
                        reason=f"注册临时 Agent 连续失败 {fails} 次（{reason}），自动熔断停卡止损",
                        events=events,
                    )
                    notify_msg = (owner, f"Colab 池 {pid} 热卡 {sname} 注册临时 Agent 连续失败 {fails} 次，已自动停卡止损：{reason}")
                else:
                    card["state"] = "warm_idle"
                    # 保留原有首次空闲/创建时间，绝不重置 idle_since 导致失败热卡永远躲过空闲释放（P1-N05）
                    card["idle_since"] = float(card.get("first_idle_at") or card.get("created_at") or now)
                    events.append({
                        "kind": "grab",
                        "host": hid or pid,
                        "who": owner,
                        "msg": f"Colab 池 {pid} 热卡 {sname} 注册临时 Agent 失败（第 {fails} 次）已回滚预留：{reason}",
                    })
                _save_grab_in_tx(conn, pid, pstate, grab, now)
        else:
            DB.colab_bump_gen(conn)
    flush_pool_side_effects(pid, t=now)
    if events:
        log_events(events, now)
    if notify_msg is not None:
        _notify_colab_grab(notify_msg[0], notify_msg[1])


def _has_active_lease_switch_work(grab: Mapping[str, Any]) -> bool:
    """判断池内是否存在需在切主时冻结的在途意图、launching/start_pending 预约卡或未刷出的开卡/启动指令（P1-R04 / P1-C）。"""
    for t in grab.get("tasks") or []:
        if isinstance(t, Mapping) and str(t.get("status") or "") not in FG.TERMINAL_STATUSES:
            return True
    for c in (grab.get("warm_cards") or {}).values():
        if isinstance(c, Mapping) and str(c.get("state") or "") in ("launching", "start_pending"):
            return True
    for item in grab.get("pending_outbox") or []:
        if isinstance(item, Mapping) and str(item.get("op") or "") in ("new", "launch_worker"):
            return True
    return False


def _ensure_lease_owner_checked_in_tx(
    grab: dict[str, Any],
    owner_node: str,
    now: float,
    *,
    pid: str,
    owner: str,
    events: list[dict[str, Any]] | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """统一幂等切主检测（在所有主节点业务入口最前端调用，覆盖在途抢卡、仅剩 launching 卡与未清 pending_outbox，P1-R04）。"""
    prev_owner = grab.get("lease_owner")
    had_work = _has_active_lease_switch_work(grab)
    sw, affected = FG.apply_lease_owner_guard(
        grab, owner_node, now, on_reset_waiting=lambda x: x.__setitem__("matched_target", None),
    )
    if not sw and prev_owner and str(prev_owner) != str(owner_node) and had_work:
        sw = True
    if sw:
        grab["lease_owner"] = owner_node
        grab["lease_frozen"] = True
        if events is not None:
            events.append({
                "kind": "grab", "host": pid, "who": owner,
                "msg": f"检测到主备切换，已整池冻结 Colab 池 {pid} 自动抢卡与在途启动（含 {len(affected)} 项在途/守候任务）",
            })
    elif not prev_owner:
        grab["lease_owner"] = owner_node
    return sw, affected


def is_pool_lease_frozen(pool_id: str, *, t: float | None = None) -> bool:
    """检查指定 Colab 池是否因主备切换处于整池冻结态；若检测到新主尚未落库冻结则立即原子冻结（P1-N06/P1-R04）。"""
    pid = canonical_pool_id(pool_id)
    with DB.colab_read_conn() as conn:
        if conn is None:
            return False
        row = conn.execute("SELECT owner, provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
    if row is None:
        return False
    grab0 = _norm_colab_grab(_json_loads_dict(row[1]).get("grab"))
    if grab0.get("lease_frozen"):
        return True
    cur_node = LS.ident()
    prev_owner = grab0.get("lease_owner")
    if prev_owner and str(prev_owner) != str(cur_node) and LS.primary():
        now = util.now() if t is None else float(t)
        events: list[dict[str, Any]] = []
        frozen_now = False
        with DB.colab_write_tx("检测主备切换并冻结 Colab 池") as conn:
            r2 = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if r2 is not None:
                ps2 = _json_loads_dict(r2[9])
                g2 = _norm_colab_grab(ps2.get("grab"))
                sw, _ = _ensure_lease_owner_checked_in_tx(g2, cur_node, now, pid=pid, owner=str(r2[1]), events=events)
                if sw or g2.get("lease_owner") != ps2.get("grab", {}).get("lease_owner"):
                    _save_grab_in_tx(conn, pid, ps2, g2, now)
                frozen_now = bool(g2.get("lease_frozen"))
        if events:
            log_events(events, now)
        return frozen_now
    return False


def flush_pool_side_effects(pool_id: str, *, t: float | None = None) -> dict[str, int]:
    """幂等冲刷同事务持久化的 pending_cancels、pending_outbox 与 pending_cleanups（先作废旧指令再入新指令；清理异常不误吞，P0-R02/P1-R08/P2-R01）。"""
    if not LS.primary():
        return {"cancelled": 0, "enqueued": 0, "cleaned": 0}
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else float(t)
    with DB.colab_read_conn() as conn:
        if conn is None:
            return {"cancelled": 0, "enqueued": 0, "cleaned": 0}
        row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
    if row is None:
        return {"cancelled": 0, "enqueued": 0, "cleaned": 0}
    grab0 = _norm_colab_grab(_json_loads_dict(row[0]).get("grab"))
    pcn_items = list(grab0.get("pending_cancels") or [])
    po_items = list(grab0.get("pending_outbox") or [])
    pc_items = list(grab0.get("pending_cleanups") or [])
    if not pcn_items and not po_items and not pc_items:
        return {"cancelled": 0, "enqueued": 0, "cleaned": 0}

    from . import agent as AG
    from . import ephemeral as EP

    done_cancels: set[str] = set()
    for cid in pcn_items:
        c_s = str(cid or "").strip()
        if not c_s:
            done_cancels.add(c_s)
            continue
        try:
            AG.provider_cancel_op(pid, c_s)
            done_cancels.add(c_s)
        except Exception:  # noqa: BLE001 — 作废写盘失败保留重试
            continue

    # 铁律 4（P1-Q03）：严格按 control_gen ASC 顺序冲刷 pending_outbox；任一低代次失败立即 break，杜绝高代次越序投递
    ordered_po = sorted(
        po_items,
        key=lambda x: (int(x.get("control_gen") or 0), float(x.get("created_at") or 0.0), str(x.get("op_id") or "")),
    )
    done_oids: set[str] = set()
    for item in ordered_po:
        oid = str(item.get("op_id") or "").strip()
        op_name = str(item.get("op") or "").strip()
        if not oid or not op_name:
            done_oids.add(oid)
            continue
        cancel_old = str(item.get("cancel_op_id") or "").strip()
        try:
            if cancel_old:
                AG.provider_cancel_op(pid, cancel_old)
            AG.provider_enqueue(
                pid,
                op_name,
                item.get("payload") if isinstance(item.get("payload"), Mapping) else {},
                op_id=oid,
                control_gen=item.get("control_gen"),
                t=now,
            )
            done_oids.add(oid)
        except Exception:  # noqa: BLE001 — 低代次持久化失败立即停止冲刷更高代次，下轮按序补刷
            break

    done_clean_keys: set[tuple[str, str | None]] = set()
    for rec in pc_items:
        hid = str(rec.get("host_id") or "").strip()
        iid = str(rec.get("instance_id") or "").strip() or None
        if not hid:
            done_clean_keys.add((hid, iid))
            continue
        try:
            if iid:
                try:
                    # 铁律 2（P1-Q07）：strict_read=True 区分「文件已不存在」与「读取/写入 IO 失败」，绝不吞读错误清补偿
                    EP.confirm_managed_release(hid, iid, force_undrained=True, strict_read=True, t=now)
                except EP.EphemeralError as ee:
                    if ee.code != 404:
                        raise
            confirm_instance_stopped(hid, iid, strict_read=True, t=now)
            AG.revoke_token(hid, instance_id=iid)
            done_clean_keys.add((hid, iid))
        except Exception:  # noqa: BLE001 — 收尾失败保留在 pending_cleanups，下轮重试杜绝永久占槽
            continue

    if done_cancels or done_oids or done_clean_keys:
        with DB.colab_write_tx("清理已完成的 Colab 池事务发件箱与补偿项") as conn:
            r2 = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
            if r2 is not None:
                ps2 = _json_loads_dict(r2[0])
                g2 = _norm_colab_grab(ps2.get("grab"))
                g2["pending_cancels"] = [
                    x for x in (g2.get("pending_cancels") or [])
                    if str(x or "").strip() not in done_cancels
                ]
                g2["pending_outbox"] = [
                    x for x in (g2.get("pending_outbox") or [])
                    if str(x.get("op_id") or "") not in done_oids
                ]
                g2["pending_cleanups"] = [
                    x for x in (g2.get("pending_cleanups") or [])
                    if (str(x.get("host_id") or "").strip(), str(x.get("instance_id") or "").strip() or None) not in done_clean_keys
                ]
                ps2["grab"] = g2
                conn.execute(
                    "UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?",
                    (_json_dumps(ps2), pid),
                )
    return {"cancelled": len(done_cancels), "enqueued": len(done_oids), "cleaned": len(done_clean_keys)}


def materialize_provider_command(
    pool_id: str,
    cmd: Mapping[str, Any],
    *,
    t: float | None = None,
) -> dict[str, Any] | None:
    """仅在 provider_poll 构建内存响应瞬间物化与终检：
    - new / launch_worker：切主冻结拦截；new 核对仍处于 submitting；launch_worker 传 expected_launch_op_id 按需签发短寿命 agent_token 永不落盘；
    - stop（铁律 4 / P1-Q08 / P2-Q03）：投递前核对对应热卡仍处于 releasing 且 stop_op_id == cmd["op_id"]，过时/残留 stop 一律自动作废跳过。"""
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else float(t)
    op = str(cmd.get("op") or "").strip()
    out = dict(cmd)
    payload = dict(cmd.get("payload") or {}) if isinstance(cmd.get("payload"), Mapping) else {}
    out["payload"] = payload

    if op not in ("new", "launch_worker", "stop"):
        return out
    if op in ("new", "launch_worker") and is_pool_lease_frozen(pid, t=now):
        return None
    with DB.colab_read_conn() as conn:
        row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone() if conn is not None else None
    if row is None:
        return None
    grab = _norm_colab_grab(_json_loads_dict(row[0]).get("grab"))
    oid = str(cmd.get("op_id") or "").strip()
    if op == "stop":
        sname = str(payload.get("session_name") or "").strip()
        if not sname:
            return out
        # 仅当目标热卡仍处于 releasing 且当前 stop_op_id 精确匹配时才放行投递；若热卡已删或已换新 stop_op_id 则作废过时指令（P1-Q08/P2-Q03）
        card = (grab.get("warm_cards") or {}).get(sname)
        if not isinstance(card, Mapping) or card.get("state") != "releasing":
            return None
        cur_stop_op = str(card.get("stop_op_id") or "").strip()
        if cur_stop_op and oid and cur_stop_op != oid:
            return None
        return out
    if grab.get("lease_frozen"):
        return None
    if op == "new":
        # 双重保险：若对应抢卡任务已复位 waiting/cancelled/done、当前尝试已被取消、该 op_id 已作废，
        # 或对应的 job_id 已被在线热卡接手不再处于 queued，绝不再下发旧 new（P0-R02/P0-V04/P1-N01/P1-G）
        if oid in set(grab.get("pending_cancels") or []):
            return None
        active_match = False
        matched_jid: int | None = None
        for tk in grab.get("tasks") or []:
            if not (isinstance(tk, Mapping) and str(tk.get("status") or "") == "submitting"):
                continue
            att_m = tk.get("attempt") if isinstance(tk.get("attempt"), Mapping) else None
            if att_m is None or str(att_m.get("op_id") or "") != oid:
                continue
            att_cancelled = bool(att_m.get("cancel_requested")) or (
                bool(tk.get("cancel_requested"))
                and (not tk.get("cancel_op_id") or str(tk.get("cancel_op_id") or "") == oid)
            )
            if not att_cancelled:
                active_match = True
                if isinstance(tk.get("job_id"), int):
                    matched_jid = int(tk["job_id"])
                break
        if not active_match:
            return None
        if matched_jid is not None:
            with DB.colab_read_conn() as jconn:
                jr = jconn.execute("SELECT status FROM colab_jobs WHERE job_id = ?", (matched_jid,)).fetchone() if jconn is not None else None
            if jr is None or str(jr[0]) != "queued":
                return None
        return out

    # op == "launch_worker"：仅在对应热卡仍处于 launching 且 op_id 精确匹配时才在内存签发临时 agent_token 并绑定 expected_launch_op_id（铁律 2 / P0-Q04）
    sname = str(payload.get("session_name") or "").strip()
    hid = str(payload.get("host_id") or "").strip()
    iid = str(payload.get("instance_id") or "").strip()
    card = (grab.get("warm_cards") or {}).get(sname)
    if not (isinstance(card, Mapping) and card.get("state") == "launching" and str(card.get("launch_op_id") or "") == oid):
        return None
    if iid and str(card.get("instance_id") or "") != iid:
        return None

    from . import ephemeral as EP
    proj = str(payload.get("project") or "")
    sub = str(payload.get("submitted_by") or colab_pool_owner(pid) or "")
    accel = str(payload.get("accel") or "CPU")
    pl_data_root = str(payload.get("data_root") or (f"/tmp/labmon/{hid}/{iid}" if iid else f"/tmp/labmon/{hid}"))
    pl_worker_home = str(payload.get("worker_home") or f"{pl_data_root}/labmon")
    pl_local_dir = str(payload.get("local_dir") or f"{pl_data_root}/local")
    try:
        reg_resp, _ = EP.register_agent(
            {
                "project": proj,
                "host_id": hid,
                "instance_id": iid,
                "label": f"{sname} ({accel})",
                "accel": accel,
                "colab_pool": pid,
                "materialized_job": str(payload.get("job_name") or ""),
                "expected_launch_op_id": oid,
                "data_root": pl_data_root,
                "worker_home": pl_worker_home,
                "local_dir": pl_local_dir,
            },
            who=sub,
            who_role="admin",
            t=now,
        )
    except Exception as exc:  # noqa: BLE001 — 注册失败立刻回滚并计入熔断
        _rollback_launch_reservation(pid, sname, hid, iid, now, reason=str(exc), launch_op_id=oid)
        return None

    data_root = str(reg_resp.get("data_root") or pl_data_root)
    jobs_name = str(payload.get("jobs_name") or "jobs.txt").strip().lstrip("/")
    payload["agent_token"] = str(reg_resp.get("agent_token") or "")
    payload["board_url"] = _resolve_board_url_for_ephemeral()
    payload["data_root"] = data_root
    payload["worker_home"] = str(reg_resp.get("worker_home") or pl_worker_home)
    payload["local_dir"] = str(reg_resp.get("local_dir") or pl_local_dir)
    lease_dir = str(payload.get("lease_dir") or "").strip()
    work_root = f"{lease_dir}/work" if lease_dir else f"{data_root}/work"
    payload["root"] = work_root
    payload["work_dir"] = work_root
    payload["jobs_file"] = f"{work_root}/{jobs_name}"
    return out


def _commit_launching_card_running_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    owner: str,
    sname: str,
    card: dict[str, Any],
    grab: dict[str, Any],
    op_id: str,
    now: float,
) -> dict[str, Any]:
    """阶段 B 单事务原子提交：按精确 job_id + launch_op_id + instance_id 校验并同事务提交 job=running、attempt、lease、card=busy 与 processed_ops（P0-01/P1-N01/P1-N02）。"""
    ts = round(now)
    hid = str(card.get("host_id") or "")
    iid = str(card.get("instance_id") or "") or None
    pj = card.get("pending_job") if isinstance(card.get("pending_job"), Mapping) else None
    if not isinstance(pj, Mapping) or not isinstance(pj.get("job_id"), int):
        return {"launched": False, "aborted": True, "reason": "缺少启动预留任务信息", "session_name": sname}

    jid = int(pj["job_id"])
    aid = str(pj.get("attempt_id") or f"att-{uuid.uuid4().hex[:12]}")
    sub = str(pj.get("submitted_by") or owner)
    proj = str(pj.get("project") or "")
    jobs_name = str(pj.get("jobs_name") or "")
    job_name = str(pj.get("job_name") or "")

    # 幂等恢复：若前一次已创建同 attempt_id（如崩溃重放），直接修复 card=busy 绝不误走失败回滚（P1-N01）
    existing_att = conn.execute(
        "SELECT attempt_id, job_id, status FROM colab_attempts WHERE attempt_id = ?",
        (aid,),
    ).fetchone()
    if existing_att is not None:
        lrow = conn.execute("SELECT lease_id FROM colab_leases WHERE attempt_id = ? LIMIT 1", (aid,)).fetchone()
        card["state"] = "busy"
        card["attempt_id"] = aid
        # 点 1（P0-V02）：进入 busy 时保留完整三元组 (instance_id, launch_op_id, attempt_id) 供保活强绑定校验
        card["launch_op_id"] = op_id
        card.pop("pending_job", None)
        card.pop("launch_deadline", None)
        card.pop("process_started", None)
        out_idem = {
            "launched": True, "session_name": sname, "host_id": hid, "instance_id": iid,
            "attempt_id": aid, "lease_id": str(lrow[0]) if lrow else None, "job_id": jid,
            "job_name": job_name, "idempotent_recovered": True,
        }
        _record_processed_op(grab, op_id, "launch_worker", out_idem, ts)
        return out_idem

    # 严格按精确 job_id 校验（绝不按 (project, jobs_name, job_name) 重查防同名删建错绑，P1-N02）
    jrow = conn.execute(
        "SELECT job_id, submitted_by, status, hints_json FROM colab_jobs WHERE job_id = ? AND pool_id = ?",
        (jid, pid),
    ).fetchone()
    j_hints = _json_loads_dict(jrow[3]) if jrow is not None else {}
    def_tm, def_cu, _ = _pool_defaults_in_conn(conn, pid)
    eff_tm, max_cu_v = _effective_job_limits(j_hints, default_timeout_min=def_tm, default_max_cu=def_cu)
    if pj.get("timeout_min") is not None:
        eff_tm = float(pj["timeout_min"])
    if pj.get("max_cu") is not None:
        max_cu_v = float(pj["max_cu"])
    abort_why: str | None = None
    if jrow is None:
        abort_why = f"预留任务 job_id={jid} 已不存在"
    elif str(jrow[2]) != "queued":
        abort_why = f"预留任务 job_id={jid} 当前状态为 {jrow[2]}，不能启动"
    elif _is_project_archived(proj):
        abort_why = f"项目 {proj} 已归档"
    elif sub and not _is_member_in_conn(conn, pid, sub):
        abort_why = f"提交者 {sub} 已不在池 {pid} 中"

    reuse_lid: str | None = None
    if abort_why is None:
        try:
            _max_c, reuse_lid = _check_pool_capacity_in_tx(
                conn, pid, hid, now,
                allow_upgrade_idle_host=True,
                expected_launch_op_id=op_id,
            )
        except ColabPoolError as exc:
            abort_why = exc.msg

    if abort_why is not None:
        conn.execute(
            "UPDATE colab_leases SET state = 'released', released_at = COALESCE(released_at, ?) "
            "WHERE pool_id = ? AND host_id = ? AND job_id IS NULL AND state = 'active'",
            (now, pid, hid),
        )
        card["state"] = "warm_idle"
        card["idle_since"] = float(card.get("first_idle_at") or card.get("created_at") or now)
        card["job_id"] = None
        card["attempt_id"] = None
        card.pop("pending_job", None)
        card.pop("launch_deadline", None)
        card.pop("launch_op_id", None)
        card.pop("process_started", None)
        out_ab = {"launched": False, "aborted": True, "reason": abort_why, "session_name": sname, "host_id": hid, "instance_id": iid}
        _record_processed_op(grab, op_id, "launch_worker", out_ab, ts)
        return out_ab

    cur = conn.execute(
        "UPDATE colab_jobs SET status = 'running', requeue_on_stop = 0, current_attempt_id = ?, "
        "last_host = ?, rc = NULL, start_ts = ?, end_ts = NULL, "
        "log_tail = NULL, last_line = NULL, log_mtime = NULL, artifact_dir = NULL, updated_at = ? "
        "WHERE job_id = ? AND status = 'queued'",
        (aid, hid, now, now, jid),
    )
    if cur.rowcount != 1:
        return {"launched": False, "aborted": True, "reason": "任务状态已变更", "session_name": sname}

    raw_card_acc = str(card.get("accel") or "").strip()
    card_acc = _ACCEL_CANON.get(raw_card_acc.lower(), raw_card_acc) if raw_card_acc else ""
    cu_r, cu_src = _resolve_effective_cu_rate(card_acc or card.get("accel"))
    att_meta_d: dict[str, Any] = {
        "session_name": sname,
        "launch_op_id": op_id,
        "lease_gen": int(pj.get("lease_gen") or card.get("lease_gen") or 1),
        "work_dir": f"/tmp/labmon/{hid}/{iid}/work" if iid else f"/tmp/labmon/{hid}/work",
        "cu_rate_source": cu_src,
    }
    if card_acc:
        att_meta_d["accel"] = card_acc
    if cu_r is not None:
        att_meta_d["cu_rate"] = cu_r
    if eff_tm is not None:
        att_meta_d["timeout_min"] = eff_tm
    if max_cu_v is not None:
        att_meta_d["max_cu"] = max_cu_v
        att_meta_d["reserved_cu"] = round(max_cu_v, 4)
    active_meta = _json_dumps(att_meta_d)
    conn.execute(
        "INSERT INTO colab_attempts(attempt_id, job_id, pool_id, project, jobs_name, job_name, "
        "host_id, instance_id, submitted_by, status, start_ts, meta_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)",
        (aid, jid, pid, proj, jobs_name, job_name, hid, iid, sub, now, active_meta),
    )
    if reuse_lid is not None:
        lid = reuse_lid
        conn.execute(
            "UPDATE colab_leases SET project = ?, job_id = ?, attempt_id = ?, instance_id = COALESCE(?, instance_id), "
            "holder = ?, heartbeat_at = ?, meta_json = ? WHERE lease_id = ? AND state = 'active'",
            (proj, jid, aid, iid, sub, now, active_meta, lid),
        )
    else:
        lid = f"lease-{uuid.uuid4().hex[:12]}"
        conn.execute(
            "INSERT INTO colab_leases(lease_id, pool_id, project, job_id, attempt_id, host_id, "
            "instance_id, holder, state, acquired_at, heartbeat_at, meta_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)",
            (lid, pid, proj, jid, aid, hid, iid, sub, now, now, active_meta),
        )

    card["state"] = "busy"
    card["attempt_id"] = aid
    card["lease_id"] = lid
    card["agent_launched"] = True
    card["warm_agent_ready"] = True
    card["vm_launch_op_id"] = str(card.get("vm_launch_op_id") or op_id)
    card["vm_init_attempt_id"] = str(card.get("vm_init_attempt_id") or aid)
    # 点 1（P0-V02）：进入 busy 时保留完整三元组 (instance_id, launch_op_id, attempt_id)，回收 warm_idle/进入 releasing 时才清除
    card["launch_op_id"] = op_id
    card["launch_fail_count"] = 0
    card.pop("pending_job", None)
    card.pop("launch_deadline", None)
    card.pop("process_started", None)
    # 若 Agent 已率先经 sync 上线而 Provider 的 launch_worker ACK 丢失，同事务撤销已完成 launch_op_id 防队头保序空等重投窗口
    if op_id:
        _queue_cancel_in_tx(grab, op_id)
    out_ok = {
        "launched": True,
        "session_name": sname,
        "host_id": hid,
        "instance_id": iid,
        "attempt_id": aid,
        "lease_id": lid,
        "job_id": jid,
        "job_name": job_name,
    }
    _record_processed_op(grab, op_id, "launch_worker", out_ok, ts)
    return out_ok


def _ephemeral_matches_launch_card(ep_rec: Mapping[str, Any] | None, card: Mapping[str, Any]) -> bool:
    """铁律 2 唯一跨存储启动凭证校验：严格要求 synced_once=True、instance_id 匹配且 expected_launch_op_id == card["launch_op_id"]（P0-Q04）。"""
    if not isinstance(ep_rec, Mapping) or not bool(ep_rec.get("synced_once")):
        return False
    c_iid = str(card.get("instance_id") or "").strip()
    if c_iid and str(ep_rec.get("instance_id") or "").strip() != c_iid:
        return False
    c_lop = str(card.get("launch_op_id") or "").strip()
    e_lop = str(ep_rec.get("expected_launch_op_id") or "").strip()
    return bool(c_lop and e_lop and e_lop == c_lop)


def _pool_requires_drive_sync_from_ps(ps: Mapping[str, Any]) -> bool:
    """从 provider_state 判定 Colab 池是否启用了 Drive C1 断点/产物同步要求（唯一实现）。"""
    if isinstance(ps.get("require_drive_sync"), bool):
        return bool(ps["require_drive_sync"])
    if ps.get("drive_sync") is True:
        return True
    drv = ps.get("drive")
    if isinstance(drv, Mapping) and (
        drv.get("enabled") is True
        or drv.get("require_sync") is True
        or drv.get("sync_enabled") is True
        or bool(drv.get("root_folder_id"))
    ):
        return True
    return False


def _pool_requires_drive_sync_in_conn(conn: sqlite3.Connection, pid: str) -> bool:
    """判定 Colab 池是否启用了 Drive C1 断点/产物同步要求（接通池配置 require_drive_sync 与真实 Drive 同步字段，P0-D）。"""
    row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
    if row is None:
        return False
    return _pool_requires_drive_sync_from_ps(_json_loads_dict(row[0]))


def _sync_lease_scope_aid(rec: Mapping[str, Any]) -> tuple[str | None, Mapping[str, Any] | None]:
    """提取同步记录顶层声明的租约 attempt_id 与 pool_lease 摘要，供日志/终态防串账核对（P0-A）。"""
    pl = rec.get("pool_lease") if isinstance(rec.get("pool_lease"), Mapping) else None
    pl_aid = str(pl.get("attempt_id") or "").strip() if pl else ""
    rec_aid = str(rec.get("attempt_id") or "").strip()
    return (pl_aid or rec_aid or None), pl


def _sync_ephemeral_running_logs(
    pid: str,
    hid: str,
    iid: str | None,
    rec: Mapping[str, Any],
    now: float,
) -> int:
    """将 EphemeralAgent 上报的运行中任务日志幂等同步进 SQLite（先严格校验 attempt_id/四元组防同实例同名串账，P0-A / P2-2）。"""
    raw_jobs = rec.get("jobs")
    if not isinstance(raw_jobs, list) or not raw_jobs:
        return 0
    log_by_aid: dict[str, tuple[str, str | None]] = {}
    for j in raw_jobs:
        if not isinstance(j, Mapping) or not j.get("id"):
            continue
        lt, ll = _extract_ephemeral_job_log(j)
        if not lt:
            continue
        jaid = str(DB.row_attempt_id(j) or "").strip()
        if jaid:
            log_by_aid[jaid] = (lt, ll)
    if not log_by_aid:
        return 0
    to_update: list[tuple[str, int | None, str, str | None]] = []
    with DB.colab_read_conn() as rconn:
        if rconn is None:
            return 0
        rows = rconn.execute(
            "SELECT a.attempt_id, a.job_id, a.instance_id, a.job_name, a.log_text, a.last_line, j.current_attempt_id "
            "FROM colab_attempts a LEFT JOIN colab_jobs j ON a.job_id = j.job_id "
            "WHERE a.pool_id = ? AND a.host_id = ? AND a.status IN ('running', 'stopping')",
            (pid, hid),
        ).fetchall()
    for aid, jid, a_inst, _jname, cur_log, cur_last, cur_job_aid in rows:
        aid_s = str(aid)
        if iid and a_inst and str(a_inst) != iid:
            continue
        if cur_job_aid and str(cur_job_aid) != aid_s:
            continue
        # P0-A：池任务日志严格按 attempt_id 匹配，禁止无身份按名回退防跨租约串账
        pair = log_by_aid.get(aid_s)
        if pair is None:
            continue
        new_log, new_last = pair
        if (cur_log or "") == new_log and (cur_last or "") == (new_last or ""):
            continue
        to_update.append((aid_s, int(jid) if jid is not None else None, new_log, new_last))
    if not to_update:
        return 0
    updated = 0
    with DB.colab_write_tx("同步 Colab 运行中任务日志") as conn:
        for aid, jid, new_log, new_last in to_update:
            cur = conn.execute(
                "UPDATE colab_attempts SET log_text = ?, last_line = COALESCE(?, last_line), log_mtime = ? "
                "WHERE attempt_id = ? AND status IN ('running', 'stopping')",
                (new_log, new_last, now, aid),
            )
            if cur.rowcount > 0:
                updated += 1
                if jid is not None:
                    conn.execute(
                        "UPDATE colab_jobs SET log_tail = ?, last_line = COALESCE(?, last_line), log_mtime = ?, updated_at = ? "
                        "WHERE job_id = ? AND current_attempt_id = ? AND status IN ('running', 'stopping')",
                        (new_log, new_last, now, now, jid, aid),
                    )
        if updated > 0:
            DB.colab_bump_gen(conn)
    return updated


def _mark_card_resetting_in_tx(
    conn: sqlite3.Connection,
    card: dict[str, Any],
    *,
    hid: str,
    now: float,
    release: bool = False,
) -> dict[str, Any]:
    """统一将已终态热卡置入 resetting 并递增租约代次（彻底取代所有直跳 warm_idle 旁路，P0-C）。"""
    r_gen = int(card.get("lease_gen") or 1) + 1
    r_aid = str(card.get("attempt_id") or card.get("reset_attempt_id") or "")
    r_lid = str(card.get("lease_id") or card.get("reset_lease_id") or "")
    if not r_lid and r_aid:
        lr = conn.execute("SELECT lease_id FROM colab_leases WHERE attempt_id = ? LIMIT 1", (r_aid,)).fetchone()
        if lr is not None:
            r_lid = str(lr[0])
    r_lid = r_lid or f"lease-{r_aid or hid}"
    card["state"] = "resetting"
    card["lease_gen"] = r_gen
    card["reset_attempt_id"] = r_aid
    card["reset_lease_id"] = r_lid
    card["reset_gen"] = r_gen
    card["reset_release"] = bool(release)
    card["reset_since"] = round(now, 3)
    card.pop("start_op_payload", None)
    card.pop("start_deadline", None)
    return {"lease_id": r_lid, "attempt_id": r_aid, "gen": r_gen, "release": bool(release)}


def _reconcile_ephemeral_terminal_jobs(
    pid: str,
    hid: str,
    iid: str | None,
    rec: Mapping[str, Any],
    now: float,
) -> list[str]:
    """在单事务内先严格校验 attempt_id/四元组再提交任务终态，并统一将热卡转入 resetting（彻底零旁路直跳 warm_idle，P0-A / P0-C）。"""
    finished_aids: list[str] = []
    raw_jobs = rec.get("jobs")
    if not isinstance(raw_jobs, list) or not raw_jobs:
        return finished_aids
    term_by_aid: dict[str, Mapping[str, Any]] = {}
    for j in raw_jobs:
        if not (isinstance(j, Mapping) and j.get("id") and str(j.get("status") or "") in ("done", "failed", "killed")):
            continue
        jaid = str(DB.row_attempt_id(j) or "").strip()
        if jaid:
            term_by_aid[jaid] = j
    if not term_by_aid:
        return finished_aids
    with DB.colab_write_tx("原子提交 Colab 池任务终态并转入热卡重置") as conn:
        row_p = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        pstate = _json_loads_dict(row_p[9]) if row_p is not None else {}
        grab = _norm_colab_grab(pstate.get("grab")) if row_p is not None else {}
        a_rows = conn.execute(
            "SELECT a.attempt_id, a.instance_id, a.job_name, a.status, j.current_attempt_id "
            "FROM colab_attempts a LEFT JOIN colab_jobs j ON a.job_id = j.job_id "
            "WHERE a.pool_id = ? AND a.host_id = ?",
            (pid, hid),
        ).fetchall()
        matched_done_aids: set[str] = set()
        for aid, a_inst, _jname, a_st, cur_job_aid in a_rows:
            if iid and a_inst and str(a_inst) != iid:
                continue
            aid_s = str(aid)
            if str(a_st) in ("done", "failed", "killed", "unknown"):
                matched_done_aids.add(aid_s)
                continue
            if str(a_st) not in ("running", "stopping"):
                continue
            if cur_job_aid and str(cur_job_aid) != aid_s:
                continue
            # P0-A：池任务终态严格按 attempt_id 匹配，彻底禁止无身份按名回退
            tj = term_by_aid.get(aid_s)
            if tj is None:
                continue
            st_v = str(tj.get("status") or "failed")
            rc_v = tj.get("rc")
            eff_rc = int(rc_v) if isinstance(rc_v, int) and not isinstance(rc_v, bool) else (0 if st_v == "done" else 1)
            log_t, last_l = _extract_ephemeral_job_log(tj)
            fin = _record_attempt_finish_in_tx(
                conn,
                aid_s,
                status=st_v,
                rc=eff_rc,
                log_text=log_t,
                last_line=last_l,
                artifact_dir=str(tj.get("artifact_dir")) if tj.get("artifact_dir") else None,
                now=now,
            )
            matched_done_aids.add(aid_s)
            if not fin.get("already_finished"):
                finished_aids.append(aid_s)
        if matched_done_aids and row_p is not None:
            changed_c = False
            for card in (grab.get("warm_cards") or {}).values():
                # P0-C：同时覆盖 busy 与 start_pending 的短任务终态，全部统一转入 resetting（绝不直接回 warm_idle）
                if not (isinstance(card, dict) and card.get("state") in ("busy", "start_pending") and str(card.get("attempt_id") or "") in matched_done_aids):
                    continue
                if iid and card.get("instance_id") and str(card["instance_id"]) != iid:
                    continue
                _mark_card_resetting_in_tx(conn, card, hid=hid, now=now, release=False)
                changed_c = True
            if changed_c:
                _save_grab_in_tx(conn, pid, pstate, grab, now)
    if matched_done_aids:
        # 事务外（且 agent.py 已退出 sync_lock）向在线 Agent 立即派发 pool_lease_reset（失败由巡检重派兜底）
        with DB.colab_read_conn() as rconn:
            rrow = rconn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone() if rconn is not None else None
        if rrow is not None:
            rgrab = _norm_colab_grab(_json_loads_dict(rrow[0]).get("grab"))
            for c in (rgrab.get("warm_cards") or {}).values():
                if (
                    isinstance(c, Mapping)
                    and c.get("state") == "resetting"
                    and str(c.get("host_id") or "") == hid
                    and (not iid or not c.get("instance_id") or str(c["instance_id"]) == iid)
                    and str(c.get("reset_attempt_id") or "") in matched_done_aids
                ):
                    ep_h = _online_pool_agent_host(hid, iid, t=now)
                    if ep_h is not None:
                        try:
                            from . import link as LK
                            LK.link_for(ep_h).op("pool_lease_reset", {
                                "pool_id": pid,
                                "instance_id": iid,
                                "lease_id": str(c.get("reset_lease_id") or f"lease-{c.get('reset_attempt_id')}"),
                                "attempt_id": str(c.get("reset_attempt_id") or ""),
                                "gen": int(c.get("reset_gen") or c.get("lease_gen") or 1),
                                "release": bool(c.get("reset_release")),
                                "reason": "任务结束，重置热卡准备复用",
                                "who": "scheduler",
                            }, timeout=15.0)
                        except Exception:  # noqa: BLE001 — 派发失败留由后续 colab_grab_tick 巡检重试
                            pass
    return finished_aids


def on_ephemeral_agent_synced(rec: Mapping[str, Any], *, t: float | None = None) -> dict[str, Any]:
    """EphemeralAgent 上报同步回调（铁律 2 + 铁律 3）：
    1) 先过切主冻结检测（P1-Q01），严禁新主绕过切主冻结直接提交 running/busy；
    2) 仅当 _ephemeral_matches_launch_card 启动凭证精确匹配时才将 launching 热卡提交 running/busy 并回填绑定（P0-Q04/P1-R08）；
    3) 统一调用 _reconcile_ephemeral_terminal_jobs 回写真实终态（P1-N03/P1-Q07）。"""
    if not LS.primary():
        return {"ok": True, "skipped": "standby"}
    raw_pool = rec.get("colab_pool")
    if not isinstance(raw_pool, str) or not is_colab_pool_id(raw_pool):
        return {"ok": True, "ignored": True}
    pid = canonical_pool_id(raw_pool)
    hid = str(rec.get("host_id") or "").strip()
    iid = str(rec.get("instance_id") or "").strip() or None
    if not hid:
        return {"ok": True, "ignored": True}
    now = util.now() if t is None else float(t)

    committed: dict[str, Any] | None = None
    heal_bind: tuple[int | None, str | None, str | None] | None = None
    frozen_blocked = False
    events: list[dict[str, Any]] = []
    if bool(rec.get("synced_once")):
        with DB.colab_write_tx("EphemeralAgent 首次上线确认提交运行态") as conn:
            row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if row is not None:
                owner = str(row[1])
                pstate = _json_loads_dict(row[9])
                grab = _norm_colab_grab(pstate.get("grab"))
                # 铁律 3（P1-Q01）：任何状态修改前先检切主并落库冻结，已冻结时严禁提交新 running/busy
                sw, _ = _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=pid, owner=owner, events=events)
                if sw:
                    _save_grab_in_tx(conn, pid, pstate, grab, now)
                if grab.get("lease_frozen"):
                    frozen_blocked = True
                else:
                    hit = next(
                        (
                            (sn, c) for sn, c in (grab.get("warm_cards") or {}).items()
                            if isinstance(c, dict)
                            and c.get("state") == "launching"
                            and str(c.get("host_id") or "") == hid
                            and _ephemeral_matches_launch_card(rec, c)
                        ),
                        None,
                    )
                    if hit is not None:
                        sn, card = hit
                        lop = str(card.get("launch_op_id") or f"sync-{hid}")
                        committed = _commit_launching_card_running_in_tx(conn, pid, owner, sn, card, grab, lop, now)
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
                    elif not rec.get("pool_job_id") or not rec.get("attempt_id"):
                        ar = conn.execute(
                            "SELECT job_id, attempt_id, job_name, instance_id FROM colab_attempts "
                            "WHERE pool_id = ? AND host_id = ? ORDER BY start_ts DESC LIMIT 1",
                            (pid, hid),
                        ).fetchone()
                        if ar is not None and (not iid or not ar[3] or str(ar[3]) == iid):
                            heal_bind = (int(ar[0]) if ar[0] is not None else None, str(ar[1]), str(ar[2] or "") or None)
        if events:
            log_events(events, now)
        if frozen_blocked:
            return {"ok": True, "frozen_held": True, "committed": None, "finished_attempts": []}
        if committed and committed.get("launched"):
            from . import ephemeral as EP
            EP.sync_pool_attempt_binding(
                hid, iid,
                job_id=committed.get("job_id"),
                attempt_id=committed.get("attempt_id"),
                materialized_job=committed.get("job_name"),
            )
            flush_pool_side_effects(pid, t=now)
        elif committed and committed.get("aborted"):
            from . import agent as AG
            AG.revoke_token(hid, instance_id=iid)
        elif heal_bind is not None:
            from . import ephemeral as EP
            EP.sync_pool_attempt_binding(
                hid, iid,
                job_id=heal_bind[0],
                attempt_id=heal_bind[1],
                materialized_job=heal_bind[2],
            )

    _sync_ephemeral_running_logs(pid, hid, iid, rec, now)
    finished_aids = _reconcile_ephemeral_terminal_jobs(pid, hid, iid, rec, now)
    lease_reconcile = _reconcile_pool_lease_sync(pid, hid, iid, rec, now)
    return {"ok": True, "committed": committed, "finished_attempts": finished_aids, "pool_lease": lease_reconcile}


def _card_matches_pool_lease_identity(
    card: Mapping[str, Any],
    *,
    hid: str,
    iid: str | None,
    pl_aid: str,
    pl_lid: str,
    pl_gen: int | None,
    allow_auto_timeout: bool = False,
) -> bool:
    """在 SQLite 写事务内严格比对四元组 (instance_id, attempt_id, lease_id, lease_gen)（P0-02 / P1-B / P1-E）：
    - 处于活跃/待确认态的热卡，必填身份字段任一缺失或不匹配一律返回 False；
    - 仅当 allow_auto_timeout=True 且热卡为 busy 时，允许 Agent 自主超时上报的下一代 (lease_gen == card_gen + 1) 进入受控超时收敛。"""
    if str(card.get("host_id") or "") != hid:
        return False
    c_iid = str(card.get("instance_id") or "").strip()
    if not c_iid or not iid or c_iid != iid:
        return False
    st = str(card.get("state") or "")
    active_st = st in ("start_pending", "busy", "resetting", "draining_release", "reconcile_hold")
    use_reset_gen = st in ("resetting", "draining_release") or (st == "reconcile_hold" and card.get("hold_from") == "reset_timeout")
    c_gen_raw = card.get("reset_gen") if use_reset_gen else card.get("lease_gen")
    c_gen = int(c_gen_raw) if isinstance(c_gen_raw, int) and not isinstance(c_gen_raw, bool) else 0
    if active_st or c_gen > 0:
        if pl_gen is None or c_gen <= 0:
            return False
        if pl_gen != c_gen:
            if not (allow_auto_timeout and st in ("busy", "start_pending", "reconcile_hold") and pl_gen == c_gen + 1):
                return False
    c_aid = str(card.get("reset_attempt_id") or card.get("attempt_id") or "").strip()
    if active_st or c_aid:
        if not c_aid or not pl_aid or pl_aid != c_aid:
            return False
    c_lid = str(card.get("reset_lease_id") or card.get("lease_id") or "").strip()
    if active_st or c_lid:
        if not c_lid or not pl_lid or pl_lid != c_lid:
            return False
    return True


def reconcile_pool_project_handover(
    pool_id: str,
    hid: str,
    instance_id: str | None,
    pool_lease: Mapping[str, Any] | None,
    *,
    has_prev_project_tail: bool = False,
) -> bool:
    """跨项目热卡复用 ACK 丢失时的条件项目绑定切换（P1-D）：
    仅当 SQLite 热卡确实处于与心跳四元组完全匹配的 start_pending/busy 且归属新项目，
    且当前同步不含旧项目未落盘尾部事件/用量时，才条件切换 ephemeral/<hid>.json 绑定项目。"""
    if not pool_id or not hid or not isinstance(pool_lease, Mapping):
        return False
    if has_prev_project_tail:
        return False
    pid = canonical_pool_id(pool_id)
    pl_proj = str(pool_lease.get("project") or "").strip()
    pl_aid = str(pool_lease.get("attempt_id") or "").strip()
    pl_lid = str(pool_lease.get("lease_id") or "").strip()
    raw_g = pool_lease.get("lease_gen")
    pl_gen = int(raw_g) if isinstance(raw_g, int) and not isinstance(raw_g, bool) else None
    if not (pl_proj and pl_aid and pl_lid and pl_gen):
        return False
    matched_card: dict[str, Any] | None = None
    with DB.colab_read_conn() as rconn:
        if rconn is None:
            return False
        row = rconn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            return False
        grab = _norm_colab_grab(_json_loads_dict(row[0]).get("grab"))
        for c in (grab.get("warm_cards") or {}).values():
            if not isinstance(c, Mapping) or c.get("state") not in ("start_pending", "busy", "reconcile_hold"):
                continue
            if str(c.get("project") or "") != pl_proj:
                continue
            if _card_matches_pool_lease_identity(c, hid=hid, iid=instance_id, pl_aid=pl_aid, pl_lid=pl_lid, pl_gen=pl_gen):
                matched_card = dict(c)
                break
    if matched_card is None:
        return False
    from . import ephemeral as EP
    return EP.sync_pool_attempt_binding(
        hid,
        instance_id,
        job_id=matched_card.get("job_id"),
        attempt_id=pl_aid,
        materialized_job=matched_card.get("job_name"),
        project=pl_proj,
        lease_id=pl_lid,
        clear_stale_jobs=True,
    )


def _reconcile_pool_lease_sync(
    pid: str,
    hid: str,
    iid: str | None,
    rec: Mapping[str, Any],
    now: float,
) -> dict[str, Any]:
    """根据 EphemeralAgent 上报的 pool_lease 状态在单事务内严格四元组 CAS 收敛热卡复用与两阶段释放（#1171 / P0-B~E / P1-B/D/E / P2-C）。"""
    pl = rec.get("pool_lease")
    if not isinstance(pl, Mapping):
        return {}
    ws = str(pl.get("warm_state") or "")
    stage = str(pl.get("stage") or "")
    reset_err = str(pl.get("reset_error") or "").strip()
    pl_aid = str(pl.get("attempt_id") or "").strip()
    pl_lid = str(pl.get("lease_id") or "").strip()
    pl_wd = str(pl.get("work_dir") or "").strip()
    pl_jn = str(pl.get("jobs_name") or "").strip()
    raw_gen = pl.get("lease_gen")
    pl_gen = int(raw_gen) if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) else None
    drained = bool(rec.get("drained") or pl.get("drained"))
    auto_timeout = bool(pl.get("autonomous_timeout"))
    start_safe = pl.get("start_safe") is not False
    events: list[dict[str, Any]] = []
    out: dict[str, Any] = {"warm_state": ws, "stage": stage}
    need_flush = False
    notify_msg: tuple[str, str] | None = None
    sync_bind_args: dict[str, Any] | None = None

    with DB.colab_write_tx("严格四元组 CAS 收敛 Colab 热卡租约状态") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            return out
        owner = str(row[1])
        pstate = _json_loads_dict(row[9])
        grab = _norm_colab_grab(pstate.get("grab"))
        matched_entry = None
        for sn, c in (grab.get("warm_cards") or {}).items():
            if not isinstance(c, dict) or not _card_matches_pool_lease_identity(
                c, hid=hid, iid=iid, pl_aid=pl_aid, pl_lid=pl_lid, pl_gen=pl_gen, allow_auto_timeout=auto_timeout,
            ):
                continue
            matched_entry = (sn, c)
            c_aids = {str(c.get("attempt_id") or ""), str(c.get("reset_attempt_id") or "")}
            if (pl_aid and pl_aid in c_aids) or c.get("state") in ("resetting", "draining_release", "start_pending", "busy", "reconcile_hold"):
                break
        if matched_entry is None:
            out["ignored_identity_mismatch"] = True
            return out
        sname, card = matched_entry
        changed = False

        # 同步 Agent 实际物化的 work_dir / jobs_name，保证嵌套清单在线尾日志精准定位（P1-L）
        if pl_aid and (pl_wd or pl_jn):
            ar_m = conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (pl_aid,)).fetchone()
            if ar_m is not None:
                am_d = _json_loads_dict(ar_m[0])
                am_chg = False
                if pl_wd and am_d.get("work_dir") != pl_wd:
                    am_d["work_dir"] = pl_wd
                    am_chg = True
                if pl_jn and am_d.get("jobs_name") != pl_jn:
                    am_d["jobs_name"] = pl_jn
                    am_chg = True
                if am_chg:
                    conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (_json_dumps(am_d), pl_aid))

        # 推进持久化停止阶段（仅对存在停止意图的 attempt 推进，P2-C）
        if pl_aid and stage in ("exited", "cleaned"):
            _set_attempt_kill_stage_in_tx(conn, pl_aid, stage, now=now)

        # P1-E：Agent 自主超时触发的受控下一代迁移（busy/start_pending/reconcile_hold + autonomous_timeout + pl_gen == card_gen + 1）
        if auto_timeout and card.get("state") in ("busy", "start_pending", "reconcile_hold") and pl_gen is not None and pl_gen == int(card.get("lease_gen") or 0) + 1:
            if pl_aid:
                ar_to = conn.execute("SELECT status, meta_json FROM colab_attempts WHERE attempt_id = ?", (pl_aid,)).fetchone()
                if ar_to is not None and str(ar_to[0]) in ("running", "stopping"):
                    am_to = _json_loads_dict(ar_to[1])
                    am_to["timeout_stopped"] = True
                    am_to["kill_requested"] = True
                    conn.execute("UPDATE colab_attempts SET status = 'stopping', meta_json = ? WHERE attempt_id = ?", (_json_dumps(am_to), pl_aid))
                    _set_attempt_kill_stage_in_tx(conn, pl_aid, "accepted", release=False, now=now)
                    _record_attempt_finish_in_tx(conn, pl_aid, status="killed", rc=124, now=now)
            card["lease_gen"] = pl_gen
            card["reset_attempt_id"] = pl_aid
            card["reset_lease_id"] = pl_lid
            card["reset_gen"] = pl_gen
            card["state"] = "resetting"
            changed = True
            out["autonomous_timeout_reconciled"] = True
            events.append({"kind": "timeout", "host": pid, "project": str(card.get("project") or ""), "msg": f"热卡 {sname} 触发 Agent 自主任务截止超时（attempt={pl_aid}），已受控收尾"})

        if ws == "busy" and stage == "running" and card.get("state") in ("start_pending", "reconcile_hold"):
            # P0-B / P0-E / P1-D：确认 worker 真实运行后才转 busy 并清除 start_deadline，同时条件同步 ephemeral 项目绑定
            card["state"] = "busy"
            card["warm_agent_ready"] = True
            card["agent_launched"] = True
            card.pop("start_op_payload", None)
            card.pop("start_deadline", None)
            card.pop("start_accepted_at", None)
            card.pop("hold_from", None)
            card.pop("reconcile_reason", None)
            card["start_fail_count"] = 0
            changed = True
            out["confirmed_running"] = True
            sync_bind_args = {
                "job_id": card.get("job_id"), "attempt_id": pl_aid,
                "materialized_job": card.get("job_name"), "project": card.get("project"), "lease_id": pl_lid,
            }
        elif ws in ("start_failed", "start_uncertain") and card.get("state") in ("start_pending", "busy", "reconcile_hold"):
            # P0-E：仅当热卡处于 start_pending 且远端明确证明未执行（ws == 'start_failed' 且 start_safe=True）才允许回排 queued；
            # 其余任何不确定场景一律隔离至 reconcile_hold 防重复执行！
            if ws == "start_failed" and start_safe and card.get("state") == "start_pending":
                if pl_aid:
                    conn.execute(
                        "UPDATE colab_attempts SET status = 'killed', rc = -1, end_ts = ? "
                        "WHERE attempt_id = ? AND status IN ('running', 'stopping')",
                        (now, pl_aid),
                    )
                    conn.execute(
                        "UPDATE colab_leases SET state = 'released', released_at = ? "
                        "WHERE attempt_id = ? AND state IN ('active', 'releasing')",
                        (now, pl_aid),
                    )
                    if card.get("job_id") is not None:
                        conn.execute(
                            "UPDATE colab_jobs SET status = 'queued', current_attempt_id = NULL, last_host = NULL, start_ts = NULL, updated_at = ? "
                            "WHERE job_id = ? AND current_attempt_id = ? AND status IN ('running', 'stopping')",
                            (now, int(card["job_id"]), pl_aid),
                        )
                fc = int(card.get("start_fail_count") or 0) + 1
                card["start_fail_count"] = fc
                card.pop("start_op_payload", None)
                card.pop("start_deadline", None)
                card.pop("start_accepted_at", None)
                card.pop("hold_from", None)
                card.pop("reconcile_reason", None)
                card["job_id"] = None
                card["attempt_id"] = None
                if fc >= 3:
                    _enter_releasing_in_tx(
                        pid, owner, sname, card, grab, now,
                        reason=f"热卡连续 {fc} 次启动租约失败（{reset_err or 'worker 启动异常'}），自动转入两阶段释放",
                        events=events,
                    )
                    need_flush = True
                else:
                    card["state"] = "warm_idle"
                    card["warm_agent_ready"] = True
                    card["idle_since"] = round(now, 3)
                changed = True
                out["start_failed_reconciled"] = True
                DB.colab_bump_gen(conn)
            else:
                card["state"] = "reconcile_hold"
                card["hold_from"] = card.get("hold_from") or "start_uncertain"
                card["reconcile_reason"] = f"热卡启动结果未明（{reset_err or 'start_uncertain'}），已隔离防重复执行"
                card.pop("start_op_payload", None)
                changed = True
                out["start_uncertain_held"] = True
                notify_msg = (owner, f"Colab 池 {pid} 热卡 {sname} 启动结果未明（{reset_err or 'start_uncertain'}），已隔离对账防重复执行")
        elif ws == "reset_blocked":
            if stage == "sync_failed":
                # P0-D：无论是否已在 draining_release，同步失败一律独立持久化、保留目录、刷新截止并发告警
                card["state"] = "draining_release"
                card["sync_failed"] = True
                card["reset_error"] = reset_err or "断点或产物同步失败"
                card["release_reason"] = f"同步失败保留本地目录待核查（{reset_err or 'sync_failed'}）"
                card["release_deadline"] = round(max(float(card.get("release_deadline") or 0.0), now + 120.0), 3)
                card["agent_drained"] = False
                changed = True
                notify_msg = (owner, f"Colab 池 {pid} 热卡 {sname} 断点/产物同步失败（{reset_err or 'sync_failed'}），已阻断复用并保留本地目录等待核查")
                out["sync_failed_held"] = True
            elif card.get("state") != "releasing":
                card["agent_drained"] = bool(drained)
                card["abnormal_release"] = not bool(drained)
                card.pop("hold_from", None)
                card.pop("reconcile_reason", None)
                _enter_releasing_in_tx(
                    pid, owner, sname, card, grab, now,
                    reason=f"热卡重置阻断复用（{reset_err or '显存或进程退出未收敛'}），自动转入两阶段释放",
                    events=events,
                )
                changed = True
                need_flush = True
                out["blocked_releasing"] = True
        elif ws == "releasing":
            # P0-D：显式释卡或空机超时须等匹配当前租约四元组的 Agent 上报 drained=True 后才允许 Provider 物化/执行 colab stop
            if drained and card.get("state") != "releasing":
                if pl_aid:
                    _record_attempt_finish_in_tx(conn, pl_aid, status="killed", rc=143, now=now)
                    # P2-C：仅当该 attempt 带真实停止意图时推进 cleaned，自然结束后的空闲释卡绝不误写 kill_stage
                    _set_attempt_kill_stage_in_tx(conn, pl_aid, "cleaned", release=True, now=now)
                card["agent_drained"] = True
                card["abnormal_release"] = False
                card.pop("hold_from", None)
                card.pop("reconcile_reason", None)
                _enter_releasing_in_tx(
                    pid, owner, sname, card, grab, now,
                    reason=str(card.get("release_reason") or "Agent 已排空收敛，供给侧执行两阶段停卡"),
                    events=events,
                )
                changed = True
                need_flush = True
                out["drained_releasing"] = True
        elif ws == "warm_idle" and stage == "cleaned" and (
            card.get("state") in ("busy", "resetting")
            or (card.get("state") == "reconcile_hold" and card.get("hold_from") == "reset_timeout")
        ):
            # P0-C / P0-B / P1-F：全仓唯一允许运行后热卡回到 warm_idle 的收敛入口（支持重置超时隔离后收到迟到四元组匹配 cleaned 恢复）
            settled: list[str] = []
            if pl_aid:
                ar = conn.execute("SELECT status FROM colab_attempts WHERE attempt_id = ?", (pl_aid,)).fetchone()
                if ar is not None and str(ar[0]) == "stopping":
                    fin = _record_attempt_finish_in_tx(conn, pl_aid, status="killed", rc=143, now=now)
                    if not fin.get("already_finished"):
                        settled.append(pl_aid)
                # 必须在 _record_attempt_finish_in_tx 之后重读最新 meta_json，避免旧快照覆盖刚写入的 CU 对账字段（Lost Update）
                def _mark_budget_stop_confirmed(am_c: dict[str, Any]) -> bool:
                    if am_c.get("budget_stopped") and not am_c.get("budget_stop_confirmed"):
                        am_c["budget_stop_confirmed"] = True
                        return True
                    return False
                _update_attempt_meta_in_tx(conn, pl_aid, _mark_budget_stop_confirmed)
                _set_attempt_kill_stage_in_tx(conn, pl_aid, "cleaned", now=now)
            card["state"] = "warm_idle"
            card["warm_agent_ready"] = True
            card["agent_launched"] = True
            card["job_id"] = None
            card["attempt_id"] = None
            card.pop("reset_attempt_id", None)
            card.pop("reset_lease_id", None)
            card.pop("reset_gen", None)
            card.pop("reset_release", None)
            card.pop("reset_since", None)
            card.pop("hold_from", None)
            card.pop("reconcile_reason", None)
            # P1-F：保留物理 VM 保活身份 vm_launch_op_id / vm_init_attempt_id，绝不随租约清理销毁
            card["idle_since"] = round(now, 3)
            changed = True
            out["settled_stopping"] = settled

        if changed:
            _save_grab_in_tx(conn, pid, pstate, grab, now)

    if sync_bind_args is not None:
        from . import ephemeral as EP
        EP.sync_pool_attempt_binding(hid, iid, clear_stale_jobs=True, **sync_bind_args)
    if events:
        log_events(events, now)
    if notify_msg:
        try:
            from . import notify as NF
            NF.send(notify_msg[0], "Colab 池热卡异常告警", notify_msg[1], cat="host_health", host=pid)
        except Exception:  # noqa: BLE001
            pass
    if need_flush:
        flush_pool_side_effects(pid, t=now)
    return out


def _reserve_online_warm_card_reuse_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    card: dict[str, Any],
    job: dict[str, Any],
    grab: dict[str, Any],
    now: float,
    *,
    ep_host: Mapping[str, Any] | None = None,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """在单事务内为已在线的 warm_idle 热卡原子预约下一单串行租约（复用同一物理 VM 与 instance_id，#1171 / P0-01 / P0-04）。"""
    if grab.get("lease_frozen"):
        return {"bound": False, "reason": "整池处于切主冻结态"}
    if card.get("state") != "warm_idle":
        return {"bound": False, "reason": f"热卡当前状态为 {card.get('state')}"}
    hid = str(card.get("host_id") or "").strip()
    iid = str(card.get("instance_id") or (ep_host.get("instance_id") if ep_host else "") or "").strip() or None
    if not hid:
        return {"bound": False, "reason": "热卡缺少 host_id"}
    jid = int(job["job_id"])
    sname = str(card.get("session_name") or hid)
    # P1-G：与冷启预约共用同事务抢卡取消与预留转移逻辑，避免在线热卡接手后旧 new 抢卡仍可投递或双算 CU 预留
    replaced_tasks = [
        gt for gt in (grab.get("tasks") or [])
        if isinstance(gt, dict)
        and gt.get("job_id") == jid
        and gt.get("status") not in FG.TERMINAL_STATUSES
        and str(gt.get("id") or "") not in exclude_task_ids
    ]
    unpolled_replaceable = _replaceable_grab_task_ids_for_job(pid, grab, jid, exclude_task_ids=exclude_task_ids)
    excl_tids = set(exclude_task_ids) | unpolled_replaceable
    # 完整复用 _job_schedulable_in_conn() 校验队列 par、成员、归档、硬件兼容、CU 预留与前置依赖（P0-01 / P1-G）
    sched_job = _job_schedulable_in_conn(
        conn, pid, jid, grab=grab, include_inflight_grabs=False,
        exclude_task_ids=excl_tids, board_jobs=board_jobs, card=card, now=now,
    )
    if sched_job is None:
        return {"bound": False, "reason": "任务不再满足调度条件"}
    proj = sched_job["project"]
    jname = sched_job["job_name"]
    sub = str(sched_job["submitted_by"] or colab_pool_owner(pid) or "")
    _require_project_active(proj)
    _require_member_in_tx(conn, pid, sub)

    def_tm, def_cu, idle_s = _pool_defaults_in_conn(conn, pid)
    eff_tm, max_cu_v = _effective_job_limits(sched_job["hints"], default_timeout_min=def_tm, default_max_cu=def_cu)
    aid = f"att-{uuid.uuid4().hex[:12]}"
    lid = f"lease-{uuid.uuid4().hex[:12]}"
    cu_ok, res_cu, cu_why = _reserve_cu_check_in_conn(
        conn, pid, max_cu_v, now, grab=grab, exclude_attempt_id=aid, exclude_task_ids=excl_tids,
    )
    if not cu_ok:
        return {"bound": False, "budget_blocked": True, "reason": cu_why}
    try:
        _max_c, reuse_lid = _check_pool_capacity_in_tx(
            conn, pid, hid, now, allow_upgrade_idle_host=True, grab=grab, exclude_task_ids=excl_tids,
        )
    except ColabPoolError as exc:
        return {"bound": False, "capacity_full": True, "reason": exc.msg}

    cur = conn.execute(
        "UPDATE colab_jobs SET status = 'running', requeue_on_stop = 0, current_attempt_id = ?, "
        "last_host = ?, rc = NULL, start_ts = ?, end_ts = NULL, "
        "log_tail = NULL, last_line = NULL, log_mtime = NULL, artifact_dir = NULL, updated_at = ? "
        "WHERE job_id = ? AND status = 'queued'",
        (aid, hid, now, now, jid),
    )
    if cur.rowcount != 1:
        return {"bound": False, "reason": "任务状态并发变更"}

    accel = str(card.get("accel") or (ep_host.get("accel") if ep_host else None) or "CPU")
    hm = bool(card.get("high_mem"))
    cu_r, cu_src = _resolve_effective_cu_rate(accel, cu_rate=(ep_host.get("cu_rate") if ep_host else None))
    lease_gen = int(card.get("lease_gen") or 0) + 1
    work_dir = f"/tmp/labmon/leases/{aid}/work"
    req_drive = _pool_requires_drive_sync_in_conn(conn, pid)
    att_meta: dict[str, Any] = {
        "accel": accel,
        "cu_rate_source": cu_src,
        "lease_gen": lease_gen,
        "work_dir": work_dir,
        "jobs_name": sched_job["jobs_name"],
        "warm_reuse": True,
        "require_drive_sync": req_drive,
    }
    if cu_r is not None:
        att_meta["cu_rate"] = cu_r
    if eff_tm is not None:
        att_meta["timeout_min"] = eff_tm
    if max_cu_v is not None:
        att_meta["max_cu"] = max_cu_v
    if res_cu > 0.0:
        att_meta["reserved_cu"] = res_cu
    meta_s = _json_dumps(att_meta)
    conn.execute(
        "INSERT INTO colab_attempts(attempt_id, job_id, pool_id, project, jobs_name, job_name, "
        "host_id, instance_id, submitted_by, status, start_ts, meta_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)",
        (aid, jid, pid, proj, sched_job["jobs_name"], jname, hid, iid, sub, now, meta_s),
    )
    if reuse_lid is not None:
        lid = reuse_lid
        conn.execute(
            "UPDATE colab_leases SET project = ?, job_id = ?, attempt_id = ?, instance_id = COALESCE(?, instance_id), "
            "holder = ?, heartbeat_at = ?, meta_json = ? WHERE lease_id = ? AND state = 'active'",
            (proj, jid, aid, iid, sub, now, meta_s, lid),
        )
    else:
        conn.execute(
            "INSERT INTO colab_leases(lease_id, pool_id, project, job_id, attempt_id, host_id, "
            "instance_id, holder, state, acquired_at, heartbeat_at, meta_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)",
            (lid, pid, proj, jid, aid, hid, iid, sub, now, now, meta_s),
        )

    # P1-G：撤销或标记同 job 的旧抢卡意图，彻底防止旧 new 继续投递
    ts_r = round(now)
    for gt in replaced_tasks:
        gt_id = str(gt.get("id") or "")
        st_gt = gt.get("status")
        if st_gt in ("waiting", "paused", "tripped"):
            gt["status"] = "cancelled"
            gt["done_at"] = ts_r
            gt["updated_at"] = ts_r
            gt["rev"] = int(gt.get("rev") or 0) + 1
            gt["last_note"] = f"已由在线热卡 {sname} 原地复用接手，自动取消抢卡意图"
        elif st_gt in ("submitting", "running"):
            att_old = gt.get("attempt") if isinstance(gt.get("attempt"), dict) else None
            old_op_id = str(att_old.get("op_id") or "").strip() if att_old else ""
            if old_op_id:
                _queue_cancel_in_tx(grab, old_op_id)
            if gt_id in unpolled_replaceable:
                gt["status"] = "cancelled"
                gt["done_at"] = ts_r
                gt["updated_at"] = ts_r
                gt["rev"] = int(gt.get("rev") or 0) + 1
                gt["absorbed_by_session"] = sname
                gt["last_note"] = f"任务已由在线热卡 {sname} 接手，未投递旧 new 已原子撤销"
                if att_old is not None:
                    att_old["submit_sent"] = False
                    att_old["refused"] = True
                    att_old["cancel_requested"] = True
            else:
                gt["cancel_requested"] = True
                gt["cancel_op_id"] = old_op_id or None
                gt["absorbed_by_session"] = sname
                gt["updated_at"] = ts_r
                gt["rev"] = int(gt.get("rev") or 0) + 1
                gt["last_note"] = f"任务已由在线热卡 {sname} 接手，在途分配迟到将转交或安全释卡"
                if att_old is not None:
                    att_old["cancel_requested"] = True

    is_cpu = int(sched_job["hints"].get("ngpu", 1) or 0) == 0 or accel.strip().upper() == "CPU"
    payload = {
        "pool_id": pid,
        "instance_id": iid,
        "lease_id": lid,
        "attempt_id": aid,
        "gen": lease_gen,
        "project": proj,
        "submitted_by": sub,
        "jobs_name": sched_job["jobs_name"],
        "job_name": jname,
        "line": sched_job["line"],
        "cmd": sched_job["cmd"],
        "high_mem": hm,
        "idle_release_s": int(idle_s),
        "allowed_projects": [proj],
        "is_cpu_only": is_cpu,
        "require_drive_sync": req_drive,
        **({"timeout_min": eff_tm, "task_deadline_s": round(float(eff_tm) * 60.0 + 30.0, 1)} if eff_tm is not None else {}),
    }
    card.update(
        state="start_pending",
        lease_id=lid,
        lease_gen=lease_gen,
        job_id=jid,
        attempt_id=aid,
        project=proj,
        submitted_by=sub,
        jobs_name=sched_job["jobs_name"],
        job_name=jname,
        vm_reused=True,
        agent_launched=True,
        idle_since=None,
        assigned_at=round(now, 3),
        start_deadline=round(now + 120.0, 3),
        start_op_payload=payload,
    )
    DB.colab_bump_gen(conn)
    return {
        "bound": True,
        "warm_reuse": True,
        "pool_id": pid,
        "host_id": hid,
        "instance_id": iid,
        "lease_id": lid,
        "attempt_id": aid,
        "job_id": jid,
        "project": proj,
        "submitted_by": sub,
        "job_name": jname,
        "gen": lease_gen,
        "payload": payload,
    }


def _verify_start_dispatch_preconditions(
    pid: str,
    hid: str,
    iid: str | None,
    lid: str,
    aid: str,
    jid: int,
    proj: str,
    lease_gen: int,
    now: float,
) -> tuple[bool, str]:
    """初次派发与每次 start_pending 重派前的统一终检（P1-C）：主租约、切主冻结、当前成员、项目归档与四元组预约仍有效。"""
    if not LS.primary():
        return False, "standby"
    if is_pool_lease_frozen(pid, t=now):
        return False, "frozen"
    with DB.colab_read_conn() as rconn:
        if rconn is None:
            return False, "no_db"
        prow = rconn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if prow is None:
            return False, "no_pool"
        grab = _norm_colab_grab(_json_loads_dict(prow[9]).get("grab"))
        if grab.get("lease_frozen"):
            return False, "frozen"
        card_ok = False
        for c in (grab.get("warm_cards") or {}).values():
            if (
                isinstance(c, Mapping)
                and c.get("state") == "start_pending"
                and _card_matches_pool_lease_identity(c, hid=hid, iid=iid, pl_aid=aid, pl_lid=lid, pl_gen=lease_gen)
            ):
                card_ok = True
                break
        if not card_ok:
            return False, "stale_card"
        jrow = rconn.execute(
            "SELECT status, current_attempt_id, submitted_by FROM colab_jobs WHERE job_id = ? AND pool_id = ?",
            (jid, pid),
        ).fetchone()
        if jrow is None or str(jrow[0]) != "running" or str(jrow[1] or "") != aid:
            return False, "job_changed"
        sub = str(jrow[2] or colab_pool_owner(pid) or "").strip()
        if sub and not _is_member_in_conn(rconn, pid, sub):
            return False, "member_revoked"
        if _is_project_archived(proj):
            return False, "project_archived"
    return True, ""


def _dispatch_reserved_pool_lease_start(
    pid: str,
    res: Mapping[str, Any],
    now: float,
    *,
    ep_host: Mapping[str, Any] | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """事务外派发已预约的 pool_lease_start（P0-B / P0-E / P1-C / P1-D / P1-L）：
    - 每次派发/重派前均终检主租约、冻结态、成员与项目权限；
    - accepted 回执保留 start_pending 与 start_deadline，仅在远端已确认 running 才转 busy；
    - 仅当事务内命中匹配热卡才条件更新 ephemeral 绑定；
    - 仅明确拒收（rc == 2）才原子回滚 queued，超时/断连保留 start_pending 待幂等对账。"""
    hid = str(res["host_id"])
    iid = res.get("instance_id")
    lid = str(res["lease_id"])
    aid = str(res["attempt_id"])
    jid = int(res["job_id"])
    proj = str(res["project"])
    jname = str(res["job_name"])
    lease_gen = int(res["gen"])
    payload = dict(res["payload"])
    if iid and not payload.get("instance_id"):
        payload["instance_id"] = iid

    pre_ok, pre_why = _verify_start_dispatch_preconditions(pid, hid, iid, lid, aid, jid, proj, lease_gen, now)
    if not pre_ok:
        if pre_why in ("frozen", "standby"):
            return {"ok": False, "deferred_frozen": True, "reason": pre_why, "attempt_id": aid}
        if pre_why in ("member_revoked", "project_archived"):
            with DB.colab_write_tx("作废已失权的 Colab 热卡待启动预约") as conn:
                conn.execute("UPDATE colab_attempts SET status = 'killed', rc = 143, end_ts = ? WHERE attempt_id = ? AND status = 'running'", (now, aid))
                conn.execute("UPDATE colab_leases SET state = 'released', released_at = ? WHERE lease_id = ? AND state = 'active'", (now, lid))
                conn.execute("UPDATE colab_jobs SET status = 'killed', rc = 143, end_ts = ?, updated_at = ? WHERE job_id = ? AND current_attempt_id = ?", (now, now, jid, aid))
                prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
                if prow is not None:
                    pstate = _json_loads_dict(prow[9])
                    grab = _norm_colab_grab(pstate.get("grab"))
                    for c in (grab.get("warm_cards") or {}).values():
                        if isinstance(c, dict) and c.get("state") == "start_pending" and _card_matches_pool_lease_identity(c, hid=hid, iid=iid, pl_aid=aid, pl_lid=lid, pl_gen=lease_gen):
                            c["state"] = "warm_idle"
                            c["job_id"] = None
                            c["attempt_id"] = None
                            c.pop("start_op_payload", None)
                            c.pop("start_deadline", None)
                            c["idle_since"] = round(now, 3)
                            _save_grab_in_tx(conn, pid, pstate, grab, now)
                            break
                DB.colab_bump_gen(conn)
        return {"ok": False, "aborted": True, "reason": pre_why, "attempt_id": aid}

    try:
        if dispatch_fn is not None:
            ack = dispatch_fn(hid, "pool_lease_start", payload)
        else:
            eh = ep_host or _online_pool_agent_host(hid, iid, t=now)
            if eh is None:
                ack = {"ok": False, "rc": 255, "error": f"热卡 {hid} 当前离线（执行结果未知，等待对账）"}
            else:
                from . import link as LK
                ack = LK.link_for(eh).op("pool_lease_start", payload)
    except Exception as exc:  # noqa: BLE001
        ack = {"ok": False, "rc": 255, "error": str(exc)}

    if isinstance(ack, Mapping) and ack.get("ok"):
        ack_d = ack.get("data") if isinstance(ack.get("data"), Mapping) else {}
        ack_wd = str(ack_d.get("work_dir") or "").strip()
        ack_jn = str(ack_d.get("jobs_name") or "").strip()
        ack_running = str(ack_d.get("warm_state") or "") == "busy" and str(ack_d.get("stage") or "") == "running"
        matched_card = False
        with DB.colab_write_tx("确认 Colab 热卡租约启动回执") as conn:
            if ack_wd or ack_jn:
                arow = conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (aid,)).fetchone()
                if arow is not None:
                    am = _json_loads_dict(arow[0])
                    am_chg = False
                    if ack_wd and am.get("work_dir") != ack_wd:
                        am["work_dir"] = ack_wd
                        am_chg = True
                    if ack_jn and am.get("jobs_name") != ack_jn:
                        am["jobs_name"] = ack_jn
                        am_chg = True
                    if am_chg:
                        conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (_json_dumps(am), aid))
            prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if prow is not None:
                pstate = _json_loads_dict(prow[9])
                grab = _norm_colab_grab(pstate.get("grab"))
                for c in (grab.get("warm_cards") or {}).values():
                    if (
                        isinstance(c, dict)
                        and c.get("state") == "start_pending"
                        and _card_matches_pool_lease_identity(c, hid=hid, iid=iid, pl_aid=aid, pl_lid=lid, pl_gen=lease_gen)
                    ):
                        matched_card = True
                        if ack_running:
                            c["state"] = "busy"
                            c["warm_agent_ready"] = True
                            c.pop("start_op_payload", None)
                            c.pop("start_deadline", None)
                            c.pop("start_accepted_at", None)
                        else:
                            # P0-E：仅 accepted 尚未确认 worker 运行，保留 start_pending 与 start_deadline 直到 running 确认
                            c["start_accepted_at"] = round(now, 3)
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
                        break
        # P1-D：仅在事务内精确命中待启动热卡时才条件更新 ephemeral 绑定，杜绝迟到 ACK 错绑
        if matched_card:
            from . import ephemeral as EP
            EP.sync_pool_attempt_binding(
                hid, iid, job_id=jid, attempt_id=aid, materialized_job=jname,
                project=proj, lease_id=lid, clear_stale_jobs=True,
            )
        return {
            "ok": True, "pool_id": pid, "host_id": hid, "lease_id": lid, "attempt_id": aid,
            "job_id": jid, "project": proj, "job_name": jname, "gen": lease_gen,
            "confirmed_running": ack_running, "ack": dict(ack),
        }

    # 仅当远端 Agent 明确前置拒收且带 unexecuted=True 证明任务从未执行才回滚 queued；
    # 代次落后（gen <= _lease_gen）或缺少未执行证明的 rc == 2 绝不回排，一律隔离至 reconcile_hold 待对账（防 ACK 丢失 + 自主超时重跑）
    ack_data = ack.get("data") if (isinstance(ack, Mapping) and isinstance(ack.get("data"), Mapping)) else {}
    explicit_unexecuted = (
        isinstance(ack, Mapping)
        and ack.get("ok") is False
        and ack.get("rc") == 2
        and ack_data.get("unexecuted") is True
    )
    ambiguous_rc2 = (
        isinstance(ack, Mapping)
        and ack.get("ok") is False
        and ack.get("rc") == 2
        and not explicit_unexecuted
    )
    err_msg = str((ack.get("error") if isinstance(ack, Mapping) else None) or "pool_lease_start 派发失败")
    if explicit_unexecuted:
        with DB.colab_write_tx("回滚远端明确未执行的 Colab 热卡租约启动") as conn:
            prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            card_hit = False
            if prow is not None:
                pstate = _json_loads_dict(prow[9])
                grab = _norm_colab_grab(pstate.get("grab"))
                for c in (grab.get("warm_cards") or {}).values():
                    if isinstance(c, dict) and c.get("state") == "start_pending" and _card_matches_pool_lease_identity(c, hid=hid, iid=iid, pl_aid=aid, pl_lid=lid, pl_gen=lease_gen):
                        card_hit = True
                        c["state"] = "warm_idle"
                        c["job_id"] = None
                        c["attempt_id"] = None
                        c.pop("start_op_payload", None)
                        c.pop("start_deadline", None)
                        c.pop("start_accepted_at", None)
                        c["idle_since"] = round(now, 3)
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
                        break
            if card_hit:
                conn.execute("UPDATE colab_attempts SET status = 'killed', rc = -1, end_ts = ? WHERE attempt_id = ? AND status = 'running'", (now, aid))
                conn.execute("UPDATE colab_leases SET state = 'released', released_at = ? WHERE lease_id = ? AND state = 'active'", (now, lid))
                conn.execute(
                    "UPDATE colab_jobs SET status = 'queued', current_attempt_id = NULL, last_host = NULL, start_ts = NULL, updated_at = ? "
                    "WHERE job_id = ? AND current_attempt_id = ? AND status = 'running'",
                    (now, jid, aid),
                )
            DB.colab_bump_gen(conn)
        return {"ok": False, "rolled_back": card_hit, "error": err_msg, "attempt_id": aid}
    if ambiguous_rc2:
        with DB.colab_write_tx("代次落后或结果未明拒收，转入 reconcile_hold 隔离对账") as conn:
            prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if prow is not None:
                pstate = _json_loads_dict(prow[9])
                grab = _norm_colab_grab(pstate.get("grab"))
                for c in (grab.get("warm_cards") or {}).values():
                    if isinstance(c, dict) and c.get("state") == "start_pending" and _card_matches_pool_lease_identity(c, hid=hid, iid=iid, pl_aid=aid, pl_lid=lid, pl_gen=lease_gen):
                        c["state"] = "reconcile_hold"
                        c["hold_from"] = "stale_gen_reject"
                        c["reconcile_reason"] = f"重派启动遇代次落后或未证明未执行拒收（{err_msg}），已隔离防重复执行"
                        c.pop("start_op_payload", None)
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
                        break
        return {
            "ok": False, "rolled_back": False, "reconcile_hold": True, "pending_reconcile": True,
            "error": err_msg, "pool_id": pid, "host_id": hid, "lease_id": lid,
            "attempt_id": aid, "job_id": jid, "gen": lease_gen,
        }
    return {
        "ok": False, "pending_reconcile": True, "error": err_msg,
        "pool_id": pid, "host_id": hid, "lease_id": lid, "attempt_id": aid, "job_id": jid, "gen": lease_gen,
    }


def dispatch_pool_lease_start(
    pool_id: str,
    host_id: str,
    job_id: int,
    *,
    t: float | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """在已在线的 Colab 池热卡上原地派发下一任务租约（#1171 / P0-01 / P0-04）。"""
    LS.need("派发 Colab 池热卡租约")
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    hid = str(host_id or "").strip()
    if not hid:
        raise ColabPoolError(400, "缺少目标热卡 host_id")
    now = util.now() if t is None else float(t)
    ep_host = _online_pool_agent_host(hid, t=now) if dispatch_fn is None else None
    if dispatch_fn is None and ep_host is None:
        raise ColabPoolError(409, f"Colab 池热卡 {hid} 当前未在线，无法原地派发 pool_lease_start")
    board_jobs = _prefetch_board_deps_for_pool(pid, now)

    res_bound: dict[str, Any] = {}
    with PJ._reg_locked():
        _expire_stale_leases_committed(pid, now)
        with DB.colab_write_tx("原子签发 Colab 热卡复用租约") as conn:
            prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if prow is None:
                raise ColabPoolError(404, f"找不到 Colab 池 {pid}")
            pstate = _json_loads_dict(prow[9])
            grab = _norm_colab_grab(pstate.get("grab"))
            if grab.get("lease_frozen"):
                raise ColabPoolError(409, f"Colab 池 {pid} 处于切主冻结态，禁止派发新租约")
            card = next(
                (c for c in (grab.get("warm_cards") or {}).values() if isinstance(c, dict) and str(c.get("host_id") or "") == hid),
                None,
            )
            if card is None:
                # 兼容尚未写入 warm_cards 的独立测试热卡
                card = {
                    "session_name": hid, "host_id": hid,
                    "instance_id": str(ep_host.get("instance_id") or f"inst-{hid}") if ep_host else f"inst-{hid}",
                    "accel": str(ep_host.get("accel") or "CPU") if ep_host else "CPU",
                    "high_mem": False, "state": "warm_idle", "lease_gen": 0,
                }
                grab.setdefault("warm_cards", {})[hid] = card
            elif card.get("state") != "warm_idle":
                raise ColabPoolError(409, f"热卡 {hid} 当前处于 {card.get('state')}，禁止派发新租约")
            jrow = conn.execute(
                "SELECT j.job_id, j.queue_id, j.project, q.jobs_name, j.name, j.line, j.cmd, j.submitted_by, "
                "j.created_at, j.pos, j.est_min, j.hints_json, q.par, j.status "
                "FROM colab_jobs j JOIN colab_queues q ON j.queue_id = q.queue_id "
                "WHERE j.job_id = ? AND j.pool_id = ?",
                (int(job_id), pid),
            ).fetchone()
            if jrow is None:
                raise ColabPoolError(404, f"Colab 池 {pid} 中找不到任务 job_id={job_id}")
            if str(jrow[13]) != "queued":
                raise ColabPoolError(409, f"任务 {jrow[4]} 当前状态为 {jrow[13]}，无法热卡复用启动")
            job = _row_to_sched_job(jrow[:13], pid)
            res_bound = _reserve_online_warm_card_reuse_in_tx(
                conn, pid, card, job, grab, now, ep_host=ep_host, board_jobs=board_jobs,
            )
            if not res_bound.get("bound"):
                raise ColabPoolError(409, str(res_bound.get("reason") or f"热卡 {hid} 无法派发任务 {job['job_name']}"))
            _save_grab_in_tx(conn, pid, pstate, grab, now)

    disp = _dispatch_reserved_pool_lease_start(pid, res_bound, now, ep_host=ep_host, dispatch_fn=dispatch_fn)
    if not disp.get("ok"):
        if disp.get("rolled_back"):
            raise ColabPoolError(409, f"热卡 {hid} 拒收租约并已回滚：{disp.get('error')}")
        # ACK 超时/执行结果未知：绝不回滚为 queued，返回 pending_reconcile 等待幂等重试与对账（P0-04）
        return disp
    return disp


def dispatch_pool_lease_reset(
    pool_id: str,
    host_id: str,
    *,
    lease_id: str = "",
    attempt_id: str = "",
    gen: int | None = None,
    release: bool = False,
    reason: str = "",
    who: str = "system",
    t: float | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """向在线 Colab 池热卡派发 pool_lease_reset（停进程组、显存归零核查、清理租约目录、转 warm_idle 或释放，#1171）。"""
    LS.need("重置 Colab 池热卡")
    pid = canonical_pool_id(pool_id)
    hid = str(host_id or "").strip()
    if not hid:
        raise ColabPoolError(400, "缺少目标热卡 host_id")
    eff_gen = int(gen) if isinstance(gen, int) and not isinstance(gen, bool) and gen > 0 else 1
    payload = {
        "pool_id": pid,
        "lease_id": str(lease_id or ""),
        "attempt_id": str(attempt_id or ""),
        "gen": eff_gen,
        "release": bool(release),
        "reason": str(reason or ""),
        "who": str(who or "system"),
    }
    if dispatch_fn is not None:
        return dict(dispatch_fn(hid, "pool_lease_reset", payload))
    ep_host = _online_pool_agent_host(hid, t=t)
    if ep_host is None:
        raise ColabPoolError(409, f"Colab 池热卡 {hid} 当前未在线，无法派发 pool_lease_reset")
    from . import link as LK
    return dict(LK.link_for(ep_host).op("pool_lease_reset", payload))


def check_cu_budgets(
    pool_id: str | None = None,
    *,
    t: float | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
    stop_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Colab 池运行期 max_cu 预算保护看门狗（#1171 / P1-H / P1-I / P2-D）：
    - 按池批量 GROUP BY 汇总账本消除 N+1；批量刷新实例实测与同规格观测速率（复用 ephemeral.effective_cu_rate）；
    - 首次预算止损仅从 running 原子迁移，绝不覆盖已有手工 stopping 的 --requeue/--release 意图；
    - 区分 budget_stop_accepted（已受理）与 budget_stop_confirmed（已清理收敛），未收敛前持续重试。"""
    if not LS.primary():
        return {"ok": True, "skipped": "standby", "stopped": []}
    ensure_migrated()
    now = util.now() if t is None else float(t)
    triggered: list[dict[str, Any]] = []
    from . import ephemeral as EP

    ep_by_hid: dict[str, dict[str, Any]] = {}
    obs_rates_by_accel: dict[str, float] = {}
    try:
        for eh in EP.active_agent_hosts(t=now):
            ehid = str(eh.get("id") or eh.get("host_id") or "").strip()
            if not ehid:
                continue
            erec = load_json(EP._file(ehid), None)
            if isinstance(erec, dict):
                ep_by_hid[ehid] = erec
                e_acc = str(erec.get("accel") or "").strip()
                e_rt = erec.get("cu_rate")
                if e_acc and isinstance(e_rt, (int, float)) and not isinstance(e_rt, bool) and float(e_rt) > 0:
                    obs_rates_by_accel[_ACCEL_CANON.get(e_acc.lower(), e_acc.upper())] = float(e_rt)
    except Exception:  # noqa: BLE001
        pass

    with DB.colab_read_conn() as conn:
        if conn is None:
            return {"ok": True, "stopped": []}
        pids = [canonical_pool_id(pool_id)] if pool_id else [str(r[0]) for r in conn.execute("SELECT pool_id FROM colab_pools").fetchall()]
        candidates: list[dict[str, Any]] = []
        for pid in pids:
            def_tm, def_cu, _ = _pool_defaults_in_conn(conn, pid)
            prow_p = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
            pstate_p = _json_loads_dict(prow_p[0]) if prow_p is not None else {}
            grab_p = _norm_colab_grab(pstate_p.get("grab"))
            card_accel_by_hid: dict[str, str] = {
                str(c.get("host_id") or ""): str(c.get("accel") or "")
                for c in (grab_p.get("warm_cards") or {}).values()
                if isinstance(c, Mapping) and c.get("host_id") and c.get("accel")
            }
            pool_obs = dict(obs_rates_by_accel)
            for l_acc_r in conn.execute(
                "SELECT a.meta_json, l.rate_est FROM colab_cu_ledger l "
                "JOIN colab_attempts a ON l.attempt_id = a.attempt_id "
                "WHERE l.pool_id = ? AND l.rate_est IS NOT NULL AND l.rate_est > 0 ORDER BY l.t1 DESC LIMIT 20",
                (pid,),
            ).fetchall():
                lm = _json_loads_dict(l_acc_r[0])
                la = str(lm.get("accel") or "").strip()
                if la:
                    ck = _ACCEL_CANON.get(la.lower(), la.upper())
                    pool_obs.setdefault(ck, float(l_acc_r[1]))

            rows = conn.execute(
                "SELECT a.attempt_id, a.job_id, a.project, a.jobs_name, a.job_name, a.host_id, a.instance_id, "
                "a.submitted_by, a.start_ts, a.status, a.meta_json, j.hints_json "
                "FROM colab_attempts a LEFT JOIN colab_jobs j ON a.job_id = j.job_id "
                "WHERE a.pool_id = ? AND a.status IN ('running', 'stopping')",
                (pid,),
            ).fetchall()
            if not rows:
                continue
            active_aids = [str(r[0]) for r in rows]
            ph_a = ",".join("?" for _ in active_aids)
            led_by_aid: dict[str, float] = {
                str(r[0]): float(r[1] or 0.0)
                for r in conn.execute(
                    f"SELECT attempt_id, COALESCE(SUM(cu), 0.0) FROM colab_cu_ledger WHERE attempt_id IN ({ph_a}) GROUP BY attempt_id",
                    active_aids,
                ).fetchall()
                if r[0] is not None
            }
            for aid, jid, proj, qj, jname, hid, iid, sub, st0, a_st, am_s, jh_s in rows:
                aid_s = str(aid)
                am = _json_loads_dict(am_s)
                jh = _json_loads_dict(jh_s)
                if str(a_st) == "stopping":
                    if not am.get("budget_stopped") or am.get("budget_stop_confirmed"):
                        continue
                    max_cu_f = float(am.get("max_cu") or 0.0)
                    est_cu = float(am.get("budget_est_cu") or 0.0)
                    cu_r_v = am.get("cu_rate")
                    candidates.append({
                        "pool_id": pid, "attempt_id": aid_s, "job_id": jid,
                        "project": str(proj or ""), "jobs_name": str(qj or ""), "job_name": str(jname or ""),
                        "host_id": str(hid or ""), "instance_id": str(iid or "") or None,
                        "submitted_by": str(sub or colab_pool_owner(pid) or ""),
                        "max_cu": max_cu_f, "est_cu": round(est_cu, 4), "cu_rate": cu_r_v, "retry": True,
                    })
                    continue
                max_cu = am.get("max_cu")
                if not (isinstance(max_cu, (int, float)) and not isinstance(max_cu, bool) and float(max_cu) > 0):
                    _, max_cu = _effective_job_limits(jh, default_timeout_min=def_tm, default_max_cu=def_cu)
                if not max_cu:
                    continue
                max_cu_f = float(max_cu)
                hid_s = str(hid or "")
                ep_r = ep_by_hid.get(hid_s) or {}
                eff_acc = str(am.get("accel") or ep_r.get("accel") or card_accel_by_hid.get(hid_s) or "").strip() or None
                eff_acc_k = _ACCEL_CANON.get(eff_acc.lower(), eff_acc.upper()) if eff_acc else None
                live_rt = ep_r.get("cu_rate") if (not iid or not ep_r.get("instance_id") or str(ep_r.get("instance_id")) == str(iid)) else None
                live_ok = float(live_rt) if (isinstance(live_rt, (int, float)) and not isinstance(live_rt, bool) and float(live_rt) > 0) else None
                obs_rt = pool_obs.get(eff_acc_k) if eff_acc_k else None
                stored_live = am.get("cu_rate") if am.get("cu_rate_source") == "live" else None
                # P1-H：优先使用实时实测速率 -> 已确认实时速率 -> 池同规格实测速率 -> 静态初始估算
                cu_r, _ = _resolve_effective_cu_rate(
                    eff_acc,
                    cu_rate=live_ok or stored_live or obs_rt or am.get("cu_rate") or am.get("rate_delta"),
                    rate_delta=obs_rt,
                )
                led_cu = led_by_aid.get(aid_s, 0.0)
                elapsed_h = max(0.0, (now - float(st0 or now)) / 3600.0)
                est_cu = max(led_cu, elapsed_h * cu_r) if (cu_r is not None and cu_r > 0) else led_cu
                margin = min(max_cu_f * 0.05, (cu_r * (60.0 / 3600.0)) if (cu_r is not None and cu_r > 0) else 0.0)
                if est_cu >= max(0.0, max_cu_f - margin):
                    candidates.append({
                        "pool_id": pid, "attempt_id": aid_s, "job_id": jid,
                        "project": str(proj or ""), "jobs_name": str(qj or ""), "job_name": str(jname or ""),
                        "host_id": hid_s, "instance_id": str(iid or "") or None,
                        "submitted_by": str(sub or colab_pool_owner(pid) or ""),
                        "max_cu": max_cu_f, "est_cu": round(est_cu, 4), "cu_rate": cu_r, "retry": False,
                    })

    for cand in candidates:
        aid = cand["attempt_id"]
        pid = cand["pool_id"]
        hid = cand["host_id"]
        iid = cand["instance_id"]
        lid = ""
        reset_gen = 1
        first_trigger = False
        proceed_dispatch = False
        with DB.colab_write_tx("CAS 登记 Colab 任务 max_cu 预算止损") as conn:
            ar = conn.execute(
                "SELECT meta_json, status, job_id FROM colab_attempts "
                "WHERE attempt_id = ? AND COALESCE(instance_id, '') = COALESCE(?, '')",
                (aid, iid),
            ).fetchone()
            if ar is None:
                continue
            cur_st = str(ar[1] or "")
            am = _json_loads_dict(ar[0])
            if cur_st == "stopping":
                if not am.get("budget_stopped") or am.get("budget_stop_confirmed"):
                    continue
                first_trigger = False
                proceed_dispatch = True
            elif cur_st == "running":
                first_trigger = True
                am["budget_stopped"] = True
                am["budget_stop_accepted"] = False
                am["budget_stop_confirmed"] = False
                am["budget_est_cu"] = cand["est_cu"]
                am["max_cu"] = cand["max_cu"]
                if cand.get("cu_rate") is not None:
                    am["cu_rate"] = cand["cu_rate"]
                am["budget_stopped_at"] = round(now, 3)
                am["kill_requested"] = True
                am["kill_stage"] = am.get("kill_stage") or "accepted"
                am["kill_release"] = False
                cur_u = conn.execute(
                    "UPDATE colab_attempts SET status = 'stopping', meta_json = ? "
                    "WHERE attempt_id = ? AND status = 'running'",
                    (_json_dumps(am), aid),
                )
                if cur_u.rowcount != 1:
                    continue
                if ar[2] is not None:
                    conn.execute(
                        "UPDATE colab_jobs SET status = 'stopping', requeue_on_stop = 0, updated_at = ? "
                        "WHERE job_id = ? AND current_attempt_id = ? AND status = 'running'",
                        (now, int(ar[2]), aid),
                    )
                conn.execute(
                    "UPDATE colab_leases SET state = 'releasing', heartbeat_at = ? "
                    "WHERE attempt_id = ? AND state = 'active'",
                    (now, aid),
                )
                proceed_dispatch = True
            else:
                continue

            lr = conn.execute("SELECT lease_id FROM colab_leases WHERE attempt_id = ? LIMIT 1", (aid,)).fetchone()
            lid = str(lr[0]) if lr is not None else f"lease-{aid}"
            prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if prow is not None and hid:
                pstate = _json_loads_dict(prow[9])
                grab = _norm_colab_grab(pstate.get("grab"))
                for c in (grab.get("warm_cards") or {}).values():
                    if (
                        isinstance(c, dict)
                        and str(c.get("host_id") or "") == hid
                        and (not iid or not c.get("instance_id") or str(c["instance_id"]) == iid)
                        and str(c.get("attempt_id") or c.get("reset_attempt_id") or "") in ("", aid)
                    ):
                        if c.get("reset_attempt_id") == aid and isinstance(c.get("reset_gen"), int):
                            reset_gen = int(c["reset_gen"])
                        else:
                            reset_gen = int(c.get("lease_gen") or 1) + 1
                            c["lease_gen"] = reset_gen
                            c["reset_attempt_id"] = aid
                            c["reset_lease_id"] = lid
                            c["reset_gen"] = reset_gen
                            c["reset_release"] = False
                            c["reset_since"] = round(now, 3)
                        if c.get("state") not in ("releasing", "draining_release"):
                            c["state"] = "resetting"
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
                        break
            DB.colab_bump_gen(conn)
        if not proceed_dispatch:
            continue

        if first_trigger:
            log_events([{
                "kind": "budget", "host": pid, "project": cand["project"], "job": cand["job_name"],
                "actor": "budget_watchdog",
                "msg": f"Colab 池 {pid} 任务 {cand['job_name']} 估算消耗 {cand['est_cu']:.2f} CU 接近上限 max_cu={cand['max_cu']:.2f}，触发预算保护提前止损（保卡停单）",
            }], now)

        reset_payload = {
            "pool_id": pid, "instance_id": iid, "lease_id": lid, "attempt_id": aid, "gen": reset_gen,
            "release": False, "reason": f"max_cu 预算止损（{cand['est_cu']:.2f}/{cand['max_cu']:.2f} CU）", "who": "budget_watchdog",
        }
        ack_ok = False
        cleaned_now = False
        err_s = ""
        try:
            if dispatch_fn is not None:
                r_res = dispatch_fn(hid, "pool_lease_reset", reset_payload)
            elif stop_fn is not None:
                r_res = stop_fn(hid, instance_id=iid, attempt_id=aid, who="budget_watchdog", t=now)
                r_res = {"ok": bool(isinstance(r_res, Mapping) and not r_res.get("error")), "data": {"stage": "cleaned" if (isinstance(r_res, Mapping) and r_res.get("confirmed")) else "accepted", "warm_state": "warm_idle"}}
            else:
                ep_h = _online_pool_agent_host(hid, iid, t=now)
                if ep_h is None:
                    r_res = {"ok": False, "error": f"实例 {hid} Agent 当前离线，留待下一轮重试"}
                else:
                    from . import link as LK
                    r_res = LK.link_for(ep_h).op("pool_lease_reset", reset_payload)
            if isinstance(r_res, Mapping) and r_res.get("ok"):
                ack_ok = True
                rd = r_res.get("data") if isinstance(r_res.get("data"), Mapping) else {}
                cleaned_now = str(rd.get("stage") or "") == "cleaned" and str(rd.get("warm_state") or "") == "warm_idle"
            else:
                err_s = str((r_res.get("error") if isinstance(r_res, Mapping) else None) or "预算止损派发未确认")
        except Exception as exc:  # noqa: BLE001
            err_s = str(exc)

        if ack_ok:
            with DB.colab_write_tx("记录预算止损受理与完成状态") as conn:
                ar2 = conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (aid,)).fetchone()
                if ar2 is not None:
                    am2 = _json_loads_dict(ar2[0])
                    am2["budget_stop_accepted"] = True
                    if cleaned_now:
                        am2["budget_stop_confirmed"] = True
                    conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (_json_dumps(am2), aid))
            if cleaned_now:
                record_attempt_finish(aid, status="killed", rc=143, t=now)
                with DB.colab_write_tx("预算止损同步收尾回收热卡") as conn:
                    _set_attempt_kill_stage_in_tx(conn, aid, "cleaned", release=False, now=now)
                    prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
                    if prow is not None and hid:
                        pstate = _json_loads_dict(prow[9])
                        grab = _norm_colab_grab(pstate.get("grab"))
                        for c in (grab.get("warm_cards") or {}).values():
                            if isinstance(c, dict) and str(c.get("host_id") or "") == hid and str(c.get("reset_attempt_id") or "") == aid:
                                c["state"] = "warm_idle"
                                c["warm_agent_ready"] = True
                                c["job_id"] = None
                                c["attempt_id"] = None
                                c.pop("reset_attempt_id", None)
                                c.pop("reset_lease_id", None)
                                c.pop("reset_gen", None)
                                c["idle_since"] = round(now, 3)
                                _save_grab_in_tx(conn, pid, pstate, grab, now)
                                break
            triggered.append({**cand, "kill_ok": True, "stage": "cleaned" if cleaned_now else "accepted", "status": "killed" if cleaned_now else "stopping"})
        else:
            triggered.append({**cand, "kill_ok": False, "error": err_s})
    return {"ok": True, "stopped": triggered}


def _select_next_colab_tier(
    targets: Sequence[dict[str, Any]],
    grab: Mapping[str, Any],
    now: float,
) -> tuple[int | None, dict[str, Any] | None, str | None]:
    """按有序 targets 跳过 400 不可用档位与 412 冷却档位，返回 (tier_1based, target, skip_reason)。"""
    inelig = grab.get("ineligible_tiers") if isinstance(grab.get("ineligible_tiers"), Mapping) else {}
    cool = grab.get("tier_cool") if isinstance(grab.get("tier_cool"), Mapping) else {}
    eligible_exists = False
    earliest_cool: float | None = None
    for idx, t in enumerate(targets, 1):
        tk = colab_tier_key(t)
        if tk in inelig:
            continue
        eligible_exists = True
        until = cool.get(tk)
        if isinstance(until, (int, float)) and now < float(until):
            if earliest_cool is None or float(until) < earliest_cool:
                earliest_cool = float(until)
            continue
        return idx, dict(t), None
    if not eligible_exists:
        return None, None, "all_ineligible"
    return None, None, f"cooling_until:{round(earliest_cool or now)}"


def _sample_fresh_for_destructive(
    grab: Mapping[str, Any],
    *,
    pid: str | None = None,
    sessions_ok: bool,
    sessions: Sequence[Mapping[str, Any]],
    sessions_ambiguous: bool,
    sample_key: str | None,
    sample_seq: int | None,
    provider_id: str | None,
    boot_id: str | None = None,
    observed_at: float | None,
    has_sample_identity: bool,
    allow_same_sample_key: str | None = None,
) -> tuple[bool, str]:
    """铁律 1 唯一破坏性采样守门函数（零旁路，合并落盘与进程内水位线）：
    任何会累计 missing_count、删除 releasing 热卡或解除 needs_reconcile 复位 waiting 的观测，
    必须同时满足：可信无歧义 + 携带稳定 sample_id 与 observed_at + 未曾消费 + 不早于全池单调水位线 last_observed_at / last_sample_seq（P0-Q01/P0-Q02/P0-Q03/P0-V03/P2-V01）。"""
    trustworthy, why = _sessions_snapshot_trustworthy(sessions_ok, sessions, ambiguous=sessions_ambiguous)
    if not trustworthy:
        return False, why or "sessions_untrustworthy"
    if not has_sample_identity or not str(sample_key or "").strip() or observed_at is None:
        return False, "missing_sample_identity"
    skey = str(sample_key).strip()
    is_same_pass = bool(allow_same_sample_key and skey == str(allow_same_sample_key).strip())
    if not is_same_pass and skey in (grab.get("consumed_samples") or []):
        return False, "duplicate_sample"
    mem = _mem_watermark(pid)
    prov_wm = _persisted_provider_watermark(pid)
    # 点 2（P0-N01）：三源合并水位（SQLite + 内存 + 持久化 Provider 状态文件）；若 prov_wm 正是当前刚入盘的同一采样则跳过自比
    prov_is_self = bool(prov_wm and prov_wm.get("sample_key") and str(prov_wm["sample_key"]) == skey)
    if not is_same_pass and not prov_is_self and prov_wm and skey in (prov_wm.get("seen_samples") or []):
        return False, "duplicate_sample"
    wm_sources = (grab, mem) if prov_is_self else (grab, mem, prov_wm)
    last_obs = max(
        (float(src.get("last_observed_at") or 0.0) for src in wm_sources if _same_sample_stream(src, provider_id, boot_id)),
        default=0.0,
    )
    if last_obs > 0.0 and float(observed_at) < last_obs:
        return False, "stale_observed_at"
    if not is_same_pass and sample_seq is not None and sample_seq > 0:
        for src in wm_sources:
            last_sseq = int(src.get("last_sample_seq") or 0)
            last_prov = str(src.get("last_sample_provider") or "").strip()
            last_boot = str(src.get("last_sample_boot") or "").strip()
            same_boot = not boot_id or not last_boot or str(boot_id) == last_boot
            if (
                last_sseq > 0
                and provider_id and last_prov and str(provider_id) == last_prov
                and same_boot
                and int(sample_seq) <= last_sseq
            ):
                return False, "stale_sample_seq"
    return True, "ok"


def _advance_sample_watermark_in_tx(
    grab: dict[str, Any],
    *,
    pid: str | None = None,
    snapshot_seq: int | None,
    sample_key: str | None,
    sample_seq: int | None,
    provider_id: str | None,
    boot_id: str | None = None,
    observed_at: float | None,
    has_sample_identity: bool,
) -> None:
    """推进全池单调采样水位线（落盘 + 进程内缓存同步更新；换新 boot_id 时重置同源时钟与序号流）。"""
    last_seq = int(grab.get("last_consumed_snapshot_seq") or 0)
    if snapshot_seq is not None and snapshot_seq > last_seq:
        grab["last_consumed_snapshot_seq"] = int(snapshot_seq)
    if not has_sample_identity:
        return
    same_stream = _same_sample_stream(grab, provider_id, boot_id)
    if observed_at is not None and (not same_stream or float(observed_at) > float(grab.get("last_observed_at") or 0.0)):
        grab["last_observed_at"] = round(float(observed_at), 6)
    if sample_seq is not None and sample_seq > 0:
        if not same_stream or int(sample_seq) > int(grab.get("last_sample_seq") or 0):
            grab["last_sample_seq"] = int(sample_seq)
    elif not same_stream:
        grab["last_sample_seq"] = 0
    if not same_stream or not grab.get("last_sample_provider"):
        if provider_id:
            grab["last_sample_provider"] = str(provider_id)
    if not same_stream or not grab.get("last_sample_boot"):
        if boot_id:
            grab["last_sample_boot"] = str(boot_id)
    skey = str(sample_key or "").strip()
    if skey:
        consumed = grab.setdefault("consumed_samples", [])
        if skey not in consumed:
            consumed.append(skey)
            if len(consumed) > 64:
                del consumed[:-64]
    _update_mem_watermark(
        pid,
        snapshot_seq=snapshot_seq,
        observed_at=observed_at,
        sample_seq=sample_seq,
        provider_id=provider_id,
        boot_id=boot_id,
    )


def _sync_warm_cards_from_sessions(
    grab: dict[str, Any],
    sessions: Sequence[Mapping[str, Any]],
    now: float,
    *,
    pid: str | None = None,
    sessions_ok: bool = True,
    sessions_ambiguous: bool = False,
    snapshot_seq: int | None = None,
    sample_key: str | None = None,
    sample_seq: int | None = None,
    provider_id: str | None = None,
    boot_id: str | None = None,
    observed_at: float | None = None,
    has_sample_identity: bool | None = None,
    from_reconciled: bool = True,
    defer_watermark: bool = False,
) -> tuple[list[dict[str, Any]], bool, list[dict[str, Any]]]:
    """根据 Provider 上报的真实 sessions 列表同步 warm_cards（铁律 1 零旁路守门 + 供给侧同源因果 + 稳定在线零 SQLite 写盘，P0-Q01/P0-Q03/P1-2/P2-V01）：
    - 仅带有效 sample_id + observed_at 且不早于单调水位线的新采样才允许累计 missing_count 或删除 releasing 卡；
    - releasing 热卡、新建热卡诞生界与 recently_stopped 墓碑全部采用供给侧同源基线 (boot_id, sample_seq, observed_at)，绝不与看板墙钟跨机比较；
    - 稳定在线心跳无卡片变化时仅更新进程内水位线缓存，绝不强制写库。"""
    if not sessions_ok:
        return [], False, []
    mem = _mem_watermark(pid)
    prov_wm = _persisted_provider_watermark(pid)
    skey = str(sample_key or "").strip()
    prov_is_self = bool(prov_wm and prov_wm.get("sample_key") and str(prov_wm["sample_key"]) == skey)
    last_seq = max(int(grab.get("last_consumed_snapshot_seq") or 0), int(mem.get("last_consumed_snapshot_seq") or 0))
    if snapshot_seq is not None and snapshot_seq > 0 and snapshot_seq <= last_seq:
        return [], False, []
    eff_has_id = bool(skey and observed_at is not None) if has_sample_identity is None else bool(has_sample_identity and skey and observed_at is not None)
    consumed = grab.setdefault("consumed_samples", [])
    if skey and (skey in consumed or (not prov_is_self and skey in (prov_wm.get("seen_samples") or []))):
        return [], False, []
    # 迟于同流三源单调水位线的旧采样（仅在同一 provider_id+boot_id 会话流内比 observed_at，跨重启换 boot_id 允许新时钟流，P0-N01/P1-2）
    wm_sources_s = (grab, mem) if prov_is_self else (grab, mem, prov_wm)
    last_obs = max(
        (float(src.get("last_observed_at") or 0.0) for src in wm_sources_s if _same_sample_stream(src, provider_id, boot_id)),
        default=0.0,
    )
    is_stale_obs = bool(observed_at is not None and last_obs > 0.0 and float(observed_at) < last_obs)
    if is_stale_obs:
        return [], False, []
    cur_sample_base = _norm_provider_baseline({
        "boot_id": boot_id,
        "sample_seq": sample_seq,
        "observed_at": observed_at,
    })
    warm = grab.setdefault("warm_cards", {})
    adopted_map = grab.setdefault("adopted_sessions", {})
    recently_stopped = grab.setdefault("recently_stopped", {})
    inflight_snames = {
        str((t.get("attempt") or {}).get("session_name") or "").strip()
        for t in (grab.get("tasks") or [])
        if isinstance(t, Mapping) and t.get("status") in ("submitting", "running", "needs_reconcile")
    }
    seen_names: set[str] = set()
    live_list: list[dict[str, Any]] = []
    changed = False
    for s in sessions:
        if not isinstance(s, Mapping):
            continue
        sname = str(s.get("name") or "").strip()
        if not sname or sname == "?":
            continue
        seen_names.add(sname)
        owned = is_pool_owned_session(sname, grab)
        acc = _ACCEL_CANON.get(str(s.get("accel") or "CPU").strip().lower(), str(s.get("accel") or "CPU"))
        hm = bool(s.get("high_mem"))
        live_list.append({
            "name": sname,
            "endpoint": str(s.get("endpoint") or ""),
            "accel": acc,
            "high_mem": hm,
            "managed": is_managed_session_name(sname),
            "adopted": sname in adopted_map,
            "owned": owned,
            "host_id": s.get("host_id"),
            "instance_id": s.get("instance_id"),
            "status": str(s.get("status") or "ACTIVE"),
        })
        if not owned:
            continue
        cur = warm.get(sname)
        if isinstance(cur, dict):
            ep_s = str(s.get("endpoint") or cur.get("endpoint") or "")
            if cur.get("endpoint") != ep_s or cur.get("accel") != acc or bool(cur.get("high_mem")) != hm:
                cur["endpoint"], cur["accel"], cur["high_mem"] = ep_s, acc, hm
                changed = True
            if cur.get("missing_count") or cur.get("missing_since") is not None:
                cur.pop("missing_count", None)
                cur.pop("missing_since", None)
                changed = True
            if s.get("host_id") and not cur.get("host_id"):
                cur["host_id"] = str(s["host_id"])
                changed = True
            if s.get("instance_id") and not cur.get("instance_id"):
                cur["instance_id"] = str(s["instance_id"])
                changed = True
            cur["last_seen"] = round(now, 3)
        elif sname not in inflight_snames:
            # 点 7（P1-V10 / P1-2）：命中已停会话墓碑且快照未严格晚于停卡同源供给侧基线时，严禁被停卡前迟到 sessions ACK 复活已删热卡
            stop_entry = recently_stopped.get(sname)
            if stop_entry is not None:
                if _has_provider_baseline(stop_entry):
                    if not _is_sample_after_provider_baseline(
                        stop_entry,
                        boot_id=boot_id,
                        sample_seq=sample_seq,
                        observed_at=observed_at,
                        reconciled=from_reconciled,
                    ):
                        continue
                elif not eff_has_id:
                    continue
                recently_stopped.pop(sname, None)
            new_card: dict[str, Any] = {
                "session_name": sname,
                "host_id": str(s.get("host_id") or _new_host_id_for_session(sname)),
                "instance_id": str(s.get("instance_id") or "") or None,
                "endpoint": str(s.get("endpoint") or ""),
                "accel": acc,
                "high_mem": hm,
                "state": "warm_idle",
                "adopted": sname in adopted_map,
                "adopted_by": (adopted_map.get(sname) or {}).get("adopted_by"),
                "created_at": round(now, 3),
                "first_idle_at": round(now, 3),
                "idle_since": round(now, 3),
                "last_seen": round(now, 3),
                "job_id": None,
                "attempt_id": None,
            }
            if _has_provider_baseline(cur_sample_base):
                new_card["created_prov_base"] = dict(cur_sample_base)
            warm[sname] = new_card
            changed = True

    gone_cards: list[dict[str, Any]] = []
    fresh_dest, _dest_why = _sample_fresh_for_destructive(
        grab,
        pid=pid,
        sessions_ok=sessions_ok,
        sessions=sessions,
        sessions_ambiguous=sessions_ambiguous,
        sample_key=skey or None,
        sample_seq=sample_seq,
        provider_id=provider_id,
        boot_id=boot_id,
        observed_at=observed_at,
        has_sample_identity=eff_has_id,
    )
    if fresh_dest:
        for gone in [k for k in list(warm.keys()) if k not in seen_names]:
            c = warm[gone]
            if not isinstance(c, dict):
                warm.pop(gone, None)
                changed = True
                continue
            # P1-2：按供给侧同源基线判断快照是否早于热卡诞生（绝不拿 observed_at 与看板 created_at 跨机比较）
            c_born_base = c.get("created_prov_base")
            if isinstance(c_born_base, Mapping) and _is_sample_before_provider_baseline(
                c_born_base,
                boot_id=boot_id,
                sample_seq=sample_seq,
                observed_at=observed_at,
            ):
                continue
            if c.get("state") == "releasing":
                # 铁律 1 + P1-2：releasing 热卡仅在严格晚于停卡供给侧同源基线 release_prov_base 的有效空快照才允许确认消失释放容量
                rel_base = c.get("release_prov_base") if isinstance(c.get("release_prov_base"), Mapping) else None
                if _has_provider_baseline(rel_base):
                    if not _is_sample_after_provider_baseline(
                        rel_base,
                        boot_id=boot_id,
                        sample_seq=sample_seq,
                        observed_at=observed_at,
                        reconciled=from_reconciled,
                    ):
                        continue
                popped = warm.pop(gone, None)
                adopted_map.pop(gone, None)
                _mark_session_stopped_in_tx(grab, gone, now, pid=pid, stop_base=cur_sample_base if _has_provider_baseline(cur_sample_base) else None)
                if isinstance(popped, dict):
                    _queue_cleanup_in_tx(grab, popped.get("host_id"), popped.get("instance_id"), now)
                    gone_cards.append(popped)
                changed = True
                continue
            mc = int(c.get("missing_count") or 0) + 1
            c["missing_count"] = mc
            if c.get("missing_since") is None:
                c["missing_since"] = round(now, 3)
            changed = True
            if mc >= 2 or (now - float(c["missing_since"])) >= 60.0:
                popped = warm.pop(gone, None)
                adopted_map.pop(gone, None)
                _mark_session_stopped_in_tx(grab, gone, now, pid=pid, stop_base=cur_sample_base if _has_provider_baseline(cur_sample_base) else None)
                if isinstance(popped, dict):
                    _queue_cleanup_in_tx(grab, popped.get("host_id"), popped.get("instance_id"), now)
                    gone_cards.append(popped)

    # 清单 13（P2-V01）：仅在已有实质变更时将水位线随事务落盘；稳定在线心跳零变化时仅更新进程内水位线缓存，零 SQLite 写盘
    if not defer_watermark and eff_has_id:
        if changed:
            _advance_sample_watermark_in_tx(
                grab,
                pid=pid,
                snapshot_seq=snapshot_seq,
                sample_key=skey or None,
                sample_seq=sample_seq,
                provider_id=provider_id,
                boot_id=boot_id,
                observed_at=observed_at,
                has_sample_identity=True,
            )
        else:
            _update_mem_watermark(
                pid,
                snapshot_seq=snapshot_seq,
                observed_at=observed_at,
                sample_seq=sample_seq,
                provider_id=provider_id,
                boot_id=boot_id,
            )
    return live_list, changed, gone_cards


def _inspect_orphaned_and_idle_cards_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    owner: str,
    idle_release_s: int,
    grab: dict[str, Any],
    now: float,
    *,
    prov_online: bool = True,
    events: list[dict[str, Any]],
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    pending_bindings: list[tuple[str, str | None, int | None, str | None, str | None]] | None = None,
    pending_finish_recs: list[tuple[str, str | None, dict[str, Any]]] | None = None,
    pending_lease_starts: list[dict[str, Any]] | None = None,
    pending_lease_resets: list[dict[str, Any]] | None = None,
) -> bool:
    """巡检 releasing 失败重试（P1-05）、draining_release / resetting / start_pending / reconcile_hold 收敛（#1171，独立于 Provider 在线状态执行）、
    launching 强凭证补交与超时收敛、401 失联空卡与空闲超时托管热卡。"""
    from . import ephemeral as EP
    from . import agent as AG

    warm = grab.get("warm_cards") or {}
    changed = False
    for sname, card in list(warm.items()):
        if not isinstance(card, dict) or not is_pool_owned_session(sname, grab):
            continue
        hid = str(card.get("host_id") or "")
        iid = str(card.get("instance_id") or "") or None
        st = str(card.get("state") or "")

        # 0) releasing 状态两阶段停卡重试恢复路径（P1-05/P2-N02）
        if st == "releasing":
            if prov_online:
                nxt_retry = float(card.get("next_stop_retry_at") or 0)
                if now >= nxt_retry:
                    _enter_releasing_in_tx(
                        pid, owner, sname, card, grab, now,
                        reason=str(card.get("release_reason") or "重试两阶段停卡确认"),
                        events=events,
                    )
                    changed = True
            continue

        # 0b) draining_release 状态：持续重派 reset(release=True)，严格核对匹配当前租约的 drained=True 才正常转 releasing；
        # 仅当截止超时或 Agent 已离线确需止损强停时记录 abnormal_release=True 与明确异常证据（P0-D / P1-F）
        if st == "draining_release":
            dl_rel = float(card.get("release_deadline") or 0)
            ep_rec = load_json(EP._file(hid), None) if hid else None
            pl_dr = ep_rec.get("pool_lease") if isinstance(ep_rec, Mapping) and isinstance(ep_rec.get("pool_lease"), Mapping) else None
            ep_drained = False
            if isinstance(ep_rec, Mapping) and pl_dr is not None and bool(ep_rec.get("drained") or pl_dr.get("drained")):
                pl_g_dr = pl_dr.get("lease_gen")
                ep_drained = _card_matches_pool_lease_identity(
                    card,
                    hid=hid,
                    iid=str(ep_rec.get("instance_id") or "") or None,
                    pl_aid=str(pl_dr.get("attempt_id") or ""),
                    pl_lid=str(pl_dr.get("lease_id") or ""),
                    pl_gen=int(pl_g_dr) if isinstance(pl_g_dr, int) and not isinstance(pl_g_dr, bool) else None,
                )
            ep_online = bool(hid and _online_pool_agent_host(hid, iid, t=now) is not None)
            if ep_drained:
                card["agent_drained"] = True
                card["abnormal_release"] = False
                if prov_online:
                    _enter_releasing_in_tx(
                        pid, owner, sname, card, grab, now,
                        reason=str(card.get("release_reason") or "Agent 已排空收敛，转入两阶段停卡"),
                        events=events,
                    )
                changed = True
            elif (dl_rel and now >= dl_rel) or (not ep_online and not card.get("sync_failed")):
                why_rel = str(card.get("release_reason") or "热卡收尾释放")
                why_abn = f"{why_rel}（Agent 未确认排空或已离线，按异常释放强制停卡止损）"
                card["agent_drained"] = False
                card["abnormal_release"] = True
                card["abnormal_release_at"] = round(now, 3)
                if prov_online:
                    _enter_releasing_in_tx(pid, owner, sname, card, grab, now, reason=why_abn, events=events)
                events.append({"kind": "release_abnormal", "host": pid, "project": str(card.get("project") or ""), "msg": f"Colab 池 {pid} 热卡 {sname} 异常强制释放：{why_abn}"})
                changed = True
            elif ep_online and pending_lease_resets is not None and not card.get("sync_failed"):
                pending_lease_resets.append({
                    "host_id": hid, "instance_id": iid,
                    "payload": {
                        "pool_id": pid,
                        "instance_id": iid,
                        "lease_id": str(card.get("reset_lease_id") or card.get("lease_id") or f"lease-{hid}"),
                        "attempt_id": str(card.get("reset_attempt_id") or card.get("attempt_id") or ""),
                        "gen": int(card.get("reset_gen") or card.get("lease_gen") or 1),
                        "release": True,
                        "reason": str(card.get("release_reason") or "重派两阶段释卡排空"),
                        "who": "scheduler",
                    },
                })
            continue

        # 0c) resetting 状态：若尚未收到 Agent cleaned，持续幂等重派 pool_lease_reset；超时 90s 转异常释放（P0-C / P1-F）
        if st == "resetting":
            rs_t = float(card.get("reset_since") or now)
            if (now - rs_t) >= 90.0:
                card["abnormal_release"] = True
                if prov_online:
                    _enter_releasing_in_tx(
                        pid, owner, sname, card, grab, now,
                        reason="热卡重置超时未收敛，按异常释放转入两阶段停卡防持续计费",
                        events=events,
                    )
                else:
                    card["state"] = "reconcile_hold"
                    card["hold_from"] = "reset_timeout"
                    card["reconcile_reason"] = "热卡重置超时且 Provider 离线，已隔离待对账"
                changed = True
            elif pending_lease_resets is not None and hid and _online_pool_agent_host(hid, iid, t=now) is not None:
                pending_lease_resets.append({
                    "host_id": hid, "instance_id": iid,
                    "payload": {
                        "pool_id": pid,
                        "instance_id": iid,
                        "lease_id": str(card.get("reset_lease_id") or card.get("lease_id") or f"lease-{hid}"),
                        "attempt_id": str(card.get("reset_attempt_id") or card.get("attempt_id") or ""),
                        "gen": int(card.get("reset_gen") or card.get("lease_gen") or 1),
                        "release": bool(card.get("reset_release")),
                        "reason": "重派热卡重置确保收敛",
                        "who": "scheduler",
                    },
                })
            continue

        # 0d) start_pending 状态：严格受控对账（P0-B / P0-E / P1-C / P1-D / P1-F）：
        # - 严禁依据旧代次 warm_idle 快照回排 queued；
        # - 切主冻结态严禁继续重派；
        # - 超过 start_deadline 仍无 running 或明确 start_failed_safe 证据时，进入 reconcile_hold 隔离对账防重复执行！
        if st == "start_pending":
            ep_rec = load_json(EP._file(hid), None) if hid else None
            pl_cur = ep_rec.get("pool_lease") if isinstance(ep_rec, Mapping) and isinstance(ep_rec.get("pool_lease"), Mapping) else None
            cur_gen = int(card.get("lease_gen") or 0)
            if pl_cur is not None and (not iid or ep_rec.get("instance_id") == iid):
                pl_gen = pl_cur.get("lease_gen")
                if (
                    isinstance(pl_gen, int) and pl_gen == cur_gen
                    and pl_cur.get("warm_state") == "busy"
                    and pl_cur.get("stage") == "running"
                    and pl_cur.get("attempt_id") == card.get("attempt_id")
                    and pl_cur.get("lease_id") == card.get("lease_id")
                ):
                    card["state"] = "busy"
                    card["warm_agent_ready"] = True
                    card.pop("start_op_payload", None)
                    card.pop("start_deadline", None)
                    card.pop("start_accepted_at", None)
                    if pending_bindings is not None:
                        pending_bindings.append((hid, iid, card.get("job_id"), card.get("attempt_id"), card.get("job_name")))
                    changed = True
                    continue
            dl_sp = float(card.get("start_deadline") or 0)
            sop = card.get("start_op_payload") if isinstance(card.get("start_op_payload"), Mapping) else None
            if dl_sp and now >= dl_sp:
                card["state"] = "reconcile_hold"
                card["hold_from"] = "start_timeout"
                card["reconcile_reason"] = "热卡启动对账超时且结果未明，已隔离热卡与任务防重复执行（待 Agent 明确回报或实例停机确认）"
                card.pop("start_op_payload", None)
                events.append({"kind": "reconcile_hold", "host": pid, "project": str(card.get("project") or ""), "msg": f"Colab 池 {pid} 热卡 {sname} 启动超时未确认，已隔离对账防重复执行"})
                changed = True
            elif (
                not grab.get("lease_frozen")
                and pending_lease_starts is not None
                and sop is not None
                and hid
                and _online_pool_agent_host(hid, iid, t=now) is not None
            ):
                pending_lease_starts.append({
                    "bound": True, "warm_reuse": True, "pool_id": pid, "host_id": hid, "instance_id": iid,
                    "lease_id": str(card.get("lease_id") or ""), "attempt_id": str(card.get("attempt_id") or ""),
                    "job_id": int(card.get("job_id") or 0), "project": str(card.get("project") or ""),
                    "job_name": str(card.get("job_name") or ""), "gen": cur_gen, "payload": dict(sop),
                })
            continue

        # 0e) reconcile_hold 状态：按 hold_from 恢复收敛（P0-B / P1-F）：
        # - reset_timeout 在 Provider 恢复在线后立即转异常两阶段停卡防持续计费；
        # - start_timeout / start_uncertain 若快照中已出现四元组匹配的 busy/running 则恢复运行态。
        if st == "reconcile_hold":
            hf = str(card.get("hold_from") or "")
            if hf == "reset_timeout" and prov_online:
                card["abnormal_release"] = True
                card.pop("hold_from", None)
                card.pop("reconcile_reason", None)
                _enter_releasing_in_tx(
                    pid, owner, sname, card, grab, now,
                    reason="Provider 已恢复在线，重置超时隔离热卡转入两阶段停卡防持续计费",
                    events=events,
                )
                changed = True
            elif hf in ("start_timeout", "start_uncertain") and hid:
                ep_rec = load_json(EP._file(hid), None)
                pl_cur = ep_rec.get("pool_lease") if isinstance(ep_rec, Mapping) and isinstance(ep_rec.get("pool_lease"), Mapping) else None
                cur_gen = int(card.get("lease_gen") or 0)
                if (
                    pl_cur is not None
                    and (not iid or ep_rec.get("instance_id") == iid)
                    and isinstance(pl_cur.get("lease_gen"), int) and pl_cur.get("lease_gen") == cur_gen
                    and pl_cur.get("warm_state") == "busy"
                    and pl_cur.get("stage") == "running"
                    and pl_cur.get("attempt_id") == card.get("attempt_id")
                    and pl_cur.get("lease_id") == card.get("lease_id")
                ):
                    card["state"] = "busy"
                    card["warm_agent_ready"] = True
                    card.pop("hold_from", None)
                    card.pop("reconcile_reason", None)
                    card.pop("start_deadline", None)
                    if pending_bindings is not None:
                        pending_bindings.append((hid, iid, card.get("job_id"), card.get("attempt_id"), card.get("job_name")))
                    changed = True
            continue

        if not prov_online:
            continue

        # 1) launching 状态：切主冻结态严禁补交或强行释放（清单 6 / P1-V01）；未冻结时仅凭强凭证补交运行态并顺带恢复终态
        if st == "launching":
            if grab.get("lease_frozen"):
                continue
            ep_rec = load_json(EP._file(hid), None) if hid else None
            if _ephemeral_matches_launch_card(ep_rec, card):
                lop = str(card.get("launch_op_id") or f"sync-{hid}")
                com = _commit_launching_card_running_in_tx(conn, pid, owner, sname, card, grab, lop, now)
                if com.get("launched"):
                    if pending_bindings is not None:
                        pending_bindings.append((hid, iid, com.get("job_id"), com.get("attempt_id"), com.get("job_name")))
                    if pending_finish_recs is not None and isinstance(ep_rec, dict) and ep_rec.get("jobs"):
                        pending_finish_recs.append((hid, iid, dict(ep_rec)))
                changed = True
                continue
            dl = float(card.get("launch_deadline") or 0)
            if dl and now >= dl:
                if hid:
                    conn.execute(
                        "UPDATE colab_leases SET state = 'releasing' "
                        "WHERE pool_id = ? AND host_id = ? AND job_id IS NULL AND state = 'active'",
                        (pid, hid),
                    )
                _enter_releasing_in_tx(
                    pid, owner, sname, card, grab, now,
                    reason="启动统一 Agent 超时未上线，自动转入两阶段停卡止损",
                    events=events,
                )
                changed = True
            continue

        reason: str | None = None
        # P0-C：busy 热卡若关联 attempt 在 SQLite 已达终态，严禁跳过 reset 直跳 warm_idle！必须统一转 resetting 经 Agent 确认清理
        if st == "busy" and card.get("attempt_id"):
            ar = conn.execute(
                "SELECT status FROM colab_attempts WHERE attempt_id = ?",
                (str(card["attempt_id"]),),
            ).fetchone()
            if ar is not None and str(ar[0]) in ("done", "failed", "killed", "unknown"):
                r_meta = _mark_card_resetting_in_tx(conn, card, hid=hid, now=now, release=False)
                if pending_lease_resets is not None and hid and _online_pool_agent_host(hid, iid, t=now) is not None:
                    pending_lease_resets.append({
                        "host_id": hid, "instance_id": iid,
                        "payload": {
                            "pool_id": pid, "instance_id": iid, **r_meta,
                            "reason": "巡检发现任务已终态，重置热卡确认清理", "who": "scheduler",
                        },
                    })
                changed = True
                continue
        # 2) 检测 401 失联空卡、busy 卡缺失 ephemeral 关联自愈补写及终态补交（P1-R08/P1-V07）
        if hid:
            ep_rec = load_json(EP._file(hid), None)
            if isinstance(ep_rec, dict) and (not iid or ep_rec.get("instance_id") == iid):
                if st == "busy":
                    if pending_bindings is not None and (not ep_rec.get("pool_job_id") or not ep_rec.get("attempt_id")):
                        if card.get("job_id") and card.get("attempt_id"):
                            pending_bindings.append((hid, iid, card.get("job_id"), card.get("attempt_id"), ep_rec.get("materialized_job")))
                    # 清单 11（P1-V07）：busy 卡若 ephemeral 中已有 done/failed/killed 终态（如之前回调写盘后瞬断未回收），巡检自动补交终态
                    if pending_finish_recs is not None and any(
                        isinstance(j, Mapping) and str(j.get("status") or "") in ("done", "failed", "killed")
                        for j in (ep_rec.get("jobs") or [])
                    ):
                        pending_finish_recs.append((hid, iid, dict(ep_rec)))
                ep_st = str(ep_rec.get("state") or "")
                tok_missing = AG.token_info(hid) is None
                assigned_at = float(card.get("assigned_at") or card.get("created_at") or 0)
                past_launch_grace = (now - assigned_at) >= GRAB_LAUNCH_GRACE_S if assigned_at else True
                if ep_rec.get("want_stop") or ep_st == "releasing":
                    reason = "实例已请求停止，供给侧执行两阶段停卡确认"
                elif ep_st == "down" and not ep_rec.get("released"):
                    reason = "检测到已失联空卡仍在线烧 CU，自动停卡止损"
                elif tok_missing and past_launch_grace and st == "busy":
                    reason = "检测到实例 Agent 令牌已失效（401 失联空卡），自动停卡止损"

        # 3) 检测 warm_idle 空闲超时释放（无匹配此卡的待跑可调度任务且空闲超过 idle_release_s）
        if reason is None and st == "warm_idle":
            idle_since = card.get("idle_since")
            if isinstance(idle_since, (int, float)) and idle_release_s >= 0 and (now - float(idle_since)) >= float(idle_release_s):
                if _next_queued_job_in_conn(conn, pid, grab=grab, board_jobs=board_jobs, card=card, now=now) is None:
                    reason = f"热卡 {sname} 空闲满 {idle_release_s} 秒且无兼容待跑任务，自动释放止损"

        if reason is not None:
            _enter_releasing_in_tx(pid, owner, sname, card, grab, now, reason=reason, events=events)
            changed = True
    return changed


def _reconcile_task_with_sessions_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    owner: str,
    task: dict[str, Any],
    grab: dict[str, Any],
    sessions: Sequence[Mapping[str, Any]],
    now: float,
    *,
    sessions_ok: bool = True,
    sessions_ambiguous: bool = False,
    reconcile_op_id: str | None = None,
    attempt_op_id: str | None = None,
    inflight_ops: frozenset[str] | set[str] = frozenset(),
    sample_key: str | None = None,
    sample_seq: int | None = None,
    provider_id: str | None = None,
    boot_id: str | None = None,
    observed_at: float | None = None,
    has_sample_identity: bool = True,
    from_reconciled: bool = True,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    """根据只读 sessions 列表按代次、在途 op、统一采样守门与供给侧同源基线核对单条 needs_reconcile / submitting 任务，绝不重复开卡（P0-03/P0-N02/P0-V03/P1-2）。"""
    from . import agent as AG
    ts = round(now)
    att = task.get("attempt") if isinstance(task.get("attempt"), dict) else {}
    cur_att_op = str(att.get("op_id") or "").strip()
    sname = str(att.get("session_name") or "").strip()
    exp_rec_op = str(task.get("reconcile_op_id") or "").strip()

    # 校验对账回执绑定当前尝试代次：拒绝旧尝试/旧 reconcile_op_id 的迟到回执（P0-N02/P2-03）
    if attempt_op_id and cur_att_op and str(attempt_op_id) != cur_att_op:
        return {"action": "ignored_stale_reconcile", "task_id": task["id"], "found": False, "reason": "attempt_op_mismatch"}
    if reconcile_op_id and exp_rec_op and str(reconcile_op_id) != exp_rec_op:
        return {"action": "ignored_stale_reconcile", "task_id": task["id"], "found": False, "reason": "reconcile_op_mismatch"}

    found = next(
        (s for s in sessions if isinstance(s, Mapping) and str(s.get("name") or "").strip() == sname),
        None,
    ) if (sessions_ok and sname) else None
    if found is not None:
        acc = _ACCEL_CANON.get(str(found.get("accel") or "CPU").strip().lower(), str(found.get("accel") or "CPU"))
        hm = bool(found.get("high_mem"))
        cur_base = _norm_provider_baseline({"boot_id": boot_id, "sample_seq": sample_seq, "observed_at": observed_at})
        card_init: dict[str, Any] = {
            "session_name": sname,
            "host_id": _new_host_id_for_session(sname),
            "instance_id": f"inst-{secrets.token_hex(5)}",
            "endpoint": str(found.get("endpoint") or ""),
            "accel": acc,
            "high_mem": hm,
            "state": "warm_idle",
            "adopted": False,
            "created_at": round(now, 3),
            "first_idle_at": round(now, 3),
            "idle_since": round(now, 3),
            "last_seen": round(now, 3),
        }
        if _has_provider_baseline(cur_base):
            card_init["created_prov_base"] = cur_base
        card = grab.setdefault("warm_cards", {}).setdefault(sname, card_init)
        task.pop("reconcile_op_id", None)
        return _converge_allocated_session_in_tx(
            conn, pid, owner, task, grab, card, now, board_jobs=board_jobs, events=events, reconciled=True,
        )

    # 若供给侧仍在执行该笔 new（inflight_ops 含 cur_att_op），绝不可用空列表解除冻结（P0-N02）
    if cur_att_op and cur_att_op in inflight_ops:
        task["status"] = "needs_reconcile"
        task["updated_at"] = ts
        task["rev"] = int(task.get("rev") or 0) + 1
        task["last_note"] = f"供给侧仍在执行在途提交 {cur_att_op}，继续冻结 needs_reconcile 绝不重开"
        return {"action": "kept_reconcile", "task_id": task["id"], "found": False, "reason": "still_inflight"}

    # 清单 3（P0-V03）：复位 waiting 前完整调用唯一破坏性采样守门 _sample_fresh_for_destructive（含可信、sample_id、observed_at、sample_seq 与去重）
    fresh_ok, fresh_why = _sample_fresh_for_destructive(
        grab,
        pid=pid,
        sessions_ok=sessions_ok,
        sessions=sessions,
        sessions_ambiguous=sessions_ambiguous,
        sample_key=sample_key,
        sample_seq=sample_seq,
        provider_id=provider_id,
        boot_id=boot_id,
        observed_at=observed_at,
        has_sample_identity=has_sample_identity,
    )
    if not fresh_ok:
        if fresh_why in ("sessions_query_failed", "ambiguous_orphan_sessions"):
            task["status"] = "needs_reconcile"
            task["updated_at"] = ts
            task["rev"] = int(task.get("rev") or 0) + 1
            note = "供给侧 sessions 查询失败" if fresh_why == "sessions_query_failed" else "存在无本地名称（?）的远端孤儿会话"
            task["last_note"] = f"对账未通过（{note}），继续冻结 needs_reconcile 绝不重开"
        return {"action": "kept_reconcile", "task_id": task["id"], "found": False, "reason": fresh_why}

    # P1-2：彻底消除跨机墙钟比较！全量基于供给侧同源逻辑基线 (boot_id, sample_seq, observed_at) 与精准 reconcile_op_id 确权
    prov_base = att.get("prov_base") if isinstance(att.get("prov_base"), Mapping) else None
    has_base = _has_provider_baseline(prov_base)
    matched_rec_op = bool(reconcile_op_id and exp_rec_op and str(reconcile_op_id) == exp_rec_op)
    was_deliv = bool(
        att.get("last_delivered_at")
        or att.get("first_delivered_at")
        or (cur_att_op and AG.provider_op_was_delivered(pid, cur_att_op))
    )
    if has_base:
        if not _is_sample_after_provider_baseline(
            prov_base,
            boot_id=boot_id,
            sample_seq=sample_seq,
            observed_at=observed_at,
            reconciled=from_reconciled,
        ):
            return {"action": "kept_reconcile", "task_id": task["id"], "found": False, "reason": "stale_snapshot_before_submit_or_delivery"}
    elif was_deliv and not matched_rec_op:
        # 已投递但缺失供给侧基线：拒绝普通心跳解冻，等待精准 reconcile_op_id 现采回执或供给侧建立新基线
        return {"action": "kept_reconcile", "task_id": task["id"], "found": False, "reason": "stale_snapshot_before_submit_or_delivery"}

    # 完整可信快照确认不存在且非在途：先作废未领取的旧 new 指令（P0-R02），再安全重置回 waiting 并清理旧尝试取消标志（P1-N01）
    if cur_att_op:
        _queue_cancel_in_tx(grab, cur_att_op)
    task["status"] = "waiting"
    task.pop("reconcile_op_id", None)
    task.pop("cancel_requested", None)
    task.pop("cancel_op_id", None)
    task.pop("absorbed_by_session", None)
    task["rev"] = int(task.get("rev") or 0) + 1
    task["updated_at"] = ts
    task["last_note"] = f"只读核对 sessions 确认 {sname or '在途会话'} 未开出，已安全重置回守候"
    if isinstance(att, dict):
        att["submit_sent"] = False
        att["refused"] = True
        att["reconciled_at"] = ts
        att["reconcile_found"] = False
    events.append({
        "kind": "grab",
        "host": pid,
        "who": owner,
        "msg": f"Colab 池 {pid} 抢卡任务 {task['id']} 对账完成：未发现已开会话，已安全重置回守候",
    })
    return {"action": "reset_waiting", "task_id": task["id"], "found": False}


def _converge_allocated_session_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    owner: str,
    task: dict[str, Any],
    grab: dict[str, Any],
    card: dict[str, Any],
    now: float,
    *,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    events: list[dict[str, Any]],
    reconciled: bool = False,
) -> dict[str, Any]:
    """分配成功或对账发现已开卡后的统一收敛（切主冻结拦截 / 正常绑定 / 迟到分配转交 / 安全释卡，P1-N06/P2-N01）。"""
    ts = round(now)
    sname = str(card["session_name"])
    # 切主整池冻结态下，即使迟到分配或对账发现已开实例，也绝不自动生成新 launch_worker（P1-N06）
    if grab.get("lease_frozen"):
        task["status"] = "paused"
        task["updated_at"] = ts
        task["rev"] = int(task.get("rev") or 0) + 1
        task["last_note"] = f"主备切换已冻结整池，已登记会话 {sname} 等待池主核实解冻后再启动或释卡"
        events.append({
            "kind": "grab", "host": str(card.get("host_id") or pid), "who": owner,
            "msg": f"Colab 池 {pid} 处于切主冻结态，已暂存分配会话 {sname} 暂不自动拉起 worker",
        })
        return {"action": "frozen_held", "task_id": task["id"], "session_name": sname}

    orig_jid = task.get("job_id")
    cancel_req = bool(task.get("cancel_requested"))
    tid = str(task.get("id") or "")
    orig_job = (
        _job_schedulable_in_conn(
            conn, pid, int(orig_jid), grab=grab, exclude_task_id=tid, board_jobs=board_jobs, card=card, now=now,
        )
        if (not cancel_req and isinstance(orig_jid, int))
        else None
    )

    if orig_job is not None:
        bound = _reserve_warm_card_launch_in_tx(conn, pid, card, orig_job, grab, now, exclude_task_ids={tid})
        if bound.get("bound"):
            task["status"] = "done"
            task["done_at"] = ts
            task["updated_at"] = ts
            task["rev"] = int(task.get("rev") or 0) + 1
            task["err_count"] = 0
            task["last_err"] = None
            prefix = "对账确认已分配" if reconciled else "抢卡成功"
            task["last_note"] = f"{prefix}：会话 {sname}（{card.get('accel')}）已预约启动任务 {orig_job['job_name']}"
            events.append({
                "kind": "grab", "host": str(card.get("host_id") or pid), "who": orig_job["submitted_by"],
                "msg": f"Colab 池 {pid} {prefix} {sname}（{card.get('accel')}），正在启动任务 {orig_job['project']}/{orig_job['job_name']}",
            })
            return {"action": "launched", "task_id": task["id"], "session_name": sname, "job_id": orig_job["job_id"], **bound}

    other_job = _next_queued_job_in_conn(conn, pid, grab=grab, exclude_task_id=tid, board_jobs=board_jobs, card=card, now=now)
    if other_job is not None:
        bound = _reserve_warm_card_launch_in_tx(conn, pid, card, other_job, grab, now, exclude_task_ids={tid})
        if bound.get("bound"):
            task["status"] = "done"
            task["done_at"] = ts
            task["updated_at"] = ts
            task["rev"] = int(task.get("rev") or 0) + 1
            task["last_note"] = f"迟到分配 {sname} 已自动转交池内下一兼容任务 {other_job['project']}/{other_job['job_name']}"
            events.append({
                "kind": "grab", "host": str(card.get("host_id") or pid), "who": other_job["submitted_by"],
                "msg": f"Colab 池 {pid} 迟到分配 {sname} 转交任务 {other_job['project']}/{other_job['job_name']}",
            })
            return {"action": "reassigned", "task_id": task["id"], "session_name": sname, "job_id": other_job["job_id"], **bound}

    stop_op = _enter_releasing_in_tx(
        pid, owner, sname, card, grab, now,
        reason="迟到分配已无待跑兼容任务或并发已满，自动安全释卡",
        events=events,
    )
    task["status"] = "cancelled"
    task["done_at"] = ts
    task["updated_at"] = ts
    task["rev"] = int(task.get("rev") or 0) + 1
    task["last_note"] = f"原任务已被收编或池已满，迟到分配 {sname} 已自动安全释卡"
    return {"action": "released_late", "task_id": task["id"], "session_name": sname, "stop_op_id": stop_op}


def handle_grab_new_result(
    pool_id: str,
    op_id: str,
    result: Mapping[str, Any],
    *,
    t: float | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """处理供给侧对 `new` 抢卡指令的执行回执（幂等响应一致 + 事务化发件箱补刷 + 412/429/400/timeout/成功/迟到收敛/tripped 熔断，P0-02/P1-N04/P2-N01）。"""
    LS.need("处理 Colab 池抢卡回执")
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else float(t)
    ts = round(now)
    board_jobs = _prefetch_board_deps_for_pool(pid, now)
    events: list[dict[str, Any]] = []
    notify_msg: tuple[str, str] | None = None
    out: dict[str, Any] = {"ok": True, "pool_id": pid, "op_id": op_id}
    replayed_resp: dict[str, Any] | None = None

    with DB.colab_write_tx("处理 Colab 池抢卡回执") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            raise ColabPoolError(404, f"找不到 Colab 池 {pid}")
        owner = str(row[1])
        pstate = _json_loads_dict(row[9])
        grab = _norm_colab_grab(pstate.get("grab"))
        # 前置切主检测：新主即使首次 tick 尚未运行，收到迟到 new 回执也先冻结整池（P1-R04）
        _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=pid, owner=owner, events=events)
        if op_id and op_id in grab["processed_ops"]:
            cached = dict((grab["processed_ops"][op_id] or {}).get("result") or {})
            replayed_resp = {**cached, "ok": True, "pool_id": pid, "op_id": op_id, "idempotent_replay": True}
        else:
            task = next(
                (
                    x for x in grab["tasks"]
                    if isinstance(x.get("attempt"), Mapping) and str(x["attempt"].get("op_id") or "") == str(op_id)
                ),
                None,
            )
            if task is None:
                return {"ok": True, "pool_id": pid, "op_id": op_id, "ignored": True}
            if task.get("status") in FG.TERMINAL_STATUSES:
                res = {"ok": True, "pool_id": pid, "op_id": op_id, "ignored": True, "idempotent_replay": True}
                _record_processed_op(grab, op_id, "new", res, ts)
                _save_grab_in_tx(conn, pid, pstate, grab, now)
                replayed_resp = res
            else:
                att = task.setdefault("attempt", {})
                ok = bool(result.get("ok"))
                http_code = result.get("http_code")
                err_kind = str(result.get("error_kind") or "").strip().lower()
                detail = str(result.get("error") or result.get("detail") or "").strip()
                mt = task.get("matched_target") if isinstance(task.get("matched_target"), Mapping) else {}
                tk = colab_tier_key(mt) if mt else ""

                if ok:
                    sname = str(result.get("session_name") or att.get("session_name") or "").strip()
                    acc = _ACCEL_CANON.get(str(result.get("accel") or mt.get("accel") or "CPU").strip().lower(), str(mt.get("accel") or "CPU"))
                    hm = bool(result.get("high_mem", mt.get("high_mem", False)))
                    card_base = _ack_provider_baseline(pid, grab, result)
                    card: dict[str, Any] = {
                        "session_name": sname,
                        "host_id": _new_host_id_for_session(sname),
                        "instance_id": f"inst-{secrets.token_hex(5)}",
                        "endpoint": str(result.get("endpoint") or ""),
                        "accel": acc,
                        "high_mem": hm,
                        "state": "warm_idle",
                        "adopted": False,
                        "created_at": round(now, 3),
                        "first_idle_at": round(now, 3),
                        "idle_since": round(now, 3),
                        "last_seen": round(now, 3),
                    }
                    if _has_provider_baseline(card_base):
                        card["created_prov_base"] = card_base
                    grab.setdefault("warm_cards", {})[sname] = card
                    grab.get("recently_stopped", {}).pop(sname, None)
                    grab["rate_limit_streak"] = 0
                    grab["rate_limit_until"] = None
                    grab["error_streak"] = 0
                    conv = _converge_allocated_session_in_tx(
                        conn, pid, owner, task, grab, card, now, board_jobs=board_jobs, events=events,
                    )
                    out.update(conv)
                    out["op_id"] = op_id  # 保持顶层 op_id 与重放契约严格一致（P2-N01）
                elif http_code == 412 or err_kind == "capacity":
                    cool_s = int(result.get("cool_s") or GRAB_412_COOL_S)
                    if tk:
                        grab.setdefault("tier_cool", {})[tk] = ts + max(30, cool_s)
                    att["submit_sent"] = False
                    att["refused"] = True
                    task["status"] = "cancelled" if task.get("cancel_requested") else "waiting"
                    if task["status"] == "cancelled":
                        task["done_at"] = ts
                    task["matched_target"] = None
                    task["last_reason"] = "capacity_412"
                    task["last_note"] = f"档位 {tk or '目标'} 满卡/无余量（412），冷却 {cool_s} 秒后顺延/重试"
                    task["updated_at"] = ts
                    task["rev"] = int(task.get("rev") or 0) + 1
                    targets = _pool_effective_targets(row, grab)
                    next_tier, _, _ = _select_next_colab_tier(targets, grab, now)
                    if next_tier is not None and task["status"] == "waiting":
                        grab["next_check_at"] = ts
                    else:
                        FG.ensure_waiting_next_check(grab, now, rng=rng, force_recalc=True)
                    out.update(action="cooled_412", next_tier=next_tier)
                elif http_code == 429 or err_kind == "limited":
                    streak = int(grab.get("rate_limit_streak") or 0) + 1
                    grab["rate_limit_streak"] = streak
                    delay = FG.backoff_with_jitter(streak, base_s=GRAB_429_BASE_S, cap_s=GRAB_429_CAP_S, rng=rng)
                    grab["rate_limit_until"] = ts + delay
                    att["submit_sent"] = False
                    att["refused"] = True
                    task["status"] = "cancelled" if task.get("cancel_requested") else "waiting"
                    if task["status"] == "cancelled":
                        task["done_at"] = ts
                    task["matched_target"] = None
                    task["next_retry_at"] = ts + delay
                    task["last_reason"] = "limited_429"
                    task["last_note"] = f"触发 Colab 限流（429），指数退避 {delay} 秒后重试（第 {streak} 次）"
                    task["updated_at"] = ts
                    task["rev"] = int(task.get("rev") or 0) + 1
                    out.update(action="backoff_429", delay_s=delay, streak=streak)
                elif http_code == 400 or err_kind == "ineligible":
                    if tk:
                        grab.setdefault("ineligible_tiers", {})[tk] = {"at": ts, "reason": detail or "账号无该加速器订阅资格（400）"}
                    att["submit_sent"] = False
                    att["refused"] = True
                    targets = _pool_effective_targets(row, grab)
                    next_tier, _, skip_why = _select_next_colab_tier(targets, grab, now)
                    task["matched_target"] = None
                    task["last_reason"] = "ineligible_400"
                    if task.get("cancel_requested"):
                        task["status"] = "cancelled"
                        task["done_at"] = ts
                    elif skip_why == "all_ineligible":
                        task["status"] = "paused"
                        task["last_note"] = f"全部配置档位均无订阅资格（400，最后档位 {tk}），已暂停"
                    else:
                        task["status"] = "waiting"
                        task["last_note"] = f"档位 {tk} 无订阅资格（400），已跳过顺延下一档（第 {next_tier or '?'} 档）"
                        if next_tier is not None:
                            grab["next_check_at"] = ts
                    task["updated_at"] = ts
                    task["rev"] = int(task.get("rev") or 0) + 1
                    out.update(action="skipped_400", skipped_tier=tk, next_tier=next_tier)
                elif err_kind in ("timeout", "lost", "transient"):
                    task["status"] = "needs_reconcile"
                    task["last_reason"] = f"reconcile_{err_kind}"
                    task["last_note"] = f"分配回执异常（{detail or err_kind}），已冻结待只读核对 sessions，绝不重复开卡"
                    task["updated_at"] = ts
                    task["rev"] = int(task.get("rev") or 0) + 1
                    att["stage"] = "needs_reconcile"
                    rec_op = f"rec-{secrets.token_hex(6)}"
                    task["reconcile_op_id"] = rec_op
                    grab["control_gen"] = int(grab.get("control_gen") or 0) + 1
                    _queue_outbox_in_tx(
                        grab, "sessions",
                        {"pool_id": pid, "reason": "reconcile", "task_id": task["id"], "attempt_op_id": op_id},
                        rec_op, now,
                    )
                    events.append({
                        "kind": "grab", "host": pid, "who": owner,
                        "msg": f"Colab 池 {pid} 抢卡任务 {task['id']} 回执丢失/异常，已冻结为 needs_reconcile 等待只读对账",
                    })
                    out.update(action="needs_reconcile", reconcile_op_id=rec_op)
                else:
                    att["submit_sent"] = False
                    att["refused"] = True
                    tripped, err_cnt = FG.apply_task_error_streak(
                        task,
                        detail or err_kind or "未知分配异常",
                        now,
                        count_error=True,
                        last_reason=err_kind or "other",
                        on_reset=lambda x: x.__setitem__("matched_target", None),
                    )
                    grab["error_streak"] = int(grab.get("error_streak") or 0) + 1
                    out.update(action="tripped" if tripped else "error_retry", err_count=err_cnt, tripped=tripped)
                    if tripped:
                        msg = f"Colab 池 {pid} 自动抢卡连续 {err_cnt} 次出错已熔断暂停（{detail or err_kind or '未知异常'}）"
                        events.append({"kind": "grab", "host": pid, "who": owner, "msg": msg})
                        notify_msg = (owner, msg)

                _record_processed_op(grab, op_id, "new", out, ts)
                _save_grab_in_tx(conn, pid, pstate, grab, now)

    # 无论首次还是重放，一律补刷事务化发件箱与收尾补偿（彻底封堵业务提交后 outbox 丢单窗口，P1-N04）
    flush_pool_side_effects(pid, t=now)
    if replayed_resp is not None:
        return replayed_resp
    if events:
        log_events(events, now)
    if notify_msg is not None:
        _notify_colab_grab(notify_msg[0], notify_msg[1])
    return out


def _tick_pool_timeouts_and_absorb_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    owner: str,
    max_c: int,
    idle_s: int,
    targets: list[dict[str, Any]],
    grab: dict[str, Any],
    pstat: Mapping[str, Any],
    now: float,
    *,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None,
    events: list[dict[str, Any]],
    pool_res: dict[str, Any],
    pending_bindings: list[tuple[str, str | None, int | None, str | None, str | None]] | None = None,
    pending_finish_recs: list[tuple[str, str | None, dict[str, Any]]] | None = None,
    pending_lease_starts: list[dict[str, Any]] | None = None,
    pending_lease_resets: list[dict[str, Any]] | None = None,
) -> tuple[bool, int, bool]:
    """单池抢卡节拍前半段：唯一消费快照、超时 submitting 冻结、止损巡检、热卡 Absorb（零双算容量）与动态 pos 建抢卡意图。"""
    ts = round(now)
    prov_online = bool(pstat["online"] and pstat["reconciled"])
    changed = False
    if pstat["online"]:
        _, sync_changed, _gone = _sync_warm_cards_from_sessions(
            grab,
            pstat.get("sessions") or [],
            now,
            pid=pid,
            sessions_ok=bool(pstat.get("sessions_ok", True)),
            sessions_ambiguous=bool(pstat.get("sessions_ambiguous", False)),
            snapshot_seq=int(pstat.get("snapshot_seq") or 0) or None,
            sample_key=str(pstat.get("sample_key") or "") or None,
            sample_seq=int(pstat.get("sample_seq") or 0) or None,
            provider_id=str(pstat.get("provider_id") or "") or None,
            boot_id=str(pstat.get("boot_id") or "") or None,
            observed_at=pstat.get("observed_at"),
            has_sample_identity=bool(pstat.get("has_sample_identity")),
            from_reconciled=bool(pstat.get("reconciled", True)),
        )
        if sync_changed:
            changed = True
    for gt in grab["tasks"]:
        if gt.get("status") == "submitting":
            att = gt.get("attempt") if isinstance(gt.get("attempt"), Mapping) else {}
            sub_at = att.get("submit_at")
            if isinstance(sub_at, (int, float)) and (now - float(sub_at)) >= GRAB_SUBMIT_TIMEOUT_S:
                gt["status"] = "needs_reconcile"
                gt["last_reason"] = "submit_timeout"
                gt["last_note"] = "等待分配回执超时，已冻结待只读核对 sessions（绝不重开）"
                gt["updated_at"] = ts
                gt["rev"] = int(gt.get("rev") or 0) + 1
                changed = True
                if prov_online:
                    rec_op = f"rec-{secrets.token_hex(6)}"
                    gt["reconcile_op_id"] = rec_op
                    grab["control_gen"] = int(grab.get("control_gen") or 0) + 1
                    _queue_outbox_in_tx(
                        grab, "sessions",
                        {"pool_id": pid, "reason": "timeout_reconcile", "task_id": gt["id"], "attempt_op_id": att.get("op_id")},
                        rec_op, now,
                    )
        elif gt.get("status") in FG.EDITABLE_STATUSES and FG.is_expired(gt, now):
            att = gt.get("attempt") if isinstance(gt.get("attempt"), Mapping) else {}
            if not (att.get("submit_sent") and not att.get("refused")):
                gt["status"] = "expired"
                gt["done_at"] = ts
                gt["updated_at"] = ts
                gt["rev"] = int(gt.get("rev") or 0) + 1
                gt["last_note"] = "守候到期，自动结束"
                changed = True

    # P1-F：resetting/start_pending/draining_release 等带截止时间的热卡巡检独立于 Provider 在线状态执行
    if _inspect_orphaned_and_idle_cards_in_tx(
        conn, pid, owner, idle_s, grab, now,
        prov_online=prov_online,
        events=events, board_jobs=board_jobs,
        pending_bindings=pending_bindings,
        pending_finish_recs=pending_finish_recs,
        pending_lease_starts=pending_lease_starts,
        pending_lease_resets=pending_lease_resets,
    ):
        changed = True

    _expire_stale_leases_in_tx(conn, pid, now)
    bound_jids: set[int] = set()
    if prov_online and not grab.get("lease_frozen"):
        from . import ephemeral as EP
        for sname, card in list((grab.get("warm_cards") or {}).items()):
            if not isinstance(card, dict) or card.get("state") != "warm_idle":
                continue
            if not is_pool_owned_session(sname, grab) or not _session_matches_targets(card, targets):
                continue
            # card 预约成功后立即进入 launching 或 start_pending；异构卡不兼容时必须 continue 继续匹配后续热卡（P1-07）
            qjob = _next_queued_job_in_conn(
                conn, pid, grab=grab, exclude_job_ids=bound_jids,
                include_inflight_grabs=False, board_jobs=board_jobs, card=card, now=now,
            )
            if qjob is None:
                continue
            c_hid = str(card.get("host_id") or "").strip()
            c_iid = str(card.get("instance_id") or "").strip() or None
            ep_h = _online_pool_agent_host(c_hid, c_iid, t=now) if c_hid else None
            ep_rec = load_json(EP._file(c_hid), None) if (ep_h is not None and c_hid) else None
            has_warm_exec = bool(
                ep_h is not None
                and pending_lease_starts is not None
                and (
                    card.get("warm_agent_ready")
                    or (isinstance(ep_rec, Mapping) and isinstance(ep_rec.get("pool_lease"), Mapping))
                )
            )
            if has_warm_exec:
                # P0-01：在线热卡直接复用同一物理 VM 与 instance_id，走事务内原子预约 + 事务外 pool_lease_start
                res_b = _reserve_online_warm_card_reuse_in_tx(
                    conn, pid, card, qjob, grab, now, ep_host=ep_h, board_jobs=board_jobs,
                )
                if res_b.get("bound"):
                    bound_jids.add(int(qjob["job_id"]))
                    changed = True
                    assert pending_lease_starts is not None
                    pending_lease_starts.append(res_b)
                    pool_res.setdefault("absorbed", []).append({"job_id": qjob["job_id"], "session_name": sname, "warm_reuse": True})
                elif res_b.get("capacity_full"):
                    break
            elif card.get("agent_launched") or card.get("warm_agent_ready"):
                # P0-C：已经启动过 Agent 的热卡暂时失联时，禁止回退为冷启重走 launch_worker
                continue
            else:
                res_b = _reserve_warm_card_launch_in_tx(conn, pid, card, qjob, grab, now)
                if res_b.get("bound"):
                    bound_jids.add(int(qjob["job_id"]))
                    changed = True
                    pool_res.setdefault("absorbed", []).append({"job_id": qjob["job_id"], "session_name": sname})
                elif res_b.get("capacity_full"):
                    break

    # 清理已不在 queued 状态的 suppressed_jobs（P2-04）
    sup_map = grab.get("suppressed_jobs") or {}
    sup_jids: set[int] = set()
    if sup_map:
        q_jids = {
            int(r[0]) for r in conn.execute("SELECT job_id FROM colab_jobs WHERE pool_id = ? AND status = 'queued'", (pid,)).fetchall()
        }
        for k in list(sup_map.keys()):
            if not k.isdigit() or int(k) not in q_jids:
                sup_map.pop(k, None)
                changed = True
            else:
                sup_jids.add(int(k))

    active_task_jids = {
        int(t["job_id"]) for t in grab["tasks"]
        if t.get("status") not in FG.TERMINAL_STATUSES and isinstance(t.get("job_id"), int)
    }
    next_job = _next_queued_job_in_conn(
        conn, pid, grab=grab,
        exclude_job_ids=bound_jids | active_task_jids | sup_jids,
        include_inflight_grabs=True,
        board_jobs=board_jobs,
        now=now,
    )
    has_reconcile_block = any(t.get("status") == "needs_reconcile" for t in grab["tasks"])
    occupied = _occupied_pool_slots_in_conn(conn, pid, grab, now)
    if next_job is not None and occupied < max_c and not has_reconcile_block and not grab.get("lease_frozen"):
        wait_h = (grab.get("settings") or {}).get("default_wait_h", FG.DEFAULT_SETTINGS["default_wait_h"])
        exp_at = (ts + int(wait_h) * 3600) if wait_h else None
        grab["tasks"].append({
            "id": f"cg_{secrets.token_hex(4)}",
            "rev": 1,
            "status": "waiting",
            "priority": 50,
            "job_id": int(next_job["job_id"]),
            "project": next_job["project"],
            "jobs_name": next_job["jobs_name"],
            "job_name": next_job["job_name"],
            "submitted_by": next_job["submitted_by"],
            "targets": copy.deepcopy(targets),
            "matched_target": None,
            "created_at": ts,
            "updated_at": ts,
            "expires_at": exp_at,
            "err_count": 0,
            "next_retry_at": None,
            "last_reason": None,
            "last_note": "队列有待跑任务且无匹配热卡，已自动挂起抢卡",
            "last_err": None,
            "attempt": None,
        })
        changed = True
    return changed, occupied, has_reconcile_block


def _tick_pool_dispatch_new_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    owner: str,
    max_c: int,
    targets: list[dict[str, Any]],
    grab: dict[str, Any],
    *,
    prov_online: bool,
    occupied: int,
    has_reconcile_block: bool,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None,
    now: float,
    rng: random.Random | None,
    pool_res: dict[str, Any],
) -> bool:
    """单池抢卡节拍后半段：动态按最新队列 pos ASC + 优先级排序，落库 submitting + op_id 并事务化登记 `new`（P1-08/P1-N07）。"""
    ts = round(now)
    if grab.get("lease_frozen"):
        return False
    rl_until = grab.get("rate_limit_until")
    in_rl = isinstance(rl_until, (int, float)) and now < float(rl_until)
    nxt_chk = grab.get("next_check_at")
    due_chk = (not isinstance(nxt_chk, (int, float))) or now >= float(nxt_chk)
    waiting = [t for t in grab["tasks"] if t.get("status") == "waiting"]

    # 动态按最新数据库 pos 排序（前置 --before 插入的新任务 pos=10 绝对优先于老任务 pos=20，P1-N07）
    pos_map: dict[int, tuple[int, int]] = {}
    if waiting:
        w_jids = [int(t["job_id"]) for t in waiting if isinstance(t.get("job_id"), int)]
        if w_jids:
            qs = ",".join("?" for _ in w_jids)
            for jid_r, qid_r, pos_r in conn.execute(
                f"SELECT job_id, queue_id, pos FROM colab_jobs WHERE pool_id = ? AND job_id IN ({qs})",
                [pid, *w_jids],
            ).fetchall():
                pos_map[int(jid_r)] = (int(qid_r), int(pos_r))

    def _cand_sort_key(t: Mapping[str, Any]) -> tuple[Any, ...]:
        prio = FG.task_priority(t)
        jid_v = t.get("job_id")
        if isinstance(jid_v, int) and jid_v in pos_map:
            _qid, jpos = pos_map[jid_v]
            return (prio, jpos, int(t.get("created_at") or 0), str(t.get("id") or ""))
        return (prio, 10**9, int(t.get("created_at") or 0), str(t.get("id") or ""))

    waiting.sort(key=_cand_sort_key)
    changed = False

    if prov_online and waiting and not has_reconcile_block and not in_rl and due_chk and occupied < max_c:
        for cand in waiting:
            nretry = cand.get("next_retry_at")
            if isinstance(nretry, (int, float)) and now < float(nretry):
                continue
            cjid = cand.get("job_id")
            sched_j: dict[str, Any] | None = None
            if isinstance(cjid, int):
                still_q = conn.execute("SELECT 1 FROM colab_jobs WHERE job_id = ? AND status = 'queued'", (cjid,)).fetchone()
                if still_q is None:
                    cand["status"] = "cancelled"
                    cand["done_at"] = ts
                    cand["updated_at"] = ts
                    cand["rev"] = int(cand.get("rev") or 0) + 1
                    cand["last_note"] = "原队列任务已不再等待，自动取消抢卡意图"
                    changed = True
                    continue
                sched_j = _job_schedulable_in_conn(
                    conn, pid, cjid, grab=grab, include_inflight_grabs=True, board_jobs=board_jobs, now=now,
                )
                if sched_j is None:
                    continue
            # P1-08：在落库 submitting 与 new 发件箱的同一事务内做并发 CU 余额预留防超订
            def_tm, def_cu, _ = _pool_defaults_in_conn(conn, pid)
            _, eff_max_cu = _effective_job_limits(sched_j["hints"] if sched_j else {}, default_timeout_min=def_tm, default_max_cu=def_cu)
            cu_ok, res_cu, _cu_why = _reserve_cu_check_in_conn(conn, pid, eff_max_cu, now, grab=grab)
            if not cu_ok:
                continue
            c_targets = normalize_colab_targets(cand.get("targets"), strict=False) or targets
            # P1-07：按任务行尾 gpu=/high_mem= 提示过滤抢卡档位
            if sched_j is not None:
                c_targets = [t_it for t_it in c_targets if _job_matches_card(sched_j, t_it)]
                if not c_targets:
                    continue
            tier_i, chosen, skip_why = _select_next_colab_tier(c_targets, grab, now)
            if chosen is None:
                if skip_why == "all_ineligible":
                    cand["status"] = "paused"
                    cand["last_reason"] = "ineligible_400"
                    cand["last_note"] = "全部配置档位均无订阅资格（400），已自动暂停"
                    cand["updated_at"] = ts
                    cand["rev"] = int(cand.get("rev") or 0) + 1
                    changed = True
                continue
            op_id = f"new-{secrets.token_hex(6)}"
            sname = _new_managed_session_name(owner)
            grab["control_gen"] = int(grab.get("control_gen") or 0) + 1
            cand["status"] = "submitting"
            # 点 3（P1-N01）：发起全新尝试前清理旧尝试遗留的取消/收编标记，防止永久拦截新派单
            cand.pop("cancel_requested", None)
            cand.pop("cancel_op_id", None)
            cand.pop("absorbed_by_session", None)
            cand["matched_target"] = {"accel": chosen["accel"], "high_mem": bool(chosen["high_mem"]), "tier": tier_i}
            init_prov_base = _provider_sample_baseline(pid, grab)
            cand["attempt"] = {
                "op_id": op_id,
                "session_name": sname,
                "tier": tier_i,
                "accel": chosen["accel"],
                "high_mem": bool(chosen["high_mem"]),
                "submit_sent": True,
                "submit_at": round(float(now), 6),
                "refused": False,
                "control_gen": grab["control_gen"],
                "stage": "submitting",
                **({"max_cu": eff_max_cu} if eff_max_cu is not None else {}),
                **({"reserved_cu": res_cu} if res_cu > 0.0 else {}),
            }
            if _has_provider_baseline(init_prov_base):
                cand["attempt"]["prov_base"] = init_prov_base
            cand["last_note"] = f"已落库提交意图（{op_id}），向供给侧申请 {chosen['accel']}{' 高内存' if chosen['high_mem'] else ''}"
            cand["updated_at"] = ts
            cand["rev"] = int(cand.get("rev") or 0) + 1
            grab["last_check"] = {"t": ts, "dispatched": op_id, "tier": tier_i, "accel": chosen["accel"]}
            grab["next_check_at"] = FG.next_random_check_at(now, grab["settings"], rng=rng)
            _queue_outbox_in_tx(
                grab,
                "new",
                {
                    "pool_id": pid,
                    "task_id": cand["id"],
                    "session_name": sname,
                    "accel": chosen["accel"],
                    "high_mem": bool(chosen["high_mem"]),
                    "tier": tier_i,
                },
                op_id,
                now,
            )
            pool_res["dispatched"].append({"op_id": op_id, "task_id": cand["id"], "session_name": sname, "accel": chosen["accel"]})
            return True
    elif waiting:
        prev_nxt = grab.get("next_check_at")
        FG.ensure_waiting_next_check(grab, now, rng=rng)
        if grab.get("next_check_at") != prev_nxt:
            changed = True
    return changed


def colab_grab_tick(
    pool_id: str | None = None,
    *,
    t: float | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """队列驱动透明自动抢卡主节拍（唯一实现，#1170）：
    严守主备租约（LS.primary + FG.apply_lease_owner_guard + 切主全链路冻结），事务前预取外部依赖，事务化刷出指令与补偿。"""
    if not LS.primary():
        return {"ok": True, "skipped": "standby", "pools": {}}
    ensure_migrated()
    now = util.now() if t is None else float(t)
    owner_node = LS.ident()

    with DB.colab_read_conn() as conn:
        if conn is None:
            return {"ok": True, "pools": {}}
        pids = [canonical_pool_id(pool_id)] if pool_id else [
            str(r[0]) for r in conn.execute("SELECT pool_id FROM colab_pools ORDER BY pool_id ASC").fetchall()
        ]

    from . import agent as AG
    results: dict[str, Any] = {}
    for pid in pids:
        pstat = AG.provider_status(pid, t=now)
        prov_online = bool(pstat["online"] and pstat["reconciled"])
        board_jobs = _prefetch_board_deps_for_pool(pid, now)
        events: list[dict[str, Any]] = []
        pending_bindings: list[tuple[str, str | None, int | None, str | None, str | None]] = []
        pending_finish_recs: list[tuple[str, str | None, dict[str, Any]]] = []
        pending_lease_starts: list[dict[str, Any]] = []
        pending_lease_resets: list[dict[str, Any]] = []
        pool_res: dict[str, Any] = {"provider_online": prov_online, "dispatched": []}

        with DB.colab_write_tx("推进 Colab 池自动抢卡状态机") as conn:
            row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if row is None:
                continue
            owner, max_c, idle_s = str(row[1]), int(row[3]), int(row[8])
            pstate = _json_loads_dict(row[9])
            grab = _norm_colab_grab(pstate.get("grab"))
            targets = _pool_effective_targets(row, grab)
            changed = False

            prev_lo = grab.get("lease_owner")
            sw, affected = _ensure_lease_owner_checked_in_tx(
                grab, owner_node, now, pid=pid, owner=owner, events=events,
            )
            if sw:
                changed = True
                pool_res["lease_switched"] = max(len(affected), 1)
            elif grab.get("lease_owner") != prev_lo:
                changed = True

            c1, occupied, has_rec = _tick_pool_timeouts_and_absorb_in_tx(
                conn, pid, owner, max_c, idle_s, targets, grab, pstat, now,
                board_jobs=board_jobs, events=events, pool_res=pool_res,
                pending_bindings=pending_bindings, pending_finish_recs=pending_finish_recs,
                pending_lease_starts=pending_lease_starts, pending_lease_resets=pending_lease_resets,
            )
            c2 = _tick_pool_dispatch_new_in_tx(
                conn, pid, owner, max_c, targets, grab,
                prov_online=prov_online, occupied=occupied, has_reconcile_block=has_rec,
                board_jobs=board_jobs, now=now, rng=rng, pool_res=pool_res,
            )
            if changed or c1 or c2:
                _save_grab_in_tx(conn, pid, pstate, grab, now)

        if pending_bindings:
            from . import ephemeral as EP
            for b_hid, b_iid, b_jid, b_aid, b_jn in pending_bindings:
                EP.sync_pool_attempt_binding(b_hid, b_iid, job_id=b_jid, attempt_id=b_aid, materialized_job=b_jn)
        if pending_finish_recs:
            for f_hid, f_iid, f_rec in pending_finish_recs:
                _reconcile_ephemeral_terminal_jobs(pid, f_hid, f_iid, f_rec, now)
        if pending_lease_resets:
            from . import link as LK
            for pr in pending_lease_resets:
                ep_r = _online_pool_agent_host(str(pr["host_id"]), pr.get("instance_id"), t=now)
                if ep_r is not None:
                    try:
                        LK.link_for(ep_r).op("pool_lease_reset", pr["payload"], timeout=15.0)
                    except Exception:  # noqa: BLE001
                        pass
        if pending_lease_starts:
            dispatched_reuse: list[dict[str, Any]] = []
            for ps_item in pending_lease_starts:
                dispatched_reuse.append(_dispatch_reserved_pool_lease_start(pid, ps_item, now))
            pool_res["warm_lease_starts"] = dispatched_reuse
        flush_pool_side_effects(pid, t=now)
        if events:
            log_events(events, now)
        budget_res = check_cu_budgets(pid, t=now)
        if budget_res.get("stopped"):
            pool_res["budget_stopped"] = budget_res["stopped"]
        results[pid] = pool_res
    return {"ok": True, "pools": results}


def handle_provider_heartbeat(
    pool_id: str,
    body: Mapping[str, Any],
    *,
    provider_id: str,
    t: float | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """接收供给侧心跳：更新 Provider 状态、显式回报 usage_saved/drive_saved、按单调 snapshot_seq 唯一消费且稳定心跳零写库（P0-N01/P2-01/P2-07）。"""
    LS.need("接收 Colab 供给侧心跳")
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    owner = colab_pool_owner(pid)
    assert owner is not None
    now = util.now() if t is None else float(t)

    from . import agent as AG
    hb_rec = AG.provider_record_heartbeat(pid, body, provider_id=provider_id, t=now)

    # 铁律 1（P0-Q01/P0-Q02）：重复或迟到采样立即幂等返回，绝不进入热卡同步、对账或覆盖任何在途状态
    if hb_rec.get("duplicate_sample") or hb_rec.get("stale_sample"):
        pool_dup = get_pool(pid, default_if_missing=True)
        return {
            "ok": True,
            "pool_id": pid,
            "server_t": round(now, 3),
            "usage_saved": None,
            "drive_saved": None,
            "duplicate_sample": bool(hb_rec.get("duplicate_sample")),
            "stale_sample": bool(hb_rec.get("stale_sample")),
            "reconciled": [],
            "tick": None,
            "pool_members": list(pool_dup["members"]) if pool_dup else [owner],
            "idle_release_s": int(pool_dup["idle_release_s"]) if pool_dup else DEFAULT_IDLE_RELEASE_S,
        }

    usage_saved: bool | None = None
    drive_saved: bool | None = None
    raw_usage = body.get("usage")
    has_drive_sum = isinstance(body.get("drive_summary"), Mapping)
    if isinstance(raw_usage, Mapping) and raw_usage:
        from . import ephemeral as EP
        usage_patch = dict(raw_usage)
        if isinstance(body.get("drive"), Mapping):
            usage_patch["drive"] = dict(body["drive"])
        if has_drive_sum:
            usage_patch["drive_summary"] = dict(body["drive_summary"])
        try:
            EP.save_colab(owner, usage_patch, t=now)
            usage_saved = True
            if has_drive_sum:
                drive_saved = True
        except Exception:  # noqa: BLE001 — 落库失败显式回报 False，让守护保留本地缓存下轮重发（P2-01）
            usage_saved = False
            if has_drive_sum:
                drive_saved = False
    elif has_drive_sum:
        try:
            save_drive_summary(pid, body["drive_summary"], who=owner, t=now)
            drive_saved = True
        except Exception:  # noqa: BLE001
            drive_saved = False

    reconciled_results: list[dict[str, Any]] = []
    sessions_ok = bool(hb_rec.get("sessions_ok", True))
    sessions_ambiguous = bool(hb_rec.get("sessions_ambiguous", False))
    hb_inflight = frozenset(str(x) for x in (hb_rec.get("inflight_ops") or []) if x)
    if hb_rec.get("reconciled") and sessions_ok:
        board_jobs = _prefetch_board_deps_for_pool(pid, now)
        events: list[dict[str, Any]] = []
        with DB.colab_write_tx("同步 Colab 供给侧会话与对账") as conn:
            row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if row is not None:
                pstate = _json_loads_dict(row[9])
                grab = _norm_colab_grab(pstate.get("grab"))
                # 心跳处理前先执行统一切主检测，彻底堵死新主首次心跳先于 tick 完成对账放行（P1-R04）
                sw_hb, _ = _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=pid, owner=str(row[1]), events=events)
                hb_snap_seq = int(hb_rec.get("snapshot_seq") or 0) or None
                hb_skey = str(hb_rec.get("sample_key") or "") or None
                hb_sseq = int(hb_rec.get("sample_seq") or 0) or None
                hb_boot = str(hb_rec.get("boot_id") or "") or None
                hb_obs = hb_rec.get("observed_at")
                hb_has_id = bool(hb_rec.get("has_sample_identity"))
                _, sync_changed, _gone = _sync_warm_cards_from_sessions(
                    grab, hb_rec.get("sessions") or [], now,
                    pid=pid,
                    sessions_ok=sessions_ok,
                    sessions_ambiguous=sessions_ambiguous,
                    snapshot_seq=hb_snap_seq,
                    sample_key=hb_skey,
                    sample_seq=hb_sseq,
                    provider_id=str(provider_id),
                    boot_id=hb_boot,
                    observed_at=hb_obs,
                    has_sample_identity=hb_has_id,
                    from_reconciled=bool(hb_rec.get("reconciled", True)),
                    defer_watermark=True,
                )
                rec_changed = False
                if hb_inflight and hb_has_id:
                    hb_cur_base = _norm_provider_baseline({"boot_id": hb_boot, "sample_seq": hb_sseq, "observed_at": hb_obs})
                    for gt in grab["tasks"]:
                        att_i = gt.get("attempt") if isinstance(gt, dict) and isinstance(gt.get("attempt"), dict) else None
                        if att_i is not None and str(att_i.get("op_id") or "").strip() in hb_inflight:
                            merged_i = _merge_provider_baseline(att_i.get("prov_base"), hb_cur_base)
                            if _has_provider_baseline(merged_i) and merged_i != att_i.get("prov_base"):
                                att_i["prov_base"] = merged_i
                                rec_changed = True
                for gt in grab["tasks"]:
                    if gt.get("status") == "needs_reconcile":
                        r_out = _reconcile_task_with_sessions_in_tx(
                            conn, pid, str(row[1]), gt, grab, hb_rec.get("sessions") or [], now,
                            sessions_ok=sessions_ok,
                            sessions_ambiguous=sessions_ambiguous,
                            inflight_ops=hb_inflight,
                            sample_key=hb_skey,
                            sample_seq=hb_sseq,
                            provider_id=str(provider_id),
                            boot_id=hb_boot,
                            observed_at=hb_obs,
                            has_sample_identity=hb_has_id,
                            from_reconciled=bool(hb_rec.get("reconciled", True)),
                            board_jobs=board_jobs,
                            events=events,
                        )
                        reconciled_results.append(r_out)
                        if r_out.get("action") not in ("kept_reconcile", "ignored_stale_reconcile"):
                            rec_changed = True
                if sw_hb or sync_changed or rec_changed:
                    if hb_has_id:
                        _advance_sample_watermark_in_tx(
                            grab,
                            pid=pid,
                            snapshot_seq=hb_snap_seq,
                            sample_key=hb_skey,
                            sample_seq=hb_sseq,
                            provider_id=str(provider_id),
                            boot_id=hb_boot,
                            observed_at=hb_obs,
                            has_sample_identity=True,
                        )
                    _save_grab_in_tx(conn, pid, pstate, grab, now)
                elif hb_has_id:
                    _update_mem_watermark(
                        pid,
                        snapshot_seq=hb_snap_seq,
                        observed_at=hb_obs,
                        sample_seq=hb_sseq,
                        provider_id=str(provider_id),
                        boot_id=hb_boot,
                    )
        flush_pool_side_effects(pid, t=now)
        if events:
            log_events(events, now)

    tick_out = colab_grab_tick(pid, t=now, rng=rng)
    pool = get_pool(pid, default_if_missing=True)
    return {
        "ok": True,
        "pool_id": pid,
        "server_t": round(now, 3),
        "usage_saved": usage_saved,
        "drive_saved": drive_saved,
        "reconciled": reconciled_results,
        "tick": (tick_out.get("pools") or {}).get(pid),
        "pool_members": list(pool["members"]) if pool else [owner],
        "idle_release_s": int(pool["idle_release_s"]) if pool else DEFAULT_IDLE_RELEASE_S,
    }


def _handle_launch_worker_ack(
    pid: str,
    op_id: str,
    body: Mapping[str, Any],
    now: float,
) -> dict[str, Any]:
    """处理 launch_worker 阶段 B 回执（严格 AND 匹配 op_id+session+instance_id；未真上线保留 launching/deadline；单事务原子提交，P0-01/P1-N01/P1-N05）。"""
    from . import agent as AG
    from . import ephemeral as EP

    ts = round(now)
    ok = bool(body.get("ok"))
    sname = str(body.get("session_name") or "").strip()
    body_iid = str(body.get("instance_id") or "").strip()
    err_kind = str(body.get("error_kind") or "").strip().lower()
    detail = str(body.get("error") or body.get("detail") or "").strip()
    events: list[dict[str, Any]] = []
    sync_bind_info: tuple[str, str | None, int | None, str | None, str | None] | None = None
    revoke_pair: tuple[str, str | None] | None = None
    out: dict[str, Any] = {"launched": False, "session_name": sname or None}

    with DB.colab_write_tx("处理 Colab 池热卡启动回执") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            return {"ignored": True}
        owner = str(row[1])
        pstate = _json_loads_dict(row[9])
        grab = _norm_colab_grab(pstate.get("grab"))
        # 铁律 3（P1-Q01）：修改任何启动状态前先检切主并落库冻结，已冻结时严禁提交 running/busy 抹除切主证据
        sw_lw, _ = _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=pid, owner=owner, events=events)
        if sw_lw:
            _save_grab_in_tx(conn, pid, pstate, grab, now)
        if grab.get("lease_frozen"):
            out = {"launched": False, "frozen_held": True, "session_name": sname or None, "op_id": op_id}
        elif op_id and op_id in grab["processed_ops"]:
            cached = dict((grab["processed_ops"][op_id] or {}).get("result") or {})
            # P1-R08：ACK 幂等重放时若 ephemeral 缺失关联字段则顺手自愈补写
            c_hid = str(cached.get("host_id") or "").strip()
            c_iid = str(cached.get("instance_id") or "").strip() or None
            if cached.get("launched") and c_hid and cached.get("attempt_id"):
                sync_bind_info = (c_hid, c_iid, cached.get("job_id"), cached.get("attempt_id"), cached.get("job_name"))
            out = {**cached, "idempotent_replay": True}
        else:
            hit = next(
                (
                    (k, c) for k, c in (grab.get("warm_cards") or {}).items()
                    if isinstance(c, dict)
                    and bool(op_id)
                    and str(c.get("launch_op_id") or "") == op_id
                    and (not sname or k == sname)
                    and (not body_iid or str(c.get("instance_id") or "") == body_iid)
                ),
                None,
            )
            if hit is None:
                return {"ignored": True, "session_name": sname or None, "op_id": op_id}
            eff_sname, card = hit
            hid = str(card.get("host_id") or "")
            iid = str(card.get("instance_id") or "") or None

            if ok and card.get("state") == "launching":
                ep_rec = load_json(EP._file(hid), None) if hid else None
                # 清单 1（P0-V01）：彻底删除 body.get("online") 旁路，仅认服务端真实落盘且凭证匹配的 _ephemeral_matches_launch_card
                agent_online = _ephemeral_matches_launch_card(ep_rec, card)
                if not agent_online:
                    # 远端 Popen 启动成功但 Agent 尚未完成首次同步上线：保留 launching 与 launch_deadline，绝不提前标 running（P0-01/P1-N05）
                    card["process_started"] = True
                    if isinstance(body.get("pid"), int) and not isinstance(body.get("pid"), bool) and body["pid"] > 1:
                        card["remote_pid"] = int(body["pid"])
                    out = {
                        "launched": False,
                        "awaiting_online": True,
                        "session_name": eff_sname,
                        "host_id": hid,
                        "instance_id": iid,
                    }
                    _save_grab_in_tx(conn, pid, pstate, grab, now)
                else:
                    out = _commit_launching_card_running_in_tx(conn, pid, owner, eff_sname, card, grab, op_id, now)
                    _save_grab_in_tx(conn, pid, pstate, grab, now)
                    if out.get("launched"):
                        sync_bind_info = (hid, iid, out.get("job_id"), out.get("attempt_id"), out.get("job_name"))
                    elif out.get("aborted") and hid:
                        revoke_pair = (hid, iid)
            elif err_kind == "probe_error" and card.get("state") == "launching":
                # P1-R07：守护重启对账遇瞬断（probe_error）属不确定态，保留 launching 与令牌，绝不误触发停卡
                card["probe_error_count"] = int(card.get("probe_error_count") or 0) + 1
                card["last_probe_error"] = detail or "probe_error"
                out = {
                    "launched": False,
                    "action": "probe_retry",
                    "session_name": eff_sname,
                    "host_id": hid,
                    "instance_id": iid,
                }
                _save_grab_in_tx(conn, pid, pstate, grab, now)
            else:
                # launch_worker 失败：释放空转预留租约、登记令牌吊销，按 reclaimed/stop 止损（P1-07）
                out = {"launched": False, "session_name": eff_sname, "error": detail or err_kind or "launch_failed"}
                if hid:
                    conn.execute(
                        "UPDATE colab_leases SET state = 'released', released_at = COALESCE(released_at, ?) "
                        "WHERE pool_id = ? AND host_id = ? AND job_id IS NULL AND state = 'active'",
                        (now, pid, hid),
                    )
                    revoke_pair = (hid, iid)
                if err_kind == "reclaimed":
                    grab.get("warm_cards", {}).pop(eff_sname, None)
                    grab.get("adopted_sessions", {}).pop(eff_sname, None)
                    _queue_cleanup_in_tx(grab, hid, iid, now)
                    out["action"] = "reclaimed_cleaned"
                else:
                    stop_op = _enter_releasing_in_tx(
                        pid, owner, eff_sname, card, grab, now,
                        reason=f"启动统一 Agent 失败（{detail or err_kind or 'unknown'}），自动停卡止损",
                        events=events,
                        release_base=_ack_provider_baseline(pid, grab, body),
                    )
                    out["action"] = "releasing"
                    out["stop_op_id"] = stop_op
                _record_processed_op(grab, op_id, "launch_worker", out, ts)
                _save_grab_in_tx(conn, pid, pstate, grab, now)

    if sync_bind_info is not None:
        EP.sync_pool_attempt_binding(
            sync_bind_info[0], sync_bind_info[1],
            job_id=sync_bind_info[2], attempt_id=sync_bind_info[3], materialized_job=sync_bind_info[4],
        )
    if revoke_pair is not None:
        AG.revoke_token(revoke_pair[0], instance_id=revoke_pair[1])
    flush_pool_side_effects(pid, t=now)
    if events:
        log_events(events, now)
    return out


def _handle_stop_ack(
    pid: str,
    op_id: str,
    body: Mapping[str, Any],
    now: float,
    rng: random.Random | None,
) -> dict[str, Any]:
    """处理 stop 回执：确认则登记事务化收尾补偿并清理，失败则按退避重排并在连错 3 次时告警（P1-05/P1-N04）。"""
    ts = round(now)
    sname = str(body.get("session_name") or "").strip()
    hid = str(body.get("host_id") or "").strip()
    iid = str(body.get("instance_id") or "").strip() or None
    confirmed = bool(body.get("ok") and body.get("confirmed", True))
    detail = str(body.get("error") or body.get("detail") or "").strip()
    notify_msg: tuple[str, str] | None = None
    out: dict[str, Any] = {"confirmed": confirmed, "session_name": sname, "host_id": hid or None}

    with DB.colab_write_tx("处理 Colab 池热卡两阶段停卡回执") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            return out
        owner = str(row[1])
        pstate = _json_loads_dict(row[9])
        grab = _norm_colab_grab(pstate.get("grab"))
        if op_id and op_id in grab["processed_ops"]:
            cached = dict((grab["processed_ops"][op_id] or {}).get("result") or {})
            return {**cached, "idempotent_replay": True}

        if confirmed:
            if sname:
                cur_card = (grab.get("warm_cards") or {}).get(sname)
                if isinstance(cur_card, Mapping):
                    cur_iid = str(cur_card.get("instance_id") or "").strip() or None
                    cur_st = str(cur_card.get("state") or "")
                    cur_stop_op = str(cur_card.get("stop_op_id") or "").strip()
                    # 铁律 4 + 点 7（P1-Q08/P1-V09）：stop 成功 ACK 仅作用于 releasing 卡；双方有 instance_id 须相等，任一方缺少 instance_id 必须精确匹配 cur_stop_op == op_id
                    if (
                        cur_st != "releasing"
                        or (iid and cur_iid and cur_iid != iid)
                        or ((not iid or not cur_iid) and (not cur_stop_op or not op_id or cur_stop_op != op_id))
                    ):
                        out["ignored_instance_mismatch"] = True
                    else:
                        card = grab.get("warm_cards", {}).pop(sname, None)
                        grab.get("adopted_sessions", {}).pop(sname, None)
                        _mark_session_stopped_in_tx(grab, sname, now, pid=pid, stop_base=_ack_provider_baseline(pid, grab, body))
                        if isinstance(card, Mapping):
                            hid = hid or str(card.get("host_id") or "")
                            iid = iid or (str(card.get("instance_id") or "") or None)
                            rel_aid = str(card.get("reset_attempt_id") or card.get("attempt_id") or "").strip()
                            if rel_aid and conn.execute("SELECT 1 FROM colab_attempts WHERE attempt_id = ?", (rel_aid,)).fetchone() is not None:
                                _record_attempt_finish_in_tx(conn, rel_aid, status="killed", rc=143, now=now)
                                _set_attempt_kill_stage_in_tx(conn, rel_aid, "released", release=True, now=now)
                            if cur_stop_op and cur_stop_op != op_id:
                                _queue_cancel_in_tx(grab, cur_stop_op)
                        if hid:
                            _queue_cleanup_in_tx(grab, hid, iid, now)
                elif hid:
                    _queue_cleanup_in_tx(grab, hid, iid, now)
            elif hid:
                _queue_cleanup_in_tx(grab, hid, iid, now)
        elif sname:
            card = (grab.get("warm_cards") or {}).get(sname)
            if isinstance(card, dict):
                cur_stop_op = str(card.get("stop_op_id") or "").strip()
                # P2-R02：迟到的旧 stop 失败回执（与当前 stop_op_id 不符且未确认消失）直接忽略不污染重试节拍
                if cur_stop_op and op_id and cur_stop_op != op_id:
                    out["ignored_stale_stop"] = True
                else:
                    cnt = int(card.get("stop_fail_count") or 0) + 1
                    delay = FG.backoff_with_jitter(cnt, base_s=GRAB_STOP_RETRY_BASE_S, cap_s=GRAB_STOP_RETRY_CAP_S, rng=rng)
                    card["stop_fail_count"] = cnt
                    card["next_stop_retry_at"] = round(now + delay, 3)
                    card["last_stop_error"] = detail or "stop_unconfirmed"
                    out["retry_in_s"] = delay
                    out["stop_fail_count"] = cnt
                    if cnt >= GRAB_STOP_ALERT_STREAK and cnt % GRAB_STOP_ALERT_STREAK == 0:
                        notify_msg = (owner, f"Colab 池 {pid} 会话 {sname} 连续 {cnt} 次停卡未确认（{detail or '请核查'}），请人工确认防继续烧 CU")
        _record_processed_op(grab, op_id, "stop", out, ts)
        _save_grab_in_tx(conn, pid, pstate, grab, now)

    flush_pool_side_effects(pid, t=now)
    if notify_msg is not None:
        _notify_colab_grab(notify_msg[0], notify_msg[1])
    return out


def _handle_keepalive_ack(pid: str, op_id: str, body: Mapping[str, Any], now: float) -> dict[str, Any]:
    """保活回执严格三态判定：probe_error 仅记录与退避绝不停卡；reclaimed 清理收敛；process_dead 才进入 releasing（P0-N03）。"""
    ts = round(now)
    sname = str(body.get("session_name") or "").strip()
    if not sname:
        return {"alive": body.get("alive"), "session_name": None}

    raw_st = str(body.get("status") or "").strip().lower()
    err_kind = str(body.get("error_kind") or "").strip().lower()
    detail = str(body.get("error") or body.get("detail") or "").strip()
    if raw_st in ("alive", "probe_error", "process_dead", "reclaimed"):
        ka_status = raw_st
    elif err_kind == "reclaimed":
        ka_status = "reclaimed"
    elif bool(body.get("ok")) and body.get("alive") is True:
        ka_status = "alive"
    elif bool(body.get("ok")) and body.get("alive") is False:
        ka_status = "process_dead"
    else:
        ka_status = "probe_error"

    if ka_status == "alive":
        return {"alive": True, "status": "alive", "session_name": sname}

    events: list[dict[str, Any]] = []
    ack_iid = str(body.get("instance_id") or "").strip()
    ack_lop = str(body.get("launch_op_id") or "").strip()
    ack_aid = str(body.get("attempt_id") or "").strip()
    out: dict[str, Any] = {"alive": (None if ka_status == "probe_error" else False), "status": ka_status, "session_name": sname}

    with DB.colab_write_tx("处理 Colab 保活探测回执") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            return out
        owner = str(row[1])
        pstate = _json_loads_dict(row[9])
        grab = _norm_colab_grab(pstate.get("grab"))
        if op_id and op_id in grab["processed_ops"]:
            cached = dict((grab["processed_ops"][op_id] or {}).get("result") or {})
            return {**cached, "idempotent_replay": True}
        if not is_pool_owned_session(sname, grab):
            return {**out, "ignored": True}
        card = (grab.get("warm_cards") or {}).get(sname)
        if isinstance(card, dict):
            # P0-V02 / P1-F：分开核对物理 VM 保活身份（instance_id + vm_launch_op_id/launch_op_id）与逻辑租约身份（attempt_id 或同物理 VM 原始 vm_init_attempt_id），
            # 既防止跨实例/缺凭据误杀新任务，又保证同一物理 VM 原地复用第 2/3 单后 Provider 保活回执持续生效！
            cur_iid = str(card.get("instance_id") or "").strip()
            cur_lop = str(card.get("vm_launch_op_id") or card.get("launch_op_id") or "").strip()
            cur_aid = str(card.get("attempt_id") or "").strip()
            vm_init_aid = str(card.get("vm_init_attempt_id") or "").strip()
            valid_aids = {a for a in (cur_aid, vm_init_aid) if a}
            id_mismatch = (
                (bool(cur_iid) and (not ack_iid or ack_iid != cur_iid))
                or (bool(cur_lop) and (not ack_lop or ack_lop != cur_lop))
                or (bool(valid_aids) and (not ack_aid or ack_aid not in valid_aids))
                or (bool(ack_lop) and not cur_lop)
                or (bool(ack_aid) and not valid_aids)
            )
            if id_mismatch:
                out["ignored_instance_mismatch"] = True
                out["action"] = "ignored_instance_mismatch"
            elif ka_status == "probe_error":
                # 网络/代理/API 探测瞬断：绝不停掉正在训练的实例，仅记录观测与计数等待退避复核（P0-N03）
                card["probe_error_count"] = int(card.get("probe_error_count") or 0) + 1
                card["last_probe_error"] = detail or err_kind or "probe_error"
                card["last_probe_error_at"] = round(now, 3)
                out["action"] = "probe_retry"
            elif ka_status == "reclaimed":
                popped = grab.get("warm_cards", {}).pop(sname, None)
                grab.get("adopted_sessions", {}).pop(sname, None)
                _mark_session_stopped_in_tx(grab, sname, now, pid=pid, stop_base=_ack_provider_baseline(pid, grab, body))
                if isinstance(popped, dict):
                    _queue_cleanup_in_tx(grab, popped.get("host_id"), popped.get("instance_id"), now)
                out["action"] = "reclaimed_cleaned"
            elif ka_status == "process_dead" and card.get("state") != "releasing":
                stop_op = _enter_releasing_in_tx(
                    pid, owner, sname, card, grab, now,
                    reason=f"低频保活确认远端训练进程已死亡（{detail or 'process_dead'}），自动停卡止损",
                    events=events,
                    release_base=_ack_provider_baseline(pid, grab, body),
                )
                out["action"] = "releasing"
                out["stop_op_id"] = stop_op
        _record_processed_op(grab, op_id, "keepalive", out, ts)
        _save_grab_in_tx(conn, pid, pstate, grab, now)

    flush_pool_side_effects(pid, t=now)
    if events:
        log_events(events, now)
    return out


def handle_provider_ack(
    pool_id: str,
    body: Mapping[str, Any],
    *,
    provider_id: str,
    t: float | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """接收供给侧指令回执并驱动抢卡 / 启动确认 / 对账（幂等+代次校验）/ 两阶段释卡 / 保活三态收敛。"""
    LS.need("处理 Colab 供给侧指令回执")
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else float(t)

    from . import agent as AG
    ack_res = AG.provider_ack(pid, body, provider_id=provider_id, t=now)
    op = str(body.get("op") or "").strip()
    op_id = str(body.get("op_id") or "").strip()
    detail: dict[str, Any] = {}

    if op == "new":
        detail = handle_grab_new_result(pid, op_id, body, t=now, rng=rng)
    elif op == "launch_worker":
        detail = _handle_launch_worker_ack(pid, op_id, body, now)
    elif op == "sessions":
        ts = round(now)
        sessions_ok = bool(body.get("ok", True))
        sessions = body.get("sessions") if (sessions_ok and isinstance(body.get("sessions"), list)) else []
        sessions_amb = bool(body.get("sessions_ambiguous")) or any(
            isinstance(s, Mapping) and str(s.get("name") or "").strip() == "?" for s in sessions
        )
        target_tid = str(body.get("task_id") or "").strip()
        attempt_oid = str(body.get("attempt_op_id") or "").strip() or None
        # 清单 3（P0-V03）：严禁拿 op_id 顶替 sample_id 或拿服务端 now 顶替缺失 observed_at
        raw_ack_sid = str(body.get("sample_id") or "").strip()[:80]
        raw_ack_obs = body.get("observed_at")
        has_ack_obs = isinstance(raw_ack_obs, (int, float)) and not isinstance(raw_ack_obs, bool) and float(raw_ack_obs) > 0
        ack_has_sid = bool(raw_ack_sid and has_ack_obs)
        ack_sample_key = f"{provider_id}:{raw_ack_sid}" if ack_has_sid else None
        raw_ack_sseq = body.get("sample_seq")
        ack_sseq = int(raw_ack_sseq) if isinstance(raw_ack_sseq, int) and not isinstance(raw_ack_sseq, bool) and raw_ack_sseq > 0 else None
        ack_boot = str(body.get("boot_id") or "").strip()[:40] or None
        ack_obs_at = float(raw_ack_obs) if has_ack_obs else None
        # 清单 5（P0-V05）：严格读取 Provider 状态文件获取 inflight_ops，文件损坏直接抛错绝不按空放行对账
        pstat_cur = AG.provider_status(pid, t=now, strict_read=True)
        cur_inflight = frozenset(str(x) for x in (pstat_cur.get("inflight_ops") or []) if x)
        board_jobs = _prefetch_board_deps_for_pool(pid, now)
        events: list[dict[str, Any]] = []
        reconciled: list[dict[str, Any]] = []
        replayed: dict[str, Any] | None = None
        with DB.colab_write_tx("按 sessions 回执对账 Colab 池抢卡任务") as conn:
            row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if row is not None:
                pstate = _json_loads_dict(row[9])
                grab = _norm_colab_grab(pstate.get("grab"))
                sw_ack, _ = _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=pid, owner=str(row[1]), events=events)
                if op_id and op_id in grab["processed_ops"]:
                    cached = dict((grab["processed_ops"][op_id] or {}).get("result") or {})
                    replayed = {**cached, "idempotent_replay": True}
                    if sw_ack:
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
                else:
                    _, sync_changed, _gone = _sync_warm_cards_from_sessions(
                        grab, sessions, now,
                        pid=pid,
                        sessions_ok=sessions_ok,
                        sessions_ambiguous=sessions_amb,
                        sample_key=ack_sample_key,
                        sample_seq=ack_sseq,
                        provider_id=str(provider_id),
                        boot_id=ack_boot,
                        observed_at=ack_obs_at,
                        has_sample_identity=ack_has_sid,
                        from_reconciled=bool(pstat_cur.get("reconciled", True)),
                        defer_watermark=True,
                    )
                    for gt in grab["tasks"]:
                        if gt.get("status") == "needs_reconcile" or (
                            target_tid and str(gt.get("id") or "") == target_tid and gt.get("status") == "submitting"
                        ):
                            reconciled.append(_reconcile_task_with_sessions_in_tx(
                                conn, pid, str(row[1]), gt, grab, sessions, now,
                                sessions_ok=sessions_ok,
                                sessions_ambiguous=sessions_amb,
                                reconcile_op_id=op_id or None,
                                attempt_op_id=attempt_oid,
                                inflight_ops=cur_inflight,
                                sample_key=ack_sample_key,
                                sample_seq=ack_sseq,
                                provider_id=str(provider_id),
                                boot_id=ack_boot,
                                observed_at=ack_obs_at,
                                has_sample_identity=ack_has_sid,
                                from_reconciled=bool(pstat_cur.get("reconciled", True)),
                                board_jobs=board_jobs,
                                events=events,
                            ))
                    detail = {"reconciled": reconciled, "sessions_ok": sessions_ok, "sessions_ambiguous": sessions_amb}
                    _record_processed_op(grab, op_id, "sessions", detail, ts)
                    if sw_ack or sync_changed or reconciled or op_id:
                        if ack_has_sid:
                            _advance_sample_watermark_in_tx(
                                grab,
                                pid=pid,
                                snapshot_seq=None,
                                sample_key=ack_sample_key,
                                sample_seq=ack_sseq,
                                provider_id=str(provider_id),
                                boot_id=ack_boot,
                                observed_at=ack_obs_at,
                                has_sample_identity=True,
                            )
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
                    elif ack_has_sid:
                        _update_mem_watermark(
                            pid,
                            observed_at=ack_obs_at,
                            sample_seq=ack_sseq,
                            provider_id=str(provider_id),
                            boot_id=ack_boot,
                        )
        flush_pool_side_effects(pid, t=now)
        if replayed is not None:
            detail = replayed
        elif events:
            log_events(events, now)
    elif op == "stop":
        detail = _handle_stop_ack(pid, op_id, body, now, rng)
    elif op == "keepalive":
        detail = _handle_keepalive_ack(pid, op_id, body, now)
    return {**ack_res, "detail": detail}


def adopt_manual_session(
    pool_id: str,
    session_name: str,
    *,
    who: Actor | str | None,
    host_id: str | None = None,
    instance_id: str | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """将本账号在线手工 `colab launch` 热卡一键收编为池 `warm_idle` 热卡（防抢在途实例、幂等防覆盖、严守 max_concurrent，P1-01/P1-02/P1-03）。"""
    LS.need("收编手工 Colab 热卡")
    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    sname = _clean_str(session_name, "session_name", 80, required=True)
    assert sname is not None
    if sname == "?":
        raise ColabPoolError(400, "无法收编无本地名称的孤儿会话，请先在供给侧核对")
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or (colab_pool_owner(pid) or "")

    from . import agent as AG
    pstat = AG.provider_status(pid, t=now)
    if not (pstat["online"] and pstat["reconciled"]):
        raise ColabPoolError(409, f"Colab 池 {pid} 的供给侧守护当前离线或尚未对账，无法收编手工热卡")
    live_sess = next((s for s in (pstat.get("sessions") or []) if str(s.get("name") or "") == sname), None)
    if live_sess is None:
        raise ColabPoolError(404, f"供给侧当前活跃会话中找不到 {sname}，请确认该会话正在运行")

    # 铁律 3（P1-Q01）：收编手工热卡前先执行切主冻结检查并落库，已冻结时直接 409 拒绝生成新 launching 预留
    if is_pool_lease_frozen(pid, t=now):
        raise ColabPoolError(409, f"Colab 池 {pid} 因主备切换已整池冻结，请先核实并解冻后再收编手工热卡")

    board_jobs = _prefetch_board_deps_for_pool(pid, now)
    absorbed_job: dict[str, Any] | None = None
    already_adopted = False
    with DB.colab_write_tx("收编手工 Colab 热卡入池") as conn:
        owner = colab_pool_owner(pid)
        assert owner is not None
        _ensure_pool_row_in_tx(conn, owner, t=now)
        _require_member_in_tx(conn, pid, who)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        pstate = _json_loads_dict(row[9])
        grab = _norm_colab_grab(pstate.get("grab"))
        targets = _pool_effective_targets(row, grab)

        # 严禁手工收编正在自动抢卡/对账中的在途会话（P1-01）
        inflight_snames = {
            str((t.get("attempt") or {}).get("session_name") or "").strip()
            for t in (grab.get("tasks") or [])
            if isinstance(t, Mapping) and t.get("status") in ("submitting", "running", "needs_reconcile")
        }
        if sname in inflight_snames:
            raise ColabPoolError(409, f"会话 {sname} 正在自动抢卡/对账流程中，不能手工收编")

        existing_card = (grab.get("warm_cards") or {}).get(sname)
        if isinstance(existing_card, dict) and (sname in (grab.get("adopted_sessions") or {}) or is_managed_session_name(sname)):
            already_adopted = True
            card = copy.deepcopy(existing_card)
        else:
            acc = _ACCEL_CANON.get(str(live_sess.get("accel") or "CPU").strip().lower(), str(live_sess.get("accel") or "CPU"))
            hm = bool(live_sess.get("high_mem"))
            eff_hid = _clean_str(host_id, "host_id", 64) if host_id else (str(live_sess.get("host_id") or "") or _new_host_id_for_session(sname))
            eff_iid = _clean_str(instance_id, "instance_id", 64) if instance_id else (str(live_sess.get("instance_id") or "") or f"inst-{secrets.token_hex(5)}")
            open_att = conn.execute(
                "SELECT attempt_id, status FROM colab_attempts WHERE host_id = ? AND status IN ('running', 'stopping') LIMIT 1",
                (eff_hid,),
            ).fetchone()
            if open_att is not None:
                raise ColabPoolError(409, f"会话 {sname}（{eff_hid}）已有未结束执行尝试 {open_att[0]}，不能重复收编")
            grab.setdefault("adopted_sessions", {})[sname] = {
                "session_name": sname,
                "adopted_by": actor,
                "adopted_at": round(now, 3),
                "accel": acc,
                "high_mem": hm,
                "endpoint": str(live_sess.get("endpoint") or ""),
                "host_id": eff_hid,
                "instance_id": eff_iid,
            }
            adopt_base = _provider_sample_baseline(pid, grab)
            card = {
                "session_name": sname,
                "host_id": eff_hid,
                "instance_id": eff_iid,
                "endpoint": str(live_sess.get("endpoint") or ""),
                "accel": acc,
                "high_mem": hm,
                "state": "warm_idle",
                "adopted": True,
                "adopted_by": actor,
                "created_at": round(now, 3),
                "first_idle_at": round(now, 3),
                "idle_since": round(now, 3),
                "last_seen": round(now, 3),
                "job_id": None,
                "attempt_id": None,
            }
            if _has_provider_baseline(adopt_base):
                card["created_prov_base"] = adopt_base
            grab.setdefault("warm_cards", {})[sname] = card
            grab.get("recently_stopped", {}).pop(sname, None)

            if _session_matches_targets(card, targets) and not grab.get("lease_frozen"):
                qjob = _next_queued_job_in_conn(
                    conn, pid, grab=grab, include_inflight_grabs=False, board_jobs=board_jobs, card=card, now=now,
                )
                if qjob is not None:
                    res_b = _reserve_warm_card_launch_in_tx(conn, pid, card, qjob, grab, now)
                    if res_b.get("bound"):
                        absorbed_job = {"job_id": qjob["job_id"], "project": qjob["project"], "job_name": qjob["job_name"], **res_b}

            _save_grab_in_tx(conn, pid, pstate, grab, now)
            card = copy.deepcopy(card)

    if already_adopted:
        return {"ok": True, "pool_id": pid, "card": card, "absorbed": None, "already_adopted": True}

    flush_pool_side_effects(pid, t=now)
    log_events([{
        "kind": "pool",
        "host": pid,
        "who": actor,
        "msg": f"{actor} 将手工会话 {sname}（{card['accel']}）一键收编为 Colab 池 {pid} 热卡"
               + (f"，并预约接管任务 {absorbed_job['job_name']}" if absorbed_job else ""),
    }], now)
    return {"ok": True, "pool_id": pid, "card": card, "absorbed": absorbed_job}


def update_colab_grab_settings(
    pool_id: str,
    body: Mapping[str, Any],
    *,
    who: Actor | str | None,
    t: float | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """池主更新 Colab 池自动抢卡巡检节奏 [min_min, max_min]、默认守候时长或有序 targets 档位。"""
    LS.need("更新 Colab 池抢卡配置")
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    if not isinstance(body, Mapping):
        raise ColabPoolError(400, "请求体须为 JSON 对象")
    owner = colab_pool_owner(pid)
    assert owner is not None
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or owner

    with DB.colab_write_tx("更新 Colab 池抢卡配置") as conn:
        _ensure_pool_row_in_tx(conn, owner, t=now)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        pstate = _json_loads_dict(row[9])
        grab = _norm_colab_grab(pstate.get("grab"))
        if any(k in body for k in ("min_min", "max_min", "default_wait_h")):
            try:
                grab["settings"] = FG.validate_settings(dict(body), grab.get("settings"))
            except FG.GrabError as exc:
                raise ColabPoolError(exc.code, str(exc)) from None
            grab["settings_rev"] = int(grab.get("settings_rev") or 0) + 1
            FG.ensure_waiting_next_check(grab, now, rng=rng, force_recalc=True)
        if "targets" in body:
            if body.get("targets") is None:
                grab["targets"] = []
                grab["ineligible_tiers"] = {}
                _refresh_unsubmitted_task_targets(grab, _pool_effective_targets(row, grab), round(now))
            else:
                new_t = normalize_colab_targets(body.get("targets"), strict=True)
                grab["targets"] = new_t
                grab["ineligible_tiers"] = {}
                _refresh_unsubmitted_task_targets(grab, new_t, round(now))
        if body.get("clear_ineligible"):
            grab["ineligible_tiers"] = {}
        unfroze = False
        cur_cgen = int(grab.get("control_gen") or 0)
        if body.get("unfreeze"):
            grab["lease_frozen"] = False
            grab["lease_owner"] = LS.ident()
            unfroze = True
            # unfreeze 仅解除切主冻结，绝不误清池主手工取消产生的 suppressed_jobs（P2-04）
        if body.get("clear_suppressed"):
            grab["suppressed_jobs"] = {}
        _save_grab_in_tx(conn, pid, pstate, grab, now)
        out = {
            "settings": copy.deepcopy(grab["settings"]),
            "targets": _pool_effective_targets(row, grab),
            "lease_frozen": bool(grab.get("lease_frozen")),
        }
    if unfroze:
        from . import agent as AG
        p_cgen = int(AG.provider_status(pid).get("control_gen") or 0)
        new_max = AG.provider_refresh_deferred_gens(pid, max(cur_cgen, p_cgen))
        if new_max > cur_cgen:
            with DB.colab_write_tx("解冻后同步推进 Colab 池控制代次") as conn2:
                r2 = conn2.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
                if r2 is not None:
                    ps2 = _json_loads_dict(r2[0])
                    g2 = _norm_colab_grab(ps2.get("grab"))
                    if new_max > int(g2.get("control_gen") or 0):
                        g2["control_gen"] = new_max
                        _save_grab_in_tx(conn2, pid, ps2, g2, now)
    log_events([{"kind": "grab", "host": pid, "who": actor, "msg": f"{actor} 更新了 Colab 池 {pid} 的自动抢卡配置"}], now)
    return {"ok": True, "pool_id": pid, **out}


def control_colab_grab_task(
    pool_id: str,
    action: str,
    task_id: str,
    *,
    who: Actor | str | None,
    reason: str | None = None,
    t: float | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """池主对 Colab 池自动抢卡任务执行 pause / resume / cancel / reconcile（严格复用 fleetgrab 状态约束）。"""
    LS.need(f"Colab 池抢卡操作 {action}")
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    if action not in ("pause", "resume", "cancel", "reconcile"):
        raise ColabPoolError(400, f"不支持的抢卡动作：{action}")
    tid = str(task_id or "").strip()
    if not tid:
        raise ColabPoolError(400, "缺少抢卡任务 id")
    now = util.now() if t is None else float(t)
    ts = round(now)
    owner = colab_pool_owner(pid) or ""
    actor = _actor_name(who) or owner

    with DB.colab_write_tx(f"Colab 池抢卡 {action}") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            raise ColabPoolError(404, f"找不到 Colab 池 {pid}")
        pstate = _json_loads_dict(row[9])
        grab = _norm_colab_grab(pstate.get("grab"))
        task = next((x for x in grab["tasks"] if str(x.get("id") or "") == tid), None)
        if task is None:
            raise ColabPoolError(404, f"找不到抢卡任务 {tid}")
        st = str(task.get("status") or "")
        att = task.get("attempt") if isinstance(task.get("attempt"), dict) else None
        sent = bool(att and att.get("submit_sent") and not att.get("refused"))

        if action == "pause":
            if st in FG.TERMINAL_STATUSES:
                raise ColabPoolError(409, f"任务 {tid} 已结束（{st}），无法暂停")
            if st in FG.NO_CANCEL_STATUSES or sent:
                raise ColabPoolError(409, f"任务 {tid} 处于 {st} 阶段，请先完成只读对账")
            task["status"] = "paused"
            task["last_note"] = reason or "已人工暂停"
        elif action == "resume":
            if st not in ("paused", "tripped"):
                raise ColabPoolError(409, f"只有 paused / tripped 任务可以恢复（当前 {st}）")
            if sent:
                raise ColabPoolError(409, f"任务 {tid} 存在在途提交记录，禁止直接恢复，请先执行对账")
            task["status"] = "waiting"
            task["err_count"] = 0
            task["last_err"] = None
            task["last_reason"] = None
            task["next_retry_at"] = None
            task["matched_target"] = None
            task["last_note"] = "已人工核对并恢复抢卡"
            grab["lease_owner"] = LS.ident()
            grab["lease_frozen"] = False
            grab["error_streak"] = 0
            if isinstance(task.get("job_id"), int):
                grab.get("suppressed_jobs", {}).pop(str(task["job_id"]), None)
            FG.ensure_waiting_next_check(grab, now, rng=rng, force_recalc=True)
        elif action == "cancel":
            if st in FG.TERMINAL_STATUSES:
                raise ColabPoolError(409, f"任务 {tid} 已结束（{st}）")
            if st in FG.NO_CANCEL_STATUSES or sent:
                raise ColabPoolError(409, f"任务 {tid} 处于 {st} 阶段，禁止草率取消，请先只读对账")
            task["status"] = "cancelled"
            task["done_at"] = ts
            task["last_note"] = "已取消"
            if isinstance(task.get("job_id"), int):
                grab.setdefault("suppressed_jobs", {})[str(task["job_id"])] = ts
        elif action == "reconcile":
            if st not in ("needs_reconcile", "submitting") and not (st == "paused" and sent):
                raise ColabPoolError(409, f"任务 {tid} 当前状态 {st} 无需对账")
            rec_op = f"rec-{secrets.token_hex(6)}"
            if st in ("submitting", "paused"):
                task["status"] = "needs_reconcile"
                if isinstance(att, dict):
                    att["stage"] = "needs_reconcile"
            task["reconcile_op_id"] = rec_op
            grab["control_gen"] = int(grab.get("control_gen") or 0) + 1
            _queue_outbox_in_tx(
                grab, "sessions",
                {
                    "pool_id": pid,
                    "reason": "manual_reconcile",
                    "task_id": tid,
                    "attempt_op_id": att.get("op_id") if isinstance(att, Mapping) else None,
                },
                rec_op, now,
            )
            task["last_note"] = f"已冻结并向供给侧下发只读 sessions 对账请求（{rec_op}）"

        task["rev"] = int(task.get("rev") or 0) + 1
        task["updated_at"] = ts
        _save_grab_in_tx(conn, pid, pstate, grab, now)
        task_copy = copy.deepcopy(task)

    flush_pool_side_effects(pid, t=now)
    if action == "resume":
        from . import agent as AG
        with DB.colab_read_conn() as rconn:
            r_cgen = rconn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone() if rconn is not None else None
        base_g = int(_norm_colab_grab(_json_loads_dict(r_cgen[0]).get("grab")).get("control_gen") or 0) if r_cgen is not None else 0
        p_cgen = int(AG.provider_status(pid).get("control_gen") or 0)
        new_max = AG.provider_refresh_deferred_gens(pid, max(base_g, p_cgen))
        if new_max > base_g:
            with DB.colab_write_tx("恢复任务解冻后同步推进控制代次") as conn2:
                r2 = conn2.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
                if r2 is not None:
                    ps2 = _json_loads_dict(r2[0])
                    g2 = _norm_colab_grab(ps2.get("grab"))
                    if new_max > int(g2.get("control_gen") or 0):
                        g2["control_gen"] = new_max
                        _save_grab_in_tx(conn2, pid, ps2, g2, now)
    log_events([{"kind": "grab", "host": pid, "who": actor, "msg": f"{actor} 对 Colab 池 {pid} 抢卡任务 {tid} 执行 {action}"}], now)
    return {"ok": True, "pool_id": pid, "task": task_copy}


def pool_host_summary(
    pool_id: str,
    *,
    pstate: Mapping[str, Any] | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """生成附带在总览池卡中的轻量供给侧与抢卡摘要（零敏感字段）。"""
    from . import agent as AG
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else float(t)
    pstat = AG.provider_status(pid, t=now)
    grab = _norm_colab_grab((pstate or {}).get("grab"))
    sessions = pstat.get("sessions") or []
    adoptable = [
        s for s in sessions
        if isinstance(s, Mapping) and str(s.get("name") or "") not in ("", "?") and not is_pool_owned_session(s.get("name"), grab)
    ]
    active_tasks = [x for x in grab["tasks"] if x.get("status") not in FG.TERMINAL_STATUSES]
    counts = {
        "waiting": sum(1 for x in active_tasks if x.get("status") == "waiting"),
        "submitting": sum(1 for x in active_tasks if x.get("status") in ("submitting", "running")),
        "paused": sum(1 for x in active_tasks if x.get("status") == "paused"),
        "attention": sum(1 for x in active_tasks if x.get("status") in FG.ATTENTION_STATUSES),
    }
    adoptable_items = [
        {
            "name": str(s["name"]),
            "accel": str(s.get("accel") or "CPU"),
            "high_mem": bool(s.get("high_mem")),
            "status": str(s.get("status") or "ACTIVE"),
            "host_id": s.get("host_id"),
            "instance_id": s.get("instance_id"),
        }
        for s in adoptable
    ]
    return {
        "provider_online": bool(pstat["online"] and pstat["reconciled"]),
        "provider_info": {
            "online": bool(pstat["online"]),
            "reconciled": bool(pstat["reconciled"]),
            "last_seen": pstat.get("last_seen"),
            "configured": bool(pstat.get("configured")),
        },
        "warm_cards_count": sum(1 for c in (grab.get("warm_cards") or {}).values() if isinstance(c, Mapping) and c.get("state") == "warm_idle"),
        "adoptable_sessions_count": len(adoptable_items),
        "adoptable_sessions": adoptable_items,
        "grab_summary": counts,
    }


def get_pool_host_view(pool_id: str, *, who: Actor | str | None, t: float | None = None) -> dict[str, Any]:
    """返回 Colab 池供给侧与自动抢卡完整脱敏视图（仅池主与授权成员可见，不限成员人数；非成员 403）。"""
    ensure_migrated()
    pid = need_pool_member(pool_id, who)
    now = util.now() if t is None else float(t)
    from . import agent as AG
    pstat = AG.provider_status(pid, t=now)
    is_own = is_owner(pid, who)
    with DB.colab_read_conn() as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone() if conn is not None else None
    pstate = _json_loads_dict(row[9]) if row is not None else {}
    grab = _norm_colab_grab(pstate.get("grab"))
    targets = _pool_effective_targets(row, grab) if row is not None else normalize_colab_targets(grab.get("targets"), strict=False)
    sessions = pstat.get("sessions") or []
    adoptable = [
        {
            "name": str(s["name"]),
            "accel": str(s.get("accel") or "CPU"),
            "high_mem": bool(s.get("high_mem")),
            "status": str(s.get("status") or "ACTIVE"),
            "host_id": s.get("host_id"),
            "instance_id": s.get("instance_id"),
        }
        for s in sessions
        if isinstance(s, Mapping) and str(s.get("name") or "") not in ("", "?") and not is_pool_owned_session(s.get("name"), grab)
    ]
    active_tasks = [copy.deepcopy(x) for x in grab["tasks"] if x.get("status") not in FG.TERMINAL_STATUSES]
    active_tasks.sort(key=FG.task_sort_key)
    history_tasks = [copy.deepcopy(x) for x in grab["tasks"] if x.get("status") in FG.TERMINAL_STATUSES]
    history_tasks.sort(key=lambda x: x.get("done_at") or x.get("updated_at") or 0, reverse=True)
    provider_view = dict(pstat)
    if not is_own:
        provider_view.pop("token", None)
    return {
        "ok": True,
        "pool_id": pid,
        "is_owner": is_own,
        "provider": provider_view,
        "targets": targets,
        "warm_cards": list((grab.get("warm_cards") or {}).values()),
        "adoptable_sessions": adoptable,
        "grab": {
            "rev": grab["rev"],
            "settings_rev": grab["settings_rev"],
            "settings": grab["settings"],
            "explicit_targets": bool(grab.get("targets")),
            "lease_frozen": bool(grab.get("lease_frozen")),
            "control_gen": grab["control_gen"],
            "next_check_at": grab["next_check_at"],
            "last_check": grab["last_check"],
            "tier_cool": grab["tier_cool"],
            "ineligible_tiers": grab["ineligible_tiers"],
            "rate_limit_until": grab["rate_limit_until"],
            "rate_limit_streak": grab["rate_limit_streak"],
            "error_streak": grab["error_streak"],
            "tasks": active_tasks,
            "history": history_tasks[:20],
        },
    }
