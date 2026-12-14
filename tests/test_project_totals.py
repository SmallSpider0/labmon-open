"""项目永久累计卡·时（GPUh）与 CPU 核·时（CPUh）统计、持久化迁移、权限隔离与集成测试（#1128）。"""
from __future__ import annotations

from contextlib import closing
import json
import sqlite3
from unittest import mock

from labmon import collect as C, lease as LS, overview as OV, projects as PJ, serve, store as DB, users as U, workerctl as WCTL
from labmon.worker import core as WC
from tests import fixtures
from tests.sizes import MediumTest, SmallTest


def _create_v2_with_usage(path, rows):
    """构造 v2 旧库（含 host_cursors 与若干 usage 行，不含 project_totals）。"""
    DB.close_all(path)
    for suf in ("", "-wal", "-shm"):
        p_rm = path.with_name(path.name + suf)
        if p_rm.exists():
            p_rm.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        for stmt in DB._DDL:
            conn.execute(stmt)
        for stmt in DB._SCHEMA_STEPS[2]:
            conn.execute(stmt)
        conn.execute("INSERT INTO store_meta VALUES ('schema_version', '2')")
        conn.executemany("INSERT INTO store_meta VALUES (?, '0')", [(f"gen_{tb}",) for tb in DB._TABLES])
        for hid, r in rows:
            p = DB._usage_params(hid, r)
            assert p is not None
            conn.execute(DB._USAGE_INSERT, p)


def _mk_project(base, pid):
    d = base / pid
    d.mkdir(parents=True, exist_ok=True)
    return fixtures.register(fixtures.write_config(d, d / "root", d / pid))


class UsageRowTotalsCalcTest(SmallTest):
    def test_finished_row_plan_a_and_legacy_fallbacks(self):
        t0, t1 = 1795000000.0, 1795007200.0
        # 拼卡新行：优先 cards、min/60、cpu_s/3600
        r_new = {"p": "p1", "n": "train_a", "s": t0, "t": t1, "min": 90.0, "cards": 0.5,
                 "ngpu": 1, "gpu": "NVIDIA A100", "cpu_s": 7200.0, "cores_mean": 1.0}
        got = DB.usage_row_totals(r_new)
        self.assertIsNotNone(got)
        proj, gpu, gh, ch, jobs, gs, cs = got
        self.assertEqual((proj, gpu, jobs, gs, cs), ("p1", "NVIDIA A100", 1, t0, t0))
        self.assertAlmostEqual(gh, 0.75, places=6)
        self.assertAlmostEqual(ch, 2.0, places=6)

        # 老历史行无 cards：ngpu/conc 兜底；缺 cpu_s 与 cores_mean 绝不拿 cores_peak 伪造
        r_old = {"p": "p1", "n": "old_job", "s": t0, "t": t1, "ngpu": 2, "conc": 4.0,
                 "cores_peak": 16.0, "gpu": ""}
        proj, gpu, gh, ch, jobs, gs, cs = DB.usage_row_totals(r_old)
        self.assertEqual((proj, gpu, jobs, gs, cs), ("p1", DB.UNKNOWN_GPU_LABEL, 1, t0, None))
        self.assertAlmostEqual(gh, 1.0, places=6)
        self.assertEqual(ch, 0.0)

        # 纯 CPU 任务：不进 GPU 桶，计入 cpu_h（cores_mean * hours）与 jobs
        r_cpu = {"p": "p1", "n": "prep", "s": t0, "t": t1, "min": 60.0, "ngpu": 0, "cores_mean": 4.5}
        proj, gpu, gh, ch, jobs, gs, cs = DB.usage_row_totals(r_cpu)
        self.assertEqual((proj, gpu, gh, jobs, gs, cs), ("p1", "", 0.0, 1, None, t0))
        self.assertAlmostEqual(ch, 4.5, places=6)

    def test_finished_row_skips_hold_proxy_and_nonpositive_duration(self):
        t0, t1 = 1795000000.0, 1795003600.0
        self.assertIsNone(DB.usage_row_totals({"p": "p1", "n": "hold_gpu", "s": t0, "t": t1, "cards": 1.0}))
        self.assertIsNone(DB.usage_row_totals({"p": "p1", "n": "pause_0", "s": t0, "t": t1, "cards": 1.0}))
        self.assertIsNone(DB.usage_row_totals({"p": "p1", "n": "train_1", "s": t0, "t": t1, "cards": 1.0, "proxy": "h1"}))
        self.assertIsNone(DB.usage_row_totals({"p": "p1", "n": "zero", "s": t0, "t": t0, "min": 0.0, "cards": 1.0}))
        # min=0 但 t1 > t0 回退 (t1 - t0) / 3600
        got = DB.usage_row_totals({"p": "p1", "n": "short", "s": t0, "t": t0 + 180.0, "min": 0.0, "cards": 1.0, "accel": "T4"})
        self.assertIsNotNone(got)
        self.assertEqual(got[1], "T4")
        self.assertAlmostEqual(got[2], 0.05, places=6)

    def test_running_job_totals_cards_sus_and_cpu(self):
        now = 1795003600.0
        t0 = now - 3600.0
        info = {"gpus": [{"i": 0, "uuid": "GPU-0", "name": "RTX 4090", "total": 24576}]}
        # 优先 cards、扣 sus_s、取 cpu_s
        j1 = {"project": "p1", "name": "run_a", "t0": t0, "gpus": ["GPU-0"], "cards": 0.5,
              "use": {"sus_s": 1800.0, "cpu_s": 3600.0}}
        proj, gpu, gh, ch, jobs, gs, cs = DB.running_job_totals(j1, info, now)
        self.assertEqual((proj, gpu, jobs, gs, cs), ("p1", "RTX 4090", 1, t0, t0))
        self.assertAlmostEqual(gh, 0.25, places=6)
        self.assertAlmostEqual(ch, 1.0, places=6)
        # 缺 cards 按 host_cards 兜底（vram=12 GiB / 24 GiB = 0.5）；缺 cpu_s 不伪造
        j2 = {"project": "p1", "name": "run_b", "t0": t0, "gpus": ["GPU-0"], "est": {"vram": 12.0}, "use": {}}
        _, _, gh2, ch2, _, _, cs2 = DB.running_job_totals(j2, info, now)
        self.assertAlmostEqual(gh2, 0.5, places=6)
        self.assertEqual((ch2, cs2), (0.0, None))
        # 占位与脱敏他人任务跳过
        self.assertIsNone(DB.running_job_totals({"project": "p1", "name": "hold_1", "t0": t0, "gpus": ["GPU-0"]}, info, now))
        self.assertIsNone(DB.running_job_totals({"project": "p1", "name": "x", "hold": True, "t0": t0}, info, now))
        self.assertIsNone(DB.running_job_totals({"project": "p1", "name": "x", "other": True, "t0": t0}, info, now))


class ProjectTotalsStoreTest(MediumTest):
    def setUp(self):
        self.tmp = fixtures.isolated(self, primary=True, reset_overview=True)
        self.path = DB.db_path()

    def test_v2_to_v3_backfill_idempotent_and_prune_never_decreases(self):
        now = 1795100000.0
        old_s, old_t = now - 40 * 86400, now - 40 * 86400 + 3600
        _create_v2_with_usage(self.path, [
            ("h1", {"s": old_s, "t": old_t, "n": "j1", "p": "p1", "root": "/r", "queue": "q",
                    "st": "done", "min": 60.0, "cards": 1.0, "gpu": "A100", "cpu_s": 7200.0}),
            ("h1", {"s": old_s, "t": old_t, "n": "hold_0", "p": "p1", "root": "/r", "queue": "q",
                    "st": "done", "min": 60.0, "cards": 1.0, "gpu": "A100"}),
        ])
        DB._ensure_db(self.path)
        DB.close_all(self.path)
        DB._ensure_db(self.path)
        tot = DB.project_totals(["p1"])["p1"]
        self.assertEqual((tot["gpu_h"], tot["cpu_h"], tot["jobs"]), (1.0, 2.0, 1))
        self.assertEqual(tot["by_gpu"], [{"gpu": "A100", "gpu_h": 1.0}])

        # 重复写入 5 次（含清备忘）严格幂等；30 天淘汰清理旧 usage 绝不倒退
        rec2 = {"s": now - 7200, "t": now - 3600, "n": "j2", "p": "p1", "root": "/r", "queue": "q",
                "st": "done", "min": 60.0, "cards": 0.5, "gpu": "H100", "cores_mean": 3.0}
        for _ in range(5):
            DB.close_all(self.path)
            DB.keep_usage("h1", [dict(rec2)], t=now, keep_s=30 * 86400)
        self.assertEqual(len(DB.query_usage(host="h1")), 1)
        tot2 = DB.project_totals(["p1"])["p1"]
        self.assertEqual((tot2["gpu_h"], tot2["cpu_h"], tot2["jobs"]), (1.5, 5.0, 2))
        self.assertEqual(tot2["by_gpu"], [{"gpu": "A100", "gpu_h": 1.0}, {"gpu": "H100", "gpu_h": 0.5}])

    def test_replace_keys_and_drop_usage_rows_update_delta(self):
        now = 1795100000.0
        s0 = now - 3600
        r1 = {"s": s0, "t": now - 1800, "n": "j1", "p": "p1", "root": "/r", "queue": "q",
              "st": "failed", "min": 30.0, "cards": 1.0, "gpu": "A100", "cpu_s": 1800.0}
        DB.keep_usage("h1", [r1], t=now, keep_s=30 * 86400)
        key = (round(s0), "j1", "/r", "q")
        r2 = {**r1, "t": now, "st": "done", "min": 90.0, "gpu": "H100", "cpu_s": 5400.0}
        DB.keep_usage("h1", [r2], t=now, keep_s=30 * 86400, replace_keys={key})
        tot = DB.project_totals(["p1"])["p1"]
        self.assertEqual((tot["gpu_h"], tot["cpu_h"], tot["jobs"]), (1.5, 1.5, 1))
        self.assertEqual(tot["by_gpu"], [{"gpu": "H100", "gpu_h": 1.5}])

        DB.drop_usage_rows("h1", {key})
        self.assertEqual(DB.project_totals(["p1"]), {})

    def test_standby_readonly_v2_db_never_upgrades_and_falls_back(self):
        now = 1795100000.0
        _create_v2_with_usage(self.path, [
            ("h1", {"s": now - 3600, "t": now, "n": "j1", "p": "p1", "root": "/r", "queue": "q",
                    "st": "done", "min": 60.0, "cards": 2.0, "gpu": "A100", "cores_mean": 4.0}),
        ])
        LS.set_marker(False, "备用节点")
        with mock.patch.object(DB, "_ensure_db", side_effect=AssertionError("只读查询不得升级建表")):
            tot = DB.project_totals(["p1"])["p1"]
        self.assertEqual((tot["gpu_h"], tot["cpu_h"], tot["jobs"]), (2.0, 4.0, 1))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='project_totals'").fetchone())


class ProjectTotalsIntegrationTest(MediumTest):
    def setUp(self):
        self.tmp = fixtures.isolated(self, primary=True, reset_overview=True)

    def test_worker_passthrough_and_zipapp_size_limit(self):
        self.assertLessEqual(len(WCTL.worker_zipapp_bytes()), 352000)
        w = object.__new__(WC.Worker)
        w.host = "h1"
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-0", "name": "A100", "total": 81920}]}
        w.durs = {}
        w.model = lambda: "A100"
        w.cpus_for = lambda j: 4
        j = {"t0": 1795000000.0, "kind": "queue", "q": {"root": "/r", "jobs": "q.txt"}, "project": "p1",
             "name": "t1", "gpus": ["GPU-0"], "est": {"vram": 40.0}, "use": {"cpu_s": 5400.0, "wall_s": 1800.0, "sus_s": 60.0}}
        rec = w.usage_rec(j, "0", None, False)
        self.assertAlmostEqual(rec["cards"], 0.5, places=3)
        self.assertEqual(rec["cpu_s"], 5400.0)
        self.assertEqual(rec["cores_mean"], 3.0)
        self.assertEqual(rec["sus"], 60)

        OV._keep_usage(self.tmp / "overview", "h1", [rec], rec["t1"] + 10, {"GPU-0": 0})
        tot = DB.project_totals(["p1"])["p1"]
        self.assertEqual(tot["jobs"], 1)
        self.assertAlmostEqual(tot["cpu_h"], 1.5, places=3)

    def test_overview_collect_live_snapshot_and_permission_isolation(self):
        now = 1795140000.0
        p_amy = _mk_project(self.tmp, "p-amy")
        p_bob = _mk_project(self.tmp, "p-bob")
        _mk_project(self.tmp, "p-arch")
        PJ.set_owner("p-amy", "amy", "admin")
        PJ.set_owner("p-bob", "bob", "admin")
        PJ.set_owner("p-arch", "amy", "admin")
        PJ._save({"p-arch": {"id": "p-arch", "title": "Amy 归档", "t": int(now - 100), "revision": "r1", "by": "amy", "regs": [], "skipped": []}})

        OV._keep_usage(self.tmp / "overview", "h1", [
            {"t0": now - 7200, "t1": now - 3600, "min": 60.0, "name": "a1", "project": "p-amy",
             "root": "/r", "queue": "q", "gpus": ["GPU-0"], "rc": "0", "cards": 1.0, "gpu": "A100", "cpu_s": 3600.0},
            {"t0": now - 7200, "t1": now - 3600, "min": 60.0, "name": "b1", "project": "p-bob",
             "root": "/r", "queue": "q", "gpus": ["GPU-0"], "rc": "0", "cards": 2.0, "gpu": "H100", "cpu_s": 7200.0},
            {"t0": now - 7200, "t1": now - 3600, "min": 60.0, "name": "c1", "project": "p-arch",
             "root": "/r", "queue": "q", "gpus": ["GPU-0"], "rc": "0", "cards": 3.0, "gpu": "A100", "cpu_s": 10800.0},
        ], now, {"GPU-0": 0})

        st = fixtures.fake_status(t=now)
        st["info"]["gpus"] = [{"i": 0, "uuid": "GPU-0", "name": "A100", "used": 10000, "total": 81920, "util": 50}]
        st["running"] = [{"project": "p-amy", "name": "a_run", "t0": now - 1800, "gpus": ["GPU-0"],
                          "cards": 0.5, "cpu_s": 1800.0, "use": {"sus_s": 0.0}}]
        host_entry = fixtures.host_entry({"id": "h1"}, st)
        host_entry["worker_up"] = True

        proj_amy = serve.Project(p_amy)
        proj_bob = serve.Project(p_bob)
        with mock.patch.object(OV, "user_hosts", return_value=[]):
            snap = OV.collect(serve.Overview([proj_amy, proj_bob]).proj_info(), use_ssh=False, write_html=False)
        snap["hosts"] = [host_entry]
        # 验证 collect.build 叠加运行中增量
        psnap = C.build(proj_amy.cfg, {"here": ({"queues": {}}, None)}, proj_amy.out, glob_snap=snap)
        self.assertAlmostEqual(psnap["totals"]["gpu_h"], 1.25, places=3)
        self.assertAlmostEqual(psnap["totals"]["cpu_h"], 1.5, places=3)
        self.assertEqual(psnap["totals"]["jobs"], 2)

        # 验证 live_snapshot 与 users.view 权限隔离
        live = serve.live_snapshot()
        self.assertEqual(live["archived"][0]["totals"]["gpu_h"], 3.0)
        amy_id = U.Ident("amy", "user", frozenset({"read"}), "session", "")
        with mock.patch.object(U, "_read", return_value={"users": {"amy": {"role": "user"}, "bob": {"role": "user"}}}):
            view_amy = U.view(amy_id, live, lite=True)
        self.assertEqual([p["id"] for p in view_amy["projects"]], ["p-amy"])
        self.assertEqual([a["id"] for a in view_amy["archived"]], ["p-arch"])
        self.assertEqual(view_amy["archived"][0]["totals"]["gpu_h"], 3.0)
        self.assertNotIn("p-bob", json.dumps(view_amy, ensure_ascii=False))
