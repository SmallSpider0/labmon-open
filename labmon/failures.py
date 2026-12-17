"""失败事件的身份与送达状态。远端只在清单锁内推进重跑代次。"""
from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple

from . import store as DB
from .caps import caps_of_entry
from .worker.osutil import valid_state_id
from .worker.pure import list_path, path_key

PREFIX = "failed:"
_CHANNELS = ("reported", "escalated_pushed")


def queue_scope(queue: Mapping[str, Any]) -> str:
    """登记主机和实际清单路径不随代读机、车道顺序改变。"""
    path = list_path(queue.get("root"), queue.get("queue") or queue.get("jobs"))
    identity = f"{queue['host']}\0{path_key(path) or queue.get('id')}"
    return hashlib.sha256(identity.encode()).hexdigest()[:24]


class Event(NamedTuple):
    job: str
    scope: str
    seq: int
    state_id: str = ""

    @property
    def target(self) -> str:
        base = f"{PREFIX}{self.job}:q:{self.scope}"
        return f"{base}.{self.state_id}" if self.state_id else base


def parse(key: str) -> Event | None:
    if not key.startswith(PREFIX):
        return None
    parts = key.split(":", 5)
    if len(parts) >= 5 and parts[2] == "q" and parts[4].startswith("r") and parts[4][1:].isdigit():
        scope, _, state = parts[3].partition(".")
        return Event(parts[1], scope, int(parts[4][1:]), state)
    return Event(parts[1], "", 0)


def _state_id(queue: Mapping[str, Any], seq: int, job: str) -> str:
    # 首次重跑创建版本文件，未参与这批重跑的行仍沿用原目录身份。
    state = queue.get("state_id") or ""
    return state if seq else (queue.get("initial_ids") or {}).get(job, state.partition("-")[0])


def marker_time(raw: dict, name: str) -> float | None:
    """只取标记时钟。旧探针的还原值带舍入误差，不能拿日志结束时间代替。"""
    mark = (raw.get("failures") or {}).get(name)
    if mark:
        return mark.get("mtime")
    ts = (raw.get("marks") or {}).get(f"{name}.failed")
    return ts + (raw.get("fs_skew") or 0) if ts is not None else None


def _stamp(key: str) -> int | None:
    parts = key.rsplit(":", 2)
    if len(parts) == 3 and parts[1] == "t" and parts[2].lstrip("-").isdigit() and ":a:" not in key:
        return int(parts[2])
    return None


def alert_key(job: dict, lane: dict, raw: dict) -> str:
    """只取探针原生尝试号，历史用量补出的尝试号会随日志尾部轮换而消失。"""
    name = job["id"]
    mark = (raw.get("failures") or {}).get(name, {})
    seq = mark.get("seq", 0)
    event = Event(name, queue_scope(lane), seq, _state_id(raw, seq, name))
    key = f"{event.target}:r{event.seq}"
    if aid := DB.row_attempt_id(job):
        return f"{key}:a:{aid}"
    ts = marker_time(raw, name)
    if ts is None and not mark:
        ts = job.get("end_ts")
    if ts is None:
        return key
    # 保留整秒后缀供旧快照比对。未升级的探针也能给出目录和完整标记时间。
    directory = None if event.state_id else raw.get("state_dir")
    token = _digest(repr((directory, float(ts))))
    return f"{key}:m:{token}:t:{int(ts)}"


# 历史尝试号不保证有序。只保存已退出事件的短摘要，装满后改用即时探针核验。
_HISTORY_LIMIT = 2048


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def canonical(st: Mapping[str, Any], key: str) -> str:
    return st.get("failure_aliases", {}).get(key, key)


def obsolete(st: Mapping[str, Any], key: str) -> bool:
    key = canonical(st, key)
    event = parse(key)
    if not event:
        return False
    if _digest(key) in st.get("failure_retired", {}):
        return True
    if not event.scope:
        return bool(st.get("failure_verify") and key not in st.get("failure_evidence", {}))
    if event.seq < st.get("retry_epochs", {}).get(event.target, 0):
        return True
    head = st.get("failure_heads", {}).get(event.target)
    if st.get("failure_verify") and (not head or head["key"] != key):
        return True
    return False


def _clean_migrations(st: dict) -> bool:
    migrated = st.get("failure_migrations")
    if not migrated:
        return False
    receipts_by_channel = {field: set(st.get(field, ())) for field in _CHANNELS}
    kept = {k: [field for field in fields if k in receipts_by_channel[field]] for k, fields in migrated.items()}
    kept = {k: fields for k, fields in kept.items() if fields}
    if kept == migrated:
        return False
    st["failure_migrations"] = kept
    return True


def _discard(st: dict, keys: set[str]) -> bool:
    if keys:
        if "reported" in st:
            st["reported"] = [k for k in st["reported"] if k not in keys]
        for key in keys:
            st.get("escalated_pushed", {}).pop(key, None)
    return _clean_migrations(st) or bool(keys)


def _recorded(st: dict) -> set[str]:
    return {k for field in _CHANNELS for k in st.get(field, ()) if k.startswith(PREFIX)}


def needs_evidence(st: dict) -> bool:
    return any((e := parse(k)) and not e.state_id and not e.seq and ":a:" not in k for k in _recorded(st))


def _compact(st: dict, present: set[str] | None = None) -> bool:
    """历史索引独立限长。活动头随当前快照，不把同轮的大批失败当成历史淘汰。"""
    changed = False
    discard = set()
    for field in ("failure_aliases", "retry_epochs", "failure_evidence", "failure_heads", "failure_retired"):
        index = st.get(field, {})
        if len(index) <= _HISTORY_LIMIT:
            continue
        if field in ("failure_heads", "failure_evidence"):
            if present is None:
                continue
            stale = [k for k, v in index.items() if (v["key"] if field == "failure_heads" else k) not in present]
        else:
            stale = list(index)
        if not stale:
            continue
        st["failure_verify"] = changed = True
        if field == "failure_retired":
            index.clear()
            continue
        for k in stale[:len(index) - _HISTORY_LIMIT]:
            value = index.pop(k)
            # 成员池可能只在有权视图出现。丢弃索引不代表 SQLite 已确认尝试结束。
            if field == "failure_heads" and value.get("pool"):
                continue
            if field in ("failure_heads", "failure_evidence"):
                discard.add(value["key"] if field == "failure_heads" else k)
    if discard:
        aliases = st.get("failure_aliases", {})
        for alias in [a for a, dest in aliases.items() if dest in discard]:
            del aliases[alias]
        _discard(st, discard)
    return changed


def _marker_index(event: Event, directory: str, modern: bool) -> str:
    return _digest(repr((event.scope, event.job, directory, modern)))


def _retire_marker(st: dict, event: Event, info: dict) -> None:
    """记录另一种格式的迟到缓存也能查询的目录水位。代次更高的事件不受旧时间限制。"""
    directory, ts = info.get("directory"), info.get("mtime")
    if not directory or ts is None or not event.scope:
        return
    retired = st.setdefault("failure_retired", {})
    index = _marker_index(event, directory, bool(event.state_id))
    if index not in retired or retired[index]["mtime"] < ts:
        retired[index] = dict(mtime=ts, skew=info.get("skew", False), seq=event.seq)


def _retire(st: dict, keys: set[str]) -> bool:
    """移除两渠道的旧回执和活动证据，迟到的旧快照及回执由同一份摘要挡住。"""
    if not keys:
        return _clean_migrations(st)
    aliases = st.get("failure_aliases", {})
    for alias, dest in list(aliases.items()):
        if dest in keys:
            keys.add(alias)
            del aliases[alias]
    heads = st.get("failure_heads", {})
    retired = st.setdefault("failure_retired", {})
    for key in keys:
        event = parse(key)
        info = st.get("failure_evidence", {}).pop(key, None)
        if event and heads.get(event.target, {}).get("key") == key:
            info = heads.pop(event.target)
        if st.get("failure_verify") and event and event.scope and info and ":a:" not in key:
            continue
        if info and event and ":a:" not in key:
            _retire_marker(st, event, info)
        retired[_digest(key)] = True
    _discard(st, keys)
    return True


def _matches_original(info: dict, lane: dict, job: str) -> bool:
    """新回执在清单锁内拍下旧标记。跨目录或同目录换标记均不能按任务名清账。"""
    if not lane.get("state_dir"):
        return not info.get("directory")
    if info.get("directory") and info["directory"] != lane["state_dir"]:
        return False
    if "previous_mtimes" not in lane:
        return True
    ts = lane["previous_mtimes"].get(job)
    return ts is not None and (info.get("mtime") is None or _same_marker(info, {"failure_mtime": ts}, lane, ""))


def advance(st: dict, events: Iterable[Event], lanes: dict[str, dict]) -> bool:
    """代次与初始身份分别取单调水位，同代回执可补全不完整观测缺失的零代证据。"""
    changed = False
    advanced = set()
    for event in events:
        if not event.seq:
            continue
        epochs = st.setdefault("retry_epochs", {})
        if event.seq > epochs.get(event.target, 0):
            epochs[event.target] = event.seq
            advanced.add((event.scope, event.job))
            changed = True
        if event.state_id:
            lane = lanes.get(event.scope, {})
            initial_id = (lane.get("initial_ids") or {}).get(event.job, event.state_id.partition("-")[0])
            if not valid_state_id(initial_id, directory=event.state_id):
                continue
            initial = event._replace(state_id=initial_id)
            if not epochs.get(initial.target):
                epochs[initial.target] = 1
                changed = True
    if not changed:
        return False
    names = {job for _, job in advanced}
    keys = _recorded(st) | set(st.get("failure_evidence", {}))
    keys.update(head["key"] for head in st.get("failure_heads", {}).values())
    discard = set()
    for key in keys:
        old = parse(key)
        if not old:
            continue
        scope = old.scope or st.get("failure_evidence", {}).get(key, {}).get("scope")
        matched = (scope, old.job) in advanced if scope else old.job in names
        info = st.get("failure_evidence", {}).get(key) or st.get("failure_heads", {}).get(old.target, {})
        if old.seq < epochs.get(old.target, 0) or (
                matched and not old.state_id and not old.seq and _matches_original(info, lanes.get(scope, {}), old.job)):
            discard.add(key)
    _retire(st, discard)
    _compact(st)
    return True


def retried(st: dict, result: dict) -> bool:
    changed = _apply_retry(st, result)
    return _compact(st) or changed


def _apply_retry(st: dict, result: dict) -> bool:
    """原生池自己分配尝试号，回执不能撤销同期新尝试的送达。"""
    scope = queue_scope(result) if result.get("host") else ""
    if result.get("backend") == "colab_pool":
        names = set(result["retried"])
        attempts = result.get("retried_attempts")
        if attempts is not None:
            keys = {alert_key(dict(id=name, **info), result, {}) for name, info in attempts.items() if name in names}
            return _retire(st, keys | {PREFIX + name for name in names
                                       if st.get("failure_evidence", {}).get(PREFIX + name, {}).get("scope") == scope})
        for key, fields in st.get("failure_migrations", {}).items():
            event = parse(key)
            if event and event.job in names and (not scope or event.scope == scope) and ":a:" in key:
                if "reported" in fields and key in st.get("reported", []):
                    st["reported"].remove(key)
                if "escalated_pushed" in fields:
                    st.get("escalated_pushed", {}).pop(key, None)
        bare = {PREFIX + name for name in names}
        return _retire(st, {k for k in bare & _recorded(st)
                            if st.get("failure_evidence", {}).get(k, {}).get("scope", scope) == scope})
    events = (Event(name, scope, result["retry_seq"], result.get("state_id", "")) for name in result["retried"])
    changed = advance(st, events, {scope: result})
    for job, ts in result.get("previous_mtimes", {}).items():
        _retire_marker(st, Event(job, scope, 0, result["state_id"]), dict(directory=result["state_dir"], mtime=ts))
        changed = True
    return changed


def _complete(lane: Mapping[str, Any]) -> bool:
    return not any(lane.get(k) for k in ("stale", "missing", "jobs_err", "frozen_at"))


def _complete_lanes(snap: Mapping[str, Any]) -> dict[str, dict]:
    """内网离线只冻结依赖内网的观测。原生池直接读本机事务，出站通道按实际主机判定。"""
    offline = (snap.get("lan") or {}).get("ok") is False
    live = {h["id"] for h in snap.get("hosts", []) if offline and h.get("ok")
            and caps_of_entry(h).link in ("agent", "push")}
    return {ln["id"]: ln for ln in snap.get("lanes", []) if ln.get("host") and _complete(ln)
            and (not offline or ln.get("type") == "colab_pool" or (ln.get("read_via") or ln["host"]) in live)}


def _legacy_evidence(snap: Mapping[str, Any]) -> dict[str, dict]:
    """存下旧键的归属和标记证据，通配车道暂时不展开时也能等到下一次有效观测。"""
    lanes = _complete_lanes(snap)
    rows = [r for r in snap.get("jobs", []) if r.get("status") == "failed"]
    counts = Counter(r["id"] for r in rows)
    keys = {a["key"] for a in snap.get("alerts", []) if a["key"].startswith(PREFIX)}
    by_target = {e.target: k for k in keys if (e := parse(k)) and not e.state_id and not e.seq}
    evidence = {}
    for row in rows:
        name = row["id"]
        lane = lanes.get(row.get("lane"))
        if not lane:
            continue
        scope = queue_scope(lane)
        source = by_target.get(Event(name, scope, 0).target)
        if not source and counts[name] == 1 and PREFIX + name in keys:
            source = PREFIX + name
        if not source:
            continue
        # 旧快照没有独立的标记字段时，带时间的键比可能来自日志的 end_ts 更可靠。
        stamp = _stamp(source)
        ts = row.get("failure_mtime")
        truncated = ts is None and stamp is not None
        if ts is None:
            ts = stamp
            if ts is None and row.get("end_ts") is not None:
                ts = row["end_ts"] + (lane.get("fs_skew") or 0)
        evidence[source] = dict(scope=scope, lane=lane["id"], job=name, directory=lane.get("state_dir"),
                                log_end=row.get("end_ts") if "failure_mtime" not in row and stamp is None else None,
                                truncated=truncated,
                                mtime=ts, skew=bool(lane.get("fs_skew")),
                                file=lane.get("type") == "gpu_queue" and not DB.row_attempt_id(row))
    return evidence


def _same_marker(old: dict, row: dict, lane: dict, key: str) -> bool:
    """时间证据取区间交集。仅历史整秒键有截断误差，旧探针校时每侧至多差 0.05 秒。"""
    before = old["mtime"]
    after = row.get("failure_mtime", _stamp(key))
    if before is None or after is None:
        return False
    log_end = old.get("log_end")
    if log_end is not None and log_end == row.get("end_ts") and int(log_end) == log_end and -1 < before - after <= 1:
        return True
    skew = bool(lane.get("fs_skew") and not lane.get("state_id"))
    error = 0.05 * (int(old["skew"]) + int(skew))
    if old.get("truncated"):
        return before - error <= after < before + 1 + error
    return abs(before - after) <= error + (1e-6 if error else 0)


def _transfer(st: dict, source: str, key: str) -> None:
    """绑定本身独立于两个渠道是否已经送达。响应在升级后才写完也能找到原事件。"""
    aliases = st.setdefault("failure_aliases", {})
    for alias, dest in list(aliases.items()):
        if dest == source:
            aliases[alias] = key
    aliases[source] = key
    fields = []
    if source in st.get("reported", []):
        st["reported"].remove(source)
        if key not in st["reported"]:
            st["reported"].append(key)
            fields.append("reported")
    pushed = st.get("escalated_pushed", {})
    if source in pushed:
        t = pushed.pop(source)
        if key not in pushed:
            pushed[key] = t
            fields.append("escalated_pushed")
    if fields:
        st.setdefault("failure_migrations", {})[key] = fields
    st.get("failure_migrations", {}).pop(source, None)
    st.get("failure_evidence", {}).pop(source, None)
    event = parse(source)
    if event and st.get("failure_heads", {}).get(event.target, {}).get("key") == source:
        del st["failure_heads"][event.target]


def _bind_legacy_failures(st: dict, events: dict[str, Event], lanes: dict[str, dict], rows: dict[tuple, dict]) -> bool:
    """缓存可证明同一标记，不能证明标记消失。两个已知的目录身份绝不相互迁移。"""
    evidence = st.get("failure_evidence", {})
    sources = {(v["scope"], v["job"]): (k, v) for k, v in evidence.items() if v["file"]}
    known = {}
    for head in st.get("failure_heads", {}).values():
        prior = parse(head["key"])
        if prior and not prior.state_id and not prior.seq and ":a:" not in head["key"]:
            sources.setdefault((prior.scope, prior.job), (head["key"], head))
        if prior and prior.state_id and head.get("directory") and ":a:" not in head["key"]:
            known[prior.scope, prior.job, head["directory"]] = head
    changed = False
    discard = set()
    for key, event in events.items():
        lane = lanes.get(event.scope)
        if not lane or event.seq or _stamp(key) is None or canonical(st, key) != key:
            continue
        if _digest(key) in st.get("failure_retired", {}):
            continue
        row = rows.get((lane["id"], event.job), {})
        directory = lane.get("state_dir")
        head = known.get((event.scope, event.job, directory))
        if not event.state_id and head and _same_marker(head, row, lane, key):
            _transfer(st, key, head["key"])
            changed = True
            continue
        match = sources.get((event.scope, event.job))
        if not match:
            continue
        source, old = match
        same_dir = old["directory"] == directory and (bool(directory) or not event.state_id)
        same = same_dir and _same_marker(old, row, lane, key)
        if source == key:
            # 尚未携带标记摘要的历史快照可能同键异源，不能让新快照覆盖旧归属后继承回执。
            if not same and (not same_dir or (old.get("mtime") is not None and row.get("failure_mtime") is not None)):
                _discard(st, {source})
                evidence.pop(source, None)
                st.get("failure_heads", {}).pop(event.target, None)
                changed = True
        elif same:
            _transfer(st, source, key)
            changed = True
        elif event.state_id and same_dir and old.get("mtime") is not None and row.get("failure_mtime") is not None:
            discard.add(source)
    return _retire(st, discard) or changed


def _gone(event: Event, lanes: dict[str, dict], rows: dict[tuple, dict]) -> bool:
    lane = lanes.get(event.scope)
    if not lane or event.seq > lane.get("retry_seq", 0):
        return False
    row = rows.get((lane["id"], event.job))
    if event.state_id and event.state_id != _state_id(lane, event.seq, event.job):
        # 无创建时刻的零代标识属于标记本身，移除标记后不再出现在探针内。
        base = (lane.get("state_id") or "").partition("-")[0]
        if event.seq or not lane.get("marker_identity") or event.state_id.partition("-")[0] != base:
            return False
    return not row or lane.get("type") == "colab_pool" or row.get("status") in ("done", "failed")


def remember(st: dict, snap: Mapping[str, Any]) -> bool:
    """旧快照被替换前保留迁移所需的最小证据，也覆盖未 flush 的响应。"""
    evidence = st.get("failure_evidence", {})
    changed = False
    for key, info in _legacy_evidence(snap).items():
        event = parse(key)
        if event and event.scope and st.get("failure_heads", {}).get(event.target, {}).get("key") == key:
            continue
        if key not in evidence and canonical(st, key) == key and not obsolete(st, key):
            evidence[key] = info
            changed = True
    if changed:
        st["failure_evidence"] = evidence
    return changed


def _reject_cache(st: dict, events: dict[str, Event], lanes: dict[str, dict], rows: dict[tuple, dict]) -> bool:
    """先检查时序再迁移，避免另一格式的旧缓存提前挤走新事件。"""
    heads = st.get("failure_heads", {})
    by_dir = {}
    for head in heads.values():
        prior = parse(head["key"])
        if prior and head.get("directory") and ":a:" not in head["key"]:
            by_dir[prior.scope, prior.job, head["directory"], bool(prior.state_id)] = head
    rejected = set()
    changed = False
    for key, event in events.items():
        lane = lanes.get(event.scope)
        if not lane or canonical(st, key) != key:
            continue
        if not lane.get("sync_cached"):
            # 缓存只能暂缓不确定的事件，不能代替即时探针确认消失。
            retired = st.get("failure_retired", {})
            if retired.get(_digest(key)) == "cache":
                del retired[_digest(key)]
                changed = True
            continue
        if obsolete(st, key):
            continue
        directory = lane.get("state_dir")
        row = rows.get((lane["id"], event.job), {})
        ts = row.get("failure_mtime")
        if ts is None or ":a:" in key:
            continue
        # 两个已知目录身份独立计时。仅在跨格式时才允许按路径比对。
        prior_head = heads.get(event.target) or by_dir.get((event.scope, event.job, directory, not event.state_id))
        if prior_head and prior_head["key"] == key:
            continue
        if prior_head and prior_head.get("directory") == directory:
            old = parse(prior_head["key"])
            if (old and event.seq <= old.seq and prior_head.get("mtime") is not None and ts < prior_head["mtime"]
                    and not _same_marker(prior_head, row, lane, key)):
                rejected.add(key)
                continue
        if directory:
            index = _marker_index(event, directory, not event.state_id)
            watermark = st.get("failure_retired", {}).get(index)
            if watermark and event.seq <= watermark["seq"] and (
                    ts < watermark["mtime"] or _same_marker(watermark, row, lane, key)):
                rejected.add(key)
    for key in rejected:
        del events[key]
        st.setdefault("failure_retired", {})[_digest(key)] = "cache"
    return bool(rejected) or changed


def _observe(st: dict, events: dict[str, Event], lanes: dict[str, dict], rows: dict[tuple, dict]) -> bool:
    """缓存也可首次报告事件。对已确认消失或被替换的事件，不允许缓存恢复其身份。"""
    changed = False
    heads = st.get("failure_heads", {})
    discard = set()
    for key, event in events.items():
        lane = lanes.get(event.scope)
        if not lane or canonical(st, key) != key or event.seq < st.get("retry_epochs", {}).get(event.target, 0):
            continue
        prior = heads.get(event.target)
        if prior and prior["key"] == key:
            continue
        if _digest(key) in st.get("failure_retired", {}) or (lane.get("sync_cached") and obsolete(st, key)):
            continue
        if prior:
            previous = parse(prior["key"])
            if previous and ":a:" not in prior["key"]:
                _retire_marker(st, previous, prior)
            discard.add(prior["key"])
        row = rows.get((lane["id"], event.job), {})
        heads[event.target] = dict(key=key, directory=lane.get("state_dir"), mtime=row.get("failure_mtime"),
                                   pool=lane.get("type") == "colab_pool",
                                   skew=bool(lane.get("fs_skew") and not event.state_id))
        changed = True
    if changed:
        st["failure_heads"] = heads
    return _retire(st, discard) or changed


def reconcile(st: dict, snap: Mapping[str, Any], *, prune: bool = True, previous: Mapping[str, Any] | None = None,
              stored_lanes: set[str] | None = None) -> bool:
    """代次可单独核实，身份可由在线同步确认，只有完整即时观测能证明消失。"""
    events = {a["key"]: e for a in snap.get("alerts", []) if (e := parse(a["key"]))}
    lanes = snap.get("lanes") or []
    online = (snap.get("lan") or {}).get("ok") is not False
    complete = {queue_scope(ln): ln for ln in _complete_lanes(snap).values()}
    changed = remember(st, previous) if previous else False
    rows = {(j.get("lane"), j.get("id")): j for j in snap.get("jobs", [])}
    # 历史回收后，轮询时读到的磁盘副本不能为已重跑的事件重新背书。成员补建车道来自实时事务。
    if st.get("failure_verify"):
        complete = {k: ln for k, ln in complete.items()
                    if not ln.get("sync_cached") and (stored_lanes is None or ln["id"] not in stored_lanes)}
        events = {k: e for k, e in events.items() if e.scope in complete or not obsolete(st, k)}
    changed |= _reject_cache(st, events, complete, rows)
    changed |= advance(st, events.values(), complete)
    if not online and not complete:
        return changed
    # 旧裸键只有再次明确出现在即时快照中才能解除失效，迟到回执本身不能解除。
    if online and lanes and all(_complete(ln) and not ln.get("sync_cached") for ln in lanes):
        for key, event in events.items():
            if not event.scope and st.get("failure_retired", {}).pop(_digest(key), None):
                changed = True
    changed |= _bind_legacy_failures(st, events, complete, rows)
    changed |= _observe(st, events, complete, rows)
    changed |= remember(st, snap)
    if not prune:
        return changed
    fresh = {scope: ln for scope, ln in complete.items() if not ln.get("sync_cached")}
    present = {canonical(st, key) for key in events}
    present_jobs = {(e.scope, e.job) for k, e in events.items() if k in present}
    candidates = _recorded(st) | set(st.get("failure_evidence", {}))
    candidates.update(head["key"] for head in st.get("failure_heads", {}).values())
    discard = set()
    for key in candidates - present:
        event = parse(key)
        if not event:
            continue
        if event.scope:
            if _gone(event, fresh, rows) or event.seq < st.get("retry_epochs", {}).get(event.target, 0):
                discard.add(key)
            continue
        old = st.get("failure_evidence", {}).get(key)
        if old:
            if old["scope"] in fresh:
                discard.add(key)
            elif (old["scope"], event.job) in present_jobs:
                # 同一清单已有明确的另一尝试，迟到的裸键不能再迁到它。
                discard.add(key)
        elif online and lanes and all(_complete(ln) and not ln.get("sync_cached") for ln in lanes):
            discard.add(key)
    changed |= _retire(st, discard)
    return _compact(st, present) or changed


def receipts(st: dict, keys: Iterable[str], channel: str) -> set[str]:
    """两条渠道在各自送达后用原事件键确认。过期或已替换的迁移来源随渠道一起回收。"""
    accepted = {canonical(st, k) for k in keys if not obsolete(st, k)}
    migrated = st.get("failure_migrations") or {}
    for key in accepted & migrated.keys():
        if channel in migrated[key]:
            migrated[key].remove(channel)
            if not migrated[key]:
                del migrated[key]
    _clean_migrations(st)
    return accepted
