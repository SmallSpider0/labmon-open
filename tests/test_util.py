"""GPU 利用率的两种口径与页面上的平均值（#51）的离线测试。

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import fake_status, isolated, worker_module  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon.state import append_row  # noqa: E402


class Tmp:
    def setUp(self):
        self.d = isolated(self).resolve()


class WorkerWindowTest(Tmp, SmallTest):
    """worker 的两个窗口：「在用时多高」（util10，fit 用）保活在的那几轮不记；「吃满程度」（gpu_busy，页面用）只有保活时记 0。"""

    def setUp(self):
        super().setUp()
        self.m = worker_module(self.d)
        self.w = SimpleNamespace(uwin={}, bwin={}, bka={})

    def step(self, t, util, procs):
        gpus = [{"uuid": "GPU-a", "util": util}]
        self.m.Worker.util_window(self.w, gpus, [{"uuid": "GPU-a", **p} for p in procs], t, [], True)

    def test_two_calibers(self):
        t0 = 1_000_000.0
        for k in range(6):                         # 前 6 轮在跑任务 80%
            self.step(t0 + 10 * k, 80, [{"owner": "job"}])
        for k in range(6, 12):                     # 后 6 轮只有保活，顶到 98%
            self.step(t0 + 10 * k, 98, [{"owner": "keepalive"}])
        t = t0 + 110
        self.assertEqual(self.m.win_mean(self.w.uwin["GPU-a"], t, self.m.UTIL_WIN_S), 80.0)    # 在用时多高：保活那几轮不算，语义不变
        b = self.m.Worker.busy_view(self.w, t)["GPU-a"]
        self.assertEqual((b["now"], b["m10"], b["h1"], b["cov"], b["ka"]), (0, 40.0, 40.0, 110, 98))
        self.assertEqual(b["alloc10"], 50.0)
        # 借来的主机上 ka.sh 停不了的保活（owner other、ka 为真）也算只有保活；同卡有任务时照原值
        self.step(t + 10, 70, [{"owner": "other", "ka": True}])
        self.assertEqual(self.m.Worker.busy_view(self.w, t + 10)["GPU-a"]["now"], 0)
        self.step(t + 20, 70, [{"owner": "keepalive"}, {"owner": "job"}])
        b = self.m.Worker.busy_view(self.w, t + 20)["GPU-a"]
        self.assertEqual(b["now"], 70)
        self.assertNotIn("ka", b)

    def test_alloc_samples(self):
        gpus = [{"uuid": k, "util": 2} for k in "ABCDE"]
        jobs = [{"gpus": ["A"]}, {"gpus": ["A"]}, {"gpus": ["B"], "excl": "gpu"}]
        gp = [{"uuid": "C", "owner": "keepalive"}, {"uuid": "C", "owner": "other", "ka": True},
              {"uuid": "E", "owner": "other"}]
        for t in range(0, 30, 10):
            self.m.Worker.util_window(self.w, gpus, gp, t, jobs, True)
        st = {"info": {"gpus": gpus}, "gpu_busy": self.m.Worker.busy_view(self.w, 20)}
        for t in range(0, 3601, 600):
            rows = O._series({"id": "h"}, st, t)
        busy = O.gpu_busy(st, rows)
        self.assertEqual([b["alloc_d1"] for b in busy], [100, 100, 0, 0, 100])
        self.assertEqual([b["d1"] for b in busy], [2, 2, 0, 2, 2])
        self.assertEqual(busy[0]["alloc_d1cov"], 3600)

    def test_sample_invisible_external_gpu(self):
        """WSL2 或容器隔离下，查询成功但看不到宿主机进程。"""
        w = self.m.Worker("demo", standalone=True)
        gpus = [{"uuid": "A", "i": 0, "used": 8192, "util": 95},
                {"uuid": "B", "i": 1, "used": 0, "util": 0}]
        with mock.patch.object(self.m.measure, "sample_gpu_table", return_value=gpus), \
                mock.patch.object(self.m.measure, "gpu_procs", return_value=([], True)), \
                mock.patch.object(self.m.measure, "scan_procs", return_value={}), \
                mock.patch.object(self.m.measure, "host_info", return_value={"gpus": gpus, "cpu_ns": 0, "mem": {}}):
            for _ in range(3):
                w.sample([])
        t = time.time()
        busy = w.busy_view(t)
        self.assertEqual(busy["A"]["alloc10"], 100.0)
        self.assertEqual(busy["B"]["alloc10"], 0.0)
        self.assertEqual(busy["A"]["m10"], 95.0)
        self.assertEqual(w.util10(t)["A"], 95)

    def test_windows_trim_and_need_samples(self):
        t0 = 1_000_000.0
        self.step(t0, 50, [])
        self.step(t0 + 10, 50, [])
        self.assertIsNone(self.m.Worker.busy_view(self.w, t0 + 10)["GPU-a"]["m10"])             # 不到 3 个样本没有平均
        for k in range(2, 400):
            self.step(t0 + 10 * k, 0 if k > 380 else 100, [])
        t = t0 + 10 * 399
        b = self.m.Worker.busy_view(self.w, t)["GPU-a"]
        self.assertLessEqual(b["cov"], self.m.BUSY_WIN_S)                                       # 1 小时窗口修剪
        self.assertEqual(b["m10"], round(100 * 42 / 61, 1))                                    # 近 10 分钟 61 个样本里 19 个是 0
        self.assertGreater(b["h1"], b["m10"])


class GpuBusyTest(Tmp, SmallTest):
    def test_overview_d1_and_series(self):
        """看板：series 卡元组多记吃满程度 m10；主机项的 busy 带上近 24 小时平均 d1，旧行（没有第 4 项）不算。"""
        st = fake_status(info={"gpus": [{"i": 0, "uuid": "GPU-a", "used": 1, "total": 2, "util": 99}]},
                         gpu_busy={"GPU-a": {"now": 0, "m10": 10.0, "h1": 20.0, "cov": 3600, "ka": 99}})
        t = time.time()
        f = O.state_dir() / "series" / "h.jsonl"
        f.parent.mkdir(parents=True)
        append_row(f, {"t": round(t - 7200), "gpu": [[1, 2, 99]]}, O.KEEP_S, t)                 # 11-17 之前的行
        append_row(f, {"t": round(t - 3600), "gpu": [[1, 2, 99, 30.0]]}, O.KEEP_S, t)
        rows = O._series({"id": "h"}, st, t)
        self.assertEqual(rows[-1]["gpu"], [[1, 2, 99, 10.0, None]])
        self.assertEqual(O.gpu_busy(st, rows), [{"i": 0, "now": 0, "m10": 10.0, "h1": 20.0, "cov": 3600, "ka": 99, "d1": 20.0, "d1cov": 3600, "alloc_d1": None, "alloc_d1cov": 0}])


class StaleWorkerTest(Tmp, SmallTest):
    def test_stale_status_no_busy(self):
        """worker 停了、状态还读得到（Codex 在 #54 指出）：停机前的平均值不出 busy、不记进曲线，页面与 gpu_idle 退回探针此刻值。"""
        t = time.time()
        for age, up in ((5, True), (3600, False)):
            st = fake_status(t=t - age, info={"gpus": [{"i": 0, "uuid": "GPU-a", "used": 1, "total": 2, "util": 99}]},
                             gpu_busy={"GPU-a": {"now": 50, "m10": 50.0, "h1": 50.0, "cov": 3600}})
            e = {"id": "h" + str(age), "status": st, "done": [], "lan_off": False}
            O._annotate(e, {"id": e["id"]}, [], {}, {}, t)
            self.assertEqual(e["worker_up"], up)
            self.assertEqual("busy" in e, up)
            self.assertEqual(e["series"][-1]["gpu"][0][3], 50.0 if up else None)


class CollectTest(Tmp, SmallTest):
    def cfg(self):
        return {"id": "p", "alerts": {"gpu_idle_util": 5.0, "gpu_idle_min": 15}, "hosts": [{"id": "h", "checks": []}]}

    def idle(self, recs, lanes=None, jobs=(), busy=None, gpus=None):
        t = time.time()
        hd = {"id": "h", "label": "h", "ok": True, "gpus": gpus or [{}]}
        if busy is not None:
            hd["busy"] = busy
        snap = {"hosts": [hd], "lanes": lanes or [{"id": "l", "host": "h", "label": "车道 1", "unfinished": 1}],
                "jobs": list(jobs), "alerts": []}
        hist = [dict(r, t=t - 900 + 120 * k, host="h", ok=True) for k, r in enumerate(recs)]
        C._host_alerts(self.cfg(), snap, {}, hist, {"hosts": []}, t)
        return [a for a in snap["alerts"] if a["key"].startswith("gpu_idle:h:")]

    def test_idle_alert_uses_busy(self):
        """gpu_idle 看近 10 分钟的吃满程度：保活把瞬时值顶到 98% 也报；数据加载的空档瞬时为 0、平均高的不报；没有 worker 数据时看探针值。"""
        a = self.idle([{"util": [98], "busy": [0.0]}] * 8)
        self.assertEqual(len(a), 1)
        self.assertIn("近 10 分钟平均，只有保活时按 0", a[0]["msg"])
        self.assertEqual(self.idle([{"util": [0], "busy": [60.0]}] * 8), [])
        self.assertEqual(len(self.idle([{"util": [0]}] * 8)), 1)

    def test_idle_rewake_by_stretch(self):
        """#129：gpu_idle: 的 key 带这一段空转的起点：门槛两侧短暂来回（不空转不到 gpu_idle_min）仍是同一段，labmon wait 不重复叫醒；
        GPU 真用起来满 gpu_idle_min 再空转是新的一段，6 小时内也叫醒（旧 key 只带主机，被压掉）。"""
        from labmon.waits import _new_alerts
        state, sf, t0 = {}, self.d / "w.json", 1_800_000_000.0

        def step(k, busy):                                  # 第 k 轮（每轮 5 分钟）：近 15 分钟的采样都是 busy
            t = t0 + 300 * k
            snap = {"hosts": [{"id": "h", "label": "h", "ok": True, "gpus": [{}]}], "lanes": [{"id": "l", "host": "h", "label": "车道 1", "unfinished": 1}],
                    "jobs": [], "alerts": []}
            hist = [{"t": t - 900 + 120 * i, "host": "h", "ok": True, "busy": [busy]} for i in range(8)]
            C._host_alerts(self.cfg(), snap, state, hist, {"hosts": []}, t)
            return [k.split(":")[0] for k in _new_alerts(sf, {a["key"]: a["msg"] for a in snap["alerts"] if a["key"].startswith("gpu_idle:")}, t)]
        self.assertEqual(step(0, 0.0), ["gpu_idle"])
        self.assertEqual(step(1, 0.0), [])
        self.assertEqual(step(2, 50.0), [])                 # 用了一下（不到 15 分钟）
        self.assertEqual(step(3, 0.0), [])                  # 同一段：不叫醒
        for k in range(4, 8):
            self.assertEqual(step(k, 50.0), [])             # 用了 20 分钟
        self.assertEqual(step(8, 0.0), ["gpu_idle"])        # 新的一段：叫醒

    def test_idle_single_spike_same_stretch(self):
        """Codex 审 #133：滑动窗口里只有一个超线样本（6%，其余 0%）时，窗口条件会假上 gpu_idle_min 分钟，但 GPU 并没真用起来：
        仍是同一段、同一个 key，不重复叫醒（旧做法拿条件的否定计时，第 20 分钟就换了 key）。"""
        from labmon.waits import _new_alerts
        state, sf, t0, hist, woke = {}, self.d / "w2.json", 1_800_000_000.0, [], []
        for i in range(-8, 40):                             # 每两分钟一个采样
            t = t0 + 120 * i
            hist.append({"t": t, "host": "h", "ok": True, "busy": [6.0 if i == 1 else 0.0]})
            snap = {"hosts": [{"id": "h", "label": "h", "ok": True, "gpus": [{}]}], "lanes": [{"id": "l", "host": "h", "label": "车道 1", "unfinished": 1}],
                    "jobs": [], "alerts": []}
            C._host_alerts(self.cfg(), snap, state, hist, {"hosts": []}, t)
            woke += _new_alerts(sf, {a["key"]: a["msg"] for a in snap["alerts"] if a["key"].startswith("gpu_idle:")}, t)
        self.assertEqual(len(woke), 1, woke)

    def test_idle_skips_cpu_only(self):
        """不用卡的任务（车道的 no_gpu，#73）不算 gpu_idle 的未完成：只有纯 CPU 任务在跑、卡上只有保活时不报；
        同机还有要卡的任务时照报，只数要卡的、只列那条车道。"""
        rec = [{"util": [98], "busy": [0.0]}] * 8
        cpu = {"id": "c", "host": "h", "label": "车道 1", "unfinished": 1, "no_gpu": 1}
        run = [{"id": "cj", "lane": "c", "status": "running", "hold": False, "log_mtime": time.time() - 60}]
        self.assertEqual(self.idle(rec, [cpu], run), [])
        gpu = {"id": "g", "host": "h", "label": "车道 2", "unfinished": 2, "no_gpu": 0}
        a = self.idle(rec, [cpu, gpu], run + [{"id": "gj", "lane": "g", "status": "running", "hold": False, "log_mtime": time.time() - 60}])
        self.assertEqual(len(a), 1)
        self.assertIn("还有 2 个要用卡的任务未完成", a[0]["msg"])
        self.assertIn("gj 日志", a[0]["msg"])
        self.assertNotIn("cj", a[0]["msg"])

    def test_idle_startup_now_active_skips_alert(self):
        """#491：刚从保活起跑飙至 99% 时，即使历史 m10 仍为 0%，去保活实时利用率 now 达标也不误报 gpu_idle。"""
        a = self.idle([{"util": [98], "busy": [0.0]}] * 8,
                      busy=[{"i": 0, "now": 99.0, "m10": 3.3}])
        self.assertEqual(a, [])

    def test_idle_keepalive_only_still_alerts(self):
        """#491：仅保活占卡时 worker 的去保活实时利用率 now=0、ka=98，绝不被保活绕过，照常报 gpu_idle。"""
        a = self.idle([{"util": [98], "busy": [0.0]}] * 8,
                      busy=[{"i": 0, "now": 0.0, "m10": 0.0, "ka": 98.0}])
        self.assertEqual(len(a), 1)

    def test_idle_work_since_transition(self):
        """#491：主机先空闲 15+ 分钟（unfinished=0），再切入新任务（unfinished=1）且 now=0：
        切入前 win 分钟内不拿提交前空闲保活历史顶锅；持续 0% 满 win 后准时触发 gpu_idle。"""
        state, t0 = {}, 1_800_000_000.0

        def step(dt, unfinished, now_val=0.0):
            t = t0 + dt
            hd = {"id": "h", "label": "h", "ok": True, "gpus": [{}],
                  "busy": [{"i": 0, "now": now_val, "m10": 0.0, "ka": 98.0}]}
            snap = {"hosts": [hd], "lanes": [{"id": "l", "host": "h", "label": "车道 1", "unfinished": unfinished}],
                    "jobs": [], "alerts": []}
            hist = [{"t": t - 900 + 120 * i, "host": "h", "ok": True, "util": [98], "busy": [0.0]} for i in range(8)]
            C._host_alerts(self.cfg(), snap, state, hist, {"hosts": []}, t)
            return [a for a in snap["alerts"] if a["key"].startswith("gpu_idle:h:")]

        # 空闲 15 分钟：work_since=0，不报警
        self.assertEqual(step(0, 0), [])
        self.assertEqual(step(900, 0), [])
        self.assertEqual(state["hosts"]["h"]["work_since"], 0)
        # t0+960 切入新任务，此时 now=0，但刚切入未满 15 分钟（900s）：不报
        self.assertEqual(step(960, 1), [])
        self.assertEqual(state["hosts"]["h"]["work_since"], round(t0 + 960))
        self.assertEqual(step(960 + 600, 1), [])            # 10 分钟 < 15 分钟：仍不报
        self.assertEqual(step(960 + 899, 1), [])            # 差 1 秒：仍不报
        # 持续 0% 满 15 分钟（900s）：准时报警
        a = step(960 + 900, 1)
        self.assertEqual(len(a), 1)

    def test_idle_multigpu_single_active_skips_alert(self):
        """#491：多卡机中单卡去保活实时利用率达标、其余卡仅保活（now=0, ka=98）时不误报 gpu_idle。"""
        a = self.idle([{"util": [98, 98], "busy": [0.0, 0.0]}] * 8,
                      gpus=[{}, {}],
                      busy=[{"i": 0, "now": 50.0, "m10": 2.0}, {"i": 1, "now": 0.0, "m10": 0.0, "ka": 98.0}])
        self.assertEqual(a, [])


class IdleProgressTest(Tmp, SmallTest):
    def setUp(self):
        super().setUp()
        self.state = {"progress": {}, "segments": {}}
        self.now = 1800000000
        self.job = dict(lane="l", id="a", hold=False, start_ts=self.now - 3600, status="running")

    def sample(self, step, dt=0, total=100):
        self.job.update(progress=[step, total], log_mtime=self.now + dt)
        C._progress_samples(self.state["progress"], self.state["segments"], self.job, self.now + dt)

    def idle(self, dt=0, *, multi=False, extra=(), skew=None, status_only=False):
        t = self.now + dt
        cfg = {"id": "p", "hosts": [{"id": "h", "checks": []}], "alerts": {"gpu_idle_util": 5, "gpu_idle_min": 15}}
        cards = ["G0", "G1", "G2"] if multi else ["G0"]
        hd = dict(id="h", label="h", ok=True, gpus=[dict(index=i, uuid=u) for i, u in enumerate(cards)])
        jobs = [self.job, *extra]
        snap = dict(hosts=[hd], lanes=[dict(id="l", label="l", host="h", unfinished=len(jobs))], jobs=jobs, alerts=[])
        hist = [dict(t=t-i, host="h", ok=True, busy=[0] * len(cards)) for i in range(0, 901, 60)][::-1]
        running = [dict(project="p", name=j["id"], t0=j["start_ts"], gpus=cards[:2] if j is self.job else cards[2:]) for j in jobs]
        glob = {"hosts": [{"id": "h", "status": {"running": running}}]} if multi else {}
        if skew is not None:
            entry = {"id": "h", "status": {"running": running, "t": t + skew}}
            if not status_only:
                entry["clock_skew"] = skew
                entry["status"]["t"] -= 30  # worker 心跳可能早于采集，不能把心跳延迟算进偏差
            entry["status"]["t"] -= 45
            glob = {"generated": t - 45, "hosts": [entry]}
        C._host_alerts(cfg, snap, self.state, hist, glob, t)
        return [a["key"] for a in snap["alerts"] if a["key"].startswith("gpu_idle:")]

    def test_remote_step_window(self):
        for skew in (-120, 120):
            for multi in (False, True):
                for status_only in (False, True):
                    with self.subTest(skew=skew, multi=multi, status_only=status_only):
                        self.state = {"progress": {}, "segments": {}}
                        for dt, step in ((-240, 1), (0, 2)):
                            host_t = self.now + dt + skew
                            cur = dict(name="a", alive=True, t0=self.now - 3600 + skew,
                                       progress_line=f"PROGRESS {step}/100", log_mtime=host_t)
                            _, jobs = C.parse_gpu_queue({"jobs": [{"name": "a"}], "current": [cur]}, self.now + dt)
                            self.job = dict(jobs[0], lane="l", hold=False)
                            C._progress_samples(self.state["progress"], self.state["segments"], self.job, host_t)
                        self.assertEqual(self.state["segments"]["l/a"]["last_ts"], self.now + skew)
                        for dt in (0, 899, 900):
                            keys = self.idle(dt, multi=multi, skew=skew, status_only=status_only)
                            self.assertEqual(bool(keys), dt == 900, dt)

    def test_log_age_and_pause_follow_execution_host(self):
        from labmon import api
        for skew in (-120, 120):
            job = dict(self.job, host="away", start_ts=self.now - 3600 + skew, log_mtime=self.now - 300 + skew,
                       last_line="step", suspended=True)
            glob = {"hosts": [{"id": "away", "clock_skew": skew}, {"id": "home", "clock_skew": -skew}]}
            out = api.Out()
            api._status_jobs(out, "p", {"jobs": [job]}, {"l": {"host": "home"}}, self.now, glob, None)
            self.assertIn("日志 5 分钟前", "".join(out.o))
            sr = C._suspend_track({}, "l/a", job, self.now, skew=skew)
            self.assertEqual(sr["s"], 300)
            self.assertEqual(sr["t"], self.now)

    def test_progress_history_cooldown_uses_execution_clock(self):
        for skew in (-120, 120):
            end = self.now + skew
            job = dict(self.job, host="away", start_ts=end - 3600, end_ts=end, actual_min=60, status="done")
            for dt in (0, 1):
                work = {"segs": {}, "wst": {"away": {"clock_skew": skew}}}
                C._record_prog_hist(job, "l/a", "l", "车道", work, self.now + C.SKEW_ALERT_COOLDOWN_S + dt, True)
                self.assertEqual(bool(work.get("skew_alerts")), dt == 0)

    def test_step_expires_even_with_repeated_lines(self):
        initial = self.idle()
        self.assertTrue(initial)
        self.sample(7, -240)
        self.sample(7, -120)
        self.assertEqual(self.idle(), initial)
        self.sample(8)
        self.assertFalse(self.idle())
        self.sample(8, 899)
        self.assertEqual(self.state["segments"]["l/a"]["last_ts"], self.now)
        self.job.pop("progress")
        self.assertFalse(self.idle(899))
        stalled = self.idle(900)
        self.assertTrue(stalled)
        self.assertNotEqual(stalled, initial)

    def test_segment_and_run_boundaries(self):
        self.sample(0, -240)
        self.sample(1)
        self.assertFalse(self.idle())
        self.sample(2, 10, total=200)
        self.assertTrue(self.idle(10))
        self.sample(3, 20, total=200)
        self.assertFalse(self.idle(20))
        self.sample(1, 30, total=200)
        self.assertTrue(self.idle(30))
        self.sample(2, 40, total=200)
        self.assertTrue(self.idle(39))
        self.assertFalse(self.idle(40))
        self.job["start_ts"] = self.now + 41
        self.sample(9, 50)
        self.assertTrue(self.idle(50))

    def test_no_false_step_from_backfill_or_missing_start(self):
        self.sample(1, -240)
        self.job["progress_backfilled"] = True
        self.sample(2)
        self.assertTrue(self.idle())
        self.job.pop("progress_backfilled")
        self.sample(3, 60)
        self.assertFalse(self.idle(60))
        self.job["start_ts"] = None
        self.assertTrue(self.idle(60))

    def test_progress_is_scoped_to_gpu_job(self):
        self.sample(1, -240)
        self.sample(2)
        other = dict(self.job, id="b", progress=None)
        self.assertTrue(self.idle(extra=[other]))
        keys = self.idle(multi=True, extra=[other])
        self.assertEqual(len(keys), 1)
        self.assertIn(":b:", keys[0])
        self.assertEqual(len(self.idle(900, multi=True, extra=[other])), 2)
        self.assertFalse(self.idle(extra=[dict(other, gpu_n=0)]))
        self.job["gpu_n"] = 0
        self.assertTrue(self.idle())


class UsageTest(Tmp, MediumTest):
    def test_gpu_mine(self):
        """本项目近 24 小时的平均利用率：跑完的取用量记录的 u、在跑的取 use.util_mean，按 卡数 × 落在窗口里的秒数 加权；别的项目、窗口外、没有 u 的不算。"""
        t = time.time()
        DB.keep_usage("h", [
            {"t": t - 3600, "s": t - 7200, "n": "a1", "p": "p", "g": ["a", "b"], "u": 90},     # 2 卡 × 1 小时 90%
            {"t": t - 90000, "s": t - 93600, "n": "a0", "p": "p", "g": ["a"], "u": 10},        # 窗口外
            {"t": t - 3600, "s": t - 7200, "n": "q1", "p": "q", "g": ["a"], "u": 10},          # 别的项目
            {"t": t - 3600, "s": t - 7200, "n": "a2", "p": "p", "g": ["a"]},                   # 旧行没有 u
        ], keep_s=O.USAGE_KEEP_S, t=t)
        glob = {"hosts": [{"id": "h", "status": {"running": [{"name": "r", "project": "p", "gpus": ["c"], "t0": t - 3600, "use": {"util_mean": 30}}]}}]}
        m = C.gpu_mine("p", ["h"], glob, t)
        self.assertEqual((m["util"], m["n"]), (70.0, 2))                                       # (90×2 + 30×1) / 3
        self.assertAlmostEqual(m["card_s"], 3 * 3600, delta=2)
        self.assertIsNone(C.gpu_mine("x", ["h"], glob, t))
        # 刚跑完：用量行已写、状态里还在 running（#54 审查）：按 主机、任务、开始时刻 认同一次，只算一遍
        t0 = round(t - 3600)
        DB.keep_usage("h", [{"t": t - 10, "s": t0, "n": "dup", "p": "p", "g": ["d"], "u": 50}], keep_s=O.USAGE_KEEP_S, t=t)
        g2 = {"hosts": [{"id": "h", "status": {"running": [dict(glob["hosts"][0]["status"]["running"][0]), {"name": "dup", "project": "p", "gpus": ["d"], "t0": t0 + 0.4, "use": {"util_mean": 50}}]}}]}
        self.assertEqual(C.gpu_mine("p", ["h"], g2, t)["n"], 3)
        # 同一台、同一秒开跑的同名任务，属于不同清单就是两次运行（#54 审查）：按目录与清单区分，两侧都不并
        s0 = round(t - 3600)
        DB.keep_usage("k", [
            {"t": t - 5, "s": s0, "n": "same", "p": "p", "root": "/r", "queue": "A.txt", "g": ["a"], "u": 0},
            {"t": t - 5, "s": s0, "n": "same", "p": "p", "root": "/r", "queue": "B.txt", "g": ["b"], "u": 100},
        ], keep_s=O.USAGE_KEEP_S, t=t)
        m = C.gpu_mine("p", ["k"], {"hosts": []}, t)
        self.assertEqual((m["n"], m["util"]), (2, 50.0))
        self.assertAlmostEqual(m["card_s"], 7200, delta=12)
        g3 = {"hosts": [{"id": "k", "status": {"running": [
            {"name": "same", "project": "p", "root": "/r", "queue": q, "gpus": [c], "t0": s0, "use": {"util_mean": u}} for q, c, u in (("C.txt", "c", 0), ("D.txt", "d", 100))]}}]}
        self.assertEqual(C.gpu_mine("p", ["k"], g3, t)["n"], 4)
        # worker 不在、状态停在两天前（#54 审查）：在跑的只算到状态最后写的时刻，落在窗口外就不算
        stale = {"hosts": [{"id": "z", "worker_up": False, "status": {"t": t - 2 * 86400, "running": [
            {"project": "p", "gpus": ["c"], "t0": t - 3 * 86400, "use": {"util_mean": 80}}]}}]}
        self.assertIsNone(C.gpu_mine("p", ["z"], stale, t))

    def test_keep_usage_stores_util(self):
        O._keep_usage(self.d, "h", [{"t0": 1, "t1": time.time(), "name": "a", "project": "p", "rc": "0", "gpus": ["G"], "gpu_util": 77}], time.time(), {"G": 0})
        self.assertEqual(DB.query_usage(hosts=["h"])[-1][1]["u"], 77)
        # 同目录不同清单、同一秒开跑的同名任务是两次运行，两行都存（#54 审查）；同一行再送一次仍只存一遍
        now = time.time()
        rows = [{"t0": 5, "t1": now, "name": "s", "project": "p", "root": "/r", "queue": q, "rc": "0", "gpus": ["G"]} for q in ("A.txt", "B.txt")]
        O._keep_usage(self.d, "k2", rows, now, {})
        O._keep_usage(self.d, "k2", rows, now, {})
        self.assertEqual([r["queue"] for _, r in DB.query_usage(hosts=["k2"])], ["A.txt", "B.txt"])


class HostCpuTest(Tmp, SmallTest):
    def test_host_cpu_and_hourly(self):
        """#208：项目快照 hosts[].cpu 优先复用新鲜 worker 的 cpu_used/cpu_quota/nproc/press.thr/throttle，
        无配额按可用核数换算并封顶 100%，worker 过期回退探针 cgroup 差分；_long_term 同步记 cpu_hourly。"""
        t = 1_800_000_000.0 // 3600 * 3600 + 1800
        cfg = {"id": "p", "interval": 120, "history_hours": 24, "hosts": [
            {"id": "h1", "label": "H1", "ssh": None, "returned": None, "mounts": [], "checks": []},
            {"id": "h2", "label": "H2", "ssh": None, "returned": None, "mounts": [], "checks": []},
            {"id": "h3", "label": "H3", "ssh": None, "returned": None, "mounts": [], "checks": []},
        ]}
        probes = {
            "h1": ({"t": t, "gpu": [], "cgroup": {"cpu_usage_ns": 200 * 10**9, "cpu_quota": 17.0}, "loadavg": [12.0, 10.0, 8.0]}, None),
            "h2": ({"t": t, "gpu": [], "cgroup": {"cpu_usage_ns": 50 * 10**9, "cpu_quota": 64.0}, "loadavg": [2.0, 2.0, 2.0]}, None),
            "h3": ({"t": t, "gpu": [], "cgroup": {"cpu_usage_ns": 600 * 10**9, "cpu_quota": 4.0}, "loadavg": [5.0, 4.0, 3.0]}, None),
        }
        glob = {"hosts": [
            {"id": "h1", "worker_up": True, "status": {"info": {"cpu_used": 12.4, "cpu_quota": 17.0, "nproc": 144, "press": {"thr": 31.2}},
                                                        "throttle": {"for": 620, "alert": True, "thr": 31.2}}},
            {"id": "h2", "worker_up": True, "status": {"info": {"cpu_used": 16.0, "cpu_quota": None, "nproc": 64, "press": {"thr": 0.0}}}},
            {"id": "h3", "worker_up": False, "status": {"info": {"cpu_used": 99.0, "cpu_quota": 4.0, "nproc": 32}}},
        ]}
        snap, state, hist = {"hosts": [], "alerts": []}, {}, [
            {"t": t - 100, "host": "h3", "ok": True, "cpu_ns": 100 * 10**9, "cpu_pct": 25.0}
        ]
        C._hosts(cfg, probes, False, glob, snap, state, hist, self.d, t)
        by = {h["id"]: h for h in snap["hosts"]}
        self.assertEqual(by["h1"]["cpu"], {"used": 12.4, "quota": 17.0, "cpus": 144, "pct": 72.9, "thr": 31.2,
                                           "throttled": True, "throttle_alert": True, "throttle_for": 620})
        self.assertEqual(by["h1"]["cpu_pct"], 72.9)
        self.assertEqual(by["h2"]["cpu"], {"used": 16.0, "quota": None, "cpus": 64, "pct": 25.0, "thr": 0.0})
        # h3 worker 过期：回退探针差分 (600-100)/100 = 5 核 / 4 配额 = 125% → 封顶 100.0%
        self.assertEqual(by["h3"]["cpu"], {"used": 5.0, "quota": 4.0, "cpus": None, "pct": 100.0})
        self.assertEqual(by["h3"]["cpu_pct"], 100.0)
        C._long_term(state, snap, hist, cfg, t)
        self.assertEqual(snap["cpu_hourly"]["h1"], [[t - 1800, 72.9]])
        self.assertEqual(snap["cpu_hourly"]["h2"], [[t - 1800, 25.0]])
        self.assertEqual(snap["cpu_hourly"]["h3"], [[t - 1800, 62.5]])   # (25.0 + 100.0) / 2
        # 升级旧 state（已有 spans 缺 cpu_h）时从 hist 回填
        old_state = {"spans": [[t - 100, t - 100]], "util_h": {}}
        C._long_term(old_state, snap, hist, cfg, t)
        self.assertEqual(snap["cpu_hourly"]["h3"], [[t - 1800, 62.5]])
        # 工作台上一轮 lan_off 或主机已判 down 时，即使 worker_up 为真也必须经 fleet.worker_fresh 排除，回退本轮探针差分
        prev_h4 = {"t": t - 100, "host": "h4", "ok": True, "cpu_ns": 100 * 10**9}
        cg_h4 = {"cpu_usage_ns": 200 * 10**9, "cpu_quota": 4.0}   # 1 核 / 4 配额 = 25%
        for bad_w in (
            {"id": "h4", "worker_up": True, "lan_off": True, "status": {"info": {"cpu_used": 4.0, "cpu_quota": 4.0}}},
            {"id": "h4", "worker_up": True, "health": {"state": "down"}, "status": {"info": {"cpu_used": 4.0, "cpu_quota": 4.0}}},
        ):
            self.assertEqual(C._host_cpu(cg_h4, prev_h4, t, bad_w), {"used": 1.0, "quota": 4.0, "cpus": None, "pct": 25.0})


class FleetMineTest(SmallTest):
    def test_from_worker_carries_busy(self):
        """自用主机的样本各卡带 worker 的吃满程度：组内页卡片与抽屉的利用率按它（页面 fUtil、fCardU）。"""
        st = fake_status(info={"gpus": [{"i": 0, "uuid": "GPU-a", "used": 1, "total": 2, "util": 99}]}, gpu_busy={"GPU-a": {"now": 0, "h1": 12.0}})
        self.assertEqual(F.from_worker(st, None)["gpus"][0]["busy"], {"now": 0, "h1": 12.0})


if __name__ == "__main__":
    unittest.main()
