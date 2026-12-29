"""项目快照的状态统计、首屏投影与分区版本。"""

from collections.abc import Callable

PROJECT_JOB_STATES = ("done", "failed", "running", "queued", "unknown")


def project_job_counts(jobs: list[dict]) -> dict[str, int]:
    """采集计划项与在线首屏按同一组状态计数，其他状态也计入总数。"""
    counts = dict.fromkeys(PROJECT_JOB_STATES, 0)
    for job in jobs:
        status = job.get("status")
        if status in PROJECT_JOB_STATES:
            counts[status] += 1
    return {"total": len(jobs), **counts}


def project_lite_projection(view: dict, *, dep_pairs: Callable[[object], list[list[str]]], window_s: int = 48 * 3600) -> dict:
    """只裁剪已授权的完整视图。窗口锚定采集时间，版本与完整视图一致。"""
    jobs = view.get("jobs") or []
    since = (view.get("generated") or 0) - window_s
    lanes = {lane["id"]: dict(total=0, done=0, active=0) for lane in view.get("lanes") or [] if "id" in lane}
    by_group: dict[str, list[dict]] = {}
    deps: set[str] = set()
    included = []
    for j in jobs:
        done = j.get("status") == "done"
        if (lane := j.get("lane")) is not None:
            if lane not in lanes:
                lanes[lane] = dict(total=0, done=0, active=0)
            lanes[lane]["total"] += 1
            lanes[lane]["done" if done else "active"] += 1
        if (gid := j.get("group")) is not None:
            by_group.setdefault(gid, []).append(j)
        keep = not done or any(j.get(k) is not None and j[k] >= since for k in ("start_ts", "end_ts", "log_mtime"))
        included.append(keep)
        if keep:
            for key in ("deps", "wait"):
                deps.update(name for p, name in dep_pairs(j.get(key)) if p == view.get("id"))

    groups = []
    for g in view.get("groups") or []:
        members = by_group.get(g["id"], [])
        # 与 page.js 的 buildGroupFinMap 一致，取所有正结束时间中的最大值。
        fin = max((j.get("end_ts") or 0 for j in members), default=0)
        groups.append({**g, **project_job_counts(members), "fin_ts": max(0, fin)})
    kept = []
    for j, keep in zip(jobs, included):
        if keep:
            kept.append(j)
        elif j.get("id") in deps:
            ref = {k: j[k] for k in ("id", "lane", "host", "group", "hold", "status", "start_ts", "end_ts") if k in j}
            kept.append(dict(ref, dep_ref=True))
    curves = ("history", "util_hourly", "cpu_hourly")
    meta = dict(window_s=window_s, timeline_since=since, jobs_total=len(jobs), jobs_included=len(kept),
                jobs_omitted=len(jobs) - len(kept), history_omitted=any(view.get(k) for k in curves),
                lane_job_counts=lanes, kpi_jobs=project_job_counts([j for j in jobs if not j.get("hold")]))
    lite = {k: v for k, v in view.items() if k not in curves}
    lite.update(jobs=kept, groups=groups, lite=True, lite_meta=meta)
    return lite


def project_parts(snap: dict) -> dict[str, dict]:
    """每个字段只进入一个分区。新增展示字段默认归摘要，公告和权限在合成总版本时加入。"""
    parts: dict[str, dict] = {"jobs": {}, "timeline": {}, "resources": {}, "summary": {}}
    for key, value in snap.items():
        if key in ("generated", "content_rev", "revisions", "announcements", "announcements_all", "owner", "can_manage", "readonly"):
            continue
        # 连续采集区间的右端点及从未跑过任务时的空闲起点都随心跳前进。
        if key == "spans" and value:
            value = [*value[:-1], value[-1][:1]]
        elif key == "no_work_since" and value and snap.get("spans") and round(value) == snap["spans"][-1][1]:
            value = True
        if key in ("jobs", "lanes", "groups"):
            parts["jobs"][key] = value
        elif key in ("history", "history_step", "util_hourly", "cpu_hourly"):
            parts["resources"][key] = value
        elif key in ("attempts", "markers", "spans", "events"):
            parts["timeline"][key] = value
        else:
            parts["summary"][key] = value
    return parts


def project_revisions(snap: dict, *, digest: Callable[[object], str],
                      base: dict | None = None, scope: tuple = ()) -> tuple[dict[str, str], str]:
    """为待发布快照或独立的查看者投影计算版本。只重算内容变化的分区，任务大列表只哈希一次。"""
    parts = project_parts(snap)
    previous = project_parts(base) if base else {}
    old = (base or {}).get("revisions") or {}

    def section(name: str, jobs: str | None = None) -> str:
        if (isinstance(old, dict) and isinstance(old.get(name), str) and
                (jobs is None or jobs == old.get("jobs")) and parts[name] == previous.get(name)):
            return old[name]
        return digest((jobs, parts[name]))

    jobs = section("jobs")
    rev = {"jobs": jobs, "summary": section("summary", jobs), "timeline": section("timeline", jobs),
           "resources": section("resources")}
    return rev, digest((rev, scope, snap.get("announcements"), snap.get("announcements_all")))
