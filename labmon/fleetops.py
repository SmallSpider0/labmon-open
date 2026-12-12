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
停旧作业 → 停下就立即提交新作业（这段每几秒查一次，空档十几秒）→ 等运行 →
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
import inspect
import json
import math
import os
import random
import re
import threading
import time
import urllib.error
import uuid
from contextlib import contextmanager, nullcontext

from . import config as C
from . import deploy as DP
from . import fleet as F
from . import fleetboot as FB
from . import lease as LS
from . import platform as P
from . import renew as R
from . import util as UT
from .config import active_hosts, fmt_time, parse_time
from .health import lease_end
from .records import log_events
from .service import log, notify
from .state import load_json, save_json, snapshot, state_dir
from .users import can_ops, person_of, recheck
from .worker import osutil as _WOS
from .workerctl import clear_overrides

LOCK = threading.Lock()
_SESSION_LOCKS: dict[str, threading.Lock] = {}  # 钥匙串按账号串行，LOCK 只保护锁表与会话内存
_RELOGIN_LOCK = threading.Lock()        # 只保护平台占位的检查与设置，不跨 I/O 或线程启动
_PLATFORM_BUSY = threading.Event()      # 共用账号同时只准一个调用方进入，忙时让路
_STARTING: set[threading.Thread] = set()  # op.json 已占位到线程可判活之间，由 LOCK 保护
_POOL_REFRESH_LOCK = threading.Lock()   # 防止并发刷新穿透 60s 冷却并发打平台（#328）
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
RECOVER_ERR_COOL_S = 300         # 核对平台遇临时网络/5xx 错误时的短冷却（秒），避免每分钟刷故障平台
_ACTIVE_COUNT_KEYS = ("waitingCount", "pendingCount", "queueCount", "startingCount", "creatingCount")
_ACTIVE_STATUS = frozenset({"0", "1", "6",
                            "running", "pending", "queued", "queueing", "waiting", "starting", "creating", "scheduling",
                            "运行中", "排队中", "等待中", "等待", "启动中", "调度中", "创建中"})
_FAILED_STATUS = frozenset({"failed", "fail", "error", "errored", "exception", "abnormal", "crashed", "aborted",
                            "terminated", "rejected", "killed",
                            "失败", "异常", "错误", "已失败", "运行失败", "启动失败", "创建失败", "调度失败", "已终止"})
_ROLE_STATUS_NAMES = {"0": "创建中", "1": "运行中", "2": "已结束", "3": "失败", "4": "暂停", "5": "已停止", "6": "等待中"}
_ROLE_FAIL_CODES = frozenset({"3"})
_ROLE_TERMINAL_CODES = frozenset({"2", "4", "5"})
_FAIL_DETAIL_KEYS = ("errorMsg", "failReason", "errMsg", "reason", "remark", "message", "msg", "statusMsg")
SESS: dict = {"cli": None, "at": None, "user": None, "tried": False, "gen": 0, "manual_out_dir": None}   # 当前平台会话、世代与手动退出标记（绑定 state_dir 防测试串味）；读写都在 LOCK 里


def _is_mem_manual_logout(state_dir: str) -> bool:
    """持 LOCK 时只比较已传入的目录名，不做路径解析。"""
    return SESS.get("manual_out_dir") == state_dir


@contextmanager
def _platform_slot():
    """非阻塞占用共用账号。只在内存锁内抢占，持有者单独负责在所有退出路径归还。"""
    claimed = False
    if _RELOGIN_LOCK.acquire(blocking=False):
        try:
            if not _PLATFORM_BUSY.is_set():
                _PLATFORM_BUSY.set()
                claimed = True
        finally:
            _RELOGIN_LOCK.release()
    try:
        yield claimed
    finally:
        if claimed:
            _PLATFORM_BUSY.clear()


def _platform_busy() -> bool:
    """排空、记尝试前的快速让路。真正决定能否启动的是 start 的占位。"""
    return _RELOGIN_LOCK.locked() or _PLATFORM_BUSY.is_set()


def _current_client(now: float, client=None) -> tuple[P.Client | None, int]:
    """从同一份内存快照取热会话与世代，令牌解析放在锁外。"""
    with LOCK:
        current, at, gen = SESS["cli"], SESS["at"], int(SESS.get("gen") or 0)
    cli = current if client is None else client
    if cli is None:
        return None, gen
    until = P.token_exp(getattr(cli, "token", None), at if cli is current else None)
    return (cli if until is None or until - now > 600 else None), gen


class _AutoCancelled(P.PlatformError):
    """占位后发现决策依据已变化，取消后续动作，不消耗本期尝试。"""


class TransientBusyError(P.PlatformError):
    """会话锁或操作锁瞬态忙（如资源池刷新/后台续登进行中）：后台自动运维应暂缓到下轮重试，绝不记为本期失败。"""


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
KINDS = ("sync", "renew", "ka", "off", "swap", "move", "open")  # 页面组内面板里的操作；借来用（borrow）与自动拉起（recover）同样走 op.json 串行锁
OP_NAMES = {"sync": "与平台核对", "renew": "续租", "ka": "开保活", "off": "关机", "swap": "换人", "move": "换节点", "open": "开机", "borrow": "借来用", "recover": "自动拉起"}


def boot() -> dict:
    """开机参数是防重复提交的依据。只有首次缺文件允许从空状态开始。"""
    path = F.state_file("boot.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        try:
            path.lstat()
        except FileNotFoundError:
            return {}
        raise P.PlatformError("boot.json 已存在却无法读取，已阻止操作") from None
    except (OSError, ValueError):
        raise P.PlatformError("boot.json 读取失败或损坏，已阻止操作") from None
    _validate_boot(data)
    return data


def _validate_boot(data):
    def valid(e):
        return isinstance(e, dict) and ("pending_submit" not in e or
                                       (isinstance(e["pending_submit"], dict) and e["pending_submit"]))
    if not isinstance(data, dict) or not all(valid(e) for e in data.values()):
        raise P.PlatformError("boot.json 格式错误，已阻止操作")


def _edit_boot(fn):
    """沿用组内文件锁。edit_state 遇读错会交给回调空字典，须在同一锁内严格复核。"""
    def update(data):
        if not data and boot():
            raise P.PlatformError("boot.json 读取结果不一致，已阻止覆盖")
        _validate_boot(data)
        return fn(data)
    return F.edit_state("boot.json", update)


def _alive(pid) -> bool:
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
    """这个操作还在做：记下的进程在；是本进程的话，那个线程（按名字 fleet-<kind> 找）也还在。
    线程在收尾里再出错退出了（没来得及把 active 清掉），不算在做，否则 op.json 永远“正在操作”。"""
    if not _alive(st.get("pid")):
        return False
    if int(st["pid"]) != os.getpid():
        return True
    name = f"fleet-{st.get('kind')}"
    with LOCK:
        if any(t.name == name for t in _STARTING):
            return True
    return any(t.name == name and t.is_alive() for t in threading.enumerate())


def op() -> dict:
    """当前（或上一次）操作的进度。做到一半看板服务重启了、或线程没了，就标成停在那一步。"""
    st = load_json(F.state_file("op.json"), {})
    if st.get("active") and not _live(st):
        why, cut = "看板服务中途重启（或操作线程出错退出），操作停在这一步；平台与服务器此刻的状态要到平台上看", []
        def f(d):
            if d.get("active") and not _live(d):
                for x in d.get("steps") or []:
                    if x["state"] == "run":
                        x.update(state="err", note=why)
                        cut.append(x["name"])
                d.update(active=False, error=why)
                cut.append(None)
            return d
        st = F.edit_state("op.json", f)
        if cut:
            _op_event("op_fail", st, f"停在「{cut[0] or '?'}」：{why}")
    return st


def op_view(kind: str, *, admin: bool = True) -> dict[str, str]:
    """在途平台操作状态的唯一展示/脱敏口径（#562）：
    - 管理员保留完整操作类型与文案（如 renew → 续租中、swap → 换人中、off → 关机中、recover → 自动拉起中）；
    - 普通用户仅保留通用状态（renew → 续租中，其余平台操作统一脱敏为 maint / 维护中），不泄露他人隐私或管理调度细节。"""
    k = str(kind or "").strip()
    if admin:
        return {"kind": k, "label": f"{OP_NAMES.get(k, k)}中" if k else "平台操作中"}
    if k == "renew":
        return {"kind": "renew", "label": "续租中"}
    return {"kind": "maint", "label": "维护中"}


def busy_ops() -> dict[str, dict[str, str]]:
    """正在做平台操作的服务器（含自用主机）：{id: {"kind": 操作, "label": "<操作名>中"}}，没在做就空（op() 已把线程没了的标成停下）。
    探测与保活守护（跳过它）、借用（不借）、掉线判定（工作台与项目采集共用，连不上是预期的）、自动预备续租（不预备）都问这一个。"""
    o = op()
    if not o.get("active"):
        return {}
    info = op_view(str(o.get("kind") or ""), admin=True)
    return {str(i): dict(info) for i in o.get("ids") or [] if i}


def busy() -> dict[str, str]:
    """正在做平台操作的服务器（含自用主机）：{id: 操作}；基于 busy_ops() 唯一实现。"""
    return {sid: info["kind"] for sid, info in busy_ops().items()}


def _created(j: dict) -> str:
    """平台作业的创建时间给人看：createTime 文字 → 时刻 → 与别处一致的 MM-DD HH:MM。"""
    return fmt_time(parse_time(j["createTime"]))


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
    # load_session 读到失效令牌也会删除，和保存、退出走同一把账号锁。
    with _session_lock(user):
        with LOCK:
            if gen0 != SESS.get("gen") or SESS.get("cli") is not None:
                return
        got = P.load_session(url, user)
    if got:
        state_dir = str(F.state_dir())
        with LOCK:
            if SESS["cli"] is None and int(SESS.get("gen") or 0) == gen0 and not _is_mem_manual_logout(state_dir):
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
    def f(d):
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
    rl = ps.get("relogin") if isinstance(ps.get("relogin"), dict) else {}
    state_dir = str(F.state_dir())
    with LOCK:
        cli, at, mem_manual_out = SESS["cli"], SESS["at"], _is_mem_manual_logout(state_dir)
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
            "next_retry_at": round(float(bo_next)),
            "last_error": bo_raw.get("last_error"),
            "at": bo_raw.get("at"),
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
        "cooldown_until": round(float(cool_until)) if in_cool else None,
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
    """从平台作业角色列表（workTaskRoleVOList / cli.roles 返回）汇总正整数 gpuTotal 总卡数；无合法正整数时返回 None。"""
    vals = [g for role in (roles or []) if isinstance(role, dict) and (g := FB._pos_gpus(role.get("gpuTotal"))) is not None]
    return sum(vals) if vals else None


def from_detail(d: dict) -> dict:
    """作业详情（Json 文件，或 getWorkTaskInfo 的返回）→ 开机参数里的字段。
    多 role 作业存在正整数 gpuTotal 时汇总为总卡数，单 role 行为完全兼容原语义。"""
    roles = [x for x in (d.get("workTaskRoleVOList") or []) if isinstance(x, dict)]
    r = roles[0] if roles else {}
    pm = r.get("portMap") or {}
    if isinstance(pm, str):
        try:
            pm = json.loads(pm)
        except ValueError:
            pm = {}
    multi_gpu = _roles_gpu_total(roles) if len(roles) > 1 else None
    gpu = multi_gpu if multi_gpu is not None else r.get("gpuTotal")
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

    def f(b):
        e = b.setdefault(sid, {})
        if _unresolved(e) and not e.get("dropped"):
            raise P.PlatformError(_pending_notice(e["pending_submit"]))
        if drop_pending(e):
            raise P.PlatformError("登记仍在删除中，不能导入")
        if e.pop("dropped", None):
            _reset_registration(e)
        e.update(d, holder=s["holder"], job=s.get("job") or s["holder"], src="网页 Json 文件", t=round(t))
        return e
    return _edit_boot(f)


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
    - A 类确定性错误（False）：AuthError、明确业务/账号拒绝 Refused（非验证码过期/空值）、HTTP 4xx 与其余未知 PlatformError → 立即永久硬熔断；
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

    def f(d):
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
    log_events([{"kind": "login", "who": who, "msg": f"平台自动续登已熔断：{why}"}])
    return True


def _record_relogin_backoff(why: str, *, t: float | None = None, who: str | None = None,
                            expect_gen: int | None = None, advance: bool = True) -> dict | None:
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

    def f(d):
        nonlocal aborted, escalated
        if expect_gen is not None:
            with LOCK:
                if int(SESS.get("gen") or 0) != expect_gen:
                    aborted = True
                    return
        rl = d.setdefault("relogin", {})
        if not advance:
            state_dir = str(F.state_dir())
            with LOCK:
                mem_out = _is_mem_manual_logout(state_dir)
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
            err_msg = f"瞬态故障连续自动重试 {len(RELOGIN_BACKOFF_DELAYS)} 次仍失败（{why}），已升级熔断暂停自动续登"
            rl.update(tripped=True, tripped_at=now, tripped_why=err_msg, tripped_kind="backoff_exhausted", manual_logout=False)
            for k in ("backoff", "cooldown_until", "cooldown_why"):
                rl.pop(k, None)
            res.update(state="tripped", kind="backoff_exhausted", error=err_msg, at=now)
            return
        delay_s = RELOGIN_BACKOFF_DELAYS[min(new_n, len(RELOGIN_BACKOFF_DELAYS)) - 1]
        next_at = now + delay_s
        if not advance and prev_n > 0 and prev.get("next_retry_at") and float(prev["next_retry_at"]) > now:
            next_at = round(float(prev["next_retry_at"]))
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
        log_events([{"kind": "login", "who": who, "msg": f"平台自动续登已熔断：{res['error']}"}])
    else:
        log_events([{"kind": "login", "who": who,
                     "msg": f"平台自动续登遇瞬态故障，进入退避自愈（第 {res['attempts']}/{res['max_attempts']} 次，下次重试 {fmt_time(res['next_retry_at'])}）：{why}"}])
    return res


def _session_lock(user):
    with LOCK:
        return _SESSION_LOCKS.setdefault(user, threading.Lock())


def _persist_session(user, gen, cli=None, at=None):
    """旧注销即使排在新登录之后，也不能删除新会话。钥匙串读写不占内存锁。"""
    with _session_lock(user):
        with LOCK:
            if SESS.get("gen") != gen or SESS.get("cli") is not cli:
                return False
        if cli is None:
            P.drop_session(user)
        else:
            P.save_session(cli, user, at)
        return True


def _check_session(gen, cli):
    with LOCK:
        if gen != int(SESS.get("gen") or 0) or cli is not SESS.get("cli"):
            raise P.PlatformError("平台会话已退出或变更，已中止后续操作")


def _login_post(cli, user, pw, code, gen, previous):
    def before_post():
        LS.need("登录平台")
        _check_session(gen, previous)

    before_post()
    # 真实客户端在取公钥、加密之后再核一次。仅注入的三参数登录器沿用调用前检查。
    if "before_post" in inspect.signature(cli.login).parameters:
        cli.login(user, pw, code, before_post=before_post)
    else:
        cli.login(user, pw, code)


def _auto_login(cfg: dict, *, reason: str, trigger: str = "auto", password=P.password,
                client_factory=None, account: str | None = None, t: float | None = None,
                clear_guard: bool = False, _claimed: bool = False,
                expect_gen: int | None = None) -> P.Client:
    """全站唯一的 SCM 平台无感自动登录实现（#917/#934）：
    - 复用 platform.password 与 platform.save_session，不新增凭据配置，原文绝不落盘/打印/进 URL；
    - 与 start() / probe_session() / refresh_pools() 共用非阻塞平台占位，取得后二次核对 op().active 防单会话互顶；
    - 发起状态检查与网络请求前先在 LOCK 内捕获会话世代 gen0（支持上层透传 expect_gen），发布结果或落盘失败状态前均在 LOCK 内做 CAS 校验：若期间发生手动退出（logout(manual=True)）或会话变更，立即丢弃结果绝不覆写；
    - 先核对密码存在再建连接，无密码零平台请求直接熔断；失败按 _classify_relogin_error 二分：A 类确定性错误立即永久硬熔断，B 类瞬态故障按 1h → 2h → 4h 最多自动重试 3 次，全败升级硬熔断。"""
    with nullcontext(True) if _claimed else _platform_slot() as claimed:
        if not claimed:
            raise TransientBusyError("正在自动登录平台，请稍候重试")
        if trigger in ("auto", "manual") and (op().get("active") or DP.restarting()):
            raise TransientBusyError("正在操作平台，跳过续登" if trigger == "auto" else "正在操作平台，等它做完")
        now = UT.now() if t is None else t
        _restore()
        state_dir = str(F.state_dir())
        with LOCK:
            cur_gen = int(SESS.get("gen") or 0)
            if expect_gen is not None and cur_gen != expect_gen:
                raise P.PlatformError("登录期间会话已退出或变更，已放弃写入")
            if trigger == "auto" and _is_mem_manual_logout(state_dir):
                raise P.PlatformError("已手动退出平台登录，跳过自动续登")
            gen0, previous = cur_gen, SESS.get("cli")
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
            LS.need("获取平台验证码")
            code = cli.captcha()
            _login_post(cli, user, pw, code, gen0, previous)
        except (P.PlatformError, OSError, http.client.HTTPException) as x:
            is_trans, err_kind = _classify_relogin_error(x)
            if is_trans:
                auto_en = bool(cfg.get("auto_relogin", True))
                if trigger == "auto":
                    _record_relogin_backoff(str(x), t=now, who=account, expect_gen=gen0, advance=True)
                elif auto_en and not cur_sess_ok and sess_chk["relogin_state"] not in ("tripped", "manual_logout", "cooldown"):
                    _record_relogin_backoff(str(x), t=now, who=account, expect_gen=gen0, advance=False)
            else:
                _trip_relogin(str(x), kind=err_kind, t=now, who=account, expect_gen=gen0)
            raise
        until = P.token_exp(cli.token, now)
        if until is not None and until - now <= 600:
            err = "平台登录返回的令牌已过期或有效期异常过短，已熔断暂停自动续登"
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
        if not _persist_session(user, new_gen, cli, at):
            raise P.PlatformError("登录期间会话已退出或变更，已放弃写入")

        aborted_disk = False

        def upd(d):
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
    manual_dir = str(F.state_dir()) if manual else None
    with LOCK:
        cur = SESS.get("cli")
        if expect_cli is not None:
            if cur is not expect_cli or getattr(cur, "token", None) != getattr(expect_cli, "token", None):
                return False
        user, was = SESS.get("user"), cur is not None
        new_gen = int(SESS.get("gen") or 0) + 1
        SESS.update(cli=None, at=None, tried=True, gen=new_gen, manual_out_dir=manual_dir)
    if not user and manual:
        try:
            _, user = platform_conf(F.conf() or {})
        except (P.PlatformError, C.ConfigError):
            user = None
    if user:
        _persist_session(user, new_gen)
    at = round(UT.now() if t is None else t)
    if mark_expired:
        kind = lost_kind or "kicked"
        def upd(d):
            with LOCK:
                if int(SESS.get("gen") or 0) != new_gen:
                    return
            d.update(lost_at=at, lost_why=lost_why or why, lost_kind=kind, probe_err=None)
            d.setdefault("relogin", {})["manual_logout"] = False
        F.edit_state("session_probe.json", upd)
    else:
        def upd(d):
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


def reconnect(cfg: dict, *, password=P.password, client_factory=None, account: str | None = None, t: float | None = None) -> dict:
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
        return ["登录", "校验克隆配置"] + [f"{names[i]}：{n}" for i in ids for n in (RENEW_EACH[1], tail[i])]
    if kind == "ka":
        return [f"{names[i]}：{tail[i]}" for i in ids]
    if kind == "borrow":
        from .borrow import BEGIN_STEPS           # borrow 在上层 import 本模块（busy、_probe），这里只能延迟 import
        return list(BEGIN_STEPS)
    if kind in ("off", "swap", "move", "open"):
        old, new = (names[ids[0]] if ids else None), person or (names[ids[0]] if ids else None)
        out = ["登录", "核对"]
        if kind != "open":
            out += [f"{old}：停止作业"]
        if kind != "off":
            out += [f"{new}：提交新作业、等运行", f"{new}：等 ssh、开保活"]
        return out
    return SYNC_STEPS


def _check_hosted_fleet(cfg: dict, ids, kind: str) -> None:
    """源自 [[fleet.servers]] 且已登记为常驻 [[hosts]] 的服务器，关机/换人/换节点前须先移出算力池并撤回常驻登记（#434、#901）。"""
    if kind not in ("off", "swap", "move") or not ids:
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
        raw_pools = raw.get("pools") if isinstance(raw.get("pools"), dict) else {}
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


def _check_start(kind: str, cfg: dict, ids: list[str], kw: dict) -> None:
    """开始前的本地检查（不连平台）：选的服务器、人、池、规格。续租、开保活、关机、换人、换节点也可以选自用主机。"""
    if kind == "sync":
        return
    if kind == "open" and ids:
        raise P.PlatformError(FB.OPEN_POOL_ONLY)
    known = {x["id"] for x in FB.slots(cfg)}
    if any(i not in known for i in ids) or (not ids and kind != "open"):
        raise P.PlatformError(f"要选组内服务器里有的服务器：{ids}")
    if kind not in ("borrow", "renew", "recover"):    # 借来在用的：关机、换人、换节点、开保活都会动到自己的 worker 与借用状态，先还；续租与自动拉起允许保持借用
        lent = [s["id"] for s in cfg["servers"] if s["id"] in ids and F.borrowed(s)]
        if lent:
            raise P.PlatformError(f"{'、'.join(lent)} 正借来在用：先在它的「借用」里还掉（若已被平台停掉连不上，先点「与平台核对」，确认作业不在运行后会自动归还），再{OP_NAMES[kind]}")
    _check_hosted_fleet(cfg, ids, kind)
    if kind in ("off", "swap", "move", "open", "recover") and len(ids) > 1:
        raise P.PlatformError("关机、换人、换节点、开机与自动拉起一次一台")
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
        if p and holder and p != holder:
            raise P.PlatformError("换节点不换使用人：要同时换人请用「换人」")
        kw.pop("person", None)
    if kind in ("swap", "open"):
        kw["person"] = str(kw.get("person") or "").strip() or None
        if not kw["person"] and not ids:
            raise P.PlatformError("开新的要选人")
        if kw["person"] and not P.NAME_RE.match(kw["person"]):
            raise P.PlatformError(f"使用人的名字也是平台作业名：只能用字母、数字、_ ~ -，最多 32 个：{kw['person']}")


def start(kind: str, cfg: dict, ids: list[str] | None = None, *, account: str | None = None, **kw) -> None:
    """开始一次平台操作（#917 起无需前端传验证码）：
    已登录且令牌有效时沿用当前会话；无有效会话时由后台线程第一步自动完成一次无感登录。
    ids：要动的服务器（关机、换人、换节点、开机、自动拉起一次一台）。开保活与借用不碰平台，不用登录。"""
    if kind not in (*KINDS, "borrow", "recover"):
        raise P.PlatformError(f"没有这种操作：{kind}")
    if not LS.primary():                          # 备用的看板服务不做平台操作、不登录平台（#163；同一账号只保留一个登录）
        raise P.PlatformError(f"{OP_NAMES.get(kind, kind)}没做：{LS.text()}")
    ids = list(dict.fromkeys(ids or []))
    _check_start(kind, cfg, ids, kw)
    _restore()
    needs_plat = kind not in ("ka", "borrow")
    if needs_plat:                                # 需要访问平台的操作：先核配置
        platform_conf(cfg)
    steps = steps_of(kind, cfg, ids, kw.get("person"))
    sl = {x["id"]: x for x in [*cfg["servers"], *FB.slots(cfg)]}
    what = "、".join(f"{sl[i]['holder']} {i}" if i in sl else i for i in ids) or kw.get("pool")
    spec_label = None
    if kind in ("swap", "open") and kw.get("person"):
        what = f"{what} → {kw['person']}"
        if kind == "open" and kw.get("gpus") and kw["gpus"] > 1:
            what = f"{what}（{kw['gpus']} 卡）"
    elif kind == "move" and kw.get("spec"):
        pl = sl[ids[0]]["pool"] if ids and ids[0] in sl else None
        spec_label = FB.spec_name(FB.pool_specs(pl), kw["spec"]) if pl else kw["spec"]
        what = f"{what} → {spec_label}"

    fn = {"sync": run_sync, "renew": run_renew, "ka": run_ka, "off": run_swap, "swap": run_swap, "move": run_swap, "open": run_swap, "borrow": run_borrow, "recover": run_recover}[kind]
    if kind != "sync":
        kw["ids"] = ids
    if fn is run_sync:
        kw["account"] = account
    if fn is run_swap:
        kw.update(kind=kind, account=account)
    if fn is run_borrow:
        kw["account"] = account
    who = kw.get("person") or (sl[ids[0]]["holder"] if kind == "move" and ids and ids[0] in sl else None)

    # 先交接给 op.json。此后其它平台入口即使抢到空位，也会因 active 让路。
    th = None
    try:
        with _platform_slot() if needs_plat else nullcontext(True) as claimed:
            if not claimed:
                raise TransientBusyError("正在自动续登平台，请稍候重试")
            now = UT.now()
            cli, gen = _current_client(now) if needs_plat else (None, None)
            if (kw.get("auto_mode") or kind == "recover") and cli is None:
                raise TransientBusyError("平台会话已失效或已退出，本轮自动运维暂缓")
            r = _Run(kw.get("pace", 0 if not needs_plat else 3), gen=gen, op_id=uuid.uuid4().hex)
            th = threading.Thread(target=_run_reserved, args=(kind, fn, cfg, r, kw), name=f"fleet-{kind}", daemon=True)

            def init(st):
                if st.get("active") and _live(st):
                    raise TransientBusyError("正在操作，等它做完")
                if DP.restarting():  # 与 deploy._claim 在同一个 op.json 文件锁内判定
                    raise TransientBusyError("看板服务马上要重启（刚部署了新代码），等它起来再做")
                with LOCK:
                    _STARTING.add(th)
                st.clear()
                st.update(op_id=r.op_id, kind=kind, t0=round(now), active=True, error=None, pid=os.getpid(), ids=ids, what=what,
                          person=who, pool=kw.get("pool"), spec=kw.get("spec"), spec_name=spec_label, gpus=kw.get("gpus"),
                          auto_mode=kw.get("auto_mode"),
                          servers={i: {} for i in ids}, steps=[{"name": n, "state": "wait", "note": None} for n in steps])
                return st
            record = F.edit_state("op.json", init)
        try:
            _op_event("op_start", record, "")
            th.start()
        except Exception as exc:
            r.fail(exc)
            raise
    finally:
        with LOCK:
            _STARTING.discard(th)


def _withdraw_auto(cfg, kw):
    """只撤回本次未执行的期次或掉线事件，不动新一期的记录。"""
    mode, end = kw.get("auto_mode"), kw.get("auto_end")
    for sid in kw.get("ids", ()):
        if not mode:
            _unmark_recover_try(sid, kw.get("down_since"))
            continue
        _unmark_auto_try(sid, end, mode)
        if mode != "gentle" or not end or UT.now() >= end - R.drain_margin_s(cfg) or not LS.primary():
            continue
        try:
            slot = next((x for x in FB.slots(cfg) if x["id"] == sid), None)
            hid = C.fleet_host_id(slot) or sid
            cur = R.state()["res"].get(hid) or {}
            if slot and C.is_scm_slot(slot) and _same_period(cur.get("end"), end):
                R.unlock_idle_drain(hid, end, ovr=kw.get("ovr") or R._ovr)
        except Exception as exc:
            log(f"取消自动续租时撤销排空失败：{type(exc).__name__}")


def _run_reserved(kind, fn, cfg, r, kw):
    """取得操作权之后重读会话和自动决策。状态变化只取消，不记失败。"""
    auto = kw.get("auto_mode") or kind == "recover"
    cli = None
    try:
        if r.gen is not None:
            cli, current_gen = _current_client(UT.now())
            if r.gen != current_gen or (cli is None and auto):
                if auto:
                    _withdraw_auto(cfg, kw)
                raise TransientBusyError("平台会话已失效或已退出，本轮操作暂缓")
        if auto:
            expected = kw.pop("_decision", None)
            r.recheck = lambda: _revalidate_auto(cfg, kw, expected)
            cfg = r.recheck()
        fn(cfg, cli, _run=r, **kw)
    except _AutoCancelled as exc:
        if auto:
            _withdraw_auto(cfg, kw)
            r.done(f"已取消：{exc}")
        else:
            r.fail(exc)
    except Exception as exc:
        r.fail(exc)


def dismiss() -> None:
    """收起上一次操作的结果；线程已经没了的（op() 会先标成停下）也能收。"""
    op()
    F.edit_state("op.json", lambda st: st.clear() if not st.get("active") else None)


class _OperationChanged(Exception):
    """中止 edit_state，连原文件也不重写。"""


def _edit_op(op_id, update):
    """在同一次文件更新里核操作归属，终结或被替换的线程不能再写进度。"""
    def guarded(st):
        if st.get("op_id") != op_id or (op_id is not None and not st.get("active")):
            raise _OperationChanged
        update(st)
        return st
    try:
        return F.edit_state("op.json", guarded)
    except _OperationChanged:
        return None


def _notify_op(lines, *, cat: str, to=None):
    try:
        if cat == "host_lease":
            notify(lines, to=to, cat="host_lease")
        elif cat == "fleet_ops":
            notify(lines, to=to, cat="fleet_ops")
        else:
            raise ValueError(f"unsupported notify cat: {cat!r}")
    except Exception as exc:
        log(f"平台操作通知失败：{type(exc).__name__}")


class _Run:
    """一次操作持有占位编号、登录世代与核对证据。出错后停在当前步骤，不自动重试。"""

    def __init__(self, pace: float, *, gen=None, op_id=None):
        self.gen, self.op_id = gen, op_id
        self.user = None
        self.verified = {}
        self.recheck = None
        self.i = 0
        self.pace = pace
        self.cli: P.Client | None = None

    def check(self, what, cli=None):
        LS.need(what)
        if self.gen is not None:
            _check_session(self.gen, self.cli if cli is None else cli)

    def remote(self, fn):
        """等待重连或多步善后时，每次真正远端调用都核主和会话。"""
        def checked(*args, **kwargs):
            self.check("远端善后")
            return fn(*args, **kwargs)
        return checked

    def human(self):
        if self.pace:
            time.sleep(self.pace * (0.7 + random.random()))

    def mark(self, s: str, note: str | None = None, **flags):
        def f(st):
            if self.i < len(st["steps"]):
                st["steps"][self.i].update(state=s, note=note)
            st.update(flags)
        return _edit_op(self.op_id, f)

    def step(self, note: str | None = None, **flags):
        self.mark("ok", note, **flags)
        self.i += 1
        self.mark("run")

    def fail(self, x: Exception, server: str | None = None):
        """停在这一步；server 是这几台此刻状态的说明（写给人看，也进记录）。"""
        st = self.mark("err", str(x), active=False, error=str(x), server=server)
        if st is None:
            return
        if isinstance(x, P.AuthError) and self.cli is not None:
            logout(f"平台登录失效，已退出：{x}", mark_expired=True, lost_why=str(x), expect_cli=self.cli)
        steps = st.get("steps") or []
        _op_event("op_fail", st, f"停在「{steps[self.i]['name'] if self.i < len(steps) else '?'}」：{x}{f'。{server}' if server else ''}")

    def done(self, note: str | None = None):
        st = self.mark("ok", note, active=False, done=round(UT.now()))
        if st is not None:
            _op_event("op_done", st, f"完成{f'：{note}' if note else ''}")


def login(r: _Run, cli: P.Client | None, cfg: dict, password=P.password,
          client_factory=None, account: str | None = None) -> P.Client:
    """平台操作第一步：有可用会话直接沿用，否则调用唯一 _auto_login 按需无感登录一次。"""
    r.mark("run")
    LS.need("平台操作")
    boot()
    _, r.user = platform_conf(cfg)
    if cli is not None:
        r.cli = cli
        r.check("沿用当前登录")
        with LOCK:
            if cli is SESS.get("cli") and SESS.get("user") and SESS["user"] != r.user:
                raise P.PlatformError("平台账号已变更，请先重新登录")
            at = SESS.get("at") if cli is SESS.get("cli") else None
        r.step(f"沿用 {fmt_time(at, date=False)} 的登录" if at else "沿用当前登录")
        return cli
    cli = _auto_login(cfg, reason="op", trigger="op", password=password,
                      client_factory=client_factory, account=account, clear_guard=True, _claimed=True, expect_gen=r.gen)
    r.cli = cli
    if r.gen is not None:
        r.gen += 1
    r.check("沿用新登录")
    r.step(f"自动登录 {r.user}")
    return cli


def _running(j: dict) -> bool:
    return int(j.get("runningCount") or 0) >= 1


def _raw_status(d: dict) -> str:
    """提取作业行或角色对象的原始状态值（兼容整数 0，避免把 0 当 falsy 跳过）。"""
    for k in ("status", "taskStatus"):
        v = d.get(k)
        if v is not None and not isinstance(v, bool):
            s = str(v).strip()
            if s:
                return s
    return ""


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
    return _raw_status(j).lower() in _ACTIVE_STATUS


SYNC_GRACE_S = 300               # 平台核对时刻允许早于 link_step 首次连不上时刻这么多秒（作业刚停用户就点核对、看板随后首次探失败）


def job_stopped(sid: str, *, after: float | None = None, down_since: float | None = None, plat: dict | None = None) -> tuple[bool, float | None]:
    """最近一次与平台核对（platform.json）是否确认 sid 的作业不在运行（不含端口映射不对）。
    after：至少在这个时刻之后核对过（借用取 borrow_since）；down_since：本次掉线首次连不上的时刻（核对不早于它前 SYNC_GRACE_S 秒）。
    返回 (是否确认不在运行, 核对时刻)。"""
    plat = platform_state() if plat is None else plat
    pt = plat.get("t")
    if not pt or sid not in (plat.get("stopped") or ()):
        return False, None
    if after is not None and pt < after:
        return False, None
    if down_since is not None and pt < down_since - SYNC_GRACE_S:
        return False, None
    return True, pt


def _clear_stopped(sid: str) -> None:
    """这台新作业已起，或登记已删（_forget_id）：上次平台核对留下的这台的结论作废——从 stopped 里去掉，
    issues 里按“某人（id）：”写的这台的提示也去掉，免得旧核对残留误导（#640）。"""
    if not F.state_file("platform.json").exists():
        return
    tag = f"（{sid}）："

    def upd(d):
        if sid in (d.get("stopped") or ()):
            d["stopped"] = [x for x in d["stopped"] if x != sid]
        if any(tag in m for m in d.get("issues") or ()):
            d["issues"] = [m for m in d["issues"] if tag not in m]
    F.edit_state("platform.json", upd)


def _same_jobs(rows, name, pool):
    return [j for j in rows if j.get("taskName") == name and j.get("poolName") == pool]


def _find_job(cli: P.Client, jobs: list[dict], s: dict, human) -> tuple[dict | None, list[dict], str | None, bool]:
    """平台上这一台运行中的作业：作业名（s["job"]）、资源池对、端口 22→port。返回 (作业, 角色, 对不上的原因, 作业是否确实不在运行)。
    第一页里没有就按名字查一次（像在网页上搜名字）。"""
    def cands(js):
        return [j for j in _same_jobs(js, s["job"], s["pool"]) if _running(j)]
    cs = cands(jobs)
    if not cs:
        human()
        LS.need("查找平台作业")
        cs = cands(cli.jobs(s["job"]))
    if not cs:
        return None, [], f"平台上没有运行中的 {s['job']}（{s['pool']}）", True
    for j in cs:
        human()
        LS.need("核对平台作业端口")
        roles = cli.roles(j["id"])
        if P.roles_port_ok(roles, s["port"]):
            return j, roles, None, False
    return None, [], f"运行中的 {s['job']} 端口映射都不是 22→{s['port']}", False


def find_job(cli: P.Client, jobs: list[dict], s: dict, human) -> tuple[dict | None, list[dict], str | None]:
    """平台上这一台运行中的作业：作业名（s["job"]）、资源池对、端口 22→port。返回 (作业, 角色, 对不上的原因)。"""
    return _find_job(cli, jobs, s, human)[:3]


def _job_gpus(j: dict | None, *, detail: dict | None = None, boot_rec: dict | None = None,
              state_rec: dict | None = None, host: dict | None = None, cached_gpu=None,
              default: int | None = 1) -> int | None:
    """平台运行中作业占用 GPU 卡数的唯一实现（reconcile / _quota / _enforce_pool_quota 共用，#903）：
    1) 优先取本次详情 detail["gpu"]（from_detail 或 _unlisted_ports 刚读回的 gpuTotal 汇总）；
    2) 其次取作业行自身携带的正整数 gpuTotal / allocatedQuantity / gpu；
    3) 其次复用 fleetboot.server_gpus(default=None)（实时采集 sample/新鲜 host.gpus → boot.json clone 汇总/gpu → 历史样本/快照）；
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
    if state_rec is not None or host is not None or boot_rec is not None:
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
    plat_gpu: dict[str, int] = {}
    for row in (platform_state().get("running") or []):
        if isinstance(row, dict) and row.get("id"):
            g = FB._pos_gpus(row.get("gpu"))
            if g is not None:
                plat_gpu[str(row["id"])] = g
    return {"boots": boots, "sts": sts, "hosts": hosts_by_id, "host_id_by_sid": host_id_by_sid,
            "by_jid": by_jid, "by_name_pool": by_name_pool, "plat_gpu": plat_gpu}


def reconcile(cfg: dict, sl: list[dict], running: list[dict], found: dict[str, tuple[dict, dict]], old: dict, own: dict,
              unlisted_meta: dict[str, dict] | None = None) -> dict:
    """与平台核对的比对（纯函数，不连平台）。running：平台上运行中的作业；found：各台（sl 里的）找到的作业与详情 {id: (作业, from_detail 的字段)}；
    old：核对前本机的开机参数（boot.json）；own：自用主机的平台作业名 → 主机 id；
    unlisted_meta：可选 {job_id: {...}}，仅对未登记自有作业附带只读详情与默认纳管元数据（#890）。
    返回 changes [(id, 规格变了的说明)]（镜像、CPU、内存、硬盘、IP 与上次存的不同）、rows（平台上运行中的作业，带登记到的 sid，
    自用主机写“自用 <id>”，没登记的 None）、pools（各池运行中 GPU 卡数）、public（公用池 GPU 卡数）、issues（没登记的作业、公用池超全组上限）。"""
    changes = []
    for s in sl:
        if s["id"] not in found:
            continue
        d, o = found[s["id"]][1], old.get(s["id"]) or {}
        for k, name in (("image", "镜像"), ("cpu", "CPU"), ("memory", "内存"), ("disk", "硬盘"), ("ip", "IP")):
            if o.get(k) is not None and d.get(k) is not None and o[k] != d[k]:
                changes.append((s["id"], f"{s['holder']}（{s['id']}）的{name}由 {o[k]} 变为 {d[k]}"))
    mine = {s["id"] for s in sl if s.get("mine")}
    by_id = {j.get("id"): (f"自用 {sid}" if sid in mine else sid) for sid, (j, _) in found.items()}
    raw_sid_by_jid = {j.get("id"): sid for sid, (j, _) in found.items()}
    meta_map = unlisted_meta or {}
    rows, pools, issues = [], {}, []
    for j in running:
        jid = j.get("id")
        sid = by_id.get(jid) or (f"自用 {own[j.get('taskName')]}" if j.get("taskName") in own else None)
        raw_sid = raw_sid_by_jid.get(jid) or (own.get(j.get("taskName")) if j.get("taskName") in own else None)
        row = {"id": jid, "name": j.get("taskName"), "pool": j.get("poolName"), "created": j.get("createTime"),
               "left": j.get("unusedTime"), "sid": sid}
        if sid is None:
            extra = meta_map.get(jid) or {}
            for k, v in extra.items():
                if k not in row and v is not None:
                    row[k] = v
            if "platform_user" not in row and (pu := FB.job_platform_user(j)):
                row["platform_user"] = pu
            if "platform_user_id" not in row and (puid := FB.job_platform_user_id(j)):
                row["platform_user_id"] = puid
        detail = found[raw_sid][1] if raw_sid in found else (meta_map.get(jid) if sid is None else None)
        boot_rec = old.get(raw_sid) if raw_sid else None
        jg_known = _job_gpus(j, detail=detail, boot_rec=boot_rec, default=None)
        if jg_known is not None and row.get("gpu") is None:
            row["gpu"] = jg_known
        rows.append(row)
        jg = jg_known or 1
        pools[j.get("poolName")] = pools.get(j.get("poolName"), 0) + jg
        if sid is None:
            issues.append(f"平台上运行中、看板没登记：{j.get('taskName')}（{j.get('poolName')}，{_created(j)} 创建）")
    pub = sum(n for p, n in pools.items() if p not in cfg["private_pools"])
    if cfg.get("public_max") is not None and pub > cfg["public_max"]:
        issues.append(f"公用池运行中 {pub} 卡，超过全组上限 {cfg['public_max']} 卡")
    return {"changes": changes, "rows": rows, "pools": pools, "public": pub, "issues": issues}


def _sync_clones(r, cli, sl, found, issues, t):
    """仅为还没存入克隆的作业补配置。已核验的待确认提交直接沿用核验结果。"""
    cloned, boots = 0, boot()
    for s in sl:
        j, e = (found.get(s["id"]) or (None,))[0], boots.get(s["id"]) or {}
        if j is None or (e.get("clone") and e.get("clone_job") == j.get("id")):
            continue
        r.human()
        r.check("核对克隆配置")
        c = cli.clone(j["id"])
        if (c or {}).get("taskName") != s["job"] or not P.clone_port_ok(c, s["port"]):
            issues.append(f"{s['holder']}（{s['id']}）：克隆出的配置对不上（作业名 {(c or {}).get('taskName')}，端口要 22→{s['port']}），没存")
            continue
        _edit_boot(lambda b, s=s, c=c, j=j: b[s["id"]].update(clone=c, clone_job=j.get("id"), clone_t=round(t)))
        cloned += 1
    r.step(f"新存 {cloned} 份" if cloned else "都已有，没再克隆")


def _sync_job(r, cli, jobs, s, e):
    if e.get("pending_submit"):
        return _resume_submit(r, cli, jobs, s, e, unfiltered=True)
    return _find_job(cli, jobs, s, r.human)


def run_sync(cfg: dict, cli: P.Client | None, password=P.password, pace: float = 3, t: float | None = None,
             account: str | None = None, client_factory=None, _run=None, *, forget_fn=None) -> None:
    r = _run or _Run(pace)
    try:
        url, user = platform_conf(cfg)
        cli = login(r, cli, cfg, password=password, client_factory=client_factory, account=account)
        r.human()
        LS.need("核对平台作业")
        jobs = cli.jobs()
        running = [j for j in jobs if _running(j)]
        r.step(f"第一页 {len(jobs)} 条，运行中 {len(running)} 个")
        t = time.time() if t is None else t
        issues, found, stopped = [], {}, []
        sl = FB.slots(cfg)
        old = _ready_boot(s["id"] for s in sl)                 # 组内服务器加自用主机（自用的克隆配置给“我”开新的时用）
        for s in sl:
            r.check("逐台核对")
            e = old.get(s["id"]) or {}
            j, roles, why, is_stopped = _sync_job(r, cli, jobs, s, e)
            if j is None:
                issues.append(f"{s['holder']}（{s['id']}）：{why}")
                if is_stopped:
                    stopped.append(s["id"])
                continue
            d = from_detail({"workTaskRoleVOList": roles, "poolName": j.get("poolName"), "createTime": j.get("createTime")})
            found[s["id"]] = (j, d)
            if j not in running:
                running.append(j)

            if e.get("pending_submit"):
                _record_running(r, s, j, "平台核对", t, forget_fn, detail=d)
                continue

            def upd(b, s=s, j=j, d=d):
                e = b.setdefault(s["id"], {})
                if e.get("clone") and (e.get("clone_job") != j.get("id")
                                       or (j.get("poolName") and e.get("pool") and e.get("pool") != j.get("poolName"))):
                    for k in ("clone", "clone_job", "clone_t"):
                        e.pop(k, None)
                e.update(d, holder=s["holder"], job=j.get("taskName"), job_id=j.get("id"), src="平台核对", t=round(t))
            _edit_boot(upd)
        r.step(f"对上 {len(found)} / {len(sl)} 台")
        _sync_clones(r, cli, sl, found, issues, t)
        r.check("核对平台资源池")
        try:
            info = FB.read_pools(cli, cfg, r.human, t)
            r.step(f"{len(info['pools'])} 个池、{len(info['volumes'])} 个存储卷、{sum(len(v) for v in info['images'].values())} 个镜像标签")
        except P.AuthError:
            raise
        except Exception as x:  # noqa: BLE001 — 只读的附带信息，没读成不耽误核对
            issues.append(f"读资源池与镜像没成功：{x}")
            r.step(f"没读成：{x}")
        own = {h.get("platform_job"): h["id"] for h in active_hosts() if h.get("platform_job")}
        unlisted_meta: dict[str, dict] = {}
        found_ids = {j.get("id") for j, _ in found.values()}
        own_cands = FB.own_candidate_people(cfg, account)
        all_ppl = FB.known_people_names(cfg)
        all_hs = C.all_hosts()
        fleet_ids = {str(s["id"]) for s in cfg.get("servers") or []}
        host_ids = {str(h["id"]) for h in all_hs}
        cli_uid = FB.norm_platform_uid(getattr(cli, "user_id", None))
        for j in running:
            jid = j.get("id")
            if jid in found_ids or j.get("taskName") in own:
                continue
            row_user = FB.job_platform_user(j)
            row_uid = FB.job_platform_user_id(j)
            is_other, deny_why = FB.platform_owner_check(row_user, row_uid, plat_user=user, plat_uid=cli_uid)
            if deny_why:
                m: dict = {}
                if is_other:
                    m["other_account"] = True
                if row_user:
                    m["platform_user"] = row_user
                if row_uid:
                    m["platform_user_id"] = row_uid
                if m:
                    unlisted_meta[jid] = m
                continue
            matched_owner = next((p for p in own_cands if FB.own_scm_job(j.get("taskName"), p, all_ppl)), None)
            if not matched_owner:
                continue
            meta: dict = {"owner": matched_owner}
            if row_user:
                meta["platform_user"] = row_user
            if row_uid:
                meta["platform_user_id"] = row_uid
            try:
                r.human()
                roles = cli.roles(jid)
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
                suggested = restore or auto_id
                for k, v in (("ip", ip), ("ssh", ssh), ("port", port), ("gpu", d.get("gpu")), ("image", d.get("image")),
                             ("cpu", d.get("cpu")), ("memory", d.get("memory")), ("disk", d.get("disk")),
                             ("suggested_id", suggested), ("restore_id", restore)):
                    if v is not None:
                        meta[k] = v
            except P.AuthError:
                raise
            except Exception as x:  # noqa: BLE001 — 单条自有未登记作业详情失败不阻断核对
                issues.append(f"读取未登记作业 {j.get('taskName')} 详情没成功：{x}")
            unlisted_meta[jid] = meta
        rec = reconcile(cfg, sl, running, found, old, own, unlisted_meta=unlisted_meta)
        issues += rec["issues"]
        res = {"t": round(t), "user": user, **({"user_id": cli_uid} if cli_uid else {}),
               "running": rec["rows"], "stopped": stopped, "issues": issues, "changes": [m for _, m in rec["changes"]]}
        F.state_dir().mkdir(parents=True, exist_ok=True)
        save_json(F.state_file("platform.json"), res)
        for sid, m in rec["changes"]:
            F._event("boot", sid, m, t)
        r.done(f"{len(issues)} 处对不上" if issues else "都对得上")
    except Exception as x:  # noqa: BLE001 — 停在出错的那一步，页面显示原因
        r.fail(x)


def _clear_mine_overrides(hid: str, mine_h: dict, *, borrow_only: bool, ovr_fn=clear_overrides,
                          ovr_run=None) -> tuple[bool, str]:
    """纳管或接成自用主机时清理共享盘 hosts/<hid>/overrides.json 遗留借用指令（优先同盘在用主机代办，失败回退目标机自身，异常不抛错）。"""
    home = mine_h["worker_home"]
    for kw in ({"skip": {hid}}, {"target": mine_h}):
        try:
            ok, msg = ovr_fn(hid, home=home, borrow_only=borrow_only, ssh_fn=ovr_run, **kw)
        except Exception as x:  # noqa: BLE001 — 远端清理异常不阻断已落盘的自用主机登记
            ok, msg = False, str(x)
        if ok:
            return True, msg
    return False, msg


def adopt_unlisted(job_id: str, account: str, *, host_id: str | None = None, label: str | None = None,
                   cfg: dict | None = None, client=None, forget_fn=None, clear_ovr=None, ssh_fn=None,
                   t: float | None = None) -> dict:
    """将「与平台核对」发现的自有未登记运行中 SCM 作业一键纳管为当前管理员的自用主机（唯一实现，#890）：
    - 强制过服务租约 LS.need()（备节点拒绝）；
    - 强制经账号库 users.person_of(account) 与 fleetboot.platform_owner_check 二次校验本人归属与平台账号/userId 一致（绝不信前端传参，严禁纳管他人作业）；
    - 优先复用热登录态实时复核作业仍在运行并补拉克隆配置，无热态时回退 platform.json 核对缓存；
    - 严格防重后复用 config.add_mine_host 写回 hosts.toml，更新 boot.json / platform.json，清旧 host key、共享盘遗留借用指令与本机拉起冷却。"""
    from . import overview as O
    from . import users as U
    from .worker.pure import POOL, is_pool_id

    LS.need("纳管平台作业")
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        raise U.Denied(404, "主机清单里没有 [fleet] 段")
    if op().get("active"):
        raise P.PlatformError("正在操作平台，等它做完")
    jid = str(job_id or "").strip()
    if not jid:
        raise U.Denied(400, "缺少要纳管的平台作业 id")
    actor, err = person_of(account)
    if err or not actor:
        raise U.Denied(403, err or "当前账号未绑定组内人员，无法确认自有作业归属")
    custom_id = str(host_id or "").strip() or None
    if custom_id is not None:
        if not P.SSH_SEG_RE.fullmatch(custom_id) or ".." in custom_id:
            raise U.Denied(400, f"主机 id 格式不对（只能用字母、数字、. _ -，最多 64 个字符）：{custom_id}")
        if custom_id == POOL or is_pool_id(custom_id):
            raise U.Denied(400, f"主机 id 不能使用保留算力池名：{custom_id}")
    custom_label = str(label or "").strip() or None
    if custom_label is not None:
        if len(custom_label) > C.TITLE_MAX or any(ch in custom_label for ch in ("\r", "\n")):
            raise U.Denied(400, f"显示标签不能换行，最多 {C.TITLE_MAX} 个字")

    plat = platform_state()
    row = next((x for x in (plat.get("running") or []) if str(x.get("id")) == jid), None)
    if row is None:
        raise U.Denied(404, "在最近一次平台核对结果里找不到该运行中作业：请先「与平台核对」")
    if row.get("sid"):
        raise P.PlatformError(f"作业 {row.get('name')} 已在看板登记（{row['sid']}），不能重复纳管")

    job_name = str(row.get("name") or "").strip()
    pool = str(row.get("pool") or "").strip()
    if not job_name or not pool:
        raise P.PlatformError("该平台作业记录缺少作业名或资源池：请重新「与平台核对」")
    _, plat_user = platform_conf(cfg)
    plat_cached_user = plat.get("user").strip() if isinstance(plat.get("user"), str) and plat.get("user").strip() else None
    if plat_cached_user and plat_cached_user != plat_user:
        raise U.Denied(403, f"最近一次平台核对账号（{plat_cached_user}）与当前配置（{plat_user}）不一致，请重新「与平台核对」")

    now = time.time() if t is None else t
    detail, clone_cfg, created = _adopt_detail(cfg, plat, row, jid, job_name, pool, plat_user, actor, client, now)
    ssh, port, target_id, restore_host = _adopt_target(cfg, detail, jid, job_name, pool, custom_id)
    target_label = custom_label or f"{target_id}（自用）"
    _, hid = C.add_mine_host(target_id, job_name, ssh, port, pool, target_label, actor, update_label=bool(custom_label))
    saved_host = next((h for h in active_hosts() if str(h["id"]) == hid), {})
    final_label = str(saved_host.get("label") or target_label)

    was_dropped = bool((boot().get(hid) or {}).get("dropped"))

    def upd_boot(b):
        # 重建干净条目：未取得当前作业有效克隆配置时绝不保留旧条目遗留的 clone/clone_job/clone_t/dropped 等脏字段
        e = {
            **detail,
            "holder": actor,
            "job": job_name,
            "job_id": jid,
            "pool": pool,
            "ports": {"22": str(port), **(detail.get("ports") or {})},
            "src": "平台纳管",
            "t": round(now),
        }
        if created:
            e["created"] = created
        if clone_cfg is not None:
            e.update(clone=clone_cfg, clone_job=jid, clone_t=round(now))
        b[hid] = e

    _edit_boot(upd_boot)
    _forget_id(hid)

    unlisted_prefix = f"平台上运行中、看板没登记：{job_name}（{pool}，"

    def upd_plat(d):
        for item in d.get("running") or []:
            if str(item.get("id")) == jid:
                item["sid"] = f"自用 {hid}"
                for k in ("suggested_id", "restore_id"):
                    item.pop(k, None)
        if d.get("issues"):
            d["issues"] = [m for m in d["issues"] if not str(m).startswith(unlisted_prefix)]

    F.edit_state("platform.json", upd_plat)

    tgt = next((s for s in FB.mine(cfg) if s["id"] == hid),
               {"id": hid, "ssh": ssh, "port": port, "mine": True,
                "known_hosts": saved_host.get("known_hosts") or os.path.expanduser("~/.ssh/known_hosts")})
    (forget_fn or F.forget)(tgt)
    mine_h = _mine_host_spec(hid, tgt)
    ovr_run = (lambda h, cmd: ssh_fn(h, cmd)[:2]) if ssh_fn is not None else None
    ovr_cleared, ovr_msg = _clear_mine_overrides(
        hid, mine_h, borrow_only=not was_dropped, ovr_fn=clear_ovr or clear_overrides, ovr_run=ovr_run,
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
            "msg": msg, "ops": view(cfg, t=now)}


def _adopt_detail(cfg, plat, row, jid, job_name, pool, plat_user, actor, client, now):
    """复核未登记作业的归属，优先取在线详情与克隆，缺会话时用核对缓存。"""
    from . import users as U

    _restore()
    with _platform_slot() as claimed:
        if claimed and op().get("active"):
            raise P.PlatformError("正在操作平台，等它做完")
        cli, _ = _current_client(now, client) if claimed else (None, None)
        cli_uid = FB.norm_platform_uid(getattr(cli, "user_id", None)) if cli is not None else None
        cached_uid = FB.norm_platform_uid(plat.get("user_id"))
        eff_uid = cli_uid or cached_uid
        _, deny_why = FB.platform_owner_check(
            row.get("platform_user"),
            row.get("platform_user_id"),
            plat_user=plat_user,
            plat_uid=eff_uid,
            other_account=bool(row.get("other_account")),
        )
        if deny_why:
            raise U.Denied(403, f"作业 {job_name} {deny_why}")
        all_ppl = FB.known_people_names(cfg)
        if not FB.own_scm_job(job_name, actor, all_ppl):
            raise U.Denied(403, f"作业 {job_name} 不属于本人（{actor}），严禁纳管他人作业")

        detail: dict = {}
        clone_cfg: dict | None = None
        created = row.get("created")
        if cli is not None:
            try:
                LS.need("纳管平台作业")
                js = [x for x in cli.jobs(job_name) if str(x.get("id")) == jid and x.get("taskName") == job_name and x.get("poolName") == pool]
                live_j = next((x for x in js if _running(x)), None)
                if live_j is None:
                    raise P.PlatformError(f"平台上作业 {job_name}（{pool}）已不在运行：请重新「与平台核对」")
                _, live_deny = FB.platform_owner_check(
                    FB.job_platform_user(live_j),
                    FB.job_platform_user_id(live_j),
                    plat_user=plat_user,
                    plat_uid=eff_uid,
                )
                if live_deny:
                    raise U.Denied(403, f"作业 {job_name} {live_deny}")
                created = live_j.get("createTime") or created
                roles = cli.roles(jid)
                detail = from_detail({"workTaskRoleVOList": roles, "poolName": pool, "createTime": created})
                p22 = (detail.get("ports") or {}).get("22")
                if p22 and str(p22).isdigit():
                    try:
                        c_raw = cli.clone(jid)
                        if (c_raw or {}).get("taskName") == job_name and P.clone_port_ok(c_raw, int(p22)):
                            clone_cfg = c_raw
                    except P.AuthError:
                        raise
                    except Exception:  # noqa: BLE001 — 克隆只读补全失败不阻断纳管，后续核对可再补
                        clone_cfg = None
            except P.AuthError as x:
                logout(f"纳管核对时平台登录失效，已退出：{x}", mark_expired=True, lost_why=str(x), t=now, expect_cli=cli)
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


def _adopt_target(cfg, detail, jid, job_name, pool, custom_id):
    """核对端口、清单占用与历史归还记录，确定可登记的目标。"""
    from . import users as U
    from .worker.pure import POOL, is_pool_id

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
            raise P.PlatformError(f"{ssh}:{port} 已登记为组内服务器 {s['id']}（{s.get('holder')}），不能重复纳管")
        if s.get("job") == job_name and s.get("pool") == pool:
            raise P.PlatformError(f"作业 {job_name}（{pool}）已登记为组内服务器 {s['id']}，不能重复纳管")
    for h in active_hosts():
        if h.get("ssh") == ssh and int(h.get("port") or 22) == port:
            raise P.PlatformError(f"{ssh}:{port} 已登记为在用主机 {h['id']}，不能重复纳管")
        if h.get("platform_job") == job_name and h.get("platform_pool") == pool:
            raise P.PlatformError(f"作业 {job_name}（{pool}）已登记为在用主机 {h['id']}，不能重复纳管")
    active_ids = {str(h["id"]) for h in active_hosts()} | {str(s["id"]) for s in cfg.get("servers") or []}
    for bid, be in boot().items():
        if bid in active_ids and str(be.get("job_id") or "") == jid:
            raise P.PlatformError(f"平台作业 {jid} 已登记在主机 {bid} 上，不能重复纳管")

    all_hs = C.all_hosts()
    restore_host = next((h for h in all_hs if h.get("returned") and h.get("ssh") == ssh and int(h.get("port") or 22) == port), None)
    if restore_host is not None:
        restore_id = str(restore_host["id"])
        if custom_id is not None and custom_id != restore_id:
            raise P.PlatformError(f"{ssh}:{port} 对应已归还自用主机 {restore_id}，请留空主机 id 或填写 {restore_id} 以恢复原主机")
        target_id = restore_id
    else:
        target_id = custom_id or FB.sid_of(ssh, port)

    # 无论显式指定、恢复还是自动推导，均对最终主机 ID 强制校验合法性与全量防重（保护组内他人服务器与既有主机）
    if not P.SSH_SEG_RE.fullmatch(target_id) or ".." in target_id:
        raise U.Denied(400, f"主机 id 格式不对（只能用字母、数字、. _ -，最多 64 个字符）：{target_id}")
    if target_id == POOL or is_pool_id(target_id):
        raise U.Denied(400, f"主机 id 不能使用保留算力池名：{target_id}")
    if any(str(s["id"]) == target_id for s in cfg.get("servers") or []):
        if restore_host is not None:
            raise P.PlatformError(f"待恢复主机 id {target_id} 与现存组内服务器重名，请先处理主机清单冲突")
        if custom_id is None:
            raise P.PlatformError(f"默认主机 id {target_id} 已被组内服务器占用，请指定一个不冲突的主机 id")
        raise P.PlatformError(f"主机 id {target_id} 已被组内服务器占用")
    if any(str(h["id"]) == target_id and h is not restore_host for h in all_hs):
        if custom_id is None:
            raise P.PlatformError(f"默认主机 id {target_id} 已在主机清单中存在，请指定一个不冲突的主机 id")
        raise P.PlatformError(f"主机清单里已有主机 id {target_id}，请换一个 id")
    return ssh, port, target_id, restore_host


# ---------- 续租、开保活 ----------
def _until(fn, what: str, wait_s: float, poll: float):
    t0 = time.time()
    while True:
        v = fn()
        if v:
            return v
        if time.time() - t0 >= wait_s:
            raise P.PlatformError(f"等了 {wait_s / 60:.0f} 分钟还没{what}")
        time.sleep(poll)


def _srv(sid: str, *, op_id, **flags) -> None:
    _edit_op(op_id, lambda st: st.setdefault("servers", {}).setdefault(sid, {}).update(flags))


def _probe(sid: str, *, suppress_up: bool = False) -> tuple[str | None, str]:
    """现在探一次这一台（与看板共用状态与锁），返回 (状态, 在跑什么)；连不上算 down。
    suppress_up=True 供续租/自动拉起/重开善后探测使用：仅抑制当前主机的「恢复连接」推送（仍记 fleet_up 事件并清 down 状态），
    其余主机的租期提醒与保活守护异常均照常经 notify_tick 分发（#808）。"""
    groups: dict[str, list[str]] = {}
    per_user: dict[str, list[str]] = {}
    F.tick(force=sid, busy=busy(), groups=groups, per_user=per_user, suppress_up=suppress_up)
    F.notify_tick(groups, per_user)
    st = F._load_state().get(sid) or {}
    if st.get("fails"):
        return "down", st.get("error") or "连不上"
    smp = st.get("sample") or {}
    return smp.get("state"), F._brief_work(smp) if smp.get("work") else ""


def _probe_mine(hid: str, *, borrowed: bool = False) -> tuple[str | None, str]:
    """自用主机与借用中组内服务器此刻的状态：取看板最近一次采集（worker 的任务与 GPU 进程归属），不另外 ssh。
    快照里没有这台、或 worker 没状态：状态 None（没探到，与组内服务器从没探过一样，要勾「已说好」才动）。"""
    snap = snapshot()
    e = next((x for x in snap.get("hosts") or [] if x.get("id") == hid), None)
    if e is None:
        return None, "没探到"
    state, work = FB.worker_probe_state(e, borrowed=borrowed)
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
    if st is None:
        return "没探到这台此刻在跑什么"
    if ignore_lw and C.is_scm_slot(s):
        return None
    return F.lw_text(lw, OP_NAMES.get(kind, kind)) or None


def _need_ack(kind: str, s: dict, st: str | None, what: str, ack, tail: str, lw: dict | None = None, *, ignore_lw: bool = False) -> None:
    """续租、关机、换人开始前：这一台此刻能不能动。在跑实验、有未识别的 GPU 进程、没探到的、本地盘写了不少（lw 的 risk）的，要页面上勾过「已说好」（ack 里有它）。
    自用与升格常驻主机上 worker 还有任务在跑：续租勾「可以中断」就行；关机、换人不行，先在主机页暂停队列（不中断任务）。"""
    if kind != "renew" and C.is_scm_slot(s) and st == "job":
        raise P.PlatformError(f"{s['id']} 上 worker 还有任务在跑（{what}）：先在主机页暂停队列；{tail}")
    why = _risk(s, st, what, lw, kind, ignore_lw=ignore_lw)
    if why and s["id"] not in ack:
        raise P.PlatformError(f"{s['label'] if s.get('mine') else s['holder']}（{s['id']}）现在{why}，选的时候没确认；{tail}")


def find_old(cli: P.Client, s: dict, human) -> tuple[dict | None, str | None, bool]:
    """续租要换掉的作业，返回 (作业, 对不上的原因, 已被平台停掉)。按名字查一次：运行中的找端口 22→port 的那个；
    没有运行中的（平台到期停掉了）就取同池最近一个同名作业，克隆重开（端口在克隆配置上核对）。"""
    LS.need("核对续租作业")
    js = _same_jobs(cli.jobs(s["job"]), s["job"], s["pool"])
    active = [j for j in js if _job_active(j)]
    if active:
        if len(active) != 1 or not _running(active[0]):
            raise _AutoCancelled("平台存在多个活跃作业或已有排队作业，请先核对")
        j, _, why = find_job(cli, active, s, human)
        return j, why, False
    if not js:
        return None, f"平台上没有 {s['job']}（{s['pool']}）的作业", False
    return max(js, key=lambda j: parse_time(j["createTime"])), None, True


def stop_job(r: _Run, cli: P.Client, key: str, j: dict, name: str, wait_s: float, poll: float) -> None:
    """停掉平台上的作业 j、等它停下（每 poll 秒按名字查一次列表，最多 wait_s 秒）。续租与换人、关机共用。
    进度记进 op.json 这一台（key）：stop_sent（停止请求已发）→ stopped（确认停下）。"""
    r.human()
    if r.recheck:
        r.recheck()
    _srv(key, op_id=r.op_id, stop_sent=True)
    try:
        if (boot().get(key) or {}).get("pending_submit"):
            raise P.PlatformError("上次提交结果未确认，请先与平台核对")
        r.check("停止旧作业", cli)
    except (C.ConfigError, P.PlatformError):
        _srv(key, op_id=r.op_id, stop_sent=False)
        raise
    cli.stop(j["id"])

    def stopped():
        r.check("核对停止结果", cli)
        return not any(x.get("id") == j["id"] and _running(x) for x in cli.jobs(name))

    _until(stopped, "停下", wait_s, poll)
    _srv(key, op_id=r.op_id, stopped=True)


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


_PENDING_REVIEW_S = 3600  # 超期只提示人工核对，绝不按时间推断平台未受理


def _pending_overdue(p, now):
    return now - p.get("submitted_at", 0) >= _PENDING_REVIEW_S


def _pending_notices(now):
    """超期只提醒一次。采集线程与操作线程并发时，不改正在核对的提交。"""
    if op().get("active"):
        return []
    due = {sid: p for sid, e in boot().items() if (p := _unresolved(e))
           and not p.get("notified") and _pending_overdue(p, now)}
    if not due:
        return []

    def mark(b):
        messages = []
        for sid, p in due.items():
            current = _unresolved(b.get(sid, {}))
            if current == p:
                current.setdefault("submit_id", uuid.uuid4().hex)
                current["notified"] = round(now)
                messages.append(f"{sid} 提交结果已超期，须管理员人工核对平台受理记录，禁止重复提交")
        return messages

    with _platform_slot() as claimed:
        if not claimed or op().get("active") or not LS.primary():
            return []
        return _edit_boot(mark)


def _pending_notice(p):
    if _pending_overdue(p, UT.now()):
        return "上次提交已超期或缺少提交时间，须管理员人工核对平台受理记录，禁止重复提交"
    return "上次提交结果未确认，请核对平台作业，禁止重复提交"


def _registration(s):
    """配置里的登记特征与开机参数中的登记编号共同限定一次登记。"""
    return {k: s.get(k) for k in ("id", "job", "pool", "port", "holder", "ssh", "mine", "created", "registered_at")}


def _reset_registration(e):
    e.pop("pending_submit", None)
    e.pop("registration_id", None)


def _unresolved(e):
    p = e.get("pending_submit")
    return p if p and p.get("state") not in ("pre_submit", "failed") else None


def _ready_boot(ids):
    """仅由已占位的操作回收明确未发送或平台确认失败的意图。"""
    data = boot()
    stale = {sid: data[sid]["pending_submit"] for sid in ids if sid in data and
             data[sid].get("pending_submit") and not _unresolved(data[sid])}
    if not stale:
        return data

    def clear(b):
        for sid, pending in stale.items():
            e = b.get(sid, {})
            if e.get("pending_submit") == pending:
                e.pop("pending_submit")
        return b
    return _edit_boot(clear)


def resolve_pending_submit(sid: str, submit_id: str, *, who, entry: str, outcome: str) -> None:
    """管理员人工确认平台未受理、已失败或已取消后，按本次提交编号解除。无网络请求。"""
    results = {"not_accepted": "未受理", "failed": "失败", "cancelled": "已取消"}
    actor = recheck(who, "admin", admin=True)
    if not can_ops(actor, entry):
        raise P.PlatformError("当前账号无权解除待核对提交")
    if not submit_id or outcome not in results:
        raise P.PlatformError("须提供核对账号、提交编号和明确的核对结果")

    def clear(b):
        e = b.get(sid, {})
        pending = _unresolved(e)
        if not pending or pending.get("submit_id") != submit_id:
            raise P.PlatformError("待核对提交已变化，未解除")
        LS.need("人工解除待核对提交")
        log_events([{"kind": "boot", "host": sid, "who": actor.name,
                     "msg": f"人工核对提交 {submit_id} 为{results[outcome]}，批准解除待核对记录"}])
        e.pop("pending_submit")

    with _platform_slot() as claimed:
        if not claimed or op().get("active"):
            raise TransientBusyError("正在操作平台，等它做完")
        _edit_boot(clear)


def _clone_identity(summary):
    return {k: summary[k] for k in ("pool_id", "spec", "gpus", "image")}


def _reserve_submit(r, cli, key, slot, name, pool, c, rows, old_id):
    """只记核对所需字段。提交前列表可能只有第一页，另保留已知的旧编号。"""
    before = [str(j["id"]) for j in rows if j.get("id") is not None]
    summary = FB.summary(c)
    p = dict(state="pre_submit", submit_id=uuid.uuid4().hex, job=name, pool=pool, before=before,
             user=r.user, user_id=FB.norm_platform_uid(getattr(cli, "user_id", None)),
             clone_identity=_clone_identity(summary), port=summary["port"])
    if (slot is not None or r.user) and (p["port"] is None or c.get("taskName") != name or not c.get("poolId")):
        raise P.PlatformError("克隆缺少有效作业名、池编号或端口，未提交")
    if slot is None:
        boot()
        return p
    p.update(registration=_registration(slot), port=slot["port"], sid=key)

    def reserve(b):
        e = b.setdefault(key, {})
        if _unresolved(e):
            raise P.PlatformError(_pending_notice(e["pending_submit"]))
        if drop_pending(e):
            raise P.PlatformError("登记仍在删除中，不能提交")
        if e.pop("dropped", None):
            _reset_registration(e)
        p["registration_created"] = e.get("created")
        p["registration_id"] = e.setdefault("registration_id", uuid.uuid4().hex)
        for jid in (old_id, e.get("job_id"), e.get("clone_job")):
            if jid is not None and str(jid) not in before:
                before.append(str(jid))
        e["pending_submit"] = p
    _edit_boot(reserve)
    return p


def _require_pending(e, p):
    if (e.get("pending_submit") != p or e.get("registration_id") != p.get("registration_id")
            or e.get("created") != p.get("registration_created")):
        raise P.PlatformError("登记或待核对提交已变化，已停止记账")


def _transition(p, *, remove=False, **changes):
    """同一登记、同一提交且状态未变才可推进，防止旧请求清掉新记录。"""
    def update(b):
        e = b.get(p["sid"], {})
        _require_pending(e, p)
        if remove:
            e.pop("pending_submit")
        else:
            e["pending_submit"].update(changes)
    if "sid" in p:
        _edit_boot(update)
    p.update(changes)


def _submit_id(reply):
    if isinstance(reply, dict):
        reply = reply.get("id") or reply.get("jobId") or reply.get("taskId")
    if not isinstance(reply, bool) and isinstance(reply, (str, int)) and str(reply).strip():
        return str(reply).strip()
    return None


def _owner_conflict(row, p):
    _, reason = FB.platform_owner_check(FB.job_platform_user(row), FB.job_platform_user_id(row),
                                       plat_user=p["user"], plat_uid=p["user_id"], other_account=row.get("other_account", False))
    return bool(reason)


def _submitted_job(r, cli, rows, p, *, unfiltered=False):
    """正常轮询与恢复共用。仅核对未过滤的首页时允许按名补查，证据不全或有竞争作业时不认领。"""
    if p.get("state") != "submitted" or p.get("user") != r.user:
        return None
    uid = FB.norm_platform_uid(getattr(cli, "user_id", None))
    if p.get("user_id") and p["user_id"] != uid:
        return None
    same = _same_jobs(rows, p["job"], p["pool"])
    # 首页没有同名同池作业，或只看到提交前已停的旧作业。不能用第二份列表覆盖冲突、排队或新作业终态。
    if unfiltered and all(str(j.get("id")) in p["before"] and not _job_active(j) for j in same):
        r.human()
        r.check("按名核对新作业", cli)
        same = _same_jobs(cli.jobs(p["job"]), p["job"], p["pool"])
    active = [j for j in same if _job_active(j)]
    if len(active) > 1:
        return None
    expected = p.get("job_id")
    candidates = [j for j in same if j.get("id") is not None and str(j["id"]) not in p["before"]
                  and (not expected or str(j["id"]) == expected)]
    if len(candidates) != 1:
        return None
    j = candidates[0]
    if active and (active[0] is not j or not _running(j)):
        return None
    if _owner_conflict(j, p):
        return None
    port = p.get("port")
    # 无端口的精简列表可省略创建时间，但给出的时间同样必须落在提交窗口内。
    if port is not None or "createTime" in j:
        created = parse_time(j.get("createTime"))
        if not created or not p["submitted_at"] <= created <= min(UT.now(), p["submitted_at"] + _PENDING_REVIEW_S):
            return None
    if port is not None and j.get("poolId") is not None and str(j["poolId"]) != str(p["clone_identity"]["pool_id"]):
        return None
    roles, clone = [], None
    why = _job_failed(j)
    if port is not None or (not _running(j) and not why and hasattr(cli, "roles")):
        r.human()
        r.check("核对新作业角色", cli)
        roles = cli.roles(j["id"])
        why = why or _job_failed(j, roles)
    if port is not None:
        if not P.roles_port_ok(roles, port) or any(_owner_conflict(role, p) for role in roles):
            return None
        if not _running(j) and not why:
            return None
        r.human()
        r.check("核对新作业克隆", cli)
        clone = cli.clone(j["id"])
        if (not clone or clone.get("taskName") != p["job"] or not P.clone_port_ok(clone, port)
                or _owner_conflict(clone, p) or _clone_identity(FB.summary(clone)) != p["clone_identity"]):
            return None
    if why:
        _transition(p, state="failed", job_id=str(j["id"]))
        raise P.PlatformError(why)
    if not _running(j):
        return None
    return j, roles, clone


def _resume_submit(r, cli, rows, s, e, *, unfiltered=False):
    p = e["pending_submit"]
    if (p.get("registration") != _registration(s) or not p.get("registration_id")
            or p.get("sid") != s["id"] or any(p.get(k) != s[k] for k in ("job", "pool", "port"))
            or p["registration_id"] != e.get("registration_id") or e.get("dropped")
            or p.get("registration_created") != e.get("created")):
        return None, [], "上次提交与当前登记不符，请人工核对", False
    verified = _submitted_job(r, cli, rows, p, unfiltered=unfiltered)
    if not verified:
        return None, [], _pending_notice(p), False
    j, roles, clone = verified
    r.verified[s["id"]] = p, roles, clone
    return j, roles, None, False


def submit_job(r: _Run, cli: P.Client, key: str, c: dict, name: str, pool: str, wait_s: float, poll: float,
               *, slot: dict | None = None, old_id=None) -> dict:
    """先记未发送意图，再在发送前持久化未知态。回执不明时只允许核对，绝不重发。"""
    r.check("核对提交前作业", cli)
    rows = cli.jobs(name)
    if r.recheck:
        r.recheck()
    if any(_job_active(j) for j in _same_jobs(rows, name, pool)):
        raise _AutoCancelled("平台已有同名同池运行或排队作业，取消提交")
    p = _reserve_submit(r, cli, key, slot, name, pool, c, rows, old_id)
    _srv(key, op_id=r.op_id, submit_sent=True)
    try:
        _transition(p, state="submitted", submitted_at=int(UT.now()))
        r.check("提交新作业", cli)
    except (C.ConfigError, P.PlatformError):
        _transition(p, remove=True)
        _srv(key, op_id=r.op_id, submit_sent=False)
        raise
    try:
        reply = cli.submit(c)
    except (P.Refused, P.AuthError):
        _transition(p, remove=True)
        _srv(key, op_id=r.op_id, submit_sent=False)
        raise
    if jid := _submit_id(reply):
        _transition(p, job_id=jid)

    def poll_new():
        r.check("核对新作业", cli)
        result = _submitted_job(r, cli, cli.jobs(name), p)
        if result:
            j, roles, clone = result
            r.verified[key] = p, roles, clone
            return j
        return None

    new = _until(poll_new, "运行", wait_s, poll)
    _srv(key, op_id=r.op_id, up=True, job=new.get("id"))
    return new


def _note(kind: str, old: dict | None, name: str | None, x: dict) -> str:
    """出错时这一台此刻的状态（给页面与通知），按 op.json 里记的进度标记 x 写。kind：renew / off / swap / open；
    old：停掉的那台（续租里就是它自己；开新的没有）；name：新作业的使用人（自用主机按主机名称叫）。"""
    again = "续租" if kind == "renew" else "开机"
    if x.get("up"):
        if kind in ("renew", "recover") and old and C.is_scm_slot(old):
            what, fix = "worker", "点「继续」（只等 ssh、拉起 worker，不碰平台）"
        elif kind in ("renew", "recover") and old and F.borrowed(old):
            what, fix = "worker", "等能连上后看板下一轮采集会自动拉起 worker（或手动 labmon worker start）"
        else:
            what, fix = "保活", "等能连上后在它的详情页点「开保活」"
        return (f"{name} 的新作业已在平台上运行，只是 ssh 或 {what}没弄好：{fix}；不要再{again}，"
                + ("否则会把新作业又停掉。" if kind == "renew" else "免得重复开。"))
    if x.get("submit_sent"):
        return f"{name} 的新作业已提交，还没等到运行：到平台上看它的状态；不要再{again}，免得重复开。"
    if x.get("stopped"):
        if kind == "renew":
            return f"{name} 的旧作业已停、新作业没提交成，这台现在不可用：再点一次续租会克隆重开。"
        if old.get("mine"):
            return (f"你的自用主机 {old['id']} 的作业已停、已标成归还"
                    + (f"；{name} 的新作业还没提交：要接着开就在这个池点「+ 开新的」。" if kind in ("swap", "move") else "。"))
        return (f"{old['holder']} 的作业已停，这台从清单删掉登记（这次没删成的，看板下一轮自动再删）"
                + ("；新作业还没登记上：要接着开就在这个池点「+ 开新的」。" if kind in ("swap", "move") else "。"))
    if x.get("stop_sent"):
        return f"{old['label'] if old.get('mine') else old['holder']} 的停止请求已发出，还没确认停下：到平台上看它的状态。"
    return "平台上什么都没动。"


def _pool_running_gpus(jobs: list[dict], cfg: dict, priv: bool, *,
                       unlisted_gpus: dict | None = None,
                       return_unknown: bool = False):
    """平台运行中作业按专用/公用池汇总占用 GPU 总卡数（_quota 与 _enforce_pool_quota 共用唯一实现，#903）。
    本地及 unlisted_gpus 均无确切卡数的作业按至少 1 卡计入下界，并在 return_unknown=True 时额外返回这些未知作业列表。"""
    ctx = _quota_context(cfg)
    extra_g = unlisted_gpus or {}
    total = 0
    by_jid: dict[str, int] = {}
    unknown: list[dict] = []
    for j in jobs:
        if not _running(j) or FB.is_private(cfg, j.get("poolName") or "") != priv:
            continue
        jid = str(j.get("id") or "")
        sid, boot_rec = ctx["by_jid"].get(jid, (None, None))
        if sid is None:
            sid = ctx["by_name_pool"].get((str(j.get("taskName") or ""), str(j.get("poolName") or "")))
            if sid and boot_rec is None:
                boot_rec = ctx["boots"].get(sid)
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
    return (total, by_jid, unknown) if return_unknown else (total, by_jid)


def _resolve_unknown_job_gpus(cli: P.Client, unknown: list[dict], *,
                              human=lambda: None, skip_ids: set[str] | None = None) -> tuple[dict[str, int], list[dict]]:
    """按需向平台实查缺少本地卡数缓存的运行中作业真实 GPU 总卡数（唯一实现，#903）：
    - 仅查传入的未知作业（跳过已查过的 skip_ids），严守不连刷平台红线；
    - 遇 AuthError 立即上抛，遇网络/平台错误或未返回合法正整数 gpuTotal 时记入 unresolved，绝不重试。"""
    resolved: dict[str, int] = {}
    unresolved: list[dict] = []
    skipped = skip_ids or set()
    for j in unknown:
        jid = str(j.get("id") or "")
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


def _enforce_pool_quota(cli: P.Client, cfg: dict, pool: str, add_gpus: int, *,
                        jobs: list[dict], old_jid=None, old_fallback_gpus: int = 0,
                        unlisted_gpus: dict | None = None, probed_ids: set[str] | None = None,
                        human=lambda: None, action_name: str | None = None,
                        suffix: str = "；什么都没动") -> tuple[int, int | None, bool]:
    """即将新增平台占用前的统一 GPU 卡数配额门禁（run_renew 停机重开、run_recover、_new_job 共用唯一实现，#903）：
    1) 先按本地缓存与已有实查结果算下界，已超限则立刻拦截（零额外平台请求）；
    2) 若目标池类仍有未知卡数的运行中作业，按需逐个实查 cli.roles 汇总真实总卡数后复核；
    3) 若仍有无法确认卡数的未知作业，保守阻断新增占用并给出明确中文提示，严防静默按 1 卡放行突破上限。"""
    priv = FB.is_private(cfg, pool)
    lim = cfg.get("private_max") if priv else cfg.get("public_max")
    n, by_jid, unknown = _pool_running_gpus(jobs, cfg, priv, unlisted_gpus=unlisted_gpus, return_unknown=True)
    if lim is None:
        return n, lim, priv
    old_key = str(old_jid) if old_jid is not None and str(old_jid) else None
    old_gpus = (by_jid.get(old_key) if old_key else 0) or old_fallback_gpus

    def _raise_over(cur_n: int, cur_after: int) -> None:
        kind_s = "专用" if priv else "公用"
        if action_name is not None:
            lim_s = "上限" if priv else "全组上限"
            raise P.PlatformError(f"{kind_s}池已占 {cur_n} 卡（{lim_s} {lim} 卡），再开 {action_name}（{add_gpus} 卡）会超{suffix}")
        raise P.PlatformError(f"{kind_s}池运行中 {cur_n} 卡（上限 {lim} 卡），再开 {add_gpus} 卡会超（开完 {cur_after} 卡）{suffix}")

    after = max(0, n - old_gpus) + add_gpus
    if after > lim:
        _raise_over(n, after)
    todo = [j for j in unknown if not (old_key and str(j.get("id") or "") == old_key)]
    if not todo:
        return n, lim, priv
    resolved, unresolved = _resolve_unknown_job_gpus(cli, todo, human=human, skip_ids=probed_ids)
    merged = {**(unlisted_gpus or {}), **resolved}
    n2, by_jid2 = _pool_running_gpus(jobs, cfg, priv, unlisted_gpus=merged)
    old_gpus2 = (by_jid2.get(old_key) if old_key else 0) or old_fallback_gpus
    after2 = max(0, n2 - old_gpus2) + add_gpus
    if after2 > lim:
        _raise_over(n2, after2)
    if unresolved:
        names = "、".join(str(j.get("taskName") or j.get("id") or "?") for j in unresolved[:3])
        if len(unresolved) > 3:
            names += f" 等 {len(unresolved)} 个作业"
        kind_s = "专用" if priv else "公用"
        lim_s = "上限" if priv else "全组上限"
        raise P.PlatformError(
            f"{kind_s}池存在无法确认 GPU 卡数的运行中作业（{names}），"
            f"为避免超过{lim_s} {lim} 卡已中止操作；请先「与平台核对」或在平台确认后再试{suffix}"
        )
    return n2, lim, priv


def _wait_ssh(s, ssh_fn, wait_s, poll):
    def connected():
        LS.need("等待远端连接")
        return ssh_fn(s, "true", timeout=60)[0] != 255
    _until(connected, "连上", wait_s, poll)


def keepalive(s: dict, cfg: dict, ssh_fn, poll: float, wait_s: float) -> str:
    """等这一台 ssh 连得上，开保活（fleet.ka_start：已在跑不重开，GPU 上还有别的进程不开，开了以后盯一阵、有实验上来就让出）。
    每次尝试只连一次：连不上隔 poll 秒再试；连上了但保活没开成就报错，不重试。"""
    def attempt():
        LS.need("开启保活")
        result = F.ka_start(s, cfg, "看板", ssh_fn)
        return result if result[0] != "ssh" else None

    if not F.ka_cmd(s, cfg):
        _wait_ssh(s, ssh_fn, wait_s, poll)
        return "ssh 已连上；[fleet] 没写 keepalive_cmd，没开保活"
    res, note = _until(attempt, "连上", wait_s, poll)
    if res == "busy":
        raise P.PlatformError(f"ssh 连上了，GPU 上还有 {note} 个进程，没开保活，免得和它抢 GPU")
    if res != "ok":
        raise P.PlatformError(f"ssh 连上了，{note or '保活没起来'}")
    return "ssh 已连上，保活已在跑" if note.startswith("already") else "ssh 已连上，保活已开"


def mine_up(s: dict, ssh_fn, poll: float, wait_s: float, start_worker=None, ovr=None, lease_days: int | None = None) -> str:
    """自用主机、升格常驻主机与借用中组内服务器续租后：等 ssh 连得上（每次只连一次，连不上隔 poll 秒再试），再交给 renew.after 挡住或放行、拉起 worker。"""
    _wait_ssh(s, ssh_fn, wait_s, poll)
    hid = C.fleet_host_id(s) or s["id"]
    h = next((x for x in active_hosts() if x["id"] == hid), {})
    days = h.get("lease_days") if h.get("lease_days") is not None else lease_days
    bmap = boot()
    brec = bmap.get(s["id"]) or (bmap.get(hid) if hid != s["id"] else None) or {}
    end = lease_end(parse_time(brec.get("created")), days)   # 没存开机参数的没有租期
    label = s.get("label") or h.get("label") or (f"{s['holder']}（{s['id']}）" if s.get("holder") else s["id"])
    kw = {k: v for k, v in (("start_worker", start_worker), ("ovr", ovr)) if v}
    LS.need("恢复主机工作进程")
    return R.after(hid, label, end, **kw)


def _prepare_renew(r, cli, srv, ids, ack, probe, probe_mine, ignore_lw):
    """先核全批风险与作业身份。未记账的提交只认平台新作业，绝不退回停旧重开。"""
    plan, notes, boots = [], [], _ready_boot(ids)
    pending_ids = [sid for sid in ids if (boots.get(sid) or {}).get("pending_submit")]
    if pending_ids and len(pending_ids) != len(ids):
        raise P.PlatformError(f"{'、'.join(pending_ids)} 上次提交结果待核对，请先「与平台核对」或单独选择待核对的服务器；哪台都没动")
    for sid in ids:
        r.check("准备续租")
        s = srv[sid]
        use_worker = C.is_fleet_worker_managed(s)
        if use_worker:
            hid = C.fleet_host_id(s) or sid
            st, what = probe_mine(hid, borrowed=F.borrowed(s)) if probe_mine is _probe_mine else probe_mine(hid)
        else:
            st, what = probe(sid)
        _need_ack("renew", s, st, what, ack, "哪台都没动", _lw(s), ignore_lw=ignore_lw)
        r.human()
        r.check("核对续租作业")
        e = boots.get(sid) or {}
        pending = e.get("pending_submit")
        if pending:
            j, _, why, stopped = _resume_submit(r, cli, cli.jobs(s["job"]), s, e)
        else:
            j, why, stopped = find_old(cli, s, r.human)
        if j is None:
            raise P.PlatformError(f"{s['holder']}（{sid}）：{why}；哪台都没动")
        if pending:
            c = r.verified[sid][2]
        else:
            r.human()
            r.check("核对克隆配置")
            c = cli.clone(j["id"])
        if (c or {}).get("taskName") != s["job"] or not c.get("poolId") or not P.clone_port_ok(c, s["port"]):
            raise P.PlatformError(f"{s['holder']}（{sid}）克隆出的配置对不上（作业名 {(c or {}).get('taskName')}，"
                                  f"端口要 22→{s['port']}）；哪台都没动")
        plan.append((s, j, c, stopped, bool(pending)))
        if pending:
            notes.append(f"{s['holder']}：已核对上次提交的新作业")
            continue
        notes.append(f"{s['holder']}：" + ("已被平台停掉，克隆重开" if stopped else
                                            {"down": "连不上", None: "没探到"}.get(st, F.NAMES.get(st, st))))
    r.step("；".join(notes))
    return plan


def _replace_job(r, cli, cfg, s, j, c, stopped, wait_s, poll):
    """本地依赖与配额通过后走唯一停旧、提交流程。"""
    sid, name = s["id"], s["job"]
    hid = C.fleet_host_id(s) or sid
    scm_slot = C.is_scm_slot(s)
    if stopped:
        priv_p = FB.is_private(cfg, s["pool"])
        if (cfg.get("private_max") if priv_p else cfg.get("public_max")) is not None:
            r.human()
            LS.need("核对资源池配额")
            _enforce_pool_quota(cli, cfg, s["pool"], FB.gpus_of_clone(c),
                                jobs=cli.jobs(), human=r.human, action_name=name, suffix="")
        if scm_slot:
            R.begin(hid)                         # 停旧作业或重开前记下本地文件依赖，续租后据此决定放不放行
        _srv(sid, op_id=r.op_id, stopped=True)
        r.step("作业已被平台停掉，跳过")
    else:
        if scm_slot:
            R.begin(hid)                         # 停旧作业前记下本地文件依赖，续租后据此决定放不放行
        stop_job(r, cli, sid, j, name, wait_s, poll)
        r.step(f"{_created(j)} 创建的已停")
    r.human()
    return submit_job(r, cli, sid, c, name, s["pool"], wait_s, poll, slot=s, old_id=j.get("id"))


def _record_running(r, s, new, source, t, forget_fn, *, detail=None):
    """新作业已确认运行。先清旧连接和主机密钥，成功后随作业身份和克隆一起结清待核对记录。"""
    sid = s["id"]
    pending, _, c = r.verified[sid]
    # 清理在文件锁外执行。失去主租约或清理中断时仍可核对同一笔提交。
    _require_pending(boot().get(sid, {}), pending)
    r.check("清理新作业的旧连接和主机密钥")
    (forget_fn or F.forget)(s)

    def record(b):
        e = b.setdefault(sid, {})
        _require_pending(e, pending)
        if detail is not None:
            e.update(detail, clone_t=round(t))
        e.update(holder=s["holder"], job=s["job"], job_id=new.get("id"), created=new.get("createTime"),
                 clone=c, clone_job=new.get("id"), src=source, t=round(t))
        e.pop("pending_submit", None)
    _edit_boot(record)
    if not s.get("mine"):
        F.sync_started(sid, parse_time(new.get("createTime")) or t)
    _clear_stopped(sid)


def _after_running(r, cfg, s, ssh_fn, poll, wait_s, start_worker, ovr, probe):
    """已确认受理的本地记账先完成。随后每次写远端前重新核主。"""
    from . import overview as O
    sid = s["id"]
    r.check("恢复远端服务")
    if C.is_fleet_worker_managed(s):
        hid = C.fleet_host_id(s) or sid
        note = mine_up(s, r.remote(ssh_fn), poll, wait_s, r.remote(start_worker or R._start_worker),
                       r.remote(ovr or R._ovr), lease_days=cfg.get("lease_days"))
        if hid != sid:
            O.clear_relaunch(hid)
    else:
        note = keepalive(s, cfg, r.remote(ssh_fn), poll, wait_s)
        r.check("保活后核对")
        _probe(sid, suppress_up=True) if probe is _probe else probe(sid)
    O.clear_relaunch(sid)
    _srv(sid, op_id=r.op_id, ka=True)
    return note


def run_renew(cfg: dict, cli: P.Client | None, ids: list[str], ack=(), password=P.password,
              pace: float = 3, poll: float = 20, wait_s: float = 900, ssh_poll: float = 30, ssh_wait_s: float = 900,
              probe=_probe, probe_mine=_probe_mine, ssh_fn=None, forget_fn=None, start_worker=None, ovr=None, t: float | None = None,
              auto_mode: str | None = None, auto_end: int | None = None, auto_summary: str | None = None,
              ignore_lw: bool = False, client_factory=None, _run=None) -> None:
    """后台线程：批量续租，组内服务器与自用主机同一条流程。ack：页面上确认过“会中断在跑的实验”的服务器。
    auto_mode："gentle"（温和空闲自动续租）或 "force"（临期强续保卡），完成或失败后回写 auto_renew.json 按期熔断记录（绝不重试）。
    ignore_lw：仅对受管 SCM 常驻主机（C.is_scm_slot(s)，含自用主机与算力池升格常驻主机）跳过本地盘写入风险确认，仍严格拦截在跑任务与未识别占卡（#326/#908）。
    自用主机与借用中组内服务器的最后一步是等 ssh、拉起 worker、解除预备（不开保活：保活归 worker 管，借用状态保持不归还）。出错停在那一步，不往下做，也不自动重试。"""
    ssh_fn = ssh_fn or F.ssh
    srv = {x["id"]: x for x in FB.slots(cfg)}
    r = _run or _Run(pace)
    cur, done = None, []
    try:
        platform_conf(cfg)
        cli = login(r, cli, cfg, password=password, client_factory=client_factory)
        plan = _prepare_renew(r, cli, srv, ids, ack, probe, probe_mine, ignore_lw)
        for s, j, c, stopped, resumed in plan:
            r.check("逐台续租")
            cur, sid = s, s["id"]
            if resumed:
                new = j
                _srv(sid, op_id=r.op_id, submit_sent=True, up=True, job=j["id"])
                r.step("沿用上次已受理的新作业，跳过停止和提交")
            else:
                new = _replace_job(r, cli, cfg, s, j, c, stopped, wait_s, poll)
            t1 = time.time() if t is None else t
            _record_running(r, s, new, "续租", t1, forget_fn)
            F._event("fleet_renew", sid, f"{s['holder']}（{sid}）续租：新作业 {_created(new)} 创建", t1, s["holder"])
            r.step(f"{_created(new)} 创建")
            note = _after_running(r, cfg, s, ssh_fn, ssh_poll, ssh_wait_s, start_worker, ovr, probe)
            done.append(s["label"] if s.get("mine") else s["holder"])
            if auto_mode:
                _finish_auto_try(sid, auto_end, auto_mode, ok=True, err=None, t=t1)
                if auto_mode == "force" and not F.borrowed(s):
                    accts = _holder_notify_accounts(s)
                    if accts:
                        _notify_op([f"{s['holder']}（{sid}）强续完成：{note}"], to=accts, cat="host_lease")
            if s is plan[-1][0]:
                r.done(note)
            else:
                r.step(note)
        cur = None
        prefix = "强续完成" if auto_mode == "force" else "自动续租完成" if auto_mode == "gentle" else "续租完成"
        _notify_op([f"{prefix}：{'、'.join(done)}"], cat="fleet_ops")
    except Exception as x:  # noqa: BLE001 — 停在出错的那一步，页面写明这一台此刻的状态
        if isinstance(x, _AutoCancelled) and auto_mode:
            raise
        note = _note("renew", cur, (cur["label"] if cur.get("mine") else cur["holder"]) if cur else None,
                     op().get("servers", {}).get(cur["id"], {}) if cur else {})
        rest = [srv[i]["holder"] for i in ids if srv[i]["holder"] not in done and srv[i].get("label") not in done
                and (cur is None or i != cur["id"])]
        if done:
            note += f"已续完：{'、'.join(done)}。"
        if cur and rest:
            note += f"还没动：{'、'.join(rest)}。"
        if auto_mode:
            t_fail = time.time() if t is None else t
            d_s = R.drain_margin_s(cfg)
            for sid in ids:
                if srv[sid]["holder"] not in done and srv[sid].get("label") not in done:
                    _finish_auto_try(sid, auto_end, auto_mode, ok=False, err=str(x), t=t_fail)
                    if auto_mode == "gentle" and auto_end and C.is_scm_slot(srv[sid]) and (auto_end - d_s) > t_fail and LS.primary():
                        hid_f = C.fleet_host_id(srv[sid]) or sid
                        try:
                            R.unlock_idle_drain(hid_f, auto_end, ovr=ovr or R._ovr, drain_s=d_s, t=t_fail)
                        except Exception as ux:  # noqa: BLE001 — 解挂失败不掩盖主续租错误
                            log(f"自动续租失败后解挂 {hid_f} idle_fast drain 异常：{ux}")
        steps = op().get("steps") or []
        r.fail(x, note)
        step_name = steps[r.i]["name"] if r.i < len(steps) else "?"
        _notify_op([f"续租失败（{step_name}）：{x}。{note}"], cat="fleet_ops")


def run_recover(cfg: dict, cli: P.Client | None, ids: list[str], password=P.password,
                pace: float = 3, poll: float = 20, wait_s: float = 900, ssh_poll: float = 30, ssh_wait_s: float = 900,
                probe=_probe, ssh_fn=None, forget_fn=None, start_worker=None, ovr=None, t: float | None = None,
                down_since: int | None = None, client_factory=None, _run=None) -> None:
    """后台线程：平台异常停机自动按 boot.json 克隆配置重新开机并善后（#321）。
    严格复用 submit_job、mine_up、keepalive 唯一实现；任一步失败即熔断并推送紧急告警转人工，绝不重试。"""
    ssh_fn = ssh_fn or F.ssh
    srv = {x["id"]: x for x in FB.slots(cfg)}
    sid = ids[0]
    s = srv[sid]
    label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
    r = _run or _Run(pace)
    try:
        platform_conf(cfg)
        cli = login(r, cli, cfg, password=password, client_factory=client_factory)
        rec = _ready_boot(ids).get(sid) or {}
        if rec.get("pending_submit"):
            raise P.PlatformError(_pending_notice(rec["pending_submit"]))
        c = rec.get("clone")
        if not c or (c.get("taskName") != s["job"]) or not c.get("poolId") or not P.clone_port_ok(c, s["port"]):
            raise P.PlatformError(f"{label} 的开机参数缺少有效克隆配置（作业名 {s['job']}，端口 22→{s['port']}）；什么都没动")
        priv_p = FB.is_private(cfg, s["pool"])
        if (cfg.get("private_max") if priv_p else cfg.get("public_max")) is not None:
            r.human()
            LS.need("核对资源池配额")
            _enforce_pool_quota(cli, cfg, s["pool"], FB.gpus_of_clone(c),
                                jobs=cli.jobs(), human=r.human, action_name=s["job"], suffix="；什么都没动")
        r.step(f"{s['job']}（{s['pool']}，端口 22→{s['port']}）")
        hid = C.fleet_host_id(s) or sid
        if C.is_scm_slot(s):
            R.begin(hid)
        r.human()
        new = submit_job(r, cli, sid, c, s["job"], s["pool"], wait_s, poll, slot=s)
        t1 = time.time() if t is None else t
        _record_running(r, s, new, "自动拉起", t1, forget_fn)
        log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"),
                     "msg": f"平台异常停机自动拉起：{label} 已重新提交，新作业 {_created(new)} 创建"}])
        r.step(f"{_created(new)} 创建")
        note = _after_running(r, cfg, s, ssh_fn, ssh_poll, ssh_wait_s, start_worker, ovr, probe)
        _finish_recover_try(sid, down_since, ok=True, err=None, t=t1)
        r.done(note)
        ok_msg = f"{label} 自动拉起完成：{note}"
        _notify_op([ok_msg], cat="fleet_ops")
        accts = _holder_notify_accounts(s)
        if accts:
            _notify_op([ok_msg], to=accts, cat="host_lease")
    except Exception as x:  # noqa: BLE001 — 失败即熔断转人工，绝不重试
        if isinstance(x, _AutoCancelled) and _run is not None:
            raise
        _finish_recover_try(sid, down_since, ok=False, err=str(x))
        note = _note("recover", s, s["label"] if s.get("mine") else s["holder"],
                     op().get("servers", {}).get(sid, {}))
        steps = op().get("steps") or []
        r.fail(x, note)
        step_name = steps[r.i]["name"] if r.i < len(steps) else "?"
        err_msg = f"{label} 自动拉起失败：停在「{step_name}」— {x}（需人工处理）。{note}"
        log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"), "msg": err_msg}])
        _notify_op([err_msg], cat="fleet_ops")
        accts = _holder_notify_accounts(s)
        if accts:
            holder_err = f"{label} 自动拉起失败：停在「{step_name}」— {x}（联系管理员处理）。{note}"
            _notify_op([holder_err], to=accts, cat="host_lease")


def run_ka(cfg: dict, cli, ids: list[str], ssh_poll: float = 30, ssh_wait_s: float = 300,
           probe=_probe, ssh_fn=None, forget_fn=None, start_worker=None, ovr=None, _run=None) -> None:
    """后台线程：给选的服务器开保活，不碰平台。上次探测报主机密钥变了的，先清掉旧密钥；先探一次，在跑实验或有未识别进程的不开。
    自用主机（续租停在最后一步时的「继续」）：等 ssh、拉起 worker、解除预备。"""
    ssh_fn = ssh_fn or F.ssh
    forget_fn = forget_fn or F.forget
    srv = {x["id"]: x for x in FB.slots(cfg)}
    sts = F._load_state()
    r = _run or _Run(0)
    try:
        r.mark("run")
        for k, sid in enumerate(ids):
            r.check("逐台开保活")
            s = srv[sid]
            if C.is_scm_slot(s):
                note = mine_up(s, ssh_fn, ssh_poll, ssh_wait_s, start_worker, ovr, lease_days=cfg.get("lease_days"))
            else:
                if "主机密钥" in str((sts.get(sid) or {}).get("error")):
                    forget_fn(s)
                st, what = probe(sid)
                if st in ("job", "unknown"):
                    raise P.PlatformError(f"{s['holder']}（{sid}）现在{F.NAMES[st]}（{what}），不开保活，免得和它抢 GPU")
                note = keepalive(s, cfg, ssh_fn, ssh_poll, ssh_wait_s)
                probe(sid)
            _srv(sid, op_id=r.op_id, ka=True)
            if k == len(ids) - 1:
                r.done(note)
            else:
                r.step(note)
    except Exception as x:  # noqa: BLE001
        r.fail(x)


def run_borrow(cfg: dict, cli, ids: list[str], until: float | None = None, projects=None, begin=None, light: bool = False,
               away: bool = False, account: str | None = None, _run=None) -> None:
    """后台线程：借来用（borrow.begin），每做完一步写进 op.json，页面上和别的操作一样显示进度；借不了就停在那一步。"""
    from . import borrow as B                     # borrow 在上层 import 本模块，这里只能延迟 import
    r = _run or _Run(0)
    try:
        r.mark("run")
        r.done((begin or B.begin)(ids[0], until, projects, step=r.step, light=light, away=away, account=account))
    except Exception as x:  # noqa: BLE001
        r.fail(x)


def _quota(jobs: list[dict], cfg: dict, pool: str, *, unlisted_gpus: dict | None = None, return_map: bool = False):
    """平台上与这个池同类（专用或公用）的运行中 GPU 卡数、上限、是否专用（return_map=True 时附带 {job_id: gpus}）。"""
    priv = FB.is_private(cfg, pool)
    n, by_jid = _pool_running_gpus(jobs, cfg, priv, unlisted_gpus=unlisted_gpus)
    lim = cfg.get("private_max") if priv else cfg.get("public_max")
    return (n, lim, priv, by_jid) if return_map else (n, lim, priv)


def _unlisted_ports(cli: P.Client, cfg: dict, jobs: list[dict], human, note=lambda m: None,
                    gpus_out: dict | None = None, probed_out: set[str] | None = None) -> list[tuple[str, int]]:
    """平台上运行中、看板没登记的作业占的端口（各取一次详情，每次隔几秒）：挑端口时避开。note(文字)：进度写给页面看。
    gpus_out：可选 dict，顺带写入各未登记作业从 roles 读到的 GPU 卡数汇总（零额外平台请求，供 _new_job 复核多卡配额）；
    probed_out：可选 set，记录已调用过 cli.roles 的作业 ID，避免配额复核阶段重复查询同一作业。"""
    known = {e.get("job_id") for e in boot().values()}
    own = {h.get("platform_job") for h in active_hosts() if h.get("platform_job")}
    todo = [j for j in jobs if _running(j) and j.get("id") not in known and j.get("taskName") not in own]
    out = []
    for k, j in enumerate(todo, 1):
        note(f"读第 {k}/{len(todo)} 个未登记作业（{j.get('taskName')}）的端口")
        human()
        roles = cli.roles(j["id"])
        for role in roles:
            d = from_detail({"workTaskRoleVOList": [role]})
            node = FB.ext_host(d.get("ip"), cfg)
            out += [(node, int(v)) for v in (d.get("ports") or {}).values() if node and str(v).isdigit()]
        jid = str(j.get("id") or "")
        if probed_out is not None and jid:
            probed_out.add(jid)
        g_sum = _roles_gpu_total(roles)
        if gpus_out is not None and g_sum is not None and jid:
            gpus_out[jid] = g_sum
    return out


def _old_job(r: _Run, cli: P.Client, kind: str, old: dict, ack, probe, probe_mine) -> tuple[dict | None, list[dict], str | None]:
    """关机、换人：核对要停掉的那台。先探一次（按 _need_ack 的规则，在跑、未识别、没探到的要勾过确认），再在平台上找到它运行中的作业。
    返回 (作业, 角色, 探到的状态)。关机时连不上、平台上也没有它运行中的作业（多半已被平台停掉）：作业 None，只在看板上标关机。"""
    if pending := _unresolved(_ready_boot([old["id"]]).get(old["id"], {})):
        raise P.PlatformError(_pending_notice(pending))
    if C.is_fleet_worker_managed(old):
        hid = C.fleet_host_id(old) or old["id"]
        st, what = probe_mine(hid, borrowed=F.borrowed(old)) if probe_mine is _probe_mine else probe_mine(hid)
    else:
        st, what = probe(old["id"])
    _need_ack(kind, old, st, what, ack, "什么都没动", _lw(old))
    r.human()
    r.check("查找旧作业")
    run = [j for j in _same_jobs(cli.jobs(old["job"]), old["job"], old["pool"]) if _running(j)]
    if not run and kind == "off" and st == "down" and not old.get("mine"):
        return None, [], st
    if not run:
        raise P.PlatformError(f"平台上没有运行中的 {old['job']}（{old['pool']}）；什么都没动"
                              + ("：连不上的服务器先点「关机」（平台上已没有它的作业时直接删掉登记），再在这个池点「+ 开新的」" if st == "down" and kind in ("swap", "move") else ""))
    oj, roles, why = find_job(cli, run, old, r.human)
    if oj is None:
        raise P.PlatformError(f"{why}；什么都没动")
    return oj, roles, st


def _new_job(r: _Run, cli: P.Client, cfg: dict, old: dict | None, oj: dict | None, prev: dict | None, pool: str | None, name: str, tcp,
             *, kind: str = "swap", spec: str | None = None, gpus: int | None = None) -> dict:
    """换人、换节点、开机：拼好要提交的新作业并逐项核对（不提交）。模板：换人/换节点克隆旧作业，开机用这个池的模板作业；
    数配额、定作业名（同名在跑就加后缀）、挑端口（接替的那台的端口优先，没登记的运行中作业占的也避开）、核对规格与卡数、挂载卷、镜像。
    返回 {job 作业名, pool, port, c 克隆配置, nodes 池的节点, spec, spec_name, gpus, note 核对步骤的说明}；有一项不对就抛错，什么都没动。"""
    pl = prev["pool"] if prev else pool
    if old:
        r.human()
        base = cli.clone(oj["id"])
        if not base or not P.clone_port_ok(base, old["port"]):
            raise P.PlatformError(f"克隆出的配置端口不是 22→{old['port']}（作业 {oj['id']}）；什么都没动")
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
    jobs = cli.jobs()
    # 与 compose / preview 完全同源地核算提交后的总卡数（覆盖多 role 模板下每个 role 写入 allocatedQuantity 的场景）
    final_gpus = FB.gpus_of_clone(FB.compose(base, "tmp", None, None, P.PORTS[0], spec=target_spec,
                                             gpus=req_gpus if kind == "open" else None))
    n, lim, priv, by_jid = _quota(jobs, cfg, pl, return_map=True)
    old_gpus = (by_jid.get(str(oj.get("id") or "")) if oj else None) or (orig_gpus if old else 0)
    after = max(0, n - (old_gpus if old else 0)) + final_gpus
    if lim is not None and after > lim:
        raise P.PlatformError(f"{'专用' if priv else '公用'}池运行中 {n} 卡（上限 {lim} 卡），再开 {final_gpus} 卡会超（开完 {after} 卡）；什么都没动")
    job = FB.job_name(name, FB.taken_jobs(cfg, old["job"] if old else None,
                                          [j.get("taskName") for j in jobs if _running(j) and (not oj or j.get("id") != oj.get("id"))]))
    nodes = FB.pool_nodes(cfg, pl)
    unlisted_gpus: dict[str, int] = {}
    probed_ids: set[str] = set()
    used = FB.used_ports(cfg, _unlisted_ports(cli, cfg, jobs, r.human, lambda m: r.mark("run", m),
                                              gpus_out=unlisted_gpus, probed_out=probed_ids))
    if lim is not None:
        _enforce_pool_quota(cli, cfg, pl, final_gpus, jobs=jobs,
                            old_jid=oj.get("id") if (old and oj) else None,
                            old_fallback_gpus=orig_gpus if old else 0,
                            unlisted_gpus=unlisted_gpus, probed_ids=probed_ids,
                            human=r.human, suffix="；什么都没动")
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
            + (f"，规格 {sp_label}" if sp_label else "") + (f"，{final_gpus} 卡" if final_gpus and final_gpus > 1 else "") + f"，端口 {port}（{why}）"}


def _mark_off(hosts: dict, old: dict, oj: dict | None, t1: float, *, drop: bool = True) -> None:
    """旧作业已停（或平台上已没有它）：自用主机在主机清单里标成已归还（看板不再连它、不起 worker，之后可在别处开回来）；
    组内服务器关机（drop）时删掉登记（_drop，#632）；换人、换节点先留着登记（_adopt 要在原块上改 holder），新服务器没登记上就出错时 run_swap 再删。记 fleet_off。"""
    sid = old["id"]
    # 上次核对存的运行中作业里删掉它：预览（taken_jobs）不再当它的名字占着。停了的按作业 id；平台上已没有它（oj 为空）的，
    # _old_job 刚读的列表里这个池已没有这个名字在运行，存着的同名同池的行都是过时的
    gone = (lambda x: x.get("id") == oj.get("id")) if oj else (lambda x: x.get("name") == old["job"] and x.get("pool") == old["pool"])
    F.edit_state("platform.json", lambda d: d.get("running") is not None and d.update(running=[x for x in d["running"] if not gone(x)]))
    if old.get("mine"):
        hosts["return_mine"](sid)
    elif drop:
        _drop(hosts, old, {"t": round(t1), "holder": old["holder"]}, oj)
    F._event("fleet_off", sid, f"{old['holder']}（{sid}）关机：" + (f"{_created(oj)} 创建的作业已停" if oj else "平台上已没有它的作业")
             + ("，自用主机已标成归还" if old.get("mine") else "，已从清单删掉登记" if drop else ""), t1, old["holder"])


def _drop(hosts: dict, s: dict, rec: dict, oj: dict | None = None) -> None:
    """组内服务器关了机就删掉登记（#632，维护者 12-04 定：不收起、不留关机的卡）：boot.json 这一台记 dropped
    （rec 的关机时刻 t 与当时的使用人 holder，加端口、池与 ssh 目标：开新的时 fleetboot.back_port 沿用端口，fleetboot.ext_host 换算节点地址），
    开机参数留着当池的模板作业与新的人默认；再从主机清单删掉 [[fleet.servers]] 这一块（hosts["remove"]，即 config.remove_fleet_server）。
    先记 pending 再删、删成了才去掉：删块出错时这次报错，主看板下一轮 finish_drops 再删。"""
    _edit_boot(lambda b: _mark_dropped(b, s, rec, oj, pending=True))
    hosts["remove"](s["id"])
    _forget_id(s["id"])
    _edit_boot(lambda b: _unpend(b, s["id"]))


def _forget_id(sid: str) -> None:
    """这台从清单删掉了（关机删登记、换人换节点换了 id）：本机按它的 id 记的平台操作状态一并去掉——自动续租与自动拉起的豁免、熔断、提醒与冷却，
    预备续租的进度（renew.json），上次平台核对里这台的 stopped 与提示（_clear_stopped，#640）。之后同一个 id 开回来（可能是别人、新作业）从头算，不沿用上一台的「本期不续」「不自动拉起」「预备续租」（#632）。
    使用记录（hours、series）、事件与审计不动；共享盘上这台目录下的临时指令与队列在开回来时清（run_swap 按 conn["reused"]）。"""
    if sid in boot():
        _edit_boot(lambda b: _reset_registration(b.get(sid, {})))
    for name in ("auto_renew.json", "auto_recover.json"):
        if F.state_file(name).exists():
            F.edit_state(name, lambda d: [v.pop(sid, None) for v in d.values() if isinstance(v, dict)])
    if any(sid in v for v in R.state().values() if isinstance(v, dict)):
        R._update(lambda st: [v.pop(sid, None) for v in st.values() if isinstance(v, dict)])
    _clear_stopped(sid)


def _mark_dropped(b: dict, s: dict, rec: dict, oj: dict | None = None, *, pending: bool) -> None:
    e = b.setdefault(s["id"], {})
    _reset_registration(e)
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
    out = []
    for sid in todo:
        if sid in reg:
            C.remove_fleet_server(sid)
            out.append(f"{reg[sid].get('holder')}（{sid}）已关机，从清单删掉登记")
        _forget_id(sid)
        _edit_boot(lambda b, k=sid: _unpend(b, k))
    return out


def migrate_off(t: float | None = None) -> None:
    """可删（#632 迁移）：部署后主看板的组内探测线程跑过一轮就删，最晚 2026-12-18（连同 serve.Fleet.tick 里调它的那一行）。
    #632 之前关机只在 boot.json 记 off、登记留着：把 off 换成 dropped（端口、池、ssh 取登记，已不在清单里的取开机参数；还登记着的记 pending），
    删登记交给紧接着的 finish_drops（删不成下一轮再删）。只认旧键 off，换完不再触发；有平台操作在做时这轮不动。"""
    if op().get("active") or not any(isinstance(e.get("off"), dict) for e in boot().values()):
        return
    reg = {x["id"]: x for x in (F.conf() or {"servers": []})["servers"]}
    now = round(time.time() if t is None else t)

    def upd(b):
        for sid, e in b.items():
            if isinstance(o := e.get("off"), dict):
                s = reg.get(sid) or {"id": sid, "pool": e.get("pool"), "port": (e.get("ports") or {}).get("22") or 0}
                _mark_dropped(b, s, {"t": o.get("t") or now, "holder": o.get("holder") or e.get("holder")}, pending=sid in reg)
    _edit_boot(upd)


def _adopt(r, cfg: dict, kind: str, prev: dict | None, roles: list[dict], plan: dict, nj: dict, name: str, hosts: dict, t1: float, to_me: bool) -> tuple[dict, dict]:
    """新作业已在运行：读它的详情定下 ssh 目标与端口、这台的 id，改主机清单（换人改 holder，开新的加一块；换给自己就把这台移成自用主机），
    写开机参数，记 fleet_boot，连接信息写进 op.json。返回 (新服务器, 连接信息)。"""
    pl = plan["pool"]
    d = from_detail({"workTaskRoleVOList": r.verified[prev["id"] if prev else "new"][1], "poolName": pl, "createTime": nj.get("createTime")})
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

    def upd(b):
        if prev and prev["id"] != nsid:
            b.pop(prev["id"], None)
        x = b.setdefault(nsid, {})
        _reset_registration(x)  # 换人、换节点或复用已归还的编号，新登记不继承旧提交
        if d0 := x.pop("dropped", None):
            reused.append(d0.get("holder"))
        x.update(d, holder=name, job=job, job_id=nj.get("id"), created=nj.get("createTime"), clone=plan["c"], clone_job=nj.get("id"),
                 clone_t=round(t1), src={"swap": "换人", "move": "换节点", "open": "开机"}[kind], t=round(t1))
    _edit_boot(upd)
    if not to_me:
        F.sync_started(nsid, parse_time(nj.get("createTime")) or t1)
    _clear_stopped(nsid)
    if kind == "move":
        was = f"，原节点 {prev['id']}" if prev and prev["id"] != nsid else ""
        msg = f"{name}（{nsid}）换节点：新作业 {_created(nj)} 创建{was}"
    else:
        was = f"，接替 {prev['holder']}（{prev['id']}）" if prev and (prev["holder"] != name or prev["id"] != nsid) else ""
        msg = f"{name}（{nsid}）开机：新作业 {_created(nj)} 创建{was}"
    F._event("fleet_boot", nsid, msg + (f"，作业名 {job}" if job != name else "") + ("，接成自用主机" if to_me else ""), t1, name)
    conn = {"sid": nsid, "holder": name, "cmd": f"ssh -p {nport} {node}", "image": FB.summary(plan["c"])["image"],
            "spec": plan.get("spec_name") or FB.summary(plan["c"])["spec"], "gpus": FB.summary(plan["c"])["gpus"],
            "mine": to_me, "reused": bool(reused)}
    _edit_op(r.op_id, lambda st: st.update(conn=conn))
    return new, conn


def _mine_host_spec(hid: str, tgt: dict) -> dict:
    """接成自用主机后的主机配置（含 worker_home 与 python）：优先从主机清单读，测试打桩未改清单时照模板补齐。"""
    found = next((h for h in C.active_hosts() if str(h["id"]) == hid), None)
    if found is not None:
        return found
    tpl = C._guest_tpl(C.all_hosts())
    return C.host_defaults({**{k: tpl[k] for k in ("python", "data_root", "worker_home", "ka_bin") if k in tpl}, **tgt})


def run_swap(cfg: dict, cli: P.Client | None, ids=(), kind: str = "swap", person: str | None = None,
             pool: str | None = None, spec: str | None = None, gpus: int | None = None, ack=(), password=P.password,
             pace: float = 3, poll: float = 20, fast: float = 6, wait_s: float = 900, ssh_poll: float = 30, ssh_wait_s: float = 900,
             probe=_probe, probe_mine=_probe_mine, ssh_fn=None, forget_fn=None, tcp=None, hosts=None, t: float | None = None,
             account: str | None = None, clear_ovr=None, client_factory=None, _run=None) -> None:
    """后台线程：关机（off）、换人（swap：同一个池，停旧作业后立刻开新的，沿用端口，可选换规格）、
    换节点（move：同人同池，停旧作业后立刻按新规格开新的，端口按现有规则挑）、开机（open：在一个池开新的，可选规格；关了机的已删掉登记，#632）。
    登录 → 核对（_old_job：探旧服务器、在平台上找到旧作业；_new_job：拼好新作业并逐项核对），有一项不对就什么都不动 →
    停旧作业（stop_job，停旧到提交新之间每 fast 秒查一次，空档只有十几秒；停下就记关机或归还，_mark_off）→ 关机到此为止（删掉登记）；
    提交新作业、等运行（submit_job）→ 登记新服务器（_adopt）→ 等 ssh、开保活 → 给出连接命令。出错停在那一步，不自动重试。
    旧服务器可以是自用主机：worker 有任务在跑就拒绝（先在主机页暂停队列），停了作业后标成已归还；
    新的使用人是自己时（或自用主机换节点），开好的服务器接成自用主机（也先开保活，worker 由看板下一轮采集拉起），并清掉同 id 遗留的借用指令（guest、target=borrow 的 deadline）。
    关机时连不上、平台上也没有它运行中的作业：直接删掉登记。换人、换节点停了旧作业、新服务器还没登记上就出错时，旧的那台也删掉登记（_drop）。
    hosts：改主机清单的函数（holder、add、remove 管组内服务器，add_mine、return_mine 管自用主机），测试替换用。"""
    ssh_fn, forget_fn, tcp = ssh_fn or F.ssh, forget_fn or F.forget, tcp or FB.tcp_open
    ovr_run = (lambda h, cmd: ssh_fn(h, cmd)[:2]) if ssh_fn is not F.ssh else None
    hosts = hosts or {"holder": C.set_fleet_holder, "add": C.add_fleet_server, "remove": C.remove_fleet_server,
                      "add_mine": lambda *a: C.add_mine_host(*a)[1],
                      "return_mine": lambda hid: C.set_returned(hid, fmt_time(time.time(), year=True))}
    srv = {x["id"]: x for x in FB.slots(cfg)}
    sid0 = ids[0] if ids else None
    old = srv[sid0] if sid0 and kind in ("off", "swap", "move") else None      # 要停掉的服务器
    prev = old                                                                 # 新作业接替的服务器（换人/换节点：旧服务器；开机开的是新的）
    key = sid0 or "new"                                                        # op.json 里这一台进度的键
    name = old["holder"] if kind == "move" and old else (person or (prev or {}).get("holder"))
    r = _run or _Run(pace)
    ovr_fn = r.remote(clear_ovr or clear_overrides)
    stopped, touched = False, []                                               # 旧作业停了；_adopt 已改过主机清单（改 holder、加新的、删旧的）：出错时据此决定删不删旧登记

    def track(f):
        def g(*a):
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
                r.step(f"连不上，平台上也没有运行中的 {old['job']}（{old['pool']}）")
                _mark_off(hosts, old, None, time.time() if t is None else t)
                r.done("平台上已没有它的作业，已从清单删掉登记")
                return
            notes.append(f"{old['holder']}：{_created(oj)} 创建，现在{F.NAMES.get(st, '没探到')}")
        to_me = False
        if kind != "off":
            if kind == "move":
                to_me = bool(old.get("mine"))
            else:
                actor, error = person_of(account)
                if error:
                    raise P.PlatformError(error)
                to_me = bool(name and actor and name.casefold() == actor.casefold())
                if to_me:
                    name = actor
            plan = _new_job(r, cli, cfg, old, oj, prev, pool, name, tcp, kind=kind, spec=spec, gpus=gpus)
            notes.append(plan["note"])
        r.step("；".join(notes))
        if old:
            stop_job(r, cli, key, oj, old["job"], wait_s, fast)
            stopped = True
            _mark_off(hosts, old, oj, time.time() if t is None else t, drop=kind == "off")
            if kind == "off":
                r.done("已停；自用主机已标成归还，看板不再连它" if old.get("mine") else "已停；已从清单删掉登记（开机参数、事件与用量留着）")
                _notify_op([f"{old['holder']}（{sid0}）关机完成"], cat="fleet_ops")
                return
            r.step(f"{_created(oj)} 创建的已停")
        else:
            r.human()
        nj = submit_job(r, cli, key, plan["c"], plan["job"], plan["pool"], wait_s, poll)
        r.human()
        r.check("登记新作业")
        new, conn = _adopt(r, cfg, kind, prev, roles, plan, nj, name, {**hosts, **{k: track(hosts[k]) for k in ("holder", "add", "add_mine", "remove")}},
                           time.time() if t is None else t, to_me)
        r.step(f"{_created(nj)} 创建，{new['id']}" + ("（自用主机）" if conn["mine"] else ""))
        # 接成自用主机的用 fleetboot.mine 里那一项（与续租同口径）：它带着拉起 worker 用的那份 known_hosts。
        # forget 删掉里面这个 host:port 的旧条目（同一 ssh 与端口开回来时旧容器的密钥还在，accept-new 会拒连），
        # 等 ssh 的那次连接把新密钥记回那份（#109：记进状态目录的话，worker 复用长连接不核对，实验会话裸 ssh 被拒）
        tgt = next((s for s in FB.mine(cfg) if s["id"] == new["id"]), new) if conn["mine"] else new
        ovr_cleared, ovr_msg, mine_h = False, "", None
        if conn["mine"]:
            mine_h = _mine_host_spec(new["id"], tgt)
            ovr_cleared, ovr_msg = ovr_fn(new["id"], home=mine_h["worker_home"], borrow_only=not conn.get("reused"), skip={new["id"]}, ssh_fn=ovr_run)
        forget_fn(tgt)
        r.check("开机善后")
        note = keepalive(tgt, cfg, r.remote(ssh_fn), ssh_poll, ssh_wait_s)
        _srv(key, op_id=r.op_id, ka=True)
        if conn["mine"]:
            if not ovr_cleared:
                ovr_cleared, ovr_msg = ovr_fn(new["id"], home=mine_h["worker_home"], borrow_only=not conn.get("reused"), target=mine_h, ssh_fn=ovr_run)
            if ovr_cleared and ovr_msg.startswith("已清"):
                note += f"；{ovr_msg}"
                log(f"接成自用主机 {new['id']}：{ovr_msg}")
            elif not ovr_cleared:
                log(f"接成自用主机 {new['id']}：未能清理遗留借用指令：{ovr_msg}")
            note += "；看板下一轮采集时拉起 worker"
        else:
            _probe(new["id"], suppress_up=True) if probe is _probe else probe(new["id"])
            from . import overview as O
            from .config import _member_account
            from .users import people_of
            if kind == "swap" or conn.get("reused"):    # 换人、开回关机删掉的同一个 id：前任留在这台目录下的队列与临时指令清掉，只留新使用人的
                acct = _member_account(new.get("holder"), people_of())
                q_pol = {"keep_projects": O._member_allowed_projects(acct) if acct else set(), "rm_sched": True}
                mine_h = _mine_host_spec(new["id"], new)
                ovr_fn(new["id"], home=mine_h["worker_home"], borrow_only=not conn.get("reused"), target=mine_h, ssh_fn=ovr_run, clear_queues=q_pol)
            O.clear_sent(new["id"])
            O.clear_relaunch(new["id"])
        r.done(note)
        _notify_op([f"{name}（{new['id']}）{'换节点' if kind == 'move' else '开机'}完成：{conn['cmd']}"], cat="fleet_ops")
    except Exception as x:  # noqa: BLE001 — 停在出错的那一步，页面写明这一台此刻的状态
        if stopped and not touched and kind in ("swap", "move") and not old.get("mine"):
            try:                                     # 旧作业停了、主机清单还没被 _adopt 动过：旧的那台与关机一样删掉登记，要接着开就在池里「+ 开新的」（#632）
                _drop(hosts, old, {"t": round(time.time() if t is None else t), "holder": old["holder"]}, oj)
            except Exception as y:  # noqa: BLE001 — 删登记没成只记下，原来的错照常报
                log(f"{OP_NAMES[kind]} {sid0} 停下后没删成登记：{y!r}")
        note = _note(kind, old, name, op().get("servers", {}).get(key, {}))
        r.fail(x, note)
        _notify_op([f"{name or key} {OP_NAMES[kind]}停下：{x}"], cat="fleet_ops")


# ---------- 平台登录态低频探活与两段式自动续租（#319） ----------
def _same_period(end1, end2) -> bool:
    return bool(end1 and end2 and abs(float(end1) - float(end2)) < LEASE_PERIOD_TOL_S)


def _holder_notify_accounts(s: dict) -> list[str]:
    """复用 fleet.holder_notify_accounts 唯一实现（#486/#489）。"""
    return F.holder_notify_accounts(s)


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
    hid = C.fleet_host_id(s) or str(s.get("id") or "")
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
    for ph_s, aliases in hid_aliases.items():
        rr = res_map.get(ph_s)
        if (aliases & bset) or (isinstance(rr, dict) and rr.get("mode") == "drain" and rr.get("state") != "held"):
            out.append(ph_s)
    return sorted(out)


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
            return end, False, "worker 状态不可用", True, "worker 状态不可用"
        st, work = FB.worker_probe_state(e, borrowed=F.borrowed(s))
        lw = (e or {}).get("lw") or (F.server_lw(fst) if not s.get("mine") else None)
        what = "、".join(w["label"] for w in work if w.get("label"))
        summary = what or F.NAMES.get(st, str(st or "状态未知"))
        if st not in ("idle", "keepalive"):
            if st == "job":
                why = f"在跑任务（{what}）" if what else "在跑任务"
            elif st == "unknown":
                why = f"有外部 GPU 进程（{what}）" if what else "有外部 GPU 进程"
            else:
                why = F.NAMES.get(st, str(st or "状态未知"))
            return end, False, summary, True, why
        if pid is not None:
            loss = R.loss_of((e or {}).get("status"))
            if loss is None and isinstance(renew_st, dict):
                loss = (renew_st.get("loss") or {}).get(hid)
            if loss and loss.get("fatal"):
                return end, False, summary, True, f"存在不可自愈本地文件依赖（{R._names(loss['fatal'])}），需人工处理"
            ignore_lw = True
        else:
            ignore_lw = bool(cfg.get("auto_renew_ignore_mine_lw") and s.get("mine"))
        if lw and lw.get("risk") and not ignore_lw:
            gb = (lw.get("user") or 0) + (lw.get("shm") or 0)
            return end, False, summary, True, f"本地盘写入 {gb:.1f} GiB"
        return end, True, summary, True, None
    end = F.lease_end(fst, cfg, host=e, boot_rec=boot_rec)
    smp = fst.get("sample") or {}
    lw = F.server_lw(fst)
    low_load = _fleet_low_load(smp, cfg)
    summary = F._brief_work(smp) if smp.get("work") else F.NAMES.get("down" if fst.get("down") else smp.get("state"), "状态未知")
    if smp and not low_load and smp.get("state") in ("idle", "keepalive"):
        summary = f"{summary}（CPU/内存高负载）"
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


def _active_slots(cfg: dict, hosts: list[dict] | None = None) -> tuple[list[dict], dict[str, dict], dict[str, dict]]:
    """全部受管 SCM 主机（自用 + 组内；关了机的已从清单删掉，#632；还没删成的 drop_pending 也不算，自动续租、自动拉起都不碰它）、
    按 id 索引的快照 hosts 与组内探测 state。"""
    hosts_list = hosts if hosts is not None else (snapshot().get("hosts") or [])
    hosts_by_id = {e["id"]: e for e in hosts_list if e.get("id")}
    fleet_sts = F._load_state()
    b = boot()
    return [s for s in FB.slots(cfg) if not drop_pending(b.get(s["id"]))], hosts_by_id, fleet_sts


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
    def f(d):
        tried = d.setdefault("tried", {})
        cur = tried.get(sid)
        if not isinstance(cur, dict) or not _same_period(cur.get("lease_end"), end):
            cur = {"lease_end": end}
        cur[mode] = {"t": ts, "ok": None, "err": None}
        tried[sid] = cur
    F.edit_state("auto_renew.json", f)


def _unmark_auto_try(sid: str, end: int, mode: str) -> None:
    """start() 遇瞬态锁忙未启动后台线程时撤回本次尝试占位，绝不消耗本期尝试配额。"""
    def f(d):
        tried = d.get("tried")
        if not isinstance(tried, dict):
            return
        cur = tried.get(sid)
        if not isinstance(cur, dict) or not _same_period(cur.get("lease_end"), end):
            return
        if (cur.get(mode) or {}).get("ok") is not None:
            return
        cur.pop(mode, None)
        if not any(k in cur for k in ("gentle", "force")):
            tried.pop(sid, None)
    F.edit_state("auto_renew.json", f)


def _finish_auto_try(sid: str, end: int | None, mode: str, *, ok: bool, err: str | None, t: float | None = None) -> None:
    now = round(time.time() if t is None else t)
    def f(d):
        tried = d.setdefault("tried", {})
        cur = tried.get(sid)
        if not isinstance(cur, dict) or (end and not _same_period(cur.get("lease_end"), end)):
            cur = {"lease_end": end}
        prev = cur.get(mode) if isinstance(cur.get(mode), dict) else {}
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
    def f(d):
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


def probe_session(cfg: dict | None = None, *, hosts: list[dict] | None = None, t: float | None = None, client=None) -> dict:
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
            def upd_err(d, err=err):
                with LOCK:
                    if client is None and SESS.get("cli") is not cli:
                        return
                d.update(probe_t=round(now), probe_err=err)
            F.edit_state("session_probe.json", upd_err)
            return {"action": "error", "error": err}
        if isinstance(rows, list):
            FB.merge_pool_rows(rows, now)                 # 零额外平台请求：顺手把探活拿回的池余量落盘（#328）
        def upd(d):
            with LOCK:
                if client is None and SESS.get("cli") is not cli:
                    return
            d.update(probe_t=round(now), probe_err=None, lost_at=None, lost_why=None, lost_kind=None)
            if pre_targets:
                d.setdefault("pre_probed", {}).update(pre_targets)
        F.edit_state("session_probe.json", upd)
        return {"action": "ok", "pre": sorted(pre_targets)}


def _cool_relogin(sess, now, cool_s, kick_ts, gen0):
    """异地互踢进入冷却，若管理员已退出则丢弃旧世代的决定。"""
    until_cool = round(now + cool_s)
    why = f"短时间内再次被异地登录踢下线，暂停自动续登 {sess['cool_min']} 分钟，请核查共用账号是否在别处使用"
    aborted_cool = False
    state_dir = str(F.state_dir())

    def upd(d):
        nonlocal aborted_cool
        with LOCK:
            if int(SESS.get("gen") or 0) != gen0 or _is_mem_manual_logout(state_dir):
                aborted_cool = True
                return
        r = d.setdefault("relogin", {})
        r.update(cooldown_until=until_cool, cooldown_why=why, kick_ts=kick_ts)
    F.edit_state("session_probe.json", upd)
    if aborted_cool:
        return {"action": "skip", "reason": "manual_logout"}
    log_events([{"kind": "login", "msg": f"平台自动续登进入冷却：{why}"}])
    return {"action": "cooldown", "until": until_cool, "error": why}


def auto_relogin_tick(cfg: dict | None = None, *, hosts: list[dict] | None = None, t: float | None = None,
                      password=P.password, client_factory=None) -> dict:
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
                    why = f"平台登录令牌有效期过短（距上次登录不足 {RELOGIN_MIN_GAP_S // 60} 分钟即自然到期），已熔断暂停自动续登"
                    if not _trip_relogin(why, kind="short_token", t=now, expect_gen=gen0):
                        return {"action": "skip", "reason": "manual_logout"}
                    return {"action": "tripped", "kind": "short_token", "error": why}
                reason = "expiring"
            else:
                rl = ps.get("relogin") if isinstance(ps.get("relogin"), dict) else {}
                kick_ts = [int(x) for x in (rl.get("kick_ts") or []) if isinstance(x, (int, float)) and now - float(x) <= RELOGIN_STORM_WIN_S]
                cool_s = int(sess["cool_min"]) * 60
                if len(kick_ts) >= RELOGIN_STORM_MAX:
                    why = f"近 {RELOGIN_STORM_WIN_S // 3600} 小时内多次被异地登录踢下线，已熔断暂停自动续登，请核查共用账号是否在别处使用"
                    if not _trip_relogin(why, kind="kick_storm", t=now, expect_gen=gen0):
                        return {"action": "skip", "reason": "manual_logout"}
                    return {"action": "tripped", "kind": "kick_storm", "error": why}
                if kick_ts and (now - kick_ts[-1]) < cool_s:
                    return _cool_relogin(sess, now, cool_s, kick_ts, gen0)
                reason = "expired"
        else:
            if in_min_gap:
                return {"action": "skip", "reason": "min_gap"}
            reason = "init"
        try:
            _auto_login(cfg, reason=reason, trigger="auto", password=password, client_factory=client_factory,
                        t=now, _claimed=True, expect_gen=gen0)
        except C.ConfigError:
            return {"action": "skip", "reason": "standby"}
        except (P.PlatformError, OSError, http.client.HTTPException) as x:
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
        return {"action": "ok", "reason": reason}


def session_notices(cfg: dict | None = None, hosts: list[dict] | None = None, *, t: float | None = None) -> list[str]:
    """平台登录态节制提醒（#319、#748、#917、#934）：
    - 自动续登已熔断（tripped）：按 tripped:<tripped_at> 去重推一次性告警（无密码且未开自动运维且无临期主机且未曾登录时不打扰）；
    - 自动续登退避自愈（backoff）：首次瞬态失败（attempts == 1）仅在存在 24h 内临期主机时立即推送，否则静默仅页面黄条展示；连续失败 >= 2 次立即按轮次去重推送；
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
    auto_on = auto_renew or auto_recover
    boots = boot()
    due = []
    for s in slots:
        end, _, _, _, _ = _host_lease_and_state(s, cfg, hosts_by_id, fleet_sts, boots=boots, pool_map=pool_map)
        if end and 0 < end - now <= SESSION_NOTIFY_DUE_S:
            label = s["label"] if s.get("mine") else f"{s['holder']}（{s['id']}）"
            due.append((end, f"{label} 约剩 {max(0.1, (end - now) / 3600):.1f} 小时"))
    due.sort(key=lambda x: x[0])
    due_tail = ("；临期主机：" + "、".join(x[1] for x in due[:4]) + (f" 等 {len(due)} 台" if len(due) > 4 else "")) if due else ""
    auto_label = (
        "自动续租与自动拉起" if (auto_renew and auto_recover)
        else ("自动拉起" if auto_recover else ("自动续租" if auto_renew else "平台操作"))
    )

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
        why = sess.get("tripped_why") or "未知原因"
        return _emit(
            f"tripped:{round(sess.get('tripped_at') or 0)}",
            f"平台自动续登已熔断：{why}{due_tail}；请排查后到看板点「重新连接」恢复",
        )
    if rl_st == "backoff":
        bo = sess.get("backoff") or {}
        att = int(bo.get("attempts") or 0)
        mx = int(bo.get("max_attempts") or len(RELOGIN_BACKOFF_DELAYS))
        next_at = bo.get("next_retry_at")
        why = bo.get("last_error") or "瞬态网络或平台故障"
        if att <= 1 and not due:
            return []
        next_txt = f"将于 {fmt_time(next_at)} 自动重试" if next_at else "待自动重试"
        nkey = f"backoff:{att}:{round(next_at or 0)}{':due' if (att <= 1 and due) else ''}"
        return _emit(
            nkey,
            f"平台自动续登遇瞬态故障（第 {att}/{mx} 次，{next_txt}）：{why}{due_tail}；可等待自动恢复或到看板点「重新连接」",
        )
    if rl_st == "cooldown":
        why = sess.get("cooldown_why") or "短时间内被异地登录踢下线"
        until_t = sess.get("cooldown_until")
        until_txt = f"（冷却至 {fmt_time(until_t)}）" if until_t else ""
        return _emit(
            f"cooldown:{round(until_t or 0)}",
            f"平台自动续登已暂停{until_txt}：{why}{due_tail}",
        )
    if rl_st == "ok":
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
            f"平台登录将于 {fmt_time(sess['until'])} 过期（约剩 {left_h:.1f} 小时）{due_tail}；请到看板点「重新连接」或开启自动续登免中断{auto_label}",
        )
    if st == "expired":
        nkey = f"expired:{round(sess['lost_at'] or 0)}"
        return _emit(
            nkey,
            f"平台登录已失效{due_tail}；{auto_label}已暂停，请到看板点「重新连接」或开启自动续登",
        )
    nkey = f"none:{int(now // (6 * 3600))}"
    hint = "当前已手动退出平台登录" if rl_st == "manual_logout" else "当前未登录平台"
    return _emit(nkey, f"{hint}{due_tail}；{auto_label}已暂停，请到看板点「重新连接」恢复")


def _auto_alert(out, notify_fn):
    """管理员汇总与持有人定向告警共用续租、拉起两条路径的分发规则。"""
    def alert(s: dict, msg: str, holder_msg: str | None = None) -> None:
        out.append(msg)
        accts = _holder_notify_accounts(s)
        if accts:
            hmsg = holder_msg or msg
            if notify_fn is not None:
                notify_fn([hmsg], to=accts)
            else:
                notify([hmsg], to=accts, cat="host_lease")
    return alert


def auto_renew_tick(cfg: dict | None = None, hosts: list[dict] | None = None, *, t: float | None = None,
                    start_fn=None, notify_fn=None, ovr_fn=None, grace_stop_fn=None) -> list[str]:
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
    cands = _renew_candidates(cfg, slots, hosts_by_id, fleet_sts, pool_map, hosts_cfg, boots, rst, now)
    if not cands:
        return []
    out: list[str] = []
    use_ovr = ovr_fn or R._ovr

    alert = _auto_alert(out, notify_fn)

    for left, end, s, is_idle, summary, worker_side, pid in cands:
        sid = s["id"]
        hid = C.fleet_host_id(s) or sid
        is_scm = C.is_scm_slot(s)
        label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
        if _skip_period(ar, sid, hid, end):
            continue
        gentle_rec = _tried_mode(ar, sid, end, "gentle")
        force_rec = _tried_mode(ar, sid, end, "force")
        if (gentle_rec and gentle_rec.get("ok") is True) or (force_rec and force_rec.get("ok") is True):
            continue
        warned = ar["warned"].get(sid) or {}
        same_warn = _same_period(warned.get("lease_end"), end)

        # S4-c：临期强续保卡（与第一段按段独立熔断，且豁免池级 max_draining=1 防掉卡）
        if force_s > 0 and left <= force_s:
            if force_rec is not None:
                continue
            if not logged_in:
                if _platform_busy():
                    break
                if not (same_warn and warned.get("kind") == "auth_lost"):
                    F.edit_state("auto_renew.json", lambda d, sid=sid, end=end: d.setdefault("warned", {}).__setitem__(
                        sid, {"lease_end": round(end), "kind": "auth_lost", "t": round(now)}))
                    left_m = max(1, round(left / 60))
                    msg = f"{label} 强续受阻：剩 {left_m} 分钟到期（{fmt_time(end)}），平台登录已失效，请到看板检查自动续登状态或手动续租"
                    holder_msg = f"{label} 强续受阻：剩 {left_m} 分钟到期（{fmt_time(end)}），平台登录已失效，联系管理员续租"
                    log_events([{"kind": "lease", "host": sid, "who": s.get("holder"), "msg": msg}])
                    alert(s, msg, holder_msg)
                continue
            _start_force_renew(cfg, s, label, left, end, summary, now, start_fn, alert, _decision_identity(s, boots))
            break

        # S4-a：到期前 force_warn_min 分钟预警（发完预警后不阻断落入 S4-b 优雅停或 S3 温和续租，#326/#908）
        if warn_s > 0 and left <= warn_s:
            if not (same_warn and warned.get("kind") in ("force_warn", "auth_lost")):
                F.edit_state("auto_renew.json", lambda d, sid=sid, end=end: d.setdefault("warned", {}).__setitem__(
                    sid, {"lease_end": round(end), "kind": "force_warn", "t": round(now)}))
                left_m = max(1, round(left / 60))
                fm = int(cfg.get("force_renew_min", 30))
                force_at = f"（预计 {fmt_time(end - force_s, date=False)} 强续）" if force_s > 0 else ""
                msg = f"{label} 即将强续：剩 {left_m} 分钟到期（{fmt_time(end)}，{summary}），到期前 {fm} 分钟自动强续{force_at}；不续去看板标「本期不续」"
                holder_msg = f"{label} 即将强续：剩 {left_m} 分钟到期（{fmt_time(end)}，{summary}），到期前 {fm} 分钟自动强续；不续联系管理员"
                log_events([{"kind": "lease", "host": sid, "who": s.get("holder"), "msg": msg}])
                alert(s, msg, holder_msg)

        # S4-b：T-40m 优雅停兜底（#908）：仅限受管 SCM 常驻/升格池机，且受温和续租窗口 win_s 夹紧（绝不在温和窗口外提前锁卡空烧）
        grace_win_s = min(grace_s, win_s) if win_s > 0 else 0.0
        if is_scm and grace_win_s > force_s and left <= grace_win_s and not is_idle:
            _renew_grace_stop(s, hid, label, hosts_by_id.get(hid), hosts_cfg, ar, left, end, now,
                              drain_s, use_ovr, grace_stop_fn, out)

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
            if _start_gentle_renew(cfg, s, hid, label, pid, left, end, summary, now, drain_s,
                                   hosts_by_id, rst, ovr_fn, start_fn, out, _decision_identity(s, boots)):
                break
    return out


def _decision_identity(s, boots):
    e = boots.get(s["id"]) or {}
    return _registration(s), e.get("registration_id"), e.get("job_id"), e.get("created")


def _skip_period(ar, sid, hid, end):
    return any(_same_period((ar["skip"].get(k) or {}).get("lease_end"), end) for k in {sid, hid})


def _revalidate_auto(cfg, kw, expected):
    """占位后及写平台前，按最新主机清单、快照、探测、期号和豁免重新判定。"""
    latest = F.conf()
    if not latest or platform_conf(latest) != platform_conf(cfg):
        raise _AutoCancelled("平台登记已变更")
    slots, hosts, states = _active_slots(latest)
    boots, now = boot(), UT.now()
    current = {x["id"]: x for x in slots}
    previous = {x["id"]: x for x in FB.slots(cfg)}
    for sid in kw["ids"]:
        s = current.get(sid)
        if (not s or sid not in previous or _registration(s) != _registration(previous[sid])
                or (expected and _decision_identity(s, boots) != expected)):
            raise _AutoCancelled("主机登记或作业已变更")
        mode = kw.get("auto_mode")
        if not mode:
            ar = auto_recover_state()
            online, fails, since = _host_down_info(s, hosts, states, rechecking=True)
            if (not latest.get("auto_recover") or sid in ar["skip"] or online or fails < 2
                    or not _same_down({"since": kw.get("down_since")}, since)
                    or now - since < float(latest.get("auto_recover_min", 3)) * 60
                    or _unresolved(boots.get(sid, {}))):
                raise _AutoCancelled("掉线事件、拉起开关或豁免已变化")
            continue
        ar = auto_renew_state()
        hid = C.fleet_host_id(s) or sid
        enabled, _ = slot_auto_renew_enabled(s, latest)
        end, idle, *_ = _host_lease_and_state(s, latest, hosts, states, boots=boots, renew_st=R.state())
        if not enabled or not _same_period(end, kw.get("auto_end")) or _skip_period(ar, sid, hid, end):
            raise _AutoCancelled("续租开关、租期或本期豁免已变化")
        left = end - now
        force_s = float(latest.get("force_renew_min", 30)) * 60
        if mode == "force":
            if not 0 < left <= force_s:
                raise _AutoCancelled("已不在本期强续窗口")
        elif not idle or not force_s < left <= float(latest.get("auto_renew_h", 24)) * 3600:
            raise _AutoCancelled("已不满足温和续租条件")
    return latest


def _renew_candidates(cfg, slots, hosts_by_id, fleet_sts, pool_map, hosts_cfg, boots, rst, now):
    """一次采集内按剩余租期从短到长排列已开启自动续租的主机。"""
    cands = []
    for s in slots:
        en, pid = slot_auto_renew_enabled(s, cfg, pool_map=pool_map, hosts_cfg=hosts_cfg)
        if not en:
            continue
        end, is_idle, summary, worker_side, _ = _host_lease_and_state(
            s, cfg, hosts_by_id, fleet_sts, boots=boots, pool_map=pool_map, renew_st=rst,
        )
        if not end or end <= now:
            continue
        cands.append((end - now, end, s, is_idle, summary, worker_side, pid))
    cands.sort(key=lambda x: x[0])
    return cands


def _start_force_renew(cfg, s, label, left, end, summary, now, start_fn, alert, decision):
    """临期强续，遇瞬态互斥撤回本期占位。"""
    sid = s["id"]
    if start_fn is None and _platform_busy():
        log(f"自动强续 {label}：平台会话锁正忙，本轮暂缓，下一轮继续")
        return
    _mark_auto_try(sid, round(end), "force", now)
    audit_msg = f"{label} 开始强续：剩 {max(1, round(left / 60))} 分钟到期（{fmt_time(end)}），当前{summary}"
    try:
        (start_fn or start)("renew", cfg, ids=[sid], ack=[sid],
                            _decision=decision, auto_mode="force", auto_end=round(end), auto_summary=summary)
    except Exception as x:  # noqa: BLE001 — 瞬态锁忙暂缓不耗配额，真实启动失败即熔断不重试
        if _is_transient_start_busy(x):
            _unmark_auto_try(sid, round(end), "force")
            log(f"自动强续 {label} 暂缓：{x}（保留本期强续机会，下一轮继续）")
            return
        _finish_auto_try(sid, round(end), "force", ok=False, err=str(x), t=now)
        err_msg = f"{label} 强续启动失败：{x}（本期不再重试）"
        log_events([{"kind": "auto_force_renew", "host": sid, "who": s.get("holder"), "msg": err_msg}])
        alert(s, err_msg)
        return
    log_events([{"kind": "auto_force_renew", "host": sid, "who": s.get("holder"), "msg": audit_msg}])
    alert(s, audit_msg)


def _start_gentle_renew(cfg, s, hid, label, pid, left, end, summary, now, drain_s,
                        hosts_by_id, rst, ovr_fn, start_fn, out, decision=None) -> bool:
    """先锁排空再发起温和续租。返回是否结束本轮，排空失败可继续看下一台。"""
    sid = s["id"]
    is_scm = C.is_scm_slot(s)
    use_ovr = ovr_fn or R._ovr
    if start_fn is None and _platform_busy():
        log(f"自动续租 {label}：平台会话锁正忙，本轮暂缓，下一轮继续")
        return True
    # S2 原子先锁 drain（#908）：受管 SCM 主机发起温和续租前必先落盘 drain 锁住 worker，彻底消除抢跑短任务熔断竞态
    locked_now_idle = False
    if is_scm and (pid is not None or ovr_fn is not None or start_fn is None):
        e_host = hosts_by_id.get(hid) or {}
        cur_ovrs = (e_host.get("status") or {}).get("overrides") or []
        has_drain_ovr = any(isinstance(o, dict) and o.get("kind") == "drain" for o in cur_ovrs)
        cur_res = (rst.get("res") or {}).get(hid) or {}
        if not has_drain_ovr or cur_res.get("mode") != "drain":
            dr_reason = "deadline_reached" if left <= drain_s else "idle_fast"
            ok_dr, _ = R.lock_drain(hid, end, reason=dr_reason, ovr=use_ovr, drain_s=drain_s, t=now)
            if not ok_dr:
                log(f"自动续租 {label}：下发 drain 锁失败，本轮暂不发起续租")
                return False
            locked_now_idle = dr_reason == "idle_fast"
    _mark_auto_try(sid, round(end), "gentle", now)
    msg = f"空闲自动续租：{label} 剩 {left / 3600:.1f} 小时到期（{fmt_time(end)}），当前空闲（{summary}）"
    ignore_lw = True if pid is not None else bool(cfg.get("auto_renew_ignore_mine_lw") and s.get("mine"))
    try:
        (start_fn or start)("renew", cfg, ids=[sid], ack=[],
                            _decision=decision, auto_mode="gentle", auto_end=round(end), auto_summary=summary,
                            ignore_lw=ignore_lw)
    except Exception as x:  # noqa: BLE001 — 瞬态锁忙暂缓不耗配额，真实启动失败即熔断不重试
        busy = _is_transient_start_busy(x)
        try:
            if locked_now_idle and left > drain_s and LS.primary():
                R.unlock_idle_drain(hid, end, ovr=use_ovr, drain_s=drain_s, t=now)
        except Exception as exc:
            log(f"温和续租撤销排空失败：{type(exc).__name__}")
        finally:
            if busy:
                _unmark_auto_try(sid, round(end), "gentle")
        if busy:
            log(f"自动续租 {label} 暂缓：{x}（保留本期尝试机会，下一轮继续）")
            return True
        _finish_auto_try(sid, round(end), "gentle", ok=False, err=str(x), t=now)
        out.append(f"{label} 自动续租失败：{x}（本期不再重试）")
        return True
    log_events([{"kind": "auto_renew", "host": sid, "who": s.get("holder"), "msg": msg}])
    return True


def _grace_candidates(run_jobs, prev_keys):
    """按本期已经处理的任务键去重，分出不可提前打断的任务。"""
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


def _save_grace_stop(ar, sid, hid, rec_gs):
    """组内编号与对应 worker 编号共享本期优雅停记录。"""
    F.edit_state("auto_renew.json", lambda d, sid=sid, hid=hid, r=rec_gs: (
        d.setdefault("grace_stop", {}).__setitem__(sid, r),
        d["grace_stop"].__setitem__(hid, r) if hid != sid else None,
    ))
    ar["grace_stop"][sid] = rec_gs
    if hid != sid:
        ar["grace_stop"][hid] = rec_gs


def _renew_grace_stop(s, hid, label, e_host, hosts_cfg, ar, left, end, now, drain_s, use_ovr, grace_stop_fn, out):
    """只处理已进入优雅停窗口的繁忙受管主机，保留能力核对与排空回退。"""
    sid = s["id"]
    if not F.worker_fresh(e_host):
        return
    st_obj = (e_host or {}).get("status") or {}
    run_jobs = [j for j in (st_obj.get("running") or []) if isinstance(j, dict) and not j.get("hold")]
    gs_prev = (ar.get("grace_stop") or {}).get(sid) or (ar.get("grace_stop") or {}).get(hid)
    same_gs = isinstance(gs_prev, dict) and _same_period(gs_prev.get("lease_end"), end)
    # 兼容历史无 sent_keys 字段的同租期记录：避免升级瞬间对旧记录整机重发
    legacy_done = same_gs and "sent_keys" not in gs_prev
    if not run_jobs or legacy_done:
        return
    prev_keys = set(gs_prev.get("sent_keys") or ()) if same_gs else set()
    prev_jobs = list(gs_prev.get("jobs") or ()) if same_gs else []
    prev_skipped = list(gs_prev.get("skipped") or ()) if same_gs else []
    pending_jobs, skip_bnd = _grace_candidates(run_jobs, prev_keys)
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
            return
        # 发优雅停前必先确认已锁 drain，防任务退出后瞬间放行新任务；锁 drain 失败直接中止不发优雅停
        cur_ovrs = st_obj.get("overrides") or []
        locked_gs_now = False
        if not any(isinstance(o, dict) and o.get("kind") == "drain" for o in cur_ovrs):
            ok_dr, _ = R.lock_drain(hid, end, reason="grace_stop", ovr=use_ovr, drain_s=drain_s, t=now)
            if not ok_dr:
                log(f"续租优雅停 {label}：下发 drain 锁失败，本轮暂不发优雅停")
                return
            locked_gs_now = True
        new_sent_names: list[str] = []
        new_sent_keys: set[str] = set()
        perm_skip_keys: set[str] = set()
        skip_other: list[str] = []
        for jkey, j in pending_jobs:
            jname = str(j.get("name") or "?")
            try:
                res = stop_fn(hid, j, actor="auto_renew", home=hc.get("worker_home") or (e_host or {}).get("home"), caps=caps)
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
            bnd_tail = f"；未声明可中断的 {'、'.join(skip_bnd)} 保持运行不打断" if skip_bnd and not prev_jobs else ""
            act_lbl = "补发优雅停" if prev_jobs else "发优雅停"
            gmsg = f"{label} 续租前优雅停：已向可中断任务 {'、'.join(new_sent_names)} {act_lbl}（退出后干净重排，宽限清空将转温和续租）{bnd_tail}"
            log_events([{"kind": "auto_renew", "host": sid, "who": s.get("holder"), "msg": gmsg}])
            out.append(gmsg)
        elif skip_other:
            log(f"续租优雅停 {hid} 未能发送：{'；'.join(skip_other)}")
    elif not same_gs:
        # 首次扫描且全为 boundary 不可中断任务：落盘空 jobs 记录（renew.py 依赖 jobs 非空不误展 grace_stop）
        rec_gs = {"lease_end": round(end), "t": round(now), "jobs": [], "sent_keys": [], "skipped": skip_bnd}
        _save_grace_stop(ar, sid, hid, rec_gs)


# ---------- 平台异常停机自动核对并重新开机保卡（#321） ----------
def auto_recover_state() -> dict:
    st = load_json(F.state_file("auto_recover.json"), {})
    return {"skip": dict(st.get("skip") or {}), "tried": dict(st.get("tried") or {}),
            "cooldown": dict(st.get("cooldown") or {}), "warned": dict(st.get("warned") or {})}


def _same_down(rec: dict | None, since: float | None) -> bool:
    return bool(isinstance(rec, dict) and rec.get("since") and since and abs(float(rec["since"]) - float(since)) < RECOVER_DOWN_TOL_S)


def _mark_recover_try(sid: str, since: int, now: float) -> None:
    ts = round(now)
    F.edit_state("auto_recover.json", lambda d: d.setdefault("tried", {}).__setitem__(
        sid, {"since": since, "t": ts, "ok": None, "err": None}))


def _unmark_recover_try(sid: str, since) -> None:
    """只撤回同一次掉线尚未完成的尝试。"""
    def withdraw(d):
        tried = d.get("tried") or {}
        rec = tried.get(sid)
        if _same_down(rec, since) and rec.get("ok") is None:
            tried.pop(sid)
    F.edit_state("auto_recover.json", withdraw)


def _finish_recover_try(sid: str, since: int | None, *, ok: bool, err: str | None, t: float | None = None) -> None:
    now = round(time.time() if t is None else t)
    def f(d):
        tried = d.setdefault("tried", {})
        prev = tried.get(sid) if isinstance(tried.get(sid), dict) else {}
        tried[sid] = {"since": since if since is not None else prev.get("since"),
                      "t": prev.get("t") or now, "done_t": now, "ok": ok, "err": err}
    F.edit_state("auto_recover.json", f)


def _clear_recover_host(sid: str) -> None:
    """主机重新上线后清除本次掉线事件的熔断、告警与冷却记录，使下一次新掉线可重新触发。"""
    def f(d):
        changed = False
        tr = (d.get("tried") or {}).get(sid)
        if isinstance(tr, dict) and tr.get("ok") is not None:
            d["tried"].pop(sid, None)
            changed = True
        for k in ("warned", "cooldown"):
            if sid in (d.get(k) or {}):
                d[k].pop(sid, None)
                changed = True
        return changed
    F.edit_state("auto_recover.json", f)


def set_skip_recover(sid: str, skip: bool, *, cfg: dict | None = None, hosts: list[dict] | None = None,
                     account: str | None = None, t: float | None = None) -> dict:
    """单台切换「不自动拉起」豁免（持久化在 auto_recover.json，直到人工恢复，#321）。"""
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
    def f(d):
        sk = d.setdefault("skip", {})
        if skip:
            sk[sid] = {"by": account, "t": now}
        else:
            sk.pop(sid, None)
    F.edit_state("auto_recover.json", f)
    label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
    msg = f"{label} {'已设「不自动拉起」（异常停机时不再自动重新开机）' if skip else '已取消「不自动拉起」，恢复参与异常停机自动拉起'}"
    log_events([{"kind": "auto_recover", "host": sid, "who": account or s.get("holder"), "msg": msg}])
    return view(cfg)


def _host_down_info(s: dict, hosts_by_id: dict[str, dict], fleet_sts: dict[str, dict], *,
                    rechecking: bool = False) -> tuple[bool, int, float | None]:
    """返回一台受管主机的 (是否在线, 连续失败次数 fails, 本次掉线首次失败时刻 since)。复用 health.link_step 写入的状态。"""
    sid = s["id"]
    worker_side = C.is_fleet_worker_managed(s)
    hid = C.fleet_host_id(s) or sid
    e = hosts_by_id.get(hid) if worker_side else None
    if e and isinstance(e.get("health"), dict):
        hl = e["health"]
        st = hl.get("state")
        if st == "ok":
            return True, 0, None
        if st == "lan" or e.get("lan_off"):
            return False, 0, None
        if st == "renew":
            if not rechecking or e.get("op_kind") != "recover" or not e.get("error"):
                return False, 0, None
            # overview.health 在操作中只屏蔽快照，连通记录仍按主机编号保留。期间连上过则失败计数已清零。
            hl = load_json(state_dir() / "health.json", {}).get(hid) or {}
        return False, int(hl.get("fails") or 0), hl.get("since")
    if s.get("mine"):
        return False, 0, None
    fst = fleet_sts.get(sid) or {}
    fails = int(fst.get("fails") or 0)
    if fails == 0 and not fst.get("down") and (fst.get("sample") or fst.get("last")):
        return True, 0, None
    return False, fails, fst.get("since")


def _recover_candidates(slots, hosts_by_id, fleet_sts, boots, ar, now, down_s):
    """按失联时刻排序，排除已尝试、豁免、冷却中和上次提交结果未明的主机。"""
    cands = []
    for s in slots:
        sid = s["id"]
        online, fails, since = _host_down_info(s, hosts_by_id, fleet_sts)
        if online:
            if sid in ar["tried"] or sid in ar["warned"] or sid in ar["cooldown"]:
                _clear_recover_host(sid)
            continue
        if fails < 2 or not since or (now - since) < down_s:
            continue
        if sid in ar["skip"]:
            continue
        cd = ar["cooldown"].get(sid)
        if isinstance(cd, dict) and now < float(cd.get("until") or 0):
            continue
        if _same_down(ar["tried"].get(sid), since):
            continue
        rec = boots.get(sid) or {}
        if _unresolved(rec):
            continue
        c = rec.get("clone")
        if not c or c.get("taskName") != s["job"] or not P.clone_port_ok(c, s["port"]):
            continue
        cands.append((since, s))
    cands.sort(key=lambda x: x[0])
    return cands


def auto_recover_tick(cfg: dict | None = None, hosts: list[dict] | None = None, *, t: float | None = None,
                      start_fn=None, notify_fn=None) -> list[str]:
    """平台异常停机自动核对并重新开机保卡（#321，默认关闭）：
    - 仅主租约节点、开启 [fleet] auto_recover、无在途平台操作、服务未准备重启时执行；
    - 仅对登记着的（关了机的已删掉登记）、未设单台「不自动拉起」豁免且 boot.json 存有有效克隆配置的主机生效；
    - 触发条件：SSH 连续失联满门槛（fails >= 2 且持续 >= auto_recover_min 分钟，排除单次瞬断）；
    - 登录态失效时按掉线事件去重推紧急告警（登录恢复交由 auto_relogin_tick 或管理员重连）；
    - 登录态有效时只读查 1 次平台作业列表：仍在运行/排队中则加 30 分钟冷却不动平台；确认已停机则走唯一 submit_job 流程拉起；
    - 同一次掉线事件最多自动尝试开机 1 次，失败即熔断转人工绝不重试，主机恢复在线后自动解锁下一轮。"""
    if not LS.primary():
        return []
    cfg = cfg if cfg is not None else F.conf()
    if not cfg or not cfg.get("auto_recover"):
        return []
    if op().get("active") or DP.restarting():
        return []
    now = time.time() if t is None else t
    down_s = float(cfg.get("auto_recover_min", 3)) * 60
    cool_s = float(cfg.get("auto_recover_cool_min", 30)) * 60
    slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
    ar = auto_recover_state()
    boots = boot()
    sess = session(now, cfg)
    logged_in = bool(sess["logged_in"] and sess["state"] != "expired")
    out: list[str] = []

    alert = _auto_alert(out, notify_fn)

    def _warn_auth_lost(s: dict, since: float, why: str | None = None) -> None:
        sid = s["id"]
        label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
        prev = ar["warned"].get(sid)
        if _same_down(prev, since) and (prev or {}).get("kind") == "auth_lost":
            return
        F.edit_state("auto_recover.json", lambda d, sid=sid, since=round(since): d.setdefault("warned", {}).__setitem__(
            sid, {"since": since, "kind": "auth_lost", "t": round(now)}))
        ar["warned"][sid] = {"since": round(since), "kind": "auth_lost", "t": round(now)}
        tail = f"（{why}）" if why else ""
        msg = f"{label} 失联待查：平台登录已失效无法自动拉起{tail}，请到看板检查自动续登状态并处理"
        holder_msg = f"{label} 失联待查：平台登录已失效无法自动拉起{tail}，联系管理员处理"
        log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"), "msg": msg}])
        alert(s, msg, holder_msg)

    cands = _recover_candidates(slots, hosts_by_id, fleet_sts, boots, ar, now, down_s)
    for since, s in cands:
        sid = s["id"]
        label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
        if not logged_in:
            if _platform_busy():
                break
            _warn_auth_lost(s, since)
            continue
        with _platform_slot() as claimed:
            if not claimed or op().get("active") or not LS.primary():
                break
            cur_cli, _ = _current_client(now)
            if cur_cli is None:
                break
            try:
                js = cur_cli.jobs(s["job"])
            except P.AuthError as x:
                err = str(x)
                logout(f"自动拉起核对时平台登录失效，已退出：{err}", mark_expired=True, lost_why=err, t=now, expect_cli=cur_cli)
                _warn_auth_lost(s, since, err)
                break
            except (P.PlatformError, OSError) as x:
                err = str(x)
                F.edit_state("auto_recover.json", lambda d, sid=sid, err=err: d.setdefault("cooldown", {}).__setitem__(
                    sid, {"until": round(now + RECOVER_ERR_COOL_S), "t": round(now), "reason": f"平台查询失败：{err}"}))
                log(f"自动拉起核对 {sid} 平台查询失败：{err}")
                break
        same = _same_jobs(js, s["job"], s["pool"])
        if any(_job_active(j) for j in same):
            F.edit_state("auto_recover.json", lambda d, sid=sid: d.setdefault("cooldown", {}).__setitem__(
                sid, {"until": round(now + cool_s), "t": round(now), "reason": "平台作业仍在运行/排队中"}))
            log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"),
                         "msg": f"{label} 连续失联但平台核对作业仍在运行/排队中，判定为 SSH 抖动或限流，加 {int(cfg.get('auto_recover_cool_min', 30))} 分钟冷却不动平台"}])
            break
        _mark_recover_try(sid, round(since), now)
        audit_msg = f"{label} 自动拉起中：平台作业已停，正按克隆配置重开"
        try:
            (start_fn or start)("recover", cfg, ids=[sid], down_since=round(since), _decision=_decision_identity(s, boots))
        except Exception as x:  # noqa: BLE001 — 瞬态锁忙暂缓不耗配额，真实启动失败即熔断不重试
            if _is_transient_start_busy(x):
                _unmark_recover_try(sid, since)
                log(f"自动拉起 {label} 暂缓：{x}（保留本次拉起机会，下一轮继续）")
                break
            _finish_recover_try(sid, round(since), ok=False, err=str(x), t=now)
            err_msg = f"{label} 自动拉起失败：{x}（本次不再重试，需人工处理）"
            holder_err = f"{label} 自动拉起失败：{x}（本次不再重试，联系管理员处理）"
            log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"), "msg": err_msg}])
            alert(s, err_msg, holder_err)
            break
        log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"), "msg": audit_msg}])
        alert(s, audit_msg)
        break
    return out


def auto_tick(snap: dict | None = None, *, cfg: dict | None = None, t: float | None = None) -> list[str]:
    """主看板每轮全局采集后统一调一次：低频探活 → 自动续登 → 平台登录态节制告警 → 两段式自动续租 → 异常停机自动拉起。"""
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
    now = time.time() if t is None else t
    hosts = (snap or {}).get("hosts")
    out: list[str] = []
    try:
        probe_session(cfg, hosts=hosts, t=now)
    except Exception as x:  # noqa: BLE001
        log(f"平台登录态探活出错：{x}")
    try:
        auto_relogin_tick(cfg, hosts=hosts, t=now)
    except Exception as x:  # noqa: BLE001
        log(f"平台自动续登出错：{x}")
    try:
        out += _pending_notices(now)
        out += session_notices(cfg, hosts=hosts, t=now)
    except Exception as x:  # noqa: BLE001
        log(f"平台登录态提醒出错：{x}")
    try:
        out += auto_renew_tick(cfg, hosts=hosts, t=now)
    except Exception as x:  # noqa: BLE001
        log(f"自动续租调度出错：{x}")
    try:
        out += auto_recover_tick(cfg, hosts=hosts, t=now)
    except Exception as x:  # noqa: BLE001
        log(f"异常停机自动拉起调度出错：{x}")
    return out


def _auto_renew_blocked(cfg: dict | None, ar: dict, sess: dict, now: float,
                        *, hosts: list[dict] | None = None, cur_op: dict | None = None) -> dict[str, str]:
    """按主机汇总进入 auto_renew_h 温和窗口但暂未触发自动续租的阻断原因（唯一实现，#326/#908）。
    对所有经 slot_auto_renew_enabled 开启自动续租、未设「本期不续」、本期未完成续租、当前未在做平台操作且已进入温和窗口的在用主机计算；
    优先级：平台未登录/已失效 > 温和段已熔断 > 现场状态/本地依赖阻断 > 同池滚动错峰等待。"""
    if not cfg:
        return {}
    win_s = float(cfg.get("auto_renew_h", 24)) * 3600
    if win_s <= 0:
        return {}
    drain_s = R.drain_margin_s(cfg)
    warn_s = float(cfg.get("force_warn_min", 60)) * 60
    logged_in = bool(sess.get("logged_in") and sess.get("state") != "expired")
    busy_ids = set(cur_op.get("ids") or []) if cur_op and cur_op.get("active") else set()
    slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
    pool_map, hosts_cfg = _pools_safe(), _hosts_cfg_map()
    rst = R.state()
    boots = boot()
    out: dict[str, str] = {}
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
        if _skip_period(ar, sid, hid, end):
            continue
        gentle_rec = _tried_mode(ar, sid, end, "gentle")
        force_rec = _tried_mode(ar, sid, end, "force")
        if (gentle_rec and gentle_rec.get("ok") is True) or (force_rec and force_rec.get("ok") is True):
            continue
        if (gentle_rec and gentle_rec.get("ok") is None) or (force_rec and force_rec.get("ok") is None):
            continue
        if not logged_in:
            if sess.get("tripped"):
                out[sid] = "平台自动续登已熔断"
            elif sess.get("relogin_state") == "backoff":
                out[sid] = "平台自动续登退避重试中"
            elif sess.get("relogin_state") == "cooldown":
                out[sid] = "平台自动续登冷却中"
            elif sess.get("manual_logout"):
                out[sid] = "平台已手动退出"
            else:
                out[sid] = "平台未登录" if sess.get("state") == "none" else "平台登录已失效"
        elif gentle_rec is not None:
            err = str(gentle_rec.get("err") or "").strip()
            out[sid] = f"温和段已熔断（{err}）" if err else "温和段已熔断"
        elif not is_idle:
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
    return out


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


def refresh_pools(cfg: dict | None = None, *, t: float | None = None, client=None, human=None,
                  password=P.password, client_factory=None) -> dict:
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
            cli, _ = _current_client(now, client)
            if cli is None:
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
                rows = cli.pools()
                row_ids = {r.get("poolName"): r.get("poolId") for r in rows or []
                           if isinstance(r, dict) and r.get("poolName") and r.get("poolId") not in (None, "")}
                extra_specs: dict[str, list[dict]] = {}
                extra_ids: dict[str, object] = {}
                for name in FB.pool_names(cfg) if cfg else []:
                    pid = row_ids.get(name) or ((FB.ref(name)[1] or {}).get("poolId"))
                    if pid and not FB.specs_from_pools(rows, pid):
                        extra_ids[name] = pid
                        pace_fn()
                        raw = cli.specs(pid)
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


def view(cfg: dict | None = None, *, hosts: list[dict] | None = None, t: float | None = None) -> dict:
    """组内服务器页要的：开机参数（克隆配置只给摘要）、上次核对的结果、当前操作的进度、会话状态，
    以及开机向导要的人、池（模板作业、上次读回的规格与节点）与自动续租、自动拉起摘要。"""
    now = time.time() if t is None else t
    b = {}
    for sid, e in boot().items():
        c = e.get("clone") or {}
        role = (c.get("cloneTaskRoleVOList") or [{}])[0]
        b[sid] = {**{k: v for k, v in e.items() if k not in ("clone", "pending_submit", "registration_id")}, "has_clone": bool(c), "spec": role.get("specificationId"),
                  "run_cmd": role.get("runCmd"), "volumes": [f"{v.get('storagePath')} → {v.get('mountPath')}（{v.get('perm')}）"
                                                             for v in c.get("cloneStorageVolumeVOList") or []]}
    try:
        cfg = cfg if cfg is not None else F.conf()
    except C.ConfigError:
        cfg = None
    info = FB.pools_info()
    pools = _pools_data(cfg, info)
    ar = auto_renew_state()
    sess = session(now, cfg)
    cur_op = op() or None
    blocked = _auto_renew_blocked(cfg, ar, sess, now, hosts=hosts, cur_op=cur_op)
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
                  "window_h": (cfg or {}).get("auto_renew_h", 24),
                  "drain_h": (cfg or {}).get("auto_renew_drain_h", 2),
                  "force_warn_min": (cfg or {}).get("force_warn_min", 60),
                  "grace_stop_min": (cfg or {}).get("grace_stop_min", 40),
                  "force_renew_min": (cfg or {}).get("force_renew_min", 30),
                  "ignore_mine_lw": bool((cfg or {}).get("auto_renew_ignore_mine_lw")),
                  "skip": ar["skip"], "tried": ar["tried"], "grace_stop": ar["grace_stop"], "blocked": blocked}
    rec = auto_recover_state()
    auto_recover = {"enabled": bool((cfg or {}).get("auto_recover")), "down_min": (cfg or {}).get("auto_recover_min", 3),
                    "cool_min": (cfg or {}).get("auto_recover_cool_min", 30),
                    "skip": rec["skip"], "tried": rec["tried"], "cooldown": rec["cooldown"]}
    return {"t": round(now, 1), "boot": b, "platform": platform_state() or None, "op": cur_op, "session": sess, "names": OP_NAMES,
            "guard": F.guard_conf(cfg), "auto_relogin": auto_relogin, "auto_renew": auto_renew, "auto_recover": auto_recover,
            "people": FB.people(cfg) if cfg else {}, "defaults": FB.defaults(), "pools": pools, "pools_t": info.get("t"), "volumes": info.get("volumes"),
            "port_range": list((cfg or {}).get("port_range") or FB.PORT_RANGE)}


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
              f"  作业 {fmt_time(parse_time(e['created'])) if e.get('created') else '—'} 创建  来源 {e.get('src')} {fmt_time(e.get('t', 0))}")
        if sid:
            print(json.dumps({k2: v for k2, v in e.items() if k2 != "clone"}, ensure_ascii=False, indent=2))
            if c:
                print("克隆配置（开机时提交用）：")
                print(json.dumps(c, ensure_ascii=False, indent=2))
        elif role.get("runCmd"):
            print(f"      启动命令 {role['runCmd']}")
    return 0
