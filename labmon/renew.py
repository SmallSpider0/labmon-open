"""平台续租：预备（等这格跑完、到期优先）与无头续租。看板服务在后台线程里跑。

    预备：手动点的立即对主机下 drain：正在跑的任务照常跑完、不再放行新任务，worker 空闲时自动开保活。
          到期前 lease_reserve_h 小时（缺省 24，0 关）还没预备的自动预备，用的是截止准入（worker 的 deadline 指令）：
          截止前跑得完的任务照常放行，跑不完的不放，GPU 不白等。
          全部跑完（或剩下的都跑不完）就通知“可以续租了”，并下 drain 冻结，等人来续租时不再放行新任务。
          截止时刻是到期前 1 小时：有任务预计在截止后才跑完，或已到截止，就不再等，直接通知续租（会中断这些任务）。
          取消预备时记下这一期的到期时刻（kept）：在自动预备的时段里取消过的，这一期不再自动预备（不然下一轮采集又预备回来）。
    续租：与组内服务器同一条流程（fleetops.run_renew，复用平台自动续登与按需无感登录，全程无需验证码）：
          登录或沿用登录 → 探测并核对（worker 有任务在跑要页面上确认会中断）→ 停止旧作业 → 提交新作业、等运行 →
          等 ssh、拉起 worker、解除预备（after）。作业已被平台停掉的，跳过停止，克隆同池最近一个同名作业重新提交。
          出错停在那一步；新作业已在运行时只给“继续”（fleetops 的 ka：等 ssh、拉起 worker），不再碰平台。
    本地盘：续租会重启容器、清空本地盘（/tmp 等）。worker 每 5 分钟看一次待跑任务 needs= 声明的本地文件（status.json 的 local）：
          自动预备、可以续租时的通知与卡片都写明哪些任务会受影响；命令里先 [ -f 文件 ] || 重新生成的算能自愈。
          有不能自愈的，续租完不恢复放行（保持 drain，卡片显示「恢复放行」），免得这些任务一格格失败、拖停队列。

主机清单 [[hosts]] 里要有 platform、platform_user、platform_job、platform_pool（端口取主机的 port）。
状态存在本机状态目录 overview/renew.json：{"res": {主机: 预备}, "kept": {主机: 取消预备时的 {end: 到期, t: 时刻}}, "loss": {主机: 本地文件依赖}, "renewing": {主机: 停旧前的作业 id、创建时间与依赖}, "done": {主机: 续租完成时的 {t: 时刻, end: 新到期}}}；
续租进度在组内操作的 op.json。
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Protocol, TypedDict, TypeVar, cast

from . import i18n
from . import fleet as F
from . import health as H
from . import platform as P
from .config import ConfigError, fleet_server_for_host, fmt_dur, fmt_time, is_scm_managed_host, parse_time, pools as list_pools
from .records import log_events
from .service import log
from .state import file_sig, load_json_strict, save_json, state_dir
from .util import now as board_now
from .worker.pure import card_fit_rank
from .workerctl import override_each, run_out

if TYPE_CHECKING:
    _T = TypeVar("_T")
    _Action = TypeVar("_Action", bound=Callable[..., Any])

    class _Loss(TypedDict):
        fatal: list[str]
        copy: list[str]
        heal: list[str]
        dirs: list[str]

    class Override(Protocol):
        def __call__(self, action: str, kind: str, hid: str, until: float | None = None,
                     at: float | None = None, /) -> int: ...

    class _Reserve(Protocol):
        def __call__(self, hid: str, lease_end: float | None, /, *, auto: bool) -> str: ...

DEFAULT_DRAIN_H = 2              # 缺省硬排空提前量（小时，#908 替代写死 1 小时，可由 [fleet] auto_renew_drain_h 配置）
MARGIN_S = DEFAULT_DRAIN_H * 3600  # 缺省截止提前秒数（2 小时）
AUTO_H = 24                      # 缺省：到期前这么多小时自动预备（截止准入，跑得完的照常跑）
EXTRA_S = 12 * 3600              # drain、截止指令的兜底期限：到期后再过这么久自动失效，忘了解除也不会一直挡着
DONE_GRACE_S = 300               # 续租完成但无新租期时，跳过旧租期自动预备的宽限秒数（覆盖在途采集）
WAKE_KEEP_S = 24 * 3600          # 续租完成唤醒实验会话的消息在全局快照 wake 里保留多久（#319）
LOCK = threading.Lock()
_REVISION = 0  # 同进程落盘次数，采集没有并发写入时直接复用本轮已读的状态。
_HOST_LOCKS: dict[str, threading.RLock] = {}


def _host_lock(hid: str) -> threading.RLock:
    """同一主机串行执行指令与落盘。取主机锁前先释放文件锁，网络等待期间别的主机可照常提交。"""
    with LOCK:
        return _HOST_LOCKS.setdefault(hid, threading.RLock())


def _serialized(fn: _Action) -> _Action:
    @wraps(fn)
    def run(hid: str, *args: Any, **kwargs: Any) -> Any:
        with _host_lock(hid):
            return fn(hid, *args, **kwargs)
    return cast("_Action", run)


@dataclass(frozen=True)
class TaskLease:
    end: float
    period: float
    force: float
    warn: float


def task_candidates(ids: Iterable[str], hosts: dict[str, dict], windows: dict[str, TaskLease],
                    ngpu: int | None) -> list[TaskLease | None]:
    """只剔除确定卡数不足的消费机。卡数未知或租期未知都不能当作全池受限。"""
    result = []
    for hid in ids:
        info = ((hosts.get(hid) or {}).get("status") or {}).get("info") or {}
        if info.get("gpus") and card_fit_rank(len(info["gpus"]), ngpu)[0]:
            continue
        result.append(windows.get(hid))
    return result


def task_lease_risk(leases: Iterable[TaskLease | None], t: float, duration_min: float | None, *,
                    elapsed_min: float | None = None, plan_start_ts: float | None = None,
                    eta_ts: float | None = None) -> dict | None:
    """单机或共享清单的共同风险。传入可信总时长，未知候选保留 None，不能只挑受限机。"""
    candidates = list(leases)
    valid = [w for w in candidates if w and w.end > t and w.period > w.force >= 0]
    if not valid or len(valid) != len(candidates):
        return None
    limit = max(w.period - w.force for w in valid)
    last = max(valid, key=lambda w: w.end - w.force)
    cutoff = last.end - last.force
    running = elapsed_min is not None
    elapsed = (elapsed_min or 0) * 60
    duration = (duration_min or 0) * 60
    finish = None
    if math.isfinite(duration) and duration > elapsed:
        finish = eta_ts or (max(t, plan_start_ts or t) + duration - elapsed)
        # 单条未超限时，排队任务可等任一候选机续租，在跑任务只看执行机本期截止。
        if duration > limit:
            kind = "long"
        elif finish > cutoff and (running or all(not w.force for w in valid)):
            kind = "late"
        else:
            return None
    elif elapsed >= 86400 and all(w.force and w.end - t <= w.warn for w in valid):
        kind = "unknown"
    else:
        return None
    return {"kind": kind, "running": running, "limit_s": limit, "duration_s": duration if finish else None,
            "eta_ts": finish, "cutoff_ts": cutoff, "force": bool(last.force), "lease_end": last.end,
            "multiple": len(valid) > 1}


def task_lease_message(names: list[str], risk: dict) -> str:
    """提单、项目页及通知共用。多条只举前三个名字，时长与时刻以首条为例。"""
    who = _names(names, unit="项", show_count=True)
    boundary = "强续窗口" if risk["force"] else "平台到期"
    edge = f"{fmt_time(risk['cutoff_ts'])} {boundary}"
    if risk["multiple"]:
        edge = f"候选机最晚 {edge}"
    if risk["kind"] == "unknown":
        return f"{who} 已运行至少 24 小时，结束时间未知。{edge}，请核查最新断点。"
    if risk["kind"] == "long":
        need = f"预计需 {risk['duration_s'] / 3600:g} 小时，" if len(names) == 1 else ""
        return f"{who} {need}超过单期上限 {risk['limit_s'] / 3600:g} 小时（{edge}）。请拆分任务或确认能从断点续跑。"
    when = f"预计 {fmt_time(risk['eta_ts'])} 结束，" if len(names) == 1 else ""
    action = "在跑任务可能中断，请尽快保存断点" if risk["running"] else "排队任务本期预计跑不完，请调整安排"
    return f"{who} {when}{edge}。{action}。"


def task_lease_detail(risk: dict, source: str) -> str:
    if risk["kind"] == "unknown":
        return "核查进度与共享盘断点，无法恢复时告知用户。"
    over = risk["duration_s"] - risk["limit_s"] if risk["kind"] == "long" else risk["eta_ts"] - risk["cutoff_ts"]
    return f"按{source}估算，超出 {fmt_dur(over)}。核查共享盘断点，无法恢复时告知用户。"


def drain_margin_s(fcfg: dict | None = None) -> float:
    """硬排空提前量（秒）唯一口径（#908）：优先取 [fleet].auto_renew_drain_h，否则取默认 2 小时（MARGIN_S）。"""
    if isinstance(fcfg, dict) and fcfg.get("auto_renew_drain_h") is not None:
        try:
            v = float(fcfg["auto_renew_drain_h"])
            if v > 0:
                return v * 3600
        except (TypeError, ValueError):
            pass
    return float(MARGIN_S)


def _fmt_margin_h(margin_s: float) -> str:
    h = margin_s / 3600.0
    return f"{int(round(h))} 小时" if abs(h - round(h)) < 0.05 else f"{h:.1f} 小时"


def _file() -> Path:
    return state_dir() / "renew.json"


class _StateError(P.PlatformError):
    def __init__(self, action: str, exc: Exception) -> None:
        msg = f"续租状态{action}失败（{type(exc).__name__}），已停止写入，请检查 renew.json"
        log(msg)
        super().__init__(msg)


def state(*, strict: bool = False) -> dict:
    """只有只读视图允许降级。操作前和提交时都要确认状态可读。"""
    empty = {"res": {}, "kept": {}, "loss": {}, "renewing": {}, "done": {}, "wakes": []}
    try:
        st = load_json_strict(_file(), {})
        for key, default in empty.items():
            rows = st.setdefault(key, default)
            if not isinstance(rows, type(default)):
                raise ValueError
            if key != "wakes" and any(not isinstance(r, dict) and not (key == "loss" and r is None) for r in rows.values()):
                raise ValueError
        for w in st["wakes"]:
            if not isinstance(w, dict) or not isinstance(w.get("t"), (int, float)) or "msg" not in w:
                raise ValueError
        return st
    except (OSError, ValueError, RecursionError) as exc:
        if strict:
            raise _StateError("读取", exc) from None
        return empty


def _signature() -> tuple[int, int, int] | None:
    try:
        return file_sig(_file(), strict=True)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _StateError("核验", exc) from None


def _add_wake(st: dict, hid: str, msg: str, now: int) -> None:
    ws = [w for w in (st.get("wakes") or []) if now - (w.get("t") or 0) < WAKE_KEEP_S]
    ws.append({"key": f"renew_ready:{hid}:{now}", "host": hid, "msg": msg, "t": now})
    st["wakes"] = ws


def wakes(t: float | None = None) -> list[dict]:
    """续租完成并恢复放行后给 labmon wait 的消息（经 overview._notices 并入全局快照 wake，按 host 定向唤醒相关项目，#319）。"""
    now = time.time() if t is None else t
    return [{"key": w["key"], "host": w["host"], "msg": w["msg"]}
            for w in state().get("wakes") or [] if w.get("key") and w.get("host") and now - (w.get("t") or 0) < WAKE_KEEP_S]


def _save(st: dict, batch: _RenewRound | None = None) -> None:
    """调用方持有 LOCK。保存成功后在同一锁内更新版本。"""
    global _REVISION
    try:
        sig = save_json(_file(), st, with_sig=batch is not None)
    except OSError as exc:
        raise _StateError("保存", exc) from None
    _REVISION += 1
    if batch:
        batch.revision, batch.sig = _REVISION, sig


def _update(fn: Callable[[dict[str, Any]], _T]) -> _T:
    with LOCK:
        st = state(strict=True)
        out = fn(st)
        _save(st)
        return out


def _stage_or_update(batch: _RenewRound | None, put: Callable[[dict], None], hid: str, msg: str) -> None:
    """巡检时与本机依赖、排空结果一并提交，单独操作立即写回。"""
    if batch is None:
        _update(put)
        _event(hid, msg)
    else:
        put(batch.st)
        batch.events.append(msg)


@_serialized
def forget(hid: str) -> None:
    """主机删登记时清理同一主机的所有续租记录，等在途指令落盘后再清。"""
    if any(hid in v for v in state(strict=True).values() if isinstance(v, dict)):
        _update(lambda st: [v.pop(hid, None) for v in st.values() if isinstance(v, dict)])


def _event(hid: str, msg: str, detail: str | None = None) -> None:
    log_events([{"kind": "renew", "host": hid, "msg": msg, "detail": detail}])


def _ovr(action: str, kind: str, hid: str, until: float | None = None, at: float | None = None, *, target: str | None = None) -> int:
    """在主机的 worker 上加或撤临时指令（drain / deadline），返回退出码；worker 的回话（生效中：…）或 ssh 连不上的原因记进服务日志。"""
    r = override_each(action, kind, target, [hid], until, False, at)[0]
    label = "抢卡" if target == "grab" else "续租"
    log(f"{label} {hid}：指令 {action} {kind} → {r['out'].strip() or ('完成' if r['rc'] == 0 else '退出码 %d' % r['rc'])}")
    return r["rc"]


def _grab_drain(action: str, hid: str, ovr: Override | None, until: float | None = None) -> bool:
    """worker 按种类和目标区分指令。抢卡不覆盖续租、维护或手动排空。"""
    if ovr is None or ovr is _ovr:
        return _ovr(action, "drain", hid, until, target="grab") == 0
    return ovr(action, "drain", hid, until) == 0


def _release(hid: str, ovr: Override = _ovr) -> int:
    """撤掉预备时下的 drain 与截止指令。"""
    return ovr("rm", "drain", hid) | ovr("rm", "deadline", hid)


@_serialized
def reserve(hid: str, lease_end: float | None, auto: bool = False, ovr: Override = _ovr, drain_s: float | None = None,
            *, _batch: _RenewRound | None = None) -> str:
    from .config import maintenance_hosts
    if hid in maintenance_hosts(renewal=True):
        raise P.PlatformError("主机已安排维护")
    if hid in (_batch.st if _batch else state(strict=True))["res"]:
        return "已经预备过了"
    margin = float(MARGIN_S) if drain_s is None else float(drain_s)
    until = lease_end + EXTRA_S if lease_end else None
    dl = lease_end - margin if lease_end else None
    if auto and dl:
        rc, mode = ovr("add", "deadline", hid, until, dl), "deadline"
        msg = f"到期前自动预备续租：{fmt_time(dl)} 截止前跑得完的任务照常放行，跑不完的不放"
    else:
        rc, mode = ovr("add", "drain", hid, until), "drain"
        msg = "预备续租：不再放行新任务，正在跑的跑完后开保活"
    if rc:
        raise P.PlatformError(f"给 worker 下指令失败（退出码 {rc}）")
    stage = "deadline" if mode == "deadline" else "draining"

    def put(st: dict[str, Any]) -> None:
        st["res"][hid] = {"t": time.time(), "auto": auto, "mode": mode, "stage": stage, "state": "waiting",
                          "deadline": dl, "drain_s": round(margin),
                          "end": round(lease_end) if lease_end else None}
        st["kept"].pop(hid, None)
    _stage_or_update(_batch, put, hid, msg)
    return msg


def _unchanged(hid: str, before: dict, current: dict, fields: tuple[str, ...]) -> bool:
    return all(before[k].get(hid) == current[k].get(hid) for k in fields)


def _merge_host(hid: str, src: dict, dst: dict, fields: Iterable[str]) -> None:
    for key in fields:
        if hid in src[key]:
            dst[key][hid] = src[key][hid]
        else:
            dst[key].pop(hid, None)


_CONTAINER = ("renewing", "done")
_RESERVATION = ("res", "kept")


def grab_drain_until(t: float) -> float:
    """保留本次指令的时间精度，停旧时用到期时刻匹配 worker 回执。"""
    return t + 600


def _legacy_grab(rec: dict) -> bool:
    # 可删：旧版抢卡写入 res 的锁全部结清后，连同迁移和已停机清理分支一起移除。
    return rec.get("drain_reason") == "grab" and rec.get("state") != "held"


@_serialized
def forget_stopped_grab(hid: str) -> None:
    """已确认源容器停止，旧版抢卡只剩本地记录，无需连接 worker。"""
    if _legacy_grab(state(strict=True)["res"].get(hid) or {}):
        _update(lambda st: st["res"].pop(hid, None))


@_serialized
def lock_drain(hid: str, lease_end: float | None, *, reason: str = "auto", ovr: Override | None = None,
               drain_s: float | None = None, t: float | None = None, expected: dict | None = None) -> tuple[bool, dict]:
    """S2 原子先锁 drain（#908 唯一实现）：温和自动续租或硬排空前必须先下发 drain 并确认落盘（rc == 0），
    锁住 worker 不再放行新任务，再由调用方发起续租。返回 (是否落盘成功, 最新 res 条目)。"""
    from .config import maintenance_hosts
    if hid in maintenance_hosts(renewal=True):
        return False, {}
    current = state(strict=True)
    if expected is not None and not _unchanged(hid, expected, current, _CONTAINER + _RESERVATION):
        return False, {}
    prior = current["res"].get(hid) or {}
    if prior.get("state") == "held":
        return False, {}
    if reason == "grab":
        # 临时锁随操作释放，进程崩溃时最多保留十分钟。原有预备与本期取消记录都不动。
        until = grab_drain_until(t if t is not None else board_now())
        if not _grab_drain("add", hid, ovr, until):
            return False, prior
        # 先锁新目标再撤旧锁，避免交接时放行任务。
        if _legacy_grab(prior):
            migrated = False
            try:
                if (ovr or _ovr)("rm", "drain", hid):
                    return False, prior
                # 旧版新建的纯锁也填了 auto、end、deadline，但创建与排空同刻。后续巡检可改变 state。
                pure = prior.get("t") is not None and prior["t"] == prior.get("drain_at")
                if prior.get("auto") and prior.get("deadline") and prior.get("end") and not pure:
                    prior = dict(prior, mode="deadline", stage="waiting", state="waiting")
                    prior.pop("drain_reason", None)
                    prior.pop("drain_at", None)
                    _update(lambda st: st["res"].update({hid: prior}))
                else:
                    _update(lambda st: st["res"].pop(hid, None))
                    prior = {}
                migrated = True
            finally:
                if not migrated:
                    _grab_drain("rm", hid, ovr)
        return True, prior
    ovr = ovr or _ovr
    until = lease_end + EXTRA_S if lease_end else None
    rc = ovr("add", "drain", hid, until)
    if rc != 0:
        return False, {}
    now = round(t if t is not None else time.time())
    margin = float(MARGIN_S) if drain_s is None else float(drain_s)
    dl = lease_end - margin if lease_end else None

    def put(st: dict[str, Any]) -> dict[str, Any]:
        cur = st["res"].get(hid)
        if isinstance(cur, dict):
            same_lease = bool(not lease_end or not cur.get("end") or abs(float(cur["end"]) - float(lease_end)) <= 600)
            # 已是用户手动预备（auto=False）或同租期已达人工就绪/到期硬排空时，保留原保护态不覆写为可自动解挂的 reason
            keep_drain = (
                cur.get("mode") == "drain"
                and (
                    not cur.get("auto")
                    or (same_lease and cur.get("drain_reason") in ("manual", "manual_ready", "deadline_reached"))
                )
            )
            cur.update(mode="drain", drain_at=now)
            if not keep_drain:
                cur["drain_reason"] = reason
            if cur.get("stage") != "grace_stop":
                cur["stage"] = "draining"
            if lease_end and (not cur.get("end") or abs(float(cur["end"]) - float(lease_end)) > 600):
                cur["end"] = round(lease_end)
                if dl:
                    cur["deadline"] = dl
                cur["drain_s"] = round(margin)
            elif dl and not cur.get("deadline"):
                cur["deadline"] = dl
            return dict(cur)
        entry = {"t": now, "auto": True, "mode": "drain", "stage": "draining", "state": "ready",
                 "deadline": dl, "drain_s": round(margin), "drain_reason": reason, "drain_at": now,
                 "end": round(lease_end) if lease_end else None, "why": "已锁定排空，准备自动续租"}
        st["res"][hid] = entry
        st["kept"].pop(hid, None)
        return dict(entry)
    rec = _update(put)
    return True, rec


@_serialized
def unlock_idle_drain(hid: str, lease_end: float | None, *, ovr: Override | None = None, drain_s: float | None = None,
                      t: float | None = None, reasons: tuple[str, ...] = ("idle_fast",), _batch: _RenewRound | None = None) -> bool:
    """未到硬排空时刻（t < end - drain_h）提前排空锁的安全解挂（#908 唯一实现）：
    仅当主机处于 mode == 'drain' 且 drain_reason 命中 reasons（默认仅 'idle_fast'，S4-b 回滚可传 ('grace_stop',)）
    且非 'held' 时解除提前排空。续租恢复 S1 截止，抢卡只撤自己添加的临时排空。"""
    if "grab" in reasons:
        return _grab_drain("rm", hid, ovr)
    cur = (_batch.st if _batch else state(strict=True))["res"].get(hid)
    ovr = ovr or _ovr
    if not isinstance(cur, dict) or cur.get("mode") != "drain" or cur.get("drain_reason") not in reasons or cur.get("state") == "held":
        return False
    if ovr("rm", "drain", hid) != 0:
        return False
    margin = float(cur.get("drain_s") or (MARGIN_S if drain_s is None else drain_s))
    dl = cur.get("deadline") or (lease_end - margin if lease_end else None)
    until = lease_end + EXTRA_S if lease_end else None
    if dl:
        ovr("add", "deadline", hid, until, dl)

    def put(st: dict[str, Any]) -> None:
        r = st["res"].get(hid)
        if isinstance(r, dict) and r.get("state") != "held":
            r = st["res"][hid] = dict(r)
            r.update(mode="deadline", stage="deadline", state="waiting",
                     why=f"截止 {fmt_time(dl)} 前跑得完的照常放行（平台暂不可续租，已解除提前排空锁）" if dl else "已解除提前排空锁")
            r.pop("drain_reason", None)
            r.pop("drain_at", None)
    _stage_or_update(_batch, put, hid, "平台暂不可续租且尚未到硬排空时刻，已自动解除提前排空锁、恢复软截止控流")
    return True


def cancel(hid: str, lease_end: float | None = None, ovr: Override = _ovr, t: float | None = None) -> str:
    """取消普通预备，自动预备时段内取消的本期不再自动预备。"""
    return _remove(hid, lease_end, ovr, t, held=False)


def release(hid: str, expected: object, lease_end: float | None = None, ovr: Override = _ovr, t: float | None = None) -> str:
    """仅解除用户核对过的那次续租保护，自动预备时段内放行的本期不再自动预备。"""
    return _remove(hid, lease_end, ovr, t, held=True, expected=expected)


@_serialized
def _remove(hid: str, lease_end: float | None, ovr: Override, t: float | None, *, held: bool, expected: object = None) -> str:
    st = state(strict=True)
    cur = st["res"].get(hid)
    if held:
        if (not cur or cur.get("state") != "held" or type(expected) not in (int, float)
                or expected != cur.get("t")):
            raise P.PlatformError("续租保护记录已变化，请刷新页面并重新核对本地文件")
        if hid in st["renewing"]:
            raise P.PlatformError("续租尚未完成，请先完成续租再刷新页面")
    elif cur is None:
        return "没有预备"
    elif cur.get("state") == "held":
        raise P.PlatformError("主机处于续租后保持不放行状态，请核对本地文件后点「恢复放行」")
    rc = _release(hid, ovr)
    if rc:
        raise P.PlatformError(f"解除失败（退出码 {rc}）")
    now = round(t if t is not None else time.time())

    def put(st: dict[str, Any]) -> None:
        st["res"].pop(hid, None)
        if lease_end:
            st["kept"][hid] = {"end": round(lease_end), "t": now}
        if held:
            _add_wake(st, hid, f"{hid} 续租后已恢复放行（预备/drain 已解除），可恢复安排任务", now)
    _update(put)
    _event(hid, "续租后已恢复放行" if held else "取消预备续租，恢复放行")
    return "已恢复放行" if held else "已取消，恢复放行"


def eta_of(j: dict) -> float | None:
    """worker 状态里一个运行中任务的预计结束时刻（续租与借用的判断共用）。"""
    return (j.get("prog") or {}).get("eta_ts")


def _held(w: dict) -> bool:
    """等待中的任务是被临时指令挡住的（worker 状态里等待项的 held：drain、deadline、pause、guest），而不是在等资源。"""
    return bool(w.get("held"))


def loss_of(status: dict | None) -> _Loss | None:
    """worker 扫出的、续租会清空的本地文件依赖。fatal：会失败的任务；copy：共享盘有主副本、放行前拷回的任务；heal：命令能自己补、续租后重新生成的任务。"""
    rows = ((status or {}).get("local") or {}).get("jobs") or []
    if not rows:
        return None
    copy = lambda r: r.get("how") == "copy"        # noqa: E731
    return {"fatal": [r["job"] for r in rows if not r.get("heal")], "copy": [r["job"] for r in rows if r.get("heal") and copy(r)],
            "heal": [r["job"] for r in rows if r.get("heal") and not copy(r)],
            "dirs": sorted({f.rsplit("/", 1)[0] for r in rows for f in r.get("files", [])})[:3]}


def _names(js: list[str], *, unit: str = "格", show_count: bool = False) -> str:
    names = "、".join(js[:3])
    if len(js) > 3:
        return f"{names} 等 {len(js)} {unit}"
    return f"{names} 共 {len(js)} {unit}" if show_count and len(js) > 1 else names


def loss_text(l: _Loss | None) -> str:
    if not l:
        return ""
    out = []
    if l["fatal"]:
        out.append(f"续租会重启容器、清空本地盘，{_names(l['fatal'])} 要用的本地文件（{'、'.join(l['dirs'])}）会丢，这些任务会失败，"
                   "续租完先不恢复放行")
    if l.get("copy"):
        out.append(f"{_names(l['copy'])} 的本地文件会丢，共享盘有主副本，续租后放行前拷回来")
    if l["heal"]:
        out.append(f"{_names(l['heal'])} 的本地文件会丢，命令能自己补，续租后重新生成")
    return "；".join(out)


def check(hosts: list[dict], cfg: dict, t: float, reserve_fn: _Reserve = reserve, ovr: Override = _ovr, busy: Iterable[str] = ()) -> list[str]:
    """每轮全局采集后调用：到期前自动预备（S1 软截止控流 → S2 排空）；预备中的主机判断阶段与能否续租。给每台主机填 e["renew"] 与 e["auto_res"]
    （自动预备的时刻 at、这一期取消过不再自动预备 off；页面据此决定「取消预备」要不要先确认），返回要弹通知的消息。
    busy：正在做平台操作的主机（fleetops.busy()，调用方给）：不预备。每台主机的依赖与预备状态变了才写，在处理下一台前提交。"""
    try:
        batch = _RenewRound(cfg, t, reserve_fn, ovr, busy)
    except _StateError:
        return []
    # 先解析每台有效 lease_end，再按 lease_end 最早优先遍历（满足多机池 max_draining=1 最早到期者优先）
    ordered = sorted(hosts, key=lambda item: (item.get("lease_end") is None, item.get("lease_end") or 0.0, str(item.get("id") or "")))
    out: list[str] = []
    for e in ordered:
        try:
            out.extend(batch.check_host(e))
        except _StateError:
            e["renew"] = None
            break
    return out


class _RenewRound:
    """一轮检查共用配置与租期快照。每台主机都能看到前面主机刚做的排空决定。"""

    out: list[str]
    events: list[str]
    st: dict

    def __init__(self, cfg: dict, t: float, reserve_fn: _Reserve, ovr: Override, busy: Iterable[str]) -> None:
        from . import config as _CF
        from . import fleetboot as FB
        from . import fleetops as FO
        self.cfg, self.t, self.reserve_fn, self.ovr = cfg, t, reserve_fn, ovr
        self.FB, self.FO = FB, FO
        self.boot = FO.boot()
        with LOCK:
            self.revision, self.sig = -1, None
            self.refresh()
        # 本轮每台主机的原始记录。后续读到的状态用于同池错峰，不能取代判断采集归属的依据。
        self.initial = {k: self.st[k].copy() for k in _CONTAINER + _RESERVATION + ("loss",)}
        try:
            fcfg = F.conf()
        except Exception:  # noqa: BLE001 — 无 [fleet] 配置或格式异常时回退为空，不影响独立自用主机续租
            fcfg = None
        try:
            self.pool_map = list_pools()
        except ConfigError:
            self.pool_map = {}
        self.margin_s = drain_margin_s(fcfg)
        self.force_en = bool(fcfg and float(fcfg.get("force_renew_min", 30)) > 0)
        self.ar = FO.auto_renew_state()
        self.sess = FO.session(t, fcfg)
        self.logged_in = bool(self.sess.get("logged_in") and self.sess.get("state") != "expired")
        self.busy_set = {str(x) for x in (busy or ())}

        self.host_to_pool: dict[str, str] = {}
        for pid, pcfg in self.pool_map.items():
            for ph in pcfg.get("hosts") or ():
                self.host_to_pool[str(ph)] = str(pid)

        self.slot_by_hid: dict[str, dict] = {}
        if fcfg:
            for s in FB.slots(fcfg):
                shid = _CF.fleet_host_id(s) or str(s.get("id") or "")
                if shid and shid not in self.slot_by_hid:
                    self.slot_by_hid[shid] = s
        self.fcfg = fcfg

    def refresh(self) -> dict:
        """仅在 LOCK 内调用。版本识别进程内写入，签名识别其它写端替换文件。"""
        sig = _signature()
        if self.revision != _REVISION or self.sig != sig:
            self.st = state(strict=True)
            self.revision, self.sig = _REVISION, sig
        return self.st

    def check_host(self, e: dict) -> list[str]:
        """从核验到远端操作和提交持有同一把主机锁。取消先完成则只采依赖，后完成则能撤掉刚下的指令。"""
        hid = str(e["id"])
        with _host_lock(hid):
            with LOCK:
                self.refresh()
            same_container = _unchanged(hid, self.initial, self.st, _CONTAINER)
            same_res = _unchanged(hid, self.initial, self.st, _RESERVATION)
            self.before = {key: self.st[key].get(hid) for key in _RESERVATION + ("loss",)}
            self.wake: str | None = None
            self.out, self.events = [], []
            self._check_host(e, same_container, same_res)
            if not self.commit(hid):
                e["renew"] = self.st["res"].get(hid)
                return []
            for msg in self.events:
                _event(hid, msg)
            return self.out

    def commit(self, hid: str) -> bool:
        """本机仍在锁内，只写本机变更的字段，保留其它主机在网络等待期间的写入。"""
        pending = self.st
        changed = [key for key, old in self.before.items() if pending[key].get(hid) != old]
        if not changed:
            return True
        with LOCK:
            st = self.refresh()
            if st is not pending:  # 等指令期间有并发写入，已重新读盘。
                if not _unchanged(hid, pending, st, _CONTAINER) or any(st[k].get(hid) != old for k, old in self.before.items()):
                    return False  # 同机记录也已变化，旧采样不能撤掉新的保护。
                _merge_host(hid, pending, st, changed)
            if self.wake:
                _add_wake(st, hid, self.wake, round(self.t))
            _save(st, self)
            return True

    def _check_host(self, e: dict, same_container: bool, same_res: bool) -> None:
        """校正租期，检查自动预备，处理已挂起或已换租期的预备记录。"""
        st, t, fcfg, ar = self.st, self.t, self.fcfg, self.ar
        hid = str(e["id"])
        c, end = self.cfg.get(hid, {}), e.get("lease_end")
        sampled_end = end
        scm = is_scm_managed_host(c)
        slot_obj = self.slot_by_hid.get(hid)
        fid = str(c.get("fleet_server") or (e.get("platform") or {}).get("fleet_id") or (slot_obj.get("id") if slot_obj else "") or "")
        if not fid and scm and fcfg:
            fsrv = fleet_server_for_host(c, servers=fcfg.get("servers"))
            if fsrv is not None:
                fid = str(fsrv["id"])
        auto_h = c.get("lease_reserve_h", AUTO_H)
        b_rec: dict[str, Any] = {}
        boot_end: float | None = None
        if scm:
            b_rec = self.boot.get(hid) or (self.boot.get(fid) if fid else None) or {}
            b_created = b_rec.get("created")
            days = c.get("lease_days")
            if days is None and fcfg:
                days = fcfg.get("lease_days")
            boot_end = H.lease_end(parse_time(b_created), days, c.get("lease_until")) if (b_created or c.get("lease_until")) else None
            if boot_end and (end is None or boot_end > end):
                end = boot_end
                e["lease_end"] = boot_end
        k, at = st["kept"].get(hid), end - auto_h * 3600 if scm and end and auto_h else None
        off = bool(k and at and abs(k["end"] - end) < 600 and k["t"] >= at)      # 同一期、在自动预备时段里取消过
        done_rec = st["done"].get(hid)
        e["auto_res"] = {"at": round(at), "off": off} if at else None
        e["renew"] = st["res"].get(hid)
        # boot 的新租期能校正显示，不能把旧容器的采样变成新容器的依赖；调短 lease_days 时以最新配置算出的 boot_end 为准。
        ref_end = boot_end if boot_end else (done_rec.get("end") if done_rec else None)
        plat_jid = (e.get("platform") or {}).get("job_id")
        stale_job = bool(b_rec.get("job_id") and plat_jid and plat_jid != b_rec["job_id"])
        if not same_container or stale_job or (done_rec and (
                round(t) < done_rec["t"] or
                (sampled_end and ref_end and sampled_end < ref_end - 600))):
            return
        if scm and e.get("status") is not None and not e.get("lan_off") and self.initial["loss"].get(hid) == st["loss"].get(hid):
            loss = loss_of(e["status"])
            if loss is not None or hid in st["loss"]:
                st["loss"][hid] = loss
        grace = done_rec and done_rec.get("end") is None and t - done_rec["t"] < DONE_GRACE_S
        if not same_res:
            return
        lt = "；".join(x for x in (loss_text(st["loss"].get(hid)), F.lw_text(e.get("lw"))) if x)
        is_busy = hid in self.busy_set or (bool(fid) and fid in self.busy_set)
        # 新租期已可见，但 worker 还没恢复时，不能按换租期撤掉旧排空或提前唤醒。
        if slot_obj and self.FO._pending_service(slot_obj, self.boot.get(slot_obj["id"], {})):
            e["renew"] = st["res"].get(hid)
            return
        # 复用唯一实现 fleetops.slot_auto_renew_enabled 判定自动续租开关与归属算力池（#908）
        if slot_obj is not None and fcfg:
            auto_en, pid = self.FO.slot_auto_renew_enabled(slot_obj, fcfg, pool_map=self.pool_map, hosts_cfg=self.cfg)
        else:
            auto_en, pid = False, (self.host_to_pool.get(hid) if scm else None)
        skip_rec = (ar.get("skip") or {}).get(hid) or ((ar.get("skip") or {}).get(fid) if fid else None)
        is_skipped = bool(skip_rec and end and abs(float(skip_rec.get("lease_end") or 0) - float(end)) < 600)
        gentle_rec = self.FO._tried_mode(ar, fid or hid, end, "gentle") if end else None
        if gentle_rec is None and fid and fid != hid and end:
            gentle_rec = self.FO._tried_mode(ar, hid, end, "gentle")
        gentle_failed = bool(gentle_rec and gentle_rec.get("ok") is False)
        if (hid not in st["res"] and at and at <= t < cast(float, end) and not off and not grace
                and not e.get("error") and not is_busy and not is_skipped):    # 正在续租/本期不续的不预备；刚续租完且快照仍持旧租期的不预备
            try:
                if self.reserve_fn is reserve:
                    rmsg = reserve(hid, end, auto=True, ovr=self.ovr, drain_s=self.margin_s, _batch=self)
                else:
                    rmsg = self.reserve_fn(hid, end, auto=True)
                    # 外部预备函数自行落盘，后续合并以它提交的记录为准。
                    latest = state(strict=True)
                    _merge_host(hid, latest, st, _RESERVATION)
                    self.before.update({k: latest[k].get(hid) for k in _RESERVATION})
                self.out.append(i18n.notice("renew_reserve_wrap", severity="info", label=e["label"], msg=rmsg,
                                            tail=i18n.notice("renew_reserve_tail", note=lt) if lt else ""))
            except _StateError:
                raise
            except P.PlatformError as x:
                self.out.append(i18n.notice("renew_reserve_fail", label=e["label"], reason=x))
        r = st["res"].get(hid)
        if r is None:
            e["renew"] = None
            return
        if r.get("state") == "held":              # 续租完、本地文件已丢：等人处理后点「恢复放行」，绝不因换新租期自动解除
            e["renew"] = {**r, "stage": "held"}
            return
        r_margin = float(r.get("drain_s") or self.margin_s)
        old_end = r.get("end") or (r["deadline"] + r_margin if r.get("deadline") else None)
        if not boot_end and end and old_end and end < old_end - 600:
            return
        if end and old_end and end > old_end + 600:  # 已换新租期（如网页手动续租或历史竞态残留）：自动解除旧预备/drain 并唤醒实验会话
            if _release(hid, self.ovr) == 0:
                self.wake = f"{e['label']} 已换新租期（约到 {fmt_time(end)}），旧预备续租已自动解除、可恢复安排任务"
                st["res"].pop(hid, None)
                self.events.append(f"{e['label']} 已换新租期（约到 {fmt_time(end)}），自动解除旧预备续租")
                e["renew"] = None
                return
        self._check_reservation(e, hid, fid, end, lt, dict(r), r_margin, is_busy, auto_en, pid, is_skipped, gentle_failed)

    def _check_reservation(self, e: dict, hid: str, fid: str, end: float | None, lt: str, r: dict, r_margin: float,
                           is_busy: bool, auto_en: bool, pid: str | None, is_skipped: bool, gentle_failed: bool) -> None:
        """依次核对任务、同池排空与续租阶段，记录状态变化并在首次就绪时通知。"""
        st, t, ar = self.st, self.t, self.ar
        dl = r.get("deadline")
        loss_cur = st["loss"].get(hid)
        has_fatal = bool(loss_cur and loss_cur.get("fatal"))
        sts = e.get("status") or {}
        # 暂停占位（等人删标记才退出）不算在跑：不等它，续租打断了也只是重开后接着停（同借卡的跑完就还）
        run, wait = [j for j in sts.get("running", []) if not j.get("hold")], sts.get("waiting", [])
        names = [j.get("name") for j in run]
        # late 中每条任务都有预计结束时刻，且已设置截止时刻。
        late = [j for j in run if dl and eta_of(j) and cast(float, eta_of(j)) > dl]
        late_meta = [{"name": j.get("name"), "eta": round(cast(float, eta_of(j)))} for j in late]
        gs_rec = (ar.get("grace_stop") or {}).get(hid) or ((ar.get("grace_stop") or {}).get(fid) if fid else None)
        gs_active = bool(gs_rec and end and abs(float(gs_rec.get("lease_end") or 0) - float(end)) < 600 and gs_rec.get("jobs"))
        ext_busy = False
        if e.get("status") is not None:
            pst, _ = self.FB.worker_probe_state(e)
            ext_busy = pst == "unknown"
        # 复用唯一实现 fleetops.pool_draining_hosts（同时覆盖异 ID 升格机的 sid/hid 与本轮刚进入 drain 的主机）
        other_dr = [
            x for x in self.FO.pool_draining_hosts(pid, renew_st=st, busy_ids=self.busy_set, pool_map=self.pool_map, hosts_cfg=self.cfg, cfg=self.fcfg)
            if x != hid
        ] if pid else []
        # 统一不变式（C_unlock ∩ C_lock == ∅）：在 t < dl 时空卡须停留在 deadline 不进入 ready=True/不锁 drain 的全部条件
        defer_idle_in_dl = bool(
            dl and t < dl and (
                is_skipped
                or (pid and other_dr)
                or (auto_en and (has_fatal or not self.logged_in or gentle_failed))
            )
        )
        r = self._reconcile_early_drain(r, hid, end, dl, r_margin, is_busy, defer_idle_in_dl, auto_en, run, ext_busy, gs_active)
        hard_drain = False
        stage = r.get("stage") or ("draining" if r.get("mode") == "drain" else "deadline")
        if e.get("status") is None:
            why, ready = "读不到主机状态", r["state"] == "ready"
        elif not run and not ext_busy and (r.get("mode") != "deadline" or all(_held(w) for w in wait)):
            why, ready, stage = self._idle_stage(r, dl, is_skipped, pid, other_dr, auto_en, has_fatal, loss_cur, gentle_failed)
        elif dl and t >= dl:
            if r.get("auto") and auto_en and not is_skipped:
                # S2 硬排空点（T - drain_h）：临期红线豁免 max_draining=1，立即下 drain 锁新任务并等在跑完
                hard_drain = True
                if self.logged_in and self.force_en:
                    stage = "grace_stop" if gs_active else "draining"
                    if gs_active:
                        why = f"已向可中断任务发优雅停，等待 {'、'.join(names)} 退出"
                    else:
                        why = f"离到期不到 {_fmt_margin_h(r_margin)}，已硬排空等待 {'、'.join(names)} 跑完（不再放新）"
                    ready = False
                else:
                    why = f"离到期不到 {_fmt_margin_h(r_margin)}，不再等 {'、'.join(names)} 跑完：续租会中断它们"
                    ready, stage = True, "ready"
            else:
                why = f"离到期不到 {_fmt_margin_h(r_margin)}，不再等 {'、'.join(names)} 跑完：续租会中断它们"
                ready, stage = True, "ready"
        elif late:
            if r.get("mode") == "deadline" and r.get("auto") and auto_en and not is_skipped:
                # S1 软截止控流（#908）：单卡超长任务仅记录并提示预警，绝不提前整机 drain，让其余空卡继续跑短任务
                late_desc = "、".join(f"{j.get('name')} 预计 {fmt_time(cast(float, eta_of(j)), date=False)} 跑完" for j in late)
                why = f"截止 {fmt_time(cast(float, dl))} 前跑得完的照常放行（超长任务 {late_desc}，晚于截止）"
                ready, stage = False, "deadline"
                if not r.get("late_warned"):
                    self.events.append(f"{e['label']} 软截止控流预警：{late_desc}，晚于截止 {fmt_time(cast(float, dl))}（其余空卡照常接短任务）")
                    r["late_warned"] = True
            else:
                why = ("、".join(f"{j.get('name')} 预计 {fmt_time(cast(float, eta_of(j)), date=False)} 跑完" for j in late)
                       + f"，晚于截止（到期前 {_fmt_margin_h(r_margin)}），等不了：续租会中断" + ("它" if len(late) == 1 else "它们"))
                ready, stage = True, "ready"
        elif r.get("mode") == "deadline":
            why, ready, stage = f"截止 {fmt_time(cast(float, dl))} 前跑得完的照常放行", False, "deadline"
        else:
            why = f"已发优雅停，等待 {'、'.join(names)} 退出" if (gs_active and names) else "等正在跑的跑完"
            ready, stage = False, ("grace_stop" if gs_active else "draining")
        # 硬排空和空闲就绪共用一次指令。失败时保留软截止，下轮可重试，不能误报已排空。
        if r.get("mode") == "deadline" and (hard_drain or ready):
            if self.ovr("add", "drain", hid, end + EXTRA_S if end else None) == 0:
                reason = ("idle_fast" if auto_en and not is_skipped else "manual_ready") if dl and t < dl else "deadline_reached"
                r.update(mode="drain", drain_reason=reason)
            else:
                why, ready, stage = "排空指令下发失败，仍按软截止控流", False, "deadline"
        if is_busy:
            stage = "renewing"
        if ready and r["state"] != "ready":
            msg = (f"{e['label']} 可以续租了：{why}" + (f"（{fmt_time(end)} 到期）" if end else "")
                   + (f"；{lt}" if lt else ""))
            self.out.append(msg)
            self.events.append(msg)
        now_upd = {"state": "ready" if ready else "waiting", "stage": stage, "why": why,
                   "interrupt": names if ready else [], "late": late_meta}
        r.update(now_upd)
        st["res"][hid] = r
        e["renew"] = dict(r)
        # 仅投影本轮有效策略。自动预备也可能发生在关闭自动续租的主机上。
        if r.get("auto") and auto_en and not is_skipped and dl and end:
            e["renew"]["forecast_window"] = [dl, end]

    def _reconcile_early_drain(self, r: dict, hid: str, end: float | None, dl: float | None, r_margin: float,
                               is_busy: bool, defer_idle_in_dl: bool, auto_en: bool, run: list[dict],
                               ext_busy: bool, gs_active: bool) -> dict:
        t = self.t
        # 提前锁的 drain（idle_fast / 未实际发出的 grace_stop）在 t < dl 的安全收敛：
        # 1) idle_fast 命中 defer_idle_in_dl → 撤回 deadline，与下方空卡分支互斥零乒乓；中途关自动续租空卡原地转 manual_ready；
        # 2) grace_stop 若未到硬排空且无实际已发优雅停任务（如崩溃残留/全跳过/本期不续/关开关）→ 撤回 deadline 防提前数小时锁死空卡。
        reason = r.get("drain_reason")
        if r.get("mode") != "drain" or not dl or t >= dl or is_busy:
            return r
        if reason == "idle_fast":
            unlock = defer_idle_in_dl or (not auto_en and (run or ext_busy))
        elif reason == "grace_stop" and not gs_active:
            unlock = defer_idle_in_dl or run or ext_busy
        else:
            return r
        if not unlock:
            r["drain_reason"] = "idle_fast" if auto_en else "manual_ready"
        elif unlock_idle_drain(hid, end, ovr=self.ovr, drain_s=r_margin, t=t, reasons=(reason,), _batch=self):
            r = self.st["res"][hid]
        return r

    def _idle_stage(self, r: dict, dl: float | None, is_skipped: bool, pid: str | None, other_dr: list[str],
                    auto_en: bool, has_fatal: bool, loss_cur: _Loss | None, gentle_failed: bool) -> tuple[str, bool, str]:
        """空闲时依次核对本期跳过、同池错峰、本地文件依赖和平台登录状态。"""
        t = self.t
        if r.get("mode") == "deadline" and dl and t < dl and is_skipped:
            why = "已标「本期不续」，保持软截止控流（不锁排空）"
            ready, stage = False, "deadline"
        elif r.get("mode") == "deadline" and dl and t < dl and pid and other_dr:
            why = f"同池 {'、'.join(other_dr)} 正在排空/续租，错峰等待中"
            ready, stage = False, "deadline"
        elif r.get("mode") == "deadline" and auto_en and has_fatal:
            why = f"存在不可自愈本地文件依赖（{_names(cast('_Loss', loss_cur)['fatal'])}），需人工处理后再续租"
            ready, stage = False, "deadline"
        elif r.get("mode") == "deadline" and auto_en and dl and t < dl and (not self.logged_in or gentle_failed):
            why = (
                "主机空闲，本期温和自动续租已失败并暂停，保持到期前拦新（可手动续租或待排空）"
                if gentle_failed else (
                    "主机空闲，平台自动续登已暂停，请在看板排查后点「重新连接」"
                    if self.sess.get("tripped") else "主机空闲，平台登录态失效，请等待自动续登或在看板点「重新连接」"
                )
            )
            ready, stage = False, "deadline"
        else:
            why, ready, stage = "正在跑的都跑完了，保活已接手", True, "ready"
        return why, ready, stage


# ---------- 续租 ----------
# 平台上的那几步（登录或沿用登录、核对作业、克隆、停旧作业、提交新作业、等运行、等 ssh）与组内服务器共用 fleetops.run_renew；
# 这里只管自用主机特有的：开始前记下本地文件依赖，ssh 连上后挡住或放行、拉起 worker。
def _start_worker(hid: str) -> tuple[int, str]:
    """拉起这台的 worker：返回 (退出码, 输出)，输出进续租事件的 detail。"""
    return run_out("start", hid, [])


def _protected_loss(old: dict | None, latest: dict | None) -> dict | None:
    """未结清的不可自愈依赖只能补充，不能被新容器的空扫描冲掉。"""
    if not old or not old.get("fatal"):
        return latest
    if not latest or not latest.get("fatal"):
        return old
    return {**latest, **{key: list(dict.fromkeys(old.get(key, []) + latest.get(key, []))) for key in ("fatal", "dirs")}}


@_serialized
def begin(hid: str, job: dict | None = None) -> dict | None:
    """停旧前冻结依赖。仅新建者拿到撤销凭据，重开和继续保留未结清的冻结。"""
    def put(st: dict) -> dict | None:
        prior = st["renewing"].get(hid)
        if prior:
            prior["loss"] = _protected_loss(prior.get("loss"), st["loss"].get(hid))
            return None
        rec = {"t": time.time(), "loss": st["loss"].get(hid)}
        if job:
            rec.update(job_id=job["id"], created=job.get("createTime"))
        st["renewing"][hid] = rec
        return rec
    return _update(put)


def _same_job(rec: dict, job: dict) -> bool:
    return (rec.get("job_id") is not None and rec["job_id"] == job.get("id")
            and rec.get("created") == job.get("createTime"))


@_serialized
def confirm_running(hid: str, job: dict) -> None:
    """平台按作业名、池、端口核对后确认原作业还在运行，合入期间新发现的依赖。"""
    prior = state(strict=True)["renewing"].get(hid)
    if prior and _same_job(prior, job):
        begin(hid, job)


@_serialized
def abort(hid: str, created: dict) -> None:
    """平台明确拒绝本次停旧，撤销本次创建且仍未变化的冻结。"""
    def undo(st: dict) -> None:
        if st["renewing"].get(hid) == created:
            del st["renewing"][hid]
    _update(undo)


@_serialized
def after(hid: str, label: str, lease_end: float | None,
          start_worker: Callable[[str], tuple[int, str]] = _start_worker, ovr: Override = _ovr, t: float | None = None) -> str:
    """新容器 ssh 已连上：本地文件已丢的先挡住，再拉起 worker；预备过的撤掉指令恢复放行。返回说明，worker 拉不起来就报错。"""
    loss = (state(strict=True)["renewing"].get(hid) or {}).get("loss") or {}
    notes = []
    if loss.get("fatal"):                     # 先挡住再拉 worker：这些任务要的本地文件已随容器重启清空
        if ovr("add", "drain", hid, lease_end + EXTRA_S if lease_end else None):
            raise P.PlatformError("无法下发 drain，暂不拉起 worker，请检查不可自愈的本地依赖")
        why = (f"{_names(loss['fatal'])} 要用的本地文件（{'、'.join(loss['dirs'])}）已随容器重启清空，worker 保持不放行；"
               "补好文件或改好清单后点「恢复放行」")
        _update(lambda st: st["res"].__setitem__(hid, {"t": time.time(), "auto": False, "mode": "drain", "state": "held",
                                                        "why": why, "loss": loss}))
    rc, out = start_worker(hid)
    if rc:
        raise P.PlatformError(f"worker 拉起失败（退出码 {rc}）")
    notes.append(i18n.notice("worker_started"))
    drop_res = False
    if loss.get("fatal"):
        notes.append(i18n.notice("worker_held", jobs=_names(loss["fatal"])))
    elif (reservation := state(strict=True)["res"].get(hid)) is not None:
        if reservation.get("state") == "held":
            raise P.PlatformError("启动期间主机进入保持不放行状态，请核对本地依赖后继续恢复")
        rc = _release(hid, ovr)
        if rc:
            raise P.PlatformError(f"worker 已拉起，解除预备失败（退出码 {rc}）")
        notes.append(i18n.notice("worker_ready"))
        drop_res = True
    now = round(t if t is not None else time.time())
    ready_wake = not loss.get("fatal")
    wake_msg = (f"{label} 续租已完成" + (f"（新租期约到 {fmt_time(lease_end)}）" if lease_end else "")
                + "，预备已解除、worker 已恢复可用，可恢复安排任务")

    def finish(st: dict[str, Any]) -> None:
        if drop_res:
            st["res"].pop(hid, None)
        st["renewing"].pop(hid, None)
        st["loss"].pop(hid, None)
        st["done"][hid] = {"t": now, "end": round(lease_end) if lease_end else None}
        if ready_wake:
            _add_wake(st, hid, wake_msg, now)
    _update(finish)
    msg = f"{label} 续租完成" + (f"，新租期约到 {fmt_time(lease_end)}" if lease_end else "") + f"：{'；'.join(notes)}"
    _event(hid, msg, out.strip()[-400:])
    return i18n.notice_parts(notes)
