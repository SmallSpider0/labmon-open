"""并行清单与共享清单的依赖等待、放行与停摆判定离线测试。

已迁至 SmallTest / MediumTest + World + subTest 表驱动，所有测试方法 <= 60 行。
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from labmon import collect as CL  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import probe as P  # noqa: E402
from labmon import waits as W  # noqa: E402
from labmon.state import write_atomic  # noqa: E402
from labmon.worker import pure as WP  # noqa: E402
from tests import fixtures as FX  # noqa: E402
from tests.scenario import World  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402


def _board_deps_with_psnap(w: World, ov_snap: dict, homes: dict, *, pa_snap: dict | None = None):
    """走真实 waits.board_deps_snapshot（隔离项目快照与空 SQLite 查询）。"""
    bstate = FX.mkdtemp(w.case, prefix="labmon-bstate-")
    pdir = bstate / "pa"
    pdir.mkdir(parents=True, exist_ok=True)
    snap_data = pa_snap if pa_snap is not None else {"generated": w.now, "hosts": [], "lanes": [], "jobs": []}
    (pdir / "snapshot.json").write_text(json.dumps(snap_data), encoding="utf-8")
    with mock.patch("labmon.waits.PJ.registered", lambda: ["pa"]), \
            mock.patch("labmon.waits.PJ.project_ids", lambda: ["pa"]), \
            mock.patch("labmon.waits.PJ.out_dir", lambda pid: bstate / pid), \
            mock.patch("labmon.waits.DB.query_usage", lambda **kw: []):
        return W.board_deps_snapshot(ov_snap, t=w.now, ephemeral_recs=[], host_homes=homes)


def _parse_lane_from_wv(wv: dict, q: dict, lid: str, now: float):
    k = os.path.normcase(os.path.normpath(os.path.join(q["root"], q["jobs"])))
    raw = P.queue_gpu_queue(dict(q, worker=wv[k], me="observer"))
    ln, jobs = CL.parse_gpu_queue(raw, now)
    ln["id"], ln["host"], ln["label"] = lid, "t", lid
    for j in jobs:
        j["lane"] = lid
    return wv[k], ln, jobs


class DeadDepClosureUnitTest(SmallTest):
    """唯一纯函数 dead_dep_closure 与 par_window_blocks(skip_dead=...) 单元测试。"""

    def test_transitive_after_vs_afterany_and_mixed(self):
        m = World(self)._default_worker_mod()
        dep_idx = {("pa", "root_fail"): "failed", **{("pa", n): "pending" for n in ("w1", "w2", "w3", "b_any", "c_ok", "both_j", "u1")}}
        lanes = [("pa", ["w1", "w2", "w3", "b_any", "c_ok", "both_j", "u1"],
                  {"w1": [["pa", "root_fail"]], "w2": [["pa", "w1"]], "w3": [["pa", "w2"]],
                   "b_any": [["pa", "root_fail"]], "c_ok": [["pa", "b_any"]], "both_j": [["pa", "root_fail"]]},
                  {"b_any": [["pa", "root_fail"]]}, 4)]
        dd = m.dead_dep_closure(dep_idx, lanes)
        self.assertEqual(set(dd), {("pa", "w1"), ("pa", "w2"), ("pa", "w3"), ("pa", "both_j")})
        self.assertEqual(dd[("pa", "w1")], ("failed", ("pa", "root_fail"), ("pa", "root_fail")))
        self.assertEqual(dd[("pa", "w2")], ("failed", ("pa", "w1"), ("pa", "root_fail")))
        self.assertEqual(dd[("pa", "w3")], ("failed", ("pa", "w2"), ("pa", "root_fail")))
        for alive in ("b_any", "c_ok", "u1"):
            self.assertNotIn(("pa", alive), dd)
        dd_dup = m.dead_dep_closure(
            {("pa", "root_fail"): "failed", ("pa", "b_any"): "pending"},
            [("pa", ["root_fail", "b_any"], {"b_any": [["pa", "root_fail"]]}, {"b_any": [["pa", "root_fail"]]}, 2)],
        )
        self.assertNotIn(("pa", "b_any"), dd_dup)

    def test_intrinsic_cycle_vs_pure_gang_and_par_window_blocks_skip_dead(self):
        m = World(self)._default_worker_mod()
        dep_idx = {("pa", n): "pending" for n in ("g1", "g2", "x", "y", "tail", "u1")}
        lanes = [("pa", ["g1", "g2", "x", "y", "tail", "u1"], {"x": [["pa", "y"]], "y": [["pa", "x"]], "tail": [["pa", "x"]]}, {}, 2)]
        gang_map = {("pa", "g1"): {("pa", "g1"), ("pa", "g2")}, ("pa", "g2"): {("pa", "g1"), ("pa", "g2")}}
        dd = m.dead_dep_closure(dep_idx, lanes, gang_map=gang_map)
        self.assertEqual(set(dd), {("pa", "x"), ("pa", "y"), ("pa", "tail")})
        self.assertEqual(dd[("pa", "tail")], ("cycle", ("pa", "x"), ("pa", "x")))
        self.assertNotIn(("pa", "g1"), dd)
        self.assertNotIn(("pa", "g2"), dd)

        act_mix = {("pa", n) for n in ("D1", "W1", "U1")}
        mix1 = [("pa", ["D1", "W1", "U1"], {"W1": [["pa", "U1"]]}, 2)]
        mix2 = [("pa", ["D1", "W1", "U1"], {"D1": [["pa", "U1"]], "W1": [["pa", "U1"]]}, 2)]
        self.assertEqual(WP.par_window_blocks(mix1, act_mix, skip_dead={("pa", "D1")}), {})
        self.assertEqual(WP.par_window_blocks(mix1, act_mix, skip_dead=set()), {})
        self.assertEqual(WP.par_window_blocks(mix2, act_mix, skip_dead=set()), {})
        self.assertEqual(WP.par_window_blocks(mix2, act_mix, skip_dead={("pa", "D1")}), {})

    def test_candidate_classes_and_serial_head(self):
        m = World(self)._default_worker_mod()
        jobs = [m.queue.job_of(n, "true") for n in ("wait", "dead", "limit", "free", "later")]
        def select(par):
            result = m.queue.window_candidates(enumerate(jobs), "pa", par, 1, {("pa", "dead")},
                                               lambda j: "job_too_long" if j["name"] == "limit" else None,
                                               lambda p, j: j["name"] in ("wait", "dead"))
            return [(i, kind, code) for i, _, kind, code in result]
        self.assertEqual(select(2), [(0, "wait", None), (1, "dead", None), (2, "policy", "job_too_long"), (3, "ready", None)])
        self.assertEqual(select(1), [(0, "ready", None)])

    def test_deep_chain_no_recursion_error(self):
        m = World(self)._default_worker_mod()
        n_depth = 1500
        jobs = [f"w{i}" for i in range(n_depth)]
        dep_idx = {("pa", "root_fail"): "failed", **{("pa", f"w{i}"): "pending" for i in range(n_depth)}}
        dmap = {"w0": [["pa", "root_fail"]], **{f"w{i}": [["pa", f"w{i - 1}"]] for i in range(1, n_depth)}}
        dd = m.dead_dep_closure(dep_idx, [("pa", jobs, dmap, {}, 8)])
        self.assertEqual(len(dd), n_depth)
        self.assertEqual((dd[("pa", f"w{n_depth - 1}")][0], dd[("pa", f"w{n_depth - 1}")][2]), ("failed", ("pa", "root_fail")))


class DeadDepParallelWindowTest(MediumTest):
    """并行清单与共享并行清单真放行、推演、fit 与告警联动测试。"""

    def test_long_chain_and_same_tick_refill_in_order(self):
        world = World(self)
        host = world.host("t").shared()
        rows = ["# labmon: par=2", "A1|true # gpus=0"]
        rows.extend(f"A{i}|true # gpus=0 after=A{i-1}" for i in range(2, 21))
        rows += ["B1|true # gpus=0", "B2|true # gpus=0 after=B1", "C|true # gpus=0"]
        q = world.queue("pa", "chains", rows, on=host)
        self.assertCountEqual(world.tick(host), ["A1", "B1"])
        self.assertFalse(host.worker.dead_deps)
        # 同一轮由 pending 变为 done，死依赖集合没变，A2 仍须抢在 C 前面。
        running = host.worker.running
        del running[next(k for k, j in running.items() if j["name"] == "A1")]
        q.done("A1").running("B1", pid=os.getpid())
        world.advance(10)
        self.assertEqual(world.tick(host, first=False), ["A2"])
        self.assertFalse(host.worker.dead_deps)

    def test_stale_board_and_unknown_eta_do_not_release_dependents(self):
        world = World(self)
        host = world.host("t").standalone()
        q = world.queue("pa", "deps", ["# labmon: par=2", "a|true # gpus=0 after=pb/x",
                        "b|true # gpus=0 afterany=pb/y", "c|true # gpus=0", "d|true # gpus=0",
                        "e|true # gpus=0", "f|true # gpus=0"], on=host)
        path = Path(host.worker.p.deps_board)
        for age, status in ((0, "pending"), (WP.DEPS_BOARD_STALE_S + 1, "done"), (0, "done")):
            jobs = {("pb", "x"): dict(st=status, host="o"),
                    ("pb", "y"): dict(st="pending" if status == "pending" else "failed", host="o")}
            FX.touch_changed(path, json.dumps(WP.encode_deps_board(jobs, [], world.now - age)))
            launched = world.tick(host, queues=[q])
            if status == "pending" or age:
                self.assertCountEqual(launched, ["e", "f"] if age else ["c", "d"])
                self.assertEqual({x["name"]: x["dep"] for x in host.status_dict()["waiting"]}, {"a": "wait", "b": "wait"})
                self.assertFalse({"a", "b"} & {j["name"] for ln in host.status_dict()["plan"]["lanes"] for j in ln["jobs"]})
                host.worker.running.clear()
                q.done(*launched).clear_current()
            else:
                self.assertCountEqual(launched, ["a", "b"])
            world.advance(10)

    def test_wait_only_never_ends_or_sleeps_and_serial_stays_fifo(self):
        world = World(self)
        host = world.host("t").shared()
        up = world.queue("pa", "up", ["up|true # gpus=0"], on=host).paused("暂停")
        q = world.queue("pa", "all", ["# labmon: par=2", "a|true # after=up", "b|true # afterany=up"], on=host)
        serial = world.queue("pa", "serial", ["x|true # gpus=0 after=up", "tail|true # gpus=0"], on=host)
        worker = host.worker
        worker.active.add(q.q["key"])
        for first in (True, False):
            self.assertEqual(world.tick(host, queues=[up, q, serial], first=first), [])
            self.assertIn(q.q["key"], worker.active)
            self.assertNotIn(q.q["key"], worker.reg_idle)
            self.assertFalse(q.q.get("empty") or q.q.get("sleeping"))
            self.assertEqual({x["name"] for x in host.status_dict()["waiting"] if x["dep"]}, {"a", "b", "x"})
            world.advance(WP.IDLE_REG_S + 5)

    def test_non_dependency_blocks_keep_slots(self):
        world = World(self)
        host = world.host("t").shared().gpus(1, total_mb=40000)
        rows = ["# labmon: par=2", "hold_x|true # gpus=0", f"miss|true # gpus=0 needs={world.root}/absent.dat", "free|true # gpus=0"]
        q = world.queue("pa", "reserve", rows, on=host)
        self.assertEqual(world.tick(host, queues=[q]), ["hold_x"])
        self.assertEqual([x["name"] for x in host.status_dict()["waiting"]], ["miss"])
        self.assertEqual([j["name"] for ln in host.status_dict()["plan"]["lanes"] for j in ln["jobs"]], ["hold_x"])
        q2 = world.queue("pa", "resource", ["# labmon: par=2", "big|true # gpus=4", "mate|true # gpus=0 gang=g:2",
                                             "tail|true # gpus=0"], on=host)
        self.assertEqual(world.tick(host, queues=[q2], first=False), [])
        self.assertEqual({x["name"] for x in host.status_dict()["waiting"]}, {"big", "mate"})

    def test_par_list_skips_multiwave_dead_deps_and_keeps_alerts_stable(self):
        w = World(self)
        t = w.host("t").shared().gpus(1, total_mb=40000)
        q_up = w.queue("pa", "up", ["root_fail|true   # gpus=0 est_min=1"], on=t).failed("root_fail", text="boom\n")
        q_mix = w.queue("pa", "mix", [
            "# labmon: par=2", "w1|true   # gpus=0 est_min=10 after=root_fail",
            "w2|true   # gpus=0 est_min=10 after=w1", "w3|true   # gpus=0 est_min=10 after=w2",
            "u1|true   # gpus=0 est_min=10", "u2|true   # gpus=0 est_min=10", "u3|true   # gpus=0 est_min=10",
        ], on=t)
        qs = [q_up, q_mix]

        self.assertEqual(sorted(w.tick(t, queues=qs)), ["u1", "u2"])
        st1 = t.status_dict()
        wmap1 = {x["name"]: x for x in st1["waiting"]}
        for nm in ("w1", "w2", "w3"):
            self.assertEqual(wmap1[nm]["dep"], "failed")
        self.assertIn("上游 root_fail 跑失败了", wmap1["w2"]["why"])
        self.assertIn("上游 root_fail 跑失败了", wmap1["w3"]["why"])
        plan_ln = next(ln for ln in st1["plan"]["lanes"] if ln.get("root") == str(q_mix.root))
        self.assertEqual([j["name"] for j in plan_ln["jobs"]], ["u1", "u2", "u3"])
        self.assertIn("w1", plan_ln["stuck"] or "")
        wv = P.worker_view(t.worker.p.status, 180)
        k_mix = os.path.normcase(os.path.normpath(os.path.join(str(q_mix.root), q_mix.jobs)))
        self.assertEqual((wv[k_mix]["dep"], set(wv[k_mix]["bad"])), ("failed", {"w1", "w2", "w3"}))

        w.advance(10)
        w.tick(t, queues=qs, first=False)
        self.assertEqual({x["name"] for x in t.status_dict()["waiting"] if x["dep"] == "failed"}, {"w1", "w2", "w3"})

        del t.worker.running[next(k for k, j in t.worker.running.items() if j["name"] == "u1")]
        # 保持与 World.tick 写入的进程身份一致，避免误走接管分支探测系统进程。
        q_mix.done("u1").running("u2", host="t", pid=next(j["pid"] for j in t.worker.running.values() if j["name"] == "u2"))
        w.advance(10)
        self.assertEqual(w.tick(t, queues=qs, first=False), ["u3"])

        t.worker.running.clear()
        q_mix.done("u2", "u3").clear_current()
        w.advance(10)
        w.tick(t, queues=qs, first=False)
        st4 = t.status_dict()
        self.assertFalse(next(q for q in st4["queues"] if q["root"] == str(q_mix.root))["empty"])
        self.assertEqual({x["name"] for x in st4["waiting"] if x["dep"] == "failed"}, {"w1", "w2", "w3"})

        q_up.clear_mark("root_fail", "failed")
        w.advance(10)
        w.tick(t, queues=qs, first=False)
        wmap5 = {x["name"]: x for x in t.status_dict()["waiting"] if x["root"] == str(q_mix.root)}
        self.assertEqual({k: v["dep"] for k, v in wmap5.items()}, {"w1": "wait", "w2": "wait"})

    def test_parallel_skips_normal_wait_and_serial_never_skips(self):
        w = World(self)
        t = w.host("t").shared().gpus(1, total_mb=40000)
        q_up = w.queue("pa", "up", ["root_fail|true   # gpus=0 est_min=1", "live_up|true   # gpus=0 est_min=30"], on=t).failed("root_fail")
        q_mix = w.queue("pa", "mix", ["# labmon: par=2", "d1|true   # gpus=0 est_min=10 after=root_fail", "w_ok|true   # gpus=0 est_min=10 after=live_up", "u1|true   # gpus=0 est_min=10", "u2|true   # gpus=0 est_min=10"], on=t)
        q_ser = w.queue("pa", "serial", ["sd1|true   # gpus=0 est_min=10 after=root_fail", "su1|true   # gpus=0 est_min=10"], on=t)
        q_any = w.queue("pa", "any_par", ["# labmon: par=2", "b_any|true   # gpus=0 est_min=10 afterany=root_fail", "c_ok|true   # gpus=0 est_min=10 after=b_any", "u_after|true   # gpus=0 est_min=10"], on=t)
        launched = w.tick(t, queues=[q_up, q_mix, q_ser, q_any])
        self.assertEqual(sorted(launched), ["b_any", "live_up", "u1", "u2", "u_after"])
        st = t.status_dict()
        wmap = {x["name"]: x["dep"] for x in st["waiting"]}
        self.assertEqual({k: wmap[k] for k in ("d1", "w_ok", "sd1", "c_ok")}, {"d1": "failed", "w_ok": "wait", "sd1": "failed", "c_ok": "wait"})
        serial_ln = next(ln for ln in st["plan"]["lanes"] if ln.get("root") == str(q_ser.root))
        self.assertEqual(serial_ln["jobs"], [])
        self.assertIn("sd1", serial_ln["stuck"] or "")

    def test_missing_grace_period_transition_and_plan_recompute(self):
        w = World(self)
        t = w.host("t").shared().gpus(1, total_mb=40000)
        q = w.queue("pa", "miss", ["# labmon: par=2", "m1|true   # gpus=0 est_min=10 after=ghost_x", "m2|true   # gpus=0 est_min=10 after=m1", "u1|true   # gpus=0 est_min=10", "u2|true   # gpus=0 est_min=10"], on=t)
        self.assertCountEqual(w.tick(t, queues=[q]), ["u1", "u2"])
        st1 = t.status_dict()
        self.assertEqual({x["name"]: x["dep"] for x in st1["waiting"]}, {"m1": "wait", "m2": "wait"})
        self.assertCountEqual([j["name"] for j in st1["plan"]["lanes"][0]["jobs"]], ["u1", "u2"])

        w.advance(t.m.DEP_MISS_S - 5)
        self.assertEqual(w.tick(t, queues=[q], first=False), [])
        w.advance(6)
        self.assertEqual(w.tick(t, queues=[q], first=False), [])
        st2 = t.status_dict()
        self.assertEqual({x["name"]: x["dep"] for x in st2["waiting"]}, {"m1": "missing", "m2": "missing"})
        self.assertEqual([j["name"] for j in st2["plan"]["lanes"][0]["jobs"]], ["u1", "u2"])

    def test_intrinsic_cycle_skips_and_reverse_chain_runs(self):
        w = World(self)
        t = w.host("t").shared().gpus(1, total_mb=40000)
        qs = [
            w.queue("pa", "up", ["root_fail|true   # gpus=0 est_min=1"], on=t).failed("root_fail"),
            w.queue("pa", "cyc", ["# labmon: par=2", "x|true   # gpus=0 est_min=10 after=y", "y|true   # gpus=0 est_min=10 after=x", "tail|true   # gpus=0 est_min=10 after=x", "u1|true   # gpus=0 est_min=10", "u2|true   # gpus=0 est_min=10"], on=t),
            w.queue("pa", "wlock", ["# labmon: par=2", "a|true   # gpus=0 est_min=10 after=b", "b|true   # gpus=0 est_min=10 after=c", "c|true   # gpus=0 est_min=10"], on=t),
            w.queue("pa", "mix_ok", ["# labmon: par=2", "d1|true   # gpus=0 est_min=10 after=root_fail", "w1|true   # gpus=0 est_min=10 after=u3", "u3|true   # gpus=0 est_min=10"], on=t),
        ]
        launched = w.tick(t, queues=qs)
        self.assertEqual(sorted(launched), ["c", "u1", "u2", "u3"])
        wmap = {x["name"]: x for x in t.status_dict()["waiting"]}
        for nm in ("x", "y", "tail"):
            self.assertEqual(wmap[nm]["dep"], "cycle")
        for nm in ("a", "b"):
            self.assertEqual(wmap[nm]["dep"], "wait")
        self.assertEqual((wmap["d1"]["dep"], wmap["w1"]["dep"]), ("failed", "wait"))

    def test_unknown_duration_skips_waiters_in_simulate_and_backlog(self):
        w = World(self)
        t = w.host("t").shared().gpus(1, total_mb=40000)
        est = {"vram": 0, "src": "", "ram": 1, "ram_src": "", "cpus": 1, "cpu_src": ""}
        spec = lambda nm, cmd: t.worker.job_spec(nm, t.m.hints(cmd), est, 10)  # noqa: E731
        snap = t.worker.snapshot({})
        q_sim = {"key": "q1", "kind": "queue", "project": "pa", "allowed": None, "since": w.now, "par": 2,
                 "jobs": [spec("w1", "true # gpus=0 est_min=10 after=unk_up"), spec("w2", "true # gpus=0 est_min=10 after=unk_up"), spec("u1", "true # gpus=0 est_min=10")]}
        out, stuck = t.m.simulate(w.now, snap, [q_sim], set(), ends={("pa", "unk_up"): None}, dead=set())
        self.assertEqual([(e["name"], e["t0"]) for e in out], [("u1", w.now)])
        self.assertIn("unk_up", stuck["q1"])

        view = t.m.shared_room(t.m.sim_snapshot(snap, None), [], w.now)
        bout1, bstuck1 = t.m.backlog_sched(w.now, [{"key": "s1", "project": "pa", "par": 2, "since": w.now, "run": [], "hosts": ["t"], "jobs": q_sim["jobs"]}], {"t": view}, ends={("pa", "unk_up"): None}, dead=set())
        self.assertEqual([(e["name"], e["t0"]) for e in bout1], [("u1", w.now)])
        self.assertIn("unk_up", bstuck1["s1"])

        bl_dead = [{"key": "s2", "project": "pa", "par": 2, "since": w.now, "run": [], "hosts": ["t"], "jobs": [
            spec("w1", "true # gpus=0 est_min=10 after=root_fail"), spec("w2", "true # gpus=0 est_min=10 after=w1"),
            spec("u1", "true # gpus=0 est_min=10"), spec("u2", "true # gpus=0 est_min=10"),
        ]}]
        bout2, bstuck2 = t.m.backlog_sched(w.now, bl_dead, {"t": view}, ends={}, dead={("pa", "root_fail")})
        self.assertEqual([e["name"] for e in bout2], ["u1", "u2"])
        self.assertIn("w1", bstuck2["s2"])

    def test_shared_pool_multihost_skip_and_backlog_consistency(self):
        w = World(self)
        t = w.host("t").shared().gpus(1, total_mb=40000)
        o = w.host("o").shared().gpus(1, total_mb=40000)
        t.sched({"pool": "pool", "pool_hosts": ["t", "o"], "claim": [{"pool": "pool", "projects": None}]})
        q = w.queue("pa", "pool_mix", ["# labmon: par=2", "w1|true   # gpus=0 est_min=10 after=root_fail", "w2|true   # gpus=0 est_min=10 after=w1", "u1|true   # gpus=0 est_min=10", "u2|true   # gpus=0 est_min=10"], on=t, pool="pool")
        w.usage(o, [{"project": "pa", "name": "root_fail", "rc": "1", "t0": w.now - 100, "t1": w.now - 50, "ram_peak": 1.0}], sqlite=False, jsonl=True)
        t.worker.reload_hist()
        view_o = t.m.shared_room(t.m.sim_snapshot(t.worker.snapshot({}), None), [], w.now)
        o.write_status(caps=list(t.m.CAPS), shared_pools=["pool"], shared_scope={"pool": None},
                       shared_lists=[{"root": str(q.root), "jobs": q.jobs, "project": "pa", "pool": "pool", "par": 2, "take": True, "next": round(w.now + 600), "fc": False}],
                       shared_room=view_o)
        q.running("u1", host="o", pid=88888, attempt=1)
        self.assertEqual(w.tick(t), ["u2"])
        self.assertEqual({x["name"] for x in t.status_dict()["waiting"] if x["dep"] == "failed"}, {"w1", "w2"})

    def test_fit_deps_detects_transitive_dead_dep_and_fresh_dep_miss(self):
        w = World(self)
        t = w.host("t").shared().gpus(1, total_mb=40000)
        w.queue("pa", "up", ["root_fail|true   # gpus=0"], on=t).failed("root_fail")
        q = w.queue("pa", "q", ["# labmon: par=2", "w1|true   # gpus=0 after=root_fail", "w2|true   # gpus=0 after=w1", "m1|true   # gpus=0 after=ghost_z", "m2|true   # gpus=0 after=m1", "u1|true   # gpus=0"], on=t)
        t.write_status(dep_miss=[["pa", "ghost_z", int(w.now - t.m.DEP_MISS_S - 5)]], todo=[])
        rows = t.m.list_jobs(q.q)
        dw = t.m.fit_deps(t.worker.p, q.q, rows, [{"project": "pa", "name": "root_fail", "rc": "1", "t1": w.now - 60}], w.now)
        blk = {n: dw.dep_block(dict(t.m.job_of(n, c), project="pa", name=n), w.now) for n, c in rows}
        self.assertEqual((blk["w1"][0], blk["w2"][0], blk["m1"][0], blk["m2"][0], blk["u1"]), ("failed", "failed", "missing", "missing", None))
        self.assertIn("上游 root_fail 跑失败了", blk["w2"][1])

    def test_cross_host_deps_board_preserves_deps_any_end_to_end(self):
        w = World(self)
        t = w.host("t").standalone().gpus(1, total_mb=40000)
        ql = w.queue("pa", "local", ["# labmon: par=2", "w_hard_down|true   # gpus=0 est_min=10 after=mid_hard", "w_any_down|true   # gpus=0 est_min=10 after=mid_any", "u_free|true   # gpus=0 est_min=10"], on=t)
        t.worker.queue_durs([ql.q])
        t.worker.list_state([ql.q])
        for ds in t.worker.todo[0]["deps"].values():
            for d in ds:
                self.assertEqual(len(d), 2)
        ext_todo = [{"project": "pa", "root": "/ext/proj", "queue": "q.txt", "jobs": ["mid_any", "mid_hard"],
                     "deps": {"mid_any": [["pa", "root_fail"]], "mid_hard": [["pa", "root_fail"]]},
                     "deps_any": {"mid_any": [["pa", "root_fail"]]}, "gang": {}, "held": None, "par": 2}]
        ov_snap = {"hosts": [
            {"id": "ext1", "online": True, "worker_up": True, "status": {"t": w.now, "caps": list(t.m.CAPS), "todo": ext_todo, "plan": {"t": w.now, "lanes": []}}},
            {"id": "t", "online": True, "worker_up": True, "status": {"t": w.now, "caps": list(t.m.CAPS), "todo": t.worker.todo, "plan": {"t": w.now, "lanes": []}}},
        ]}
        pa_snap = {"lanes": [{"id": "l1", "host": "ext1"}], "jobs": [{"id": "root_fail", "lane": "l1", "status": "failed", "end_ts": w.now - 30}]}
        bd = _board_deps_with_psnap(w, ov_snap, {"ext1": ("local", "ext1"), "t": ("local", "t")}, pa_snap=pa_snap)
        self.assertEqual(next(ln for ln in bd["lanes"] if ln["host"] == "ext1").get("deps_any"), {"mid_any": [["pa", "root_fail"]]})
        with mock.patch("labmon.overview._host_allowed_projects", lambda h: None):
            payload = O._deps_board_payload(t.cfg, bd, [{"id": "pa", "lanes": []}], w.now, ov_snap)
        self.assertEqual(payload["lanes"][0].get("da"), 1)
        FX.touch_changed(Path(t.worker.p.deps_board), json.dumps(payload))
        self.assertEqual(w.tick(t, queues=[ql]), ["u_free"])
        wmap = {x["name"]: x["dep"] for x in t.status_dict()["waiting"]}
        self.assertEqual((wmap["w_hard_down"], wmap["w_any_down"]), ("failed", "wait"))

    def test_rolling_upgrade_old_worker_unknown_edge_type_conservative(self):
        w = World(self)
        t = w.host("t").shared().gpus(1, total_mb=40000)
        old_h = w.host("old_h").shared()
        ql = w.queue("pa", "local", ["# labmon: par=2", "j_down|true   # gpus=0 est_min=10 after=mid", "u1|true   # gpus=0 est_min=10", "u2|true   # gpus=0 est_min=10"], on=t)
        t.worker.hist = [{"project": "pa", "name": "root_fail", "rc": "1", "t1": w.now - 60}]
        old_todo = [{"project": "pa", "root": "/old/proj", "queue": "jobs/q.txt", "jobs": ["mid"], "deps": {"mid": [["pa", "root_fail"]]}, "gang": {}, "held": None, "par": 2}]
        old_caps = [c for c in t.m.CAPS if c != t.m.DEPS_ANY_CAP]

        old_h.write_status(todo=old_todo, caps=old_caps)
        self.assertCountEqual(w.tick(t, queues=[ql]), ["u1", "u2"])
        self.assertNotIn(("pa", "mid"), t.worker.dead_deps)
        self.assertEqual(next(x["dep"] for x in t.status_dict()["waiting"] if x["name"] == "j_down"), "wait")

        old_h.write_status(todo=old_todo, caps=list(t.m.CAPS))
        self.assertEqual(w.tick(t, queues=[ql], first=False), [])
        self.assertIn(("pa", "j_down"), t.worker.dead_deps)

        ov_old = {"hosts": [
            {"id": "ext_old", "online": True, "worker_up": True, "status": {"t": w.now, "caps": old_caps, "todo": old_todo, "plan": {"t": w.now, "lanes": []}}},
            {"id": "t", "online": True, "worker_up": True, "status": {"t": w.now, "caps": list(t.m.CAPS), "todo": t.worker.todo, "plan": {"t": w.now, "lanes": []}}},
        ]}
        pa_snap = {"lanes": [{"id": "l1", "host": "ext_old"}], "jobs": [{"id": "root_fail", "lane": "l1", "status": "failed", "end_ts": w.now - 30}]}
        bd_old = _board_deps_with_psnap(w, ov_old, {"ext_old": ("local", "ext_old"), "t": ("local", "t")}, pa_snap=pa_snap)
        with mock.patch("labmon.overview._host_allowed_projects", lambda h: None):
            payload_old = O._deps_board_payload({"id": "t", "standalone": True, "data_root": "/t/work", "worker_home": "/t/home"}, bd_old, [{"id": "pa", "lanes": []}], w.now, ov_old)
        self.assertNotIn("da", payload_old["lanes"][0])
        self.assertFalse(WP.parse_deps_board(payload_old, w.now)["lanes"][0]["deps_typed"])
        self.assertEqual(t.m.dead_dep_closure({("pa", "root_fail"): "failed", ("pa", "mid"): "pending", ("pa", "j_down"): "pending"},
                                              [("pa", ["mid"], {"mid": [["pa", "root_fail"]]}, {}, 2, False), ("pa", ["j_down"], {"j_down": [["pa", "mid"]]}, {}, 2, True)]), {})

    def test_real_collect_pipeline_intrinsic_cycle_with_unknown_eta_wait_not_blocked(self):
        w = World(self)
        t = w.host("t").shared().gpus(1, total_mb=40000)
        rows_par = ["# labmon: par=2", "A|true   # gpus=0 est_min=5 after=B", "B|true   # gpus=0 est_min=5 after=A", "W|true   # gpus=0 est_min=5 after=slow_up"]
        rows_wl = ["# labmon: par=2", "a1|true   # gpus=0 est_min=5 after=b1", "b1|true   # gpus=0 est_min=5 after=c1", "c1|true   # gpus=0 est_min=5"]
        qs = [w.queue("pa", "up", ["slow_up|true   # gpus=0"], on=t), w.queue("pa", "par", rows_par, on=t), w.queue("pa", "wlock", rows_wl, on=t)]
        self.assertCountEqual(w.tick(t, queues=qs), ["slow_up", "c1"])
        wv = P.worker_view(t.worker.p.status, 180)
        v_par, ln_par, jobs_par = _parse_lane_from_wv(wv, qs[1].q, "l_par", w.now)
        v_wl, ln_wl, jobs_wl = _parse_lane_from_wv(wv, qs[2].q, "l_wl", w.now)
        self.assertEqual((v_par["win_deadlock"], v_wl["win_deadlock"], ln_par["dep"], ln_par["running_n"]), (False, False, "cycle", 0))
        self.assertIsNone(next(j for j in jobs_par if j["id"] == "W").get("eta_ts"))
        snap_par = {"hosts": [{"id": "t", "label": "t"}], "lanes": [ln_par], "jobs": jobs_par}
        self.assertEqual((W.job_state(snap_par, "A", [])["st"], W.job_state(snap_par, "B", [])["st"], W.job_state(snap_par, "W", [])["st"]), ("blocked", "blocked", "queued"))
        st_c1 = W.job_state({"hosts": [{"id": "t", "label": "t"}], "lanes": [ln_wl], "jobs": jobs_wl}, "c1", [])
        self.assertEqual(st_c1["st"], "running")

        st_old = t.status_dict()
        for item in st_old["waiting"]:
            item.pop("win_deadlock", None)
        old_sf = w.root / "old_worker_status.json"
        write_atomic(old_sf, json.dumps(st_old))
        wv_old = P.worker_view(str(old_sf), 180)
        k_par = os.path.normcase(os.path.normpath(os.path.join(str(qs[1].root), qs[1].jobs)))
        k_wl = os.path.normcase(os.path.normpath(os.path.join(str(qs[2].root), qs[2].jobs)))
        self.assertEqual((wv_old[k_par]["win_deadlock"], wv_old[k_wl]["win_deadlock"]), (False, False))

    def test_waits_job_state_intrinsic_cycle_skip_vs_window_deadlock(self):
        cases = [
            ("intrinsic_cycle", "依赖成环，谁也轮不到：A 等 B，B 等 A", "queued", None),
            ("window_deadlock", "依赖成环：窗口内任务均在等窗口外靠后的任务", "blocked", "并行窗口已死锁"),
        ]
        for label, wait_txt, expect_u1_st, expect_sub in cases:
            with self.subTest(case=label):
                ln = {"id": "p2", "host": "h1", "label": "p2", "par": 2, "dep": "cycle", "waiting": wait_txt, "win_deadlock": label == "window_deadlock", "bad": {"A": "环", "B": "环"}}
                snap = {"hosts": [{"id": "h1", "label": "h1"}], "lanes": [ln], "jobs": [{"id": n, "lane": "p2", "status": "queued"} for n in ("A", "B", "u1")]}
                self.assertEqual(W.job_state(snap, "A", [])["st"], "blocked")
                st_u1 = W.job_state(snap, "u1", [])
                self.assertEqual(st_u1["st"], expect_u1_st)
                if expect_sub:
                    self.assertIn(expect_sub, st_u1["text"])

    def test_shared_list_edit_after_to_afterany_stale_peer_does_not_override(self):
        w = World(self)
        use_pool = os.name != "nt"
        sid = "demo" if use_pool else WP.DOMAIN
        host_id = WP.source_host(sid)
        w1, w2, w3 = w.host("t").shared(), w.host("m2").shared(), w.host("m3").shared()
        sched_cfg = {"claim": [{"pool": sid, "projects": None if use_pool else ["pa"]}], **({"pool": sid} if use_pool else {})}
        w1.sched(sched_cfg)
        w2.sched(sched_cfg)
        q_sh = w.queue("pa", "sh", ["root_fail|true   # gpus=0", "mid|true   # gpus=0 est_min=120 after=root_fail"], on=w1, pool=host_id).failed("root_fail")
        w.queue("pa", "dn", ["# labmon: par=2", "d1|true   # gpus=0 est_min=5 after=mid", "d2|true   # gpus=0 est_min=5 after=mid", "free1|true   # gpus=0 est_min=5"], on=w1)
        w.queue("pa", "priv", ["other_x|true   # gpus=0 after=root_fail"], on=w2)

        w.tick(w2)
        st2_old = w2.status_dict()
        self.assertIn("deps2", st2_old.get("caps") or [])
        st2_old["t"] = w.now - 20
        FX.touch_changed(Path(w2.worker.p.status), json.dumps(st2_old))

        q_sh.rewrite(["root_fail|true   # gpus=0", "mid|true   # gpus=0 est_min=120 afterany=root_fail"])
        w1.overrides([{"id": "dl1", "kind": "deadline", "at": w.now + 1800, "until": w.now + 3600, "t": int(w.now), "why": "临时截止"}])
        l1 = w.tick(w1)
        for nm in ("mid", "d1", "d2"):
            self.assertNotIn(("pa", nm), w1.worker.dead_deps)
        self.assertIn("free1", l1)
        self.assertEqual(w1.worker.dead_deps.get(("pa", "other_x")), ("failed", ("pa", "root_fail"), ("pa", "root_fail")))

        st1_fresh = dict(w1.status_dict(), t=w.now - 1)
        FX.touch_changed(Path(w1.worker.p.status), json.dumps(st1_fresh))
        q_w3 = w.queue("pa", "w3dn", ["# labmon: par=2", "w3a|true   # gpus=0 after=mid", "w3b|true   # gpus=0 after=mid", "w3free|true   # gpus=0"], on=w3, register=False)
        self.assertIn("w3free", w.tick(w3, queues=[q_w3]))
        self.assertNotIn(("pa", "mid"), w3.worker.dead_deps)

        glob = {"t": w.now, "hosts": [
            {"id": "t", "label": "t", "online": True, "worker_up": True, "status": st1_fresh, "caps": {"source": "ssh", "runner": "worker", "home": ["shared", "wh1"]}},
            {"id": "m2", "label": "m2", "online": True, "worker_up": True, "status": st2_old, "caps": {"source": "ssh", "runner": "worker", "home": ["shared", "wh1"]}},
        ]}
        bds = _board_deps_with_psnap(w, glob, {"t": ("shared", "wh1"), "m2": ("shared", "wh1")})
        mid_lns = [ln for ln in bds["lanes"] if "mid" in (ln.get("jobs") or [])]
        self.assertEqual((len(mid_lns), mid_lns[0]["host"]), (1, "t"))
        self.assertIn("mid", mid_lns[0].get("deps_any") or {})

    def test_remote_missing_dep_chain_propagates_to_local_skip(self):
        w = World(self)
        t0 = w.now - 500
        w.set_time(t0)
        w1, w2, w3 = w.host("t").shared(), w.host("m2").shared(), w.host("m3").shared()
        q_m2 = w.queue("pa", "m2q", ["mid|true   # gpus=0 after=typo", "r1|true   # gpus=0 after=r2", "fresh_mid|true   # gpus=0 after=brand_new"], on=w2, register=False)
        q_m3 = w.queue("pa", "m3q", ["r2|true   # gpus=0 after=typo2"], on=w3, register=False)
        q_m1 = w.queue("pa", "m1q", ["# labmon: par=2", "d1|true   # gpus=0 after=mid", "d2|true   # gpus=0 after=mid", "free1|true   # gpus=0"], on=w1, register=False)
        q_2h = w.queue("pa", "m1_2hop", ["# labmon: par=2", "e1|true   # gpus=0 after=r1", "e2|true   # gpus=0 after=r1", "free2|true   # gpus=0"], on=w1, register=False)
        q_fr = w.queue("pa", "m1_fresh", ["# labmon: par=2", "f1|true   # gpus=0 after=fresh_mid", "f2|true   # gpus=0 after=fresh_mid", "free_hold|true   # gpus=0"], on=w1, register=False)

        for h, qs in ((w3, [q_m3]), (w2, [q_m2])):
            w.tick(h, queues=qs)
        self.assertCountEqual(w.tick(w1, queues=[q_m1, q_2h, q_fr]), ["free1", "free2", "free_hold"])
        self.assertEqual(w1.worker.dead_deps, {})
        self.assertTrue({("pa", "typo"), ("pa", "typo2"), ("pa", "brand_new")} <= set(w1.worker.dep_miss))

        w.set_time(t0 + 30)
        q_m3_new = w.queue("pa", "m3_new", ["brand_new|true   # gpus=0 after=r2"], on=w3, register=False)
        for h, qs in ((w3, [q_m3, q_m3_new]), (w2, [q_m2])):
            w.tick(h, queues=qs)
        self.assertEqual(w.tick(w1, queues=[q_m1, q_2h, q_fr]), [])
        self.assertNotIn(("pa", "brand_new"), w1.worker.dep_miss)

        w.set_time(t0 + w1.m.DEP_MISS_S + 15)
        for h, qs in ((w3, [q_m3]), (w2, [q_m2])):
            w.tick(h, queues=qs)
        l1 = w.tick(w1, queues=[q_m1, q_2h])
        self.assertEqual(w1.worker.dead_deps.get(("pa", "d1")), ("missing", ("pa", "mid"), ("pa", "typo")))
        self.assertEqual(w1.worker.dead_deps.get(("pa", "e1")), ("missing", ("pa", "r1"), ("pa", "typo2")))
        self.assertEqual(l1, [])

        w4 = w.host("m4").shared()
        q_off = w.queue("pa", "offq", ["off_mid|true   # gpus=0 after=off_ghost"], on=w4, register=False)
        w.tick(w4, queues=[q_off])
        FX.touch_changed(Path(w4.worker.p.status), json.dumps(dict(w4.status_dict(), t=w.now - (w1.m.STATUS_STALE_S + 60))))
        q_m1_off = w.queue("pa", "m1_off", ["# labmon: par=2", "g1|true   # gpus=0 after=off_mid", "g2|true   # gpus=0 after=off_mid", "free_off|true   # gpus=0"], on=w1, register=False)
        self.assertEqual(w.tick(w1, queues=[q_m1_off]), ["free_off"])
        self.assertNotIn(("pa", "off_ghost"), w1.worker.dep_miss)
        self.assertNotIn(("pa", "off_mid"), w1.worker.dead_deps)


class DeadDepPreReviewRegressionTest(MediumTest):
    """5 项预审阻塞缺陷回归：远端多跳缺失只认同伴、死依赖不被截止遮蔽、容器本地私有清单不合并、共享无拓扑不吞副本、跨盘休眠懒读。"""

    def test_remote_done_or_failed_upstream_never_misjudged_missing(self):
        w = World(self)
        t0 = w.now - 500
        w.set_time(t0)
        w1, w2 = w.host("t").shared(), w.host("m2").shared()
        q_m2a = w.queue("pa", "m2a", ["f0|true   # gpus=0", "r_mid|true   # gpus=0 est_min=600 after=f0"], on=w2, register=False).done("f0")
        q_m2b = w.queue("pa", "m2b", ["f1|true   # gpus=0", "r_any|true   # gpus=0 est_min=600 afterany=f1"], on=w2, register=False).failed("f1")
        q_dn = w.queue("pa", "dn", ["# labmon: par=2", "d1|true   # gpus=0 after=r_mid", "d2|true   # gpus=0 after=r_mid", "free1|true   # gpus=0"], on=w1, register=False)
        q_dn2 = w.queue("pa", "dn2", ["# labmon: par=2", "g1|true   # gpus=0 after=r_any", "g2|true   # gpus=0 after=r_any", "free2|true   # gpus=0"], on=w1, register=False)
        w2.overrides([{"id": "dl2", "kind": "deadline", "at": t0 + 1800, "until": t0 + 3600, "t": int(t0), "why": "临时截止"}])
        for step in (0, 30, w1.m.DEP_MISS_S + 60, 3 * w1.m.DEP_MISS_S):
            w.set_time(t0 + step)
            self.assertEqual(w.tick(w2, queues=[q_m2a, q_m2b], first=(step == 0)), [])
            self.assertCountEqual(w.tick(w1, queues=[q_dn, q_dn2], first=(step == 0)), ["free1", "free2"] if step == 0 else [])
            m2_deps = {n: ds for ln in w2.worker.todo for n, ds in ln["deps"].items()}
            self.assertEqual((m2_deps.get("r_mid"), m2_deps.get("r_any")), ([["pa", "f0"]], [["pa", "f1"]]))
            self.assertNotIn(("pa", "f0"), w1.worker.dep_miss)
            self.assertNotIn(("pa", "f1"), w1.worker.dep_miss)
            for nm in ("r_mid", "r_any", "d1", "d2", "g1", "g2"):
                self.assertNotIn(("pa", nm), w1.worker.dead_deps)
        wmap = {x["name"]: x["dep"] for x in w1.status_dict()["waiting"]}
        self.assertEqual({k: wmap[k] for k in ("d1", "d2", "g1", "g2")}, {k: "wait" for k in ("d1", "d2", "g1", "g2")})

    def test_far_missing_published_only_by_direct_consumer(self):
        w = World(self)
        t0 = w.now - 500
        w.set_time(t0)
        w1, w2 = w.host("t").shared(), w.host("m2").shared()
        q_m2 = w.queue("pa", "m2", ["mid|true   # gpus=0 after=typo"], on=w2, register=False)
        q_dn = w.queue("pa", "dn", ["# labmon: par=2", "d1|true   # gpus=0 after=mid", "d2|true   # gpus=0 after=mid", "free1|true   # gpus=0"], on=w1, register=False)
        launched = []
        for step in (0, w1.m.DEP_MISS_S + 30):
            w.set_time(t0 + step)
            w.tick(w2, queues=[q_m2], first=(step == 0))
            launched.extend(w.tick(w1, queues=[q_dn], first=(step == 0)))
        self.assertEqual(w1.worker.dead_deps.get(("pa", "d1")), ("missing", ("pa", "mid"), ("pa", "typo")))
        self.assertIn("free1", launched)
        self.assertIn(("pa", "typo"), w1.worker.dep_miss)
        self.assertNotIn(["pa", "typo"], [x[:2] for x in w1.status_dict()["dep_miss"]])
        self.assertIn(["pa", "typo"], [x[:2] for x in w2.status_dict()["dep_miss"]])
        q_m2.rewrite(["mid|true   # gpus=0 est_min=600"])
        w.advance(10)
        w.tick(w2, queues=[q_m2], first=False)
        w.tick(w1, queues=[q_dn], first=False)
        self.assertNotIn(("pa", "typo"), w2.worker.dep_miss)
        self.assertNotIn(("pa", "typo"), w1.worker.dep_miss)

    def test_dead_dep_not_masked_by_deadline_real_pipeline(self):
        w = World(self)
        t = w.host("t").shared()
        rows_dead = ["# labmon: par=2", "b1|true   # gpus=0 est_min=5 after=prep_fail", "b2|true   # gpus=0 est_min=5 after=prep_fail", "b3|true   # gpus=0 est_min=120 after=prep_fail"]
        rows_mix = ["# labmon: par=2", "c1|true   # gpus=0 est_min=5 after=prep_fail", "c2|true   # gpus=0 est_min=120 after=prep_fail", "h1|true   # gpus=0 est_min=120"]
        qs = [w.queue("pa", "up", ["prep_fail|true   # gpus=0"], on=t).failed("prep_fail"), w.queue("pa", "alldead", rows_dead, on=t), w.queue("pa", "mix", rows_mix, on=t)]
        t.overrides([{"id": "dl1", "kind": "deadline", "at": w.now + 1800, "until": w.now + 3600, "t": int(w.now), "why": "临时截止"}])
        self.assertEqual(w.tick(t, queues=qs), [])
        wmap = {x["name"]: x for x in t.status_dict()["waiting"]}
        for nm in ("b1", "b2", "b3", "c1", "c2"):
            self.assertEqual((wmap[nm]["dep"], wmap[nm]["held"]), ("failed", None), nm)
        self.assertIn("prep_fail", wmap["b3"]["why"])
        self.assertEqual((wmap["h1"]["dep"], wmap["h1"]["held"]), (None, "deadline"))

        wv = P.worker_view(t.worker.p.status, 180)
        v_d, ln_d, jobs_d = _parse_lane_from_wv(wv, qs[1].q, "l_dead", w.now)
        self.assertEqual((set(v_d["bad"]), bool(v_d.get("active_wait")), bool(P.par_dead_dep_stall(ln_d))), ({"b1", "b2", "b3"}, False, True))
        snap_d = {"hosts": [{"id": "t", "label": "t"}], "lanes": [ln_d], "jobs": jobs_d}
        for nm in ("b1", "b2", "b3"):
            self.assertEqual(W.job_state(snap_d, nm, [])["st"], "blocked", nm)

        v_m, ln_m, jobs_m = _parse_lane_from_wv(wv, qs[2].q, "l_mix", w.now)
        self.assertEqual((set(v_m["bad"]), bool(v_m.get("active_wait")), v_m["held"], v_m["dep"], P.par_dead_dep_stall(ln_m)), ({"c1", "c2"}, True, None, "failed", None))
        snap_m = {"hosts": [{"id": "t", "label": "t"}], "lanes": [ln_m], "jobs": jobs_m}
        self.assertEqual((W.job_state(snap_m, "h1", [])["st"], W.job_state(snap_m, "c2", [])["st"]), ("queued", "blocked"))

    def test_same_path_container_local_lists_not_merged(self):
        w = World(self)
        t, m2 = w.host("t").shared(), w.host("m2").shared()
        loc = FX.mkdtemp(self, prefix="lm_local_")
        q_loc = w.queue("pa", "loc", ["# labmon: par=2", "dd1|true   # gpus=0 after=k2", "dd2|true   # gpus=0 after=k2", "free|true   # gpus=0"], on=t, root=loc / "proj_local", register=False)
        self.assertFalse(t.m.on_shared_disk(str(q_loc.root), None, t.worker.shared_root()))
        w.usage(m2, [{"project": "pa", "name": "fail2", "rc": "1", "t0": w.now - 100, "t1": w.now - 50}], sqlite=False, jsonl=True)
        m2.write_status(todo=[{"project": "pa", "root": str(q_loc.root), "queue": "jobs/q.txt", "jobs": ["k2"], "deps": {"k2": [["pa", "fail2"]]}, "gang": {}, "held": None}], caps=list(t.m.CAPS))
        self.assertEqual(w.tick(t, queues=[q_loc]), ["free"])
        self.assertEqual(t.worker.dead_deps.get(("pa", "dd1")), ("failed", ("pa", "k2"), ("pa", "fail2")))

        st_m1 = {"t": w.now, "caps": list(t.m.CAPS), "plan": {"t": w.now, "lanes": []}, "todo": [
            {"project": "pa", "root": "/workspace/proj_local", "queue": "jobs/q.txt", "jobs": ["a1", "a2"], "deps": {"a2": [["pa", "a1"]]}, "gang": {}, "held": None},
            {"project": "pa", "root": "/srv/data1/proj", "queue": "jobs/q.txt", "jobs": ["s1", "s2"], "deps": {"s2": [["pa", "s1"]]}, "gang": {}, "held": None}]}
        st_m2 = {"t": w.now - 5, "caps": list(t.m.CAPS), "plan": {"t": w.now, "lanes": []}, "todo": [
            {"project": "pa", "root": "/workspace/proj_local", "queue": "jobs/q.txt", "jobs": ["b1", "b2"], "deps": {"b2": [["pa", "b1"]]}, "gang": {}, "held": None},
            {"project": "pa", "root": "/srv/data1/proj", "queue": "jobs/q.txt", "jobs": ["s1", "s2"], "deps": {"s2": [["pa", "s1"]]}, "gang": {}, "held": None}]}
        home = ("shared", "/srv/data1/labmon")
        bds = _board_deps_with_psnap(w, {"t": w.now, "hosts": [{"id": "m1", "online": True, "worker_up": True, "status": st_m1}, {"id": "m2", "online": True, "worker_up": True, "status": st_m2}]}, {"m1": home, "m2": home})
        self.assertEqual(sorted((ln["host"], ln["jobs"], ln["deps"]) for ln in bds["lanes"] if ln["jobs"][0] in ("a1", "b1")), [("m1", ["a1", "a2"], {"a2": [["pa", "a1"]]}), ("m2", ["b1", "b2"], {"b2": [["pa", "b1"]]})])
        self.assertEqual([ln["host"] for ln in bds["lanes"] if ln["jobs"][0] == "s1"], ["m1"])

    def test_shared_list_copy_without_topology_does_not_swallow(self):
        w = World(self)
        m = w._default_worker_mod()
        sh = {"project": "pa", "root": "/srv/data1/proj", "queue": "jobs/q.txt", "shared": "demo", "gang": {}, "held": None}
        st_m1 = {"t": w.now, "caps": list(m.CAPS), "plan": {"t": w.now, "lanes": []}, "todo": [dict(sh, jobs=["j1"], deps={})]}
        st_m2 = {"t": w.now - 5, "caps": list(m.CAPS), "plan": {"t": w.now, "lanes": []}, "todo": [dict(sh, jobs=["y1", "y2"], deps={"y2": [["pa", "y1"]]})]}
        home = ("shared", "/srv/data1/labmon")
        snap = {"t": w.now, "hosts": [{"id": "m1", "online": True, "worker_up": True, "status": st_m1}, {"id": "m2", "online": True, "worker_up": True, "status": st_m2}]}
        bds1 = _board_deps_with_psnap(w, snap, {"m1": home, "m2": home})
        self.assertEqual([(ln["host"], ln["jobs"], ln["deps"]) for ln in bds1["lanes"]], [("m2", ["y1", "y2"], {"y2": [["pa", "y1"]]})])
        st_m1["todo"] = [dict(sh, jobs=["y2"], deps={})]
        bds2 = _board_deps_with_psnap(w, snap, {"m1": home, "m2": home})
        self.assertEqual([(ln["host"], ln["deps"]) for ln in bds2["lanes"]], [("m2", {})])

    def test_cross_disk_lane_lazy_reads_local_sleeping_and_never_times_far_missing(self):
        w = World(self)
        t = w.host("t").shared()
        q_sl = w.queue("ps", "sl", ["s1|true   # gpus=0"], on=t, register=False).done("s1")
        q_dn = w.queue("pa", "dn", ["# labmon: par=2", "d1|true   # gpus=0 after=X", "d2|true   # gpus=0 after=X", "e1|true   # gpus=0 after=Y", "e2|true   # gpus=0 after=Y", "free|true   # gpus=0"], on=t, register=False)
        q_sleep = dict(q_sl.q, sleeping=True, _reg={"_slug": "sl", "root": str(q_sl.root), "jobs": "jobs/q.txt", "project": "ps"})
        far_todo = [{"project": "pa", "root": "/far/proj", "queue": "q.txt", "jobs": ["X", "Y"], "deps": {"X": [["ps", "s1"]], "Y": [["pa", "f9"]]}, "gang": {}, "held": None, "par": 2}]
        snap = {"hosts": [{"id": "far", "online": True, "worker_up": True, "status": {"t": w.now, "caps": list(t.m.CAPS), "todo": far_todo, "plan": {"t": w.now, "lanes": []}}}]}
        bds = _board_deps_with_psnap(w, snap, {"far": ("local", "far")})
        with mock.patch("labmon.overview._host_allowed_projects", lambda h: None):
            payload = O._deps_board_payload({"id": "t", "standalone": True, "data_root": "/t/work", "worker_home": "/t/home"}, bds, [{"id": "pa", "lanes": []}], w.now, snap)
        FX.touch_changed(Path(t.worker.p.deps_board), json.dumps(payload))
        t.worker.sleep_marks = {}
        t.worker.queue_durs([q_dn.q])
        for dt in (0, t.m.DEP_MISS_S + 60):
            t.worker.dep_state([q_dn.q, q_sleep], w.now + dt)
            self.assertIn(q_sleep["key"], t.worker.sleep_marks)
            self.assertEqual(t.worker.dep_idx.get(("ps", "s1")), "done")
            self.assertNotIn(("pa", "f9"), t.worker.dep_miss)
            for nm in ("X", "Y", "d1", "e1"):
                self.assertNotIn(("pa", nm), t.worker.dead_deps, nm)


class DeadDepScalePerfTest(MediumTest):
    """最坏规模（3200 节点与 800 行深链）下严格线性 O(V + E) 性能回归。"""

    def test_worst_case_dead_dep_closure_and_simulate_perf(self):
        w = World(self)
        t = w.host("t").shared().gpus(1, total_mb=80000)
        n_lanes, n_rows = 16, 200
        dep_idx = {("pa", "root_fail"): "failed"}
        lanes = []
        for li in range(n_lanes):
            jobs, dmap, any_map = [], {}, {}
            for ri in range(n_rows):
                nm = f"l{li}_j{ri}"
                jobs.append(nm)
                dep_idx[("pa", nm)] = "pending"
                if ri == 0:
                    dmap[nm] = [["pa", "root_fail"]]
                elif ri < 100:
                    dmap[nm] = [["pa", f"l{li}_j{ri - 1}"]]
                elif ri == 100:
                    dmap[nm] = [["pa", "root_fail"]]
                    any_map[nm] = [["pa", "root_fail"]]
            lanes.append(("pa", jobs, dmap, any_map, 8))

        t0 = time.monotonic()
        dd = t.m.dead_dep_closure(dep_idx, lanes)
        self.assertLess(time.monotonic() - t0, self.perf_limit(3.0))
        self.assertEqual(len(dd), n_lanes * 100)
        self.assertNotIn(("pa", "l0_j100"), dd)

        est = {"vram": 0, "src": "", "ram": 0.5, "ram_src": "", "cpus": 1, "cpu_src": ""}
        jobs_spec = [t.worker.job_spec(f"l0_j{ri}", t.m.hints("true # gpus=0 est_min=5" + (" after=root_fail" if ri == 0 else (f" after=l0_j{ri - 1}" if ri < 100 else ""))), est, 5) for ri in range(150)]
        t1 = time.monotonic()
        out, stuck = t.m.simulate(w.now, t.worker.snapshot({}), [{"key": "q_perf", "kind": "queue", "project": "pa", "allowed": None, "since": w.now, "par": 16, "jobs": jobs_spec}], set(), ends={}, dead={("pa", "root_fail")}, dead_deps=dd)
        self.assertLess(time.monotonic() - t1, self.perf_limit(3.0))
        self.assertEqual(len(out), 50)
        self.assertIn("q_perf", stuck)

    def _run_chain_perf(self, w: World, t, qname: str, lines: list[str], *, fail_root: bool, dep_kind: str, expect_free: list[str]):
        q = w.queue("pa", qname, lines, on=t, register=False)
        if fail_root:
            q.failed("root_fail")
        t.worker.queue_durs([q.q])
        calls = [0]
        p_mod = t.m.deps._P
        orig_pwb = p_mod.par_window_blocks

        def counted(*a, **kw):
            calls[0] += 1
            return orig_pwb(*a, **kw)

        t0 = time.monotonic()
        with mock.patch.object(p_mod, "par_window_blocks", counted):
            t.worker.dep_state([q.q], w.now)
            _, reqs = t.worker.requests([q.q], True)
            snap = t.worker.snapshot({})
            for r in reqs:
                t.worker.prep(r, w.now, {}, snap=snap)
        self.assertLess(time.monotonic() - t0, self.perf_limit(3.0))
        self.assertEqual((len(reqs), sum(1 for r in reqs if r["dep"] and r["dep"][0] == dep_kind)), (402, 400))
        self.assertEqual([r["name"] for r in reqs if not r["dep"]], expect_free)
        self.assertLessEqual(calls[0], 1)

    def test_real_requests_prep_dead_dep_chain_perf(self):
        w = World(self)
        t = w.host("t").shared().gpus(1, total_mb=80000)
        f_lines = ["# labmon: par=2", "root_fail|true   # gpus=0 est_min=5", "d0|true   # gpus=0 est_min=5 after=root_fail",
                   *[f"d{i}|true   # gpus=0 est_min=5 after=d{i - 1}" for i in range(1, 400)],
                   *[f"u{i}|true   # gpus=0 est_min=5" for i in range(400)]]
        c_lines = ["# labmon: par=2", "cx|true   # gpus=0 est_min=5 after=cy", "cy|true   # gpus=0 est_min=5 after=cx",
                   "c0|true   # gpus=0 est_min=5 after=cx",
                   *[f"c{i}|true   # gpus=0 est_min=5 after=c{i - 1}" for i in range(1, 398)],
                   *[f"v{i}|true   # gpus=0 est_min=5" for i in range(400)]]
        self._run_chain_perf(w, t, "big", f_lines, fail_root=True, dep_kind="failed", expect_free=["u0", "u1"])
        self._run_chain_perf(w, t, "bigc", c_lines, fail_root=False, dep_kind="cycle", expect_free=["v0", "v1"])


if __name__ == "__main__":
    unittest.main()
