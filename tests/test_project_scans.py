"""项目快照聚合只遍历一次任务表，保留各自的状态与排序口径。"""
from unittest.mock import patch

from labmon import collect, projects, waits
from labmon.serve import Overview, Project
from tests import fixtures
from tests.sizes import SmallTest


class _Jobs(list):
    scans = 0

    def __iter__(self):
        self.scans += 1
        return super().__iter__()


class ProjectScansTest(SmallTest):
    def setUp(self):
        fixtures.isolated(self, lan="off")
        projects.put_config("p", 'id = "p"\n')

    def test_baseline(self):
        jobs = _Jobs({"id": str(i), "lane": "a", "status": "queued"} for i in range(100))
        jobs.extend([
            {"id": "x", "status": "failed", "attempt_id": "old", "end_ts": 90},
            {"id": "x", "status": "running", "attempt_id": "new", "lane": "a", "eta_ts": 150},
            {"id": "x", "status": "running", "attempt_id": "next", "host": "h2"},
        ])
        snap = {"jobs": jobs, "generated": 100, "lanes": [{"id": "a", "host": "h1"}]}
        usage = {"p": {"x": [("h1", {"st": "done", "attempt_id": "old", "t": 110})],
                       "y": [("h1", {"st": "done", "t": 110})]}}
        with patch.object(waits, "cached_json", return_value=snap):
            out = waits._baseline_jobs({"p"}, usage, {}, {"h1": (120, set())}, [], {}, set(), {}, {}, set())
        self.assertEqual(len(out), 102)
        x = out["p", "x"]
        self.assertEqual((x["st"], x["host"], x["attempt_id"], x["eta"]), ("pending", "h1", "new", 150))
        self.assertEqual(out["p", "y"]["st"], "done")
        self.assertEqual(jobs.scans, 1)
        self.assertEqual(waits._job_state_core(snap, "x", [], attempt_id="old")["st"], "failed")

    def test_lane_summary(self):
        project = Project("p")
        lanes = [{"id": str(i), "root": "/demo", "unfinished": i} for i in range(100)]
        lanes[1]["stale"] = True
        lanes[2]["missing"] = True
        lanes.extend([{"root": "/demo"}, {"id": "hidden"}])
        jobs = _Jobs({"id": str(i), "lane": str(i), "status": "running"} for i in range(99))
        jobs.extend([{"id": "x", "lane": "1", "status": "running", "hold": True},
                     {"id": "y", "status": "running", "group": "g"},
                     {"id": "z", "lane": "1", "status": "done"}])
        with patch.object(project, "snapshot", return_value={"jobs": jobs, "lanes": lanes}):
            info, = Overview([project]).proj_info()
        rows = info["lanes"]
        self.assertEqual(len(rows), 101)
        self.assertEqual((rows[1]["stale"], rows[1]["run"], rows[1]["unfinished"]), (True, 2, 1))
        self.assertEqual((rows[2]["run"], rows[2]["unfinished"]), (None, None))
        self.assertEqual([r["run"] for r in rows[-2:]], [0, 1])
        self.assertEqual([j["id"] for j in info["running"][-2:]], ["x", "y"])
        self.assertEqual(info["ungrouped"], 100)
        self.assertEqual(jobs.scans, 1)

    def test_groups(self):
        groups = [{"id": str(i), "color": "#2563EB"} for i in range(100)]
        jobs = _Jobs({"group": str(i), "status": "failed"} for i in range(99))
        jobs.extend([{"group": "b", "status": "running", "eta_ts": 120},
                     {"group": "a", "status": "unknown"},
                     {"group": "b", "status": "queued"}, {}])
        snap = {"jobs": jobs, "groups": []}
        marked = {"status": "完成", "done_when": {"file": "flag"}}
        collect._groups({"groups": groups}, snap, {}, {}, prev_groups={"98": marked, "a": marked})
        rows = snap["groups"]
        self.assertEqual([r["id"] for r in rows], [g["id"] for g in groups] + ["b", "a"])
        self.assertEqual([r["status"] for r in rows[-4:]], ["完成", "未排队", "运行中", "结果待确认"])
        b = rows[-2]
        self.assertEqual((b["auto"], b["total"], b["running"], b["queued"], b["eta_ts"]), (True, 2, 1, 1, None))
        self.assertEqual(jobs.scans, 1)
