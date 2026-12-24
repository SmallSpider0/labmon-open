"""把 serve 交给系统的服务管理托管：登录（Linux 上开机，靠 linger）后自启、挂了自动拉起，不依赖任何终端或会话。
macOS 用 launchd（~/Library/LaunchAgents/com.labmon.serve.plist），Linux 用 systemd 用户单元（~/.config/systemd/user/labmon.service，#164）；
服务参数（端口、公网端口、采集间隔）就存在这份托管配置里，命令一样。项目不写在服务参数里：看板服务按登记加载
（labmon project push 登记、archive 收起，projects.py，#161）。

    labmon service install [--port 8765] [--public-port P] [--interval 秒]
                                                                  装上（或改参数后重装）服务并重启；--public-port 另起公网入口（只绑 127.0.0.1，给隧道接；写 0 去掉），
                                                                  --interval 改采集间隔，都不写则保持原样
    labmon service status                                         服务状态、项目与访问地址
    labmon service restart                                        重启服务（升级 labmon 代码后用）
    labmon service stop                                           停掉服务并删除托管配置

一台机器一个服务，多个项目共用（各有自己的 /p/<id>/）。日志（LOG）在 macOS 上是 ~/Library/Logs/labmon.log，Linux 上是 <状态根>/labmon.log，
超过 1 MB 挪成 labmon.log.1（只留一份旧的）。
系统通知也在这里（notify）：macOS 弹窗；在网页「我的账号 → 推送」配了个人推送（~/.config/labmon/notify.d/<账号>.toml）的同时推到手机（Bark 或 ntfy，#159、#167、#405，docs/workbench.md「系统通知与推送」）。
"""
from __future__ import annotations

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
import atexit
import json
import queue
import os
import plistlib
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Literal, Mapping, NotRequired, Protocol, TypedDict, cast

from . import i18n, push as P
from .config import PORT, ConfigError, fmt_time, server
from .state import state_root, write_atomic

MANAGER = "launchd" if sys.platform == "darwin" else "systemd"    # 谁托管看板服务（测试打桩）
LABEL = "com.labmon.serve"
PLIST = Path(f"~/Library/LaunchAgents/{LABEL}.plist").expanduser()
UNIT = "labmon.service"
UNIT_FILE = Path(f"~/.config/systemd/user/{UNIT}").expanduser()
LOG = Path("~/Library/Logs/labmon.log").expanduser() if MANAGER == "launchd" else state_root() / "labmon.log"
LOG_MAX = 1 << 20
DEFAULT_MALLOC_ARENA_MAX = 2    # Linux systemd 默认限制 glibc ptmalloc2 arena 数量，防长跑多线程碎片膨胀（#884）
_ARENA_ENV_RE = re.compile(r'(?:^|[\s"\'])MALLOC_ARENA_MAX=[^\s"\']+')
_ROT = [0.0]


if TYPE_CHECKING:
    class _Sender(Protocol):
        @property
        def name(self) -> str: ...

    class _SessionPush(TypedDict):
        rc: Literal[0, 1]
        sent: bool
        suppressed: bool
        code: str
        to: str
        project: str
        reason: NotRequired[str]
        next_window: NotRequired[float | None]
        next_window_text: NotRequired[str | None]
        out: NotRequired[str]
        error: NotRequired[str]
        err: NotRequired[str]


def log(msg: str) -> None:
    """服务日志的一行（带时刻；launchd 把 stdout 接在 labmon.log 上）：看板服务、借用与续租给 worker 下指令的回话都经它。"""
    if time.time() - _ROT[0] > 3600:                 # 一小时看一次日志要不要轮转
        _ROT[0] = time.time()
        rotate_log()
    print(f"[labmon] {fmt_time(time.time(), sec=True)} {msg}", flush=True)


def rotate_log() -> None:
    """日志超过 LOG_MAX 就复制成 labmon.log.1、原文件清空接着写。launchd 把 stdout、stderr 接在这个文件上，
    先给它们加上追加方式，清空后才会从头写，不留一段空洞。"""
    try:
        if LOG.stat().st_size <= LOG_MAX:
            return
        if fcntl is not None:
            for fd in (1, 2):
                fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_APPEND)
        shutil.copyfile(LOG, LOG.with_name(LOG.name + ".1"))
        os.truncate(LOG, 0)
    except OSError:
        pass


_Receipt = Callable[[list[str]], None]


def _receipt(sent: _Receipt | None, names: list[str]) -> None:
    if sent:
        try:
            sent(names)
        except OSError as exc:
            log(f"推送回执写入失败（{type(exc).__name__}）")


_Rendered = tuple[tuple[str, str], ...]


def _error_notice(msg_key: str, **params: object) -> i18n.Notice:
    name = "errors." + msg_key
    return i18n.Notice(i18n.t(name, "zh-CN", **params), name, params)


def _push_target_notice(conf: P.PushConfig) -> i18n.Notice:
    """复用 push.target_meta 生成可延迟翻译的打码推送目标描述，保持 push.py 纯标准库。"""
    m = P.target_meta(conf)
    if m["kind"] == "bark":
        enc = _error_notice("ok_target_enc_on" if m["encrypted"] else "ok_target_enc_off")
        return _error_notice("ok_target_bark", server=m["server"], key_preview=m["key_preview"], enc=enc)
    tok = _error_notice("ok_target_tok_on") if m["has_token"] else ""
    return _error_notice("ok_target_ntfy", server=m["server"], topic=m["topic_preview"], tok=tok)


def standby_notice(key: str, **params: object) -> i18n.Notice:
    """主备切换推送、页面横幅与写请求拒绝共用同一条租约消息。"""
    return _error_notice(key, **params)


def _render(msgs: list[str], lang: str) -> _Rendered:
    """以实际发出的标题、正文去重。旧消息按中英文冒号拆分。"""
    pairs = {}
    for msg in msgs:
        if isinstance(msg, i18n.Notice) and msg.key:
            title, content = msg.title(lang), P.body(msg.render(lang), lang=lang)
        else:
            title, content = P.split_notice(msg, lang=lang)
        if content:
            pairs[title, content] = None
    return tuple(pairs)


def notify(msgs: list[str], force: bool = False, to: list[str] | None = None, *, cat: str,
           sent: _Receipt | None = None, only: tuple[str, ...] | None = None,
           handled: _Receipt | None = None, severity: str = P.DEFAULT_SEVERITY, now: float | None = None) -> _Delivery | None:
    """系统通知：只收给用户看的文字（掉线与恢复、租期、预备续租、借用、共享盘、平台操作结果；只给实验会话的项目告警与 wake 不进来，#142）。
    to=None 时广播给管理员，to=[] 不发送（现有的提醒都是）：macOS 上弹窗，推给已配置个人推送的管理员（#167、#405，同一目标同文只推一次）；
    to 给了几个账号（#167：主机掉线恢复给能用它的人、普通用户项目的告警给主人），只推到他们各自在「我的账号」填的，不弹窗。
    cat 为必填推送事件类别（push.EVENT_CATS，#352/#812）：入口最前强制校验，禁止漏传或野字符串逃逸类别开关；
    单条未标严重度时沿用 severity，同批取最高级。按各配置的 mute 偏好过滤，关闭的类别静音跳过并写入轻量推送审计（30 天保留）；显式指定收件人（to 非空）但该账号未配置推送通道时
    同样写入 suppressed/no_push 审计（to=None 广播管理员时跳过未配通道者以免刷屏）；测试推送另经独立入口（category=test）不受静音影响。
    sent 在弹窗或端点发送成功后登记收件人（空串表示本机弹窗）；only 在本轮权限范围内进一步取交集。
    handled 记录已弹窗或整批无需入队时已处置的收件人，供调用方去重，不代表手机送达。
    手机推送按批入队，返回可等待的句柄。队满或发送失败记日志与审计，不阻塞采集。
    设了 LABMON_NO_NOTIFY（测试）就什么都不做（仅保留入口 cat 校验），配置也不读。
    这台看板服务是备用（服务租约，#163）时不发：主那台照样发，两台都发就重了；force 是租约自己的那条（“这台成了备用”）。
    正文经 push.body：空的、纯空白的不弹也不推，记一行类别与调用位置；太长的截短（#702）。推成功、失败各记一行（类别、账号、正文开头）。"""
    cat = P.require_cat(cat)
    P.severity(severity)
    if not msgs or os.environ.get("LABMON_NO_NOTIFY"):
        return None
    from . import lease                                 # lease 在 decide 里延迟 import 本模块，这里同样延迟
    if not force and not lease.primary():
        return None
    valid = [m for m in msgs if isinstance(m, str) and m.strip()]
    blank = len(msgs) - len(valid)
    if blank:
        f = sys._getframe(1)
        log(f"空推送没发（{cat}，{blank} 条，来自 {Path(f.f_code.co_filename).name}:{f.f_lineno}）")
    if not valid:
        return None
    level = max((P.severity(m.severity) if isinstance(m, i18n.Notice) and m.severity is not None else severity
                 for m in valid), key=P.SEVERITIES.index)
    from . import users
    names = users.admins() if to is None else to
    allowed = None if only is None else {n.lower() for n in only}
    recipients: dict[str, str] = {}
    admin_only = to is not None and cat not in {item["id"] for item in P.event_cats(admin=False)}
    for raw in names:
        low = raw.strip().lower() if isinstance(raw, str) else ""
        if low and low not in recipients and (allowed is None or low in allowed):
            acc = users.account(raw)
            if admin_only and (not acc or acc.get("role") != "admin"):
                log(f"跳过非管理员收件人（{cat}）")
                continue
            recipients[low] = acc["name"] if acc else low
    langs = users.notify_langs(recipients.values()) if recipients else {}
    if to is None and (only is None or "" in only):
        # 本机弹窗只有一份，管理员语言不一致时沿用中文。
        popup_lang = "en" if langs and set(langs.values()) == {"en"} else "zh-CN"
        if _popup(valid, popup_lang):
            _receipt(sent, [""])
            _receipt(handled, [""])
    rendered: dict[str, _Rendered] = {}
    targets = []
    for n in recipients.values():
        lang = langs[n]
        if lang not in rendered:
            rendered[lang] = _render(valid, lang)
        batch = rendered[lang]
        if not batch:
            continue
        try:
            c = user_push(n)
        except ConfigError as e:
            log(f"推送没发给 {n}：{e}")
            for title, content in batch:
                _audit_notify(n, cat, result="failed", code="bad_config", reason=str(e), title=title, text=content,
                              severity=level)
            continue
        if not c and to is None:
            continue
        if not c:
            code, reason = P.NO_PUSH_CODE, P.NO_PUSH_REASON
        elif not P.enabled(c, cat):
            code, reason = "muted", P.muted_reason(cat)
        elif level == "info" and not c.get("include_info"):
            code, reason = "info_muted", "未开启例行回执"
        elif level != "urgent" and P.dnd_active(c, now):
            code, reason = "dnd", P.DND_REASON
        else:
            targets.append((n, c, lang, batch, level))
            continue
        for title, content in batch:
            _audit_notify(n, cat, result="suppressed", channel=c["push"] if c else None, code=code, reason=reason,
                          title=title, text=content, severity=level)
    if not targets:
        if to is not None:
            _receipt(handled, list(recipients))
        return None
    return _enqueue(targets, cat, sent)


_Target = tuple[str, P.PushConfig, str, _Rendered, str]


class _Delivery:
    """仅等待本批，不受后续队列影响。"""

    def __init__(self) -> None:
        self.done = threading.Event()

    def join(self, timeout: float | None = None) -> None:
        self.done.wait(timeout)

    def is_alive(self) -> bool:
        return not self.done.is_set()


_pending: queue.Queue[tuple[list[_Target], str, _Receipt | None, _Delivery] | None] = queue.Queue(maxsize=128)
_worker_lock = threading.Lock()
_worker: threading.Thread | None = None


def _drain() -> None:
    while (item := _pending.get()) is not None:
        targets, cat, sent, delivery = item
        try:
            _deliver(targets, cat, sent)
        except Exception as exc:
            log(f"推送批次异常（{cat}，{type(exc).__name__}）")
        finally:
            delivery.done.set()
            _pending.task_done()
            del targets, sent, item
    _pending.task_done()


def _finish_pushes(worker: threading.Thread) -> None:
    """退出时按入队顺序收尾，最多等一次网络超时。"""
    deadline = time.monotonic() + P.TIMEOUT_S
    try:
        _pending.put(None, timeout=P.TIMEOUT_S)
    except queue.Full:
        return
    worker.join(max(0, deadline - time.monotonic()))


def _enqueue(targets: list[_Target], cat: str, sent: _Receipt | None) -> _Delivery | None:
    global _worker
    with _worker_lock:
        if _worker is None:
            _worker = threading.Thread(target=_drain, name="labmon-push", daemon=True)
            _worker.start()
            atexit.register(_finish_pushes, _worker)
    delivery = _Delivery()
    try:
        _pending.put_nowait((targets, cat, sent, delivery))
    except queue.Full:
        log(f"推送队列已满（{cat}）")
        for name, conf, lang, batch, level in targets:
            title, content = _summary(batch, lang)
            _audit_notify(name, cat, result="failed", channel=conf["push"], code="queue_full",
                          error="推送队列已满", title=title, text=content, severity=level, count=len(batch))
        return None
    return delivery


def _popup(msgs: list[str], lang: str = "zh-CN") -> bool:
    """弹 macOS 系统通知（不在 macOS 上什么都不做）。"""
    if os.uname().sysname != "Darwin":
        return False
    ok = True
    for title, content in _render(msgs, lang):
        script = (f"display notification {json.dumps(content, ensure_ascii=False)} "
                  f"with title {json.dumps(title, ensure_ascii=False)} sound name \"Glass\"")
        if subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10).returncode:
            ok = False
    return ok


# ---------------- 推到手机（#159、#167、#405；推送本身在 push.py，TX 的看门狗共用） ----------------
def _notify_root() -> Path:
    """推送与本地节假日配置根目录（缺省 ~/.config/labmon）：优先读 LABMON_NOTIFY_DIR，
    兼容历史测试夹具设置的 LABMON_NOTIFY_CONF（取其父目录）。"""
    if d := os.environ.get("LABMON_NOTIFY_DIR"):
        return Path(d).expanduser()
    if p := os.environ.get("LABMON_NOTIFY_CONF"):
        return Path(p).expanduser().parent
    return Path("~/.config/labmon").expanduser()


def cn_holidays_file() -> Path:
    """可选本地中国法定节假日覆写表（~/.config/labmon/cn_holidays.toml，#370）；测试通过 LABMON_CN_HOLIDAYS / LABMON_NOTIFY_DIR / LABMON_NOTIFY_CONF 隔离。"""
    if p := os.environ.get("LABMON_CN_HOLIDAYS"):
        return Path(p).expanduser()
    return _notify_root() / "cn_holidays.toml"


def _audit_notify(to_user: str, category: str, *, result: str, channel: str | None = None,
                  code: str | None = None, reason: str | None = None, error: str | None = None,
                  title: str | None = None, text: str = "", project: str | None = None,
                  severity: str = P.DEFAULT_SEVERITY, count: int = 1) -> None:
    """安全写入轻量推送审计记录（#812）：DB 异常仅记服务日志，绝不阻断推送投递。"""
    from . import records as RC
    try:
        RC.log_notify(to_user, category, result=result, channel=channel, code=code,
                      reason=reason, error=error, title=title, text=text, project=project,
                      severity=severity, count=count)
    except (OSError, sqlite3.Error) as e:
        log(f"推送审计入库失败（{category}，{to_user}）：{e}")


def _summary(batch: _Rendered, lang: str) -> tuple[str, str]:
    if len(batch) == 1:
        return batch[0]
    title, first = batch[0]
    sample = first.splitlines()[0] if title == "labmon" else title
    count = f"{len(batch)} alerts" if lang == "en" else f"{len(batch)} 条提醒"
    sep = ": " if lang == "en" else "："
    lines = [f"• {text}" if head == "labmon" else f"• {head}{sep}{text}" for head, text in batch]
    return f"{count} · {sample}"[:P.TITLE_MAX], P.body("\n".join(lines), lang=lang)


def _send_one(conf: P.PushConfig, title: str, content: str, lang: str, *,
              names: list[str], cat: str, cli: bool = False, severity: str = P.DEFAULT_SEVERITY, count: int = 1) -> str | None:
    """一次网络发送。会话推送由调用方在释放配额时原子记账。"""
    error = detail = None
    try:
        P.one(conf, content, title=title, lang=lang)
    except P.ERRORS as exc:
        error = P.personal_error(exc)
        detail = (P.err(exc) or error) if cli else error
    for name in names:
        _audit_notify(name, cat, result="failed" if error else "sent", channel=conf["push"],
                      code="send_failed" if error else "ok", error=error, title=title, text=content,
                      severity=severity, count=count)
    return detail


def _deliver(targets: list[_Target], cat: str, sent: _Receipt | None) -> None:
    """按端点与完整渲染内容去重，避免截断相同但明细不同的批次合并。"""
    P.require_cat(cat)
    groups: dict[tuple[tuple[str, str, str], _Rendered, str, str], tuple[list[str], P.PushConfig, str]] = {}
    for name, conf, lang, batch, level in targets:
        key = (P.identity(conf), batch, lang if conf.get("encrypt_key") else "", level)
        groups.setdefault(key, ([], conf, lang))[0].append(name)
    for (_, batch, _, level), (names, conf, lang) in groups.items():
        title, content = _summary(batch, lang)
        what = f"{P.KINDS[conf['push']]}，{cat}，{'/'.join(names)}"
        error = _send_one(conf, title, content, lang, names=names, cat=cat, severity=level, count=len(batch))
        if error:
            log(f"推送失败（{what}）：{error}；消息：{content[:80]}")
        else:
            _receipt(sent, list(names))
            log(f"推送了（{what}）：{content[:40]}")


# 每人自己的推送（#167、#405）：「我的账号」里填，存在 ~/.config/labmon/notify.d/<账号>.toml（600，不进仓库与备份）
def user_push_file(name: str) -> Path:
    return _notify_root() / "notify.d" / f"{name.lower()}.toml"


def push_version(names: list[str], *, now: float | None = None) -> str:
    """按收件人、配置文件身份和项目告警免打扰状态去重。"""
    if os.environ.get("LABMON_NO_NOTIFY"):
        return ""
    versions = []
    for name in sorted(n.lower() for n in names):
        try:
            info = user_push_file(name).stat()
            version = f"{name}:{info.st_ino}:{info.st_mtime_ns}"
            try:
                c = user_push(name)
            except ConfigError:
                c = None  # 配置错误由 notify 记审计，文件更新后重试。
            if c and P.enabled(c, "project_alert") and P.dnd_active(c, now):
                version += ":dnd"
            versions.append(version)
        except OSError:
            versions.append(name)
    return "|".join(versions)


def _trusted_servers(kind: str) -> set[str]:
    """宿主机上各管理员配置文件中声明的同渠道自建地址白名单（防网页 API 触发 SSRF）。"""
    from . import users
    out: set[str] = set()
    for admin in users.admins():
        try:
            c = P.load(user_push_file(admin))
        except P.ConfError:
            continue
        if c and c["push"] == kind:
            out.add(c["server"])
    return out


def user_push(name: str) -> P.PushConfig | None:
    """这人填的推送（push.load）：没填返回 None；写坏了抛 ConfigError。"""
    try:
        c = P.load(user_push_file(name))
        return _personal_push(c) if c else None
    except P.ConfError as e:
        raise ConfigError(str(e)) from None


def _personal_push(conf: P.PushConfig) -> P.PushConfig:
    return P.personal(conf, _trusted_servers(conf["push"]))


def push_view(name: str, *, admin: bool = False, now: float | None = None, include_quota: bool = True, lang: str = "zh-CN") -> dict:
    """「我的账号」的推送一节：{set 填了没有, target 打码的目标（push.target）, kind, server, encrypted / token 有没有,
    mute 静音类别, cats 可选类别, session 实验会话主动推送规则, session_status 实时命中状态与节假日表状态,
    session_quota 24h 会话推送已用量与上限（include_quota=True 时）, error 写坏了的原因}；密钥不出。"""
    cats = P.event_cats(admin=admin)
    hfile = cn_holidays_file()
    quota = None
    if include_quota:
        from . import records as RC
        quota = RC.session_notify_usage(name, admin=admin, now=now)
    extra: dict = {**P.PREFERENCES, "dnd_active": False}
    if quota is not None:
        extra["session_quota"] = quota
    try:
        c = user_push(name)
    except ConfigError as e:
        st = P.allow_session(None, None, now=now, holiday_file=hfile)
        return {"set": False, "mute": [], "cats": cats, "session": P.default_session(), "session_status": st, "error": i18n.error_text(str(e), lang), **extra}
    if not c:
        st = P.allow_session(None, None, now=now, holiday_file=hfile)
        return {"set": False, "mute": [], "cats": cats, "session": P.default_session(), "session_status": st, **extra}
    extra.update(P.preferences(c), dnd_active=P.dnd_active(c, now))
    sess = c.get("session") if c.get("session") is not None else P.default_session()
    st = P.allow_session(c, None, now=now, holiday_file=hfile)
    return {"set": True, "target": P.target(c), "target_meta": P.target_meta(c), "kind": c["push"], "server": c["server"],
            "encrypted": bool(c.get("encrypt_key")), "token": bool(c.get("token")),
            "mute": list(c.get("mute") or []), "cats": cats,
            "session": sess, "session_status": st, **extra}


def set_user_push(name: str, form: dict | None) -> str:
    """存、删这人的推送（POST /api/push）。form 同 notify.toml 解析出的表（{push, bark: {key, server?, encrypt_key?}, mute?, session?} 或 {push, ntfy: {topic, server?, token?}, mute?, session?}）；
    为空或显式传 push 为空是删掉；不含 push 仅含个人偏好、或同渠道带 keep_credentials=True 时保留已保存的密钥原文与自建 server，只更新对应字段；
    clear_secret=True 时清除已保存的 encrypt_key / token；更换通道或密钥未显式传偏好 时自动保留原有偏好，避免误清空。先照 push.parse 校验，不过抛 ConfigError、不写。"""
    f = user_push_file(name)
    if not form or ("push" in form and form.get("push") in (None, "")):
        f.unlink(missing_ok=True)
        return _error_notice("ok_push_removed")
    if "push" not in form and ("mute" in form or "session" in form or P.PREFERENCES.keys() & form.keys()):
        cur = user_push(name)
        if not cur:
            raise ConfigError("还没填推送：先填写推送方式与密钥")
        c = dict(cur)
        try:
            c.update(P.preferences({**cur, **form}))
            if "mute" in form:
                c["mute"] = P.parse_mute(form.get("mute"), "推送")
            if "session" in form:
                if form.get("session") is None:
                    c.pop("session", None)
                else:
                    c["session"] = P.parse_session(form.get("session"), "推送")
        except P.ConfError as e:
            raise ConfigError(str(e)) from None
        f.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(f, P.dump(cast(P.PushConfig, c)), mode=0o600)
        if "session" in form and "mute" not in form:
            return _error_notice("ok_push_session_saved")
        return _error_notice("ok_push_mute_saved")
    try:
        prev_cur = user_push(name)
    except ConfigError:
        prev_cur = None
    merged = dict(form)
    if prev_cur:
        for key, value in P.preferences(prev_cur).items():
            merged.setdefault(key, value)
    if form.get("keep_credentials"):
        kind = form.get("push")
        if prev_cur and prev_cur.get("push") == kind:
            sec = dict(form.get(kind) or {}) if isinstance(form.get(kind), dict) else {}
            need = "key" if kind == "bark" else "topic"
            opt = "encrypt_key" if kind == "bark" else "token"
            if not (isinstance(sec.get(need), str) and sec[need].strip()):
                sec[need] = cast(Mapping[str, object], prev_cur)[need]
            if not sec.get("server") and prev_cur.get("server"):
                sec["server"] = prev_cur["server"]
            if form.get("clear_secret"):
                sec.pop(opt, None)
            elif not sec.get(opt) and prev_cur.get(opt):
                sec[opt] = cast(Mapping[str, object], prev_cur)[opt]
            merged[kind] = sec
    if "mute" not in form and prev_cur and prev_cur.get("mute"):
        merged["mute"] = list(prev_cur["mute"])
    if "session" not in form and prev_cur and prev_cur.get("session") is not None:
        merged["session"] = cast(Mapping[str, object], prev_cur)["session"]
    try:
        parsed = P.parse(merged, "推送")
        if parsed is None:
            raise ConfigError("推送缺少 push，请选择推送方式")
        c = _personal_push(parsed)
    except P.ConfError as e:
        raise ConfigError(str(e)) from None
    f.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(f, P.dump(c), mode=0o600)
    return _error_notice("ok_push_saved", target=_push_target_notice(c))


def send_session_push(who: _Sender, project: str, message: str, *, title: str | None = None, now: float | None = None) -> _SessionPush:
    """POST /api/notify/send（#370）：实验会话主动推送唯一入口。
    仅主节点发送（lease.need）；普通用户项目推给项目主人，管理员项目推给触发者本人（不群发全体管理员）；
    经 push.allow_session 判定：策略拦截回 {rc:0, sent:False, suppressed:True, reason} 不耗配额；
    放行则经 records.reserve_session_notify 核 10 分钟冷却与 24h 30/100 条限流后同步发一条（不重试），全量记 session_notify 审计。"""
    from . import lease, records as RC, users as U
    lease.need("发送实验会话推送")
    owner = U.owner_of(project)
    owner_acc = U.account(owner) if owner else None
    if owner_acc and owner_acc.get("role") != "admin":
        target_user = owner_acc["name"]
        target_admin = False
    else:
        target_user = who.name
        target_admin = (U.account(who.name) or {}).get("role") == "admin"
    push_title = title or f"labmon · {project}"
    try:
        conf = user_push(target_user)
    except ConfigError as e:
        reason = f"接收账号的推送配置有误：{e}"
        RC.commit_session_notify(project, who.name, target_user, sent=False, suppressed=True,
                                 code="bad_config", reason=reason, title=push_title, text=message, now=now)
        return {"rc": 0, "sent": False, "suppressed": True, "code": "bad_config", "reason": reason,
                "to": target_user, "project": project, "out": f"[labmon] 已按规则拦截（未发送）：{reason}\n"}
    verdict = P.allow_session(conf, project, now=now, holiday_file=cn_holidays_file())
    ch = conf["push"] if isinstance(conf, dict) else None
    if not verdict["allowed"]:
        RC.commit_session_notify(project, who.name, target_user, sent=False, suppressed=True,
                                 code=verdict["code"], reason=verdict["reason"], channel=ch,
                                 title=push_title, text=message, now=now)
        return {"rc": 0, "sent": False, "suppressed": True, "code": verdict["code"], "reason": verdict["reason"],
                "next_window": verdict["next_window"], "next_window_text": verdict["next_window_text"],
                "to": target_user, "project": project,
                "out": f"[labmon] 已按规则拦截（未发送）：{verdict['reason']}\n"}
    if os.environ.get("LABMON_NO_NOTIFY"):
        raise ConfigError("看板设着 LABMON_NO_NOTIFY，推送都不发")
    try:
        tok = RC.reserve_session_notify(target_user, project, admin=target_admin, now=now)
    except RC.NotifyQuota as e:
        RC.commit_session_notify(project, who.name, target_user, sent=False, suppressed=True,
                                 code=e.code, reason=str(e), channel=ch,
                                 title=push_title, text=message, now=now)
        raise
    try:
        err_msg = _send_one(cast(P.PushConfig, conf), push_title, message, U.notify_langs([target_user])[target_user],
                            names=[], cat="session_action")
    except BaseException:
        RC.release_session_notify(tok)
        raise
    if err_msg:
        log(f"会话推送失败（{target_user} / {project}）：{err_msg}")
        RC.commit_session_notify(project, who.name, target_user, sent=False, suppressed=False,
                                 code="send_failed", error=err_msg, channel=ch,
                                 title=push_title, text=message, token=tok, now=now)
        return {"rc": 1, "sent": False, "suppressed": False, "code": "send_failed", "error": err_msg,
                "to": target_user, "project": project, "err": f"[labmon] 推送未发出：{err_msg}\n"}
    log(f"会话推送了（{target_user} / {project}）：{P.body(message)[:40]}")
    RC.commit_session_notify(project, who.name, target_user, sent=True, suppressed=False,
                             code="ok", channel=ch, title=push_title, text=message, token=tok, now=now)
    return {"rc": 0, "sent": True, "suppressed": False, "code": "ok",
            "to": target_user, "project": project, "out": f"[labmon] 已推给 {target_user}（{project}）\n"}


def _test_notice() -> i18n.Notice:
    return i18n.notice("test", title="test_title", at=fmt_time(time.time(), sec=True))


def user_push_test(name: str, *, lang: str | None = None) -> str:
    """POST /api/push/test：同步推一条试推给这人自己（不弹窗），按 category=test 记审计；没填、写错、推不出去抛 ConfigError。"""
    if os.environ.get("LABMON_NO_NOTIFY"):
        raise ConfigError("看板设着 LABMON_NO_NOTIFY，推送都不发")
    c = user_push(name)
    if not c:
        raise ConfigError("还没填推送：先在上面填好、保存")
    from . import users
    if lang not in i18n.SUPPORTED_LANGS:
        lang = users.notify_langs([name])[name]
    title, msg = _render([_test_notice()], lang)[0]
    if err_msg := _send_one(c, title, msg, lang, names=[name], cat="test"):
        raise ConfigError(f"没发出去：{err_msg}")
    return _error_notice("ok_push_tested", target=_push_target_notice(c))


def notify_test(text: str | None = None, user: str | None = None) -> int:
    """labmon notify test [--user 账号] [文字]：在看板服务主机上测试指定账号（缺省为唯一管理员）的个人推送配置（也弹窗）。
    0 发出去了，1 没配推送/账号不明确或没发出去，3 配置写错。"""
    if os.environ.get("LABMON_NO_NOTIFY"):
        print("[labmon] 设着 LABMON_NO_NOTIFY，弹窗与推送都不发")
        return 1
    from . import users
    target_user = (user or "").strip()
    if not target_user:
        admins = users.admins()
        if len(admins) == 1:
            target_user = admins[0]
        elif len(admins) > 1:
            print(f"[labmon] 看板有多个管理员（{', '.join(admins)}），请用 --user <账号> 指定要测试的账号")
            return 1
        else:
            print("[labmon] 尚未初始化管理员账号：请先完成看板初始化并在网页「我的账号 → 推送」配置，或用 --user <账号> 指定")
            return 1
    path = user_push_file(target_user)
    try:
        conf = user_push(target_user)
    except ConfigError as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 3
    if conf is None:
        print(f"[labmon] 账号 {target_user} 还没配推送：请在看板网页「我的账号 → 推送」配置并测试（文件：{path}）")
        legacy = _notify_root() / "notify.toml"
        if legacy.is_file():
            print(f"[labmon] 检测到旧的全局配置 {legacy}，可执行：mkdir -p {path.parent} && mv {legacy} {path} && chmod 600 {path}")
        return 1
    if path.stat().st_mode & 0o077:
        print(f"[labmon] {path} 别人也能读，里面有推送密钥：chmod 600 {path}")
    msg = text or _test_notice()
    lang = users.notify_langs([target_user])[target_user]
    rendered = _render([msg], lang)
    if not rendered:
        return 1
    title, content = rendered[0]
    _popup([msg], lang)
    print(f"[labmon] 推给 {target_user}（{P.target(conf)}）")
    if error := _send_one(conf, title, content, lang, names=[target_user], cat="test", cli=True):
        print(f"[labmon] 没发出去：{error}", file=sys.stderr)
        return 1
    print("[labmon] 已发出，看手机有没有收到")
    return 0


def _entries(st: dict) -> str:
    """两个入口的地址（命令行打印）：内网入口按主机清单的 [server]（绑哪、有没有证书，#165），写错了照缺省写、serve 起不来时日志里有原因。"""
    try:
        conf = server()
    except ConfigError:
        conf = {"lan_bind": "127.0.0.1", "tls_cert": None}
    lan = f"{'https' if conf['tls_cert'] else 'http'}://{conf['lan_bind']}:{st['port']}/"
    return f"内网入口 {lan}" + (f"，公网入口 127.0.0.1:{st['public_port']}（给隧道接）" if st.get("public_port") else "")


def _domain() -> str:
    return f"gui/{os.getuid()}"


def installed() -> bool:
    """装了服务没有（托管配置在不在）。"""
    return (PLIST if MANAGER == "launchd" else UNIT_FILE).exists()


def _args() -> list[str]:
    """托管配置里存的命令行（plist 的 ProgramArguments、单元的 ExecStart=）；没装是空的。"""
    if not installed():
        return []
    if MANAGER == "launchd":
        return plistlib.loads(PLIST.read_bytes()).get("ProgramArguments", [])
    line = next((x for x in UNIT_FILE.read_text(encoding="utf-8").splitlines() if x.startswith("ExecStart=")), "ExecStart=")
    return [a.replace("%%", "%").replace("$$", "$") for a in shlex.split(line[len("ExecStart="):])]


def _read() -> dict:
    """读出现有服务的参数：port、public_port（公网入口，None 为没开）、interval（None 为按各项目配置）。"""
    st = {"port": PORT, "public_port": None, "interval": None}
    args = _args()
    for i, a in enumerate(args):
        if a == "--port":
            st["port"] = int(args[i + 1])
        elif a == "--interval":
            st["interval"] = int(args[i + 1])
        elif a == "--public-port":
            st["public_port"] = int(args[i + 1])
    return st


def _launchctl(*args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=check)


def _systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)


def _sd_arg(a: str) -> str:
    """ExecStart= 里的一个参数：有空白的加双引号，% 与 $ 写两遍（systemd 的说明符与变量展开）。
    引号与反斜杠不支持（解释器路径、配置路径、数字里没有），遇到就停下说清楚。"""
    if any(c in a for c in "\"'\\"):
        raise SystemExit(f"[labmon] 参数里有引号或反斜杠，写不进 systemd 单元：{a}")
    a = a.replace("%", "%%").replace("$", "$$")
    return f'"{a}"' if not a or any(c.isspace() for c in a) else a


def unit_text(args: list[str]) -> str:
    """systemd 用户单元（#164、#884）：挂了 30 秒后拉起（同 launchd 的 ThrottleInterval），输出追加到 LOG（append: 要 systemd ≥ 240）；
    默认设置 MALLOC_ARENA_MAX=2 抑制 glibc 多线程 arena 碎片膨胀（如需覆写可用 systemctl --user edit 写 drop-in）；
    开机自启靠 linger。停服务时 systemd 发 SIGTERM，serve 等这一轮采集做完、释放服务租约（#163，lease.release 最多 RELEASE_S 秒，
    远小于缺省 90 秒的 TimeoutStopSec）；不用 ExecStop：那时服务还在采集，释放后这一轮又续上。"""
    return ("[Unit]\nDescription=labmon 看板服务\nAfter=network-online.target\n\n[Service]\n"
            f"ExecStart={' '.join(map(_sd_arg, args))}\nWorkingDirectory={Path.home()}\n"
            f"Environment=PYTHONUNBUFFERED=1\nEnvironment=MALLOC_ARENA_MAX={DEFAULT_MALLOC_ARENA_MAX}\n"
            "Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin\n"
            f"Restart=always\nRestartSec=30\nStandardOutput=append:{LOG}\nStandardError=append:{LOG}\n\n"
            "[Install]\nWantedBy=default.target\n")


def _unit_has_arena_limit() -> bool:
    """检查 Linux systemd 单元及同目录 drop-in（labmon.service.d/*.conf）的 [Service] 段是否已配置 MALLOC_ARENA_MAX（#884）。"""
    if MANAGER != "systemd" or not UNIT_FILE.exists():
        return True
    files = [UNIT_FILE]
    drop_dir = UNIT_FILE.parent / f"{UNIT}.d"
    try:
        if drop_dir.is_dir():
            files.extend(sorted(p for p in drop_dir.iterdir() if p.is_file() and p.name.endswith(".conf")))
    except OSError:
        pass
    found = False
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            if path == UNIT_FILE:
                return True
            continue
        section = ""
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip()
                continue
            if section != "Service":
                continue
            k, eq, val = line.partition("=")
            if not eq:
                continue
            key = k.strip()
            val = val.strip()
            if key == "Environment":
                if not val:
                    found = False
                elif _ARENA_ENV_RE.search(val):
                    found = True
            elif key == "UnsetEnvironment":
                if val and any(tok.strip("\"'").split("=", 1)[0] == "MALLOC_ARENA_MAX" for tok in val.split()):
                    found = False
    return found


def linger_hint() -> str | None:
    """Linux：这个账号没开 linger（没人登录时用户的 systemd 不起，服务就不在）就先试着自己开；开不了返回给维护者做的那句。"""
    user = os.environ.get("USER") or str(os.getuid())
    try:
        r = subprocess.run(["loginctl", "show-user", user, "--property=Linger"], capture_output=True, text=True, timeout=10)
        if r.stdout.strip() == "Linger=yes":
            return None
        if subprocess.run(["loginctl", "enable-linger", user], capture_output=True, text=True, timeout=10).returncode == 0:
            return None
    except (OSError, subprocess.TimeoutExpired):
        pass
    return f"这个账号没开 linger：没人登录时服务起不来。请维护者跑一次 sudo loginctl enable-linger {user}"


def launchctl_bootstrap(domain, plist, *, run, delays=(.25, .5, 1, 2), retry_eio_only=True, sleep=None):
    for delay in (0, *delays):
        if delay:
            (sleep or time.sleep)(delay)
        result = run("bootstrap", domain, str(plist))
        if not result.returncode or (retry_eio_only and result.returncode != 5 and "Input/output error" not in result.stderr):
            return result
    return result


def _write_and_restart(st: dict) -> None:
    args = [sys.executable, "-u", "-m", "labmon", "serve", "--port", str(st["port"])]
    if st.get("interval"):
        args += ["--interval", str(st["interval"])]
    if st.get("public_port"):
        args += ["--public-port", str(st["public_port"])]
    LOG.parent.mkdir(parents=True, exist_ok=True)
    if MANAGER == "systemd":
        UNIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        UNIT_FILE.write_text(unit_text(args), encoding="utf-8")
        for step in (("daemon-reload",), ("enable", UNIT), ("restart", UNIT)):
            r = _systemctl(*step)
            if r.returncode:
                raise SystemExit(f"[labmon] systemctl --user {' '.join(step)} 失败：{r.stderr.strip()}（单元 {UNIT_FILE}）")
        if (hint := linger_hint()):
            print(f"[labmon] {hint}")
        return
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": args,
        "WorkingDirectory": str(Path.home()),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,                       # 反复崩溃时至少隔 30 秒再拉起
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "PYTHONUNBUFFERED": "1"},
    }))
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    # bootout 返回时旧进程可能还没退完，紧接着 bootstrap 会报 “5: Input/output error”，服务就停在未加载：稍等重试
    r = launchctl_bootstrap(_domain(), PLIST, run=_launchctl, delays=range(1, 10), retry_eio_only=False)
    if not r.returncode:
        return
    raise SystemExit(f"[labmon] launchctl bootstrap 失败：{r.stderr.strip()}（服务未加载，"  # pyright: ignore[reportUnboundVariable]  上面固定重试十次
                     f"可手动 launchctl bootstrap {_domain()} {PLIST}）")


def install(port: int | None, interval: int | None = None, public_port: int | None = None) -> int:
    """装上服务（或改端口、公网入口、采集间隔后重装）并重启。项目不在参数里：看板服务按登记加载（projects.py）。"""
    from .projects import project_ids
    st = _read()
    if port:
        st["port"] = port
    if public_port is not None:
        st["public_port"] = public_port or None
    if interval:
        st["interval"] = interval
    _write_and_restart(st)
    print(f"[labmon] 服务已（重新）启动：{len(project_ids())} 个项目，{_entries(st)}；日志 {LOG}")
    return 0


def restart() -> int:
    r = _launchctl("kickstart", "-k", f"{_domain()}/{LABEL}") if MANAGER == "launchd" else _systemctl("restart", UNIT)
    if r.returncode != 0:
        print(f"[labmon] 重启失败：{r.stderr.strip() or '服务没装？'}")
        return 1
    print("[labmon] 服务已重启")
    return 0


def restart_later(delay: int = 2) -> None:
    """过 delay 秒由服务管理重启看板服务（部署接口用，#164）。服务自己调 systemctl restart，停自己时会把调用者一起停掉，
    所以 Linux 上交给 systemd-run 起的临时单元；macOS 起一个脱离本进程组的 sleep + launchctl kickstart -k（launchd 停服务只杀它的进程组）。
    失败抛 OSError。"""
    if MANAGER == "systemd":
        r = subprocess.run(["systemd-run", "--user", f"--on-active={delay}", "--collect", f"--unit=labmon-restart-{int(time.time())}",
                            "systemctl", "--user", "restart", UNIT], capture_output=True, text=True)
        if r.returncode:
            raise OSError(f"systemd-run 失败：{r.stderr.strip()[:200]}")
        return
    subprocess.Popen(["/bin/sh", "-c", f"sleep {delay}; launchctl kickstart -k {_domain()}/{LABEL}"], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stop() -> int:
    """停服务、删服务管理的配置。服务停时自己释放服务租约（serve 的 SIGTERM）；本机标记置为备用（#163）：
    停下的这台以后再起、又读不到租约时不自认是主（读得到时照租约定）。"""
    from . import lease
    if MANAGER == "launchd":
        _launchctl("bootout", f"{_domain()}/{LABEL}")
        PLIST.unlink(missing_ok=True)
    else:
        _systemctl("disable", "--now", UNIT)
        UNIT_FILE.unlink(missing_ok=True)
        _systemctl("daemon-reload")
    if lease.known():
        lease.set_marker(False, "labmon service stop")
    print(f"[labmon] 服务已停止，{MANAGER} 的配置已删除")
    return 0


def _state() -> tuple[str, str, str, bool]:
    """服务管理眼里的状态：(状态, PID, 上次退出码, 在跑)。"""
    if MANAGER == "launchd":
        info = {}
        for line in _launchctl("print", f"{_domain()}/{LABEL}").stdout.splitlines():
            k, _, v = line.strip().partition(" = ")
            if k in ("state", "pid", "last exit code") and k not in info:
                info[k] = v
        return info.get("state", "未加载"), info.get("pid", "—"), info.get("last exit code", "—"), info.get("state") == "running"
    out = _systemctl("show", UNIT, "-p", "ActiveState", "-p", "SubState", "-p", "MainPID", "-p", "ExecMainStatus").stdout
    info = dict(cast(tuple[str, str], x.partition("=")[::2]) for x in out.splitlines())
    act = info.get("ActiveState") or "未加载"
    return f"{act}（{info.get('SubState') or '—'}）", info.get("MainPID") or "—", info.get("ExecMainStatus") or "—", act == "active"


def status() -> int:
    if not installed():
        print("[labmon] 没有安装服务（labmon service install）")
        return 1
    st = _read()
    state, pid, code, up = _state()
    print(f"[labmon] 状态：{state}  PID {pid}  上次退出码 {code}（{MANAGER}）")
    print(f"  {_entries(st)}" + (f"，采集间隔 {st['interval']} 秒" if st["interval"] else "") + f"；日志 {LOG}")
    if MANAGER == "systemd" and (hint := linger_hint()):
        print(f"  {hint}")
    from .projects import archived, cfg_file, registered
    gone = archived()
    for pid in registered():
        print(f"  项目 {pid}：{cfg_file(pid)}" + ("（已归档：看板不采集，labmon project restore 加回）" if pid in gone else ""))
    if MANAGER == "systemd" and not _unit_has_arena_limit():
        print("  托管单元未设置 MALLOC_ARENA_MAX：跑一次 labmon service install 更新配置，防止长跑后 glibc 内存碎片膨胀")
    print(f"  本机打开 http://127.0.0.1:{st['port']}/（要登录；还没有账号先 labmon user person <人员名>，再 labmon user add <账号> --person <人员名> --admin）")
    return 0 if up else 1
