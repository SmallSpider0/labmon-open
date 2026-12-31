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
from .solvers.hybrid import _Tail, _attach_summary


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
        self.queues = fc.queues
        self.r = SimpleNamespace(now=fc.as_of, horizon=_C.FORECAST_S)
        self.end = fc.as_of + self.r.horizon
        self.visible = fc.as_of + (near or 300)
        self.projects, self.bins = {}, Counter()

    def capture(self, marks, queues, running, out):
        if not out or marks["input_jobs"] <= min(384, _ROW_LIMIT):
            return
        starts = sorted(j["t0"] for j in out)
        edge = max(self.visible, starts[0])
        if len(starts) > _ROW_LIMIT and starts[_ROW_LIMIT] <= edge:
            edge = max((t for t in starts[:_ROW_LIMIT] if t < starts[_ROW_LIMIT]), default=self.r.now - 1)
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
            tail = _Tail(runner, fc)
            local.projects, local.bins = tail.projects, tail.bins
        marks["count_tail"] = count_tail
    try:
        data = solve_selected(FrozenIR(fc), budget).unpack(marks)
    finally:
        marks.pop("count_tail", None)
        marks.pop("local_tail", None)
    if local.projects:
        _attach_summary(data, local._summary())
    return data, marks


def _state(marks, more=False):
    if not marks.get("partial"):
        return "complete"
    if marks.get("capped"):
        return "capped"
    return "refining" if more else "exhausted"


def _frames(fc, cancelled, progress=None):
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
        marks["solve_s"] = monotonic() - marks["start"]
        if cancelled():
            return
        if covered <= edge or not _extends(anchors, current):
            if progress:
                progress(stage, marks["solve_s"])
            del data, meta, current, marks
            continue
        anchors, edge = current, covered
        if stage:
            meta["planner_epoch"] += stage
            meta["plan_version"] = _PV.digest([meta["plan_version"], meta["planner_epoch"]])
        marks["state"] = _state(marks, stage + 1 < len(_WINDOWS))
        marks["final"] = marks["state"] != "refining"
        marks["refinement"] = stage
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
        except EOFError:
            os._exit(0)
        except Exception:
            os._exit(1)

    threading.Thread(target=receive, daemon=True).start()
    while ready.wait():
        ready.clear()
        request = latest
        if len(request) == 1:
            continue
        fc = request.pop()
        serial = request[0]
        state = "cancelled"
        try:
            if isinstance(fc, bytes):
                fc = pickle.loads(zlib.decompress(fc))
            if fc is not None:
                state = "exhausted"

                def progress(stage, elapsed):
                    pipe.send((serial, stage, None, elapsed))

                for frame in _frames(fc, lambda: latest is not request, progress):
                    if latest is not request:
                        break
                    state = frame[2]["state"] if frame[2]["final"] else "exhausted"
                    pipe.send((serial, *frame))
                    del frame
        except _ForecastTimeout:
            state = "timeout"
        except Exception:
            # 请求数据和异常正文不能随子进程回溯写入日志。
            os._exit(1)
        fc = frame = None
        gc.collect()
        # 被覆盖的请求也报告已经退出求解，供监督线程确认进展。
        pipe.send((serial, None, None, state if latest is request else "cancelled"))


class ForecastProcess:
    """监督线程独占进程生命周期，收发线程可以阻塞在大帧上，不能拖住监督或调度。"""
    def __init__(self, procs=None, log=None):
        self.log = log
        self.last = None
        self.grace = False
        self.procs = procs
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.serial = self.failures = 0
        self.stage = self.completed = self.retired = -1
        self.running_stage = None
        self.durations: dict = {}
        self.request: Any = None
        self.output: Any = None
        self.child: Any = None
        self.retry_at = self.deadline = 0.
        self.thread = threading.Thread(target=self._supervise, daemon=True)
        self.thread.start()

    def _renew(self):
        self.deadline = monotonic() + _C.FORECAST_BUDGET_S + 5
        self.grace = False

    def submit(self, fc):
        with self.lock:
            # 两次子端进展之间只为覆盖续一次预算，连续投递不能掩盖挂死。
            if self.deadline and not self.grace:
                self._renew()
                self.grace = True
            self.serial += 1
            self.faulted = False
            self.terminal = None
            self.request = (self.serial, fc)
            self.output = None
            self.stage = self.completed = -1
            self.running_stage = 0 if fc is not None else None
            self.edge, self.durations = -1, {}
            self.as_of = getattr(fc, "as_of", 0)
            return self.serial

    def poll(self):
        with self.lock:
            frame, self.output = self.output, None
            return frame

    def _accept(self, frame):
        serial, stage, data, stats = frame
        with self.lock:
            if serial != self.serial:
                if stage is None and self.retired < serial < self.serial and self.request:
                    self.retired = serial
                    self._renew()
                return
            if not self.request:
                return
            if stage is None:
                self.terminal = stats
                if self.output and stats:
                    self.output[3].update(final=True, state=stats)
                self.running_stage = self.request = None
                self.deadline = 0.
            elif self.request[1] is not None and self.completed < stage < len(_WINDOWS):
                # 只认严格递增的已完成档。进展不占发布槽，也不移动已接收档。
                self.completed = stage
                self.durations[stage] = round(stats if data is None else stats.get("solve_s", 0.), 3)
                self._renew()
                if data is not None:
                    self.stage, self.output = stage, frame
                    stats["stage_s"] = self.durations.copy()
                self.running_stage = self._next_stage(stage, data, stats)

    def _next_stage(self, stage, data, stats):
        if data is not None:
            if stats["final"]:
                return None
            self.edge = data["plan_meta"]["exact_until"] - self.as_of
        return next((i for i in range(stage + 1, len(_WINDOWS)) if _WINDOWS[i] > self.edge), None)

    def _exchange(self, pipe):
        sent = 0
        try:
            while not self.stop.is_set():
                with self.lock:
                    request = self.request
                    if request and sent != request[0] and not self.deadline:
                        self._renew()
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
        except Exception as exc:
            self.error = type(exc).__name__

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
                self._watch(io)
            finally:
                if not io.is_alive():
                    child.join(.2)
                if child.is_alive():
                    child.kill()
                elif self.reason != "deadline":
                    self.reason = "child_exit"
                child.join()
                self.pid, self.code = child.pid, child.exitcode
                if self.procs is not None:
                    self.procs.pop(child.pid, None)
                self.child = None
                if io.ident is not None:
                    io.join()
                child.close()
                with self.lock:
                    self.deadline = 0.
                    self.grace = False

    def _watch(self, io):
        self.reason = "pipe"
        while io.is_alive() and not self.stop.wait(.05):
            with self.lock:
                if self.deadline and monotonic() >= self.deadline:
                    self.reason = "deadline"
                    break

    def _restart(self, life, delay):
        if self.error and self.reason != "deadline":
            self.reason = "exchange_error" if self.pid != "-" else "spawn_error"
        key = (self.reason, self.code)
        now = monotonic()
        if not self.log or self.last and self.last[0] == key and now - self.last[1] < 60:
            return
        self.last = key, now
        try:
            self.log(f"forecast_restart reason={self.reason} pid={self.pid} exit={self.code} "
                     f"seq={self.serial} stage={self.stage} life_s={life:.1f} failures={self.failures} retry_s={delay}"
                     + (f" accepted_stage={self.stage} running_stage={self.running_stage} stage_s={self.durations}"
                        if self.serial else "")
                     + (" error=" + self.error if self.error else ""))
        except Exception:
            pass

    def _supervise(self):
        while not self.stop.is_set():
            start = monotonic()
            self.pid = self.code = "-"
            self.reason, self.error = "spawn_error", ""
            try:
                self._session()
            except Exception as exc:
                self.error = type(exc).__name__
            if self.stop.is_set():
                break
            life = monotonic() - start
            self.faulted = True
            self.failures = 1 if life >= 60 else min(7, self.failures + 1)
            delay = min(60, 2 ** (self.failures - 1))
            self.retry_at = monotonic() + delay
            self._restart(life, delay)
            self.stop.wait(delay)

    def close(self):
        self.stop.set()
        self.thread.join()
        self.request = self.output = None
