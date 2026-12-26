"""联合登记与授权提交。看板索引只记经锁内确认的登记和回执，认领以共享盘为准。"""
from __future__ import annotations

import json
import shlex
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import config as CF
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


def _exchange(home: str, req: dict) -> dict:
    """使用盘上已部署的登记程序。旧代办不认识协议时整次失败。"""
    LS.need("同步联合授权")
    h = W.via(WP.DOMAIN, home)
    script = LS._REMOTE_LOCK + """
if bad or not d or d['holder'] != me or not 0 <= now - d['renew'] < d['ttl']:
    sys.exit(3)
from worker.queue import joint_update
print(json.dumps(joint_update(json.load(sys.stdin), me, d['renew'] + d['ttl'], clock)))
"""
    cmd = (f"cd {CF.shell_path(home)} && LABMON_HOME=$PWD {shlex.quote(h['python'])} -c {shlex.quote(script)} "
           f"{shlex.quote('./' + LS.FILE)} {shlex.quote(LS.ident())} joint {LS.TTL}")
    rc, out = W.ssh(h, cmd, json.dumps(req), timeout=LS.TIMEOUT)
    if rc:
        raise CF.ConfigError("共享盘未确认联合授权，请核对主租约、登记与目录")
    reply = json.loads(out)
    if not isinstance(reply, dict):
        raise CF.ConfigError("联合授权回执无效")
    if req["op"] == "register":
        if reply.get("registered") != req["reg"]["joint"]["id"]:
            raise CF.ConfigError("联合登记未确认")
    elif not (reply.get("revision") and type(reply.get("generation")) is int and reply["generation"] > 0
              and reply.get("holder") == LS.ident() and isinstance(reply.get("until"), (int, float))):
        raise CF.ConfigError("联合授权未确认")
    return reply


def worker_caps(snap: dict) -> dict:
    return {str(e.get("id")): (e.get("status") or {}).get("caps") or () for e in snap.get("hosts") or []}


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
    for rid, item in disk["lists"].items():
        reg = item["reg"]
        owner = _owner_key(reg["project"])
        if owner is None or item.get("next_owner", item["owner"]) != owner:
            continue
        try:
            elig = PO.joint_eligibility(reg["project"], reg["joint"]["pools"], home=home, retired=item["retired"],
                                        hosts=hs, pool_map=pm, caps=caps, scope=scope, root=reg["root"], jobs=reg["jobs"])
            if elig["hosts"]:
                grants[rid] = {"reg": reg, "hosts": elig["hosts"], "fences": elig["fences"]}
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
                                 grants=grants))
    if reply.get("conflict"):
        # 只对齐版本。资格可能再次变化，重新通过盘上校验前不投影。
        disk.update(revision=reply["revision"], generation=reply["generation"], grants={}, until=0)
        _save(index)
        reply = _exchange(home, dict(op="publish", revision=disk["revision"], grants=grants))
    # 只有显式换主且新主人通过盘上围栏校验，才更换登记的读取身份。
    for rid, item in disk["lists"].items():
        owner = item.pop("next_owner", None)
        if owner and rid in grants:
            item.update(owner=owner, fences=grants[rid]["fences"])
    disk.update(reply, grants=grants)
    _save(index)


def register(project: str, root: str, jobs: str, pools: str | list[str], *, env_from: str | None = None) -> dict:
    """内部登记已备好的清单。env_from 是已解析的同盘源文件路径，不接收用户请求。"""
    from . import queuectl as QC
    LS.need("登记联合清单")
    with CF.HOSTS_LOCK, PJ._reg_locked():
        snap = ST.snapshot()
        root, jobs = QC.check_queue_path(root, jobs)
        elig = PO.joint_eligibility(project, pools, snap=snap, caps=worker_caps(snap), root=root, jobs=jobs, env_from=env_from)
        fences = elig["fences"]
        home, rid = elig["home"].rstrip("/"), uuid.uuid4().hex
        index = _index()
        if any(h != home and any(i["reg"]["project"] == project for i in d["lists"].values()) for h, d in index.items()):
            raise CF.ConfigError("项目已有联合登记在另一共享盘")
        disk = index.setdefault(home, {"lists": {}})
        if disk.get("pending"):
            raise CF.ConfigError("该盘撤权尚未同步")
        meta = WP.joint_meta({"version": 1, "id": rid, "pools": elig["pools"]})
        reg = dict(root=root, jobs=jobs, project=project, added_t=int(util.now()), joint=meta)
        owner = _owner_key(project, bind=True)
        _exchange(home, dict(op="register", reg=reg, fences=fences, env_from=env_from))
        disk["lists"][rid] = {"reg": reg, "retired": [], "fences": fences, "owner": owner}
        _save(index)
        QC.record_reg(snap, host=WP.DOMAIN, root=root, jobs=jobs, project=project, home=home,
                      is_pool=True, pool_id=WP.DOMAIN, joint=meta, now=reg["added_t"])
        _publish(index, home, snap)
        return reg


def read_fences(row: dict) -> list[str]:
    """只读定位保留登记时的围栏，撤权后不降级到普通域。"""
    from . import queuectl as QC
    disk = _index().get(row["home"].rstrip("/"), {})
    item = disk.get("lists", {}).get(row["joint"]["id"])
    owner = _owner_key(row["project"])
    if (not item or item["reg"]["project"] != row["project"] or owner is None or item["owner"] != owner
            or not WP.same_list(item["reg"], row["root"], row["jobs"])):
        raise QC.QueueError(409, "无法核实联合登记")
    return item["fences"]


def projections() -> dict:
    """仅下发已确认的正向资格，按盘和主机建索引，旧 claim 不承载联合清单。"""
    result: dict = {}
    for home, disk in _index().items():
        if disk.get("pending") or disk.get("holder") != LS.ident() or disk.get("until", 0) <= util.now():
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
        and (pools is None or pools.intersection(i["reg"]["joint"]["pools"])) for i in d["lists"].values())]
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
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        raise CF.ConfigError("撤权尚未同步，未提交配置，已停止续发相关授权") from exc
    # 删除池永久切断旧登记的引用。同名重建也不能恢复。
    for home in homes:
        for item in index[home]["lists"].values():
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
