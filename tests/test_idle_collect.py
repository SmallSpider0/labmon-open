"""空闲采集仍逐轮核验现场。只对整轮成本计数，不用耗时作断言。"""
from __future__ import annotations

import base64
import json
import threading
from concurrent.futures import CancelledError, ThreadPoolExecutor
from types import SimpleNamespace
from unittest import mock

from labmon import _probe_sample, collect as C, probe, projects as PJ, serve, state as ST, waits as WT
from tests import fixtures
from tests.sizes import MediumTest, SmallTest


class IdleCollectTest(SmallTest):
    def setUp(self):
        self.root = fixtures.isolated(self, primary=True)
        self.clock = fixtures.Clock().install(self)
        ST.write_atomic(self.root / "hosts.toml", ''.join(
            f'[[hosts]]\nid="h{i}"\nssh="192.0.2.{i + 1}"\n' for i in range(8)))
        self.cfg = self.config("demo")
        self.out = PJ.out_dir("demo")
        self.queue = {"jobs": [], "marks": {}, "log_tail": [], "current": [], "lock_alive": False}
        self.sample = {}
        self.glob = {"hosts": [], "regs": []}
        self.enterContext(mock.patch.object(C, "snapshot", side_effect=lambda: self.glob))
        self.enterContext(mock.patch.object(C.L, "gather", side_effect=self.gather))
        self.remote = self.enterContext(mock.patch.object(C.L, "ssh_run", side_effect=self.ssh))
        self.build = self.enterContext(mock.patch.object(C, "build", wraps=C.build))
        self.publish = self.enterContext(mock.patch.object(WT, "publish_snapshot", wraps=WT.publish_snapshot))
        self.writes = self.enterContext(mock.patch.object(ST, "write_atomic", wraps=ST.write_atomic))
        self.reads = self.enterContext(mock.patch.object(C, "load_json", wraps=C.load_json))
        self.samples = []

    def config(self, pid):
        ST.write_atomic(PJ.cfg_file(pid), f'id="{pid}"\ninterval=120\n[[queues]]\nid="q"\n'
                        f'host="h0"\nroot="/demo/{pid}"\njobs="jobs.txt"\n')
        return PJ.load_cfg(pid)

    @staticmethod
    def gather(items, fetch, remote):
        return {"ok": True, "since": None}, {k: fetch(h) for k, h in items.items()}

    def ssh(self, cmd, **kwargs):
        spec = json.loads(kwargs["input"].split("\n", 1)[1])
        result = {"t": self.clock.time(), "host": spec["host"], "gpu_procs": [],
                  "checks": spec["checks"], "queues": {q["id"]: self.queue for q in spec["queues"]}}
        if "reuse_host" not in spec:
            self.samples.append(spec["host"])
            result.update(gpu=[], cgroup={}, loadavg=[], mounts={})
        result.update(self.sample)
        if "mounts" in result:
            result["mounts"] = {k: v for k, v in result["mounts"].items() if k in spec["mounts"]}
        return SimpleNamespace(returncode=0, stdout=json.dumps(result))

    def collect(self, **kwargs):
        return C.collect(self.cfg, write_html=False, **kwargs)

    def test_shared_done_requires_quiet_and_same_registration(self):
        sd = self.root / "cache"
        sd.mkdir()
        self.enterContext(mock.patch.object(probe, "_cache_path", return_value=str(sd / "marks.cache")))
        home = self.cfg["hosts"][0]["worker_home"]
        entry = dict(project="demo", root=str(self.root), jobs="old.txt", added_t=1)
        snap = {"regs": [dict(host=C.DOMAIN, state="active", home=home, queues=[entry])]}
        ST.write_atomic(self.root / "old.txt", "j|true")
        ST.write_atomic(self.root / "old.env", "QUEUE_STATE=marks")
        marks = self.root / "marks"
        marks.mkdir()
        (marks / "j.done").touch()

        def config():
            cfg = C.lanes_cfg(self.cfg, snap, sd, self.clock.time(), apply_scope=False)
            q = next(q for q in cfg["queues"] if q.get("reg"))
            reader = next(h for h in cfg["hosts"] if h["id"] == q["read_via"])
            spec = next(x for x in C.probe_spec(cfg, reader)["queues"] if x["id"] == q["id"])
            return cfg, reader["id"], spec

        cfg, reader, spec = config()
        self.assertTrue(spec["readonly"] and spec["pool"])
        raw = probe.queue_gpu_queue(spec)
        data = {reader: {"queues": {spec["id"]: raw}}}
        C._sync_returned_done(cfg, data, sd, raw["activity"])
        self.assertNotIn("done_sig", config()[2])
        later = raw["activity"] + 3 * 86400
        for patch in ({"current": [{"name": "j"}]}, {"jobs_err": True}, {"lock_pid": 1},
                      {"marks": {"j.done": 1, "j.verify": 2}}, {"marks": {"j.done": 1, "j.failed": 2}},
                      {"jobs": []}, {"marks": {}}):
            data[reader]["queues"][spec["id"]] = dict(raw, **patch)
            C._sync_returned_done(cfg, data, sd, later)
            self.assertNotIn("done_sig", config()[2])
        data[reader]["queues"][spec["id"]] = raw
        C._sync_returned_done(cfg, data, sd, later)
        self.assertTrue(probe.queue_gpu_queue(config()[2])["readonly_done"])
        snap["hosts"] = [{"id": reader, "status": {"starting": [{"root": entry["root"], "queue": entry["jobs"]}]}}]
        self.assertNotIn("done_sig", config()[2])
        snap.pop("hosts")
        entry["added_t"] += 1
        self.assertNotIn("done_sig", config()[2])
        C._sync_returned_done(cfg, data, sd, later)
        self.assertNotIn("done_sig", config()[2])

    def test_many_projects_one_sample_per_host_and_independent_checks(self):
        configs = [self.config(f"p{i}") for i in range(24)]
        for cfg in configs:
            cfg["hosts"][0]["checks"] = [{"id": cfg["id"], "label": "进度", "cmd": "true"}]
            self.queue["log_tail"] = [cfg["id"]]
            snap = C.collect(cfg, write_html=False)
            self.assertEqual(snap["hosts"][0]["checks"][0]["id"], cfg["id"])
            last = C._last_probe_path(PJ.out_dir(cfg["id"]) / ".labmon", "h0")
            self.assertEqual(ST.load_json(last, {})["queues"]["q"]["log_tail"], [cfg["id"]])
        self.assertCountEqual(self.samples, [f"h{i}" for i in range(8)])
        self.assertEqual(self.remote.call_count, 24 * 8)
        self.clock.advance(20)
        self.collect()
        self.assertEqual(len(self.samples), 16)

    def test_quiet_round_cost_and_disk_freshness(self):
        for i in range(7):
            if i:
                self.clock.advance(120)
            self.reads.reset_mock()
            self.writes.reset_mock()
            snap = self.collect()
            n = int(i % 2 == 0)
            self.assertEqual(self.build.call_count, i // 2 + 1)
            self.assertEqual(self.publish.call_count, self.build.call_count)
            self.assertEqual(self.remote.call_count, 8 * (i + 1))
            paths = [c.args[0].name for c in self.writes.call_args_list]
            self.assertEqual(paths.count("snapshot.json"), n)
            self.assertEqual(paths.count("state.json"), n)
            self.assertEqual(sum(p.startswith("last_probe_") for p in paths), n * 8)
            self.assertEqual(sum(c.args[0].name == "state.json" for c in self.reads.call_args_list), n if i else 0)
            disk = ST.load_json(self.out / "snapshot.json", None)
            self.assertEqual(snap["content_rev"], disk["content_rev"])
            self.assertEqual(disk["no_work_since"], disk["generated"])
            self.assertFalse(disk["alerts"])
            self.assertIsNone(WT.collector_stale(self.cfg, disk, self.out))
            self.assertIsNone(PJ.archive_block("demo", disk, {"generated": self.clock.time()}, 120, self.clock.time()))
        for age in (420, 421, 600, 601):
            now = self.clock.set(disk["generated"] + age)
            self.assertEqual(bool(WT.collector_stale(self.cfg, disk, self.out)), age > 420)
            self.assertEqual(bool(PJ.archive_block("demo", disk, {"generated": now}, 120, now)), age > 600)

    def test_external_queue_log_process_and_new_work(self):
        self.collect()
        self.collect()
        self.assertEqual(self.build.call_count, 1)
        self.queue["jobs_sig"] = [2, 100, 1]
        self.collect()
        self.queue["log_tail"] = ["收到变更"]
        self.collect()
        self.sample["gpu_procs"] = [{"gpu_uuid": "g", "pid": 42, "mem": 20, "cmd": "train"}]
        self.collect()
        self.assertEqual(self.build.call_count, 4)
        self.queue["jobs"] = [{"name": "train", "cmd": "true"}]
        snap = self.collect()
        self.assertEqual(snap["jobs"][0]["status"], "queued")
        self.assertIsNone(snap["no_work_since"])
        self.collect()
        self.assertEqual(self.publish.call_count, 6)
        self.queue["marks"]["train.done"] = self.clock.time()
        done = self.collect()
        self.clock.advance(120)
        again = self.collect()
        self.assertEqual(done["no_work_since"], again["no_work_since"])
        self.assertIn(f'no_work:{round(done["no_work_since"])}', [a["key"] for a in again["alerts"]])

    def test_settings_permissions_worker_and_storage(self):
        self.collect()
        self.cfg["title"] = "新标题"
        self.assertEqual(self.collect()["title"], "新标题")
        with mock.patch.object(C.U, "perm_sig", return_value=("changed",)):
            self.collect()
            self.collect()
            self.assertEqual(self.build.call_count, 3)
        self.collect()
        self.glob["hosts"] = [{"id": "h1", "status": {"waiting": [{"project": "demo", "name": "train"}]}}]
        self.assertIsNone(self.collect()["no_work_since"])
        self.glob["hosts"] = []
        self.collect()
        self.glob["disk"] = {"ours": {"projects": {"demo": {"burst": True, "d24": 10 * C.GIB}}}}
        snap = self.collect()
        self.assertIn("disk:demo", [a["key"] for a in snap["alerts"]])
        self.glob.pop("disk")
        self.assertFalse(self.collect()["alerts"])
        self.assertEqual(self.publish.call_count, 8)

    def test_reset_during_light_round_and_missing_snapshot(self):
        self.collect()
        self.clock.advance(1)

        def reset(cmd, **kwargs):
            if len(self.samples) == 8:
                ST.clear_host_probe_cache("h0", now=self.clock.time())
            return self.ssh(cmd, **kwargs)

        self.remote.side_effect = reset
        self.clock.advance(20)
        snap = self.collect()
        self.assertFalse(snap["hosts"][0]["ok"])
        self.assertFalse(C._last_probe_path(self.out / ".labmon", "h0").exists())
        self.remote.side_effect = self.ssh
        self.assertTrue(self.collect()["hosts"][0]["ok"])
        (self.out / "snapshot.json").unlink()
        self.collect()
        self.assertEqual(self.build.call_count, 4)

    def test_project_manual_wake_forces_publication(self):
        project = serve.Project("demo")
        self.assertIsNone(project.once())
        self.assertIsNone(project.once())
        self.assertEqual(self.build.call_count, 1)
        project.wake_dirty()
        project.after_round = lambda: (setattr(project, "stop", True), project.wake.set())
        project.loop()
        self.assertEqual(self.publish.call_count, 2)
        self.assertEqual(len(self.samples), 16)

    def test_ssh_busy_preserves_jobs_and_link_without_sampling(self):
        self.queue.update(jobs=[{"name": "train", "cmd": "true"}], lock_alive=True)
        before = self.collect()
        sd = self.out / ".labmon"
        path = C._last_probe_path(sd, "h0")
        sig = ST.file_sig(path)

        def probe_result(cmd, **kwargs):
            spec = json.loads(kwargs["input"].split("\n", 1)[1])
            if spec["host"] == "h0":
                if offline:
                    return SimpleNamespace(returncode=255, stderr="连接中断")
                raise C.L.SshBusyError()
            return self.ssh(cmd, **kwargs)

        self.remote.side_effect = probe_result
        for fails in (0, 1, 2):
            if fails:
                offline = True
                self.collect(force=True)
            offline = False
            link = ST.load_json(sd / "state.json", {})["hosts"]["h0"]
            self.assertEqual(link["fails"], fails)
            self.clock.advance(180)
            self.sample["cgroup"] = {"cpu_usage_ns": self.clock.time()}
            snap = self.collect(force=True)
            self.assertEqual(ST.load_json(sd / "state.json", {})["hosts"]["h0"], link)
            self.assertEqual(ST.file_sig(path), sig)
            self.assertEqual(snap["jobs"], before["jobs"])
            self.assertTrue(snap["lanes"][0]["stale"])
            self.assertEqual(any(C.is_host_link_down(a) for a in snap["alerts"]), fails == 2)
            self.assertFalse(any(r["host"] == "h0" and r["t"] == self.clock.time() for r in snap["history"]))
            hosts = {h["id"]: h for h in snap["hosts"]}
            self.assertEqual(hosts["h1"]["cgroup"], self.sample["cgroup"])
            self.assertEqual(hosts["h0"]["last_ok"], before["generated"])
            self.assertEqual(hosts["h0"]["ok"], not fails)
            self.assertEqual(hosts["h0"]["error"], "连接中断" if fails else None)

    def test_host_drained_wakes_once_and_checks_other_hosts(self):
        project = serve.Project("demo")
        overview = serve.Overview([project])
        end = self.clock.time() - 10
        self.queue.update(jobs=[{"name": "train", "cmd": "true"}], marks={"train.done": end}, activity=end)

        def update(first, second):
            self.glob["hosts"] = [
                serve.O._host_entry(h, {"status": st} if st is not None else None, None, False,
                                    None, self.root, self.clock.time())
                for h, st in zip(serve.O.active_hosts(), (first, second))]
            overview.wake_moved(self.glob)

        run = {"running": [{"project": project.id}]}
        shared = {"shared_lists": [{"project": project.id, "pool": "p", "joint": "q", "empty": False}]}
        serve.LS.set_marker(False, "测试备用")
        project.wake_drained()
        self.assertFalse(project.wake.is_set())
        serve.LS.set_marker(True, "测试主节点")
        update(run, run)
        update(None, run)
        update(shared, run)
        self.assertFalse(project.wake.is_set())
        update({}, run)
        self.assertTrue(project.wake.is_set())
        project.wake.clear()
        self.assertIsNone(project.once())
        self.assertIsNone(project.snapshot()["no_work_since"])
        with mock.patch.object(serve.threading, "Timer") as timer:
            update({}, run)
            timer.assert_not_called()
            update({}, {})
            update({}, shared)
            update({}, {})
            self.assertFalse(project.wake.is_set())
            timer.assert_called_once()
            project.wake_dirty()
            self.assertTrue(project.wake.is_set())
            project.wake.clear()
            timer.call_args.args[1]()
            self.assertTrue(project.wake.is_set())
            project.wake.clear()
            update({}, {})
            timer.assert_called_once()
            self.assertFalse(project.wake.is_set())
        self.assertIsNone(project.once())
        self.assertIn(f"no_work:{round(end)}", [a["key"] for a in project.snapshot()["alerts"]])

    def test_degraded_worker_skips_both_probe_paths(self):
        status = self.root / "status.json"
        for reuse, fields in ((False, {"info": {"gpus_stale": True}}), (True, {"gpu_procs_ok": False})):
            ST.write_atomic(status, json.dumps(dict(fields, t=probe.time.time())))
            spec = {"worker_status": str(status), "reuse_host": "h" if reuse else None}
            arg = base64.b64encode(json.dumps(spec).encode()).decode()
            with mock.patch.object(probe, "OUT", {"host": "h", "errors": []}) as result, \
                    mock.patch.object(probe.sys, "argv", ["probe.py", arg]), mock.patch("builtins.print"), \
                    mock.patch.object(probe, "sh") as sh:
                probe.main()
                sh.assert_not_called()
                self.assertEqual((result["gpu"], result["gpu_procs"]), ([], []))
                self.assertIn("GPU 采样不可用", result["errors"][0])

    def test_real_probe_keeps_pid_checks_and_queue_on_resource_hit(self):
        q = self.root / "jobs.txt"
        ST.write_atomic(q, "demo|true\n")
        spec = {"reuse_host": "h", "queues": [
            {"root": str(self.root), "jobs": q.name, "type": "gpu_queue", "id": "q"}]}
        arg = base64.b64encode(json.dumps(spec).encode()).decode()
        with mock.patch.object(probe, "OUT", {"host": "h", "errors": []}) as result, \
                mock.patch.object(probe.sys, "argv", ["probe.py", arg]), mock.patch("builtins.print"), \
                mock.patch.object(probe, "sh", return_value=(0, "42, 11, g")) as sh, \
                mock.patch.object(probe._ProcSnapshot, "cmdline", return_value="demo"), \
                mock.patch.object(probe, "cgroup") as cpu, mock.patch.object(probe, "mounts") as mounts:
            probe.main()
        self.assertEqual(sh.call_count, 1)
        self.assertIn("query-compute-apps", sh.call_args.args[0][1])
        self.assertEqual(result["gpu_procs"][0]["pid"], 42)
        self.assertEqual(result["queues"]["q"]["jobs"][0]["name"], "demo")
        self.assertEqual(result["queues"]["q"]["jobs_sig"], list(ST.file_sig(q)))
        cpu.assert_not_called()
        mounts.assert_not_called()

    def test_agent_one_read_per_report_scoped_copy_and_heartbeat(self):
        agent = C.AG
        configs = [self.cfg, self.config("other")]
        host = configs[0]["hosts"][0]
        sf = agent._state_file(host["id"])
        queues = {agent._merged_queue_id(c["queues"][0]): {"jobs": [{"name": c["id"]}]} for c in configs}
        now = self.clock.time()
        report = {"last_sync": now, "probe": {"t": now, "queues": queues, "gpu": [{"index": 0}]}}
        ST.save_json(sf, report)
        with mock.patch.object(ST, "load_json", wraps=ST.load_json) as read, mock.patch.object(agent, "dispatch") as dispatch:
            first, err = agent.probe_for_project(configs[0], host, now)
            self.assertIsNone(err)
            first["gpu"][0]["index"] = 5
            first["queues"]["q"]["jobs"].clear()
            ch = agent._chan(host["id"])
            ch.hb_sig = ST.file_sig(sf)
            ch.hb_last_sync = ch.hb_probe_t = now + 20
            for cfg in reversed(configs):
                result, err = agent.probe_for_project(cfg, host, now + 20)
                self.assertIsNone(err)
                self.assertEqual(result["t"], now + 20)
                self.assertEqual(result["gpu"], [{"index": 0}])
                self.assertEqual(result["queues"], {"q": {"jobs": [{"name": cfg["id"]}]}})
            self.assertEqual(sum(c.args[0] == sf for c in read.call_args_list), 1)
            report["probe"]["gpu"] = []
            ST.save_json(sf, report)
            changed, _ = agent.probe_for_project(configs[0], host, now + 20)
            self.assertEqual((changed["t"], changed["gpu"]), (now, []))
            dispatch.assert_not_called()

    def test_noisy_resource_clocks_and_discrete_changes(self):
        self.sample.update(gpu=[{"index": 0, "util": 0, "power": 30}], cgroup={"cpu_usage_ns": 100})
        self.collect()
        self.clock.advance(120)
        self.glob.update(generated=self.clock.time(), disk={"at": self.clock.time()})
        self.sample["gpu"][0]["power"] = 32
        self.sample["cgroup"]["cpu_usage_ns"] += 3000
        self.collect()
        self.assertEqual(self.build.call_count, 1)
        self.sample["gpu"][0]["util"] = 100
        self.collect()
        self.assertEqual(self.build.call_count, 2)
        self.sample["checks"] = [{"id": "heartbeat", "state": "fail"}]
        self.collect()
        self.assertEqual(self.build.call_count, 3)
        self.glob["hosts"] = [{"id": "h0", "worker_up": True, "status": {}}]
        self.collect()
        self.glob["hosts"][0]["status"]["gate"] = {"on": True}
        self.assertTrue(self.collect()["hosts"][0]["mem_gate"])
        self.assertEqual(self.publish.call_count, 5)

    def test_idle_warning_after_grace_only_when_work_returns(self):
        self.cfg["hosts"][0]["checks"] = [
            {"id": "keepalive", "label": "保活", "cmd": "false", "when_idle": "保活不在"}]
        self.sample["checks"] = [{"id": "keepalive", "state": "fail"}]
        for _ in range(4):
            self.assertFalse(self.collect()["alerts"])
            self.clock.advance(120)
        self.assertEqual(self.build.call_count, 2)
        self.glob["hosts"] = [{"id": "h0", "status": {"waiting": [{"project": "demo", "name": "train"}]}}]
        self.assertIn("idle:h0:keepalive", [a["key"] for a in self.collect()["alerts"]])

    def test_event_wait_ledger_and_unsettled_work(self):
        self.collect()
        self.collect()
        self.assertEqual(self.build.call_count, 1)
        C.DB.append_events([{"t": self.clock.time(), "project": "demo", "kind": "config", "msg": "更新"}])
        self.collect()
        self.assertEqual(self.build.call_count, 2)
        ST.save_json(WT.state_file(self.out), {"wait_t": self.clock.time()})
        self.collect()
        self.assertEqual(self.build.call_count, 3)
        with mock.patch.object(C.DB, "has_unsettled_usage", return_value=True):
            self.collect()
            self.collect()
        self.assertEqual(self.publish.call_count, 5)

    def test_manual_append_beats_sleeping_worker_and_old_discovery(self):
        path = self.root / "jobs.txt"
        ST.write_atomic(path, "new|true\n")
        q = dict(root=str(self.root), jobs=path.name, sleep_skip=True, check_idle=True)
        worker = {"sleeping": True, "empty_since": self.clock.time() - 86400}
        for spec in (dict(q, worker=worker), dict(q, discovered={"name": "run"})):
            raw = probe.queue_gpu_queue(spec)
            self.assertEqual(C.parse_gpu_queue(raw, self.clock.time())[1][0]["status"], "queued")
        worker["empty_since"] = path.stat().st_mtime + 1
        self.assertTrue(probe.queue_gpu_queue(dict(q, worker=worker))["sleeping"])

    def test_real_completion_survives_idle_round_and_heartbeat(self):
        end = self.clock.time() - C.NO_WORK_WAKE_S - 1
        self.queue.update(jobs=[{"name": "train", "cmd": "true"}], marks={"train.done": end}, activity=end)
        for _ in range(3):
            snap = self.collect()
            self.assertEqual(snap["no_work_since"], end)
            self.assertFalse(snap["alerts"])
            self.clock.advance(120)
        self.assertEqual(self.build.call_count, 2)
        self.assertEqual(ST.load_json(self.out / ".labmon" / "state.json", {})["no_work_last"], end)

    def test_mount_threshold_and_snapshot_replacement(self):
        self.cfg["hosts"][0]["mounts"] = [{"path": "/demo", "label": "工作盘", "min_gb": 8}]
        self.sample["mounts"] = {"/demo": {"total": 100 * C.GIB, "used": 80 * C.GIB, "avail": 20 * C.GIB}}
        self.collect()
        self.clock.advance(20)
        self.sample["mounts"]["/demo"].update(avail=19 * C.GIB)
        self.collect()
        self.assertEqual(self.publish.call_count, 1)
        self.clock.advance(20)
        self.sample["mounts"]["/demo"].update(avail=7 * C.GIB)
        self.collect()
        self.assertEqual(self.publish.call_count, 2)
        ST.save_json(self.out / "snapshot.json", {"generated": self.clock.time()})
        self.assertTrue(self.collect()["content_rev"])
        self.assertEqual(self.publish.call_count, 3)


class ProjectConcurrencyTest(MediumTest):
    def setUp(self):
        self.root = fixtures.isolated(self, primary=True, lan="on")
        self.clock = fixtures.Clock().install(self)
        ST.write_atomic(self.root / "hosts.toml", '[[hosts]]\nid="h0"\nssh="192.0.2.1"\n')
        for pid in ("sample-a", "sample-b"):
            PJ.put_config(pid, f'id="{pid}"\ninterval=120\n[[queues]]\nid="q"\nhost="h0"\nroot="/demo/{pid}"\njobs="jobs.txt"\n')
        self.project = serve.Project("sample-a")

    def test_stagger_and_coalesced_wake(self):
        project = self.project
        self.assertEqual(project._initial_delay(), 0)
        for p in (project, serve.Project("sample-b")):
            ST.save_json(p.out / "snapshot.json", {"generated": self.clock.time()})
        delay = project._initial_delay()
        self.assertTrue(0 < delay < project.interval)
        self.assertEqual(delay, serve.Project(project.id)._initial_delay())
        self.assertNotEqual(delay, serve.Project("sample-b")._initial_delay())
        sleeping, entered, release = threading.Event(), threading.Event(), threading.Event()
        rounds = []

        class Wake(threading.Event):
            def wait(self, timeout=None):
                if timeout == delay:
                    sleeping.set()
                return super().wait(timeout)

        project.wake = Wake()
        def once():
            rounds.append((project.started, project.woken))
            if project.started == 1:
                entered.set()
                if not release.wait(5):
                    return "等待放行超时"
            else:
                project.stop = True

        project.once = once
        thread = threading.Thread(target=project.loop, daemon=True)
        thread.start()
        with project.cond:
            self.assertTrue(sleeping.wait(5))
            self.assertEqual(project.started, 0)
            for _ in range(4):
                project.wake_dirty()
            self.assertEqual(project.collect_async(True)["target_run"], 1)
        try:
            self.assertTrue(entered.wait(5))
            self.assertEqual(project.collect_async(False)["target_run"], 1)
            for _ in range(4):
                project.wake.set()
                self.assertEqual(project.collect_async(True)["target_run"], 2)
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(rounds, [(1, True), (2, True)])
        self.assertEqual(project.runs, 2)
        self.assertFalse(project.wake.is_set())

    def test_slow_sample_shared_across_projects_and_identical_waiter(self):
        entered, release = threading.Event(), threading.Event()
        same, other = threading.Event(), threading.Event()
        specs = []

        def ssh(cmd, **kwargs):
            spec = json.loads(kwargs["input"].split("\n", 1)[1])
            specs.append(spec)
            data = dict(host="h0", checks=spec["checks"], gpu_procs=[])
            if "reuse_host" not in spec:
                entered.set()
                self.assertTrue(release.wait(5))
                data.update(gpu=[{"util": 73}], cgroup={}, loadavg=[], mounts={})
            return SimpleNamespace(returncode=0, stdout=json.dumps(data))

        def sample(cfg, waiting=None):
            def stopped():
                waiting.set()
                return False

            host = dict(cfg["hosts"][0], _sample_epoch=1, _sample_stop=stopped if waiting else None,
                        checks=[dict(id=cfg["id"], cmd="true")])
            return C.run_probe(cfg, host)

        first, second = self.project.cfg, PJ.load_cfg("sample-b")
        with mock.patch.object(C.L, "ssh_run", side_effect=ssh), ThreadPoolExecutor(max_workers=3) as pool:
            leader = pool.submit(sample, first)
            try:
                self.assertTrue(entered.wait(5), "首个项目未发出探针")
                duplicate = pool.submit(sample, first, same)
                follower = pool.submit(sample, second, other)
                self.assertTrue(same.wait(5) and other.wait(5), "并发项目未进入单飞等待")
                self.clock.advance(25)
            finally:
                release.set()
            a, b, c = [f.result(timeout=5)[0] for f in (leader, duplicate, follower)]
        self.assertEqual([s.get("reuse_host") for s in specs], [None, "h0"])
        self.assertEqual(a, b)
        self.assertEqual([p["checks"][0]["id"] for p in (a, b, c)], ["sample-a", "sample-a", "sample-b"])
        a["gpu"][0]["util"] = 0
        self.assertEqual([p["gpu"][0]["util"] for p in (b, c)], [73, 73])

    def test_stop_interrupts_sample_wait_without_publishing(self):
        entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
        first, second = self.project, serve.Project("sample-b")

        def ssh(cmd, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            data = dict(host="h0", t=self.clock.time(), queues={}, gpu=[], cgroup={}, loadavg=[], mounts={})
            return SimpleNamespace(returncode=0, stdout=json.dumps(data))

        def stopped():
            waiting.set()
            return second.stop

        with mock.patch.object(C.L, "ssh_run", side_effect=ssh) as run, ThreadPoolExecutor(max_workers=2) as pool:
            leader = pool.submit(first.once)
            try:
                self.assertTrue(entered.wait(5))
                waiter = pool.submit(C.collect, second.cfg, write_html=False, stopped=stopped)
                self.assertTrue(waiting.wait(5))
                second.request_stop()
                with self.assertRaises(CancelledError):
                    waiter.result(timeout=5)
                self.assertIsNone(second.snapshot())
            finally:
                release.set()
            self.assertIsNone(leader.result(timeout=5))
            run.assert_called_once()

    def test_wait_timeout_and_failed_leader_leave_slot_reusable(self):
        entered, release = threading.Event(), threading.Event()
        cfg = self.project.cfg
        host = dict(cfg["hosts"][0], _sample_epoch=1)

        def fail(cmd, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            raise RuntimeError("探针中断")

        with mock.patch.object(C.L, "ssh_run", side_effect=fail) as run, ThreadPoolExecutor(max_workers=1) as pool:
            leader = pool.submit(C.run_probe, cfg, host)
            try:
                self.assertTrue(entered.wait(5))
                with mock.patch.object(_probe_sample, "PROBE_TIMEOUT", 0):
                    self.assertEqual(C.run_probe(cfg, host), (None, C.L.SSH_BUSY))
                run.assert_called_once()
            finally:
                release.set()
            with self.assertRaisesRegex(RuntimeError, "探针中断"):
                leader.result(timeout=5)
            run.side_effect = None
            run.return_value = SimpleNamespace(returncode=0, stdout='{"host":"h0"}')
            self.assertEqual(C.run_probe(cfg, host), ({"host": "h0"}, None))
            self.assertEqual(run.call_count, 2)

    def test_archive_during_stagger_and_restore_without_wait(self):
        project = self.project
        ST.save_json(project.out / "snapshot.json", {"generated": self.clock.time()})
        other = serve.Project("sample-b")
        with mock.patch.object(serve.Server, "server_bind"), mock.patch.object(serve.Server, "server_activate"):
            server = serve.Server(("127.0.0.1", 0), [project, other])
        self.addCleanup(server.server_close)
        self.addCleanup(serve.FO.clear_wake_hook, server.overview.wake.set)
        self.addCleanup(serve.FG.clear_grab_wake_hook, server.grab_sched.wake.set)
        self.addCleanup(server.begin_shutdown)
        thread = threading.Thread(target=project.loop, daemon=True)
        project.alive = True
        thread.start()
        PJ._save({project.id: {"id": project.id, "t": self.clock.time()}})
        server.sync()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(project.started, 0)
        PJ.restore(project.id)
        with mock.patch.object(serve.Project, "start"):
            server.sync()
        restored = server.projects[project.id]
        self.assertIsNot(restored, project)
        self.assertTrue(restored.wake.is_set())
        self.assertFalse(other.wake.is_set())
