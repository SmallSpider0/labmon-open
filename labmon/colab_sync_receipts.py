"""供给端和看板共用的交付回执身份与批次上限。"""
from __future__ import annotations

from typing import NamedTuple
import time

from .colab_vm_isolation import DRIVE_KEYS


LIMIT = 16
COMPAT_LIMIT = 3
PROBE_DELAY = 300
CAPABILITIES = ("native", "legacy_generation", "legacy_list", "unsupported", "unknown")
CANCEL_STEPS = ("guard_lock", "guard_inspect", "guard_reserve", "guard_compat", "receipt")


class CancelError(NamedTuple):
    message: str
    immediate: bool = True
    probe_only: bool = False


CANCEL_ERRORS = {
    "generation_changed": CancelError("租约代次已变化", probe_only=True),
    "identity_mismatch": CancelError("实例身份待核对", probe_only=True),
    "drive_writer_busy": CancelError("仍在写入输入", False),
    "other_prepare": CancelError("另有输入准备", False),
    "prepare_active": CancelError("实例仍在使用", False),
    "guard_rejected": CancelError("实例未接受撤销"),
    "grant_changed": CancelError("同步授权已变化"),
    "guard_cancel_unsupported": CancelError("旧版看门狗不支持按代撤销，已保卡", probe_only=True),
    "guard_protocol_unknown": CancelError("看门狗撤销协议未知，已暂停写入", probe_only=True),
    "guard_legacy_blocked": CancelError("旧版看门狗拒绝撤销，等待安全核验", probe_only=True),
    "guard_compat_unsafe": CancelError("实例未通过兼容撤销核验，已保卡", probe_only=True),
    "guard_compat_failed": CancelError("兼容撤销未完成"),
    "guard_compat_limit": CancelError("兼容撤销已达三次上限，仅复核实例", probe_only=True),
    "guard_release_pending": CancelError("已保留手动释卡请求，暂停兼容撤销", probe_only=True),
    "cancel_proof_missing": CancelError("未查到本次撤销记录，已保卡", probe_only=True),
    "guard_not_live": CancelError("看门狗未运行，已保卡", probe_only=True),
    "session_lock_busy": CancelError("供给端正在操作该实例"),
    "guard_timeout": CancelError("实例控制请求超时"),
    "guard_transport_error": CancelError("实例控制通道暂时不可用"),
    "guard_auth_error": CancelError("供给端 Colab 授权失效，请重新授权", probe_only=True),
    "guard_reply_invalid": CancelError("实例控制回包不完整"),
    "guard_request_invalid": CancelError("撤销参数无效，请核对供给端", probe_only=True),
    "guard_state_unknown": CancelError("无法确认实例进程或队列状态"),
    "receipt_store_failed": CancelError("供给端未能保存撤销回执"),
    "remote_error": CancelError("暂时无法联系实例", False),
}


def probe_only(code, count):
    detail = CANCEL_ERRORS.get(code)
    return bool(detail and (detail.probe_only or count >= 5 and code in (
        "guard_timeout", "guard_transport_error", "guard_reply_invalid", "remote_error")))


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
        return self.rotate(pending, deadlines)

    def rotate(self, pending, deadlines):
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
