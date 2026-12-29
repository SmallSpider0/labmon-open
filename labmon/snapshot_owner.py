"""工作台全局快照的唯一写端。主机锁、项目登记锁在外，快照锁是不可重入的叶子锁。

局部回执按位置和字段压缩到下一次全量提交。远端登记的短期保护单独计时。
锁内只操作本机文件和私有副本，调用方传入本机租约判断与规范登记键。
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from . import state
from .worker import osutil, pure as WP

Key = Callable[[str, str | None], str]
Primary = Callable[[], bool]
_REMOVED = "removed_regs.json"
_OWNER = "snapshot.owner.json"
_TTL = 90
_ALERTS = ("alerts", "alert_msgs", "alert_msgs_i18n", "alert_items", "pool_alerts", "pool_alerts_i18n")


class Superseded(Exception):
    """已有另一轮发布成功，需从新基线再采。"""


@dataclass(frozen=True)
class Baseline:
    epoch: str
    rev: int
    full_rev: int


def _sig(path: Path) -> list | None:
    try:
        sig = WP.file_sig(path, strict=True)
        return list(sig) if sig else None
    except FileNotFoundError:
        return None


def _metadata(path: Path) -> dict | None:
    missing = object()
    m = state.load_json_strict(path, missing)
    if m is missing:
        return None
    _validate(m)
    return m


def _validate(m: dict) -> None:
    if (not isinstance(m, dict) or not isinstance(m.get("epoch"), str) or not m["epoch"]
            or not isinstance(m.get("rev"), int) or not isinstance(m.get("full_rev"), int)
            or not 0 <= m["full_rev"] <= m["rev"] or not isinstance(m.get("recent"), dict)
            or not isinstance(m.get("changes"), dict) or not {"sig", "last_full_at", "pending"} <= m.keys()):
        raise ValueError("全局快照协调记录损坏")
    sig = m["sig"]
    if ((sig is not None and (not isinstance(sig, list) or len(sig) != 3 or not all(isinstance(v, int) for v in sig)))
            or (sig is None and m["full_rev"]) or (sig is not None and not isinstance(m["last_full_at"], (float, int)))
            or any(not isinstance(e, dict) or not isinstance(e.get("queue"), dict) or "t" not in e for e in m["recent"].values())
            or any(not isinstance(c, dict) or not isinstance(c.get("rev"), int) or not m["full_rev"] < c["rev"] <= m["rev"]
                   or not {"entry", "drop", "summary"}.intersection(c) for c in m["changes"].values())):
        raise ValueError("全局快照协调记录无效")


def last_full_at() -> int | None:
    """只读健康时间。旧快照首次局部更新前即固定原修改时刻。"""
    path = state.overview_snapshot_path()
    try:
        stamp = path.stat().st_mtime
        m = _metadata(path.with_name(_OWNER))
        return round(stamp if m is None else m["last_full_at"])
    except (OSError, ValueError, TypeError):
        return None


def _snapshot(path: Path) -> dict:
    data = state.load_json_strict(path, None)
    if not isinstance(data, dict) or any(k in data and not isinstance(data[k], list) for k in ("regs", "projects")):
        raise ValueError("全局快照缺失或损坏")
    return data


def _finish(path: Path, target: dict, removed: dict | None) -> None:
    if removed is not None:
        state.save_json(path.with_name(_REMOVED), removed)
    state.save_json(path.with_name(_OWNER), target)


def _recover(path: Path, meta: dict, sig: list | None) -> dict:
    """替换前退出可中止，替换后退出只补交撤销表和元数据。无快照改动时直接重放。"""
    pending = meta["pending"]
    if not isinstance(pending, dict) or not {"target", "removed"} <= pending.keys():
        raise ValueError("待提交记录损坏")
    target = pending["target"]
    _validate(target)
    if (target["pending"] is not None or target["epoch"] != meta["epoch"] or target["rev"] != meta["rev"] + 1
            or pending["removed"] is not None and not isinstance(pending["removed"], dict)):
        raise ValueError("待提交记录与当前代次不符")
    if sig == target["sig"]:
        _finish(path, target, pending["removed"])
        return target
    if sig != meta["sig"]:
        raise ValueError("全局快照与待提交的新旧签名均不符")
    meta["pending"] = None
    state.save_json(path.with_name(_OWNER), meta)
    return meta


class _Writer:
    def __init__(self, path: Path, primary: Primary, *, collecting: bool):
        self.path, self.primary = path, primary
        self.owner = path.with_name(_OWNER)
        old = _metadata(self.owner)
        sig = _sig(path)
        self.disk = None
        if old is not None and old["pending"] is not None:
            old = _recover(path, old, sig)
        elif old is None or sig != old["sig"]:
            # 局部回执不能替代消失的全量快照。采集换代后，旧候选会被 publish 拒绝。
            if old is not None and sig is None and not collecting:
                raise ValueError("全局快照已删除，需重新采集")
            if sig is not None:
                self.disk = _snapshot(path)
                if _sig(path) != sig:
                    raise ValueError("读取时全局快照已变动")
            if old is not None:
                logging.getLogger(__name__).warning("全局快照被外部替换或删除，重新建立采集基线")
            old = dict(epoch=uuid.uuid4().hex, rev=0, full_rev=0, sig=sig, pending=None,
                       last_full_at=sig[1] / 1e9 if sig else None, recent={}, changes={})
            state.save_json(self.owner, old)
        self.old: dict = old
        self.meta: dict = dict(self.old, rev=self.old["rev"] + 1, changes=dict(self.old["changes"]),
                              recent=dict(self.old["recent"]))
        self.removed = state.load_json_strict(path.with_name(_REMOVED), {})
        self.before = self.removed.copy()

    def current(self) -> dict | None:
        if self.disk is None and self.old["sig"] is not None:
            self.disk = _snapshot(self.path)
        return self.disk

    def commit(self, snap: dict | None = None, *, full_clock: Callable[[], float] | None = None) -> bool:
        """先备好同目录新文件。待提交记录只存目标元数据与有变更的撤销表。"""
        tmp = self.path.with_name(".snapshot.json.tmp")
        try:
            if snap is not None:
                self.meta["sig"] = list(state.save_json(tmp, snap, with_sig=True) or ())
            if _sig(self.path) != self.old["sig"]:
                raise ValueError("提交时全局快照已变动")
            if not self.primary():
                return False
            if full_clock:
                self.meta.update(full_rev=self.meta["rev"], last_full_at=full_clock(), changes={})
            removed = self.removed if self.removed != self.before else None
            if snap is None and removed is None:
                state.save_json(self.owner, self.meta)
                return True
            pending = dict(target=self.meta, removed=removed)
            state.save_json(self.owner, dict(self.old, pending=pending))
            if snap is not None:
                if not self.primary():
                    state.save_json(self.owner, self.old)
                    return False
                os.replace(tmp, self.path)
            _finish(self.path, self.meta, removed)
            return True
        finally:
            if snap is not None:
                tmp.unlink(missing_ok=True)


@contextmanager
def _locked(is_primary: Primary, *, collecting: bool = False) -> Iterator[_Writer | None]:
    if not is_primary():
        yield None
        return
    path = state.overview_snapshot_path()
    with state._lock(path):
        with osutil.file_lock(path.with_suffix(".lock")):
            yield _Writer(path, is_primary, collecting=collecting) if is_primary() else None


def begin_collect(*, is_primary: Primary) -> Baseline | None:
    with _locked(is_primary, collecting=True) as w:
        if not w:
            return None
        m = w.old
        return Baseline(m["epoch"], m["rev"], m["full_rev"])


def removed_reg_key(host: str, home: str | None, path: str) -> tuple[str, str, str]:
    return host, str(home or "").rstrip("/"), WP.path_key(path)


def _removed_key(row: dict, q: dict) -> tuple[str, str, str]:
    return removed_reg_key(row["host"], row.get("home"), WP.list_path(q["root"], q["jobs"]))


def _encode(key: tuple) -> str:
    return json.dumps(key, ensure_ascii=False)


def _filter(regs: list[dict], removed: dict, t: float = 0, grace: float | None = None) -> tuple[list[dict], set]:
    """仅成功发布的真实观测确认撤销。项目车道仍按原宽限读取撤销表。"""
    active = {tuple(json.loads(k)): m for k, m in removed.items()}
    if not active:
        return regs, set()
    groups: dict = {}
    for k in active:
        groups.setdefault(k[:2], set()).add(k)
    out = []
    for r in regs:
        keys = groups.get(removed_reg_key(r["host"], r.get("home"), "")[:2])
        if not keys or r.get("queues") is None or r.get("standalone"):
            out.append(r)
            continue
        pairs = [(_removed_key(r, q), q) for q in r["queues"]]
        if grace is not None and not r.get("stale"):
            for k in keys.difference(k for k, _ in pairs):
                m = active[k]
                if t > m["t"] and "confirmed" not in m:
                    removed[_encode(k)] = dict(m, confirmed=t)
        out.append(dict(r, queues=[q for k, q in pairs if k not in active]))
    if grace is not None:
        for key, mark in list(removed.items()):
            if mark.get("confirmed") is not None and t - mark["confirmed"] >= grace:
                del removed[key]
    return out, set(active)


def removed_regs(regs: list[dict], t: float, *, grace: float) -> tuple[list[dict], set]:
    return _filter(regs, state.load_json_strict(state.state_dir() / _REMOVED, {}), t)


def _slot(row: dict, q: dict, reg_key: Key) -> str:
    return _encode((reg_key(row["host"], row.get("home")), WP.list_key(q["root"], q["jobs"])))


def _identity(q: dict) -> tuple:
    return q.get("project"), q.get("shared"), (q.get("joint") or {}).get("id")


def _home(row: dict) -> str:
    return (row.get("home") or "").rstrip("/")


def _matches(row: dict, q: dict, entry: dict) -> bool:
    return (_identity(q) == _identity(entry["queue"]) and
            (not _home(row) or not _home(entry) or _home(row) == _home(entry)))


def copy_regs(regs: list) -> list:
    return [dict(r, queues=[dict(q) for q in r["queues"]]) if r.get("queues") is not None else dict(r) for r in regs]


class _Regs:
    """位置只认规范主机与清单路径。项目和联合代次用于核实身份，不能让同位置并存两条。"""
    def __init__(self, regs: list, reg_key: Key):
        self.regs, self.key = regs, reg_key
        self.rows = {reg_key(r["host"], r.get("home")): r for r in regs}
        self.slots = {_slot(r, q, reg_key): (r, i) for r in regs for i, q in enumerate(r.get("queues") or [])}

    def find(self, slot: str) -> tuple[dict, dict] | None:
        if slot in self.slots:
            r, i = self.slots[slot]
            return r, r["queues"][i]
        return None

    def put(self, entry: dict, *, observed: bool = False) -> None:
        host, q = entry["host"], dict(entry["queue"])
        key = self.key(host, entry.get("home"))
        slot = _slot(entry, q, self.key)
        row: dict | None = self.rows.get(key)
        if row is None:
            row = {"host": host, "label": entry.get("label") or host, "state": "pool" if entry.get("is_pool") else "active",
                   "returned": None, "home": entry.get("home"), "standalone": bool(entry.get("standalone")),
                   "stale": False, "t": q.get("added_t"), "queues": []}
            if entry.get("short"):
                row["short"] = entry["short"]
            if entry.get("pool_id"):
                row["pool_id"] = entry["pool_id"]
            elif entry.get("platform_pool"):
                row["pool"] = entry["platform_pool"]
            self.rows[key] = row
            self.regs.append(row)
        if slot in self.slots:
            r, i = self.slots[slot]
            cur = r["queues"][i]
            if _matches(r, cur, entry):
                merged = {**cur, **q}
                if observed:
                    for field in ("empty", "sleeping", "gpus"):
                        if field in cur:
                            merged[field] = cur[field]
                q = merged
            r["queues"][i] = q
        else:
            if row.get("queues") is None:
                row["queues"] = []
            self.slots[slot] = (row, len(row["queues"]))
            row["queues"].append(q)


def recent_regs_view() -> dict:
    m = _metadata(state.state_dir() / _OWNER)
    return m["recent"] if m else {}


def _overlay(index: _Regs, recent: dict, t: float) -> dict:
    """在补入任何回执前建立真实观测索引。返回未确认的保护项，预览不消费。"""
    if not recent:
        return {}
    peers = {(_home(r), WP.list_key(q["root"], q["jobs"]), _identity(q)): r["host"]
             for r in index.regs if not r.get("stale") and not r.get("standalone") and _home(r)
             for q in r.get("queues") or []}
    keep = {}
    for slot, e in recent.items():
        if t - e["t"] > _TTL:
            continue
        q = e["queue"]
        hit = index.find(slot)
        if hit and _matches(*hit, e):
            r, cur = hit
            # 旧代次的同名登记仍可提供运行状态，不能据此结束新登记保护。
            stale = r.get("stale") or (isinstance(cur.get("added_t"), (int, float)) and cur["added_t"] < q["added_t"])
            compensate = q.get("auto_expand") and not cur.get("auto_expand") and (stale or (r.get("t") or 0) < e["t"])
            if compensate:
                cur["auto_expand"] = True
            if "per_host" in q and (stale or "per_host" not in cur or e.get("limit_rev")):
                cur["per_host"] = q["per_host"]
            if not stale and not compensate:
                continue
        elif not hit and not e.get("standalone") and peers.get((_home(e), WP.list_key(q["root"], q["jobs"]), _identity(q))):
            continue
        else:
            index.put(e)
        keep[slot] = e
    return keep


def merge_recent_regs(regs: list[dict], t: float, *, reg_key: Key) -> list[dict]:
    recent = recent_regs_view()
    if recent:
        regs[:] = copy_regs(regs)
        _overlay(_Regs(regs, reg_key), recent, t)
    return regs


def _forget(w: _Writer, target: dict, reg_key: Key, t: float, *, peer_only: bool, remember: bool) -> None:
    meta = w.meta
    slot = _slot(target, target, reg_key)
    if peer_only:
        for k, e in list(meta["recent"].items()):
            if (k != slot and not e.get("standalone") and _home(target) and _home(e) == _home(target)
                    and WP.same_list(e["queue"], target["root"], target["jobs"])):
                del meta["recent"][k]
                meta["changes"][k] = dict(rev=meta["rev"], drop=e)
    else:
        meta["recent"].pop(slot, None)
        meta["changes"][slot] = dict(rev=meta["rev"], drop=target)
    key = _encode(_removed_key(target, target))
    if remember:
        w.removed[key] = {"t": t}
    elif peer_only:
        w.removed.pop(key, None)


def forget_registration(target: dict, t: float, *, reg_key: Key, is_primary: Primary, peer_only: bool = False,
                        remember_removal: bool = False, prune_snapshot: bool = False) -> None:
    with _locked(is_primary) as w:
        if w:
            _forget(w, target, reg_key, t, peer_only=peer_only, remember=remember_removal)
            snap = w.current() if prune_snapshot else None
            if snap and snap.get("regs"):
                snap["regs"], _ = _filter(snap["regs"], w.removed)
            w.commit(snap)


def _stage(regs: list, entries: list, reg_key: Key) -> list:
    index = _Regs(regs, reg_key)
    for e in entries:
        index.put(e)
    return regs


def apply_registration_batch(snap: dict | None, entries: list, *, reg_key: Key, is_primary: Primary) -> None:
    """联合索引提交后，同批撤销源登记并加入目标登记；锁外才更新调用方视图。"""
    if not entries:
        return
    with _locked(is_primary) as w:
        if not w:
            return
        disk = w.current()
        meta = w.meta
        entries = list(entries)
        for i, e in enumerate(entries):
            q = e["queue"]
            if e.get("source"):
                target = dict(host=e["source"], home=e["home"], root=q["root"], jobs=q["jobs"])
                _forget(w, target, reg_key, e["t"], peer_only=False, remember=True)
            w.removed.pop(_encode(_removed_key(e, q)), None)
            slot = _slot(e, q, reg_key)
            previous = meta["changes"].get(slot, {})
            prior = previous.get("entry")
            if prior and "per_host" not in q and "per_host" in prior["queue"] and _matches(e, q, prior):
                e = entries[i] = dict(e, queue=dict(q, per_host=prior["queue"]["per_host"]), limit_rev=previous["rev"])
            meta["recent"][slot] = e
            meta["changes"][slot] = dict(rev=meta["rev"], entry=e, registered=meta["rev"])
        if disk is not None:
            regs, _ = _filter(disk.get("regs") or [], w.removed)
            disk["regs"] = _stage(regs, entries, reg_key)
        if not w.commit(disk):
            return
    if snap is not None:
        regs, _ = _filter(snap.get("regs") or [], w.removed)
        snap["regs"] = _stage(copy_regs(regs), entries, reg_key)


def record_registration(snap: dict | None, entry: dict, *, reg_key: Key, is_primary: Primary, persist: bool) -> None:
    if persist:
        apply_registration_batch(snap, [entry], reg_key=reg_key, is_primary=is_primary)
    elif snap is not None:
        snap["regs"] = _stage(copy_regs(snap.get("regs") or []), [entry], reg_key)


def update_limit(target: dict, limit: int | None, *, reg_key: Key, is_primary: Primary) -> None:
    with _locked(is_primary) as w:
        if not w:
            return
        disk = w.current()
        slot = _slot(target, target, reg_key)
        key = reg_key(target["host"], target.get("home"))
        rows = [r for r in (disk or {}).get("regs") or () if reg_key(r["host"], r.get("home")) == key]
        hit = _Regs(rows, reg_key).find(slot)
        meta = w.meta
        e = meta["recent"].get(slot)
        if hit:
            r, q = hit
        elif e:
            r, q = e, e["queue"]
        else:
            return
        if not _matches(r, q, dict(target, queue=target)) or any(
                target.get(k) is not None and target[k] != q.get(k) for k in ("key", "added_t")):
            return
        entry = dict(host=r["host"], home=r.get("home"), standalone=r.get("standalone"),
                     label=r.get("label"), pool_id=r.get("pool_id"), is_pool=r.get("state") == "pool",
                     queue=dict(q, per_host=limit))
        if e and _matches(r, q, e):
            entry = dict(e, queue=dict(e["queue"], per_host=limit), limit_rev=meta["rev"])
            meta["recent"][slot] = entry
        if hit:
            q["per_host"] = limit
        registered = meta["changes"].get(slot, {}).get("registered", 0)
        meta["changes"][slot] = dict(rev=meta["rev"], entry=entry, limit=limit, registered=registered)
        w.commit(disk if hit else None)


def _alerts(projects: list, changes: dict) -> None:
    for i, row in enumerate(projects):
        if (patch := changes.get(row["id"])) is not None:
            projects[i] = {**{k: v for k, v in row.items() if k not in _ALERTS}, **patch}


def replace_project_alerts(pid: str, summary: dict, *, is_primary: Primary) -> None:
    with _locked(is_primary) as w:
        if not w:
            return
        snap = w.current()
        patch = {k: summary[k] for k in _ALERTS if k in summary}
        if snap is not None and any(p.get("id") == pid for p in snap.get("projects") or []):
            _alerts(snap["projects"], {pid: patch})
        else:
            snap = None
        w.meta["changes"][_encode(("alerts", pid, "summary"))] = dict(rev=w.meta["rev"], pid=pid, summary=patch)
        w.commit(snap)


def _replay(index: _Regs, projects: list, changes: dict, baseline: Baseline) -> None:
    alerts = {}
    drops = set()
    for slot, change in changes.items():
        if change["rev"] <= baseline.rev:
            continue
        if "pid" in change:
            alerts[change["pid"]] = change["summary"]
        elif "drop" in change:
            drops.add(slot)
        else:
            entry = change["entry"]
            hit = index.find(slot)
            if "limit" in change and hit and change.get("registered", 0) <= baseline.rev:
                if _matches(*hit, entry):
                    hit[1]["per_host"] = change["limit"]
            else:
                index.put(entry, observed=True)
    if drops:
        for r in index.regs:
            if r.get("queues"):
                r["queues"] = [q for q in r["queues"] if _slot(r, q, index.key) not in drops]
    if alerts:
        _alerts(projects, alerts)


def publish(candidate: dict, baseline: Baseline, *, reg_key: Key, is_primary: Primary, grace: float,
            clock: Callable[[], float], observed: list | None = None) -> dict | None:
    """候选里的预览登记不能充当远端确认。仅本轮成功替换后才消费保护项与变更。"""
    with _locked(is_primary, collecting=True) as w:
        if not w:
            return None
        meta = w.meta
        if baseline.epoch != meta["epoch"] or baseline.full_rev != meta["full_rev"]:
            raise Superseded
        rows = copy_regs(candidate["regs"] if observed is None else observed)
        regs, _ = _filter(rows, w.removed, candidate["generated"], grace)
        snap = dict(candidate, regs=regs, projects=list(candidate["projects"]))
        if meta["recent"] or baseline.rev != w.old["rev"]:
            index = _Regs(regs, reg_key)
            # 采集开始后新登记的同名清单，不能被本轮更早读到的状态确认。
            t = clock()
            fresh = {k: e for k, e in meta["recent"].items()
                     if meta["changes"].get(k, {}).get("registered", 0) > baseline.rev and t - e["t"] <= _TTL}
            meta["recent"] = {**_overlay(index, meta["recent"], t), **fresh}
            _replay(index, snap["projects"], meta["changes"], baseline)
        return snap if w.commit(snap, full_clock=clock) else None
