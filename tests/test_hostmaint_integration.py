"""使用真实主机配置、回显、路由和缓存。仅替换网络边界。"""
import contextlib
import io
import json
import os
import subprocess
from types import SimpleNamespace
from unittest import mock

from labmon import __main__ as cli, agent, caps, config as C, fleetboot, fleetops, hostcheck, hostmaint as HM
from labmon import lease, maint, overview, projects, serve, service, state, users, winmaint, workerctl
from tests import fixtures
from tests.sizes import MediumTest
from tests.worker.helpers import gpu_info


class Maintenance(MediumTest):
    def setUp(self):
        self.root = fixtures.isolated(self, reset_overview=True, fake_gpus="")
        self.hs = self.enterContext(fixtures.Hosts(self.root, case=self))
        for name, role in (("boss", "admin"), ("alice", "user"), ("owner", "admin")):
            fixtures.add_account(name, role)
        state.write_atomic(C.hosts_file(), """
[[hosts]]
id = "a"
ssh = "u@192.0.2.1"
[[hosts]]
id = "b"
ssh = "u@192.0.2.2"
[[hosts]]
id = "personal"
owner = "owner"
users = ["boss", "alice"]
transport = "agent"
[pools.lab]
hosts = ["a", "b"]
members = ["alice"]
""")
        self.enterContext(mock.patch.object(winmaint, "ROOT", self.root / "task"))
        self.cfg = {x["id"]: x for x in C.active_hosts()}
        self.a = self.hs.worker("a")
        self.out = self.enterContext(mock.patch.object(workerctl, "override_each", side_effect=self.send))
        self.notify = self.enterContext(mock.patch.object(service, "notify"))

    def send(self, action, kind, target, hosts, until=None, at=None, **kw):
        self.assertEqual(hosts, ["a"])
        args = ["override", action, kind] + ([target] if target else []) + ["--host", "a"]
        with contextlib.redirect_stdout(io.StringIO()):
            rc = self.hs.m.main(args + (["--at", str(at)] if at else []) + (["--until", str(until)] if until else []))
        return [{"rc": rc}]

    def tick(self, dt=60, **extra):
        t = self.hs.advance(dt)
        st = fixtures.fake_status(host="a", t=t, overrides=self.a.load_overrides(), **extra)
        entry = fixtures.host_entry(self.cfg["a"], st, now=t, pool_map=C.pools())
        HM.tick([entry], self.cfg, t, pool_map=C.pools())
        return C.maintenance_rows().get("a", {})

    def test_worker_sampling_failure(self):
        for ok in (False, True):
            with mock.patch.object(self.hs.m, "gpu_procs", return_value=([], ok)):
                self.a.tick([], False)
            t = self.hs.now()
            st = state.load_json(self.hs.home / "hosts/a/status.json", {})
            host = fixtures.host_entry(self.cfg["a"], st, now=t)
            self.assertIs(st.get("gpu_procs_ok"), ok)
            self.assertIs(HM.observe(host, {}, t)["clear"], ok)

    def linux_sample(self, devices=(), failure=None):
        m = self.hs.m.measure
        t = self.hs.advance(60)
        listed = os.listdir

        def listdir(path):
            if path != "/dev":
                return listed(path)
            if isinstance(devices, OSError):
                raise devices
            return devices

        with mock.patch.dict(os.environ, LABMON_OS="linux"), mock.patch.object(os, "listdir", listdir), \
                mock.patch.object(m.shutil, "which", return_value="/bin/nvidia-smi" if failure else None), \
                mock.patch.object(self.hs.m.osutil, "run_bounded", side_effect=[failure or FileNotFoundError()] * 2):
            os.environ.pop("LABMON_GPUS", None)
            os.environ.pop("LABMON_GPU_APPS", None)
            self.a.tick([], False)
        st = state.load_json(self.hs.home / "hosts/a/status.json", {})
        return fixtures.host_entry(self.cfg["a"], st, now=t, pool_map=C.pools())

    def test_linux_partial_gpu_sample_blocks_drain(self):
        m = self.hs.m.measure
        for cards, ok in (([], False), (None, True), (gpu_info("a")["gpus"], False)):
            with self.subTest(cards=cards, ok=ok), \
                    mock.patch.object(m, "sample_gpu_table", return_value=cards), \
                    mock.patch.object(m, "gpu_procs", return_value=([], ok)):
                host = self.linux_sample()
                self.assertEqual(fleetboot.worker_probe_state(host, maintenance=True)[0], "unknown")
                self.assertIs(host["status"]["gpu_procs_ok"], ok)
                if cards:
                    self.assertEqual(host["status"]["info"]["gpus"][0]["uuid"], cards[0]["uuid"])

    def test_cpu_only_linux_drain(self):
        HM.begin("a", by="boss")
        for expected in ("draining", "draining", "draining", "executing"):
            host = self.linux_sample(["null", "zero"])
            self.assertEqual(fleetboot.worker_probe_state(host, maintenance=True)[0], "idle")
            HM.tick([host], self.cfg, self.hs.now(), pool_map=C.pools())
            self.assertEqual(C.maintenance_rows()["a"]["state"], expected)

    def test_linux_gpu_uncertain_blocks_drain(self):
        HM.begin("a", by="boss")
        for devices, failure in ((["nvidia0"], None), (["nvidiactl"], None), (["dxg"], None),
                                 (PermissionError(), None), ([], subprocess.TimeoutExpired("nvidia-smi", 30)),
                                 ([], subprocess.CompletedProcess([], 1, "", ""))):
            with self.subTest(devices=devices, failure=failure):
                host = self.linux_sample(devices, failure)
                self.assertEqual(fleetboot.worker_probe_state(host, maintenance=True)[0], "unknown")
                HM.tick([host], self.cfg, self.hs.now(), pool_map=C.pools())
                self.assertNotIn("sample", C.maintenance_rows()["a"])
        self.a.info = gpu_info("a")
        for _ in range(2):
            host = self.linux_sample()
            self.assertTrue(host["status"]["info"]["gpus"])
            self.assertEqual(fleetboot.worker_probe_state(host, maintenance=True)[0], "unknown")

    def test_unknown_keepalive_memory(self):
        t = self.hs.now()
        for used, util, mb, clear in ((12000, 95, 0.0, False), (1536, 0, None, False),
                                      (200, 15, 0.0, False), (200, 0, 0.0, True), (700, 95, 700, True)):
            with self.subTest(used=used, util=util, mb=mb):
                info = gpu_info("a", free_mb=81920-used)
                card = info["gpus"][0]
                card["util"] = util
                proc = dict(owner="keepalive", uuid=card["uuid"])
                if mb is not None:
                    proc["mb"] = mb
                st = fixtures.fake_status(host="a", t=t, info=info, gpu_procs_ok=True, gpu_procs=[proc])
                host = fixtures.host_entry(self.cfg["a"], st, now=t)
                self.assertIs(HM.observe(host, {}, t)["clear"], clear)

    def test_cold_restore_same_target(self):
        HM.begin("a", by="boss")
        self.tick()
        self.tick()
        old = self.tick()
        self.assertTrue(old["holding"])
        self.out.reset_mock()
        with mock.patch.object(lease, "ident", return_value="cold"):
            self.assertEqual(HM.detail(self.cfg["a"], {}, self.hs.now())["state"], "foreign")
            with self.assertRaises(HM.Conflict):
                HM.cancel("a", by="boss")
            self.assertEqual(self.tick(18000)["state"], "foreign")
            self.assertEqual(self.tick()["state"], "foreign")
        self.out.assert_not_called()
        self.assertIsNone(self.a.load_overrides()[0]["until"])

    def test_drain_ahead_of_restored_state(self):
        HM.begin("a", by="boss")
        e = self.tick()
        self.send("add", "drain", e["override_target"], ["a"])
        self.out.reset_mock()
        self.assertEqual(self.tick(18000)["state"], "foreign")
        self.out.assert_not_called()

    def test_schedule_does_not_prevent_renew(self):
        from labmon import renew
        t = self.hs.now()
        HM.schedule("a", start=t+86400, end=t+88000, by="boss")
        self.tick()
        state.save_json(state.state_dir() / "snapshot.json", {"hosts": [
            dict(id="a", status=fixtures.fake_status(host="a", overrides=self.a.load_overrides()))]})
        write = mock.Mock(return_value=0)
        renew.reserve("a", t+500, auto=True, ovr=write)
        self.assertTrue(renew.lock_drain("a", t+500, ovr=write)[0])
        self.assertEqual(write.call_count, 2)
        with self.assertRaises(C.ConfigError):
            C.ensure_not_maintaining("a")

    def test_reserved_renew_crosses_window(self):
        from labmon import renew
        t = self.hs.now()
        HM.schedule("a", start=t+3600, end=t+7200, by="boss")
        write = mock.Mock(return_value=0)
        renew.reserve("a", t+4000, auto=True, ovr=write)
        self.assertEqual(self.tick(3600)["state"], "scheduled")
        self.assertTrue(renew.lock_drain("a", t+4000, ovr=write)[0])
        renew.after("a", "a", t+86400, start_worker=lambda _: (0, ""), ovr=write)
        self.assertNotIn("a", renew.state()["res"])
        self.assertEqual(self.tick()["state"], "draining")
        self.assertFalse(renew.lock_drain("a", t+86400, ovr=write)[0])

    def test_platform_renew_interlock(self):
        t = self.hs.now()
        HM.schedule("a", start=t+86400, end=t+88000, by="boss")
        server = dict(id="a", holder="A", pool="lab", job="A")
        cfg = dict(servers=[server])
        with mock.patch.object(fleetops, "_restore"), mock.patch.object(fleetops, "platform_conf"), \
                mock.patch.object(fleetops.FB, "slots", return_value=[server]), \
                mock.patch.object(fleetops.threading.Thread, "start") as start:
            with self.assertRaises(fleetops.MaintenanceBusyError):
                fleetops.start("ka", cfg, ids=["a"])
            fleetops.start("renew", cfg, ids=["a"])
            start.assert_called_once()

    def _force_renew(self, start):
        from labmon import fleet
        t = self.hs.now()
        slots = [dict(id=k, holder=k, job=k, pool="lab") for k in ("a", "b")]
        cfg = dict(auto_renew=True, servers=slots)
        with mock.patch.object(fleetops, "_active_slots", return_value=(slots, {}, {})), \
                mock.patch.object(fleetops, "_host_lease_and_state", side_effect=lambda s, *a, **kw: (
                    t + (100 if s["id"] == "a" else 200), False, "忙", False, None)), \
                mock.patch.object(fleetops, "session", return_value=dict(logged_in=True, state="ok")), \
                mock.patch.object(fleet, "conf", return_value=cfg):
            fleetops.auto_renew_tick(cfg, [], t=t, start_fn=start)
        self.assertNotIn("a", fleetops.auto_renew_state()["tried"])
        return [c.kwargs["ids"] for c in start.call_args_list]

    def test_force_renew_moves_to_next_host(self):
        HM.begin("a", by="boss")
        self.tick()
        self.assertEqual(self._force_renew(mock.Mock()), [["b"]])

    def test_force_renew_conflict_at_start(self):
        start = mock.Mock(side_effect=[fleetops.MaintenanceBusyError("主机已安排维护"), None])
        self.assertEqual(self._force_renew(start), [["a"], ["b"]])

    def test_force_renew_shared_lock_busy(self):
        start = mock.Mock(side_effect=fleetops.TransientBusyError("正在操作"))
        self.assertEqual(self._force_renew(start), [["a"]])

    def test_manual_lifecycle(self):
        self.send("add", "drain", None, ["a"])
        for k in ("borrow", "lease"):
            self.send("add", "deadline", k, ["a"], at=self.hs.now() + 86400)
        HM.begin("a", by="boss")
        self.assertEqual(self.tick()["state"], "draining")
        self.assertEqual(fleetops.pool_draining_hosts("lab"), ["a"])
        self.tick()
        self.tick()
        e = self.tick()
        self.assertEqual(e["state"], "executing")
        self.assertEqual(len(self.a.load_overrides()), 4)
        with self.assertRaises(HM.Conflict):
            HM.cancel("a", by="boss")
        with self.assertRaises(C.ConfigError):
            C.set_returned("a", "明天")
        with self.assertRaises(C.ConfigError):
            C.remove_host("a", "测试")
        HM.finish("a", by="boss")
        self.tick()
        self.assertEqual(self.tick()["state"], "idle")
        self.assertEqual({o["target"] for o in self.a.load_overrides()}, {None, "lease", "borrow"})
        self.notify.assert_not_called()
        self.assertNotIn("wake", C.maintenance_rows()["a"])

    def register_owner(self, pid, name):
        projects.put_config(pid, f'id = "{pid}"\n', {}, None, owner=name, by="test", ops=True)

    def test_active_then_drained(self):
        self.register_owner("run", "alice")
        self.register_owner("next", "boss")
        HM.begin("a", by="boss")
        e = self.tick(running=[fixtures.running_job("job", "run")],
                      shared_lists=[dict(pool="lab", project="next")])
        self.assertEqual(e["wake"]["projects"], ["next", "run"])
        self.assertEqual([(c.kwargs["cat"], c.kwargs["to"]) for c in self.notify.call_args_list],
                         [("host_lease", ["alice"]), ("service", ["boss"])])
        for _ in range(4):
            e = self.tick()
        self.assertEqual(e["state"], "executing")
        self.assertNotIn("wake", e)
        self.assertEqual(self.notify.call_count, 2)

    def test_pool_queue_during_maintenance(self):
        self.register_owner("queued", "alice")
        HM.begin("a", by="boss")
        regs = [dict(host="pool:lab", queues=[dict(project="queued")])]
        t = self.hs.advance(60)
        host = fixtures.host_entry(self.cfg["a"], fixtures.fake_status(host="a", t=t), now=t, pool_map=C.pools())
        wakes = HM.tick([host], self.cfg, t, pool_map=C.pools(), regs=regs, projects=[], host_active={})
        self.assertEqual(wakes[0]["projects"], ["queued"])
        self.assertEqual(self.notify.call_args.kwargs["to"], ["alice"])

    def test_platform_pool_name_does_not_include_outside_queue(self):
        self.register_owner("queued", "alice")
        self.register_owner("outside", "boss")
        HM.begin("a", by="boss")
        t = self.hs.advance(60)
        pm = C.pools()
        host = fixtures.host_entry(self.cfg["a"], fixtures.fake_status(host="a", t=t), now=t, pool_map=pm)
        outside = dict(self.cfg["personal"], platform_pool="lab")
        st = fixtures.fake_status(host="personal", t=t, queues=[dict(project="outside")])
        other = fixtures.host_entry(outside, st, now=t, pool_map=pm)
        regs = overview._regs([other], {"personal": outside}, {"personal": (None, None)}, {}, t)
        self.assertEqual(regs[0]["pool"], C.host_pool("a", pm)["id"])
        self.assertEqual(regs[0]["queues"][0]["project"], "outside")
        regs.append(dict(host="pool:lab", state="pool", pool_id="lab", queues=[dict(project="queued")]))
        wakes = HM.tick([host], self.cfg, t, pool_map=pm, regs=regs, projects=[], host_active={})
        self.assertEqual(wakes[0]["projects"], ["queued"])
        self.assertEqual(self.notify.call_args.kwargs["to"], ["alice"])

    def transition(self, hid, result, running=()):
        t = self.hs.advance(60)
        st = fixtures.fake_status(host=hid, t=t, running=[fixtures.running_job(pid, pid) for pid in running])
        entry = fixtures.host_entry(self.cfg[hid], st, now=t, pool_map=C.pools())
        old = dict(id="test", state="draining", owner=C.host_owner(self.cfg[hid]))
        HM._save(hid, old, t)
        self.notify.reset_mock()
        with mock.patch.object(HM, "_advance", return_value={**old, **result}):
            return HM.tick([entry], self.cfg, t, pool_map=C.pools())

    def test_snapshot_queue_and_unowned_fallback(self):
        snap = dict(regs=[dict(host="a", queues=[dict(project="legacy")])])
        with mock.patch.object(state, "snapshot", return_value=snap):
            wakes = self.transition("a", dict(state="executing"))
        self.assertEqual(wakes[0]["projects"], ["legacy"])
        self.assertEqual(self.notify.call_args.kwargs["to"], ["boss", "owner"])

    def test_personal_audience(self):
        fixtures.add_account("outside", "admin")
        for name in ("owner", "alice", "outside"):
            self.register_owner("p-" + name, name)
        progress = dict(state="executing")
        self.assertFalse(self.transition("personal", progress, ["p-outside"]))
        self.notify.assert_not_called()
        wakes = self.transition("personal", progress, ["p-alice", "p-outside"])
        self.assertEqual(wakes[0]["projects"], ["p-alice"])
        self.assertEqual(self.notify.call_args.kwargs["to"], ["alice"])
        self.transition("personal", progress, ["p-owner"])
        self.assertEqual(self.notify.call_args.kwargs["to"], ["owner"])
        self.transition("personal", progress, ["legacy"])
        self.assertEqual(self.notify.call_args.kwargs["to"], ["boss", "owner"])

    def test_incidents_always_reach_operators(self):
        for hid, expected in (("a", ["boss", "owner"]), ("personal", ["owner"])):
            for result in (dict(state="failed"), dict(state="blocked"), dict(overdue=True),
                           dict(state="idle", result="failed")):
                with self.subTest(hid=hid, result=result):
                    self.assertFalse(self.transition(hid, result))
                    self.notify.assert_called_once()
                    self.assertEqual(self.notify.call_args.kwargs["to"], expected)
        with mock.patch.object(users, "_read", return_value={"users": {}}):
            self.transition("a", dict(state="failed"))
            self.assertIsNone(self.notify.call_args.kwargs["to"])
        self.register_owner("work", "alice")
        self.register_owner("admin", "boss")
        self.transition("a", dict(state="failed"), ["work", "admin"])
        self.assertEqual([(c.kwargs["cat"], c.kwargs["to"]) for c in self.notify.call_args_list],
                         [("host_lease", ["alice"]), ("service", ["boss", "owner"])])

    def test_deadline_and_defer(self):
        t = self.hs.now()
        HM.schedule("a", start=t + 90000, end=t + 108000, by="boss")
        self.tick()
        self.out.assert_not_called()
        self.tick(3600)
        self.assertEqual(self.a.load_overrides()[0]["at"], t + 90000)
        self.tick(86400)
        self.send("add", "drain", None, ["a"])
        self.send("rm", "drain", None, ["a"])
        self.assertEqual(len(self.a.load_overrides()), 2)
        self.tick(18000, running=[{"name": "job"}])
        e = self.tick()
        self.assertEqual((e["deferred"], e["failures"], e["state"]), (1, 0, "scheduled"))
        self.assertEqual(self.a.load_overrides(), [])

    def test_cancel_and_lease_loss(self):
        HM.begin("a", by="boss")
        with mock.patch.object(lease, "primary", return_value=False):
            self.tick()
            self.out.assert_not_called()
            with self.assertRaises(C.ConfigError):
                HM.cancel("a", by="boss")
        self.tick()
        HM.cancel("a", by="boss")
        self.tick()
        self.assertEqual(self.tick()["result"], "cancel")
        self.send("add", "drain", "maint-other", ["a"])
        self.out.reset_mock()
        self.tick()
        h = {"id": "a", "status": fixtures.fake_status(overrides=self.a.load_overrides())}
        self.assertEqual(HM.detail(self.cfg["a"], h, self.hs.now())["state"], "foreign")
        self.out.assert_not_called()

    def test_watchdog_ownership(self):
        C.edit_host("a", {"maint_dashboard": True}, "测试")
        self.cfg["a"] = C.active_hosts()[0]
        HM.begin("a", by="boss")
        for _ in range(3):
            e = self.tick()
        self.assertEqual(e["state"], "watchdog_wait")
        self.assertEqual(serve.health(self.hs.now())["maint_until"], round(self.hs.now() + HM.DASHBOARD_MAINT_S))
        maint.start(self.hs.now() + 8000, "管理员", self.hs.now())
        HM.cancel("a", by="boss")
        self.tick()
        self.tick()
        self.assertTrue(serve.health(self.hs.now())["maint_until"])

    def test_config_and_caps(self):
        h = self.cfg["a"]
        self.assertEqual((h["maint_window"], h["maint_before_days"], h["maint_auto"], h["maint_win_task"]),
                         ("02:00-07:00", 5, False, False))
        C.edit_host("a", {"maint_dashboard": True, "maint_win_task": True}, "测试")
        with self.assertRaises(C.ConfigError):
            C.edit_host("b", {"maint_dashboard": True}, "测试")
        for extra in (dict(maint_before_days=True), dict(maint_before_days=15), dict(maint_auto=1),
                      dict(maint_window="23:90-00:00"), dict(maint_command="拒绝"), dict(maint_win_task=True),
                      dict(maint_auto=True, borrow={"until": 12}), dict(maint_auto=True, ephemeral=True),
                      dict(maint_auto=True, owner="alice", standalone=True)):
            with self.assertRaises(C.ConfigError):
                C.host_defaults({**h, **extra})
        for h in C.active_hosts():
            entry = fixtures.host_entry(h, fixtures.fake_status(host=h["id"]), now=self.hs.now())
            for k in ("host_maint", "win_maint_task"):
                self.assertEqual(caps.supports(caps.host_caps(h), k), caps.supports(caps.caps_of_entry(entry), k))

    def test_ready_capabilities_and_switch_off(self):
        C.edit_host("a", {"maint_dashboard": True, "maint_win_task": True, "maint_auto": True}, "测试")
        h = self.cfg["a"] = C.active_hosts()[0]
        t = self.hs.now()
        entry = fixtures.host_entry(h, fixtures.fake_status(host="a", t=t), now=t)
        w = dict(win_ok=True, boot=t-100, name="win", pause_until=t+10)
        self.enterContext(mock.patch.object(hostcheck, "view", return_value=w))
        self.enterContext(mock.patch.object(winmaint, "ready", return_value=True))
        submit = self.enterContext(mock.patch.object(winmaint, "submit", wraps=winmaint.submit))
        HM.tick([entry], self.cfg, t, pool_map=C.pools())
        expected = caps.supports(caps.host_caps(h), "win_maint_task", runtime=caps.HostRuntime(win_maint_ready=True))
        self.assertTrue(expected[0])
        self.assertEqual(caps.supports(caps.caps_of_entry(entry), "win_maint_task", runtime=caps.host_runtime(entry)), expected)
        self.assertIn("id", C.maintenance_rows()["a"])
        C.edit_host("a", {"maint_auto": False, "maint_win_task": False}, "测试")
        self.cfg["a"] = C.active_hosts()[0]
        self.tick()
        self.assertEqual(self.tick()["result"], "cancel")
        submit.assert_not_called()

    def test_renew_interlock(self):
        from labmon import renew
        HM.begin("a", by="boss")
        write = mock.Mock()
        self.assertFalse(renew.lock_drain("a", self.hs.now()+500, ovr=write)[0])
        with self.assertRaises(renew.P.PlatformError):
            renew.reserve("a", self.hs.now()+500, ovr=write)
        write.assert_not_called()

    def test_agent_target(self):
        with mock.patch.object(agent, "dispatch", return_value={"ok": True}) as dispatch:
            result = agent.override_one(self.cfg["personal"], "add", "drain", "maint-test")
            self.assertEqual(result["rc"], 0)
            self.assertEqual(dispatch.call_args.args[2]["target"], "maint-test")

    def test_shared_worker(self):
        self.send("add", "drain", "maint-a", ["a"])
        self.hs.share("pool:lab", "cold", ["job|true # gpus=1 est_min=1"])
        sw, pm, fcfg, _ = overview._build_sched_ctx([], self.hs.now())
        _, put = overview._to_worker([], self.hs.now(), sw, pool_map=pm, fcfg=fcfg)
        for hid in ("a", "b"):
            self.hs.sched(hid, put(self.cfg[hid])["sched.json"])
            w = self.a if hid == "a" else self.hs.worker(hid)
            w.info = gpu_info(hid, 1)
            w.ovr = w.load_overrides()
            queues = w.registry()
            _, reqs = w.requests(queues, False)
            w.queue_durs(queues)
            w.dep_state(queues, self.hs.now(), reqs)
            w.prep(reqs[0], self.hs.now(), {})
            self.assertEqual(bool(reqs[0]["held"]), hid == "a")

    def _before_ticket(self):
        C.edit_host("a", {"maint_dashboard": True, "maint_auto": True, "maint_win_task": True}, "测试")
        self.cfg["a"] = C.active_hosts()[0]
        start, _ = HM.window("02:00-07:00", self.hs.now())
        self.hs.freeze(start)
        w = dict(win_ok=True, boot=start-200, name="win", pause_until=start+3600, reboot_pending=True)
        self.enterContext(mock.patch.object(hostcheck, "view", return_value=w))
        self.enterContext(mock.patch.object(winmaint, "ready", return_value=True))
        submit = self.enterContext(mock.patch.object(winmaint, "submit", wraps=winmaint.submit))
        for _ in range(3):
            e = self.tick()
        self.assertEqual(e["state"], "watchdog_wait")
        self.tick(359)
        self.assertTrue(self.tick(1)["holding"])
        submit.assert_not_called()
        return submit, w

    def test_expired_lease_then_disable_auto(self):
        submit, _ = self._before_ticket()
        with mock.patch.object(lease, "recent_primary", return_value=False):
            e = self.tick()
        self.assertTrue(HM.view("a", self.hs.now(), entry=e, detail=True)["can_cancel"])
        self.assertNotIn("started", e)
        C.edit_host("a", {"maint_auto": False}, "测试")
        with mock.patch.object(lease, "recent_primary", return_value=True):
            self.tick()
            self.assertEqual(self.tick()["result"], "cancel")
        submit.assert_not_called()

    def test_config_changed_during_final_check(self):
        submit, _ = self._before_ticket()
        def change(*args):
            C.edit_host("a", {"maint_auto": False}, "测试")
            return True
        with mock.patch.object(lease, "recent_primary", side_effect=change):
            self.tick()
        submit.assert_not_called()
        self.assertNotIn("ticket_id", C.maintenance_rows()["a"])

    def test_lease_lost_in_submit(self):
        self._before_ticket()
        with mock.patch.object(lease, "recent_primary", side_effect=[True, False]):
            e = self.tick()
        self.assertEqual(e["state"], "watchdog_wait")
        self.assertNotIn("ticket_id", e)
        self.assertFalse((winmaint.ROOT / "inbox/request.json").exists())
        HM.cancel("a", by="boss")

    def test_gpu_busy_before_issue(self):
        submit, _ = self._before_ticket()
        with mock.patch.object(lease, "recent_primary", return_value=True):
            for extra in (dict(room={"unacct": ["u"]}), dict(gpu_procs_ok=False),
                          dict(info={"gpus": [dict(uuid="u", i=0, unacct_busy=True)]})):
                self.assertNotIn("sample", self.tick(**extra))
                self.tick()
                submit.assert_not_called()
            self.tick()
        submit.assert_called_once()

    def test_receipt_ahead_of_snapshot(self):
        submit, _ = self._before_ticket()
        state.save_json(winmaint.ROOT / "outbox/result.json",
                        dict(nonce="a"*32, phase="installing", started_at=self.hs.now()))
        self.out.reset_mock()
        self.assertEqual(self.tick(18000)["state"], "foreign")
        self.out.assert_not_called()
        submit.assert_not_called()

    def test_stop_retry_after_crash_or_rejection(self):
        import subprocess
        submit, _ = self._before_ticket()
        self.enterContext(mock.patch.object(lease, "recent_primary", return_value=True))
        e = self.tick()
        submit.assert_called_once()
        nonce = e["ticket_id"]
        state.save_json(winmaint.ROOT / "outbox/result.json", dict(nonce=nonce, phase="reboot_required"))
        e.update(stop_intent=self.hs.now(), state="rebooting")
        HM._save("a", e, self.hs.now())
        with mock.patch.object(winmaint, "request_stop", side_effect=[subprocess.CalledProcessError(1, "模拟"), None]) as stop:
            self.assertFalse(self.tick().get("stop_accepted"))
            self.assertTrue(self.tick()["stop_accepted"])
            self.tick()
            self.assertEqual(stop.call_count, 2)
            self.assertTrue(all(c.args == (nonce,) and c.kwargs["retry"] for c in stop.call_args_list))

    def test_auto_with_receipt(self):
        submit, w = self._before_ticket()
        start = C.maintenance_rows()["a"]["window_start"]
        self.enterContext(mock.patch.object(lease, "recent_primary", return_value=True))
        e = self.tick()
        submit.assert_called_once()
        n = submit.call_args.args[0]["nonce"]
        self.assertEqual(n, e["ticket_id"])
        r = dict(nonce=n, phase="installing")
        self.enterContext(mock.patch.object(winmaint, "receipt", return_value=r))
        self.tick()
        self.assertIsNone(self.a.load_overrides()[0]["until"])
        r.update(phase="completed", old_boot=start-200, new_boot=self.hs.now()+60, reboot_required=True, pause_until=start+35*86400, pause_verified=True, finished_at=self.hs.now())
        w.update(win_sample_at=self.hs.now()+1, pause_until=r["pause_until"])
        self.assertEqual(self.tick()["state"], "verifying")
        w.update(boot=self.hs.now(), reboot_pending=False, win_sample_at=self.hs.now()+1)
        self.tick()
        self.assertEqual(self.tick()["result"], "success")
        submit.assert_called_once()

    def test_permissions_cache(self):
        admin = {"Authorization": "Bearer " + fixtures.make_token()}
        alice = {"Authorization": "Bearer " + fixtures.make_token("alice", "user", ("project",))}
        boss, reader = users.check(admin, "admin"), users.check(alice, "project")
        item = fixtures.host_entry(self.cfg["a"], fixtures.fake_status(host="a"), now=self.hs.now())
        item["maintenance"] = dict(state="scheduled", running=2, ticket_id="private-value", failures=2)
        path = state.state_dir() / "snapshot.json"
        state.save_json(path, {"hosts": [item], "generated": self.hs.now(), "projects": [], "regs": []})
        for order in ((reader, boss), (boss, reader)):
            serve._OVERVIEW_CACHE.clear()
            for who in order:
                packed = serve._overview_packed(who)
                obj = json.loads(serve._packed_raw(packed))
                self.assertEqual(obj["hosts"][0]["maintenance"], {"state": "scheduled", "running": 2})
                self.assertNotIn("private-value", json.dumps(obj))
        self.assertEqual(state.snapshot()["hosts"][0]["maintenance"]["failures"], 2)

    def test_api(self):
        def request(headers, entry="lan", hid="a", **extra):
            h = object.__new__(serve.Handler)
            h.command, h.headers = "POST", headers
            h.server = SimpleNamespace(entry=entry, board=SimpleNamespace(min_client_commit=None, overview=mock.Mock()))
            h._body = lambda: dict(extra, id=hid)
            h._json = mock.Mock()
            who = h._allow("/api/host/maint/start")
            if who:
                h._api("host/maint/start", who)
            return h._json.call_args.args[0]
        admin = {"Authorization": "Bearer " + fixtures.make_token()}
        alice = {"Authorization": "Bearer " + fixtures.make_token("alice", "user", ("project",))}
        owner = {"Authorization": "Bearer " + fixtures.make_token("owner", "admin", ("admin",))}
        self.assertEqual(request(alice), 403)
        self.assertEqual(request(admin, "public"), 404)
        self.assertEqual(request(admin, hid="personal"), 403)
        self.assertEqual(request(owner, hid="personal"), 202)
        self.assertEqual(request(admin, hid="missing"), 404)
        self.assertEqual(request(admin, nonce="x"), 400)
        self.assertEqual(request(admin), 202)
        self.assertEqual(request(admin), 409)
        for path in ("start", "finish", "cancel", "reset", "schedule", ""):
            r = serve.route_of("POST" if path else "GET", "/api/host/maint" + ("/"+path if path else ""))
            self.assertTrue(r.lan and r.admin and r.scope == "admin")

    def test_cli(self):
        with mock.patch.object(cli, "_call", return_value={"maintenance": {"reason": "已受理"}}) as call:
            self.assertEqual(cli.cmd_host(["maint", "a", "schedule", "--at", "+1h", "--until", "+2h"]), 0)
            self.assertEqual(call.call_args.args[1], "/api/host/maint/schedule")
            self.assertEqual(cli.cmd_host(["maint", "a"]), 0)
            self.assertEqual(call.call_args.args[1], "/api/host/maint?id=a")

    def test_lease_change_before_external_action(self):
        HM.begin("a", by="boss")
        original = lease.need
        def need(label):
            if label == "维护指令":
                raise C.ConfigError("已切主")
            original(label)
        with mock.patch.object(lease, "need", side_effect=need), mock.patch.object(service, "log"):
            self.tick()
        self.out.assert_not_called()
        self.assertEqual(self.tick()["state"], "draining")
        self.out.assert_called_once()

    def test_breaker_notifies_once_and_reset(self):
        h = self.cfg["a"]
        C.edit_host("a", {"maint_win_task": True, "maint_dashboard": True}, "测试")
        self.cfg["a"] = C.active_hosts()[0]
        self.enterContext(mock.patch.object(winmaint, "ready", return_value=True))
        self.enterContext(mock.patch.object(hostcheck, "view", return_value=dict(win_ok=True, name="win", boot=1)))
        for n in range(2):
            t = self.hs.now()
            HM.begin(h["id"], by="boss", action="refresh_pause")
            e = C.maintenance_rows()["a"]
            self.send("add", "drain", e["override_target"], ["a"])
            e.update(state="executing", started=t, ticket_id="test", expires_at=t+300, issued=["drain"], holding=True)
            HM._save("a", e, t)
            with mock.patch.object(winmaint, "receipt", return_value=dict(nonce="test", phase="expired")):
                for _ in range(4):
                    e = self.tick()
            self.assertEqual(e["failures"], n+1)
        self.assertEqual(e["state"], "blocked")
        alerts = [c for c in self.notify.call_args_list if "连续失败" in str(c)]
        self.assertEqual(len(alerts), 1)
        with self.assertRaises(HM.Conflict):
            HM.begin("a", by="boss")
        self.assertTrue(HM.reset_breaker("a", by="boss")["can_reset"] is False)
        self.assertEqual(C.maintenance_rows()["a"]["last_error"], "expired")

    def test_idle_budget(self):
        hosts = [{"id": str(i), "status": fixtures.fake_status(host=str(i))} for i in range(100)]
        cfg = {h["id"]: dict(C.MAINT_DEFAULTS) for h in hosts}
        with mock.patch.object(state, "save_json") as save, mock.patch.object(hostcheck, "view") as observe, \
                mock.patch.object(self.hs.m, "simulate") as sim:
            self.assertEqual(HM.tick(hosts, cfg, self.hs.now()), [])
            for fn in (save, observe, sim, self.out):
                fn.assert_not_called()
