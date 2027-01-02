"""池标识、配置值、Drive 摘要、采样基线与抢卡状态读写。"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import secrets
import sqlite3
import threading
from pathlib import Path
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Iterable, Sequence

from .. import fleetgrab as FG
from . import dispatch_queue
from .card_lifecycle import pending_cancel
from .ownership import (
    COLAB_ACCEL_SPECS, VALID_COLAB_ACCELS, USER_ID_RE, valid_endpoint, web_session_key,
    ColabPoolError, canonical_pool_id, is_colab_pool_entry, colab_pool_id, colab_pool_owner,
)
from .grab_history import split_history
from .grab_policy import unavailable_delay, web_inflight_block
from .. import store as DB
from ..config import GIB, project_pauses
from ..worker import pure as WP
from ..state import load_json, state_dir

if TYPE_CHECKING:
    from ..config import Actor


_POOL_SELECT = (
    "SELECT pool_id, owner, label, max_concurrent, gpu_order, high_mem, default_timeout_min, "
    "default_max_cu, idle_release_s, provider_state, members_ver, created_at, updated_at FROM colab_pools"
)


DEFAULT_MAX_CONCURRENT = 5
PACK_POLICIES = ("pool", "same_user", "off")
DEFAULT_PACK_POLICY = PACK_POLICIES[0]
MAX_VM_SLOTS = 32  # 防失控安全护栏，正常并发按显存、RAM、CPU、GPU 利用率和清单 par 放行
INFLIGHT_GRAB_STATES = DB.INFLIGHT_GRAB_STATES
GRAB_TERMINAL = FG.TERMINAL_STATUSES | {"failed"}
PROBE_COOL_S = 1800
EMPTY_POOL_COOL_S = 60
MAX_CONCURRENT_LIMIT = 16
DEFAULT_TIMEOUT_MIN = 360
MAX_TIMEOUT_MIN = 1440
DEFAULT_IDLE_RELEASE_S = 3600
ADOPTED_INITIAL_IDLE_MIN_S = 900
MAX_IDLE_RELEASE_S = 86400
LABEL_MAX = 60
GPU_ORDER_MAX = 16
DRIVE_SUMMARY_MAX_BYTES = 8192
DRIVE_BYTES_MAX = 1 << 62
LOG_MAX_BYTES = 64 * 1024
CU_UNIT_SCALE = 10000
POOL_CU_LIMITS = ("min_balance_cu", "member_cu_limit")
CU_LEDGER_NOTE = "按余额差分与区间实测权重整数守恒估算，不与任务用量历史重复累计"
CU_LEDGER_KINDS = frozenset({"pool_job", "pool_idle", "personal", "external"})
JOB_STATUSES = frozenset({"queued", "running", "stopping", "done", "failed", "killed", "verify"})
UNFINISHED_STATUSES = frozenset({"queued", "running", "stopping", "verify"})
LEASE_ACTIVE_STATES = frozenset({"active", "releasing"})
LEASE_ALL_STATES = frozenset({"active", "releasing", "released", "expired"})
WARM_CARD_ACTIVE_STATES = frozenset({"busy", "running", "warm_idle", "start_pending", "launching"})
KILL_STAGE_LABELS: dict[str, str] = {
    "accepted": "停止已受理",
    "exited": "进程已退",
    "cleaned": "收尾完成",
    "released": "释卡已确认",
}
LOG_MAX_LINES = 1000
SNAPSHOT_LINES = 200
SNAPSHOT_BYTES = 16 * 1024
SNAPSHOT_CUT = "[前文已截断] "
_UNSET_BAL = object()
_LEGACY_COLAB_KEYS = frozenset({
    "balance", "rate", "active", "updated", "expire_at", "subscription",
    "last_ended_at", "active_at", "over_since", "over_project", "drive", "ledger",
    "drive_summary", "balance_updated", "metrics_updated",
})
_SHARED_PROVIDER_KEYS = ("balance", "updated", "balance_updated", "metrics_updated")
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
        from .. import agent as AG
        st = AG.provider_status(pid)
    except Exception as exc:  # noqa: BLE001 — 辅助水印读取不阻断调度
        dispatch_queue.failed(pid, "watermark", exc)
        return {}
    raw_obs = st.get("observed_at")
    obs = float(raw_obs) if isinstance(raw_obs, (int, float)) and not isinstance(raw_obs, bool) and float(raw_obs) > 0 else 0.0
    sseq = int(st.get("sample_seq") or 0)
    return {
        "provider_epoch": int(st.get("provider_epoch") or 0),
        "last_consumed_snapshot_seq": int(st.get("snapshot_seq") or 0),
        "last_observed_at": obs,
        "last_sample_seq": sseq,
        "last_sample_provider": str(st.get("provider_id") or "").strip() or None,
        "last_sample_boot": str(st.get("boot_id") or "").strip() or None,
        "sample_key": str(st.get("sample_key") or "").strip() or None,
        "seen_samples": list(st.get("seen_samples") or []),
        "retired_boots": list(st.get("retired_boots") or []),
    }


def _norm_provider_baseline(raw: object) -> dict[str, Any]:
    """归一化供给侧同源逻辑基线 {provider_epoch, boot_id, sample_seq, observed_at}（绝不混入看板墙钟，P1-2）。"""
    if isinstance(raw, Mapping):
        bid = str(raw.get("boot_id") or "").strip()[:40] or None
        raw_seq = raw.get("sample_seq")
        sseq = int(raw_seq) if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq > 0 else 0
        raw_obs = raw.get("observed_at")
        obs = round(float(raw_obs), 6) if isinstance(raw_obs, (int, float)) and not isinstance(raw_obs, bool) and float(raw_obs) > 0 else 0.0
        return {"provider_epoch": int(raw.get("provider_epoch") or 0), "boot_id": bid, "sample_seq": sseq, "observed_at": obs}
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and float(raw) > 0:
        return {"provider_epoch": 0, "boot_id": None, "sample_seq": 0, "observed_at": round(float(raw), 6)}
    return {"provider_epoch": 0, "boot_id": None, "sample_seq": 0, "observed_at": 0.0}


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
    if a["provider_epoch"] != b["provider_epoch"]:
        return max((a, b), key=lambda row: row["provider_epoch"])
    if a["boot_id"] and b["boot_id"] and a["boot_id"] != b["boot_id"]:
        return b
    return {
        "provider_epoch": b["provider_epoch"],
        "boot_id": b["boot_id"] or a["boot_id"],
        "sample_seq": max(int(a["sample_seq"]), int(b["sample_seq"])),
        "observed_at": round(max(float(a["observed_at"]), float(b["observed_at"])), 6),
    }


def _provider_sample_baseline(
    pid: str | None, grab: Mapping[str, Any], *,
    boot_id: str | None = None, sample_seq: int | None = None, observed_at: float | None = None,
) -> dict[str, Any]:
    """汇总当前已知的供给侧同源基线（仅取供给侧自身汇报过的 boot_id / sample_seq / observed_at，零看板墙钟）。"""
    base = _norm_provider_baseline(None)
    sources = (grab, _mem_watermark(pid), _persisted_provider_watermark(pid))
    epoch = max(int(src.get("provider_epoch") or 0) for src in sources)
    for src in sources:
        if int(src.get("provider_epoch") or 0) != epoch:
            continue
        sb = {
            "provider_epoch": epoch,
            "boot_id": str(src.get("last_sample_boot") or "").strip()[:40] or None,
            "sample_seq": int(src.get("last_sample_seq") or 0),
            "observed_at": float(src.get("last_observed_at") or 0.0),
        }
        base = _merge_provider_baseline(base, sb)
    explicit = _norm_provider_baseline({
        "provider_epoch": epoch, "boot_id": boot_id, "sample_seq": sample_seq, "observed_at": observed_at,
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
        pid, grab,
        boot_id=str(raw_bid).strip()[:40] if isinstance(raw_bid, str) and raw_bid.strip() else None,
        sample_seq=int(raw_seq) if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq > 0 else None,
        observed_at=float(raw_obs) if isinstance(raw_obs, (int, float)) and not isinstance(raw_obs, bool) and float(raw_obs) > 0 else None,
    )


def _is_sample_after_provider_baseline(
    base: Mapping[str, Any] | None, *, provider_epoch: int,
    boot_id: str | None, sample_seq: int | None, observed_at: float | None,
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
    if provider_epoch != b["provider_epoch"]:
        return bool(provider_epoch > b["provider_epoch"] and reconciled and (c_seq or c_obs))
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
    base: Mapping[str, Any] | None, *, provider_epoch: int,
    boot_id: str | None, sample_seq: int | None, observed_at: float | None,
) -> bool:
    """判断快照是否严格早于热卡诞生时的供给侧同源基线（同 boot_id 下序号或同源时钟倒退）。"""
    b = _norm_provider_baseline(base)
    b_boot = b.get("boot_id")
    b_seq = int(b.get("sample_seq") or 0)
    b_obs = float(b.get("observed_at") or 0.0)
    c_boot = str(boot_id or "").strip()[:40] or None
    if provider_epoch != b["provider_epoch"]:
        return provider_epoch < b["provider_epoch"]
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


def _advance_watermark(cur, *, provider_epoch, snapshot_seq, observed_at, sample_seq, provider_id, boot_id):
    """SQLite 与内存使用同一推进规则。切注册代次重置快照，切启动代次仅重置采样时钟。"""
    epoch = int(cur.get("provider_epoch") or 0)
    if provider_epoch < epoch:
        return False
    if provider_epoch > epoch:
        cur.update(last_consumed_snapshot_seq=0)
        cur.pop("consumed_samples", None)
    if snapshot_seq is not None:
        if snapshot_seq <= int(cur.get("last_consumed_snapshot_seq") or 0):
            return False
        cur["last_consumed_snapshot_seq"] = snapshot_seq
    cur["provider_epoch"] = provider_epoch
    if provider_epoch > epoch or not _same_sample_stream(cur, provider_id, boot_id):
        cur.update(last_observed_at=0.0, last_sample_seq=0, last_sample_provider=None, last_sample_boot=None)
    cur["last_observed_at"] = max(float(cur.get("last_observed_at") or 0), round(observed_at or 0.0, 6))
    cur["last_sample_seq"] = max(int(cur.get("last_sample_seq") or 0), sample_seq or 0)
    cur["last_sample_provider"] = provider_id or cur.get("last_sample_provider")
    cur["last_sample_boot"] = boot_id or cur.get("last_sample_boot")
    return True


def _update_mem_watermark(pid: str | None, **sample: Any) -> None:
    if not pid:
        return
    key = (str(state_dir()), str(pid))
    with _MEM_WM_LOCK:
        _advance_watermark(_MEM_WATERMARKS.setdefault(key, {}), **sample)


def _max_batch_lines() -> int:
    from .. import queuectl as QCTL
    return int(QCTL.MAX_BATCH_LINES)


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
    from .. import users as U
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


def _mapping_or_empty(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _provider_row(conn: sqlite3.Connection, pid: str) -> tuple[Any, ...] | None:
    """保留缺行与空状态的区别，迁移及只读回退依赖此判定。"""
    return conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()


def _write_provider_state_in_tx(
    conn: sqlite3.Connection, pid: str, state: dict[str, Any], *, updated_at: float | None = None,
) -> None:
    """投递与补偿只写状态。业务更新时间和版本推进由各事务决定。"""
    raw = _json_dumps(state)
    if updated_at is None:
        conn.execute("UPDATE colab_pools SET provider_state = ? WHERE pool_id = ?", (raw, pid))
    else:
        conn.execute(
            "UPDATE colab_pools SET provider_state = ?, updated_at = ? WHERE pool_id = ?",
            (raw, updated_at, pid),
        )


def _json_value(raw: object) -> Any:
    if isinstance(raw, str) and raw:
        if raw == "{}":
            return {}
        if raw == "[]":
            return []
        try:
            return json.loads(raw)
        except ValueError:
            pass
    return None


def _json_loads_dict(raw: object) -> dict[str, Any]:
    val = _json_value(raw)
    return val if isinstance(val, dict) else {}


def _json_loads_list(raw: object) -> list[Any]:
    val = _json_value(raw)
    return val if isinstance(val, list) else []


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


def lease_work_dir(aid: str) -> str:
    """冷启、复用和日志读取共用的租约工作目录。"""
    return f"/tmp/labmon/leases/{aid}/work"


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


_LOG_SECRET = re.compile(
    r"(?i)\b(?:lmcp_|lma_|lm_|ya29\.)[\w.~-]+|"
    r"\b(?:[\w-]*(?:token|password|secret|api[_-]?key)|authorization|cookie)[\"']?\s*[:=]\s*[^\r\n]+"
)


def clean_log(text: str) -> str:
    """先隐藏认证头、凭据参数和独立令牌，再截尾，避免截断暴露部分凭据。"""
    from ..colab_drive_sync import redact_secrets
    return _LOG_SECRET.sub("<已隐藏>", redact_secrets(text))


def log_snapshot(text: str, *, truncated: bool = False) -> str:
    lines = WP.log_lines(clean_log(text))
    tail, cut = _truncate_utf8_tail("\n".join(lines[-SNAPSHOT_LINES:]), SNAPSHOT_BYTES)
    if truncated or cut or len(lines) > SNAPSHOT_LINES:
        tail = SNAPSHOT_CUT + _truncate_utf8_tail(tail, SNAPSHOT_BYTES - len(SNAPSHOT_CUT.encode()))[0]
    return tail


def normalize_drive_summary(
    raw: object,
    members: Iterable[str],
    *,
    drive: Mapping[str, Any] | None = None,
    at: float | None = None,
    owner: str = "",
) -> dict[str, Any]:
    """规整池级 Drive 摘要结构（唯一实现，#1169）：
    - `shared`：公共资产占用字节数（严格 int >= 0）；
    - `by_user`：`{user: {"bytes": int, "in_pool": bool}}`，用户名规范去重（防大小写重复），
      对象条目必含显式 `bytes`，`in_pool` 实时对照当前池成员集合计算（离池残留标 False）；
    - `trash`：回收站字节数（严格 int >= 0）；
    - `at`：采集时间戳（可选）。
    """
    from .. import colab_drive_fields as CD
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
                    if isinstance(uval, Mapping):
                        CD.copy_folder_id(uval, by_user[uk_norm])
                        if "incoming_bytes" in uval:
                            by_user[uk_norm]["incoming_bytes"] = _nonneg_int(uval["incoming_bytes"], "incoming_bytes")
                        if isinstance(uval.get("project_dirs"), list):
                            by_user[uk_norm]["project_dirs"] = CD.drive_dirs(uval["project_dirs"], rank=False)
                        elif isinstance(uval.get("projects"), Mapping):
                            by_user[uk_norm]["project_dirs"] = CD.drive_dirs(
                                dict(name=name, bytes=size) for name, size in uval["projects"].items()
                            )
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
    if isinstance(raw, Mapping) and isinstance(raw.get("shared_dirs"), list):
        out_sum["shared_dirs"] = CD.drive_dirs(raw["shared_dirs"], public=True, rank=False)
    was_truncated = bool(isinstance(raw, Mapping) and (raw.get("truncated") or raw.get("by_user_truncated")))
    if was_truncated:
        out_sum["truncated"] = True
    if isinstance(raw, Mapping) and "incoming_bytes" in raw:
        out_sum["incoming_bytes"] = _nonneg_int(raw["incoming_bytes"], "incoming_bytes")
    if isinstance(raw, Mapping) and "users_bytes" in raw:
        out_sum["users_bytes"] = _nonneg_int(raw["users_bytes"], "drive_summary.users_bytes")
    CD.trim_drive_details(out_sum, {}, out_sum, DRIVE_SUMMARY_MAX_BYTES, owner=owner, compact=True)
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


SINGLE_SHAPE_ACCELS = frozenset(k.upper() for k, spec in COLAB_ACCEL_SPECS.items() if not spec["supports_high_mem"])
_ACCEL_CANON: dict[str, str] = {x.lower(): x for x in VALID_COLAB_ACCELS}
MANAGED_SESSION_PREFIX = "labmon-pool-"
LIVE_SESSION_STATUSES = ("ACTIVE", "RUNNING", "CONNECTED")
GRAB_SUBMIT_TIMEOUT_S = 180.0
GRAB_RECONCILE_ATTENTION_GRACE_S = 180
CREATE_CONFLICTS = ("identity_conflict", "anonymous_endpoint")
GRAB_LAUNCH_GRACE_S = 240.0
GRAB_WEB_GUIDE_WAIT_S = 1200
# 同档连续 503 的起步冷却。
GRAB_503_COOL_S = 30
GRAB_TRANSIENT_TIER_COOL_S = 90
GRAB_TRANSIENT_TIER_FAIL_THRESHOLD = 2
GRAB_429_BASE_S = 60.0
GRAB_429_CAP_S = 900.0
GRAB_PROCESSED_OPS_LIMIT = 200
GRAB_STOP_RETRY_BASE_S = 30.0
GRAB_STOP_RETRY_CAP_S = 300.0
GRAB_STOP_ALERT_STREAK = 3
GRAB_LAUNCH_FAIL_TRIP = 3
GRAB_MAX_TARGETS = 8
GRAB_MIN_INTERVAL_S = FG.MIN_INTERVAL_S
GRAB_DEFAULT_INTERVAL_S = 30
GRAB_MAX_INTERVAL_S = FG.MAX_INTERVAL_S
GRAB_DEFAULT_SETTINGS: dict[str, int | None] = {
    "interval_s": GRAB_DEFAULT_INTERVAL_S,
    "default_wait_h": None,
}


def normalize_colab_grab_settings(raw: object) -> dict[str, int | None]:
    """Colab 池抢卡巡检配置唯一读规范化（复用 fleetgrab.normalize_grab_settings，默认 30 秒 / 无限守候）。"""
    return FG.normalize_grab_settings(
        raw, default_interval_s=GRAB_DEFAULT_INTERVAL_S, default_wait_h=None,
    )


def validate_colab_grab_settings(
    raw: Mapping[str, Any],
    current: Mapping[str, Any] | None = None,
) -> dict[str, int | None]:
    """Colab 池抢卡巡检配置唯一写校验（复用 fleetgrab.validate_grab_settings：15–3600 整数秒与 default_wait_h）。"""
    try:
        return FG.validate_grab_settings(
            raw, current, default_interval_s=GRAB_DEFAULT_INTERVAL_S, default_wait_h=None,
        )
    except FG.GrabError as exc:
        raise ColabPoolError(exc.code, str(exc)) from None


def next_colab_check_at(now: float, settings: Mapping[str, Any]) -> int:
    """按 Colab 池固定 interval_s（整数秒）计算下次巡检时刻（复用 fleetgrab.next_check_at，零随机抖动）。"""
    return FG.next_check_at(now, settings, default_interval_s=GRAB_DEFAULT_INTERVAL_S)


def managed_session_prefix(owner: str) -> str:
    slug = re.sub(r"[^a-z0-9]", "", owner.lower())[:12] or "pool"
    return f"{MANAGED_SESSION_PREFIX}{slug}-"


def is_managed_session_name(name: object, *, owner: str | None = None) -> bool:
    """名称只识别候选，截断后的前缀不能授权操作。"""
    prefix = managed_session_prefix(owner) if owner else MANAGED_SESSION_PREFIX
    return isinstance(name, str) and name.startswith(prefix) and len(name) > len(prefix)


def is_pool_owned_session(session_name: object, grab: Mapping[str, Any] | None, *,
                          pool_id: str, origin_op_id: str | None = None) -> bool:
    if not grab or not isinstance(session_name, str) or session_name in ("", "?"):
        return False
    card = (grab.get("warm_cards") or {}).get(session_name) or {}
    if card.get("identity_conflict") or card.get("pool_id", pool_id) != pool_id:
        return False
    proof = (grab.get("adopted_sessions") or {}).get(session_name)
    if card.get("adopted") or card.get("attach_by") == "endpoint" or proof is not None:
        if not proof or not card or origin_op_id or proof.get("pool_id", pool_id) != pool_id:
            return False
        # 收编时的实例号会在冷启时换代，只有完整端点和收编方式贯穿整个生命周期。
        if card.get("attach_by") or proof.get("attach_by") or proof.get("endpoint"):
            return (adopted_binding(session_name, card) and proof.get("endpoint") == card["endpoint"]
                    and proof.get("attach_by", "name") == card.get("attach_by", "name")
                    and proof.get("session_name", session_name) == session_name)
        # 仅有收编人的旧记录须已有物理绑定，不能据此找回新端点。
        return bool(proof.get("adopted_by") and not card.get("adopted") and card.get("host_id") and card.get("instance_id"))
    owner = colab_pool_owner(pool_id)
    if not owner or not is_managed_session_name(session_name, owner=owner):
        return False
    origin = card.get("origin_op_id")
    if origin:
        return not origin_op_id or origin == origin_op_id
    if origin_op_id:
        op = (grab.get("processed_ops") or {}).get(origin_op_id) or {}
        result = op.get("result") or {}
        if op.get("op") == "new" and result.get("session_name") == session_name and result.get("action") in (
            "launched", "reassigned", "released_late", "frozen_held", "held"
        ):
            return True
    # 旧卡已有物理绑定；仅凭采样构造、尚未启动的空卡不能作为创建证明。
    if card.get("instance_id") and card.get("host_id") and not origin_op_id:
        return True
    for task in grab.get("tasks") or ():
        att = task.get("attempt") or {}
        if att.get("session_name") == session_name and att.get("op_id") and not att.get("refused"):
            if (not origin_op_id or att["op_id"] == origin_op_id) and (
                task.get("status") == "done" or att.get("reconcile_found")
            ):
                return True
    return False


def managed_unconfirmed_cards(grab: Mapping[str, Any], *, pool_id: str) -> list[Mapping[str, Any]]:
    cards = {}
    for name, card in (grab.get("warm_cards") or {}).items():
        if is_pool_owned_session(name, grab, pool_id=pool_id):
            cards[card.get("instance_id") or name] = card
    return list(cards.values())


def colab_tier_key(target: Mapping[str, Any]) -> str:
    """生成 Colab 档位唯一键（accel + high_mem）。"""
    acc = str(target.get("accel") or "CPU")
    hm = bool(target.get("high_mem")) and acc.upper() not in SINGLE_SHAPE_ACCELS
    return f"{acc}:{'hm' if hm else 'std'}"


# 旧 G4-hm、H100-hm 与 high_mem=True 对应同一固定规格。
_FIXED_TIER_ALIASES = {
    f"{acc}{suffix}": acc
    for acc in VALID_COLAB_ACCELS if acc.upper() in SINGLE_SHAPE_ACCELS
    for suffix in (":hm", "-hm")
}
_FIXED_TIER_KEYS = {
    old: None if acc in ("G4", "H100") else colab_tier_key({"accel": acc})
    for old, acc in _FIXED_TIER_ALIASES.items()
}
_TARGET_ACCEL_CANON = {**_ACCEL_CANON, **{old.lower(): acc for old, acc in _FIXED_TIER_ALIASES.items()}}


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
            canon = _TARGET_ACCEL_CANON.get(raw_acc.lower())
            if not canon:
                if strict:
                    raise ColabPoolError(400, f"第 {idx} 档不支持的加速器：{raw_acc!r}（支持 {'/'.join(VALID_COLAB_ACCELS)}）")
                continue
            items.append((canon, hm))
    else:
        for g in fallback_gpu_order:
            canon = _TARGET_ACCEL_CANON.get(str(g or "").strip().lower())
            if canon:
                items.append((canon, bool(fallback_high_mem)))

    out: list[dict[str, Any]] = []
    seen: set[tuple[str, bool]] = set()
    for acc, hm in items:
        # 旧请求可能同时列出固定规格的两档，合并到首次出现的顺位。
        fixed = acc.upper() in SINGLE_SHAPE_ACCELS
        if fixed:
            hm = False
        key = (acc, hm)
        if key in seen:
            if strict and not fixed:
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


def effective_cap(configured: int, grab: Mapping[str, Any], *, new_at: float | None = None) -> int:
    """唯一并发窗口。仅申请新卡时传入当前时刻，允许到期多试一张，未确认前不扩大签租与推演。"""
    detected = grab.get("detected_cap")
    if detected is None:
        return configured
    if new_at is not None:
        # 零卡短冷却只阻止 new。回补尚在途的槽位不能当作已开卡的证据，已有探测也不能重复签发。
        ready = new_at >= grab["next_probe_at"] and not any(
            t.get("status") in INFLIGHT_GRAB_STATES for t in grab.get("tasks", ())
        )
        return min(configured, detected + int(ready))
    if detected == 0:
        return configured
    return min(configured, detected)


def _concurrency_summary(configured: int, grab: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "pack_policy": grab.get("pack_policy", DEFAULT_PACK_POLICY),
        # 已统一自动探测，固定输出 "auto" 仅作只读兼容。
        "concurrency_mode": "auto", "max_concurrent": configured,
        "effective_cap": effective_cap(configured, grab),
        "detected_cap": grab.get("detected_cap"), "detected_cap_at": grab.get("detected_cap_at"),
        "next_probe_at": grab.get("next_probe_at"),
    }


def _probe_delay(count: int) -> int:
    return PROBE_COOL_S if count else EMPTY_POOL_COOL_S


def _record_session_cap(grab: dict[str, Any], count: int | None, now: float) -> None:
    grab.update(detected_cap=count, detected_cap_at=now if count is not None else None,
                next_probe_at=now + _probe_delay(count) if count is not None else None)


def _unavailable_key(tier_key: str) -> str:
    """旧键留给超时和断连，503 在同一张表中按原因区分。"""
    return "503:" + tier_key


def _clear_tier_transient_streak(grab: dict[str, Any], tier_key: str | None = None) -> None:
    """清除同档瞬断或 503 计数，两类失败不互相累加。"""
    streak_map = grab.get("tier_transient_streak")
    if not isinstance(streak_map, dict):
        return
    if tier_key:
        streak_map.pop(tier_key, None)
        if streak_map.pop(_unavailable_key(tier_key), None):
            # 同档并发申请可能在冷却期间成功。
            grab.get("tier_cool", {}).pop(tier_key, None)
    else:
        streak_map.clear()


def _cool_unavailable(grab, att, tk, ts, *, assign_ms=None, rng=None):
    """直接拒单与旧版对账落空共用。快速拒单只提高本轮档次，实际次数仍只加一。"""
    streaks = grab.setdefault("tier_transient_streak", {})
    streaks.pop(tk, None)
    key = _unavailable_key(tk)
    count = min(6, streaks.get(key, 0) + 1)
    streaks[key] = count
    fast = type(assign_ms) is int and 0 <= assign_ms < 5000
    stage = max(3, count + 1) if fast else count
    if stage < 3:
        interval = next_colab_check_at(ts, grab["settings"]) - ts
    else:
        interval = min(180, GRAB_503_COOL_S * 2 ** (stage - 3))
    delay = unavailable_delay(interval, rng)
    grab.setdefault("tier_cool", {})[tk] = ts + delay
    att["resume_after"] = tk
    return delay


def grab_reconcile_overdue(task: Mapping[str, Any], *, now: float) -> bool:
    """判断 needs_reconcile 任务是否已超过宽限窗或缺少有效 reconcile_at（保守视为超时）。"""
    if task.get("status") != "needs_reconcile":
        return False
    att = task.get("attempt")
    rec_at = att.get("reconcile_at") if isinstance(att, Mapping) else None
    if not isinstance(rec_at, (int, float)) or isinstance(rec_at, bool):
        return True
    rec_f = float(rec_at)
    if not math.isfinite(rec_f) or rec_f <= 0:
        return True
    age = float(now) - rec_f
    return age < -1.0 or age >= GRAB_RECONCILE_ATTENTION_GRACE_S


def is_quiet_reconciling_task(
    task: Mapping[str, Any],
    *,
    now: float,
    provider_online: bool = False,
    lease_frozen: bool = False,
) -> bool:
    """在线且未冻结、仅处常规 needs_reconcile 且未满宽限窗时视为正常自动核对中。"""
    return (
        not lease_frozen
        and bool(provider_online)
        and task.get("status") == "needs_reconcile"
        and task.get("last_reason") not in CREATE_CONFLICTS
        and not grab_reconcile_overdue(task, now=now)
    )


def grab_attention_reason(task, *, now, provider_online, lease_frozen):
    """池计数、提醒与任务行共用关注状态，自动核对宽限期不提醒。"""
    if task.get("status") in FG.ATTENTION_STATUSES and not is_quiet_reconciling_task(
            task, now=now, provider_online=provider_online, lease_frozen=lease_frozen):
        return task["status"]
    return None


def _blank_colab_grab() -> dict[str, Any]:
    return {
        "schema": FG.SCHEMA_VERSION,
        "concurrency_mode": "auto",
        "pack_policy": DEFAULT_PACK_POLICY,
        "rev": 0,
        "settings_rev": 0,
        "settings": dict(GRAB_DEFAULT_SETTINGS),
        "lease_owner": None,
        "lease_frozen": False,
        "control_gen": 0,
        "missing_sessions": {},
        "provider_epoch": 0,
        "last_consumed_snapshot_seq": 0,
        "last_observed_at": 0.0,
        "last_sample_seq": 0,
        "last_sample_provider": None,
        "last_sample_boot": None,
        "consumed_samples": [],
        "next_check_at": None,
        "last_check": None,
        "tier_cool": {},
        "tier_transient_streak": {},
        "ineligible_tiers": {},
        "rate_limit_until": None,
        "rate_limit_streak": 0,
        "error_streak": 0,
        "last_manual_sync_at": None,
        "targets": [],
        "warm_cards": {}, "orphan_candidates": {}, "guard_event_ids": [], "supply": {},
        "adopted_sessions": {},
        "recently_stopped": {},
        "processed_ops": {},
        "suppressed_jobs": {},
        "pending_outbox": [],
        "manual_stops": {},
        "pending_cancels": [],
        "pending_cleanups": [],
        "tasks": [],
    }


def _cancel_time(value, default=None):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else default


def _restore_recovery(card):
    from .card_lifecycle import cancelled, CANCEL_PHASES
    progress = card.get("recovery") or card.get("cancel_release")
    if not cancelled(progress):
        return
    if progress.get("phase") not in CANCEL_PHASES or not progress.get("cancel_probe_id"):
        progress["phase"] = "cancel_pending"
        progress.pop("sent_at", None)
        progress.pop("release_verified_at", None)
    progress.setdefault("cancelled_at", progress.get("requested_at", 0))
    progress.setdefault("cancel_after", progress["cancelled_at"])
    progress.setdefault("retry_at", progress["cancel_after"])
    progress.setdefault("retry_count", 0)
    progress.setdefault("warned", False)
    progress["provider_baseline"] = _norm_provider_baseline(progress.get("provider_baseline"))


def _cancel_protocol(data):
    from .. import colab_sync_receipts as SR
    attempts = data.get("compat_attempts", 0)
    step = data.get("last_step")
    mode = data.get("cancel_mode")
    block = data.get("cancel_block")
    cap = data.get("cancel_capability")
    protocol = data.get("cancel_protocol")
    return dict(cancel_protocol=protocol if type(protocol) is int and protocol in (1, 2) else 0,
                cancel_capability=cap if cap in SR.CAPABILITIES else None,
                cancel_block=block if isinstance(block, str) and block in SR.CANCEL_ERRORS else None,
                cancel_mode=mode if mode in ("probe_only", "compat") else "normal",
                compat_attempts=min(SR.COMPAT_LIMIT, attempts) if type(attempts) is int and attempts >= 0 else SR.COMPAT_LIMIT,
                last_step=step if step in SR.CANCEL_STEPS else None)


def cancel_progress(start, baseline, seen, raw=None):
    """撤销时长只用看板时间。供给采样和实例同步各自保留登记水位。"""
    data = raw or {}
    phase = data.get("phase")
    code = data.get("last_error_code")
    count = data.get("retry_count")
    return dict(**_cancel_protocol(data), started_at=start, provider_baseline=_norm_provider_baseline(baseline),
                agent_last_seen_at_start=_cancel_time(seen, 0),
                phase=phase if phase in ("pending", "verifying", "blocked", "attention", "cancelled") else "pending",
                retry_count=count if type(count) is int and count > 0 else 0,
                retry_at=_cancel_time(data.get("retry_at"), start),
                last_progress_at=_cancel_time(data.get("last_progress_at"), start),
                last_error_code=code if isinstance(code, str) and re.fullmatch("[a-z_]{1,32}", code) else None,
                acknowledged_at=_cancel_time(data.get("acknowledged_at")), warned=data.get("warned") is True,
                proof=data.get("proof") if isinstance(data.get("proof"), dict) else None)


def _restore_cancel(card):
    data = card.pop("cancel_progress", None)
    if not isinstance(data, dict) or not pending_cancel(card):
        return
    start = _cancel_time(data.get("started_at"))
    if start is not None:
        progress = cancel_progress(start, data.get("provider_baseline"), data.get("agent_last_seen_at_start"), data)
        if progress["proof"] != pending_cancel(card):
            progress.update(proof=None, acknowledged_at=None)
        card["cancel_progress"] = progress


def _norm_colab_grab(raw: object) -> dict[str, Any]:
    st = _blank_colab_grab()
    if not isinstance(raw, Mapping):
        return st
    policy = raw.get("pack_policy", DEFAULT_PACK_POLICY)
    st["pack_policy"] = policy if policy in PACK_POLICIES else "off"
    # 历史落盘池可能存有 concurrency_mode="manual" 或缺失，加载时统一规范为 "auto"；所有存量库写回后可删。
    st["concurrency_mode"] = "auto"
    for key in ("detected_cap", "detected_cap_at", "next_probe_at"):
        st[key] = raw.get(key)
    st["rev"] = int(raw.get("rev") or 0)
    st["settings_rev"] = int(raw.get("settings_rev") or 0)
    raw_set = raw.get("settings")
    if isinstance(raw_set, Mapping):
        st["settings"] = normalize_colab_grab_settings(raw_set)
    st["manual_stops"] = dict(raw.get("manual_stops") or {})
    for key in ("web_guide_since", "web_guide_notified_wave"):
        if key in raw:
            st[key] = raw[key]
    st["lease_owner"] = raw.get("lease_owner")
    st["lease_frozen"] = bool(raw.get("lease_frozen"))
    st["control_gen"] = int(raw.get("control_gen") or 0)
    st["missing_sessions"] = dict(raw.get("missing_sessions") or {})
    st["provider_epoch"] = int(raw.get("provider_epoch") or 0)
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
    raw_tts = raw.get("tier_transient_streak")
    st["tier_transient_streak"] = {
        str(k): int(v)
        for k, v in raw_tts.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and int(v) > 0 and str(k).strip()
    } if isinstance(raw_tts, Mapping) else {}
    st["ineligible_tiers"] = dict(raw.get("ineligible_tiers") or {}) if isinstance(raw.get("ineligible_tiers"), Mapping) else {}
    # G4、H100 旧版误传 --high-mem，失败记录不能用于标准档。各池写回新键且旧申请全部结案后可删。
    for old, key in _FIXED_TIER_KEYS.items():
        if key is None:
            for field in ("tier_cool", "ineligible_tiers", "tier_transient_streak"):
                st[field].pop(old, None)
            continue
        until = st["tier_cool"].pop(old, None)
        if isinstance(until, (int, float)):
            st["tier_cool"][key] = max(until, st["tier_cool"].get(key, 0))
        if old in st["ineligible_tiers"]:
            st["ineligible_tiers"].setdefault(key, st["ineligible_tiers"].pop(old))
        cnt = st["tier_transient_streak"].pop(old, None)
        if isinstance(cnt, int) and cnt > 0:
            st["tier_transient_streak"][key] = max(cnt, st["tier_transient_streak"].get(key, 0))
    st["rate_limit_until"] = raw.get("rate_limit_until")
    st["rate_limit_streak"] = int(raw.get("rate_limit_streak") or 0)
    st["error_streak"] = int(raw.get("error_streak") or 0)
    lms = raw.get("last_manual_sync_at")
    st["last_manual_sync_at"] = float(lms) if isinstance(lms, (int, float)) and not isinstance(lms, bool) and math.isfinite(float(lms)) and float(lms) > 0 else None
    st["targets"] = normalize_colab_targets(raw.get("targets"), strict=False) if raw.get("targets") else []
    for key in ("supply", "orphan_candidates"):
        st[key] = dict(raw.get(key) or {})
    st["guard_event_ids"] = list(raw.get("guard_event_ids") or [])[-128:]
    st["warm_cards"] = {
        str(k): dict(v) for k, v in (raw.get("warm_cards") or {}).items()
        if isinstance(v, (dict, Mapping)) and str(k).strip()
    } if isinstance(raw.get("warm_cards"), Mapping) else {}
    for card in st["warm_cards"].values():
        _restore_start_binding(card)
        _restore_cancel(card)
        _restore_recovery(card)
    st["adopted_sessions"] = {
        str(k): dict(v) for k, v in (raw.get("adopted_sessions") or {}).items()
        if isinstance(v, (dict, Mapping)) and str(k).strip()
    } if isinstance(raw.get("adopted_sessions"), Mapping) else {}
    rs_norm: dict[str, Any] = {}
    if isinstance(raw.get("recently_stopped"), Mapping):
        for k, v in (raw.get("recently_stopped") or {}).items():
            ks = str(k).strip()
            if not ks:
                continue
            if isinstance(v, (dict, Mapping)):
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
        if isinstance(v, (dict, Mapping)) and str(k).strip()
    } if isinstance(raw.get("processed_ops"), Mapping) else {}
    st["suppressed_jobs"] = {
        str(k): int(v) for k, v in (raw.get("suppressed_jobs") or {}).items()
        if str(k).strip().isdigit() and isinstance(v, (int, float)) and not isinstance(v, bool)
    } if isinstance(raw.get("suppressed_jobs"), Mapping) else {}
    po = raw.get("pending_outbox")
    st["pending_outbox"] = [dict(x) for x in po if isinstance(x, (dict, Mapping))] if isinstance(po, list) else []
    pcn = raw.get("pending_cancels")
    st["pending_cancels"] = [str(x).strip() for x in pcn if str(x or "").strip()][-128:] if isinstance(pcn, list) else []
    pc = raw.get("pending_cleanups")
    st["pending_cleanups"] = [dict(x) for x in pc if isinstance(x, (dict, Mapping))] if isinstance(pc, list) else []
    tasks = raw.get("tasks")
    st["tasks"] = [dict(x) for x in tasks if isinstance(x, (dict, Mapping))] if isinstance(tasks, list) else []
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


def stop_kind(record: Mapping[str, Any]) -> str:
    """仅显式标记能证明手动停卡，旧交付止损指令结清并过备份期后可删文案识别。"""
    if record.get("manual_stop") is True or record.get("release_kind") == "manual":
        return "manual"
    if record.get("release_kind") == "delivery_expired" or (record.get("release_reason") or record.get("reason")) in (
        "结果抢救硬窗届满，交付未确认，执行止损", "共享槽结果抢救期满", "结果抢救期满"
    ):
        return "delivery_expired"
    return record["release_kind"] if record.get("release_kind") in ("idle", "lifetime", "orphan", "launch_failed") else "automatic"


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
    if "recovery_token" in payload or "recovery_op_id" in payload:
        raise ColabPoolError(409, "恢复任务只能随心跳下发")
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
    if op == "new" and summary.get("action") == "cooled_503":
        # 旧供给端会保留 503 创建意图，顺延换轮后也要能按原操作号结案。
        pops[str(op_id)]["resolved"] = True
    if len(pops) > GRAB_PROCESSED_OPS_LIMIT:
        ordered = sorted(pops.items(), key=lambda kv: int((kv[1] or {}).get("at") or 0))
        grab["processed_ops"] = dict(ordered[-GRAB_PROCESSED_OPS_LIMIT:])


def _grab_already_delivered(pid: str, task: Mapping[str, Any], inflight: frozenset[str]) -> bool:
    """派发记录或在途记录任一命中，原抢卡就仍占槽。"""
    from .. import agent as AG
    attempt = task.get("attempt")
    if not isinstance(attempt, Mapping):
        return False
    op_id = str(attempt.get("op_id") or "").strip()
    return bool(
        attempt.get("last_delivered_at") or attempt.get("first_delivered_at")
        or (op_id and (op_id in inflight or AG.provider_op_was_delivered(pid, op_id)))
    )


_JOB_ACCELS = tuple(name for name, spec in COLAB_ACCEL_SPECS.items() if spec["type"] in ("GPU", "CPU"))


def normalize_job_gpu(raw: object) -> str:
    """任务与队列共用机型顺位。保留首次出现的位置，CPU 不能作为 GPU 的候补。"""
    if not isinstance(raw, str):
        raise ColabPoolError(400, "gpu 须为逗号分隔的机型字符串")
    if re.search(r"\s,|,\s", raw):
        raise ColabPoolError(400, "gpu 候选机型之间不能有空格")
    order: dict[str, None] = {}
    for token in raw.split(","):
        key = token.strip().lower()
        name = "CPU" if key == "none" else _ACCEL_CANON.get(key)
        if (name and name not in _JOB_ACCELS) or re.fullmatch(r"v\d+(?:e\d+|-\d+)", key):
            raise ColabPoolError(400, f"TPU {token} 暂不支持按 GPU 队列调度")
        if not name:
            raise ColabPoolError(400, f"gpu 包含无效机型 {token!r}，可选 {'/'.join(_JOB_ACCELS)}")
        order[name] = None
    if "CPU" in order and len(order) > 1:
        raise ColabPoolError(400, "gpu=CPU 不能与其他机型混用")
    return ",".join(order)


def _drive_hints(cmd):
    from .. import colab_drive_sync as DS
    if not any(k in cmd for k in ("drive=", "pull=", "public=")):
        return {}
    tail = cmd[len(WP.job_body(cmd)):].lstrip()
    out = {}
    # 只有下一项键值提示才能结束目录，不能把含空格或逗号的路径静默截短。
    for token in re.split(r"(?:\s*,\s*|\s+)(?=[\w-]+=)", tail[1:].strip() if tail.startswith("#") else ""):
        key, sep, value = token.partition("=")
        if key not in ("drive", "pull", "public") or not sep:
            continue
        if key in out or key == "pull" and value != "none":
            raise ColabPoolError(400, "同步提示重复或不合法，请使用 drive=相对子目录、drive=none 或 pull=none")
        try:
            if key == "public":
                out[key] = DS.public_assets(value.split(","))
            else:
                out[key] = "none" if value == "none" else DS.managed_input_dir(value)
        except DS.DriveSyncError as exc:
            raise ColabPoolError(400, str(exc)) from None
    if "public" in out and out.get("drive") == "none":
        raise ColabPoolError(400, "public= 不能与 drive=none 同用")
    return out


def _parse_and_validate_line(line: str, *, lineno: int | None = None) -> dict[str, Any]:
    """复用 queuectl.validate_line 与 worker.pure 解析规则校验 Colab 池任务行，明确拒绝 gang=，带行号报错。"""
    from .. import queuectl as QCTL
    prefix = f"第 {lineno} 行：" if lineno is not None else ""
    try:
        parsed = QCTL.validate_line(line, is_pool=True)
    except QCTL.QueueError as e:
        raise ColabPoolError(e.code, f"{prefix}{e.msg}") from e
    hints = DB.colab_job_hints(parsed["job"])
    if hints.get("invalid_resources"):
        raise ColabPoolError(400, prefix + hints["invalid_resources"])
    if "gpu" in hints:
        try:
            hints["gpu"] = normalize_job_gpu(hints["gpu"])
        except ColabPoolError as e:
            raise ColabPoolError(e.code, prefix + e.msg) from e
        if hints["gpu"] == "CPU":
            hints["ngpu"] = 0
    hints.update(_drive_hints(parsed["cmd"]))
    return {"name": parsed["name"], "cmd": parsed["cmd"], "line": parsed["line"], "hints": hints}


def _apply_queue_gpu(item, gpu, lineno):
    """只补未指定的任务。保留原始行，跨队列移动时按目标队列重算。"""
    hints = item["hints"]
    if gpu and not hints.get("gpu") and not _is_cpu_only_hints(hints):
        hints["gpu"] = gpu
        if gpu == "CPU":
            cmd = item["cmd"]
            if WP.gpu_count_hint(cmd[len(WP.job_body(cmd)):]):
                raise ColabPoolError(400, f"第 {lineno} 行：显式卡数与 CPU 队列默认值冲突")
            hints["ngpu"] = 0


def _queue_hints(conn, qid, rows, *, reparse=False):
    """追加、移动和重试均以原始行和目标队列的默认值为准。"""
    gpu = conn.execute("SELECT default_gpu FROM colab_queues WHERE queue_id=?", (qid,)).fetchone()[0]
    for lineno, row in enumerate(rows, 1):
        item = _parse_and_validate_line(row["line"], lineno=lineno) if reparse else row
        _apply_queue_gpu(item, gpu, lineno)
        if reparse:
            row["hints"] = item["hints"]
            DB.update_colab_hints(conn, row["job_id"], item["hints"])


def _reparse_queued_job(conn, pid, jid):
    """回排沿用手动重试的校验。旧行不合法时阻塞该行，不回滚对账。"""
    row = conn.execute("SELECT queue_id,line FROM colab_jobs WHERE pool_id=? AND job_id=? AND status='queued'",
                       (pid, jid)).fetchone()
    if row:
        try:
            _queue_hints(conn, row[0], [{"job_id": jid, "line": row[1]}], reparse=True)
        except ColabPoolError as exc:
            DB.update_colab_hints(conn, jid, {"invalid_resources": exc.msg, "ngpu": 1})


def _hardware_matches(hints: Mapping[str, Any], card: Mapping[str, Any] | None, *,
                      memory_only: bool = False) -> bool:
    """开卡与热卡共用任务硬件要求。旧单机型提示可能是小写。"""
    gpu = str(hints.get("gpu") or "").strip().lower()
    cpu = _is_cpu_only_hints(hints)
    ngpu = hints.get("ngpu")
    if not isinstance(ngpu, (int, float)):
        ngpu = 0 if cpu else 1
    if hints.get("gpu_conflict") or ngpu > 1 or (gpu and (gpu in ("cpu", "none")) != (ngpu == 0)):
        return False
    if card is None:
        return True
    key = str(card.get("accel") or "CPU").strip().lower()
    if cpu != (key == "cpu") or (gpu and not cpu and key not in gpu.split(",")):
        return False
    spec = COLAB_ACCEL_SPECS.get(_ACCEL_CANON.get(key, ""), {})
    if not cpu and spec.get("type") != "GPU" and not memory_only:
        return False
    vram = hints.get("vram") or 0
    if vram:
        from ..worker.sched import need_mb
        if need_mb(vram) > spec.get("worker_vram_mib", 0):
            return False
    return not hints.get("high_mem") or bool(card.get("high_mem") or spec.get("fixed_high_mem"))


def job_targets(hints: Mapping[str, Any], allowed: Sequence[dict[str, Any]]) -> tuple[list[dict[str, Any]], str | None]:
    """按任务顺位取允许档位的稳定交集，同型号的内存档保持池内相对顺序。"""
    if hints.get("invalid_resources"):
        return [], str(hints["invalid_resources"])
    if not _hardware_matches(hints, None):
        return [], "Colab 单实例最多一张卡，请检查 gpus= 与 gpu="
    cpu = _is_cpu_only_hints(hints)
    # v6 升级从原文提取的机型串尚未经池规格校验，沿用新任务的去重顺位和阻塞规则。
    try:
        gpu = normalize_job_gpu(hints["gpu"]) if hints.get("gpu") is not None else ""
    except ColabPoolError as exc:
        return [], exc.msg
    candidates = list(allowed)
    if cpu and not any(t["accel"] == "CPU" for t in allowed):
        candidates = [{"accel": "CPU", "high_mem": False}]
    if gpu and not cpu:
        ranks = {name.lower(): i for i, name in enumerate(gpu.split(","))}
        candidates = [t for t in candidates if t["accel"].lower() in ranks]
        if not candidates:
            return [], f"当前池未开启 {gpu}，请在池抢卡设置勾选或调整任务 gpu="
        candidates.sort(key=lambda t: ranks[t["accel"].lower()])
    choices = [t for t in candidates if _hardware_matches(hints, t)]
    if choices:
        return choices, None
    if hints.get("vram") and not any(_hardware_matches(dict(hints, high_mem=False), t) for t in candidates):
        return [], f"当前池候选档位无法满足显存要求 vram={hints['vram']:g}G，请检查机型或调整显存下限"
    if hints.get("high_mem"):
        return [], "当前池没有匹配的高内存档位，请检查抢卡设置或调整 high_mem="
    return [], "当前池没有可用的 GPU 档位，请检查抢卡设置"


def queued_job(conn, pid, job_id):
    return conn.execute("SELECT hints_json, project FROM colab_jobs WHERE pool_id=? AND job_id=? AND status='queued'",
                        (pid, job_id)).fetchone()


def queued_targets(conn: sqlite3.Connection, pid: str, job_id: int, allowed: list[dict[str, Any]],
                   *, task: dict[str, Any] | None = None, dispatch_at: float | None = None) -> list[dict[str, Any]]:
    row = queued_job(conn, pid, job_id)
    choices, reason = job_targets(_json_loads_dict(row[0]), allowed) if row else ([], "任务已离开队列")
    if task is not None:
        task.update(targets=choices, target_block_reason=reason)
    # 暂停只挡本次投递，保留真实档位以便恢复后继续申请。
    if dispatch_at is not None and row and project_pauses(dispatch_at).reason(pid, row[1]):
        return []
    return choices


def task_targets(task: Mapping[str, Any], allowed: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """已算出的空交集不能回退到全池。"""
    if task.get("targets") == []:
        return []
    return normalize_colab_targets(task.get("targets"), strict=False) or list(allowed)


def _withdraw_unclaimed(grab, task, ts):
    """尚未交给供给端的申请不占用并发，也不算一次试抢。"""
    _queue_cancel_in_tx(grab, task["attempt"]["op_id"])
    task.update(status="waiting", attempt=None, matched_target=None, last_note="抢卡范围已变更，等待重新申请",
                try_count=max(0, int(task.get("try_count") or 0) - 1))
    grab["next_check_at"] = ts


def _pending_submission(task: Mapping[str, Any]) -> bool:
    att = _mapping_or_empty(task.get("attempt"))
    return bool(att.get("submit_sent") and not att.get("refused"))


def _refresh_unsubmitted_task_targets(conn: sqlite3.Connection, pid: str, grab: dict[str, Any], new_targets: list[dict[str, Any]],
                                      ts: int) -> int:
    """批量刷新待抢档位。尚未领取的旧申请可以撤回，已投递的保留原规格供对账。"""
    pending = [gt for gt in grab.get("tasks") or [] if gt.get("status") in ("waiting", "paused", "tripped", "submitting")]
    if not pending:
        return 0
    by_id = {jid: _json_loads_dict(raw) for jid, raw in conn.execute(
        "SELECT job_id, hints_json FROM colab_jobs WHERE pool_id=? AND status='queued'", (pid,)
    )}
    updated = 0
    inflight = None
    for gt in pending:
        jid = gt.get("job_id")
        choices, reason = new_targets, None
        if jid is not None:
            choices, reason = job_targets(by_id[jid], new_targets) if jid in by_id else ([], "任务已离开队列")
        if gt.get("targets") == choices and gt.get("target_block_reason") == reason:
            continue
        if gt.get("status") == "submitting":
            if inflight is None:
                from .. import agent as AG
                inflight = frozenset(AG.provider_status(pid, t=ts).get("inflight_ops") or ())
            if gt.get("cancel_requested") or _grab_already_delivered(pid, gt, inflight):
                continue
            _withdraw_unclaimed(grab, gt, ts)
        elif _pending_submission(gt):
            continue
        gt.update(targets=copy.deepcopy(choices), target_block_reason=reason, updated_at=ts, rev=int(gt.get("rev") or 0) + 1)
        updated += 1
    return updated


def _pool_effective_targets(
    pool: Mapping[str, Any] | Sequence[Any] | None,
    grab: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """计算 Colab 池当前生效抢卡档位序列（唯一实现：显式 grab.targets > 池 gpu_order/high_mem > 默认 T4 回退）。"""
    raw_t = grab.get("targets")
    if isinstance(raw_t, list) and raw_t:
        norm = normalize_colab_targets(raw_t, strict=False)
        if norm:
            return norm
    gpu_order: list[str] = []
    high_mem = False
    if isinstance(pool, Mapping):
        raw_go = pool.get("gpu_order")
        if isinstance(raw_go, str):
            gpu_order = [str(x) for x in _json_loads_list(raw_go) if isinstance(x, str)]
        elif isinstance(raw_go, (list, tuple)):
            gpu_order = [str(x) for x in raw_go if isinstance(x, str)]
        high_mem = bool(pool.get("high_mem"))
    elif pool is not None:
        gpu_order = [str(x) for x in _json_loads_list(pool[4]) if isinstance(x, str)]
        high_mem = bool(pool[5])
    derived = normalize_colab_targets(None, fallback_gpu_order=gpu_order, fallback_high_mem=high_mem, strict=False)
    return derived or [{"accel": "T4", "high_mem": high_mem}]


def _session_tier_key(card: Mapping[str, Any]) -> str | None:
    acc = _ACCEL_CANON.get(str(card.get("accel") or "").strip().lower())
    return colab_tier_key({"accel": acc, "high_mem": card.get("high_mem")}) if acc else None


def _session_matches_targets(card: Mapping[str, Any], targets: Sequence[Mapping[str, Any]], *, pool=False) -> bool:
    if not targets:
        return False
    if pool and str(card.get("accel") or "").strip().lower() == "cpu" and not any(t.get("accel") == "CPU" for t in targets):
        return True
    key = _session_tier_key(card)
    return key is not None and any(colab_tier_key(t) == key for t in targets)


def job_hardware_matches(job, card):
    hints = _mapping_or_empty(job.get("hints"))
    targets = job.get("targets")
    if targets is not None and (not targets or (card is not None and not _session_matches_targets(card, targets))):
        return False
    # 仅查询池规格的高内存能力时也接受固定高内存 TPU。队列任务已有候选档位。
    memory_only = targets is None and hints.keys() == {"high_mem"} and bool(hints["high_mem"])
    return _hardware_matches(hints, card, memory_only=memory_only)


def card_born_at(card):
    """手工卡建档只代表收编，只有自动申请的存量卡可沿用建档时间。"""
    return card.get("born_at") or card.get("started_at") or (None if card.get("adopted") else card.get("created_at"))


def _card_end(card):
    from .. import ephemeral as EP
    return EP.ttl_end(card_born_at(card))


def effective_idle_release_s(card: Mapping[str, Any], pool_idle_release_s: int) -> int:
    """首次分配租约即写入代次，任务清理后仍保留。旧卡也可按运行或清理记录识别。"""
    seconds = int(pool_idle_release_s)
    if (card.get("adopted") and card.get("state") != "busy" and not card.get("lease_gen")
            and not card.get("lease_id") and not card.get("cleaned_attempt_id")):
        return max(seconds, ADOPTED_INITIAL_IDLE_MIN_S)
    return seconds


def web_binding(name, card):
    endpoint = card.get("endpoint")
    return (card.get("attach_by") == "endpoint" and card.get("adopted") is True
            and valid_endpoint(endpoint) and name == web_session_key(endpoint))


def adopted_binding(name, card):
    """核对收编键的形式，不替代池内收编记录或本机操作凭证。"""
    return (card.get("adopted") is True and valid_endpoint(card.get("endpoint"))
            and (web_binding(name, card) or (card.get("attach_by", "name") == "name" and name and name != "?")))


def missing_identity(card, generation, first_sample=None):
    """缺失证据只关联同一实例和操作代次。宿主机另绑定本轮连续缺失的首份采样。"""
    fields = [card.get(k) for k in ("endpoint", "origin_op_id", "instance_id", "vm_launch_op_id",
                                     "launch_op_id", "lease_gen", "control_gen")]
    return hashlib.sha256(_json_dumps([generation, first_sample, *fields]).encode()).hexdigest()


def idle_session(card, item):
    """冷启前须由供给端明确证实原端点空闲，不能把缺失的忙闲采样当作空闲。"""
    return (valid_endpoint(card.get("endpoint")) and item.get("endpoint") == card["endpoint"]
            and item.get("host_id") in (None, card.get("host_id"))
            and item.get("origin_op_id") in (None, card.get("origin_op_id"))
            and str(item.get("status") or "ACTIVE").upper() in LIVE_SESSION_STATUSES
            and item.get("local_busy") is False
            and not any(item.get(k) for k in ("attempt_id", "guard_state", "remote_pid")))


def _previous_web_session(card, item):
    """仅识别原预约的网页清单。前代不匹配任何控制指令或已启动实例。"""
    oid = card.get("launch_op_id")
    if not (oid and DB.launch_reserved(card) and item.get("name") == "?" and web_binding(card.get("session_name"), card)
            and not card.get("process_started") and not card.get("agent_launched")):
        return False
    previous = card.get("prev_instance_id")
    if card.get("launch_claimed") == oid:
        previous = _mapping_or_empty(card.get("pending_job")).get("prev_instance_id")
        if item.get("local_busy") is True and item.get("local_launch_op_id") == oid:
            item = dict(item, local_busy=False)
    return bool(previous and item.get("instance_id") == previous and idle_session(card, item))


def session_conflict(card, item):
    if any(card.get(k) and item.get(k) and card[k] != item[k] for k in ("endpoint", "origin_op_id")):
        return True
    return bool(card.get("instance_id") and item.get("instance_id") and card["instance_id"] != item["instance_id"]
                and not _previous_web_session(card, item))


def rollback_instance(card):
    """尚未投递就撤销时，下一轮仍从供给端认识的实例换代。"""
    previous = card.pop("prev_instance_id", None)
    if previous:
        card["instance_id"] = previous


def session_key(item, cards):
    """三类卡都只按唯一完整端点找回原键。具名卡不能借此改名或转移归属。"""
    raw = str(item.get("name") or "").strip()
    ep = item.get("endpoint")
    if not valid_endpoint(ep):
        return raw
    matches = [(key, c) for key, c in cards.items() if c.get("endpoint") == ep]
    if len(matches) != 1:
        return raw
    key, card = matches[0]
    if card.get("identity_conflict") or session_conflict(card, item):
        return raw
    if web_binding(key, card):
        return key
    if raw == "?" and card.get("attach_by", "name") == "name" and (
            is_managed_session_name(key) or adopted_binding(key, card)):
        return key
    return raw


def session_index(sessions, cards):
    """核实列表结构与逐卡身份。返回具名和已恢复的行，不用未知行推断任何卡消失。"""
    if len(sessions) > 64:
        return None
    named = {}
    raw_names, endpoints, instances = set(), set(), set()
    for item in sessions:
        if not isinstance(item, Mapping):
            return None
        raw = str(item.get("name") or "").strip()
        ep = item.get("endpoint")
        iid = str(item.get("instance_id") or "").strip()
        if not raw or raw in raw_names or iid in instances or (ep and (not valid_endpoint(ep) or ep in endpoints)):
            return None
        if raw != "?":
            raw_names.add(raw)
        if ep:
            endpoints.add(ep)
        if iid:
            instances.add(iid)
        key = session_key(item, cards)
        card = cards.get(key, {})
        if (key in named or card.get("identity_conflict") or session_conflict(card, item) or (raw != key and raw in cards and raw != "?")
                or (card.get("endpoint") and not ep)
                or (ep and any(k != key and c.get("endpoint") == ep for k, c in cards.items()))):
            return None
        if key == "?":
            if not ep:
                return None
        else:
            named[key] = item
    return named


def unnamed_session_count(sessions: Sequence[Mapping[str, Any]], cards=None) -> int:
    return sum(1 for s in sessions if isinstance(s, Mapping) and s.get("endpoint")
               and session_key(s, cards or {}) == "?")


def reconciled_sessions(status, cards):
    """派单基线和断线恢复只认在线、完整且身份无歧义的供给采样。"""
    sessions = status.get("sessions")
    if (status.get("online") and status.get("reconciled") and status.get("sessions_ok")
            and status.get("sessions_complete") and status.get("has_sample_identity")
            and not status.get("sessions_ambiguous") and isinstance(sessions, list)):
        return session_index(sessions, cards)
    return None


def anonymous_baseline(status, cards):
    """缺少基线时不排除任何端点。"""
    if reconciled_sessions(status, cards) is None:
        return None
    return sorted({s["endpoint"] for s in status["sessions"] if session_key(s, cards) == "?"})


def conflicting_anonymous_sessions(sessions, cards, *, target_accel=None, baseline_endpoints=None):
    """仅判断本次申请是否可能开出了未命名实例，不用于确权、容量或停卡。"""
    target = _ACCEL_CANON.get(str(target_accel or "").strip().lower())
    baseline = set(baseline_endpoints or ())
    for item in sessions:
        ep = item.get("endpoint")
        if not valid_endpoint(ep) or ep in baseline or session_key(item, cards) != "?":
            continue
        status = str(item.get("status") or "").strip().upper()
        if status and status not in (*LIVE_SESSION_STATUSES, "CONNECTING", "STARTING", "PENDING"):
            continue
        accel = _ACCEL_CANON.get(str(item.get("accel") or "").strip().lower())
        if target and target != "CPU" and accel and accel != target:
            continue
        yield ep, accel


def manual_endpoint_short(endpoint):
    """长端点显示末八位，短端点用网页实例索引摘要，避免完整回显。"""
    if valid_endpoint(endpoint):
        return endpoint[-8:] if len(endpoint) > 8 else web_session_key(endpoint)[4:12]
    return None


def session_changes_blocked(status, grab, pid):
    """未认领端点不能当作空余容量，也不允许自动释放或替换实例。"""
    return bool(status.get("sessions_ambiguous") or any(
        item.get("name") == "?" and not is_pool_owned_session(session_key(item, grab["warm_cards"]), grab, pool_id=pid)
        for item in status.get("sessions") or ()))


def web_candidate(item):
    accel = _ACCEL_CANON.get(str(item.get("accel") or "").lower(), "")
    return (item.get("name") == "?" and valid_endpoint(item.get("endpoint"))
            and COLAB_ACCEL_SPECS.get(accel, {}).get("type") == "GPU"
            and str(item.get("status") or "ACTIVE").upper() in LIVE_SESSION_STATUSES)


def web_sample_ready(pid, grab, pstat):
    return (not pstat.get("provider_frozen") and reconciled_sessions(pstat, grab["warm_cards"]) is not None
            and _sessions_snapshot_trustworthy(True, pstat["sessions"], grab=grab, inflight=pstat.get("inflight_ops", []))[0]
            and not _is_sample_before_provider_baseline(_provider_sample_baseline(pid, grab), **_norm_provider_baseline(pstat)))


def web_adoption_blocked(item, grab, pstat):
    endpoint = item["endpoint"]
    name = web_session_key(endpoint)
    return (not pstat.get("has_sample_identity") or _manual_busy(item)
            or web_inflight_block(grab["tasks"], pstat.get("inflight_ops"), [endpoint]) is not None
            or manual_stop_conflict(grab, name, endpoint) or pending_manual_stop(grab, name, endpoint) is not None
            or any(s["name"] == name for s in pstat["sessions"]))


def _manual_busy(item):
    return any(item.get(k) for k in ("local_busy", "host_id", "instance_id", "origin_op_id", "adopted", "managed"))


def _guide_tasks(grab):
    return [t for t in grab["tasks"] if t.get("status") in ("waiting", "submitting", "running")
            and not t.get("cancel_requested") and not t.get("project_paused")]


def reset_web_guide(grab, now):
    grab.pop("web_guide_notified_wave", None)
    grab["web_guide_since"] = now


def tier_eligible(grab, tier_key):
    return tier_key not in _mapping_or_empty(grab.get("ineligible_tiers"))


def _target_names(groups):
    return list(dict.fromkeys(t["accel"] for group in groups for t in group))


def grab_web_guide_state(grab, targets, now, *, provider_online, reconciled, provider_frozen, manual, can_apply):
    """同一轮中任一申请成功后，余下任务从成功时刻重新计时。"""
    if (not provider_online or not reconciled or provider_frozen or grab.get("lease_frozen") or grab.get("tripped") or manual
            or any(t.get("status") == "tripped" for t in grab["tasks"])):
        return None
    active = []
    for task in _guide_tasks(grab):
        start = task.get("wait_since", task.get("created_at"))
        if task.get("last_reason") == "session_cap" or not isinstance(start, (float, int)):
            continue
        choices = [t for t in task_targets(task, targets) if tier_eligible(grab, colab_tier_key(t))]
        if choices:
            active.append((start, choices))
    active.sort(key=lambda pair: pair[0])
    if not active:
        return None
    since = max(active[0][0], grab.get("web_guide_since", 0))
    if now - since < GRAB_WEB_GUIDE_WAIT_S or not can_apply():
        return None
    names = _target_names(choices for _, choices in active)
    return dict(active=True, waited_s=int(now - since), since=since, targets=names, targets_text=" / ".join(names))


def pending_manual_stop(grab, name, endpoint):
    return next((oid for oid, payload in grab.get("manual_stops", {}).items()
                 if payload["session_name"] == name or (endpoint and payload["endpoint"] == endpoint)), None)


def _manual_conflict_matches(task, name, endpoint):
    """只认本次核对指定的完整端点。网页键与原申请名不同，具名冲突还须原名一致。"""
    att = task.get("attempt") or {}
    if task.get("status") != "needs_reconcile" or not valid_endpoint(endpoint) or att.get("manual_endpoint") != endpoint:
        return False
    reason = task.get("last_reason")
    return ((reason == "identity_conflict" and att.get("session_name") == name)
            or (reason == "anonymous_endpoint" and name == web_session_key(endpoint) and bool(att.get("op_id"))
                and not att.get("endpoint")))


def web_replacement_task(grab, status, endpoint):
    """只有原申请已退出且唯一疑点正是池主指定的网页卡，才可原位接替其预留。"""
    if not valid_endpoint(endpoint) or status.get("inflight_ops") or not status.get("has_sample_identity"):
        return None
    name = web_session_key(endpoint)
    for task in grab["tasks"]:
        if not _manual_conflict_matches(task, name, endpoint) or task["last_reason"] != "anonymous_endpoint":
            continue
        att = task["attempt"]
        if not _is_sample_after_provider_baseline(att.get("prov_base"), provider_epoch=status.get("provider_epoch", 0), boot_id=status.get("boot_id"),
                sample_seq=status.get("sample_seq"), observed_at=status.get("observed_at"), reconciled=status.get("reconciled")):
            continue
        sessions = status["sessions"]
        if not att.get("session_name") or any(s["name"] == att["session_name"] for s in sessions):
            continue
        conflicts = conflicting_anonymous_sessions(sessions, grab["warm_cards"], target_accel=att.get("accel"),
                                                   baseline_endpoints=att.get("baseline_endpoints"))
        if [ep for ep, _ in conflicts] == [endpoint]:
            return task
    return None


def manual_stop_conflict(grab, name, endpoint):
    """按名称和端点交叉核对，避免丢名、改名或同名换卡绕过托管保护。"""
    for records in (grab["warm_cards"], grab["adopted_sessions"]):
        if name in records or (endpoint and any(c.get("endpoint") == endpoint for c in records.values())):
            return True
    pending = []
    for task in grab["tasks"]:
        if task.get("status") not in INFLIGHT_GRAB_STATES:
            continue
        att = task.get("attempt") or {}
        if _manual_conflict_matches(task, name, endpoint):
            if any(x.get("op") == "new" and x.get("op_id") == att.get("op_id") for x in grab.get("pending_outbox", [])):
                return True
            continue
        if endpoint and att.get("manual_endpoint") == endpoint:
            return True
        pending.append(att)
    for entry in grab.get("pending_outbox", []):
        payload = entry.get("payload") or {}
        if (entry.get("op") == "stop" and payload.get("manual_stop") is True
                and grab.get("manual_stops", {}).get(entry.get("op_id")) == payload):
            continue
        pending.append(payload)
    stopped = grab["recently_stopped"]
    if name in stopped or (valid_endpoint(endpoint) and web_session_key(endpoint) in stopped):
        return True
    return any(
        p.get("session_name") == name or (endpoint and p.get("endpoint") == endpoint) for p in pending)


def manual_stoppable(item, grab, pstat):
    ep = item.get("endpoint")
    if not valid_endpoint(ep):
        return False
    if (pstat.get("inflight_ops") or not pstat.get("online") or not pstat.get("reconciled") or not pstat.get("sessions_complete")
            or grab.get("lease_frozen") or pstat.get("provider_frozen")):
        return False
    name = item["name"]
    if name == "?":
        return web_candidate(item) and not web_adoption_blocked(item, grab, pstat)
    return not (_manual_busy(item) or pending_manual_stop(grab, name, ep) or manual_stop_conflict(grab, name, ep))


def manual_sessions(pid, grab, pstat, *, conn=None, targets=None, owner=False):
    """详情与总览共用手工卡投影。旧列表仅供按名操作的客户端使用。"""
    cards = grab["warm_cards"]
    ready = bool(pstat.get("online") and pstat.get("reconciled") and not grab.get("lease_frozen"))
    items, fresh = [], None
    for item in pstat.get("sessions") or []:
        name = session_key(item, cards)
        web = name == "?"
        if not name or name in cards or is_pool_owned_session(name, grab, pool_id=pid):
            continue
        if web and (not web_candidate(item) or any(c.get("endpoint") == item["endpoint"] for c in cards.values())):
            continue
        if web and fresh is None:
            fresh = web_sample_ready(pid, grab, pstat)
        stopping = pending_manual_stop(grab, name, item.get("endpoint"))
        allowed = (ready and not stopping and valid_endpoint(item.get("endpoint")) and not item.get("local_busy")
                   and not ((not fresh or web_adoption_blocked(item, grab, pstat)) if web else
                            manual_stop_conflict(grab, name, "") or manual_stop_conflict(grab, name, item["endpoint"])))
        items.append(dict(name=name, session_name="" if web else name, source="web" if web else "cli",
                          adoptable=bool(allowed),
                          accel=item.get("accel") or "CPU", high_mem=bool(item.get("high_mem")),
                          status=item.get("status") or "ACTIVE", host_id=item.get("host_id"), instance_id=item.get("instance_id")))
        if owner:
            items[-1]["endpoint"] = item.get("endpoint") or ""
            items[-1]["endpoint_short"] = manual_endpoint_short(item.get("endpoint"))
            items[-1]["stoppable"] = (not web or bool(fresh)) and manual_stoppable(item, grab, pstat)
            items[-1]["stop_pending"] = bool(stopping)
    if items:
        jobs = []
        if conn is not None:
            for raw, cmd in conn.execute("SELECT hints_json,cmd FROM colab_jobs WHERE pool_id=? AND status='queued' "
                                         "ORDER BY queue_id,pos,job_id", (pid,)):
                hints = job_resource_hints(raw, cmd)
                jobs.append(dict(hints=hints, targets=job_targets(hints, targets)[0]))
        text = " / ".join(_target_names(j["targets"] for j in jobs))
        if jobs and not text:
            requested = (name for j in jobs for name in str(j["hints"].get("gpu") or "").split(","))
            text = " / ".join(dict.fromkeys(name for name in requested if name in _JOB_ACCELS)) or "硬件规格"
        for card in items:
            match = any(job_hardware_matches(j, card) for j in jobs) if jobs else None
            card.update(queue_match=match, queue_targets_text=text if match is False else "")
    return items


def _sessions_snapshot_trustworthy(
    sessions_ok: bool, sessions: Sequence[Mapping[str, Any]], *, ambiguous: bool = False,
    grab: Mapping[str, Any] | None = None, inflight: bool | list[str] = False,
) -> tuple[bool, str | None]:
    """核实匿名端点是否独立于在途申请和丢名的托管卡。"""
    if not sessions_ok:
        return False, "sessions_query_failed"
    reject = (False, "ambiguous_orphan_sessions")
    cards = (grab or {}).get("warm_cards", {})
    named = None if ambiguous else session_index(sessions, cards)
    if named is None:
        return reject
    if len(named) != len(sessions):
        web = [item for item in sessions if session_key(item, cards) == "?"]
        if any(item.get(k) for item in web for k in ("origin_op_id", "managed", "adopted")):
            return reject
        if web_inflight_block((grab or {}).get("tasks", ()), inflight, [s["endpoint"] for s in web]):
            return reject
        if any(name not in named and not valid_endpoint(card.get("endpoint")) for name, card in cards.items()):
            return reject
    return True, None


def _trim_colab_grab_tasks(grab: dict[str, Any]) -> None:
    active, done = split_history(grab, GRAB_TERMINAL, limit=FG.MAX_HISTORY)
    grab["tasks"] = active + done


def release_refs(conn, pid, grab, now):
    """槽位消失才结清引用，等待取消回执的准备仍占用缓存。"""
    live = {c.get("attempt_id") for _, c in slot_items(grab)}
    for vm in grab.get("warm_cards", {}).values():
        live.update((vm.get(k) or {}).get("attempt_id") for k in ("append_cancel", "cancel_prepare"))
    rows = conn.execute("SELECT DISTINCT attempt_id FROM colab_public_refs WHERE pool_id=? AND active=1", (pid,))
    for aid, in rows.fetchall():
        if aid not in live:
            conn.execute("UPDATE colab_public_refs SET active=0,last_used_at=? WHERE pool_id=? AND attempt_id=? AND active=1",
                         (now, pid, aid))


def _save_grab_in_tx(conn: sqlite3.Connection, pid: str, pstate: dict[str, Any], grab: dict[str, Any], now: float) -> None:
    for vm in (grab.get("warm_cards") or {}).values():
        if isinstance(vm, dict) and vm.get("slot_states"):
            project_vm_identity(vm)
    grab["rev"] = int(grab.get("rev") or 0) + 1
    _trim_colab_grab_tasks(grab)
    # 同一端点若在停卡投递前对账为托管卡，撤销旧授权，避免长期阻塞后续操作。
    for oid, payload in list(grab.get("manual_stops", {}).items()):
        if manual_stop_conflict(grab, payload["session_name"], payload["endpoint"]):
            del grab["manual_stops"][oid]
            _queue_cancel_in_tx(grab, oid)
    if ("web_guide_notified_wave" in grab or "web_guide_since" in grab) and not _guide_tasks(grab):
        grab.pop("web_guide_notified_wave", None)
        grab.pop("web_guide_since", None)
    # 升级时跳过的在途行，最后一份预约解除后才能按当前队列重算。
    released = DB.reserved_colab_job_ids(pstate.get("grab") or {}) - DB.reserved_colab_job_ids(grab)
    if released:
        for jid in released:
            _reparse_queued_job(conn, pid, jid)
        waiting = [t for t in grab["tasks"] if t.get("job_id") in released and t.get("status") == "waiting"]
        if waiting:
            pool = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
            allowed = _pool_effective_targets(pool, grab)
            for task in waiting:
                queued_targets(conn, pid, task["job_id"], allowed, task=task)
    release_refs(conn, pid, grab, now)
    pstate["grab"] = grab
    _write_provider_state_in_tx(conn, pid, pstate, updated_at=now)
    DB.colab_bump_gen(conn, pool_id=pid)


def _new_managed_session_name(owner: str) -> str:
    return f"{managed_session_prefix(owner)}{secrets.token_hex(3)}"


def _new_host_id_for_session(session_name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]", "-", session_name).strip("-")[:48]
    if not slug or not slug[0].isalnum():
        slug = "colab-" + secrets.token_hex(3)
    return slug


def _notify_colab_grab(owner: str, msg: str, *, budget: bool = False, pool_id: str | None = None) -> None:
    if not owner:
        return
    try:
        from .. import service as SV
        if budget:
            SV.notify([msg], to=[owner], cat="project_alert")
        else:
            SV.notify([msg], to=[owner], cat="host_lease")
    except Exception as exc:  # noqa: BLE001 — 通知失败绝不阻断状态机
        dispatch_queue.failed(pool_id or colab_pool_id(owner), "notify", exc)


_launching_job_ids = DB.launching_job_ids


def _launching_queue_counts(grab: Mapping[str, Any]) -> dict[int, int]:
    """统计每条队列当前处于 launching 预占状态的任务数（计入队列 par 上限）。"""
    out: dict[int, int] = {}
    for card in (grab.get("warm_cards") or {}).values():
        if isinstance(card, Mapping) and DB.launch_reserved(card):
            pj = card.get("pending_job")
            if isinstance(pj, Mapping) and isinstance(pj.get("queue_id"), int):
                qid = int(pj["queue_id"])
                out[qid] = out.get(qid, 0) + 1
    return out


def _pool_requires_drive_sync_from_ps(ps: Mapping[str, Any]) -> bool:
    """从 provider_state 判定 Colab 池是否启用了 Drive C1 断点/产物同步要求（唯一实现）。"""
    if isinstance(ps.get("require_drive_sync"), bool):
        return bool(ps["require_drive_sync"])
    if ps.get("drive_share_ready") or ps.get("drive_sync_ready") or ps.get("drive_sync") is True:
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


def _pool_requires_drive_sync_in_conn(conn: sqlite3.Connection, pid: str, *, ps=None, status=None) -> bool:
    """SQLite 提供池配置，运行能力来自供给端最近一次有效心跳。"""
    if status is None:
        from .. import agent
        status = agent.provider_status(pid)
    if ps is None:
        row = _provider_row(conn, pid)
        ps = _json_loads_dict(row[0]) if row else {}
    return _pool_requires_drive_sync_from_ps({**ps, **status})


def _is_cpu_only_hints(hints: Mapping[str, Any] | None) -> bool:
    """判定任务提示是否声明纯 CPU（唯一实现，覆盖 ngpu==0、gpus==0、gpu='cpu'/'none'、accel='CPU'、is_cpu_only；绝不把设备编号 gpu='0' 误判为纯 CPU）。"""
    if not isinstance(hints, Mapping):
        return False
    if hints.get("is_cpu_only") is True or hints.get("no_gpu") is True:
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


def job_resource_hints(raw, cmd):
    """旧清单可能只在原命令里保留 excl 短写，仍按 worker 的解析口径识别。"""
    from ..worker.pure import job_hints
    hints = _json_loads_dict(raw)
    if not hints.get("excl") and "excl=" in cmd:
        hints["excl"] = job_hints(cmd)["excl"]
    return hints


def slot_resources(hints):
    """将原生清单资源声明固化为本次尝试的预留，历史行可从原清单读取。"""
    return dict(vram_gb=hints.get("vram_gb", hints.get("vram")) or 0,
                ram_gb=hints.get("ram_gb", hints.get("ram")) or 0,
                cpus=hints.get("cpus") or 0, excl=hints.get("excl"))


def _restore_start_binding(card):
    """旧单槽预约全部结案后可删。只恢复原指令能核实的身份，投递结果保持未知。"""
    payload = card.get("start_op_payload")
    if (card.get("state") == "start_pending" and "start_binding" not in card and isinstance(payload, dict)
            and not payload.get("append_slot") and card.get("job_id") and card.get("lease_gen")
            and payload.get("gen") == card["lease_gen"]
            and all(card.get(k) and card[k] == payload.get(k) for k in ("instance_id", "attempt_id", "lease_id", "project", "job_name"))):
        card.update(start_binding=dict(gen=card["lease_gen"], append=False), start_requests={"prior": "unknown"})


def card_slots(card):
    """仅拼卡期间分离物理卡与各槽的控制状态。单槽沿用原卡对象，写事务原地更新。"""
    return card.get("slot_states") or [card]


def slot_items(grab):
    for name, card in (grab.get("warm_cards") or {}).items():
        for slot in card_slots(card):
            yield name, slot


# 物理供给采样与首次启动身份只在根记录维护，换首槽时只替换下列任务字段。
_SLOT_FIELDS = """
    attempt_id job_id job_name jobs_name project submitted_by assigned_at lease_gen state
    sync_mode require_drive_sync result_state compute_state guard_state guard_reason drive_stage
    drive_verified prepare_until prepare_failed delivery_until sync_failed sync_fail_count rescue_started_at rescue_until rescue_hard_until guard_alerted
    reset_attempt_id reset_lease_id reset_gen reset_accepted_gen execution_gen isolation_gen reset_release reset_since reset_idle_only deadline_sample hold_from reconcile_reason
    start_op_payload start_deadline start_accepted_at start_fail_count start_binding start_requests
""".split()


def project_vm_identity(vm):
    """与看门狗一致，首个未清理槽代表物理卡。重置代次优先，整机状态独立维护。"""
    first = card_slots(vm)[0]
    for key in ("attempt_id", "lease_id", "lease_gen"):
        reset = "reset_gen" if key == "lease_gen" else "reset_" + key
        value = first.get(reset) or first.get(key)
        if value is not None:
            vm[key] = value
        if first is not vm:
            vm.pop(reset, None)
    # 末槽先回执时，剩余槽仍要逐一对账，但整机停机只认已经核实的物理身份。
    if vm.get("last_cleanup"):
        return dict(vm["last_cleanup"])
    return dict(attempt_id=vm.get("attempt_id") or vm.get("cleaned_attempt_id"),
                lease_id=vm.get("lease_id"), lease_gen=vm.get("lease_gen"))


def detach_stopped_slots(vm):
    """撤销整机所有任务绑定，保留供给端核对物理停机所需的身份。"""
    identity = project_vm_identity(vm)
    releasing = vm.get("state") == "releasing" and vm.get("stop_op_id")
    for key in _SLOT_FIELDS:
        vm.pop(key, None)
    vm.pop("slot_states", None)
    vm.pop("append_cancel", None)
    vm.pop("cancel_prepare", None)
    vm.pop("cancel_progress", None)
    # 实例关闭回执仅撤销槽位。未登记停卡时等待平台列表确认消失。
    if releasing:
        vm["state"] = "releasing"
    else:
        vm.update(state="reconcile_hold", hold_from="stopped", reconcile_reason="实例已关闭，待核对平台会话")
    vm.update(cleaned_attempt_id=identity["attempt_id"], lease_id=identity["lease_id"], lease_gen=identity["lease_gen"])


def remove_cleaned_slot(card, slot):
    """非末槽退出。只剩一槽时恢复平铺表示，保留供给端最新物理状态。"""
    remaining = card["slot_states"]
    remaining.remove(slot)
    if len(remaining) == 1 and (remaining[0].get("start_binding") or {}).get("append"):
        remaining[0]["start_binding"]["previous"] = {
            "lease_id": slot.get("lease_id"), "lease_gen": slot.get("lease_gen"), "cleaned_attempt_id": slot.get("attempt_id")}
    for key in _SLOT_FIELDS:
        if key in remaining[0]:
            card[key] = remaining[0][key]
        else:
            card.pop(key, None)
    if len(remaining) == 1:
        card.pop("slot_states")
    project_vm_identity(card)


def _card_attempt_id(card: Mapping[str, Any]) -> str:
    return str(card.get("attempt_id") or _mapping_or_empty(card.get("pending_job")).get("attempt_id") or "").strip()


def _card_attempts(conn: sqlite3.Connection | None, pid: str, cards: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """按本池卡上记录的尝试批量取详情，供预览与成员归属判定共用。"""
    aids = {aid for vm in cards for card in card_slots(vm) if (aid := _card_attempt_id(card))}
    att_by_id: dict[str, dict[str, Any]] = {}
    if conn is None or not aids:
        return att_by_id
    qs = ",".join("?" for _ in aids)
    for r in conn.execute(
        f"SELECT a.attempt_id, a.project, a.jobs_name, a.job_name, a.submitted_by, a.status, a.start_ts, a.meta_json, j.hints_json, a.job_id, a.end_ts, j.cmd "
        f"FROM colab_attempts a LEFT JOIN colab_jobs j ON a.job_id = j.job_id "
        f"WHERE a.pool_id = ? AND a.attempt_id IN ({qs})",
        [pid, *aids],
    ).fetchall():
        am = _json_loads_dict(r[7])
        jh = job_resource_hints(r[8], r[11] or "")
        att_by_id[str(r[0])] = {
            "project": str(r[1]) if r[1] else None,
            "jobs_name": str(r[2]) if r[2] else None,
            "job_name": str(r[3]) if r[3] else None,
            "submitted_by": str(r[4]) if r[4] else None,
            "status": str(r[5]) if r[5] else None,
            "start_ts": float(r[6]) if r[6] is not None else None,
            "kill_stage": str(am.get("kill_stage") or "") or None,
            "meta": am,
            "hints": jh, "job_id": r[9], "end_ts": r[10],
        }
    return att_by_id


def _card_submitter(card: Mapping[str, Any], attempts: Mapping[str, Mapping[str, Any]] | None = None) -> str | None:
    """当前尝试优先，冷启确认前读预留，热复用可从启动载荷补足。"""
    att = (attempts or {}).get(_card_attempt_id(card))
    active = att and att.get("status") in ("running", "stopping") and att.get("submitted_by")
    user = (active or _mapping_or_empty(card.get("pending_job")).get("submitted_by")
            or card.get("submitted_by") or _mapping_or_empty(card.get("start_op_payload")).get("submitted_by")
            or card.get("current_user"))
    return str(user).strip() if user else None


def instance_leases(conn, now, host=None):
    """读视图与计费写事务共用同一租约查询。"""
    where = " AND host_id=?" if host else ""
    rows = conn.execute(
        "SELECT host_id, pool_id, project, job_id, attempt_id, instance_id, holder, state, lease_id "
        "FROM colab_leases WHERE (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))" + where,
        (now, host) if host else (now,),
    )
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


def observe_instances(owner, records, leases, *, projects=False):
    """项目挂靠只在采样和告警时需要。每轮只取一次账号和项目归属。"""
    from .. import projects as PJ, users as U
    from .ownership import observe

    acc = U.account(owner)
    own = []
    if projects and acc:
        own = sorted(p for p in PJ.project_ids()
                     if (name := U.owner_of(p)) == acc["name"] or (name is None and acc["role"] == "admin"))
    return observe(colab_pool_id(owner), records, leases, U.owner_of, own)
