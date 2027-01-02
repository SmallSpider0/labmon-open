"""供给侧投递、发件箱与补偿、切主冻结及采样水位。"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..i18n import notice
from .. import colab_cli as CC
from .. import fleetgrab as FG
from .. import lease as LS
from .. import store as DB
from .. import util
from ..config import project_pauses
from ..records import log_events

from . import dispatch_queue, reservations as R
from .card_lifecycle import allows_evidence, transition
from .guard import (
    verified_cancel, _recovery_owned, _vm_stopping, unused_launch_agent,
    _occupied_identities, freeze_card, guard_view, may_have_started, provider_health,
    release_permit, rescue_notice, supply_blocked,
)
from .attempts import _is_project_archived, confirm_instance_stopped, current_release_permit_in_conn, _prefetch_board_deps_for_pool
from .model import (
    LIVE_SESSION_STATUSES, reconciled_sessions, idle_session, web_sample_ready,
    valid_endpoint, _queue_outbox_in_tx, GRAB_TERMINAL, rollback_instance, manual_stop_conflict, session_changes_blocked, session_conflict, stop_kind,
    _grab_already_delivered, _withdraw_unclaimed, _session_matches_targets, card_slots, slot_items, GRAB_LAUNCH_FAIL_TRIP, _has_provider_baseline, _json_loads_dict, _mapping_or_empty, _mem_watermark,
    _merge_provider_baseline, _norm_colab_grab, _notify_colab_grab, _persisted_provider_watermark,
    _advance_watermark, _provider_row, _provider_sample_baseline, _same_sample_stream, _save_grab_in_tx,
    _sessions_snapshot_trustworthy, _update_mem_watermark, _write_provider_state_in_tx, canonical_pool_id,
    colab_pool_owner, is_pool_owned_session, _pool_effective_targets, queued_targets,
)
from .billing import _reserve_cu_check_in_conn
from .schedule import _QueueRound, card_born_at, fits_lifetime, packing_history
from .pools import _POOL_SELECT, _is_member_in_conn, _pool_grab


def public_assignment(pool, heartbeat):
    """心跳只提示一项。供给端实际开工时再向主节点领取互斥许可。"""
    if not pool or not heartbeat.get("drive_public_ready"):
        return {}
    mode = pool["public_policy"]
    wanted = ("approved", "pending") if mode == "auto_append" else (("approved",) if mode == "submit" else ())
    for target in wanted:
        for row in pool["public_submissions"]:
            if row["state"] == target:
                return {"public_assignment": dict(user=row["user"], resource=row["resource"])}
    return {}


def record_grab_op_delivered(
    pool_id: str, op_id: str, delivered_at: float, *, payload=None, defer=False, claim=True,
    provider_boot_id: str | None = None, provider_sample_seq: int | None = None,
    provider_observed_at: float | None = None,
) -> bool:
    """在同一写事务核对当前申请、档位和预算，登记领取时间与供给采样基线。"""
    from .. import agent
    pid, oid = canonical_pool_id(pool_id), op_id.strip()
    now = round(delivered_at, 6)
    if not oid or not LS.primary():
        return False
    with DB.colab_write_tx("终检并领取 Colab 开卡指令") as conn:
        pool = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
        if not pool:
            return False
        ps, grab = _pool_grab(pool)
        task = _new_task(grab, oid)
        if not task or grab["lease_frozen"] or not LS.primary():
            return False
        att = task["attempt"]
        target = {"accel": att.get("accel"), "high_mem": bool(att.get("high_mem"))}
        allowed = _pool_effective_targets(pool, grab)
        jid = task.get("job_id")
        current: dict[str, Any] = {"targets": allowed, "target_block_reason": None}
        if isinstance(jid, int):
            allowed = queued_targets(conn, pid, jid, allowed, task=current, dispatch_at=now)
        matches = payload is None or (payload.get("accel") == target["accel"]
                  and bool(payload.get("high_mem")) == target["high_mem"]
                  and payload.get("session_name") == att.get("session_name"))
        if not matches or target not in allowed:
            inflight = frozenset(agent.provider_status(pid, t=now).get("inflight_ops") or ())
            if claim and not _grab_already_delivered(pid, task, inflight):
                _withdraw_unclaimed(grab, task, round(now))
                task.update(current, rev=task["rev"] + 1, updated_at=round(now))
                _save_grab_in_tx(conn, pid, ps, grab, now)
            return False
        if session_changes_blocked(agent.provider_status(pid, t=now), grab, pid):
            if defer:
                raise DispatchFrozen
            return False
        if not _provider_admitted(conn, pid, now, ps, task.get("submitted_by"), defer):
            return False
        if claim:
            base = _provider_sample_baseline(pid, grab, boot_id=provider_boot_id,
                                             sample_seq=provider_sample_seq, observed_at=provider_observed_at)
            if att.get("first_delivered_at") is None:
                att["first_delivered_at"] = now
            att["last_delivered_at"] = max(now, float(att.get("last_delivered_at") or 0))
            merged = _merge_provider_baseline(att.get("prov_base"), base)
            if _has_provider_baseline(merged):
                att["prov_base"] = merged
            ps["grab"] = grab
            _write_provider_state_in_tx(conn, pid, ps)
        return True


def record_stop_op_delivered(
    pool_id: str,
    op_id: str,
    *,
    provider_boot_id: str | None = None,
    provider_sample_seq: int | None = None,
    provider_observed_at: float | None = None,
    t: float | None = None,
    payload: Mapping[str, Any] | None = None,
) -> bool:
    """领取和撤单竞争同一写事务。只有当前指令仍获许可且已落库，长轮询才能返回它。"""
    if not LS.primary() or not op_id.strip():
        return False
    pid, oid = canonical_pool_id(pool_id), op_id.strip()
    now = util.now() if t is None else t
    idle = payload is None or payload.get("release_kind") == "idle"
    board_jobs = _prefetch_board_deps_for_pool(pid, now) if idle else {}
    history = packing_history(pid, now) if idle else None
    with DB.colab_write_tx("终检并领取 Colab 池停卡指令") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
        if row is None or not LS.primary():
            return False
        ps, grab = _pool_grab(row)
        if oid in grab["pending_cancels"]:
            return False
        for name, card in grab["warm_cards"].items():
            if card.get("state") != "releasing" or card.get("stop_op_id") != oid:
                continue
            if (not is_pool_owned_session(name, grab, pool_id=pid) or
                    (payload is not None and (name != payload.get("session_name") or not _command_matches_card(card, payload)))):
                return False
            if not _cancel_stop_matches(conn, pid, grab, card, payload, now):
                return False
            occupied = _occupied_identities(conn, pid) if idle or card.get("unstarted_op_id") else set()
            if not current_release_permit_in_conn(
                    conn, pid, grab, card, now, row[8], board_jobs, history, _QueueRound(), occupied):
                return False
            base = _provider_sample_baseline(pid, grab, boot_id=provider_boot_id, sample_seq=provider_sample_seq,
                                             observed_at=provider_observed_at)
            merged = _merge_provider_baseline(card.get("release_prov_base"), base)
            if _has_provider_baseline(merged) and merged != card.get("release_prov_base"):
                card["release_prov_base"] = merged
            elif card.get("stop_delivered") is True:
                return True
            card["stop_delivered"] = True
            ps["grab"] = grab
            _write_provider_state_in_tx(conn, pid, ps)
            return True
    return False


def _resolve_board_url_for_ephemeral() -> str:
    """解析看板对 Colab 远端 Agent 可达的入口地址（优先 ephemeral_urls，其次 public_url）。"""
    try:
        from .. import config as C
        srv = C.server()
        ep_urls = srv.get("ephemeral_urls") or []
        if ep_urls:
            return str(ep_urls[0]).rstrip("/")
        pub = srv.get("public_url")
        if pub:
            return str(pub).rstrip("/")
    except Exception:  # noqa: BLE001 — 未配置 [server] 时由 Provider 守护使用当前活跃看板地址兜底
        pass
    return ""


def _rollback_launch_reservation(
    pid: str,
    sname: str,
    hid: str,
    iid: str,
    now: float,
    *,
    reason: str,
    launch_op_id: str | None = None,
) -> None:
    """当 ephemeral.register_agent 失败时回滚预留租约：保留原 idle_since 绝不续命，连续 3 次失败冻结复核并告警（P1-N05）。"""
    events: list[dict[str, Any]] = []
    notify_msg: tuple[str, str] | None = None
    with DB.colab_write_tx("回滚失败的 Colab 热卡启动预留") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is not None:
            owner = str(row[1])
            pstate, grab = _pool_grab(row)
            card = (grab.get("warm_cards") or {}).get(sname)
            # 注册在事务外执行，迟到的失败不能释放已隔离或已换代的预约。
            if (isinstance(card, dict) and card.get("state") == "launching" and not grab.get("lease_frozen")
                    and not card.get("launch_cancel") and card.get("host_id") == hid and card.get("instance_id") == iid
                    and (not launch_op_id or card.get("launch_op_id") == launch_op_id)):
                conn.execute(
                    "UPDATE colab_leases SET state = 'released', released_at = COALESCE(released_at, ?) "
                    "WHERE pool_id = ? AND lease_id = ? AND job_id IS NULL AND state = 'active'",
                    (now, pid, card["lease_id"]),
                )
                fails = int(card.get("launch_fail_count") or 0) + 1
                from .drive_plan import clear
                clear(card)
                rollback_instance(card)
                card["launch_fail_count"] = fails
                card["last_launch_error"] = reason
                card["job_id"] = None
                card["attempt_id"] = None
                card.pop("pending_job", None)
                card.pop("launch_op_id", None)
                card.pop("launch_deadline", None)
                card.pop("process_started", None)
                if fails >= GRAB_LAUNCH_FAIL_TRIP:
                    freeze_card(card, "register_failed", f"注册 Agent 连续失败 {fails} 次，待核对实例")
                    notify_msg = (owner, notice("register", pool=pid, session=sname, count=fails, reason=reason))
                else:
                    card["state"] = "warm_idle"
                    # 保留原有首次空闲/创建时间，绝不重置 idle_since 导致失败热卡永远躲过空闲释放
                    card["idle_since"] = float(card.get("first_idle_at") or card.get("created_at") or now)
                    events.append({
                        "kind": "grab",
                        "host": hid or pid,
                        "who": owner,
                        "msg": f"Colab 池 {pid} 热卡 {sname} 注册临时 Agent 失败（第 {fails} 次）已回滚预留：{reason}",
                    })
                _save_grab_in_tx(conn, pid, pstate, grab, now)
    flush_pool_side_effects(pid, t=now)
    if events:
        log_events(events, now)
    if notify_msg is not None:
        _notify_colab_grab(notify_msg[0], notify_msg[1])


def _has_active_lease_switch_work(grab: Mapping[str, Any]) -> bool:
    """切主时冻结在途意图和启动结果未明的槽。已确认运行的槽可继续执行。"""
    if grab.get("manual_stops"):
        return True
    for t in grab.get("tasks") or []:
        if isinstance(t, Mapping) and str(t.get("status") or "") not in GRAB_TERMINAL:
            return True
    for c in (grab.get("warm_cards") or {}).values():
        if isinstance(c, Mapping) and (DB.launch_reserved(c) or c.get("state") == "start_pending" or any(
                DB.launch_reserved(slot) or (slot.get("state") != "busy" and may_have_started(slot))
                for slot in card_slots(c))):
            return True
    for item in grab.get("pending_outbox") or []:
        if isinstance(item, Mapping) and str(item.get("op") or "") in ("new", "launch_worker"):
            return True
    return False


def _ensure_lease_owner_checked_in_tx(
    grab: dict[str, Any],
    owner_node: str,
    now: float,
    *,
    pid: str,
    owner: str,
    events: list[dict[str, Any]] | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """各主节点业务入口统一检测切主，覆盖在途抢卡、未结冷启动预约和未清发件箱。"""
    prev_owner = grab.get("lease_owner")
    had_work = _has_active_lease_switch_work(grab)
    sw, affected = FG.apply_lease_owner_guard(
        grab, owner_node, now, on_reset_waiting=lambda x: x.__setitem__("matched_target", None),
    )
    if not sw and prev_owner and str(prev_owner) != str(owner_node) and had_work:
        sw = True
    if sw:
        grab["lease_owner"] = owner_node
        grab["lease_frozen"] = True
        if events is not None:
            events.append({
                "kind": "grab", "host": pid, "who": owner,
                "msg": f"检测到主备切换，已整池冻结 Colab 池 {pid} 自动抢卡与在途启动（含 {len(affected)} 项在途/守候任务）",
            })
    elif not prev_owner:
        grab["lease_owner"] = owner_node
    return sw, affected


class DispatchFrozen(Exception):
    """临时冻结，保留发件箱条目。"""


def is_pool_dispatch_frozen(pool_id: str, *, t: float | None = None) -> bool:
    now = util.now() if t is None else t
    return is_pool_lease_frozen(pool_id, t=now) or supply_blocked(pool_id, now)


def is_pool_lease_frozen(pool_id: str, *, t: float | None = None) -> bool:
    """检查指定 Colab 池是否因主备切换处于整池冻结态；若检测到新主尚未落库冻结则立即原子冻结（P1-N06/P1-R04）。"""
    pid = canonical_pool_id(pool_id)
    with DB.colab_read_conn() as conn:
        if conn is None:
            return False
        row = conn.execute("SELECT owner, provider_state FROM colab_pools WHERE pool_id = ?", (pid,)).fetchone()
    if row is None:
        return False
    grab0 = _norm_colab_grab(_json_loads_dict(row[1]).get("grab"))
    if grab0.get("lease_frozen"):
        return True
    cur_node = LS.ident()
    prev_owner = grab0.get("lease_owner")
    if prev_owner and str(prev_owner) != str(cur_node) and LS.primary():
        now = util.now() if t is None else float(t)
        events: list[dict[str, Any]] = []
        frozen_now = False
        with DB.colab_write_tx("检测主备切换并冻结 Colab 池") as conn:
            r2 = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if r2 is not None:
                ps2, g2 = _pool_grab(r2)
                sw, _ = _ensure_lease_owner_checked_in_tx(g2, cur_node, now, pid=pid, owner=str(r2[1]), events=events)
                if sw or g2.get("lease_owner") != ps2.get("grab", {}).get("lease_owner"):
                    _save_grab_in_tx(conn, pid, ps2, g2, now)
                frozen_now = bool(g2.get("lease_frozen"))
        if events:
            log_events(events, now)
        return frozen_now
    return False


def flush_pool_side_effects(pool_id: str, *, t: float | None = None) -> dict[str, int]:
    """幂等冲刷同事务持久化的 pending_cancels、pending_outbox 与 pending_cleanups（先作废旧指令再入新指令；清理异常不误吞，P0-R02/P1-R08/P2-R01）。"""
    if not LS.primary():
        return {"cancelled": 0, "enqueued": 0, "cleaned": 0}
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else float(t)
    with DB.colab_read_conn() as conn:
        if conn is None:
            return {"cancelled": 0, "enqueued": 0, "cleaned": 0}
        row = _provider_row(conn, pid)
    if row is None:
        return {"cancelled": 0, "enqueued": 0, "cleaned": 0}
    grab0 = _norm_colab_grab(_json_loads_dict(row[0]).get("grab"))
    pcn_items = list(grab0.get("pending_cancels") or [])
    po_items = list(grab0.get("pending_outbox") or [])
    pc_items = list(grab0.get("pending_cleanups") or [])
    if not pcn_items and not po_items and not pc_items:
        return {"cancelled": 0, "enqueued": 0, "cleaned": 0}

    from .. import agent as AG
    from .. import ephemeral as EP

    done_cancels: set[str] = set()
    for cid in pcn_items:
        c_s = str(cid or "").strip()
        if not c_s:
            done_cancels.add(c_s)
            continue
        try:
            AG.provider_cancel_op(pid, c_s)
            done_cancels.add(c_s)
        except Exception as exc:  # noqa: BLE001 — 作废写盘失败保留重试
            dispatch_queue.failed(pid, "cancel", exc)
            continue

    # 严格按 control_gen ASC 顺序冲刷 pending_outbox；任一低代次失败立即 break，杜绝高代次越序投递
    ordered_po = sorted(
        po_items,
        key=lambda x: (int(x.get("control_gen") or 0), float(x.get("created_at") or 0.0), str(x.get("op_id") or "")),
    )
    done_oids: set[str] = set()
    for item in ordered_po:
        oid = str(item.get("op_id") or "").strip()
        op_name = str(item.get("op") or "").strip()
        if not oid or not op_name:
            done_oids.add(oid)
            continue
        cancel_old = str(item.get("cancel_op_id") or "").strip()
        try:
            if cancel_old:
                AG.provider_cancel_op(pid, cancel_old)
            AG.provider_enqueue(
                pid,
                op_name,
                _mapping_or_empty(item.get("payload")),
                op_id=oid,
                control_gen=item.get("control_gen"),
                t=now,
            )
            done_oids.add(oid)
        except Exception as exc:  # noqa: BLE001 — 低代次持久化失败立即停止冲刷更高代次，下轮按序补刷
            dispatch_queue.failed(pid, "enqueue", exc)
            break

    done_clean_keys: set[tuple[str, str | None]] = set()
    for rec in pc_items:
        hid = str(rec.get("host_id") or "").strip()
        iid = str(rec.get("instance_id") or "").strip() or None
        if not hid:
            done_clean_keys.add((hid, iid))
            continue
        stopped_at = rec.get("created_at", now)
        try:
            confirmed = False
            if iid:
                try:
                    # strict_read=True 区分「文件已不存在」与「读取/写入 IO 失败」，绝不吞读错误清补偿
                    confirmed = EP.confirm_managed_release(
                        hid, iid, pool_id=pid, provider_stopped=True,
                        force_undrained=True, strict_read=True, t=stopped_at,
                    )
                except EP.EphemeralError as ee:
                    if ee.code != 404:
                        raise
            if not confirmed:
                confirm_instance_stopped(hid, iid, strict_read=True, t=stopped_at)
            AG.revoke_token(hid, instance_id=iid)
            done_clean_keys.add((hid, iid))
        except Exception as exc:  # noqa: BLE001 — 收尾失败保留在 pending_cleanups，下轮重试杜绝永久占槽
            dispatch_queue.failed(pid, "cleanup", exc)
            continue

    if done_cancels or done_oids or done_clean_keys:
        with DB.colab_write_tx("清理已完成的 Colab 池事务发件箱与补偿项") as conn:
            r2 = _provider_row(conn, pid)
            if r2 is not None:
                ps2 = _json_loads_dict(r2[0])
                g2 = _norm_colab_grab(ps2.get("grab"))
                g2["pending_cancels"] = [
                    x for x in (g2.get("pending_cancels") or [])
                    if str(x or "").strip() not in done_cancels
                ]
                g2["pending_outbox"] = [
                    x for x in (g2.get("pending_outbox") or [])
                    if str(x.get("op_id") or "") not in done_oids
                ]
                g2["pending_cleanups"] = [
                    x for x in (g2.get("pending_cleanups") or [])
                    if (str(x.get("host_id") or "").strip(), str(x.get("instance_id") or "").strip() or None) not in done_clean_keys
                ]
                ps2["grab"] = g2
                _write_provider_state_in_tx(conn, pid, ps2)
    return {"cancelled": len(done_cancels), "enqueued": len(done_oids), "cleaned": len(done_clean_keys)}


def _can_start_prepared(pid, card):
    from .drive_plan import valid_start
    from .attempts import _is_project_archived
    from .pools import _is_member_in_conn
    with DB.colab_read_conn() as conn:
        return bool(conn and valid_start(conn, pid, card) and _is_member_in_conn(conn, pid, card["submitted_by"])
                    and not _is_project_archived(card["project"]) and conn.execute(
                        "SELECT 1 FROM colab_jobs WHERE pool_id=? AND job_id=? AND status='queued' AND project=? AND submitted_by=?",
                        (pid, card["job_id"], card["project"], card["submitted_by"])).fetchone())


def _new_task(grab, oid):
    """只允许尚未取消、等待原申请投递的意图。"""
    if oid in (grab.get("pending_cancels") or ()):
        return None
    for task in grab["tasks"]:
        attempt = _mapping_or_empty(task.get("attempt"))
        if task.get("status") != "submitting" or attempt.get("op_id") != oid:
            continue
        cancelled = task.get("cancel_requested") and task.get("cancel_op_id") in (None, "", oid)
        if not cancelled and not attempt.get("cancel_requested"):
            return task
    return None


def _provider_admitted(conn, pid, now, ps, user, defer, *, card=None):
    """从预约到实际投递间可能刷新余额或调整上限。已有预留只计一次。"""
    ok, _, _ = _reserve_cu_check_in_conn(conn, pid, None, now, ps=ps, submitted_by=user or colab_pool_owner(pid) or "")
    if ok and card:
        pending = _mapping_or_empty(card.get("pending_job"))
        ok = fits_lifetime(pending, card, now, fresh=bool(pending.get("fresh")))
    if ok:
        return True
    if defer:
        raise DispatchFrozen
    return False


LAUNCH_RETRY_LIMIT = 2
LAUNCH_BACKOFF_S = 5
LAUNCH_PROBE_GRACE_S = 900
_LAUNCH_PROBE_DELAYS = (LAUNCH_BACKOFF_S, 15, 30, 60, 120)


def launch_probe_delay(count, cooldown=0):
    """两端各用本机时钟，只传冷却剩余秒数。"""
    delay = _LAUNCH_PROBE_DELAYS[min(count, len(_LAUNCH_PROBE_DELAYS) - 1)]
    return max(delay, cooldown) if type(cooldown) in (int, float) else delay


def launch_probe_allowed(card, now, *, settling=False):
    deadline = card.get("launch_deadline")
    return bool(deadline and now < deadline + LAUNCH_PROBE_GRACE_S and DB.launch_reserved(card)
                and card.get("launch_op_id") and card.get("launch_claimed") == card["launch_op_id"]
                and card.get("hold_from") in (None, "launch_timeout", "launch_failed")
                and not card.get("identity_conflict") and not card.get("process_started")
                and valid_endpoint(card.get("endpoint")) and card.get("instance_id") and card.get("host_id")
                and (settling or card.get("launch_cancel") or card.get("launch_probe_code") not in ("lost", "before_exec")))


def _launch_probe_payload(pid, card):
    payload = {k: card.get(k) for k in ("session_name", "endpoint", "host_id", "instance_id",
                                       "lease_id", "lease_gen", "attempt_id", "adopted")}
    return dict(payload, pool_id=pid, probe_only=True, attach_by=card.get("attach_by", "name"),
                guard_version=1, launch_retry=card.get("launch_retry", 0),
                launch_probe_seq=card.get("launch_probe_seq", 0) + 1)


def queue_launch_probe(pid, grab, card, now):
    """补回遗失的同号复核。未收到新证据时只低频补单，不推进探测次数。"""
    due = card.get("launch_probe_next_at", card.get("launch_deadline"))
    if card.get("launch_cancel") and (card.get("launch_probe_pending") or not R.matches(pid, card)):
        return False
    if not due or now < due or not launch_probe_allowed(card, now):
        return False
    grab["control_gen"] += 1
    _queue_outbox_in_tx(grab, "launch_worker", _launch_probe_payload(pid, card), card["launch_op_id"], now)
    retry = now + _LAUNCH_PROBE_DELAYS[-1]
    card["launch_probe_next_at"] = retry if launch_probe_allowed(card, retry) else None
    return True


def _execution_evidence(body):
    conflict = ("alive", "online", "pid", "process_started", "remote_pid", "guard_pid", "agent_pid", "guard_state", "guard_version",
                "active_slots", "active_attempt_ids", "compute_state", "result_state", "slot_states")
    return any(body.get(k) for k in conflict)


def launch_unstarted(body, expected):
    """供给端和看板共用。只接受完整的未执行证明，不从丢失或旧版本字段推断。"""
    proof = body.get("unstarted")
    keys = ("attempt_id", "lease_id", "lease_gen")
    return (body.get("guard_missing") is True and isinstance(proof, dict)
            and not _execution_evidence(body)
            and all(proof.get(k) is True for k in ("no_entry", "no_compute", "no_output"))
            and type(proof.get("lease_gen")) is int and proof["lease_gen"] > 0
            and all(expected.get(k) and proof.get(k) == expected[k] for k in keys)
            and all(k not in body or (type(body[k]) is type(proof[k]) and body[k] == proof[k]) for k in keys))


def _launch_retry_available(body, proved):
    count = body.get("launch_retry", 0)
    if body.get("error_kind") == "lost":
        wait = body.get("probe_wait_s")
        if not proved or type(wait) not in (int, float) or not 0 <= wait < float("inf"):
            return False
    return type(count) is int and 0 <= count < LAUNCH_RETRY_LIMIT


def launch_action(body, *, proved=False, card=None):
    """丢失进程只接受已核实的原轮证明。复探自身未发出不能证明启动未发出。"""
    kind = body.get("error_kind")
    if body.get("ok") or kind not in ("probe_error", "lost") or _execution_evidence(body):
        return None
    if card and card.get("launch_cancel"):
        return "probe_retry" if kind == "probe_error" and not proved else None
    if body.get("retryable") is not True:
        return "probe_retry" if kind == "probe_error" else None
    if kind == "probe_error" and (action := _probe_action(body)):
        return action
    if card and card.get("launch_unverified"):
        return None
    return "launch_retry" if _launch_retry_available(body, proved) else None


def _probe_action(body):
    if body.get("reconciled") or body.get("exec_state") != "not_sent":
        return "probe_retry"
    if CC.kernel_budget_wait(body):
        return "budget_wait"
    if body.get("probe_stage") != "upload_env" or body.get("probe_wait_s"):
        return "probe_retry"
    return None


def launch_ack_matches(payload, body, *, resume=False):
    keys = ("session_name", "instance_id", "endpoint", "host_id", "pool_id")
    if body.get("launch_retry", 0) != payload.get("launch_retry", 0):
        return False
    if launch_action(body) == "budget_wait":
        # 看板只收原指令本序号的回执，供给端只执行重签的下一序号。
        seq = body.get("launch_probe_seq")
        return (type(seq) is int and payload.get("launch_probe_seq", 0) == seq + int(resume)
                and not payload.get("probe_only") and bool(payload.get("project"))
                and all(body.get(k) and body[k] == payload.get(k) for k in keys))
    return all(not body.get(k) or body[k] == payload.get(k) for k in keys)


def launch_retry_at(body, action, now):
    """跨轮启动同时遵守固定退避和控制内核创建预算。"""
    wait = body.get("probe_wait_s")
    if action == "launch_retry" and type(wait) in (int, float):
        return now + max(LAUNCH_BACKOFF_S, wait)
    return now + (wait if type(wait) in (int, float) and wait > 0 else LAUNCH_BACKOFF_S)


def launch_followup(cmd, body, now, decision=None):
    """原编号留在持久发件箱。旧轮次回执不撤单、不消耗重试次数。"""
    payload = cmd["payload"]
    count = payload.get("launch_retry", 0)
    if decision is None:
        decision = dict(action=launch_action(body), launch_probe_seq=body.get("launch_probe_seq", 0))
    if not launch_ack_matches(payload, body) or decision.get("ignored"):
        return cmd
    action = decision.get("action")
    if action not in ("probe_retry", "launch_retry", "budget_wait"):
        return None
    retry = action == "launch_retry"
    if retry and not all(body.get(k) for k in ("session_name", "instance_id")):
        return cmd
    seq = decision.get("launch_probe_seq", 0) + 1
    if not retry and payload.get("launch_probe_seq", 0) >= seq:
        return cmd
    updated = dict(cmd, retry_at=decision.get("retry_at") or launch_retry_at(body, action, now),
                   payload=dict(payload, probe_only=action == "probe_retry", launch_retry=count + int(retry),
                                launch_probe_seq=0 if retry else seq))
    updated.pop("picked_at", None)
    return updated


def _command_matches_card(card, payload):
    """投递时重读热卡，拒绝被换掉的实例及丢失收编证明的指令。"""
    if session_conflict(card, payload) or bool(card.get("adopted")) != bool(payload.get("adopted")):
        return False
    if card.get("attach_by", "name") != payload.get("attach_by", "name"):
        return False
    return not card.get("adopted") or all(
        card.get(k) and card[k] == payload.get(k) for k in ("endpoint", "instance_id", "host_id"))


def _launch_open(card, payload, now):
    due = card.get("launch_probe_next_at")
    if (card.get("launch_cancel") or card.get("state") != "launching" or now >= (card.get("launch_deadline") or 0)
            or card.get("process_started") or card.get("launch_unverified")):
        return False
    retry = card.get("launch_retry", payload.get("launch_retry", 0))
    seq = card.get("launch_probe_seq", 0)
    if due:
        if now < due or card.get("launch_claimed") != card.get("launch_op_id"):
            return False
        if card.get("launch_probe_code") == "before_exec":
            seq += 1
        elif card.get("launch_probe_code") == "lost" and card.get("launch_probe_pending"):
            retry, seq = retry + 1, 0
        else:
            return False
    return payload.get("launch_probe_seq", 0) == seq and payload.get("launch_retry", 0) == retry


def _materialize_launch(card, pid, oid, payload, now):
    """复核只返回原身份，不经过注册、签发或启动预算分支。"""
    if not card or not oid or card.get("launch_op_id") != oid or not LS.primary():
        return False
    if payload.get("probe_only") or not _launch_open(card, payload, now):
        if (not launch_probe_allowed(card, now) or payload.get("pool_id") != pid
                or (card.get("launch_cancel") and not R.matches(pid, card))
                or (not card.get("launch_cancel") and payload.get("launch_retry", 0) != card.get("launch_retry", 0))
                or any(payload.get(k) != card[k] for k in ("endpoint", "host_id", "instance_id"))):
            return False
        payload.clear()
        payload.update(_launch_probe_payload(pid, card))
        return True
    payload["launch_budget_s"] = card["launch_deadline"] - now
    return True


def _launch_round_matches(card, body):
    return (type(body.get("control_gen")) is int and body["control_gen"] > 0
            and type(card.get("launch_control_gen")) is int and body["control_gen"] == card["launch_control_gen"]
            and type(body.get("launch_probe_seq")) is int and type(body.get("launch_retry")) is int
            and body["launch_retry"] == card.get("launch_retry"))


def launch_proved(pid, card, body, now):
    if not (_launch_round_matches(card, body) and body.get("pool_id") == pid and body.get("ok") is False
            and _original_launch(card, body, now)):
        return False
    if launch_action(body) == "budget_wait":
        return _prior_unstarted(card, body)
    return (body.get("error_kind") == "lost" and body.get("reconciled") is True
            and body["launch_probe_seq"] > 0 and launch_unstarted(body, card))


def _prior_unstarted(card, body):
    """只串联本预约已核实的上一轮和本轮原启动的未发送回执。"""
    prior = card.get("launch_probe_prior")
    keys = ("pool_id", "op_id", "endpoint", "session_name", "host_id", "instance_id")
    return (bool(prior) and body["launch_probe_seq"] == card.get("launch_probe_seq", 0)
            and all(body.get(k, card[k]) == card[k] for k in ("attempt_id", "lease_id", "lease_gen"))
            and prior["launch_retry"] + 1 == body["launch_retry"] and prior["control_gen"] < body["control_gen"]
            and all(prior[k] == body[k] for k in keys)
            and prior["job_id"] == card.get("job_id") and prior["launch_deadline"] == card["launch_deadline"]
            and launch_unstarted(prior, card))


def _original_launch(card, body, now):
    keys = ("host_id", "instance_id", "endpoint", "session_name")
    return (launch_probe_allowed(card, now, settling=True)
            and all(body.get(k) and body[k] == card.get(k) for k in keys)
            and body.get("op_id") == card["launch_op_id"] == card.get("vm_launch_op_id")
            and card.get("attempt_id") == card.get("vm_init_attempt_id")
            and not any(card.get(k) for k in ("launch_unverified", "missing_since")))


def _launch_channel_clear(pid, card, rec):
    from .. import agent, ephemeral
    blocked = ("released", "revoked", "token_revoked", "stop_by", "stop_at")
    return (isinstance(rec, dict) and ephemeral._is_agent_rec(rec) and unused_launch_agent(rec) and rec.get("colab_pool") == pid
            and rec.get("expected_launch_op_id") == card["launch_op_id"] and rec.get("state") in ("online", "down")
            and all(rec.get(k) == card.get(k) for k in ("host_id", "instance_id", "project"))
            and not any(rec.get(k) for k in blocked) and not _vm_stopping(card, rec)
            and not ephemeral._channel_blocked(agent._chan(card["host_id"]), card["instance_id"]))


def _launch_session_clear(pid, grab, card, now):
    """只有暂缺可用观察、切主或其他操作在途返回 None。原会话冲突直接拒绝。"""
    from .. import agent
    name, oid = card["session_name"], card["launch_op_id"]
    if not _recovery_owned(name, card, grab, pid):
        return False
    status = agent.provider_status(pid, t=now, strict_read=True)
    inflight = set(status.get("inflight_ops") or ())
    # 清单尚未对账时也不能忽略原卡已出现的执行或身份冲突。
    if launch_conflict(card, status.get("sessions") or ()):
        return False
    if not web_sample_ready(pid, grab, status):
        return None
    live = reconciled_sessions(status, grab["warm_cards"]) or {}
    idle = _original_session(card, live.get(name, {}), oid in inflight)
    if idle is not True:
        return idle
    if (not LS.primary() or grab.get("lease_frozen") or grab.get("lease_owner") != LS.ident()
            or inflight - {oid} or session_changes_blocked(status, grab, pid)):
        return None
    return True


def launch_conflict(card, sessions):
    """原端点或原名称一旦出现竞争证据，后续空闲清单不能让旧证明重新生效。"""
    for item in sessions:
        if not isinstance(item, Mapping):
            continue
        if item.get("name") != card["session_name"] and item.get("endpoint") != card["endpoint"]:
            continue
        if (session_conflict(card, item) or item.get("host_id") not in (None, card["host_id"])
                or any(item.get(k) for k in ("attempt_id", "guard_state", "remote_pid", "lease_id", "lease_gen",
                                              "active_slots", "active_attempt_ids", "stop_requested", "release_claimed"))):
            return True
    return False


def _original_session(card, item, probing):
    # 复探从在途移入待发回执时仍会报忙。只有同号在途可由本次回执结清，否则等明确空闲。
    if item.get("local_busy") is True and probing and item.get("local_launch_op_id") == card["launch_op_id"]:
        item = dict(item, local_busy=False)
    if item.get("local_busy") is not False:
        return None
    return idle_session(card, item) and not session_conflict(card, item)


def _pending_launch_matches(conn, pid, card):
    pj = _mapping_or_empty(card.get("pending_job"))
    keys = ("job_id", "attempt_id", "lease_id", "lease_gen", "project", "submitted_by", "jobs_name", "job_name")
    if card.get("launch_cancel") and not R.matches(pid, card):
        return False
    if not all(card.get(k) and type(card[k]) is type(pj.get(k)) and card[k] == pj[k] for k in keys):
        return False
    row = conn.execute("""SELECT j.queue_id,j.line,j.cmd,j.name,q.jobs_name FROM colab_jobs j
        JOIN colab_queues q ON j.queue_id=q.queue_id WHERE j.pool_id=? AND j.job_id=? AND j.project=?
        AND j.submitted_by=? AND j.status='queued' AND j.current_attempt_id IS NULL""",
        (pid, card["job_id"], card["project"], card["submitted_by"])).fetchone()
    return (row and tuple(row) == tuple(pj.get(k) for k in ("queue_id", "line", "cmd", "job_name", "jobs_name"))
            and (bool(card.get("launch_cancel")) or
                 (_is_member_in_conn(conn, pid, card["submitted_by"]) and not _is_project_archived(card["project"]))))


def _reservation_clear(conn, pid, card, now, *, check_plan=True):
    from .drive_plan import unstarted_plan
    if not _pending_launch_matches(conn, pid, card):
        return False
    hid, iid = card["host_id"], card["instance_id"]
    if conn.execute("""SELECT 1 FROM colab_attempts WHERE attempt_id=? OR
            (status IN ('running','stopping') AND (host_id=? OR instance_id=? OR job_id=?)) LIMIT 1""",
            (card["attempt_id"], hid, iid, card["job_id"])).fetchone():
        return False
    row = conn.execute("""SELECT meta_json FROM colab_leases WHERE pool_id=? AND lease_id=? AND host_id=?
            AND instance_id=? AND holder=? AND project=? AND job_id IS NULL AND attempt_id IS NULL
            AND state='active' AND released_at IS NULL AND (expires_at IS NULL OR expires_at>?)
            AND NOT EXISTS (SELECT 1 FROM colab_leases WHERE lease_id<>? AND (host_id=? OR instance_id=?)
                            AND state IN ('active','releasing'))""",
            (pid, card["lease_id"], hid, iid, card["submitted_by"], card["project"], now, card["lease_id"], hid, iid)).fetchone()
    meta = _json_loads_dict(row[0]) if row else {}
    return (meta.get("reserved") is True and not meta.get("drive_result") and meta.get("reserved_job_id") == card["job_id"]
            and meta.get("reserved_attempt_id") == card["attempt_id"]
            and type(meta.get("lease_gen")) is int and type(card.get("lease_gen")) is int
            and meta.get("prev_instance_id") and meta["prev_instance_id"] == card["pending_job"].get("prev_instance_id")
            and all(meta.get(k) == card[k] for k in ("session_name", "endpoint", "launch_op_id", "lease_gen"))
            and (not check_plan or unstarted_plan(conn, pid, card, meta)))


def launch_undelivered(pid, card, status):
    """重试会清除领取标记。已经轮换、收到回执或实际送达过的操作都不能当作新单。"""
    from .. import agent
    oid = card.get("launch_op_id")
    return bool(oid and not any(card.get(k) for k in (
        "launch_claimed", "launch_retry", "launch_control_gen", "launch_probe_code", "launch_probe_count", "launch_probe_seq",
        "launch_probe_prior", "launch_probe_pending", "launch_unverified", "process_started", "identity_conflict",
        "sync_failed", "guard_state", "remote_pid", "agent_launched"))
        and card.get("result_state") == "unknown" and not agent.provider_op_was_delivered(pid, oid)
        and oid not in (status.get("inflight_ops") or ()) and not launch_conflict(card, status.get("sessions") or ()))


def launch_not_sent(pid, card, body, now):
    """只认原启动本轮的发送前阻断。复探没发出和前轮丢失均不能作证。"""
    return (not body.get("reconciled") and body.get("exec_state") == "not_sent"
            and launch_action(body) in ("launch_retry", "budget_wait") and body.get("error_kind") == "probe_error"
            and body.get("pool_id") == pid and body.get("ok") is False and _original_launch(card, body, now)
            and all(k not in body or (type(body[k]) is type(card[k]) and body[k] == card[k])
                    for k in ("lease_id", "lease_gen", "attempt_id"))
            and _launch_round_matches(card, body) and body["launch_retry"] == 0
            and body["launch_probe_seq"] == card.get("launch_probe_seq", 0))


def _unsent_ready(pid, grab, card, rec, now):
    from .. import agent
    status = agent.provider_status(pid, t=now, strict_read=True)
    if (card.get("launch_unverified") or card.get("sync_failed") or card.get("missing_since")
            or not web_sample_ready(pid, grab, status)
            or not _recovery_owned(card["session_name"], card, grab, pid)
            or card.get("vm_launch_op_id") != card.get("launch_op_id")
            or card.get("vm_init_attempt_id") != card.get("attempt_id")
            or status.get("inflight_ops") or launch_conflict(card, status.get("sessions") or ())):
        return False
    undelivered = launch_undelivered(pid, card, status)
    if not undelivered and not (rec and card.get("launch_not_sent") == R.identity(pid, card)):
        return False
    return _unsent_session(grab, card, status, undelivered)


def _prepare_quiet(card, status):
    if card.get("drive_stage") == "preparing" and card.get("prepare_dispatched", True):
        from .model import _is_sample_after_provider_baseline, _norm_provider_baseline
        baseline = card["launch_cancel"].get("withdrawn")
        if not baseline or not _is_sample_after_provider_baseline(baseline, **_norm_provider_baseline(status)):
            return False
    return True


def _unsent_session(grab, card, status, undelivered):
    if not _prepare_quiet(card, status):
        return False
    session = (reconciled_sessions(status, grab["warm_cards"]) or {}).get(card["session_name"])
    if session:
        # 首次收编尚未收到本地绑定时，只允许从未下发准备或启动的原单。
        if undelivered and not session.get("instance_id") and not card.get("prepare_dispatched") and not card.get("launch_cancel", {}).get("withdrawn"):
            return not session.get("local_busy") and session.get("endpoint") == card["endpoint"]
        return idle_session(card, session)
    # 新申请的卡可先收到创建回执，尚无清单。Drive 准备须等明确空闲。
    return bool(card["pending_job"].get("fresh") and undelivered and not card.get("prepare_dispatched", card.get("sync_mode") == "auto")
                and status.get("online") and status.get("reconciled") and not status.get("sessions_ambiguous"))


def _unstarted_transition(card, now, unsent):
    candidate = dict(card)
    if unsent and card.get("drive_stage") == "preparing" and card.get("prepared_launch"):
        for key in ("prepare_until", "prepared_launch", "prepare_failed"):
            candidate.pop(key, None)
        candidate["drive_stage"] = "ready"
    if card["state"] == "launching":
        freeze_card(candidate, "launch_failed", "", now=now)
    return transition(candidate, "launch_unstarted", now=now, evidence=dict(idle_verified=True, reservation_verified=True))


def _launch_channel_ready(pid, card, rec, unsent):
    if unsent and rec is None:
        from .. import agent, ephemeral
        return not ephemeral._channel_blocked(agent._chan(card["host_id"]), card["instance_id"])
    return _launch_channel_clear(pid, card, rec)


def unstarted_ready(conn, pid, grab, card, rec, now, *, unsent=False):
    """重试与结转共用原预约的通道、任务、租约、交付和会话核验。"""
    if not LS.primary() or grab.get("lease_frozen") or grab.get("lease_owner") != LS.ident():
        return None
    if not _launch_channel_ready(pid, card, rec, unsent):
        return False
    if not _reservation_clear(conn, pid, card, now):
        return False
    decision = _unstarted_transition(card, now, unsent)
    if not decision.allowed:
        return False
    ready = _unsent_ready(pid, grab, card, rec, now) if unsent else _launch_session_clear(pid, grab, card, now)
    return decision if ready is True else ready


def _retry_still_safe(conn, pid, grab, card, now):
    pending = card.get("launch_probe_pending")
    if not pending:
        return True
    from .. import ephemeral
    rec = ephemeral.load_json(ephemeral._file(card["host_id"]), None)
    return (pending["launch_probe_seq"] == card.get("launch_probe_seq")
            and pending["launch_deadline"] == card.get("launch_deadline") and pending["job_id"] == card.get("job_id")
            and launch_proved(pid, card, pending, now) and bool(unstarted_ready(conn, pid, grab, card, rec, now)))


def _claim_launch(card, oid, payload):
    # 领取前保留上轮完整证明，避免等待预算时过期却已丢失结转依据。
    card.pop("launch_not_sent", None)
    pending = card.pop("launch_probe_pending", None)
    if pending and pending.get("unstarted"):
        card["launch_probe_prior"] = pending
    card.pop("prev_instance_id", None)
    card.pop("launch_probe_code", None)
    card.pop("launch_probe_next_at", None)
    card.update(launch_claimed=oid, launch_retry=payload.get("launch_retry", 0),
                launch_probe_seq=payload.get("launch_probe_seq", 0), launch_control_gen=payload.get("control_gen"))


def pause_blocks_launch(conn, pid, card, now):
    """暂停时禁止签发。仅回收从未交付的冷启动预约，其余继续对账。"""
    from .. import agent
    from .sync import cancel_preparation
    if not project_pauses(now).reason(pid, card.get("project")):
        return False
    if card.get("state") == "launching" and launch_undelivered(pid, card, agent.provider_status(pid, t=now, strict_read=True)):
        cancel_preparation(conn, pid, card, now, requeue=True)
    return True


def _launch_admitted(pid, oid, sname, payload, now, defer, *, claim=False):
    """冷启签发前与返回前复核预约，未执行的禁用实例冻结复核。"""
    event = None
    with DB.colab_write_tx("复核 Colab 启动预约") as conn:
        pool = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
        if not pool or not LS.primary():
            return False
        ps, grab = _pool_grab(pool)
        card = grab["warm_cards"].get(sname)
        _defer_cancelled_launch(card, oid, defer)
        if (not card or grab["lease_frozen"] or not _launch_open(card, payload, now)
                or card.get("launch_op_id") != oid or card.get("instance_id") != payload.get("instance_id")
                or not _command_matches_card(card, payload) or not is_pool_owned_session(sname, grab, pool_id=pid)
                or not _retry_still_safe(conn, pid, grab, card, now)):
            return False
        if pause_blocks_launch(conn, pid, card, now):
            if card["state"] == "warm_idle":
                _save_grab_in_tx(conn, pid, ps, grab, now)
            return False
        targets = queued_targets(conn, pid, card["job_id"], _pool_effective_targets(pool, grab))
        if not _session_matches_targets(card, targets):
            from .. import agent
            from . import drive_plan
            if launch_undelivered(pid, card, agent.provider_status(pid, t=now, strict_read=True)):
                drive_plan.clear(card)
                conn.execute("UPDATE colab_leases SET state='released', released_at=? WHERE lease_id=? AND job_id IS NULL AND state='active'",
                             (now, card["lease_id"]))
                card.update(result_state="not_required", job_id=None, attempt_id=None)
                card.pop("pending_job", None)
                freeze_card(card, "target_revoked", "允许档位已变更，已取消启动并保留实例")
                _save_grab_in_tx(conn, pid, ps, grab, now)
                event = dict(kind="grab", host=pid, who=pool[1], msg=card["reconcile_reason"])
        elif _provider_admitted(conn, pid, now, ps, card.get("submitted_by"), defer, card=card):
            payload["idle_release_s"] = pool[8]
            if claim:
                _claim_launch(card, oid, payload)
                _save_grab_in_tx(conn, pid, ps, grab, now)
            return True
    if event:
        log_events([event], now)
    return False


def _cancel_stop_matches(conn, pid, grab, card, payload, now, *, materialize=False):
    from .. import agent
    from . import recovery
    p = card.get("cancel_release")
    if not p:
        return not payload or "cancel_identity" not in payload
    if not payload or payload.get("release_kind") != "manual":
        return False
    if not verified_cancel(conn, pid, grab, card, now, agent.provider_status(pid, t=now), releasing=True):
        return False
    keys = ("host_id", "instance_id", "endpoint", "session_name", "attempt_id", "lease_gen", "lease_id")
    if not all(payload.get(k) == p[k] for k in keys):
        return False
    identity = recovery.cancel_identity(p)
    if materialize:
        payload["cancel_identity"] = identity
    return payload.get("cancel_identity") == identity


def _materialize_stop(pid, grab, card, sname, oid, out, now, defer_frozen, idle_s):
    """停卡重投也要按当前卡核对交付、归属与手动标记。"""
    from .. import agent
    payload = out["payload"]
    if payload.get("manual_stop") is True:
        if grab.get("manual_stops", {}).get(oid) != payload or manual_stop_conflict(grab, sname, payload["endpoint"]):
            return None
        if agent.provider_status(pid, t=now, strict_read=True).get("inflight_ops"):
            if defer_frozen:
                raise DispatchFrozen
            return None
        return out
    if stop_kind(payload) == "delivery_expired":
        return None
    if not sname:
        return None
    # 仅当目标热卡仍处于 releasing 且当前 stop_op_id 精确匹配时才放行投递；若热卡已删或已换新 stop_op_id 则作废过时指令
    if not isinstance(card, Mapping) or card.get("state") != "releasing" or not oid or card.get("stop_op_id") != oid:
        return None
    kind = release_permit(card, grab, now, idle_s=idle_s)
    if not is_pool_owned_session(sname, grab, pool_id=pid) or not kind:
        return None
    if kind != "manual" and is_pool_dispatch_frozen(pid, t=now):
        if defer_frozen:
            raise DispatchFrozen
        return None
    if session_changes_blocked(agent.provider_status(pid, t=now), grab, pid):
        if defer_frozen:
            raise DispatchFrozen
        return None
    if card.get("cancel_release"):
        with DB.colab_read_conn() as conn:
            if not _cancel_stop_matches(conn, pid, grab, card, payload, now, materialize=True):
                return None
    if card.get("orphan"):
        with DB.colab_read_conn() as conn:
            if conn is None or _occupied_identities(conn, pid).intersection((card.get("host_id"), card.get("instance_id"))):
                return None
    payload.update(release_kind=kind, idle_release_s=idle_s)
    if card.get("unstarted_op_id"):
        payload["unstarted_op_id"] = card["unstarted_op_id"]
    if card.get("vm_launch_op_id"):
        payload["vm_launch_op_id"] = card["vm_launch_op_id"]
    return out


def _defer_cancelled_launch(card, oid, defer):
    # 返回空命令会给整个操作写销单墓碑，待核期间只暂缓本次投递。
    if defer and card and card.get("launch_cancel") and card.get("launch_op_id") == oid:
        raise DispatchFrozen


def _retire_stale_registration(pid, sname, oid, hid, iid, now):
    """撤单可能先于预注册落盘。已投递的原通道仍要接收迟到同步。"""
    from .. import ephemeral as EP
    with EP._locked(), DB.colab_read_conn() as conn:
        row = _provider_row(conn, pid)
        grab = _norm_colab_grab(_json_loads_dict(row[0]).get("grab")) if row else {}
        card = grab.get("warm_cards", {}).get(sname, {})
        if card.get("launch_op_id") == oid:
            return
        rec = EP._read_release_rec(hid, strict_read=True)
        if rec and rec.get("expected_launch_op_id") == oid and unused_launch_agent(rec):
            EP.retire_unstarted_unlocked(hid, iid, now)


def materialize_provider_command(
    pool_id: str,
    cmd: Mapping[str, Any],
    *,
    t: float | None = None,
    defer_frozen: bool = False,
    delivery: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """仅在 provider_poll 构建内存响应瞬间物化与终检：
    - new / launch_worker：切主冻结拦截；new 核对仍处于 submitting；launch_worker 传 expected_launch_op_id 按需签发短寿命 agent_token 永不落盘；
    - 手工 stop 只放行池主登记且仍未托管的原指令。
    - 托管 stop（铁律 4 / P1-Q08 / P2-Q03）：投递前核对对应热卡仍处于 releasing 且 stop_op_id == cmd["op_id"]，过时/残留 stop 一律自动作废跳过。"""
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else float(t)
    op = str(cmd.get("op") or "").strip()
    out = dict(cmd)
    payload = dict(cmd.get("payload") or {}) if isinstance(cmd.get("payload"), Mapping) else {}
    out["payload"] = payload

    from . import sharing
    if op in sharing.OPS:
        from .. import agent
        status = agent.provider_status(pid, t=now)
        if status.get("drive_share_ready"):
            command = sharing.materialize(pid, cmd)
            if not command or command["payload"]["scope"] != "public" or status.get("drive_public_protocol"):
                return command
        if defer_frozen:
            raise DispatchFrozen
        return None
    if op not in ("new", "launch_worker", "stop"):
        return out
    if (op in ("new", "launch_worker") or payload.get("manual_stop")) and is_pool_dispatch_frozen(pid, t=now):
        if defer_frozen:
            raise DispatchFrozen
        return None
    oid = str(cmd.get("op_id") or "").strip()
    if op == "new":
        admitted = record_grab_op_delivered(pid, oid, now, payload=payload, defer=defer_frozen,
                                            claim=delivery is not None, **(delivery or {}))
        return out if admitted else None
    with DB.colab_read_conn() as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone() if conn is not None else None
    if row is None:
        return None
    ps, grab = _pool_grab(row)
    sname = str(payload.get("session_name") or "").strip()
    card = grab["warm_cards"].get(sname)
    if payload.get("pool_id", pid) != pid or (card and not _command_matches_card(card, payload)):
        _defer_cancelled_launch(card, oid, defer_frozen)
        return None
    if op == "stop":
        command = _materialize_stop(pid, grab, card, sname, oid, out, now, defer_frozen, row[8])
        if command and delivery is not None and payload.get("manual_stop") is not True:
            if not record_stop_op_delivered(pid, oid, t=now, payload=payload, **delivery):
                return None
        return command
    if grab.get("lease_frozen"):
        return None
    # op == "launch_worker"：仅在对应热卡仍处于 launching 且 op_id 精确匹配时才在内存签发临时 agent_token 并绑定 expected_launch_op_id（铁律 2 / P0-Q04）
    hid = str(payload.get("host_id") or "").strip()
    iid = str(payload.get("instance_id") or "").strip()
    if not is_pool_owned_session(sname, grab, pool_id=pid) or not _materialize_launch(card, pid, oid, payload, now):
        _defer_cancelled_launch(card, oid, defer_frozen)
        return None
    if payload.get("probe_only"):
        return out
    payload["control_gen"] = cmd.get("control_gen")
    if not _launch_admitted(pid, oid, sname, payload, now, defer_frozen):
        return None
    if card.get("sync_mode") == "auto" and not _can_start_prepared(pid, card):
        return None
    from .. import ephemeral as EP
    proj = str(payload.get("project") or "")
    sub = str(payload.get("submitted_by") or colab_pool_owner(pid) or "")
    accel = str(payload.get("accel") or "CPU")
    pl_data_root = str(payload.get("data_root") or (f"/tmp/labmon/{hid}/{iid}" if iid else f"/tmp/labmon/{hid}"))
    pl_worker_home = str(payload.get("worker_home") or f"{pl_data_root}/labmon")
    pl_local_dir = str(payload.get("local_dir") or f"{pl_data_root}/local")
    try:
        reg_resp, _ = EP.register_agent(
            {
                "project": proj,
                "host_id": hid,
                "instance_id": iid,
                "label": f"{sname} ({accel})",
                "accel": accel,
                "colab_pool": pid,
                "started_at": card_born_at(card),
                "materialized_job": str(payload.get("job_name") or ""),
                "expected_launch_op_id": oid,
                "data_root": pl_data_root,
                "worker_home": pl_worker_home,
                "local_dir": pl_local_dir,
            },
            who=sub,
            who_role="admin",
            t=now,
        )
    except Exception as exc:  # noqa: BLE001 — 注册失败立刻回滚并计入熔断
        _rollback_launch_reservation(pid, sname, hid, iid, now, reason=str(exc), launch_op_id=oid)
        return None

    if not _launch_admitted(pid, oid, sname, payload, now, defer_frozen, claim=True):
        _retire_stale_registration(pid, sname, oid, hid, iid, now)
        return None
    data_root = str(reg_resp.get("data_root") or pl_data_root)
    jobs_name = str(payload.get("jobs_name") or "jobs.txt").strip().lstrip("/")
    payload["agent_token"] = str(reg_resp.get("agent_token") or "")
    payload["board_url"] = _resolve_board_url_for_ephemeral()
    payload["data_root"] = data_root
    payload["worker_home"] = str(reg_resp.get("worker_home") or pl_worker_home)
    payload["local_dir"] = str(reg_resp.get("local_dir") or pl_local_dir)
    lease_dir = str(payload.get("lease_dir") or "").strip()
    work_root = f"{lease_dir}/work" if lease_dir else f"{data_root}/work"
    payload["root"] = work_root
    payload["work_dir"] = work_root
    payload["jobs_file"] = f"{work_root}/{jobs_name}"
    return out


def _sample_fresh_for_destructive(
    grab: Mapping[str, Any],
    *,
    pid: str | None = None,
    sessions_ok: bool,
    sessions: Sequence[Mapping[str, Any]],
    sessions_ambiguous: bool,
    sample_key: str | None,
    sample_seq: int | None,
    provider_id: str | None,
    boot_id: str | None = None,
    observed_at: float | None,
    has_sample_identity: bool,
    snapshot_seq: int | None = None, provider_epoch: int | None = None, prov_wm=None,
) -> tuple[bool, str]:
    """铁律 1 唯一破坏性采样守门函数（零旁路，合并落盘与进程内水位线）：
    任何会累计 missing_count、删除 releasing 热卡或解除 needs_reconcile 复位 waiting 的观测，
    必须同时满足：可信无歧义 + 携带稳定 sample_id 与 observed_at + 未曾消费 + 不早于全池单调水位线 last_observed_at / last_sample_seq（P0-Q01/P0-Q02/P0-Q03/P0-V03/P2-V01）。"""
    fresh, reason = _sample_order(grab, pid, sample_key, sample_seq, provider_id, boot_id, observed_at,
                                  has_sample_identity, snapshot_seq=snapshot_seq, provider_epoch=provider_epoch, prov_wm=prov_wm)
    if not fresh:
        return False, reason
    trustworthy, why = _sessions_snapshot_trustworthy(sessions_ok, sessions, ambiguous=sessions_ambiguous, grab=grab)
    if not trustworthy:
        return False, why or "sessions_untrustworthy"
    return True, "ok"


def _sample_order(grab, pid, sample_key, sample_seq, provider_id, boot_id, observed_at, has_sample_identity,
                  *, snapshot_seq=None, provider_epoch=None, prov_wm=None):
    """心跳、节拍与列表回执共用时序判定。快照须仍是文件头，回执只带采样坐标。"""
    if not has_sample_identity or not str(sample_key or "").strip() or observed_at is None:
        return False, "missing_sample_identity"
    skey = str(sample_key).strip()
    if prov_wm is None:
        prov_wm = _persisted_provider_watermark(pid)
    disk_epoch = int(prov_wm.get("provider_epoch") or 0)
    epoch = disk_epoch if provider_epoch is None else provider_epoch
    if epoch < disk_epoch or (disk_epoch and epoch == disk_epoch and prov_wm.get("last_sample_provider") not in (None, provider_id)):
        return False, "stale_provider"
    if epoch == disk_epoch and boot_id and boot_id in (prov_wm.get("retired_boots") or ()):
        return False, "retired_boot"
    same_file = bool(prov_wm.get("sample_key") == skey and epoch == disk_epoch)
    if snapshot_seq is not None and pid and (not same_file or prov_wm["last_consumed_snapshot_seq"] != snapshot_seq):
        return False, "stale_snapshot"
    for src in (grab, _mem_watermark(pid), {} if same_file else prov_wm):
        previous = int(src.get("provider_epoch") or 0)
        if epoch < previous:
            return False, "stale_provider"
        if epoch > previous:
            continue
        if snapshot_seq is not None and snapshot_seq <= int(src.get("last_consumed_snapshot_seq") or 0):
            return False, "stale_snapshot"
        if skey in (src.get("consumed_samples") or ()) or skey in (src.get("seen_samples") or ()):
            return False, "duplicate_sample"
        if not _same_sample_stream(src, provider_id, boot_id):
            continue
        if float(observed_at) < float(src.get("last_observed_at") or 0):
            return False, "stale_observed_at"
        if (sample_seq and provider_id and src.get("last_sample_provider") == provider_id
                and sample_seq <= int(src.get("last_sample_seq") or 0)):
            return False, "stale_sample_seq"
    return True, "ok"


def _advance_sample_watermark_in_tx(
    grab: dict[str, Any],
    *,
    pid: str | None = None,
    provider_epoch: int,
    snapshot_seq: int | None,
    sample_key: str | None,
    sample_seq: int | None,
    provider_id: str | None,
    boot_id: str | None = None,
    observed_at: float | None,
    has_sample_identity: bool,
) -> None:
    """推进全池单调采样水位线（落盘 + 进程内缓存同步更新；换新 boot_id 时重置同源时钟与序号流）。"""
    sample = dict(provider_epoch=provider_epoch, snapshot_seq=snapshot_seq, observed_at=observed_at,
                  sample_seq=sample_seq, provider_id=provider_id, boot_id=boot_id)
    if not has_sample_identity or not _advance_watermark(grab, **sample):
        return
    skey = str(sample_key or "").strip()
    if skey:
        consumed = grab.setdefault("consumed_samples", [])
        if skey not in consumed:
            consumed.append(skey)
            if len(consumed) > 64:
                del consumed[:-64]
    _update_mem_watermark(pid, **sample)


def launch_holds(grab, status):
    """只认完整清单里的原实例。缺报或身份不明时不能推断已停费。"""
    cards = grab["warm_cards"]
    held = {name: card for name, card in cards.items()
            if card.get("state") == "reconcile_hold" and allows_evidence(card, "launch_synced")}
    live = reconciled_sessions(status, cards) if held else None
    result = {}
    for name, card in held.items():
        remote = (live or {}).get(name)
        confirmed = (remote and str(remote.get("status") or "ACTIVE").upper() in LIVE_SESSION_STATUSES
                     and remote.get("host_id") in (None, card.get("host_id"))
                     and (valid_endpoint(card.get("endpoint")) or
                          (card.get("instance_id") and card["instance_id"] == remote.get("instance_id"))))
        result[name] = dict(launch_hold_billing=True if confirmed else None,
                            launch_probe_hold_at=card.get("launch_probe_hold_at") or card.get("launch_deadline"))
    return result


def _launch_alerts(grab, status, now, notices):
    previous = grab["supply"].get("launch_alerts", [])
    active = []
    for name, hold in launch_holds(grab, status).items():
        card = grab["warm_cards"][name]
        key = [card.get("instance_id") or name, card.get("launch_op_id")]
        if key in previous:
            active.append(key)
            continue
        deadline = card.get("launch_deadline") or 0
        since = hold["launch_probe_hold_at"]
        if not hold["launch_hold_billing"] or not key[1] or not since:
            continue
        if now < max(deadline, since) + LAUNCH_PROBE_GRACE_S:
            continue
        code = card.get("launch_probe_code")
        reason = code if code and code != "alive" else card["hold_from"]
        notices.append(notice("launch_billing", accel=card.get("accel") or "GPU", session=name,
                              minutes=int((now - since) // 60), reason=reason))
        active.append(key)
    return active


def _offline_alert(previous, status, health, count, now, notices):
    # 两轮巡检之间可能已恢复又失联。旧提醒沿用首次巡检时刻，旧摘要写回且备份退出后可删回退。
    alerted_at = previous.get("alerted_at", now) if previous.get("alerted") else None
    if health.reconciled or (alerted_at is not None and (status.get("last_reconciled_at") or 0) > alerted_at):
        alerted_at = None
    if health.offline_frozen and count > 0 and alerted_at is None:
        notices.append(notice("offline", count=count))
        alerted_at = now
    return {"alerted": True, "alerted_at": alerted_at} if alerted_at is not None else {"alerted": False}


def _advance_supply_alert(pid, grab, status, now):
    health = provider_health(status, now=now)
    summary = guard_view(pid, grab, health, now=now, is_owner=True)
    previous = grab["supply"]
    notices = []
    offline = _offline_alert(previous, status, health, summary["managed_unconfirmed"], now, notices)
    for _, card in slot_items(grab):
        rescue = rescue_notice(card, now=now)
        if rescue:
            notices.append(rescue)
    cli = status.get("colab_cli")
    supply = {"status": summary["provider_status"], **offline, "version": status.get("guard_version") or 0}
    if isinstance(cli, Mapping) and (cli.get("version") or cli.get("latest")):
        supply["cli"] = f"{cli.get('version') or ''}|{cli.get('latest') or ''}|{int(bool(cli.get('outdated')))}|{int(bool(cli.get('update_available')))}"
    alerts = _launch_alerts(grab, status, now, notices)
    if alerts:
        supply["launch_alerts"] = alerts
    grab["supply"] = supply
    return bool(notices or previous != grab["supply"]), notices


def colab_provider_health_tick(*, t: float | None = None) -> dict[str, Any]:
    """只在健康状态跃迁时进入写事务，提交后定向通知。"""
    from .. import agent
    now = util.now() if t is None else t
    sent = 0
    if not LS.primary():
        return {"notices": 0}
    with DB.colab_read_conn() as conn:
        rows = conn.execute("SELECT pool_id,provider_state FROM colab_pools").fetchall() if conn else []
    for pid, raw in rows:
        grab = _norm_colab_grab(_json_loads_dict(raw).get("grab"))
        if not _advance_supply_alert(pid, grab, agent.provider_status(pid, t=now), now)[0]:
            continue
        with DB.colab_write_tx("更新 Colab 供给端健康摘要") as conn:
            row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if not row:
                continue
            ps, grab = _pool_grab(row)
            changed, notices = _advance_supply_alert(pid, grab, agent.provider_status(pid, t=now), now)
            if changed:
                _save_grab_in_tx(conn, pid, ps, grab, now)
        for msg in notices:
            LS.need("通知 Colab 池主")
            _notify_colab_grab(str(row[1]), msg)
            sent += 1
    return {"notices": sent}
