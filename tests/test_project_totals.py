"""项目永久累计卡·时（GPUh）与 CPU 核·时（CPUh）统计、持久化迁移、权限隔离与集成测试（#1128）。"""
from __future__ import annotations

from contextlib import closing
import json
import sqlite3
import time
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
        # 旧行缺 gpu_s 时使用 cards、min/60、cpu_s/3600
        r_new = {"p": "p1", "n": "train_a", "s": t0, "t": t1, "min": 90.0, "cards": 0.5,
                 "ngpu": 1, "gpu": "NVIDIA A100", "cpu_s": 7200.0, "cores_mean": 1.0}
        got = DB.usage_row_totals(r_new)
        self.assertEqual(len(got), 1)
        proj, gpu, gh, ch, jobs, gs, cs = got[0]
        self.assertEqual((proj, gpu, jobs, gs, cs), ("p1", "NVIDIA A100", 1, t0, t0))
        self.assertAlmostEqual(gh, 0.75, places=6)
        self.assertAlmostEqual(ch, 2.0, places=6)

        # 老历史行无 cards：ngpu/conc 兜底；缺 cpu_s 与 cores_mean 绝不拿 cores_peak 伪造
        r_old = {"p": "p1", "n": "old_job", "s": t0, "t": t1, "ngpu": 2, "conc": 4.0,
                 "cores_peak": 16.0, "gpu": ""}
        proj, gpu, gh, ch, jobs, gs, cs = DB.usage_row_totals(r_old)[0]
        self.assertEqual((proj, gpu, jobs, gs, cs), ("p1", DB.UNKNOWN_GPU_LABEL, 1, t0, None))
        self.assertAlmostEqual(gh, 1.0, places=6)
        self.assertEqual(ch, 0.0)

        # 纯 CPU 任务：不进 GPU 桶，计入 cpu_h（cores_mean * hours）与 jobs
        r_cpu = {"p": "p1", "n": "prep", "s": t0, "t": t1, "min": 60.0, "ngpu": 0, "cores_mean": 4.5}
        proj, gpu, gh, ch, jobs, gs, cs = DB.usage_row_totals(r_cpu)[0]
        self.assertEqual((proj, gpu, gh, jobs, gs, cs), ("p1", "", 0.0, 1, None, t0))
        self.assertAlmostEqual(ch, 4.5, places=6)

    def test_finished_row_skips_hold_proxy_and_nonpositive_duration(self):
        t0, t1 = 1795000000.0, 1795003600.0
        self.assertEqual(DB.usage_row_totals({"p": "p1", "n": "hold_gpu", "s": t0, "t": t1, "cards": 1.0}), [])
        self.assertEqual(DB.usage_row_totals({"p": "p1", "n": "pause_0", "s": t0, "t": t1, "cards": 1.0}), [])
        self.assertEqual(DB.usage_row_totals({"p": "p1", "n": "train_1", "s": t0, "t": t1, "cards": 1.0, "proxy": "h1"}), [])
        self.assertEqual(DB.usage_row_totals({"p": "p1", "n": "zero", "s": t0, "t": t0, "min": 0.0, "cards": 1.0}), [])
        # 显式 min=0.0 时绝不回退到未扣挂起的 (t1 - t0)
        self.assertEqual(DB.usage_row_totals({"p": "p1", "n": "all_sus", "s": t0, "t": t1, "min": 0.0, "sus": 3600, "cards": 1.0}), [])
        # 缺 min 时回退 (t1 - t0 - sus) / 3600
        got = DB.usage_row_totals({"p": "p1", "n": "short", "s": t0, "t": t0 + 360.0, "sus": 180, "cards": 1.0, "accel": "T4"})
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][1], "T4")
        self.assertAlmostEqual(got[0][2], 0.05, places=6)

    def test_running_job_totals_cards_sus_and_cpu(self):
        now = 1795003600.0
        t0 = now - 3600.0
        info = {"gpus": [{"i": 0, "uuid": "GPU-0", "name": "RTX 4090", "total": 24576}]}
        # 旧状态缺 gpu_s 时用 cards、扣 sus_s、取 cpu_s
        j1 = {"project": "p1", "name": "run_a", "t0": t0, "gpus": ["GPU-0"], "cards": 0.5,
              "use": {"sus_s": 1800.0, "cpu_s": 3600.0}}
        proj, gpu, gh, ch, jobs, gs, cs = DB.running_job_totals(j1, info, now)[0]
        self.assertEqual((proj, gpu, jobs, gs, cs), ("p1", "RTX 4090", 1, t0, t0))
        self.assertAlmostEqual(gh, 0.25, places=6)
        self.assertAlmostEqual(ch, 1.0, places=6)
        # 缺 cards 按 host_cards 兜底（vram=12 GiB / 24 GiB = 0.5）；缺 cpu_s 不伪造
        j2 = {"project": "p1", "name": "run_b", "t0": t0, "gpus": ["GPU-0"], "est": {"vram": 12.0}, "use": {}}
        _, _, gh2, ch2, _, _, cs2 = DB.running_job_totals(j2, info, now)[0]
        self.assertAlmostEqual(gh2, 0.5, places=6)
        self.assertEqual((ch2, cs2), (0.0, None))
        # 占位与脱敏他人任务跳过
        self.assertEqual(DB.running_job_totals({"project": "p1", "name": "hold_1", "t0": t0, "gpus": ["GPU-0"]}, info, now), [])
        self.assertEqual(DB.running_job_totals({"project": "p1", "name": "x", "hold": True, "t0": t0}, info, now), [])
        self.assertEqual(DB.running_job_totals({"project": "p1", "name": "x", "other": True, "t0": t0}, info, now), [])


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

    def test_since_recalibration_and_expired_replace_keys_guard(self):
        now = 1795100000.0
        s1, s2 = now - 7200, now - 3600
        r1 = {"s": s1, "t": s1 + 1800, "n": "j1", "p": "p1", "root": "/r", "queue": "q",
              "st": "done", "min": 30.0, "cards": 1.0, "gpu": "A100", "cpu_s": 3600.0}
        r2 = {"s": s2, "t": s2 + 1800, "n": "j2", "p": "p1", "root": "/r", "queue": "q",
              "st": "done", "min": 30.0, "cards": 1.0, "gpu": "A100"}
        DB.keep_usage("h1", [r1, r2], t=now, keep_s=30 * 86400)
        tot = DB.project_totals(["p1"])["p1"]
        self.assertEqual((tot["gpu_since"], tot["cpu_since"]), (int(s1), int(s1)))
        # 删掉最早且唯一带实测 CPU 的记录：gpu_since 推进到 s2，cpu_since 清空
        DB.drop_usage_rows("h1", {(round(s1), "j1", "/r", "q")})
        tot2 = DB.project_totals(["p1"])["p1"]
        self.assertEqual(tot2["gpu_since"], int(s2))
        self.assertNotIn("cpu_since", tot2)
        self.assertEqual(tot2["cpu_h"], 0.0)
        # 过期行通过 replace_keys 传入不得反向扣减永久累计
        future = now + 40 * 86400
        OV._keep_usage(self.tmp / "overview", "h1", [{**r2, "t0": s2, "t1": s2 + 1800, "name": "j2", "project": "p1"}],
                       future, {}, replace_keys={(round(s2), "j2", "/r", "q")})
        tot3 = DB.project_totals(["p1"])["p1"]
        self.assertEqual((tot3["gpu_h"], tot3["jobs"]), (0.5, 1))

    def test_v2_rollback_unsettled_and_clock_rollback_prune_watermark(self):
        now = 1795100000.0
        r1 = {"s": now - 40 * 86400, "t": now - 35 * 86400, "n": "old1", "p": "p1", "root": "/r", "queue": "q",
              "st": "done", "min": 60.0, "cards": 1.0, "gpu": "A100"}
        DB.keep_usage("h1", [r1], t=now - 34 * 86400, keep_s=30 * 86400)
        # 推进到 now 裁剪旧行，单调水位记录到 now - 30d
        DB.keep_usage("h1", [], t=now, keep_s=30 * 86400, replace_keys=None)
        r_keep = {"s": now - 1000, "t": now - 500, "n": "cur1", "p": "p1", "root": "/r", "queue": "q",
                  "st": "done", "min": 60.0, "cards": 1.0, "gpu": "A100"}
        DB.keep_usage("h1", [r_keep], t=now, keep_s=30 * 86400)
        self.assertEqual(DB.project_totals(["p1"])["p1"]["gpu_h"], 2.0)
        # 时钟回拨 10 天后旧行再次传入：早于单调裁剪水位，绝不双算
        DB.keep_usage("h1", [r1], t=now - 10 * 86400, keep_s=30 * 86400)
        self.assertEqual(DB.project_totals(["p1"])["p1"]["gpu_h"], 2.0)
        # 模拟旧代码回退直接用 _USAGE_INSERT 写入 settled=0 新行，再切回 v3 读写都不漏算也不双算
        r_v2 = {"s": now - 200, "t": now - 100, "n": "from_v2", "p": "p1", "root": "/r", "queue": "q",
                "st": "done", "min": 60.0, "cards": 1.0, "gpu": "H100"}
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(DB._USAGE_INSERT, DB._usage_params("h1", r_v2))
        self.assertEqual(DB.project_totals(["p1"])["p1"]["gpu_h"], 3.0)
        DB.keep_usage("h1", [r_keep], t=now + 60, keep_s=30 * 86400)
        self.assertEqual(DB.project_totals(["p1"])["p1"]["gpu_h"], 3.0)

    def test_settled_skipped_row_delete_and_pruned_since_preserved(self):
        now = 1795100000.0
        # 1) 时钟回拨早于裁剪水位插入（settled=2），随后 replace_keys / drop_usage_rows 绝不反向错扣
        s_old, t_old = now - 35 * 86400, now - 34 * 86400
        r_old = {"s": s_old, "t": t_old, "n": "old_r", "p": "p1", "root": "/r", "queue": "q",
                 "st": "done", "min": 60.0, "cards": 1.0, "gpu": "A100", "cpu_s": 3600.0}
        DB.keep_usage("h1", [r_old], t=t_old + 60, keep_s=30 * 86400)
        r_cur = {"s": now - 1000, "t": now - 500, "n": "cur_r", "p": "p1", "root": "/r", "queue": "q",
                 "st": "done", "min": 60.0, "cards": 1.0, "gpu": "A100", "cpu_s": 3600.0}
        DB.keep_usage("h1", [r_cur], t=now, keep_s=30 * 86400)   # 裁剪 r_old 并推进水位到 now-30d
        self.assertEqual(DB.project_totals(["p1"])["p1"]["gpu_h"], 2.0)
        # 时钟回拨后 r_old 重入库 -> settled=2，随后 replace_keys 与 drop_usage_rows 均不反向错扣
        DB.keep_usage("h1", [r_old], t=now - 10 * 86400, keep_s=30 * 86400)
        with closing(sqlite3.connect(self.path)) as conn:
            st_val = conn.execute("SELECT settled FROM usage WHERE n='old_r'").fetchone()[0]
        self.assertEqual(st_val, 2)
        k_old = (round(s_old), "old_r", "/r", "q")
        DB.keep_usage("h1", [r_old], t=now - 10 * 86400, keep_s=30 * 86400, replace_keys={k_old})
        self.assertEqual(DB.project_totals(["p1"])["p1"]["gpu_h"], 2.0)
        DB.drop_usage_rows("h1", {k_old})
        self.assertEqual(DB.project_totals(["p1"])["p1"]["gpu_h"], 2.0)

        # 2) 已裁剪早期行（s_old）存在时，再删掉更早未裁剪行（s_mid）仍保留保守起点，不误推至 s_late
        s_mid = s_old - 3600
        r_mid = {"s": s_mid, "t": now - 100, "n": "mid_r", "p": "p1", "root": "/r", "queue": "q",
                 "st": "done", "min": 60.0, "cards": 1.0, "gpu": "A100", "cpu_s": 3600.0}
        DB.keep_usage("h1", [r_mid], t=now, keep_s=30 * 86400)
        self.assertEqual(DB.project_totals(["p1"])["p1"]["gpu_since"], int(s_mid))
        DB.drop_usage_rows("h1", {(round(s_mid), "mid_r", "/r", "q")})
        tot_after = DB.project_totals(["p1"])["p1"]
        self.assertEqual((tot_after["gpu_h"], tot_after["jobs"]), (2.0, 2))
        self.assertLessEqual(tot_after["gpu_since"], int(s_old))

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
        self.assertLessEqual(len(WCTL.worker_zipapp_bytes()), WCTL.WORKER_ZIPAPP_MAX_BYTES)
        w = object.__new__(WC.Worker)
        w.host = "h1"
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-0", "name": "A100", "total": 81920}]}
        w.durs = {}
        w.model = lambda: "A100"
        w.cpus_for = lambda j: 4
        j = {"t0": 1795000000.0, "kind": "queue", "q": {"root": "/r", "jobs": "q.txt"}, "project": "p1",
             "name": "t1", "gpus": ["GPU-0"], "est": {"vram": 40.0}, "use": {"cpu_s": 5400.0, "wall_s": 1800.0, "sus_s": 60.0}}
        rec = w.usage_rec(j, "0", None, False, now=j["t0"] + 1860)
        self.assertIsNone(rec["pool"])
        self.assertEqual(rec["gpu_s"], 900)
        self.assertAlmostEqual(rec["cards"], 0.5, places=3)
        self.assertEqual(rec["cpu_s"], 5400.0)
        self.assertEqual(rec["cores_mean"], 3.0)
        self.assertEqual(rec["sus"], 60)

        OV._keep_usage(self.tmp / "overview", "h1", [rec], rec["t1"] + 10, {"GPU-0": 0})
        tot = DB.project_totals(["p1"])["p1"]
        self.assertEqual(tot["jobs"], 1)
        self.assertAlmostEqual(tot["cpu_h"], 1.5, places=3)

    def test_mixed_gpu_models_and_running_dedup_and_offline_catchup(self):
        now = round(time.time())
        w = object.__new__(WC.Worker)
        w.host = "h-mix"
        w.info = {"gpus": [
            {"i": 0, "uuid": "GPU-A", "name": "NVIDIA A100", "total": 81920},
            {"i": 1, "uuid": "GPU-L", "name": "NVIDIA L40", "total": 49152},
        ]}
        w.durs = {}
        w.model = lambda: "NVIDIA A100"
        w.cpus_for = lambda j: 4
        j = {"t0": now - 3600.0, "kind": "queue", "q": {"root": "/r", "jobs": "q.txt"}, "project": "p-mix",
             "name": "mix_job", "gpus": ["GPU-L"], "est": {"vram": 48.0}, "use": {"cpu_s": 3600.0, "wall_s": 3600.0}}
        rec = w.usage_rec(j, "0", None, False)
        self.assertEqual(rec["gpu"], "NVIDIA L40")
        self.assertNotIn("gpu_models", rec)
        run_items = DB.running_job_totals({"project": "p-mix", "name": "mix_job", "t0": now - 3600.0,
                                           "gpus": ["GPU-L"], "cards": 1.0}, w.info, now)
        self.assertEqual(len(run_items), 1)
        self.assertEqual(run_items[0][1], "NVIDIA L40")

        # 同一任务已落库 usage 又仍残留在 status.running 时，去重绝不双算
        OV._keep_usage(self.tmp / "overview", "h-mix", [rec], now, {"GPU-L": 1})
        st = fixtures.fake_status(t=now)
        st["info"] = w.info
        st["running"] = [{"project": "p-mix", "name": "mix_job", "root": "/r", "queue": "q.txt",
                          "t0": now - 3600.0, "gpus": ["GPU-L"], "cards": 1.0, "cpu_s": 3600.0}]
        he = fixtures.host_entry({"id": "h-mix"}, st)
        he["worker_up"] = True
        tot = DB.project_usage_totals(projects=["p-mix"], hosts=[he], now=now)["p-mix"]
        self.assertEqual(tot["jobs"], 1)
        self.assertEqual(tot["by_gpu"], [{"gpu": "NVIDIA L40", "gpu_h": 1.0}])

        # 断联恢复首轮采集使用 tail -n 3000，日常在线使用 tail -n 60
        captured = []
        fake_res = mock.MagicMock(returncode=0, stdout=OV.SEP + "\n", stderr="")
        with mock.patch("subprocess.run", side_effect=lambda cmd, **kw: (captured.append(cmd[-1]), fake_res)[1]):
            OV.fetch({"id": "h-mix", "worker_home": "/w", "ssh": None})
            OV.fetch({"id": "h-mix", "worker_home": "/w", "ssh": None, "usage_catchup": True})
        self.assertIn("tail -n 60 ", captured[0])
        self.assertIn("tail -n 3000 ", captured[1])

    def test_mixed_gpu_multicard_split_lifecycle_and_prune(self):
        now = round(time.time())
        w = object.__new__(WC.Worker)
        w.host = "h-mix2"
        w.info = {"gpus": [
            {"i": 0, "uuid": "GPU-A", "name": "NVIDIA A100", "total": 81920},
            {"i": 1, "uuid": "GPU-L", "name": "NVIDIA L40", "total": 49152},
        ]}
        w.durs, w.model, w.cpus_for = {}, (lambda: "NVIDIA A100"), (lambda j: 8)
        s1 = now - 7200.0
        # 1) 运行中：1×A100 + 1×L40 跑 1h、cpu_s=14400 -> A100=1.0, L40=1.0, cpu_h=4.0, jobs=1
        st = fixtures.fake_status(t=s1 + 3600.0)
        st["info"] = w.info
        st["running"] = [{"project": "p-mc", "name": "mc1", "root": "/r", "queue": "q.txt",
                          "t0": s1, "gpus": ["GPU-A", "GPU-L"], "cards": 2.0, "cpu_s": 14400.0}]
        he = fixtures.host_entry({"id": "h-mix2"}, st)
        he["worker_up"] = True
        tot_run = DB.project_usage_totals(projects=["p-mc"], hosts=[he], now=s1 + 3600.0)["p-mc"]
        self.assertEqual((tot_run["gpu_h"], tot_run["cpu_h"], tot_run["jobs"]), (2.0, 4.0, 1))
        self.assertEqual(tot_run["by_gpu"], [{"gpu": "NVIDIA A100", "gpu_h": 1.0}, {"gpu": "NVIDIA L40", "gpu_h": 1.0}])

        # 2) 完成落库：usage_rec 产出 gpu_models，SQLite 副卡型桶 jobs=0 但保留 gpu_h=1.0
        j1 = {"t0": s1, "kind": "queue", "q": {"root": "/r", "jobs": "q.txt"}, "project": "p-mc",
              "name": "mc1", "gpus": ["GPU-A", "GPU-L"], "excl": "gpu",
              "use": {"cpu_s": 14400.0, "wall_s": 3600.0}}
        rec1 = w.usage_rec(j1, "0", None, False, now=s1 + 3600.0)
        self.assertEqual(rec1["gpu"], "NVIDIA A100")
        self.assertEqual(rec1["gpu_models"], {"NVIDIA A100": 1, "NVIDIA L40": 1})
        OV._keep_usage(self.tmp / "overview", "h-mix2", [rec1], s1 + 3610.0, {"GPU-A": 0, "GPU-L": 1})
        with closing(sqlite3.connect(DB.db_path())) as conn:
            sec = conn.execute("SELECT gpu_h, cpu_h, jobs, gpu_since FROM project_totals WHERE project='p-mc' AND gpu='NVIDIA L40'").fetchone()
        self.assertEqual(sec, (1.0, 0.0, 0, s1))

        # 3) 第二条混卡任务 -> 替换更新与删行均精准扣减主/副卡型桶并重算 gpu_since；30 天裁剪不丢副桶
        s2 = now - 3600.0
        r2 = {"s": s2, "t": s2 + 1800.0, "n": "mc2", "p": "p-mc", "root": "/r", "queue": "q.txt",
              "st": "done", "min": 30.0, "cards": 2.0, "gpu": "NVIDIA A100",
              "gpu_models": {"NVIDIA A100": 1, "NVIDIA L40": 1}, "cpu_s": 3600.0}
        DB.keep_usage("h-mix2", [r2], t=now, keep_s=30 * 86400)
        k2 = (round(s2), "mc2", "/r", "q.txt")
        DB.keep_usage("h-mix2", [{**r2, "min": 60.0}], t=now, keep_s=30 * 86400, replace_keys={k2})
        self.assertEqual(DB.project_totals(["p-mc"])["p-mc"]["by_gpu"],
                         [{"gpu": "NVIDIA A100", "gpu_h": 2.0}, {"gpu": "NVIDIA L40", "gpu_h": 2.0}])
        DB.drop_usage_rows("h-mix2", {(round(s1), "mc1", "/r", "q.txt")})
        after_drop = DB.project_totals(["p-mc"])["p-mc"]
        self.assertEqual((after_drop["gpu_h"], after_drop["jobs"], after_drop["gpu_since"]), (2.0, 1, int(s2)))
        self.assertEqual(after_drop["by_gpu"], [{"gpu": "NVIDIA A100", "gpu_h": 1.0}, {"gpu": "NVIDIA L40", "gpu_h": 1.0}])
        # 30 天裁剪 r2 后，主/副卡型桶均不丢失
        r_new = {"s": now + 35 * 86400 - 600, "t": now + 35 * 86400, "n": "other", "p": "p-other",
                 "root": "/r", "queue": "q.txt", "st": "done", "min": 10.0, "cards": 1.0, "gpu": "NVIDIA A100"}
        DB.keep_usage("h-mix2", [r_new], t=now + 35 * 86400, keep_s=30 * 86400)
        self.assertEqual([r["n"] for _, r in DB.query_usage(host="h-mix2")], ["other"])
        self.assertEqual(DB.project_totals(["p-mc"])["p-mc"]["by_gpu"],
                         [{"gpu": "NVIDIA A100", "gpu_h": 1.0}, {"gpu": "NVIDIA L40", "gpu_h": 1.0}])

    def test_mixed_gpu_excl_host_splits_all_host_cards(self):
        now = 1795100000.0
        w = object.__new__(WC.Worker)
        w.host = "h-excl"
        w.info = {"gpus": [
            {"i": 0, "uuid": "G0", "name": "NVIDIA A100", "total": 81920},
            {"i": 1, "uuid": "G1", "name": "NVIDIA A100", "total": 81920},
            {"i": 2, "uuid": "G2", "name": "NVIDIA L40", "total": 49152},
        ]}
        w.durs, w.model, w.cpus_for = {}, (lambda: "NVIDIA A100"), (lambda j: 16)
        # 运行中（缺 cards 时由 host_cards 兜底 3.0）：2×A100 + 1×L40 跑 1h -> A100=2.0, L40=1.0, jobs=1
        run_b = DB.running_job_totals({"project": "p-eh", "name": "eh1", "t0": now - 3600.0,
                                       "gpus": [], "excl": "host", "use": {"cpu_s": 7200.0}}, w.info, now)
        self.assertEqual([(b[1], round(b[2], 6), b[3], b[4]) for b in run_b],
                         [("NVIDIA A100", 2.0, 2.0, 1), ("NVIDIA L40", 1.0, 0.0, 0)])
        # 完成落库：usage_rec 写出 gpu_models={"NVIDIA A100": 2, "NVIDIA L40": 1}
        j = {"t0": now - 3600.0, "kind": "queue", "q": {"root": "/r", "jobs": "q.txt"}, "project": "p-eh",
             "name": "eh1", "gpus": [], "excl": "host", "use": {"cpu_s": 7200.0, "wall_s": 3600.0}}
        rec = w.usage_rec(j, "0", None, False, now=now)
        self.assertEqual(rec["cards"], 3.0)
        self.assertEqual(rec["gpu_models"], {"NVIDIA A100": 2, "NVIDIA L40": 1})
        OV._keep_usage(self.tmp / "overview", "h-excl", [rec], now + 10, {"G0": 0, "G1": 1, "G2": 2})
        tot = DB.project_totals(["p-eh"])["p-eh"]
        self.assertEqual((tot["gpu_h"], tot["cpu_h"], tot["jobs"]), (3.0, 2.0, 1))
        self.assertEqual(tot["by_gpu"], [{"gpu": "NVIDIA A100", "gpu_h": 2.0}, {"gpu": "NVIDIA L40", "gpu_h": 1.0}])
        # 全量删除后主/副卡型桶同步清零，无残留空行
        DB.drop_usage_rows("h-excl", {(round(now - 3600.0), "eh1", "/r", "q.txt")})
        self.assertEqual(DB.project_totals(["p-eh"]), {})

    def test_overview_collect_live_snapshot_and_permission_isolation(self):
        now = 1795140000.0
        fixtures.add_account("admin", "admin")
        fixtures.add_account("amy", "user")
        fixtures.add_account("bob", "user")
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
        view_amy = U.view(amy_id, live, lite=True)
        self.assertEqual([p["id"] for p in view_amy["projects"]], ["p-amy"])
        self.assertEqual([a["id"] for a in view_amy["archived"]], ["p-arch"])
        self.assertEqual(view_amy["archived"][0]["totals"]["gpu_h"], 3.0)
        self.assertNotIn("p-bob", json.dumps(view_amy, ensure_ascii=False))

    def test_overview_collect_attaches_totals_to_sched_projects(self):
        """#1131：overview.collect 单次查库同步附挂 totals 到 projects 与 sched.projects（含不在 projects 的活跃调度项目）。"""
        now = time.time()
        fixtures.add_account("admin", "admin")
        fixtures.add_account("amy", "user")
        p_amy = _mk_project(self.tmp, "p-amy")
        PJ.set_owner("p-amy", "amy", "admin")
        OV._keep_usage(self.tmp / "overview", "h1", [
            {"t0": now - 7200, "t1": now - 3600, "min": 60.0, "name": "a1", "project": "p-amy",
             "root": "/r", "queue": "q", "gpus": ["GPU-0"], "rc": "0", "cards": 1.0, "gpu": "A100", "cpu_s": 3600.0},
            {"t0": now - 7200, "t1": now - 3600, "min": 60.0, "name": "x1", "project": "p-extra",
             "root": "/rx", "queue": "qx", "gpus": ["GPU-0"], "rc": "0", "cards": 2.0, "gpu": "H100", "cpu_s": 7200.0},
        ], now, {"GPU-0": 0})
        st = fixtures.fake_status(t=now)
        st["info"]["gpus"] = [{"i": 0, "uuid": "GPU-0", "name": "A100", "used": 10000, "total": 81920, "util": 50}]
        st["share"] = {"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": {"p-amy": 1.0, "p-extra": 2.0}, "run": []}
        st["running"] = [{"project": "p-extra", "name": "x_run", "t0": now - 1800, "gpus": ["GPU-0"],
                          "cards": 1.0, "cpu_s": 1800.0, "use": {"sus_s": 0.0}}]
        h_cfg = {"id": "h1", "label": "h1", "worker_home": "/w"}
        raw_out = (OV.SEP + "\n").join([json.dumps(st), "", "", f"{int(now)}\n1", "", "", ""])
        proj_amy = serve.Project(p_amy)
        with mock.patch.object(OV, "active_hosts", return_value=[h_cfg]), \
                mock.patch.object(OV, "user_hosts", return_value=[h_cfg]), \
                mock.patch.object(OV, "fetch", return_value=(raw_out, "")), \
                mock.patch.object(OV.LS, "decide", return_value="primary"):
            snap = OV.collect(serve.Overview([proj_amy]).proj_info(), use_ssh=False, write_html=False)
        self.assertIsNotNone(snap)
        by_sched = {p["id"]: p for p in snap["sched"]["projects"]}
        self.assertIn("p-amy", by_sched)
        self.assertIn("p-extra", by_sched)
        self.assertEqual(snap["projects"][0]["totals"]["gpu_h"], 1.0)
        self.assertEqual(by_sched["p-amy"]["totals"]["gpu_h"], 1.0)
        self.assertAlmostEqual(by_sched["p-extra"]["totals"]["gpu_h"], 2.5, places=2)
        self.assertEqual(by_sched["p-extra"]["totals"]["jobs"], 2)
        self.assertIsNot(snap["projects"][0]["totals"], by_sched["p-amy"]["totals"])
        # 未传 totals_map 时 sched_view 保持向后兼容，不强加多余键
        plain = OV.sched_view([fixtures.host_entry(h_cfg, st)], [{"id": "p-amy"}], now, {"weight": {}})
        self.assertNotIn("totals", plain["projects"][0])
        self.assertNotIn("totals_by_host", plain["projects"][0])
        self.assertEqual(by_sched["p-amy"]["totals_by_host"]["h1"]["gpu_h"], 1.0)
        self.assertAlmostEqual(by_sched["p-extra"]["totals_by_host"]["h1"]["gpu_h"], 2.5, places=2)

    def test_v3_to_v4_migration_preserves_history_and_readonly_degrades(self):
        """#1131：v3→v4 不改旧表 project_totals，仅按 usage.host 填充独立表 project_host_totals，幂等且未升级 v3 只读返回 {}。"""
        now = 1795140000.0
        dbp = DB.db_path()
        dbp.parent.mkdir(parents=True, exist_ok=True)
        DB.close_all()
        for p in (dbp, dbp.with_name(dbp.name + "-wal"), dbp.with_name(dbp.name + "-shm")):
            p.unlink(missing_ok=True)
        with closing(sqlite3.connect(dbp)) as conn:
            for step in (1, 2, 3):
                for stmt in DB._SCHEMA_STEPS[step]:
                    conn.execute(stmt)
            if not DB._has_usage_settled(conn):
                conn.execute("ALTER TABLE usage ADD COLUMN settled INTEGER NOT NULL DEFAULT 0")
            conn.execute("INSERT INTO store_meta VALUES ('schema_version', '3')")
            # 旧 v3 总计：p1 A100 10h（含已裁剪 7h + pub-1 2h + priv-1 1h），外加 1 条 settled=0 的 pub-1 1h
            conn.execute(
                "INSERT INTO project_totals(project, gpu, gpu_h, cpu_h, jobs, gpu_since, cpu_since) VALUES (?,?,?,?,?,?,?)",
                ("p1", "A100", 10.0, 20.0, 5, now - 40 * 86400, now - 40 * 86400),
            )
            r_pub = {"s": now - 7200, "t": now - 3600, "n": "j1", "p": "p1", "root": "/r", "queue": "q", "st": "done", "min": 120.0, "cards": 1.0, "gpu": "A100", "cpu_s": 7200.0}
            r_priv = {"s": now - 5400, "t": now - 3600, "n": "j2", "p": "p1", "root": "/r", "queue": "q", "st": "done", "min": 60.0, "cards": 1.0, "gpu": "A100", "cpu_s": 3600.0}
            r_un = {"s": now - 3600, "t": now - 1800, "n": "j3", "p": "p1", "root": "/r", "queue": "q", "st": "done", "min": 60.0, "cards": 1.0, "gpu": "A100", "cpu_s": 3600.0}
            for hid, row, st_f in (("pub-1", r_pub, 1), ("priv-1", r_priv, 1), ("pub-1", r_un, 0)):
                conn.execute(
                    "INSERT INTO usage(host, s, t, n, p, root, queue, payload, settled) VALUES (?,?,?,?,?,?,?,?,?)",
                    (hid, row["s"], row["t"], row["n"], row["p"], row["root"], row["queue"], json.dumps(row), st_f),
                )
            conn.commit()
        DB._INITIALIZED.clear()
        with mock.patch("labmon.lease.primary", return_value=False):
            self.assertAlmostEqual(DB.project_usage_totals(projects=["p1"])["p1"]["gpu_h"], 11.0, places=3)
            self.assertEqual(DB.project_usage_totals_by_host(projects=["p1"]), {})
        DB._ensure_db(dbp)
        with closing(sqlite3.connect(dbp)) as conn:
            self.assertEqual(conn.execute("SELECT val FROM store_meta WHERE key='schema_version'").fetchone(), (str(DB.SCHEMA_VERSION),))
            pt_cols = [r[1] for r in conn.execute("PRAGMA table_info(project_totals)").fetchall()]
            self.assertNotIn("host", pt_cols, "旧表 project_totals 必须保持原结构不变")
            hrows = {(h, g): (gh, ch, j) for h, g, gh, ch, j in conn.execute(
                "SELECT host, gpu, gpu_h, cpu_h, jobs FROM project_host_totals WHERE project='p1'"
            ).fetchall()}
            DB._migrate_project_host_totals_v4_in_tx(conn)  # 幂等重跑
        self.assertEqual(hrows, {("pub-1", "A100"): (3.0, 3.0, 2), ("priv-1", "A100"): (1.0, 1.0, 1)})
        tot_all, tot_bh = DB.project_usage_totals_pair(projects=["p1"])
        self.assertAlmostEqual(tot_all["p1"]["gpu_h"], 11.0, places=3)
        self.assertEqual(set(tot_bh["p1"]), {"pub-1", "priv-1"})
        self.assertAlmostEqual(tot_bh["p1"]["pub-1"]["gpu_h"], 3.0, places=3)

    def test_v3_rollback_sql_compatibility_and_tiny_multicard_preservation(self):
        """#1131 P1-1/P2-5：v4 建库双写后兼容 v3 旧 SQL 写入与删除零报错；微量混卡副桶迁移与重校准不丢失。"""
        now = 1795140000.0
        s1, s2 = now - 7200, now - 3600
        DB.keep_usage("pub-1", [
            {"s": s1, "t": s1 + 6, "n": "t1", "p": "p-tiny", "root": "/r", "queue": "q", "st": "done",
             "min": 0.1, "cards": 0.001, "gpu": "A100", "gpu_models": {"A100": 1, "L40": 1}},
            {"s": s2, "t": s2 + 6, "n": "t2", "p": "p-tiny", "root": "/r", "queue": "q", "st": "done",
             "min": 0.1, "cards": 0.001, "gpu": "A100", "gpu_models": {"A100": 1, "L40": 1}},
        ], t=now, keep_s=30 * 86400)
        DB.keep_usage("priv-1", [
            {"s": s1, "t": s1 + 3600, "n": "p1", "p": "p-tiny", "root": "/r", "queue": "q", "st": "done",
             "min": 60.0, "cards": 1.0, "gpu": "RTX 4090"},
        ], t=now, keep_s=30 * 86400)
        # 删除 t1 触发重校准：t2 的微量主/副卡型桶（各 ~8.33e-7 GPU·h）与 gpu_since 必须保留
        DB.drop_usage_rows("pub-1", {(round(s1), "t1", "/r", "q")})
        with closing(sqlite3.connect(DB.db_path())) as conn:
            sub = conn.execute(
                "SELECT gpu, gpu_h, gpu_since FROM project_host_totals WHERE project='p-tiny' AND host='pub-1' ORDER BY gpu"
            ).fetchall()
            self.assertEqual([r[0] for r in sub], ["A100", "L40"])
            self.assertTrue(all(r[1] > 0 and int(r[2]) == int(s2) for r in sub))
            # 模拟回退 v3 旧代码仅按 (project, gpu) UPSERT/UPDATE/DELETE project_totals，绝不报 ON CONFLICT 或误删 project_host_totals
            conn.execute(
                "INSERT INTO project_totals(project, gpu, gpu_h, cpu_h, jobs, gpu_since, cpu_since) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(project, gpu) DO UPDATE SET gpu_h = project_totals.gpu_h + excluded.gpu_h",
                ("p-tiny", "A100", 1.0, 0.0, 1, s2, None),
            )
            conn.execute("DELETE FROM project_totals WHERE project='p-tiny' AND gpu='RTX 4090'")
            conn.commit()
            still = conn.execute("SELECT COUNT(*) FROM project_host_totals WHERE project='p-tiny' AND host='priv-1'").fetchone()
            self.assertEqual(still, (1,))

    def test_raw_precision_host_merge_and_dirty_empty_bucket_isolation(self):
        """#1131 P2-3/P2-6：两台可见主机各 0.000416667 GPU·h 合并与全量严格一致（0.001）；空桶脏字段不污染合并。"""
        now = 1795140000.0
        # 每台 0.025 min * 1 card = 0.0004166667 GPU·h（单机 round(..., 3) 为 0.0，两机合计 0.0008333 -> 0.001）
        for hid in ("pub-a", "pub-b"):
            DB.keep_usage(hid, [
                {"s": now - 600, "t": now - 598, "n": f"j_{hid}", "p": "p-micro", "root": "/r", "queue": "q",
                 "st": "done", "min": 0.025, "cards": 1.0, "gpu": "A100", "cpu_s": 0.0},
            ], t=now, keep_s=30 * 86400)
        tot_all, tot_bh = DB.project_usage_totals_pair(projects=["p-micro"])
        merged = DB.merge_project_totals(tot_bh["p-micro"].values())
        self.assertEqual(tot_all["p-micro"]["gpu_h"], 0.001)
        self.assertEqual(merged["gpu_h"], 0.001)
        self.assertEqual(merged["by_gpu"], [{"gpu": "A100", "gpu_h": 0.001}])
        # 空桶携带脏 gpu_since / cpu_since / by_gpu 绝不污染有效桶合并
        dirty_empty = {"gpu_h": 0.0, "cpu_h": 0.0, "jobs": 0, "gpu_since": 5, "cpu_since": 6, "by_gpu": [{"gpu": "X", "gpu_h": 9.0}]}
        real_b = {"gpu_h": 2.0, "cpu_h": 4.0, "jobs": 1, "gpu_since": 1790000000, "cpu_since": 1790000000, "by_gpu": [{"gpu": "A6000", "gpu_h": 2.0}]}
        clean_m = DB.merge_project_totals([dirty_empty, real_b])
        self.assertEqual((clean_m["gpu_h"], clean_m["gpu_since"], clean_m["cpu_since"]), (2.0, 1790000000, 1790000000))
        self.assertEqual(clean_m["by_gpu"], [{"gpu": "A6000", "gpu_h": 2.0}])
        self.assertEqual(DB.clone_project_totals(dirty_empty), {"gpu_h": 0.0, "cpu_h": 0.0, "jobs": 0})

    def test_multihost_write_replace_recalibrate_and_merge(self):
        """#1131：同项目跨多主机写入/替换/删行重校准互不干扰，by_host 与 merge_project_totals 精确合并。"""
        now = 1795140000.0
        s1, s2 = now - 10800, now - 7200
        DB.keep_usage("pub-1", [
            {"s": s1, "t": s1 + 3600, "n": "a1", "p": "pm", "root": "/r", "queue": "q", "st": "done", "min": 60.0, "cards": 1.0, "gpu": "A6000", "cpu_s": 3600.0},
            {"s": s2, "t": s2 + 3600, "n": "a2", "p": "pm", "root": "/r", "queue": "q", "st": "done", "min": 60.0, "cards": 2.0, "gpu": "A6000", "cpu_s": 7200.0},
        ], t=now, keep_s=30 * 86400)
        DB.keep_usage("priv-1", [
            {"s": s1, "t": s1 + 3600, "n": "b1", "p": "pm", "root": "/r", "queue": "q", "st": "done", "min": 60.0, "cards": 4.0, "gpu": "RTX 4090", "cpu_s": 14400.0},
        ], t=now, keep_s=30 * 86400)
        # 删除 pub-1 最早行 a1 仅重校准 pub-1，绝不影响 priv-1 的 gpu_since
        DB.drop_usage_rows("pub-1", {(round(s1), "a1", "/r", "q")})
        st = fixtures.fake_status(t=now)
        st["info"]["gpus"] = [{"i": 0, "uuid": "G0", "name": "A100", "used": 10000, "total": 81920, "util": 50}]
        st["running"] = [{"project": "pm", "name": "r1", "t0": now - 1800, "gpus": ["G0"], "cards": 1.0, "cpu_s": 1800.0}]
        h_pub2 = fixtures.host_entry({"id": "pub-2"}, st)
        h_pub2["worker_up"] = True
        bh = DB.project_usage_totals_by_host(projects=["pm"], hosts=[h_pub2], now=now)["pm"]
        self.assertEqual((bh["pub-1"]["gpu_h"], bh["pub-1"]["gpu_since"]), (2.0, int(s2)))
        self.assertEqual((bh["priv-1"]["gpu_h"], bh["priv-1"]["gpu_since"]), (4.0, int(s1)))
        self.assertAlmostEqual(bh["pub-2"]["gpu_h"], 0.5, places=3)
        merged = DB.merge_project_totals([bh["pub-1"], bh["pub-2"]])
        self.assertEqual((merged["gpu_h"], merged["cpu_h"], merged["jobs"], merged["gpu_since"]), (2.5, 2.5, 2, int(s2)))
        self.assertEqual(merged["by_gpu"], [{"gpu": "A6000", "gpu_h": 2.0}, {"gpu": "A100", "gpu_h": 0.5}])
