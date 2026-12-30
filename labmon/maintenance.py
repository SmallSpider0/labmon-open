"""内网管理员单次代操作。预览只保存在本进程，操作意图与结果共用看板数据库。"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

from . import caps, config as CF, i18n, joint, lease, link, pool, projects, queuectl as QC
from . import records, service, state, store, users, util, waits, workerctl
from .cli_contract import MAINTENANCE_ID as ID, validate_reason
from .worker import ops, pure, queue

TTL = 120
MAX_BYTES = 8192
ACTIONS = frozenset({"retry", "kill"})
PREVIEW = {"action", "project", "host", "root", "jobs", "job"}
SUBMIT = {"preview_id", "operation_id", "confirmed", "reason"}
RESERVED = SUBMIT | {"as_maintainer", "admin_reason", "confirm_maintenance", "maintenance",
                     "as-maintainer", "admin-reason", "confirm-maintenance", "owner_uid", "directory_account",
                     "actor", "owner", "failure_version", "joint_state", "active_pools", "maintenance_retry",
                     "maintenance_kill", "action", "actual_host", "instance", "kill_version", "dedup",
                     "pid", "t0", "attempt", "joint", "generation"}
_AUDIT_ERRORS = (sqlite3.Error, OSError, RuntimeError, ValueError, CF.ConfigError)
_STALE = "预览已失效，请重新核对"


@dataclass(frozen=True)
class MaintenanceContext:
    actor: str
    session: str
    project: str
    owner: str
    owner_uid: str
    host: str
    root: str
    jobs: str
    job: str
    action: str
    requeue: bool

    @property
    def directory_account(self) -> str:
        return self.owner


@dataclass(frozen=True)
class _Preview:
    context: MaintenanceContext
    binding: str
    version: str
    instance: dict | None
    expires: float


_previews: OrderedDict[str, _Preview] = OrderedDict()
_lock = threading.Lock()


def _digest(*values: object) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _session(who: users.Ident) -> str:
    return _digest(who.name, who.via, who.key, users.current_uid(who.name), lease.ident(), lease._load().get("since"))


def _authorize(who: users.Ident) -> None:
    users.recheck(who, "admin", admin=True)
    lease.need("运维代操作")


def _owner(project: str, who: users.Ident) -> tuple[str, str]:
    if not projects.ID_RE.fullmatch(project) or project not in projects.project_ids():
        raise users.Denied(404, "项目不存在或已归档")
    owner = users.owner_of(project)
    uid = users.current_uid(owner)
    if not owner or owner == who.name or not uid:
        raise users.Denied(403, "仅限有明确原主人的他人项目")
    return owner, uid


def _public(who: users.Ident, h: dict, pm: dict, action: str) -> bool:
    c = caps.host_caps(h, pool_map=pm)
    return (caps.supports(c, "maintenance_" + action)[0] and users.can_manage_host(who, h)
            and (not c.pool or not pm[c.pool].get("owner")))


def _resources(ctx: MaintenanceContext, who: users.Ident, target: dict, snap: dict) -> dict:
    pm = CF.pools()
    hosts = {h["id"]: h for h in CF.active_hosts()}
    entries = {h["id"]: h for h in snap.get("hosts") or []}
    src = pure.source_of(ctx.host)
    home = str(target.get("home") or (hosts.get(ctx.host) or {}).get("worker_home") or "").rstrip("/")
    if not home or src != target.get("shared"):
        raise users.Denied(403, "无法核实登记来源")
    grant = {}
    active = None
    if target.get("joint"):
        grant = joint.maintenance_grant(target, snap, ctx.owner_uid)
        ids = pool.shared_consumer_view(pure.DOMAIN, ctx.project, entries, pool_map=pm, hosts=list(hosts.values()),
                                        include_returned=False, joint=target["joint"])[0]
        if set(ids) != set(grant["entry"]["hosts"]):
            raise users.Denied(409, "联合授权主机已变化")
    else:
        if projects.check_compute_target(ctx.project, ctx.host, snap=snap):
            raise users.Denied(403, "目标不在原主人可用算力范围内")
        if src:
            ids = pool.shared_consumers(src, ctx.project, entries, regs=snap.get("regs"), pool_map=pm, hosts=list(hosts.values()))
            if src == pure.DOMAIN:
                active = {h["id"] for h in pool.domain_hosts(ctx.project, home=home)}
            elif src not in pm or pm[src].get("owner") or not pm[src]["active_hosts"]:
                raise users.Denied(403, "仅限在用的实验室公共池")
            else:
                active = set(pm[src]["active_hosts"])
            ids = sorted(set(ids) | active)
        else:
            if pool.exclusive_pool(ctx.host, pm):
                raise users.Denied(403, "请使用公共池入口")
            ids = [ctx.host]
    if not ids or any(h not in hosts or not _public(who, hosts[h], pm, ctx.action)
                      or hosts[h]["worker_home"].rstrip("/") != home for h in ids):
        raise users.Denied(403, "清单存在未授权的认领来源")
    if ctx.action == "kill" and active is not None:
        ids = sorted(active)
    cands = workerctl.via_candidates(ctx.host, home, who=who, snap=snap)
    via = next((h["id"] for h in cands if h["id"] in ids and _public(who, h, pm, ctx.action)), None)
    if not via:
        raise users.Denied(403, "没有合格的公共代办机")
    spec: dict = dict(version=ops.MAINTENANCE_VERSION, holder=lease.ident(), host=ctx.host, home=home,
                via=via, consumers=sorted(ids), file=queue.qslug(ctx.root, ctx.jobs) + ".json", **grant)
    if grant:
        projections = joint.projections().get((CF.home_key(hosts[via]), via), ())
        spec["grant"] = next((g for g in projections if g["joint"] == target["joint_id"]), None)
        if not spec["grant"] or spec["grant"]["generation"] != grant["generation"]:
            raise users.Denied(409, "联合授权已变化")
    return spec


def _prepare(ctx: MaintenanceContext, who: users.Ident) -> tuple[dict, dict, dict, str]:
    snap = state.snapshot()
    target = QC._resolve_reg(who, ctx.project, ctx.host, ctx.jobs, root=ctx.root, snap=snap,
                             directory_account=ctx.directory_account)
    if (target["root"], target["jobs"]) != (ctx.root, ctx.jobs):
        raise users.Denied(409, "请使用登记的规范清单路径")
    spec = _resources(ctx, who, target, snap)
    home = spec["home"]
    disk = joint._index().get(home, {})
    if pure.list_key(ctx.root, ctx.jobs) in disk.get("registering", {}):
        raise users.Denied(409, "清单正在登记")
    for group in joint.reg_rows(snap):
        if target["standalone"] or group.get("standalone"):
            if group.get("host") != ctx.host:
                continue
        elif str(group.get("home") or "").rstrip("/") != home:
            continue
        for reg in group.get("queues") or []:
            if pure.same_list(reg, ctx.root, ctx.jobs) and (
                    group["host"] != ctx.host or reg.get("project") != ctx.project or reg.get("joint") != target.get("joint")):
                raise users.Denied(409, "清单登记有歧义")
    binding = _digest(target, spec, QC.job_limits(ctx.project, target, snap), pure.file_sig(CF.hosts_file()), pure.file_sig(projects.root() / ctx.project / "meta.json"),
                      pure.file_sig(projects.cfg_file(ctx.project)))
    return snap, target, spec, binding


def preview(who: users.Ident, body: dict) -> dict:
    fields = PREVIEW | {"requeue"} if body.get("action") == "kill" and "requeue" in body else PREVIEW
    if (body.keys() != fields or type(body.get("requeue", False)) is not bool
            or not all(isinstance(body[k], str) and body[k].strip() and body[k].isprintable() for k in PREVIEW)
            or body["action"] not in ACTIONS):
        raise users.Denied(400, "请明确指定动作、项目、入口、目录、清单和单个任务")
    root, jobs = QC.check_queue_path(body["root"], body["jobs"])
    job = QC.validate_job_name(body["job"])
    with CF.HOSTS_LOCK, projects._reg_locked():
        _authorize(who)
        owner, uid = _owner(body["project"], who)
        ctx = MaintenanceContext(who.name, _session(who), body["project"], owner, uid, body["host"], root, jobs, job,
                                 action=body["action"], requeue=body.get("requeue", False))
        snap, target, spec, binding = _prepare(ctx, who)
    instance = None
    details = dict(root=root, queue=jobs)
    if ctx.action == "kill":
        reply = QC.kill_job(who, ctx.project, ctx.host, job, root=root, requeue=ctx.requeue, snap=snap,
                            maintenance=dict(spec, phase="preview", **QC._queue_path_spec(target)))
        instance = reply["instance"]
        version = reply["version"]
        details = dict(instance, requeue=ctx.requeue)
        effect = "maintenance_kill_requeue" if ctx.requeue else "maintenance_kill"
    else:
        reply = QC.retry_registered(who, ctx.project, target, [job], snap, maintenance=dict(spec, phase="preview"))
        version = reply.get("failure_version")
        if not isinstance(version, str) or not re.fullmatch("[a-f0-9]{64}", version):
            raise users.Denied(409, "远端未确认失败代次")
        effect = "maintenance_effect"
    _authorize(who)
    preview_id = secrets.token_hex(16)
    with _lock:
        _previews[preview_id] = _Preview(ctx, binding, version, instance, util.now() + TTL)
        while len(_previews) > 256:
            _previews.popitem(last=False)
    joint_state = spec.get("joint_state")
    return dict(ok=True, preview_id=preview_id, expires_in=TTL, action=ctx.action, project=ctx.project, actor=ctx.actor,
                owner=owner, host=ctx.host, job=job, status="running" if instance else "failed", eligible=True,
                **details,
                joint_state=joint_state, active_pools=spec.get("active_pools", []),
                joint_hint=i18n.t("cli.maintenance_reduced", who.lang) if joint_state == "reduced" else "",
                effect=i18n.t("cli." + effect, who.lang))


def _validate(body: dict) -> str:
    reason = body.get("reason")
    if (body.keys() != SUBMIT or body.get("confirmed") is not True
            or any(not isinstance(body[k], str) or not re.fullmatch(ID, body[k]) for k in ("operation_id", "preview_id"))):
        raise users.Denied(400, "请提供预览编号、操作编号、原因并明确确认")
    return validate_reason(reason)


def _load(oid: str) -> dict | None:
    try:
        rows = store.maintenance_rows(operation_id=oid)
    except _AUDIT_ERRORS as exc:
        raise users.Denied(503, "运维审计不可用") from exc
    return rows[0] if rows else None


def _result(row: dict) -> dict:
    data = {k: row[k] for k in (*records.MAINTENANCE_FIELDS, "host", "t", "notification", "wake", "ok", "maybe",
                                "error", "state_id", "retry_seq", "retried", "audit_warning", "state_warning")
            if k in row and k != "owner_uid"}
    if row["result"] == "in_progress":
        data.update(error_code="in_progress", error="操作正在执行，请稍后查单")
    elif row["result"] == "rejected":
        data["error_code"] = row.get("error_code", "stale_preview" if row["code"] == 409 else "rejected")
    return data


def _refusal(oid: str, code: int, error_code: str, msg: str) -> tuple[int, dict]:
    return code, {"operation_id": oid, "error_code": error_code, "error": msg, "ok": False, "maybe": False, "result": "rejected"}


def status(who: users.Ident, oid: str) -> dict:
    _authorize(who)
    row = _load(oid)
    if not row:
        raise users.Denied(404, "没有这条操作记录")
    data = _result(row)
    if "error" in data:
        data["error"] = i18n.error_text(data["error"], who.lang)
    return data


def _complete(row: dict, result: str) -> None:
    success = "kill_requested" if row["action"] == "kill" else "queued"
    row.update(result=result, ok=result == "succeeded", maybe=result == "unknown",
               after={"succeeded": success, "unknown": "unknown", "rejected": "unchanged"}[result])
    if result == "rejected" or row.get("dedup"):
        row.update(notification="skipped", wake="skipped")
    elif result == "unknown":
        row.update(code=502, error=link.KILL_UNCERTAIN if row["action"] == "kill" else "重跑结果不明，请先核对任务和输出，勿重复提交")
    try:
        if not store.save_maintenance(row, events=[records.maintenance_event(row)]):
            row["audit_warning"] = "结果已另行登记，请查操作状态"
    except _AUDIT_ERRORS:
        row["audit_warning"] = "结果未能写回，请保留操作编号和回执，勿重复提交"


def _deliver(row: dict, wake: Callable[[str], None] | None = None) -> None:
    if row["result"] == "rejected" or row.get("dedup") or not lease.primary():
        return
    pid, owner, uid = row["project"], row["owner"], row["owner_uid"]
    msg = records.maintenance_event(row)["msg"]
    row["attempts"] = row.get("attempts", 0) + 1
    try:
        if users.owner_of(pid) != owner or users.current_uid(owner) != uid:
            row["wake"] = "skipped"
        elif row["wake"] != "sent":
            records.tell(pid, "maintenance", msg, quiet=False, key=f"page:maintenance:{row['operation_id']}", owner_uid=uid)
            row["wake"] = "sent"
    except _AUDIT_ERRORS:
        row["wake"] = "failed"
    if wake:
        wake(pid)
    if users.owner_of(pid) != owner or users.current_uid(owner) != uid:
        row["notification"] = "skipped"
    elif row["notification"] in ("pending", "failed"):
        receipt = {"owner_uid": uid, "project": pid, "delivery_result": "suppressed"}
        try:
            service.notify([msg], to=[owner], cat="project_alert", maintenance=receipt,
                           severity="info" if row["result"] == "succeeded" else "warn")
            row["notification"] = receipt["delivery_result"]
        except Exception:
            row["notification"] = "failed"
    if row.pop("audit_warning", None):
        # 上次终态事务失败。投递状态不得单独结单，否则会漏记项目事件。
        _complete(row, row["result"])
    else:
        try:
            if not store.save_maintenance(row):
                row["audit_warning"] = "结果已另行登记，请查操作状态"
        except _AUDIT_ERRORS:
            row["audit_warning"] = "通知状态未能写回，请核对操作记录"


def recover() -> None:
    """主节点重启或投递失败后只补事件与通知，绝不重发清单请求。"""
    if not lease.primary():
        return
    try:
        for row in store.maintenance_rows(before=util.now() - TTL):
            if row["result"] == "in_progress":
                _complete(row, "unknown")
            if not row.get("audit_warning"):
                _deliver(row)
    except _AUDIT_ERRORS:
        service.log("运维代操作回执待核对")


def _commit(row: dict, p: _Preview, who: users.Ident) -> dict | None:
    ctx = p.context
    try:
        if _owner(ctx.project, who) != (ctx.owner, ctx.owner_uid):
            raise users.Denied(409, _STALE)
        snap, target, spec, binding = _prepare(ctx, who)
        _authorize(who)
        if p.binding != binding or p.expires <= util.now() or ctx.session != _session(who):
            raise users.Denied(409, _STALE)
    except (users.Denied, QC.QueueError, CF.ConfigError, OSError):
        row.update(code=409, error=_STALE)
        _complete(row, "rejected")
        return None
    try:
        m = dict(spec, phase=ctx.action, operation_id=row["operation_id"])
        if ctx.action == "kill":
            reply = QC.kill_job(who, ctx.project, ctx.host, ctx.job, root=ctx.root, requeue=ctx.requeue, snap=snap,
                                maintenance=dict(m, **QC._queue_path_spec(target), instance=p.instance, kill_version=p.version))
            row.update(dedup=reply["dedup"], code=200)
        else:
            reply = QC.retry_registered(who, ctx.project, target, [ctx.job], snap,
                                        maintenance=dict(m, failure_version=p.version))
            row.update(retried=reply["retried"], retry_seq=reply["retry_seq"], state_id=reply["state_id"], code=200)
    except (QC.QueueError, users.Denied, CF.ConfigError) as exc:
        if isinstance(exc, QC.QueueError) and exc.maybe:
            _complete(row, "unknown")
        else:
            code = getattr(exc, "code", 409)
            row.update(code=code, error=_STALE if code == 409 else "未执行，请重新核对权限、清单和任务状态")
            if ctx.action == "kill" and code == 409 and str(exc) == ops.KILL_PENDING:
                row.update(error_code="kill_pending", error=ops.KILL_PENDING)
            _complete(row, "rejected")
        return None
    except Exception:
        _complete(row, "unknown")
        return None
    _complete(row, "succeeded")
    return dict(reply, host=ctx.host, root=ctx.root, jobs=ctx.jobs, project=ctx.project)


def _fingerprint(identity: tuple, action: str, requeue: bool) -> str:
    # 既有重跑记录沿用原摘要。跨动作另核持久化的 action。
    return _digest(*identity, action, requeue) if action == "kill" else _digest(*identity)


def execute(who: users.Ident, body: dict, wake: Callable[[str], None], *, action: str) -> tuple[int, dict]:
    reason = _validate(body)
    oid, preview_id = body["operation_id"], body["preview_id"]
    with CF.HOSTS_LOCK, projects._reg_locked():
        _authorize(who)
        identity = (who.name, users.current_uid(who.name), preview_id, reason)
        try:
            old = _load(oid)
        except users.Denied as exc:
            return _refusal(oid, exc.code, "audit_unavailable", exc.msg)
        if old:
            if old["action"] != action or old["fingerprint"] != _fingerprint(identity, action, old.get("requeue", False)):
                return _refusal(oid, 409, "operation_conflict", "操作编号已用于其他请求")
            return old["code"], _result(old)
        with _lock:
            p = _previews.get(preview_id)
        if not p or p.context.action != action or p.context.session != _session(who) or p.expires <= util.now():
            return _refusal(oid, 409, "stale_preview", _STALE)
        ctx = p.context
        fingerprint = _fingerprint(identity, action, ctx.requeue)
        row: dict = dict(operation_id=oid, fingerprint=fingerprint, actor=ctx.actor, owner=ctx.owner, owner_uid=ctx.owner_uid,
                   project=ctx.project, host=ctx.host, queue=ctx.jobs, job=ctx.job, action=ctx.action, reason=reason,
                   binding=p.binding, result="in_progress", notification="pending", wake="pending",
                   before="running" if p.instance else "failed", after="unknown", t=util.now(), code=409, ok=False, maybe=True)
        if p.instance:
            row.update(actual_host=p.instance["actual_host"], requeue=ctx.requeue)
        else:
            row.update(failure=p.version)
        try:
            if not store.save_maintenance(row, reserve=True):
                return _refusal(oid, 409, "operation_conflict", "操作已登记，请查操作状态")
        except _AUDIT_ERRORS:
            return _refusal(oid, 503, "audit_unavailable", "运维审计不可用，未执行")
        with _lock:
            _previews.pop(preview_id, None)
        result = _commit(row, p, who)
    if result and action == "retry":
        try:
            waits.reset_retried(projects.out_dir(ctx.project), result)
        except _AUDIT_ERRORS:
            row["state_warning"] = "重跑已生效，告警记录未能更新"
    if row["result"] != "rejected":
        _deliver(row, wake)
    return row["code"], _result(row)
