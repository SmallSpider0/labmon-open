"""看板计划投影入口。只对同盘快照选版，保留原探针与 worker 状态。"""
import re
from collections import Counter
from functools import cached_property
from typing import Callable, TypedDict

from . import caps
from .worker import common as WC, plan_view as protocol, pure as WP, runtime as RT
from .worker.pure import _num

INVALID_REASONS = ("conflict", "job_policy")


def clock_skew(entry: dict) -> float:
    return _num(entry.get("clock_skew")) or 0


def queued_times(row: dict, offset: float) -> dict:
    """把排队行换算到看板时钟。共享排期取发布机偏差，联合私有行已在投影时换算。"""
    skew = WP.plan_skew(row, offset)
    if not skew:
        return row
    return dict(row, **WP.run_fields(row, skew), **{k: row[k] - skew for k in ("t0", "t1") if WP._fin(row.get(k))})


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
            protocol.strip_aggregate(updates, st.get("plan_meta") or {}, "handoff")
        if updates:
            out[hid] = dict(entry, status=dict(st, **updates))
    return out, {h for h, ids in old.items() if ids & current}


def offline(entry: dict) -> bool:
    return entry.get("worker_up") is False or any(entry.get(k) for k in ("stale", "error", "returned", "stopped", "lan_off"))


def by_host(entries: dict, skews: dict | None = None) -> dict:
    entries, superseded = _handoff(entries)
    states = {h: e["status"] for h, e in entries.items() if isinstance(e.get("status"), dict)
              and not e.get("_plan_selected")}
    if not states:
        return entries
    homes = {h: caps.shared_home_of_entry(entries[h]) for h in states}
    unavailable = {h for h in states if offline(entries[h])}
    out = dict(entries)
    offsets = {h: (skews or {}).get(h, clock_skew(entries[h])) for h in states}
    for h, st in protocol.project(states, homes, unavailable, offsets, superseded=superseded).items():
        view = {k: v for k, v in st.items() if k not in ("plan_peers", "plan_index")}
        planner = (st.get("plan_meta") or {}).get("planner_host")
        out[h] = dict(entries[h], status=view, _plan_selected=True, _planner_skew=offsets.get(planner, offsets[h]))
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
        if meta.get("aggregate_strip_reason") not in (None, "not_winner"):
            parts.append(meta["aggregate_strip_reason"])
        return protocol.digest(parts)
    return None


def planner_skew(entry: dict) -> float:
    return entry.get("_planner_skew", clock_skew(entry))


def _plan_base(entry: dict, *, computed: bool = False, require_t: bool = False) -> float | None:
    """投影只换算一次。旧摘要缺起点可用计算时刻，显示计划年龄须有真实起点。"""
    st = entry.get("status") or {}
    stamp = None if computed else _num((st.get("plan") or {}).get("t"))
    if not stamp and not require_t:
        stamp = _num((st.get("plan_meta") or {}).get("computed_at"))
    return stamp - planner_skew(entry) if stamp and stamp > 0 else None


def near_end(entry: dict) -> float | None:
    """只在发布机换算一次，分量内其他机器沿用发布机的近景边界。"""
    covered = _num(entry["status"]["plan_meta"].get("horizon_covered_s"))
    base = _plan_base(entry)
    return base + max(0., covered) if base is not None and covered is not None else None


def partial_meta(entry: dict, far: bool) -> dict:
    meta: dict = {"far_agg": True} if far else {}
    if (end := near_end(entry)) is not None:
        meta["near_end"] = end
    return meta


class FarPlan:
    """选版后只有发布机保有摘要。桶按完成量计数，项目估时已包含近景。"""

    def __init__(self, entry: dict, key: str, data: dict, entries, uncovered=()):
        self.entries = entries
        self.uncovered = uncovered
        self.host = entry.get("id")
        self.key = key
        self.skew = planner_skew(entry)
        self.base = _plan_base(entry)
        self.near = near_end(entry)
        self.data = data
        self.projects = data.get("projects") or {}
        self.step = _num(data.get("step_s")) or 0
        self.component = data.get("scope") == "component"
        self.buckets = data.get("buckets") or ()

    def eta(self, project) -> float | None:
        row = self.projects.get(project) or {}
        end = _num(row.get("eta"))
        return end - self.skew if end and not row.get("overflow") else None

    @cached_property
    def joint_progress(self):
        members = [h for h in self.entries if version(h.get("status") or {}) == self.key]
        states = [h["status"] for h in members]
        evidence = {}
        _, pending = protocol.joint_versions(states, evidence)
        progress = _joint_rows(members, self.base, pending, evidence, self.data)
        covered = {}
        for rid, rows in progress.items():
            project = rows.lane.get("project")
            count = self.projects.get(project, {}).get("joint_counts", {}).get(rid)
            original = rows.published(count, self.data["joint"][rid][1])
            if original is not None:
                covered[project, rid] = original, rows.waiting
        return states, covered

    def project_eta(self, project):
        """旧桶仍按发布时刻截断。追加后即使刚好完工同样多的任务，也不能按总数回退。"""
        if project in self.uncovered:
            return None
        counts = self.projects[project].get("joint_counts")
        if counts:
            _, covered = self.joint_progress
            if any((project, rid) not in covered for rid in counts):
                return None
        return self.eta(project)

    def _bins(self):
        for bucket in self.buckets:
            if self.component:
                slot, count = bucket
                project, pool = None, ""
            else:
                project, pool, slot, count = bucket
            if count <= 0:
                continue
            target = WP.source_host(pool) if WP.is_source(pool) and pool != WP.DOMAIN else self.host
            yield target, project, slot, count

    def intervals(self):
        if self.base is None or self.step <= 0:
            return
        boundary = self.near if self.near is not None else self.base
        for target, project, slot, count in self._bins():
            start = self.base + slot * self.step
            end = self.base + (slot + 1) * self.step
            eta = self.eta(project)
            if eta is not None and start < eta < end:
                end = eta
            if end > max(start, boundary):
                yield target, project, max(start, boundary), end, count

    def scoped_ends(self):
        """整项目 ETA 不拆给单个池。没有分池证据的摘要只归发布机。"""
        targets: dict = {}
        for target, project, _, _ in self._bins():
            targets.setdefault(project, set()).add(target)
        for project in self.projects:
            yield project, targets.get(project, {self.host}), self.project_eta(project)


def far_plans(entries, *, fallback=None):
    """默认只读本轮。显示端显式传入按权限复核的整版引用，绝不写回主机。"""
    entries = tuple(entries)
    for entry in entries:
        st = entry.get("status") or {}
        if not entry.get("_plan_selected") or offline(entry):
            continue
        ref = (fallback or {}).get(entry.get("id"))
        source = ref["source"] if ref else entry
        data = (source["status"].get("plan") or {}).get("aggregate")
        if not data:
            continue
        if (source["status"].get("plan_meta") or {}).get("stale_reason") != "partial" or data.get("schema", 1) != 1:
            continue
        if key := version(st):
            yield FarPlan(source, key, data, entries, (ref or {}).get("uncovered", ()))


def _joint_rows(members, base, pending, evidence, data):
    progress = {rid: _JointRows(evidence[rid], names) for rid, names in pending.items()
                if (rid, "revoked") not in evidence and _joint_eligible(data, evidence[rid])}
    for member in members:
        _note_progress(member, base, progress)
    return progress


def _joint_eligible(data, lane):
    if lane.get("frozen") or lane.get("verify") or lane.get("drain") or not _joint_control(data, lane):
        return False
    stamp = data["joint"][lane["joint"]][2]
    return stamp == lane["ctl"] or stamp == WP.control_stamp(lane["ctl"])


class _JointRows:
    """当前待排只扣最新认领和同版运行。旧清单只供还原发布集合。"""

    def __init__(self, lane, names):
        self.lane = lane
        self.names = names
        self.waiting = names.difference(lane.get("claimed") or ())
        self.early_runs: set = set()
        self.early_claims: set = set()
        self.samples: list = []
        self.planned: set = set()

    def matches(self, row):
        return (row.get("generation") == self.lane.get("generation")
                and protocol.row_key(row, {}) == protocol.row_key(self.lane, {}))

    def sample(self, lane, early):
        if "requirements" not in lane or lane.get("ctl") != self.lane["ctl"]:
            return
        if lane.get("frozen") or lane.get("verify") or lane.get("drain"):
            return
        self.samples.append(lane)
        if early and lane.get("claimed"):
            self.early_claims.update(set(lane["claimed"]).intersection(lane["jobs"]))

    def candidates(self, required):
        yield self.names
        yield required | self.planned
        for lane in self.samples:
            # 每份认领独立还原，避免把不同采样时刻的认领拼成一个版本。
            names = set(lane["jobs"])
            yield names
            names = names - self.early_runs
            yield names
            yield names.difference(lane.get("claimed") or ())

    def published(self, count, digest):
        # W 必须全部在发布集合 P 内。N - P 即使已开跑，也须有发布前运行或认领证据。
        # 历史认领若已释放，该行会回到 W，不能再从当前待排中扣掉。
        required = self.waiting | self.names.difference(self.early_runs, self.early_claims)
        if count is None or len(required) > count:
            return None
        candidates = (required,) if len(required) == count else self.candidates(required)
        for names in candidates:
            if len(names) == count and required <= names and protocol.digest(sorted(names)) == digest:
                return names
        return None


def _matching_rows(progress, items):
    for item in items or ():
        rows = progress.get(item.get("joint"))
        if rows and rows.matches(item):
            yield rows, item


def _note_progress(member, base, progress):
    st = member["status"]
    cutoff = base + clock_skew(member) if base is not None else 0
    sampled = _num(st.get("t")) or 0
    for rows, job in _matching_rows(progress, st.get("running")):
        rows.waiting.discard(job["name"])
        # since 可早于实际开跑。缺 t0 时，只能用已观测到运行的采样时刻。
        if 0 < (_num(job.get("t0")) or sampled) <= cutoff:
            rows.early_runs.add(job["name"])
    for rows, lane in _matching_rows(progress, st.get("todo")):
        rows.sample(lane, 0 < sampled <= cutoff)
    for rows, lane in _matching_rows(progress, protocol._lanes(st)):
        rows.planned.update(j["name"] for j in lane.get("jobs") or () if not j.get("run"))


def _pending_signatures(plan, project):
    """同控制版本的联合清单可用最新待办复核，不能只凭数目接近就认同一批。"""
    summary = plan.projects[project]
    counts = summary.get("joint_counts")
    if not counts or sum(counts.values()) != summary.get("total"):
        return ()
    states, covered = plan.joint_progress
    if not _only_joint(states, project, counts):
        return ()
    names, queued = [], []
    for rid in counts:
        original, current = covered[project, rid]
        names.extend(original)
        queued.extend(current)
    if len(names) != len(set(names)):
        return ()
    candidates = (names,) if len(names) == len(queued) else (names, queued)
    return tuple(protocol.digest(sorted(ns)) for ns in candidates)


def _only_joint(states, project, counts):
    """本版计数覆盖全项目后，还要排除采样间新来的普通车道和未参与估时的联合车道。"""
    return all(lane.get("joint") in counts for st in states for lane in st.get("todo") or ()
               if lane.get("project") == project and lane.get("jobs"))


def project_ends(entries: dict, project: str, *, fallback=None) -> dict:
    """项目页只核对同一分量的待排证据，不改逐行计划。"""
    result = {}
    for plan in far_plans(entries.values(), fallback=fallback):
        if project in plan.projects:
            end = plan.project_eta(project)
            proof = _pending_signatures(plan, project) if end else ()
            result[plan.key] = (plan.projects[project].get("total"), end, *proof)
    return result


def _unplaced(group, visible, covered):
    states = [h["status"] for h in group.values()]
    placed = {protocol.row_key(ln, j) for st in states for ln in protocol._lanes(st)
              for j in ln.get("jobs") or () if j.get("t1")}
    for st in states:
        placed.update(protocol.unavailable_rows(st))
        placed.update(protocol.row_key(j, j) for j in st.get("running") or ())
    versions = protocol.joint_versions(states)
    for h in visible.intersection(group):
        st = group[h]["status"]
        yield from _uncovered_lanes(h, st, placed, covered, versions)


def _uncovered_lanes(h, st, placed, covered, versions):
    key = version(st)
    for lane in st.get("todo") or ():
        p = lane.get("project")
        if (key, p) not in covered and any(
            protocol.current_row(lane, n, versions) and protocol.row_key(lane, {"name": n}) not in placed
            for n in lane.get("jobs") or ()
        ):
            yield h, p


def uncovered_projects(entries, plans, visible):
    """按分量排除已落位、在跑和已认领行。只返回查看者范围内未覆盖的项目。"""
    covered = {(plan.key, p) for plan in plans for p in plan.projects if plan.project_eta(p)}
    missing = set()
    for group in _occ_groups(entries).values():
        st = next(iter(group.values()))["status"]
        if not st["plan_meta"].get("complete"):
            missing.update(_unplaced(group, visible, covered))
    return missing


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
        self.held: set = set()
        self.occ_keys: dict = {}
        self.facts: dict = {}
        self.consumers: dict = {}
        self.versions = protocol.joint_versions((e.get("status") or {} for e in self.hosts.values()))
        self.generation = self.versions[0]
        self.backlog: dict = {}
        self._homes = {h: caps.shared_home_of_entry(e) or (h if caps.caps_of_entry(e).home[0] == "local" else "")
                       for h, e in self.hosts.items()}
        for hid, e in sorted(self.hosts.items()):
            st = e.get("status") or {}
            for job in st.get("running") or ():
                key = self.key(hid, job, job)
                self.blocked.add(key)
                if not key[2]:
                    self.facts.setdefault(hid, []).append((None, key))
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

    def track(self, hid: str, row: dict, lane: dict, job: dict | None = None) -> dict:
        """按各机在跑、计划各自的输出顺序保存完整键摘要，不向占用行写路径。"""
        if hid not in self.hosts:  # 临时主机只展示占用，不参与队列归并和回填。
            return row
        key = self.key(hid, lane, job or {"name": row["n"]})
        if row["st"] in ("plan", "run"):
            keys = self.occ_keys.setdefault(hid, {})
            identity = carry_identity(lane, job or lane)
            token = protocol.digest((key, identity) if row["st"] == "run" else key)
            keys.setdefault(row["st"], []).append(token)
            if row["st"] == "plan" and any(identity):
                keys.setdefault("identity", {})[token] = identity
        else:
            self.facts.setdefault(hid, []).append((row["t1"], key))
        return row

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
                key = (*prefix, name)
                if lane.get("held"):
                    self.held.add((hid, key))
                row = self._row(key, lane)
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
            key = queue_key(self._homes[hid], hid, w, w, i)
            if w.get("held"):
                self.held.add((hid, key))
            row = self._row(key, w)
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


_OCC_GRACE_S = 90
_OCC_TRANSIENT = ("budget", "no_fc", "peer_stale")


def _occ_groups(hosts: list) -> dict:
    """投影已为每个分量选定唯一版本，包括没有落卡的成员。"""
    groups: dict = {}
    for host in hosts:
        if key := version(host.get("status") or {}):
            groups.setdefault(key, {})[host["id"]] = host
    return {frozenset(group): group for group in groups.values()}


class _OccReference(TypedDict):
    plan_t: float
    plan_version: str | None
    until: float


def _occ_reference(group: dict, old: dict, now: float, *, far: bool = False) -> dict | None:
    if far:
        return _far_reference(group, old, now)
    prior = (old.get("occ_meta") or {}).get("fallback", {})
    host = next(iter(group.values()))
    st = host["status"]
    meta = st["plan_meta"]
    ref = prior.get(host["id"])
    if ref:
        if any(prior.get(h) != ref for h in group):
            return None
    else:
        if not meta.get("complete") or meta.get("stale_reason") not in (None, "hit", "soft_throttled"):
            return None
        planner = group.get(meta.get("planner_host"), host)
        stamp = _plan_base(planner)
        if stamp is None:
            return None
        ref = _OccReference(plan_t=stamp, plan_version=version(st), until=stamp + _OCC_GRACE_S)
    return dict(ref) if 0 <= ref["until"] - now <= _OCC_GRACE_S else None


def same_resources(st, before):
    """影响排期的策略和登记身份必须同时没变。"""
    fields = ("job_policy", "shared_scope", "joint_scope", "shared_pools", "job_limit_sources")
    if WP.limit_view(st) != WP.limit_view(before) or any(st.get(k) != before.get(k) for k in fields):
        return False

    def resources(state):
        cards = {(g["i"], g.get("uuid"), g.get("backend")) for g in (state.get("info") or {}).get("gpus") or ()}
        keys = ("pool", "project", "root", "jobs", "joint", "generation", "per_host", "par")
        lists = {tuple(q.get(k) for k in keys): q.get("ctl") for q in state.get("shared_lists") or ()
                 if not q.get("drain") and not q.get("empty")}
        return cards, lists
    cards, current = resources(st)
    prior, old = resources(before)
    return cards == prior and current.keys() == old.keys() and all(WP.control_matches(old[k], v) for k, v in current.items())


def carry_identity(lane, job):
    return [job.get(k, lane.get(k)) for k in ("joint", "generation", "attempt", "attempt_id")]


def _host_pool(host):
    return host.get("pool_id") or (host["status"].get("share") or {}).get("pool")


def active_trials(group):
    active = {}
    for host in group.values():
        for job in host["status"].get("running") or ():
            pool = job.get("pool") or _host_pool(host)
            key = protocol.row_key(job, job)[:2]
            active.setdefault((key, pool), set()).add(WP.base_name(job["name"]))
    return active


def _carry_policy(host, key, pending, row, active):
    h, st = host["id"], host["status"]
    lane = pending.get("todo") or pending["lane"]
    pool = _host_pool(host)
    name = key[-1]
    move = pending.get("migration") or (lane.get("migrations") or {}).get(name)
    if RT.move_block(pool, move):
        return False
    for target, w in pending["waiting"]:
        if RT.move_block(pool, w.get("migration")) or (target == h and WP.policy_wait(w)):
            return False
    return _carry_limit(st, lane, pending, key, active, pool, row)


def _carry_limit(st, lane, pending, key, active, pool, row):
    name = key[-1]
    minutes = (lane.get("admission") or {}).get(name)
    lower = pending.get("admit_overrun_min")
    job = dict(name=name, project=key[1], admit_min=max(minutes or 0, lower or 0) or None)
    rule = st.get("job_policy") or st
    if job["admit_min"] and WP.job_block(rule, job, key[1], lane):
        return False
    limit = WP.run_limits(rule, job, lane)["pool_max_job_min"]
    if limit:
        busy = active.get((key[1:3], pool), ())
        known = (lane.get("known_short") or {}).get(name)
        if RT.canary_block(RT.canary_key(job, limit, known), busy):
            return False
    return _carry_timeout(lane, name, row)


def _carry_timeout(lane, name, row):
    timeout = (lane.get("timeouts") or {}).get(name) or lane.get("timeout_min")
    if timeout and abs((row.get("timeout_at") or 0) - row["t0"] - 60 * timeout) > 1:
        return False
    return not any(k in row for k in ("timeout_at", "timeout_kind", "truncated", "timeout_risk")) or (
        WP._fin(row.get("timeout_at")) and all(k in row for k in ("timeout_risk", "truncated", "natural_t1")))


def carry_allowed(host, key, pending, row, identity, active, now):
    lane = pending.get("todo") or pending["lane"]
    current = carry_identity(lane, lane)
    if identity != current and (identity or any(current)):
        return False
    shared = _host_pool(host) if lane.get("joint") else WP.pause_scope(lane)
    if WP.override_hit(host["status"].get("overrides") or (), key[1], now,
                      kinds=("pause", "target_pause", "drain"), shared=shared):
        return False
    return _carry_policy(host, key, pending, row, active)


def carry_conflict(h, prior, keys, rows, live_keys, plans):
    """新增占卡仍须避让。既有运行也须复核独占，不能沿用另一代的释放时间。"""
    runs = dict(zip(keys.get("run", ()), (r for r in prior if r["st"] == "run")))
    live = iter(live_keys.get("run", ()))
    intervals = []
    for r in rows:
        if r["st"] != "run":
            continue
        before = runs.get(next(live, None))
        same = (before and before["t0"] == r["t0"] and before["g"] == r["g"]
                and before["t1"] >= r["t1"] and protocol.mode(before) == protocol.mode(r))
        lock = protocol.mode(r) or (None if same else "gpu")
        intervals.append((r["t0"], r["t1"], h, r["g"], "run", lock))
    if intervals and plans:
        intervals.extend((r["t0"], r["t1"], h, r["g"], "plan", protocol.mode(r)) for r in plans)
        return protocol.interval_conflict(intervals, cross_only=True)


def _same_plan_member(host: dict, prev: dict) -> bool:
    meta = host["status"]["plan_meta"]
    return meta.get("stale_reason") in _OCC_TRANSIENT and _same_component(meta, prev["status"]["plan_meta"])


def _same_component(meta: dict, previous: dict) -> bool:
    if meta.get("aggregate_strip_reason") or meta.get("job_limits") != previous.get("job_limits"):
        return False
    if meta.get("planner_host") and meta["planner_host"] != previous.get("planner_host"):
        return False
    # 冷启动占位版只有本机输入，此时以投影分组和实际消费关系为准。
    if not meta.get("computed_at") or not previous.get("computed_at"):
        return True
    return (meta.get("component_id") == previous.get("component_id")
            and set(meta.get("input_versions") or ()) == set(previous.get("input_versions") or ()))


def carry_since(now: float | None) -> float:
    return (now or 0) - _OCC_GRACE_S


def _carry_plan(group: dict, occ: dict, old: dict, queues: QueueRows, now: float, since: float) -> bool:
    """只取仍有待办证据的旧行。新事实跨机去重，新增占用与旧排期冲突时整版撤下。"""
    done, unlocated = set(), set()
    for h, host in group.items():
        st = host["status"]
        if any(not j.get("run") for ln in (st.get("plan") or {}).get("lanes") or () for j in ln.get("jobs") or ()):
            return False
        if any(r["st"] == "plan" for r in occ[h]):
            return False
        for end, key in queues.facts.get(h, ()):
            if end is None or end >= since:
                done.add(key)
                if not key[2]:
                    # 老用量和在跑记录可能没有清单定位，只在同盘内避让同名任务。
                    unlocated.add((queues._homes[h], key[1], key[3]))
    pending = {protocol.digest(k): (k, row) for k, row in queues.pending.items()
               if not group.keys().isdisjoint(row["hosts"]) and k not in done and (k[0], k[1], k[3]) not in unlocated}
    active = active_trials(group)
    plans, kept = {}, {}
    for h, host in group.items():
        prior = old["occ"].get(h, ())
        keys = old["occ_meta"].get("keys", {}).get(h, {})
        plans[h], kept[h] = [], []
        for token, r in zip(keys.get("plan", ()), (r for r in prior if r["st"] == "plan")):
            if token not in pending or r["t1"] <= max(now, r["t0"]):
                continue
            key, item = pending[token]
            identity = keys.get("identity", {}).get(token)
            if (h, key) in queues.held or not carry_allowed(
                    host, key, item, r, identity, active, now + clock_skew(host)):
                continue
            plans[h].append(r)
            kept[h].append(token)
            del pending[token]
        if carry_conflict(h, prior, keys, occ[h], queues.occ_keys.get(h, {}), plans[h]):
            return False
    for h, rows in plans.items():
        if rows:
            occ[h].extend(rows)
            keys = queues.occ_keys.setdefault(h, {})
            keys["plan"] = kept[h]
            identities = old["occ_meta"]["keys"][h].get("identity")
            if identities:
                keys["identity"] = identities
    return any(plans.values())


def _far_reference(group, old, now):
    """只存一次原发布者的摘要和时钟，不从上轮采集时刻重新起算。"""
    meta = next(iter(group.values()))["status"]["plan_meta"]
    planner = meta.get("planner_host")
    if planner not in group:
        return None
    prior = (old.get("occ_meta") or {}).get("far_fallback", {}).get(planner)
    if prior:
        return prior if 0 < prior["until"] - now <= WC.FORECAST_FRESH_S else None
    host = group[planner]
    meta = host["status"]["plan_meta"]
    plan = next(far_plans([host]), None)
    at = _plan_base(host, computed=True)
    if not plan or not at or not 0 <= now - at < WC.FORECAST_FRESH_S:
        return None
    if not _complete_far(plan, meta):
        return None
    source = dict(id=planner, clock_skew=plan.skew, status=dict(
        plan_meta=meta, plan=dict(t=host["status"]["plan"].get("t"), aggregate=plan.data)))
    return dict(source=source, until=at + WC.FORECAST_FRESH_S)


def _complete_far(plan, meta):
    return (meta.get("aggregate_complete") and (meta.get("precision") or {}).get("far_complete") is not False
            and plan.base and plan.step > 0 and plan.buckets and not plan.data.get("overflow")
            and plan.projects and all(plan.eta(p) for p in plan.projects))


def _far_gap(meta):
    reason = meta.get("stale_reason")
    strip = meta.get("aggregate_strip_reason")
    if meta.get("complete") or strip not in (*_OCC_TRANSIENT, "missing", None):
        return False
    return reason in _OCC_TRANSIENT or (reason == "partial" and strip == "missing")


def _stable_member(host, prev, same_storage):
    if offline(host) or offline(prev) or not same_storage(host, prev):
        return False
    fields = ("pool_id", "owner", "share", "borrow", "member_holder", "shared_count")
    if any(host.get(k) != prev.get(k) for k in fields):
        return False
    st, before = host["status"], prev["status"]
    return not st.get("job_limit_error") and same_resources(st, before)


def _stable_far_member(host, prev):
    from .worker.forecast.input import _peer_controls
    st, before = host["status"], prev["status"]
    meta, last = st["plan_meta"], before["plan_meta"]
    if host.get("status_error") or prev.get("status_error") or caps.shared_home_of_entry(host) != caps.shared_home_of_entry(prev):
        return False
    if before.get("todo") and st.get("todo") == []:
        return False
    if not _far_gap(meta) or _peer_controls(st) != _peer_controls(before):
        return False
    return _same_far_component(meta, last) and _same_runs(st, before)


def _same_far_component(meta, last):
    fields = ("component_id", "planner_host", "job_limits")
    if not meta.get("component_id") or any(meta.get(k) != last.get(k) for k in fields):
        return False
    return set(meta.get("input_versions") or ()) == set(last.get("input_versions") or ())


def _same_runs(st, before):
    def attempts(state):
        return {protocol.row_key(ln, {}): WP.run_identity(ln) for ln in state.get("todo") or ()
                if "attempt" in ln or "attempt_id" in ln}
    if attempts(st) != attempts(before):
        return False
    runs = {protocol.row_key(j, j): j for j in before.get("running") or ()}
    for job in st.get("running") or ():
        prior = runs.get(protocol.row_key(job, job))
        if prior and (not protocol.same_run(prior, job.get("t0"), job) or protocol.mode(prior) != protocol.mode(job)):
            return False
    return True


def _far_controls(group, data):
    """只有带控制证据的共享清单可沿用。清空、撤权或读不到版本均停用。"""
    states = [h["status"] for h in group.values()]
    evidence = {}
    versions = protocol.joint_versions(states, evidence)
    if not protocol._summary_valid({"plan": {"aggregate": data}}, versions, evidence, set()):
        return False
    controls = set()
    for st in states:
        if not _controlled_lists(st, data, controls):
            return False
    return data["projects"].keys() <= controls and all(
        rid in evidence and _joint_control(data, evidence[rid]) for rid in data.get("joint", {}))


def _controlled_lists(st, data, controls):
    for lane in st.get("shared_lists") or ():
        if lane.get("project") not in data["projects"] or lane.get("empty"):
            continue
        if lane.get("drain") or not lane.get("ctl"):
            return False
        controls.add(lane["project"])
    return _controlled_pending(st, data, controls)


def _controlled_pending(st, data, controls):
    for lane in st.get("todo") or ():
        if lane.get("held") or lane.get("verify") or lane.get("frozen"):
            return False
        if lane.get("project") in data["projects"] and not lane.get("jobs"):
            return False
        if lane.get("joint"):
            if not _joint_control(data, lane):
                return False
            controls.add(lane["project"])
    return True


def _joint_control(data, lane):
    row = data.get("joint", {}).get(lane["joint"])
    return bool(row and len(row) >= 3 and row[2] and WP.control_matches(row[2], lane.get("ctl")) and row[0] == lane.get("generation"))


def _shared_pending(group, ordinary, queues):
    for hid, host in group.items():
        for lane in host["status"].get("todo") or ():
            if lane.get("shared") and lane.get("project") in ordinary:
                yield queues.key(hid, lane, lane)[:-1], lane["jobs"]


def _shared_coverage(ref, previous, group, queues):
    """连续回填始终对照原版待办。按清单行去重，完工、认领不算新增。"""
    projects = ref["source"]["status"]["plan"]["aggregate"]["projects"]
    ordinary = {p for p, row in projects.items() if not row.get("joint_counts")}
    if not ordinary:
        return ref
    original = ref.get("shared_pending")
    if original is None:
        original = list(_shared_pending(previous, ordinary, queues))
    current = {(*prefix, name) for prefix, names in _shared_pending(group, ordinary, queues)
               for name in names if (*prefix, name) in queues.pending}
    counts = Counter(p for _, p, _, _ in current)
    uncovered = {p for p, n in counts.items() if n > projects[p]["total"]}
    current.difference_update((*prefix, name) for prefix, names in original for name in names)
    uncovered.update(p for _, p, _, _ in current)
    return dict(ref, shared_pending=original, uncovered=sorted(uncovered))


def _carry_far(group, previous, old, now, queues):
    if not all(_stable_far_member(host, previous[h]) for h, host in group.items()):
        return None
    ref = _occ_reference(previous, old, now, far=True)
    if not ref:
        return None
    source = ref["source"]["status"]
    if set(source["plan_meta"].get("input_versions") or ()) != group.keys():
        return None
    data = source["plan"]["aggregate"]
    if _far_controls(group, data) and _far_controls(previous, data):
        return _shared_coverage(ref, previous, group, queues)
    return None


def timeline(hosts: list, occ: dict, t: float, old: dict, queues: QueueRows | None,
             scope: str, same_storage: Callable[[dict, dict], bool]) -> dict:
    """本轮推演短暂缺失时，按分量补回仍有效的排期。"""
    meta: dict = dict(scope=scope)
    result = dict(occ=occ, occ_meta=meta)
    if not queues:
        return result
    meta["keys"] = queues.occ_keys
    if not old.get("occ") or (old.get("occ_meta") or {}).get("scope") != scope:
        return result
    gaps = {ids: group for ids, group in _occ_groups(hosts).items()
            if _far_gap(next(iter(group.values()))["status"]["plan_meta"])}
    if not gaps:
        return result
    previous = _occ_groups(old["hosts"])
    for ids, group in gaps.items():
        if ids not in previous or not ids <= queues.hosts.keys():
            continue
        last = previous[ids]
        if not all(_stable_member(group[h], last[h], same_storage) for h in ids):
            continue
        _fill_gap(group, last, old, t, queues, result)
    return result


def _fill_gap(group, last, old, t, queues, result):
    meta = result["occ_meta"]
    if far := _carry_far(group, last, old, t, queues):
        meta.setdefault("far_fallback", {})[far["source"]["id"]] = far
    if all(_same_plan_member(group[h], last[h]) for h in group):
        ref = _occ_reference(last, old, t)
        if ref and _carry_plan(group, result["occ"], old, queues, t, carry_since(ref["until"])):
            meta.setdefault("fallback", {}).update(dict.fromkeys(group, ref))


def occ_scope() -> str:
    from . import users as U
    from .config import hosts_file
    return protocol.digest(U.visibility_sig(hosts_file(), U.perm_sig()))


def occ_expiry_key(snap: dict, clock: Callable[[], float]) -> tuple:
    """即使采集未换版，过期时也让总览与分窗响应重新裁剪。"""
    meta = snap.get("occ_meta") or {}
    now = clock()
    return tuple(h for h, ref in meta.get("fallback", {}).items() if now > ref["until"]) + tuple(
        ("far", h) for h, ref in meta.get("far_fallback", {}).items() if now >= ref["until"])


def current_occ(snap: dict, clock: Callable[[], float], scope: Callable[[], str]) -> dict:
    """读取旧快照时复核期限和权限，绝不改共享缓存。"""
    meta = snap.get("occ_meta") or {}
    fallback = meta.get("fallback", {})
    far = meta.get("far_fallback", {})
    if not fallback and not far:
        return snap
    now = clock()
    valid = meta["scope"] == scope()
    active = {h: ref for h, ref in far.items() if now < ref["until"]} if valid else {}
    if len(active) != len(far):
        meta = dict(meta, far_fallback=active)
        snap = dict(snap, occ_meta=meta)
    keep = {h: ref for h, ref in fallback.items() if now <= ref["until"]} if valid else {}
    expired = fallback.keys() - keep.keys()
    if not expired:
        return snap
    rows = dict(snap["occ"])
    for h in expired:
        rows[h] = [r for r in rows.get(h, ()) if r["st"] != "plan"]
    return dict(snap, occ=rows, occ_meta=dict(meta, fallback=keep))
