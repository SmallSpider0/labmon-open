"""常驻求解器。管道两端都只保留最新输入，主循环只交换引用。"""
import gc
import pickle
import zlib
import multiprocessing as mp
import os
import threading
from collections import Counter
from time import monotonic
from types import SimpleNamespace
from typing import Any

from .. import common as _C, plan_view as _PV
from .base import _ForecastTimeout
from .protocol import Budget, FrozenIR
from .solvers import solve_selected
from .solvers.hybrid import _Tail


FORECAST_PROCESS = os.getenv("LABMON_FORECAST_PROCESS", "1").strip().lower() not in ("0", "false", "off")
_WINDOWS = (0, 3600, 43200, 86400, 604800, _C.FORECAST_S)
_ROW_LIMIT = 4096
_COUNT_ONLY_S = .35


def _pick(row, names):
    return {k: row[k] for k in names.split() if k in row}


def _context(fc):
    return SimpleNamespace(**_pick(vars(fc), "key next_anchors policy as_of peer_versions"))


def _payload(fc):
    """比较键和发布锚点留在父端，清单和房间只传一次。"""
    def trim(row):
        return {k: v for k, v in row.items() if k not in ("hist", "shared_room", "claim_ends", "syncing", "expanded")}

    data = _pick(vars(fc), "host as_of queues sim_base views prev_place policy speers reqs overrides live_ram")
    share = trim(fc.fair_share)
    if share["extra"]:
        extra = share["extra"] = trim(share["extra"])
        if "pools" in extra:
            extra["pools"] = {k: trim(v) for k, v in extra["pools"].items()}
    data.update(hosts={h: trim(v) for h, v in fc.hosts.items()}, dependencies=trim(fc.dependencies),
                events=_pick(fc.events, "component guest_gpus shut throttled missing_joint"),
                fair_share=share, key={}, next_anchors={}, reuse="")
    return zlib.compress(pickle.dumps(SimpleNamespace(**data)), 1)


def _anchors(result):
    """跨界行只承诺开跑位置，结束仍会受后续拼卡影响。"""
    rows = {}
    for lane in result["plan"]["lanes"]:
        for j in lane["jobs"]:
            rows["job", _PV.row_key(lane, j)] = (j.get("host"), j["gpus"], j["t0"], j["t1"], j.get("partial_end"))
    for h, peer in result["plan_peers"].items():
        partial = set(peer.get("partial_ends", ()))
        for i, r in enumerate(peer.get("rows", ())):
            rows["peer", h, r[0], r[1]] = (h, r[4], r[2], r[3], i in partial)
    return rows


def _extends(old, new):
    for key, row in old.items():
        current = new.get(key)
        if not current or row[:3] != current[:3] or (not row[4] and row[3] != current[3]):
            return False
    return True


class _LocalTail(_Tail):
    """单机已有流体推进，只借用联合摘要的计数、分桶和体积限制。"""
    def __init__(self, fc, near):
        self.r = SimpleNamespace(now=fc.as_of, horizon=_C.FORECAST_S)
        self.end = fc.as_of + self.r.horizon
        self.visible = fc.as_of + (near or 300)
        self.projects, self.bins = {}, Counter()

    def capture(self, marks, queues, running, out):
        if not out or marks["input_jobs"] <= 384:
            return
        starts = sorted(j["t0"] for j in out)
        edge = max(self.visible, starts[0])
        if len(starts) > _ROW_LIMIT and marks["input_jobs"] >= 10000 and starts[_ROW_LIMIT] <= edge:
            edge = max((t for t in starts[:_ROW_LIMIT] if t < starts[_ROW_LIMIT]), default=starts[0] - 1)
            marks["capped"] = True
        if starts[-1] <= edge:
            return
        self.visible = edge
        for q in queues:
            self._pending(q["project"], len(q["jobs"]))
        for j in running:
            if j["project"] in self.projects:
                self._finish(j["project"], j["t1"], 0)
        for j in out:
            self._near(j)
        marks.update(partial=True, horizon_covered_s=edge - self.r.now)

    def attach(self, data):
        meta = data["plan_meta"]
        if not self.projects or meta["stale_reason"] != "partial":
            return
        summary = self._summary()
        if summary:
            data["plan"]["aggregate"] = summary
            meta["aggregate_complete"] = all(v["eta"] is not None for v in self.projects.values())
            meta["precision"].update(far="bulk", far_complete=meta["aggregate_complete"])
            meta["plan_version"] = _PV.digest([meta["plan_version"], summary])


def _step(fc, cancelled, stage, near):
    marks: dict = dict(passes=0, start=monotonic(), row_limit=_ROW_LIMIT)
    # 中等积压多覆盖几个释放事件。万行起沿用混合求解器的短首档。
    if not stage and sum(len(q["jobs"]) for q in fc.queues[1].values()) < 10000:
        marks["prev_horizon"] = 1800
    budget = Budget(marks["start"], soft_s=-1 if stage else _C.FORECAST_SOFT_BUDGET_S, near_s=near,
                    marks=marks, cancelled=cancelled)
    local = _LocalTail(fc, near)
    if not fc.queues[1]:
        marks["local_tail"] = local.capture
    elif not stage and 0 < budget.hard_s <= _COUNT_ONLY_S:
        # 硬截止过短。保留完整事件和项目余量，未知结束留空。
        def count_tail(runner):
            marks.pop("near_limit", None)
            marks["capped"] = True
            tail = _Tail(runner, fc.queues[0])
            local.projects, local.bins = tail.projects, tail.bins
        marks["count_tail"] = count_tail
    try:
        solved = solve_selected(FrozenIR(fc), budget)
    finally:
        marks.pop("count_tail", None)
        marks.pop("local_tail", None)
    local.attach(solved.publication)
    marks.update(solver=solved.diagnostics.actual_solver, fallback=solved.diagnostics.fallback,
                 refinement=stage, solve_s=monotonic() - marks["start"])
    return solved.publication, marks


def _frames(fc, cancelled):
    anchors, edge = {}, float("-inf")
    for stage, near in enumerate(_WINDOWS):
        if cancelled():
            return
        if stage and near <= edge:
            continue
        data, marks = _step(fc, cancelled, stage, near)
        meta = data["plan_meta"]
        current = _anchors(data)
        covered = meta["exact_until"] - fc.as_of
        if covered <= edge or not _extends(anchors, current):
            del data, meta, current, marks
            continue
        anchors, edge = current, covered
        if stage:
            meta["planner_epoch"] += stage
            meta["plan_version"] = _PV.digest([meta["plan_version"], meta["planner_epoch"]])
        marks["final"] = not marks["partial"] or bool(marks.get("capped")) or (marks["input_jobs"] >= 10000 and stage > 0)
        yield stage, data, marks
        del data, meta, current
        if marks["final"]:
            return


def _child(pipe):
    """入口必须可按包名导入。父端消失时，即使正在长事件内也立即退出。"""
    latest: Any = None
    ready = threading.Event()

    def receive():
        nonlocal latest
        try:
            while True:
                latest = list(pipe.recv())
                ready.set()
        finally:
            os._exit(0)

    threading.Thread(target=receive, daemon=True).start()
    while ready.wait():
        ready.clear()
        request = latest
        if len(request) == 1:
            continue
        fc = request.pop()
        serial = request[0]
        try:
            if isinstance(fc, bytes):
                fc = pickle.loads(zlib.decompress(fc))
            if fc is not None:
                for frame in _frames(fc, lambda: latest is not request):
                    if latest is not request:
                        break
                    pipe.send((serial, *frame))
                    del frame
        except _ForecastTimeout:
            pass
        fc = frame = None
        gc.collect()
        if latest is request:
            pipe.send((serial, None, None, None))


class ForecastProcess:
    """监督线程独占进程生命周期，收发线程可以阻塞在大帧上，不能拖住监督或调度。"""
    def __init__(self, procs=None):
        self.procs = procs
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.serial = self.failures = 0
        self.stage = -1
        self.request: Any = None
        self.output: Any = None
        self.child: Any = None
        self.retry_at = self.deadline = 0.
        self.thread = threading.Thread(target=self._supervise, daemon=True)
        self.thread.start()

    def submit(self, fc):
        with self.lock:
            self.serial += 1
            self.request = (self.serial, fc)
            self.output = None
            self.stage = -1
            return self.serial

    def poll(self):
        with self.lock:
            frame, self.output = self.output, None
            return frame

    def _accept(self, frame):
        serial, stage, _, _ = frame
        with self.lock:
            if serial != self.serial:
                return
            if stage is None:
                self.request = None
                self.deadline = 0.
            elif stage > self.stage:
                self.stage, self.output = stage, frame
                self.deadline = monotonic() + _C.FORECAST_BUDGET_S + 5

    def _exchange(self, pipe):
        sent = 0
        try:
            while not self.stop.is_set():
                with self.lock:
                    request = self.request
                    if request and sent != request[0] and not self.deadline:
                        self.deadline = monotonic() + _C.FORECAST_BUDGET_S + 5
                if request and sent != request[0]:
                    sent = request[0]
                    if request[1] and not isinstance(request[1], bytes):
                        request = (sent, _payload(request[1]))
                        with self.lock:
                            if self.serial != sent:
                                continue
                            self.request = request
                    pipe.send(request)
                del request
                if pipe.poll(.02):
                    self._accept(pipe.recv())
        except (EOFError, OSError):
            pass

    def _session(self):
        ctx = mp.get_context("spawn")
        parent, remote = ctx.Pipe()
        child = ctx.Process(target=_child, args=(remote,), daemon=True)
        with parent, remote:
            child.start()
            remote.close()
            # POSIX 的全局 waitpid(-1) 可能先收走它，沿用任务句柄表回填退出码。
            if self.procs is not None and os.name == "posix":
                self.procs[child.pid] = getattr(child, "_popen")
            self.child = child
            io = threading.Thread(target=self._exchange, args=(parent,), daemon=True)
            try:
                io.start()
                while io.is_alive() and not self.stop.wait(.05):
                    deadline = self.deadline
                    if deadline and monotonic() >= deadline:
                        break
            finally:
                if not io.is_alive():
                    parent.close()
                    child.join(.2)
                if child.is_alive():
                    child.kill()
                child.join()
                if self.procs is not None:
                    self.procs.pop(child.pid, None)
                self.child = None
                self.deadline = 0.
                if io.ident is not None:
                    io.join()
                child.close()

    def _supervise(self):
        while not self.stop.is_set():
            start = monotonic()
            try:
                self._session()
            except Exception:
                pass
            if self.stop.is_set():
                break
            self.failures = 1 if monotonic() - start >= 60 else min(7, self.failures + 1)
            delay = min(60, 2 ** (self.failures - 1))
            self.retry_at = monotonic() + delay
            self.stop.wait(delay)

    def close(self):
        self.stop.set()
        self.thread.join()
        self.request = self.output = None
