"""供给端和看板共用的交付回执身份与批次上限。"""
from __future__ import annotations

import time

from .colab_vm_isolation import DRIVE_KEYS


LIMIT = 16
CANCEL_ERRORS = {
    "generation_changed": "租约代次已变化",
    "identity_mismatch": "实例身份待核对",
    "drive_writer_busy": "仍在写入输入",
    "other_prepare": "另有输入准备",
    "prepare_active": "实例仍在使用",
    "guard_rejected": "实例未接受撤销",
    "grant_changed": "同步授权已变化",
    "remote_error": "暂时无法联系实例",
}
BINDING = ("binding_id", "binding_generation")


def key(item):
    """上传版本和准备结果分别确认，不能仅按尝试号覆盖。"""
    if not isinstance(item, dict) or not isinstance(item.get("attempt_id"), str) or not item["attempt_id"]:
        return None
    if item.get("state") not in ("ready", "invalid_input", "prepare_cancelled", "verified"):
        return None
    values = tuple(item.get(k) for k in DRIVE_KEYS + BINDING + ("state", "folder_id", "generation", "final_gen", "public_key"))
    if any(v is not None and type(v) not in (str, int) for v in values):
        return None
    return values


def matches(item, job):
    return (all(item.get(k) == job[k] for k in DRIVE_KEYS)
            and all(k not in item or item[k] == job.get(k) for k in BINDING))


def batch(items):
    unique = {}
    for index, item in enumerate(items[:LIMIT] if isinstance(items, list) else ()):
        identity = key(item)
        if identity is not None:
            unique.setdefault(identity, (index, item))
    return list(unique.values())


class Rotation:
    """按最久未发送排序。准备即将到期时最多预留四席，其余席位始终公平轮转。"""

    def __init__(self):
        self.last = {}
        self.version = 0

    def take(self, local, current):
        pending = {}
        deadlines = {}
        now = time.monotonic()
        for name, record in local.items():
            for receipt in (record.get("sync_receipt"), *(record.get("slot_receipts") or {}).values()):
                identity = key(receipt)
                if identity is None:
                    continue
                pending.setdefault(identity, receipt)
                job = current.get((name, receipt["attempt_id"])) or current.get(name)
                if (job and job.get("drive_stage") == "preparing" and matches(receipt, job)
                        and job.get("deadline", float("inf")) <= now + 60):
                    deadlines[identity] = job["deadline"]
        self.version += 1
        self.last = {k: self.last.get(k, self.version - 1) for k in pending}
        if len(pending) <= LIMIT:
            self.last = dict.fromkeys(pending, self.version)
            return list(pending.values())
        urgent = sorted(deadlines, key=deadlines.get)[:4]
        order = urgent + sorted((k for k in pending if k not in urgent), key=self.last.get)
        for k in order[:LIMIT]:
            self.last[k] = self.version
        return [pending[k] for k in order[:LIMIT]]


def acknowledged(sent, indices):
    """无确认、越界或非法索引均不授权清除。原请求内容由宿主机逐项比对。"""
    if not isinstance(indices, list):
        return []
    return [sent[i] for i in indices if type(i) is int and 0 <= i < min(len(sent), LIMIT)]
