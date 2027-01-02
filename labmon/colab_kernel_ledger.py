"""本机 Colab 控制内核。端点锁覆盖一次完整执行，进程退出自动释放。"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import random
import re
import threading
import weakref
from dataclasses import asdict, dataclass, field, replace

from . import util
from .colab_pool.ownership import valid_endpoint, web_session_key
from .state import load_json_strict, state_root, write_atomic
from .worker.osutil import file_lock

_CREATE = (15, 30, 60, 120, 300)
_UNKNOWN = (60, 120, 240, 300)
_DELETE = (5, 15, 30, 60, 120, 300)
_OWNED = {"starting", "ready", "leased", "delete_pending"}
_LOCKS: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
_MUTEX = threading.Lock()
IDLE_S = 600


class Blocked(RuntimeError):
    """仅传固定分类与下次允许时间，禁止附带上游异常。"""

    def __init__(self, reason, retry_at: float = 0):
        self.counts = None
        self.reason = reason
        self.probe_cause = reason
        self.next_retry_at = math.ceil(retry_at)
        super().__init__(f"控制内核 {reason} next_retry_at={self.next_retry_at}")


def directory():
    return state_root() / "colab_host" / "kernels"


def digest(endpoint):
    if not valid_endpoint(endpoint):
        raise Blocked("endpoint")
    return web_session_key(endpoint).removeprefix("web-")


def valid_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value))


@contextlib.contextmanager
def _lock(key, wait):
    root = directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        root.chmod(0o700)
    path = root / (key + ".lock")
    with _MUTEX:
        mutex = _LOCKS.setdefault(path, threading.Lock())
    if not mutex.acquire(blocking=wait):
        raise BlockingIOError()
    try:
        with file_lock(path, nonblocking=not wait):
            yield
    finally:
        mutex.release()


@contextlib.contextmanager
def creation_slot():
    """隔离子进程不能共享内存信号量。槽锁只覆盖登记和 POST。"""
    with contextlib.ExitStack() as stack:
        for slot in ("create0", "create1"):
            try:
                stack.enter_context(_lock(slot, False))
            except BlockingIOError:
                continue
            yield
            return
        raise Blocked("busy", util.now() + 5)


def _timestamp(value):
    return type(value) in (int, float) and 0 <= value < 1e12


@dataclass(frozen=True)
class Record:
    generation: int = 0
    state: str = "empty"
    kernel_id: str = ""
    operation: str = ""
    updated: float = 0
    attempts: list[float] = field(default_factory=list)
    create_failures: int = 0
    create_after: float = 0
    delete_failures: int = 0
    delete_after: float = 0

    def validate(self):
        if self.operation != "" and not re.fullmatch("[a-f0-9]{24}", self.operation):
            raise ValueError()
        counts = (self.generation, self.create_failures, self.delete_failures)
        if any(type(v) is not int or v < 0 for v in counts) or not self.generation:
            raise ValueError()
        if not isinstance(self.attempts, list) or not 1 <= len(self.attempts) <= 4:
            raise ValueError()
        if not all(map(_timestamp, [self.updated, self.create_after, self.delete_after, *self.attempts])):
            raise ValueError()
        self._validate_state()

    def _validate_state(self):
        if self.state in _OWNED:
            if not valid_id(self.kernel_id):
                raise ValueError()
        elif self.state not in ("empty", "create_intent", "create_unknown") or self.kernel_id != "":
            raise ValueError()
        if self.delete_after and self.state != "delete_pending":
            raise ValueError()

    def due(self, now):
        if self.state == "ready":
            return now >= self.updated + IDLE_S
        return self.state in ("starting", "leased", "delete_pending") and now >= self.delete_after

    @property
    def next_retry_at(self):
        return self.delete_after if self.state == "delete_pending" else self.create_after

    def event(self):
        return dict(state=self.state, generation=self.generation, next_retry_at=self.next_retry_at)


def _checksum(key, data):
    # 覆盖端点、代次和内核 ID，防止台账意外串档或字段损坏。
    encoded = json.dumps(data, sort_keys=True, allow_nan=False)
    return hashlib.sha256((key + encoded).encode()).hexdigest()


def _read(key, path):
    missing = object()
    try:
        data = load_json_strict(path, missing)
        if data is missing:
            return Record()
        if not isinstance(data, dict) or data.pop("checksum") != _checksum(key, data):
            raise ValueError()
        record = Record(**data)
        if data.keys() != asdict(record).keys():
            raise ValueError()
        record.validate()
        return record
    except (ValueError, TypeError, KeyError, OSError, RecursionError, OverflowError):
        raise Blocked("corrupt") from None


class Ledger:
    def __init__(self, key, operation):
        self.key = key
        self.operation = operation
        self.path = directory() / (key + ".json")
        self.record = _read(key, self.path)
        self.active = True

    def verify(self, generation):
        if not self.active or generation != self.record.generation or self.record != _read(self.key, self.path):
            raise Blocked("stale")
        return self.record

    def change(self, expected, state, **fields):
        if state in ("create_intent", "leased"):
            fields["operation"] = self.operation
        record = replace(self.verify(expected), state=state, updated=util.now(), **fields)
        record.validate()
        data = asdict(record)
        data["checksum"] = _checksum(self.key, data)
        write_atomic(self.path, json.dumps(data), mode=0o600)
        self.record = record
        return record

    def create_counts(self, now):
        return {f"create_count_{window}s": sum(t > now - window for t in self.record.attempts)
                for window in (60, 600)}

    def budget(self):
        r = self.record
        now = util.now()
        attempts = sorted(t for t in r.attempts if t > now - 600)
        limits = {"cooldown": r.create_after,
                  "create_limit_60s": attempts[-2] + 60 if len(attempts) >= 2 else 0,
                  "create_limit_600s": attempts[-4] + 600 if len(attempts) >= 4 else 0}
        cause, after = max(limits.items(), key=lambda item: item[1])
        if after > now:
            blocked = Blocked("cooldown", after)
            blocked.probe_cause = cause
            blocked.counts = self.create_counts(now)
            raise blocked
        return attempts + [now]

    def intent(self):
        r = self.record
        if r.state != "empty":
            raise Blocked(r.state, r.next_retry_at)
        return self.change(r.generation, "create_intent", generation=r.generation + 1, attempts=self.budget())

    def failed(self, generation, state):
        r = self.verify(generation)
        count = r.create_failures
        if state == "create_unknown":
            delay = _UNKNOWN[min(count, len(_UNKNOWN)-1)]
        else:
            delay = _CREATE[min(count, len(_CREATE)-1)] * random.uniform(1, 1.1)
        return self.change(generation, state, create_failures=count + 1, create_after=util.now() + delay)

    def pending(self, generation):
        r = self.verify(generation)
        delay = _DELETE[min(r.delete_failures, len(_DELETE)-1)]
        return self.change(generation, "delete_pending", delete_failures=r.delete_failures + 1,
                           delete_after=util.now() + delay)

    def clear(self, generation):
        return self.change(generation, "empty", kernel_id="", delete_after=0, delete_failures=0)


def creation_wait(endpoint):
    """复探后只读预算，不登记创建，也不恢复未决内核。读不到台账时不授权重试。"""
    try:
        key = digest(endpoint)
        with _lock(key, False):
            book = Ledger(key, "")
            if book.record.state not in ("empty", "ready"):
                return None
            book.budget()
            return 0
    except Blocked as exc:
        if exc.reason == "cooldown":
            return max(0, exc.next_retry_at - util.now())
    except OSError:
        pass
    return None


@contextlib.contextmanager
def locked(key, *, wait=True, operation=""):
    if not re.fullmatch("[a-f0-9]{24}", key):
        raise Blocked("endpoint")
    with _lock(key, wait):
        book = Ledger(key, operation)
        try:
            # 持锁者已退出。不能把未获 ID 的创建意图当成失败重放。
            r = book.record
            if r.state == "create_intent":
                book.failed(r.generation, "create_unknown")
            elif r.state in ("starting", "leased"):
                book.failed(r.generation, "delete_pending")
            yield book
        finally:
            book.active = False
