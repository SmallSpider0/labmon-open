"""确定性多机模拟的调度不变量校验（Part of #897 T4，零第三方依赖）。

校验范围（每一步模拟事件后执行 assert_invariants(sim)）：
1. shared_claim_exclusive：共享认领互斥（同一共享清单同一行不被多台主机同时认领/运行，且不超 par）；
2. dep_order_guard：依赖先后守卫（after= 未 .done 或 afterany= 未到终态时绝不进入运行/放行集合）；
3. plan_dep_block_consistent：推演与阻断一致（死依赖绝不被推演排上，wait/stale 不于当前时刻立刻排上，放行项不误标死依赖）；
4. queue_row_conservation：清单行守恒（每条清单每行精确处于单一合法状态，无丢失、无重叠、无重复记账）；
5. alert_key_unique：告警键唯一（活跃告警键全局唯一、单车道至多一条 dep: 告警、成环与失败/缺失键不混用）；
6. clock_skew：跨机依赖的时间只换算一次；
7. stale_peer：陈旧状态只保留待办，不贡献排期、份额或认领资格；
8. borrow_reclaim：机主回卡时保留在跑任务，冷却期不再放入新任务；
9. reservation_progress：屏障让位后的独占请求不残留有效预约，资源腾空后不陷入旧预约互锁。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from labmon.caps import host_caps
from labmon.worker import pure as WP

DEAD_DEP_SET: frozenset[str] = frozenset(WP.DEAD_DEPS)


class InvariantViolation(AssertionError):
    """单条调度不变量违例异常，携带可复现种子、步号、不变量名与最小场景摘要。"""

    def __init__(
        self,
        *,
        seed: int,
        step: int,
        invariant: str,
        detail: str,
        summary: str = "",
    ) -> None:
        self.seed = int(seed)
        self.step = int(step)
        self.invariant = invariant
        self.detail = detail
        self.summary = summary
        lines = [
            f"[sim不变量违例] seed={self.seed} step={self.step} invariant={self.invariant}",
            f"详情：{self.detail}",
        ]
        if self.summary:
            lines.append("最小复现摘要：\n" + self.summary)
        super().__init__("\n".join(lines))


def _q_file_key(q: dict[str, Any]) -> tuple[str, str]:
    """统一清单物理文件身份键，复用 worker.pure 唯一路径规范。"""
    return (
        str(q.get("project") or ""),
        WP.path_key(WP.list_path(str(q.get("root") or ""), str(q.get("jobs") or ""))),
    )


def _iter_hosts(sim: Any) -> list[Any]:
    return list(sim.hosts.values())


def _running_entries(h: Any) -> list[dict[str, Any]]:
    w = getattr(h, "_w", None)
    if w is None:
        return []
    return [j for j in (w.running or {}).values() if isinstance(j, dict) and j.get("kind", "queue") == "queue"]


def _state_marks(state_dir: Path) -> set[str]:
    try:
        return set(os.listdir(state_dir))
    except OSError:
        return set()


def _queue_names_and_par(qh: Any) -> tuple[list[str], int]:
    m = qh.host.m if qh.host is not None else qh.world._default_worker_mod()
    rows = m.queue.list_jobs(qh.q)
    ordered = list(m.queue.first_rows(rows).keys())
    par = int(qh.q.get("par") or 1)
    return ordered, par


def _global_job_truth(sim: Any) -> dict[tuple[str, str], str]:
    """基于全集群清单真实状态目录与在跑记录构建权威状态表（done > failed > verify > running > pending）。"""
    running_keys: set[tuple[str, str]] = set()
    for h in _iter_hosts(sim):
        for j in _running_entries(h):
            running_keys.add((str(j.get("project") or ""), str(j.get("name") or "")))

    rank = {"pending": 0, "running": 1, "verify": 2, "failed": 3, "done": 4}
    truth: dict[tuple[str, str], str] = {}

    def _put(key: tuple[str, str], st: str) -> None:
        prev = truth.get(key)
        if prev is None or rank[st] > rank[prev]:
            truth[key] = st

    for qh in sim.queues:
        proj = str(qh.project)
        marks = _state_marks(qh.state)
        names, _ = _queue_names_and_par(qh)
        m = qh.host.m if qh.host is not None else qh.world._default_worker_mod()
        cur_names = {c[0] for c in m.queue.read_current(str(qh.state))}
        for name in names:
            k = (proj, name)
            if f"{name}.done" in marks:
                _put(k, "done")
            elif f"{name}.failed" in marks:
                _put(k, "failed")
            elif f"{name}{WP.VERIFY_EXT}" in marks:
                _put(k, "verify")
            elif k in running_keys or name in cur_names:
                _put(k, "running")
            else:
                _put(k, "pending")
    return truth


def check_shared_claim_exclusive(sim: Any) -> list[tuple[str, str]]:
    """不变量 1：同一共享清单同一行在同一时刻不被两台主机同时认领/运行，且活跃认领数不超 par。"""
    violations: list[tuple[str, str]] = []
    shared_by_fk: dict[tuple[str, str], Any] = {}
    for qh in sim.queues:
        if qh.q.get("shared"):
            shared_by_fk[_q_file_key(qh.q)] = qh
    if not shared_by_fk:
        return violations

    # 1) 汇总全集群所有主机 running 中属于共享清单的行
    owners_by_row: dict[tuple[tuple[str, str], str], list[tuple[str, Any, Any]]] = {}
    running_by_fk: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for h in _iter_hosts(sim):
        for j in _running_entries(h):
            jq = j.get("q") or {}
            fk = _q_file_key(jq)
            if fk not in shared_by_fk:
                continue
            name = str(j.get("name") or "")
            owners_by_row.setdefault((fk, name), []).append((h.id, j.get("attempt"), j.get("pid")))
            running_by_fk.setdefault(fk, []).append((h.id, name))

    for (fk, name), holders in sorted(owners_by_row.items()):
        if len(holders) > 1:
            violations.append((
                "shared_claim_exclusive",
                f"共享清单 {fk[0]}:{name} 被多台主机同时运行：{holders}",
            ))

    # 2) 核对磁盘 state/current 唯一性、归属一致性与 par 上限
    for fk, qh in sorted(shared_by_fk.items()):
        _, par = _queue_names_and_par(qh)
        m = qh.host.m if qh.host is not None else qh.world._default_worker_mod()
        cur_rows = m.queue.read_current(str(qh.state))
        seen_cur: dict[str, list[tuple[str, Any, Any]]] = {}
        for c in cur_rows:
            cname, chost, catt = c[0], c[3], c[4]
            seen_cur.setdefault(cname, []).append((str(chost), catt, c[1]))
        for cname, recs in sorted(seen_cur.items()):
            if len(recs) > 1:
                violations.append((
                    "shared_claim_exclusive",
                    f"共享清单 {fk[0]}:{cname} 在 current 中出现重复认领行：{recs}",
                ))
            if (fk, cname) not in owners_by_row:
                violations.append(("shared_claim_exclusive", f"共享清单 {fk[0]}:{cname} 有认领但无运行者：{recs}"))
        if len(cur_rows) > par:
            violations.append((
                "shared_claim_exclusive",
                f"共享清单 {fk[0]} current 认领数 {len(cur_rows)} 超过 par={par}：{[c[0] for c in cur_rows]}",
            ))
        active_runs = running_by_fk.get(fk, [])
        if len(active_runs) > par:
            violations.append((
                "shared_claim_exclusive",
                f"共享清单 {fk[0]} 全集群在跑数 {len(active_runs)} 超过 par={par}：{active_runs}",
            ))
        for (rfk, rname), holders in sorted(owners_by_row.items()):
            if rfk != fk or len(holders) != 1:
                continue
            hid, att, pid = holders[0]
            cur_list = seen_cur.get(rname) or []
            if cur_list != holders or not att or not pid:
                violations.append((
                    "shared_claim_exclusive",
                    f"共享清单 {fk[0]}:{rname} 主机 {hid}(att={att}, pid={pid}) 与 current={cur_list} 不一致",
                ))
    return violations


def check_dep_order_guard(sim: Any) -> list[tuple[str, str]]:
    """不变量 2：after=（及 afterany= 未到终态）的前置依赖未满足前，绝不进入运行或放行集合。"""
    violations: list[tuple[str, str]] = []
    truth = _global_job_truth(sim)

    def _check_entry(src: str, entry: dict[str, Any]) -> None:
        proj = str(entry.get("project") or (entry.get("q") or {}).get("project") or "")
        name = str(entry.get("name") or "")
        req_like = {
            "project": proj,
            "name": name,
            "deps": list(entry.get("deps") or ()),
            "deps_any": list(entry.get("deps_any") or ()),
        }
        for dp, dn, anyok in WP.dep_keys(req_like):
            st = truth.get((dp, dn), "missing")
            ok = (st in ("done", "failed")) if anyok else (st == "done")
            if not ok:
                kind = "afterany=" if anyok else "after="
                violations.append((
                    "dep_order_guard",
                    f"{src} 任务 {proj}/{name} 在依赖 {kind}{dp}/{dn} 仅处于 {st!r} 时进入运行/放行集合",
                ))

    for h in _iter_hosts(sim):
        for j in _running_entries(h):
            _check_entry(f"主机 {h.id} running", j)

    for rec in getattr(sim, "last_launched", ()) or ():
        _check_entry(f"主机 {rec.get('host', '?')} 本轮放行", rec)
    return violations


def check_plan_dep_block_consistent(sim: Any) -> list[tuple[str, str]]:
    """不变量 3：推演可排上时刻（plan）与真实 dep_block / dead_deps 判定严格一致。"""
    violations: list[tuple[str, str]] = []

    for h in _iter_hosts(sim):
        if h._offline_err:
            continue
        w = getattr(h, "_w", None)
        if w is None:
            continue
        now = sim.world.now + (h._clock_skew or 0)
        now_round = round(now)
        blocks = (getattr(sim, "last_blocks", None) or {}).get(h.id) or {}
        if not blocks:
            continue

        # 提取该主机推演 plan 中所有未开跑排上项（run=True 的属于已在跑任务，不计入未开跑排程）
        planned: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for ln in (getattr(w, "plan", None) or {}).get("lanes") or ():
            lp = str(ln.get("project") or "")
            for j in ln.get("jobs") or ():
                if j.get("run"):
                    continue
                planned.setdefault((lp, str(j.get("name") or "")), []).append(j)

        dead_deps = getattr(w, "dead_deps", None) or {}
        stale_map = getattr(w, "dep_board_stale", None) or {}
        running_pairs = {(str(j.get("project") or ""), str(j.get("name") or "")) for j in _running_entries(h)}

        for (proj, name), item in sorted(blocks.items()):
            if (proj, name) in running_pairs:
                continue
            blk = item.get("block")
            req = item.get("req") or {"project": proj, "name": name}
            p_entries = planned.get((proj, name), [])

            if blk is None:
                if (proj, name) in dead_deps:
                    violations.append((
                        "plan_dep_block_consistent",
                        f"主机 {h.id} 任务 {proj}/{name} dep_block=None（可放行），但 dead_deps 误标为 {dead_deps[(proj, name)]}",
                    ))
                continue

            bkind, bwhy = blk[0], blk[1]
            if bkind in DEAD_DEP_SET:
                if p_entries:
                    violations.append((
                        "plan_dep_block_consistent",
                        f"主机 {h.id} 死依赖任务 {proj}/{name}（dep_block={bkind!r}）仍被推演排上：{p_entries}",
                    ))
                continue

            if bkind == "wait":
                keys = WP.dep_keys(req)
                has_stale = any(
                    (dp, dn) in stale_map or getattr(w, "dep_idx", {}).get((dp, dn)) == "stale"
                    for dp, dn, _ in keys
                )
                if has_stale and p_entries:
                    violations.append((
                        "plan_dep_block_consistent",
                        f"主机 {h.id} 被陈旧看板阻断的任务 {proj}/{name}（{bwhy}）仍被推演排上：{p_entries}",
                    ))
                    continue
                ends = getattr(w, "ends", None) or {}
                dead = getattr(w, "dead", None) or ()
                # 计算当前时刻未满足依赖的已知结束时刻：若任一依赖缺失/无预计结束则绝不可排上；
                # 若已知上游预计结束时刻晚于当前时刻（e > now），推演排上时刻 t0 必须 >= round(e)（绝不可于当前时刻立刻排上）
                dep_ends: list[float | None] = []
                for dp, dn, anyok in keys:
                    if (dp, dn) in dead and anyok:
                        continue
                    dep_ends.append(None if (dp, dn) in dead else ends.get((dp, dn)))
                if any(e is None for e in dep_ends):
                    if p_entries:
                        violations.append((
                            "plan_dep_block_consistent",
                            f"主机 {h.id} 依赖结束时刻未知的任务 {proj}/{name}（{bwhy}）仍被推演排上：{p_entries}",
                        ))
                    continue
                earliest_dep = max((float(e) for e in dep_ends if e is not None), default=0.0)
                if earliest_dep > now:
                    need_t0 = round(earliest_dep)
                    for pe in p_entries:
                        t0 = pe.get("t0")
                        if t0 is not None and (round(float(t0)) <= now_round or round(float(t0)) < need_t0):
                            violations.append((
                                "plan_dep_block_consistent",
                                f"主机 {h.id} 等待依赖任务 {proj}/{name}（{bwhy}）早于依赖结束 {need_t0} 被推演排上 t0={t0}（now={now_round}）",
                            ))
    return violations


def check_queue_row_conservation(sim: Any) -> list[tuple[str, str]]:
    """不变量 4：每条清单的每一行精确处于单一合法状态，不丢失、不重叠、不重复记账。"""
    violations: list[tuple[str, str]] = []
    # 收集所有在线主机的 dead_deps（供区分 pending 与明确停摆跳过 dead_skipped）
    dead_union: set[tuple[str, str]] = set()
    running_by_fk: dict[tuple[str, str], dict[str, list[str]]] = {}
    for h in _iter_hosts(sim):
        w = getattr(h, "_w", None)
        if w is None:
            continue
        if not h._offline_err:
            dead_union.update((getattr(w, "dead_deps", None) or {}).keys())
        for j in _running_entries(h):
            jq = j.get("q") or {}
            fk = _q_file_key(jq)
            running_by_fk.setdefault(fk, {}).setdefault(str(j.get("name") or ""), []).append(h.id)

    for qh in sim.queues:
        fk = _q_file_key(qh.q)
        proj = str(qh.project)
        all_names, _ = _queue_names_and_par(qh)
        name_set = set(all_names)
        marks = _state_marks(qh.state)
        m = qh.host.m if qh.host is not None else qh.world._default_worker_mod()
        cur_names = [c[0] for c in m.queue.read_current(str(qh.state))]
        cur_set = set(cur_names)
        run_map = running_by_fk.get(fk, {})

        # 1) 不允许存在不属于清单的幽灵运行任务或幽灵 current 行
        ghost_run = set(run_map.keys()) - name_set
        if ghost_run:
            violations.append((
                "queue_row_conservation",
                f"清单 {proj}:{qh.jobs} 出现不在清单中的幽灵 running 任务：{sorted(ghost_run)}",
            ))
        ghost_cur = cur_set - name_set
        if ghost_cur:
            violations.append((
                "queue_row_conservation",
                f"清单 {proj}:{qh.jobs} current 中出现不在清单中的幽灵行：{sorted(ghost_cur)}",
            ))

        # 2) 每行精确处于单一互斥状态
        buckets: dict[str, set[str]] = {
            "done": set(),
            "failed": set(),
            "verify": set(),
            "running": set(),
            "dead_skipped": set(),
            "pending": set(),
        }
        for name in all_names:
            active_states: list[str] = []
            if f"{name}.done" in marks:
                active_states.append("done")
            if f"{name}.failed" in marks:
                active_states.append("failed")
            if f"{name}{WP.VERIFY_EXT}" in marks:
                active_states.append("verify")
            if name in run_map or name in cur_set:
                active_states.append("running")

            if len(active_states) > 1:
                violations.append((
                    "queue_row_conservation",
                    f"清单 {proj}:{name} 同时处于多个互斥状态：{active_states}",
                ))
                continue
            if len(active_states) == 1:
                buckets[active_states[0]].add(name)
            elif (proj, name) in dead_union:
                buckets["dead_skipped"].add(name)
            else:
                buckets["pending"].add(name)

        union_all = set().union(*buckets.values())
        total_cnt = sum(len(b) for b in buckets.values())
        if not violations and (union_all != name_set or total_cnt != len(all_names)):
            violations.append((
                "queue_row_conservation",
                f"清单 {proj}:{qh.jobs} 行数不守恒：全量={len(all_names)} 分桶总计={total_cnt} 差集={sorted(name_set ^ union_all)}",
            ))
    return violations


def check_alert_key_unique(sim: Any) -> list[tuple[str, str]]:
    """不变量 5：同一车道的当前活跃告警键集合唯一，且成环与失败/缺失键不混用。"""
    violations: list[tuple[str, str]] = []
    alerts = list(getattr(sim, "last_alerts", ()) or ())
    lanes_by_id = dict(getattr(sim, "last_alert_lanes", None) or {})

    seen_keys: set[str] = set()
    dep_by_lane: dict[str, list[str]] = {}
    for al in alerts:
        key = str((al or {}).get("key") or "")
        if not key:
            violations.append(("alert_key_unique", f"存在空告警键：{al!r}"))
            continue
        if key in seen_keys:
            violations.append(("alert_key_unique", f"活跃告警存在重复键：{key!r}"))
        seen_keys.add(key)

        if not key.startswith("dep:"):
            continue
        parts = key.split(":")
        # 合法格式：dep:<lane_id>:<head>:<dep> 或 dep:<lane_id>:<head>:stall:<dep>
        # lane_id 内部可能不含冒号（模拟场景规范），但从右侧解析 tail 更稳健
        if len(parts) < 4:
            violations.append(("alert_key_unique", f"dep 告警键格式非法：{key!r}"))
            continue
        dep_kind = parts[-1]
        if dep_kind not in DEAD_DEP_SET:
            violations.append(("alert_key_unique", f"dep 告警键尾部种类非法：{key!r}"))
            continue
        if len(parts) >= 5 and parts[-2] == "stall":
            head = parts[-3]
            lane_id = ":".join(parts[1:-3])
        else:
            head = parts[-2]
            lane_id = ":".join(parts[1:-2])
        if not lane_id or not head or head == "None":
            violations.append(("alert_key_unique", f"dep 告警键缺少合法 lane_id 或 head：{key!r}"))
            continue
        dep_by_lane.setdefault(lane_id, []).append(key)
        ln = lanes_by_id.get(lane_id)
        if ln is not None:
            expect_dep = ln.get("dep")
            if expect_dep in DEAD_DEP_SET and expect_dep != dep_kind:
                violations.append((
                    "alert_key_unique",
                    f"车道 {lane_id} 实际 dep={expect_dep!r} 与告警键 {key!r} 尾部 {dep_kind!r} 混用",
                ))

    for lid, keys in sorted(dep_by_lane.items()):
        if len(keys) > 1:
            violations.append((
                "alert_key_unique",
                f"同一车道 {lid} 产出多条活跃 dep 告警键：{keys}",
            ))
    return violations


def check_clock_skew(sim: Any) -> list[tuple[str, str]]:
    """对照看板归一化后的时间，检查目标机收到的状态时间、预计结束与终态时刻。"""
    errors = []
    for h in sim.standalone_hosts:
        if sim.board_sent is None or h._offline_err:
            continue
        offset = h._clock_skew or 0
        now = sim.world.now + offset
        payload = sim.board_sent.get(h.id) or {}
        if (h.status_dict() or {}).get("t") != now or payload.get("t") != now:
            errors.append(("clock_skew", f"{h.id} 状态或下发时间未对齐本机时钟 {now}"))
        # 模拟只有一个已登记项目，任务数远低于裁剪上限。按源表核对，整批丢失也能发现。
        home = host_caps(h.cfg).home
        jobs = payload.get("jobs") or {}
        for (project, name), src in sim.world.last_board_deps["jobs"].items():
            if src.get("host") == h.id or src.get("home") == home:
                continue
            entry = jobs.get(project, {}).get(name)
            if entry is None:
                errors.append(("clock_skew", f"{h.id} 缺少跨机任务 {project}/{name}"))
                continue
            for field, wire in (("eta", "e"), ("st_t", "st"), ("t1", "t1")):
                value = src.get(field)
                if value is None:
                    continue
                got = entry.get(wire)
                if got is None or abs(got - offset - value) > (30 if wire == "e" else 0.5):
                    errors.append(("clock_skew", f"{h.id} {project}/{name} {field}={value} 偏移 {offset}，收到 {got}"))
    return errors


def check_stale_peer(sim: Any) -> list[tuple[str, str]]:
    """模拟首行已认领、状态过期但待办还在宽限期的竞争窗口。"""
    if not sim.stale_peer:
        return []
    reader, owner, name, att, raced = sim.stale_peer
    w, hid = reader.worker, owner.id
    q = sim.queues[0].q
    errors = []
    if any(hid in table for table in (w.peer_st, w.peer_by, w.peer_ends, w.shared_peers(q))):
        errors.append(("stale_peer", f"{reader.id} 仍使用过期的 {hid} 容量、用量或结束时刻"))
    if not any(h == hid and name in lane["jobs"] for h, _, _, lane in w.peer_todo):
        errors.append(("stale_peer", f"{hid} 的 {name} 在待办宽限期内丢失"))
    if any(j.get("host") == hid or j["name"] == name for lane in w.plan["lanes"] for j in lane["jobs"]):
        errors.append(("stale_peer", f"{reader.id} 向陈旧主机排期或重排了在跑的 {name}"))
    cur = reader.m.queue.read_current(q["state"])
    if att is not None or not raced or not any(c[0] == name and c[3] == hid for c in cur):
        errors.append(("shared_claim_exclusive", f"{reader.id} 未认出 {hid} 对 {name} 的在跑认领"))
    return errors


def check_borrow_reclaim(sim: Any) -> list[tuple[str, str]]:
    """机主回到卡 0，逐卡检查退让、冷却和恢复；虚拟进程表独立记录自然退出。"""
    if sim.reclaim_at is None:
        return []
    h = sim.borrower
    card = f"GPU-{h.id}-0"
    blocked = sim.world.now - sim.reclaim_at < h.m.GUEST_QUIET_S
    owners = h.status_dict()["room"]["owner"]
    errors = []
    if set(owners) != ({card} if blocked else set()):
        errors.append(("borrow_reclaim", f"{h.id} 退让卡 {owners} 与机主回卡时间 {sim.reclaim_at} 不符"))
    if blocked and any(j["host"] == h.id and card in j["gpus"] for j in sim.last_launched):
        errors.append(("borrow_reclaim", f"{h.id} 回抢或冷却期仍向 {card} 放行新任务"))
    alive = {pid for pid, job in sim._live_pids.items() if job["host"] == h.id}
    if alive != {j["pid"] for j in _running_entries(h) if not j.get("killing")}:
        errors.append(("borrow_reclaim", f"{h.id} 机主回卡打断了仍存活的任务"))
    return errors


def check_reservation_progress(sim: Any) -> list[tuple[str, str]]:
    """不变量 9：屏障与独占预约一致且无旧预约互锁——被屏障跳过的独占请求不得残留有效预约，空卡后不得持续互相等待。"""
    violations: list[tuple[str, str]] = []
    launched_hosts = {rec.get("host") for rec in (getattr(sim, "last_launched", ()) or ())}
    stalls = getattr(sim, "_rsv_stalls", None)
    if stalls is None:
        stalls = {}
        setattr(sim, "_rsv_stalls", stalls)

    for h in _iter_hosts(sim):
        if getattr(h, "_offline_err", None):
            stalls.pop(h.id, None)
            continue
        w = getattr(h, "_w", None)
        st = h.status_dict() if hasattr(h, "status_dict") else None
        if w is None or not isinstance(st, dict):
            continue
        live_holds = dict(getattr(w, "excl_hold", None) or {})
        room = st.get("room") or {}
        pub_holds = dict(room.get("holds") or {})
        waiting = st.get("waiting") or []

        # 1) 本轮被屏障直接跳过的等待项（带 pos.behind），绝不得继续持有活体或已发布的独占预约
        behind_keys: set[str] = set()
        barrier_items: list[tuple[str, str]] = []
        for wt in waiting:
            if not isinstance(wt, dict):
                continue
            pos = wt.get("pos") or {}
            wk = wt.get("key")
            if pos.get("barrier"):
                barrier_items.append((str(wt.get("project") or ""), str(wt.get("name") or "")))
            if pos.get("behind") and wk:
                behind_keys.add(str(wk))
        stale_behind = sorted((set(live_holds) | set(pub_holds)) & behind_keys)
        if stale_behind:
            violations.append((
                "reservation_progress",
                f"主机 {h.id} 已被屏障跳过的独占请求仍残留有效预约：{stale_behind}（barrier={barrier_items}）",
            ))

        # 2) 已发布的 room.holds 不得包含 live_holds 已撤销的旧预约
        ghost_pub = sorted(set(pub_holds) - set(live_holds))
        if ghost_pub:
            violations.append((
                "reservation_progress",
                f"主机 {h.id} 发布状态 room.holds 残留已撤销的旧预约：{ghost_pub}",
            ))

        # 3) 空卡无外部阻挡时，不得连续多步卡在「屏障×旧预约」或「重叠旧预约」零进展互锁
        has_runs = bool(_running_entries(h))
        has_ext = bool(room.get("owner") or room.get("unacct") or st.get("external") or st.get("gpu_procs"))
        has_ovr = any(o.get("kind") in ("pause", "drain") for o in (st.get("overrides") or ()))
        hold_vals = list(live_holds.values())
        has_overlap = False
        for idx, hv in enumerate(hold_vals):
            cs1 = set(hv.get("cards") or ())
            for hv2 in hold_vals[idx + 1:]:
                cs2 = set(hv2.get("cards") or ())
                if "*" in cs1 or "*" in cs2 or not cs1.isdisjoint(cs2):
                    has_overlap = True
                    break
            if has_overlap:
                break
        if not has_runs and not has_ext and not has_ovr and h.id not in launched_hosts and live_holds and (barrier_items or has_overlap):
            sig = (tuple(sorted(live_holds.keys())), tuple(sorted(barrier_items)))
            if stalls.get(h.id) == sig:
                violations.append((
                    "reservation_progress",
                    f"主机 {h.id} 空卡无外部阻挡却连续两步停滞在旧预约互锁：holds={sorted(live_holds)} barrier={barrier_items}",
                ))
            stalls[h.id] = sig
        else:
            stalls.pop(h.id, None)
    return violations


ALL_CHECKS = (
    check_shared_claim_exclusive,
    check_dep_order_guard,
    check_plan_dep_block_consistent,
    check_queue_row_conservation,
    check_alert_key_unique,
    check_clock_skew,
    check_stale_peer,
    check_borrow_reclaim,
    check_reservation_progress,
)


def check_invariants(sim: Any) -> list[tuple[str, str]]:
    """执行全部调度不变量检查，返回 [(invariant_name, detail), ...]。"""
    found: list[tuple[str, str]] = []
    for fn in ALL_CHECKS:
        found.extend(fn(sim))
    return found


def assert_invariants(sim: Any) -> None:
    """校验当前模拟状态满足全部调度不变量；违例时抛出带种子、步号与最小场景摘要的 InvariantViolation。"""
    found = check_invariants(sim)
    if not found:
        return
    inv, detail = found[0]
    if len(found) > 1:
        extra = "；另检出 " + "；".join(f"[{k}] {d}" for k, d in found[1:4])
        detail = detail + extra
    summary = sim.format_summary() if hasattr(sim, "format_summary") else ""
    raise InvariantViolation(
        seed=getattr(sim, "seed", 0),
        step=getattr(sim, "step", 0),
        invariant=inv,
        detail=detail,
        summary=summary,
    )
