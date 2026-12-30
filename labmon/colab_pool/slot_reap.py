"""同一实例的槽位收敛。确认凭据随尝试提交，回包丢失时按原身份补发。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


@dataclass
class LeaseBatch:
    """一轮共用同一份池状态。绑定、通知和远端派发留到提交后。"""

    grab: dict[str, Any]
    owner: str
    idle_s: int
    changed: bool = False
    cancel_changed: bool = False
    flush: bool = False
    handoff_op: str | None = None
    binding: dict[str, Any] | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    notices: list[tuple[str, str]] = field(default_factory=list)


def lease_snapshot(pl):
    """实例快照和空卡重连共用同一投影。完成回报只交给当前池事务。"""
    return dict(pl, completed_slots=[]) if pl and pl.get("completed_slots") else pl


def lease_reports(rec):
    """先撤销完成槽，再核对存活槽。单槽保留顶层看门狗字段和旧版摘要。"""
    pl = rec.get("pool_lease") or {}
    yield from pl.get("completed_slots", [])
    active = pl.get("active_slots") or []
    if len(active) == 1:
        yield {**pl, **active[0]}
    else:
        yield from active or [pl]


def safe_failure(pl):
    return pl.get("warm_state") == "start_failed" and pl.get("start_safe") is True and not pl.get("autonomous_timeout")


def remember_completion(conn, aid, lid, gen, stage):
    """仅在确实解绑后调用。单有任务终态不能证明交付和目录清理已经完成。"""
    conn.execute(
        "UPDATE colab_attempts SET meta_json=json_set(meta_json,'$.slot_receipt',json_array(?,?)) "
        "WHERE attempt_id=? AND status IN ('done','failed','killed') "
        "AND json_extract(meta_json,'$.lease_id')=? AND json_extract(meta_json,'$.shared')=1",
        (gen, stage, aid, lid))


def completed_acks(conn, pid, hid, iid, pl):
    """一次读取本批已消费的尝试，逐项核对代次。缺失或错代的回报不能越过交付保护。"""
    done = pl.get("completed_slots")
    if not done or not iid or pl.get("instance_id") != iid or pl.get("pool_id", pid) != pid or pl.get("stale"):
        return []
    return _matching_receipts(conn, pid, hid, iid, done)


def cleaned_slot_replay(conn, pid, hid, iid, card, pl) -> bool:
    """拼卡标记会跨任务保留。空卡只按本次尝试的解绑凭据识别末槽重放。"""
    return (pl.get("stage") == "cleaned" and card.get("state") == "warm_idle" and not card.get("attempt_id")
            and card.get("slot_batch") is True and card.get("cleaned_attempt_id") == pl.get("attempt_id")
            and bool(_matching_receipts(conn, pid, hid, iid, [pl])))


def _matching_receipts(conn, pid, hid, iid, done):
    rows = conn.execute(
        "SELECT a.attempt_id,a.project,json_extract(a.meta_json,'$.lease_id'),"
        "json_extract(a.meta_json,'$.slot_receipt[0]'),json_extract(a.meta_json,'$.slot_receipt[1]') "
        "FROM colab_attempts a WHERE a.attempt_id IN (SELECT value FROM json_each(?)) "
        "AND a.pool_id=? AND a.host_id=? AND a.instance_id=? AND a.status IN ('done','failed','killed')",
        (json.dumps([s.get("attempt_id") for s in done]), pid, hid, iid))
    receipts = {aid: (project, lid, gen, stage) for aid, project, lid, gen, stage in rows}
    acks = {}
    for slot in done:
        aid = slot.get("attempt_id")
        if aid not in receipts or slot.get("instance_id") != iid or slot.get("pool_id", pid) != pid:
            continue
        project, lid, gen, stage = receipts[aid]
        if (not lid or slot.get("lease_id") != lid or slot.get("project", project) != project
                or type(slot.get("lease_gen")) is not int or slot["lease_gen"] != gen or slot.get("stage") != stage):
            continue
        if stage == "cleaned" or (stage == "start_failed" and safe_failure(slot)):
            acks[aid] = dict(instance_id=iid, lease_id=lid, attempt_id=aid, lease_gen=gen)
    return list(acks.values())
