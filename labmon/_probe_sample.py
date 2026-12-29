"""同机后台探针单飞。只缓存公共读数，项目结果仅交给已在等待的同项目同规格调用。"""
from __future__ import annotations

import copy
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import CancelledError
from pathlib import Path
from weakref import WeakValueDictionary

from . import util

PROBE_TIMEOUT = 120
_PUBLIC = ("gpu", "cgroup", "loadavg", "mounts")
_Result = tuple[dict | None, str | None]


class _Flight:
    def __init__(self, tag: tuple, project: str, spec: dict) -> None:
        self.tag, self.project, self.spec = tag, project, spec
        self.started = util.now()
        self.done = threading.Event()
        self.duplicate = False
        self.result: _Result | None = None
        self.public: dict | None = None

    def wait(self, deadline: float, stopped: Callable[[], bool] | None) -> bool:
        while not self.done.is_set():
            if stopped and stopped():
                raise CancelledError
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self.done.wait(min(remaining, 0.25) if stopped else remaining)
        return True


class _HostSample:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.flight: _Flight | None = None
        self.tag: tuple = ()
        self.at = 0.0
        self.data: dict = {}

    def probe(self, tag: tuple, project: str, spec: dict, run: Callable[[dict], _Result],
              stopped: Callable[[], bool] | None, busy: str) -> _Result:
        """锁只保护选主和发布。等待超时或首个请求未发出时，按本地繁忙处理。"""
        deadline = time.monotonic() + PROBE_TIMEOUT
        while True:
            with self.lock:
                leader = self.flight is None
                if self.flight is None:
                    if self.tag == tag and 0 <= util.now() - self.at < 20:
                        public = self.data
                        break
                    self.flight = _Flight(tag, project, spec)
                active = self.flight
                identical = not leader and active.tag == tag and active.project == project and active.spec == spec
                if identical:
                    active.duplicate = True
            if leader:
                return self._sample(active, run)
            if not active.wait(deadline, stopped):
                return None, busy
            if stopped and stopped():
                raise CancelledError
            if active.tag != tag or active.result is None:
                continue
            if active.result[1] == busy:
                return None, busy
            if identical:
                return copy.deepcopy(active.result)
            if active.public is not None:
                public = active.public
                break
        # 进程、检查和清单仍按项目现场读取。远端主机名变化时探针会自行重采。
        hostname = public["host"]
        p, err = run(dict(spec, reuse_host=hostname))
        if p and p.get("host") == hostname and "gpu" not in p:
            p.update(copy.deepcopy(public))
        return p, err

    def _sample(self, flight: _Flight, run: Callable[[dict], _Result]) -> _Result:
        try:
            p, err = run(flight.spec)
            if p and p.get("host") and not err and not p.get("errors") and all(k in p for k in _PUBLIC):
                flight.public = copy.deepcopy({k: p[k] for k in ("host", *_PUBLIC)})
            flight.result = p, err
        finally:
            with self.lock:
                self.tag = ()
                if flight.public is not None:
                    self.data = flight.public
                    # 在途等待方直接取本轮结果。后来的请求仍从开采时刻算缓存寿命。
                    self.tag, self.at = flight.tag, flight.started
                self.flight = None
                flight.done.set()
        # 仅同项目同时发出相同请求时需要隔离首个调用方对完整结果的修改。
        return copy.deepcopy(flight.result) if flight.duplicate else flight.result


# 最近 128 台保留公共样本。正在使用的槽即使被挤出缓存也仍可找到，不会重复选主。
_LOCK = threading.Lock()
_SLOTS: WeakValueDictionary[tuple[Path, str], _HostSample] = WeakValueDictionary()
_RECENT: OrderedDict[tuple[Path, str], _HostSample] = OrderedDict()


def host_sample(root: Path, hid: str) -> _HostSample:
    key = root, hid
    with _LOCK:
        slot = _SLOTS.get(key)
        if slot is None:
            _SLOTS[key] = slot = _HostSample()
        _RECENT[key] = slot
        _RECENT.move_to_end(key)
        if len(_RECENT) > 128:
            _RECENT.popitem(last=False)
        return slot
