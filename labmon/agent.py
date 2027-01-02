"""出站 HTTPS Agent 主机接入通道（唯一实现，#402）：免入站 SSH 的常驻主机传输层与控制面。

安全与权限模型：
- 每台 transport = "agent" 主机绑定唯一受限主机令牌（前缀 lma_），仅在 <state_root>/agent_tokens.json（0600）
  中存 SHA-256 哈希，明文绝不落盘、不进日志；与 users.py 的账号会话/用户令牌彻底隔离；
- 双向硬编码控制动作白名单（ALLOWED_OPS），仅允许结构化队列/worker/受限日志操作，绝不开放任意远程 shell 或脚本执行；
- 所有写动作与同步路由严格遵守主备租约（lease.primary / lease.need），备用看板统一拒绝并提示切换主看板。

协议端点（由 serve.py 统一登记进 serve.ROUTES）：
- POST /api/agent/sync    周期上报 status.json、探针摘要、增量 worker.log/events.jsonl/usage.jsonl 与 queues/*.json，
                          响应下发 sched.json/eta.json/returned.json/hist_shared.json、probe_specs、主机配置与待执行指令；
- GET  /api/agent/poll    轻量长轮询，保证网页/CLI 队列与 worker 控制操作低延迟送达；
- POST /api/agent/ack     回报结构化控制指令执行结果，唤醒同步等待的上层调用方；
- GET  /api/agent/bundle  复用 workerctl.worker_bundle() 与 committed("probe.py") 下发 main 已提交代码供安全热更新。
- GET  /api/agent/source  向常驻 Agent 提供本次部署的独立源码。
"""
from __future__ import annotations

from .worker.osutil import file_lock
import copy
import hashlib
import hmac
import json
import re
import secrets
import subprocess
import threading
import time
import weakref
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Mapping, Sequence, TypeGuard, cast

from . import caps as CP
from .colab_pool import sharing as _sharing
from . import lease as LS
from . import users as U
from . import util
from .config import (
    HOSTS_LOCK, STANDALONE_DATA_ROOT, STALE_S, ConfigError, active_hosts, host_deletion_applied,
    hosts_file, user_hosts,
)
from .records import log_events
from .reply_contract import unique_reply_fields
from .state import cached_json, file_sig, load_json, load_json_strict, save_json, state_dir, state_root, write_atomic
from .worker.pure import merge_probe_delta, probe_hashes, sync_content_hash

if TYPE_CHECKING:
    from email.message import Message

TOKEN_PREFIX = "lma_"
AGENT_STALE_S = 90                 # Agent 超过此时长未 sync 视为离线（进入 health.link_step）
SYNC_INTERVAL_S = 15               # 建议 Agent 周期 sync 间隔（秒）
HEARTBEAT_PERSIST_S = 45           # status/probe 与其他字段均不变时跳过重盘写入的最大间隔（秒，AGENT_STALE_S // 2）
POLL_MAX_S = 25                    # 长轮询单次阻塞上限（秒）
CMD_TIMEOUT_S = 30.0               # 普通结构化控制指令同步等待上限（秒）
START_TIMEOUT_S = 75.0             # worker_start 含解包、等旧 worker 交接（labmon_agent.START_WAIT_S，#686）与启动核对的等待上限（秒）
SYNC_MAX_BYTES = 16 * 1024 * 1024  # POST /api/agent/sync 请求体上限（16 MiB，同时作用于 gzip 解压前后）
ACK_MAX_BYTES = 512 * 1024         # POST /api/agent/ack 请求体上限（512 KiB）
TOUCH_S = 3600                     # 令牌 last_seen 落盘节流（1 小时）
LOG_MAX_LINES = 400                # sync 单次保留 worker.log 尾部行数上限
EVENTS_MAX_ROWS = 400              # sync 单次上报 events 行数上限
USAGE_MAX_ROWS = 3000              # sync 单次上报 usage 行数上限
HOST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

# 双向硬编码白名单：绝不开放任意远程 shell 或脚本执行
ALLOWED_OPS = frozenset({
    "ping",
    "probe_now",
    "worker_start",
    "worker_stop",
    "worker_cmd",
    "override",
    "reset_hist",
    "clear_stopped",
    "clear_overrides",
    "project_init",
    "queue_ls",
    "queue_add",
    "queue_rm",
    "queue_reorder",
    "queue_extract",
    "queue_par",
    "queue_read_env",
    "queue_new",
    "queue_rollback_new",
    "queue_kill",
    "queue_retry",
    "job_log",
    "project_worker_state",
    "sync_put",
})

# 仅对 colab_pool 能力档案开放的池热卡租约专用白名单 op（绝不并入常驻机 ALLOWED_OPS，#1171）
COLAB_POOL_OPS = frozenset({
    "pool_lease_start",
    "pool_lease_reset",
})

ALLOWED_WORKER_SUBS = frozenset({"ls", "status", "add", "rm", "limit", "fit", "clean"})


@dataclass
class AgentIdent:
    """已通过鉴权的 Agent 身份（严格绑定单台 host_id，无法访问任何用户路由）。"""
    host_id: str
    token_hash: str
    created_by: str
    ephemeral: bool = False
    project: str | None = None
    instance_id: str | None = None
    can_update: bool = False


# ---------------- 令牌存储（0600 权限，Bearer 只存 SHA-256，独立卸载密钥按凭据保护） ----------------
_TOK_LOCK = threading.Lock()
_TOK_CACHE: list = [None, None, {"tokens": {}}]   # [path_str, file_sig, data]


def token_path() -> Path:
    return state_root() / "agent_tokens.json"


def _h(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class TokenStoreError(ConfigError):
    """存储不可用时禁止覆盖，错误信息不得带出文件内容。"""


def _valid_token_record(rec: dict) -> bool:
    if rec.get("kind") == "colab_provider":
        return bool(rec.get("pool_id"))
    if not isinstance(rec.get("host_id"), str) or not HOST_ID_RE.fullmatch(rec["host_id"]):
        return False
    if "host_gen" in rec and not _hex(rec["host_gen"]):
        return False
    if not {"revocation_id", "revocation_check", "install_id"}.intersection(rec):
        return True
    return (not rec.get("kind") and _hex(rec.get("host_gen")) and _hex(rec.get("install_id"))
            and _hex(rec.get("revocation_id")) and _hex(rec.get("revocation_check"), 64))


def _valid_token_tables(data: dict) -> bool:
    for name in ("tokens", "provider_epochs", "deleted_hosts"):
        if not isinstance(data.setdefault(name, {}), dict):
            return False
    for name in ("tokens", "deleted_hosts"):
        if not all(_hex(k, 64) and isinstance(v, dict) for k, v in data[name].items()):
            return False
    return (all(map(_valid_token_record, data["tokens"].values()))
            and all(type(n) is int and n >= 0 for n in data["provider_epochs"].values()))


def _parse_tokens(text: str) -> dict:
    try:
        data = json.loads(text, object_pairs_hook=unique_reply_fields)
        if not isinstance(data, dict) or "tokens" not in data or not _valid_token_tables(data):
            raise ValueError
        for digest, row in data["deleted_hosts"].items():
            if not _valid_deletion(row) or (row["state"] != "prepared" and digest in data["tokens"]):
                raise ValueError
        return data
    except (ValueError, RecursionError) as exc:
        raise TokenStoreError("Agent 令牌存储损坏，已停止读写") from exc


def _read_tokens(*, fresh: bool = False) -> dict:
    p = token_path()
    try:
        try:
            sig = file_sig(p, strict=True)
        except FileNotFoundError:
            return {"tokens": {}, "provider_epochs": {}, "deleted_hosts": {}}
        ps = str(p)
        path, cached_sig, data = _TOK_CACHE
        if not fresh and (path, cached_sig) == (ps, sig):
            return data
        data = _parse_tokens(p.read_text(encoding="utf-8"))
        if not fresh:
            _TOK_CACHE[:] = [ps, sig, data]
        return data
    except (OSError, UnicodeError) as exc:
        raise TokenStoreError("无法读取 Agent 令牌存储") from exc


@contextmanager
def _edit_tokens() -> Iterator[dict]:
    with _TOK_LOCK:
        p = token_path()
        with file_lock(p.with_suffix(".lock")):
            d = _read_tokens(fresh=True)
            yield d
            try:
                sig = write_atomic(p, json.dumps(d, ensure_ascii=False, indent=1), mode=0o600, with_sig=True)
            except OSError as exc:
                raise TokenStoreError("无法写入 Agent 令牌存储") from exc
            _TOK_CACHE[:] = [str(p), sig, d]


def _tok_summary(hkey: str, rec: dict) -> dict:
    return {
        "id": hkey[:12],
        "host_id": rec.get("host_id"),
        "prefix": rec.get("prefix"),
        "created_by": rec.get("created_by"),
        "t": rec.get("t"),
        "seen": rec.get("seen"),
        "agent_ver": rec.get("agent_ver"),
        "os": rec.get("os"),
        "arch": rec.get("arch"),
    }


def issue_token(hid: str, by: str, *, rotate: bool = False, t: float | None = None) -> tuple[str, dict]:
    """为单台 host_id 颁发或轮换受限 Agent 令牌；每台主机仅保留 1 个有效令牌，旧令牌即时作废。
    返回 (明文令牌（仅此处返回一次）, 脱敏摘要)；文件只存 SHA-256 哈希。"""
    t = time.time() if t is None else t
    hid = str(hid).strip()
    if not HOST_ID_RE.fullmatch(hid):
        raise U.Denied(400, f"主机 id 格式不合法：{hid!r}")
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    hkey = _h(raw)
    rec = {
        "host_id": hid,
        "prefix": raw[:12],
        "created_by": by,
        "t": round(t),
        "seen": None,
        "agent_ver": None,
        "os": None,
        "arch": None,
    }
    with HOSTS_LOCK:
        host = next((h for h in user_hosts() if h.get("id") == hid), None)
        if host and host.get("host_gen") is not None:
            if not _hex(host["host_gen"]):
                raise ConfigError("Agent 主机代次格式错误")
            rec["host_gen"] = host["host_gen"]
        with _edit_tokens() as d:
            _check_not_prepared(d, hid)
            tokens = d["tokens"]
            keep = {k: v for k, v in tokens.items() if v.get("host_id") != hid}
            old_n = len(tokens) - len(keep)
            keep[hkey] = rec
            d["tokens"] = keep
    verb = "轮换" if (rotate or old_n) else "颁发"
    log_events([{"kind": "account", "host": hid, "msg": f"{by} 为 Agent 主机 {hid} {verb}了主机令牌（{rec['prefix']}…）"}])
    return raw, _tok_summary(hkey, rec)


EPHEMERAL_TOKEN_TTL_S = 25 * 3600  # 临时 Agent 令牌硬过期上限（24h 运行上限 + 1h 收尾缓冲，释放即提前吊销）


def revoke_handoff(request):
    """只收回同一实例、本次恢复操作中已经失效的交接轮次。"""
    def matches(token):
        return (token.get("handoff_op") == request["recovery_op_id"]
                and token.get("instance_id") == request["instance_id"]
                and token.get("host_id") == request["host_id"]
                and token.get("project") == request["project"]
                and 0 < token.get("handoff_generation", 0) <= request.get("handoff_generation", request["generation"]))

    if any(matches(t) for t in _read_tokens()["tokens"].values()):
        with _edit_tokens() as data:
            data["tokens"] = {key: t for key, t in data["tokens"].items() if not matches(t)}


def handoff_available(tokens, hid, project, iid, op, now, *, before=None):
    """首次恢复要求无有效凭据。重探只可接替原交接签给同一实例的令牌。"""
    for token in tokens.values():
        if token.get("host_id") != hid:
            continue
        expires = token.get("expires_at")
        if type(expires) in (int, float) and 0 < expires < now:
            continue
        if not op or token.get("kind") != "ephemeral" or token.get("handoff_op") != op:
            return False
        if token.get("instance_id") != iid or token.get("project") != project:
            return False
        if before is not None and token["handoff_generation"] >= before:
            return False
    return True


def issue_ephemeral_token(
    hid: str,
    *,
    project: str,
    instance_id: str,
    by: str,
    ttl_s: float = EPHEMERAL_TOKEN_TTL_S,
    handoff: AbstractContextManager[tuple[str, int]] | None = None,
    t: float | None = None,
) -> tuple[str, dict]:
    """为临时 Colab Agent 实例颁发绑定 (host_id, instance_id, project) 的受限临时 Agent 令牌（仅存 SHA-256 哈希）。"""
    t = time.time() if t is None else float(t)
    hid = str(hid).strip()
    if not HOST_ID_RE.fullmatch(hid):
        raise U.Denied(400, f"主机 id 格式不合法：{hid!r}")
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    hkey = _h(raw)
    exp = round(t + max(300.0, min(float(ttl_s), float(EPHEMERAL_TOKEN_TTL_S))))
    rec = {
        "host_id": hid,
        "prefix": raw[:12],
        "created_by": by,
        "t": round(t),
        "seen": round(t),
        "agent_ver": None,
        "os": None,
        "arch": None,
        "kind": "ephemeral",
        "project": str(project),
        "instance_id": str(instance_id),
        "expires_at": exp,
    }
    # 交接先核对并锁住原实例和通道，令牌落盘后才更新通道，返回前释放全部锁。
    with handoff or nullcontext() as binding, _edit_tokens() as d:
        _check_not_prepared(d, hid)
        if binding:
            op, generation = binding
            if not handoff_available(d["tokens"], hid, project, instance_id, op, t, before=generation):
                raise U.Denied(409, "实例已有其他有效凭据")
            rec.update(handoff_op=op, handoff_generation=generation)
        keep = {}
        for k, v in d["tokens"].items():
            if not (isinstance(v, dict) and v.get("host_id") == hid):
                keep[k] = v
                continue
            # 普通重投保留同实例有效令牌。重探已证实原进程退出，在同一把锁下替换旧交接令牌。
            if (
                not binding and v.get("kind") == "ephemeral"
                and str(v.get("instance_id") or "") == str(instance_id)
                and float(v.get("expires_at") or 0) > t
            ):
                keep[k] = v
        keep[hkey] = rec
        d["tokens"] = keep
    return raw, _tok_summary(hkey, rec)


def token_info(hid: str) -> dict | None:
    """读取主机当前有效 Agent 令牌的脱敏摘要（绝不含明文）。"""
    d = _read_tokens()
    for k, v in d["tokens"].items():
        if isinstance(v, dict) and v.get("host_id") == str(hid):
            return _tok_summary(k, v)
    return None


def revoke_token(hid: str, by: str = "", *, token_hash: str | None = None, instance_id: str | None = None) -> bool:
    """吊销主机 hid 的 Agent 令牌，下一次 sync/poll/ack 立即 401 拒绝。
    指定 token_hash 或 instance_id 时仅精准吊销对应令牌，防止并发关闭旧实例误删同名新实例刚颁发的令牌（#739）。"""
    removed = False
    with _edit_tokens() as d:
        _check_not_prepared(d, hid)
        keep = {}
        for k, v in d["tokens"].items():
            if isinstance(v, dict) and v.get("host_id") == str(hid):
                if token_hash is not None and k != token_hash:
                    keep[k] = v
                    continue
                if instance_id is not None and str(v.get("instance_id") or "") != str(instance_id):
                    keep[k] = v
                    continue
                removed = True
            else:
                keep[k] = v
        if removed:
            d["tokens"] = keep
    if removed and by:
        log_events([{"kind": "account", "host": hid, "msg": f"{by} 吊销了 Agent 主机 {hid} 的主机令牌"}])
    return removed


def _active_agent_host(hid: str, *, allow_offline_ephemeral: bool = False, instance_id: str | None = None) -> dict | None:
    """查找在用且连通方式为 agent 的主机配置（含常驻 Agent 主机与活跃临时 Agent 主机）；已归还、已释放或切回 ssh 返回 None。
    allow_offline_ephemeral=True 仅供 Agent 鉴权与同步协议端点复用：允许心跳超 TTL 但未释放、未被新实例替代且令牌未过期的临时实例重新同步。"""
    for h in active_hosts():
        if str(h.get("id")) == str(hid) and CP.host_caps(h).link == "agent":
            return h
    from . import ephemeral as EP
    if allow_offline_ephemeral:
        return EP.auth_agent_host(hid, instance_id=instance_id)
    return EP.active_agent_host(hid)


def _bearer_hash(headers: Message | Mapping[str, str]) -> str:
    raw_auth = (headers.get("Authorization") or "").strip()
    kind, _, raw = raw_auth.partition(" ")
    if kind.lower() != "bearer" or not raw.strip():
        raise U.Denied(401, "缺少 Agent 令牌（Authorization: Bearer <令牌>）")
    tok = raw.strip()
    if not tok.startswith(TOKEN_PREFIX):
        raise U.Denied(401, "Agent 通道仅接受主机专用 Agent 令牌")
    return _h(tok)


class AgentAuthUnavailable(U.Denied):
    """本次请求读不到存储，不得通过重新读取改判为删除。"""


def auth(headers: Message | Mapping[str, str], *, t: float | None = None, sync_only: bool = False) -> AgentIdent:
    """校验 Agent 请求的 Authorization: Bearer lma_... 令牌并绑定单台在用 Agent 主机（含临时 Agent 主机）。"""
    t = time.time() if t is None else t
    try:
        return _authenticate(_bearer_hash(headers), t, sync_only)
    except (TokenStoreError, OSError):
        raise AgentAuthUnavailable(401, "Agent 令牌无效或已吊销") from None


def _authenticate(hkey: str, t: float, sync_only: bool) -> AgentIdent:
    data = _read_tokens()
    rec = data["tokens"].get(hkey)
    if hkey in data["deleted_hosts"] or not isinstance(rec, dict) or not rec.get("host_id"):
        raise U.Denied(401, "Agent 令牌无效或已吊销")
    hid = str(rec["host_id"])
    is_eph_tok = rec.get("kind") == "ephemeral"
    _check_handoff(rec)
    caps = _token_host_caps(hid, rec, is_eph_tok, t, sync_only)
    _touch_token(hkey, rec, t)
    return AgentIdent(
        host_id=hid,
        token_hash=hkey,
        created_by=str(rec.get("created_by") or ""),
        ephemeral=is_eph_tok,
        can_update=CP.supports(caps, "agent_auto_update")[0],
        project=str(rec["project"]) if is_eph_tok and rec.get("project") else None,
        instance_id=str(rec["instance_id"]) if is_eph_tok and rec.get("instance_id") else None,
    )


def _token_host_caps(hid: str, rec: dict, is_eph_tok: bool, t: float, sync_only: bool) -> CP.HostCaps:
    if is_eph_tok:
        exp = rec.get("expires_at")
        if isinstance(exp, (int, float)) and t > float(exp):
            raise U.Denied(401, f"临时主机 {hid} 的 Agent 令牌已过期")
    h = _active_agent_host(
        hid,
        allow_offline_ephemeral=is_eph_tok,
        instance_id=str(rec["instance_id"]) if is_eph_tok and rec.get("instance_id") else None,
    )
    if h is None or (h.get("releasing") and not sync_only):
        raise U.Denied(401, f"主机 {hid} 未启用 Agent 通道、已归还或已释放")
    caps = CP.host_caps(h)
    if is_eph_tok:
        if caps.source != "ephemeral":
            raise U.Denied(401, f"临时 Agent 令牌不能用于常驻主机 {hid}")
        if rec.get("instance_id") and h.get("instance_id") != rec.get("instance_id"):
            raise U.Denied(401, f"临时主机 {hid} 已被新实例接替，旧令牌已失效")
    elif caps.source == "ephemeral":
        raise U.Denied(401, f"常驻 Agent 令牌不能用于临时主机 {hid}")
    elif rec.get("host_gen") != h.get("host_gen"):
        raise U.Denied(401, "Agent 令牌无效或已吊销")
    return caps


def _touch_token(hkey: str, rec: dict, t: float) -> None:
    if t - (rec.get("seen") or 0) >= TOUCH_S:
        with _edit_tokens() as d:
            cur = d["tokens"].get(hkey)
            if cur is None or hkey in d["deleted_hosts"]:
                raise U.Denied(401, "Agent 令牌无效或已吊销")
            if t - (cur.get("seen") or 0) >= TOUCH_S:
                cur["seen"] = round(t)


# 常驻外部机的永久删除协议。普通代理即使能读写 Bearer、心跳和回执，也不能签发或确认删除。
_DELETE_TTL = 180 * 86400
_ACK_TTL = 7 * 86400
_ID_FIELDS = ("host_id", "host_gen", "install_id")


def _hex(value: object, size: int = 32) -> TypeGuard[str]:
    return isinstance(value, str) and len(value) == size and re.fullmatch("[0-9a-f]+", value) is not None


def _legacy_preparation(row: dict) -> bool:
    """旧清单没有代次时，准备记录仅用于恢复撤权，绝不转为可签发的墓碑。"""
    return row.get("state") == "prepared" and row.get("host_gen") is None and row.get("install_id") is None


def _valid_deletion(row: dict) -> bool:
    state = row.get("state")
    start = row.get("deleted_at")
    if row.get("kind") or (not _hex(row.get("host_gen")) and not _legacy_preparation(row)):
        return False
    if not (isinstance(row.get("host_id"), str) and HOST_ID_RE.fullmatch(row["host_id"])
            and _hex(row.get("deletion_id")) and type(start) is int
            and type(row.get("expires_at")) is int and row.get("reason") == "host_deleted"):
        return False
    if state == "acknowledged":
        ack = row.get("acknowledged_at")
        return type(ack) is int and start <= ack < start + _DELETE_TTL and row["expires_at"] == ack + _ACK_TTL
    return state in ("prepared", "committed") and row["expires_at"] == start + _DELETE_TTL


def _check_not_prepared(data: dict, hid: str) -> None:
    if any(r["host_id"] == hid and r["state"] == "prepared" for r in data["deleted_hosts"].values()):
        raise ConfigError("Agent 主机删除尚未完成，请等待主节点恢复")


def _need_revocation_primary() -> None:
    if not source_primary():
        raise U.Denied(409, "请在近期已确认租约的主看板操作", {"standby": True})


def _installation_key(rec: dict, *, create: bool = False) -> str | None:
    """根密钥独立于 Bearer，冷备只含随机引用及校验值。只有持令牌写锁的可信首次绑定可建根。"""
    salt = rec.get("revocation_id")
    if not _hex(salt) or not _hex(rec.get("install_id")) or not _hex(rec.get("host_gen")):
        return None
    path = state_root() / "agent_revocation.key"
    try:
        root = path.read_bytes()
    except FileNotFoundError:
        if not create:
            return None
        root = secrets.token_bytes(32)
        write_atomic(path, root, mode=0o600)
    if len(root) != 32:
        return None
    context = ["labmon-agent-revocation-v1", salt, *(rec[k] for k in _ID_FIELDS)]
    key = hmac.digest(root, json.dumps(context, separators=(",", ":")).encode("utf-8"), "sha256").hex()
    if create or (_hex(rec.get("revocation_check"), 64) and hmac.compare_digest(_h(key), rec["revocation_check"])):
        return key
    return None


def provision_revocation(who: AgentIdent, host_gen: str, install_id: str) -> str:
    """仅供看板本机可信安装流程调用。调用方须独立验证安装方和代次，并经代理不可见的
    保密认证通道一次性交付返回的随机密钥。禁止从 HTTP 调用或通过普通 sync 注册密钥。
    没有此通道时保持未绑定。重装或交付失败须轮换令牌后重新绑定。"""
    with HOSTS_LOCK:
        _need_revocation_primary()
        h = _active_agent_host(who.host_id)
        if (not h or not U.is_external_host(h) or not _hex(install_id)
                or not _hex(host_gen) or host_gen != h.get("host_gen")):
            raise U.Denied(401, "Agent 安装身份不匹配")
        with _edit_tokens() as data:
            _check_not_prepared(data, who.host_id)
            rec = data["tokens"].get(who.token_hash)
            if not rec or rec.get("kind") or rec.get("host_id") != who.host_id or rec.get("host_gen") != host_gen:
                raise U.Denied(401, "Agent 令牌无效或已吊销")
            if "install_id" in rec or "revocation_id" in rec:
                raise U.Denied(409, "该令牌已经绑定安装")
            rec.update(install_id=install_id, revocation_id=secrets.token_hex(16))
            key = _installation_key(rec, create=True)
            if not key:
                raise ConfigError("Agent 卸载认证凭据不可用")
            rec["revocation_check"] = _h(key)
        return key


def prepare_deletion(h: dict) -> str | None:
    """调用者持有 HOSTS_LOCK。只记录当前代次和令牌，不在准备阶段复制密钥或撤权。"""
    LS.need("删除 Agent 主机")
    hid = h["id"]
    with _edit_tokens() as data:
        _check_not_prepared(data, hid)
        matches = [(k, v) for k, v in data["tokens"].items() if v.get("host_id") == hid]
        if not matches:
            return None
        digest, rec = matches[0]
        if (len(matches) != 1 or rec.get("kind") or rec.get("host_gen") != h.get("host_gen")
                or (h.get("host_gen") is not None and not _hex(h["host_gen"]))):
            raise ConfigError("Agent 主机代次不符，无法提交删除")
        if rec.get("revocation_id"):
            _need_revocation_primary()
        now = int(util.now())
        deletion_id = secrets.token_hex(16)
        data["deleted_hosts"][digest] = dict(
            host_id=hid, host_gen=h.get("host_gen"), install_id=rec.get("install_id"),
            reason="host_deleted", state="prepared", deletion_id=deletion_id,
            deleted_at=now, expires_at=now + _DELETE_TTL,
        )
    return deletion_id


def _resolve_prepared(data: dict, digest: str, row: dict) -> bool | None:
    """删块和事务标记必须来自同次写入，且原令牌仍指向准备时的安装。"""
    hid = row["host_id"]
    rec = data["tokens"].get(digest)
    if not host_deletion_applied(hid, row["deletion_id"]):
        if not any(h.get("id") == hid for h in user_hosts()):
            raise ConfigError("缺少 Agent 删除事务标记，无法确认删除")
        del data["deleted_hosts"][digest]
        return None
    if not rec or rec.get("kind") or any(rec.get(k) != row.get(k) for k in _ID_FIELDS):
        raise ConfigError("Agent 删除绑定不一致，无法确认删除")
    del data["tokens"][digest]
    if _legacy_preparation(row):
        del data["deleted_hosts"][digest]
        return False
    bound = _installation_key(rec) is not None
    if rec.get("revocation_id"):
        _need_revocation_primary()
        row.update(revocation_id=rec["revocation_id"], revocation_check=rec["revocation_check"])
    row["state"] = "committed"
    return bound


def maintain_deletions() -> dict[str, bool]:
    """主节点启动及巡检时恢复准备事务，按首次删除或首次确认时间清除到期记录。"""
    now = util.now()
    def due(row: dict) -> bool:
        return row["state"] == "prepared" or row["expires_at"] <= now

    if not LS.primary() or not any(map(due, _read_tokens()["deleted_hosts"].values())):
        return {}
    committed = {}
    with HOSTS_LOCK:
        with _edit_tokens() as data:
            LS.need("恢复 Agent 删除事务")
            for digest, row in list(data["deleted_hosts"].items()):
                if row["state"] == "prepared":
                    bound = _resolve_prepared(data, digest, row)
                    if bound is None:
                        continue
                    committed[row["host_id"]] = bound
                if row["expires_at"] <= now:
                    data["deleted_hosts"].pop(digest, None)
        for hid in committed:
            clear_host(hid)
    return committed


def _proof(key: str, payload: dict) -> str:
    from .labmon_agent import _revocation_proof
    return _revocation_proof(key, payload)


def _deletion_match(data: dict, digest: str, headers: Message | Mapping[str, str], now: int) -> dict | None:
    row = data["deleted_hosts"].get(digest)
    if (not row or row["state"] != "committed" or not row["deleted_at"] <= now < row["expires_at"]
            or not _hex(row.get("revocation_check"), 64) or not _hex(row.get("install_id"))):
        return None
    for key, header in zip(_ID_FIELDS, ("Host-Id", "Host-Gen", "Install-Id")):
        if row[key] != headers.get("X-Labmon-" + header):
            return None
    return row


def _generation_removed(row: dict) -> bool:
    """恢复了旧清单时不签发。仅明确的新代次可与旧安装的回执并存。"""
    if not hosts_file().is_file():
        return False
    for h in user_hosts():
        if h.get("id") == row["host_id"]:
            return _hex(h.get("host_gen")) and h["host_gen"] != row["host_gen"]
    return True


def revocation_response(headers: Message | Mapping[str, str], completion: dict | None = None) -> tuple[int, dict] | None:
    """仅在普通鉴权拒绝后调用。挑战由客户端逐请求随机生成，客户端须核验本次挑战和时效。"""
    nonce = headers.get("X-Labmon-Agent-Nonce")
    if headers.get("X-Labmon-Agent-Revocation") != "1" or not _hex(nonce) or not source_primary():
        return None
    try:
        digest = _bearer_hash(headers)
        # 未知 Bearer 只查缓存索引。命中后与删机、重建、完成确认互斥，重新读盘。
        if digest not in _read_tokens()["deleted_hosts"]:
            return None
        with HOSTS_LOCK:
            return _respond_deleted(digest, headers, nonce, completion)
    except (OSError, U.Denied, ConfigError):
        return None


def _respond_deleted(digest: str, headers: Message | Mapping[str, str], nonce: str,
                     completion: dict | None) -> tuple[int, dict] | None:
    now = int(util.now())
    data = _read_tokens(fresh=True)
    row = _deletion_match(data, digest, headers, now)
    if row is None:
        return None
    key = _installation_key(row)
    if not key or not _generation_removed(row):
        return None
    fields = {k: row[k] for k in (*_ID_FIELDS, "deletion_id")}
    fields.update(protocol=1, nonce=nonce)
    if completion is not None:
        return _confirm_deletion(digest, row, fields, completion, key)
    now = int(util.now())
    if not source_primary() or not row["deleted_at"] <= now < row["expires_at"]:
        return None
    fields.update(code="host_deleted", issued_at=now, expires_at=now + 300)
    return 410, dict(fields, proof=_proof(key, fields))


def _confirm_deletion(digest: str, row: dict, fields: dict, body: dict, key: str) -> tuple[int, dict] | None:
    fields.update(code="uninstall_completed")
    proof = body.get("proof")
    if (type(body.get("protocol")) is not int or not _hex(proof, 64)
            or not hmac.compare_digest(_proof(key, fields), proof)
            or body != dict(fields, proof=proof)):
        return None
    with _edit_tokens() as data:
        now = int(util.now())
        current = data["deleted_hosts"].get(digest)
        if current != row or not row["deleted_at"] <= now < row["expires_at"] or not source_primary():
            raise U.Denied(401, "Agent 令牌无效或已吊销")
        current.update(state="acknowledged", acknowledged_at=now, expires_at=now + _ACK_TTL)
        del current["revocation_id"], current["revocation_check"]
    return 200, {"ok": True}


def _sh_quote(val: str) -> str:
    return "'" + str(val).replace("'", "'\\''") + "'"


def _ps_quote(val: str) -> str:
    return "'" + str(val).replace("'", "''") + "'"


def start_guide(hid: str, *, token: str | None = None, base_url: str | None = None) -> dict:
    """已装 CLI 优先，独立下载需看板读令牌。保留旧版已下载脚本的命令。"""
    url = (base_url or "https://<看板地址>").rstrip("/")
    tok = token or "<主机Agent令牌>"
    path = "/api/client/agent.py"
    guide = {"download_path": path}
    for prefix, quote, env, script in (
        ("", _sh_quote, "export LABMON_AGENT_TOKEN=", "python3 ~/.local/share/labmon/labmon_agent.py"),
        ("win_", _ps_quote, "$env:LABMON_AGENT_TOKEN=", r'python "$HOME\.local\share\labmon\labmon_agent.py"'),
    ):
        args = f"--url {quote(url)} --host {quote(hid)}"
        for action in ("install", "run"):
            tail = f"{action} {args}"
            guide[f"{prefix}{action}_cmd"] = f"{env}{quote(tok)}\n{script} {tail}"
            guide[f"{prefix}cli_{action}_cmd"] = f"{env}{quote(tok)}\nlabmon agent {tail}"

    download = url + path
    guide["download_install_cmd"] = (
        '(\n: "${LABMON_TOKEN:?请先设置看板只读令牌}" &&\n'
        'mkdir -p ~/.local/share/labmon &&\n'
        'code=$(printf "Authorization: Bearer %s\\n" "$LABMON_TOKEN" |\n'
        'curl -fSs -H @- -w "%{http_code}" -o ~/.local/share/labmon/labmon_agent.py.tmp '
        f'{_sh_quote(download)}) && [ "$code" = 200 ] &&\n'
        'mv ~/.local/share/labmon/labmon_agent.py.tmp ~/.local/share/labmon/labmon_agent.py &&\n'
        + "{\n" + guide["install_cmd"] + "\n}\n)"
    )
    guide["win_download_install_cmd"] = (
        '& {\n$ErrorActionPreference = "Stop"\n'
        'if (!$env:LABMON_TOKEN) { throw "请先设置看板只读令牌" }\n'
        '$dir = "$HOME\\.local\\share\\labmon"\n'
        'New-Item -ItemType Directory -Force -Path $dir | Out-Null\n'
        f'Invoke-WebRequest -UseBasicParsing -MaximumRedirection 0 -Uri {_ps_quote(download)} '
        '-Headers @{Authorization="Bearer $env:LABMON_TOKEN"} -OutFile "$dir\\labmon_agent.py.tmp"\n'
        'Move-Item -Force "$dir\\labmon_agent.py.tmp" "$dir\\labmon_agent.py"\n'
        + guide["win_install_cmd"] + "\n}"
    )
    return guide


# ---------------- 磁盘状态与按 state_dir() 隔离的运行时通道 ----------------
def _agent_dir() -> Path:
    return state_dir() / "agent"


def _state_file(hid: str) -> Path:
    return _agent_dir() / f"{hid}.json"


def _put_file(hid: str) -> Path:
    return _agent_dir() / f"{hid}.put.json"


@dataclass
class _PendingCmd:
    cmd_id: str
    op: str
    payload: dict
    created: float
    done: threading.Event
    result: dict | None = None


_UPGRADE_WINDOW_S = 600
_UPGRADE_REASON = "Agent 待升级，请更新并重启 Agent"


@dataclass
class _BundleUpgrade:
    token_hash: str
    retry_at: float
    suppressed: int = 0


class _HostChan:
    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.sync_lock = threading.Lock()
        self.upgrade: _BundleUpgrade | None = None
        self.pending: list[dict] = []          # 待投递给 Agent 的控制指令
        self.inflight: dict[str, _PendingCmd] = {}
        self.pollers: int = 0
        self.put_ver: int = 0
        self.put_sig: str = ""
        self.probe_specs: dict[str, dict] = {}  # project_id -> probe_spec
        # 本进程内两级增量同步基线确认标记（服务端重启后初始为 False，强制下一轮全量校准）
        self.status_verified: bool = False
        self.probe_verified: bool = False
        # 本进程最近一次写下状态文件后的 file_sig：一致时才信任落盘里的 status_sha / probe_sha / probe_queue_shas，
        # 文件被外部改写、恢复备份或服务端重启后按正文重算（#572 审查）
        self.saved_sig: tuple | None = None
        # 纯心跳节流跳过重盘写入时的轻量叠加层（严格受磁盘 file_sig 守卫，文件被改或删除立即失效）
        self.hb_sig: tuple | None = None
        self.hb_last_sync: float = 0.0
        self.hb_clock: int = 0
        self.hb_probe_t: float | None = None
        self.stop_requested: bool = False  # 临时 Agent 远程停止标志（由 EP.request_stop 秒级唤醒长轮询，#739）
        self.instance_id: str | None = None  # 临时 Agent 当前活跃实例 ID（防旧实例 poll/ack 跨实例串通道，#739）
        self.closed: bool = False  # clear_host 清理后置 True，立刻唤醒并终止旧实例在途 poll/ack


_HUB_LOCK = threading.Lock()
_HUBS: dict[tuple[str, str], _HostChan] = {}
_STATE_IO_LOCK = threading.Lock()  # 纯叶锁：序列化 clear_host 删盘与 sync 写盘，内部绝不嵌套其他锁（防旧 sync 复活状态文件，#739）


def _chan(hid: str) -> _HostChan:
    key = (str(_agent_dir()), str(hid))
    with _HUB_LOCK:
        ch = _HUBS.get(key)
        if ch is None:
            ch = _HostChan()
            _HUBS[key] = ch
        return ch


def _check_handoff(rec):
    if rec.get("handoff_op"):
        from . import ephemeral
        if not ephemeral.handoff_active(rec):
            raise U.Denied(401, "交接授权已失效")


def _check_channel(ch: _HostChan, hid: str, instance_id: str | None, token_hash: str | None = None) -> dict:
    """先取通道再复核令牌，旧请求不能在同名重建后拿走新指令。"""
    if ch.closed or (instance_id and ch.instance_id and ch.instance_id != instance_id):
        kind = "临时主机" if instance_id else "常驻主机"
        raise U.Denied(401, f"{kind} {hid} 通道已关闭或已被新实例接替")
    if token_hash is None:
        return {}
    try:
        data = _read_tokens()
        rec = data["tokens"].get(token_hash) if token_hash not in data["deleted_hosts"] else None
    except TokenStoreError:
        raise AgentAuthUnavailable(401, "Agent 令牌无效或已吊销") from None
    if not rec or rec.get("host_id") != hid:
        raise U.Denied(401, "Agent 令牌无效或已吊销")
    _check_handoff(rec)
    return rec


def _check_install(rec: dict, body: dict) -> None:
    """普通心跳只核验受信安装阶段登记的身份，绝不接收密钥或改绑。"""
    if not {"install_id", "host_gen", "revocation_protocol"}.intersection(body):
        return
    version = body.get("revocation_protocol")
    if (type(version) is not int or version != 1 or rec.get("kind")
            or not _hex(rec.get("revocation_check"), 64) or not _hex(rec.get("install_id"))
            or body.get("install_id") != rec["install_id"] or body.get("host_gen") != rec.get("host_gen")):
        raise U.Denied(401, "Agent 安装身份不匹配")


def signal_ephemeral_stop(hid: str) -> None:
    """设置临时 Agent 主机远程停止标志并立即唤醒在途 /api/agent/poll 长轮询（秒级响应，#739）。"""
    ch = _chan(hid)
    with ch.cond:
        ch.stop_requested = True
        ch.cond.notify_all()


def clear_host(hid: str) -> None:
    """删机或切回 SSH 时清理服务端缓存状态、待下发文件与在途指令。"""
    key = (str(_agent_dir()), str(hid))
    with _HUB_LOCK:
        ch = _HUBS.pop(key, None)
    if ch is not None:
        with ch.cond:
            ch.closed = True
            ch.upgrade = None
            ch.pending.clear()
            for pc in ch.inflight.values():
                pc.result = {"ok": False, "rc": 1, "error": f"主机 {hid} 已移除或退出 Agent 通道"}
                pc.done.set()
            ch.inflight.clear()
            ch.cond.notify_all()
    with _STATE_IO_LOCK:
        for p in (_state_file(hid), _put_file(hid)):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass


# ---------------- Worker / Probe 代码包缓存（复用 workerctl.worker_bundle） ----------------
_BUNDLE_LOCK = threading.Lock()
_BUNDLE_CACHE: dict = {}


def bundle() -> dict:
    """复用 workerctl.worker_bundle() 与 committed_probe() 打包 main 上已提交代码，带 SHA-256 摘要。"""
    from . import workerctl as W
    head = ""
    try:
        r = subprocess.run(["git", "-C", str(W.HERE), "rev-parse", W.DEPLOY_REF], capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            head = r.stdout.strip()
    except OSError:
        head = ""
    with _BUNDLE_LOCK:
        if head and _BUNDLE_CACHE.get("head") == head:
            return dict(_BUNDLE_CACHE["data"])
    b64, pkg_names = W.worker_bundle()
    probe_src = W.committed_probe()
    h = hashlib.sha256()
    h.update(b64.encode("ascii"))
    h.update(b"\n--probe--\n")
    h.update(probe_src.encode("utf-8"))
    sha = h.hexdigest()
    data = {
        "sha256": sha,
        "bundle_b64": b64,
        "pkg_names": pkg_names,
        "probe_py": probe_src,
    }
    with _BUNDLE_LOCK:
        if head:
            _BUNDLE_CACHE["head"] = head
            _BUNDLE_CACHE["data"] = data
    return dict(data)


def _bundle_sha() -> str | None:
    try:
        return bundle()["sha256"]
    except Exception:  # noqa: BLE001 — 测试无 git 仓库时降级跳过热更新提示
        return None


def record_bundle_426(who: AgentIdent) -> int | None:
    """返回本次日志应汇总的重复次数，窗口内返回 None。重复请求不推迟重探。"""
    ch = _chan(who.host_id)
    with ch.cond:
        now = util.now()
        prev = ch.upgrade
        # 打包期间可能已轮换令牌，迟到的旧请求不能覆盖新主体的状态。
        if ch.closed or who.token_hash not in _read_tokens()["tokens"]:
            return None
        if prev and prev.token_hash == who.token_hash and now < prev.retry_at:
            prev.suppressed += 1
            return None
        ch.upgrade = _BundleUpgrade(who.token_hash, now + _UPGRADE_WINDOW_S)
        return prev.suppressed if prev and prev.token_hash == who.token_hash else 0


def _bundle_upgrade(hid: str, token_hash: str | None = None, *, supported: bool = False) -> _BundleUpgrade | None:
    """仅保留当前身份的协议状态。轮换或撤销令牌后，运行态查询也立即生效。"""
    ch = _chan(hid)
    with ch.cond:
        prev = ch.upgrade
        if prev is None:
            return None
        tokens = _read_tokens()["tokens"]
        if token_hash is not None and token_hash not in tokens:
            return None
        if supported or (token_hash is not None and token_hash != prev.token_hash) or prev.token_hash not in tokens:
            ch.upgrade = None
        return ch.upgrade


def worker_tree_supported(who: AgentIdent) -> None:
    _bundle_upgrade(who.host_id, who.token_hash, supported=True)


def require_current_bundle(hid: str, feature: str) -> str | None:
    """核对在线 Agent 当前同步的 worker_sha 是否与本看板当前 bundle 一致（不一致返回中文原因，#871）。

    防止将 --dry-run / --cascade-after 等依赖新版 worker/ops.py 的指令派发给旧版 Agent（旧端会忽略新参数直接真实删行）。
    """
    if _bundle_upgrade(hid):
        return _UPGRADE_REASON
    want = _bundle_sha()
    if not want:
        return f"无法核对 Agent 主机 {hid} 的 worker 包版本，暂不支持 {feature}"
    st = _load_state(hid) or {}
    meta = cast(dict, st.get("meta")) if isinstance(st.get("meta"), dict) else {}
    got = meta.get("worker_sha")
    if got == want:
        return None
    return (
        f"Agent 主机 {hid} 的 worker 包尚未同步到当前版本，暂不支持 {feature}；"
        "请待 Agent 自动同步或重启 labmon_agent 后重试"
    )


# ---------------- 探针规格汇总、状态读取与 put 文件管理 ----------------
def _apply_hb_overlay(hid: str, sf: Path, raw: dict, *, copy_top: bool = False) -> dict:
    """将进程内受磁盘 file_sig 守卫的纯心跳时间戳叠加到状态字典；copy_top=True 时不改动入参顶层字典。"""
    ch = _chan(hid)
    with ch.cond:
        hb_sig = ch.hb_sig
        hb_last = ch.hb_last_sync
        hb_clock = ch.hb_clock
        hb_probe_t = ch.hb_probe_t
    if hb_sig is not None and file_sig(sf) == hb_sig and hb_last > float(raw.get("last_sync") or 0):
        out = dict(raw) if copy_top else raw
        out["last_sync"] = hb_last
        out["clock"] = hb_clock
        if hb_probe_t is not None and isinstance(out.get("probe"), dict):
            out["probe"] = dict(out["probe"], t=hb_probe_t)
        return out
    return dict(raw) if copy_top else raw


def _load_state(hid: str, *, readonly: bool = False) -> dict | None:
    """可写读者（如 overview._annotate）独立反序列化。项目只读同一代上报，裁剪后再复制。"""
    sf = _state_file(hid)
    raw = cached_json(sf) if readonly else load_json(sf, None)
    if not isinstance(raw, dict):
        return None
    return _apply_hb_overlay(hid, sf, raw)


def has_put_file(hid: str, name: str) -> bool:
    """判断 Agent 主机最近一次待下发/已下发 put 缓存中是否包含指定文件（用于重启后仍触发空 hist_shared 清空）。"""
    files, _ = _load_put(hid)
    return name in files


def _put_signature(files: dict) -> str:
    """对比签名时忽略各文件里的易变时间戳 t（与 overview._sig 同一口径）。"""
    return sync_content_hash({k: ({fk: fv for fk, fv in v.items() if fk != "t"} if isinstance(v, dict) else v)
                              for k, v in files.items()})


def set_put(hid: str, put_files: dict | None) -> bool:
    """更新待下发给 Agent 的文件集（sched.json/eta.json/returned.json/hist_shared.json），变更时唤醒长轮询。"""
    if not put_files:
        return False
    clean = {}
    for k, v in put_files.items():
        if isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9._-]+", k):
            clean[k] = v
    if not clean:
        return False
    sig = _put_signature(clean)
    ch = _chan(hid)
    with ch.cond:
        if ch.put_sig == sig and _put_file(hid).is_file():
            return False
        ch.put_sig = sig
        ch.put_ver += 1
        _agent_dir().mkdir(parents=True, exist_ok=True)
        save_json(_put_file(hid), {"sig": sig, "ver": ch.put_ver, "files": clean})
        ch.cond.notify_all()
        return True


def _load_put(hid: str) -> tuple[dict, str]:
    raw = load_json(_put_file(hid), None)
    if not isinstance(raw, dict):
        return {}, ""
    files = cast(dict, raw.get("files")) if isinstance(raw.get("files"), dict) else {}
    return files, str(raw.get("sig") or "")


def push_put_now(h: dict, files: dict[str, dict], *, timeout: float = 15.0) -> tuple[bool, str]:
    """将指定 put 文件（如更新后的 sched.json）原子写入待下发缓存，并同步经在线 Agent 落盘到目标机（#481）。"""
    hid = str(h["id"])
    clean = {k: v for k, v in (files or {}).items() if isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9._-]+", k) and isinstance(v, dict)}
    if not clean:
        return True, ""
    cur, _ = _load_put(hid)
    merged = {**cur, **clean}
    set_put(hid, merged)
    _, sig = _load_put(hid)
    if not is_online(hid):
        return False, f"Agent 主机 {hid} 当前离线"
    res = dispatch(hid, "sync_put", {"files": clean, "put_sig": sig}, timeout=timeout)
    if res.get("ok"):
        return True, ""
    return False, str(res.get("error") or res.get("out") or f"Agent 主机 {hid} 同步写入配置失败")


def register_probe_spec(hid: str, project_id: str, spec: dict) -> None:
    """登记某项目需要此 Agent 主机本地采集的探针规格（由 collect.py 每轮更新）。"""
    ch = _chan(hid)
    with ch.cond:
        ch.probe_specs[str(project_id)] = spec


def unregister_project(project_id: str, keep_hids: set[str] | None = None) -> None:
    """项目归档、删除或移出主机时，从当前状态目录下不再包含该项目的 Agent 主机注销其探针规格。"""
    pid = str(project_id)
    keep = keep_hids or set()
    ad = str(_agent_dir())
    with _HUB_LOCK:
        items = list(_HUBS.items())
    for (adir, hid), ch in items:
        if adir != ad or hid in keep:
            continue
        with ch.cond:
            ch.probe_specs.pop(pid, None)


def _is_wildcard_queue(q: dict) -> bool:
    """队列规格是否为通配符自动发现（discover 或 root/jobs 含 glob 通配符）。"""
    if q.get("discover"):
        return True
    s = f"{q.get('root') or ''}{q.get('jobs') or ''}"
    return any(c in s for c in "*?[")


def _merged_queue_id(q: dict) -> str:
    """为跨项目合并后的探针队列生成基于路径的唯一 ID，杜绝不同项目同名队列（如 train 或 auto）互相覆盖。"""
    key = f"{q.get('type') or ''}|{q.get('root') or ''}|{q.get('jobs') or ''}|{bool(q.get('discover'))}"
    return "q:" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _merged_check_id(c: dict) -> str:
    """为跨项目合并后的自定义检查生成基于完整命令规格的唯一 ID，杜绝不同项目同名检查互相覆盖。"""
    payload = json.dumps({
        "if": c.get("if"),
        "cmd": c.get("cmd"),
        "detail": list(c.get("detail") or []),
        "timeout": c.get("timeout", 20),
    }, sort_keys=True, ensure_ascii=False)
    return "c:" + hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def _probe_checks_map(probe: dict | None) -> dict[str, dict]:
    """将探针结果中的 checks 规整为 {id: check_dict} 映射（probe_for_project 与 sync_wakes 共用）。"""
    raw_cs = (probe.get("checks") or []) if isinstance(probe, dict) else []
    if isinstance(raw_cs, list):
        return {str(x["id"]): x for x in raw_cs if isinstance(x, dict) and x.get("id")}
    if isinstance(raw_cs, dict):
        return {str(k): v for k, v in raw_cs.items() if isinstance(v, dict)}
    return {}


def _find_probe_queue(p_qs: dict, q: dict) -> dict | None:
    """只按唯一探针 ID 或路径键匹配当前项目队列，绝不误拿其他项目同名 id 的结果（probe_for_project 与 sync_wakes 共用）。"""
    def current(row: dict) -> dict | None:
        # 旧代或其他项目收起的结果缺少任务正文，按缺失处理并触发即时采集。
        if row.get("readonly_done") and (not q.get("done_sig") or row.get("done_sig") != q["done_sig"]):
            return None
        return row

    mid = _merged_queue_id(q)
    if mid in p_qs and isinstance(p_qs[mid], dict):
        return current(p_qs[mid])
    qk = f"{q.get('root')}|{q.get('jobs')}"
    for qv in p_qs.values():
        if isinstance(qv, dict) and qv.get("_key") == qk:
            return current(qv)
    # 兼容单项目未合并探针（条目未打 _key 时按原 id 回退）
    qid = q.get("id")
    if qid and qid in p_qs and isinstance(p_qs[qid], dict) and not p_qs[qid].get("_key"):
        return current(p_qs[qid])
    return None


def _find_probe_wildcard_queues(p_qs: dict, q: dict) -> dict[str, dict]:
    """匹配通配符自动发现队列在合并探针中的展开条目，返回 {sub_name: entry}（probe_for_project 与 sync_wakes 共用）。"""
    mid = _merged_queue_id(q)
    prefix_merged = mid + ":"
    found: dict[str, dict] = {}
    for pk, pv in p_qs.items():
        if isinstance(pk, str) and pk.startswith(prefix_merged) and isinstance(pv, dict):
            found[pk[len(prefix_merged):]] = pv
    if found:
        return found
    qid = str(q.get("id") or "")
    if not qid:
        return {}
    prefix_raw = qid + ":"
    for pk, pv in p_qs.items():
        if isinstance(pk, str) and pk.startswith(prefix_raw) and isinstance(pv, dict) and not pv.get("_key"):
            found[pk[len(prefix_raw):]] = pv
    return found


def _find_probe_check(p_cs: dict, c: dict) -> dict | None:
    """只按完整检查规格生成的唯一探针键匹配，绝不误拿其他项目同名检查的结果（probe_for_project 与 sync_wakes 共用）。"""
    mcid = _merged_check_id(c)
    if mcid in p_cs and isinstance(p_cs[mcid], dict):
        return p_cs[mcid]
    # 兼容单项目未合并探针（p_cs 不含任何 c: 合并键时按原 id 回退）
    cid = str(c.get("id") or "")
    if cid and cid in p_cs and isinstance(p_cs[cid], dict) and not any(k.startswith("c:") for k in p_cs):
        return p_cs[cid]
    return None


def _status_running_sig(st: dict | None) -> set[tuple]:
    if not isinstance(st, dict):
        return set()
    return {
        (r.get("project"), r.get("root"), r.get("queue"), r.get("name"), r.get("t0"))
        for r in (st.get("running") or [])
        if isinstance(r, dict)
    }


def _status_queues_sig(st: dict | None) -> set[tuple]:
    if not isinstance(st, dict):
        return set()
    return {
        (
            q.get("project"),
            q.get("root"),
            q.get("jobs"),
            q.get("paused"),
            bool(q.get("empty")),
            bool(q.get("sleeping")),
        )
        for q in (st.get("queues") or [])
        if isinstance(q, dict)
    }


def _failed_keys(marks: dict) -> tuple:
    return tuple(sorted(k for k in marks if isinstance(k, str) and k.endswith(".failed")))


def _probe_queue_state_sig(qv: dict | None) -> tuple | None:
    """提取单条队列探针结果中的非指标离散状态签名（忽略进度行、日志尾部、活动时间戳与推演 plan/dur）。"""
    if not isinstance(qv, dict):
        return None
    cur = tuple(sorted(
        (str(c.get("name")), bool(c.get("alive")), bool(c.get("stopped")))
        for c in (qv.get("current") or [])
        if isinstance(c, dict) and c.get("name")
    ))
    marks = cast(dict, qv.get("marks")) if isinstance(qv.get("marks"), dict) else {}
    done_keys = tuple(sorted(k for k in marks if isinstance(k, str) and k.endswith(".done")))
    failed_keys = _failed_keys(marks)
    jobs = tuple(
        str(j.get("name"))
        for j in (qv.get("jobs") or [])
        if isinstance(j, dict) and j.get("name") is not None
    )
    wk = cast(dict, qv.get("worker")) if isinstance(qv.get("worker"), dict) else {}
    wk_sig = (
        wk.get("held"),
        wk.get("dep"),
        wk.get("head"),
        wk.get("stuck"),
        bool(wk.get("sleeping")),
    )
    return (
        cur,
        done_keys,
        failed_keys,
        qv.get("state_id"),
        qv.get("initial_ids"),
        qv.get("retry_seq"),
        qv.get("failures"),
        jobs,
        qv.get("paused"),
        bool(qv.get("lock_alive")),
        bool(qv.get("sleeping")),
        bool(qv.get("jobs_err")),
        wk_sig,
    )


def _project_probe_sig(probe: dict | None, spec: dict) -> tuple:
    """提取单个项目在探针结果中关心的队列与检查非指标状态签名。"""
    if not isinstance(probe, dict) or not isinstance(spec, dict):
        return ((), ())
    p_qs = cast(dict, probe.get("queues")) if isinstance(probe.get("queues"), dict) else {}
    p_cs = _probe_checks_map(probe)
    q_sigs: list[tuple] = []
    for q in spec.get("queues") or []:
        if not isinstance(q, dict):
            continue
        qid = str(q.get("id") or "")
        if _is_wildcard_queue(q):
            sub_map = _find_probe_wildcard_queues(p_qs, q)
            q_sigs.append((qid, "glob", tuple(sorted((sk, _probe_queue_state_sig(sv)) for sk, sv in sub_map.items()))))
        else:
            q_sigs.append((qid, "one", _probe_queue_state_sig(_find_probe_queue(p_qs, q))))
    c_sigs: list[tuple] = []
    for c in spec.get("checks") or []:
        if not isinstance(c, dict) or not c.get("id"):
            continue
        found_c = _find_probe_check(p_cs, c)
        c_sigs.append((str(c["id"]), found_c.get("state") if isinstance(found_c, dict) else None))
    return (tuple(q_sigs), tuple(c_sigs))


def _gpu_count(status: dict | None) -> int:
    info = (status or {}).get("info")
    cards = info.get("gpus") if isinstance(info, dict) else None
    return len(cards) if isinstance(cards, list) else 0


def sync_wakes(
    prev: dict | None,
    status: dict | None,
    probe: dict | None,
    events: list[dict],
    usage: list[dict],
    probe_specs: dict[str, dict],
    was_offline: bool,
    *,
    stopped: str | None = None,
) -> tuple[bool, set[str]]:
    """计算 POST /api/agent/sync 应唤醒的采集线程集合（唯一实现，#542）。
    返回 (wake_overview, wake_projects)：
    - 例行 15s 心跳仅 GPU/显存/温度/loadavg/cgroup/时间戳/日志行等高频指标变化时返回 (False, set())；
    - 仅在离线恢复、首次收到探针、卡数变化、events/usage 新增、worker status 运行/队列/停用态变化、
      或某项目关心的 probe 队列/检查非指标状态跃迁时精确唤醒 overview 与对应项目。"""
    proj_ids = set(probe_specs.keys())
    prev_dict = prev if isinstance(prev, dict) else None
    prev_st = prev_dict.get("status") if prev_dict is not None else None
    prev_probe = prev_dict.get("probe") if (prev_dict is not None and isinstance(prev_dict.get("probe"), dict)) else None

    wake_overview = was_offline or bool(events) or bool(usage)
    if not wake_overview and prev_dict is not None:
        if (prev_st is None) != (status is None) or prev_dict.get("stopped") != stopped:
            wake_overview = True

    run_diff = _status_running_sig(prev_st) ^ _status_running_sig(status)
    q_diff = _status_queues_sig(prev_st) ^ _status_queues_sig(status)
    if run_diff or q_diff or _gpu_count(prev_st) != _gpu_count(status):
        wake_overview = True

    if not proj_ids:
        return wake_overview, set()

    if was_offline or (prev_probe is None and probe is not None):
        return wake_overview, set(proj_ids)

    wake_projects: set[str] = set()
    for row in events:
        p = row.get("project") or row.get("p")
        if isinstance(p, str) and p in proj_ids:
            wake_projects.add(p)
    for row in usage:
        p = row.get("project") or row.get("p")
        if isinstance(p, str) and p in proj_ids:
            wake_projects.add(p)
    for item in run_diff:
        p = item[0]
        if isinstance(p, str) and p in proj_ids:
            wake_projects.add(p)
    for item in q_diff:
        p = item[0]
        if isinstance(p, str) and p in proj_ids:
            wake_projects.add(p)

    if prev_probe is not None and probe is not None:
        for pid in proj_ids - wake_projects:
            spec = probe_specs.get(pid) or {}
            if _project_probe_sig(prev_probe, spec) != _project_probe_sig(probe, spec):
                wake_projects.add(pid)

    return wake_overview, wake_projects


def _merged_probe_spec(hid: str, h: dict, allowed: set[str] | None = None) -> dict:
    """合并该主机上所有活跃项目登记的 probe_spec，供 Agent 本地一次运行 probe 满足全部项目（自动过滤已归档/已删项目）。"""
    from . import projects as PJ
    gone = PJ.archived()
    ch = _chan(hid)
    with ch.cond:
        for pid in [k for k in ch.probe_specs if k in gone]:
            ch.probe_specs.pop(pid, None)
        registered = dict(ch.probe_specs)
    if registered and CP.host_caps(h).source == "ephemeral":
        if allowed is None:
            allowed = U.host_allowed_projects(h) or set()
        specs = [sp for pid, sp in registered.items() if pid in allowed]
    else:
        specs = list(registered.values())
    mounts: list[str] = []
    checks_by_id: dict[str, dict] = {}
    queues_by_key: dict[tuple, dict] = {}
    explicit_jobs: set[str] = set()
    for sp in specs:
        for m in sp.get("mounts") or []:
            if m not in mounts:
                mounts.append(m)
        for c in sp.get("checks") or []:
            if isinstance(c, dict) and c.get("id"):
                mcid = _merged_check_id(c)
                if mcid not in checks_by_id:
                    checks_by_id[mcid] = dict(c, id=mcid)
        for q in sp.get("queues") or []:
            if not isinstance(q, dict):
                continue
            qk = (q.get("type"), q.get("root"), q.get("jobs"), bool(q.get("discover")))
            # 同一条清单在多个规格中出现时保留完整配置（若某一方未开 sleep_skip 则不短路）
            # 普通队列与通配符发现队列均分配跨项目唯一的路径探针 ID，避免同名 id（如 train / auto）互覆盖
            q_copy = dict(q)
            q_copy["id"] = _merged_queue_id(q_copy)
            prev = queues_by_key.get(qk)
            if prev is None:
                queues_by_key[qk] = q_copy
            elif prev.get("sleep_skip") and not q_copy.get("sleep_skip"):
                queues_by_key[qk] = q_copy
            if prev is not None and prev.get("done_sig") != q_copy.get("done_sig"):
                queues_by_key[qk].pop("done_sig", None)
                queues_by_key[qk].pop("done_act", None)
        for ej in sp.get("explicit_jobs") or []:
            explicit_jobs.add(str(ej))
    wh = h["worker_home"].rstrip("/")
    return {
        "mounts": mounts,
        "checks": list(checks_by_id.values()),
        "queues": list(queues_by_key.values()),
        "explicit_jobs": sorted(explicit_jobs),
        "worker_status": f"{wh}/hosts/{hid}/status.json",
        "worker_stale": STALE_S,
        "host": hid,
    }


def _host_cfg_payload(h: dict) -> dict:
    """同步响应里发给 Agent 的主机配置摘要（仅本机所需路径与资源策略，绝不含其他主机或用户私密信息）。"""
    caps = CP.host_caps(h)
    wenv = CP.host_env(h, caps=caps)
    restrict_projects = "LABMON_RESTRICT_PROJECTS" in wenv
    return {
        "id": str(h["id"]),
        "data_root": h.get("data_root") or STANDALONE_DATA_ROOT,
        "worker_home": h["worker_home"],
        "local_dir": h.get("local_dir"),
        "python": h.get("python") or "python3",
        "standalone": caps.home[0] != "shared",
        "auto_worker": h.get("worker") == "auto",
        "allow_outside_root": bool(h.get("allow_outside_root")),
        "user_root_prefix": h.get("user_root_prefix"),
        "allow_shared_gpu": bool(h.get("allow_shared_gpu")),
        "cpu_quota": h.get("cpu_quota"),
        "mem_quota_gb": h.get("mem_quota_gb"),
        "vram_quota_gb": h.get("vram_quota_gb"),
        "mps_vram_gb": h.get("mps_vram_gb"),
        "disk_warn_gb": h.get("disk_warn_gb"),
        "disk_stop_gb": h.get("disk_stop_gb"), "tmp_stop_gb": h.get("tmp_stop_gb"),
        "disk_quota_gb": h.get("disk_quota_gb"),
        "ka_bin": h.get("ka_bin"),
        "member_restrict": restrict_projects,
        "restrict_projects": restrict_projects,
        "worker_env": wenv,
    }


# ---------------- 协议端点核心逻辑：sync / poll / ack ----------------
def _clean_rows(raw: object, limit: int) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out = [r for r in raw[-limit:] if isinstance(r, dict)]
    return out


def _clean_lines(raw: object, limit: int) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(x)[:1000] for x in raw[-limit:] if isinstance(x, str) and x.strip()]


def _validate_ephemeral_payload(
    hid: str,
    bound_pid: str,
    *,
    status: dict | None,
    events: list[dict],
    usage: list[dict],
    regs: list[dict],
    slot_projects: Mapping[str, str] | None = None,
) -> None:
    """校验临时 Agent 上报的项目归属，仅受管多槽实例可使用服务端已核准的其他槽位项目。
    防止仅持有 proj-a 临时令牌的普通用户通过伪造 usage/events/regs/status 污染其他项目的统计、状态或跨主机依赖。"""
    if not bound_pid:
        raise U.Denied(403, f"临时主机 {hid} 未绑定有效项目，拒绝同步")
    projects = {bound_pid} if slot_projects is None else set(slot_projects.values())
    override_targets = projects | {""}
    for row in usage:
        expected = bound_pid if slot_projects is None else slot_projects.get(str(row.get("attempt_id") or ""))
        if not expected:
            raise U.Denied(403, "用量记录缺少有效的槽位身份")
        p_main = row.get("project")
        p_short = row.get("p")
        if p_main is None and p_short is None:
            raise U.Denied(403, f"临时主机 {hid} 的用量记录缺少所属项目 {bound_pid}")
        if p_main is not None and str(p_main).strip() != expected:
            raise U.Denied(403, f"临时主机 {hid} 仅限上报所属项目 {bound_pid} 的用量记录")
        if p_short is not None and str(p_short).strip() != expected:
            raise U.Denied(403, f"临时主机 {hid} 仅限上报所属项目 {bound_pid} 的用量记录")
        # 首项目临时记录、邻槽结转与用量入库必须在第一次分流前取得同一归属。
        row["project"] = expected
    for row in events:
        aid = row.get("attempt_id")
        if slot_projects is not None and aid:
            expected = slot_projects.get(str(aid))
            if not expected or any(row.get(k) and row[k] != expected for k in ("project", "p")):
                raise U.Denied(403, "事件记录与槽位身份不匹配")
        for pk in ("project", "p"):
            p_val = row.get(pk)
            if p_val is not None and str(p_val).strip() not in projects and str(p_val).strip():
                raise U.Denied(403, f"临时主机 {hid} 仅限上报所属项目 {bound_pid} 的事件记录")
        if row.get("kind") == "override" and row.get("okind") in ("pause", "focus"):
            t_val = row.get("target")
            if t_val is not None and str(t_val).strip() not in override_targets:
                raise U.Denied(403, f"临时主机 {hid} 的调度覆盖事件仅限作用于所属项目 {bound_pid}")
    for row in regs:
        p_val = row.get("project")
        if p_val is None or str(p_val).strip() not in projects:
            raise U.Denied(403, f"临时主机 {hid} 仅限上报所属项目 {bound_pid} 的队列登记")
    if isinstance(status, dict):
        for key in ("running", "waiting", "external", "queues", "todo", "voided", "missing_needs", "cpu_over"):
            items = status.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                p_val = item.get("project")
                if key == "running" and slot_projects is not None and (not p_val or slot_projects.get(str(item.get("attempt_id") or "")) != p_val):
                    raise U.Denied(403, "运行记录与槽位项目不匹配")
                if p_val is not None and str(p_val).strip() not in projects and str(p_val).strip():
                    raise U.Denied(403, f"临时主机 {hid} 的状态仅限包含所属项目 {bound_pid} 的条目")
        if isinstance(status.get("overrides"), list):
            for ov in status["overrides"]:
                if not isinstance(ov, dict):
                    continue
                if ov.get("kind") in ("pause", "focus"):
                    t_val = ov.get("target")
                    if t_val is not None and str(t_val).strip() not in override_targets:
                        raise U.Denied(403, f"临时主机 {hid} 的调度覆盖状态仅限作用于所属项目 {bound_pid}")
        plan = status.get("plan")
        if isinstance(plan, dict) and isinstance(plan.get("lanes"), list):
            for ln in plan["lanes"]:
                if not isinstance(ln, dict):
                    continue
                p_val = ln.get("project")
                if p_val is not None and str(p_val).strip() not in projects and str(p_val).strip():
                    raise U.Denied(403, f"临时主机 {hid} 的推演计划仅限包含所属项目 {bound_pid} 的条目")
        storage = status.get("storage")
        if isinstance(storage, dict) and isinstance(storage.get("projects"), dict):
            for p_val in storage["projects"].values():
                if p_val is not None and str(p_val).strip() not in projects and str(p_val).strip():
                    raise U.Denied(403, f"临时主机 {hid} 的存储映射仅限包含所属项目 {bound_pid}")


class _AgentSync:
    """单次同步的上报内容与校验结果。通道锁由 sync 统一持有。"""

    def __init__(self, hid: str, body: dict, instance_id: str | None, t: float) -> None:
        self.hid = hid
        self.instance_id = instance_id
        self.t = t
        self.status_unchanged_req = body.get("status_unchanged") is True
        self.probe_unchanged_req = body.get("probe_unchanged") is True
        self.probe_delta_req = body.get("probe_delta") is True
        if self.probe_unchanged_req and self.probe_delta_req:
            raise U.Denied(400, "probe_unchanged 与 probe_delta 不能同时为真")
        if not self.status_unchanged_req:
            self.raw_status = body.get("status")
            if self.raw_status is not None and not isinstance(self.raw_status, dict):
                raise U.Denied(400, "status 须为对象或 null")
        else:
            self.raw_status = None

        self.client_status_sha = body.get("status_sha") if isinstance(body.get("status_sha"), str) and body.get("status_sha") else None
        self.client_probe_sha = body.get("probe_sha") if isinstance(body.get("probe_sha"), str) and body.get("probe_sha") else None
        self.status_error = str(body.get("status_error"))[:300] if body.get("status_error") else None
        clock_raw = body.get("clock")
        try:
            self.clock = int(clock_raw) if clock_raw is not None and not isinstance(clock_raw, bool) else round(t)
        except (TypeError, ValueError):
            self.clock = round(t)
        self.stopped = str(body.get("stopped")).strip()[:200] if body.get("stopped") else None
        self.worker_alive = body["worker_alive"] if isinstance(body.get("worker_alive"), bool) else None   # 状态过期时 Agent 核实的 worker 进程在不在（#599）
        self.log_lines = _clean_lines(body.get("log_lines"), LOG_MAX_LINES)
        self.events = _clean_rows(body.get("events"), EVENTS_MAX_ROWS)
        self.usage = _clean_rows(body.get("usage"), USAGE_MAX_ROWS)
        self.regs = _clean_rows(body.get("regs"), 500)
        meta = cast(dict, body.get("meta")) if isinstance(body.get("meta"), dict) else {}
        self.clean_meta = {
            k: meta.get(k)
            for k in ("os", "release", "arch", "is_wsl", "py", "gpus", "data_root", "free_gb", "writable", "worker_sha", "worker_tree", "agent_ver")
            if k in meta
        }
        self.clean_meta.update(_update_meta(meta))

    def _merge_status(self, ch: _HostChan, prev_disk: dict | None, trusted: bool) -> None:
        # 1. status：整份内容哈希（含 t，防 STALE_S 误判）与上次落盘一致才复用；缺基线或失配保留旧落盘并要求下一轮全量
        prev_st = prev_disk.get("status") if (prev_disk is not None and isinstance(prev_disk.get("status"), dict)) else None
        self.status_reused = False
        read_failed = self.raw_status is None and self.status_error and not self.stopped and self.worker_alive is not False
        if self.status_unchanged_req or read_failed:
            base_st_sha = None
            if prev_st is not None:
                cached = cast(dict, prev_disk).get("status_sha") if trusted else None
                base_st_sha = cached if isinstance(cached, str) and cached else sync_content_hash(prev_st)
            self.status, self.status_sha = prev_st, base_st_sha
            if read_failed:
                # 未读出文件时立即补发仍会失败，清掉确认，让下次正常心跳带全量。
                self.need_full_status = False
                ch.status_verified = False
            elif base_st_sha is not None and self.client_status_sha == base_st_sha:
                self.status_reused = True
                self.need_full_status = not ch.status_verified   # 服务端重启后首次：当轮复用落盘防闪烁，下一轮全量校准
            else:
                self.need_full_status = True
                ch.status_verified = False
        else:
            self.status = self.raw_status
            self.status_sha = sync_content_hash(self.status) if isinstance(self.status, dict) else None
            self.need_full_status = False
            ch.status_verified = True

    def _merge_probe(self, ch: _HostChan, body: dict, prev_disk: dict | None, prev: dict | None, trusted: bool) -> None:
        # 2. probe：Level 1 整份跳过 / Level 2 清单级增量合并 / 全量覆盖（兼容旧 Agent）；
        #    哈希经 probe_hashes 每条清单只序列化一次，复用落盘里已核对过的 probe_sha / probe_queue_shas，不重复整份重算（#572 审查）
        self.prev_pr = prev_disk.get("probe") if (prev_disk is not None and isinstance(prev_disk.get("probe"), dict)) else None
        if self.prev_pr is None:
            self.prev_pr_sha, self.prev_q_shas = None, {}
        elif trusted and isinstance(cast(dict, prev_disk).get("probe_sha"), str) and cast(dict, prev_disk).get("probe_sha") and isinstance(cast(dict, prev_disk).get("probe_queue_shas"), dict):
            self.prev_pr_sha, self.prev_q_shas = cast(dict, prev_disk)["probe_sha"], cast(dict, prev_disk)["probe_queue_shas"]
        else:
            self.prev_pr_sha, self.prev_q_shas = probe_hashes(self.prev_pr)
        self.probe_reused = self.probe_merged = False
        if self.probe_unchanged_req or self.probe_delta_req:
            self.probe, self.probe_sha, self.probe_queue_shas = self.prev_pr, self.prev_pr_sha, self.prev_q_shas
            ok = False
            if self.probe_unchanged_req:
                if self.prev_pr_sha is not None and self.client_probe_sha == self.prev_pr_sha:
                    pt = body.get("probe_t")
                    if isinstance(pt, (int, float)) and not isinstance(pt, bool):
                        self.probe = dict(cast(dict, self.prev_pr), t=pt)
                    elif isinstance(prev, dict) and isinstance(prev.get("probe"), dict) and prev["probe"].get("t") is not None:
                        self.probe = dict(cast(dict, self.prev_pr), t=prev["probe"]["t"])
                    self.probe_reused = ok = True
            elif self.client_probe_sha is not None:
                raw_unchanged_qs = body.get("probe_unchanged_queues")
                merged, m_sha, m_q_shas, merge_err = merge_probe_delta(
                    self.prev_pr, body.get("probe"), raw_unchanged_qs if isinstance(raw_unchanged_qs, dict) else {},
                    expected_probe_sha=self.client_probe_sha, prev_queue_shas=self.prev_q_shas,
                )
                if merge_err is None:
                    self.probe, self.probe_sha, self.probe_queue_shas = merged, m_sha, m_q_shas
                    self.probe_merged = ok = True
            if ok:
                self.need_full_probe = not ch.probe_verified   # 服务端重启后首次：本轮已核对可采纳，下一轮全量校准
            else:
                # 缺基线、清单缺失或哈希失配：拒收残缺增量，保留旧落盘并要求下一轮全量补发
                self.need_full_probe = True
                ch.probe_verified = False
        else:
            self.probe = body.get("probe") if isinstance(body.get("probe"), dict) else None
            self.probe_sha, self.probe_queue_shas = probe_hashes(self.probe)
            self.need_full_probe = False
            ch.probe_verified = True

    def _save_history(self, h: dict, body: dict, prev: dict | None) -> tuple[dict, bool, dict | None, list[dict]]:
        hid, instance_id, t = self.hid, self.instance_id, self.t
        # 返回 200 确认客户端游标前，立即复用 overview 唯一历史落盘逻辑持久化全部增量 events / usage，
        # 避免连续补传速度超过 overview 采集速度时因内存/状态文件截断而丢历史（#402）
        slot_projects: dict[str, str] | None = None
        is_eph = CP.host_caps(h).source == "ephemeral"
        ephemeral_meta = body.get("ephemeral_meta") if (is_eph and isinstance(body.get("ephemeral_meta"), dict)) else None
        eph_res: dict | None = None
        bound_pid = str(h.get("project") or "").strip() if is_eph else ""
        if is_eph:
            # P1-D：跨项目复用 ACK 丢失时，若池心跳携带的新租约已由服务端预约并经四元组核对，先条件切换绑定项目再校验 payload
            pl_meta = ephemeral_meta.get("pool_lease") if isinstance(ephemeral_meta, dict) else None
            pl_proj = str(pl_meta.get("project") or "").strip() if isinstance(pl_meta, dict) else ""
            from . import ephemeral as EP
            if h.get("colab_pool"):
                from .colab_pool.leases import verified_slot_projects
                normalized = EP._norm_pool_lease_meta(pl_meta)
                slot_projects = verified_slot_projects(h["colab_pool"], hid, instance_id, normalized)
            if slot_projects is None and h.get("colab_pool") and pl_proj and pl_proj != bound_pid:
                from . import colabpool as CLP
                # P1-D：按事件/用量实际归属项目区分旧项目尾记录与新项目自身记录，避免新项目事件被误判为旧项目尾记录而 403 卡死游标
                has_prev_tail = any(
                    isinstance(it, dict) and (str(it.get("project") or "").strip() or bound_pid) != pl_proj
                    for it in (*(self.events or ()), *(self.usage or ()))
                )
                if CLP.reconcile_pool_project_handover(
                    str(h["colab_pool"]), hid, instance_id, pl_meta,
                    has_prev_project_tail=has_prev_tail,
                ):
                    h = EP.active_agent_host(hid, t=t) or h
                    bound_pid = str(h.get("project") or pl_proj).strip()
            _validate_ephemeral_payload(
                hid, bound_pid, status=self.status, events=self.events, usage=self.usage, regs=self.regs,
                slot_projects=slot_projects,
            )
            # 再在 ephemeral 锁内按 instance_id 原子核对并更新临时实例状态：
            # 若同名主机已被新实例接替，直接 401 拒绝，绝不写入旧实例的 events/usage/state 或吊销新令牌（#739）
            eph_res = EP.sync_agent_state(
                hid,
                status=self.status,
                meta=ephemeral_meta,
                usage=self.usage,
                client_clock=self.clock,
                instance_id=instance_id,
                defer_drop=bool(self.usage),
                defer_pool_sync=True,
                t=t,
            )
            if not eph_res or eph_res.get("stale_instance"):
                raise U.Denied(401, f"临时主机 {hid} 已被新实例接替，忽略过期同步")
            pool_rec = eph_res.get("_pool_sync_rec")
            if pool_rec and slot_projects:
                EP.merge_slot_jobs(pool_rec, slot_projects, self.status, self.usage, ephemeral_meta or {}, t)
            if not eph_res.get("closing"):
                h = EP.active_agent_host(hid, t=t) or h
        saved_usage = self.usage
        if self.events or self.usage:
            from . import overview as OV
            sd = OV.state_dir()
            if self.events:
                OV._keep_log(sd, hid, self.events, t)
            if self.usage:
                st_idx = self.status if isinstance(self.status, dict) else (prev.get("status") if isinstance(prev, dict) else None)
                gpu_idx = {
                    g["uuid"]: g["i"]
                    for g in ((st_idx or {}).get("info") or {}).get("gpus") or []
                    if isinstance(g, dict) and g.get("uuid") is not None and g.get("i") is not None
                }
                if is_eph:
                    # 临时 Agent 主机补全规格与 CU 速率元数据，使 /api/ephemeral/usage 与 spec_cu_rates 透明兼容（#739）
                    accel_v = (ephemeral_meta or {}).get("accel") or h.get("accel")
                    if not accel_v:
                        gs_i = ((st_idx or {}).get("info") or {}).get("gpus") or []
                        if gs_i and isinstance(gs_i[0], dict):
                            accel_v = gs_i[0].get("name")
                    cu_v = (ephemeral_meta or {}).get("cu_rate") if (ephemeral_meta and ephemeral_meta.get("cu_rate") is not None) else h.get("cu_rate")
                    mem_info = ((st_idx or {}).get("info") or {}).get("mem")
                    mem_gb = mem_info.get("limit") if isinstance(mem_info, dict) else None
                    enriched_usage = []
                    for row in self.usage:
                        r2 = dict(row)
                        r2["eph"] = 1
                        r2["colab_instance"] = h.get("colab_instance", False)
                        if accel_v and not r2.get("accel"):
                            r2["accel"] = accel_v
                        if cu_v is not None and r2.get("cu_rate") is None:
                            r2["cu_rate"] = cu_v
                        if isinstance(mem_gb, (int, float)) and mem_gb > 0 and r2.get("mem_gb") is None:
                            r2["mem_gb"] = round(float(mem_gb), 2)
                        enriched_usage.append(r2)
                    saved_usage = enriched_usage
                    drop_keys = (eph_res or {}).get("drop_usage_keys") or None
                    OV._keep_usage(sd, hid, enriched_usage, t, gpu_idx, replace_keys=drop_keys)
                    if drop_keys:
                        from . import ephemeral as EP
                        EP.clear_pending_drop_keys(hid, instance_id, drop_keys)
                else:
                    OV._keep_usage(sd, hid, self.usage, t, gpu_idx)
        return h, is_eph, eph_res, saved_usage

    def _persist(self, ch: _HostChan, sf: Path, prev_disk: dict | None, disk_sig: tuple[int, int, int] | None,
                 was_offline: bool, saved_usage: list[dict], is_eph: bool, eph_res: dict | None) -> None:
        hid, instance_id, t = self.hid, self.instance_id, self.t
        # 状态文件仅保留最近窗口供 overview._host_entry 展示 e["done"][-60:]，完整历史已安全落盘
        prev_events = cast(list[dict], prev_disk.get("events")) if isinstance(prev_disk, dict) and isinstance(prev_disk.get("events"), list) else []
        prev_usage = cast(list[dict], prev_disk.get("usage")) if isinstance(prev_disk, dict) and isinstance(prev_disk.get("usage"), list) else []
        recent_events = (prev_events + self.events)[-60:] if self.events else prev_events[-60:]
        recent_usage = (prev_usage + saved_usage)[-60:] if saved_usage else prev_usage[-60:]
        if not self.log_lines and isinstance(prev_disk, dict) and isinstance(prev_disk.get("log"), list):
            self.log_lines = prev_disk["log"][-LOG_MAX_LINES:]

        is_eph_closing = bool(is_eph and eph_res and eph_res.get("closing"))
        # 纯心跳零变化时在 HEARTBEAT_PERSIST_S 窗口内跳过重盘重写，仅更新受 file_sig 守卫的内存心跳叠加层；
        # 临时 Agent 终态 closing=True 时 events/usage 已直落 SQLite，不再重写 state 文件避免清理后复活（#739）
        disk_last = float(prev_disk.get("last_sync") or 0) if prev_disk is not None else 0.0
        skip_persist = (
            prev_disk is not None
            and disk_sig is not None
            and not was_offline
            and not self.need_full_status
            and not self.need_full_probe
            and (self.status_reused or (self.status is None and prev_disk.get("status") is None))
            and (self.probe_reused or (self.probe is None and prev_disk.get("probe") is None))
            and not self.events
            and not self.usage
            and self.status_error == prev_disk.get("status_error")
            and self.stopped == prev_disk.get("stopped")
            and self.worker_alive == prev_disk.get("worker_alive")
            and self.log_lines == (prev_disk.get("log") or [])
            and self.regs == (prev_disk.get("regs") or [])
            and self.clean_meta == (prev_disk.get("meta") or {})
            and prev_disk.get("status_sha") == self.status_sha
            and prev_disk.get("probe_sha") == self.probe_sha
            and 0.0 <= (t - disk_last) < HEARTBEAT_PERSIST_S
        )
        if is_eph_closing:
            pass
        elif skip_persist:
            with ch.cond:
                _check_channel(ch, hid, instance_id)
                ch.hb_sig = disk_sig
                ch.hb_last_sync = round(t, 3)
                ch.hb_clock = self.clock
                ch.hb_probe_t = self.probe.get("t") if isinstance(self.probe, dict) else None
        else:
            rec = {
                "host_id": hid,
                "last_sync": round(t, 3),
                "clock": self.clock,
                "status": self.status,
                "status_sha": self.status_sha,
                "status_error": self.status_error,
                "stopped": self.stopped,
                "worker_alive": self.worker_alive,
                "log": self.log_lines,
                "events": recent_events,
                "usage": recent_usage,
                "regs": self.regs,
                "probe": self.probe,
                "probe_sha": self.probe_sha,
                "probe_queue_shas": self.probe_queue_shas,
                "meta": self.clean_meta,
            }
            raw = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))   # 同 save_json 的写法，序列化一次兼作总量核对
            if self.probe_merged and len(raw.encode("utf-8")) > SYNC_MAX_BYTES:
                # 合并后的记录也守单次 sync 上限：未变清单不随请求体计入 16 MiB，防止逐轮只增不删把落盘撑大（#572 审查）；
                # 拒收这次合并、保留旧 probe，要求全量（全量请求自身受请求体上限约束）
                self.probe, self.probe_sha, self.probe_queue_shas = self.prev_pr, self.prev_pr_sha, self.prev_q_shas
                self.need_full_probe = True
                ch.probe_verified = False
                rec.update(probe=self.probe, probe_sha=self.probe_sha, probe_queue_shas=self.probe_queue_shas)
                raw = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
            with _STATE_IO_LOCK:
                _check_channel(ch, hid, instance_id)
                _agent_dir().mkdir(parents=True, exist_ok=True)
                write_atomic(sf, raw)
                ch.saved_sig = file_sig(sf)
            with ch.cond:
                ch.hb_sig = None


_SOURCE_LOCK = threading.Lock()
_SOURCE_CACHE: tuple[str, bytes] | None = None


def _published_source(commit: str) -> bytes:
    from . import deploy, probe_source, workerctl
    from .labmon_agent import AGENT_SOURCE_MAX_BYTES

    global _SOURCE_CACHE
    with _SOURCE_LOCK:
        if _SOURCE_CACHE and _SOURCE_CACHE[0] == commit:
            return _SOURCE_CACHE[1]
        if not deploy._ancestor(commit, workerctl.DEPLOY_REF):
            raise ValueError("部署提交不在发布分支")
        data = probe_source.standalone(
            "labmon_agent.py", lambda name: workerctl.committed(name, commit=commit),
        ).encode("utf-8")
        if not 0 < len(data) <= AGENT_SOURCE_MAX_BYTES:
            raise ValueError("发布源码长度异常")
        _SOURCE_CACHE = commit, data
        return data


def agent_source() -> tuple[bytes, str]:
    """初装与更新共用正在运行的提交，绝不回退到工作树。"""
    from . import deploy
    from .labmon_agent import AGENT_SOURCE_MAX_BYTES
    from .config import ConfigError

    commit = deploy.RUNNING.get("commit")
    try:
        if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
            raise ValueError
        data = _published_source(commit)
        if not 0 < len(data) <= AGENT_SOURCE_MAX_BYTES or deploy.RUNNING.get("commit") != commit:
            raise ValueError
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ConfigError("Agent 发布源码尚未就绪") from exc
    return data, hashlib.sha256(data).hexdigest()


def source_primary() -> bool:
    try:
        return LS.primary() and LS.recent_primary(util.now())
    except (KeyError, TypeError, ValueError, AttributeError, OSError):
        return False


def leased_agent_source() -> tuple[bytes, str] | None:
    """首次组装可能等 Git，读完复核本轮租约。"""
    if not source_primary():
        return None
    source = agent_source()
    return source if source_primary() else None


def _update_meta(meta: dict) -> dict:
    from .labmon_agent import AGENT_UPDATE_PROTOCOL
    sha = meta.get("agent_sha")
    protocol = meta.get("agent_update_protocol")
    enabled = meta.get("agent_update_enabled")
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha):
        return {}
    if type(protocol) is not int or protocol != AGENT_UPDATE_PROTOCOL or not isinstance(enabled, bool):
        return {}
    return dict(agent_sha=sha, agent_update_protocol=protocol, agent_update_enabled=enabled)


def _agent_offer(h: dict, meta: dict) -> dict:
    from .config import ConfigError

    if not meta.get("agent_update_enabled") or not CP.supports(CP.host_caps(h), "agent_auto_update")[0]:
        return {}
    try:
        source = leased_agent_source()
    except ConfigError:
        return {}
    if source is None:
        return {}
    data, sha = source
    return dict(agent_sha=sha, agent_size=len(data), agent_update_protocol=meta["agent_update_protocol"])


def sync(
    hid: str,
    body: dict,
    *,
    t: float | None = None,
    instance_id: str | None = None,
    token_hash: str | None = None,
) -> tuple[dict, bool, set[str]]:
    """处理 POST /api/agent/sync：支持两级内容哈希跳过与清单级增量合并（#572），保存 Agent 上报状态并返回待下发配置、put 文件、探针规格与指令。
    返回 (响应 JSON, 是否应唤醒 overview 采集, 应唤醒的项目 id 集合)。"""
    LS.need("Agent 状态同步")
    t = util.now() if t is None else t
    h = _active_agent_host(hid, allow_offline_ephemeral=True, instance_id=instance_id)
    if h is None:
        raise U.Denied(401, f"主机 {hid} 未启用 Agent 通道或已归还")
    if not isinstance(body, dict):
        raise U.Denied(400, "sync 请求体须为 JSON 对象")

    report = _AgentSync(hid, body, instance_id, t)
    ch = _chan(hid)
    with ch.sync_lock:
        _check_install(_check_channel(ch, hid, instance_id, token_hash), body)
        sf = _state_file(hid)
        prev_disk = load_json(sf, None)
        if not isinstance(prev_disk, dict):
            prev_disk = None
        prev = _apply_hb_overlay(hid, sf, prev_disk, copy_top=True) if prev_disk is not None else None
        was_offline = not isinstance(prev, dict) or (t - float(prev.get("last_sync") or 0)) > AGENT_STALE_S
        disk_sig = file_sig(sf) if prev_disk is not None else None
        trusted = disk_sig is not None and disk_sig == ch.saved_sig   # 落盘是本进程写的：摘要字段可直接用

        report._merge_status(ch, prev_disk, trusted)
        report._merge_probe(ch, body, prev_disk, prev, trusted)
        h, is_eph, eph_res, saved_usage = report._save_history(h, body, prev)
        report._persist(ch, sf, prev_disk, disk_sig, was_offline, saved_usage, is_eph, eph_res)

        # 同步更新令牌元数据中的 os / arch / agent_ver（仅变化时写盘；按 token_hash 精准更新避免误改新实例令牌）
        _update_token_meta(hid, report.clean_meta, token_hash=token_hash)

        with ch.cond:
            if eph_res and eph_res.get("closing"):
                cmds = []
            else:
                cmds = list(ch.pending)
                ch.pending.clear()
            probe_specs = dict(ch.probe_specs)

        wake_overview, wake_projects = sync_wakes(
            prev, report.status, report.probe, report.events, report.usage, probe_specs, was_offline, stopped=report.stopped,
        )

    eph_action: str | None = None
    completed_slot_acks = None
    if is_eph and eph_res:
        from . import ephemeral as EP
        # P1-F：退出 ch.sync_lock 后再推进 Colab 池业务收敛与实例停机确认，杜绝同步锁内阻塞等待远端回执
        ps_rec = eph_res.pop("_pool_sync_rec", None)
        sc_rec = eph_res.pop("_stop_confirm", None)
        if ps_rec is not None:
            from . import colabpool as CLP
            result = CLP.on_ephemeral_agent_synced(ps_rec, t=t)
            completed_slot_acks = result.get("completed_slot_acks")
            if result.get("skipped") == "standby":
                raise U.Denied(409, "切主期间未确认池任务结转，请重传")
        if sc_rec is not None:
            from . import colabpool as CLP
            CLP.confirm_instance_stopped(sc_rec[0], sc_rec[1], t=sc_rec[2])
        if eph_res.get("wake"):
            wake_overview = True
            if eph_res.get("project"):
                wake_projects.add(str(eph_res["project"]))
        if eph_res.get("want_stop") and not eph_res.get("closing"):
            eph_action = "stop"
        if eph_res.get("closing") and not eph_res.get("releasing"):
            EP.finalize_closed_agent(hid, instance_id=instance_id, token_hash=token_hash)

    # cleaned 可能在上面的回调中切换首槽或撤销最后一项授权。探针与文件共用提交后的绑定。
    closing = bool(eph_res and eph_res.get("closing"))
    allowed = set() if closing else None
    if is_eph and h.get("colab_pool") and not closing:
        from . import ephemeral as EP
        from .colab_pool.leases import slot_projects
        h = EP.active_agent_host(hid, t=t) or h
        if ch.closed or (instance_id and h.get("instance_id") != instance_id):
            raise U.Denied(401, "临时实例已更换，拒绝下发策略")
        allowed = slot_projects(h["colab_pool"], hid, h.get("instance_id"))
    merged_spec = _merged_probe_spec(hid, h, allowed)
    put_files, put_sig = ({}, "") if closing else _load_put(hid)
    if not closing and allowed is not None and (put_files.get("sched.json") or {}).get("allowed_projects") != sorted(allowed):
        from . import overview as OV
        put_files = OV.slot_policy(h, allowed, t, put_files.get("eta.json"))
        set_put(hid, put_files)
        put_sig = _put_signature(put_files)
        wake_overview = True
    send_put = put_files if put_files and put_sig != body.get("put_sig") else None
    resp = {
        "ok": True,
        "server_time": round(t, 3),
        "sync_interval": SYNC_INTERVAL_S,
        "host_cfg": _host_cfg_payload(h),
        "probe_spec": merged_spec,
        "put": send_put,
        "put_sig": put_sig,
        "commands": cmds,
        "status_sha": None if report.status_error else report.status_sha,
        "probe_sha": report.probe_sha,
        "probe_queue_shas": report.probe_queue_shas,
        "need_full_status": report.need_full_status,
        "need_full_probe": report.need_full_probe,
    }
    upgrade = _bundle_upgrade(hid, token_hash, supported=report.clean_meta.get("worker_tree") is True)
    if not upgrade or t >= upgrade.retry_at:
        resp["worker_bundle_sha"] = _bundle_sha()
    resp.update(_agent_offer(h, report.clean_meta))
    if is_eph and h.get("colab_pool") and not closing:
        from .colab_pool.leases import current_idle_policy
        resp.update(current_idle_policy(h["colab_pool"], hid, instance_id, t))
    if completed_slot_acks:
        resp["completed_slot_acks"] = completed_slot_acks
    if eph_action:
        resp["action"] = eph_action
    if not is_eph:
        _check_channel(ch, hid, instance_id, token_hash)
    return resp, wake_overview, wake_projects


def _update_token_meta(hid: str, meta: dict, *, token_hash: str | None = None) -> None:
    os_v = str(meta.get("os") or "")[:32] or None
    arch_v = str(meta.get("arch") or "")[:32] or None
    ver_v = str(meta.get("agent_ver") or "")[:40] or None
    if not (os_v or arch_v or ver_v):
        return
    if token_hash is not None:
        cur = _read_tokens()["tokens"].get(token_hash)
    else:
        cur = token_info(hid)
    if not isinstance(cur, dict) or (cur.get("os") == os_v and cur.get("arch") == arch_v and cur.get("agent_ver") == ver_v):
        return
    with _edit_tokens() as d:
        if token_hash is not None:
            v = d["tokens"].get(token_hash)
            targets = [v] if isinstance(v, dict) and v.get("host_id") == str(hid) else []
        else:
            targets = [v for v in d["tokens"].values() if isinstance(v, dict) and v.get("host_id") == str(hid)]
        for v in targets:
            if os_v:
                v["os"] = os_v
            if arch_v:
                v["arch"] = arch_v
            if ver_v:
                v["agent_ver"] = ver_v


def wake_pollers() -> None:
    """服务端停机/重启前唤醒所有在途 /api/agent/poll 与供给侧长轮询（#526/#1228）。"""
    with _HUB_LOCK:
        chans = list(_HUBS.values())
    for ch in chans:
        with ch.cond:
            ch.cond.notify_all()
    with _PROV_HUB_LOCK:
        pchans = list(_PROV_HUBS.values())
    for pch in pchans:
        with pch.cond:
            pch.cond.notify_all()


def poll(hid: str, timeout: float = POLL_MAX_S, *, since_put_sig: str = "",
         stop_ev: threading.Event | None = None, instance_id: str | None = None, token_hash: str | None = None) -> dict:
    """处理 GET /api/agent/poll：轻量长轮询等待控制指令或 put 文件更新。
    临时 Agent 携带 instance_id：通道被关闭或已被同名新实例接替时立即抛 401，防止旧实例偷走新实例的 pending 指令（#739）。"""
    LS.need("Agent 长轮询")
    wait_s = max(0.0, min(float(timeout), float(POLL_MAX_S)))
    ch = _chan(hid)
    deadline = time.monotonic() + wait_s
    with ch.cond:
        ch.pollers += 1
        try:
            while True:
                _check_channel(ch, hid, instance_id, token_hash)
                if stop_ev is not None and stop_ev.is_set():
                    return {"ok": True, "commands": [], "has_put": False, "put_sig": ch.put_sig,
                            "server_time": round(time.time(), 3), "shutting_down": True}
                if ch.stop_requested:
                    cmds = list(ch.pending)
                    ch.pending.clear()
                    return {"ok": True, "commands": cmds, "has_put": bool(ch.put_sig and ch.put_sig != since_put_sig),
                            "put_sig": ch.put_sig, "server_time": round(time.time(), 3), "action": "stop"}
                if ch.pending:
                    cmds = list(ch.pending)
                    ch.pending.clear()
                    return {"ok": True, "commands": cmds, "has_put": bool(ch.put_sig and ch.put_sig != since_put_sig),
                            "put_sig": ch.put_sig, "server_time": round(time.time(), 3)}
                if since_put_sig and ch.put_sig and ch.put_sig != since_put_sig:
                    return {"ok": True, "commands": [], "has_put": True, "put_sig": ch.put_sig,
                            "server_time": round(time.time(), 3)}
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return {"ok": True, "commands": [], "has_put": False, "put_sig": ch.put_sig,
                            "server_time": round(time.time(), 3)}
                ch.cond.wait(timeout=rem)
        finally:
            ch.pollers = max(0, ch.pollers - 1)


def ack(hid: str, body: dict, *, instance_id: str | None = None, token_hash: str | None = None) -> dict:
    """处理 POST /api/agent/ack：接收 Agent 指令执行结果并唤醒等待中的上层调用。"""
    LS.need("Agent 指令回执")
    if not isinstance(body, dict):
        raise U.Denied(400, "ack 请求体须为 JSON 对象")
    cid = str(body.get("cmd_id") or "").strip()
    if not cid:
        raise U.Denied(400, "缺少 cmd_id")
    res = {
        "ok": bool(body.get("ok")),
        "rc": int(cast(int, body.get("rc"))) if isinstance(body.get("rc"), int) and not isinstance(body.get("rc"), bool) else (0 if body.get("ok") else 1),
        "out": str(body.get("out") or ""),
        "data": body.get("data") if isinstance(body.get("data"), (dict, list)) else None,
        "error": str(body.get("error") or "") or None,
    }
    ch = _chan(hid)
    with ch.cond:
        _check_channel(ch, hid, instance_id, token_hash)
        pc = ch.inflight.pop(cid, None)
        if pc is not None:
            if pc.op == "queue_retry":
                # 保留原始类型与缺字段，交给传输层统一核验。
                res.update(ok=body.get("ok"), rc=body.get("rc"), error=body.get("error"))
            pc.result = res
            pc.done.set()
            return {"ok": True, "matched": True}
    return {"ok": True, "matched": False}


# ---------------- 服务端同步派发控制指令 ----------------
def is_online(hid: str, t: float | None = None) -> bool:
    """Agent 此刻是否在线（最近 AGENT_STALE_S 秒内有 sync，或正挂着活跃长轮询连接）。"""
    t = time.time() if t is None else t
    ch = _chan(hid)
    with ch.cond:
        if ch.pollers > 0:
            return True
    st = _load_state(hid)
    if not isinstance(st, dict) or not st.get("last_sync"):
        return False
    return (t - float(st["last_sync"])) <= AGENT_STALE_S


def reported_data_root(hid: str) -> str | None:
    """返回 Agent 最近一次同步上报的已展开工作根目录绝对路径；未上报返回 None。"""
    st = _load_state(hid)
    if not isinstance(st, dict):
        return None
    meta = st.get("meta")
    if not isinstance(meta, dict):
        return None
    dr = meta.get("data_root")
    return str(dr).strip() if isinstance(dr, str) and dr.strip() else None


def host_runtime_view(hid: str, t: float | None = None) -> dict:
    """脱敏的 Agent 运行态摘要（供 /api/hosts 与外部机抽屉展示）。"""
    t = time.time() if t is None else t
    st = _load_state(hid) or {}
    ti = token_info(hid)
    last_sync = st.get("last_sync")
    online = is_online(hid, t)
    meta = cast(dict, st.get("meta")) if isinstance(st.get("meta"), dict) else {}
    upgrade = _bundle_upgrade(hid)
    return {
        "online": online,
        "upgrade_required": upgrade is not None,
        "upgrade_reason": _UPGRADE_REASON if upgrade else "",
        "last_sync": last_sync,
        "token_prefix": ti.get("prefix") if ti else None,
        "token_set": ti is not None,
        "os": meta.get("os") or (ti.get("os") if ti else None),
        "arch": meta.get("arch") or (ti.get("arch") if ti else None),
        "agent_ver": meta.get("agent_ver") or (ti.get("agent_ver") if ti else None),
    }


def dispatch(hid: str, op: str, payload: dict | None = None, *, timeout: float = CMD_TIMEOUT_S,
             need_primary: bool = True) -> dict:
    """向在线 Agent 派发一条白名单结构化控制指令并同步等待回执。"""
    if need_primary:
        LS.need(f"Agent 控制指令 {op}")
    if op not in ALLOWED_OPS and op not in COLAB_POOL_OPS:
        raise ValueError(f"禁止派发未在白名单内的 Agent 动作：{op!r}")
    host_cfg = _active_agent_host(hid)
    if host_cfg is None:
        return {"ok": False, "rc": 255, "out": "", "data": None, "error": f"主机 {hid} 未启用 Agent 通道或已归还"}
    if op in COLAB_POOL_OPS and CP.host_caps(host_cfg).tenancy != "colab_pool":
        raise ValueError(f"禁止向非 Colab 池主机 {hid} 派发池租约动作：{op!r}")
    if not is_online(hid):
        return {"ok": False, "rc": 255, "out": "", "data": None, "error": f"Agent 主机 {hid} 当前离线，请确认目标机上的 labmon_agent 正在运行"}
    if op == "reset_hist" and payload and payload.get("dur") is True:
        # 旧 Agent 会忽略 dur 并覆盖普通水印，必须在派发前拦住。
        meta = (_load_state(hid) or {}).get("meta") or {}
        version = str(meta.get("agent_ver") or "")
        if not version.isdecimal() or int(version) < 2:
            return {"ok": False, "rc": 2, "error": "请更新并重启 Agent 后再用 --dur"}
    cid = secrets.token_hex(12)
    msg = {"cmd_id": cid, "op": op, "payload": payload or {}, "t": round(time.time(), 3)}
    pc = _PendingCmd(cmd_id=cid, op=op, payload=payload or {}, created=time.time(), done=threading.Event())
    ch = _chan(hid)
    with ch.cond:
        ch.inflight[cid] = pc
        ch.pending.append(msg)
        ch.cond.notify_all()
    if not pc.done.wait(timeout=timeout):
        with ch.cond:
            ch.inflight.pop(cid, None)
            ch.pending[:] = [c for c in ch.pending if c.get("cmd_id") != cid]
        return {"ok": False, "rc": 255, "out": "", "data": None, "error": f"Agent 主机 {hid} 执行 {op} 超时（{int(timeout)} 秒）"}
    return pc.result or {"ok": False, "rc": 1, "out": "", "data": None, "error": "Agent 返回空回执"}


# ---------------- 上层模块统一传输适配器 ----------------
def fetch_overview(h: dict, put: dict | None = None, t: float | None = None) -> tuple[dict | None, str | None]:
    """供 overview.collect 调用：更新待下发 put 文件，并返回 Agent 最近同步的状态字典或离线错误。"""
    t = time.time() if t is None else t
    hid = str(h["id"])
    if put:
        set_put(hid, put)
    st = _load_state(hid)
    if not isinstance(st, dict) or not st.get("last_sync"):
        return None, "等待 Agent 首次连接"
    age = t - float(st["last_sync"])
    if age > AGENT_STALE_S:
        return None, f"客户端失联超时（{round(age)} 秒未通信）"
    return st, None


def probe_for_project(cfg: dict, host: dict, now: float | None = None, *, verify_failures: bool = False) -> tuple[dict | None, str | None]:
    """供 collect.py 调用：登记本项目探针规格并取回 Agent 上报的探针结果（缺失目标队列且在线时触发即时探针）。"""
    from . import collect as C
    now = time.time() if now is None else now
    hid = str(host["id"])
    spec = C.probe_spec(cfg, host)
    register_probe_spec(hid, str(cfg["id"]), spec)

    st = _load_state(hid, readonly=True)
    if not isinstance(st, dict) or not st.get("last_sync"):
        return None, "等待 Agent 首次连接"
    age = now - float(st["last_sync"])
    if age > AGENT_STALE_S:
        return None, f"客户端失联超时（{round(age)} 秒未通信）"

    probe = st.get("probe") if isinstance(st.get("probe"), dict) else None
    want_qs = [q for q in spec.get("queues") or [] if not _is_wildcard_queue(q)]
    want_cs = [c for c in spec.get("checks") or [] if isinstance(c, dict) and c.get("id")]
    p_qs = (probe.get("queues") or {}) if probe else {}
    p_cs = _probe_checks_map(probe)

    # 若探针结果缺失本项目任一普通队列或自定义检查（例如刚 worker add 或首次采集），在线时同步触发一次 probe_now
    need_now = probe is None
    if not need_now and want_qs:
        for q in want_qs:
            if _find_probe_queue(p_qs, q) is None:
                need_now = True
                break
    if not need_now and want_cs:
        for c in want_cs:
            if _find_probe_check(p_cs, c) is None:
                need_now = True
                break
    # 只回映当前项目 spec 声明的队列与检查，按本项目自己的 id 索引，不混入其他项目的结果
    # 同步缓存可能早于上次即时采样。同代任务暂时缺席时不能据此撤销已确认的失败。
    mapped_q: dict = {}
    for q in spec.get("queues") or []:
        qid = q.get("id")
        if not qid:
            continue
        if _is_wildcard_queue(q):
            for sub_name, pv in _find_probe_wildcard_queues(p_qs, q).items():
                item = dict(pv)
                if isinstance(item.get("discovered"), dict):
                    item["discovered"] = dict(item["discovered"], **{"from": qid})
                mapped_q[f"{qid}:{sub_name}"] = item
            continue
        found = _find_probe_queue(p_qs, q)
        if found is not None:
            mapped_q[qid] = found
    # 已回收历史时，仅本项目命中失败标记才需要即时复核。
    if verify_failures and any(q.get("failures") or _failed_keys(q.get("marks") or {}) for q in mapped_q.values()):
        need_now = True
    if need_now:
        res = dispatch(hid, "probe_now", {"spec": spec}, timeout=20.0, need_primary=False)
        if res.get("ok") and isinstance(res.get("data"), dict):
            return res["data"], None
        if probe is None:
            return None, res.get("error") or "客户端暂未上报状态数据"

    out = dict(cast(dict, probe))
    out["sync_cached"] = True
    out["queues"] = mapped_q
    mapped_c: list[dict] = []
    for c in want_cs:
        found_c = _find_probe_check(p_cs, c)
        if found_c is not None:
            mapped_c.append(dict(found_c, id=str(c["id"])))
    out["checks"] = mapped_c
    return copy.deepcopy(out), None


def worker_run_out(h: dict, sub: str, args: list[str], gpus: str | None = None, **opts: Any) -> tuple[int, str]:
    """供 workerctl.run_out 分发到 Agent 主机的统一实现。"""
    hid = str(h["id"])
    caps = CP.host_caps(h)
    user_fence = opts.pop("user_fence", None)
    user_fence_child = bool(opts.pop("user_fence_child", False))
    env = CP.host_env(
        h,
        user_fence=user_fence if sub in ("add", "fit") else None,
        user_fence_child=user_fence_child,
        caps=caps,
    )
    if sub == "start":
        deploy = opts.pop("deploy", True)
        if deploy != "if_missing" and _bundle_upgrade(hid):
            return 1, _UPGRADE_REASON
        payload = {
            "host": hid,
            "deploy": deploy,
            "standalone": caps.home[0] != "shared",
            "worker_home": h["worker_home"],
            "python": h.get("python") or "python3",
            "env": env,
            "bundle_sha": _bundle_sha(),
        }
        res = dispatch(hid, "worker_start", payload, timeout=START_TIMEOUT_S)
        return int(res.get("rc", 0 if res.get("ok") else 1)), (res.get("out") or res.get("error") or "")
    if sub == "stop":
        payload = {
            "host": hid,
            "worker_home": h["worker_home"],
            "python": h.get("python") or "python3",
            "env": env,
            "reason": None,
        }
        res = dispatch(hid, "worker_stop", payload, timeout=CMD_TIMEOUT_S)
        return int(res.get("rc", 0 if res.get("ok") else 1)), (res.get("out") or res.get("error") or "")
    if sub not in ALLOWED_WORKER_SUBS:
        return 2, f"不支持经 Agent 执行 worker {sub}"
    if sub == "add" and opts.pop("scratch_unsupported", False):
        # 旧 Agent 会丢弃不认识的选项。走原样转交的参数，让登记端在锁内校验。
        args = [*args, "--scratch-unsupported", "1"]
    clean_opts = {k: v for k, v in opts.items() if v is not None and v is not False}
    payload = {
        "host": hid,
        "sub": "ls" if sub == "status" else sub,
        "args": list(args),
        "gpus": gpus,
        "opts": clean_opts,
        "worker_home": h["worker_home"],
        "python": h.get("python") or "python3",
        "env": env,
    }
    need_p = sub in ("add", "rm", "limit") or (sub == "clean" and bool(opts.get("yes")))
    res = dispatch(hid, "worker_cmd", payload, timeout=CMD_TIMEOUT_S, need_primary=need_p)
    return int(res.get("rc", 0 if res.get("ok") else 1)), (res.get("out") or res.get("error") or "")


def override_one(h: dict, action: str, kind: str, target: str | None = None, *,
                 until: float | None = None, now: bool = False, at: float | None = None,
                 keep: dict | None = None, once: bool = False, by: str | None = None,
                 expect_by: str | None = None, pool: str | None = None) -> dict:
    """供 workerctl.override_each 分发到 Agent 主机。"""
    hid = str(h["id"])
    payload = {
        "host": hid, "action": action, "kind": kind, "target": target,
        "until": until, "now": bool(now), "at": at, "keep": keep,
        "once": bool(once), "by": by, "expect_by": expect_by,
        "worker_home": h["worker_home"], "python": h.get("python") or "python3",
        "env": CP.host_env(h),
    }
    if pool:
        payload["pool"] = pool
    res = dispatch(hid, "override", payload, timeout=CMD_TIMEOUT_S)
    return {"host": hid, "rc": int(res.get("rc", 0 if res.get("ok") else 1)),
            "out": res.get("out") or res.get("error") or ""}


def reset_hist(h: dict, project: str, *, tag: str | None = None, name: str | None = None,
               all_tags: bool = False, dur: bool = False) -> dict:
    """供 workerctl.reset_hist 分发到 Agent 主机。"""
    hid = str(h["id"])
    payload = {"worker_home": h["worker_home"], "project": project, "tag": tag, "name": name}
    if all_tags:
        payload["all_tags"] = True
    if dur is not False:
        payload["dur"] = dur
    res = dispatch(hid, "reset_hist", payload, timeout=CMD_TIMEOUT_S)
    d = cast(dict, res.get("data")) if isinstance(res.get("data"), dict) else {}
    if dur and res.get("ok") and d.get("dur") is not True:
        res = {"rc": 2, "error": "Agent 未确认时长重置，请更新并重启 Agent 后重试 --dur"}
    return {
        "hosts": [hid], "via": hid, "home": h["worker_home"],
        "rc": int(res.get("rc", 0 if res.get("ok") else 1)),
        "t": d.get("t"), "name": d.get("name"),
        "out": res.get("out") or res.get("error") or "",
    }


def project_init(h: dict, name: str | None, *, proj_rel: str | None = None, proj_base: str | None = None) -> tuple[int, str]:
    """供 workerctl.project_init 分发到 Agent 主机。"""
    from . import workerctl as W
    hid = str(h["id"])
    if name and not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
        return 2, f"项目目录名含非法字符：{name!r}"
    is_local = CP.host_caps(h).home[0] != "shared"
    readme_name = "data_root_standalone_readme.md" if is_local else "data_root_readme.md"
    try:
        readme = W.committed(readme_name)
    except Exception:  # noqa: BLE001
        readme = (W.HERE / readme_name).read_text(encoding="utf-8")
    payload: dict = {
        "data_root": h.get("data_root") or STANDALONE_DATA_ROOT,
        "standalone": is_local,
        "name": name,
        "readme": readme,
    }
    if proj_rel:
        payload["proj_rel"] = proj_rel
    if proj_base:
        payload["proj_base"] = proj_base
    res = dispatch(hid, "project_init", payload, timeout=CMD_TIMEOUT_S)
    return int(res.get("rc", 0 if res.get("ok") else 1)), (res.get("out") or res.get("error") or "")


def clear_stopped(h: dict) -> tuple[bool, str]:
    hid = str(h["id"])
    res = dispatch(hid, "clear_stopped", {"host": hid, "worker_home": h["worker_home"]}, timeout=15.0)
    if res.get("ok"):
        return True, f"已清除 {hid} 的停用标记"
    return False, f"{hid}：{res.get('error') or res.get('out') or '清除失败'}"


def clear_overrides(h: dict, *, borrow_only: bool = False, clear_queues: dict | None = None) -> tuple[bool, str]:
    hid = str(h["id"])
    cq = None
    if clear_queues is not None:
        cq = {
            "keep": sorted(clear_queues["keep_projects"]) if clear_queues.get("keep_projects") is not None else None,
            "drop": sorted(clear_queues["drop_projects"]) if clear_queues.get("drop_projects") else None,
            "since": float(clear_queues["since"]) if clear_queues.get("since") is not None else None,
            "rm_sched": bool(clear_queues.get("rm_sched", True)),
        }
    res = dispatch(hid, "clear_overrides", {
        "host": hid, "worker_home": h["worker_home"], "borrow_only": bool(borrow_only), "clear_queues": cq,
    }, timeout=15.0)
    if res.get("ok"):
        return True, res.get("out") or "已清理 overrides.json"
    return False, f"{hid}：{res.get('error') or res.get('out') or '清理失败'}"


def stop_managed_worker(h: dict, reason: str) -> tuple[int, str]:
    hid = str(h["id"])
    res = dispatch(hid, "worker_stop", {
        "host": hid, "worker_home": h["worker_home"], "python": h.get("python") or "python3",
        "env": CP.host_env(h), "reason": reason,
    }, timeout=15.0)
    return int(res.get("rc", 0 if res.get("ok") else 1)), (res.get("out") or res.get("error") or "")


def project_worker_state(h: dict) -> tuple[dict | None, str | None]:
    """供 overview.check_project_idle 核验 Agent 主机的真实登记、status.json 与 overrides.json。"""
    hid = str(h["id"])
    res = dispatch(hid, "project_worker_state", {"host": hid, "worker_home": h["worker_home"]}, timeout=20.0, need_primary=False)
    if res.get("ok") and isinstance(res.get("data"), dict):
        return res["data"], None
    return None, res.get("error") or "读不到 Agent 主机 worker 目录"


def ping_host(h: dict) -> dict:
    """供 exthost.test_external 实时测试 Agent 连通性、OS/GPU、Python 与工作目录可写性。"""
    hid = str(h["id"])
    if not is_online(hid):
        st = _load_state(hid)
        last = st.get("last_sync") if isinstance(st, dict) else None
        err = f"Agent 离线（上次同步距今 {round(time.time() - last)} 秒）" if last else "Agent 尚未连接看板"
        return {
            "ok": False, "id": hid, "error": err,
            "hint": "请在目标机运行接入引导命令启动 labmon_agent.py，或检查目标机到看板的 HTTPS 连通性与令牌",
        }
    res = dispatch(hid, "ping", {
        "data_root": h.get("data_root") or STANDALONE_DATA_ROOT,
        "worker_home": h["worker_home"],
        "host": hid,
    }, timeout=15.0, need_primary=False)
    if not res.get("ok") or not isinstance(res.get("data"), dict):
        return {"ok": False, "id": hid, "error": res.get("error") or "Agent 探活失败",
                "hint": "检查目标机上 labmon_agent.py 日志与工作目录权限"}
    return {"ok": True, "id": hid, "info": res["data"]}


# ==============================================================================
# Colab 池供给侧 Provider 独立身份、受限令牌与出站 HTTPS 长轮询通道（#1170）
# ==============================================================================

PROVIDER_TOKEN_PREFIX = "lmcp_"
PROVIDER_STALE_S = 120
PROVIDER_HEARTBEAT_MAX_BYTES = 256 * 1024
PROVIDER_ACK_MAX_BYTES = 256 * 1024
PROVIDER_POOL_ID_RE = re.compile(r"^colab:[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

# 供给侧硬编码操作白名单：绝不开放任意命令或 shell 执行
PROVIDER_ALLOWED_OPS = frozenset({
    *_sharing.OPS,
    "ping",
    "sessions",
    "usage",
    "new",
    "launch_worker",
    "keepalive",
    "drive_sync",
    "stop",
    "adopt_check",
})


@dataclass
class ProviderIdent:
    """已通过鉴权的 Colab 池供给侧 Provider 身份（与用户及普通主机 Agent 彻底隔离）。"""
    pool_id: str
    owner: str
    provider_id: str
    token_hash: str
    created_by: str


def _norm_provider_pool_id(pool_id: str) -> tuple[str, str]:
    pid = str(pool_id or "").strip().lower()
    if not PROVIDER_POOL_ID_RE.fullmatch(pid):
        raise U.Denied(400, f"Colab 池标识格式不合法：{pool_id!r}")
    return pid, pid[len("colab:"):]


def _provider_tok_summary(hkey: str, rec: dict) -> dict:
    return {
        "id": hkey[:12],
        "pool_id": rec.get("pool_id"),
        "owner": rec.get("owner"),
        "provider_id": rec.get("provider_id") or hkey[:12],
        "provider_epoch": int(rec.get("provider_epoch") or 0),
        "prefix": rec.get("prefix"),
        "label": rec.get("label") or "",
        "created_by": rec.get("created_by"),
        "t": rec.get("t"),
        "seen": rec.get("seen"),
        "version": rec.get("version"),
        "os": rec.get("os"),
    }


def issue_provider_token(
    pool_id: str,
    by: str,
    *,
    label: str = "",
    rotate: bool = False,
    t: float | None = None,
) -> tuple[str, dict]:
    """为单个 Colab 池颁发或轮换供给侧 Provider 受限令牌（仅存 SHA-256 哈希，明文只返回一次）。"""
    LS.need("颁发 Colab 供给侧令牌")
    now = util.now() if t is None else float(t)
    pid, owner = _norm_provider_pool_id(pool_id)
    raw = PROVIDER_TOKEN_PREFIX + secrets.token_urlsafe(32)
    hkey = _h(raw)
    prov_id = f"prov-{secrets.token_hex(4)}"
    rec = {
        "kind": "colab_provider",
        "pool_id": pid,
        "owner": owner,
        "provider_id": prov_id,
        "prefix": raw[:13],
        "label": str(label or "").strip()[:60],
        "created_by": str(by or owner),
        "t": round(now),
        "seen": None,
        "version": None,
        "os": None,
    }
    # 注册计数和令牌同一次原子替换，撤销只删令牌。旧令牌和旧水位均属第 0 代。
    with _provider_state_lock(_provider_state_file(pid)), _edit_tokens() as d:
        epochs = d.setdefault("provider_epochs", {})
        rec["provider_epoch"] = epochs[pid] = epochs.get(pid, 0) + 1
        old_n = 0
        keep: dict[str, Any] = {}
        for k, v in d["tokens"].items():
            if isinstance(v, dict) and v.get("kind") == "colab_provider" and v.get("pool_id") == pid:
                old_n += 1
            else:
                keep[k] = v
        keep[hkey] = rec
        d["tokens"] = keep
    verb = "轮换" if (rotate or old_n) else "颁发"
    log_events([{"kind": "account", "host": pid, "who": str(by or owner),
                 "msg": f"{by or owner} 为 Colab 池 {pid} {verb}了供给侧令牌（{rec['prefix']}…）"}], now)
    return raw, _provider_tok_summary(hkey, rec)


def provider_token_info(pool_id: str) -> dict | None:
    """读取 Colab 池当前有效供给侧令牌的脱敏摘要（绝不含明文）。"""
    pid, _ = _norm_provider_pool_id(pool_id)
    d = _read_tokens()
    for k, v in d["tokens"].items():
        if isinstance(v, dict) and v.get("kind") == "colab_provider" and v.get("pool_id") == pid:
            return _provider_tok_summary(k, v)
    return None


def revoke_provider_token(pool_id: str, by: str = "", *, token_hash: str | None = None, t: float | None = None) -> bool:
    """吊销 Colab 池供给侧令牌并立即关闭当前长轮询通道。"""
    LS.need("撤销 Colab 供给侧令牌")
    now = util.now() if t is None else float(t)
    pid, _ = _norm_provider_pool_id(pool_id)
    removed = False
    with _provider_state_lock(_provider_state_file(pid)):
        with _edit_tokens() as d:
            for key, rec in list(d["tokens"].items()):
                if (isinstance(rec, dict) and rec.get("kind") == "colab_provider" and rec.get("pool_id") == pid
                        and (token_hash is None or token_hash == key)):
                    d.setdefault("provider_epochs", {}).setdefault(pid, rec.get("provider_epoch", 0))
                    del d["tokens"][key]
                    removed = True
        if removed:
            clear_provider(pid)
    if removed and by:
        log_events([{"kind": "account", "host": pid, "who": by,
                     "msg": f"{by} 吊销了 Colab 池 {pid} 的供给侧令牌"}], now)
    return removed


def auth_provider(headers: Message | Mapping[str, str], *, t: float | None = None) -> ProviderIdent:
    """校验供给侧 Provider 请求的 Authorization: Bearer lmcp_... 令牌并绑定唯一 Colab 池。"""
    now = util.now() if t is None else float(t)
    raw_auth = (headers.get("Authorization") or "").strip()
    kind, _, raw = raw_auth.partition(" ")
    if kind.lower() != "bearer" or not raw.strip():
        raise U.Denied(401, "缺少 Colab 供给侧令牌（Authorization: Bearer <lmcp_令牌>）")
    tok = raw.strip()
    if not tok.startswith(PROVIDER_TOKEN_PREFIX):
        raise U.Denied(401, "Colab 供给侧通道仅接受专用 Provider 令牌（lmcp_ 前缀）")
    hkey = _h(tok)
    try:
        rec = _read_tokens()["tokens"].get(hkey)
    except TokenStoreError:
        rec = None
    if not isinstance(rec, dict) or rec.get("kind") != "colab_provider" or not rec.get("pool_id"):
        raise U.Denied(401, "Colab 供给侧令牌无效或已吊销")
    pid = str(rec["pool_id"])
    owner = str(rec.get("owner") or pid[len("colab:"):])
    try:
        _touch_token(hkey, rec, now)
    except TokenStoreError:
        raise U.Denied(401, "Colab 供给侧令牌无效或已吊销") from None
    return ProviderIdent(
        pool_id=pid,
        owner=owner,
        provider_id=str(rec.get("provider_id") or hkey[:12]),
        token_hash=hkey,
        created_by=str(rec.get("created_by") or owner),
    )


PROVIDER_REDELIVER_S = 30.0
_PROVIDER_CANCELLED_MAX = 256
_PROVIDER_SEEN_SAMPLES_MAX = 64


class _ProviderChan:
    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.outbox: dict[str, dict[str, Any]] = {}
        self.cancelled: list[str] = []
        self.cancelled_set: set[str] = set()
        self.inflight: dict[str, _PendingCmd] = {}
        self.rev: int = 0
        self.max_delivered_gen: int = 0
        self.loaded: bool = False
        self.closed: bool = False


_PROV_HUB_LOCK = threading.Lock()
_PROV_HUBS: dict[tuple[str, str], _ProviderChan] = {}
_PROVIDER_STATE_LOCKS: weakref.WeakValueDictionary = weakref.WeakValueDictionary()


def _provider_state_lock(path: Path) -> threading.RLock:
    """只在取锁时共用登记表。持有者和等待者都退出后自动回收。"""
    with _PROV_HUB_LOCK:
        return _PROVIDER_STATE_LOCKS.setdefault(path, threading.RLock())


def _provider_slug(pool_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", pool_id)


def _provider_state_file(pool_id: str) -> Path:
    return _agent_dir() / f"provider_{_provider_slug(pool_id)}.json"


_PROVIDER_SECRET_KEYS = frozenset({"google_email", "agent_token", "token", "secret", "refresh_token", "access_token"})


def _sanitize_provider_payload(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """确保持久化发件箱绝不落盘任何明文令牌或凭据（P1-N08）。"""
    if not isinstance(payload, Mapping):
        return {}
    return {str(k): v for k, v in payload.items() if str(k) not in _PROVIDER_SECRET_KEYS}


def _provider_outbox_file(pool_id: str) -> Path:
    return _agent_dir() / f"provider_outbox_{_provider_slug(pool_id)}.json"


def _provider_load_outbox_locked(ch: _ProviderChan, pool_id: str) -> None:
    """严格加载持久化发件箱：文件存在但读取/解析/内部字段类型损坏时保持 loaded=False 并显式抛错，绝不覆盖磁盘已有命令与墓碑（P1-Q06/P2-V02）。"""
    if ch.loaded:
        return
    path = _provider_outbox_file(pool_id)
    if not path.exists():
        ch.loaded = True
        return
    raw_text = path.read_text(encoding="utf-8")
    raw = json.loads(raw_text)
    if not isinstance(raw, dict):
        raise ValueError(f"发件箱文件格式损坏：{path.name}")
    if "cancelled" in raw:
        raw_canc = raw["cancelled"]
        if not isinstance(raw_canc, list) or any(not isinstance(x, str) for x in raw_canc):
            raise ValueError(f"发件箱 cancelled 字段格式损坏：{path.name}")
    else:
        raw_canc = []
    if "items" in raw:
        items = raw["items"]
        if not isinstance(items, dict):
            raise ValueError(f"发件箱 items 字段格式损坏：{path.name}")
    else:
        items = {}
    raw_rev = raw.get("rev", 0)
    if not isinstance(raw_rev, int) or isinstance(raw_rev, bool) or raw_rev < 0:
        raise ValueError(f"发件箱 rev 字段格式损坏：{path.name}")
    raw_mdg = raw.get("max_delivered_gen", 0)
    if not isinstance(raw_mdg, int) or isinstance(raw_mdg, bool) or raw_mdg < 0:
        raise ValueError(f"发件箱 max_delivered_gen 字段格式损坏：{path.name}")
    next_rev = int(raw_rev)
    next_mdg = int(raw_mdg)
    next_cancelled = [x.strip() for x in raw_canc if x.strip()][-_PROVIDER_CANCELLED_MAX:]
    next_cancelled_set = set(next_cancelled)
    next_outbox: dict[str, dict[str, Any]] = {}
    for oid, rec in items.items():
        if not isinstance(rec, dict):
            raise ValueError(f"发件箱条目 {oid!r} 格式损坏（非对象）：{path.name}")
        op_v = rec.get("op")
        if not isinstance(op_v, str) or op_v not in PROVIDER_ALLOWED_OPS:
            raise ValueError(f"发件箱条目 {oid!r} 的 op 字段无效：{path.name}")
        pl_v = rec.get("payload")
        if pl_v is not None and not isinstance(pl_v, dict):
            raise ValueError(f"发件箱条目 {oid!r} 的 payload 字段损坏：{path.name}")
        soid = str(oid)
        if soid in next_cancelled_set:
            continue
        clean = dict(rec)
        clean["payload"] = _sanitize_provider_payload(pl_v)
        next_outbox[soid] = clean
    ch.rev = next_rev
    ch.max_delivered_gen = next_mdg
    ch.cancelled = next_cancelled
    ch.cancelled_set = next_cancelled_set
    ch.outbox = next_outbox
    ch.loaded = True


def _provider_write_outbox_snapshot(
    pool_id: str,
    rev: int,
    outbox: Mapping[str, Mapping[str, Any]],
    cancelled: list[str],
    *,
    max_delivered_gen: int = 0,
) -> None:
    """先原子落盘快照再提交内存状态，确保磁盘写失败时内存零半完成残留（P1-R03）。"""
    _agent_dir().mkdir(parents=True, exist_ok=True)
    safe_items = {
        oid: {**rec, "payload": _sanitize_provider_payload(rec.get("payload"))}
        for oid, rec in outbox.items()
    }
    payload = {
        "rev": int(rev),
        "max_delivered_gen": int(max_delivered_gen),
        "items": safe_items,
        "cancelled": list(cancelled)[-_PROVIDER_CANCELLED_MAX:],
    }
    write_atomic(
        _provider_outbox_file(pool_id),
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        mode=0o600,
    )


def _provider_save_outbox_locked(ch: _ProviderChan, pool_id: str) -> None:
    _provider_write_outbox_snapshot(pool_id, ch.rev, ch.outbox, ch.cancelled, max_delivered_gen=ch.max_delivered_gen)


def _provider_chan(pool_id: str) -> _ProviderChan:
    key = (str(_agent_dir()), str(pool_id))
    with _PROV_HUB_LOCK:
        ch = _PROV_HUBS.get(key)
        if ch is None:
            ch = _ProviderChan()
            _PROV_HUBS[key] = ch
        return ch


def clear_provider(pool_id: str) -> None:
    """清理供给侧通道队列与挂起状态（撤销令牌或测试重置用）。"""
    key = (str(_agent_dir()), str(pool_id))
    with _PROV_HUB_LOCK:
        ch = _PROV_HUBS.pop(key, None)
    if ch is not None:
        with ch.cond:
            ch.closed = True
            ch.outbox.clear()
            for pc in ch.inflight.values():
                pc.result = {"ok": False, "error": f"Colab 池 {pool_id} 供给侧通道已关闭"}
                pc.done.set()
            ch.inflight.clear()
            ch.cond.notify_all()
    path = _provider_state_file(pool_id)
    with _provider_state_lock(path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        _provider_outbox_file(pool_id).unlink(missing_ok=True)
    except OSError:
        pass


def provider_cancel_op(pool_id: str, op_id: str) -> bool:
    """作废旧指令并写入有界撤销墓碑 cancelled_ops（阻止未领取旧 new 执行与延迟冲刷复活旧 stop，P0-R02/P2-R01）。"""
    pid, _ = _norm_provider_pool_id(pool_id)
    oid = str(op_id or "").strip()
    if not oid:
        return False
    ch = _provider_chan(pid)
    with ch.cond:
        _provider_load_outbox_locked(ch, pid)
        removed = oid in ch.outbox
        already_cancelled = oid in ch.cancelled_set
        if not removed and already_cancelled:
            return False
        next_outbox = {k: v for k, v in ch.outbox.items() if k != oid}
        next_cancelled = list(ch.cancelled)
        if not already_cancelled:
            next_cancelled.append(oid)
            next_cancelled = next_cancelled[-_PROVIDER_CANCELLED_MAX:]
        next_rev = ch.rev + (1 if removed else 0)
        _provider_write_outbox_snapshot(pid, next_rev, next_outbox, next_cancelled, max_delivered_gen=ch.max_delivered_gen)
        ch.rev = next_rev
        ch.outbox = next_outbox
        ch.cancelled = next_cancelled
        ch.cancelled_set = set(next_cancelled)
        pc = ch.inflight.pop(oid, None)
        if pc is not None:
            pc.result = {"ok": False, "cancelled": True}
            pc.done.set()
        if removed:
            ch.cond.notify_all()
    return removed


def provider_enqueue(
    pool_id: str,
    op: str,
    payload: Mapping[str, Any] | None = None,
    *,
    op_id: str | None = None,
    control_gen: int | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """向指定 Colab 池供给侧持久化入队一条白名单结构化操作指令（明文令牌绝不落盘；先写盘后提交内存防半完成丢单；命中撤销墓碑直接忽略，P1-04/P1-R03/P1-N08/P2-R01）。"""
    LS.need("下发 Colab 供给侧操作指令")
    pid, _ = _norm_provider_pool_id(pool_id)
    op_s = str(op or "").strip()
    if op_s not in PROVIDER_ALLOWED_OPS:
        raise U.Denied(403, f"Colab 供给侧不允许未在白名单内的操作：{op_s!r}")
    now = util.now() if t is None else float(t)
    oid = str(op_id or f"op-{secrets.token_hex(6)}").strip()
    safe_pl = _sanitize_provider_payload(payload)
    cmd: dict[str, Any] = {
        "op_id": oid,
        "op": op_s,
        "payload": safe_pl,
        "created_at": round(now, 3),
        "delivered_at": None,
        "delivery_count": 0,
    }
    if control_gen is not None:
        cmd["control_gen"] = int(control_gen)
    ch = _provider_chan(pid)
    with ch.cond:
        _provider_load_outbox_locked(ch, pid)
        if oid in ch.cancelled_set:
            return {"op_id": oid, "op": op_s, "cancelled": True}
        if oid in ch.outbox:
            return dict(ch.outbox[oid])
        next_rev = ch.rev + 1
        next_outbox = dict(ch.outbox)
        next_outbox[oid] = cmd
        # 先原子落盘成功，再更新内存 outbox 与 inflight（P1-R03）
        _provider_write_outbox_snapshot(pid, next_rev, next_outbox, ch.cancelled, max_delivered_gen=ch.max_delivered_gen)
        ch.rev = next_rev
        ch.outbox = next_outbox
        ch.inflight[oid] = _PendingCmd(oid, op_s, dict(safe_pl), now, threading.Event())
        ch.cond.notify_all()
    return dict(cmd)


def _due_outbox_cmds(ch: _ProviderChan, now: float, redeliver_s: float, pending_acks=()) -> list[dict[str, Any]]:
    """未执行的低代次指令仍阻断高代次。已执行待补回执时，仅放行无关实例。"""
    from . import colab_host_acks as ACK
    # 宿主机已执行、正在补确认的指令仍留在原发件箱。只信本池实际投递过的实例身份。
    waiting = [(oid, ch.outbox[oid]) for oid in pending_acks[:32]
               if isinstance(oid, str) and oid in ch.outbox and ch.outbox[oid].get("delivery_count")]
    active = [rec for oid, rec in ch.outbox.items() if oid not in ch.cancelled_set and not ACK.blocked(waiting, rec)]
    blocking_gen: int | None = None
    due: list[dict[str, Any]] = []
    for rec in active:
        deliv = rec.get("picked_at", rec.get("delivered_at"))
        is_due = (deliv is None) or ((now - float(deliv)) >= redeliver_s)
        if rec.get("retry_at") is not None:
            is_due = now >= rec["retry_at"]
        cgen = rec.get("control_gen")
        if is_due:
            due.append(rec)
        elif cgen is not None:
            gi = int(cgen)
            if blocking_gen is None or gi < blocking_gen:
                blocking_gen = gi
    if blocking_gen is not None:
        due = [
            rec for rec in due
            if rec.get("control_gen") is None or int(rec["control_gen"]) <= blocking_gen
        ]
    due.sort(key=lambda x: (
        0 if x.get("control_gen") is not None else 1,
        int(x.get("control_gen") or 0),
        float(x.get("created_at") or 0.0),
        str(x.get("op_id") or ""),
    ))
    return due


def provider_outbox_count(pool_id: str, queued: Sequence[Mapping[str, Any]]) -> int:
    """按操作号合并尚未刷出的事务意图与等待供给端确认的指令。"""
    pid, _ = _norm_provider_pool_id(pool_id)
    ch = _provider_chan(pid)
    with ch.cond:
        _provider_load_outbox_locked(ch, pid)
        pending = {item["op_id"] for item in queued if item.get("op_id")}
        return len((pending | ch.outbox.keys()) - ch.cancelled_set)


def provider_op_delivered_at(pool_id: str, op_id: str) -> float | None:
    """查询指定指令在发件箱中记录的最近/首次投递浮点时间戳（与业务尝试记录互补，供 P0-V05 校验）。"""
    pid, _ = _norm_provider_pool_id(pool_id)
    oid = str(op_id or "").strip()
    if not oid:
        return None
    ch = _provider_chan(pid)
    with ch.cond:
        _provider_load_outbox_locked(ch, pid)
        rec = ch.outbox.get(oid)
        if not isinstance(rec, Mapping):
            return None
        val = rec.get("delivered_at") or rec.get("first_delivered_at")
        return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None


def provider_op_was_delivered(pool_id: str, op_id: str) -> bool:
    """判断指定指令在发件箱中是否已经至少投递给 Provider 过一次（供 P0-V04 收编占槽区分未领 vs 在途）。"""
    pid, _ = _norm_provider_pool_id(pool_id)
    oid = str(op_id or "").strip()
    if not oid:
        return False
    ch = _provider_chan(pid)
    with ch.cond:
        _provider_load_outbox_locked(ch, pid)
        rec = ch.outbox.get(oid)
        if not isinstance(rec, Mapping):
            return False
        return bool(
            int(rec.get("delivery_count") or 0) > 0
            or rec.get("first_delivered_at") is not None
            or rec.get("delivered_at") is not None
        )


def provider_refresh_deferred_gens(
    pool_id: str,
    base_gen: int,
    *,
    ops: tuple[str, ...] = ("new", "launch_worker"),
) -> int:
    """解冻时将发件箱中被冻结推迟或滞后的低代次挂起指令刷新到不低于 base_gen 的单调递增新代次，防止解冻后被误判 stale_gen（P1-N02）。
    返回刷新后的最大 control_gen。"""
    pid, _ = _norm_provider_pool_id(pool_id)
    ch = _provider_chan(pid)
    max_gen = int(base_gen)
    with ch.cond:
        _provider_load_outbox_locked(ch, pid)
        max_gen = max(max_gen, int(ch.max_delivered_gen or 0))
        targets = [
            rec for oid, rec in ch.outbox.items()
            if oid not in ch.cancelled_set
            and str(rec.get("op") or "") in ops
            and (
                bool(rec.get("deferred_by_freeze"))
                or (rec.get("control_gen") is not None and int(rec["control_gen"]) <= max_gen)
            )
        ]
        if not targets:
            return max_gen
        targets.sort(key=lambda x: (
            int(x.get("control_gen") or 0),
            float(x.get("created_at") or 0.0),
            str(x.get("op_id") or ""),
        ))
        next_outbox = dict(ch.outbox)
        for rec in targets:
            max_gen += 1
            upd = dict(rec)
            upd["control_gen"] = max_gen
            upd.pop("deferred_by_freeze", None)
            next_outbox[str(upd["op_id"])] = upd
        next_rev = ch.rev + 1
        _provider_write_outbox_snapshot(pid, next_rev, next_outbox, ch.cancelled, max_delivered_gen=ch.max_delivered_gen)
        ch.rev = next_rev
        ch.outbox = next_outbox
        ch.cond.notify_all()
    return max_gen


def _defer_provider_command(ch: _ProviderChan, pid: str, oid: str) -> None:
    with ch.cond:
        rec = ch.outbox.get(oid)
        if rec:
            pending = {**ch.outbox, oid: {**rec, "deferred_by_freeze": True, "delivered_at": None}}
            pending[oid].pop("picked_at", None)
            _provider_write_outbox_snapshot(pid, ch.rev, pending, ch.cancelled, max_delivered_gen=ch.max_delivered_gen)
            ch.outbox = pending


def _confirm_provider_pick(ch, pid, item, ts):
    """SQLite 终检通过才记为已投递。长轮询预选只占住重投窗口。"""
    oid = item["op_id"]
    with ch.cond:
        rec = ch.outbox.get(oid)
        if not rec or rec.get("picked_at") != ts or oid in ch.cancelled_set:
            return False
        updated = dict(rec, delivered_at=ts, delivery_count=item["delivery_count"])
        updated.pop("picked_at")
        if updated.get("first_delivered_at") is None:
            updated["first_delivered_at"] = ts
        outbox = {**ch.outbox, oid: updated}
        max_gen = max(ch.max_delivered_gen, int(updated.get("control_gen") or 0))
        _provider_write_outbox_snapshot(pid, ch.rev, outbox, ch.cancelled, max_delivered_gen=max_gen)
        ch.outbox = outbox
        ch.max_delivered_gen = max_gen
    return True


def _provider_pick_batch(ch: _ProviderChan, pid: str, due: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按领单顺序刷新控制代次。重投和解冻可能越过同批后续指令，后续代次也要顺延。"""
    floor = ch.max_delivered_gen
    if any(rec.get("deferred_by_freeze") or rec.get("retry_at") is not None or rec.get("delivery_count") for rec in due):
        status = load_json(_provider_state_file(pid), None)
        if isinstance(status, dict):
            floor = max(floor, int(status.get("control_gen") or 0))
        floor = max(floor, max(int(rec.get("control_gen") or 0) for rec in ch.outbox.values()))
    batch = []
    for rec in due:
        updated = dict(rec)
        if updated.pop("deferred_by_freeze", False) or rec.get("control_gen") is not None:
            floor = max(floor + 1, int(rec.get("control_gen") or 0))
            updated["control_gen"] = floor
        batch.append(updated)
    return batch


def provider_poll(
    pool_id: str,
    *,
    timeout: float = POLL_MAX_S,
    since_rev: int = 0,
    stop_ev: threading.Event | None = None,
    redeliver_s: float = PROVIDER_REDELIVER_S,
    pending_acks: Sequence[str] = (),
    provider_boot_id: str | None = None,
    provider_sample_seq: int | None = None,
    provider_observed_at: float | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """供给侧出站 HTTPS 长轮询：先做切主冻结检查与补刷事务化发件箱/作废项，再按控制代次升序投递并在响应瞬间内存按需物化短寿命令牌（P0-R02/P0-R03/P1-R04/P1-N08）。"""
    LS.need("Colab 供给侧长轮询")
    pid, _ = _norm_provider_pool_id(pool_id)
    now0 = util.now() if t is None else float(t)
    from . import colabpool as CLP
    frozen = CLP.is_pool_dispatch_frozen(pid, t=now0)
    CLP.flush_pool_side_effects(pid, t=now0)

    wait_s = max(0.0, min(float(timeout), float(POLL_MAX_S)))
    eff_redeliv = max(1.0, float(redeliver_s))
    ch = _provider_chan(pid)
    deadline = time.monotonic() + wait_s
    picked: list[dict[str, Any]] = []
    rev = 0

    with ch.cond:
        _provider_load_outbox_locked(ch, pid)
        while True:
            if stop_ev is not None and stop_ev.is_set():
                return {"ok": False, "shutting_down": True, "commands": []}
            if ch.closed:
                raise U.Denied(401, f"Colab 池 {pid} 供给侧令牌已吊销或通道关闭")
            cur_now = util.now() if t is None else float(t)
            due = _due_outbox_cmds(ch, cur_now, eff_redeliv, pending_acks)
            deferred_ids: list[str] = []
            if frozen:
                deferred_ids = [str(r.get("op_id") or "") for r in due if str(r.get("op") or "") in ("new", "launch_worker") and r.get("op_id")]
                due = [r for r in due if str(r.get("op") or "") not in ("new", "launch_worker")]
            if due:
                next_outbox = dict(ch.outbox)
                # 点 6（P1-N02）：冻结期间放行紧急 stop 时，给被跳过的低代次 new/launch_worker 标 deferred_by_freeze；解冻后自动刷新到最新代次防 stale_gen
                for did in deferred_ids:
                    if did in next_outbox and not next_outbox[did].get("deferred_by_freeze"):
                        next_outbox[did] = {**next_outbox[did], "deferred_by_freeze": True}
                next_mdg = int(ch.max_delivered_gen or 0)
                for updated in _provider_pick_batch(ch, pid, due):
                    deliv_ts = round(float(cur_now), 6)
                    count = int(updated.get("delivery_count") or 0) + 1
                    if updated["op"] in ("new", "launch_worker", "stop"):
                        updated.pop("retry_at", None)
                        updated["picked_at"] = deliv_ts
                    else:
                        next_mdg = max(next_mdg, int(updated.get("control_gen") or 0))
                        if updated.get("first_delivered_at") is None:
                            updated["first_delivered_at"] = deliv_ts
                        updated.update(delivered_at=deliv_ts, delivery_count=count)
                    next_outbox[str(updated["op_id"])] = updated
                    picked.append({
                        "op_id": updated["op_id"],
                        "op": updated["op"],
                        "payload": dict(updated.get("payload") or {}),
                        "created_at": updated.get("created_at"),
                        "delivery_count": count,
                        "_delivered_at": deliv_ts,
                        **({"control_gen": updated["control_gen"]} if updated.get("control_gen") is not None else {}),
                    })
                _provider_write_outbox_snapshot(pid, ch.rev, next_outbox, ch.cancelled, max_delivered_gen=next_mdg)
                ch.max_delivered_gen = next_mdg
                ch.outbox = next_outbox
                rev = ch.rev
                break
            if deferred_ids:
                next_outbox = dict(ch.outbox)
                marked = False
                for did in deferred_ids:
                    if did in next_outbox and not next_outbox[did].get("deferred_by_freeze"):
                        next_outbox[did] = {**next_outbox[did], "deferred_by_freeze": True}
                        marked = True
                if marked:
                    _provider_write_outbox_snapshot(pid, ch.rev, next_outbox, ch.cancelled, max_delivered_gen=ch.max_delivered_gen)
                    ch.outbox = next_outbox
            rem = deadline - time.monotonic()
            if rem <= 0:
                rev = ch.rev
                break
            ch.cond.wait(timeout=min(rem, 0.5))

    now = util.now() if t is None else float(t)
    cmds: list[dict[str, Any]] = []
    for item in picked:
        deliv_ts_item = item.pop("_delivered_at", None)
        # 仅在内存 HTTP 响应构造瞬间物化 launch_worker 短寿命 agent_token，明文永不落盘（P1-N08）
        try:
            delivery = dict(provider_boot_id=provider_boot_id, provider_sample_seq=provider_sample_seq,
                            provider_observed_at=provider_observed_at) if item["op"] in ("new", "stop") else None
            mat = CLP.materialize_provider_command(pid, item, t=util.now() if t is None else now,
                                                   defer_frozen=True, delivery=delivery)
        except CLP.DispatchFrozen:
            _defer_provider_command(ch, pid, item["op_id"])
            continue
        if mat is None:
            # 清单 12（P2-V03）：过时 stop/new 撤销写盘瞬断时跳过该过时项，不阻断同批其他有效指令返回
            try:
                provider_cancel_op(pid, str(item.get("op_id") or ""))
            except OSError:
                pass
            continue
        if mat["op"] in ("new", "launch_worker", "stop") and not _confirm_provider_pick(ch, pid, item, deliv_ts_item):
            continue
        cmds.append(mat)
    return {
        "ok": True,
        "pool_id": pid,
        "rev": rev,
        "commands": cmds,
        "server_t": round(now, 3),
    }


def provider_ack(
    pool_id: str,
    body: Mapping[str, Any],
    *,
    provider_id: str,
    t: float | None = None,
    check_only: bool = False,
    launch_decision: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """接收供给侧对白名单指令的结构化执行回执：确认后从持久化 outbox 移除并唤醒等待方（P1-04）。"""
    LS.need("接收 Colab 供给侧指令回执")
    pid, _ = _norm_provider_pool_id(pool_id)
    if not isinstance(body, Mapping):
        raise U.Denied(400, "回执请求体须为 JSON 对象")
    op_id = str(body.get("op_id") or "").strip()
    if not op_id or len(op_id) > 80:
        raise U.Denied(400, "缺少合法的 op_id")
    op = str(body.get("op") or "").strip()
    if op and op not in PROVIDER_ALLOWED_OPS:
        raise U.Denied(403, f"Colab 供给侧拒绝非白名单操作回执：{op!r}")
    now = util.now() if t is None else float(t)
    ch = _provider_chan(pid)
    matched = False
    launch_context = {}
    with ch.cond:
        _provider_load_outbox_locked(ch, pid)
        if op_id in ch.outbox:
            cmd = ch.outbox[op_id]
            if (op or cmd["op"] in _sharing.OPS) and cmd["op"] != op:
                raise U.Denied(409, "操作类型不匹配")
            if cmd["op"] == "drive_sync":
                payload = cmd["payload"]
                args = payload.get("args") or {}
                expect = dict(action=payload.get("action"), session_name=payload.get("session_name"),
                              instance_id=args.get("run_id"), attempt_id=args.get("attempt_id"))
                if op != "drive_sync" or any(body.get(k) != v for k, v in expect.items()):
                    raise U.Denied(409, "交付回执身份不匹配")
            next_outbox = {k: v for k, v in ch.outbox.items() if k != op_id}
            if op == "launch_worker":
                from .colab_pool.provider import launch_followup
                # 巡检补回的纯身份指令没有首单执行参数，不能升级为启动。
                launch_context = {"can_retry_launch": bool(cmd["payload"].get("project"))}
                followup = launch_followup(cmd, body, now, launch_decision or {})
                if followup is cmd:
                    return dict(ok=True, pool_id=pid, op_id=op_id, provider_id=provider_id, matched=False,
                                ignored=True, server_t=round(now, 3))
                if followup:
                    next_outbox[op_id] = followup
            if not check_only:
                _provider_write_outbox_snapshot(pid, ch.rev, next_outbox, ch.cancelled, max_delivered_gen=ch.max_delivered_gen)
                ch.outbox = next_outbox
            matched = True
        pc = ch.inflight.get(op_id) if check_only else ch.inflight.pop(op_id, None)
        matched |= pc is not None
        if pc is not None and not check_only:
            pc.result = dict(body)
            pc.done.set()
            ch.cond.notify_all()
    return {
        "ok": True,
        "pool_id": pid,
        "op_id": op_id,
        "provider_id": provider_id,
        "matched": matched,
        **(launch_context if check_only else {}),
        "server_t": round(now, 3),
    }


def provider_epoch(pid: str, provider_id: str, body: Mapping[str, Any]) -> int | None:
    """只认鉴权身份对应的注册代次。请求只能回显，不能指定或抬高代次。"""
    token = provider_token_info(pid)
    if token is None:
        if pid in _read_tokens().get("provider_epochs", {}):
            return None
        epoch = 0
    else:
        if token["provider_id"] != provider_id:
            return None
        epoch = token["provider_epoch"]
    echo = body.get("provider_epoch", epoch)
    return epoch if type(echo) is int and echo == epoch else None


def provider_record_heartbeat(
    pool_id: str,
    body: Mapping[str, Any],
    *,
    provider_id: str,
    t: float | None = None,
) -> dict[str, Any]:
    """记录供给侧本机守护周期心跳与单调快照序号 snapshot_seq（显式区分有效快照、查询失败与 `?` 孤儿会话，P0-03/P0-N01）。"""
    LS.need("更新 Colab 供给侧心跳状态")
    pid, _ = _norm_provider_pool_id(pool_id)
    now = util.now() if t is None else float(t)
    sessions_ok = bool(body.get("sessions_ok", True))
    from .colab_pool.schedule import session_born_at
    from .colab_pool.model import valid_endpoint
    raw_sessions = body.get("sessions")
    sessions: list[dict[str, Any]] = []
    has_ambiguous = bool(body.get("sessions_ambiguous", False))
    if isinstance(raw_sessions, list):
        for item in raw_sessions[:64]:
            if not isinstance(item, Mapping):
                continue
            sname = str(item.get("name") or "").strip()
            if not sname or (item.get("endpoint") and not valid_endpoint(item["endpoint"])):
                continue
            sessions.append({
                "name": sname[:80],
                "born_at": session_born_at(item, now),
                "endpoint": str(item.get("endpoint") or "")[:120],
                "accel": str(item.get("accel") or ("UNKNOWN" if sname == "?" else "CPU"))[:32],
                "high_mem": bool(item.get("high_mem")),
                "variant": str(item.get("variant") or "")[:32],
                "status": str(item.get("status") or "ACTIVE")[:32],
                "managed": bool(item.get("managed")),
                "origin_op_id": str(item.get("origin_op_id") or "")[:80] or None,
                "attempt_id": str(item.get("attempt_id") or "")[:80] or None,
                "lease_gen": item.get("lease_gen") if type(item.get("lease_gen")) is int else None,
                "local_busy": item.get("local_busy") if isinstance(item.get("local_busy"), bool) else None,
                "local_launch_op_id": str(item.get("local_launch_op_id") or "")[:80] or None,
                "guard_state": str(item.get("guard_state") or "")[:20],
                "adopted": bool(item.get("adopted")),
                "host_id": str(item.get("host_id") or "")[:64] or None,
                "instance_id": str(item.get("instance_id") or "")[:64] or None,
                "remote_pid": int(item["remote_pid"]) if isinstance(item.get("remote_pid"), int) and not isinstance(item.get("remote_pid"), bool) and item["remote_pid"] > 1 else None,
            })
    from .colab_pool.model import _sessions_snapshot_trustworthy, unnamed_session_count, _provider_row, _norm_colab_grab
    count = 0
    grab = None
    if sessions_ok and sessions:
        from . import store
        with store.colab_read_conn() as conn:
            row = _provider_row(conn, pid) if conn is not None else None
            if row:
                grab = _norm_colab_grab(json.loads(row[0]).get("grab"))
        count = unnamed_session_count(sessions, grab["warm_cards"] if grab else {})
    complete, _ = _sessions_snapshot_trustworthy(
        sessions_ok, sessions, ambiguous=has_ambiguous, grab=grab, inflight=body.get("inflight_ops", []))
    complete = bool(complete and isinstance(raw_sessions, list) and len(raw_sessions) == len(sessions)
                    and body.get("sessions_complete", True) is True)
    has_ambiguous |= sessions_ok and not complete
    capabilities = _sharing.capabilities(body)
    if capabilities["drive_public_ready"] and not _sharing.public_root_matches(pid, body.get("public_binding")):
        capabilities.update(drive_public_ready=False, drive_public_code="binding_conflict")
    path = _provider_state_file(pid)
    with _provider_state_lock(path):
        return _commit_provider_heartbeat(path, pid, provider_id, now, body, sessions, sessions_ok,
                                          complete, has_ambiguous, count, capabilities)


def _heartbeat_times(prev, now, valid, reconciled, frozen):
    """去重后按看板接收时间计时，连续失败沿用首轮起点。"""
    # 旧记录从下一次有效未对账心跳起算。存量状态和可恢复备份全量写回后可删缺键回退。
    since = prev.get("unreconciled_since")
    if reconciled:
        since = None
    elif valid and since is None:
        since = now
    return {
        "offline_latched": frozen and not reconciled,
        "last_valid_heartbeat_at": now if valid else prev.get("last_valid_heartbeat_at", prev.get("last_seen")),
        "last_reconciled_at": now if reconciled else prev.get("last_reconciled_at"),
        "unreconciled_since": since,
    }


def _commit_provider_heartbeat(st_path, pid, provider_id, now, body, sessions, sessions_ok,
                               complete, has_ambiguous, count, capabilities):
    """在单池锁内复核水位并替换文件。清单和目录绑定已在锁外核对。"""
    epoch = provider_epoch(pid, provider_id, body)
    if epoch is None:
        return {"stale_sample": True}
    prev = load_json_strict(st_path, {})
    previous_epoch = int(prev.get("provider_epoch") or 0)
    if epoch < previous_epoch:
        return {"stale_sample": True}
    if epoch > previous_epoch:
        prev = {}
    prev_seq = int(prev.get("snapshot_seq") or 0)
    prev_seen_raw = prev.get("seen_samples")
    seen_samples = [str(x) for x in prev_seen_raw[-_PROVIDER_SEEN_SAMPLES_MAX:]] if isinstance(prev_seen_raw, list) else []
    raw_sid = str(body.get("sample_id") or "").strip()[:80]
    sample_key = f"{provider_id}:{raw_sid}" if raw_sid else ""
    from .colab_pool.model import _norm_provider_baseline
    sample = _norm_provider_baseline(body)
    raw_boot = sample["boot_id"]
    sample_seq = sample["sample_seq"] or None
    obs_at = sample["observed_at"] or None
    has_sample_identity = bool(raw_sid and obs_at is not None)
    prev_obs = float(prev.get("observed_at") or 0.0)
    same_prov = prev.get("provider_id") == str(provider_id)
    prev_boot = prev.get("boot_id") if same_prov else None
    same_boot_or_legacy = same_prov and (not raw_boot or not prev_boot or raw_boot == prev_boot)
    prev_cseq = int(prev.get("sample_seq") or 0) if same_boot_or_legacy else 0
    retired = prev.get("retired_boots", []) if same_prov else []
    duplicate_sample = bool(sample_key and sample_key in seen_samples)
    stale_sample = bool(
        raw_boot in retired
        or (same_prov and prev.get("sample_seq") and not has_sample_identity)
        or (same_boot_or_legacy and (
            (sample_seq is not None and sample_seq <= prev_cseq)
            or (obs_at is not None and obs_at < prev_obs)
        ))
    )
    last_seen = max(float(prev.get("last_seen") or 0.0), round(now, 3))
    if duplicate_sample or stale_sample:
        # 旧记录只有 last_seen，先固化有效心跳，避免迟到样本把离线实例续成在线。
        prev.setdefault("last_valid_heartbeat_at", prev.get("last_seen"))
        prev["last_seen"] = last_seen
        save_json(st_path, prev)
        return {**prev, "duplicate_sample": duplicate_sample, "stale_sample": stale_sample}

    if prev_boot and raw_boot and raw_boot != prev_boot and has_sample_identity:
        retired = (retired + [prev_boot])[-_PROVIDER_SEEN_SAMPLES_MAX:]
    raw_inflight = body.get("inflight_ops")
    inflight_ops = [str(x)[:80] for x in raw_inflight[:32]] if isinstance(raw_inflight, list) else []
    control_gen = body.get("control_gen")
    gen_val = int(control_gen) if type(control_gen) is int and control_gen >= 0 else 0
    from .colab_pool.guard import merge_stats_health, provider_health, session_list_failure
    old_health = provider_health(prev, now=now)
    # 旧端完整清单仅维持在线，不能解除已记录的核对阻塞。旧供给端退出后可删。
    legacy_ready = (
        complete and body.get("reconciled") is True and not old_health.offline_frozen
        and prev.get("unreconciled_since") is None
        and not any(k in body for k in ("guard_version", "sessions_complete", "sample_id", "sample_seq", "observed_at"))
    )
    valid_heartbeat = has_sample_identity or legacy_ready
    host_reconciled = bool(body.get("reconciled", True))
    reconciled = valid_heartbeat and complete and host_reconciled
    # 未完成对账或无法复核序号时，只能补充在途操作，不能凭空列表冲掉旧记录。
    if same_prov and (not reconciled or not has_sample_identity or (prev_cseq and sample_seq is None)):
        inflight_ops = list(dict.fromkeys([*prev.get("inflight_ops", []), *inflight_ops]))[:32]
    if has_sample_identity:
        seen_samples = (seen_samples + [sample_key])[-_PROVIDER_SEEN_SAMPLES_MAX:]
    if sessions_ok and has_sample_identity:
        snap_seq = prev_seq + 1
    else:
        snap_seq = prev_seq
    eff_sessions = sessions if sessions_ok and valid_heartbeat else prev.get("sessions", [])
    # 列表失败也有采样身份。无序号时仍须挡住更早的成功样本，快照序号只在列表成功时推进。
    if has_sample_identity and obs_at is not None:
        eff_obs: float | None = round(max(prev_obs, obs_at) if same_boot_or_legacy else obs_at, 6)
    elif same_boot_or_legacy and prev_obs > 0.0:
        eff_obs = round(prev_obs, 6)
    else:
        eff_obs = None
    eff_sseq = max(prev_cseq, sample_seq) if (has_sample_identity and sample_seq is not None) else prev_cseq
    from . import colab_cli as CC
    sessions_error = CC.failure_summary(str(body.get("sessions_error") or ""), command="sessions") if not sessions_ok else None
    if "colab_cli" in body:
        colab_cli_info = CC.normalize_colab_cli_info(body.get("colab_cli"))
    elif same_boot_or_legacy:
        colab_cli_info = CC.normalize_colab_cli_info(prev.get("colab_cli"))
    else:
        colab_cli_info = None
    rec: dict[str, Any] = {
        "pool_id": pid,
        "provider_id": str(provider_id),
        "provider_epoch": epoch,
        "boot_id": raw_boot or prev_boot,
        "retired_boots": retired,
        "last_seen": last_seen,
        "observed_at": eff_obs,
        "snapshot_seq": snap_seq,
        "sample_seq": eff_sseq,
        "sample_id": raw_sid or None,
        "sample_key": sample_key or None,
        "has_sample_identity": has_sample_identity,
        "duplicate_sample": False,
        "stale_sample": False,
        "seen_samples": seen_samples,
        "version": str(body.get("version") or "")[:40] or None,
        "colab_cli": colab_cli_info,
        "stats_health": merge_stats_health(prev.get("stats_health") if same_boot_or_legacy else None,
                                           body.get("stats_health") if valid_heartbeat else None, now=now),
        "os": str(body.get("os") or "")[:40] or None,
        "host_label": str(body.get("host_label") or "")[:80] or None,
        "reconciled": reconciled,
        "sessions_complete": complete,
        **_heartbeat_times(prev, now, valid_heartbeat, reconciled, old_health.offline_frozen),
        "guard_version": 1 if body.get("guard_version") == 1 else 0,
        "isolation_protocol": int(type(body.get("isolation_protocol")) is int and body["isolation_protocol"] == 1),
        "prepare_cancel_protocol": 2 if type(body.get("prepare_cancel_protocol")) is int and body["prepare_cancel_protocol"] == 2 else 0,
        "recovery_cancel_protocol": int(type(body.get("recovery_cancel_protocol")) is int and body["recovery_cancel_protocol"] == 1),
        "recovery_gen": body.get("recovery_gen") if type(body.get("recovery_gen")) is int else 0,
        "control_gen": gen_val,
        **capabilities,
        "drive_available": bool(body.get("drive_available")),
        "inflight_ops": inflight_ops,
        "sessions_ok": sessions_ok,
        "sessions_ambiguous": has_ambiguous,
        "unnamed_session_count": count,
        "sessions_error": sessions_error,
        **session_list_failure(prev, old_health, same_process=bool(same_prov and raw_boot and raw_boot == prev_boot),
                               sessions_ok=sessions_ok, error=sessions_error),
        "sessions": eff_sessions,
    }
    st_path.parent.mkdir(parents=True, exist_ok=True)
    save_json(st_path, rec)
    return rec


def provider_record_usage(pid, provider_id, body, *, now, sampled_at, ok):
    """与心跳在同一池锁内提交手动结果，不推进通信或对账水位。"""
    from .colab_pool.guard import merge_stats_health, stats_sample
    LS.need("更新手动 CU 统计状态")
    path = _provider_state_file(pid)
    with _provider_state_lock(path):
        state = load_json_strict(path, {})
        epoch = provider_epoch(pid, provider_id, body)
        if epoch is None or epoch != state.get("provider_epoch") or provider_id != state.get("provider_id"):
            return
        boot = body.get("provider_boot_id")
        if boot and boot != state.get("boot_id"):
            return
        previous = state.get("stats_health") or {}
        sample = stats_sample(previous.get("usage"), sampled_at, ok=ok, kind=body.get("error_kind"))
        merged = merge_stats_health(previous, {"usage": sample}, now=now)
        if merged != previous:
            state["stats_health"] = merged
            save_json(path, state)


def provider_status(pool_id: str, *, t: float | None = None, strict_read: bool = False) -> dict[str, Any]:
    """读取 Colab 池供给侧状态（在线判定、最近心跳、单调快照序号、上报会话列表与脱敏令牌摘要）。"""
    pid, _ = _norm_provider_pool_id(pool_id)
    now = util.now() if t is None else float(t)
    st_path = _provider_state_file(pid)
    if strict_read and st_path.exists():
        raw = json.loads(st_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Provider 状态文件格式损坏：{st_path.name}")
    else:
        raw = load_json(st_path, None)
    tok = provider_token_info(pid)
    if isinstance(raw, dict) and tok and (raw.get("provider_id") != tok["provider_id"]
                                         or raw.get("provider_epoch", 0) != tok["provider_epoch"]):
        raw = None
    if not isinstance(raw, dict):
        return {
            "pool_id": pid,
            "online": False,
            "configured": tok is not None,
            "token": tok,
            "provider_epoch": tok["provider_epoch"] if tok else 0,
            "last_seen": None,
            "observed_at": None,
            "snapshot_seq": 0,
            "sample_seq": 0,
            "boot_id": None,
            "sample_id": None,
            "sample_key": None,
            "has_sample_identity": False,
            "reconciled": False,
            "unreconciled_since": None,
            "control_gen": 0,
            "colab_cli": None,
            "stats_health": None,
            **_sharing.capabilities({}, connected=False),
            "drive_available": False,
            "inflight_ops": [],
            "sessions_ok": False,
            "sessions_ambiguous": False,
            "sessions": [],
        }
    last_seen = raw.get("last_seen")
    from . import colab_cli as CC
    from .colab_pool.guard import provider_health, stats_health_view
    health = provider_health({**raw, "configured": tok is not None}, now=now)
    online = health.online
    return {
        "pool_id": pid,
        "online": bool(online),
        "configured": tok is not None,
        "token": tok,
        "provider_id": raw.get("provider_id"),
        "provider_epoch": int(raw.get("provider_epoch") or 0),
        "last_seen": last_seen,
        "observed_at": raw.get("observed_at"),
        "snapshot_seq": int(raw.get("snapshot_seq") or 0),
        "sample_seq": int(raw.get("sample_seq") or 0),
        "boot_id": raw.get("boot_id"),
        "sample_id": raw.get("sample_id"),
        "sample_key": raw.get("sample_key"),
        "seen_samples": list(raw.get("seen_samples") or []),
        "retired_boots": list(raw.get("retired_boots") or []),
        "has_sample_identity": bool(raw.get("has_sample_identity")),
        "age_s": round(health.age_s, 1) if health.age_s is not None else None,
        "version": raw.get("version"),
        "colab_cli": CC.normalize_colab_cli_info(raw.get("colab_cli")),
        "stats_health": stats_health_view(raw.get("stats_health"), now=now),
        "os": raw.get("os"),
        "host_label": raw.get("host_label"),
        "reconciled": health.reconciled,
        "provider_frozen": health.offline_frozen,
        "reconcile_failed": health.reconcile_failed,
        "unreconciled_since": raw.get("unreconciled_since"),
        "last_valid_heartbeat_at": raw.get("last_valid_heartbeat_at", last_seen),
        **{k: raw.get(k) for k in ("last_reconciled_at", "offline_latched", "guard_version", "isolation_protocol", "recovery_gen", "sessions_complete", "prepare_cancel_protocol", "recovery_cancel_protocol")},
        "control_gen": int(raw.get("control_gen") or 0),
        **_sharing.capabilities(raw),
        "drive_available": bool(raw.get("drive_available")),
        "inflight_ops": list(raw.get("inflight_ops") or []),
        "session_list_fail_streak": raw.get("session_list_fail_streak", 0),
        "quiet_session_failure": health.quiet_session_failure,
        "sessions_ok": bool(raw.get("sessions_ok", True)),
        "sessions_ambiguous": bool(raw.get("sessions_ambiguous", False)),
        "unnamed_session_count": raw.get("unnamed_session_count", 0),
        "sessions_error": CC.failure_summary(str(raw["sessions_error"])) if raw.get("sessions_error") else None,
        "sessions": list(raw.get("sessions") or []),
    }


def provider_online(pool_id: str, *, t: float | None = None) -> bool:
    """判断指定 Colab 池的供给侧本机守护当前是否在线且已对账。"""
    st = provider_status(pool_id, t=t)
    return bool(st["online"] and st["reconciled"])
