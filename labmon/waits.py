"""labmon wait 在看板服务这边的判定（#162：以前在命令行进程里读本机文件，现在由 POST /api/wait 在服务端做，逻辑不变）。

- wait_check：读一次项目快照与全局快照的 wake，返回新告警；“报过没有”记在项目输出目录的 .labmon/wait_state.json（同一项目几个会话共用这一份）。
- JobWatch：labmon wait --job 等某些任务跑完（#135）；内部状态（开始等的时刻、见过它在跑、确认了几份快照……）由 state() 交给客户端、restore() 带回，
  服务端不记会话。
- wait：长轮询（#157 方案 C）：有新告警、或等的任务都有了结果就回，否则最多挂 HOLD_MAX 秒；挂着时只在相关文件变了、或离上次判过 POLL_S 秒时再判。
  同时挂着的封顶 SLOTS 个（多了抛 Busy，接口回 503、客户端退避），一个普通账号封顶 ACCOUNT_SLOTS 个（多了抛 AccountBusy，回 429，#18）。请求号 rid：同一个号 RID_KEEP_S 秒内再来回上次那份（回话丢在半路时客户端带同一个号重试，
  已记成报过的告警不会漏）。
- 一个项目只让一个会话等（#142，_claim）：客户端带会话标识，wait_state.json 的 holder 记着此刻等的会话；其他会话收到 409，不领告警、不触发推送，换会话用 --take。
  同一会话内只留一个普通 wait（#165，不带 --job 的带实例标识 wid）：新普通 wait 直接接替，旧的下一轮回 409、不领告警；wait --job 可并存。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
import copy
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict, cast

from . import plan_view as PV
from .i18n import notice
from . import caps as CP
from . import deploy as DP
from . import ephemeral as EP
from . import failures as F
from . import projects as PJ
from . import store as DB
from . import util
from .config import ConfigError, STALE_S, fmt_dur, fmt_time, shared_mounts, stale_limit
from .probe import par_dead_dep_stall
from .state import cached_json, file_sig, load_json, load_json_strict, save_json, snapshot, state_dir
from .store import USAGE_KEEP_S
from .worker.common import DEPS_ANY_CAP
from .worker.pure import CRASH_PREFIX, DEAD_DEPS, DEP_STALE_S, PAR_WIN_DEADLOCK_MARK, clean_dep_lane, cycle_wake_key, dedup_lane_replicas, job_key, lane_authority_rank, lane_file_key, peer_dep_view, pick_newer_pending, terminal_supersedes  # noqa: F401 — 与 worker 共用唯一实现

_JobKey = tuple[str, str]
_JobStatus = Literal["running", "queued", "blocked", "done", "failed", "missing", "unknown"]
_UsageRow = tuple[str, DB.JsonRow]
_Alerts = dict[str, str]


class _JobCore(TypedDict):
    st: _JobStatus
    host: str | None
    t1: float | None
    eta: float | None
    job: DB.JsonRow | None
    lane: DB.JsonRow | None
    row: _UsageRow | None
    blocked_why: str | None
    returned: bool


class JobState(TypedDict):
    job_id: NotRequired[int]
    attempt_id: NotRequired[str]
    drive_result: NotRequired[dict[str, Any]]
    st: _JobStatus | Literal["voided"]
    text: str


class _WatchedJob(JobState):
    final: bool


class _NamedJob(_WatchedJob):
    name: str


class WatchState(TypedDict):
    attempt_id: NotRequired[dict[str, str]]
    t0: float
    live: list[str]
    live_g: dict[str, float]
    streak: dict[str, list[str | list[float]]]
    final: dict[str, JobState]
    voids0: list[str] | None
    void_keys: list[str]


class WaitResult(TypedDict):
    new: _Alerts
    notes: NotRequired[_Alerts]
    jobs: list[_NamedJob]
    watch: WatchState | None
    done: bool


class _LiveWorker(TypedDict):
    age: float
    st_t: float
    stale: bool
    plan_version: NotRequired[str]
    plan_ends: dict[_JobKey, float | None]
    todo: list[DB.JsonRow]
    home: tuple[str, str]
    deps_typed: bool
    shared_roots: list[str]


class _Dependency(TypedDict):
    plan_version: NotRequired[str]
    attempt_id: NotRequired[str]
    st: Literal["pending", "done", "failed"]
    host: str
    home: tuple[str, str]
    t1: float | None
    eta: float | None
    held: str | None
    st_t: float | None
    from_snap: bool


class DependencySnapshot(TypedDict):
    t: float
    jobs: dict[_JobKey, _Dependency]
    lanes: list[DB.JsonRow]


JOB_CONFIRM = 2       # wait --job：没见过它在跑、排队就已结束、找不到、不会再跑的，要连着这么多份开始等之后写出的快照都这样才报（#135）
LIVE_SLACK_S = 600    # wait --job 见过它在跑或排队后，早于那份快照这么久以上结束的用量记录才算以前跑的（#614）：generated 是整轮采集结束时刻，记录的 t 是那台容器的时钟，留一轮采集与几分钟时钟差
JOB_BAD_RC = 4        # wait --job 都有了结果、但不全是成功（失败、作废、找不到、不会再跑）的退出码；1 是新告警，2、3 已被参数错、配置错占着
HOLD_MAX = 25         # 长轮询一次最多挂这么久（秒）：小于 TX 上 nginx 的 proxy_read_timeout（60 秒）
POLL_S = 30           # 挂着时文件没变也至少这么久再判一次（collector_stale 按时间判，同以前每 30 秒读一次）
SLOTS = 32            # 同时挂着的长轮询最多几个：每个占一个处理线程
ACCOUNT_SLOTS = 8     # 一个普通账号同时最多挂几个（#18）：一个人占不满 SLOTS，别人照样能等；管理员只受 SLOTS 限
RID_KEEP_S = 120      # 请求号记多久
REWAKE_S = 6 * 3600   # 报过的告警消失后这么久内再出现不再叫醒（#88：门槛两侧来回、清单回池重新计时、主机掉线又回来，会话不用再读一遍）；
                      # 同一处的第二件事靠 key 带“这一次”（开跑时刻、PID、归还时刻、借用起点、指令时刻、这一段的起点，#129）分开，不在这里另判
EACH_TIME = (F.PREFIX,)      # 每次出现都是新的一次、不受 REWAKE_S 挡：删了 .failed 重跑又失败，会话要再处理
WAIT_GONE_S = 15 * 60         # 曾挂过 wait 但这么久无活跃监听：项目页显示温和「未挂会话」灰标（#1146）；等这个项目的会话这么久没来就让出（#142）
WAIT_ALERT_GRACE_S = 3 * 60   # 告警升级宽限（#1146）：无在途长轮询且 max(wait_t, started) 满此宽限，未领走的会话告警（含 no_work）立即升级提醒项目主人
OLD_WID_MAX = 32              # 同一会话里已被新普通 wait 接替的旧实例标识最多留这么多条（#165）


def _recover_snapshot(sf: Path, st: dict, *, remember: bool = False) -> bool:
    """中断后先按实际落盘的完整快照对账，再接受新回执或按成员权限投影。"""
    pending = st.pop("failure_pending", False)
    if not pending and not (remember and F.needs_evidence(st)):
        return False
    previous = load_json_strict(sf.parent.parent / "snapshot.json", {})
    if pending:
        F.reconcile(st, previous)
        return True
    return F.remember(st, previous)


def reset_retried(out: Path, result: dict) -> None:
    """按清单锁内实际重跑的目标和序号作废旧回执，晚到的操作不覆盖新观测。"""
    sf = state_file(out)
    with PJ._reg_locked():
        st = load_json_strict(sf, {})
        recovered = _recover_snapshot(sf, st, remember=True)
        if F.retried(st, result) or recovered:
            save_json(sf, st)


def reconcile_snapshot(out: Path, st: dict, snap: dict, *, prune: bool) -> bool:
    """升级预判与正式发布读取相同的迁移证据。旧文件不可读时禁止覆盖。"""
    recovered = _recover_snapshot(state_file(out), st, remember=True)
    # 两文件不能同时替换。变更前保留旧证据和未完成标志，恢复时以实际落盘快照为准。
    before = copy.deepcopy(st) if prune else None
    changed = F.reconcile(st, snap, prune=prune)
    if before is not None and changed:
        save_json(state_file(out), dict(before, failure_pending=True))
    return changed or recovered


def publish_snapshot(out: Path, snap: dict) -> tuple | None:
    """与 wait 占用同一登记锁。发布失败保留旧账，发布成功才允许按完整快照清账。"""
    sf = state_file(out)
    with PJ._reg_locked():
        st = load_json_strict(sf, {})
        path = out / "snapshot.json"
        changed = reconcile_snapshot(out, st, snap, prune=True)
        # 构建与发布之间仍可能有会话完成领取，以锁内最终账本纠正升级。
        corrected = False
        for a in snap.get("alerts", []):
            if a.get("wait_escalated") and a["key"].startswith(F.PREFIX) and alert_delivered(st, a["key"], util.now()):
                a["to"] = "agent"
                a.pop("wait_escalated")
                a.pop("page", None)
                corrected = True
        if corrected:
            from . import collect
            # 仅锁内修正过告警时刷新摘要，大列表沿用锁外已算好的版本。
            collect.project_revisions(snap, base=dict(snap, alerts=None))
        save_json(path, snap)
        if changed:
            save_json(sf, st)
        return file_sig(path)


def alert_delivered(st: Mapping[str, Any], key: str, t: float) -> bool:
    """这条告警是否已被 wait 领走（仍在 reported 中，或非 EACH_TIME 且仍在 REWAKE_S 静默期内；与 _new_alerts 同一口径）。"""
    if F.obsolete(st, key) or F.canonical(st, key) in (st.get("reported") or ()):
        return True
    if key.startswith(EACH_TIME):
        return False
    last_t = (st.get("last") or {}).get(key)
    return isinstance(last_t, (int, float)) and not isinstance(last_t, bool) and t - last_t < REWAKE_S


def _new_alerts(sf: Path, current: _Alerts, t: float | None = None, *, commit: bool = True, snap: Mapping[str, Any] | None = None,
                stored_lanes: set[str] | None = None) -> list[str]:
    """与已报的告警比，返回新出现的 key 并记账（wait_state.json：reported 是此刻还在、报过的；last 是报过的各 key 最后一次在场的时刻）。
    条件消失的告警从 reported 去掉，REWAKE_S 内再出现（last 里还在）不再报、照样记成报过；过了 REWAKE_S 再出现才再报（#88）。EACH_TIME 的消失再出现照报。
    commit=False 且存在新告警时仅推进 wait_t，暂不写入 reported/last，待 HTTP 响应写出成功后再由 commit_delivery 提交（#1146）。"""
    t = util.now() if t is None else t
    st = load_json_strict(sf, {})
    _recover_snapshot(sf, st)
    if snap is not None:
        F.reconcile(st, snap, stored_lanes=stored_lanes)
    current = {k: v for k, v in current.items() if not F.obsolete(st, k)}
    new = [k for k in current if not alert_delivered(st, k, t)]
    if not commit and new:
        save_json(sf, {**st, "t": t, "wait_t": t})
        return new
    last = {k: v for k, v in (st.get("last") or {}).items() if t - v < REWAKE_S}
    keep = {k for k in st.get("reported", []) if k.startswith(EACH_TIME)}
    keep.update(k for k in current if not k.startswith(EACH_TIME))
    keep.update(F.receipts(st, new, "reported"))
    last.update({k: t for k in keep if not k.startswith(EACH_TIME)})
    upd = {**st, "reported": sorted(keep), "last": last, "t": t, "wait_t": t}     # wait_t 只在这里写（wait_check 判一次）：gone_since / unattached_since 看它；holder（_claim）照留
    pnw = upd.get("pending_no_work")
    if isinstance(pnw, dict) and pnw.get("key") in keep:
        upd.pop("pending_no_work", None)
    save_json(sf, upd)
    return new


def commit_delivery(
    pid: str,
    sf: Path,
    delivered: Iterable[str],
    current_keys: Iterable[str] | None = None,
    *,
    rid: str | None = None,
    result: WaitResult | None = None,
    t: float | None = None,
) -> None:
    """在 /api/wait 响应成功写出 socket 后提交已送达的告警记账与 RID 缓存（#1146），防写出失败/断连提前消费导致永久漏收。"""
    t = util.now() if t is None else t
    deliv = {str(k) for k in delivered if k}
    with PJ._reg_locked():
        st = load_json_strict(sf, {})
        _recover_snapshot(sf, st)
        last = {k: v for k, v in (st.get("last") or {}).items() if t - v < REWAKE_S}
        # 回执只确认本次送出的事件。是否消失由 reconcile 在读取完整快照时判定。
        deliv = F.receipts(st, deliv, "reported")
        rep = set(st.get("reported", []))
        if current_keys is not None:
            rep = {k for k in rep if k.startswith(("page:", *EACH_TIME))}
            rep.update(k for k in current_keys if k and not k.startswith(EACH_TIME))
        keep = rep | deliv
        last.update({k: t for k in keep if not k.startswith(EACH_TIME)})
        upd = {**st, "reported": sorted(keep), "last": last, "t": t, "wait_t": t}
        pnw = upd.get("pending_no_work")
        if isinstance(pnw, dict) and pnw.get("key") in keep:
            upd.pop("pending_no_work", None)
        save_json(sf, upd)
        if rid and result is not None:
            with _RID_LOCK:
                _RIDS[rid] = (t, result)


def state_file(out: Path) -> Path:
    """“报过没有”与最后一次来等的时刻（wait_t；t 是记账的时刻，labmon check 也会改）记在这里：项目输出目录的 .labmon/wait_state.json，同一项目几个会话共用。"""
    return out / ".labmon" / "wait_state.json"


def is_active(pid: str) -> bool:
    """当前看板进程内是否有针对 pid 的在途 labmon wait 长轮询。"""
    with _RID_LOCK:
        return _ACTIVE.get(pid, 0) > 0


def read_wait_snapshot(pid: str, out: Path) -> tuple[dict[str, Any], bool]:
    """在统一锁序（PJ._reg_locked -> _RID_LOCK）下原子读取项目 wait_state.json 与当前活跃长轮询状态（#1146）。"""
    with PJ._reg_locked():
        st = load_json_strict(state_file(out), {})
        active = is_active(pid)
    return st, active


def sync_collect_state(
    pid: str,
    out: Path,
    *,
    no_work_alert: Mapping[str, Any] | None,
    no_work_since: float | None,
    no_work_wake_s: float,
    t: float,
) -> tuple[dict[str, Any], bool]:
    """采集构建时只维护上一批跑空提醒，失败记录等快照发布成功后再同步。"""
    sf = state_file(out)
    with PJ._reg_locked():
        st = load_json_strict(sf, {})
        active = is_active(pid)
        changed = False
        has_wait_hist = isinstance(st.get("wait_t"), (int, float)) and not isinstance(st.get("wait_t"), bool)
        pnw = st.get("pending_no_work")
        if pnw is not None:
            pnw_key = str(pnw.get("key") or "") if isinstance(pnw, dict) else ""
            pnw_since = pnw.get("since") if isinstance(pnw, dict) else None
            if (not has_wait_hist or not pnw_key
                    or not isinstance(pnw_since, (int, float)) or isinstance(pnw_since, bool)
                    or alert_delivered(st, pnw_key, t) or t - float(pnw_since) >= no_work_wake_s):
                st.pop("pending_no_work", None)
                changed = True
        if has_wait_hist and no_work_alert is not None and no_work_since is not None:
            nwk = str(no_work_alert.get("key") or "")
            if nwk and not alert_delivered(st, nwk, t):
                want = {"key": nwk, "since": float(no_work_since), "msg": str(no_work_alert.get("msg") or "")}
                if st.get("pending_no_work") != want:
                    st["pending_no_work"] = want
                    changed = True
        if changed:
            save_json(sf, st)
    return st, active


def ack_pending_no_work(
    pid: str,
    out: Path,
    key: str = "",
    *,
    who: str = "",
    t: float | None = None,
) -> str:
    """用户一键确认收起已升级的 no_work:* 完工提醒（唯一实现）。

    在登记锁内：
    - 仅接受 no_work:* 前缀（空串时自动匹配当前 pending_no_work.key 或 snapshot.json 中已升级的 no_work:*）；
    - 清除 pending_no_work、escalated_pushed（及 escalated_blocked）中的对应 key；
    - 登记进 reported 与 last（保证同一 key 在后续采集里 alert_delivered 为真不反弹，且不触碰 wait_t / holder）；
    - 同步从 out/snapshot.json 的 alerts 中剔除该条告警以便前端刷新立刻不见。
    返回实际确认的 key（空串表示无待确认项）。"""
    del pid, who
    req_key = (key or "").strip()
    if req_key and not req_key.startswith("no_work:"):
        raise ValueError("仅支持确认 no_work:* 完工提醒")
    t = util.now() if t is None else t
    sf = state_file(out)
    snap_path = out / "snapshot.json"
    with PJ._reg_locked():
        st = load_json_strict(sf, {})
        snap = load_json_strict(snap_path, None) if snap_path.is_file() else None
        acked_key = req_key
        if not acked_key:
            pnw = st.get("pending_no_work")
            pnw_key = str(pnw.get("key") or "") if isinstance(pnw, dict) else ""
            if pnw_key.startswith("no_work:"):
                acked_key = pnw_key
            elif isinstance(snap, dict):
                for a in snap.get("alerts") or ():
                    if (
                        isinstance(a, dict)
                        and str(a.get("key") or "").startswith("no_work:")
                        and a.get("wait_escalated") is True
                    ):
                        acked_key = str(a["key"])
                        break
        if not acked_key:
            return ""
        pnw = st.get("pending_no_work")
        if not req_key or not isinstance(pnw, dict) or pnw.get("key") == acked_key:
            st.pop("pending_no_work", None)
        esc = st.get("escalated_pushed")
        if isinstance(esc, dict):
            esc.pop(acked_key, None)
            if not esc:
                st.pop("escalated_pushed", None)
        _forget_blocked(st, {acked_key})
        rep = set(st.get("reported", []))
        rep.add(acked_key)
        st["reported"] = sorted(rep)
        last = {
            k: v for k, v in (st.get("last") or {}).items()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and t - float(v) < REWAKE_S
        }
        last[acked_key] = float(t)
        st["last"] = last
        save_json(sf, st)
        if isinstance(snap, dict) and isinstance(snap.get("alerts"), list):
            kept = [a for a in snap["alerts"] if not (isinstance(a, dict) and a.get("key") == acked_key)]
            if len(kept) != len(snap["alerts"]):
                save_json(snap_path, {**snap, "alerts": kept})
    return acked_key


def blocked_versions(st: Mapping[str, Any]) -> dict[str, str]:
    """旧列表没有配置版本，下一次在场时重新核实。存量项目和备份迁完后可删列表转换。"""
    raw = st.get("escalated_blocked", {})
    return dict(raw) if isinstance(raw, dict) else dict.fromkeys(raw, "")


def _forget_blocked(st: dict, keys: set[str]) -> None:
    versions = blocked_versions(st)
    for key in keys:
        versions.pop(key, None)
    if versions:
        st["escalated_blocked"] = versions
    else:
        st.pop("escalated_blocked", None)


def load_escalated_pushed(st: Mapping[str, Any], t: float, keep_s: float) -> dict[str, float]:
    """保留时窗内的发送回执和仍在场的拦截回执。"""
    raw = st.get("escalated_pushed")
    if not isinstance(raw, Mapping):
        return {}
    blocked = blocked_versions(st)
    return {
        str(k): float(v) for k, v in raw.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and (float(v) > t - keep_s or k in blocked)
    }


def record_escalated_pushed(pid: str, out: Path, keys: Iterable[str], t: float, keep_s: float, *,
                            blocked: str | None = None, absent: set[str] | None = None) -> None:
    """拦截回执随告警消失清除。已发送的升级与租期回执沿用时间窗口。"""
    ks = [str(k) for k in keys if k]
    if not ks and not absent:
        return
    sf = state_file(out)
    with PJ._reg_locked():
        st = load_json_strict(sf, {})
        _recover_snapshot(sf, st)
        kept = load_escalated_pushed(st, t, keep_s)
        st["escalated_pushed"] = kept
        expired = (absent or set()) & blocked_versions(st).keys()
        for key in expired:
            kept.pop(key, None)
        accepted = F.receipts(st, ks, "escalated_pushed")
        _forget_blocked(st, expired | accepted)
        if blocked is not None and accepted:
            st.setdefault("escalated_blocked", {}).update(dict.fromkeys(accepted, blocked))
        kept.update(dict.fromkeys(accepted, float(t)))
        save_json(sf, st)


def gone_since(
    out: Path,
    t: float | None = None,
    *,
    pid: str | None = None,
    grace_s: float = WAIT_GONE_S,
    st: Mapping[str, Any] | None = None,
    active: bool | None = None,
) -> float | None:
    """判定该项目的 labmon wait 是否已超过 grace_s 无活跃监听：返回最后一次来等的时刻 wait_t，仍在听、未满宽限、从未挂过 wait 或非看板服务时返回 None。
    - 仅在看板服务里判（deploy.RUNNING 的 started：labmon collect 命令行没有）；
    - 若 pid 当前进程内有在途 wait 长轮询（active 或 is_active），直接判活跃返回 None；
    - 只认 wait_t：t 是记账的时刻，labmon check 列出页面改动时也会改（check_told），不是 wait 来过的证据；从未挂过 wait 的纯手工项目不算；
    - 看板刚重启时从启动时刻起算（max(wait_t, started)），等会话的 wait 连回来。项目有没有活由调用方（collect._wait_gone）看。"""
    started = DP.RUNNING.get("started")
    if not started:
        return None
    if active is True or (active is None and pid and is_active(pid)):
        return None
    data = load_json_strict(state_file(out), {}) if st is None else st
    last = data.get("wait_t")
    if not isinstance(last, (int, float)) or isinstance(last, bool):
        return None
    t = util.now() if t is None else t
    if t - max(last, started) < grace_s:
        return None
    return float(last)


def unattached_since(
    out: Path,
    t: float | None = None,
    *,
    pid: str | None = None,
    st: Mapping[str, Any] | None = None,
    active: bool | None = None,
) -> float | None:
    """项目是否处于“曾挂过 wait、此刻无活跃 wait 且已过告警升级宽限（WAIT_ALERT_GRACE_S）”：
    复用 gone_since 唯一判定，供异常/实验跑完（no_work）未送达会话时立即升级提醒项目主人（#1146）。"""
    return gone_since(out, t, pid=pid, grace_s=WAIT_ALERT_GRACE_S, st=st, active=active)


def _claim(pid: str, sf: Path, sess: str | None, who: str | None, take: bool, mine: bool, t: float, wid: str | None = None) -> None:
    """一个项目只让一个会话等（#142）：wait_state.json 的 holder 是此刻等这个项目的会话 {s: 会话标识, a: 账号, t0: 起始, t: 最后一次来等}。
    take 接手时记下被接手的会话（from），它再来时同样挡下、说法是“改由另一个会话等了”。
    来的就是 holder、没有 holder、holder 满 WAIT_GONE_S 没来（与 gone_since 同一门槛：会话不在了）或带了 take（labmon wait --take）：它成为或仍是 holder；
    否则抛 projects.Refused(409)，命令行以 3 退出、不领告警（在 wait_check 之前挡）。mine：这一次请求前几轮已是 holder（被 --take 或新 wait 接替时的说法不同）。
    拒绝时只向客户端说明原因，不写状态。sess 为空（旧客户端、取不出会话标识）不挡也不占。
    同一会话只留一个普通 wait（#165）：不带 --job 的客户端带实例标识 wid，holder 另记 {w: 当前普通 wait, wt: 接替时刻, old: 已接替的旧 wid}；
    新普通 wait 直接接替，旧的（mine 且 w 已换，或 wid 在 old 里）抛 409“已由本会话的新 wait 接替”，不领告警；
    wid 为空（wait --job 或不带 wid 的旧客户端）保留原有 w/wt/old，不挡也不踢。调用方持着登记锁。"""
    if not sess:
        return
    st = load_json_strict(sf, {})
    h = st.get("holder") or {}
    alive = t - (h.get("t") or 0) < WAIT_GONE_S
    if h.get("s") and h["s"] != sess and alive and not take:
        who_s = f"账号 {h['a']}，" if h.get("a") else ""
        if mine or h.get("from") == sess:
            raise PJ.Refused(409, f"项目 {pid} 改由另一个会话等了（{who_s}{fmt_time(h['t0'])} 用 labmon wait --take 接手）：本会话别再挂 labmon wait，"
                                  "要看状态用 labmon status")
        raise PJ.Refused(409, f"项目 {pid} 已有另一个会话在挂 labmon wait（{who_s}{fmt_time(h['t0'])} 起，最后一次来等 {fmt_time(h['t'])}）。"
                              "一个项目只让一个会话等，告警才不会被分走：本会话别再挂 wait，要看状态用 labmon status。"
                              "确认那边已经停了（例如是本会话续接前挂的），或要改由本会话负责这个项目的实验，用 labmon wait --take 接手（那边下一轮就退出）；"
                              f"那边 {fmt_time(h['t'] + WAIT_GONE_S)} 前没再来等也会自动让出")
    same = h.get("s") == sess and alive
    w_info: dict = {}
    if same:
        cur_w = h.get("w")
        old_w = [x for x in (h.get("old") or []) if isinstance(x, str)]
        if wid:
            if (mine and cur_w and cur_w != wid) or wid in old_w:
                at = f"（{fmt_time(h['wt'])} 起）" if h.get("wt") else ""
                raise PJ.Refused(409, f"项目 {pid} 已由本会话的新 wait 接替{at}：本条 wait 退出，告警由新 wait 接收")
            if cur_w and cur_w != wid:
                old_w = (old_w + [cur_w])[-OLD_WID_MAX:]
                w_info = {"w": wid, "wt": t, "old": old_w}
            else:
                w_info = {"w": wid, "wt": h["wt"] if cur_w == wid and h.get("wt") else t, **({"old": old_w} if old_w else {})}
        else:
            w_info = {k: h[k] for k in ("w", "wt", "old") if k in h}
    elif wid:
        w_info = {"w": wid, "wt": t}
    took = {"from": h["s"]} if take and h.get("s") and h["s"] != sess and alive else {}      # 被接手的那个会话再来时说“改由别的会话等了”
    st.pop("refused", None)  # 清理旧版留下的拒绝记录
    save_json(sf, {**st, "holder": {"s": sess, "a": who, "t0": h["t0"] if same else t, "t": t,
                                    **(took or {k: h[k] for k in ("from",) if same and k in h}), **w_info}})


def _wake_live(w: DB.JsonRow) -> bool:
    return not w["key"].startswith(CRASH_PREFIX) or w["until"] > util.now()


_SKILL_DEPLOY_MARKS = ("已更新 skill", "skill 已更新", "请重读对应文件")


def is_quiet_wake(key: str, *, msg: str = "", quiet: bool | None = None, job_active: bool = False) -> bool:
    """判定唤醒消息是否属于非阻塞纯信息通知（归入 notes，不触发 exit 1）。唯一实现（#1563）。
    - --job 盯跑仍有活跃 running/queued 任务时（job_active=True），遗留 no_work:* 归入 notes 并照常记已读清红框；
    - 显式携带布尔值 quiet 时优先按上游标记判定（deploy.tell_sessions / records._tell_deployed）；
    - 兼容升级前未带 quiet 的旧 page:report: 与不含 skill 更新提示的旧 page:deploy:；
    - 含 skills/ 改动的 page:deploy:、其他 page:* 与无活跃盯跑时的 no_work:* 一律返回 False，立即 exit 1 唤醒。"""
    if key.startswith("no_work:"):
        return bool(job_active)
    if isinstance(quiet, bool):
        return quiet
    if key.startswith("page:report:"):
        return True
    if key.startswith("page:deploy:"):
        return not any(mark in msg for mark in _SKILL_DEPLOY_MARKS)
    return False


def _quiet_note_text(key: str, msg: str) -> str:
    if key.startswith("no_work:"):
        return f"已确认上一批跑空提醒（当前任务仍在排队/运行）：{msg}"
    return msg


def _wake_entries(pid: str, hosts: set[str] | None, overview: Path | None = None) -> dict[str, tuple[str, bool | None]]:
    """全局快照 wake 里给这个项目的 {key: (msg, quiet)}。projects：只报给这些项目（None 为都报）；host：只报给项目快照里有这台主机的项目（要还、已还、对方在用），
    hosts 为 None 时只取不带 host 的。overview：测试换一份全局快照用。"""
    out: dict[str, tuple[str, bool | None]] = {}
    for w in ((load_json(overview, None) if overview else snapshot()) or {}).get("wake") or []:
        if (w.get("projects") is None or pid in w["projects"]) and (not w.get("host") or w["host"] in (hosts or ())) and _wake_live(w):
            q = w.get("quiet")
            out[w["key"]] = (w["msg"], q if isinstance(q, bool) else None)
    return out


def _wakes(pid: str, hosts: set[str] | None, overview: Path | None = None) -> _Alerts:
    """全局快照 wake 里给这个项目的 {key: msg}（复用 _wake_entries）。"""
    return {k: msg for k, (msg, _) in _wake_entries(pid, hosts, overview).items()}


def check_told(cfg: DB.JsonRow, sf: Path, overview: Path | None = None, *, remember: bool = True) -> list[str]:
    """labmon check 末尾列的：项目已归档的那句，与 wait 还没报过的页面上的改动（wake 里 page: 开头的，records.tell 写的，#121）。
    列出的记进 wait 的已报列表（只加不删，别的告警的记账不动），之后 wait 不重报。"""
    gone = PJ.archived_msg(cfg["id"])
    st = load_json_strict(sf, {})
    seen = set(st.get("reported", []))
    new = {k: m for k, m in _wakes(cfg["id"], None, overview).items() if k.startswith("page:") and k not in seen}
    if new and remember:
        t = util.now()
        save_json(sf, {**st, "reported": sorted(seen | set(new)), "last": {**(st.get("last") or {}), **{k: t for k in new}}, "t": t})
    return ([gone] if gone else []) + list(new.values())


def collector_stale(cfg: DB.JsonRow, snap: DB.JsonRow | None, out: Path) -> str | None:
    """项目的采集停了的那句（快照超过 max(3×interval, stale_min) + 1 分钟没更新（config.stale_limit），或没有快照），没停为 None。
    wait 报本项目的 collector_stale、wait --job 报被等的别的项目的 collector_stale:<项目> 都经它。"""
    age = util.now() - snap["generated"] if snap else None
    if age is not None and age <= stale_limit(cfg["interval"], cfg["alerts"]["stale_min"]):
        return None
    return (f"采集已停 {age / 60:.0f} 分钟：看板服务可能没在跑，告诉用户（看板那台机器上 labmon service status）"
            if age is not None else f"看板上还没有 {cfg['id']} 的快照：看板服务可能没在跑，告诉用户（看板那台机器上 labmon service status）")


def _lane_cycle_entries(snap: DB.JsonRow | None) -> list[tuple[str | None, str, str]]:
    """从项目快照 lanes 提取 dep == "cycle" 车道的 (lane_id, cycle_wake_key, msg)（#334）。"""
    if not snap:
        return []
    labels = {h["id"]: h.get("label") or h["id"] for h in snap.get("hosts", [])}
    rows: list[tuple[str | None, str, str]] = []
    for ln in snap.get("lanes", []):
        if ln.get("dep") != "cycle":
            continue
        lid = str(ln["id"]) if ln.get("id") is not None else None
        cycles = ln.get("cycles") or []
        bad = ln.get("bad") or {}
        names = sorted(cycles) if cycles else (sorted(bad.keys()) if bad else ([ln["head"]] if ln.get("head") else []))
        host = ln.get("host") or ""
        key = cycle_wake_key(host, ln.get("root"), ln.get("queue"), names)
        hlabel = labels.get(host, host)
        q_desc = ln.get("queue") or ln.get("label") or ln.get("id") or "队列"
        who = "、".join(names[:3]) + (f" 等 {len(names)} 个任务" if len(names) > 3 else "")
        why = ln.get("waiting") or (next(iter(bad.values())) if bad else "依赖成环")
        stall = par_dead_dep_stall(ln)
        stall_s = ""
        if stall:
            behind_s = f"，连带堵死后段 {stall['behind']} 行无法放行" if stall["behind"] else ""
            stall_s = f"（0/{stall['par']} 停摆{behind_s}）"
        msg = f"{hlabel} 的 {q_desc} 出现依赖死锁" + (f"（{who}）" if who else "") + f"{stall_s}：{why}"
        rows.append((lid, key, msg))
    return rows


def _lane_cycle_alerts(snap: DB.JsonRow | None) -> tuple[dict[str, str], set[str]]:
    """从项目快照 lanes 提取所有 dep == "cycle" 车道的规范告警 {cycle_wake_key: msg} 及车道 id 集合（#334）。
    与 overview._cycle_wakes 共用 cycle_wake_key，确保无论 overview/collect 谁先写快照都只唤醒一次。"""
    out: dict[str, str] = {}
    lids: set[str] = set()
    for lid, key, msg in _lane_cycle_entries(snap):
        if lid is not None:
            lids.add(lid)
        out[key] = msg
    return out, lids


def lane_cycle_map(snap: DB.JsonRow | None) -> dict[str, str]:
    """项目快照中 dep == "cycle" 车道的 {lane_id: cycle_wake_key}，与 wait_check 统一记账 key 口径。"""
    return {lid: key for lid, key, _ in _lane_cycle_entries(snap) if lid is not None}


def _dep_cycle_lid(a: Mapping[str, Any], cycle_lids: Mapping[str, Any] | set[str]) -> str | None:
    """精确匹配 dep:<lane>:<head>[:stall]:cycle 所属的死锁车道 id（优先读显式 lane 字段，回退按末尾任务名 rsplit 解析，避免 q 与 q:b 前缀串键，#1146）。"""
    key = str(a.get("key") or "")
    if not (key.startswith("dep:") and key.endswith(":cycle")):
        return None
    explicit = a.get("lane")
    if isinstance(explicit, str) and explicit in cycle_lids:
        return explicit
    body = key[4:-12] if key.endswith(":stall:cycle") else key[4:-6]
    if ":" in body:
        lid, _ = body.rsplit(":", 1)
        if lid in cycle_lids:
            return lid
    return None


def alert_wait_key(
    a: Mapping[str, Any],
    snap: DB.JsonRow | None = None,
    cycle_by_lid: Mapping[str, str] | None = None,
) -> str:
    """一条项目快照告警在 wait_state.json 中记账所用的规范 key（与 wait_check 同一口径）。"""
    key = str(a.get("key") or "")
    if key.startswith("dep:") and key.endswith(":cycle"):
        cmap = cycle_by_lid if cycle_by_lid is not None else lane_cycle_map(snap)
        lid = _dep_cycle_lid(a, cmap)
        if lid is not None:
            return cmap[lid]
    return key


def batch_notice(message: str, keys: list[str], fresh: list[str]) -> str:
    """同批只发一条。后续追加时点明新任务，避免被摘要里先列的旧任务遮住。"""
    if len(fresh) == len(keys):
        return message
    names = "、".join(k.split(":", 2)[2].rsplit(":", 2)[0] for k in fresh[:3])
    return notice("added", count=len(fresh), names=names, message=message)


def wait_check(
    cfg: DB.JsonRow,
    out: Path,
    sf: Path,
    overview: Path | None = None,
    extra: _Alerts | None = None,
    *,
    commit: bool = True,
    out_current: set[str] | None = None,
    out_notes: _Alerts | None = None,
    job_active: bool = False,
    viewer: str | None = None,
) -> _Alerts:
    """读一次快照，返回需立刻唤醒的新告警 {key: msg}（只报给会话看的：to 为 agent、both 的；报过的消失后 REWAKE_S 内再出现不再报，_new_alerts）。
    非阻塞纯信息通知（is_quiet_wake：无 skills/ 的 page:deploy、page:report，以及 --job 活跃盯跑时的遗留 no_work:*）写入 out_notes（若提供），
    仍照常纳入记账与 pending_no_work 清理；快照太旧（采集停了）也算一条告警。
    全局快照的 wake（借到卡、到了约定时间、对方在用、已归还、独占任务作废、依赖死锁 cycle）里与本项目有关的也当告警报。overview：测试换一份全局快照用。
    extra：另外要一起报的 {key: msg}（wait --job 的被等项目采集停了/死锁 JobWatch.stale；客户端同步配置的冲突、推不上），同样只报一次。
    commit=False 时新告警与 notes 暂不写入 reported，由调用方在响应写出成功后再调 commit_delivery 提交（#1146）。"""
    pid = cfg["id"]
    gone = PJ.archived_msg(pid)
    if gone:                                          # 已归档：每次都报、不记账（会话再跑 wait 也立刻知道），不报 collector_stale
        return {"archived": gone}
    snap = load_json(out / "snapshot.json", None)
    stored_lanes = {ln["id"] for ln in (snap or {}).get("lanes", []) if "id" in ln}
    if snap is not None and viewer:
        from . import colabpool as CLP
        snap = CLP.filter_project_snapshot_for_viewer(snap, viewer)
    cycle_lanes, cycle_lids = _lane_cycle_alerts(snap)
    current = {
        a["key"]: a["msg"] for a in (snap or {}).get("alerts", [])
        if a.get("to") != "user" and _dep_cycle_lid(a, cycle_lids) is None
        and _wake_live(a)
    }   # 只给用户的（常驻主机 host_down:）不叫醒会话，labmon status 照列（#88、#715）；与 cycle_lanes 同一车道的 dep:...:cycle 精确归一到 cycle_wake_key 去重
    if job_active:
        pnw = load_json_strict(sf, {}).get("pending_no_work")
        if isinstance(pnw, Mapping):
            pnw_key = str(pnw.get("key") or "")
            pnw_since = pnw.get("since")
            if pnw_key.startswith("no_work:") and pnw_key not in current:
                fb = (
                    f"上一批实验于 {fmt_time(float(pnw_since))} 跑完"
                    if isinstance(pnw_since, (int, float)) and not isinstance(pnw_since, bool)
                    else "上一批实验已跑完"
                )
                current[pnw_key] = str(pnw.get("msg") or fb)
    if viewer:
        from .colab_pool.drive_plan import delivery_alerts
        current.update(delivery_alerts(pid, viewer))
    current.update(cycle_lanes)
    hosts = {h["id"] for h in (snap or {}).get("hosts", [])}     # 本项目的主机（与 serve.proj_events 同一口径）：登记所在的都算，车道跑完收起了也算（#117）
    wake_entries = _wake_entries(pid, hosts, overview)
    wake_quiet: dict[str, bool | None] = {}
    for k, (msg, q) in wake_entries.items():
        current[k] = msg
        wake_quiet[k] = q
    current.update(extra or {})
    stale = collector_stale(cfg, snap, out)
    if stale:
        current["collector_stale"] = stale
    # 单项键全部参与去重与延迟回执，最后才合并输出。
    batches = [a["task_keys"] for a in (snap or {}).get("alerts", []) if a.get("task_keys") and a["key"] in current]
    for keys in batches:
        current.update(dict.fromkeys(keys, current[keys[0]]))
    if out_current is not None:
        out_current.update(current)
    all_new = {k: current[k] for k in _new_alerts(sf, current, commit=commit, snap=snap, stored_lanes=stored_lanes)}
    for keys in batches:
        fresh = [k for k in keys if k in all_new]
        if fresh:
            for k in fresh[1:]:
                del all_new[k]
            all_new[fresh[0]] = batch_notice(all_new[fresh[0]], keys, fresh)
    new: _Alerts = {}
    for k, m in all_new.items():
        if is_quiet_wake(k, msg=m, quiet=wake_quiet.get(k), job_active=job_active):
            if out_notes is not None:
                out_notes[k] = _quiet_note_text(k, m)
        else:
            new[k] = m
    return new


def _fresh_live(snap: DB.JsonRow | None, name: str) -> bool:
    """快照里 name 还在跑或排队，是这一轮真采到的（#614）：不是不在内网时的旧快照（lan），所在车道也不是探针失败沿用上一次的（stale）。"""
    snap = snap or {}
    if snap.get("lan"):
        return False
    stale = {ln["id"] for ln in snap.get("lanes", []) if ln.get("stale")}
    return not any(j.get("lane") in stale for j in snap.get("jobs", []) if j["id"] == name and j["status"] in _PENDING)


_PENDING = ("running", "queued", "allocating", "assigning", "pending", "provisioning", "starting")


def _attempt_matches(row: DB.JsonRow, aid: str | None) -> bool:
    return not aid or DB.row_attempt_id(row) == aid


def _job_state_core(
    snap: DB.JsonRow | None,
    name: str,
    rows: list[_UsageRow],
    *,
    attempt_id: str | None = None,
    lanes: dict[str, DB.JsonRow] | None = None,
    labels: dict[str, str] | None = None,
    candidates: list[DB.JsonRow] | None = None,
    norm_ts: Callable[[float | None, str | None], float | None] | None = None,
) -> _JobCore:
    """看板侧判定单个任务此刻状态的唯一纯核心（job_state 与 board_deps_snapshot 共用）。
    返回 {st, host, t1, eta, job, lane, row, blocked_why, returned}。"""
    snap = snap or {}
    lanes = lanes if lanes is not None else {ln["id"]: ln for ln in snap.get("lanes", [])}
    labels = labels if labels is not None else {h["id"]: h.get("label") or h["id"] for h in snap.get("hosts", [])}
    where = lambda ln: f"{labels.get(ln.get('host'), ln.get('host'))} {ln.get('label') or ln.get('id')}"
    jobs = snap.get("jobs", []) if candidates is None else candidates
    js = [j for j in jobs if j["id"] == name and _attempt_matches(j, attempt_id)]

    def job_lane(j: DB.JsonRow) -> DB.JsonRow:
        # 资源分配阶段可能还没有车道。
        lid = j.get("lane") or ""
        return lanes.get(lid, {"id": lid, "host": j.get("host")})

    def stuck(j: DB.JsonRow) -> tuple[str | None, bool]:
        ln = job_lane(j)
        if (ln.get("par") or 1) > 1:         # 并行清单（#147、#869、#870）：单行等不来时别的行照跑；仅窗口被不可自愈依赖占满停摆或显式触发 #334 窗口死锁时窗口外行判 blocked
            if name in (ln.get("bad") or {}):
                return f"不会再跑：{where(ln)} 卡在依赖上：{ln['bad'][name]}", False
            stall = par_dead_dep_stall(ln)
            if stall:
                if stall["dep"] == "cycle":
                    win_dl = ln.get("win_deadlock")
                    if win_dl is None:
                        # collect.parse_gpu_queue 仅在窗口死锁为真时写入 win_deadlock: True（非死锁车道省略该键）；
                        # 缺键时回退核对 PAR_WIN_DEADLOCK_MARK 以兼容未带 win_deadlock 的旧快照/合成夹具（可删：#870 部署后活跃项目采过一轮新快照且夹具迁完，2026-12-22 后可删，见 docs/concepts.md「现有的兼容代码」）
                        win_dl = PAR_WIN_DEADLOCK_MARK in str(ln.get("waiting") or "")
                    if win_dl:
                        return f"不会再跑：{where(ln)} 并行窗口已死锁：{ln.get('waiting')}", False
                else:
                    behind_s = f"，连带堵死后段 {stall['behind']} 行" if stall["behind"] else ""
                    return f"不会再跑：{where(ln)} 并行窗口已被 {stall['bad_n']} 行不可自愈依赖占满（0/{stall['par']} 停摆{behind_s}）：{ln.get('waiting')}", False
        elif ln.get("dep") in DEAD_DEPS:
            return f"不会再跑：{where(ln)} 卡在依赖上：{ln.get('waiting')}", False
        if ln.get("returned"):
            return f"不会再跑：{where(ln)} 所在主机已归还，清单没搬走（换到在用主机：labmon worker add）", True
        return None, False

    run = next((j for j in js if j["status"] == "running"), None)
    if run:
        ln = job_lane(run)
        hid = run.get("host") or ln.get("host")
        return {
            "st": "running", "host": hid, "t1": None, "eta": run.get("eta_ts"),
            "job": run, "lane": ln, "row": None, "blocked_why": None, "returned": bool(ln.get("returned")),
        }
    uncertain = next((j for j in js if j["status"] in _PENDING[2:]), None)
    if uncertain:
        ln = job_lane(uncertain)
        return {
            "st": "queued",
            "host": uncertain.get("host") or ln.get("host"), "t1": None, "eta": None,
            "job": uncertain, "lane": ln, "row": None, "blocked_why": None, "returned": False,
        }
    queued = [j for j in js if j["status"] == "queued"]
    if queued:
        j = next((x for x in queued if stuck(x)[0] is None), None)
        if j is None:
            why, ret = stuck(queued[0])
            ln = job_lane(queued[0])
            return {
                "st": "blocked", "host": ln.get("host"), "t1": None, "eta": None,
                "job": queued[0], "lane": ln, "row": None, "blocked_why": why, "returned": ret,
            }
        ln = job_lane(j)
        return {
            "st": "queued", "host": ln.get("host"), "t1": None, "eta": j.get("eta_ts"),
            "job": j, "lane": ln, "row": None, "blocked_why": None, "returned": bool(ln.get("returned")),
        }
    # 排除从 usage 表回填仅供时间线展示的临时主机历史 done 行（from_usage，#816），
    # 将快照非活跃条目与 SQLite 历史行统一到同一时间坐标下比较，避免旧终态/旧 unknown 覆盖更新尝试或依赖排列顺序。
    def _opt_ts(raw_ts: object) -> float | None:
        return float(raw_ts) if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) else None

    def _ts_of(raw_ts: float | None, host_id: str | None, *, from_snap: bool) -> float:
        if from_snap and norm_ts is not None:
            v = norm_ts(raw_ts, host_id)
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
        return float(raw_ts) if raw_ts is not None else 0.0

    # (ts, is_definitive, from_snap, st, aid, host, raw_t1, job_obj, row_obj)
    cands: list[tuple[float, bool, bool, str, str | None, str | None, float | None, DB.JsonRow | None, _UsageRow | None]] = []
    for j in js:
        jst = j.get("status")
        if jst in ("done", "failed") and j.get("from_usage"):
            continue
        if jst in ("done", "failed", "unknown"):
            ln = job_lane(j)
            jh = j.get("host") or ln.get("host")
            rt1 = _opt_ts(j.get("end_ts"))
            cands.append((
                _ts_of(rt1, jh, from_snap=True),
                jst != "unknown",
                True,
                jst,
                DB.row_attempt_id(j),
                jh,
                rt1,
                j,
                None,
            ))
    for h, r in rows:
        rst = r.get("st")
        if rst in ("done", "failed", "unknown") and _attempt_matches(r, attempt_id):
            rt1 = _opt_ts(r.get("t"))
            cands.append((
                _ts_of(rt1, h, from_snap=False),
                rst != "unknown",
                False,
                rst,
                DB.row_attempt_id(r),
                h,
                rt1,
                None,
                (h, r),
            ))
    if cands:
        # 同一 attempt_id 已有明确终态时，丢弃同尝试的 unknown（明确终态优先于 unknown）
        def_aids = {c[4] for c in cands if c[1] and c[4]}
        if def_aids:
            cands = [c for c in cands if c[1] or not c[4] or c[4] not in def_aids]
        max_ts = max(c[0] for c in cands)
        tied = [c for c in cands if c[0] == max_ts]
        # 同时间戳处理：存在 ≥2 个不同 attempt_id 含 unknown 或矛盾终态时保守返回 unknown 且不暴露任一单方 job/row（防 JobWatch 错绑）
        tied_unk = [c for c in tied if not c[1]]
        tied_def = [c for c in tied if c[1]]
        tied_aids = {c[4] for c in tied if c[4]}
        if tied_unk and (not tied_def or len(tied_aids) > 1 or not tied_aids):
            if len(tied_aids) > 1:
                pick = sorted(tied_unk, key=lambda c: (not c[2], str(c[5] or ""), str(c[4] or "")))[0]
                return {
                    "st": "unknown", "host": pick[5], "t1": pick[6], "eta": None,
                    "job": None, "lane": None, "row": None, "blocked_why": None, "returned": False,
                }
            win = sorted(tied_unk, key=lambda c: (not c[2], str(c[5] or ""), str(c[4] or "")))[0]
        elif len({c[3] for c in tied_def}) > 1 and len(tied_aids) > 1:
            pick = sorted(tied_def, key=lambda c: (not c[2], str(c[5] or ""), str(c[4] or "")))[0]
            return {
                "st": "unknown", "host": pick[5], "t1": pick[6], "eta": None,
                "job": None, "lane": None, "row": None, "blocked_why": None, "returned": False,
            }
        else:
            # 优先返回携带 lane/logs_dir 的快照条目，再按确定性键打破平局
            win = sorted(tied_def, key=lambda c: (not c[2], c[3] != "done", str(c[5] or ""), str(c[4] or "")))[0]
        if win[7] is not None:
            j = win[7]
            ln = job_lane(j) if win[1] else None
            return {
                "st": cast(_JobStatus, win[3]),
                "host": win[5],
                "t1": win[6],
                "eta": None,
                "job": j,
                "lane": ln,
                "row": None,
                "blocked_why": None,
                "returned": bool(ln.get("returned")) if ln else False,
            }
        assert win[8] is not None
        h, r = win[8]
        return {
            "st": cast(_JobStatus, win[3]), "host": h, "t1": r.get("t"), "eta": None,
            "job": None, "lane": None, "row": (h, r), "blocked_why": None, "returned": False,
        }
    return {
        "st": "unknown" if attempt_id else "missing", "host": None, "t1": None, "eta": None,
        "job": None, "lane": None, "row": None, "blocked_why": None, "returned": False,
    }


def job_state(
    snap: DB.JsonRow | None,
    name: str,
    rows: list[_UsageRow],
    *,
    attempt_id: str | None = None,
    norm_ts: Callable[[float | None, str | None], float | None] | None = None,
) -> JobState:
    """一个任务此刻的状态（labmon wait --job）：snap 是它所在项目的快照（None 为没有），rows 是工作台存的用量记录里
    这个项目这个任务的行 [(主机, 行)]（SQLite usage 表，30 天；车道收起后快照里没有它时才看）。返回 {st, text}：
    - running / queued：快照 jobs[] 里还会跑的（几条车道都有同名的：在跑的优先，再取排队里不卡住的；与 worker 的依赖判定“还会跑的盖过以前的结果”一致）；
    - blocked：排着、但不会再跑：所在车道队首的依赖等不来（车道的 dep 是 failed / missing / cycle，原因取 worker 的 waiting；并行清单只看这一行自己的，车道的 bad），或所在主机已归还、清单没搬走；
    - done / failed：快照里同名的取最晚结束的那条，带日志位置（车道的 logs_dir，探针给的）；快照里没有的取用量记录里最后一次（停下重排的不算）；
    - missing：都没有。
    作废（重新排队）不在这里认：看全局快照 wake 的 void:（JobWatch）。"""
    snap = snap or {}
    lanes = {ln["id"]: ln for ln in snap.get("lanes", [])}
    labels = {h["id"]: h.get("label") or h["id"] for h in snap.get("hosts", [])}
    where = lambda ln: f"{labels.get(ln.get('host'), ln.get('host'))} {ln.get('label') or ln.get('id')}"
    core = _job_state_core(snap, name, rows, attempt_id=attempt_id, lanes=lanes, labels=labels, norm_ts=norm_ts)
    st = core["st"]
    if st == "unknown":
        return {"st": st, "text": "本次任务结果尚未确认，继续等待"}
    if st == "running":
        run, ln = core["job"], core["lane"]
        if TYPE_CHECKING:
            assert run is not None
        eta = f"，预计 {fmt_time(run['eta_ts'])} 跑完" if run.get("eta_ts") else ""
        if run.get("host"):                  # 清单搬走前那台放的、在那台跑完这一格（#100）：车道已跟着登记走
            return {"st": "running", "text": f"在 {labels.get(run['host'], run['host'])} 上跑{eta}（清单已搬到 {where(ln)}，这一格在原主机跑完）"}
        return {"st": "running", "text": f"在 {where(ln)} 上跑{eta}"}
    if st == "blocked":
        if TYPE_CHECKING:
            assert core["blocked_why"] is not None
        return {"st": "blocked", "text": core["blocked_why"]}
    if st == "queued":
        j, ln = core["job"], core["lane"]
        if TYPE_CHECKING:
            assert j is not None and ln is not None
        if j["status"] != "queued" or not j.get("lane"):
            return {"st": st, "text": "正在分配运行资源"}
        head = next((x for x in snap.get("jobs", []) if x.get("lane") == j["lane"] and x["status"] == "queued"), None) is j
        why = f"（{ln['waiting']}）" if head and ln.get("waiting") else ""
        start = f"，预计 {fmt_time(j['plan_start_ts'])} 开始" if j.get("plan_start_ts") else ""
        return {"st": "queued", "text": f"在 {where(ln)} 排队{start}{why}"}
    if st in ("done", "failed") and core["job"] is not None:
        j, ln = core["job"], core["lane"]
        if TYPE_CHECKING:
            assert j is not None and ln is not None
        took = f"，用时 {fmt_dur(j['actual_min'] * 60)}" if j.get("actual_min") else ""
        at = f"，{fmt_time(j['end_ts'])} 跑完" if j.get("end_ts") else ""
        log = f"；日志 {ln.get('host')}:{ln['logs_dir']}/{name}.log" if ln.get("logs_dir") else ""
        host_entry = next((h for h in snap.get("hosts") or [] if h.get("id") == ln.get("host")), None)
        host_mounts = host_entry.get("mounts") if isinstance(host_entry, dict) else None
        is_eph_lane = ln.get("type") == "ephemeral" or (isinstance(host_entry, dict) and CP.caps_of_entry(host_entry).source == "ephemeral")
        if st == "done":
            art = (f"；产物目录 {EP.artifact_vol_text(j['artifact_dir'], host_mounts)}"
                   if is_eph_lane and j.get("artifact_dir") else "")
            return {"st": "done", "text": f"成功{at}{took}（{where(ln)}）{log}{art}"}
        how = f"被信号终止（退出码 {j['killed']}）" if j.get("killed") else "失败"
        can_retry = (
            CP.supports(CP.caps_of_entry(host_entry), "job_retry")[0]
            if isinstance(host_entry, dict) else (ln.get("type") != "ephemeral")
        )
        if ln.get("type") == "ephemeral" or not can_retry:
            if j.get("artifact_dir"):
                vol = EP.artifact_vol(j["artifact_dir"], host_mounts)
                art_t = EP.artifact_vol_text(j["artifact_dir"], host_mounts)
                art = (f"；产物目录 {art_t}（确认旧实例已离线后可在新实例从 ckpt/latest.pt 续跑）"
                       if (vol and vol["persistent"]) else f"；产物目录 {art_t}")
            else:
                art = ""
            return {"st": "failed", "text": f"{how}{at}{took}（{where(ln)}）{art}"}
        q_host = ln.get("host") or "<主机|pool>"
        q_file = ln.get("queue") or "<清单>"
        pid_arg = f" --project {snap['id']}" if snap.get("id") else ""
        redo = f"；要重跑请执行 labmon queue retry {q_host} {q_file}{pid_arg} --job {name}"
        art_s = f"；产物目录 {EP.artifact_vol_text(j['artifact_dir'], host_mounts)}" if (is_eph_lane and j.get("artifact_dir")) else ""
        return {"st": "failed", "text": f"{how}{at}{took}（{where(ln)}）{log}{redo}{art_s}"}
    if st in ("done", "failed") and core["row"] is not None:
        h, r = core["row"]
        ok = st == "done"
        return {"st": st, "text": f"{'成功' if ok else '失败'}，{fmt_time(r['t'])} 跑完，用时 {fmt_dur(r['t'] - r['s'])}"
                                   f"（{h} 上 {r.get('root')} 的 {r.get('queue')}；项目快照里已没有这一行：车道收起了或行删了）"}
    return {"st": "missing", "text": "找不到：项目的清单里没有这一行，近 30 天也没跑过（任务名写错了，或它所在的清单没登记）"}


def _dep_home_of(homes: dict[str, tuple[str, str]], hid: str | None) -> tuple[str, str]:
    if not hid:
        return ("unknown", "")
    return homes.get(hid, ("unknown", hid))


def _to_board_ts(ts: float | None, hid: str | None, skews: dict[str, float], eph_ids: set[str]) -> float | None:
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return None
    if not hid or hid in eph_ids:
        return float(ts)
    return float(ts) - skews.get(hid, 0.0)


def _dep_homes_skews(
    snap_hosts: list[DB.JsonRow],
    prev_hosts_map: dict[str, DB.JsonRow],
    eph_recs: list[DB.JsonRow],
    *,
    snap_gen: float,
    prev_gen: float = 0.0,
    t: float = 0.0,
    host_homes: dict[str, tuple[str, str]] | None = None,
    host_skews: dict[str, float] | None = None,
) -> tuple[dict[str, tuple[str, str]], dict[str, float], set[str]]:
    """建立主机 -> home（共享域标识）与时钟偏差 skew（host_clk - board_t）映射，统一消费 caps.caps_of_entry。"""
    homes: dict[str, tuple[str, str]] = dict(host_homes or {})
    skews: dict[str, float] = {
        str(k): float(v) for k, v in (host_skews or {}).items()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    }
    for e, ref_t in (*((pe, prev_gen or t) for pe in prev_hosts_map.values()), *((ce, snap_gen) for ce in snap_hosts)):
        hid = str(e["id"])
        caps_e = CP.caps_of_entry(e)
        if hid not in homes:
            homes[hid] = caps_e.home
        if caps_e.source == "ephemeral" and caps_e.runner != "worker":
            skews[hid] = 0.0
        elif isinstance(e.get("clock_skew"), (int, float)) and not isinstance(e.get("clock_skew"), bool):
            skews[hid] = float(e["clock_skew"])
        elif hid not in skews and isinstance(e.get("clock"), (int, float)) and not isinstance(e.get("clock"), bool):
            skews[hid] = float(e["clock"]) - ref_t

    eph_ids: set[str] = set()
    for rec in eph_recs:
        ehid = str(rec["host_id"])
        homes.setdefault(ehid, ("ephemeral", ehid))
        if not EP._is_agent_rec(rec):
            eph_ids.add(ehid)
            skews[ehid] = 0.0
    return homes, skews, eph_ids


def _live_worker_todos(
    snap_hosts: list[DB.JsonRow],
    prev_hosts_map: dict[str, DB.JsonRow],
    homes: dict[str, tuple[str, str]],
    skews: dict[str, float],
    ret_ids: set[str],
    *,
    t: float,
    prev_gen: float = 0.0,
) -> tuple[dict[str, _LiveWorker], dict[str, tuple[float, set[_JobKey]]]]:
    """解析各 worker 主机（含临时 Agent 统一 worker）的实时 todo / plan / 新鲜度（瞬断或读状态失败沿用 dep_last / prev_snap 中 DEP_STALE_S 内的 todo）。"""
    live_worker: dict[str, _LiveWorker] = {}
    fresh_worker_todos: dict[str, tuple[float, set[_JobKey]]] = {}
    projected = PV.hosts(snap_hosts, skews)
    shared = PV.protocol.shared_rows({e["id"]: e["status"] for e in projected if e.get("status")})
    for e in projected:
        caps = CP.caps_of_entry(e)
        if caps.runner != "worker":
            continue
        hid = str(e["id"])
        if hid in ret_ids or e.get("stopped"):
            continue
        st = e.get("status") if isinstance(e.get("status"), dict) else None
        dl = e.get("dep_last") if isinstance(e.get("dep_last"), dict) else None
        host_skew = skews.get(hid, 0.0)
        view = peer_dep_view(st, t, dep_last=dl, skew_s=host_skew, stale_s=STALE_S, dep_stale_s=DEP_STALE_S)
        has_cur_src = (
            (st is not None and isinstance(st.get("t"), (int, float)) and not isinstance(st.get("t"), bool) and st["t"] > 0)
            or (dl is not None and bool(dl.get("todo")) and isinstance(dl.get("st_t"), (int, float)) and not isinstance(dl.get("st_t"), bool))
        )
        if view is None and not has_cur_src:
            pe = prev_hosts_map.get(hid)
            if pe and not pe.get("stopped"):
                pst = pe.get("status") if isinstance(pe.get("status"), dict) else None
                if pst is not None and pst.get("t"):
                    if pe.get("age") is not None:
                        base_age = float(pe["age"])
                    else:
                        base_clk = float(pe.get("clock") or prev_gen or t)
                        base_age = max(0.0, base_clk - float(pst["t"]))
                    delta = max(0.0, t - prev_gen) if prev_gen > 0 else 0.0
                    # 失联只沿用上轮待办归属，旧排期不能补到本轮。
                    view = peer_dep_view(dict(pst, plan=None), t, skew_s=host_skew, age=base_age + delta, stale_s=STALE_S, dep_stale_s=DEP_STALE_S)
                else:
                    view = peer_dep_view(None, t, dep_last=pe.get("dep_last"), skew_s=host_skew, stale_s=STALE_S, dep_stale_s=DEP_STALE_S)
        if view is None:
            continue
        live_worker[hid] = {
            "age": view["age"],
            "st_t": view["st_t"],
            "stale": view["stale"],
            "plan_ends": view["plan_ends"],
            "todo": view["todo"],
            "home": _dep_home_of(homes, hid),
            "deps_typed": DEPS_ANY_CAP in view["caps"],
            "shared_roots": shared_mounts(e.get("shared")) or ([e["data_root"]] if e.get("data_root") else []),
        }
        if view["fresh"]:
            if st and (version := PV.version(st)):
                live_worker[hid]["plan_version"] = version
                for ln in view["todo"]:
                    rows = PV.protocol.lane_rows(shared, st, ln)
                    for name in ln["jobs"] if rows else ():
                        key = ln["project"], name
                        if key in rows:
                            source, row = rows[key]
                            end = row.get("t1")
                            view["plan_ends"][key] = end - skews.get(source, 0.0) if end is not None else None
            tkeys = {(str(ln["project"]), str(n)) for ln in view["todo"] for n in ln.get("jobs") or [] if n}
            fresh_worker_todos[hid] = (view["st_t"], tkeys)
    return live_worker, fresh_worker_todos


def _usage_by_proj(
    proj_filter: set[str] | None,
    since_t: float | None,
    skews: dict[str, float],
    eph_ids: set[str],
) -> dict[str, dict[str, list[_UsageRow]]]:
    """查询 SQLite usage（单次按项目索引查询，并将结束时刻 t 统一归一化到看板时钟），按 project -> name 分组。"""
    usage_by_proj: dict[str, dict[str, list[_UsageRow]]] = {}
    usage_rows = (
        DB.query_usage(projects=sorted(proj_filter), since_t=since_t)
        if proj_filter is not None
        else DB.query_usage(since_t=since_t)
    )
    for h, row in usage_rows:
        p = row.get("p") or row.get("project")
        nm = row.get("n") or row.get("name")
        if p and nm:
            hs = str(h)
            norm_t = _to_board_ts(row.get("t"), hs, skews, eph_ids)
            nrow = dict(row, t=norm_t) if norm_t is not None and norm_t != row.get("t") else row
            usage_by_proj.setdefault(str(p), {}).setdefault(str(nm), []).append((hs, nrow))
    return usage_by_proj


def _baseline_jobs(
    proj_filter: set[str] | None,
    usage_by_proj: dict[str, dict[str, list[_UsageRow]]],
    live_worker: dict[str, _LiveWorker],
    fresh_worker_todos: dict[str, tuple[float, set[_JobKey]]],
    eph_recs: list[DB.JsonRow],
    prog: dict[_JobKey, DB.JsonRow],
    ret_ids: set[str],
    homes: dict[str, tuple[str, str]],
    skews: dict[str, float],
    eph_ids: set[str],
    unk_ts: dict[_JobKey, float] | None = None,
) -> dict[_JobKey, _Dependency]:
    """按 _job_state_core 汇总项目快照 + usage 基线，并处理新鲜 worker 已移出 todo 时的终态防滞留。"""
    reg_pids = set(PJ.registered())
    if proj_filter is not None:
        proj_ids = set(proj_filter)
    else:
        proj_ids = set(PJ.project_ids()) | set(usage_by_proj)
        for lw in live_worker.values():
            for ln in lw["todo"]:
                proj_ids.add(str(ln["project"]))
        for rec in eph_recs:
            if rec.get("project"):
                proj_ids.add(str(rec["project"]))

    jobs_out: dict[_JobKey, _Dependency] = {}
    for pid in sorted(proj_ids):
        psnap = cached_json(PJ.out_dir(pid) / "snapshot.json", None) if pid in reg_pids else None
        psnap_gen = float((psnap or {}).get("generated") or 0.0)
        lanes_map = {ln["id"]: ln for ln in (psnap or {}).get("lanes", [])}
        labels_map = {h["id"]: h.get("label") or h["id"] for h in (psnap or {}).get("hosts", [])}
        rows_map = usage_by_proj.get(pid) or {}
        by_name: dict[str, list[DB.JsonRow]] = {}
        for j in (psnap or {}).get("jobs") or []:
            if j.get("id"):
                by_name.setdefault(str(j["id"]), []).append(j)
        for nm in sorted(by_name.keys() | rows_map.keys()):
            rlist = rows_map.get(nm) or []
            core = _job_state_core(
                psnap, nm, rlist, lanes=lanes_map, labels=labels_map, candidates=by_name.get(nm, []),
                norm_ts=lambda raw_t, h_id: _to_board_ts(raw_t, str(h_id or ""), skews, eph_ids),
            )
            st = core["st"]
            if st == "missing":
                continue
            hid = str(core["host"]) if core.get("host") else ""
            source = core["job"] or (core["row"][1] if core["row"] else {})
            aid = DB.row_attempt_id(source)
            if st in ("running", "queued", "blocked", "unknown"):
                if core.get("returned") or (hid and hid in ret_ids):
                    continue
                # 若该主机已有比项目快照更新的新鲜 status 且 todo 已无此任务，且 SQLite usage 已落终态，采用最新终态防滞留
                fw = fresh_worker_todos.get(hid)
                if st != "unknown" and fw is not None and psnap_gen > 0 and fw[0] > psnap_gen and (pid, nm) not in fw[1]:
                    # 项目快照 generated 为整轮采集结束时刻，容差 -60s（含边界 >=）：允许稍早落盘的终态覆盖陈旧快照 pending 防滞留
                    latest = _job_state_core(None, nm, rlist, attempt_id=aid)
                    if latest["st"] in ("done", "failed") and latest["row"] and terminal_supersedes(latest["t1"], psnap_gen, -60.0, inclusive=True):
                        rh, rr = latest["row"]
                        jobs_out[(pid, nm)] = {
                            "st": rr["st"], "host": rh, "home": _dep_home_of(homes, rh),
                            "t1": float(rr["t"]) if rr.get("t") is not None else None,
                            "eta": None, "held": None, "st_t": None, "from_snap": True,
                        }
                        if aid:
                            jobs_out[(pid, nm)]["attempt_id"] = aid
                        continue
                eta_v = core.get("eta")
                pj = prog.get((pid, nm))
                if pj and pj.get("eta_ts"):
                    eta_v = float(pj["eta_ts"])
                jobs_out[(pid, nm)] = {
                    "st": "pending", "host": hid, "home": _dep_home_of(homes, hid),
                    "t1": None, "eta": float(eta_v) if isinstance(eta_v, (int, float)) else None,
                    "held": None, "st_t": None, "from_snap": True,
                }
                if st == "unknown" and unk_ts is not None:
                    t1_u = core.get("t1")
                    if core["job"] is not None:
                        t1_u_norm = _to_board_ts(t1_u, hid, skews, eph_ids)
                    else:
                        t1_u_norm = float(t1_u) if isinstance(t1_u, (int, float)) and not isinstance(t1_u, bool) else None
                    unk_ts[(pid, nm)] = float(t1_u_norm or 0.0)
            elif st in ("done", "failed"):
                t1_v = core.get("t1")
                # 来自项目快照非 ephemeral 主机的 end_ts 为来源机时钟，需归一化到看板时钟；来自 usage row 的已在上方归一化
                if core["job"] is not None:
                    t1_norm = _to_board_ts(t1_v, hid, skews, eph_ids)
                else:
                    t1_norm = float(t1_v) if isinstance(t1_v, (int, float)) and not isinstance(t1_v, bool) else None
                jobs_out[(pid, nm)] = {
                    "st": st, "host": hid, "home": _dep_home_of(homes, hid),
                    "t1": t1_norm,
                    "eta": None, "held": None, "st_t": None, "from_snap": core["job"] is not None,
                }
            if aid:
                jobs_out[(pid, nm)]["attempt_id"] = aid
    return jobs_out


def _overlay_ephemeral(
    jobs_out: dict[_JobKey, _Dependency],
    eph_recs: list[DB.JsonRow],
    live_worker: dict[str, _LiveWorker],
    proj_filter: set[str] | None,
    prog: dict[_JobKey, DB.JsonRow],
    homes: dict[str, tuple[str, str]],
    *,
    t: float,
    unk_ts: dict[_JobKey, float] | None = None,
) -> None:
    """叠加实时临时实例（Colab）：推模式直接来自 ephemeral 状态文件；临时 Agent 若已进入 live_worker 则以 worker todo/plan 为准。
    采用两阶段聚合（先按 (k, attempt_id) 归并同尝试且明确终态胜过 unknown，再跨尝试按时间戳裁决），确保对实例遍历顺序 100% 不变。"""
    unk_base: dict[_JobKey, float] = dict(unk_ts or {})
    # 收集受 eph_recs 影响的键，先把基线 jobs_out 载入两阶段容器
    # per_att[k][att_key] = (st, ts, dep_dict)  其中 st in ("done", "failed", "unknown")
    per_att: dict[_JobKey, dict[str, tuple[str, float, _Dependency]]] = {}
    live_dep: dict[_JobKey, tuple[float, _Dependency]] = {}
    touched: set[_JobKey] = set()

    def _seed_from_baseline(k: _JobKey) -> None:
        if k in touched:
            return
        touched.add(k)
        cur = jobs_out.get(k)
        if not cur:
            return
        cur_aid = cur.get("attempt_id")
        cur_copy = cast(_Dependency, dict(cur))
        if cur["st"] == "pending":
            if k in unk_base:
                ak = cur_aid or f"__base__:{cur.get('host') or ''}"
                per_att.setdefault(k, {})[ak] = ("unknown", unk_base[k], cur_copy)
            else:
                live_dep[k] = (0.0, cur_copy)
        elif cur["st"] in ("done", "failed"):
            ak = cur_aid or f"__base__:{cur.get('host') or ''}"
            t1_c = cur.get("t1")
            ts_v = float(t1_c) if isinstance(t1_c, (int, float)) and not isinstance(t1_c, bool) else 0.0
            per_att.setdefault(k, {})[ak] = (cur["st"], ts_v, cur_copy)

    for rec in eph_recs:
        pid = str(rec.get("project") or "")
        if not pid or (proj_filter is not None and pid not in proj_filter):
            continue
        hid = str(rec["host_id"])
        has_worker = EP._is_agent_rec(rec) and hid in live_worker
        is_online = rec.get("state") == "online"
        phase = EP.effective_phase(rec.get("phase"), online=is_online, grace_until=rec.get("grace_until"))
        last_seen = float(rec.get("last_seen") or 0.0)
        for j in rec.get("jobs") or []:
            if not isinstance(j, dict) or not j.get("id"):
                continue
            jid = str(j["id"])
            jst = j.get("status")
            k = (pid, jid)
            aid = DB.row_attempt_id(j)
            if has_worker and not (aid and (jst in _PENDING or jst == "unknown")):
                continue
            if is_online and jst in _PENDING:
                _seed_from_baseline(k)
                cur = jobs_out.get(k)
                # 临时实例心跳 last_seen 与看板终态之间留 5s 容差，吸收心跳上报与终态落盘秒级抖动
                if not aid and cur and cur["st"] in ("done", "failed") and terminal_supersedes(cur.get("t1"), last_seen, 5.0):
                    continue
                eta_v = None
                if jst == "running":
                    ph = EP.job_phase(j, phase)
                    if EP.is_running_phase(ph):
                        eta_v, _ = EP._job_eta(j, prog, pid, t, phase=ph)
                elif cur and cur["st"] == "pending" and cur.get("host") == hid:
                    eta_v = cur.get("eta")
                dep: _Dependency = {
                    "st": "pending", "host": hid, "home": _dep_home_of(homes, hid),
                    "t1": None, "eta": float(eta_v) if isinstance(eta_v, (int, float)) else None,
                    "held": None, "st_t": None, "from_snap": True,
                }
                if aid:
                    dep["attempt_id"] = aid
                prev_l = live_dep.get(k)
                if prev_l is None or last_seen > prev_l[0] or (last_seen == prev_l[0] and hid < str(prev_l[1].get("host") or "")):
                    live_dep[k] = (last_seen, dep)
            elif jst in ("unknown", "done", "failed"):
                _seed_from_baseline(k)
                t1_v = j.get("end_ts") or rec.get("down_at") or last_seen
                ts_f = float(t1_v) if isinstance(t1_v, (int, float)) else 0.0
                ak = aid or f"__eph__:{hid}"
                dep_e: _Dependency = {
                    "st": "pending" if jst == "unknown" else jst,
                    "host": hid, "home": _dep_home_of(homes, hid),
                    "t1": None if jst == "unknown" else ts_f,
                    "eta": None, "held": None, "st_t": None, "from_snap": True,
                }
                if aid:
                    dep_e["attempt_id"] = aid
                # Phase 1: 同尝试归并，明确终态胜过 unknown
                per = per_att.setdefault(k, {})
                prev = per.get(ak)
                if prev is None:
                    per[ak] = (jst, ts_f, dep_e)
                else:
                    pst, pts, _ = prev
                    if pst != "unknown" and jst == "unknown":
                        pass
                    elif pst == "unknown" and jst != "unknown":
                        per[ak] = (jst, max(pts, ts_f), dep_e)
                    elif ts_f > pts or (ts_f == pts and (hid, str(aid or "")) < (str(prev[2].get("host") or ""), str(prev[2].get("attempt_id") or ""))):
                        per[ak] = (jst, ts_f, dep_e)

    # Phase 2: 跨尝试裁决，对输入排列 100% 不变
    for k in touched:
        if k in live_dep:
            _, ldep = live_dep[k]
            # 若同主机同尝试已有明确终态，允许该终态覆盖在线 pending（兼容单机收尾瞬间）
            l_aid = ldep.get("attempt_id")
            l_host = ldep.get("host")
            per = per_att.get(k) or {}
            fin = next((d for st, _, d in per.values() if st in ("done", "failed") and d.get("host") == l_host and (not l_aid or d.get("attempt_id") == l_aid)), None)
            jobs_out[k] = fin if fin is not None else ldep
            continue
        per = per_att.get(k)
        if not per:
            continue
        max_ts = max(ts for _, ts, _ in per.values())
        tied = [(ak, st, ts, d) for ak, (st, ts, d) in per.items() if ts == max_ts]
        sts = {st for _, st, _, _ in tied}
        if len(tied) > 1 and (len(sts) > 1 or "unknown" in sts):
            pick = sorted(tied, key=lambda x: (str(x[3].get("host") or ""), str(x[0])))[0][3]
            jobs_out[k] = {
                "st": "pending", "host": pick["host"], "home": pick["home"],
                "t1": None, "eta": None, "held": None, "st_t": None, "from_snap": True,
            }
        else:
            win = sorted(tied, key=lambda x: (str(x[3].get("host") or ""), str(x[0])))[0][3]
            jobs_out[k] = win


def _overlay_worker_todo(
    jobs_out: dict[_JobKey, _Dependency],
    live_worker: dict[str, _LiveWorker],
    proj_filter: set[str] | None,
    prog: dict[_JobKey, DB.JsonRow],
) -> list[DB.JsonRow]:
    """叠加实时 worker status.todo / plan（含 slot、held、st_t 及跨主机成环检测所需车道拓扑），并返回去重后的车道列表。
    同盘共享物理清单（经 pure.lane_file_key / dedup_lane_replicas）跨机归组并按新鲜度选唯一有拓扑副本；
    容器本地盘私有清单与独立主机的各台各列，互不合并（#870/#897）。"""
    lane_replicas: list[tuple] = []
    worker_pending: dict[tuple[str, str], tuple[str, float]] = {}
    # 按新鲜度排序：更新鲜的主机优先占据同任务 pending 归属及同盘共享清单唯一拓扑（#870）
    for hid, lw in sorted(live_worker.items(), key=lambda item: lane_authority_rank(item[0], item[1]["age"], bool(item[1].get("deps_typed")), prefer_local=False)):
        st_t = lw["st_t"]
        is_stale = lw["stale"]
        plan_ends = lw["plan_ends"]
        for ln in lw["todo"]:
            pid = str(ln["project"])
            if proj_filter is not None and pid not in proj_filter:
                continue
            cleaned = clean_dep_lane(ln, project=pid, host=hid, home=lw["home"], deps_typed=bool(lw.get("deps_typed")))
            if cleaned is None:
                continue
            jnames = cleaned["jobs"]
            held = cleaned["held"]
            raw_deps = ln.get("deps") if isinstance(ln.get("deps"), dict) else {}
            lkey = lane_file_key(ln, lw.get("shared_roots"), home=lw["home"], project=pid)
            has_topo = bool(raw_deps or cleaned.get("deps_any") or len(jnames) > 1 or ln.get("gang"))
            lane_replicas.append((lkey, hid, lw["age"], bool(lw.get("deps_typed")), cleaned, has_topo, None))
            for nm in jnames:
                k = (pid, nm)
                cur = jobs_out.get(k)
                # 跨主机 clock_skew 归一化后的 st_t 与终态 t1 之间留 5s 容差，避免微小偏差误覆盖未完成 todo（同 Worker.dep_state）
                if cur and cur["st"] in ("done", "failed") and terminal_supersedes(cur.get("t1"), st_t, 5.0):
                    continue
                eta_v = None
                pj = prog.get(k)
                if pj and pj.get("eta_ts"):
                    eta_v = float(pj["eta_ts"])
                elif k in plan_ends and plan_ends[k] is not None:
                    eta_v = float(plan_ends[k])
                # 所有共享副本已投影同一落点，只按新鲜度选一次拓扑归属。
                cand_p = (hid, lw["age"])
                if pick_newer_pending(worker_pending.get(k), cand_p) is not cand_p:
                    continue
                worker_pending[k] = cand_p
                dep: _Dependency = {
                    "st": "pending",
                    "host": hid,
                    "home": lw["home"],
                    "t1": None,
                    "eta": eta_v,
                    "held": held,
                    "st_t": st_t if is_stale else None,
                    "from_snap": True,
                }
                if "plan_version" in lw:
                    dep["plan_version"] = lw["plan_version"]
                if cur and cur["st"] == "pending" and cur.get("host") == hid and "attempt_id" in cur:
                    dep["attempt_id"] = cur["attempt_id"]
                jobs_out[k] = dep

    # 同一共享清单取最新鲜的、产出拓扑的那份（只列在跑无依赖单行的副本不占位吞掉别的副本的未认领行与依赖边），
    # 并剥离排在其前更“新鲜”副本已覆盖任务名的旧依赖
    return [
        row for _, _, _, row in dedup_lane_replicas(
            lane_replicas, prefer_local=False, require_topology=True,
        )
    ]


def board_deps_snapshot(
    snap: DB.JsonRow | None = None,
    *,
    prev_snap: DB.JsonRow | None = None,
    ephemeral_recs: list[DB.JsonRow] | tuple[DB.JsonRow, ...] | None = None,
    prog: dict[_JobKey, DB.JsonRow] | None = None,
    projects: set[str] | list[str] | tuple[str, ...] | None = None,
    t: float | None = None,
    since_t: float | None = None,
    returned_ids: set[str] | None = None,
    host_homes: dict[str, tuple[str, str]] | None = None,
    host_skews: dict[str, float] | None = None,
) -> DependencySnapshot:
    """看板侧跨主机依赖状态聚合的唯一实现（#690 X1 / #731）：
    复用 _job_state_core（项目快照 + SQLite usage）并叠加实时临时实例与在线/宽限期内 worker todo/plan，
    供 overview._to_worker 下发 deps_board.json 与 queuectl._dep_status_context 共用。

    返回：
      {
        "t": float,
        "jobs": {(project, name): {"st": "done"|"failed"|"pending", "host": str, "home": (kind, key),
                                   "t1": float|None, "eta": float|None, "held": str|None, "st_t": float|None,
                                   "from_snap": bool}},
        "lanes": [{"project": str, "host": str, "home": (kind, key), "jobs": [...], "deps": {...}, "par": int, "held": str|None}],
      }
    """
    t = util.now() if t is None else float(t)
    snap = snap or {}
    prev_snap = prev_snap or {}
    prog = prog or {}
    ret_ids = set(returned_ids or ())
    proj_filter: set[str] | None = None
    if projects is not None:
        proj_filter = {str(p) for p in projects if p}
        if not proj_filter:
            return {"t": t, "jobs": {}, "lanes": []}

    snap_hosts = [e for e in (snap.get("hosts") or []) if isinstance(e, dict) and e.get("id")]
    prev_hosts_map = {str(e["id"]): e for e in (prev_snap.get("hosts") or []) if isinstance(e, dict) and e.get("id")}
    snap_gen, prev_gen = float(snap.get("generated") or t), float(prev_snap.get("generated") or 0.0)
    eph_recs = list(EP._load_all_cached()) if ephemeral_recs is None else [r for r in ephemeral_recs if isinstance(r, dict) and r.get("host_id")]

    homes, skews, eph_ids = _dep_homes_skews(
        snap_hosts, prev_hosts_map, eph_recs,
        snap_gen=snap_gen, prev_gen=prev_gen, t=t, host_homes=host_homes, host_skews=host_skews,
    )
    live_worker, fresh_worker_todos = _live_worker_todos(
        snap_hosts, prev_hosts_map, homes, skews, ret_ids, t=t, prev_gen=prev_gen,
    )
    usage_by_proj = _usage_by_proj(proj_filter, since_t, skews, eph_ids)
    baseline_unk_ts: dict[_JobKey, float] = {}
    jobs_out = _baseline_jobs(
        proj_filter, usage_by_proj, live_worker, fresh_worker_todos, eph_recs,
        prog, ret_ids, homes, skews, eph_ids, unk_ts=baseline_unk_ts,
    )
    _overlay_ephemeral(jobs_out, eph_recs, live_worker, proj_filter, prog, homes, t=t, unk_ts=baseline_unk_ts)
    lanes_res = _overlay_worker_todo(jobs_out, live_worker, proj_filter, prog)
    from . import colabpool as CLP
    cp_jobs, cp_lanes = CLP.waits_deps_overlay(proj_filter, t=t)
    for ck, cdep in cp_jobs.items():
        cur = jobs_out.get(ck)
        if cdep["st"] == "pending":
            if cur and cur["st"] in ("done", "failed") and terminal_supersedes(cur.get("t1"), t, 5.0):
                continue
            jobs_out[ck] = cast(_Dependency, cdep)
        else:
            # 仅覆盖同一 Colab 池旧投影或明确相同非空 attempt_id 的 pending，严禁仅凭物理 host_id 相等覆盖新复用 worker 的活动状态（终审 P1-4）
            c_home = cdep.get("home")
            c_pool = c_home[1] if isinstance(c_home, tuple) and len(c_home) == 2 else None
            c_aid = cdep.get("attempt_id")
            cur_aid = cur.get("attempt_id") if cur is not None else None
            same_exec = bool(
                cur is not None
                and not (c_aid and cur_aid and str(c_aid) != str(cur_aid))
                and (
                    cur.get("home") == c_home
                    or (c_pool is not None and cur.get("host") == c_pool)
                    or (bool(c_aid) and bool(cur_aid) and str(cur_aid) == str(c_aid))
                )
            )
            cur_is_stale_pending = bool(cur is not None and cur["st"] == "pending" and same_exec)
            if cur is None or cur_is_stale_pending or (cur["st"] != "pending" and (cdep.get("t1") or 0.0) >= (cur.get("t1") or 0.0)):
                jobs_out[ck] = cast(_Dependency, cdep)
    if cp_lanes:
        lanes_res = list(lanes_res) + cp_lanes
    return {"t": t, "jobs": jobs_out, "lanes": lanes_res}


def _k(k: _JobKey) -> str:
    return f"{k[0]}/{k[1]}"


class JobWatch:
    """labmon wait --job 的一次等待（#135）：每轮 check 读项目快照与全局快照，返回各任务 {(项目, 任务): {st, text, final}}。
    final 的条件（快照是上一轮采的，刚加的行、刚删掉 .done 重排的任务上一份快照里还是“找不到”“已跑完”，#56 同一教训）：
    - 这次等的过程中见过它在跑或排队、之后跑完了（done / failed）：当场算；
    - 其余的结束、找不到、不会再跑：要连着 JOB_CONFIRM 份开始等之后写出的快照都这样（看板那台不在内网的、有车道沿用上一次探针数据（stale）的那份不算：数据不是这一轮的）；
    - 开始等之后全局快照 wake 里新出现了它的 void:（作废、被挤掉，已重新排队）：当场算，st 为 voided；
    - 别的项目不在看板上（含已归档）：当场算 missing。
    快照里没有这一行、退到用量记录时，比最后一次真采到它在跑或排队的那份快照（live_g；不在内网、车道 stale 的不算）早 LIVE_SLACK_S 以上结束的记录
    不是这一次的结果（#614：搬家那一轮车道一度不在快照里，曾把前一日另一台同名任务的失败当成结果；留余量是因为 generated 是整轮采集结束时刻、记录的 t 是容器时钟）。
    被等的别的项目采集停了（collector_stale）记进 self.stale {collector_stale:<项目>: 那句}，wait 并进 wait_check 当告警报（本项目的 wait_check 自己报）。
    内部状态经 state() 交给客户端、下一次请求经 restore() 带回（#162：服务端不记会话）。overview：测试换一份全局快照用。"""

    live: set[_JobKey]
    streak: dict[_JobKey, tuple[str, set[float]]]
    final: dict[_JobKey, JobState]
    voids0: set[str] | None
    void_keys: set[str]
    stale: _Alerts

    def __init__(self, cfg: DB.JsonRow, out: Path, names: list[str], overview: Path | None = None, *, viewer: str | None = None) -> None:
        self.pid, self.out, self.ov, self.t0 = cfg["id"], out, overview, util.now()
        self.viewer = viewer
        self.keys: list[_JobKey] = list(dict.fromkeys(job_key(n, self.pid) for n in names))
        self.live, self.streak, self.final, self.voids0, self.void_keys, self.stale = set(), {}, {}, None, set(), {}
        self.attempts: dict[_JobKey, str] = {}
        self.live_g: dict[_JobKey, float] = {}          # 最后一次见到它在跑或排队的那份快照的 generated

    def state(self) -> WatchState:
        """要交给客户端带回的内部状态（JSON）。"""
        return {"attempt_id": {_k(k): aid for k, aid in self.attempts.items()},
                "t0": self.t0, "live": sorted(_k(k) for k in self.live), "live_g": {_k(k): g for k, g in sorted(self.live_g.items())}, "streak": {_k(k): [s, sorted(g)] for k, (s, g) in self.streak.items()},
                "final": {_k(k): v for k, v in self.final.items()}, "voids0": None if self.voids0 is None else sorted(self.voids0),
                "void_keys": sorted(self.void_keys)}

    def restore(self, st: Mapping[str, Any] | None) -> "JobWatch":
        """接着上一次请求的状态等（st 是上一次 state() 的，客户端原样带回；没有是刚开始等）。"""
        if st:
            key = lambda s: cast(_JobKey, tuple(s.split("/", 1)))     # noqa: E731
            self.t0 = float(st.get("t0") or self.t0)
            self.attempts = {key(s): v for s, v in (st.get("attempt_id") or {}).items() if isinstance(v, str) and v}
            self.live = {key(s) for s in st.get("live") or []}
            self.live_g = {key(s): float(g) for s, g in (st.get("live_g") or {}).items()}
            self.streak = {key(s): (v[0], set(v[1])) for s, v in (st.get("streak") or {}).items()}
            self.final = {key(s): {"st": v["st"], "text": v["text"]} for s, v in (st.get("final") or {}).items()}
            self.voids0 = None if st.get("voids0") is None else set(st["voids0"])
            self.void_keys = set(st.get("void_keys") or [])
        return self

    def name(self, k: _JobKey) -> str:
        return k[1] if k[0] == self.pid else f"{k[0]}/{k[1]}"

    def _merge_colab_pool_snap(self, p: str, snap: DB.JsonRow | None) -> DB.JsonRow | None:
        from . import colabpool as CLP
        viewer_pools = CLP.user_pool_ids(self.viewer) if self.viewer else None
        filtered = CLP.filter_project_snapshot_for_viewer(snap, self.viewer) if (isinstance(snap, dict) and self.viewer) else snap
        cp_lanes, cp_jobs, _ = CLP.waits_project_snapshot_overlay(p, viewer_pools=viewer_pools)
        if not cp_lanes:
            return filtered
        base = dict(filtered) if isinstance(filtered, dict) else {"id": p, "hosts": [], "lanes": [], "jobs": []}
        cp_lids = {ln["id"] for ln in cp_lanes}
        base["lanes"] = [ln for ln in (base.get("lanes") or []) if ln.get("id") not in cp_lids] + cp_lanes
        base["jobs"] = [j for j in (base.get("jobs") or []) if j.get("lane") not in cp_lids] + cp_jobs
        if not base.get("generated"):
            base["generated"] = util.now()
        return base

    def _snap(self, p: str) -> tuple[DB.JsonRow | None, str | None]:
        """项目 p 的快照，或它不在看板上的那句。本项目取 wait 的 out；别的项目取看板上登记的输出目录（projects.out_dir）。"""
        if p == self.pid:
            return self._merge_colab_pool_snap(p, load_json(self.out / "snapshot.json", None)), None
        if p in PJ.archived():
            return None, f"项目 {p} 已归档"
        try:
            cfg = PJ.load_cfg(p) if p in PJ.registered() else None
        except ConfigError:
            cfg = None
        if not cfg:
            return None, f"看板上没有项目 {p}"
        out = PJ.out_dir(p)
        snap = self._merge_colab_pool_snap(p, load_json(out / "snapshot.json", None))
        stale = collector_stale(cfg, snap, out)
        if stale:
            self.stale[f"collector_stale:{p}"] = f"等的任务所在的项目 {p}：{stale}"
        cyc, _ = _lane_cycle_alerts(snap)
        for ck, cm in cyc.items():
            self.stale[ck] = f"等的任务所在的项目 {p}：{cm}"
        return snap, None

    def check(self) -> dict[_JobKey, _WatchedJob]:
        glob = (load_json(self.ov, None) if self.ov else snapshot()) or {}
        keys = set(self.keys)
        voids = {w["key"]: w for w in glob.get("wake") or [] if tuple(w.get("job") or ()) in keys}
        if self.voids0 is None:
            self.voids0 = set(voids)
        skews: dict[str, float] = {}
        eph_ids: set[str] = set()
        for h in glob.get("hosts") or []:
            if not isinstance(h, dict) or not h.get("id"):
                continue
            hid = str(h["id"])
            hc = CP.caps_of_entry(h)
            if hc.source == "ephemeral" and hc.link == "push":
                eph_ids.add(hid)
            sk = h.get("clock_skew")
            if isinstance(sk, (int, float)) and not isinstance(sk, bool):
                skews[hid] = float(sk)
        norm_fn = (lambda raw_t, h_id: _to_board_ts(raw_t, str(h_id or ""), skews, eph_ids)) if skews else None
        cur: dict[_JobKey, JobState]
        cur, self.stale = {}, {}
        snaps: dict[_JobKey, tuple[DB.JsonRow | None, str | None]] = {}
        need_projs: set[str] = set()
        for k in self.keys:
            if k in self.final:
                continue
            bound_aid = self.attempts.get(k)
            v = next((
                w for key, w in voids.items()
                if key not in self.voids0 and tuple(w["job"]) == k
                and (not bound_aid or w.get("attempt_id") == bound_aid)
            ), None)
            if v:
                self.void_keys.add(v["key"])
                self.final[k] = {"st": "voided", "text": f"作废：{v['msg']}（要接着等就再挂 labmon wait --job {self.name(k)}）"}
                continue
            snap, gone = self._snap(k[0])
            snaps[k] = (snap, gone)
            if gone:
                self.final[k] = {"st": "missing", "text": gone}
                continue
            js = [j for j in (snap or {}).get("jobs", []) if j["id"] == k[1] and not j.get("from_usage")]
            has_live = any(j.get("status") in _PENDING and _attempt_matches(j, bound_aid) for j in js)
            if not has_live:
                need_projs.add(k[0])
        raw_rows: list[_UsageRow] = DB.query_usage(projects=need_projs, since_t=util.now() - USAGE_KEEP_S) if need_projs else []
        rows: list[_UsageRow] = []
        for rh, rr in raw_rows:
            if skews and rh not in eph_ids and rh in skews:
                nt = _to_board_ts(rr.get("t"), rh, skews, eph_ids)
                rows.append((rh, dict(rr, t=nt) if nt is not None else rr))
            else:
                rows.append((rh, rr))
        for k in self.keys:
            if k in self.final:
                continue
            snap, _ = snaps[k]
            aid = self.attempts.get(k)
            seen_g = self.live_g.get(k, 0)
            relevant = [(h, r) for h, r in rows if (r.get("p"), r.get("n")) == k and (aid or (r.get("t") or 0) > seen_g - LIVE_SLACK_S)]
            if aid is None:
                core = _job_state_core(snap, k[1], relevant, attempt_id=None, norm_ts=norm_fn)
                if core["st"] in ("running", "queued", "blocked", "unknown") or (core["job"] or {}).get("job_id"):
                    src = core["job"] or (core["row"][1] if core["row"] else {})
                    if bound := DB.row_attempt_id(src):
                        self.attempts[k] = aid = bound
                        relevant = [(h, r) for h, r in rows if (r.get("p"), r.get("n")) == k]
            st = cur[k] = job_state(snap, k[1], relevant, attempt_id=aid, norm_ts=norm_fn)
            # 指定旧 attempt_id 在任务重跑后从当前行移出时，直接读取 SQLite colab_attempts 历史终态（P1-16）
            if aid and st["st"] in ("unknown", "missing"):
                from . import colabpool as CLP
                v_pools = CLP.user_pool_ids(self.viewer) if self.viewer else None
                _, _, att_map = CLP.waits_project_snapshot_overlay(k[0], viewer_pools=v_pools, attempt_id=aid)
                att_hit = att_map.get(aid)
                if att_hit and att_hit.get("id") == k[1] and att_hit.get("status") in ("done", "failed"):
                    ast = str(att_hit["status"])
                    rc_s = f"（rc={att_hit['rc']}）" if att_hit.get("rc") is not None else ""
                    st = cur[k] = cast(JobState, {
                        "st": ast,
                        "text": f"历史尝试 {aid} 已{'完成' if ast == 'done' else '失败'}{rc_s}（{att_hit.get('host') or ''}）",
                    })
            if st["st"] == "unknown":
                self.streak.pop(k, None)
                continue
            gen = (snap or {}).get("generated") or 0
            if st["st"] in ("running", "queued"):
                self.live.add(k)
                if _fresh_live(snap, k[1]):              # 沿用旧数据的（不在内网、探针失败的车道）不推进：快照时刻新、数据却是旧的，会挡掉真在那之后结束的记录
                    self.live_g[k] = max(seen_g, gen)
                self.streak.pop(k, None)
                continue
            if k in self.live and st["st"] in ("done", "failed"):
                self.final[k] = st
                continue
            old = self.streak.get(k)
            seen = old[1] if old and old[0] == st["st"] else set()
            if gen > self.t0 and not (snap or {}).get("lan") and not any(ln.get("stale") for ln in (snap or {}).get("lanes", [])):
                seen = seen | {gen}
            self.streak[k] = (st["st"], seen)
            if len(seen) >= JOB_CONFIRM:
                self.final[k] = st
            else:
                cur[k] = cast(JobState, dict(st, text="还在确认（快照里已是这样，等下一轮采集）：" + st["text"]))
        return self._delivery(cur)

    def _delivery(self, cur):
        """计算终态独立保留，交付进度和本人链接每次重新投影，不进入游标。"""
        from .colab_pool import drive_plan
        by_project = {}
        for project, _ in self.keys:
            if project not in by_project:
                attempts = {}
                for (p, name), aid in self.attempts.items():
                    if p == project:
                        attempts.setdefault(aid, set()).add(name)
                by_project[project] = drive_plan.results(project, self.viewer, attempts=attempts)
        out = {}
        for k in self.keys:
            final = k in self.final
            row = cast(JobState, dict(self.final[k] if final else cur[k]))
            info = by_project[k[0]].get(self.attempts.get(k))
            if info and row["st"] in ("done", "failed", "voided", "running"):
                row.update(info)
                result = info["drive_result"]
                if row["st"] != "running":
                    final = not drive_plan.waiting(result)
                    if not final:
                        self.final.pop(k, None)
                        self.live.add(k)
                        row["text"] += "，产物交付正在抢救" if result["state"] == "rescuing" else "，正在回传产物与完整日志"
                    elif result["state"] == "expired":
                        row["text"] += "，交付窗口到期，产物与日志未确认"
                    else:
                        self.final[k] = {"st": row["st"], "text": row["text"]}
            out[k] = cast(_WatchedJob, dict(row, final=final))
        return out


class Busy(Exception):
    """同时挂着的长轮询已满（SLOTS）：接口回 503，客户端退避再来。"""


class AccountBusy(Busy):
    """这个账号同时挂着的已有 ACCOUNT_SLOTS 个（#18）：是他自己挂多了，接口回 429，命令行照实报、不退避。"""


_SLOTS = threading.BoundedSemaphore(SLOTS)
_HELD: dict[str, int] = {}                     # 账号 → 此刻挂着几个（只记限了数的普通账号）
_ACTIVE: dict[str, int] = {}                   # 项目 id → 当前进程内在途且已通过排他认领的 wait 长轮询数（is_active / gone_since 读）
_COMMITTING: dict[str, int] = {}               # 项目 id → 已通过 _wait 准备写出并提交 reported/_RIDS 的在途投递数（#1228）
_RIDS: dict[str, tuple[float, WaitResult]] = {}      # 请求号 → (回话的时刻, 回话)
_RID_LOCK = threading.Lock()
_COMMIT_COND = threading.Condition(_RID_LOCK)  # 与 _RID_LOCK 共用同一互斥锁；仅在未持 PJ._reg_locked() 时等待，严格保持单向锁序


def wake_commit_waiters() -> None:
    """服务端停机/重启前立即唤醒等待投递提交屏障的 /api/wait 请求（#1228）。"""
    with _COMMIT_COND:
        _COMMIT_COND.notify_all()


def _wait_committing(pid: str, stop_ev: threading.Event | None, timeout: float = 5.0) -> None:
    """在已持 _COMMIT_COND（_RID_LOCK）时小步等待同项目在途提交完成；同时响应 wake_commit_waiters() 与独立 stop_ev。"""
    if _COMMITTING.get(pid, 0) <= 0:
        return
    deadline = time.monotonic() + timeout
    while _COMMITTING.get(pid, 0) > 0 and not (stop_ev is not None and stop_ev.is_set()):
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            break
        _COMMIT_COND.wait(timeout=min(rem, 0.05))


@contextmanager
def _claim_window(pid: str, stop_ev: threading.Event | None) -> Iterator[None]:
    """在登记锁内复核在途响应，保持到本次领取登记完成。等前次响应时放开登记锁。"""
    while True:
        with PJ._reg_locked():
            with _RID_LOCK:
                pending = _COMMITTING.get(pid)
            if not pending:
                yield
                return
        with _COMMIT_COND:
            _wait_committing(pid, stop_ev)
            if _COMMITTING.get(pid) or (stop_ev is not None and stop_ev.is_set()):
                raise Busy("上一次等待响应尚未提交或服务正在重启，请稍后重试")


def _sig(out: Path, w: JobWatch | None) -> tuple[Any, ...]:
    """判告警要读的文件的修改时刻与 Colab 池队列/成员版本（不含余额噪声，成员变化即时失效重判，P1-04/P2-08）。"""
    from . import colabpool as CLP
    others = sorted({k[0] for k in w.keys if k[0] != w.pid}) if w else []
    files = tuple(file_sig(p) for p in [out / "snapshot.json", state_dir() / "snapshot.json", state_dir() / "projects.json"]
                  + [PJ.out_dir(p) / "snapshot.json" for p in others if PJ.ID_RE.fullmatch(p)])
    return (*files, CLP.viewer_pools_sig(w.viewer if w else None))


def wait(pid: str, names: list[str] | None = None, watch: Mapping[str, Any] | None = None, hold: float = 0, extra: _Alerts | None = None,
         rid: str | None = None, overview: Path | None = None, account: str | None = None,
         session: str | None = None, take: bool = False, who: str | None = None, wid: str | None = None,
         stop_ev: threading.Event | None = None,
         on_deliver: Callable[[WaitResult], None] | None = None) -> WaitResult:
    """POST /api/wait（#162）：判一次，有新告警或等的任务都有结果就回，否则挂着（最多 hold 秒，不超过 HOLD_MAX）等相关文件变了再判。
    回 {new: {key: msg}, jobs: [{name, st, text, final}]（按等的顺序）, watch: JobWatch 的状态（客户端下次带回）, done: 等的任务是不是都有了结果}。
    session：会话标识（client.session_id 的哈希），who：账号名，take：labmon wait --take（_claim：一个项目只让一个会话等，别的会话来抛 Refused(409)），
    wid：普通 wait 的实例标识（同一会话只留一个普通 wait，新接替旧；wait --job 忽略它，#165）；stop_ev：服务端停机事件，置位时立刻抛 Busy（503）释放长轮询（#526）；
    on_deliver：可选写出回调（/api/wait 传入写出并 flush socket）；提供时仅在回调无异常成功后才提交 reported 与 _RIDS 缓存，防写出断连提前消费告警（#1146）。
    项目没登记抛 projects.Refused(404)；挂着的满了抛 Busy；account（普通账号的名字，管理员不传）同时挂着的已满 ACCOUNT_SLOTS 个抛 AccountBusy。rid 见模块说明。"""
    if stop_ev is not None and stop_ev.is_set():
        raise Busy("看板服务正在重启，请稍后重试")
    if who and rid:
        from .colab_pool.views import viewer_pools_sig
        rid = repr((rid, who, pid, viewer_pools_sig(who)))
    cached_res: WaitResult | None = None
    with _COMMIT_COND:
        _wait_committing(pid, stop_ev, timeout=5.0)
        if stop_ev is not None and stop_ev.is_set():
            raise Busy("看板服务正在重启，请稍后重试")
        now = util.now()
        for rk in [rk for rk, (t, _) in _RIDS.items() if t < now - RID_KEEP_S]:
            del _RIDS[rk]
        if rid and rid in _RIDS:
            cached_res = _RIDS[rid][1]
        else:
            if account and _HELD.get(account, 0) >= ACCOUNT_SLOTS:
                raise AccountBusy(f"你这个账号同时挂着的 labmon wait 已有 {ACCOUNT_SLOTS} 个（上限）：先停掉用不着的会话里的 wait，再挂这一个")
            if account:
                _HELD[account] = _HELD.get(account, 0) + 1
    if cached_res is not None:
        if on_deliver is not None:
            on_deliver(cached_res)
        return cached_res
    defer = on_deliver is not None
    committing = [False]
    try:
        try:
            PJ.require(pid)
            if not _SLOTS.acquire(blocking=False):
                raise Busy(f"看板上同时挂着的 labmon wait 已有 {SLOTS} 个，稍后再来")
            try:
                r, pending_keys, cur_keys, sf = _wait(
                    pid, names or [], watch, max(0.0, min(float(hold or 0), HOLD_MAX)),
                    extra or {}, overview, session, take, who, wid, stop_ev=stop_ev, defer_commit=defer,
                    rid=rid, committing=committing,
                )
            finally:
                _SLOTS.release()
        finally:
            if account:
                with _RID_LOCK:
                    _HELD[account] -= 1
                    if not _HELD[account]:
                        del _HELD[account]
        if on_deliver is not None:
            on_deliver(r)
            if pending_keys:
                commit_delivery(pid, sf, pending_keys, cur_keys, rid=rid, result=r)
            elif rid:
                with _RID_LOCK:
                    _RIDS[rid] = (util.now(), r)
    finally:
        if committing[0]:
            with _COMMIT_COND:
                n = _COMMITTING.get(pid, 0) - 1
                if n > 0:
                    _COMMITTING[pid] = n
                else:
                    _COMMITTING.pop(pid, None)
                _COMMIT_COND.notify_all()
    return r


def _wait(pid: str, names: list[str], watch: Mapping[str, Any] | None, hold: float, extra: _Alerts, overview: Path | None,
          session: str | None = None, take: bool = False, who: str | None = None, wid: str | None = None,
          stop_ev: threading.Event | None = None,
          defer_commit: bool = False,
          rid: str | None = None,
          committing: list[bool] | None = None) -> tuple[WaitResult, list[str], set[str], Path]:
    with PJ._reg_locked():
        PJ.require(pid)
        cfg = PJ.load_cfg(pid)
        registration = PJ.meta(pid)
    out = PJ.out_dir(pid)
    sf = state_file(out)
    w = JobWatch(cfg, out, names, overview, viewer=who).restore(watch) if names else None
    plain_wid = None if names else wid
    mono_end = time.monotonic() + hold
    sig, last_mono, nap, mine, active = None, None, stop_ev if stop_ev is not None else threading.Event(), False, False
    try:
        while True:
            if stop_ev is not None and stop_ev.is_set():
                raise Busy("看板服务正在重启，请稍后重试")
            mono_now = time.monotonic()
            s = _sig(out, w)
            if s != sig or last_mono is None or mono_now - last_mono >= POLL_S or mono_now >= mono_end:
                sig, last_mono = s, mono_now
                st: dict[_JobKey, _WatchedJob] = w.check() if w else {}
                cur_keys: set[str] = set()
                with _claim_window(pid, stop_ev):
                    now = util.now()
                    PJ.require(pid)
                    with _RID_LOCK:
                        if rid and rid in _RIDS:
                            return _RIDS[rid][1], [], set(), sf
                    if PJ.meta(pid) != registration:
                        raise PJ.Refused(409, f"项目 {pid} 的登记已变化，请重新运行 labmon wait")
                    _claim(pid, sf, session, who, take and not mine, mine, now, plain_wid)    # 别的会话在等、或本会话已被新普通 wait 接替就挡下，不领告警（#142、#165）
                    mine = True
                    if not active:
                        with _RID_LOCK:
                            _ACTIVE[pid] = _ACTIVE.get(pid, 0) + 1
                        active = True
                    done = bool(st) and all(x["final"] for x in st.values())
                    job_active = bool(w) and not done and any(x["st"] in ("running", "queued") for x in st.values())
                    notes: _Alerts = {}
                    raw_new = wait_check(
                        cfg, out, sf, overview, {**(w.stale if w else {}), **extra},
                        commit=not defer_commit, out_current=cur_keys, out_notes=notes,
                        job_active=job_active, viewer=who,
                    )
                    new = {k: m for k, m in raw_new.items() if k not in w.void_keys} if w else raw_new     # 等的任务的 void: 只在任务那段写
                    all_pending = [k for k in (*raw_new, *notes) if k != "archived"]
                    if new or notes or done or mono_now >= mono_end:
                        pending = all_pending if (defer_commit and all_pending) else []
                        res: WaitResult = {"new": new, "jobs": [{"name": w.name(k), **x} for k, x in st.items()] if w else [],
                                           "watch": w.state() if w else None, "done": done}
                        if notes:
                            res["notes"] = notes
                        if defer_commit and (pending or rid) and committing is not None:
                            with _RID_LOCK:
                                _COMMITTING[pid] = _COMMITTING.get(pid, 0) + 1
                                committing[0] = True
                        elif not defer_commit and rid:
                            with _RID_LOCK:
                                _RIDS[rid] = (util.now(), res)
                        return res, pending, cur_keys, sf
                if defer_commit and all_pending:
                    commit_delivery(pid, sf, all_pending, cur_keys)
            nap.wait(min(1.0, max(0.0, mono_end - mono_now)))
    finally:
        if active:
            with _RID_LOCK:
                n = _ACTIVE.get(pid, 0) - 1
                if n > 0:
                    _ACTIVE[pid] = n
                else:
                    _ACTIVE.pop(pid, None)
