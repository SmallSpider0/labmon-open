"""统一主机传输适配层（唯一实现，#690 U6 / #725）。

收口所有按连通方式（ssh / agent / push）分叉的远端读取、下发与操作调度：
- 唯一分发入口 `link_for(h)` 消费 `caps.host_caps(h).link` 返回 `SSHLink` / `AgentLink` / `PushLink`；
- 统一抽象 `Link` 提供 `fetch`、`put`、`op(name, payload)`、`ops()`、`supports_op(name)` 与 `needs_lan`；
- 操作不在 `caps.ops` 时统一调用 `caps.supports(caps, f"queue_ops:{op}")` 返回自然中文不支持原因，
  不再在各调用处手写报错；
- SSH 与 Agent 两条通道的远端队列/日志操作严格走同一份 `labmon/worker/ops.py`：
  - SSH 端优先加载目标机已部署且摘要匹配的 zipapp 或散装 worker 模块，未部署或版本旧时
    以看板同源 `worker/{pure,osutil,ops}.py` 压缩包经 stdin 在远端内存加载执行（绝不手写第二份源码，不写远端临时文件）；
  - Agent 端经白名单结构化指令 `agent.dispatch` 转发给目标机 `labmon_agent.py`，后者经 `_load_worker_ops` 加载同一模块；
- 内网依赖归属收口到 `link.needs_lan` / `needs_lan(h)` / `ensure_lan(h)`：仅远程 SSH 主机需要内网，Agent 与 Push 不需要。
"""
from __future__ import annotations

import base64
import hashlib
import inspect
import json
import math
import re
import shlex
import subprocess
import threading
import time
import zlib
from abc import ABC, abstractmethod
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Callable, Protocol, TypedDict, Unpack, cast

from . import caps as CP
from . import lan as L
from . import lease as LS
from .worker import ops as WOPS
from .worker import osutil as WOS
from .worker import pure as WP

if TYPE_CHECKING:
    # 沿 caps 已有的配置引用复用注入回调。兼容只接收 stdin 的回调。
    _SSH = CP.CF.SshRunner

    class _FetchOptions(TypedDict, total=False):
        timeout: int
        put: dict | None
        t: float | None

    class _PutOptions(TypedDict, total=False):
        now: bool
        timeout: int
        ssh_fn: _SSH | None

    class _OpOptions(TypedDict, total=False):
        clock: Callable[[], float]
        timeout: float | None
        need_primary: bool | None
        ssh_fn: _SSH | None

    class _TimedSSH(Protocol):
        def __call__(self, host: dict, remote: str, /, *, stdin: str, timeout: float) -> tuple[int, str]: ...

_PUT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_READONLY_OPS = frozenset({"queue_ls", "queue_read_env", "job_log", "ping", "probe_now", "project_worker_state"})

# 远端单源 worker/ops.py 引导脚本（Python 3.8+ 纯标准库，绝不包含任何队列业务实现）
_SSH_OPS_BOOTSTRAP = """
import hashlib,json,os,sys,types,zipimport
sys.pycache_prefix=os.devnull
req=json.load(sys.stdin)
wh=os.path.expanduser(req.get('wh') or '')
names=('pure','osutil','ops')
pkg=types.ModuleType('worker')
sys.modules['worker']=pkg
pkg.__path__=[]
if 'bundle' in req:
    import base64,zlib
    srcs=json.loads(zlib.decompress(base64.b64decode(req['bundle'])))
    for nm in names:
        m=types.ModuleType('worker.'+nm)
        m.__package__='worker'
        sys.modules[m.__name__]=m
        exec(compile(srcs[nm],'<labmon-worker-%s>'%nm,'exec'),m.__dict__)
        setattr(pkg,nm,m)
else:
    def deployed():
        if not wh:
            return
        archive=os.path.join(wh,'labmon_worker.py')
        wd=os.path.join(wh,'worker')
        for path in (archive,wd):
            try:
                z=zipimport.zipimporter(path) if path==archive else None
                h=hashlib.sha256()
                for name in names:
                    if z:
                        h.update(z.get_data('worker/'+name+'.py'))
                    else:
                        with open(os.path.join(wd,name+'.py'),'rb') as f:
                            h.update(f.read())
                if h.hexdigest()[:16] in (req['sha'],req['packed_sha']):
                    return os.path.join(path,'worker') if z else wd
            except (OSError,ImportError):
                continue
    path=deployed()
    if not path:
        print(json.dumps({'need_bundle':True}))
        sys.exit(0)
    pkg.__path__=[path]
    import worker.ops
options={}
if req.get('spec',{}).get('job_limit'):
    os.environ["LABMON_HOME"]=wh
    pkg.__path__=[os.path.join(wh,'worker'),os.path.join(wh,'labmon_worker.py','worker')]
    try:
        from worker.sched import check_limits
    except (ImportError,AttributeError):
        print(json.dumps({'ok':False,'code':409,'error':'请先升级远端时长准入模块'}))
        sys.exit(2)
    options['limit_check']=check_limits
if req.get('spec',{}).get('maintenance') and getattr(pkg.ops,'MAINTENANCE_VERSION',None)!=1:
    print(json.dumps({'ok':False,'code':409,'error':'请先升级远端队列模块'}))
    sys.exit(2)
res=pkg.ops.run_op(req['op'],req.get('spec') or {},allow_shared=req.get('allow_shared',True),**options)
print(json.dumps(res,ensure_ascii=False))
sys.exit(0 if res.get('ok') else 2)
"""

_BUNDLE_LOCK = threading.Lock()
_BUNDLE_CACHE: tuple[tuple[tuple[int, int, int] | None, ...], str, str, str] | None = None


def _mod_source_bytes(mod: ModuleType) -> bytes:
    fp = getattr(mod, "__file__", None)
    if fp and Path(fp).is_file():
        return Path(fp).read_bytes()
    return inspect.getsource(mod).encode("utf-8")


def _ops_source_bundle() -> tuple[str, str, str]:
    """按文件签名进程内缓存同源 worker/{pure,osutil,ops}.py 压缩载荷与 16 位 SHA-256 摘要。"""
    global _BUNDLE_CACHE
    mods = (WP, WOS, WOPS)
    sig = tuple(WP.file_sig(getattr(m, "__file__", "") or "") for m in mods)
    with _BUNDLE_LOCK:
        if _BUNDLE_CACHE is not None and _BUNDLE_CACHE[0] == sig:
            return _BUNDLE_CACHE[1:]
    raw_bytes = [_mod_source_bytes(m) for m in mods]
    h = hashlib.sha256()
    for b in raw_bytes:
        h.update(b)
    sha = h.hexdigest()[:16]
    srcs = {
        nm: b.decode("utf-8")
        for nm, b in zip(("pure", "osutil", "ops"), raw_bytes)
    }
    # zipapp 打包会精简源码，解包后的散装文件也可能是这一版。
    from .workerctl import _strip_py_source
    packed_sha = hashlib.sha256("".join(_strip_py_source(src) for src in srcs.values()).encode("utf-8")).hexdigest()[:16]
    packed = base64.b64encode(
        zlib.compress(json.dumps(srcs, ensure_ascii=False).encode("utf-8"), 6)
    ).decode("ascii")
    with _BUNDLE_LOCK:
        _BUNDLE_CACHE = (sig, sha, packed_sha, packed)
    return sha, packed_sha, packed


def build_ssh_ops_invocation(
    host: dict,
    op: str,
    spec: dict | None = None,
    *,
    allow_shared: bool = True,
    with_bundle: bool = False,
) -> tuple[str, str]:
    """构造单次 SSH 执行 worker/ops.py 的 (远端命令, stdin JSON 载荷)。"""
    sha, packed_sha, bundle = _ops_source_bundle()
    py = str(host.get("python") or "python3")
    cmd = f"{shlex.quote(py)} -B -c {shlex.quote(_SSH_OPS_BOOTSTRAP)}"
    payload = json.dumps(
        {
            "op": op,
            "spec": spec or {},
            "wh": host.get("worker_home") or "",
            "sha": sha,
            "packed_sha": packed_sha,
            **({"bundle": bundle} if with_bundle else {}),
            "allow_shared": bool(allow_shared),
        },
        ensure_ascii=False,
    )
    return cmd, payload


def unique_reply_fields(pairs: list[tuple[str, object]]) -> dict:
    """写操作回执出现同名字段时，禁止用最后一个值覆盖前面的执行证据。"""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("回执字段重复")
    return result


def _ssh_reply(out: str) -> dict | None:
    """SSH 合并标准输出和诊断。只认一条协议回执，补包要求整个输出都是未执行证明。"""
    reply = None
    for line in out.split("\n"):
        if not line.lstrip().startswith("{"):
            continue
        if reply is not None:
            return None
        try:
            reply = json.loads(line, object_pairs_hook=unique_reply_fields)
        except (ValueError, RecursionError):
            return None
        if "need_bundle" in reply:
            if len(reply) != 1 or reply["need_bundle"] is not True or out.strip() != line.strip():
                return None
        elif "ok" not in reply and "error" not in reply:
            return None
    return reply


class LinkError(Exception):
    """传输层统一操作失败异常：code 为 HTTP 风格状态码，msg 为自然中文原因。"""

    def __init__(self, code: int, msg: str, *, maybe: bool = False) -> None:
        super().__init__(msg)
        self.code = int(code)
        self.msg = str(msg)
        self.maybe = bool(maybe)


def _valid_retry_identity(spec: dict, data: dict, names: set[str], http: bool) -> bool:
    """文件清单核对目录、代次和原标记。旧看板和原生池都不返回文件代次。"""
    file_fields = {"retry_seq", "state_id", "initial_ids", "state_dir", "previous_mtimes"}
    if "retried_attempts" in data:
        attempts = data["retried_attempts"]
        if (not http or data.get("backend") != "colab_pool" or file_fields.intersection(data)
                or not isinstance(attempts, dict) or attempts.keys() != names):
            return False
        for item in attempts.values():
            if not isinstance(item, dict) or "attempt_id" not in item or "end_ts" not in item:
                return False
            attempt, end = item["attempt_id"], item["end_ts"]
            if attempt is not None and (not isinstance(attempt, str) or not attempt.strip()):
                return False
            if end is not None and type(end) is not int and not (type(end) is float and math.isfinite(end)):
                return False
        return True
    if not file_fields.intersection(data):
        return http or not names
    state, seq, initial = data.get("state_id"), data.get("retry_seq"), data.get("initial_ids", {})
    if (not names or data.get("backend") == "colab_pool" or not WOS.valid_state_id(state) or type(seq) is not int or seq <= 0
            or not isinstance(initial, dict) or not initial.keys() <= names
            or not all(WOS.valid_state_id(value, directory=state) for value in initial.values())):
        return False
    directory, times = data.get("state_dir"), data.get("previous_mtimes")
    return (isinstance(directory, str) and bool(directory.strip()) and isinstance(times, dict)
            and times.keys() <= names and (not spec.get("all_failed") or times.keys() == names)
            and all(type(t) is float and math.isfinite(t) for t in times.values()))


def valid_retry_success(spec: dict, data: dict, *, http: bool = False) -> bool:
    """SSH、Agent 和 CLI 共同核对提交结果与原请求。"""
    code = data.get("code")
    if (data.get("ok") is not True or data.get("error") not in (None, "") or data.get("maybe") or data.get("standby")
            or (code is not None and (type(code) is not int or code != 200)) or "need_bundle" in data):
        return False
    if http and (not isinstance(data.get("out"), str) or not data["out"].strip()):
        return False
    names, forced = data.get("retried"), data.get("forced", [])
    if not isinstance(names, list) or not all(isinstance(n, str) and n and n not in (".", "..") and not WP.NAME_RE.search(n) for n in names):
        return False
    targets = set(names)
    return (len(targets) == len(names)
            and (bool(spec.get("all_failed")) or targets == {n.strip() for n in spec.get("names") or []})
            and ("all_failed" not in data or data["all_failed"] is bool(spec.get("all_failed")))
            and isinstance(forced, list) and (not forced or bool(spec.get("force")))
            and all(isinstance(f, dict) and f.get("name") in names for f in forced)
            and _valid_retry_identity(spec, data, targets, http))


RETRY_UNCERTAIN = "重跑回执不完整或矛盾，操作可能已生效，请先核对清单"


def _retry_receipt(spec: dict, data: object, rc: object, ok: object, error: object = None) -> dict:
    """两种传输只解包。退出码、状态、目标集合和代次须共同证明同一次提交。"""
    unknown = LinkError(502, RETRY_UNCERTAIN, maybe=True)
    if not isinstance(data, dict) or type(rc) is not int or type(ok) is not bool or data.get("ok") is not ok:
        raise unknown
    if not ok:
        code = data.get("code")
        if (rc != 2 or type(code) is not int or not 400 <= code < 600
                or not isinstance(data.get("error"), str) or not data["error"].strip()
                or data.keys() - {"ok", "code", "error"}):
            raise unknown
        raise LinkError(code, data["error"], maybe=code >= 500)
    if m := spec.get("maintenance"):
        if m["phase"] == "preview":
            if rc == 0 and isinstance(data.get("failure_version"), str) and len(data["failure_version"]) == 64:
                return data
            raise unknown
        if (data.get("operation_id") != m["operation_id"] or not isinstance(data.get("previous_mtimes"), dict)
                or data["previous_mtimes"].keys() != set(spec["names"])):
            raise unknown
    if rc != 0 or error not in (None, "") or not valid_retry_success(spec, data):
        raise unknown
    return data


class UnsupportedOpError(LinkError):
    """主机当前连通方式不支持该操作（msg 严格来自 caps.supports(caps, f'queue_ops:{op}')）。"""

    def __init__(self, op: str, msg: str) -> None:
        super().__init__(400, msg)
        self.op = str(op)


class LinkTransportError(LinkError):
    """底层连通失败（SSH 255、Agent 离线或超时），供多候选代办主机故障转移使用。"""

    def __init__(self, msg: str) -> None:
        super().__init__(502, msg)


class Link(ABC):
    """主机传输适配抽象基类（fetch / put / op / ops / needs_lan）。"""

    def __init__(self, host: dict, caps: CP.HostCaps) -> None:
        self.host = host
        self.caps = caps

    @property
    def kind(self) -> str:
        return self.caps.link

    @property
    @abstractmethod
    def needs_lan(self) -> bool:
        """当前主机连接是否依赖本机在内网。"""

    def ops(self) -> frozenset[str]:
        """当前连通方式支持的全部操作集合（来自 HostCaps.ops）。"""
        return self.caps.ops

    def supports_op(self, name: str) -> tuple[bool, str]:
        """按唯一能力表校验操作是否受支持，返回 (是否支持, 不支持时的自然中文原因)。"""
        return CP.supports(self.caps, f"queue_ops:{name}")

    def _require_op(self, name: str) -> None:
        ok, why = self.supports_op(name)
        if not ok:
            raise UnsupportedOpError(name, why)

    @abstractmethod
    def fetch(self, **kw: Unpack[_FetchOptions]) -> tuple[str | dict | None, str | None]:
        """拉取或读取主机状态快照。"""

    @abstractmethod
    def put(self, files: dict[str, dict], **kw: Unpack[_PutOptions]) -> tuple[bool, str]:
        """下发控制文件（如 sched.json / eta.json / returned.json）。"""

    @abstractmethod
    def op(self, name: str, payload: dict | None = None, **kw: Unpack[_OpOptions]) -> dict:
        """执行一项结构化远端操作；操作不受支持时统一抛 UnsupportedOpError。"""


def _accepts_ssh_timeout(run: _SSH) -> bool:
    # Mock 会把参数转交给 side_effect。只在调用前检查签名，避免因回调内部报错重放写操作。
    effect = getattr(run, "side_effect", None)
    try:
        inspect.signature(effect if callable(effect) else run).bind_partial(timeout=0)
    except (TypeError, ValueError):
        return False
    return True


class SSHLink(Link):
    """SSH 长连接通道（及无 ssh 地址的本地测试桩）。"""

    @property
    def needs_lan(self) -> bool:
        if "ssh" in self.host or not isinstance(self.host.get("caps"), dict):
            return bool(self.host.get("ssh"))
        return True

    def fetch(self, *, timeout: int = 60, **_kw: object) -> tuple[str | None, str | None]:
        self._require_op("fetch")
        from . import overview as OV
        return OV.fetch(self.host, timeout=timeout)

    def put(self, files: dict[str, dict], *, now: bool = True, timeout: int = 20, ssh_fn: _SSH | None = None, **_kw: object) -> tuple[bool, str]:
        self._require_op("put")
        LS.need("下发主机控制文件")
        from . import config as CF
        from . import workerctl as W
        clean = {
            k: v for k, v in (files or {}).items()
            if isinstance(k, str) and _PUT_NAME_RE.fullmatch(k) and isinstance(v, dict)
        }
        if not clean:
            return True, ""
        hid = str(self.host.get("id") or "")
        wh = str(self.host.get("worker_home") or "").rstrip("/")
        if not wh or not hid:
            return False, "缺少目标主机的 worker_home 或主机 id"
        d = CF.shell_path(f"{wh}/hosts/{hid}")
        stdin_data = "".join(
            f"{n}\t{json.dumps(v, ensure_ascii=False, separators=(',', ':'))}\n"
            for n, v in clean.items()
        )
        remote = (
            f"if [ -d {d} ]; then "
            f"while IFS='\t' read -r _pn _pv; do "
            f"[ -n \"$_pn\" ] || continue; "
            f"printf '%s\\n' \"$_pv\" > {d}/\"$_pn\".tmp && mv {d}/\"$_pn\".tmp {d}/\"$_pn\"; "
            f"done; else cat >/dev/null; exit 1; fi"
        )
        run = ssh_fn or W.ssh
        try:
            if ssh_fn is None and _accepts_ssh_timeout(run):
                rc, out = cast("_TimedSSH", run)(self.host, remote, stdin=stdin_data, timeout=timeout)
            else:
                rc, out = run(self.host, remote, stdin=stdin_data)
        except L.SshBusyError as exc:
            return False, str(exc)
        if rc == 0:
            return True, ""
        return False, (out or "").strip() or f"SSH 写入控制文件失败（退出码 {rc}）"

    def op(self, name: str, payload: dict | None = None, *, timeout: float | None = None, ssh_fn: _SSH | None = None,
           clock: Callable[[], float] = time.monotonic, **_kw: object) -> dict:
        self._require_op(name)
        spec = payload or {}
        from . import workerctl as W
        limit = 30.0 if timeout is None else timeout
        if name in WOPS.OPS_NAMES:
            deadline = clock() + limit
            run = ssh_fn or W.ssh
            timed = _accepts_ssh_timeout(run)
            for retry in (False, True):
                cmd, stdin_data = build_ssh_ops_invocation(self.host, name, spec, with_bundle=retry)
                remaining = deadline - clock()
                try:
                    if remaining <= 0:
                        if name in _READONLY_OPS:
                            raise LinkTransportError("SSH 操作超时")
                        raise LinkError(429, "本地准备超时，请求未发出，请稍后重试")
                    if timed:
                        rc, out = cast("_TimedSSH", run)(self.host, cmd, stdin=stdin_data, timeout=remaining)
                    else:
                        rc, out = run(self.host, cmd, stdin=stdin_data)
                except L.SshBusyError as e:
                    raise LinkError(429, str(e)) from e
                except subprocess.TimeoutExpired as e:
                    msg = f"{self.host.get('id')}：SSH 操作超时"
                    if name in _READONLY_OPS:
                        raise LinkTransportError(msg) from e
                    raise LinkError(504, msg + "，请先核对清单", maybe=True) from e
                except (UnicodeError, OSError) as e:
                    if name != "queue_retry":
                        raise
                    raise LinkError(502, RETRY_UNCERTAIN, maybe=True) from e
                if rc == 255:
                    raise LinkTransportError(f"{self.host.get('id')}：{(out or '').strip() or 'SSH 连接失败'}")
                parsed = _ssh_reply(out)
                # 仅在远端明确尚未执行业务时补传，禁止重放结果不明的写入。
                if retry or type(rc) is not int or rc != 0 or parsed is None or "need_bundle" not in parsed:
                    break
                if spec.get("maintenance"):
                    raise LinkError(409, "请先升级远端队列模块")
            if name == "queue_retry":
                return _retry_receipt(spec, parsed, rc, rc == 0)
            if parsed is not None:
                if parsed.get("ok"):
                    return parsed
                code = int(parsed.get("code") or (400 if rc == 2 else 500))
                raise LinkError(code, str(parsed.get("error") or (out or "").strip() or f"远端执行失败（退出码 {rc}）"))
            raise LinkError(502, f"远端执行失败（{self.host.get('id')}，退出码 {rc}）：{(out or '').strip()[:300]}")

        hid = str(self.host.get("id") or "")
        if name == "clear_stopped":
            ok, msg = W.clear_stopped(
                hid,
                home=spec.get("worker_home") or self.host.get("worker_home"),
                target=self.host,
                ssh_fn=ssh_fn, timeout=15.0 if timeout is None else limit,
            )
            return {"ok": ok, "rc": 0 if ok else 1, "out": msg, **({} if ok else {"error": msg})}
        if name == "clear_overrides":
            ok, msg = W.clear_overrides(
                hid,
                home=spec.get("worker_home") or self.host.get("worker_home"),
                borrow_only=bool(spec.get("borrow_only")),
                clear_queues=spec.get("clear_queues"),
                target=self.host,
                ssh_fn=ssh_fn, timeout=limit,
            )
            return {"ok": ok, "rc": 0 if ok else 1, "out": msg, **({} if ok else {"error": msg})}
        if name == "reset_hist":
            rs = W.reset_hist(
                [self.host],
                str(spec.get("project") or ""),
                tag=spec.get("tag"),
                name=spec.get("name"),
                all_tags=bool(spec.get("all_tags")), dur=spec.get("dur", False),
                ssh_fn=ssh_fn, timeout=limit,
            )
            r0 = rs[0] if rs else {"rc": 1, "out": "重置失败"}
            return {"ok": r0.get("rc") == 0, "rc": int(r0.get("rc", 1)), "out": r0.get("out") or "", "data": r0}
        if name == "override":
            rs = W.override_each(
                str(spec.get("action") or ""),
                str(spec.get("kind") or ""),
                spec.get("target"),
                [hid],
                timeout=limit, until=spec.get("until"),
                now=bool(spec.get("now")),
                at=spec.get("at"),
                keep=spec.get("keep"),
                once=bool(spec.get("once")),
                by=spec.get("by"),
                expect_by=spec.get("expect_by"),
                **({"pool": spec.get("pool")} if spec.get("pool") else {}),
            )
            r0 = rs[0] if rs else {"rc": 1, "out": "下发失败"}
            return {"ok": r0.get("rc") == 0, "rc": int(r0.get("rc", 1)), "out": r0.get("out") or ""}
        if name == "project_init":
            rc, out = W.project_init(hid, spec.get("name"), who=spec.get("who"), timeout=limit)
            return {"ok": rc == 0, "rc": rc, "out": out}
        if name in ("worker_start", "worker_stop", "worker_cmd"):
            sub = "start" if name == "worker_start" else ("stop" if name == "worker_stop" else str(spec.get("sub") or "status"))
            opts = dict(spec.get("opts") or {})
            if name == "worker_start" and "deploy" in spec:
                opts["deploy"] = spec["deploy"]
            opts["timeout"] = limit
            rc, out = W.run_out(sub, hid, list(spec.get("args") or []), gpus=spec.get("gpus"), **opts)
            return {"ok": rc == 0, "rc": rc, "out": out}
        raise UnsupportedOpError(name, f"SSHLink 尚未直接封装操作 {name}")


class AgentLink(Link):
    """出站 HTTPS Agent 通道（免入站 SSH，经白名单结构化指令通信）。"""

    @property
    def needs_lan(self) -> bool:
        return False

    def fetch(self, *, put: dict | None = None, t: float | None = None, **_kw: object) -> tuple[dict | None, str | None]:
        self._require_op("fetch")
        from . import agent as AG
        return AG.fetch_overview(self.host, put=put, t=t)

    def put(self, files: dict[str, dict], *, now: bool = False, timeout: float = 15.0, **_kw: object) -> tuple[bool, str]:
        self._require_op("put")
        LS.need("下发主机控制文件")
        from . import agent as AG
        if now:
            return AG.push_put_now(self.host, files, timeout=timeout)
        AG.set_put(str(self.host["id"]), files)
        return True, ""

    def op(self, name: str, payload: dict | None = None, *, timeout: float | None = None,
           need_primary: bool | None = None, **_kw: object) -> dict:
        self._require_op(name)
        if name == "stop" and self.caps.source == "ephemeral":
            from . import ephemeral as EP
            spec = payload or {}
            hid = str(self.host.get("id") or "")
            who = str(spec.get("who") or "system")
            try:
                return EP.request_stop(hid, who=who, t=spec.get("t"))
            except EP.EphemeralError as e:
                raise LinkError(e.code, e.msg) from e
        from . import agent as AG
        hid = str(self.host["id"])
        if name == "queue_retry":
            why = AG.require_current_bundle(hid, "带失败代次的重跑")
            if why:
                raise LinkError(409, why)
        elif name == "queue_rm":
            spec = payload or {}
            if spec.get("dry_run") or spec.get("cascade_after"):
                feat = "--dry-run 预览" if spec.get("dry_run") else "--cascade-after 级联移除"
                why = AG.require_current_bundle(hid, feat)
                if why:
                    raise LinkError(409, why)
        elif name == "queue_read_env":
            spec = payload or {}
            if spec.get("strict_env") or spec.get("user_fence") or spec.get("data_root"):
                why = AG.require_current_bundle(hid, "未登记源清单的 .env 围栏校验")
                if why:
                    raise LinkError(409, why)
        eff_timeout = float(timeout) if timeout is not None else (
            AG.START_TIMEOUT_S if name == "worker_start" else AG.CMD_TIMEOUT_S
        )
        need_p = (name not in _READONLY_OPS) if need_primary is None else bool(need_primary)
        res = AG.dispatch(hid, name, payload or {}, timeout=eff_timeout, need_primary=need_p)
        if name == "queue_retry":
            reply = res if isinstance(res, dict) else {}
            return _retry_receipt(payload or {}, reply.get("data"), reply.get("rc"), reply.get("ok"), reply.get("error"))
        if name in WOPS.OPS_NAMES:
            if res.get("ok") and isinstance(res.get("data"), dict):
                return res["data"]
            data = cast(dict, res.get("data")) if isinstance(res.get("data"), dict) else {}
            err = data.get("error") or res.get("error") or res.get("out") or f"Agent 主机 {hid} 执行 {name} 失败"
            if res.get("rc") == 255 and type(data.get("code")) is not int:
                raise LinkTransportError(str(err))
            code = int(data.get("code") or (502 if res.get("rc") == 255 else 400))
            raise LinkError(code, str(err))
        return res


class PushLink(Link):
    """推模式临时实例通道（如 Colab，无入站 SSH 与常驻 worker，仅支持心跳上报与远程停止）。"""

    @property
    def needs_lan(self) -> bool:
        return False

    def fetch(self, **_kw: object) -> tuple[None, None]:
        self._require_op("fetch")
        return None, None  # pragma: no cover

    def put(self, files: dict[str, dict], **_kw: object) -> tuple[bool, str]:
        self._require_op("put")
        return False, ""  # pragma: no cover

    def op(self, name: str, payload: dict | None = None, **_kw: object) -> dict:
        self._require_op(name)
        if name == "stop":
            from . import ephemeral as EP
            spec = payload or {}
            hid = str(self.host.get("id") or "")
            who = str(spec.get("who") or "system")
            try:
                return EP.request_stop(hid, who=who, t=spec.get("t"))
            except EP.EphemeralError as e:
                raise LinkError(e.code, e.msg) from e
        raise UnsupportedOpError(name, CP.supports(self.caps, f"queue_ops:{name}")[1])


_LINK_CLASSES: dict[str, type[Link]] = {
    "ssh": SSHLink,
    "agent": AgentLink,
    "push": PushLink,
}


def link_for(h: dict | None, *, caps: CP.HostCaps | None = None) -> Link:
    """主机配置/快照条目 → 唯一传输适配实例（消费 caps.host_caps(h).link）。"""
    host = h or {}
    if caps is None:
        c = CP.caps_of_entry(host) if isinstance(host.get("caps"), dict) else CP.host_caps(host)
    else:
        c = caps
    cls = _LINK_CLASSES.get(c.link)
    if cls is None:
        raise ValueError(f"未知主机连通方式：{c.link!r}")
    return cls(host, c)


def needs_lan(h: dict | None, *, caps: CP.HostCaps | None = None) -> bool:
    """判断访问该主机是否依赖本机在内网（唯一收口到 link_for(h).needs_lan）。"""
    return link_for(h, caps=caps).needs_lan


def ensure_lan(h: dict | None, *, t: float | None = None, force: bool = False,
               caps: CP.HostCaps | None = None) -> L._LanState:
    """仅当主机链路依赖内网（link.needs_lan）时调用 lan.check；Agent / Push / 本地桩直接放行。"""
    if not needs_lan(h, caps=caps):
        return {"ok": True, "since": None}
    return L.check(t=t, force=force)
