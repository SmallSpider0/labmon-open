"""目标池自动抢卡任务存储、状态机、准入校验与冲突判定（唯一实现，#1098）。

本模块不导入 fleetops，避免循环依赖；平台查询与执行由 fleetops 调用本模块状态转换函数完成。
状态持久化在 overview/fleet/grab.json，严格校验 JSON 完整性：文件损坏时绝不静默清空为新队列。
"""
from __future__ import annotations

import copy
import math
import random
import secrets
from collections.abc import Container, Mapping, Sequence
from typing import Any, Callable, cast

from . import i18n
from . import caps as CAP
from . import config as C
from . import fleet as F
from . import fleetboot as FB
from . import lease as LS
from . import platform as P
from .domain.fleet_recovery import MAX_ERR_STREAK, advance_error_streak, next_reconcile
from .records import log_events
from .state import load_json, load_json_strict
from .util import now as board_now

STATE_FILE = "grab.json"
SCHEMA_VERSION = 1

MIN_INTERVAL_S = 15
MAX_INTERVAL_S = 3600
DEFAULT_INTERVAL_S = 60
DEFAULT_SETTINGS: dict[str, int | None] = {
    "interval_s": DEFAULT_INTERVAL_S,
    "default_wait_h": 48,
}
MIN_WAIT_H = 1
MAX_WAIT_H = 720
MIN_PRIORITY = 0
MAX_PRIORITY = 9999
SOURCE_COOL_S = 40
RETRY_BACKOFF_S = (120, 300)
POOL_COOL_S = 180
MAX_HISTORY = 100
MAX_TARGETS = 5
MAX_SPECS_PROBES_PER_TICK = 3

TERMINAL_STATUSES = frozenset({"done", "cancelled", "expired"})
EDITABLE_STATUSES = frozenset({"waiting", "paused", "tripped"})
ACTIVE_EXEC_STATUSES = frozenset({"running", "submitting", "handoff", "retiring"})
ATTENTION_STATUSES = frozenset({"needs_reconcile", "cleanup_failed", "tripped"})
NO_CANCEL_STATUSES = frozenset({"submitting", "handoff", "retiring", "needs_reconcile", "cleanup_failed"})
RESERVED_STATUSES = frozenset({"running", "submitting", "handoff", "retiring", "needs_reconcile", "cleanup_failed"})

_GRAB_WAKE_HOOK: Callable[[], None] | None = None


def set_grab_wake_hook(fn: Callable[[], None] | None) -> None:
    """由 serve.py 注册全站唯一抢卡到期唤醒回调（SCM 目标池与 Colab 池共用，#1254）。"""
    global _GRAB_WAKE_HOOK
    _GRAB_WAKE_HOOK = fn


def clear_grab_wake_hook(fn: Callable[[], None] | None = None) -> None:
    """清理已注册的抢卡到期唤醒回调（仅当匹配或 fn 为 None 时清理）。"""
    global _GRAB_WAKE_HOOK
    if fn is None or _GRAB_WAKE_HOOK is fn:
        _GRAB_WAKE_HOOK = None


def notify_grab_wake() -> None:
    """抢卡任务或巡检间隔变化后立即唤醒独立抢卡调度器重算等待时长。"""
    fn = _GRAB_WAKE_HOOK
    if fn is not None:
        try:
            fn()
        except Exception:  # noqa: BLE001 — 唤醒回调异常绝不影响主流程
            pass


class GrabError(P.PlatformError):
    """抢卡参数校验或业务拒绝异常（HTTP 400 / 409）。"""

    def __init__(self, msg: str, *, code: int = 409) -> None:
        super().__init__(msg)
        self.code = code


class GrabCorruptError(GrabError):
    """grab.json 损坏：停止自动动作并提示人工排查，绝不静默覆写。"""

    def __init__(self, msg: str) -> None:
        super().__init__(msg, code=409)


class GrabExpiredError(GrabError):
    """抢卡任务在提交前已超过守候截止时间并已自动置 expired。"""

    def __init__(self, msg: str) -> None:
        super().__init__(msg, code=409)


def is_expired(task: dict[str, Any], now: float) -> bool:
    """判断任务当前是否已过守候截止时间（锁内复核与巡检共用唯一实现）。"""
    exp = task.get("expires_at")
    return exp is not None and now >= float(exp)


def _blank_state() -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "rev": 0,
        "settings_rev": 0,
        "settings": dict(DEFAULT_SETTINGS),
        "lease_owner": None,
        "next_check_at": None,
        "last_check": None,
        "pool_cool": {},
        "pool_capacity": {},
        "pool_probed_at": {},
        "error_streak": 0,
        "tasks": [],
    }


def normalize_targets(
    raw_targets: object = None,
    *,
    target_pool: object = None,
    target_spec: object = None,
    strict: bool = True,
) -> list[dict[str, str]]:
    """归一化并校验多档位目标池数组（唯一实现，#1108）：
    - 同时兼容新字段 targets=[{"pool", "spec"}, ...] 与旧字段 target_pool + target_spec；
    - strict=True 用于请求校验：同池不可重复（400）、至少 1 档、上限 MAX_TARGETS(5)；
    - strict=False 用于历史落盘读取：去重保序，截断至上限。"""
    items: list[tuple[str, str]] = []
    if raw_targets is not None:
        if not isinstance(raw_targets, list):
            if strict:
                raise GrabError("目标资源池列表 targets 须为数组", code=400)
            return []
        for idx, entry in enumerate(raw_targets, 1):
            if not isinstance(entry, dict):
                if strict:
                    raise GrabError(f"第 {idx} 档目标配置格式无效", code=400)
                continue
            pool = str(entry.get("pool") or "").strip()
            spec = str(entry.get("spec") or "").strip()
            if not pool:
                if strict:
                    raise GrabError(f"第 {idx} 档缺少目标资源池 pool", code=400)
                continue
            items.append((pool, spec))
    else:
        pool = str(target_pool or "").strip()
        spec = str(target_spec or "").strip()
        if pool:
            items.append((pool, spec))

    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for pool, spec in items:
        if pool in seen:
            if strict:
                raise GrabError(f"目标资源池列表不能包含重复池：{pool}", code=400)
            continue
        seen.add(pool)
        out.append({"pool": pool, "spec": spec})

    if strict and not out:
        raise GrabError("请至少指定 1 个目标资源池", code=400)
    if len(out) > MAX_TARGETS:
        if strict:
            raise GrabError(f"目标资源池最多配置 {MAX_TARGETS} 档（当前 {len(out)} 档）", code=400)
        out = out[:MAX_TARGETS]
    return out


def task_targets(task: dict[str, Any]) -> list[dict[str, str]]:
    """读取任务有序多档位目标池数组（兼容仅有 target_pool/target_spec 的历史记录）。"""
    raw = task.get("targets")
    if isinstance(raw, list) and raw:
        res = normalize_targets(raw, strict=False)
        if res:
            return res
    return normalize_targets(None, target_pool=task.get("target_pool"), target_spec=task.get("target_spec"), strict=False)


def task_active_target(task: dict[str, Any]) -> dict[str, Any]:
    """返回任务当前生效的目标池信息（已锁定 matched_target 时优先，否则为 targets[0]）。"""
    mt = task.get("matched_target")
    if isinstance(mt, dict) and mt.get("pool"):
        return {
            "pool": str(mt["pool"]),
            "spec": str(mt.get("spec") or ""),
            "tier": int(mt.get("tier") or 1),
        }
    targets = task_targets(task)
    if targets:
        return {"pool": targets[0]["pool"], "spec": targets[0]["spec"], "tier": 1}
    return {"pool": str(task.get("target_pool") or ""), "spec": str(task.get("target_spec") or ""), "tier": 1}


def reset_unsubmitted_match(task: dict[str, Any]) -> None:
    """提交前中止/退回守候时清除未提交的 matched_target，并将顶层 target_pool/target_spec 复原为第 1 档。"""
    targets = task_targets(task)
    task["matched_target"] = None
    # 已退回守候的预检不再占用源作业，避免阻挡后续续租同步。
    if task.get("status") == "waiting" and not (task.get("attempt") or {}).get("submit_sent"):
        task["attempt"] = None
    if targets:
        task["target_pool"] = targets[0]["pool"]
        task["target_spec"] = targets[0]["spec"] or None


def format_targets_route(task: dict[str, Any]) -> str:
    """格式化任务目标池路径文案（供事件日志与通知使用）。"""
    mt = task.get("matched_target")
    targets = task_targets(task)
    if isinstance(mt, dict) and mt.get("pool"):
        if len(targets) > 1 and mt.get("tier"):
            return i18n.notice("grab_tier", tier=mt["tier"], pool=mt["pool"])
        return str(mt["pool"])
    if targets:
        return " → ".join(t["pool"] for t in targets)
    return str(task.get("target_pool") or "—")


def _normalize_task(raw: dict[str, Any]) -> dict[str, Any]:
    """加载单条落盘任务时归一化多档位字段（可删：历史单池任务全部结束并滚出 MAX_HISTORY 后移除）。"""
    t = dict(raw)
    targets = task_targets(t)
    t["targets"] = targets
    mt = t.get("matched_target")
    if isinstance(mt, dict) and mt.get("pool"):
        norm_mt = {
            "pool": str(mt["pool"]),
            "spec": str(mt.get("spec") or ""),
            "tier": int(mt.get("tier") or 1),
        }
        t["matched_target"] = norm_mt
        t["target_pool"] = norm_mt["pool"]
        t["target_spec"] = norm_mt["spec"] or None
    else:
        t["matched_target"] = None
        if targets:
            t["target_pool"] = targets[0]["pool"]
            t["target_spec"] = targets[0]["spec"] or None
    if "continue_upgrade" not in t:
        t["continue_upgrade"] = len(targets) > 1
    else:
        t["continue_upgrade"] = bool(t["continue_upgrade"])
    t.setdefault("followup_task_id", None)
    t.setdefault("parent_task_id", None)
    t.setdefault("last_reason", None)
    t.setdefault("note", None)
    return t


def _normalize_state(raw: dict[str, Any] | None) -> dict[str, Any]:
    st = _blank_state()
    if not isinstance(raw, dict) or not raw:
        return st
    st["schema"] = int(raw.get("schema") or SCHEMA_VERSION)
    st["rev"] = int(raw.get("rev") or 0)
    st["settings_rev"] = int(raw.get("settings_rev") or 0)
    raw_set = raw.get("settings")
    if isinstance(raw_set, dict):
        st["settings"] = normalize_grab_settings(
            raw_set, default_interval_s=DEFAULT_INTERVAL_S, default_wait_h=DEFAULT_SETTINGS["default_wait_h"],
        )
    st["lease_owner"] = raw.get("lease_owner")
    st["next_check_at"] = raw.get("next_check_at")
    st["reconcile_after"] = raw.get("reconcile_after")
    st["last_check"] = raw.get("last_check") if isinstance(raw.get("last_check"), dict) else None
    st["pool_cool"] = dict(raw.get("pool_cool") or {}) if isinstance(raw.get("pool_cool"), dict) else {}
    st["pool_capacity"] = dict(raw.get("pool_capacity") or {}) if isinstance(raw.get("pool_capacity"), dict) else {}
    st["pool_probed_at"] = dict(raw.get("pool_probed_at") or {}) if isinstance(raw.get("pool_probed_at"), dict) else {}
    st["error_streak"] = int(raw.get("error_streak") or 0)
    tasks = raw.get("tasks")
    st["tasks"] = [_normalize_task(t) for t in tasks if isinstance(t, dict)] if isinstance(tasks, list) else []
    return st


def load_state(*, strict: bool = True) -> dict[str, Any]:
    """读取 grab.json；strict=True 时文件损坏抛出 GrabCorruptError。"""
    path = F.state_file(STATE_FILE)
    if strict:
        try:
            raw = load_json_strict(path, None)
        except (OSError, ValueError) as exc:
            raise GrabCorruptError(f"抢卡状态文件 grab.json 损坏，已暂停自动抢卡：{exc}") from None
        if raw is None:
            return _blank_state()
        if not isinstance(raw, dict):
            raise GrabCorruptError("抢卡状态文件 grab.json 格式无效，已暂停自动抢卡")
        return _normalize_state(raw)
    raw = load_json(path, {})
    return _normalize_state(raw if isinstance(raw, dict) else {})


def edit_state(fn: Callable[[dict[str, Any]], Any]) -> Any:
    """在 fleet 状态锁与严格 JSON 模式下读改写 grab.json（仅 grab.json 自身损坏才报 GrabCorruptError）。"""
    path = F.state_file(STATE_FILE)
    if path.exists():
        load_state(strict=True)

    def _wrap(d: dict[str, Any]) -> Any:
        norm = _normalize_state(d)
        d.clear()
        d.update(norm)
        out = fn(d)
        d["rev"] = int(d.get("rev") or 0) + 1
        _trim_terminal(d)
        return out

    return F.edit_state(STATE_FILE, _wrap, strict=True)


def _trim_terminal(st: dict[str, Any]) -> None:
    tasks = st.get("tasks") or []
    active = [t for t in tasks if t.get("status") not in TERMINAL_STATUSES]
    done = [t for t in tasks if t.get("status") in TERMINAL_STATUSES]
    if len(done) > MAX_HISTORY:
        done.sort(key=lambda x: x.get("done_at") or x.get("updated_at") or x.get("created_at") or 0)
        done = done[-MAX_HISTORY:]
    st["tasks"] = active + done


def _parse_int_strict(val: object, name: str, lo: int, hi: int) -> int:
    if isinstance(val, bool) or val is None:
        raise GrabError(f"{name} 须为 {lo}–{hi} 的整数", code=400)
    if isinstance(val, int):
        n = val
    elif isinstance(val, str) and val.strip().lstrip("+-").isdigit():
        n = int(val.strip())
    else:
        raise GrabError(f"{name} 须为 {lo}–{hi} 的整数", code=400)
    if n < lo or n > hi:
        raise GrabError(f"{name} 须在 {lo}–{hi} 之间（收到 {n}）", code=400)
    return n


def _parse_bool_strict(val: object, name: str, *, default: bool | None = None) -> bool:
    """严格布尔解析唯一实现：仅接受 JSON/Python bool；None 回退 default，字符串/数字/容器一律 400。"""
    if val is None:
        if default is not None:
            return default
        raise GrabError(f"{name} 须为布尔值 true/false", code=400)
    if isinstance(val, bool):
        return val
    raise GrabError(f"{name} 须为布尔值 true/false", code=400)


def _parse_rev_strict(val: object, name: str = "版本号 rev", *, required: bool = False) -> int | None:
    """严格乐观锁版本号解析唯一实现：缺失时按 required 决定拒 400 或放行；非负整数外一律 400。"""
    if val is None or val == "":
        if required:
            raise GrabError(f"缺少必填乐观锁 {name}，请刷新后重试", code=400)
        return None
    if isinstance(val, bool):
        raise GrabError(f"{name} 须为非负整数", code=400)
    if isinstance(val, int):
        n = val
    elif isinstance(val, str) and val.strip().isdigit():
        n = int(val.strip())
    else:
        raise GrabError(f"{name} 须为非负整数", code=400)
    if n < 0:
        raise GrabError(f"{name} 须为非负整数", code=400)
    return n


def fmt_interval_s(sec: int) -> str:
    """全站唯一抢卡巡检间隔中文格式化（SCM 目标池与 Colab 池共用）。"""
    n = max(0, int(sec))
    if n < 60:
        return f"{n} 秒"
    if n % 60 == 0:
        return f"{n // 60} 分钟"
    return f"{n // 60} 分 {n % 60} 秒"


def _positive_finite(val: object) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        f = float(val)
        if math.isfinite(f) and f > 0:
            return f
    return None


def normalize_grab_settings(
    raw: object,
    *,
    default_interval_s: int = DEFAULT_INTERVAL_S,
    default_wait_h: int | None = 48,
) -> dict[str, int | None]:
    """全站唯一抢卡巡检配置读规范化（SCM 目标池与 Colab 池共用；权威单一固定整数秒 interval_s）。"""
    m = raw if isinstance(raw, Mapping) else {}
    v_int = _positive_finite(m.get("interval_s"))
    if v_int is not None:
        sec = round(v_int)
    else:
        # 兼容历史落盘（无 interval_s 时单向只读回退 min_s / min_min）：存量状态均重存新格式并过冷备保留期后于 2027-06-01 后可删
        v_min_s = _positive_finite(m.get("min_s"))
        v_min_m = _positive_finite(m.get("min_min"))
        if v_min_s is not None:
            sec = round(v_min_s)
        elif v_min_m is not None:
            sec = round(v_min_m * 60)
        else:
            sec = default_interval_s
    interval_s = max(MIN_INTERVAL_S, min(MAX_INTERVAL_S, sec))
    if "default_wait_h" in m:
        raw_dw = m.get("default_wait_h")
        if raw_dw is None or raw_dw == "" or isinstance(raw_dw, bool):
            dw: int | None = None
        elif isinstance(raw_dw, int) and MIN_WAIT_H <= raw_dw <= MAX_WAIT_H:
            dw = raw_dw
        elif isinstance(raw_dw, str) and raw_dw.strip().isdigit():
            dw_n = int(raw_dw.strip())
            dw = dw_n if MIN_WAIT_H <= dw_n <= MAX_WAIT_H else None
        else:
            dw = None
    else:
        dw = default_wait_h
    return {"interval_s": interval_s, "default_wait_h": dw}


def validate_grab_settings(
    raw: Mapping[str, Any],
    current: Mapping[str, Any] | None = None,
    *,
    default_interval_s: int = DEFAULT_INTERVAL_S,
    default_wait_h: int | None = 48,
) -> dict[str, int | None]:
    """全站唯一抢卡巡检配置写校验（15 <= interval_s <= 3600 整数秒；default_wait_h 为 0/None 或 1..720）。"""
    cur = normalize_grab_settings(current, default_interval_s=default_interval_s, default_wait_h=default_wait_h)
    interval_s = (
        _parse_int_strict(raw["interval_s"], "巡检间隔（秒）", MIN_INTERVAL_S, MAX_INTERVAL_S)
        if "interval_s" in raw
        else cast(int, cur["interval_s"])
    )
    if "default_wait_h" in raw:
        dw_raw = raw["default_wait_h"]
        if dw_raw is None or dw_raw == "" or (not isinstance(dw_raw, bool) and str(dw_raw).strip() == "0"):
            dw: int | None = None
        else:
            dw = _parse_int_strict(dw_raw, "默认守候时长（小时）", MIN_WAIT_H, MAX_WAIT_H)
    else:
        dw = cur.get("default_wait_h")
    return {"interval_s": interval_s, "default_wait_h": dw}


def validate_settings(raw: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, int | None]:
    """SCM 目标池抢卡配置写校验（复用全站唯一 validate_grab_settings，默认 60 秒 / 守候 48 小时）。"""
    return validate_grab_settings(
        raw, current, default_interval_s=DEFAULT_INTERVAL_S, default_wait_h=DEFAULT_SETTINGS["default_wait_h"],
    )


def next_check_at(
    now: float,
    settings: Mapping[str, Any],
    *,
    default_interval_s: int = DEFAULT_INTERVAL_S,
) -> int:
    """全站唯一抢卡下次巡检时刻计算：按固定 interval_s 整数秒推进（零随机抖动）。"""
    norm = normalize_grab_settings(settings, default_interval_s=default_interval_s)
    return round(now + cast(int, norm["interval_s"]))


def retry_at(task: dict[str, Any]) -> float:
    """源机忙与平台错误分别计时，按较晚的时刻恢复候选资格。"""
    return max((v for v in (task.get("next_retry_at"), task.get("source_retry_at"))
                if isinstance(v, (int, float)) and not isinstance(v, bool)), default=0)


def next_due_at(now: float | None = None) -> float | None:
    """只读计算 SCM 目标池自动抢卡下一次需要唤醒的绝对时间戳（含待核对提交，零平台请求）。"""
    cur = board_now() if now is None else float(now)
    st = load_state(strict=False)
    waiting = [x for x in (st.get("tasks") or []) if x.get("status") == "waiting"]
    due = next_reconcile(st)
    raw_nxt = st.get("next_check_at")
    nxt = float(raw_nxt) if isinstance(raw_nxt, (int, float)) and not isinstance(raw_nxt, bool) else cur
    cands: list[float] = [due[0]] if due else []
    for t in waiting:
        nretry = retry_at(t)
        cands.append(max(nxt, nretry, st.get("reconcile_after") or 0))
        exp = t.get("expires_at")
        if isinstance(exp, (int, float)) and not isinstance(exp, bool):
            cands.append(float(exp))
    return min(cands, default=None)


def ensure_waiting_next_check(
    st: dict[str, Any],
    now: float,
    *,
    rng: random.Random | None = None,
    force_recalc: bool = False,
) -> int | None:
    """统一维护 next_check_at（create/resume/pause/edit/settings/upgrade 共用唯一实现）：
    - 无 waiting 任务时清零为 None（确保全暂停改间隔后再恢复必定按新间隔重算）；
    - 有 waiting 任务且 force_recalc 或当前为空时，按最新固定 interval_s 从 now 重算下次巡检时刻。"""
    del rng
    has_waiting = any(x.get("status") == "waiting" for x in st.get("tasks") or [])
    if not has_waiting:
        st["next_check_at"] = None
        return None
    if force_recalc or not isinstance(st.get("next_check_at"), (int, float)):
        st["next_check_at"] = next_check_at(now, st["settings"])
    return int(st["next_check_at"])


def apply_poll_next_check(
    st: dict[str, Any],
    now: float,
    *,
    next_at: int,
    expected_settings_rev: int | None = None,
    rng: random.Random | None = None,
) -> int | None:
    """巡检写回统一更新 next_check_at（成功/全局错/登录失效共用唯一实现）：
    若巡检期间用户并发编辑了巡检间隔（settings_rev 变化），保留并发重算的新节奏或按最新设置重算，绝不用旧 next_at 覆盖。"""
    del rng
    has_waiting = any(x.get("status") == "waiting" for x in st.get("tasks") or [])
    if not has_waiting:
        st["next_check_at"] = None
        return None
    if expected_settings_rev is not None and int(st.get("settings_rev") or 0) != int(expected_settings_rev):
        if not isinstance(st.get("next_check_at"), (int, float)):
            st["next_check_at"] = next_check_at(now, st["settings"])
        return int(st["next_check_at"])
    st["next_check_at"] = next_at
    return int(next_at)


def _parse_wait_h(raw_val: object, default_wait_h: int | None) -> int | None:
    if raw_val is None or raw_val == "":
        return default_wait_h
    if isinstance(raw_val, bool):
        raise GrabError("守候时长须为正整数小时或 0（无限）", code=400)
    if isinstance(raw_val, (int, str)) and str(raw_val).strip() == "0":
        return None
    return _parse_int_strict(raw_val, "守候时长（小时）", MIN_WAIT_H, MAX_WAIT_H)


def _parse_priority(raw_val: object, default: int = 50) -> int:
    if raw_val is None or raw_val == "":
        return default
    return _parse_int_strict(raw_val, "优先级", MIN_PRIORITY, MAX_PRIORITY)


def task_priority(task: dict[str, Any]) -> int:
    """读取任务优先级数值，严格保留 0（最高优先级），不以 falsy 逻辑吞掉 0（fleetgrab 与 colabpool 共用唯一实现）。"""
    raw = task.get("priority")
    return 50 if raw is None else int(raw)


def is_return_task(task: dict) -> bool:
    """仅自动回迁且仍指向原池的任务享有回迁优先级。"""
    origin = (task.get("recovery") or {}).get("original_pool")
    return bool(origin and any(t["pool"] == origin for t in task_targets(task)))


def task_sort_key(task: dict[str, Any]) -> tuple[bool, float, int, float, str]:
    """SCM 列表和执行共用顺序。回迁先选，组内按源机忙退时间轮转，同组保留用户优先级。"""
    return (not is_return_task(task), float(task.get("source_retry_at") or 0), task_priority(task),
            float(task.get("created_at") or 0), str(task.get("id") or ""))


def backoff_with_jitter(
    streak: int,
    *,
    base_s: float = 30.0,
    cap_s: float = 900.0,
    jitter_frac: float = 0.25,
    rng: random.Random | None = None,
) -> int:
    """指数退避 + 抖动（唯一实现，供 429 限流与通用退避复用）：base_s * 2**(streak-1)，封顶 cap_s。"""
    step = max(1, int(streak))
    raw = min(float(cap_s), float(base_s) * (2.0 ** min(step - 1, 10)))
    if jitter_frac > 0:
        gen = rng if rng is not None else random
        raw *= 1.0 + gen.uniform(0.0, float(jitter_frac))
    return max(1, round(min(float(cap_s), raw)))


_task_priority = task_priority


def _normalize_mode(raw: object) -> str:
    m = str(raw or "").strip().lower()
    if m == "fill":
        return "open"
    if m in ("migrate", "open"):
        return m
    raise GrabError(f"不支持的抢卡模式：{raw!r}（仅支持 migrate / open）", code=400)


def _raw_hosts_and_pools() -> tuple[list[dict], dict[str, dict]]:
    hf = C.hosts_file()
    raw = C._read_toml(hf) if hf.exists() else {}
    raw_hosts = [dict(h) for h in (raw.get("hosts") or []) if isinstance(h, dict)]
    try:
        pm = C.pools(raw)
    except C.ConfigError:
        raw_pools = raw.get("pools") if isinstance(raw.get("pools"), dict) else {}
        pm = {
            str(pid): {"hosts": [str(x) for x in pval["hosts"]]}
            for pid, pval in raw_pools.items()
            if isinstance(pval, dict) and isinstance(pval.get("hosts"), list)
        }
    return raw_hosts, pm


SOURCE_CHANGED = "源机身份已变更，请核对持有人、作业名、资源池、端口及管理身份"


def source_identity(s: dict) -> dict[str, Any]:
    """迁移任务绑定的登记身份，平台作业 ID 可随受控重开变化。"""
    return dict(sid=s["id"], holder=s["holder"], source_job=s.get("job") or s["holder"],
                source_pool=s["pool"], source_port=int(s.get("port") or 0), source_mine=bool(s.get("mine")))


def source_matches(task: dict, s: dict) -> bool:
    return all(task.get(k) == v for k, v in source_identity(s).items())


def _controlled_successor(task: dict, rec: dict, jid: str | None, s: dict) -> bool:
    return bool(jid and task.get("source_job_id") and task["source_job_id"] == rec.get("prev_job_id")
                and rec.get("reopened_job_id") == jid == P.job_id({"id": rec.get("job_id")})
                and rec.get("reopened_source") == source_identity(s) and source_matches(task, s))


def check_source_eligible(cfg: dict, s: dict) -> tuple[bool, str | None]:
    """校验源机是否允许创建/执行跨池抢卡迁移（创建、预览与执行前共用唯一实现）。"""
    if F.borrowed(s):
        return False, "这台正在借用中。请先完成归还，再创建跨池抢卡任务"
    from . import borrow as B
    if B.is_returning(str(s["id"])):
        return False, "这台正在归还借用中。请等归还完成后再执行跨池抢卡"
    raw_hosts, pm = _raw_hosts_and_pools()
    pooled_ids = {str(hid) for pcfg in pm.values() for hid in pcfg.get("hosts") or ()}
    sid = str(s["id"])
    if s.get("mine"):
        h = next((x for x in raw_hosts if str(x.get("id") or "") == sid and not x.get("returned")), None)
        if h is not None:
            ok, why = CAP.supports(CAP.host_caps(h, pool_map=pm), "platform_grab")
            if not ok:
                return False, why
            if C.is_shared_host(h) or sid in pooled_ids:
                return False, f"{sid} 已加入共有算力池或为共享常驻主机，首版暂不支持跨池自动抢卡"
    else:
        ms = C.member_manage_state(s, raw_hosts)
        if ms.get("hosted"):
            return False, f"{sid} 已升格为常驻主机 [[hosts]]，请先移出算力池并撤回常驻登记再抢卡"
        h_ref = C.host_for_fleet_server(s, raw_hosts, include_returned=True)
        hid = str(h_ref.get("id") or "") if isinstance(h_ref, dict) else ""
        if sid in pooled_ids or (hid and hid in pooled_ids):
            return False, f"{sid} 属于共有算力池成员，首版暂不支持跨池自动抢卡"
        if isinstance(h_ref, dict) and not h_ref.get("returned"):
            ok, why = CAP.supports(CAP.host_caps(h_ref, pool_map=pm), "platform_grab")
            if not ok:
                return False, why
    return True, None


def _source_gpus(cfg: dict, s: dict, boots: dict) -> int:
    sid = s["id"]
    brec = boots.get(sid)
    sts = F._load_state()
    st = sts.get(sid) or {}
    snap_hosts = {e["id"]: e for e in (load_json(F.state_file("../snapshot.json"), {}) or {}).get("hosts") or [] if isinstance(e, dict) and e.get("id")}
    hid = C.fleet_host_id(s) or sid
    host = snap_hosts.get(hid)
    live = F.worker_fresh(host) if isinstance(host, dict) else False
    g = FB.server_gpus(
        sample=None if (st.get("down") and not live) else st.get("sample"),
        boot_rec=brec,
        host=host if live else None,
        fallback_sample=st.get("sample"),
        fallback_host=host,
        default=1,
    )
    return int(g or 1)


def _intent_fingerprint(spec: dict[str, Any]) -> dict[str, Any]:
    targets = task_targets(spec)
    raw_up = spec.get("continue_upgrade")
    cont_up = (len(targets) > 1) if raw_up is None else bool(raw_up)
    return {
        "mode": spec["mode"],
        "sid": spec["sid"],
        "holder": spec["holder"],
        "targets": [(t["pool"], t["spec"]) for t in targets],
        "gpus": spec["gpus"],
        "force_ack": bool(spec["force_ack"]),
        "continue_upgrade": cont_up,
    }


def _evaluate_targets(
    cfg: dict,
    targets: list[dict[str, str]],
    *,
    info: dict[str, Any],
    source_pool: str | None,
    src_clone: dict | None,
    source_job_id: str | None,
    holder: str,
    sid: str | None,
) -> list[dict[str, Any]]:
    """逐档校验目标池存在性、规格合法性、非源池约束与开机模板可用性。"""
    known_pools = FB.all_known_pools(cfg, info=info)
    evals: list[dict[str, Any]] = []
    for tier, item in enumerate(targets, 1):
        tpool = item["pool"]
        tspec = item["spec"] or None
        if tpool not in known_pools:
            raise GrabError(f"不认识第 {tier} 档目标资源池 {tpool}：请先「与平台核对」刷新资源池列表", code=400)
        if source_pool and tpool == source_pool:
            raise GrabError(f"{sid} 当前就在 {tpool}：不能将源机所在池放入目标池列表（同池请用「换节点」）", code=400)
        tpool_id = FB.pool_id_of(tpool, info=info)
        tspecs = ((info.get("pools") or {}).get(tpool) or {}).get("specs") or []
        if tspec and tspecs and FB._has_spec_id(tspecs) and FB.spec_of(tspecs, tspec) is None:
            raise GrabError(f"第 {tier} 档目标池 {tpool} 中不存在规格 {tspec}", code=400)
        _, tpl_src, tpl_err = FB.resolve_target_base(
            cfg,
            target_pool=tpool,
            target_pool_id=tpool_id,
            source_clone=src_clone, source_job_id=source_job_id,
            holder=holder,
            target_spec=tspec,
        )
        evals.append({
            "tier": tier,
            "pool": tpool,
            "pool_id": tpool_id,
            "spec": item["spec"],
            "specs": tspecs,
            "template_ok": tpl_err is None,
            "template_source": tpl_src,
            "template_error": tpl_err,
        })
    return evals


def validate_task_spec(cfg: dict, body: dict[str, Any], *, state: dict[str, Any] | None = None,
                       account: str | None = None, check_duplicate: bool = True,
                       require_template: bool = True, people: dict | None = None,
                       exclude_task_id: str | None = None) -> dict[str, Any]:
    """统一校验抢卡创建/预览请求（支持多档位优先级目标池，满卡时允许挂起，严守准入红线）。"""
    mode = _normalize_mode(body.get("mode"))
    targets = normalize_targets(
        body.get("targets"),
        target_pool=body.get("target_pool"),
        target_spec=body.get("target_spec"),
        strict=True,
    )
    info = FB.pools_info()
    force_ack = _parse_bool_strict(body.get("force_ack"), "强停授权 force_ack", default=False)
    continue_upgrade = _parse_bool_strict(body.get("continue_upgrade"), "多档继续升级 continue_upgrade", default=(len(targets) > 1))
    boots = load_json(F.state_file("boot.json"), {})
    st = state if state is not None else load_state(strict=True)
    default_wait_h = (st.get("settings") or {}).get("default_wait_h", DEFAULT_SETTINGS["default_wait_h"])
    wait_h = _parse_wait_h(body.get("wait_h"), default_wait_h)
    priority = _parse_priority(body.get("priority"), 50)
    request_id = str(body.get("request_id") or "").strip() or None

    src_clone: dict | None = None
    if mode == "migrate":
        sid = str(body.get("sid") or "").strip()
        if not sid:
            raise GrabError("跨池迁移必须指定源服务器 sid", code=400)
        srv_map = {x["id"]: x for x in FB.slots(cfg)}
        old = srv_map.get(sid)
        if old is None:
            raise GrabError(f"找不到在用服务器 {sid}", code=404)
        ok_src, src_why = check_source_eligible(cfg, old)
        if not ok_src:
            raise GrabError(src_why or f"{sid} 不符合跨池抢卡条件", code=409)
        brec = boots.get(sid) if isinstance(boots, dict) else None
        raw_clone = brec.get("clone") if isinstance(brec, dict) else None
        if isinstance(raw_clone, dict) and FB.is_multi_role_clone(raw_clone):
            raise GrabError(f"{sid} 为多角色作业模板，首版暂不支持跨池自动抢卡", code=409)
        src_clone = raw_clone if isinstance(raw_clone, dict) else None
        if exclude_task_id:
            prior = next((x for x in st["tasks"] if x["id"] == exclude_task_id), None)
            if prior and prior.get("sid") == sid and not source_matches(prior, old):
                raise GrabError(SOURCE_CHANGED, code=409)
        identity = source_identity(old)
        holder, source_pool = identity["holder"], identity["source_pool"]
        gpus = _source_gpus(cfg, old, boots)
        from . import fleetops as FO
        known_id, bound, _ = FO._bound_known_id(old, brec)
        source_job_id = known_id if bound else None
        if check_duplicate:
            dup = next(
                (
                    t for t in st.get("tasks") or []
                    if t.get("status") not in TERMINAL_STATUSES
                    and t.get("id") != exclude_task_id
                    and t.get("sid") == sid
                    and (not request_id or t.get("request_id") != request_id)
                ),
                None,
            )
            if dup is not None:
                raise GrabError(f"{sid} 已有未结束的抢卡任务（{dup['id']}），不能重复挂起", code=409)
            if source_job_id and source_job_id in claimed_source_job_ids(exclude_task_id=exclude_task_id, state=st):
                raise GrabError(f"{sid} 对应作业 {source_job_id} 已被其他在途抢卡任务占用", code=409)
    else:
        if force_ack:
            raise GrabError("空位补开模式没有待停旧机，不接受强停授权 force_ack", code=400)
        holder = str(body.get("holder") or body.get("person") or "").strip()
        if not holder or not P.NAME_RE.match(holder):
            raise GrabError(f"空位补开必须指定合法持有人（字母、数字、_ ~ -，最多 32 个）：{holder or '（空）'}", code=400)
        ppl = FB.people(cfg) if people is None else people
        pp = ppl.get(holder) or {}
        img, _, _ = FB.settings_of(pp)
        if not img:
            raise GrabError(f"{holder} 未配置镜像且缺少默认镜像，无法创建空位补开任务", code=400)
        raw_gpus = body.get("gpus")
        try:
            gpus = FB.parse_gpus(1 if raw_gpus in (None, "") else raw_gpus) or 1
        except P.PlatformError as exc:
            raise GrabError(str(exc), code=400) from None
        sid = None
        source_pool = None
        source_job_id = None
        identity = dict(sid=None, holder=holder, source_pool=None, source_job=None, source_port=None, source_mine=False)

    target_evals = _evaluate_targets(
        cfg, targets, info=info, source_pool=source_pool,
        src_clone=src_clone, source_job_id=source_job_id, holder=holder, sid=sid,
    )
    if len(target_evals) == 1 and target_evals[0]["template_source"] == "multi_role":
        raise GrabError(target_evals[0]["template_error"] or "目标池为多角色作业模板，首版暂不支持抢卡", code=409)
    has_any_template = any(e["template_ok"] for e in target_evals)
    if require_template and not has_any_template:
        if all(e["template_source"] == "multi_role" for e in target_evals):
            raise GrabError(target_evals[0]["template_error"] or "目标池为多角色作业模板，首版暂不支持抢卡", code=409)
        detail = target_evals[0]["template_error"] if len(target_evals) == 1 else "全部目标资源池均缺少可用开机模板，请先「与平台核对」或选择已有模板的资源池"
        raise GrabError(detail or "全部目标资源池均缺少可用开机模板", code=400)

    first = target_evals[0]
    return {
        "mode": mode,
        "request_id": request_id,
        **identity,
        "source_job_id": source_job_id,
        "targets": targets,
        "target_evals": target_evals,
        "target_pool": first["pool"],
        "target_pool_id": first["pool_id"],
        "target_spec": first["spec"] or None,
        "gpus": int(gpus),
        "priority": priority,
        "wait_h": wait_h,
        "force_ack": force_ack,
        "continue_upgrade": continue_upgrade,
        "template_source": first["template_source"],
        "template_error": first["template_error"],
        "base_ok": first["template_ok"],
        "has_any_template": has_any_template,
        "account": account,
    }


def grab_quota_usage(cfg: dict) -> dict:
    """登记占用加上次核对的未登记作业。按已计入的 ID 去重，未知卡数不能放宽上限。"""
    from . import fleetops as FO
    plat = FO.platform_state()
    usage = dict(FB.quota_usage(cfg, plat=plat))
    active = usage["active_job_ids"]
    for row in P.unique_jobs(plat.get("running") or []):
        jid = P.job_id(row)
        if row.get("sid") or jid in active:
            continue
        key = "private" if FB.is_private(cfg, row.get("pool")) else "public"
        count = FO._job_gpus(row, default=None)
        usage[key] += count or usage[key + "_max"] or 1
        if jid:
            active.add(jid)
    return usage


def quota_preview_for_pool(
    cfg: dict,
    pool: str,
    *,
    mode: str,
    sid: str | None,
    source_pool: str | None,
    gpus: int,
    state: dict[str, Any],
    q: Mapping[str, Any] | None = None,
    reserved_pair: tuple[int, int] | None = None,
    exclude_task_id: str | None = None,
    lang: str = "zh-CN",
) -> dict[str, Any]:
    """按单个目标池类别独立核算净增配额（同池类别迁移扣旧，跨类别绝不扣旧；预览与巡检共用唯一实现）。"""
    usage: Mapping[str, Any] = grab_quota_usage(cfg) if q is None else q
    tgt_priv = FB.is_private(cfg, pool)
    used = usage["private"] if tgt_priv else usage["public"]
    lim = usage["private_max"] if tgt_priv else usage["public_max"]
    deduct = 0
    if mode == "migrate" and source_pool:
        src_priv = FB.is_private(cfg, source_pool)
        if src_priv == tgt_priv:
            raw_old = (usage.get("by_id") or {}).get(sid) if sid else None
            if isinstance(raw_old, int) and not isinstance(raw_old, bool) and raw_old > 0:
                deduct = raw_old
    res_priv, res_pub = reserved_pair or reserved_gpus_by_class(
        cfg, exclude_task_id=exclude_task_id, state=state, active_job_ids=usage.get("active_job_ids", ()),
    )
    reserved = res_priv if tgt_priv else res_pub
    after = max(0, used - deduct) + reserved + int(gpus)
    kind_lbl = i18n.t("fleet.pool_private" if tgt_priv else "fleet.pool_public", lang)
    deduct_txt = i18n.t("fleet.grab_quota_deduct", lang, deduct=deduct) if deduct else ""
    res_txt = i18n.t("fleet.grab_quota_reserved", lang, reserved=reserved) if reserved else ""
    lim_txt = i18n.t("fleet.grab_quota_lim", lang, lim=lim) if lim is not None else ""
    return {
        "private": tgt_priv,
        "used": used,
        "deduct": deduct,
        "reserved": reserved,
        "add": int(gpus),
        "after": after,
        "limit": lim,
        "ok": lim is None or after <= lim,
        "note": i18n.t("fleet.grab_quota_note", lang, kind=kind_lbl, used=used, deduct=deduct_txt,
                       reserved=res_txt, after=after, lim=lim_txt),
    }


def _check_single_target_preview(
    cfg: dict,
    ev: dict[str, Any],
    spec: dict[str, Any],
    st: dict[str, Any],
    *,
    checked_at: float | None,
    q: Mapping[str, Any],
    reserved_pair: tuple[int, int],
    lang: str = "zh-CN",
) -> dict[str, Any]:
    """生成 preview_task 单档预检对象 target_checks[i]。"""
    pool = ev["pool"]
    sp_pref = ev["spec"] or None
    specs = ev["specs"]
    avail_gpus, exhausted = FB.pool_avail_gpus(specs, checked_at)
    unknown_free = checked_at is None or (avail_gpus is None and not exhausted)
    picked, sp_note = FB.pick_target_spec(specs, spec["gpus"], prefer_spec=sp_pref, require_zero_queue=True, lang=lang)
    resolved_spec = str(picked["specificationId"]) if picked is not None else sp_pref
    quota = quota_preview_for_pool(
        cfg, pool, mode=spec["mode"], sid=spec["sid"], source_pool=spec["source_pool"],
        gpus=spec["gpus"], state=st, q=q, reserved_pair=reserved_pair, lang=lang,
    )
    pending = has_pending_cleanup(cfg, pool, state=st)
    reasons: list[str] = []
    reason_codes: list[str] = []
    if not ev["template_ok"]:
        reason_codes.append("no_template")
        reasons.append(i18n.t("fleet.grab_reason_no_template", lang) if lang != "zh-CN" else (ev["template_error"] or i18n.t("fleet.grab_reason_no_template", lang)))
    if pending is not None:
        reason_codes.append("pending_cleanup")
        reasons.append(i18n.t("fleet.grab_reason_cleanup", lang, id=pending["id"], status=pending["status"]))
    if not quota["ok"]:
        reason_codes.append("quota")
        reasons.append(i18n.t("fleet.grab_reason_quota", lang, note=quota["note"]))
    if unknown_free:
        reason_codes.append("unknown_free")
        reasons.append(i18n.t("fleet.grab_reason_unknown_free", lang))
    elif exhausted:
        reason_codes.append("exhausted")
        reasons.append(i18n.t("fleet.grab_reason_full", lang))
    elif picked is None:
        reason_codes.append("no_spec")
        reasons.append(sp_note or i18n.t("fleet.grab_reason_no_spec", lang))
    tier_ok = bool(ev["template_ok"] and quota["ok"] and pending is None and not unknown_free and not exhausted and picked is not None)
    return {
        "tier": ev["tier"],
        "pool": pool,
        "spec": ev["spec"],
        "resolved_spec": resolved_spec,
        "resolved_spec_name": FB.spec_name(specs, resolved_spec) if resolved_spec else None,
        "template_ok": ev["template_ok"],
        "template_source": ev["template_source"],
        "template_error": ev["template_error"],
        "free_gpus": avail_gpus,
        "unknown_free": unknown_free,
        "exhausted": exhausted,
        "quota": quota,
        "ok": tier_ok,
        "reasons": reasons,
        "reason_codes": reason_codes,
    }


def _resolve_preview_exclude_id(st: dict[str, Any], raw_id: str | None, body: dict[str, Any]) -> str | None:
    """仅当 exclude_task_id 对应真实存在的静止态任务且模式/源机匹配时才允许排除其自身预留（防创建预览绕过在途预留）。"""
    if not raw_id:
        return None
    task = next((x for x in st.get("tasks") or [] if x.get("id") == raw_id), None)
    if task is None or task.get("status") not in EDITABLE_STATUSES:
        return None
    mode = _normalize_mode(body.get("mode"))
    if task.get("mode") != mode:
        return None
    if mode == "migrate" and str(body.get("sid") or "").strip() != str(task.get("sid") or ""):
        return None
    if mode == "open" and str(body.get("holder") or body.get("person") or "").strip() != str(task.get("holder") or ""):
        return None
    return raw_id


def preview_task(cfg: dict, body: dict[str, Any], *, account: str | None = None, t: float | None = None,
                 exclude_task_id: str | None = None, lang: str = "zh-CN") -> dict[str, Any]:
    """本地只读预览多档位抢卡计划、逐档模板/余量/净配额与风险提示（不连真平台）。"""
    now = board_now() if t is None else t
    st = load_state(strict=True)
    raw_ex = exclude_task_id or (str(body.get("exclude_task_id") or "").strip() or None)
    ex_tid = _resolve_preview_exclude_id(st, raw_ex, body)
    spec = validate_task_spec(cfg, body, state=st, account=account, check_duplicate=False, require_template=False, exclude_task_id=ex_tid)
    info = FB.pools_info()
    checked_at = info.get("t")
    q = grab_quota_usage(cfg)
    reserved_pair = reserved_gpus_by_class(cfg, exclude_task_id=ex_tid, state=st, active_job_ids=q["active_job_ids"])
    target_checks = [
        _check_single_target_preview(cfg, ev, spec, st, checked_at=checked_at, q=q, reserved_pair=reserved_pair, lang=lang)
        for ev in spec["target_evals"]
    ]
    first_chk = target_checks[0]
    can_create = bool(spec["has_any_template"])
    block_code = None if can_create else "no_template"
    block_reason = (
        None
        if can_create
        else (
            (i18n.t("fleet.grab_reason_no_template", lang) if lang != "zh-CN" else first_chk["template_error"])
            if len(target_checks) == 1
            else i18n.t("fleet.grab_block_all", lang)
        )
    )
    risks: list[str] = []
    sep = "; " if lang == "en" else "；"
    if not can_create and block_reason:
        risks.append(block_reason)
    elif len(target_checks) == 1:
        if first_chk["exhausted"]:
            risks.append(i18n.t("fleet.grab_risk_full", lang, pool=first_chk["pool"]))
        if not first_chk["template_ok"]:
            risks.append(i18n.t("fleet.grab_reason_no_template", lang) if lang != "zh-CN" else (first_chk["template_error"] or i18n.t("fleet.grab_reason_no_template", lang)))
        if not first_chk["quota"]["ok"]:
            risks.append(i18n.t("fleet.grab_risk_quota", lang, note=first_chk["quota"]["note"]))
        pending = has_pending_cleanup(cfg, first_chk["pool"], state=st)
        if pending is not None:
            risks.append(i18n.t("fleet.grab_risk_cleanup", lang, id=pending["id"], status=pending["status"]))
    else:
        for tc in target_checks:
            if tc["reasons"]:
                risks.append(i18n.t("fleet.grab_risk_tier", lang, tier=tc["tier"], pool=tc["pool"], reasons=sep.join(tc["reasons"])))
    if spec["mode"] == "migrate":
        risks.append(i18n.t("fleet.grab_risk_force" if spec["force_ack"] else "fleet.grab_risk_no_force", lang))
    return {
        "ok": True,
        "can_create": can_create,
        "block_code": block_code,
        "block_reason": block_reason,
        "server_time": round(now),
        "mode": spec["mode"],
        "sid": spec["sid"],
        "holder": spec["holder"],
        "source_pool": spec["source_pool"],
        "targets": spec["targets"],
        "target_checks": target_checks,
        "target_pool": spec["target_pool"],
        "target_spec": spec["target_spec"],
        "gpus": spec["gpus"],
        "priority": spec["priority"],
        "wait_h": spec["wait_h"],
        "force_ack": spec["force_ack"],
        "continue_upgrade": spec["continue_upgrade"],
        "template_source": spec["template_source"],
        "template_ok": first_chk["template_ok"],
        "template_error": spec["template_error"],
        "target_avail_gpus": first_chk["free_gpus"],
        "target_exhausted": first_chk["exhausted"],
        "quota": first_chk["quota"],
        "risks": risks,
    }


def create_task(cfg: dict, body: dict[str, Any], *, account: str | None = None, recovery: dict | None = None,
                t: float | None = None, rng: random.Random | None = None) -> tuple[dict[str, Any], bool]:
    """创建一次性抢卡任务（支持多档位 targets 与 request_id 幂等去重；返回 (task, created)）。"""
    LS.need("创建自动抢卡任务")
    now = board_now() if t is None else t
    owner = LS.ident()
    created_flag = False
    # people 可能补写人员登记，须在获取全局状态写锁前完成。
    people = FB.people(cfg) if _normalize_mode(body.get("mode")) == "open" else {}

    def _mutate(st: dict[str, Any]) -> dict[str, Any]:
        nonlocal created_flag
        req_id = str(body.get("request_id") or "").strip() or None
        existing = next((x for x in st["tasks"] if x.get("request_id") == req_id), None) if req_id else None
        spec = validate_task_spec(
            cfg, body, state=st, account=account, people=people,
            check_duplicate=True, require_template=True,
            exclude_task_id=(existing["id"] if existing is not None else None),
        )
        if recovery:
            LS.need(i18n.notice("recover_policy"))
            if spec["source_job_id"] != recovery["job_id"] or (existing and existing.get("recovery") != recovery):
                raise GrabError(i18n.notice("recover_changed"))
        fp = _intent_fingerprint(spec)
        if existing is not None:
            if _intent_fingerprint(existing) == fp:
                return copy.deepcopy(existing)
            raise GrabError(f"请求编号 request_id={req_id} 已被另一项不同参数的抢卡任务占用", code=409)
        tid = f"g_{secrets.token_hex(4)}"
        ts = round(now)
        exp = (ts + int(spec["wait_h"]) * 3600) if spec["wait_h"] else None
        raw_note = body.get("note")
        note = (raw_note.strip()[:200] or None) if isinstance(raw_note, str) else None
        task: dict[str, Any] = {
            "id": tid,
            "rev": 1,
            "request_id": req_id,
            "mode": spec["mode"],
            "priority": spec["priority"],
            "status": "waiting",
            "sid": spec["sid"],
            "source_job_id": spec["source_job_id"],
            "source_job": spec["source_job"],
            "source_port": spec["source_port"],
            "source_mine": spec["source_mine"],
            "holder": spec["holder"],
            "source_pool": spec["source_pool"],
            "targets": copy.deepcopy(spec["targets"]),
            "matched_target": None,
            "target_pool": spec["target_pool"],
            "target_spec": spec["target_spec"],
            "gpus": spec["gpus"],
            "force_ack": bool(spec["force_ack"]),
            "force_ack_by": account if spec["force_ack"] else None,
            "force_ack_at": ts if spec["force_ack"] else None,
            "continue_upgrade": bool(spec["continue_upgrade"]),
            "parent_task_id": None,
            "followup_task_id": None,
            "note": note,
            "created_at": ts,
            "created_by": account,
            "updated_at": ts,
            "expires_at": exp,
            "err_count": 0,
            "next_retry_at": None,
            "last_reason": None,
            "last_note": "已加入抢卡守候队列",
            "last_err": None,
            "warned": {},
            "attempt": None,
        }
        if recovery:
            task["recovery"] = recovery
            task["last_note"] = i18n.notice("recover_link", pool=task["source_pool"], task=tid)
        st["tasks"].append(task)
        if not st.get("lease_owner"):
            st["lease_owner"] = owner
        ensure_waiting_next_check(st, now, rng=rng)
        created_flag = True
        return copy.deepcopy(task)

    task = edit_state(_mutate)
    if created_flag:
        route = format_targets_route(task)
        src_txt = f"{task['sid']}（{task['source_pool']} → {route}）" if task["mode"] == "migrate" else f"{task['holder']} 空位补开 → {route}"
        ack_txt = "，已开启强停授权" if task.get("force_ack") else ""
        log_events([{"kind": "grab", "host": task.get("sid"), "who": account or task.get("holder"),
                     "msg": f"新建自动抢卡任务 {task['id']}：{src_txt}，{task['gpus']} 卡{ack_txt}"}], now)
        notify_grab_wake()
    return task, created_flag


def update_settings(body: dict[str, Any], *, account: str | None = None, t: float | None = None,
                    rng: random.Random | None = None) -> dict[str, Any]:
    """热更新抢卡固定巡检间隔与默认守候时长（按上次巡检基准推进，不归零防连刷）。"""
    del rng
    LS.need("修改自动抢卡设置")
    now = board_now() if t is None else t

    def _mutate(st: dict[str, Any]) -> dict[str, Any]:
        if "rev" in body and body["rev"] is not None:
            want_rev = _parse_rev_strict(body["rev"], "状态版本号 rev")
            if want_rev is not None and want_rev != int(st["rev"]):
                raise GrabError("抢卡设置已被更新，请刷新后重试", code=409)
        if "settings_rev" in body:
            want_srev = _parse_rev_strict(body["settings_rev"], "巡检设置版本号 settings_rev", required=True)
            if want_srev != int(st.get("settings_rev") or 0):
                raise GrabError("抢卡巡检设置已被其他人更新，请刷新后重试", code=409)
        new_set = validate_settings(body, st.get("settings"))
        st["settings"] = new_set
        st["settings_rev"] = int(st.get("settings_rev") or 0) + 1
        has_waiting = any(x.get("status") == "waiting" for x in st["tasks"])
        if has_waiting:
            last_at = (st.get("last_check") or {}).get("t")
            base_t = float(last_at) if isinstance(last_at, (int, float)) else now
            st["next_check_at"] = next_check_at(base_t, new_set)
        else:
            st["next_check_at"] = None
        return copy.deepcopy(st["settings"])

    saved = edit_state(_mutate)
    int_txt = fmt_interval_s(cast(int, saved["interval_s"]))
    log_events([{"kind": "grab", "who": account,
                 "msg": f"更新自动抢卡设置：每 {int_txt} 固定巡检，默认守候 {saved['default_wait_h'] or '无限'} 小时"}], now)
    notify_grab_wake()
    return saved


def _find_task(st: dict[str, Any], task_id: str, rev: object = None, *, require_rev: bool = False) -> dict[str, Any]:
    tid = str(task_id or "").strip()
    want_rev = _parse_rev_strict(rev, "任务版本号 rev", required=require_rev)
    task = next((x for x in st["tasks"] if x.get("id") == tid), None)
    if task is None:
        raise GrabError(f"找不到抢卡任务 {tid}", code=404)
    if want_rev is not None and want_rev != int(task.get("rev") or 0):
        raise GrabError(f"任务 {tid} 状态已变化，请刷新后重试", code=409)
    return task


def update_priority(body: dict[str, Any], *, account: str | None = None, t: float | None = None) -> list[dict[str, Any]]:
    """调整抢卡任务优先级（支持传入 order 列表或单任务 id + priority）。"""
    LS.need("调整自动抢卡优先级")
    now = board_now() if t is None else t
    ts = round(now)

    def _mutate(st: dict[str, Any]) -> list[dict[str, Any]]:
        if isinstance(body.get("order"), list):
            order = [str(x).strip() for x in body["order"] if str(x).strip()]
            by_id = {x["id"]: x for x in st["tasks"]}
            for idx, tid in enumerate(order, 1):
                if tid not in by_id:
                    raise GrabError(f"找不到抢卡任务 {tid}", code=404)
                by_id[tid]["priority"] = idx * 10
                by_id[tid]["rev"] = int(by_id[tid].get("rev") or 0) + 1
                by_id[tid]["updated_at"] = ts
            return [copy.deepcopy(by_id[tid]) for tid in order]
        tid = str(body.get("id") or body.get("task_id") or "").strip()
        prio = _parse_priority(body.get("priority"))
        task = _find_task(st, tid, body.get("rev"))
        task["priority"] = prio
        task["rev"] = int(task.get("rev") or 0) + 1
        task["updated_at"] = ts
        return [copy.deepcopy(task)]

    updated = edit_state(_mutate)
    log_events([{"kind": "grab", "who": account, "msg": f"调整自动抢卡优先级（涉及 {len(updated)} 项任务）"}], now)
    return updated


def _edit_task_merge_body(task: dict[str, Any], body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """组装 edit_task 交给 validate_task_spec 统一校验的合并请求体，严格校验布尔与别名冲突。"""
    cont_up = (
        _parse_bool_strict(body["continue_upgrade"], "多档继续升级 continue_upgrade", default=bool(task.get("continue_upgrade", False)))
        if "continue_upgrade" in body
        else bool(task.get("continue_upgrade", False))
    )
    merged: dict[str, Any] = {
        "mode": task["mode"],
        "priority": body["priority"] if "priority" in body else _task_priority(task),
        "continue_upgrade": cont_up,
    }
    if "targets" in body:
        merged["targets"] = body["targets"]
    elif "target_pool" in body or "target_spec" in body:
        merged["target_pool"] = body.get("target_pool", task.get("target_pool"))
        merged["target_spec"] = body.get("target_spec", task.get("target_spec"))
    else:
        merged["targets"] = copy.deepcopy(task_targets(task))
    cur_force = bool(task.get("force_ack", False))
    has_fs, has_fa = ("force_stop" in body), ("force_ack" in body)
    if has_fs and has_fa:
        v_fs = _parse_bool_strict(body["force_stop"], "强停授权 force_stop", default=cur_force)
        v_fa = _parse_bool_strict(body["force_ack"], "强停授权 force_ack", default=cur_force)
        if body["force_stop"] is not None and body["force_ack"] is not None and v_fs != v_fa:
            raise GrabError("force_stop 与 force_ack 取值冲突，请仅传其中一个", code=400)
        merged["force_ack"] = v_fs if body["force_stop"] is not None else v_fa
    elif has_fs:
        merged["force_ack"] = _parse_bool_strict(body["force_stop"], "强停授权 force_stop", default=cur_force)
    elif has_fa:
        merged["force_ack"] = _parse_bool_strict(body["force_ack"], "强停授权 force_ack", default=cur_force)
    else:
        merged["force_ack"] = cur_force
    has_mw, has_wh = ("max_wait_h" in body), ("wait_h" in body)
    has_wait = has_mw or has_wh
    if has_mw and has_wh:
        w1 = _parse_wait_h(0 if (body["max_wait_h"] is None or body["max_wait_h"] == "") else body["max_wait_h"], None)
        w2 = _parse_wait_h(0 if (body["wait_h"] is None or body["wait_h"] == "") else body["wait_h"], None)
        if w1 != w2:
            raise GrabError("max_wait_h 与 wait_h 取值冲突，请仅传其中一个", code=400)
        merged["wait_h"] = 0 if w1 is None else w1
    elif has_wait:
        raw_wait = body["max_wait_h"] if has_mw else body.get("wait_h")
        merged["wait_h"] = 0 if (raw_wait is None or raw_wait == "") else raw_wait
    else:
        merged["wait_h"] = 0
    if task["mode"] == "migrate":
        merged["sid"] = task.get("sid")
    else:
        merged["holder"] = task.get("holder")
        merged["gpus"] = task.get("gpus")
    return merged, has_wait


def edit_task(
    cfg: dict,
    body: dict[str, Any],
    *,
    account: str | None = None,
    t: float | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """在线编辑静止态（waiting/paused/tripped）抢卡任务配置，并可选原子更新队列巡检间隔（唯一实现，#1138）。"""
    LS.need("编辑自动抢卡任务")
    now = board_now() if t is None else t
    ts = round(now)
    tid = str(body.get("id") or body.get("task_id") or "").strip()
    current = _find_task(load_state(), tid)
    people = FB.people(cfg) if current["mode"] == "open" else {}
    has_poll = "interval_s" in body
    has_note = "note" in body
    new_note: str | None = None
    if has_note:
        raw_note = body.get("note")
        if raw_note is not None and not isinstance(raw_note, str):
            raise GrabError("备注 note 须为字符串或 null", code=400)
        new_note = raw_note.strip()[:200] or None if isinstance(raw_note, str) else None

    def _mutate(st: dict[str, Any]) -> dict[str, Any]:
        task = _find_task(st, tid, body.get("rev"), require_rev=True)
        status = str(task.get("status") or "")
        if status not in EDITABLE_STATUSES:
            raise GrabError(f"任务 {task['id']} 当前处于 {status} 状态，仅允许编辑守候中、已暂停或出错暂停的任务", code=409)
        att = task.get("attempt")
        if isinstance(att, dict) and att.get("submit_sent") and not att.get("refused"):
            raise GrabError(f"任务 {task['id']} 存在已发出提交记录，禁止编辑，请先执行核对", code=409)
        if has_poll and "settings_rev" in body:
            want_srev = _parse_rev_strict(body["settings_rev"], "巡检设置版本号 settings_rev", required=True)
            if want_srev != int(st.get("settings_rev") or 0):
                raise GrabError("抢卡巡检设置已被其他人更新，请刷新后重试", code=409)
        new_settings: dict[str, int | None] | None = None
        if has_poll:
            new_settings = validate_settings({"interval_s": body["interval_s"]}, st.get("settings"))

        merged, has_wait = _edit_task_merge_body(task, body)
        spec = validate_task_spec(
            cfg, merged, state=st, account=account, people=people,
            check_duplicate=True, require_template=True, exclude_task_id=task["id"],
        )

        old_targets = task_targets(task)
        new_targets = copy.deepcopy(spec["targets"])
        targets_changed = old_targets != new_targets
        task["targets"] = new_targets
        if targets_changed:
            reset_unsubmitted_match(task)
            task["last_reason"] = None
            task["next_retry_at"] = None
            if status != "tripped":
                task["err_count"] = 0
                task["last_err"] = None
        elif not task.get("matched_target") and new_targets:
            task["target_pool"] = new_targets[0]["pool"]
            task["target_spec"] = new_targets[0]["spec"] or None

        task["priority"] = spec["priority"]
        task["continue_upgrade"] = bool(spec["continue_upgrade"])
        prev_force = bool(task.get("force_ack", False))
        new_force = bool(spec["force_ack"])
        task["force_ack"] = new_force
        if new_force and not prev_force:
            task["force_ack_by"] = account
            task["force_ack_at"] = ts
        elif not new_force:
            task["force_ack_by"] = None
            task["force_ack_at"] = None
        if has_wait:
            task["expires_at"] = (ts + int(spec["wait_h"]) * 3600) if spec["wait_h"] else None
        if has_note:
            task["note"] = new_note

        task["rev"] = int(task.get("rev") or 0) + 1
        task["updated_at"] = ts
        task["last_note"] = "已更新抢卡任务配置"

        if new_settings is not None:
            st["settings"] = new_settings
            st["settings_rev"] = int(st.get("settings_rev") or 0) + 1
            ensure_waiting_next_check(st, now, rng=rng, force_recalc=True)

        new_st_rev = int(st.get("rev") or 0) + 1
        new_srev = int(st.get("settings_rev") or 0)
        poll_msg = f"（巡检间隔调整为 {fmt_interval_s(cast(int, st['settings']['interval_s']))}）" if new_settings is not None else ""
        return {
            "task": copy.deepcopy(task),
            "settings": copy.deepcopy(st["settings"]),
            "rev": new_st_rev,
            "settings_rev": new_srev,
            "msg": f"已保存任务 {task['id']} 配置{poll_msg}",
        }

    res = edit_state(_mutate)
    task_out = res["task"]
    route = format_targets_route(task_out)
    ack_txt = "，允许强停" if task_out.get("force_ack") else ""
    poll_txt = f"，队列巡检每 {fmt_interval_s(cast(int, res['settings']['interval_s']))}" if has_poll else ""
    log_events([{"kind": "grab", "host": task_out.get("sid"), "who": account or task_out.get("holder"),
                 "msg": f"编辑自动抢卡任务 {task_out['id']}：目标 {route}，P{task_out['priority']}{ack_txt}{poll_txt}"}], now)
    notify_grab_wake()
    return res


def pause_task(task_id: str, *, rev: object = None, account: str | None = None,
               reason: str | None = None, t: float | None = None) -> dict[str, Any]:
    """暂停抢卡任务；已进入提交后不可逆阶段拒绝直接暂停为 waiting/paused。"""
    LS.need("暂停自动抢卡任务")
    now = board_now() if t is None else t
    ts = round(now)

    def _mutate(st: dict[str, Any]) -> dict[str, Any]:
        task = _find_task(st, task_id, rev)
        status = task.get("status")
        if status in TERMINAL_STATUSES:
            raise GrabError(f"任务 {task['id']} 已结束（{status}），无法暂停", code=409)
        if status in NO_CANCEL_STATUSES:
            raise GrabError(f"任务 {task['id']} 正处于不可逆执行或待善后阶段（{status}），请先完成核对或善后", code=409)
        if status == "running":
            task["pause_requested"] = True
            task["last_note"] = reason or "已请求暂停，等待当前预检安全退出"
        else:
            task["status"] = "paused"
            task["last_note"] = reason or "已人工暂停"
        task["rev"] = int(task.get("rev") or 0) + 1
        task["updated_at"] = ts
        ensure_waiting_next_check(st, now)
        return copy.deepcopy(task)

    task = edit_state(_mutate)
    log_events([{"kind": "grab", "host": task.get("sid"), "who": account or task.get("holder"),
                 "msg": f"暂停自动抢卡任务 {task['id']}：{task.get('last_note')}"}], now)
    return task


def resume_task(cfg: dict, task_id: str, *, rev: object = None, account: str | None = None,
                t: float | None = None, rng: random.Random | None = None) -> dict[str, Any]:
    """恢复已暂停或熔断的任务（解除主备切换暂停或连续错误熔断，需先复核源机仍合规）。"""
    LS.need("恢复自动抢卡任务")
    now = board_now() if t is None else t
    ts = round(now)
    owner = LS.ident()

    def _mutate(st: dict[str, Any]) -> dict[str, Any]:
        task = _find_task(st, task_id, rev)
        status = task.get("status")
        if status not in ("paused", "tripped"):
            raise GrabError(f"任务 {task['id']} 当前状态为 {status}，只有 paused / tripped 可以恢复", code=409)
        att = task.get("attempt")
        if isinstance(att, dict) and att.get("submit_sent") and not att.get("refused"):
            raise GrabError(f"任务 {task['id']} 存在已发出提交记录，禁止直接恢复，请先执行核对", code=409)
        if task.get("expires_at") and now >= float(task["expires_at"]):
            raise GrabError(f"任务 {task['id']} 守候已到期，请新建任务", code=409)
        if task.get("mode") == "migrate" and task.get("sid"):
            s = next((x for x in FB.slots(cfg) if x["id"] == task["sid"]), None)
            if s is None:
                raise GrabError(f"源服务器 {task['sid']} 已不在清单中，无法恢复迁移任务", code=409)
            if not source_matches(task, s):
                raise GrabError(SOURCE_CHANGED, code=409)
            rec = load_json(F.state_file("boot.json"), {}).get(task["sid"]) or {}
            jid = P.job_id({"id": rec.get("job_id")})
            if _controlled_successor(task, rec, jid, s):
                task["source_job_id"] = jid
            if task.get("source_job_id") in claimed_source_job_ids(exclude_task_id=task["id"], state=st):
                raise GrabError("源作业已被其他抢卡任务占用", code=409)
            ok_src, src_why = check_source_eligible(cfg, s)
            if not ok_src:
                raise GrabError(src_why or f"源服务器 {task['sid']} 当前不允许恢复抢卡", code=409)
        had_other_waiting = any(x.get("status") == "waiting" for x in st["tasks"])
        task["status"] = "waiting"
        task["err_count"] = 0
        task["next_retry_at"] = None
        task.pop("source_retry_at", None)
        task["last_err"] = None
        task["last_reason"] = None
        task["last_note"] = "已人工核对并恢复守候"
        reset_unsubmitted_match(task)
        task.pop("pause_requested", None)
        task["rev"] = int(task.get("rev") or 0) + 1
        task["updated_at"] = ts
        st["lease_owner"] = owner
        st["error_streak"] = 0
        ensure_waiting_next_check(st, now, rng=rng, force_recalc=(not had_other_waiting))
        return copy.deepcopy(task)

    task = edit_state(_mutate)
    log_events([{"kind": "grab", "host": task.get("sid"), "who": account or task.get("holder"),
                 "msg": f"恢复自动抢卡任务 {task['id']}"}], now)
    notify_grab_wake()
    return task


def cancel_task(task_id: str, *, rev: object = None, account: str | None = None,
                t: float | None = None) -> dict[str, Any]:
    """安全取消抢卡任务：submitting / handoff / retiring / needs_reconcile / cleanup_failed 期间严禁草率取消。"""
    LS.need("取消自动抢卡任务")
    now = board_now() if t is None else t
    ts = round(now)

    def _mutate(st: dict[str, Any]) -> dict[str, Any]:
        task = _find_task(st, task_id, rev)
        status = task.get("status")
        if status in TERMINAL_STATUSES:
            raise GrabError(f"任务 {task['id']} 已结束（{status}）", code=409)
        att = task.get("attempt")
        if status in NO_CANCEL_STATUSES or (isinstance(att, dict) and att.get("submit_sent") and not att.get("refused")):
            raise GrabError(f"任务 {task['id']} 处于 {status} 阶段（可能已创建新作业或存在双机残留），不能直接取消，请先核对或善后", code=409)
        if status == "running":
            raise GrabError(f"任务 {task['id']} 正在执行预检，请稍候或先暂停", code=409)
        task["status"] = "cancelled"
        task["done_at"] = ts
        task["updated_at"] = ts
        task["last_note"] = "已取消"
        task["rev"] = int(task.get("rev") or 0) + 1
        ensure_waiting_next_check(st, now)
        return copy.deepcopy(task)

    task = edit_state(_mutate)
    log_events([{"kind": "grab", "host": task.get("sid"), "who": account or task.get("holder"),
                 "msg": f"取消自动抢卡任务 {task['id']}"}], now)
    return task


# ---------- 冲突判定、预留与主备检查（唯一实现） ----------

def grab_active_for(sid: str | None, *, state: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """判定某台服务器是否正被抢卡任务占用执行权或处于待核对/待清理状态（auto_recover / auto_renew / _check_start 共用）。"""
    if not sid:
        return None
    st = state if state is not None else load_state(strict=False)
    for task in st.get("tasks") or []:
        status = task.get("status")
        if status not in ACTIVE_EXEC_STATUSES and status not in ("needs_reconcile", "cleanup_failed"):
            continue
        if task.get("sid") == sid:
            return task
        att = task.get("attempt")
        if isinstance(att, dict) and att.get("new_sid") == sid:
            return task
    return None


def grab_waiting_for(sid: str | None, *, state: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """返回某台服务器当前处于 waiting 的跨池抢卡任务（供 auto_recover 协调目标池优先一次机会）。"""
    if not sid:
        return None
    st = state if state is not None else load_state(strict=False)
    for task in st.get("tasks") or []:
        if task.get("status") == "waiting" and task.get("mode") == "migrate" and task.get("sid") == sid:
            return task
    return None


def has_pending_cleanup(cfg: dict, pool: str | None, *, state: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """同配额类别是否存在未善后的 cleanup_failed 双机并存任务。"""
    if not pool:
        return None
    want_priv = FB.is_private(cfg, pool)
    st = state if state is not None else load_state(strict=False)
    for task in st.get("tasks") or []:
        if task.get("status") == "cleanup_failed" and FB.is_private(cfg, task_active_target(task)["pool"]) == want_priv:
            return task
    return None


def claimed_source_job_ids(*, exclude_task_id: str | None = None, state: dict[str, Any] | None = None) -> set[str]:
    """已被其他活跃抢卡任务占用的旧作业 ID 集合，防止同一旧作业被重复用于扣减配额。"""
    st = state if state is not None else load_state(strict=False)
    out: set[str] = set()
    for task in st.get("tasks") or []:
        if task.get("id") == exclude_task_id:
            continue
        if task.get("status") in RESERVED_STATUSES and task.get("source_job_id"):
            out.add(str(task["source_job_id"]))
    return out


def refresh_source_job_id(s: dict, new_jid: str | None, *, old_jid: str | None = None,
                          now: float | None = None, preflight: dict[str, Any] | None = None,
                          boot_rec: dict | None = None) -> bool:
    """受控重开只更新守候任务。巡检锁内复核执行轮次与作业占用，绑定和撤权同次落盘。"""
    sid = s["id"]
    if not new_jid or (preflight is None and not grab_waiting_for(sid)):
        return False

    def _mutate(st: dict[str, Any]) -> dict | None:
        if preflight is None:
            task = grab_waiting_for(sid, state=st)
            if not task or task.get("attempt"):
                return None
        else:
            task = _find_task(st, preflight["id"])
            att = task.get("attempt") or {}
            if (task.get("status") != "running" or att.get("submit_sent")
                    or att.get("id") != preflight["attempt"]["id"]):
                return None
        if not source_matches(task, s):
            task.update(status="paused", last_note=SOURCE_CHANGED)
        else:
            if new_jid in claimed_source_job_ids(exclude_task_id=task["id"], state=st):
                return None
            locked = task.get("source_job_id")
            if preflight is None:
                if not old_jid or locked != old_jid:
                    return None
            elif task.get("force_ack") and locked != new_jid and not _controlled_successor(task, boot_rec or {}, new_jid, s):
                task.update(force_ack=False, force_ack_by=None, force_ack_at=None)
            task["source_job_id"] = new_jid
        task["rev"] = int(task.get("rev") or 0) + 1
        task["updated_at"] = round(board_now() if now is None else now)
        return copy.deepcopy(task)

    updated = edit_state(_mutate)
    if not updated or updated["status"] == "paused":
        return False
    if preflight is not None:
        preflight.update(updated)
    return True


def reserved_gpus_by_class(cfg: dict, *, exclude_task_id: str | None = None,
                           active_job_ids: Container[str] = (),
                           state: dict[str, Any] | None = None) -> tuple[int, int]:
    """抢卡和跨池保底中尚未计入活跃作业的 GPU 预留（专用、公用）。"""
    from . import fleetops as FO
    st = state if state is not None else load_state(strict=False)
    priv_r = pub_r = 0
    for task in st.get("tasks") or []:
        if task.get("id") == exclude_task_id:
            continue
        status = task.get("status")
        if status not in ("running", "submitting", "handoff", "retiring", "needs_reconcile"):
            continue
        att = task.get("attempt") if isinstance(task.get("attempt"), dict) else {}
        new_jid = str(att.get("new_job_id") or "").strip()
        if new_jid and new_jid in active_job_ids:
            continue
        gpus = int(task.get("gpus") or 1)
        if FB.is_private(cfg, task_active_target(task)["pool"]):
            priv_r += gpus
        else:
            pub_r += gpus
    for tr in FO.pending_recover_submits(cfg):
        if str(tr.get("new_job_id") or "") in active_job_ids:
            continue
        private = FB.is_private(cfg, tr["target_pool"])
        # 旧意图没有卡数，核对前按该类配额上限保留。
        gpus = tr.get("target_gpus") or cfg.get("private_max" if private else "public_max") or 1
        if private:
            priv_r += gpus
        else:
            pub_r += gpus
    return priv_r, pub_r


def apply_lease_owner_guard(
    st: dict[str, Any],
    owner_id: str,
    now: float,
    *,
    on_reset_waiting: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """检测并冻结主备切换后的在途/待抢任务（唯一实现，fleetgrab 与 colabpool 共用）：
    - 首次无 owner 或无活跃任务时只记录 owner_id；
    - 切主时 submitting/handoff/retiring 或 submit_sent=True 冻结为 needs_reconcile，waiting/running 转 paused。"""
    prev_owner = st.get("lease_owner")
    if prev_owner == owner_id:
        return False, []
    tasks = st.get("tasks") or []
    open_tasks = [t for t in tasks if t.get("status") not in TERMINAL_STATUSES]
    if not prev_owner or not open_tasks:
        st["lease_owner"] = owner_id
        return False, []
    ts = round(now)
    affected: list[dict[str, Any]] = []
    for task in tasks:
        status = task.get("status")
        if status in TERMINAL_STATUSES:
            continue
        att = task.get("attempt") if isinstance(task.get("attempt"), dict) else None
        if status in ("submitting", "handoff", "retiring") or (att and att.get("submit_sent") and not att.get("refused")):
            if status != "cleanup_failed":
                task["status"] = "needs_reconcile"
            task["last_note"] = "检测到主备切换且存在在途提交记录，已冻结等待人工核对"
        elif status in ("waiting", "running"):
            task["status"] = "paused"
            if on_reset_waiting is not None:
                on_reset_waiting(task)
            task["last_note"] = "检测到主备切换，已自动暂停，请人工核对后恢复"
        else:
            continue
        task["rev"] = int(task.get("rev") or 0) + 1
        task["updated_at"] = ts
        affected.append(copy.deepcopy(task))
    st["lease_owner"] = owner_id
    return bool(affected), affected


def check_lease_owner(owner_id: str, now: float) -> tuple[bool, list[dict[str, Any]]]:
    """检测主备切换：若上次操作节点变更，自动暂停全部待抢任务、冻结已提交任务，绝不盲目双节点重复提交。
    返回 (是否发生切换, 受影响任务列表)。"""
    st = load_state(strict=True)
    prev_owner = st.get("lease_owner")
    if prev_owner == owner_id:
        return False, []
    open_tasks = [t for t in st["tasks"] if t.get("status") not in TERMINAL_STATUSES]
    if not prev_owner:
        if open_tasks:
            edit_state(lambda d: d.update(lease_owner=owner_id))
        return False, []
    if not open_tasks:
        edit_state(lambda d: d.update(lease_owner=owner_id))
        return False, []

    affected: list[dict[str, Any]] = []

    def _pause_all(d: dict[str, Any]) -> None:
        _changed, items = apply_lease_owner_guard(d, owner_id, now, on_reset_waiting=reset_unsubmitted_match)
        for task in d["tasks"]:
            if task["status"] == "needs_reconcile" and task.get("attempt"):
                task["attempt"]["manual_only"] = True
        affected.extend(items)

    edit_state(_pause_all)
    return bool(affected), affected


def _can_expire_task(task: dict[str, Any], now: float) -> bool:
    """锁外预判与锁内复核共用的守候到期判定唯一实现（防止并发延长守候或已提交任务被误置 expired）。"""
    if task.get("status") not in EDITABLE_STATUSES:
        return False
    if not is_expired(task, now):
        return False
    att = task.get("attempt")
    return not (isinstance(att, dict) and att.get("submit_sent") and not att.get("refused"))


def expire_due_tasks(now: float) -> list[dict[str, Any]]:
    """将在等待/暂停/熔断阶段已过守候截止的任务置为 expired 并返回到期列表（锁内必须重判 is_expired 与未提交条件）。"""
    st = load_state(strict=True)
    if not any(_can_expire_task(t, now) for t in st["tasks"]):
        return []
    ts = round(now)
    expired: list[dict[str, Any]] = []

    def _mutate(d: dict[str, Any]) -> None:
        for task in d["tasks"]:
            if _can_expire_task(task, now):
                task["status"] = "expired"
                task["done_at"] = ts
                task["updated_at"] = ts
                task["last_note"] = "守候到期，自动结束"
                task["rev"] = int(task.get("rev") or 0) + 1
                expired.append(copy.deepcopy(task))
        ensure_waiting_next_check(d, now)

    edit_state(_mutate)
    return expired


def recover_orphaned_tasks(
    now: float, *, active_op: dict[str, Any] | None = None, live_grab_thread: bool = False,
) -> list[dict[str, Any]]:
    """同节点进程崩溃/重启后恢复无人执行的在途抢卡任务（仅在主节点且确认无对应活跃 grab 线程时执行）：
    - running 且未发提交（submit_sent 为假或已明确 refused）：安全退回 paused，绝不盲目自动重提；
    - submitting / handoff / retiring（或 submit_sent=True 且未 refused）：冻结为 needs_reconcile，等待人工只读核对。"""
    if live_grab_thread:
        return []
    op_active_grab = isinstance(active_op, dict) and bool(active_op.get("active")) and active_op.get("kind") == "grab"
    active_task_id = str(active_op.get("task_id") or "").strip() if op_active_grab and isinstance(active_op, dict) else ""
    if op_active_grab and not active_task_id:
        return []

    st = load_state(strict=True)
    orphan_ids = [
        str(t.get("id") or "")
        for t in st["tasks"]
        if t.get("status") in ACTIVE_EXEC_STATUSES and str(t.get("id") or "") != active_task_id
    ]
    if not orphan_ids:
        return []

    ts = round(now)
    recovered: list[dict[str, Any]] = []

    def _mutate(d: dict[str, Any]) -> None:
        for task in d["tasks"]:
            tid = str(task.get("id") or "")
            status = task.get("status")
            if tid == active_task_id or status not in ACTIVE_EXEC_STATUSES:
                continue
            att = task.get("attempt") if isinstance(task.get("attempt"), dict) else None
            sent = bool(att and att.get("submit_sent") and not att.get("refused"))
            if status == "running" and not sent:
                task["status"] = "paused"
                task.pop("pause_requested", None)
                reset_unsubmitted_match(task)
                task["last_note"] = i18n.notice("grab_orphan_before")
            else:
                task["status"] = "needs_reconcile"
                task.pop("pause_requested", None)
                task["last_note"] = i18n.notice("grab_orphan_after")
                if isinstance(att, dict):
                    att["stage"] = "needs_reconcile"
            task["rev"] = int(task.get("rev") or 0) + 1
            task["updated_at"] = ts
            recovered.append(copy.deepcopy(task))

    edit_state(_mutate)
    return recovered


def sorted_waiting(st: dict[str, Any]) -> list[dict[str, Any]]:
    """按 SCM 选单顺序返回全部 waiting 任务。"""
    items = [t for t in st.get("tasks") or [] if t.get("status") == "waiting"]
    items.sort(key=task_sort_key)
    return items


# ---------- 执行阶段持久化原子更新函数 ----------

def update_task(task_id: str, updater: Callable[[dict[str, Any]], Any], *, now: float | None = None) -> Any:
    """安全更新单条任务字段并递增任务 rev。"""
    ts = round(board_now() if now is None else now)

    def _mutate(st: dict[str, Any]) -> Any:
        task = _find_task(st, task_id)
        out = updater(task)
        task["rev"] = int(task.get("rev") or 0) + 1
        task["updated_at"] = ts
        return out

    return edit_state(_mutate)


def record_reconcile(task: dict, now: float, note: str, *, auto: bool, status: str | None = None,
                     retry_after: int = 0) -> None:
    """人工、自动核对共享证据。请求期间被关闭或换代的任务不能被旧结果重新打开。"""
    def save(st: dict) -> None:
        x = _find_task(st, task["id"])
        a = x.get("attempt") or {}
        if x["status"] != task["status"] or a.get("id") != task["attempt"].get("id"):
            return
        a.update(task["attempt"], reconcile_at=round(now))
        if retry_after:
            st["reconcile_after"] = max(st.get("reconcile_after") or 0, now + retry_after)
            a["check_after"] = max(a.get("check_after") or 0, now + retry_after)
        x.update(attempt=a, rev=x.get("rev", 0) + 1, updated_at=round(now), last_note="只读核对：" + note)
        if auto:
            x["last_err"] = None if status == "done" else note
            if status:
                x.update(status=status)
                a["stage"] = status
                if status in TERMINAL_STATUSES:
                    x["done_at"] = round(now)
    edit_state(save)


def resolve_local(task: dict, action: str, account: str | None, now: float) -> str:
    """显式关闭或重置，锁内复核版本和本轮无新作业证据。"""
    def resolve(st: dict) -> str:
        x = _find_task(st, task["id"], task.get("rev"))
        if x["status"] not in ("cleanup_failed", "needs_reconcile"):
            raise GrabError("抢卡状态已变化，请刷新")
        if action == "reset_waiting":
            if x["status"] != "needs_reconcile" or not (x.get("attempt") or {}).get("reconcile_no_new_job"):
                raise GrabError("必须先执行只读核对并确认平台无新作业创建，才允许重置回守候")
            note = "核对确认无新作业，重置回守候"
            x.update(status="waiting", err_count=0, last_err=None, last_reason=None, attempt=None)
            reset_unsubmitted_match(x)
        else:
            note = "确认手工善后并关闭"
            x.update(status="done" if x["status"] == "cleanup_failed" else "cancelled", done_at=round(now))
        x.update(rev=x.get("rev", 0) + 1, updated_at=round(now), last_note=f"已由 {account or '管理员'}{note}")
        return note
    return edit_state(resolve)


def mark_running(
    task_id: str,
    *,
    now: float,
    target_pool: str | None = None,
    target_spec: str | None = None,
    matched_tier: int | None = None,
    expected_rev: int | None = None,
) -> dict[str, Any]:
    """原子将 waiting 任务切入 running 并记录本次命中的目标档位（锁内实时复核状态、版本与截止时间）。"""
    ts = round(now)
    expired_msg: str | None = None

    def _mutate(st: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal expired_msg
        task = _find_task(st, task_id, expected_rev)
        if task.get("status") != "waiting":
            raise GrabError(f"任务 {task_id} 当前状态为 {task.get('status')}，不再处于 waiting", code=409)
        if is_expired(task, now):
            task["status"] = "expired"
            task["done_at"] = ts
            task["updated_at"] = ts
            task["last_note"] = "守候到期，自动结束"
            reset_unsubmitted_match(task)
            task["rev"] = int(task.get("rev") or 0) + 1
            expired_msg = f"任务 {task_id} 守候已到期，已自动结束"
            return None
        targets = task_targets(task)
        eff_pool = str(target_pool or (targets[0]["pool"] if targets else task.get("target_pool") or "")).strip()
        if matched_tier is not None:
            tier = int(matched_tier)
        else:
            tier = next((i for i, item in enumerate(targets, 1) if item["pool"] == eff_pool), 1)
        tier_default_spec = targets[tier - 1]["spec"] if 1 <= tier <= len(targets) else ""
        eff_spec = str(target_spec if target_spec not in (None, "") else tier_default_spec).strip()
        task["status"] = "running"
        task.pop("source_retry_at", None)
        task["matched_target"] = {"pool": eff_pool, "spec": eff_spec, "tier": tier}
        task["target_pool"] = eff_pool
        task["target_spec"] = eff_spec or None
        tier_tag = f"第 {tier} 档 {eff_pool}" if len(targets) > 1 else eff_pool
        task["last_note"] = f"命中目标池空位（{tier_tag}），开始提交前校验"
        task["attempt"] = {
            "id": f"a_{secrets.token_hex(8)}",
            "started_at": ts,
            "tier": tier,
            "target_pool": eff_pool,
            "target_spec": eff_spec or None,
            "submit_sent": False,
            "refused": False,
            "new_job_id": None,
            "new_sid": None,
            "new_ip": None,
            "new_port": None,
            "new_created": None,
            "new_registered": False,
            "new_mine": False,
            "service_ready": False,
            "old_stop_sent": False,
            "old_stopped": False,
            "old_retired": False,
            "stage": "preflight",
        }
        task["rev"] = int(task.get("rev") or 0) + 1
        task["updated_at"] = ts
        return copy.deepcopy(task)

    out = edit_state(_mutate)
    if expired_msg is not None or out is None:
        raise GrabExpiredError(expired_msg or f"任务 {task_id} 守候已到期")
    return out


def mark_submitting(task_id: str, *, now: float, expected_attempt_id: str | None = None,
                    plan: dict | None = None, before_ids: list[str] | None = None,
                    clock_offset_s: float | None = None) -> tuple[str, dict[str, Any]]:
    """发 cli.submit() 前在单次 grab.json 锁内原子校验暂停请求、截止时间与状态并持久化提交意图：
    - 若已收到 pause_requested：拒绝进入 submitting，原子落盘 paused 并复原未提交命中，返回 ('paused', task)；
    - 若任务已不在 running 或 attempt.id 不匹配：拒绝提交并返回 ('aborted', task)；
    - 若已过守候截止时间 expires_at：原子落盘 expired 并复原未提交命中，返回 ('expired', task)；
    - 否则原子落盘 status='submitting'、锁定 matched_target 与 attempt.submit_sent=True 并返回 ('submitting', task)。"""
    ts = round(now)

    def _mutate(st: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        task = _find_task(st, task_id)
        att = task.get("attempt") if isinstance(task.get("attempt"), dict) else None
        if expected_attempt_id and (not att or att.get("id") != expected_attempt_id):
            return "aborted", copy.deepcopy(task)
        if task.pop("pause_requested", False):
            if task.get("status") == "running":
                task["status"] = "paused"
            reset_unsubmitted_match(task)
            task["last_note"] = "提交前收到暂停请求，已安全暂停，未向平台提交"
            task["rev"] = int(task.get("rev") or 0) + 1
            task["updated_at"] = ts
            return "paused", copy.deepcopy(task)
        if task.get("status") != "running":
            return "aborted", copy.deepcopy(task)
        if is_expired(task, now):
            task["status"] = "expired"
            task["done_at"] = ts
            reset_unsubmitted_match(task)
            task["last_note"] = "提交前守候已到期，已自动结束，未向平台提交"
            task["rev"] = int(task.get("rev") or 0) + 1
            task["updated_at"] = ts
            return "expired", copy.deepcopy(task)
        task["status"] = "submitting"
        task["last_note"] = "已持久化提交意图，正在向平台提交新作业"
        att_d = task.setdefault("attempt", {})
        if isinstance(att_d, dict):
            if plan is not None:
                mt = {"pool": plan["pool"], "spec": plan["spec"], "tier": plan["tier"]}
                task.update(matched_target=mt, target_pool=mt["pool"], target_spec=mt["spec"])
                att_d.update(tier=mt["tier"], target_pool=mt["pool"], target_pool_id=plan["pool_id"],
                             target_spec=mt["spec"], job_name=plan["job"], port=plan["port"],
                             gpus=plan["gpus"], before_ids=before_ids)
            att_d.update(submit_sent=True, submit_at=ts, stage="submitting")
            if clock_offset_s is not None:
                att_d["clock_offset_s"] = clock_offset_s
            if not task.get("matched_target"):
                act = task_active_target(task)
                mt = {"pool": act["pool"], "spec": str(att_d.get("target_spec") or act["spec"] or ""), "tier": int(att_d.get("tier") or act["tier"])}
                task["matched_target"] = mt
                task["target_pool"] = mt["pool"]
                task["target_spec"] = mt["spec"] or None
        task["rev"] = int(task.get("rev") or 0) + 1
        task["updated_at"] = ts
        return "submitting", copy.deepcopy(task)

    return edit_state(_mutate)


def apply_task_error_streak(
    task: dict[str, Any],
    err: str,
    now: float,
    *,
    count_error: bool = True,
    max_streak: int = MAX_ERR_STREAK,
    backoff_s: Sequence[int] = RETRY_BACKOFF_S,
    last_reason: str | None = None,
    on_reset: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[bool, int]:
    """统一连续错累计与 MAX_ERR_STREAK 熔断 tripped 转换（唯一实现，fleetgrab 与 colabpool 共用）。"""
    ts = round(now)
    was_tripped = str(task.get("status") or "") == "tripped"
    cnt = advance_error_streak(task, count_error)
    task["last_err"] = err
    if last_reason is not None:
        task["last_reason"] = last_reason
    if on_reset is not None:
        on_reset(task)
    task["updated_at"] = ts
    task["rev"] = int(task.get("rev") or 0) + 1
    if task.pop("pause_requested", False):
        task["status"] = "paused"
        task["last_note"] = f"已按请求暂停（上次错误：{err}）"
        return False, cnt
    if cnt >= max_streak:
        task["status"] = "tripped"
        task["next_retry_at"] = None
        task["last_note"] = f"连续 {cnt} 次非满卡错误，已自动暂停：{err}"
        return (not was_tripped), cnt
    delay = backoff_s[min(max(cnt - 1, 0), len(backoff_s) - 1)] if backoff_s else 120
    task["status"] = "waiting"
    task["next_retry_at"] = ts + int(delay)
    task["last_note"] = f"提交前遇错（第 {cnt}/{max_streak} 次），稍后自动重试：{err}"
    return False, cnt


def record_task_error(
    task_id: str,
    err: str,
    *,
    now: float,
    count_error: bool = True,
    last_reason: str | None = None,
    expected_statuses: Container[str] = ("waiting", "running"),
    expected_rev: int | None = None,
    expected_attempt_id: str | None = None,
) -> tuple[bool, int, dict[str, Any]]:
    """记录提交前非满卡错误：锁内严格校验预期状态/rev/attempt_id，绝不把已取消/暂停/终结/已提交任务复活。
    累计达到 MAX_ERR_STREAK（3）次自动转 tripped 并告警，否则进入短退避回到 waiting。
    返回 (newly_tripped, err_count, task_copy)。"""
    def _mutate(st: dict[str, Any]) -> tuple[bool, int, dict[str, Any]]:
        task = _find_task(st, task_id)
        cur_status = str(task.get("status") or "")
        att = task.get("attempt") if isinstance(task.get("attempt"), dict) else None
        if cur_status not in expected_statuses:
            return False, int(task.get("err_count") or 0), copy.deepcopy(task)
        if expected_rev is not None and int(task.get("rev") or 0) != int(expected_rev):
            return False, int(task.get("err_count") or 0), copy.deepcopy(task)
        if expected_attempt_id is not None and (not att or att.get("id") != expected_attempt_id):
            return False, int(task.get("err_count") or 0), copy.deepcopy(task)
        if att and att.get("submit_sent") and not att.get("refused"):
            return False, int(task.get("err_count") or 0), copy.deepcopy(task)
        tripped, cnt = apply_task_error_streak(
            task, err, now,
            count_error=count_error, last_reason=last_reason,
        )
        reset_unsubmitted_match(task)
        return tripped, cnt, copy.deepcopy(task)

    return edit_state(_mutate)


def _verify_upgrade_new_server(
    cfg: dict,
    parent: dict[str, Any],
    mt: dict[str, Any],
    *,
    slots_by_id: dict[str, dict[str, Any]],
    boots: dict[str, Any],
    new_srv: dict[str, Any] | None,
    from_status: str | None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """续挂前严格核验新机就绪状态与身份一致性（防未就绪/已停/身份不符的新机被续挂）。
    返回 (srv_obj, new_sid, reject_reason)。"""
    att = parent.get("attempt") if isinstance(parent.get("attempt"), dict) else {}
    if from_status == "needs_reconcile":
        return None, None, "该任务源自待核对善后，未确认新机就绪，未自动续挂更优档，请人工核对"
    if not att.get("new_registered") or not att.get("service_ready"):
        return None, None, "新机尚未确认登记与服务就绪，未自动续挂更优档，请人工核对"
    rec_new_st = att.get("reconcile_new_state")
    if rec_new_st and rec_new_st != "active":
        return None, None, f"核对显示新作业状态为 {rec_new_st}，未自动续挂更优档，请人工核对"
    new_sid = str((new_srv or {}).get("id") or att.get("new_sid") or "").strip()
    srv_obj = slots_by_id.get(new_sid) if new_sid else None
    if srv_obj is None and isinstance(new_srv, dict) and new_srv.get("id"):
        srv_obj = new_srv
    if not new_sid or srv_obj is None:
        return None, None, "未找到有效新机登记，未自动续挂更优档"
    want_holder = str(parent.get("holder") or "")
    if want_holder and str(srv_obj.get("holder") or "") != want_holder:
        return None, None, f"新机 {new_sid} 持有人与任务不一致，未自动续挂更优档，请人工核对"
    if str(srv_obj.get("pool") or "") != str(mt["pool"]):
        return None, None, f"新机 {new_sid} 所在池与命中档位 {mt['pool']} 不一致，未自动续挂更优档"
    att_port = att.get("new_port")
    if att_port not in (None, "", 0) and srv_obj.get("port") not in (None, "", 0):
        if int(srv_obj["port"]) != int(att_port):
            return None, None, f"新机 {new_sid} 端口与新作业记录不一致，未自动续挂更优档"
    brec = boots.get(new_sid) if isinstance(boots, dict) else None
    att_jid = str(att.get("new_job_id") or "").strip()
    boot_jid = str((brec or {}).get("job_id") or "").strip() if isinstance(brec, dict) else ""
    if att_jid and boot_jid and att_jid != boot_jid:
        return None, None, f"新机 {new_sid} 作业记录已变化（{att_jid} ≠ {boot_jid}），未自动续挂更优档"
    ok_src, src_why = check_source_eligible(cfg, srv_obj)
    if not ok_src:
        return None, None, f"新机 {new_sid} 不符合跨池迁移条件（{src_why}），未继续等更优档"
    return srv_obj, new_sid, None


def _append_upgrade_child(
    st: dict[str, Any],
    parent: dict[str, Any],
    cfg: dict,
    *,
    cur_now: float,
    ts: int,
    slots_by_id: dict[str, dict[str, Any]],
    boots: dict[str, Any],
    new_srv: dict[str, Any] | None,
    from_status: str | None,
    rng: random.Random | None,
    spawned_log: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str | None]:
    """在已持有 grab.json 文件锁的事务内按安全红线追加阶梯升级子任务（所有自动续挂强制 force_ack=False）。"""
    if parent.get("status") != "done" or parent.get("followup_task_id") or not parent.get("continue_upgrade"):
        return None, None
    targets = task_targets(parent)
    mt = parent.get("matched_target")
    if not isinstance(mt, dict) or not mt.get("pool"):
        return None, None
    matched_tier = int(mt.get("tier") or 1)
    matched_idx = matched_tier - 1
    if matched_idx <= 0 or matched_idx >= len(targets):
        return None, None
    better_raw = targets[:matched_idx]
    if not better_raw:
        return None, None
    exp = parent.get("expires_at")
    if exp is not None and cur_now >= float(exp):
        note = i18n.notice("grab_wait_end")
        if note not in str(parent.get("last_note") or ""):
            parent["last_note"] = f"{parent.get('last_note') or '抢卡成功'}；{note}"
        return None, note
    srv_obj, new_sid, reject_why = _verify_upgrade_new_server(
        cfg, parent, mt, slots_by_id=slots_by_id, boots=boots, new_srv=new_srv, from_status=from_status,
    )
    if srv_obj is None or not new_sid:
        if reject_why:
            parent["last_note"] = f"{parent.get('last_note') or '抢卡成功'}；{reject_why}"
        return None, reject_why
    dup = next((x for x in st["tasks"] if x.get("status") not in TERMINAL_STATUSES and x.get("sid") == new_sid), None)
    if dup is not None:
        note = i18n.notice("grab_existing", host=new_sid, id=dup["id"])
        parent["last_note"] = f"{parent.get('last_note') or '抢卡成功'}；{note}"
        return None, note
    cur_pool = str(srv_obj.get("pool") or mt["pool"])
    better = [x for x in better_raw if x["pool"] != cur_pool]
    if not better:
        return None, None

    att = parent.get("attempt") if isinstance(parent.get("attempt"), dict) else {}
    brec = boots.get(new_sid) if isinstance(boots, dict) else None
    new_jid = P.job_id({"id": att.get("new_job_id") or (brec.get("job_id") if isinstance(brec, dict) else None)})
    cid = f"g_{secrets.token_hex(4)}"
    better_route = " → ".join(x["pool"] for x in better)
    # 强停授权仅限原任务，所有自动续挂子任务统一关闭强停授权（#1108 红队 P0）
    child: dict[str, Any] = {
        "id": cid,
        "rev": 1,
        "request_id": None,
        "mode": "migrate",
        "priority": _task_priority(parent),
        "status": "waiting",
        **source_identity(dict(srv_obj, id=new_sid, pool=cur_pool, holder=srv_obj.get("holder") or parent["holder"],
                               port=srv_obj.get("port") or att.get("new_port"))),
        "source_job_id": new_jid,
        "targets": copy.deepcopy(better),
        "matched_target": None,
        "target_pool": better[0]["pool"],
        "target_spec": better[0]["spec"] or None,
        "gpus": int(parent.get("gpus") or 1),
        "force_ack": False,
        "force_ack_by": None,
        "force_ack_at": None,
        "continue_upgrade": bool(parent.get("continue_upgrade")),
        "parent_task_id": parent["id"],
        "followup_task_id": None,
        "created_at": ts,
        "created_by": parent.get("created_by"),
        "updated_at": ts,
        "expires_at": exp,
        "err_count": 0,
        "next_retry_at": None,
        "last_reason": None,
        "last_note": f"由任务 {parent['id']}（命中 #{matched_tier} · {cur_pool}）自动续挂，继续守候更优档位（默认不强停在跑实验）",
        "last_err": None,
        "warned": {},
        "attempt": None,
    }
    if parent.get("recovery"):
        child["recovery"] = dict(parent["recovery"])
    st["tasks"].append(child)
    parent["followup_task_id"] = cid
    up_note = i18n.notice("grab_upgrade", tier=matched_tier, pool=cur_pool, route=better_route, id=cid)
    parent["last_note"] = f"{parent.get('last_note') or '抢卡成功'}；{up_note}"
    ensure_waiting_next_check(st, cur_now, rng=rng)
    spawned_log.append({
        "kind": "grab", "host": new_sid, "who": parent.get("created_by") or child["holder"],
        "msg": f"阶梯升级自动续挂任务 {cid}（父任务 {parent['id']}）：{new_sid}（{cur_pool} → {better_route}），{child['gpus']} 卡（默认不强停实验）",
    })
    return copy.deepcopy(child), up_note


def complete_task_and_maybe_upgrade(
    cfg: dict,
    task_id: str,
    *,
    now: float | None = None,
    done_note: str,
    attempt_patch: dict[str, Any] | None = None,
    clear_err: bool = False,
    new_srv: dict[str, Any] | None = None,
    allow_upgrade: bool = True,
    rng: random.Random | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
    """在单次 grab.json 锁事务内原子将父任务置 done 并按需生成阶梯升级续挂子任务（杜绝两步间崩溃丢续挂，唯一实现）。"""
    cur_now = board_now() if now is None else float(now)
    ts = round(cur_now)
    boots = load_json(F.state_file("boot.json"), {})
    slots_by_id = {x["id"]: x for x in FB.slots(cfg)}
    spawned_log: list[dict[str, Any]] = []

    def _mutate(st: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
        parent = _find_task(st, task_id)
        prev_status = str(parent.get("status") or "")
        parent["status"] = "done"
        parent["done_at"] = ts
        parent["last_reason"] = None
        parent["last_note"] = done_note
        if clear_err:
            parent["err_count"] = 0
            parent["last_err"] = None
        att = parent.get("attempt")
        if isinstance(att, dict):
            att["stage"] = "done"
            if attempt_patch:
                att.update(attempt_patch)
        child: dict[str, Any] | None = None
        up_note: str | None = None
        if allow_upgrade:
            child, up_note = _append_upgrade_child(
                st, parent, cfg, cur_now=cur_now, ts=ts, slots_by_id=slots_by_id,
                boots=boots, new_srv=new_srv, from_status=prev_status, rng=rng, spawned_log=spawned_log,
            )
        parent["rev"] = int(parent.get("rev") or 0) + 1
        parent["updated_at"] = ts
        return copy.deepcopy(parent), child, up_note

    parent_out, child_out, note_out = edit_state(_mutate)
    if spawned_log:
        log_events(spawned_log, cur_now)
    if child_out is not None:
        notify_grab_wake()
    return parent_out, child_out, note_out


def spawn_upgrade_followup(
    cfg: dict,
    parent_task_id: str,
    *,
    now: float | None = None,
    new_srv: dict[str, Any] | None = None,
    rng: random.Random | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """对已处于 done 的任务幂等补建阶梯升级续挂子任务（与 complete_task_and_maybe_upgrade 共用唯一核心逻辑）。"""
    cur_now = board_now() if now is None else float(now)
    ts = round(cur_now)
    boots = load_json(F.state_file("boot.json"), {})
    slots_by_id = {x["id"]: x for x in FB.slots(cfg)}
    spawned_log: list[dict[str, Any]] = []

    def _mutate(st: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        parent = _find_task(st, parent_task_id)
        before_note = parent.get("last_note")
        before_fid = parent.get("followup_task_id")
        child, note = _append_upgrade_child(
            st, parent, cfg, cur_now=cur_now, ts=ts, slots_by_id=slots_by_id,
            boots=boots, new_srv=new_srv, from_status=None, rng=rng, spawned_log=spawned_log,
        )
        if parent.get("last_note") != before_note or parent.get("followup_task_id") != before_fid:
            parent["rev"] = int(parent.get("rev") or 0) + 1
            parent["updated_at"] = ts
        return child, note

    child, note = edit_state(_mutate)
    if spawned_log:
        log_events(spawned_log, cur_now)
    return child, note


def mark_warned(task_id: str, key: str, now: float) -> bool:
    """按去重键标记某类提醒已发送；首次返回 True，已发过返回 False。"""
    ts = round(now)

    def _mutate(st: dict[str, Any]) -> bool:
        task = _find_task(st, task_id)
        warned = task.setdefault("warned", {})
        if key in warned:
            return False
        warned[key] = ts
        return True

    return bool(edit_state(_mutate))


def clear_warned(task_id: str, key: str) -> None:
    def _mutate(st: dict[str, Any]) -> None:
        task = _find_task(st, task_id)
        if isinstance(task.get("warned"), dict):
            task["warned"].pop(key, None)

    edit_state(_mutate)


# ---------- 视图与动作权限投影 ----------

def task_actions(task: dict[str, Any]) -> list[str]:
    status = task.get("status")
    if status == "waiting":
        return ["edit", "pause", "cancel", "priority"]
    if status in ("paused", "tripped"):
        return ["edit", "resume", "cancel"]
    if status == "running":
        return ["pause"]
    if status in ("needs_reconcile", "cleanup_failed"):
        return ["reconcile", "resolve"]
    return []


def resolve_options(task: dict[str, Any]) -> list[dict[str, str]]:
    """根据当前异常任务证据生成允许的人工善后动作清单（前端直接呈现，不自行推断）。"""
    status = task.get("status")
    att = task.get("attempt") if isinstance(task.get("attempt"), dict) else {}
    opts: list[dict[str, str]] = []
    if status == "cleanup_failed":
        if not att.get("old_stopped"):
            opts.append({"action": "retry_stop_old", "label": "复核后重试停止旧机"})
        elif not att.get("old_retired"):
            opts.append({"action": "retire_old", "label": "清理旧机登记"})
        opts.append({"action": "mark_cleaned", "label": "确认已手工善后并关闭"})
    elif status == "needs_reconcile":
        if att.get("reconcile_no_new_job"):
            opts.append({"action": "reset_waiting", "label": "已确认无新作业，重置回守候"})
        opts.append({"action": "mark_cleaned", "label": "确认已手工处理并关闭"})
    return opts


def summary() -> dict[str, Any]:
    """返回附带在 fleetops.view() 中的超轻抢卡摘要（零平台请求，空闲时 < 100 字节）。"""
    try:
        st = load_state(strict=True)
    except GrabCorruptError as exc:
        return {
            "counts": {"waiting": 0, "running": 0, "paused": 0, "attention": 0},
            "by_sid": {},
            "corrupt": str(exc),
        }
    active = [x for x in st["tasks"] if x.get("status") not in TERMINAL_STATUSES]
    active.sort(key=task_sort_key)
    counts = {
        "waiting": sum(1 for x in active if x.get("status") == "waiting"),
        "running": sum(1 for x in active if x.get("status") in ACTIVE_EXEC_STATUSES),
        "paused": sum(1 for x in active if x.get("status") == "paused"),
        "attention": sum(1 for x in active if x.get("status") in ATTENTION_STATUSES),
    }
    by_sid: dict[str, dict[str, Any]] = {}
    for x in active:
        sid = x.get("sid")
        att = x.get("attempt")
        new_sid = att.get("new_sid") if isinstance(att, dict) else None
        entry = {
            "id": x.get("id"),
            "status": x.get("status"),
            "target_pool": x.get("target_pool"),
            "targets": task_targets(x),
            "matched_target": copy.deepcopy(x.get("matched_target")),
            "parent_task_id": x.get("parent_task_id"),
            "continue_upgrade": bool(x.get("continue_upgrade")),
            "mode": x.get("mode"),
            "new_sid": str(new_sid) if new_sid else None,
        }
        if sid and str(sid) not in by_sid:
            by_sid[str(sid)] = entry
        if new_sid and (x.get("status") in ACTIVE_EXEC_STATUSES or x.get("status") in ("needs_reconcile", "cleanup_failed")):
            if str(new_sid) not in by_sid:
                by_sid[str(new_sid)] = dict(entry)
    return {"counts": counts, "by_sid": by_sid}


def view(cfg: dict | None = None, *, t: float | None = None) -> dict[str, Any]:
    """返回 GET /fleet/grab.json 的只读完整视图（零平台请求）。"""
    now = board_now() if t is None else t
    corrupt_error: str | None = None
    try:
        st = load_state(strict=True)
    except GrabCorruptError as exc:
        corrupt_error = str(exc)
        st = _blank_state()
    if cfg is None:
        try:
            cfg = F.conf()
        except C.ConfigError:
            cfg = None
    tasks_raw = list(st["tasks"])
    active = [x for x in tasks_raw if x.get("status") not in TERMINAL_STATUSES]
    active.sort(key=task_sort_key)
    history = [x for x in tasks_raw if x.get("status") in TERMINAL_STATUSES]
    history.sort(key=lambda x: x.get("done_at") or x.get("updated_at") or x.get("created_at") or 0, reverse=True)

    def _proj(task: dict[str, Any]) -> dict[str, Any]:
        return {
            **copy.deepcopy(task),
            "actions": task_actions(task),
            "resolve_options": resolve_options(task),
        }

    counts = {
        "waiting": sum(1 for x in active if x.get("status") == "waiting"),
        "running": sum(1 for x in active if x.get("status") in ACTIVE_EXEC_STATUSES),
        "paused": sum(1 for x in active if x.get("status") == "paused"),
        "attention": sum(1 for x in active if x.get("status") in ATTENTION_STATUSES),
    }
    nxt = st.get("next_check_at")
    countdown = max(0, round(float(nxt) - now)) if isinstance(nxt, (int, float)) and counts["waiting"] > 0 else None

    info = FB.pools_info()
    pools_summary: dict[str, dict[str, Any]] = {}
    for pname in FB.all_known_pools(cfg, info=info):
        prec = (info.get("pools") or {}).get(pname) or {}
        specs = prec.get("specs") or []
        avail_gpus, exhausted = FB.pool_avail_gpus(specs, info.get("t"))
        pools_summary[pname] = {
            "id": FB.pool_id_of(pname, info=info),
            "private": FB.is_private(cfg, pname) if cfg else False,
            "avail_gpus": avail_gpus,
            "exhausted": exhausted,
            "specs": specs,
            "has_template": FB.ref(pname)[1] is not None,
        }

    return {
        "schema": st["schema"],
        "rev": st["rev"],
        "settings_rev": int(st.get("settings_rev") or 0),
        "server_time": round(now),
        "settings": st["settings"],
        "lease_owner": st.get("lease_owner"),
        "next_check_at": nxt,
        "countdown_s": countdown,
        "last_check": st.get("last_check"),
        "error_streak": st.get("error_streak", 0),
        "summary": counts,
        "tasks": [_proj(x) for x in active],
        "history": [_proj(x) for x in history[:20]],
        "pools": pools_summary,
        **({"corrupt_error": corrupt_error} if corrupt_error else {}),
    }
