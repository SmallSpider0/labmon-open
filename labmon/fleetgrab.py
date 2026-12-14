"""目标池自动抢卡任务存储、状态机、准入校验与冲突判定（唯一实现，#1098）。

本模块不导入 fleetops，避免循环依赖；平台查询与执行由 fleetops 调用本模块状态转换函数完成。
状态持久化在 overview/fleet/grab.json，严格校验 JSON 完整性：文件损坏时绝不静默清空为新队列。
"""
from __future__ import annotations

import copy
import random
import secrets
from collections.abc import Container
from typing import Any, Callable

from . import caps as CAP
from . import config as C
from . import fleet as F
from . import fleetboot as FB
from . import lease as LS
from . import platform as P
from .records import log_events
from .state import load_json, load_json_strict
from .util import now as board_now

STATE_FILE = "grab.json"
SCHEMA_VERSION = 1

DEFAULT_SETTINGS: dict[str, int | None] = {
    "min_min": 1,
    "max_min": 5,
    "default_wait_h": 48,
}
MIN_INTERVAL_MIN = 1
MAX_INTERVAL_MIN = 60
MIN_WAIT_H = 1
MAX_WAIT_H = 720
MAX_ERR_STREAK = 3
RETRY_BACKOFF_S = (120, 300)
POOL_COOL_S = 180
MAX_HISTORY = 100

TERMINAL_STATUSES = frozenset({"done", "cancelled", "expired"})
ACTIVE_EXEC_STATUSES = frozenset({"running", "submitting", "handoff", "retiring"})
ATTENTION_STATUSES = frozenset({"needs_reconcile", "cleanup_failed", "tripped"})
NO_CANCEL_STATUSES = frozenset({"submitting", "handoff", "retiring", "needs_reconcile", "cleanup_failed"})
RESERVED_STATUSES = frozenset({"running", "submitting", "handoff", "retiring", "needs_reconcile", "cleanup_failed"})


class GrabError(P.PlatformError):
    """抢卡参数校验或业务拒绝异常（HTTP 400 / 409）。"""

    def __init__(self, msg: str, *, code: int = 409) -> None:
        super().__init__(msg)
        self.code = code


class GrabCorruptError(GrabError):
    """grab.json 损坏：停止自动动作并提示人工排查，绝不静默覆写。"""

    def __init__(self, msg: str) -> None:
        super().__init__(msg, code=409)


def _blank_state() -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "rev": 0,
        "settings": dict(DEFAULT_SETTINGS),
        "lease_owner": None,
        "next_check_at": None,
        "last_check": None,
        "pool_cool": {},
        "error_streak": 0,
        "tasks": [],
    }


def _normalize_state(raw: dict[str, Any] | None) -> dict[str, Any]:
    st = _blank_state()
    if not isinstance(raw, dict) or not raw:
        return st
    st["schema"] = int(raw.get("schema") or SCHEMA_VERSION)
    st["rev"] = int(raw.get("rev") or 0)
    raw_set = raw.get("settings")
    if isinstance(raw_set, dict):
        st["settings"] = {
            "min_min": int(raw_set.get("min_min") or DEFAULT_SETTINGS["min_min"]),
            "max_min": int(raw_set.get("max_min") or DEFAULT_SETTINGS["max_min"]),
            "default_wait_h": raw_set.get("default_wait_h", DEFAULT_SETTINGS["default_wait_h"]),
        }
    st["lease_owner"] = raw.get("lease_owner")
    st["next_check_at"] = raw.get("next_check_at")
    st["last_check"] = raw.get("last_check") if isinstance(raw.get("last_check"), dict) else None
    st["pool_cool"] = dict(raw.get("pool_cool") or {}) if isinstance(raw.get("pool_cool"), dict) else {}
    st["error_streak"] = int(raw.get("error_streak") or 0)
    tasks = raw.get("tasks")
    st["tasks"] = [t for t in tasks if isinstance(t, dict)] if isinstance(tasks, list) else []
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


def validate_settings(raw: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, int | None]:
    """校验巡检随机区间与默认守候时长（1 <= min_min <= max_min <= 60；default_wait_h 为 0/None 或 1..720）。"""
    cur = dict(DEFAULT_SETTINGS if current is None else current)
    min_min = _parse_int_strict(raw["min_min"], "最短巡检间隔（分钟）", MIN_INTERVAL_MIN, MAX_INTERVAL_MIN) if "min_min" in raw else int(cur["min_min"])
    max_min = _parse_int_strict(raw["max_min"], "最长巡检间隔（分钟）", MIN_INTERVAL_MIN, MAX_INTERVAL_MIN) if "max_min" in raw else int(cur["max_min"])
    if min_min > max_min:
        raise GrabError(f"最短巡检间隔（{min_min} 分钟）不能大于最长巡检间隔（{max_min} 分钟）", code=400)
    if "default_wait_h" in raw:
        dw = raw["default_wait_h"]
        if dw is None or dw == "" or (not isinstance(dw, bool) and str(dw).strip() == "0"):
            default_wait_h: int | None = None
        else:
            default_wait_h = _parse_int_strict(dw, "默认守候时长（小时）", MIN_WAIT_H, MAX_WAIT_H)
    else:
        default_wait_h = cur.get("default_wait_h")
    return {"min_min": min_min, "max_min": max_min, "default_wait_h": default_wait_h}


def next_random_check_at(now: float, settings: dict[str, Any], *, rng: random.Random | None = None) -> int:
    """按 [min_min, max_min] 分钟区间抽取下次全局随机巡检时刻（绝对时间戳）。"""
    lo = max(MIN_INTERVAL_MIN, int(settings.get("min_min") or DEFAULT_SETTINGS["min_min"])) * 60
    hi = max(lo, int(settings.get("max_min") or DEFAULT_SETTINGS["max_min"]) * 60)
    gen = rng if rng is not None else random
    return round(now + (lo if lo == hi else gen.uniform(lo, hi)))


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
    return _parse_int_strict(raw_val, "优先级", 0, 9999)


def _task_priority(task: dict[str, Any]) -> int:
    """读取任务优先级数值，严格保留 0（最高优先级），不以 falsy 逻辑吞掉 0。"""
    raw = task.get("priority")
    return 50 if raw is None else int(raw)


def _task_sort_key(task: dict[str, Any]) -> tuple[int, float, str]:
    """抢卡任务统一稳定排序键：(priority, created_at, id)。"""
    return (_task_priority(task), float(task.get("created_at") or 0), str(task.get("id") or ""))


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
    return {
        "mode": spec["mode"],
        "sid": spec["sid"],
        "holder": spec["holder"],
        "target_pool": spec["target_pool"],
        "target_spec": spec["target_spec"],
        "gpus": spec["gpus"],
        "force_ack": bool(spec["force_ack"]),
    }


def validate_task_spec(cfg: dict, body: dict[str, Any], *, state: dict[str, Any] | None = None,
                       account: str | None = None, check_duplicate: bool = True) -> dict[str, Any]:
    """统一校验抢卡创建/预览请求（满卡时允许挂起，严守准入红线）。"""
    mode = _normalize_mode(body.get("mode"))
    target_pool = str(body.get("target_pool") or "").strip()
    if not target_pool:
        raise GrabError("请指定目标资源池 target_pool", code=400)
    known_pools = FB.all_known_pools(cfg)
    if target_pool not in known_pools:
        raise GrabError(f"不认识目标资源池 {target_pool}：请先「与平台核对」刷新资源池列表", code=400)
    target_spec = str(body.get("target_spec") or "").strip() or None
    info = FB.pools_info()
    target_pool_id = FB.pool_id_of(target_pool, info=info)
    target_specs = ((info.get("pools") or {}).get(target_pool) or {}).get("specs") or []
    if target_spec and target_specs and FB._has_spec_id(target_specs) and FB.spec_of(target_specs, target_spec) is None:
        raise GrabError(f"目标池 {target_pool} 中不存在规格 {target_spec}", code=400)

    force_ack = bool(body.get("force_ack", False))
    boots = load_json(F.state_file("boot.json"), {})
    st = state if state is not None else load_state(strict=True)
    default_wait_h = (st.get("settings") or {}).get("default_wait_h", DEFAULT_SETTINGS["default_wait_h"])
    wait_h = _parse_wait_h(body.get("wait_h"), default_wait_h)
    priority = _parse_priority(body.get("priority"), 50)
    request_id = str(body.get("request_id") or "").strip() or None

    if mode == "migrate":
        sid = str(body.get("sid") or "").strip()
        if not sid:
            raise GrabError("跨池迁移必须指定源服务器 sid", code=400)
        srv_map = {x["id"]: x for x in FB.slots(cfg)}
        old = srv_map.get(sid)
        if old is None:
            raise GrabError(f"找不到在用服务器 {sid}", code=404)
        if old.get("pool") == target_pool:
            raise GrabError(f"{sid} 当前就在 {target_pool}：同池原地换规格请使用「换节点」", code=400)
        ok_src, src_why = check_source_eligible(cfg, old)
        if not ok_src:
            raise GrabError(src_why or f"{sid} 不符合跨池抢卡条件", code=409)
        brec = boots.get(sid) if isinstance(boots, dict) else None
        src_clone = brec.get("clone") if isinstance(brec, dict) else None
        if isinstance(src_clone, dict) and FB.is_multi_role_clone(src_clone):
            raise GrabError(f"{sid} 为多角色作业模板，首版暂不支持跨池自动抢卡", code=409)
        holder = str(old["holder"])
        gpus = _source_gpus(cfg, old, boots)
        source_pool = str(old["pool"])
        source_job_id = P.job_id({"id": brec.get("job_id")}) if isinstance(brec, dict) else None
        source_job = str(old.get("job") or holder)
        source_port = int(old.get("port") or 0)
        source_mine = bool(old.get("mine"))
        if check_duplicate:
            dup = next(
                (
                    t for t in st.get("tasks") or []
                    if t.get("status") not in TERMINAL_STATUSES
                    and t.get("sid") == sid
                    and (not request_id or t.get("request_id") != request_id)
                ),
                None,
            )
            if dup is not None:
                raise GrabError(f"{sid} 已有未结束的抢卡任务（{dup['id']}），不能重复挂起", code=409)
        base, tpl_src, tpl_err = FB.resolve_target_base(
            cfg,
            target_pool=target_pool,
            target_pool_id=target_pool_id,
            source_clone=src_clone if isinstance(src_clone, dict) else None,
            holder=holder,
            target_spec=target_spec,
        )
    else:
        if force_ack:
            raise GrabError("空位补开模式没有待停旧机，不接受强停授权 force_ack", code=400)
        holder = str(body.get("holder") or body.get("person") or "").strip()
        if not holder or not P.NAME_RE.match(holder):
            raise GrabError(f"空位补开必须指定合法持有人（字母、数字、_ ~ -，最多 32 个）：{holder or '（空）'}", code=400)
        ppl = FB.people(cfg)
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
        source_job = None
        source_port = None
        source_mine = False
        base, tpl_src, tpl_err = FB.resolve_target_base(
            cfg,
            target_pool=target_pool,
            target_pool_id=target_pool_id,
            source_clone=None,
            holder=holder,
            target_spec=target_spec,
        )

    if tpl_src == "multi_role":
        raise GrabError(tpl_err or "目标池为多角色作业模板，首版暂不支持抢卡", code=409)

    return {
        "mode": mode,
        "request_id": request_id,
        "sid": sid,
        "source_job_id": source_job_id,
        "source_job": source_job,
        "source_port": source_port,
        "source_mine": source_mine,
        "holder": holder,
        "source_pool": source_pool,
        "target_pool": target_pool,
        "target_pool_id": target_pool_id,
        "target_spec": target_spec,
        "gpus": int(gpus),
        "priority": priority,
        "wait_h": wait_h,
        "force_ack": force_ack,
        "template_source": tpl_src,
        "template_error": tpl_err,
        "base_ok": base is not None,
        "account": account,
    }


def _quota_preview(cfg: dict, spec: dict[str, Any], st: dict[str, Any]) -> dict[str, Any]:
    q = FB.quota_usage(cfg)
    tgt_priv = FB.is_private(cfg, spec["target_pool"])
    used = q["private"] if tgt_priv else q["public"]
    lim = q["private_max"] if tgt_priv else q["public_max"]
    deduct = 0
    if spec["mode"] == "migrate" and spec["source_pool"]:
        src_priv = FB.is_private(cfg, spec["source_pool"])
        if src_priv == tgt_priv:
            deduct = int(q["by_id"].get(spec["sid"]) or spec["gpus"])
    res_priv, res_pub = reserved_gpus_by_class(cfg, state=st)
    reserved = res_priv if tgt_priv else res_pub
    after = max(0, used - deduct) + reserved + int(spec["gpus"])
    return {
        "private": tgt_priv,
        "used": used,
        "deduct": deduct,
        "reserved": reserved,
        "add": int(spec["gpus"]),
        "after": after,
        "limit": lim,
        "ok": lim is None or after <= lim,
        "note": (
            f"{'专用' if tgt_priv else '公用'}池当前 {used} 卡"
            + (f"，同类别扣旧 {deduct} 卡" if deduct else "")
            + (f"，在途预留 {reserved} 卡" if reserved else "")
            + f"，净增后 {after} 卡"
            + (f"（上限 {lim} 卡）" if lim is not None else "")
        ),
    }


def preview_task(cfg: dict, body: dict[str, Any], *, account: str | None = None, t: float | None = None) -> dict[str, Any]:
    """本地只读预览抢卡计划、模板来源、配额净增量与风险提示（不连真平台）。"""
    now = board_now() if t is None else t
    st = load_state(strict=True)
    spec = validate_task_spec(cfg, body, state=st, account=account, check_duplicate=False)
    info = FB.pools_info()
    p_rec = (info.get("pools") or {}).get(spec["target_pool"]) or {}
    specs = p_rec.get("specs") or []
    avail_gpus, exhausted = FB.pool_avail_gpus(specs, info.get("t"))
    quota = _quota_preview(cfg, spec, st)
    risks: list[str] = []
    if exhausted:
        risks.append(f"目标池 {spec['target_pool']} 当前满卡（空 0 卡），创建后将进入守候队列，出现空位自动抢卡")
    if not spec["base_ok"]:
        risks.append(spec["template_error"] or "缺少可用开机模板")
    if not quota["ok"]:
        risks.append(f"按当前占用核算配额将超限（{quota['note']}）")
    if spec["mode"] == "migrate":
        if spec["force_ack"]:
            risks.append("已开启强停授权：抢到目标池且新机就绪后，即使旧机正在运行实验也会停止旧机")
        else:
            risks.append("默认不打断旧机在跑实验：若命中空位时旧机正在跑实验，将跳过本轮等待空闲")
    pending = has_pending_cleanup(cfg, spec["target_pool"], state=st)
    if pending is not None:
        risks.append(f"同类资源池存在未善后任务 {pending['id']}（{pending['status']}），完成善后前将暂停新提交")
    return {
        "ok": True,
        "server_time": round(now),
        "mode": spec["mode"],
        "sid": spec["sid"],
        "holder": spec["holder"],
        "source_pool": spec["source_pool"],
        "target_pool": spec["target_pool"],
        "target_spec": spec["target_spec"],
        "gpus": spec["gpus"],
        "priority": spec["priority"],
        "wait_h": spec["wait_h"],
        "force_ack": spec["force_ack"],
        "template_source": spec["template_source"],
        "template_ok": spec["base_ok"],
        "template_error": spec["template_error"],
        "target_avail_gpus": avail_gpus,
        "target_exhausted": exhausted,
        "quota": quota,
        "risks": risks,
    }


def create_task(cfg: dict, body: dict[str, Any], *, account: str | None = None,
                t: float | None = None, rng: random.Random | None = None) -> tuple[dict[str, Any], bool]:
    """创建一次性抢卡任务（支持 request_id 幂等去重；返回 (task, created)）。"""
    LS.need("创建自动抢卡任务")
    now = board_now() if t is None else t
    owner = LS.ident()
    created_flag = False

    def _mutate(st: dict[str, Any]) -> dict[str, Any]:
        nonlocal created_flag
        req_id = str(body.get("request_id") or "").strip() or None
        spec = validate_task_spec(cfg, body, state=st, account=account, check_duplicate=True)
        fp = _intent_fingerprint(spec)
        if req_id:
            existing = next((x for x in st["tasks"] if x.get("request_id") == req_id), None)
            if existing is not None:
                if _intent_fingerprint(existing) == fp:
                    return copy.deepcopy(existing)
                raise GrabError(f"请求编号 request_id={req_id} 已被另一项不同参数的抢卡任务占用", code=409)
        tid = f"g_{secrets.token_hex(4)}"
        ts = round(now)
        exp = (ts + int(spec["wait_h"]) * 3600) if spec["wait_h"] else None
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
            "target_pool": spec["target_pool"],
            "target_spec": spec["target_spec"],
            "gpus": spec["gpus"],
            "force_ack": bool(spec["force_ack"]),
            "force_ack_by": account if spec["force_ack"] else None,
            "force_ack_at": ts if spec["force_ack"] else None,
            "created_at": ts,
            "created_by": account,
            "updated_at": ts,
            "expires_at": exp,
            "err_count": 0,
            "next_retry_at": None,
            "last_note": "已加入抢卡守候队列",
            "last_err": None,
            "warned": {},
            "attempt": None,
        }
        st["tasks"].append(task)
        if not st.get("lease_owner"):
            st["lease_owner"] = owner
        if st.get("next_check_at") is None:
            st["next_check_at"] = next_random_check_at(now, st["settings"], rng=rng)
        created_flag = True
        return copy.deepcopy(task)

    task = edit_state(_mutate)
    if created_flag:
        src_txt = f"{task['sid']}（{task['source_pool']} → {task['target_pool']}）" if task["mode"] == "migrate" else f"{task['holder']} 空位补开 → {task['target_pool']}"
        ack_txt = "，已开启强停授权" if task.get("force_ack") else ""
        log_events([{"kind": "grab", "host": task.get("sid"), "who": account or task.get("holder"),
                     "msg": f"新建自动抢卡任务 {task['id']}：{src_txt}，{task['gpus']} 卡{ack_txt}"}], now)
    return task, created_flag


def update_settings(body: dict[str, Any], *, account: str | None = None, t: float | None = None,
                    rng: random.Random | None = None) -> dict[str, Any]:
    """热更新抢卡随机巡检区间与默认守候时长（不归零 next_check_at 防连刷）。"""
    LS.need("修改自动抢卡设置")
    now = board_now() if t is None else t

    def _mutate(st: dict[str, Any]) -> dict[str, Any]:
        if "rev" in body and body["rev"] is not None and int(body["rev"]) != int(st["rev"]):
            raise GrabError("抢卡设置已被更新，请刷新后重试", code=409)
        new_set = validate_settings(body, st.get("settings"))
        st["settings"] = new_set
        has_waiting = any(x.get("status") == "waiting" for x in st["tasks"])
        if has_waiting:
            last_at = (st.get("last_check") or {}).get("t")
            base_t = float(last_at) if isinstance(last_at, (int, float)) else now
            min_next = round(base_t + int(new_set["min_min"]) * 60)
            max_next = round(base_t + int(new_set["max_min"]) * 60)
            cur_next = st.get("next_check_at")
            if not isinstance(cur_next, (int, float)):
                st["next_check_at"] = next_random_check_at(now, new_set, rng=rng)
            elif cur_next < min_next or cur_next > max_next:
                st["next_check_at"] = max(min_next, min(max_next, next_random_check_at(base_t, new_set, rng=rng)))
        return copy.deepcopy(st["settings"])

    saved = edit_state(_mutate)
    log_events([{"kind": "grab", "who": account,
                 "msg": f"更新自动抢卡设置：每 {saved['min_min']}–{saved['max_min']} 分钟随机巡检，默认守候 {saved['default_wait_h'] or '无限'} 小时"}], now)
    return saved


def _find_task(st: dict[str, Any], task_id: str, rev: object = None) -> dict[str, Any]:
    tid = str(task_id or "").strip()
    task = next((x for x in st["tasks"] if x.get("id") == tid), None)
    if task is None:
        raise GrabError(f"找不到抢卡任务 {tid}", code=404)
    if rev is not None and int(rev) != int(task.get("rev") or 0):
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
            ok_src, src_why = check_source_eligible(cfg, s)
            if not ok_src:
                raise GrabError(src_why or f"源服务器 {task['sid']} 当前不允许恢复抢卡", code=409)
        task["status"] = "waiting"
        task["err_count"] = 0
        task["next_retry_at"] = None
        task["last_err"] = None
        task["last_note"] = "已人工核对并恢复守候"
        task.pop("pause_requested", None)
        task["rev"] = int(task.get("rev") or 0) + 1
        task["updated_at"] = ts
        st["lease_owner"] = owner
        st["error_streak"] = 0
        if st.get("next_check_at") is None:
            st["next_check_at"] = next_random_check_at(now, st["settings"], rng=rng)
        return copy.deepcopy(task)

    task = edit_state(_mutate)
    log_events([{"kind": "grab", "host": task.get("sid"), "who": account or task.get("holder"),
                 "msg": f"恢复自动抢卡任务 {task['id']}"}], now)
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
        if task.get("status") == "cleanup_failed" and FB.is_private(cfg, task.get("target_pool")) == want_priv:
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


def reserved_gpus_by_class(cfg: dict, *, exclude_task_id: str | None = None,
                           active_job_ids: Container[str] = (),
                           state: dict[str, Any] | None = None) -> tuple[int, int]:
    """从 grab.json 派生当前尚未计入活跃作业列表的在途 GPU 预留 (private_reserved, public_reserved)。"""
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
        if FB.is_private(cfg, task.get("target_pool")):
            priv_r += gpus
        else:
            pub_r += gpus
    return priv_r, pub_r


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

    ts = round(now)
    affected: list[dict[str, Any]] = []

    def _pause_all(d: dict[str, Any]) -> None:
        if d.get("lease_owner") == owner_id:
            return
        for task in d["tasks"]:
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
                task["last_note"] = "检测到主备切换，已自动暂停，请人工核对后恢复"
            else:
                continue
            task["rev"] = int(task.get("rev") or 0) + 1
            task["updated_at"] = ts
            affected.append(copy.deepcopy(task))
        d["lease_owner"] = owner_id

    edit_state(_pause_all)
    return bool(affected), affected


def expire_due_tasks(now: float) -> list[dict[str, Any]]:
    """将在等待/暂停阶段已过守候截止的任务置为 expired 并返回到期列表（不丢弃已提交副作用）。"""
    st = load_state(strict=True)
    due_ids = [
        t["id"]
        for t in st["tasks"]
        if t.get("status") in ("waiting", "paused", "tripped")
        and t.get("expires_at") is not None
        and now >= float(t["expires_at"])
        and not (isinstance(t.get("attempt"), dict) and t["attempt"].get("submit_sent") and not t["attempt"].get("refused"))
    ]
    if not due_ids:
        return []
    ts = round(now)
    expired: list[dict[str, Any]] = []

    def _mutate(d: dict[str, Any]) -> None:
        for task in d["tasks"]:
            if task.get("id") in due_ids and task.get("status") in ("waiting", "paused", "tripped"):
                task["status"] = "expired"
                task["done_at"] = ts
                task["updated_at"] = ts
                task["last_note"] = "守候到期，自动结束"
                task["rev"] = int(task.get("rev") or 0) + 1
                expired.append(copy.deepcopy(task))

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
                task["last_note"] = "检测到看板进程重启前任务停留在提交前阶段，已自动暂停，请核对后恢复"
            else:
                task["status"] = "needs_reconcile"
                task.pop("pause_requested", None)
                task["last_note"] = "检测到看板进程重启前任务处于提交/交接阶段，已冻结待核对（绝不自动重提）"
                if isinstance(att, dict):
                    att["stage"] = "needs_reconcile"
            task["rev"] = int(task.get("rev") or 0) + 1
            task["updated_at"] = ts
            recovered.append(copy.deepcopy(task))

    edit_state(_mutate)
    return recovered


def sorted_waiting(st: dict[str, Any]) -> list[dict[str, Any]]:
    """按 (priority, created_at, id) 稳定排序返回全部 waiting 任务。"""
    items = [t for t in st.get("tasks") or [] if t.get("status") == "waiting"]
    items.sort(key=_task_sort_key)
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


def mark_running(task_id: str, *, now: float, target_spec: str | None = None) -> dict[str, Any]:
    """原子将 waiting 任务切入 running，防止重复触发。"""
    ts = round(now)

    def _mutate(st: dict[str, Any]) -> dict[str, Any]:
        task = _find_task(st, task_id)
        if task.get("status") != "waiting":
            raise GrabError(f"任务 {task_id} 当前状态为 {task.get('status')}，不再处于 waiting", code=409)
        task["status"] = "running"
        task["last_note"] = "命中目标池空位，开始提交前校验"
        task["attempt"] = {
            "id": f"a_{secrets.token_hex(4)}",
            "started_at": ts,
            "target_spec": target_spec or task.get("target_spec"),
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

    return edit_state(_mutate)


def mark_submitting(task_id: str, *, now: float) -> tuple[str, dict[str, Any]]:
    """发 cli.submit() 前在单次 grab.json 锁内原子校验暂停请求与状态并持久化提交意图：
    - 若已收到 pause_requested：拒绝进入 submitting，原子落盘 paused 并返回 ('paused', task)；
    - 若任务已不在 running（如被外部暂停/取消）：拒绝提交并返回 ('aborted', task)；
    - 否则原子落盘 status='submitting' 与 attempt.submit_sent=True 并返回 ('submitting', task)。"""
    ts = round(now)

    def _mutate(st: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        task = _find_task(st, task_id)
        if task.pop("pause_requested", False):
            if task.get("status") == "running":
                task["status"] = "paused"
            task["last_note"] = "提交前收到暂停请求，已安全暂停，未向平台提交"
            task["rev"] = int(task.get("rev") or 0) + 1
            task["updated_at"] = ts
            return "paused", copy.deepcopy(task)
        if task.get("status") != "running":
            return "aborted", copy.deepcopy(task)
        task["status"] = "submitting"
        task["last_note"] = "已持久化提交意图，正在向平台提交新作业"
        att = task.setdefault("attempt", {})
        if isinstance(att, dict):
            att.update(submit_sent=True, submit_at=ts, stage="submitting")
        task["rev"] = int(task.get("rev") or 0) + 1
        task["updated_at"] = ts
        return "submitting", copy.deepcopy(task)

    return edit_state(_mutate)


def record_task_error(task_id: str, err: str, *, now: float, count_error: bool = True) -> tuple[bool, int, dict[str, Any]]:
    """记录提交前非满卡错误：累计达到 MAX_ERR_STREAK（3）次自动转 tripped 并告警，否则进入短退避回到 waiting。
    返回 (newly_tripped, err_count, task_copy)。"""
    ts = round(now)

    def _mutate(st: dict[str, Any]) -> tuple[bool, int, dict[str, Any]]:
        task = _find_task(st, task_id)
        was_tripped = task.get("status") == "tripped"
        cnt = int(task.get("err_count") or 0) + (1 if count_error else 0)
        task["err_count"] = cnt
        task["last_err"] = err
        task["updated_at"] = ts
        task["rev"] = int(task.get("rev") or 0) + 1
        if task.pop("pause_requested", False):
            task["status"] = "paused"
            task["last_note"] = f"已按请求暂停（上次错误：{err}）"
            return False, cnt, copy.deepcopy(task)
        if cnt >= MAX_ERR_STREAK:
            task["status"] = "tripped"
            task["next_retry_at"] = None
            task["last_note"] = f"连续 {cnt} 次非满卡错误，已自动熔断暂停：{err}"
            return (not was_tripped), cnt, copy.deepcopy(task)
        delay = RETRY_BACKOFF_S[min(max(cnt - 1, 0), len(RETRY_BACKOFF_S) - 1)]
        task["status"] = "waiting"
        task["next_retry_at"] = ts + delay
        task["last_note"] = f"提交前遇错（第 {cnt}/{MAX_ERR_STREAK} 次），退避后重试：{err}"
        return False, cnt, copy.deepcopy(task)

    return edit_state(_mutate)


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
        return ["pause", "cancel", "priority"]
    if status in ("paused", "tripped"):
        return ["resume", "cancel"]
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
    active.sort(key=_task_sort_key)
    counts = {
        "waiting": sum(1 for x in active if x.get("status") == "waiting"),
        "running": sum(1 for x in active if x.get("status") in ACTIVE_EXEC_STATUSES),
        "paused": sum(1 for x in active if x.get("status") == "paused"),
        "attention": sum(1 for x in active if x.get("status") in ATTENTION_STATUSES),
    }
    by_sid: dict[str, dict[str, Any]] = {}
    for x in active:
        sid = x.get("sid")
        if sid and str(sid) not in by_sid:
            by_sid[str(sid)] = {
                "id": x.get("id"),
                "status": x.get("status"),
                "target_pool": x.get("target_pool"),
                "mode": x.get("mode"),
            }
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
    active.sort(key=_task_sort_key)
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
