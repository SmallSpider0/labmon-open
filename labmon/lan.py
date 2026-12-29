"""本机在不在内网：电脑带出去用时，平台与各服务器都连不上，不该当成它们都掉线了。

全局页采集、组内服务器轮探、项目页采集之前调 check()，有 ssh 连不上时再调一次。判断尽量不新开连接（频繁短连接可能被平台限流）：
- 各处 ssh 走 ControlMaster 长连接，每次连上、连不上都用 note() 记下；最近 FRESH 秒内连上过、之后没有连不上，就算在内网，不连网络；
- 否则才试连：先连平台网页端口，连不上再并发连各主机、各组内服务器的 ssh 端口（各 TIMEOUT 秒），
  有一个连得上（或被拒绝，说明网络是通的）就算在内网。在内网时只在有服务器连不上后试连一次，离线时每 TTL 秒一次。
离线时这几处都不连 ssh、不记连不上、不报掉线，统计里这段算没有数据；平台操作与立即探测直接拒绝。
结果几个线程共用；离线的起点写进状态目录 lan.json，服务重启后接着算。
测试可设环境变量 LABMON_LAN=on|off 直接指定。

ssh_argv / ssh_run：各处（全局页、项目页、组内服务器、worker 命令）连服务器的 ssh 都从这里拼、从这里跑，共用一条 ControlMaster 长连接。
"""
from __future__ import annotations

import hashlib
import logging
import os
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Callable, IO, Iterator, Literal, NotRequired, TypedDict, TypeVar, Unpack, overload
from urllib.parse import urlparse

from . import caps as CP
from . import util
from .config import ConfigError, active_hosts, host_ssh_key
from .records import log_events
from .state import load_json, save_json, state_dir

if TYPE_CHECKING:
    _Key = TypeVar("_Key")
    _Item = TypeVar("_Item")
    _Raw = TypeVar("_Raw")

    class _RunCommon(TypedDict, total=False):
        capture_output: bool
        timeout: float | None
        check: bool
        encoding: str
        errors: str
        stdin: int | IO[str] | IO[bytes]
        stdout: int | IO[str] | IO[bytes]
        stderr: int | IO[str] | IO[bytes]

    class _RunOptions(_RunCommon, total=False):
        input: str | bytes | None
        text: bool

    class _LanState(TypedDict):
        ok: bool
        since: float | None
        checked: NotRequired[int]

TTL = 20
FRESH = 180
TIMEOUT = 1.5
SshPurpose = Literal["background", "core", "interactive"]
SSH_LIMITS: dict[SshPurpose, int] = {"background": 2, "core": 2, "interactive": 2}
SSH_BUSY = "目标主机 SSH 通道繁忙，请求未发出，请稍后重试"
ERR = "本机不在内网"
_lock = threading.Lock()
_cache: dict = {"t": 0.0, "v": None}
_ssh: dict = {"ok": 0.0, "fail": 0.0}
CTL = os.path.expanduser("~/.ssh/cm-labmon-%C")
_SSH_OPT_ARGS = frozenset({"-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l", "-m", "-O", "-o", "-p", "-Q", "-R", "-S", "-W", "-w"})


class SshBusyError(TimeoutError):
    """本地准入超时，尚未发出远端命令。"""

    def __init__(self) -> None:
        super().__init__(SSH_BUSY)


class _SshGate:
    """每条复用通道独立分配三类槽位，仅冷连共用一把锁。"""

    def __init__(self) -> None:
        self.slots = {k: threading.BoundedSemaphore(n) for k, n in SSH_LIMITS.items()}
        self.connect_lock = threading.Lock()


_gates_lock = threading.Lock()
_gates: dict[tuple[str, str, str], _SshGate] = {}


def ctl_path(ctl_tag: str | None = None) -> str:
    """SSH ControlMaster 套接字路径：无 ctl_tag 沿用全局 CTL；带 ctl_tag（外部机/专用密钥）按标签哈希隔离，
    防止多用户或换钥复用旧连接，且控制长度不超过 UNIX domain socket 路径上限。"""
    if not ctl_tag:
        return CTL
    tag = hashlib.sha256(str(ctl_tag).encode()).hexdigest()[:12]
    return os.path.expanduser(f"~/.ssh/cm-labmon-{tag}-%C")


def ext_known_hosts(host_id: str) -> Path:
    """外部机/独立机专用的 known_hosts 文件（<state_dir>/known_hosts_ext/<host_id>），不与宿主机 ~/.ssh/known_hosts 混用。"""
    s = str(host_id or "").strip()
    if not s or "/" in s or "\\" in s or s.startswith(".") or ".." in s:
        raise ConfigError(f"主机 id 不合法：{host_id!r}")
    return state_dir() / "known_hosts_ext" / s


def ssh_argv(target: str, port: int | str, *extra: str, known_hosts: str | Path | None = None, identity: str | None = None, ctl_tag: str | None = None,
             isolated: bool = False) -> list[str]:
    """连一台服务器的 ssh 命令（不含远端命令）：每个 sshd 只保持一条长连接，15 分钟不用才断，15 秒心跳连丢 2 次约 30 秒淘汰半开死连接。
    主机密钥 accept-new：第一次连（续租后 fleet.forget 删掉旧条目，新容器就算第一次）自动记下，变了照样拒连。
    known_hosts：记在这个文件里（不给就是 ssh 缺省的 ~/.ssh/known_hosts；经 fleet.ssh 连的哪台记哪份由 fleet._ssh_cmd 定）。
    identity：专用私钥路径；传入时强制 -F /dev/null -o IdentityAgent=none -i <identity> -o IdentitiesOnly=yes，
    禁止读取宿主机 ~/.ssh/config、ssh-agent 或回退尝试维护者个人密钥。
    ctl_tag：按主机/归属隔离的 ControlPath 标签（防多用户或换钥复用旧长连接）。
    isolated：不带 identity 时（如切断控制套接字 -O exit）也加 -F /dev/null -o IdentityAgent=none。"""
    kh = ["-o", f"UserKnownHostsFile={known_hosts}"] if known_hosts else []
    iso = ["-F", "/dev/null", "-o", "IdentityAgent=none"] if (identity or isolated) else []
    ident = ["-i", str(identity), "-o", "IdentitiesOnly=yes"] if identity else []
    return ["ssh", *iso, "-o", "ControlMaster=auto", "-o", f"ControlPath={ctl_path(ctl_tag)}", "-o", "ControlPersist=15m",
            "-o", "ConnectTimeout=20", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
            "-o", "LogLevel=ERROR", "-o", "StrictHostKeyChecking=accept-new", *ident, *kh, "-p", str(port), *extra, target]


def _host_ctl_tag(h: dict) -> str | None:
    if host_ssh_key(h) == "managed" or CP.host_caps(h).home[0] == "local":
        return f"{h.get('owner') or ''}:{h['id']}"
    return None


def host_ssh_argv(h: dict, *extra: str, allow_missing_key: bool = False) -> list[str]:
    """按主机配置拼 ssh_argv（唯一实现，overview / workerctl / collect / lease 共用）：
    使用托管密钥（ssh_key=managed）时必须核实私钥文件实际存在，缺失时拒绝连接（抛 ConfigError），
    避免 OpenSSH 在 -i 指向不存在文件时回退尝试宿主机 ~/.ssh/id_* 默认密钥；同时启用 -F /dev/null、
    IdentityAgent=none、IdentitiesOnly=yes 与按机隔离的 ControlPath / known_hosts。
    allow_missing_key 仅用于 close_host_ssh 发 -O exit 关控制套接字。"""
    from .platform import ssh_identity               # platform 在顶层 import config，延迟 import 避免循环
    managed = host_ssh_key(h) == "managed"
    tag = _host_ctl_tag(h)
    identity = None
    if managed:
        p_id = ssh_identity(h)
        if not p_id or not Path(p_id).is_file():
            if not allow_missing_key:
                raise ConfigError(f"主机 {h['id']} 缺少托管 SSH 私钥（未生成或冷备恢复后未重建）：拒绝连接以避免回退宿主机密钥")
        else:
            identity = p_id
    kh = h.get("known_hosts")
    if not kh and tag:
        p = ext_known_hosts(str(h["id"]))
        p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        kh = str(p)
    return ssh_argv(h["ssh"], h["port"], *extra, known_hosts=kh, identity=identity, ctl_tag=tag, isolated=managed)


def close_host_ssh(h: dict, *, drop_known_hosts: bool = False) -> None:
    """切断一台主机的 ControlMaster 复用连接；drop_known_hosts 为真时同步清理该机独立 known_hosts（绝不触碰宿主机 ~/.ssh/known_hosts）。"""
    if h.get("ssh"):
        try:
            # %C 由 OpenSSH 展开。按主机标签筛选套接字，具体连接仍由 ssh 按目标和端口匹配。
            ctl = Path(ctl_path(_host_ctl_tag(h)))
            if any(p.is_socket() for p in ctl.parent.glob(ctl.name.replace("%C", "*"))):
                subprocess.run(host_ssh_argv(h, "-O", "exit", allow_missing_key=True), capture_output=True, timeout=10)
        except (ConfigError, OSError, subprocess.TimeoutExpired) as exc:
            logging.getLogger(__name__).warning("主机 %s 关闭 SSH 连接失败（%s）", h.get("id"), type(exc).__name__)
    if drop_known_hosts and h.get("id") is not None:
        try:
            ext_known_hosts(str(h["id"])).unlink(missing_ok=True)
        except (ConfigError, OSError) as exc:
            logging.getLogger(__name__).warning("主机 %s 清理 known_hosts 失败（%s）", h["id"], type(exc).__name__)


def _ssh_channel(cmd: list[str]) -> tuple[tuple[str, str, str], int | None] | None:
    """提取一条 ssh 命令对应的复用通道键 (ControlPath, port, target)；控制命令（-O）与非 ssh 命令返回 None 不占槽。"""
    if not cmd or Path(cmd[0]).name != "ssh":
        return None
    ctl, port, auto = "", "22", False
    i, n = 1, len(cmd)
    while i < n:
        arg = cmd[i]
        if arg == "--":
            i += 1
            break
        if arg == "-O":
            return None
        if arg in _SSH_OPT_ARGS:
            val = cmd[i + 1] if i + 1 < n else ""
            if arg == "-o" and val.startswith("ControlPath="):
                ctl = val.split("=", 1)[1]
            elif arg == "-o" and val == "ControlMaster=auto":
                auto = True
            elif arg == "-p":
                port = val
            i += 2
            continue
        if arg.startswith("-"):
            if arg.startswith("-oControlPath="):
                ctl = arg.split("=", 1)[1]
            elif arg == "-oControlMaster=auto":
                auto = True
            elif arg.startswith("-p") and len(arg) > 2:
                port = arg[2:]
            elif arg.startswith("-O"):
                return None
            i += 1
            continue
        break
    return ((ctl, port, cmd[i]), i if auto else None) if i < n and cmd[i] else None


def _ssh_slot_key(cmd: list[str]) -> tuple[str, str, str] | None:
    channel = _ssh_channel(cmd)
    return channel[0] if channel else None


def _get_gate(key: tuple[str, str, str]) -> _SshGate:
    with _gates_lock:
        gate = _gates.get(key)
        if gate is None:
            gate = _SshGate()
            _gates[key] = gate
        return gate


def _remaining(deadline: float) -> float:
    left = util.remaining(deadline, threading.TIMEOUT_MAX)
    if left <= 0:
        raise SshBusyError()
    return left


def _master_alive(cmd: list[str], timeout: float) -> bool | None:
    """只问本地复用进程。检查超时不能证明原连接已死。"""
    try:
        check = subprocess.run([*cmd[:-1], "-O", "check", cmd[-1]], capture_output=True, timeout=min(1, timeout))
    except subprocess.TimeoutExpired:
        return None
    return check.returncode == 0


@contextmanager
def _connection(gate: _SshGate, target: list[str], deadline: float, check: bool) -> Iterator[bool | None]:
    """返回原连接是否存活。普通命令无竞争时直接让 auto 复用或首连，省一次检查。"""
    locked = gate.connect_lock.acquire(blocking=False)
    try:
        alive = None
        delay = 0.1
        while check or not locked:
            alive = _master_alive(target, _remaining(deadline))
            if alive:
                if locked:
                    gate.connect_lock.release()
                    locked = False
                break
            if locked:
                break
            # 首条业务可能比握手慢得多，等锁期间也允许直接复用已建立的连接。
            locked = gate.connect_lock.acquire(timeout=min(delay, _remaining(deadline)))
            delay = min(1, delay * 2)
        yield alive
    finally:
        if locked:
            gate.connect_lock.release()


if TYPE_CHECKING:
    @overload
    def ssh_run(cmd: list[str], *, retry_mux: bool = False, background: bool = False, purpose: SshPurpose | None = None,
                deadline: float | None = None, text: Literal[True], input: str | None = None, **kw: Unpack[_RunCommon]) -> subprocess.CompletedProcess[str]: ...

    @overload
    def ssh_run(cmd: list[str], *, retry_mux: bool = False, background: bool = False, purpose: SshPurpose | None = None,
                deadline: float | None = None, **kw: Unpack[_RunOptions]) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]: ...


def ssh_run(cmd: list[str], *, retry_mux: bool = False, background: bool = False, purpose: SshPurpose | None = None,
            deadline: float | None = None, **kw: Unpack[_RunOptions]) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """按目标和用途准入。排队、冷连、执行和一次可选重试共用预算。"""
    start = util.monotonic()
    timeout = kw.get("timeout")
    if deadline is not None and timeout is not None:
        deadline = min(deadline, start + timeout)
    channel = _ssh_channel(cmd)
    if channel is None:
        if deadline is not None:
            kw["timeout"] = _remaining(deadline)
        return subprocess.run(cmd, **kw)
    key, target_index = channel
    gate = _get_gate(key)
    if purpose is None:
        purpose = "background" if background else "interactive"
    slot = gate.slots[purpose]
    # 未限制远端运行时间的命令也只在本地等一分钟。
    bounded = deadline is not None or timeout is not None
    end = deadline if deadline is not None else start + (60 if timeout is None else timeout)

    def run() -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
        remaining = _remaining(end)
        if bounded:
            kw["timeout"] = remaining
        try:
            return subprocess.run(cmd, **kw)
        except subprocess.TimeoutExpired:
            note(False)
            raise

    if not slot.acquire(timeout=_remaining(end)):
        raise SshBusyError()
    try:
        if target_index is None:
            r = run()
        else:
            target = cmd[:target_index + 1]
            with _connection(gate, target, end, retry_mux) as reused:
                r = run()
            if retry_mux and reused and r.returncode == 255:
                # 仅可重放的采集在原连接确已失效时重试。保留第一次真实失败，不能改报未发出。
                try:
                    with _connection(gate, target, end, True) as alive:
                        if alive is False:
                            r = run()
                except SshBusyError:
                    pass
        note(r.returncode != 255)
        return r
    finally:
        slot.release()


def note(ok: bool, t: float | None = None) -> None:
    """一次 ssh 连上了（ok）或连不上（退出码 255、超时）。远端命令本身出错不算。"""
    _ssh["ok" if ok else "fail"] = time.time() if t is None else t


def targets() -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """要试连的 (主机, 端口)：(平台网址, 依赖内网的在用主机（link.needs_lan）与组内服务器的 ssh)。"""
    from . import fleet as F                 # fleet 在上层 import 本模块（ssh_argv），这里只能延迟 import
    from . import link as LK                 # link 顶层 import 本模块，延迟 import 避免循环
    web, out = set(), set()
    for h in active_hosts():
        if LK.needs_lan(h) and h.get("ssh"):
            out.add((h["ssh"].split("@")[-1], int(h["port"])))
        if h.get("platform"):
            u = urlparse(h["platform"])
            if u.hostname:
                web.add((u.hostname, u.port or (443 if u.scheme == "https" else 80)))
    try:
        cfg = F.conf()
    except Exception:  # noqa: BLE001 — 主机清单写错时只看在用主机
        cfg = None
    for s in (cfg or {}).get("servers", []):
        if s.get("ssh"):
            out.add((s["ssh"].split("@")[-1], int(s["port"])))
    return sorted(web), sorted(out - web)


def _reach(hp: tuple[str, int], *, deadline: float | None = None) -> bool:
    timeout = util.remaining(deadline, TIMEOUT)
    if not timeout:
        return False
    try:
        with socket.create_connection(hp, timeout=timeout):
            return True
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def _probe(deadline: float | None = None) -> bool:
    web, ts = targets()
    if not web and not ts:
        return True
    # 各平台依次试，给最后并行探测的整组 SSH 端口留一份时间。
    batches = len(web) + bool(ts)
    for i, target in enumerate(web):
        if deadline is not None and util.monotonic() >= deadline:
            return False
        end = util.share_deadline(deadline, batches - i)
        if _reach(target, deadline=end):
            return True
    if not ts or (deadline is not None and util.monotonic() >= deadline):
        return False
    reach = partial(_reach, deadline=deadline)
    if len(ts) == 1:
        return reach(ts[0])
    with ThreadPoolExecutor(max_workers=len(ts)) as ex:
        return any(ex.map(reach, ts))


def check(t: float | None = None, force: bool = False, *, deadline: float | None = None) -> _LanState:
    """{"ok": 在不在内网, "since": 离线起点, "checked": 这次查的时间}。没有要连的目标就算在。
    force：不用 TTL 内的缓存（平台操作前），最近 ssh 连上过照样不连网络。"""
    t = time.time() if t is None else t
    if not _lock.acquire(timeout=-1 if deadline is None else util.remaining(deadline, threading.TIMEOUT_MAX)):
        return {"ok": False, "since": None}
    try:
        env = os.environ.get("LABMON_LAN")
        fresh = env not in ("on", "off") and _ssh["ok"] > _ssh["fail"] and t - _ssh["ok"] < FRESH
        if fresh and _cache["v"] and _cache["v"]["ok"]:
            return _cache["v"]
        if not force and not fresh and _cache["v"] and t - _cache["t"] < TTL and _ssh["fail"] <= _cache["t"]:
            return _cache["v"]
        if env in ("on", "off"):
            ok = env == "on"
        else:
            ok = fresh or _probe(deadline)
        if deadline is not None and util.monotonic() >= deadline:
            # 等其他端口超时不能抹掉已连通的结果。到期后不再写缓存和日志。
            return {"ok": ok, "since": None}
        f = state_dir() / "lan.json"
        old = load_json(f, {})
        since = None if ok else ((old.get("since") or t) if old.get("ok") is False else t)    # 接着上次离线的起点
        v: _LanState = {"ok": ok, "since": since and round(since), "checked": round(t)}
        if old.get("ok") != ok or old.get("since") != v["since"]:
            state_dir().mkdir(parents=True, exist_ok=True)
            save_json(f, v)
        if old.get("ok") is not None and old["ok"] != ok:          # 进出内网记一条（第一次判定不记）
            log_events([{"kind": "lan", "msg": "本机离开内网：平台与各服务器连不上，暂停探测" if not ok
                         else f"本机回到内网（离开了约 {max(1, round((t - (old.get('since') or t)) / 60))} 分钟）"}], t)
        _cache.update(t=t, v=v)
        return v
    finally:
        _lock.release()


def gather(items: dict[_Key, _Item], fetch: Callable[[_Item], tuple[_Raw | None, str | None]], remote: Callable[[_Key], bool],
           t: float | None = None) -> tuple[_LanState, dict[_Key, tuple[_Raw | None, str | None]]]:
    """并行探测 items（{主机: 参数}，一键一台，各台走自己那条 ControlMaster 长连接，不多开连接；一台超时不拖慢别的），
    remote(键) 表示要连远程。本机不在内网时远程的不连，记 (None, ERR)；
    有远程的连不上，再查一次是不是刚离开内网，是就都记成 ERR（不算连不上）。返回 (内网状态, {键: (raw, err)})。"""
    far = [k for k in items if remote(k)]
    lan: _LanState = check(t) if far else {"ok": True, "since": None}
    with ThreadPoolExecutor(max_workers=max(1, len(items))) as ex:
        got = dict(zip(items, ex.map(lambda k: fetch(items[k]) if lan["ok"] or k not in far else (None, ERR), items)))
    if lan["ok"] and any(got[k][0] is None and got[k][1] != SSH_BUSY for k in far) and not check(t)["ok"]:
        lan = state()
        got.update({k: (None, ERR) for k in far})
    return lan, got


def state() -> _LanState:
    """上次查的结果（不连网络）：页面用。"""
    return _cache["v"] or load_json(state_dir() / "lan.json", {"ok": True, "since": None})
