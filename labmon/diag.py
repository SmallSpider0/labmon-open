"""内网管理员只读诊断。只提取结构字段，自由文本只保留已知故障词。"""
from __future__ import annotations

from collections import Counter, defaultdict
import re

from . import agent, collect, config, deploy, ephemeral, fleetops, projects, records, state, store, users, util
from .cli_contract import DIAG_SECTIONS as SECTIONS
from .colab_pool import guard, model, pools as pool_data, views

_CODES = frozenset("""
fault planner topology controls inventory peer_inventory guest_whole guest_gpus gate disk_gate peer_controls allow_shared_gpu limits quotas policy job_limits host_pref overrides empty
refining complete capped exhausted cancelled published candidate retained backoff
cold soft_throttled periodic hit changed offline slow ok error failed timeout probe_error
alive process_dead reclaimed busy launching reconcile_hold warm_idle releasing stopping running lost
pending stopped expired blocked waiting retry transient forbidden ambiguous failed_to_start
host_down host_up worker_slow launch_worker new stop drive_sync success denied
""".split()) | records.EVENT_KINDS.keys()


def _names(redact):
    names = defaultdict(dict)

    def name(prefix, value):
        if value is None or value == "":
            return None
        s = str(value)
        if prefix == "target" and "/" in s:
            prefix = "path"
        if not redact and prefix not in ("target", "path", "id", "kind", "reason") and re.fullmatch(r"[\w.:-]{1,80}", s) and not s.startswith("-"):
            return s
        group = names[prefix]
        return group.setdefault(s, f"{prefix}{len(group) + 1}")

    return name


def _code(value, name=None, prefix="reason"):
    if isinstance(value, str) and value in _CODES:
        return value
    return name(prefix, value) if name else "other"


def _tail(value):
    if isinstance(value, dict):
        value = value.get("error") or value.get("status") or value.get("msg")
    if not value:
        return None
    line = str(value).strip().split("\n")[-1].lower()
    words = re.findall(r"timeout|timed out|connection refused|permission denied|no space left|"
                       r"out of memory|probe_error|process_dead|reclaimed|failed|offline|"
                       r"\bok\b|\balive\b|超时|失败|拒绝|离线|无权限|空间不足|采集出错", line)
    return " ".join(dict.fromkeys(words))[:200] or "已隐藏"


def _page(items, limit, total=None):
    n = (len(items) if total is None else total) - limit
    return {"items": items[:limit], **({"truncated": True, "omitted": n} if n > 0 else {})}


def _limit(n: int) -> None:
    if not 1 <= n <= store.DIAG_MAX_ITEMS:
        raise ValueError


def _numbers(row, keys):
    return {k: row[k] for k in keys.split() if k in row and (row[k] is None or isinstance(row[k], (int, float)))}


_FORECAST_KEYS = frozenset("""
todo running shared.claims shared.peers shared.queues shared.fc shared.proxy peer_take
fit inventory peer_inventory controls peer_controls topology empty quotas component policy job_limits queues proxy_limits dep_idx dead_deps dep_board_stale
excl_hold pool_holds gate disk_gate durs eta peer_share peer_share.cards pool_ledgers
backlog_share peer_wait peer_ends hist_share wait wait.held wait.dur wait.est wait.dep wait.spec
peer_room peer_room.jobs peer_room.mem peer_room.cpu peer_room.mem_hi peer_room.cards
peer_room.run_clocks peer_room.job_util peer_room.live_cards peer_room.priv peer_room.plan_runs
peer_room.ram_hint capacity limits live_ram ram_off plan_refs gangs bindings joint_wait missing_joint
missing_files host_pref ka unacct allow_shared_gpu shut throttled cards gpu_state par_level
gpar_empty_lanes gpar_empty_cards gpar_ext_busy guest_whole guest_gpus ext_gpu ext_legacy
ka_stuck ext_cpu contended stale_cap_cards ext_profile overrides
""".split())


def _forecast(h):
    f = (h.get("status") or {}).get("forecast_diag") or h.get("forecast_diag")
    if not f:
        return None
    result = _numbers(f, "jobs common_jobs moved_host moved_gpu time_only periodic prev_age_s "
                      "peer_version peer_age_max_s aborted passes elapsed_ms main_ms eta_hi_ms par_hints_ms "
                      "request_seq published_seq refinement preempted preempted_stage hard_changed horizon_covered_s partial")
    result.update((k, _code(f[k])) for k in ("reason", "state", "decision", "preempt_reason") if k in f)
    if isinstance(f.get("stage_s"), dict):
        result["stage_s"] = {str(k): v for k, v in f["stage_s"].items() if str(k) in "0 1 2 3 4 5".split()
                             and isinstance(v, (float, int))}
    if isinstance(f.get("changed"), list):
        result["changed"] = sorted(_FORECAST_KEYS.intersection(k for k in f["changed"] if isinstance(k, str)))
    return result


def _host(h, maintenance, now, generated, name):
    hid = h["id"]
    st = h.get("status") or {}
    age = h.get("age")
    if age is not None:
        age += max(0, now - (generated or now))
    elif st.get("t"):
        age = now - st["t"]
    channel_key = str(agent._agent_dir()), hid
    with agent._HUB_LOCK:
        channel = agent._HUBS.get(channel_key)
    slot = collect._host_sample(state.state_dir(), hid)
    inflight = bool(slot.flight is not None or h.get("op_kind") or h.get("inflight") or h.get("singleflight")
                    or channel and (channel.sync_lock.locked() or channel.inflight))
    flags = dict(offline=bool(h.get("error") or h.get("lan_off") or (h.get("health") or {}).get("state") == "offline"),
                 slow=bool(h.get("worker_slow") or config.worker_slow(h)), maintenance=hid in maintenance or bool(h.get("maintenance")),
                 unacct=len((st.get("room") or {}).get("unacct") or []), singleflight=inflight,
                 stale=age is not None and age >= config.STALE_S, worker_down=h.get("worker_up") is False,
                 probe_failed=bool(h.get("probe_error") or h.get("status_error")))
    return dict(id=name("h", hid), heartbeat_age_s=round(age, 1) if age is not None else None,
                worker_up=h.get("worker_up"), owner=name("u", h.get("owner")), gpu_count=agent._gpu_count(st), abnormal=any(flags.values()), **flags)


def _pool_states():
    with store.colab_read_conn() as conn:
        if conn is None:
            return
        for row in conn.execute(model._POOL_SELECT + " ORDER BY pool_id"):
            yield row[0], row[1], pool_data._pool_grab(row)[1]


def _pools(now, name, limit, abnormal, viewer):
    rows = []
    for pid, owner, grab in _pool_states():
        cards = []
        for session, c in grab["warm_cards"].items():
            if c.get("state") in ("released", "closed", "ended"):
                continue
            receipts = _receipts(grab, session, c) if c.get("last_probe_error_at") else {}
            cards.append(_card(c, now, name, receipts, owner=bool(viewer and pool_data.is_owner(pid, viewer))))
        health = guard.provider_health(agent.provider_status(pid, t=now), now=now)
        bad = [c for c in cards if c["abnormal"]]
        tasks = grab["tasks"]
        blocks = dict(dispatch=guard.dispatch_block_reason(grab, health), instances=len(bad),
                      tripped=sum(t.get("status") == "tripped" for t in tasks),
                      reconcile_overdue=sum(model.grab_reconcile_overdue(t, now=now) for t in tasks),
                      rate_limited=(grab["rate_limit_until"] or 0) > now, errors=grab["error_streak"])
        rows.append(dict(id=name("pool", pid), owner=name("u", owner), abnormal=any(blocks.values()),
                         last_check=_numbers(grab["last_check"] or {}, "t tier"),
                         blocks=blocks, active=len(cards), instances_abnormal=len(bad),
                         instances=_page(bad if abnormal else cards, limit)))
    return rows


def _probe_failed(c, receipts):
    if not c.get("last_probe_error"):
        return False
    # 旧启动回执可能只有短因。进入 busy 后 process_started 已清除。
    failed_at = c.get("last_probe_error_at")
    if not failed_at:
        return store.launch_reserved(c) and not c.get("process_started")
    ka = receipts.get("ka")
    if ka and ka["at"] > failed_at and ka["result"].get("status") == "alive":
        return False
    if c.get("host_id") and c.get("instance_id"):
        rec = state.cached_json(ephemeral._file(c["host_id"])) or {}
        if (rec.get("instance_id") == c["instance_id"] and rec.get("synced_once")
                and rec.get("state") == "online" and (rec.get("last_seen") or 0) > failed_at):
            return False
    return True


def _card(c, now, name, receipts, *, owner=False):
    error = _tail(c.get("last_stop_error") or c.get("last_probe_error") or c.get("last_error"))
    fields = guard.guard_fields(c)
    status = c.get("state")
    deadline = c.get("launch_deadline")
    late = store.launch_reserved(c) and bool(deadline and now >= deadline)
    releasing = status == "releasing" and not guard.release_in_grace(c, now=now)
    probe = _probe_failed(c, receipts)
    guard_fault = fields.get("guard_reason") or fields.get("guard_state") in ("rescuing", "fallback")
    bad = bool(late or releasing or probe or guard_fault or status in ("failed", "lost", "probe_error"))
    since = c.get("assigned_at") or c.get("started_at") or c.get("created_at")
    if releasing:
        since = c.get("releasing_since") or since
    elif guard_fault:
        since = c.get("rescue_started_at") or since
    elif probe:
        since = c.get("last_probe_error_at") or since
    return dict(host=name("h", c.get("host_id")), instance=name("i", c.get("instance_id")),
                state=_code(c.get("state")), guard_reason=fields.get("guard_reason"),
                stalled_s=round(max(0, now - since)) if bad and since else None, error=error,
                abnormal=bad, launch_overdue=late, release_overdue=releasing,
                **(pool_data.launch_diagnostics(c) if owner and c.get("launch_op_id") else {}))


def _events(since, name, limit, hid=None):
    groups = {}
    for t, stem, e in store.iter_records_merged(since=since, host=hid, include_hostlog=True):
        host = stem or e.get("host")
        target = e.get("target") or host or e.get("project")
        reason = e.get("reason_key") or e.get("reason") or e.get("status")
        key = (e.get("kind"), str(target), str(reason))
        if key not in groups:
            prefix = "h" if target == host else "p" if target == e.get("project") else "target"
            sample = dict(host=name("h", host), project=name("p", e.get("project")), who=name("u", e.get("who")),
                          error=_tail(e.get("error") or e.get("msg")))
            groups[key] = dict(kind=_code(key[0], name, "kind"), target=name(prefix, target), reason_key=_code(reason, name),
                               count=0, first_t=t, last_t=t, sample=sample)
        groups[key]["count"] += 1
        groups[key]["first_t"] = t
    return _page(sorted(groups.values(), key=lambda g: -g["count"]), limit)


def _collectors(board, name, limit):
    rows = []
    if board:
        for c in [board.overview, *board.projects.values()]:
            pid = getattr(c, "id", None)
            path = (c.out if pid else state.state_dir()) / "snapshot.json"
            with c.cond:
                error = c._results.get(c.runs, (0, None))[1]
                row = dict(runs=c.runs, last_end=c.last_end, elapsed_s=c.last_elapsed, running=c.started > c.runs)
            rows.append(dict(row, project=name("p", pid) if pid else "overview", error=_tail(error),
                             snapshot_bytes=(state.file_sig(path) or (0, 0, 0))[2]))
    return _page(sorted(rows, key=lambda r: (not r["error"], -(r["elapsed_s"] or 0))), limit)


@store.without_imports()
def system_diag(sections="", only_abnormal=True, limit=20, since_s=3600, redact=False, *, board=None, live_snapshot=state.snapshot, viewer=None):
    _limit(limit)
    wanted = set(filter(None, sections.split(",")))
    if wanted.difference(SECTIONS) or since_s < 0:
        raise ValueError
    name = _names(redact)
    now = util.now()
    base = deploy.diag()
    caches = base["caches"]
    db = caches["sqlite"]
    snap = live_snapshot()
    entries = snap.get("hosts") or []
    maint = config.maintenance_hosts(hosts=entries)
    hosts = [_host(h, maint, now, snap.get("generated"), name) for h in entries]
    pools = _pools(now, name, limit, only_abnormal, viewer)
    summary = dict(rss_mb=base["rss_mb"], threads=len(base["threads"]), generated=snap.get("generated"),
                   db_bytes=db["db_bytes"], wal_bytes=db["wal_bytes"], projects=len(snap.get("projects") or []))
    anomalies = []
    out: dict = dict(summary=summary)
    for section, rows in (("hosts", hosts), ("colab", pools)):
        bad = [r for r in rows if r["abnormal"]]
        label = "hosts" if section == "hosts" else "pools"
        summary[label] = len(rows)
        summary[label + "_ok"] = len(rows) - len(bad)
        anomalies.extend(dict(type=section, id=r["id"], reasons={k: v for k, v in r.get("blocks", r).items()
                         if v and k not in ("id", "owner", "heartbeat_age_s", "gpu_count", "worker_up", "abnormal")}) for r in bad)
        if section in wanted:
            out[section] = _page(bad if only_abnormal else rows, limit)
    out["anomalies"] = _page(anomalies, limit)
    if "process" in wanted:
        out["process"] = dict(_numbers(base, "rss_mb rss_anon_mb rss_file_mb heap_mb arena_count arena_mb arena_dirty_mb"),
                              malloc_trim=base["malloc_trim"], threads=_page([_numbers(t, "tid daemon cpu_s") for t in base["threads"]], limit))
    if "storage" in wanted:
        tables = sorted(db["rows"].items(), key=lambda x: -x[1])
        kinds = [dict(kind=_code(k, name, "kind"), count=n) for k, n in db["event_kinds"].items()]
        out["storage"] = dict(_numbers(db, "exists db_bytes wal_bytes"), journal_mode=db["journal_mode"],
                              rows=_page([dict(table=k, count=n) for k, n in tables], limit),
                              event_kinds=_page(kinds, limit, db["event_kinds_total"]),
                              top_files=_page([dict(path=name("path", f["path"]), mb=f["mb"]) for f in base["top_files"]], limit))
    if "caches" in wanted:
        out["caches"] = dict(snap=caches["snap"], serve=caches["serve"], disk_view=caches["disk_view"],
                             rows=_numbers(caches["rows"], "count raw_bytes"), collectors=_collectors(board, name, limit))
    if "forecast" in wanted:
        out["forecast"] = _page([dict(host=name("h", h["id"]), **f) for h in entries if (f := _forecast(h))], limit)
    if "events" in wanted:
        out["events"] = _events(now - since_s, name, limit)
    return out


@store.without_imports()
def host_diag(hid, redact=False, limit=20, *, viewer=None):
    _limit(limit)
    name = _names(redact)
    snap = state.snapshot()
    entries = snap.get("hosts") or []
    h = next((e for e in entries if e["id"] == hid), None)
    if not h:
        raise LookupError
    now = util.now()
    row = _host(h, config.maintenance_hosts(hosts=entries), now, snap.get("generated"), name)
    st = h.get("status") or {}
    cards = (st.get("info") or {}).get("gpus") or []
    row["gpus"] = _page([_numbers(g, "i util used total temp power") for g in cards], limit)
    row.update(probe_generation=collect._host_gen_bounds(h, fleetops.boot().get(hid)), forecast_diag=_forecast(h),
               worker=_numbers(st, "t pid"), events=_events(now - 86400, name, limit, hid))
    for key in ("ack", "probe_error", "ka"):
        row[key] = _tail(h.get(key) or h.get("last_" + key) or st.get(key))
    row["probe_error"] = row["probe_error"] or _tail(h.get("status_error") or h.get("error"))
    if h.get("transport") == "agent":
        live = agent._load_state(hid, readonly=True) or {}
        row["agent"] = _numbers(live, "last_sync clock")
        row["probe"] = _numbers(live.get("probe") or {}, "t")
        if live.get("last_sync"):
            row["agent"]["heartbeat_age_s"] = round(now - live["last_sync"], 1)
    for pid, _, grab in _pool_states():
        for session, c in grab["warm_cards"].items():
            if c.get("host_id") == hid:
                receipts = _receipts(grab, session, c)
                row["instance"] = _card(c, now, name, receipts, owner=bool(viewer and pool_data.is_owner(pid, viewer)))
                row["probe_error"] = _tail(c.get("last_probe_error")) or row["probe_error"]
                for key, op in receipts.items():
                    result = op.get("result") or {}
                    row[key] = _tail(result) or ("ok" if result.get("launched") else _code(op.get("op")))
                    row[key + "_at"] = op["at"]
                return row
    return row


def _receipts(grab, session, card):
    latest = {}
    for oid, op in grab["processed_ops"].items():
        result = op.get("result") or {}
        if op.get("op") == "keepalive":
            if result.get("session_name") != session or result.get("ignored_instance_mismatch"):
                continue
            if result.get("instance_id") and result["instance_id"] != card.get("instance_id"):
                continue
            key = "ka"
        elif oid == card.get("launch_op_id") or (card.get("host_id") and result.get("host_id") == card["host_id"]):
            key = "ack"
        else:
            continue
        if key not in latest or op["at"] >= latest[key]["at"]:
            latest[key] = op
    return latest


def _projection(target, viewer, lite, live_snapshot):
    if target == "overview":
        raw = live_snapshot()
        view = users.view(viewer, raw, lite=lite)
        return raw, view, view, "visibility"
    pid = target.removeprefix("project:")
    if not target.startswith("project:") or not projects.ID_RE.fullmatch(pid):
        raise ValueError
    raw = state.cached_json(projects.out_dir(pid) / "snapshot.json", None)
    if not raw:
        raise LookupError
    try:
        users.need_project_read(viewer, pid)
    except users.Denied:
        return raw, {}, {}, "project_access"
    view = views.filter_project_snapshot_for_viewer(raw, users.read_viewer(viewer, "all"))
    return raw, view, collect.project_lite_projection(view) if lite else view, "pool_visibility"


def _item_key(item):
    if isinstance(item, dict):
        return item.get("lane"), item.get("id")
    return None, None


def _diff(raw, authorized, view, reason, omit):
    """分别比较权限过滤与首屏裁剪，避免将无权查看的旧任务计入时间窗口。"""
    raw_counts, view_counts = {}, {}
    for k in ("hosts", "projects", "lanes", "jobs", "groups", "alerts", "events", "history", "archived"):
        if k not in raw and k not in view:
            continue
        before, after = raw.get(k) or [], view.get(k) or []
        if not isinstance(before, list) or not isinstance(after, list):
            continue
        raw_counts[k], view_counts[k] = len(before), len(after)
        allowed = Counter(map(_item_key, authorized.get(k) or []))
        kept = Counter(map(_item_key, after))
        for i, item in enumerate(before):
            key = _item_key(item)
            if kept[key]:
                kept[key] -= 1
            else:
                omit(k, key[1] if key[1] is not None else i, "lite" if allowed[key] > 0 else reason)
            allowed[key] -= 1
    return raw_counts, view_counts


@store.without_imports()
def projection_diag(target, as_user, lite=False, limit=10, redact=False, *, live_snapshot=state.snapshot):
    _limit(limit)
    identity = users.account(as_user)
    if not identity:
        raise LookupError
    account, role = identity["name"], identity["role"]
    viewer = users.Ident(account, role, frozenset(users.ROLE_SCOPES[role]), "session", "")
    name = _names(redact)
    reasons = Counter()
    samples = []
    raw_counts, view_counts, meta = {}, {}, {}

    def omit(kind, key, reason):
        reasons[reason] += 1
        if len(samples) < limit:
            prefix = {"hosts": "h", "projects": "p"}.get(kind, "id")
            samples.append(dict(kind=kind, id=name(prefix, key), reason=reason))

    if target == "records":
        see = users.visible(viewer)
        total = kept = 0
        for _, stem, e in store.iter_records_merged():
            total += 1
            if see(dict(e, host=stem) if stem else e):
                kept += 1
            else:
                omit("records", total, "visibility")
        raw_counts["records"], view_counts["records"] = total, kept
    else:
        raw, authorized, view, reason = _projection(target, viewer, lite, live_snapshot)
        meta = _numbers(view.get("lite_meta", {}), "window_s timeline_since jobs_total jobs_included jobs_omitted history_omitted")
        if lite and target == "overview":
            meta.update(_numbers(view, "occ_days"), series_omitted=sum(bool(h.get("series_omitted")) for h in view.get("hosts", [])))
        raw_counts, view_counts = _diff(raw, authorized, view, reason, omit)
    label = "project:" + str(name("p", target.removeprefix("project:"))) if target.startswith("project:") else target
    return dict(target=label, as_user=name("u", account), raw_counts=raw_counts, view_counts=view_counts,
                omitted_by_reason=dict(reasons), lite_meta=meta, samples=_page(samples, limit, sum(reasons.values())))
