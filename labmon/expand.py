"""单池存量扩池。看板保存逐份批准和排空意图，盘上登记与认领始终由原事务裁决。"""
from __future__ import annotations

import json
import subprocess
import uuid
from collections import defaultdict
from pathlib import Path

from . import config as CF, joint as JT, lease as LS, pool as PO, projects as PJ
from . import queuectl as QC, state as ST, users as U, util
from .worker import common as WC, pure as WP

LIMIT = 20
_FIELDS = ("project", "pool", "root", "jobs", "target_pools", "revision")
_ERRORS = (ValueError, OSError, subprocess.TimeoutExpired, QC.QueueError, U.Denied)
_REASONS = {
    "per_host": WP.PER_HOST_UPGRADE,
    "header": "清单 per_host 声明非法或重复",
    "scratch": WP.SCRATCH_UPGRADE,
    "scratch_invalid": WP.SCRATCH_INVALID,
    "busy": "有认领、未决启动、冻结或未核验结果",
    "changed": "登记或资格已变化，请重新预览",
    "path": "清单、环境或状态目录冲突或越界",
    "paused": "已有暂停，无法确认原暂停范围",
    "model": "任务指定了显卡型号",
    "unknown": "没有每卡显存声明或可核实的联合画像",
    "empty": "没有剩余排队任务",
    "error": "共享盘未确认，请检查连接和登记程序版本",
}


def _path() -> Path:
    return ST.state_dir() / "pool_expand.json"


def _load() -> dict:
    try:
        return ST.load_json_strict(_path(), {"drains": {}, "seen": {}, "epochs": {}})
    except (OSError, ValueError) as exc:
        raise CF.ConfigError("扩池记录不可读，暂停转换") from exc


def invalidate(keys: set[str]) -> None:
    """配置提交后只记本地代次。采集还会对照实际资格，覆盖外部改配置与升级。"""
    try:
        if not keys or not LS.primary():
            return
        data = _load()
        data["epochs"].update(dict.fromkeys(keys, uuid.uuid4().hex))
        ST.save_json(_path(), data)
    except (OSError, ValueError):
        pass


def _digest(*values) -> str:
    return PJ.ver_of(json.dumps(values, sort_keys=True, ensure_ascii=False))


def _key(row: dict) -> tuple:
    return tuple(row[k] for k in _FIELDS[:4])


def _result(row: dict, status: str, reason: str) -> dict:
    return {**{k: row.get(k) for k in _FIELDS}, **({"limits": row["limits"]} if row.get("limits") else {}), "auto_expand": row.get("auto_expand") is True, "status": status, "reason": reason}


def _refused(row: dict, why: str) -> dict:
    return _result(row, "blocked" if why in ("busy", "error") else "skipped", _REASONS[why])


def _exchange(home: str, items: list[dict]) -> list[dict]:
    try:
        LS.need("核对扩池登记")
        return JT._exchange(home, dict(op="batch", items=items))["items"]
    except _ERRORS:
        return [dict(refused="error") for _ in items]


class _Scan:
    """一次按盘索引。只在有可选清单时计算项目范围，同项目、原池只算一次。"""

    def __init__(self, snap: dict, data: dict, index: dict):
        self.snap, self.data, self.index = snap, data, index
        self.pm, self.hs = CF.pools(), CF.active_hosts()
        self.hosts = {e["id"]: e for e in snap.get("hosts") or []}
        self.caps = JT.worker_caps(snap)
        self.per_host_workers = JT.per_host_workers(snap)
        self.rules = CF.sched().get("target_pause", {})
        self.domains: dict = defaultdict(set)
        for home, disk in index.items():
            for entry in JT._entries(disk):
                self.domains[entry["reg"]["project"]].add(home)
        self.groups: dict = {}
        self.by_path: dict = defaultdict(list)
        self.signals: dict = defaultdict(list)
        self.rows: dict = {}
        for e in self.hosts.values():
            st = e.get("status") or {}
            for kind in ("running", "todo"):
                for lane in st.get(kind) or []:
                    if lane.get("root") and lane.get("queue"):
                        key = (e.get("worker_home") or e.get("home") or "").rstrip("/"), lane.get("project"), WP.list_key(lane["root"], lane["queue"])
                        self.signals[key].append((kind, lane.get("name"),
                                                  (lane.get("jobs"), lane.get("held"), lane.get("requirements"), lane.get("admission"), lane.get("par")),
                                                  lane.get("frozen"), lane.get("verify")))
        for x in snap.get("regs") or []:
            if x.get("standalone"):
                continue
            home = (x.get("home") or "").rstrip("/")
            host = x["host"]
            for q in x.get("queues") or []:
                if not q.get("root") or not q.get("jobs"):
                    continue
                path = WP.list_key(q["root"], q["jobs"])
                self.by_path[home, path].append(q)
                if WP.is_pool_id(host) and "joint" not in q:
                    row = dict(q, project=q.get("project") or "", pool=WP.pool_id_of(host), home=home, host=host,
                               target_pools=[], auto_expand=q.get("auto_expand") is True, stale=x.get("stale"), path=path)
                    self.rows[_key(row)] = row

    def _group(self, row: dict) -> dict:
        project, pid, home = row["project"], row["pool"], row["home"]
        if not PJ.ID_RE.fullmatch(project) or not PJ.cfg_file(project).is_file() or project in PJ.archived():
            raise CF.ConfigError("项目已删除或归档")
        owner = JT._owner_key(project)
        if not owner:
            raise CF.ConfigError("无法核实项目主人")
        if self.domains[project] - {home}:
            raise CF.ConfigError("项目已有联合登记在另一共享盘")
        sc = PJ.compute_scope(project, hosts=self.hs, pool_map=self.pm)
        groups = PO.submission_groups(sc, self.pm)
        ids = next((g for g in groups if pid in g), [])
        if not ids or PO._dom_key(self.pm[pid]["worker_home"]) != PO._dom_key(home):
            raise CF.ConfigError("原池已撤权、已换盘或不在项目算力范围内")
        if len(ids) < 2:
            raise CF.ConfigError("其余池跨盘" if len(groups) > 1 else "同盘没有其他有权且在项目算力范围内的池")
        # 先核静态资格，再核整池在线协议。暂时离线时仍能判断原批准是否已经失效。
        elig = PO.joint_eligibility(project, ids, hosts=self.hs, pool_map=self.pm, snap=self.snap, scope=lambda _: sc)
        if any(h["id"] in sc.get("borrowed_hosts", ()) and CF.home_key(h) == PO._dom_key(home) for h in self.hs):
            raise CF.ConfigError("可能失去借用主机代领")
        limits = {p: self.pm[p].get("max_job_min") for p in ids if self.pm[p].get("max_job_min")}
        unready = None
        for hid in elig["hosts"]:
            e = self.hosts.get(hid, {})
            caps = self.caps.get(hid, ())
            # 限长清单由 limit_context 选择在线候选，登记协议仍须整池支持。
            if not limits and (not e.get("worker_up") or not CF.host_online(e)):
                unready = "池内 worker 未就绪"
            elif not WP.joint_capable(caps) or WC.EXPAND_CAP not in caps:
                unready = "请先升级池内所有 worker，再扩池"
            if (hid in self.rules or self.pm[elig["hosts"][hid]]["host_id"] in self.rules
                    or any(o.get("kind") == "pause" and o.get("target") == project and not o.get("global")
                           for o in (e.get("status") or {}).get("overrides") or [])):
                raise CF.ConfigError(_REASONS["paused"])
        epoch = [self.data["epochs"].get(k) for k in [*ids, "project:" + project]]
        ctx = {}
        if limits and not unready:
            try:
                ctx = PO.limit_context(project, elig["hosts"], self.pm, self.hosts)
            except CF.ConfigError as exc:
                unready = str(exc)
        ctx.update(PO.scratch_guard(elig["hosts"], self.hosts))
        return dict(elig=elig, owner=owner, epoch=epoch, limits=limits, context=ctx, target_pools=ids, unready=unready)

    def prepare(self, row: dict) -> dict | None:
        p, path, home = row["project"], row["path"], row["home"]
        if row.get("pool_locked"):
            return _result(row, "skipped", "已明确锁定单池")
        if (not home or row.get("shared") != row["pool"] or row.get("gpus")
                or len(self.by_path[home, path]) != 1 or self.by_path.get(("", path))):
            return _result(row, "skipped", "原登记缺失、陈旧或不唯一")
        disk = self.index.get(home, {})
        if disk.get("pending") or path in disk.get("registering", {}):
            return _result(row, "blocked", "登记或撤权待确认")
        try:
            key = p, row["pool"], home
            if key not in self.groups:
                try:
                    self.groups[key] = self._group(row)
                except (CF.ConfigError, QC.QueueError, U.Denied) as exc:
                    self.groups[key] = str(exc)
            if isinstance(self.groups[key], str):
                return _result(row, "skipped", self.groups[key])
            row.update(self.groups[key])
            elig = row["elig"]
            fences = QC.joint_fences(elig, row["root"], row["jobs"])
            row["elig"] = dict(elig, fences=fences)
            row["stamp"] = _digest(_key(row), row["owner"], row["epoch"], home, elig["hosts"], fences,
                                   row["auto_expand"], row.get("stop"), row["limits"], row["context"])
        except (CF.ConfigError, QC.QueueError, U.Denied) as exc:
            return _result(row, "skipped", str(exc))
        verify_items: set[str] = set()
        frozen_items: set[str] = set()
        verify_any = frozen_any = False
        for _, _, _, frozen, verify in self.signals[home, p, path]:
            if frozen:
                frozen_any = True
                if isinstance(frozen, (list, tuple, set)):
                    frozen_items.update(str(x) for x in frozen if x)
            if verify:
                verify_any = True
                if isinstance(verify, (list, tuple, set)):
                    verify_items.update(str(x) for x in verify if x)
        if verify_any or frozen_any:
            parts = []
            if verify_any:
                parts.append(f"存在待核验结果（.verify，{len(verify_items)} 条）" if verify_items else "存在待核验结果（.verify）")
            if frozen_any:
                parts.append(f"存在冻结认领（frozen，{len(frozen_items)} 条）" if frozen_items else "存在冻结认领（frozen）")
            return _result(row, "blocked", "；".join(parts))
        if row["stale"] or row["unready"]:
            return _result(row, "blocked" if row.get("intent") else "skipped", row["unready"] or "原登记未刷新")
        return None

    def inspect(self, rows: list[dict]) -> None:
        requests = []
        for row in rows:
            reg = {k: row[k] for k in ("project", "root", "jobs")}
            reg.update(stop=row.get("stop"), joint=dict(id=uuid.uuid4().hex, version=1, pools=row["target_pools"]))
            ready = set(row["elig"]["hosts"]) <= self.per_host_workers
            checks = dict(**row["context"], per_host_ready=ready, auto=row["auto_expand"], live=self.pm[row["pool"]]["active_hosts"])
            if row.get("intent"):
                checks["pause"] = row["intent"]["pause"]
            row["checks"] = checks
            row["request"] = dict(source=WP.shared_key(row["host"]), reg=reg, fences=row["elig"]["fences"])
            requests.append(dict(row["request"], op="preview", **checks))
        for row, reply in zip(rows, _exchange(rows[0]["home"], requests)):
            if reply.get("refused"):
                row["retry"] = reply["refused"] == "error"
                row["result"] = _refused(row, reply["refused"])
                continue
            row["revision"] = _digest(row["stamp"], reply["sig"], reply["specs"])
            row["checks"].update(sig=reply["sig"], specs=reply["specs"], state=reply["sig"][3])
            for count, floor, *detail in reply["specs"]:
                if row["limits"] and len(detail) != 2:
                    row["result"] = _refused(row, "error")
                    break
                minutes, name = detail or (None, None)
                code, reason = PO.joint_capacity(self.hosts, row["elig"]["hosts"], count, floor, util.now(),
                                                 project=row["project"], name=name, admit_min=minutes,
                                                 context=row["context"].get("job_limit"))
                if code:
                    row["result"] = _result(row, "skipped", reason or "任务规格不匹配")
                    break
            else:
                row["result"] = (_result(row, "running", "在跑任务结束后可扩池") if reply["running"]
                                 else _result(row, "ready", "可立即扩池"))


def _groups(rows: list[dict]):
    disks: dict = defaultdict(list)
    for row in rows:
        disks[row["home"]].append(row)
    yield from disks.items()


def preview(who: U.Ident | None = None) -> dict:
    LS.need("预览扩池")
    with CF.HOSTS_LOCK, PJ._reg_locked():
        data = _load()
        scan = _Scan(ST.snapshot(), data, JT._index())
        def managed(row: dict) -> bool:
            return not who or U.can_manage_pool(who, scan.pm.get(row["pool"], {}))

        items = [d["row"] for d in data["drains"].values() if managed(d["row"])]
        draining = {_key(i) for i in items}
        todo = []
        for key, row in scan.rows.items():
            if key in draining or not managed(row):
                continue
            result = scan.prepare(row)
            if result:
                items.append(result)
            else:
                todo.append(row)
        for _, rows in _groups(todo):
            scan.inspect(rows)
            items.extend(r["result"] for r in rows)
        return dict(items=items, limit=LIMIT)


def _sync_regs(snap: dict) -> None:
    """批内只合并一次落盘快照，不覆盖并行采集更新的其他字段。"""
    path = ST.state_dir() / "snapshot.json"
    with ST._lock(path):
        current = ST.load_json(path, {})
        if current:
            regs = QC.merge_recent_regs(current.get("regs") or [], prune=False)
            current["regs"], _ = QC.removed_regs(regs, util.now(), grace=0)
            ST.save_json(path, current)
    snap["regs"], _ = QC.removed_regs(snap["regs"], util.now(), grace=0)


def _commit(scan: _Scan, home: str, rows: list[dict]) -> None:
    index = scan.index
    requests, prepared = [], []
    for row in rows:
        try:
            request = JT.register(row["project"], row["root"], row["jobs"], row["target_pools"],
                                  stop=row.get("stop"), convert=True, batch=dict(row, index=index, snap=scan.snap))
        except _ERRORS:
            row["result"] = _refused(row, "changed")
            continue
        prepared.append(row)
        requests.append(request)
    if not requests:
        return
    JT._save(index)
    done = []
    for row, req, reply in zip(prepared, requests, _exchange(home, requests)):
        key = row["path"]
        if reply.get("registered") == req["reg"]["joint"]["id"]:
            JT._finish(index, home, scan.snap, key, req["fences"], reply, bulk=True)
            done.append(row)
        else:
            why = reply.get("refused", "error")
            if why != "error":
                del index[home]["registering"][key]
            row["result"] = _refused(row, why)
    JT._save(index)
    if done:
        _publish(scan, home, done)


def _publish(scan: _Scan, home: str, rows: list[dict]) -> None:
    _sync_regs(scan.snap)
    try:
        JT._publish(scan.index, home, scan.snap)
    except _ERRORS:
        pass
    disk = scan.index[home]
    for row in rows:
        ok = JT._valid(disk) and any(i.get("expansion") == row["revision"] and rid in disk.get("grants", {})
                                     for rid, i in disk["lists"].items())
        row["result"] = (_result(row, "expanded", "已扩池") if ok else _result(row, "pending", "已转换，授权待确认"))
        scan.data["drains"].pop(row["revision"], None)


def _cancel(data: dict, intents: list[dict]) -> dict:
    """先持久化撤销，再按盘解停。断线时下一轮只重试解停。"""
    results = {}
    if not intents:
        return results
    for intent in intents:
        intent["cancel"] = True
        intent["row"] = _result(intent["row"], "pending", "已撤销扩池，等待共享盘确认解停")
    ST.save_json(_path(), data)
    for home, group in _groups(intents):
        requests = [dict(op="cancel", pause=i["pause"], state=i["state"],
                         jobs_path=WP.list_path(i["row"]["root"], i["row"]["jobs"])) for i in group]
        for intent, reply in zip(group, _exchange(home, requests)):
            row = intent["row"]
            results[_key(row)] = row
            if reply.get("cancelled"):
                del data["drains"][row["revision"]]
                results[_key(row)] = _result(row, "cancelled", "已取消排空")
    ST.save_json(_path(), data)
    return results


def _drain(scan: _Scan, home: str, rows: list[dict]) -> None:
    if not rows:
        return
    requests = []
    for row in rows:
        row["result"] = _result(row, "draining", "停止补位，等待在跑任务结束")
        pause = "expand:" + uuid.uuid4().hex
        intent = dict(row=row["result"], stamp=row["stamp"], home=home, pause=pause, state=row["checks"]["state"])
        scan.data["drains"][row["revision"]] = intent
        requests.append(dict(row["request"], op="drain", pause=pause, **row["checks"]))
    # 先记意图。写暂停后即使中断，下轮也能按原身份核实或解绑。
    ST.save_json(_path(), scan.data)
    failed = []
    for row, reply in zip(rows, _exchange(home, requests)):
        if not reply.get("draining"):
            failed.append(scan.data["drains"][row["revision"]])
            row["result"] = _refused(row, reply.get("refused", "error"))
    _cancel(scan.data, failed)


def _validated(body: dict) -> list[dict]:
    items = body.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= LIMIT or type(body.get("drain_running", False)) is not bool:
        raise U.Denied(400, "每批须选 1 至 20 份，drain_running 须为布尔值")
    seen: set = set()
    for item in items:
        if (not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k] for k in (*_FIELDS[:4], "revision"))
                or not isinstance(item.get("target_pools"), list) or not item["target_pools"]
                or not all(isinstance(pid, str) and pid for pid in item["target_pools"]) or _key(item) in seen):
            raise U.Denied(400, "请提交不重复的完整预览身份")
        seen.add(_key(item))
    return items


def _matches(item: dict, row: dict) -> bool:
    return all(item[k] == row.get(k) for k in _FIELDS)


def apply(body: dict, *, who: U.Ident | None = None, cancel: bool = False) -> dict:
    items = _validated(body)
    LS.need("确认扩池")
    with CF.HOSTS_LOCK, PJ._reg_locked():
        data = _load()
        snap = ST.snapshot()
        snap["regs"] = [dict(x, queues=list(x["queues"])) if x.get("queues") else dict(x) for x in snap.get("regs") or []]
        scan = _Scan(snap, data, JT._index())
        if who:
            for item in items:
                U.need_pool_manage(who, scan.pm.get(item["pool"], {}))
        done = {i["expansion"]: (i, JT._valid(d) and rid in d.get("grants", {}))
                for d in scan.index.values() for rid, i in d["lists"].items() if i.get("expansion")}
        results, todo, cancelled = {}, [], []
        for item in items:
            key = _key(item)
            intent = data["drains"].get(item["revision"])
            row = scan.rows.get(key)
            results[key] = _refused(item, "changed")
            if intent and _matches(item, intent["row"]):
                results[key] = intent["row"]
                if cancel:
                    cancelled.append(intent)
            elif not cancel and item["revision"] in done:
                old, valid = done[item["revision"]]
                reg = old["reg"]
                if (_key(item) == (reg["project"], WP.pool_id_of(WP.shared_host_of(old["source"])), reg["root"], reg["jobs"])
                        and item["target_pools"] == reg["joint"]["pools"]):
                    results[key] = (_result(item, "expanded", "已转换，无需重复操作") if valid
                                    else _result(item, "pending", "已转换，授权待确认"))
            elif not cancel and row and not any(_key(i["row"]) == key for i in data["drains"].values()):
                reason = scan.prepare(row)
                if reason:
                    results[key] = reason
                else:
                    row["approval"] = item
                    todo.append(row)
        results.update(_cancel(data, cancelled))
        for home, rows in _groups(todo):
            scan.inspect(rows)
            ready, drains = [], []
            for row in rows:
                status = row["result"]["status"]
                if status in ("running", "ready"):
                    if not _matches(row["approval"], row):
                        row["result"] = _refused(row, "changed")
                    elif status == "running":
                        if body.get("drain_running"):
                            drains.append(row)
                    else:
                        ready.append(row)
            _drain(scan, home, drains)
            _commit(scan, home, ready)
            results.update({_key(r): r["result"] for r in rows})
        return dict(items=list(results.values()))


def _recover(scan: _Scan) -> None:
    """只问盘上是否已安装原代次。缺回执时不凭旧批准重做转换。"""
    for home, disk in scan.index.items():
        pending = [(k, i) for k, i in disk.get("registering", {}).items() if i.get("expansion")][:LIMIT]
        if not pending or disk.get("pending"):
            continue
        requests = [dict(op="recover", reg=i["reg"], fences=i["fences"], source=i["source"], **i["recovery"]) for _, i in pending]
        changed = False
        for (key, item), reply in zip(pending, _exchange(home, requests)):
            if reply.get("registered") == item["reg"]["joint"]["id"]:
                scan.data["drains"].pop(item["expansion"], None)
                JT._finish(scan.index, home, scan.snap, key, item["fences"], reply, bulk=True)
                changed = True
            elif reply.get("refused") == "changed":
                del disk["registering"][key]
                changed = True
        if changed:
            JT._save(scan.index)
            _sync_regs(scan.snap)
            JT._publish(scan.index, home, scan.snap)


def _waiting(scan: _Scan) -> list[dict]:
    todo, cancelled = [], []
    for intent in scan.data["drains"].values():
        row = scan.rows.get(_key(intent["row"]))
        if row:
            row["intent"] = intent
        if not row or intent.get("cancel"):
            cancelled.append(intent)
            continue
        reason = scan.prepare(row)
        if reason:
            if reason["status"] == "skipped" or (not row.get("unready") and row.get("stamp", intent["stamp"]) != intent["stamp"]):
                cancelled.append(intent)
            continue
        if row["stamp"] != intent["stamp"]:
            cancelled.append(intent)
            continue
        if not any(k == "running" for k, *_ in scan.signals[row["home"], row["project"], row["path"]]):
            todo.append(row)
    _cancel(scan.data, cancelled)
    return todo


def _automatic(scan: _Scan, todo: list[dict]) -> dict:
    # 资格、协议能力、登记和任务状态都来自本轮已有采集。相同签名不再查盘。
    seen: dict = {}
    draining = {_key(d["row"]) for d in scan.data["drains"].values()}
    for key, row in scan.rows.items():
        if not row["auto_expand"] or key in draining or row.get("intent") or scan.prepare(row):
            continue
        signals = scan.signals[row["home"], row["project"], row["path"]]
        if any(k == "running" for k, *_ in signals):
            continue
        rid = _digest(key)
        sig = _digest(row["stamp"], row.get("added_t"), signals)
        if scan.data["seen"].get(rid) == sig:
            seen[rid] = sig
        elif len(todo) < LIMIT:
            todo.append(row)
            row.update(cache_key=rid, cache_sig=sig)
    return seen


def tick(snap: dict) -> None:
    """主节点采完登记后才执行。每轮至多转换一批，排空优先。"""
    if not LS.primary():
        return
    auto = any(q.get("auto_expand") is True for x in snap["regs"] for q in x.get("queues") or [])
    if not auto:
        cached = ST.cached_json(_path()) or {}
        disks = ST.cached_json(JT.index_file()) or {}
        if not cached.get("drains") and not any(d.get("registering") for d in disks.values()):
            return
    with CF.HOSTS_LOCK, PJ._reg_locked():
        data = _load()
        index = JT._index()
        before = _digest(data)
        scan = _Scan(snap, data, index)
        _recover(scan)
        waiting = _waiting(scan)
        # 有未结算结果的长队列不能一直占住前一批。
        start = data.get("offset", 0) % max(len(waiting), 1)
        todo = (waiting[start:] + waiting[:start])[:LIMIT]
        data["offset"] = (start + LIMIT) % len(waiting) if len(waiting) > LIMIT else 0
        cancelled = []
        seen = _automatic(scan, todo)
        for home, rows in _groups(todo):
            scan.inspect(rows)
            ready = []
            for row in rows:
                intent = row.get("intent")
                status = row["result"]["status"]
                if intent and (status == "skipped" or status != "blocked" and not _matches(intent["row"], row)):
                    cancelled.append(intent)
                elif status == "ready":
                    ready.append(row)
                elif not intent and not row.get("retry"):
                    seen[row["cache_key"]] = row["cache_sig"]
            _commit(scan, home, ready)
        _cancel(data, cancelled)
        data["seen"] = seen
        if before != _digest(data):
            ST.save_json(_path(), data)
