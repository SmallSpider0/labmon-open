"""组内服务器的平台操作：看板服务里跑，只做本机页面上人点的操作（平台账号是全组共用的，见 docs/fleet.md）。

开机参数 boot.json（状态目录 overview/fleet/）：每台的作业名、资源池、镜像、端口映射、配置（CPU、内存、硬盘、GPU）、IP、
平台上的作业 id 与创建时间，以及平台“克隆”返回的整份配置（启动命令、挂载卷、规格 id 等，以后开机直接用它提交）。
来源有两个：与平台核对时读回的，或网页上作业详情里“Json 文件”复制下来导入的（labmon fleet import）。

与平台核对（sync）：登录（无有效会话时自动取码无感登录）→ 读作业列表 → 逐台（含自用主机）核对作业名、资源池、端口 22→port → 补克隆配置 → 汇总。
汇总写进 platform.json：平台上运行中的作业、没登记的作业、对不上的地方（含公用池超全组上限；各池台数页面由 fleetview 按登记现算，不存）。

续租（renew，可一次选几台，只登录一次）：登录 → 探测并核对（先各探一次，在跑实验或有未识别进程而页面上没确认的就停；
平台上找到作业、克隆配置；有一台不对就哪台都不动）→ 逐台：停止旧作业 → 提交新作业、等运行 → 等 ssh、开保活。
作业已被平台停掉的跳过停止，克隆同池最近一个同名作业重开（公用池先看全组上限）。
开保活（ka）：不碰平台，只 ssh 上去经 fleet.ka_start 开保活（与保活守护同一个脚本：GPU 上有别的进程不开，开后盯着让路）；续租停在最后一步时用它补。
关机（off）、换人（swap）、开新的（open）走同一条流程（run_swap），开机参数按“人 × 池 × 端口”拼（见 fleetboot.py）：
先核对（探旧服务器、在平台上找到旧作业、拼好新作业的配置、挑端口、数配额、逐项核对规格、挂载卷、镜像），有一项不对就什么都不动；
停旧作业 → 高频确认停下后 0 休眠直发新作业（停前已采样基线，遇释放同步延迟容量拒绝在短窗内乐观重试）→ 等运行 →
改主机清单（换人改 holder，开新的加一块；换给自己就把这台移成自用主机，自用主机换给别人就标成已归还）与开机参数
→ 等 ssh、开保活 → 给出连接信息。作业名缺省是使用人的名字，同名作业已在跑就加后缀（见 fleetboot.job_name）。
换人沿用原来那台的端口；开新的挑空闲端口，这人在这个池上次关掉的那台的端口优先。关机后从主机清单删掉这一台的登记（#632），
boot.json 里它的开机参数留着（池的模板作业、新的人默认）并记下 dropped（关机时刻、当时的使用人、端口、池：开新的沿用端口用）。
停旧作业、提交新作业这两步续租与换人、开机共用（stop_job、submit_job）：进度记在 op.json 这一台的 stop_sent / stopped / submit_sent / up，
平台明确没收提交的（Refused）把 submit_sent 清掉；出错时页面上这一台此刻的状态由 _note 按这几个标记写。
平台给的作业创建时间（createTime，"2026-11-05 10:00:00"）：比较按 config.parse_time 换成时刻，文案按 _created 写；
存进 boot.json、platform.json 的 created 照平台原文（页面上 fcr 自己截）。

平台会话：同一账号只保留一个登录，看板登录会把网页上的人顶下线，网页上有人登录也会让看板的令牌失效。
令牌存在钥匙串（与密码同一处），看板服务重启后接着用，48 小时到期；主看板低频探活并在临期、掉线或平台操作按需时自动无感续登，
按失败类型区分确定性错误立即硬熔断与瞬态故障长间隔（1h → 2h → 4h，最多 3 次）退避自愈，短时间异地反复互踢进入冷却/熔断暂停并告警转人工排查。
"""
from __future__ import annotations

import http.client
import json
import math
import os
import random
import re
import secrets
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, Callable, Container, Iterable, Iterator, Literal, Mapping, Protocol, Sequence, TypeVar, TypeVarTuple, TypedDict, Unpack, cast, overload

from . import i18n
from . import config as C
from . import caps as CP
from . import deploy as DP
from . import fleet as F
from . import fleetboot as FB
from . import fleetgrab as FG
from . import lease as LS
from . import platform as P
from . import projects as PJ
from . import renew as R
from . import util as UT
from .config import active_hosts, fmt_time, parse_time
from .health import lease_end, lease_severity
from .records import log_events
from .service import log, notify
from .state import cached_json, load_json, save_json, snapshot, write_atomic
from .users import person_of
from .util import now as board_now
from .worker import osutil as _WOS
from .workerctl import clear_overrides

if TYPE_CHECKING:
    _T = TypeVar("_T")
    _Args = TypeVarTuple("_Args")
    _Probe = Callable[[str], tuple[str | None, str]]
    _TCP = Callable[[str, int], bool]
    _CapacityProbe = Callable[[float, float], Literal["abort", "retry"] | None]
    _RunSSH = Callable[[dict, str], tuple[int, str]]
    _HostEdits = dict[str, Callable[..., object]]
    _Counts = tuple[int, dict[str, int]]
    _UnknownCounts = tuple[int, dict[str, int], list[dict]]
    _Quota = tuple[int, int | None, bool]
    _QuotaMap = tuple[int, int | None, bool, dict[str, int]]
    _Candidate = tuple[float, float, dict, bool, str, bool, str | None]
    _Caps = list[str] | tuple[str, ...] | set[str] | None

    class _Reconciliation(TypedDict):
        changes: list[tuple[str, str]]
        rows: list[dict]
        pools: dict[str | None, int]
        public: int
        issues: list[str]
        partial: bool

    class _ClearTarget(TypedDict, total=False):
        skip: set[str]
        target: dict

    class _MineProbe(Protocol):
        def __call__(self, hid: str, /, *, borrowed: bool) -> tuple[str | None, str]: ...

    # 用户模块仅在纳管入口延迟导入，此处只需要其拒绝异常。
    class _Users(Protocol):
        Denied: type[Exception]

    class _Clear(Protocol):
        def __call__(self, hid: str, /, *, home: str, borrow_only: bool, skip: set[str] = ...,
                     ssh_fn: _RunSSH | None, target: dict | None = None,
                     clear_queues: dict | None = None) -> tuple[bool, str]: ...

    class _Begin(Protocol):
        def __call__(self, sid: str, until: float | None, projects: Iterable[str] | None, /, *,
                     step: Callable[[str], None], light: bool, away: bool, account: str | None) -> str: ...

    class _Start(Protocol):
        def __call__(self, kind: str, cfg: dict, /, *, ids: list[str], **kw: object) -> None: ...

    class _Alert(Protocol):
        def __call__(self, s: dict, msg: str, holder_msg: str | None = None, /) -> None: ...

    class _Notify(Protocol):
        def __call__(self, messages: list[str], /, *, to: list[str]) -> None: ...

    class _Stop(Protocol):
        def __call__(self, hid: str, job: dict, /, *, actor: str, home: str | None, caps: _Caps) -> dict: ...

LOCK = threading.Lock()
_RELOGIN_LOCK = threading.Lock()        # 只保护共用账号的占用标记，网络请求在锁外执行
_PLATFORM_IDLE = threading.Condition(_RELOGIN_LOCK)
_PLATFORM_BUSY = False
_STARTING: set[threading.Thread] = set()  # op.json 发布到线程可判活之间，由 LOCK 保护
_POOL_REFRESH_LOCK = threading.Lock()   # 防止并发刷新穿透 60s 冷却并发打平台（#328）
_GRAB_TICK_LOCK = threading.Lock()      # 防止 Overview.once 与 _GrabScheduler 等多入口并发重入 auto_grab_tick 连刷平台（#1254）
POOL_REFRESH_COOL_S = 60         # 资源池余量只读刷新的冷却节流（秒，#328）
PROBE_INTERVAL_S = 5 * 3600      # 平台登录态低频探活间隔（4–6 小时，单次只读 pools()，失败即停不重试，#319）
SESSION_WARN_S = 12 * 3600       # 缺省临期阈值（12 小时）：JWT 距到期 ≤ lead_h 时标为即将过期（expiring）并触发自动续登
RELOGIN_MIN_GAP_S = 1800         # 两次临期自动续登的最短间隔（30 分钟），防止异常短寿 JWT 触发刷新死循环（#917）
RELOGIN_STORM_WIN_S = 2 * 3600   # 异地登录互踢统计窗口（2 小时）：窗口内掉线续登满上限后再次掉线直接升级熔断（#917）
RELOGIN_STORM_MAX = 2            # 2 小时内允许因掉线自动续登的上限次数（第 3 次掉线直接熔断转人工排查）
RELOGIN_BACKOFF_DELAYS = (3600, 7200, 14400)  # B 类瞬态平台/网络故障指数退避间隔：1h → 2h → 4h，最多自动重试 3 次（总跨度 7 小时，#934）
_TRANSIENT_CAPTCHA_RE = re.compile(
    r"(?:(?:验证码|captcha).{0,12}(?:过期|失效|超时|无效|为空|空值|不存在|已过|expired|invalid)"
    r"|(?:expired|invalid).{0,12}(?:验证码|captcha))",
    re.IGNORECASE,
)
_AUTH_DENY_RE = re.compile(r"(密码|账号|账户|用户|锁定|禁用|冻结|停用|password|locked|disabled|banned)", re.IGNORECASE)
PRE_RENEW_PROBE_S = 6 * 3600     # 开启自动续租且主机将在 6 小时内进入续租窗口时提前探活一次
PRE_RENEW_MIN_GAP_S = 1800       # 提前预探距上次登录/探活至少隔 30 分钟
SESSION_NOTIFY_DUE_S = 24 * 3600 # 提醒附带的临期主机窗口（≤ 24h）；未开自动运维且已失效时仅在此窗口有主机才推送
LEASE_PERIOD_TOL_S = 600         # 同一租期期号 lease_end 的判定容差（秒，与 renew.py 的 kept 一致）
RECOVER_DOWN_TOL_S = 60          # 同一次掉线事件 down_since 的判定容差（秒，#321）
RECOVER_ERR_COOL_S = 300         # 查询失败或列表截断无法确认停机时的短冷却（秒）
SUBMIT_CLOCK_SKEW_S = 300        # 历史截断无返回 ID 时识别新提交作业允许的服务端时钟偏差（秒）
FAULT_RECHECK_S = FG.MIN_INTERVAL_S
FAULT_RECHECK_MAX_PER_TICK = 8   # 单轮对已标 platform_fault 主机最多轻检台数（#1096）
RECOVER_RETRY_DELAYS_S = (120, 300, 600)                # 提交前瞬态错误有限次退避：2m → 5m → 10m（#1096）
SYNC_UNLISTED_DETAIL_LIMIT = 20                         # 单次核对最多只读补查未登记作业详情条数（防极端情况连刷，#1100）
RECOVER_WAIT_POOL_DELAYS_S = (FAULT_RECHECK_S,)
RECOVER_FALLBACK_S = 180
OP_GRACE_S = 240                 # 平台操作刚收尾或中途已发停/提请求后的交接宽限窗（4 分钟，覆盖容器重启与首次采集交接，#1150）
FAST_STOP_POLL_S = 0.2           # 续租/换人/换节点停旧确认的高频单作业轮询间隔（秒，仅用于 stop_job，#1507）
FAST_CAPACITY_RETRY_S = 4.0      # 停旧后 0 休眠直发遇平台池计数异步释放延迟导致明确容量拒绝的乐观重试短窗（秒，#1507）
FAST_CAPACITY_RETRY_INTERVAL_S = 0.15  # 上述短窗内的乐观重试间隔（秒，#1507）
MERGE_STOP_POLL_S = FAST_STOP_POLL_S
MERGE_CAPACITY_RETRY_INTERVAL_S = FAST_CAPACITY_RETRY_INTERVAL_S
MERGE_TARGET_CAPACITY_RETRY_S = 1.5  # 开启单卡保底时给多卡提交的重试窗口
MERGE_SPEC_PROBE_TIMEOUT_S = 0.4  # 单次余量探测最多占用的秒数
MERGE_SPEC_PROBE_DELAY_S = 0.3   # 等待同节点各卡异步释放，也是两次探测的最短间隔
_OP_GRACE_KINDS = frozenset({"renew", "recover", "swap", "move", "open", "grab", "merge"})
_WAKE_HOOK: Callable[[], None] | None = None


def set_wake_hook(fn: Callable[[], None] | None) -> None:
    """由 serve.py 注册工作台唤醒回调（通常为 overview.wake.set），供异步操作完成后无缝接力。"""
    global _WAKE_HOOK
    _WAKE_HOOK = fn


def clear_wake_hook(fn: Callable[[], None] | None = None) -> None:
    """清理已注册的工作台唤醒回调（仅当匹配或 fn 为 None 时清理）。"""
    global _WAKE_HOOK
    if fn is None or _WAKE_HOOK is fn:
        _WAKE_HOOK = None


def notify_overview_wake() -> None:
    """通知工作台尽快开始下一轮采集（供异步平台操作与临时实例释放确认共用）。"""
    fn = _WAKE_HOOK
    if fn is not None:
        try:
            fn()
        except Exception:  # noqa: BLE001 — 唤醒回调异常绝不影响主流程
            pass


def _trigger_wake() -> None:
    """在状态落盘且 op 锁释放后通知工作台尽快开始下一轮采集与接力，并同步唤醒独立抢卡调度器。"""
    notify_overview_wake()
    FG.notify_grab_wake()
_ACTIVE_COUNT_KEYS = ("waitingCount", "pendingCount", "queueCount", "startingCount", "creatingCount")
_ACTIVE_STATUS = frozenset({"0", "1", "6",
                            "running", "pending", "queued", "queueing", "waiting", "starting", "creating", "scheduling",
                            "运行中", "排队中", "等待中", "等待", "启动中", "调度中", "创建中"})
_FAILED_STATUS = frozenset({"failed", "fail", "error", "errored", "exception", "abnormal", "crashed", "aborted",
                            "terminated", "rejected", "killed",
                            "失败", "异常", "错误", "已失败", "运行失败", "启动失败", "创建失败", "调度失败", "已终止"})
_ROLE_STATUS_NAMES = {"0": "创建中", "1": "运行中", "2": "已结束", "3": "失败", "4": "暂停", "5": "已停止", "6": "等待中"}
_ROLE_ACTIVE_CODES = frozenset({"0", "1", "6"})
_ROLE_FAIL_CODES = frozenset({"3"})
_ROLE_TERMINAL_CODES = frozenset({"2", "4", "5"})
_ROLE_ALL_TERMINAL_CODES = _ROLE_TERMINAL_CODES | _ROLE_FAIL_CODES
_STOPPED_STATUS = _ROLE_ALL_TERMINAL_CODES | _FAILED_STATUS | frozenset({
    "stopped", "stop", "finished", "finish", "succeeded", "success", "done", "completed",
    "canceled", "cancelled", "paused", "已停止", "已结束", "停止", "已完成", "已取消", "暂停",
})
_FAIL_DETAIL_KEYS = ("errorMsg", "failReason", "errMsg", "reason", "remark", "message", "msg", "statusMsg")
SESS: dict = {"cli": None, "at": None, "user": None, "tried": False, "gen": 0, "manual_out_dir": None}   # 当前平台会话、世代与手动退出标记（绑定 state_dir 防测试串味）；读写都在 LOCK 里


@contextmanager
def _platform_slot(wait_s: float = 0.0) -> Iterator[bool]:
    """共用账号只放行一个调用方。仅操作线程按需登录时短等，其他入口忙时立即让路。"""
    global _PLATFORM_BUSY
    claimed = False
    if _RELOGIN_LOCK.acquire(timeout=wait_s):
        try:
            if _PLATFORM_IDLE.wait_for(lambda: not _PLATFORM_BUSY, timeout=wait_s):
                _PLATFORM_BUSY = claimed = True
        finally:
            _RELOGIN_LOCK.release()
    try:
        yield claimed
    finally:
        if claimed:
            with _PLATFORM_IDLE:
                _PLATFORM_BUSY = False
                _PLATFORM_IDLE.notify_all()


def _platform_busy() -> bool:
    """排空和记尝试前快速让路，最终由 start 原子占位。"""
    return _RELOGIN_LOCK.locked() or _PLATFORM_BUSY


def _is_mem_manual_logout() -> bool:
    """须在持 LOCK 时调用：判断当前状态目录下内存是否已标记手动退出。"""
    return bool(SESS.get("manual_out_dir")) and SESS.get("manual_out_dir") == str(F.state_dir())


class TransientBusyError(P.PlatformError):
    """会话锁或操作锁瞬态忙（如资源池刷新/后台续登进行中）：后台自动运维应暂缓到下轮重试，绝不记为本期失败。"""


class MaintenanceBusyError(TransientBusyError):
    """只有当前主机维护中，其他主机仍可续租。"""


def _is_transient_start_busy(exc: Exception) -> bool:
    if isinstance(exc, TransientBusyError):
        return True
    if not isinstance(exc, P.PlatformError):
        return False
    msg = str(exc)
    return any(k in msg for k in ("正在自动续登平台", "正在自动登录平台", "正在操作，等它做完", "马上要重启", "平台会话已失效或已退出"))
SYNC_STEPS = ["登录", "读作业列表", "核对各台", "补克隆配置", "读资源池与镜像", "汇总"]
RENEW_EACH = ["停止旧作业", "提交新作业、等运行", "等 ssh、开保活"]
TAIL_MINE = "等 ssh、拉起 worker"            # 自用主机续租的最后一步：保活由 worker 管
KINDS = ("sync", "renew", "ka", "off", "swap", "move", "open", "merge")  # 页面组内面板里的操作；借来用（borrow）、自动拉起（recover）与自动抢卡（grab*）同样走 op.json 串行锁
OP_NAMES: dict[str | None, str] = {
    "sync": "与平台核对", "renew": "续租", "ka": "开保活", "off": "关机", "swap": "换人",
    "move": "换节点", "open": "开机", "merge": "合并多卡", "borrow": "借来用", "recover": "自动拉起",
    "grab": "自动抢卡", "grab_reconcile": "抢卡核对", "grab_resolve": "抢卡善后",
}
_OP_NOTICE_KEYS: dict[str, str] = {
    "sync": "op_sync", "renew": "op_renew", "ka": "op_ka_start", "off": "op_off", "swap": "op_swap",
    "move": "op_move", "open": "op_open", "borrow": "op_borrow", "recover": "op_recover",
    "grab": "op_grab", "grab_reconcile": "op_grab_reconcile", "grab_resolve": "op_grab_resolve",
}
_STEP_NOTICE_KEYS: dict[str, str] = {
    "登录": "step_login", "读作业列表": "step_jobs", "核对各台": "step_check",
    "补克隆配置": "step_clone", "读资源池与镜像": "step_pools", "汇总": "step_summary",
    "探测并核对": "step_probe", "校验克隆配置": "step_validate", "停止旧作业": "step_stop_old",
    "提交新作业、等运行": "step_submit", "等 ssh、开保活": "step_wait_ka", "等 ssh、拉起 worker": "step_wait_worker",
}


def op_name(kind: str | None, lang: str = "zh-CN") -> str:
    """操作名唯一双语入口（OP_NAMES 为权威中文表，lang='en' 时走 notify 词典）。"""
    key = _OP_NOTICE_KEYS.get(kind or "")
    if not key:
        return str(OP_NAMES.get(kind, kind or ""))
    return i18n.notice(key) if lang == "zh-CN" else i18n.t("notify." + key, lang)


def _step_notice(step_name: str) -> str:
    if step_name in _STEP_NOTICE_KEYS:
        return i18n.notice(_STEP_NOTICE_KEYS[step_name])
    if "：" in step_name:
        head, tail = step_name.split("：", 1)
        if tail in _STEP_NOTICE_KEYS:
            return i18n.notice("step_pair", name=head, step=i18n.notice(_STEP_NOTICE_KEYS[tail]))
    return step_name


def boot() -> dict:
    return load_json(F.state_file("boot.json"), {})


def _alive(pid: object) -> bool:
    """检查 op.json 记录的看板进程是否存活：直接复用跨平台唯一实现 worker.osutil.is_pid_alive。"""
    if isinstance(pid, bool):
        return False
    if isinstance(pid, int):
        return _WOS.is_pid_alive(pid)
    if isinstance(pid, str):
        try:
            return _WOS.is_pid_alive(int(pid.strip()))
        except ValueError:
            return False
    return False


def _live(st: dict) -> bool:
    """记录的进程还在，本进程的操作还需有正在启动或存活的同名线程（同步占位 sync_op 以 _platform_busy 判活）。
    线程在收尾里再出错退出了（没来得及把 active 清掉），不算在做，否则 op.json 永远“正在操作”。"""
    if not _alive(st.get("pid")):
        return False
    if int(st["pid"]) != os.getpid():
        return True
    if st.get("sync_op"):
        return _platform_busy()
    name = f"fleet-{st.get('kind')}"
    with LOCK:
        if any(t.name == name for t in _STARTING):
            return True
    return any(t.name == name and t.is_alive() for t in threading.enumerate())


def op(*, _recover_grab: bool = True) -> dict:
    """当前（或上一次）操作的进度。做到一半看板服务重启了、或线程没了，就标成停在那一步。
    备用节点（not LS.primary()）严禁修改持久化 op.json 或写事件，只返回只读派生状态。"""
    st = load_json(F.state_file("op.json"), {})
    if st.get("active") and not _live(st):
        why, cut = "看板服务中途重启（或操作线程出错退出），操作停在这一步；平台与服务器此刻的状态要到平台上看", []
        if not LS.primary():
            ro = dict(st)
            ro["steps"] = [
                ({**x, "state": "err", "note": why} if isinstance(x, dict) and x.get("state") == "run" else x)
                for x in (st.get("steps") or [])
            ]
            ro.update(active=False, error=why, ended=_opt_ts(st.get("updated")) or _opt_ts(st.get("t0")) or round(board_now(), 3))
            return ro

        def f(d: dict[str, Any]) -> dict[str, Any]:
            if d.get("active") and not _live(d):
                for x in d.get("steps") or []:
                    if x["state"] == "run":
                        x.update(state="err", note=why)
                        cut.append(x["name"])
                # 使用最近已知动作时刻作为宽限起点，区分动作发生与发现崩溃时间，避免旧崩溃获新宽限
                act_t = _opt_ts(d.get("updated")) or _opt_ts(d.get("t0")) or round(board_now(), 3)
                d.update(active=False, error=why, ended=act_t, recovered_at=round(board_now()))
                cut.append(None)
            return d
        st = F.edit_state("op.json", f)
        if cut:
            _op_event("op_fail", st, f"停在「{cut[0] or '?'}」：{why}")
            if st.get("kind") == "recover" and LS.primary():
                _interrupt_recover_batch(st)
            if _recover_grab and st.get("kind") == "grab" and LS.primary():
                try:
                    _recover_orphaned_grab(board_now(), active_op=st)
                except Exception as exc:  # noqa: BLE001
                    log(f"恢复崩溃遗留抢卡任务出错：{exc}")
    return st


def op_view(kind: str, *, admin: bool = True, label_override: str | None = None) -> dict[str, str]:
    """在途平台操作与交接状态的唯一展示/脱敏口径（#562/#1150）：
    - 管理员保留完整操作类型与文案（有显式交接标签 label_override 时沿用，如“续租交接中”）；
    - 普通用户仅保留通用状态（renew → 续租中，其余平台操作统一脱敏为 maint / 维护中），不泄露他人隐私或管理调度细节。"""
    k = str(kind or "").strip()
    if admin:
        lbl = str(label_override or "").strip() or (f"{OP_NAMES.get(k, k)}中" if k else "平台操作中")
        return {"kind": k, "label": lbl}
    if k == "renew":
        return {"kind": "renew", "label": "续租中"}
    return {"kind": "maint", "label": "维护中"}


def _busy_ids(o: dict) -> set[str]:
    """主机登记和操作中新增的登记共用单机完成时刻。"""
    if not o.get("active"):
        return set()
    done = o.get("done_at")
    ids = {str(i) for key in ("ids", "extra_ids") for i in o.get(key) or [] if i}
    return ids.difference(done) if isinstance(done, dict) else ids


def busy_ops() -> dict[str, dict[str, str]]:
    """正在做平台操作的服务器（含自用主机）：{id: {"kind": 操作, "label": "<操作名>中"}}，没在做就空（op() 已把线程没了的标成停下）。
    批量操作中已单独完成并落盘 done_at 的主机立即退出忙态、转入单机独立交接宽限期，不被同批其他主机长等待遮蔽（#1150）。
    探测与保活守护（跳过它）、借用（不借）、掉线判定（工作台与项目采集共用，连不上是预期的）、自动预备续租（不预备）都问这一个。"""
    o = op()
    info = op_view(str(o.get("kind") or ""), admin=True)
    return {sid: dict(info) for sid in _busy_ids(o)}


def busy() -> dict[str, str]:
    """正在做平台操作的服务器（含自用主机）：{id: 操作}；基于 busy_ops() 唯一实现。"""
    return {sid: info["kind"] for sid, info in busy_ops().items()}


def _opt_ts(v: object) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0:
        return float(v)
    return None


def _archive_op_grace(old_op: dict[str, Any] | None, *, now: float | None = None) -> None:
    """在 dismiss() 清空或 start() 覆写 op.json 前，将仍在宽限期内的单机交接宽限持久化到 op_grace.json，
    避免收起结果或启动平台同步/他机操作提前清除当前主机的 240s 交接保护（#1150）。"""
    if not isinstance(old_op, dict) or str(old_op.get("kind") or "").strip() not in _OP_GRACE_KINDS:
        return
    if old_op.get("active"):
        return
    ts = board_now() if now is None else float(now)
    raw_srv = old_op.get("servers")
    srv_map: dict[str, Any] = raw_srv if isinstance(raw_srv, dict) else {}
    raw_done = old_op.get("done_at")
    done_map: dict[str, Any] = raw_done if isinstance(raw_done, dict) else {}
    cands = list(dict.fromkeys([
        *(str(i) for i in (old_op.get("ids") or []) if i),
        *(str(i) for i in (old_op.get("extra_ids") or []) if i),
        *(str(k) for k in done_map if k),
        *(str(k) for k in srv_map if k),
    ]))
    saved: dict[str, dict[str, Any]] = {}
    for cid in cands:
        g = host_op_grace(cid, now=ts, last_ok=None, cur_op=old_op, renew_st={}, allow_archived=False)
        if g is not None:
            saved[cid] = g
    if not saved:
        return

    def upd(st: dict[str, Any]) -> None:
        for k in list(st.keys()):
            v = st.get(k)
            if not isinstance(v, dict) or ts >= float(_opt_ts(v.get("until")) or 0):
                st.pop(k, None)
        st.update(saved)

    F.edit_state("op_grace.json", upd)


def _clear_op_grace(sid: str) -> None:
    """清除单台主机的已归档交接宽限（如提交前退避 no_handoff 收尾时防止旧宽限穿透）。"""
    key = str(sid or "").strip()
    if not key or not F.state_file("op_grace.json").exists():
        return
    F.edit_state("op_grace.json", lambda st: st.pop(key, None))


def host_op_grace(hid: str, *, fid: str | None = None, now: float | None = None,
                  last_ok: float | None = None, cur_op: dict | None = None,
                  renew_st: dict | None = None, allow_archived: bool = True) -> dict[str, Any] | None:
    """主机是否处于平台操作交接宽限期（唯一实现，overview / fleet / collect / fleetops 共用，#1150）：
    - 仅覆盖预期会停机/换容器/拉起的操作（_OP_GRACE_KINDS，排除纯 ka/sync/off/borrow）；
    - 批量操作按单机完成时间戳（done_at[sid]）独立计算，避免后续其他主机失败以整批 ended 覆盖已完成单机；
    - op.json 被收起（dismiss）或被下一操作覆写后，经 op_grace.json 延续未到期宽限（no_handoff 提交前退避除外）；
    - 允许采集起点略早于本轮内刚结束的操作（-60s <= now - end_t < OP_GRACE_S）；
    - 若主机已在交接点之后成功采集过一次（last_ok > since），宽限立即提前失效，绝不掩盖恢复后的真掉线；
    - 区分两类子态：
      1) handoff（操作正常收尾或单机已完成或 renew.json["done"] 刚落盘等待首次采集）：allow_recover=False；
      2) interrupted（操作中途失败但已发停机/提交请求）：仅在已发停机且确认未发出提交（not submit_sent and not up）
         时置 allow_recover=True，允许 auto_recover 照常按门槛兜底保卡，同时抑制重复误导性掉线推送。"""
    ts = board_now() if now is None else float(now)
    cands = [x for x in dict.fromkeys((str(hid or "").strip(), str(fid or "").strip())) if x]
    if not cands:
        return None
    lok = _opt_ts(last_ok)

    o = op() if cur_op is None else cur_op
    skip_archived = False
    if isinstance(o, dict):
        is_active = bool(o.get("active"))
        kind = str(o.get("kind") or "").strip()
        ids = [str(i) for i in (o.get("ids") or []) if i]
        extra_ids = [str(i) for i in (o.get("extra_ids") or []) if i]
        raw_srv = o.get("servers")
        srv_map: dict[str, Any] = raw_srv if isinstance(raw_srv, dict) else {}
        raw_done_at = o.get("done_at")
        done_at_map: dict[str, Any] = raw_done_at if isinstance(raw_done_at, dict) else {}
        known_ids = list(dict.fromkeys([*ids, *extra_ids, *(str(k) for k in done_at_map if k)]))
        matched = next((c for c in cands if c in known_ids), None)
        if kind in _OP_GRACE_KINDS and matched is not None:
            srv_flags = srv_map.get(matched)
            flags = srv_flags if isinstance(srv_flags, dict) else {}
            per_host_done = _opt_ts(done_at_map.get(matched))
            if flags.get("no_handoff"):
                skip_archived = True
            # 提交前退避/候补（no_handoff=True）未实际动平台，绝不施加 240s 交接宽限以免拖长约定退避重试（#1150）
            else:
                # 批量进行中或已结束后，已单独完成的主机均仅按其自身完成时刻计 handoff，不被后续主机长等待或失败覆写
                if per_host_done is not None or (not is_active and flags.get("ka") and not o.get("error")):
                    end_t = per_host_done or _opt_ts(o.get("ended")) or _opt_ts(o.get("done"))
                    if end_t is not None and -60 <= ts - end_t < OP_GRACE_S and not (lok is not None and lok > end_t):
                        op_name = OP_NAMES.get(kind, kind)
                        return {
                            "kind": kind,
                            "label": f"{op_name}交接中",
                            "why": f"{op_name}刚完成，等待主机恢复连接",
                            "since": end_t,
                            "until": end_t + OP_GRACE_S,
                            "phase": "handoff",
                            "allow_recover": False,
                        }
                elif not is_active:
                    end_t = _opt_ts(o.get("ended")) or _opt_ts(o.get("done"))
                    if end_t is not None and -60 <= ts - end_t < OP_GRACE_S and not (lok is not None and lok > end_t):
                        op_name = OP_NAMES.get(kind, kind)
                        if not o.get("error"):
                            return {
                                "kind": kind,
                                "label": f"{op_name}交接中",
                                "why": f"{op_name}刚完成，等待主机恢复连接",
                                "since": end_t,
                                "until": end_t + OP_GRACE_S,
                                "phase": "handoff",
                                "allow_recover": False,
                            }
                        if any(flags.get(k) for k in ("stop_sent", "stopped", "submit_sent", "up")):
                            allow_rec = bool((flags.get("stop_sent") or flags.get("stopped"))
                                             and not flags.get("submit_sent") and not flags.get("up"))
                            why = (f"{op_name}中断交接中，等待恢复或自动拉起" if allow_rec
                                   else f"{op_name}中断交接中，等待确认新作业状态")
                            return {
                                "kind": kind,
                                "label": f"{op_name}交接中",
                                "why": why,
                                "since": end_t,
                                "until": end_t + OP_GRACE_S,
                                "phase": "interrupted",
                                "allow_recover": allow_rec,
                            }

    if allow_archived and not skip_archived:
        archived = cached_json(F.state_file("op_grace.json"), {})
        if isinstance(archived, dict):
            for c in cands:
                g = archived.get(c)
                if not isinstance(g, dict):
                    continue
                g_since = _opt_ts(g.get("since"))
                g_until = _opt_ts(g.get("until"))
                if (g_since is not None and g_until is not None
                        and -60 <= ts - g_since < OP_GRACE_S and ts < g_until
                        and not (lok is not None and lok > g_since)):
                    return dict(g)

    rst = R.state() if renew_st is None else renew_st
    done_map = (rst.get("done") or {}) if isinstance(rst, dict) else {}
    for cid in cands:
        rec = done_map.get(cid)
        if not isinstance(rec, dict):
            continue
        done_t = _opt_ts(rec.get("t"))
        if done_t is not None and -60 <= ts - done_t < OP_GRACE_S and not (lok is not None and lok > done_t):
            return {
                "kind": "renew",
                "label": "续租交接中",
                "why": "续租刚完成，等待主机首次采集",
                "since": done_t,
                "until": done_t + OP_GRACE_S,
                "phase": "handoff",
                "allow_recover": False,
            }
    return None


def _created(j: dict) -> str:
    """平台作业的 createTime 或开机记录的 created 按 MM-DD HH:MM 展示，无法解析时显示破折号。"""
    ts = parse_time(j.get("createTime", j.get("created")))
    return fmt_time(ts) if ts is not None else "—"


def _op_event(ev: str, st: dict, tail: str) -> None:
    """平台操作的开始、完成、停下记进记录：动到的服务器写进 host / hosts，使用人写进 who。"""
    if st.get("kind") == "borrow" and ev != "op_fail":   # 借来用的结果由 borrow.begin 记（kind borrow），这里只记停下
        return
    ids, what = st.get("ids") or [], st.get("what")
    name = OP_NAMES.get(st.get("kind"), st.get("kind"))
    msg = f"开始{name}{f'：{what}' if what else ''}" if ev == "op_start" else f"{name}{f'（{what}）' if what else ''}{tail}"
    log_events([{"kind": ev, "host": ids[0] if len(ids) == 1 else None, "hosts": ids if len(ids) > 1 else None,
                   "who": st.get("person"), "msg": msg}])


def platform_state() -> dict:
    return load_json(F.state_file("platform.json"), {})


def _restore() -> None:
    """看板服务刚起来：钥匙串里有还没到期的令牌就接着用（每个进程只试一次，受 LOCK 与世代 gen0 守卫防并发覆盖）。"""
    with LOCK:
        if SESS["cli"] is not None or SESS["tried"]:
            return
        SESS["tried"] = True
        gen0 = int(SESS.get("gen") or 0)
    try:
        url, user = platform_conf(F.conf() or {})
    except (P.PlatformError, C.ConfigError):
        return
    got = P.load_session(url, user)
    if got:
        with LOCK:
            if SESS["cli"] is None and int(SESS.get("gen") or 0) == gen0 and not _is_mem_manual_logout():
                SESS.update(cli=got[0], at=got[1], user=user, gen=gen0 + 1)


def _probe_state() -> dict:
    return load_json(F.state_file("session_probe.json"), {})


def _relogin_conf(cfg: dict | None = None) -> tuple[bool, float, int]:
    """自动续登配置唯一读取口径：(auto_relogin, lead_h, cool_min)。"""
    if cfg is None:
        try:
            cfg = F.conf()
        except C.ConfigError:
            cfg = None
    c = cfg or {}
    en = bool(c.get("auto_relogin", True))
    try:
        lead_h = float(c.get("auto_relogin_lead_h", 12))
    except (TypeError, ValueError):
        lead_h = 12.0
    try:
        cool_min = int(c.get("auto_relogin_cool_min", 30))
    except (TypeError, ValueError):
        cool_min = 30
    return en, max(1.0, lead_h), max(5, cool_min)


def _mark_session_ok(at: float, *, expect_cli: P.Client | None = None) -> None:
    def f(d: dict[str, Any]) -> None:
        if expect_cli is not None:
            with LOCK:
                if SESS.get("cli") is not expect_cli:
                    return
        d.update(probe_t=round(at), probe_err=None, lost_at=None, lost_why=None, lost_kind=None)
        d.pop("notified", None)
    F.edit_state("session_probe.json", f)


def session(now: float | None = None, cfg: dict | None = None) -> dict:
    """平台登录态唯一摘要（#319/#917/#934）：返回登录态、有效期、探活与自动续登熔断/退避/冷却/手动退出状态。"""
    _restore()
    now = UT.now() if now is None else now
    auto_relogin, lead_h, cool_min = _relogin_conf(cfg)
    warn_s = lead_h * 3600
    ps = _probe_state()
    rl = cast(dict, ps.get("relogin")) if isinstance(ps.get("relogin"), dict) else {}
    with LOCK:
        cli, at, mem_manual_out = SESS["cli"], SESS["at"], _is_mem_manual_logout()
    until = P.token_exp(cli.token, at) if cli is not None else None
    # 短寿令牌防反复登录护栏：已知签发总时长 ttl 时将临期窗口钳位至不超过 ttl*0.5（≥600s），避免 lead_h>=ttl 导致每 30m 重登风暴
    eff_warn_s = min(warn_s, max(600.0, (until - at) * 0.5)) if (at is not None and until is not None and until > at) else warn_s
    if cli is not None:
        if until is not None and until - now <= 600:
            st = "expired"
        elif until is not None and until - now <= eff_warn_s:
            st = "expiring"
        else:
            st = "ok"
    else:
        st = "expired" if ps.get("lost_at") else "none"
    tripped = bool(rl.get("tripped"))
    cool_until = rl.get("cooldown_until")
    in_cool = bool(cool_until and float(cool_until) > now)
    manual_logout = (bool(rl.get("manual_logout")) or mem_manual_out) and cli is None
    bo_raw = rl.get("backoff") if isinstance(rl.get("backoff"), dict) else None
    bo_att = int(bo_raw.get("attempts") or 0) if bo_raw else 0
    bo_next = bo_raw.get("next_retry_at") if bo_raw else None
    in_backoff = bool(not tripped and not in_cool and not manual_logout and auto_relogin and bo_att > 0 and bo_next is not None)
    if tripped:
        rl_state = "tripped"
    elif in_cool:
        rl_state = "cooldown"
    elif manual_logout:
        rl_state = "manual_logout"
    elif in_backoff:
        rl_state = "backoff"
    elif not auto_relogin:
        rl_state = "off"
    else:
        rl_state = "ok"
    backoff_info = (
        {
            "attempts": bo_att,
            "max_attempts": len(RELOGIN_BACKOFF_DELAYS),
            "next_retry_at": round(float(cast(float, bo_next))),
            "last_error": cast(dict, bo_raw).get("last_error"),
            "at": cast(dict, bo_raw).get("at"),
        }
        if in_backoff
        else None
    )
    return {
        "logged_in": cli is not None, "at": at, "until": until, "state": st,
        "probe_t": ps.get("probe_t"), "probe_err": ps.get("probe_err"),
        "lost_at": ps.get("lost_at") if st == "expired" else None,
        "lost_why": ps.get("lost_why") if st == "expired" else None,
        "auto_relogin": auto_relogin, "lead_h": lead_h, "cool_min": cool_min,
        "relogin_at": rl.get("at"), "relogin_reason": rl.get("reason"),
        "relogin_state": rl_state,
        "tripped": tripped,
        "tripped_at": rl.get("tripped_at") if tripped else None,
        "tripped_why": rl.get("tripped_why") if tripped else None,
        "tripped_kind": rl.get("tripped_kind") if tripped else None,
        "cooldown_until": round(float(cast(float, cool_until))) if in_cool else None,
        "cooldown_why": rl.get("cooldown_why") if in_cool else None,
        "backoff": backoff_info,
        "manual_logout": manual_logout,
    }


# ---------- 网页上的 Json 文件 ----------
def parse_jobjson(text: str) -> dict:
    """作业详情“Json 文件”的文本 → dict。它不是合法 JSON：数组元素前带 "0": 序号，还有多余的逗号。"""
    out, stack, i, n = [], [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            k = j + 1
            while k < n and text[k] in " \t\r\n":
                k += 1
            if stack and stack[-1] == "[" and k < n and text[k] == ":":
                i = k + 1                                 # 数组里的 "0": 序号，去掉
                continue
            out.append(text[i:j + 1])
            i = j + 1
            continue
        if c in "[{":
            stack.append(c)
        elif c in "]}" and stack:
            stack.pop()
        out.append(c)
        i += 1
    return json.loads(re.sub(r",(\s*[}\]])", r"\1", "".join(out)))


def _roles_gpu_total(roles: list[dict] | None) -> int | None:
    """从平台作业角色列表（workTaskRoleVOList / cli.roles 返回）汇总正整数 gpuTotal 总卡数；
    空列表或任一角色缺失有效正整数卡数时返回 None（不返回残缺局部和）。"""
    role_rows = [role for role in (roles or []) if isinstance(role, dict)]
    if not role_rows:
        return None
    total = 0
    for role in role_rows:
        g = FB._pos_gpus(role.get("gpuTotal"))
        if g is None:
            return None
        total += g
    return total


def from_detail(d: dict) -> dict:
    """作业详情（Json 文件，或 getWorkTaskInfo 的返回）→ 开机参数里的字段。
    多 role 作业须所有角色均具正整数 gpuTotal 才汇总为总卡数，单 role 行为完全兼容原语义。"""
    roles = [x for x in (d.get("workTaskRoleVOList") or []) if isinstance(x, dict)]
    r = roles[0] if roles else {}
    pm = r.get("portMap") or {}
    if isinstance(pm, str):
        try:
            pm = json.loads(pm)
        except ValueError:
            pm = {}
    gpu = _roles_gpu_total(roles) if len(roles) > 1 else r.get("gpuTotal")
    out = {"image": r.get("imageName"), "ip": r.get("ipAddress"), "ports": {str(k): str(v) for k, v in pm.items()},
           "cpu": r.get("cpuCoreNumber"), "memory": r.get("memory"), "disk": r.get("hardDisk"), "gpu": gpu,
           "container": r.get("containerId"), "role_id": r.get("id"), "pool": d.get("poolName"), "created": d.get("createTime"),
           "env": d.get("envMap") or None, "gpu_uuids": d.get("uuidList") or None}
    return {k: v for k, v in out.items() if v not in (None, {}, [])}


def import_json(sid: str, text: str, cfg: dict | None = None, t: float | None = None) -> dict:
    """把网页上复制的 Json 文件存成这一台的开机参数（核对端口与资源池，对不上就不存）。"""
    cfg = cfg if cfg is not None else F.conf()
    s = next((x for x in (cfg or {}).get("servers", []) if x["id"] == sid), None)
    if s is None:
        raise P.PlatformError(f"组内服务器里没有 {sid}")
    d = from_detail(parse_jobjson(text))
    if d.get("ports", {}).get("22") != str(s["port"]):
        raise P.PlatformError(f"Json 里的端口映射是 {d.get('ports')}，不是 22→{s['port']}，不像这一台的")
    if d.get("pool") and d["pool"] != s["pool"]:
        raise P.PlatformError(f"Json 里的资源池是 {d['pool']}，主机清单写的是 {s['pool']}")
    t = time.time() if t is None else t

    def f(b: dict[str, Any]) -> dict[str, Any]:
        e = b.setdefault(sid, {})
        e.update(d, holder=s["holder"], job=s["holder"], src="网页 Json 文件", t=round(t))
        return e
    return F.edit_state("boot.json", f)


# ---------- 平台会话 ----------
def platform_conf(cfg: dict) -> tuple[str, str]:
    """平台网址与账号：[fleet] 的 platform、platform_user，没写就用自用主机的（在用的优先；自用主机都关了取已归还的，开回来要登录）。"""
    url, user = cfg.get("platform"), cfg.get("platform_user")
    for h in C.all_hosts():
        url, user = url or h.get("platform"), user or h.get("platform_user")
    if not url or not user:
        raise P.PlatformError("[fleet] 或自用主机里要写 platform 与 platform_user")
    return url, user


def _classify_relogin_error(exc: Exception) -> tuple[bool, str]:
    """自动续登失败原因二分（唯一实现，#934）：返回 (is_transient, kind)。
    - A 类确定性错误（False）：AuthError、明确业务/账号拒绝 Refused（非验证码过期/空值）、除限流外的 HTTP 4xx 与其余未知 PlatformError → 立即永久硬熔断；
    - B 类瞬态故障（True）：TransientError、非 HTTPError 的 OSError/TimeoutError/URLError、HTTP 5xx 与明确验证码过期/失效/空值 → 长间隔有限次退避自愈。"""
    if isinstance(exc, P.AuthError):
        return False, "auth_error"
    if isinstance(exc, P.Refused):
        msg = str(exc)
        if _TRANSIENT_CAPTCHA_RE.search(msg) and not _AUTH_DENY_RE.search(msg):
            return True, "captcha_transient"
        return False, "auth_refused"
    if isinstance(exc, P.TransientError):
        return True, "transient"
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 429:
            return True, "transient"
        if 500 <= int(getattr(exc, "code", 0) or 0) <= 599:
            return True, "http_5xx"
        return False, "error"
    if isinstance(exc, (OSError, TimeoutError, http.client.HTTPException)):
        return True, "network"
    return False, "error"


def _trip_relogin(why: str, *, kind: str = "error", t: float | None = None, who: str | None = None,
                  expect_gen: int | None = None) -> bool:
    """确定性错误、异地高频互踢或瞬态退避耗尽时落盘永久硬熔断并记审计事件（绝不落盘密码/验证码/令牌）。
    传 expect_gen 时若期间发生手动退出或会话世代变更，则放弃覆盖 manual_logout 状态。"""
    with LOCK:
        if expect_gen is not None and int(SESS.get("gen") or 0) != expect_gen:
            return False
    now = round(UT.now() if t is None else t)
    aborted = False

    def f(d: dict[str, Any]) -> None:
        nonlocal aborted
        if expect_gen is not None:
            with LOCK:
                if int(SESS.get("gen") or 0) != expect_gen:
                    aborted = True
                    return
        rl = d.setdefault("relogin", {})
        rl.update(tripped=True, tripped_at=now, tripped_why=why, tripped_kind=kind, manual_logout=False)
        for k in ("cooldown_until", "cooldown_why", "backoff"):
            rl.pop(k, None)
    F.edit_state("session_probe.json", f)
    if aborted:
        return False
    log_events([{"kind": "login", "who": who, "msg": f"平台自动续登已暂停：{why}"}])
    return True


def _record_relogin_backoff(why: str, *, t: float | None = None, who: str | None = None,
                            expect_gen: int | None = None, advance: bool = True, retry_after: int = 0) -> dict | None:
    """记录 B 类瞬态平台/网络故障退避状态（1h → 2h → 4h，最多自动重试 3 次，总跨度 7 小时；#934）。
    - advance=True（后台自动续登触发）：递增 attempts；超过 3 次自动重试（第 4 次失败）升级为永久硬熔断 tripped（kind='backoff_exhausted'）；
    - advance=False（手动重连或操作按需触发）：进入或保留退避态但不额外消耗自动重试配额；
    - 严格受 expect_gen CAS 守卫，期间发生手动退出或会话变更则直接放弃写入并返回 None。"""
    with LOCK:
        if expect_gen is not None and int(SESS.get("gen") or 0) != expect_gen:
            return None
    now = round(UT.now() if t is None else t)
    aborted = False
    escalated = False
    res: dict = {}

    def f(d: dict[str, Any]) -> None:
        nonlocal aborted, escalated
        if expect_gen is not None:
            with LOCK:
                if int(SESS.get("gen") or 0) != expect_gen:
                    aborted = True
                    return
        rl = d.setdefault("relogin", {})
        if not advance:
            with LOCK:
                mem_out = _is_mem_manual_logout()
            cool_u = rl.get("cooldown_until")
            in_disk_cool = bool(cool_u and float(cool_u) > now)
            if mem_out or bool(rl.get("tripped")) or bool(rl.get("manual_logout")) or in_disk_cool:
                aborted = True
                return
        prev = rl.get("backoff") if isinstance(rl.get("backoff"), dict) else {}
        prev_n = int(prev.get("attempts") or 0)
        new_n = (prev_n + 1) if advance else max(1, prev_n)
        if advance and new_n > len(RELOGIN_BACKOFF_DELAYS):
            escalated = True
            err_msg = f"临时故障连续自动重试 {len(RELOGIN_BACKOFF_DELAYS)} 次仍失败（{why}），已自动暂停续登"
            rl.update(tripped=True, tripped_at=now, tripped_why=err_msg, tripped_kind="backoff_exhausted", manual_logout=False)
            for k in ("backoff", "cooldown_until", "cooldown_why"):
                rl.pop(k, None)
            res.update(state="tripped", kind="backoff_exhausted", error=err_msg, at=now)
            return
        delay_s = RELOGIN_BACKOFF_DELAYS[min(new_n, len(RELOGIN_BACKOFF_DELAYS)) - 1]
        next_at = now + delay_s
        if not advance and prev_n > 0 and prev.get("next_retry_at") and float(prev["next_retry_at"]) > now:
            next_at = round(float(prev["next_retry_at"]))
        next_at = max(next_at, now + retry_after)
        bo = {"attempts": new_n, "next_retry_at": next_at, "last_error": why, "at": now}
        rl.update(tripped=False, manual_logout=False, backoff=bo)
        for k in ("tripped_at", "tripped_why", "tripped_kind", "cooldown_until", "cooldown_why"):
            rl.pop(k, None)
        res.update(state="backoff", attempts=new_n, max_attempts=len(RELOGIN_BACKOFF_DELAYS),
                   next_retry_at=next_at, last_error=why, at=now)

    F.edit_state("session_probe.json", f)
    if aborted:
        return None
    if escalated:
        log_events([{"kind": "login", "who": who, "msg": f"平台自动续登已暂停：{res['error']}"}])
    else:
        log_events([{"kind": "login", "who": who,
                     "msg": f"平台自动续登遇临时故障，等待自动重试（第 {res['attempts']}/{res['max_attempts']} 次，下次重试 {fmt_time(res['next_retry_at'])}）：{why}"}])
    return res


def _auto_login(cfg: dict, *, reason: str, trigger: str = "auto", password: Callable[[str], str] = P.password,
                client_factory: Callable[[str], P.Client] | None = None, account: str | None = None, t: float | None = None,
                clear_guard: bool = False, _claimed: bool = False, wait_lock_s: float = 0.0,
                expect_gen: int | None = None) -> P.Client:
    """全站唯一的 SCM 平台无感自动登录实现（#917/#934）：
    - 复用 platform.password 与 platform.save_session，不新增凭据配置，原文绝不落盘/打印/进 URL；
    - 与 start() / probe_session() / refresh_pools() 共用账号占位，取得后复核 op().active 防单会话互顶；
    - 发起状态检查与网络请求前先在 LOCK 内捕获会话世代 gen0（支持上层透传 expect_gen），发布结果或落盘失败状态前均在 LOCK 内做 CAS 校验：若期间发生手动退出（logout(manual=True)）或会话变更，立即丢弃结果绝不覆写；
    - 先核对密码存在再建连接，无密码零平台请求直接熔断；失败按 _classify_relogin_error 二分：A 类确定性错误立即永久硬熔断，B 类瞬态故障按 1h → 2h → 4h 最多自动重试 3 次，全败升级硬熔断。"""
    with nullcontext(True) if _claimed else _platform_slot(wait_lock_s) as claimed:
        if not claimed:
            raise TransientBusyError("正在自动登录平台，请稍候重试")
        if trigger in ("auto", "manual") and (op().get("active") or DP.restarting()):
            raise TransientBusyError("正在操作平台，跳过续登" if trigger == "auto" else "正在操作平台，等它做完")
        now = UT.now() if t is None else t
        _restore()
        with LOCK:
            cur_gen = int(SESS.get("gen") or 0)
            if expect_gen is not None and cur_gen != expect_gen:
                raise P.PlatformError("登录期间会话已退出或变更，已放弃写入")
            if trigger == "auto" and _is_mem_manual_logout():
                raise P.PlatformError("已手动退出平台登录，跳过自动续登")
            gen0 = cur_gen
        sess_chk = session(now, cfg)
        cur_sess_ok = bool(sess_chk["logged_in"] and sess_chk["state"] == "ok")
        if trigger == "auto":
            if sess_chk["tripped"]:
                raise P.PlatformError("自动续登已熔断，跳过自动续登")
            if sess_chk["relogin_state"] == "cooldown":
                raise P.PlatformError("自动续登冷却中，跳过自动续登")
            if sess_chk["relogin_state"] == "backoff":
                bo_chk = sess_chk.get("backoff") or {}
                if bo_chk.get("next_retry_at") is not None and float(bo_chk["next_retry_at"]) > now:
                    raise P.PlatformError("自动续登退避中，跳过自动续登")
            if sess_chk["manual_logout"]:
                raise P.PlatformError("已手动退出平台登录，跳过自动续登")
            if sess_chk["state"] == "ok":
                raise P.PlatformError("会话已恢复正常，跳过自动续登")
        url, user = platform_conf(cfg)
        try:
            pw = password(user)
        except P.PlatformError as x:
            err = str(x)
            _trip_relogin(err, kind="no_password", t=now, who=account, expect_gen=gen0)
            raise
        if not pw:
            err = f"没有平台账号 {user} 的密码：在看板服务这台机器上跑 labmon secret set platform 放一次后再试"
            _trip_relogin(err, kind="no_password", t=now, who=account, expect_gen=gen0)
            raise P.PlatformError(err)
        cli = (client_factory or P.Client)(url)
        try:
            code = cli.captcha()
            cli.login(user, pw, code)
        except (P.PlatformError, OSError, http.client.HTTPException) as x:
            is_trans, err_kind = _classify_relogin_error(x)
            if is_trans:
                auto_en = bool(cfg.get("auto_relogin", True))
                if trigger == "auto":
                    _record_relogin_backoff(str(x), t=now, who=account, expect_gen=gen0, retry_after=P.retry_after(x), advance=True)
                elif auto_en and not cur_sess_ok and sess_chk["relogin_state"] not in ("tripped", "manual_logout", "cooldown"):
                    _record_relogin_backoff(str(x), t=now, who=account, expect_gen=gen0, retry_after=P.retry_after(x), advance=False)
            else:
                _trip_relogin(str(x), kind=err_kind, t=now, who=account, expect_gen=gen0)
            raise
        until = P.token_exp(cli.token, now)
        if until is not None and until - now <= 600:
            err = "平台登录返回的令牌已过期或有效期异常过短，已暂停自动续登"
            _trip_relogin(err, kind="short_token", t=now, who=account, expect_gen=gen0)
            raise P.PlatformError(err)
        at = round(now)
        # CAS 世代发布守卫：若网络请求期间发生 logout(manual=True) 或其他会话变更，立即丢弃结果，绝不回写 SESS / 钥匙串 / manual_logout
        with LOCK:
            cur_gen = int(SESS.get("gen") or 0)
            if cur_gen != gen0:
                raise P.PlatformError("登录期间会话已退出或变更，已放弃写入")
            new_gen = cur_gen + 1
            SESS.update(cli=cli, at=at, user=user, tried=True, gen=new_gen, manual_out_dir=None)
        P.save_session(cli, user, at)
        with LOCK:
            still_cur = int(SESS.get("gen") or 0) == new_gen
        if not still_cur:
            P.drop_session(user)
            raise P.PlatformError("登录期间会话已退出或变更，已放弃写入")

        aborted_disk = False

        def upd(d: dict[str, Any]) -> None:
            nonlocal aborted_disk
            with LOCK:
                if int(SESS.get("gen") or 0) != new_gen:
                    aborted_disk = True
                    return
            d.update(probe_t=at, probe_err=None, lost_at=None, lost_why=None, lost_kind=None)
            d.pop("notified", None)
            rl = d.setdefault("relogin", {})
            rl.update(at=at, reason=reason, tripped=False, manual_logout=False)
            for k in ("tripped_at", "tripped_why", "tripped_kind", "cooldown_until", "cooldown_why", "backoff"):
                rl.pop(k, None)
            if clear_guard:
                rl["kick_ts"] = []
            elif trigger == "auto" and reason == "expired":
                hist = [int(x) for x in (rl.get("kick_ts") or []) if isinstance(x, (int, float)) and now - float(x) <= RELOGIN_STORM_WIN_S]
                hist.append(at)
                rl["kick_ts"] = hist
        F.edit_state("session_probe.json", upd)
        if aborted_disk:
            P.drop_session(user)
            raise P.PlatformError("登录期间会话已退出或变更，已放弃写入")
        reason_lbl = {"expiring": "临期自动续登", "expired": "掉线自动续登", "init": "启动自动登录",
                      "manual": "手动重连平台", "op": "平台操作按需登录"}.get(reason, "自动登录平台")
        who = f"，{account}" if account else ""
        log_events([{"kind": "login", "who": account, "msg": f"{reason_lbl}（{user}{who}）"}])
        return cli


def logout(why: str = "退出平台登录", *, mark_expired: bool = False, lost_why: str | None = None,
           lost_kind: str | None = None, manual: bool = False, account: str | None = None,
           t: float | None = None, expect_cli: P.Client | None = None) -> bool:
    """清理当前平台会话；传 expect_cli 时仅在当前会话与对象及令牌完全一致时才清理，防止旧操作 AuthError 误清已换上的新会话。
    manual=True 在 LOCK 内立即递增世代 gen 并置 manual_logout=True（不被在途网络请求阻塞），阻止在途自动登录返回后抢登覆盖。"""
    with LOCK:
        cur = SESS.get("cli")
        if expect_cli is not None:
            if cur is not expect_cli or getattr(cur, "token", None) != getattr(expect_cli, "token", None):
                return False
        user, was = SESS.get("user"), cur is not None
        new_gen = int(SESS.get("gen") or 0) + 1
        SESS.update(cli=None, at=None, tried=True, gen=new_gen, manual_out_dir=str(F.state_dir()) if manual else None)
    if not user and manual:
        try:
            _, user = platform_conf(F.conf() or {})
        except (P.PlatformError, C.ConfigError):
            user = None
    if user:
        P.drop_session(user)
    at = round(UT.now() if t is None else t)
    if mark_expired:
        kind = lost_kind or "kicked"
        def upd(d: dict[str, Any]) -> None:
            with LOCK:
                if int(SESS.get("gen") or 0) != new_gen:
                    return
            d.update(lost_at=at, lost_why=lost_why or why, lost_kind=kind, probe_err=None)
            d.setdefault("relogin", {})["manual_logout"] = False
        F.edit_state("session_probe.json", upd)
    else:
        def upd(d: dict[str, Any]) -> None:
            with LOCK:
                if int(SESS.get("gen") or 0) != new_gen:
                    return
            d.update(lost_at=None, lost_why=None, lost_kind=None, probe_err=None)
            d.pop("notified", None)
            rl = d.setdefault("relogin", {})
            if manual:
                rl["manual_logout"] = True
                rl["tripped"] = False
                for k in ("tripped_at", "tripped_why", "tripped_kind", "cooldown_until", "cooldown_why", "backoff"):
                    rl.pop(k, None)
            else:
                rl["manual_logout"] = False
                rl.pop("backoff", None)
        F.edit_state("session_probe.json", upd)
    if was or manual:
        msg = f"{why}（{account}）" if manual and account else why
        log_events([{"kind": "login", "who": account, "msg": msg}])
    return True


def reconnect(cfg: dict, *, password: Callable[[str], str] = P.password, client_factory: Callable[[str], P.Client] | None = None, account: str | None = None, t: float | None = None) -> dict:
    """无验证码一键恢复/重连平台（#917/#934）：在线态、退避态、熔断态与手动退出态均可立即重置并执行单次自动登录。"""
    if not LS.primary():
        raise P.PlatformError(f"重连平台没做：{LS.text()}")
    if op().get("active"):
        raise P.PlatformError("正在操作平台，等它做完")
    now = UT.now() if t is None else t
    _auto_login(cfg, reason="manual", trigger="manual", password=password,
                client_factory=client_factory, account=account, t=now, clear_guard=True)
    return view(cfg, t=now)


# ---------- 后台操作（一次只做一件） ----------
def steps_of(kind: str, cfg: dict, ids: list[str], person: str | None = None) -> list[str]:
    sl = {x["id"]: x for x in FB.slots(cfg)}
    names = {i: x["label"] if x.get("mine") else x["holder"] for i, x in sl.items()}     # 自用主机按主机名称叫
    tail = {i: TAIL_MINE if C.is_fleet_worker_managed(x) else RENEW_EACH[-1] for i, x in sl.items()}
    if kind == "renew":
        return ["登录", "探测并核对"] + [f"{names[i]}：{n}" for i in ids for n in RENEW_EACH[:-1] + [tail[i]]]
    if kind == "recover":
        return [str(i18n.notice("recover_session"))] + [
            i18n.notice(key, label=names[i]) for key in ("recover_send", "recover_restore") for i in ids
        ]
    if kind == "ka":
        return [f"{names[i]}：{tail[i]}" for i in ids]
    if kind == "borrow":
        from .borrow import BEGIN_STEPS           # borrow 在上层 import 本模块（busy、_probe），这里只能延迟 import
        return list(BEGIN_STEPS)
    if kind == "grab":
        return ["登录", "本地核对", "提交新作业、等运行", "新机就绪与登记", "停旧与清理"]
    if kind == "grab_reconcile":
        return ["登录", "核对新旧作业状态"]
    if kind == "grab_resolve":
        return ["登录", "执行人工善后"]
    if kind == "merge":
        new = person or (names[ids[0]] if ids and ids[0] in names else "")
        return ["登录", "探测并核对", "并发停止旧作业", f"{new}：提交合并作业、等运行", f"{new}：等 ssh、开保活"]
    if kind in ("off", "swap", "move", "open"):
        old, new = (names[ids[0]] if ids else None), person or (names[ids[0]] if ids else None)
        out = ["登录", "核对"]
        if kind != "open":
            out += [f"{old}：停止作业"]
        if kind != "off":
            out += [f"{new}：提交新作业、等运行", f"{new}：等 ssh、开保活"]
        return out
    return SYNC_STEPS


def _check_hosted_fleet(cfg: dict, ids: Sequence[str], kind: str) -> None:
    """源自 [[fleet.servers]] 且已登记为常驻 [[hosts]] 的服务器，关机/换人/换节点/抢卡/合并多卡前须先移出算力池并撤回常驻登记（#434、#901、#1098、#1508）。"""
    if kind not in ("off", "swap", "move", "grab", "merge") or not ids:
        return
    hf = C.hosts_file()
    raw = C._read_toml(hf) if hf.exists() else {}
    raw_hosts = [dict(h) for h in (raw.get("hosts") or []) if isinstance(h, dict)]
    hosted_srvs = [s for s in cfg.get("servers") or [] if s["id"] in ids and C.member_manage_state(s, raw_hosts).get("hosted")]
    if not hosted_srvs:
        return
    try:
        pm = C.pools(raw)
    except C.ConfigError:
        raw_pools = cast(dict, raw.get("pools")) if isinstance(raw.get("pools"), dict) else {}
        pm = {
            str(pid): {"hosts": [str(x) for x in pval["hosts"]]}
            for pid, pval in raw_pools.items()
            if isinstance(pval, dict) and isinstance(pval.get("hosts"), list)
        }
    pooled_ids = {hid for pcfg in pm.values() for hid in pcfg.get("hosts") or ()}
    hosted_ids: list[str] = []
    any_in_pool = False
    all_gui_demote = True
    for s in hosted_srvs:
        sid = str(s["id"])
        hosted_ids.append(sid)
        h = C.host_for_fleet_server(s, raw_hosts, include_returned=True)
        hid = str(h.get("id") or "") if h is not None else ""
        if sid in pooled_ids or (hid and hid in pooled_ids):
            any_in_pool = True
        if not (h is not None and hid == sid and not h.get("returned")):
            all_gui_demote = False
    names = "、".join(hosted_ids)
    if any_in_pool:
        if all_gui_demote:
            raise P.PlatformError(f"{names} 已登记为常驻主机 [[hosts]] 且仍在算力池中：请先移出算力池，再在服务器或主机详情中撤回常驻登记，然后{OP_NAMES[kind]}")
        raise P.PlatformError(f"{names} 已登记为常驻主机 [[hosts]] 且仍在算力池中：请先移出算力池，并在 hosts.toml 的 [[hosts]] 中移除对应常驻登记，然后{OP_NAMES[kind]}")
    if all_gui_demote:
        raise P.PlatformError(f"{names} 已登记为常驻主机 [[hosts]]：请先在当前服务器或主机详情中点击「撤回常驻」撤回常驻登记，再{OP_NAMES[kind]}")
    raise P.PlatformError(f"{names} 已登记为常驻主机 [[hosts]]：请先在 hosts.toml 的 [[hosts]] 中移除对应常驻登记，再{OP_NAMES[kind]}")


def _check_start(kind: str, cfg: dict, ids: list[str], kw: dict, *, account: str | None = None) -> dict[str, Any] | None:
    """开始前的本地检查（不连平台）：选的服务器、人、池、规格。续租、开保活、关机、换人、换节点与合并多卡也可以选自用主机。"""
    if kind in ("sync", "grab", "grab_reconcile", "grab_resolve"):
        return None
    if kind == "merge":
        info = _merge_validate_local(cfg, ids, person=cast(str | None, kw.get("person")), account=account)
        kw["person"] = info["holder"]
        kw["fallback_single"] = bool(kw.get("fallback_single", True))
        kw["fallback_grab"] = bool(kw.get("fallback_grab", True))
        return info
    if kind == "open" and ids:
        raise P.PlatformError(FB.OPEN_POOL_ONLY)
    known = {x["id"]: x for x in FB.slots(cfg)}
    if any(i not in known for i in ids) or (not ids and kind != "open"):
        raise P.PlatformError(f"要选组内服务器里有的服务器：{ids}")
    if kind in ("renew", "off", "swap", "move", "borrow", "recover"):
        for i in ids:
            gt = FG.grab_active_for(i)
            if gt is not None:
                raise P.PlatformError(f"{i} 正在执行自动抢卡或待善后（任务 {gt['id']}，状态 {gt.get('status')}），请先完成抢卡或善后再{OP_NAMES.get(kind, kind)}")
    if kind not in ("borrow", "renew", "recover"):    # 借来在用的：关机、换人、换节点、开保活都会动到自己的 worker 与借用状态，先还；续租与自动拉起允许保持借用
        lent = [s["id"] for s in cfg["servers"] if s["id"] in ids and F.borrowed(s)]
        if lent:
            raise P.PlatformError(f"{'、'.join(lent)} 正借来在用：先在它的「借用」里还掉（若已被平台停掉连不上，先点「与平台核对」，确认作业不在运行后会自动归还），再{OP_NAMES[kind]}")
    _check_hosted_fleet(cfg, ids, kind)
    if kind in ("renew", "recover"):
        _require_recovered(known[i] for i in ids)
    if kind in ("off", "swap", "move", "open") and len(ids) > 1:
        raise P.PlatformError(i18n.notice("op_single"))
    if kind == "open" and kw.get("pool") not in FB.pool_names(cfg):
        raise P.PlatformError(f"要选看板认得的资源池：{kw.get('pool')}")
    if kind in ("swap", "move", "open"):
        kw["spec"] = str(kw.get("spec") or "").strip() or None
    if kind == "open" or kw.get("gpus") not in (None, ""):
        kw["gpus"] = FB.parse_gpus(kw.get("gpus"))
    if kind == "move":
        if not kw["spec"]:
            raise P.PlatformError("换节点要选目标规格")
        holder = next((x["holder"] for x in FB.slots(cfg) if x["id"] == ids[0]), None)
        p = str(kw.get("person") or "").strip() or None
        if p and holder and p.casefold() != holder.casefold():
            raise P.PlatformError("换节点不换使用人：要同时换人请用「换人」")
        kw.pop("person", None)
    if kind in ("swap", "open"):
        kw["person"] = str(kw.get("person") or "").strip() or None
        if not kw["person"] and not ids:
            raise P.PlatformError("开新的要选人")
        if kw["person"] and not P.NAME_RE.match(kw["person"]):
            raise P.PlatformError(f"使用人的名字也是平台作业名：只能用字母、数字、_ ~ -，最多 32 个：{kw['person']}")
    return None


def start(kind: str, cfg: dict, ids: list[str] | None = None, *, account: str | None = None, **kw: object) -> None:
    """开始一次平台操作（#917 起无需前端传验证码）：
    已登录且令牌有效时沿用当前会话；无有效会话时由后台线程第一步自动完成一次无感登录。
    ids：要动的服务器（关机、换人、换节点、开机一次一台）。开保活与借用不碰平台，不用登录。"""
    if kind not in (*KINDS, "borrow", "recover", "grab", "grab_reconcile", "grab_resolve"):
        raise P.PlatformError(f"没有这种操作：{kind}")
    if not LS.primary():                          # 备用的看板服务不做平台操作、不登录平台（#163；同一账号只保留一个登录）
        raise P.PlatformError(f"{OP_NAMES.get(kind, kind)}没做：{LS.text()}")
    ids = list(dict.fromkeys(ids or []))
    merge_info = _check_start(kind, cfg, ids, kw, account=account) if kind == "merge" else _check_start(kind, cfg, ids, kw)
    _restore()
    needs_plat = kind not in ("ka", "borrow")
    if needs_plat:                                # 需要访问平台的操作：先核配置
        platform_conf(cfg)
    steps = steps_of(kind, cfg, ids, cast(str | None, kw.get("person")))
    sl = {x["id"]: x for x in [*cfg["servers"], *FB.slots(cfg)]}
    what = "、".join(f"{sl[i]['holder']} {i}" if i in sl else i for i in ids) or kw.get("pool")
    spec_label = None
    if kind in ("swap", "open") and kw.get("person"):
        what = f"{what} → {kw['person']}"
        if kind == "open" and kw.get("gpus") and cast(int, kw["gpus"]) > 1:
            what = f"{what}（{kw['gpus']} 卡）"
    elif kind == "move" and kw.get("spec"):
        pl = sl[ids[0]]["pool"] if ids and ids[0] in sl else None
        spec_label = FB.spec_name(FB.pool_specs(pl), cast(str, kw["spec"])) if pl else kw["spec"]
        what = f"{what} → {spec_label}"
    elif kind == "merge" and merge_info is not None:
        spec_label = merge_info["spec_name"]
        what = f"{what} → {merge_info['holder']}（{merge_info['total_gpus']} 卡）"

    fn = {
        "sync": run_sync, "renew": run_renew, "ka": run_ka, "off": run_swap, "swap": run_swap,
        "move": run_swap, "open": run_swap, "merge": run_merge, "borrow": run_borrow, "recover": run_recover,
        "grab": run_grab, "grab_reconcile": run_grab_reconcile, "grab_resolve": run_grab_resolve,
    }[kind]
    if kind not in ("sync", "grab", "grab_reconcile", "grab_resolve"):
        kw["ids"] = ids
    if fn in (run_sync, run_grab, run_grab_reconcile, run_grab_resolve, run_merge, run_renew):
        kw["account"] = account
    if fn is run_swap:
        kw.update(kind=kind, account=account)
    if fn is run_borrow:
        kw["account"] = account
    who = kw.get("person") or (sl[ids[0]]["holder"] if kind == "move" and ids and ids[0] in sl else None)
    op_pool = merge_info["pool"] if merge_info is not None else kw.get("pool")
    op_spec = merge_info["spec"] if merge_info is not None else kw.get("spec")
    op_gpus = merge_info["total_gpus"] if merge_info is not None else kw.get("gpus")

    # 在同一次 op.json 读改写中检查互斥、登记待启动线程。保存成功后才交给线程执行。
    reserved: threading.Thread | None = None

    def init(st: dict[str, Any]) -> tuple[threading.Thread, dict[str, Any], dict[str, Any] | None]:
        nonlocal reserved
        if st.get("active") and _live(st):
            raise TransientBusyError("正在操作，等它做完")
        locked = C.maintenance_hosts(renewal=kind == "renew")
        if locked and any(i in locked or C.fleet_host_id(sl.get(i)) in locked for i in ids):
            raise MaintenanceBusyError("主机已安排维护")
        if DP.restarting():  # 与 deploy._claim 在同一个 op.json 文件锁内判定
            raise TransientBusyError("看板服务马上要重启（刚部署了新代码），等它起来再做")
        now = UT.now()
        cli = None
        if needs_plat:
            with LOCK:
                cur_cli, cur_at = SESS.get("cli"), SESS.get("at")
            if cur_cli is not None:
                until = P.token_exp(getattr(cur_cli, "token", None), cur_at)
                if until is None or until - now > 600:
                    cli = cur_cli
            # 自动运维不得借道操作登录。热会话失效时让上层撤回本次尝试。
            if (kw.get("auto_mode") or kind == "recover") and cli is None:
                raise TransientBusyError("平台会话已失效或已退出，本轮自动运维暂缓")
        reserved = threading.Thread(target=fn, args=(cfg, cli), kwargs=kw, name=f"fleet-{kind}", daemon=True)
        with LOCK:
            _STARTING.add(reserved)
        prev_op = dict(st) if st and not st.get("active") else None
        st.clear()
        st.update(kind=kind, t0=round(now), active=True, error=None, pid=os.getpid(), ids=ids, what=what,
                  person=who, pool=op_pool, spec=op_spec, spec_name=spec_label, gpus=op_gpus,
                  auto_mode=kw.get("auto_mode"), task_id=kw.get("task_id"),
                  **({k: kw[k] for k in ("fallback_single", "fallback_grab")} if kind == "merge" else {}),
                  servers={i: {} for i in cast(list[str], ids)}, steps=[{"name": n, "state": "wait", "note": None} for n in steps])
        return reserved, st, prev_op

    try:
        with _platform_slot() if needs_plat else nullcontext(True) as claimed:
            if not claimed:
                raise TransientBusyError("正在自动续登平台，请稍候重试")
            th, record, prev_op = F.edit_state("op.json", init)
        if prev_op:
            _archive_op_grace(prev_op)
        try:
            _op_event("op_start", record, "")
            th.start()
        except Exception as exc:
            _Run(0).fail(exc)
            raise
    finally:
        if reserved is not None:
            with LOCK:
                _STARTING.discard(reserved)


def dismiss() -> None:
    """收起上一次操作的结果；线程已经没了的（op() 会先标成停下）也能收，同时保留未到期的单机交接宽限。"""
    op()
    prev_box: list[dict[str, Any]] = []

    def _clear(st: dict[str, Any]) -> None:
        if not st.get("active"):
            if st:
                prev_box.append(dict(st))
            st.clear()

    F.edit_state("op.json", _clear)
    if prev_box:
        _archive_op_grace(prev_box[0])


class _Run:
    """一次操作的进度：每步写进 op.json 供页面看；出错停在那一步，不自动重试。"""

    def __init__(self, pace: float) -> None:
        self.i = 0
        self.pace = pace
        self.cli: P.Client | None = None

    def human(self) -> None:
        if self.pace:
            time.sleep(self.pace * (0.7 + random.random()))

    def mark(self, s: str, note: str | None = None, **flags: object) -> None:
        def f(st: dict[str, Any]) -> None:
            steps = st.get("steps")
            if isinstance(steps, list) and self.i < len(steps):
                steps[self.i].update(state=s, note=note)
            st["updated"] = round(board_now(), 3)
            st.update(flags)
        F.edit_state("op.json", f)

    def step(self, note: str | None = None, **flags: object) -> None:
        self.mark("ok", note, **flags)
        self.i += 1
        self.mark("run")

    def fail(self, x: Exception | str, server: str | None = None, **flags: object) -> None:
        """停在这一步；server 是这几台此刻状态的说明（写给人看，也进记录）。"""
        if isinstance(x, P.AuthError) and self.cli is not None:
            logout(f"平台登录失效，已退出：{x}", mark_expired=True, lost_why=str(x), expect_cli=self.cli)
        self.mark("err", str(x), **flags)
        now_f = round(board_now(), 3)
        st = F.edit_state("op.json", lambda st: st.update(active=False, error=str(x), server=server, ended=now_f, updated=now_f) or st)
        steps = st.get("steps") or []
        _op_event("op_fail", st, f"停在「{steps[self.i]['name'] if self.i < len(steps) else '?'}」：{x}{f'。{server}' if server else ''}")

    def done(self, note: str | None = None) -> None:
        self.mark("ok", note)
        now_f = round(board_now(), 3)
        _op_event("op_done", F.edit_state("op.json", lambda st: st.update(active=False, done=round(now_f), ended=now_f, updated=now_f) or st), f"完成{f'：{note}' if note else ''}")


def login(r: _Run, cli: P.Client | None, cfg: dict, password: Callable[[str], str] = P.password,
          client_factory: Callable[[str], P.Client] | None = None, account: str | None = None) -> P.Client:
    """平台操作第一步：有可用会话直接沿用，否则调用唯一 _auto_login 按需无感登录一次。"""
    r.mark("run")
    if cli is not None:
        r.cli = cli
        with LOCK:
            at = SESS.get("at") if cli is SESS.get("cli") else None
        r.step(f"沿用 {fmt_time(at, date=False)} 的登录" if at else "沿用当前登录")
        return cli
    cli = _auto_login(cfg, reason="op", trigger="op", password=password,
                      client_factory=client_factory, account=account, clear_guard=True, wait_lock_s=2.0)
    r.cli = cli
    _, user = platform_conf(cfg)
    r.step(f"自动登录 {user}")
    return cli


def _running(j: dict) -> bool:
    return int(j.get("runningCount") or 0) >= 1


def _all_raw_statuses(d: dict) -> list[str]:
    """提取作业行或角色对象上所有非空状态字段（同时核对 status 与 taskStatus，防冲突字段被首个字段遮蔽，#1150）。"""
    out: list[str] = []
    for k in ("status", "taskStatus"):
        v = d.get(k)
        if v is not None and not isinstance(v, bool):
            s = str(v).strip()
            if s:
                out.append(s)
    return out


def _raw_status(d: dict) -> str:
    """提取作业行或角色对象的原始状态值（兼容整数 0，避免把 0 当 falsy 跳过）。"""
    vals = _all_raw_statuses(d)
    return vals[0] if vals else ""


def _job_active(j: dict) -> bool:
    """平台上该作业（或角色）是否仍处于运行中或排队/创建/等待中（用于异常停机二次核对与 submit_job 轮询，#321、#567）。"""
    if _running(j):
        return True
    for k in _ACTIVE_COUNT_KEYS:
        try:
            if int(j.get(k) or 0) >= 1:
                return True
        except (TypeError, ValueError):
            pass
    return any(s.lower() in _ACTIVE_STATUS for s in _all_raw_statuses(j))


def _has_unknown_status(row: dict) -> bool:
    """列表行是否带有既非活跃也非已知终态的未知/冲突状态字段（_job_evidence、find_old、_old_job 与 _check_recover_slot 共用，#1150）。"""
    return any(st.lower() not in _STOPPED_STATUS and st.lower() not in _ACTIVE_STATUS for st in _all_raw_statuses(row))


def _row_status_ambiguous(row: dict) -> bool:
    """非活跃列表行若未具备明确终态证据（含未知/冲突状态、仅有非 runningCount 计数、或完全缺失状态与计数字段），
    统一视为状态不明，绝不凭空当作已停（_job_evidence、_lookup_job、find_old、_old_job 与 _check_recover_slot 唯一共用，#1150）。"""
    return (not _job_active(row)) and (not _row_confirmed_stopped(row))


def _row_confirmed_stopped(row: dict) -> bool:
    """严格判断列表行是否具备明确非活跃终态证据（stop_job 与 run_grab_reconcile 唯一共用，#1150）：
    - 任一活跃迹象（_job_active，含 status/taskStatus 任一字段活跃）直接返回 False；
    - 存在非空 status/taskStatus 时要求全部非空状态值均在已知终态集合 _STOPPED_STATUS 内，拒绝未知或冲突状态伪造停机；
    - 缺失状态字段时（SCM /workManage/list 正常行），要求存在合法整数 runningCount == 0 且已提供的活跃计数键均为 0，
      仅有 waitingCount=0 或缺 runningCount 绝不判停。"""
    if _job_active(row):
        return False
    sts = [s.lower() for s in _all_raw_statuses(row)]
    if sts:
        return all(st in _STOPPED_STATUS for st in sts)
    rc = row.get("runningCount")
    if rc is None or isinstance(rc, bool):
        return False
    try:
        if int(rc) != 0:
            return False
    except (TypeError, ValueError):
        return False
    for k in _ACTIVE_COUNT_KEYS:
        v = row.get(k)
        if v is None or isinstance(v, bool):
            continue
        try:
            if int(v) != 0:
                return False
        except (TypeError, ValueError):
            return False
    return True


SYNC_GRACE_S = 300               # 平台核对时刻允许早于 link_step 首次连不上时刻这么多秒（作业刚停用户就点核对、看板随后首次探失败）


def job_stopped(sid: str, *, after: float | None = None, down_since: float | None = None,
                plat: dict | None = None, boots: dict | None = None,
                require_evidence: bool = False) -> tuple[bool, float | None]:
    """最近一次与平台核对（platform.json）是否确认 sid 的作业不在运行（不含端口映射不对）。
    after：至少在这个时刻之后核对过（借用取 borrow_since）；down_since：本次掉线首次连不上的时刻（核对不早于它前 SYNC_GRACE_S 秒）。
    若 stopped_evidence 显式 identity_ok 为假，或绑定了旧 job_id 而 boot.json 已换为新 job_id（或核对后 boot.json 已写入新 job_id），视作旧停机证据已失效。
    require_evidence=True 时要求存在 stopped_evidence 且 identity_ok 为真（移除登记防误删门禁）。
    返回 (是否确认不在运行, 核对时刻)。"""
    plat = platform_state() if plat is None else plat
    pt = plat.get("t")
    if not pt or sid not in (plat.get("stopped") or ()):
        return False, None
    if after is not None and pt < after:
        return False, None
    if down_since is not None and pt < down_since - SYNC_GRACE_S:
        return False, None
    ev = (plat.get("stopped_evidence") or {}).get(sid)
    if require_evidence:
        if not isinstance(ev, dict) or not ev.get("identity_ok"):
            return False, None
    elif isinstance(ev, dict) and ev.get("identity_ok") is False:
        return False, None
    b_rec = (boot() if boots is None else boots).get(sid) or {}
    cur_jid = P.job_id({"id": b_rec.get("job_id")})
    if isinstance(ev, dict) and ev.get("job_id") not in (None, ""):
        if cur_jid is not None and cur_jid != str(ev["job_id"]):
            return False, None
    elif cur_jid is not None:
        ev_t = ev.get("confirmed_at") if isinstance(ev, dict) and ev.get("confirmed_at") else pt
        if (b_rec.get("t") or 0) > ev_t:
            return False, None
    return True, pt


def is_platform_stopped(sid: str, *, state: str | None = None, down: Any = None,
                        since: float | None = None, fault: Any = None,
                        plat: dict | None = None, boots: dict | None = None) -> bool:
    """判定一台服务器是否处于「掉线且平台核对已确认停机」状态的唯一实现（fleetview.view / fleetboot.quota_usage 共用，#1102）。"""
    if fault or (state != "down" and not down):
        return False
    return job_stopped(sid, down_since=since, plat=plat, boots=boots)[0]


def _pooled_host_ids(raw_toml: dict | None) -> set[str]:
    """从原始 hosts.toml 提取所有算力池成员主机 ID（含配置异常时的安全回退）。"""
    raw = raw_toml or {}
    try:
        pm = C.pools(raw)
    except C.ConfigError:
        raw_pools = cast(dict, raw.get("pools")) if isinstance(raw.get("pools"), dict) else {}
        pm = {
            str(pid): {"hosts": [str(x) for x in pval["hosts"]]}
            for pid, pval in raw_pools.items()
            if isinstance(pval, dict) and isinstance(pval.get("hosts"), list)
        }
    return {hid for pcfg in pm.values() for hid in pcfg.get("hosts") or ()}


def can_remove_stopped(s: dict, *, raw_toml: dict | None = None, raw_hosts: list[dict] | None = None,
                       fleet_sts: dict | None = None, hosts_by_id: dict[str, dict] | None = None,
                       plat: dict | None = None, boots: dict | None = None,
                       grab_state: dict[str, Any] | None = None) -> tuple[bool, str | None]:
    """判断已登记的组内服务器是否满足一键「移除登记」的全部前置条件（唯一实现，#1102）：
    1) 非自用主机、非托管常驻/非算力池成员、非借用中且非归还中、无活跃/待善后自动抢卡任务；
    2) 当前掉线（未连通、worker 非新鲜在线）；
    3) 具备有效平台停机核对证据（job_stopped(..., require_evidence=True)）。
    返回 (是否可移除, 不可移除原因)。"""
    from . import borrow as B
    sid = str(s.get("id") or "")
    if not sid:
        return False, "缺少服务器 ID"
    if s.get("mine"):
        return False, "自用主机请用「关机」标成已归还，不支持直接移除登记"
    if F.borrowed(s) or B.is_returning(sid):
        return False, f"{sid} 正处于借用或归还中，请先完成归还再移除登记"
    gt = FG.grab_active_for(sid, state=grab_state)
    if gt is not None:
        return False, f"{sid} 有进行中或待善后的自动抢卡任务（{gt.get('id')}），请先取消或处理该任务再移除登记"
    if raw_toml is None:
        hf = C.hosts_file()
        raw_toml = C._read_toml(hf) if hf.exists() else {}
    if raw_hosts is None:
        raw_hosts = [dict(h) for h in (raw_toml.get("hosts") or []) if isinstance(h, dict)]
    if C.is_fleet_worker_managed(s, raw_hosts) or C.member_manage_state(s, raw_hosts).get("hosted"):
        return False, f"{sid} 已登记为常驻主机 [[hosts]]：请先移出算力池并撤回常驻登记，再移除"
    hid = C.fleet_host_id(s, raw_hosts)
    pooled = _pooled_host_ids(raw_toml)
    if sid in pooled or (hid and hid in pooled):
        return False, f"{sid} 仍在算力池中：请先移出算力池再移除登记"
    sts_map = F._load_state() if fleet_sts is None else fleet_sts
    if hosts_by_id is None:
        hosts_by_id = {e["id"]: e for e in (snapshot() or {}).get("hosts") or [] if isinstance(e, dict) and e.get("id")}
    snap_e = hosts_by_id.get(hid) or hosts_by_id.get(sid)
    if snap_e and F.worker_fresh(snap_e):
        return False, f"{sid} 当前在线（worker 有新鲜状态），不能直接移除登记"
    fst = sts_map.get(sid) or {}
    online, _, since = _host_down_info(s, hosts_by_id, sts_map)
    if online:
        return False, f"{sid} 当前在线，请先确认后再操作"
    if not fst.get("down"):
        return False, f"{sid} 当前并非掉线状态，请先探测确认后再操作"
    if host_fault(sid):
        return False, f"{sid} 当前标为平台故障待修，请先解除并核对后再移除登记"
    ok_stopped, _ = job_stopped(sid, down_since=since, plat=plat, boots=boots, require_evidence=True)
    if not ok_stopped:
        return False, f"{sid} 缺少有效的平台停机核对证据（或已被新作业覆盖），请先点「与平台核对」确认"
    return True, None


def remove_stopped_server(sid: str, *, cfg: dict | None = None, hosts: list[dict] | None = None,
                          account: str | None = None, t: float | None = None) -> dict:
    """一键移除已确认平台停机的组内服务器登记（唯一实现，#1102）：
    - 校验主服务租约，通过 _platform_slot() 与 op.json 原子占位（sync_op）互斥保护，杜绝与 recover/平台操作交错；
    - 占位后复核 can_remove_stopped（含活跃自动抢卡任务拦截）并复用唯一删登记链路 _drop（保留 boot.json 开机模板与历史曲线，删除 hosts.toml 块，清理 auto_renew/auto_recover/renew/platform.stopped/issues）；
    - 不向 SCM 平台发送额外停机请求，写审计事件后返回最新 fleetops.view。"""
    LS.need("移除已停机服务器登记")
    sid = str(sid or "").strip()
    if not sid:
        raise P.PlatformError("要指定要移除登记的服务器 ID")
    hosts_by_id = ({e["id"]: e for e in hosts if isinstance(e, dict) and e.get("id")}
                   if hosts is not None else None)
    now = time.time() if t is None else t
    s: dict[str, Any] | None = None
    with _platform_slot() as claimed:
        if not claimed:
            raise TransientBusyError("正在操作或续登平台，请稍候重试")
        if op().get("active"):
            raise P.PlatformError("正在做平台操作，等它做完再移除登记")

        def _claim_op(st: dict[str, Any]) -> dict[str, Any]:
            if st.get("active") and _live(st):
                raise P.PlatformError("正在做平台操作，等它做完再移除登记")
            if DP.restarting():
                raise P.PlatformError("看板服务马上要重启（刚部署了新代码），等它起来再试")
            prev = json.loads(json.dumps(st))
            st.clear()
            st.update(active=True, kind="remove", pid=os.getpid(), ids=[sid], sync_op=True, t0=round(now))
            return prev

        prev_op = F.edit_state("op.json", _claim_op)
        try:
            cur_cfg = cfg if cfg is not None else F.conf()
            if not cur_cfg:
                raise P.PlatformError("主机清单里没有 [fleet] 段")
            s = next((x for x in cur_cfg.get("servers") or [] if x["id"] == sid), None)
            if s is None:
                if any(x["id"] == sid for x in FB.mine(cur_cfg, hosts or [])):
                    raise P.PlatformError("自用主机请用「关机」标成已归还，不支持直接移除登记")
                raise P.PlatformError(f"组内服务器里没有 {sid}")
            ok_rm, why = can_remove_stopped(s, hosts_by_id=hosts_by_id)
            if not ok_rm:
                raise P.PlatformError(why or f"{sid} 不满足移除登记条件")
            _drop({"remove": C.remove_fleet_server}, s, {"t": round(now), "holder": s["holder"], "reason": "platform_stopped"})
        finally:
            def _release_op(st: dict[str, Any]) -> None:
                if st.get("sync_op") and st.get("pid") == os.getpid():
                    st.clear()
                    st.update(prev_op)
            F.edit_state("op.json", _release_op)
    assert s is not None
    F._event("fleet_off", sid, f"{s['holder']}（{sid}）已确认平台停机，移除登记（保留开机模板与历史曲线）", now, account or s["holder"])
    _trigger_wake()
    return view(F.conf())


def _clear_stopped(sid: str) -> None:
    """这台新作业已起，或登记已删（_forget_id）：上次平台核对留下的这台的结论作废——从 stopped 与 stopped_evidence 里去掉，
    issues 里按“某人（id）：”写的这台的提示也去掉，免得旧核对残留误导（#640）。"""
    if not F.state_file("platform.json").exists():
        return
    tag = f"（{sid}）："

    def upd(d: dict[str, Any]) -> None:
        if sid in (d.get("stopped") or ()):
            d["stopped"] = [x for x in d["stopped"] if x != sid]
        if isinstance(d.get("stopped_evidence"), dict) and sid in d["stopped_evidence"]:
            d["stopped_evidence"].pop(sid, None)
        if any(tag in m for m in d.get("issues") or ()):
            d["issues"] = [m for m in d["issues"] if tag not in m]
    F.edit_state("platform.json", upd)


class _TruncatedJobs(P.PlatformError):
    """不能凭部分结果确认作业身份。"""

    def __init__(self, name: str) -> None:
        super().__init__(f"{name} 的作业列表截断，无法确认作业身份或运行状态")


@dataclass
class JobEvidence:
    """单台服务器在平台上的统一作业状态证据（三态：active / terminal / unknown）。"""

    state: Literal["active", "terminal", "unknown"]
    job_id: str | None = None
    row: dict | None = None
    roles: list[dict] = field(default_factory=list)
    identity_ok: bool = False
    reason: str | None = None
    source: str = ""


def _bound_known_id(slot: dict, boot_rec: dict | None) -> tuple[str | None, bool, str | None]:
    """校验 boot_rec 中的 job_id 是否可靠绑定到当前槽位生命周期（复用 _service_identity 思路）。
    返回 (known_id, 是否可靠绑定, 冲突原因)。"""
    if not isinstance(boot_rec, dict):
        return None, False, None
    known_id = P.job_id({"id": boot_rec.get("job_id")})
    if known_id is None:
        return None, False, None
    if boot_rec.get("dropped") or drop_pending(boot_rec):
        return known_id, False, "开机参数已标为关机或待删"
    if boot_rec.get("pending_ka") and C.is_fleet_worker_managed(slot):
        if boot_rec["pending_ka"] != _service_identity(slot, boot_rec):
            return known_id, False, "待恢复生命周期与当前登记不一致"
    if boot_rec.get("job") not in (None, "") and boot_rec.get("job") != slot.get("job"):
        return known_id, False, "开机参数作业名与当前登记不一致"
    if boot_rec.get("holder") not in (None, "") and slot.get("holder") not in (None, "") and boot_rec.get("holder") != slot.get("holder"):
        return known_id, False, "开机参数持有人与当前登记不一致"
    if boot_rec.get("pool") not in (None, "") and boot_rec.get("pool") != slot.get("pool"):
        return known_id, False, "开机参数资源池与当前登记不一致"
    p22 = (boot_rec.get("ports") or {}).get("22") if isinstance(boot_rec.get("ports"), dict) else None
    if p22 not in (None, "") and slot.get("port") not in (None, "") and str(p22) != str(slot.get("port")):
        return known_id, False, "开机参数端口与当前登记不一致"
    if boot_rec.get("clone_job") not in (None, "") and str(boot_rec.get("clone_job")) != known_id:
        return known_id, False, "克隆关联作业 id 与当前 job_id 不一致"
    clone = boot_rec.get("clone")
    if isinstance(clone, dict) and clone:
        if clone.get("taskName") not in (None, "") and clone.get("taskName") != slot.get("job"):
            return known_id, False, "克隆配置作业名与当前登记不一致"
        if slot.get("port") not in (None, "") and clone.get("cloneTaskRoleVOList") and not P.clone_port_ok(clone, slot["port"]):
            return known_id, False, "克隆配置端口与当前登记不一致"
    return known_id, True, None


def _roles_state(roles: list[dict] | None) -> tuple[Literal["active", "terminal", "unknown"], bool]:
    """多角色状态严格转换：返回 (state, has_unknown_code)。
    - 任一角色为活跃态（0/1/6 等）→ active；
    - 角色非空且全部角色 status ∈ {2,3,4,5} → terminal；
    - 空角色、缺 status、含未知状态码 → unknown（若含非空未识别状态码则 has_unknown_code=True）。"""
    if not isinstance(roles, (list, tuple)):
        return "unknown", False
    role_rows = [r for r in roles if isinstance(r, dict)]
    if not role_rows:
        return "unknown", False
    if any(_job_active(r) for r in role_rows):
        return "active", False
    all_sts = [[s.lower() for s in _all_raw_statuses(r)] for r in role_rows]
    if all(sts and all(st in _ROLE_ALL_TERMINAL_CODES for st in sts) for sts in all_sts):
        return "terminal", False
    has_unknown_code = any(bool(st) and st not in _ROLE_ALL_TERMINAL_CODES for sts in all_sts for st in sts)
    return "unknown", has_unknown_code


def _roles_running(roles: list[dict]) -> bool:
    """创建中或排队中仍算活跃，但不能作为新机已运行的证据。"""
    return any(_raw_status(r) == "1" or _running(r) for r in roles if isinstance(r, dict))


def _synthetic_row_from_roles(slot: dict, known_id: str, roles: list[dict], boot_rec: dict | None, *,
                              default_created: str | None = None) -> dict:
    """已知 ID 经 roles 确认活跃但未出现在首页时，构造与列表行兼容的最小行结构。
    优先取角色自带 createTime → boot_rec.created → default_created，确保新提交场景永不产出 createTime=None。"""
    is_run = _roles_running(roles)
    is_wait = any(_raw_status(r) in ("0", "6") for r in roles if isinstance(r, dict))
    role_created = next((r.get("createTime") for r in roles if isinstance(r, dict) and r.get("createTime")), None)
    created = role_created or (boot_rec or {}).get("created") or default_created
    row: dict[str, Any] = {
        "id": known_id,
        "taskName": slot["job"],
        "poolName": slot["pool"],
        "runningCount": 1 if is_run else 0,
        "waitingCount": 1 if (is_wait and not is_run) else 0,
        "createTime": created,
    }
    first_st = next((_raw_status(r) for r in roles if isinstance(r, dict) and _raw_status(r)), "")
    if first_st:
        row["status"] = first_st
    g = _roles_gpu_total(roles)
    if g is not None:
        row["gpuTotal"] = g
    return row


def _check_alt_active(cli: P.Client, slot: dict, other_active: list[dict], human: Callable[[], None],
                      cache: dict[str, list[dict]], *, known_id: str | None) -> JobEvidence | None:
    """旧作业已终态时，核查同名同池是否已存在人工重开的新活跃作业（绝不重复提交）。
    返回 active/unknown 证据表示存在替代作业或无法排除；返回 None 表示所有其他活跃作业均明确占用不同端口。"""
    if not other_active:
        return None
    matched: tuple[dict, list[dict]] | None = None
    for j in other_active:
        jid = P.job_id(j)
        if jid is None:
            return JobEvidence(state="unknown", job_id=known_id, identity_ok=False,
                               reason=f"原作业 {known_id} 已停，但同名同池存在缺少 id 的活跃作业", source="list")
        roles = _read_job_roles(cli, jid, human, cache)
        ports = P.roles_ssh_ports(roles)
        if P.roles_port_ok(roles, slot["port"]):
            if matched is not None:
                return JobEvidence(state="unknown", job_id=known_id, identity_ok=False,
                                   reason=f"运行中的 {slot['job']} 有多个作业映射到 22→{slot['port']}，无法确认作业身份", source="conflict")
            matched = (j, roles)
        elif not ports:
            # 正在创建或排队的同名同池作业尚未分配端口映射，不能排除它是本槽位的新作业
            return JobEvidence(state="unknown", job_id=known_id, identity_ok=False,
                               reason=f"原作业 {known_id} 已停，但存在端口待分配的同名同池活跃作业 {jid}", source="list")
    if matched is not None:
        return JobEvidence(state="active", job_id=P.job_id(matched[0]), row=matched[0], roles=matched[1],
                           identity_ok=True, reason="检测到同槽位新活跃作业", source="list")
    return None


def _job_evidence(cli: P.Client, slot: dict, *, boot_rec: dict | None,
                  inventory: P.JobInventory | list[dict] | None = None,
                  roles_by_id: dict[str, list[dict]] | None = None,
                  human: Callable[[], None] = lambda: None,
                  raise_errors: bool = False,
                  max_alt_roles: int | None = None) -> JobEvidence:
    """单台服务器平台作业状态的唯一判定入口（_lookup_job / find_old / _old_job / auto_recover_tick 共用）：
    1) 校验 known_id 与当前槽位生命周期绑定，可靠时优先调用 cli.roles(known_id) 判定三态；
    2) 原作业终态后仍检查 inventory 中同 ID 是否仍活跃（防角色终态 vs 列表活跃冲突）及是否存在同槽位/同端口新活跃作业；
    3) 无可靠 ID 或 roles 信息不足时，按 inventory 精确名+池+端口证据保守判定。"""
    cache = {} if roles_by_id is None else roles_by_id
    inv_rows = inventory.rows if isinstance(inventory, P.JobInventory) else (list(inventory) if inventory is not None else [])
    inv_complete = (inventory.history_complete if isinstance(inventory, P.JobInventory)
                    else (inventory is not None and not P.jobs_truncated(inventory)))
    uniq_rows = P.unique_jobs(inv_rows)
    row_by_id = {jid: r for r in uniq_rows if (jid := P.job_id(r)) is not None}
    key = (slot["job"], slot["pool"])
    exact_rows = [r for r in uniq_rows if _slot_job_key(r) == key]
    active_exact = [r for r in exact_rows if _job_active(r)]
    unknown_exact = [r for r in exact_rows if _row_status_ambiguous(r)]

    known_id, id_bound, bind_err = _bound_known_id(slot, boot_rec)
    if known_id is not None and not id_bound:
        if inventory is None:
            return JobEvidence(state="unknown", job_id=known_id, identity_ok=False, reason=bind_err, source="conflict")
    elif known_id is not None and id_bound:
        known_row = row_by_id.get(known_id)
        if known_row is not None and _slot_job_key(known_row) != key:
            return JobEvidence(state="unknown", job_id=known_id, row=known_row, identity_ok=False,
                               reason=f"作业 {known_id} 的名称或资源池与当前登记不符", source="conflict")
        try:
            roles = _read_job_roles(cli, known_id, human, cache)
        except P.AuthError:
            raise
        except (P.PlatformError, OSError) as exc:
            if raise_errors:
                raise
            return JobEvidence(state="unknown", job_id=known_id, row=known_row, identity_ok=False,
                               reason=f"查询作业 {known_id} 角色失败：{exc}", source="error")
        ports = P.roles_ssh_ports(roles)
        if ports and not P.roles_port_ok(roles, slot["port"]):
            return JobEvidence(state="unknown", job_id=known_id, row=known_row, roles=roles, identity_ok=False,
                               reason=f"作业 {known_id} 端口映射不是 22→{slot['port']}", source="conflict")
        r_state, has_unknown_code = _roles_state(roles)
        if r_state == "active":
            row = known_row or _synthetic_row_from_roles(slot, known_id, roles, boot_rec)
            return JobEvidence(state="active", job_id=known_id, row=row, roles=roles,
                               identity_ok=True, reason=None, source="roles")
        if r_state == "terminal":
            if known_row is not None and _job_active(known_row):
                return JobEvidence(state="unknown", job_id=known_id, row=known_row, roles=roles, identity_ok=False,
                                   reason=f"作业 {known_id} 列表与角色状态暂不一致，暂缓判定", source="conflict")
            other_active = [r for r in active_exact if P.job_id(r) != known_id]
            if max_alt_roles is not None and len(other_active) > max_alt_roles:
                return JobEvidence(state="unknown", job_id=known_id, row=known_row, roles=roles, identity_ok=False,
                                   reason="原作业已停，但同名同池存在多个活跃作业待核实", source="list")
            alt = _check_alt_active(cli, slot, other_active, human, cache, known_id=known_id)
            if alt is not None:
                return alt
            other_unknown = [r for r in unknown_exact if P.job_id(r) != known_id or _has_unknown_status(r)]
            if other_unknown:
                return JobEvidence(state="unknown", job_id=known_id, row=known_row, roles=roles, identity_ok=False,
                                   reason=f"{slot['job']} 同名同池存在未知或冲突状态作业行，暂缓判定已停", source="conflict")
            if isinstance(inventory, P.JobInventory) and inventory.pool_fallback_used and not inv_complete:
                return JobEvidence(state="unknown", job_id=known_id, row=known_row, roles=roles, identity_ok=False,
                                   reason="按资源池回退查询后历史截断，无法排除同槽位替代活跃作业", source="list")
            return JobEvidence(state="terminal", job_id=known_id, row=known_row, roles=roles,
                               identity_ok=True, reason=f"原作业 {known_id} 已进入非活跃终态", source="roles")
        if has_unknown_code:
            return JobEvidence(state="unknown", job_id=known_id, row=known_row, roles=roles, identity_ok=False,
                               reason=f"作业 {known_id} 返回未知角色状态码，暂缓判定", source="roles_unknown")
        # roles 为空或缺 status 时：若列表已有同 ID 活跃正向证据则直接采信
        if known_row is not None and _job_active(known_row):
            return JobEvidence(state="active", job_id=known_id, row=known_row, roles=roles,
                               identity_ok=True, reason=None, source="list")

    if inventory is None:
        return JobEvidence(state="unknown", job_id=known_id if id_bound else None, identity_ok=False,
                           reason="缺少可核实作业状态的列表或角色证据", source="")
    if active_exact:
        j, roles, why, _ = _match_job(cli, active_exact, slot, human, roles_by_id=cache)
        if j is not None:
            return JobEvidence(state="active", job_id=P.job_id(j), row=j, roles=roles,
                               identity_ok=True, reason=None, source="list")
        return JobEvidence(state="unknown", job_id=None, identity_ok=False, reason=why, source="list")
    if unknown_exact:
        return JobEvidence(state="unknown", job_id=known_id if id_bound else None, row=None, roles=[],
                           identity_ok=False, reason=f"{slot['job']} 存在未知或冲突状态作业行，暂缓判定已停", source="conflict")
    if inv_complete:
        return JobEvidence(state="terminal", job_id=known_id if id_bound else None, row=None, roles=[],
                           identity_ok=True, reason=f"平台上没有运行中的 {slot['job']}（{slot['pool']}）", source="list")
    return JobEvidence(state="unknown", job_id=known_id if id_bound else None, row=None, roles=[],
                       identity_ok=False, reason=f"{slot['job']} 的作业列表截断，无法确认作业身份或运行状态", source="list")


def _find_job(cli: P.Client, jobs: list[dict], s: dict, human: Callable[[], None], *,
              boot_rec: dict | None = None) -> tuple[dict | None, list[dict], str | None, bool]:
    """返回 (作业, 角色, 对不上的原因, 作业是否确实不在运行)。"""
    try:
        return _lookup_job(cli, jobs, s, human, {}, boot_rec=boot_rec)
    except _TruncatedJobs as exc:
        return None, [], str(exc), False


def _lookup_job(cli: P.Client, jobs: list[dict], s: dict, human: Callable[[], None],
                roles_by_id: dict[str, list[dict]], *, boot_rec: dict | None = None,
                evidence_out: dict[str, JobEvidence] | None = None) -> tuple[dict | None, list[dict], str | None, bool]:
    """核对先认首页已有的端口命中；有可靠 known_id 时优先走 _job_evidence 精准核实；
    按名查询传 pool_name 且最多 2 页，既能跨 >50 条历史识别运行/停机，又不放过同槽位替代活跃作业。"""
    def cands(js: list[dict]) -> list[dict]:
        return [j for j in P.unique_jobs(js) if _slot_job_key(j) == (s["job"], s["pool"]) and _job_active(j)]

    cs = cands(jobs)
    match = _match_job(cli, cs, s, human, roles_by_id=roles_by_id)
    if match[0] is not None or (cs and not P.jobs_truncated(jobs)):
        return match

    known_id, id_bound, _ = _bound_known_id(s, boot_rec)
    known_unknown_why: str | None = None
    if known_id is not None and id_bound:
        ev = _job_evidence(cli, s, boot_rec=boot_rec, inventory=None, roles_by_id=roles_by_id, human=human)
        if ev.state == "active" and ev.identity_ok and ev.row is not None:
            if evidence_out is not None and s.get("id"):
                evidence_out[s["id"]] = ev
            return ev.row, ev.roles, None, False
        if ev.state == "terminal" and ev.identity_ok:
            human()
            inv = P.job_inventory(cli, task_name=s["job"], pool_name=s["pool"], max_pages=2, human=human, pool_fallback=True)
            merged_inv = P.JobInventory(rows=P.unique_jobs([*jobs, *inv.rows]),
                                        history_complete=inv.history_complete,
                                        pages_read=inv.pages_read, total=inv.total,
                                        reason=inv.reason, task_name=s["job"], pool_name=s["pool"],
                                        pool_fallback_used=inv.pool_fallback_used)
            ev2 = _job_evidence(cli, s, boot_rec=boot_rec, inventory=merged_inv,
                                roles_by_id=roles_by_id, human=human)
            if ev2.state == "active" and ev2.identity_ok and ev2.row is not None:
                if evidence_out is not None and s.get("id"):
                    evidence_out[s["id"]] = ev2
                return ev2.row, ev2.roles, None, False
            if ev2.state == "terminal" and ev2.identity_ok:
                if evidence_out is not None and s.get("id"):
                    evidence_out[s["id"]] = ev2
                return None, [], f"平台上没有运行中的 {s['job']}（{s['pool']}）", True
            if not inv.history_complete:
                raise _TruncatedJobs(s["job"])
            return None, [], ev2.reason, False
        if ev.source in ("conflict", "roles_unknown"):
            known_unknown_why = ev.reason

    human()
    early_match: list[tuple[dict | None, list[dict], str | None, bool]] = []

    def _hit_slot(rows: list[dict]) -> bool:
        m = _match_job(cli, cands([*jobs, *rows]), s, human, roles_by_id=roles_by_id)
        if m[0] is not None:
            early_match.append(m)
            return True
        return False

    inv = P.job_inventory(cli, task_name=s["job"], pool_name=s["pool"], max_pages=2, human=human, stop_if=_hit_slot, pool_fallback=True)
    if early_match:
        return early_match[0]
    # 始终合并首页 jobs 与按名查询 inv.rows（同 ID 以 inv.rows 覆盖首页），防首页已观察到的未登记/裸行被按名查询漏索引静默吞掉（#1150）
    observed = P.unique_jobs([*jobs, *inv.rows])
    match = _match_job(cli, cands(observed), s, human, roles_by_id=roles_by_id)
    if match[0] is not None:
        return match
    if not inv.history_complete:
        raise _TruncatedJobs(s["job"])
    if known_unknown_why:
        return None, [], known_unknown_why, False
    if any(_slot_job_key(j) == (s["job"], s["pool"]) and _row_status_ambiguous(j) for j in P.unique_jobs(observed)):
        return None, [], f"{s['job']} 存在未知或状态证据不足的列表行，暂缓判定已停", False
    if match[3] and evidence_out is not None and s.get("id"):
        evidence_out[s["id"]] = JobEvidence(state="terminal", job_id=known_id if id_bound else None,
                                            identity_ok=True, reason=match[2], source="list")
    return match


def _read_job_roles(cli: P.Client, jid: str | int, human: Callable[[], None],
                    roles_by_id: dict[str, list[dict]]) -> list[dict]:
    key = str(jid)
    if key not in roles_by_id:
        human()
        raw = cli.roles(jid)
        roles_by_id[key] = raw if isinstance(raw, list) else []
    return roles_by_id[key]


def _match_job(cli: P.Client, cs: list[dict], s: dict, human: Callable[[], None], *,
               roles_by_id: dict[str, list[dict]] | None = None) -> tuple[dict | None, list[dict], str | None, bool]:
    """核对同名同池活跃候选（运行 + 创建/排队），由调用方判断列表是否足以确认停机。"""
    if not cs:
        return None, [], f"平台上没有运行中的 {s['job']}（{s['pool']}）", True
    cache = {} if roles_by_id is None else roles_by_id
    missing_id = False
    unmapped_active = False
    matched = None
    matched_roles: list[dict] = []
    for j in cs:
        if P.job_id(j) is None:
            missing_id = True
            continue
        roles = _read_job_roles(cli, j["id"], human, cache)
        if P.roles_port_ok(roles, s["port"]):
            if matched is not None:
                return None, [], f"运行中的 {s['job']} 有多个作业映射到 22→{s['port']}，无法确认作业身份", False
            matched, matched_roles = j, roles
        elif not _running(j) and not P.roles_ssh_ports(roles):
            unmapped_active = True
    if missing_id:
        return None, [], f"运行中的 {s['job']} 缺少作业 id，没法核对端口", False
    if matched is not None:
        return matched, matched_roles, None, False
    if unmapped_active:
        return None, [], f"平台上存在创建/排队中的 {s['job']}，端口尚未分配", False
    return None, [], f"运行中的 {s['job']} 端口映射都不是 22→{s['port']}", False


def find_job(cli: P.Client, jobs: list[dict], s: dict, human: Callable[[], None]) -> tuple[dict | None, list[dict], str | None]:
    """平台上这一台运行中的作业：作业名（s["job"]）、资源池对、端口 22→port。返回 (作业, 角色, 对不上的原因)。"""
    return _find_job(cli, jobs, s, human)[:3]


def _job_gpus(j: dict | None, *, detail: dict | None = None, boot_rec: dict | None = None,
              state_rec: dict | None = None, host: dict | None = None, cached_gpu: int | None = None,
              default: int | None = 1) -> int | None:
    """平台运行中作业占用 GPU 卡数的唯一实现（reconcile / _quota / _enforce_pool_quota 共用，#903）：
    1) 优先取本次详情 detail["gpu"]（from_detail 或 _unlisted_ports 刚读回的 gpuTotal 汇总）；
    2) 其次取作业行自身携带的正整数 gpuTotal / allocatedQuantity / gpu；
    3) 其次复用 fleetboot.server_gpus(default=None)（实时采集 sample/新鲜 host.gpus → boot.json clone 汇总/gpu → 历史样本/快照；
       若 j 与 boot_rec 同时存在不同 job_id 则禁止跨 ID 误套旧作业卡数）；
    4) 再回退 cached_gpu（platform.json 缓存的已知卡数）；
    5) 缺省返回 default（默认 1；传 None 时供 reconcile 区分已知/未知，避免向未登记作业写假 1）。"""
    if isinstance(detail, dict):
        dg = FB._pos_gpus(detail.get("gpu"))
        if dg is not None:
            return dg
    if isinstance(j, dict):
        for k in ("gpuTotal", "allocatedQuantity", "gpu"):
            jg = FB._pos_gpus(j.get(k))
            if jg is not None:
                return jg
    jid = P.job_id(j) if isinstance(j, dict) else None
    boot_jid = P.job_id({"id": boot_rec.get("job_id")}) if isinstance(boot_rec, dict) else None
    id_mismatch = bool(jid and boot_jid and jid != boot_jid)
    if not id_mismatch and (state_rec is not None or host is not None or boot_rec is not None):
        st = state_rec if isinstance(state_rec, dict) else {}
        live = F.worker_fresh(host) if isinstance(host, dict) else False
        sg = FB.server_gpus(
            sample=None if (st.get("down") and not live) else st.get("sample"),
            boot_rec=boot_rec,
            host=host if live else None,
            fallback_sample=st.get("sample"),
            fallback_host=host,
            default=None,
        )
        if sg is not None:
            return sg
    cg = FB._pos_gpus(cached_gpu)
    if cg is not None:
        return cg
    return default


def _quota_context(cfg: dict) -> dict:
    """为 _quota / _enforce_pool_quota 组装一次性的本地查找表（boot.json / state.json / snapshot / platform.json），避免循环内重复读盘。"""
    boots = boot()
    sts = F._load_state()
    hosts_by_id = {e["id"]: e for e in (snapshot() or {}).get("hosts") or [] if isinstance(e, dict) and e.get("id")}
    sl = FB.slots(cfg)
    active_ids = {s["id"] for s in sl}
    host_id_by_sid = {s["id"]: C.fleet_host_id(s) for s in sl}
    by_jid: dict[str, tuple[str | None, dict | None]] = {}
    by_name_pool: dict[tuple[str, str], str] = {}
    for s in sl:
        by_name_pool[(str(s["job"]), str(s["pool"]))] = s["id"]
    for sid, e in boots.items():
        if not isinstance(e, dict):
            continue
        jid = e.get("job_id")
        if jid and (sid in active_ids or jid not in by_jid):
            by_jid[str(jid)] = (sid if sid in active_ids else None, e)
    plat = platform_state()
    plat_gpu: dict[str, int] = {}
    for row in (plat.get("running") or []):
        if isinstance(row, dict) and (jid := P.job_id(row)) is not None:
            g = FB._pos_gpus(row.get("gpu"))
            if g is not None:
                plat_gpu[jid] = g
    plat_stopped = {str(x) for x in (plat.get("stopped") or ())}
    return {"boots": boots, "sts": sts, "hosts": hosts_by_id, "host_id_by_sid": host_id_by_sid,
            "by_jid": by_jid, "by_name_pool": by_name_pool, "plat_gpu": plat_gpu,
            "slots": sl, "plat_stopped": plat_stopped}


def _slot_job_key(j: dict) -> tuple[str | None, str | None]:
    return j.get("taskName"), j.get("poolName")


def _truncated_slot_job(j: dict, pending: dict[tuple[str | None, str | None], set[str]],
                        roles_by_id: dict[str, list[dict]]) -> bool:
    """按同名同池圈定待确认作业，已读到的端口能排除不相干的作业。"""
    ports = pending.get(_slot_job_key(j))
    if not ports:
        return False
    actual = P.roles_ssh_ports(roles_by_id.get(P.job_id(j) or "", []))
    return not actual or not ports.isdisjoint(actual)


def reconcile(cfg: dict, sl: list[dict], running: list[dict], found: dict[str, tuple[dict, dict]], old: dict, own: dict,
              unlisted_meta: dict[str | int | None, dict] | None = None, *,
              pending: dict[tuple[str | None, str | None], set[str]] | None = None,
              roles_by_id: dict[str, list[dict]] | None = None, partial: bool = False) -> _Reconciliation:
    """与平台核对的比对（纯函数，不连平台）。running：平台上运行中的作业；found：各台（sl 里的）找到的作业与详情 {id: (作业, from_detail 的字段)}；
    old：核对前本机的开机参数（boot.json）；own：自用主机的平台作业名 → 主机 id；
    unlisted_meta：可选 {job_id: {...}}，为未登记运行中作业附带只读连接详情与默认登记/纳管元数据（#890/#1100）。
    返回 changes（规格变动）、rows（已查到且可分类的运行中作业）、pools（各池已查到的 GPU 卡数）、public（公用池卡数）、issues（核对提示）。
    partial 表示总表首页截断或有待确认槽位；截断待确认的作业计卡，暂不写进供登记/纳管的作业列表。"""
    changes = []
    for s in sl:
        if s["id"] not in found:
            continue
        d, o = found[s["id"]][1], old.get(s["id"]) or {}
        for k, name in (("image", "镜像"), ("cpu", "CPU"), ("memory", "内存"), ("disk", "硬盘"), ("ip", "IP")):
            if o.get(k) is not None and d.get(k) is not None and o[k] != d[k]:
                changes.append((s["id"], f"{s['holder']}（{s['id']}）的{name}由 {o[k]} 变为 {d[k]}"))
    mine = {s["id"] for s in sl if s.get("mine")}
    raw_sid_by_jid = {P.job_id(j): sid for sid, (j, _) in found.items()}
    meta_map = unlisted_meta or {}
    pending, roles_by_id = pending or {}, roles_by_id or {}
    partial_risk = bool(partial) or bool(pending)
    rows, pools, issues = [], {}, []
    for j in P.unique_jobs(running):
        jid = j.get("id")
        found_sid = raw_sid_by_jid.get(P.job_id(j))
        own_sid = own.get(j.get("taskName"))
        unconfirmed = found_sid is None and _truncated_slot_job(j, pending, roles_by_id)
        raw_sid = found_sid or own_sid
        sid = f"自用 {raw_sid}" if raw_sid and (found_sid in mine or found_sid is None) else raw_sid
        row = {"id": jid, "name": j.get("taskName"), "pool": j.get("poolName"), "created": j.get("createTime"),
               "left": j.get("unusedTime"), "sid": sid}
        if sid is None:
            extra = meta_map.get(jid) or {}
            for k, v in extra.items():
                if k not in row and v is not None:
                    row[k] = v
        detail = found[cast(str, raw_sid)][1] if raw_sid in found else (meta_map.get(jid) if sid is None else None)
        boot_rec = old.get(raw_sid) if raw_sid else None
        jg_known = _job_gpus(j, detail=detail, boot_rec=boot_rec, default=None)
        if jg_known is not None and row.get("gpu") is None:
            row["gpu"] = jg_known
        jg = jg_known or 1
        pools[j.get("poolName")] = pools.get(j.get("poolName"), 0) + jg
        if unconfirmed:
            continue
        rows.append(row)
        if sid is None:
            issues.append(f"平台上运行中、看板没登记：{j.get('taskName')}（{j.get('poolName')}，{_created(j)} 创建）")
    pub = sum(n for p, n in pools.items() if p not in cfg["private_pools"])
    if cfg.get("public_max") is not None and pub > cfg["public_max"]:
        prefix = "已查到" if partial_risk else ""
        issues.append(f"{prefix}公用池运行中 {pub} 卡，超过全组上限 {cfg['public_max']} 卡")
    return {"changes": changes, "rows": rows, "pools": pools, "public": pub, "issues": issues, "partial": partial_risk}


def _cache_slot_clone(s: dict, jid: str | int, c: dict, t: float) -> None:
    """只缓存名、端口和当前登记作业一致的克隆。"""
    if not isinstance(c, dict) or c.get("taskName") != s["job"] or not P.clone_port_ok(c, s["port"]):
        raise P.PlatformError(f"{s['holder']}（{s['id']}）：克隆出的配置对不上（作业名或端口不符），没存")

    def save(b: dict) -> None:
        rec = b.get(s["id"])
        if not rec or str(rec.get("job_id")) != str(jid):
            raise P.PlatformError("读取克隆期间源作业已变化")
        rec.update(clone=c, clone_job=jid, clone_t=round(t))
    F.edit_state("boot.json", save)


def _sync_clones(r: _Run, cli: P.Client, sl: list[dict], found: dict[str, tuple[dict, dict]], issues: list[str], t: float) -> None:
    cloned = 0
    for s in sl:
        j, e = (found.get(s["id"]) or (None,))[0], boot().get(s["id"]) or {}
        if j is None or (e.get("clone") and e.get("clone_job") == j.get("id")):
            continue
        r.human()
        c = cli.clone(j["id"])
        try:
            _cache_slot_clone(s, j["id"], c, t)
        except P.PlatformError as exc:
            issues.append(str(exc))
            continue
        cloned += 1
    r.step(f"新存 {cloned} 份" if cloned else "都已有，没再克隆")


def run_sync(cfg: dict, cli: P.Client | None, password: Callable[[str], str] = P.password, pace: float = 3, t: float | None = None,
             account: str | None = None, client_factory: Callable[[str], P.Client] | None = None) -> None:
    r = _Run(pace)
    try:
        url, user = platform_conf(cfg)
        cli = login(r, cli, cfg, password=password, client_factory=client_factory, account=account)
        r.human()
        jobs = cli.jobs()
        running = [j for j in P.unique_jobs(jobs) if _running(j)]
        r.step(f"第一页 {len(jobs)} 条，运行中 {len(running)} 个")
        t = time.time() if t is None else t
        issues, found, stopped = [], {}, []
        stopped_evidence: dict[str, dict[str, Any]] = {}
        ev_map: dict[str, JobEvidence] = {}
        pending: dict[tuple[str | None, str | None], set[str]] = {}
        roles_by_id: dict[str, list[dict]] = {}
        old, sl = boot(), FB.slots(cfg)                 # 组内服务器加自用主机（自用的克隆配置给“我”开新的时用）
        handoff_registered_fallbacks(sl, boots=old)
        hosts_now = {h["id"]: h for h in snapshot().get("hosts") or []}
        fleet_sts = F._load_state()
        down_s = float(cfg.get("auto_recover_min", 3)) * 60
        for s in sl:
            try:
                j, roles, why, is_stopped = _lookup_job(cli, jobs, s, r.human, roles_by_id,
                                                        boot_rec=old.get(s["id"]), evidence_out=ev_map)
            except _TruncatedJobs as exc:
                pending.setdefault((s["job"], s["pool"]), set()).add(str(s["port"]))
                issues.append(f"{s['holder']}（{s['id']}）：{exc}")
                continue
            if j is None:
                issues.append(f"{s['holder']}（{s['id']}）：{why}")
                if is_stopped:
                    stopped.append(s["id"])
                    ev = ev_map.get(s["id"])
                    stopped_evidence[s["id"]] = {
                        "source": (ev.source if ev and ev.source else "list"),
                        "confirmed_at": round(t),
                        "job_id": ev.job_id if ev else None,
                        "identity_ok": bool(ev.identity_ok) if ev else True,
                    }
                continue
            d = from_detail({"workTaskRoleVOList": roles, "poolName": j.get("poolName"), "createTime": j.get("createTime")})
            found[s["id"]] = (j, d)
            since = _confirmed_down_since(_host_down_info(s, hosts_now, fleet_sts), t, down_s)
            if since is not None and _job_active(j) and not drop_pending(old.get(s["id"])):
                _mark_host_fault(s["id"], since, t)
            if C.is_scm_slot(s):
                R.confirm_running(C.fleet_host_id(s) or s["id"], j)
            def upd(b: dict[str, Any], s: dict[str, Any] = s, j: dict[str, Any] = j, d: dict[str, Any] = d) -> None:
                e = b.setdefault(s["id"], {})
                if e.get("clone") and (e.get("clone_job") != j.get("id")
                                       or (j.get("poolName") and e.get("pool") and e.get("pool") != j.get("poolName"))):
                    for k in ("clone", "clone_job", "clone_t"):
                        e.pop(k, None)
                e.update(d, holder=s["holder"], job=j.get("taskName"), job_id=j.get("id"), src="平台核对", t=round(t))
            F.edit_state("boot.json", upd)
        running = P.unique_jobs([*running, *(j for j, _ in found.values())])
        if found:
            handoff_registered_fallbacks(s for s in sl if s["id"] in found)
        _release_stopped_fallbacks(cli, jobs, r.human, roles_by_id)
        r.step(f"对上 {len(found)} / {len(sl)} 台")
        _sync_clones(r, cli, sl, found, issues, t)
        try:
            info = FB.read_pools(cli, cfg, r.human, t)
            r.step(f"{len(info['pools'])} 个池、{len(info['volumes'])} 个存储卷、{sum(len(v) for v in info['images'].values())} 个镜像标签")
        except P.AuthError:
            raise
        except Exception as x:  # noqa: BLE001 — 只读的附带信息，没读成不耽误核对
            issues.append(f"读资源池与镜像没成功：{x}")
            r.step(f"没读成：{x}")
        own = {h.get("platform_job"): h["id"] for h in active_hosts() if h.get("platform_job")}
        unlisted_meta: dict[str | int | None, dict] = {}
        found_ids = {P.job_id(j) for j, _ in found.values()}
        all_ppl = FB.known_people_names(cfg)
        all_hs = C.all_hosts()
        fleet_ids = {str(s["id"]) for s in cfg.get("servers") or []}
        host_ids = {str(h["id"]) for h in all_hs}
        fetched_unlisted = 0
        skipped_unlisted = 0
        for j in running:
            jid = j.get("id")
            key = P.job_id(j)
            if key is None or key in found_ids or j.get("taskName") in own or _truncated_slot_job(j, pending, roles_by_id):
                continue
            meta: dict = {}
            suggested_holder = FB.infer_job_holder(j.get("taskName"), all_ppl)
            if suggested_holder:
                meta["suggested_holder"] = suggested_holder
            if fetched_unlisted >= SYNC_UNLISTED_DETAIL_LIMIT:
                skipped_unlisted += 1
                if meta:
                    unlisted_meta[jid] = meta
                continue
            fetched_unlisted += 1
            try:
                roles = _read_job_roles(cli, jid, r.human, roles_by_id)
                d = from_detail({"workTaskRoleVOList": roles, "poolName": j.get("poolName"), "createTime": j.get("createTime")})
                ip = d.get("ip")
                p22 = (d.get("ports") or {}).get("22")
                port = int(p22) if p22 and str(p22).isdigit() and P.PORTS[0] <= int(p22) <= P.PORTS[1] else None
                ssh = FB.ext_host(ip, cfg) if ip else None
                restore = next((str(h["id"]) for h in all_hs if h.get("returned") and ssh and port
                                and h.get("ssh") == ssh and int(h.get("port") or 0) == port
                                and str(h["id"]) not in fleet_ids), None)
                auto_id = FB.sid_of(ssh, port) if ssh and port else None
                if auto_id and (auto_id in fleet_ids or auto_id in host_ids):
                    auto_id = None
                for k, v in (("ip", ip), ("ssh", ssh), ("port", port), ("gpu", d.get("gpu")), ("image", d.get("image")),
                             ("cpu", d.get("cpu")), ("memory", d.get("memory")), ("disk", d.get("disk")),
                             ("suggested_id", auto_id), ("restore_id", restore)):
                    if v is not None:
                        meta[k] = v
            except P.AuthError:
                raise
            except Exception as x:  # noqa: BLE001 — 单条未登记作业详情失败不阻断核对
                issues.append(f"读取未登记作业 {j.get('taskName')} 详情没成功：{x}")
            if meta:
                unlisted_meta[jid] = meta
        if skipped_unlisted:
            issues.append(f"未登记运行中作业超过 {SYNC_UNLISTED_DETAIL_LIMIT} 个，其余 {skipped_unlisted} 个暂未补查连接详情")
        rec = reconcile(cfg, sl, running, found, old, own, unlisted_meta=unlisted_meta,
                        pending=pending, roles_by_id=roles_by_id, partial=P.jobs_truncated(jobs))
        issues += rec["issues"]
        res = {"t": round(t), "user": user,
               "running": rec["rows"], "stopped": stopped,
               **({"stopped_evidence": stopped_evidence} if stopped_evidence else {}),
               "issues": issues, "changes": [m for _, m in rec["changes"]],
               "partial": bool(rec["partial"])}
        F.state_dir().mkdir(parents=True, exist_ok=True)
        save_json(F.state_file("platform.json"), res)
        for sid in stopped:
            _reset_recover_gate(sid, clear_fault=True, notify_wake=False, cfg=cfg)
        for sid, m in rec["changes"]:
            F._event("boot", sid, m, t)
        summary = "仅核对首页（统计可能不全）" if res["partial"] else "都对得上"
        r.done(f"{len(issues)} 条核对提示" if issues else summary)
        if stopped:
            _trigger_wake()
    except Exception as x:  # noqa: BLE001 — 停在出错的那一步，页面显示原因
        r.fail(x)


def _clear_mine_overrides(hid: str, mine_h: dict, *, borrow_only: bool, ovr_fn: _Clear = clear_overrides,
                          ovr_run: _RunSSH | None = None) -> tuple[bool, str]:
    """纳管或接成自用主机时清理共享盘 hosts/<hid>/overrides.json 遗留借用指令（优先同盘在用主机代办，失败回退目标机自身，异常不抛错）。"""
    home = mine_h["worker_home"]
    for kw in ({"skip": {hid}}, {"target": mine_h}):
        try:
            ok, msg = ovr_fn(hid, home=home, borrow_only=borrow_only, ssh_fn=ovr_run, **cast("_ClearTarget", kw))
        except Exception as x:  # noqa: BLE001 — 远端清理异常不阻断已落盘的自用主机登记
            ok, msg = False, str(x)
        if ok:
            return True, msg
    return False, msg  # pyright: ignore[reportUnboundVariable]  固定先后尝试两种目标，失败时均有消息


def _validate_unlisted_id(raw_id: str | None, U: _Users, *, what: str = "主机 id") -> str | None:
    """校验未登记作业登记/纳管使用的主机或服务器 ID 格式与保留名（register_unlisted_server 与 adopt_unlisted 共用）。"""
    from .worker.pure import POOL, is_pool_id
    val = str(raw_id or "").strip() or None
    if val is None:
        return None
    if not P.SSH_SEG_RE.fullmatch(val) or ".." in val:
        raise U.Denied(400, f"{what} 格式不对（只能用字母、数字、. _ -，最多 64 个字符）：{val}")
    if val == POOL or is_pool_id(val):
        raise U.Denied(400, f"{what} 不能使用保留算力池名：{val}")
    return val


def _load_unlisted_row(cfg: dict | None, job_id: str, U: _Users, *, verb: str) -> tuple[dict, dict, str, str, str]:
    """校验 [fleet] 配置、平台并发占位、作业在最近一次核对的未登记列表中且核对账号与当前配置一致（共用唯一实现）。"""
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        raise U.Denied(404, "主机清单里没有 [fleet] 段")
    if op().get("active"):
        raise P.PlatformError("正在操作平台，等它做完")
    jid = str(job_id or "").strip()
    if not jid:
        raise U.Denied(400, f"缺少要{verb}的平台作业 id")

    plat = platform_state()
    row = next((x for x in (plat.get("running") or []) if str(x.get("id")) == jid), None)
    if row is None:
        raise U.Denied(404, "在最近一次平台核对结果里找不到该运行中作业：请先「与平台核对」")
    if row.get("sid"):
        raise P.PlatformError(f"作业 {row.get('name')} 已在看板登记（{row['sid']}），不能重复{verb}")

    job_name = str(row.get("name") or "").strip()
    pool = str(row.get("pool") or "").strip()
    if not job_name or not pool:
        raise P.PlatformError("该平台作业记录缺少作业名或资源池：请重新「与平台核对」")
    _, plat_user = platform_conf(cfg)
    plat_cached_user = cast(str, plat.get("user")).strip() if isinstance(plat.get("user"), str) and cast(str, plat.get("user")).strip() else None
    if plat_cached_user and plat_cached_user != plat_user:
        raise U.Denied(403, f"最近一次平台核对账号（{plat_cached_user}）与当前配置（{plat_user}）不一致，请重新「与平台核对」")
    return cfg, row, jid, job_name, pool


def _unlisted_detail(client: P.Client | None, now: float, row: dict, jid: str, job_name: str, pool: str, *,
                     human: Callable[[], None] | None = None, verb: str = "登记") -> tuple[dict, dict | None, object]:
    """未登记作业详情复核（登记组内服务器与纳管自用主机共用）：优先用热会话复核运行态、端口并只读补全 clone，无热态沿用核对缓存。"""
    _restore()
    with LOCK:
        cli = client if client is not None else SESS.get("cli")
        at = SESS.get("at") if cli is SESS.get("cli") else None
    if cli is not None:
        until = P.token_exp(getattr(cli, "token", None), at)
        if until is not None and until - now <= 600:
            cli = None

    detail: dict = {}
    clone_cfg: dict | None = None
    created = row.get("created")
    human_fn = human if human is not None else _Run(1.0).human
    if cli is not None:
        try:
            inv = P.job_inventory(cli, task_name=job_name, pool_name=pool, max_pages=2, human=human_fn, pool_fallback=True)
            js = [x for x in inv.exact(task_name=job_name, pool_name=pool) if P.job_id(x) == jid]
            live_j = next((x for x in js if _running(x)), None)
            if live_j is None:
                if not inv.history_complete:
                    if hasattr(cli, "roles"):
                        human_fn()
                        roles_chk = cli.roles(jid)
                    else:
                        roles_chk = []
                    if _roles_state(roles_chk)[0] == "terminal":
                        raise P.PlatformError(f"平台上作业 {job_name}（{pool}）已不在运行：请重新「与平台核对」")
                    raise P.PlatformError(f"作业 {job_name} 的列表未完整返回且未命中运行中作业 {jid}，请重新「与平台核对」")
                raise P.PlatformError(f"平台上作业 {job_name}（{pool}）已不在运行：请重新「与平台核对」")
            created = live_j.get("createTime") or created
            human_fn()
            roles = cli.roles(jid)
            detail = from_detail({"workTaskRoleVOList": roles, "poolName": pool, "createTime": created})
            p22 = (detail.get("ports") or {}).get("22")
            if p22 and str(p22).isdigit():
                try:
                    human_fn()
                    c_raw = cli.clone(jid)
                    if (c_raw or {}).get("taskName") == job_name and P.clone_port_ok(c_raw, int(p22)):
                        clone_cfg = c_raw
                except P.AuthError:
                    raise
                except Exception:  # noqa: BLE001 — 克隆只读补全失败不阻断登记/纳管，后续核对可再补
                    clone_cfg = None
        except P.AuthError as x:
            logout(f"{verb}核对时平台登录失效，已退出：{x}", mark_expired=True, lost_why=str(x), t=now, expect_cli=cli)
            raise P.PlatformError(f"平台登录已失效，无法复核作业状态：{x}") from None
    else:
        for k in ("ip", "gpu", "image", "cpu", "memory", "disk"):
            if row.get(k) is not None:
                detail[k] = row[k]
        if row.get("port") is not None:
            detail["ports"] = {"22": str(row["port"])}
        if created:
            detail["created"] = created
        detail["pool"] = pool
    return detail, clone_cfg, created


def _unlisted_target(cfg: dict, detail: dict, jid: str, job_name: str, pool: str,
                     custom_id: str | None, U: _Users, *, allow_restore: bool,
                     verb: str, id_label: str) -> tuple[str, int, list[dict], dict | None, str]:
    """核对连接地址、全量查重（[[fleet.servers]] / [[hosts]] / boot.json）并确定最终目标 ID（共用唯一实现）。"""
    ip = detail.get("ip")
    p22 = (detail.get("ports") or {}).get("22")
    if not ip or not p22 or not str(p22).isdigit():
        raise P.PlatformError("缺少该作业的节点 IP 或 22 端口映射：请先确认作业映射了 SSH 端口，并登录平台重新「与平台核对」")
    port = int(p22)
    if not (P.PORTS[0] <= port <= P.PORTS[1]):
        raise P.PlatformError(f"该作业映射端口 {port} 不在平台允许范围 {P.PORTS[0]}–{P.PORTS[1]} 内")
    ssh = FB.ext_host(str(ip), cfg)
    if not ssh:
        raise P.PlatformError(f"作业在 {ip} 上，不知道本机怎么连它：请先确认主机清单里有同网段主机")

    # 严格防重：不得覆盖在用 [[hosts]] 或 [[fleet.servers]]，也不得重复登记同一作业
    for s in cfg.get("servers") or []:
        if s.get("ssh") == ssh and int(s.get("port") or 0) == port:
            raise P.PlatformError(f"{ssh}:{port} 已登记为组内服务器 {s['id']}（{s.get('holder')}），不能重复{verb}")
        if s.get("job") == job_name and s.get("pool") == pool:
            raise P.PlatformError(f"作业 {job_name}（{pool}）已登记为组内服务器 {s['id']}，不能重复{verb}")
    for h in active_hosts():
        if h.get("ssh") == ssh and int(h.get("port") or 22) == port:
            raise P.PlatformError(f"{ssh}:{port} 已登记为在用主机 {h['id']}，不能重复{verb}")
        if h.get("platform_job") == job_name and h.get("platform_pool") == pool:
            raise P.PlatformError(f"作业 {job_name}（{pool}）已登记为在用主机 {h['id']}，不能重复{verb}")
    active_ids = {str(h["id"]) for h in active_hosts()} | {str(s["id"]) for s in cfg.get("servers") or []}
    for bid, be in boot().items():
        if bid in active_ids and str(be.get("job_id") or "") == jid:
            raise P.PlatformError(f"平台作业 {jid} 已登记在主机 {bid} 上，不能重复{verb}")

    all_hs = C.all_hosts()
    restore_host = (
        next((h for h in all_hs if h.get("returned") and h.get("ssh") == ssh and int(h.get("port") or 22) == port), None)
        if allow_restore else None
    )
    if restore_host is not None:
        restore_id = str(restore_host["id"])
        if custom_id is not None and custom_id != restore_id:
            raise P.PlatformError(f"{ssh}:{port} 对应已归还自用主机 {restore_id}，请留空主机 id 或填写 {restore_id} 以恢复原主机")
        target_id = restore_id
    else:
        target_id = custom_id or FB.sid_of(ssh, port)

    _validate_unlisted_id(target_id, U, what=id_label)
    if any(str(s["id"]) == target_id for s in cfg.get("servers") or []):
        if restore_host is not None:
            raise P.PlatformError(f"待恢复主机 id {target_id} 与现存组内服务器重名，请先处理主机清单冲突")
        if custom_id is None:
            raise P.PlatformError(f"默认{id_label} {target_id} 已被组内服务器占用，请指定一个不冲突的{id_label}")
        raise P.PlatformError(f"{id_label} {target_id} 已被组内服务器占用")
    if any(str(h["id"]) == target_id and h is not restore_host for h in all_hs):
        if custom_id is None:
            raise P.PlatformError(f"默认{id_label} {target_id} 已在主机清单中存在，请指定一个不冲突的{id_label}")
        raise P.PlatformError(f"主机清单里已有主机 id {target_id}，请换一个 id")
    return ssh, port, all_hs, restore_host, target_id


def _record_unlisted(sid: str, detail: dict, holder: str, job_name: str, jid: str, pool: str,
                     port: int, now: float, created: object, clone_cfg: dict | None, *,
                     plat_sid: str, src: str) -> None:
    """统一写入 boot.json、清理旧停机/故障状态、更新 platform.json 的 sid 并消除未登记告警（失败自动回滚 boot.json）。"""
    def upd_boot(b: dict[str, Any]) -> tuple[dict | None, dict]:
        # 重建干净条目：未取得当前作业有效克隆配置时绝不保留旧条目遗留的 clone/clone_job/clone_t/dropped 等脏字段
        e = {
            **detail,
            "holder": holder,
            "job": job_name,
            "job_id": jid,
            "pool": pool,
            "ports": {"22": str(port), **(detail.get("ports") or {})},
            "src": src,
            "t": round(now),
        }
        if created:
            e["created"] = created
        if clone_cfg is not None:
            e.update(clone=clone_cfg, clone_job=jid, clone_t=round(now))
        previous = b.get(sid)
        b[sid] = e
        return previous, e

    unlisted_prefix = f"平台上运行中、看板没登记：{job_name}（{pool}，"

    def upd_plat(d: dict[str, Any]) -> None:
        for item in d.get("running") or []:
            if str(item.get("id")) == jid:
                item["sid"] = plat_sid
                for k in ("suggested_id", "restore_id", "suggested_holder"):
                    item.pop(k, None)
        if d.get("issues"):
            d["issues"] = [m for m in d["issues"] if not str(m).startswith(unlisted_prefix)]

    previous, added = F.edit_state("boot.json", upd_boot)
    try:
        _forget_id(sid)
        F.edit_state("platform.json", upd_plat)
        _handoff_fallback(sid, job_name, jid, pool, detail)
    except Exception:
        def restore(b: dict[str, Any]) -> None:
            if b.get(sid) == added:
                if previous is None:
                    b.pop(sid, None)
                else:
                    b[sid] = previous
        F.edit_state("boot.json", restore)
        raise


def register_unlisted_server(job_id: str, account: str | None = None, *, holder: str | None = None,
                             server_id: str | None = None, cfg: dict | None = None,
                             client: P.Client | None = None, forget_fn: Callable[[dict], None] | None = None,
                             t: float | None = None, pace: float = 1.0,
                             human: Callable[[], None] | None = None) -> dict:
    """将「与平台核对」发现的未登记运行中 SCM 作业一键登记为组内服务器（[[fleet.servers]]，唯一实现，#1100）：
    - 强制过服务租约 LS.need()（备节点拒绝）与 _platform_slot() 互斥占位；
    - 复核运行态/端口并尽力补拉克隆配置，严格防重后原子写 hosts.toml + boot.json + platform.json（不安装、不拉起 worker）；
    - 若持有人尚未在人员名册中登记，同步补齐名册条目；任一步失败完整回滚，完成后清理旧主机密钥并唤醒看板采集。"""
    LS.need("登记组内服务器")
    with _platform_slot() as claimed:
        if not claimed:
            raise TransientBusyError("正在自动续登平台，请稍候重试")
        return _register_unlisted_server(job_id, account, holder, server_id, cfg, client, forget_fn, t,
                                         human=human if human is not None else _Run(pace).human)


def _register_unlisted_server(job_id: str, account: str | None, holder: str | None, server_id: str | None,
                              cfg: dict | None, client: P.Client | None,
                              forget_fn: Callable[[dict], None] | None, t: float | None, *,
                              human: Callable[[], None] | None = None) -> dict:
    from . import users as U

    cfg, row, jid, job_name, pool = _load_unlisted_row(cfg, job_id, U, verb="登记")
    custom_id = _validate_unlisted_id(server_id, U, what="服务器 id")

    raw_holder = str(holder or "").strip() or str(row.get("suggested_holder") or "").strip() or (
        FB.infer_job_holder(job_name, FB.known_people_names(cfg)) or ""
    )
    if not raw_holder or not P.NAME_RE.match(raw_holder):
        raise U.Denied(400, f"持有人名字格式不对（只能用字母、数字、_ ~ -，最多 32 个）：{raw_holder or '（空）'}")
    now = time.time() if t is None else t
    detail, clone_cfg, created = _unlisted_detail(client, now, row, jid, job_name, pool, human=human, verb="登记")
    ssh, port, _, _, target_id = _unlisted_target(
        cfg, detail, jid, job_name, pool, custom_id, U, allow_restore=False, verb="登记", id_label="服务器 id",
    )
    gpus = FB.parse_gpus(detail.get("gpu"))

    added_person = False
    with R._host_lock(target_id), C.HOSTS_LOCK:
        path = C.hosts_file()
        original = path.read_bytes() if path.exists() else None
        # 锁内复核名册归属，先锁定回滚目标名再调用 set_person，避免写完 people.json 后在审计日志阶段抛错漏回滚。
        existing_person = FB.roster_name(F.registered_people(), raw_holder)
        final_holder = existing_person or raw_holder
        need_add_person = existing_person is None
        rollback_person = final_holder if need_add_person else None
        try:
            C.add_fleet_server(
                target_id, final_holder, ssh, port, pool,
                job=job_name, gpus=gpus if (gpus and gpus > 1) else None, manage=False, comment="平台登记时加的",
            )
            if need_add_person:
                FB.set_person(final_holder, create=True, roster_only=True, cfg=F.conf() or cfg, t=now)
                added_person = True
            _record_unlisted(
                target_id, detail, final_holder, job_name, jid, pool, port, now, created, clone_cfg,
                plat_sid=target_id, src="平台登记",
            )
        except Exception:
            if rollback_person is not None:
                F.edit_state("people.json", lambda d: d.pop(rollback_person, None))
            if original is not None and path.exists() and path.read_bytes() != original:
                write_atomic(path, original)
            elif original is None and path.exists():
                path.unlink(missing_ok=True)
            raise

    (forget_fn or F.forget)({"id": target_id, "ssh": ssh, "port": port})
    actor_person, actor_err = person_of(account) if account else (None, None)
    who_log = (actor_person if actor_person and not actor_err else None) or account or final_holder
    F._event("fleet_boot", target_id, f"{final_holder}（{target_id}）平台登记：登记运行中作业 {job_name}（{pool}，22→{port}）", now, who_log)
    _trigger_wake()
    person_note = f"，已自动加入人员名册（{final_holder}）" if added_person else ""
    msg = (f"已登记为组内服务器 {target_id}（持有人 {final_holder}，{ssh}:{port}），已清理旧主机密钥{person_note}，不安装 worker，看板将自动探活"
           + ("" if clone_cfg else "；克隆配置将在下次「与平台核对」补存"))
    return {"id": target_id, "holder": final_holder, "ssh": ssh, "port": port, "job": job_name, "pool": pool,
            "gpu": detail.get("gpu"), "has_clone": bool(clone_cfg), "person_added": added_person,
            "msg": msg, "ops": view(F.conf() or cfg, t=now)}


def adopt_unlisted(job_id: str, account: str, *, host_id: str | None = None, label: str | None = None,
                   cfg: dict | None = None, client: P.Client | None = None, forget_fn: Callable[[dict], None] | None = None, clear_ovr: _Clear | None = None, ssh_fn: F.SSH | None = None,
                   t: float | None = None, pace: float = 1.0, human: Callable[[], None] | None = None) -> dict:
    """将「与平台核对」发现的未登记运行中 SCM 作业一键纳管为当前管理员的自用主机（唯一实现，#890/#1100）：
    - 强制过服务租约 LS.need()（备节点拒绝）与 _platform_slot() 互斥占位；
    - 优先复用热登录态实时复核作业仍在运行并补拉克隆配置，无热态时回退 platform.json 核对缓存；
    - 严格防重后复用 config.add_mine_host 写回 hosts.toml，更新 boot.json / platform.json，清旧 host key、共享盘遗留借用指令与本机拉起冷却。"""
    LS.need("纳管平台作业")
    # 纳管同步执行，没有 op.json 接手。查重、复核和登记共用一次占位，忙时不能绕到缓存重复纳管。
    with _platform_slot() as claimed:
        if not claimed:
            raise TransientBusyError("正在自动续登平台，请稍候重试")
        return _adopt_unlisted(job_id, account, host_id, label, cfg, client, forget_fn, clear_ovr, ssh_fn, t,
                               human=human if human is not None else _Run(pace).human)


def _adopt_unlisted(job_id: str, account: str, host_id: str | None, label: str | None, cfg: dict | None,
                    client: P.Client | None, forget_fn: Callable[[dict], None] | None, clear_ovr: _Clear | None,
                    ssh_fn: F.SSH | None, t: float | None, *, human: Callable[[], None] | None = None) -> dict:
    from . import overview as O
    from . import users as U

    cfg, row, jid, job_name, pool = _load_unlisted_row(cfg, job_id, U, verb="纳管")
    actor, err = person_of(account)
    if err or not actor:
        raise U.Denied(403, err or "当前账号未绑定组内人员，无法登记自用主机归属")
    custom_id = _validate_unlisted_id(host_id, U, what="主机 id")
    custom_label = str(label or "").strip() or None
    if custom_label is not None:
        if len(custom_label) > C.TITLE_MAX or any(ch in custom_label for ch in ("\r", "\n")):
            raise U.Denied(400, f"显示标签不能换行，最多 {C.TITLE_MAX} 个字")

    now = time.time() if t is None else t
    detail, clone_cfg, created = _unlisted_detail(client, now, row, jid, job_name, pool, human=human, verb="纳管")
    ssh, port, _, restore_host, target_id = _unlisted_target(
        cfg, detail, jid, job_name, pool, custom_id, U, allow_restore=True, verb="纳管", id_label="主机 id",
    )

    target_label = custom_label or f"{target_id}（自用）"
    # 新增与恢复旧条目都可能在替换文件后的审计写入阶段失败。锁内按原字节回滚，避免再次依赖审计库。
    # 登记清理会调用 renew.forget，与 worker 恢复回调保持主机锁在前的顺序。
    with R._host_lock(target_id), C.HOSTS_LOCK:
        path = C.hosts_file()
        original = path.read_bytes()
        try:
            _, hid = C.add_mine_host(target_id, job_name, ssh, port, pool, target_label, actor, update_label=bool(custom_label))
            saved_host = next((h for h in active_hosts() if str(h["id"]) == hid), {})
            final_label = str(saved_host.get("label") or target_label)

            was_dropped = bool((boot().get(hid) or {}).get("dropped"))
            _record_unlisted(
                hid, detail, actor, job_name, jid, pool, port, now, created, clone_cfg,
                plat_sid=f"自用 {hid}", src="平台纳管",
            )
        except Exception:
            if path.read_bytes() != original:
                write_atomic(path, original)
            raise

    tgt = next((s for s in FB.mine(cfg) if s["id"] == hid),
               {"id": hid, "ssh": ssh, "port": port, "mine": True,
                "known_hosts": saved_host.get("known_hosts") or os.path.expanduser("~/.ssh/known_hosts")})
    (forget_fn or F.forget)(tgt)
    mine_h = _mine_host_spec(hid, tgt)
    ovr_fn = clear_ovr or clear_overrides
    ovr_run = (lambda h, cmd: ssh_fn(h, cmd)[:2]) if ssh_fn is not None else None
    ovr_cleared, ovr_msg = _clear_mine_overrides(
        hid, mine_h, borrow_only=not was_dropped, ovr_fn=ovr_fn, ovr_run=ovr_run,
    )
    if ovr_cleared and ovr_msg and ovr_msg != "无遗留借用指令":
        log(f"平台纳管 {hid}：{ovr_msg}")
    elif not ovr_cleared:
        log(f"平台纳管 {hid}：未能清理遗留借用指令：{ovr_msg}")
    O.clear_sent(hid)
    O.clear_relaunch(hid)
    F._event("fleet_boot", hid, f"{actor}（{hid}）平台纳管：接管运行中作业 {job_name}（{pool}，22→{port}）", now, actor)
    ovr_note = f"；{ovr_msg}" if ovr_cleared and ovr_msg and ovr_msg != "无遗留借用指令" else ""
    msg = (f"已纳管为自用主机 {hid}（{ssh}:{port}），已清理旧主机密钥{ovr_note}，看板下一轮采集将自动拉起 worker"
           + ("" if clone_cfg else "；克隆配置将在下次「与平台核对」补存"))
    return {"id": hid, "label": final_label, "ssh": ssh, "port": port, "job": job_name, "pool": pool,
            "holder": actor, "gpu": detail.get("gpu"), "has_clone": bool(clone_cfg), "restored": bool(restore_host),
            "msg": msg, "ops": view(F.conf() or cfg, t=now)}


# ---------- 续租、开保活 ----------
def _until(fn: Callable[[], _T | Literal[False] | None], what: str, wait_s: float, poll: float) -> _T:
    t0 = time.time()
    while True:
        v = fn()
        if v:
            return v
        if time.time() - t0 >= wait_s:
            raise P.PlatformError(f"等了 {wait_s / 60:.0f} 分钟还没{what}")
        time.sleep(poll)


def _srv(sid: str, *, stopped_ids: Iterable[str] = (), **flags: object) -> None:
    def upd(st: dict[str, Any]) -> None:
        servers = st.setdefault("servers", {})
        for old_id in stopped_ids:
            servers.setdefault(old_id, {})["stopped"] = True
        servers.setdefault(sid, {}).update(flags)
        st["updated"] = round(board_now(), 3)
    F.edit_state("op.json", upd)


def _mark_op_done_host(sid: str, at: float) -> None:
    """记录批量操作中单台主机独立完成时刻与新登记 ID（供 host_op_grace 精准按机计时，不修改 servers[sid] 既有字段契约）。"""
    ts = round(at, 3)

    def upd(st: dict[str, Any]) -> None:
        st.setdefault("done_at", {})[str(sid)] = ts
        eids = st.setdefault("extra_ids", [])
        if str(sid) not in eids:
            eids.append(str(sid))
        st["updated"] = ts
    F.edit_state("op.json", upd)


def _probe(sid: str, *, suppress_up: bool = False, grab: bool = False) -> tuple[str | None, str]:
    """现在探一次这一台（与看板共用状态与锁），返回 (状态, 在跑什么)；连不上算 down。
    suppress_up=True 供续租/自动拉起/重开善后探测使用：仅抑制当前主机的「恢复连接」推送（仍记 fleet_up 事件并清 down 状态），
    其余主机的租期提醒与保活守护异常均照常经 notify_tick 分发（#808）。"""
    groups: dict[str, list[str]] = {}
    per_user: dict[str, list[str]] = {}
    started = board_now()
    F.tick(force=sid, busy=busy(), groups=groups, per_user=per_user, suppress_up=suppress_up)
    F.notify_tick(groups, per_user)
    return _probe_sample(sid, started if grab else None)


def _probe_sample(sid: str, since: float | None) -> tuple[str | None, str]:
    """抢卡只接受有效的 GPU 样本。提交前读缓存，停旧前要求本次探测。"""
    st = F._load_state().get(sid) or {}
    if "ssh_busy_at" in st:
        return None, st["error"]
    if st.get("fails"):
        return "down", st.get("error") or "连不上"
    smp = st.get("sample") or {}
    if since is not None and ((st.get("last") or 0) < since or st.get("down") or smp.get("gpu_procs_ok") is not True
                 or not smp.get("gpus") or any(g.get("unacct_busy") for g in smp["gpus"])):
        return None, "未取得有效的 GPU 探测结果"
    return smp.get("state"), F._brief_work(smp) if smp.get("work") else ""


def _probe_mine(hid: str, *, borrowed: bool = False, grab: bool = False) -> tuple[str | None, str]:
    """自用主机与借用中组内服务器此刻的状态：取看板最近一次采集（worker 的任务与 GPU 进程归属），不另外 ssh。
    快照里没有这台、或 worker 没状态：状态 None（没探到，与组内服务器从没探过一样，要勾「已说好」才动）。"""
    snap = snapshot()
    e = next((x for x in snap.get("hosts") or [] if x.get("id") == hid), None)
    if e is None:
        return None, "没探到"
    if grab and (e.get("age") or 0) + (board_now() - snap["generated"] if snap.get("generated") else 0) >= C.STALE_S:
        return None, "主机状态已过期"
    return _worker_load(e, borrowed=borrowed, grab=grab)


def _worker_load(e: dict, *, borrowed: bool = False, grab: bool = False) -> tuple[str | None, str]:
    state, work = FB.worker_probe_state(e, borrowed=borrowed, grab=grab)
    return state, "、".join(w["label"] for w in work if w.get("label"))


def _lw(s: dict) -> dict | None:
    """这一台本地盘开机以来的新写入（fleet.local_writes，#149）：组内服务器取最近一次探测（_probe 刚探过）与扫出的路径，
    自用主机、升格常驻主机与借用中服务器取看板最近一次采集（与 _probe_mine 同一份快照，非自用主机快照无值时回退探测记录）。"""
    if s.get("mine"):
        return next((e.get("lw") for e in snapshot().get("hosts") or [] if e.get("id") == s["id"]), None)
    if C.is_fleet_worker_managed(s):
        hid = C.fleet_host_id(s)
        return next((e.get("lw") for e in snapshot().get("hosts") or [] if e.get("id") == hid), None) or F.server_lw(F._load_state().get(s["id"]) or {})
    return F.server_lw(F._load_state().get(s["id"]) or {})


def _risk(s: dict, st: str | None, what: str, lw: dict | None = None, kind: str = "renew", *, ignore_lw: bool = False) -> str | None:
    """这一台此刻为什么不能直接动（续租、关机、换人要先勾「已说好」）；None 是可以动。
    自用主机上 worker 有任务在跑的那一支只有续租走到：关机、换人在 _need_ack 里先一步拒绝。
    lw：本地盘开机以来的新写入（local_writes）：labmon 之外写的到 LOCAL_ACK（risk）时同样要勾（续租、关机、换人都会清空本地盘，#149）。
    ignore_lw：仅对受管 SCM 常驻主机（C.is_scm_slot(s)，含自用主机与算力池升格常驻主机）跳过 lw 风险检查，
    绝不绕过在跑任务、外部 GPU 进程、未探到状态或不可自愈本地依赖检查，且对未入池组内他人机与借用机完全无效（#326/#908）。"""
    worker_side = C.is_fleet_worker_managed(s)
    if st == "job":
        return f"worker 还有任务在跑（{what}）" if worker_side else f"在跑实验（{what}）"
    if st == "unknown":
        return f"有 labmon 之外的 GPU 进程（{what}）" if worker_side else f"有未识别的 GPU 进程（{what}）"
    if st is None or (kind == "grab" and st not in ("idle", "keepalive")):
        return "没探到这台此刻在跑什么"
    if ignore_lw and C.is_scm_slot(s):
        return None
    return F.lw_text(lw, OP_NAMES.get(kind, kind)) or None


def _need_ack(kind: str, s: dict, st: str | None, what: str, ack: Container[str], tail: str, lw: dict | None = None, *, ignore_lw: bool = False) -> None:
    """续租、关机、换人开始前：这一台此刻能不能动。在跑实验、有未识别的 GPU 进程、没探到的、本地盘写了不少（lw 的 risk）的，要页面上勾过「已说好」（ack 里有它）。
    自用与升格常驻主机上 worker 还有任务在跑：续租勾「可以中断」就行；关机、换人不行，先在主机页暂停队列（不中断任务）。"""
    if kind != "renew" and C.is_scm_slot(s) and st == "job":
        raise P.PlatformError(f"{s['id']} 上 worker 还有任务在跑（{what}）：先在主机页暂停队列；{tail}")
    why = _risk(s, st, what, lw, kind, ignore_lw=ignore_lw)
    if why and s["id"] not in ack:
        raise P.PlatformError(f"{s['label'] if s.get('mine') else s['holder']}（{s['id']}）现在{why}，选的时候没确认；{tail}")


def _clone_ssh_port(c: dict | None) -> str | None:
    """从克隆配置提取 22 端口映射的宿主机端口（供 submit_job 在历史截断时交叉验证新作业）。"""
    if not isinstance(c, dict):
        return None
    for role in c.get("cloneTaskRoleVOList") or []:
        if not isinstance(role, dict):
            continue
        for pm in role.get("cloneTaskHostPortDTOList") or []:
            if isinstance(pm, dict) and str(pm.get("containerPort")) == "22" and pm.get("hostPort") not in (None, ""):
                return str(pm["hostPort"])
    return None


def find_old(cli: P.Client, s: dict, human: Callable[[], None]) -> tuple[dict | None, str | None, bool]:
    """续租要换掉的作业，返回 (作业, 对不上的原因, 已被平台停掉)。
    有可靠 known_id 时优先用 _job_evidence 精准核实原作业（避免 >50 条历史假截断），
    原作业终态后再查受控列表排除人工新开的替代活跃作业；无可靠 ID 时走受控分页查询（最多 2 页）。"""
    sid = s.get("id")
    boot_rec = boot().get(sid) if sid else None
    roles_by_id: dict[str, list[dict]] = {}
    known_id, id_bound, _ = _bound_known_id(s, boot_rec)
    if known_id is not None and id_bound:
        ev = _job_evidence(cli, s, boot_rec=boot_rec, roles_by_id=roles_by_id, human=human)
        if ev.state == "active" and ev.identity_ok and ev.row is not None:
            return ev.row, None, False
        if ev.state == "terminal" and ev.identity_ok:
            human()
            inv = P.job_inventory(cli, task_name=s["job"], pool_name=s["pool"], max_pages=2, human=human, pool_fallback=True)
            ev2 = _job_evidence(cli, s, boot_rec=boot_rec, inventory=inv,
                                roles_by_id=roles_by_id, human=human)
            if ev2.state == "active" and ev2.identity_ok and ev2.row is not None:
                return ev2.row, None, False
            if ev2.state == "terminal" and ev2.identity_ok:
                row = ev2.row or {"id": ev2.job_id, "taskName": s["job"], "poolName": s["pool"],
                                  "createTime": (boot_rec or {}).get("created")}
                return row, None, True
            return None, ev2.reason, False
        if ev.source in ("conflict", "roles_unknown"):
            return None, ev.reason, False

    inv = P.job_inventory(cli, task_name=s["job"], pool_name=s["pool"], max_pages=2, human=human, pool_fallback=True)
    js = inv.exact(task_name=s["job"], pool_name=s["pool"])
    active = [j for j in js if _job_active(j)]
    if active:
        j, _, why, _ = _match_job(cli, active, s, human, roles_by_id=roles_by_id)
        if j is not None or inv.history_complete:
            return j, why, False
        raise _TruncatedJobs(s["job"])
    if not inv.history_complete:
        raise _TruncatedJobs(s["job"])
    if not js:
        return None, f"平台上没有 {s['job']}（{s['pool']}）的作业", False
    if any(_row_status_ambiguous(x) for x in js):
        return None, f"{s['job']} 存在未知或状态证据不足的列表行，暂缓判定已停", False
    if len(js) == 1:
        latest = js[0]
    else:
        dated = [(ts, j) for j in js if (ts := parse_time(j.get("createTime"))) is not None]
        if not dated:
            return None, f"同名作业 {s['job']} 的创建时间都无法识别，没法确定最近一次作业", False
        latest = max(dated, key=lambda pair: pair[0])[1]
    if latest.get("id") in (None, ""):
        return None, f"{s['job']} 缺少作业 id，没法克隆", False
    return latest, None, True


def stop_job(r: _Run, cli: P.Client, key: str, j: dict, name: str, wait_s: float, poll: float, *,
             hid: str | None = None, pool: str = "", before_stop: Callable[[], None] | None = None,
             record_stopped: bool = True) -> None:
    """停掉平台上的作业 j、等它停下（优先按原作业 ID 轮询 cli.roles 直至全部角色终态，角色空/404/未知时回退受控列表核实）。
    - 实际调用 cli.stop 前复核主备租约（LS.primary）；
    - cli.stop 遇 P.Refused 立即撤回 stop_sent 与 R.abort 并上抛；遇 P.AuthError 按原有 hid 语义撤回并上抛；
    - cli.stop 遇 P.TransientError/OSError（如多卡容器停机响应超时/连接断开）记 stop_ack=False、保留 stop_sent 并直接转入轮询确认，
      且在未收到停机确认（stop_ack=False）时严禁仅凭空列表判定已停，必须见到明确终态或超时报错（保留 stop_sent=True）；
    默认在 op.json 依次记录 stop_sent、stopped。停旧后立即提交时由提交护栏合写 stopped。"""
    r.human()
    if before_stop is not None:
        before_stop()
    if not LS.primary():
        raise P.PlatformError(f"停止作业中止：{LS.text()}")
    _srv(key, stop_sent=True)
    created = R.begin(hid, j) if hid else None
    stop_ack = True
    try:
        cli.stop(j["id"])
    except P.Refused:
        if hid and created is not None:
            R.abort(hid, created)
        _srv(key, stop_sent=False)
        raise
    except P.AuthError:
        if hid:
            if created is not None:
                R.abort(hid, created)
            _srv(key, stop_sent=False)
        raise
    except (P.TransientError, OSError) as exc:
        stop_ack = False
        note = f"停止请求响应超时/断开（{exc}），已转入平台轮询确认停机"
        r.mark("run", note)
        log(f"平台停机 {key}（{name}）：{note}")
    jid = P.job_id(j)
    pool_name = pool or str(j.get("poolName") or "")
    last_transient: list[str] = []
    pool_fb_noted = False

    def _poll_stopped() -> bool:
        nonlocal pool_fb_noted
        checked_roles = False
        if jid is not None and hasattr(cli, "roles"):
            checked_roles = True
            try:
                roles = cli.roles(jid)
            except P.AuthError:
                raise
            except (P.PlatformError, OSError) as exc:
                if isinstance(exc, (P.TransientError, OSError)):
                    last_transient[:] = [str(exc)]
                roles = None
            if isinstance(roles, list) and roles:
                st, _ = _roles_state(roles)
                if st == "terminal":
                    return True
                if st == "active":
                    return False
        if checked_roles:
            r.human()
        try:
            inv = P.job_inventory(cli, task_name=name, pool_name=pool_name, max_pages=2,
                                  human=r.human, pool_fallback=True)
        except P.AuthError:
            raise
        except (P.TransientError, OSError) as exc:
            last_transient[:] = [str(exc)]
            r.mark("run", f"停机确认查询遇到瞬态网络波动（{exc}），继续轮询确认")
            log(f"平台停机确认 {key}（{name}）瞬态波动：{exc}")
            return False
        if inv.pool_fallback_used and not pool_fb_noted:
            pool_fb_noted = True
            log(f"平台停机确认 {key}（{name}）：按资源池 {pool_name} 过滤为空，已回退按作业名查询")
        row = next((x for x in inv.exact(task_name=name, pool_name=pool_name) if P.job_id(x) == jid), None)
        if row is None:
            row = next((x for x in inv.rows if P.job_id(x) == jid), None)
        if row is not None:
            return _row_confirmed_stopped(row)
        if inv.history_complete:
            # 停机接口本身超时/断开（未获平台确认）时，绝不凭空列表误判已停，继续等明确终态或超时报错
            return stop_ack
        raise _TruncatedJobs(name)

    try:
        _until(_poll_stopped, "停下", wait_s, poll)
    except P.PlatformError as exc:
        if last_transient and "还没停下" in str(exc):
            raise P.PlatformError(f"{exc}（期间停机确认查询遇瞬态异常：{last_transient[0]}）") from None
        raise
    if record_stopped:
        _srv(key, stopped=True)


@contextmanager
def _stopped_handoff(
    r: _Run, key: str, job: dict | None, mark_off: Callable[[], None] | None = None,
) -> Iterator[tuple[tuple[str, ...], Callable[[str | None, float], None] | None]]:
    """本次确实停旧时，把终态并入提交护栏，收到回执再推进步骤。"""
    if job is None:
        yield (), None
        return
    finished = False

    def submitted(_jid: str | None = None, _sent_at: float = 0) -> None:
        nonlocal finished
        if finished:
            return
        finished = True
        try:
            if mark_off is not None:
                mark_off()
        finally:
            r.step(f"{_created(job)} 创建的已停")

    try:
        yield (key,), submitted
    except Exception:
        if not finished:
            # 提交前失租可能尚未写护栏。拒收或响应丢失时也要把错误留在提交步骤。
            if not load_json(F.state_file("op.json"), {}).get("servers", {}).get(key, {}).get("stopped"):
                _srv(key, stopped=True)
            try:
                submitted()
            except Exception as exc:
                log(f"停旧后补记 {key} 失败：{exc!r}")
        raise


def _fail_detail(d: dict, limit: int = 250) -> str:
    """提取作业行或角色的报错说明（截断至 limit 字保留核心报错）。"""
    for k in _FAIL_DETAIL_KEYS:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            s = v.strip()
            return s if len(s) <= limit else s[:limit] + "…"
    return ""


def _fmt_fail_msg(prefix: str, raw_st: str, detail: str, *, fallback_st: str = "异常") -> str:
    st_label = _ROLE_STATUS_NAMES.get(raw_st, raw_st) or fallback_st
    if detail:
        return f"{prefix}（{st_label}）：{detail}"
    return f"{prefix}（{st_label}），请到平台查看作业日志"


def _job_failed(j: dict, roles: list[dict] | None = None) -> str | None:
    """平台上该作业是否已进入明确失败或非运行终态（用于 submit_job 快速识别失败避免空等超时，#562、#567）。
    若列表行仍处于运行/排队/等待/创建等活跃态（_job_active），绝不判失败。
    同时支持列表行本身（failedCount/status/taskStatus）与角色详情 workTaskRoleVOList（status 0/1/6 活跃、3 失败、2/4/5 非运行终态及 remark）。"""
    if _job_active(j):
        return None
    try:
        failed_n = int(j.get("failedCount") or 0)
    except (TypeError, ValueError):
        failed_n = 0
    raw_st = _raw_status(j)
    st_low = raw_st.lower()
    if failed_n >= 1 or st_low in _FAILED_STATUS or st_low in _ROLE_FAIL_CODES:
        return _fmt_fail_msg("平台新作业进入失败终态", raw_st, _fail_detail(j), fallback_st="失败" if failed_n >= 1 else "异常")
    role_rows = [r for r in (roles or ()) if isinstance(r, dict)]
    if not role_rows:
        return None
    # 1) 任一角色明确失败（status=="3" 或命中 _FAILED_STATUS）：立即返回失败原因
    for role in role_rows:
        r_st = _raw_status(role)
        r_low = r_st.lower()
        if r_low in _ROLE_FAIL_CODES or r_low in _FAILED_STATUS:
            return _fmt_fail_msg("平台新作业进入失败终态", r_st, _fail_detail(role), fallback_st="失败")
    # 2) 无明确失败角色时，任一角色仍处于活跃态（0 创建中 / 1 运行中 / 6 等待中 等）则继续等
    if any(_job_active(role) for role in role_rows):
        return None
    # 3) 全部角色均已进入非运行终态（2 成功/已结束、4 暂停、5 停止）：判定为未进入运行态的终态失败
    if all(_raw_status(role).lower() in _ROLE_TERMINAL_CODES for role in role_rows):
        picked = next((role for role in role_rows if _fail_detail(role)), role_rows[0])
        return _fmt_fail_msg("平台新作业未进入运行态", _raw_status(picked), _fail_detail(picked), fallback_st="已终止")
    return None


_MAX_FAIL_ROLE_PROBES = 3


def _fetch_submit_roles(
    r: _Run, cli: P.Client, jid: str | int, roles_cache: dict[str, list[dict]] | None,
    *, on_transient: Callable[[BaseException], None] | None = None,
    on_404: Callable[[BaseException], None] | None = None,
) -> list[dict] | None:
    """提交确认全路径（_poll_by_ret_id / _make_stop_if_new_running / _match_submitted_inventory）唯一角色查询封装（#1150）：
    - AuthError / Refused / 非 404 业务 PlatformError 一律立即上抛；
    - TransientError / OSError 视作瞬态波动返回 None（不写缓存，下轮重试）；
    - HTTP 404（P.is_http_404）缓存空列表 [] 并返回 []，避免重复抛 404 提前中止确认或遮蔽其他有效候选。"""
    cid = str(jid)
    if roles_cache is not None and cid in roles_cache:
        return roles_cache[cid]
    r.human()
    try:
        rr = cli.roles(jid)
    except (P.AuthError, P.Refused):
        raise
    except (P.TransientError, OSError) as exc:
        if on_transient is not None:
            on_transient(exc)
        return None
    except P.PlatformError as exc:
        if P.is_http_404(exc):
            if on_404 is not None:
                on_404(exc)
            if roles_cache is not None:
                roles_cache[cid] = []
            return []
        raise
    roles = rr if isinstance(rr, list) else []
    if roles_cache is not None:
        roles_cache[cid] = roles
    return roles


def _match_submitted_inventory(
    r: _Run, cli: P.Client, inv: P.JobInventory, *,
    name: str, pool: str, before: set[str], before_complete: bool,
    target_port: str | None, in_time_window: Callable[[dict, bool], bool],
    before_fallback_used: bool = False,
    roles_cache: dict[str, list[dict]] | None = None,
    check_failed: bool = True,
    force_strict: bool = False,
) -> dict | None:
    """在已拉取的作业列表 inv 中按精确作业名 + 精确池 + 新 ID + 时间窗 + 端口匹配新提交作业（submit_job 主路径与 ret_id 回退共用）。"""
    range_shifted = bool(inv.pool_fallback_used and not before_fallback_used)
    strict = force_strict or not (before_complete and inv.history_complete) or range_shifted
    if not (before_complete and inv.history_complete) and target_port is None:
        raise _TruncatedJobs(name)
    cands = [x for x in inv.exact(task_name=name, pool_name=pool)
             if P.job_id(x) not in before and in_time_window(x, strict)]
    run_cands = [x for x in cands if _running(x)]
    if run_cands:
        for x in run_cands:
            if x.get("id") in (None, ""):
                raise P.PlatformError(f"运行中的 {name} 缺少作业 id，没法确认新作业")
        # 只要本轮活跃新候选（运行或排队/创建中）里存在满足严格时间窗（具备合法 createTime）的候选，
        # 先排除缺时间运行诱饵，防止真实新作业尚在排队或 roles 暂空/波动时误认领缺时间诱饵（#1150）
        if any(_job_active(x) and in_time_window(x, True) for x in cands):
            run_cands = [x for x in run_cands if in_time_window(x, True)]
        # 只要指定了目标端口且客户端支持 roles，即使是唯一运行候选也必须核实端口映射，绝不误认领同名不同端口作业
        if not strict and len(run_cands) == 1 and (target_port is None or not hasattr(cli, "roles")):
            return run_cands[0]
        matched_runs: list[dict] = []
        for x in run_cands:
            if target_port is not None:
                if not hasattr(cli, "roles"):
                    continue
                roles = _fetch_submit_roles(
                    r, cli, x["id"], roles_cache,
                    on_transient=lambda exc: r.mark("run", f"提交确认查询角色遇瞬态波动（{exc}），继续轮询"),
                )
                if not (isinstance(roles, list) and roles and P.roles_port_ok(roles, target_port)):
                    continue
            matched_runs.append(x)
        if len(matched_runs) > 1:
            raise P.PlatformError(f"提交后出现多个匹配的新作业候选 {name}（{pool}），无法唯一确认新作业")
        if len(matched_runs) == 1:
            return matched_runs[0]
    if not check_failed:
        return None
    role_probes = 0
    for x in cands:
        if _job_active(x):
            continue
        jid = x.get("id")
        if not range_shifted:
            why = _job_failed(x)
            if why:
                raise P.PlatformError(why)
        if jid and hasattr(cli, "roles") and role_probes < _MAX_FAIL_ROLE_PROBES:
            cid = str(jid)
            if roles_cache is None or cid not in roles_cache:
                role_probes += 1
            roles = _fetch_submit_roles(r, cli, jid, roles_cache)
            if roles is None:
                continue
            if strict and target_port and P.roles_ssh_ports(roles) and not P.roles_port_ok(roles, target_port):
                continue
            if range_shifted and target_port and not P.roles_port_ok(roles, target_port):
                continue
            why = _job_failed(x, roles)
            if why:
                raise P.PlatformError(why)
        elif range_shifted:
            why = _job_failed(x)
            if why:
                raise P.PlatformError(why)
    return None


def _is_unique_attempt_job(job_name: Any, attempt_id: Any) -> bool:
    """判断作业名是否携带本轮唯一尝试 ID 后缀（submit_job 与 run_grab_reconcile 唯一共用，#1503）。"""
    return bool(attempt_id and job_name and str(job_name).endswith("-" + str(attempt_id)))


def _submit_time_check(
    row: dict,
    *,
    cli: Any,
    submit_t: float | None,
    strict: bool,
    max_before_ts: float | None = None,
    fallback_offset_s: float | None = None,
    unique_name: bool = False,
) -> tuple[bool, bool]:
    """校验候选作业行是否满足提交时间窗（submit_job 与 run_grab_reconcile 唯一共用，#1503）。
    返回 (是否通过时间窗, 是否命中唯一尝试名时钟偏差放行)：
    - 存在基线最大创建时间 max_before_ts 且候选具备合法 createTime 时，早于 max_before_ts - 60 一律拒绝；
    - 严格模式（strict=True）要求合法 createTime，并将 submit_t 经 platform.adjusted_submit_time
      换算到平台时钟坐标系后比对 eff_submit_t - SUBMIT_CLOCK_SKEW_S：
      非唯一同名作业早于该下界直接拒绝；本轮唯一尝试名（unique_name=True）放行并标记 skew_bypass=True，
      由调用方在核验新 ID、精确名/池与端口后认领并记录时钟偏差。"""
    cts = parse_time(row.get("createTime"))
    if max_before_ts is not None and cts is not None and cts < max_before_ts - 60:
        return False, False
    if strict:
        if cts is None:
            return False, False
        if submit_t is not None:
            eff_submit_t = P.adjusted_submit_time(cli, submit_t, fallback_offset_s=fallback_offset_s)
            if cts < eff_submit_t - SUBMIT_CLOCK_SKEW_S:
                return (True, True) if unique_name else (False, False)
    return True, False


def _is_capacity_refusal(msg: str) -> bool:
    """只在平台明确拒收本次提交后识别库存竞争/释放同步延迟，权限与配额错误绝不误判（submit_job 与 run_grab 唯一共用）。"""
    msg = msg.casefold()
    if any(word in msg for word in ("权限", "配额", "余额", "quota", "permission", "privilege", "balance")):
        return False
    return any(word in msg for word in (
        "超出可用数量", "可用数量不足", "资源不足", "库存不足", "无可用", "已满", "capacity", "insufficient",
    ))


def _snapshot_before_submit(r: _Run, cli: P.Client, name: str, pool: str, *, max_pages: int = 2) -> P.JobInventory:
    """提交新作业前的平台列表基线采样（submit_job、run_renew 与 run_swap 唯一共用，#1507）。
    可在 stop_job 停旧前提前采集，将完整 JobInventory（含 rows、history_complete 与 pool_fallback_used）
    原样传入 submit_job(before_inv=...)，消除停旧到交新之间的平台翻页空档且完整保留防误认领语义。"""
    return P.job_inventory(cli, task_name=name, pool_name=pool, max_pages=max_pages,
                           human=r.human, pool_fallback=True)


def _prepare_submit_baseline(
    before_inv: P.JobInventory, *, name: str, pool: str,
    old_jid: str | int | None, target_port: str | None,
) -> tuple[set[str], float | None]:
    """从提交前基线提取已有作业 ID 集合（含 old_jid）与精确名池最新创建时间下界。"""
    before = {jid for x in before_inv.rows if (jid := P.job_id(x)) is not None}
    if old_jid not in (None, ""):
        before.add(str(old_jid))
    before_times = [ts for x in before_inv.exact(task_name=name, pool_name=pool)
                    if (ts := parse_time(x.get("createTime"))) is not None]
    max_before_ts = max(before_times) if before_times else None
    if not before_inv.history_complete and not before_inv.rows and target_port is None:
        raise _TruncatedJobs(name)
    return before, max_before_ts


def _send_submit_request(
    r: _Run, cli: P.Client, key: str, c: dict, name: str, *,
    on_before_submit: Callable[[], None] | None = None,
    on_refused: Callable[[], None] | None = None,
    stopped_ids: Iterable[str] = (),
    capacity_probe: _CapacityProbe | None = None,
    retry_capacity_s: float = 0.0,
    retry_interval_s: float = FAST_CAPACITY_RETRY_INTERVAL_S,
    now_fn: Callable[[], float] = board_now,
    monotonic: Callable[[], float] = time.monotonic, sleep: Callable[[float], object] = time.sleep,
) -> tuple[Any, float]:
    """复核主备租约、落盘提交护栏并发送 cli.submit(c)（#1507）。
    - 仅在启用极速衔接（retry_capacity_s > 0）且遇明确容量拒绝（P.Refused + _is_capacity_refusal）时，
      于短窗内按短间隔乐观重试，每次重试前复核 LS.primary()；
    - 严禁对 TransientError / AuthError / 超时或非容量 Refused 重试；
    - 仅在最终确认未提交（Refused 或重试前失租中止）时撤回 submit_sent 并触发 on_refused。"""
    if not LS.primary():
        raise P.PlatformError(i18n.notice("submit_lost_lease"))
    submit_t = now_fn()
    if on_before_submit is not None:
        on_before_submit()
    # 旧机终态和新作业防重提标记在同一次写入中持久化。
    _srv(key, stopped_ids=stopped_ids, submit_sent=True)

    def _revert_guard() -> None:
        _srv(key, submit_sent=False)
        if on_refused is not None:
            on_refused()

    retry_win = max(0.0, float(retry_capacity_s))
    interval = max(0.0, float(retry_interval_s))
    step_for_cap = interval if interval > 0 else FAST_CAPACITY_RETRY_INTERVAL_S
    max_retries = max(1, int(math.ceil(retry_win / step_for_cap))) if retry_win > 0 else 0
    deadline = monotonic() + retry_win if retry_win > 0 else 0.0
    retries = 0
    first_refusal = 0.0

    while True:
        # 回调可能跨过多次平台查询和落盘。每次发单前都要重新确认主租约。
        if not LS.primary():
            _revert_guard()
            raise TransientBusyError(i18n.notice("submit_lost_lease"))
        try:
            submit_resp = cli.submit(c)
            return submit_resp, submit_t
        except P.Refused as exc:
            if retries >= max_retries or not _is_capacity_refusal(str(exc)):
                _revert_guard()
                raise
            now = monotonic()
            if retries == 0:
                first_refusal = now
            action = None
            remaining = deadline - now
            if capacity_probe is not None and remaining > 0:
                action = capacity_probe(now - first_refusal, remaining)
                remaining = deadline - monotonic()  # 查余量也计入重试窗口
            if action == "abort" or remaining <= 0:
                _revert_guard()
                raise
            retries += 1
            if retries == 1:
                note = f"停机刚完成，平台资源池计数尚未释放同步，短窗快速重试提交（{exc}）"
                r.mark("run", note)
                log(f"极速提交 {key}（{name}）：{note}")
            if interval > 0 and action != "retry":
                sleep(min(interval, remaining))
            if capacity_probe is not None and monotonic() >= deadline:
                _revert_guard()
                raise
            submit_t = now_fn()


def submit_job(r: _Run, cli: P.Client, key: str, c: dict, name: str, pool: str, wait_s: float, poll: float, *,
               old_jid: str | int | None = None, port: str | int | None = None,
               local_before: list[str] | None = None,
               before_inv: P.JobInventory | None = None,
               unique_name: bool = False,
               retry_capacity_s: float = 0.0,
               retry_interval_s: float = FAST_CAPACITY_RETRY_INTERVAL_S,
               stopped_ids: Iterable[str] = (),
               capacity_probe: _CapacityProbe | None = None,
               on_before_submit: Callable[[], None] | None = None,
               on_submitted: Callable[[str | None, float], None] | None = None,
               on_refused: Callable[[], None] | None = None) -> dict:
    """提交克隆配置 c、等新作业运行：
    - 续租/换人/换节点停旧前经 _snapshot_before_submit 预采并传入 before_inv，消除停旧后翻页空档；
      抢卡传入本地已知 ID，按不完整基线严格核实时间和端口；其他操作现采平台列表；
    - 实际提交经 _send_submit_request 复核主备租约、落盘防重提护栏，极速衔接模式（retry_capacity_s > 0）
      仅对明确容量拒绝 P.Refused 在短窗内乐观重试；
    - 优先绑定 cli.submit(c) 返回的可验证新作业 ID（返回后立刻经 on_submitted 落盘防崩溃重提），
      若按 ret_id 未命中角色与列表（或角色缺端口映射无法证实身份），同轮自动回退至列表精确匹配，绝不锁死；
    - 新候选非运行且非活跃时按需查 cli.roles 经 _job_failed 快速识别失败终态。"""
    target_port = str(port) if port not in (None, "") else _clone_ssh_port(c)
    if before_inv is None:
        if local_before is None:
            before_inv = _snapshot_before_submit(r, cli, name, pool, max_pages=2)
        else:
            before_inv = _local_baseline(local_before)
    before, max_before_ts = _prepare_submit_baseline(
        before_inv, name=name, pool=pool, old_jid=old_jid, target_port=target_port,
    )
    submit_resp, submit_t = _send_submit_request(
        r, cli, key, c, name,
        on_before_submit=on_before_submit, on_refused=on_refused,
        stopped_ids=stopped_ids, capacity_probe=capacity_probe,
        retry_capacity_s=retry_capacity_s, retry_interval_s=retry_interval_s,
    )
    ret_id = P.submitted_job_id(submit_resp)
    if ret_id in before:
        ret_id = None
    if on_submitted is not None:
        on_submitted(ret_id, submit_t)

    return _wait_submitted(r, cli, key, name, pool, wait_s, poll, target_port=target_port,
                           before_inv=before_inv, before=before, max_before_ts=max_before_ts,
                           local=local_before is not None, unique_name=unique_name, ret_id=ret_id, submit_t=submit_t)


def _local_baseline(ids: Iterable[str]) -> P.JobInventory:
    return P.JobInventory([{"id": jid} for jid in ids], history_complete=False, pages_read=0)


def _known_jobs() -> set[str]:
    known = {str(x["job_id"]) for x in boot().values() if x.get("job_id")}
    known.update(jid for row in platform_state().get("running") or [] if (jid := P.job_id(row)))
    return known


def _wait_submitted(r: _Run, cli: P.Client, key: str, name: str, pool: str, wait_s: float, poll: float, *,
                    target_port: str | None, before_inv: P.JobInventory, before: set[str], max_before_ts: float | None,
                    local: bool, unique_name: bool, ret_id: str | None, submit_t: float) -> dict:
    """仅确认已发出的作业。所有提交路径共用端口、身份与时钟偏移校验。"""
    fallback_created = fmt_time(submit_t, year=True, sec=True)
    need_port_check = bool(target_port is not None and hasattr(cli, "roles"))
    skip_pool_filter = False
    pool_fb_noted = False
    ret_fb_noted = False
    last_transient: list[str] = []

    def _note_pool_fallback(inv: P.JobInventory) -> None:
        nonlocal skip_pool_filter, pool_fb_noted
        if inv.pool_fallback_used and inv.history_complete and inv.exact(task_name=name, pool_name=pool):
            skip_pool_filter = True
            if not pool_fb_noted:
                pool_fb_noted = True
                note = "平台按资源池过滤列表为空，已回退按作业名查询并精确匹配"
                r.mark("run", note)
                log(f"提交确认 {key}（{name}）：{note}")

    def _query_inv(*, max_pages: int = 2, stop_if: Callable[[list[dict]], bool] | None = None) -> P.JobInventory:
        nonlocal skip_pool_filter
        if skip_pool_filter:
            fb = P.job_inventory(cli, task_name=name, pool_name="", max_pages=max_pages, human=r.human, stop_if=stop_if)
            # 若回退查询发生截断（跨池历史占满页），下轮恢复尝试带 poolName 查询
            if not fb.history_complete:
                skip_pool_filter = False
            return P.JobInventory(
                rows=fb.rows, history_complete=fb.history_complete, pages_read=fb.pages_read,
                total=fb.total, reason=fb.reason, task_name=name, pool_name=pool, pool_fallback_used=True,
            )
        inv = P.job_inventory(cli, task_name=name, pool_name=pool, max_pages=max_pages,
                              human=r.human, stop_if=stop_if, pool_fallback=True)
        _note_pool_fallback(inv)
        return inv

    def _poll_query_inv(*, max_pages: int = 2, stop_if: Callable[[list[dict]], bool] | None = None) -> P.JobInventory | None:
        try:
            return _query_inv(max_pages=max_pages, stop_if=stop_if)
        except P.AuthError:
            raise
        except (P.TransientError, OSError) as exc:
            last_transient[:] = [str(exc)]
            r.mark("run", f"提交确认查询遇到瞬态网络波动（{exc}），继续轮询")
            log(f"提交确认 {key}（{name}）瞬态波动：{exc}")
            return None

    _note_pool_fallback(before_inv)
    allow_unique_skew = bool(unique_name and target_port is not None)
    matched_via_list = False

    def _time_check(row: dict, strict_mode: bool) -> tuple[bool, bool]:
        return _submit_time_check(
            row, cli=cli, submit_t=submit_t, strict=strict_mode,
            max_before_ts=max_before_ts, unique_name=allow_unique_skew,
        )

    def _in_time_window(row: dict, strict_mode: bool) -> bool:
        return _time_check(row, strict_mode)[0]

    def _ensure_created(row: dict) -> dict:
        return row if row.get("createTime") else {**row, "createTime": fallback_created}

    def _make_stop_if_new_running(roles_cache: dict[str, list[dict]]) -> Callable[[list[dict]], bool]:
        def _stop_if_new_running(rows: list[dict]) -> bool:
            for x in rows:
                cid = P.job_id(x)
                if cid in before or _slot_job_key(x) != (name, pool):
                    continue
                # 早停会使 inv.history_complete=False 并触发最终 strict 时间窗校验，故早停门槛必须同样采用 strict=True（#1150）
                if not (_running(x) and _in_time_window(x, True)):
                    continue
                if not need_port_check:
                    return True
                if cid is None:
                    continue
                roles = _fetch_submit_roles(r, cli, x["id"], roles_cache)
                if roles and target_port is not None and P.roles_port_ok(roles, target_port):
                    return True
            return False
        return _stop_if_new_running

    def _poll_by_ret_id() -> dict | None:
        nonlocal ret_fb_noted, matched_via_list
        assert ret_id is not None
        roles_cache: dict[str, list[dict]] = {}
        role_rows: list[dict] = []
        if hasattr(cli, "roles"):
            rr = _fetch_submit_roles(
                r, cli, ret_id, roles_cache,
                on_transient=lambda exc: log(f"提交确认 {key}（{name}）：按返回 ID 查询角色遇瞬态波动（{exc}），转列表精确匹配"),
                on_404=lambda exc: log(f"提交确认 {key}（{name}）：按返回 ID 查询角色未果（{exc}），转列表精确匹配"),
            )
            role_rows = rr if isinstance(rr, list) else []
        if role_rows:
            role_ports = P.roles_ssh_ports(role_rows)
            if target_port and role_ports and not P.roles_port_ok(role_rows, target_port):
                raise P.PlatformError(f"新作业 {ret_id} 的端口映射与 22→{target_port} 不一致")
        port_confirmed = (not need_port_check) or (bool(role_rows) and target_port is not None and P.roles_port_ok(role_rows, target_port))
        if role_rows:
            if _roles_running(role_rows):
                # 抢卡本地基线不完整，继续走下方精确名池匹配，不能仅凭角色合成新作业。
                if port_confirmed and not local:
                    r.human()
                    inv = _poll_query_inv(max_pages=1)
                    if inv is not None:
                        row = next((x for x in inv.exact(task_name=name, pool_name=pool) if P.job_id(x) == ret_id), None)
                        if row is not None:
                            return _ensure_created(row)
                    return _synthetic_row_from_roles({"job": name, "pool": pool}, ret_id, role_rows, None,
                                                     default_created=fallback_created)
                # 角色缺端口映射时绝不跳过端口确认直接认领，继续走列表核验等待端口就绪或命中已确认候选
            else:
                why = _job_failed({"id": ret_id}, role_rows)
                if why and port_confirmed:
                    raise P.PlatformError(why)
                if any(_job_active(role) for role in role_rows if isinstance(role, dict)) and port_confirmed:
                    return None
        if hasattr(cli, "roles"):
            r.human()
        # 有 ret_id 时仅在命中 ret_id 且无需等待其他端口候选时才早停；若尚未通过端口确认则不早停以免遗漏第 2 页真候选
        ret_stop_if = (
            (lambda rows: any(P.job_id(x) == ret_id and _slot_job_key(x) == (name, pool) for x in rows))
            if port_confirmed else None
        )
        inv = _poll_query_inv(max_pages=2, stop_if=ret_stop_if)
        if inv is None:
            return None
        row = next((x for x in inv.exact(task_name=name, pool_name=pool) if P.job_id(x) == ret_id), None)
        if row is not None:
            if _running(row):
                if port_confirmed:
                    return _ensure_created(row)
                # 列表已命中真实 ret_id 且处于运行态，只是 roles 暂未就绪/缺端口映射：绝不抢领同池其他作业，等待下一轮核实 ret_id 端口（#1150）
                return None
            if not _job_active(row) and port_confirmed:
                why = _job_failed(row, role_rows)
                if why:
                    raise P.PlatformError(why)
            return None
        if not ret_fb_noted:
            ret_fb_noted = True
            note = "返回作业 ID 未命中列表，已回退按作业名与资源池精确匹配"
            r.mark("run", note)
            log(f"提交确认 {key}（{name}）：{note}")
        # ret_id 回退列表匹配强制走严格时间窗（force_strict=True），绝不误认领基线外的前一天历史作业（#1150）
        hit = _match_submitted_inventory(
            r, cli, inv, name=name, pool=pool, before=before,
            before_complete=before_inv.history_complete, target_port=target_port,
            in_time_window=_in_time_window, before_fallback_used=before_inv.pool_fallback_used,
            roles_cache=roles_cache, force_strict=True,
        )
        if hit is not None:
            matched_via_list = True
        return hit

    def _poll_new() -> dict | None:
        nonlocal matched_via_list
        LS.need(i18n.notice("recover_session"))
        if ret_id is not None:
            return _poll_by_ret_id()
        roles_cache: dict[str, list[dict]] = {}
        if local:
            r.human()
        # 需核验端口时仅在角色端口确认为 target_port 才早停，既保拟人分页省请求，又杜绝第 1 页错端口诱饵遮蔽第 2 页真候选
        inv = _poll_query_inv(max_pages=2, stop_if=_make_stop_if_new_running(roles_cache))
        if inv is None:
            return None
        hit = _match_submitted_inventory(
            r, cli, inv, name=name, pool=pool, before=before,
            before_complete=before_inv.history_complete, target_port=target_port,
            in_time_window=_in_time_window, before_fallback_used=before_inv.pool_fallback_used,
            roles_cache=roles_cache,
        )
        if hit is not None:
            matched_via_list = True
        return hit

    try:
        new = _until(_poll_new, "运行", wait_s, poll)
    except P.PlatformError as exc:
        if last_transient and "还没运行" in str(exc):
            raise P.PlatformError(f"{exc}（期间提交确认查询遇瞬态异常：{last_transient[0]}）") from None
        raise
    if matched_via_list and allow_unique_skew and _time_check(new, True)[1]:
        cts = parse_time(new.get("createTime"))
        eff_t = P.adjusted_submit_time(cli, submit_t)
        skew_s = round((cts - eff_t) if cts is not None else 0.0)
        note = f"检测到平台时钟偏差（{skew_s:+d}s），已凭唯一尝试名与端口核验认领新作业 {new.get('id')}"
        r.mark("run", note)
        log(f"提交确认 {key}（{name}）：{note}")
    _srv(key, up=True, job=new.get("id"))
    return new


def _note(kind: str, old: dict | None, name: str | None, x: dict) -> str:
    """出错时这一台此刻的状态（给页面与通知），按 op.json 里记的进度标记 x 写。kind：renew / off / swap / open；
    old：停掉的那台（续租里就是它自己；开新的没有）；name：新作业的使用人（自用主机按主机名称叫）。"""
    again = i18n.notice("op_renew" if kind == "renew" else "op_merge" if kind == "merge" else "op_open")
    if x.get("up"):
        if kind in ("renew", "recover") and old and C.is_scm_slot(old):
            what, fix = "worker", i18n.notice("op_fix_worker")
        elif kind in ("renew", "recover") and old and F.borrowed(old):
            what, fix = "worker", i18n.notice("op_fix_borrow")
        else:
            what, fix = i18n.notice("op_ka"), i18n.notice("op_fix_ka")
        return i18n.notice("op_up", name=name, what=what, fix=fix, again=again,
                           warning=i18n.notice("op_warn" if kind == "renew" else "op_duplicate"))
    if x.get("submit_sent"):
        return i18n.notice("op_sent", name=name, again=again)
    if x.get("stopped"):
        if kind == "renew":
            return i18n.notice("op_stopped", name=name)
        if kind == "merge":
            return "旧作业已停、合并新作业未提交成：已停旧机已安全归还或摘除登记，可在池里点「+ 开新的」补开。"
        # 已发停止请求或已停的操作必有旧服务器。
        if cast(dict, old).get("mine"):
            key = "op_stopped_mine_more" if kind in ("swap", "move") else "op_stopped_mine"
            return i18n.notice(key, id=cast(dict, old)["id"], name=name)
        key = "op_stopped_fleet_more" if kind in ("swap", "move") else "op_stopped_fleet"
        return i18n.notice(key, holder=cast(dict, old)["holder"])
    if x.get("stop_sent"):
        return i18n.notice("op_stopping", name=cast(dict, old)["label" if cast(dict, old).get("mine") else "holder"])
    return i18n.notice("op_none")


@overload
def _pool_running_gpus(jobs: list[dict] | P.JobInventory, cfg: dict, priv: bool, *, unlisted_gpus: dict | None = None,
                       verified_jobs: Mapping[str, str] | None = None, return_unknown: Literal[True], include_local_online: bool = False) -> _UnknownCounts: ...


@overload
def _pool_running_gpus(jobs: list[dict] | P.JobInventory, cfg: dict, priv: bool, *, unlisted_gpus: dict | None = None,
                       verified_jobs: Mapping[str, str] | None = None, return_unknown: Literal[False] = False, include_local_online: bool = False) -> _Counts: ...


def _slot_local_online(s: dict, ctx: dict) -> bool:
    """判断已登记槽位在本地最近采集态是否确认在线（历史未全读时用于防遗漏补计）。"""
    sid = s["id"]
    if sid in ctx["plat_stopped"]:
        return False
    hid = ctx["host_id_by_sid"].get(sid) or sid
    host = ctx["hosts"].get(hid)
    if C.is_fleet_worker_managed(s):
        if not isinstance(host, dict):
            return False
        hl = host.get("health") if isinstance(host.get("health"), dict) else {}
        return F.worker_fresh(host) and hl.get("state") == "ok"
    st = ctx["sts"].get(sid)
    if not isinstance(st, dict):
        return False
    return int(st.get("fails") or 0) == 0 and not st.get("down") and bool(st.get("sample") or st.get("last"))


def _pool_running_gpus(jobs: list[dict] | P.JobInventory, cfg: dict, priv: bool, *,
                       unlisted_gpus: dict | None = None,
                       verified_jobs: Mapping[str, str] | None = None, return_unknown: bool = False,
                       include_local_online: bool = False) -> _Counts | _UnknownCounts:
    """平台活跃作业（运行 + 创建/排队）按专用/公用池汇总占用 GPU 总卡数（_quota 与 _enforce_pool_quota 共用唯一实现，#903/#1096）。
    - 本地及 unlisted_gpus 均无确切卡数的作业按至少 1 卡计入下界，并在 return_unknown=True 时额外返回这些未知作业列表；
    - 存在不同 job_id 时禁止按同名同池误套旧作业卡数；
    - include_local_online=True（列表未完整读取）时补充结合本地确认在线且未出现在本次列表里的登记机防遗漏。"""
    rows = jobs.rows if isinstance(jobs, P.JobInventory) else jobs
    ctx = _quota_context(cfg)
    extra_g = unlisted_gpus or {}
    total = 0
    by_jid: dict[str, int] = {}
    unknown: list[dict] = []
    uniq = P.unique_jobs(rows)
    seen_all_ids = {jid for j in uniq if (jid := P.job_id(j)) is not None}
    counted_sids: set[str] = set()
    for j in uniq:
        if not _job_active(j) or FB.is_private(cfg, j.get("poolName") or "") != priv:
            continue
        jid = P.job_id(j) or ""
        sid, boot_rec = ctx["by_jid"].get(jid, (None, None))
        if sid is None:
            cand_sid = ctx["by_name_pool"].get((str(j.get("taskName") or ""), str(j.get("poolName") or "")))
            if cand_sid:
                cand_boot = ctx["boots"].get(cand_sid)
                cand_jid = P.job_id({"id": cand_boot.get("job_id")}) if isinstance(cand_boot, dict) else None
                if not (jid and cand_jid and jid != cand_jid):
                    sid, boot_rec = cand_sid, cand_boot
        if sid:
            counted_sids.add(sid)
        state_rec = ctx["sts"].get(sid) if sid else None
        host = ctx["hosts"].get(ctx["host_id_by_sid"].get(sid, sid)) if sid else None
        live_u = extra_g.get(j.get("id")) if j.get("id") in extra_g else extra_g.get(jid)
        detail = {"gpu": live_u} if live_u is not None else None
        g_known = _job_gpus(j, detail=detail, boot_rec=boot_rec, state_rec=state_rec,
                            host=host, cached_gpu=ctx["plat_gpu"].get(jid), default=None)
        if g_known is None:
            unknown.append(j)
            g = 1
        else:
            g = g_known
        total += g
        if jid:
            by_jid[jid] = g
    if include_local_online:
        for s in ctx["slots"]:
            sid = s["id"]
            if sid in counted_sids or FB.is_private(cfg, s.get("pool") or "") != priv:
                continue
            brec = ctx["boots"].get(sid)
            bjid = P.job_id({"id": brec.get("job_id")}) if isinstance(brec, dict) else None
            if verified_jobs and verified_jobs.get(sid) in by_jid:
                # 已核实的当前作业确实计入后，不再补算同一台的旧登记。
                continue
            if bjid and bjid in seen_all_ids:
                # 该已知作业已在本次列表里出现（且非活跃），不按本地缓存重算
                continue
            if not _slot_local_online(s, ctx):
                continue
            state_rec = ctx["sts"].get(sid)
            host = ctx["hosts"].get(ctx["host_id_by_sid"].get(sid, sid))
            live_u = extra_g.get(bjid) if bjid else None
            detail = {"gpu": live_u} if live_u is not None else None
            g_known = _job_gpus(None, detail=detail, boot_rec=brec, state_rec=state_rec, host=host,
                                cached_gpu=ctx["plat_gpu"].get(bjid) if bjid else None, default=None)
            if g_known is None:
                unknown.append({"id": bjid, "taskName": s.get("job") or sid, "poolName": s.get("pool")})
                g = 1
            else:
                g = g_known
            total += g
            if bjid:
                by_jid[bjid] = g
    return (total, by_jid, unknown) if return_unknown else (total, by_jid)


def _resolve_unknown_job_gpus(cli: P.Client, unknown: list[dict], *,
                              human: Callable[[], None] = lambda: None, skip_ids: set[str] | None = None) -> tuple[dict[str, int], list[dict]]:
    """按需向平台实查缺少本地卡数缓存的活跃作业真实 GPU 总卡数（唯一实现，#903）：
    - 仅查传入的未知作业（跳过已查过的 skip_ids），严守不连刷平台红线；
    - 遇 AuthError 立即上抛，遇网络/平台错误或未返回合法正整数 gpuTotal 时记入 unresolved，绝不重试。"""
    resolved: dict[str, int] = {}
    unresolved: list[dict] = []
    skipped = skip_ids or set()
    for j in unknown:
        jid = P.job_id(j)
        if not jid or jid in skipped:
            unresolved.append(j)
            continue
        human()
        try:
            g = _roles_gpu_total(cli.roles(j["id"]))
        except P.AuthError:
            raise
        except Exception:  # noqa: BLE001 — 单次只读查询失败即保守阻断，绝不重试
            g = None
        if g is None:
            unresolved.append(j)
        else:
            resolved[jid] = g
    return resolved, unresolved


def _pool_limit(cfg: dict, pool: str, jobs: list[dict] | P.JobInventory | None = None,
                suffix: str = "；什么都没动") -> tuple[bool, int | None]:
    """读取目标池所属类别（专用/公用）及配置的 GPU 卡数上限（仅读配置，不再因历史分页截断直接抛错）。"""
    del jobs, suffix
    priv = FB.is_private(cfg, pool)
    lim = cfg.get("private_max") if priv else cfg.get("public_max")
    return priv, lim


def _jobs_history_complete(jobs: list[dict] | P.JobInventory) -> bool:
    if isinstance(jobs, P.JobInventory):
        return jobs.history_complete
    return not P.jobs_truncated(jobs)


def _enforce_pool_quota(cli: P.Client, cfg: dict, pool: str, add_gpus: int, *,
                        jobs: list[dict] | P.JobInventory, old_jid: str | int | None = None, old_fallback_gpus: int = 0,
                        replacement: dict[str, Any] | None = None,
                        reserved_gpus: int | None = None,
                        exclude_grab_task: str | None = None,
                        unlisted_gpus: dict | None = None, probed_ids: set[str] | None = None,
                        human: Callable[[], None] = lambda: None, action_name: str | None = None,
                        suffix: str = "；什么都没动",
                        note_out: list[str] | None = None) -> tuple[int, int | None, bool]:
    """即将新增平台占用前的统一 GPU 卡数配额门禁（选项 A，run_renew 停机重开、run_recover、_new_job、run_grab 共用唯一实现，#903/#1096/#1098）：
    1) 未配置上限直接放行（仍阻断同类别未善后的双机并存 cleanup_failed）；
    2) 汇总目标池类全部已见活跃作业（运行 + 创建/排队，按 job_id 去重）并结合本地确认在线记录防遗漏，叠加 grab 在途预留 reserved_gpus；
    3) 跨池迁移传 replacement={sid, old_jid, old_pool, old_gpus} 时，严格要求 old_pool 与 pool 同配额类别、old_jid 已明确计入当前 by_jid 且未被其他任务认领才扣除旧卡，绝不跨类或用兜底扣旧；
    4) 已见活跃作业存在未知卡数时按需调 cli.roles 实查补全，仍无法核实时阻断；
    5) 所有已见活跃作业卡数完整且核算后 <= lim 时允许放行（历史未全读时温和注明，解除 >50 历史死锁）。"""
    pending_cln = FG.has_pending_cleanup(cfg, pool)
    if pending_cln is not None and pending_cln.get("id") != exclude_grab_task:
        raise P.PlatformError(f"同类资源池存在双机待善后任务 {pending_cln['id']}，请先完成善后再提交新作业{suffix}")
    priv, lim = _pool_limit(cfg, pool)
    history_complete = _jobs_history_complete(jobs)
    verified = {}
    if replacement and replacement.get("sid") and (jid := P.job_id({"id": replacement.get("old_jid")})):
        verified[replacement["sid"]] = jid
    n, by_jid, unknown = _pool_running_gpus(jobs, cfg, priv, unlisted_gpus=unlisted_gpus, verified_jobs=verified,
                                            return_unknown=True, include_local_online=not history_complete)
    if lim is None:
        return n, lim, priv
    if reserved_gpus is None:
        res_priv, res_pub = FG.reserved_gpus_by_class(cfg, exclude_task_id=exclude_grab_task, active_job_ids=by_jid.keys())
        eff_reserved = res_priv if priv else res_pub
    else:
        eff_reserved = max(0, int(reserved_gpus))

    claimed_old = FG.claimed_source_job_ids(exclude_task_id=exclude_grab_task) if replacement is not None else set()

    def _calc_deduct(cur_by_jid: dict[str, int]) -> tuple[int, str | None]:
        if replacement is not None:
            r_jid = P.job_id({"id": replacement.get("old_jid")})
            r_pool = str(replacement.get("old_pool") or "")
            if not r_jid or not r_pool:
                return 0, None
            if FB.is_private(cfg, r_pool) != priv:
                return 0, None
            if r_jid in claimed_old or r_jid not in cur_by_jid:
                return 0, None
            r_cap = int(replacement.get("old_gpus") or cur_by_jid[r_jid])
            return min(cur_by_jid[r_jid], max(0, r_cap)), r_jid
        ok_key = str(old_jid) if old_jid is not None and str(old_jid) else None
        return ((cur_by_jid.get(ok_key) if ok_key else 0) or old_fallback_gpus), ok_key

    old_gpus, old_key = _calc_deduct(by_jid)

    def _raise_over(cur_n: int, cur_after: int) -> None:
        kind_s = "专用" if priv else "公用"
        res_tail = f"（含在途预留 {eff_reserved} 卡）" if eff_reserved else ""
        if action_name is not None:
            lim_s = "上限" if priv else "全组上限"
            raise P.PlatformError(f"{kind_s}池已占 {cur_n} 卡{res_tail}（{lim_s} {lim} 卡），再开 {action_name}（{add_gpus} 卡）会超{suffix}")
        raise P.PlatformError(f"{kind_s}池运行中 {cur_n} 卡{res_tail}（上限 {lim} 卡），再开 {add_gpus} 卡会超（开完 {cur_after} 卡）{suffix}")

    after = max(0, n - old_gpus) + eff_reserved + add_gpus
    if after > lim:
        _raise_over(n, after)
    todo = [j for j in unknown if not (old_key and P.job_id(j) == old_key)]
    if not todo:
        if not history_complete and note_out is not None:
            note_out.append("历史未全读，按已核实活跃作业核算")
        return n, lim, priv
    resolved, unresolved = _resolve_unknown_job_gpus(cli, todo, human=human, skip_ids=probed_ids)
    merged = {**(unlisted_gpus or {}), **resolved}
    n2, by_jid2 = _pool_running_gpus(jobs, cfg, priv, unlisted_gpus=merged, verified_jobs=verified,
                                      include_local_online=not history_complete)
    old_gpus2, _ = _calc_deduct(by_jid2)
    after2 = max(0, n2 - old_gpus2) + eff_reserved + add_gpus
    if after2 > lim:
        _raise_over(n2, after2)
    if unresolved:
        names = "、".join(str(j.get("taskName") or j.get("id") or "?") for j in unresolved[:3])
        if len(unresolved) > 3:
            names += f" 等 {len(unresolved)} 个作业"
        kind_s = "专用" if priv else "公用"
        lim_s = "上限" if priv else "全组上限"
        raise P.PlatformError(
            f"{kind_s}池有 {len(unresolved)} 个活跃作业无法确认 GPU 卡数（{names}），"
            f"为避免超过{lim_s} {lim} 卡已中止操作；请先「与平台核对」或在平台确认后再试{suffix}"
        )
    if not history_complete and note_out is not None:
        note_out.append("历史未全读，按已核实活跃作业核算")
    return n2, lim, priv


def keepalive(s: dict, cfg: dict, ssh_fn: F.SSH, poll: float, wait_s: float) -> str:
    """等这一台 ssh 连得上，开保活（fleet.ka_start：已在跑不重开，GPU 上还有别的进程不开，开了以后盯一阵、有实验上来就让出）。
    每次尝试只连一次：连不上隔 poll 秒再试；连上了但保活没开成就报错，不重试。"""
    if not F.ka_cmd(s, cfg):
        _until(lambda: ssh_fn(s, "true", timeout=60)[0] != 255, "连上", wait_s, poll)
        return i18n.notice("ka_missing")
    res, note = _until(lambda: (r := F.ka_start(s, cfg, "看板", ssh_fn))[0] != "ssh" and r, "连上", wait_s, poll)
    if res == "busy":
        raise P.PlatformError(f"ssh 连上了，GPU 上还有 {note} 个进程，没开保活，免得和它抢 GPU")
    if res != "ok":
        raise P.PlatformError(f"ssh 连上了，{note or '保活没起来'}")
    return i18n.notice("ka_running" if note.startswith("already") else "ka_started")


def _service_identity(s: dict, entry: dict) -> dict:
    """同名主机可能已换人、换端口或重新借用，作业也可能已被平台替换。"""
    return {"server": {k: s.get(k) for k in ("id", "holder", "job", "pool", "ssh", "port")},
            "borrow_since": parse_time(s.get("borrow_since")) if F.borrowed(s) else None,
            "host": C.fleet_host_id(s), "job_id": entry.get("job_id"), "created": entry.get("created")}


def _pending_service(s: dict, entry: dict) -> dict | None:
    marker = entry.get("pending_ka")
    if (marker and not entry.get("dropped") and entry.get("job") == s.get("job")
            and C.is_fleet_worker_managed(s) and marker == _service_identity(s, entry)):
        return marker
    return None


def _require_recovered(slots: Iterable[dict]) -> None:
    """整批续租或再次拉起之前，先完成上次已运行作业的远端善后。"""
    entries = boot()
    for s in slots:
        if _pending_service(s, entries.get(s["id"], {})):
            raise P.PlatformError(f"{s['id']} 请先完成远端恢复，避免再次中断新作业")


def _record_running(s: dict, new: dict, clone: dict, source: str, t: float, *, old_jid: str | None = None) -> dict | None:
    """新作业与待恢复标记同次落盘，保留到对应 worker 真正拉起。"""
    handoff_registered_fallbacks([s])
    managed = C.is_fleet_worker_managed(s)

    def record(b: dict[str, Any]) -> dict | None:
        entry = b.setdefault(s["id"], {})
        created = new.get("createTime") or fmt_time(t, year=True, sec=True)
        entry.update(holder=s["holder"], job=s["job"], job_id=new["id"], created=created,
                     prev_job_id=old_jid, reopened_job_id=P.job_id(new), reopened_source=FG.source_identity(s),
                     clone=clone, clone_job=new["id"], src=source, t=round(t))
        if managed:
            entry["pending_ka"] = _service_identity(s, entry)
        else:
            entry.pop("pending_ka", None)
        return entry.get("pending_ka")
    marker = F.edit_state("boot.json", record)
    FG.refresh_source_job_id(s, P.job_id(new), old_jid=old_jid, now=t)
    return marker


def _finish_service(s: dict, marker: dict) -> None:
    """只结清启动前看到的那一次，旧回包不得抹掉新作业的恢复入口。"""
    def clear(b: dict[str, Any]) -> None:
        entry = b.get(s["id"], {})
        if _pending_service(s, entry) == marker:
            entry.pop("pending_ka")
    F.edit_state("boot.json", clear)


def pending_worker_marker(h: dict, sid: str, entries: dict[str, Any] | None = None) -> dict | None:
    """识别须拦截普通拉起的待恢复标记；已丢弃或已换作业的残留标记不阻塞后续拉起。"""
    entry = (entries if entries is not None else boot()).get(sid, {})
    marker = entry.get("pending_ka")
    if not marker or entry.get("dropped"):
        return None
    s = next((x for x in FB.slots(F.conf()) if x["id"] == sid), None)
    if not s or entry.get("job") != s.get("job"):
        return None
    if h.get("borrow"):
        return marker  # 旧借用快照遇已归还机器时交 recover_pending_worker 拦截，不走普通拉起。
    return _pending_service(s, entry)


def recover_pending_worker(h: dict, sid: str, marker: dict, start_worker: Callable[[str], tuple[int, str]] | None) -> tuple[int, str] | None:
    """普通采集接手续租善后。传入空启动函数表示本轮已读到在线 worker，不再重复启动。"""
    if sid in busy() or marker.get("host") != h["id"]:
        return None
    cfg = F.conf()
    s = next((x for x in FB.slots(cfg) if x["id"] == sid), None)
    entry = boot().get(sid, {})
    if not s or _pending_service(s, entry) != marker:
        return None
    if F.borrowed(s):
        borrow = h.get("borrow") or {}
        if not borrow.get("since") or borrow["since"] != marker["borrow_since"] or borrow.get("holder") != s["holder"]:
            return None
    else:
        job = (h.get("platform") or {}).get("job")
        if not C.is_scm_managed_host(h) or (job and job != s["job"]):
            return None
    if start_worker is None:
        # 共享盘可能还留着旧容器的最后一帧，须晚于新作业登记。
        status = h.get("status") or {}
        if (not F.worker_fresh(h) or h.get("error") or h.get("status_error") or status.get("host") != h["id"]
                or status.get("t", 0) - (h.get("clock_skew") or 0) <= entry["t"]):
            return None

    result = (0, "")

    def checked_start(hid: str) -> tuple[int, str]:
        nonlocal result
        result = start_worker(hid) if start_worker else (0, "采集已确认 worker 在线")
        # 启动期间可能换了登记或作业，旧回包不能解冻新一轮续租。
        with C.HOSTS_LOCK:
            current = next((x for x in FB.slots(F.conf()) if x["id"] == sid), None)
            if not current or _pending_service(current, boot().get(sid, {})) != marker:
                raise P.PlatformError("启动期间登记或作业已变更，请重新核对")
        return result

    try:
        _restore_worker(s, checked_start, R._ovr, (cfg or {}).get("lease_days"), marker)
        return result
    except P.PlatformError as exc:
        # 启动失败时沿用 worker 的原始退出码与输出，善后失败另记原因。
        return result if result[0] else (1, str(exc))


@R._serialized
def _preserve_held(hid: str, *, pending: bool) -> None:
    """旧容器的不可自愈依赖在新容器里扫不到，二次续租仍须先挡住再拉 worker。"""
    def merge(st: dict[str, Any]) -> None:
        held = st["res"].get(hid) or {}
        if held.get("state") != "held":
            return
        prior = held.get("loss") or {}
        frozen = st["renewing"].get(hid)
        if frozen is None and pending and prior.get("fatal"):
            # 上次可能已写完 renew.json、尚未来得及结清 boot.json。沿用 held 中的原始依赖。
            frozen = st["renewing"][hid] = {"t": held.get("t"), "loss": prior}
        if frozen is None:
            raise P.PlatformError("仍在保持不放行，请处理本地文件后点「恢复放行」")
        loss = frozen.get("loss") or {}
        if not prior.get("fatal") and not loss.get("fatal"):
            raise P.PlatformError("缺少保持不放行的依赖记录，请先核对本地文件")
        frozen["loss"] = R._protected_loss(prior, loss)
    if (R.state()["res"].get(hid) or {}).get("state") == "held":
        R._update(merge)


def mine_up(s: dict, ssh_fn: F.SSH, poll: float, wait_s: float, start_worker: Callable[[str], tuple[int, str]] | None = None, ovr: R.Override | None = None,
            lease_days: int | None = None, *, marker: dict | None = None) -> str:
    """自用主机、升格常驻主机与借用中组内服务器续租后：等 ssh 连得上（每次只连一次，连不上隔 poll 秒再试），再交给 renew.after 挡住或放行、拉起 worker。"""
    _until(lambda: ssh_fn(s, "true", timeout=60)[0] != 255, "连上", wait_s, poll)
    return _restore_worker(s, start_worker or R._start_worker, ovr or R._ovr, lease_days, marker)


def _restore_worker(s: dict, start_worker: Callable[[str], tuple[int, str]], ovr: R.Override,
                    lease_days: int | None, marker: dict | None) -> str:
    """手动继续和普通采集共用：先保护旧依赖，启动或确认 worker，善后成功才结清。"""
    hid = C.fleet_host_id(s) or s["id"]
    h = next((x for x in active_hosts() if x["id"] == hid), {})
    days = h.get("lease_days") if h.get("lease_days") is not None else lease_days
    bmap = boot()
    brec = bmap.get(s["id"]) or (bmap.get(hid) if hid != s["id"] else None) or {}
    if marker and _pending_service(s, brec) != marker:
        raise P.PlatformError("等待连接期间作业已变更，请重新核对")
    LS.need(i18n.notice("recover_name"))
    _preserve_held(hid, pending=bool(marker))
    end = lease_end(parse_time(brec.get("created")), days)   # 没存开机参数的没有租期
    label = s.get("label") or h.get("label") or (f"{s['holder']}（{s['id']}）" if s.get("holder") else s["id"])
    note = R.after(hid, label, end, start_worker=start_worker, ovr=ovr)
    if marker:
        _finish_service(s, marker)
    return note


def _renew_plan(r: _Run, cli: P.Client, ids: list[str], srv: dict, probe: _Probe, probe_mine: _Probe, ack: Container[str], ignore_lw: bool) -> list[tuple[dict, dict, dict, bool]]:
    """逐台核对风险和克隆配置，整批通过后才开始续租。"""
    plan, notes = [], []
    for sid in ids:
        s = srv[sid]
        use_worker = C.is_fleet_worker_managed(s)
        if use_worker:
            hid = C.fleet_host_id(s) or sid
            st, what = cast("_MineProbe", probe_mine)(hid, borrowed=F.borrowed(s)) if probe_mine is _probe_mine else probe_mine(hid)
        else:
            st, what = probe(sid)
        _need_ack("renew", s, st, what, ack, "哪台都没动", _lw(s), ignore_lw=ignore_lw)
        r.human()
        j, why, stopped = find_old(cli, s, r.human)
        if j is None:
            raise P.PlatformError(f"{s['holder']}（{sid}）：{why}；哪台都没动")
        r.human()
        c = cli.clone(j["id"])
        if (c or {}).get("taskName") != s["job"] or not P.clone_port_ok(c, s["port"]):
            raise P.PlatformError(f"{s['holder']}（{sid}）克隆出的配置对不上（作业名 {(c or {}).get('taskName')}，"
                                  f"端口要 22→{s['port']}）；哪台都没动")
        plan.append((s, j, c, stopped))
        notes.append(f"{s['holder']}：" + ("已被平台停掉，克隆重开" if stopped else
                                            cast(str, {"down": "连不上", None: "没探到"}.get(st, F.NAMES.get(st, st)))))
    r.step("；".join(notes))
    return plan


def _operation_receipt(account: str | None, msg: str) -> None:
    """人工操作回执只给发起账号，自动操作和无账号操作由管理员接收。"""
    if account:
        notify([msg], only=(account,), cat="fleet_ops")
    else:
        notify([msg], cat="fleet_ops")


def run_renew(cfg: dict, cli: P.Client | None, ids: list[str], ack: Container[str] = (), password: Callable[[str], str] = P.password,
              pace: float = 3, poll: float = 20, wait_s: float = 900, ssh_poll: float = 30, ssh_wait_s: float = 900,
              probe: _Probe = _probe, probe_mine: _Probe = _probe_mine, ssh_fn: F.SSH | None = None, forget_fn: Callable[[dict], None] | None = None,
              start_worker: Callable[[str], tuple[int, str]] | None = None, ovr: R.Override | None = None, t: float | None = None,
              auto_mode: str | None = None, auto_end: int | None = None, auto_summary: str | None = None,
              ignore_lw: bool = False, client_factory: Callable[[str], P.Client] | None = None,
              fast: float | None = None, account: str | None = None) -> None:
    """后台线程：批量续租，组内服务器与自用主机同一条流程。ack：页面上确认过“会中断在跑的实验”的服务器。
    auto_mode："gentle"（温和空闲自动续租）或 "force"（临期强续保卡），完成或失败后回写 auto_renew.json 按期熔断记录（绝不重试）。
    ignore_lw：仅对受管 SCM 常驻主机（C.is_scm_slot(s)，含自用主机与算力池升格常驻主机）跳过本地盘写入风险确认，仍严格拦截在跑任务与未识别占卡（#326/#908）。
    fast：停旧确认阶段的高频单作业轮询间隔（缺省 min(poll, FAST_STOP_POLL_S)），新作业等待运行阶段仍用 poll。
    自用主机与借用中组内服务器的最后一步是等 ssh、拉起 worker、解除预备（不开保活：保活归 worker 管，借用状态保持不归还）。出错停在那一步，不往下做，也不自动重试。"""
    ssh_fn = ssh_fn or F.ssh
    forget_fn = forget_fn or F.forget
    srv = {x["id"]: x for x in FB.slots(cfg)}
    r = _Run(pace)
    cur, done = None, []
    try:
        platform_conf(cfg)
        cli = login(r, cli, cfg, password=password, client_factory=client_factory)
        _require_recovered(srv[i] for i in ids)
        plan = _renew_plan(r, cli, ids, srv, probe, probe_mine, ack, ignore_lw)
        stop_poll = min(poll, FAST_STOP_POLL_S) if fast is None else fast
        for s, j, c, stopped in plan:
            cur, sid, name = s, s["id"], s["job"]
            hid = C.fleet_host_id(s) or sid
            scm_slot = C.is_scm_slot(s)
            before_inv: P.JobInventory | None = None
            guard_token = secrets.token_hex(6)
            if stopped:
                quota_notes: list[str] = []
                if _pool_limit(cfg, s["pool"])[1] is not None:
                    r.human()
                    inv = P.job_inventory(cli, max_pages=3, human=r.human)
                    _enforce_pool_quota(cli, cfg, s["pool"], FB.gpus_of_clone(c),
                                        jobs=inv, human=r.human, action_name=name, suffix="", note_out=quota_notes)
                if scm_slot:
                    R.begin(hid)                         # 停旧作业或重开前记下本地文件依赖，续租后据此决定放不放行
                _srv(sid, stopped=True)
                r.step("作业已被平台停掉，跳过" + (f"（{'；'.join(quota_notes)}）" if quota_notes else ""))
                r.human()
            else:
                # 停旧前完成基线采样，停机终态确认后 0 休眠直发新作业，消除停旧到交新空档（#1507）
                r.human()
                before_inv = _snapshot_before_submit(r, cli, name, s["pool"])
                stop_job(r, cli, sid, j, name, wait_s, stop_poll, hid=hid if scm_slot else None,
                         pool=s["pool"], record_stopped=False)
            with _stopped_handoff(r, sid, None if stopped else j) as (stopped_ids, submitted):
                new = submit_job(
                    r, cli, sid, c, name, s["pool"], wait_s, poll, old_jid=P.job_id(j), port=s["port"],
                    before_inv=before_inv, stopped_ids=stopped_ids, on_submitted=submitted,
                    retry_capacity_s=0.0 if stopped else min(wait_s, FAST_CAPACITY_RETRY_S),
                    on_before_submit=lambda _sid=sid, _tok=guard_token: _mark_recover_submitting(
                        _sid, None, board_now() if t is None else t, source="renew", guard_token=_tok,
                    ),
                    on_refused=lambda _sid=sid, _tok=guard_token: _clear_renew_submit_guard(_sid, guard_token=_tok),
                )
            t1 = board_now() if t is None else t
            marker = _record_running(s, new, c, "续租", t1, old_jid=P.job_id(j))
            _clear_renew_submit_guard(sid, guard_token=guard_token, on_success=True)
            if not s.get("mine"):
                F.sync_started(sid, parse_time(new.get("createTime")) or t1)
            _clear_stopped(sid)
            F._event("fleet_renew", sid, f"{s['holder']}（{sid}）续租：新作业 {_created(new)} 创建", t1, s["holder"])
            r.step(f"{_created(new)} 创建")
            forget_fn(s)
            from . import overview as O
            if C.is_fleet_worker_managed(s):
                note = mine_up(s, ssh_fn, ssh_poll, ssh_wait_s, start_worker, ovr, lease_days=cfg.get("lease_days"), marker=marker)
                O.clear_relaunch(hid)
                if hid != sid:
                    O.clear_relaunch(sid)
            else:
                note = keepalive(s, cfg, ssh_fn, ssh_poll, ssh_wait_s)
                _probe(sid, suppress_up=True) if probe is _probe else probe(sid)
                O.clear_relaunch(sid)
            _srv(sid, ka=True)
            _mark_op_done_host(sid, board_now() if t is None else t)
            done.append(s["label"] if s.get("mine") else s["holder"])
            if auto_mode:
                _finish_auto_try(sid, auto_end, auto_mode, ok=True, err=None, t=t1)
                if auto_mode == "force" and not F.borrowed(s):
                    accts = F.holder_notify_accounts(s)
                    if accts:
                        notify([i18n.notice("force_ok", severity="info", holder=s['holder'], id=sid, note=note)], to=accts, cat="host_lease")
            if s is plan[-1][0]:
                r.done(note)
            else:
                r.step(note)
        cur = None
        key = {"force": "force_done", "gentle": "gentle_done"}.get(auto_mode or "", "renew_done")
        _operation_receipt(account if not auto_mode else None, i18n.notice(key, severity="info", hosts=i18n.notice_parts(done, separator="list_parts")))
    except Exception as x:  # noqa: BLE001 — 停在出错的那一步，页面写明这一台此刻的状态
        note = _note("renew", cur, (cur["label"] if cur.get("mine") else cur["holder"]) if cur else None,
                     op().get("servers", {}).get(cur["id"], {}) if cur else {})
        rest = [srv[i]["holder"] for i in ids if srv[i]["holder"] not in done and srv[i].get("label") not in done
                and (cur is None or i != cur["id"])]
        if done:
            note = i18n.notice("renew_already", note=note, hosts=i18n.notice_parts(done, separator="list_parts"))
        if cur and rest:
            note = i18n.notice("renew_pending", note=note, hosts=i18n.notice_parts(rest, separator="list_parts"))
        if auto_mode:
            t_fail = time.time() if t is None else t
            d_s = R.drain_margin_s(cfg)
            for sid in ids:
                if srv[sid]["holder"] not in done and srv[sid].get("label") not in done:
                    _finish_auto_try(sid, auto_end, auto_mode, ok=False, err=str(x), t=t_fail)
                    if auto_mode == "gentle" and auto_end and C.is_scm_slot(srv[sid]) and (auto_end - d_s) > t_fail:
                        hid_f = C.fleet_host_id(srv[sid]) or sid
                        try:
                            R.unlock_idle_drain(hid_f, auto_end, ovr=ovr or R._ovr, drain_s=d_s, t=t_fail)
                        except Exception as ux:  # noqa: BLE001 — 解挂失败不掩盖主续租错误
                            log(f"自动续租失败后解挂 {hid_f} idle_fast drain 异常：{ux}")
        steps = op().get("steps") or []
        r.fail(x, note)
        step_name = _step_notice(steps[r.i]["name"]) if r.i < len(steps) else "?"
        _operation_receipt(account if not auto_mode else None, i18n.notice("renew_fail", severity="urgent" if auto_mode else "warn", step=step_name, reason=x, note=note))


class _RecoverPoolFull(P.PlatformError):
    """本轮没有可提交的档位，进入持续守候。"""


def _is_preflight_transient_error(exc: Exception) -> bool:
    """提交前瞬态错误判定（依据异常类型，绝不靠错误文案匹配）：
    网络/OSError/HTTP 异常、platform.TransientError、platform.AuthError 与列表查询截断临时失败。"""
    return isinstance(exc, (
        P.TransientError,
        P.AuthError,
        _TruncatedJobs,
        OSError,
        urllib.error.URLError,
        http.client.HTTPException,
    ))


def _check_recover_borrow_still_valid(s: dict, now: float) -> None:
    """提交前复核借用机仍处于有效借用期且未请求归还，避免为到期或归还中机器继续提交。"""
    if not F.borrowed(s):
        return
    bu = parse_time(s.get("borrow_until"))
    if bu is not None and now >= bu:
        raise P.PlatformError("借用已到约定归还时间，不再自动拉起；什么都没动")
    from . import borrow as B
    if B.is_returning(s["id"]):
        raise P.PlatformError("借用机已进入归还流程，不再自动拉起；什么都没动")


def _notify_recover_event(s: dict, msg: str, holder_msg: str | None = None) -> None:
    notify([msg], cat="fleet_ops")
    accts = F.holder_notify_accounts(s)
    if accts:
        notify([holder_msg or msg], to=accts, cat="host_lease")


def _handle_recover_failure(sid: str, s: dict, label: str, down_since: int | None, now: float,
                            exc: Exception, r: _Run, *, submit_sent: bool, refused: bool,
                            cli: P.Client | None, hid: str, created_renew: dict | None,
                            alerts: list[tuple[dict, str, str | None]]) -> None:
    """按提交阶段与异常类型统一收尾 run_recover 失败：
    - submit_sent=False：撤销本次 R.begin()，按全档满卡守候 / 提交前有限退避 / 确定性阻断分流；
    - submit_sent=True：绝对硬熔断绝不重提，保留 R.begin() 状态并紧急转人工。"""
    if not submit_sent and created_renew is not None:
        R.abort(hid, created_renew)
    if isinstance(exc, P.AuthError) and cli is not None:
        logout(f"自动拉起时平台登录失效，已退出：{exc}", mark_expired=True, lost_why=str(exc), t=now, expect_cli=cli)
    full = isinstance(exc, _RecoverPoolFull)
    if not submit_sent and (full or _is_preflight_transient_error(exc)):
        scheduled, _, delay_s, _, _ = _record_recover_backoff(
            sid, down_since, now, kind="pool_full" if full else "transient", reason=str(exc))
        if scheduled:
            note = i18n.notice("recover_watch" if full else "recover_retry", severity="info", seconds=delay_s)
            _srv(sid, no_handoff=True)
            _clear_op_grace(sid)
            r.mark("ok", note)
            log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"), "msg": note}])
            if full or isinstance(exc, P.AuthError):
                kind = "pool_full" if full else "auth_lost"
                if down_since is None or not _recover_warned(auto_recover_state(), sid, down_since, kind):
                    if down_since is not None:
                        _mark_recover_warned(sid, down_since, kind, now)
                    alerts.append((s, i18n.notice("recover_full" if full else "recover_auth", severity="info", label=label, reason=exc),
                                   None if full else i18n.notice("recover_auth_holder", label=label, reason=exc)))
            return
        exc = P.PlatformError(i18n.notice("recover_exhausted", reason=exc))

    srv_op = load_json(F.state_file("op.json"), {}).get("servers", {}).get(sid, {})
    phase = "uncertain" if submit_sent else ("refused" if refused else "blocked")
    _finish_recover_try(sid, down_since, ok=False, err=str(exc), phase=phase, submit_sent=submit_sent, final=True, t=now)
    note = _note("recover", s, s["label"] if s.get("mine") else s["holder"], srv_op)
    r.mark("err", str(exc))
    step_name = i18n.notice("recover_restore" if submit_sent else "recover_send", label=label)
    reason = exc.args[0] if exc.args and isinstance(exc.args[0], i18n.Notice) else str(exc)
    err_msg = i18n.notice("recover_fail", label=label, step=step_name, reason=reason, note=note)
    log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"), "msg": err_msg}])
    holder_err = i18n.notice("recover_fail_holder", label=label, step=step_name, reason=reason, note=note)
    alerts.append((s, err_msg, holder_err))


@dataclass
class _RecoverAttempt:
    """单台提交与收尾共享的现场。提交意图和回执另存入 tried，重启也不能重发。"""
    s: dict
    since: int | None
    live: bool
    policy: dict = field(default_factory=dict)
    plan: dict = field(default_factory=dict)
    before: set[str] = field(default_factory=set)
    inventory: P.JobInventory | None = None
    max_before_ts: float | None = None
    sent: bool = False
    refused: bool = False
    submitted: float = 0
    ret_id: str | None = None
    renew: dict | None = None
    old_id: str | None = None

    @property
    def sid(self) -> str:
        return self.s["id"]

    @property
    def label(self) -> str:
        return self.s.get("label") or self.s["holder"]

    @property
    def hid(self) -> str:
        return C.fleet_host_id(self.s) or self.sid

    def current_source(self, cfg: dict) -> dict:
        """发单、接管和清旧前核对同一登记和平台作业。"""
        src = next((x for x in FB.slots(cfg) if x["id"] == self.sid), None)
        if (not src or not FG.source_matches(FG.source_identity(self.s), src) or src.get("ssh") != self.s.get("ssh")
                or _bound_known_id(src, boot().get(self.sid)) != (self.old_id, bool(self.old_id), None)
                or (self.plan["tier"] > 1 and not FG.check_source_eligible(cfg, src)[0])):
            raise TransientBusyError(i18n.notice("recover_changed"))
        return src


@dataclass
class _BatchSpecs:
    """同池跨档共享证据与余量。池类配额和每个规格的扣卡分开记。"""
    rows: dict[str, list[dict]] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)
    charged: dict[str, dict[str, int]] = field(default_factory=dict)
    probed: set[str] = field(default_factory=set)

    def needs_detail(self, pool: str, spec: str | None, *, allow_filled: bool = False) -> bool:
        if pool in self.probed:
            return False
        if not allow_filled and self.sources[pool] == "filled":
            return True
        rows = self.rows[pool]
        if not spec:
            return not rows or not all(map(FB.strict_spec_complete, rows))
        return not FB.strict_spec_complete(FB.spec_of(rows, spec))

    def direct(self, pool: str, pid: str | int, rows: list[dict], now: float, need: int,
               spec: str | None, *, remember: bool = False) -> list[dict] | None:
        """预算分配和实际选档用相同的证据要求。只有选档命中才共享粗列表或补全结果。"""
        if pool in self.rows:
            if not self.needs_detail(pool, spec, allow_filled=need == 1):
                return self.rows[pool]
            if need != 1:
                return None
        specs = FB.grab_pool_specs(pool, pid, rows, now, need, spec, sources=self.sources if remember else None)
        if specs is not None and remember:
            self.rows[pool] = specs
        return specs

    def fetch(self, cli: P.Client, pool: str, pid: str | int | None, rows: list[dict]) -> list[dict]:
        specs, source = FB.pool_specs_with_source(cli, pid, pool_rows=rows, allow_pool_refetch=False)
        # 粗列表随提交扣过，只有新取回的详情需要重扣。
        if source == "live" and pool in self.charged:
            specs = [dict(sp) for sp in specs]
            FB.charge_specs(specs, self.charged[pool])
            for sp in specs:
                previous = FB.spec_of(self.rows[pool], sp.get("specificationId")) or {}
                left = FB._opt_int(previous.get("quantityAvailable"))
                available = FB._opt_int(sp.get("quantityAvailable"))
                if left is not None and available is not None:
                    sp["quantityAvailable"] = min(left, available)
        self.probed.add(pool)
        self.rows[pool] = specs
        self.sources[pool] = source
        return specs


def _recover_inventory(cfg: dict, cli: P.Client, usage: dict, cache: dict) -> None:
    """批内只查一份受控清单。与开机门禁共用活跃作业和未知卡数核算。"""
    inv = P.job_inventory(cli, max_pages=3, human=cache["human"])
    cache["rows"] = [dict(row) for row in cli.pools()]
    cache.update(inventory=inv, resolved={}, probed_jobs=set(), charged={}, specs=_BatchSpecs())
    usage.update(by_id={}, active_job_ids=set())
    for key in ("private", "public"):
        limit = cfg.get(key + "_max")
        total, counted, unknown = _pool_running_gpus(
            inv, cfg, key == "private", return_unknown=True, include_local_online=not inv.history_complete)
        if limit is not None and unknown and total < limit:
            resolved, missing = _resolve_unknown_job_gpus(cli, unknown, human=cache["human"])
            cache["resolved"].update(resolved)
            cache["probed_jobs"].update(P.job_id(row) for row in unknown)
            total = limit if missing else total + sum(n - 1 for n in resolved.values())
        usage[key] = total
        usage[key + "_max"] = limit
        usage["active_job_ids"].update(counted)
    # 已按角色确认存活的原作业即使没出现在清单中，也不能抵扣保底配额。
    entries = boot()
    for s in cache["live"]:
        entry = entries.get(s["id"]) or {}
        if _bound_known_id(s, entry)[0] not in usage["active_job_ids"]:
            _charge_recover_quota(cfg, s["pool"], FB.gpus_of_clone(entry.get("clone") or {}), usage, cache)


def _charge_recover_quota(cfg: dict, pool: str, gpus: int, usage: dict, cache: dict) -> None:
    key = "private" if FB.is_private(cfg, pool) else "public"
    usage[key] += gpus
    cache["charged"][key] = cache["charged"].get(key, 0) + gpus


def _charge_recovery(cfg: dict, plan: dict, usage: dict, cache: dict) -> None:
    """扣减本批剩余规格。跨池配额已由持久化意图预留，原池才需额外记账。"""
    if plan["tier"] == 1:
        _charge_recover_quota(cfg, plan["pool"], plan["gpus"], usage, cache)
    shared: _BatchSpecs = cache["specs"]
    pool, spec, n = plan["pool"], str(plan["spec"]), plan["gpus"]
    charges = shared.charged.setdefault(pool, {})
    charges[spec] = charges.get(spec, 0) + n
    coarse = [r for r in cache["rows"] if str(r.get("poolId")) == str(plan["c"]["poolId"])]
    FB.charge_specs(coarse + shared.rows[pool], {spec: n})


def _recover_original_available(a: _RecoverAttempt, cfg: dict, cli: P.Client, c: dict, gpus: int,
                                state: dict, usage: dict, cache: dict) -> bool:
    """首轮与守候轮共用实时配额和零排队门禁。"""
    s = a.s
    pool = s["pool"]
    inv = cache["inventory"]
    if a.old_id in usage["active_job_ids"]:
        raise TransientBusyError(i18n.notice("recover_active"))
    others = [row for row in inv.exact(task_name=s["job"], pool_name=pool) if _job_active(row)]
    if _check_alt_active(cli, s, others, cache["human"], {}, known_id=a.old_id):
        raise TransientBusyError(i18n.notice("recover_active"))
    private = FB.is_private(cfg, pool)
    reserved = FG.reserved_gpus_by_class(cfg, state=state, active_job_ids=usage["active_job_ids"])
    charged = cache["charged"].get("private" if private else "public", 0)
    try:
        _enforce_pool_quota(cli, cfg, pool, gpus, jobs=inv, action_name=s["job"],
                            unlisted_gpus=cache["resolved"], probed_ids=cache["probed_jobs"],
                            reserved_gpus=reserved[0 if private else 1] + charged)
    except P.PlatformError:
        if not a.policy["enabled"]:
            raise
        return False
    spec_id = a.policy["targets"][0]["spec"]
    shared: _BatchSpecs = cache["specs"]
    if pool not in shared.rows:
        shared.rows[pool] = FB.specs_from_pools(cache["rows"], c["poolId"])
        shared.sources[pool] = "coarse"
    if shared.needs_detail(pool, spec_id):
        specs = shared.fetch(cli, pool, c["poolId"], cache["rows"])
        if shared.sources[pool] == "live":
            cache.setdefault("extra_specs", {})[pool] = specs
    return FB.check_spec(shared.rows[pool], spec_id, gpus=gpus, strict=True, require_zero_queue=True)[0] is True


def _recover_plans(a: _RecoverAttempt, cfg: dict, cli: P.Client, now: float, usage: dict,
                   ports: set[int], cache: dict) -> Iterator[dict]:
    """原位优先。只有明确拒收、配额不足或原节点超时才会继续迭代。"""
    ar, boots = auto_recover_state(), boot()
    s, sid = a.s, a.sid
    rec = boots.get(sid) or {}
    a.old_id, _, conflict = _bound_known_id(s, rec)
    guard = ar["tried"].get(sid) or {}
    if guard.get("phase") == "preflight" and guard.get("checked_job_id", a.old_id) != a.old_id:
        raise TransientBusyError(i18n.notice("recover_changed"))
    if conflict or rec.get("dropped") or not _can_auto_restart(s, boots):
        raise P.PlatformError(i18n.notice("recover_clone"))
    c = rec["clone"]
    pid = FB.pool_id_of(s["pool"])
    if ((pid is not None and str(pid) != str(c.get("poolId")))
            or any(x["ok"] is False for x in FB.check(cli, c, local_only=True))):
        raise P.PlatformError(i18n.notice("recover_clone"))
    a.policy = _recover_policy(s, ar, boots)
    targets = a.policy["targets"]
    gpus = FB.gpus_of_clone(c)
    state = FG.load_state()
    if FG.grab_active_for(sid, state=state):
        raise TransientBusyError(i18n.notice("recover_busy"))
    if "rows" not in cache:
        _recover_inventory(cfg, cli, usage, cache)
    a.inventory = cache["inventory"]
    rows = cache["rows"]
    if not a.live and _recover_original_available(a, cfg, cli, c, gpus, state, usage, cache):
        if any(x["id"] != sid and x.get("ssh") == s.get("ssh") and x["port"] == s["port"] for x in FB.slots(cfg)):
            raise P.PlatformError(i18n.notice("recover_changed"))
        yield {**targets[0], "tier": 1, "port": int(s["port"]), "job": s["job"], "c": c, "gpus": gpus}
    if (not a.policy["enabled"] or not FG.check_source_eligible(cfg, s)[0]
            or any(t.get("sid") == sid and t.get("status") not in FG.TERMINAL_STATUSES for t in state["tasks"])):
        return
    offset = 1
    while offset < len(targets):
        task = {**FG.source_identity(s), "mode": "migrate", "source_job_id": a.old_id, "gpus": gpus,
                "targets": targets[offset:], "attempt": {"id": secrets.token_hex(4)}}
        if a.live:
            task["source_pool"] = None  # 原作业还在占卡，净配额不能扣旧。
        match, _, err, _, auth = _grab_probe_one(cfg, cli, rows, task, state, now, boots, usage, cache)
        if auth:
            raise P.AuthError(i18n.notice("recover_offline"))
        if not match:
            if err:
                raise P.TransientError(i18n.notice("recover_offline"))
            return
        pool, spec, tier, specs = match
        offset += tier
        task["matched_target"] = {"pool": pool, "spec": spec, "tier": offset}
        plan = _grab_prepare_plan(cli, cfg, task, s, now=now, pool_rows=rows, pool_specs=specs, reserved_ports=ports)
        plan["attempt_id"] = task["attempt"]["id"]
        yield plan


def _send_recovery(a: _RecoverAttempt, r: _Run, cfg: dict, cli: P.Client, now_fn: Callable[[], float],
                   usage: dict, ports: set[int], cache: dict) -> None:
    """只做提交，不等作业或 SSH。只有明确容量拒收才允许尝试下一档。"""
    s, sid = a.s, a.sid
    _require_recovered([s])
    _check_recover_borrow_still_valid(s, now_fn())
    a.before = _known_jobs() | cache.setdefault("receipts", set())
    ar = auto_recover_state()
    if sid in ar["paused"] or _is_unresolved_submit(ar["tried"].get(sid)):
        raise TransientBusyError(i18n.notice("recover_busy"))

    def before() -> None:
        current = F.conf() or cfg
        src = a.current_source(current)
        if cfg.get("auto_recover") and not current.get("auto_recover"):
            raise TransientBusyError(i18n.notice("recover_changed"))
        _check_recover_borrow_still_valid(src, now_fn())
        if a.plan["tier"] > 1 and (_recover_policy(src, auto_recover_state(), boot()) != a.policy
                                   or FG.grab_waiting_for(sid) or (a.live and not host_fault(sid))):
            raise TransientBusyError(i18n.notice("recover_changed"))
        if FG.grab_active_for(sid) or _is_unresolved_submit(auto_recover_state()["tried"].get(sid)):
            raise TransientBusyError(i18n.notice("recover_busy"))
        LS.need(i18n.notice("recover_policy"))
        _mark_recover_submitting(sid, a.since, now_fn(), plan=a.plan)
        a.sent = True

    def refused() -> None:
        _mark_recover_refused(sid, a.since, now_fn(), a.plan["attempt_id"])
        a.sent = False
        a.refused = True

    for plan in _recover_plans(a, cfg, cli, now_fn(), usage, ports, cache):
        a.plan = plan
        assert a.inventory is not None
        prior, a.max_before_ts = _prepare_submit_baseline(a.inventory, name=plan["job"], pool=plan["pool"],
                                                          old_jid=a.old_id, target_port=str(plan["port"]))
        a.before.update(prior)
        if plan["tier"] == 1:
            plan["attempt_id"] = secrets.token_hex(4)
        plan["live_source"] = a.live
        a.refused = False
        if plan["tier"] == 1 and C.is_scm_slot(s):
            a.renew = R.begin(a.hid)
        try:
            result, a.submitted = _send_submit_request(r, cli, sid, plan["c"], plan["job"],
                                                        on_before_submit=before, on_refused=refused, now_fn=now_fn)
        except P.Refused as exc:
            if not a.refused or not _is_capacity_refusal(str(exc)):
                raise
            if a.renew is not None:
                R.abort(a.hid, a.renew)
                a.renew = None
            continue
        a.ret_id = P.submitted_job_id(result)
        if a.ret_id in a.before:
            a.ret_id = None
        if a.ret_id:
            cache["receipts"].add(a.ret_id)
        F.edit_state("auto_recover.json", lambda d: d["tried"][sid].update(
            phase="submitted", new_job_id=a.ret_id, clock_offset_s=P.clock_offset(cli)), strict=True)
        return
    raise _RecoverPoolFull(i18n.notice("recover_capacity"))


def _recover_upgrade(a: _RecoverAttempt, cfg: dict, new: dict, jid: str, now: float) -> dict:
    """回迁和人工抢卡共用创建事务及请求去重。只对这次新作业授予显式授权。"""
    if str((boot().get(new["id"]) or {}).get("job_id")) != jid:
        raise P.PlatformError(i18n.notice("recover_changed"))
    account = (auto_recover_state()["policies"].get(a.sid) or {}).get("account")
    task, _ = FG.create_task(cfg, {
        "mode": "migrate", "sid": new["id"], "targets": a.policy["targets"][:a.plan["tier"] - 1],
        "force_ack": a.policy["force_ack"], "continue_upgrade": True, "wait_h": 0,
        "request_id": f"recover-{new['id']}-{jid}",
    }, account=account, t=now, recovery={"sid": a.sid, "tier": a.plan["tier"], "job_id": jid,
                                        "live_source": a.live, "original_pool": a.s["pool"],
                                        "original_job_id": a.old_id, "original_source": FG.source_identity(a.s)})
    return task


def _finish_recovery(
    a: _RecoverAttempt, r: _Run, cfg: dict, cli: P.Client, *, wait_s: float, poll: float,
    ssh_fn: F.SSH, forget_fn: Callable[[dict], None], ssh_poll: float, ssh_wait_s: float,
    hosts: _HostEdits, probe: _Probe, start_worker: Callable[[str], tuple[int, str]] | None,
    ovr: R.Override | None, now_fn: Callable[[], float],
) -> str:
    """确认回执后原位恢复服务，跨池则沿用抢卡的先登记后清理顺序。"""
    from . import overview as O
    s, sid, plan = a.s, a.sid, a.plan
    LS.need(i18n.notice("recover_policy"))
    assert a.inventory is not None
    nj = _wait_submitted(r, cli, sid, plan["job"], plan["pool"], wait_s, poll,
                         target_port=str(plan["port"]), before_inv=a.inventory,
                         before=a.before, max_before_ts=a.max_before_ts, local=True, ret_id=a.ret_id, submit_t=a.submitted,
                         unique_name=_is_unique_attempt_job(plan["job"], plan.get("attempt_id")))
    LS.need(i18n.notice("recover_policy"))
    current = F.conf() or cfg
    a.current_source(current)
    now = now_fn()
    task = None
    if plan["tier"] == 1:
        marker = _record_running(s, nj, plan["c"], i18n.notice("recover_name"), now, old_jid=a.old_id)
        F.edit_state("auto_recover.json", lambda d: d["tried"][sid].update(phase="restoring", new_job_id=nj["id"]), strict=True)
        if not s.get("mine"):
            F.sync_started(sid, parse_time(nj.get("createTime")) or now)
        _clear_stopped(sid)
        _clear_host_probe_cache(sid)
        forget_fn(s)
        if C.is_fleet_worker_managed(s):
            note = mine_up(s, ssh_fn, ssh_poll, ssh_wait_s, start_worker, ovr, lease_days=cfg.get("lease_days"), marker=marker)
            O.clear_relaunch(a.hid)
        else:
            note = keepalive(s, cfg, ssh_fn, ssh_poll, ssh_wait_s)
            _probe(sid, suppress_up=True) if probe is _probe else probe(sid)
        O.clear_relaunch(sid)
    else:
        ep = _grab_resolve_new_endpoint(cli, F.conf() or cfg, plan, nj, s, r.human)
        LS.need(i18n.notice("recover_policy"))
        if ep["sid"] == sid or _is_unresolved_submit(auto_recover_state()["tried"].get(ep["sid"])):
            raise P.PlatformError(i18n.notice("recover_changed"))
        mine = bool(s.get("mine"))
        new = _grab_register_new(cfg, s, plan, nj, ep, hosts, mine, now)
        nsid = new["id"]
        F.edit_state("op.json", lambda d: d.setdefault("extra_ids", []).append(nsid))

        def bind_new(d: dict) -> None:
            tr = d["tried"][sid]
            tr.update(new_sid=nsid, new_job_id=nj["id"], phase="restoring")
            # 旧机与新机共享这次提交的保护。新机 SSH 失败也不能自动再开。
            d["tried"][nsid] = {**tr, "tier": 1, "since": None}

        F.edit_state("auto_recover.json", bind_new, strict=True)
        note = _grab_ready_new_service(cfg, new, mine, ssh_fn=ssh_fn, forget_fn=forget_fn, ssh_poll=ssh_poll,
                                       ssh_wait_s=ssh_wait_s, probe=probe, start_worker=start_worker, ovr=ovr)
        current = F.conf() or cfg
        LS.need(i18n.notice("recover_policy"))
        task = _recover_upgrade(a, current, new, str(nj["id"]), now_fn())

        def link_task(d: dict) -> None:
            d["tried"][sid].update(followup_task_id=task["id"])
            d["tried"].pop(nsid, None)

        F.edit_state("auto_recover.json", link_task, strict=True)
        _mark_op_done_host(new["id"], now_fn())
        note = i18n.notice("recover_link", pool=plan["pool"], task=task["id"])
    LS.need(i18n.notice("recover_name"))
    # 新机服务已就绪，先结清提交。清旧与回迁共用游标，历史未查完时保留原登记。
    _finish_recover_try(sid, a.since, ok=True, err=None, phase="succeeded", submit_sent=True, t=now_fn())
    if task and not a.live:
        try:
            a.current_source(current)
            _retire_recovery_origin(current, cli, task, now_fn(), human=r.human, hosts=hosts)
        except Exception as exc:  # noqa: BLE001
            log(f"_retire_recovery_origin({sid}) {type(exc).__name__}: {exc}")
            if isinstance(exc, P.AuthError):
                logout(i18n.t("common.app_tip_expired_why", why=exc), mark_expired=True,
                       lost_why=str(exc), t=now_fn(), expect_cli=cli)
    _srv(sid, ka=True)
    _mark_op_done_host(sid, now_fn())
    return note


def run_recover(cfg: dict, cli: P.Client | None, ids: list[str], password: Callable[[str], str] = P.password,
                pace: float = 3, poll: float = 20, wait_s: float = 900, ssh_poll: float = 30, ssh_wait_s: float = 900,
                probe: _Probe = _probe, ssh_fn: F.SSH | None = None, forget_fn: Callable[[dict], None] | None = None,
                start_worker: Callable[[str], tuple[int, str]] | None = None, ovr: R.Override | None = None, t: float | None = None,
                down_since: int | dict[str, int] | None = None, client_factory: Callable[[str], P.Client] | None = None,
                live_sources: set[str] | None = None, hosts: _HostEdits | None = None) -> None:
    """有界批处理。全批共用一次操作占位，所有回执落盘后才进入等待阶段。"""
    del password, client_factory  # 自动流程只用热会话。
    now_fn = board_now if t is None else lambda: float(t)
    r = _Run(pace)
    errors: list[tuple[int, Exception]] = []
    pending: list[tuple[int, _RecoverAttempt]] = []
    alerts: list[tuple[dict, str, str | None]] = []
    ports: set[int] = set()
    srv = {x["id"]: x for x in FB.slots(cfg)}
    attempts = [_RecoverAttempt(srv[sid], down_since.get(sid) if isinstance(down_since, dict) else down_since,
                                sid in (live_sources or ())) for sid in dict.fromkeys(ids)]
    cache: dict = {"human": r.human, "live": [a.s for a in attempts if a.live]}

    def checked_ssh(s: dict, cmd: str, /, **kw: Any) -> tuple[int, str, str]:
        LS.need(i18n.notice("recover_name"))
        return (ssh_fn or F.ssh)(s, cmd, **kw)

    def failure(a: _RecoverAttempt, exc: Exception) -> None:
        if not a.sent and (_is_transient_start_busy(exc) or not LS.primary()
                           or _is_unresolved_submit(auto_recover_state()["tried"].get(a.sid))):
            if a.renew is not None:
                R.abort(a.hid, a.renew)
            _unmark_recover_try(a.sid)
            r.mark("err", str(exc))
            errors.append((r.i, exc))
            return
        _handle_recover_failure(a.sid, a.s, a.label, a.since, now_fn(), exc, r, submit_sent=a.sent,
                                refused=a.refused, cli=cli, hid=a.hid, created_renew=a.renew, alerts=alerts)
        if a.sid not in auto_recover_state()["retry"]:
            errors.append((r.i, exc))

    try:
        LS.need(i18n.notice("recover_policy"))
        platform_conf(cfg)
        if cli is None:
            raise TransientBusyError(i18n.notice("recover_offline"))
        r.cli = cli
        r.mark("ok")
        _check_recover_owner(now_fn(), cfg=cfg)
        usage: dict = {}
        backoff = False
        for idx, a in enumerate(attempts, 1):
            r.i = idx
            try:
                if backoff:
                    raise P.TransientError(i18n.notice("recover_offline"))
                LS.need(i18n.notice("recover_policy"))
                r.mark("run")
                _send_recovery(a, r, cfg, cli, now_fn, usage, ports, cache)
                r.mark("ok", i18n.notice("recover_accepted", pool=a.plan["pool"]))
                pending.append((idx, a))
            except Exception as exc:  # noqa: BLE001 — 一台失败不撤销其余回执
                backoff = _is_preflight_transient_error(exc)
                failure(a, exc)
                r.i = len(attempts) + idx
                r.mark("ok", i18n.notice("recover_skip"))
            if a.sent:
                ports.add(a.plan["port"])
                _charge_recovery(cfg, a.plan, usage, cache)

        if cache.get("rows") and LS.primary():
            try:
                FB.merge_pool_rows(cache["rows"], now_fn(), extra_specs=cache.get("extra_specs"), extra_ids=cache.get("extra_ids"))
            except OSError as exc:
                log(str(exc))  # 缓存写盘失败不能中断已提交作业的接管。
        for idx, a in pending:
            r.i = len(attempts) + idx
            r.mark("run")
            try:
                note = _finish_recovery(a, r, cfg, cli, poll=poll, wait_s=wait_s, ssh_poll=ssh_poll,
                                        ssh_wait_s=ssh_wait_s, ssh_fn=checked_ssh, forget_fn=forget_fn or F.forget,
                                        hosts=hosts or _host_edits(now_fn), start_worker=start_worker, probe=probe,
                                        ovr=ovr, now_fn=now_fn)
            except Exception as exc:  # noqa: BLE001 — 只标本机待核对，绝不重提或删除登记
                failure(a, exc)
                continue
            r.mark("ok", note)
            msg = i18n.notice("recover_ok", severity="info", label=a.label, note=note)
            log_events([{"kind": "auto_recover", "host": a.sid, "who": a.s.get("holder"), "msg": msg}])
            alerts.append((a.s, msg, None))
        if errors:
            r.i, exc0 = errors[0]
            r.fail(exc0)
        else:
            r.i = 1 + 2 * len(attempts)
            r.done()
    except Exception as exc:  # noqa: BLE001 — 仅撤回未提交占位
        for a in attempts:
            if not a.sent:
                _unmark_recover_try(a.sid)
        r.fail(exc)
    finally:
        _trigger_wake()
        FG.notify_grab_wake()
    for s, msg, holder_msg in alerts:
        _notify_recover_event(s, msg, holder_msg)


def run_ka(cfg: dict, cli: P.Client | None, ids: list[str], ssh_poll: float = 30, ssh_wait_s: float = 300,
           probe: _Probe = _probe, ssh_fn: F.SSH | None = None, forget_fn: Callable[[dict], None] | None = None,
           start_worker: Callable[[str], tuple[int, str]] | None = None, ovr: R.Override | None = None) -> None:
    """后台线程：给选的服务器开保活，不碰平台。上次探测报主机密钥变了的，先清掉旧密钥；先探一次，在跑实验或有未识别进程的不开。
    自用和升格常驻主机点「继续恢复」时等 ssh、拉起 worker，按冻结的本地依赖决定是否放行。"""
    ssh_fn = ssh_fn or F.ssh
    forget_fn = forget_fn or F.forget
    srv = {x["id"]: x for x in FB.slots(cfg)}
    sts = F._load_state()
    r = _Run(0)
    try:
        r.mark("run")
        for k, sid in enumerate(ids):
            s = srv[sid]
            if F.borrowed(s):
                raise P.PlatformError(f"{sid} 正借来在用，请等待采集恢复 worker")
            if C.is_scm_slot(s):
                entry = boot().get(sid, {})
                marker = _pending_service(s, entry)
                if entry.get("pending_ka") and not marker:
                    raise P.PlatformError("登记或作业已变更，请重新核对")
                note = mine_up(s, ssh_fn, ssh_poll, ssh_wait_s, start_worker, ovr, lease_days=cfg.get("lease_days"), marker=marker)
            else:
                if "主机密钥" in str((sts.get(sid) or {}).get("error")):
                    forget_fn(s)
                st, what = probe(sid)
                if st in ("job", "unknown"):
                    raise P.PlatformError(f"{s['holder']}（{sid}）现在{F.NAMES[st]}（{what}），不开保活，免得和它抢 GPU")
                note = keepalive(s, cfg, ssh_fn, ssh_poll, ssh_wait_s)
                probe(sid)
            _srv(sid, ka=True)
            if k == len(ids) - 1:
                r.done(note)
            else:
                r.step(note)
    except Exception as x:  # noqa: BLE001
        r.fail(x)


def run_borrow(cfg: dict, cli: P.Client | None, ids: list[str], until: float | None = None, projects: Iterable[str] | None = None, begin: _Begin | None = None, light: bool = False,
               away: bool = False, account: str | None = None) -> None:
    """后台线程：借来用（borrow.begin），每做完一步写进 op.json，页面上和别的操作一样显示进度；借不了就停在那一步。"""
    from . import borrow as B                     # borrow 在上层 import 本模块，这里只能延迟 import
    r = _Run(0)
    try:
        r.mark("run")
        r.done((begin or B.begin)(ids[0], until, projects, step=r.step, light=light, away=away, account=account))
    except Exception as x:  # noqa: BLE001
        r.fail(x)


@overload
def _quota(jobs: list[dict] | P.JobInventory, cfg: dict, pool: str, *, unlisted_gpus: dict | None = None,
           return_map: Literal[True]) -> _QuotaMap: ...


@overload
def _quota(jobs: list[dict] | P.JobInventory, cfg: dict, pool: str, *, unlisted_gpus: dict | None = None,
           return_map: Literal[False] = False) -> _Quota: ...


def _quota(jobs: list[dict] | P.JobInventory, cfg: dict, pool: str, *, unlisted_gpus: dict | None = None, return_map: bool = False) -> _Quota | _QuotaMap:
    """平台上与这个池同类（专用或公用）的活跃 GPU 卡数、上限、是否专用（return_map=True 时附带 {job_id: gpus}）。"""
    priv, lim = _pool_limit(cfg, pool)
    n, by_jid = _pool_running_gpus(jobs, cfg, priv, unlisted_gpus=unlisted_gpus,
                                   include_local_online=not _jobs_history_complete(jobs))
    return (n, lim, priv, by_jid) if return_map else (n, lim, priv)


def _unlisted_ports(cli: P.Client, cfg: dict, jobs: list[dict], human: Callable[[], None], note: Callable[[str], None] = lambda m: None,
                    gpus_out: dict | None = None, probed_out: set[str] | None = None) -> list[tuple[str, int]]:
    """平台上运行中、看板没登记的作业占的端口（各取一次详情，每次隔几秒）：挑端口时避开。note(文字)：进度写给页面看。
    gpus_out：可选 dict，顺带写入各未登记作业从 roles 读到的 GPU 卡数汇总（零额外平台请求，供 _new_job 复核多卡配额）；
    probed_out：可选 set，记录已调用过 cli.roles 的作业 ID，避免配额复核阶段重复查询同一作业。"""
    known = {str(e["job_id"]) for e in boot().values() if e.get("job_id") not in (None, "")}
    own = {h.get("platform_job") for h in active_hosts() if h.get("platform_job")}
    todo = [j for j in P.unique_jobs(jobs) if _running(j) and P.job_id(j) not in known and j.get("taskName") not in own]
    out = []
    for k, j in enumerate(todo, 1):
        if j.get("id") in (None, ""):
            raise P.PlatformError("运行中的未登记作业缺少 id，没法核对已占用的端口")
        note(f"读第 {k}/{len(todo)} 个未登记作业（{j.get('taskName') or j['id']}）的端口")
        human()
        roles = cli.roles(j["id"])
        for role in roles:
            d = from_detail({"workTaskRoleVOList": [role]})
            node = FB.ext_host(d.get("ip"), cfg)
            out += [(node, int(v)) for v in (d.get("ports") or {}).values() if node and str(v).isdigit()]
        jid = P.job_id(j)
        if probed_out is not None and jid:
            probed_out.add(jid)
        g_sum = _roles_gpu_total(roles)
        if gpus_out is not None and g_sum is not None and jid:
            gpus_out[jid] = g_sum
    return out


def _old_job(r: _Run, cli: P.Client, kind: str, old: dict, ack: Container[str], probe: _Probe, probe_mine: _Probe) -> tuple[dict | None, list[dict], str | None]:
    """关机、换人：核对要停掉的那台。先探一次（按 _need_ack 的规则，在跑、未识别、没探到的要勾过确认），
    再在平台上找到它活跃的作业（停机前严守作业名、资源池、活跃态与端口 22→port 四项一致核验）。
    返回 (作业, 角色, 探到的状态)。关机时连不上、且可靠确认平台上已没有它活跃的作业：作业 None，只在看板上标关机。"""
    if C.is_fleet_worker_managed(old):
        hid = C.fleet_host_id(old) or old["id"]
        st, what = cast("_MineProbe", probe_mine)(hid, borrowed=F.borrowed(old)) if probe_mine is _probe_mine else probe_mine(hid)
    else:
        st, what = probe(old["id"])
    _need_ack(kind, old, st, what, ack, "什么都没动", _lw(old))
    r.human()
    oid = old.get("id")
    boot_rec = boot().get(oid) if oid else None
    roles_by_id: dict[str, list[dict]] = {}
    inv = P.job_inventory(cli, task_name=old["job"], pool_name=old["pool"], max_pages=2, human=r.human, pool_fallback=True)
    mine_off = kind == "off" and old.get("mine")
    exact = inv.exact(task_name=old["job"], pool_name=old["pool"])
    active = [j for j in exact if _job_active(j)]
    if active:
        oj, roles, why, _ = _match_job(cli, active, old, r.human, roles_by_id=roles_by_id)
        if oj is not None:
            if mine_off and _roles_state(roles)[0] == "terminal":
                raise P.PlatformError(i18n.t("admin.fleet_off_conflict"))
            return oj, roles, st
        if inv.history_complete:
            raise P.PlatformError(f"{why}；什么都没动")
    known_id, id_bound, conflict = _bound_known_id(old, boot_rec)
    if mine_off and conflict:
        raise P.PlatformError(i18n.t("admin.fleet_off_conflict"))
    terminal = False
    if known_id is not None and id_bound:
        ev = _job_evidence(cli, old, boot_rec=boot_rec, inventory=inv, roles_by_id=roles_by_id, human=r.human)
        if ev.state == "active" and ev.identity_ok and ev.row is not None:
            if mine_off and _row_confirmed_stopped(ev.row):
                raise P.PlatformError(i18n.t("admin.fleet_off_conflict"))
            if P.roles_port_ok(ev.roles, old["port"]):
                return ev.row, ev.roles, st
            raise P.PlatformError(f"作业 {ev.job_id} 未核实端口映射 22→{old['port']}，拒绝停机；什么都没动")
        terminal = ev.state == "terminal" and ev.identity_ok
        if ev.source in ("conflict", "roles_unknown"):
            raise P.PlatformError(f"{ev.reason}；什么都没动")
    if not inv.history_complete:
        raise _TruncatedJobs(old["job"])
    if not terminal and any(_row_status_ambiguous(x) for x in exact):
        raise P.PlatformError(f"{old['job']} 存在未知或状态证据不足的列表行，暂缓判定已停；什么都没动")
    if kind == "off" and st == "down":
        return None, [], st
    raise P.PlatformError(f"平台上没有运行中的 {old['job']}（{old['pool']}）；什么都没动"
                          + ("：连不上的服务器先点「关机」（平台上已没有它的作业时直接删掉登记），再在这个池点「+ 开新的」" if st == "down" and kind in ("swap", "move") else ""))


def _new_job(r: _Run, cli: P.Client, cfg: dict, old: dict | None, oj: dict | None, prev: dict | None, pool: str | None, name: str, tcp: _TCP,
             *, kind: str = "swap", spec: str | None = None, gpus: int | None = None) -> dict:
    """换人、换节点、开机：拼好要提交的新作业并逐项核对（不提交）。模板：换人/换节点克隆旧作业，开机用这个池的模板作业；
    数配额、定作业名（同名在跑就加后缀）、挑端口（接替的那台的端口优先，没登记的运行中作业占的也避开）、核对规格与卡数、挂载卷、镜像。
    返回 {job 作业名, pool, port, c 克隆配置, nodes 池的节点, spec, spec_name, gpus, note 核对步骤的说明}；有一项不对就抛错，什么都没动。"""
    pl = prev["pool"] if prev else cast(str, pool)
    if old:
        r.human()
        base = cli.clone(cast(dict, oj)["id"])
        if not base or not P.clone_port_ok(base, old["port"]):
            raise P.PlatformError(f"克隆出的配置端口不是 22→{old['port']}（作业 {cast(dict, oj)['id']}）；什么都没动")
    else:
        base = FB.ref(pl)[1]                                      # 开新的：这个池最近一份克隆配置（含关机删了登记的那台留下的）
        if base is None:
            raise P.PlatformError(f"开机参数里没有 {pl} 的克隆配置做模板：先与平台核对；什么都没动")
    orig_spec = FB.summary(base)["spec"]
    orig_gpus = FB.gpus_of_clone(base)
    req_gpus = FB.parse_gpus(gpus)
    spec = (spec or "").strip() or None
    if kind == "move":
        if not spec:
            raise P.PlatformError("换节点要选目标规格；什么都没动")
        if orig_spec and spec == orig_spec:
            raise P.PlatformError("目标规格与当前规格相同：原地重启请用「续租」；什么都没动")
    target_spec = spec or orig_spec
    pp = FB.people(cfg).get(name) or {}
    r.human()
    inv = P.job_inventory(cli, max_pages=3, human=r.human)
    jobs = inv.rows
    # 与 compose / preview 完全同源地核算提交后的总卡数（覆盖多 role 模板下每个 role 写入 allocatedQuantity 的场景）
    final_gpus = FB.gpus_of_clone(FB.compose(base, "tmp", None, None, P.PORTS[0], spec=target_spec,
                                             gpus=req_gpus if kind == "open" else None))
    n, lim, priv, by_jid = _quota(inv, cfg, pl, return_map=True)
    old_gpus = (by_jid.get(P.job_id(oj) or "") if oj else None) or (orig_gpus if old else 0)
    after = max(0, n - (old_gpus if old else 0)) + final_gpus
    if lim is not None and after > lim:
        raise P.PlatformError(f"{'专用' if priv else '公用'}池运行中 {n} 卡（上限 {lim} 卡），再开 {final_gpus} 卡会超（开完 {after} 卡）；什么都没动")
    running = [j["taskName"] for j in P.unique_jobs(jobs) if j.get("taskName") and _job_active(j) and (not oj or P.job_id(j) != P.job_id(oj))]
    job = FB.job_name(name, FB.taken_jobs(cfg, old["job"] if old else None, running))
    nodes = FB.pool_nodes(cfg, pl)
    unlisted_gpus: dict[str, int] = {}
    probed_ids: set[str] = set()
    used = FB.used_ports(cfg, _unlisted_ports(cli, cfg, jobs, r.human, lambda m: r.mark("run", m),
                                              gpus_out=unlisted_gpus, probed_out=probed_ids))
    quota_notes: list[str] = []
    if lim is not None:
        _enforce_pool_quota(cli, cfg, pl, final_gpus, jobs=inv,
                            old_jid=oj.get("id") if (old and oj) else None,
                            old_fallback_gpus=orig_gpus if old else 0,
                            unlisted_gpus=unlisted_gpus, probed_ids=probed_ids,
                            human=r.human, suffix="；什么都没动", note_out=quota_notes)
    port, why = FB.pick_port(cfg, nodes, used, int(prev["port"]) if prev else FB.back_port(cfg, pl, name), [(old["ssh"], old["port"])] if old else [], tcp,
                             what="原端口" if prev else "上次的端口")
    img, cmd, _ = FB.settings_of(pp)
    c = FB.compose(base, job, img, cmd, port, spec=target_spec, gpus=req_gpus if kind == "open" else None)
    same_spec = bool(orig_spec and target_spec == orig_spec)
    checks = FB.check(cli, c, r.human, freed=bool(old and same_spec), freed_gpus=orig_gpus if (old and same_spec) else 0)
    bad = [x for x in checks if x["ok"] is False]
    if bad:
        raise P.PlatformError("；".join(f"{x['item']}：{x['note']}" for x in bad) + "；什么都没动")
    sp_chk = next((x for x in checks if x["item"] == "规格"), None)
    sp_note = sp_chk["note"] if sp_chk and sp_chk.get("ok") is True else None
    sp_label = sp_note.split("，", 1)[0] if sp_note and "，" in sp_note else FB.spec_name(FB.pool_specs(pl), target_spec)
    final_gpus = FB.summary(c)["gpus"]
    return {"job": job, "pool": pl, "port": port, "c": c, "nodes": nodes, "spec": target_spec, "spec_name": sp_label, "gpus": final_gpus,
            "note": f"开 {name}" + (f"（作业名 {job}）" if job != name else "") + f"：{FB.summary(c)['image']}"
            + (f"，规格 {sp_label}" if sp_label else "") + (f"，{final_gpus} 卡" if final_gpus and final_gpus > 1 else "") + f"，端口 {port}（{why}）"
            + (f"（{'；'.join(quota_notes)}）" if quota_notes else "")}


def _clear_host_probe_cache(hid: str) -> None:
    from .state import clear_host_probe_cache
    clear_host_probe_cache(hid, now=UT.now())


def _mark_off(hosts: dict, old: dict, oj: dict | None, t1: float, *, drop: bool = True) -> None:
    """旧作业已停（或平台上已没有它）：自用主机在主机清单里标成已归还（看板不再连它、不起 worker，之后可在别处开回来）；
    组内服务器关机（drop）时删掉登记（_drop，#632）；换人、换节点先留着登记（_adopt 要在原块上改 holder），新服务器没登记上就出错时 run_swap 再删。记 fleet_off。"""
    sid = old["id"]
    # 上次核对存的运行中作业里删掉它：预览（taken_jobs）不再当它的名字占着。停了的按作业 id；平台上已没有它（oj 为空）的，
    # _old_job 刚读的列表里这个池已没有这个名字在运行，存着的同名同池的行都是过时的
    gone = (lambda x: P.job_id(x) == P.job_id(oj)) if oj else (lambda x: x.get("name") == old["job"] and x.get("pool") == old["pool"])
    F.edit_state("platform.json", lambda d: d.get("running") is not None and d.update(running=[x for x in d["running"] if not gone(x)]))
    if drop and not old.get("mine"):
        _drop(hosts, old, {"t": round(t1), "holder": old["holder"]}, oj)
    else:
        # 自用归还和换人、换节点都可能让当前作业绑定消失。
        handoff_registered_fallbacks([old])
        if old.get("mine"):
            hosts["return_mine"](sid)
        if drop:
            _forget_id(sid)
        else:
            if old.get("mine"):
                _forget_recover_slot(sid, keep_unresolved=True)
            _clear_host_probe_cache(sid)
    F._event("fleet_off", sid, f"{old['holder']}（{sid}）关机：" + (f"{_created(oj)} 创建的作业已停" if oj else "平台上已没有它的作业")
             + ("，自用主机已标成归还" if old.get("mine") else "，已从清单删掉登记" if drop else ""), t1, old["holder"])


def _drop(hosts: dict, s: dict, rec: dict, oj: dict | None = None) -> None:
    """组内服务器关了机就删掉登记（#632，维护者 12-04 定：不收起、不留关机的卡）：boot.json 这一台记 dropped
    （rec 的关机时刻 t 与当时的使用人 holder，加端口、池与 ssh 目标：开新的时 fleetboot.back_port 沿用端口，fleetboot.ext_host 换算节点地址），
    开机参数留着当池的模板作业与新的人默认；再从主机清单删掉 [[fleet.servers]] 这一块（hosts["remove"]，即 config.remove_fleet_server）。
    先记 pending 再删、删成了才去掉：删块出错时这次报错，主看板下一轮 finish_drops 再删。"""
    handoff_registered_fallbacks([s])
    F.edit_state("boot.json", lambda b: _mark_dropped(b, s, rec, oj, pending=True))
    hosts["remove"](s["id"])
    _forget_id(s["id"])
    F.edit_state("boot.json", lambda b: _unpend(b, s["id"]))


def _forget_id(sid: str) -> None:
    """这台已归还或从清单删掉了（关机删登记、换人换节点换了 id）：本机按它的 id 记的平台操作状态一并去掉——自动续租与自动拉起的豁免、提醒与冷却（仅跨池未决提交转入 detached），
    预备续租的进度（renew.json），上次平台核对里这台的 stopped 与提示（_clear_stopped，#640）。之后同一个 id 开回来（可能是别人、新作业）从头算，不沿用上一台的「本期不续」「不自动拉起」「预备续租」（#632）。
    使用记录（hours、series）、事件与审计不动；共享盘上这台目录下的临时指令与队列在开回来时清（run_swap 按 conn["reused"]）。"""
    if F.state_file("auto_renew.json").exists():
        F.edit_state("auto_renew.json", lambda d: [v.pop(sid, None) for v in d.values() if isinstance(v, dict)])
    _forget_recover_slot(sid, keep_unresolved=False)
    R.forget(sid)
    _clear_stopped(sid)
    _clear_host_probe_cache(sid)


def _forget_recover_slot(sid: str, *, keep_unresolved: bool) -> None:
    """跨池未决提交转入 detached。仅在接管或复用槽位时保留其余未决提交的熔断。"""
    def forget(d: dict) -> None:
        # 源机生命周期结束，目标池提交仍独立占卡和端口，不能跟随旧登记删除或绑定到复用的 ID。
        tried = d.get("tried") or {}
        tr = tried.get(sid)
        if tr and _pending_fallback(tr):
            _normalize_fallback(tr)
            d.setdefault("detached", {})[tr.get("attempt_id") or sid] = tried.pop(sid)
        elif not keep_unresolved or not _is_unresolved_submit(tr):
            tried.pop(sid, None)
        for key, records in d.items():
            if key not in ("detached", "tried") and isinstance(records, dict):
                records.pop(sid, None)

    if F.state_file("auto_recover.json").exists():
        F.edit_state("auto_recover.json", forget, strict=True)


def _mark_dropped(b: dict, s: dict, rec: dict, oj: dict | None = None, *, pending: bool) -> None:
    e = b.setdefault(s["id"], {})
    e.pop("off", None)
    e.update(dropped={**rec, "port": int(s.get("port") or 0), "pool": s.get("pool"), "ssh": s.get("ssh"), **({"pending": True} if pending else {})},
             **({"job_id": oj.get("id"), "job": s["job"]} if oj else {}))


def _unpend(b: dict, sid: str) -> None:
    ((b.get(sid) or {}).get("dropped") or {}).pop("pending", None)


def drop_pending(e: dict | None) -> bool:
    """这一台在看板上关了机、登记还没删成（dropped.pending）：自动续租与自动拉起的候选（_active_slots）不算它，finish_drops 下一轮再删。"""
    return bool(((e or {}).get("dropped") or {}).get("pending"))


def finish_drops() -> list[str]:
    """关了机、登记还没删成的（_drop 删块那步出错，或 #632 迁移刚换上的），主看板每轮再删一次；删成了去掉 pending（#632）。
    只认 pending：之后手工重新登记同一个 id 的不动。有平台操作在做时这轮不动。返回给服务日志的话；删不成的照旧抛出，下一轮再试。"""
    if op().get("active"):
        return []
    todo = [sid for sid, e in boot().items() if drop_pending(e)]
    if not todo:
        return []
    reg = {x["id"]: x for x in (F.conf() or {"servers": []})["servers"]}
    bmap = boot()
    out = []
    for sid in todo:
        if sid in reg:
            rec = bmap.get(sid) or {}
            drop_rec = rec.get("dropped")
            if not isinstance(drop_rec, dict) or not drop_pending(rec):
                continue
            cur_s = reg[sid]
            # 防止同 SID 被重新登记为新生命周期后被旧 pending 误删（#1098）
            if (drop_rec.get("pool") and cur_s.get("pool") and drop_rec["pool"] != cur_s["pool"]) or (
                drop_rec.get("holder") and cur_s.get("holder") and drop_rec["holder"] != cur_s["holder"]
            ):
                F.edit_state("boot.json", lambda b, k=sid: _unpend(b, k))
                continue
            # 旧版可能在写入待删标记后中断。仅同一登记可用标记前的作业详情补交接。
            if all(drop_rec.get(k) == cur_s.get(k) for k in ("pool", "holder", "ssh", "port")):
                handoff_registered_fallbacks([cur_s], boots={sid: {k: v for k, v in rec.items() if k != "dropped"}})
            C.remove_fleet_server(sid)
            out.append(f"{reg[sid].get('holder')}（{sid}）已关机，从清单删掉登记")
        _forget_id(sid)
        F.edit_state("boot.json", lambda b, k=sid: _unpend(b, k))
    return out


def migrate_off(t: float | None = None) -> None:
    """可删（#632 迁移）：部署后主看板的组内探测线程跑过一轮就删，最晚 2026-12-18（连同 serve.Fleet.tick 里调它的那一行）。
    #632 之前关机只在 boot.json 记 off、登记留着：把 off 换成 dropped（端口、池、ssh 取登记，已不在清单里的取开机参数；还登记着的记 pending），
    删登记交给紧接着的 finish_drops（删不成下一轮再删）。只认旧键 off，换完不再触发；有平台操作在做时这轮不动。"""
    if op().get("active") or not any(isinstance(e.get("off"), dict) for e in boot().values()):
        return
    reg = {x["id"]: x for x in (F.conf() or {"servers": []})["servers"]}
    now = round(time.time() if t is None else t)

    def upd(b: dict[str, Any]) -> None:
        for sid, e in b.items():
            if isinstance(o := e.get("off"), dict):
                s = reg.get(sid) or {"id": sid, "pool": e.get("pool"), "port": (e.get("ports") or {}).get("22") or 0}
                _mark_dropped(b, s, {"t": o.get("t") or now, "holder": o.get("holder") or e.get("holder")}, pending=sid in reg)
    F.edit_state("boot.json", upd)


def _adopt(cli: P.Client, cfg: dict, kind: str, prev: dict | None, roles: list[dict], plan: dict, nj: dict, name: str, hosts: dict, t1: float, to_me: bool, *,
           merged_from: Sequence[str] | None = None, target_gpus: int | None = None, fallback_reason: str | None = None,
           on_adopted: Callable[[str], None] | None = None) -> tuple[dict, dict]:
    """新作业已在运行：读它的详情定下 ssh 目标与端口、这台的 id，改主机清单（换人改 holder，开新的加一块；换给自己就把这台移成自用主机），
    写开机参数，记 fleet_boot，连接信息写进 op.json。返回 (新服务器, 连接信息)。"""
    pl = plan["pool"]
    d = from_detail({"workTaskRoleVOList": cli.roles(nj["id"]), "poolName": pl, "createTime": nj.get("createTime")})
    prev_ip = None                                 # 接替的那台原来的内网 IP：新作业在同一台上就照用它的 ssh 目标
    if prev:
        prev_ip = (roles[0].get("ipAddress") if roles else None) or (boot().get(prev["id"]) or {}).get("ip")
    node = FB.ext_host(d.get("ip"), cfg) or (prev["ssh"] if prev and d.get("ip") and d.get("ip") == prev_ip else None) \
        or (plan["nodes"][0] if len(plan["nodes"]) == 1 and (not d.get("ip") or not prev_ip or d.get("ip") == prev_ip) else None)
    if not node:
        raise P.PlatformError(f"新作业在 {d.get('ip')} 上，不知道本机怎么连它：在主机清单里登记这一台")
    nport = int((d.get("ports") or {}).get("22") or plan["port"])
    nsid = next((x["id"] for x in cfg["servers"] if x["ssh"] == node and int(x["port"]) == nport), None) or FB.sid_of(node, nport)
    fleet_ids, job = {x["id"] for x in cfg["servers"]}, plan["job"]
    if nsid in fleet_ids and (not prev or nsid != prev["id"]):
        handoff_registered_fallbacks(s for s in cfg["servers"] if s["id"] == nsid)
    if to_me:                                      # 换给自己 / 自用主机换节点：组内服务器里这台去掉，主机清单加一台自用主机
        if prev and not prev.get("mine") and prev["id"] in fleet_ids:
            hosts["remove"](prev["id"])
            _forget_id(prev["id"])
        if nsid in fleet_ids and (not prev or nsid != prev["id"]):
            hosts["remove"](nsid)
        nsid = hosts["add_mine"](nsid, job, node, nport, pl, f"{nsid}（自用）", name)
    elif prev and prev["id"] == nsid:
        if (prev["holder"], prev["job"]) != (name, job):
            hosts["holder"](nsid, name, job)
    else:
        if nsid in fleet_ids:
            hosts["holder"](nsid, name, job)
        else:
            hosts["add"](nsid, name, node, nport, pl, job)
        if prev and not prev.get("mine"):
            hosts["remove"](prev["id"])
            _forget_id(prev["id"])
    new = {"id": nsid, "holder": name, "job": job, "ssh": node, "port": nport, "pool": pl}

    reused = []                                    # 开新的落回关机删掉的那台的 ssh 与端口：同一个 id 重新登记（上一任可能是别人）

    def upd(b: dict[str, Any]) -> str | None:
        if prev and prev["id"] != nsid:
            b.pop(prev["id"], None)
        x = b.setdefault(nsid, {})
        previous = P.job_id({"id": x.get("job_id")})
        if d0 := x.pop("dropped", None):
            reused.append(d0.get("holder"))
        x.update(d, holder=name, job=job, job_id=nj.get("id"), created=nj.get("createTime"), clone=plan["c"], clone_job=nj.get("id"),
                 clone_t=round(t1), src={"swap": "换人", "move": "换节点", "open": "开机", "merge": "合并多卡"}[kind], t=round(t1))
        return previous
    previous = F.edit_state("boot.json", upd)
    if on_adopted is not None:
        on_adopted(nsid)
    if reused or previous != P.job_id(nj):
        _forget_recover_slot(nsid, keep_unresolved=True)
    if kind == "open":
        FG.refresh_source_job_id(dict(new, mine=to_me), P.job_id(nj), old_jid=previous, now=t1)
    if not to_me:
        F.sync_started(nsid, parse_time(nj.get("createTime")) or t1)
    _clear_stopped(nsid)
    _clear_host_probe_cache(nsid)
    actual_gpus = FB.summary(plan["c"])["gpus"]
    if kind == "merge":
        from_txt = "、".join(merged_from or ([prev["id"]] if prev else []))
        if fallback_reason:
            msg = f"{name}（{nsid}）合并多卡保底：目标 {target_gpus or actual_gpus} 卡竞争被拒，已抢回 {actual_gpus} 卡单机（原 {from_txt}，{_created(nj)} 创建）"
        else:
            msg = f"{name}（{nsid}）合并多卡：由 {from_txt} 合并为 {actual_gpus} 卡（新作业 {_created(nj)} 创建）"
        F._event("fleet_merge", nsid, msg + (f"，作业名 {job}" if job != name else "") + ("，接成自用主机" if to_me else ""), t1, name)
    elif kind == "move":
        was = f"，原节点 {prev['id']}" if prev and prev["id"] != nsid else ""
        msg = f"{name}（{nsid}）换节点：新作业 {_created(nj)} 创建{was}"
        F._event("fleet_boot", nsid, msg + (f"，作业名 {job}" if job != name else "") + ("，接成自用主机" if to_me else ""), t1, name)
    else:
        was = f"，接替 {prev['holder']}（{prev['id']}）" if prev and (prev["holder"] != name or prev["id"] != nsid) else ""
        msg = f"{name}（{nsid}）开机：新作业 {_created(nj)} 创建{was}"
        F._event("fleet_boot", nsid, msg + (f"，作业名 {job}" if job != name else "") + ("，接成自用主机" if to_me else ""), t1, name)
    conn = {"sid": nsid, "holder": name, "cmd": f"ssh -p {nport} {node}", "image": FB.summary(plan["c"])["image"],
            "spec": plan.get("spec_name") or FB.summary(plan["c"])["spec"], "gpus": actual_gpus,
            "mine": to_me, "reused": bool(reused)}
    if kind == "merge":
        conn["merged_from"] = list(merged_from or [])
        conn["target_gpus"] = int(target_gpus or actual_gpus)
        conn["fallback_single_used"] = bool(fallback_reason)
        if fallback_reason:
            conn["fallback_reason"] = fallback_reason
    F.edit_state("op.json", lambda st: st.update(conn=conn))
    return new, conn


def _mine_host_spec(hid: str, tgt: dict) -> dict:
    """接成自用主机后的主机配置（含 worker_home 与 python）：优先从主机清单读，测试打桩未改清单时照模板补齐。"""
    found = next((h for h in C.active_hosts() if str(h["id"]) == hid), None)
    if found is not None:
        return found
    tpl = C._guest_tpl(C.all_hosts())
    return C.host_defaults({**{k: tpl[k] for k in ("python", "data_root", "worker_home", "ka_bin") if k in tpl}, **tgt})


def _reset_member_host(new: dict, conn: dict, kind: str, ovr_fn: _Clear, ovr_run: _RunSSH | None) -> None:
    from . import overview as O
    from .users import member_allowed_projects, people_of, person_account
    if kind == "swap" or conn.get("reused"):    # 换人、开回关机删掉的同一个 id：前任留在这台目录下的队列与临时指令清掉，只留新使用人的
        acct = person_account(new.get("holder"), people_of())
        q_pol = {"keep_projects": member_allowed_projects(acct), "rm_sched": True}
        mine_h = _mine_host_spec(new["id"], new)
        ovr_fn(new["id"], home=mine_h["worker_home"], borrow_only=not conn.get("reused"), target=mine_h, ssh_fn=ovr_run, clear_queues=q_pol)
    O.clear_sent(new["id"])
    O.clear_relaunch(new["id"])


def run_swap(cfg: dict, cli: P.Client | None, ids: Sequence[str] = (), kind: str = "swap", person: str | None = None,
             pool: str | None = None, spec: str | None = None, gpus: int | None = None, ack: Container[str] = (), password: Callable[[str], str] = P.password,
             pace: float = 3, poll: float = 20, fast: float = FAST_STOP_POLL_S, wait_s: float = 900, ssh_poll: float = 30, ssh_wait_s: float = 900,
             probe: _Probe = _probe, probe_mine: _Probe = _probe_mine, ssh_fn: F.SSH | None = None, forget_fn: Callable[[dict], None] | None = None,
             tcp: _TCP | None = None, hosts: _HostEdits | None = None, t: float | None = None,
             account: str | None = None, clear_ovr: _Clear | None = None, client_factory: Callable[[str], P.Client] | None = None) -> None:
    """后台线程：关机（off）、换人（swap：同一个池，停旧作业后立刻开新的，沿用端口，可选换规格）、
    换节点（move：同人同池，停旧作业后立刻按新规格开新的，端口按现有规则挑）、开机（open：在一个池开新的，可选规格；关了机的已删掉登记，#632）。
    登录 → 核对（_old_job：探旧服务器、在平台上找到旧作业；_new_job：拼好新作业并逐项核对），有一项不对就什么都不动 →
    停旧前预采基线（swap/move）→ 停旧作业（stop_job）→ 关机立即记归还或删登记，换人、换节点等提交回执后再记旧机停机；
    0 休眠直发新作业（遇释放同步延迟容量拒绝在短窗内乐观重试）、等运行（submit_job）→ 登记新服务器（_adopt）→ 等 ssh、开保活 → 给出连接命令。出错停在那一步，不自动重试。
    旧服务器可以是自用主机：worker 有任务在跑就拒绝（先在主机页暂停队列），停了作业后标成已归还；
    新的使用人是自己时（或自用主机换节点），开好的服务器接成自用主机（也先开保活，worker 由看板下一轮采集拉起），并清掉同 id 遗留的借用指令（guest、target=borrow 的 deadline）。
    关机时连不上、平台上也没有它运行中的作业：直接删掉登记。换人、换节点停了旧作业、新服务器还没登记上就出错时，旧的那台也删掉登记（_drop）。
    hosts：改主机清单的函数（holder、add、remove 管组内服务器，add_mine、return_mine 管自用主机），测试替换用。"""
    ssh_fn, forget_fn, tcp = ssh_fn or F.ssh, forget_fn or F.forget, tcp or FB.tcp_open
    ovr_run = (lambda h, cmd: ssh_fn(h, cmd)[:2]) if ssh_fn is not F.ssh else None
    ovr_fn = clear_ovr or clear_overrides
    hosts = hosts or _host_edits(time.time)
    srv = {x["id"]: x for x in FB.slots(cfg)}
    sid0 = ids[0] if ids else None
    old = srv[sid0] if sid0 and kind in ("off", "swap", "move") else None      # 要停掉的服务器
    prev = old                                                                 # 新作业接替的服务器（换人/换节点：旧服务器；开机开的是新的）
    key = sid0 or "new"                                                        # op.json 里这一台进度的键
    name = old["holder"] if kind == "move" and old else (person or (prev or {}).get("holder"))
    if name and kind != "off":
        name = FB.roster_name(F.registered_people(), name) or name
    r = _Run(pace)
    stopped, touched, adopted_sids = False, [], set()                          # 旧作业停了；_adopt 已改过主机清单或已完成 boot.json 接管（沿用同 id 同持有人时 touched 可能为空）

    def track(f: Callable[[Unpack[_Args]], _T]) -> Callable[[Unpack[_Args]], _T]:
        def g(*a: Unpack[_Args]) -> _T:
            out = f(*a)
            touched.append(f)
            return out
        return g
    try:
        _check_hosted_fleet(cfg, ids, kind)
        platform_conf(cfg)
        cli = login(r, cli, cfg, password=password, client_factory=client_factory, account=account)
        notes, oj, roles, plan = [], None, [], None
        if old:
            oj, roles, st = _old_job(r, cli, kind, old, ack, probe, probe_mine)
            if oj is None:
                r.step(f"{old['job']} ({old['pool']}) · {i18n.t('admin.fleet_off_absent')}")
                _mark_off(hosts, old, None, time.time() if t is None else t)
                r.done(i18n.t("admin.fleet_off_returned" if old.get("mine") else "admin.fleet_off_removed"))
                return
            notes.append(f"{old['holder']}：{_created(oj)} 创建，现在{F.NAMES.get(st, '没探到')}")
        to_me = False
        if kind != "off":
            if kind == "move":
                to_me = bool(cast(dict, old).get("mine"))
            else:
                actor, error = person_of(account)
                if error:
                    raise P.PlatformError(error)
                to_me = bool(name and actor and name.casefold() == actor.casefold())
                if to_me:
                    name = actor
            plan = _new_job(r, cli, cfg, old, oj, prev, pool, cast(str, name), tcp, kind=kind, spec=spec, gpus=gpus)
            notes.append(plan["note"])
        r.step("；".join(notes))
        before_inv: P.JobInventory | None = None
        if old:
            if kind in ("swap", "move"):
                # 停旧前提前采样新作业名/目标池基线，停机确认后 0 休眠直发新作业（#1507）
                r.human()
                before_inv = _snapshot_before_submit(r, cli, cast(dict, plan)["job"], cast(dict, plan)["pool"])
            stop_job(r, cli, key, cast(dict, oj), old["job"], wait_s, fast, pool=old["pool"], record_stopped=kind == "off")
            stopped = True
            t_stop = time.time() if t is None else t
            if kind == "off":
                _mark_off(hosts, old, oj, t_stop)
                r.done("已停；自用主机已标成归还，看板不再连它" if old.get("mine") else "已停；已从清单删掉登记（开机参数、事件与用量留着）")
                _operation_receipt(account, i18n.notice("shutdown", severity="info", holder=old['holder'], id=sid0))
                return
            mark_off = partial(_mark_off, hosts, old, oj, t_stop, drop=False)
        else:
            mark_off = None
            r.human()
        # 关机分支已返回，开机、换人和换节点都已完成新作业核对。
        with _stopped_handoff(r, key, oj, mark_off) as (stopped_ids, submitted):
            nj = submit_job(
                r, cli, key, cast(dict, plan)["c"], cast(dict, plan)["job"], cast(dict, plan)["pool"], wait_s, poll,
                old_jid=P.job_id(oj) if oj else None, port=cast(dict, plan)["port"],
                before_inv=before_inv, stopped_ids=stopped_ids, on_submitted=submitted,
                retry_capacity_s=min(wait_s, FAST_CAPACITY_RETRY_S) if stopped_ids else 0.0,
            )
        r.human()
        new, conn = _adopt(
            cli, cfg, kind, prev, roles, cast(dict, plan), nj, cast(str, name),
            {**hosts, **{k: track(hosts[k]) for k in ("holder", "add", "add_mine", "remove")}},
            time.time() if t is None else t, to_me, on_adopted=adopted_sids.add,
        )
        r.step(f"{_created(nj)} 创建，{new['id']}" + ("（自用主机）" if conn["mine"] else ""))
        if old and conn.get("mine"):
            synced_pids = _sync_mine_compute_host(
                cfg, old, new["id"], by="平台操作", reason="换节点" if kind == "move" else "换人",
                now=board_now() if t is None else t,
            )
            if synced_pids:
                r.step(f"已同步更新项目可用算力：{'、'.join(synced_pids)}")
        # 接成自用主机的用 fleetboot.mine 里那一项（与续租同口径）：它带着拉起 worker 用的那份 known_hosts。
        # forget 删掉里面这个 host:port 的旧条目（同一 ssh 与端口开回来时旧容器的密钥还在，accept-new 会拒连），
        # 等 ssh 的那次连接把新密钥记回那份（#109：记进状态目录的话，worker 复用长连接不核对，实验会话裸 ssh 被拒）
        tgt = next((s for s in FB.mine(cfg) if s["id"] == new["id"]), new) if conn["mine"] else new
        ovr_cleared, ovr_msg, mine_h = False, "", None
        if conn["mine"]:
            mine_h = _mine_host_spec(new["id"], tgt)
            ovr_cleared, ovr_msg = ovr_fn(new["id"], home=mine_h["worker_home"], borrow_only=not conn.get("reused"), skip={new["id"]}, ssh_fn=ovr_run)
        forget_fn(tgt)
        note = keepalive(tgt, cfg, ssh_fn, ssh_poll, ssh_wait_s)
        _srv(key, ka=True)
        if conn["mine"]:
            if not ovr_cleared:
                ovr_cleared, ovr_msg = ovr_fn(new["id"], home=cast(dict, mine_h)["worker_home"], borrow_only=not conn.get("reused"), target=mine_h, ssh_fn=ovr_run)
            if ovr_cleared and ovr_msg.startswith("已清"):
                note += f"；{ovr_msg}"
                log(f"接成自用主机 {new['id']}：{ovr_msg}")
            elif not ovr_cleared:
                log(f"接成自用主机 {new['id']}：未能清理遗留借用指令：{ovr_msg}")
            note += "；看板下一轮采集时拉起 worker"
        else:
            _probe(new["id"], suppress_up=True) if probe is _probe else probe(new["id"])
            _reset_member_host(new, conn, kind, ovr_fn, ovr_run)
        _mark_op_done_host(new["id"], board_now() if t is None else t)
        r.done(note)
        _operation_receipt(account, i18n.notice("power", severity="info", name=name, id=new['id'], action=i18n.notice("op_move" if kind == "move" else "op_open"), command=conn['cmd']))
    except Exception as x:  # noqa: BLE001 — 停在出错的那一步，页面写明这一台此刻的状态
        if stopped and not touched and not adopted_sids and kind in ("swap", "move") and not cast(dict, old).get("mine"):
            try:                                     # 旧作业停了、主机清单还没被 _adopt 动过：旧的那台与关机一样删掉登记，要接着开就在池里「+ 开新的」（#632）
                _drop(hosts, cast(dict, old), {"t": round(time.time() if t is None else t), "holder": cast(dict, old)["holder"]}, oj)  # pyright: ignore[reportUnboundVariable]  只有已获得旧作业并成功停机才会设置 stopped
            except Exception as y:  # noqa: BLE001 — 删登记没成只记下，原来的错照常报
                log(f"{OP_NAMES[kind]} {sid0} 停下后没删成登记：{y!r}")
        note = _note(kind, old, name, op().get("servers", {}).get(key, {}))
        r.fail(x, note)
        _operation_receipt(account, i18n.notice("power_fail", name=name or key, action=i18n.notice("op_" + kind), reason=x))


# ---------- 同物理节点多台单卡一键极速合并为多卡机（#1508） ----------
def _merge_slot_spec(sid: str, boots: Mapping[str, Any]) -> str | None:
    """从 boot.json 读取服务器所在的物理节点规格 specificationId（缺则返回 None）。"""
    rec = boots.get(sid)
    if not isinstance(rec, dict):
        return None
    clone = rec.get("clone")
    if isinstance(clone, dict) and clone:
        sp = FB.summary(clone).get("spec")
        if sp not in (None, ""):
            return str(sp)
    raw = rec.get("spec")
    return str(raw).strip() if raw not in (None, "") and str(raw).strip() else None


def _merge_source_status(s: dict, snap_by_id: dict[str, dict], gpus: int, ack_set: set[str]) -> dict[str, Any]:
    """构建合并预览中单台旧机的只读状态与确认要求（复用 worker_probe_state / _probe_sample / _risk）。"""
    sid = str(s["id"])
    worker_side = C.is_fleet_worker_managed(s)
    if worker_side:
        hid = C.fleet_host_id(s) or sid
        e = snap_by_id.get(hid)
        st, what = _worker_load(e, borrowed=F.borrowed(s)) if e is not None else (None, "没探到")
        lw = (e.get("lw") if isinstance(e, dict) else None) or _lw(s)
    else:
        st, what = _probe_sample(sid, None)
        lw = _lw(s)
    blocked = bool(C.is_scm_slot(s) and st == "job")
    risk = (f"worker 还有任务在跑（{what}）：先在主机页暂停队列" if blocked else _risk(s, st, what, lw, kind="merge"))
    need_ack = bool(risk and not blocked)
    return {
        "id": sid,
        "holder": s["holder"],
        "label": s["label"] if s.get("mine") else s["holder"],
        "job": s["job"],
        "port": int(s["port"]),
        "mine": bool(s.get("mine")),
        "gpus": gpus,
        "state": st,
        "work": what,
        "lw": lw,
        "blocked": blocked,
        "need_ack": need_ack,
        "acked": bool(not need_ack or sid in ack_set),
        "risk": risk,
    }


def _merge_validate_local(cfg: dict, ids: Sequence[str], *, person: str | None = None,
                          account: str | None = None) -> dict[str, Any]:
    """合并多卡本地硬约束唯一核验（merge_preview / _check_start / run_merge 共用，#1508）。"""
    clean_ids = list(dict.fromkeys(str(x).strip() for x in (ids or []) if str(x).strip()))
    if len(clean_ids) < 2:
        raise P.PlatformError("合并多卡至少需要选择 2 台服务器")
    known = {x["id"]: x for x in FB.slots(cfg)}
    missing = [i for i in clean_ids if i not in known]
    if missing:
        raise P.PlatformError(f"组内服务器里没有 {missing[0]}")
    for sid in clean_ids:
        gt = FG.grab_active_for(sid)
        if gt is not None:
            raise P.PlatformError(
                f"{sid} 正在执行自动抢卡或待善后（任务 {gt['id']}，状态 {gt.get('status')}），请先完成抢卡或善后再合并多卡"
            )
    lent = [s["id"] for s in (cfg.get("servers") or []) if s["id"] in clean_ids and F.borrowed(s)]
    if lent:
        raise P.PlatformError(f"{'、'.join(lent)} 正借来在用：先在它的「借用」里还掉，再合并多卡")
    _check_hosted_fleet(cfg, clean_ids, "merge")
    selected = [known[i] for i in clean_ids]
    _require_recovered(selected)
    pools = {str(s["pool"]) for s in selected}
    if len(pools) != 1:
        raise P.PlatformError("只能合并同一资源池内的服务器")
    pool = next(iter(pools))
    boots = boot()
    specs_by_id = {sid: _merge_slot_spec(sid, boots) for sid in clean_ids}
    no_spec = [sid for sid, sp in specs_by_id.items() if not sp]
    if no_spec:
        raise P.PlatformError(f"{'、'.join(no_spec)} 缺少物理节点规格信息，请先执行「与平台核对」")
    if len(set(specs_by_id.values())) != 1:
        raise P.PlatformError("所选服务器不在同一物理节点规格，无法合并为多卡机")
    spec = cast(str, specs_by_id[clean_ids[0]])
    base_clone = next(
        (boots[sid]["clone"] for sid in clean_ids if isinstance((boots.get(sid) or {}).get("clone"), dict) and boots[sid]["clone"]),
        None,
    )
    if base_clone is None:
        raise P.PlatformError("所选服务器缺少克隆配置，请先执行「与平台核对」")
    if FB.is_multi_role_clone(base_clone):
        raise P.PlatformError("暂不支持合并包含多个容器角色的作业")
    q = FB.quota_usage(cfg, boots=boots)
    gpus_by_id = {
        sid: max(1, int(q["by_id"].get(sid) or FB.server_gpus(boot_rec=boots.get(sid), default=1)))
        for sid in clean_ids
    }
    total_gpus = sum(gpus_by_id.values())
    FB.parse_gpus(total_gpus)
    pinfo = FB.pools_info()
    specs = ((pinfo.get("pools") or {}).get(pool) or {}).get("specs") or []
    sp_obj = FB.spec_of(specs, spec)
    sp_name = FB.spec_name(specs, spec) or spec
    max_gpus = FB._opt_int(sp_obj.get("specificationAmount")) if isinstance(sp_obj, dict) else None
    if max_gpus is not None and max_gpus > 0 and total_gpus > max_gpus:
        raise P.PlatformError(f"合并后需要 {total_gpus} 卡，超过规格 {sp_name} 单节点上限 {max_gpus} 卡")
    actor, error = person_of(account)
    if error:
        raise P.PlatformError(error)
    ppl = FB.people(cfg)
    raw_person = str(person or "").strip() or None
    if raw_person:
        if not P.NAME_RE.match(raw_person):
            raise P.PlatformError(f"使用人的名字也是平台作业名：只能用字母、数字、_ ~ -，最多 32 个：{raw_person}")
        holder = FB.roster_name(ppl, raw_person) or raw_person
    else:
        own_mine = next(
            (s for s in selected if s.get("mine") and actor and str(s["holder"]).casefold() == actor.casefold()),
            None,
        )
        default_h = str((own_mine or selected[0])["holder"])
        holder = FB.roster_name(ppl, default_h) or default_h
    to_me = bool(holder and actor and holder.casefold() == actor.casefold())
    if to_me:
        holder = cast(str, actor)
    return {
        "ids": clean_ids, "selected": selected, "pool": pool, "private": FB.is_private(cfg, pool),
        "spec": spec, "spec_name": sp_name, "spec_max_gpus": max_gpus, "specs": specs,
        "pools_info": pinfo, "base_clone": base_clone, "boots": boots, "quota": q,
        "gpus_by_id": gpus_by_id, "total_gpus": total_gpus, "holder": holder, "to_me": to_me,
        "people": ppl, "actor": actor,
    }


def merge_preview(cfg: dict, ids: Sequence[str], *, person: str | None = None,
                  fallback_single: bool = True, fallback_grab: bool = True, ack: Iterable[str] = (),
                  account: str | None = None, tcp: _TCP = FB.tcp_open) -> dict[str, Any]:
    """同物理节点多卡合并本地只读预览（不连平台，供 POST /fleet/merge/preview 使用，#1508）。"""
    v = _merge_validate_local(cfg, ids, person=person, account=account)
    clean_ids: list[str] = v["ids"]
    selected: list[dict] = v["selected"]
    pool, spec, sp_name = v["pool"], v["spec"], v["spec_name"]
    total_gpus, holder, to_me = int(v["total_gpus"]), str(v["holder"]), bool(v["to_me"])
    primary = selected[0]
    taken = FB.taken_jobs(cfg) - {s["job"] for s in selected}
    job_n = FB.job_name(holder, taken) if P.NAME_RE.match(holder) else holder
    nodes = FB.pool_nodes(cfg, pool)
    release = [(s["ssh"], s["port"]) for s in selected]
    items: list[dict[str, Any]] = [
        {"code": "scope", "item": "合并范围", "ok": True, "note": f"{len(clean_ids)} 台同节点单机（{sp_name}）→ {total_gpus} 卡"},
        {"code": "job", "item": "作业名", "ok": bool(P.NAME_RE.match(holder)),
         "note": job_n + (f"（{holder} 已在用，加了后缀）" if job_n != holder else "")},
    ]
    try:
        port, port_why = FB.pick_port(
            cfg, nodes, FB.used_ports(cfg), int(primary["port"]), release,
            lambda n, p: FB.tcp_cached(n, p, tcp=tcp), what="原端口",
        )
        items.append({"code": "port", "item": "端口", "ok": True, "note": f"{port}（{port_why}）"})
    except P.PlatformError as exc:
        port, port_why = None, str(exc)
        items.append({"code": "port", "item": "端口", "ok": False, "note": port_why})
    pp = v["people"].get(holder) or {}
    img, cmd, img_src = FB.settings_of(pp)
    q = v["quota"]
    priv = bool(v["private"])
    lim = q["private_max"] if priv else q["public_max"]
    used_gpus = q["private"] if priv else q["public"]
    rel_quota = sum(int(q["by_id"].get(sid, 0)) for sid in clean_ids)
    after_gpus = max(0, used_gpus - rel_quota) + total_gpus
    quota_ok = lim is None or after_gpus <= lim
    items.append({
        "code": "quota", "item": "配额", "ok": quota_ok,
        "note": f"{'专用' if priv else '公用'}池合并后 {after_gpus} 卡（净增 {total_gpus - rel_quota:+d} 卡"
                + (f"，上限 {lim} 卡" if lim is not None else "") + "）",
    })
    sp_ok, sp_note = FB.check_spec(
        v["specs"], spec, freed=True, cached=True, checked_at=v["pools_info"].get("t"),
        gpus=total_gpus, freed_gpus=total_gpus,
    )
    items.append({"code": "spec", "item": "规格", "ok": sp_ok, "note": sp_note})
    snap_by_id = {e["id"]: e for e in (snapshot().get("hosts") or []) if isinstance(e, dict) and e.get("id")}
    ack_set = {str(x) for x in (ack or ())}
    sources = [_merge_source_status(s, snap_by_id, v["gpus_by_id"][s["id"]], ack_set) for s in selected]
    blocked_srcs = [x for x in sources if x["blocked"]]
    need_ack_ids = [x["id"] for x in sources if x["need_ack"]]
    unacked_ids = [x["id"] for x in sources if x["need_ack"] and not x["acked"]]
    if blocked_srcs:
        items.append({"code": "ack", "item": "运行态确认", "ok": False, "note": f"{'、'.join(x['id'] for x in blocked_srcs)} 上 worker 还有任务在跑，请先暂停队列"})
    elif unacked_ids:
        items.append({"code": "ack", "item": "运行态确认", "ok": False, "note": f"{'、'.join(unacked_ids)} 存在运行中或风险状态，需要勾选确认后才能合并"})
    elif need_ack_ids:
        items.append({"code": "ack", "item": "运行态确认", "ok": True, "note": f"已确认 {'、'.join(need_ack_ids)}"})
    warnings = [
        "合并将并发停止全部所选旧机并清空各自本地盘；停旧后 0 休眠直发多卡，但在极短释放窗口内仍存在被同池其他作业抢占的风险。",
    ]
    if fallback_single:
        warnings.append("多卡提交因余量不足被拒时，会短暂重试。若只剩部分卡或重试仍被拒，立即尝试补开 1 卡。")
    if fallback_grab:
        warnings.append(f"若旧机全部停下且最终提交因余量不足被拒，将在原池原规格自动创建高优先级抢卡任务，目标 {1 if fallback_single else total_gpus} 卡。提交结果不明时不会建单。")
    other_holders = sorted({str(s["holder"]) for s in selected if str(s["holder"]).casefold() != holder.casefold()})
    if other_holders:
        warnings.append(f"包含他人持有的服务器（{'、'.join(other_holders)}），确认已沟通后再合并。")
    bad = [x for x in items if x["ok"] is False]
    can_merge = not bad
    block_reason = f"{bad[0]['item']}：{bad[0]['note']}" if bad else None
    after = (
        f"合并完成后新 {total_gpus} 卡机将接入自用主机，原 {len(clean_ids)} 台旧机标成已归还/摘除登记"
        if to_me
        else f"合并完成后保留 1 台 {total_gpus} 卡组内服务器（归属 {holder}），其余旧机摘除登记"
    )
    return {
        "ok": True, "ids": clean_ids, "pool": pool, "private": priv, "spec": spec, "spec_name": sp_name,
        "spec_max_gpus": v["spec_max_gpus"], "gpus": total_gpus, "holder": holder, "person": holder,
        "job": job_n, "to_me": to_me, "mine": to_me, "port": port, "port_why": port_why, "nodes": nodes,
        "image": img, "image_src": img_src, "run_cmd": cmd, "fallback_single": bool(fallback_single),
        "fallback_grab": bool(fallback_grab),
        "sources": sources, "need_ack_ids": need_ack_ids, "unacked_ids": unacked_ids,
        "need_ack": bool(need_ack_ids), "items": items, "warnings": warnings,
        "can_merge": can_merge, "block_reason": block_reason, "after": after,
        "checked_at": v["pools_info"].get("t"),
    }


def _with_known_before_ids(before_inv: P.JobInventory, extra_jids: Iterable[str | None]) -> P.JobInventory:
    """将待停旧作业 ID 补入提交前基线，不改变 history_complete / pool_fallback_used 与 max_before_ts。"""
    have = {jid for x in before_inv.rows if (jid := P.job_id(x)) is not None}
    extra = [{"id": str(jid)} for jid in extra_jids if jid and str(jid) not in have]
    if not extra:
        return before_inv
    return P.JobInventory(
        rows=[*before_inv.rows, *extra],
        history_complete=before_inv.history_complete,
        pages_read=before_inv.pages_read,
        total=before_inv.total,
        reason=before_inv.reason,
        task_name=before_inv.task_name,
        pool_name=before_inv.pool_name,
        pool_fallback_used=before_inv.pool_fallback_used,
    )


def _merge_prepare_plan(
    r: _Run, cli: P.Client, cfg: dict,
    old_items: list[tuple[dict, dict, list[dict], str | None]],
    *, spec: str, name: str, tcp: _TCP,
) -> dict[str, Any]:
    """合并前拼装多卡 payload 与单卡保底 payload 并完成全量只读核验（不修改任何平台状态）。"""
    primary, primary_oj, _, _ = old_items[0]
    pool = str(primary["pool"])
    expected_pool_id = FB.pool_id_of(pool)
    boots = boot()
    old_jids: set[str] = set()
    total_gpus = 0
    freed_gpus = 0
    base: dict | None = None
    target_spec = spec
    for idx, (s, oj, roles, _) in enumerate(old_items):
        sid = str(s["id"])
        oj_pool = oj.get("poolName")
        if oj_pool and str(oj_pool) != pool:
            raise P.PlatformError(f"{sid} 平台作业所在池（{oj_pool}）与目标池（{pool}）不一致，请先「与平台核对」；哪台都没动")
        r.human()
        c_live = cli.clone(oj["id"])
        if not c_live or not P.clone_port_ok(c_live, s["port"]):
            raise P.PlatformError(f"克隆出的配置端口不是 22→{s['port']}（作业 {oj['id']}）；哪台都没动")
        if FB.is_multi_role_clone(c_live):
            raise P.PlatformError("暂不支持合并包含多个容器角色的作业")
        live_sum = FB.summary(c_live)
        live_spec = str(live_sum.get("spec") or "").strip()
        if not live_spec:
            raise P.PlatformError(f"{sid} 平台克隆配置缺少物理节点规格（作业 {oj['id']}），请先「与平台核对」；哪台都没动")
        if idx == 0:
            if live_spec != spec:
                raise P.PlatformError(f"主选机平台规格（{live_spec}）与本地记录（{spec}）不一致，请先「与平台核对」；哪台都没动")
            target_spec = live_spec
            base = c_live
            if expected_pool_id in (None, ""):
                expected_pool_id = live_sum.get("pool_id")
        elif live_spec != target_spec:
            raise P.PlatformError(f"{sid} 平台规格（{live_spec}）与目标节点（{target_spec}）不一致，请先「与平台核对」；哪台都没动")
        live_pid = live_sum.get("pool_id")
        if expected_pool_id not in (None, "") and (live_pid in (None, "") or str(live_pid) != str(expected_pool_id)):
            raise P.PlatformError(
                f"{sid} 平台克隆配置所属池（{live_pid or '缺失'}）与目标池 {pool}（{expected_pool_id}）不一致，请先「与平台核对」；哪台都没动"
            )
        jid = P.job_id(oj)
        if jid:
            old_jids.add(jid)
        det = from_detail({"workTaskRoleVOList": roles}) if roles else None
        live_g = FB._pos_gpus(live_sum.get("gpus"))
        g = int(_job_gpus(oj, detail=det, boot_rec=boots.get(sid), default=live_g or 1) or 1)
        total_gpus += g
        if live_spec == target_spec:
            # 仅将已核实位于目标物理节点且所属池一致的源作业卡数计入 freed_gpus
            freed_gpus += g
    assert base is not None
    FB.parse_gpus(total_gpus)
    r.human()
    inv = P.job_inventory(cli, max_pages=3, human=r.human)
    jobs = inv.rows
    n, lim, priv, by_jid = _quota(inv, cfg, pool, return_map=True)
    released_gpus = sum(int(by_jid.get(jid) or 1) for jid in old_jids)
    after = max(0, n - released_gpus) + total_gpus
    if lim is not None and after > lim:
        raise P.PlatformError(f"{'专用' if priv else '公用'}池运行中 {n} 卡（上限 {lim} 卡），合并后 {after} 卡会超；哪台都没动")
    running = [j["taskName"] for j in P.unique_jobs(jobs)
               if j.get("taskName") and _job_active(j) and P.job_id(j) not in old_jids]
    taken = FB.taken_jobs(cfg, None, running) - {s["job"] for s, _, _, _ in old_items}
    job = FB.job_name(name, taken)
    nodes = FB.pool_nodes(cfg, pool)
    unlisted_gpus: dict[str, int] = {}
    used = FB.used_ports(cfg, _unlisted_ports(cli, cfg, jobs, r.human, lambda m: r.mark("run", m), gpus_out=unlisted_gpus))
    release = [(s["ssh"], s["port"]) for s, _, _, _ in old_items]
    port, why = FB.pick_port(cfg, nodes, used, int(primary["port"]), release, tcp, what="原端口")
    pp = FB.people(cfg).get(name) or {}
    img, cmd, _ = FB.settings_of(pp)
    merge_c = FB.compose(base, job, img, cmd, port, spec=target_spec, gpus=total_gpus)
    single_c = FB.compose(base, job, img, cmd, port, spec=target_spec, gpus=1)
    checks = FB.check(cli, merge_c, r.human, freed=True, freed_gpus=freed_gpus)
    bad = [x for x in checks if x["ok"] is False]
    if bad:
        raise P.PlatformError("；".join(f"{x['item']}：{x['note']}" for x in bad) + "；哪台都没动")
    sp_chk = next((x for x in checks if x["item"] == "规格"), None)
    sp_note = sp_chk["note"] if sp_chk and sp_chk.get("ok") is True else None
    sp_label = sp_note.split("，", 1)[0] if sp_note and "，" in sp_note else FB.spec_name(FB.pool_specs(pool), target_spec)
    return {
        "job": job, "pool": pool, "pool_id": expected_pool_id, "port": port, "c": merge_c, "single_c": single_c,
        "nodes": nodes, "spec": target_spec, "spec_name": sp_label, "gpus": total_gpus,
        "old_jids": old_jids,
        "note": f"合并为 {name} {total_gpus} 卡" + (f"（作业名 {job}）" if job != name else "")
                + f"：{FB.summary(merge_c)['image']}" + (f"，规格 {sp_label}" if sp_label else "") + f"，端口 {port}（{why}）",
    }


def _merge_stop_concurrent(
    r: _Run, cli: P.Client,
    old_items: list[tuple[dict, dict, list[dict], str | None]],
    *, wait_s: float, fast: float, stopped_out: set[str],
) -> set[str]:
    """并发同时向平台发出全部待合并旧作业的停止请求，并以高频并发轮询全部确认终态（零 r.human、零多余翻页，#1508）。"""
    if not LS.primary():
        raise P.PlatformError(f"停止作业中止：{LS.text()}")
    sids = [str(s["id"]) for s, _, _, _ in old_items]
    F.edit_state("op.json", lambda st: [st.setdefault("servers", {}).setdefault(sid, {}).update(stop_sent=True) for sid in sids])
    stop_ack: dict[str, bool] = {sid: True for sid in sids}
    refused_errs: dict[str, P.Refused] = {}
    auth_errs: dict[str, P.AuthError] = {}

    def _stop_one(s: dict, oj: dict) -> tuple[str, str, BaseException | None]:
        sid = str(s["id"])
        try:
            cli.stop(oj["id"])
            return sid, "ok", None
        except P.Refused as exc:
            return sid, "refused", exc
        except P.AuthError as exc:
            return sid, "auth", exc
        except (P.TransientError, OSError) as exc:
            return sid, "transient", exc

    with ThreadPoolExecutor(max_workers=len(old_items)) as ex:
        futs = [ex.submit(_stop_one, s, oj) for s, oj, _, _ in old_items]
        for fut in futs:
            sid, kind_res, exc = fut.result()
            if kind_res == "refused":
                refused_errs[sid] = cast(P.Refused, exc)
            elif kind_res == "auth":
                auth_errs[sid] = cast(P.AuthError, exc)
            elif kind_res == "transient":
                stop_ack[sid] = False
                log(f"合并并发停机 {sid} 响应超时/断开（{exc}），转入高频轮询确认")

    if refused_errs:
        F.edit_state("op.json", lambda st: [st.setdefault("servers", {}).setdefault(sid, {}).update(stop_sent=False) for sid in refused_errs])
    if auth_errs:
        raise next(iter(auth_errs.values()))
    if len(refused_errs) == len(old_items):
        raise next(iter(refused_errs.values()))
    if refused_errs:
        sent_sids = [sid for sid in sids if sid not in refused_errs]
        raise P.PlatformError(
            f"部分旧机停止被拒（{'、'.join(f'{k}: {v}' for k, v in refused_errs.items())}），"
            f"已中止合并提交（已发停：{'、'.join(sent_sids)}，请到平台核对状态）"
        )

    pending: dict[str, tuple[dict, dict, str | None]] = {
        str(s["id"]): (s, oj, P.job_id(oj)) for s, oj, _, _ in old_items
    }
    last_transient: list[str] = []

    def _check_one_stopped(sid: str, s: dict, jid: str | None) -> tuple[str, bool, BaseException | None]:
        if jid is not None and hasattr(cli, "roles"):
            try:
                roles = cli.roles(jid)
            except P.AuthError as exc:
                return sid, False, exc
            except (P.PlatformError, OSError) as exc:
                if isinstance(exc, (P.TransientError, OSError)):
                    last_transient[:] = [str(exc)]
                roles = None
            if isinstance(roles, list) and roles:
                st, _ = _roles_state(roles)
                if st == "terminal":
                    return sid, True, None
                if st == "active":
                    return sid, False, None
        try:
            inv = P.job_inventory(cli, task_name=s["job"], pool_name=s["pool"], max_pages=2,
                                  human=lambda: None, pool_fallback=True)
        except P.AuthError as exc:
            return sid, False, exc
        except (P.TransientError, OSError) as exc:
            last_transient[:] = [str(exc)]
            return sid, False, None
        row = next((x for x in inv.exact(task_name=s["job"], pool_name=s["pool"]) if P.job_id(x) == jid), None)
        if row is None:
            row = next((x for x in inv.rows if P.job_id(x) == jid), None)
        if row is not None:
            return sid, _row_confirmed_stopped(row), None
        if inv.history_complete:
            return sid, stop_ack[sid], None
        return sid, False, _TruncatedJobs(s["job"])

    with ThreadPoolExecutor(max_workers=len(old_items)) as poll_ex:
        def _poll_all_stopped() -> bool:
            if not pending:
                return True
            items_now = list(pending.items())
            futs = [poll_ex.submit(_check_one_stopped, sid, s, jid) for sid, (s, _, jid) in items_now]
            for fut in futs:
                sid, done_stop, err = fut.result()
                if err is not None:
                    raise err
                if done_stop:
                    pending.pop(sid, None)
                    stopped_out.add(sid)
            return not pending

        try:
            _until(_poll_all_stopped, "全部停下", wait_s, fast)
        except P.PlatformError as exc:
            if last_transient and "还没全部停下" in str(exc):
                raise P.PlatformError(f"{exc}（期间停机确认查询遇瞬态异常：{last_transient[0]}）") from None
            raise

    return stopped_out


def _merge_capacity_probe(cli: P.Client, plan: dict, fallback_single: bool) -> _CapacityProbe | None:
    """仅在明确容量拒绝后探测原规格。余量为零时可能还没释放，继续按原间隔重试。"""
    pool_id, target = plan["pool_id"], plan["gpus"]
    if not fallback_single or target <= 1 or pool_id in (None, ""):
        return None
    next_probe, probes = MERGE_SPEC_PROBE_DELAY_S, 0

    def probe(elapsed: float, remaining: float) -> Literal["abort", "retry"] | None:
        nonlocal next_probe, probes
        if elapsed < next_probe or probes >= 3 or remaining <= 0.05:
            return None
        next_probe = elapsed + MERGE_SPEC_PROBE_DELAY_S
        probes += 1
        try:
            timeout = min(remaining, MERGE_SPEC_PROBE_TIMEOUT_S)
            supported = P.supported_kwargs(cli.specs)
            if supported is not None and "timeout" not in supported:
                rows = cli.specs(pool_id)  # 兼容只接收池 ID 的旧桩
            else:
                rows = cli.specs(pool_id, timeout=timeout)
            spec = FB.spec_of(rows, plan["spec"])
            avail = (spec or {}).get("quantityAvailable")
        except Exception:  # 探测失败不改变原提交的重试策略
            return None
        if type(avail) is int and avail > 0:
            return "abort" if avail < target else "retry"
        return None

    return probe


def _merge_capacity_refused(exc: Exception, server: dict) -> bool:
    """确认查询也可能被拒，只有提交本身明确被拒才会撤回标记。"""
    return isinstance(exc, P.Refused) and server.get("submit_sent") is False and _is_capacity_refusal(str(exc))


def _merge_fallback_single(
    r: _Run, cli: P.Client, primary_key: str, plan: dict[str, Any], primary_oj: dict,
    before_inv: P.JobInventory, *, on_submitted: Callable[[str | None, float], None],
    wait_s: float, poll: float, retry_interval_s: float,
) -> tuple[dict, dict[str, Any]]:
    """极端竞争失败保底：仅在多卡明确容量拒绝且仍持主租约时，0 休眠抢回 1 张单卡（#1508）。"""
    nj = submit_job(
        r, cli, primary_key, plan["single_c"], plan["job"], plan["pool"], wait_s, poll,
        old_jid=P.job_id(primary_oj), port=plan["port"],
        before_inv=before_inv, on_submitted=on_submitted,
        retry_capacity_s=min(wait_s, FAST_CAPACITY_RETRY_S),
        retry_interval_s=retry_interval_s,
    )
    return nj, {**plan, "c": plan["single_c"], "gpus": 1}


def _merge_finalize(
    r: _Run, cli: P.Client, cfg: dict,
    old_items: list[tuple[dict, dict, list[dict], str | None]],
    plan: dict[str, Any], nj: dict, *,
    name: str, to_me: bool, target_gpus: int, fallback_reason: str | None,
    hosts: _HostEdits, t1: float, ssh_fn: F.SSH, forget_fn: Callable[[dict], None],
    ssh_poll: float, ssh_wait_s: float, probe: _Probe, ovr_fn: _Clear, ovr_run: _RunSSH | None,
    start_worker: Callable[[str], tuple[int, str]] | None, ovr: R.Override | None,
    track: Callable[..., Any], adopted_sids: set[str], dropped_sids: set[str], account: str | None = None,
) -> None:
    """合并成功或单卡保底后的收尾：登记新机、摘除多余旧机、等 SSH 与开保活/拉起 worker、发双语通知。"""
    primary, _, primary_roles, _ = old_items[0]
    primary_key = str(primary["id"])
    merged_from = [str(s["id"]) for s, _, _, _ in old_items]
    tracked_hosts = {**hosts, **{k: track(hosts[k]) for k in ("holder", "add", "add_mine", "remove")}}
    new, conn = _adopt(
        cli, cfg, "merge", primary, primary_roles, plan, nj, name, tracked_hosts, t1, to_me,
        merged_from=merged_from, target_gpus=target_gpus, fallback_reason=fallback_reason,
        on_adopted=adopted_sids.add,
    )
    for s, oj, _, _ in old_items[1:]:
        sid = str(s["id"])
        if sid == new["id"] or s.get("mine"):
            continue
        dropped_sids.add(sid)
        _drop(hosts, s, {"t": round(t1), "holder": s["holder"]}, oj)
    if conn.get("mine"):
        synced_pids: list[str] = []
        for s, _, _, _ in old_items:
            for pid in _sync_mine_compute_host(cfg, s, new["id"], by="平台操作", reason="合并多卡", now=t1):
                if pid not in synced_pids:
                    synced_pids.append(pid)
        if synced_pids:
            r.step(f"已同步更新项目可用算力：{'、'.join(synced_pids)}")
    if fallback_reason:
        r.step(f"合并目标 {target_gpus} 卡因瞬间竞争被截胡，已自动抢回 {conn['gpus']} 张单卡保底（新机 {new['id']}，{_created(nj)} 创建）")
    else:
        r.step(f"{_created(nj)} 创建，{new['id']}（{conn['gpus']} 卡" + ("，自用主机" if conn["mine"] else "") + "）")
    tgt = next((s for s in FB.mine(cfg) if s["id"] == new["id"]), new) if conn["mine"] else new
    ovr_cleared, ovr_msg, mine_h = False, "", None
    if conn["mine"]:
        mine_h = _mine_host_spec(new["id"], tgt)
        ovr_cleared, ovr_msg = ovr_fn(new["id"], home=mine_h["worker_home"], borrow_only=not conn.get("reused"), skip={new["id"]}, ssh_fn=ovr_run)
    forget_fn(tgt)
    if conn["mine"] and start_worker is not None:
        note = mine_up(tgt, ssh_fn, ssh_poll, ssh_wait_s, start_worker, ovr, lease_days=cfg.get("lease_days"))
    else:
        note = keepalive(tgt, cfg, ssh_fn, ssh_poll, ssh_wait_s)
    _srv(primary_key, ka=True)
    if conn["mine"]:
        if not ovr_cleared and mine_h is not None:
            ovr_cleared, ovr_msg = ovr_fn(new["id"], home=mine_h["worker_home"], borrow_only=not conn.get("reused"), target=mine_h, ssh_fn=ovr_run)
        if ovr_cleared and ovr_msg.startswith("已清"):
            note += f"；{ovr_msg}"
        if start_worker is None:
            note += "；看板下一轮采集时拉起 worker"
    else:
        _probe(new["id"], suppress_up=True) if probe is _probe else probe(new["id"])
        _reset_member_host(new, conn, "merge", ovr_fn, ovr_run)
    _mark_op_done_host(new["id"], t1)
    r.done(note)
    if fallback_reason:
        _operation_receipt(account, i18n.notice("merge_fallback", target_gpus=target_gpus, gpus=conn["gpus"], name=name, id=new["id"], command=conn["cmd"]))
    else:
        _operation_receipt(account, i18n.notice("merge_done", severity="info", name=name, id=new["id"], gpus=conn["gpus"], command=conn["cmd"]))


def _merge_grab(cfg: dict, plan: dict, stopped_ids: set[str], name: str, gpus: int,
                account: str | None, reason: str | Exception) -> tuple[str, str | None]:
    """按已释放的登记建空位补开单。抢卡创建事务负责校验模板、落盘和唤醒。"""
    released = {**cfg, "servers": [s for s in cfg["servers"] if s["id"] not in stopped_ids]}
    try:
        task, _ = FG.create_task(released, {
            "mode": "open", "person": name, "gpus": gpus, "priority": 0,
            "targets": [{"pool": plan["pool"], "spec": plan["spec"]}],
        }, account=account)
    except Exception as exc:  # 建单失败保留合并主因
        return i18n.notice("merge_grab_failed", reason=reason, error=exc), None
    return i18n.notice("merge_grab_created", reason=reason, task=task["id"], gpus=gpus), task["id"]


def run_merge(
    cfg: dict, cli: P.Client | None, ids: Sequence[str] = (), *,
    person: str | None = None, fallback_single: bool = True, fallback_grab: bool = True, ack: Container[str] = (),
    password: Callable[[str], str] = P.password, pace: float = 3, poll: float = 20,
    fast: float = MERGE_STOP_POLL_S, retry_interval_s: float = MERGE_CAPACITY_RETRY_INTERVAL_S,
    wait_s: float = 900, ssh_poll: float = 30, ssh_wait_s: float = 900,
    probe: _Probe = _probe, probe_mine: _Probe = _probe_mine, ssh_fn: F.SSH | None = None,
    forget_fn: Callable[[dict], None] | None = None, tcp: _TCP | None = None,
    hosts: _HostEdits | None = None, t: float | None = None, account: str | None = None,
    clear_ovr: _Clear | None = None, start_worker: Callable[[str], tuple[int, str]] | None = None,
    ovr: R.Override | None = None, client_factory: Callable[[str], P.Client] | None = None,
) -> None:
    """后台线程：同物理节点多台单卡一键极速合并为多卡机（#1508）。
    登录 → 探测与全量核对（停前完成所有旧作业核实、多卡/单卡保底 payload 拼装与基线预采）→
    并发双停 + 高频终态侦测（零 r.human、零翻页）→ 0 休眠直发多卡（短窗乐观重试）→
    仅在明确容量拒绝时尝试单卡保底。最终仍因容量被拒可转入自动抢卡，结果不明时绝不重提。"""
    ssh_fn, forget_fn, tcp = ssh_fn or F.ssh, forget_fn or F.forget, tcp or FB.tcp_open
    ovr_run = (lambda h, cmd: ssh_fn(h, cmd)[:2]) if ssh_fn is not F.ssh else None
    ovr_fn = clear_ovr or clear_overrides
    hosts = hosts or {
        "holder": C.set_fleet_holder, "add": C.add_fleet_server, "remove": C.remove_fleet_server,
        "add_mine": lambda *a: C.add_mine_host(*a)[1],
        "return_mine": lambda hid: C.set_returned(hid, fmt_time(time.time(), year=True)),
    }
    r = _Run(pace)
    old_items: list[tuple[dict, dict, list[dict], str | None]] = []
    stopped_ids: set[str] = set()
    marked_off: set[str] = set()
    adopted_sids: set[str] = set()
    dropped_sids: set[str] = set()
    touched: list[object] = []
    name: str | None = person
    plan: dict[str, Any] = {}
    fallback_reason: str | None = None
    t_stop = t

    def track(f: Callable[[Unpack[_Args]], _T]) -> Callable[[Unpack[_Args]], _T]:
        def g(*a: Unpack[_Args]) -> _T:
            out = f(*a)
            touched.append(f)
            return out
        return g

    def mark_off(s: dict, oj: dict, at: float) -> None:
        sid = str(s["id"])
        if sid not in marked_off:
            marked_off.add(sid)
            _mark_off(hosts, s, oj, at, drop=False)

    def stopped_step() -> None:
        r.step(f"已并发停止 {len(old_items)} 台旧机（{'、'.join(s['id'] for s, _, _, _ in old_items)}）")

    def submitted(_jid: str | None, _sent_at: float) -> None:
        assert t_stop is not None
        stopped_step()
        for s, oj, _, _ in old_items:
            mark_off(s, oj, t_stop)

    try:
        platform_conf(cfg)
        cli = login(r, cli, cfg, password=password, client_factory=client_factory, account=account)
        v = _merge_validate_local(cfg, ids, person=person, account=account)
        name, to_me, spec = str(v["holder"]), bool(v["to_me"]), str(v["spec"])
        notes: list[str] = []
        seen_jids: set[str] = set()
        for s in v["selected"]:
            oj, roles, st = _old_job(r, cli, "merge", s, ack, probe, probe_mine)
            if oj is None:
                raise P.PlatformError(f"平台上没有运行中的 {s['job']}（{s['pool']}）；哪台都没动")
            jid = P.job_id(oj)
            if jid and jid in seen_jids:
                raise P.PlatformError(f"所选服务器指向同一平台作业 {jid}，无法重复合并；哪台都没动")
            if jid:
                seen_jids.add(jid)
            old_items.append((s, oj, roles, st))
            notes.append(f"{s['holder']}（{s['id']}）：{_created(oj)} 创建，现在{F.NAMES.get(st, '没探到')}")
        plan = _merge_prepare_plan(r, cli, cfg, old_items, spec=spec, name=name, tcp=tcp)
        notes.append(plan["note"])
        # 停旧前预采基线，消除停旧到交新之间的平台翻页与拟人空档
        r.human()
        before_inv = _with_known_before_ids(
            _snapshot_before_submit(r, cli, plan["job"], plan["pool"]),
            plan["old_jids"],
        )
        r.step("；".join(notes), fallback_single=fallback_single, fallback_grab=fallback_grab)

        primary, primary_oj, _, _ = old_items[0]
        primary_key = str(primary["id"])
        target_gpus = int(plan["gpus"])
        effective_plan = plan
        window = MERGE_TARGET_CAPACITY_RETRY_S if fallback_single else FAST_CAPACITY_RETRY_S
        capacity_probe = _merge_capacity_probe(cli, plan, fallback_single)
        _merge_stop_concurrent(r, cli, old_items, wait_s=wait_s, fast=fast, stopped_out=stopped_ids)
        t_stop = board_now() if t is None else t
        try:
            nj = submit_job(
                r, cli, primary_key, plan["c"], plan["job"], plan["pool"], wait_s, poll,
                old_jid=P.job_id(primary_oj), port=plan["port"],
                before_inv=before_inv, stopped_ids=stopped_ids, on_submitted=submitted,
                capacity_probe=capacity_probe, retry_capacity_s=min(wait_s, window),
                retry_interval_s=retry_interval_s,
            )
        except P.Refused as exc:
            server = load_json(F.state_file("op.json"), {}).get("servers", {}).get(primary_key, {})
            if not (fallback_single and _merge_capacity_refused(exc, server) and LS.primary()):
                raise
            fallback_reason = str(exc)
            nj, effective_plan = _merge_fallback_single(
                r, cli, primary_key, plan, primary_oj, before_inv, on_submitted=submitted,
                wait_s=wait_s, poll=poll, retry_interval_s=retry_interval_s,
            )
        r.human()
        t1 = board_now() if t is None else t
        _merge_finalize(
            r, cli, cfg, old_items, effective_plan, nj,
            name=name, to_me=to_me, target_gpus=target_gpus, fallback_reason=fallback_reason,
            hosts=hosts, t1=t1, ssh_fn=ssh_fn, forget_fn=forget_fn, ssh_poll=ssh_poll,
            ssh_wait_s=ssh_wait_s, probe=probe, ovr_fn=ovr_fn, ovr_run=ovr_run,
            start_worker=start_worker, ovr=ovr, track=track,
            adopted_sids=adopted_sids, dropped_sids=dropped_sids, account=account,
        )
    except Exception as x:  # noqa: BLE001 — 停在出错步骤并安全善后已停旧机
        t_fail = board_now() if t_stop is None else t_stop
        primary_key_f = str(old_items[0][0]["id"]) if old_items else (str(ids[0]) if ids else "")
        all_stopped = bool(stopped_ids) and len(stopped_ids) == len(old_items)
        servers = load_json(F.state_file("op.json"), {}).get("servers", {})
        if any(not servers.get(sid, {}).get("stopped") for sid in stopped_ids):
            # 部分停机或提交前失租，尚未进入原子提交护栏。
            _srv(primary_key_f, stopped_ids=stopped_ids)
            servers = load_json(F.state_file("op.json"), {}).get("servers", {})
        server = servers.get(primary_key_f, {})
        if all_stopped and not marked_off:
            # 提交被拒或响应丢失，未进入回执回调。把错误留在提交步骤。
            stopped_step()
        cleanup_ok = True
        if stopped_ids and not touched:
            for s, oj, _, _ in old_items:
                sid = str(s["id"])
                if sid not in stopped_ids or sid in adopted_sids or sid in dropped_sids:
                    continue
                try:
                    mark_off(s, oj, t_fail)
                    if not s.get("mine"):
                        _drop(hosts, s, {"t": round(t_fail), "holder": s["holder"]}, oj)
                except Exception as y:  # noqa: BLE001 — 清理异常不掩盖主报错
                    cleanup_ok = False
                    log(f"合并多卡 {sid} 停下后清理登记出错：{y!r}")
        note = _note("merge", old_items[0][0] if old_items else None, name, server)
        reason: str | Exception = x
        if fallback_reason and isinstance(x, P.Refused) and server.get("submit_sent") is False:
            reason = i18n.notice("merge_single_failed", target=plan["gpus"], reason=fallback_reason, error=x)
        flags = {}
        if not cleanup_ok:
            note = "旧机登记未清理完，请先与平台核对，勿重复开机。"
        elif (fallback_grab and name and all_stopped
              and not touched and not adopted_sids and _merge_capacity_refused(x, server) and LS.primary()):
            reason, task_id = _merge_grab(cfg, plan, stopped_ids, name, 1 if fallback_single else plan["gpus"], account, reason)
            if task_id:
                flags["fallback_grab_task_id"] = task_id
                note = "旧机已停，自动抢卡任务已排队，请勿重复开机。"
            else:
                note = "旧机已停，请先核对自动抢卡队列。"
        r.fail(reason, note, **flags)
        _operation_receipt(account, i18n.notice("merge_fail", name=name or primary_key_f or "?", reason=reason))
    finally:
        _trigger_wake()


# ---------- 平台登录态低频探活与两段式自动续租（#319） ----------
def _same_period(end1: float | str | None, end2: float | str | None) -> bool:
    return bool(end1 and end2 and abs(float(end1) - float(end2)) < LEASE_PERIOD_TOL_S)


def _renew_skipped(ar: dict, sid: str, hid: str, end: float) -> bool:
    skips = ar.get("skip") or {}
    return any(_same_period((skips.get(k) or {}).get("lease_end"), end) for k in {sid, hid})


def task_lease_windows(snap: dict, t: float) -> dict[str, R.TaskLease]:
    """每轮按主机取一次生效边界。enabled_by_id 来自 slot_auto_renew_enabled，缺策略只认到期。"""
    generated = snap.get("generated") or t
    if t - generated >= C.STALE_S:
        return {}
    fleet = snap.get("fleet") or {}
    ops = fleet.get("ops") or {}
    ar = ops.get("auto_renew") or {}
    enabled = ar.get("enabled_by_id") or {}
    servers = {s["id"]: s for s in fleet.get("servers") or [] if s.get("promoted")}
    windows = {}
    for e in snap.get("hosts") or []:
        if (not C.host_online(e) or e.get("borrow") or e.get("lease_until") or e.get("op_kind")
                or not C.is_scm_managed_host(e) or not CP.supports(CP.caps_of_entry(e), "task_lease")[0]):
            continue
        hid = e["id"]
        platform = e.get("platform") if isinstance(e.get("platform"), dict) else {}
        sid = (platform or {}).get("fleet_id") or e.get("fleet_server") or hid
        server = servers.get(sid) or {}
        days = e.get("lease_days")
        if days is None and server:
            days = ar.get("lease_days", F.DEFAULT_LEASE_DAYS)
        if not days or float(days) <= 0 or (server.get("borrow") and not server["borrow"].get("returned")):
            continue
        status = e.get("status") or {}
        started = (status.get("info") or {}).get("started")
        sampled = lease_end(started, days)
        end = e.get("lease_end") or server.get("lease_end") or sampled
        boot_rec = (ops.get("boot") or {}).get(sid) or {}
        effective = F.lease_end(server, {"lease_days": days}, host=e, boot_rec=boot_rec, started=started)
        age = e.get("age")
        if age is None and status.get("t"):
            age = (e.get("clock") or generated) - status["t"]
        if (not end or end <= t or (sampled and not _same_period(sampled, end))
                or (effective and not _same_period(effective, end)) or boot_rec.get("needs_ka")
                or (age or 0) + t - generated >= C.STALE_S):
            continue
        force_rec = _tried_mode(ar, sid, end, "force")
        if (force_rec and force_rec.get("ok") is True) or (_tried_mode(ar, sid, end, "gentle") or {}).get("ok") is True:
            continue
        force = warn = 0.0
        if enabled.get(hid, enabled.get(sid)) is True and not _renew_skipped(ar, sid, hid, end) and force_rec is None:
            # view 已补齐配置默认值。投影不完整时不推测强续时刻。
            force = max(0.0, float(ar.get("force_renew_min") or 0) * 60)
            warn = float(ar.get("force_warn_min") or 0) * 60
        windows[hid] = R.TaskLease(end, float(days) * 86400, force, warn)
    return windows


def _fleet_low_load(smp: dict, cfg: dict) -> bool:
    """组内他人机除保活外的 CPU / 内存是否处于低负载（复用 [fleet] share 阈值，避免误杀纯 CPU / 内存实验，#319）。"""
    if smp.get("share") is False:
        return False
    sh = cfg.get("share") or {"cpu": 0.3, "mem": 0.3}
    cr, cq = smp.get("cpu_real"), smp.get("cpu_quota")
    if cr is not None and cq and cr / cq >= sh.get("cpu", 0.3):
        return False
    mr = smp.get("mem_anon") if smp.get("mem_anon") is not None else smp.get("mem_real")
    mem = smp.get("mem")
    ml = (mem.get("limit") if isinstance(mem, dict) else None) or smp.get("mem_limit")
    if mr is not None and ml and mr / ml >= sh.get("mem", 0.3):
        return False
    return True


def _pools_safe() -> dict[str, dict]:
    try:
        return C.pools()
    except C.ConfigError:
        return {}


def _hosts_cfg_map() -> dict[str, dict]:
    return {str(h["id"]): h for h in active_hosts() if h.get("id")}


def slot_pool_id(s: dict | None, *, pool_map: dict[str, dict] | None = None) -> str | None:
    """判断平台槽位是否属于共有算力池的受管 SCM 常驻主机（唯一实现，#908）：
    仅覆盖自用 SCM 入池机与升格入池的组内 SCM 常驻主机（config.is_scm_slot）；
    严格排除未入池组内他人机、借用中组内机、member_auto 与非 SCM 外租机。"""
    if not C.is_scm_slot(s):
        return None
    hid = C.fleet_host_id(s) or str(cast(dict, s).get("id") or "")
    if not hid:
        return None
    pm = _pools_safe() if pool_map is None else pool_map
    for pid, pcfg in pm.items():
        if hid in (pcfg.get("hosts") or ()):
            return str(pid)
    return None


def slot_auto_renew_enabled(s: dict | None, cfg: dict | None, *,
                            pool_map: dict[str, dict] | None = None,
                            hosts_cfg: dict[str, dict] | None = None) -> tuple[bool, str | None]:
    """判定单台平台槽位是否开启自动续租及其所属算力池 ID（唯一实现，#908）：
    - 算力池受管 SCM 常驻主机（slot_pool_id 非空）：独立遵循 [fleet].pool_auto_renew（默认 True），
      与组内他人机强续开关 [fleet].auto_renew 彻底解耦；支持单主机 [[hosts]].auto_renew 与池级 [pools.<id>].auto_renew 显式覆盖；
    - 非池自用机、借用机与未入池组内他人机：仅跟随 [fleet].auto_renew（默认 False），单主机可显式设 auto_renew = false 关闭。"""
    if not isinstance(s, dict) or not cfg:
        return False, None
    pm = _pools_safe() if pool_map is None else pool_map
    pid = slot_pool_id(s, pool_map=pm)
    hid = C.fleet_host_id(s) or str(s.get("id") or "")
    hc = (hosts_cfg or {}).get(hid) if hosts_cfg is not None else _hosts_cfg_map().get(hid)
    h_ar = hc.get("auto_renew") if isinstance(hc, dict) else None
    if pid is not None:
        if isinstance(h_ar, bool):
            return h_ar, pid
        p_ar = (pm.get(pid) or {}).get("auto_renew")
        if isinstance(p_ar, bool):
            return p_ar, pid
        return bool(cfg.get("pool_auto_renew", True)), pid
    if h_ar is False:
        return False, None
    return bool(cfg.get("auto_renew")), None


def _auto_renew_enabled_map(cfg: dict | None, *, slots: list[dict] | None = None,
                            pool_map: dict[str, dict] | None = None,
                            hosts_cfg: dict[str, dict] | None = None) -> tuple[dict[str, bool], bool]:
    """汇总全部活跃平台槽位的权威自动续租生效表与全局存在性（唯一实现，#908）：
    返回 (enabled_by_id, any_enabled)，覆盖全局 / 池级 / 单机 [[hosts]].auto_renew 三层优先级，
    同时以 sid 与 hid（异 ID 升格机）双向索引，供 session_notices() 与 view() -> 前端唯一消费。"""
    if not cfg:
        return {}, False
    pm = _pools_safe() if pool_map is None else pool_map
    hcfg = _hosts_cfg_map() if hosts_cfg is None else hosts_cfg
    if slots is None:
        b = boot()
        slots = [s for s in FB.slots(cfg) if not drop_pending(b.get(s["id"]))]
    en_map: dict[str, bool] = {}
    for s in slots:
        en, _ = slot_auto_renew_enabled(s, cfg, pool_map=pm, hosts_cfg=hcfg)
        sid = str(s["id"])
        en_map[sid] = en
        hid = C.fleet_host_id(s) or sid
        if hid != sid:
            en_map[hid] = en
    any_en = bool(cfg.get("auto_renew") or any(en_map.values()))
    return en_map, any_en


def pool_draining_hosts(pid: str | None, *, renew_st: dict | None = None,
                        busy_ids: set[str] | None = None,
                        pool_map: dict[str, dict] | None = None,
                        hosts_cfg: dict[str, dict] | None = None,
                        cfg: dict | None = None) -> list[str]:
    """同一算力池当前处于「硬排空（mode == drain 且非 held）或平台操作中」的主机列表（唯一实现，#908）。
    同时检查主机 ID（hid）及其关联组内槽位 ID（fleet_server / sid），确保异 ID 升格池机不击穿 max_draining=1。"""
    if not pid:
        return []
    pm = _pools_safe() if pool_map is None else pool_map
    pcfg = pm.get(pid) or {}
    rst = R.state() if renew_st is None else renew_st
    res_map = rst.get("res") or {}
    bset = {str(x) for x in (busy_ids if busy_ids is not None else busy())}
    hcfg = _hosts_cfg_map() if hosts_cfg is None else hosts_cfg
    hid_aliases: dict[str, set[str]] = {}
    for ph in pcfg.get("hosts") or ():
        ph_s = str(ph)
        al = hid_aliases.setdefault(ph_s, {ph_s})
        hc = hcfg.get(ph_s) if isinstance(hcfg, dict) else None
        if isinstance(hc, dict) and hc.get("fleet_server"):
            al.add(str(hc["fleet_server"]))
    if cfg:
        for s in FB.slots(cfg):
            shid = C.fleet_host_id(s) or str(s.get("id") or "")
            if shid in hid_aliases:
                hid_aliases[shid].add(str(s["id"]))
    out = []
    from .config import maintenance_hosts
    bset.update(maintenance_hosts(draining=True))
    for ph_s, aliases in hid_aliases.items():
        rr = res_map.get(ph_s)
        if (aliases & bset) or (isinstance(rr, dict) and rr.get("mode") == "drain" and rr.get("state") != "held"):
            out.append(ph_s)
    return sorted(out)


def _fleet_notice(key: str, **params: object) -> i18n.Notice:
    fk = "fleet." + key
    return i18n.Notice(i18n.t(fk, "zh-CN", **params), fk, params)


def _job_names_head(names: list[str]) -> str | i18n.Notice:
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return _fleet_notice("renew_list_2", a=names[0], b=names[1])
    return _fleet_notice("renew_list_3", a=names[0], b=names[1], c=names[2])


def _renew_res_entry(renew_st: dict | None, e: dict | None, hid: str, end: float | None, cfg: dict | None) -> dict | None:
    """取本主机同租期的排空/截止估算状态（renew_st 优先于快照 e['renew']，换期或无效则忽略）。"""
    if isinstance(renew_st, dict):
        res_map = renew_st.get("res")
        raw = res_map.get(hid) if isinstance(res_map, dict) else None
    else:
        raw = (e or {}).get("renew")
    if not isinstance(raw, dict):
        return None
    r_end = raw.get("end")
    if r_end is None and raw.get("deadline"):
        try:
            r_margin = float(raw.get("drain_s") or R.drain_margin_s(cfg))
            r_end = float(raw["deadline"]) + r_margin
        except (TypeError, ValueError):
            return None
    if end and r_end and not _same_period(r_end, end):
        return None
    return raw


def _external_gpu_proc(status: dict) -> bool:
    return any(p.get("owner") not in ("job", "keepalive") and not p.get("ka")
               for p in status.get("gpu_procs") or () if isinstance(p, dict))


def _renew_lw(s: dict, e: dict | None, fst: dict) -> dict | None:
    return (e or {}).get("lw") or (F.server_lw(fst) if not s.get("mine") else None)


def _ignore_renew_lw(s: dict, cfg: dict | None, pid: str | None) -> bool:
    """温和续租是否忽略常规本地盘写入，不涉及不可自愈的文件依赖。"""
    return pid is not None or bool(s.get("mine") and (cfg or {}).get("auto_renew_ignore_mine_lw"))


def _renew_fatal(status: dict, renew_st: dict | None, hid: str) -> list[str]:
    loss = R.loss_of(status)
    if loss is None:
        loss = ((renew_st or {}).get("loss") or {}).get(hid)
    return (loss or {}).get("fatal") or []


def _running_jobs_block_why(work: list[dict], e: dict | None, *, hid: str, end: float | None,
                            cfg: dict | None, renew_st: dict | None) -> i18n.Notice:
    """复用 renew_st 的 late / interrupt 生成自动续租暂缓阻断原因（唯一实现，#1535）。"""
    job_names = [str(w["label"]) for w in work if w.get("label")]
    total = len(job_names)
    if total == 0:
        return _fleet_notice("renew_blk_jobs")
    res_entry = _renew_res_entry(renew_st, e, hid, end, cfg)
    status = (e or {}).get("status") or {}
    running = status.get("running") or []
    etas = {j.get("name"): _opt_ts(R.eta_of(j)) for j in running}
    if res_entry is not None or etas:
        res_entry = res_entry or {}
        # late 按排空截止统计，且估时已取整。优先用当前任务的原始估时核对租期。
        estimates = {str(item.get("name") or "").strip(): _opt_ts(item.get("eta"))
                     for item in res_entry.get("late") or () if isinstance(item, dict)}
        estimates.update((name, eta) for name, eta in etas.items() if eta)
        seen_late = {name: None for name, eta in estimates.items() if name and end and eta and eta > end}
        for item in res_entry.get("interrupt") or ():
            name = str(item or "").strip() if isinstance(item, str) else ""
            if name:
                seen_late.setdefault(name, None)
        late_raw = list(seen_late)
        if late_raw:
            work_set = set(job_names)
            active_late = [n for n in late_raw if n in work_set]
            if active_late:
                late_n = len(active_late)
                if total == 1 and late_n == 1:
                    return _fleet_notice("renew_blk_jobs_late_one", name=active_late[0])
                if late_n <= 3:
                    return _fleet_notice("renew_blk_jobs_late", total=total, late_n=late_n,
                                         late_names=_job_names_head(active_late))
                return _fleet_notice("renew_blk_jobs_late_more", total=total, late_n=late_n,
                                     head=_job_names_head(active_late))
        elif (
            not _external_gpu_proc(status)
            and end and len(etas) == len(running) == total
            and all(eta and (status.get("t") or 0) < eta < end for eta in etas.values())
            and res_entry.get("stage") in ("deadline", "draining", "grace_stop")
            and res_entry.get("state") == "waiting"
            and bool(res_entry.get("deadline"))
            and ("late" in res_entry or "interrupt" in res_entry)
        ):
            return _fleet_notice("renew_blk_jobs_fit", total=total)
    if total <= 3:
        return _fleet_notice("renew_blk_jobs_list", names=_job_names_head(job_names))
    return _fleet_notice("renew_blk_jobs_list_more", head=_job_names_head(job_names), total=total)


def _state_notice(state: str | None, fallback: str) -> str:
    # 状态摘要在每轮逐机计算，沿用现成中文。推送时再读英文词典。
    return i18n.Notice(F.NAMES[state], "notify.state_" + state) if state and state in F.NAMES else fallback


def _host_lease_and_state(s: dict, cfg: dict, hosts_by_id: dict[str, dict], fleet_sts: dict[str, dict],
                          *, boots: dict | None = None, pool_map: dict[str, dict] | None = None,
                          renew_st: dict | None = None) -> tuple[float | None, bool, str, bool, str | None]:
    """一台主机（自用 / 升格池机 / 借用 / 组内）的 (lease_end, 是否满足温和自动续租条件, 占用摘要, 是否 worker 侧, 温和段阻断原因)。
    is_idle 与温和段阻断原因在同一处计算，避免两套口径漂移（#326/#908）；租期统一复用 fleet.effective_started / fleet.lease_end（#904）。
    本地盘策略：算力池受管 SCM 主机无 loss.fatal 时默认忽略 lw.risk，仅在存在 loss.fatal 时拦截；非池自用机看 auto_renew_ignore_mine_lw；其余严格拦 lw.risk。"""
    sid = s["id"]
    worker_side = C.is_fleet_worker_managed(s)
    pid = slot_pool_id(s, pool_map=pool_map)
    boot_map = boots if boots is not None else boot()
    boot_rec = boot_map.get(sid) if isinstance(boot_map, dict) else None
    hid = C.fleet_host_id(s) or sid
    e = hosts_by_id.get(hid) if worker_side else hosts_by_id.get(sid)
    fst = fleet_sts.get(sid) or {}
    if worker_side:
        live = F.worker_fresh(e)
        if s.get("mine"):
            end = (e or {}).get("lease_end")
            if isinstance(e, dict) and ("lease_days" in e or "lease_until" in e):
                days, until = e.get("lease_days"), e.get("lease_until")
            else:
                h_cfg = next((x for x in active_hosts() if str(x.get("id")) == str(sid)), None) or {}
                days, until = h_cfg.get("lease_days"), h_cfg.get("lease_until")
            eff_end = lease_end(F.effective_started(None, host=e, boot_rec=boot_rec), days, until)
            if eff_end is not None and (end is None or eff_end > float(end) + LEASE_PERIOD_TOL_S):
                end = eff_end
        else:
            eff_end = F.lease_end(fst, cfg, host=e, boot_rec=boot_rec)
            snap_end = F._valid_ts((e or {}).get("lease_end"))
            if eff_end is None:
                end = snap_end
            elif snap_end is not None and live and snap_end > eff_end + 60:
                end = snap_end
            else:
                end = eff_end
        if not live:
            return end, False, i18n.Notice("worker 状态不可用", "notify.state_unavailable"), True, "worker 状态不可用"
        st, work = FB.worker_probe_state(e, borrowed=F.borrowed(s))
        lw = _renew_lw(s, e, fst)
        what = "、".join(w["label"] for w in work if w.get("label"))
        summary = what or _state_notice(st, str(st or "状态未知"))
        if st not in ("idle", "keepalive"):
            if st == "job":
                why = _running_jobs_block_why(work, e, hid=hid, end=end, cfg=cfg, renew_st=renew_st)
            elif st == "unknown":
                why = f"有外部 GPU 进程（{what}）" if what else "有外部 GPU 进程"
            else:
                why = F.NAMES.get(st, str(st or "状态未知"))
            return end, False, summary, True, why
        if pid is not None:
            fatal = _renew_fatal((e or {}).get("status") or {}, renew_st, hid)
            if fatal:
                return end, False, summary, True, f"存在不可自愈本地文件依赖（{R._names(fatal)}），需人工处理"
        if lw and lw.get("risk") and not _ignore_renew_lw(s, cfg, pid):
            gb = (lw.get("user") or 0) + (lw.get("shm") or 0)
            return end, False, summary, True, f"本地盘写入 {gb:.1f} GiB"
        return end, True, summary, True, None
    end = F.lease_end(fst, cfg, host=e, boot_rec=boot_rec)
    smp = fst.get("sample") or {}
    lw = F.server_lw(fst)
    low_load = _fleet_low_load(smp, cfg)
    state_key = "down" if fst.get("down") else smp.get("state")
    summary = F._brief_work(smp) if smp.get("work") else _state_notice(state_key, "状态未知")
    if smp and not low_load and smp.get("state") in ("idle", "keepalive"):
        summary = i18n.notice("state_load", summary=summary)
    if fst.get("down") or fst.get("fails"):
        return end, False, summary, False, "连不上"
    if not smp:
        return end, False, summary, False, "尚未探测到状态"
    st = smp.get("state")
    if st not in ("idle", "keepalive"):
        brief = F._brief_work(smp) if smp.get("work") else ""
        if st == "job":
            why = f"在跑实验（{brief}）" if brief else "在跑实验"
        elif st == "unknown":
            why = f"有未识别 GPU 进程（{brief}）" if brief else "有未识别 GPU 进程"
        else:
            why = F.NAMES.get(st, str(st or "状态未知"))
        return end, False, summary, False, why
    if not low_load:
        return end, False, summary, False, "CPU/内存高负载"
    if lw and lw.get("risk"):
        gb = (lw.get("user") or 0) + (lw.get("shm") or 0)
        return end, False, summary, False, f"本地盘写入 {gb:.1f} GiB"
    return end, True, summary, False, None


def _registered_slots(cfg: dict, boots: dict) -> list[dict]:
    """当前在用且没有待删标记的组内与自用槽位。"""
    return [s for s in FB.slots(cfg) if not drop_pending(boots.get(s["id"]))]


def _active_slots(cfg: dict, hosts: list[dict] | None = None) -> tuple[list[dict], dict[str, dict], dict[str, dict]]:
    """全部受管 SCM 主机（自用 + 组内；关了机的已从清单删掉，#632；还没删成的 drop_pending 也不算，自动续租、自动拉起都不碰它）、
    按 id 索引的快照 hosts 与组内探测 state。"""
    hosts_list = hosts if hosts is not None else (snapshot().get("hosts") or [])
    hosts_by_id = {e["id"]: e for e in hosts_list if e.get("id")}
    fleet_sts = F._load_state()
    return _registered_slots(cfg, boot()), hosts_by_id, fleet_sts


def auto_renew_state() -> dict:
    st = load_json(F.state_file("auto_renew.json"), {})
    return {"skip": dict(st.get("skip") or {}), "tried": dict(st.get("tried") or {}),
            "warned": dict(st.get("warned") or {}), "grace_stop": dict(st.get("grace_stop") or {})}


def _tried_mode(ar: dict, sid: str, end: float, mode: str) -> dict | None:
    """取同一主机同一期号在指定段（gentle / force）的尝试记录；换期自动返回 None。"""
    rec = (ar.get("tried") or {}).get(sid)
    if not isinstance(rec, dict) or not _same_period(rec.get("lease_end"), end):
        return None
    sub = rec.get(mode)
    return sub if isinstance(sub, dict) else None


def _mark_auto_try(sid: str, end: int, mode: str, now: float) -> None:
    ts = round(now)
    def f(d: dict[str, Any]) -> None:
        tried = d.setdefault("tried", {})
        cur = tried.get(sid)
        if not isinstance(cur, dict) or not _same_period(cur.get("lease_end"), end):
            cur = cast(dict[str, Any], {"lease_end": end})
        cur[mode] = {"t": ts, "ok": None, "err": None}
        tried[sid] = cur
    F.edit_state("auto_renew.json", f)


def _unmark_auto_try(sid: str, end: int, mode: str) -> None:
    """start() 遇瞬态锁忙未启动后台线程时撤回本次尝试占位，绝不消耗本期尝试配额。"""
    def f(d: dict[str, Any]) -> None:
        tried = d.get("tried")
        if not isinstance(tried, dict):
            return
        cur = tried.get(sid)
        if not isinstance(cur, dict) or not _same_period(cur.get("lease_end"), end):
            return
        cur.pop(mode, None)
        if not any(k in cur for k in ("gentle", "force")):
            tried.pop(sid, None)
    F.edit_state("auto_renew.json", f)


def _finish_auto_try(sid: str, end: int | None, mode: str, *, ok: bool, err: str | None, t: float | None = None) -> None:
    now = round(time.time() if t is None else t)
    def f(d: dict[str, Any]) -> None:
        tried = d.setdefault("tried", {})
        cur = tried.get(sid)
        if not isinstance(cur, dict) or (end and not _same_period(cur.get("lease_end"), end)):
            cur = cast(dict[str, Any], {"lease_end": end})
        prev = cast(dict, cur.get(mode)) if isinstance(cur.get(mode), dict) else {}
        cur[mode] = {"t": prev.get("t") or now, "done_t": now, "ok": ok, "err": err}
        tried[sid] = cur
    F.edit_state("auto_renew.json", f)


def set_skip_renew(sid: str, skip: bool, *, cfg: dict | None = None, hosts: list[dict] | None = None,
                   account: str | None = None, t: float | None = None) -> dict:
    """单台按期切换「本期不续」豁免（绑定当前 lease_end 期号，换期自动失效，#319）。"""
    if not LS.primary():
        raise P.PlatformError(f"设置本期不续没做：{LS.text()}")
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        raise P.PlatformError("主机清单里没有 [fleet] 段")
    slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
    s = next((x for x in slots if x["id"] == sid), None)
    if s is None:
        raise P.PlatformError(f"找不到在用的服务器 {sid}")
    end, _, _, _, _ = _host_lease_and_state(s, cfg, hosts_by_id, fleet_sts, boots=boot())
    if not end:
        raise P.PlatformError(f"{s['holder']}（{sid}）当前没有租期信息，无法设置「本期不续」")
    now = round(time.time() if t is None else t)
    def f(d: dict[str, Any]) -> None:
        sk = d.setdefault("skip", {})
        if skip:
            sk[sid] = {"lease_end": round(end), "by": account, "t": now}
        else:
            sk.pop(sid, None)
    F.edit_state("auto_renew.json", f)
    label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
    msg = f"{label} {'已设「本期不续」（' + fmt_time(end) + ' 到期这一期不自动续租）' if skip else '已取消「本期不续」，恢复参与自动续租'}"
    log_events([{"kind": "auto_renew", "host": sid, "who": account or s.get("holder"), "msg": msg}])
    return view(cfg)


def probe_session(cfg: dict | None = None, *, hosts: list[dict] | None = None, t: float | None = None, client: P.Client | None = None) -> dict:
    """平台登录态低频探活（#319）：
    - 仅主租约节点、已有登录态且无在途平台操作时执行；
    - 每 PROBE_INTERVAL_S（5h）调一次只读 pools()；若开启自动续租且有主机将在 6h 内进入续租窗口，可提前探一次；
    - 认证失效（AuthError）立刻 drop_session 标已掉线并停探；网络超时/5xx 仅记 probe_err 等下轮，绝不重试。"""
    if not LS.primary():
        return {"action": "skip", "reason": "standby"}
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        return {"action": "skip", "reason": "no_cfg"}
    if op().get("active"):
        return {"action": "skip", "reason": "op_active"}
    with _platform_slot() as claimed:
        if not claimed:
            return {"action": "skip", "reason": "busy"}
        if op().get("active"):
            return {"action": "skip", "reason": "op_active"}
        _restore()
        with LOCK:
            cur_cli, cur_at = SESS.get("cli"), SESS.get("at")
        cli = client or cur_cli
        if cli is None:
            return {"action": "skip", "reason": "no_session"}
        now = time.time() if t is None else t
        until = P.token_exp(cli.token, cur_at if cli is cur_cli else None)
        if until is not None and until - now <= 600:
            logout("平台登录已到期，已退出", mark_expired=True, lost_why="登录令牌已到期", lost_kind="ttl", t=now, expect_cli=cli)
            return {"action": "expired"}
        ps = _probe_state()
        last_t = max((cur_at if cli is cur_cli else 0) or 0, ps.get("probe_t") or 0)
        regular_due = (now - last_t) >= PROBE_INTERVAL_S
        pre_targets: dict[str, int] = {}
        if (now - last_t) >= PRE_RENEW_MIN_GAP_S:
            win_s = float(cfg.get("auto_renew_h", 24)) * 3600
            slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
            pool_map, hosts_cfg = _pools_safe(), _hosts_cfg_map()
            boots = boot()
            probed = ps.get("pre_probed") or {}
            for s in slots:
                en, _ = slot_auto_renew_enabled(s, cfg, pool_map=pool_map, hosts_cfg=hosts_cfg)
                if not en:
                    continue
                end, _, _, _, _ = _host_lease_and_state(s, cfg, hosts_by_id, fleet_sts, boots=boots, pool_map=pool_map)
                if not end or end <= now:
                    continue
                if end - win_s - now <= PRE_RENEW_PROBE_S and not _same_period(probed.get(s["id"]), end):
                    pre_targets[s["id"]] = round(end)
        if not regular_due and not pre_targets:
            return {"action": "skip", "reason": "not_due"}
        try:
            rows = cli.pools()
        except P.AuthError as x:
            err = str(x)
            logout(f"平台登录探活失效，已退出：{err}", mark_expired=True, lost_why=err, t=now, expect_cli=cli)
            return {"action": "auth_failed", "error": err}
        except (P.PlatformError, OSError) as x:
            err = str(x)
            def upd_err(d: dict[str, Any], err: str = err) -> None:
                with LOCK:
                    if client is None and SESS.get("cli") is not cli:
                        return
                d.update(probe_t=round(now), probe_err=err)
            F.edit_state("session_probe.json", upd_err)
            return {"action": "error", "error": err}
        if isinstance(rows, list):
            FB.merge_pool_rows(rows, now)                 # 零额外平台请求：顺手把探活拿回的池余量落盘（#328）
        def upd(d: dict[str, Any]) -> None:
            with LOCK:
                if client is None and SESS.get("cli") is not cli:
                    return
            d.update(probe_t=round(now), probe_err=None, lost_at=None, lost_why=None, lost_kind=None)
            if pre_targets:
                d.setdefault("pre_probed", {}).update(pre_targets)
        F.edit_state("session_probe.json", upd)
        return {"action": "ok", "pre": sorted(pre_targets)}


def _relogin_failure(x: Exception, cfg: dict, now: float, gen0: int, reason: str) -> dict:
    """续登占位期间核对会话变化和退避状态，给出本轮结果。"""
    err = str(x)
    if isinstance(x, TransientBusyError) or "正在自动登录平台" in err:
        if "正在操作平台" in err:
            return {"action": "skip", "reason": "op_active"}
        return {"action": "skip", "reason": "busy"}
    if "正在操作平台" in err:
        return {"action": "skip", "reason": "op_active"}
    if "已手动退出" in err or "已放弃写入" in err:
        return {"action": "skip", "reason": "manual_logout"}
    if "自动续登已熔断，跳过" in err:
        return {"action": "skip", "reason": "tripped"}
    if "自动续登冷却中，跳过" in err:
        return {"action": "skip", "reason": "cooldown"}
    if "自动续登退避中，跳过" in err:
        return {"action": "skip", "reason": "backoff"}
    if "会话已恢复正常，跳过" in err:
        return {"action": "skip", "reason": "ok"}
    with LOCK:
        gen_changed = int(SESS.get("gen") or 0) != gen0
    after_s = session(now, cfg)
    if gen_changed:
        if after_s["manual_logout"]:
            return {"action": "skip", "reason": "manual_logout"}
        if after_s["state"] == "ok":
            return {"action": "skip", "reason": "ok"}
    if after_s["relogin_state"] == "backoff" and after_s.get("backoff"):
        bo = after_s["backoff"]
        return {"action": "backoff", "reason": reason, "attempts": bo["attempts"],
                "next_retry_at": bo["next_retry_at"], "error": err}
    return {"action": "failed", "reason": reason, "error": err}


def auto_relogin_tick(cfg: dict | None = None, *, hosts: list[dict] | None = None, t: float | None = None,
                      password: Callable[[str], str] = P.password, client_factory: Callable[[str], P.Client] | None = None) -> dict:
    """平台登录态自动续登调度（#917/#934）：
    - 仅主租约节点、开启 [fleet].auto_relogin、无在途平台操作且服务未准备重启时执行；
    - 覆盖三类触发：临期平滑换新令牌（until - now <= lead_h）、已掉线自动恢复（expired）、启动后无会话初始化登录（none 且非手动退出）；
    - 防异地登录死循环互踢：短于 cool_min 分钟再掉线立即进入冷却暂停，2 小时窗口内掉线续登满 RELOGIN_STORM_MAX 次后再掉线升级熔断；
    - 失败原因二分：A 类确定性错误立即永久硬熔断（0 重试），B 类瞬态平台/网络故障按 1h → 2h → 4h 退避最多自动重试 3 次，全败升级硬熔断。"""
    if not LS.primary():
        return {"action": "skip", "reason": "standby"}
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        return {"action": "skip", "reason": "no_cfg"}
    if not cfg.get("auto_relogin", True):
        return {"action": "skip", "reason": "disabled"}
    if op().get("active") or DP.restarting():
        return {"action": "skip", "reason": "op_active"}
    try:
        platform_conf(cfg)
    except (P.PlatformError, C.ConfigError):
        return {"action": "skip", "reason": "no_platform_conf"}
    with _platform_slot() as claimed:
        if not claimed:
            return {"action": "skip", "reason": "busy"}
        if op().get("active") or DP.restarting():
            return {"action": "skip", "reason": "op_active"}
        now = UT.now() if t is None else t
        _restore()
        with LOCK:
            gen0 = int(SESS.get("gen") or 0)
        sess = session(now, cfg)
        if sess["tripped"]:
            return {"action": "skip", "reason": "tripped"}
        if sess["relogin_state"] == "cooldown":
            return {"action": "skip", "reason": "cooldown"}
        if sess["manual_logout"]:
            return {"action": "skip", "reason": "manual_logout"}
        if sess["relogin_state"] == "backoff":
            bo = sess.get("backoff") or {}
            nxt = bo.get("next_retry_at")
            if nxt is not None and float(nxt) > now:
                return {"action": "skip", "reason": "backoff", "attempts": bo.get("attempts", 0), "next_retry_at": nxt}
        st = sess["state"]
        if st == "ok":
            return {"action": "skip", "reason": "ok"}
        last_rl = sess.get("relogin_at")
        in_min_gap = bool(last_rl is not None and (now - float(last_rl)) < RELOGIN_MIN_GAP_S)
        if st == "expiring":
            if in_min_gap:
                return {"action": "skip", "reason": "min_gap"}
            reason = "expiring"
        elif st == "expired":
            ps = _probe_state()
            # 令牌自然到期（内存未登出且剩 ≤10m，或 probe_session 记 lost_kind="ttl"）走临期平滑换新，不计入异地互踢 kick_ts；
            # 但同样严格受 RELOGIN_MIN_GAP_S 最小间隔保护：短寿令牌未满最小间隔即自然到期时直接熔断，杜绝每几分钟连登风暴
            if sess.get("logged_in") or ps.get("lost_kind") == "ttl":
                if in_min_gap:
                    why = f"平台登录令牌有效期过短（距上次登录不足 {RELOGIN_MIN_GAP_S // 60} 分钟即自然到期），已暂停自动续登"
                    if not _trip_relogin(why, kind="short_token", t=now, expect_gen=gen0):
                        return {"action": "skip", "reason": "manual_logout"}
                    return {"action": "tripped", "kind": "short_token", "error": why}
                reason = "expiring"
            else:
                rl = cast(dict, ps.get("relogin")) if isinstance(ps.get("relogin"), dict) else {}
                kick_ts = [int(x) for x in (rl.get("kick_ts") or []) if isinstance(x, (int, float)) and now - float(x) <= RELOGIN_STORM_WIN_S]
                cool_s = int(sess["cool_min"]) * 60
                if len(kick_ts) >= RELOGIN_STORM_MAX:
                    why = f"近 {RELOGIN_STORM_WIN_S // 3600} 小时内多次被异地登录踢下线，已暂停自动续登，请核查共用账号是否在别处使用"
                    if not _trip_relogin(why, kind="kick_storm", t=now, expect_gen=gen0):
                        return {"action": "skip", "reason": "manual_logout"}
                    return {"action": "tripped", "kind": "kick_storm", "error": why}
                if kick_ts and (now - kick_ts[-1]) < cool_s:
                    until_cool = round(now + cool_s)
                    why = f"短时间内再次被异地登录踢下线，暂停自动续登 {sess['cool_min']} 分钟，请核查共用账号是否在别处使用"
                    aborted_cool = False

                    def upd(d: dict[str, Any]) -> None:
                        nonlocal aborted_cool
                        with LOCK:
                            if int(SESS.get("gen") or 0) != gen0 or _is_mem_manual_logout():
                                aborted_cool = True
                                return
                        r = d.setdefault("relogin", {})
                        r.update(cooldown_until=until_cool, cooldown_why=why, kick_ts=kick_ts)
                    F.edit_state("session_probe.json", upd)
                    if aborted_cool:
                        return {"action": "skip", "reason": "manual_logout"}
                    log_events([{"kind": "login", "msg": f"平台自动续登进入冷却：{why}"}])
                    return {"action": "cooldown", "until": until_cool, "error": why}
                reason = "expired"
        else:
            if in_min_gap:
                return {"action": "skip", "reason": "min_gap"}
            reason = "init"
        try:
            _auto_login(cfg, reason=reason, trigger="auto", password=password, client_factory=client_factory,
                        t=now, _claimed=True, expect_gen=gen0)
        except (P.PlatformError, OSError, http.client.HTTPException) as x:
            return _relogin_failure(x, cfg, now, gen0, reason)
        return {"action": "ok", "reason": reason}


def session_notices(cfg: dict | None = None, hosts: list[dict] | None = None, *, t: float | None = None) -> list[str]:
    """平台登录态节制提醒（#319、#748、#917、#934）：
    - 自动续登已熔断（tripped）：按 tripped:<tripped_at> 去重推一次性告警（无密码且未开自动运维且无临期主机且未曾登录时不打扰）；
    - 自动续登退避自愈（backoff）：首轮有临期主机或抢卡任务、或连续失败至少两次时，按轮次生成常规回执；
    - 自动续登处于异地互踢冷却（cooldown）：按 cooldown:<cooldown_until> 去重推一次性告警；
    - 自动续登关闭或手动退出时，沿用临期/失效/未登录节制提醒，引导一键重连或开启自动续登（不再出现手动补登/验证码文案）。"""
    if not LS.primary():
        return []
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        return []
    now = UT.now() if t is None else t
    sess = session(now, cfg)
    st = sess["state"]
    rl_st = sess["relogin_state"]
    slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
    pool_map, hosts_cfg = _pools_safe(), _hosts_cfg_map()
    _, auto_renew = _auto_renew_enabled_map(cfg, slots=slots, pool_map=pool_map, hosts_cfg=hosts_cfg)
    auto_recover = bool(cfg.get("auto_recover"))
    auto_grab = any(x.get("status") == "waiting" or x.get("status") in FG.ACTIVE_EXEC_STATUSES
                    for x in FG.load_state(strict=False)["tasks"])
    auto_on = auto_renew or auto_recover or auto_grab
    boots = boot()
    due = []
    for s in slots:
        end, _, _, _, _ = _host_lease_and_state(s, cfg, hosts_by_id, fleet_sts, boots=boots, pool_map=pool_map)
        if end and 0 < end - now <= SESSION_NOTIFY_DUE_S:
            label = s["label"] if s.get("mine") else f"{s['holder']}（{s['id']}）"
            due.append((end, i18n.notice("login_due_item", label=label, hours=f"{max(0.1, (end - now) / 3600):.1f}")))
    due.sort(key=lambda x: x[0])
    extra = i18n.notice("login_extra", count=len(due)) if len(due) > 4 else ""
    due_tail = i18n.notice("login_due", hosts=i18n.notice_parts([x[1] for x in due[:4]], separator="list_parts"), extra=extra) if due else ""
    auto_label = i18n.notice("login_both" if auto_renew and auto_recover else
                             "login_restart" if auto_recover else "login_auto" if auto_renew else "login_ops")

    if auto_grab:
        auto_label = i18n.notice("login_more", action=auto_label) if auto_renew or auto_recover else i18n.notice("login_grab")
    ps = _probe_state()
    prev = ps.get("notified") or {}

    def _emit(nkey: str, msg: str) -> list[str]:
        if prev.get("key") == nkey and now - (prev.get("t") or 0) < 12 * 3600:
            return []
        F.edit_state("session_probe.json", lambda d: d.update(notified={"key": nkey, "t": round(now)}))
        return [msg]

    if rl_st == "tripped":
        if sess.get("tripped_kind") == "no_password" and not auto_on and not due and st == "none":
            return []
        why = sess.get("tripped_why") or i18n.notice("login_unknown")
        return _emit(
            f"tripped:{round(sess.get('tripped_at') or 0)}",
            i18n.notice("login_trip", severity="urgent", reason=why, due=due_tail),
        )
    if rl_st == "backoff":
        bo = sess.get("backoff") or {}
        att = int(bo.get("attempts") or 0)
        mx = int(bo.get("max_attempts") or len(RELOGIN_BACKOFF_DELAYS))
        next_at = bo.get("next_retry_at")
        why = bo.get("last_error") or i18n.notice("login_network")
        if att <= 1 and not due and not auto_grab:
            return []
        next_txt = i18n.notice("login_at", time=fmt_time(next_at)) if next_at else i18n.notice("login_wait")
        nkey = f"backoff:{att}:{round(next_at or 0)}{':due' if (att <= 1 and due) else ''}"
        return _emit(
            nkey,
            i18n.notice("login_retry", severity="info", attempt=att, max=mx, next=next_txt, reason=why, due=due_tail),
        )
    if rl_st == "cooldown":
        why = sess.get("cooldown_why") or i18n.notice("login_other")
        until_t = sess.get("cooldown_until")
        until_txt = i18n.notice("login_cool", time=fmt_time(until_t)) if until_t else ""
        return _emit(
            f"cooldown:{round(until_t or 0)}",
            i18n.notice("login_pause", until=until_txt, reason=why, due=due_tail),
        )
    if rl_st == "ok" and not (auto_grab and st in ("none", "expired")):
        return []
    if st not in ("expired", "expiring") and not (auto_on and st == "none"):
        return []
    if not due and st != "expiring" and not auto_on:
        return []
    if st == "expiring":
        nkey = f"expiring:{round(sess['until'] or 0)}"
        left_h = max(0.1, ((sess["until"] or now) - now) / 3600)
        return _emit(
            nkey,
            i18n.notice("login_expiring", until=fmt_time(sess['until']), hours=f'{left_h:.1f}', due=due_tail, action=auto_label),
        )
    if st == "expired":
        nkey = f"expired:{round(sess['lost_at'] or 0)}"
        return _emit(
            nkey,
            i18n.notice("login_expired", due=due_tail, action=auto_label),
        )
    nkey = f"none:{int(now // (6 * 3600))}"
    hint = i18n.notice("login_manual" if rl_st == "manual_logout" else "login_out")
    return _emit(nkey, i18n.notice("login_none", hint=hint, due=due_tail, action=auto_label))


def _force_renew(cfg: dict, candidate: _Candidate, sid: str, label: str, now: float, logged_in: bool,
                 same_warn: bool, warned: dict, *, start_fn: _Start | None, alert: _Alert) -> bool:
    """返回是否结束本轮。登录失效时仍需检查后续主机。"""
    left, end, s, _, summary, _, _ = candidate
    if not logged_in:
        if not (same_warn and warned.get("kind") == "auth_lost"):
            F.edit_state("auto_renew.json", lambda d, sid=sid, end=end: d.setdefault("warned", {}).__setitem__(
                sid, {"lease_end": round(end), "kind": "auth_lost", "t": round(now)}))
            left_m = max(1, round(left / 60))
            msg = i18n.notice("force_auth", severity=lease_severity(end, now), label=label, minutes=left_m, end=fmt_time(end))
            holder_msg = i18n.notice("force_auth_holder", severity=lease_severity(end, now), label=label, minutes=left_m, end=fmt_time(end))
            log_events([{"kind": "lease", "host": sid, "who": s.get("holder"), "msg": msg}])
            alert(s, msg, holder_msg)
        return False
    if start_fn is None and _platform_busy():
        log(f"自动强续 {label}：平台会话正忙，本轮暂缓，下一轮继续")
        return True
    _mark_auto_try(sid, round(end), "force", now)
    audit_msg = i18n.notice("force_start", label=label, minutes=max(1, round(left / 60)), end=fmt_time(end), summary=summary)
    try:
        (start_fn or start)("renew", cfg, ids=[sid], ack=[sid],
                            auto_mode="force", auto_end=round(end), auto_summary=summary)
    except Exception as x:  # noqa: BLE001 — 瞬态锁忙暂缓不耗配额，真实启动失败即熔断不重试
        if _is_transient_start_busy(x):
            _unmark_auto_try(sid, round(end), "force")
            log(f"自动强续 {label} 暂缓：{x}（保留本期强续机会，下一轮继续）")
            return not isinstance(x, MaintenanceBusyError)
        _finish_auto_try(sid, round(end), "force", ok=False, err=str(x), t=now)
        err_msg = i18n.notice("force_fail", severity="urgent", label=label, reason=x)
        log_events([{"kind": "auto_force_renew", "host": sid, "who": s.get("holder"), "msg": err_msg}])
        alert(s, err_msg)
        return True
    log_events([{"kind": "auto_force_renew", "host": sid, "who": s.get("holder"), "msg": audit_msg}])
    alert(s, audit_msg)
    return True


def _warn_force_renew(cfg: dict, candidate: _Candidate, sid: str, label: str, now: float,
                      force_s: float, alert: _Alert) -> None:
    left, end, s, _, summary, _, _ = candidate
    F.edit_state("auto_renew.json", lambda d, sid=sid, end=end: d.setdefault("warned", {}).__setitem__(
        sid, {"lease_end": round(end), "kind": "force_warn", "t": round(now)}))
    left_m = max(1, round(left / 60))
    fm = int(cfg.get("force_renew_min", 30))
    force_at = i18n.notice("force_at", time=fmt_time(end - force_s, date=False)) if force_s > 0 else ""
    msg = i18n.notice("force_warn", severity=lease_severity(end, now), label=label, left=left_m, end=fmt_time(end), summary=summary, minutes=fm, at=force_at)
    holder_msg = i18n.notice("force_warn_holder", severity=lease_severity(end, now), label=label, left=left_m, end=fmt_time(end), summary=summary, minutes=fm)
    log_events([{"kind": "lease", "host": sid, "who": s.get("holder"), "msg": msg}])
    alert(s, msg, holder_msg)


def _pending_grace_jobs(run_jobs: list[dict], prev_keys: set[str]) -> tuple[list[tuple[str, dict]], list[str]]:
    pending_jobs: list[tuple[str, dict]] = []
    skip_bnd: list[str] = []
    for j in run_jobs:
        smode = str(j.get("stop") or "boundary").strip()
        jname = str(j.get("name") or "?")
        if smode != "term" and not smode.startswith("file:"):
            skip_bnd.append(jname)
            continue
        t0_raw = j.get("t0")
        t0_s = (
            str(round(float(t0_raw)))
            if isinstance(t0_raw, (int, float)) and not isinstance(t0_raw, bool) and math.isfinite(float(t0_raw))
            else ""
        )
        jkey = f"{j.get('project') or ''}/{jname}:{j.get('pid')}:{t0_s}"
        if jkey in prev_keys:
            continue
        pending_jobs.append((jkey, j))
    return pending_jobs, skip_bnd


def _save_grace_stop(ar: dict, sid: str, hid: str, rec_gs: dict) -> None:
    F.edit_state("auto_renew.json", lambda d, sid=sid, hid=hid, r=rec_gs: (
        d.setdefault("grace_stop", {}).__setitem__(sid, r),
        d["grace_stop"].__setitem__(hid, r) if hid != sid else None,
    ))
    ar["grace_stop"][sid] = rec_gs
    if hid != sid:
        ar["grace_stop"][hid] = rec_gs


def _send_grace_stops(pending_jobs: list[tuple[str, dict]], hid: str, hc: dict, e_host: dict | None,
                      caps: _Caps, stop_fn: _Stop) -> tuple[list[str], set[str], set[str], list[str]]:
    new_sent_names: list[str] = []
    new_sent_keys: set[str] = set()
    perm_skip_keys: set[str] = set()
    skip_other: list[str] = []
    for jkey, j in pending_jobs:
        jname = str(j.get("name") or "?")
        try:
            res = stop_fn(hid, j, actor="auto_renew", home=hc.get("worker_home") or (e_host or {}).get("worker_home"), caps=caps)
            if isinstance(res, dict) and res.get("ok"):
                new_sent_names.append(jname)
                new_sent_keys.add(jkey)
            else:
                sk_code = (res or {}).get("skipped")
                if sk_code in ("boundary", "old_worker", "no_pid", "invalid_job", "no_home"):
                    perm_skip_keys.add(jkey)
                skip_other.append(f"{jname}（{(res or {}).get('reason', '未发送')}）")
        except Exception as x:  # noqa: BLE001 — 单条优雅停失败记录日志，不写死 sent_keys 以便下轮补发
            log(f"续租优雅停 {hid}:{jname} 失败：{x}")
            skip_other.append(f"{jname}（{x}）")
    return new_sent_names, new_sent_keys, perm_skip_keys, skip_other


def _renew_grace_stop(candidate: _Candidate, sid: str, hid: str, label: str, now: float, ar: dict, e_host: dict | None,
                      hosts_cfg: dict, drain_s: float, *, rst: dict, use_ovr: R.Override, grace_stop_fn: _Stop | None, out: list[str]) -> bool:
    """处理本期尚未发过优雅停的任务。缺少能力或排空失败时返回 True，跳过当前主机。"""
    left, end, s, _, _, _, _ = candidate
    if F.worker_fresh(e_host):
        st_obj = (e_host or {}).get("status") or {}
        run_jobs = [j for j in (st_obj.get("running") or []) if isinstance(j, dict) and not j.get("hold")]
        gs_prev = (ar.get("grace_stop") or {}).get(sid) or (ar.get("grace_stop") or {}).get(hid)
        same_gs = isinstance(gs_prev, dict) and _same_period(gs_prev.get("lease_end"), end)
        # 兼容历史无 sent_keys 字段的同租期记录：避免升级瞬间对旧记录整机重发
        legacy_done = same_gs and "sent_keys" not in cast(dict, gs_prev)
        if run_jobs and not legacy_done:
            prev_keys = set(cast(dict, gs_prev).get("sent_keys") or ()) if same_gs else set()
            prev_jobs = list(cast(dict, gs_prev).get("jobs") or ()) if same_gs else []
            prev_skipped = list(cast(dict, gs_prev).get("skipped") or ()) if same_gs else []
            pending_jobs, skip_bnd = _pending_grace_jobs(run_jobs, prev_keys)
            if pending_jobs:
                from . import queuectl as QCTL
                from .worker import common as _WC
                stop_fn = grace_stop_fn or QCTL.graceful_stop_job
                hc = hosts_cfg.get(hid) or {}
                caps = st_obj.get("caps") if isinstance(st_obj.get("caps"), (list, tuple, set)) else None
                # 双重防守①：锁 drain 前先核对目标 worker 是否已上报 gstop1 能力，旧 worker 绝不提前锁卡空烧
                if not isinstance(caps, (list, tuple, set)) or _WC.GRACE_STOP_CAP not in caps:
                    merged_keys = sorted(prev_keys | {jk for jk, _ in pending_jobs})
                    merged_skipped = list(dict.fromkeys([*prev_skipped, *skip_bnd]))
                    rec_gs = {
                        "lease_end": round(end), "t": round(now),
                        "jobs": prev_jobs, "sent_keys": merged_keys, "skipped": merged_skipped,
                    }
                    _save_grace_stop(ar, sid, hid, rec_gs)
                    log(f"续租优雅停 {label}：目标 worker 未报 {_WC.GRACE_STOP_CAP} 能力，跳过提前排空与优雅停")
                    return True
                # 发优雅停前必先确认已锁 drain，防任务退出后瞬间放行新任务；锁 drain 失败直接中止不发优雅停
                cur_ovrs = st_obj.get("overrides") or []
                locked_gs_now = False
                if not any(isinstance(o, dict) and o.get("kind") == "drain" and o.get("target") is None for o in cur_ovrs):
                    ok_dr, _ = R.lock_drain(hid, end, reason="grace_stop", ovr=use_ovr, drain_s=drain_s, t=now, expected=rst)
                    if not ok_dr:
                        log(f"续租优雅停 {label}：下发 drain 锁失败，本轮暂不发优雅停")
                        return True
                    locked_gs_now = True
                new_sent_names, new_sent_keys, perm_skip_keys, skip_other = _send_grace_stops(
                    pending_jobs, hid, hc, e_host, caps, stop_fn,
                )
                merged_jobs = list(dict.fromkeys([*prev_jobs, *new_sent_names]))
                # 双重防守②：本轮在尚未到硬排空时刻（left > drain_s）刚锁了 grace_stop drain 但实际 0 任务发出，立即回滚回 deadline 防空烧
                if locked_gs_now and left > drain_s and not merged_jobs:
                    R.unlock_idle_drain(hid, end, ovr=use_ovr, drain_s=drain_s, t=now, reasons=("grace_stop",))
                # 仅落盘已成功发送与不可恢复跳过的任务键；瞬时失败的任务留待后续轮次补发
                if new_sent_keys or perm_skip_keys:
                    merged_keys = sorted(prev_keys | new_sent_keys | perm_skip_keys)
                    merged_skipped = list(dict.fromkeys([*prev_skipped, *skip_bnd]))
                    rec_gs = {
                        "lease_end": round(end), "t": round(now),
                        "jobs": merged_jobs, "sent_keys": merged_keys, "skipped": merged_skipped,
                    }
                    _save_grace_stop(ar, sid, hid, rec_gs)
                if new_sent_names:
                    bnd_tail = i18n.notice("renew_grace_skip", jobs=i18n.notice_parts(skip_bnd, separator="list_parts")) if skip_bnd and not prev_jobs else ""
                    act_lbl = i18n.notice("renew_grace_act_retry" if prev_jobs else "renew_grace_act_first")
                    gmsg = i18n.notice("renew_grace_stop", label=label, jobs=i18n.notice_parts(new_sent_names, separator="list_parts"),
                                       action=act_lbl, skipped=bnd_tail)
                    log_events([{"kind": "auto_renew", "host": sid, "who": s.get("holder"), "msg": gmsg}])
                    out.append(gmsg)
                elif skip_other:
                    log(f"续租优雅停 {hid} 未能发送：{'；'.join(skip_other)}")
            elif not same_gs:
                # 首次扫描且全为 boundary 不可中断任务：落盘空 jobs 记录（renew.py 依赖 jobs 非空不误展 grace_stop）
                rec_gs = {"lease_end": round(end), "t": round(now), "jobs": [], "sent_keys": [], "skipped": skip_bnd}
                _save_grace_stop(ar, sid, hid, rec_gs)
    return False


def _gentle_renew(cfg: dict, candidate: _Candidate, sid: str, hid: str, label: str, now: float, is_scm: bool,
                  hosts_by_id: dict, rst: dict, drain_s: float, *, ovr_fn: R.Override | None, use_ovr: R.Override, start_fn: _Start | None, out: list[str]) -> bool:
    """返回是否结束本轮。排空锁下发失败时继续检查下一台。"""
    left, end, s, _, summary, _, pid = candidate
    if start_fn is None and _platform_busy():
        log(f"自动续租 {label}：平台会话正忙，本轮暂缓，下一轮继续")
        return True
    # S2 原子先锁 drain（#908）：受管 SCM 主机发起温和续租前必先落盘 drain 锁住 worker，彻底消除抢跑短任务熔断竞态
    locked_now_idle = False
    if is_scm and (pid is not None or ovr_fn is not None or start_fn is None):
        e_host = hosts_by_id.get(hid) or {}
        cur_ovrs = (e_host.get("status") or {}).get("overrides") or []
        has_drain_ovr = any(isinstance(o, dict) and o.get("kind") == "drain" and o.get("target") is None for o in cur_ovrs)
        cur_res = (rst.get("res") or {}).get(hid) or {}
        if not has_drain_ovr or cur_res.get("mode") != "drain":
            dr_reason = "deadline_reached" if left <= drain_s else "idle_fast"
            ok_dr, _ = R.lock_drain(hid, end, reason=dr_reason, ovr=use_ovr, drain_s=drain_s, t=now, expected=rst)
            if not ok_dr:
                log(f"自动续租 {label}：下发 drain 锁失败，本轮暂不发起续租")
                return False
            locked_now_idle = dr_reason == "idle_fast"
    _mark_auto_try(sid, round(end), "gentle", now)
    msg = f"空闲自动续租：{label} 剩 {left / 3600:.1f} 小时到期（{fmt_time(end)}），当前空闲（{summary}）"
    ignore_lw = _ignore_renew_lw(s, cfg, pid)
    try:
        (start_fn or start)("renew", cfg, ids=[sid], ack=[],
                            auto_mode="gentle", auto_end=round(end), auto_summary=summary,
                            ignore_lw=ignore_lw)
    except Exception as x:  # noqa: BLE001 — 瞬态锁忙暂缓不耗配额，真实启动失败即熔断不重试
        if locked_now_idle and left > drain_s:
            R.unlock_idle_drain(hid, end, ovr=use_ovr, drain_s=drain_s, t=now)
        if _is_transient_start_busy(x):
            _unmark_auto_try(sid, round(end), "gentle")
            log(f"自动续租 {label} 暂缓：{x}（保留本期尝试机会，下一轮继续）")
            return not isinstance(x, MaintenanceBusyError)
        _finish_auto_try(sid, round(end), "gentle", ok=False, err=str(x), t=now)
        out.append(i18n.notice("renew_auto_fail", severity="urgent", label=label, reason=x))
        return True
    log_events([{"kind": "auto_renew", "host": sid, "who": s.get("holder"), "msg": msg}])
    return True


def _renew_candidates(cfg: dict, slots: Iterable[dict], now: float, hosts_by_id: dict, fleet_sts: dict,
                      boots: dict, pool_map: dict, hosts_cfg: dict, rst: dict, ar: dict, force_s: float) -> list[_Candidate]:
    """续租与抢卡避让共用。本期强续失败不再占窗口，已认领未结束的强续仍占窗口。"""
    ar_rec = auto_recover_state()
    cands = []
    maintaining = C.maintenance_hosts(renewal=True)
    for s in slots:
        en, pid = slot_auto_renew_enabled(s, cfg, pool_map=pool_map, hosts_cfg=hosts_cfg)
        if not en or _pending_service(s, boots.get(s["id"], {})):
            continue
        sid0 = s["id"]
        hid0 = C.fleet_host_id(s) or sid0
        if sid0 in maintaining or hid0 in maintaining:
            continue
        if _is_unresolved_submit((ar_rec.get("tried") or {}).get(sid0)) or (
                hid0 != sid0 and _is_unresolved_submit((ar_rec.get("tried") or {}).get(hid0))):
            continue
        end, is_idle, summary, worker_side, _ = _host_lease_and_state(
            s, cfg, hosts_by_id, fleet_sts, boots=boots, pool_map=pool_map, renew_st=rst,
        )
        if not end or end <= now or _renew_skipped(ar, sid0, hid0, end):
            continue
        if any((_tried_mode(ar, sid0, end, mode) or {}).get("ok") is True for mode in ("gentle", "force")):
            continue
        if end - now <= force_s and (_tried_mode(ar, sid0, end, "force") or {}).get("ok") is False:
            continue
        cands.append((end - now, end, s, is_idle, summary, worker_side, pid))
    return cands


def auto_renew_tick(cfg: dict | None = None, hosts: list[dict] | None = None, *, t: float | None = None,
                    start_fn: _Start | None = None, notify_fn: _Notify | None = None, ovr_fn: R.Override | None = None, grace_stop_fn: _Stop | None = None) -> list[str]:
    """四阶段算力池优雅自动续租 + 组内两段式自动续租主调度（#319/#908）：
    - 仅主租约节点、无在途平台操作、服务未准备重启时执行；
    - 开关解耦：算力池受管 SCM 常驻主机由 pool_auto_renew（默认 True，支持池级/单机/本期不续关闭）控制；
      未入池组内他人机、借用机与非池自用机仍严格由 [fleet].auto_renew（默认 False）控制；
    - 候选按剩余租期最短排序，单轮最多触发 1 台续租（与人工平台操作共用 op.json 串行锁）；
    - S1→S2→S3：算力池 SCM 主机发起温和续租前必先原子落盘 drain（R.lock_drain）防抢跑竞态，无 loss.fatal 默认忽略 lw.risk；
      同池 max_draining=1 错峰（逼近 drain_h 或 force_warn_min 临期红线豁免）；
    - S4 撞红线：T-60m 预警 → T-40m 仅向受管 SCM 主机上已声明 --stop term / --stop file:<path> 的阻塞任务发一次优雅停（绝不打断 boundary，
      绝不碰未入池他人机与借用机）→ T-30m 仍未清空走 force 强续保卡 + 审计通知。"""
    if not LS.primary():
        return []
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        return []
    if op().get("active") or DP.restarting():
        return []
    now = time.time() if t is None else t
    win_s = float(cfg.get("auto_renew_h", 24)) * 3600
    drain_s = R.drain_margin_s(cfg)
    warn_s = float(cfg.get("force_warn_min", 60)) * 60
    grace_s = float(cfg.get("grace_stop_min", 40)) * 60
    force_s = float(cfg.get("force_renew_min", 30)) * 60
    slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
    pool_map, hosts_cfg = _pools_safe(), _hosts_cfg_map()
    boots = boot()
    rst = R.state()
    ar = auto_renew_state()
    sess = session(now, cfg)
    logged_in = bool(sess["logged_in"] and sess["state"] != "expired")
    cands = _renew_candidates(cfg, slots, now, hosts_by_id, fleet_sts, boots, pool_map, hosts_cfg, rst, ar, force_s)
    if not cands:
        return []
    cands.sort(key=lambda x: x[0])

    out: list[str] = []
    use_ovr = ovr_fn or R._ovr

    def _alert_holder_and_admin(s: dict, msg: str, holder_msg: str | None = None) -> None:
        out.append(msg)
        accts = F.holder_notify_accounts(s)
        if accts:
            hmsg = holder_msg or msg
            if notify_fn is not None:
                notify_fn([hmsg], to=accts)
            else:
                notify([hmsg], to=accts, cat="host_lease")

    for candidate in cands:
        left, end, s, is_idle, summary, worker_side, pid = candidate
        sid = s["id"]
        hid = C.fleet_host_id(s) or sid
        is_scm = C.is_scm_slot(s)
        label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
        if FG.grab_active_for(sid) is not None:
            continue
        gentle_rec = _tried_mode(ar, sid, end, "gentle")
        force_rec = _tried_mode(ar, sid, end, "force")
        warned = ar["warned"].get(sid) or {}
        same_warn = _same_period(warned.get("lease_end"), end)

        # S4-c：临期强续保卡（与第一段按段独立熔断，且豁免池级 max_draining=1 防掉卡）
        if force_s > 0 and left <= force_s:
            if force_rec is not None:
                continue
            if _force_renew(cfg, candidate, sid, label, now, logged_in, same_warn, warned,
                            start_fn=start_fn, alert=_alert_holder_and_admin):
                break
            continue

        # S4-a：到期前 force_warn_min 分钟预警（发完预警后不阻断落入 S4-b 优雅停或 S3 温和续租，#326/#908）
        if warn_s > 0 and left <= warn_s:
            if not (same_warn and warned.get("kind") in ("force_warn", "auth_lost")):
                _warn_force_renew(cfg, candidate, sid, label, now, force_s, _alert_holder_and_admin)

        # S4-b：T-40m 优雅停兜底（#908）：仅限受管 SCM 常驻/升格池机，且受温和续租窗口 win_s 夹紧（绝不在温和窗口外提前锁卡空烧）
        grace_win_s = min(grace_s, win_s) if win_s > 0 else 0.0
        if is_scm and grace_win_s > force_s and left <= grace_win_s and not is_idle:
            e_host = hosts_by_id.get(hid)
            skip_host = _renew_grace_stop(candidate, sid, hid, label, now, ar, e_host, hosts_cfg, drain_s,
                                          rst=rst, use_ovr=use_ovr, grace_stop_fn=grace_stop_fn, out=out)
            if skip_host:
                continue

        # S1/S2/S3：温和空闲自动续租（同期本段最多 1 次，失败即熔断本段不重试）
        if win_s > 0 and left <= win_s and is_idle:
            if gentle_rec is not None or not logged_in:
                continue
            # 池级滚动错峰 max_draining = 1（临期红线 left <= drain_s 或 left <= warn_s 豁免防掉卡）
            if pid is not None:
                urgent = (drain_s > 0 and left <= drain_s) or (warn_s > 0 and left <= warn_s)
                if not urgent:
                    other_dr = [
                        x for x in pool_draining_hosts(
                            pid, renew_st=rst, pool_map=pool_map, hosts_cfg=hosts_cfg, cfg=cfg,
                        ) if x != hid
                    ]
                    if other_dr:
                        continue
            if _gentle_renew(cfg, candidate, sid, hid, label, now, is_scm, hosts_by_id, rst, drain_s,
                             ovr_fn=ovr_fn, use_ovr=use_ovr, start_fn=start_fn, out=out):
                break
    return out


# ---------- 平台异常停机自动核对并重新开机保卡（#321/#1096） ----------
def auto_recover_state() -> dict:
    st = load_json(F.state_file("auto_recover.json"), {})
    return {"lease_owner": st.get("lease_owner"), "paused": dict(st.get("paused") or {}),
            "policies": dict(st.get("policies") or {}), "skip": dict(st.get("skip") or {}),
            "detached": dict(st.get("detached") or {}), "origin_checks": dict(st.get("origin_checks") or {}),
            "tried": dict(st.get("tried") or {}), "retry": dict(st.get("retry") or {}), "cooldown": dict(st.get("cooldown") or {}),
            "warned": dict(st.get("warned") or {}), "platform_fault": dict(st.get("platform_fault") or {}),
            "wake": dict(st.get("wake") or {}), "checked": dict(st.get("checked") or {})}


def _recover_risks(d: dict) -> set[str]:
    """冷备可能早于提交意图。仅有已启用的策略也需要先人工核对。"""
    pending = {sid for sid, rec in (d.get("policies") or {}).items() if rec.get("enabled")}
    pending.update(sid for sid, tr in (d.get("tried") or {}).items() if tr.get("ok") is not True)
    return pending.union(d.get("platform_fault") or {}, d.get("retry") or {})


def _check_recover_owner(now: float, notify_fn: _Notify | None = None, *, cfg: dict | None = None) -> None:
    """按租约身份冻结受影响的登记。独立保存暂停原因，不覆盖旧的提交证据。"""
    owner = LS.ident()
    ar = auto_recover_state()
    if ar["lease_owner"] == owner and not ar["paused"]:
        return
    cfg = cfg if cfg is not None else F.conf()
    # 清单不可用时不能把在用槽位当成已归还，也不能提前认领旧风险。
    if cfg is None and (ar["paused"] or _recover_risks(ar)):
        return
    active = {s["id"] for s in _registered_slots(cfg or {}, boot())}
    if ar["lease_owner"] == owner and ar["paused"].keys() <= active:
        return

    def check(d: dict) -> int:
        paused = d.setdefault("paused", {})
        for sid in paused.keys() - active:
            del paused[sid]
        if d.get("lease_owner") == owner:
            return 0
        # 旧冷备没有租约身份，按切主处理。空白初始化没有待冻结的登记。
        risks = _recover_risks(d) & active
        d["lease_owner"] = owner
        for sid in risks:
            paused[sid] = {"phase": "paused", "reason": "lease_changed", "t": round(now)}
        return len(risks)

    LS.need(i18n.notice("recover_policy"))
    count = F.edit_state("auto_recover.json", check, strict=True)
    if count:
        msg = i18n.notice("recover_switch", count=count)
        log_events([{"kind": "auto_recover", "msg": msg}], now)
        _grab_notify({}, msg, notify_fn=notify_fn)


def _recover_policy(s: dict, ar: dict, boots: dict) -> dict:
    """首档始终取当前槽位，换人或换池后旧授权失效。"""
    sid = s["id"]
    rec = ar["policies"].get(sid) or {}
    if rec and not FG.source_matches(rec, s):
        rec = {}
    first = {"pool": s["pool"], "spec": _merge_slot_spec(sid, boots) or ""}
    return {"enabled": bool(rec.get("enabled")), "wait_s": rec.get("wait_s", RECOVER_FALLBACK_S),
            "force_ack": bool(rec.get("force_ack")), "targets": [first, *rec.get("fallback_targets", [])]}


def set_recover_policy(cfg: dict, body: dict, account: str) -> dict:
    """按台整项替换，借用、入池和模板校验统一交给抢卡入口。"""
    LS.need(i18n.notice("recover_policy"))
    sid = body.get("sid")
    enabled = body.get("enabled")
    wait = body.get("wait_s", RECOVER_FALLBACK_S)
    force = body.get("force_ack", False)
    targets = body.get("fallback_targets", [])
    if (not isinstance(sid, str) or not sid or type(enabled) is not bool or type(force) is not bool
            or type(wait) is not int or not 0 <= wait <= 1800 or not isinstance(targets, list)
            or (enabled and not targets) or (force and not enabled)
            or set(body) - {"sid", "enabled", "force_ack", "wait_s", "fallback_targets"}
            or any(not isinstance(x, dict) or set(x) - {"pool", "spec"} or not isinstance(x.get("pool"), str)
                   or not isinstance(x.get("spec", ""), str) for x in targets)):
        raise FG.GrabError(i18n.notice("recover_invalid"), code=400)
    with _platform_slot() as claimed:
        if not claimed or op().get("active") or DP.restarting():
            raise FG.GrabError(i18n.notice("recover_busy"))
        s = next((x for x in FB.slots(cfg) if x["id"] == sid), None)
        if not s:
            raise FG.GrabError(i18n.notice("recover_missing"), code=404)
        if targets:
            try:
                FG.normalize_targets([{"pool": s["pool"]}, *targets])
                spec = FG.validate_task_spec(cfg, {"mode": "migrate", "sid": sid, "targets": targets},
                                             check_duplicate=False)
            except FG.GrabError as exc:
                raise FG.GrabError(i18n.notice("recover_invalid_targets"), code=exc.code) from None
            targets = spec["targets"]
            if not all(e["template_ok"] for e in spec["target_evals"]) or not _can_auto_restart(s, boot()):
                raise FG.GrabError(i18n.notice("recover_clone"))
        rec = {**FG.source_identity(s), "enabled": enabled, "wait_s": wait, "force_ack": force,
               "fallback_targets": targets, "account": account}
        LS.need(i18n.notice("recover_policy"))
        _check_recover_owner(board_now(), cfg=cfg)

        def save(d: dict) -> None:
            d.setdefault("policies", {})[sid] = rec
            (d.get("paused") or {}).pop(sid, None)

        LS.need(i18n.notice("recover_policy"))
        F.edit_state("auto_recover.json", save, strict=True)
        log_events([{"kind": "auto_recover", "host": sid, "who": account,
                     "msg": i18n.notice("recover_saved", enabled=enabled, wait=wait, count=len(targets), force=force)}])
    FG.notify_grab_wake()
    return recover_view(cfg)


def recover_view(cfg: dict | None = None, *, t: float | None = None) -> dict:
    """管理员策略及进度。回迁任务直接引用抢卡队列，不复制队列状态。"""
    cfg = cfg if cfg is not None else F.conf()
    now = board_now() if t is None else t
    ar = auto_recover_state()
    boots = boot()
    policies = {s["id"]: _recover_policy(s, ar, boots) for s in _registered_slots(cfg, boots) if s.get("pool")} if cfg else {}
    progress = {}
    for sid in ar["platform_fault"].keys() | ar["retry"].keys() | ar["tried"].keys() | ar["paused"].keys():
        if sid not in policies:
            continue
        fault = ar["platform_fault"].get(sid) or {}
        retry = ar["retry"].get(sid) or {}
        tr = ar["tried"].get(sid) or {}
        if tr.get("source") == "renew" and not fault and not retry and sid not in ar["paused"]:
            continue
        policy = policies[sid]
        phase = tr.get("phase") or ("watching" if retry.get("kind") == "pool_full" else "backoff" if retry else "detecting")
        if sid in ar["paused"] or (not tr and (not (cfg or {}).get("auto_recover") or sid in ar["skip"])):
            phase = "paused"
        remaining = max(0, math.ceil(fault["t"] + policy["wait_s"] - now)) if (
            phase == "detecting" and policy.get("enabled") and fault.get("t")) else 0
        next_at = (ar["cooldown"].get(sid) or {}).get("until") if not tr and phase != "paused" else None
        progress[sid] = {"phase": phase, "remaining_s": remaining, "next_check_at": next_at,
                         "tier": tr.get("tier"), "new_sid": tr.get("new_sid"), "followup_task_id": tr.get("followup_task_id")}
        if sid in ar["paused"]:
            progress[sid]["reason"] = ar["paused"][sid]["reason"]
    grab = FG.load_state(strict=False)
    for task in grab["tasks"]:
        recovery = task.get("recovery")
        if recovery and task["sid"] in policies and task["status"] not in FG.TERMINAL_STATUSES:
            current = progress.setdefault(task["sid"], {
                "phase": "upgrading", "remaining_s": 0, "tier": recovery["tier"],
                "next_check_at": grab.get("next_check_at") if task["status"] == "waiting" else None,
                "new_sid": task["sid"],
            })
            current["followup_task_id"] = task["id"]
    return {"enabled": bool((cfg or {}).get("auto_recover")), "fault_recheck_s": FAULT_RECHECK_S,
            "server_time": now, "policies": policies, "progress": progress}


def _pending_recover_ids(ar: dict, *, include_preflight: bool = False) -> set[str]:
    """定时唤醒和抢卡让路共用，冷却只控制查询时间，不解除原池优先权。"""
    pending = (ar["platform_fault"].keys() | ar["retry"].keys()) - ar["tried"].keys()
    if include_preflight:
        # 重启后未提交的准备记录由恢复巡检回收，在此之前普通单仍需让路。
        pending.update(sid for sid, tr in ar["tried"].items() if _unsent_preflight(tr))
    return pending - ar["skip"].keys() - ar["paused"].keys()


def next_recover_due_at(now: float) -> float | None:
    """只唤醒故障和退避中的主机。普通失联仍随全站采集核对。"""
    ar = auto_recover_state()
    if any(_unsent_preflight(tr) for tr in ar["tried"].values()) and not op().get("active"):
        return now
    if _recover_risks(ar) and ar["lease_owner"] != LS.ident():
        return now
    pending = _pending_recover_ids(ar)
    if not pending:
        return None
    cfg = F.conf()
    if not cfg or not cfg.get("auto_recover"):
        return None
    boots = boot()
    return min((float((ar["cooldown"].get(s["id"]) or {}).get("until") or now)
                for s in FB.slots(cfg) if s["id"] in pending and _can_auto_restart(s, boots)), default=None)


def _is_submit_hard_tripped(rec: dict | None) -> bool:
    """判断 tried 记录是否属于已发送/可能已发送提交的硬熔断（唯一实现，#1096）。
    兼容代码（可删：待全量节点 auto_recover.json 迁移为带 submit_sent 字段且 2027-06-01 后可删）：
    旧格式缺少 submit_sent 字段且 ok=False 的记录保守视为硬熔断，绝不自动清掉重提。"""
    if not isinstance(rec, dict) or not rec:
        return False
    if rec.get("submit_sent") is True:
        return True
    if rec.get("phase") in ("submitting", "submitted", "uncertain", "restoring", "succeeded"):
        return True
    if rec.get("ok") is None and rec.get("submit_sent") is not False:
        return True
    if "submit_sent" not in rec and rec.get("ok") is False:
        return True
    return False


def _is_unresolved_submit(rec: dict | None) -> bool:
    """判断 tried 记录是否属于尚未确认落地（ok 非 True）的已发提交硬熔断（唯一实现，#1150）：
    跨事件永久拦截自动拉起、自动续租（含临期强续）与借用归还暂缓，仅在确认新采样在线（online_at > submit_t）或人工善后后解除。"""
    return bool(isinstance(rec, dict) and rec.get("ok") is not True and _is_submit_hard_tripped(rec))


def _pending_fallback(tr: dict) -> bool:
    """新机登记接管后，源机仍可能有服务恢复熔断，但不再预留第二份资源。"""
    return bool(_is_unresolved_submit(tr) and (tr.get("tier") or 1) > 1 and tr.get("target_pool")
                and not (tr.get("new_sid") and tr.get("new_job_id")))


def _normalize_fallback(tr: dict) -> None:
    """旧意图仅保存带八位随机后缀的 target_job。旧意图结清且冷备过期后可删。"""
    if not tr.get("job_name") and tr.get("target_job"):
        tr["job_name"] = tr.pop("target_job")
        if not tr.get("attempt_id") and (match := re.fullmatch(r".+-([0-9a-f]{8})", tr["job_name"])):
            tr["attempt_id"] = match[1]


def _release_stopped_fallbacks(cli: P.Client, jobs: list[dict], human: Callable[[], None],
                               roles_by_id: dict[str, list[dict]]) -> None:
    """只释放有回执且角色明确终态的预留。查不到作业不能证明已停。"""
    stopped = []
    for key, tr in _fallback_intents(auto_recover_state()):
        jid = P.submitted_job_id({"id": tr.get("new_job_id")})
        if not jid or not tr.get("target_port"):
            continue
        job = tr.get("job_name")
        if not job or (tr.get("attempt_id") and not _is_unique_attempt_job(job, tr["attempt_id"])):
            continue
        slot = {"job": job, "pool": tr["target_pool"], "port": tr["target_port"]}
        try:
            ev = _job_evidence(cli, slot, boot_rec={"job_id": jid}, inventory=jobs,
                               human=human, roles_by_id=roles_by_id)
        except P.AuthError:
            raise
        except (P.PlatformError, OSError):
            continue
        if ev.state == "terminal" and ev.source == "roles" and ev.identity_ok and ev.job_id == jid:
            stopped.append((key, tr))

    def release(d: dict) -> None:
        for key, tr in list(_fallback_intents(d)):
            if (key, tr) not in stopped:
                continue
            if (d.get("detached") or {}).get(key) is tr:
                del d["detached"][key]
            else:
                # 保留跨池档位、回执和已发标记，源机上线也不能解除防重提熔断。
                for name in ("target_pool", "target_port", "target_gpus"):
                    tr.pop(name, None)

    if stopped and LS.primary():
        F.edit_state("auto_recover.json", release, strict=True)


def _fallback_intents(d: dict) -> Iterator[tuple[str, dict]]:
    for bucket in ("tried", "detached"):
        for key, tr in (d.get(bucket) or {}).items():
            if _pending_fallback(tr):
                _normalize_fallback(tr)
                yield key, tr


def _match_fallback(intents: Iterable[tuple[str, dict]], job: str, jid: str, pool: str,
                    detail: dict) -> tuple[str, dict] | None:
    """仅接受唯一尝试名、目标池、实际 SSH 端口和已知回执均相符的登记。"""
    port = (detail.get("ports") or {}).get("22")
    gpus = FB._pos_gpus(detail.get("gpu"))
    matches = [(key, tr) for key, tr in intents
               if tr.get("job_name") == job and _is_unique_attempt_job(job, tr.get("attempt_id"))
               and tr.get("target_pool") == pool and port and str(tr.get("target_port")) == str(port)
               and (not gpus or tr.get("target_gpus") in (None, gpus))
               and (not tr.get("new_job_id") or str(tr["new_job_id"]) == jid)]
    return matches[0] if len(matches) == 1 else None


def _handoff_fallback(sid: str, job: str, jid: str, pool: str, detail: dict) -> None:
    """登记或纳管时把在途预留交给新登记。"""
    def bind(d: dict) -> None:
        match = _match_fallback(_fallback_intents(d), job, jid, pool, detail)
        if not match:
            return
        key, tr = match
        if (d.get("detached") or {}).get(key) is tr:
            del d["detached"][key]
        else:
            tr.update(new_job_id=jid, new_sid=sid)
            if gpus := FB._pos_gpus(detail.get("gpu")):
                tr["target_gpus"] = gpus

    if F.state_file("auto_recover.json").exists():
        LS.need(i18n.notice("recover_policy"))
        F.edit_state("auto_recover.json", bind, strict=True)


def _registered_fallbacks(
    slots: Iterable[dict], boots: dict, pending: list[tuple[str, dict]],
) -> Iterator[tuple[str, str, dict, str | None]]:
    """可靠登记按作业 ID 去重。丢回执时还要唯一匹配实际登记详情。"""
    for slot in slots:
        rec = boots.get(slot["id"]) or {}
        jid, bound, _ = _bound_known_id(slot, rec)
        if bound and jid:
            match = (_match_fallback(pending, rec["job"], jid, rec["pool"], rec)
                     if rec.get("job") and rec.get("pool") else None)
            yield slot["id"], jid, rec, match[1]["attempt_id"] if match else None


def handoff_registered_fallbacks(slots: Iterable[dict], *, boots: dict | None = None, ar: dict | None = None) -> None:
    """主节点在巡检和登记变更前补齐旧版交接，写锁内再次核实意图。"""
    pending = list(_fallback_intents(ar if ar is not None else auto_recover_state()))
    if not pending:
        return
    for sid, jid, rec, attempt in _registered_fallbacks(slots, boots if boots is not None else boot(), pending):
        if attempt:
            _handoff_fallback(sid, rec["job"], jid, rec["pool"], rec)


def pending_recover_submits(cfg: dict) -> Iterator[dict]:
    """跨池在途预留的唯一来源。登记接管后由登记本身占卡和端口。"""
    pending = list(_fallback_intents(auto_recover_state()))
    if not pending:
        return
    attempts: set[str] = set()
    jobs: set[str] = set()
    for _, jid, _, attempt in _registered_fallbacks(FB.slots(cfg), boot(), pending):
        jobs.add(jid)
        if attempt:
            attempts.add(attempt)
    for sid, tr in pending:
        jid = str(tr.get("new_job_id") or "")
        attempt = tr.get("attempt_id") or sid
        if attempt in attempts or jid in jobs:
            continue
        attempts.add(attempt)
        if jid:
            jobs.add(jid)
        yield tr


def _clear_renew_submit_guard(sid: str, *, guard_token: str | None = None, on_success: bool = False) -> None:
    """续租提交遇平台 Refused 或确认新作业并落盘 boot.json 后撤回续租守卫：
    - 遇 Refused 时仅当 guard_token 匹配本次提交才撤回，绝不清除前一次已超时未决的 renew/recover 硬熔断；
      若第二次续租曾刷新了 latest_guard_token 的 submit_t，遇 Refused 仅恢复前一次真实 submit_t；
    - 确认新作业落盘成功（on_success=True）时，若存在同源 renew 未决守卫一并结清，绝不误清 recover 硬熔断。"""
    def f(d: dict[str, Any]) -> bool:
        tr = (d.get("tried") or {}).get(sid)
        if not (isinstance(tr, dict) and tr.get("phase") == "submitting"):
            return False
        if not on_success and guard_token is not None and tr.get("guard_token") != guard_token:
            if tr.get("latest_guard_token") == guard_token:
                prev_sub = _opt_ts(tr.get("prev_submit_t"))
                if prev_sub is not None:
                    tr["submit_t"] = round(prev_sub, 3)
                tr.pop("prev_submit_t", None)
                tr.pop("latest_guard_token", None)
                return True
            return False
        if tr.get("source") != "renew":
            return False
        d["tried"].pop(sid, None)
        return True
    F.edit_state("auto_recover.json", f)


def host_fault(sid: str, faults: dict | None = None) -> dict | None:
    """以平台登记 ID 读取故障待修状态。批量消费端共用一次状态读取。"""
    return (auto_recover_state()["platform_fault"] if faults is None else faults).get(sid)


def _mark_host_fault(sid: str, since: float, t: float, *, manual: bool = False) -> None:
    reason = "管理员标记" if manual else "SSH 持续失联，平台作业仍在运行或排队"

    def update(d: dict) -> bool:
        faults = d.setdefault("platform_fault", {})
        if sid in faults and not manual:
            return False
        faults[sid] = {"since": round(since), "t": round(t), "src": "manual" if manual else "auto", "reason": reason}
        return True

    _check_recover_owner(t)
    if (manual or not host_fault(sid)) and F.edit_state("auto_recover.json", update):
        FG.notify_grab_wake()
        log_events([{"kind": "platform_fault", "host": sid, "msg": f"已标为平台故障待修（{reason}）"}])


def clear_host_fault(sid: str) -> None:
    """收到在线证据即解除待修，独立于自动拉起开关。"""
    if host_fault(sid) and LS.primary():
        _check_recover_owner(board_now())
        F.edit_state("auto_recover.json", lambda d: d.get("platform_fault", {}).pop(sid, None))


def _reset_recover_gate(sid: str, *, clear_fault: bool = False, unfreeze: bool = False, clear_skip: bool = False,
                        mark_wake: bool = True, notify_wake: bool = True, cfg: dict | None = None) -> bool:
    """人工核对确认停机、解除故障待修、取消「不自动拉起」豁免的唯一门禁清理入口（#1096）：
    - 普通核对只清冷却和故障，人工解除才解冻切主暂停。
    - 仅清除确认未发送提交（not submit_sent）的已结束失败 tried 记录（绝不清除 submit_sent=True 或历史缺字段硬熔断）；
    - 对进行中的退避/候补记录保留累计次数防刷零，仅放行立即复检并按需触发唤醒。"""
    now = round(board_now())
    if clear_fault or unfreeze:
        _check_recover_owner(now, cfg=cfg)

    def f(d: dict[str, Any]) -> bool:
        changed = False
        for key, clear in (("cooldown", True), ("checked", True), ("skip", clear_skip),
                           ("paused", unfreeze), ("platform_fault", clear_fault)):
            if clear and sid in (d.get(key) or {}):
                d[key].pop(sid)
                changed = True
        tr = (d.get("tried") or {}).get(sid)
        if isinstance(tr, dict) and tr.get("ok") is False and not _is_submit_hard_tripped(tr):
            d["tried"].pop(sid, None)
            if sid in (d.get("retry") or {}):
                d["retry"].pop(sid, None)
            changed = True
        else:
            rt = (d.get("retry") or {}).get(sid)
            if isinstance(rt, dict) and rt.get("next_at"):
                rt["next_at"] = 0
                changed = True
        if mark_wake:
            d.setdefault("wake", {})[sid] = now
            changed = True
        return changed

    changed = bool(F.edit_state("auto_recover.json", f))
    if notify_wake:
        _trigger_wake()
    return changed


def _clear_recover_wake(sid: str) -> None:
    def f(d: dict[str, Any]) -> bool:
        return (d.get("wake") or {}).pop(sid, None) is not None
    F.edit_state("auto_recover.json", f)


def set_host_fault(sid: str, marked: bool, *, cfg: dict) -> None:
    LS.need("修改平台故障待修状态")
    slots, hosts, fleet_sts = _active_slots(cfg)
    s = next((s for s in slots if s["id"] == sid), None)
    if s is None:
        raise P.PlatformError(f"找不到在用的服务器 {sid}")
    if marked:
        online, _, since = _host_down_info(s, hosts, fleet_sts)
        if online:
            raise P.PlatformError(f"{sid} 的 SSH 在线，无需标记故障待修")
        now = board_now()
        _mark_host_fault(sid, since or now, now, manual=True)
    else:
        _reset_recover_gate(sid, clear_fault=True, unfreeze=True, cfg=cfg)


def _same_down(rec: dict | None, since: float | None) -> bool:
    return bool(isinstance(rec, dict) and rec.get("since") and since and abs(float(rec["since"]) - float(since)) < RECOVER_DOWN_TOL_S)


def _recover_warned(ar: dict, sid: str, since: float | None, kind: str) -> bool:
    prev = (ar.get("warned") or {}).get(sid)
    if not _same_down(prev, since):
        return False
    kinds = prev.get("kinds") if isinstance(prev.get("kinds"), list) else []
    return prev.get("kind") == kind or kind in kinds


def _mark_recover_warned(sid: str, since: float, kind: str, now: float) -> None:
    ts, rs = round(now), round(since)

    def f(d: dict[str, Any]) -> None:
        w = d.setdefault("warned", {})
        prev = w.get(sid)
        kinds = list(prev.get("kinds") or []) if _same_down(prev, rs) and isinstance(prev, dict) else []
        if _same_down(prev, rs) and isinstance(prev, dict) and prev.get("kind") and prev["kind"] not in kinds:
            kinds.append(prev["kind"])
        if kind not in kinds:
            kinds.append(kind)
        w[sid] = {"since": rs, "kind": kind, "kinds": kinds, "t": ts}

    F.edit_state("auto_recover.json", f)


def _mark_recover_try(sid: str, since: int, now: float, *, checked_job_id: str | None = None) -> bool:
    ts = round(now)
    _check_recover_owner(now)

    def mark(d: dict) -> bool:
        if sid in d.get("paused", {}):
            return False
        tried = d.setdefault("tried", {})
        if sid in d.get("skip", {}) or _is_unresolved_submit(tried.get(sid)) or _same_down(tried.get(sid), since):
            return False
        tried[sid] = {"since": since, "t": ts, "phase": "preflight", "submit_sent": False, "ok": None, "err": None,
                      "checked_job_id": checked_job_id}
        return True
    return F.edit_state("auto_recover.json", mark, strict=True)


def _mark_recover_submitting(sid: str, since: int | None, now: float, *,
                             source: str = "recover", guard_token: str | None = None, plan: dict | None = None) -> None:
    """在 cli.submit() 真正发出前持久化提交意图（防崩溃/重启/主备切换重提，#1096/#1150）。
    - submit_t 保留毫秒精度（round(now, 3)），与 overview.health.last_ok 同精度，杜绝同秒旧在线样本误清硬熔断；
    - source='renew' 发现已存在任何未决硬熔断（无论 recover 或前一次 renew）时保持原记录不覆盖，防第二次 Refused 误清第一次未决提交。"""
    ts = round(now)
    sub_ts = round(float(now), 3)
    _check_recover_owner(now)

    def f(d: dict[str, Any]) -> None:
        tried = d.setdefault("tried", {})
        prev = tried.get(sid) if isinstance(tried.get(sid), dict) and tried.get(sid) else None
        if source == "recover" and (_is_unresolved_submit(prev) or sid in (d.get("skip") or {}) or sid in d.get("paused", {})):
            raise P.PlatformError(i18n.notice("recover_busy"))
        if source == "renew" and _is_unresolved_submit(prev):
            assert prev is not None
            old_sub = _opt_ts(prev.get("submit_t")) or _opt_ts(prev.get("t")) or 0.0
            if sub_ts > old_sub:
                prev["prev_submit_t"] = round(old_sub, 3)
                prev["submit_t"] = sub_ts
                if guard_token is not None:
                    prev["latest_guard_token"] = guard_token
            return
        prev_d = prev or {}
        rec: dict[str, Any] = {
            "since": None if source == "renew" else (since if since is not None else prev_d.get("since")),
            "t": ts if source == "renew" else (prev_d.get("t") or ts),
            "submit_t": sub_ts,
            "source": source,
            "phase": "submitting",
            "submit_sent": True,
            "ok": None,
            "err": None,
        }
        if guard_token is not None:
            rec["guard_token"] = guard_token
        if plan:
            rec.update(tier=plan["tier"], target_port=plan["port"], target_pool=plan["pool"],
                       target_gpus=FB.gpus_of_clone(plan["c"]), job_name=plan["job"],
                       attempt_id=plan["attempt_id"], live_source=plan.get("live_source", False))
        tried[sid] = rec
        if plan and not plan.get("live_source"):
            (d.get("platform_fault") or {}).pop(sid, None)
        if source == "renew":
            (d.get("retry") or {}).pop(sid, None)
        (d.get("cooldown") or {}).pop(sid, None)

    F.edit_state("auto_recover.json", f, strict=True)


def _mark_recover_refused(sid: str, since: int | None, now: float, attempt_id: str) -> None:
    """明确拒收或发单前失租时，只撤回本次尝试。"""
    ts = round(now)

    def f(d: dict[str, Any]) -> None:
        tried = d.setdefault("tried", {})
        prev = tried.get(sid) or {}
        if prev.get("attempt_id") != attempt_id:
            return
        tried[sid] = {
            "since": since if since is not None else prev.get("since"),
            "t": prev.get("t") or ts,
            "done_t": ts,
            "phase": "refused",
            "submit_sent": False,
            "ok": False,
            "final": True,
            "err": prev.get("err"),
        }

    F.edit_state("auto_recover.json", f, strict=True)


def _unsent_preflight(tr: dict) -> bool:
    return tr.get("phase") == "preflight" and tr.get("submit_sent") is False


def _interrupt_recover_batch(st: dict) -> None:
    """重启中断仅收回准备中的占位。保留已提交的回执和熔断。"""
    def interrupt(d: dict) -> None:
        tried = d.get("tried") or {}
        interrupted = set(st.get("ids") or []) | set(st.get("extra_ids") or [])
        for sid, tr in list(tried.items()):
            if _unsent_preflight(tr) and (not st or sid in interrupted):
                tried.pop(sid)
            elif sid in interrupted and tr.get("source") == "recover" and tr.get("ok") is None and _is_unresolved_submit(tr):
                tr.update(ok=False, phase="uncertain", final=True, done_t=st.get("ended"),
                          err=i18n.notice("recover_interrupted"))
    F.edit_state("auto_recover.json", interrupt, strict=True)


def _unmark_recover_try(sid: str) -> None:
    """start() 遇瞬态锁忙未启动自动拉起线程时撤回本次未提交占位，保留下轮拉起机会。"""
    def f(d: dict[str, Any]) -> None:
        tr = (d.get("tried") or {}).get(sid)
        if tr and tr.get("phase") in ("preflight", "refused") and not _is_submit_hard_tripped(tr):
            (d.get("tried") or {}).pop(sid, None)
    F.edit_state("auto_recover.json", f)


def _record_recover_backoff(sid: str, since: int | None, now: float, *,
                            kind: Literal["transient", "pool_full"],
                            reason: str) -> tuple[bool, int, int, int, int]:
    """瞬态错误有限退避。满卡按故障复查间隔持续守候。"""
    ts = round(now)
    delays = RECOVER_WAIT_POOL_DELAYS_S if kind == "pool_full" else RECOVER_RETRY_DELAYS_S
    max_att = len(delays)
    res: list[tuple[bool, int, int, int, int]] = []

    def f(d: dict[str, Any]) -> None:
        retries = d.setdefault("retry", {})
        prev = retries.get(sid) if isinstance(retries.get(sid), dict) else None
        same = bool(prev and (since is None or _same_down(prev, since)))
        prev_tr = int(prev.get("attempts") or 0) if same else 0
        prev_pl = int(prev.get("pool_attempts") or 0) if same else 0
        first_at = int(prev.get("first_at") or ts) if same else ts
        idx = prev_pl if kind == "pool_full" else prev_tr
        if kind == "transient" and idx >= max_att:
            res.append((False, 0, 0, idx, max_att))
            return
        delay = delays[min(idx, max_att - 1)]
        next_at = ts + delay
        new_tr = prev_tr + (1 if kind == "transient" else 0)
        new_pl = prev_pl + (1 if kind == "pool_full" else 0)
        att = new_pl if kind == "pool_full" else new_tr
        tr = (d.get("tried") or {}).get(sid)
        if tr and tr.get("phase") in ("preflight", "refused") and not _is_submit_hard_tripped(tr):
            (d.get("tried") or {}).pop(sid, None)
        retries[sid] = {
            "since": since if since is not None else (prev.get("since") if prev else None),
            "kind": kind,
            "attempts": new_tr,
            "pool_attempts": new_pl,
            "first_at": first_at,
            "next_at": next_at,
            "t": ts,
            "reason": reason,
        }
        cd_why = i18n.notice("recover_watch" if kind == "pool_full" else "recover_retry", severity="info", seconds=delay)
        d.setdefault("cooldown", {})[sid] = {"until": next_at, "t": ts, "reason": cd_why}
        res.append((True, next_at, delay, att, max_att))

    F.edit_state("auto_recover.json", f)
    return res[0]


def _finish_recover_try(sid: str, since: int | None, *, ok: bool, err: str | None,
                        phase: str | None = None, submit_sent: bool | None = None,
                        final: bool = True, t: float | None = None) -> None:
    now = round(board_now() if t is None else t)

    def f(d: dict[str, Any]) -> None:
        tried = d.setdefault("tried", {})
        prev = tried.get(sid) if isinstance(tried.get(sid), dict) else {}
        sent = submit_sent if submit_sent is not None else bool(prev.get("submit_sent"))
        st_phase = phase or ("succeeded" if ok else ("uncertain" if sent else "blocked"))
        prev_sub_t = _opt_ts(prev.get("submit_t"))
        rec_out: dict[str, Any] = {
            "since": since if since is not None else prev.get("since"),
            "t": prev.get("t") or now,
            "done_t": now,
            "phase": st_phase,
            "submit_sent": sent,
            "ok": ok,
            "final": final,
            "err": err,
        }
        if prev_sub_t is not None:
            rec_out["submit_t"] = round(prev_sub_t, 3)
        elif sent:
            rec_out["submit_t"] = round(float(board_now() if t is None else t), 3)
        if prev.get("source"):
            rec_out["source"] = prev["source"]
        _normalize_fallback(prev)
        for k in ("tier", "live_source", "new_sid", "followup_task_id", "new_job_id", "clock_offset_s", "target_pool", "target_port",
                  "target_gpus", "job_name", "attempt_id"):
            if k in prev:
                rec_out[k] = prev[k]
        tried[sid] = rec_out
        (d.get("retry") or {}).pop(sid, None)
        (d.get("cooldown") or {}).pop(sid, None)
        (d.get("wake") or {}).pop(sid, None)
        if ok and not prev.get("live_source"):
            (d.get("platform_fault") or {}).pop(sid, None)
        if not ok and prev.get("new_sid"):
            new_tr = tried.get(prev["new_sid"]) or {}
            if new_tr.get("new_job_id") == prev.get("new_job_id") and _is_unresolved_submit(new_tr):
                new_tr.update(ok=False, err=err, phase=st_phase, done_t=now, final=final)

    F.edit_state("auto_recover.json", f)


def _clear_recover_host(sid: str, *, online_at: float | None = None) -> None:
    """主机重新上线后清除本次掉线事件的熔断、退避、唤醒、告警与冷却记录，使下一次新掉线可重新触发。
    未决提交硬熔断（_is_unresolved_submit）必须验证成功采样严格晚于本次提交时刻（online_at > submit_t）才允许解除，
    防止停机/续租前的旧在线样本把刚写入的硬熔断误清除（#1150）。"""
    cur_op = op()
    active_sid = _is_op_active_for(cur_op, sid)
    ok_ts = _opt_ts(online_at)

    def f(d: dict[str, Any]) -> bool:
        changed = False
        tr = (d.get("tried") or {}).get(sid)
        if isinstance(tr, dict):
            if _is_unresolved_submit(tr):
                sub_t = _opt_ts(tr.get("submit_t")) or _opt_ts(tr.get("t"))
                # 跨池后旧主机的在线样本无法证明新作业的提交结果。
                if not active_sid and (tr.get("tier") or 1) == 1 and ok_ts is not None and sub_t is not None and ok_ts > sub_t:
                    d["tried"].pop(sid, None)
                    changed = True
            elif tr.get("ok") is not None or not active_sid:
                d["tried"].pop(sid, None)
                changed = True
        for k in ("retry", "warned", "cooldown", "platform_fault", "wake", "checked"):
            if sid in (d.get(k) or {}):
                d[k].pop(sid, None)
                changed = True
        return changed
    F.edit_state("auto_recover.json", f)


def set_skip_recover(sid: str, skip: bool, *, cfg: dict | None = None, hosts: list[dict] | None = None,
                     account: str | None = None, t: float | None = None) -> dict:
    """单台切换「不自动拉起」豁免（持久化在 auto_recover.json，直到人工恢复，#321/#1096）。"""
    if not LS.primary():
        raise P.PlatformError(f"设置不自动拉起没做：{LS.text()}")
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        raise P.PlatformError("主机清单里没有 [fleet] 段")
    slots, _, _ = _active_slots(cfg, hosts)
    s = next((x for x in slots if x["id"] == sid), None)
    if s is None:
        raise P.PlatformError(f"找不到在用的服务器 {sid}")
    now = round(time.time() if t is None else t)
    if skip:
        def disable(d: dict[str, Any]) -> None:
            d.setdefault("skip", {})[sid] = {"by": account, "t": now}
            # 手动关闭自动拉起时同步清理过期提交前失败/候补/冷却记录（严格保留 submit_sent 硬熔断，#1102）
            tr = (d.get("tried") or {}).get(sid)
            if isinstance(tr, dict) and not _is_submit_hard_tripped(tr):
                d["tried"].pop(sid, None)
            for k in ("retry", "cooldown", "wake", "checked"):
                if isinstance(d.get(k), dict):
                    d[k].pop(sid, None)
        F.edit_state("auto_recover.json", disable)
    else:
        _reset_recover_gate(sid, unfreeze=True, clear_skip=True, cfg=cfg)
    label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
    msg = f"{label} {'已设「不自动拉起」（异常停机时不再自动重新开机）' if skip else '已取消「不自动拉起」，恢复参与异常停机自动拉起'}"
    log_events([{"kind": "auto_recover", "host": sid, "who": account or s.get("holder"), "msg": msg}])
    return view(cfg)


def _host_last_ok(s: dict, hosts_by_id: dict[str, dict], fleet_sts: dict[str, dict],
                  health_map: dict[str, dict] | None = None) -> float | None:
    """读取受管主机最近一次成功采集/探测时间戳（供宽限提前结束与未决提交硬熔断安全解除共用，#1150）。"""
    sid = s["id"]
    worker_side = C.is_fleet_worker_managed(s)
    hid = C.fleet_host_id(s) or sid
    if worker_side:
        e = hosts_by_id.get(hid)
        if isinstance(e, dict):
            hl = e.get("health")
            if isinstance(hl, dict):
                v = _opt_ts(hl.get("last_ok"))
                if v is not None:
                    return v
        if health_map is not None:
            v = _opt_ts((health_map.get(hid) or {}).get("last_ok"))
            if v is not None:
                return v
        return None
    fst = fleet_sts.get(sid) or {}
    smp = fst.get("sample")
    return _opt_ts(smp.get("t")) if isinstance(smp, dict) else None


def _is_op_active_for(cur_op: dict | None, *ids: str) -> bool:
    if not isinstance(cur_op, dict) or not cur_op.get("active"):
        return False
    if str(cur_op.get("kind") or "").strip() not in _OP_GRACE_KINDS:
        return False
    return not _busy_ids(cur_op).isdisjoint(ids)


def _host_down_info(s: dict, hosts_by_id: dict[str, dict], fleet_sts: dict[str, dict], *,
                    now: float | None = None, cur_op: dict | None = None,
                    renew_st: dict | None = None, health_map: dict[str, dict] | None = None) -> tuple[bool, int, float | None]:
    """返回一台受管主机的 (是否在线, 连续失败次数 fails, 本次掉线首次失败时刻 since)。
    统一复用 health.link_step 写入的状态，并按最新 cur_op/renew_st/last_ok 实时复核在途操作与 host_op_grace（避免陈旧快照漏挡或永挡）。"""
    sid = s["id"]
    worker_side = C.is_fleet_worker_managed(s)
    hid = C.fleet_host_id(s) or sid
    o = op() if cur_op is None else cur_op
    if _is_op_active_for(o, hid, sid):
        return False, 0, None
    last_ok = _host_last_ok(s, hosts_by_id, fleet_sts, health_map=health_map)
    e = hosts_by_id.get(hid) if worker_side else None
    if e and isinstance(e.get("health"), dict):
        hl = e["health"]
        st = hl.get("state")
        if st == "lan":
            return False, 0, None
        if st == "ok":
            return True, 0, None
        fails = int(hl.get("fails") or 0)
        since = hl.get("since")
        grace = host_op_grace(hid, fid=sid, now=now, last_ok=last_ok, cur_op=o, renew_st=renew_st)
        if grace is not None:
            if not grace.get("allow_recover"):
                return False, 0, None
            return False, fails, since
        if st == "renew" and not hl.get("grace"):
            # 非宽限态的在途 renew（测试直接造快照时）保持原义
            if hl.get("allow_recover"):
                return False, fails, since
            return False, 0, None
        return False, fails, since
    if s.get("mine"):
        return False, 0, None
    fst = fleet_sts.get(sid) or {}
    fails = int(fst.get("fails") or 0)
    if fails == 0 and not fst.get("down") and (fst.get("sample") or fst.get("last")):
        return True, 0, None
    grace = host_op_grace(sid, fid=hid if hid != sid else None, now=now, last_ok=last_ok, cur_op=o, renew_st=renew_st)
    if grace is not None and not grace.get("allow_recover"):
        return False, 0, None
    return False, fails, fst.get("since")


def _confirmed_down_since(info: tuple[bool, int, float | None], now: float, down_s: float) -> float | None:
    online, fails, since = info
    return since if not online and fails >= 2 and since and now - since >= down_s else None


def _mark_recover_checked(sid: str, now: float) -> None:
    """持久化记录某台主机最近一次平台轻巡检时刻，供候选轮转防止多机饥饿（#1096）。"""
    ts = round(now)
    F.edit_state("auto_recover.json", lambda d: d.setdefault("checked", {}).__setitem__(sid, ts))


def _recover_slots(slots: list[dict], grab: dict) -> Iterator[dict]:
    """保底接管后由回迁单管理原机，不再同时为原机排一次原地拉起。"""
    reserved = {x["recovery"]["sid"] for x in grab["tasks"] if x.get("recovery") and x["status"] not in FG.TERMINAL_STATUSES}
    maintenance = C.maintenance_hosts()
    for s in slots:
        sid = s["id"]
        if sid in reserved or sid in maintenance or C.fleet_host_id(s) in maintenance or FG.grab_active_for(sid, state=grab) is not None:
            continue
        yield s


def recover_priority_pools(cfg: dict, *, now: float, grab: dict, boots: dict,
                           active: tuple[list[dict], dict, dict] | None = None) -> set[str]:
    """只读本轮原池占位。回迁接管、在线、已退役或无法自动拉起的槽位不占位。"""
    if not cfg.get("auto_recover"):
        return set()
    pending = _pending_recover_ids(auto_recover_state(), include_preflight=True)
    if not pending:
        return set()
    slots, hosts_by_id, fleet_sts = active or _active_slots(cfg)
    pools: set[str] = set()
    cur_op, renew_st = op(_recover_grab=False), R.state()
    for s in _recover_slots([s for s in slots if s["id"] in pending], grab):
        sid = s["id"]
        rec = boots.get(sid) or {}
        if (rec.get("dropped") or not s.get("job") or not _can_auto_restart(s, boots)
                or _pending_service(s, rec) or _bound_known_id(s, rec)[2]):
            continue
        if _host_down_info(s, hosts_by_id, fleet_sts, now=now, cur_op=cur_op, renew_st=renew_st)[0]:
            continue
        try:
            _check_recover_borrow_still_valid(s, now)
        except P.PlatformError:
            continue
        pools.add(s["pool"])
    return pools


def _recover_candidates(slots: list[dict], hosts_by_id: dict, fleet_sts: dict, ar: dict,
                        boots: dict, now: float, down_s: float, auto_recover: bool,
                        cfg: dict | None = None) -> list[tuple[float, dict, bool, bool]]:
    """清除已恢复主机的记录，按「上次检查时刻（未查优先防饥饿）> 唤醒/公用池故障/专用池故障/普通失联 > 失联起点」排序。"""
    checked = ar.get("checked") or {}
    cur_op = op()
    renew_st = R.state()
    from . import overview as O
    raw_hm = load_json(O.state_dir() / "health.json", {})
    health_map: dict[str, dict] = raw_hm if isinstance(raw_hm, dict) else {}
    cands: list[tuple[tuple[float, int, float], float, dict, bool, bool]] = []
    for s in _recover_slots(slots, FG.load_state(strict=False)):
        sid = s["id"]
        info = _host_down_info(s, hosts_by_id, fleet_sts, now=now, cur_op=cur_op, renew_st=renew_st, health_map=health_map)
        if info[0]:
            if any(sid in ar[k] for k in ("tried", "retry", "warned", "cooldown", "platform_fault", "wake", "checked")):
                _clear_recover_host(sid, online_at=_host_last_ok(s, hosts_by_id, fleet_sts, health_map=health_map))
            continue
        since = _confirmed_down_since(info, now, down_s)
        if since is None or sid in ar.get("paused", {}):
            continue
        if not s.get("job") or _pending_service(s, boots.get(sid, {})):
            continue
        cd = ar["cooldown"].get(sid)
        if isinstance(cd, dict) and now < float(cd.get("until") or 0):
            continue
        restart_enabled = auto_recover and sid not in ar["skip"]
        tried_rec = ar["tried"].get(sid)
        if restart_enabled and (_is_unresolved_submit(tried_rec) or _same_down(tried_rec, since)):
            continue
        is_fault = bool(host_fault(sid, ar["platform_fault"]))
        if not restart_enabled and is_fault:
            continue
        waked = sid in ar["wake"]
        in_retry = _same_down(ar["retry"].get(sid), since)
        is_public = not FB.is_private(cfg, s.get("pool")) if cfg else True
        if waked:
            tier = 0
        elif (is_fault or in_retry) and is_public:
            tier = 1
        elif is_fault or in_retry:
            tier = 2
        elif is_public:
            tier = 3
        else:
            tier = 4
        last_checked = float(checked[sid]) if sid in checked else -1.0
        cands.append(((last_checked, tier, since), since, s, restart_enabled, is_fault))
    cands.sort(key=lambda x: x[0])
    return [(since, s, restart_enabled, is_fault) for _, since, s, restart_enabled, is_fault in cands]


def _can_auto_restart(s: dict, boots: dict) -> bool:
    clone = (boots.get(s["id"]) or {}).get("clone") or {}
    return clone.get("taskName") == s["job"] and P.clone_port_ok(clone, s["port"])


def recover_defer_borrow_return(sid: str, *, cfg: dict | None = None, t: float | None = None,
                                down_since: float | None = None, boots: dict | None = None,
                                ar: dict | None = None, cutoff_at: float | None = None,
                                returning: bool | None = None) -> bool:
    """借用机因掉线且平台确认停机准备自动归还前的唯一保护判定（borrow.check 消费，#1096）：
    当服务器处于借用中、未进入归还流程、全局开启 auto_recover、未被 skip_recover 豁免、存在有效克隆配置、
    未到借用截止且本次失联尚未硬熔断/放弃（含处于提交前退避或公用池满卡候补期间）时返回 True。"""
    cfg = cfg if cfg is not None else F.conf()
    if not cfg or not cfg.get("auto_recover"):
        return False
    s = next((x for x in (cfg.get("servers") or []) if str(x.get("id")) == str(sid)), None)
    if s is None or not F.borrowed(s):
        return False
    if returning is None:
        from . import borrow as B
        returning = B.is_returning(sid)
    if returning:
        return False
    if t is not None:
        if cutoff_at is not None and t >= cutoff_at:
            return False
        bu = parse_time(s.get("borrow_until"))
        if bu is not None and t >= bu:
            return False
    boots = boot() if boots is None else boots
    brec = boots.get(sid) if isinstance(boots, dict) else None
    if drop_pending(brec) or (isinstance(brec, dict) and brec.get("dropped")):
        return False
    if not _can_auto_restart(s, {sid: brec or {}}):
        return False
    ar = auto_recover_state() if ar is None else ar
    if sid in (ar.get("skip") or {}) or sid in (ar.get("paused") or {}):
        return False
    tried_rec = (ar.get("tried") or {}).get(sid)
    if _is_unresolved_submit(tried_rec):
        return False
    if isinstance(tried_rec, dict) and tried_rec.get("ok") is False:
        if down_since is None or _same_down(tried_rec, down_since):
            return False
    return True


def _cool_recover(sid: str, now: float, seconds: float, reason: str) -> None:
    F.edit_state("auto_recover.json", lambda d: d.setdefault("cooldown", {}).__setitem__(
        sid, {"until": round(now + seconds), "t": round(now), "reason": reason}))


def _match_active_fault_job(cli: P.Client, s: dict, slots: list[dict], active: list[dict],
                            known_id: str | None, truncated: bool, *,
                            roles_by_id: dict[str, list[dict]] | None = None,
                            human: Callable[[], None] = lambda: None) -> bool:
    """按已知 ID 确认归属。缺少 ID 时，截断页须核对 SSH 端口。"""
    if known_id is not None:
        return any(P.job_id(j) == known_id for j in active)
    if not truncated:
        key = (s["job"], s["pool"])
        return len(active) == 1 and sum((x["job"], x["pool"]) == key for x in slots) == 1
    if not 1 <= len(active) <= 3:
        return False
    cache = {} if roles_by_id is None else roles_by_id
    hits = 0
    for j in active:
        jid = P.job_id(j)
        if jid is None:
            continue
        roles = _read_job_roles(cli, jid, human, cache)
        if P.roles_port_ok(roles, s["port"]):
            hits += 1
    return hits == 1


def _pace_after_first(human: Callable[[], None]) -> Callable[[], None]:
    """整批共用一次首查豁免。只在实际发请求前调用。"""
    first_call = True

    def pace() -> None:
        nonlocal first_call
        if first_call:
            first_call = False
        else:
            human()

    return pace


def _check_recover_slot(cli: P.Client, s: dict, slots: list[dict],
                        boot_rec: dict | None, *, require_complete: bool = False,
                        cursor: dict | None = None,
                        human: Callable[[], None] = lambda: None) -> tuple[JobEvidence | None, bool, bool, bool]:
    """异常停机轻巡检单机核对：有可靠 known_id 时优先 1 次 cli.roles(known_id) 精准判定；
    原作业终态后统一交回 _job_evidence 复核替代作业。轻巡检查首页，退役前受控补页。
    返回 (ev, fault_confirmed, has_active, uncertain)。"""
    roles_by_id: dict[str, list[dict]] = {}
    known_id, id_bound, _ = _bound_known_id(s, boot_rec)
    max_pages = 5 if require_complete else 1
    ev: JobEvidence | None = None

    if known_id is not None and id_bound:
        try:
            ev = _job_evidence(cli, s, boot_rec=boot_rec, roles_by_id=roles_by_id,
                               human=human, raise_errors=True)
        except P.PlatformError as exc:
            if not P.is_http_404(exc):
                raise
            # 角色记录消失仍须完整列表排除同名重开，其他查询错误不能视为停机。
            roles_by_id[known_id] = []
            ev = JobEvidence(state="unknown", job_id=known_id, identity_ok=False, reason=None, source="error")
        if ev.state == "active" and ev.identity_ok:
            return ev, True, True, False
        if (ev.state == "terminal" and ev.identity_ok) or (require_complete and not roles_by_id[known_id]):
            human()
            inv = P.job_inventory(cli, task_name=s["job"], pool_name=s["pool"], max_pages=max_pages,
                                  human=human, pool_fallback=True, cursor=cursor)
            ev2 = _job_evidence(cli, s, boot_rec=boot_rec, inventory=inv, roles_by_id=roles_by_id,
                                human=human, raise_errors=True,
                                max_alt_roles=3 if not inv.history_complete else None)
            if ev2.state == "active" and ev2.identity_ok:
                return ev2, True, True, False
            if ev2.state == "terminal" and ev2.identity_ok:
                return ev2, False, False, require_complete and not inv.history_complete
            if ev2.source == "conflict":
                return ev2, False, False, True
            return ev2, False, True, not inv.history_complete
        if ev.source in ("conflict", "roles_unknown"):
            return ev, False, False, True
        ev = None

    human()
    inv = P.job_inventory(cli, task_name=s["job"], pool_name=s["pool"], max_pages=max_pages, human=human, pool_fallback=True)
    truncated = not inv.history_complete
    exact = inv.exact(task_name=s["job"], pool_name=s["pool"])
    active = [j for j in exact if _job_active(j)]
    has_unknown = any(_row_status_ambiguous(j) for j in exact)
    fault_confirmed = _match_active_fault_job(cli, s, slots, active, known_id if id_bound else None,
                                              truncated, roles_by_id=roles_by_id, human=human)
    return ev, fault_confirmed, bool(active or has_unknown), truncated or has_unknown


def auto_recover_tick(cfg: dict | None = None, hosts: list[dict] | None = None, *, t: float | None = None,
                      start_fn: _Start | None = None, notify_fn: _Notify | None = None,
                      pace: float = 1.0, human: Callable[[], None] | None = None, fast_only: bool = False) -> list[str]:
    """工作台采集与独立定时器共用平台巡检互斥，避免同轮重复提交。"""
    if not _GRAB_TICK_LOCK.acquire(blocking=False):
        return []
    try:
        return _recover_tick_locked(cfg, hosts, t=t, start_fn=start_fn, notify_fn=notify_fn, pace=pace, human=human, fast_only=fast_only)
    finally:
        _GRAB_TICK_LOCK.release()


def _recover_tick_locked(cfg: dict | None, hosts: list[dict] | None, *, t: float | None,
                         start_fn: _Start | None, notify_fn: _Notify | None, pace: float,
                         human: Callable[[], None] | None, fast_only: bool) -> list[str]:
    if not LS.primary():
        return []
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        return []
    if op().get("active") or DP.restarting():
        return []
    now = board_now() if t is None else t
    # 巡检锁覆盖写入 preflight 至 start 登记操作的窗口。未见活跃操作才可回收。
    if any(_unsent_preflight(tr) for tr in auto_recover_state()["tried"].values()) and LS.primary():
        _interrupt_recover_batch({})
    _check_recover_owner(now, notify_fn, cfg=cfg)
    down_s = float(cfg.get("auto_recover_min", 3)) * 60
    cool_s = float(cfg.get("auto_recover_cool_min", 30)) * 60
    slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
    ar = auto_recover_state()
    boots = boot()
    handoff_registered_fallbacks(slots, boots=boots, ar=ar)
    cands = _recover_candidates(slots, hosts_by_id, fleet_sts, ar, boots, now, down_s, bool(cfg.get("auto_recover")), cfg=cfg)
    fast_ids = {s["id"] for _, s, enabled, fault in cands
                if enabled and (fault or s["id"] in ar["retry"]) and _can_auto_restart(s, boots)}
    if fast_only:
        cands = [item for item in cands if item[1]["id"] in fast_ids]
    if not cands:
        return []
    sess = session(now, cfg)
    logged_in = bool(sess["logged_in"] and sess["state"] != "expired")
    cli = SESS.get("cli") if logged_in else None
    human_fn = _pace_after_first(human if human is not None else _Run(pace).human)
    out: list[str] = []

    def cool_session(sid: str) -> None:
        for key in fast_ids | batch.keys() | {sid}:
            _cool_recover(key, now, RECOVER_ERR_COOL_S, i18n.notice("recover_offline"))

    def _alert_holder_and_admin(s: dict, msg: str, holder_msg: str | None = None) -> None:
        out.append(msg)
        accts = F.holder_notify_accounts(s)
        if accts:
            hmsg = holder_msg or msg
            if notify_fn is not None:
                notify_fn([hmsg], to=accts)
            else:
                notify([hmsg], to=accts, cat="host_lease")

    def _warn_auth_lost(s: dict, since: float, why: str | None = None) -> None:
        sid = s["id"]
        label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
        if _recover_warned(ar, sid, since, "auth_lost"):
            return
        _mark_recover_warned(sid, since, "auth_lost", now)
        ar["warned"][sid] = {"since": round(since), "kind": "auth_lost", "kinds": ["auth_lost"], "t": round(now)}
        tail = f"（{why}）" if why else ""
        msg = i18n.notice("lost_admin", label=label, detail=tail)
        holder_msg = i18n.notice("lost_holder", label=label, detail=tail)
        log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"), "msg": msg}])
        _alert_holder_and_admin(s, msg, holder_msg)

    batch: dict[str, int] = {}
    live_sources: set[str] = set()
    labels = {}
    fault_checked = 0
    refused_one = False
    for since, s, restart_enabled, is_fault in cands:
        sid = s["id"]
        label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
        can_restart = restart_enabled and _can_auto_restart(s, boots)
        # 首台已确认停机时，同轮其余可拉起的失联机也进批，无需等下一次全站采集。
        fast = sid in fast_ids or ((bool(batch) or refused_one) and can_restart)
        if fault_checked >= FAULT_RECHECK_MAX_PER_TICK:
            break
        if fault_checked and not fast:
            continue
        if not logged_in or cli is None:
            if can_restart:
                _warn_auth_lost(s, since)
                _cool_recover(sid, now, RECOVER_ERR_COOL_S, i18n.notice("recover_offline"))
            continue
        fault_checked += 1
        with _platform_slot() as claimed:
            if not claimed or op().get("active") or DP.restarting() or not LS.primary():
                break
            with LOCK:
                cur_cli, cur_at = SESS.get("cli"), SESS.get("at")
            if cur_cli is None:
                cool_session(sid)
                return out
            cur_until = P.token_exp(getattr(cur_cli, "token", None), cur_at)
            if cur_until is not None and cur_until - now <= 600:
                cool_session(sid)
                return out
            try:
                ev, fault_confirmed, has_active, truncated = _check_recover_slot(
                    cur_cli, s, slots, boots.get(sid), human=human_fn)
            except P.AuthError as x:
                err = str(x)
                logout(f"平台故障核对时登录失效，已退出：{err}", mark_expired=True, lost_why=err, t=now, expect_cli=cur_cli)
                cool_session(sid)
                if can_restart:
                    _warn_auth_lost(s, since, err)
                return out
            except P.Refused:
                refused_one = True
                _mark_recover_checked(sid, now)
                _cool_recover(sid, now, RECOVER_ERR_COOL_S, i18n.notice("recover_lookup_refused"))
                continue
            except (P.PlatformError, OSError) as x:
                err = str(x)
                _mark_recover_checked(sid, now)
                cool_session(sid)
                log(f"平台故障核对 {sid} 查询失败：{err}")
                return out
        _mark_recover_checked(sid, now)
        if sid in ar["wake"]:
            _clear_recover_wake(sid)
        if fault_confirmed or (not truncated and has_active):
            if fault_confirmed:
                _mark_host_fault(sid, since, now)
            use_fast = bool(fault_confirmed and can_restart)
            policy = _recover_policy(s, ar, boots)
            fault = ar["platform_fault"].get(sid) or {}
            # 原作业仍活跃时绝不原地重复开机。只有可靠绑定且超时的主机可尝试独立备选池。
            if (use_fast and policy["enabled"] and now >= fault.get("t", now) + policy["wait_s"]
                    and ev and ev.identity_ok and ev.job_id == _bound_known_id(s, boots.get(sid))[0]
                    and not FG.grab_waiting_for(sid) and FG.check_source_eligible(cfg, s)[0]):
                live_sources.add(sid)
            else:
                _cool_recover(sid, now, FAULT_RECHECK_S if use_fast else cool_s,
                              i18n.notice("recover_detect" if use_fast else "recover_active"))
                if fast:
                    continue
                break
        if truncated:
            reason = (ev.reason if ev and ev.reason else None) or "平台作业列表截断，无法确认作业归属或是否已停机"
            _cool_recover(sid, now, RECOVER_ERR_COOL_S, reason)
            log(f"平台故障核对 {sid}：{reason}")
            break
        if not can_restart:
            reason = "缺少有效克隆配置" if restart_enabled else "自动拉起已关闭"
            _cool_recover(sid, now, cool_s, f"平台作业已停，{reason}")
            break
        wait_grab = FG.grab_waiting_for(sid)
        if wait_grab is not None:
            if batch or _try_grab_before_recover(cfg, s, wait_grab, cur_cli, now, start_fn=start_fn, human=human_fn):
                break
        batch[sid] = round(since)
        labels[sid] = (s, label)

    if not batch or not LS.primary() or op().get("active"):
        return out
    # 只在确认可以整批移交时占位，锁忙撤回未发出的占位，不改已提交护栏。
    batch = {sid: since for sid, since in batch.items() if _mark_recover_try(
        sid, since, now, checked_job_id=_bound_known_id(labels[sid][0], boots.get(sid))[0])}
    if not batch:
        return out
    try:
        opts: dict[str, Any] = {"live_sources": live_sources} if live_sources else {}
        (start_fn or start)("recover", cfg, ids=list(batch),
                            down_since=next(iter(batch.values())) if len(batch) == 1 else batch, **opts)
    except Exception as x:  # noqa: BLE001 — 线程尚未启动
        for sid, since in batch.items():
            if _is_transient_start_busy(x) or not LS.primary():
                _unmark_recover_try(sid)
                continue
            s, label = labels[sid]
            _finish_recover_try(sid, since, ok=False, err=str(x), phase="blocked", submit_sent=False, t=now)
            err_msg = i18n.notice("recover_stop", label=label, reason=x)
            log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"), "msg": err_msg}])
            _alert_holder_and_admin(s, err_msg, i18n.notice("recover_stop_holder", label=label, reason=x))
        return out
    for sid, since in batch.items():
        s, label = labels[sid]
        audit_msg = i18n.notice("recover_fallback" if sid in live_sources else "recover_start", severity="info", label=label)
        log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"), "msg": audit_msg}])
        if not _same_down(ar["retry"].get(sid), since):
            _alert_holder_and_admin(s, audit_msg)
    return out


# ---------- 目标池自动抢卡：共享轻巡检、先开后停、核对与善后（#1098） ----------

class _GrabSkipBusy(Exception):
    """源机正在运行实验且未授强停：正常跳过本轮等待空闲，不计错误不熔断。"""


class _GrabPoolGone(Exception):
    """本地资源条件不满足或平台明确拒绝库存请求，退回守候，不计错误。"""


class _GrabPauseTask(Exception):
    """源机身份或迁移资格变化，暂停任务等待人工核对。"""


class _GrabExpiredTask(Exception):
    """提交前守候截止时间已到并已原子置 expired：安全结束且绝不向平台提交。"""


class _GrabAbortedTask(Exception):
    """提交前任务已被外部取消/暂停/状态变更：安全中止且绝不覆写现有状态。"""


class _GrabNeedsReconcile(Exception):
    """提交意图已持久化后结果未知或新机未就绪：保留旧机原样，硬熔断禁止重提。"""


class _GrabCleanupFailed(Exception):
    """新机已就绪，但停旧前复核不通过、停旧失败或旧登记清理失败：保留双机并强告警。"""


def _grab_expiry_notice(task_id: str, message: str) -> str:
    for msg in (i18n.notice("grab_before"), i18n.notice("grab_timeout", id=task_id)):
        if msg == message:
            return msg
    return message


def _grab_notify(task: dict[str, Any], msg: str, holder_msg: str | None = None, *,
                 s: dict | None = None, notify_fn: _Notify | None = None) -> None:
    if notify_fn is not None:
        notify_fn([msg], to=[])
    else:
        notify([msg], cat="fleet_ops")
    holder = (s or {}).get("holder") or task.get("holder")
    if holder:
        target_s = s if (s is not None and "id" in s) else {"id": str(task.get("sid") or ""), "holder": holder}
        accts = F.holder_notify_accounts(target_s)
        if accts:
            hmsg = holder_msg or msg
            if notify_fn is not None:
                notify_fn([hmsg], to=accts)
            else:
                notify([hmsg], to=accts, cat="host_lease")


def _grab_probe_source(old: dict, probe: _Probe, probe_mine: _Probe, *, cached_since: float | None = None) -> tuple[str | None, str, dict | None]:
    if C.is_fleet_worker_managed(old):
        hid = C.fleet_host_id(old) or old["id"]
        st, what = _probe_mine(hid, borrowed=F.borrowed(old), grab=True) if probe_mine is _probe_mine else probe_mine(hid)
    elif cached_since is not None and probe is _probe:
        st, what = _probe_sample(old["id"], cached_since)
    else:
        st, what = _probe(old["id"], grab=True) if probe is _probe else probe(old["id"])
    return st if st in ("idle", "keepalive", "job", "unknown") else None, what, _lw(old)


def _grab_check_source_and_old_job(
    cfg: dict, task: dict[str, Any], old: dict, *, probe: _Probe, probe_mine: _Probe,
    now: float, notify_fn: _Notify | None = None, confirmed_stopped: bool = False,
) -> None:
    """只读本地绑定与负载。平台核验留在新机就绪后，不用旧快照授权停机。"""
    if not FG.source_matches(task, old):
        raise _GrabPauseTask(FG.SOURCE_CHANGED)
    brec = boot().get(old["id"])
    jid, bound, why = _bound_known_id(old, brec)
    if not bound or not jid:
        raise _GrabSkipBusy(why or "源作业缺少可靠绑定，请先与平台核对")
    locked_jid = task.get("source_job_id")
    if jid != locked_jid:
        had_force = task.get("force_ack")
        if not FG.refresh_source_job_id(old, jid, preflight=task, boot_rec=brec, now=now):
            raise _GrabSkipBusy("源作业已被占用或任务已变化，跳过本轮")
        if had_force and not task.get("force_ack"):
            reason = i18n.notice("grab_changed" if locked_jid else "grab_unbound")
            msg = i18n.notice("grab_revoke", reason=reason)
            log_events([{"kind": "grab", "host": old["id"], "who": task.get("holder"), "msg": msg}], now)
            _grab_notify(task, msg, s=old, notify_fn=notify_fn)
    elif jid in FG.claimed_source_job_ids(exclude_task_id=task["id"]):
        raise _GrabSkipBusy("源作业已被占用，跳过本轮")

    if _is_unresolved_submit(auto_recover_state()["tried"].get(old["id"])):
        raise _GrabSkipBusy(i18n.notice("recover_busy"))
    if confirmed_stopped or task.get("force_ack"):
        return  # 已验证绑定且有授权时无需等待空闲样本，停旧时仍要实测。
    since = now - 2.5 * cfg.get("interval", 600)
    st, what, lw = _grab_probe_source(old, probe, probe_mine, cached_since=since)
    if st is None:
        if FB.quota_usage(cfg)["by_id"].get(old["id"]) == 0:
            return  # 已核实平台停机的旧登记没有可用样本，净配额也不扣旧。
        raise _GrabSkipBusy("暂未取得有效的源机状态，等待下次探测")
    risk_why = _risk(old, st, what, lw, kind="grab")
    if risk_why:
        raise _GrabSkipBusy(f"源机 {old['id']} {risk_why}，默认不打断，跳过本轮等待空闲")


def _grab_resolve_new_endpoint(cli: P.Client, cfg: dict, plan: dict, nj: dict, old: dict | None,
                               human: Callable[[], None]) -> dict[str, Any]:
    """严格从新作业真实 roles 解析连接端点与新 SID（禁止盲用旧节点或计划端口推断）。"""
    human()
    roles = cli.roles(nj["id"])
    if not isinstance(roles, list) or not roles:
        raise P.PlatformError(f"新作业 {nj.get('id')} 角色列表为空，无法核实节点与 SSH 端口")
    d = from_detail({"workTaskRoleVOList": roles, "poolName": plan["pool"], "createTime": nj.get("createTime")})
    ip = d.get("ip")
    p22 = (d.get("ports") or {}).get("22")
    if not ip or not p22 or not str(p22).isdigit():
        raise P.PlatformError(f"新作业 {nj.get('id')} 缺少真实节点 IP 或 22 端口映射（ip={ip!r}, ports={d.get('ports')!r}）")
    nport = int(str(p22))
    if nport != plan["port"]:
        raise P.PlatformError("新作业的实际端口与提交计划不符，已保留旧机")
    if not (P.PORTS[0] <= nport <= P.PORTS[1]):
        raise P.PlatformError(f"新作业映射端口 {nport} 超出平台范围")
    node = FB.ext_host(str(ip), cfg)
    if not node:
        raise P.PlatformError(f"新作业在 {ip} 上，无法映射到本机 SSH 地址")
    if old and old.get("ssh") == node and int(old.get("port") or 0) == nport:
        raise P.PlatformError(f"新作业端点 {node}:{nport} 与旧机相同，拒绝覆盖")
    nsid = FB.sid_of(node, nport)
    active_ids = {s["id"] for s in FB.slots(cfg)}
    if nsid in active_ids and (not old or nsid != old["id"]):
        raise P.PlatformError(f"新端点对应主机 ID {nsid} 已被其他在用主机占用")
    return {"node": node, "port": nport, "sid": nsid, "ip": str(ip), "detail": d, "roles": roles}


def _grab_prepare_plan(
    cli: P.Client, cfg: dict, task: dict[str, Any], old: dict | None, *,
    now: float, pool_rows: list[dict] | None = None, pool_specs: list[dict] | None = None,
    reserved_ports: Iterable[int] = (),
) -> dict[str, Any]:
    """复用本轮零排队规格、克隆与本地端口表。缺规格或迁移源模板时各补读一次。"""
    act = FG.task_active_target(task)
    target_pool = str(act["pool"])
    tier = int(act["tier"])
    need_gpus = int(task.get("gpus") or 1)
    holder = str(task["holder"])
    rows = pool_rows
    pool_id = FB.pool_id_of(target_pool, pool_rows=rows)
    if pool_id in (None, "") and rows is None:
        rows = cli.pools()
        pool_id = FB.pool_id_of(target_pool, pool_rows=rows)
    if pool_id in (None, ""):
        raise P.PlatformError(f"无法解析目标池 {target_pool} 的平台 poolId")
    prefer_spec = act.get("spec") or None
    specs = pool_specs
    if specs is None:
        specs = FB.grab_pool_specs(target_pool, pool_id, rows or [], now, need_gpus, prefer_spec)
        if specs is None:
            specs = FB.fetch_pool_specs(cli, pool_id, pool_rows=rows, allow_pool_refetch=False)
            FB.merge_pool_rows(rows, now, extra_specs={target_pool: specs}, extra_ids={target_pool: pool_id})
    picked_sp, sp_note = FB.pick_target_spec(specs, need_gpus, prefer_spec=prefer_spec)
    if picked_sp is None:
        raise _GrabPoolGone(f"目标池 {target_pool} 当前无满足严格零排队条件的规格（{sp_note}）")
    spec_id = str(picked_sp["specificationId"])

    src_clone = None
    if old is not None:
        src_clone = (boot().get(old["id"]) or {}).get("clone")
        if not src_clone:
            src_clone = cli.clone(task["source_job_id"])
            _cache_slot_clone(old, task["source_job_id"], src_clone, now)
    base, tpl_src, tpl_err = FB.resolve_target_base(
        cfg, target_pool=target_pool, target_pool_id=pool_id,
        source_clone=src_clone, holder=holder, target_spec=spec_id, pool_rows=rows,
    )
    if base is None:
        raise P.PlatformError(tpl_err or f"目标池 {target_pool} 缺少可用开机模板")

    # 尝试后缀让响应丢失后的精确查询只命中本轮，平台名称上限由 job_name 统一处理。
    job_n = FB.job_name(holder, FB.taken_jobs(cfg), suffix=task["attempt"]["id"])
    nodes = FB.pool_nodes(cfg, target_pool)
    if not nodes and rows:
        for row in rows:
            if isinstance(row, dict) and row.get("poolName") == target_pool and row.get("host"):
                ext = FB.ext_host(str(row["host"]), cfg)
                if ext and ext not in nodes:
                    nodes.append(ext)
    running = platform_state().get("running") or []
    used = FB.used_ports(cfg, ((j["ssh"], j["port"]) for j in running if j.get("ssh") and j.get("port")))
    for node in nodes:
        used.setdefault(node, set()).update(reserved_ports)
    prefer_port = FB.back_port(cfg, target_pool, holder)
    port, why = FB.pick_port(cfg, nodes, used, prefer=prefer_port, tcp=None, what="上次的端口")
    if old is not None and isinstance(src_clone, dict):
        img = FB.image_of({"clone": src_clone}) or FB.settings_of(FB.people(cfg).get(holder) or {})[0]
        cmd = FB.run_cmd_of({"clone": src_clone}) or FB.settings_of(FB.people(cfg).get(holder) or {})[1]
    else:
        img, cmd, _ = FB.settings_of(FB.people(cfg).get(holder) or {})
    c = FB.compose(base, job_n, img, cmd, port, spec=spec_id, gpus=need_gpus, pool_id=pool_id)
    checks = FB.check(
        cli, c, local_only=True, specs=specs, strict_spec=True, require_zero_queue=True,
        pool_rows=rows, allow_pool_refetch=False,
    )
    bad = [x for x in checks if x["ok"] is False]
    if bad:
        raise P.PlatformError("；".join(f"{x['item']}：{x['note']}" for x in bad) + "；什么都没动")
    return {
        "job": job_n, "pool": target_pool, "pool_id": pool_id, "tier": tier, "port": port, "c": c,
        "nodes": nodes, "spec": spec_id, "spec_name": FB.spec_name(specs, spec_id),
        "gpus": need_gpus, "template_source": tpl_src,
        "note": f"目标 {target_pool} / {FB.spec_name(specs, spec_id)}，{need_gpus} 卡，作业 {job_n}，端口 {port}（{why}）",
    }


def _host_edits(now_fn: Callable[[], float]) -> _HostEdits:
    return {
        "holder": C.set_fleet_holder, "add": C.add_fleet_server, "remove": C.remove_fleet_server,
        "add_mine": lambda *a: C.add_mine_host(*a)[1],
        "return_mine": lambda hid: C.set_returned(hid, fmt_time(now_fn(), year=True)),
    }


def _is_same_mine_holder(old: Mapping[str, Any] | None, new_srv: Mapping[str, Any] | None) -> bool:
    """仅同持有人自用受管机允许自动替换项目可用算力中的旧主机 ID。"""
    if not old or not new_srv or not old.get("mine") or not new_srv.get("mine"):
        return False
    old_h = str(old.get("holder") or "").strip()
    new_h = str(new_srv.get("holder") or "").strip()
    return bool(old_h and new_h and old_h.casefold() == new_h.casefold())


def _sync_mine_compute_host(
    cfg: dict, old: Mapping[str, Any] | None, new_id: str | None, *,
    by: str, reason: str, now: float,
) -> list[str]:
    """旧自用受管机确认退役且新机已就绪后，幂等同步项目可用算力范围（异常仅记日志不阻断闭环）。"""
    nid = str(new_id or "").strip()
    oid = str((old or {}).get("id") or "").strip()
    if not old or not old.get("mine") or not oid or not nid or oid == nid:
        return []
    new_srv = next((s for s in FB.slots(F.conf() or cfg) if s["id"] == nid), None)
    if not _is_same_mine_holder(old, new_srv):
        return []
    try:
        return PJ.replace_compute_host(oid, str(cast(dict, new_srv)["id"]), by=by, reason=reason, t=now)
    except Exception as exc:  # noqa: BLE001 — 同步失败不阻断已完成停旧/登记的平台闭环
        log(f"同步项目可用算力 {oid} -> {nid} 失败：{type(exc).__name__}: {exc}")
        return []


def _grab_register_new(
    cfg: dict, task: dict[str, Any], plan: dict, nj: dict, ep: dict[str, Any],
    hosts: _HostEdits, to_me: bool, t1: float,
) -> dict[str, Any]:
    """两阶段配置提交第 1 阶段：原子登记新机并写新机 boot.json，原样保留旧机配置与历史。"""
    nsid, node, nport, pl, job, holder = ep["sid"], ep["node"], ep["port"], plan["pool"], plan["job"], str(task["holder"])
    with C.HOSTS_LOCK:
        if to_me:
            nsid = cast(str, hosts["add_mine"](nsid, job, node, nport, pl, f"{nsid}（自用）", holder))
        else:
            hosts["add"](nsid, holder, node, nport, pl, job)
    new_srv = {"id": nsid, "holder": holder, "job": job, "ssh": node, "port": nport, "pool": pl, "mine": to_me}

    def _upd_boot(b: dict[str, Any]) -> None:
        x = b.setdefault(nsid, {})
        x.pop("dropped", None)
        x.update(
            ep["detail"], holder=holder, job=job, job_id=nj.get("id"), created=nj.get("createTime"),
            clone=plan["c"], clone_job=nj.get("id"), clone_t=round(t1), src="自动抢卡", t=round(t1),
        )

    F.edit_state("boot.json", _upd_boot)
    _forget_recover_slot(nsid, keep_unresolved=True)
    if not to_me:
        F.sync_started(nsid, parse_time(nj.get("createTime")) or t1)
    _clear_stopped(nsid)
    _clear_host_probe_cache(nsid)
    F._event("fleet_boot", nsid, f"{holder}（{nsid}）自动抢卡：新作业 {_created(nj)} 创建（{pl}，22→{nport}）", t1, holder)
    return new_srv


def _grab_ready_new_service(
    cfg: dict, new_srv: dict[str, Any], to_me: bool,
    *, ssh_fn: F.SSH, forget_fn: Callable[[dict], None], ssh_poll: float, ssh_wait_s: float,
    probe: _Probe, start_worker: Callable[[str], tuple[int, str]] | None, ovr: R.Override | None,
) -> str:
    """确认新机 SSH 与服务就绪（普通机开保活；自用受管机拉起新 worker）。"""
    tgt = next((s for s in FB.mine(cfg) if s["id"] == new_srv["id"]), new_srv) if to_me else new_srv
    forget_fn(tgt)
    if to_me:
        _until(lambda: ssh_fn(tgt, "true", timeout=60)[0] != 255, "连上", ssh_wait_s, ssh_poll)
        note = _restore_worker(tgt, start_worker or R._start_worker, ovr or R._ovr, cfg.get("lease_days"), None)
        return f"ssh 已连上，{note}"
    note = keepalive(tgt, cfg, ssh_fn, ssh_poll, ssh_wait_s)
    _probe(new_srv["id"], suppress_up=True) if probe is _probe else probe(new_srv["id"])
    return note


def _grab_thread_alive() -> bool:
    """检查当前进程是否存在活跃或正在启动中的 fleet-grab 后台线程。"""
    with LOCK:
        if any(t.name == "fleet-grab" for t in _STARTING):
            return True
    return any(t.name == "fleet-grab" and t.is_alive() for t in threading.enumerate())


def _recover_orphaned_grab(
    now: float, *, active_op: dict[str, Any] | None = None, notify_fn: _Notify | None = None,
) -> list[str]:
    """同节点崩溃重启后恢复无人执行的在途抢卡任务并写审计日志/发告警（唯一实现）。"""
    recovered = FG.recover_orphaned_tasks(now, active_op=active_op, live_grab_thread=_grab_thread_alive())
    msgs: list[str] = []
    for task in recovered:
        tid = str(task.get("id") or "")
        st = str(task.get("status") or "")
        note = task.get("last_note") or ""
        route = FG.format_targets_route(task)
        if st == "needs_reconcile":
            msg = i18n.notice("grab_frozen", severity="urgent", id=tid, holder=task.get('holder'), route=route, note=note)
        else:
            msg = i18n.notice("grab_interrupted", id=tid, holder=task.get('holder'), route=route, note=note)
        log_events([{"kind": "grab", "host": task.get("sid"), "who": task.get("holder"), "msg": msg}], now)
        _grab_notify(task, msg, notify_fn=notify_fn)
        msgs.append(msg)
    return msgs


def _grab_record_error_and_notify(
    task_id: str, err: str, *, now: float, s: dict | None = None,
    notify_fn: _Notify | None = None, count_error: bool = True,
    last_reason: str | None = None,
    expected_statuses: Container[str] = ("waiting", "running"),
    expected_rev: int | None = None,
    expected_attempt_id: str | None = None,
) -> tuple[bool, int, dict[str, Any]]:
    """记录抢卡任务非满卡错误；首次达到熔断阈值转 tripped 时统一写事件并通知管理员与持有人（唯一实现）。"""
    tripped, cnt, t_after = FG.record_task_error(
        task_id, err, now=now, count_error=count_error, last_reason=last_reason,
        expected_statuses=expected_statuses, expected_rev=expected_rev, expected_attempt_id=expected_attempt_id,
    )
    if tripped:
        msg = i18n.notice("grab_trip", severity="urgent", id=task_id, count=cnt, reason=err)
        log_events([{"kind": "grab", "host": t_after.get("sid"), "who": t_after.get("holder"), "msg": msg}], now)
        _grab_notify(t_after, msg, s=s, notify_fn=notify_fn)
    return tripped, cnt, t_after


def _grab_current_source(cfg: dict, task: dict, err_cls: type[Exception]) -> dict:
    """平台操作可能跨越多次配置变更，每次不可逆操作前重新核对登记。"""
    current = F.conf() or cfg
    s = next((x for x in FB.slots(current) if x["id"] == task.get("sid")), None)
    if s is None or not FG.source_matches(task, s):
        raise err_cls(FG.SOURCE_CHANGED)
    ok, why = FG.check_source_eligible(current, s)
    if not ok:
        raise err_cls(why or "源机不再符合迁移条件，请人工核对")
    return s


def _grab_drained_probe(hid: str, until: float, poll: float) -> tuple[str | None, str]:
    """worker 先读指令再采样，只有带本次排空的状态才可用于停旧。"""
    from . import overview as O, workerctl

    host = workerctl.host_conf(hid)
    deadline = time.monotonic() + 25
    while (remaining := int(deadline - time.monotonic())) > 0:
        raw, err = O.fetch(host, timeout=remaining, status_only=True)
        if err or not raw:
            break
        parts = raw.split(O.SEP + "\n")
        if len(parts) < 4:
            break
        clock, alive = O._clock_alive(parts[3])
        try:
            st = json.loads(parts[0] or "{}")
        except ValueError:
            break
        if (alive and clock and clock < until and st.get("host") == hid
                and 0 <= clock + 1 - st.get("t", 0) < C.STALE_S
                and any(o.get("kind") == "drain" and o.get("target") == "grab" and o.get("until") == until
                        for o in st.get("overrides") or [])):
            if not isinstance(st.get("running"), list) or not isinstance(st.get("gpu_procs"), list):
                break
            state, what = _worker_load(dict(status=st, worker_up=True), grab=True)
            if state is not None:
                return state, what
            break
        if poll > 0:
            time.sleep(min(poll, 3, max(0, deadline - time.monotonic())))
    raise _GrabCleanupFailed("未取得本次排空生效后的有效 worker 负载，已保留双机")


def _grab_verify_before_retire(
    r: _Run, cli: P.Client, cfg: dict, task: dict[str, Any], old: dict, new_jid: str | None,
    *, probe: _Probe, probe_mine: _Probe, ssh_fn: F.SSH | None = None,
    check_new_health: bool = False, err_cls: type[Exception] = _GrabCleanupFailed,
    now: float | None = None,
) -> dict:
    """停旧前完整安全复核（正常先开后停与 cleanup_failed 的 retry_stop_old 善后共用唯一实现）：
    1. 主备租约仍为主节点；
    2. 新作业在平台仍处于运行态（隔时善后额外核实新机仍在主机清单且 SSH/服务健康，防双空）；
    3. 源机仍满足准入条件（非借用中/非归还中/非升格常驻/非算力池）；
    4. 实时探测源机状态并校验在跑实验风险与 force_ack（未授权强停绝不停旧机）。"""
    njid = str(new_jid or "").strip()
    if not njid:
        raise err_cls("缺少新作业 ID，无法核实新机运行状态，已保留旧机以防双空")
    n_roles = cli.roles(njid)
    if not n_roles or not _roles_running(n_roles):
        raise err_cls(f"停旧前复核发现新作业 {njid} 未处于运行态，已保留旧机，请人工核对")
    att = task.get("attempt") or {}
    if att.get("new_port") and not P.roles_port_ok(n_roles, att["new_port"]):
        raise err_cls("新机端口与交接记录不符，已保留旧机")
    if check_new_health:
        new_sid = str(att.get("new_sid") or "").strip()
        new_srv = next((x for x in FB.slots(cfg) if x["id"] == new_sid), None) if new_sid else None
        if new_srv is None:
            raise err_cls(f"停旧前复核发现新机 {new_sid or '(未登记)'} 已不在主机清单中，已保留旧机以防双空")
        ssh_chk = ssh_fn or F.ssh
        rc, _out, _err = ssh_chk(new_srv, "true", timeout=60)
        if rc != 0:
            raise err_cls(f"停旧前复核发现新机 {new_sid} SSH 不可达（rc={rc}），已保留旧机以防双空")
    r.human()
    cur_old = _grab_current_source(cfg, task, err_cls)
    jid, bound, _ = _bound_known_id(cur_old, boot().get(cur_old["id"]))
    if not bound or jid != task.get("source_job_id"):
        raise err_cls("源作业绑定不符，已保留双机，请人工核对")
    st, what, lw = _grab_probe_source(cur_old, probe, probe_mine)
    if not LS.primary():
        raise err_cls("停旧前主备租约变更，已保留双机，请人工核对后善后")
    if st is None:
        raise err_cls(f"停旧前无法探测旧机 {old['id']} 状态，已保留双机请人工核对")
    risk_why = _risk(cur_old, st, what, lw, kind="grab")
    if risk_why:
        if not task.get("force_ack"):
            raise err_cls(f"停旧前复核发现旧机 {old['id']} {risk_why}，未授强停已保留双机，请人工善后")
        log_events([{"kind": "grab_force_ack", "host": cur_old["id"],
                     "who": task.get("force_ack_by") or task.get("created_by"),
                     "msg": f"自动抢卡任务 {task['id']} 停旧复核已凭强停授权放行（旧机 {cur_old['id']} 当前{risk_why}）"}],
                   now if now is not None else board_now())
    return cur_old


def _grab_retire_job(r: _Run, cli: P.Client, task: dict, old: dict) -> dict | None:
    """复核原作业与同槽替代作业。已确认终态只清登记，绝不把强停授权转给替代作业。"""
    rec = boot().get(old["id"])
    jid, bound, _ = _bound_known_id(old, rec)
    if not bound or not jid or jid != task.get("source_job_id"):
        raise _GrabCleanupFailed("源作业绑定已变化，保留双机请人工核对")
    r.human()
    inv = P.job_inventory(cli, task_name=old["job"], pool_name=old["pool"], max_pages=2, human=r.human, pool_fallback=True)
    ev = _job_evidence(cli, old, boot_rec=rec, inventory=inv, human=r.human)
    if not ev.identity_ok or ev.job_id != jid:
        raise _GrabCleanupFailed(ev.reason or "源作业身份不符，保留双机请人工核对")
    if ev.state == "terminal" and inv.history_complete:
        return None
    if (ev.state != "active" or not ev.row or P.job_id(ev.row) != jid
            or not P.roles_port_ok(ev.roles, old["port"]) or _roles_state(ev.roles)[0] != "active"
            or not any(P.job_id(x) == jid and _job_active(x)
                       for x in inv.exact(task_name=old["job"], pool_name=old["pool"]))):
        raise _GrabCleanupFailed("未核实源作业名称、池、端口或运行状态，保留双机请人工核对")
    return ev.row


def _grab_recheck_and_retire_old(
    r: _Run, cli: P.Client, cfg: dict, task: dict[str, Any], old: dict, new_jid: str,
    *, hosts: _HostEdits, probe: _Probe, probe_mine: _Probe, wait_s: float, poll: float,
    now_fn: Callable[[], float], ovr: R.Override | None = None, retry_ssh: F.SSH | None = None,
    stop_old_worker: Callable[[str], tuple[int, str]] | None = None,
) -> None:
    """新机就绪后才核实旧作业、临时排空和复核负载。人工重试走同一条停旧路径。"""
    locked = False
    end = None
    hid = C.fleet_host_id(old) or old["id"]
    try:
        old = _grab_current_source(cfg, task, _GrabCleanupFailed)
        oj = _grab_retire_job(r, cli, task, old)
        if oj is not None:
            if not LS.primary():
                raise _GrabCleanupFailed("停旧前主备租约已变化")
            if C.is_fleet_worker_managed(old):
                end = lease_end(parse_time((boot().get(old["id"]) or {}).get("created")), cfg.get("lease_days"))
                drain_at = now_fn()
                locked, _ = R.lock_drain(hid, end, reason="grab", ovr=ovr, t=drain_at)
                if not locked:
                    raise _GrabCleanupFailed("旧机排空失败，已保留双机")
                if not task.get("force_ack") and probe_mine is _probe_mine:
                    probe_mine = lambda host_id: _grab_drained_probe(host_id, R.grab_drain_until(drain_at), poll)

            def before_stop() -> None:
                nonlocal old
                old = _grab_verify_before_retire(
                    r, cli, cfg, task, old, new_jid, probe=probe, probe_mine=probe_mine,
                    ssh_fn=retry_ssh, check_new_health=retry_ssh is not None, now=now_fn(),
                )
                if locked and stop_old_worker is not None:
                    rc, msg = stop_old_worker(hid)
                    if rc:
                        raise _GrabCleanupFailed(f"停止旧 worker 失败：{msg}")

                def retiring(x: dict) -> None:
                    if retry_ssh is None:
                        x.update(status="retiring", last_note="新机已就绪，正在停止旧作业")
                    x["attempt"].update(old_stop_sent=True, stage="retiring")
                FG.update_task(task["id"], retiring, now=now_fn())

            stop_job(r, cli, old["id"], oj, old["job"], wait_s, poll,
                     hid=hid if C.is_scm_slot(old) else None, pool=old["pool"], before_stop=before_stop)
            locked = False  # 停机已销毁容器，临时排空随 worker 消失。
        elif C.is_fleet_worker_managed(old):
            R.forget_stopped_grab(hid)
        FG.update_task(task["id"], lambda x: x["attempt"].update(old_stopped=True), now=now_fn())
        _mark_off(hosts, _grab_current_source(cfg, task, _GrabCleanupFailed), oj, now_fn(), drop=True)
        FG.update_task(task["id"], lambda x: x["attempt"].update(old_retired=True), now=now_fn())
    except Exception as exc:  # noqa: BLE001 — 新机已就绪，保留双机登记等待人工善后
        _grab_release_old_drain(old, locked, ovr, end, now_fn())
        raise _GrabCleanupFailed(f"旧机停止或清理未完成：{exc}") from None


def _grab_release_old_drain(old: dict | None, locked: bool, ovr: R.Override | None, end: float | None, now: float) -> None:
    if not locked or old is None:
        return
    hid = C.fleet_host_id(old) or old["id"]
    try:
        if not R.unlock_idle_drain(hid, end, ovr=ovr, reasons=("grab",), t=now):
            log(f"抢卡回滚未能释放 {hid} 的临时排空")
    except Exception as exc:  # noqa: BLE001
        log(f"抢卡回滚释放 {hid} drain 失败：{exc}")


def _retire_recovery_origin(cfg: dict, cli: P.Client, task: dict, now: float, *,
                            human: Callable[[], None] = lambda: None, hosts: _HostEdits | None = None) -> bool:
    """回迁选档前只清理已证实终态、无替代作业且身份未变的原登记。绝不发停机。"""
    recovery = task.get("recovery") or {}
    if not recovery:
        return True
    sid = recovery["sid"]
    slots = FB.slots(cfg)
    origin = next((s for s in slots if s["id"] == sid), None)
    if not origin:
        return True
    original = recovery.get("original_source") or {}
    jid = recovery.get("original_job_id")
    rec = boot().get(sid)
    ar = auto_recover_state()
    binding = _bound_known_id(origin, rec)
    # 旧回迁单结清且冷备过期后可删。已有快照不能用当前登记覆盖。
    legacy = "original_job_id" not in recovery and "original_source" not in recovery
    if legacy:
        jid = binding[0]
        original = ar["policies"].get(sid) or FG.source_identity(origin)
    if (not jid or binding != (jid, True, None) or not FG.source_matches(original, origin)
            or (legacy and (task.get("holder") != origin["holder"] or recovery.get("original_pool") != origin["pool"]))):
        log(f"_retire_recovery_origin({sid}) original_job_id/original_source: {binding[2] or i18n.notice('recover_changed')}")
        return False
    if not FG.check_source_eligible(cfg, origin)[0] or _is_unresolved_submit(ar["tried"].get(sid)):
        return False
    identity = {**_service_identity(origin, rec or {}), "task": task["id"], "owner": LS.ident()}
    saved = ar["origin_checks"].get(sid)
    cursor = saved["cursor"] if saved and saved["identity"] == identity else {}
    ev, _, active, uncertain = _check_recover_slot(cli, origin, slots, rec, require_complete=True,
                                                   cursor=cursor, human=human)
    if saved or cursor:
        # 只留排重、核对同槽位和状态所需的字段，不能把整份平台响应写进恢复记录。
        def checkpoint(d: dict) -> None:
            checks = d.setdefault("origin_checks", {})
            if not cursor or not ev or ev.job_id != jid or ev.source in ("conflict", "error", "roles_unknown") or not uncertain:
                checks.pop(sid, None)
                return
            fields = ("id", "taskName", "poolName", "runningCount", "status", "taskStatus", *_ACTIVE_COUNT_KEYS)
            cursor["rows"] = [{k: row[k] for k in fields if k in row} for row in cursor.get("rows", [])]
            checks[sid] = {"identity": identity, "cursor": cursor}

        LS.need(i18n.notice("recover_policy"))
        F.edit_state("auto_recover.json", checkpoint, strict=True)
    if active or uncertain or not ev or not ev.identity_ok or ev.state != "terminal" or ev.job_id != jid:
        return False
    with C.HOSTS_LOCK:
        current = F.conf() or cfg
        src = next((s for s in FB.slots(current) if s["id"] == sid), None)
        if (not src or not FG.source_matches(original, src) or src["ssh"] != origin["ssh"]
                or _bound_known_id(src, boot().get(sid)) != (jid, True, None)
                or not FG.check_source_eligible(current, src)[0]):
            return False
        LS.need(i18n.notice("recover_policy"))
        _mark_off(hosts or _host_edits(lambda: now), src, ev.row or {"id": jid}, now)
        _sync_mine_compute_host(current, src, task.get("sid"), by="自动拉起", reason="跨池恢复迁移", now=now)
    return True


def _refresh_recovery_origins(cfg: dict, cli: P.Client, tasks: list[dict], now: float, human: Callable[[], None]) -> dict:
    """在本轮配额快照之前释放已停原机。未确认的原池先跳过，其他档位仍可选。"""
    pace = _pace_after_first(human)
    for task in tasks:
        if not task.get("recovery"):
            continue
        try:
            if _retire_recovery_origin(cfg, cli, task, now, human=pace):
                cfg = F.conf() or cfg
                continue
        except P.AuthError:
            raise
        except (P.PlatformError, OSError) as exc:
            log(f"_retire_recovery_origin({task['recovery']['sid']}) {type(exc).__name__}: {exc}")
        task["_origin_busy"] = True
    pace()  # 下一次请求是池列表。
    return cfg


def _grab_submit_and_handoff(
    r: _Run, cli: P.Client, cfg: dict, task: dict[str, Any], old: dict | None,
    plan: dict[str, Any], *, key: str, account: str | None, wait_s: float, poll: float,
    ssh_fn: F.SSH, forget_fn: Callable[[dict], None], ssh_poll: float, ssh_wait_s: float,
    hosts: _HostEdits, probe: _Probe, start_worker: Callable[[str], tuple[int, str]] | None,
    ovr: R.Override | None,
    now_fn: Callable[[], float], mark_sent: Callable[[bool], None],
) -> tuple[dict, dict[str, Any], dict[str, Any]]:
    """执行提交新作业、等待运行、验证 SSH、两阶段第 1 阶段登记与服务就绪；提交后异常一律转 needs_reconcile 保留旧机。"""
    task_id = task["id"]
    sent_local = False

    before_ids = sorted(_known_jobs())

    def _on_before_submit() -> None:
        nonlocal sent_local
        current = F.conf() or cfg
        recovery = task.get("recovery") or {}
        if recovery and plan["pool"] == recovery["original_pool"]:
            if not _retire_recovery_origin(current, cli, task, now_fn(), human=r.human):
                raise _GrabSkipBusy(i18n.notice("recover_active"))
            current = F.conf() or current
        if old is not None:
            src = _grab_current_source(current, task, _GrabPauseTask)
            jid, bound, _ = _bound_known_id(src, boot().get(src["id"]))
            if not bound or jid != task.get("source_job_id"):
                raise _GrabSkipBusy("源作业已变化，下轮重新核对")
        state = FG.load_state()
        if plan["pool"] in recover_priority_pools(current, now=now_fn(), grab=state, boots=boot()):
            raise _GrabPoolGone(i18n.t("admin.grab_recover_priority"))
        if FG.has_pending_cleanup(current, plan["pool"], state=state):
            raise _GrabPoolGone("同类池有待善后任务，继续守候")
        quota = FG.quota_preview_for_pool(
            current, plan["pool"], mode=task["mode"], sid=task.get("sid"), source_pool=task.get("source_pool"),
            gpus=plan["gpus"], state=state, exclude_task_id=task_id,
        )
        if not quota["ok"]:
            raise _GrabPoolGone(quota["note"])
        outcome, cur_t = FG.mark_submitting(task_id, now=now_fn(), expected_attempt_id=att_id,
                                            plan=plan, before_ids=before_ids, clock_offset_s=P.clock_offset(cli))
        if outcome == "paused":
            raise _GrabPauseTask(cur_t.get("last_note") or "提交前收到暂停请求，已安全暂停，未向平台提交")
        if outcome == "expired":
            raise _GrabExpiredTask(cur_t.get("last_note") or "提交前守候已到期，已自动结束，未向平台提交")
        if outcome != "submitting":
            raise _GrabAbortedTask(f"提交前任务状态已变为 {cur_t.get('status')}，已中止提交")
        sent_local = True
        mark_sent(True)

    def _on_submitted(ret_id: str | None, sub_t: float) -> None:
        offset_s = P.clock_offset(cli)
        if ret_id is not None or offset_s is not None:
            def _save_sub(x: dict[str, Any]) -> None:
                a = x.get("attempt")
                if isinstance(a, dict):
                    a["submit_at"] = round(sub_t)
                    if offset_s is not None:
                        a["clock_offset_s"] = offset_s
                    if ret_id is not None:
                        a["new_job_id"] = str(ret_id)
                        if not a.get("orig_new_job_id"):
                            a["orig_new_job_id"] = str(ret_id)

            FG.update_task(task_id, _save_sub, now=now_fn())

    def _on_refused() -> None:
        nonlocal sent_local
        sent_local = False
        mark_sent(False)
        def revert(x: dict) -> None:
            att = x.get("attempt") or {}
            if att.get("id") == att_id:
                att.update(submit_sent=False, refused=True, stage="refused")

        FG.update_task(task_id, revert, now=now_fn())

    att_id = (task.get("attempt") or {}).get("id") if isinstance(task.get("attempt"), dict) else None
    try:
        nj = submit_job(
            r, cli, key, plan["c"], plan["job"], plan["pool"], wait_s, poll,
            local_before=before_ids, port=plan["port"],
            unique_name=_is_unique_attempt_job(plan.get("job"), att_id),
            on_before_submit=_on_before_submit,
            on_submitted=_on_submitted, on_refused=_on_refused,
        )
    except P.Refused as exc:
        if not sent_local and _is_capacity_refusal(str(exc)):
            raise _GrabPoolGone("目标池空卡已被抢完，继续守候") from None
        raise
    except Exception as exc:  # noqa: BLE001 — 提交意图已落盘，绝不自动重提
        if sent_local:
            offset_s = P.clock_offset(cli)
            if offset_s is not None:
                FG.update_task(
                    task_id,
                    lambda x: (x.get("attempt") or {}).update(clock_offset_s=offset_s),
                    now=now_fn(),
                )
            raise _GrabNeedsReconcile(f"新作业提交结果未知或启动失败（旧机已保留）：{exc}") from None
        raise

    FG.update_task(
        task_id,
        lambda x: (
            x.update(status="handoff", last_note=f"新作业 {nj.get('id')} 已运行，正在验证 SSH 与登记新机"),
            (x.get("attempt") or {}).update(
                new_job_id=str(nj.get("id") or ""), new_created=nj.get("createTime"), stage="handoff",
            ),
        ),
        now=now_fn(),
    )
    r.step(f"新作业 {_created(nj)} 创建（ID {nj.get('id')}）")

    to_me = bool(old.get("mine")) if old is not None else False
    if old is None and account:
        actor, err_p = person_of(account)
        if not err_p and actor and actor.casefold() == str(task["holder"]).casefold():
            to_me = True

    try:
        ep = _grab_resolve_new_endpoint(cli, cfg, plan, nj, old, r.human)
        FG.update_task(
            task_id,
            lambda x: (x.get("attempt") or {}).update(
                new_sid=ep["sid"], new_ip=ep["ip"], new_port=ep["port"], new_mine=to_me,
            ),
            now=now_fn(),
        )
        task["attempt"]["new_port"] = ep["port"]
        temp_srv = {"id": ep["sid"], "holder": task["holder"], "job": plan["job"],
                    "ssh": ep["node"], "port": ep["port"], "pool": plan["pool"], "mine": to_me}
        forget_fn(temp_srv)
        _until(lambda: ssh_fn(temp_srv, "true", timeout=60)[0] != 255, "连上", ssh_wait_s, ssh_poll)
        new_srv = _grab_register_new(cfg, task, plan, nj, ep, hosts, to_me, now_fn())
        FG.update_task(
            task_id,
            lambda x: (x.get("attempt") or {}).update(new_sid=new_srv["id"], new_registered=True),
            now=now_fn(),
        )
        svc_note = _grab_ready_new_service(
            cfg, new_srv, to_me,
            ssh_fn=ssh_fn, forget_fn=forget_fn, ssh_poll=ssh_poll, ssh_wait_s=ssh_wait_s,
            probe=probe, start_worker=start_worker, ovr=ovr,
        )
        FG.update_task(task_id, lambda x: (x.get("attempt") or {}).update(service_ready=True), now=now_fn())
    except Exception as exc:  # noqa: BLE001 — 新机就绪前失败一律保留旧机原样
        raise _GrabNeedsReconcile(f"新机未完全就绪（旧机已保留原样）：{exc}") from None

    r.step(f"新机 {new_srv['id']} 已登记并就绪：{svc_note}")
    return nj, new_srv, ep


def _grab_handle_failure(
    task_id: str, task: dict[str, Any] | None, old: dict | None, cli: P.Client | None, r: _Run,
    exc: Exception, *, submit_sent: bool, notify_fn: _Notify | None, now: float,
    attempt_id: str | None = None,
) -> None:
    """按抢卡异常类别统一落盘状态与告警（提交前退避/熔断、提交后硬熔断、停旧失败双机强告警；严守 attempt_id 防复活）。"""
    def _same_attempt(x: dict[str, Any]) -> bool:
        if not attempt_id:
            return True
        att = x.get("attempt") if isinstance(x.get("attempt"), dict) else None
        return bool(att and att.get("id") == attempt_id)

    auth = exc if isinstance(exc, P.AuthError) else exc.__context__
    if isinstance(auth, P.AuthError) and cli is not None:
        logout(f"自动抢卡时平台登录失效，已退出：{auth}", mark_expired=True, lost_why=str(auth), t=now, expect_cli=cli)
    att = (task or {}).get("attempt") or {}
    sid = (task or {}).get("sid")
    if sid and not submit_sent and not att.get("submit_sent") and not att.get("old_stop_sent"):
        _srv(sid, no_handoff=True)
        _clear_op_grace(sid)

    if isinstance(exc, (_GrabExpiredTask, FG.GrabExpiredError)):
        msg = _grab_expiry_notice(task_id, str(exc))
        r.done(msg)
        if task is not None:
            log_events([{"kind": "grab", "host": task.get("sid"), "who": task.get("holder"), "msg": msg}], now)
            _grab_notify(task, msg, s=old, notify_fn=notify_fn)
        return
    if isinstance(exc, _GrabAbortedTask):
        r.done(str(exc))
        return
    if isinstance(exc, _GrabSkipBusy):
        msg = str(exc)

        def _back_busy(x: dict[str, Any]) -> None:
            if x.get("status") != "running" or not _same_attempt(x):
                return
            x["status"] = "paused" if x.pop("pause_requested", False) else "waiting"
            x["last_note"] = msg
            x["source_retry_at"] = round(now + FG.SOURCE_COOL_S)
            FG.reset_unsubmitted_match(x)

        FG.update_task(task_id, _back_busy, now=now)
        r.done(msg)
        if task is not None and FG.mark_warned(task_id, "busy", now):
            _grab_notify(task, i18n.notice("grab_skip", severity="info", holder=task['holder'], reason=msg), s=old, notify_fn=notify_fn)
        return
    if isinstance(exc, _GrabPoolGone):
        msg = str(exc)

        def _back_gone(x: dict[str, Any]) -> None:
            refused = x.get("status") == "submitting" and (x.get("attempt") or {}).get("refused")
            if (x.get("status") != "running" and not refused) or not _same_attempt(x):
                return
            x["status"] = "paused" if x.pop("pause_requested", False) else "waiting"
            x.update(err_count=0, next_retry_at=None, last_err=None)
            x["last_note"] = msg
            x["last_reason"] = msg
            FG.reset_unsubmitted_match(x)

        FG.update_task(task_id, _back_gone, now=now)
        r.done(msg)
        return
    if isinstance(exc, _GrabPauseTask):
        msg = str(exc)

        def _mark_paused(x: dict[str, Any]) -> None:
            x.pop("pause_requested", None)
            if x.get("status") in ("waiting", "running") and _same_attempt(x):
                x["status"] = "paused"
                x["last_note"] = msg
                FG.reset_unsubmitted_match(x)

        FG.update_task(task_id, _mark_paused, now=now)
        r.done(msg)
        if task is not None:
            _grab_notify(task, i18n.notice("grab_pause", id=task_id, reason=msg), s=old, notify_fn=notify_fn)
        return
    if isinstance(exc, _GrabCleanupFailed):
        msg = str(exc)
        FG.update_task(task_id, lambda x: (
            x.update(status="cleanup_failed", last_err=msg, last_note=msg),
            (x.get("attempt") or {}).update(stage="cleanup_failed"),
        ), now=now)
        r.fail(exc, "新机已登记就绪，旧机尚未完成停止/清理，当前两台并存，请到抢卡抽屉人工善后")
        if task is not None:
            _grab_notify(task, i18n.notice("grab_cleanup", severity="urgent", id=task_id, reason=msg),
                         s=old, notify_fn=notify_fn)
        return
    if isinstance(exc, _GrabNeedsReconcile) or submit_sent:
        msg = str(exc) if isinstance(exc, _GrabNeedsReconcile) else i18n.notice("grab_submit_err", reason=exc)
        FG.update_task(task_id, lambda x: (
            x.update(status="needs_reconcile", last_err=msg, last_note=msg),
            (x.get("attempt") or {}).update(stage="needs_reconcile"),
        ), now=now)
        r.fail(exc, "提交结果未知或新机未就绪，已自动停用绝不重提，旧机已保留，请先只读核对")
        if task is not None:
            _grab_notify(task, i18n.notice("grab_check", severity="urgent", id=task_id, reason=msg),
                         s=old, notify_fn=notify_fn)
        return
    _, _, t_after = _grab_record_error_and_notify(
        task_id, str(exc), now=now, s=old, notify_fn=notify_fn, count_error=True,
        expected_statuses=("running", "waiting", "submitting"), expected_attempt_id=attempt_id,
    )
    r.fail(exc, t_after.get("last_note"))


def run_grab(
    cfg: dict, cli: P.Client | None, task_id: str, *,
    account: str | None = None, auto_mode: str | None = None, confirmed_stopped: bool = False,
    target_pool: str | None = None, target_spec: str | None = None, matched_tier: int | None = None,
    pool_rows: list[dict] | None = None, pool_specs: list[dict] | None = None,
    password: Callable[[str], str] = P.password, client_factory: Callable[[str], P.Client] | None = None,
    pace: float = 3, poll: float = 20, wait_s: float = 900, ssh_poll: float = 30, ssh_wait_s: float = 900,
    probe: _Probe = _probe, probe_mine: _Probe = _probe_mine, ssh_fn: F.SSH | None = None,
    forget_fn: Callable[[dict], None] | None = None, tcp: _TCP | None = None, hosts: _HostEdits | None = None,
    start_worker: Callable[[str], tuple[int, str]] | None = None, ovr: R.Override | None = None,
    stop_old_worker: Callable[[str], tuple[int, str]] | None = None,
    notify_fn: _Notify | None = None, t: float | None = None,
) -> None:
    """目标池自动抢卡后台执行入口（严格先开后停 Make-before-Break + 提交后硬熔断）。"""
    del auto_mode, tcp
    now_fn = (lambda: board_now()) if t is None else (lambda: float(t))
    ssh_fn, forget_fn = ssh_fn or F.ssh, forget_fn or F.forget
    hosts = hosts or _host_edits(now_fn)
    r = _Run(pace)
    task: dict[str, Any] | None = None
    old: dict | None = None
    attempt_id: str | None = None
    submit_sent = False

    def _set_sent(val: bool) -> None:
        nonlocal submit_sent
        submit_sent = val

    try:
        st_all = FG.load_state(strict=True)
        task = next((x for x in st_all["tasks"] if x.get("id") == task_id), None)
        if task is None:
            raise P.PlatformError(f"找不到抢卡任务 {task_id}")
        if task.get("status") not in ("running", "waiting"):
            raise _GrabAbortedTask(f"任务 {task_id} 当前状态为 {task.get('status')}，跳过执行")
        if task.get("status") == "waiting":
            task = FG.mark_running(
                task_id, now=now_fn(), target_pool=target_pool, target_spec=target_spec, matched_tier=matched_tier,
            )
        attempt_id = (task.get("attempt") or {}).get("id") if isinstance(task.get("attempt"), dict) else None
        if task.get("pause_requested"):
            raise _GrabPauseTask("收到暂停请求，已在提交前安全退出")

        eff_account = account or task.get("created_by")
        platform_conf(cfg)
        cli = login(r, cli, cfg, password=password, client_factory=client_factory, account=eff_account)

        if task["mode"] == "migrate":
            old = _grab_current_source(cfg, task, _GrabPauseTask)
            _grab_check_source_and_old_job(
                cfg, task, old, probe=probe, probe_mine=probe_mine, now=now_fn(), notify_fn=notify_fn,
                confirmed_stopped=confirmed_stopped,
            )
        plan = _grab_prepare_plan(cli, cfg, task, old, now=now_fn(), pool_rows=pool_rows, pool_specs=pool_specs)
        r.step(plan["note"])
        nj, new_srv, ep = _grab_submit_and_handoff(
            r, cli, cfg, task, old, plan,
            key=old["id"] if old else "new", account=eff_account, wait_s=wait_s, poll=poll,
            ssh_fn=ssh_fn, forget_fn=forget_fn, ssh_poll=ssh_poll, ssh_wait_s=ssh_wait_s,
            hosts=hosts, probe=probe, start_worker=start_worker, ovr=ovr,
            now_fn=now_fn, mark_sent=_set_sent,
        )

        if old is not None:
            _grab_recheck_and_retire_old(
                r, cli, cfg, task, old, str(nj["id"]), hosts=hosts, probe=probe, probe_mine=probe_mine,
                wait_s=wait_s, poll=poll, now_fn=now_fn, ovr=ovr, stop_old_worker=stop_old_worker,
            )
            synced_pids = _sync_mine_compute_host(cfg, old, new_srv["id"], by="自动抢卡", reason="跨池迁移", now=now_fn())
            if synced_pids:
                r.step(f"已同步更新项目可用算力：{'、'.join(synced_pids)}")

        done_t = now_fn()
        hit_tag = i18n.notice("grab_hit", tier=plan['tier'], pool=plan['pool']) if len(FG.task_targets(task)) > 1 else ""
        done_note = i18n.notice("grab_ready", hit=hit_tag, id=new_srv['id'], pool=plan['pool'], port=ep['port'])
        _, _up_child, up_note = FG.complete_task_and_maybe_upgrade(
            cfg, task_id, now=done_t, done_note=done_note, clear_err=True, new_srv=new_srv, allow_upgrade=True,
        )
        FG.clear_warned(task_id, "busy")
        full_note = i18n.notice("grab_more", note=done_note, upgrade=up_note) if up_note else done_note
        _mark_op_done_host(new_srv["id"], done_t)
        r.done(full_note)
        log_events([{"kind": "grab_done", "host": new_srv["id"], "who": task.get("holder"),
                     "msg": f"自动抢卡任务 {task_id} 完成：{full_note}"}], done_t)
        _grab_notify(task, i18n.notice("grab_done", severity="info", holder=task['holder'], note=full_note, port=ep['port'], node=ep['node']),
                     s=new_srv, notify_fn=notify_fn)
    except Exception as exc:  # noqa: BLE001
        _grab_handle_failure(
            task_id, task, old, cli, r, exc,
            submit_sent=submit_sent, notify_fn=notify_fn, now=now_fn(),
            attempt_id=attempt_id,
        )
    finally:
        _trigger_wake()


def _revoke_grab_reconcile_reset(task_id: str, *, now: float | None = None) -> None:
    """发起新一轮抢卡核对（无论经 start_grab_reconcile HTTP 入口还是直接调用 run_grab_reconcile）前，
    即时撤销上一轮 reconcile_no_new_job=True，防止配置检查、登录、翻页或角色异常残留过期重置许可（#1150）。"""
    tid = str(task_id or "").strip()
    if not tid:
        return
    st_all = FG.load_state(strict=True)
    task = next((x for x in st_all["tasks"] if str(x.get("id") or "").strip() == tid), None)
    if task is None:
        return
    canon_id = str(task["id"])
    if (task.get("attempt") or {}).get("reconcile_no_new_job"):
        FG.update_task(
            canon_id,
            lambda x: (x.setdefault("attempt", {})).update(reconcile_no_new_job=False, reconcile_new_state="unknown"),
            now=board_now() if now is None else float(now),
        )


def run_grab_reconcile(
    cfg: dict, cli: P.Client | None, task_id: str, *, account: str | None = None,
    password: Callable[[str], str] = P.password, client_factory: Callable[[str], P.Client] | None = None,
    pace: float = 1.0, t: float | None = None,
) -> None:
    """对 needs_reconcile / cleanup_failed 任务执行一次只读核对（绝不自动重提）。"""
    now_fn = (lambda: board_now()) if t is None else (lambda: float(t))
    r = _Run(pace)
    try:
        st_all = FG.load_state(strict=True)
        task = next((x for x in st_all["tasks"] if x.get("id") == task_id), None)
        if task is None:
            raise P.PlatformError(f"找不到抢卡任务 {task_id}")
        if task.get("status") not in ("needs_reconcile", "cleanup_failed"):
            raise P.PlatformError(f"任务 {task_id} 状态为 {task.get('status')}，无需核对")
        att = dict(task.get("attempt") or {})
        _revoke_grab_reconcile_reset(task_id, now=now_fn())
        platform_conf(cfg)
        cli = login(r, cli, cfg, password=password, client_factory=client_factory, account=account)
        notes: list[str] = []
        new_jid = P.job_id({"id": att.get("new_job_id")})
        orig_jid = P.job_id({"id": att.get("orig_new_job_id")}) or new_jid
        if orig_jid and not att.get("orig_new_job_id"):
            att["orig_new_job_id"] = orig_jid
        want_port = str(att.get("port")) if att.get("port") not in (None, "") else None
        need_port = bool(want_port and hasattr(cli, "roles"))
        new_state = "unknown"
        no_new_job = False
        if new_jid:
            r.human()
            try:
                roles = cli.roles(new_jid)
            except P.AuthError:
                raise
            except (P.PlatformError, OSError):
                roles = []
            r_list = roles if isinstance(roles, list) else []
            r_ports = P.roles_ssh_ports(r_list) if r_list else set()
            port_mismatch = bool(want_port and r_ports and not P.roles_port_ok(r_list, want_port))
            port_ok = (not need_port) or (want_port is not None and bool(r_list) and P.roles_port_ok(r_list, want_port))
            if port_mismatch:
                notes.append(f"已保存新作业 {new_jid} 端口与 22→{want_port} 不符，转列表核对")
            elif need_port and not port_ok:
                if r_list:
                    notes.append(f"已保存新作业 {new_jid} 缺少 22→{want_port} 端口证据，转列表核对")
            else:
                new_state, _ = _roles_state(r_list)
                if new_state != "unknown" or not att.get("job_name"):
                    notes.append(f"新作业 {new_jid}：{new_state}")
        if new_state == "unknown" and att.get("job_name"):
            r.human()
            reconcile_pool = str(FG.task_active_target(task)["pool"])
            inv = P.job_inventory(cli, task_name=str(att["job_name"]), pool_name=reconcile_pool,
                                  max_pages=2, human=r.human, pool_fallback=True)
            unique_name = _is_unique_attempt_job(att.get("job_name"), att.get("id"))
            saved_offset = att.get("clock_offset_s")
            live_offset = P.clock_offset(cli)
            if live_offset is not None:
                att["clock_offset_s"] = live_offset
            before_set = set(att.get("before_ids") or [])
            before_max = _opt_ts(att.get("before_max_created"))
            sub_at = _opt_ts(att.get("submit_at"))
            allow_unique_skew = bool(unique_name and want_port is not None)
            raw_cands = [x for x in inv.exact(task_name=str(att["job_name"]), pool_name=reconcile_pool)
                         if P.job_id(x) not in before_set]
            verified: list[tuple[dict, list[dict] | None, bool]] = []
            unverified_n = 0
            for x in raw_cands:
                cid = P.job_id(x)
                if cid is None:
                    # 缺 ID 行不得认领，也不得覆盖已保存的原始返回 ID
                    unverified_n += 1
                    continue
                cts = parse_time(x.get("createTime"))
                if cts is None:
                    # 缺失 createTime 无法排除历史同名作业，统一记未核实
                    unverified_n += 1
                    continue
                ok_time, skew_bypass = _submit_time_check(
                    x, cli=cli, submit_t=sub_at, strict=True, max_before_ts=before_max,
                    fallback_offset_s=saved_offset, unique_name=allow_unique_skew,
                )
                if not ok_time:
                    if unique_name and not allow_unique_skew and (before_max is None or cts >= before_max - 60):
                        # 本轮唯一名但缺少端口核验依据且早于时间窗，可能有时钟偏差，不能据此开放重提。
                        unverified_n += 1
                    continue
                c_roles: list[dict] | None = None
                if need_port and want_port is not None:
                    r.human()
                    try:
                        rr = cli.roles(cid)
                        c_roles = rr if isinstance(rr, list) else None
                    except P.AuthError:
                        raise
                    except (P.PlatformError, OSError):
                        unverified_n += 1
                        continue
                    if not c_roles:
                        unverified_n += 1
                        continue
                    c_ports = P.roles_ssh_ports(c_roles)
                    if c_ports and not unique_name and not P.roles_port_ok(c_roles, want_port):
                        continue
                    if not P.roles_port_ok(c_roles, want_port):
                        unverified_n += 1
                        continue
                verified.append((x, c_roles, skew_bypass))
            if len(verified) == 1 and unverified_n == 0:
                row0, roles0, skew0 = verified[0]
                found_id = P.job_id(row0)
                assert found_id is not None
                att["new_job_id"] = found_id
                r_st, _ = _roles_state(roles0) if roles0 else ("unknown", False)
                if r_st != "unknown":
                    new_state = r_st
                elif _job_active(row0):
                    new_state = "active"
                elif _row_confirmed_stopped(row0):
                    new_state = "terminal"
                else:
                    new_state = "unknown"
                skew_note = "（检测到平台时钟偏差，已凭唯一尝试名与端口核验认领）" if skew0 else ""
                notes.append(f"定位到新作业 {found_id}：{new_state}{skew_note}")
            elif not verified and unverified_n == 0 and inv.history_complete:
                if orig_jid:
                    # 平台曾返回候选 ID，角色与列表暂未查到时不标 absent/no_new_job，禁止开放 reset_waiting 造成重提
                    notes.append(f"已保存返回作业 ID {orig_jid} 但暂未查到状态，保持待核对")
                else:
                    no_new_job = True
                    new_state = "absent"
                    notes.append("平台完整核对未发现新作业，可选择重置守候或关闭")
            else:
                notes.append(f"找到 {len(verified)} 条已核实 / {unverified_n} 条未核实候选（完整={inv.history_complete}），需人工核对")
        # 本轮已定位新作业或非 absent 时，在查旧作业前即先持久化已确认的新作业证据，防旧作业 AuthError 丢弃证据（#1150）
        if not no_new_job and (att.get("new_job_id") or new_state != "unknown"):
            FG.update_task(
                task_id,
                lambda x: (x.setdefault("attempt", {})).update(att, reconcile_no_new_job=False, reconcile_new_state=new_state),
                now=now_fn(),
            )
        old_state = None
        if task.get("mode") == "migrate" and task.get("source_job_id"):
            att["old_stopped"] = False
            try:
                old = _grab_current_source(cfg, task, _GrabCleanupFailed)
                stopped = _grab_retire_job(r, cli, task, old) is None
                old_state = "terminal" if stopped else "active"
                att["old_stopped"] = stopped
                notes.append(f"旧作业 {task['source_job_id']}：{old_state}")
            except P.AuthError:
                raise
            except (_GrabCleanupFailed, P.PlatformError, OSError) as oexc:
                old_state = "unknown"
                notes.append(f"旧作业 {task['source_job_id']} 查询失败（{oexc}），已保留新作业核对结果")

        summary_txt = "；".join(notes) or "已核对"

        def _save_rec(x: dict[str, Any]) -> None:
            a = x.setdefault("attempt", {})
            a.update(att, reconcile_at=round(now_fn()), reconcile_new_state=new_state,
                     reconcile_old_state=old_state, reconcile_no_new_job=no_new_job)
            x["last_note"] = f"只读核对：{summary_txt}"

        FG.update_task(task_id, _save_rec, now=now_fn())
        r.done(summary_txt)
        log_events([{"kind": "grab", "host": task.get("sid"), "who": account,
                     "msg": f"只读核对抢卡任务 {task_id}：{summary_txt}"}], now_fn())
    except Exception as exc:  # noqa: BLE001
        r.fail(exc)


def run_grab_resolve(
    cfg: dict, cli: P.Client | None, task_id: str, action: str, *, account: str | None = None,
    password: Callable[[str], str] = P.password, client_factory: Callable[[str], P.Client] | None = None,
    pace: float = 1.0, poll: float = 10, wait_s: float = 600,
    probe: _Probe = _probe, probe_mine: _Probe = _probe_mine, ssh_fn: F.SSH | None = None,
    hosts: _HostEdits | None = None, t: float | None = None,
) -> None:
    """对 cleanup_failed / needs_reconcile 任务执行显式人工善后（retry_stop_old / retire_old / mark_cleaned / reset_waiting）。"""
    now_fn = (lambda: board_now()) if t is None else (lambda: float(t))
    hosts = hosts or _host_edits(now_fn)
    r = _Run(pace)
    try:
        st_all = FG.load_state(strict=True)
        task = next((x for x in st_all["tasks"] if x.get("id") == task_id), None)
        if task is None:
            raise P.PlatformError(f"找不到抢卡任务 {task_id}")
        status = task.get("status")
        if status not in ("cleanup_failed", "needs_reconcile"):
            raise P.PlatformError(f"任务 {task_id} 当前状态为 {status}，不支持善后")
        att = dict(task.get("attempt") or {})
        act = str(action or "").strip()

        if act in ("mark_cleaned", "close_verified"):
            r.mark("run")
            r.step("无需连接平台")
            FG.update_task(
                task_id,
                lambda x: x.update(
                    status="done" if status == "cleanup_failed" else "cancelled",
                    done_at=round(now_fn()),
                    last_note=f"已由 {account or '管理员'} 确认手工善后并关闭",
                ),
                now=now_fn(),
            )
            r.done("已确认手工善后并关闭")
            log_events([{"kind": "grab", "host": task.get("sid"), "who": account,
                         "msg": f"人工确认关闭抢卡任务 {task_id}（{act}）"}], now_fn())
            return

        if act == "reset_waiting":
            r.mark("run")
            r.step("校验无残留新作业")
            if status != "needs_reconcile" or not att.get("reconcile_no_new_job"):
                raise P.PlatformError("必须先执行只读核对并确认平台无新作业创建，才允许重置回守候")
            def _do_reset(x: dict[str, Any]) -> None:
                x.update(status="waiting", err_count=0, last_err=None, last_reason=None, attempt=None,
                         last_note=f"已由 {account or '管理员'} 核对确认无新作业，重置回守候")
                FG.reset_unsubmitted_match(x)

            FG.update_task(task_id, _do_reset, now=now_fn())
            r.done("已重置回守候")
            log_events([{"kind": "grab", "host": task.get("sid"), "who": account,
                         "msg": f"核对确认无新作业后重置抢卡任务 {task_id} 回守候"}], now_fn())
            return

        if act not in ("retire_old", "retry_stop_old"):
            raise P.PlatformError(f"不支持的善后动作：{act}")
        if act == "retry_stop_old" and status != "cleanup_failed":
            raise P.PlatformError("仅 cleanup_failed 状态支持重试停止旧机")
        platform_conf(cfg)
        cli = login(r, cli, cfg, password=password, client_factory=client_factory, account=account)
        old = _grab_current_source(cfg, task, P.PlatformError)
        if act == "retire_old":
            r.mark("run")
            r.step("清理旧机登记")
            if not att.get("old_stopped"):
                raise P.PlatformError("旧作业尚未确认停止，请先执行「复核后重试停止旧机」或只读核对")
            if _grab_retire_job(r, cli, task, old) is not None:
                raise P.PlatformError("旧作业仍在运行，已保留登记")
            LS.need("清理旧机登记")
            _mark_off(hosts, _grab_current_source(cfg, task, P.PlatformError), {"id": task["source_job_id"]}, now_fn(), drop=True)
            synced_pids = _sync_mine_compute_host(cfg, old, att.get("new_sid"), by="自动抢卡", reason="跨池迁移善后", now=now_fn())
            if synced_pids:
                r.step(f"已同步更新项目可用算力：{'、'.join(synced_pids)}")
            _, _, up_note = FG.complete_task_and_maybe_upgrade(
                cfg, task_id, now=now_fn(), done_note="已完成旧机登记清理并闭环",
                attempt_patch={"old_retired": True}, allow_upgrade=(status == "cleanup_failed"),
            )
            r.done(f"旧机登记已清理；{up_note}" if up_note else "旧机登记已清理")
            log_events([{"kind": "grab", "host": task.get("sid"), "who": account,
                         "msg": f"人工善后清理旧机登记，抢卡任务 {task_id} 闭环" + (f"（{up_note}）" if up_note else "")}], now_fn())
            return

        try:
            _grab_recheck_and_retire_old(
                r, cli, cfg, task, old, str(att.get("new_job_id") or ""), hosts=hosts,
                probe=probe, probe_mine=probe_mine, wait_s=wait_s, poll=poll, now_fn=now_fn,
                retry_ssh=ssh_fn or F.ssh,
            )
        except _GrabCleanupFailed as exc:
            err_msg = str(exc)
            FG.update_task(task_id, lambda x: x.update(last_err=err_msg, last_note=err_msg), now=now_fn())
            raise
        synced_pids = _sync_mine_compute_host(cfg, old, att.get("new_sid"), by="自动抢卡", reason="跨池迁移善后", now=now_fn())
        if synced_pids:
            r.step(f"已同步更新项目可用算力：{'、'.join(synced_pids)}")
        _, _, up_note = FG.complete_task_and_maybe_upgrade(
            cfg, task_id, now=now_fn(), done_note="人工善后已停止旧机并清理登记",
            attempt_patch={"old_stopped": True, "old_retired": True}, clear_err=True, allow_upgrade=True,
        )
        r.done(f"已停止旧机并清理旧登记；{up_note}" if up_note else "已停止旧机并清理旧登记")
        log_events([{"kind": "grab_done", "host": task.get("sid"), "who": account,
                     "msg": f"人工善后重试停旧成功，抢卡任务 {task_id} 完成" + (f"（{up_note}）" if up_note else "")}], now_fn())
    except Exception as exc:  # noqa: BLE001
        r.fail(exc)


def start_grab_reconcile(cfg: dict, task_id: str, *, rev: object = None, account: str | None = None) -> dict[str, Any]:
    """HTTP 接口入口：校验任务版本并经 op.json 串行锁启动只读核对。"""
    LS.need("核对自动抢卡任务")
    st = FG.load_state(strict=True)
    task = FG._find_task(st, task_id, rev)
    if task.get("status") not in ("needs_reconcile", "cleanup_failed"):
        raise FG.GrabError(f"任务 {task_id} 当前状态为 {task.get('status')}，无需核对", code=409)
    canon_id = str(task["id"])
    _revoke_grab_reconcile_reset(canon_id)
    ids = [task["sid"]] if task.get("sid") else []
    start("grab_reconcile", cfg, ids=ids, account=account, task_id=canon_id)
    return FG.view(cfg)


def start_grab_resolve(cfg: dict, task_id: str, action: str, *, rev: object = None, account: str | None = None) -> dict[str, Any]:
    """HTTP 接口入口：校验任务版本与动作；纯本地善后直接原子完成，需连平台的停旧与清理登记 经 op.json 串行锁启动。"""
    LS.need("善后自动抢卡任务")
    st = FG.load_state(strict=True)
    task = FG._find_task(st, task_id, rev)
    if task.get("status") not in ("cleanup_failed", "needs_reconcile"):
        raise FG.GrabError(f"任务 {task_id} 当前状态为 {task.get('status')}，不支持善后", code=409)
    act = str(action or "").strip()
    if act not in ("retry_stop_old", "retire_old", "mark_cleaned", "close_verified", "reset_waiting"):
        raise FG.GrabError(f"不支持的善后动作：{act}", code=400)
    if act in ("mark_cleaned", "close_verified", "reset_waiting"):
        if op().get("active"):
            raise P.PlatformError("正在操作平台，等它做完")
        now = board_now()
        att = dict(task.get("attempt") or {})
        if act in ("mark_cleaned", "close_verified"):
            FG.update_task(
                task_id,
                lambda x: x.update(
                    status="done" if x.get("status") == "cleanup_failed" else "cancelled",
                    done_at=round(now),
                    last_note=f"已由 {account or '管理员'} 确认手工善后并关闭",
                ),
                now=now,
            )
            log_events([{"kind": "grab", "host": task.get("sid"), "who": account,
                         "msg": f"人工确认关闭抢卡任务 {task_id}（{act}）"}], now)
            return FG.view(cfg, t=now)
        if act == "reset_waiting":
            if task.get("status") != "needs_reconcile" or not att.get("reconcile_no_new_job"):
                raise FG.GrabError("必须先执行只读核对并确认平台无新作业创建，才允许重置回守候", code=409)
            def _do_reset_local(x: dict[str, Any]) -> None:
                x.update(status="waiting", err_count=0, last_err=None, last_reason=None, attempt=None,
                         last_note=f"已由 {account or '管理员'} 核对确认无新作业，重置回守候")
                FG.reset_unsubmitted_match(x)

            FG.update_task(task_id, _do_reset_local, now=now)
            log_events([{"kind": "grab", "host": task.get("sid"), "who": account,
                         "msg": f"核对确认无新作业后重置抢卡任务 {task_id} 回守候"}], now)
            return FG.view(cfg, t=now)
    if act == "retire_old":
        if not (task.get("attempt") or {}).get("old_stopped"):
            raise FG.GrabError("旧作业尚未确认停止，请先执行「复核后重试停止旧机」或只读核对", code=409)
        _grab_current_source(cfg, task, FG.GrabError)
    ids = [task["sid"]] if task.get("sid") else []
    start("grab_resolve", cfg, ids=ids, account=account, task_id=task_id, action=act)
    return FG.view(cfg)


def _pool_capacity(rows: list[dict], pool_name: str, pool_id: str | int | None, need_gpus: int) -> dict[str, list]:
    """仅记录粗筛足卡的规格及余量、排队与调度状态；空字典表示未看到可用余量。"""
    specs = FB.specs_from_pools(rows, pool_id)
    if not specs:
        specs = [r for r in rows if isinstance(r, dict) and r.get("poolName") == pool_name]
    available = {}
    for sp in specs:
        av = FB._opt_int(sp.get("quantityAvailable"))
        amt = FB._opt_int(sp.get("specificationAmount"))
        if av is not None and av >= need_gpus and (amt is None or amt <= 0 or amt >= need_gpus):
            available[str(sp.get("specificationId"))] = [av, sp.get("queueNum"), sp.get("isSchedule")]
    return available


def _grab_short_spec_reason(note: str | None) -> str:
    txt = str(note or "")
    if "排队" in txt:
        return "排队中"
    if "不可调度" in txt:
        return "不可调度"
    if "超过规格上限" in txt:
        return "无足卡规格"
    return "无兼容规格"


def _grab_probe_one(cfg: dict, cli: P.Client, rows: list[dict], task: dict, state: dict, now: float,
                    boots: dict, usage: dict, cache: dict) -> tuple[tuple[str, str, int, list[dict]] | None, list[str], str | None, bool, bool]:
    """异常停机时人工抢卡和备选池沿用同一逐档预算，同批按池复用精查。"""
    reserved = FG.reserved_gpus_by_class(cfg, state=state, active_job_ids=usage["active_job_ids"])
    cool = dict(state.get("pool_cool") or {})
    timestamps = cache.setdefault("pool_probed_at", dict(state.get("pool_probed_at") or {}))
    shared: _BatchSpecs = cache.setdefault("specs", _BatchSpecs())
    allowed = _grab_select_probe_pools(
        cfg, rows, [task], state, now=now, boots=boots, pool_cool=cool,
        q_usage=usage, res_pair=reserved, pool_probed_at=timestamps,
        max_specs_probes=FG.MAX_SPECS_PROBES_PER_TICK, specs_cache=shared,
    )
    inspected = cache.setdefault("inspected_pools", [])
    before = len(inspected)
    result = _grab_probe_task_tiers(
        cfg, cli, rows, task, state, now=now, next_at=None, boots=boots,
        pool_cool=cool, q_usage=usage, res_pair=reserved,
        specs_cache=shared, specs_err_pools=cache.setdefault("errors", {}),
        inspected_pools=inspected, extra_specs=cache.setdefault("extra_specs", {}),
        extra_ids=cache.setdefault("extra_ids", {}), allowed_pools=allowed, pool_probed_at=timestamps,
    )
    if len(inspected) > before and LS.primary():
        FG.edit_state(lambda d: d["pool_probed_at"].update({k: timestamps[k] for k in inspected[before:] if k in timestamps}))
    return result


def _grab_owner_guard(now: float, notify_fn: _Notify | None = None) -> list[str]:
    """两处认领入口共用切主暂停与告警。"""
    try:
        switched, affected = FG.check_lease_owner(LS.ident(), now)
    except FG.GrabCorruptError as exc:
        log(str(exc))
        msg = i18n.notice("grab_corrupt", severity="urgent")
        _grab_notify({}, msg, notify_fn=notify_fn)
        return [msg]
    if switched:
        msg = i18n.notice("grab_switch", count=len(affected))
        log_events([{"kind": "grab", "msg": msg}], now)
        _grab_notify({}, msg, notify_fn=notify_fn)
        return [msg]

    return []


def _grab_all_tiers_held(task: dict, priority: set[str]) -> bool:
    return bool(priority) and all(t["pool"] in priority for t in FG.task_targets(task))


def _try_grab_before_recover(
    cfg: dict, s: dict, task: dict[str, Any], cli: P.Client, now: float, *,
    start_fn: _Start | None = None, human: Callable[[], None] = lambda: None,
) -> bool:
    """源机挂有 waiting 抢卡任务且突然停机时，复用统一逐档探测给目标池 1 次抢卡机会；全无卡/过期则立即返回 False 交还 auto_recover 原池保卡。"""
    if not LS.primary() or _grab_owner_guard(now):
        return True  # 本轮也不要再转交原池提交。
    if FG.is_expired(task, now) or now < FG.retry_at(task) or not FG.task_targets(task):
        return False
    st_all = FG.load_state(strict=False)
    cache: dict = {}
    running_att_id: str | None = None
    try:
        with _platform_slot() as claimed:
            if not claimed or op().get("active") or not LS.primary():
                return True
            boots = boot()
            priority = recover_priority_pools(cfg, now=now, grab=st_all, boots=boots)
            if _grab_all_tiers_held(task, priority):
                return False
            st_all["_recover_pools"] = priority
            human()
            cfg = _refresh_recovery_origins(cfg, cli, [task], now, human)
            q_usage = FG.grab_quota_usage(cfg)
            raw_rows = cli.pools()
            rows = raw_rows if isinstance(raw_rows, list) else []
            matched, _, _, _, auth_lost = _grab_probe_one(cfg, cli, rows, task, st_all, now, boots, q_usage, cache)
            if LS.primary() and (rows or cache.get("extra_specs")):
                FB.merge_pool_rows(rows, now, extra_specs=cache["extra_specs"], extra_ids=cache["extra_ids"])
        if auth_lost or matched is None:
            return False
        tpool, spec_id, tier, specs = matched
        if not LS.primary():
            return True
        try:
            running_task = FG.mark_running(
                task["id"], now=now, target_pool=tpool, target_spec=spec_id,
                matched_tier=tier, expected_rev=task.get("rev"),
            )
            running_att_id = (running_task.get("attempt") or {}).get("id")
        except FG.GrabError:
            return False
        (start_fn or start)(
            "grab", cfg, ids=[s["id"]], account=task.get("created_by"), task_id=task["id"], auto_mode="grab",
            target_pool=tpool, target_spec=spec_id, matched_tier=tier, pool_rows=rows, pool_specs=specs, confirmed_stopped=True,
        )
        return True
    except Exception as exc:  # noqa: BLE001 — 目标池尝鲜失败立刻交还 auto_recover 保卡
        if isinstance(exc, P.AuthError):
            logout("抢卡巡检时平台登录失效，已退出", mark_expired=True, lost_why=str(exc), t=now, expect_cli=cli)
        log(f"源机 {s['id']} 停机时优先抢目标池 {FG.format_targets_route(task)} 未命中，转交原池自动拉起：{exc}")
        if running_att_id:
            try:
                def _revert(x: dict[str, Any]) -> None:
                    att = x.get("attempt") if isinstance(x.get("attempt"), dict) else None
                    if x.get("status") == "running" and att and att.get("id") == running_att_id:
                        x["status"] = "waiting"
                        FG.reset_unsubmitted_match(x)

                FG.update_task(task["id"], _revert, now=now)
            except Exception:  # noqa: BLE001
                pass
        return False


def _grab_tier_local_check(
    cfg: dict, rows: list[dict], task: dict[str, Any], st: dict[str, Any],
    tier: int, item: dict[str, str], *, now: float, boots: dict,
    pool_cool: dict[str, Any], q_usage: Mapping[str, Any], res_pair: tuple[int, int],
) -> tuple[str | int | None, str | None, bool]:
    """单档纯本地（零网络）前置校验（候选池预算分配与逐档探测共用唯一实现）：
    通过返回 (pid, None, False)；未通过返回 (None, reason, effective_probed)。"""
    need_gpus = int(task.get("gpus") or 1)
    sid = task.get("sid")
    src_clone = (boots.get(sid) or {}).get("clone") if (task.get("mode") == "migrate" and sid) else None
    tpool = item["pool"]
    tspec = item["spec"] or None
    prefix = f"第{tier}档 {tpool}"
    if tpool in st.get("_recover_pools", ()):
        return None, i18n.t("admin.grab_recover_priority"), False
    if task.get("_origin_busy") and tpool == task["recovery"]["original_pool"]:
        return None, i18n.notice("recover_active"), True
    if FG.has_pending_cleanup(cfg, tpool, state=st) is not None:
        return None, f"{prefix} 同类池待善后", False
    pid = FB.pool_id_of(tpool, pool_rows=rows)
    if pid in (None, ""):
        return None, f"{prefix} 缺池ID", False
    if not _pool_capacity(rows, tpool, pid, need_gpus):
        return None, f"{prefix} 满卡", True
    cool_until = pool_cool.get(tpool)
    if isinstance(cool_until, (int, float)) and now < cool_until:
        if (st.get("pool_capacity") or {}).get(tpool) == _pool_capacity(rows, tpool, pid, 1):
            return None, f"{prefix} 冷却中", False
        pool_cool.pop(tpool)
    q_chk = FG.quota_preview_for_pool(
        cfg, tpool, mode=str(task.get("mode") or "open"), sid=sid,
        source_pool=task.get("source_pool"), gpus=need_gpus, state=st,
        q=q_usage, reserved_pair=res_pair,
    )
    if not q_chk["ok"]:
        return None, f"{prefix} 配额满", True
    _, _, tpl_err = FB.resolve_target_base(
        cfg, target_pool=tpool, target_pool_id=pid,
        source_clone=src_clone if isinstance(src_clone, dict) else None, source_job_id=task.get("source_job_id"),
        holder=str(task.get("holder") or ""), target_spec=tspec, pool_rows=rows,
    )
    if tpl_err:
        return None, f"{prefix} 无模板", True
    return pid, None, False


def _grab_select_probe_pools(
    cfg: dict, rows: list[dict], tasks: list[dict[str, Any]], st: dict[str, Any],
    *, now: float, boots: dict, pool_cool: dict[str, Any],
    q_usage: Mapping[str, Any], res_pair: tuple[int, int],
    pool_probed_at: dict[str, Any], max_specs_probes: int, specs_cache: _BatchSpecs,
) -> set[str]:
    """按池最近精查时间戳（LRU）分配本轮最多 max_specs_probes 个 specs() 精查池配额：
    未查过或最久未查的候选池优先，同时间戳按任务优先级与档位顺序打破平局，
    彻底避免 4–5 档任务后续档位与多任务池永久饥饿，且保持选档仍严格按高档优先。"""
    cand_pools: list[str] = []
    seen: set[str] = set()
    for task in tasks:
        for tier, item in enumerate(FG.task_targets(task), 1):
            tpool = item["pool"]
            if tpool in seen:
                continue
            pid, _, _ = _grab_tier_local_check(
                cfg, rows, task, st, tier, item, now=now, boots=boots,
                pool_cool=pool_cool, q_usage=q_usage, res_pair=res_pair,
            )
            if pid is not None and specs_cache.direct(
                tpool, pid, rows, now, int(task.get("gpus") or 1), item["spec"] or None,
            ) is None:
                seen.add(tpool)
                cand_pools.append(tpool)
    if max_specs_probes <= 0 or len(cand_pools) <= max_specs_probes:
        return set(cand_pools)
    ranked = sorted(
        enumerate(cand_pools),
        key=lambda pair: (float(pool_probed_at.get(pair[1]) or 0), pair[0]),
    )
    return {p for _, p in ranked[:max_specs_probes]}


def _grab_fetch_pool_specs(
    cli: P.Client, tpool: str, pid: str | int | None, rows: list[dict], *,
    now: float, next_at: int | None,
    specs_cache: _BatchSpecs, specs_err_pools: dict[str, str],
    inspected_pools: list[str], extra_specs: dict[str, list[dict]], extra_ids: dict[str, object],
    pool_probed_at: dict[str, Any] | None,
    expected_settings_rev: int | None = None,
) -> tuple[list[dict] | None, str | None, bool]:
    """单池规格精查唯一实现（带同轮缓存、错误记录、LRU 时间戳更新与 AuthError 退出）。
    返回 (specs | None, err_msg | None, auth_lost)。"""
    if tpool in specs_err_pools:
        return None, specs_err_pools[tpool], False
    if tpool in specs_cache.probed:
        return specs_cache.rows[tpool], None, False
    inspected_pools.append(tpool)
    try:
        specs = specs_cache.fetch(cli, tpool, pid, rows)
    except P.AuthError as exc:
        err = str(exc)
        logout(f"抢卡规格核查时平台登录失效，已退出：{err}", mark_expired=True, lost_why=err, t=now, expect_cli=cli)
        if next_at is not None:
            def _save_auth_err(d: dict[str, Any]) -> None:
                FG.apply_poll_next_check(d, now, next_at=next_at, expected_settings_rev=expected_settings_rev)
                d["last_check"] = {"t": round(now), "result": "auth_failed", "error": err}
            FG.edit_state(_save_auth_err)
        return None, None, True
    except (P.PlatformError, OSError) as exc:
        if pool_probed_at is not None:
            pool_probed_at[tpool] = round(now, 3)
        err = f"查询目标池 {tpool} 规格失败：{exc}"
        specs_err_pools[tpool] = err
        return None, err, False
    if pool_probed_at is not None:
        pool_probed_at[tpool] = round(now, 3)
    if specs_cache.sources[tpool] == "live" or specs == []:
        extra_specs[tpool] = specs
        extra_ids[tpool] = pid
    return specs, None, False


def _grab_recheck_skipped_tiers(
    cli: P.Client, rows: list[dict], need_gpus: int,
    skipped_tiers: list[tuple[int, str, str | None, str | int | None]], *,
    now: float, next_at: int | None,
    specs_cache: _BatchSpecs, specs_err_pools: dict[str, str],
    inspected_pools: list[str], extra_specs: dict[str, list[dict]], extra_ids: dict[str, object],
    pool_probed_at: dict[str, Any] | None,
    expected_settings_rev: int | None = None,
) -> tuple[tuple[str, str, int, list[dict]] | None, str | None, dict[int, str], bool, bool]:
    """拟命中低档或低优任务前，按原顺序补查前面仅因预算跳过的更优档位（绝不跳过可用高档/高优任务）。
    返回 (better_match | None, spec_err | None, recheck_reasons_by_tier, recheck_probed, auth_lost)。"""
    extra_err: str | None = None
    recheck_reasons: dict[int, str] = {}
    recheck_probed = False
    for tier, tpool, tspec, pid in skipped_tiers:
        prefix = f"第{tier}档 {tpool}"
        specs, err, auth_lost = _grab_fetch_pool_specs(
            cli, tpool, pid, rows, now=now, next_at=next_at,
            specs_cache=specs_cache, specs_err_pools=specs_err_pools,
            inspected_pools=inspected_pools, extra_specs=extra_specs, extra_ids=extra_ids,
            pool_probed_at=pool_probed_at,
            expected_settings_rev=expected_settings_rev,
        )
        if auth_lost:
            return None, None, recheck_reasons, False, True
        if err is not None or specs is None:
            extra_err = extra_err or err
            recheck_reasons[tier] = f"{prefix} 规格查询失败"
            continue
        recheck_probed = True
        picked, sp_note = FB.pick_target_spec(specs, need_gpus, prefer_spec=tspec, require_zero_queue=True)
        if picked is not None:
            return (tpool, str(picked["specificationId"]), tier, specs), None, recheck_reasons, True, False
        recheck_reasons[tier] = f"{prefix} {_grab_short_spec_reason(sp_note)}"
    return None, extra_err, recheck_reasons, recheck_probed, False


def _grab_probe_task_tiers(
    cfg: dict, cli: P.Client, rows: list[dict], task: dict[str, Any], st: dict[str, Any],
    *, now: float, next_at: int | None, boots: dict, pool_cool: dict[str, Any],
    q_usage: Mapping[str, Any], res_pair: tuple[int, int],
    specs_cache: _BatchSpecs, specs_err_pools: dict[str, str],
    inspected_pools: list[str], extra_specs: dict[str, list[dict]], extra_ids: dict[str, object],
    max_specs_probes: int = FG.MAX_SPECS_PROBES_PER_TICK,
    allowed_pools: set[str] | None = None, pool_probed_at: dict[str, Any] | None = None,
    skipped_out: list[tuple[int, str, str | None, str | int | None]] | None = None,
    tier_reasons_out: dict[int, str] | None = None,
) -> tuple[tuple[str, str, int, list[dict]] | None, list[str], str | None, bool, bool]:
    """按 targets 顺序逐档探测单个抢卡任务（复用同轮 specs_cache，平时严守单轮 LRU 池预算，拟命中低档前先复核被预算跳过的更优档位）。
    返回 (matched=(pool, spec_id, tier, specs) | None, tier_reasons, spec_err_msg | None, effective_probed, auth_lost)。"""
    need_gpus = int(task.get("gpus") or 1)
    tier_reasons: dict[int, str] = {}
    spec_err: str | None = None
    effective_probed = False
    budget_skipped: list[tuple[int, str, str | None, str | int | None]] = []

    expected_settings_rev = int(st.get("settings_rev") or 0)
    for tier, item in enumerate(FG.task_targets(task), 1):
        tpool = item["pool"]
        tspec = item["spec"] or None
        prefix = f"第{tier}档 {tpool}"
        pid, local_reason, local_probed = _grab_tier_local_check(
            cfg, rows, task, st, tier, item, now=now, boots=boots,
            pool_cool=pool_cool, q_usage=q_usage, res_pair=res_pair,
        )
        if pid is None:
            if local_probed:
                effective_probed = True
            if local_reason:
                tier_reasons[tier] = local_reason
            continue
        if tpool in specs_err_pools:
            spec_err = spec_err or specs_err_pools[tpool]
            tier_reasons[tier] = f"{prefix} 规格查询失败"
            continue
        direct = specs_cache.direct(tpool, pid, rows, now, need_gpus, tspec, remember=True)
        if direct is None:
            over_budget = (
                (allowed_pools is not None and tpool not in allowed_pools)
                or (max_specs_probes > 0 and len(inspected_pools) >= max_specs_probes)
            )
            if over_budget:
                budget_skipped.append((tier, tpool, tspec, pid))
                tier_reasons[tier] = f"{prefix} 本轮预算已满（下轮续查）"
                continue
        if direct is not None:
            specs, err, auth_lost = direct, None, False
        else:
            specs, err, auth_lost = _grab_fetch_pool_specs(
                cli, tpool, pid, rows, now=now, next_at=next_at,
                specs_cache=specs_cache, specs_err_pools=specs_err_pools,
                inspected_pools=inspected_pools, extra_specs=extra_specs, extra_ids=extra_ids,
                pool_probed_at=pool_probed_at,
                expected_settings_rev=expected_settings_rev,
            )
        if auth_lost:
            return None, [tier_reasons[k] for k in sorted(tier_reasons)], None, False, True
        if err is not None or specs is None:
            spec_err = spec_err or err
            tier_reasons[tier] = f"{prefix} 规格查询失败"
            continue
        effective_probed = True
        picked, sp_note = FB.pick_target_spec(specs, need_gpus, prefer_spec=tspec, require_zero_queue=True)
        if picked is not None:
            if budget_skipped:
                better, _, recheck_reasons, _, recheck_auth_lost = _grab_recheck_skipped_tiers(
                    cli, rows, need_gpus, budget_skipped, now=now, next_at=next_at,
                    specs_cache=specs_cache, specs_err_pools=specs_err_pools,
                    inspected_pools=inspected_pools, extra_specs=extra_specs, extra_ids=extra_ids,
                    pool_probed_at=pool_probed_at,
                    expected_settings_rev=expected_settings_rev,
                )
                tier_reasons.update(recheck_reasons)
                if recheck_auth_lost:
                    return None, [tier_reasons[k] for k in sorted(tier_reasons)], None, False, True
                if better is not None:
                    return better, [tier_reasons[k] for k in sorted(tier_reasons)], None, True, False
            return (tpool, str(picked["specificationId"]), tier, specs), [tier_reasons[k] for k in sorted(tier_reasons)], None, True, False
        tier_reasons[tier] = f"{prefix} {_grab_short_spec_reason(sp_note)}"
    if skipped_out is not None and budget_skipped:
        skipped_out.extend(budget_skipped)
    if tier_reasons_out is not None:
        tier_reasons_out.update(tier_reasons)
    return None, [tier_reasons[k] for k in sorted(tier_reasons)], spec_err, effective_probed, False


def _grab_pick_from_pools(
    cfg: dict, cli: P.Client, rows: list[dict], ready_cands: list[dict[str, Any]], st: dict[str, Any],
    *, now: float, next_at: int, force_s: float, slot_map: dict[str, dict], hosts_by_id: dict[str, dict],
    fleet_sts: dict[str, dict], boots: dict, busy_ids: set[str],
    notify_fn: _Notify | None = None, out: list[str] | None = None,
) -> tuple[dict[str, Any] | None, str | None, str | None, int | None, list[dict] | None, str | None, str, dict[str, Any], dict[str, Any], dict[str, str], set[str], bool]:
    """从单次 pools() 结果按序逐档探测待抢任务（复用池规格快照、LRU 跨轮池预算防饥饿、拟开卡前补查更优档/高优任务、整轮探测结束后统一结算未选中任务错误、汇总写回一次 pools.json）。
    返回 (task, pool, spec, tier, specs, inspected_pool, result, pool_cool, pool_probed_at, task_reasons, clean_probed_ids, auth_lost)。"""
    pool_cool = dict(st.get("pool_cool") or {})
    pool_probed_at = dict(st.get("pool_probed_at") or {})
    q_usage = FG.grab_quota_usage(cfg)
    res_pair = FG.reserved_gpus_by_class(cfg, state=st, active_job_ids=q_usage["active_job_ids"])
    specs_cache = _BatchSpecs()
    specs_err_pools: dict[str, str] = {}
    inspected_pools: list[str] = []
    extra_specs: dict[str, list[dict]] = {}
    extra_ids: dict[str, object] = {}
    task_reasons: dict[str, str] = {}
    clean_probed_ids: set[str] = set()

    sources = [slot_map[x["sid"]] for x in ready_cands if x.get("sid") in slot_map]
    avoid = set(busy_ids)
    if force_s > 0 and sources:
        cands = _renew_candidates(cfg, sources, now, hosts_by_id, fleet_sts, boots, _pools_safe(),
                                  _hosts_cfg_map(), R.state(), auto_renew_state(), force_s)
        avoid.update(c[2]["id"] for c in cands if c[0] <= force_s)
    eligible_tasks = [x for x in ready_cands if x.get("sid") not in avoid]

    allowed_pools = _grab_select_probe_pools(
        cfg, rows, eligible_tasks, st, now=now, boots=boots, pool_cool=pool_cool,
        q_usage=q_usage, res_pair=res_pair, pool_probed_at=pool_probed_at,
        max_specs_probes=FG.MAX_SPECS_PROBES_PER_TICK, specs_cache=specs_cache,
    )

    selected_task: dict[str, Any] | None = None
    selected_pool: str | None = None
    selected_spec: str | None = None
    selected_tier: int | None = None
    selected_specs_list: list[dict] | None = None
    had_spec_err = False
    auth_lost_any = False
    budget_skipped_tasks: list[tuple[dict[str, Any], list[tuple[int, str, str | None, str | int | None]]]] = []
    task_outcomes: dict[str, dict[str, Any]] = {}

    for task in eligible_tasks:
        task_skipped: list[tuple[int, str, str | None, str | int | None]] = []
        tier_reasons: dict[int, str] = {}
        matched, _, spec_err, effective_probed, auth_lost = _grab_probe_task_tiers(
            cfg, cli, rows, task, st, now=now, next_at=next_at, boots=boots,
            pool_cool=pool_cool, q_usage=q_usage, res_pair=res_pair,
            specs_cache=specs_cache, specs_err_pools=specs_err_pools,
            inspected_pools=inspected_pools, extra_specs=extra_specs, extra_ids=extra_ids,
            max_specs_probes=FG.MAX_SPECS_PROBES_PER_TICK,
            allowed_pools=allowed_pools, pool_probed_at=pool_probed_at,
            skipped_out=task_skipped, tier_reasons_out=tier_reasons,
        )
        if auth_lost:
            auth_lost_any = True
            break
        if matched is not None:
            # 拟启动低优任务前，先按高优任务顺序补查前面仅因预算未查的更高优先级任务，绝不让低优任务越权抢卡
            for hi_task, hi_skipped in budget_skipped_tasks:
                hi_match, hi_err, hi_reasons, hi_probed, hi_auth_lost = _grab_recheck_skipped_tiers(
                    cli, rows, int(hi_task.get("gpus") or 1), hi_skipped, now=now, next_at=next_at,
                    specs_cache=specs_cache, specs_err_pools=specs_err_pools,
                    inspected_pools=inspected_pools, extra_specs=extra_specs, extra_ids=extra_ids,
                    pool_probed_at=pool_probed_at,
                    expected_settings_rev=int(st.get("settings_rev") or 0),
                )
                if hi_auth_lost:
                    auth_lost_any = True
                    break
                if hi_match is not None:
                    selected_task = hi_task
                    selected_pool, selected_spec, selected_tier, selected_specs_list = hi_match
                    break
                hi_out = task_outcomes.get(hi_task["id"])
                if hi_out is not None:
                    hi_out["tier_reasons"].update(hi_reasons)
                    if hi_err is not None:
                        hi_out["spec_err"] = hi_out["spec_err"] or hi_err
                    if hi_probed:
                        hi_out["effective_probed"] = True
            if not auth_lost_any and selected_task is None:
                selected_task = task
                selected_pool, selected_spec, selected_tier, selected_specs_list = matched
            break
        task_outcomes[task["id"]] = {
            "task": task, "tier_reasons": tier_reasons,
            "spec_err": spec_err, "effective_probed": effective_probed,
        }
        if task_skipped:
            budget_skipped_tasks.append((task, task_skipped))

    # 统一在整轮探测与补查结束后结算未选中任务：防提前记错增 rev 阻断补查命中、防补查错漏计，也防后续 AuthError 吞掉前序已确认的普通错误
    selected_id = selected_task["id"] if selected_task is not None else None
    for tid, rec in task_outcomes.items():
        if tid == selected_id:
            continue
        t_obj = rec["task"]
        sid = t_obj.get("sid")
        reason_txt = "；".join(rec["tier_reasons"][k] for k in sorted(rec["tier_reasons"]))
        if rec["spec_err"] is not None:
            had_spec_err = True
            tripped, cnt, _ = _grab_record_error_and_notify(
                tid, rec["spec_err"], now=now, s=slot_map.get(sid) if sid else None,
                notify_fn=notify_fn, count_error=True, last_reason=reason_txt or None,
                expected_statuses=("waiting",), expected_rev=t_obj.get("rev"),
            )
            if tripped and out is not None:
                out.append(i18n.notice("grab_trip", severity="urgent", id=tid, count=cnt, reason=rec["spec_err"]))
        elif not auth_lost_any:
            if rec["effective_probed"]:
                clean_probed_ids.add(tid)
            if reason_txt:
                task_reasons[tid] = reason_txt

    if rows or extra_specs:
        FB.merge_pool_rows(rows, now, extra_specs=extra_specs, extra_ids=extra_ids)

    if auth_lost_any:
        last_pool = inspected_pools[-1] if inspected_pools else None
        return None, None, None, None, None, last_pool, "auth_failed", pool_cool, pool_probed_at, task_reasons, clean_probed_ids, True

    # 仅当确认整池无任何 1 卡零排队可用空位时才置池级冷却，绝不因单任务指定规格/大卡数不匹配误伤整池（#1108 红队 P2）
    for tpool, sp_list in specs_cache.rows.items():
        if tpool == selected_pool:
            continue
        any_free, _ = FB.pick_target_spec(sp_list, 1, prefer_spec=None, require_zero_queue=True)
        if any_free is None:
            pool_cool[tpool] = round(now + FG.POOL_COOL_S)

    inspected_pool = selected_pool or (inspected_pools[-1] if inspected_pools else None)
    check_res = (
        "matched" if selected_task is not None
        else "spec_error" if had_spec_err
        else "queue_or_unavail" if specs_cache.rows
        else "no_capacity"
    )
    return (
        selected_task, selected_pool, selected_spec, selected_tier, selected_specs_list,
        inspected_pool, check_res, pool_cool, pool_probed_at, task_reasons, clean_probed_ids, False,
    )


def _grab_launch_selected(
    cfg: dict, selected_task: dict[str, Any], selected_pool: str, selected_spec: str,
    selected_tier: int | None, selected_specs_list: list[dict] | None, rows: list[dict],
    *, now: float, snap_rev: int | None, slot_map: dict[str, dict],
    start_fn: _Start | None, notify_fn: _Notify | None, out: list[str],
) -> None:
    """两阶段启动命中抢卡任务：先在锁内切入 running（严格分离状态竞争/到期），再启动后台执行。"""
    try:
        running_task = FG.mark_running(
            selected_task["id"], now=now,
            target_pool=selected_pool, target_spec=selected_spec, matched_tier=selected_tier,
            expected_rev=snap_rev,
        )
        run_att_id = (running_task.get("attempt") or {}).get("id")
    except FG.GrabExpiredError as exc:
        emsg = _grab_expiry_notice(selected_task["id"], str(exc))
        log_events([{"kind": "grab", "host": selected_task.get("sid"), "who": selected_task.get("holder"), "msg": emsg}], now)
        _grab_notify(selected_task, emsg, notify_fn=notify_fn)
        out.append(emsg)
        return
    except FG.GrabError:
        return

    try:
        (start_fn or start)(
            "grab", cfg,
            ids=[selected_task["sid"]] if selected_task.get("sid") else [],
            account=selected_task.get("created_by"),
            task_id=selected_task["id"], auto_mode="grab",
            target_pool=selected_pool, target_spec=selected_spec, matched_tier=selected_tier,
            pool_rows=rows, pool_specs=selected_specs_list,
        )
    except Exception as exc:  # noqa: BLE001 — 瞬态锁忙退回 waiting，绝不耗错误配额
        try:
            if _is_transient_start_busy(exc):
                def _back_wait(x: dict[str, Any]) -> None:
                    att = x.get("attempt") if isinstance(x.get("attempt"), dict) else None
                    if x.get("status") == "running" and (not run_att_id or (att and att.get("id") == run_att_id)):
                        x["status"] = "waiting"
                        x["last_note"] = "平台通道忙，下轮继续"
                        FG.reset_unsubmitted_match(x)

                FG.update_task(selected_task["id"], _back_wait, now=now)
            else:
                sid_sel = selected_task.get("sid")
                tripped, cnt, _ = _grab_record_error_and_notify(
                    selected_task["id"], str(exc), now=now,
                    s=slot_map.get(sid_sel) if sid_sel else None,
                    notify_fn=notify_fn, count_error=True,
                    expected_statuses=("running",), expected_attempt_id=run_att_id,
                )
                if tripped:
                    out.append(i18n.notice("grab_trip", severity="urgent", id=selected_task["id"], count=cnt, reason=exc))
        except Exception:  # noqa: BLE001
            pass


def _grab_ready_cands(now: float) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, int]] | None:
    """读取 grab.json 并校验是否存在已到期的可探测 waiting 任务（外层剪枝与平台锁内二次校验共用唯一实现）。"""
    st = FG.load_state(strict=True)
    waiting = FG.sorted_waiting(st)
    if not waiting:
        return None
    nxt = st.get("next_check_at")
    if isinstance(nxt, (int, float)) and now < float(nxt):
        return None
    ready_cands = [x for x in waiting if now >= FG.retry_at(x)]
    if not ready_cands:
        return None
    snap_revs = {x["id"]: int(x.get("rev") or 0) for x in ready_cands}
    return st, ready_cands, snap_revs


def auto_grab_tick(
    cfg: dict | None = None, hosts: list[dict] | None = None, *, t: float | None = None,
    client: P.Client | None = None, start_fn: _Start | None = None,
    notify_fn: _Notify | None = None, rng: random.Random | None = None,
    pace: float = 1.0, human: Callable[[], None] | None = None,
) -> list[str]:
    """目标池自动抢卡共享固定轻巡检（#1098/#1108/#1254）：
    - 仅主租约节点、无在途 op、未准备重启时执行；全入口经 _GRAB_TICK_LOCK 非阻塞互斥并在 _platform_slot 内二次校验到期状态防连刷；
    - 无任何 waiting 任务（且无到期任务）时 0 开销返回，绝不发平台请求；
    - 主备切换检测到 lease_owner 变更时自动暂停活跃任务并告警，绝不双节点重提；
    - 多任务共享单轮 1 次 cli.pools()，按 targets 顺序逐档探测并复用同轮池规格快照（单轮最多精查 3 池、禁回查 pools()），首命中即执行。"""
    if not LS.primary():
        return []
    if not _GRAB_TICK_LOCK.acquire(blocking=False):
        return []
    try:
        return _auto_grab_tick_locked(
            cfg=cfg, hosts=hosts, t=t, client=client, start_fn=start_fn,
            notify_fn=notify_fn, rng=rng, human=human or _Run(pace).human,
        )
    finally:
        _GRAB_TICK_LOCK.release()


def _auto_grab_tick_locked(
    *, human: Callable[[], None],
    cfg: dict | None = None, hosts: list[dict] | None = None, t: float | None = None,
    client: P.Client | None = None, start_fn: _Start | None = None,
    notify_fn: _Notify | None = None, rng: random.Random | None = None,
) -> list[str]:
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        return []
    cur_op = op(_recover_grab=False)
    if cur_op.get("active") or DP.restarting():
        return []
    now = board_now() if t is None else t
    out: list[str] = []

    if blocked := _grab_owner_guard(now, notify_fn):
        return blocked

    out += _recover_orphaned_grab(now, active_op=cur_op, notify_fn=notify_fn)

    for exp_t in FG.expire_due_tasks(now):
        emsg = i18n.notice("grab_expired", id=exp_t['id'], holder=exp_t['holder'], route=FG.format_targets_route(exp_t))
        log_events([{"kind": "grab", "host": exp_t.get("sid"), "who": exp_t.get("holder"), "msg": emsg}], now)
        _grab_notify(exp_t, emsg, notify_fn=notify_fn)
        out.append(emsg)

    if _grab_ready_cands(now) is None:
        return out

    sess = session(now, cfg)
    if not (sess["logged_in"] and sess["state"] != "expired") and client is None:
        return out
    force_s = float(cfg.get("force_renew_min", 30)) * 60
    slots_all, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
    slot_map = {x["id"]: x for x in slots_all}
    boots = boot()
    busy_ids = set(busy().keys())

    with _platform_slot() as claimed:
        if not claimed or op().get("active") or DP.restarting():
            return out
        # 持平台锁后重读 grab.json 二次校验到期状态，防止锁外读旧态与并发行程叠加连刷平台（#1254）
        fresh = _grab_ready_cands(now)
        if fresh is None:
            return out
        st, ready_cands, snap_revs = fresh
        with LOCK:
            cur_cli, cur_at = SESS.get("cli"), SESS.get("at")
        cli = client or cur_cli
        if cli is None:
            return out
        if client is None:
            cur_until = P.token_exp(getattr(cli, "token", None), cur_at)
            if cur_until is not None and cur_until - now <= 600:
                return out

        poll_settings_rev = int(st.get("settings_rev") or 0)
        next_at = FG.next_check_at(now, st["settings"])
        priority = recover_priority_pools(cfg, now=now, grab=st, boots=boots, active=(slots_all, hosts_by_id, fleet_sts))
        st["_recover_pools"] = priority
        held = {x["id"] for x in ready_cands if _grab_all_tiers_held(x, priority)}
        if held:
            ready_cands = [x for x in ready_cands if x["id"] not in held]

            def _yield_to_recovery(d: dict) -> None:
                for x in d["tasks"]:
                    if x["id"] in held and x["status"] == "waiting" and int(x.get("rev") or 0) == snap_revs[x["id"]]:
                        x["last_reason"] = x["last_note"] = i18n.t("admin.grab_recover_priority")
                if not ready_cands:
                    FG.apply_poll_next_check(d, now, next_at=next_at, expected_settings_rev=poll_settings_rev)

            FG.edit_state(_yield_to_recovery)
            if not ready_cands:
                return out
        try:
            cfg = _refresh_recovery_origins(cfg, cli, ready_cands, now, human)
            rows = cli.pools()
        except P.AuthError as exc:
            err = str(exc)
            logout(f"抢卡巡检时平台登录失效，已退出：{err}", mark_expired=True, lost_why=err, t=now, expect_cli=cli)

            def _save_pools_auth_err(d: dict[str, Any]) -> None:
                FG.apply_poll_next_check(d, now, next_at=next_at, expected_settings_rev=poll_settings_rev, rng=rng)
                d["last_check"] = {"t": round(now), "result": "auth_failed", "error": err}

            FG.edit_state(_save_pools_auth_err)
            return out
        except (P.PlatformError, OSError) as exc:
            err = str(exc)
            next_at = max(next_at, math.ceil(now + P.retry_after(exc)))
            tripped_ids: list[str] = []

            def _rec_glob_err(d: dict[str, Any]) -> int:
                streak = int(d.get("error_streak") or 0) + 1
                d["error_streak"] = streak
                d["last_check"] = {"t": round(now), "result": "error", "error": err}
                if streak >= FG.MAX_ERR_STREAK:
                    for x in d["tasks"]:
                        if x.get("status") == "waiting" and not _grab_all_tiers_held(x, priority):
                            x["status"] = "tripped"
                            x["last_err"] = err
                            x["last_note"] = f"全局池巡检连续 {streak} 次失败，已自动暂停：{err}"
                            x["rev"] = int(x.get("rev") or 0) + 1
                            x["updated_at"] = round(now)
                            tripped_ids.append(x["id"])
                FG.apply_poll_next_check(d, now, next_at=next_at, expected_settings_rev=poll_settings_rev, rng=rng)
                return streak

            streak = FG.edit_state(_rec_glob_err)
            if tripped_ids:
                tmsg = i18n.notice("grab_global", severity="urgent", count=streak, tasks=len(tripped_ids))
                log_events([{"kind": "grab", "msg": tmsg}], now)
                _grab_notify({}, tmsg, notify_fn=notify_fn)
                out.append(tmsg)
            return out

        (
            selected_task, selected_pool, selected_spec, selected_tier, selected_specs_list,
            inspected_pool, check_res, pool_cool, pool_probed_at, task_reasons, clean_probed_ids, auth_lost,
        ) = _grab_pick_from_pools(
            cfg, cli, rows if isinstance(rows, list) else [], ready_cands, st,
            now=now, next_at=next_at, force_s=force_s, slot_map=slot_map, hosts_by_id=hosts_by_id,
            fleet_sts=fleet_sts, boots=boots, busy_ids=busy_ids,
            notify_fn=notify_fn, out=out,
        )
        if auth_lost:
            return out

        capacities = {}
        for pool, until in pool_cool.items():
            if not isinstance(until, (int, float)) or until <= now:
                continue
            capacity = _pool_capacity(rows, pool, FB.pool_id_of(pool, pool_rows=rows), 1)
            # 源机避让时没机会精查，保留上次冷却时的余量。见到零余量后允许下次恢复时再查。
            if capacity and until == st["pool_cool"].get(pool):
                capacity = st["pool_capacity"].get(pool, {})
            capacities[pool] = capacity

        def _save_poll(d: dict[str, Any]) -> None:
            d["error_streak"] = 0
            d["pool_capacity"] = capacities
            FG.apply_poll_next_check(d, now, next_at=next_at, expected_settings_rev=poll_settings_rev, rng=rng)
            d["pool_cool"] = {k: v for k, v in pool_cool.items() if isinstance(v, (int, float)) and float(v) > now}
            active_pools = {
                item["pool"]
                for t_item in d["tasks"]
                if t_item.get("status") not in FG.TERMINAL_STATUSES
                for item in FG.task_targets(t_item)
            }
            d["pool_probed_at"] = {
                k: v for k, v in pool_probed_at.items()
                if k in active_pools and isinstance(v, (int, float))
            }
            d["last_check"] = {
                "t": round(now), "result": check_res, "inspected_pool": inspected_pool,
                "matched_task": selected_task["id"] if selected_task else None,
            }
            for x in d["tasks"]:
                tid = x.get("id")
                if x.get("status") != "waiting" or int(x.get("rev") or 0) != snap_revs.get(tid):
                    continue
                if tid in clean_probed_ids:
                    x["err_count"] = 0
                if tid in task_reasons:
                    x["last_reason"] = task_reasons[tid]
                    x["last_note"] = task_reasons[tid]

        FG.edit_state(_save_poll)

    if selected_task is not None and selected_pool is not None and selected_spec is not None and LS.primary():
        _grab_launch_selected(
            cfg, selected_task, selected_pool, selected_spec, selected_tier, selected_specs_list,
            rows if isinstance(rows, list) else [],
            now=now, snap_rev=snap_revs.get(selected_task["id"]), slot_map=slot_map,
            start_fn=start_fn, notify_fn=notify_fn, out=out,
        )
    return out


def auto_tick(snap: dict | None = None, *, cfg: dict | None = None, t: float | None = None) -> list[str]:
    """主看板每轮全局采集后统一调一次：低频探活 → 自动续登 → 平台登录态节制告警 → 两段式自动续租 → 平台故障核对与拉起 → 目标池抢卡。"""
    if not LS.primary():
        return []
    if snap and not (snap.get("lan") or {}).get("ok", True):
        return []
    try:
        cfg = cfg if cfg is not None else F.conf()
    except C.ConfigError:
        return []
    if not cfg:
        return []
    # 探活和续登可能阻塞，未指定时间时让各步骤在执行时自行取时。
    hosts = (snap or {}).get("hosts")
    out: list[str] = []
    try:
        probe_session(cfg, hosts=hosts, t=t)
    except Exception as x:  # noqa: BLE001
        log(f"平台登录态探活出错：{x}")
    try:
        auto_relogin_tick(cfg, hosts=hosts, t=t)
    except Exception as x:  # noqa: BLE001
        log(f"平台自动续登出错：{x}")
    try:
        out += session_notices(cfg, hosts=hosts, t=t)
    except Exception as x:  # noqa: BLE001
        log(f"平台登录态提醒出错：{x}")
    try:
        out += auto_renew_tick(cfg, hosts=hosts, t=t)
    except Exception as x:  # noqa: BLE001
        log(f"自动续租调度出错：{x}")
    try:
        out += auto_recover_tick(cfg, hosts=hosts, t=t)
    except Exception as x:  # noqa: BLE001
        log(f"平台故障核对与拉起调度出错：{x}")
    try:
        auto_grab_tick(cfg, hosts=hosts, t=t)  # 独立巡检也调它，抢卡通知在内部统一发送，返回值仅供诊断。
    except Exception as x:  # noqa: BLE001
        log(f"目标池自动抢卡调度出错：{x}")
    return out


def _auto_renew_blocked_with_i18n(cfg: dict | None, ar: dict, sess: dict, now: float,
                                  *, hosts: list[dict] | None = None,
                                  cur_op: dict | None = None) -> tuple[dict[str, str], dict[str, dict[str, object]], list[str]]:
    """按主机汇总进入 auto_renew_h 温和窗口但暂未触发自动续租的阻断原因（唯一实现，#326/#908/#1535）。
    对所有经 slot_auto_renew_enabled 开启自动续租、未设「本期不续」、本期未完成续租、当前未在做平台操作且已进入温和窗口的在用主机计算；
    返回中文说明、翻译元数据和仅需展示说明的槽位 ID。只有无并存风险的任务等待与同池错峰可以静默。"""
    if not cfg:
        return {}, {}, []
    win_s = float(cfg.get("auto_renew_h", 24)) * 3600
    if win_s <= 0:
        return {}, {}, []
    drain_s = R.drain_margin_s(cfg)
    warn_s = float(cfg.get("force_warn_min", 60)) * 60
    logged_in = bool(sess.get("logged_in") and sess.get("state") != "expired")
    raw_done_at = (cur_op or {}).get("done_at")
    done_at_set = set(raw_done_at.keys()) if isinstance(raw_done_at, dict) else set()
    busy_ids = {str(i) for i in (cur_op.get("ids") or []) if i and str(i) not in done_at_set} if cur_op and cur_op.get("active") else set()
    slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
    pool_map, hosts_cfg = _pools_safe(), _hosts_cfg_map()
    rst = R.state()
    boots = boot()
    ar_rec = auto_recover_state()
    out: dict[str, str] = {}
    out_i18n: dict[str, dict[str, object]] = {}
    quiet: list[str] = []
    for s in slots:
        sid = s["id"]
        if sid in busy_ids:
            continue
        en, pid = slot_auto_renew_enabled(s, cfg, pool_map=pool_map, hosts_cfg=hosts_cfg)
        if not en:
            continue
        hid = C.fleet_host_id(s) or sid
        end, is_idle, _, _, why = _host_lease_and_state(
            s, cfg, hosts_by_id, fleet_sts, boots=boots, pool_map=pool_map, renew_st=rst,
        )
        if not end or end <= now or (end - now) > win_s:
            continue
        if FG.grab_active_for(sid) is not None:
            continue
        if _renew_skipped(ar, sid, hid, end):
            continue
        gentle_rec = _tried_mode(ar, sid, end, "gentle")
        force_rec = _tried_mode(ar, sid, end, "force")
        if (gentle_rec and gentle_rec.get("ok") is True) or (force_rec and force_rec.get("ok") is True):
            continue
        if (gentle_rec and gentle_rec.get("ok") is None) or (force_rec and force_rec.get("ok") is None):
            continue
        waiting = False
        if _pending_service(s, boots.get(sid, {})):
            out[sid] = "请先完成远端恢复"
        elif _is_unresolved_submit((ar_rec.get("tried") or {}).get(sid)) or (
                hid != sid and _is_unresolved_submit((ar_rec.get("tried") or {}).get(hid))):
            out[sid] = "上次提交结果未确认，已自动停用待核对"
        elif not logged_in:
            if sess.get("tripped"):
                out[sid] = "平台自动续登已暂停"
            elif sess.get("relogin_state") == "backoff":
                out[sid] = "平台自动续登等待重试中"
            elif sess.get("relogin_state") == "cooldown":
                out[sid] = "平台自动续登冷却中"
            elif sess.get("manual_logout"):
                out[sid] = "平台已手动退出"
            else:
                out[sid] = "平台未登录" if sess.get("state") == "none" else "平台登录已失效"
        elif gentle_rec is not None:
            err = str(gentle_rec.get("err") or "").strip()
            out[sid] = f"温和续租已暂停（{err}）" if err else "温和续租已暂停"
        elif not is_idle:
            if isinstance(why, i18n.Notice):
                waiting = why.key in {
                    "fleet.renew_blk_jobs", "fleet.renew_blk_jobs_fit",
                    "fleet.renew_blk_jobs_list", "fleet.renew_blk_jobs_list_more",
                }
                meta = why.to_meta()
                if meta is not None:
                    out_i18n[sid] = meta
                out[sid] = str(why)
            else:
                out[sid] = why or "主机未空闲"
        elif pid is not None:
            left = end - now
            urgent = (drain_s > 0 and left <= drain_s) or (warn_s > 0 and left <= warn_s)
            if not urgent:
                other_dr = [
                    x for x in pool_draining_hosts(
                        pid, renew_st=rst, busy_ids=busy_ids, pool_map=pool_map, hosts_cfg=hosts_cfg, cfg=cfg,
                    ) if x != hid
                ]
                if other_dr:
                    out[sid] = f"同池 {'、'.join(other_dr)} 正在排空/续租，错峰等待中"
                    waiting = True
        if waiting and end - now > warn_s:
            e = hosts_by_id.get(hid) or {}
            status = e.get("status") or {}
            res = _renew_res_entry(rst, e, hid, end, cfg) or {}
            # late 按排空截止统计，是否超过租期已由 _running_jobs_block_why 判定。静默前仍须核对并存风险。
            lw = _renew_lw(s, e, fleet_sts.get(sid) or {})
            if not (res.get("state") == "held" or res.get("stage") == "held"
                    or res.get("interrupt") or _external_gpu_proc(status)
                    or (not _ignore_renew_lw(s, cfg, pid) and (lw or {}).get("risk"))
                    or _renew_fatal(status, rst, hid)):
                quiet.append(sid)
    return out, out_i18n, quiet


def _auto_renew_blocked(cfg: dict | None, ar: dict, sess: dict, now: float,
                        *, hosts: list[dict] | None = None, cur_op: dict | None = None) -> dict[str, str]:
    """按主机汇总进入 auto_renew_h 温和窗口但暂未触发自动续租的阻断原因（唯一实现，#326/#908/#1535）。"""
    return _auto_renew_blocked_with_i18n(cfg, ar, sess, now, hosts=hosts, cur_op=cur_op)[0]


def localize_ops_view(ops: dict | None, lang: str) -> dict | None:
    """按请求语言本地化 fleetops 视图的 auto_renew.blocked 并剥离内部 blocked_i18n 元数据（不修改原字典）。"""
    if not isinstance(ops, dict):
        return ops
    ar = ops.get("auto_renew")
    if not isinstance(ar, dict) or "blocked_i18n" not in ar:
        return ops
    ar_copy = dict(ar)
    meta = ar_copy.pop("blocked_i18n", None)
    if lang != "zh-CN" and isinstance(meta, dict) and isinstance(ar_copy.get("blocked"), dict):
        ar_copy["blocked"] = {
            k: i18n.render_meta(meta.get(k), lang, str(v))
            for k, v in ar_copy["blocked"].items()
        }
    return {**ops, "auto_renew": ar_copy}


# ---------- 给页面与命令行 ----------
def _pools_data(cfg: dict | None, info: dict | None = None) -> dict:
    """资源池展示结构唯一组装实现（view、pools_view、refresh_pools 共用，#328）。
    合并配置/开机参数里已知的池与 pools.json 中的全部平台资源池，并用 known 标出本组认得的池。"""
    info = FB.pools_info() if info is None else info
    raw_pools = info.get("pools") or {}
    known_list = FB.pool_names(cfg) if cfg else []
    known_set = set(known_list)
    names = list(dict.fromkeys(known_list + list(raw_pools.keys())))
    checked_at = info.get("t")
    pools = {}
    for name in names:
        p = raw_pools.get(name) or {}
        _, base, rsid = FB.ref(name)
        specs = p.get("specs") or []
        avail_gpus, exhausted = FB.pool_avail_gpus(specs, checked_at)
        pools[name] = {"id": p.get("id") or ((base or {}).get("poolId")),
                       "known": name in known_set,
                       "private": FB.is_private(cfg, name) if cfg else False,
                       "ref": rsid, "spec": FB.summary(base)["spec"] if base else None,
                       "gpus": FB.gpus_of_clone(base) if base else 1,
                       "hosts": p.get("hosts") or [], "specs": specs,
                       "avail_gpus": avail_gpus, "exhausted": exhausted,
                       "nodes": FB.pool_nodes(cfg, name) if cfg else []}
    return pools


def pools_view(cfg: dict | None = None, *, t: float | None = None) -> dict:
    """只读返回缓存的平台资源池余量、更新时间与平台会话状态（#328）。"""
    now = time.time() if t is None else t
    if cfg is None:
        try:
            cfg = F.conf()
        except C.ConfigError:
            cfg = None
    info = FB.pools_info()
    return {"t": info.get("t"), "pools": _pools_data(cfg, info), "session": session(now, cfg)}


def refresh_pools(cfg: dict | None = None, *, t: float | None = None, client: P.Client | None = None, human: Callable[[], None] | None = None,
                  password: Callable[[str], str] = P.password, client_factory: Callable[[str], P.Client] | None = None) -> dict:
    """只读刷新各资源池可用余量（#328/#917）：
    - 仅主租约节点（LS.need()）；
    - 在途平台操作期间不并发碰平台，返回上次缓存；
    - 非阻塞互斥锁防止并发请求穿透冷却；
    - 冷却节流 POOL_REFRESH_COOL_S 秒；
    - 无会话或令牌距过期 ≤ 600s 时调用唯一 _auto_login 按需无感登录一次（确定性错误立即熔断，瞬态故障进入退避并返回错误，绝不连刷重试）；
    - 遇 AuthError 并发核对后立即 logout(..., mark_expired=True) 绝不重试；网络/平台错返回错误与缓存绝不重试。"""
    LS.need("刷新资源池余量")
    now = time.time() if t is None else t
    if cfg is None:
        try:
            cfg = F.conf()
        except C.ConfigError:
            cfg = None
    info = FB.pools_info()

    def _ret(cached: bool, stale: bool, note: str | None, cur: dict, error: str | None = None) -> dict:
        out = {"t": cur.get("t"), "cached": cached, "stale": stale, "note": note,
               "pools": _pools_data(cfg, cur), "session": session(now, cfg)}
        if error is not None:
            out["error"] = error
        return out

    if op().get("active"):
        return _ret(True, False, "平台操作进行中，返回上次缓存", info)
    if not _POOL_REFRESH_LOCK.acquire(blocking=False):
        return _ret(True, False, "正在刷新资源池余量，返回上次缓存", info)
    try:
        info = FB.pools_info()
        last_t = info.get("t")
        if last_t is not None and (now - float(last_t)) < POOL_REFRESH_COOL_S:
            return _ret(True, False, f"距上次刷新不足 {POOL_REFRESH_COOL_S} 秒，返回上次缓存", info)
        with _platform_slot() as claimed:
            if not claimed:
                return _ret(True, False, "正在自动续登平台，返回上次缓存", info)
            if op().get("active"):
                return _ret(True, False, "平台操作进行中，返回上次缓存", info)
            _restore()
            with LOCK:
                cur_cli, cur_at = SESS.get("cli"), SESS.get("at")
            cli = client or cur_cli
            need_login = cli is None
            if not need_login:
                at = cur_at if cli is cur_cli else None
                until = P.token_exp(getattr(cli, "token", None), at)
                if until is not None and until - now <= 600:
                    need_login = True
            if need_login:
                if client is not None:
                    return _ret(True, True, "平台登录即将过期或已失效", info)
                if not cfg:
                    return _ret(True, True, "未配置 [fleet] 平台信息，无法刷新余量", info)
                try:
                    cli = _auto_login(cfg, reason="op", trigger="op", password=password,
                                      client_factory=client_factory, t=now, clear_guard=True, _claimed=True)
                except (P.PlatformError, OSError) as x:
                    err = str(x)
                    return _ret(True, True, f"自动登录平台失败：{err}", info, error=err)
            pace_fn = human if human is not None else (lambda: time.sleep(0.5))
            try:
                rows = cast(P.Client, cli).pools()
                row_ids = {r.get("poolName"): r.get("poolId") for r in rows or []
                           if isinstance(r, dict) and r.get("poolName") and r.get("poolId") not in (None, "")}
                extra_specs: dict[str, list[dict]] = {}
                extra_ids: dict[str, object] = {}
                for name in FB.pool_names(cfg) if cfg else []:
                    pid = row_ids.get(name) or ((FB.ref(name)[1] or {}).get("poolId"))
                    if pid and not FB.specs_from_pools(rows, pid):
                        extra_ids[name] = pid
                        pace_fn()
                        raw = cast(P.Client, cli).specs(pid)
                        if FB._has_spec_id(raw) or raw == []:
                            extra_specs[name] = raw
            except P.AuthError as x:
                err = str(x)
                logout(f"刷新资源池余量时平台登录失效，已退出：{err}", mark_expired=True, lost_why=err, t=now, expect_cli=cli)
                return _ret(True, True, f"平台登录已失效：{err}", info, error=err)
            except (P.PlatformError, OSError) as x:
                err = str(x)
                return _ret(True, False, f"查询平台余量失败：{err}", info, error=err)
            info = FB.merge_pool_rows(rows, now, extra_specs=extra_specs or None, extra_ids=extra_ids or None)
            _mark_session_ok(now, expect_cli=cli)
            return _ret(False, False, None, info)
    finally:
        _POOL_REFRESH_LOCK.release()


def view(cfg: dict | None = None, *, hosts: list[dict] | None = None, t: float | None = None,
         lang: str | None = None, keep_i18n: bool = False) -> dict:
    """组内服务器页要的：开机参数（克隆配置只给摘要）、上次核对的结果、当前操作的进度、会话状态，
    以及开机向导要的人、池（模板作业、上次读回的规格与节点）与自动续租、自动拉起摘要。
    keep_i18n=True 仅用于共享快照，由 users.view / localize_ops_view 在请求投影时统一剥离。"""
    now = time.time() if t is None else t
    try:
        cfg = cfg if cfg is not None else F.conf()
    except C.ConfigError:
        cfg = None
    entries = boot()
    slots = {s["id"]: s for s in FB.slots(cfg)} if any(e.get("pending_ka") for e in entries.values()) else {}
    b = {}
    for sid, e in entries.items():
        c = e.get("clone") or {}
        role = (c.get("cloneTaskRoleVOList") or [{}])[0]
        b[sid] = {**{k: v for k, v in e.items() if k not in ("clone", "pending_ka")}, "has_clone": bool(c), "spec": role.get("specificationId"),
                  "needs_ka": sid in slots and bool(_pending_service(slots[sid], e)),
                  "run_cmd": role.get("runCmd"), "volumes": [f"{v.get('storagePath')} → {v.get('mountPath')}（{v.get('perm')}）"
                                                             for v in c.get("cloneStorageVolumeVOList") or []]}
    info = FB.pools_info()
    pools = _pools_data(cfg, info)
    ar = auto_renew_state()
    sess = session(now, cfg)
    cur_op = op() or None
    blocked, blocked_i18n, blocked_quiet = _auto_renew_blocked_with_i18n(cfg, ar, sess, now, hosts=hosts, cur_op=cur_op)
    en_map, any_en = _auto_renew_enabled_map(cfg)
    auto_relogin = {
        "enabled": bool((cfg or {}).get("auto_relogin", True)),
        "lead_h": (cfg or {}).get("auto_relogin_lead_h", 12),
        "cool_min": (cfg or {}).get("auto_relogin_cool_min", 30),
    }
    auto_renew = {"enabled": bool((cfg or {}).get("auto_renew")),
                  "pool_enabled": bool((cfg or {}).get("pool_auto_renew", True)),
                  "any_enabled": any_en,
                  "enabled_by_id": en_map,
                  "lease_days": (cfg or {}).get("lease_days", F.DEFAULT_LEASE_DAYS),
                  "window_h": (cfg or {}).get("auto_renew_h", 24),
                  "drain_h": (cfg or {}).get("auto_renew_drain_h", 2),
                  "force_warn_min": (cfg or {}).get("force_warn_min", 60),
                  "grace_stop_min": (cfg or {}).get("grace_stop_min", 40),
                  "force_renew_min": (cfg or {}).get("force_renew_min", 30),
                  "ignore_mine_lw": bool((cfg or {}).get("auto_renew_ignore_mine_lw")),
                  "skip": ar["skip"], "tried": ar["tried"], "grace_stop": ar["grace_stop"], "blocked": blocked,
                  "blocked_quiet": blocked_quiet}
    if blocked_i18n:
        auto_renew["blocked_i18n"] = blocked_i18n
    rec = auto_recover_state()
    tried_view = {
        sid: ({**tr, **({"target_job": tr["job_name"]} if "job_name" in tr else {}),
               "hard_tripped": _is_submit_hard_tripped(tr)} if isinstance(tr, dict) else tr)
        for sid, tr in rec["tried"].items()
    }
    auto_recover = {**recover_view(cfg or {}, t=now), "down_min": (cfg or {}).get("auto_recover_min", 3),
                    "cool_min": (cfg or {}).get("auto_recover_cool_min", 30),
                    "skip": rec["skip"], "tried": tried_view, "retry": rec["retry"], "cooldown": rec["cooldown"]}
    auto_recover.pop("policies")  # 策略与强停授权仅由平台操作权限接口读取。
    res = {"t": round(now, 1), "boot": b, "platform": platform_state() or None, "op": cur_op, "session": sess, "names": OP_NAMES,
           "guard": F.guard_conf(cfg), "auto_relogin": auto_relogin, "auto_renew": auto_renew, "auto_recover": auto_recover,
           "grab": FG.summary(),
           "people": FB.people(cfg) if cfg else {}, "defaults": FB.defaults(), "pools": pools, "pools_t": info.get("t"), "volumes": info.get("volumes"),
           "port_range": list((cfg or {}).get("port_range") or FB.PORT_RANGE)}
    if lang:
        return cast(dict, localize_ops_view(res, lang))
    return res if keep_i18n else cast(dict, localize_ops_view(res, "zh-CN"))


def show_boot(sid: str | None = None) -> int:
    b = boot()
    if not b:
        print("[labmon] 还没有开机参数：在看板组内服务器页点「与平台核对」，或 labmon fleet import <id> <Json 文件>")
        return 1
    for k, e in sorted(b.items()):
        if sid and k != sid:
            continue
        c = e.get("clone") or {}
        role = (c.get("cloneTaskRoleVOList") or [{}])[0]
        print(f"{e.get('holder', '?'):<5} {k:<12} {e.get('pool', '—')}  镜像 {e.get('image', '—')}  端口 {e.get('ports', {})}"
              f"  {e.get('cpu', '—')} 核 / {e.get('memory', '—')} GB / {e.get('disk', '—')} GB / {e.get('gpu', '—')} 卡"
              f"  作业 {_created(e)} 创建  来源 {e.get('src')} {fmt_time(e.get('t', 0))}")
        if sid:
            print(json.dumps({k2: v for k2, v in e.items() if k2 != "clone"}, ensure_ascii=False, indent=2))
            if c:
                print("克隆配置（开机时提交用）：")
                print(json.dumps(c, ensure_ascii=False, indent=2))
        elif role.get("runCmd"):
            print(f"      启动命令 {role['runCmd']}")
    return 0
