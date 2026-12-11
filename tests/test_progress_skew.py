"""#980：多阶段 PROGRESS 刻度与耗时失衡导致的线性 ETA 偏斜治理回归测试。"""
from __future__ import annotations

import datetime
import json
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from labmon import collect as C  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import overview as OV  # noqa: E402
from labmon import waits as WA  # noqa: E402
from labmon import worker as W  # noqa: E402
from labmon.worker import pure as P  # noqa: E402
from tests.sizes import SmallTest  # noqa: E402


class ProgressSkewPureTest(SmallTest):
    """pure.analyze_progress_skew 与 pure.clamp_progress_eta 唯一实现边界测试。"""

    def test_cold_start_under_min_samples_never_clamps_or_flags(self):
        rows = [
            {"run": 1, "min": 80.0, "end": 0.4945, "proj_r": 2.0},
            {"run": 2, "min": 81.0, "end": 0.4945, "proj_r": 1.98},
        ]
        sk = C.analyze_progress_skew(rows)
        self.assertFalse(sk["skew_confirmed"])
        self.assertFalse(sk["clean"])
        rem, hit = P.clamp_progress_eta(75 * 60, 85 * 60, 80 * 60, 81 * 60, 2, skew_confirmed=False)
        self.assertFalse(hit)
        self.assertEqual(rem, 85 * 60)

    def test_confirmed_skew_clamps_90_of_182_into_hist_range(self):
        rows = [
            {"run": 1, "min": 78.0, "end": 0.4945, "proj_r": None},
            {"run": 2, "min": 80.0, "end": 0.4945, "proj_r": None},
            {"run": 3, "min": 82.0, "end": 0.4945, "proj_r": None},
        ]
        sk = C.analyze_progress_skew(rows)
        self.assertTrue(sk["skew_confirmed"])
        self.assertFalse(sk["clean"])
        rem, hit = P.clamp_progress_eta(75 * 60, 85 * 60, sk["med_s"], sk["max_s"], sk["n"], skew_confirmed=True)
        self.assertTrue(hit)
        self.assertLessEqual(rem, 18 * 60)
        self.assertGreaterEqual(rem, 5 * 60)

    def test_tail_jump_confirmed_and_recovers_after_two_normal_runs(self):
        rows = [
            {"run": 1, "min": 79.0, "end": 1.0, "proj_r": 1.95},
            {"run": 2, "min": 80.0, "end": 1.0, "proj_r": 1.98},
            {"run": 3, "min": 81.0, "end": 1.0, "proj_r": 2.02},
        ]
        self.assertTrue(C.analyze_progress_skew(rows)["skew_confirmed"])
        rows.append({"run": 4, "min": 80.0, "end": 1.0, "proj_r": 1.02})
        self.assertTrue(C.analyze_progress_skew(rows)["skew_confirmed"])
        rows.append({"run": 5, "min": 80.0, "end": 1.0, "proj_r": 1.01})
        self.assertFalse(C.analyze_progress_skew(rows)["skew_confirmed"])

    def test_clean_uniform_slow_task_is_never_clamped(self):
        rows = [
            {"run": 1, "min": 78.0, "end": 1.0, "proj_r": 1.01},
            {"run": 2, "min": 80.0, "end": 1.0, "proj_r": 0.99},
            {"run": 3, "min": 82.0, "end": 1.0, "proj_r": 1.02},
        ]
        sk = C.analyze_progress_skew(rows)
        self.assertFalse(sk["skew_confirmed"])
        self.assertTrue(sk["clean"])
        rem, hit = P.clamp_progress_eta(
            40 * 60, 120 * 60, sk["med_s"], sk["max_s"], sk["n"],
            skew_confirmed=sk["skew_confirmed"], clean_progress_hist=sk["clean"],
        )
        self.assertFalse(hit)
        self.assertEqual(rem, 120 * 60)

    def test_fallback_without_prog_hist_respects_elapsed_guard(self):
        rem_early, hit_early = P.clamp_progress_eta(40 * 60, 120 * 60, 80 * 60, 84 * 60, 4)
        self.assertTrue(hit_early)
        self.assertLessEqual(rem_early, 65 * 60)
        rem_late, hit_late = P.clamp_progress_eta(76 * 60, 60 * 60, 80 * 60, 84 * 60, 4)
        self.assertFalse(hit_late)
        self.assertEqual(rem_late, 60 * 60)


class ProgressSkewIntegrationTest(SmallTest):
    """看板 collect.build + overview._to_worker + worker.run_end + waits 端到端测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self._env = mock.patch.dict("os.environ", {
            "LABMON_STATE": str(self.d / "state"),
            "LABMON_HOSTS": str(self.d / "hosts.toml"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        })
        self._env.start()
        (self.d / "hosts.toml").write_text("", encoding="utf-8")

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()

    def _cfg(self) -> dict:
        return {
            "id": "p-skew", "title": "Skew Test", "interval": 60, "refresh": 60,
            "history_hours": 24, "hide_done_hours": 24,
            "hosts": [{"id": "h1", "label": "S1", "ssh": "u@192.0.2.1", "transport": "ssh",
                       "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"}],
            "queues": [{"id": "q1", "name": "车道 1", "host": "h1", "type": "gpu_queue",
                        "discover": False, "root": "/data/p", "jobs": "jobs.txt"}],
            "groups": [], "auto_groups": False, "markers": [],
            "alerts": {"stale_min": 5, "log_silent_min": 60, "gpu_idle_util": 5, "gpu_idle_min": 30},
        }

    def _ts_str(self, ts: float) -> str:
        return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S+0000")

    def _probe(self, t: float, jobs: list[str], marks: dict, cur: list[dict], log_tail: list[str]) -> dict:
        return {"h1": ({
            "t": t, "gpus": [{"i": 0, "util": 80, "mem_used": 4000, "mem_total": 24000}],
            "mem": {"used": 8, "total": 64}, "disk": {}, "checks": {},
            "queues": {"q1": {
                "jobs": [{"name": n, "est_min": 80} for n in jobs],
                "marks": marks, "current": cur, "log_tail": log_tail,
                "lock_alive": True, "paused": None, "worker": None,
            }},
        }, None)}

    def _run_finished_batch(self, cfg: dict, out: Path, now: float, names: list[str], end_prog: str) -> tuple[dict, list[str]]:
        marks, log_tail = {}, []
        k_s, n_s = end_prog.split()[-1].split("/")
        k_end, n_tot = int(k_s), int(n_s)
        k2 = min(k_end, max(2, int(n_tot * 0.80)))
        k1 = max(1, k2 // 2)
        t_k2 = int(80 * 60 * (k2 / k_end)) if k_end > 0 else 75 * 60
        t_k1 = max(60, t_k2 // 2)
        for i, n in enumerate(names):
            t0 = now - 80 * 60 + i * 5
            t1 = t0 + 80 * 60
            log_tail.append(f"{self._ts_str(t0)} 开始 {n}")
            for dt, kv in ((t_k1, k1), (min(t_k2, 79 * 60), k2)):
                cur = [{"name": n, "t0": t0, "alive": True, "progress_line": f"PROGRESS {kv}/{n_tot}", "log_mtime": t0 + dt}]
                C.build(cfg, self._probe(now, names, dict(marks), cur, list(log_tail)), out, {"ok": True})
            marks[f"{n}.done"] = t1
            log_tail.append(f"{self._ts_str(t1)} 完成 {n}")
            C.build(cfg, self._probe(now, names, dict(marks), [], list(log_tail)), out, {"ok": True})
        return marks, log_tail

    def test_collect_clamps_90_182_skew_and_emits_throttled_alert(self):
        cfg, out = self._cfg(), self.d / "out_skew"
        now = time.time()
        done_jobs = ["train_seed0", "train_seed1", "train_seed2"]
        marks, log_tail = self._run_finished_batch(cfg, out, now, done_jobs, "PROGRESS 90/182")
        run_t0 = now - 75 * 60
        all_jobs = done_jobs + ["train_seed3"]
        log_tail.append(f"{self._ts_str(run_t0)} 开始 train_seed3")
        c1 = [{"name": "train_seed3", "t0": run_t0, "alive": True, "progress_line": "PROGRESS 45/182", "log_mtime": now - 35 * 60}]
        c2 = [{"name": "train_seed3", "t0": run_t0, "alive": True, "progress_line": "PROGRESS 85/182", "log_mtime": now}]
        C.build(cfg, self._probe(now, all_jobs, marks, c1, log_tail), out, {"ok": True})
        snap = C.build(cfg, self._probe(now, all_jobs, marks, c2, log_tail), out, {"ok": True})
        j3 = next(j for j in snap["jobs"] if j["id"] == "train_seed3")
        self.assertEqual(j3["eta_source"], "进度（按历史校验）")
        self.assertFalse(C.eta_by_progress(j3["eta_source"]))
        self.assertLessEqual(j3["remaining_min"], 18.0)
        al = [a for a in snap["alerts"] if a["key"] == "progress_skew:q1:train"]
        self.assertEqual(len(al), 1)
        self.assertEqual(al[0]["to"], "agent")
        sf = self.d / "wait_state.json"
        self.assertEqual(WA._new_alerts(sf, {al[0]["key"]: al[0]["msg"]}, now), ["progress_skew:q1:train"])
        self.assertEqual(WA._new_alerts(sf, {al[0]["key"]: al[0]["msg"]}, now + 300), [])

    def test_collect_and_worker_preserve_uniform_slow_task(self):
        cfg, out = self._cfg(), self.d / "out_slow"
        now = time.time()
        done_jobs = ["eval_seed0", "eval_seed1", "eval_seed2"]
        marks, log_tail = self._run_finished_batch(cfg, out, now, done_jobs, "PROGRESS 100/100")
        run_t0 = now - 40 * 60
        all_jobs = done_jobs + ["eval_seed3"]
        log_tail.append(f"{self._ts_str(run_t0)} 开始 eval_seed3")
        c1 = [{"name": "eval_seed3", "t0": run_t0, "alive": True, "progress_line": "PROGRESS 12/100", "log_mtime": now - 20 * 60}]
        c2 = [{"name": "eval_seed3", "t0": run_t0, "alive": True, "progress_line": "PROGRESS 25/100", "log_mtime": now}]
        C.build(cfg, self._probe(now, all_jobs, marks, c1, log_tail), out, {"ok": True})
        snap = C.build(cfg, self._probe(now, all_jobs, marks, c2, log_tail), out, {"ok": True})
        j3 = next(j for j in snap["jobs"] if j["id"] == "eval_seed3")
        self.assertTrue(C.eta_by_progress(j3["eta_source"]))
        self.assertTrue(j3.get("eta_verified"))
        self.assertGreater(j3["remaining_min"], 100.0)
        self.assertFalse(any(a["key"].startswith("progress_skew:") for a in snap["alerts"]))

    def test_worker_same_dur_and_run_end_clamp_vs_verified(self):
        hist = [
            {"project": "p1", "name": "run_seed0", "gpu": "A100", "rc": "0", "min": 78.0, "est_min": 80, "t": 1000, "conc": 1},
            {"project": "p1", "name": "run_seed1", "gpu": "A100", "rc": "0", "min": 80.0, "est_min": 80, "t": 2000, "conc": 1},
            {"project": "p1", "name": "run_seed2", "gpu": "A100", "rc": "0", "min": 82.0, "est_min": 80, "t": 3000, "conc": 1},
        ]
        d = W.duration(hist, {"name": "run_seed3", "project": "p1", "est_min": 80}, model="A100", k=1, host="h1")
        self.assertEqual(d["hist_n"], 3)
        self.assertEqual(d["hist_max"], 82.0)
        with mock.patch.object(W, "HOME", str(self.d / "wh")):
            w = W.Worker("h1", str(self.d / "wh"))
            w.hist = hist
            w.info = {"gpus": [{"uuid": "GPU-0", "name": "A100"}]}
            j = {"name": "run_seed3", "project": "p1", "kind": "slot", "t0": 10000.0, "gpus": ["GPU-0"], "est_min": 80}
            now = 10000.0 + 40 * 60
            Path(w.p.eta).parent.mkdir(parents=True, exist_ok=True)
            Path(w.p.eta).write_text(json.dumps({"t": now, "jobs": {"p1|run_seed3": 10000.0 + 160 * 60}, "prog": ["p1|run_seed3"]}), encoding="utf-8")
            w.load_eta()
            end_clamped = w.run_end(j, now)
            self.assertLessEqual(end_clamped, 10000.0 + 105 * 60)
            Path(w.p.eta).write_text(json.dumps({"t": now + 1, "jobs": {"p1|run_seed3": 10000.0 + 160 * 60}, "prog": ["p1|run_seed3"], "verified": ["p1|run_seed3"]}), encoding="utf-8")
            w.eta_m = None
            w.load_eta()
            self.assertEqual(w.run_end(j, now), 10000.0 + 160 * 60)

    def test_overview_to_worker_propagates_verified_flag(self):
        projects = [{"id": "p1", "running": [
            {"id": "eval_seed3", "eta_ts": 10000.0 + 160 * 60, "eta_source": "近期速度", "eta_verified": True},
            {"id": "train_seed3", "eta_ts": 10000.0 + 90 * 60, "eta_source": "进度（按历史校验）"},
        ]}]
        _, for_host = OV._to_worker(projects, 10000.0, {}, {}, pool_map={})
        out = for_host({"id": "h1", "transport": "ssh", "ssh": "u@192.0.2.1"})
        eta_doc = out["eta.json"]
        self.assertIn("p1|eval_seed3", eta_doc["prog"])
        self.assertEqual(eta_doc["verified"], ["p1|eval_seed3"])
        self.assertNotIn("p1|train_seed3", eta_doc["prog"])

    def test_window_eviction_never_reingests_old_done_or_wipes_skew(self):
        cfg, out = self._cfg(), self.d / "out_win"
        now = time.time()
        names = [f"win_seed{i}" for i in range(15)]
        marks, log_tail = self._run_finished_batch(cfg, out, now, names, "PROGRESS 90/182")
        for _ in range(3):
            snap = C.build(cfg, self._probe(now, names, dict(marks), [], list(log_tail)), out, {"ok": True})
        st = C.load_json(out / ".labmon" / "state.json", {})
        rows = st["prog_hist"]["win"]
        self.assertEqual(len(rows), C.PROG_HIST_KEEP)
        self.assertTrue(all(r.get("end") is None and (r.get("proj_r") or 0) > 1.4 for r in rows))
        self.assertIn("progress_skew:q1:win", [a["key"] for a in snap["alerts"]])

    def test_heterogeneous_fast_host_history_never_clamps_slow_host(self):
        cfg, out, now = self._cfg(), self.d / "out_het", time.time()
        done_fast = ["het_seed0", "het_seed1", "het_seed2"]
        marks, log_tail = self._run_finished_batch(cfg, out, now, done_fast, "PROGRESS 90/182")
        cfg["hosts"].append({"id": "h2", "label": "S2", "ssh": "u@192.0.2.2", "transport": "ssh",
                             "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"})
        cfg["queues"].append({"id": "q2", "name": "车道 2", "host": "h2", "type": "gpu_queue",
                              "discover": False, "root": "/data/p", "jobs": "jobs2.txt"})
        run_t0 = now - 80 * 60
        slow_log = [f"{self._ts_str(run_t0)} 开始 het_seed3"]
        def _two_probe(cur_slow: list[dict]) -> dict:
            p = self._probe(now, done_fast, marks, [], log_tail)
            p["h2"] = ({"t": now, "gpus": [{"i": 0, "util": 80, "mem_used": 4000, "mem_total": 16000}],
                        "mem": {"used": 8, "total": 64}, "disk": {}, "checks": {},
                        "queues": {"q2": {"jobs": [{"name": "het_seed3", "est_min": 160}], "marks": {},
                                          "current": cur_slow, "log_tail": slow_log, "lock_alive": True,
                                          "paused": None, "worker": {"dur": {"het_seed3": {"min": 160.0, "src": "换算", "same": False}}}}}}, None)
            return p
        C.build(cfg, _two_probe([{"name": "het_seed3", "t0": run_t0, "alive": True, "progress_line": "PROGRESS 25/100", "log_mtime": now - 40 * 60}]), out, {"ok": True})
        snap = C.build(cfg, _two_probe([{"name": "het_seed3", "t0": run_t0, "alive": True, "progress_line": "PROGRESS 50/100", "log_mtime": now}]), out, {"ok": True})
        j3 = next(j for j in snap["jobs"] if j["id"] == "het_seed3")
        self.assertTrue(C.eta_by_progress(j3["eta_source"]))
        self.assertGreater(j3["remaining_min"], 70.0)

    def test_same_second_parallel_jobs_all_kept_and_recovery_clears_skew(self):
        cfg, out = self._cfg(), self.d / "out_par"
        now = time.time()
        all_names = [f"par_seed{i}" for i in range(5)]
        t_skew = now - 4800
        marks, log_tail = {}, []
        log_tail.extend(f"{self._ts_str(t_skew)} 开始 {n}" for n in all_names[:3])
        for dt, pr in ((2400, "PROGRESS 45/182"), (4700, "PROGRESS 90/182")):
            cur_s = [{"name": n, "t0": t_skew, "alive": True, "progress_line": pr, "log_mtime": t_skew + dt} for n in all_names[:3]]
            C.build(cfg, self._probe(now, all_names, dict(marks), cur_s, list(log_tail)), out, {"ok": True})
        for n in all_names[:3]:
            marks[f"{n}.done"] = t_skew + 4800
            log_tail.append(f"{self._ts_str(t_skew + 4800)} 完成 {n}")
        snap1 = C.build(cfg, self._probe(now, all_names, dict(marks), [], list(log_tail)), out, {"ok": True})
        self.assertIn("progress_skew:q1:par", [a["key"] for a in snap1["alerts"]])
        t_ok = now - 100
        log_tail.extend(f"{self._ts_str(t_ok)} 开始 {n}" for n in all_names[3:])
        for dt, pr in ((30, "PROGRESS 25/100"), (60, "PROGRESS 50/100")):
            cur_ok = [{"name": n, "t0": t_ok, "alive": True, "progress_line": pr, "log_mtime": t_ok + dt} for n in all_names[3:]]
            C.build(cfg, self._probe(now, all_names, dict(marks), cur_ok, list(log_tail)), out, {"ok": True})
        for n in all_names[3:]:
            marks[f"{n}.done"] = t_ok + 120
            log_tail.append(f"{self._ts_str(t_ok + 120)} 完成 {n}")
        snap2 = C.build(cfg, self._probe(now, all_names, dict(marks), [], list(log_tail)), out, {"ok": True})
        st = C.load_json(out / ".labmon" / "state.json", {})
        self.assertEqual(len(st["prog_hist"]["par"]), 5)
        self.assertFalse(any(a["key"] == "progress_skew:q1:par" for a in snap2["alerts"]))

    def test_interval_sampling_linear_task_50_of_100_never_false_skews(self):
        cfg, out, now = self._cfg(), self.d / "out_lin", time.time()
        names = ["linear_seed0", "linear_seed1", "linear_seed2"]
        marks, log_tail = {}, []
        for i, n in enumerate(names):
            t0 = now - 120 + i * 2
            log_tail.append(f"{self._ts_str(t0)} 开始 {n}")
            for dt, pr in ((30, "PROGRESS 25/100"), (60, "PROGRESS 50/100")):
                cur = [{"name": n, "t0": t0, "alive": True, "progress_line": pr, "log_mtime": t0 + dt}]
                C.build(cfg, self._probe(now, names, dict(marks), cur, list(log_tail)), out, {"ok": True})
            marks[f"{n}.done"] = t0 + 120
            log_tail.append(f"{self._ts_str(t0 + 120)} 完成 {n}")
            snap = C.build(cfg, self._probe(now, names, dict(marks), [], list(log_tail)), out, {"ok": True})
        st = C.load_json(out / ".labmon" / "state.json", {})
        rows = st["prog_hist"]["linear"]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["end"] is None and 0.9 <= r["proj_r"] <= 1.1 for r in rows))
        sk = C.analyze_progress_skew(rows)
        self.assertFalse(sk["skew_confirmed"])
        self.assertTrue(sk["clean"])
        self.assertFalse(any(a["key"].startswith("progress_skew:") for a in snap["alerts"]))

    def test_interval_sampling_linear_recovery_clears_existing_skew(self):
        cfg, out, now = self._cfg(), self.d / "out_rec", time.time()
        skew_names = ["rec_seed0", "rec_seed1", "rec_seed2"]
        marks, log_tail = self._run_finished_batch(cfg, out, now, skew_names, "PROGRESS 90/182")
        all_names = skew_names + ["rec_seed3", "rec_seed4"]
        snap1 = C.build(cfg, self._probe(now, all_names, dict(marks), [], list(log_tail)), out, {"ok": True})
        self.assertIn("progress_skew:q1:rec", [a["key"] for a in snap1["alerts"]])
        for i, n in enumerate(["rec_seed3", "rec_seed4"]):
            t0 = now - 100 + i * 5
            log_tail.append(f"{self._ts_str(t0)} 开始 {n}")
            for dt, pr in ((30, "PROGRESS 25/100"), (60, "PROGRESS 50/100")):
                cur = [{"name": n, "t0": t0, "alive": True, "progress_line": pr, "log_mtime": t0 + dt}]
                C.build(cfg, self._probe(now, all_names, dict(marks), cur, list(log_tail)), out, {"ok": True})
            marks[f"{n}.done"] = t0 + 120
            log_tail.append(f"{self._ts_str(t0 + 120)} 完成 {n}")
            snap2 = C.build(cfg, self._probe(now, all_names, dict(marks), [], list(log_tail)), out, {"ok": True})
        self.assertFalse(any(a["key"] == "progress_skew:q1:rec" for a in snap2["alerts"]))

    def test_multistage_heavy_head_tail_jump_detected_and_clamped(self):
        cfg, out, now = self._cfg(), self.d / "out_jump", time.time()
        done_jobs = ["jump_seed0", "jump_seed1", "jump_seed2"]
        marks, log_tail = {}, []
        for i, n in enumerate(done_jobs):
            t0 = now - 80 * 60 + i * 5
            log_tail.append(f"{self._ts_str(t0)} 开始 {n}")
            c1 = [{"name": n, "t0": t0, "alive": True, "progress_line": "PROGRESS 45/182", "log_mtime": t0 + 40 * 60}]
            c2 = [{"name": n, "t0": t0, "alive": True, "progress_line": "PROGRESS 85/182", "log_mtime": t0 + 75 * 60}]
            C.build(cfg, self._probe(now, done_jobs, dict(marks), c1, list(log_tail)), out, {"ok": True})
            C.build(cfg, self._probe(now, done_jobs, dict(marks), c2, list(log_tail)), out, {"ok": True})
            marks[f"{n}.done"] = t0 + 80 * 60
            log_tail.append(f"{self._ts_str(t0 + 80 * 60)} 完成 {n}")
            C.build(cfg, self._probe(now, done_jobs, dict(marks), [], list(log_tail)), out, {"ok": True})
        rows = C.load_json(out / ".labmon" / "state.json", {})["prog_hist"]["jump"]
        self.assertTrue(all(r["end"] is None and r["proj_r"] >= 1.8 for r in rows))
        run_t0, all_jobs = now - 75 * 60, done_jobs + ["jump_seed3"]
        log_tail.append(f"{self._ts_str(run_t0)} 开始 jump_seed3")
        C.build(cfg, self._probe(now, all_jobs, marks, [{"name": "jump_seed3", "t0": run_t0, "alive": True, "progress_line": "PROGRESS 45/182", "log_mtime": now - 35 * 60}], log_tail), out, {"ok": True})
        snap = C.build(cfg, self._probe(now, all_jobs, marks, [{"name": "jump_seed3", "t0": run_t0, "alive": True, "progress_line": "PROGRESS 85/182", "log_mtime": now}], log_tail), out, {"ok": True})
        j3 = next(j for j in snap["jobs"] if j["id"] == "jump_seed3")
        self.assertEqual(j3["eta_source"], "进度（按历史校验）")
        self.assertLessEqual(j3["remaining_min"], 18.0)

    def test_ordinary_log_output_without_progress_change_never_inflates_proj_r(self):
        cfg, out, now = self._cfg(), self.d / "out_log_only", time.time()
        names = ["logonly_seed0", "logonly_seed1", "logonly_seed2"]
        marks, log_tail = {}, []
        for i, n in enumerate(names):
            t0 = now - 120 + i * 2
            log_tail.append(f"{self._ts_str(t0)} 开始 {n}")
            for dt, pr in ((30, "PROGRESS 25/100"), (60, "PROGRESS 50/100"), (110, "PROGRESS 50/100")):
                cur = [{"name": n, "t0": t0, "alive": True, "progress_line": pr, "log_mtime": t0 + dt}]
                C.build(cfg, self._probe(now, names, dict(marks), cur, list(log_tail)), out, {"ok": True})
            marks[f"{n}.done"] = t0 + 120
            log_tail.append(f"{self._ts_str(t0 + 120)} 完成 {n}")
            snap = C.build(cfg, self._probe(now, names, dict(marks), [], list(log_tail)), out, {"ok": True})
        rows = C.load_json(out / ".labmon" / "state.json", {})["prog_hist"]["logonly"]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["end"] is None and 0.95 <= r["proj_r"] <= 1.05 for r in rows))
        self.assertFalse(any(a["key"].startswith("progress_skew:") for a in snap["alerts"]))

    def test_p1_1_lane_migration_and_cpu_only_never_cross_clamp(self):
        # 路径 A：清单从 h1 搬迁至 h2 后，h1 上跑完的历史任务绝不误归为 host="h2"
        cfg, out, now = self._cfg(), self.d / "out_mig", time.time()
        done_jobs = ["mig_seed0", "mig_seed1", "mig_seed2"]
        marks, log_tail = self._run_finished_batch(cfg, out, now, done_jobs, "PROGRESS 90/182")
        cfg["hosts"] = [{"id": "h2", "label": "S2", "ssh": "u@192.0.2.2", "transport": "ssh",
                         "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"}]
        cfg["queues"][0]["host"] = "h2"
        p_h2 = {"h2": self._probe(now, done_jobs + ["mig_seed3"], marks, [], log_tail)["h1"]}
        C.build(cfg, p_h2, out, {"ok": True})
        rows = C.load_json(out / ".labmon" / "state.json", {})["prog_hist"]["mig"]
        self.assertTrue(all(r.get("host") == "h1" for r in rows))
        # 路径 B：纯 CPU 历史（gpu=None）跨主机 h1 -> h2 不得输出 hist_n/hist_max，同机 h1 正常输出
        cpu_hist = [{"project": "p1", "name": f"cpu_seed{i}", "host": "h1", "gpu": None, "rc": "0",
                     "min": 80.0, "est_min": 80, "t": 1000 + i, "conc": 1} for i in range(3)]
        d_other = W.duration(cpu_hist, {"name": "cpu_seed3", "project": "p1", "est_min": 80, "ngpu": 0}, model=None, k=1, host="h2")
        d_same = W.duration(cpu_hist, {"name": "cpu_seed3", "project": "p1", "est_min": 80, "ngpu": 0}, model=None, k=1, host="h1")
        self.assertNotIn("hist_n", d_other)
        self.assertEqual(d_same["hist_n"], 3)

    def test_p1_2_ephemeral_backfilled_progress_never_treated_as_end(self):
        t0 = 1_800_000_000.0
        prev_jobs = EP._norm_jobs(
            [{"id": "eph_seed0", "status": "running", "start_ts": t0, "progress": [50, 100]}],
            {}, offset=0.0, t=t0 + 60,
        )
        done_jobs = EP._norm_jobs(
            [{"id": "eph_seed0", "status": "done", "start_ts": t0, "end_ts": t0 + 120}],
            {prev_jobs[0]["id"]: prev_jobs[0]}, offset=0.0, t=t0 + 120,
        )
        self.assertTrue(done_jobs[0].get("progress_backfilled"))
        _, parsed = C.parse_ephemeral_queue({"online": True, "jobs": done_jobs}, t0 + 120)
        self.assertEqual(parsed[0]["progress"], [50, 100])
        self.assertTrue(parsed[0].get("progress_backfilled"))
        work = {"segs": {}, "prog_hist": {}, "skew_alerts": {}}
        parsed[0]["actual_min"] = 2.0
        C._record_prog_hist(parsed[0], "q1/eph_seed0", "q1", "Colab", work, t0 + 120, True)
        self.assertIsNone(work["prog_hist"]["eph"][0]["end"])

    def test_p1_3_suspend_between_samples_excluded_from_proj_r(self):
        t0 = 1_800_000_000.0
        work = {"prog": {}, "segs": {}, "multi": set(), "susp": {}, "ratios": {}, "prog_hist": {}, "skew_alerts": {}, "lane_host": {"q1": "h1"}}
        def _step(ts: float, pr: list[int], sus: bool = False):
            j = {"id": "sus_seed0", "lane": "q1", "status": "running", "start_ts": t0, "est_min": 2,
                 "hold": False, "group": None, "dur": None, "plan": None, "progress": pr,
                 "log_mtime": ts if not sus else t0 + 30, "suspended": sus}
            C._job_times(j, "q1", "p1", {"log_silent_min": 60}, work, [], ts, "S1 车道 1")
            return j
        _step(t0 + 30, [25, 100], sus=False)
        _step(t0 + 60, [25, 100], sus=True)
        _step(t0 + 150, [25, 100], sus=True)
        _step(t0 + 180, [50, 100], sus=False)
        j_done = {"id": "sus_seed0", "lane": "q1", "status": "done", "start_ts": t0, "end_ts": t0 + 240,
                  "est_min": 2, "hold": False, "group": None, "dur": None, "plan": None}
        C._job_times(j_done, "q1", "p1", {"log_silent_min": 60}, work, [], t0 + 240, "S1 车道 1")
        row = work["prog_hist"]["sus"][0]
        self.assertAlmostEqual(row["min"], 2.0, delta=0.1)
        self.assertLessEqual(row["proj_r"], 1.15)
        self.assertGreaterEqual(row["proj_r"], 0.85)

    def test_p1_4_late_ordinary_log_after_below_60s_samples_never_pollutes_proj_mins(self):
        t0 = 1_800_000_000.0
        work = {"prog": {}, "segs": {}, "multi": set(), "susp": {}, "ratios": {}, "prog_hist": {}, "skew_alerts": {}, "lane_host": {"q1": "h1"}}
        for ts, pr, mt in ((t0 + 25, [25, 100], t0 + 25), (t0 + 50, [50, 100], t0 + 50), (t0 + 101, [50, 100], t0 + 101)):
            j = {"id": "p14_seed0", "lane": "q1", "status": "running", "start_ts": t0, "est_min": 2,
                 "hold": False, "group": None, "dur": None, "plan": None, "progress": pr, "log_mtime": mt}
            C._job_times(j, "q1", "p1", {"log_silent_min": 60}, work, [], ts, "S1 车道 1")
        j_done = {"id": "p14_seed0", "lane": "q1", "status": "done", "start_ts": t0, "end_ts": t0 + 105,
                  "est_min": 2, "hold": False, "group": None, "dur": None, "plan": None}
        C._job_times(j_done, "q1", "p1", {"log_silent_min": 60}, work, [], t0 + 105, "S1 车道 1")
        row = work["prog_hist"]["p14"][0]
        self.assertIsNone(row["end"])
        self.assertIsNone(row["proj_r"])

    def test_p2_1_tight_same_run_never_inherits_failed_rerun_projection(self):
        work = {"segs": {"q1/rr_seed0": {"run": 1000.8, "k": 1, "last": [90, 182], "last_ts": 1040.0, "proj_mins": [160.0]}},
                "prog_hist": {}, "skew_alerts": {}, "lane_host": {"q1": "h1"}}
        j_done = {"id": "rr_seed0", "status": "done", "start_ts": 1050.0, "end_ts": 5850.0, "actual_min": 80.0}
        C._record_prog_hist(j_done, "q1/rr_seed0", "q1", "S1", work, 5850.0, True)
        row = work["prog_hist"]["rr"][0]
        self.assertIsNone(row["proj_r"])
        self.assertNotIn("host", row)

    def test_p2_2_legacy_no_id_record_migrated_once_without_swallowing_parallel(self):
        work = {"segs": {}, "prog_hist": {"leg": [{"run": 2000, "min": 80.0, "end": None, "proj_r": 1.0, "t": 6800}]},
                "skew_alerts": {}, "lane_host": {"q1": "h1"}}
        j0 = {"id": "leg_seed0", "status": "done", "start_ts": 2000.0, "end_ts": 6800.0, "actual_min": 80.0}
        j1 = {"id": "leg_seed1", "status": "done", "start_ts": 2000.0, "end_ts": 6800.0, "actual_min": 80.0}
        C._record_prog_hist(j0, "q1/leg_seed0", "q1", "S1", work, 6800.0, True)
        C._record_prog_hist(j1, "q1/leg_seed1", "q1", "S1", work, 6800.0, True)
        rows = work["prog_hist"]["leg"]
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["id"] for r in rows}, {"q1/leg_seed0@2000", "q1/leg_seed1@2000"})

    def test_sol_p1a_cross_host_dur_never_clamps_slow_host_running_job(self):
        t0 = 1_800_000_000.0
        hist = [{"run": 100 + i, "host": "h1", "min": 120.0, "end": 0.4945, "proj_r": 2.0, "t": 200 + i} for i in range(3)]
        def _run_with(d_fast: dict, wst: dict | None = None) -> dict:
            work = {"prog": {}, "segs": {}, "multi": set(), "susp": {}, "ratios": {}, "prog_hist": {"mig": list(hist)},
                    "skew_alerts": {}, "lane_host": {"q1": "h2"}, "wst": wst or {}}
            for dt, pr in ((1800, [45, 182]), (3600, [90, 182])):
                j = {"id": "mig_seed3", "lane": "q1", "host": "h1", "status": "running", "start_ts": t0, "est_min": 120,
                     "hold": False, "group": None, "dur": d_fast, "plan": None, "progress": pr, "log_mtime": t0 + dt}
                C._job_times(j, "q1", "p1", {"log_silent_min": 60}, work, [], t0 + dt, "S2 车道 1")
            return j
        j_host = _run_with({"same": True, "min": 50.0, "hist_n": 3, "hist_max": 52.0, "hist_host": "h2"})
        self.assertEqual(j_host["eta_source"], "近期速度")
        self.assertGreater(j_host["remaining_min"], 55.0)
        j_gpu_unk = _run_with({"same": True, "min": 50.0, "hist_n": 3, "hist_max": 52.0, "hist_gpu": "H100"})
        self.assertEqual(j_gpu_unk["eta_source"], "近期速度")
        j_gpu_diff = _run_with(
            {"same": True, "min": 50.0, "hist_n": 3, "hist_max": 52.0, "hist_gpu": "H100"},
            wst={"h1": {"status": {"info": {"gpus": [{"name": "T4"}]}}}},
        )
        self.assertEqual(j_gpu_diff["eta_source"], "近期速度")
        j_gpu_same = _run_with(
            {"same": True, "min": 50.0, "hist_n": 3, "hist_max": 52.0, "hist_gpu": "H100"},
            wst={"h1": {"status": {"info": {"gpus": [{"name": "H100"}]}}}},
        )
        self.assertIn("按历史校验", j_gpu_same["eta_source"])
        self.assertLessEqual(j_gpu_same["remaining_min"], 12.0)

    def test_sol_p1b_delayed_first_sample_during_suspend_uses_log_s(self):
        t0 = 1_800_000_000.0
        work = {"prog": {}, "segs": {}, "multi": set(), "susp": {}, "ratios": {}, "prog_hist": {}, "skew_alerts": {}, "lane_host": {"q1": "h1"}}
        def _step(ts: float, pr: list[int], mt: float, sus: bool = False):
            j = {"id": "dsus_seed0", "lane": "q1", "status": "running", "start_ts": t0, "est_min": 2,
                 "hold": False, "group": None, "dur": None, "plan": None, "progress": pr, "log_mtime": mt, "suspended": sus}
            C._job_times(j, "q1", "p1", {"log_silent_min": 60}, work, [], ts, "S1 车道 1")
        _step(t0 + 330, [25, 100], t0 + 30, sus=True)
        _step(t0 + 360, [50, 100], t0 + 360, sus=False)
        j_done = {"id": "dsus_seed0", "lane": "q1", "status": "done", "start_ts": t0, "end_ts": t0 + 420,
                  "est_min": 2, "hold": False, "group": None, "dur": None, "plan": None}
        alerts: list[dict] = []
        C._job_times(j_done, "q1", "p1", {"log_silent_min": 60}, work, alerts, t0 + 420, "S1 车道 1")
        row = work["prog_hist"]["dsus"][0]
        self.assertAlmostEqual(row["min"], 2.0, delta=0.1)
        self.assertAlmostEqual(row["proj_r"], 1.0, delta=0.1)
        self.assertFalse(any(a.get("key", "").startswith("progress_skew:") for a in alerts))

    def test_sol_p2a_legacy_anonymous_hist_not_claimed_by_different_duration_same_second(self):
        work = {"segs": {}, "prog_hist": {"leg2": [{"run": 2000, "min": 160.0, "end": None, "proj_r": 1.0, "t": 11600}]},
                "skew_alerts": {}, "lane_host": {"q1": "h1"}}
        j_short = {"id": "leg2_seed0", "status": "done", "start_ts": 2000.0, "end_ts": 6800.0, "actual_min": 80.0}
        j_long = {"id": "leg2_seed1", "status": "done", "start_ts": 2000.0, "end_ts": 11600.0, "actual_min": 160.0}
        C._record_prog_hist(j_short, "q1/leg2_seed0", "q1", "S1", work, 6800.0, True)
        C._record_prog_hist(j_long, "q1/leg2_seed1", "q1", "S1", work, 11600.0, True)
        rows = work["prog_hist"]["leg2"]
        self.assertEqual(len(rows), 2)
        by_id = {r["id"]: r["min"] for r in rows}
        self.assertEqual(by_id, {"q1/leg2_seed0@2000": 80.0, "q1/leg2_seed1@2000": 160.0})

    def test_sol_p2b_dur_k_cache_independent_of_call_order(self):
        cpu_hist = [{"project": "p1", "name": f"cpu_seed{i}", "host": "h1", "gpu": None, "rc": "0",
                     "min": 80.0, "est_min": 80, "t": 1000 + i, "conc": 1} for i in range(3)]
        job = {"name": "cpu_seed3", "project": "p1", "est_min": 80, "ngpu": 0}
        def _make_worker():
            w = W.Worker.__new__(W.Worker)
            w.host = "h1"
            w.hist = list(cpu_hist)
            w.durk = {}
            w.running = {}
            w.eta = {}
            w.eta_t = {}
            w.eta_prog = {}
            w.model = lambda: "A100"
            return w
        f1 = _make_worker().dur_k(job)
        d1_gpu, d1_loc = f1(1, "A100"), f1(1)
        f2 = _make_worker().dur_k(job)
        d2_loc, d2_gpu = f2(1), f2(1, "A100")
        self.assertNotIn("hist_n", d1_gpu)
        self.assertEqual(d1_loc.get("hist_n"), 3)
        self.assertEqual(d1_loc.get("hist_host"), "h1")
        self.assertEqual(d1_gpu, d2_gpu)
        self.assertEqual(d1_loc, d2_loc)

    def test_sol_p2c_ephemeral_explicit_progress_clears_backfilled_flag(self):
        t0 = 1_800_000_000.0
        s1 = EP._norm_jobs([{"id": "eph2_seed0", "status": "running", "start_ts": t0, "progress": [50, 100]}], {}, offset=0.0, t=t0 + 60)
        s2 = EP._norm_jobs([{"id": "eph2_seed0", "status": "done", "start_ts": t0, "end_ts": t0 + 120}],
                           {s1[0]["id"]: s1[0]}, offset=0.0, t=t0 + 120)
        self.assertTrue(s2[0].get("progress_backfilled"))
        s3 = EP._norm_jobs([{"id": "eph2_seed0", "status": "done", "start_ts": t0, "end_ts": t0 + 120, "progress": [50, 100]}],
                           {s2[0]["id"]: s2[0]}, offset=0.0, t=t0 + 130)
        self.assertFalse(s3[0].get("progress_backfilled"))
        _, parsed = C.parse_ephemeral_queue({"online": True, "jobs": s3}, t0 + 130)
        self.assertFalse(parsed[0].get("progress_backfilled"))
        work = {"segs": {}, "prog_hist": {}, "skew_alerts": {}}
        parsed[0]["actual_min"] = 2.0
        C._record_prog_hist(parsed[0], "q1/eph2_seed0", "q1", "Colab", work, t0 + 130, True)
        self.assertAlmostEqual(work["prog_hist"]["eph2"][0]["end"], 0.5, delta=1e-4)

    def test_sol_no_transient_new_sample_key_persisted_in_segs(self):
        t0 = 1_800_000_000.0
        work = {"prog": {}, "segs": {}, "multi": set(), "susp": {}, "ratios": {}, "prog_hist": {}, "skew_alerts": {}, "lane_host": {"q1": "h1"}}
        for jid, hold in (("hold_seed0", True), ("run_seed0", False)):
            j = {"id": jid, "lane": "q1", "status": "running", "start_ts": t0, "est_min": 10,
                 "hold": hold, "group": None, "dur": None, "plan": None, "progress": [10, 100], "log_mtime": t0 + 60}
            C._job_times(j, "q1", "p1", {"log_silent_min": 60}, work, [], t0 + 60, "S1 车道 1")
        self.assertTrue(work["segs"])
        for seg in work["segs"].values():
            self.assertNotIn("_new_sample", seg)

    def test_sol_final_p1_mixed_gpu_host_never_clamps_t4_or_unknown_with_h100_hist(self):
        t0 = 1_800_000_000.0
        hist = [{"run": 100 + i, "host": "h1", "min": 120.0, "end": 0.4945, "proj_r": 2.0, "t": 200 + i} for i in range(3)]
        # 乱序 info['gpus']：i=1(H100) 在前、i=0(T4) 在后，严禁按列表下标猜卡型
        gpus_info = [{"i": 1, "name": "H100", "uuid": "U1"}, {"i": 0, "name": "T4", "uuid": "U0"}]
        wst = {"h1": {"status": {"info": {"gpus": gpus_info}}}}
        d_h100 = {"same": True, "min": 50.0, "hist_n": 3, "hist_max": 52.0, "hist_gpu": "H100"}
        def _run_gpus(jgpus, d_in=d_h100):
            work = {"prog": {}, "segs": {}, "multi": set(), "susp": {}, "ratios": {}, "prog_hist": {"mix": list(hist)},
                    "skew_alerts": {}, "lane_host": {"q1": "h1"}, "wst": wst}
            for dt, pr in ((1800, [45, 182]), (3600, [90, 182])):
                j = {"id": "mix_seed3", "lane": "q1", "host": "h1", "gpus": jgpus, "status": "running", "start_ts": t0,
                     "est_min": 120, "hold": False, "group": None, "dur": d_in, "plan": None, "progress": pr, "log_mtime": t0 + dt}
                C._job_times(j, "q1", "p1", {"log_silent_min": 60}, work, [], t0 + dt, "S1 车道 1")
            return j
        self.assertEqual(_run_gpus([0])["eta_source"], "近期速度")
        self.assertGreater(_run_gpus([0])["remaining_min"], 55.0)
        self.assertEqual(_run_gpus([None])["eta_source"], "近期速度")
        self.assertEqual(_run_gpus([])["eta_source"], "近期速度")
        self.assertEqual(_run_gpus([0], d_in=None)["eta_source"], "近期速度")  # 混型号主机同机兜底也禁用
        self.assertIn("按历史校验", _run_gpus([1])["eta_source"])
        self.assertLessEqual(_run_gpus([1])["remaining_min"], 12.0)
        # worker 侧 run_end 同步按 'i'/'uuid' 核对乱序混型号主机
        w = W.Worker.__new__(W.Worker)
        w.host, w.durk, w.running, w.eta_prog, w.eta_verified, w.eta_t = "h1", {}, {}, set(), set(), t0 + 2400
        w.info = {"gpus": gpus_info}
        w.hist = [{"project": "p1", "name": f"mix_seed{i}", "host": "h1", "gpu": "H100", "rc": "0",
                   "min": 50.0, "est_min": 50, "t": 1000 + i, "conc": 1} for i in range(3)]
        w.eta = {"p1|mix_seed3": t0 + 2400 + 61 * 60}
        w.k_of, w.durs = (lambda j: 1), {}
        j_t4 = {"project": "p1", "name": "mix_seed3", "t0": t0, "est_min": 50, "ngpu": 1, "gpus": [0]}
        j_h100 = {"project": "p1", "name": "mix_seed3", "t0": t0, "est_min": 50, "ngpu": 1, "gpus": [1]}
        self.assertAlmostEqual(w.run_end(j_t4, t0 + 2400) - (t0 + 2400), 61 * 60, delta=5.0)
        self.assertLessEqual(w.run_end(j_h100, t0 + 2400) - (t0 + 2400), 25 * 60)

    def test_sol_final_p2_anonymous_legacy_strict_match_never_misclaims_close_end_t(self):
        work = {"segs": {}, "prog_hist": {"leg3": [{"run": 2000, "min": 80.07, "end": 0.5, "proj_r": 2.0, "t": 6804}]},
                "skew_alerts": {}, "lane_host": {"q1": "h1"}}
        j_a = {"id": "leg3_seed0", "status": "done", "start_ts": 2000.0, "end_ts": 6800.0, "actual_min": 80.0, "progress": [100, 100]}
        j_b = {"id": "leg3_seed1", "status": "done", "start_ts": 2000.0, "end_ts": 6804.0, "actual_min": 80.07, "progress": [50, 100]}
        C._record_prog_hist(j_a, "q1/leg3_seed0", "q1", "S1", work, 6800.0, True)
        C._record_prog_hist(j_b, "q1/leg3_seed1", "q1", "S1", work, 6804.0, True)
        by_id = {r["id"]: (r["t"], r["end"]) for r in work["prog_hist"]["leg3"]}
        self.assertEqual(by_id, {"q1/leg3_seed0@2000": (6800, 1.0), "q1/leg3_seed1@2000": (6804, 0.5)})

    def test_sol_final_p2_repeated_suspend_without_log_never_double_counts(self):
        t0 = 1_800_000_000.0
        work = {"prog": {}, "segs": {}, "multi": set(), "susp": {}, "ratios": {}, "prog_hist": {}, "skew_alerts": {}, "lane_host": {"q1": "h1"}}
        def _step(ts: float, pr: list[int], mt: float, sus: bool):
            j = {"id": "rsus_seed0", "lane": "q1", "status": "running", "start_ts": t0, "est_min": 2,
                 "hold": False, "group": None, "dur": None, "plan": None, "progress": pr, "log_mtime": mt, "suspended": sus}
            C._job_times(j, "q1", "p1", {"log_silent_min": 60}, work, [], ts, "S1 车道 1")
        _step(t0 + 30, [25, 100], t0 + 30, False)
        _step(t0 + 330, [25, 100], t0 + 30, True)
        _step(t0 + 340, [25, 100], t0 + 30, False)
        _step(t0 + 360, [25, 100], t0 + 30, True)
        _step(t0 + 660, [25, 100], t0 + 30, True)
        _step(t0 + 690, [75, 100], t0 + 690, False)
        sr = work["susp"]["q1/rsus_seed0"]
        self.assertAlmostEqual(sr["s"], 620.0, delta=1.0)
        j_done = {"id": "rsus_seed0", "lane": "q1", "status": "done", "start_ts": t0, "end_ts": t0 + 720,
                  "est_min": 2, "hold": False, "group": None, "dur": None, "plan": None}
        C._job_times(j_done, "q1", "p1", {"log_silent_min": 60}, work, [], t0 + 720, "S1 车道 1")
        rows = work["prog_hist"].get("rsus") or []
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["min"], 100.0 / 60.0, delta=0.1)

    def test_sol_final2_p1_build_pipeline_mixed_gpu_resolves_before_enrich(self):
        cfg, out, now = self._cfg(), self.d / "out_mix_pipe", time.time()
        done_jobs = ["mixp_seed0", "mixp_seed1", "mixp_seed2"]
        marks, log_tail = self._run_finished_batch(cfg, out, now, done_jobs, "PROGRESS 90/182")
        all_jobs = done_jobs + ["mixp_seed3"]
        run_t0 = now - 60 * 60
        log_tail.append(f"{self._ts_str(run_t0)} 开始 mixp_seed3")
        gpus_info = [{"i": 1, "name": "H100", "uuid": "U1"}, {"i": 0, "name": "T4", "uuid": "U0"}]
        d_h100 = {"same": True, "min": 50.0, "hist_n": 3, "hist_max": 52.0, "hist_gpu": "H100"}
        def _probe_and_glob(gpu_uuid: str, cur: list[dict]) -> tuple[dict, dict]:
            p = self._probe(now, all_jobs, marks, cur, log_tail)
            p["h1"][0]["queues"]["q1"]["worker"] = {"dur": {"mixp_seed3": d_h100}}
            gs = {"ok": True, "hosts": [{"id": "h1", "status": {
                "info": {"gpus": gpus_info},
                "running": [{"project": "p-skew", "name": "mixp_seed3", "t0": run_t0, "gpus": [gpu_uuid]}],
            }}]}
            return p, gs
        c1 = [{"name": "mixp_seed3", "t0": run_t0, "alive": True, "progress_line": "PROGRESS 45/182", "log_mtime": now - 30 * 60}]
        c2 = [{"name": "mixp_seed3", "t0": run_t0, "alive": True, "progress_line": "PROGRESS 90/182", "log_mtime": now}]
        p1, g1 = _probe_and_glob("U0", c1)
        C.build(cfg, p1, out, {"ok": True}, g1)
        p2, g2 = _probe_and_glob("U0", c2)
        snap_t4 = C.build(cfg, p2, out, {"ok": True}, g2)
        j_t4 = next(j for j in snap_t4["jobs"] if j["id"] == "mixp_seed3")
        self.assertTrue(C.eta_by_progress(j_t4["eta_source"]))
        self.assertNotIn("按历史校验", j_t4["eta_source"])
        self.assertGreater(j_t4["remaining_min"], 55.0)
        p3, g3 = _probe_and_glob("U1", c2)
        snap_h100 = C.build(cfg, p3, out, {"ok": True}, g3)
        j_h100 = next(j for j in snap_h100["jobs"] if j["id"] == "mixp_seed3")
        self.assertIn("按历史校验", j_h100["eta_source"])
        self.assertLessEqual(j_h100["remaining_min"], 12.5)

    def test_sol_final2_p2_anonymous_legacy_strict_equality_no_end_wildcard(self):
        work = {"segs": {}, "prog_hist": {"leg4": [{"run": 2000, "min": 80.0, "end": None, "proj_r": 1.0, "t": 6800}]},
                "skew_alerts": {}, "lane_host": {"q1": "h1"}}
        j_with_end = {"id": "leg4_seed0", "status": "done", "start_ts": 2000.0, "end_ts": 6800.0, "actual_min": 80.0, "progress": [50, 100]}
        j_diff_min = {"id": "leg4_seed1", "status": "done", "start_ts": 2000.0, "end_ts": 6800.0, "actual_min": 80.01}
        C._record_prog_hist(j_with_end, "q1/leg4_seed0", "q1", "S1", work, 6800.0, True)
        C._record_prog_hist(j_diff_min, "q1/leg4_seed1", "q1", "S1", work, 6800.0, True)
        rows = work["prog_hist"]["leg4"]
        self.assertEqual(len(rows), 3)
        self.assertTrue(any(not r.get("id") for r in rows))

    def test_sol_final2_p2_legacy_susp_without_resume_t_uses_t_floor(self):
        susp = {"q1/lsus_seed0": {"start": 100.0, "s": 300.0, "last": None, "t": 440.0, "log_t": 130.0, "log_s": 0.0}}
        j = {"id": "lsus_seed0", "start_ts": 100.0, "log_mtime": 130.0, "suspended": True}
        sr = C._suspend_track(susp, "q1/lsus_seed0", j, 460.0)
        self.assertAlmostEqual(sr["s"], 320.0, delta=0.1)

    def test_sol_final3_p1_same_host_different_queues_same_job_name_scoped(self):
        cfg, out, now = self._cfg(), self.d / "out_scope", time.time()
        cfg["queues"][0]["jobs"] = "jobs_b.txt"
        done_jobs = ["dup_seed0", "dup_seed1", "dup_seed2"]
        marks, log_tail = self._run_finished_batch(cfg, out, now, done_jobs, "PROGRESS 90/182")
        all_jobs, run_t0 = done_jobs + ["dup_seed3"], now - 60 * 60
        log_tail.append(f"{self._ts_str(run_t0)} 开始 dup_seed3")
        gpus_info = [{"i": 1, "name": "H100", "uuid": "U1"}, {"i": 0, "name": "T4", "uuid": "U0"}]
        d_h100 = {"same": True, "min": 50.0, "hist_n": 3, "hist_max": 52.0, "hist_gpu": "H100"}
        gs = {"ok": True, "hosts": [{"id": "h1", "status": {
            "info": {"gpus": gpus_info},
            "running": [
                {"project": "p-skew", "name": "dup_seed3", "root": "/data/p", "queue": "jobs_a.txt", "t0": run_t0 + 10, "gpus": ["U1"]},
                {"project": "p-skew", "name": "dup_seed3", "root": "/data/p", "queue": "jobs_b.txt", "t0": run_t0, "gpus": ["U0"]},
            ],
        }}]}
        for dt, pr in ((30 * 60, "PROGRESS 45/182"), (0, "PROGRESS 90/182")):
            p = self._probe(now, all_jobs, marks, [{"name": "dup_seed3", "t0": run_t0, "alive": True, "progress_line": pr, "log_mtime": now - dt}], log_tail)
            p["h1"][0]["queues"]["q1"]["worker"] = {"dur": {"dup_seed3": d_h100}}
            snap = C.build(cfg, p, out, {"ok": True}, gs)
        j_b = next(j for j in snap["jobs"] if j["id"] == "dup_seed3")
        self.assertTrue(C.eta_by_progress(j_b["eta_source"]))
        self.assertNotIn("按历史校验", j_b["eta_source"])
        self.assertGreater(j_b["remaining_min"], 55.0)

    def test_sol_final3_p1_mixed_host_hist_host_and_unicode_digit_safe(self):
        t0 = 1_800_000_000.0
        gpus_info = [{"i": 1, "name": "H100", "uuid": "U1"}, {"i": 0, "name": "T4", "uuid": "U0"}]
        work = {"wst": {"h1": {"status": {"info": {"gpus": gpus_info}}}}, "lane_q": {}}
        d_host = {"same": True, "min": 50.0, "hist_n": 3, "hist_max": 52.0, "hist_host": "h1"}
        d_cpu = {**d_host, "hist_cpu": True}
        d_gpu = {"same": True, "min": 50.0, "hist_n": 3, "hist_max": 52.0, "hist_gpu": "H100"}
        self.assertFalse(C._dur_matches_host(d_host, "h1", "h1", work, {"id": "x", "gpus": ["U0"], "gpu_n": 1}))
        self.assertFalse(C._dur_matches_host(d_cpu, "h1", "h1", work, {"id": "x", "gpus": ["U0"], "gpu_n": 1}))
        self.assertFalse(C._dur_matches_host(d_cpu, "h1", "h1", work, {"id": "x"}))
        self.assertTrue(C._dur_matches_host(d_cpu, "h1", "h1", work, {"id": "x", "gpu_n": 0}))
        self.assertFalse(C._dur_matches_host(d_gpu, "h1", "h1", work, {"id": "x", "gpus": ["²"]}))
        # worker 侧同步校验 hist_host 与 Unicode 卡号 "²"
        w = W.Worker.__new__(W.Worker)
        w.host, w.durk, w.running, w.eta_prog, w.eta_verified, w.eta_t = "h1", {}, {}, set(), set(), t0 + 2400
        w.info, w.k_of, w.durs = {"gpus": gpus_info}, (lambda j: 1), {}
        w.hist = [{"project": "p1", "name": f"hh_seed{i}", "host": "h1", "gpu": None, "rc": "0",
                   "min": 50.0, "est_min": 50, "t": 1000 + i, "conc": 1} for i in range(3)]
        w.eta = {"p1|hh_seed3": t0 + 2400 + 61 * 60}
        j_gpu = {"project": "p1", "name": "hh_seed3", "t0": t0, "est_min": 50, "ngpu": 1, "gpus": ["U0"]}
        j_uni = {"project": "p1", "name": "hh_seed3", "t0": t0, "est_min": 50, "ngpu": 1, "gpus": ["²"]}
        self.assertAlmostEqual(w.run_end(j_gpu, t0 + 2400) - (t0 + 2400), 61 * 60, delta=5.0)
        self.assertFalse(w._gpu_ok(j_uni, d_gpu))

    def test_sol_final4_p1_discover_lane_and_consumers_resolved_via_enrich(self):
        cfg, out, now = self._cfg(), self.d / "out_disc_cons", time.time()
        cfg["queues"] = [{"id": "q1", "name": "自动发现", "host": "h1", "type": "gpu_queue", "discover": True}]
        done_jobs = ["disc_seed0", "disc_seed1", "disc_seed2"]
        marks, log_tail = {}, []
        def _disc_probe(jobs_list, m, cur, lt, d_map=None):
            p = self._probe(now, jobs_list, m, cur, lt)
            qraw = p["h1"][0]["queues"].pop("q1")
            qraw["discovered"] = {"root": "/data/auto", "jobs": "jobs_auto.txt"}
            if d_map:
                qraw["worker"] = {"dur": d_map}
            p["h1"][0]["queues"]["q1:auto"] = qraw
            return p
        for i, n in enumerate(done_jobs):
            t0 = now - (len(done_jobs) - i + 1) * 5000
            t1 = t0 + 80 * 60
            log_tail.append(f"{self._ts_str(t0)} 开始 {n}")
            C.build(cfg, _disc_probe(done_jobs, dict(marks), [{"name": n, "t0": t0, "alive": True, "progress_line": "PROGRESS 90/182", "log_mtime": t1 - 60}], list(log_tail)), out, {"ok": True})
            marks[f"{n}.done"] = t1
            log_tail.append(f"{self._ts_str(t1)} 完成 {n}")
            C.build(cfg, _disc_probe(done_jobs, dict(marks), [], list(log_tail)), out, {"ok": True})
        all_jobs, run_t0 = done_jobs + ["disc_seed3"], now - 60 * 60
        log_tail.append(f"{self._ts_str(run_t0)} 开始 disc_seed3")
        gpus_info = [{"i": 1, "name": "H100", "uuid": "U1"}, {"i": 0, "name": "T4", "uuid": "U0"}]
        d_h100 = {"same": True, "min": 50.0, "hist_n": 3, "hist_max": 52.0, "hist_gpu": "H100"}
        gs = {"ok": True, "hosts": [{"id": "h1", "status": {
            "info": {"gpus": gpus_info},
            "running": [
                {"project": "p-skew", "name": "disc_seed3", "root": "/data/other", "queue": "jobs_other.txt", "t0": run_t0 + 10, "gpus": ["U1"]},
                {"project": "p-skew", "name": "disc_seed3", "root": "/data/auto", "queue": "jobs_auto.txt", "t0": run_t0, "gpus": ["U0"]},
            ],
        }}]}
        for dt, pr in ((30 * 60, "PROGRESS 45/182"), (0, "PROGRESS 90/182")):
            p = _disc_probe(all_jobs, marks, [{"name": "disc_seed3", "t0": run_t0, "alive": True, "progress_line": pr, "log_mtime": now - dt}], log_tail, {"disc_seed3": d_h100})
            snap = C.build(cfg, p, out, {"ok": True}, gs)
        j3 = next(j for j in snap["jobs"] if j["id"] == "disc_seed3")
        self.assertTrue(C.eta_by_progress(j3["eta_source"]))
        self.assertNotIn("按历史校验", j3["eta_source"])
        self.assertGreater(j3["remaining_min"], 55.0)
        # consumers 命中真实执行主机 h2（h2 混型号且绑 T4 不被夹逼）
        work = {"wst": {"h2": {"status": {"info": {"gpus": gpus_info}, "running": [
            {"project": "p-skew", "name": "cons_seed3", "root": "/data/auto", "queue": "jobs_auto.txt", "t0": run_t0, "gpus": ["U0"]},
        ]}}}, "lane_host": {"q1": "h1"}}
        jc = {"id": "cons_seed3", "status": "running"}
        eh = C._enrich_job_gpu(jc, 1, {"host": "h1", "root": "/data/auto", "jobs": "jobs_auto.txt"}, {"consumers": ["h2"]}, "p-skew", work)
        self.assertEqual(eh, "h2")
        self.assertEqual(jc["gpus"], [0])
        self.assertFalse(C._dur_matches_host(d_h100, eh, "h1", work, jc))

    def test_sol_final4_p1_strict_hist_cpu_and_p2_parity_and_long_digits(self):
        legacy_hist = [{"project": "p1", "name": f"legc_seed{i}", "host": "h1", "gpu": None, "rc": "0",
                        "min": 50.0, "est_min": 50, "t": 1000 + i, "conc": 1} for i in range(3)]
        cpu_hist = [{**r, "ngpu": 0} for r in legacy_hist]
        d_leg = W.duration(legacy_hist, {"name": "legc_seed3", "project": "p1", "est_min": 50, "ngpu": 0}, model=None, k=1, host="h1")
        d_cpu = W.duration(cpu_hist, {"name": "legc_seed3", "project": "p1", "est_min": 50, "ngpu": 0}, model=None, k=1, host="h1")
        self.assertEqual(d_leg.get("hist_host"), "h1")
        self.assertNotIn("hist_cpu", d_leg)
        self.assertTrue(d_cpu.get("hist_cpu"))
        gpus_info = [{"i": 1, "name": "H100", "uuid": "U1"}, {"i": 0, "name": "T4", "uuid": "U0"}]
        work = {"wst": {"h1": {"status": {"info": {"gpus": gpus_info}}}}}
        w = W.Worker.__new__(W.Worker)
        w.info = {"gpus": gpus_info}
        d_gpu = {"same": True, "min": 50.0, "hist_n": 3, "hist_max": 52.0, "hist_gpu": "H100"}
        j_bad_cpu = {"id": "x", "gpu_n": 0, "ngpu": 0, "gpus": ["²"]}
        self.assertFalse(C._dur_matches_host(d_cpu, "h1", "h1", work, j_bad_cpu))
        self.assertFalse(w._gpu_ok(j_bad_cpu, d_cpu))
        j_long = {"id": "x", "gpus": ["9" * 5000]}
        self.assertFalse(C._dur_matches_host(d_gpu, "h1", "h1", work, j_long))
        self.assertFalse(w._gpu_ok(j_long, d_gpu))

    def test_sol_final5_p1_contradictory_cpu_hist_and_p2_enrich_parity(self):
        base = [{"project": "p1", "name": f"cc_seed{i}", "host": "h1", "gpu": None, "rc": "0",
                 "min": 50.0, "est_min": 50, "t": 1000 + i, "conc": 1} for i in range(3)]
        req = {"name": "cc_seed3", "project": "p1", "est_min": 50, "ngpu": 0}
        for bad_fields in ({"ngpu": 0, "gpus": ["U0"]}, {"ngpu": 1, "gpus": []}, {"ngpu": 0, "gpus": [None]}):
            d_bad = W.duration([{**r, **bad_fields} for r in base], req, model=None, k=1, host="h1")
            self.assertNotIn("hist_cpu", d_bad)
        d_ok = W.duration([{**r, "ngpu": 0, "gpus": []} for r in base], req, model=None, k=1, host="h1")
        self.assertTrue(d_ok.get("hist_cpu"))
        # 看板经 _enrich_job_gpu 后与 worker 对畸形/矛盾行保持一致拒绝
        gpus_info = [{"i": 1, "name": "H100", "uuid": "U1"}, {"i": 0, "name": "T4", "uuid": "U0"}]
        w = W.Worker.__new__(W.Worker)
        w.info = {"gpus": gpus_info}
        for row_extra, ng_in in (({"ngpu": 0, "gpus": [None]}, 0), ({"ngpu": 1, "gpus": []}, 1), ({"ngpu": 1, "gpus": [], "gpu_n": 0}, 1)):
            work = {"wst": {"h1": {"status": {"info": {"gpus": gpus_info}, "running": [
                {"project": "p1", "name": "cc_seed3", "t0": 1000.0, **row_extra},
            ]}}}}
            j_col = {"id": "cc_seed3", "status": "running"}
            eh = C._enrich_job_gpu(j_col, ng_in, {"host": "h1"}, {}, "p1", work)
            self.assertFalse(C._dur_matches_host(d_ok, eh, "h1", work, j_col))
            self.assertFalse(w._gpu_ok({"name": "cc_seed3", **row_extra}, d_ok))

    def test_pure_shared_job_gpu_models_and_mixed_gpu_clamp_ok(self):
        gs = [{"i": 1, "name": "H100", "uuid": "U1"}, {"i": 0, "name": "T4", "uuid": "U0"}]
        self.assertEqual(P.job_gpu_models(gs, [0, "1", "U1"]), ["T4", "H100", "H100"])
        for bad in ([], [None], [True], ["²"], ["9" * 5000], [99]):
            self.assertIsNone(P.job_gpu_models(gs, bad))
        self.assertTrue(P.mixed_gpu_clamp_ok(gs, [1], 1, hist_gpu="H100"))
        self.assertFalse(P.mixed_gpu_clamp_ok(gs, [0], 1, hist_gpu="H100"))
        self.assertTrue(P.mixed_gpu_clamp_ok(gs, [], 0, hist_gpu=None, hist_cpu=True))
        self.assertFalse(P.mixed_gpu_clamp_ok(gs, ["²"], 0, hist_gpu=None, hist_cpu=True))
        self.assertFalse(P.mixed_gpu_clamp_ok(gs, [], True, hist_gpu=None, hist_cpu=True))
        self.assertTrue(P.mixed_gpu_clamp_ok([{"i": 0, "name": "H100"}], None, 1, hist_gpu="H100"))
        self.assertFalse(P.mixed_gpu_clamp_ok([{"i": 0, "name": "T4"}], None, 1, hist_gpu="H100"))

    def test_warmup_single_sample_never_inflates_proj_r_or_alerts(self):
        # 预热 10m + 匀速 2m，仅在第 11m 采到单点 50/100、第 12m 完成：严禁拿含预热的单点比例误判偏斜
        cfg, out, now = self._cfg(), self.d / "out_warmup", time.time()
        names = ["warm_seed0", "warm_seed1", "warm_seed2"]
        marks, log_tail = {}, []
        for i, n in enumerate(names):
            t0 = now - 12 * 60 + i * 2
            log_tail.append(f"{self._ts_str(t0)} 开始 {n}")
            cur = [{"name": n, "t0": t0, "alive": True, "progress_line": "PROGRESS 50/100", "log_mtime": t0 + 11 * 60}]
            C.build(cfg, self._probe(now, names, dict(marks), cur, list(log_tail)), out, {"ok": True})
            marks[f"{n}.done"] = t0 + 12 * 60
            log_tail.append(f"{self._ts_str(t0 + 12 * 60)} 完成 {n}")
            snap = C.build(cfg, self._probe(now, names, dict(marks), [], list(log_tail)), out, {"ok": True})
        rows = C.load_json(out / ".labmon" / "state.json", {})["prog_hist"]["warm"]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["end"] is None and r["proj_r"] is None for r in rows))
        self.assertFalse(C.analyze_progress_skew(rows)["skew_confirmed"])
        self.assertFalse(any(a["key"].startswith("progress_skew:") for a in snap["alerts"]))

    def test_multistage_done_persists_multi_flag_across_segs_cleanup(self):
        # 3 条多段任务（k=2）终态持续显式上报 1/2：清理 segs + JSON 往返后再次采集不得补写 end 或误报偏斜
        t0 = 1_800_000_000.0
        work = {"segs": {}, "prog_hist": {}, "skew_alerts": {}, "lane_host": {"q1": "h1"}}
        done_jobs = []
        for i in range(3):
            jid = f"ms_seed{i}"
            key = f"q1/{jid}"
            run_ts = t0 + i * 100
            work["segs"][key] = {"run": run_ts, "k": 2, "last": [1, 2], "last_ts": run_ts + 50}
            jd = {"id": jid, "status": "done", "start_ts": run_ts, "end_ts": run_ts + 60, "actual_min": 1.0, "progress": [1, 2]}
            done_jobs.append((jd, key, run_ts + 60))
            C._record_prog_hist(jd, key, "q1", "Colab", work, run_ts + 60, True)
        rows1 = work["prog_hist"]["ms"]
        self.assertTrue(all(r.get("multi") is True and r["end"] is None and r["proj_r"] is None for r in rows1))
        # 模拟 _lanes() 清理非运行任务 segs 并经 state.json 往返落盘，下一轮再次收到终态显式 1/2
        work["segs"].clear()
        work["prog_hist"] = json.loads(json.dumps(work["prog_hist"]))
        for jd, key, ts_end in done_jobs:
            C._record_prog_hist(jd, key, "q1", "Colab", work, ts_end + 60, True)
        rows2 = work["prog_hist"]["ms"]
        self.assertTrue(all(r.get("multi") is True and r["end"] is None and r["proj_r"] is None for r in rows2))
        self.assertFalse(C.analyze_progress_skew(rows2)["skew_confirmed"])
        snap = {"alerts": []}
        C._emit_skew_alerts(snap, work)
        self.assertFalse(any(a["key"].startswith("progress_skew:") for a in snap["alerts"]))
