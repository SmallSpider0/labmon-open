"""失联主机撤登记的离线闭环。"""
from __future__ import annotations

import contextlib
import io
import json
import shlex
import time
from pathlib import Path
from unittest.mock import patch

from labmon import api, collect as C, config as CF, overview as O, projects as PJ, queuectl as QCTL, serve as S, state as ST, users as U, workerctl as W
from tests.fixtures import fake_status, host_entry, isolated, load_worker, no_host, running_job
from tests.sizes import MediumTest


class OfflineWorkerRmTest(MediumTest):
    REQUIRES = frozenset({"posix", "python"})

    def setUp(self):
        self.d = isolated(self, lan="on", primary=True)
        self.home = self.d / "worker-home"
        self.root = str(self.d / "proj-a")
        self.jobs = "queue_a.txt"
        self.reg = {"project": "proj-a", "root": self.root, "jobs": self.jobs, "added_t": int(time.time()) - 600}
        (self.d / "hosts.toml").write_text("".join(f"""
[[hosts]]
id = "{hid}"
ssh = "demo@{hid}.invalid"
worker_home = "{self.home}"
data_root = "{self.d}"
shared = ["{self.d}"]
{extra}
""" for hid, extra in (
            ("srv-a", 'users = ["user-a"]'),
            ("srv-private", 'member_auto = true\nusers = ["user-b"]'),
            ("srv-denied", 'users = ["user-b"]'),
            ("srv-local", 'standalone = true'),
            ("srv-b", 'users = ["user-a"]'),
        )))
        self.cfg_file = self.d / "monitor.toml"
        self.cfg_file.write_text('id = "proj-a"\n')
        PJ.put_config("proj-a", self.cfg_file.read_text())
        self.board = S.Overview([S.Project("proj-a")])
        self.out = PJ.out_dir("proj-a")
        self.calls = []

    def setup_registration(self):
        self.worker = load_worker({**no_host(self.d), "LABMON_HOME": str(self.home)})
        proj = Path(self.root)
        proj.mkdir()
        for sub in ("results", "logs", "state"):
            (proj / sub).mkdir()
            (proj / sub / "job-a.txt").write_text("保留")
        (proj / self.jobs).write_text("job-a|echo 1\n")
        host_dir = self.home / "hosts" / "srv-a"
        (host_dir / "queues").mkdir(parents=True)
        self.reg_file = host_dir / "queues" / "queue_a.json"
        ST.write_atomic(self.reg_file, json.dumps(self.reg))
        self.status_file = host_dir / "status.json"
        ST.write_atomic(self.status_file, json.dumps(fake_status(host="srv-a", queues=[self.reg], running=[
            running_job("job-a", "proj-a", root=self.root, queue=self.jobs),
        ])))

    def ssh(self, h, cmd):
        self.calls.append(h["id"])
        if h["id"] != "srv-b":
            return 255, "模拟连接失败"
        argv = shlex.split(cmd)
        script = argv.index(str(self.home / "labmon_worker.py"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = self.worker.main(argv[script + 1:])
        return rc, out.getvalue()

    def overview(self, *, online):
        by = {h["id"]: h for h in CF.active_hosts() if h["id"] in {"srv-a", "srv-b"}}
        old = ST.snapshot()
        st = json.loads(self.status_file.read_text()) if online else None
        hosts = [host_entry(h, st if hid == "srv-a" else fake_status(host=hid),
                            err="模拟连接失败" if not online and hid == "srv-a" else None) for hid, h in by.items()]
        got = {hid: (None, None) for hid in by}
        with patch.object(O, "_gather_hosts", return_value=(by, {}, {"ok": True, "since": None}, got)), patch.object(
            O, "_host_entry", side_effect=hosts
        ):
            snap = O.collect(self.board.proj_info(), write_html=False)
        return snap

    def project(self, raw):
        g = ST.snapshot()
        cfg = C.lanes_cfg(CF.load(self.cfg_file), g, self.out / ".labmon", time.time(), apply_scope=False)
        probes = {h["id"]: (raw, None) if raw is not None else (None, "模拟连接失败") for h in cfg["hosts"]}
        snap = C.build(cfg, probes, self.out, glob_snap=g)
        ST.save_json(self.out / "snapshot.json", snap)
        return snap

    def running_probe(self):
        return {"t": time.time(), "queues": {f"proj-a/{self.jobs}": {
            "lock_alive": True, "marks": {}, "jobs": [{"name": "job-a", "cmd": "echo 1", "est_min": 1}],
            "current": [{"name": "job-a", "alive": True, "t0": time.time() - 7200}],
        }}}

    def test_worker_rm_via_authorized_peer(self):
        self.setup_registration()
        status = self.status_file.read_bytes()
        who = U.Ident("user-a", "user", frozenset(), "test", None)
        with patch.object(W, "ssh", side_effect=self.ssh):
            result = api.worker("rm", "srv-a", [self.root, self.jobs], who=who)
            self.assertEqual(result["rc"], 0, result)
            self.assertEqual(self.calls, ["srv-a", "srv-b"])
            self.calls.clear()
            self.assertEqual(W.run_out("rm", "srv-local", [self.root, self.jobs], who=who)[0], 255)
            self.assertEqual(self.calls, ["srv-local"])
        self.assertFalse(self.reg_file.exists())
        self.assertEqual(self.status_file.read_bytes(), status)
        for sub in ("results", "logs", "state"):
            self.assertEqual((Path(self.root) / sub / "job-a.txt").read_text(), "保留")
        self.assertTrue((Path(self.root) / self.jobs).is_file())

    def test_removed_lane_stays_hidden_until_fresh_probe(self):
        self.setup_registration()
        self.overview(online=True)
        probe = self.running_probe()
        self.assertEqual(self.project(probe)["lanes"][0]["running_n"], 1)
        with self.assertRaisesRegex(CF.ConfigError, "job-a 正在跑"):
            S.reg_rm("srv-a", [self.reg], project="proj-a")
        down = self.overview(online=False)
        self.assertTrue(down["regs"][0]["stale"])
        old_lane = self.project(None)["lanes"][0]
        self.assertTrue(old_lane["stale"])
        self.assertTrue(old_lane["overrun"])
        self.assertEqual(old_lane["running_n"], 1)
        self.assertTrue(self.board.proj_info()[0]["lanes"][0]["stale"])
        self.board.wake_moved(down)
        # 即使已经过了短时保护窗口，目标持续失联也不能把旧登记读回来。
        with patch.object(W, "ssh", side_effect=self.ssh), patch.object(QCTL, "now", return_value=time.time() - 2 * C.REG_GONE_S):
            self.assertIn("移除了", S.reg_rm("srv-a", [self.reg], project="proj-a"))
        self.assertEqual(self.project(None)["lanes"], [])
        for _ in range(2):
            snap = self.overview(online=False)
            self.assertEqual(snap["regs"][0]["queues"], [])
            self.assertEqual(snap["projects"][0]["lanes"], [])
            proj = self.project(None)
            self.assertEqual(sum(lane["running_n"] for lane in proj["lanes"]), 0)
            self.assertIsNone(proj["all_done_ts"])
            self.assertFalse(any(j.get("overrun_min") for j in proj["jobs"]))
        self.assertEqual(self.board.wake_moved(snap), ["proj-a"])
        self.overview(online=True)  # 恢复连接时 worker 尚未重写旧登记。
        self.assertEqual(ST.snapshot()["regs"][0]["queues"], [])
        fresh = self.project(probe)
        self.assertEqual(fresh["lanes"][0]["running_n"], 1)
        self.assertFalse(fresh["lanes"][0]["stale"])
        idle = {"t": time.time(), "queues": {f"proj-a/{self.jobs}": {"jobs": []}}}
        self.assertEqual(self.project(idle)["lanes"], [])
        self.assertEqual(ST.load_json(self.out / ".labmon" / "reg_lanes.json", {}), {})

    def test_reregister_clears_removal(self):
        self.setup_registration()
        self.overview(online=True)
        with patch.object(W, "ssh", side_effect=self.ssh):
            self.assertEqual(W.run_out("rm", "srv-a", [self.root, self.jobs])[0], 0)
        self.assertEqual(self.overview(online=False)["regs"][0]["queues"], [])
        with patch.object(W, "ssh", side_effect=lambda h, cmd: self.ssh({**h, "id": "srv-b"}, cmd)):
            result = api.worker("add", "srv-a", [self.root, self.jobs], project="proj-a")
        self.assertEqual(result["rc"], 0, result)
        self.assertEqual(self.overview(online=False)["regs"][0]["queues"][0]["jobs"], self.jobs)

    def test_explicit_static_lane_remains_visible(self):
        self.setup_registration()
        self.cfg_file.write_text(f'''id = "proj-a"
[[queues]]
id = "proj-a/{self.jobs}"
host = "srv-a"
root = "{self.root}"
jobs = "{self.jobs}"
''')
        self.overview(online=True)
        self.project(self.running_probe())
        self.overview(online=False)
        with patch.object(W, "ssh", side_effect=self.ssh):
            self.assertEqual(W.run_out("rm", "srv-a", [self.root, self.jobs])[0], 0)
        lane, = self.project(None)["lanes"]
        self.assertTrue(lane["stale"])
        self.assertEqual(lane["running_n"], 1)
