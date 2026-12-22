"""算力池共享清单的积压推演（#671 PR2）：还没认领的行不再只放在积压推演机一台的卡上推，各消费者（池内成员与同共享盘借来的主机）
从本机推演里报容量快照（shared_room：推演口径的快照字段与本机 plan 的记账行，逐行原样），积压推演机拼回快照，经准入核心 place 判放不放得下，
按事件堆逐行推演（backlog_sched 调 pure.event_clock），条件相近时沿用上次位置。只出展示与依赖用的时刻，不驱动挪动。
借来的主机约定归还前跑不完的行不派给它。"""
from __future__ import annotations

import json
import math
import os
import sys
import time
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import Hosts, gate, isolated, release, usage_row  # noqa: E402
from tests.sizes import LargeTest, MediumTest, SmallTest  # noqa: E402
from helpers import UnitBase, wait_until  # noqa: E402
from labmon.state import write_atomic  # noqa: E402

POOL = {"pool": "a100", "claim": [{"pool": "a100", "projects": None}]}
T = 1_000_000.0


def row(name, dur, ngpu=1, vram=10.0, hold=False, deps=(), cut=None, excl=None, cpus=1.0, tag=None, durk=None):
    """backlog_sched 认的一行（job_spec 的样子，资源都按清单写的提示值）。"""
    return {"name": name, "ngpu": 0 if hold else ngpu, "vram": vram, "src": "提示值", "ram": 0.0, "ram_src": "提示值", "excl": excl,
            "cpus": 0 if hold else cpus, "cpu_src": "提示值", "tag": tag, "hold": hold, "dur": dur, "durk": durk,
            "cut": dur and dur * 1.2 if cut is None else cut, "deps": list(deps), "deps_any": [], "gang": None, "cards": float(ngpu)}


def view(*cards, cpu=None, cap=None, jobs=(), cut=None, tags=None, mps=(), mem=None):
    """shared_room（容量快照）：cards 各是 (几分钟后空出, 显存 GiB)：空出之前本机 plan 有一行占满这张卡（None 为不知道何时跑完，0 为空着）；
    cpu 是 labmon 全停时能给的核（cpu_room）、cap 记账上限；jobs 为本机 plan 的另几行 [(几分钟后跑完或 None, 独占, tag)]（不占卡、不记核，开始于现在）；
    mem 为 [room, margin, limit]。"""
    m = lambda x: None if x is None else T + x * 60
    rows = [[T - 60, m(f), "n%d" % i, [i], [g * 1024], 0.0, 0.0, 1, None, None, 0, 0] for i, (f, g) in enumerate(cards) if f != 0]
    rows += [[T - 60, m(t), "o%d" % n, [], [], 0.0, 0.0, 0, e, g, 0, 0] for n, (t, e, g) in enumerate(jobs)]
    return {"cards": [[i, g * 1024, g * 1024, "m" if i in mps else ""] for i, (_, g) in enumerate(cards)], "ng": len(cards),
            "cap": cap, "cpu": cpu, "mem": mem, "tags": tags or {}, "os": None, "jobs": rows,
            **({"cut": [m(cut[0]), cut[1]]} if cut else {})}


class PoolTimelineTest(UnitBase, SmallTest):
    """从积压推演、状态车道与主机快照走到时间线。"""

    def setUp(self):
        super().setUp()
        isolated(self)

    def entries(self, jobs, ids=("a", "b")):
        from labmon import overview as O
        views = {h: view((0, 40), cpu=8) for h in ids}
        spec = {"key": "q", "project": "private", "par": 3, "since": T, "run": [], "hosts": list(ids), "jobs": jobs}
        out, stuck = self.m.backlog_sched(T, [spec], views)
        info = {"project": "private", "shared": "a100", "root": "/secret/path", "queue": "list.txt", "kind": "queue"}
        self.w.info = {"gpus": [{"i": 0, "uuid": "card"}]}
        lanes = self.w.plan_lanes([], out, stuck, {"q": info}, {})
        entries = []
        for hid in ids:
            h = {"id": hid, "ssh": "node", "worker_home": "/data/lab/labmon"}
            st = {"t": T, "info": self.w.info, "shared_pools": ["a100"], "running": [], "external": [], "waiting": [],
                  "shared_lists": [{"pool": "a100", "fc": hid == ids[-1], "root": info["root"], "jobs": info["queue"]}],
                  "plan": {"t": T, "lanes": lanes}}
            e = O._host_entry(h, {"status": st, "clock": T}, None, False, None, self.d, T, pool_map={})
            O._annotate(e, h, [], {}, {}, T)
            entries.append(e)
        return entries

    def test_shared_cpu_and_unassigned_gpu(self):
        from labmon import overview as O
        for ids in (("a",), ("a", "b")):
            hs = self.entries([row("secret", 10), row("cpu", 5, ngpu=0, vram=0)], ids)
            occ = O.occupancy(hs, [], T)
            self.assertNotIn("pool:a100", occ)
            jobs = {x["name"]: x for x in hs[0]["status"]["plan"]["lanes"][0]["jobs"]}
            self.assertEqual(jobs["secret"]["gpus"], [0])
            self.assertEqual(jobs["cpu"]["gpus"], [])
            placed = {(hid, r["n"], tuple(r["g"])) for hid in ids for r in occ[hid] if r.get("pool_plan")}
            self.assertEqual(placed, {(jobs["secret"]["host"], "secret", (0,)), (jobs["cpu"]["host"], "cpu", ())})

    def test_slots_and_missing_target(self):
        from labmon import overview as O
        hs = self.entries([row("one", 10), row("two", 10)])
        for h in hs:
            jobs = h["status"]["plan"]["lanes"][0]["jobs"]
            jobs[0].update(host="b", gpus=[0])
            jobs[1].pop("host", None)
        occ = O.occupancy(hs, [], T)
        self.assertEqual([(r["n"], r["g"]) for r in occ["b"]], [("one", [0])])
        self.assertEqual([r["n"] for r in occ["pool:a100"]], ["two"])
        self.assertFalse(occ["a"])
        self.assertFalse(any(O.occupancy(hs, [], T, skip="other", cpu=True).values()))

    def test_single_host_cards_and_unknown_count(self):
        from labmon import overview as O
        hs = self.entries([row("placed", 10), row("unknown", 10)], ("a",))
        jobs = hs[0]["status"]["plan"]["lanes"][0]["jobs"]
        jobs[1]["gpus"] = []
        jobs[1].pop("gpu_n")
        occ = O.occupancy(hs, [], T)
        self.assertEqual([(r["n"], r["g"]) for r in occ["a"]], [("placed", [0])])
        self.assertEqual([r["n"] for r in occ["pool:a100"]], ["unknown"])
        self.assertNotIn("gpu_n", occ["pool:a100"][0])

    def test_active_claim_and_missing_end(self):
        from labmon import overview as O
        hs = self.entries([row("claimed", 10), row("unknown", None)])
        hs[1]["status"]["running"].append({"name": "claimed", "project": "private", "root": "/secret/path",
                                            "queue": "list.txt", "gpus": ["card"], "t0": T})
        occ = O.occupancy(hs, [], T)
        self.assertEqual([(r["n"], r["st"]) for rows in occ.values() for r in rows], [("claimed", "run")])

    def test_bounded_earliest_intervals(self):
        # #1253：timeline_plan 取消 120 条硬上限，全量有序投影全部有效推演时段（含 250+ 短任务之后的晚开跑多卡任务）
        from labmon import overview as O
        hs = self.entries([row("seed", 10)])
        lane = hs[0]["status"]["plan"]["lanes"][0]
        seed = lane["jobs"][0]
        lane["jobs"] = [dict(seed, name=f"job_{i}", t0=T + i, t1=T + i + 600) for i in reversed(range(3000))]
        occ = O.occupancy(hs, [], T)
        self.assertEqual([r["n"] for r in occ[seed["host"]]], [f"job_{i}" for i in range(3000)])
        for j in lane["jobs"]:
            j["gpus"] = []
        occ_fb = O.occupancy(hs, [], T)
        self.assertEqual([r["n"] for r in occ_fb["pool:a100"]], [f"job_{i}" for i in range(3000)])

    def test_des_multi_gpu_cpu_and_cross_host_card_index(self):
        # 推演机 a 仅 1 卡，目标机 b 有 3 卡（卡 0 忙，卡 1/2 空）：单卡/多卡/纯 CPU/占位任务输出目标机物理卡号且不污染推演机 a
        from labmon import overview as O
        views = {"a": view((60, 40), cpu=8), "b": view((60, 40), (0, 40), (0, 40), cpu=8)}
        jobs_in = [row("two_g", 20, ngpu=2, vram=30.0), row("one_g", 15, ngpu=1, vram=30.0),
                   row("pure_cpu", 10, ngpu=0, vram=0.0), row("hold_slot", 10, hold=True)]
        spec = {"key": "q", "project": "private", "par": 4, "since": T, "run": [], "hosts": ["a", "b"], "jobs": jobs_in}
        out, stuck = self.m.backlog_sched(T, [spec], views)
        self.assertEqual(stuck, {})
        self.w.info = {"gpus": [{"i": 0, "uuid": "card-a0"}]}
        local_run = [{"key": "loc", "name": "local_r", "t0": T - 60, "t1": T + 300, "gpus": ["card-a0"]}]
        info = {"q": {"project": "private", "shared": "a100", "root": "/p", "queue": "s.txt", "kind": "queue"},
                "loc": {"project": "private", "root": "/p", "queue": "l.txt", "kind": "queue"}}
        lanes = self.w.plan_lanes(local_run, out, stuck, info, {})
        by_n = {j["name"]: j for ln in lanes if ln.get("shared") for j in ln["jobs"]}
        loc_j = next(j for ln in lanes if not ln.get("shared") for j in ln["jobs"])
        self.assertEqual(loc_j["gpus"], [0])
        self.assertEqual((by_n["two_g"]["host"], by_n["two_g"]["gpus"]), ("b", [1, 2]))
        self.assertEqual((by_n["one_g"]["host"], by_n["one_g"]["gpus"]), ("b", [1]))
        self.assertEqual(by_n["pure_cpu"]["gpus"], [])
        self.assertEqual(by_n["hold_slot"]["gpus"], [])
        host_infos = {"a": {"gpus": [{"i": 0, "uuid": "card-a0"}]},
                      "b": {"gpus": [{"i": i, "uuid": f"card-b{i}"} for i in range(3)]}}
        entries = []
        for hid in ("a", "b"):
            h = {"id": hid, "ssh": "node", "worker_home": "/data/lab/labmon"}
            st = {"t": T, "info": host_infos[hid], "shared_pools": ["a100"], "running": [], "external": [], "waiting": [],
                  "shared_lists": [{"pool": "a100", "fc": hid == "a", "root": "/p", "jobs": "s.txt"}],
                  "plan": {"t": T, "lanes": lanes if hid == "a" else []}}
            e = O._host_entry(h, {"status": st, "clock": T}, None, False, None, self.d, T, pool_map={})
            O._annotate(e, h, [], {}, {}, T)
            entries.append(e)
        occ = O.occupancy(entries, [], T)
        self.assertNotIn("pool:a100", occ)
        self.assertEqual({(r["n"], tuple(r["g"])) for r in occ["b"] if r.get("pool_plan")},
                         {("two_g", (1, 2)), ("one_g", (1,))} | ({("pure_cpu", ())} if by_n["pure_cpu"]["host"] == "b" else set()))
        self.assertFalse(any(r["n"] in ("two_g", "one_g", "hold_slot") for r in occ["a"]))

    def test_fluid_pool_backlog_emits_physical_gpus_to_occupancy(self):
        # 流体推演（含已完成 di 与 cut 里程碑交接 bi）输出目标机真实物理卡号，经 occupancy 全部直落目标机物理卡行
        from labmon import overview as O
        views = {"a": view((0, 40), (0, 40), cpu=8), "b": view((0, 40), (0, 40), (0, 40), cpu=8, cut=(300, True))}
        jobs_in = [row(f"f{i}", 15.0, ngpu=1, vram=30.0) for i in range(360)]
        spec = {"key": "qf", "project": "private", "par": 12, "since": T, "run": [], "hosts": ["a", "b"], "jobs": jobs_in}
        out, stuck = self.m.backlog_sched(T, [spec], views)
        self.assertEqual((stuck, len(out)), ({}, 360))
        self.assertTrue(all(len(e["gpus"]) == 1 and type(e["gpus"][0]) is int for e in out))
        self.assertTrue(any(e["host"] == "b" and e["gpus"] == [2] for e in out))
        self.w.info = {"gpus": [{"i": i, "uuid": f"a-{i}"} for i in range(2)]}
        info = {"qf": {"project": "private", "shared": "a100", "root": "/p", "queue": "f.txt", "kind": "queue"}}
        lanes = self.w.plan_lanes([], out, stuck, info, {})
        self.assertTrue(all(len(j["gpus"]) == 1 and type(j["gpus"][0]) is int for j in lanes[0]["jobs"]))
        host_infos = {"a": self.w.info, "b": {"gpus": [{"i": i, "uuid": f"b-{i}"} for i in range(3)]}}
        entries = []
        for hid in ("a", "b"):
            h = {"id": hid, "ssh": "node", "worker_home": "/data/lab/labmon"}
            st = {"t": T, "info": host_infos[hid], "shared_pools": ["a100"], "running": [], "external": [], "waiting": [],
                  "shared_lists": [{"pool": "a100", "fc": hid == "a", "root": "/p", "jobs": "f.txt"}],
                  "plan": {"t": T, "lanes": lanes if hid == "a" else []}}
            e = O._host_entry(h, {"status": st, "clock": T}, None, False, None, self.d, T, pool_map={})
            O._annotate(e, h, [], {}, {}, T)
            entries.append(e)
        occ = O.occupancy(entries, [], T)
        self.assertNotIn("pool:a100", occ)
        self.assertTrue(any(r.get("pool_plan") and r["g"] == [2] for r in occ["b"]))

    def test_no_eta_preserves_stuck(self):
        from labmon import overview as O
        hs = self.entries([row("too_big", 10, ngpu=4)])
        self.assertFalse(any(O.occupancy(hs, [], T).values()))
        self.assertTrue(hs[0]["status"]["plan"]["lanes"][0]["stuck"])


class BackfillBoundaryTest(UnitBase, SmallTest):
    def _barrier(self, ng, delta=0, extra=0):
        now, dur = 1_700_000_000.0, 10.007
        limit = now + dur * self.m.DUR_MARGIN * 60
        self.assertEqual(now + ((now + dur * 60) - now) * self.m.DUR_MARGIN - limit, 2 ** -22)
        room = view(*[(1, 40)] * ng, cpu=32)
        for job in room["jobs"]:
            job[:2] = [now - 60, limit + delta]

        def lane(key, age, jobs):
            return dict(key=key, project=key, par=1, since=now - age, run=[], hosts=["h"], jobs=jobs)

        queues = [lane("a", 3600, [row("head", 5, ngpu=ng, excl="gpu")]),
                  lane("b", 600, [row("cpu", dur, ngpu=0, vram=0)])]
        if extra:
            queues.extend(lane(k, 60, [row("j%d" % i, 2) for i in range(start, extra, 2)])
                          for start, k in enumerate(("c", "d")))
        place = self.m._RoomHost.place
        calls = []

        def bounded(host, x, t, *args, **kw):
            if x["name"] == "cpu" and t == now:
                calls.append(t)
                self.assertLessEqual(len(calls), 1, "纯 CPU 原地重复选卡")
            return place(host, x, t, *args, **kw)

        with mock.patch.object(self.m._RoomHost, "place", bounded):
            out, stuck = self.m.backlog_sched(now, queues, {"h": room}, use={"b": 5, "c": 8, "d": 9})
        self.assertEqual((len(out), stuck), (extra + 2, {}))
        starts = {e["name"]: e["t0"] for e in out}
        self.assertEqual(starts["head"], limit + delta)
        if delta < 0:
            self.assertGreaterEqual(starts["cpu"], limit + delta)
        else:
            self.assertEqual(starts["cpu"], now)

    def test_cpu_rounding_at_barrier(self):
        self._barrier(1)

    def test_four_cards_49_jobs_around_barrier(self):
        for delta in (-1, 0, 1):
            with self.subTest(delta=delta):
                self._barrier(4, delta, extra=47)

    def test_gpu_retries_on_smaller_set_with_original_minutes(self):
        # 第 0 卡余量最大但已在拼卡，换到第 1 卡才能按原估时恰好压线。
        now, dur = 1_700_000_000.0, 10.007
        room = view((1, 80), (0, 40))
        room["jobs"][0][:2] = [now - 60, now + 1800]
        room["jobs"][0][4] = [10240]
        host = self.m._RoomHost(room)
        x = dict(row("a", dur, durk=lambda k: {"min": dur if k == 1 else 30}), key="a", project="p", allowed=None)
        with mock.patch.object(self.m.sched, "place", wraps=self.m.sched.place) as place:
            _, cards, end = host.place(x, now, bar_u=now + dur * self.m.DUR_MARGIN * 60)
        self.assertEqual([c.args[0]["allowed"] for c in place.call_args_list], [None, [1]])
        self.assertEqual(([c["i"] for c in cards], end), ([1], now + dur * 60))

    def test_repeated_gpu_does_not_retry_without_progress(self):
        # 第一次排除 0 后只余 1。若底层再次给出 0，必须拒绝，不能再调用第三次。
        host = self.m._RoomHost(view((0, 40), (0, 40)))
        x = dict(row("a", 2), key="a", project="p", allowed=None)
        result = ([host.S["cards"][0]], None, False)
        with mock.patch.object(self.m.sched, "place", side_effect=[result, result]) as place:
            self.assertIsNone(host.place(x, T, bar_u=T + 60))
        self.assertEqual(host.code, "bar_ps")
        self.assertEqual([c.args[0]["allowed"] for c in place.call_args_list], [None, [1]])

    def test_nonfinite_duration_and_adjusted_duration(self):
        host = self.m._RoomHost(view((None, 40), cut=(60, True)))
        x = dict(row("a", 2), key="a", project="p", allowed=None)
        for bad in (math.nan, math.inf, -math.inf):
            with self.subTest(bad=bad), mock.patch.object(host, "at", side_effect=AssertionError):
                self.assertIsNone(host.place(dict(x, dur=bad), T))
                self.assertIsNone(host.ready_at(dict(x, dur=bad), T, T + 600))
            with mock.patch.object(self.m.forecast, "_dur_cut_on", side_effect=[(bad, 2)]):
                self.assertIsNone(host.ready_at(x, T, T + 600))
            free = self.m._RoomHost(view((0, 40)))
            with mock.patch.object(self.m.forecast, "_dur_cut_on", side_effect=[(bad, 2)]):
                self.assertIsNone(free.place(x, T))

    def test_huge_private_window_keeps_folded_tail(self):
        n = 10 ** 8
        priv = [{"p": "p", "par": n, "j": [[n, 1, 8, 1, 1, None, None, 30, 36, ""]]}]
        runner = self.m.forecast._BacklogRunner(T, [], {"h": dict(view((0, 40)), priv=priv, nrun=0)})
        state, = runner.st
        with mock.patch.object(self.m.forecast, "spec_key", side_effect=range(self.m.PAR_MAX)):
            runner._refill_priv(state, n)
        self.assertEqual(len(state["left"]), self.m.PAR_MAX)
        self.assertEqual(state["chunks"][0][0], n - self.m.PAR_MAX)


class ForecastStickyTest(UnitBase, SmallTest):
    """用发布后的物理卡号和诊断口径比较两轮共享推演。"""

    def plan(self, views, prev=None, count=1, par=8):
        lane = dict(key="queue-a", project="proj-a", since=T, par=par, hosts=list(views),
                    jobs=[row("job-%d" % i, 10, vram=36, excl="gpu") for i in range(count)])
        out, stuck = self.m.backlog_sched(T, [lane], views, prev_place=prev)
        self.assertEqual(stuck, {})
        self.w.info = {"gpus": []}
        info = {"queue-a": dict(project="proj-a", shared="pool-a")}
        return dict(t=T, lanes=self.w.plan_lanes([], out, stuck, info, {}))

    def test_release_jitter(self):
        fc = self.m.forecast
        for split in (False, True):
            def rooms(delay):
                a, b = (10 + delay / 60, 40), (10, 40)
                return {"host-a": view(a), "host-b": view(b)} if split else {"host-a": view(a, b)}

            for par in (8, 2):
                with self.subTest(split=split, par=par):
                    old = self.plan(rooms(0), count=83, par=par)
                    if par == 8:
                        cold = self.plan(rooms(1), count=83, par=par)
                        drift = fc._plan_drift(old, cold, "host-a")
                        self.assertEqual(drift["moved_host" if split else "moved_gpu"], 83)
                    new = self.plan(rooms(1), fc._prev_place(old, T), count=83, par=par)
                    drift = fc._plan_drift(old, new, "host-a")
                    self.assertEqual((drift["common_jobs"], drift["moved_host"], drift["moved_gpu"]), (83, 0, 0))
                    before, after = dict(fc._future_jobs(old)), dict(fc._future_jobs(new))
                    self.assertLessEqual(max(abs(j["t0"] - before[k]["t0"]) for k, j in after.items()), 1)
                    self.assertLessEqual(max(j["t1"] for j in after.values()) - max(j["t1"] for j in before.values()), 1)
                    self.assertGreaterEqual(after["proj-a", "job-0"]["t0"], T + 601)

    def test_same_host_previous_card_must_not_double_duration(self):
        lane = dict(key="queue-a", project="proj-a", hosts=["host-a"], since=T,
                    jobs=[row("job-a", 10, durk=lambda k: {"min": 10 * k})])
        room = view((0, 40), (60, 40))
        room["jobs"][0][4] = [1]
        ref = {("proj-a", "job-a"): ("host-a", (1,), T)}
        for prev in (None, ref):
            out, stuck = self.m.backlog_sched(T, [lane], {"host-a": room}, prev_place=prev)
            self.assertFalse(stuck)
            job, = out
            self.assertEqual((job["gpus"], job["t0"], job["t1"]), ([0], T, T + 600))

    def test_wait_for_previous_card_despite_free_sibling(self):
        def rooms(a, b):
            return {"host-a": view((a / 60, 40), (30, 40)), "host-b": view((b / 60, 40), (10, 40))}

        old = self.plan(rooms(601, 600))
        ref = self.m.forecast._prev_place(old, T)
        self.assertEqual(ref["proj-a", "job-0"], ("host-b", (0,), T + 600))
        for prev, host, delay in ((None, "host-a", 600), (ref, "host-b", 601)):
            job, = self.plan(rooms(600, 601), prev)["lanes"][0]["jobs"]
            self.assertEqual((job["host"], job["gpus"], job["t0"]), (host, [0], T + delay))

    def test_window_and_ineligible_host(self):
        ref = {("proj-a", "job-0"): ("host-b", (0,), T)}
        for old in (view((10, 40)), view((0, 20)), view((0, 40), cut=(5, True)),
                    view((0, 40), (0, 40)), view((0, 40), cpu=0, cap=8), None):
            plan = self.plan({"host-a": view((0, 40)), "host-b": old}, ref)
            job, = plan["lanes"][0]["jobs"]
            self.assertEqual((job["host"], job["t0"]), ("host-a", T))
        for start, delay, host in ((0, 30, "host-b"), (0, 31, "host-a"), (3600, 90, "host-b"), (3600, 91, "host-a")):
            rooms = {"host-a": view((start / 60, 40)), "host-b": view(((start + delay) / 60, 40))}
            plan = self.plan(rooms, {("proj-a", "job-0"): ("host-b", (0,), T + start)})
            job, = plan["lanes"][0]["jobs"]
            self.assertEqual((job["host"], job["t0"]), (host, T + start + (delay if host == "host-b" else 0)))

    def test_fresh_host_tie_and_expired_plan(self):
        fc = self.m.forecast
        old = self.plan({"host-b": view((10, 40))})
        rooms = {"host-b": view((10, 40)), "host-a": view((10, 40))}
        for age, expected in ((0, "host-b"), (2 * self.m.FORECAST_EVERY + 1, "host-a")):
            ref = fc._prev_place(dict(old, t=T - age), T)
            plan = self.plan(rooms, ref)
            self.assertEqual(plan["lanes"][0]["jobs"][0]["host"], expected)
        # 同秒能放下，但原机上拼卡耗时加倍，不能继续沿用。
        lane = dict(key="queue-a", project="proj-a", hosts=list(rooms), since=T,
                    jobs=[row("job-0", 10, deps=["job-x"], durk=lambda k: dict(min=10 * k, cut=12 * k))])
        rooms["host-b"] = view((20, 40))
        rooms["host-b"]["jobs"][0][4] = [1024]
        out, _ = self.m.backlog_sched(T, [lane], rooms, prev_place=fc._prev_place(old, T),
                                      ends={("proj-a", "job-x"): T + 600})
        self.assertEqual((out[0]["host"], out[0]["t0"]), ("host-a", T + 600))

    def test_card_pair_and_private_identity(self):
        fc = self.m.forecast
        lane = dict(key="queue-a", project="proj-a", hosts=["host-a"], since=T, jobs=[row("job-a", 10, ngpu=2)])
        rooms = {"host-a": view(*[(0, 40)] * 4)}
        for indices, expected in (((2, 3), [2, 3]), ((1, 2), [0, 1]), ((2, 4), [0, 1])):
            ref = {("proj-a", "job-a"): ("host-a", indices, T)}
            out, _ = self.m.backlog_sched(T, [lane], rooms, prev_place=ref)
            self.assertEqual(out[0]["gpus"], expected)
        # 联合推演用本轮私有行原下标找回旧卡。
        old = dict(t=T, lanes=[dict(project="proj-a", jobs=[dict(name="job-a", t0=T, gpus=[2, 3])])])
        rooms["host-a"]["priv"] = fc._pack_priv([lane])
        priv = {}
        self.m.backlog_sched(T, [], rooms, priv_host="host-a", priv_out=priv, prev_place=fc._prev_place(old, T, [lane]))
        self.assertEqual(priv[0, 0]["gpus"], [2, 3])

    def test_removed_host_and_owner_priority(self):
        rooms = {"host-a": view((0, 40)), "host-b": view((0, 40))}
        lane = dict(key="queue-a", project="proj-a", hosts=["host-a"], since=T, jobs=[row("job-a", 10, excl="gpu")])
        # 原机仍有快照，但禁用或排空已将它移出本车道候选。
        ref = {("proj-a", "job-a"): ("host-b", (0,), T)}
        out, _ = self.m.backlog_sched(T, [lane], rooms, prev_place=ref)
        self.assertEqual(out[0]["host"], "host-a")
        owner = dict(lane, key="queue-b", project="proj-b", jobs=[row("job-b", 10, excl="gpu")])
        ref = {("proj-a", "job-a"): ("host-a", (0,), T)}
        pol = dict(self.m.POLICY, owner_projects=["proj-b"])
        out, _ = self.m.backlog_sched(T, [lane, owner], rooms, prev_place=ref, pol=pol)
        self.assertEqual([(j["name"], j["t0"]) for j in out], [("job-b", T), ("job-a", T + 600)])

    def test_fair_share_and_barrier(self):
        rooms = {"host-a": view((0, 40), (1, 40))}
        a = dict(key="queue-a", project="proj-a", hosts=list(rooms), since=T, jobs=[row("job-a", 10, excl="gpu")])
        b = dict(a, key="queue-b", project="proj-b", jobs=[row("job-b", 10, ngpu=2)])
        ref = {("proj-a", "job-a"): ("host-a", (0,), T)}
        out, stuck = self.m.backlog_sched(T, [a, b], rooms, use={"proj-a": 10}, prev_place=ref)
        self.assertEqual(stuck, {})
        self.assertEqual([(j["name"], j["t0"]) for j in out], [("job-b", T + 60), ("job-a", T + 660)])


class BacklogSchedTest(UnitBase, SmallTest):
    """backlog_sched 本身：窗口（全池 par）、各台的容量快照经准入核心 place 判、截止、依赖、几条清单共用一台、排不上的原因。"""

    def sched(self, lists, views, **kw):
        out, stuck = self.m.backlog_sched(T, [dict({"project": "pa", "par": 1, "since": T, "run": [], "hosts": sorted(views)}, **L) for L in lists], views, **kw)
        return {e["name"]: (round((e["t0"] - T) / 60), e["t1"] and round((e["t1"] - T) / 60)) for e in out}, stuck

    def test_earliest_free_host_takes_next_row(self):
        # 两台：a 的卡此刻空着，b 的 30 分钟后空出；一张 40G 的卡放一行 30G 的，par=3。最早空出的领下一行，到这一行跑完再空出来（列表调度）
        got, stuck = self.sched([{"key": "q", "par": 3, "jobs": [row("j%d" % i, 60, vram=30.0) for i in range(1, 6)]}],
                                {"a": view((0, 40)), "b": view((30, 40))})
        self.assertEqual(got, {"j1": (0, 60), "j2": (30, 90), "j3": (60, 120), "j4": (90, 150), "j5": (120, 180)})
        self.assertEqual(stuck, {})

    def test_own_row_waiting_skipped_only_for_its_backlog(self):
        # 本机 plan 的 n0 占着唯一一张卡 60 分钟、标着在等积压的 x2：放 x2 时不算它，放 x3 时照常算（第四次复盘）。
        # 同一类行放不下的缓存要按“不算哪几行”分开：x3 放不下不能连带 x2 也不问（同 spec_key）
        v = view((60, 40))
        v["jobs"][0].append([["pa", "x2"]])
        got, _ = self.sched([{"key": "q", "par": 2, "jobs": [row("x3", 60, vram=30.0), row("x2", 60, vram=30.0)]}], {"a": v})
        self.assertEqual(got, {"x2": (0, 60), "x3": (60, 120)})

    def test_pool_par_counts_rows_claimed_elsewhere(self):
        # 全池 par=2：别处认领着的两行（一行 40 分钟后跑完、一行不知道何时跑完）占着窗口，卡再多也只能等那一行跑完
        got, stuck = self.sched([{"key": "q", "par": 2, "jobs": [row("j3", 60), row("j4", 60)], "run": [("pa", "j1", T + 2400), ("pa", "j2", None)]}],
                                {"a": view((0, 40), (0, 40)), "b": view((0, 40), (0, 40))})
        self.assertEqual(got, {"j3": (40, 100), "j4": (100, 160)})
        got, stuck = self.sched([{"key": "q", "par": 1, "jobs": [row("j3", 60)], "run": [("pa", "j2", None)]}], {"a": view((0, 40))})
        self.assertEqual(got, {})
        self.assertIn("不知道何时跑完", stuck["q"])

    def test_cut_host_gets_only_rows_that_fit(self):
        # b 是借来的主机，约定 100 分钟后归还：60 分钟的行（截止前的准入按 72 分钟）此刻派得给它，60 分钟后它的卡再空出时就不派了；
        # 2 小时的行一开始就不派给它；a 照常（place 的截止判断，同真放行的 override_hit）
        L = {"key": "q", "par": 3, "jobs": [row("long", 120, vram=30.0), row("j1", 60, vram=30.0), row("j2", 60, vram=30.0), row("j3", 60, vram=30.0)]}
        got, _ = self.sched([L], {"a": view((0, 40)), "b": view((0, 40), cut=(100, True))})
        self.assertEqual(got, {"long": (0, 120), "j1": (0, 60), "j2": (120, 180), "j3": (180, 240)})
        got, _ = self.sched([L], {"a": view((0, 40)), "b": view((0, 40))})               # 没有截止时 b 接着领
        self.assertEqual(got, {"long": (0, 120), "j1": (0, 60), "j2": (60, 120), "j3": (120, 180)})
        L["jobs"] = [row("u", None), row("j1", 60)]                                       # 截止前没估时的不放（续租）
        got, _ = self.sched([L], {"b": view((0, 40), cut=(100, False))})
        self.assertEqual(got, {"j1": (0, 60)})

    def test_deps_and_holds(self):
        # j2 after=j1（同一条清单）：j1 排上后 j2 等它跑完；占位任务 h 不占资源，依赖满足就放行；等的跑失败了的排不上
        got, stuck = self.sched([{"key": "q", "par": 3, "jobs": [row("j1", 60, vram=30.0), row("j2", 30, vram=30.0, deps=["j1"]),
                                                                  row("h", None, hold=True, deps=["j2"]), row("j3", 30, vram=30.0)]}],
                                {"a": view((0, 40), (0, 40))})
        self.assertEqual(got, {"j1": (0, 60), "j2": (60, 90), "h": (90, 90), "j3": (60, 90)})   # 等依赖的行占着窗口（同 simulate 与认领）
        od = {}
        got, stuck = self.sched([{"key": "q", "jobs": [row("j2", 30, deps=["x"])]}], {"a": view((0, 40))}, dead={("pa", "x")}, on_dep=od)
        self.assertEqual(got, {})
        self.assertIn("j2 等的 x", stuck["q"])
        self.assertEqual(od, {"q": "j2"})

    def test_lists_share_a_host_round_robin(self):
        # 两条清单都领 a 的两张卡：同一时刻轮流各领一行（不让先等的一条领光），一条占着的卡另一条要等它跑完
        got, _ = self.sched([{"key": "q1", "par": 2, "jobs": [row("x1", 60, vram=30.0), row("x2", 60, vram=30.0)]},
                             {"key": "q2", "project": "pb", "par": 2, "since": T + 1, "jobs": [row("y1", 60, vram=30.0), row("y2", 60, vram=30.0)]}],
                            {"a": view((0, 40), (0, 40))})
        self.assertEqual(got, {"x1": (0, 60), "y1": (0, 60), "x2": (60, 120), "y2": (60, 120)})

    def test_lists_share_card_by_vram(self):
        # Codex 复审 P2：几条清单在同一张卡上的行按 place 的显存记账（card_free 扣、card_need 要）：25G 与 20G 的两行一张 40G 的卡放不下，一前一后；
        # 10G 与 20G 的放得下，一起跑
        got, _ = self.sched([{"key": "q1", "jobs": [row("a1", 60, vram=25.0)]}, {"key": "q2", "since": T + 1, "jobs": [row("b1", 60, vram=20.0)]}],
                            {"a": view((0, 40))})
        self.assertEqual(got, {"a1": (0, 60), "b1": (60, 120)})
        got, _ = self.sched([{"key": "q1", "jobs": [row("a1", 60, vram=10.0)]}, {"key": "q2", "since": T + 1, "jobs": [row("b1", 60, vram=20.0)]}],
                            {"a": view((0, 40))})
        self.assertEqual(got, {"a1": (0, 60), "b1": (0, 60)})

    def test_excl_host_row_holds_whole_host(self):
        # Codex 复审 P2 / #921：整机独占的行在最优单机预约排空（xhost_wait；本机 plan 的行逐行在快照里），
        # 无法在腾空前完工的长任务（y1/y2 各 30m）不得插队拖延 x，已知估时短任务（s1 10m×1.2<=20m）可合法回填，
        # 跑着时这台不接别的（xhost_run），别的行去别的台
        got, _ = self.sched([{"key": "q1", "jobs": [row("x", 60, excl="host")]}, {"key": "q2", "since": T + 1, "par": 2, "jobs": [row("y1", 30), row("y2", 30)]}],
                            {"a": view((0, 40), (0, 40), jobs=[(20, None, None)])})
        self.assertEqual(got, {"x": (20, 80), "y1": (80, 110), "y2": (80, 110)})
        got_bf, _ = self.sched([{"key": "q1", "jobs": [row("x", 60, excl="host")]}, {"key": "q2", "since": T + 1, "par": 2, "jobs": [row("s1", 10), row("y2", 30)]}],
                               {"a": view((0, 40), (0, 40), jobs=[(20, None, None)])})
        self.assertEqual(got_bf, {"s1": (0, 10), "x": (20, 80), "y2": (80, 110)})
        got, _ = self.sched([{"key": "q1", "jobs": [row("x", 60, excl="host")]}, {"key": "q2", "since": T + 1, "jobs": [row("y1", 30)]}],
                            {"a": view((0, 40), (0, 40)), "b": view((10, 40))})
        self.assertEqual(got, {"x": (0, 60), "y1": (10, 40)})                         # a 被整机独占着：y1 等 b 空出

    def test_duration_by_rows_on_card(self):
        # Codex 复审 P2 / #920 P1：同刻同卡拼入 s1/s2（k=2）经 PS 剩余工作量模型对称减速，均在 60m 完工
        dk = lambda k: {"min": 30 * k}
        got, _ = self.sched([{"key": "q", "par": 2, "jobs": [row("s1", 30, durk=dk), row("s2", 30, durk=dk)]}], {"a": view((0, 40))})
        self.assertEqual(got, {"s1": (0, 60), "s2": (0, 60)})

    def test_mps_card_and_tag_limit(self):
        # MPS 卡上有任务时不再放（place 的 mps_busy）；tag 上限把这台本机 plan 里还没跑完的同 tag 行一起算（快照的 jobs）
        got, _ = self.sched([{"key": "q", "par": 2, "jobs": [row("m1", 30), row("m2", 30)]}], {"a": view((0, 40), mps=(0,))})
        self.assertEqual(got, {"m1": (0, 30), "m2": (30, 60)})
        got, _ = self.sched([{"key": "q", "par": 2, "jobs": [row("t1", 30, tag="io"), row("t2", 30, tag="io")]}],
                            {"a": view((0, 40), jobs=[(20, None, "io")], tags={"io": 1})})
        self.assertEqual(got, {"t1": (20, 50), "t2": (50, 80)})

    def test_multi_gpu_row_and_unknown_duration(self):
        # 要 2 张卡的行要同一台上两张不同的卡（place 选卡）：a 只有一张、b 第二张 10 分钟后空出；时长不明的行排上后一直占着它的卡与窗口，后面的写原因
        got, stuck = self.sched([{"key": "q", "par": 2, "jobs": [row("g2", 60, ngpu=2), row("j1", 30)]}], {"a": view((0, 80)), "b": view((0, 80), (10, 80))})
        self.assertEqual(got, {"g2": (10, 70), "j1": (0, 30)})
        got, stuck = self.sched([{"key": "q", "jobs": [row("u", None), row("j1", 30)]}], {"a": view((0, 40), (0, 40))})
        self.assertEqual(got, {"u": (0, None)})
        self.assertIn("前面的 u 不知道要跑多久", stuck["q"])

    def test_excl_gpu_row_takes_whole_card(self):
        # GPU 独占的行占着整张卡：别的清单放得下两行的那张卡上，它跑着时也不给别人
        got, _ = self.sched([{"key": "q1", "jobs": [row("x", 60, excl="gpu")]}, {"key": "q2", "project": "pb", "since": T + 1, "jobs": [row("y", 30)]}],
                            {"a": view((0, 40))})
        self.assertEqual(got, {"x": (0, 60), "y": (60, 90)})

    def test_cpu_rows_follow_cpu_accounting(self):
        # 纯 CPU 的行按 CPU 记账（place 的 cpu_free_for 扣本机 plan 的行与积压排上的）：8 核、本机一行记 4 核跑到 60 分钟，每行 4 核
        v = view(cpu=8.0, cap=8.0)
        v["jobs"].append([T - 60, T + 3600, "n", [], [], 0.0, 4.0, 0, None, None, 0, 0])
        got, _ = self.sched([{"key": "q", "par": 3, "jobs": [row("c%d" % i, 90, ngpu=0, cpus=4.0) for i in range(1, 4)]}], {"a": v})
        self.assertEqual(got, {"c1": (0, 90), "c2": (60, 150), "c3": (90, 180)})

    def test_backfill_before_local_row_starts(self):
        # 本机 plan 里还没开跑的行同样占着：积压的一行跑的那段与它重叠就看它（同 Slurm 回填，插空的不挡已排的行开跑）。
        # 本机一行 60 分钟后开跑、要整张 40G 卡跑 60 分钟：30 分钟的积压此刻放得下（30 分钟前跑完），90 分钟的要等它跑完（120）
        v = view((0, 40))
        v["jobs"].append([T + 3600, T + 7200, "n", [0], [40960], 0.0, 0.0, 1, None, None, 0, 0])
        got, _ = self.sched([{"key": "q", "jobs": [row("short", 30, vram=30.0)]}], {"a": v})
        self.assertEqual(got, {"short": (0, 30)})
        got, _ = self.sched([{"key": "q", "jobs": [row("long", 90, vram=30.0)]}], {"a": v})
        self.assertEqual(got, {"long": (120, 210)})
        dk = lambda k: {"min": 50 * k}       # 本机一行 40 分钟后在同卡开跑（10G）：前 40 分钟独跑完 80%，余 10 分钟同卡 2x 耗时 20 分钟，PS 于 60 分钟完工
        v = view((0, 40))
        v["jobs"].append([T + 2400, T + 7200, "n", [0], [10240], 0.0, 0.0, 1, None, None, 0, 0])
        got, _ = self.sched([{"key": "q", "jobs": [row("k", 50, vram=10.0, durk=dk)]}], {"a": v})
        self.assertEqual(got, {"k": (0, 60)})

    def test_gang_rows_not_scheduled(self):
        # Codex 审查 P2：成组的行（交给算力池的清单本来不收 gang=）不当普通行排出时刻，占着窗口、写原因、记 on_dep
        od = {}
        got, stuck = self.sched([{"key": "q", "jobs": [dict(row("g1", 60), gang="G"), row("j2", 60)]}], {"a": view((0, 40))}, on_dep=od)
        self.assertEqual(got, {})
        self.assertIn("成组 G", stuck["q"])
        self.assertEqual(od, {"q": "g1"})

    def test_nofit_cache_key_follows_job_spec(self):
        # 交接用例 4（Codex 复审 P2）：放不下的缓存键随 job_spec 的字段自动生成，不手列。两行只差 cpu_src：写了 cpus=8 的（提示值，超过配额 4 核）
        # 永远放不下；按历史估的 8 核 place 封顶到全停时能给的 4 核，r1 跑完就放得下。改前缓存键没有 cpu_src，第三行命中第二行的失败，一直排不上
        got, stuck = self.sched([{"key": "q", "par": 3, "jobs": [row("r1", 60), row("r2", 60, cpus=8.0), dict(row("r3", 60, cpus=8.0), cpu_src="历史")]}],
                                {"a": view((0, 40), (0, 40), cpu=4.0, cap=4.0)})
        self.assertEqual(got, {"r1": (0, 60), "r3": (60, 120)})
        self.assertIn("还没轮到", stuck["q"])
        k = self.m.spec_key
        self.assertNotEqual(k(row("r2", 60, cpus=8.0)), k(dict(row("r3", 60, cpus=8.0), cpu_src="历史")))
        self.assertEqual(k(row("x", 60, deps=["a"], durk=len)), k(row("y", 60)))        # 身份、依赖与开跑后的时长函数不进键

    def test_pool_cands(self):
        # 积压推演机按池选（#671 PR2）：候选是读这个池全部项目的（池内成员），取它在本池各条清单（不算收尾的）里最早的 next、有没有一条报 fc；
        # 借来只领个别项目的不当候选（它读不到别的项目的清单，推不了整个池）；成员都不在时退回领着这个池的任一台
        caps = ["shq1", "shq2"]
        sl = lambda *xs: [dict(zip(("pool", "next", "fc", "drain"), x)) for x in xs]
        sts = {"m1": {"shared_pools": ["p"], "shared_scope": {"p": None}, "caps": caps, "shared_lists": sl(("p", T + 60, False, False), ("p", T + 30, False, False), ("q", T, True, False))},
               "m2": {"shared_pools": ["p"], "shared_scope": {"p": None}, "caps": caps, "shared_lists": sl(("p", None, True, False), ("p", T, False, True))},
               "b": {"shared_pools": ["p"], "shared_scope": {"p": ["pa"]}, "caps": caps, "shared_lists": sl(("p", T, False, False))},
               "old": {"shared_pools": ["p"], "shared_scope": {"p": None}, "caps": [], "shared_lists": sl(("p", T, False, False))}}
        self.assertEqual(self.m.pool_cands(sts, "p"), {"m1": (T + 30, False), "m2": (None, True)})
        self.assertEqual(self.m.pool_cands({h: sts[h] for h in ("b", "old")}, "p"), {"b": (T, False)})
        self.assertTrue(self.m.consumes(sts["b"], "p", "pa") and not self.m.consumes(sts["b"], "p", whole=True))

    def test_domain_backlog_host_per_project(self):
        # 域（#671 B4）的积压推演机按 (域, 项目) 各选一台（backlog_group）：候选是领域里这个项目的各台，只看这个项目那几条的 next 与 fc；
        # 池仍按池选一台（键就是池 id）
        caps = ["shq1", "shq2", "dom1"]
        sl = lambda *xs: [dict(zip(("pool", "project", "next", "fc"), x)) for x in xs]
        sts = {"a": {"shared_pools": ["domain"], "shared_scope": {"domain": ["pa", "pb"]}, "caps": caps,
                     "shared_lists": sl(("domain", "pa", T + 60, False), ("domain", "pb", T, True))},
               "b": {"shared_pools": ["domain"], "shared_scope": {"domain": ["pa"]}, "caps": caps, "shared_lists": sl(("domain", "pa", T + 30, False))}}
        self.assertEqual(self.m.pool_cands(sts, "domain", "pa"), {"a": (T + 60, False), "b": (T + 30, False)})
        self.assertEqual(self.m.pool_cands(sts, "domain", "pb"), {"a": (T, True)})
        self.assertEqual((self.m.backlog_group("domain", "pa"), self.m.backlog_group("a100", "pa")), ("domain/pa", "a100"))

    def test_no_views(self):
        got, stuck = self.sched([{"key": "q", "jobs": [row("j1", 30)]}], {})
        self.assertEqual(got, {})
        self.assertIn("都没报能接多少", stuck["q"])
        got, stuck = self.sched([{"key": "q", "jobs": [row("j1", 30, vram=60.0)]}], {"a": view((0, 40))})   # 放不下：原因带上 place 的最后一次
        self.assertIn("还没轮到（最后一次：", stuck["q"])

    def test_shared_room(self):
        # 容量快照：卡按 sim_snapshot 的上限与空闲原样报，不放的卡带标记（停不了的保活 ok、外部占卡暂停放行 u、外部活跃占卡 x、MPS m）；本机 plan 的记账行逐行报（不合并），
        # 已跑完的与不占资源的占位任务不报；CPU、内存、tag、截止原样
        cards = [{"i": i, "uuid": "G%d" % i, "total": 81920.0, "free": 81920.0 - i, "ka": i == 2, "backend": "mps" if i == 3 else None} for i in range(5)]
        S = {"cards": cards, "owner": {"G2"}, "unacct": {"G4"}, "unacct_info": {"G4": {"busy": True}, "G1": {"busy": True}}, "cpu_cap": 16.0, "cpu_room": 15.5, "ngpus": 5, "tags": {"io": 2},
             "room": 100.0, "margin": 8.0, "limit": 120.0, "os": "linux"}
        done = [{"name": "a", "gpus": ["G0"], "vram": {"G0": 10240.0}, "t0": T, "t1": T + 600, "ram": 4.0, "cpu": 2.0, "ngpu": 1, "excl": None, "tag": "io", "hold": False, "use": {}},
                {"name": "b", "project": "pa", "gpus": [], "vram": {}, "t0": T + 600, "t1": None, "ram": 1.0, "cpu": 1.0, "ngpu": 0, "excl": "host", "tag": None, "hold": False, "use": {"cores": 0.0}},
                {"name": "c", "gpus": [], "vram": {}, "t0": T - 600, "t1": T, "ram": 1.0, "cpu": 1.0, "ngpu": 0, "excl": None, "tag": None, "hold": False, "use": {}},
                {"name": "h_hold", "gpus": [], "vram": {}, "t0": T, "t1": None, "ram": 0.0, "cpu": 0.0, "ngpu": 0, "excl": None, "tag": None, "hold": True, "use": {}}]
        v = self.m.shared_room(S, done, T, cut=(T + 7200, False), wait={("pa", "b"): [["pa", "x"]]})   # b 在等积压的 x
        self.assertEqual(v["cards"], [[0, 81920, 81920, ""], [1, 81920, 81919, "x"], [2, 81920, 81918, "ok"], [3, 81920, 81917, "m"], [4, 81920, 81916, "ux"]])
        self.assertEqual(v["jobs"], [[T, T + 600, "a", [0], [10240], 4.0, 2.0, 1, None, "io", 0, 0, []], [T + 600, None, "b", [], [], 1.0, 1.0, 0, "host", None, 0, 1, [["pa", "x"]]]])
        self.assertEqual((v["ng"], v["cap"], v["cpu"], v["mem"], v["tags"], v["cut"]), (5, 16.0, 15.5, [100.0, 8.0, 120.0], {"io": 2}, [T + 7200, False]))
        self.assertIsNone(self.m.shared_room(dict(S, room=None), [], T)["mem"])      # 读不到内存上限：不判内存（同 place）
        # 拼回的快照与原快照对 place 是同一份：同一行在两边判定一致（GPU 保底核、显存、整机独占、tag 都按行记账）
        H = self.m._RoomHost(v)
        self.assertEqual(sorted(y["name"] for y in H.at(T + 300)["jobs"]), ["a", "b"])
        self.assertEqual([y["name"] for y in H.at(T + 300, T + 500)["jobs"]], ["a"])       # 在它之前跑完的不看 b（b 600 起跑）
        self.assertEqual([y["name"] for y in H.at(T + 300, None, {"project": "pa", "name": "x"})["jobs"]], ["a"])   # 放 b 等的积压 x 时不算 b
        self.assertEqual(sorted(y["name"] for y in H.at(T + 300, None, {"project": "pa", "name": "y"})["jobs"]), ["a", "b"])   # 对别的积压 b 照常占着
        self.assertEqual((H.at(T)["owner"], H.S["unacct"], set(H.S["unacct_info"])), ({"c2"}, {"c4"}, {"c1", "c4"}))   # 允许共用卡时外部占卡只在 unacct_info
        self.assertEqual(self.m.room_key(v), self.m.room_key(json.loads(json.dumps(v))))   # 经状态文件来回一趟不变

    def test_backlog_next(self):
        # 这台最早何时能接这条清单的下一行（状态 next）：同样经 place 判，跳过占位任务、不算依赖；放不下为 None
        q = {"key": "q", "project": "pa", "jobs": [row("h", None, hold=True), row("j1", 60, vram=30.0, deps=["x"])]}
        self.assertEqual(self.m.backlog_next(T, q, view((30, 40))), T + 1800)
        self.assertIsNone(self.m.backlog_next(T, q, view((30, 20))))
        self.assertIsNone(self.m.backlog_next(T, q, view((0, 40), cut=(60, True))))     # 截止前跑不完
        # 交接用例 2：第一行放不下不代表这台接不了这条清单，next 取各类行里最早放得下的（改前只排第一行，为 None）
        q = {"key": "q", "project": "pa", "jobs": [row("g2", 60, ngpu=2), row("long", 120), row("j1", 30)]}
        self.assertEqual(self.m.backlog_next(T, q, view((20, 40))), T + 1200)
        self.assertEqual(self.m.backlog_next(T, q, view((0, 40), cut=(100, True))), T)  # 120 分钟的行截止前跑不完，30 分钟的放得下


class EventSchedTest(UnitBase, SmallTest):
    """pure.event_sched：最早空出的领下一行的离散事件推进（积压推演与临时实例的并行槽位共用）。"""

    def test_slots(self):
        # 两个槽位、一个 20 分钟后空出：四行各 30 分钟，按顺序放进最早空出的槽位
        slots, out = [T, T + 1200], {}
        L = {"left": [30, 30, 30, 30]}

        def step(L, t, push):
            k = min(range(2), key=slots.__getitem__)
            if slots[k] > t:
                return False
            out[len(out)] = (round((t - T) / 60), round((t + L["left"][0] * 60 - T) / 60))
            slots[k] = t + L["left"].pop(0) * 60
            push(slots[k])
            return True
        self.m.event_sched(T, [L], step, slots)
        self.assertEqual(out, {0: (0, 30), 1: (20, 50), 2: (30, 60), 3: (50, 80)})

    def test_end_and_empty(self):
        n = []
        hit = self.m.event_sched(T, [{"left": [1]}], lambda L, t, push: n.append(t) or False, [T + 60, T + 7200], end=T + 3600)
        self.assertTrue(hit)
        self.assertEqual(n, [T, T + 60])                                                # 超过 end 的事件不再推
        hit2 = self.m.event_sched(T, [{"left": []}], lambda *a: self.fail("没有要排的不调 step"), [T + 60])
        self.assertFalse(hit2)

    def test_event_clock_jump_rounds_back_to_now(self):
        now = 2 ** 53
        tick = mock.Mock(side_effect=[now + 1])
        self.assertTrue(self.m.event_clock(now, tick))
        tick.assert_called_once()

    def test_event_clock_bounds_and_dedup(self):
        # 同一时刻重复事件只停一次，过期/None 事件自动忽略；返回值精确区分 horizon 截断与正常结束
        seen = []

        def tick(t, push):
            seen.append(t)
            if t == T:
                push(None)
                push(T)
                push(T - 10)
                push(T + 120)
                push(T + 120)
                push(T + 500)
            return True

        hit = self.m.event_clock(T, tick, [None, T - 5, T, T + 60, T + 60], end=T + 300)
        self.assertTrue(hit)
        self.assertEqual(seen, [T, T + 60, T + 120])

        # tick 返回 False 时提前终止，不再消费后续事件
        early = []
        hit2 = self.m.event_clock(T, lambda t, push: early.append(t) or False, [T + 60, T + 120], end=T + 300)
        self.assertFalse(hit2)
        self.assertEqual(early, [T])

    def test_simulate_overdue_zero_dur_and_horizon(self):
        # simulate 复用 event_clock 后：开始时已超时的在跑任务（t1 <= now）、0 时长任务在同一时刻释放并接着排，超 horizon 正确归因
        w = self.w
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "A100", "total": 40960.0, "free": 40960.0}],
                  "mem": {"limit": 128.0, "anon": 0.0}, "cpu_quota": 8.0}
        w.cpu_n = 2
        S = w.snapshot({})
        S["jobs"] = [{"key": "run0", "lane": "run0", "name": "old", "project": "pa", "t0": T - 600, "t1": T - 30,
                      "gpus": ["GPU-a"], "vram": {"GPU-a": 35000.0}, "ram": 4.0, "cpu": 2.0, "ngpu": 1,
                      "excl": None, "tag": None, "hold": False, "cards": 1.0}]
        q = {"key": "q1", "kind": "queue", "project": "pa", "allowed": None, "since": T - 60,
             "jobs": [row("z0", 0, vram=20.0), row("j1", 30, vram=20.0)]}
        out, stuck = self.m.simulate(T, S, [q], set(), horizon=3600)
        self.assertEqual(stuck, {})
        self.assertEqual([(e["name"], e["t0"], e["t1"]) for e in out], [("z0", T, T), ("j1", T, T + 1800)])
        self.assertEqual(out[0]["after"], [["pa", "old"]])

        # 在跑任务超过 horizon 才结束：返回“推演到 X 天后还没轮到”而非“一直排不上”
        S2 = dict(S, jobs=[dict(S["jobs"][0], t1=T + 90000)])
        q2 = {"key": "q2", "kind": "queue", "project": "pa", "allowed": None, "since": T,
              "jobs": [row("wait1", 30, vram=20.0)]}
        out2, stuck2 = self.m.simulate(T, S2, [q2], set(), horizon=86400)
        self.assertEqual(out2, [])
        self.assertIn("推演到 1 天后还没轮到", stuck2["q2"])


class BacklogForecastTest(UnitBase, LargeTest):
    """真实上游：两台池成员（各一张 40G 卡）真 tick 写的状态里的 slots，积压推演机按它们推积压；再按推演的时刻推进时钟、放行任务，
    逐轮真实认领的开跑时刻与推演一致（误差在一行估时内）。改前积压推演机把积压放在自己一张卡上推，整批晚一倍。"""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, LABMON_GPUS="GPU-aaa:40960:40960", LABMON_GPU_APPS="")   # 各台一张 40G 的卡
        env.start()
        self.addCleanup(env.stop)
        self.o = self.hosts.worker("o")
        for w in (self.w, self.o):
            write_atomic(Path(w.p.sched), json.dumps(POOL))

    def shared(self, lines, par, name="s"):
        q, = self.hosts.queues({name: ["# labmon: par=%d" % par] + lines}, "pa")
        d = self.hosts.home / "hosts" / "pool:a100" / "shared"
        d.mkdir(parents=True, exist_ok=True)
        (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "pa"}))
        os.makedirs(q["state"], exist_ok=True)
        return q

    def tick(self, w):
        w.peer_t, w.plan_key = 0, None
        w.tick(w.registry(), True)
        return json.loads(Path(w.p.status).read_text())

    def rounds(self, n=2):
        for _ in range(n):
            st = {w.host: self.tick(w) for w in (self.w, self.o)}
        return st

    def backlog(self, st):
        """积压推演机 plan 里这条共享清单还没开跑的行 {任务: 开跑距现在几分钟}。"""
        fc, = [h for h, x in st.items() if x["shared_lists"][0]["fc"]]
        now = self.hosts.now()
        return {j["name"]: round((j["t0"] - now) / 60) for ln in st[fc]["plan"]["lanes"] for j in ln["jobs"] if not j.get("run")}

    def test_backlog_spreads_over_consumers_and_matches_real_claims(self):
        # 每行 30G、一张 40G 的卡一次只放得下一行：两台各领一行在跑，积压的 j3、j4 在两台上 60 分钟后一起开跑，j5、j6 120 分钟后
        # （改前积压推演机只按自己一张卡推：j3 60、j4 120、j5 180…，池的预计完工晚一倍，借来的主机与池之间因此来回挪）
        self.shared(["j%d|%s   # vram=30 est_min=60" % (i, gate(self.d, "g%d" % i)) for i in range(1, 7)], par=4)
        st = self.rounds(3)
        run = sorted((w.host, j["name"]) for w in (self.w, self.o) for j in w.running.values())
        self.assertEqual(len(run), 2, run)                                           # 显存只放得下一行：两台各一行（全池 par=4 没满）
        fc = self.backlog(st)
        left = sorted(fc)
        self.assertEqual(len(left), 4)
        self.assertEqual(sorted(fc.values()), [60, 60, 120, 120], fc)
        now = self.hosts.now()
        self.assertEqual({h: [round((r[1] - now) / 60) for r in x["shared_room"]["jobs"]] for h, x in st.items()}, {"t": [60], "o": [60]})   # 各台手上那行 60 分钟后跑完
        self.assertEqual({h: round((x["shared_lists"][0]["next"] - now) / 60) for h, x in st.items()}, {"t": 60, "o": 60})
        # 按推演推进时钟、放行跑完的，逐轮看真实认领：每一行真实开跑与推演的差不到一行估时
        base, real, seen = self.hosts.now(), {}, {n for _, n in run}
        for _ in range(2):
            self.hosts.advance(60 * 60)
            for w in (self.w, self.o):
                for j in list(w.running.values()):
                    release(self.d, "g" + j["name"][1:])
                    self.wait_exit(w, j["name"])
            self.rounds(1)
            for w in (self.w, self.o):
                for j in w.running.values():
                    if j["name"] not in seen:
                        seen.add(j["name"])
                        real[j["name"]] = round((self.hosts.now() - base) / 60)
        self.assertEqual(sorted(real), left)
        for n in left:
            self.assertLessEqual(abs(real[n] - fc[n]), 60, (n, real, fc))

    def test_borrowed_cut_and_status_view(self):
        # 借来的主机 b（只领 pa，约定 100 分钟后归还）：容量快照报 cut；积压推演机经 place 的截止判断，不把约定前跑不完的行派给它
        self.b = self.hosts.worker("b")
        write_atomic(Path(self.b.p.sched), json.dumps({"claim": [{"pool": "a100", "projects": ["pa"]}]}))
        at = self.hosts.now() + 100 * 60
        write_atomic(Path(self.b.p.overrides), json.dumps([{"kind": "guest", "target": "pa"}, {"kind": "deadline", "at": at, "target": "borrow"}]))
        self.shared(["j%d|%s   # vram=30 est_min=60" % (i, gate(self.d, "g%d" % i)) for i in range(1, 7)], par=6)
        for _ in range(3):
            st = {w.host: self.tick(w) for w in (self.w, self.o, self.b)}
        vb = st["b"]["shared_room"]
        self.assertEqual(vb["cut"], [at, True])
        self.assertEqual([round((r[1] - self.hosts.now()) / 60) for r in vb["jobs"]], [60])   # 手上那一行 60 分钟后跑完
        self.assertIsNone(st["b"]["shared_lists"][0]["next"])   # 那时再接一行约定前跑不完（60 × 余量 1.5 = 90 分钟，place 的截止判断）：不报能接
        fc = self.backlog(st)
        # 三台各跑一行；b 60 分钟后的空位再接一行约定前跑不完（截止前的准入按 60 × 余量 1.5 = 90 分钟），积压只派给池内两台
        self.assertEqual(sorted(fc.values()), [60, 60, 120], fc)

    def test_own_row_after_backlog_does_not_hold_its_slot(self):
        # Codex 审查 P2：本机普通清单的 b1 after= 共享积压的 a2，两者都要同一张卡。b1 等 a2 跑完才排，算 a2 的空位时不能把 b1 算进去，
        # 不然 a2 要等 b1、b1 又等 a2，几遍推演越推越晚（改前 6 遍后 b1 在 540 分钟、a2 在 600 分钟）
        write_atomic(Path(self.o.p.sched), json.dumps({}))                               # 只有 t 一台领这条共享清单
        self.shared(["a1|%s   # vram=30 est_min=60" % gate(self.d, "ga1"), "a2|true   # vram=30 est_min=60"], par=1)
        self.hosts.queues({"b": ["b1|true   # vram=30 est_min=60 after=a2"]}, "pa")
        self.hosts.register("t", "b", "pa")
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["a1"])
        pl = {j["name"]: round((j["t0"] - self.hosts.now()) / 60) for ln in st["plan"]["lanes"] for j in ln["jobs"] if not j.get("run")}
        self.assertEqual(pl, {"a2": 60, "b1": 120}, st["plan"])
        self.assertEqual({r[2]: r[12] for r in st["shared_room"]["jobs"]}, {"a1": [], "b1": [["pa", "a2"]]})   # b1 留在快照里，标着它等 a2

    def test_own_row_after_backlog_still_holds_for_other_backlog(self):
        # Codex 复审 P2（第四次复盘）：单卡 40G，共享串行清单 a1、a2、a3（各 30G、60 分钟），本机 b1 after=a2。
        # b1 只对它等的 a2 不算占用；对 a3 照常占着，a3 不能与 b1 同在 120–180 把一张卡算成 60G（改前 b1 整行移出快照，a3 也排在 120）
        self.solo()
        self.shared(["a1|%s   # vram=30 est_min=60" % gate(self.d, "ga1"), "a2|true   # vram=30 est_min=60", "a3|true   # vram=30 est_min=60"], par=1)
        self.hosts.queues({"b": ["b1|true   # vram=30 est_min=60 after=a2"]}, "pa")
        self.hosts.register("t", "b", "pa")
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["a1"])
        pl = self.plan(st)
        self.assertEqual(pl, {"a2": (60, 120), "b1": (120, 180), "a3": (180, 240)}, st["plan"])
        for _ in range(3):                                                           # 再推几遍不越推越晚
            st = self.tick(self.w)
        self.assertEqual(self.plan(st), pl)

    def solo(self, gpus=None):
        """只有 t 一台领共享清单（o 不在池里）；gpus 改这台的卡。"""
        write_atomic(Path(self.o.p.sched), json.dumps({}))
        if gpus:
            env = mock.patch.dict(os.environ, LABMON_GPUS=gpus)
            env.start()
            self.addCleanup(env.stop)

    def plan(self, st):
        """本机 plan 里还没开跑的行 {任务: (开跑, 跑完) 距现在几分钟}。"""
        now = self.hosts.now()
        return {j["name"]: (round((j["t0"] - now) / 60), j.get("t1") and round((j["t1"] - now) / 60))
                for ln in st["plan"]["lanes"] for j in ln["jobs"] if not j.get("run")}

    def test_lists_share_card_by_vram(self):
        # Codex 复审 P2：两条共享清单的行显存不同（25G、20G），一张 40G 的卡放不下两行一起跑（真放行按 card_free 扣），
        # 积压推演也要一前一后（改前各清单按自己的显存算空位，按“第几个”共用：两行都在 60 分钟后一起开跑）
        self.solo()
        self.hosts.queues({"n": ["n1|%s   # vram=30 est_min=60" % gate(self.d, "gn1")]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.shared(["a1|true   # vram=25 est_min=60"], par=1, name="sa")
        self.shared(["b1|true   # vram=20 est_min=60"], par=1, name="sb")
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["n1"])
        pl = self.plan(st)
        self.assertEqual(sorted(t0 for t0, _ in (pl["a1"], pl["b1"])), [60, 120], pl)

    def test_excl_host_row_holds_whole_host(self):
        # Codex 复审 P2：exclusive=host 的积压行要等整台没有 labmon 任务才开跑，跑着时这台不接别的（真放行的 xhost_wait、xhost_run）。
        # 两张卡：a1（60 分钟）、b1（30 分钟）各占一张在跑；b1 跑完 b2 接上（30–90），整机独占的 a2 要等 b2 跑完（90）。
        # 改前 a2 按 GPU 独占只占一张卡的空位，a1 跑完就在 60 分钟开跑
        self.solo("GPU-aaa:40960:40960,GPU-bbb:40960:40960")
        self.shared(["a1|%s   # vram=30 est_min=60" % gate(self.d, "ga1"), "a2|true   # exclusive=host est_min=60"], par=1, name="sa")
        self.shared(["b1|%s   # vram=30 est_min=30" % gate(self.d, "gb1"), "b2|true   # vram=10 est_min=60"], par=1, name="sb")
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["a1", "b1"])
        pl = self.plan(st)
        self.assertEqual(pl["b2"][0], 30, pl)
        self.assertEqual(pl["a2"][0], 90, pl)

    def test_backlog_duration_by_rows_on_card(self):
        # Codex 复审 P2：积压行的时长按开跑时同卡上的 labmon 任务数取（durk，同 simulate 的 launch，#67）。
        # 卡上 n1 跑满 60 分钟；之后 s1、s2 同卡开跑：s1 开跑时卡上 1 条（30 分钟），s2 时 2 条（60 分钟）。改前两行都按此刻的估计 30 分钟
        self.solo()
        self.hosts.queues({"n": ["n1|%s   # vram=30 est_min=60" % gate(self.d, "gn1")]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.shared(["s1|true   # vram=10 est_min=30", "s2|true   # vram=10 est_min=30"], par=2)
        orig = type(self.w).dur_k

        def dur_k(w, r, deps=None, *, for_share=False):
            f = orig(w, r, deps, for_share=for_share)
            return (lambda k: dict(f(k), min=30 * k)) if r["name"] in ("s1", "s2") else f
        with mock.patch.object(type(self.w), "dur_k", dur_k):
            for _ in range(3):
                st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["n1"])
        self.assertEqual(sorted(self.plan(st).values()), [(60, 120), (60, 120)], self.plan(st))

    def test_room_from_sim_accounting_rows(self):
        # 交接用例 1（Codex 复审 P2）：容量快照里本机还没开跑的行从 simulate 的记账行取（带 excl、tag、hold），不从展示结果拼。
        # 本机普通清单：n0 只用 CPU、60 分钟；n1 整机独占（60–120）；n2 带有上限的 tag（120–150）；n3 是占位任务（不占资源，不报）。
        # 共享积压的 s1 after=n0：n1 整机独占跑着时这台不接别的，s1 120 分钟才开跑（改前摘要丢了 excl，s1 在 60 分钟排进另一张卡）
        self.solo("GPU-aaa:40960:40960,GPU-bbb:40960:40960")
        Path(self.w.p.limits).write_text(json.dumps({"tags": {"io": 1}}))
        self.hosts.queues({"n": ["n0|%s   # gpus=0 cpus=1 est_min=60" % gate(self.d, "gn0"), "n1|true   # exclusive=host est_min=60",
                                 "n2|true   # vram=10 tag=io est_min=30", "n3_hold|true   # gpus=0 after=n2"]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.shared(["s1|true   # vram=10 est_min=30 after=n0"], par=1)
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["n0"])
        now = self.hosts.now()
        m = lambda t: None if t is None else round((t - now) / 60)
        self.assertEqual(sorted([r[2], m(r[0]), m(r[1]), r[8], r[9]] for r in st["shared_room"]["jobs"]),
                         [["n0", 0, 60, None, None], ["n1", 60, 120, "host", None], ["n2", 120, 150, None, "io"]], st["shared_room"])   # 占位任务 n3 不占资源，不报
        self.assertEqual(self.plan(st)["s1"][0], 120, self.plan(st))

    def test_first_row_nofit_does_not_drop_host(self):
        # 交接用例 2（Codex 复审 P2）：这台一张卡，共享清单第一行要 2 张卡（这台放不下）、第二行要 1 张。领不领（take）与何时放得下分开：
        # 第二行照样在这台排出时刻，第一行写放不下的原因（改前 next 只排第一行，为空，整台被排除，第二行也没有时刻）
        self.solo()
        self.hosts.queues({"n": ["n0|%s   # gpus=0 cpus=1 est_min=60" % gate(self.d, "gn0")]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.shared(["g2|true   # gpus=2 vram=10 est_min=60 after=n0", "j1|true   # vram=10 est_min=30 after=n0"], par=2)
        for _ in range(3):
            st = self.tick(self.w)
        sl, = st["shared_lists"]
        self.assertTrue(sl.get("take") and sl["fc"], sl)
        self.assertEqual(sl["next"], round(self.hosts.now()))
        self.assertEqual(self.plan(st), {"j1": (60, 90)}, st["plan"])
        why, = [ln["stuck"] for ln in st["plan"]["lanes"] if ln.get("shared")]
        self.assertIn("还没轮到（最后一次：", why)

    def test_paused_hold_row_has_no_time(self):
        # Codex 复审 db5d12e P2（真实 Worker.tick 复现）：唯一的消费者把项目暂停了，清单第一行是占位任务：实际不会开跑，plan 不该写它的预计时刻
        self.solo()
        write_atomic(Path(self.w.p.overrides), json.dumps([{"kind": "pause", "target": "pa"}]))
        self.shared(["a_hold|true   # gpus=0 est_min=10", "j1|true   # vram=10 est_min=30"], par=1)
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual(self.w.running, {})
        self.assertEqual(self.plan(st), {}, st["plan"])

    def test_backlog_shares_card_with_local_row(self):
        # 本机普通清单的 n1（10G，60 分钟）在跑；共享积压的 s1（10G）after= 只用 CPU 的 n0（30 分钟）。n0 跑完时 n1 还占着卡，
        # 但同一张 40G 卡放得下两行（place 的 card_free 按行记账，真放行同样放）：s1 在 30 分钟开跑。
        # db5d12e 的摘要只报卡上本机的行全跑完的时刻，s1 排在 60 分钟后
        self.solo()
        self.hosts.queues({"n": ["n1|%s   # vram=10 est_min=60" % gate(self.d, "gn1")],
                           "m": ["n0|%s   # gpus=0 cpus=1 est_min=30" % gate(self.d, "gn0")]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.hosts.register("t", "m", "pa")
        self.shared(["s1|true   # vram=10 est_min=30 after=n0"], par=1)
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["n0", "n1"])
        self.assertEqual(self.plan(st), {"s1": (30, 60)}, st["plan"])


class PoolForecastTest(UnitBase, LargeTest):
    """交接用例 3（Codex 复审 P2）：积压推演机按池选一台，池内各条共享清单在同一次推演里一起记账。
    a 一张 40G 卡、b 一张 80G 卡；清单 ss（par=2，两行各 30G）与 sb（一行 60G），都 after= a 上只用 CPU 的 n0（60 分钟）。
    改前按清单各选推演机：ss 选 a（两台同时能接，按 id）、sb 选 b（a 放不下 60G），a 把 ss2 排到 b、b 又把 sb1 排到自己的卡，b 上同时要 90G。"""

    GPUS = {"a": "GPU-aaa:40960:40960", "b": "GPU-bbb:81920:81920"}

    def setUp(self):
        super().setUp()
        self.ws = [self.hosts.worker(h) for h in ("a", "b")]
        for w in self.ws:
            write_atomic(Path(w.p.sched), json.dumps(POOL))
        env = mock.patch.dict(os.environ, LABMON_GPU_APPS="")
        env.start()
        self.addCleanup(env.stop)

    def shared(self, name, lines, par):
        q, = self.hosts.queues({name: ["# labmon: par=%d" % par] + lines}, "pa")
        d = self.hosts.home / "hosts" / "pool:a100" / "shared"
        d.mkdir(parents=True, exist_ok=True)
        (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "pa"}))
        os.makedirs(q["state"], exist_ok=True)

    def tick(self, w):
        with mock.patch.dict(os.environ, LABMON_GPUS=self.GPUS[w.host]):
            w.peer_t, w.plan_key = 0, None
            w.tick(w.registry(), True)
        return json.loads(Path(w.p.status).read_text())

    def test_one_forecaster_per_pool_books_capacity_once(self):
        self.hosts.queues({"n": ["n0|%s   # gpus=0 cpus=1 est_min=60" % gate(self.d, "gn0")]}, "pa")
        self.hosts.register("a", "n", "pa")
        self.shared("ss", ["ss1|true   # vram=30 est_min=60 after=n0", "ss2|true   # vram=30 est_min=60 after=n0"], par=2)
        self.shared("sb", ["sb1|true   # vram=60 est_min=60 after=n0"], par=1)
        for _ in range(3):
            st = {w.host: self.tick(w) for w in self.ws}
        self.assertEqual([j["name"] for w in self.ws for j in w.running.values()], ["n0"])
        fcs = {h for h, s in st.items() for x in s["shared_lists"] if x["fc"]}
        self.assertEqual(fcs, {"a"}, st)                                                # 池里只有一台推积压（两台同时能接，按 id 取 a）
        now, t0 = self.hosts.now(), {}
        for s in st.values():                                                           # 各台 plan 合起来（同看板合并：同名取最早）
            for ln in s["plan"]["lanes"]:
                for j in ln["jobs"]:
                    if not j.get("run") and j["name"] != "n0":
                        t0[j["name"]] = min(t0.get(j["name"], j["t0"]), j["t0"])
        self.assertEqual(sorted(round((v - now) / 60) for v in t0.values()), [60, 60, 120], t0)   # 两张卡同一时刻最多跑两行


class RoomRowsTest(UnitBase, SmallTest):
    """A 路线（#671 PR2 第三次复盘，总控 2026-12-05 定）：容量快照直接报本机 plan 的记账行，推演机按时刻取出还没跑完的、原样交给 place，
    不再把本机 plan 压成聚合量（各卡何时全空、CPU 时间线、合成一条最晚行）再拼回快照。用例从真实的 Worker.snapshot 起（真实上游），
    同一份快照直接交给 place 与经 shared_room → backlog_sched 两条路，判定要一致。"""

    def snap(self, cpu=8.0, mem=None, gpus=("GPU-a",)):
        """真实的 Worker.snapshot（sim_snapshot 换成推演口径）：一张或几张 40G 卡、cpu 核配额、mem GiB 内存上限（None 不读）。"""
        w = self.w
        w.info = {"gpus": [{"i": i, "uuid": u, "name": "A100", "total": 40960.0, "free": 40960.0} for i, u in enumerate(gpus)],
                  "mem": {"limit": mem, "anon": 0.0} if mem else {}, "cpu_quota": cpu}
        w.cpu_n = 2
        return w

    def run_job(self, w, name, end_min, gpus=("GPU-a",), cpus=2, ram=0.0, vram=10.0):
        now = self.hosts.now()
        w.running[name] = {"key": name, "name": name, "project": "pa", "t0": now - 60, "gpus": list(gpus), "ngpu": len(gpus),
                           "est": {"ram": ram, "vram": vram if gpus else 0.0, "cpus": cpus}, "use": {}}
        return None if end_min is None else now + end_min * 60

    def both(self, w, ends, x):
        """同一份真实快照：直接 place 放不放、经容量快照的积压推演何时开跑（距现在几分钟，排不上为 None）。"""
        now = self.hosts.now()
        S = self.m.sim_snapshot(w.snapshot({}), None)
        for y in S["jobs"]:
            y["t1"] = ends[y["name"]]
        cs, _, _ = self.m.place(dict(x, key="q|" + x["name"], project="pa", allowed=None), dict(S, jobs=list(S["jobs"])), now)
        v = self.m.shared_room(S, S["jobs"], now)
        out, _ = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["a"], "jobs": [x]}], {"a": v})
        return cs is not None, (round((out[0]["t0"] - now) / 60) if out else None)

    def test_gpu_job_cpu_reserve_not_double_counted(self):
        # Codex 复审 db5d12e P2：单卡 8 核，本机 GPU 任务记 2 核、还要跑 60 分钟；纯 CPU 积压 cpus=6 原快照 place 立即放（GPU 保底 2 核已被 GPU 任务用着），
        # 积压推演也要立即排。db5d12e 上 cpu_after 已扣 2 核、重建的本机行又成了 cpu=0、ngpu=0，place 再留一份保底，推到 60 分钟后
        w = self.snap()
        ends = {"g": self.run_job(w, "g", 60)}
        self.assertEqual(self.both(w, ends, row("c", 30, ngpu=0, cpus=6.0)), (True, 0))

    def test_local_row_shares_card_by_vram(self):
        # 本机在跑的 10G 行还要 60 分钟，积压 10G 的行同一张 40G 卡放得下（place 的 card_free 按行记账）：立即排。
        # db5d12e 的摘要只报“卡上本机的行全跑完的时刻”，积压要等 60 分钟（偏晚，已删的近似）
        w = self.snap()
        ends = {"g": self.run_job(w, "g", 60)}
        self.assertEqual(self.both(w, ends, row("s", 30, vram=10.0)), (True, 0))
        self.assertEqual(self.both(w, ends, row("s", 30, vram=35.0)), (False, 60))   # 放不下的仍等它跑完

    def test_memory_counted(self):
        # 内存照 place 判（快照报 room、margin、limit 与各行记的 ram）：64G 上限（余量 8）、本机在跑的纯 CPU 行记 40G，积压要 30G 的放不下，等它跑完。
        # db5d12e 不报内存（room 为空不判），立即排
        w = self.snap(mem=64.0)
        ends = {"g": self.run_job(w, "g", 60, gpus=(), cpus=1, ram=40.0)}
        self.assertEqual(self.both(w, ends, dict(row("m", 30, vram=5.0), ram=30.0)), (False, 60))
        self.assertEqual(self.both(w, ends, dict(row("m", 30, vram=5.0), ram=10.0)), (True, 0))

    def test_room_snapshot_equivalent_for_place(self):
        # 等价性：真实 Worker.snapshot（推演口径）直接交给 place，与经 shared_room 报出、经状态文件来回一趟、_RoomHost 拼回的快照交给 place，
        # 对各种行判定一致（放不放、原因代码、给几张卡）。快照与本机行的字段只要 place 读、shared_room 没报或取整改了值（监督进程记 0.01 核，
        # 取整成 0 核就让 6 核的纯 CPU 行在边界上改判），这里就会不一致
        w = self.snap(cpu=16.0, mem=128.0, gpus=("GPU-a", "GPU-b", "GPU-c", "GPU-d"))
        w.info["gpus"][3]["backend"] = "mps"
        w.other["unacct"] = {"GPU-c": {"busy": True, "deduct": 0.0, "why": "外部"}}
        ends = {"g": self.run_job(w, "g", 60, gpus=("GPU-a",), cpus=3, ram=20.0, vram=30.0),
                "x": self.run_job(w, "x", 90, gpus=("GPU-b",), cpus=1, ram=4.0, vram=8.0),
                "c": self.run_job(w, "c", None, gpus=(), cpus=6, ram=50.0),
                "i": self.run_job(w, "i", 30, gpus=(), cpus=0, ram=0.0)}
        w.running["x"]["excl"], w.running["c"]["tag"] = "gpu", "io"
        w.running["i"]["use"] = {"cores": 0.01}
        now = self.hosts.now()
        S = self.m.sim_snapshot(w.snapshot({"tags": {"io": 1}}), (now + 7200, False))
        for y in S["jobs"]:
            y["t1"] = ends[y["name"]]
        H = self.m._RoomHost(json.loads(json.dumps(self.m.shared_room(S, S["jobs"], now, (now + 7200, False)))))
        xs = [row("a", 30, vram=5.0), row("b", 30, vram=12.0), row("c2", 30, ngpu=2, vram=5.0), row("d", 30, excl="gpu"), row("e", 30, excl="host"),
              row("f", 30, ngpu=0, cpus=6.0), row("f2", 30, ngpu=0, cpus=9.0), row("t", 30, ngpu=0, tag="io"), dict(row("m", 30, ngpu=0, cpus=1.0), ram=60.0),
              row("u", None), row("long", 200), row("big", 30, vram=50.0), row("h_hold", 10, hold=True)]
        for x in xs:
            x = dict(x, key="q|" + x["name"], project="pa", allowed=None)
            S1 = dict(S, jobs=list(S["jobs"]), holds={}, gholds={})
            got = []
            for SS in (S1, H.at(now)):
                cs, _, _ = self.m.place(x, SS, now)
                got.append((None if cs is None else len(cs), SS["code"]))
            self.assertEqual(got[0], got[1], x["name"])

    def test_hold_row_needs_a_taker(self):
        # Codex 复审 db5d12e P2：清单的消费者都被挡住（hosts 为空）时，占位行和普通行一样过“有台领”这道门，不排出时刻
        out, stuck = self.m.backlog_sched(T, [{"key": "q", "project": "pa", "par": 1, "since": T, "run": [], "hosts": [],
                                               "jobs": [row("a_hold", 10, hold=True), row("j1", 30)]}], {})
        self.assertEqual(out, [])
        self.assertIn("都没报能接多少", stuck["q"])


class BacklogFairShareTest(UnitBase, SmallTest):
    """backlog_sched 接入与 admit/simulate 同源的两层公平份额、按人合并（share_key）、人员权重、竞争期 cuse 与屏障。"""

    def pol(self, own=None, pw=None, w=None, hl=86400.0, cap=1800.0):
        return {"hl": hl, "cap": cap, "w": dict(w or {}), "own": dict(own or {}), "pw": dict(pw or {})}

    def sched(self, lists, views, **kw):
        out, stuck = self.m.backlog_sched(
            T, [dict({"project": "pa", "par": 1, "since": T, "run": [], "hosts": sorted(views)}, **L) for L in lists], views, **kw)
        return {e["name"]: (round((e["t0"] - T) / 60), e["t1"] and round((e["t1"] - T) / 60)) for e in out}, stuck

    def test_same_person_multi_lists_merged_by_share_key(self):
        # Alice 提交 5 条清单（分属 pa1..pa5，own 同归 alice），Bob 提交 1 条清单（pb，par=4）；
        # 全池 4 张 40G 卡、每行要 30G 跑 60 分钟：t=0 必须 1:1（Alice 2 张、Bob 2 张），防止 1 人交 5 条清单拿 5 倍槽位
        pol = self.pol(own={**{"pa%d" % i: "alice" for i in range(1, 6)}, "pb": "bob"})
        lists = [{"key": "qa%d" % i, "project": "pa%d" % i, "par": 2, "since": T + i,
                  "jobs": [row("a%d_1" % i, 60, vram=30.0)]} for i in range(1, 6)]
        lists.append({"key": "qb", "project": "pb", "par": 4, "since": T + 10,
                      "jobs": [row("b%d" % i, 60, vram=30.0) for i in range(1, 5)]})
        got, stuck = self.sched(lists, {"h1": view((0, 40), (0, 40)), "h2": view((0, 40), (0, 40))}, pol=pol, use={}, cuse={})
        self.assertEqual(stuck, {})
        at0 = [n for n, (t0, _) in got.items() if t0 == 0]
        self.assertEqual(sum(1 for n in at0 if n.startswith("a")), 2, got)
        self.assertEqual(sum(1 for n in at0 if n.startswith("b")), 2, got)

    def test_person_weights_drive_slot_ratio(self):
        # 人员权重 Alice=2.0、Bob=1.0；全池 6 张卡，t=0 应严格按 2:1 分配（Alice 4 张、Bob 2 张）
        pol = self.pol(own={"pa": "alice", "pb": "bob"}, pw={"alice": 2.0, "bob": 1.0})
        lists = [{"key": "qa", "project": "pa", "par": 6, "since": T,
                  "jobs": [row("a%d" % i, 60, vram=30.0) for i in range(1, 7)]},
                 {"key": "qb", "project": "pb", "par": 6, "since": T + 1,
                  "jobs": [row("b%d" % i, 60, vram=30.0) for i in range(1, 7)]}]
        got, stuck = self.sched(lists, {"h1": view(*([(0, 40)] * 6))}, pol=pol, use={}, cuse={})
        self.assertEqual(stuck, {})
        at0 = [n for n, (t0, _) in got.items() if t0 == 0]
        self.assertEqual(sum(1 for n in at0 if n.startswith("a")), 4, got)
        self.assertEqual(sum(1 for n in at0 if n.startswith("b")), 2, got)

    def test_cuse_decouples_solo_debt_from_person_fair_share(self):
        # Alice 夜间独用跑了 10 卡·时（项目层 use=10.0，人层竞争期 cuse=0.0），Bob 竞争期用过 2.0 卡·时；
        # 单卡竞争时按人层 cuse 排，Alice（0.0）优先于 Bob（2.0），不被独用历史债惩罚
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        lists = [{"key": "qa", "project": "pa", "since": T + 5, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T, "jobs": [row("b1", 60, vram=30.0)]}]
        got, _ = self.sched(lists, {"h1": view((0, 40))}, pol=pol, use={"pa": 10.0, "pb": 2.0}, cuse={"pa": 0.0, "pb": 2.0})
        self.assertEqual(got, {"a1": (0, 60), "b1": (60, 120)})

    def test_dynamic_contended_transition_and_future_charge(self):
        # t=0 起 Alice 有一条在跑 120 分钟的任务（peer_runs），t=0..60 独用不记人层债；
        # t=60 时 Bob 的任务依赖满足进入竞争态，Alice 剩余 60 分钟（1 卡·时）立刻预记进 cuse，使 Bob 优先拿 t=60 空出的卡
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T + 1, "jobs": [row("b1", 60, vram=30.0, deps=["pre"])]}]
        got, _ = self.sched(lists, {"h1": view((60, 40))}, pol=pol, use={}, cuse={},
                            peer_runs=[("pa", 1.0, T, T + 7200, [])], ends={("pb", "pre"): T + 3600})
        self.assertEqual(got, {"b1": (60, 120), "a1": (120, 180)})

    def test_peer_runs_recomputed_along_clock_not_pre_decayed(self):
        # Codex P2 回归：同人 pa、pb 两项目，hl=24h，pa 在 t=0..240m 有在跑 1 卡任务（peer_runs），pb 历史用量 4.1；
        # 卡在 240 分钟后空出：此时 pa 经 usage 精确积分约为 3.778、pb 历史衰减后约为 3.653，应先排 pb 而非把 pa 未来段提前衰减
        pol = self.pol(own={"pa": "alice", "pb": "alice"})
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T, "jobs": [row("b1", 60, vram=30.0)]}]
        got, _ = self.sched(lists, {"h1": view((240, 40))}, pol=pol, use={"pb": 4.1}, cuse={},
                            peer_runs=[("pa", 1.0, T, T + 14400, [])])
        self.assertEqual(got, {"b1": (240, 300), "a1": (300, 360)})

    def test_peer_wait_preserved_in_prev_contended(self):
        # Codex P2 回归：t=0 时初始竞争仅由 peer_wait 中的 Bob 项目 pc 触发、且 pa 积压已就绪；
        # t=0..60m 竞争期 Alice 在跑的 pa 1 卡任务应累计约 0.986 卡·时进 cuse，t=60m 时 Bob（初始 cuse=0.5）应先跑
        pol = self.pol(own={"pa": "alice", "pb": "bob", "pc": "bob"})
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T + 1, "jobs": [row("b1", 60, vram=30.0, deps=["pre"])]}]
        got, _ = self.sched(lists, {"h1": view((60, 40))}, pol=pol, use={}, cuse={"pb": 0.5},
                            peer_runs=[("pa", 1.0, T, T + 3600, [])], peer_wait={"pc"}, ends={("pb", "pre"): T + 3600})
        self.assertEqual(got, {"b1": (60, 120), "a1": (120, 180)})

    def test_card_share_computed_by_selected_consumer_hardware(self):
        # Codex P2 回归：推演机按自身 40 GiB 卡算 r["cards"]=0.75，但实际选中消费者为 80 GiB 卡（2 张槽位可同卡并行）：
        # 消费者真放行按 30/80 = 0.375 卡计费；Alice 两行（每行 30G、60m）与 Bob 一行（初始 cuse=0.5）竞争时，
        # 第 1 行后 Alice 为 0.375 < Bob 0.5，故 Alice 两行均在 t=0 开跑，Bob 等到 60 分钟后
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        a1 = dict(row("a1", 60, vram=30.0), cards=0.75)
        a2 = dict(row("a2", 60, vram=30.0), cards=0.75)
        b1 = dict(row("b1", 60, vram=30.0), cards=0.75)
        lists = [{"key": "qa", "project": "pa", "par": 2, "since": T, "jobs": [a1, a2]},
                 {"key": "qb", "project": "pb", "par": 1, "since": T + 1, "jobs": [b1]}]
        got, _ = self.sched(lists, {"h80": view((0, 80))}, pol=pol, use={}, cuse={"pb": 0.5})
        self.assertEqual(got, {"a1": (0, 60), "a2": (0, 60), "b1": (60, 120)})
        # 整机独占按消费者 GPU 总数计费：推演机 1 卡（r["cards"]=1.0），实际消费者 4 卡，放行后记 4.0 卡·时
        x1 = dict(row("x1", 60, ngpu=1, vram=10.0, excl="host"), cards=1.0)
        a_next = dict(row("a_next", 60, ngpu=1, vram=30.0), cards=1.0)
        b_next = dict(row("b_next", 60, ngpu=1, vram=30.0), cards=1.0)
        lists2 = [{"key": "qa", "project": "pa", "par": 2, "since": T, "jobs": [x1, a_next]},
                  {"key": "qb", "project": "pb", "par": 1, "since": T + 1, "jobs": [b_next]}]
        got2, _ = self.sched(lists2, {"h4": view((0, 40), (0, 40), (0, 40), (0, 40)), "h1": view((60, 40))},
                             pol=pol, use={}, cuse={"pb": 2.0})
        # t=0 时 Alice 在 4 卡机跑整机独占 x1 计 4.0 卡·时 > Bob 2.0，故 t=60 时 h1 空出先给 Bob
        self.assertEqual(got2["b_next"][0], 60, got2)

    def test_unknown_duration_peer_run_accumulates_full_contended_interval(self):
        # Codex P2 回归：peer_runs 中存在结束时刻为 None 的无估时在跑单卡任务，相邻推演事件相隔 120 分钟（> DEFAULT_CHARGE_MIN）；
        # 过去竞争区间 [0, 120m] 应完整积分进 sim_cacc（不能被 30m 截断），加上未来 30m 预记 Alice 约 2.443 > Bob 约 1.133，应先排 Bob
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T + 1, "jobs": [row("b1", 60, vram=30.0)]}]
        got, _ = self.sched(lists, {"h1": view((120, 40))}, pol=pol, use={}, cuse={"pb": 1.2},
                            peer_runs=[("pa", 1.0, T, None, [])])
        self.assertEqual(got, {"b1": (120, 180), "a1": (180, 240)})

    def test_hw_vram_from_sim_snapshot_ignores_external_deduction(self):
        # 真实 Worker.snapshot → sim_snapshot → shared_room → backlog_sched 链路：80 GiB 卡有 40 GiB 外部占用，
        # sim_snapshot 将准入容量降为 40 GiB，但保留物理总显存 hw_total=80 GiB → shared_room["hw_vram"]=80.0；
        # Alice 两行、Bob 一行均需 15 GiB、60 分钟，Bob 初始 cuse=0.3：真实每行计 15/80=0.1875 卡，故 Alice 两行均在 t=0 开跑，Bob 等 60m
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        w = self.w
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-0", "name": "A100", "total": 81920.0, "free": 40960.0}], "mem": {}, "cpu_quota": None}
        w.other["vram"] = {"GPU-0": 40960.0}
        S = self.m.sim_snapshot(w.snapshot({}), None)
        sr = self.m.shared_room(S, [], T)
        self.assertAlmostEqual(sr["hw_vram"], 80.0)
        lists = [{"key": "qa", "project": "pa", "par": 2, "since": T,
                  "jobs": [row("a1", 60, vram=15.0), row("a2", 60, vram=15.0)]},
                 {"key": "qb", "project": "pb", "par": 1, "since": T + 1,
                  "jobs": [row("b1", 60, vram=15.0)]}]
        got, _ = self.sched(lists, {"h80": sr}, pol=pol, use={}, cuse={"pb": 0.3})
        self.assertEqual(got, {"a1": (0, 60), "a2": (0, 60), "b1": (60, 120)})

    def test_local_book_rows_counted_in_backlog_fair_share(self):
        # 真实 Worker.snapshot → simulate → shared_room → backlog_sched 链路：双卡 40G 机上 Alice 两项本机普通队列任务由 simulate 排进 book（t=0..60m），
        # Alice、Bob 各有一项整机独占积压，Bob 初始 cuse=0.5；book 并入 peer_runs 后，竞争期 Alice 累计约 1.97 卡·时，第 60m 先开 Bob
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        w = self.w
        w.info = {"gpus": [{"i": i, "uuid": "GPU-%d" % i, "name": "A100", "total": 40960.0, "free": 40960.0} for i in range(2)],
                  "mem": {}, "cpu_quota": None}
        raw_snap = w.snapshot({})
        local_qs = [{"key": "lq1", "kind": "queue", "project": "pa", "allowed": None, "since": T,
                     "jobs": [row("l1", 60, vram=30.0)]},
                    {"key": "lq2", "kind": "queue", "project": "pa", "allowed": None, "since": T,
                     "jobs": [row("l2", 60, vram=30.0)]}]
        book = []
        self.m.simulate(T, raw_snap, local_qs, set(), pol=pol, use={}, cuse={"pb": 0.5}, book=book)
        self.assertEqual(len(book), 2)
        sr = self.m.shared_room(self.m.sim_snapshot(raw_snap, None), book, T, nrun=0)
        self.assertEqual(len(sr.get("plan_runs") or ()), 2)
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a_excl", 60, vram=10.0, excl="host")]},
                 {"key": "qb", "project": "pb", "since": T + 1, "jobs": [row("b_excl", 60, vram=10.0, excl="host")]}]
        # 本机与别机统一经 shared_room["plan_runs"] 聚合，不再由调用方另传 book_runs（防重复计账）
        got, _ = self.sched(lists, {"h2": sr}, pol=pol, use={}, cuse={"pb": 0.5})
        self.assertEqual(got, {"b_excl": (60, 120), "a_excl": (120, 180)})

    def test_paused_empty_hosts_list_does_not_trigger_contended(self):
        # Codex P2 回归：所有消费者均被暂停/挡住（hosts=[]）的共享清单保留 stuck 归因，但不触发竞争态；
        # Alice 单卡跑 120m、Alice 积压就绪、Bob pc 积压 120m 后满足且初始 cuse=0.5，另加 Bob 一条 hosts=[] 的暂停清单 pb：
        # 0..120m 实为 Alice 独用（不计人层债），t=120m 应先排 Alice（0.0 < Bob 0.5）
        pol = self.pol(own={"pa": "alice", "pb": "bob", "pc": "bob"})
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qc", "project": "pc", "since": T + 1, "jobs": [row("c1", 60, vram=30.0, deps=["pre"])]},
                 {"key": "qb_paused", "project": "pb", "since": T, "hosts": [], "jobs": [row("b_paused", 60, vram=30.0)]}]
        got, stuck = self.sched(lists, {"h1": view((120, 40))}, pol=pol, use={}, cuse={"pc": 0.5},
                                peer_runs=[("pa", 1.0, T, T + 7200, [])], ends={("pc", "pre"): T + 7200})
        self.assertEqual(got, {"a1": (120, 180), "c1": (180, 240)})
        self.assertIn("qb_paused", stuck)

    def test_satisfied_dep_preserves_since_for_fair_tiebreak(self):
        # 带已满足依赖（ends=0）的积压行保留原排队起点 s["since"]，不被 dep_end 截断到当前时刻 t
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T - 3600, "jobs": [row("b1", 60, vram=30.0, deps=["pre"])]}]
        got, _ = self.sched(lists, {"h1": view((0, 40))}, pol=pol, use={"pa": 0.0, "pb": 0.0}, cuse={"pa": 0.0, "pb": 0.0},
                            ends={("pb", "pre"): 0})
        self.assertEqual(got, {"b1": (0, 60), "a1": (60, 120)})

    def test_future_book_row_activates_at_start_and_charges_contended_span(self):
        # 未来开跑的 book 任务（a=60m, b=120m，1 卡）在 t=0 不提前计账、不触发虚假竞争态；
        # t=60m 开跑时唤醒时钟并进入竞争态，[60m, 120m] 累计约 0.986 卡·时进 cuse，t=120m 卡空出时先排 Bob（初始 cuse=0.5）
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T + 1, "jobs": [row("b1", 60, vram=30.0)]}]
        got, _ = self.sched(lists, {"h1": view((120, 40))}, pol=pol, use={}, cuse={"pb": 0.5},
                            peer_runs=[("pa", 1.0, T + 3600, T + 7200, [])])
        self.assertEqual(got, {"b1": (120, 180), "a1": (180, 240)})

    def test_unknown_duration_charges_default_30min(self):
        # 无估时行（dur=None）放行后按 DEFAULT_CHARGE_MIN（30 分钟）充电，同刻不会把 4 张空卡全扫空给同一人
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        lists = [{"key": "qa", "project": "pa", "par": 4, "since": T,
                  "jobs": [row("a%d" % i, None, vram=30.0) for i in range(1, 5)]},
                 {"key": "qb", "project": "pb", "par": 4, "since": T + 1,
                  "jobs": [row("b%d" % i, None, vram=30.0) for i in range(1, 5)]}]
        got, _ = self.sched(lists, {"h1": view(*([(0, 40)] * 4))}, pol=pol, use={}, cuse={})
        at0 = [n for n, (t0, _) in got.items() if t0 == 0]
        self.assertEqual(sum(1 for n in at0 if n.startswith("a")), 2, got)
        self.assertEqual(sum(1 for n in at0 if n.startswith("b")), 2, got)

    def test_focus_and_project_weight_within_same_person_only(self):
        # 同人（alice）的两个项目 pa1/pa2：focus 令 pa2 先于 pa1，但绝不越过另一人 bob
        pol = self.pol(own={"pa1": "alice", "pa2": "alice", "pb": "bob"})
        lists = [{"key": "qa1", "project": "pa1", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qa2", "project": "pa2", "since": T + 1, "jobs": [row("a2", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T + 2, "jobs": [row("b1", 60, vram=30.0)]}]
        got, _ = self.sched(lists, {"h1": view((0, 40))}, pol=pol, focus={"pa2"},
                            use={"pa1": 2.0, "pa2": 2.0, "pb": 0.0}, cuse={"pa1": 2.0, "pa2": 2.0, "pb": 0.0})
        self.assertEqual(got, {"b1": (0, 60), "a2": (60, 120), "a1": (120, 180)})

    def test_long_waiting_row_keeps_fair_share_order(self):
        # Bob 历史用量高且权重低，即使等满 5 小时也不反超低欠账高权重 Alice（单机与多机 par=4 池均一致）
        pol = self.pol(own={"pa": "alice", "pb": "bob", "pb2": "bob"}, pw={"alice": 4.0, "bob": 1.0})
        lists_a = [{"key": "qa", "project": "pa", "since": T - 60, "jobs": [row("a1", 60, vram=30.0)]},
                   {"key": "qb", "project": "pb", "since": T - 5 * 3600, "jobs": [row("b1", 60, vram=30.0)]}]
        got_a, _ = self.sched(lists_a, {"h1": view((0, 40))}, pol=pol,
                              use={"pa": 0.0, "pb": 20.0}, cuse={"pa": 0.0, "pb": 20.0})
        self.assertEqual(got_a, {"a1": (0, 60), "b1": (60, 120)})

        views_2x2 = {"h1": view((0, 40), (0, 40)), "h2": view((0, 40), (0, 40))}
        lists_b = [
            {"key": "qa", "project": "pa", "par": 4, "since": T - 60, "jobs": [row("a%d" % i, 60, vram=30.0) for i in range(1, 5)]},
            {"key": "qb", "project": "pb", "par": 4, "since": T - 5 * 3600 - 120, "jobs": [row("b%d" % i, 60, vram=30.0) for i in range(1, 5)]},
            {"key": "qb2", "project": "pb2", "par": 2, "since": T - 5 * 3600 - 60, "jobs": [row("b2_%d" % i, 60, vram=30.0) for i in range(1, 3)]},
        ]
        got_b, _ = self.sched(lists_b, views_2x2, pol=pol, use={"pa": 0.0, "pb": 20.0}, cuse={"pa": 0.0, "pb": 20.0})
        at0 = sorted(n for n, (t0, _) in got_b.items() if t0 == 0)
        self.assertEqual(at0, ["a1", "a2", "a3", "a4"], (at0, got_b))

    def test_same_project_multi_par_lanes_balanced_no_eta_jump(self):
        # 修复 2（旧代码必失败）：4 卡池同项目 pa 下两条 par=4 清单 L1（12 行×30m）与 L2（12 行×120m），
        # 分别让 L1 早 10s 与 L2 早 10s 提交：均应稳定 2:2 均衡并发、零数小时 ETA 剧烈跳变（旧代码 L1 首批从 0m 暴跳至 120m、总完工暴跳至 450m）。
        pol = self.pol(own={"pa": "alice"})
        views = {"h1": view(*([(0, 40)] * 4))}
        for s1, s2 in ((T, T + 10), (T + 10, T)):
            lists = [
                {"key": "L1", "project": "pa", "par": 4, "since": s1, "jobs": [row("s%d" % i, 30, vram=30.0) for i in range(1, 13)]},
                {"key": "L2", "project": "pa", "par": 4, "since": s2, "jobs": [row("l%d" % i, 120, vram=30.0) for i in range(1, 13)]},
            ]
            got, stuck = self.sched(lists, views, pol=pol, use={}, cuse={})
            self.assertEqual(stuck, {})
            at0 = [n for n, (t0, _) in got.items() if t0 == 0]
            self.assertEqual(sum(1 for n in at0 if n.startswith("s")), 2, (s1, s2, at0))
            self.assertEqual(sum(1 for n in at0 if n.startswith("l")), 2, (s1, s2, at0))
            l1_end = max(t1 for n, (_, t1) in got.items() if n.startswith("s"))
            l2_end = max(t1 for n, (_, t1) in got.items() if n.startswith("l"))
            self.assertEqual((l1_end, l2_end), (180, 480))

    def test_same_project_three_lanes_remainder_cards_no_serial_collapse(self):
        # 修复 2（5 卡 3 车道余数卡，旧代码必失败）：L1 初始占满 par=4 在跑短任务（剩 20/40/60/80m），另有 10 行 40m 待跑；
        # L2、L3 各有 6 行 120m 长任务；旧代码 L1 新入窗行 row_since 永远晚于 L2/L3 旧窗口行，被压成 1 路完全串行拖到 560m；
        # 接入三元组 lane_load=(active_cards, active_rows, vuse) 后，L1 在 40m 接续且 120m 起多路并行，总完工显著提前（<= 320m）。
        pol = self.pol(own={"pa": "alice"})
        views = {"h1": view((20, 40), (40, 40), (60, 40), (80, 40), (0, 40))}
        lists = [
            {"key": "L1", "project": "pa", "par": 4, "since": T - 600,
             "run": [["pa", "r1", T + 1200], ["pa", "r2", T + 2400], ["pa", "r3", T + 3600], ["pa", "r4", T + 4800]],
             "jobs": [row("s%d" % i, 40, vram=30.0) for i in range(1, 11)]},
            {"key": "L2", "project": "pa", "par": 4, "since": T - 300, "jobs": [row("m%d" % i, 120, vram=30.0) for i in range(1, 7)]},
            {"key": "L3", "project": "pa", "par": 4, "since": T - 290, "jobs": [row("n%d" % i, 120, vram=30.0) for i in range(1, 7)]},
        ]
        got, stuck = self.sched(lists, views, pol=pol, use={}, cuse={})
        self.assertEqual(stuck, {})
        l1_times = sorted((t0, t1) for k, (t0, t1) in got.items() if k.startswith("s"))
        # L1 绝不退化为 1 路完全串行，也不被踢出空等 100 分钟（旧代码推到 180m 才开第一条、420m 完工）
        has_overlap = any(l1_times[i][0] < l1_times[i - 1][1] for i in range(1, len(l1_times)))
        self.assertTrue(has_overlap, l1_times)
        self.assertLessEqual(l1_times[0][0], 100, l1_times)
        self.assertLessEqual(max(t1 for _, t1 in l1_times), 400, l1_times)

    def test_same_project_long_history_no_reverse_stall(self):
        # 10 小时历史长任务反例：L2 初始已在跑 4 条剩 600m 的长任务（高 vuse0），L1 初始 0 在跑；
        # 到 t=600m 4 张卡同时腾空时，因为 active_cards/active_rows 优先于 vuse，L2 立即与 L1 2:2 均衡并发，绝不反向停摆 10 小时。
        pol = self.pol(own={"pa": "alice"})
        views = {"h1": view(*([(600, 40)] * 4))}
        lists = [
            {"key": "L1", "project": "pa", "par": 4, "since": T - 60, "jobs": [row("a%d" % i, 60, vram=30.0) for i in range(1, 9)]},
            {"key": "L2", "project": "pa", "par": 4, "since": T - 120,
             "run": [["pa", "b_run%d" % i, T + 36000, 1.0] for i in range(1, 5)],
             "jobs": [row("b%d" % i, 60, vram=30.0) for i in range(1, 9)]},
        ]
        got, stuck = self.sched(lists, views, pol=pol, use={}, cuse={})
        self.assertEqual(stuck, {})
        at600 = [n for n, (t0, _) in got.items() if t0 == 600]
        self.assertEqual(sum(1 for n in at600 if n.startswith("a")), 2, at600)
        self.assertEqual(sum(1 for n in at600 if n.startswith("b")), 2, at600)

    def test_same_project_late_dep_unlock_vruntime_clamp_and_init_run_preserve(self):
        # 1) 依赖晚解锁唤醒拉齐（min_vruntime）：L1、L2 在 3 卡池跑到 t=120m（各累积多卡·时），
        #    L3 因 after=pa/pre 沉睡至 t=120m 才首次就绪：L3 的 vuse 拉齐到同项目活跃最小 vuse，与 L1/L2 各占 1 卡，绝不暴食全部 3 卡。
        pol = self.pol(own={"pa": "alice"})
        views = {"h1": view(*([(0, 40)] * 3))}
        lists = [
            {"key": "L1", "project": "pa", "par": 3, "since": T, "jobs": [row("a%d" % i, 60, vram=30.0) for i in range(1, 7)]},
            {"key": "L2", "project": "pa", "par": 3, "since": T + 1, "jobs": [row("b%d" % i, 60, vram=30.0) for i in range(1, 7)]},
            {"key": "L3", "project": "pa", "par": 3, "since": T + 2, "jobs": [row("c%d" % i, 60, vram=30.0, deps=["pre"]) for i in range(1, 4)]},
        ]
        got, _ = self.sched(lists, views, pol=pol, ends={("pa", "pre"): T + 7200})
        at120 = [n for n, (t0, _) in got.items() if t0 == 120]
        self.assertEqual(sum(1 for n in at120 if n.startswith("a")), 1, at120)
        self.assertEqual(sum(1 for n in at120 if n.startswith("b")), 1, at120)
        self.assertEqual(sum(1 for n in at120 if n.startswith("c")), 1, at120)

        # 2) 初始满 par 在跑短任务的活跃车道 L_init（run 非空，剩 20m，vuse0 远小于 L_big 在 t=0 吃下的 4.0）不误判为晚解锁车道，
        #    在 t=20m 保留自身较低 vuse0，优先拿到 t=20m 的空卡而不被强行拉高到 L_big 的 vuse。
        views_2 = {"h1": view((20, 40), (0, 40), (0, 40), (20, 40))}
        lists_2 = [
            {"key": "L_init", "project": "pa", "par": 1, "since": T + 100,
             "run": [["pa", "ir1", T + 1200, 1.0]], "jobs": [row("i1", 60, vram=30.0), row("i2", 60, vram=30.0)]},
            {"key": "L_big", "project": "pa", "par": 4, "since": T,
             "jobs": [row("g%d" % i, 120, vram=30.0) for i in range(1, 6)]},
        ]
        got2, _ = self.sched(lists_2, views_2, pol=pol)
        self.assertEqual(got2["i1"][0], 20, got2)

    def test_same_project_cross_user_recovery_cpu_and_legacy_3tuple_run(self):
        # 1) 跨用户优先与竞争结束平滑恢复：高权重 Bob 在 t=0..60m 抢占 2 卡，Alice 同项目两条 par=4 清单 L1/L2 共享剩余 2 卡（1:1）；
        #    Bob 跑完后 t=60m 起 4 卡全部回归 Alice，L1/L2 立刻 2:2 平滑并行，不退化为串行且不破坏跨人权重优先级。
        pol = self.pol(own={"pa": "alice", "pb": "bob"}, pw={"alice": 1.0, "bob": 4.0})
        views = {"h1": view(*([(0, 40)] * 4))}
        lists = [
            {"key": "Lb", "project": "pb", "par": 2, "since": T + 5, "jobs": [row("b1", 60, vram=30.0), row("b2", 60, vram=30.0)]},
            {"key": "L1", "project": "pa", "par": 4, "since": T, "jobs": [row("a1_%d" % i, 60, vram=30.0) for i in range(1, 5)]},
            {"key": "L2", "project": "pa", "par": 4, "since": T + 1, "jobs": [row("a2_%d" % i, 60, vram=30.0) for i in range(1, 5)]},
        ]
        got, _ = self.sched(lists, views, pol=pol, use={"pa": 4.0, "pb": 0.0}, cuse={"pa": 4.0, "pb": 0.0})
        at0 = [n for n, (t0, _) in got.items() if t0 == 0]
        at60 = [n for n, (t0, _) in got.items() if t0 == 60]
        self.assertEqual(sum(1 for n in at0 if n.startswith("b")), 2, at0)
        self.assertEqual(sum(1 for n in at0 if n.startswith("a1_")), 1, at0)
        self.assertEqual(sum(1 for n in at0 if n.startswith("a2_")), 1, at0)
        self.assertEqual(sum(1 for n in at60 if n.startswith("a1_")), 2, at60)
        self.assertEqual(sum(1 for n in at60 if n.startswith("a2_")), 2, at60)

        # 2) 纯 CPU 多并行清单均衡 + 旧版 3 元组 run 兼容（不抛解包异常、正常写 after）
        views_cpu = {"h1": view(cpu=4.0, cap=4.0)}
        lists_cpu = [
            {"key": "C1", "project": "pa", "par": 4, "since": T, "hosts": ["h1"], "run": [["pa", "old1", T + 600]],
             "jobs": [row("c1_%d" % i, 30, ngpu=0, vram=0.0, cpus=1.0) for i in range(1, 5)]},
            {"key": "C2", "project": "pa", "par": 4, "since": T + 1, "hosts": ["h1"], "run": [],
             "jobs": [row("c2_%d" % i, 30, ngpu=0, vram=0.0, cpus=1.0) for i in range(1, 5)]},
        ]
        out_cpu, stuck_cpu = self.m.backlog_sched(T, lists_cpu, views_cpu, pol=pol)
        self.assertEqual(stuck_cpu, {})
        self.assertEqual(len(out_cpu), 8)
        at0_c = [e["name"] for e in out_cpu if e["t0"] == T]
        self.assertEqual(sum(1 for n in at0_c if n.startswith("c1_")), 2, at0_c)
        self.assertEqual(sum(1 for n in at0_c if n.startswith("c2_")), 2, at0_c)

    def test_lane_load_never_crosses_person_or_project_boundary(self):
        # #877 预审 P1/P2 回归（459e72c 必失败）：lane_load 必须严格限定在胜出项目与同梯队内部，绝不跨人/跨项目翻转排序！
        # 1) 跨人异权平手：Bob(pw=2, w=2, since=T-600) 占 2 卡（cuse/pw=1.0, use/w=1.0）vs Alice(pw=1, w=1, since=T) 占 1 卡（1.0），
        #    4 卡池剩 1 张空卡 → 必选先到 10 分钟的 Bob，绝不因 active_cards (1 < 2) 翻转给 Alice。
        pol1 = self.pol(own={"pa": "alice", "pb": "bob"}, pw={"alice": 1.0, "bob": 2.0}, w={"pa": 1.0, "pb": 2.0})
        v1 = {"h1": view((60, 40), (60, 40), (60, 40), (0, 40))}
        lists1 = [
            {"key": "lb", "project": "pb", "par": 4, "since": T - 600,
             "run": [["pb", "br1", T + 3600, 1.0], ["pb", "br2", T + 3600, 1.0]], "jobs": [row("b_1", 60, vram=30.0)]},
            {"key": "la", "project": "pa", "par": 4, "since": T,
             "run": [["pa", "ar1", T + 3600, 1.0]], "jobs": [row("a_1", 60, vram=30.0)]},
        ]
        got1, _ = self.sched(lists1, v1, pol=pol1, use={"pb": 2.0, "pa": 1.0}, cuse={"pb": 2.0, "pa": 1.0})
        self.assertEqual((got1["b_1"][0], got1["a_1"][0]), (0, 60), got1)

        # 2) 同人异权两项目平手：Alice 下 pa1(w=2, since=T-600) 占 2 卡 vs pa2(w=1, since=T) 占 1 卡（use/w 同为 1.0）→ 必选先到 pa1。
        pol2 = self.pol(own={"pa1": "alice", "pa2": "alice"}, w={"pa1": 2.0, "pa2": 1.0})
        lists2 = [
            {"key": "l1", "project": "pa1", "par": 4, "since": T - 600,
             "run": [["pa1", "r1", T + 3600, 1.0], ["pa1", "r2", T + 3600, 1.0]], "jobs": [row("a1_1", 60, vram=30.0)]},
            {"key": "l2", "project": "pa2", "par": 4, "since": T,
             "run": [["pa2", "r3", T + 3600, 1.0]], "jobs": [row("a2_1", 60, vram=30.0)]},
        ]
        got2, _ = self.sched(lists2, v1, pol=pol2, use={"pa1": 2.0, "pa2": 1.0}, cuse={"pa1": 2.0, "pa2": 1.0})
        self.assertEqual((got2["a1_1"][0], got2["a2_1"][0]), (0, 60), got2)

        # 3) 同权 use=0 混排：pa1(since=T-600) 跑着 1 个纯 CPU 预处理并等 GPU 卡，pa2(since=T) 空跑 → 必选先到 pa1 拿 GPU 卡。
        pol3 = self.pol(own={"pa1": "alice", "pa2": "bob"})
        lists3 = [
            {"key": "l1", "project": "pa1", "par": 2, "since": T - 600,
             "run": [["pa1", "cpu_pre", T + 3600, 0.0]], "jobs": [row("p1_gpu", 60, vram=30.0)]},
            {"key": "l2", "project": "pa2", "par": 2, "since": T,
             "run": [], "jobs": [row("p2_gpu", 60, vram=30.0)]},
        ]
        got3, _ = self.sched(lists3, {"h1": view((0, 40))}, pol=pol3, use={}, cuse={})
        self.assertEqual((got3["p1_gpu"][0], got3["p2_gpu"][0]), (0, 60), got3)

        # 4) 跨人纯 CPU 拆清单（Sybil 防护）：Bob 1 条早交清单（T-600, par=4）vs Alice 晚交拆 3 条清单（T+1..3），
        #    4 核纯 CPU 池必须全部按先来先跑给 Bob，绝不让 Alice 靠拆清单抢走 3/4 核。
        pol4 = self.pol(own={"pa": "alice", "pb": "bob"})
        lists4 = [
            {"key": "lb", "project": "pb", "par": 4, "since": T - 600,
             "jobs": [row("b%d" % i, 60, ngpu=0, vram=0.0, cpus=1.0) for i in range(1, 5)]},
            {"key": "la1", "project": "pa", "par": 2, "since": T + 1, "jobs": [row("a1_1", 60, ngpu=0, vram=0.0, cpus=1.0)]},
            {"key": "la2", "project": "pa", "par": 2, "since": T + 2, "jobs": [row("a2_1", 60, ngpu=0, vram=0.0, cpus=1.0)]},
            {"key": "la3", "project": "pa", "par": 2, "since": T + 3, "jobs": [row("a3_1", 60, ngpu=0, vram=0.0, cpus=1.0)]},
        ]
        got4, _ = self.sched(lists4, {"h1": view(cpu=4.0, cap=4.0)}, pol=pol4, use={}, cuse={})
        at0_4 = sorted(n for n, (t0, _) in got4.items() if t0 == 0)
        self.assertEqual(at0_4, ["b1", "b2", "b3", "b4"], got4)

    def test_legacy_3tuple_run_def_cards_and_dormant_vmin_exclusion(self):
        # #877 预审 P2 + 顺手加固回归（459e72c 必失败）：
        # 1) 3 元组 run 缺省 def_cards：L1 首行是纯 CPU 行（cards=0）、后续是 GPU 行（且测试 GPU 行未填 cards 字段时回退 ngpu），
        #    L1 已有 2 条 3 元组在跑、L2 0 在跑、4 卡池剩 2 空卡 → L1 active_cards > 0，2 张空卡全部给 L2 达成 2:2 均衡（旧版错排 3:1）。
        pol = self.pol(own={"pa": "alice"})
        views_2free = {"h1": view((60, 40), (60, 40), (0, 40), (0, 40), cpu=16.0, cap=16.0)}
        gpu_no_cards = dict(row("g2", 60, vram=30.0))
        gpu_no_cards.pop("cards", None)
        lists_mix = [
            {"key": "L1", "project": "pa", "par": 4, "since": T - 600,
             "run": [["pa", "r1", T + 3600], ["pa", "r2", T + 3600]],
             "jobs": [row("c_first", 60, ngpu=0, vram=0.0, cpus=1.0), gpu_no_cards]},
            {"key": "L2", "project": "pa", "par": 4, "since": T,
             "run": [], "jobs": [row("l1", 60, vram=30.0), row("l2", 60, vram=30.0)]},
        ]
        got_mix, _ = self.sched(lists_mix, views_2free, pol=pol)
        self.assertEqual((got_mix["l1"][0], got_mix["l2"][0]), (0, 0), got_mix)

        # 2) vmin 拉齐排除依赖受阻且无在跑的休眠车道：
        #    3 卡池上 L_dormant 在 t=0 仅跑 1 条 60m 短任务后卡在远期依赖（t=600m）进入休眠（vuse 停留在低位）；
        #    L_act 在 t=0..120m 持续跑满余卡（vuse 累积显著高于休眠车道）；
        #    L_late 在 t=120m 解锁时，vmin 只看活跃的 L_act 而不被休眠的 L_dormant 拉低：
        #    t=120m 3 张空卡平局时，更早的 L_act 拿 2 张、晚解锁的 L_late 拿 1 张（若未排除休眠车道，L_late 会靠低 vuse 抢走第 3 卡变 2:1 偏斜）。
        views_3 = {"h1": view((0, 40), (0, 40), (0, 40))}
        lists_v = [
            {"key": "L_dormant", "project": "pa", "par": 1, "since": T,
             "jobs": [row("d1", 60, vram=30.0), row("d2", 60, vram=30.0, deps=["far_dep"])]},
            {"key": "L_act", "project": "pa", "par": 3, "since": T + 1,
             "jobs": [row("a%d" % i, 60, vram=30.0) for i in range(1, 9)]},
            {"key": "L_late", "project": "pa", "par": 3, "since": T + 2,
             "jobs": [row("w%d" % i, 60, vram=30.0, deps=["mid_dep"]) for i in range(1, 4)]},
        ]
        got_v, _ = self.sched(lists_v, views_3, pol=pol, ends={("pa", "mid_dep"): T + 7200, ("pa", "far_dep"): T + 36000})
        at120 = sorted(n for n, (t0, _) in got_v.items() if t0 == 120)
        self.assertEqual(sum(1 for n in at120 if n.startswith("a")), 2, (at120, got_v))
        self.assertEqual(sum(1 for n in at120 if n.startswith("w")), 1, (at120, got_v))


class PoolForecastFairIntegrationTest(UnitBase, LargeTest):
    """#799 真实上游多主机集成测试：两台池成员主机经真实 sched.json（owner + person_weight + pool_hosts）与 Worker.tick 产出 plan，
    验证共享清单积压推演按人合并同人多清单与人员权重生效。"""

    GPUS = {"a": "GPU-a0:40960:40960,GPU-a1:40960:40960", "b": "GPU-b0:40960:40960,GPU-b1:40960:40960"}

    def setUp(self):
        super().setUp()
        self.ws = [self.hosts.worker(h) for h in ("a", "b")]
        sched_cfg = dict(POOL, pool_hosts=["a", "b"],
                         owner={"pa1": "alice", "pa2": "alice", "pa3": "alice", "pb": "bob"},
                         person_weight={"alice": 1.0, "bob": 2.0})
        for w in self.ws:
            write_atomic(Path(w.p.sched), json.dumps(sched_cfg))
        env = mock.patch.dict(os.environ, LABMON_GPU_APPS="")
        env.start()
        self.addCleanup(env.stop)

    def shared(self, name, proj, lines, par):
        q, = self.hosts.queues({name: ["# labmon: par=%d" % par] + lines}, proj)
        d = self.hosts.home / "hosts" / "pool:a100" / "shared"
        d.mkdir(parents=True, exist_ok=True)
        (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": proj}))
        os.makedirs(q["state"], exist_ok=True)

    def tick(self, w):
        with mock.patch.dict(os.environ, LABMON_GPUS=self.GPUS[w.host]):
            w.peer_t, w.plan_key = 0, None
            w.tick(w.registry(), True)
        return json.loads(Path(w.p.status).read_text())

    def test_real_worker_plan_merges_person_and_applies_weights(self):
        # a 上有一条纯 CPU 前置任务 n0（跑 60 分钟），所有共享积压行 after=pa1/n0，使所有积压行在 t=60 同一刻竞争 4 张 40G 卡：
        # Alice 提交 3 条清单（pa1/pa2/pa3，权重 1），Bob 提交 1 条清单（pb，权重 2，par=4）；
        # 若未按人合并且忽略权重，Alice 会拿 3 张、Bob 仅拿 1 张；接入公平份额后，t=60 时 Bob 应拿到 >= 2 张卡（实际 3 或 2 张，不小于 Alice）
        self.hosts.queues({"n": ["n0|%s   # gpus=0 cpus=1 est_min=60" % gate(self.d, "gn0")]}, "pa1")
        self.hosts.register("a", "n", "pa1")
        for i in range(1, 4):
            self.shared("sa%d" % i, "pa%d" % i, ["a%d_1|true   # vram=30 est_min=60 after=pa1/n0" % i,
                                                 "a%d_2|true   # vram=30 est_min=60 after=pa1/n0" % i], par=2)
        self.shared("sb", "pb", ["b%d|true   # vram=30 est_min=60 after=pa1/n0" % i for i in range(1, 5)], par=4)
        for _ in range(3):
            st = {w.host: self.tick(w) for w in self.ws}
        now, t0 = self.hosts.now(), {}
        for s in st.values():
            for ln in s["plan"]["lanes"]:
                for j in ln["jobs"]:
                    if not j.get("run") and j["name"] != "n0":
                        t0[j["name"]] = min(t0.get(j["name"], j["t0"]), j["t0"])
        at60 = [n for n, v in t0.items() if round((v - now) / 60) == 60]
        bob_n = sum(1 for n in at60 if n.startswith("b"))
        alice_n = sum(1 for n in at60 if n.startswith("a"))
        self.assertEqual(len(at60), 4, t0)
        self.assertGreaterEqual(bob_n, 2, (at60, t0))
        self.assertGreaterEqual(bob_n, alice_n, (at60, t0))

    def test_local_private_wait_triggers_contended_in_backlog_plan(self):
        # 独立预审 P2 回归（真实双机 Worker.tick）：a（2 卡 fc 机）跑 Alice 2 张卡 60m + 本机私有队列 Bob b_local 等卡，
        # b（1 卡）跑 Alice 1 张卡 70m；共享清单 Alice a_bl 就绪、Bob b_bl after=pa1/a_run1（60m 后满足）。
        # 本机私有队列 Bob 等卡应合入 backlog_sched 的 peer_wait，使 t=0..60m 处于竞争态、Alice 累计 ~3 卡·时，
        # 从而在 t=60m 空卡优先分给 Bob 的 b_bl（而非反过来先给 Alice a_bl）
        self.GPUS = {"a": "GPU-a0:40960:40960,GPU-a1:40960:40960", "b": "GPU-b0:40960:40960"}
        sched_cfg = dict(POOL, pool_hosts=["a", "b"], owner={"pa1": "alice", "pb": "bob"}, person_weight={"alice": 1.0, "bob": 1.0})
        for w in self.ws:
            write_atomic(Path(w.p.sched), json.dumps(sched_cfg))
        self.hosts.queues({"ar1": ["a_run1|%s   # vram=30 est_min=60" % gate(self.d, "gar1")],
                           "ar2": ["a_run2|%s   # vram=30 est_min=60" % gate(self.d, "gar2")],
                           "br": ["a_runb|%s   # vram=30 est_min=70" % gate(self.d, "garb")]}, "pa1")
        self.hosts.queues({"bl": ["b_local|%s   # vram=30 est_min=60" % gate(self.d, "gbl")]}, "pb")
        self.hosts.register("a", "ar1", "pa1")
        self.hosts.register("a", "ar2", "pa1")
        self.hosts.register("a", "bl", "pb")
        self.hosts.register("b", "br", "pa1")
        self.shared("sa_bl", "pa1", ["a_bl|true   # vram=30 est_min=60"], par=1)
        self.shared("sb_bl", "pb", ["b_bl|true   # vram=30 est_min=60 after=pa1/a_run1"], par=1)
        for _ in range(3):
            st = {w.host: self.tick(w) for w in self.ws}
        now, t0 = self.hosts.now(), {}
        for s in st.values():
            for ln in s["plan"]["lanes"]:
                for j in ln["jobs"]:
                    if not j.get("run") and j["name"] in ("a_bl", "b_bl"):
                        t0[j["name"]] = min(t0.get(j["name"], j["t0"]), j["t0"])
        self.assertIn("a_bl", t0)
        self.assertIn("b_bl", t0)
        self.assertEqual(round((t0["b_bl"] - now) / 60), 60, t0)
        self.assertEqual(round((t0["a_bl"] - now) / 60), 70, t0)

    def test_real_pool_peer_contention_ends_refreshes_within_15s_and_balances_lanes(self):
        # #877 真实双主机集成测试（Hosts + 真实 sched.json + Worker.tick）：
        # 两台池成员主机 a（2 卡，积压推演机）、b（2 卡），b 上先运行 Bob 两张 40G 满卡任务（60m），
        # Alice 在同项目 pa1 下有两条 par=4 共享清单 sa1（30m）与 sa2（120m）。
        # 验证：1) 竞争期内 sa1/sa2 均衡分卡；2) Bob 在 b 跑完后，仅推进时钟 PEER_EVERY_POOL=15s（远小于 FORECAST_EVERY=120s），
        # 不清 w.plan_key 也不清 w.peer_t，a 下一轮 tick 立即自动刷新 plan 并按 4 卡 2:2 均衡排布；
        # 3) 稳态再推进 15s（无新变更），a 命中 plan_key 缓存不重推（plan["t"] 不变，零缓存打穿）。
        self._prepare_competing_pool()
        for _ in range(3):
            st = {w.host: self.tick(w) for w in self.ws}
        wa, wb = self.ws
        fc_host = next(h for h, s in st.items() if any(sl.get("fc") for sl in s.get("shared_lists") or []))
        wfc = wa if fc_host == "a" else wb
        t_before = st[fc_host]["plan"]["t"]
        t0_before = {}
        for ln in st[fc_host]["plan"]["lanes"]:
            for j in ln["jobs"]:
                if not j.get("run") and j["name"] != "n0":
                    t0_before[j["name"]] = j["t0"]
        # 竞争期内 b 的 2 张卡被 Bob 占满 60m，t=5m 时只有 a 的 2 张卡可用：sa1 与 sa2 各占 1 卡（其余 2 行要等 60m）
        at5_before = [n for n, v in t0_before.items() if round((v - self.hosts.now()) / 60) == 5]
        self.assertEqual(sum(1 for n in at5_before if n.startswith("s")), 1, (at5_before, t0_before))
        self.assertEqual(sum(1 for n in at5_before if n.startswith("l")), 1, (at5_before, t0_before))

        self._finish_peer_jobs(wb)

        # 仅推进逻辑时钟 PEER_EVERY_POOL=15s（不清 wfc.plan_key 也不清 wfc.peer_t）：wfc 必须当轮自动刷新 plan！
        t_step1 = self.hosts.advance(self.m.PEER_EVERY_POOL + 1.0)
        # 同步刷新 b 的状态时间戳，避免在逻辑时钟推进后被判定为过期
        with mock.patch.dict(os.environ, LABMON_GPUS=self.GPUS["b"]):
            wb.tick(wb.registry(), False)
        with mock.patch.dict(os.environ, LABMON_GPUS=self.GPUS[wfc.host]):
            wfc.tick(wfc.registry(), False)
        st_after = json.loads(Path(wfc.p.status).read_text())
        t_after = st_after["plan"]["t"]
        self.assertGreater(t_after, t_before, "同伴机竞争方跑完后推进 15s 应立即刷新推演，而非拖到 FORECAST_EVERY=120s")
        t0_after = {}
        for ln in st_after["plan"]["lanes"]:
            for j in ln["jobs"]:
                if not j.get("run") and j["name"] != "n0":
                    t0_after[j["name"]] = j["t0"]
        # 4 卡全部释放，n0 结束（~5m）时 sa1 与 sa2 立刻 2:2 均衡上卡（4 行全部 ~5m 开跑，无需等 60m）
        self.assertEqual(len(t0_after), 8, t0_after)
        at5_after = [n for n, v in t0_after.items() if round((v - t_step1) / 60) <= 6]
        self.assertEqual(sum(1 for n in at5_after if n.startswith("s")), 2, (at5_after, t0_after))
        self.assertEqual(sum(1 for n in at5_after if n.startswith("l")), 2, (at5_after, t0_after))

        # 稳态再推进 15s（< FORECAST_EVERY 且无新变更）：wfc 必须命中缓存、plan["t"] 保持不变（零缓存打穿）
        self.hosts.advance(self.m.PEER_EVERY_POOL + 1.0)
        with mock.patch.dict(os.environ, LABMON_GPUS=self.GPUS["b"]):
            wb.tick(wb.registry(), False)
        with mock.patch.dict(os.environ, LABMON_GPUS=self.GPUS[wfc.host]):
            wfc.tick(wfc.registry(), False)
        st_steady = json.loads(Path(wfc.p.status).read_text())
        self.assertEqual(st_steady["plan"]["t"], t_after, "稳态推进 15s 不应打穿 plan_key 缓存")

    def _prepare_competing_pool(self):
        sched_cfg = dict(POOL, pool_hosts=["a", "b"], owner={"pa1": "alice", "pb": "bob"}, person_weight={"alice": 1.0, "bob": 1.0})
        for w in self.ws:
            write_atomic(Path(w.p.sched), json.dumps(sched_cfg))
        self.hosts.queues({"br1": ["b_run1|%s   # vram=30 est_min=60" % gate(self.d, "gbr877_1")],
                           "br2": ["b_run2|%s   # vram=30 est_min=60" % gate(self.d, "gbr877_2")]}, "pb")
        self.hosts.register("b", "br1", "pb")
        self.hosts.register("b", "br2", "pb")
        # 用前置纯 CPU 依赖让积压行留在共享积压推演中，同时清晰观测 b 空卡前后 sa1/sa2 的 ETA 变化
        self.hosts.queues({"n": ["n0|%s   # gpus=0 cpus=1 est_min=5" % gate(self.d, "gn877")]}, "pa1")
        self.hosts.register("a", "n", "pa1")
        self.shared("sa1", "pa1", ["s%d|true   # vram=30 est_min=30 after=pa1/n0" % i for i in range(1, 5)], par=4)
        self.shared("sa2", "pa1", ["l%d|true   # vram=30 est_min=120 after=pa1/n0" % i for i in range(1, 5)], par=4)

    def _finish_peer_jobs(self, wb):
        # 结束 b 上 Bob 的两项任务，并让 b 正常写回最新 status.json 与 usage.jsonl
        for gname in ("gbr877_1", "gbr877_2"):
            release(self.d, gname)

        def settled():
            with mock.patch.dict(os.environ, LABMON_GPUS=self.GPUS["b"]):
                wb.tick(wb.registry(), False)
            return not wb.running

        self.assertTrue(wait_until(settled), "同伴机任务没有收尾")
        self.assertEqual(wb.running, {})


class BacklogFairPerfTest(UnitBase, MediumTest):
    """#799 最坏规模性能回归测试：6 台 × 8 卡（48 卡）、20 条共享清单 × 20 行（400 行积压）、5 人不同权重竞争，
    验证接入两层公平份额与动态竞争态后单轮 backlog_sched 仍在亚秒级完成。"""

    def test_worst_case_scale_under_budget(self):
        people = ["u%d" % i for i in range(5)]
        own = {"p%d" % i: people[i % len(people)] for i in range(20)}
        pw = {"u0": 2.0, "u1": 1.5, "u2": 1.0, "u3": 1.0, "u4": 0.5}
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": own, "pw": pw}
        views = {"h%d" % h: view(*([(h * 5, 80)] * 8), cpu=64.0, cap=64.0) for h in range(6)}
        lists = [{"key": "q%02d" % i, "project": "p%d" % i, "par": 4, "since": T + i, "run": [], "hosts": sorted(views),
                  "jobs": [row("j%02d_%02d" % (i, j), 30 + (j % 3) * 15, vram=30.0) for j in range(20)]}
                 for i in range(20)]
        peer_runs = [("p%d" % i, 1.0, T - 600, T + 1800 + i * 60, [[T - 600, T]]) for i in range(10)]
        t0 = time.process_time()
        out, stuck = self.m.backlog_sched(T, lists, views, pol=pol, use={"p0": 4.0, "p1": 2.0}, cuse={"p0": 2.0, "p1": 1.0}, peer_runs=peer_runs)
        took = time.process_time() - t0
        self.assertEqual(len(out), 400)
        self.assertEqual(stuck, {})
        self.assertLess(took, 5.0, "400 行最坏规模单轮耗时 %.3fs 超过 5.0s 预算" % took)

    def test_multi_user_worst_case_perf_and_fair_order(self):
        # 6 台 × 8 卡、20 条清单 × 20 行（400 行）：高欠账低权重 u4 虽等满 5h，首刻 8 空卡仍全归高权重零占用用户，且全量推演耗时充裕
        people = ["u%d" % i for i in range(5)]
        own = {"p%d" % i: people[i % len(people)] for i in range(20)}
        pw = {"u0": 4.0, "u1": 2.0, "u2": 1.0, "u3": 1.0, "u4": 0.5}
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": own, "pw": pw}
        views = {"h%d" % h: view(*([(h * 5, 80)] * 8), cpu=64.0, cap=64.0) for h in range(6)}
        lists = [{"key": "q%02d" % i, "project": "p%d" % i, "par": 4,
                  "since": T - 5 * 3600 if i % 5 == 4 else T - 60 + i, "run": [], "hosts": sorted(views),
                  "jobs": [row("j%02d_%02d" % (i, j), 30 + (j % 3) * 15, vram=30.0) for j in range(20)]}
                 for i in range(20)]
        t0 = time.process_time()
        out, stuck = self.m.backlog_sched(T, lists, views, pol=pol, use={"p4": 50.0, "p9": 50.0}, cuse={"p4": 50.0, "p9": 50.0})
        took = time.process_time() - t0
        self.assertEqual(len(out), 400)
        self.assertEqual(stuck, {})
        at0_u4 = [e for e in out if e["t0"] == T and own[e["project"]] == "u4"]
        self.assertEqual(len(at0_u4), 0, at0_u4)
        self.assertLess(took, 5.0, "400 行最坏规模单轮耗时 %.3fs 超过 5.0s 预算" % took)

    def test_backlog_zero_vram_plan_runs_keeps_fair_order(self):
        # shared_room 对未来 ngpu>0、vram=0 GPU 计划行上报 cards=0.0 的 plan_runs，不污染公平份额记账
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"lo": "u_lo", "lo_peer": "u_lo", "hi": "u_hi"}, "pw": {"u_hi": 4.0, "u_lo": 1.0}}
        lists = [
            {"key": "q_lo", "project": "lo", "par": 1, "since": T - 5 * 3600, "run": [], "hosts": ["h1"], "jobs": [row("lo1", 30, vram=30.0)]},
            {"key": "q_hi", "project": "hi", "par": 1, "since": T - 60, "run": [], "hosts": ["h1"], "jobs": [row("hi1", 30, vram=30.0)]},
        ]
        w = self.w
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-0", "name": "A100", "total": 40960.0, "free": 40960.0}], "mem": {}, "cpu_quota": None}
        book_zero = [{"key": "z1", "lane": "z1", "name": "z1", "project": "lo_peer", "t0": T + 600, "t1": T + 2400,
                      "gpus": ["GPU-0"], "vram": {"GPU-0": 0.0}, "ram": 1.0, "cpu": 1.0, "ngpu": 1, "excl": None,
                      "tag": None, "hold": False, "cards": 0.0, "use": {}}]
        sr_peer = self.m.shared_room(self.m.sim_snapshot(w.snapshot({}), None), book_zero, T, nrun=0)
        self.assertEqual(sr_peer.get("plan_runs"), [["lo_peer", 0.0, T + 600, T + 2400]])
        out, _ = self.m.backlog_sched(
            T, lists, {"h1": view((20, 40)), "h_peer": sr_peer}, pol=pol, use={"lo": 20.0, "hi": 0.0}, cuse={"lo": 20.0, "hi": 0.0},
        )
        m = {e["name"]: (e["t0"] - T) / 60 for e in out}
        self.assertEqual((m["hi1"], m["lo1"]), (20.0, 50.0))

    def test_backlog_parallel_window_preserves_unlaunched_row_since(self):
        # par=2 混合共享清单：cpu_a 开跑不重置同窗口 gpu_b 的等待起点；同等份额下 gpu_b 凭旧 since 先于 hi_gpu，
        # 随后按充电公平份额交替推进（gpu_b 跑 30m 后 hi_gpu 跑 60m，t=100m 时 lo 用量更低先跑 gpu_c）
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"lo": "u_lo", "hi": "u_hi"}, "pw": {"u_hi": 1.0, "u_lo": 1.0}}
        lists = [
            {"key": "q_lo", "project": "lo", "par": 2, "since": T - 3600, "run": [], "hosts": ["h1"],
             "jobs": [row("cpu_a", 120, ngpu=0, vram=0.0), row("gpu_b", 30, vram=30.0), row("gpu_c", 30, vram=30.0)]},
            {"key": "q_hi", "project": "hi", "par": 1, "since": T - 60, "run": [], "hosts": ["h1"],
             "jobs": [row("hi_gpu", 60, vram=30.0), row("hi_gpu2", 60, vram=30.0)]},
        ]
        out, _ = self.m.backlog_sched(
            T, lists, {"h1": view((10, 40), cpu=8.0, cap=8.0)},
            pol=pol, use={"lo": 0.0, "hi": 0.0}, cuse={"lo": 0.0, "hi": 0.0},
        )
        m = {e["name"]: (e["t0"] - T) / 60 for e in out}
        self.assertEqual((m["cpu_a"], m["gpu_b"], m["hi_gpu"], m["gpu_c"], m["hi_gpu2"]), (0.0, 10.0, 40.0, 100.0, 130.0))

        # 同时验证固有死依赖跳格与行级 row_since 兼容：首行 dead_row 跳过占格，cpu_a 与 gpu_b 正常建立行级起点且保留
        lists_dead = [
            {"key": "q_lo", "project": "lo", "par": 2, "since": T - 3600, "run": [], "hosts": ["h1"],
             "jobs": [row("dead_row", 30, vram=30.0, deps=["failed_pre"]),
                      row("cpu_a", 120, ngpu=0, vram=0.0), row("gpu_b", 30, vram=30.0)]},
            {"key": "q_hi", "project": "hi", "par": 1, "since": T - 60, "run": [], "hosts": ["h1"],
             "jobs": [row("hi_gpu", 60, vram=30.0)]},
        ]
        out_d, _ = self.m.backlog_sched(
            T, lists_dead, {"h1": view((10, 40), cpu=8.0, cap=8.0)},
            pol=pol, use={"lo": 0.0, "hi": 0.0}, cuse={"lo": 0.0, "hi": 0.0},
            dead={("lo", "failed_pre")},
        )
        md = {e["name"]: (e["t0"] - T) / 60 for e in out_d}
        self.assertEqual((md["cpu_a"], md["gpu_b"], md["hi_gpu"]), (0.0, 10.0, 40.0))

        self._assert_backlog_wait_origins(pol)

    def _assert_backlog_wait_origins(self, pol):
        # 预审 P1 回归：backlog_sched 中上游 job_a 初始 ends 估晚（+60m），实际 +10m 提前完工 →
        # 下游 job_b 绝不因 d > t 提前锁死 row_since，必须在 +10m 立即开跑！
        lists_early = [
            {"key": "q1", "project": "lo", "par": 1, "since": T, "run": [], "hosts": ["h1"], "jobs": [row("job_a", 10, vram=20.0)]},
            {"key": "q2", "project": "hi", "par": 1, "since": T, "run": [], "hosts": ["h1"], "jobs": [row("job_b", 10, vram=20.0, deps=["lo/job_a"])]},
        ]
        out_e, _ = self.m.backlog_sched(
            T, lists_early, {"h1": view((0, 40), (0, 40))},
            ends={("lo", "job_a"): T + 3600}, pol=pol,
        )
        me = {e["name"]: (e["t0"] - T) / 60 for e in out_e}
        self.assertEqual((me["job_a"], me["job_b"]), (0.0, 10.0))

        # 预审 P2 回归：backlog_sched 中清单初始 run 占满 par（t=0 时 win=[]），1m 后结束腾出窗口，
        # 显式 row_since 中已等 1h 的 lo_wait 仍准确读出等待起点（不被 init_done 门控抹平），同等份额下先于 hi_new 开跑！
        lists_rs = [
            {"key": "q_lo", "project": "lo", "par": 1, "since": T, "run": [["lo", "prev_run", T + 60]], "hosts": ["h1"],
             "row_since": {"lo_wait": T - 3600}, "jobs": [row("lo_wait", 30, vram=30.0)]},
            {"key": "q_hi", "project": "hi", "par": 1, "since": T - 30, "run": [], "hosts": ["h1"],
             "jobs": [row("hi_new", 30, vram=30.0)]},
        ]
        out_r, _ = self.m.backlog_sched(
            T, lists_rs, {"h1": view((1, 40))},
            pol=pol, use={"lo": 0.0, "hi": 0.0}, cuse={"lo": 0.0, "hi": 0.0},
        )
        mr = {e["name"]: (e["t0"] - T) / 60 for e in out_r}
        self.assertEqual((mr["lo_wait"], mr["hi_new"]), (1.0, 31.0))


class EtaP0HeteroAndFallbackTest(UnitBase, MediumTest):
    """Issue #920 阶段 P0 端到端集成与性能回归测试：
    1. 推演释放层 t1=None 统计寿命兜底（不改真准入 run_end / host_ready_wait 保守契约）；
    2. shared_room 补 model 按目标物理机型号与跨卡型 speed_ratio(B/A) 估时并对齐 cut；
    3. 全池汇聚在跑进度 running[].prog_min；
    4. Top 瓶颈归因 eta_reasons 输出；
    5. 4 主机 1600 任务异构池性能回归基准。"""

    def _hosts_pool(self, spec):
        hs = Hosts(self.d)
        self.addCleanup(hs.close)
        for h, mod in spec.items():
            w = hs.worker(h)
            sp = Path(w.p.sched)
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(json.dumps({"pool": "mix", "pool_hosts": sorted(spec), "claim": [{"pool": "mix", "projects": None}]}))
            w.hist = []
            w.info = {"gpus": [{"i": 0, "uuid": "G-%s-0" % h, "name": mod, "total": 48000.0, "free": 48000.0, "util": 0}],
                      "mem": {"limit": 128.0, "anon": 4.0, "used": 4.0}, "cpu_quota": 16.0, "os": "Linux"}
        return hs

    def test_unknown_running_job_fallback_release_preserves_admission_contract(self):
        # 多主机夹具：h1 上有一个无 est_min/无同类历史的在跑任务占满整卡；同项目历史完成中位数 40 分钟
        now = T
        hs = self._hosts_pool({"h1": "A6000", "h2": "A6000"})
        w1 = hs.ws["h1"]
        w1.hist = [usage_row("done_s%d" % i, "pa", now - 7200 + i * 100, now - 7200 + i * 100 + 2400, host="h1", gpu="A6000", gpus=["G-h1-0"], cards=1.0)
                   for i in range(3)]
        j_unk = {"key": "q_unk", "kind": "queue", "name": "unk_run", "project": "pa", "t0": now - 600, "est_min": None,
                 "gpus": ["G-h1-0"], "est": {"ram": 4.0, "vram": 40.0, "cpus": 2}, "use": {}, "tag": None, "excl": None, "ngpu": 1}
        w1.running["q_unk"] = j_unk
        # 1) 真准入保守契约不变：run_end 仍返回 None
        self.assertIsNone(w1.run_end(j_unk, now))
        # 2) 构造队列与排队任务，跑 forecast：下游排队任务在统计寿命 t0 + 40m（now + 30m）释放后正常排出，不再锁死 7 天
        q = hs.queues({"q_unk": ["unk_run|true", "next_j|true   # vram=40 est_min=20"]}, project="pa")[0]
        Path(q["state"]).mkdir(parents=True, exist_ok=True)
        qk = q["key"]
        j_unk["key"] = qk
        j_unk["q"] = q
        w1.running = {qk: j_unk}
        w1.qlists[qk] = ((1, 1, 1), [("unk_run", hs.m.hints("true")), ("next_j", hs.m.hints("true   # vram=40 est_min=20"))])
        w1.durs = {qk: {"next_j": {"min": 20.0, "cut": 24.0, "src": "清单估时", "cut_src": "20 × 余量 1.2"}}}
        w1.qest = {qk: {"next_j": {"vram": 40.0, "src": "提示值", "ram": 4.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}}}
        w1.forecast([q], [self.req(key=qk, project="pa", name="next_j", vram=40.0, est_min=20, q=q)], {}, now, hs.m.POLICY)
        ln = next(x for x in w1.plan["lanes"] if x.get("queue") == "jobs/q.txt")
        by_n = {x["name"]: x for x in ln["jobs"]}
        self.assertIsNone(by_n["unk_run"]["t1"])
        self.assertEqual((by_n["unk_run"].get("est_end"), by_n["unk_run"]["est_t1"]), (True, round(now + 1800)))
        self.assertIn("next_j", by_n)
        self.assertEqual(by_n["next_j"]["t0"], round(now + 1800))
        self.assertEqual(by_n["next_j"]["t1"], round(now + 3000))
        self.assertIsNone(ln["stuck"])
        self.assertTrue(any(r["k"] == "unknown_run" for r in ln.get("eta_reasons") or ()))
        # 3) shared_room 保持 jobs[0][1] is None 且另带 est_t1，保障 #798 room_run_snap + host_ready_wait 仍走未知档 (1, 1)
        base = w1.snapshot({}, now=now)
        sim_b = w1._sim_base(base, now, hs.m.POLICY)
        S_sim = hs.m.sim_snapshot(sim_b, None)
        rm = hs.m.shared_room(S_sim, sim_b["jobs"], now, nrun=len(sim_b["jobs"]), model="A6000")
        self.assertEqual(rm["model"], "A6000")
        self.assertIsNone(rm["jobs"][0][1])
        self.assertEqual(rm["est_t1"]["0"], round(now + 1800))
        st_mock = {"shared_room": rm, "info": w1.info, "gpu_procs": [], "external": [], "room": {}}
        S_run = hs.m.room_run_snap(st_mock, now)
        self.assertEqual(hs.m.host_ready_wait(S_run, dict(row("excl_x", 20, vram=40.0, excl="gpu"), key="probe"), now), (1, 1))
        # 4) 超时在跑任务（已跑 90m > 统计中位数 40m）：按 overrun_left(90m) = 18m 外推，而非返回过去时刻
        j_over = dict(j_unk, t0=now - 5400)
        est_over = hs.m.fallback_run_end(j_over, now, w1.hist, host="h1", model="A6000")
        self.assertAlmostEqual(est_over, now + 5400 * 0.2, delta=1.0)

    def test_hetero_pool_target_model_speed_ratio_and_cut(self):
        # 异构算力池：h_fast (H100) 与 h_slow (A6000)，2 个共同任务类证明 A6000 耗时是 H100 的 2.0 倍
        now = T
        hs = self._hosts_pool({"h_fast": "H100", "h_slow": "A6000"})
        hist = [
            usage_row("ref1_s1", "pa", now - 9000, now - 9000 + 600, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0),
            usage_row("ref1_s2", "pa", now - 8000, now - 8000 + 1200, host="h_slow", gpu="A6000", gpus=["G-1"], cards=1.0),
            usage_row("ref2_s1", "pa", now - 7000, now - 7000 + 900, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0),
            usage_row("ref2_s2", "pa", now - 6000, now - 6000 + 1800, host="h_slow", gpu="A6000", gpus=["G-1"], cards=1.0),
            # 新类 newcls 只在 H100 跑过 30 分钟，且无 est_min；精确类 exact_b 在 A6000 跑过 60 分钟（H100 没跑过）
            usage_row("newcls_s1", "pa", now - 5000, now - 5000 + 1800, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0),
            usage_row("exactb_s1", "pa", now - 4000, now - 4000 + 3600, host="h_slow", gpu="A6000", gpus=["G-1"], cards=1.0, est_min=60),
        ]
        wf = hs.ws["h_fast"]
        wf.hist = hist
        self.assertAlmostEqual(self.m.speed_ratio(hist, "A6000", "H100"), 2.0, places=3)
        # 在推演机 h_fast 上构造 job_spec（durk 支持按目标机型号查表）
        dk_new = wf.dur_k({"name": "newcls_s2", "project": "pa", "est_min": None, "tag": None, "ngpu": 1})
        self.assertAlmostEqual(dk_new(1, "H100")["min"], 30.0, places=2)
        self.assertAlmostEqual(dk_new(1, "A6000")["min"], 60.0, places=2)
        dk_ex = wf.dur_k({"name": "exactb_s2", "project": "pa", "est_min": 60, "tag": None, "ngpu": 1})
        self.assertAlmostEqual(dk_ex(1, "A6000")["cut"], 72.0, places=2)  # A6000 同型号精确历史余量 1.2x
        # 积压推演：h_fast 与 h_slow 各 1 卡，par=2 同放两行 newcls；h_fast 30m，h_slow 按目标型号+speed_ratio 估 60m
        vf = dict(view((0, 48)), model="H100")
        vs = dict(view((0, 48)), model="A6000")
        r1 = row("newcls_s2", 30.0, vram=30.0, durk=dk_new)
        r2 = row("newcls_s3", 30.0, vram=30.0, durk=dk_new)
        out, _ = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 2, "since": now, "run": [], "hosts": ["h_fast", "h_slow"], "jobs": [r1, r2]}],
                                      {"h_fast": vf, "h_slow": vs})
        by_h = {e["host"]: round((e["t1"] - e["t0"]) / 60) for e in out}
        self.assertEqual(by_h, {"h_fast": 30, "h_slow": 60})
        # 借用机 cut 对齐：h_slow 截止 75m（> A6000 精确 cut 72m，但 < 推演机无历史误抬的 90m）→ 应放行给 h_slow
        vs_cut_ok = dict(view((0, 48), cut=(75, True)), model="A6000")
        r_ex = row("exactb_s2", 60.0, vram=30.0, durk=dk_ex, cut=90.0)
        out_ok, _ = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h_slow"], "jobs": [r_ex]}],
                                         {"h_slow": vs_cut_ok})
        self.assertEqual(len(out_ok), 1)
        # 截止 70m（< 72m）→ 拒绝 h_slow 并产出 host_cut 归因
        vs_cut_no = dict(view((0, 48), cut=(70, True)), model="A6000")
        rs_cut = {}
        out_no, _ = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h_slow"], "jobs": [r_ex]}],
                                         {"h_slow": vs_cut_no}, reasons=rs_cut)
        self.assertEqual(out_no, [])
        self.assertTrue(any(r["k"] == "host_cut" and r["at"] == round(now + 70 * 60) for r in rs_cut.get("q") or ()))

    def test_cross_host_running_prog_min_aggregation(self):
        # 推演机 h1 本机未跑 longjob，同伴机 h2 正在跑 longjob_s1 且 status.json 带 prog_min=180
        now = T
        hs = self._hosts_pool({"h1": "A100", "h2": "A100"})
        w1, w2 = hs.ws["h1"], hs.ws["h2"]
        w1.peer_st = {"h2": {
            "t": now,
            "info": w2.info,
            "running": [{"project": "pa", "name": "longjob_s1", "t0": now - 1800, "gpus": ["G-h2-0"], "prog_min": 180}],
        }}
        # 兼容旧 2 元组接口 + 全池汇聚
        self.assertEqual(w1.run_tot(), {("pa", "longjob"): [("longjob_s1", 180)]})
        d = w1.dur_k({"name": "longjob_s2", "project": "pa", "est_min": 30, "tag": None, "ngpu": 1})(1)
        self.assertEqual(d["min"], 180.0)
        self.assertIn("同类在跑", d["src"])

    def test_large_hetero_queue_perf_regression(self):
        # 4 台异构主机（12 卡）、3 人竞争、1600 排队任务性能回归基准（断言缓存复用次数与耗时上限）
        now = T
        mk_v = lambda ng, gb, mod: {"cards": [[i, gb * 1024, gb * 1024, ""] for i in range(ng)], "ng": ng, "cap": 32, "cpu": 32,
                                    "mem": [256.0, 12.8, 256.0], "tags": {}, "os": "Linux", "model": mod, "jobs": []}
        views = {"h1": mk_v(4, 48, "A6000"), "h2": mk_v(4, 48, "A6000"), "h3": mk_v(2, 24, "RTX4090"), "h4": mk_v(2, 24, "RTX4090")}
        calls = [0]

        def fake_durk(k, model=None):
            calls[0] += 1
            m = 20.0 if model == "RTX4090" else 30.0
            return {"min": m, "cut": m * 1.2}
        fake_durk._has_model = True

        def mk_r(nm, dur):
            return {"name": nm, "ngpu": 1, "vram": 20.0, "src": "提示值", "ram": 8.0, "ram_src": "提示值", "excl": None,
                    "cpus": 2, "cpu_src": "提示值", "tag": "t1", "hold": False, "dur": dur, "durk": fake_durk,
                    "cut": dur * 1.2, "deps": [], "deps_any": [], "gang": None, "cards": 0.5}

        lists = [
            {"key": "q1", "project": "pa", "par": 10, "since": now, "run": [], "hosts": sorted(views), "jobs": [mk_r("a_%d" % i, 20) for i in range(600)]},
            {"key": "q2", "project": "pb", "par": 10, "since": now + 1, "run": [], "hosts": sorted(views), "jobs": [mk_r("b_%d" % i, 25) for i in range(600)]},
            {"key": "q3", "project": "pc", "par": 6, "since": now + 2, "run": [], "hosts": sorted(views), "jobs": [mk_r("c_%d" % i, 30) for i in range(400)]},
        ]
        pol = dict(self.m.POLICY, own={"pa": "u1", "pb": "u2", "pc": "u3"}, pw={})
        rs = {}
        t0 = time.process_time()
        out, stuck = self.m.backlog_sched(now, lists, views, pol=pol, use={}, cuse={}, reasons=rs)
        dt = time.process_time() - t0
        self.assertEqual((len(out), stuck), (1600, {}))
        self.assertTrue(any(r["k"] == "fair_share" for r in rs.get("q1") or ()))
        self.assertLess(dt, 10.0, "1600 任务异构池推演耗时过高：%.2fs" % dt)
        # 放不下缓存生效：durk 查表次数与任务数同阶（无 O(N^2) 重推）
        self.assertLess(calls[0], 1600 * 12)

    def test_hetero_without_speed_ratio_keeps_forecaster_dur(self):
        # 预审 P1-1：异构池共同任务类 < 2（speed_ratio 为 None）时，目标型号查 durk 返回 None 必须保留推演机估时而不擦成 None 锁死队列
        now = T
        hs = self._hosts_pool({"h_fast": "H100", "h_slow": "A6000"})
        wf = hs.ws["h_fast"]
        wf.hist = [usage_row("cls1_s1", "pa", now - 3600, now - 1800, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0)]
        dk = wf.dur_k({"name": "cls1_s2", "project": "pa", "est_min": None, "tag": None, "ngpu": 1})
        self.assertIsNone(dk(1, "A6000"))
        self.assertAlmostEqual(dk(1, "H100")["min"], 30.0, places=2)
        vs = dict(view((0, 48)), model="A6000")
        r1 = row("cls1_s2", 30.0, vram=30.0, durk=dk)
        r2 = row("cls1_s3", 30.0, vram=30.0, durk=dk)
        out, stuck = hs.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h_slow"], "jobs": [r1, r2]}],
                                        {"h_slow": vs})
        self.assertEqual(stuck, {})
        self.assertEqual(len(out), 2)
        self.assertEqual([round((e["t1"] - e["t0"]) / 60) for e in out], [30, 30])

    def test_hetero_non_cut_memo_key_distinguishes_target_dur(self):
        # 预审 P1-4：常驻异构机（无 cut）在 +40m 有计划占卡；同 spec_key 的 long_1(目标 60m) 放不下写缓存后，short_1(目标 30m) 仍须插进 [0, 40m)
        now = T
        v = dict(view((0, 48)), model="A6000")
        v["jobs"] = [[now + 40 * 60, now + 160 * 60, "plan_blk", [0], [40 * 1024], 0.0, 0.0, 1, None, None, 0, 0]]

        def mk_dk(target_m):
            def fn(k, model=None):
                m = target_m if model == "A6000" else 30.0
                return {"min": m, "cut": m * 1.2}
            fn._has_model = True
            return fn

        r_long = row("long_1", 30.0, vram=30.0, durk=mk_dk(60.0))
        r_short = row("short_1", 30.0, vram=30.0, durk=mk_dk(30.0))
        out, stuck = self.m.backlog_sched(now, [
            {"key": "q1", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h_slow"], "jobs": [r_long]},
            {"key": "q2", "project": "pb", "par": 1, "since": now + 1, "run": [], "hosts": ["h_slow"], "jobs": [r_short]},
        ], {"h_slow": v})
        self.assertEqual(stuck, {})
        got = {e["name"]: (round((e["t0"] - now) / 60), round((e["t1"] - now) / 60)) for e in out}
        self.assertEqual(got["short_1"], (0, 30))
        self.assertEqual(got["long_1"], (160, 220))

    def test_numeric_finiteness_merge_sub_and_zero_wait_no_false_reasons(self):
        # 预审 P1-2/P1-3/P1-6/P2-8：有限性/下界守卫、static_cap sub 随大 n 更新、零等待不误报、is_gpu 复用 job_ngpu
        now = T
        # 1) clean_eta_reasons / merge_eta_reasons：n=0.2/at=0.2 不产出 0，static_cap 合并同步更新 sub
        self.assertEqual(self.m.clean_eta_reasons([{"k": "ext_busy", "n": 0.2}, {"k": "host_cut", "at": 0.2}]),
                         [{"k": "ext_busy"}, {"k": "host_cut"}])
        merged = self.m.merge_eta_reasons([[{"k": "static_cap", "sub": "ram", "n": 2}], [{"k": "static_cap", "sub": "vram", "n": 10}]])
        self.assertEqual(merged, [{"k": "static_cap", "n": 10, "sub": "vram"}])
        # 2) fallback_run_end / _RoomHost / run_tot 有限性守卫（不抛 OverflowError、不混入 nan/0m）
        self.assertTrue(math.isfinite(self.m.fallback_run_end({"name": "u", "project": "pa", "t0": float("inf")}, now, [], sus=float("nan"))))
        rh = self.m._RoomHost({"cards": [[0, 48000, 48000, ""]], "ng": 1, "jobs": [[now - 60, None, "u", [0], [40000], 0, 0, 1, None, None, 0, 0]],
                               "est_t1": {"0": float("nan")}})
        self.assertEqual(rh.times(), [])
        self.assertEqual(rh.unk_n, 0)
        hs = self._hosts_pool({"h1": "A100", "h2": "A100"})
        w1 = hs.ws["h1"]
        w1.peer_st = {"h2": {"t": now, "info": hs.ws["h2"].info, "running": [
            {"project": "pa", "name": "inf_j", "prog_min": float("inf")},
            {"project": "pa", "name": "tiny_j", "prog_min": 0.2},
            {"project": "pa", "name": "ok_j", "prog_min": 12.4},
        ]}}
        self.assertEqual(w1.run_tot(), {("pa", "ok_j"): [("ok_j", 12)]})
        # 3) 空池双人零等待不误报 static_cap 与 fair_share
        views = {"h_small": dict(view((0, 24)), model="RTX4090"), "h_big": dict(view((0, 48), (0, 48)), model="A6000")}
        pol = dict(self.m.POLICY, own={"pa": "alice", "pb": "bob"}, pw={})
        rs = {}
        out, stuck = self.m.backlog_sched(now, [
            {"key": "qa", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h_small", "h_big"], "jobs": [row("a1", 30, vram=40.0)]},
            {"key": "qb", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h_small", "h_big"], "jobs": [row("b1", 30, vram=40.0)]},
        ], views, pol=pol, use={}, cuse={}, reasons=rs)
        self.assertEqual((len(out), stuck), (2, {}))
        self.assertEqual(rs, {})

    def test_est_t1_usage_decay_and_collect_paused_filtering(self):
        # 预审 P1-5 与 P2-7：est_t1 释放后 simulate 不再无限充电，collect 屏蔽暂停/已完成车道 eta_reasons 并仅聚合主导活跃车道
        from labmon import collect as CL, probe as PR
        now = T
        snap = {"cards": [{"i": 0, "uuid": "G0", "total": 48000.0, "free": 48000.0, "keep": 0.0, "other": 0.0, "ka": False}],
                "ngpus": 1, "os": "Linux", "room": 128.0, "margin": 8.0, "limit": 128.0, "cpu_cap": 16, "cpu_room": 16,
                "jobs": [{"key": "qa", "lane": "qa", "name": "u1", "project": "pa", "t0": now - 600, "t1": None, "est_t1": now + 600,
                          "est_end": True, "gpus": ["G0"], "vram": {"G0": 40000.0}, "ram": 4.0, "cpu": 2.0, "ngpu": 1,
                          "excl": None, "tag": None, "hold": False, "use": {}, "cards": 1.0}],
                "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": set(),
                "unacct_info": {}, "who": "", "kept": False, "brief": True, "gangs": {}, "gfirst": {}, "gholds": {}}
        pol = dict(self.m.POLICY, own={"pa": "alice", "pb": "bob"}, pw={})
        # pa 已有 1 个 est_t1=+10m 的未知任务，+10h 后两项目同时就绪：若未按 est_t1 截断，pa 虚高充电将落后于 pb；按 est_t1 截断后二者近似衰减
        out, stuck = self.m.simulate(now, snap, [
            {"key": "qa", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 1,
             "jobs": [row("a_next", 30, vram=40.0)]},
            {"key": "qb", "kind": "queue", "project": "pb", "allowed": None, "since": now, "par": 1,
             "jobs": [row("b_next", 30, vram=40.0)]},
        ], set(), pol=pol, use={}, cuse={})
        self.assertEqual((len(out), stuck), (2, {}))
        # probe.worker_view -> collect.parse_gpu_queue 真实上游串联：暂停车道屏蔽 eta_reasons，正常车道经 clean_eta_reasons 透传
        t_live = time.time()
        st_path = self.d / "wk_status.json"
        st = {"t": t_live, "queues": [{"root": "/r/p", "jobs": "jobs/q.txt", "par": 1}],
              "plan": {"t": t_live, "lanes": [
                  {"root": "/r/p", "queue": "jobs/q.txt", "project": "pa", "jobs": [],
                   "eta_reasons": [{"k": "ext_busy", "n": 2}, {"k": "bad", "n": 1}]}
              ]}, "running": [], "waiting": []}
        write_atomic(st_path, json.dumps(st))
        wv_map = PR.worker_view(str(st_path), 180)
        wv_k = os.path.normcase(os.path.normpath(os.path.join("/r/p", "jobs/q.txt")))
        wv = wv_map[wv_k]
        ln_run, _ = CL.parse_gpu_queue({"jobs_text": "j1|true\n", "marks": "", "worker": wv}, t_live)
        self.assertEqual(ln_run.get("eta_reasons"), [{"k": "ext_busy", "n": 2}])
        ln_paused, _ = CL.parse_gpu_queue({"jobs_text": "j1|true\n", "marks": "", "paused": "手动暂停", "worker": wv}, t_live)
        self.assertNotIn("eta_reasons", ln_paused)
        # _shared_view 聚合推演机 eta_reasons；_lanes 主导车道聚合必须忽略 paused 车道
        q_sh = {"root": "/r/p", "jobs": "jobs/q.txt", "host": "h1", "reg_shared": "mix"}
        wst_sh = {"h1": {"worker_up": True, "status": dict(
            st,
            shared_pools=["mix"],
            shared_scope={"mix": None},
            shared_lists=[{"root": "/r/p", "jobs": "jobs/q.txt", "fc": True, "par": 1}],
        )}}
        sv = CL._shared_view(q_sh, wst_sh, t_live, project="pa", pool_map={"mix": {"id": "mix", "hosts": ["h1"]}}, all_hosts=[{"id": "h1"}])
        self.assertEqual(sv.get("eta_reasons"), [{"k": "ext_busy", "n": 2}])
        snap_p = {"lanes": [
            {"id": "l_pause", "unfinished": 2, "paused": "手动暂停", "eta_ts": None, "eta_reasons": [{"k": "ext_busy", "n": 3}]},
            {"id": "l_act", "unfinished": 1, "paused": None, "eta_ts": t_live + 3600, "eta_reasons": [{"k": "fair_share", "n": 2}]},
        ]}
        busy_l = [ln for ln in snap_p["lanes"] if ln.get("unfinished")]
        dom_l = [ln.get("eta_reasons") for ln in busy_l if not ln.get("paused") and ln.get("eta_reasons")]
        self.assertEqual(self.m.merge_eta_reasons(dom_l), [{"k": "fair_share", "n": 2}])

    def test_speed_ratio_preserves_est_min_scaling_and_ignores_bad_old_ratio(self):
        # 终审 P1（4857652158）：跨卡型 speed_ratio 换算前必须复用 same_dur 保留同类 est_min 缩放（并维持 #134 防写错比值放大）
        now = T
        hist = [
            usage_row("ref1_s1", "pa", now - 9000, now - 8400, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0),
            usage_row("ref1_s2", "pa", now - 8000, now - 6800, host="h_slow", gpu="A6000", gpus=["G-1"], cards=1.0),
            usage_row("ref2_s1", "pa", now - 7000, now - 6100, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0),
            usage_row("ref2_s2", "pa", now - 6000, now - 4200, host="h_slow", gpu="A6000", gpus=["G-1"], cards=1.0),
            # 源卡 H100 上同类任务 est_min=30, 实际 30m（比值 1.0）
            usage_row("scaled_s1", "pa", now - 5000, now - 3200, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0, est_min=30),
            # 源卡 H100 上旧估时严重写错（est_min=5 实际 55m，比值 11x 超出 RATIO_OK）
            usage_row("badest_s1", "pa", now - 4000, now - 700, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0, est_min=5),
        ]
        # 1) 当前 est_min 调到 300，速度比 A6000/H100=2.0 -> 300 * 1.0 * 2.0 = 600m（cut=900m），绝不是 60m
        d_sc = self.m.duration(hist, {"project": "pa", "name": "scaled_s2", "est_min": 300, "ngpu": 1}, model="A6000", k=1)
        self.assertAlmostEqual(d_sc["min"], 600.0, places=2)
        self.assertAlmostEqual(d_sc["cut"], 900.0, places=2)
        # 2) 旧估时写错 11x 时（#134）：不拿 11x 放大改后的 est_min=60，按实际 55m * 2.0 = 110m 换算
        d_bad = self.m.duration(hist, {"project": "pa", "name": "badest_s2", "est_min": 60, "ngpu": 1}, model="A6000", k=1)
        self.assertAlmostEqual(d_bad["min"], 110.0, places=2)
        self.assertAlmostEqual(d_bad["cut"], 165.0, places=2)

    def test_place_rechecks_cut_at_actual_concurrency_k(self):
        # 终审 P2（4857652176）：单跑 60m(cut=72)、双拼 120m(cut=144)、主机 100m 截止；卡上已有 1 个在跑任务（占 10G）时必须按 k=2 重审 cut 拒放
        now = T

        def dk_conc(k, model=None):
            m = 60.0 if k <= 1.5 else 120.0
            return {"min": m, "cut": m * 1.2}
        dk_conc._has_model = True

        r_co = row("j_co", 60.0, vram=10.0, durk=dk_conc, cut=72.0)
        # 1) 积压推演：在跑任务持续 90m（t=0 时 k=2 cut=144>100 拒放；t=90m 剩 10m < 72m 仍拒放）-> 带 model 与不带 model 均拒放且报 host_cut
        for mod in ("A6000", None):
            v_blk = dict(view((0, 48), cut=(100, True)), **({"model": mod} if mod else {}))
            v_blk["jobs"] = [[now - 60, now + 90 * 60, "r0", [0], [10 * 1024], 0.0, 0.0, 1, None, None, 0, 0]]
            rs = {}
            out, _ = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h"], "jobs": [r_co]}],
                                          {"h": v_blk}, reasons=rs)
            self.assertEqual(out, [], "model=%s 时双拼 120m 不得错放进 100m 截止主机" % (mod,))
            self.assertTrue(any(x["k"] == "host_cut" for x in rs.get("q") or ()))
        # 2) 若在跑任务仅剩 10m：t=0 时 k=2 拒放（且不污染 V.memo）；t=+10m 卡空 k=1 cut=72 <= 90m 正常放行
        v_ok = dict(view((0, 48), cut=(100, True)), model="A6000")
        v_ok["jobs"] = [[now - 60, now + 10 * 60, "r0", [0], [10 * 1024], 0.0, 0.0, 1, None, None, 0, 0]]
        out_ok, _ = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h"], "jobs": [r_co]}],
                                         {"h": v_ok})
        self.assertEqual(len(out_ok), 1)
        self.assertEqual((round((out_ok[0]["t0"] - now) / 60), round((out_ok[0]["t1"] - now) / 60)), (10, 70))
        # 3) 单机 simulate() 同口径：卡上已有 1 个 90m 在跑任务、100m 截止 -> k=2 cut=144 > 100 拒放并产 host_cut
        snap_s = {"cards": [{"i": 0, "uuid": "G0", "total": 48000.0, "free": 48000.0, "keep": 0.0, "other": 0.0, "ka": False}],
                  "ngpus": 1, "os": "Linux", "room": 128.0, "margin": 8.0, "limit": 128.0, "cpu_cap": 16, "cpu_room": 16,
                  "jobs": [{"key": "q0", "lane": "q0", "name": "r0", "project": "pb", "t0": now - 60, "t1": now + 90 * 60,
                            "gpus": ["G0"], "vram": {"G0": 10240.0}, "ram": 1.0, "cpu": 1.0, "ngpu": 1,
                            "excl": None, "tag": None, "hold": False, "use": {}, "cards": 0.25}],
                  "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": set(),
                  "unacct_info": {}, "who": "", "kept": False, "brief": True, "gangs": {}, "gfirst": {}, "gholds": {}}
        rs_s = {}
        out_s, _ = self.m.simulate(now, snap_s, [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 1, "jobs": [r_co]}],
                                   set(), cut=(now + 100 * 60, True), reasons=rs_s)
        self.assertEqual(out_s, [])
        self.assertTrue(any(x["k"] == "host_cut" for x in rs_s.get("q") or ()))

    def test_hetero_model_dur_16_state_truth_table_and_est_min_fallback_guard(self):
        # 2 轮熔断清盘（P2 4858207494）：完整 16 态真值表（目标卡有/无同类历史 × 有/无 speed_ratio × 源卡有/无同类历史 × 有/无 est_min），
        # 外加 k=2 拼卡回退与它类 ratio_dur 不覆盖源卡本类实跑、100m 截止拒放端到端回归
        now = T
        hs = self._hosts_pool({"h_fast": "H100", "h_slow": "A6000"})
        wf = hs.ws["h_fast"]
        sr_rows = [
            usage_row("ref1_s1", "pa", now - 9000, now - 8400, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0),
            usage_row("ref1_s2", "pa", now - 8000, now - 6800, host="h_slow", gpu="A6000", gpus=["G-1"], cards=1.0),
            usage_row("ref2_s1", "pa", now - 7000, now - 6100, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0),
            usage_row("ref2_s2", "pa", now - 6000, now - 4200, host="h_slow", gpu="A6000", gpus=["G-1"], cards=1.0),
        ]
        self._assert_duration_truth_table(sr_rows, now, wf, hs)
        # 2) 精确复现 P2 (4858207494)：源卡 H100 历史 120m（无 est_min）、当前填 est_min=60、目标机 A6000 100m 截止 -> 拒放并产 host_cut
        #    同时加入目标卡它类 ratio_dur(1.0x) 验证它类比值也不能覆盖源卡本类实跑 120m
        wf.hist = [
            usage_row("mat_s1", "pa", now - 5000, now - 5000 + 120 * 60, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0),
            usage_row("oth_a1", "pa", now - 4000, now - 4000 + 10 * 60, host="h_slow", gpu="A6000", gpus=["G-1"], cards=1.0, est_min=10),
            usage_row("oth_b1", "pa", now - 3000, now - 3000 + 10 * 60, host="h_slow", gpu="A6000", gpus=["G-1"], cards=1.0, est_min=10),
        ]
        wf.durk = {}
        dk_p2 = wf.dur_k({"name": "mat_s2", "project": "pa", "est_min": 60.0, "tag": None, "ngpu": 1})
        self.assertEqual(hs.m.dur_tier(dk_p2(1, "A6000")), 2)  # 目标机仅得它类 ratio_dur(60m)
        self.assertEqual(hs.m.dur_tier(dk_p2(1)), 4)           # 推演机为本类实跑(120m)
        r_p2 = row("mat_s2", 120.0, vram=30.0, durk=dk_p2, cut=144.0)
        vs_cut = dict(view((0, 48), cut=(100, True)), model="A6000")
        rs_p2 = {}
        out_p2, _ = hs.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h_slow"], "jobs": [r_p2]}],
                                       {"h_slow": vs_cut}, reasons=rs_p2)
        self.assertEqual(out_p2, [])
        self.assertTrue(any(r["k"] == "host_cut" for r in rs_p2.get("q") or ()))
        # 3) k=2 拼卡回退：源卡 k=1 历史 60m、k=2 历史 120m，目标卡无历史且填 est_min=50，主机 150m 截止 -> k=2 回退源卡 120m/cut=180m > 150m 拒放
        wf.hist = [
            usage_row("co_s1", "pa", now - 6000, now - 6000 + 60 * 60, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0, conc=1.0),
            usage_row("co_s2", "pa", now - 5000, now - 5000 + 120 * 60, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0, conc=2.0),
        ]
        wf.durk = {}
        dk_k2 = wf.dur_k({"name": "co_s3", "project": "pa", "est_min": 50.0, "tag": None, "ngpu": 1})
        r_k2 = row("co_s3", 60.0, vram=10.0, durk=dk_k2, cut=72.0)
        vs_k2 = dict(view((0, 48), cut=(150, True)), model="A6000")
        vs_k2["jobs"] = [[now - 60, now + 140 * 60, "r0", [0], [10 * 1024], 0.0, 0.0, 1, None, None, 0, 0]]
        rs_k2 = {}
        out_k2, _ = hs.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h_slow"], "jobs": [r_k2]}],
                                       {"h_slow": vs_k2}, reasons=rs_k2)
        self.assertEqual(out_k2, [])
        self.assertTrue(any(r["k"] == "host_cut" for r in rs_k2.get("q") or ()))
        # 4) 边角守卫：用户 tag="同类"/"按速度比" 的 ratio_dur 必归 tier=2 不误升；单机 model=None 回退保留原 fallback_cut 不抬升
        self.assertEqual(hs.m.dur_tier({"min": 60.0, "src": "同 tag 同类 近 2 个 实际/估时 ×1.00", "same": False}), 2)
        self.assertEqual(hs.m.dur_tier({"min": 60.0, "src": "同 tag 按速度比 近 2 个 实际/估时 ×1.00", "same": False}), 2)
        self.assertEqual(hs.m.dur_tier({"min": 60.0, "src": "同前缀 同类_ 近 2 个 实际/估时 ×1.00", "same": False}), 2)
        self.assertEqual(hs.m._resolve_model_dur(lambda k: None, 1, None, 60.0, 72.0), (60.0, 72.0))
        self.assertEqual(hs.m._resolve_model_dur(lambda k: None, 1, "A6000", 60.0, 72.0), (60.0, 90.0))

    def _assert_duration_truth_table(self, sr_rows, now, wf, hs):
        # 1) 16 态穷举验证 spec_for 与 _dur_cut_on 统一契约
        for has_t in (True, False):
            for has_sr in (True, False):
                for has_s in (True, False):
                    for has_e in (True, False):
                        hist = list(sr_rows) if has_sr else []
                        if has_t:
                            hist.append(usage_row("mat_s1", "pa", now - 5000, now - 5000 + 240 * 60, host="h_slow", gpu="A6000", gpus=["G-1"], cards=1.0))
                        if has_s:
                            hist.append(usage_row("mat_s2", "pa", now - 4000, now - 4000 + 120 * 60, host="h_fast", gpu="H100", gpus=["G-0"], cards=1.0))
                        wf.hist = hist
                        wf.durk = {}
                        est = 60.0 if has_e else None
                        dk = wf.dur_k({"name": "mat_s9", "project": "pa", "est_min": est, "tag": None, "ngpu": 1})
                        d_base = dk(1)
                        x = row("mat_s9", d_base["min"] if d_base else None, vram=30.0, durk=dk, cut=d_base["cut"] if d_base else None)
                        rh = hs.m._RoomHost(dict(view((0, 48)), model="A6000"))
                        xh = rh.spec_for(x)
                        if has_t:
                            exp = (240.0, 288.0)
                        elif has_sr and has_s:
                            exp = (240.0, 360.0)
                        elif has_s:
                            # 关键（4858207494）：无论有无 est_min，目标卡无历史无 speed_ratio 必保留源卡真实历史 120m 并以 CUT_EST_MARGIN 抬至 180m
                            exp = (120.0, 180.0)
                        elif has_e:
                            exp = (60.0, 90.0)
                        else:
                            exp = (None, None)
                        self.assertEqual((xh["dur"], xh["cut"]), exp,
                                         "16 态断言失败 T=%s SR=%s S=%s E=%s got=(%s,%s)" % (has_t, has_sr, has_s, has_e, xh["dur"], xh["cut"]))


class Issue921BarrierAndEffFreeTest(UnitBase, MediumTest):
    """Issue #921：算力池积压推演单点屏障防大显存任务饿死、合法回填、sim_snapshot 对齐 eff_free 消除幽灵显存与多主机真实上游集成。"""

    def _mk_starve_views(self, now, n_hosts=4, n_cards=4):
        return {
            "h%d" % i: {
                "cards": [[g, 49140.0, 48540.0, ""] for g in range(n_cards)],
                "ng": n_cards, "cap": 32, "cpu": 32, "mem": [256.0, 12.8, 256.0],
                "tags": {}, "os": "Linux",
                "jobs": [
                    [now - 1200, now + (600 + k * 600 + i * 60), "bg_%d_%d_%d" % (i, g, k), [g], [12800.0], 2.0, 1.0, 1, None, None, 0, 0, []]
                    for g in range(n_cards) for k in range(3)
                ],
            }
            for i in range(n_hosts)
        }

    def test_big_vram_not_starved_by_1600_small_jobs_and_perf_under_budget(self):
        # Bug #1 核心回归 + 1600 任务带屏障性能基准：
        # 4 台 4 卡 48G 机，每卡 3 个错开结束 12.5G 小任务（+10m/+20m/+30m），1600 个小任务持续竞争；
        # 高优大显存任务 big1（23.5G，需 24.5G，已等满 wait_cap）：改前被饿死排到 1020m 后；
        # 改后仅在最快主机 h0 立单点屏障，在首批腾空 20m 准时开跑，其余 h1/h2/h3 照常在 10m 放行小任务不锁死，且总耗时远低于预算。
        now = T
        views = self._mk_starve_views(now, n_hosts=4, n_cards=4)
        lists = [
            {"key": "q_big", "project": "pa", "par": 1, "since": now - 3600, "run": [], "hosts": sorted(views),
             "jobs": [row("big1", 60, vram=23.5, cpus=1.0)]},
            {"key": "q_small", "project": "pb", "par": 48, "since": now - 600, "run": [], "hosts": sorted(views),
             "jobs": [row("s_%d" % i, 30, vram=12.5, cpus=1.0) for i in range(1600)]},
        ]
        pol = dict(self.m.POLICY, own={"pa": "u_a", "pb": "u_b"}, pw={})
        rs = {}
        t0 = time.process_time()
        out, stuck = self.m.backlog_sched(now, lists, views, pol=pol, use={"pb": 50.0}, cuse={"pb": 50.0}, reasons=rs)
        dt = time.process_time() - t0
        self.assertEqual((len(out), stuck), (1601, {}))
        big_e = next(e for e in out if e["name"] == "big1")
        self.assertEqual(round((big_e["t0"] - now) / 60, 1), 20.0)
        self.assertEqual(big_e["host"], "h0")
        # 其余主机（h1/h2/h3）绝不被 h0 的屏障锁死，在首个 11m/12m/13m 释放点立即接跑小任务
        early_other = [e for e in out if e["project"] == "pb" and e["host"] != "h0" and e["t0"] < now + 15 * 60]
        self.assertGreaterEqual(len(early_other), 3)
        # h0 上在 big1 排空窗口 [0, 20m) 内不得放行无法在 20m 前完工的 30m 小任务
        bad_h0 = [e for e in out if e["project"] == "pb" and e["host"] == "h0" and e["t0"] < big_e["t0"]]
        self.assertEqual(bad_h0, [])
        self.assertTrue(any(r["k"] == "fair_share" for r in rs.get("q_small") or ()))
        self.assertLess(dt, 5.0, "1600 任务带屏障积压推演耗时过高：%.2fs" % dt)

    def test_barrier_allows_legal_backfill_blocks_slow_conc_and_no_all_pool_lockout(self):
        # 1) 合法回填与并发变慢二次守卫：h0 卡 0 有两个任务在 +10m/+30m 结束（big1 要 30G 需等 +30m）；
        #    s_ok（5m，5×1.2=6m<=20m）在 t=+10m 合法回填 h0；
        #    s_slow（单跑 10m 看似可回填，但与同卡任务双拼 k=2 变 25m×1.2=30m>20m）在 t=+10m 必须被二次 fits_before 拦截；
        now = T
        v_h0 = {
            "cards": [[0, 49140.0, 48540.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0],
            "tags": {}, "os": "Linux",
            "jobs": [
                [now - 600, now + 600, "bg1", [0], [20000.0], 2.0, 1.0, 1, None, None, 0, 0, []],
                [now - 600, now + 1800, "bg2", [0], [20000.0], 2.0, 1.0, 1, None, None, 0, 0, []],
            ],
        }
        dk_slow = lambda k: {"min": 10.0 if k <= 1.5 else 25.0}
        lists_bf = [
            {"key": "q_big", "project": "pa", "par": 1, "since": now - 3600, "run": [], "hosts": ["h0"],
             "jobs": [row("big1", 40, vram=40.0)]},
            {"key": "q_s1", "project": "pb", "par": 1, "since": now - 600, "run": [], "hosts": ["h0"],
             "jobs": [row("s_ok", 5, vram=10.0)]},
            {"key": "q_s2", "project": "pc", "par": 1, "since": now - 500, "run": [], "hosts": ["h0"],
             "jobs": [row("s_slow", 10, vram=10.0, durk=dk_slow)]},
        ]
        pol = dict(self.m.POLICY, own={"pa": "u_a", "pb": "u_b", "pc": "u_c"}, pw={})
        out, stuck = self.m.backlog_sched(now, lists_bf, {"h0": v_h0}, pol=pol, use={"pb": 10.0, "pc": 20.0}, cuse={"pb": 10.0, "pc": 20.0})
        self.assertEqual(stuck, {})
        by_n = {e["name"]: (round((e["t0"] - now) / 60), round((e["t1"] - now) / 60)) for e in out}
        self.assertEqual(by_n["s_ok"], (10, 15))     # +10m 合法回填，不拖延 big1
        self.assertEqual(by_n["big1"], (30, 70))     # big1 在 +30m 准时开跑
        self.assertGreaterEqual(by_n["s_slow"][0], 70)   # 拼卡变慢会拖延 big1，被挡到 big1 之后

        # 2) 同用户 par=4 的多条大显存任务只锁最快单机 h0，绝不外溢锁死其余主机 h1/h2
        views3 = self._mk_starve_views(now, n_hosts=3, n_cards=1)
        lists_multi = [
            {"key": "q_big4", "project": "pa", "par": 4, "since": now - 3600, "run": [], "hosts": sorted(views3),
             "jobs": [row("big_%d" % i, 60, vram=23.5) for i in range(4)]},
            {"key": "q_sm", "project": "pb", "par": 6, "since": now - 600, "run": [], "hosts": sorted(views3),
             "jobs": [row("sm_%d" % i, 30, vram=12.5) for i in range(6)]},
        ]
        out_m, stuck_m = self.m.backlog_sched(now, lists_multi, views3, pol=pol, use={"pb": 50.0}, cuse={"pb": 50.0})
        self.assertEqual(stuck_m, {})
        early_sm = [e for e in out_m if e["project"] == "pb" and e["host"] in ("h1", "h2") and e["t0"] < now + 15 * 60]
        self.assertGreaterEqual(len(early_sm), 2, "同人多条大任务不得外溢锁死 h1/h2")

    def test_sim_snapshot_eff_free_alignment_no_phantom_vram_and_ka_reclaim(self):
        # Bug #2 核心回归：单卡 total=49140，驱动保留 500 MiB + <512 MiB 底噪 300 MiB（合计 800 MiB）；
        # 卡上在跑 1 个 24000 MiB 任务（实测 24000 MiB，剩 30m），实测 memory.free=24340 MiB；
        # 高优任务 vram=23.1 GiB（need_mb=24678.4 > 24340，但 < 49140 - 24000 = 25140 落入幽灵显存夹缝）：
        # 验证真放行、sim_snapshot、shadow()、simulate()、shared_room、backlog_sched() 与 host_ready_wait 零分叉。
        now = T
        w = self.hosts.worker("h_vram")
        w.info = {
            "os": "linux",
            "gpus": [{"i": 0, "uuid": "GPU-0", "name": "A6000", "total": 49140.0, "used": 24800.0, "free": 24340.0, "util": 40.0}],
            "mem": {"limit": 128.0, "anon": 4.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs",
        }
        w.running["run:small"] = {
            "key": "run:small", "kind": "queue", "project": "pb", "name": "small_run", "pid": 12345,
            "t0": now - 600, "gpus": ["GPU-0"], "ngpu": 1, "vram": 23.4375, "excl": None,
            "est": {"vram": 23.4375, "ram": 4.0, "cpus": 2, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值"},
            "est_min": 40.0, "use": {"vram_by": {"GPU-0": 24000.0}},
            "q": {"key": "qs", "root": str(self.d), "jobs": "s.txt", "state": str(self.d), "logs": str(self.d), "project": "pb", "stop": "boundary"},
        }
        w.run_end = lambda j, t, **kw: now + 1800.0
        snap = w.snapshot({}, now=now)
        self.assertAlmostEqual(snap["cards"][0]["free"], 48340.0, places=2)
        sim = self.m.sim_snapshot(snap, None)
        self.assertAlmostEqual(sim["cards"][0]["total"], 49140.0, places=2)
        self.assertAlmostEqual(sim["cards"][0]["free"], 48340.0, places=2)
        self.assertEqual(self.m.sim_snapshot(sim, None), sim)    # 嵌套 sim_snapshot 100% 幂等

        big_spec = row("big_vram", 60, vram=23.1, cpus=2.0)
        x_big = dict(big_spec, key="q_big", lane="q_big", project="pa", allowed=None)
        # 1) 真放行 place 报 vram（res=True），sim_snapshot 同样报 vram（绝不在 t=now 放行）
        cs_real, _, res_real = self.m.place(x_big, snap, now)
        cs_sim, _, res_sim = self.m.place(x_big, sim, now)
        self.assertIsNone(cs_real)
        self.assertIsNone(cs_sim)
        self.assertTrue(res_real and res_sim)
        self.assertEqual(snap["code"], "vram")
        self.assertEqual(sim["code"], "vram")

        # 2) Worker.shadow() 返回 now + 1800（绝不是 now）
        req_big = {
            "key": "q_big", "kind": "queue", "project": "pa", "name": "big_vram", "since": now - 3600,
            "ngpu": 1, "vram": 23.1, "ram": 0.0, "excl": None, "share_gpu": False, "tag": None,
            "deps": [], "deps_any": [], "gang": None, "dur": 60.0, "cut": 72.0,
            "est": {"vram": 23.1, "src": "提示值", "ram": 0.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"},
            "q": {"gpus": None},
        }
        self.assertEqual(w.shadow(req_big, now, self.m.POLICY, set(), {}), now + 1800.0)

        # 3) simulate()、shared_room -> backlog_sched() 与 host_ready_wait 全线对齐在 now + 1800
        out_sim, stuck_sim = self.m.simulate(now, snap, [{"key": "q_big", "kind": "queue", "project": "pa", "allowed": None, "since": now - 3600, "jobs": [big_spec]}], set())
        self.assertEqual((stuck_sim, out_sim[0]["t0"]), ({}, now + 1800.0))
        sr = self.m.shared_room(sim, snap["jobs"], now, nrun=len(snap["jobs"]))
        self.assertAlmostEqual(sr["cards"][0][2], 48340.0, places=2)
        out_bl, stuck_bl = self.m.backlog_sched(now, [{"key": "q_big", "project": "pa", "par": 1, "since": now - 3600, "run": [], "hosts": ["h_vram"], "jobs": [big_spec]}], {"h_vram": sr})
        self.assertEqual((stuck_bl, out_bl[0]["t0"]), ({}, now + 1800.0))
        self.assertEqual(self.m.host_ready_wait(sim, x_big, now), (0, 1800.0))

        self._assert_keepalive_reclaim_and_startup(w, now, req_big)

    def _assert_keepalive_reclaim_and_startup(self, w, now, req_big):
        # 4) 可控保活回收与停保活后防双加回：total=49140、驱动保留 500 MiB、可控保活 6000 MiB（sample_f=42640）
        w.running.clear()
        w.ka_reg = str(self.d / "ka_reg")
        w.ka_card_reclaimable = lambda ci, ks=None: True
        w.info["gpus"][0]["free"] = 42640.0
        w.info["gpus"][0]["used"] = 6500.0
        w.gp = [{"hpid": 9001, "pid": 9001, "mb": 6000.0, "uuid": "GPU-0", "owner": "keepalive", "ka": False, "job": None, "_j": None}]
        snap_no_rec = w.snapshot({}, now=now, reclaim_ka=False)
        self.assertAlmostEqual(snap_no_rec["cards"][0]["free"], 42640.0, places=2)     # write_status 契约不变
        self.assertAlmostEqual(snap_no_rec["cards"][0]["sim_free"], 48640.0, places=2)  # 推演加回可控保活但保留 500 MiB 驱动保留
        sim_ka = self.m.sim_snapshot(snap_no_rec, None)
        self.assertAlmostEqual(sim_ka["cards"][0]["free"], 48640.0, places=2)
        self.assertNotIn("sim_free", sim_ka["cards"][0])
        # gpu_state 停掉保活后传新鲜 gpus（f=48640）：df=6000 抵消旧 gp 中 6000，绝不把 500 MiB 驱动保留加回成 49140
        snap_after_stop = w.snapshot({}, gpus=[(0, "GPU-0", 48640.0)], reclaim_ka=True, now=now)
        self.assertAlmostEqual(snap_after_stop["cards"][0]["free"], 48640.0, places=2)
        self.assertEqual(w.shadow(req_big, now, self.m.POLICY, set(), {}, gpus=[(0, "GPU-0", 48640.0)]), now)

        # 刚启动尚未采到 vram_by 的在跑任务（use={}）：t=now 保持与真放行零分叉，任务结束后自动归还物理显存且仍扣 500 MiB 驱动保留
        w.ka_reg = None
        w.gp = []
        w.info["gpus"][0] = {"i": 0, "uuid": "GPU-0", "name": "A6000", "total": 49140.0, "used": 24300.0, "free": 24340.0, "util": 40.0}
        w.running["run:new"] = {
            "key": "run:new", "kind": "queue", "project": "pb", "name": "bg_new", "pid": 10002,
            "t0": now - 5, "gpus": ["GPU-0"], "ngpu": 1, "vram": 24.0, "excl": None,
            "est": {"vram": 24.0, "ram": 2.0, "cpus": 1, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值"},
            "est_min": 20.0, "use": {},
            "q": {"key": "qb", "root": str(self.d), "jobs": "b.txt", "state": str(self.d), "logs": str(self.d), "project": "pb", "stop": "boundary"},
        }
        w.run_end = lambda j, t, **kw: now + 1200.0
        s_unseen = w.snapshot({}, now=now)
        sim_unseen = self.m.sim_snapshot(s_unseen, None)
        self.assertAlmostEqual(self.m.card_free(sim_unseen)["GPU-0"], self.m.card_free(s_unseen)["GPU-0"], places=2)
        self.assertAlmostEqual(sim_unseen["cards"][0]["free"], 48640.0, places=2)
        self.assertEqual(self.m.sim_snapshot(sim_unseen, None)["cards"][0]["free"], sim_unseen["cards"][0]["free"])
        self.assertEqual(w.shadow(req_big, now, self.m.POLICY, set(), {}), now + 1200.0)
        w.running.clear()

    def test_multi_host_upstream_hosts_fixture_room_key_and_init_holds(self):
        # 多主机真实上游集成（tests/fixtures.Hosts）：两台池主机经真实 Worker.snapshot -> sim_snapshot -> shared_room -> backlog_sched，
        # 校验单卡驱动保留透传、room_key 64 MiB 抗微抖动与 init_holds 滞回衔接
        now = self.hosts.now()
        w1 = self.hosts.worker("h1")
        w2 = self.hosts.worker("h2")
        for w, end_s in ((w1, 1200.0), (w2, 1260.0)):
            w.info = {
                "os": "linux",
                "gpus": [{"i": 0, "uuid": "GPU-%s-0" % w.host, "name": "A6000", "total": 49140.0, "used": 25600.0, "free": 23540.0, "util": 50.0}],
                "mem": {"limit": 128.0, "anon": 4.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs",
            }
            for k in range(2):
                w.running["run:%d" % k] = {
                    "key": "run:%d" % k, "kind": "queue", "project": "pb", "name": "bg_%d" % k, "pid": 20000 + k,
                    "t0": now - 600, "gpus": ["GPU-%s-0" % w.host], "ngpu": 1, "vram": 12.2, "excl": None,
                    "est": {"vram": 12.2, "ram": 2.0, "cpus": 1, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值"},
                    "est_min": 30.0, "use": {"vram_by": {"GPU-%s-0" % w.host: 12500.0}},
                    "q": {"key": "qb", "root": str(self.d), "jobs": "b.txt", "state": str(self.d), "logs": str(self.d), "project": "pb", "stop": "boundary"},
                }
            w.run_end = lambda j, t, es=end_s, **kw: now + (600.0 if j["name"] == "bg_0" else es)

        s1, s2 = w1.snapshot({}, now=now), w2.snapshot({}, now=now)
        sim1, sim2 = self.m.sim_snapshot(s1, None), self.m.sim_snapshot(s2, None)
        v1 = self.m.shared_room(sim1, s1["jobs"], now, nrun=len(s1["jobs"]))
        v2 = self.m.shared_room(sim2, s2["jobs"], now, nrun=len(s2["jobs"]))
        # 实测 23540 + 25000 = 48540（扣除 600 MiB 驱动保留）
        self.assertAlmostEqual(v1["cards"][0][2], 48540.0, places=2)
        # room_key 抗驱动 2 MiB 抖动，但变化 128 MiB 立即失效重推
        v1_jit = json.loads(json.dumps(v1))
        v1_jit["cards"][0][2] = 48538.0
        self.assertEqual(self.m.room_key(v1), self.m.room_key(v1_jit))
        v1_drop = json.loads(json.dumps(v1))
        v1_drop["cards"][0][2] = 48412.0
        self.assertNotEqual(self.m.room_key(v1), self.m.room_key(v1_drop))

        # init_holds 传现任 h2（1260s vs h1 1200s，差 60s <= 120s 滞回）→ 推演衔接选 h2 立屏障，h1 在 10m 正常跑小任务
        pol = dict(self.m.POLICY, own={"pa": "u_a", "pb": "u_b"}, pw={})
        lists = [
            {"key": "q_big", "project": "pa", "par": 1, "since": now - 3600, "run": [], "hosts": ["h1", "h2"], "pk": "/p/big.txt",
             "jobs": [row("big_x", 60, vram=36.0)]},
            {"key": "q_sm", "project": "pb", "par": 4, "since": now - 600, "run": [], "hosts": ["h1", "h2"],
             "jobs": [row("sm_%d" % i, 30, vram=12.0) for i in range(6)]},
        ]
        out, stuck = self.m.backlog_sched(now, lists, {"h1": v1, "h2": v2}, pol=pol, use={"pb": 20.0}, cuse={"pb": 20.0},
                                          init_holds={("/p/big.txt", "big_x"): ["h2"]})
        self.assertEqual(stuck, {})
        big_e = next(e for e in out if e["name"] == "big_x")
        self.assertEqual(big_e["host"], "h2")
        self.assertEqual(round((big_e["t0"] - now) / 60), 21)
        self.assertTrue(any(e["project"] == "pb" and e["host"] == "h1" and round((e["t0"] - now) / 60) == 10 for e in out))
        w1.running.clear()
        w2.running.clear()

    def test_ka_drop_gp_with_running_seen_does_not_lose_vram(self):
        # P1-1 回归：同卡在跑 seen=10000 + 保活 6000 + 驱动保留 500 + <512 底噪 300；
        # 真实 _ka_drop_gp 停保活传新鲜 gpus 后绝不把 df 从 seen 上倒扣，未 drop gp 时仅抵消 kr 且保留驱动与底噪
        now = T
        w = self.hosts.worker("h_ka")
        w.info = {
            "os": "linux",
            "gpus": [{"i": 0, "uuid": "GPU-0", "name": "A6000", "total": 49140.0, "used": 16300.0, "free": 32340.0, "util": 30.0}],
            "mem": {"limit": 128.0, "anon": 4.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs",
        }
        w.ka_reg = {"0": {"pid": 9999}}
        w.gp = [{"uuid": "GPU-0", "pid": 9999, "mb": 6000.0, "owner": "keepalive"}]
        w.running["run:j1"] = {
            "key": "run:j1", "kind": "queue", "project": "pb", "name": "j1", "pid": 10001,
            "t0": now - 600, "gpus": ["GPU-0"], "ngpu": 1, "vram": 10.0, "excl": None,
            "est": {"vram": 10.0, "ram": 2.0, "cpus": 1, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值"},
            "est_min": 30.0, "use": {"vram_by": {"GPU-0": 10000.0}},
            "q": {"key": "qb", "root": str(self.d), "jobs": "b.txt", "state": str(self.d), "logs": str(self.d), "project": "pb", "stop": "boundary"},
        }
        # 路径 A：未 drop gp 残留（kr=6000, df=6000 → kr_eff=0），seen=10000 完整保留，且 500 驱动保留 + 300 底噪仍生效
        for rk in (True, False):
            s_a = w.snapshot({}, gpus=[(0, "GPU-0", 38340.0)], reclaim_ka=rk, now=now)
            self.assertAlmostEqual(s_a["cards"][0]["free"], 48340.0, places=2)
            self.assertAlmostEqual(self.m.sim_snapshot(s_a, None)["cards"][0]["free"], 48340.0, places=2)
        # 路径 B：真实 _ka_drop_gp([0]) 清除 gp 保活记录（kr=0, df=6000），seen=10000 绝不被倒扣
        w._ka_drop_gp([0])
        for rk in (True, False):
            s_b = w.snapshot({}, gpus=[(0, "GPU-0", 38340.0)], reclaim_ka=rk, now=now)
            self.assertAlmostEqual(s_b["cards"][0]["free"], 48340.0, places=2)
            self.assertAlmostEqual(self.m.card_free(s_b)["GPU-0"], 48340.0 - 10240.0, places=2)
            self.assertAlmostEqual(self.m.card_free(self.m.sim_snapshot(s_b, None))["GPU-0"], 48340.0 - 10240.0, places=2)
        w.running.clear()

    def test_rmemo_unk_cut_expiry_switches_barrier_and_reserve_reuse_equivalence(self):
        # P1-2 回归：借用机 h0（cut=now+3600 + 1 unk）过期后自动切屏障到 h2（2 unk + +30m 释放 15G）挡住 sm1 插队；
        # 同时验证 RESERVE_REUSE=True/False 等价及 ready_at unk 分支对 cut_u + durk 拼卡降速复核
        now = T
        views = {
            "h0": {
                "cards": [[0, 40000.0, 40000.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0],
                "tags": {}, "os": "Linux", "cut": [now + 3600, False],
                "jobs": [[now - 600, None, "u0", [0], [35000.0], 2.0, 1.0, 1, None, None, 0, 0, []]],
            },
            "h2": {
                "cards": [[0, 40000.0, 40000.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0],
                "tags": {}, "os": "Linux",
                "jobs": [
                    [now - 600, None, "u1", [0], [12000.0], 2.0, 1.0, 1, None, None, 0, 0, []],
                    [now - 600, None, "u2", [0], [12000.0], 2.0, 1.0, 1, None, None, 0, 0, []],
                    [now - 600, now + 1800, "k1", [0], [15000.0], 2.0, 1.0, 1, None, None, 0, 0, []],
                ],
            },
        }
        lists = [
            {"key": "q_big", "project": "pa", "par": 1, "since": now - 3600, "run": [], "hosts": ["h0", "h2"],
             "jobs": [row("big", 50, vram=25.0, cut=60.0)]},
            {"key": "q_sm", "project": "pb", "par": 1, "since": now - 600, "run": [], "hosts": ["h0", "h2"],
             "jobs": [row("sm1", 30, vram=10.0)]},
        ]
        pol = dict(self.m.POLICY, own={"pa": "u_a", "pb": "u_b"}, pw={})
        out_on, st_on = self.m.backlog_sched(now, lists, views, pol=pol, use={"pb": 20.0}, cuse={"pb": 20.0})
        with mock.patch.object(self.m.forecast, "RESERVE_REUSE", False):
            out_off, st_off = self.m.backlog_sched(now, lists, views, pol=pol, use={"pb": 20.0}, cuse={"pb": 20.0})
        self.assertEqual((out_on, st_on), (out_off, st_off))
        self.assertEqual(out_on, [])   # t=+30m 时 h0 已超 cut，屏障切换到 h2 拦住 sm1 不得插队

        # ready_at unk 分支在 cut_u 下遇拼卡变慢 durk：单跑 40m<=50m 但同卡已有 1 个已知任务 k=2 变 80m>50m 时必须返回 None
        v_cut = {
            "cards": [[0, 40000.0, 40000.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0],
            "tags": {}, "os": "Linux", "cut": [now + 3000, False],
            "jobs": [
                [now - 600, None, "u0", [0], [20000.0], 2.0, 1.0, 1, None, None, 0, 0, []],
                [now - 600, now + 3600, "k_long", [0], [10000.0], 2.0, 1.0, 1, None, None, 0, 0, []],
            ],
        }
        rh = self.m._RoomHost(v_cut)
        dk_cut = lambda k: {"min": 40.0 if k <= 1.5 else 80.0, "cut": 40.0 if k <= 1.5 else 80.0}
        x_cut = dict(row("x_cut", 40, vram=25.0, cut=40.0, durk=dk_cut), key="q|x_cut", lane="q", project="pa", allowed=None)
        self.assertIsNone(rh.ready_at(x_cut, now, now + 7200))

    def test_barrier_on_smaller_host_does_not_report_false_fair_share(self):
        # P2-1 回归：h24（24G）有用户 A 屏障，h48（48G）满卡；用户 B 40G 任务硬件放不下 h24，绝不误报虚假 fair_share
        now = T
        views = {
            "h24": {
                "cards": [[0, 24000.0, 24000.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0],
                "tags": {}, "os": "Linux",
                "jobs": [[now - 600, now + 1800, "bg24", [0], [12000.0], 2.0, 1.0, 1, None, None, 0, 0, []]],
            },
            "h48": {
                "cards": [[0, 48000.0, 48000.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0],
                "tags": {}, "os": "Linux",
                "jobs": [[now - 600, now + 1800, "bg48", [0], [44000.0], 2.0, 1.0, 1, None, None, 0, 0, []]],
            },
        }
        lists = [
            {"key": "q_a", "project": "pa", "par": 1, "since": now - 3600, "run": [], "hosts": ["h24"],
             "jobs": [row("a_20g", 60, vram=20.0)]},
            {"key": "q_b", "project": "pb", "par": 1, "since": now - 600, "run": [], "hosts": ["h24", "h48"],
             "jobs": [row("b_40g", 60, vram=40.0)]},
        ]
        pol = dict(self.m.POLICY, own={"pa": "u_a", "pb": "u_b"}, pw={})
        rs = {}
        out, stuck = self.m.backlog_sched(now, lists, views, pol=pol, use={"pb": 20.0}, cuse={"pb": 20.0}, reasons=rs)
        self.assertEqual((len(out), stuck), (2, {}))
        ks = [r["k"] for r in rs.get("q_b") or ()]
        self.assertNotIn("fair_share", ks)
        self.assertIn("static_cap", ks)


class EtaP1BacklogPsReclaimAndPerfTest(UnitBase, MediumTest):
    """Issue #920 阶段 P1：算力池 backlog_sched PS 动态加减速、UTIL_FULL、稳态回收事件、多主机集成与 1600 任务性能基准。"""

    def test_backlog_ps_dynamic_and_barrier_backfill_guard(self):
        now = T
        dk2 = lambda k: {"min": 60.0 if k <= 1.5 else 120.0}
        # 1) k=2->1 提速 + 下游依赖自动提前：bg 占 10G 剩 30m，j1(单 60m/双 120m) 同卡拼入 -> t=30m 提速于 75m 完工，下游 dep1 75m 开跑
        v1 = view((0, 48))
        v1["jobs"] = [[now, now + 1800, "bg", [0], [10240.0], 2.0, 1.0, 1, None, None, 0, 0, []]]
        out1, stuck1 = self.m.backlog_sched(now, [
            {"key": "q1", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [row("j1", 60, vram=10.0, durk=dk2)]},
            {"key": "q2", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [row("d1", 10, vram=10.0, deps=["pa/j1"])]},
        ], {"h0": v1})
        self.assertEqual(stuck1, {})
        m1 = {e["name"]: (round((e["t0"] - now) / 60), round((e["t1"] - now) / 60)) for e in out1}
        self.assertEqual(m1, {"j1": (0, 75), "d1": (75, 85)})
        # 2) 屏障回填 PS 防拖慢：h0 上 j_run(+30m 完，单 30m/双 60m) + 高优大显存 big1(+30m 屏障)；回填 s_bf(5m) 若拼入把 j_run 拖超 30m 必须拦
        v2 = view((0, 48))
        v2["jobs"] = [[now, now + 1800, "j_run", [0], [15000.0], 2.0, 1.0, 1, None, None, 0, 0, []]]
        v2["job_util"] = {"0": 70}
        pol = dict(self.m.POLICY, own={"pa": "ua", "pb": "ub"}, pw={})
        out2, _ = self.m.backlog_sched(now, [
            {"key": "qb", "project": "pa", "par": 1, "since": now - 3600, "run": [], "hosts": ["h0"], "jobs": [row("big1", 30, vram=40.0)]},
            {"key": "qs", "project": "pb", "par": 1, "since": now - 600, "run": [], "hosts": ["h0"], "jobs": [dict(row("s_bf", 5, vram=10.0), util=70.0)]},
        ], {"h0": v2}, pol=pol, use={"pb": 20.0}, cuse={"pb": 20.0})
        m2 = {e["name"]: round((e["t0"] - now) / 60) for e in out2}
        self.assertEqual(m2["big1"], 30)
        self.assertGreaterEqual(m2["s_bf"], 60)
        # 3) _RoomHost.ready_at 与 par_gate 零分叉：par=1/room_run_snap 在 flag "f" 卡上立即可跑；par=2 同车道加行拦至 +30m
        vf = {"cards": [[0, 48000.0, 48000.0, "f"]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0],
              "tags": {}, "os": "Linux", "nrun": 1, "jobs": [[now - 60, now + 1800, "hot", [0], [10000.0], 2.0, 1.0, 1, None, None, 0, 0, []]]}
        rh = self.m._RoomHost(vf)
        rh.own[0]["lane"] = "q"
        x_p1 = dict(row("p1", 20, vram=10.0), key="q1|p1", lane="q1", project="pa", allowed=None, par=1)
        self.assertIsNotNone(rh.place(x_p1, now))
        self.assertEqual(self.m.host_ready_wait(self.m.room_run_snap({"shared_room": vf}, now), x_p1, now), (0, 0.0))
        x_p2 = dict(row("p2", 20, vram=10.0), key="q|p2", lane="q", project="pa", allowed=None, par=2)
        self.assertIsNone(rh.place(x_p2, now))
        self.assertEqual(rh.code, "card_cap")
        self.assertEqual(rh.ready_at(x_p2, now, now + 7200), (0, 1800.0))
        # 4) backlog_sched 自动回填 V.own(project=None) 的 lane：q_par2 已跑 hot(util=92%) 时同车道 j1 拦至 +30m，独立 par=1 立即可跑
        vf2 = dict(vf, job_util={"0": 92})
        o_u2, _ = self.m.backlog_sched(now, [
            {"key": "q_par2", "project": "pa", "par": 2, "since": now, "run": [("pa", "hot", now + 1800)], "hosts": ["h0"], "jobs": [row("j1", 20, vram=10.0)]},
            {"key": "q_p1", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [row("solo1", 20, vram=10.0)]},
        ], {"h0": vf2})
        by_u2 = {e["name"]: round((e["t0"] - now) / 60) for e in o_u2}
        self.assertEqual(by_u2, {"solo1": 0, "j1": 30})

    def test_backlog_reclaim_cpu_ram_vram_and_no_optimistic_release(self):
        now = T
        # 1) shared_room.reclaim 驱动 backlog_sched + ready_at：在跑任务 +3m 回收 CPU / +5m 释放显存
        v_rec = {"cards": [[0, 48000.0, 48000.0, ""]], "ng": 1, "cap": 8, "cpu": 8, "mem": [100.0, 8.0, 128.0], "mem_anon": 16.0,
                 "tags": {}, "os": "Linux", "nrun": 1,
                 "jobs": [[now - 60, now + 3600, "r0", [0], [40000.0], 64.0, 7.0, 1, None, None, 0, 0, []]],
                 "reclaim": {"0": [[now + 180, "cpu", 2.0], [now + 300, "vram", 0.0], [now + 600, "ram", 16.0]]}}
        rh = self.m._RoomHost(v_rec)
        x_g = dict(row("g1", 20, vram=30.0, cpus=4), ram=60.0, key="q|g1", lane="q", project="pa", allowed=None)
        self.assertEqual(rh.ready_at(x_g, now, now + 7200), (0, 600.0))
        out, stuck = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [x_g]}], {"h0": v_rec})
        self.assertEqual((stuck, round(out[0]["t0"] - now)), ({}, 600))
        # 2) 新放行手写 ram= 任务有 live_ram 稳定证据 -> +30m 收缩放行下一行；无 live_ram 保守等到 +120m
        v_mem = {"cards": [[0, 48000.0, 48000.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [100.0, 8.0, 128.0], "mem_anon": 16.0, "tags": {}, "os": "Linux", "jobs": []}
        js = [dict(row("m_s1", 120, vram=10.0), ram=64.0, ram_src="提示值"), dict(row("m_s2", 120, vram=10.0), ram=64.0, ram_src="提示值")]
        o_lr, _ = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 2, "since": now, "run": [], "hosts": ["h0"], "jobs": js}],
                                       {"h0": v_mem}, live_ram={("name", "pa", "m"): 8.0})
        self.assertEqual([round((e["t0"] - now) / 60) for e in o_lr], [0, 30])
        o_no, _ = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 2, "since": now, "run": [], "hosts": ["h0"], "jobs": js}], {"h0": v_mem})
        self.assertEqual([round((e["t0"] - now) / 60) for e in o_no], [0, 120])
        # 3) vram_tail_min 保守护栏：有 v_back>0 或 v_tail<=3m 返回 None；2 条稳定尾段返回下界 min
        h_ok = [usage_row("vt_s1", "pa", 0, 3600, v_back=0, v_tail=15.0), usage_row("vt_s2", "pa", 100, 3700, v_back=0, v_tail=20.0)]
        self.assertEqual(self.m.vram_tail_min(h_ok, {"project": "pa", "name": "vt_s3"}), 15.0)
        self.assertIsNone(self.m.vram_tail_min(h_ok + [usage_row("vt_s3", "pa", 200, 3800, v_back=1, v_tail=15.0)], {"project": "pa", "name": "vt_s4"}))

    def test_multi_host_upstream_ps_reclaim_and_1600_perf(self):
        # 1) 多主机 Hosts 真实上游集成：snapshot -> _sim_base -> sim_snapshot -> shared_room -> room_key -> backlog_sched
        now = self.hosts.now()
        w1, w2 = self.hosts.worker("h1"), self.hosts.worker("h2")
        for w in (w1, w2):
            w.info = {"os": "linux", "gpus": [{"i": 0, "uuid": "G-%s-0" % w.host, "name": "A6000", "total": 49140.0, "used": 10000.0, "free": 39140.0, "util": 92.0}],
                      "mem": {"limit": 128.0, "anon": 16.0}, "cpu_quota": 16.0, "cpu_quota_src": "cfs"}
            w.hist = [usage_row("vt_s1", "pa", now - 9000, now - 5400, v_back=0, v_tail=20.0, gpus=["G-%s-0" % w.host]),
                      usage_row("vt_s2", "pa", now - 8000, now - 4400, v_back=0, v_tail=25.0, gpus=["G-%s-0" % w.host])]
        w1.ufull = {"G-h1-0"}
        w1.running["r1"] = {"key": "r1", "kind": "queue", "project": "pa", "name": "vt_s3", "t0": now - 600, "gpus": ["G-h1-0"], "ngpu": 1,
                            "est": {"vram": 40.0, "ram": 8.0, "cpus": 8, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值", "util": 95.0},
                            "use": {"vram_by": {"G-h1-0": 10000.0}, "pk0": now - 60, "pks": [[now - 10, 2.0]], "cores": 2.0, "t": now}}
        w1.run_end = lambda j, t, **kw: now + 3600.0
        s1 = w1._sim_base(w1.snapshot({}, now=now), now, self.m.POLICY)
        S1 = dict(self.m.sim_snapshot(s1, None), ufull=set(w1.ufull))
        v1 = self.m.shared_room(S1, S1["jobs"], now, nrun=len(S1["jobs"]), model="A6000")
        v2 = self.m.shared_room(self.m.sim_snapshot(w2.snapshot({}, now=now), None), [], now, nrun=0, model="A6000")
        self.assertIn("f", v1["cards"][0][3])
        self.assertTrue(v1.get("reclaim") and v1.get("job_util"))
        self.assertIsInstance(self.m.room_key(v1), str)
        out_h, stuck_h = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 2, "since": now, "run": [], "hosts": ["h1", "h2"],
                                                     "jobs": [row("n1", 30, vram=35.0), row("n2", 30, vram=35.0)]}], {"h1": v1, "h2": v2})
        self.assertEqual(stuck_h, {})
        by_n = {e["name"]: (e["host"], round((e["t0"] - now) / 60)) for e in out_h}
        self.assertEqual(by_n["n1"], ("h2", 0))
        self.assertEqual(by_n["n2"], ("h2", 30))
        # 2) 1600 任务异构池含 PS 动态倍率性能基准（与同文件其余 1600 任务对齐 < 5s，且 durk 调用受缓存收敛）
        mk_v = lambda ng, gb, mod: {"cards": [[i, gb * 1024, gb * 1024, ""] for i in range(ng)], "ng": ng, "cap": 32, "cpu": 32,
                                    "mem": [256.0, 12.8, 256.0], "tags": {}, "os": "Linux", "model": mod, "jobs": []}
        views = {"h1": mk_v(4, 48, "A6000"), "h2": mk_v(4, 48, "A6000"), "h3": mk_v(2, 24, "RTX4090"), "h4": mk_v(2, 24, "RTX4090")}
        calls = [0]
        def dk_perf(k, model=None):
            calls[0] += 1
            m = (20.0 if model == "RTX4090" else 30.0) * (1.0 if k <= 1.5 else 1.5)
            return {"min": m, "cut": m * 1.2}
        dk_perf._has_model = True
        mk_r = lambda nm, d: dict(row(nm, d, vram=20.0, cpus=2, durk=dk_perf), ram=8.0, util=40.0)
        lists = [{"key": "q%d" % q, "project": "p%d" % q, "par": 10 if q < 2 else 6, "since": now + q, "run": [], "hosts": sorted(views),
                  "jobs": [mk_r("j%d_%d" % (q, i), 20 + q * 5) for i in range(600 if q < 2 else 400)]} for q in range(3)]
        t0 = time.process_time()
        out_p, st_p = self.m.backlog_sched(now, lists, views, pol=dict(self.m.POLICY, own={"p0": "u1", "p1": "u2", "p2": "u3"}, pw={}), use={}, cuse={})
        dt = time.process_time() - t0
        self.assertEqual((len(out_p), st_p), (1600, {}))
        self.assertLess(dt, 5.0, "1600 任务含 PS 异构池耗时 %.3fs 超 5s" % dt)
        self.assertLess(calls[0], 1600 * 6, "PS 缓存未生效：calls=%d" % calls[0])

    def test_rmemo_ver_ea_split_and_own_reclaim_ps_persistence(self):
        # 预审回归 P1-1（V.ver 与 len(V.ends_at) 分离防 rmemo 击穿）与 P1-2（V.own 消费 reclaim 后 PS 减速落盘不丢失）
        now = T
        # 1) P1-1：h0 在 +120s 触发 cpu_warm（V.ver++ 但 ends_at 不增），big30 建 rmemo，+300s hi_long 抢上 h0 -> RESERVE_REUSE=True/False 严格等价
        v0 = {"cards": [[0, 48000.0, 48000.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0], "tags": {}, "os": "Linux", "nrun": 1,
              "jobs": [[now - 60, now + 1200, "j0", [0], [10000.0], 4.0, 8.0, 1, None, None, 0, 0, []]],
              "reclaim": {"0": [[now + 120, "cpu", 2.0]]}}
        v1 = {"cards": [[0, 48000.0, 48000.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0], "tags": {}, "os": "Linux", "nrun": 1,
              "jobs": [[now - 60, now + 1800, "j1", [0], [10000.0], 4.0, 2.0, 1, None, None, 0, 0, []]]}
        pol = dict(self.m.POLICY, own={"pa": "ua", "pb": "ub", "pc": "uc"}, pw={})
        lists = [
            {"key": "q_hi", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [row("hi_long", 120, vram=10.0, deps=["pa/d5"])]},
            {"key": "q_big", "project": "pb", "par": 1, "since": now - 3600, "run": [], "hosts": ["h0", "h1"], "jobs": [dict(row("big30", 60, vram=10.0), excl="gpu")]},
            {"key": "q_sm", "project": "pc", "par": 1, "since": now, "run": [], "hosts": ["h1"], "jobs": [row("sm_block", 40, vram=10.0, deps=["pc/d15"])]},
        ]
        ends_in = {("pa", "d5"): now + 300, ("pc", "d15"): now + 900}
        res_pair = []
        for rr in (True, False):
            with mock.patch.object(self.m, "RESERVE_REUSE", rr):
                o, _ = self.m.backlog_sched(now, lists, {"h0": v0, "h1": v1}, ends=dict(ends_in), pol=pol, use={"pa": 0.0, "pb": 5.0, "pc": 10.0}, cuse={"pa": 0.0, "pb": 5.0, "pc": 10.0})
                res_pair.append([(e["name"], e["host"], round((e["t0"] - now) / 60, 1)) for e in o])
        self.assertEqual(res_pair[0], res_pair[1])
        # 2) P1-2：own0(util=60%, t1=+60m) 在 +1m 触发 cpu_warm 后，+2m co(util=60%, 30m) 拼入同卡 -> own0 PS 减速至 +66m，big_wait 须等到 +66m（与无回收对照严格一致）
        base_v = {"cards": [[0, 48000.0, 48000.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0], "tags": {}, "os": "Linux", "nrun": 1,
                  "jobs": [[now, now + 3600, "own0", [0], [15000.0], 4.0, 8.0, 1, None, None, 0, 0, []]], "job_util": {"0": 60}}
        l_ps = [{"key": "q1", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [dict(row("co", 30, vram=10.0, deps=["pa/d2"]), util=60.0)]},
                {"key": "q2", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [row("big_wait", 10, vram=35.0)]}]
        o_rec, _ = self.m.backlog_sched(now, l_ps, {"h0": dict(base_v, reclaim={"0": [[now + 60, "cpu", 2.0]]})}, ends={("pa", "d2"): now + 120})
        o_ctl, _ = self.m.backlog_sched(now, l_ps, {"h0": dict(base_v)}, ends={("pa", "d2"): now + 120})
        fmt = lambda xs: [(e["name"], round((e["t0"] - now) / 60, 1), round((e["t1"] - now) / 60, 1)) for e in xs]
        self.assertEqual(fmt(o_rec), fmt(o_ctl))
        self.assertEqual(dict((x[0], x[1]) for x in fmt(o_rec))["big_wait"], 66.0)

    def test_codex_p2_vown_sync_vtail_shared_room_and_par_lvl(self):
        # 复审回归：P2-4860595451(V.own PS 同步并行窗口与依赖) / P2-4860595465(shared_room 传 _vtail_s) / P2-4860595488(par_lvl 补位)
        now = T
        # 1) V.own r0(util=60%, 剩 60m) 被 +2m 拼入的 co(util=60%, 30m) 拖至 +66m -> 同清单 par=1 下一行与下游依赖均须等到 +66m
        v_own = {"cards": [[0, 48000.0, 48000.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0], "tags": {}, "os": "Linux", "nrun": 1,
                 "jobs": [[now, now + 3600, "r0", [0], [15000.0], 4.0, 2.0, 1, None, None, 0, 0, []]], "job_util": {"0": 60}}
        o1, _ = self.m.backlog_sched(now, [
            {"key": "qa", "project": "pa", "par": 1, "since": now, "run": [("pa", "r0", now + 3600)], "hosts": ["h0"], "jobs": [row("a_next", 10, vram=10.0)]},
            {"key": "qb", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [dict(row("co", 30, vram=10.0, deps=["pb/d2"]), util=60.0)]},
            {"key": "qc", "project": "pc", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [row("d_after", 10, vram=10.0, deps=["pa/r0"])]},
        ], {"h0": v_own}, ends={("pb", "d2"): now + 120, ("pa", "r0"): now + 3600})
        m1 = {e["name"]: round((e["t0"] - now) / 60, 1) for e in o1}
        self.assertEqual((m1["a_next"], m1["d_after"]), (66.0, 66.0))
        # 2) shared_room 保留 _vtail_s(4 元组) 随 PS 从 +43m 推迟至 +49m，且与实测 v_off 固定 3 元组区分 room_key 且不随 PS 漂移
        snap_b = {"cards": [{"i": 0, "uuid": "G0", "total": 48000.0, "free": 48000.0, "keep": 0.0, "other": 0.0, "ka": False}],
                  "ngpus": 1, "os": "Linux", "room": 128.0, "margin": 8.0, "limit": 128.0, "cpu_cap": 16, "cpu_room": 16,
                  "jobs": [], "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": set(), "unacct_info": {}}
        j_t = {"key": "j0", "name": "r0", "project": "pa", "t0": now, "t1": now + 3600, "gpus": ["G0"], "vram": {"G0": 35000.0},
               "ram": 4.0, "cpu": 2.0, "ngpu": 1, "excl": None, "tag": None, "hold": False, "util": 60.0,
               "reclaim": [[now + 2580.0, "vram", 0.0]], "_vtail_s": 1020.0}
        j_f = dict(j_t)
        j_f.pop("_vtail_s")
        sr_t = self.m.shared_room(snap_b, [j_t], now, nrun=1)
        sr_f = self.m.shared_room(snap_b, [j_f], now, nrun=1)
        self.assertEqual((len(sr_t["reclaim"]["0"][0]), len(sr_f["reclaim"]["0"][0])), (4, 3))
        self.assertNotEqual(self.m.room_key(sr_t), self.m.room_key(sr_f))
        l_vt = [{"key": "q1", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [dict(row("co", 30, vram=10.0, deps=["pa/d2"]), util=60.0)]},
                {"key": "q2", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [row("big_v", 10, vram=35.0)]}]
        ot, _ = self.m.backlog_sched(now, l_vt, {"h0": sr_t}, ends={("pa", "d2"): now + 120})
        of, _ = self.m.backlog_sched(now, l_vt, {"h0": sr_f}, ends={("pa", "d2"): now + 120})
        self.assertEqual(round((next(e for e in ot if e["name"] == "big_v")["t0"] - now) / 60, 1), 49.0)
        self.assertEqual(round((next(e for e in of if e["name"] == "big_v")["t0"] - now) / 60, 1), 43.0)
        # 3) P2-4860595488：backlog_sched 透传 par_lvl，par=3/par_lvl=3 在吃满卡上 0m 补位放行，par_lvl=0 拦至 +30m
        vf = {"cards": [[0, 48000.0, 48000.0, "f"]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0], "tags": {}, "os": "Linux", "nrun": 1,
              "jobs": [[now - 60, now + 1800, "hot", [0], [10000.0], 2.0, 1.0, 1, None, None, 0, 0, []]], "job_util": {"0": 92}}
        o_lv, _ = self.m.backlog_sched(now, [{"key": "ql", "project": "pa", "par": 3, "par_lvl": 3, "since": now, "run": [("pa", "hot", now + 1800)], "hosts": ["h0"], "jobs": [row("jf", 20, vram=10.0)]}], {"h0": vf})
        o_no, _ = self.m.backlog_sched(now, [{"key": "ql", "project": "pa", "par": 3, "since": now, "run": [("pa", "hot", now + 1800)], "hosts": ["h0"], "jobs": [row("jf", 20, vram=10.0)]}], {"h0": vf})
        self.assertEqual((round((o_lv[0]["t0"] - now) / 60), round((o_no[0]["t0"] - now) / 60)), (0, 30))

    def test_circuit_breaker_shared_room_vrel_and_lt1_ps(self):
        # 熔断回归：P2-4860992181（shared_room/room_key/_RoomHost 保留恢复 vrel，单机=跨机）与 P2-4860992212（倍率 <1 跨机继续推钟）
        now = T
        # 1) vrel=True 离卡任务在 shared_room 中保留 vrel 标记，_RoomHost 不再计入 GPU 并发（单机 60m == 跨机 60m，绝非 120m）
        dk2 = lambda k: {"min": 60.0 if k <= 1.5 else 120.0}
        snap = {"cards": [{"i": 0, "uuid": "G0", "total": 48000.0, "free": 48000.0, "keep": 0.0, "other": 0.0, "ka": False}],
                "ngpus": 1, "os": "Linux", "room": 128.0, "margin": 8.0, "limit": 128.0, "cpu_cap": 16, "cpu_room": 16,
                "jobs": [], "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": set(), "unacct_info": {}}
        j_vrel = {"key": "r0", "lane": "r0", "name": "r0", "project": "pb", "t0": now - 600, "t1": now + 3600, "gpus": ["G0"],
                  "vram": {"G0": 0.0}, "ram": 4.0, "cpu": 2.0, "ngpu": 1, "excl": None, "tag": None, "hold": False, "vrel": now - 300, "use": {}, "cards": 0.25}
        j_novr = {k: v for k, v in j_vrel.items() if k != "vrel"}
        sr_v = self.m.shared_room(snap, [j_vrel], now, nrun=1)
        sr_n = self.m.shared_room(snap, [j_novr], now, nrun=1)
        self.assertEqual(sr_v.get("vrel"), [0])
        self.assertNotIn("vrel", sr_n)
        self.assertNotEqual(self.m.room_key(sr_v), self.m.room_key(sr_n))
        o_sim, _ = self.m.simulate(now, dict(snap, jobs=[j_vrel], who="", kept=False, cut=None, brief=True, gangs={}, gfirst={}, gholds={}),
                                   [{"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "jobs": [row("j1", 60, vram=10.0, durk=dk2)]}], set())
        o_bl, _ = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h0"],
                                              "jobs": [row("j1", 60, vram=10.0, durk=dk2)]}], {"h0": sr_v})
        self.assertEqual((round((o_sim[0]["t1"] - now) / 60, 1), round((o_bl[0]["t1"] - now) / 60, 1)), (60.0, 60.0))
        # 2) 倍率 < 1（durk(1)=60, durk(2)=30）：短任务 +10m 退出后跨机 backlog_sched 继续推钟结算 -> 50.0m
        dk_lt1 = lambda k: {"min": 60.0 if k <= 1.5 else 30.0}
        v_lt = view((0, 48))
        v_lt["jobs"] = [[now, now + 600, "short", [0], [10000.0], 2.0, 1.0, 1, None, None, 0, 0, []]]
        o_lt, _ = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h0"],
                                              "jobs": [row("fast", 60, vram=10.0, durk=dk_lt1)]}], {"h0": v_lt})
        self.assertEqual((round((o_lt[0]["t0"] - now) / 60, 1), round((o_lt[0]["t1"] - now) / 60, 1)), (0.0, 50.0))
        # 3) Round 3 P2（4861678702）：无后续任务且初始 factor=1 时，同卡 +30m 未来本机计划行仍须推进事件时钟，精确结算 66.0m（绝非 72.0m）
        v_fut = {"cards": [[0, 48000.0, 48000.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0], "tags": {}, "os": "Linux", "nrun": 0,
                 "jobs": [[now + 1800, now + 5400, "plan30", [0], [10000.0], 2.0, 1.0, 1, None, None, 0, 0, []]], "job_util": {"0": 60}}
        o_fut, _ = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h0"],
                                               "jobs": [dict(row("solo60", 60, vram=10.0), util=60.0)]}], {"h0": v_fut})
        self.assertEqual((round((o_fut[0]["t0"] - now) / 60, 1), round((o_fut[0]["t1"] - now) / 60, 1)), (0.0, 66.0))

    def test_round4_full_identity_run_binding_no_cross_host_clobber(self):
        # Round 4 P2（4866544571）：跨主机/跨项目同名任务按 (host, project, name) 完整身份绑定，绝不篡改他机共享并行窗口
        now = T
        snap = {"cards": [{"i": 0, "uuid": "G0", "total": 48000.0, "free": 38000.0, "keep": 0.0, "other": 0.0, "ka": False}],
                "ngpus": 1, "os": "Linux", "room": 128.0, "margin": 8.0, "limit": 128.0, "cpu_cap": 16, "cpu_room": 16,
                "jobs": [], "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": set(), "unacct_info": {}}
        ja = {"key": "ra", "lane": "ra", "name": "train", "project": "priv", "t0": now, "t1": now + 3600, "gpus": ["G0"],
              "vram": {"G0": 10000.0}, "ram": 4.0, "cpu": 2.0, "ngpu": 1, "excl": None, "tag": None, "hold": False, "util": 60.0, "use": {}, "cards": 0.25}
        jb = dict(ja, key="rb", lane="rb", project="pa", t1=now + 7200)
        va = self.m.shared_room(snap, [ja], now, nrun=1)
        vb = self.m.shared_room(snap, [jb], now, nrun=1)
        self.assertEqual((va.get("proj"), vb.get("proj")), ({"0": "priv"}, {"0": "pa"}))
        self.assertNotEqual(self.m.room_key(va), self.m.room_key(vb))
        self.assertEqual(self.m._RoomHost(va).own[0]["project"], "priv")
        # 1) 带 proj 与第 6 项 host="B"、2) 旧版同伴机 A 缺 proj 但 run 带 host="B"：A 拼入 30m 60% 任务绝不把 B 的 pa/train 从 120m 改成 66m
        for tag, va_in in (("with_proj", va), ("legacy_no_proj", {k: v for k, v in va.items() if k != "proj"})):
            with self.subTest(case=tag):
                lists = [
                    {"key": "q_co", "project": "pc", "par": 1, "since": now, "run": [], "hosts": ["A"],
                     "jobs": [dict(row("co30", 30, vram=10.0), util=60.0)]},
                    {"key": "q_sh", "project": "pa", "par": 1, "since": now, "run": [("pa", "train", now + 7200, 0.25)],
                     "run_hosts": ["B"], "hosts": ["A", "B"], "jobs": [row("next_pa", 20, vram=10.0)]},
                ]
                out, _ = self.m.backlog_sched(now, lists, {"A": va_in, "B": vb})
                m_out = {e["name"]: round((e["t0"] - now) / 60, 1) for e in out}
                self.assertEqual((m_out["co30"], m_out["next_pa"]), (0.0, 120.0))

    def test_round5_future_book_row_ps_activation_and_nonmono_exit(self):
        # Round 5 P2（4866799348 + 4866799345）：跨机非单调 durk(1/2/3)=60/120/60 退出换档 + 未来入卡 book 行激活 PS 结算与回传
        now = T
        # 1) 非单调 durk(1/2/3)=60/120/60：无其他无关队列时，同卡 10m/90m 既有任务在 10m 退出触发 k=3->2 减速 -> 100.0m
        dk_nm = lambda k: {"min": 120.0 if 1.5 < k < 2.5 else 60.0}
        v_nm = view((0, 48))
        v_nm["jobs"] = [[now, now + 600, "e10", [0], [8000.0], 2.0, 1.0, 1, None, None, 0, 0, []],
                        [now, now + 5400, "e90", [0], [8000.0], 2.0, 1.0, 1, None, None, 0, 0, []]]
        o_nm, _ = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h0"],
                                              "jobs": [row("j_nm", 60, vram=8.0, durk=dk_nm)]}], {"h0": v_nm})
        self.assertEqual(round((o_nm[0]["t1"] - now) / 60, 1), 100.0)
        # 2) 未来本机计划行 plan30（t0=+30m, 独跑 60m, util=60%）入卡时与在跑共享任务 sh60(util=60%) 拼卡 -> sh60 66m 完工，plan30 96m 完工并回传 live_out
        v_bk = {"cards": [[0, 48000.0, 48000.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0], "tags": {}, "os": "Linux", "nrun": 0,
                "jobs": [[now + 1800, now + 5400, "plan30", [0], [10000.0], 2.0, 1.0, 1, None, None, 0, 0, []]],
                "job_util": {"0": 60}, "ps_d0": {"0": 3600}, "proj": {"0": "pa"}}
        live_adj = {}
        o_bk, _ = self.m.backlog_sched(now, [
            {"key": "q1", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [dict(row("sh60", 60, vram=10.0), util=60.0)]},
            {"key": "q2", "project": "pc", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [row("big_v", 10, vram=40.0)]},
        ], {"h0": v_bk}, live_out=live_adj)
        m_bk = {e["name"]: (round((e["t0"] - now) / 60, 1), round((e["t1"] - now) / 60, 1)) for e in o_bk}
        self.assertEqual((m_bk["sh60"], m_bk["big_v"][0]), ((0.0, 66.0), 96.0))
        self.assertEqual(round((live_adj[("h0", 0)][0] - now) / 60, 1), 96.0)

    def test_round8_backlog_unknown_t1_ps_recalc_and_ps_k_compat(self):
        # Round 8 P2（4867290569 + 4867290556）：跨机无估时(t1=None)任务拼卡重算既有 PS 至 72.0m + 旧同伴缺 ps_k 平滑回退
        now = T
        v_live = {"cards": [[0, 48000.0, 38000.0, ""]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0],
                  "tags": {}, "os": "Linux", "nrun": 1, "job_util": {"0": 60}, "proj": {"0": "pa"},
                  "jobs": [[now, now + 3600, "r60", [0], [10000.0], 2.0, 1.0, 1, None, None, 0, 0, []]]}
        live_adj = {}
        o_u, _ = self.m.backlog_sched(now, [
            {"key": "qu", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"],
             "jobs": [dict(row("unk", None, vram=10.0), util=60.0)]},
            {"key": "qd", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h0"],
             "jobs": [row("dep", 10, vram=10.0, deps=["pa/r60"])]},
        ], {"h0": v_live}, ends={("pa", "r60"): now + 3600}, live_out=live_adj)
        m_u = {e["name"]: e for e in o_u}
        self.assertIsNone(m_u["unk"]["t1"])
        self.assertEqual((round((live_adj[("h0", 0)][0] - now) / 60, 1), round((m_u["dep"]["t0"] - now) / 60, 1)), (72.0, 72.0))

    def test_round9_backlog_ufull_init_reevaluates_on_peer_exit(self):
        # Round 9 P2（4867495268）：共享快照带 f 标记 + 两 60% 运行任务(10m/60m) + par=3 -> 第 3 行在 10.0m 正确补入（绝非 51.7m）
        now = T
        v_f = {"cards": [[0, 48000.0, 28000.0, "f"]], "ng": 1, "cap": 16, "cpu": 16, "mem": [128.0, 8.0, 128.0],
               "tags": {}, "os": "Linux", "nrun": 2, "job_util": {"0": 60, "1": 60}, "proj": {"0": "pa", "1": "pa"},
               "jobs": [[now, now + 600, "r10", [0], [10000.0], 2.0, 1.0, 1, None, None, 0, 0, []],
                        [now, now + 3600, "r60", [0], [10000.0], 2.0, 1.0, 1, None, None, 0, 0, []]]}
        q_in = [{"key": "q", "project": "pa", "par": 3, "since": now,
                 "run": [("pa", "r10", now + 600, 0.25), ("pa", "r60", now + 3600, 0.25)], "run_hosts": ["h0", "h0"],
                 "hosts": ["h0"], "jobs": [row("j3", 20, vram=10.0)]}]
        o_f, _ = self.m.backlog_sched(now, q_in, {"h0": v_f})
        o_nf, _ = self.m.backlog_sched(now, q_in, {"h0": dict(v_f, cards=[[0, 48000.0, 28000.0, ""]])})
        self.assertEqual((round((o_f[0]["t0"] - now) / 60, 1), round((o_nf[0]["t0"] - now) / 60, 1)), (10.0, 10.0))
        # 对照保护：单任务带 f 未退出前仍拦至 60.0m
        v_1 = dict(v_f, nrun=1, job_util={"0": 20}, proj={"0": "pa"}, jobs=[v_f["jobs"][1]])
        q_1 = [{"key": "q", "project": "pa", "par": 3, "since": now, "run": [("pa", "r60", now + 3600, 0.25)],
                "run_hosts": ["h0"], "hosts": ["h0"], "jobs": [row("j3", 20, vram=10.0)]}]
        o_1, _ = self.m.backlog_sched(now, q_1, {"h0": v_1})
        self.assertEqual(round((o_1[0]["t0"] - now) / 60, 1), 60.0)

    def test_p2a_shared_room_ext_reg_backlog_and_gw_recovery(self):
        # P2a：shared_room.ext_reg 透传、room_key 10 分防抖、旧 worker 兼容、_RoomHost 回归与 g_whole 恢复且真预约保守
        now = T
        snap = {
            "cards": [{"i": 0, "uuid": "G0", "total": 48000.0, "free": 10000.0, "keep": 0.0, "other": 38000.0, "ka": False, "unacct_busy": True, "unacct_mb": 38000.0}],
            "ngpus": 1, "os": "Linux", "room": 64.0, "margin": 8.0, "limit": 64.0, "cpu_cap": 16.0, "cpu_room": 16.0,
            "jobs": [], "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": {"G0"}, "unacct_info": {"G0": {"busy": True}},
        }
        er1 = self.m._build_ext_reg(snap, now, {"dwell": 1800, "v": {"0": 0}}, g_whole=True, cut=(now + 7200, False))
        er2 = [er1[0] + 60] + er1[1:]      # 同一 10 分钟分桶内微抖
        er3 = [er1[0] + 1200] + er1[1:]    # 跨 10 分钟分桶
        s_sim = self.m.sim_snapshot(snap, (now + 7200, False))
        v1 = self.m.shared_room(s_sim, [], now, cut=(now + 7200, False), nrun=0, ext_reg=er1)
        v2 = self.m.shared_room(s_sim, [], now, cut=(now + 7200, False), nrun=0, ext_reg=er2)
        v3 = self.m.shared_room(s_sim, [], now, cut=(now + 7200, False), nrun=0, ext_reg=er3)
        v_old = {k: v for k, v in v1.items() if k != "ext_reg"}
        self.assertEqual(self.m.room_key(v1), self.m.room_key(v2))
        self.assertNotEqual(self.m.room_key(v1), self.m.room_key(v3))
        self.assertNotEqual(self.m.room_key(v1), self.m.room_key(v_old))
        # 1) 旧 worker 缺 ext_reg 向后兼容：排不上
        q = [{"key": "qs", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [row("j1", 30, vram=30.0)]}]
        o_old, st_old = self.m.backlog_sched(now, q, {"h0": v_old})
        self.assertEqual((o_old, "qs" in st_old), ([], True))
        # 2) 新 worker 带 ext_reg(gw=1)：短期阻塞，到达 t_reg=now+1800s 一次性解冻并解封 G0 放行（30.0m 开跑）
        o_new, st_new = self.m.backlog_sched(now, q, {"h0": v1})
        self.assertEqual((st_new, round((o_new[0]["t0"] - now) / 60, 1)), ({}, 30.0))
        # 3) 真预约 room_run_snap / host_ready_wait 100% 保持保守，绝不受 ext_reg 影响
        s_run = self.m.room_run_snap({"shared_room": v1}, now)
        self.assertIsNone(self.m.host_ready_wait(s_run, dict(row("j1", 30, vram=30.0), key="q", project="pa", allowed=None), now))

    def test_p2a_1600_jobs_with_ext_reg_performance_budget(self):
        # P2a：4 机 1600 任务叠加外部回归 + 保守重推，验证不退化且远低于 FORECAST_BUDGET_S=30s
        now = T
        views = {}
        for i in range(4):
            v = view((0, 48), (1, 48))
            if i == 0:
                v["cards"][0] = [0, 48000.0, 10000.0, "u"]
                v["ext_reg"] = [int(now + 1800), [[0, 48000.0, 38000.0, 1]], 0.0, 0.0, 0]
            views[f"h{i}"] = v
        lists = [{"key": f"q{k}", "project": f"p{k % 2}", "par": 8, "since": now + k, "run": [],
                  "hosts": list(views), "jobs": [row(f"j{k}_{j}", 15, vram=20.0) for j in range(400)]} for k in range(4)]
        t0 = time.process_time()
        o_base, st_base = self.m.backlog_sched(now, lists, views)
        views_hi = {h: ({k: val for k, val in v.items() if k != "ext_reg"} if h == "h0" else v) for h, v in views.items()}
        o_hi, st_hi = self.m.backlog_sched(now, lists, views_hi)
        dt = time.process_time() - t0
        self.assertEqual((len(o_base), len(o_hi), st_base, st_hi), (1600, 1600, {}, {}))
        self.assertGreater(max(e["t1"] for e in o_hi), max(e["t1"] for e in o_base))
        self.assertLess(dt, 10.0, f"1600 任务双遍基准+保守推演耗时过慢：{dt:.2f}s")


class EtaP2bUnifiedHeapAndComponentsTest(UnitBase, MediumTest):
    """Issue #920 P2b：私有队列统一事件堆竞争 + 跨池/同盘域物理机连通分量联合推演测试。"""

    def _snap_1g(self, free=48000.0, unacct=False):
        c = {"i": 0, "uuid": "G0", "total": 48000.0, "free": free, "keep": 0.0, "other": 48000.0 - free, "ka": False}
        if unacct:
            c.update(unacct_busy=True, unacct_mb=48000.0 - free)
        return {"cards": [c], "ngpus": 1, "os": "Linux", "room": 64.0, "margin": 8.0, "limit": 64.0, "cpu_cap": 16.0, "cpu_room": 16.0,
                "jobs": [], "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(),
                "unacct": {"G0"} if unacct else set(), "unacct_info": {"G0": {"busy": True}} if unacct else {}}

    def test_p2b_priv_unified_heap_fair_share_both_directions(self):
        # 机制一：高 cuse 私有队列不再 7 天锁死低 cuse 共享队列；反之低 cuse 私有队列先于高 cuse 共享队列
        now = T
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pa": "ua", "pb": "ub"}, "pw": {}}
        p_jobs = [row(f"pa_{i}", 60, vram=30.0) for i in range(5)]
        p_book = [{"name": f"pa_{i}", "project": "pa", "t0": now + i * 3600, "t1": now + (i + 1) * 3600, "gpus": ["G0"],
                   "vram": {"G0": 30720.0}, "ram": 2.0, "cpu": 1.0, "ngpu": 1, "excl": None, "tag": None, "hold": False, "cards": 0.64} for i in range(5)]
        priv = self.m.forecast._pack_priv([{"key": "qp", "project": "pa", "par": 1, "since": now, "jobs": p_jobs}])
        v_new = self.m.shared_room(self.m.sim_snapshot(self._snap_1g(), None), p_book, now, nrun=0, priv=priv)
        v_old = {k: v for k, v in v_new.items() if k != "priv"}
        sh_q = [{"key": "qs", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [row("pb_0", 30, vram=30.0)]}]
        # 1) 旧同伴无 priv：沿用 book 不可抢占屏障 -> pb_0 被挡到 300m 后
        o_old, _ = self.m.backlog_sched(now, sh_q, {"h0": v_old}, pol=pol, use={"pa": 50.0, "pb": 0.0}, cuse={"pa": 50.0, "pb": 0.0})
        self.assertEqual(round((o_old[0]["t0"] - now) / 60, 1), 300.0)
        # 2) 新同伴有 priv 且 pa 高 cuse：pb_0 在统一堆中立即抢先在 0m 开跑，且不输出 _priv 车道
        o_hi, _ = self.m.backlog_sched(now, sh_q, {"h0": v_new}, pol=pol, use={"pa": 50.0, "pb": 0.0}, cuse={"pa": 50.0, "pb": 0.0})
        self.assertEqual((len(o_hi), round((o_hi[0]["t0"] - now) / 60, 1)), (1, 0.0))
        # 3) 反向：pa 低 cuse、pb 略高 cuse -> pa 私有队列先排 1 格（60m），pa 充电超 pb 后 pb_0 在 60m 开跑；
        #    pb 极高 cuse 时 pa 连续排完 5 格，pb_0 在 300m 开跑（不触发 4 小时硬反超）
        o_lo, _ = self.m.backlog_sched(now, sh_q, {"h0": v_new}, pol=pol, use={"pa": 0.0, "pb": 0.5}, cuse={"pa": 0.0, "pb": 0.5})
        self.assertEqual(round((o_lo[0]["t0"] - now) / 60, 1), 60.0)
        o_hi_debt, _ = self.m.backlog_sched(now, sh_q, {"h0": v_new}, pol=pol, use={"pa": 0.0, "pb": 50.0}, cuse={"pa": 0.0, "pb": 50.0})
        self.assertEqual(round((o_hi_debt[0]["t0"] - now) / 60, 1), 300.0)

    def test_p2b_priv_folding_deps_allowed_room_key_and_798_compat(self):
        # 同质行 count 折叠 + after= / ref_names 不误折叠 + 过期 ends 剥离 + allowed 保留 + room_key 粗化 + #798 零回归
        now = T
        q_priv = {"key": "qp", "project": "pa", "par": 1, "since": now, "allowed": [1], "jobs": (
            [row(f"h_{i}", 20, vram=10.0) for i in range(120)]
            + [row("dep_target", 30, vram=10.0)]
            + [row("with_dep", 20, vram=10.0, deps=["pa/dep_target"])]
            + [row("diff_dur", 45, vram=10.0)]
        )}
        pv = self.m.forecast._pack_priv([q_priv], ref_names={("pa", "dep_target")})
        self.assertEqual([r[0] for r in pv[0]["j"]], [120, 1, 1, 1])
        self.assertEqual(pv[0]["al"], [1])
        self.assertEqual(pv[0]["j"][1][-1].get("nm"), "dep_target")
        self.assertEqual(pv[0]["j"][2][-1].get("d"), [["pa", "dep_target"]])
        # 2 卡快照（卡 0 被占 60m，卡 1 空闲）+ allowed=[0] 强制 p_up 等卡 0 到 60m（90m 完工），同时剥离过期 ends(+10m)
        v2 = dict(view((60, 48), (0, 48)), nrun=1, priv=self.m.forecast._pack_priv(
            [{"key": "qp", "project": "pa", "par": 1, "since": now, "allowed": [0], "jobs": [row("p_up", 30, vram=30.0)]}],
            ref_names={("pa", "p_up")}))
        sh_dep = [{"key": "qs", "project": "pb", "par": 2, "since": now, "run": [], "hosts": ["h0"],
                   "jobs": [row("sh_down", 15, vram=30.0, deps=["pa/p_up"]), row("sh_c1", 15, vram=30.0)]}]
        out, st = self.m.backlog_sched(now, sh_dep, {"h0": v2}, ends={("pa", "p_up"): now + 600})
        by_n = {e["name"]: round((e["t0"] - now) / 60, 1) for e in out}
        self.assertEqual((st, by_n["sh_c1"], by_n["sh_down"]), ({}, 0.0, 90.0))
        # room_key 纳入粗粒度 priv：同 1 分钟分桶稳定，跨桶/改行数必失效
        v_a = dict(v2, priv=[{"p": "pa", "s": int(now + 5), "j": [[5, 1, 10.0, 2.0, 1.0, None, None, 20.0, 24.0, ""]]}])
        v_b = dict(v2, priv=[{"p": "pa", "s": int(now + 10), "j": [[5, 1, 10.0, 2.0, 1.0, None, None, 20.0, 24.0, ""]]}])
        v_c = dict(v2, priv=[{"p": "pa", "s": int(now + 5), "j": [[6, 1, 10.0, 2.0, 1.0, None, None, 20.0, 24.0, ""]]}])
        self.assertEqual(self.m.room_key(v_a), self.m.room_key(v_b))
        self.assertNotEqual(self.m.room_key(v_a), self.m.room_key(v_c))
        # #798 契约：room_run_snap 仅认 jobs[:nrun]，不受 priv 影响
        s_run = self.m.room_run_snap({"shared_room": v_a}, now)
        self.assertEqual(self.m.host_ready_wait(s_run, dict(row("ex", 20, vram=30.0, excl="gpu"), key="q", project="pb", allowed=None), now), (0, 0))

    def test_p2b_priv_with_eta_hi_linkage(self):
        # 含外部占卡回归 ext_reg + 私有队列 priv 的 Worker.forecast 端到端联动（含 _calc_eta_hi）
        now = T
        hs = Hosts(self.d)
        self.addCleanup(hs.close)
        w1 = hs.worker("h1")
        Path(w1.p.sched).parent.mkdir(parents=True, exist_ok=True)
        Path(w1.p.sched).write_text(json.dumps({"pool": "pool", "pool_hosts": ["h1"], "claim": [{"pool": "pool", "projects": None}]}), encoding="utf-8")
        w1.info = {"gpus": [{"i": 0, "uuid": "G0", "name": "A100", "total": 48000.0, "used": 38000.0, "free": 10000.0, "util": 0}],
                   "mem": {"limit": 64.0, "anon": 4.0, "used": 4.0}, "cpu_quota": 16.0, "os": "Linux"}
        w1.other["vram"] = {"G0": 38000.0}
        w1.other["unacct"] = {"G0": {"mb": 38000.0, "deduct": 38000.0, "busy": True}}
        q_priv = hs.queues({"qp": ["p1|true # vram=30 est_min=30"]}, project="pa")[0]
        q_sh = dict(hs.queues({"qs": ["s1|true # vram=30 est_min=30"]}, project="pb")[0], shared="pool")
        for q, nm in ((q_priv, "p1"), (q_sh, "s1")):
            Path(q["state"]).mkdir(parents=True, exist_ok=True)
            w1.qlists[q["key"]] = ((1, 1, 1), [(nm, hs.m.hints("true # vram=30 est_min=30"))])
            w1.durs[q["key"]] = {nm: {"min": 30.0, "cut": 36.0, "src": "清单估时", "cut_src": "30 × 1.2"}}
            w1.qest[q["key"]] = {nm: {"vram": 30.0, "src": "提示值", "ram": 4.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}}
        pol = dict(w1.policy(), own={"pa": "ua", "pb": "ub"})
        with mock.patch.object(w1, "ext_reg_profile", return_value={"dwell": 1800, "v": {"0": 0}}):
            w1.forecast([q_priv, q_sh], [self.req(key=q_priv["key"], project="pa", name="p1", vram=30.0, est_min=30, q=q_priv),
                                         self.req(key=q_sh["key"], project="pb", name="s1", vram=30.0, est_min=30, q=q_sh)], {}, now, pol)
        self.assertTrue(w1.shv.get("priv"))
        ln_sh = next(ln for ln in w1.plan["lanes"] if ln.get("shared") == "pool")
        self.assertFalse(any(ln.get("project") == "_priv" for ln in w1.plan["lanes"]))
        self.assertIsNone(ln_sh["stuck"])
        self.assertGreater(ln_sh.get("eta_hi", 0), ln_sh["jobs"][-1]["t1"])

    def test_p2b_comp_fc_overlap_disjoint_and_hysteresis(self):
        # 机制二选主 comp_fc：不重叠退化原行为；有重叠 Tier 1 交集合选 1 台；交集为空 Tier 2 合选 1 台 + 滞回
        caps = list(self.m.CAPS)
        mk = lambda sp, sc, sl=(): {"caps": caps, "shared_pools": list(sp), "shared_scope": sc, "shared_lists": list(sl)}
        # 1) 不重叠两池：各独立选主
        sts_d = {
            "h1": mk(["a"], {"a": None}, [{"pool": "a", "project": "p1", "next": 200, "fc": False}]),
            "h2": mk(["a"], {"a": None}, [{"pool": "a", "project": "p1", "next": 100, "fc": False}]),
            "h3": mk(["b"], {"b": None}, [{"pool": "b", "project": "p2", "next": 50, "fc": False}]),
            "h4": mk(["b"], {"b": None}, [{"pool": "b", "project": "p2", "next": 90, "fc": False}]),
        }
        fc_d, _, comps_d = self.m.comp_fc(sts_d)
        self.assertEqual((fc_d["a"], fc_d["b"], len(comps_d)), ("h2", "h3", 2))
        # 2) 链式重叠（h2 同属 a 与 b）：合为单分量，Tier 1 选交集唯一主机 h2
        sts_o = {
            "h1": mk(["a"], {"a": None}, [{"pool": "a", "project": "p1", "next": 10, "fc": False}]),
            "h2": mk(["a", "b"], {"a": None, "b": None}, [{"pool": "a", "project": "p1", "next": 80, "fc": False}, {"pool": "b", "project": "p2", "next": 80, "fc": False}]),
            "h3": mk(["b"], {"b": None}, [{"pool": "b", "project": "p2", "next": 20, "fc": False}]),
        }
        fc_o, _, comps_o = self.m.comp_fc(sts_o)
        self.assertEqual((fc_o["a"], fc_o["b"], len(comps_o)), ("h2", "h2", 1))
        # 3) 交集为空（h2 只是借用机，pool_cands 各自仅选 whole 成员 h1/h3）：Tier 2 选并集最快者，且守滞回
        sts_t2 = {
            "h1": mk(["a"], {"a": None}, [{"pool": "a", "project": "p1", "next": 100, "fc": False}]),
            "h2": mk(["a", "b"], {"a": ["p1"], "b": ["p2"]}, [{"pool": "a", "project": "p1", "next": 50, "fc": False}, {"pool": "b", "project": "p2", "next": 50, "fc": False}]),
            "h3": mk(["b"], {"b": None}, [{"pool": "b", "project": "p2", "next": 120, "fc": True}]),
        }
        fc_t2, _, _ = self.m.comp_fc(sts_t2, hyst=60)
        self.assertEqual((fc_t2["a"], fc_t2["b"]), ("h3", "h3"))  # 120 - 100 < 60 -> 滞回稳住 h3
        fc_t2_sw, _, _ = self.m.comp_fc(sts_t2, hyst=10)
        self.assertEqual((fc_t2_sw["a"], fc_t2_sw["b"]), ("h1", "h1"))  # 120 - 100 >= 10 -> 切到更快 h1

    def test_p2b_multihost_domain_pool_component_joint_forecast_and_collect(self):
        # 多主机集成（无冒号路径 pool + domain，原生 Windows/Linux 全跑）：重叠分量零重复预约 + 跨池 proxy collect 消费 + 零误归属
        from labmon import collect as CL, overview as O
        now = T
        hs = Hosts(self.d)
        self.addCleanup(hs.close)
        ws = {h: hs.worker(h) for h in ("h1", "h2", "h3")}
        claims = {"h1": [{"pool": "pool", "projects": None}], "h2": [{"pool": "pool", "projects": None}, {"pool": "domain", "projects": ["pb"]}],
                  "h3": [{"pool": "domain", "projects": ["pb"]}]}
        for h, w in ws.items():
            Path(w.p.sched).parent.mkdir(parents=True, exist_ok=True)
            Path(w.p.sched).write_text(json.dumps({"pool": "pool" if h != "h3" else None, "pool_hosts": ["h1", "h2"] if h != "h3" else None, "claim": claims[h]}), encoding="utf-8")
            w.info = {"gpus": [{"i": 0, "uuid": f"G-{h}", "name": "A100", "total": 48000.0, "free": 48000.0, "util": 0}],
                      "mem": {"limit": 64.0, "anon": 4.0, "used": 4.0}, "cpu_quota": 16.0, "os": "Linux"}
        # 共享清单写到共享盘注册目录，确保跨池代理推演机 h1 经 shared_dir 可读
        qa = dict(hs.queues({"qa": ["a1|true # vram=30 est_min=30", "a2|true # vram=30 est_min=30"]}, project="pa")[0], shared="pool")
        qb = dict(hs.queues({"qb": ["b1|true # vram=30 est_min=30", "b2|true # vram=30 est_min=30"]}, project="pb")[0], shared="domain")
        for q, sid in ((qa, "pool"), (qb, "domain")):
            Path(q["state"]).mkdir(parents=True, exist_ok=True)
            rf = Path(hs.m.HOME) / "hosts" / sid / "shared" / (q["key"] + ".json")
            rf.parent.mkdir(parents=True, exist_ok=True)
            rf.write_text(json.dumps({"root": q["root"], "jobs": q["jobs"], "project": q["project"], "stop": "boundary"}), encoding="utf-8")
        # 1) 正常分量选主：h2 同时属 pool 与 domain/pb -> h2 独任两源主推演机，联合推演 h2 零重复预约
        for h, qlist in (("h1", [qa]), ("h2", [qa, qb]), ("h3", [qb])):
            ws[h].shq = {q["key"]: {"next": int(now), "take": True, "fc": h == "h2", "pool": q["shared"], "project": q["project"]} for q in qlist}
            ws[h].shv = self.m.shared_room(self.m.sim_snapshot(ws[h].snapshot({}, now=now), None), [], now, nrun=0)
        st_snap = {h: {"t": now, "caps": list(self.m.CAPS), "shared_pools": ws[h].shared_pools(ws[h].policy()),
                       "shared_scope": ws[h].shared_scope(ws[h].policy()), "shared_lists": [dict(v, root=(qa if k == qa["key"] else qb)["root"], jobs=(qa if k == qa["key"] else qb)["jobs"]) for k, v in ws[h].shq.items()],
                       "shared_room": ws[h].shv} for h in ws}
        ws["h2"].peer_st = {h: st_snap[h] for h in ("h1", "h3")}
        self.assertEqual(ws["h2"].pool_fc([qa, qb], ws["h2"].policy()), {"pool": "h2", "domain/pb": "h2"})
        # 2) 代理场景：令 h1 任分量主推演机（h2 仅作 pool 借用方不入 whole 且 h2/h3 较慢），h1 代理推演 domain/pb，collect._shared_view 正确消费且零误归属
        st_snap["h2"]["shared_scope"] = {"pool": ["pa"], "domain": ["pb"]}
        for x in st_snap["h2"]["shared_lists"]:
            x.update(next=int(now + 600), fc=False)
        ws["h1"].shq[qa["key"]].update(next=int(now), fc=True)
        st_snap["h3"]["shared_lists"][0].update(next=int(now + 600), fc=False)
        ws["h1"].peer_st = {"h2": st_snap["h2"], "h3": st_snap["h3"]}
        ws["h1"].qlists[qa["key"]] = ((1, 1, 1), [(n, hs.m.hints(c)) for n, c in self.m.queue.list_jobs(qa)])
        ws["h1"].durs[qa["key"]] = {n: {"min": 30.0, "cut": 36.0, "src": "清单估时", "cut_src": "30 × 1.2"} for n in ("a1", "a2")}
        ws["h1"].qest[qa["key"]] = {n: {"vram": 30.0, "src": "提示值", "ram": 4.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"} for n in ("a1", "a2")}
        ws["h1"].forecast([qa], [], {}, now, ws["h1"].policy())
        self.assertNotIn(qb["key"], ws["h1"].shq)
        prx = next(ln for ln in ws["h1"].plan["lanes"] if ln.get("proxy"))
        self.assertEqual((prx["shared"], prx["fc"], len(prx["jobs"])), ("domain", True, 2))
        st_h1 = dict(st_snap["h1"], plan=ws["h1"].plan, shared_lists=[dict(st_snap["h1"]["shared_lists"][0], fc=True)])
        self.assertNotIn("pb", O.status_active_projects(st_h1))
        wst = {"h1": {"worker_up": True, "worker_home": str(hs.m.HOME), "status": st_h1},
               "h2": {"worker_up": True, "worker_home": str(hs.m.HOME), "status": dict(st_snap["h2"], plan={"lanes": []})},
               "h3": {"worker_up": True, "worker_home": str(hs.m.HOME), "status": dict(st_snap["h3"], plan={"lanes": []})}}
        sv = CL._shared_view({"reg_shared": "domain", "project": "pb", "root": qb["root"], "jobs": qb["jobs"], "reg_home": str(hs.m.HOME)}, wst, now)
        self.assertEqual((sv["up"], set(sv["plans"]), sv["consumers"]), (True, {"b1", "b2"}, ["h2", "h3"]))

    def test_p2b_same_domain_proxy_collect_pool_and_deps_backlog_hosts(self):
        # 预审 P1 #1/#2 + 4871261957：统一 caps.shared_home_of_entry 提取共享盘身份，collect/pool/deps 消费代理 fc
        from labmon import caps as CP, collect as CL, pool as PL
        now = T
        home = "/shared/labmon"
        prx_ln = {"project": "pb", "root": "/d/pb", "queue": "qb.txt", "shared": "domain", "fc": True, "proxy": True,
                  "eta_reasons": [{"k": "static_cap", "sub": "vram", "n": 1}], "eta_hi": int(now + 7200),
                  "jobs": [{"name": "b1", "t0": int(now + 600), "t1": int(now + 2400), "host": "h3"}]}
        st_h1 = {"t": now, "caps": list(self.m.CAPS), "shared_pools": ["domain"], "shared_scope": {"domain": ["pa"]},
                 "shared_lists": [{"root": "/d/pa", "jobs": "qa.txt", "project": "pa", "pool": "domain", "fc": True, "par": 1}],
                 "plan": {"t": now, "lanes": [prx_ln]}}
        st_h2 = {"t": now, "caps": list(self.m.CAPS), "shared_pools": ["domain"], "shared_scope": {"domain": ["pa", "pb"]},
                 "shared_lists": [{"root": "/d/pb", "jobs": "qb.txt", "project": "pb", "pool": "domain", "fc": False, "par": 2}],
                 "plan": {"t": now, "lanes": []}}
        st_h3 = {"t": now, "caps": list(self.m.CAPS), "shared_pools": ["domain"], "shared_scope": {"domain": ["pb"]},
                 "shared_lists": [{"root": "/d/pb", "jobs": "qb.txt", "project": "pb", "pool": "domain", "fc": False, "par": 2}],
                 "plan": {"t": now, "lanes": []}, "todo": [{"project": "pb", "root": "/d/pb", "queue": "qb.txt", "shared": "domain", "jobs": ["b1"]}]}
        mk_ent = lambda h, st: {"id": h, "worker_up": True, "worker_home": home + "/", "caps": CP.caps_to_dict(CP.host_caps({"id": h, "worker_home": home + "/"})), "status": st}
        self.assertEqual(CP.shared_home_of_entry(mk_ent("h1", st_h1)), home)
        self.assertIsNone(CP.shared_home_of_entry({"id": "sa", "standalone": True, "worker_home": home}))
        self.assertIsNone(CP.shared_home_of_entry({"id": "ep", "ephemeral": True, "worker_home": home}))
        wst = {h: mk_ent(h, st) for h, st in (("h1", st_h1), ("h2", st_h2), ("h3", st_h3))}
        # 1) collect._shared_view：h1 虽 consumes(st_h1, "domain") 为真，但仍能在代理回退中命中 domain/pb 计划
        sv = CL._shared_view({"reg_shared": "domain", "project": "pb", "root": "/d/pb", "jobs": "qb.txt", "reg_home": home + "/"}, wst, now)
        self.assertEqual((sv["up"], set(sv["plans"]), sv["eta_hi"], sv["consumers"]), (True, {"b1"}, int(now + 7200), ["h2", "h3"]))
        self.assertEqual(sv["eta_reasons"], [{"k": "static_cap", "sub": "vram", "n": 1}])
        # 2) pool._pool_queue_items：池 b 无直接 fc 时消费同盘代理主机 h1 的 proxy 计划
        st_p1 = dict(st_h1, shared_pools=["pa_pool"], shared_scope={"pa_pool": None},
                     plan={"t": now, "lanes": [dict(prx_ln, shared="pb_pool")]})
        st_p3 = {"t": now, "caps": list(self.m.CAPS), "shared_pools": ["pb_pool"], "shared_scope": {"pb_pool": None},
                 "shared_lists": [{"root": "/d/pb", "jobs": "qb.txt", "project": "pb", "pool": "pb_pool", "fc": False, "par": 1}],
                 "todo": [{"project": "pb", "root": "/d/pb", "queue": "qb.txt", "shared": "pb_pool", "jobs": ["b1"]}],
                 "waiting": [], "running": [], "plan": {"t": now, "lanes": []}}
        by_h = {"h1": mk_ent("h1", st_p1), "h3": mk_ent("h3", st_p3)}
        items, total = PL._pool_queue_items("pb_pool", {"hosts": ["h3"]}, by_h, [], now=now)
        self.assertEqual((total, items[0]["name"], items[0]["est_host"], items[0]["start"]), (1, "b1", "h3", int(now + 600)))
        # 3) deps.backlog_hosts + dep_base_ends：池外主机 h4 识别代理 fc h1 并取到 b1 预计结束
        w4 = self.w
        w4.shq = {}
        w4.peer_st = {"h1": st_h1, "h2": st_h2, "h3": st_h3}
        w4.peer_todo = [("h3", 1.0, now, st_h3["todo"][0])]
        w4.peer_ends = {"h1": {("pb", "b1"): now + 2400}}
        pk = self.m.pure.path_key(self.m.pure.list_path("/d/pb", "qb.txt"))
        self.assertEqual(w4.backlog_hosts().get(pk), ["h1"])
        self.assertEqual(w4.dep_base_ends().get(("pb", "b1")), now + 2400)

    def test_p2b_cross_host_priv_refs_and_single_group_cross_pool_share(self):
        # 预审 P1 #3 + P2 #4：dep_lanes 跨机依赖进入 priv_refs 保留私有任务名；单代理组仍扩展 bl_pol['pool_hosts'] 与 bl_pr
        now = T
        hs = Hosts(self.d)
        self.addCleanup(hs.close)
        w1 = hs.worker("h1")
        w1.info = {"gpus": [{"i": 0, "uuid": "G1", "name": "A100", "total": 48000.0, "free": 48000.0, "util": 0}],
                   "mem": {"limit": 64.0, "anon": 4.0, "used": 4.0}, "cpu_quota": 16.0, "os": "Linux"}
        # 1) dep_lanes 中跨机任务依赖本机私有队列第 2 行 p_1 -> shared_backlog 将其加入 priv_refs，不误折叠且保留 nm
        w1.dep_lanes = [("h3", 1.0, now, {"project": "pb", "jobs": ["down"], "deps": {"down": [["pa", "p_1"]]}})]
        p_qs = [{"key": "qp", "project": "pa", "par": 1, "since": now, "jobs": [row(f"p_{i}", 30, vram=20.0) for i in range(3)]}]
        shl = {"q_prx": {"key": "q_prx", "project": "pb", "par": 1, "since": now, "jobs": [row("b1", 30, vram=20.0)], "ext": [], "ext_hosts": []}}
        shq = {"q_prx": {"next": None, "take": False, "fc": True, "fch": "h1", "pool": "domain", "project": "pb", "pk": "pk_prx", "_proxy": True}}
        # 2) h1 原 pool_hosts 仅含 h1/h2，此刻仅代理的 domain/pb 有积压（len(fc_grps)==1），h3 属跨池消费机且正在跑 pb 任务
        h3_run = [["pb", 1.0, now - 600, now + 3600, []]]
        w1.peer_st = {"h3": {"t": now, "caps": list(self.m.CAPS), "shared_room": view((0, 48)), "share": {"run": h3_run}}}
        speers = {"q_prx": {"h1": shq["q_prx"], "h3": {"take": True, "fc": False}}}
        pol = dict(hs.m.POLICY, pool="pool", pool_hosts=["h1", "h2"], own={"pa": "ua", "pb": "ub"})
        w1.shared_backlog(now, shl, shq, speers, w1.snapshot({}, now=now), [], set(), {}, {}, {}, pol=pol, focus=set(), use={}, cuse={}, peer_runs=[], priv_qs=p_qs)
        priv_rows = w1.shv["priv"][0]["j"]
        self.assertEqual([r[0] for r in priv_rows], [1, 1, 1])
        self.assertEqual(priv_rows[1][-1].get("nm"), "p_1")
        bl_kw = w1.blin[3]
        self.assertIn("h3", bl_kw["pol"]["pool_hosts"])
        self.assertEqual(bl_kw["peer_runs"], h3_run)

    def test_p2b_priv_since_precision_and_same_project_tie_break(self):
        # CI 回归（#920 P2b）：_pack_priv 保留精确浮点 since/rs（防小数>=0.5 进位翻转）；
        # 同项目同负载同 since 平局时，单机限定私有车道优先落宿主机、可流动共享清单落他机，且绝不跨项目翻转公平份额
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pa1": "alice", "pb": "bob"}, "pw": {"alice": 1.0, "bob": 1.0}}
        for frac in (0.0, 0.25, 0.49, 0.50, 0.75, 0.99):
            now = T + frac
            priv = self.m.forecast._pack_priv([{"key": "ar2", "project": "pa1", "par": 1, "since": now,
                                                "row_since": {"a_run2": now + 1.6}, "jobs": [row("a_run2", 60, vram=30.0)]}])
            self.assertEqual(priv[0]["s"], now)
            self.assertEqual(priv[0]["j"][0][-1]["rs"], now + 1.6)
            priv_eq = self.m.forecast._pack_priv([{"key": "ar2", "project": "pa1", "par": 1, "since": now, "jobs": [row("a_run2", 60, vram=30.0)]}])
            va, vb = dict(view((60, 40), (60, 40)), nrun=2, priv=priv_eq), dict(view((70, 40)), nrun=1)
            pr = [("pa1", 0.75, now, T + 3600, [[now, now]]), ("pb", 0.75, now, T + 3600, [[now, now]]),
                  ("pa1", 0.75, now, T + 4200, [[now, now]])]
            for sa_k in ("000_sa_bl", "zzz_sa_bl"):
                lists = [
                    {"key": sa_k, "project": "pa1", "par": 1, "since": now, "run": [], "hosts": ["a", "b"], "jobs": [row("a_bl", 60, vram=30.0)]},
                    {"key": "sb_bl", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["a", "b"],
                     "jobs": [row("b_bl", 60, vram=30.0, deps=["pa1/a_run1"])]},
                ]
                out, st = self.m.backlog_sched(now, lists, {"a": va, "b": vb}, ends={("pa1", "a_run1"): T + 3600},
                                               pol=pol, use={}, cuse={}, peer_runs=pr, peer_wait={"pa1"})
                m = {e["name"]: (e["host"], round((e["t0"] - now) / 60)) for e in out}
                self.assertEqual((st, m), ({}, {"b_bl": ("a", 60), "a_bl": ("b", 70)}), (frac, sa_k, m))

    def test_p2b_review_4869270140_priv_plan_writeback_no_overlap_and_eta_hi(self):
        # 首轮审查 4869270140（P1）：共享高优任务（focus=pb）抢先占单卡时，本机私有任务新 (t0, t1, gpus) 完整回写 plan.lanes / ends / eta_hi，零资源重叠
        now = T
        hs = Hosts(self.d)
        self.addCleanup(hs.close)
        w = hs.worker("h1")
        Path(w.p.sched).parent.mkdir(parents=True, exist_ok=True)
        Path(w.p.sched).write_text(json.dumps({"pool": "pool", "pool_hosts": ["h1"], "claim": [{"pool": "pool", "projects": None}]}), encoding="utf-8")
        w.info = {"gpus": [{"i": 0, "uuid": "G0", "name": "A100", "total": 48000.0, "free": 48000.0, "util": 0}],
                  "mem": {"limit": 64.0, "anon": 4.0, "used": 4.0}, "cpu_quota": 16.0, "os": "Linux"}
        w.ovr = [{"kind": "focus", "target": "pb"}]
        qp = hs.queues({"qp": ["p1|true # vram=30 est_min=30"]}, project="pa")[0]
        qd = hs.queues({"qd": ["d1|true # vram=30 est_min=15 after=pa/p1"]}, project="pc")[0]
        qs = dict(hs.queues({"qs": ["s1|true # vram=30 est_min=30"]}, project="pb")[0], shared="pool")
        for q, nm, dm, c in ((qp, "p1", 30.0, "true # vram=30 est_min=30"),
                             (qd, "d1", 15.0, "true # vram=30 est_min=15 after=pa/p1"),
                             (qs, "s1", 30.0, "true # vram=30 est_min=30")):
            Path(q["state"]).mkdir(parents=True, exist_ok=True)
            w.qlists[q["key"]] = ((1, 1, 1), [(nm, hs.m.hints(c))])
            w.durs[q["key"]] = {nm: {"min": dm, "cut": dm * 1.2, "src": "清单估时", "cut_src": "估时"}}
            w.qest[q["key"]] = {nm: {"vram": 30.0, "src": "提示值", "ram": 4.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}}
        w.dep_idx = {("pa", "p1"): "pending"}
        mk_r = lambda q, nm, dm, ds=(): {"key": q["key"], "kind": "queue", "name": nm, "project": q["project"], "q": q, "since": now, "held": False,
                                         "dep": None, "ngpu": 1, "vram": 30.0, "ram": 4.0, "cpus": 2, "excl": None, "tag": None, "deps": list(ds),
                                         "deps_any": [], "est": w.qest[q["key"]][nm], "dur": dm, "cut": dm * 1.2}
        reqs = [mk_r(qp, "p1", 30.0), mk_r(qd, "d1", 15.0, ["pa/p1"]), mk_r(qs, "s1", 30.0)]
        w.forecast([qp, qd, qs], reqs, {}, now, w.policy())
        jobs = {j["name"]: (round((j["t0"] - now) / 60), round((j["t1"] - now) / 60), j["gpus"]) for ln in w.plan["lanes"] for j in ln["jobs"]}
        self.assertEqual((jobs["s1"], jobs["p1"], jobs["d1"]), ((0, 30, [0]), (30, 60, [0]), (60, 75, [0])))
        self.assertEqual(round((w.ends[("pa", "p1")] - now) / 60), 60)
        # 叠加外部占卡回归：保守重推 _calc_eta_hi 同步回写私有车道 eta_hi（严格晚于基准）
        w.info["gpus"][0].update(used=38000.0, free=10000.0)
        w.other["vram"] = {"G0": 38000.0}
        w.other["unacct"] = {"G0": {"mb": 38000.0, "deduct": 38000.0, "busy": True}}
        w.plan_key = None
        with mock.patch.object(w, "ext_reg_profile", return_value={"dwell": 1800, "v": {"0": 0}}):
            w.forecast([qp, qd, qs], reqs, {}, now, w.policy())
        ln_p = next(ln for ln in w.plan["lanes"] if ln["project"] == "pa")
        self.assertEqual(round((ln_p["jobs"][0]["t0"] - now) / 60), 60)
        self.assertGreater(ln_p.get("eta_hi", 0), ln_p["jobs"][-1]["t1"])

    def test_p2b_review_4869270149_late_priv_arrival_ps_slowdown_on_shared(self):
        # 首轮审查 4869270149（P2）：共享行全排完后仍有未来入卡的私有行，事件堆须继续推进至共享完工，精确结算 PS 降速（60m -> 66.0m）
        now = T
        p_row = dict(row("p60", 60, vram=10.0, deps=["px/gate30"]), util=60.0)
        pv = self.m.forecast._pack_priv([{"key": "qp", "project": "pa", "par": 1, "since": now, "jobs": [p_row]}])
        v0 = dict(view((0, 48)), nrun=0, priv=pv)
        sh = [{"key": "qs", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"],
               "jobs": [dict(row("s60", 60, vram=10.0), util=60.0)]}]
        out, st = self.m.backlog_sched(now, sh, {"h0": v0}, ends={("px", "gate30"): now + 1800})
        self.assertEqual((st, round((out[0]["t0"] - now) / 60, 1), round((out[0]["t1"] - now) / 60, 1)), ({}, 0.0, 66.0))

    def test_p2b_pre6_dead_dep_stuck_syn_name_restore_and_zero_dur_fold_guard(self):
        # 回归：1) par>1 死依赖本机私有车道不丢 stuck 且还原真实任务名（零 _p0_1 泄露、含 after 还原）；2) 零时长 10^8 折叠块 O(1) 不卡死且不偏移下游
        now = T
        pne = [{"key": "qd", "project": "pa", "par": 2, "since": now,
                "jobs": [row("d_dead", 20.0, vram=10.0, deps=["pa/failed_up"]), row("p_good", 20.0, vram=10.0)]},
               {"key": "q2", "project": "pa", "par": 1, "since": now, "jobs": [row("p_follow", 10.0, vram=40.0)]}]
        pv = self.m.forecast._pack_priv(pne)
        po = {}
        on_dep = {}
        self.m.backlog_sched(now, [{"key": "qs", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"],
                                    "jobs": [row("s1", 10.0, vram=10.0)]}],
                             {"h0": dict(view((0, 48)), nrun=0, priv=pv)}, dead={("pa", "failed_up")}, on_dep=on_dep, priv_out=po, priv_host="h0")
        self.assertIn(("stuck", 0), po)
        self.assertFalse(any(k.startswith("_priv:") for k in on_dep))
        stuck = {"qd": "old"}
        out_in = [{"key": "qd|p_good", "lane": "qd", "name": "p_good", "project": "pa", "t0": now, "t1": now + 1200, "gpus": ["G0"]},
                  {"key": "q2", "lane": "q2", "name": "p_follow", "project": "pa", "t0": now, "t1": now + 600, "gpus": ["G0"]}]
        out_new = self.m.forecast._apply_priv_out(out_in, stuck, pne, po, {0: "G0"})
        self.assertIn("d_dead", stuck["qd"])
        self.assertNotIn("_p0_", stuck["qd"])
        pf = next(e for e in out_new if e["name"] == "p_follow")
        self.assertFalse(any("_p" in str(a[1]) for a in pf.get("after") or ()))
        # 2) 零时长 10^8 折叠块后接真任务：毫秒级完成、零卡死且后续行 orig_i 精准对齐
        t0 = time.process_time()
        pv_z = [{"p": "pa", "s": now, "j": [[10**8, 1, 10.0, 1.0, 1.0, None, None, 0.0, 0.0, ""],
                                            [1, 1, 10.0, 1.0, 1.0, None, None, 30.0, 36.0, "", {"nm": "after_z"}]]}]
        oz, stz = self.m.backlog_sched(now, [{"key": "q", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"],
                                              "jobs": [row("down", 10.0, vram=10.0, deps=["pa/after_z"])]}],
                                       {"h0": dict(view((0, 48)), nrun=0, priv=pv_z)})
        self.assertEqual((stz, round((oz[0]["t0"] - now) / 60, 1)), ({}, 30.0))
        self.assertLess(time.process_time() - t0, 3.0)

    def test_p2b_review_4869640865_priv_wpar_gpar_until_and_row_since_parity(self):
        # 私有并行清单 CFS 限流 wpar=1 / gpar_until=now+60 精准延至 +1m，
        # 下游共享依赖延至 +31m；wpar 放行后严格按公平份额竞争（低用量高权重共享行先跑），同等份额时保留 row_since 原起点
        now = T
        v0 = view((30, 48))
        v0["nrun"] = 1
        v0["jobs"][0][4] = [10 * 1024]  # 卡 0 剩余 38G，若绕过 wpar=1 会在 t=0 提前放行
        pne = [{"key": "qp", "project": "pa", "par": 2, "wpar": 1, "gpar_until": now + 60, "since": now - 5 * 3600,
                "row_since": {"p2": now - 5 * 3600}, "jobs": [row("p2", 30.0, vram=10.0)]}]
        pv = self.m.forecast._pack_priv(pne, run_by_lane={"qp": [0]}, ref_names={("pa", "p2")})
        v0["priv"] = pv
        sh = [{"key": "qs", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"],
               "jobs": [row("s_dep", 10.0, vram=10.0, deps=["pa/p2"])]}]
        po = {}
        o, st = self.m.backlog_sched(now, sh, {"h0": v0}, priv_out=po, priv_host="h0")
        self.assertEqual((st, round((po[(0, 0)]["t0"] - now) / 60, 1), round((o[0]["t0"] - now) / 60, 1)), ({}, 1.0, 31.0))
        out_loc = self.m.forecast._apply_priv_out([{"key": "qp|p2", "lane": "qp", "name": "p2", "project": "pa", "t0": now + 60, "t1": now + 1860, "gpus": ["G0"]}], {}, pne, po, {0: "G0"})
        self.assertEqual(round((out_loc[0]["t0"] - now) / 60, 1), 1.0)
        # wpar=1 在 t=0 令 win=[] 后，+1m 恢复时高权重低用量共享行优先于高欠账私有行
        v1 = dict(view((1, 48)), nrun=1, priv=pv)
        pol = {"cap": 1800, "hl": 86400, "w": {}, "own": {"pa": "ua", "pb": "ub"}, "pw": {"ub": 4.0, "ua": 1.0}}
        po2 = {}
        o2, _ = self.m.backlog_sched(now, [{"key": "qnew", "project": "pb", "par": 1, "since": now + 30, "run": [], "hosts": ["h0"],
                                            "jobs": [row("s_hi", 30.0, vram=40.0)]}], {"h0": v1}, pol=pol, use={"pa": 20.0}, cuse={"pa": 20.0}, priv_out=po2, priv_host="h0")
        self.assertEqual((round((po2[(0, 0)]["t0"] - now) / 60, 1), round((o2[0]["t0"] - now) / 60, 1)), (31.0, 1.0))
        # 同等份额下，保留 row_since 使先等私有行仍先于后到共享行
        po3 = {}
        o3, _ = self.m.backlog_sched(now, [{"key": "qnew", "project": "pb", "par": 1, "since": now + 30, "run": [], "hosts": ["h0"],
                                            "jobs": [row("s_eq", 30.0, vram=40.0)]}], {"h0": v1}, pol=pol, use={}, cuse={}, priv_out=po3, priv_host="h0")
        self.assertEqual((round((po3[(0, 0)]["t0"] - now) / 60, 1), round((o3[0]["t0"] - now) / 60, 1)), (1.0, 31.0))

    def test_p2b_priv_gpar_empty_ext_busy_gpar_par_lvl_cap_new_and_room_key(self):
        # 熔断全字段清盘：1) gpar_empty 动态纯空卡豁免（CPU 行与被 ext_busy/在跑占用的非纯空卡均拦至 gpar_until，纯空卡 0m 放行且不留陈旧 memo）；
        # 2) gpar/par_lvl/cap_new 口径对齐 simulate() + room_key 敏感 + 非 _priv 多机共享队列不受单机 wpar 误限
        now = T
        v2 = view((60, 48), (0, 48))
        v2["nrun"] = 1
        v2["jobs"][0][4] = [10 * 1024]
        p_ge = [{"key": "qge", "project": "pa", "par": 3, "wpar": 1, "gpar_until": now + 60, "gpar_empty": True, "since": now,
                 "jobs": [row("cpu0", 10.0, ngpu=0, vram=0.0), row("gpu1", 20.0, vram=10.0)]}]
        pv_ge = self.m.forecast._pack_priv(p_ge, run_by_lane={"qge": [0]})
        po_a, po_b = {}, {}
        sh_idle = [{"key": "qs", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [row("s0", 10.0, vram=5.0)]}]
        self.m.backlog_sched(now, sh_idle, {"h0": dict(v2, priv=pv_ge)}, priv_out=po_a, priv_host="h0")
        self.assertEqual((round((po_a[(0, 0)]["t0"] - now) / 60, 1), round((po_a[(0, 1)]["t0"] - now) / 60, 1), po_a[(0, 1)]["gpus"]), (1.0, 0.0, [1]))
        v2_eb = dict(v2, cards=[list(v2["cards"][0]), [1, 48 * 1024, 48 * 1024, "e"]], priv=pv_ge)
        self.m.backlog_sched(now, sh_idle, {"h0": v2_eb}, priv_out=po_b, priv_host="h0")
        self.assertEqual((round((po_b[(0, 0)]["t0"] - now) / 60, 1), round((po_b[(0, 1)]["t0"] - now) / 60, 1)), (1.0, 1.0))
        # 2) gpar=1 仅拦 GPU 行至 +1m（CPU 行 0m 照跑）；par_lvl=2 允许 ufull("f") 卡补位 2 行后拦第 3 行；cap_new 在 ufull 卡拦至在跑完工
        v_gp = dict(view((30, 48)), nrun=1)
        v_gp["jobs"][0][4] = [10 * 1024]
        p_gp = [{"key": "qg", "project": "pa", "par": 3, "gpar": 1, "gpar_until": now + 60, "since": now,
                 "jobs": [row("g_cpu", 5.0, ngpu=0, vram=0.0), row("g_gpu", 10.0, vram=10.0)]}]
        po_g = {}
        self.m.backlog_sched(now, sh_idle, {"h0": dict(v_gp, priv=self.m.forecast._pack_priv(p_gp, run_by_lane={"qg": [0]}))}, priv_out=po_g, priv_host="h0")
        self.assertEqual((round((po_g[(0, 0)]["t0"] - now) / 60, 1), round((po_g[(0, 1)]["t0"] - now) / 60, 1)), (0.0, 1.0))
        v_uf = dict(v_gp, cards=[[0, 48 * 1024, 48 * 1024, "f"]])
        p_uf = [{"key": "qpl", "project": "pc", "par": 3, "par_lvl": 2, "since": now, "jobs": [row("pl1", 10.0, vram=10.0), row("pl2", 10.0, vram=10.0)]},
                {"key": "qcn", "project": "pd", "par": 1, "cap_new": True, "since": now, "jobs": [row("cn1", 10.0, vram=10.0)]}]
        po_u = {}
        self.m.backlog_sched(now, sh_idle, {"h0": dict(v_uf, priv=self.m.forecast._pack_priv(p_uf, run_by_lane={"qpl": [0]}))}, priv_out=po_u, priv_host="h0")
        self.assertEqual((round((po_u[(0, 0)]["t0"] - now) / 60, 1), round((po_u[(0, 1)]["t0"] - now) / 60, 1), round((po_u[(1, 0)]["t0"] - now) / 60, 1)), (0.0, 10.0, 30.0))
        # 3) room_key 感知门控字段变化，且非 _priv 多机共享队列不因单机 wpar 阻断同伴机 h1
        rk1 = self.m.room_key(dict(v2, priv=pv_ge))
        rk2 = self.m.room_key(dict(v2, priv=self.m.forecast._pack_priv([dict(p_ge[0], wpar=None, gpar_until=None, gpar_empty=False)], run_by_lane={"qge": [0]})))
        self.assertNotEqual(rk1, rk2)
        o_sh, _ = self.m.backlog_sched(now, [{"key": "qs2", "project": "pb", "par": 2, "wpar": 1, "gpar_until": now + 60, "since": now,
                                              "run": [["pb", "r0", now + 1800, 1.0]], "hosts": ["h0", "h1"], "jobs": [row("s_peer", 10.0, vram=10.0)]}],
                                       {"h0": view((30, 48)), "h1": view((0, 48))})
        self.assertEqual((o_sh[0]["host"], round((o_sh[0]["t0"] - now) / 60, 1)), ("h1", 0.0))

    def test_p2b_review_6276469018_priv_gang_book_preserved_and_coexist(self):
        # Round 2 评审正文 P2 (6276469018)：含 gang 的私有车道不入 priv，经 nkeep 保留 simulate() 预约防共享排期重叠，
        # 同时保持 nrun 不变（#798 room_run_snap 零回归）、重排后按行下标映射对齐且与普通私有车道共存零错位
        now = T
        S0 = {"cards": [{"i": 0, "uuid": "G0", "total": 48 * 1024.0, "free": 48 * 1024.0, "keep": 0.0, "other": 0.0, "ka": False}],
              "ngpus": 1, "os": "linux", "room": 128.0, "margin": 8.0, "limit": 128.0, "cpu_cap": 16.0, "cpu_room": 16.0,
              "jobs": [], "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": set(), "unacct_info": {}, "kept": False, "guest": False, "who": "对方"}
        qg = {"key": "qg", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 1,
              "jobs": [dict(row("g1", 60.0, vram=30.0), gang="ga", util=80.0), dict(row("g_next", 20.0, vram=30.0), util=70.0)]}
        gangs = {("pa", "ga"): {"at": now, "local": {("qg", "g1"): now}}}
        # 1) 真实 simulate -> shared_room -> backlog_sched：单成组私有车道（30G 0-60m + 20m）+ 共享任务（30G）→ 共享延至 80m（绝非 0m）
        bk1 = []
        o_sim1, _ = self.m.simulate(now, S0, [qg], set(), gangs=gangs, book=bk1)
        pv1 = self.m.forecast._pack_priv([qg])
        self.assertEqual(pv1, [])
        sr1 = self.m.shared_room(self.m.sim_snapshot(S0, None), bk1, now, nrun=0, priv=pv1)
        o_bl1, _ = self.m.backlog_sched(now, [{"key": "qs", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"],
                                               "jobs": [row("s1", 30.0, vram=30.0)]}], {"h0": sr1})
        self.assertEqual((round((o_sim1[0]["t0"] - now) / 60, 1), round((o_bl1[0]["t0"] - now) / 60, 1)), (0.0, 80.0))
        # 2) 成组车道 qg 与普通私有车道 qn 共存（且 qn 在 done 中排在 qg 之前，验证 nkeep/job_util/proj/_live_map 与 _apply_priv_out 零错位）
        qn = {"key": "qn", "kind": "queue", "project": "pc", "allowed": None, "since": now - 60, "par": 1,
              "jobs": [dict(row("n1", 20.0, vram=30.0), util=25.0)]}
        bk2, lmap = [], []
        o_sim2, _ = self.m.simulate(now, S0, [qn, qg], set(), gangs=gangs, book=bk2)
        pv2 = self.m.forecast._pack_priv([qg, qn])
        sr2 = self.m.shared_room(self.m.sim_snapshot(S0, None), bk2, now, nrun=0, _live_map=lmap, priv=pv2, keep_lanes={"qg"})
        self.assertEqual((sr2["nrun"], sr2.get("nkeep"), sr2["job_util"]["0"]), (0, 2, 80))
        po2 = {}
        o_bl2, _ = self.m.backlog_sched(now, [{"key": "qs", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"],
                                               "jobs": [row("s1", 20.0, vram=30.0)]}], {"h0": sr2}, priv_out=po2, priv_host="h0")
        o_fin = self.m.forecast._apply_priv_out(o_sim2, {}, [qg, qn], po2, {0: "G0"})
        by_nm = {e["name"]: (round((e["t0"] - now) / 60, 1), round((e["t1"] - now) / 60, 1)) for e in o_fin + o_bl2}
        # qg 保持 simulate 原排期，s1 与 n1 均严禁与 qg 预约段重叠
        g_span = (by_nm["g1"][0], by_nm["g_next"][1])
        for nm in ("s1", "n1"):
            a, b = by_nm[nm]
            self.assertTrue(b <= g_span[0] or a >= g_span[1], (nm, by_nm))
        # 3) bl_adj 先于 bl_priv 回写：即便普通私有车道 qn 被 _apply_priv_out 缩减行数，仍按原 pos_i 精准更新 g1 PS 延后 t1（不串写到 g_next）
        bl_l, po3 = {}, {}
        self.m.backlog_sched(now, [{"key": "qs", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"],
                                    "jobs": [dict(row("s_ps", 40.0, vram=10.0), util=50.0)]}], {"h0": sr2}, live_out=bl_l, priv_out=po3, priv_host="h0")
        o_ps = [dict(e) for e in o_sim2]
        for (_, jidx), (nt1, _) in bl_l.items():
            o_ps[lmap[jidx]]["t1"] = nt1
        o_ps = self.m.forecast._apply_priv_out(o_ps, {}, [qg, qn], {("stuck", 0): "cut"}, {0: "G0"})
        g1_e, gn_e = next(e for e in o_ps if e["name"] == "g1"), next(e for e in o_ps if e["name"] == "g_next")
        self.assertEqual((g1_e["t1"], gn_e["t1"]), (bl_l[("h0", 0)][0], bl_l[("h0", 1)][0]))
        self.assertGreater(g1_e["t1"], o_sim2[lmap[0]]["t1"])

    def test_p2b_review_4870091896_priv_card_cap_until_vrel_and_room_key(self):
        # Round 3 P2 (4870091896)：无 ufull 仅 card_cap={'G0': 1} 时，私有 par=2 在统一堆与写回延至 30m 且下游共享依赖 50m；
        # 支持 card_cap_until (+10m) 到点解除、vrel (+2m) 离卡提前解除及 room_key 感知 cc/cu
        now = T
        run0 = {"key": "qp|r0", "lane": "qp", "name": "r0", "project": "pa", "t0": now, "t1": now + 1800, "gpus": ["G0"],
                "vram": {"G0": 10 * 1024.0}, "ram": 4.0, "cpu": 2.0, "ngpu": 1, "excl": None, "tag": None, "hold": False, "use": {}, "cards": 0.25}
        S0 = {"cards": [{"i": 0, "uuid": "G0", "total": 48 * 1024.0, "free": 38 * 1024.0, "keep": 0.0, "other": 0.0, "ka": False}],
              "ngpus": 1, "os": "linux", "room": 128.0, "margin": 8.0, "limit": 128.0, "cpu_cap": 16.0, "cpu_room": 14.0,
              "jobs": [run0], "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": set(), "unacct_info": {}, "kept": False, "guest": False, "who": "对方"}
        qp = {"key": "qp", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 2, "par_lvl": 0, "jobs": [row("p2", 20.0, vram=10.0)]}
        sh = [{"key": "qs", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"], "jobs": [row("s_dep", 10.0, vram=10.0, deps=["pa/p2"])]}]
        pv = self.m.forecast._pack_priv([qp], run_by_lane={"qp": [0]}, ref_names={("pa", "p2")})
        # 1) 仅 card_cap={"G0": 1}（无 ufull）：simulate 与 unified backlog_sched + _apply_priv_out 均将 p2 排至 +30m、下游 s_dep 排至 +50m
        o_sim, _ = self.m.simulate(now, S0, [qp], set(), card_cap={"G0": 1})
        sr_cc = self.m.shared_room(self.m.sim_snapshot(S0, None), [run0], now, nrun=1, priv=pv, card_cap={"G0": 1})
        po1 = {}
        o_bl1, _ = self.m.backlog_sched(now, sh, {"h0": sr_cc}, priv_out=po1, priv_host="h0")
        o_wb = self.m.forecast._apply_priv_out(o_sim, {}, [qp], po1, {0: "G0"})
        self.assertEqual((round((o_sim[0]["t0"] - now) / 60, 1), round((o_wb[0]["t0"] - now) / 60, 1), round((o_bl1[0]["t0"] - now) / 60, 1)), (30.0, 30.0, 50.0))
        # 2) card_cap_until=+10m 到点提前解除（p2 10m、s_dep 30m）
        sr_cu = self.m.shared_room(self.m.sim_snapshot(S0, None), [run0], now, nrun=1, priv=pv, card_cap={"G0": 1}, card_cap_until={"G0": now + 600})
        po2 = {}
        o_bl2, _ = self.m.backlog_sched(now, sh, {"h0": sr_cu}, priv_out=po2, priv_host="h0")
        self.assertEqual((round((po2[(0, 0)]["t0"] - now) / 60, 1), round((o_bl2[0]["t0"] - now) / 60, 1)), (10.0, 30.0))
        # 3) 中途 vrel (+2m) 离卡提前解除 card_cap（p2 2m、s_dep 22m），且 room_key 感知 cc 与 cu 变化
        run_vr = dict(run0, reclaim=[[now + 120, "vram", 0.0]])
        sr_vr = self.m.shared_room(self.m.sim_snapshot(dict(S0, jobs=[run_vr]), None), [run_vr], now, nrun=1, priv=pv, card_cap={"G0": 1})
        po3 = {}
        o_bl3, _ = self.m.backlog_sched(now, sh, {"h0": sr_vr}, priv_out=po3, priv_host="h0")
        self.assertEqual((round((po3[(0, 0)]["t0"] - now) / 60, 1), round((o_bl3[0]["t0"] - now) / 60, 1)), (2.0, 22.0))
        sr_plain = self.m.shared_room(self.m.sim_snapshot(S0, None), [run0], now, nrun=1, priv=pv)
        self.assertNotEqual(self.m.room_key(sr_plain), self.m.room_key(sr_cc))
        self.assertNotEqual(self.m.room_key(sr_cc), self.m.room_key(sr_cu))
        # 4) 回归：par=1 单车道自锁 qa 遇 cap_new 任务被拦时，绝不因 V.memo(ug_k=None) 串台误拦同规格无关 par=1 车道 qb
        r10 = dict(run0, key="qa|r0", lane="qa", t1=now + 600)
        q_a = {"key": "qa", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 1, "jobs": [row("a1", 20.0, vram=10.0, deps=["pa/r0"])]}
        q_b = {"key": "qb", "kind": "queue", "project": "pb", "allowed": None, "since": now + 1, "par": 1, "jobs": [row("b1", 20.0, vram=10.0, deps=["pa/r0"])]}
        q_c = {"key": "qc", "kind": "queue", "project": "pc", "allowed": None, "since": now - 10, "par": 1, "cap_new": True, "jobs": [row("c1", 20.0, vram=10.0, deps=["pa/r0"])]}
        pv4 = self.m.forecast._pack_priv([q_c, q_a, q_b], run_by_lane={"qa": [0]})
        sr4 = self.m.shared_room(self.m.sim_snapshot(dict(S0, jobs=[r10]), None), [r10], now, nrun=1, priv=pv4, card_cap={"G0": 1})
        po4 = {}
        self.m.backlog_sched(now, [{"key": "q_d", "project": "pd", "par": 1, "since": now + 999, "run": [], "hosts": ["h0"], "jobs": [row("d1", 10.0, vram=10.0)]}],
                             {"h0": sr4}, ends={("pa", "r0"): now + 600}, priv_out=po4, priv_host="h0")
        self.assertEqual((round((po4[(0, 0)]["t0"] - now) / 60, 1), round((po4[(2, 0)]["t0"] - now) / 60, 1), round((po4[(1, 0)]["t0"] - now) / 60, 1)), (10.0, 10.0, 30.0))

    def test_p2b_review_4870254523_priv_dead_deps_real_name_skip(self):
        # P2 (4870254523)：私有 par>1 死依赖行在 _pack_priv 保留真实名与 dead_deps 匹配，窗口跳过两行死依赖后 good 0m 启动且写回不抹排期
        now = T
        S0 = {"cards": [{"i": 0, "uuid": "G0", "total": 48 * 1024.0, "free": 48 * 1024.0, "keep": 0.0, "other": 0.0, "ka": False}],
              "ngpus": 1, "os": "linux", "room": 128.0, "margin": 8.0, "limit": 128.0, "cpu_cap": 16.0, "cpu_room": 16.0,
              "jobs": [], "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": set(), "unacct_info": {}, "kept": False, "guest": False, "who": "对方"}
        qp = {"key": "qp", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 2,
              "jobs": [row("d1", 10.0, vram=10.0, deps=["pa/failed_up"]), row("d2", 10.0, vram=10.0, deps=["pa/failed_up"]), row("good", 20.0, vram=10.0)]}
        dd = {("pa", "d1"): ("failed", "failed_up"), ("pa", "d2"): ("failed", "failed_up")}
        o_sim, st_sim = self.m.simulate(now, S0, [qp], set(), dead_deps=dd)
        pv = self.m.forecast._pack_priv([qp], ref_names={("pa", "good")})
        self.assertEqual((pv[0]["j"][0][-1].get("nm"), pv[0]["j"][1][-1].get("nm")), ("d1", "d2"))
        sr = self.m.shared_room(self.m.sim_snapshot(S0, None), [], now, nrun=0, priv=pv)
        po = {}
        o_bl, st_bl = self.m.backlog_sched(now, [{"key": "qs", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"],
                                                  "jobs": [row("s_dep", 10.0, vram=10.0, deps=["pa/good"])]}],
                                           {"h0": sr}, dead_deps=dd, priv_out=po, priv_host="h0")
        o_wb = self.m.forecast._apply_priv_out(o_sim, dict(st_sim), [qp], po, {0: "G0"})
        self.assertEqual((st_bl, round((o_sim[0]["t0"] - now) / 60, 1), round((o_wb[0]["t0"] - now) / 60, 1), round((o_bl[0]["t0"] - now) / 60, 1)), ({}, 0.0, 0.0, 20.0))
        pv_dd = self.m.forecast._pack_priv([{"key": "q2", "project": "pa", "par": 2, "since": now, "jobs": [row("x_dead", 10.0, vram=10.0)]}], dead_deps={("pa", "x_dead")})
        self.assertEqual(pv_dd[0]["j"][0][-1].get("nm"), "x_dead")

    def test_p2b_review_4870254530_priv_cpu_gpu_dyn_reserve_and_memo(self):
        # P2 (4870254530)：统一堆放行纯 CPU 时复用 gpu_dyn_reserve（16 核单卡：优先 12 核纯 CPU 60m 让核给 8 核 GPU 30m → GPU 0m、CPU 30m、下游共享 30m），
        # 且双机下 GPU 落 h0 后 h1 dyn 归零，纯 CPU 不命中旧 V.memo 缓存于 0m 立即落 h1
        now = T
        S0 = {"cards": [{"i": 0, "uuid": "G0", "total": 48 * 1024.0, "free": 48 * 1024.0, "keep": 0.0, "other": 0.0, "ka": False}],
              "ngpus": 1, "os": "linux", "room": 128.0, "margin": 8.0, "limit": 128.0, "cpu_cap": 16.0, "cpu_room": 16.0,
              "jobs": [], "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": set(), "unacct_info": {}, "kept": False, "guest": False, "who": "对方"}
        qc = {"key": "qc", "kind": "queue", "project": "pa", "allowed": None, "since": now - 100, "par": 1, "jobs": [row("c_big", 60.0, ngpu=0, vram=0.0, cpus=12.0)]}
        qg = {"key": "qg", "kind": "queue", "project": "pb", "allowed": None, "since": now, "par": 1, "jobs": [row("g_priv", 30.0, ngpu=1, vram=10.0, cpus=8.0)]}
        o_sim, _ = self.m.simulate(now, S0, [qc, qg], set())
        pv = self.m.forecast._pack_priv([qc, qg], ref_names={("pb", "g_priv")})
        sr = self.m.shared_room(self.m.sim_snapshot(S0, None), [], now, nrun=0, priv=pv)
        po = {}
        o_bl, _ = self.m.backlog_sched(now, [{"key": "qs", "project": "pc", "par": 1, "since": now, "run": [], "hosts": ["h0"],
                                              "jobs": [row("s_after", 10.0, vram=10.0, deps=["pb/g_priv"])]}],
                                       {"h0": sr}, priv_out=po, priv_host="h0")
        o_wb = self.m.forecast._apply_priv_out(o_sim, {}, [qc, qg], po, {0: "G0"})
        m_sim = {e["name"]: round((e["t0"] - now) / 60, 1) for e in o_sim}
        m_wb = {e["name"]: round((e["t0"] - now) / 60, 1) for e in o_wb}
        self.assertEqual((m_sim, m_wb, round((o_bl[0]["t0"] - now) / 60, 1)),
                         ({"g_priv": 0.0, "c_big": 30.0}, {"g_priv": 0.0, "c_big": 30.0}, 30.0))
        # 双机 memo 隔离：共享纯 CPU(12c) 先让核给共享 GPU(8c)，GPU 落 h0 后 h1 dyn 归零，纯 CPU 0m 立即落 h1
        sr0 = self.m.shared_room(self.m.sim_snapshot(S0, None), [], now, nrun=0)
        o2, _ = self.m.backlog_sched(now, [
            {"key": "q_cpu", "project": "pa", "par": 1, "since": now - 100, "run": [], "hosts": ["h0", "h1"], "jobs": [row("c_sh", 60.0, ngpu=0, vram=0.0, cpus=12.0)]},
            {"key": "q_gpu", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0", "h1"], "jobs": [row("g_sh", 30.0, ngpu=1, vram=10.0, cpus=8.0)]},
        ], {"h0": sr0, "h1": dict(sr0)})
        by2 = {e["name"]: (e["host"], round((e["t0"] - now) / 60, 1)) for e in o2}
        self.assertEqual((by2["g_sh"], by2["c_sh"]), (("h0", 0.0), ("h1", 0.0)))

    def test_p2b_review_4870875742_priv_live_ram_base_name_and_fold(self):
        # P2 (4870875742)：私有手写 ram= 行按 base_name 保住 bn 供 live_ram 命中（30m 内存收缩启第 2 行），且 train_s1/s2 同类仍按 count 折叠
        now = T
        S0 = {"cards": [{"i": 0, "uuid": "G0", "total": 48 * 1024.0, "free": 48 * 1024.0, "keep": 0.0, "other": 0.0, "ka": False}],
              "ngpus": 1, "os": "linux", "room": 64.0, "margin": 8.0, "limit": 64.0, "mem_anon": 4.0, "cpu_cap": 16.0, "cpu_room": 16.0,
              "jobs": [], "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": set(), "unacct_info": {}, "kept": False, "guest": False, "who": "对方"}
        r1 = dict(row("train_s1", 60.0, vram=10.0), ram=40.0, ram_src="提示值")
        r2 = dict(row("train_s2", 60.0, vram=10.0), ram=40.0, ram_src="提示值")
        qp = {"key": "qp", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 2, "jobs": [r1, r2]}
        lram = {("name", "pa", "train"): 2.0}
        o_sim, _ = self.m.simulate(now, S0, [qp], set(), live_ram=lram)
        pv = self.m.forecast._pack_priv([qp])
        self.assertEqual((len(pv[0]["j"]), pv[0]["j"][0][0], pv[0]["j"][0][-1].get("bn")), (1, 2, "train"))
        sr = self.m.shared_room(self.m.sim_snapshot(S0, None), [], now, nrun=0, priv=pv)
        po = {}
        self.m.backlog_sched(now, [{"key": "qs", "project": "pb", "par": 1, "since": now + 9999, "run": [], "hosts": ["h0"], "jobs": [row("s0", 5.0, vram=5.0)]}],
                             {"h0": sr}, live_ram=lram, priv_out=po, priv_host="h0")
        o_wb = self.m.forecast._apply_priv_out(o_sim, {}, [qp], po, {0: "G0"})
        self.assertEqual(([round((e["t0"] - now) / 60, 1) for e in o_sim], [round((e["t0"] - now) / 60, 1) for e in o_wb]), ([0.0, 30.0], [0.0, 30.0]))

    def test_p2b_review_4870875761_priv_durk_single_run_baseline_no_double_scale(self):
        # P2 (4870875761)：k_now=2 时 x['dur'] 已含并发降速 120m，_pack_priv 必须以 durk(1)=60m 作基准，避免统一堆双重降速（75m 而非 135m，空卡 60m）
        now = T
        bg = {"key": "bg|b0", "lane": "bg", "name": "b0", "project": "p0", "t0": now, "t1": now + 1800, "gpus": ["G0"],
              "vram": {"G0": 10 * 1024.0}, "ram": 4.0, "cpu": 2.0, "ngpu": 1, "excl": None, "tag": None, "hold": False, "use": {}, "cards": 0.25, "util": 20.0}
        S0 = {"cards": [{"i": 0, "uuid": "G0", "total": 48 * 1024.0, "free": 38 * 1024.0, "keep": 0.0, "other": 0.0, "ka": False}],
              "ngpus": 1, "os": "linux", "room": 128.0, "margin": 8.0, "limit": 128.0, "cpu_cap": 16.0, "cpu_room": 14.0,
              "jobs": [bg], "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": set(), "unacct_info": {}, "kept": False, "guest": False, "who": "对方"}
        dk = lambda k: {"min": 60.0 if k <= 1 else 120.0, "cut": 72.0 if k <= 1 else 144.0}
        qp = {"key": "qp", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 1,
              "jobs": [dict(row("p_slow", 120.0, vram=10.0), cut=144.0, durk=dk, util=20.0)]}
        o_sim, _ = self.m.simulate(now, S0, [qp], set())
        pv = self.m.forecast._pack_priv([qp])
        self.assertEqual((pv[0]["j"][0][7], (pv[0]["j"][0][-1].get("pk") or {}).get("2")), (60.0, 2.0))
        sr = self.m.shared_room(self.m.sim_snapshot(S0, None), [bg], now, nrun=1, priv=pv)
        po = {}
        self.m.backlog_sched(now, [{"key": "qs", "project": "pb", "par": 1, "since": now + 9999, "run": [], "hosts": ["h0"], "jobs": [row("s0", 5.0, vram=5.0)]}],
                             {"h0": sr}, priv_out=po, priv_host="h0")
        o_wb = self.m.forecast._apply_priv_out(o_sim, {}, [qp], po, {0: "G0"})
        self.assertEqual((round((o_sim[0]["t1"] - now) / 60, 1), round((o_wb[0]["t1"] - now) / 60, 1)), (75.0, 75.0))
        sr_e = self.m.shared_room(self.m.sim_snapshot(dict(S0, jobs=[]), None), [], now, nrun=0, priv=pv)
        po_e = {}
        self.m.backlog_sched(now, [{"key": "qs", "project": "pb", "par": 1, "since": now + 9999, "run": [], "hosts": ["h0"], "jobs": [row("s0", 5.0, vram=45.0)]}],
                             {"h0": sr_e}, priv_out=po_e, priv_host="h0")
        self.assertEqual(round((po_e[(0, 0)]["t1"] - now) / 60, 1), 60.0)

    def test_p2b_review_4870875773_comp_expanded_pool_hosts_hist_share(self):
        # P2 (4870875773)：连通分量从 [t, h2] 扩展纳入 h3 时，复用唯一 share_parts() 重算含 h3 历史账（pb ~8.69 卡·时）让 pa 先跑且不污染主池 hacc
        now = T
        hs = Hosts(self.d)
        self.addCleanup(hs.close)
        wt = hs.worker("t")
        wt.info = {"gpus": [{"i": 0, "uuid": "Gt", "name": "A100", "total": 48000.0, "free": 48000.0, "util": 0}],
                   "mem": {"limit": 64.0, "anon": 4.0, "used": 4.0}, "cpu_quota": 16.0, "os": "Linux"}
        wt.hist = [{"host": "h3", "project": "pb", "name": "old_b", "cards": 1.0, "t0": now - 36000, "t1": now - 3600, "rc": "0"}]
        pol = {"cap": 1800, "hl": 86400, "w": {}, "own": {"pa": "ua", "pb": "ub"}, "pool_hosts": ["t", "h2"]}
        pr0, hu0, hc0 = wt.share_parts(now, pol)
        self.assertEqual((hu0.get("pb", 0.0), getattr(wt, "hacc_hosts", None)), (0.0, ("t", "h2")))
        wt.peer_st = {"h2": {"t": now, "caps": list(self.m.CAPS), "shared_room": view((0, 48))},
                      "h3": {"t": now, "caps": list(self.m.CAPS), "shared_room": view((0, 48))}}
        shl = {"qa": {"key": "qa", "project": "pa", "par": 1, "since": now, "jobs": [row("a1", 30.0, vram=30.0)], "ext": [], "ext_hosts": []},
               "qb": {"key": "qb", "project": "pb", "par": 1, "since": now - 60, "jobs": [row("b1", 30.0, vram=30.0)], "ext": [], "ext_hosts": []}}
        shq = {"qa": {"next": None, "take": False, "fc": True, "fch": "t", "pool": "pool_a", "project": "pa", "pk": "pka"},
               "qb": {"next": None, "take": False, "fc": True, "fch": "t", "pool": "pool_b", "project": "pb", "pk": "pkb", "_proxy": True}}
        speers = {"qa": {"t": shq["qa"], "h2": {"take": True, "fc": False}},
                  "qb": {"t": shq["qb"], "h2": {"take": True, "fc": False}, "h3": {"take": False, "fc": False}}}
        base = wt.snapshot({}, now=now)
        o_bl, _ = wt.shared_backlog(now, shl, shq, speers, base, [], set(), {}, {}, {},
                                    pol=pol, focus=set(), use=hu0, cuse=hc0, peer_runs=pr0, peer_wait=set())
        by_nm = {e["name"]: round((e["t0"] - now) / 60, 1) for e in o_bl}
        self.assertEqual((by_nm["a1"], by_nm["b1"]), (0.0, 30.0))
        self.assertEqual(wt.blin[3]["pol"]["pool_hosts"], ["h2", "h3", "t"])
        self.assertGreater(wt.blin[3]["use"].get("pb", 0.0), 7.0)
        self.assertGreater(wt.blin[3]["cuse"].get("pb", 0.0), 7.0)
        self.assertEqual(getattr(wt, "hacc_hosts", None), ("t", "h2"))

    def test_p2b_review_4871261967_par_hints_priv_unified_heap_rerun(self):
        # P2 (4871261967)：双 48G 卡，私有 par=1（1 行余 30m + 待排 30m）与优先共享 60m 同入统一堆时，
        # par=1/2 对照均 60m 完工，绝不发无效加并行提示；当私有优先（focus）真有 30m 收益时正常给建议
        now = T
        hs = Hosts(self.d)
        self.addCleanup(hs.close)
        w = hs.worker("h1")
        w.info = {"gpus": [{"i": 0, "uuid": "G0", "name": "A100", "total": 49152.0, "free": 18432.0, "util": 0},
                           {"i": 1, "uuid": "G1", "name": "A100", "total": 49152.0, "free": 49152.0, "util": 0}],
                  "mem": {"limit": 128.0, "anon": 4.0, "used": 4.0}, "cpu_quota": 16.0, "os": "Linux"}
        pol = {"cap": 1800, "hl": 86400, "w": {}, "own": {"pa": "ua", "pb": "ub"}, "pool": "a100",
               "pool_hosts": ["h1"], "claim": [{"pool": "a100", "projects": None}]}
        hs.sched("h1", pol)
        qp_r, qs_r = self.d / "pa", self.d / "pb"
        for rt, fn, lines in ((qp_r, "qp.txt", ["p_run | echo 1 # vram=30 min=60", "p_wait | echo 2 # vram=30 min=30"]),
                              (qs_r, "qs.txt", ["s1 | echo 3 # vram=30 min=60"])):
            rt.mkdir(parents=True, exist_ok=True)
            (rt / fn).write_text("\n".join(lines) + "\n", encoding="utf-8")
            (rt / "st").mkdir(exist_ok=True)
        qp = {"key": "qp", "root": str(qp_r), "jobs": "qp.txt", "jobs_path": str(qp_r / "qp.txt"), "state": str(qp_r / "st"), "logs": str(qp_r / "lg"), "stop": "boundary", "gpus": None, "project": "pa", "par": 1}
        qs = {"key": "qs", "root": str(qs_r), "jobs": "qs.txt", "jobs_path": str(qs_r / "qs.txt"), "state": str(qs_r / "st"), "logs": str(qs_r / "lg"), "stop": "boundary", "gpus": None, "project": "pb", "par": 1, "shared": "a100"}
        for q, ds, es in ((qp, {"p_run": 60.0, "p_wait": 30.0}, {"p_run": 30.0, "p_wait": 30.0}),
                          (qs, {"s1": 60.0}, {"s1": 30.0})):
            w.qlists[q["key"]] = ((1, 1, 1), [(n, hs.m.hints(c)) for n, c in self.m.queue.list_jobs(q)])
            w.durs[q["key"]] = {n: {"min": d, "cut": d * 1.2, "src": "清单估时", "cut_src": "x1.2"} for n, d in ds.items()}
            w.qest[q["key"]] = {n: {"vram": v, "src": "提示值", "ram": 4.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"} for n, v in es.items()}
        w.running = {"qp": {"key": "qp", "lane": "qp", "kind": "queue", "project": "pa", "name": "p_run", "pid": 1001,
                            "t0": now - 1800, "gpus": ["G0"], "ngpu": 1, "vram": 30.0, "excl": None, "hold": False,
                            "est": {"vram": 30.0, "ram": 4.0, "cpus": 2, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值"},
                            "est_min": 60.0, "use": {}, "q": qp}}
        reqs = [{"key": "qp:w", "lane": "qp", "kind": "queue", "project": "pa", "name": "p_wait", "q": qp, "since": now - 60, "held": False, "dep": None},
                {"key": "qs:w", "lane": "qs", "kind": "queue", "project": "pb", "name": "s1", "q": qs, "since": now - 120, "held": False, "dep": None}]
        w.forecast([qp, qs], reqs, {}, now, pol)
        ln_p = next(ln for ln in w.plan["lanes"] if ln.get("queue") == "qp.txt")
        self.assertEqual([j["t1"] for j in ln_p["jobs"] if not j.get("run")], [int(now + 3600)])
        self.assertNotIn("more", ln_p)
        # 对照正向：共享项目 pb 24h 历史用量高 -> 私有项目 pa 胜出竞争，par=1 仍 60m 而 par=2 抢占空卡 30m -> 正常输出调 par 建议
        w.hist = [{"host": "h1", "project": "pb", "name": "old_b", "cards": 1.0, "t0": now - 36000, "t1": now - 3600, "rc": "0"}]
        w.hacc = w.hcacc = w.hacc_at = w.hacc_hosts = w.plan_key = None
        w.forecast([qp, qs], reqs, {}, now, pol)
        ln_p2 = next(ln for ln in w.plan["lanes"] if ln.get("queue") == "qp.txt")
        self.assertEqual((ln_p2.get("more") or {}).get("n"), 2)
        self.assertEqual((ln_p2["more"]["from"], ln_p2["more"]["to"]), (int(now + 3600), int(now + 1800)))


class EtaP2bPerfTest(UnitBase, MediumTest):
    """Issue #920 P2b 大规模/高行数私有+跨池推演性能回归（MediumTest 尺寸，避免慢 CI 触发 SmallTest 2s 截止）。"""

    def test_p2b_review_4869270160_priv_fold_over_5000_no_truncation(self):
        # 首轮审查 4869270160（P2）：超 5000 行同质私有任务惰性按块展开零截断；6000×1m + last(10m) 使共享下游准确在 6010m 开跑，且超大计数零 OOM
        now = T
        p_jobs = [row(f"p{i}", 1.0, vram=20.0) for i in range(6000)] + [row("last", 10.0, vram=20.0)]
        pv = self.m.forecast._pack_priv([{"key": "qp", "project": "pa", "par": 1, "since": now, "jobs": p_jobs}], ref_names={("pa", "last")})
        self.assertEqual([r[0] for r in pv[0]["j"]], [6000, 1])
        v0 = dict(view((0, 48)), nrun=0, priv=pv)
        sh = [{"key": "qs", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"],
               "jobs": [row("down", 10.0, vram=20.0, deps=["pa/last"])]}]
        out, st = self.m.backlog_sched(now, sh, {"h0": v0})
        self.assertEqual((st, round((out[0]["t0"] - now) / 60, 1)), ({}, 6010.0))
        # 防 OOM：超大折叠计数（10^8）按块惰性弹出并在 horizon=7 天自然停表，不分配巨型列表
        pv_huge = [{"p": "pa", "s": now, "j": [[10**8, 1, 20.0, 2.0, 1.0, None, None, 60.0, 72.0, ""]]}]
        o_h, st_h = self.m.backlog_sched(now, [{"key": "q", "project": "pb", "par": 1, "since": now, "run": [], "hosts": ["h0"],
                                                "jobs": [row("s1", 30.0, vram=20.0)]}], {"h0": dict(view((0, 48)), nrun=0, priv=pv_huge)})
        self.assertEqual((len(o_h), st_h), (1, {}))

    def test_p2b_1600_jobs_mixed_priv_shared_performance_budget(self):
        # P2b 性能基准：4 机重叠双池 + 每机 200 行私有队列（同质折叠）+ 800 行共享队列 = 1600 任务，远低于 30s 预算
        now = T
        views = {}
        for i in range(4):
            p_jobs = [row(f"p{i}_{j}", 15, vram=20.0) for j in range(200)]
            pv = self.m.forecast._pack_priv([{"key": f"qp{i}", "project": f"priv{i % 2}", "par": 4, "since": now + i, "jobs": p_jobs}])
            self.assertEqual(len(pv[0]["j"]), 1)  # 200 同质行压缩为 1 条
            views[f"h{i}"] = dict(view((0, 48), (1, 48)), nrun=0, priv=pv)
        lists = [
            {"key": "qa0", "project": "pa", "par": 8, "since": now, "run": [], "hosts": ["h0", "h1", "h2"], "jobs": [row(f"a0_{j}", 15, vram=20.0) for j in range(400)]},
            {"key": "qb0", "project": "pb", "par": 8, "since": now + 1, "run": [], "hosts": ["h1", "h2", "h3"], "jobs": [row(f"b0_{j}", 15, vram=20.0) for j in range(400)]},
        ]
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pa": "ua", "pb": "ub", "priv0": "uc", "priv1": "ud"}, "pw": {}}
        t0 = time.process_time()
        out, st = self.m.backlog_sched(now, lists, views, pol=pol)
        dt = time.process_time() - t0
        self.assertEqual((len(out), st), (800, {}))
        self.assertLess(dt, 5.0, f"P2b 1600 任务混合私有+跨池推演耗时过慢：{dt:.2f}s")


class EtaP2cHybridFluidTest(UnitBase, MediumTest):
    """Issue #920 P2c 双层混合推演（近景精确 DES + 远景批聚合/流体）正确性、拐点回切与精度验证。"""

    def _bl_view(self, ncards, *, vram_gb=48.0, cut=None, model=None, ext_reg=None, blocked=()):
        cards = [[i, vram_gb * 1024, 0.0 if i in blocked else vram_gb * 1024, "u" if i in blocked else ""] for i in range(ncards)]
        return {"cards": cards, "ng": ncards, "cap": 64.0, "cpu": 64.0, "mem": [256.0, 8.0, 256.0], "tags": {}, "os": "linux",
                "jobs": [], "nrun": 0, **({"cut": list(cut)} if cut else {}), **({"model": model} if model else {}),
                **({"ext_reg": ext_reg} if ext_reg else {})}

    def _cmp(self, lists_fn, views_fn, *, tol=0.05, **kw):
        F = self.m.forecast
        with mock.patch.object(F, "FLUID_ENABLED", False):
            o_ref, s_ref = self.m.backlog_sched(T, lists_fn(), views_fn(), **kw)
        with mock.patch.object(F, "FLUID_ENABLED", True):
            o_hyb, s_hyb = self.m.backlog_sched(T, lists_fn(), views_fn(), **kw)
        self.assertEqual((len(o_hyb), set(s_hyb)), (len(o_ref), set(s_ref)))
        vs = views_fn()
        er, eh = {}, {}
        for e in o_ref:
            er[e["lane"]] = max(er.get(e["lane"], 0.0), e["t1"] or 0.0)
        for e in o_hyb:
            self.assertTrue(e["t1"] is None or e["t1"] >= e["t0"])
            cu = vs[e["host"]].get("cut")
            if cu and e["t1"] is not None:
                self.assertLessEqual(e["t1"], cu[0] + 1e-3)
            eh[e["lane"]] = max(eh.get(e["lane"], 0.0), e["t1"] or 0.0)
        for k in er:
            err = abs((eh[k] - T) - (er[k] - T)) / max(1.0, er[k] - T)
            self.assertLessEqual(err, tol, (k, err, er[k] - T, eh[k] - T))
        return o_ref, o_hyb

    def test_event_clock_forward_jump_and_fluid_core_invariants(self):
        seen = []

        def tk(t_now, push):
            seen.append(t_now)
            if t_now == T:
                push(T + 100)
                push(T + 500)
                return T + 300.0
            return False if t_now >= T + 500 else True

        self.assertFalse(self.m.event_clock(T, tk, [T + 50, T + 200], end=T + 1000))
        self.assertEqual(seen, [T, T + 300.0, T + 500])
        self.assertTrue(self.m.event_clock(T, lambda tn, _p: T + 2000.0, (), end=T + 1000))
        # fluid_plan：跨机 par=3 许可总和不超 3 + 欠账追平 t_catch
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pa": "ua", "pb": "ub"}, "pw": {"ua": 1.0, "ub": 1.0}}
        lanes = [
            {"id": "qa", "project": "pa", "par": 3, "avail": 500, "hosts": {"h0": (4, 600.0, 1.0), "h1": (4, 600.0, 1.0)}, "since": T},
            {"id": "qb", "project": "pb", "par": 8, "avail": 500, "hosts": {"h0": (4, 600.0, 1.0), "h1": (4, 600.0, 1.0)}, "since": T},
        ]
        pl = self.m.fluid_plan(lanes, {"h0": T, "h1": T}, T, T + 86400.0, pol, {"pa": 0.0, "pb": 20.0}, {"pa": 0.0, "pb": 20.0})
        self.assertIsNotNone(pl)
        self.assertLessEqual(sum(pl["permits"]["qa"].values()), 3)
        self.assertLess(pl["t_jump"], T + 86400.0)
        # fluid_emit_host：正交多规格独立并行发射（各规格同时从 T 起跑、单规格内零重叠）+ 远端 10^6 折叠块 O(M) 跳过
        slots_sp = {"s1": [(T, 600.0, [{"i": 0}]), (T, 600.0, [{"i": 1}])], "s2": [(T, 900.0, [])]}
        di, bi, _, em = self.m.fluid_emit_host(T + 7200.0, slots_sp, {"l1": ("s1", 600.0), "l2": ("s2", 900.0)}, {"l1": 8, "l2": 4}, {"l1": 2, "l2": 1})
        self.assertEqual((em.get("l1"), em.get("l2")), (8, 4))
        s1_ts = [(a, b) for lid, a, b, _ in di + bi if lid == "l1"]
        s2_ts = sorted((a, b) for lid, a, b, _ in di + bi if lid == "l2")
        self.assertEqual((min(a for a, _ in s1_ts), max(b for _, b in s1_ts)), (T, T + 2400.0))
        self.assertEqual((s2_ts[0][0], s2_ts[-1][1]), (T, T + 3600.0))
        self.assertTrue(all(s2_ts[i][1] <= s2_ts[i + 1][0] + 1e-6 for i in range(len(s2_ts) - 1)))
        _, _, sk, em_big = self.m.fluid_emit_host(T + 100000.0, {"s1": [(T, 1.0, [{"i": 0}])]}, {"r": ("s1", 1.0)}, {"r": 10**6}, {"r": 1}, skip_done_lanes={"r"})
        self.assertEqual((em_big["r"], sk["r"][0]), (100000, 100000))

    def test_near_window_and_small_queue_exact_parity(self):
        # 小队列（< FLUID_MIN_ROWS）与近景窗口（<= 30m）与纯 DES 逐秒完全等价
        lists_fn = lambda: [
            {"key": "q1", "project": "pa", "par": 4, "since": T, "run": [], "hosts": ["h0", "h1"], "jobs": [row(f"a{i}", 10.0, vram=20.0) for i in range(30)]},
            {"key": "q2", "project": "pb", "par": 2, "since": T + 5, "run": [], "hosts": ["h0", "h1"], "jobs": [row(f"b{i}", 12.0, vram=20.0) for i in range(15)]},
        ]
        views_fn = lambda: {"h0": self._bl_view(2), "h1": self._bl_view(2)}
        F = self.m.forecast
        with mock.patch.object(F, "FLUID_ENABLED", False):
            o_ref, s_ref = self.m.backlog_sched(T, lists_fn(), views_fn())
        with mock.patch.object(F, "FLUID_ENABLED", True):
            o_hyb, s_hyb = self.m.backlog_sched(T, lists_fn(), views_fn())
        self.assertEqual((o_hyb, s_hyb), (o_ref, s_ref))

    def test_fluid_milestones_drain_cut_ext_reg_and_deps(self):
        # 1) 短车道清空提速；2) 借用机 cut 退场降速且零越界；3) 外部占用回归解锁提速；4) 下游 after= 精准唤醒
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pa": "ua", "pb": "ub"}, "pw": {}}
        self._cmp(
            lambda: [{"key": "qs", "project": "pa", "par": 8, "since": T, "run": [], "hosts": ["h0", "h1"], "jobs": [row(f"s{i}", 15.0, vram=20.0) for i in range(120)]},
                     {"key": "ql", "project": "pb", "par": 8, "since": T + 1, "run": [], "hosts": ["h0", "h1"], "jobs": [row(f"l{i}", 15.0, vram=20.0) for i in range(420)]}],
            lambda: {"h0": self._bl_view(2), "h1": self._bl_view(2)}, pol=pol, cuse={},
        )
        self._cmp(
            lambda: [{"key": "qc", "project": "pa", "par": 12, "since": T, "run": [], "hosts": ["h0", "h1"], "jobs": [row(f"c{i}", 15.0, vram=20.0) for i in range(360)]}],
            lambda: {"h0": self._bl_view(2), "h1": self._bl_view(2, cut=(T + 5 * 3600, True))},
        )
        er = [int(T + 3 * 3600), [[0, 48 * 1024, 48 * 1024, 1], [1, 48 * 1024, 48 * 1024, 1]], 0.0, 0.0, 0]
        self._cmp(
            lambda: [{"key": "qe", "project": "pa", "par": 12, "since": T, "run": [], "hosts": ["h0", "h1"], "jobs": [row(f"e{i}", 15.0, vram=20.0) for i in range(360)]}],
            lambda: {"h0": self._bl_view(2), "h1": self._bl_view(2, blocked=(0, 1), ext_reg=er)},
        )
        o_ref, o_hyb = self._cmp(
            lambda: [{"key": "qa", "project": "pa", "par": 8, "since": T, "run": [], "hosts": ["h0", "h1"],
                      "jobs": [row(f"a{i}", 15.0, vram=20.0) for i in range(320)] + [row("gate_end", 15.0, vram=20.0)]},
                     {"key": "qb", "project": "pb", "par": 4, "since": T, "run": [], "hosts": ["h0", "h1"],
                      "jobs": [row("down1", 30.0, vram=20.0, deps=["pa/gate_end"])]}],
            lambda: {"h0": self._bl_view(2), "h1": self._bl_view(2)},
        )
        d_ref = next(e for e in o_ref if e["name"] == "down1")
        d_hyb = next(e for e in o_hyb if e["name"] == "down1")
        g_hyb = next(e for e in o_hyb if e["name"] == "gate_end")
        self.assertGreaterEqual(d_hyb["t0"], g_hyb["t1"] - 1e-6)
        self.assertLessEqual(abs(d_hyb["t1"] - d_ref["t1"]) / max(1.0, d_ref["t1"] - T), 0.05)

    def test_fluid_hetero_fair_weights_ps_and_priv_writeback(self):
        # 异构型号 + 人员权重/欠账追平 + PS util=60 + 混合私有统一堆（含本机 priv_out 完整写回）
        def dk_het(k, model=None):
            b = 10.0 if model == "A100" else 20.0
            return {"min": b, "cut": b * 1.2}
        dk_het._has_model = True
        self._cmp(
            lambda: [{"key": "qh", "project": "pa", "par": 12, "since": T, "run": [], "hosts": ["hf", "hs"],
                      "jobs": [row(f"h{i}", 15.0, vram=20.0, durk=dk_het) for i in range(360)]}],
            lambda: {"hf": self._bl_view(2, model="A100"), "hs": self._bl_view(2, model="3090")},
        )
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pa": "ua", "pb": "ub"}, "pw": {"ua": 2.0, "ub": 1.0}}
        self._cmp(
            lambda: [{"key": "qa", "project": "pa", "par": 8, "since": T, "run": [], "hosts": ["h0", "h1"], "jobs": [row(f"a{i}", 15.0, vram=20.0) for i in range(280)]},
                     {"key": "qb", "project": "pb", "par": 8, "since": T + 1, "run": [], "hosts": ["h0", "h1"], "jobs": [row(f"b{i}", 15.0, vram=20.0) for i in range(280)]}],
            lambda: {"h0": self._bl_view(2), "h1": self._bl_view(2)},
            pol=pol, use={"pa": 12.0, "pb": 0.0}, cuse={"pa": 12.0, "pb": 0.0},
        )
        self._cmp(
            lambda: [{"key": "qp", "project": "pa", "par": 8, "since": T, "run": [], "hosts": ["h0", "h1"],
                      "jobs": [dict(row(f"u{i}", 15.0, vram=20.0), util=60.0) for i in range(300)]}],
            lambda: {"h0": self._bl_view(2), "h1": self._bl_view(2)},
        )
        pv0 = self.m.forecast._pack_priv([{"key": "qp0", "project": "priv0", "par": 4, "since": T, "jobs": [row(f"p_s{i}", 15.0, vram=20.0) for i in range(180)]}])
        pv1 = self.m.forecast._pack_priv([{"key": "qp1", "project": "priv1", "par": 4, "since": T + 1, "jobs": [row(f"q_s{i}", 15.0, vram=20.0) for i in range(180)]}])
        po_ref, po_hyb = {}, {}
        pol_m = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pa": "ua", "priv0": "uc", "priv1": "ud"}, "pw": {}}
        v_fn = lambda: {"h0": dict(self._bl_view(2), priv=pv0), "h1": dict(self._bl_view(2), priv=pv1)}
        l_fn = lambda: [{"key": "qs", "project": "pa", "par": 8, "since": T, "run": [], "hosts": ["h0", "h1"], "jobs": [row(f"s{i}", 15.0, vram=20.0) for i in range(240)]}]
        with mock.patch.object(self.m.forecast, "FLUID_ENABLED", False):
            self.m.backlog_sched(T, l_fn(), v_fn(), pol=pol_m, cuse={}, priv_out=po_ref, priv_host="h0")
        with mock.patch.object(self.m.forecast, "FLUID_ENABLED", True):
            self.m.backlog_sched(T, l_fn(), v_fn(), pol=pol_m, cuse={}, priv_out=po_hyb, priv_host="h0")
        self.assertEqual(len(po_hyb), 180)
        pe_ref, pe_hyb = max(v["t1"] for v in po_ref.values()), max(v["t1"] for v in po_hyb.values())
        self.assertLessEqual(abs(pe_hyb - pe_ref) / max(1.0, pe_ref - T), 0.05)

    def test_fluid_gpar_and_card_cap_until_milestone_handoff(self):
        # gpar_until 与 card_cap_until 解除拐点回切：到点解除限流/吃满后准确提速
        pv = self.m.forecast._pack_priv([{"key": "qp", "project": "priv0", "par": 4, "wpar": 1, "gpar_until": T + 7200.0, "since": T,
                                          "jobs": [row(f"g_s{i}", 15.0, vram=20.0) for i in range(180)]}])
        v_fn = lambda: {"h0": dict(self._bl_view(2), priv=pv, cc={"0": 1, "1": 1}, cu={"0": T + 5400.0, "1": T + 5400.0})}
        l_fn = lambda: [{"key": "qs", "project": "pa", "par": 4, "since": T, "run": [], "hosts": ["h0"], "jobs": [row(f"s{i}", 15.0, vram=20.0) for i in range(200)]}]
        self._cmp(l_fn, v_fn)

    def test_fluid_init_pq_par1_cross_host_vrel_landing_and_unsorted_skip(self):
        # 预审回归：1) 双机 par=1 跨机零超发；2) 着陆 t_jump 触发 V.own vrel 回收并加速 bound_it PS；3) skip_done_lanes 乱序槽位 + init_pq
        views2 = {h: self._bl_view(1) for h in ("h0", "h1")}
        ls2 = [{"key": "qa", "project": "pa", "par": 1, "since": T, "run": [], "hosts": ["h0", "h1"], "jobs": [row(f"a{i}", 17.0, vram=30.0) for i in range(80)]},
               {"key": "qb", "project": "pb", "par": 1, "since": T, "run": [], "hosts": ["h0", "h1"], "jobs": [row(f"b{i}", 13.0, vram=30.0) for i in range(80)]}]
        o2, st2 = self.m.backlog_sched(T, ls2, views2)
        self.assertEqual((len(o2), st2), (160, {}))
        for lk in ("qa", "qb"):
            evs = sorted([(e["t0"], 1) for e in o2 if e["lane"] == lk] + [(e["t1"], -1) for e in o2 if e["lane"] == lk])
            cur = peak = 0
            for _, d in evs:
                cur += d
                peak = max(peak, cur)
            self.assertLessEqual(peak, 1)
        # 2) 着陆 t_jump 触发 V.own vrel 回收并加速跨边界任务
        snap_v = {"cards": [{"i": 0, "uuid": "G0", "total": 48 * 1024.0, "free": 48 * 1024.0, "keep": 0.0, "other": 0.0, "ka": False}],
                  "ngpus": 1, "os": "linux", "room": 128.0, "margin": 8.0, "limit": 128.0, "cpu_cap": 32.0, "cpu_room": 32.0,
                  "jobs": [], "ext": [], "gp": [], "cpu": None, "tags": {}, "holds": {}, "owner": set(), "unacct": set(), "unacct_info": {}, "kept": False, "guest": False, "who": "对方", "cut": None}
        own0 = {"key": "own0", "lane": "own0", "name": "own0", "project": "px", "t0": T, "t1": T + 2000 * 60.0,
                "gpus": ["G0"], "vram": {"G0": 20 * 1024.0}, "ram": 2.0, "cpu": 1.0, "excl": None, "tag": None,
                "hold": False, "cards": 0.4, "util": 60.0, "reclaim": [[T + 805 * 60.0, "vram", 0.0]]}
        v_vr = self.m.shared_room(snap_v, [own0], T, nrun=1, model="A100")
        l_vr = lambda: [{"key": "qvr", "project": "pa", "par": 1, "since": T, "run": [], "hosts": ["h0"],
                         "jobs": [dict(row(f"r{i}", 15.0, vram=25.0), util=60.0) for i in range(120)]}]
        o_r, o_h = self._cmp(l_vr, lambda: {"h0": v_vr}, tol=0.01)
        cross = [e for e in o_h if e["t0"] < T + 805 * 60.0 < e["t1"]]
        self.assertTrue(cross and all((e["t1"] - e["t0"]) / 60.0 < 17.5 for e in cross))
        # 3) skip_done_lanes 乱序槽位 + init_pq
        sl = [(T + 1000.0, 60.0, [{"uuid": "c0", "i": 0}]), (T + 0.0, 60.0, [{"uuid": "c1", "i": 1}])]
        _di, _bi, _sk, em1 = self.m.fluid_emit_host(T + 600.0, {"s": sl}, {"q": ("s", 60.0)}, {"q": 50}, {"q": 1}, skip_done_lanes={"q"})
        self.assertEqual(em1, {"q": 10})
        _di2, _bi2, sk2, em2 = self.m.fluid_emit_host(T + 600.0, {"s": sl}, {"q": ("s", 60.0)}, {"q": 50}, {"q": 1}, skip_done_lanes={"q"}, init_pq={"q": [T + 180.0]})
        self.assertEqual((em2, sk2["q"][2]), ({"q": 7}, T + 180.0))

    def test_backlog_ortho_gpu_cpu_parallel_and_coupled_des_fallback(self):
        # 复审回归（4872810330）：多机 backlog_sched 正交 GPU + 纯 CPU 独立并行（<2% 误差）与紧 CPU/RAM 耦合退回精确 DES
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pg": "ug", "pc": "uc"}, "pw": {}}
        mk_l = lambda n: [
            {"key": "qg", "project": "pg", "par": 8, "since": T, "run": [], "hosts": ["h0", "h1"],
             "jobs": [dict(row(f"g{i}", 10.0, vram=20.0), ram=8.0, cpus=4.0) for i in range(n)]},
            {"key": "qc", "project": "pc", "par": 8, "since": T, "run": [], "hosts": ["h0", "h1"],
             "jobs": [dict(row(f"c{i}", 10.0, vram=0.0), ngpu=0, ram=4.0, cpus=2.0, cards=0.0) for i in range(n)]},
        ]
        mk_v = lambda cpu, mem: {f"h{i}": {"cards": [[c, 48 * 1024.0, 48 * 1024.0, ""] for c in range(2)], "ng": 2,
                                           "cap": cpu, "cpu": cpu, "mem": [mem, 8.0, mem], "tags": {}, "os": "linux", "jobs": [], "nrun": 0}
                                 for i in range(2)}
        o_r1, o_h1 = self._cmp(lambda: mk_l(240), lambda: mk_v(64.0, 256.0), tol=0.02, pol=pol, cuse={})
        self.assertEqual((len(o_r1), len(o_h1)), (480, 480))
        o_r2, o_h2 = self._cmp(lambda: mk_l(140), lambda: mk_v(16.0, 48.0), tol=0.01, pol=pol, cuse={})
        self.assertEqual(max(e["t1"] for e in o_h2 if e["project"] == "pg"),
                         max(e["t1"] for e in o_r2 if e["project"] == "pg"))

    def test_backlog_init_pq_no_over_par_permit_rebalance_and_no_own(self):
        # init_pq 不误弹守 par<=5、permits 整数规整同步重算 raw_h（<=2%）与 own={} 公平份额与流体一致
        views = {f"h{i}": self._bl_view(2) for i in range(2)}
        mk_l = lambda: [
            {"key": "lg", "project": "pg", "par": 3, "since": T, "run": [], "hosts": ["h0", "h1"],
             "jobs": [dict(row(f"g{i}", 10.0, vram=30.0), ram=4.0, cpus=2.0) for i in range(250)]},
            {"key": "lc", "project": "pc", "par": 5, "since": T, "run": [], "hosts": ["h0", "h1"],
             "jobs": [dict(row(f"c{i}", 10.0, vram=0.0), ngpu=0, ram=4.0, cpus=2.0, cards=0.0) for i in range(250)]},
        ]
        pol1 = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {"pg": "ug", "pc": "uc"}, "pw": {}}
        _, o_h = self._cmp(mk_l, lambda: views, tol=0.02, pol=pol1, cuse={})
        for lk, plim in (("lg", 3), ("lc", 5)):
            evs = sorted([(e["t0"], 1) for e in o_h if e["lane"] == lk] + [(e["t1"], -1) for e in o_h if e["lane"] == lk])
            cur = peak = 0
            for _, d in evs:
                cur += d
                peak = max(peak, cur)
            self.assertLessEqual(peak, plim)
        pol_no = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {}, "pw": {}}
        l_no = lambda: [{"key": "q1", "project": "p1", "par": 8, "since": T, "run": [], "hosts": ["h0"], "jobs": [row(f"a{i}", 10.0, vram=30.0) for i in range(200)]},
                        {"key": "q2", "project": "p2", "par": 8, "since": T, "run": [], "hosts": ["h0"], "jobs": [row(f"b{i}", 10.0, vram=30.0) for i in range(200)]}]
        u0 = {"p1": 0.0, "p2": 100.0}
        o_no_d, o_no = self._cmp(l_no, lambda: {"h0": views["h0"]}, tol=0.02, pol=pol_no, use=u0, cuse=u0, horizon=86400 * 5)
        self.assertEqual((len(o_no), len(o_no_d)), (400, 400))
        self.assertEqual(min(e["t0"] for e in o_no if e["project"] == "p2"), min(e["t0"] for e in o_no_d if e["project"] == "p2"))


class EtaP2cFluidPerfTest(UnitBase, MediumTest):
    """Issue #920 P2c 大队列性能回归基准（4 机×12 卡 1600 / 5000 / 10000 任务，MediumTest）。"""

    def _mk_cluster(self, nh, nc, nlanes, per_lane, dur, *, util=None):
        views = {f"h{i}": {"cards": [[c, 48 * 1024.0, 48 * 1024.0, ""] for c in range(nc)], "ng": nc,
                           "cap": 128.0, "cpu": 128.0, "mem": [512.0, 8.0, 512.0], "tags": {}, "os": "linux", "jobs": [], "nrun": 0}
                 for i in range(nh)}
        hs = sorted(views)
        lists = [{"key": f"q{l}", "project": f"p{l}", "par": nc * nh, "since": T + l, "run": [], "hosts": hs,
                  "jobs": [dict(row(f"j{l}_{k}", dur, vram=20.0), **({"util": util} if util else {})) for k in range(per_lane)]}
                 for l in range(nlanes)]
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": {f"p{l}": f"u{l % 4}" for l in range(nlanes)}, "pw": {}}
        return lists, views, pol

    def test_p2c_1600_and_5000_jobs_perf_and_tick_reduction(self):
        # 4 机×12 卡（48 卡）1600 与 5000 任务（8 车道×4 人竞争 + PS util=50）：耗时远低于预算且事件步数缩减 >= 5 倍
        for per_l, max_s in ((200, 4.0), (625, 5.0)):
            lists, views, pol = self._mk_cluster(4, 12, 8, per_l, 15.0, util=50.0)
            ticks = [0]
            orig_ec = self.m.pure.event_clock

            def count_ec(now_c, tk, ev=(), end=None):
                def wrap(tc, push):
                    ticks[0] += 1
                    return tk(tc, push)
                return orig_ec(now_c, wrap, ev, end)

            t0 = time.process_time()
            with mock.patch.object(self.m.pure, "event_clock", count_ec):
                out, st = self.m.backlog_sched(T, lists, views, pol=pol, cuse={})
            dt = time.process_time() - t0
            tot_n = 8 * per_l
            self.assertEqual((len(out), st), (tot_n, {}))
            self.assertLess(dt, max_s, f"P2c {tot_n} 任务耗时超标：{dt:.2f}s")
            # 纯 DES 至少需 tot_n / 96 波次（1600 约 17 波，5000 约 53 波），混合流体应压至 <= 12 步
            if tot_n >= 5000:
                self.assertLessEqual(ticks[0], 12, f"5000 任务事件步数未显著缩减：{ticks[0]}")

    def test_p2c_10000_jobs_homogeneous_sweep_sub_budget(self):
        # 4 机×12 卡（48 卡）10000 任务同质扫参大队列：耗时远低于 FORECAST_BUDGET_S=30s，零卡滞且完工时间准确
        lists, views, pol = self._mk_cluster(4, 12, 4, 2500, 10.0)
        t0 = time.process_time()
        out, st = self.m.backlog_sched(T, lists, views, pol=pol, cuse={})
        dt = time.process_time() - t0
        self.assertEqual((len(out), st), (10000, {}))
        self.assertLess(dt, 5.0, f"P2c 10000 任务耗时过慢：{dt:.2f}s")
        # 48 卡 × 2 并发/卡 = 96 槽位，10000 任务 × 10m / 96 ≈ 1041.7m ≈ 17.36h..17.50h
        span_min = (max(e["t1"] for e in out) - T) / 60.0
        self.assertTrue(1030.0 <= span_min <= 1080.0, span_min)
