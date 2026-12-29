"""共享车道死依赖聚合、并行窗口停摆告警、重试/移除命令拼法与周期去重集成测试。

已迁至 SmallTest / MediumTest + World + subTest 表驱动 + 黄金文件（tests/golden/shared_dep_stall_alerts.json）。
"""
from __future__ import annotations

import json
import os
import shlex
import unittest
from pathlib import Path
from unittest import mock

from labmon import api as A
from labmon import caps as CP
from labmon import collect as C
from labmon import config as CF
from labmon import ephemeral as EP
from labmon import overview as O
from labmon import pool as PO
from labmon import probe as P
from labmon import projects as PJ
from labmon import store as DB
from labmon import waits as W
from labmon.state import save_json, write_atomic
from labmon.worker import ops as WOPS
from labmon.worker import pure as WP
from tests.golden import assert_golden
from tests.scenario import World
from tests.sizes import MediumTest, SmallTest

T0 = 1_760_000_000.0


def _make_queue_dir(
    root: Path,
    lines: list[str],
    *,
    jobs: str = "jobs/q.txt",
    failed: tuple[str, ...] = (),
    done: tuple[str, ...] = (),
    paused: str | None = None,
    mtimes: dict[str, float] | None = None,
) -> Path:
    qfile = root / jobs
    qfile.parent.mkdir(parents=True, exist_ok=True)
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)
    qfile.write_text("\n".join(lines) + "\n", encoding="utf-8")
    qfile.with_suffix(".env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n", encoding="utf-8")
    for name in done:
        p = root / "state" / f"{name}.done"
        p.write_text("", encoding="utf-8")
        if mtimes and f"{name}.done" in mtimes:
            os.utime(p, (mtimes[f"{name}.done"], mtimes[f"{name}.done"]))
    for name in failed:
        p = root / "state" / f"{name}.failed"
        p.write_text("", encoding="utf-8")
        if mtimes and f"{name}.failed" in mtimes:
            os.utime(p, (mtimes[f"{name}.failed"], mtimes[f"{name}.failed"]))
    if paused is not None:
        (root / "state" / "paused").write_text(paused, encoding="utf-8")
    return root


def _member_entry(
    hid: str,
    root: Path | str,
    jobs: str,
    waiting: list[dict],
    *,
    par: int = 2,
    pid: str = "demo",
    project: str = "p1",
    t: float = T0,
) -> dict:
    return {
        "id": hid,
        "label": f"{hid}（A100）",
        "ok": True,
        "worker_up": True,
        "status": {
            "t": t,
            "shared_pools": [pid],
            "shared_scope": {pid: None},
            "shared_lists": [{"root": str(root), "jobs": jobs, "project": project, "pool": pid, "par": par, "fc": True}],
            "waiting": waiting,
            "plan": {"t": t, "lanes": []},
        },
    }


def _build_collect_snap(
    out_dir: Path,
    *,
    hosts_toml: str,
    queues: list[dict],
    probes: dict,
    glob_hosts: list[dict] | None = None,
    t: float = T0,
    project: str = "p1",
    live_hosts: set[str] | None = None,
    returned_hosts: set[str] | None = None,
    extra_hosts: list[dict] | None = None,
    extra_queues: list[dict] | None = None,
) -> dict:
    """走真实上游 config.load + config.with_queues + collect.build 生成项目快照。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    hf = out_dir / "hosts.toml"
    hf.write_text(hosts_toml, encoding="utf-8")
    toml_txt = f'id = "{project}"\ntitle = "测试项目"\ninterval = 60\n'
    with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
        base_cfg = CF.load(out_dir / "monitor.toml", text=toml_txt)
        cfg = CF.with_queues(base_cfg, queues)
        if extra_hosts or extra_queues:
            cfg = dict(cfg, hosts=list(cfg["hosts"]) + list(extra_hosts or []), queues=list(cfg["queues"]) + list(extra_queues or []))
        glob_snap = None if glob_hosts is None else {"t": t, "hosts": glob_hosts}
        with mock.patch.object(C.PO, "claim_view", return_value={"live": set(live_hosts or {"m1"}), "returned": set(returned_hosts or set())}), \
                mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
            return C.build(cfg, probes, out_dir, glob_snap=glob_snap)


def _build_shared_snap(
    root: Path | str,
    wst: dict,
    *,
    out_dir: Path,
    t: float = T0,
    par: int = 2,
    pid: str = "demo",
    project: str = "p1",
    use_pool: bool = True,
    lane_id: str = "pool_lane",
) -> dict:
    """单共享车道快捷封装（兼容 pool:<id> 与同盘域 domain）。"""
    host_id = WP.pool_host_id(pid) if use_pool else WP.DOMAIN
    hosts_toml = (
        '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n'
        '[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh"\n'
        + (f'[pools.{pid}]\nlabel = "算力池 {pid}"\nhosts = ["m1", "m2"]\n' if use_pool else "")
    )
    raw_q = P.queue_gpu_queue({"id": lane_id, "type": "gpu_queue", "root": str(root), "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
    probes = {
        host_id: (None, None),
        "m1": ({"t": t, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {lane_id: raw_q}, "errors": []}, None),
    }
    qdef = {"id": lane_id, "name": "共享队列", "host": host_id, "type": "gpu_queue", "root": str(root), "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": pid, "project": project}
    if not use_pool:
        qdef["reg_home"] = "/shared/wh"
    return _build_collect_snap(out_dir, hosts_toml=hosts_toml, queues=[qdef], probes=probes, glob_hosts=list(wst.values()), t=t, project=project, live_hosts=set(wst))


def _norm_msg(msg: str, roots: dict[str, Path | str]) -> str:
    """将临时根目录替换为稳定占位符，确保黄金文件在 Windows 与 Linux 下逐字节一致。"""
    out = msg
    for token, path in sorted(roots.items(), key=lambda kv: -len(str(kv[1]))):
        p = Path(path)
        for raw in (shlex.quote(str(p)), str(p), shlex.quote(p.as_posix()), p.as_posix()):
            out = out.replace(raw, token)
    return out


class AggregateAndStallUnitTest(SmallTest):
    def test_dead_deps_single_source_and_probe_mirror(self):
        self.assertEqual(WP.DEAD_DEPS, ("cycle", "failed", "missing"))
        self.assertEqual(P.DEAD_DEPS, WP.DEAD_DEPS)
        self.assertIs(C.DEAD_DEPS, WP.DEAD_DEPS)
        self.assertIs(W.DEAD_DEPS, WP.DEAD_DEPS)
        self.assertIs(PO.DEAD_DEPS, WP.DEAD_DEPS)
        cyc_state = A._lane_state({"par": 2, "dep": "cycle", "bad": {"c1": "环", "c2": "环"}, "running_n": 0, "unfinished": 2})
        self.assertIn("2 行因依赖死锁受阻", cyc_state)
        self.assertIn("labmon queue rm --cascade-after --dry-run", cyc_state)
        self.assertNotIn("labmon queue retry", cyc_state)

    def test_aggregate_priority_and_shared_determinism(self):
        items = [
            {"name": "j_norm", "why": "显存不够", "dep": None, "cpu_wait": 660},
            {"name": "j_wait", "why": "等 prep 跑完", "dep": "wait", "cpu_wait": None},
            {"name": "j_miss", "why": "找不到等的 ghost", "dep": "missing", "cpu_wait": 900},
            {"name": "j_fail", "why": "等的 prep 跑失败了", "dep": "failed", "cpu_wait": 720},
        ]
        agg1 = P.aggregate_lane_waiting(items, shared=True)
        self.assertEqual(agg1, P.aggregate_lane_waiting(list(reversed(items)), shared=True))
        self.assertEqual((agg1["dep"], agg1["head"], agg1["wait"], agg1["cpu"]), ("failed", "j_fail", "等的 prep 跑失败了", 900))
        self.assertEqual(agg1["bad"], {"j_miss": "找不到等的 ghost", "j_fail": "等的 prep 跑失败了"})
        self.assertEqual((agg1["held"], agg1["held_t"]), (None, None))

        agg_c = P.aggregate_lane_waiting(items + [
            {"name": "j_cyc", "why": "依赖成环", "dep": "cycle"},
            {"name": "j_wl", "why": "依赖成环：窗口内任务均在等窗口外靠后的任务", "dep": "cycle", "win_deadlock": True},
        ], shared=True)
        self.assertEqual((agg_c["dep"], agg_c["head"], agg_c["win_deadlock"], agg_c["active_wait"]), ("cycle", "j_wl", True, True))

        self.assertFalse(P.aggregate_lane_waiting([
            {"name": "b1", "why": "等的 p0 跑失败了", "dep": "failed"}, {"name": "b2", "why": "等的 p0 跑失败了", "dep": "failed"},
            {"name": "b1", "why": "还没见到 p0", "dep": "wait"}, {"name": "b2", "why": "还没见到 p0", "dep": "wait"},
        ], shared=True)["active_wait"])
        self.assertTrue(P.aggregate_lane_waiting([
            {"name": "b1", "why": "等的 p0 跑失败了", "dep": "failed"}, {"name": "free1", "why": "等 slow_up", "dep": "wait"},
        ], shared=True)["active_wait"])
        agg_n = P.aggregate_lane_waiting([{"name": "z_wait", "why": "等前置", "dep": "wait"}, {"name": "a_vram", "why": "显存不够", "dep": None}], shared=True)
        self.assertEqual((agg_n["dep"], agg_n["head"], agg_n["wait"]), (None, "a_vram", "显存不够"))

    def test_aggregate_shared_isolates_host_held(self):
        cases = [
            ("one_drain", [{"name": "j1", "why": "drain", "dep": None, "held": "drain"}, {"name": "j2", "why": "失败", "dep": "failed", "held": None}], {"drain": 1234}, True, ("failed", "j2", None, None, True)),
            ("all_held", [{"name": "j1", "why": "排空", "dep": None, "held": "drain"}, {"name": "j2", "why": "截止", "dep": None, "held": "deadline"}], {"drain": 1234, "deadline": 5678}, True, (None, "j1", None, None, True)),
            ("mixed_deadline_healthy", [{"name": "b1", "why": "失败", "dep": "failed", "held": None}, {"name": "b2", "why": "失败", "dep": "failed", "held": None}, {"name": "h1", "why": "截止", "dep": None, "held": "deadline"}], {"deadline": 5678}, True, ("failed", "b1", None, None, True)),
            ("only_bad_held", [{"name": "b1", "why": "失败", "dep": "failed", "held": None}, {"name": "b2", "why": "失败", "dep": "failed", "held": None}, {"name": "b1", "why": "drain", "dep": None, "held": "drain"}], {"drain": 1234}, True, ("failed", "b1", None, None, False)),
            ("single_host_held", [{"name": "j1", "why": "排空", "dep": None, "held": "drain"}], {"drain": 1234}, False, (None, "j1", "drain", 1234, True)),
        ]
        for label, items, ovt, shared, expect in cases:
            with self.subTest(case=label):
                agg = P.aggregate_lane_waiting(items, ovt=ovt, shared=shared)
                self.assertEqual((agg["dep"], agg["head"], agg["held"], agg["held_t"], agg["active_wait"]), expect)

    def test_claim_and_pending_names_from_queue(self):
        wk = dict(par=2, dep="failed", bad={"a": "失败"})
        raw = dict(worker=wk, jobs=[dict(name=n) for n in ("a", "a", "b")], marks={"b.verify": T0})
        lane, jobs = C.parse_gpu_queue(raw, T0)
        C.summarize_lane_jobs(lane, jobs)
        self.assertEqual(P.par_dead_dep_stall(lane)["bad_n"], 1)
        raw["current"] = [dict(name="a", pid=0, attempt=1, alive=False)]
        self.assertIsNone(P.par_dead_dep_stall(C.parse_gpu_queue(raw, T0)[0]))
        raw["current"] = []
        raw["marks"] = {"a.done": T0}
        self.assertIsNone(P.par_dead_dep_stall(C.parse_gpu_queue(raw, T0)[0]))

    def test_par_dead_dep_stall_boundaries_and_legacy_compat(self):
        cases = [
            ("par1", {"par": 1, "dep": "failed", "bad": {"a": "x"}, "running_n": 0, "unfinished": 3}, None),
            ("wait_only", {"par": 2, "dep": "wait", "bad": {"a": "x", "b": "x"}, "running_n": 0, "unfinished": 3}, None),
            ("running", {"par": 2, "dep": "failed", "bad": {"a": "x", "b": "x"}, "running_n": 1, "unfinished": 4}, None),
            ("bad_lt_par", {"par": 2, "dep": "failed", "bad": {"a": "x"}, "running_n": 0, "unfinished": 4}, None),
            ("active_failed", {"par": 2, "dep": "failed", "bad": {"a": "x", "b": "y"}, "running_n": 0, "unfinished": 3, "active_wait": True}, None),
            ("active_cycle", {"par": 2, "dep": "cycle", "bad": {"a": "x", "b": "y"}, "running_n": 0, "unfinished": 3, "active_wait": True}, None),
            ("win_deadlock", {"par": 2, "dep": "cycle", "bad": {"a": "x", "b": "y"}, "running_n": 0, "unfinished": 3, "active_wait": True, "win_deadlock": True}, {"dep": "cycle", "par": 2, "bad_n": 2, "behind": 1, "running_n": 0}),
            ("healthy_tail", {"par": 2, "dep": "failed", "bad": {"a": "x", "b": "y"}, "unfinished": 5}, None),
            ("claimed", {"par": 2, "dep": "failed", "bad": {"a": "x"}, "unfinished": 1, "claimed": ["b"]}, None),
            ("last_bad", {"par": 3, "dep": "failed", "bad": {"a": "x"}, "unfinished": 1},
             {"dep": "failed", "par": 3, "bad_n": 1, "behind": 0, "running_n": 0}),
            ("legacy_compat", {"par": 3, "dep": "cycle", "bad": {"a": "x", "b": "y", "c": "z"}}, {"dep": "cycle", "par": 3, "bad_n": 3, "behind": 0, "running_n": 0}),
        ]
        for label, lane, expect in cases:
            with self.subTest(case=label):
                self.assertEqual(P.par_dead_dep_stall(lane), expect)


class SharedDepStallIntegrationTest(MediumTest):
    def _run_wait_check(self, w: World, tag: str, snap: dict, *, wakes: list | None = None, sf: Path | None = None):
        out_dir = w.root / f"wait_{tag}"
        out_dir.mkdir(parents=True, exist_ok=True)
        state_f = sf or (out_dir / "wait_state.json")
        ov_f = out_dir / "overview.json"
        save_json(ov_f, {"wake": list(wakes or [])})
        save_json(out_dir / "snapshot.json", snap)
        cfg = {"id": "p1", "interval": 60, "alerts": {"stale_min": 10}}
        with mock.patch.object(W.PJ, "archived_msg", return_value=None):
            return W.wait_check(cfg, out_dir, state_f, ov_f), state_f

    def test_shared_lane_dep_stall_full_pipeline_and_rewake(self):
        w = World(self, fixed_t=T0)
        root = _make_queue_dir(w.root / "proj", ["# par=2", "prep|echo fail", "b1|echo b1  # after=prep", "b2|echo b2  # after=prep", "free1|echo free1", "free2|echo free2"], failed=("prep",))
        w_m2_drain = [{"root": str(root), "queue": "jobs/q.txt", "name": "b1", "dep": None, "held": "drain", "why": "本机 drain"}]
        snap1 = _build_shared_snap(root, {
            "m1": _member_entry("m1", root, "jobs/q.txt", [{"root": str(root), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep 跑失败了"}, {"root": str(root), "queue": "jobs/q.txt", "name": "free1", "dep": None, "why": "显存不够", "cpu_wait": 720}], par=2, t=T0),
            "m2": _member_entry("m2", root, "jobs/q.txt", w_m2_drain, par=2, t=T0),
        }, out_dir=w.root / "out1", t=T0)
        ln1 = snap1["lanes"][0]
        self.assertEqual((ln1["dep"], ln1["head"], ln1["cpu_wait"], ln1["bad"]), ("failed", "b1", 720, {"b1": "等的 prep 跑失败了"}))
        self.assertEqual((ln1.get("held"), ln1.get("paused")), (None, None))
        self.assertEqual([a["key"] for a in snap1["alerts"] if a["key"].startswith("dep:")], ["dep:pool_lane:b1:failed"])
        self.assertIn("因 CPU 被挡 12 分钟", next(a["msg"] for a in snap1["alerts"] if a["key"].startswith("cpu:")))
        self.assertEqual((W._job_state_core(snap1, "b1", [])["st"], W._job_state_core(snap1, "free1", [])["st"]), ("blocked", "queued"))
        self.assertIn("队首等的任务跑失败了", A._lane_state(ln1))

        snap2 = _build_shared_snap(root, {
            "m2": _member_entry("m2", root, "jobs/q.txt", w_m2_drain, par=2, t=T0),
            "m1": _member_entry("m1", root, "jobs/q.txt", [{"root": str(root), "queue": "jobs/q.txt", "name": "b2", "dep": "failed", "why": "等的 prep 跑失败了"}, {"root": str(root), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep 跑失败了"}], par=2, t=T0),
        }, out_dir=w.root / "out2", t=T0)
        ln2 = snap2["lanes"][0]
        self.assertEqual((ln2["dep"], ln2["head"], ln2["unfinished"], ln2["running_n"], set(ln2["bad"])), ("failed", "b1", 4, 0, {"b1", "b2"}))
        self.assertNotIn("停摆", A._lane_state(ln2))
        self.assertEqual(W._job_state_core(snap2, "free1", [])["st"], "queued")
        for name in ("free1", "free2"):
            (root / "state" / f"{name}.done").touch()
        snap3 = _build_shared_snap(root, {
            "m1": _member_entry("m1", root, "jobs/q.txt", [
                dict(root=str(root), queue="jobs/q.txt", name=n, dep="failed", why="等的 prep 跑失败了") for n in ("b1", "b2")
            ])
        }, out_dir=w.root / "out3")
        self.assertIn("0/2 停摆", A._lane_state(snap3["lanes"][0]))

        w1, sf = self._run_wait_check(w, "rewake", snap1)
        w2, _ = self._run_wait_check(w, "rewake", snap3, sf=sf)
        self.assertIn("dep:pool_lane:b1:failed", w1)
        self.assertIn("dep:pool_lane:b1:stall:failed", w2)

    def test_shared_lane_paused_suppresses_dep_and_cpu(self):
        w = World(self, fixed_t=T0)
        root = _make_queue_dir(w.root / "paused_q", ["# par=2", "b1|echo b1"], paused="人工暂停")
        snap = _build_shared_snap(root, {"m1": _member_entry("m1", root, "jobs/q.txt", [{"root": str(root), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep 跑失败了", "cpu_wait": 900}], par=2, t=T0)}, out_dir=w.root / "out_p", t=T0)
        ln = snap["lanes"][0]
        self.assertEqual((ln["paused"], ln["dep"], ln["head"], ln["bad"], ln["cpu_wait"]), ("人工暂停", None, None, {}, None))
        self.assertFalse(any(a["key"].startswith(("dep:", "cpu:")) for a in snap["alerts"]))

    def test_shared_lane_cycle_stall_dedup_and_behind_count(self):
        w = World(self, fixed_t=T0)
        root = _make_queue_dir(w.root / "cyc_q", ["# par=2", "c1|echo 1  # after=c2", "c2|echo 2  # after=tail1", "tail1|echo 3"])
        snap = _build_shared_snap(root, {"m1": _member_entry("m1", root, "jobs/q.txt", [
            {"root": str(root), "queue": "jobs/q.txt", "name": "c1", "dep": "cycle", "win_deadlock": True, "why": "依赖成环：窗口内任务均在等窗口外靠后的任务（c1 等 c2，c2 等 tail1）"},
            {"root": str(root), "queue": "jobs/q.txt", "name": "c2", "dep": "cycle", "win_deadlock": True, "why": "依赖成环：窗口内任务均在等窗口外靠后的任务（c2 等 tail1）"},
        ], par=2, t=T0)}, out_dir=w.root / "out_c", t=T0)
        self.assertEqual([a["key"] for a in snap["alerts"] if a["key"].startswith("dep:")], ["dep:pool_lane:c1:stall:cycle"])
        cycs, lids = W._lane_cycle_alerts(snap)
        self.assertEqual((lids, len(cycs)), ({"pool_lane"}, 1))
        self.assertIn("0/2 停摆，连带堵死后段 1 行无法放行", next(iter(cycs.values())))
        got, _ = self._run_wait_check(w, "cyc", snap)
        self.assertEqual(list(got.keys()), list(cycs.keys()))
        jst = W._job_state_core(snap, "tail1", [])
        self.assertEqual(jst["st"], "blocked")
        self.assertIn("并行窗口已死锁", jst["blocked_why"])

    def test_single_host_missing_dep_with_healthy_tail(self):
        w = World(self)
        now = w.now
        root = _make_queue_dir(w.root / "miss_q", ["# par=2", "m1|echo 1  # after=ghost", "m2|echo 2  # after=ghost", "ok1|echo 3"])
        st_file = w.root / "status.json"
        write_atomic(st_file, json.dumps({
            "t": now, "queues": [{"root": str(root), "jobs": "jobs/q.txt", "par": 2}],
            "waiting": [{"root": str(root), "queue": "jobs/q.txt", "name": "m1", "dep": "missing", "why": "找不到等的 ghost"},
                        {"root": str(root), "queue": "jobs/q.txt", "name": "m2", "dep": "missing", "why": "找不到等的 ghost"}],
        }))
        wv = P.worker_view(str(st_file), 180)
        k = os.path.normcase(os.path.normpath(os.path.join(str(root), "jobs/q.txt")))
        raw_q = P.queue_gpu_queue({"id": "q1", "type": "gpu_queue", "root": str(root), "jobs": "jobs/q.txt", "logs": "logs", "worker": wv[k], "me": "h1"})
        toml_txt = f'id = "p1"\ntitle = "单机测试"\ninterval = 60\n[[hosts]]\nid = "h1"\nlabel = "h1（A100）"\n[[queues]]\nid = "q1"\nname = "单机并行"\nhost = "h1"\ntype = "gpu_queue"\nroot = "{root.as_posix()}"\njobs = "jobs/q.txt"\nlogs = "logs"\n'
        cfg = CF.load(w.root / "m_single.toml", text=toml_txt)
        with mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
            snap = C.build(cfg, {"h1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"q1": raw_q}, "errors": []}, None)}, w.root / "out_s")
        dep_al = [a for a in snap["alerts"] if a["key"].startswith("dep:")]
        self.assertEqual([a["key"] for a in dep_al], ["dep:q1:m1:missing"])
        self.assertNotIn("停摆", dep_al[0]["msg"])
        self.assertEqual(W._job_state_core(snap, "ok1", [])["st"], "queued")

    def _collect_retry_alert_cases(self, w: World) -> dict[str, dict]:
        """构造 15 种死依赖停摆与重试/移除命令场景表，返回标准化后的 {case: {key, msg}} 供黄金文件比对。"""
        now = w.now
        base_hosts = (
            '[[hosts]]\nid = "h_old"\nlabel = "h_old（旧机）"\nworker_home = "/shared/wh"\nreturned = "2026-12-01 18:00"\nshared = ["/"]\n'
            '[[hosts]]\nid = "h_prep"\nlabel = "h_prep（A100）"\nworker_home = "/shared/wh_prep"\n'
            '[[hosts]]\nid = "h1"\nlabel = "h1（A100）"\nworker_home = "/shared/wh1"\n'
            '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\nshared = ["/"]\n'
            '[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh"\nshared = ["/"]\n'
            '[pools.demo]\nlabel = "算力池 demo"\nhosts = ["m1", "m2"]\n'
        )
        pdir = PJ.root() / "p1"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "monitor.toml").write_text('id = "p1"\ntitle = "命令表测试"\n', encoding="utf-8")
        w.ephemeral("colab-prep", "p1", [{"id": "prep_eph", "status": "failed", "rc": 1, "start_ts": now - 60, "end_ts": now - 10}, {"id": "prep", "status": "failed", "rc": 1, "start_ts": now - 90, "end_ts": now - 30}], instance_id="inst-1", label="Colab-Prep（T4）", ttl_s=3600, phase="grace")
        eph_host = {"id": "colab-prep", "label": "Colab-Prep（T4）", "ephemeral": True, "ssh": None, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""}
        eph_q = {"id": "ephemeral:colab-prep", "name": "Colab-Prep（T4）", "host": "colab-prep", "root": "ephemeral/colab-prep", "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral", "discover": False, "reg": True, "reg_live": True, "hide_done_hours": 24, "read_via": None, "label": ""}
        self.assertFalse(CP.supports(CP.host_caps(eph_host), "job_retry")[0])

        def run_case(tag: str, dn_lines: list[str], dn_wait: list[dict], *, dn_jobs: str = "jobs/q.txt", up_specs: list[tuple] = (), with_eph: bool = False, ret_hosts: set[str] | None = None, dn_first: bool = False, expected_key: str = "dep:dn_l:b1:stall:failed") -> dict:
            cdir = w.root / f"c_{tag}"
            root_dn = _make_queue_dir(cdir / "dn", dn_lines, jobs=dn_jobs)
            roots_map: dict[str, Path | str] = {"<ROOT_DN>": root_dn}
            qdefs, qmap_by_host = [], {"m1": {}, "m2": {}, "h_prep": {}, "h1": {}}
            for idx, (lid, host, jobs_rel, lines, failed, done, mtimes, extra_q) in enumerate(up_specs):
                r_up = _make_queue_dir(cdir / f"up_{idx}", lines, jobs=jobs_rel, failed=failed, done=done, mtimes=mtimes)
                roots_map[f"<ROOT_UP_{idx}>"] = r_up
                probe_host = extra_q.get("read_via") or host
                qmap_by_host[probe_host][lid] = P.queue_gpu_queue({"id": lid, "type": "gpu_queue", "root": str(r_up), "jobs": jobs_rel, "logs": "logs", "readonly": bool(extra_q.get("read_via")), "me": probe_host})
                qdefs.append({"id": lid, "name": lid, "host": host, "type": "gpu_queue", "root": str(r_up), "jobs": jobs_rel, "logs": "logs", "project": "p1", **extra_q})
            raw_dn = P.queue_gpu_queue({"id": "dn_l", "type": "gpu_queue", "root": str(root_dn), "jobs": dn_jobs, "logs": "logs", "readonly": True, "me": "m1"})
            for mh in ("m1", "m2", "h_prep", "h1"):
                qmap_by_host[mh]["dn_l"] = raw_dn
            dn_qdef = {"id": "dn_l", "name": "共享训练", "host": "pool:demo", "type": "gpu_queue", "root": str(root_dn), "jobs": dn_jobs, "logs": "logs", "reg_shared": "demo", "project": "p1"}
            ordered_qs = ([dn_qdef] + qdefs) if dn_first else (qdefs + [dn_qdef])
            probes = {"pool:demo": (None, None), "h_old": (None, None), **{h: ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": qm, "errors": []}, None) for h, qm in qmap_by_host.items()}}
            if with_eph:
                probes["colab-prep"] = EP.as_probe("colab-prep", now)
            wait_items = [{"root": str(root_dn), "queue": dn_jobs, **it} for it in dn_wait]
            snap = _build_collect_snap(cdir / "out", hosts_toml=base_hosts, queues=ordered_qs, probes=probes, glob_hosts=[_member_entry("m1", root_dn, dn_jobs, wait_items, par=2, t=now)], t=now, returned_hosts=ret_hosts, extra_hosts=[eph_host] if with_eph else None, extra_queues=[eph_q] if with_eph else None)
            for ln in snap["lanes"]:
                self.assertNotIn("bad_deps", ln)
            if tag == "push_ephemeral_only":
                jst = W.job_state(snap, "prep_eph", [])
                self.assertEqual(jst["st"], "failed")
                self.assertNotIn("labmon queue retry", jst["text"])
            al = [a for a in snap["alerts"] if a["key"] == expected_key]
            self.assertEqual(len(al), 1, (tag, snap["alerts"]))
            return {"key": al[0]["key"], "msg": _norm_msg(al[0]["msg"], roots_map)}

        out = {
            "cross_lane_failed": run_case("cross", ["# par=2", "b1|echo 1  # after=prep", "b2|echo 2  # after=prep"], [{"name": "b1", "dep": "failed", "why": "等的 prep 跑失败了"}, {"name": "b2", "dep": "failed", "why": "等的 prep 跑失败了"}], dn_jobs="jobs/train.txt", up_specs=[("up_l", "h_prep", "jobs/prepare.txt", ["prep|echo f"], ("prep",), (), None, {})], dn_first=True),
            "cross_project_failed": run_case("xproj", ["# par=2", "b1|echo 1  # after=other_p/ext_prep", "b2|echo 2  # after=other_p/ext_prep"], [{"name": "b1", "dep": "failed", "why": "等的 other_p/ext_prep 跑失败了"}, {"name": "b2", "dep": "failed", "why": "等的 other_p/ext_prep 跑失败了"}]),
            "multi_root_two_jobs": run_case("mroot", ["# par=2", "b1|echo 1  # after=prep1", "b2|echo 2  # after=prep2"], [{"name": "b1", "dep": "failed", "why": "等的 prep1 跑失败了"}, {"name": "b2", "dep": "failed", "why": "等的 prep2 跑失败了"}], up_specs=[("up_a", "h1", "jobs/q.txt", ["prep1|echo 1", "prep2|echo 2", "dup_up|echo d"], ("prep1", "prep2", "dup_up"), (), None, {}), ("up_b", "h1", "jobs/q.txt", ["dup_up|echo d2"], ("dup_up",), (), None, {})]),
            "multi_root_ambiguous_dup": run_case("mdup", ["# par=2", "d1|echo 1  # after=dup_up", "d2|echo 2  # after=dup_up"], [{"name": "d1", "dep": "failed", "why": "等的 dup_up 跑失败了"}, {"name": "d2", "dep": "failed", "why": "等的 dup_up 跑失败了"}], up_specs=[("up_a", "h1", "jobs/q.txt", ["dup_up|echo d1"], ("dup_up",), (), None, {}), ("up_b", "h1", "jobs/q.txt", ["dup_up|echo d2"], ("dup_up",), (), None, {})], expected_key="dep:dn_l:d1:stall:failed"),
            "four_failed_upstreams_skips_done": run_case("four", ["# par=2", "b1|echo 1  # after=prep_ok,prep1,prep2", "b2|echo 2  # after=prep3,prep4"], [{"name": "b1", "dep": "failed", "why": "等的 prep1、prep2 跑失败了"}, {"name": "b2", "dep": "failed", "why": "等的 prep3、prep4 跑失败了"}], up_specs=[("up_l", "m1", "jobs/q.txt", ["prep_ok|echo ok", "prep1|echo 1", "prep2|echo 2", "prep3|echo 3", "prep4|echo 4"], ("prep1", "prep2", "prep3", "prep4"), ("prep_ok",), None, {})]),
            "push_ephemeral_only": run_case("push_ephemeral_only", ["# par=2", "b1|echo 1  # after=prep_eph", "b2|echo 2  # after=prep_eph"], [{"name": "b1", "dep": "failed", "why": "等的 prep_eph 跑失败了"}, {"name": "b2", "dep": "failed", "why": "等的 prep_eph 跑失败了"}], with_eph=True),
            "mixed_worker_and_ephemeral": run_case("mix_eph", ["# par=2", "b1|echo 1  # after=prep_w", "b2|echo 2  # after=prep_eph"], [{"name": "b1", "dep": "failed", "why": "等的 prep_w 跑失败了"}, {"name": "b2", "dep": "failed", "why": "等的 prep_eph 跑失败了"}], up_specs=[("w_l", "m1", "jobs/q.txt", ["prep_w|echo f"], ("prep_w",), (), None, {})], with_eph=True),
            "returned_host_only": run_case("ret_only", ["# par=2", "b1|echo 1  # after=prep", "b2|echo 2  # after=prep"], [{"name": "b1", "dep": "failed", "why": "等的 prep 跑失败了"}, {"name": "b2", "dep": "failed", "why": "等的 prep 跑失败了"}], up_specs=[("old_l", "h_old", "jobs/q.txt", ["prep|echo old"], ("prep",), (), {"prep.failed": now - 600}, {"read_via": "m1"})], ret_hosts={"h_old"}),
            "returned_and_live_host": run_case("ret_live", ["# par=2", "b1|echo 1  # after=prep", "b2|echo 2  # after=prep"], [{"name": "b1", "dep": "failed", "why": "等的 prep 跑失败了"}, {"name": "b2", "dep": "failed", "why": "等的 prep 跑失败了"}], up_specs=[("old_l", "h_old", "jobs/q.txt", ["prep|echo old"], ("prep",), (), {"prep.failed": now - 600}, {"read_via": "m1"}), ("new_l", "m1", "jobs/q.txt", ["prep|echo new"], ("prep",), (), {"prep.failed": now - 300}, {})], ret_hosts={"h_old"}),
            "mixed_cap_ephemeral_newer": run_case("cap_eph", ["# par=2", "b1|echo 1  # after=prep", "b2|echo 2  # after=prep"], [{"name": "b1", "dep": "failed", "why": "等的 prep 跑失败了"}, {"name": "b2", "dep": "failed", "why": "等的 prep 跑失败了"}], up_specs=[("new_l", "m1", "jobs/q.txt", ["prep|echo new"], ("prep",), (), {"prep.failed": now - 300}, {})], with_eph=True),
            "mixed_cap_worker_newer": run_case("cap_w", ["# par=2", "b1|echo 1  # after=prep", "b2|echo 2  # after=prep"], [{"name": "b1", "dep": "failed", "why": "等的 prep 跑失败了"}, {"name": "b2", "dep": "failed", "why": "等的 prep 跑失败了"}], up_specs=[("new_l", "m1", "jobs/q.txt", ["prep|echo new"], ("prep",), (), {"prep.failed": now - 5}, {})], with_eph=True),
            "mixed_failed_and_cross_proj_missing": run_case("mix_fm", ["# par=2", "b1|echo 1  # after=prep_bad", "b2|echo 2  # after=other_p/ghost"], [{"name": "b1", "dep": "failed", "why": "等的 prep_bad 跑失败了"}, {"name": "b2", "dep": "missing", "why": "找不到等的 other_p/ghost"}], up_specs=[("up_l", "m1", "jobs/q.txt", ["prep_bad|echo f"], ("prep_bad",), (), None, {})]),
            "cycle_stall_rm_guidance": run_case("cyc_rm", ["# par=2", "c1|echo 1  # after=c2", "c2|echo 2  # after=c1"], [{"name": "c1", "dep": "cycle", "why": "依赖成环：c1 -> c2 -> c1"}, {"name": "c2", "dep": "cycle", "why": "依赖成环：c2 -> c1 -> c2"}], expected_key="dep:dn_l:c1:stall:cycle"),
        }
        r_same = _make_queue_dir(w.root / "c_same_real", ["# par=2", "prep|echo f", "b1|echo 1  # after=prep", "b2|echo 2  # after=prep"], failed=("prep",))
        s_same = _build_shared_snap(r_same, {"m1": _member_entry("m1", r_same, "jobs/q.txt", [{"root": str(r_same), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep 跑失败了"}, {"root": str(r_same), "queue": "jobs/q.txt", "name": "b2", "dep": "failed", "why": "等的 prep 跑失败了"}], par=2, t=now)}, out_dir=w.root / "out_same_real", t=now)
        al_same = next(a for a in s_same["alerts"] if a["key"] == "dep:pool_lane:b1:stall:failed")
        out["same_lane_failed"] = {"key": al_same["key"], "msg": _norm_msg(al_same["msg"], {"<ROOT_DN>": r_same})}

        r_up = _make_queue_dir(w.root / "sq_up", ["prep_bad|echo f"], failed=("prep_bad",))
        r_s = _make_queue_dir(w.root / "sq_dn", ["# par=2", "b1|echo 1  # after=prep_bad,quiet_fail", "b2|echo 2  # after=other_p/ghost"])
        st_f = w.root / "sq_status.json"
        write_atomic(st_f, json.dumps({"t": now, "queues": [{"root": str(r_s), "jobs": "jobs/q.txt", "par": 2}], "waiting": [{"root": str(r_s), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep_bad、quiet_fail 跑失败了"}, {"root": str(r_s), "queue": "jobs/q.txt", "name": "b2", "dep": "missing", "why": "找不到等的 other_p/ghost"}]}))
        wv = P.worker_view(str(st_f), 180)
        raw_up = P.queue_gpu_queue({"id": "up_s", "type": "gpu_queue", "root": str(r_up), "jobs": "jobs/q.txt", "logs": "logs", "me": "m1"})
        raw_s = P.queue_gpu_queue({"id": "qs", "type": "gpu_queue", "root": str(r_s), "jobs": "jobs/q.txt", "logs": "logs", "worker": wv[os.path.normcase(os.path.normpath(os.path.join(str(r_s), "jobs/q.txt")))], "me": "m1"})
        DB.keep_usage("m1", [{"p": "p1", "n": "quiet_fail", "st": "failed", "t": now - 100, "s": now - 120, "root": str(r_up), "queue": "jobs/old.txt"}], t=now)
        cfg_s = CF.load(w.root / "m_sq.toml", text=f'id = "p1"\ntitle = "单机混合"\ninterval = 60\n[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\n[[queues]]\nid = "up_s"\nname = "上游"\nhost = "m1"\ntype = "gpu_queue"\nroot = "{r_up.as_posix()}"\njobs = "jobs/q.txt"\nlogs = "logs"\n[[queues]]\nid = "qs"\nname = "单机并行"\nhost = "m1"\ntype = "gpu_queue"\nroot = "{r_s.as_posix()}"\njobs = "jobs/q.txt"\nlogs = "logs"\n')
        with mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
            snap_s = C.build(cfg_s, {"m1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"up_s": raw_up, "qs": raw_s}, "errors": []}, None)}, w.root / "out_sq")
        al_s = next(a for a in snap_s["alerts"] if a["key"] == "dep:qs:b1:stall:failed")
        out["single_host_quiet_usage_and_missing"] = {"key": al_s["key"], "msg": _norm_msg(al_s["msg"], {"<ROOT_UP_0>": r_up, "<ROOT_DN>": r_s})}
        return out

    def test_dep_stall_alert_and_retry_cmd_table_golden(self):
        """15 种死依赖停摆告警键、文案与重试/移除命令拼法表统一通过黄金文件比对。"""
        w = World(self)
        actual = self._collect_retry_alert_cases(w)
        assert_golden(self, "shared_dep_stall_alerts.json", actual)

    def _setup_shared_world(self, lines_by_q: dict[str, list[str]], *, pool_qs: set[str], host_qs: dict[str, list[str]] | None = None):
        w = World(self, fixed_t=T0)
        use_pool = os.name != "nt"
        sid = "demo" if use_pool else WP.DOMAIN
        host_id = WP.source_host(sid)
        m1 = w.host("m1").shared(pool=sid if use_pool else None, label="m1（A100）")
        m2 = w.host("m2").shared(pool=sid if use_pool else None, label="m2（A100）")
        sched_cfg = {"claim": [{"pool": sid, "projects": None if use_pool else ["p1"]}], **({"pool": sid} if use_pool else {})}
        m1.sched(sched_cfg)
        m2.sched(sched_cfg)
        qmap = {}
        for qn, lines in lines_by_q.items():
            if qn in pool_qs:
                qmap[qn] = w.queue("p1", qn, lines, on=m1, pool=host_id)
            else:
                owner_h = next((hid for hid, qns in (host_qs or {}).items() if qn in qns), "m1")
                qmap[qn] = w.queue("p1", qn, lines, on=owner_h)
        return w, m1, m2, qmap, use_pool, sid, host_id

    def test_real_multi_host_cycle_wake_dedup_table(self):
        """多主机共享车道死锁（纯环 par=2 与 failed+cycle 混合 par=3）全局与项目 cycle_wake_key 严格一致零二次唤醒。"""
        cases = [
            ("pure_cycle", 2, ["# labmon: par=2", "c1|echo 1  # after=c2", "c2|echo 2  # after=c1", "tail1|echo 3"], (), ("tail1",), {"c1", "c2"}, False),
            ("mixed_failed_cycle", 3, ["# labmon: par=3", "prep|echo fail", "b1|echo 0  # after=prep", "c1|echo 1  # after=c2", "c2|echo 2  # after=c1", "tail1|echo 3"], ("prep",), ("tail1",), {"b1", "c1", "c2"}, True),
        ]
        for label, par, lines, failed, done, expect_bad, is_mix in cases:
            with self.subTest(case=label):
                w, m1, m2, qmap, use_pool, sid, host_id = self._setup_shared_world({"q": lines}, pool_qs={"q"})
                if failed:
                    qmap["q"].failed(*failed)
                if done:
                    qmap["q"].done(*done)
                w.tick(m1, fake_launch=False)
                w.tick(m2, fake_launch=False)
                glob_hosts = [
                    {"id": "m1", "label": "m1（A100）", "ok": True, "worker_up": True, "status": m1.status_dict()},
                    {"id": "m2", "label": "m2（A100）", "ok": True, "worker_up": True, "status": m2.status_dict()},
                ]
                wakes = O._cycle_wakes(glob_hosts)
                self.assertEqual(len(wakes), 1)
                self.assertTrue(wakes[0]["key"].startswith(f"cycle:{host_id}:"), wakes[0]["key"])
                if is_mix:
                    self.assertTrue(wakes[0]["key"].endswith(":c1,c2"), wakes[0]["key"])
                empty_snap = {"generated": T0, "hosts": [{"id": host_id, "label": host_id}], "lanes": [], "jobs": [], "alerts": []}
                first, sf = self._run_wait_check(w, f"dedup_{label}", empty_snap, wakes=wakes)
                self.assertEqual(list(first.keys()), [wakes[0]["key"]])

                snap = _build_shared_snap(qmap["q"].root, {"m1": glob_hosts[0], "m2": glob_hosts[1]}, out_dir=w.root / f"out_{label}", t=T0, par=par, pid=sid, use_pool=use_pool)
                ln = snap["lanes"][0]
                self.assertEqual(set(ln["bad"]), expect_bad)
                if is_mix:
                    self.assertEqual(ln["cycles"], ["c1", "c2"])
                    self.assertEqual(P.par_dead_dep_stall(ln), {"dep": "cycle", "par": 3, "bad_n": 3, "behind": 0, "running_n": 0})
                cycs, _ = W._lane_cycle_alerts(snap)
                self.assertEqual(list(cycs.keys()), [wakes[0]["key"]])
                second, _ = self._run_wait_check(w, f"dedup_{label}", snap, wakes=wakes, sf=sf)
                self.assertNotIn(wakes[0]["key"], second)
                self.assertFalse(any(k.startswith(("cycle:", "dep:")) for k in second), second)

    def test_cycle_stall_rm_guidance_passes_real_op_queue_rm(self):
        """依赖环单删被 409 拒绝；按停摆告警指引调用真实 op_queue_rm --cascade-after --dry-run 可预览并破环保留 tail1。"""
        w, m1, m2, qmap, use_pool, sid, host_id = self._setup_shared_world({"cyc": ["# labmon: par=2", "c1|echo 1  # after=c2", "c2|echo 2  # after=c1", "tail1|echo 3"]}, pool_qs={"cyc"})
        q = qmap["cyc"].done("tail1")
        w.tick(m1, fake_launch=False)
        w.tick(m2, fake_launch=False)
        snap = _build_shared_snap(q.root, {
            "m1": {"id": "m1", "label": "m1（A100）", "ok": True, "worker_up": True, "status": m1.status_dict()},
            "m2": {"id": "m2", "label": "m2（A100）", "ok": True, "worker_up": True, "status": m2.status_dict()},
        }, out_dir=w.root / "out_rm", t=T0, par=2, pid=sid, use_pool=use_pool)
        dep_al = [a for a in snap["alerts"] if a["key"].endswith(":stall:cycle")]
        self.assertEqual(len(dep_al), 1)
        self.assertIn(f"labmon queue rm {host_id} jobs/q.txt --project p1 --root {shlex.quote(str(q.root))} --job c1 --cascade-after --dry-run", dep_al[0]["msg"])
        self.assertIn("多个 --job 指定完整待删依赖闭包", dep_al[0]["msg"])

        rej = WOPS.op_queue_rm({"root": str(q.root), "jobs": "jobs/q.txt", "project": "p1", "names": ["c1"]})
        self.assertEqual((rej.get("ok"), rej.get("code")), (False, 409))
        self.assertIn("禁止漏删下游", rej.get("error", ""))
        prev = WOPS.op_queue_rm({"root": str(q.root), "jobs": "jobs/q.txt", "project": "p1", "names": ["c1"], "cascade_after": True, "dry_run": True})
        self.assertEqual((prev.get("ok"), prev.get("dry_run"), prev.get("removed"), prev.get("cascaded"), prev.get("remaining")), (True, True, ["c1", "c2"], ["c2"], 1))
        self.assertIn("c1|", q.jobs_path.read_text(encoding="utf-8"))
        done = WOPS.op_queue_rm({"root": str(q.root), "jobs": "jobs/q.txt", "project": "p1", "names": ["c1"], "cascade_after": True, "dry_run": False})
        self.assertEqual((done.get("ok"), done.get("removed"), done.get("remaining")), (True, ["c1", "c2"], 1))
        txt = q.jobs_path.read_text(encoding="utf-8")
        self.assertNotIn("c1|", txt)
        self.assertNotIn("c2|", txt)
        self.assertIn("tail1|", txt)

    def test_dep_stall_retry_skips_superseded_failed_upstream_via_job_state_core(self):
        """旧车道 prep_ok.failed 被新车道 prep_ok.done 覆写后，经 _job_state_core 归并只重试 prep_bad，且跳过 missing ghost。"""
        w, m1, m2, qmap, use_pool, sid, host_id = self._setup_shared_world({
            "old_up": ["prep_ok|echo old_fail", "prep_bad|echo bad"],
            "new_up": ["prep_ok|echo new_ok"],
            "dn": ["# labmon: par=2", "b1|echo b1  # after=prep_ok,prep_bad", "b2|echo b2  # after=prep_bad", "free1|echo free"],
        }, pool_qs={"dn"}, host_qs={"m1": ["old_up"], "m2": ["new_up"]})
        q_old = qmap["old_up"].failed("prep_ok", mtime=T0 - 600).failed("prep_bad", mtime=T0 - 300)
        q_new = qmap["new_up"].done("prep_ok", mtime=T0 - 60)
        q_dn = qmap["dn"].done("free1")
        w.usage(m2, [
            {"project": "p1", "name": "prep_ok", "st": "failed", "t": T0 - 600, "s": T0 - 610},
            {"project": "p1", "name": "prep_bad", "st": "failed", "t": T0 - 300, "s": T0 - 310},
            {"project": "p1", "name": "prep_ok", "st": "done", "t": T0 - 60, "s": T0 - 70},
        ], sqlite=False, jsonl=True)
        w.tick(m1, fake_launch=False)
        w.tick(m2, fake_launch=False)
        hosts_toml = '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh"\n' + (f'[pools.{sid}]\nlabel = "算力池 {sid}"\nhosts = ["m1", "m2"]\n' if use_pool else "")
        raw_old = P.queue_gpu_queue({"id": "old_lane", "type": "gpu_queue", "root": str(q_old.root), "jobs": "jobs/q.txt", "logs": "logs", "me": "m1"})
        raw_new = P.queue_gpu_queue({"id": "new_lane", "type": "gpu_queue", "root": str(q_new.root), "jobs": "jobs/q.txt", "logs": "logs", "me": "m2"})
        raw_dn = P.queue_gpu_queue({"id": "dn_lane", "type": "gpu_queue", "root": str(q_dn.root), "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
        dn_q = {"id": "dn_lane", "name": "共享训练", "host": host_id, "type": "gpu_queue", "root": str(q_dn.root), "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": sid, "project": "p1", **({} if use_pool else {"reg_home": "/shared/wh"})}
        qs = [{"id": "old_lane", "name": "旧", "host": "m1", "type": "gpu_queue", "root": str(q_old.root), "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"}, {"id": "new_lane", "name": "新", "host": "m2", "type": "gpu_queue", "root": str(q_new.root), "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"}, dn_q]
        probes = {host_id: (None, None), "m1": ({"t": T0, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"old_lane": raw_old, "dn_lane": raw_dn}, "errors": []}, None), "m2": ({"t": T0, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"new_lane": raw_new, "dn_lane": raw_dn}, "errors": []}, None)}
        glob = [{"id": "m1", "label": "m1（A100）", "ok": True, "worker_up": True, "status": m1.status_dict()}, {"id": "m2", "label": "m2（A100）", "ok": True, "worker_up": True, "status": m2.status_dict()}]
        snap = _build_collect_snap(w.root / "out_sup", hosts_toml=hosts_toml, queues=qs, probes=probes, glob_hosts=glob, t=T0, live_hosts={"m1", "m2"})
        self.assertEqual((W._job_state_core(snap, "prep_ok", [])["st"], W._job_state_core(snap, "prep_bad", [])["st"]), ("done", "failed"))
        dep = next(a for a in snap["alerts"] if a["key"] == "dep:dn_lane:b1:stall:failed")
        self.assertEqual(dep["failed_after"], ["prep_bad"])
        msg = dep["msg"]
        self.assertIn(f"labmon queue retry m1 jobs/q.txt --project p1 --root {shlex.quote(str(q_old.root))} --job prep_bad", msg)
        self.assertNotIn("--job prep_ok", msg)

    def test_wildcard_colon_lane_id_cycle_dedup_in_wait_check(self):
        """含冒号的通配符队列 id（exp:train）发生 cycle 停摆时，wait_check 精确去重为唯一 cycle_wake_key。"""
        w = World(self)
        now = w.now
        root_wc = _make_queue_dir(w.root / "wc_cyc", ["# labmon: par=2", "c1|echo 1  # after=c2", "c2|echo 2  # after=c1"])
        st_file = w.root / "wc_status.json"
        write_atomic(st_file, json.dumps({
            "t": now, "queues": [{"root": str(root_wc), "jobs": "jobs/q.txt", "par": 2}],
            "waiting": [{"root": str(root_wc), "queue": "jobs/q.txt", "name": "c1", "dep": "cycle", "why": "依赖成环：c1 -> c2 -> c1"},
                        {"root": str(root_wc), "queue": "jobs/q.txt", "name": "c2", "dep": "cycle", "why": "依赖成环：c2 -> c1 -> c2"}],
        }))
        wv = P.worker_view(str(st_file), 180)
        raw_wc = P.queue_gpu_queue({"id": "exp:train", "type": "gpu_queue", "root": str(root_wc), "jobs": "jobs/q.txt", "logs": "logs", "worker": wv[os.path.normcase(os.path.normpath(os.path.join(str(root_wc), "jobs/q.txt")))], "me": "h1"})
        cfg = CF.load(w.root / "m_wc.toml", text=f'id = "p1"\ntitle = "通配符"\ninterval = 60\n[[hosts]]\nid = "h1"\nlabel = "h1（A100）"\n[[queues]]\nid = "exp:train"\nname = "通配符车道"\nhost = "h1"\ntype = "gpu_queue"\nroot = "{root_wc.as_posix()}"\njobs = "jobs/q.txt"\nlogs = "logs"\n')
        with mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
            snap = C.build(cfg, {"h1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"exp:train": raw_wc}, "errors": []}, None)}, w.root / "out_wc")
        self.assertEqual(len([a for a in snap["alerts"] if a["key"] == "dep:exp:train:c1:stall:cycle"]), 1)
        cycs, lids = W._lane_cycle_alerts(snap)
        self.assertEqual((lids, len(cycs)), ({"exp:train"}, 1))
        got, _ = self._run_wait_check(w, "wc", snap)
        self.assertEqual(list(got.keys()), list(cycs.keys()))
        self.assertNotIn("dep:exp:train:c1:stall:cycle", got)

    def _build_pair_snap(self, w: World, m1, q_up, q_dn, *, use_pool: bool, sid: str, host_id: str, out_sub: str, gen_t: float = T0):
        hosts_toml = '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n' + (f'[pools.{sid}]\nlabel = "算力池 {sid}"\nhosts = ["m1"]\n' if use_pool else "")
        qdefs, qm = [], {}
        if q_up is not None:
            qm["up_lane"] = P.queue_gpu_queue({"id": "up_lane", "type": "gpu_queue", "root": str(q_up.root), "jobs": "jobs/q.txt", "logs": "logs", "me": "m1"})
            qdefs.append({"id": "up_lane", "name": "上游准备", "host": "m1", "type": "gpu_queue", "root": str(q_up.root), "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"})
        for lid, qx in (q_dn if isinstance(q_dn, list) else [("dn_lane", q_dn)]):
            qm[lid] = P.queue_gpu_queue({"id": lid, "type": "gpu_queue", "root": str(qx.root), "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "pool": True, "me": "m1"})
            qdefs.append({"id": lid, "name": lid, "host": host_id, "type": "gpu_queue", "root": str(qx.root), "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": sid, "project": "p1", **({} if use_pool else {"reg_home": "/shared/wh"})})
        probes = {host_id: (None, None), "m1": ({"t": gen_t, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": qm, "errors": []}, None)}
        glob = [{"id": "m1", "label": "m1（A100）", "ok": True, "worker_up": True, "status": m1.status_dict()}]
        snap = _build_collect_snap(w.root / out_sub, hosts_toml=hosts_toml, queues=qdefs, probes=probes, glob_hosts=glob, t=gen_t, live_hosts={"m1"})
        snap["generated"] = gen_t
        return snap

    def test_dead_dep_skip_healthy_running_or_active_wait_vs_all_dead_stall(self):
        """跳过死依赖后健康任务在活跃等待或运行中不判 0/2 停摆，全部完成仅剩死依赖时命中停摆并给出精准 retry。"""
        w, m1, _, qmap, use_pool, sid, host_id = self._setup_shared_world({
            "up": ["prep_fail|true   # gpus=0", "slow_up|true   # gpus=0"],
            "dn": ["# labmon: par=2", "b1|true   # gpus=0 after=prep_fail", "b2|true   # gpus=0 after=prep_fail", "b3|true   # gpus=0 after=b2", "free1|true   # gpus=0 after=slow_up"],
        }, pool_qs={"dn"}, host_qs={"m1": ["up"]})
        q_up, q_dn = qmap["up"].failed("prep_fail"), qmap["dn"]

        self.assertEqual(w.tick(m1), ["slow_up"])
        snap_w = self._build_pair_snap(w, m1, q_up, q_dn, use_pool=use_pool, sid=sid, host_id=host_id, out_sub="p_wait")
        ln_w = next(x for x in snap_w["lanes"] if x["id"] == "dn_lane")
        self.assertEqual((bool(ln_w.get("active_wait")), ln_w["running_n"], set(ln_w["bad"]), P.par_dead_dep_stall(ln_w)), (True, 0, {"b1", "b2", "b3"}, None))
        self.assertEqual([a["key"] for a in snap_w["alerts"] if a["key"].startswith("dep:")], ["dep:dn_lane:b1:failed"])
        self.assertNotIn("0/2 停摆", A._lane_state(ln_w))
        self.assertEqual((W._job_state_core(snap_w, "free1", [])["st"], W._job_state_core(snap_w, "b3", [])["st"]), ("queued", "blocked"))

        q_up.done("slow_up").clear_current()
        m1.worker.running.clear()
        self.assertIn("free1", w.tick(m1))
        snap_r = self._build_pair_snap(w, m1, q_up, q_dn, use_pool=use_pool, sid=sid, host_id=host_id, out_sub="p_run")
        ln_r = next(x for x in snap_r["lanes"] if x["id"] == "dn_lane")
        self.assertEqual((ln_r["running_n"], P.par_dead_dep_stall(ln_r), W._job_state_core(snap_r, "free1", [])["st"]), (1, None, "running"))

        q_dn.clear_current().done("free1")
        m1.worker.running.clear()
        w.tick(m1)
        snap_s = self._build_pair_snap(w, m1, q_up, q_dn, use_pool=use_pool, sid=sid, host_id=host_id, out_sub="p_stall")
        ln_s = next(x for x in snap_s["lanes"] if x["id"] == "dn_lane")
        self.assertFalse(ln_s.get("active_wait"))
        self.assertEqual(P.par_dead_dep_stall(ln_s), {"dep": "failed", "par": 2, "bad_n": 3, "behind": 0, "running_n": 0})
        msg = next(a["msg"] for a in snap_s["alerts"] if a["key"] == "dep:dn_lane:b1:stall:failed")
        self.assertIn(f"labmon queue retry m1 jobs/q.txt --project p1 --root {shlex.quote(str(q_up.root))} --job prep_fail", msg)

    def test_shared_pool_intrinsic_cycle_and_reverse_chain(self):
        """共享车道固有环+健康等待不误报 0/2 停摆，反向链从末尾启动，仅固有环产生 cycle_wake_key。"""
        w, m1, _, qmap, use_pool, sid, host_id = self._setup_shared_world({
            "up": ["slow_up|true   # gpus=0"],
            "cyc": ["# labmon: par=2", "A|true   # gpus=0 after=B", "B|true   # gpus=0 after=A", "W|true   # gpus=0 after=slow_up"],
            "wl": ["# labmon: par=2", "a1|true   # gpus=0 after=b1", "b1|true   # gpus=0 after=c1", "c1|true   # gpus=0"],
        }, pool_qs={"cyc", "wl"}, host_qs={"m1": ["up"]})
        self.assertCountEqual(w.tick(m1), ["slow_up", "c1"])
        snap = self._build_pair_snap(w, m1, None, [("cyc_lane", qmap["cyc"]), ("wl_lane", qmap["wl"])], use_pool=use_pool, sid=sid, host_id=host_id, out_sub="out_cvw")
        ln_c = next(x for x in snap["lanes"] if x["id"] == "cyc_lane")
        ln_w = next(x for x in snap["lanes"] if x["id"] == "wl_lane")
        self.assertEqual((bool(ln_c.get("win_deadlock")), bool(ln_c.get("active_wait")), P.par_dead_dep_stall(ln_c)), (False, True, None))
        self.assertEqual((W._job_state_core(snap, "W", [])["st"], W._job_state_core(snap, "A", [])["st"]), ("queued", "blocked"))
        self.assertFalse(ln_w.get("win_deadlock"))
        self.assertIsNone(P.par_dead_dep_stall(ln_w))
        self.assertEqual(W._job_state_core(snap, "c1", [])["st"], "running")
        self.assertFalse(any(a["key"].startswith("dep:wl_lane:") for a in snap["alerts"]))
        glob_hosts = [{"id": "m1", "label": "m1（A100）", "ok": True, "worker_up": True, "status": m1.status_dict()}]
        self.assertEqual({x["key"] for x in O._cycle_wakes(glob_hosts)}, set(W._lane_cycle_alerts(snap)[0].keys()))

    def test_shared_pool_deadline_held_healthy_job_not_stalled_or_jobwatch_blocked(self):
        """跳过死依赖后健康任务被单机 deadline 暂缓：不误报 0/2 停摆、JobWatch 绝不终结、清除 deadline 立即放行。"""
        w, m1, _, qmap, use_pool, sid, host_id = self._setup_shared_world({
            "dn": ["# labmon: par=2", "prep_fail|true   # gpus=0", "b1|true   # gpus=0 est_min=5 after=prep_fail", "b2|true   # gpus=0 est_min=5 after=prep_fail", "h1|true   # gpus=0 est_min=120"],
        }, pool_qs={"dn"})
        q_dn = qmap["dn"].failed("prep_fail")
        m1.overrides([{"id": "dl_tmp", "kind": "deadline", "at": T0 + 1800, "until": T0 + 3600, "t": int(T0), "why": "临时续租截止"}])
        self.assertEqual(w.tick(m1), [])
        by_name = {x["name"]: x for x in (m1.status_dict().get("waiting") or []) if x.get("name")}
        self.assertEqual((by_name["b1"]["dep"], by_name["b2"]["dep"], by_name["h1"]["dep"], by_name["h1"]["held"]), ("failed", "failed", None, "deadline"))

        snap1 = self._build_pair_snap(w, m1, None, q_dn, use_pool=use_pool, sid=sid, host_id=host_id, out_sub="dl_1", gen_t=T0 + 10)
        ln1 = snap1["lanes"][0]
        self.assertEqual((ln1["dep"], ln1["head"], ln1["running_n"], ln1.get("held"), ln1.get("paused"), bool(ln1.get("active_wait")), P.par_dead_dep_stall(ln1)), ("failed", "b1", 0, None, None, True, None))
        self.assertEqual([a["key"] for a in snap1["alerts"] if a["key"].startswith("dep:")], ["dep:dn_lane:b1:failed"])
        self.assertEqual((W._job_state_core(snap1, "h1", [])["st"], W._job_state_core(snap1, "b1", [])["st"]), ("queued", "blocked"))

        jw_out = w.root / "jw_dl"
        jw_out.mkdir(parents=True, exist_ok=True)
        ov_p = w.root / "ov_dl.json"
        save_json(ov_p, {"wake": []})
        jw = W.JobWatch({"id": "p1", "interval": 60, "alerts": {"stale_min": 10}}, jw_out, ["h1"], overview=ov_p)
        jw.t0 = T0
        with mock.patch.object(W.PJ, "archived_msg", return_value=None), mock.patch.object(W.DB, "query_usage", return_value=[]):
            for snap_i in (snap1, self._build_pair_snap(w, m1, None, q_dn, use_pool=use_pool, sid=sid, host_id=host_id, out_sub="dl_2", gen_t=T0 + 20)):
                save_json(jw_out / "snapshot.json", snap_i)
                res = jw.check()
                self.assertEqual((res[("p1", "h1")]["final"], res[("p1", "h1")]["st"]), (False, "queued"))

        m1.overrides([])
        self.assertEqual(w.tick(m1), ["h1"])


if __name__ == "__main__":
    unittest.main()
