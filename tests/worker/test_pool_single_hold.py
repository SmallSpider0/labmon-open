"""共有算力池多机单点预约排空（exclusive=host/gpu、防饿死屏障与共享认领撞车静默跳过）测试。

已迁至 SmallTest / MediumTest + Hosts.sched/share + gpu_info/running_entry + subTest 表驱动，所有测试方法 <= 60 行。
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from labmon.state import write_atomic  # noqa: E402
from tests.fixtures import Hosts, fake_status, isolated, touch_changed, usage_row  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402
from tests.worker.helpers import gpu_info, running_entry  # noqa: E402


def _peer_room(ngpus: int = 2, *, total_mb: float = 81920.0, jobs=(), cut=None, mem_gb: float = 128.0, cpu: float = 16.0) -> dict:
    return {
        "cards": [[i, total_mb, total_mb, ""] for i in range(ngpus)],
        "ng": ngpus, "cap": int(cpu), "cpu": float(cpu), "mem": [float(mem_gb), 8.0, float(mem_gb)],
        "tags": {}, "os": "linux", "jobs": list(jobs), "nrun": len(jobs),
        **({"cut": list(cut)} if cut else {}),
    }


class PoolSingleHoldUnitTest(SmallTest):
    """不依赖 pool:<id> 目录名的纯函数单元测试（Windows 与 POSIX 全平台运行）。"""

    def setUp(self):
        self.d = isolated(self, fake_gpus="")
        self.hosts = Hosts(self.d)
        self.m = self.hosts.m
        self.addCleanup(self.hosts.close)

    def test_pool_hold_pick_deterministic_and_hysteresis(self):
        pick = self.m.pool_hold_pick
        cases = [
            ("fastest", {"h1": (0, 600), "h2": (0, 1200)}, {}, "h1"),
            ("bucket_tiebreak", {"h2": (0, 550), "h1": (0, 590)}, {}, "h1"),
            ("hyst_keep", {"h1": (0, 500), "h2": (0, 600)}, {"cur_holders": ["h2"], "hyst": 120, "bucket": 60}, "h2"),
            ("hyst_switch", {"h1": (0, 400), "h2": (0, 600)}, {"cur_holders": ["h2"], "hyst": 120, "bucket": 60}, "h1"),
            ("immediate_idle", {"h1": (0, 0), "h2": (0, 60)}, {"cur_holders": ["h2"], "hyst": 120, "bucket": 60}, "h1"),
            ("dual_holder_converge", {"h1": (0, 600), "h2": (0, 600)}, {"cur_holders": ["h1", "h2"], "hyst": 120, "bucket": 60}, "h1"),
            ("unk_fewer", {"h2": (1, 1), "h1": (1, 2)}, {}, "h2"),
            ("unk_tiebreak", {"h1": (1, 1), "h2": (1, 1)}, {}, "h1"),
            ("known_beats_unk", {"h1": (0, 1800), "h2": (1, 1)}, {"cur_holders": ["h2"]}, "h1"),
            ("holder_gone", {"h2": (0, 900), "h3": (0, 1500)}, {"cur_holders": ["h1"]}, "h2"),
            ("empty", {}, {}, None),
        ]
        for label, cands, kw, expect in cases:
            with self.subTest(case=label):
                self.assertEqual(pick(cands, **kw), expect)

    def test_pool_allows_exclusive_host_and_gpu(self):
        f = self.d / "bench.txt"
        f.write_text("bench_host|echo 1   # exclusive=host est_min=20\nbench_gpu|echo 2   # exclusive=gpu est_min=10\n", encoding="utf-8")
        self.assertIsNone(self.m.pool_refuse(str(f), "boundary", None))

    def test_host_ready_wait_unknown_preserves_known_cutoff_for_host_and_gpu(self):
        now = self.hosts.now()
        mk_snap = lambda jobs, ngpus=2, cut=None: self.m.room_run_snap(fake_status(t=now, shared_room=_peer_room(ngpus, jobs=jobs, cut=cut), info=gpu_info("x", ngpus), room={"other_cpu": None}, gpu_procs=[], external=[]), now)  # noqa: E731
        mk_req = lambda ngpu=1, vram=10.0, excl=None: {"key": "req1", "project": "pa", "name": "req1", "ngpu": ngpu, "vram": vram, "ram": 4.0, "cpus": 2, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值", "excl": excl, "tag": None, "hold": False, "dur": 10.0, "cut": 10.0, "allowed": None, "cards": float(ngpu)}  # noqa: E731
        j_60m = [now - 600, now + 3600, "known_60m", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        j_15m = [now - 600, now + 900, "known_15m", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        j_unk = [now - 600, None, "unk_job", [1], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        j_unk2 = [now - 600, None, "unk_job2", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        cut_30m = (now + 1800, False)
        x_host = mk_req(1, 10.0, "host")

        self.assertIsNone(self.m.host_ready_wait(mk_snap([j_60m], cut=cut_30m), x_host, now))
        self.assertIsNone(self.m.host_ready_wait(mk_snap([j_60m, j_unk], cut=cut_30m), x_host, now))
        self.assertEqual(self.m.host_ready_wait(mk_snap([j_15m, j_unk], cut=cut_30m), x_host, now), (1, 1))
        cands = {h: w for h, w in (("h1", self.m.host_ready_wait(mk_snap([j_60m, j_unk], cut=cut_30m), x_host, now)),
                                   ("h2", self.m.host_ready_wait(mk_snap([j_unk, j_unk2], cut=None), x_host, now))) if w is not None}
        self.assertEqual(self.m.pool_hold_pick(cands), "h2")

        s_mix = mk_snap([j_60m, j_unk], ngpus=2, cut=cut_30m)
        self.assertIsNone(self.m.host_ready_wait(s_mix, mk_req(2, 10.0, "gpu"), now))
        self.assertIsNone(self.m.host_ready_wait(s_mix, mk_req(2, 75.0, None), now))
        self.assertEqual(self.m.host_ready_wait(s_mix, mk_req(1, 10.0, "gpu"), now), (1, 1))
        self.assertEqual(self.m.host_ready_wait(s_mix, mk_req(1, 75.0, None), now), (1, 1))
        j_25h = [now - 600, now + self.m.FORECAST_S + 3600, "known_25h", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        self.assertIsNone(self.m.host_ready_wait(mk_snap([j_25h, j_unk], cut=None), x_host, now))


@unittest.skipIf(sys.platform == "win32", "Windows 文件系统不允许共享目录名含冒号 pool:<id>")
class PoolSingleHoldTest(MediumTest):
    def setUp(self):
        self.d = isolated(self, fake_gpus="")
        self.hosts = Hosts(self.d)
        self.m = self.hosts.m
        self.addCleanup(self.hosts.close)

    def _pool_worker(self, hid, pool_hosts, *, ngpus=2, total_mb=81920.0, free_mb=None, mem_gb=128.0, cpu=16.0, own=None, pw=None):
        w = self.hosts.worker(hid)
        pol = {"cap": 1800, "hl": 86400, "w": {}, "own": dict(own or {"pa": "u_a", "pb": "u_b"}),
               "pool": "p1", "pool_hosts": list(pool_hosts), "claim": [{"pool": "p1", "projects": None}],
               **({"pw": dict(pw)} if pw else {})}
        self.hosts.sched(hid, pol)
        w.info = gpu_info(hid, ngpus, total_mb=total_mb, free_mb=free_mb, mem_gb=mem_gb, cpu=cpu)
        return w, pol

    def _put_run(self, w, name, proj, gpus, *, t0, est_min, vram=10.0, ram=4.0, cpus=2, excl=None, pid=99991):
        ent = running_entry(name, proj, gpus, t0=t0, est_min=est_min, vram=vram, ram=ram, cpus=cpus, excl=excl, pid=pid, root=str(self.d))
        w.running[ent["key"]] = ent
        return ent

    def _peer_status(self, hid, ngpus, *, rem_s=None, vram_mb=10240.0, free_mb=81920.0, age=1.0, now=None, cut=None, **extra):
        t = self.hosts.now() if now is None else now
        jobs = [[t - 600, t + rem_s, f"bg_{hid}", [0], [vram_mb], 4.0, 2.0, 1, None, None, 0, 0, []]] if rem_s is not None else []
        room = _peer_room(ngpus, jobs=jobs, cut=cut)
        self.hosts.status(
            hid, age=age, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room,
            info=gpu_info(hid, ngpus, free_mb=free_mb), room=extra.pop("room", {"other_cpu": None}),
            gpu_procs=[], external=[], overrides=extra.pop("overrides", []), **extra,
        )

    def _stub_tick_worker(self, w, *, ka_fn=None):
        w.sample = lambda qs: None
        w.alive_job = lambda j: True
        w.gpu_now = lambda: []
        w.keepalive = ka_fn or (lambda need: None)

    def _admit_step(self, w, pol, now, *, prep_hook=None, assign_holds=True, use=None, cuse=None, active_runs=None, eta_fn=None, raw_gpus=None, launch_fn=None, track_s_jobs=False):
        w.peer_t = 0
        w.peers(now, every=0)
        qs = w.registry()
        w.queue_durs(qs)
        _, reqs = w.requests(qs, False, pol=pol)
        limits = {"tags": {}}
        for r in reqs:
            w.prep(r, now, limits)
            if prep_hook:
                prep_hook(r)
        admit_reqs = [r for r in reqs if not r["held"] and not r["dep"]]
        if assign_holds:
            w.assign_pool_holds(admit_reqs, limits, now, pol)
        launched = []
        gpus = raw_gpus or [(g["i"], g["uuid"], g["free"]) for g in w.info["gpus"]]
        s_box = [w.snapshot(limits, gpus, [])]

        def _place(r):
            S = s_box[0] if track_s_jobs else w.snapshot(limits, gpus, [])
            if launch_fn is not None:
                return w.place(r, S, launch=lambda rr, cs: launch_fn(rr, cs, launched, S))
            def _rec(rr, cs):
                launched.append(rr["name"])
                if track_s_jobs:
                    S["jobs"].append(self.m.acct_job(w.as_job(rr), cs, now, None, S["cpu_cap"], 1))
                return None
            return w.place(r, S, launch=_rec)

        ar = w.active_gpu_runs(now, pol) if active_runs is True else active_runs
        out = self.m.admit(
            admit_reqs, set(), pol, dict(use or {}), now, _place, eta_fn or (lambda r: None),
            cuse=dict(cuse or {}), contended=True, active_runs=ar, holds=w.excl_hold,
        )
        return launched, out

    def test_exclusive_host_single_hold_backfill_and_full_card_cspan(self):
        now = self.hosts.now()
        w1, p1 = self._pool_worker("h1", ["h1", "h2", "h3"], ngpus=2)
        w2, p2 = self._pool_worker("h2", ["h1", "h2", "h3"], ngpus=2)
        w3, p3 = self._pool_worker("h3", ["h1", "h2", "h3"], ngpus=2)
        self.hosts.share("p1", "q_excl", ["bench_host|sleep 10   # exclusive=host gpus=1 vram=10 est_min=30"], "pa")
        self.hosts.share("p1", "q_short", ["short_bf|sleep 10   # gpus=1 vram=10 est_min=5"], "pb")
        self.hosts.share("p1", "q_long", ["long_run|sleep 10   # gpus=1 vram=10 est_min=25"], "pb")
        for w, est_m, rem_s in ((w1, 20.0, 600), (w2, 50.0, 2400), (w3, 70.0, 3600)):
            self._put_run(w, f"bg_{w.host}", "pb", [f"GPU-{w.host}-0"], t0=now - 600, est_min=est_m)
            self._peer_status(w.host, 2, rem_s=rem_s, age=2.0)

        l1, out1 = self._admit_step(w1, p1, now)
        self.assertIn("short_bf", l1)
        self.assertNotIn("long_run", l1)
        self.assertTrue(any(v["cards"] == ["*"] for v in w1.excl_hold.values()))
        self.assertIn("留给等腾空的独占任务", next(why for r, why, _ in out1 if r["name"] == "long_run"))

        for w, pol in ((w2, p2), (w3, p3)):
            launched, out = self._admit_step(w, pol, now)
            self.assertEqual(w.excl_hold, {}, w.host)
            self.assertIn("long_run", launched, w.host)
            row = next((r, why, pos) for r, why, pos in out if r["name"] == "bench_host")
            self.assertEqual((row[2].get("hold_host"), bool(row[2].get("barrier"))), ("h1", False))
            self.assertIn("由主机 h1 预约排空", row[1])

        w1.running.clear()
        w1.excl_hold.clear()
        self._put_run(w1, "bench_host", "pa", ["GPU-h1-0"], t0=now, est_min=30.0, excl="host")
        self.assertEqual(w1.job_cards(w1.running["run:bench_host"]), 2.0)
        w1._contended = True
        w1._init_cspan(w1.running["run:bench_host"])
        w1.update_cspans(self.hosts.advance(60), contended=True)
        spans = w1.running["run:bench_host"]["use"]["c_spans"]
        self.assertEqual(len(spans), 1)
        self.assertAlmostEqual(spans[0][1] - spans[0][0], 60.0, delta=1.0)
        rec = w1.usage_rec(w1.running["run:bench_host"], "0", None, False)
        self.assertEqual((rec["cards"], bool(rec["c_spans"])), (2.0, True))

    def test_exclusive_gpu_single_hold_and_tiebreak(self):
        now = self.hosts.now()
        w1, p1 = self._pool_worker("h1", ["h1", "h2"], ngpus=1)
        w2, p2 = self._pool_worker("h2", ["h1", "h2"], ngpus=1)
        self.hosts.share("p1", "q_xg", ["ex_gpu|sleep 10   # exclusive=gpu gpus=1 vram=10 est_min=20"], "pa")
        self._put_run(w1, "bg1", "pb", ["GPU-h1-0"], t0=now - 610, est_min=20.0)
        self._put_run(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 630, est_min=20.0)
        self._peer_status("h1", 1, rem_s=590)
        self._peer_status("h2", 1, rem_s=570)
        for w, pol, expect_hold in ((w1, p1, True), (w2, p2, False)):
            self._admit_step(w, pol, now)
            self.assertEqual(bool(w.excl_hold), expect_hold, w.host)

    def test_barrier_single_hold_prevents_pool_lockout(self):
        now = self.hosts.now()
        w1, p1 = self._pool_worker("h1", ["h1", "h2"], ngpus=1, free_mb=51200.0)
        w2, p2 = self._pool_worker("h2", ["h1", "h2"], ngpus=1, free_mb=51200.0)
        self.hosts.share("p1", "q_big", ["big_vram|sleep 10   # gpus=1 vram=60 est_min=30"], "pa")
        self.hosts.share("p1", "q_norm", ["norm_job|sleep 10   # gpus=1 vram=10 est_min=30"], "pb")
        self._put_run(w1, "bg1", "pb", ["GPU-h1-0"], t0=now - 600, est_min=20.0, vram=30.0)
        self._put_run(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=60.0, vram=30.0)
        for hid, rem_s in (("h1", 600), ("h2", 3000)):
            self._peer_status(hid, 1, rem_s=rem_s, vram_mb=30720.0, free_mb=51200.0, share={"run": [["pb", 0.375, now - 600, now + rem_s, []]]})
        hook = lambda r: r.__setitem__("since", now - 5 * 3600) if r["name"] == "big_vram" else None  # noqa: E731
        l1, out1 = self._admit_step(w1, p1, now, prep_hook=hook, active_runs=True, eta_fn=lambda r: now + 600)
        self.assertNotIn("norm_job", l1)
        big1 = next(pos for r, _, pos in out1 if r["name"] == "big_vram")
        self.assertEqual((bool(big1.get("barrier")), big1.get("starve")), (True, 240))

        l2, out2 = self._admit_step(w2, p2, now, prep_hook=hook, active_runs=True, eta_fn=lambda r: now + 600)
        self.assertIn("norm_job", l2)
        why2, pos2 = next((why, pos) for r, why, pos in out2 if r["name"] == "big_vram")
        self.assertEqual((bool(pos2.get("barrier")), pos2.get("starve"), pos2.get("hold_host")), (False, 240, "h1"))
        self.assertIn("已等满 240 分钟排最前，本机此刻放不下且已由主机 h1 预约排空", why2)
        self.assertIn("本机不陪等", why2)
        cli = self.m.format_status({"t": now, "waiting": [{"queue": "q.txt", "project": "pa", "name": "big_vram", "why": why2, "pos": pos2, "start": None}]}, up=True, now=now)
        self.assertIn("等满 240 分钟排到最前（已由主机 h1 预约排空，本机不陪等）", cli)
        self.assertNotIn("，屏障", cli)

    def test_failover_on_offline_disk_gate_drain_and_theirs(self):
        now = self.hosts.freeze()
        w2, p2 = self._pool_worker("h2", ["h1", "h2", "h3"], ngpus=1)
        self.hosts.share("p1", "q_excl", ["ex_host|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20"], "pa")
        self._put_run(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=40.0)
        self._peer_status("h3", 1, rem_s=3600)
        pk = self.m.path_key(self.m.list_path(str(self.d / "q_excl"), "jobs/q.txt"))
        cases = [
            ("healthy_h1", {}, "h1"),
            ("offline", {"age": self.m.STATUS_STALE_S + 30}, None),
            ("disk_gate", {"disk_gate": {"on": True, "why": "满盘"}, "pool_holds": [[pk, "ex_host"]]}, None),
            ("mem_gate", {"gate": {"on": True, "at": 0.9}}, None),
            ("drain", {"overrides": [{"kind": "drain", "target": None, "until": None}]}, None),
            ("xhost_theirs", {"room": {"other_cpu": 2.5}}, None),
            ("near_cut", {"cut": (now + 900, False)}, None),
        ]
        for label, extra, expect in cases:
            with self.subTest(case=label):
                self._peer_status("h1", 1, rem_s=600, **extra)
                w2.peer_t = 0
                w2.peers(now, every=0)
                qs = w2.registry()
                w2.queue_durs(qs)
                _, reqs = w2.requests(qs, False, pol=p2)
                for r in reqs:
                    w2.prep(r, now, {"tags": {}})
                w2.assign_pool_holds(reqs, {"tags": {}}, now, p2)
                self.assertEqual(reqs[0].get("no_hold"), expect)

    def test_clock_skew_immune(self):
        now = self.hosts.now()
        w2, p2 = self._pool_worker("h2", ["h1", "h2"], ngpus=1)
        self.hosts.share("p1", "q_excl", ["ex_host|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20"], "pa")
        self._put_run(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=20.0)
        self._peer_status("h1", 1, rem_s=1200, age=-300.0, now=now + 300)
        w2.peer_t = 0
        w2.peers(now, every=0)
        qs = w2.registry()
        w2.queue_durs(qs)
        _, reqs = w2.requests(qs, False, pol=p2)
        for r in reqs:
            w2.prep(r, now, {"tags": {}})
        w2.assign_pool_holds(reqs, {"tags": {}}, now, p2)
        self.assertIsNone(reqs[0].get("no_hold"))

    def test_shared_claim_race_silent_skip_and_continues_next_row(self):
        now = self.hosts.now()
        w2, p2 = self._pool_worker("h2", ["h1", "h2"], ngpus=2)
        q = self.hosts.share("p1", "q_par", ["# labmon: par=2", "j1|sleep 30   # gpus=1 vram=10 est_min=10", "j2|sleep 30   # gpus=1 vram=10 est_min=10", "j3|sleep 30   # gpus=1 vram=10 est_min=10"], "pa")
        qs = w2.registry()
        w2.queue_durs(qs)
        _, reqs = w2.requests(qs, False, pol=p2)
        self.assertEqual([r["name"] for r in reqs], ["j1", "j2"])
        self.assertEqual(self.m.claim_try(q, "j1", "h1", now), (1, None, False))
        for r in reqs:
            w2.prep(r, now, {"tags": {}})
        gpus = [(g["i"], g["uuid"], g["free"]) for g in w2.info["gpus"]]
        with mock.patch.object(self.m.core.subprocess, "Popen", return_value=types.SimpleNamespace(pid=99001)):
            out = self.m.admit(reqs, set(), p2, {"pa": 0.0}, now, lambda r: w2.place(r, w2.snapshot({"tags": {}}, gpus, [])), lambda r: None, cuse={"pa": 0.0}, contended=True)
        w2.note_waits([dict(r, why=why, pos=pos) for r, why, pos in out], reqs, now)
        self.assertEqual(out, [])
        self.assertEqual([j["name"] for j in w2.running.values()], ["j2"])
        self.assertFalse(any(e.get("kind") == "wait" and "领走" in (e.get("msg") or "") for e in self.m.load_jsonl(w2.p.events)))

        q_bad = self.hosts.share("p1", "q_bad", ["jb|sleep 10   # gpus=1 vram=10 est_min=10"], "pb")
        (Path(q_bad["state"]) / self.m.ATTEMPTS).write_text("{bad json", encoding="utf-8")
        att_b, why_b, raced_b = self.m.claim_try(q_bad, "jb", "h2", now)
        self.assertEqual((att_b, raced_b), (None, False))
        self.assertIn("写坏了", why_b)

    def test_pool_single_hold_worst_case_perf_regression(self):
        now = self.hosts.now()
        w, pol = self._pool_worker("h00", [f"h{i:02d}" for i in range(16)], ngpus=4, free_mb=10000.0, mem_gb=256.0, cpu=32.0)
        for j in range(8):
            self._put_run(w, f"bg_{j}", "p_bg", [f"GPU-h00-{j % 4}"], t0=now - 600, est_min=30.0 + j * 10, vram=16.0, ram=8.0, pid=20000 + j)
        for i in range(1, 16):
            hid = f"h{i:02d}"
            jobs = [[now - 600, now + 600 + i * 60 + j * 120, f"bg_{i}_{j}", [j % 4], [16384.0], 8.0, 2.0, 1, None, None, 0, 0, []] for j in range(8)]
            self.hosts.status(hid, age=2.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None}, shared_room=_peer_room(4, jobs=jobs, mem_gb=256.0, cpu=32.0), info=gpu_info(hid, 4, free_mb=10000.0), room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[])
        w.peer_t = 0
        w.peers(now, every=0)
        reqs = []
        for k in range(8):
            q = {"key": f"sq{k}", "root": str(self.d / f"sp{k}"), "jobs": "q.txt", "project": f"p{k}", "gpus": None, "shared": "p1", "pool": "p1", "par": 1, "state": str(self.d), "logs": str(self.d), "stop": "boundary"}
            excl, ngpu, vram = ("host" if k < 4 else ("gpu" if k < 6 else None)), (1 if k < 6 else 4), (20.0 if k < 6 else 60.0)
            r = self.m.new_req("queue", q["key"], q["project"], f"job_{k}", ngpu=ngpu, vram=vram, excl=excl, est_min=30.0, q=q, root=q["root"], queue=q["jobs"])
            r.update(est={"vram": vram, "ram": 16.0, "cpus": 2, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值"}, held=None, dep=None, dur=30.0, cut=36.0, stall=None, since=now - 2400, charge=self.m.charge_hours(self.m.card_share(ngpu, vram, excl, 80.0, 4), 30.0))
            reqs.append(r)
        calls = [0]
        real_place = self.m.sched.place
        t0 = time.perf_counter()
        with mock.patch.object(self.m.sched, "place", side_effect=lambda *a, **kw: (calls.__setitem__(0, calls[0] + 1), real_place(*a, **kw))[1]):
            w.assign_pool_holds(reqs, {"tags": {}}, now, pol)
        self.assertLessEqual(calls[0], 350)
        self.assertLess(time.perf_counter() - t0, 3.0)

    def test_full_tick_writes_pool_holds_and_load_prev_restores(self):
        now = self.hosts.now()
        w1, _ = self._pool_worker("h1", ["h1", "h2"], ngpus=1)
        w2, _ = self._pool_worker("h2", ["h1", "h2"], ngpus=1)
        self.hosts.share("p1", "q_ex", ["ex_h|sleep 30   # exclusive=host gpus=1 vram=10 est_min=20"], "pa")
        self._put_run(w1, "bg1", "pb", ["GPU-h1-0"], t0=now - 600, est_min=20.0)
        self._put_run(w2, "cpu2", "pb", [], t0=now - 600, est_min=60.0, vram=0.0, cpus=4)
        self._peer_status("h1", 1, rem_s=600)
        self._peer_status("h2", 1, rem_s=3000)
        ka_calls = []
        self._stub_tick_worker(w1)
        self._stub_tick_worker(w2, ka_fn=lambda need: ka_calls.append(bool(need)))

        with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h1-0", 70000.0)]):
            w1.peer_t = 0
            w1.tick(w1.registry(), False)
        st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        self.assertEqual((len(st1.get("pool_holds") or ()), st1["pool_holds"][0][1], (st1.get("shared_room") or {}).get("nrun")), (1, "ex_h", 1))
        self.assertEqual(self.hosts.worker("h1").pool_holds, st1["pool_holds"])

        with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h2-0", 70000.0)]):
            w2.peer_t = 0
            w2.tick(w2.registry(), False)
        st2 = json.loads(Path(w2.p.status).read_text(encoding="utf-8"))
        self.assertEqual((bool(st2.get("pool_holds")), bool((st2.get("room") or {}).get("holds")), ka_calls), (False, False, [False]))

    def test_missing_local_needs_and_row_blockers_excluded_from_hold_candidates(self):
        now = self.hosts.now()
        w1, _ = self._pool_worker("h1", ["h1", "h2"], ngpus=1)
        w2, _ = self._pool_worker("h2", ["h1", "h2"], ngpus=1)
        need_path = str(self.d / "only_on_h2.bin")
        q = self.hosts.share("p1", "q_needs", ["# labmon: par=2", f"need_ex|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20 needs={need_path}", "plain_ex|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20"], "pa")
        q1 = self.hosts.share("p1", "q_need1", [f"need_only|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20 needs={need_path}"], "pa")
        self._put_run(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=30.0)
        self._stub_tick_worker(w1)
        self._stub_tick_worker(w2)

        with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h1-0", 81920.0)]):
            w1.peer_t = 0
            w1.tick([q1], False)
        st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        self.assertTrue(next(s for s in st1["shared_lists"] if s["root"] == q1["root"])["take"])
        self.assertTrue(next(x for x in st1["waiting"] if x.get("name") == "need_only")["miss"])
        pk1 = self.m.path_key(self.m.list_path(q1["root"], q1["jobs"]))
        self.assertEqual((self.m.host_can_hold(st1, "p1", "pa", pk1, "need_only"), self.m.host_can_hold(st1, "p1", "pa", pk1, "other_row")), (False, True))

        Path(need_path).write_bytes(b"ok")
        launched_h2 = []
        with mock.patch.object(w2, "launch", lambda r, cs: launched_h2.append(r["name"]) and None), \
                mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h2-0", 70000.0)]):
            w2.peer_t = 0
            w2.tick([q1, self.hosts.share("p1", "q_long2", ["long_other2|sleep 10   # gpus=1 vram=10 est_min=40"], "pb")], False)
        st2 = json.loads(Path(w2.p.status).read_text(encoding="utf-8"))
        self.assertIn([pk1, "need_only"], st2.get("pool_holds") or [])
        self.assertTrue(any(v.get("cards") == ["*"] for v in ((st2.get("room") or {}).get("holds") or {}).values()))
        self.assertNotIn("long_other2", launched_h2)

        pk_q = self.m.path_key(self.m.list_path(q["root"], q["jobs"]))
        base_st = dict(st1, shared_lists=[{"root": q["root"], "jobs": q["jobs"], "project": "pa", "pool": "p1", "take": True, "empty": False}], waiting=[])
        for bad_w in ({"name": "plain_ex", "miss": True}, {"name": "plain_ex", "held": "deadline"}, {"name": "plain_ex", "dep": "wait"}, {"name": "plain_ex", "elsewhere": ["h9", "plain_ex"]}, {"name": None, "why": "已暂停"}):
            self.assertFalse(self.m.host_can_hold(dict(base_st, waiting=[{"kind": "queue", "root": q["root"], "queue": q["jobs"], **bad_w}]), "p1", "pa", pk_q, "plain_ex"), bad_w)
        self.assertTrue(self.m.host_can_hold(dict(base_st, waiting=[{"kind": "queue", "root": q["root"], "queue": q["jobs"], "name": "plain_ex", "miss": False, "held": None, "dep": None}]), "p1", "pa", pk_q, "plain_ex"))

    def test_starve_scenario_a_already_running_user_never_beats_high_weight(self):
        now = self.hosts.now()
        own = {"p_low": "u_low", "p_low2": "u_low", "p_hi": "u_high"}
        pw = {"u_high": 4.0, "u_low": 1.0}
        w1, p1 = self._pool_worker("h1", ["h1", "h2"], ngpus=1, own=own, pw=pw)
        w2, p2 = self._pool_worker("h2", ["h1", "h2"], ngpus=1, own=own, pw=pw)
        self.hosts.share("p1", "q_low", ["low_wait|sleep 10   # gpus=1 vram=50 est_min=30"], "p_low")
        self.hosts.share("p1", "q_hi", ["hi_new|sleep 10   # gpus=1 vram=50 est_min=30"], "p_hi")
        self._put_run(w1, "low_bg", "p_low2", ["GPU-h1-0"], t0=now - 600, est_min=30.0, vram=10.0)
        self._peer_status("h1", 1, rem_s=1200, share={"run": [["p_low2", 0.125, now - 600, now + 1200, []]]}, running=[{"project": "p_low2", "name": "low_bg", "gpus": ["GPU-h1-0"], "hold": False}])
        self._peer_status("h2", 1, share={"run": []}, running=[])

        for label, w, pol, mark_no_hold, raw_free in (("holder_h1", w1, p1, False, 66560.0), ("non_holder_h2", w2, p2, True, 56320.0)):
            def _hook(r):
                r["since"] = now - 5 * 3600 if r["name"] == "low_wait" else now - 60
                if mark_no_hold and r["name"] == "low_wait":
                    r["no_hold"] = "h1"
            launched, out = self._admit_step(w, pol, now, prep_hook=_hook, assign_holds=False, use={"p_low": 20.0, "p_hi": 0.0}, cuse={"p_low": 20.0, "p_hi": 0.0}, active_runs=True, raw_gpus=[(0, f"GPU-{w.host}-0", raw_free)], track_s_jobs=True)
            self.assertEqual(launched, ["hi_new"], label)
            self.assertNotIn("starve", next(pos for r, _, pos in out if r["name"] == "low_wait"), label)

        w2.running.clear()
        self._put_run(w2, "low_cpu", "p_low2", [], t0=now - 600, est_min=30.0, vram=0.0, cpus=2)
        self._put_run(w2, "hold_low", "p_low2", [], t0=now - 600, est_min=30.0, vram=0.0, cpus=0)
        self._peer_status("h1", 1, share={"run": []}, running=[])
        w2.peer_t = 0
        w2.peers(now, every=0)
        self.assertEqual(self.m.starve_active_owners(p2, w2.active_gpu_runs(now, p2), now=now), set())

    def test_starve_scenario_b_par4_single_quota_across_pool_and_race_skip(self):
        now = self.hosts.now()
        own, pw = {"p_low": "u_low", "p_hi": "u_high"}, {"u_high": 4.0, "u_low": 1.0}
        w1, p1 = self._pool_worker("h1", ["h1", "h2"], ngpus=2, own=own, pw=pw)
        w2, p2 = self._pool_worker("h2", ["h1", "h2"], ngpus=2, own=own, pw=pw)
        q_low = self.hosts.share("p1", "q_low", ["# labmon: par=4"] + [f"low_{i}|sleep 30   # gpus=1 vram=50 est_min=30" for i in range(1, 5)], "p_low")
        self.hosts.share("p1", "q_hi", ["# labmon: par=4"] + [f"hi_{i}|sleep 30   # gpus=1 vram=50 est_min=30" for i in range(1, 5)], "p_hi")
        self._peer_status("h1", 2, share={"run": []}, running=[])
        self._peer_status("h2", 2, share={"run": []}, running=[])

        def _claim_launch(w):
            def _fn(r, cs, launched, _S):
                att, why, raced = self.m.claim_try(r["q"], r["name"], w.host, now)
                if att is None:
                    return self.m.SKIP if raced else (why or "认领失败", False)
                self.m.confirm_claim(r["q"], r["name"], w.host, att, 30000 + len(launched))
                self._put_run(w, r["name"], r["project"], [c["uuid"] for c in cs], t0=now, est_min=30.0, vram=50.0, pid=30000 + len(launched))
                launched.append(r["name"])
                return None
            return _fn

        hook = lambda r: r.__setitem__("since", now - 5 * 3600 if r["project"] == "p_low" else now - 60)  # noqa: E731
        l1, out1 = self._admit_step(w1, p1, now, prep_hook=hook, assign_holds=False, use={"p_low": 20.0, "p_hi": 0.0}, cuse={"p_low": 20.0, "p_hi": 0.0}, active_runs=True, launch_fn=_claim_launch(w1))
        self.assertEqual(l1, ["low_1", "hi_1"])
        self.assertTrue(all("starve" not in pos for r, _, pos in out1 if r["project"] == "p_low"))

        w2.peer_t = now
        qs2 = w2.registry()
        w2.queue_durs(qs2)
        _, reqs2 = w2.requests(qs2, False, pol=p2)
        for r in reqs2:
            w2.prep(r, now, {"tags": {}})
            hook(r)
        l2 = []
        out2 = self.m.admit(reqs2, set(), p2, {"p_low": 20.0, "p_hi": 0.0}, now, lambda r: w2.place(r, w2.snapshot({"tags": {}}, [(g["i"], g["uuid"], g["free"]) for g in w2.info["gpus"]], []), launch=lambda rr, cs: _claim_launch(w2)(rr, cs, l2, None)), lambda r: None, cuse={"p_low": 20.0, "p_hi": 0.0}, contended=True, active_runs=w2.active_gpu_runs(now, p2))
        self.assertEqual(l2, ["hi_2", "hi_3"])
        self.assertTrue(all("starve" not in pos for r, _, pos in out2 if r["project"] == "p_low"))

        r_l1, r_l2, r_hi = ({"key": k, "kind": "queue", "project": pr, "name": nm, "since": s, "dur": 30.0, "charge": 0.5, "ngpu": 1, "excl": None}
                            for k, pr, nm, s in (("k1", "p_low", "low_1", now - 5 * 3600), ("k2", "p_low", "low_2", now - 5 * 3600), ("kh", "p_hi", "hi_1", now - 60)))
        for skip_tok, expect in ((self.m.SKIP_ACTIVE, ["hi_1", "low_2"]), (self.m.SKIP, ["low_2", "hi_1"])):
            picked = []
            self.m.admit([r_l1, r_l2, r_hi], set(), p2, {"p_low": 20.0, "p_hi": 0.0}, now, lambda r: skip_tok if r["name"] == "low_1" else (picked.append(r["name"]) and None), cuse={"p_low": 20.0, "p_hi": 0.0}, contended=True, active_runs=[])
            self.assertEqual(picked, expect)
        self.assertTrue(os.path.exists(os.path.join(q_low["state"], "current")))

    def _run_skip_quota_case(self, w2, p2, now, tag, q_a_lines, mutate, expect_first):
        q_a = self.hosts.share("p1", f"qa_{tag}", q_a_lines, "p_low1")
        q_b = self.hosts.share("p1", f"qb_{tag}", [f"keep_{tag}|sleep 10   # gpus=1 vram=50 est_min=30"], "p_low2")
        q_h = self.hosts.share("p1", f"qh_{tag}", [f"hi_{tag}|sleep 10   # gpus=1 vram=50 est_min=30"], "p_hi")
        qs = [q_a, q_b, q_h]
        w2.running.clear()
        w2.shared_claims_active = []
        w2.queue_durs(qs)
        _, reqs = w2.requests(qs, False, pol=p2)
        for r in reqs:
            w2.prep(r, now, {"tags": {}})
            r["since"] = now - 5 * 3600 - 120 if r["project"] == "p_low1" else (now - 5 * 3600 if r["project"] == "p_low2" else now - 60)
        mutate(q_a)
        launched = []
        s_box = [w2.snapshot({"tags": {}}, [(0, "GPU-h2-0", 81920.0)], [])]
        def _pl(r):
            if r["q"] is q_a:
                return w2.start(r["q"], r, [])
            return w2.place(r, s_box[0], launch=lambda rr, cs: (launched.append(rr["name"]), s_box[0]["jobs"].append(self.m.acct_job(w2.as_job(rr), cs, now, None, s_box[0]["cpu_cap"], 1))) and None)
        self.m.admit(reqs, set(), p2, {"p_low1": 20.0, "p_low2": 20.0, "p_hi": 0.0}, now, _pl, lambda r: None, cuse={"p_low1": 20.0, "p_low2": 20.0, "p_hi": 0.0}, contended=True, active_runs=[])
        self.assertEqual(launched, [expect_first], tag)

    def test_skip_deleted_and_done_rows_never_consume_starve_quota(self):
        now = self.hosts.now()
        w2, p2 = self._pool_worker("h2", ["h1", "h2"], ngpus=1, own={"p_low1": "u_low", "p_low2": "u_low", "p_hi": "u_high"}, pw={"u_high": 4.0, "u_low": 1.0})
        w2._tick_pol = p2
        cases = [
            ("del", ["gone_del|sleep 10   # gpus=1 vram=50 est_min=30"], lambda q: Path(q["jobs_path"]).write_text("# empty\n", encoding="utf-8"), "keep_del"),
            ("done", ["done_row|sleep 10   # gpus=1 vram=50 est_min=30"], lambda q: (Path(q["state"]) / "done_row.done").write_text("", encoding="utf-8"), "keep_done"),
            ("cpu", ["cpu_row|sleep 10   # gpus=0 cpus=2 est_min=30"], lambda q: self.m.claim_try(q, "cpu_row", "h1", now), "keep_cpu"),
            ("gpu", ["gpu_row|sleep 10   # gpus=1 vram=50 est_min=30"], lambda q: self.m.claim_try(q, "gpu_row", "h1", now), "hi_gpu"),
        ]
        for tag, lines, fn, exp in cases:
            with self.subTest(case=tag):
                self._run_skip_quota_case(w2, p2, now, tag, lines, fn, exp)
        self.assertTrue(any(x[0] == "p_low1" and x[1] == "h1" and x[3] == "gpu_row" for x in w2.shared_claims_active))

        p2["pool_hosts"] = ["h1", "h2", "h3", "h_dead"]
        w2._tick_pol = p2
        self.hosts.status("h1", age=1.0, share={"run": []}, running=[])
        self.hosts.status("h3", age=1.0, share={"run": []}, running=[])
        self.hosts.status("h_dead", age=3600.0, share={"run": []}, running=[])
        w2.peer_t = 0
        w2.peers(now, every=0)
        self.assertEqual(("h3" in w2.peer_st, "h_dead" in w2.peer_st), (True, False))
        self._run_skip_quota_case(w2, p2, now, "stale", ["# labmon: par=2", "wait_gpu|sleep 10   # gpus=1 vram=50 est_min=30", "frozen_gpu|sleep 10   # gpus=1 vram=50 est_min=30", "live_cpu|sleep 10   # gpus=0 cpus=2 est_min=30"],
                                  lambda q: (self.m.claim_try(q, "frozen_gpu", "h_dead", now - 3600), self.m.claim_try(q, "live_cpu", "h3", now)), "keep_stale")
        self.assertEqual((w2.shared_claims_active, w2.peer_gpu_runs(now, p2)), ([], []))

    def test_starve_scenario_c_non_holder_preempts_when_fits_and_releases_holder(self):
        now = self.hosts.now()
        own, pw = {"p_low": "u_low", "p_hi": "u_high"}, {"u_high": 4.0, "u_low": 1.0}
        w1, p1 = self._pool_worker("h1", ["h1", "h2"], ngpus=1, own=own, pw=pw)
        w2, p2 = self._pool_worker("h2", ["h1", "h2"], ngpus=1, own=own, pw=pw)
        self._stub_tick_worker(w1)
        self._stub_tick_worker(w2)
        q_starve = self.hosts.share("p1", "q_starve", ["big_starve|sleep 30   # gpus=1 vram=50 est_min=30"], "p_low")
        self.hosts.share("p1", "q_hi", ["hi_new|sleep 30   # gpus=1 vram=50 est_min=30"], "p_hi")
        self._put_run(w1, "bg1", "p_other", ["GPU-h1-0"], t0=now - 600, est_min=20.0, vram=40.0)
        self._peer_status("h2", 1, rem_s=3000, vram_mb=40960.0, share={"run": []}, running=[])

        qs1 = w1.registry()
        w1.wsince = {next(q["key"] for q in qs1 if q["root"] == q_starve["root"]): ("big_starve", now - 5 * 3600, False)}
        with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h1-0", 40960.0)]):
            w1.peer_t = 0
            w1.tick(qs1, False)
        st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        self.assertTrue(any(p[1] == "big_starve" for p in (st1.get("pool_holds") or ())))

        self._peer_status("h1", 1, rem_s=600, vram_mb=40960.0, pool_holds=st1.get("pool_holds") or [], share={"run": []}, running=[])
        def _hook(r):
            r["since"] = now - 5 * 3600 if r["name"] == "big_starve" else now - 60
            if r["name"] == "big_starve":
                r["no_hold"], r["hold_eta"] = "h1", "（预计约 10 分钟后腾空）"
        def _launch_h2(r, cs, launched, _S):
            att, why, raced = self.m.claim_try(r["q"], r["name"], w2.host, now)
            if att is None:
                return self.m.SKIP if raced else (why, False)
            self.m.confirm_claim(r["q"], r["name"], w2.host, att, 40001)
            self._put_run(w2, r["name"], r["project"], [c["uuid"] for c in cs], t0=now, est_min=30.0, vram=50.0, pid=40001)
            launched.append(r["name"])
            return None
        l2, _ = self._admit_step(w2, p2, now, prep_hook=_hook, assign_holds=False, use={"p_low": 20.0, "p_hi": 0.0}, cuse={"p_low": 20.0, "p_hi": 0.0}, active_runs=True, launch_fn=_launch_h2)
        self.assertEqual(l2, ["big_starve"])
        with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h1-0", 40960.0)]):
            w1.peer_t = 0
            w1.tick(w1.registry(), False)
        self.assertFalse(any(p[1] == "big_starve" for p in (json.loads(Path(w1.p.status).read_text(encoding="utf-8")).get("pool_holds") or ())))

        q_ex = self.hosts.share("p1", "q_ex_s", ["ex_starve|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20"], "p_low")
        w2.running.clear()
        self._put_run(w2, "bg_ex", "p_other", ["GPU-h2-0"], t0=now - 600, est_min=40.0, vram=10.0)
        w2.queue_durs([q_ex])
        _, reqs_ex = w2.requests([q_ex], False, pol=p2)
        for r in reqs_ex:
            w2.prep(r, now, {"tags": {}})
            r.update(since=now - 5 * 3600, no_hold="h1", hold_eta="（预计约 10 分钟后腾空）")
        out_ex = self.m.admit(reqs_ex, set(), p2, {}, now, lambda r: w2.place(r, w2.snapshot({"tags": {}}, [(0, "GPU-h2-0", 70000.0)], [])), lambda r: None, cuse={}, contended=True, active_runs=[])
        self.assertEqual((w2.excl_hold, len(out_ex), bool(out_ex[0][2].get("barrier")), out_ex[0][2].get("starve"), out_ex[0][2].get("hold_host")), ({}, 1, False, 240, "h1"))
        self.assertEqual(out_ex[0][1], "已等满 240 分钟排最前，本机此刻放不下且已由主机 h1 预约排空（预计约 10 分钟后腾空），本机不陪等")

    def _put_h1_zero_vram(self, w1, now, t1_val, est_min=25.0, running_on=True):
        running = [{"project": "p_low_zero", "name": "z_gpu", "gpus": ["GPU-h1-0"], "vram": 0.0, "t0": now - 600, "est_min": est_min, "hold": False}] if running_on else []
        plan = {"t": now, "lanes": [{"project": "p_low_zero", "kind": "queue", "jobs": [{"name": "z_gpu", "run": True, "t0": round(now - 600), "t1": None if t1_val is None else round(t1_val), "gpus": [0]}]}]} if running_on else {"t": now, "lanes": []}
        sh_run = [["p_low_zero", 0.0, now - 600, round(t1_val) if t1_val is not None else now + 1800, []]] if running_on else []
        self.hosts.status("h1", age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None}, shared_room=_peer_room(1), info=w1.info, room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[], share={"run": sh_run}, running=running, plan=plan)

    def _add_local_q(self, w, name, project, line):
        rdir = self.d / name
        (rdir / "jobs").mkdir(parents=True, exist_ok=True)
        (rdir / "jobs" / "q.txt").write_text(line + "\n", encoding="utf-8")
        (rdir / "state").mkdir(exist_ok=True)
        touch_changed(Path(w.p.queues) / f"{name}.json", json.dumps({"root": str(rdir), "jobs": "jobs/q.txt", "project": project, "gpus": None}))
        return rdir

    def _run_backlog_starve(self, w2, p2, now):
        bl_starve = w2.peer_gpu_runs(now, p2)
        est = {"vram": 50.0, "ram": 4.0, "cpus": 2, "src": "hint", "ram_src": "hint", "cpu_src": "hint"}
        h_sp = {"ngpu": 1, "vram": 50.0, "ram": 4.0, "cpus": 2, "excl": None, "tag": None, "deps": [], "deps_any": [], "gang": None, "gn": None, "needs": []}
        bl_lists = [
            {"key": "bl_lo", "project": "p_low", "par": 1, "since": now - 5 * 3600, "run": [], "hosts": ["h2"], "jobs": [w2.job_spec("low_bl", h_sp, est, 30.0, None, 36.0)]},
            {"key": "bl_hi", "project": "p_hi", "par": 1, "since": now - 60, "run": [], "hosts": ["h2"], "jobs": [w2.job_spec("hi_bl", h_sp, est, 30.0, None, 36.0)]},
        ]
        bl0, _ = self.m.backlog_sched(now, bl_lists, {"h2": _peer_room(1)}, pol=p2, use={"p_low": 20.0, "p_hi": 0.0}, cuse={"p_low": 20.0, "p_hi": 0.0}, peer_runs=w2.share_parts(now, p2)[0], starve_runs=bl_starve)
        bl20, _ = self.m.backlog_sched(now, bl_lists, {"h2": _peer_room(1, jobs=[[now, now + 1200, "bg_h2", [0], [51200.0], 4.0, 2.0, 1, None, None, 0, 0, []]])}, pol=p2, use={"p_low": 20.0, "p_hi": 0.0}, cuse={"p_low": 20.0, "p_hi": 0.0}, peer_runs=w2.share_parts(now, p2)[0], starve_runs=bl_starve)
        return ({e["name"]: round((e["t0"] - now) / 60) for e in bl0}, {e["name"]: round((e["t0"] - now) / 60) for e in bl20})

    def test_peer_zero_vram_gpu_run_consistent_across_admit_forecast_backlog_fit(self):
        now = self.hosts.now()
        own, pw = {"p_low": "u_low", "p_low_zero": "u_low", "p_hi": "u_high"}, {"u_high": 4.0, "u_low": 1.0}
        w1, _ = self._pool_worker("h1", ["h1", "h2"], ngpus=1, own=own, pw=pw)
        w2, p2 = self._pool_worker("h2", ["h1", "h2"], ngpus=1, own=own, pw=pw)
        self.hosts.usage("h1", [usage_row("past_lo", "p_low", now - 7200, now - 3600, cards=20.0, c_spans=[[now - 7200, now - 3600]])])
        w2.reload_hist()
        r_lo = self._add_local_q(w2, "loc_lo", "p_low", "low_wait|sleep 10   # gpus=1 vram=50 est_min=30")
        self._add_local_q(w2, "loc_hi", "p_hi", "hi_new|sleep 10   # gpus=1 vram=50 est_min=30")
        self._put_h1_zero_vram(w1, now, now + 900)

        qs2 = w2.registry()
        w2.wsince = {next(q["key"] for q in qs2 if q["root"] == str(r_lo)): ("low_wait", now - 5 * 3600, False)}
        hook = lambda r: r.__setitem__("since", now - 5 * 3600 if r["name"] == "low_wait" else now - 60)  # noqa: E731
        launched, out_a = self._admit_step(w2, p2, now, prep_hook=hook, assign_holds=False, use={"p_low": 20.0, "p_hi": 0.0}, cuse={"p_low": 20.0, "p_hi": 0.0}, active_runs=True, track_s_jobs=True)
        self.assertEqual(launched, ["hi_new"])
        self.assertNotIn("starve", next(pos for r, _, pos in out_a if r["name"] == "low_wait"))

        _, reqs2 = w2.requests(qs2, False, pol=p2)
        for r in reqs2:
            w2.prep(r, now, {"tags": {}})
            hook(r)
        plan_m = lambda base: {j["name"]: round((j["t0"] - base) / 60) for ln in w2.plan["lanes"] for j in ln["jobs"] if not j.get("run")}  # noqa: E731
        w2.forecast(qs2, reqs2, {"tags": {}}, now, p2)
        self.assertEqual((plan_m(now)["hi_new"], plan_m(now)["low_wait"]), (0, 30))

        t_prev = w2.plan["t"]
        self._put_h1_zero_vram(w1, now, now + 2700, est_min=55.0)
        w2.peer_t = 0; w2.peers(now + 5, every=0); w2.forecast(qs2, reqs2, {"tags": {}}, now + 5, p2)
        self.assertNotEqual(w2.plan["t"], t_prev)
        self._put_h1_zero_vram(w1, now, None, running_on=False)
        w2.peer_t = 0; w2.peers(now + 10, every=0); w2.forecast(qs2, reqs2, {"tags": {}}, now + 10, p2)
        self.assertEqual((plan_m(now + 10)["low_wait"], plan_m(now + 10)["hi_new"]), (0, 30))

        self._put_h1_zero_vram(w1, now, now - 60, est_min=5.0)
        w2.peer_t = 0; w2.peers(now + 15, every=0); w2.forecast(qs2, reqs2, {"tags": {}}, now + 15, p2)
        t_over = w2.plan["t"]
        self.assertEqual((plan_m(now + 15)["hi_new"], plan_m(now + 15)["low_wait"]), (0, 30))
        w2.peer_t = 0; w2.peers(now + 80, every=0); w2.forecast(qs2, reqs2, {"tags": {}}, now + 80, p2)
        self.assertEqual(w2.plan["t"], t_over)

        t_unk = None
        for dt_s in (20, 100):
            self.hosts.status("h1", age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None}, shared_room=_peer_room(1), info=w1.info, room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[], share={"run": [["p_low_zero", 0.5, now - 600, now + dt_s + 1800, []]]}, running=[{"project": "p_low_zero", "name": "unk_gpu", "gpus": ["GPU-h1-0"], "vram": 10.0, "t0": now - 600, "est_min": None, "hold": False}], plan={"t": now + dt_s, "lanes": [{"project": "p_low_zero", "kind": "queue", "jobs": [{"name": "unk_gpu", "run": True, "t0": round(now - 600), "t1": None, "gpus": [0]}]}]})
            w2.peer_t = 0; w2.peers(now + dt_s, every=0); w2.forecast(qs2, reqs2, {"tags": {}}, now + dt_s, p2)
            if dt_s == 20:
                t_unk = w2.plan["t"]
            else:
                self.assertEqual(w2.plan["t"], t_unk)

        self._put_h1_zero_vram(w1, now, now + 900)
        self._put_run(w2, "bg_h2", "p_other", ["GPU-h2-0"], t0=now, est_min=20.0, vram=50.0)
        w2.peer_t = 0; w2.peers(now, every=0); w2.plan_key = None; w2.forecast(qs2, reqs2, {"tags": {}}, now, p2)
        self.assertEqual((plan_m(now)["low_wait"], plan_m(now)["hi_new"]), (20, 50))
        self.assertEqual(self._run_backlog_starve(w2, p2, now), ({"hi_bl": 0, "low_bl": 30}, {"low_bl": 20, "hi_bl": 50}))

    def _setup_fit_starve_env(self, now):
        own = {"p_a1": "u_alice", "p_a2": "u_alice", "p_b": "u_bob"}
        w1, _ = self._pool_worker("h1", ["h1", "h2"], ngpus=1, own=own)
        w2, _ = self._pool_worker("h2", ["h1", "h2"], ngpus=1, own=own)
        cfg = {"wait_cap_min": 30, "half_life_h": 24, "weight": {}, "owner": own, "person_weight": {"u_bob": 4.0, "u_alice": 1.0}, "pool": "p1", "pool_hosts": ["h1", "h2"], "claim": [{"pool": "p1", "projects": None}]}
        self.hosts.sched("h1", cfg)
        self.hosts.sched("h2", cfg)
        q_sh = self.hosts.share("p1", "sh_a2", ["a_run|sleep 10   # gpus=1 vram=20 est_min=30", "a_cpu|sleep 10   # gpus=0 ram=1 cpus=1 est_min=30"], "p_a2")
        r_a1 = self._add_local_q(w1, "loc_a1", "p_a1", "big1|sleep 10   # gpus=1 vram=60 est_min=60")
        r_b = self.d / "loc_b"
        (r_b / "jobs").mkdir(parents=True, exist_ok=True)
        (r_b / "jobs" / "q.txt").write_text("s1|sleep 10   # gpus=1 vram=10 est_min=30\n", encoding="utf-8")
        (r_b / "state").mkdir(exist_ok=True)
        st1 = {
            "t": now, "host": "h1", "info": w1.info, "running": [], "overrides": [], "external": [], "gpu_procs": [],
            "room": {"gpus": {"GPU-h1-0": 81920.0}, "ram": 120.0, "margin": 8.0, "cpu_cap": 16, "cpu": 16.0, "other_cpu": 0.0, "owner": []},
            "share": {"use": {"p_a1": 20.0, "p_b": 0.0}, "cuse": {"p_a1": 20.0, "p_b": 0.0}, "contended": True, "run": [], "wait": ["p_a1"]},
            "waiting": [{"kind": "queue", "project": "p_a1", "name": "big1", "root": str(r_a1), "queue": "jobs/q.txt", "since": now - 5 * 3600, "gpu_n": 1, "why": "显存不够", "pos": {"n": 1, "barrier": True, "starve": 240, "until": round(now + 1800)}}],
        }
        self.hosts.status("h1", age=0.0, **{k: v for k, v in st1.items() if k not in ("host", "t")})
        self.hosts.status("h2", age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None}, info=w2.info, running=[], share={"run": []}, overrides=[], external=[], gpu_procs=[])
        q_b = self.m.load_queue({"_slug": self.m.qslug(str(r_b), "jobs/q.txt"), "root": str(r_b), "jobs": "jobs/q.txt", "project": "p_b"})
        return w1, w2, q_sh, r_b, q_b, st1

    def test_fit_queue_block_reads_live_shared_claims_consistent_with_tick(self):
        now = self.hosts.now()
        w1, w2, q_sh, r_b, q_b, st1 = self._setup_fit_starve_env(now)
        pol1 = w1.policy()
        cur_p = Path(q_sh["state"]) / "current"
        cur_p.write_text(self.m.cur_line("a_run", 12345, now - 5, "h2", 1) + "\n", encoding="utf-8")

        fh = self.m.FitHost("h1", st1, [], {})
        r_s1, e_s1, x_s1 = fh.req(q_b, "s1", "sleep 10   # gpus=1 vram=10 est_min=30", None)
        self.assertIsNone(fh.queue_block(r_s1, x_s1, now))
        say, why = fh.open(r_s1, e_s1, x_s1, now)
        self.assertEqual((say is not None, why), (True, None))

        buf, _ = io.StringIO(), self.hosts.clock.set(now)
        with redirect_stdout(buf):
            self.assertEqual(self.m.fit_list(w1.p, str(r_b), "jobs/q.txt", "p_b", ["h1"]), 0)
        self.assertIn("合计可再开 1 条车道", buf.getvalue())

        w1.peer_t = 0
        qs1 = w1.registry()
        w1.queue_durs(qs1)
        _, reqs1 = w1.requests(qs1, False, pol=pol1)
        req_big = next(r for r in reqs1 if r["name"] == "big1")
        req_s1 = self.m.queue_req(q_b, self.m.job_of("s1", "sleep 10   # gpus=1 vram=10 est_min=30"))
        for r in (req_big, req_s1):
            w1.prep(r, now, {"tags": {}})
        req_big["since"], req_s1["since"] = now - 5 * 3600, now - 30
        launched = []
        out_tick = self.m.admit([req_big, req_s1], set(), pol1, {"p_a1": 20.0, "p_b": 0.0}, now, lambda r: (launched.append(r["name"]) and None) if r["name"] == "s1" else ("显存不够", True), lambda r: now + 1800, cuse={"p_a1": 20.0, "p_b": 0.0}, contended=True, active_runs=w1.active_gpu_runs(now, pol1))
        self.assertEqual(launched, ["s1"])
        self.assertNotIn("starve", next(pos for r, _, pos in out_tick if r["name"] == "big1"))

        neg_cases = [
            ("cpu_only", lambda: cur_p.write_text(self.m.cur_line("a_cpu", 12346, now - 5, "h2", 2) + "\n", encoding="utf-8")),
            ("stale_dead", lambda: cur_p.write_text(self.m.cur_line("a_run", 12347, now - 3600, "h_dead", 3) + "\n", encoding="utf-8")),
            ("returned", lambda: (write_atomic(Path(w1.p.returned), json.dumps({"hosts": ["h2"]})), cur_p.write_text(self.m.cur_line("a_run", 12348, now - 5, "h2", 4) + "\n", encoding="utf-8"))),
            ("orphan", lambda: (write_atomic(Path(w1.p.returned), json.dumps({"hosts": []})), self.hosts.status("h2", age=0.0, caps=list(self.m.CAPS), shared_pools=[], shared_scope={}, info=w2.info, running=[], share={"run": []}, overrides=[], external=[], gpu_procs=[]), cur_p.write_text(self.m.cur_line("a_run", 12349, now - 120, "h2", 5) + "\n", encoding="utf-8"))),
            ("out_of_pool", lambda: (self.hosts.status("h_out", age=1.0, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None}, info=w2.info, running=[], share={"run": []}, overrides=[], external=[], gpu_procs=[]), cur_p.write_text(self.m.cur_line("a_run", 12350, now - 5, "h_out", 6) + "\n", encoding="utf-8"))),
        ]
        for label, setup_fn in neg_cases:
            with self.subTest(case=label):
                setup_fn()
                fh_n = self.m.FitHost("h1", st1, [], {})
                r_, _, x_ = fh_n.req(q_b, "s1", "sleep 10   # gpus=1 vram=10 est_min=30", None)
                blk = fh_n.queue_block(r_, x_, now)
                self.assertIsNotNone(blk, label)
                self.assertIn("排到最前", blk, label)

    def test_pool_holder_barrier_releases_old_reservation_and_non_holder_keeps_peer(self):
        """共享算力池：承接机满 cap 屏障放行并清除旧独占预约；非承接机 no_hold 不建屏障、不撤预约且空卡可直接抢跑。"""
        now = self.hosts.now()
        w1, p1 = self._pool_worker("h1", ["h1", "h2", "h3"], ngpus=1)
        w2, p2 = self._pool_worker("h2", ["h1", "h2", "h3"], ngpus=1)
        self.hosts.share("p1", "q_excl", ["e1|sleep 10   # exclusive=gpu gpus=1 vram=10 est_min=30"], "pa")
        self.hosts.share("p1", "q_wait", ["b1|sleep 10   # gpus=1 vram=10 est_min=40"], "pb")
        # 1) 承接机 h1：e1 残留旧预约，b1 等满 cap 且用量更低排在前面，卡空后 b1 破环放行
        qs1 = w1.registry()
        _, reqs1 = w1.requests(qs1, False, pol=p1)
        e_key1 = next(r["key"] for r in reqs1 if r["name"] == "e1")
        w1.excl_hold[e_key1] = {"cards": ["GPU-h1-0"], "until": None}
        l1, _ = self._admit_step(
            w1, p1, now, use={"pa": 5.0, "pb": 0.0}, cuse={"pa": 5.0, "pb": 0.0},
            assign_holds=False, track_s_jobs=True,
            prep_hook=lambda r: r.__setitem__("since", now - (1900.0 if r["name"] == "b1" else 60.0)),
        )
        self.assertEqual(l1, ["b1"])
        # 2) 非承接机 h2：标记 no_hold="h1" 且有在跑占卡时，满 cap 不建屏障且保留本地无关预约；卡空时仍可直接抢跑
        self._put_run(w2, "bg_h2", "pc", ["GPU-h2-0"], t0=now - 60, est_min=20.0)
        w2.excl_hold["other_local"] = {"cards": ["GPU-h2-0"], "until": now + 600}
        l2, out2 = self._admit_step(
            w2, p2, now, use={"pa": 5.0, "pb": 0.0}, cuse={"pa": 5.0, "pb": 0.0},
            assign_holds=False,
            prep_hook=lambda r: r.update({"since": now - 1900.0, "no_hold": "h1"}),
        )
        self.assertEqual(l2, [])
        self.assertFalse(any(pos.get("barrier") for _, _, pos in out2))
        self.assertIn("other_local", w2.excl_hold)


if __name__ == "__main__":
    unittest.main()
