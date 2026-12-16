"""本机 Colab 与 rclone 的唯一进程入口。仅显式幂等操作可重试。"""
from __future__ import annotations

import os
import contextlib
import hashlib
import tempfile
import weakref
import re
import subprocess
import sys
import threading
import time
from typing import Callable, Optional, Sequence, Tuple

Runner = Callable[[Sequence[str], float, Optional[str]], Tuple[int, str, str]]
BACKOFF = (2.0, 4.0)
READ_DEADLINE_S = 45.0
MIN_INTERVAL = 0.2
PROXY_TTL = 5.0
_board_hosts: tuple[str, ...] = ()
_proxy_known = False
_local = threading.local()
_proxy_lock = threading.Lock()
_proxy_cache: tuple[float, dict[str, str]] = (0, {})
_sessions_lock = threading.Lock()
_sessions: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
_last: dict[tuple[str, str], float] = {}
_MESSAGES = {
    "session_cap": "账号并发会话已满", "capacity": "当前档位无卡", "limited": "请求限流", "ineligible": "机型不可用或订阅资格不足",
    "auth": "Google 登录已失效，请在本机重新运行 colab login",
    "offline": "本机网络离线", "transient": "网络瞬态抖动", "reclaimed": "会话已回收或不存在",
    "other": "调用失败",
}

_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_UPDATE_NOTICE_RE = re.compile(
    r"^\s*(?:\[colab\]\s*)?(?:"
    r"A new version of (?:Colab CLI|colab-cli) is available:.*|"
    r"You can run ['\"`][^'\"`]+['\"`] to (?:upgrade(?: in place)?|update)\.?|"
    r"Run ['\"`][^'\"`]+['\"`] to (?:upgrade(?: in place)?|update)\.?|"
    r"To silence this check,\s*set\s+\"enable_update_check\":\s*false.*"
    r")\s*$",
    re.I,
)


def strip_update_notice(text: str) -> str:
    """剥离 google-colab-cli 0.8.0+ 混入 stdout/stderr 的版本更新提示行与 ANSI 转义（唯一实现）。"""
    clean = _ANSI_RE.sub("", text or "")
    kept = [ln for ln in clean.splitlines() if not _UPDATE_NOTICE_RE.match(ln)]
    return "\n".join(kept).strip()


def strip_traceback_frames(text: str) -> str:
    """保留 CLI 正文与异常链末端。Rich 框内的源码、局部变量和 Python 缩进帧均不可信。"""
    kept: list[str] = []
    frame = ""
    start = None
    for line in strip_update_notice(text).splitlines():
        stripped = line.strip()
        if frame == "rich":
            if stripped.startswith("╰") and stripped.endswith("╯"):
                frame = ""
            continue
        if stripped.startswith("╭") and "Traceback" in stripped:
            frame = "rich"
        elif stripped.startswith("Traceback (most recent call last)"):
            frame = "python"
        elif frame == "python" and (not stripped or line[0].isspace()):
            continue
        else:
            frame = ""
            kept.append(line)
            continue
        if start is None:
            start = len(kept)
        else:
            del kept[start:]
    if start is not None and not any(ln.strip() for ln in kept[start:]):
        kept.append("Traceback 不完整")
    return "\n".join(kept).strip()


_HTTP_CODE_RE = re.compile(
    r"\b(?:http(?:/[0-9.]+)?|status(?:[\s:=]+code)?|error)\s*[:=#]?\s*(400|410|412|429|502|503|504)\b"
    r"|\bcode\s*[:=#]\s*(400|410|412|429|502|503|504)\b"
    r"|\b(400|410|412|429|502|503|504)\s+(?:bad request|gone|precondition|too many|bad gateway|service unavailable|gateway timeout)\b"
    r"|^\s*(400|410|412|429|502|503|504)\s*$"
)


def _map_http_code(code: str, command: str) -> str:
    if code == "412":
        return "capacity"
    if code == "410":
        return "reclaimed"
    if code == "400":
        return "ineligible" if command in ("", "new", "create", "exec") else "other"
    return "transient"


def classify_error(detail: str, *, command: str = "", http_code: object = None, error_kind: str = "") -> str:
    """统一解析本机 CLI 与供给端回执。只有明确会话限制才能把普通 412 升为账号拒绝。"""
    s = strip_traceback_frames(detail).lower()
    m = _HTTP_CODE_RE.search(s)
    code = str(http_code or (next(filter(None, m.groups())) if m else ""))
    kind = error_kind.strip().lower()
    if code == "429" or kind in ("limited", "rate_limit", "rate_limit_429"):
        return "limited"
    if kind == "session_cap" or (code in ("", "412") and re.search(
        r"\b(?:too many (?:active |concurrent )?sessions|active session limit|"
        r"maximum number of (?:active |concurrent )?sessions|session limit exceeded)\b", " ".join(s.split()),
    )):
        return "session_cap"
    if code in ("412", "400", "410", "502", "503", "504"):
        return _map_http_code(code, command)
    if kind == "capacity_412":
        return "capacity"
    if kind and kind != "other":
        return kind
    if re.search(r"allocation refused|precondition failed|capacity limit|no available (?:gpu|tpu|runtime)"
                 r"|cannot currently connect to a gpu|no backend with gpu", s):
        return "capacity"
    if command in ("", "new", "create", "exec") and re.search(
        r"backend rejected accelerator|not have quota or entitlement|entitlement for this accelerator|unsupported accelerator",
        s,
    ):
        return "ineligible"
    if re.search(r"too many requests|rate[ _-]?limit(?:ed| exceeded)?", s):
        return "limited"
    if re.search(r"not authenticated|please run [`'\"]?colab login|invalid_grant|oauth.{0,40}expired|authentication required", s):
        return "auth"
    if re.search(r"(?:session|runtime|assignment|server).{0,80}(?:not found|does not exist|expired|reclaimed|terminated|\b410\b)"
                 r"|no (?:active )?(?:session|runtime)|会话已回收", s):
        return "reclaimed"
    if re.search(r"network is (?:unreachable|down)|offline|no route to host|name resolution|nodename nor servname|name or service not known|internet disconnected", s):
        return "offline"
    if not re.search(r"certificate[ _]verify[ _]failed|hostname mismatch|wrong.version.number", s) and re.search(
            r"ssl eof|ssl(?:eof)?error|tls handshake|ssl handshake|maxretryerror|timed? ?out|connect failed|connection (?:reset|aborted)|unexpected[_ ]eof|eof occurred in violation of protocol|broken pipe|proxyerror|cannot connect to proxy|tunnel connection failed", s):
        return "transient"
    return "other"


def diagnostic(detail: str, *, command: str = "") -> str:
    return _MESSAGES[classify_error(detail, command=command)]


def failure_summary(detail: str, kind: str = "") -> str:
    """只输出固定诊断、已知异常名与错误码，避免回显 URL、命令、凭据或远端原文。"""
    clean = strip_traceback_frames(detail)
    label = _MESSAGES.get(kind) or {
        "lost": "未找到在途操作结果", "timeout": "操作超时", "config": "启动参数不完整",
        "forbidden": "操作未获授权", "probe_error": "远端进程探测失败", "ambiguous": "存在未命名会话，无法确认释卡",
    }.get(kind) or diagnostic(clean)
    for reason in ("仍存在于活跃列表中", "远端输出缺少结果标记", "远端输出不完整", "远端 JSON 解析失败",
                   "远端返回含敏感信息", "启动参数含敏感信息", "无法解析 colab usage 输出", "复核 sessions 失败"):
        if reason in clean:
            label = f"{reason} · {label}"
            break
    marks = re.findall(
        r"\b(?:SSLError|SSLEOFError|ProxyError|MaxRetryError|HTTPStatusError|TimeoutExpired|ReadTimeout|ConnectTimeout|"
        r"ConnectionError|UNEXPECTED_EOF_WHILE_READING|CERTIFICATE_VERIFY_FAILED|"
        r"400|401|403|410|412|429|500|502|503|504)\b", clean,
    )
    return " · ".join([label, *list(dict.fromkeys(marks))[-3:]])


def parse_proxy(output: str) -> dict[str, str]:
    """仅取系统启用的手动代理和例外，忽略自动配置脚本。"""
    values = dict(re.findall(r"^\s*(\w+)\s*:\s*(\S+)\s*$", output, re.M))
    result = {}
    for key, var in (("HTTP", "HTTP_PROXY"), ("HTTPS", "HTTPS_PROXY"), ("SOCKS", "ALL_PROXY")):
        host, port = values.get(key + "Proxy"), values.get(key + "Port", "")
        if values.get(key + "Enable") == "1" and host and port.isdecimal():
            if ":" in host and not host.startswith("["):
                host = "[" + host + "]"
            scheme = "socks5" if key == "SOCKS" else "http"
            result[var] = f"{scheme}://{host}:{port}"
    block = re.search(r"ExceptionsList\s*:\s*<array>\s*\{([^}]*)}", output)
    if block:
        exceptions = re.findall(r"\d+\s*:\s*([^\s,]+)", block[1])
        if exceptions:
            result["NO_PROXY"] = ",".join(x.removeprefix("*") if x.startswith("*.") else x for x in exceptions)
    return result


def invalidate_proxy_cache() -> None:
    global _proxy_cache
    with _proxy_lock:
        _proxy_cache = (0, _proxy_cache[1])


def configure_managed_proxy(hosts: Sequence[str]) -> None:
    global _board_hosts
    _board_hosts = tuple(hosts)
    invalidate_proxy_cache()


def _system_proxy(*, deadline: float | None = None, clock=time.monotonic) -> dict[str, str]:
    global _proxy_cache, _proxy_known
    if sys.platform != "darwin":
        return {}
    if deadline is not None:
        left = deadline - time.monotonic()
        if left <= 0:
            return _proxy_cache[1]
        acquired = _proxy_lock.acquire(timeout=left)
    else:
        acquired = _proxy_lock.acquire()
    if not acquired:
        return _proxy_cache[1]
    try:
        now = clock()
        if now >= _proxy_cache[0]:
            sc_to = 2.0 if deadline is None else min(2.0, deadline - now)
            if sc_to <= 0:
                return _proxy_cache[1]
            try:
                output = subprocess.check_output(["/usr/sbin/scutil", "--proxy"], timeout=sc_to, text=True,
                                                 stderr=subprocess.DEVNULL, env={})
                proxy = parse_proxy(output)
                _proxy_known = True
            except (OSError, subprocess.SubprocessError):
                proxy = _proxy_cache[1]
            _proxy_cache = (now + PROXY_TTL, proxy)
        return _proxy_cache[1]
    finally:
        _proxy_lock.release()


def process_env(env: dict[str, str] | None = None, *, deadline: float | None = None,
                managed: bool = False, board_hosts: Sequence[str] = ()) -> dict[str, str]:
    base = os.environ if env is None else env
    result = {k: v for k, v in base.items() if k not in ("LABMON_TOKEN", "LABMON_AGENT_TOKEN", "LABMON_COLAB_HOST_TOKEN")}
    snapshot = _system_proxy(deadline=deadline)
    if managed or _board_hosts:
        if sys.platform == "darwin" and (_proxy_known or snapshot):
            for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
                result.pop(name, None)
                result.pop(name.lower(), None)
        exceptions = [result.get("NO_PROXY", ""), result.get("no_proxy", ""), snapshot.get("NO_PROXY", ""), *board_hosts, *_board_hosts]
        result["no_proxy"] = result["NO_PROXY"] = ",".join(dict.fromkeys(x.strip() for x in ",".join(exceptions).split(",") if x.strip()))
    for key, val in snapshot.items():
        if key.lower() not in result:
            result.setdefault(key, val)
    result.setdefault("PYTHONIOENCODING", "utf-8")
    result.setdefault("PYTHONUTF8", "1")
    return result


def _subcommand(argv: Sequence[str]) -> str:
    if len(argv) >= 4 and argv[1] == "--config":
        return argv[3]
    return argv[1] if len(argv) >= 2 else ""


def _session(argv: Sequence[str]) -> tuple[str, str]:
    sub = _subcommand(argv)
    if sub in ("listremotes", "about", "lsjson", "cleanup"):
        return ("rclone", next((v.split(":")[0] for v in argv[2:] if ":" in v), ""))
    config = argv[2] if len(argv) >= 3 and argv[1] == "--config" else ""
    return (config, argv[argv.index("-s") + 1] if "-s" in argv else "")


@contextlib.contextmanager
def session_guard(colab_config, server, *, deadline=None, required=True):
    """同配置、同会话串行。嵌套调用复用线程持有的文件锁。"""
    key = (colab_config or "", server or "")
    with _sessions_lock:
        lock = _sessions.setdefault(key, threading.RLock())
        if len(_last) > 256:
            for stale in list(_last):
                if stale not in _sessions:
                    _last.pop(stale, None)
    acquired = lock.acquire(timeout=max(0., deadline - time.monotonic())) if deadline is not None else lock.acquire()
    held = _local.held = getattr(_local, "held", set())
    try:
        if not acquired:
            if required:
                raise TimeoutError("等待会话锁超时")
            yield False
        elif not server or key in held or os.name != "posix":
            yield True
        else:
            import fcntl
            digest = hashlib.sha256(repr(key).encode()).hexdigest()
            path = os.path.join(tempfile.gettempdir(), "labmon-session-" + digest)
            with open(path, "a", encoding="utf-8") as stream:
                while True:
                    try:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if deadline is not None and time.monotonic() >= deadline:
                            if required:
                                raise TimeoutError("等待会话文件锁超时")
                            yield False
                            return
                        time.sleep(.05)
                held.add(key)
                try:
                    yield True
                finally:
                    held.remove(key)
    finally:
        if acquired:
            lock.release()


def _call(argv: Sequence[str], invoke: Callable[[float | None], tuple[int, str, str]], *,
          probe: bool, wait: Callable[[float], None] = time.sleep,
          deadline: float | None = None) -> tuple[int, str, str]:
    key = _session(argv)
    cmd = _subcommand(argv)
    for idx in range(4):
        delay = BACKOFF[idx] if idx < len(BACKOFF) else 0
        with session_guard(*key, deadline=deadline, required=False) as acquired:
            if not acquired:
                return -1, "", "timeout"
            pause = _last.get(key, 0) + MIN_INTERVAL - time.monotonic()
            if pause > 0:
                if deadline is not None:
                    left_p = deadline - time.monotonic()
                    if left_p <= pause:
                        return -1, "", "timeout"
                time.sleep(pause)
            rem = None if deadline is None else (deadline - time.monotonic())
            if rem is not None and rem <= 0:
                return -1, "", "timeout"
            # 幂等命令首轮最多用掉约三分之二，慢超时后仍留一次退避与重试。
            if probe and cmd in _IDEMPOTENT_COLAB_CMDS and rem is not None and delay and delay == BACKOFF[0] and rem > 3 * delay:
                rem *= 2 / 3
            _last[key] = time.monotonic()
            try:
                rc, out, err = invoke(rem)
            except (OSError, subprocess.TimeoutExpired) as exc:
                if re.search(r"unexpected[_ ]eof|handshake", str(exc), re.I):
                    delay = (0.5, 1, 2, 0)[idx]
                if not probe or not delay or (not isinstance(exc, subprocess.TimeoutExpired) and classify_error(str(exc), command=cmd) != "transient"):
                    raise
                if deadline is not None and (deadline - time.monotonic()) <= delay:
                    raise
                rc, out, err = -1, "", str(exc) or "timeout"
        if re.search(r"unexpected[_ ]eof|handshake", err + out, re.I):
            delay = (0.5, 1, 2, 0)[idx]
        if not rc or not probe or not delay or classify_error(err + "\n" + out, command=cmd) not in ("transient", "limited"):
            return rc, out, err
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= delay:
                return rc, out, err
        wait(delay)
    raise AssertionError


def transport(argv: Sequence[str], timeout: float, stdin_text: str | None = None, *,
              env: dict[str, str] | None = None, deadline: float | None = None) -> tuple[int, str, str]:
    penv = process_env(env, deadline=deadline)
    eff_to = timeout if deadline is None else min(timeout, deadline - time.monotonic())
    if eff_to <= 0:
        return -1, "", "timeout"
    proc = subprocess.run(list(argv), input=stdin_text, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=eff_to, env=penv)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


_IDEMPOTENT_COLAB_CMDS = frozenset({"sessions", "status", "usage", "ls", "stop"})


def colab(runner: Runner, argv: Sequence[str], timeout: float, source: str | None = None, *,
          entry: str = "", wait: Callable[[float], None] = time.sleep,
          deadline: float | None = None, idempotent: bool = False) -> tuple[int, str, str]:
    command = _subcommand(argv)
    if deadline is None:
        deadline = time.monotonic() + timeout
    if runner is transport:
        invoke: Callable[[float | None], tuple[int, str, str]] = (
            lambda rem: transport(argv, timeout if rem is None else min(timeout, rem), source, deadline=deadline)
        )
    else:
        invoke = lambda rem: runner(argv, timeout if rem is None else min(timeout, rem), source)
    allow_retry = (
        (command == "exec" and entry in ("relay_probe", "launch_check", "guard_status"))
        or (idempotent and command in _IDEMPOTENT_COLAB_CMDS)
    )
    return _call(
        argv,
        invoke,
        probe=allow_retry,
        wait=wait,
        deadline=deadline,
    )


def run(argv: list[str], *, timeout: float, env: dict[str, str] | None = None,
        deadline: float | None = None) -> subprocess.CompletedProcess[str]:
    sub = _subcommand(argv)
    rc, out, err = _call(
        argv,
        lambda rem: transport(argv, timeout if rem is None else min(timeout, rem), env=env, deadline=deadline),
        probe=sub in ("usage", "sessions", "status", "listremotes", "about"),
        deadline=deadline,
    )
    return subprocess.CompletedProcess(argv, rc, out, err)


def lsjson(argv: list[str], env: dict[str, str] | None, timeout: float, max_out_bytes: int) -> tuple[str, str | None]:
    """全盘扫描仅在明确瞬态错误时重试，超时或流量超限交给上层降级。"""
    rc, data, err = _call(argv, lambda _rem: _bounded(argv, env, timeout, max_out_bytes), probe=_subcommand(argv) == "lsjson")
    if rc == -1:
        return "", "timeout" if err == "deadline" else err
    return data, "rc" if rc else None


def _bounded(argv: list[str], env: dict[str, str] | None, timeout: float, max_out_bytes: int) -> tuple[int, str, str]:
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=process_env(env))
    except (OSError, subprocess.SubprocessError):
        return -1, "", "exec_error"
    # 并行排空错误管道，仅保留有限诊断信息，避免大盘扫描死锁。
    errors = bytearray()

    def drain() -> None:
        stream = proc.stderr
        if stream is not None:
            with stream:
                for part in iter(lambda: stream.read(4096), b""):
                    errors.extend(part[:4096 - len(errors)])

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    timed_out = False
    too_large = False

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(timeout, _on_timeout)
    timer.daemon = True
    timer.start()
    chunks: list[bytes] = []
    total = 0
    try:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_out_bytes:
                too_large = True
                try:
                    proc.kill()
                except OSError:
                    pass
                break
            chunks.append(chunk)
    except OSError:
        if not timed_out and not too_large:
            return -1, "", "exec_error"
    finally:
        timer.cancel()
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.SubprocessError:
                pass
        except subprocess.SubprocessError:
            pass
    if timed_out:
        return -1, "", "deadline"
    if too_large:
        return -1, "", "too_large"
    reader.join(timeout=1)
    if proc.returncode != 0:
        return 1, "", errors.decode("utf-8", "replace")
    try:
        return 0, b"".join(chunks).decode("utf-8"), ""
    except UnicodeDecodeError:
        return -1, "", "json_error"
