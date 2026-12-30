"""供给端按实例补发回执。池级操作与无法确定归属的操作保留全池顺序。"""
from __future__ import annotations

from collections.abc import Mapping


def instance(record):
    if record.get("op") in ("new", "ping", "sessions", "usage", "adopt_check"):
        return ""
    payload = record.get("payload")
    data = payload if isinstance(payload, Mapping) else record
    args = data.get("args")
    iid = data.get("instance_id") or (args.get("run_id") if isinstance(args, Mapping) else None)
    return iid.strip() if isinstance(iid, str) else ""


def blocked(pending, record):
    """低代次已执行而尚未确认，只拦同实例、同一控制代次和池级操作。"""
    iid = instance(record)
    gen = record.get("control_gen")
    for oid, ack in pending:
        other = instance(ack)
        if (not iid or not other or iid == other or oid == record.get("op_id")
                or (gen is not None and gen == ack.get("control_gen"))):
            return True
    return False


def waiting_before(pending, oid, ack):
    earlier = []
    for item in pending:
        if item[0] == oid:
            break
        earlier.append(item)
    return blocked(earlier, ack)


def pool_barrier(pending):
    return any(not instance(ack) for _, ack in pending)


def flush(host, drive):
    """按落盘顺序扫描。未确认项及被挡住的后继都要约束余下批次。"""
    sent = 0
    waiting = []
    for oid, ack in host.state.pending_ack_items(drive=drive):
        if not blocked(waiting, ack):
            code, reply = host.transport.request("POST", "/api/colab/provider/ack", ack, timeout=30.0)
            if code in (200, 400, 403):
                host._accept_ack(oid, ack, code, reply)
                sent += int(code == 200)
                continue
        if not instance(ack):
            break
        waiting.append((oid, ack))
    return sent
