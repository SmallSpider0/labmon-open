"""主机探针磁盘缓存清理与代际/新鲜度护栏回归测试（#1505）。"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import isolated  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import fleetops as FO  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import state as ST  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import waits as WT  # noqa: E402
from labmon.state import load_json, save_json, state_dir  # noqa: E402


def _write_proj(pid: str, hid: str, *, root: str = "/data/demo", jobs: str = "jobs/q.txt", interval: int = 120) -> Path:
    pdir = PJ.root() / pid
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "monitor.toml").write_text(
        f'title = "{pid}"\ninterval = {interval}\n'
        f'[[queues]]\nid = "q"\nhost = "{hid}"\nroot = "{root}"\njobs = "{jobs}"\n',
        encoding="utf-8",
    )
    out = PJ.out_dir(pid)
    (out / ".labmon").mkdir(parents=True, exist_ok=True)
    return out


def _stale_queue_probe(ts: float, *, root: str = "/data/demo", jobs: str = "jobs/q.txt", act: float | None = None,
                       job_name: str = "old_todo", pid: int = 4321, done_end: float | None = None) -> dict:
    rows = [{"name": job_name, "cmd": "python train.py"}]
    marks: dict[str, float] = {}
    if done_end is not None:
        rows.append({"name": "old_done", "cmd": "python eval.py"})
        marks["old_done"] = done_end
    return {
        "t": ts,
        "host": "old-container-host",
        "queues": {
            "q": {
                "jobs": rows,
                "marks": marks,
                "log_tail": [],
                "lock_alive": False,
                "lock_pid": pid,
                "current": [],
                "activity": ts if act is None else act,
            }
        },
        "gpu": [],
        "mounts": [],
        "checks": [],
    }


def _empty_probe(ts: float, *, host: str = "new-container-host", qid: str = "q", act: float | None = None) -> dict:
    return {
        "t": ts,
        "host": host,
        "queues": {
            qid: {
                "jobs": [],
                "marks": {},
                "log_tail": [],
                "lock_alive": False,
                "current": [],
                "activity": act,
            }
        },
        "gpu": [],
        "mounts": [],
        "checks": [],
    }


def _write_hosts_toml(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")


class ProbeCacheCleanupTest(SmallTest):
    def setUp(self):
        self.d = isolated(self).resolve()

    def test_clear_multi_project_preserves_stats_and_other_hosts(self):
        now = time.time()
        out1 = _write_proj("p-active", "demo-01")
        out2 = _write_proj("p-arch", "demo-01")
        save_json(PJ.root() / "archived.json", {"archived": {"p-arch": {"at": now - 100}}})
        bad_sd = PJ.root() / "p-bad" / "out" / ".labmon"
        bad_sd.mkdir(parents=True)
        (bad_sd / "state.json").write_text("{bad json", encoding="utf-8")
        lp1 = C._last_probe_path(out1 / ".labmon", "demo-01")
        lp2 = C._last_probe_path(out2 / ".labmon", "demo-01")
        lp_other = C._last_probe_path(out1 / ".labmon", "demo-02")
        save_json(lp1, _stale_queue_probe(now - 3600))
        save_json(lp2, _stale_queue_probe(now - 3600))
        save_json(lp_other, _empty_probe(now - 60))
        save_json(out1 / ".labmon" / "state.json", {
            "auto_group_colors": {"g1": "#112233"},
            "prog_hist": {"cls": [{"s": 10}]},
            "hosts": {
                "demo-01": {
                    "fails": 3, "since": now - 600, "down": "timeout", "last_ok": now - 3600,
                    "work_since": now - 500, "gpu_idle": {"since": now - 400}, "gpu_idle_jobs": {"j": {}},
                    "instance_id": "old-inst", "inst_since": now - 700,
                    "postprocess_jobs": {"j": 1}, "postprocess_exempt": True, "idle_since": now - 300,
                    "custom_stat": 42,
                },
                "demo-02": {"fails": 1, "last_ok": now - 30},
            },
        })
        DB.append_history("p-active", [{"t": now - 120, "host": "demo-01", "ok": True}])
        cleaned = ST.clear_host_probe_cache("demo-01", now=now)
        self.assertGreaterEqual(cleaned, 2)
        self.assertFalse(lp1.exists())
        self.assertFalse(lp2.exists())
        self.assertTrue(lp_other.exists())
        st1 = load_json(out1 / ".labmon" / "state.json", {})
        self.assertEqual(st1["auto_group_colors"], {"g1": "#112233"})
        self.assertEqual(st1["prog_hist"], {"cls": [{"s": 10}]})
        self.assertEqual(st1["hosts"]["demo-01"], {"custom_stat": 42})
        self.assertEqual(st1["hosts"]["demo-02"], {"fails": 1, "last_ok": now - 30})
        self.assertEqual(st1["probe_cleared"]["demo-01"], round(now, 3))
        self.assertEqual(len(DB.read_history("p-active", since=now - 3600)), 1)
        self.assertEqual(ST.clear_host_probe_cache("", now=now), 0)
        self.assertEqual(ST.clear_host_probe_cache("missing-host", now=now), 2)

    def test_concurrent_save_and_state_merge_do_not_resurrect_cleared_host(self):
        now = time.time()
        out = _write_proj("p-race", "demo-01")
        sd = out / ".labmon"
        lp = C._last_probe_path(sd, "demo-01")
        save_json(sd / "state.json", {"hosts": {"demo-01": {"fails": 2, "last_ok": now - 60}}})
        ST.clear_host_probe_cache("demo-01", now=now)
        # 模拟 build 在清理前读到 start_cleared=0，随后尝试写回旧探针与旧 hstate
        C._save_last_probe(sd, lp, "demo-01", _stale_queue_probe(now - 60), 0.0)
        self.assertFalse(lp.exists())
        mem_state = {"hosts": {"demo-01": {"fails": 5, "down": "old err", "last_ok": now - 60}, "demo-02": {"fails": 1}}}
        C._merge_cleared_hosts(mem_state, load_json(sd / "state.json", {}), {"demo-01": 0.0})
        self.assertNotIn("demo-01", mem_state["hosts"])
        self.assertEqual(mem_state["hosts"]["demo-02"], {"fails": 1})
        self.assertEqual(mem_state["probe_cleared"]["demo-01"], round(now, 3))

    def test_load_last_probe_generation_and_freshness_guards(self):
        now = time.time()
        out = _write_proj("p-guard", "demo-01")
        sd = out / ".labmon"
        lp = C._last_probe_path(sd, "demo-01")
        # 1) 超过 24 小时过期：在用拒绝，returned 冻结保留
        save_json(lp, _stale_queue_probe(now - 2 * 86400))
        self.assertIsNone(C._load_last_probe(lp, "demo-01", sd=sd, w_entry=None, boot_rec=None, now=now))
        self.assertIsNotNone(C._load_last_probe(lp, "demo-01", sd=sd, w_entry=None, boot_rec=None, now=now, max_age_s=None))
        # 2) 早于 boot.json 新作业创建时刻或纳管时刻：拒绝；普通 sync 刷新 t 不误杀
        save_json(lp, _stale_queue_probe(now - 600))
        self.assertIsNone(C._load_last_probe(lp, "demo-01", sd=sd, w_entry=None,
                                             boot_rec={"created": CF.fmt_time(now - 120, year=True)}, now=now))
        self.assertIsNone(C._load_last_probe(lp, "demo-01", sd=sd, w_entry=None,
                                             boot_rec={"src": "平台纳管", "t": now - 120}, now=now))
        self.assertIsNotNone(C._load_last_probe(lp, "demo-01", sd=sd, w_entry=None,
                                                boot_rec={"src": "同步", "t": now - 60}, now=now))
        # 3) 早于新鲜 worker 容器启动时刻：拒绝
        w_new = {"status": {"info": {"started": now - 120}}}
        self.assertIsNone(C._load_last_probe(lp, "demo-01", sd=sd, w_entry=w_new, boot_rec=None, now=now))
        # 4) mtime 早于 probe_cleared（即使 p.t 仍在容差内）：拒绝
        save_json(sd / "state.json", {"probe_cleared": {"demo-01": now - 10}})
        save_json(lp, _stale_queue_probe(now - 20))
        os.utime(lp, (now - 20, now - 20))
        self.assertIsNone(C._load_last_probe(lp, "demo-01", sd=sd, w_entry=None, boot_rec=None, now=now))
        # 5) 同代短时波动（清理与启动都在 1 小时前，新探针 3 分钟前）：正常回退
        save_json(sd / "state.json", {"probe_cleared": {"demo-01": now - 3600}})
        save_json(lp, _stale_queue_probe(now - 180))
        os.utime(lp, (now - 5, now - 5))
        self.assertIsNotNone(C._load_last_probe(lp, "demo-01", sd=sd, w_entry={"status": {"info": {"started": now - 3600}}},
                                                boot_rec={"src": "平台纳管", "t": now - 3600}, now=now))


class LifecycleProbeCacheHookTest(SmallTest):
    def setUp(self):
        self.d = isolated(self).resolve()
        self.out = _write_proj("p-life", "demo-01")
        self.lp = C._last_probe_path(self.out / ".labmon", "demo-01")

    def _seed_cache(self, hid: str = "demo-01") -> Path:
        lp = C._last_probe_path(self.out / ".labmon", hid)
        save_json(lp, _stale_queue_probe(time.time() - 3600))
        save_json(self.out / ".labmon" / "state.json", {"hosts": {hid: {"fails": 2, "last_ok": time.time() - 3600}}})
        return lp

    def test_config_lifecycle_hooks_clear_cache(self):
        hf = self.d / "hosts.toml"
        _write_hosts_toml(hf, """
[[hosts]]
id = "demo-01"
ssh = "198.51.100.10"
port = 15151
platform_job = "j-old"
platform_pool = "pool-a"

[fleet]
me = "tester"

[[fleet.servers]]
id = "srv-01"
holder = "bob"
ssh = "198.51.100.11"
port = 15152
pool = "pool-a"
""")
        self._seed_cache("demo-01")
        self.assertTrue(self.lp.exists())
        CF.set_returned("demo-01", "2026-12-01 10:00")
        self.assertFalse(self.lp.exists())
        self._seed_cache("demo-01")
        CF.add_mine_host("demo-01", "j-new", "198.51.100.10", 15151, "pool-a", holder="tester")
        self.assertFalse(self.lp.exists())
        lp_srv = self._seed_cache("srv-01")
        CF.remove_fleet_server("srv-01")
        self.assertFalse(lp_srv.exists())
        self._seed_cache("srv-01")
        CF.add_fleet_server("srv-01", "alice", "198.51.100.11", 15152, "pool-a")
        self.assertFalse(lp_srv.exists())
        lp_ext = self._seed_cache("ext-01")
        CF.add_host({"id": "ext-01", "ssh": "198.51.100.12", "port": 22}, "add ext")
        self.assertFalse(lp_ext.exists())
        self._seed_cache("ext-01")
        CF.remove_host("ext-01", "rm ext")
        self.assertFalse(lp_ext.exists())

    def test_fleetops_hooks_clear_cache_even_with_stubbed_host_edits(self):
        now = time.time()
        self._seed_cache("demo-01")
        FO._forget_id("demo-01")
        self.assertFalse(self.lp.exists())
        self._seed_cache("demo-01")
        FO._mark_off({"return_mine": lambda _sid: None}, {"id": "demo-01", "holder": "tester", "job": "j", "pool": "p", "mine": True}, None, now)
        self.assertFalse(self.lp.exists())
        self._seed_cache("demo-01")
        stub_hosts = {"holder": lambda *a: None, "add": lambda *a: None, "remove": lambda *a: None, "add_mine": lambda *a: "demo-01"}
        cli = mock.Mock()
        cli.roles.return_value = [{"ipAddress": "10.0.0.1", "ports": [{"containerPort": 22, "hostPort": 15151}]}]
        plan = {"pool": "p", "job": "j-new", "port": 15151, "nodes": ["198.51.100.10"], "c": {"image": "img"}}
        with mock.patch.object(FO.FB, "ext_host", return_value="198.51.100.10"), \
                mock.patch.object(FO.FB, "summary", return_value={"image": "img", "spec": "s", "gpus": 1}), \
                mock.patch.object(FO.FG, "refresh_source_job_id"):
            FO._adopt(cli, {"servers": []}, "open", None, [], plan, {"id": "new-jid", "createTime": CF.fmt_time(now, year=True)}, "tester", stub_hosts, now, True)
        self.assertFalse(self.lp.exists())
        self._seed_cache("demo-01")
        FO._grab_register_new(
            {"servers": []}, {"holder": "tester"}, {"pool": "p", "job": "j-grab", "c": {}},
            {"id": "grab-jid", "createTime": CF.fmt_time(now, year=True)},
            {"sid": "demo-01", "node": "198.51.100.10", "port": 15151, "detail": {"ports": {"22": "15151"}}},
            stub_hosts, True, now,
        )
        self.assertFalse(self.lp.exists())


class StaleProbeNoFalseAlertTest(MediumTest):
    def setUp(self):
        self.d = isolated(self).resolve()
        self.now = time.time()
        _write_hosts_toml(self.d / "hosts.toml", """
[[hosts]]
id = "demo-01"
ssh = "198.51.100.10"
port = 15151
platform_job = "j-old"
platform_pool = "pool-a"
""")
        self.out = _write_proj("demo-proj", "demo-01")
        # 模拟项目此前挂过 labmon wait，已停止等待但仍在宽限期后
        save_json(WT.state_file(self.out), {"wait_t": self.now - WT.WAIT_ALERT_GRACE_S - 60, "reported": [], "last": {}})
        save_json(state_dir() / "snapshot.json", {"generated": self.now, "hosts": [], "regs": []})

    def test_reuse_id_no_stale_alert_or_false_previous_completion(self):
        lp = C._last_probe_path(self.out / ".labmon", "demo-01")
        save_json(lp, _stale_queue_probe(self.now - 7 * 86400))
        save_json(self.out / ".labmon" / "state.json", {"hosts": {"demo-01": {"fails": 3, "down": "old", "last_ok": self.now - 7 * 86400}}})
        CF.set_returned("demo-01", CF.fmt_time(self.now - 7 * 86400, year=True))
        CF.add_mine_host("demo-01", "j-new", "198.51.100.10", 15151, "pool-a")
        cfg = PJ.load_cfg("demo-proj")
        # 第 1 轮：新机尚无新探针
        with mock.patch.object(C, "run_probe", return_value=(None, "worker 尚未启动")):
            s1 = C.collect(cfg, out_dir=self.out, use_ssh=True, write_html=False)
        self.assertEqual([a["key"] for a in s1["alerts"]], [])
        self.assertTrue(s1["lanes"][0]["missing"])
        # 第 2 轮：新机空队列新鲜探针到达，再过宽限检查
        with mock.patch.object(C, "run_probe", return_value=(_empty_probe(self.now), None)):
            s2 = C.collect(cfg, out_dir=self.out, use_ssh=True, write_html=False)
        self.assertFalse(any(a["key"].startswith(("lock_dead:", "no_work:")) for a in s2["alerts"]))
        self.assertNotIn("pending_no_work", load_json(WT.state_file(self.out), {}))
        C._wait_gone(cfg, s2, self.out, self.now + WT.WAIT_ALERT_GRACE_S + 120)
        self.assertFalse(any("上一批实验于" in (a.get("page") or "") for a in s2["alerts"]))

    def test_guard_blocks_zombie_cache_even_if_cleanup_bypassed(self):
        # 绕过清理函数，磁盘强留 7 天前带待办和最近完工记录的僵尸缓存，但 boot.json 记录今天新纳管
        lp = C._last_probe_path(self.out / ".labmon", "demo-01")
        save_json(lp, _stale_queue_probe(self.now - 7 * 86400, done_end=self.now - 7 * 86400))
        F.edit_state("boot.json", lambda b: b.update({"demo-01": {"src": "平台纳管", "t": self.now - 60, "created": CF.fmt_time(self.now - 120, year=True)}}))
        cfg = PJ.load_cfg("demo-proj")
        with mock.patch.object(C, "run_probe", return_value=(None, "暂未连接")):
            s1 = C.collect(cfg, out_dir=self.out, use_ssh=True, write_html=False)
        self.assertFalse(any(a["key"].startswith(("lock_dead:", "no_work:")) for a in s1["alerts"]))
        self.assertFalse(s1["hosts"][0].get("stale"))
        with mock.patch.object(C, "run_probe", return_value=(_empty_probe(self.now), None)):
            s2 = C.collect(cfg, out_dir=self.out, use_ssh=True, write_html=False)
        self.assertFalse(any(a["key"].startswith("no_work:") for a in s2["alerts"]))
        self.assertNotIn("pending_no_work", load_json(WT.state_file(self.out), {}))

    def test_stale_cache_does_not_trigger_new_no_work_or_break_same_gen_fallback(self):
        # 1) 同代 3 分钟前的缓存（含旧完成任务）短暂失败回退：host 标 stale=True，但离线缓存不触发新的 no_work:
        lp = C._last_probe_path(self.out / ".labmon", "demo-01")
        save_json(lp, {
            "t": self.now - 180,
            "host": "same-gen",
            "queues": {
                "q": {
                    "jobs": [{"name": "j_done", "cmd": "python eval.py"}],
                    "marks": {"j_done": self.now - 300},
                    "log_tail": [],
                    "lock_alive": False,
                    "current": [],
                    "activity": self.now - 300,
                }
            },
            "gpu": [],
            "mounts": [],
            "checks": [],
        })
        cfg = PJ.load_cfg("demo-proj")
        with mock.patch.object(C, "run_probe", return_value=(None, "短暂抖动")):
            snap = C.collect(cfg, out_dir=self.out, use_ssh=True, write_html=False)
        self.assertTrue(snap["hosts"][0]["stale"])
        self.assertEqual(snap["hosts"][0]["last_ok"], self.now - 180)
        self.assertFalse(any(a["key"].startswith("no_work:") for a in snap["alerts"]))
        self.assertNotIn("pending_no_work", load_json(WT.state_file(self.out), {}))


def _sync_gather(items: dict, fn, *_args):
    return {"ok": True, "since": None}, {k: fn(v) for k, v in items.items()}


class ProbeCacheRaceRegressionTest(SmallTest):
    def setUp(self):
        self.d = isolated(self).resolve()
        self.now = time.time()
        save_json(state_dir() / "snapshot.json", {"generated": self.now, "hosts": [], "regs": []})

    def test_clear_during_gather_rejects_inflight_probe_and_prevents_resurrection(self):
        _write_hosts_toml(self.d / "hosts.toml", """
[[hosts]]
id = "demo-01"
ssh = "198.51.100.10"
port = 15151
""")
        out = _write_proj("demo-inflight", "demo-01")
        lp = C._last_probe_path(out / ".labmon", "demo-01")
        save_json(lp, _stale_queue_probe(self.now - 300))
        save_json(out / ".labmon" / "state.json", {"hosts": {"demo-01": {"fails": 2, "last_ok": self.now - 300}}})
        cfg = PJ.load_cfg("demo-inflight")

        def _fake_probe(_cfg, _host):
            # 模拟 gather 探测期间发生归还/复用 ID 清理，随后在途旧探针才返回
            ST.clear_host_probe_cache("demo-01", now=self.now)
            return _stale_queue_probe(self.now - 300, pid=4321), None

        with mock.patch.object(C.L, "gather", side_effect=_sync_gather), \
                mock.patch.object(C, "run_probe", side_effect=_fake_probe):
            snap = C.collect(cfg, out_dir=out, use_ssh=True, write_html=False)
        self.assertFalse(lp.exists())
        self.assertFalse(snap["hosts"][0]["ok"])
        self.assertFalse(snap["hosts"][0].get("stale"))
        self.assertIsNone(snap["hosts"][0].get("last_ok"))
        self.assertTrue(snap["lanes"][0]["missing"])
        self.assertFalse(any(a["key"].startswith(("lock_dead:", "no_work:", "host_down:")) for a in snap["alerts"]))
        st = load_json(out / ".labmon" / "state.json", {})
        self.assertEqual(st["probe_cleared"]["demo-01"], round(self.now, 3))
        self.assertNotIn("demo-01", st.get("hosts") or {})

    def test_no_work_key_does_not_regress_when_latest_host_goes_stale(self):
        _write_hosts_toml(self.d / "hosts.toml", """
[[hosts]]
id = "h1"
ssh = "198.51.100.11"
port = 15151

[[hosts]]
id = "h2"
ssh = "198.51.100.12"
port = 15152
""")
        pdir = PJ.root() / "demo-two"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "monitor.toml").write_text(
            'title = "demo-two"\ninterval = 120\n'
            '[[queues]]\nid = "q1"\nhost = "h1"\nroot = "/data/d"\njobs = "jobs/q1.txt"\n'
            '[[queues]]\nid = "q2"\nhost = "h2"\nroot = "/data/d"\njobs = "jobs/q2.txt"\n',
            encoding="utf-8",
        )
        out = PJ.out_dir("demo-two")
        (out / ".labmon").mkdir(parents=True, exist_ok=True)
        save_json(WT.state_file(out), {"wait_t": self.now - 10, "reported": [], "last": {}})
        t1, t2 = round(self.now - 600), round(self.now - 300)

        def _done_probe(qid: str, jname: str, end_ts: float) -> dict:
            return {
                "t": self.now - 10, "host": qid,
                "queues": {qid: {"jobs": [{"name": jname, "cmd": "python e.py"}], "marks": {f"{jname}.done": end_ts},
                                 "log_tail": [], "lock_alive": False, "current": [], "activity": end_ts}},
                "gpu": [], "mounts": [], "checks": [],
            }

        cfg = PJ.load_cfg("demo-two")
        # 第 1 轮：两台主机均新鲜确认完工，产出 no_work:t2
        with mock.patch.object(C.L, "gather", side_effect=_sync_gather), \
                mock.patch.object(C, "run_probe", side_effect=lambda _c, h: (
                    _done_probe("q1", "j1", t1) if h["id"] == "h1" else _done_probe("q2", "j2", t2), None
                )):
            s1 = C.collect(cfg, out_dir=out, use_ssh=True, write_html=False)
        self.assertEqual(s1["no_work_since"], t2)
        self.assertEqual([a["key"] for a in s1["alerts"] if a["key"].startswith("no_work:")], [f"no_work:{t2}"])
        # 第 2 轮：较晚完工的 h2 短暂失联并回退同代缓存，no_work key 须保持 t2 不回退为 t1
        with mock.patch.object(C.L, "gather", side_effect=_sync_gather), \
                mock.patch.object(C, "run_probe", side_effect=lambda _c, h: (
                    (_done_probe("q1", "j1", t1), None) if h["id"] == "h1" else (None, "短暂抖动")
                )):
            s2 = C.collect(cfg, out_dir=out, use_ssh=True, write_html=False)
        h_map = {h["id"]: h for h in s2["hosts"]}
        self.assertTrue(h_map["h2"]["stale"])
        self.assertEqual(s2["no_work_since"], t2)
        self.assertEqual([a["key"] for a in s2["alerts"] if a["key"].startswith("no_work:")], [f"no_work:{t2}"])
        self.assertEqual(load_json(WT.state_file(out), {})["pending_no_work"]["key"], f"no_work:{t2}")
