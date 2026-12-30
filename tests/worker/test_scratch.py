"""任务暂存预算。用隔离队列、真实容量快照和联合登记核对准入。"""
import json
from pathlib import Path
from unittest import mock

from labmon import agent, caps, collect, queuectl, state, users
from labmon.worker import pure
from tests import fixtures
from tests.sizes import LargeTest, MediumTest, SmallTest
from tests.worker import test_joint_worker as joint
from tests.worker.helpers import gpu_info, running_entry


class ScratchHintTest(SmallTest):
    def test_tail_only(self):
        for cmd in ("run", "run scratch=3", "run --scratch=4", "run # tmp=5", "run # scratch=0"):
            self.assertEqual(pure.job_hints(cmd)["scratch"], 0.0)
        for val in ("90", "1.25", "0.01"):
            item = queuectl.validate_line(f"task|run # cpus=1,scratch={val};io=heavy")
            self.assertEqual(item["job"]["scratch"], float(val))
        for val in ("", "-1", "nan", "inf", "1e2", "3GB", "1.2.3", "2 scratch=2", "0,scratch=1"):
            with self.assertRaisesRegex(queuectl.QueueError, "scratch"):
                queuectl.validate_line("task|run # scratch=" + val)

    def test_agent_registration_guard(self):
        host = dict(caps.CAP_PROFILES["personal_agent_mac"].cfg, id="synthetic", worker_home="/tmp/synthetic")
        with mock.patch.object(agent, "dispatch", return_value={"ok": True}) as dispatch:
            agent.worker_run_out(host, "add", ["root", "jobs"], scratch_unsupported="1")
        payload = dispatch.call_args.args[2]
        self.assertEqual(payload["args"], ["root", "jobs", "--scratch-unsupported", "1"])
        self.assertNotIn("scratch_unsupported", payload["opts"])

    def test_wait_codes(self):
        for code in ("scratch", "nofit_scratch"):
            self.assertEqual(pure.wait_state(dict(code=code)), code)
            self.assertIn("暂存", pure.WAIT_STATE_MAP[code]["why"])


class ScratchBudgetTest(MediumTest):
    def setUp(self):
        self.root = fixtures.isolated(self)
        self.hs = self.enterContext(fixtures.Hosts(self.root, LABMON_ROOTFS=str(self.root)))
        (self.root / "tmp").mkdir(exist_ok=True)
        self.w = self.hs.worker("h2")
        self.m, self.now = self.hs.m, self.hs.now()
        self.w.info = gpu_info("h2", 2)
        self.w.gp_ok = True
        self.q, = self.hs.queues({"q": ["next|true # scratch=90 vram=4 est_min=10"]}, "p")
        self.w.queue_durs([self.q])
        self.w.info["rootfs"] = dict(tmp_total_gb=200, tmp_effective_free_gb=176)
        self.w.disk_events(self.w.info, dict(tmp_stop_gb=20))
        self.r = self.w.prep(self.m.queue_req(self.q, self.m.next_jobs(self.q)[0]), self.now, {})
        self.x = self.w.as_job(self.r)

    def running(self, used=0):
        job = running_entry("first", "p", t0=self.now, root=str(self.root))
        job.update(scratch=90, _scratch_used=used, _scratch_free=176 - used)
        self.w._add_running(job, new=True)
        return job

    def test_budget_and_no_barrier(self):
        w = self.w
        self.assertEqual(self.x["scratch"], 90)
        self.assertIsNotNone(self.m.place(self.x, w.snapshot({}), self.now)[0])
        live = self.running()
        for used in (0, 50, 100):
            live.update(_scratch_used=used, _scratch_free=176 - used)
            w.info["rootfs"]["tmp_effective_free_gb"] = 176 - used
            s = w.snapshot({})
            self.assertEqual((s["scratch_room"], s["jobs"][0]["scratch"]), (176, max(90, used)))
            left = 156 - max(90, used)
            for need, code in ((157, "nofit_scratch"), (90, "scratch"), (left, None), (0, None)):
                r = dict(self.r, scratch=need, since=self.now - 7200, excl="gpu")
                result = w.place(r, s, launch=lambda *_: None)
                self.assertEqual(r["code"], code)
                self.assertFalse(s["holds"])
                if code:
                    self.assertFalse(result[1])
                    self.assertTrue(r["skip_reservation"])
                else:
                    self.assertIsNone(result)

    def test_free_rebounds_before_next_scan(self):
        w = self.w
        live = self.running()
        root = w.info["rootfs"]
        root["tmp_effective_free_gb"] = 86
        with mock.patch.object(self.m.disk, "scratch_used", return_value=90):
            w.sample_scratch(self.now)
            w._scratch_scan.join(5)
        # 扫完后、接收结果前删光文件，下一次目录采样尚未开始。
        root["tmp_effective_free_gb"] = 176
        w.sample_scratch(self.now + 1)
        self.assertEqual(live["_scratch_used"], 90)
        for free, room in ((176, 176), (86, 176), (56, 146), (210, 210)):
            root["tmp_effective_free_gb"] = free
            s = w.snapshot({})
            self.assertEqual((s["scratch_room"], s["scratch_margin"]), (room, 20))
            cards, _, res = self.m.place(self.x, s, self.now)
            self.assertEqual((cards is not None, res), (free == 210, False))
        del w.running[live["key"]]
        root["tmp_effective_free_gb"] = 86
        self.assertEqual(w.snapshot({})["scratch_room"], 86)

    def test_admit_bypasses_aged_waiter(self):
        self.running()
        for need in (90, 157):
            blocked = dict(self.r, since=self.now - 7200, scratch=need)
            other = dict(self.r, key="other", name="other", since=self.now, scratch=20)
            started = []
            def probe(r):
                return self.w.place(r, self.w.snapshot({}), launch=lambda job, cs: started.append(job["name"]))
            waits = self.m.admit([blocked, other], set(), self.m.POLICY, {}, self.now, probe)
            self.assertEqual(started, ["other"])
            self.assertEqual(len(waits), 1)
            self.assertNotIn("barrier", waits[0][2])
            self.assertFalse(self.w.excl_hold)

    def test_unknown_zero_and_adaptive(self):
        w = self.w
        for free, stop, margin, allowed in ((None, 0, 0, False), (8, 0, 0, True), (8, None, 2, False)):
            w.info["rootfs"] = dict(tmp_total_gb=8, tmp_effective_free_gb=free)
            w.disk_events(w.info, dict(tmp_stop_gb=stop))
            s = w.snapshot({})
            self.assertEqual(s["scratch_margin"], margin)
            cs, why, res = self.m.place(dict(self.x, scratch=8), s, self.now)
            self.assertEqual(cs is not None, allowed)
            if not allowed:
                self.assertEqual(s["code"], "nofit_scratch")
                self.assertFalse(res)
                if free is None:
                    self.assertIn("未知", why)
            self.assertIsNotNone(self.m.place(dict(self.x, scratch=0), s, self.now)[0])

    def test_sample_only_this_attempt(self):
        j = self.running()
        path = Path(self.m.scratch_dir("p", j["name"]))
        path.mkdir(parents=True, exist_ok=True)
        (path / "data").write_bytes(b"x" * 65536)
        w = self.w
        w.sample_scratch(self.now)
        w._scratch_scan.join(5)
        w.sample_scratch(self.now + 1)
        self.assertGreater(j["_scratch_used"], 0)
        self.assertIsNone(w._scratch_scan)
        w.sample_scratch(self.now + 120)
        self.assertIsNotNone(w._scratch_scan)
        w._scratch_scan.join(5)
        nxt = dict(j, pid=j["pid"] + 1, _scratch_used=0)
        w.running[j["key"]] = nxt
        w.sample_scratch(self.now + 121)
        self.assertEqual(nxt["_scratch_used"], 0)
        self.assertEqual(w.snapshot({})["jobs"][0]["scratch"], 90)

    def test_usage_skips_links_and_foreign_volume(self):
        path = self.root / "tmp" / "single"
        path.mkdir()
        other = self.root / "other"
        other.write_bytes(b"x" * 65536)
        (path / "link").symlink_to(other)
        (path / "hard").hardlink_to(other)
        disk = self.m.disk
        pace = disk.Pace(disk.LOCAL_IOPS)
        self.assertEqual(disk.scratch_used(str(path), self.now, pace, 0), 0)
        own = path / "own"
        own.write_bytes(b"x" * 65536)
        self.assertEqual(disk.scratch_used(str(path), self.now, pace, own.stat().st_ctime + 1), 0)
        self.assertGreater(disk.scratch_used(str(path), self.now, pace, 0), 0)
        with mock.patch.object(disk.os, "lstat", return_value=mock.Mock(st_dev=-1)):
            self.assertEqual(disk.scratch_used(str(path), self.now, pace, 0), 0)

    def test_locked_registration_and_retry(self):
        q = self.q
        jobs = Path(q["jobs_path"])
        for value, code in (("-1", 400), ("90", 409), ("0", None)):
            jobs.write_text(f"next|true # scratch={value}\n")
            if code is None:
                self.m.queue.check_pending_limits(q, None, True)
            else:
                with self.assertRaises(self.m.ops.ScratchError) as err:
                    self.m.queue.check_pending_limits(q, None, True)
                self.assertEqual(err.exception.code, code)
        jobs.write_text("next|true # scratch=90\n")
        mark = Path(q["state"]) / "next.failed"
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.touch()
        cfg = dict(project=q["project"], root=q["root"], jobs=q["jobs"], names=["next"], scratch_unsupported=True)
        result = self.m.ops.run_op("queue_retry", cfg)
        self.assertEqual(result["code"], 409)
        self.assertIn("scratch", result["error"])
        self.assertTrue(mark.exists())

    def test_restore_declaration_only(self):
        w, q = self.w, self.q
        j = running_entry("next", q["project"], root=q["root"], jobs=q["jobs"], t0=self.now + .25)
        j.update(q=q, scratch=90, _scratch_used=150)
        w._add_running(j, new=True)
        w.write_status([q], [], {}, w.policy(), {}, self.now)
        w.running.clear()
        w.load_prev()
        Path(q["jobs_path"]).write_text("next|true # scratch=1")
        with mock.patch.object(self.m.common, "alive", return_value=True):
            w.adopt(q, ("next", j["pid"], round(j["t0"]), w.host, None))
        restored, = w.running.values()
        self.assertEqual(restored["scratch"], 90)
        self.assertNotIn("_scratch_used", restored)
        self.assertEqual(w.snapshot({})["jobs"][0]["scratch"], 90)

    def status(self):
        w = self.w
        self.running(60)
        w.info["rootfs"]["tmp_effective_free_gb"] = 116
        w.shv = w._make_room(w.snapshot({}), [], self.now, None, set(), {}, None)
        w.write_status([self.q], [], {}, w.policy(), {}, self.now)
        return json.loads(Path(w.p.status).read_text())

    def test_scratch_cache_sources(self):
        fc = self.m.forecast
        lane = dict(key="q", kind="queue", project="p", allowed=None, since=self.now, jobs=[self.x])
        private = self.m.shared_room(self.w.snapshot({}), [], self.now, priv=fc._pack_priv([lane]))
        peer = self.status()
        local = fc.build_forecast_input(self.w, [], [], {}, self.now, self.w.policy())
        self.assertIn("scratch", local.next_anchors["capacity"])
        w = self.hs.worker("h1")
        w.info = dict(gpu_info(w.host, 2), rootfs=dict(tmp_effective_free_gb=200))
        w.shared_peers = lambda q: {self.w.host: {"take": True}}
        pol = dict(self.m.POLICY, pool="x", claim=[dict(pool="x", projects=None)])
        q = dict(self.q, shared="x")
        for view in (private, peer["shared_room"]):
            w.peer_st = {self.w.host: dict(peer, shared_room=view)}
            data = fc.build_forecast_input(w, [q], [], {}, self.now, pol)
            self.assertIn("scratch", data.next_anchors["capacity"])
            self.assertIn("scratch", data.next_anchors["rooms"][self.w.host])

    def test_room_fit_and_capability(self):
        st = self.status()
        v = st["shared_room"]
        self.assertEqual(len(v["jobs"][0]), 13)
        self.assertEqual(v["scratch"], {"0": 90})
        self.assertEqual(st["running"][0]["scratch"], 90)
        for capable in (True, False):
            src = dict(st, caps=[c for c in st["caps"] if capable or c != pure.SCRATCH_CAP])
            for s in (self.m.room_run_snap(src, self.now), self.m.fit_snapshot(src)):
                self.assertIsNone(self.m.host_ready_wait(s, self.x, self.now))
                self.assertIsNone(self.m.place(self.x, s, self.now)[0])
                self.assertEqual(s["code"], "scratch" if capable else "nofit_scratch")
                self.assertIsNotNone(self.m.place(dict(self.x, scratch=0), s, self.now)[0])
        self.assertNotEqual(self.m.room_key(v), self.m.room_key(dict(v, scratch={"0": 100})))
        self.assertNotEqual(self.m.room_key(v), self.m.room_key(dict(v, scratch_margin=0)))

    def test_fit_open(self):
        st = self.status()
        fit = self.m.FitHost(self.w.host, st, [], {})
        for need in (90, 157, 10):
            r, e, x = fit.req(self.q, "next", f"true # vram=4 scratch={need}", None)
            say, why = fit.open(r, e, x, self.now)
            self.assertEqual(fit.last_nofit, need == 157)
            if need == 10:
                self.assertIsNotNone(say)
                self.assertEqual(fit.S["jobs"][-1]["scratch"], 10)
            else:
                self.assertIsNone(say)
                self.assertIn("暂存", why)

    def test_projection_both_orders(self):
        st = self.status()
        h = dict(id=self.w.host, worker="auto", standalone=True)
        entry = fixtures.host_entry(h, st, now=self.now, pool_map={})
        hd = {"ok": True}
        collect._attach_worker_summary(h, hd, {h["id"]: entry})
        for order in ((True, False), (False, True)):
            for admin in order:
                out = users._clean_host(entry, set(), admin=admin)["status"]
                self.assertNotIn("shared_room", out)
                if admin:
                    self.assertEqual(out["room"]["scratch"], {"0": 90})
                else:
                    self.assertFalse({"scratch", "scratch_room", "scratch_margin"} & out["room"].keys())
                    self.assertNotIn("scratch", out["running"][0])
            self.assertEqual(entry["status"]["shared_room"]["scratch"], {"0": 90})

    def test_simulation_and_private_lane(self):
        jobs = [dict(self.x, name=str(i)) for i in range(2)]
        lane = dict(key="q", kind="queue", project="p", allowed=None, since=self.now, jobs=jobs, par=2)
        s = self.w.snapshot({})
        out, stuck = self.m.simulate(self.now, s, [lane], set())
        self.assertFalse(stuck)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[1]["t0"], out[0]["t1"])
        fc = self.m.forecast
        priv = fc._pack_priv([lane])
        v = self.m.shared_room(s, [], self.now, priv=priv)
        q, = fc._unpack_priv("h2", priv, self.m._RoomHost(v), self.now)
        self.assertEqual(q["_chunks"][0][1]["scratch"], 90)
        self.assertNotEqual(self.m.spec_key(self.x), self.m.spec_key(dict(self.x, scratch=0)))
        shared = dict(lane, run=[], hosts=["h2"])
        out, stuck = self.m.backlog_sched(self.now, [shared], {"h2": dict(v, priv=[])}, {}, self.m.POLICY)
        self.assertFalse(stuck)
        self.assertEqual(out[1]["t0"], out[0]["t1"])


class JointScratchTest(joint.JointWorkers, LargeTest):
    def forecast_status(self, w, peers):
        n, free = (2, 176) if w is self.a else (4, 2200)
        w.info = dict(gpu_info(w.host, n), rootfs=dict(tmp_effective_free_gb=free))
        w.gp_ok = True
        w.disk_events(w.info, dict(tmp_stop_gb=20))
        queues = w.registry()
        w.queue_durs(queues)
        w.peer_st = peers
        w.list_state(queues)
        pol = w.policy()
        w.forecast(queues, [], {}, self.now, pol)
        w.write_status(queues, [], {}, pol, {}, self.now)
        return json.loads(Path(w.p.status).read_text())

    def test_joint_scratch_cache(self):
        self.register("t0|true # vram=4 est_min=10", pools=["A", "B"])
        peer = self.forecast_status(self.b, {})
        w = self.a
        self.enterContext(mock.patch.object(self.m.pure, "backlog_host", return_value=w.host))
        self.forecast_status(w, {self.b.host: peer})
        queues = w.registry()

        def probe(dt, local, remote):
            w.info["rootfs"]["tmp_effective_free_gb"] = local
            # 同伴持续上报容量，心跳随快照更新，避免把断联混入容量变化。
            peer["t"] = self.now + dt
            peer["shared_room"]["scratch_room"] = remote
            w.forecast(queues, [], {}, self.now + dt, w.policy())
            self.assertFalse(w.forecast_diag["aborted"])
            return w.forecast_diag["reason"], w.forecast_diag["changed"]

        probe(1, 176, 2200)
        self.assertEqual(probe(61, 276, 2300), ("hit", []))
        # 首个暂存声明位于联合清单后排，不在请求头中。
        original = self.path.read_text()

        def reload_jobs(text):
            self.path.write_text(text)
            w.queue_durs(queues)
            w.list_state(queues)

        reload_jobs(original + "t1|true # vram=4 est_min=10 scratch=90\n")
        self.assertIn("todo", probe(62, 287, 2303)[1])
        self.assertEqual(w._plan_anchors["capacity"]["scratch"][0], 287)
        self.assertEqual(w._plan_anchors["rooms"][self.b.host]["scratch"][0], 2303)
        self.assertEqual(probe(123, 291, 2307), ("hit", []))
        self.assertEqual(probe(124, 319, 2307), ("changed", ["capacity"]))
        self.assertEqual(probe(185, 319, 2335), ("changed", ["peer_room"]))
        reload_jobs(original)
        self.assertEqual(probe(186, 319, 2335)[0], "changed")
        self.assertNotIn("scratch", w._plan_anchors["capacity"])
        self.assertNotIn("scratch", w._plan_anchors["rooms"][self.b.host])
        self.assertEqual(probe(247, 219, 2235), ("hit", []))
        w.info["rootfs"]["tmp_effective_free_gb"] = 10
        w.disk_events(w.info, dict(tmp_stop_gb=20))
        self.assertIn("disk_gate", probe(248, 10, 2235)[1])
        # 停止上报后，只有真正过期才改变分量。
        expiry = peer["t"] + self.m.STATUS_STALE_S
        w.forecast(queues, [], {}, expiry, w.policy())
        self.assertNotIn("component", w.forecast_diag["changed"])
        w.forecast(queues, [], {}, expiry + 1, w.policy())
        self.assertIn("component", w.forecast_diag["changed"])

    def test_joint_forecast_and_old_peer(self):
        self.register(*[f"t{i}|true # vram=4 est_min=10 scratch=90 excl=gpu" for i in range(10)], par=6, pools=["A", "B"])
        peer = self.forecast_status(self.b, {})
        with mock.patch.object(self.m.pure, "backlog_host", return_value=self.a.host):
            for capable in (True, False):
                advertised = [c for c in peer["caps"] if capable or c != pure.SCRATCH_CAP]
                st = self.forecast_status(self.a, {self.b.host: dict(peer, caps=advertised)})
                lane, = st["plan"]["lanes"]
                jobs = lane["jobs"]
                self.assertEqual(len(jobs), 10)
                first = min(j["t1"] for j in jobs)
                for w, want in ((self.a, 1), (self.b, 4 if capable else 0)):
                    rows = [j for j in jobs if j["host"] == w.host]
                    self.assertEqual(sum(j["t0"] < first for j in rows), want)
                    if w is self.a:
                        self.assertTrue(all(y["t0"] >= x["t1"] for x, y in zip(rows, rows[1:])))

    def test_mixed_consumer_write_guard(self):
        self.register("one|true # vram=4 scratch=90", pools=["A", "B"])
        snap = state.snapshot()
        target = dict(host=pure.DOMAIN, shared=pure.DOMAIN, joint=dict(id=self.rid))
        item = queuectl.validate_line("next|true # scratch=90 vram=4")
        project = self.q["project"]
        self.assertEqual(queuectl.job_limits(project, target, snap, [item]), {})
        peer = next(e for e in snap["hosts"] if e["id"] == self.b.host)
        peer["status"]["caps"].remove(pure.SCRATCH_CAP)
        with self.assertRaisesRegex(queuectl.QueueError, "scratch"):
            queuectl.job_limits(project, target, snap, [item])
        self.assertEqual(queuectl.job_limits(project, target, snap, [queuectl.validate_line("next|true")]), {})
        guard = queuectl.job_limits(project, target, snap)
        with self.assertRaisesRegex(self.m.ops._OpError, "scratch"):
            self.m.queue.check_pending_limits(self.q, None, guard["scratch_unsupported"])

    def test_full_small_disk_yields_no_more(self):
        self.register("next|true # vram=4 scratch=90 est_min=10 excl=gpu", pools=["A", "B"])
        small, large = self.a, self.b
        for w, n, free in ((small, 2, 176), (large, 4, 2200)):
            w.info = dict(gpu_info(w.host, n), rootfs=dict(tmp_effective_free_gb=free))
            w.gp_ok = True
            w.disk_events(w.info, dict(tmp_stop_gb=20))
        q, = large.registry()
        large.queue_durs([q])
        r = large.prep(self.m.queue_req(q, self.m.next_jobs(q)[0]), self.now, {})
        pol = large.policy()
        small.shq = {self.rid: {"take": True}}
        for occupied in (False, True):
            if occupied:
                j = running_entry("busy", "p", [small.info["gpus"][0]["uuid"]], t0=self.now, root=str(self.tmp))
                small._add_running(dict(j, scratch=90), new=True)
            small.shv = small._make_room(small.snapshot({}), [], self.now, None, set(), {}, None)
            small.write_status(small.registry(), [], {}, small.policy(), {}, self.now)
            large.peers(self.now, every=0)
            large.assign_pool_holds([r], {}, self.now, pol)
            reason = large._host_pref_yield(r, large.as_job(r), self.now)
            self.assertEqual(reason is None, occupied)
        s = large.snapshot({})
        for i in range(4):
            def launch(req, cs):
                s["jobs"].append(self.m.acct_job(large.as_job(req), cs, self.now, None, 16))
            self.assertIsNone(large.place(dict(r, name=f"task{i}"), s, launch=launch))
        self.assertEqual(len(s["jobs"]), 4)
