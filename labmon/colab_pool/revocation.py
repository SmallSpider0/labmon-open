"""成员退出、移除与账号注销共用的撤权事务。"""
from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any, Sequence

from .. import lease as LS, store as DB, util
from ..records import log_events
from . import sharing, sync, recovery
from .attempts import stopping_lease
from .leases import launch_write_tx, cancel_launch_in_tx, _mark_card_resetting_in_tx, may_have_started, settle_unstarted
from .model import (slot_items, ColabPoolError, USER_ID_RE, _actor_name, _canonical_user, _card_attempts, _card_submitter,
                    _find_legacy_file, _provider_sample_baseline, _save_grab_in_tx, colab_pool_id, colab_pool_owner)
from .provider import flush_pool_side_effects
from .pools import (_POOL_SELECT, _ensure_pool_row_in_tx, _pool_grab, _pool_unfinished_reason_in_conn,
                    _require_member_in_tx, _row_to_pool, ensure_migrated, is_owner, need_pool_member, need_pool_owner)

if TYPE_CHECKING:
    from ..config import Actor


def need_leave(pool_id, who):
    pid = need_pool_member(pool_id, who)
    if is_owner(pid, who):
        raise ColabPoolError(409, "池主不能退出自己的池")
    return pid


def leave_pool(pool_id, *, who):
    pid = need_leave(pool_id, who)
    name = _actor_name(who) or ""
    now = util.now()
    with launch_write_tx("退出 Colab 池", now) as (conn, channels):
        _require_member_in_tx(conn, pid, who)
        _, targets, revoked = _revoke_member_in_tx(conn, pid, name.lower(), now, channels, source="leave")
    _finish_revocation(revoked)
    flush_pool_side_effects(pid, t=now)
    _notify_stop_targets(targets, actor=name, now=now)
    log_events([{"kind": "pool", "host": pid, "who": name, "msg": "已退出 Colab 池"}])
    return {"ok": True}


def _revoke_member_in_tx(
    conn: sqlite3.Connection,
    pool_id: str,
    target_lower: str,
    now: float,
    channels: list, *, source="revoked",
) -> tuple[bool, list[tuple[str, str | None, str | None]], list[dict]]:
    """在写事务内原子撤权并处置该成员在池内的全部任务（P1-02）：
    - 普通 queued/verify 立即标为 killed，冷启预约只在核验后结转；
    - 输入准备中直接结束尝试并撤销预约，其余运行任务转为 stopping，返回待通知停机的实例清单。"""
    cur = conn.execute(
        "DELETE FROM colab_pool_members WHERE pool_id = ? AND LOWER(user) = ? AND role != 'owner'",
        (pool_id, target_lower),
    )
    removed = cur.rowcount > 0
    if removed:
        sharing.set_share_target_in_tx(conn, pool_id, target_lower, None, now, leaving=True)
    # 取消该成员待跑/待核验任务，并清除已处于 stopping 任务的 requeue 标记防退出后回排队
    prow_rm = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pool_id,)).fetchone()
    pstate_rm, grab_rm = _pool_grab(prow_rm) if prow_rm else ({}, {"warm_cards": {}})
    # 冷启没有正式尝试。先保留预约原行，核实未执行后再结转为 killed。
    reserved = DB.launching_jobs(grab_rm)
    skip = ",".join("?" for _ in reserved) or "0"
    c_q = conn.execute(
        "UPDATE colab_jobs SET status = 'killed', rc = 143, end_ts = ?, requeue_on_stop = 0, "
        "last_line = COALESCE(last_line, '成员已移出 Colab 池，待跑任务已自动取消'), updated_at = ? "
        "WHERE pool_id = ? AND LOWER(submitted_by) = ? AND status IN ('queued', 'verify')"
        f" AND job_id NOT IN ({skip})", (now, now, pool_id, target_lower, *reserved),
    )
    c_sp = conn.execute(
        "UPDATE colab_jobs SET requeue_on_stop = 0, updated_at = ? "
        "WHERE pool_id = ? AND LOWER(submitted_by) = ? AND status = 'stopping' AND requeue_on_stop != 0",
        (now, pool_id, target_lower),
    )
    stop_targets = _stop_running(conn, pool_id, target_lower, now)
    # 若被移除成员有处于 start_pending 的已预约热卡，未发启动时撤销准备，已发启动时重置
    revoked = []
    if prow_rm is not None:
        revoked_aids = {str(a) for _, _, a in stop_targets if a}
        grab_changed_rm = (pstate_rm.get("member_weights") or {}).pop(target_lower, None) is not None
        revoked = recovery.cancel_for_member(grab_rm, target_lower, now, _provider_sample_baseline(pool_id, grab_rm))
        grab_changed_rm |= bool(revoked)
        for card in reserved.values():
            if (card.get("pending_job") or {}).get("submitted_by", "").lower() == target_lower:
                cancel_launch_in_tx(conn, pool_id, grab_rm, card, now, channels, source=source)
                grab_changed_rm = True
        cards = (grab_rm.get("warm_cards") or {}).values()
        attempts = _card_attempts(conn, pool_id, cards)
        for name, card in list(slot_items(grab_rm)):
            vm = grab_rm["warm_cards"][name]
            if card.get("attempt_id") in revoked_aids and settle_unstarted(conn, vm, card, now):
                stop_targets = [t for t in stop_targets if t[2] not in revoked_aids or t[0] != vm["host_id"]]
                grab_changed_rm = True
                continue
            if card.get("shared_slot") and card.get("attempt_id") in revoked_aids:
                # 共享实例禁止整机 want_stop，巡检按此槽身份重派 reset。
                stop_targets = [t for t in stop_targets if t[2] != card["attempt_id"]]
                if may_have_started(card):
                    _mark_card_resetting_in_tx(conn, card, hid=card["host_id"], now=now)
                    grab_changed_rm = True
                continue
            if not isinstance(card, dict) or card.get("state") != "start_pending":
                continue
            c_aid = str(card.get("attempt_id") or "")
            c_sub = (_card_submitter(card, attempts) or "").lower()
            if (c_aid and c_aid in revoked_aids) or (c_sub and c_sub == target_lower):
                grab_changed_rm = True
                if card.get("drive_stage") == "preparing":
                    sync.cancel_preparation(conn, pool_id, card, now, stopped=True, vm=grab_rm["warm_cards"][name])
                    stop_targets = [target for target in stop_targets if target[2] != c_aid]
                    continue
                _mark_card_resetting_in_tx(conn, card, hid=str(card.get("host_id") or ""), now=now)
        if grab_changed_rm:
            _save_grab_in_tx(conn, pool_id, pstate_rm, grab_rm, now)
    if removed or revoked or c_q.rowcount > 0 or c_sp.rowcount > 0 or stop_targets:
        conn.execute(
            "UPDATE colab_pools SET members_ver = members_ver + 1, updated_at = ? WHERE pool_id = ?",
            (now, pool_id),
        )
        DB.colab_bump_gen(conn, pool_id=pool_id)
    return removed, stop_targets, revoked


def _stop_running(conn, pool_id, target_lower, now):
    # 正在跑的任务进入 stopping 中间态，保留租约释放追踪
    running_rows = conn.execute(
        "SELECT j.job_id, j.current_attempt_id, j.last_host, a.instance_id "
        "FROM colab_jobs j LEFT JOIN colab_attempts a ON j.current_attempt_id = a.attempt_id "
        "WHERE j.pool_id = ? AND LOWER(j.submitted_by) = ? AND j.status = 'running'",
        (pool_id, target_lower),
    ).fetchall()
    stop_targets: list[tuple[str, str | None, str | None]] = []
    for jid, aid, lhost, inst_id in running_rows:
        conn.execute(
            "UPDATE colab_jobs SET status = 'stopping', requeue_on_stop = 0, updated_at = ? "
            "WHERE job_id = ? AND status = 'running'",
            (now, int(jid)),
        )
        if aid:
            conn.execute(
                "UPDATE colab_attempts SET status = 'stopping' WHERE attempt_id = ? AND status = 'running'",
                (str(aid),),
            )
            stopping_lease(conn, aid, now)
        if lhost:
            stop_targets.append((str(lhost), str(inst_id) if inst_id else None, str(aid) if aid else None))
    return stop_targets


def _finish_revocation(revoked):
    from .. import ephemeral, fleetgrab
    if revoked:
        fleetgrab.notify_grab_wake()
        for progress in revoked:
            ephemeral.cancel_recovery(progress)


def _notify_stop_targets(targets: Sequence[tuple[str, str | None, str | None]], *, actor: str, now: float) -> None:
    if not targets:
        return
    from .. import ephemeral as EP
    for hid, inst_id, aid in targets:
        try:
            EP.request_stop_for_attempt(hid, instance_id=inst_id, attempt_id=aid, who=actor, t=now)
        except Exception:  # noqa: BLE001 — 撤权事务已收敛为 stopping，通知失败可由后续停机/重试收尾
            pass


def remove_member(pool_id: str, member: str, *, who: Actor | str | None, t: float | None = None) -> dict[str, Any]:
    """从 Colab 池移除成员（仅池主可操作，同事务处置其待跑与在跑任务，撤权即时生效）。"""
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    if not isinstance(member, str) or not member.strip():
        raise ColabPoolError(400, "缺少要移除的成员账号名")
    target = member.strip()
    owner = colab_pool_owner(pid)
    assert owner is not None
    if target.lower() == owner.lower():
        raise ColabPoolError(409, "不能将池主本人移出自己的 Colab 池")
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or _canonical_user(owner)

    with launch_write_tx("移除 Colab 池成员", now) as (conn, channels):
        _ensure_pool_row_in_tx(conn, owner, t=now)
        _removed, stop_targets, revoked = _revoke_member_in_tx(conn, pid, target.lower(), now, channels)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        res = _row_to_pool(conn, row, for_viewer=who)
    _finish_revocation(revoked)
    flush_pool_side_effects(pid, t=now)
    _notify_stop_targets(stop_targets, actor=actor, now=now)
    log_events([{"kind": "pool", "host": pid, "who": actor, "msg": f"{actor} 将 {target} 移出 Colab 池 {pid}"}])
    return res


def remove_user_memberships(user: str) -> None:
    """删除用户账号时同步撤权其在其他池的成员与待跑任务，并安全清理已空闲的自有池定义（保留历史账本与尝试，P1-01/P2-01）。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user.strip()):
        return
    uname = user.strip()
    pid = colab_pool_id(uname)
    now = util.now()
    stop_targets: list[tuple[str, str | None, str | None]] = []
    with launch_write_tx("清理已删用户的 Colab 池成员授权", now) as (conn, channels):
        # 锁内二次核对自有池无未完成任务或活跃租约
        blk = _pool_unfinished_reason_in_conn(conn, pid, now)
        if blk:
            raise ColabPoolError(409, blk)
        # 在其作为普通成员加入的所有其他池中执行完整撤权（取消待跑、在跑置 stopping）
        other_pools = conn.execute(
            "SELECT pool_id FROM colab_pool_members WHERE LOWER(user) = ? AND pool_id != ?",
            (uname.lower(), pid),
        ).fetchall()
        revoked = []
        for (opid,) in other_pools:
            _rem, st, pending = _revoke_member_in_tx(conn, str(opid), uname.lower(), now, channels)
            revoked.extend(pending)
            stop_targets.extend(st)
        conn.execute("DELETE FROM account_google WHERE user=?", (uname,))
        conn.execute("DELETE FROM colab_pool_invites WHERE user=? OR pool_id=?", (uname, pid))
        conn.execute("UPDATE colab_drive_shares SET retired=1 WHERE user=?", (uname,))
        conn.execute("DELETE FROM colab_public_shares WHERE pool_id=?", (pid,))
        conn.execute("DELETE FROM colab_public_roots WHERE pool_id=?", (pid,))
        # 池主注销后只留目录隔离标记，不能让同名池重新投递旧任务。
        conn.execute("""UPDATE colab_drive_shares SET retired=1, desired_email=NULL, granted_email=NULL,
                     accepted_invite=NULL, state='revoked', next_retry_at=NULL, permission_id=NULL,
                     error_code=NULL WHERE pool_id=?""", (pid,))
        # 清理自有空池定义与已结束租约；colab_attempts 与 colab_cu_ledger 独立保留不级联销毁
        conn.execute("DELETE FROM colab_leases WHERE pool_id = ? AND state IN ('released', 'expired')", (pid,))
        conn.execute("DELETE FROM colab_queues WHERE pool_id = ?", (pid,))
        conn.execute("DELETE FROM colab_pool_members WHERE LOWER(user) = ? OR pool_id = ?", (uname.lower(), pid))
        conn.execute("DELETE FROM colab_pools WHERE pool_id = ?", (pid,))
        DB.colab_bump_gen(conn, pool_id=pid)
    _finish_revocation(revoked)
    for (opid,) in other_pools:
        flush_pool_side_effects(str(opid), t=now)
    from .. import agent
    if agent.provider_token_info(pid):
        agent.revoke_provider_token(pid, by=uname)
    _notify_stop_targets(stop_targets, actor=uname, now=now)
    # 仅主节点执行旧文件清理
    if LS.primary():
        lf = _find_legacy_file(uname)
        if lf is not None:
            try:
                lf.unlink()
            except OSError:
                pass
