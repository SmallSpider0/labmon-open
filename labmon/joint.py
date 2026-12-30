"""联合登记与授权提交。待确认身份仅供重试，认领以共享盘为准。"""
from __future__ import annotations

import json
import shlex
import subprocess
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Iterator

from . import caps as CP
from . import config as CF
from . import lan as L
from . import lease as LS
from . import pool as PO
from . import projects as PJ
from . import state as ST
from . import users as U
from . import util
from . import workerctl as W
from .worker import pure as WP


def index_file() -> Path:
    return ST.state_dir() / "joint.json"


def _index() -> dict:
    try:
        return ST.load_json_strict(index_file(), {})
    except (ValueError, OSError) as exc:
        raise CF.ConfigError("无法核实联合登记索引，授权未同步") from exc


def _save(index: dict) -> None:
    ST.save_json(index_file(), index)


class _Rejected(CF.ConfigError):
    """远端明确拒绝，未写入登记。"""


class MissingRoot(_Rejected):
    """新建清单时项目目录不存在。"""


def _exchange(home: str, req: dict, *, snap: dict | None = None) -> dict:
    """使用盘上已部署的登记程序。旧代办不认识协议时整次失败。"""
    LS.need("同步联合授权")
    cands = W.via_candidates(WP.DOMAIN, home, snap=snap)
    script = LS._REMOTE_LOCK + """
if not valid:
    sys.exit(3)
sys.pycache_prefix = os.devnull
from worker import queue
req = json.load(sys.stdin)
if (any(i.get("per_host") is not None for i in req.get("items", [req])) and not hasattr(queue, "_joint_limits") or
        any(i.get("scratch_unsupported") for i in req.get("items", [req])) and not hasattr(queue, "check_scratch") or
        any(i.get("job_limit") for i in req.get("items", [req])) and not hasattr(queue, "check_pending_limits") or
        req["op"] == "batch" and not hasattr(queue, "_joint_batch") or
        req["op"] in ("register", "remove") and not hasattr(queue, "_joint_remove_states")):
    print(json.dumps({"refused": "upgrade"}))
else:
    print(json.dumps(queue.joint_update(req, me, d['renew'] + d['ttl'], clock)))
"""
    args = f"-B -c {shlex.quote(script)} {shlex.quote('./' + LS.FILE)} {shlex.quote(LS.ident())} joint {LS.TTL}"
    payload = json.dumps(req)

    def send(h: dict) -> tuple[int, str]:
        LS.need("同步联合授权")
        cmd = f"cd {CF.shell_path(home)} && LABMON_HOME=$PWD {shlex.quote(h['python'])} {args}"
        return W.ssh(h, cmd, payload, timeout=LS.TIMEOUT, purpose="core")

    # 发布在锁内比对版本，丢回执由 _publish 对齐相邻代次。撤权会增代，批内写入可能只完成一部分。
    replayable = req["op"] == "publish" or (req["op"] == "batch" and all(i["op"] == "preview" for i in req["items"]))
    rc, out = W.ssh_via(cands, send, replayable=replayable)
    if rc:
        raise CF.ConfigError("共享盘未确认联合授权，请核对主租约、登记与目录")
    reply = json.loads(out)
    if not isinstance(reply, dict):
        raise CF.ConfigError("联合授权回执无效")
    if reply.get("refused") == "root":
        raise MissingRoot("清单目录不存在，请核对 --root")
    if reply.get("refused"):
        raise _Rejected({
            "per_host": WP.PER_HOST_UPGRADE,
            "header": "清单 per_host 声明非法或重复",
            "upgrade": "请先让管理员升级共享盘上的 worker，再重试登记或移除",
            "scratch": WP.SCRATCH_UPGRADE,
            "gpu_count": WP.GPU_COUNT_ERROR,
            "scratch_invalid": WP.SCRATCH_INVALID,
            "job_limit": "暂无同时满足硬件与时长的执行池，请核实 est_min 和策略同步状态",
            "model": WP.JOINT_ERRORS["model"],
            "unknown": "未完成任务缺少每卡显存声明，请填写 vram",
            "paused": "请先核实并解除原清单暂停",
            "cycle": "调整并行数后依赖成环或窗口死锁，未登记清单",
            "busy": "清单仍有运行、启动中或待核验任务，请先等任务结束并核对结果",
            "exists": "无法创建清单，请核对项目目录、清单和配套环境文件是否已存在",
            "path": "请核对各池共用的清单、环境和状态目录，勿与其他清单共用状态目录",
        }.get(reply["refused"], "联合登记已变化，请刷新后重试"))
    if req["op"] == "batch":
        if not isinstance(reply.get("items"), list) or len(reply["items"]) != len(req["items"]):
            raise CF.ConfigError("扩池回执不完整")
    elif req["op"] in ("register", "remove"):
        if reply.get("registered") != req["reg"]["joint"]["id"]:
            raise CF.ConfigError("联合登记未确认")
    elif not (reply.get("revision") and type(reply.get("generation")) is int and reply["generation"] > 0
              and reply.get("holder") == LS.ident() and isinstance(reply.get("until"), (int, float))):
        raise CF.ConfigError("联合授权未确认")
    return reply


def worker_caps(snap: dict) -> dict:
    return {str(e.get("id")): (e.get("status") or {}).get("caps") or () for e in snap.get("hosts") or []}


def _protocol_workers(snap: dict, cap: str) -> set[str]:
    """缺少能力回执或只能读到过期状态的主机不能接收受限清单。"""
    return {e["id"] for e in snap.get("hosts") or () if e.get("id") and not (e.get("stale") or e.get("error"))
            and cap in ((e.get("status") or {}).get("caps") or ())}


def per_host_workers(snap: dict) -> set[str]:
    return _protocol_workers(snap, WP.PER_HOST_CAP)


def _owner_key(project: str, *, bind: bool = False) -> list[str | None] | None:
    users = U._read()["users"]
    name = U.owner_of(project, users)
    if not name:
        return [None, None]
    uid = U.account_uid(name) if bind else users[name].get("uid")
    # 旧登记没有账号代次时，不能凭同名或秒级创建时间认领。
    return [name, uid] if uid else None


def last_consumer(pid: str) -> Iterator[dict]:
    for disk in _index().values():
        for g in disk.get("grants", {}).values():
            if set(g["hosts"].values()) == {pid}:
                yield g["reg"]


def _grants(home: str, disk: dict, snap: dict) -> dict:
    from . import queuectl as QC
    pm, hs, caps = CF.pools(), CF.active_hosts(), worker_caps(snap)
    scopes: dict = {}

    def scope(project: str) -> dict:
        if project not in scopes:
            scopes[project] = PJ.compute_scope(project, hosts=hs, pool_map=pm)
        return scopes[project]

    grants = {}
    capable = per_host_workers(snap)
    ready = _protocol_workers(snap, WP.MIGRATE_CAP)
    migratable = {h["id"] for h in hs if h["id"] in ready and
                  CP.supports(CP.host_caps(h, pool_map=pm), "pool_auto_migrate")[0]}
    for rid, item in disk["lists"].items():
        reg = item["reg"]
        owner = _owner_key(reg["project"])
        if owner is None or item.get("next_owner", item["owner"]) != owner:
            continue
        try:
            elig = PO.joint_eligibility(reg["project"], reg["joint"]["pools"], home=home, retired=item["retired"],
                                        hosts=hs, pool_map=pm, caps=caps, scope=scope, root=reg["root"], jobs=reg["jobs"])
            if item.get("requires_per_host"):
                elig["hosts"] = {h: p for h, p in elig["hosts"].items() if h in capable}
            if elig["hosts"]:
                members = elig["hosts"]
                grants[rid] = {"reg": reg, "hosts": members, "fences": elig["fences"]}
                # 同一授权代次中所有消费者都认识重排意图，旧版仍可照常认领、试跑。
                limits = {p: WP.active_limit(pm[p].get("max_job_min")) or 0 for p in set(members.values())}
                if len(limits) > 1 and any(limits.values()) and members.keys() <= migratable:
                    grants[rid]["migration_limits"] = limits
        except (CF.ConfigError, QC.QueueError):
            continue
    return grants


def _publish(index: dict, home: str, snap: dict, *, transfer: str | None = None) -> None:
    disk = index[home]
    if transfer:
        # 换主发布也可能丢回执。先记待核实的账号代次，读权限仍以确认的身份为准。
        owner = _owner_key(transfer, bind=True)
        for item in disk["lists"].values():
            if item["reg"]["project"] == transfer:
                item.pop("next_owner", None)
                if owner and owner[0]:
                    item["next_owner"] = owner
    grants = _grants(home, disk, snap)
    if (not transfer and grants == disk.get("grants") and disk.get("holder") == LS.ident()
            and disk.get("until", 0) > util.now() + LS.TTL / 2):
        return
    # 变更一旦发出，旧回执就可能失效。即使下一轮资格恢复原样，也要核实盘上版本。
    if transfer or (disk.get("until") and grants != disk.get("grants")):
        disk["until"] = 0
        _save(index)
    reply = _exchange(home, dict(op="publish", revision=disk.get("revision"), generation=disk.get("generation", 0),
                                 grants=grants), snap=snap)
    if reply.get("conflict"):
        # 只对齐版本。资格可能再次变化，重新通过盘上校验前不投影。
        disk.update(revision=reply["revision"], generation=reply["generation"], grants={}, until=0)
        _save(index)
        reply = _exchange(home, dict(op="publish", revision=disk["revision"], grants=grants), snap=snap)
    # 只有显式换主且新主人通过盘上围栏校验，才更换登记的读取身份。
    for rid, item in disk["lists"].items():
        if rid in grants:
            item["fences"] = grants[rid]["fences"]
            if "next_owner" in item:
                item["owner"] = item.pop("next_owner")
    disk.update(reply, grants=grants)
    _save(index)


def _entries(disk: dict) -> Iterator[dict]:
    yield from disk["lists"].values()
    yield from disk.get("registering", {}).values()


def _source(snap: dict, home: str, reg: dict, who: U.Ident | None, *, candidate: dict | None = None) -> str | None:
    from . import queuectl as QC
    if candidate:
        # 批内已按盘和规范路径查过唯一归属，远端在登记锁内再次比对原文件代次。
        if (candidate["home"] != home or candidate["project"] != reg["project"]
                or not WP.same_list(candidate, reg["root"], reg["jobs"])):
            raise CF.ConfigError("原登记已变化")
        return WP.shared_key(candidate["host"])
    for x in snap.get("regs") or []:
        if x.get("standalone") or (x.get("home") or "").rstrip("/") != home:
            continue
        for q in x.get("queues") or []:
            if "joint" in q or not WP.same_list(q, reg["root"], reg["jobs"]):
                continue
            hid = x["host"]
            if who:
                U.need_host(who, hid)
            QC._resolve_reg(who, reg["project"], hid, reg["jobs"], root=reg["root"], snap=snap)
            if QC._snap_running_names(snap, reg["root"], reg["jobs"], host=hid, home=home):
                raise CF.ConfigError("清单仍有运行、启动中或待核验任务，请先等任务结束并核对结果")
            return WP.shared_key(hid) if q.get("shared") else hid
    return None


def register(project: str, root: str, jobs: str, pools: str | list[str], *, env_from: str | None = None,
             who: U.Ident | None = None, create: dict | None = None, convert: bool = False,
             stop: str | None = None, par: int | None = None, submission: PO.Submission | None = None,
             batch: dict | None = None, per_host: int | None = None, receipt: dict | None = None) -> dict:
    """只把待确认身份写入索引，环境内容仅在本次请求中发送。"""
    from . import queuectl as QC
    LS.need("登记联合清单")
    # 批量调用者在同一组锁内完成资格检查、准备、提交和按盘发布。
    with CF.HOSTS_LOCK, (nullcontext() if batch else PJ._reg_locked()):
        if who:
            U.need_project(who, project)
        snap = batch["snap"] if batch else ST.snapshot()
        root, jobs = QC.check_queue_path(root, jobs)
        if submission:
            submission.verify(project, who)
            pools = [pc["id"] for pc in submission.configs]
        elig = batch["elig"] if batch else PO.joint_eligibility(project, pools, snap=snap, caps=worker_caps(snap), root=root, jobs=jobs, env_from=env_from)
        if who and not all(PO.may_use_pool(who, pc) for pc in elig["configs"]):
            raise CF.ConfigError("联合范围含未授权或不存在的算力池")
        fences = elig["fences"]
        home = elig["home"].rstrip("/")
        if not batch and U.conflicting_projects(snap, root, jobs, project, host=WP.DOMAIN, home=home, standalone=False):
            raise CF.ConfigError("清单已登记在别的项目名下，请换一份清单")
        index = batch["index"] if batch else _index()
        if any(h != home and any(i["reg"]["project"] == project for i in _entries(d)) for h, d in index.items()):
            raise CF.ConfigError("项目已有联合登记在另一共享盘")
        disk = index.setdefault(home, {"lists": {}})
        if disk.get("pending"):
            raise CF.ConfigError("该盘撤权尚未同步")
        owner = batch["owner"] if batch else _owner_key(project, bind=True)
        key = WP.list_key(root, jobs)
        pending = disk.setdefault("registering", {})
        action = "new" if create else "add"
        limits = {}
        if not batch:
            entries = {e["id"]: e for e in snap.get("hosts") or ()}
            limits = PO.limit_context(project, elig["hosts"], CF.pools(), entries)
            limits.update(PO.scratch_guard(elig["hosts"], entries))
        requested_par = WP.list_par(create["jobs_text"]) if create else par
        requested_limit = WP.list_per_host(create["jobs_text"]) if create else per_host
        ready = bool(elig["hosts"]) and set(elig["hosts"]) <= per_host_workers(snap)
        if requested_limit and not ready:
            raise CF.ConfigError(WP.PER_HOST_UPGRADE)
        item = pending.get(key)
        fresh = item is None
        if item:
            reg = item["reg"]
            if item.get("expansion") or batch:
                raise CF.ConfigError("原登记正在确认，请等下一轮采集")
            if item.get("source") and not convert:
                raise CF.ConfigError("原登记正在转换，请按原操作重试")
            if item.get("action") != action or item.get("par") != requested_par or item.get("per_host") != requested_limit:
                raise CF.ConfigError("登记结果待确认，请按原操作和原并发数 par、per_host 重试")
            if (item["owner"] != owner or reg["project"] != project or reg["joint"]["pools"] != elig["pools"]
                    or (root, jobs) != (reg["root"], reg["jobs"]) or reg.get("stop") != stop):
                raise CF.ConfigError("登记结果待确认，请按原项目和池范围重试")
        else:
            meta = WP.joint_meta({"version": 1, "id": uuid.uuid4().hex, "pools": elig["pools"]})
            reg = dict(root=root, jobs=jobs, project=project, added_t=int(util.now()), joint=meta)
            if stop:
                reg["stop"] = stop
            source = _source(snap, home, reg, who, candidate=batch) if convert else None
            pending[key] = item = dict(reg=reg, owner=owner, source=source, retired=[], action=action, par=requested_par, per_host=requested_limit)
            if batch:
                item.update(expansion=batch["revision"], fences=fences,
                            recovery={k: batch["checks"][k] for k in ("sig", "state", "pause") if k in batch["checks"]})
                return dict(op="register", reg=reg, fences=fences, source=source, **dict(batch["checks"], per_host_ready=ready))
            _save(index)
        try:
            reply = _exchange(home, dict(op="register", reg=reg, fences=fences, env_from=env_from,
                                         create=create, source=item["source"], par=par, per_host=requested_limit, per_host_ready=ready, **limits))
        except L.SshBusyError as exc:
            # 本次没发出，只撤回本轮新建的意图，不能抹掉上轮丢回执的登记。
            if fresh:
                del pending[key]
                _save(index)
            raise CF.ConfigError(str(exc)) from exc
        except _Rejected:
            del pending[key]
            _save(index)
            raise
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            raise CF.ConfigError("登记结果待确认，请按原项目和池范围重试") from exc
        if receipt is not None:
            receipt.update({k: reply.get(k) for k in ("par", "old_par", "per_host", "old_per_host")})
        _finish(index, home, snap, key, fences, reply, who=who)
        try:
            _publish(index, home, snap)
        except L.SshBusyError as exc:
            raise CF.ConfigError(f"清单已登记，授权同步失败。{exc}") from exc
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            raise CF.ConfigError("清单已登记，授权待确认，请稍后查看清单状态") from exc
        return reg


def _finish(index: dict, home: str, snap: dict, key: str, fences: list, reply: dict, *,
            who: U.Ident | None = None, bulk: bool = False) -> dict:
    from . import queuectl as QC
    disk = index[home]
    pending = disk["registering"]
    item = pending[key]
    reg, par = item["reg"], item["par"]
    project, root, jobs = reg["project"], reg["root"], reg["jobs"]
    del pending[key]
    rid = reg["joint"]["id"]
    item.pop("action")
    item.pop("recovery", None)
    item.pop("par")
    limit = item.pop("per_host", None)
    item["requires_per_host"] = bool(reply.get("per_host", limit))
    disk["lists"][rid] = dict(item, fences=fences, state=reply["state"])
    if not bulk:
        _save(index)
    if par is not None or limit is not None:
        QC.record_par(who, project, dict(host=WP.DOMAIN, root=root, jobs=jobs), reply.get("old_par"), reply.get("par", par),
                      reply.get("old_per_host"), reply.get("per_host", limit or None))
    source = (WP.shared_host_of(item["source"]) or item["source"]) if item["source"] else None
    return QC.record_reg(None if bulk else snap, host=WP.DOMAIN, root=root, jobs=jobs, project=project, home=home,
                         is_pool=True, pool_id=WP.DOMAIN, joint=reg["joint"], now=reg["added_t"], stop=reg.get("stop"),
                         persist=not bulk, source=source if source != WP.DOMAIN else None, per_host=reply.get("per_host", limit))


def update_limit(home: str, rid: str, enabled: bool) -> None:
    """持有主机锁时更新下次发放授权所需的能力。数值只取清单头。"""
    index = _index()
    item = index.get(home.rstrip("/"), {}).get("lists", {}).get(rid)
    if item and bool(item.get("requires_per_host")) != enabled:
        item["requires_per_host"] = enabled
        _save(index)


def remove_locked(project: str, root: str, jobs: str, home: str, who: U.Ident | None) -> bool:
    """调用者持主机和登记锁。盘上登记一旦撤掉，旧授权立即无法通过认领复核。"""
    from . import queuectl as QC
    home = home.rstrip("/")
    index = _index()
    disk = index.get(home, {})
    for rid, item in disk.get("lists", {}).items():
        reg = item["reg"]
        if reg["project"] != project or not WP.same_list(reg, root, jobs):
            continue
        if who:
            U.need_project(who, project)
        if disk.get("pending"):
            raise CF.ConfigError("该盘撤权尚未同步")
        if who and who.role != "admin":
            read_fences(dict(reg, home=home))
        LS.need("移除联合清单")
        try:
            _exchange(home, dict(op="remove", reg=reg, fences=item["fences"], state=item.get("state")))
        except L.SshBusyError as exc:
            raise CF.ConfigError(str(exc)) from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CF.ConfigError("移除结果待确认，请重试移除登记") from exc
        del disk["lists"][rid]
        disk.get("grants", {}).pop(rid, None)
        disk["until"] = 0
        _save(index)
        QC.forget_reg(WP.DOMAIN, root, jobs, home=home, remember_removal=True, prune_snapshot=True)
        try:
            _publish(index, home, ST.snapshot())
        except L.SshBusyError as exc:
            raise CF.ConfigError(f"清单已移除，授权同步失败。{exc}") from exc
        return True
    return False


def _committed(disk: dict, project: str | None) -> Iterator[dict]:
    for item in disk["lists"].values():
        reg = item["reg"]
        if project is None or reg["project"] == project:
            yield reg


def project_regs(project: str) -> Iterator[dict]:
    for home, disk in _index().items():
        for item in disk.get("registering", {}).values():
            if item["reg"]["project"] == project:
                raise CF.ConfigError("登记结果待确认，请按原项目和池范围重试")
        for reg in _committed(disk, project):
            yield dict(host=WP.DOMAIN, home=home, root=reg["root"], jobs=reg["jobs"], joint=reg["joint"])


def reg_rows(snap: dict | None, project: str | None = None) -> Iterator[dict]:
    """先查已提交的联合登记，再查快照。沿用调用方的清单去重和归属冲突检查，不改写缓存。"""
    if index_file().exists():
        for home, disk in _index().items():
            queues = [dict(reg, shared=WP.DOMAIN) for reg in _committed(disk, project)]
            if queues:
                yield dict(host=WP.DOMAIN, home=home, queues=queues)
    yield from (snap or {}).get("regs") or []


def read_fences(row: dict) -> list[str]:
    """只读定位保留登记时的围栏，撤权后不降级到普通域。"""
    from . import queuectl as QC
    disk = _index().get(row["home"].rstrip("/"), {})
    item = disk.get("lists", {}).get(row["joint"]["id"])
    owner = _owner_key(row["project"])
    if (not item or item["reg"]["project"] != row["project"] or owner is None or item["owner"] != owner
            or item["reg"]["joint"] != row["joint"] or (item["reg"]["root"], item["reg"]["jobs"]) != (row["root"], row["jobs"])):
        raise QC.QueueError(409, "无法核实联合登记")
    return item["fences"]


def revoking() -> bool:
    """任一盘撤权未完成时不能跨部署保留主租约。"""
    return any(disk.get("pending") for disk in _index().values())


def _valid(disk: dict) -> bool:
    return not disk.get("pending") and disk.get("holder") == LS.ident() and disk.get("until", 0) > util.now()


def _grant_state(reg: dict, pools: set[str]) -> str:
    return "blocked" if not pools else "reduced" if len(pools) < len(reg["joint"]["pools"]) else "active"


def maintenance_grant(row: dict, snap: dict, owner_uid: str) -> dict:
    """只核已提交的授权。按原主人重算剩余池及其全部围栏，不补写身份或续租。"""
    from . import queuectl as QC
    fences = read_fences(row)
    home = row["home"].rstrip("/")
    disk = _index()[home]
    rid = row["joint"]["id"]
    item = disk["lists"][rid]
    reg = item["reg"]
    entry = disk.get("grants", {}).get(rid)
    if (not _valid(disk) or not entry or not entry.get("hosts") or "next_owner" in item
            or item["owner"][1] != owner_uid or not item.get("state") or not fences or not all(fences)
            or not disk.get("revision") or type(disk.get("generation")) is not int or disk["generation"] < 1):
        raise QC.QueueError(409, "联合授权失效或正在变更")
    elig = PO.joint_eligibility(reg["project"], reg["joint"]["pools"], home=home, retired=item["retired"],
                                caps=worker_caps(snap))
    elig["fences"] = QC.joint_fences(elig, row["root"], row["jobs"], require_all=True)
    if (not elig["pools"] or entry != dict(reg=reg, hosts=elig["hosts"], fences=elig["fences"]) or fences != elig["fences"]
            or any(pc.get("owner") for pc in elig["configs"])):
        raise QC.QueueError(403, "联合清单的公共池资格或目录已变化")
    active = set(elig["pools"])
    return dict(entry=entry, revision=disk["revision"], generation=disk["generation"], state=item["state"],
                joint_state=_grant_state(reg, active), active_pools=sorted(active))


def cache_sig() -> tuple:
    """授权到期不一定伴随文件改写，过期时也要使旧响应失效。"""
    path = index_file()
    sig = WP.file_sig(path)
    index = ST.cached_json(path) if sig else None
    return sig, tuple(_valid(disk) for disk in (index or {}).values())


def views(visible: set[str] | None = None, *, lang: str = "zh-CN") -> dict:
    """从已提交授权推导展示范围。未确认、失效或被撤回的池不再展示。"""
    from . import i18n
    result = {}
    for disk in _index().values():
        valid = _valid(disk)
        for rid, item in disk["lists"].items():
            if "next_owner" in item:
                continue
            reg = item["reg"]
            grant = disk.get("grants", {}).get(rid) if valid else None
            pools = set(grant["hosts"].values()) if grant else set()
            if visible is not None:
                pools.intersection_update(visible)
            state = _grant_state(reg, pools)
            result[rid] = dict(joint=rid, pools=sorted(pools), joint_state=state,
                               joint_hint=i18n.t("cli.joint_" + state, lang) if state != "active" else "")
    return result


def projections() -> dict:
    """仅下发已确认的正向资格，按盘和主机建索引，旧 claim 不承载联合清单。"""
    if not LS.primary():
        return {}
    result: dict = {}
    for home, disk in _index().items():
        if not _valid(disk):
            continue
        for rid, grant in disk.get("grants", {}).items():
            reg = grant["reg"]
            for hid, pid in grant["hosts"].items():
                result.setdefault((PO._dom_key(home), hid), []).append(
                    dict(joint=rid, generation=disk["generation"], holder=disk["holder"], pool=pid,
                         project=reg["project"], path=WP.list_key(reg["root"], reg["jobs"])))
    return result


@contextmanager
def change(*, project: str | None = None, pools: set[str] | None = None,
           deleted: set[str] | None = None, transfer: bool = False) -> Iterator[bool]:
    """调用方持 HOSTS_LOCK。先封闭所有相关盘，再改配置，再按新配置恢复剩余资格。"""
    index = _index()
    homes = [h for h, d in index.items() if any(
        (project is None or i["reg"]["project"] == project)
        and (pools is None or pools.intersection(i["reg"]["joint"]["pools"])) for i in _entries(d))]
    if not homes:
        yield False
        return
    LS.need("变更联合授权")
    for home in homes:
        index[home].update(pending=True, grants={})
    _save(index)
    try:
        for home in homes:
            index[home].update(_exchange(home, {"op": "deny", "floor": index[home].get("generation", 0)}))
    except L.SshBusyError as exc:
        raise CF.ConfigError(f"未提交配置，已停止续发相关授权。本次撤权失败。{exc}") from exc
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        raise CF.ConfigError("撤权尚未同步，未提交配置，已停止续发相关授权") from exc
    # 删除池永久切断旧登记的引用。同名重建也不能恢复。
    for home in homes:
        for item in _entries(index[home]):
            item["retired"] = sorted(set(item["retired"]) | set(item["reg"]["joint"]["pools"]).intersection(deleted or ()))
    _save(index)
    yield True
    for home in homes:
        index[home].pop("pending")
    _save(index)
    try:
        snap = ST.snapshot()
        for home in homes:
            _publish(index, home, snap, transfer=project if transfer else None)
    except L.SshBusyError as exc:
        raise CF.ConfigError(f"旧授权已失效，配置已保存。剩余授权同步失败。{exc}") from exc
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        raise CF.ConfigError("旧授权已失效，配置已保存，剩余联合授权尚未同步") from exc


def refresh(snap: dict, *, use_ssh: bool = True) -> None:
    """主节点采集时按盘续发；中断的撤权不续期，失联时盘上授权随租约到期。"""
    if not use_ssh or not index_file().exists() or not LS.primary():
        return
    with CF.HOSTS_LOCK:
        index = _index()
        for home, disk in index.items():
            if disk.get("pending"):
                continue
            try:
                _publish(index, home, snap)
            except (ValueError, OSError, subprocess.TimeoutExpired):
                continue
