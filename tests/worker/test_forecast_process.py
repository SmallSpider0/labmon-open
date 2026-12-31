"""真实 spawn、管道生命周期和冻结输入的分段发布。"""
import json
import multiprocessing as mp
import os
import pickle
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from labmon import worker, workerctl
from labmon.worker.forecast import process, runtime
from tests.fixtures import worker_env
from tests.sizes import LargeTest, MediumTest
from tests.worker.helpers import gpu_info, wait_until
from tests.worker.test_forecast_hybrid import BudgetClock, lane, workload
from tools import forecast_bench as bench


class RefinementTest(MediumTest):
    def test_joint_evidence_matches_count_and_local_tails(self):
        q = dict(lane("p", 480, joint="reg"), generation=3)
        src = workload([q], cards=1)
        clock = BudgetClock(fixed=0)
        with (patch.object(worker.common, "FORECAST_BUDGET_S", .3),
              patch.object(worker.forecast, "_time", clock),
              patch.multiple(process, monotonic=clock.monotonic)):
            counted, marks = process._step(src, lambda: False, 0, 0)
        self.assertTrue(marks["capped"])
        regular, _ = process._step(src, lambda: False, 1, 300)
        src.queues = (list(src.queues[1].values()), {}, {}, *src.queues[3:])
        local, _ = process._step(src, lambda: False, 1, 300)
        expected = {"reg": [3, worker.plan_view.digest(sorted(q["jobs"]))]}
        for data in (counted, regular, local):
            self.assertEqual(data["plan"]["aggregate"]["joint"], expected)
        src.queues[0][0] = dict(src.queues[0][0], generation=4)
        updated, _ = process._step(src, lambda: False, 1, 300)
        self.assertNotEqual(local["plan_meta"]["plan_version"], updated["plan_meta"]["plan_version"])

    def test_control_version_reaches_tail(self):
        src = workload([dict(lane("p", 480, joint="reg"), generation=3)], cards=1)
        q, = src.queues[1].values()
        src.queues = ([], {q["key"]: dict(q, ctl="control")}, *src.queues[2:])
        first, _ = process._step(src, lambda: False, 1, 300)
        self.assertEqual(first["plan"]["aggregate"]["joint"]["reg"][2], "control")

    def test_overflow_at_initial_event_excludes_all_tied_rows(self):
        for local in (False, True):
            src = workload([lane("p", 480)], cards=4)
            if local:
                src.queues = (list(src.queues[1].values()), {}, {}, *src.queues[3:])
            with patch.object(process, "_ROW_LIMIT", 1):
                data, marks = process._step(src, lambda: False, 1, 300)
            self.assertTrue(marks["capped"])
            self.assertFalse(data["starts"])
            self.assertEqual(data["plan_meta"]["exact_until"], src.as_of)
            self.assertEqual(data["plan_meta"]["horizon_covered_s"], 0)
            self.assertFalse(data["plan_meta"]["precision"]["near_complete"])
            self.assertEqual(data["plan"]["aggregate"]["projects"]["p"]["total"], 480)

    def test_medium_joint_progresses_to_completion(self):
        source = workload([lane("p", 640, minutes=6, joint="j")], [lane("q", 480, minutes=6)], limits=(8, 8))
        # 同步驱动子进程的求解循环，逐档收取，避免较快的下一档覆盖单槽。
        with patch.object(process.ForecastProcess, "_supervise", return_value=None):
            proc = process.ForecastProcess()
            proc.thread.join()
        self.addCleanup(proc.close)
        serial = proc.submit(source)
        frozen = pickle.loads(zlib.decompress(process._payload(source)))
        windows, anchors = [], {}
        for stage, data, marks in process._frames(frozen, lambda: False):
            proc._accept((serial, stage, data, marks))
            received, _, result, stats = proc.poll()
            self.assertEqual(received, serial)
            current = process._anchors(result)
            self.assertTrue(process._extends(anchors, current))
            anchors = current
            windows.append(result["plan_meta"]["exact_until"] - source.as_of)
        self.assertEqual([s for s in windows if s >= 3600], [3600, 43200, 86400, worker.common.FORECAST_S])
        self.assertTrue(stats["final"] and result["plan_meta"]["complete"])
        self.assertEqual(len(result["starts"]), 1120)

    def test_complete_anchored_prefix(self):
        source = workload([lane("p", 620)], [lane("q", 320)])
        frames = list(process._frames(source, lambda: False))
        self.assertGreaterEqual(len(frames), 3)
        first, last = frames[0][1], frames[-1][1]
        self.assertTrue(first["starts"])
        projects = first["plan"]["aggregate"]["projects"]
        self.assertEqual(set(projects), {"p", "q"})
        self.assertTrue(all(r["eta"] > source.as_of for r in projects.values()))
        for (i, a, _), (j, b, _) in zip(frames, frames[1:]):
            self.assertLess(i, j)
            for field in ("exact_until", "planner_epoch"):
                self.assertLess(a["plan_meta"][field], b["plan_meta"][field])
            self.assertNotEqual(a["plan_meta"]["plan_version"], b["plan_meta"]["plan_version"])
            self.assertTrue(a["starts"].items() <= b["starts"].items())
            self.assertTrue(process._extends(process._anchors(a), process._anchors(b)))
        self.assertNotIn("aggregate", last["plan"])
        self.assertTrue(last["plan_meta"]["complete"])
        self.assertEqual(len(last["starts"]), 940)

    def test_summary_requires_unchanged_running_mode_and_rows(self):
        from labmon.worker import plan_view as pv
        meta = pv.metadata("a", "a", {"a": 100}, 100, 0, "partial")
        job = dict(name="running", run=True, t0=10, t1=150, gpus=[0], share_gpu=True)
        plan = dict(t=100, lanes=[dict(project="p", jobs=[job])], aggregate=dict(overflow=1))
        st = dict(t=100, plan=plan, plan_meta=meta, running=[dict(job, project="p", share_gpu=True)])
        self.assertIn("aggregate", pv.project({"a": st})["a"]["plan"])
        st["running"][0]["share_gpu"] = False
        self.assertNotIn("aggregate", pv.project({"a": st})["a"]["plan"])
        st["running"].clear()
        projected = pv.project({"a": st})["a"]["plan"]
        self.assertEqual(projected["aggregate"], plan["aggregate"])
        self.assertFalse(projected["lanes"][0]["jobs"])

    def test_summary_survives_claimed_planned_row(self):
        from labmon.worker import plan_view as pv
        meta = pv.metadata("a", "a", {"a": 100, "b": 100}, 100, 0, "partial")
        meta.update(aggregate_complete=True, precision=dict(near="exact", far="bulk", far_complete=True))
        run_job = dict(name="r0", run=True, t0=10, t1=150, gpus=[0])
        plan_job = dict(name="q1", t0=160, t1=220, gpus=[0], host="b")
        lane = dict(project="p", root="/r", queue="q.txt", shared="pool_a", joint="j1", generation=1, jobs=[run_job, plan_job])
        agg = dict(schema=1, step_s=21600, projects={"p": dict(total=10, overflow=0, eta=9000)}, buckets=[["p", "pool_a", 0, 9]], overflow=0)
        st_a = dict(t=100, plan=dict(t=100, lanes=[lane], aggregate=agg), plan_meta=meta,
                    running=[dict(run_job, project="p", root="/r", queue="q.txt")])
        st_b = dict(t=100, running=[dict(name="q1", project="p", root="/r", queue="q.txt", t0=101, gpus=[0])])
        proj = pv.project({"a": st_a, "b": st_b})
        self.assertEqual([j["name"] for j in proj["a"]["plan"]["lanes"][0]["jobs"]], ["r0"])
        self.assertIn("aggregate", proj["a"]["plan"])
        self.assertTrue(proj["a"]["plan_meta"]["aggregate_complete"])
        st_b["shared_lists"] = [dict(pool="pool_a", project="p", root="/r", jobs="q.txt", joint="j1", generation=2)]
        self.assertNotIn("aggregate", pv.project({"a": st_a, "b": st_b})["a"]["plan"])

    def test_conflicting_window_can_recover_at_next_boundary(self):
        source = workload([lane("p", 620)])
        step = process._step
        def changed(*args):
            data, marks = step(*args)
            if args[2] == 1:
                data["plan"]["lanes"][0]["jobs"][0]["t0"] += 1
            return data, marks

        with patch.object(process, "_step", changed):
            frames = list(process._frames(source, lambda: False))
        self.assertEqual(frames[0][0], 0)
        self.assertNotIn(1, [stage for stage, _, _ in frames])
        self.assertTrue(frames[-1][1]["plan_meta"]["complete"])

    def test_tight_first_stage_counts_unresolved_tail(self):
        source = workload([lane("p", 620)], [lane("q", 320)])
        # 预算值触发只计数分支。首帧和求解器共用冻结时钟，让近景按事件窗口收尾。
        clock = BudgetClock(fixed=0)
        with (
            patch.object(worker.common, "FORECAST_BUDGET_S", .3),
            patch.object(worker.forecast, "_time", clock),
            patch.multiple(process, monotonic=clock.monotonic),
            patch.object(process._Tail, "solve", side_effect=AssertionError("首帧预算不足时不逐事件推远景")),
        ):
            first, marks = process._step(source, lambda: False, 0, 0)
        agg = first["plan"]["aggregate"]
        self.assertTrue(first["starts"])
        self.assertTrue(marks["capped"])
        self.assertEqual(marks["solver"], "hybrid_fluid")
        self.assertFalse(first["plan_meta"]["precision"]["far_complete"])
        self.assertEqual(agg["overflow"] + len(first["starts"]), 940)
        self.assertEqual({p: row["total"] for p, row in agg["projects"].items()}, {"p": 620, "q": 320})
        self.assertTrue(all(row["eta"] is None for row in agg["projects"].values()))

    def test_local_tail(self):
        src = workload([lane("p", 480)])
        src.queues = (list(src.queues[1].values()), {}, {}, *src.queues[3:])
        frames = list(process._frames(src, lambda: False))
        first, last = frames[0][1], frames[-1][1]
        projects = first["plan"]["aggregate"]["projects"]
        self.assertEqual(projects["p"]["total"], 480)
        self.assertEqual(projects["p"]["eta"], max(last["ends"].values()))
        self.assertTrue(first["starts"].items() <= last["starts"].items())
        self.assertEqual(len(last["starts"]), 480)
        self.assertTrue(last["plan_meta"]["complete"])

    def test_changed_queue_replaces_complete_plan_with_unresolved_tail(self):
        w = worker.forecast.ForecastMixin()
        rt = w._forecast_runtime = runtime.ForecastRuntime()
        w.host, w.peer_st, w.todo = "a", {}, []

        def publish(serial, queues):
            src = workload(queues)
            self.now = src.as_of
            src.key = {"todo": json.dumps(queues), "topology": tuple(q["project"] for q in queues)}
            src.peer_versions = ()
            frames = process._frames(src, lambda: False)
            rt.process = SimpleNamespace(request=None, submit=lambda _: serial, poll=lambda: (serial, *next(frames)))
            now = time.monotonic()
            rt._dispatch(w, src, dict(start=now, solve=now, key=src.key), {})
            self.assertTrue(rt.poll(w, self.now))

        publish(1, [lane("p", 12)])
        self.assertTrue(w.plan_meta["aggregate_complete"])
        self.assertEqual(len(w.starts), 12)
        blocked = lane("q", 1)
        blocked["deps"]["q0"] = [["other", "unknown"]]
        publish(2, [lane("p", 10000), blocked])
        first = w.starts
        self.assertTrue(first)
        self.assertTrue(rt.poll(w, self.now))
        self.assertIsNotNone(rt.pending)
        while rt.pending:
            self.assertTrue(rt.poll(w, self.now))
        self.assertLessEqual(len(w.starts), 4096)
        self.assertTrue(first.items() < w.starts.items())
        self.assertFalse(w.plan_meta["aggregate_complete"])
        projects = w.plan["aggregate"]["projects"]
        self.assertEqual(projects["p"]["total"], 10000)
        self.assertEqual(projects["q"]["overflow"], 1)
        self.assertIsNone(projects["q"]["eta"])

    def check_windows(self, count):
        source = workload([lane("p", count)], cards=3 if count == 10001 else 2)
        clock = BudgetClock(fixed=0)
        horizons, anchors, ends = [], {}, set()
        with patch.object(worker.forecast, "_time", clock), patch.multiple(process, monotonic=clock.monotonic):
            for stage, result, counters in process._frames(source, lambda: False):
                self.assertEqual(counters["solve_s"], 0)
                self.assertTrue(result["starts"])
                self.assertLessEqual(len(result["starts"]), 4096)
                self.assertTrue(result["plan_meta"]["aggregate_complete"])
                project = result["plan"]["aggregate"]["projects"]["p"]
                self.assertEqual(project["total"], count)
                self.assertGreater(project["eta"], source.as_of)
                ends.add(project["eta"])
                current = process._anchors(result)
                self.assertTrue(process._extends(anchors, current))
                anchors = current
                horizons.append(result["plan_meta"]["exact_until"] - source.as_of)
        self.assertIn(43200, horizons)
        self.assertTrue(counters["final"] and counters["capped"])
        self.assertEqual(len(ends), 1)
        # 三卡同秒放行，越界的三行必须全部留在远景。
        self.assertEqual(len(result["starts"]), 4095 if count == 10001 else 4096)
        if count != 10001:
            self.assertIn(86400, horizons)
        return source

    def test_sparse_windows_reach_full_horizon(self):
        source = workload([lane("p", 10000, minutes=12)], cards=1, limits=(15, 15))
        clock = BudgetClock(fixed=0)
        windows = []
        with patch.object(worker.forecast, "_time", clock), patch.multiple(process, monotonic=clock.monotonic):
            for stage, result, counters in process._frames(source, lambda: False):
                windows.append(result["plan_meta"]["exact_until"] - source.as_of)
                self.assertLessEqual(len(result["starts"]), 4096)
                self.assertFalse(counters.get("capped"))
        self.assertEqual(windows, [300, 3600, 43200, 86400, 604800, 2592000])

    def test_windows_below_ten_thousand(self):
        self.check_windows(9999)

    def test_windows_above_ten_thousand(self):
        self.check_windows(10001)

    def test_large_tail_and_cancel_inside_des(self):
        source = self.check_windows(10000)
        calls = 0

        def cancelled():
            nonlocal calls
            calls += 1
            return calls >= 20

        with self.assertRaises(process._ForecastTimeout):
            next(process._frames(source, cancelled))
        self.assertEqual(calls, 20)


class SupervisionTest(MediumTest):
    def setUp(self):
        self.logs = []
        with patch.object(process.ForecastProcess, "_supervise", return_value=None):
            self.proc = process.ForecastProcess(log=self.logs.append)
            self.proc.thread.join()
        self.addCleanup(self.proc.close)

    def test_one_extension_until_progress(self):
        proc = self.proc
        old = proc.submit(None)
        proc.deadline = 101
        clock = BudgetClock(fixed=100)
        with patch.multiple(process, monotonic=clock.monotonic):
            proc.submit(None)
            extended = 105 + worker.common.FORECAST_BUDGET_S
            self.assertEqual(proc.deadline, extended)
            for t in range(101, int(extended) + 2):
                clock.set(t)
                proc.submit(None)
                self.assertEqual(proc.deadline, extended)
            proc._accept((old, None, None, None))
            self.assertGreater(proc.deadline, extended)
            self.assertIsNotNone(proc.request)
            proc._accept((proc.serial, None, None, None))
            self.assertEqual(proc.deadline, 0)

    def test_unpublished_stage_renews_once_and_keeps_output(self):
        proc = self.proc
        clock = BudgetClock(fixed=100)
        serial = proc.submit(SimpleNamespace(as_of=0))
        with patch.multiple(process, monotonic=clock.monotonic):
            data = dict(plan_meta=dict(exact_until=3600))
            proc._accept((serial, 0, data, dict(final=False, solve_s=7)))
            self.assertEqual((proc.stage, proc.running_stage), (0, 2))
            clock.set(129)
            proc._accept((serial, 2, None, 29.0))
            limit = 129 + worker.common.FORECAST_BUDGET_S + 5
            self.assertEqual(proc.deadline, limit)
            self.assertEqual((proc.stage, proc.running_stage), (0, 3))
            self.assertIs(proc.poll()[2], data)
            self.assertIsNone(proc.poll())
            clock.set(135)
            for stage in (2, 1, -1, len(process._WINDOWS)):
                proc._accept((serial, stage, None, 6.0))
            self.assertEqual(proc.deadline, limit)
            proc._accept((serial, 3, data, dict(final=False, solve_s=6)))
            self.assertEqual(proc.poll()[3]["stage_s"], {0: 7, 2: 29, 3: 6})

    def test_cancel_and_exhausted_progress_cannot_mask_deadline(self):
        proc = self.proc
        clock = BudgetClock(fixed=1)
        serial = proc.submit(SimpleNamespace(as_of=0))
        with patch.multiple(process, monotonic=clock.monotonic):
            for i in range(len(process._WINDOWS)):
                clock.set(1 + 29 * i)
                proc._accept((serial, i, None, 29.0))
            limit = proc.deadline
            self.assertIsNone(proc.running_stage)
            clock.set(limit)
            proc._accept((serial, i, None, 29.0))
            proc._watch(SimpleNamespace(is_alive=lambda: True))
            self.assertEqual(proc.reason, "deadline")
            cancel = proc.submit(None)
            before = proc.deadline
            clock.set(limit + 1)
            proc._accept((serial, 2, None, 1.))
            proc._accept((cancel, 0, None, 1.))
            self.assertEqual(proc.deadline, before)
            proc._accept((cancel, None, None, None))
            self.assertEqual(proc.deadline, 0)
            self.assertIsNone(proc.poll())

    def test_frames_report_only_finished_unpublished_stages(self):
        def step(source, cancelled, stage, near):
            meta = dict(exact_until=10, planner_epoch=1, plan_version="v")
            return dict(plan_meta=meta), dict(start=time.monotonic(), partial=True)

        events = []
        with patch.object(process, "_step", step), patch.object(process, "_anchors", return_value={}):
            frames = process._frames(SimpleNamespace(as_of=0), lambda: len(events) >= 2,
                                     lambda stage, elapsed: events.append(stage))
            self.assertEqual([row[0] for row in frames], [0])
        self.assertEqual(events, [1, 2])

    def test_backoff_rate_and_callback_failure(self):
        proc = self.proc
        delays = []
        clock = BudgetClock(fixed=0)

        def wait(delay):
            delays.append(delay)
            clock.advance(delay)
            if len(delays) == 7:
                proc.stop.set()

        def broken(line):
            self.logs.append(line)
            raise RuntimeError("合成日志故障")

        proc.log = broken
        with (patch.multiple(process, monotonic=clock.monotonic),
              patch.object(proc.stop, "wait", wait),
              patch.object(process.mp, "get_context", side_effect=ValueError("合成异常正文")),
              patch("labmon.service.notify") as notify):
            proc._supervise()
            notify.assert_not_called()
        self.assertEqual(delays, [1, 2, 4, 8, 16, 32, 60])
        self.assertEqual(self.logs, [
            f"forecast_restart reason=spawn_error pid=- exit=- seq=0 stage=-1 life_s=0.0 failures={n} retry_s={delay} error=ValueError"
            for n, delay in ((1, 1), (7, 60))])

    def test_pipe_and_exchange_failures(self):
        from unittest.mock import MagicMock
        proc = self.proc
        for exc, reason in ((OSError, "pipe"), (ValueError, "exchange_error")):
            ctx = MagicMock()
            parent, remote = MagicMock(), MagicMock()
            ctx.Pipe.return_value = parent, remote
            parent.poll.side_effect = exc("合成异常正文")
            child = ctx.Process.return_value
            child.pid, child.exitcode = 17, -9
            child.is_alive.return_value = True
            proc.stop.clear()
            proc.failures = 0
            with (patch.object(process.mp, "get_context", return_value=ctx),
                  patch.object(proc.stop, "wait", side_effect=lambda s: proc.stop.set() if s >= 1 else False)):
                proc._supervise()
            child.kill.assert_called_once()
            child.close.assert_called_once()
            self.assertEqual(len(self.logs), 1)
            line = self.logs.pop()
            self.assertRegex(line, rf"^forecast_restart reason={reason} pid=17 exit=-9 seq=0 stage=-1 life_s=\d+\.\d failures=1 retry_s=1"
                             + (" error=ValueError$" if exc is ValueError else "$"))


def _limited_child(pipe):
    worker.common.FORECAST_BUDGET_S = 0
    process._child(pipe)


class ProcessTest(LargeTest):
    def setUp(self):
        env = patch.dict(os.environ, LABMON_NO_NOTIFY="1", LABMON_NO_KEYCHAIN="1", LABMON_LAN="off",
                         LABMON_FORECAST_SOLVER="hybrid_fluid", LABMON_FORECAST_RESOURCE_INDEX="1")
        env.start()
        self.addCleanup(env.stop)
        self.logs = []
        self.proc = process.ForecastProcess(log=self.logs.append)
        self.addCleanup(self.proc.close)

    def frame(self, serial, stage=0):
        def received():
            self.output = self.proc.poll()
            return self.output and self.output[0] == serial and self.output[1] >= stage
        self.assertTrue(wait_until(received, interval=.005), self.proc.failures)
        return self.output

    def test_spawn_overwrite_and_preempt(self):
        slow = workload([lane("p", 3600, minutes=4)])
        small = workload([lane("q", 14)])
        serial = self.proc.submit(slow)
        old = self.frame(serial)
        self.assertTrue(old[2]["plan_meta"]["aggregate_complete"])
        child = self.proc.child
        self.assertEqual(child._start_method, "spawn")
        for _ in range(40):
            self.proc.submit(slow)
        newest = self.proc.submit(small)
        self.proc._accept(old)
        current = self.frame(newest)
        self.assertEqual(current[2]["starts"], worker.forecast.solve_forecast(small)["starts"])
        self.assertIs(child, self.proc.child)
        self.proc._accept((newest, -1, old[2], old[3]))
        self.assertIsNone(self.proc.poll())
        self.proc.submit(None)
        self.assertTrue(wait_until(lambda: self.proc.request is None))
        self.proc.close()
        self.assertEqual(self.logs, [])

    def test_live_two_pool_first_frame_and_bounded_tail(self):
        for n in (10000, 100000):
            src, _ = bench.workload(bench.scale_states(n))
            seq = self.proc.submit(src)
            first = self.frame(seq)
            _, stage, result, marks = first
            self.assertEqual(stage, 0)
            self.assertEqual(len(bench.eta(result)), 8)
            self.assertLessEqual(bench.payload_size(result), 256 * 1024)
            self.assertLess(marks["solve_s"], self.perf_limit(1 if n == 10000 else 6))
            if n == 10000:
                refined = self.frame(seq, 1)
                self.assertTrue(result["starts"].items() <= refined[2]["starts"].items())
                self.proc._accept(first)
                self.assertIsNone(self.proc.poll())

    def test_backoff_restart_and_close(self):
        source = workload([lane("p", 12)])
        self.frame(self.proc.submit(source))
        pid = self.proc.child.pid
        self.proc.child.kill()
        self.assertTrue(wait_until(lambda: self.proc.failures == 1))
        self.assertGreater(self.proc.retry_at, time.monotonic())
        self.assertTrue(wait_until(lambda: self.logs))
        self.assertEqual(len(self.logs), 1)
        self.assertRegex(self.logs[0], rf"^forecast_restart reason=child_exit pid={pid} exit=-?[1-9]\d* seq=1 stage=0 ")
        if os.name == "posix":
            self.assertIn("exit=-9 ", self.logs[0])
        serial = self.proc.submit(source)
        self.assertIsNone(self.proc.poll())
        self.frame(serial)
        self.assertNotEqual(self.proc.child.pid, pid)
        self.proc.close()
        self.assertFalse(self.proc.thread.is_alive())
        self.assertIsNone(self.proc.child)

    @skipUnless(hasattr(signal, "SIGSTOP"), "需要 POSIX 暂停信号")
    def test_unresponsive_child(self):
        source = workload([lane("p", 14)])
        self.frame(self.proc.submit(source))
        # 先收齐上一轮终止回执，避免迟到的进展为下一轮续期。
        self.assertTrue(wait_until(lambda: self.proc.request is None))
        pid = self.proc.child.pid
        os.kill(pid, signal.SIGSTOP)
        serial = self.proc.submit(source)
        self.assertTrue(wait_until(lambda: self.proc.deadline > 0))
        self.proc.deadline = time.monotonic() - 1
        self.frame(serial)
        self.assertNotEqual(pid, self.proc.child.pid)
        self.assertEqual(len(self.logs), 1)
        self.assertIn(f"reason=deadline pid={pid} ", self.logs[0])

    def test_abnormal_receive_exit(self):
        self.proc.close()
        exchange = process.ForecastProcess._exchange

        def broken(proc, pipe):
            pipe.send(None)
            exchange(proc, pipe)

        with patch.object(process.ForecastProcess, "_exchange", broken):
            proc = process.ForecastProcess(log=self.logs.append)
            try:
                self.assertTrue(wait_until(lambda: self.logs))
            finally:
                proc.close()
        self.assertEqual(len(self.logs), 1)
        self.assertRegex(self.logs[0], r"^forecast_restart reason=child_exit pid=\d+ exit=1 seq=0 stage=-1 ")

    def test_timeout_is_silent_under_supervision(self):
        self.proc.close()
        with patch.object(process, "_child", _limited_child):
            proc = process.ForecastProcess(log=self.logs.append)
            try:
                proc.submit(workload([lane("p", 420)]))
                self.assertTrue(wait_until(lambda: proc.request is None))
                self.assertIsNone(proc.poll())
                self.assertTrue(proc.child.is_alive())
            finally:
                proc.close()
        self.assertEqual(self.logs, [])

    def test_timeout_finishes_request_without_exiting_child(self):
        ctx = mp.get_context("spawn")
        parent, remote = ctx.Pipe()
        child = ctx.Process(target=_limited_child, args=(remote,))
        child.start()
        remote.close()
        try:
            for serial in (1, 2):
                parent.send((serial, workload([lane("p", 420)])))
                self.assertTrue(parent.poll(5))
                self.assertEqual(parent.recv(), (serial, None, None, "timeout"))
                self.assertTrue(child.is_alive())
        finally:
            parent.close()
            child.join(5)
            if child.is_alive():
                child.kill()
                child.join()
            child.close()

    def test_pipe_eof(self):
        ctx = mp.get_context("spawn")
        parent, remote = ctx.Pipe()
        child = ctx.Process(target=process._child, args=(remote,))
        child.start()
        remote.close()
        try:
            parent.send((1, workload([lane("p", 2200)])))
            self.assertTrue(parent.poll(8))
            self.assertTrue(parent.recv()[2]["starts"])
            parent.close()
            child.join(5)
            self.assertEqual(child.exitcode, 0)
        finally:
            parent.close()
            if child.is_alive():
                child.kill()
                child.join()
            child.close()


class WorkerSpawnTest(LargeTest):
    def test_frozen_input_and_atomic_idle_publication(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker.common, "HOME", tmp):
            w = worker.Worker("sample")
            Path(w.p.dir).mkdir(parents=True)
            w.info = gpu_info("sample", 1)
            now = time.time()
            req = w.prep(worker.new_req("slot", "slot-a", "demo", "row", id="a", pid=1, ngpu=1,
                                       vram=2, est_min=12, t=now), now, {})
            source = worker.forecast.build_forecast_input(w, [], [req], {}, now, worker.POLICY)
            decoded = pickle.loads(pickle.dumps(source))
            with self.assertRaises(TypeError):
                decoded.sim_base["jobs"].append({})
            rt = w._forecast_runtime
            with patch.object(runtime, "FORECAST_PROCESS", False):
                rt.start(w._procs)
                self.assertIsNone(rt.process)
                w.forecast([], [req], {}, now, worker.POLICY)
            reference = rt.status(w)
            rt.reset()
            with patch.object(runtime, "FORECAST_PROCESS", True):
                rt.start(w._procs)
            try:
                w.forecast([], [req], {}, now, worker.POLICY)
                w.write_status([], [], {}, worker.POLICY, {}, now)
                stamp = json.loads(Path(w.p.status).read_text())["t"]
                self.assertTrue(wait_until(lambda: w._forecast_idle() or w.plan["t"]))
                state = json.loads(Path(w.p.status).read_text())
                self.assertEqual(state["t"], stamp)
                self.assertEqual(w.plan, reference["plan"])
                self.assertEqual(state["plan_meta"], reference["plan_meta"])
                self.assertEqual(w.forecast_diag["refinement"], 0)
                self.assertEqual(state["plan"], reference["plan"])
                self.assertFalse(Path(w.p.events).exists())
            finally:
                rt.close()
            self.assertFalse(w._procs)

    def test_real_zipapp(self):
        self._run_bundle(sys.executable)

    @skipUnless(shutil.which("python3.8"), "本机无 Python 3.8")
    def test_py38_bundle(self):
        self._run_bundle(shutil.which("python3.8"))

    def _run_bundle(self, python):
        root = Path("/tmp/labmon")
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root, prefix="fc-") as unpack, tempfile.TemporaryDirectory() as temp:
            host, d = Path(unpack).name, Path(temp)
            env = worker_env(d, LABMON_NO_NOTIFY="1", LABMON_NO_KEYCHAIN="1", LABMON_LAN="off")
            env["LABMON_TICK"] = "10"
            env.pop("PYTHONPATH", None)
            env.pop("LABMON_FORECAST_PROCESS", None)
            bundle = d / "sample.pyz"
            bundle.write_bytes(workerctl.worker_zipapp_bytes())
            self.assertLessEqual(bundle.stat().st_size, 524288)
            status = d / "home" / "hosts" / host / "status.json"
            entry = [python, "-IBS", str(bundle), "worker"]
            (d / "jobs").mkdir()
            (d / "jobs/q.txt").write_text("row|true # gpus=2 vram=30 est_min=5\n")
            (d / "jobs/q.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n")
            add = entry + ["add", str(d), "jobs/q.txt", "--project", "sample", "--host", host]
            subprocess.run(add, cwd=d, env=env, capture_output=True, check=True, timeout=10)
            command = entry + ["run", "--host", host]
            with subprocess.Popen(command, cwd=d, env=env, stderr=subprocess.PIPE, text=True) as proc:
                try:
                    def published():
                        return status.exists() and json.loads(status.read_text()).get("forecast_diag", {}).get("refinement") == 0
                    self.assertTrue(wait_until(lambda: proc.poll() is not None or published(), timeout=15))
                finally:
                    proc.terminate()
                    _, err = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 0, err)
                self.assertNotIn("Traceback", err)
                state = json.loads(status.read_text())
                self.assertEqual(state["pid"], proc.pid)
                self.assertTrue(state["plan"]["t"])
                self.assertEqual(state["forecast_diag"]["input_jobs"], 1)
                self.assertEqual(state["waiting"][0]["name"], "row")
                self.assertTrue(state["plan_meta"]["complete"])
                self.assertTrue((Path(unpack) / "labmon/worker/forecast/process.py").is_file())
                self.assertFalse((status.parent / "worker.pid").exists())
