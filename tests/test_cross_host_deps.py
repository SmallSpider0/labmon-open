"""跨主机依赖中转 deps_board 协议、看板聚合与端到端场景测试（已迁至 World + 表驱动 + 黄金文件）。

保留三层陈旧判定不删层：
1. 纯函数协议阈值（parse_deps_board）与合并语义（merge_dep_state）；
2. 看板上游聚合、权限隔离、时钟换算、防抖与黄金格式契约（deps_board_v1.json）；
3. 共享盘 ↔ 独立 SSH ↔ 出站 Agent ↔ Colab 推模式端到端推演与放行一致、主备租约门控、3.8 静态守门与 2500 条性能。
"""
from __future__ import annotations

import ast
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.join(ROOT, "tests")
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from labmon import agent as AG  # noqa: E402
from labmon import caps as CP  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import link as LK  # noqa: E402
from labmon import overview as OV  # noqa: E402
from labmon import queuectl as QC  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import waits as WA  # noqa: E402
from labmon.worker import pure as WP  # noqa: E402
from tests import fixtures as FX  # noqa: E402
from tests.golden import assert_golden  # noqa: E402
from tests.scenario import World  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402

T0 = 1_760_000_000.0


class DepsBoardPureTest(SmallTest):
    """纯函数 parse_deps_board 与 merge_dep_state 协议阈值、合并与陈旧 fail-closed 语义。"""

    def test_attempt_pending_and_unknown_block_afterany(self):
        from labmon.worker.deps import DepsMixin

        k = ("demo", "job")
        item = dict(st="pending", host="example", attempt_id="new")
        raw = WP.encode_deps_board({k: item}, [], T0)
        board = WP.parse_deps_board(raw, T0)
        self.assertEqual(board["jobs"][k]["attempt_id"], "new")
        idx = WP.merge_dep_state(None, None, None, [k], [], [], board_jobs=board["jobs"], board_t=T0, local_ts={k: T0+1})
        self.assertEqual(idx[k], "pending")
        worker = DepsMixin()
        worker.hist_since = lambda _: (None, 1)
        worker.hist = [dict(project="demo", name="job", t1=T0, rc="unknown")]
        last = worker.hist_last()
        worker.host, worker.marks = "local", {}
        worker.dep_idx, _, _ = worker._merge_board_deps({k: last[k][0]}, last, {}, [], WP.parse_deps_board(None, T0), [], set(), T0)
        self.assertFalse(worker.dep_met((*k, True)))

    def test_parse_deps_board_fresh_stale_and_expired(self):
        raw = {
            "v": 1,
            "t": T0 - 60,
            "jobs": {
                "pa": {
                    "a": {"s": "d", "h": "srv-a", "t1": T0 - 120},
                    "b": {"s": "p", "h": "srv-a", "e": T0 + 600, "st": T0 - 65, "held": "paused"},
                    "bad": {"s": "unknown"},
                },
            },
            "lanes": [
                {"p": "pa", "h": "srv-a", "jobs": ["b", "c"], "deps": {"c": [["pa", "b"]]}, "par": 1, "held": "paused"},
            ],
        }
        cases = [
            ("fresh", raw, True, False, False, True, 1),
            ("stale", dict(raw, t=T0 - 1200), True, True, False, True, 1),
            ("expired", dict(raw, t=T0 - 90000), True, True, True, False, 0),
            ("none", None, False, False, False, False, 0),
            ("bad_ver", {"v": 99, "t": T0, "jobs": {"pa": {"a": {"s": "d"}}}}, False, False, False, False, 0),
        ]
        for label, payload, valid, stale, expired, has_b, lane_n in cases:
            with self.subTest(case=label):
                p = WP.parse_deps_board(payload, T0)
                self.assertEqual((p["valid"], p["stale"], p["expired"]), (valid, stale, expired))
                self.assertEqual(("pa", "b") in p["jobs"], has_b)
                self.assertEqual(len(p["lanes"]), lane_n)
                if label == "fresh":
                    self.assertAlmostEqual(p["t"], T0 - 60)
                    self.assertEqual(p["jobs"][("pa", "a")]["st"], "done")
                    self.assertEqual(p["jobs"][("pa", "b")]["eta"], T0 + 600)
                    self.assertEqual(p["jobs"][("pa", "b")]["held"], "paused")
                    self.assertNotIn(("pa", "bad"), p["jobs"])
                    self.assertEqual(p["lanes"][0]["jobs"], ["b", "c"])

    def test_merge_dep_state_compat_and_fail_closed(self):
        idx_old = WP.merge_dep_state(
            [("pa", "b_ok")], [("pa", "b_fail")], [("pa", "b_pend")],
            [("pa", "d_ok"), ("pa", "b_fail")], [("pa", "d_fail")], [("pa", "d_pend")],
        )
        self.assertEqual((idx_old[("pa", "b_ok")], idx_old[("pa", "b_fail")], idx_old[("pa", "d_pend")]), ("done", "done", "pending"))

        board_jobs = {
            ("pa", "r_done"): {"st": "done", "host": "srv-a", "t1": T0 - 50},
            ("pa", "r_fail"): {"st": "failed", "host": "srv-a", "t1": T0 - 40},
            ("pa", "r_pend"): {"st": "pending", "host": "colab-1", "eta": T0 + 300, "st_t": T0 - 10},
            ("pa", "rerun_fail"): {"st": "failed", "host": "srv-a", "t1": T0 - 30},
            ("pa", "local_pend"): {"st": "done", "host": "srv-a", "t1": T0 - 1},
            ("pa", "peer_dup"): {"st": "failed", "host": "srv-b", "t1": T0 - 5},
        }
        idx = WP.merge_dep_state(
            None, None, None, [("pa", "rerun_fail")], [], [("pa", "local_pend")],
            board_jobs=board_jobs, board_t=T0 - 10, board_stale=False,
            local_ts={("pa", "rerun_fail"): T0 - 300}, local_marks=set(), self_host="ext-1", peer_hosts={"srv-b"},
        )
        for k, exp in (
            (("pa", "r_done"), "done"), (("pa", "r_fail"), "failed"), (("pa", "r_pend"), "pending"),
            (("pa", "rerun_fail"), "failed"), (("pa", "local_pend"), "pending"),
        ):
            self.assertEqual(idx[k], exp)
        self.assertNotIn(("pa", "peer_dup"), idx)

        idx_s = WP.merge_dep_state(None, None, None, [], [], [], board_jobs=board_jobs, board_t=T0 - 1200, board_stale=True)
        self.assertEqual((idx_s[("pa", "r_done")], idx_s[("pa", "r_fail")], idx_s[("pa", "r_pend")]), ("stale", "failed", "pending"))


class BoardDepsHelpersTest(SmallTest):
    """waits.board_deps_snapshot 拆分后 6 个私有子函数及值域辅助的边界单测（Part of #897 6a）。"""

    def test_dep_homes_skews_and_clock_helpers(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            e_prev = FX.host_entry({"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}, {"t": T0 - 5}, sd=sd, now=T0 - 20, clock=int(T0 - 10))
            e_cur = FX.host_entry({"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}, {"t": T0 - 2}, sd=sd, now=T0, clock=int(T0 + 30))
            e_cur["clock_skew"] = 30.0
            e_ext = FX.host_entry({"id": "ext-1", "ssh": "e@10.0.0.2"}, {"t": T0 - 2}, sd=sd, now=T0, clock=int(T0 - 15))
            eph_recs = [
                {"host_id": "colab-p", "project": "pa", "state": "online", "last_seen": T0},
                {"host_id": "colab-ag", "project": "pa", "mode": "agent", "state": "online", "last_seen": T0},
            ]
            homes, skews, eph_ids = WA._dep_homes_skews(
                [e_cur, e_ext], {"srv-a": e_prev}, eph_recs,
                snap_gen=T0, prev_gen=T0 - 20, t=T0,
                host_homes={"ext-1": ("custom", "ext-1")},
                host_skews={"colab-ag": 12.0, "bad_bool": True},
            )
            self.assertEqual(homes["srv-a"], ("shared", "/shared/labmon"))
            self.assertEqual(homes["ext-1"], ("custom", "ext-1"))
            self.assertEqual(homes["colab-p"], ("ephemeral", "colab-p"))
            self.assertAlmostEqual(skews["srv-a"], 30.0)
            self.assertAlmostEqual(skews["ext-1"], -15.0)
            self.assertAlmostEqual(skews["colab-p"], 0.0)
            self.assertAlmostEqual(skews["colab-ag"], 12.0)
            self.assertNotIn("bad_bool", skews)
            self.assertEqual(eph_ids, {"colab-p"})
            self.assertEqual(WA._dep_home_of(homes, None), ("unknown", ""))
            self.assertEqual(WA._dep_home_of(homes, "miss"), ("unknown", "miss"))
            self.assertIsNone(WA._to_board_ts(True, "srv-a", skews, eph_ids))
            self.assertAlmostEqual(WA._to_board_ts(T0, "srv-a", skews, eph_ids), T0 - 30.0)
            self.assertAlmostEqual(WA._to_board_ts(T0, "colab-p", skews, eph_ids), T0)

    def test_live_worker_todos_and_usage_by_proj(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            todo_a = [{"project": "pa", "root": "/shared/r", "queue": "q.txt", "jobs": ["j1"], "deps": {}}]
            todo_b = [{"project": "pa", "root": "/shared/r", "queue": "q2.txt", "jobs": ["j2"], "deps": {}}]
            e_a = FX.host_entry({"id": "srv-a", "ssh": "a@10.0.0.1"}, {"t": T0 - 5, "caps": [WA.DEPS_ANY_CAP], "todo": todo_a}, sd=sd, now=T0)
            e_b_prev = FX.host_entry({"id": "srv-b", "ssh": "b@10.0.0.2"}, {"t": T0 - 25, "todo": todo_b}, sd=sd, now=T0 - 20)
            e_b_cur = FX.host_entry({"id": "srv-b", "ssh": "b@10.0.0.2"}, None, err="timeout", sd=sd, now=T0)
            e_c_prev = FX.host_entry({"id": "srv-c", "ssh": "c@10.0.0.3"}, {"t": T0 - 25, "todo": todo_b}, sd=sd, now=T0 - 20)
            e_c_cur = FX.host_entry({"id": "srv-c", "ssh": "c@10.0.0.3"}, {"t": T0 - WA.DEP_STALE_S - 60, "todo": todo_b}, sd=sd, now=T0)
            e_ret = FX.host_entry({"id": "srv-ret", "ssh": "r@10.0.0.4"}, {"t": T0 - 5, "todo": todo_a}, sd=sd, now=T0)
            e_stop = FX.host_entry({"id": "srv-stop", "ssh": "s@10.0.0.5"}, {"t": T0 - 5, "todo": todo_a}, sd=sd, now=T0)
            e_stop["stopped"] = True
            homes = {h: ("host", h) for h in ("srv-a", "srv-b", "srv-c", "srv-ret", "srv-stop")}
            live, fresh = WA._live_worker_todos(
                [e_a, e_b_cur, e_c_cur, e_ret, e_stop],
                {"srv-b": e_b_prev, "srv-c": e_c_prev},
                homes, {}, {"srv-ret"}, t=T0, prev_gen=T0 - 20,
            )
            self.assertEqual(set(live), {"srv-a", "srv-b"})
            self.assertTrue(live["srv-a"]["deps_typed"])
            self.assertIn(("pa", "j1"), fresh["srv-a"][1])
            self.assertAlmostEqual(live["srv-b"]["age"], 25.0)
            self.assertNotIn("srv-c", live)

        raw_rows = [
            ("srv-a", {"p": "pa", "n": "j1", "st": "done", "t": T0 + 30.0}),
            ("colab-p", {"project": "pa", "name": "j2", "st": "failed", "t": T0 + 30.0}),
            ("srv-a", {"p": "pa", "st": "done", "t": T0}),
        ]
        with mock.patch.object(WA.DB, "query_usage", return_value=raw_rows) as qmock:
            by_p = WA._usage_by_proj({"pa"}, T0 - 100, {"srv-a": 30.0, "colab-p": 30.0}, {"colab-p"})
        qmock.assert_called_once_with(projects=["pa"], since_t=T0 - 100)
        self.assertAlmostEqual(by_p["pa"]["j1"][0][1]["t"], T0)
        self.assertAlmostEqual(by_p["pa"]["j2"][0][1]["t"], T0 + 30.0)
        self.assertEqual(set(by_p["pa"]), {"j1", "j2"})

    def test_baseline_jobs_boundaries(self):
        psnap = {
            "generated": T0,
            "hosts": [{"id": "srv-a"}, {"id": "srv-ret"}],
            "lanes": [{"id": "l1", "host": "srv-a"}, {"id": "l2", "host": "srv-ret", "returned": True}],
            "jobs": [
                {"id": "retry", "lane": "l1", "status": "queued", "attempt_id": "new"},
                {"id": "uncertain", "lane": "l1", "status": "queued"},
                {"id": "j_hit", "lane": "l1", "status": "queued"},
                {"id": "j_miss", "lane": "l1", "status": "queued"},
                {"id": "j_ret", "lane": "l2", "status": "queued"},
                {"id": "j_done", "lane": "l1", "status": "done", "end_ts": T0 + 20.0},
            ],
        }
        usage = {
            "pa": {
                "retry": [("srv-a", {"st": "done", "t": T0, "attempt_id": "old"})],
                "uncertain": [("srv-a", {"st": "failed", "t": T0}), ("srv-a", {"st": "unknown", "t": T0 + 1})],
                "j_hit": [("srv-a", {"st": "done", "t": T0 - 60.0})],
                "j_miss": [("srv-a", {"st": "done", "t": T0 - 61.0})],
            }
        }
        with mock.patch.object(WA.PJ, "registered", return_value=["pa"]), \
                mock.patch.object(WA.PJ, "out_dir", return_value=Path("/fake/pa")), \
                mock.patch.object(WA, "cached_json", return_value=psnap):
            out = WA._baseline_jobs(
                {"pa"}, usage, {}, {"srv-a": (T0 + 5.0, set())}, [], {}, set(),
                {"srv-a": ("host", "srv-a")}, {"srv-a": 30.0}, set(),
            )
        for name in ("retry", "uncertain"):
            self.assertEqual(out[("pa", name)]["st"], "pending")
        self.assertEqual(out[("pa", "j_hit")]["st"], "done")
        self.assertEqual(out[("pa", "j_miss")]["st"], "pending")
        self.assertNotIn(("pa", "j_ret"), out)
        self.assertAlmostEqual(out[("pa", "j_done")]["t1"], T0 - 10.0)

    def test_overlay_ephemeral_and_worker_todo_boundaries(self):
        homes = {"colab-p": ("ephemeral", "colab-p"), "colab-ag": ("ephemeral", "colab-ag"), "srv-a": ("shared", "/shared/labmon"), "srv-b": ("shared", "/shared/labmon")}
        jobs_out = {
            ("pa", "keep_done"): {"st": "done", "host": "srv-a", "home": homes["srv-a"], "t1": T0 + 6.0, "eta": None, "held": None, "st_t": None, "from_snap": True},
            ("pa", "flip_pend"): {"st": "done", "host": "srv-a", "home": homes["srv-a"], "t1": T0 + 5.0, "eta": None, "held": None, "st_t": None, "from_snap": True},
            ("pa", "other_pend"): {"st": "pending", "host": "srv-a", "home": homes["srv-a"], "t1": None, "eta": None, "held": None, "st_t": None, "from_snap": True},
        }
        eph_recs = [
            {"host_id": "colab-ag", "project": "pa", "mode": "agent", "state": "online", "last_seen": T0, "jobs": [{"id": "ag_j", "status": "running"}]},
            {"host_id": "colab-p", "project": "pa", "state": "online", "last_seen": T0, "jobs": [
                {"id": "keep_done", "status": "running"},
                {"id": "flip_pend", "status": "queued"},
                {"id": "other_pend", "status": "done", "end_ts": T0},
            ]},
        ]
        # 拓扑归属与预测来源不同，从未选版的真实主机快照开始核对。
        shared = dict(project="pa", root="/shared/r", queue="q.txt", shared="pool")
        entries = []
        for hid, age, names, deps in (("srv-a", 5, ["x"], {}), ("srv-b", 15, ["x", "y"], {"y": [["pa", "x"]]})):
            jobs = [dict(name="x", t0=T0, t1=T0 + 300.0)] if deps else []
            st = dict(t=T0 - age, shared_pools=["pool"], caps=[WA.DEPS_ANY_CAP],
                      todo=[dict(shared, jobs=names, deps=deps)], plan=dict(t=T0 - age, lanes=[dict(shared, jobs=jobs)]))
            entries.append(FX.host_entry(dict(id=hid, worker_home=homes[hid][1]), st, now=T0))
        live_worker, _ = WA._live_worker_todos(entries, {}, homes, {}, set(), t=T0)
        live_worker["colab-ag"] = {"age": 2.0, "st_t": T0 - 2.0, "stale": False, "plan_ends": {}, "todo": [],
                                   "home": homes["colab-ag"], "deps_typed": True}
        WA._overlay_ephemeral(jobs_out, eph_recs, live_worker, {"pa"}, {}, homes, t=T0)
        self.assertNotIn(("pa", "ag_j"), jobs_out)
        self.assertEqual((jobs_out[("pa", "keep_done")]["st"], jobs_out[("pa", "flip_pend")]["st"], jobs_out[("pa", "other_pend")]["st"]), ("done", "pending", "pending"))

        lanes = WA._overlay_worker_todo(jobs_out, live_worker, {"pa"}, {})
        self.assertEqual((jobs_out[("pa", "x")]["host"], jobs_out[("pa", "x")]["eta"]), ("srv-a", T0 + 300.0))
        self.assertEqual(len(lanes), 1)
        self.assertEqual((lanes[0]["host"], lanes[0]["jobs"]), ("srv-b", ["x", "y"]))


class BoardDepsSnapshotAndPayloadTest(MediumTest):
    """看板侧 board_deps_snapshot、_deps_board_payload、_to_worker、权限隔离与黄金契约。"""

    def test_shared_mount_lane_keys_across_work_roots(self):
        tmp = FX.isolated(self)
        shared = "/data/shared"
        home = shared + "/sub/labmon"
        lanes = [dict(project=pid, root=root, queue="jobs/q.txt", jobs=["a", "b"], deps={})
                 for pid, root in (("p1", shared + "/alice/projects/p1"), ("p2", shared + "/sub/projects/p2"),
                                   ("p3", "/tmp/p3"), ("p4", "/data/other/p4"))]
        entries = []
        for i, work in enumerate((shared, shared + "/sub", shared)):
            h = CF.host_defaults(dict(id=f"demo-{i}", shared=[shared, "/data/other"], data_root=work,
                                      worker_home=home, standalone=i == 2))
            entry = FX.host_entry(h, {"t": T0 - i, "todo": lanes}, sd=tmp, now=T0, pool_map={})
            entries.append(entry)
            self.assertEqual(CP.host_caps(h, pool_map={}), CP.caps_of_entry(entry))
            for ln in lanes[:2]:
                key = WP.lane_file_key(ln, CP.host_env(h).get("LABMON_SHARED_ROOT", ""))
                expected = (ln["project"], ln["root"] + "/jobs/q.txt")
                self.assertEqual(key, expected if i != 2 else None)
        board = WA.board_deps_snapshot({"generated": T0, "hosts": entries}, ephemeral_recs=[], t=T0)
        for ln in lanes:
            hosts = sorted(row["host"] for row in board["lanes"] if row["project"] == ln["project"])
            self.assertEqual(hosts, ["demo-0", "demo-1", "demo-2"] if ln["project"] == "p3" else ["demo-0", "demo-2"])

    def test_colab_ephemeral_deps_cross_host_upstream_only(self):
        """Colab 推模式临时实例不可作为 deps_cross_host 下游且给出中文“上游”原因（其余 10 档案等价由 test_caps 守住）。"""
        w = World(self, fixed_t=T0)
        w.project("pa", owner="alice")
        w.ephemeral("colab-1", "pa", [{"id": "pre", "status": "running"}])
        ehs, _ = EP.overview_hosts([{"id": "pa", "owner": "alice"}], {}, {}, w.now)
        self.assertEqual(len(ehs), 1)
        ok_col, why_col = CP.supports(CP.caps_of_entry(ehs[0]), "deps_cross_host")
        self.assertFalse(ok_col)
        self.assertIn("上游", why_col)

    def test_deps_board_v1_wire_golden(self):
        """deps_board v:1 线上格式黄金文件契约（done/failed/pending+held+eta 与 lanes+da:1）。"""
        w = World(self, fixed_t=T0)
        a = w.host("srv-a").shared()
        e = w.host("ext-1").standalone()
        w.project("pa", owner="alice")
        qa = w.queue("pa", "qa", [
            "# labmon: par=2",
            "ok_up|echo ok   # gpus=0",
            "bad_up|echo fail   # gpus=0",
            "mid_any|echo ok   # gpus=0 afterany=bad_up",
            "pend_up|echo ok   # gpus=0 after=mid_any",
        ], on=a).done("ok_up").failed("bad_up").paused()
        qe = w.queue("pa", "qe", ["train|echo ok   # gpus=0 after=pend_up"], on=e)
        w.sync_status(a, queues=[qa], plan_lanes=[{
            "project": "pa", "root": str(qa.root), "queue": qa.jobs,
            "jobs": [{"name": "pend_up", "t0": T0, "t1": T0 + 600}],
        }])
        w.sync_status(e, queues=[qe])
        _, sent = w.board_round(extra_usage=[
            {"host": "srv-a", "project": "pa", "name": "ok_up", "rc": "0", "t0": T0 - 200, "t1": T0 - 120, "kind": "queue", "min": 1.3},
            {"host": "srv-a", "project": "pa", "name": "bad_up", "rc": "1", "t0": T0 - 100, "t1": T0 - 60, "kind": "queue", "min": 0.7},
        ])
        assert_golden(self, "deps_board_v1.json", sent["ext-1"])

    def test_board_deps_snapshot_transient_error_and_queuectl_reuse(self):
        """单轮 SSH 瞬断沿用 prev_snap todo 不退回旧 done；queuectl._dep_status_context 复用同源快照。"""
        w = World(self, fixed_t=T0)
        h_srv = {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}
        w.usage("srv-a", [{"host": "srv-a", "project": "pa", "name": "step1", "rc": "0", "t0": T0 - 7200, "t1": T0 - 3600, "kind": "queue", "min": 60.0}])
        prev_st = {
            "t": T0 - 35,
            "todo": [{"project": "pa", "root": "/r", "queue": "q.txt", "jobs": ["step1"], "deps": {}}],
            "plan": {"lanes": [{"project": "pa", "jobs": [{"name": "step1", "t0": T0 - 40, "t1": T0 + 600}]}]},
        }
        prev_snap = {"generated": T0 - 30, "hosts": [FX.host_entry(h_srv, prev_st, now=T0 - 30)]}
        cur_snap = {"generated": T0, "hosts": [FX.host_entry(h_srv, None, err="ssh timeout", now=T0)]}
        homes = {"srv-a": CP.host_caps(h_srv).home}

        bd = WA.board_deps_snapshot(cur_snap, prev_snap=prev_snap, ephemeral_recs=[], t=T0, since_t=T0 - OV.USAGE_KEEP_S, host_homes=homes)
        self.assertEqual((bd["jobs"][("pa", "step1")]["st"], bd["jobs"][("pa", "step1")]["host"]), ("pending", "srv-a"))
        self.assertIsNone(bd["jobs"][("pa", "step1")]["st_t"])
        self.assertIsNone(bd["jobs"][("pa", "step1")]["eta"])

        bd_s = WA.board_deps_snapshot(cur_snap, prev_snap=prev_snap, ephemeral_recs=[], t=T0 + 240, since_t=T0 - OV.USAGE_KEEP_S, host_homes=homes)
        self.assertEqual(bd_s["jobs"][("pa", "step1")]["st"], "pending")
        self.assertIsNotNone(bd_s["jobs"][("pa", "step1")]["st_t"])

        ctx = QC._dep_status_context({"host": "srv-a", "project": "pa", "root": "/r", "jobs": "q.txt"}, prev_snap)
        self.assertIn(["pa", "step1"], ctx["board_pending"])
        self.assertNotIn(["pa", "step1"], ctx["board_done"])

    def test_pure_single_shared_cluster_emits_no_deps_board(self):
        """纯单共享盘集群无外部主机/Colab 时 _deps_board_payload 返回 None，零写盘零开销。"""
        World(self, fixed_t=T0)
        h1 = {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}
        h2 = {"id": "srv-b", "ssh": "b@10.0.0.2", "worker_home": "/shared/labmon"}
        snap = {
            "t": T0,
            "hosts": [
                FX.host_entry(h1, {"t": T0 - 5, "todo": [{"project": "pa", "jobs": ["j1"], "deps": {}}]}, now=T0),
                FX.host_entry(h2, {"t": T0 - 5, "todo": [{"project": "pa", "jobs": ["j2"], "deps": {"j2": [["pa", "j1"]]}}]}, now=T0),
            ],
        }
        bd = WA.board_deps_snapshot(snap, t=T0, since_t=T0 - OV.USAGE_KEEP_S, host_homes={h["id"]: CP.host_caps(h).home for h in (h1, h2)})
        projects = [{"id": "pa", "owner": "alice"}]
        self.assertIsNone(OV._deps_board_payload(h1, bd, projects, T0, snap))
        self.assertIsNone(OV._deps_board_payload(h2, bd, projects, T0, snap))

    def test_permission_isolation_revoke_zero_jitter_and_skew(self):
        """多用户权限隔离、撤回清盘、时钟整分钟换算、5 分钟刷新桶防抖。"""
        w = World(self, fixed_t=T0 + 100.0)
        now = w.now
        h_srv = {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}
        h_priv = {"id": "priv-bob", "transport": "agent", "standalone": True, "owner": "bob", "users": ["bob"], "data_root": "/w"}
        for name, role in (("boss", "admin"), ("alice", "user"), ("bob", "user"), ("carol", "user")):
            FX.add_account(name, role=role)
        projects = [w.project("p_alice", owner="alice"), w.project("p_bob", owner="bob")]
        w.usage("srv-a", [
            {"host": "srv-a", "project": "p_alice", "name": "secret_job", "rc": "0", "t0": now - 200, "t1": now - 100, "kind": "queue", "min": 1.5},
            {"host": "srv-a", "project": "p_bob", "name": "bob_prep", "rc": "0", "t0": now - 200, "t1": now - 100, "kind": "queue", "min": 1.5},
        ])
        snap = {
            "t": now,
            "hosts": [
                FX.host_entry(h_srv, {"t": now - 5, "todo": []}, now=now),
                FX.host_entry(h_priv, {
                    "t": now - 5,
                    "todo": [{"project": "p_bob", "jobs": ["bob_train"], "deps": {"bob_train": [["p_bob", "bob_prep"]]}}],
                    "queues": [{"project": "p_bob", "root": "/w/projects/p_bob", "jobs": "q.txt"}],
                }, now=now),
            ],
        }
        bd = WA.board_deps_snapshot(snap, t=now, since_t=now - OV.USAGE_KEEP_S, host_homes={h["id"]: CP.host_caps(h).home for h in (h_srv, h_priv)})

        p1 = OV._deps_board_payload(h_priv, bd, projects, now, snap)
        self.assertIsNotNone(p1)
        self.assertIn("bob_prep", p1["jobs"].get("p_bob", {}))
        self.assertNotIn("p_alice", p1["jobs"])

        OV._CLOCK["priv-bob"] = 18.0
        self.assertEqual(OV._sig(p1), OV._sig(OV._deps_board_payload(h_priv, bd, projects, now + 10, snap)))
        self.assertNotEqual(OV._sig(p1), OV._sig(OV._deps_board_payload(h_priv, bd, projects, now + 310, snap)))

        OV._CLOCK["priv-bob"] = 125.0
        p_skew = OV._deps_board_payload(h_priv, bd, projects, now, snap)
        self.assertAlmostEqual(p_skew["t"] - p1["t"], 120.0, delta=0.1)
        self.assertAlmostEqual(p_skew["jobs"]["p_bob"]["bob_prep"]["t1"] - p1["jobs"]["p_bob"]["bob_prep"]["t1"], 120.0, delta=0.1)

        OV._CLOCK.pop("priv-bob", None)
        OV._SENT[("priv-bob", "deps_board.json")] = OV._sig(p1)
        p_empty = OV._deps_board_payload(dict(h_priv, owner="carol", users=["carol"]), bd, projects, now, snap)
        self.assertEqual((p_empty["jobs"], p_empty["lanes"]), ({}, []))

    def test_to_worker_emits_deps_board_and_dedups_via_sent_cache(self):
        """真实 overview._to_worker 输出 deps_board.json 到目标机 put，5 分钟同桶去重，跨桶刷新。"""
        w = World(self, fixed_t=T0 + 100.0)
        now = w.now
        h_srv = {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}
        h_ext = {"id": "ext-1", "ssh": "e@10.0.0.2", "standalone": True, "data_root": "/w"}
        projects = [w.project("pa", owner="alice")]
        w.usage("srv-a", [{"host": "srv-a", "project": "pa", "name": "prep", "rc": "0", "t0": now - 200, "t1": now - 100, "kind": "queue", "min": 1.5}])
        snap = {
            "generated": now,
            "hosts": [
                FX.host_entry(h_srv, {"t": now - 5, "todo": []}, now=now),
                FX.host_entry(h_ext, {
                    "t": now - 5,
                    "todo": [{"project": "pa", "jobs": ["train"], "deps": {"train": [["pa", "prep"]]}}],
                    "queues": [{"project": "pa", "root": "/w/projects/pa", "jobs": "q.txt"}],
                }, now=now),
            ],
        }
        bd = WA.board_deps_snapshot(snap, t=now, since_t=now - OV.USAGE_KEEP_S, host_homes={h["id"]: CP.host_caps(h).home for h in (h_srv, h_ext)})
        with mock.patch.object(OV, "user_hosts", return_value=[h_srv, h_ext]):
            put1 = OV._to_worker(projects, now, {}, snap, board_deps=bd)[1](h_ext)
            sig1 = OV._sig(put1["deps_board.json"])
            OV._SENT[("ext-1", "deps_board.json")] = sig1
            put2 = OV._to_worker(projects, now + 30, {}, snap, board_deps=bd)[1](h_ext)
            put3 = OV._to_worker(projects, now + 310, {}, snap, board_deps=bd)[1](h_ext)
        self.assertIn("prep", put1["deps_board.json"]["jobs"]["pa"])
        self.assertEqual(OV._sig(put2["deps_board.json"]), sig1)
        self.assertNotEqual(OV._sig(put3["deps_board.json"]), sig1)

    def test_to_worker_preserves_pending_across_multi_round_ssh_timeout_and_hides_dep_last(self):
        """上游重跑期间连续 SSH 超时，实际 _to_worker 不退回历史 done，且 dep_last/clock_skew 不泄露至 HTTP 视图。"""
        w = World(self, fixed_t=T0)
        h_srv = {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}
        h_ext = {"id": "ext-1", "ssh": "e@10.0.0.2", "standalone": True, "data_root": "/w"}
        projects = [w.project("pa", owner="alice")]
        w.usage("srv-a", [{"host": "srv-a", "project": "pa", "name": "step1", "rc": "0", "t0": T0 - 7200, "t1": T0 - 3600, "kind": "queue", "min": 60.0}])
        e_ok = FX.host_entry(h_srv, {"t": T0 - 5, "todo": [{"project": "pa", "root": "/r", "queue": "q.txt", "jobs": ["step1"], "deps": {}}], "plan": {}}, now=T0, clock=int(T0))
        e_ext = FX.host_entry(h_ext, {
            "t": T0 - 5,
            "todo": [{"project": "pa", "jobs": ["downstream"], "deps": {"downstream": [["pa", "step1"]]}}],
            "queues": [{"project": "pa", "root": "/w/projects/pa", "jobs": "q.txt"}],
        }, now=T0)
        e_to1 = FX.host_entry(h_srv, None, err="ssh timeout", prev=e_ok, now=T0 + 30)
        e_to2 = FX.host_entry(h_srv, None, err="ssh timeout", prev=e_to1, now=T0 + 60)
        self.assertIsNone(e_to1["status"])
        self.assertIsNone(e_to2["status"])
        for idx_r, ent_srv in enumerate((e_to1, e_to2), start=1):
            snap_r = {"generated": T0 + 30 * idx_r, "hosts": [ent_srv, e_ext]}
            with mock.patch.object(OV, "user_hosts", return_value=[h_srv, h_ext]):
                put = OV._to_worker(projects, T0 + 30 * idx_r, {}, snap_r)[1](h_ext)
            self.assertEqual(put["deps_board.json"]["jobs"]["pa"]["step1"]["s"], "p", f"第 {idx_r} 轮超时误退回 done")
        for adm in (False, True):
            cleaned = U._clean_host(e_to1, own=set(), admin=adm)
            self.assertNotIn("dep_last", cleaned)
            self.assertNotIn("clock_skew", cleaned)

    def test_clock_skew_ahead_normalizes_usage_vs_todo_and_converts_once(self):
        """上游主机时钟快于看板 120s 时，旧 usage 不盖过当前重跑 todo，且下发目标机只换算一次时钟。"""
        w = World(self, fixed_t=T0)
        h_srv = {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}
        h_ext = {"id": "ext-1", "ssh": "e@10.0.0.2", "standalone": True, "data_root": "/w"}
        projects = [w.project("pa", owner="alice")]
        e_srv = FX.host_entry(
            h_srv, {"t": T0 + 115, "todo": [{"project": "pa", "root": "/r", "queue": "q.txt", "jobs": ["step1"], "deps": {}}], "plan": {}},
            now=T0, clock=int(T0 + 120),
            usage=[{"host": "srv-a", "project": "pa", "name": "step1", "rc": "0", "t0": T0 + 30, "t1": T0 + 60, "kind": "queue", "min": 0.5}],
        )
        e_ext = FX.host_entry(h_ext, {
            "t": T0 + 175,
            "todo": [{"project": "pa", "jobs": ["downstream"], "deps": {"downstream": [["pa", "step1"]]}}],
            "queues": [{"project": "pa", "root": "/w/projects/pa", "jobs": "q.txt"}],
        }, now=T0, clock=int(T0 + 180))
        with mock.patch.object(OV, "user_hosts", return_value=[h_srv, h_ext]):
            put1 = OV._to_worker(projects, T0, {}, {"generated": T0, "hosts": [e_srv, e_ext]})[1](h_ext)
        self.assertEqual(put1["deps_board.json"]["jobs"]["pa"]["step1"]["s"], "p")

        e_srv2 = FX.host_entry(
            h_srv, {"t": T0 + 118, "todo": [], "plan": {}}, now=T0, clock=int(T0 + 120),
            usage=[{"host": "srv-a", "project": "pa", "name": "step1", "rc": "0", "t0": T0 + 90, "t1": T0 + 110, "kind": "queue", "min": 0.3}],
        )
        with mock.patch.object(OV, "user_hosts", return_value=[h_srv, h_ext]):
            put2 = OV._to_worker(projects, T0, {}, {"generated": T0, "hosts": [e_srv2, e_ext]})[1](h_ext)
        item = put2["deps_board.json"]["jobs"]["pa"]["step1"]
        self.assertEqual(item["s"], "d")
        self.assertAlmostEqual(item["t1"], round((T0 - 10) + 180), delta=1.5)


class CrossHostDepsEndToEndTest(MediumTest):
    """多形态端到端跨主机 after=/afterany=、Colab 上游、成环检测、陈旧 fail-closed 与 fit_deps。"""

    def test_shared_and_standalone_bidirectional_after_eta_and_pause(self):
        """共享盘 srv-a ↔ 独立 SSH ext-1 双向 after=：暂停透传、ETA 推演、完赛放行与反向依赖。"""
        w = World(self, fixed_t=T0)
        a = w.host("srv-a").shared()
        e = w.host("ext-1").standalone()
        qa = w.queue("pa", "qa", ["prep|echo ok   # gpus=0 est_min=10", "eval|echo ok   # gpus=0 after=train"], on=a).paused()
        qe = w.queue("pa", "qe", ["train|echo ok   # gpus=0 est_min=20 after=prep"], on=e)

        w.sync_status(a, queues=[qa])
        w.sync_status(e, queues=[qe])
        snap1, sent1 = w.board_round()
        self.assertIn("deps1", a.m.CAPS)
        self.assertEqual(sent1["ext-1"]["jobs"]["pa"]["prep"]["held"], "paused")
        b_e1 = w.blocks(e, queues=[qe])
        self.assertEqual(b_e1["train"][0], "wait")
        self.assertIn("暂停中", b_e1["train"][1])

        qa.unpause()
        w.advance(30)
        prep_eta = w.now + 600
        w.sync_status(a, queues=[qa], plan_lanes=[{"project": "pa", "root": str(qa.root), "queue": qa.jobs, "jobs": [{"name": "prep", "t0": w.now, "t1": prep_eta}]}])
        snap2, _ = w.board_round(prev_snap=snap1)
        b_e2 = w.blocks(e, queues=[qe])
        self.assertEqual(b_e2["train"][0], "wait")
        self.assertIn("预计", b_e2["train"][1])
        self.assertGreaterEqual(w.plan(e)[("pa", "train")]["t0"], prep_eta - 60)

        w.advance(610)
        qa.done("prep")
        w.sync_status(a, queues=[qa])
        snap3, _ = w.board_round(prev_snap=snap2, extra_usage=[{"host": "srv-a", "project": "pa", "name": "prep", "rc": "0", "t0": w.now - 600, "t1": w.now - 5, "kind": "queue", "min": 10.0}])
        self.assertIsNone(w.blocks(e, queues=[qe])["train"])
        self.assertEqual(w.blocks(a, queues=[qa])["eval"][0], "wait")

        w.advance(300)
        qe.done("train")
        w.sync_status(e, queues=[qe])
        w.board_round(prev_snap=snap3, extra_usage=[{"host": "ext-1", "project": "pa", "name": "train", "rc": "0", "t0": w.now - 250, "t1": w.now - 5, "kind": "queue", "min": 4.0}])
        self.assertIsNone(w.blocks(a, queues=[qa])["eval"])

    def test_agent_link_delivery_failed_retry_afterany_and_colab_upstream(self):
        """出站 Agent 下发（真实 AgentLink.put + agent.sync）、上游失败/重跑/afterany= 与 Colab 推模式上游。"""
        w = World(self, fixed_t=T0)
        e = w.host("ext-1").standalone()
        g = w.host("ag-1").standalone(transport="agent")
        w.project("pa", owner="alice")
        qe = w.queue("pa", "qe", ["bad_prep|false   # gpus=0"], on=e).failed("bad_prep")
        qg = [
            w.queue("pa", "qg1", ["use_ok|echo ok   # gpus=0 after=bad_prep"], on=g),
            w.queue("pa", "qg2", ["use_any|echo ok   # gpus=0 afterany=bad_prep"], on=g),
            w.queue("pa", "qg3", ["use_col|echo ok   # gpus=0 after=colab_pre"], on=g),
        ]
        w.ephemeral("colab-1", "pa", [{"id": "colab_pre", "status": "running", "est_min": 15}])
        w.sync_status(e, queues=[qe])
        w.sync_status(g, queues=qg)
        snap, sent = w.board_round(deliver=False, extra_usage=[{"host": "ext-1", "project": "pa", "name": "bad_prep", "rc": "1", "t0": w.now - 100, "t1": w.now - 10, "kind": "queue", "min": 1.5}])

        w.hosts_toml.write_text(f'[[hosts]]\nid = "ag-1"\ntransport = "agent"\nstandalone = true\ndata_root = "{g.data_dir.as_posix()}"\n', encoding="utf-8")
        ag_link = LK.link_for(g.cfg)
        self.assertIsInstance(ag_link, LK.AgentLink)
        ag_link.put({"deps_board.json": sent["ag-1"]}, now=False)
        resp, _, _ = AG.sync("ag-1", {"status": g.status_dict()}, t=w.now)
        self.assertIn("deps_board.json", resp["put"])
        FX.touch_changed(Path(g.worker.p.deps_board), json.dumps(resp["put"]["deps_board.json"], ensure_ascii=False))

        b1 = w.blocks(g, queues=qg)
        self.assertEqual((b1["use_ok"][0], b1["use_any"], b1["use_col"][0]), ("failed", None, "wait"))

        w.advance(60)
        w.ephemeral("colab-1", "pa", [{"id": "colab_pre", "status": "failed", "rc": 1, "end_ts": w.now - 2}])
        w.board_round(prev_snap=snap)
        self.assertEqual(w.blocks(g, queues=[qg[2]])["use_col"][0], "failed")

        w.advance(60)
        w.ephemeral("colab-1", "pa", [{"id": "colab_pre", "status": "done", "rc": 0, "end_ts": w.now - 2}])
        qe.clear_mark("bad_prep", "failed")
        w.sync_status(e, queues=[qe])
        w.board_round(prev_snap=snap)
        b3 = w.blocks(g, queues=[qg[0], qg[2]])
        self.assertEqual((b3["use_ok"][0], b3["use_col"]), ("wait", None))

    def test_cross_project_cross_host_cycle_detection(self):
        """跨项目跨主机成环（ext-1 pa/A 等 pb/B，srv-a pb/B 等 pa/A）经 deps_board.lanes 双方判 cycle。"""
        w = World(self, fixed_t=T0)
        a = w.host("srv-a").shared()
        e = w.host("ext-1").standalone()
        qa = w.queue("pb", "qb", ["B|echo ok   # gpus=0 after=pa/A"], on=a)
        qe = w.queue("pa", "qa", ["A|echo ok   # gpus=0 after=pb/B"], on=e)
        w.sync_status(a, queues=[qa])
        w.sync_status(e, queues=[qe])
        w.board_round()
        self.assertEqual(w.blocks(a, queues=[qa])["B"][0], "cycle")
        self.assertEqual(w.blocks(e, queues=[qe])["A"][0], "cycle")

    def test_stale_deps_board_fail_closed_forecast_consistency_and_local_unaffected(self):
        """看板失联超 900s：陈旧 done/afterany 拒放行且与 forecast 一致；本机不受影响；恢复后立放；缺文件宽限 wait。"""
        w = World(self, fixed_t=T0)
        e = w.host("ext-1").standalone()
        qs = [
            w.queue("pa", "q1", ["w_done|echo ok   # gpus=0 after=r_done"], on=e),
            w.queue("pa", "q2", ["w_fail|echo ok   # gpus=0 after=r_fail"], on=e),
            w.queue("pa", "q3", ["w_any|echo ok   # gpus=0 afterany=r_fail"], on=e),
            w.queue("pa", "q4", ["w_pend|echo ok   # gpus=0 after=r_pend"], on=e),
            w.queue("pa", "q5", ["loc_a|echo ok   # gpus=0", "loc_b|echo ok   # gpus=0 after=loc_a"], on=e).done("loc_a"),
        ]
        stale_board = {
            "v": 1, "t": T0 - 1200, "r": int((T0 - 1200) // 300),
            "jobs": {"pa": {
                "r_done": {"s": "d", "h": "srv-a", "t1": T0 - 1500},
                "r_fail": {"s": "f", "h": "srv-a", "t1": T0 - 1500},
                "r_pend": {"s": "p", "h": "srv-a", "e": T0 + 300, "st": T0 - 1210},
            }},
            "lanes": [],
        }
        FX.touch_changed(Path(e.worker.p.deps_board), json.dumps(stale_board))
        blocks = w.blocks(e, queues=qs)
        for nm, kind, sub in (("w_done", "wait", "未更新"), ("w_fail", "failed", ""), ("w_any", "wait", "未更新"), ("w_pend", "wait", "未更新")):
            with self.subTest(stale_job=nm):
                self.assertEqual(blocks[nm][0], kind)
                if sub:
                    self.assertIn(sub, blocks[nm][1])
        self.assertIsNone((w.plan(e).get(("pa", "w_any")) or {}).get("t0"))
        self.assertIsNone(blocks["loc_b"])

        FX.touch_changed(Path(e.worker.p.deps_board), json.dumps(dict(stale_board, t=T0 - 5, r=int(T0 // 300))))
        blocks_ok = w.blocks(e, queues=[qs[0], qs[2]])
        self.assertEqual((blocks_ok["w_done"], blocks_ok["w_any"]), (None, None))

        os.remove(e.worker.p.deps_board)
        e.worker.dep_miss.clear()
        self.assertEqual(w.blocks(e, queues=[qs[0]])["w_done"][0], "wait")

    def test_stale_external_failed_overriding_local_done_blocks_afterany_and_forecast(self):
        """本地历史旧 done 被陈旧外部更新 failed 覆盖后，afterany= 与 forecast 同样拒放行。"""
        w = World(self, fixed_t=T0)
        e = w.host("ext-1").standalone()
        w.usage(e, [{
            "host": "ext-1", "project": "pa", "name": "up", "rc": "0", "kind": "queue",
            "t0": T0 - 4000, "t1": T0 - 3600, "min": 6.0, "gpus": [],
            "root": str(e.data_dir / "projects/pa/old"), "queue": "q.txt",
        }], sqlite=False, jsonl=True)
        qs = [
            w.queue("pa", "q_ok", ["w_ok|echo ok   # gpus=0 after=up"], on=e),
            w.queue("pa", "q_any", ["w_any|echo ok   # gpus=0 afterany=up"], on=e),
        ]
        FX.touch_changed(Path(e.worker.p.deps_board), json.dumps({
            "v": 1, "t": T0 - 1200, "r": int((T0 - 1200) // 300),
            "jobs": {"pa": {"up": {"s": "f", "h": "srv-a", "t1": T0 - 1500}}}, "lanes": [],
        }))
        blocks = w.blocks(e, queues=qs)
        self.assertEqual(e.worker.dep_idx.get(("pa", "up")), "failed")
        self.assertIn(("pa", "up"), e.worker.dep_board_stale)
        self.assertEqual((blocks["w_ok"][0], blocks["w_any"][0]), ("failed", "wait"))
        self.assertIn("未更新", blocks["w_any"][1])
        self.assertIsNone((w.plan(e).get(("pa", "w_any")) or {}).get("t0"))

    def test_upstream_only_host_populates_dep_board_lanes_and_dep_waiters_cross_project(self):
        """本机仅含无依赖上游任务时，dep_state 不提前清空 dep_board_lanes，dep_waiters 识别同/跨项目等待者。"""
        w = World(self, fixed_t=T0)
        a = w.host("srv-a").shared()
        e = w.host("ext-1").standalone()
        qe = w.queue("pa", "qe", ["up|echo ok   # gpus=0 est_min=10"], on=e)
        qa1 = w.queue("pa", "qa1", ["down_same|echo ok   # gpus=0 after=up"], on=a)
        qa2 = w.queue("pb", "qa2", ["down_other|echo ok   # gpus=0 after=pa/up"], on=a)
        w.sync_status(e, queues=[qe])
        w.sync_status(a, queues=[qa1, qa2])
        _, sent = w.board_round()
        self.assertEqual({ln["p"] for ln in sent["ext-1"]["lanes"]}, {"pa", "pb"})
        e.worker.qlists[qe.q["key"]] = (None, [(n, e.m.hints(c)) for n, c in e.m.list_jobs(qe.q)])
        e.worker.dep_state([qe.q], w.now)
        self.assertTrue(e.worker.dep_board_lanes)
        waiters = e.worker.dep_waiters()
        self.assertIn(("pa", "down_same"), waiters[("pa", "up")])
        self.assertIn(("pb", "down_other"), waiters[("pa", "up")])

    def test_fit_deps_consumes_deps_board(self):
        """fit_deps 能通过 w.p.deps_board 正确识别跨主机前置满足与等待。"""
        w = World(self, fixed_t=T0)
        e = w.host("ext-1").standalone()
        qf = w.queue("pa", "qf", ["go|echo ok   # gpus=0 after=r_done", "hold|echo ok   # gpus=0 after=r_pend"], on=e)
        FX.touch_changed(Path(e.worker.p.deps_board), json.dumps({
            "v": 1, "t": T0 - 5, "r": int(T0 // 300),
            "jobs": {"pa": {"r_done": {"s": "d", "h": "srv-a", "t1": T0 - 60}, "r_pend": {"s": "p", "h": "srv-a", "e": T0 + 600}}},
            "lanes": [],
        }))
        rows = e.m.list_jobs(qf.q)
        fw = e.m.fit_deps(e.worker.p, qf.q, rows, [], T0)
        self.assertIsNone(fw.dep_block(e.m.queue_req(qf.q, e.m.job_of(rows[0][0], rows[0][1])), T0))
        blk = fw.dep_block(e.m.queue_req(qf.q, e.m.job_of(rows[1][0], rows[1][1])), T0)
        self.assertEqual(blk[0], "wait")


class DepsLeaseGateTest(SmallTest):
    """主备租约门控：备用看板严禁经 SSHLink.put / AgentLink.put 写远端文件。"""

    def test_standby_blocks_ssh_and_agent_link_put(self):
        FX.isolated(self, primary=False)
        for cfg in (
            {"id": "ext-1", "ssh": "u@10.0.0.2", "standalone": True, "data_root": "/w"},
            {"id": "ag-1", "transport": "agent", "standalone": True, "data_root": "/w"},
        ):
            with self.subTest(host=cfg["id"]), self.assertRaises(CF.ConfigError):
                LK.link_for(cfg).put({"deps_board.json": {"v": 1, "t": 1, "jobs": {}}})


class WorkerPy38AndPerfTest(MediumTest):
    """Worker Python 3.8 语法/纯标准库静态守门，以及 2500 条跨主机任务性能回归。"""

    def test_worker_python38_compatibility_and_no_labmon_imports(self):
        worker_dir = Path(ROOT) / "labmon" / "worker"
        for fp in sorted(worker_dir.rglob("*.py")) + [Path(ROOT) / "labmon" / "labmon_worker.py"]:
            tree = ast.parse(fp.read_text(encoding="utf-8"), filename=str(fp))
            for node in ast.walk(tree):
                if hasattr(ast, "Match") and isinstance(node, ast.Match):
                    self.fail(f"{fp.name} 使用了 Python 3.10+ match 语法")
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    anns = [a.annotation for a in node.args.args + node.args.kwonlyargs if a.annotation]
                    if node.returns:
                        anns.append(node.returns)
                    for ann in anns:
                        if any(isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr) for sub in ast.walk(ann)):
                            self.fail(f"{fp.name}:{node.lineno} 注解含 Python 3.10+ 联合类型 '|'")
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith("labmon"), f"{fp.name} 导入了 {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").startswith("labmon"):
                    self.fail(f"{fp.name} 导入了 {node.module}")

    def test_perf_and_cap_with_2500_cross_host_jobs(self):
        """2500 条跨主机任务 + 50 条活跃车道下聚合、裁剪与 worker 消费高效且严守 DEPS_BOARD_MAX 封顶。"""
        w = World(self, fixed_t=T0)
        a = w.host("srv-a").shared()
        e = w.host("ext-1").standalone()
        w.usage("srv-a", [
            {"host": "srv-a", "project": "pa", "name": f"job_{i}", "rc": "0" if i % 7 else "1",
             "t0": T0 - 5000 + i, "t1": T0 - 4000 + i, "kind": "queue", "min": 1.0}
            for i in range(2500)
        ])
        todo_a = [{"project": "pa", "root": f"/r/{k}", "queue": "q.txt", "jobs": [f"live_{k}_{j}" for j in range(4)], "deps": {}} for k in range(50)]
        a.write_status(age=5.0, todo=todo_a, plan={})
        qw = w.queue("pa", "qw", ["wait_end|echo ok   # gpus=0 after=job_2499"], on=e)
        e.write_status(age=5.0, todo=[{"project": "pa", "jobs": ["wait_end"], "deps": {"wait_end": [["pa", "job_2499"]]}}],
                       queues=[{"project": "pa", "root": str(qw.root), "jobs": qw.jobs}])

        snap = w.snapshot()
        homes = {h.id: CP.host_caps(h.cfg).home for h in (a, e)}
        t0 = time.process_time()
        bd = WA.board_deps_snapshot(snap, t=T0, since_t=T0 - OV.USAGE_KEEP_S, host_homes=homes)
        t1 = time.process_time()
        payload = OV._deps_board_payload(e.cfg, bd, [{"id": "pa", "owner": "alice"}], T0, snap)
        t2 = time.process_time()

        self.assertIsNotNone(payload)
        self.assertLessEqual(sum(len(v) for v in payload["jobs"].values()), WP.DEPS_BOARD_MAX)
        self.assertIn("live_0_0", payload["jobs"].get("pa", {}))
        self.assertIn("job_2499", payload["jobs"].get("pa", {}))

        e.worker.qlists[qw.q["key"]] = (None, [(n, e.m.hints(c)) for n, c in e.m.list_jobs(qw.q)])
        FX.touch_changed(Path(e.worker.p.deps_board), json.dumps(payload))
        t3 = time.process_time()
        e.worker.dep_state([qw.q], T0)
        t4 = time.process_time()

        self.assertEqual((e.worker.dep_idx.get(("pa", "job_2499")), e.worker.dep_idx.get(("pa", "job_2498"))), ("failed", "done"))
        self.assertLess(t1 - t0, self.perf_limit(5.0), f"board_deps_snapshot 过慢: {(t1 - t0) * 1000:.1f}ms")
        self.assertLess(t2 - t1, self.perf_limit(3.0), f"_deps_board_payload 过慢: {(t2 - t1) * 1000:.1f}ms")
        self.assertLess(t4 - t3, self.perf_limit(3.0), f"Worker.dep_state 过慢: {(t4 - t3) * 1000:.1f}ms")


if __name__ == "__main__":
    unittest.main()
