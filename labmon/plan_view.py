"""看板计划投影入口。只对同盘快照选版，保留原探针与 worker 状态。"""
import re

from . import caps
from .worker import plan_view as protocol, pure as WP
from .worker.pure import _num

INVALID_REASONS = ("conflict", "job_policy")


def clock_skew(entry: dict) -> float:
    return _num(entry.get("clock_skew")) or 0


def queued_times(row: dict, offset: float) -> dict:
    """把排队行换算到看板时钟。共享排期取发布机偏差，联合私有行已在投影时换算。"""
    skew = WP.plan_skew(row, offset)
    if not skew:
        return row
    return dict(row, **{k: row[k] - skew for k in ("t0", "t1") if WP._fin(row.get(k))})


def _handoff(entries: dict) -> tuple[dict, set]:
    """选版前撤掉已转换清单的旧来源，防止旧行先占去重键。不同盘的同名任务互不影响。"""
    from . import joint, state
    index = state.cached_json(joint.index_file()) or {}
    converted = {(caps.norm_shared_home_path(home), reg["project"], WP.list_key(reg["root"], reg["jobs"])): rid
                 for home, disk in index.items() for rid, item in disk["lists"].items()
                 if item.get("source") for reg in (item["reg"],)}
    if not converted:
        return entries, set()
    old: dict = {}
    current: set = set()
    out = dict(entries)
    for hid, entry in entries.items():
        home = caps.shared_home_of_entry(entry) or caps.norm_shared_home_path(entry.get("home"))
        if not home or not entry.get("status"):
            continue

        def target(lane: dict) -> str | None:
            jobs = lane.get("queue") or lane.get("jobs")
            if not lane.get("root") or not isinstance(jobs, str):
                return None
            return converted.get((home, lane.get("project"), WP.list_key(lane["root"], jobs)))

        def keep(lane: dict) -> bool:
            rid = target(lane)
            return not rid or lane.get("joint") == rid

        st = entry["status"]
        updates = {}
        for field in ("todo", "waiting", "shared_lists"):
            if st.get(field):
                kept = [lane for lane in st[field] if keep(lane)]
                if len(kept) != len(st[field]):
                    updates[field] = kept
        plan = st.get("plan") or {}
        lanes = []
        for lane in plan.get("lanes") or ():
            rid = target(lane)
            if rid and lane.get("joint") != rid:
                old.setdefault(hid, set()).add(rid)
                continue
            if rid:
                current.add(rid)
            lanes.append(lane)
        if hid in old:
            updates["plan"] = dict(plan, lanes=lanes)
        if updates:
            out[hid] = dict(entry, status=dict(st, **updates))
    return out, {h for h, ids in old.items() if ids & current}


def by_host(entries: dict, skews: dict | None = None) -> dict:
    entries, superseded = _handoff(entries)
    states = {h: e["status"] for h, e in entries.items() if isinstance(e.get("status"), dict)
              and not e.get("_plan_selected")}
    if not states:
        return entries
    homes = {h: caps.shared_home_of_entry(entries[h]) for h in states}
    offline = {h for h in states if entries[h].get("worker_up") is False
               or any(entries[h].get(k) for k in ("stale", "error", "returned", "stopped", "lan_off"))}
    out = dict(entries)
    offsets = {h: (skews or {}).get(h, clock_skew(entries[h])) for h in states}
    for h, st in protocol.project(states, homes, offline, offsets, superseded=superseded).items():
        view = {k: v for k, v in st.items() if k not in ("plan_peers", "plan_index")}
        out[h] = dict(entries[h], status=view, _plan_selected=True)
    return out


def hosts(entries: list, skews: dict | None = None) -> list:
    projected = by_host({e["id"]: e for e in entries if e.get("id")}, skews)
    return [projected.get(e.get("id"), e) for e in entries]


def version(st: dict) -> str | None:
    """页面只用不透明版本，旧状态和未知格式均不透传原始标识。"""
    meta = st.get("plan_meta") or {}
    if meta.get("plan_version"):
        parts = [meta.get("component_id"), meta["plan_version"]]
        if meta.get("stale_reason") in INVALID_REASONS:
            parts.append(meta["stale_reason"])
        return protocol.digest(parts)
    return None


def queue_key(home: str | None, hid: str | None, lane: dict, job: dict, index: int | None = None) -> tuple:
    """同盘清单按逻辑行归并。独立请求按主机和请求标识区分，缺标识时用本轮序号或对象标识。"""
    project, path, name = protocol.row_key(lane, job)
    if path:
        return home, project, path, name
    request = job.get("id") or job.get("key") or lane.get("id") or lane.get("key")
    if not request:
        request = ("waiting", index) if index is not None else id(job)
    return (hid, request), project, path, name


class QueueRows:
    """按盘归并未执行任务。保留各机等待证据，未来落点只取已选版本。"""

    def __init__(self, entries: dict) -> None:
        self.hosts = by_host(entries)
        self.pending: dict = {}
        self.blocked: set = set()
        self.consumers: dict = {}
        self.versions = protocol.joint_versions((e.get("status") or {} for e in self.hosts.values()))
        self.generation = self.versions[0]
        self.backlog: dict = {}
        self._homes = {h: caps.shared_home_of_entry(e) or (h if caps.caps_of_entry(e).home[0] == "local" else "")
                       for h, e in self.hosts.items()}
        for hid, e in sorted(self.hosts.items()):
            st = e.get("status") or {}
            for job in st.get("running") or ():
                self.blocked.add(self.key(hid, job, job))
            for project, path, name in protocol.unavailable_rows(st):
                self.blocked.add((self._homes[hid] if path else hid, project, path, name))
            for sl in st.get("shared_lists") or ():
                rid = sl.get("joint")
                if not rid or sl.get("drain") or not WP.consumes(st, WP.DOMAIN, sl.get("project"), joint={"id": rid}):
                    continue
                gen = sl.get("generation") or 0
                self.consumers.setdefault(rid, {})[hid] = gen
        for hid, e in sorted(self.hosts.items()):
            if e.get("error") or e.get("worker_up") is False or e.get("returned") or e.get("stale"):
                continue
            self._scan(hid, e.get("status") or {})

    def key(self, hid: str, lane: dict, job: dict) -> tuple:
        return queue_key(self._homes[hid], hid, lane, job)

    def _row(self, key: tuple, lane: dict) -> dict | None:
        if key in self.blocked or not key[-1] or WP.is_hold(key[-1]):
            return None
        if not protocol.current_row(lane, key[-1], self.versions):
            return None
        if key not in self.pending:
            self.pending[key] = dict(lane=lane, waiting=[], hosts=set())
        return self.pending[key]

    def _scan(self, hid: str, st: dict) -> None:
        for lane in st.get("todo") or ():
            prefix = self.key(hid, lane, lane)[:-1]
            for name in lane.get("jobs") or ():
                row = self._row((*prefix, name), lane)
                if row is not None:
                    row["hosts"].add(hid)
                    if "todo" not in row and lane.get("shared"):
                        pid = lane["shared"]
                        self.backlog[pid] = self.backlog.get(pid, 0) + 1
                    row["todo"] = lane
                    if name in (lane.get("migrations") or {}):
                        row["migration"] = lane["migrations"][name]
                    lower = (lane.get("admit_overrun_min") or {}).get(name)
                    if lower:
                        row["admit_overrun_min"] = max(lower, row.get("admit_overrun_min", 0))
        for i, w in enumerate(st.get("waiting") or ()):
            row = self._row(queue_key(self._homes[hid], hid, w, w, i), w)
            if row is not None:
                row["hosts"].add(hid)
                row["waiting"].append((hid, w))
        for lane in (st.get("plan") or {}).get("lanes") or ():
            for job in lane.get("jobs") or ():
                if job.get("run"):
                    continue
                row = self._row(self.key(hid, lane, job), lane)
                if row is not None:
                    row["hosts"].add(hid)

    def counts(self, members: set, pools: set, projects: set | None = None) -> dict:
        """普通任务分别计未开跑的预测行和有排位的等待行，只有联合清单跨机归并。"""
        counts: dict = {}
        for (_, project, _, _), row in self.pending.items():
            if not row["lane"].get("joint"):
                continue
            if not row["hosts"].intersection(members) and row["lane"].get("shared") not in pools:
                continue
            pair = counts.setdefault(project, [0, 0])
            pair[0] += 1
            pair[1] += any(w.get("pos") and (h in members or w.get("shared") in pools) for h, w in row["waiting"])
        # 普通推演行不单独引入看板外的项目。
        scope = projects.union(counts) if projects is not None else None
        for hid in members:
            st = self.hosts.get(hid, {}).get("status") or {}
            for lane in (st.get("plan") or {}).get("lanes") or ():
                if not lane.get("joint") and (scope is None or lane.get("project") in scope):
                    counts.setdefault(lane.get("project"), [0, 0])[0] += sum(
                        1 for job in lane.get("jobs") or () if not job.get("run"))
            for w in st.get("waiting") or ():
                if not w.get("joint") and w.get("pos") and (scope is None or w.get("project") in scope):
                    counts.setdefault(w.get("project"), [0, 0])[1] += 1
        return counts


def _renew_cut(entry: dict) -> int | None:
    window = (entry.get("renew") or {}).get("forecast_window")
    if window and WP.renew_resume((entry.get("status") or {}).get("overrides") or (), window):
        return round(window[0])
    return None


def clean_renew_lane(lane: dict, entry: dict, *, deadlines: list[int] | None = None) -> None:
    """旧 worker 全部升级后可删。只清理续租截止本身造成的推演结论，保留实际等待原因。"""
    if not deadlines:
        at = _renew_cut(entry)
        if at is None:
            return
        deadlines = [at]
    rs = lane.get("eta_reasons") or []
    cuts = [r for r in rs if r.get("k") == "host_cut"]
    if cuts and any(r.get("at") not in deadlines or r.get("n", 1) > len(deadlines) for r in cuts):
        return
    if cuts:
        rest = [r for r in rs if r not in cuts]
        if rest:
            lane["eta_reasons"] = rest
        else:
            lane.pop("eta_reasons", None)
    if not lane.get("stuck_dep") and re.fullmatch(
            r"一直排不上，截止前跑不完|推演到 [0-9]+ 天后还没轮到（最后一次：截止前跑不完）", lane.get("stuck") or ""):
        lane["stuck"] = None


def is_paused_stuck_reason(reason: object, *, stuck_dep: object = None) -> bool:
    """判断一条推演 stuck 原因是否属于「领清单主机无容量 / 被临时指令挡住」的 fallback（#1200）。
    若存在 stuck_dep（依赖/占位/成组阻塞）或属于其他真实失败/缺估时/放不下原因，一律返回 False，不误删真实告警。"""
    if stuck_dep or not isinstance(reason, str) or not reason:
        return False
    return ("领这条共享清单的主机都没报能接多少" in reason) or ("都被临时指令挡住" in reason)
