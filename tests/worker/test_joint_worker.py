"""联合清单跨池认领。使用临时共享盘、真实登记发布和看板下发。"""
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from labmon import config, joint, lease, overview, projects, state, store
from tests.fixtures import Hosts, add_account, usage_row
from tests.sizes import LargeTest, MediumTest
from tests.test_joint import JointBase
from tests.worker.helpers import gpu_info, running_entry, wait_job_done


class JointWorkers(JointBase):
    def configure(self, **kwargs):
        self.home = self.tmp / "home"
        self.home.mkdir(exist_ok=True)
        super().configure(**kwargs)

    def setUp(self):
        super().setUp()
        self.hosts = self.enterContext(Hosts(self.tmp))
        self.m = self.hosts.m
        self.a, self.b, self.c = (self.hosts.worker("node" + p) for p in "ABC")
        self.now = self.hosts.now()
        self.lease = self.home / lease.FILE
        state.save_json(self.lease, dict(holder=lease.ident(), renew=int(self.now) - 1, ttl=lease.TTL))
        Path(str(self.lease) + ".lock").touch()
        snap = {"hosts": [], "regs": []}
        for h in config.active_hosts():
            status = dict(t=self.now, host=h["id"], caps=list(self.m.CAPS))
            raw = ("\n" + overview.SEP + "\n").join([json.dumps(status), "", "", str(int(self.now)), "", "", "", "", ""])
            snap["hosts"].append(overview._host_entry(h, raw, None, False, None, state.state_dir(), self.now))
        state.save_json(state.state_dir() / "snapshot.json", snap)
        self.enterContext(mock.patch.object(joint, "_exchange", self.exchange))

    def exchange(self, home, req, *, snap=None):
        self.assertEqual(home, str(self.home))
        return self.m.queue.joint_update(req, lease.ident(), self.now + lease.TTL, self.hosts.now)

    def register(self, *lines, par=1, pools="auto"):
        self.path = self.root / "jobs.txt"
        state.write_atomic(self.path, f"# labmon: par={par}\n" + "\n".join(lines) + "\n")
        reg = joint.register("demo", str(self.root), self.path.name, pools)
        self.rid = reg["joint"]["id"]
        self.push()
        self.q, = self.a.registry()
        self.st = Path(self.q["state"])

    def push(self, pool_map=None):
        owners = {"owner": {"demo": "x", "other": "y"}}
        _, put = overview._to_worker([], self.now, owners, state.snapshot(), pool_map=pool_map)
        for h in config.active_hosts():
            w = self.hosts.ws.get(h["id"])
            if w:
                sched = put(h)["sched.json"]
                state.save_json(Path(w.p.sched), sched)

    def race(self, *names):
        barrier = threading.Barrier(len(names))
        def run(pair):
            w, name = pair
            q, = w.registry()
            barrier.wait(timeout=5)
            return self.m.claim_try(q, name, w.host, self.now)
        with ThreadPoolExecutor(max_workers=len(names)) as workers:
            return list(workers.map(run, zip((self.a, self.b, self.c), names)))


class JointDependencyTest(JointWorkers, MediumTest):
    def check_claim_order(self, par, *, claim_last=False):
        rows = ["b|true # after=a", "c|true # after=a"]
        rows.insert(2 if claim_last else 0, "a|true # after=prev")
        self.register(*rows, par=par)
        self.assertEqual(self.m.claim(self.q, "a", self.a.host, self.now)[0], 1)
        self.a.queue_durs([self.q])
        self.a.running["a"] = dict(running_entry("a", "demo", t0=self.now), q=self.q)
        self.a.list_state([self.q])
        q, = self.b.registry()
        self.b.queue_durs([q])
        self.b.peer_t = self.now
        self.b.peer_st = {self.a.host: {"t": self.now}}
        for peers in ([], [(self.a.host, 0, self.now, self.a.todo[0])]):
            with self.subTest(peer=bool(peers)):
                self.b.peer_todo = peers
                self.b.dep_state([q], self.now)
                self.assertEqual(len(self.b.dep_lanes), 1)
                lane, = self.b.todo
                for name, hints in self.b.qlists[q["key"]][1]:
                    if name == "a":
                        continue
                    req = dict(hints, project=q["project"], name=name)
                    self.assertEqual(self.b.dep_block(req, self.now)[0], "wait")
                    self.assertFalse(req.get("win_deadlock"))
                self.assertEqual(lane["jobs"], ["a", "b", "c"])
                self.assertEqual(lane["jobs"], self.a.todo[0]["jobs"])
                self.assertEqual(lane["claimed"], ["a"])
                self.assertNotIn("a", lane["deps"])
                self.assertIn("a", lane["requirements"])
                self.assertIn("a", lane["admission"])

    def test_parallel_claim_order(self):
        self.check_claim_order(2)

    def test_claim_beyond_parallel_window(self):
        self.check_claim_order(2, claim_last=True)

    def test_serial_claim_order(self):
        self.check_claim_order(1)

    def test_claim_overrides_terminal_until_release(self):
        self.register("a|true", "b|true # after=a")
        self.assertEqual(self.m.claim(self.q, "a", self.a.host, self.now)[0], 1)
        for worker, ext in ((self.a, "done"), (self.b, "failed")):
            with self.subTest(ext=ext):
                q, = worker.registry()
                worker.queue_durs([q])
                mark = self.st / ("a." + ext)
                mark.touch()
                worker.dep_state([q], self.now)
                mark.unlink()
                lane, = worker.todo
                self.assertEqual(lane["jobs"], ["a", "b"])
                self.assertEqual(lane.get("frozen", []), [] if worker is self.a else ["a"])
                self.assertEqual(worker.dep_idx[("demo", "a")], "pending")
                self.assertNotIn(("demo", "a"), worker.marks)

    def test_verify_overrides_terminal_in_place(self):
        self.register("a|true", "b|true # after=a", "c|true # after=b")
        self.st.mkdir(exist_ok=True, parents=True)
        (self.st / "b.verify").touch()
        self.a.queue_durs([self.q])
        for ext in ("done", "failed"):
            with self.subTest(ext=ext):
                mark = self.st / ("b." + ext)
                mark.touch()
                self.a.dep_state([self.q], self.now)
                mark.unlink()
                lane, = self.a.todo
                self.assertEqual(lane["jobs"], ["a", "b", "c"])
                self.assertEqual(lane["verify"], ["b"])
                self.assertIn("b", lane["deps"])
                self.assertEqual(self.a.dep_idx[("demo", "b")], "pending")
                self.assertNotIn(("demo", "b"), self.a.marks)


class JointWorkerTest(JointWorkers, LargeTest):
    def test_joint_recovery_preserves_parallel_fair_fields(self):
        self.register("one|true", "two|true", par=2)
        for i, name in enumerate(("one", "two")):
            fair = dict(pool="A", fair_owner="x", fair_charge=bool(i), fair_epoch="1")
            result = self.m.claim_try(self.q, name, self.a.host, self.now, fair=fair)
            self.assertEqual(result[0], 1)
        self.assertTrue(all(len(line.split()) == 9 for line in (self.st / "current").read_text().splitlines()))
        for cur in self.m.read_current(self.q["state"]):
            meta = self.m.queue.recover_fair(self.q, cur)
            self.assertEqual(meta["fair_charge"], cur[0] == "two")
            self.assertEqual(meta["fair_owner"], "x")
            self.assertFalse(self.m.queue.recover_fair(self.q, (*cur[:4], 2)))

    def test_single_attempt(self):
        self.register("one|true # gpus=0", pools=["A", "B"])
        self.assertFalse(self.c.registry())
        results = self.race("one", "one")
        self.assertCountEqual([(att, raced) for att, _, raced in results], [(1, False), (None, True)])
        self.assertEqual(json.loads((self.st / "attempts.json").read_text()), {"one": 1})
        cur, = self.m.read_current(self.q["state"])
        self.assertEqual(cur[1], 0)
        from labmon.worker.forecast import input as forecast_input
        bindings = {}
        self.assertEqual(forecast_input._claim_input(self.q, bindings), [cur])
        self.assertEqual(bindings[self.q["key"]]["run_pools"]["one"], "A" if cur[3] == self.a.host else "B")
        self.assertIn(cur[3], [self.a.host, self.b.host])
        self.assertTrue(self.m.confirm_claim(self.q, "one", cur[3], 1, 123))
        self.assertFalse(self.m.confirm_claim(self.q, "one", self.c.host, 1, 456))

    def test_peer_claim_releases_only_departed_reservation(self):
        self.register("one|true # excl=gpu", "two|true # excl=gpu", par=2)
        q, = self.b.registry()
        _, (one, two) = self.b.requests([q], False)
        self.b.excl_hold = {r["key"]: dict(cards=[card], until=None) for r, card in ((one, "a"), (two, "b"))}
        self.assertEqual(self.m.claim_try(self.q, "one", self.a.host, self.now)[0], 1)
        _, pending = self.b.requests([q], False)
        self.assertEqual([r["name"] for r in pending], ["two"])
        self.assertEqual(set(self.b.excl_hold), {two["key"]})

    def test_pending_claim_uses_host_quota(self):
        self.register("# labmon: per_host=1", "one|true", "two|true", par=3)
        self.assertEqual(self.m.claim_try(self.q, "one", self.a.host, self.now)[0], 1)
        self.assertTrue(self.m.claim_try(self.q, "two", self.a.host, self.now)[2])
        other, = self.b.registry()
        self.assertEqual(self.m.claim_try(other, "two", self.b.host, self.now)[0], 1)
        self.assertEqual({c[3] for c in self.m.read_current(self.q["state"])}, {self.a.host, self.b.host})

    def test_parallel_start_and_lower_limit(self):
        self.register("left|true # after=three", "right|true # afterany=three", "one|true", "two|true", "three|true", par=2)
        self.a.queue_durs([self.q])
        self.a.dep_state([self.q], self.now)
        _, reqs = self.a.requests([self.q], True)
        self.assertEqual([r["name"] for r in reqs if not r.get("_window_report")], ["one", "two"])
        results = self.race("one", "two", "three")
        self.assertEqual(sum(bool(a) for a, _, _ in results), 2)
        cur = self.m.read_current(self.q["state"])
        self.assertEqual([c[1] for c in cur], [0, 0])
        state.write_atomic(self.path, self.path.read_text().replace("par=2", "par=1"))
        name, _, _, host, att = cur[0]
        self.assertTrue(self.m.settle(self.q, name, 0, host, att))
        self.assertTrue(self.m.claim_try(self.q, name, self.a.host, self.now)[2])
        self.assertEqual(len(self.m.read_current(self.q["state"])), 1)

    def test_recheck_lease_lock_and_revoked_grant(self):
        self.register("one|true # gpus=0", "two|true # gpus=0")
        def blocked():
            files = [self.st / k for k in ("current", "attempts.json")]
            before = [f.read_bytes() for f in files]
            self.assertIsNone(self.m.claim_try(self.q, "two", self.a.host, self.now)[0])
            self.assertEqual(before, [f.read_bytes() for f in files])
        with mock.patch.object(self.m.osutil, "lock_file", side_effect=OSError("锁不可用")):
            blocked()
        with mock.patch.object(self.m.queue, "reg_lock", side_effect=OSError("登记锁不可用")) as lock:
            blocked()
            self.assertTrue(lock.call_args.kwargs["required"])
        before = self.lease.read_text()
        state.save_json(self.lease, dict(holder=lease.ident(), renew=1, ttl=1))
        blocked()
        state.write_atomic(self.lease, before)
        for path in (self.st / "current", self.st / "attempts.json", Path(self.q["file"])):
            text = path.read_text()
            state.write_atomic(path, "损坏")
            blocked()
            state.write_atomic(path, text)
        with joint.change(pools={"A"}):
            blocked()
            r = self.m.queue_req(self.q, self.m.next_jobs(self.q)[0])
            self.assertIsNotNone(self.a.start(self.q, r, []))
            self.assertFalse(self.a.running)
        blocked()
        self.push()
        fresh, = self.a.registry()
        self.assertGreater(fresh["generation"], self.q["generation"])
        self.assertEqual(self.m.claim_try(fresh, "one", self.a.host, self.now)[0], 1)

    def test_authorization_cannot_fall_back_to_domain(self):
        self.register("one|true # gpus=0", pools=["A", "B"])
        with mock.patch.object(self.m.common, "CAPS", []):
            self.assertFalse(self.a.registry())
            self.assertIsNone(self.m.claim(self.q, "one", self.a.host, self.now)[0])
        with joint.change(pools={"A"}, deleted={"A"}):
            pass
        self.assertFalse(self.a.registry())
        self.assertIsNone(self.m.claim(self.q, "one", self.a.host, self.now)[0])
        self.push()
        self.assertFalse(self.a.registry())
        q, = self.b.registry()
        self.assertEqual(self.m.claim(q, "one", self.b.host, self.now)[0], 1)

    def test_frozen_verify_and_late_result(self):
        self.register("one|true # gpus=0", "two|true # gpus=0 after=one", "three|true # gpus=0 afterany=one")
        self.assertEqual(self.m.claim(self.q, "one", self.a.host, self.now)[0], 1)
        q, = self.b.registry()
        self.b.peer_st = {self.a.host: {"t": self.now + 3600, "running": []}}
        self.assertEqual(self.b.shared_round(q, self.m.list_jobs(q)), (None, []))
        cfg = dict(root=q["root"], jobs=q["jobs"], project="demo", shared=True, force=True, names=["one"])
        for op in ("queue_retry", "queue_rm"):
            self.assertEqual(self.m.ops.run_op(op, cfg)["code"], 409)
        self.assertTrue(self.m.claim_try(q, "two", self.b.host, self.now)[2])
        self.b.gone = {self.a.host}
        self.b.shared_round(q, self.m.list_jobs(q))
        self.assertTrue((self.st / "one.verify").exists())
        self.b.queue_durs([q])
        self.b.dep_state([q], self.now)
        for any_ok in (True, False):
            self.assertFalse(self.b.dep_met(("demo", "one", any_ok)))
        self.assertTrue(self.m.ops.run_op("queue_retry", dict(cfg, force=False))["ok"])
        self.assertEqual(self.m.claim(q, "one", self.b.host, self.now)[0], 2)
        (self.st / "one.a1.rc").write_text("1")
        self.assertFalse(self.m.settle(q, "one", 0, self.a.host, 1, [(".failed", "旧结果")]))
        self.assertTrue(self.m.settle(q, "one", 0, self.b.host, 2, [(".done", "")]))
        self.assertFalse((self.st / "one.failed").exists())
        self.assertTrue((self.st / "one.done").exists())

    def test_offline_requires_matching_exit_code(self):
        self.register("one|true # gpus=0")
        self.assertEqual(self.m.claim(self.q, "one", self.a.host, self.now - 600)[0], 1)
        q, = self.b.registry()
        for suffix, code in (("a2", "0"), ("a1", "")):
            (self.st / ("one." + suffix + ".rc")).write_text(code)
            self.b.shared_round(q, self.m.list_jobs(q))
            self.assertEqual(len(self.m.queue.joint_current(q)), 1)
        (self.st / "one.a1.rc").write_text("0")
        self.b.shared_round(q, self.m.list_jobs(q))
        self.assertTrue((self.st / "one.done").exists())
        self.assertFalse(self.m.queue.joint_current(q))

    def test_unconfirmed_launch_keeps_window(self):
        self.register("one|while [ ! -f release ]; do sleep 0.05; done # gpus=0", "two|true # gpus=0")
        with mock.patch.object(self.a, "_confirm_start", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.a.tick([self.q], True)
        child, = self.a._procs.values()
        try:
            self.assertIsNone(child.poll())
            restarted = self.hosts.worker(self.a.host)
            q, = restarted.registry()
            other, = self.b.registry()
            (self.st / "one.a2.rc").write_text("0")
            for code in (None, "", "--1"):
                if code is not None:
                    (self.st / "one.a1.rc").write_text(code)
                restarted.shared_round(q, self.m.list_jobs(q))
                self.assertIsNone(self.m.claim(other, "two", self.b.host, self.now)[0])
                cur, = self.m.queue.joint_current(q)
                self.assertEqual((cur[0], cur[1], cur[4]), ("one", 0, 1))
                self.assertFalse((self.st / "one.verify").exists())
        finally:
            (self.root / "release").touch()
            child.wait(timeout=10)
        restarted.shared_round(q, self.m.list_jobs(q))
        self.assertTrue((self.st / "one.done").exists())
        self.assertEqual(self.m.claim(other, "two", self.b.host, self.now)[0], 1)

    def test_unconfirmed_manual_retry(self):
        from labmon import queuectl
        self.register("one|true # gpus=0", "two|true # gpus=0")
        self.assertEqual(self.m.claim(self.q, "one", self.a.host, self.now)[0], 1)
        self.enterContext(mock.patch.object(queuectl.LK.SSHLink, "op", side_effect=self.local_op))
        args = (None, "demo", "domain", "jobs.txt", ["one"])
        with self.assertRaises(queuectl.QueueError):
            queuectl.retry_jobs(*args, force=True)
        restarted = self.hosts.worker(self.a.host)
        q, = restarted.registry()
        restarted.shared_round(q, self.m.list_jobs(q))
        listing = queuectl.ls_queues(None, "demo", host="domain")
        self.assertTrue(listing["queues"][0]["rows"][0]["pending_start"])
        self.assertIn("启动未决", listing["out"])
        with self.assertRaisesRegex(queuectl.QueueError, "确认.*退出"):
            queuectl.retry_jobs(*args)
        with self.assertRaises(queuectl.QueueError):
            queuectl.rm_jobs(*args, force=True)
        self.assertIsNone(self.m.claim(q, "two", self.a.host, self.now)[0])
        code = self.st / "one.a1.rc"
        code.write_text("0")
        with self.assertRaisesRegex(queuectl.QueueError, "已收到本次退出码"):
            queuectl.retry_jobs(*args, force=True)
        code.unlink()
        result = queuectl.retry_jobs(*args, force=True)
        self.assertEqual(result["forced"][0]["attempt"], "a1")
        self.assertFalse(self.m.queue.joint_current(q))
        self.assertEqual(self.m.claim(q, "two", self.a.host, self.now)[0], 1)
        self.assertFalse(self.m.settle(q, "one", 0, self.a.host, 1, [(".done", "")]))

    def test_restart_before_first_status(self):
        self.register("one|true # gpus=0", "two|true # gpus=0")
        self.assertEqual(self.m.claim(self.q, "one", self.a.host, self.now)[0], 1)
        self.assertTrue(self.m.confirm_claim(self.q, "one", self.a.host, 1, 99991))
        state.save_json(Path(self.a.p.sched), {"pool": "B", "claim": []})
        w = self.hosts.worker(self.a.host)
        q, = w.registry()
        self.assertTrue(q["drain"])
        with mock.patch.object(self.m.common, "alive", return_value=None):
            self.assertEqual(w.shared_round(q, self.m.list_jobs(q)), (None, []))
        self.assertFalse((self.st / "one.verify").exists())
        with mock.patch.object(self.m.common, "alive", return_value=True):
            self.assertEqual(w.shared_round(q, self.m.list_jobs(q)), (None, []))
        j, = w.running.values()
        self.assertEqual((j["pool"], j["generation"], j["attempt"]), ("A", self.q["generation"], 1))
        self.assertIsNone(self.m.claim(q, "two", w.host, self.now)[0])
        w.running.clear()

    def test_launch_restart_after_revocation_and_proxy(self):
        self.register("one|true # gpus=0", "two|true # gpus=0")
        self.a.tick(self.a.registry(), True)
        self.assertEqual(wait_job_done(self.a, self.q, "one"), "0")
        st = json.loads(Path(self.a.p.status).read_text())
        self.assertTrue(self.m.consumes(st, "domain", "demo", joint=self.q["joint"]))
        self.assertEqual(st["running"][0]["pool"], "A")
        state.save_json(Path(self.a.p.sched), {"pool": "B", "claim": []})
        restarted = self.hosts.worker(self.a.host)
        drain, = restarted.registry()
        self.assertTrue(drain["drain"])
        restarted.tick([drain], True)
        self.assertTrue((self.st / "one.done").exists())
        self.assertFalse(self.m.read_current(self.q["state"]))
        r = json.loads(Path(restarted.p.usage).read_text())
        self.assertEqual((r["pool"], r["generation"], r["attempt"]), ("A", self.q["generation"], 1))
        self.assertFalse(restarted.registry())
        q, = self.b.registry()
        self.assertEqual(self.m.claim(q, "two", self.b.host, self.now)[0], 1)
        (self.st / "two.a1.rc").write_text("0")
        qc, = self.c.registry()
        self.c.gone = {self.b.host}
        self.c.shared_round(qc, self.m.list_jobs(q))
        proxy = json.loads(Path(self.b.p.usage).read_text())
        self.assertEqual((proxy["pool"], proxy["proxy"], proxy["joint"]), ("B", self.c.host, self.rid))

    def prep(self, w, ngpu=1, gb=48):
        w.info = gpu_info(w.host, ngpu, total_mb=gb * 1024)
        q, = w.registry()
        _, reqs = w.requests([q], False, pol=w.policy())
        r, = reqs
        w.queue_durs([q])
        return w.prep(r, self.hosts.now(), {})

    def test_floor_history_and_fit(self):
        self.register("one|true # vram=30 tag=train")
        w = self.a
        self.assertTrue(self.prep(w, gb=11)["stall"])
        for peak in (4, 40):
            w.hist = [usage_row("one", "demo", self.now - 600, self.now - 5, tag="train", gpus=["card"],
                                vram_peak=peak * 1024, vram_card_peak=peak * 1024)]
            r = self.prep(w, gb=11)
            self.assertAlmostEqual(r["est"]["vram"], peak * 1.1)
            self.assertTrue(r["stall"])
            self.assertIsNotNone(w.place(r, w.snapshot({})))
            host, q, cmd = self.m.list_row(self.m.known_lists(w.p), "one", "demo")
            self.assertEqual(host, "domain")
            fh = self.m.FitHost(w.host, {"info": w.info, "gpu_procs_ok": True}, w.hist, {})
            self.assertIsNone(fh.open(*fh.req(q, "one", cmd, None), self.now)[0])
            self.assertTrue(fh.last_nofit)
        self.assertFalse(self.prep(self.b)["stall"])

    def test_missing_vram_or_model_restriction(self):
        self.register("one|true")
        self.assertIn("vram", self.prep(self.a)["stall"])
        state.write_atomic(self.path, "one|true # gpu=ModelX vram=4\n")
        self.assertIn("型号", self.prep(self.a)["stall"])

    def test_joint_four_card_reservation_with_busy_pair(self):
        self.register("job_x|true # gpus=4 vram=10 est_min=60", pools=["A", "B"])
        pools = config.pools()
        pools["A"]["max_job_min"], pools["B"]["max_job_min"] = 10, 180
        self.push(pools)
        self.assertEqual(self.prep(self.a, 2)["code"], "job_too_long")
        w = self.b
        r = self.prep(w, 4)
        r["since"] -= 3600
        cards = [c["uuid"] for c in w.info["gpus"]]
        w._add_running(running_entry("job_y", "proj_b", cards[:2], t0=self.now, est_min=2, excl="gpu"), new=True)
        pol = w.policy()
        w.assign_pool_holds([r], {}, self.now, pol)
        self.assertEqual(r["wait_pool"], "B")
        out = self.m.admit([r], set(), pol, {}, self.now, lambda x: w.place(x, w.snapshot({})), holds=w.excl_hold)
        self.assertTrue(out[0][2]["barrier"])
        self.assertEqual(r["code"], "xgpu_wait")
        self.assertCountEqual(w.excl_hold[r["key"]]["cards"], cards)

    def test_multicard_and_single_reservation(self):
        self.register("one|true # vram=30 gpus=2")
        for w, n, gb in ((self.a, 1, 48), (self.b, 2, 11)):
            r = self.prep(w, n, gb)
            r["since"] -= 7200
            self.assertTrue(r["stall"])
            pol = w.policy()
            w.assign_pool_holds([r], {}, self.now, pol)
            out = self.m.admit([r], set(), pol, {}, self.now, lambda x: w.place(x, w.snapshot({})))
            self.assertFalse(out[0][2].get("barrier"))
            self.assertFalse(w.excl_hold)
            self.assertFalse(r.get("wait_pool"))
        r = self.prep(self.c, 2)
        self.c.assign_pool_holds([r], {}, self.now, self.c.policy())
        self.assertEqual(r["wait_pool"], "C")
        cards, _, _ = self.m.place(self.c.as_job(r), self.c.snapshot({}), self.now)
        self.assertEqual(len(cards), 2)

    def peer(self, w, gb):
        r = self.prep(w, 2, gb)
        w.gp_ok = True
        w.shv = w._make_room(w.snapshot({}), [], self.now, None, set(), {}, None)
        w.shq = {self.rid: {"take": True}}
        w.write_status([r["q"]], [], {}, w.policy(), {}, self.now)
        return json.loads(Path(w.p.status).read_text())

    def forecast_status(self, w, peers):
        w.gp_ok = True
        w.info = gpu_info(w.host, 1, total_mb=48000)
        queues = w.registry()
        w.queue_durs(queues)
        w.peer_st = peers
        w.list_state(queues)
        pol = w.policy()
        w.forecast(queues, [], {}, self.now, pol)
        w.write_status(queues, [], {}, pol, {}, self.now)
        return json.loads(Path(w.p.status).read_text())

    def test_joint_forecast_and_budget(self):
        self.register(*[f"item{i}|true # vram=4 est_min=10 excl=gpu" for i in range(10)], par=2, pools=["A", "B"])
        peer = self.forecast_status(self.b, {})
        with mock.patch.object(self.m.pure, "backlog_host", return_value=self.a.host):
            solo = self.forecast_status(self.a, {})
            self.assertEqual({j["host"] for j in solo["plan"]["lanes"][0]["jobs"]}, {self.a.host})
            st = self.forecast_status(self.a, {self.b.host: peer})
        ln, = st["plan"]["lanes"]
        self.assertEqual(ln["joint"], self.rid)
        self.assertEqual({j["host"] for j in ln["jobs"]}, {self.a.host, self.b.host})
        self.assertEqual(len(ln["jobs"]), 10)
        self.assertTrue(st["plan_meta"]["complete"])
        with mock.patch.object(self.m.common, "FORECAST_BUDGET_S", 0):
            st = self.forecast_status(self.b, {self.a.host: st})
        self.assertFalse(st["plan_meta"]["complete"])
        self.assertEqual(st["plan_meta"]["stale_reason"], "budget")

    def test_worker_to_pool_without_prediction(self):
        from labmon import pool
        self.register("one|true # gpus=2 vram=80", pools=["A", "B"])
        hosts = []
        for w, cfg in zip((self.a, self.b), config.active_hosts()):
            st = self.forecast_status(w, {})
            self.assertEqual(st["todo"][0]["requirements"]["one"], [2, 80])
            raw = ("\n" + overview.SEP + "\n").join([json.dumps(st), "", "", str(int(self.now)), "", "", "", "", ""])
            entry = overview._host_entry(cfg, raw, None, False, None, state.state_dir(), self.now)
            overview._annotate(entry, cfg, [], {}, {}, self.now)
            hosts.append(entry)
        data = pool.tick(hosts, [], self.now)
        self.assertEqual(data["unique_queued"], 1)
        for p in data["pools"][:2]:
            q = p["queue"]
            self.assertEqual((q["queued_total"], q["joint_eligible"]), (0, 1))
            item, = q["items"]
            self.assertEqual(item["nofit_reason"], "nofit")
            self.assertIn("80 GiB", item["why"])
            self.assertIsNone(item["start"])
            self.assertEqual(item["state"], "nofit")
        hosts[1]["worker_up"] = False
        pending, = pool.pool_queue_all("A", config.pools()["A"], dict(hosts=hosts))
        self.assertEqual((pending["state"], pending["nofit_reason"]), ("other", "offline"))

    def test_model_rejected_on_registration(self):
        self.register("first|true # timeout_min=5 vram=2", pools=["A", "B"])
        self.a.queue_durs([self.q])
        self.a.list_state([self.q])
        self.assertEqual(self.a.todo[0]["timeouts"], {"first": 5})
        state.write_atomic(self.path, "first|true # gpu=ModelX vram=2\n")
        with self.assertRaisesRegex(self.m.ops.ScratchError, "型号"):
            self.m.queue.check_pending_limits(self.q, None, joint=True)

    def test_model_rejected_before_append_and_retry(self):
        from labmon import queuectl
        self.register("one|true # gpus=0")
        self.enterContext(mock.patch.object(queuectl.LK.SSHLink, "op", side_effect=self.local_op))
        args = (None, "demo", "domain", self.path.name)
        before = self.path.read_text()
        bad = "bad|true # gpu=ModelX gpus=1 vram=4 est_min=5"
        with self.assertRaisesRegex(queuectl.QueueError, "型号"):
            queuectl.add_jobs(*args, ["ok|true # vram=4", bad])
        self.assertEqual(self.path.read_text(), before)
        queuectl.add_jobs(*args, [bad.replace("gpu=ModelX ", "")])
        self.assertIn("bad|", self.path.read_text())
        state.write_atomic(self.path, before + bad + "\n")
        mark = self.st / "bad.failed"
        mark.touch()
        with self.assertRaisesRegex(queuectl.QueueError, "型号"):
            queuectl.retry_jobs(*args, ["bad"])
        self.assertTrue(mark.exists())

    def test_joint_spec_to_pool(self):
        from labmon import pool
        self.register("big|true # vram=24", "missing|true", pools=["A", "B"])
        # 登记时已拒绝型号限制。手改清单仍要在池页解释原因。
        state.write_atomic(self.path, self.path.read_text() + "model|true # gpu=ModelX vram=4\n")
        hosts = []
        for w in (self.a, self.b):
            st = self.forecast_status(w, {})
            st["room"]["vram_cap"] = {st["info"]["gpus"][0]["uuid"]: 16 * 1024}
            hosts.append(dict(id=w.host, status=st, worker_up=True, home=str(self.home)))
        for entry in pool.tick(hosts, [], self.now)["pools"][:2]:
            items = {r["name"]: r for r in entry["queue"]["items"]}
            self.assertEqual(items["big"]["joint_status"], "nofit")
            self.assertIn("型号", items["model"]["why"])
            self.assertEqual(items["missing"]["nofit_reason"], "profile")

    def test_component_proxy_only_receives_specs(self):
        self.register("left|true # vram=4 est_min=10 excl=gpu", pools=["A", "B"])
        other = self.root / "other.txt"
        state.write_atomic(other, "right|echo synthetic # vram=30 est_min=10 excl=gpu\n")
        from labmon import queuectl
        state.write_atomic(other.with_suffix(".env"), queuectl.build_env_text(other.name)[0])
        right = joint.register("demo", str(self.root), other.name, ["B", "C"])["joint"]["id"]
        self.push()
        self.assertEqual([q["key"] for q in self.a.registry()], [self.rid])
        with mock.patch.object(self.m.pure, "backlog_host", return_value=self.a.host):
            peer = self.forecast_status(self.b, {})
            self.assertNotIn("synthetic", json.dumps(peer["shared_room"]["joint_lanes"]))
            st = self.forecast_status(self.a, {self.b.host: peer})
        by = {ln["joint"]: ln for ln in st["plan"]["lanes"]}
        self.assertEqual(set(by), {self.rid, right})
        self.assertTrue(by[right]["proxy"])
        self.assertEqual(by[right]["jobs"][0]["host"], self.b.host)
        self.assertFalse(any(q["key"] == right for q in self.a.registry()))

    def test_reservation_uses_eligible_peer_only(self):
        self.register("one|true # vram=30 gpus=2 exclusive=gpu")
        w = self.a
        r = self.prep(w, 2)
        r["since"] -= 7200
        w._add_running(running_entry("busy", "other", [w.info["gpus"][0]["uuid"]], t0=self.now), new=True)
        w.peer_st = {self.b.host: self.peer(self.b, 11), self.c.host: self.peer(self.c, 48)}
        pol = w.policy()
        st = w.peer_st[self.c.host]
        pk, _ = self.m.pool_hold_key(self.q, "one")
        self.assertTrue(self.m.host_can_hold(st, "domain", "demo", pk, "one", now=self.now, joint_q=self.q))
        self.assertEqual(self.m.host_ready_wait(self.m.room_run_snap(st, self.now), w.as_job(r), self.now), (0, 0))
        w.assign_pool_holds([r], {}, self.now, pol)
        self.assertEqual((r.get("no_hold"), r.get("wait_pool")), (self.c.host, "C"))
        self.assertIsNotNone(w.place(r, w.snapshot({})))
        self.assertFalse(w.excl_hold)
        low = self.prep(self.b, 2, 11)
        self.b.assign_pool_holds([low], {}, self.now, self.b.policy())
        self.assertFalse(low["wait_pool"])
        self.assertEqual(self.m.queue._read_wait(self.q)["one"]["pool"], "C")
        w.peer_st[self.c.host]["gate"]["on"] = True
        w.assign_pool_holds([r], {}, self.now, pol)
        self.assertEqual(r["wait_pool"], "A")
        self.assertFalse(r.get("no_hold"))

        # 已知原预约机临时盘受限，即使同代清单尚未传到，也不等传播宽限。
        w._tmp_failed()
        self.c.peer_st = {w.host: {"disk_gate": w.disk_gate}}
        healthy = self.prep(self.c, 2)
        self.c.assign_pool_holds([healthy], {}, self.now, self.c.policy())
        self.assertEqual(healthy["wait_pool"], "C")
        self.assertFalse(healthy.get("no_hold"))

    def test_unique_wait_and_non_owner_launch(self):
        add_account("u2", "user")
        projects.put_config("other", 'id = "other"\n', owner="u2")
        self.register("one|true # vram=6 exclusive=gpu")
        rows = []
        for w in (self.a, self.b):
            r = self.prep(w)
            pol = w.policy()
            j = running_entry("busy", "other", [w.info["gpus"][0]["uuid"]], t0=self.now)
            w._add_running(j, new=True)
            w.assign_pool_holds([r], {}, self.now, pol)
            rows.append((w, r, pol, j))
        self.assertEqual([r.get("wait_pool") for _, r, _, _ in rows], ["A", "A"])
        self.assertEqual(rows[1][1]["no_hold"], self.a.host)
        self.assertFalse(self.m.wait_gpu_projs([rows[0][1]]))
        self.hosts.advance(20)
        for w, r, pol, j in rows:
            active, w._joint_since = w.competition(self.hosts.now(), pol, [r])
            w.update_cspans(self.hosts.now(), active)
            self.assertEqual(active, w is self.a)
            self.assertEqual(bool(j["use"]["c_spans"]), w is self.a)
        self.b.running.clear()
        self.assertIsNone(self.b.place(rows[1][1], self.b.snapshot({})))
        self.assertEqual(wait_job_done(self.b, self.q, "one"), "0")
        self.assertFalse(self.a.is_contended(self.hosts.now(), rows[0][2], [rows[0][1]]))
        self.b.finish(self.q["key"])
        self.assertEqual(json.loads(Path(self.b.p.usage).read_text())["pool"], "B")

    def test_joint_wait_short_job_finishes_before_next_tick(self):
        add_account("u2", "user")
        projects.put_config("other", 'id = "other"\n', owner="u2")
        self.register("one|true # vram=6 exclusive=gpu")
        w = self.a
        r = self.prep(w)
        pol = w.policy()
        gpu = w.info["gpus"][0]
        busy = running_entry("busy", "other", [gpu["uuid"]], t0=self.now)
        w._add_running(busy, new=True)
        w.assign_pool_holds([r], {}, self.now, pol)
        w._contended, w._joint_since = w.competition(self.now, pol, [r])
        self.assertEqual((w._contended, w._joint_since), (True, self.now))
        w.update_cspans(self.now, w._contended)
        w.running.pop(busy["key"])
        Path(self.m.SLOTS).mkdir(exist_ok=True, parents=True)

        def short(name, claim=False):
            key = "slot:" + name
            w.grant(dict(kind="slot", key=key, id=name, pid=os.getpid(), project="other", name=name, ngpu=1,
                         vram=6, ram=1, cpus=1, excl="gpu", tag=None, est={"vram": 6, "ram": 1, "cpus": 1}), [gpu])
            if claim:
                self.assertEqual(self.m.claim_try(self.b.registry()[0], "one", self.b.host, self.hosts.now())[0], 1)
            self.hosts.advance(5)
            w.finish(key)
            return json.loads(Path(w.p.usage).read_text().splitlines()[-1])

        rec = short("first")
        self.assertEqual(rec["c_spans"], [[rec["t0"], rec["t0"] + 5]])
        self.assertEqual(rec["c_gpu_s"], 5)
        w._add_running(running_entry("one", "demo", ["second-card"], t0=self.hosts.now()), new=True)
        rec = short("running", claim=True)
        self.assertEqual(rec["c_spans"], [[rec["t0"], rec["t0"] + 5]])
        self.assertEqual(rec["c_gpu_s"], 5)
        w.running.clear()
        rec = short("second")
        self.assertEqual(rec["c_spans"], [])
        self.assertEqual(rec.get("c_gpu_s", 0), 0)

    def test_pool_priority_and_history(self):
        self.register("one|true # vram=6")
        projects.put_config("other", 'id = "other"\n', owner="u0")
        pm = config.pools()
        pm["B"]["admin_priority"] = True
        self.push(pm)
        for w in (self.a, self.b):
            r = self.prep(w)
            self.assertEqual(w.policy().get("owner_projects", []), [] if w is self.a else ["other"])
            other = dict(r, project="other", key="other", name="other", q={})
            use = {"demo": 1, "other": 10}
            order = self.m.admit([r, other], set(), w.policy(), use, self.now, lambda _: ("忙", True), cuse=use)
            self.assertEqual(order[0][0]["project"], "demo" if w is self.a else "other")
        q = self.q
        j = running_entry("one", "demo", ["card"], t0=self.now - 60, root=q["root"], jobs=q["jobs"])
        j.update(pool="A", generation=q["generation"], joint=q["key"], attempt=3)
        j["use"].update(gpu_s=60, gpu_t=self.now, c_spans=[[self.now - 60, self.now]], c_gpu_s=60)
        rec = self.b.usage_rec(j, "0", None, False, now=self.now)
        self.b.hist = [rec]
        self.assertTrue(all(x["demo"] > 0 for x in self.b.hist_share(self.now, 3600, (), "A")))
        self.assertEqual(self.b.hist_share(self.now, 3600, (self.b.host,), "B"), ({}, {}))
        overview._keep_usage(state.state_dir(), self.b.host, [rec], self.now, {})
        (_, row), = store.query_usage(project="demo")
        self.assertEqual((row["pool"], row["generation"], row["attempt"], row["c_gpu_s"]), ("A", q["generation"], 3, 60))

    def priority(self, pool="B"):
        pm = config.pools()
        pm[pool]["admin_priority"] = True
        self.push(pm)

    def test_preference_wait_and_scope(self):
        self.register("one|true # vram=6")
        self.priority()
        a, b = self.a, self.b
        r = self.prep(b)
        pol = b.policy()
        peer = self.peer(a, 48)
        b.peer_st = {a.host: peer}
        r["since"] = self.now - 29.99
        def attempt():
            return b.place(r, b.snapshot({}), launch=lambda *_: None, pol=pol)
        why, blocked = attempt()
        self.assertFalse(blocked)
        self.assertNotIn(a.host, why)
        for code in (self.m.pure.CANARY_WAIT, "job_time_unknown", "job_too_long"):
            peer["waiting"] = [dict(root=self.q["root"], queue=self.q["jobs"], name="one", code=code)]
            self.assertIsNone(attempt())
        peer["waiting"] = []
        self.assertEqual(attempt(), (why, False))
        b.peer_st = {self.c.host: self.peer(self.c, 48)}
        self.assertEqual(attempt(), (why, False))
        self.assertEqual(r["since"], self.now - 29.99)
        r["since"] = self.now - 30
        self.assertIsNone(attempt())
        r["since"] = self.now
        b.peer_st[a.host] = peer
        for key, value in (("caps", [c for c in peer["caps"] if c != "hpref1"]),
                           ("share", {"pool": "A"})):
            b.peer_st[a.host] = dict(peer, **{key: value})
            self.assertIsNone(attempt())
            self.assertTrue(self.m.consumes(b.peer_st[a.host], "domain", "demo", joint=self.q["joint"]))
        for st in (dict(peer, t=self.now - 999), dict(peer, joint_scope={}), self.peer(a, 3),
                   dict(peer, shared_lists=[dict(peer["shared_lists"][0], drain=True)]),
                   dict(peer, overrides=[{"kind": "drain"}]), dict(peer, gate={"on": True})):
            b.peer_st = {a.host: st}
            self.assertIsNone(attempt())
        normal = self.prep(a, 4)
        a.peer_st = {b.host: self.peer(b, 48)}
        self.assertIsNone(a.place(normal, a.snapshot({}), launch=lambda *_: None, pol=a.policy()))

    def test_ordinary_reservation_and_spill(self):
        self.register("pair|true # vram=6 gpus=2", pools=["A", "B"])
        self.priority()
        a, b = self.a, self.b
        r = self.prep(b, 2)
        def busy(w, dur):
            w._add_running(running_entry("busy", "other", [w.info["gpus"][0]["uuid"]],
                                         t0=self.now, est_min=dur), new=True)
        busy(b, 1)
        pol = b.policy()
        b.assign_pool_holds([r], {}, self.now, pol)
        self.assertEqual(r["wait_pool"], "B")
        for dur in (None, 50):
            a.running.clear()
            a.excl_hold.clear()
            ar = self.prep(a, 2)
            busy(a, dur)
            b.peer_st = {a.host: self.peer(a, 48)}
            b.assign_pool_holds([r], {}, self.now, pol)
            self.assertEqual((r["wait_pool"], r["no_hold"]), ("A", a.host))
            blocked = b.place(r, b.snapshot({}), pol=pol)
            self.assertTrue(blocked)
            self.assertNotIn(a.host, blocked[0])
            self.assertFalse(b.excl_hold)
            a.peer_st = {b.host: self.peer(b, 48)}
            a.assign_pool_holds([ar], {}, self.now, a.policy())
            self.assertEqual(ar["wait_pool"], "A")
            self.assertIsNotNone(a.place(ar, a.snapshot({}), pol=a.policy()))
            self.assertIn(ar["key"], a.excl_hold)
        b.running.clear()
        b.assign_pool_holds([r], {}, self.now, pol)
        self.assertEqual(r["no_hold"], a.host)
        self.assertIsNone(b.place(r, b.snapshot({}), pol=pol))
        self.assertEqual(wait_job_done(b, self.q, "pair"), "0")
        b.finish(r["key"])
        self.assertEqual(json.loads(Path(b.p.usage).read_text())["pool"], "B")

    def test_priority_through_ordinary_hold(self):
        self.register("pair|true # vram=6 gpus=2", pools=["A", "B"])
        projects.put_config("other", 'id = "other"\n', owner="u0")
        self.priority()
        b = self.b
        r = self.prep(b, 2)
        pol = b.policy()
        b._add_running(running_entry("busy", "demo", [b.info["gpus"][0]["uuid"]], t0=self.now), new=True)
        self.assertIsNotNone(b.place(r, b.snapshot({})))
        hold = b.excl_hold[r["key"]]
        admin = dict(r, project="other", name="new", key="new", ngpu=1, since=self.now)
        launched = []
        def place(x):
            if x is r:
                self.assertIs(b.excl_hold[r["key"]], hold)
                return ("等卡", False)
            return b.place(x, b.snapshot({}), launch=lambda req, cs: launched.append(len(cs)))
        self.m.admit([r, admin], set(), pol, {}, self.now, place, holds=b.excl_hold)
        self.assertEqual(launched, [1])

    def test_policy_status_peers_leader_and_hot_update(self):
        self.register("one|true # vram=6 est_min=5", pools=["A", "B"])
        self.priority("A")
        a, b = self.a, self.b
        for w in (a, b):
            st = self.forecast_status(w, {})
            self.assertIs(st["share"]["admin_prio"], w is a)
            self.assertIn("hpref1", st["caps"])
            self.assertNotIn("owner_projects", st["share"])

        def solve(w, peer):
            w.peers(self.now, every=0)
            self.assertIn(peer.host, w.peer_st)
            with mock.patch.object(self.m.pure, "backlog_host", return_value=w.host):
                st = self.forecast_status(w, w.peer_st)
            ln, = st["plan"]["lanes"]
            return ln["jobs"][0]["host"]

        self.assertEqual(solve(a, b), b.host)
        self.assertEqual(solve(b, a), b.host)
        key = a.plan_key
        path = Path(b.p.status)
        current = json.loads(path.read_text())
        state.save_json(path, dict(current, caps=[c for c in current["caps"] if c != "hpref1"]))
        self.assertEqual(solve(a, b), a.host)
        self.assertNotEqual(a.plan_key, key)
        state.save_json(path, current)
        self.assertEqual(solve(a, b), b.host)
        self.push()
        self.forecast_status(a, {})
        self.assertEqual(solve(b, a), a.host)

    def test_joint_fit_list_follows_policy(self):
        import io
        from contextlib import redirect_stdout
        self.register("one|true # vram=6 est_min=5", pools=["A", "B"])
        for pool, target in (("A", self.b), ("B", self.a)):
            self.priority(pool)
            for w in (self.a, self.b):
                self.peer(w, 48)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = self.m.fit_list(self.a.p, str(self.root), self.path.name, "demo", [self.a.host, self.b.host])
            self.assertEqual(rc, 0, out.getvalue())
            groups = out.getvalue().split("== ")
            self.assertIn("one ←", next(g for g in groups if g.startswith(target.host)))
            self.assertIn("不用拆清单", out.getvalue())

    def test_only_priority_fits_and_admin_yields_in_reverse(self):
        self.register("pair|true # gpus=2 vram=6", pools=["A", "B"])
        self.priority()
        a, b = self.a, self.b
        req = self.prep(b, 2)
        self.prep(a)
        a.gp_ok = True
        a.shv = a._make_room(a.snapshot({}), [], self.now, None, set(), {}, None)
        a.shq = {self.rid: {"take": True}}
        a.write_status(a.registry(), [], {}, a.policy(), {}, self.now)
        b.peers(self.now, every=0)
        b._add_running(running_entry("busy", "other", [b.info["gpus"][0]["uuid"]], t0=self.now), new=True)
        b.assign_pool_holds([req], {}, self.now, b.policy())
        self.assertEqual(req["wait_pool"], "B")
        self.assertIsNotNone(b.place(req, b.snapshot({}), pol=b.policy()))
        self.assertIn(req["key"], b.excl_hold)
        b.running.clear()
        b.excl_hold.clear()
        ar = self.prep(a, 2)
        st = self.peer(b, 48)
        st["share"]["owner_projects"] = ["demo"]
        a.peer_st = {b.host: st}
        self.assertIsNotNone(a.place(ar, a.snapshot({}), pol=a.policy(), launch=lambda *_: self.fail()))
        a.gate = True
        self.assertIn("内存", a.place(ar, a.snapshot({}), pol=a.policy())[0])

    def test_cpu_yield_and_unique_claim_after_wait(self):
        self.register("one|true # gpus=0", pools=["A", "B"])
        self.priority()
        b = self.b
        req = self.prep(b)
        b.peer_st = {self.a.host: self.peer(self.a, 48)}
        self.assertIsNone(b._host_pref_yield(req, dict(b.as_job(req), hold=True), self.now, b.policy()))
        self.assertIsNotNone(b.place(req, b.snapshot({}), pol=b.policy(), launch=lambda *_: self.fail()))
        self.assertFalse(self.m.read_current(self.q["state"]))
        hits = self.race("one", "one")
        self.assertEqual(sum(bool(att) for att, _, _ in hits), 1)
        self.assertEqual(len(self.m.read_current(self.q["state"])), 1)

    def test_tick_grace_expires(self):
        self.register("cpu|true # gpus=0", pools=["A", "B"])
        self.priority()
        self.peer(self.a, 48)
        b = self.b
        b.tick(b.registry(), True)
        self.assertFalse(b.running)
        self.hosts.advance(30)
        b.tick(b.registry(), False)
        self.assertEqual(wait_job_done(b, self.q, "cpu"), "0")
        b.finish(self.q["key"])
        rec = json.loads(Path(b.p.usage).read_text())
        self.assertEqual((rec["pool"], rec["attempt"]), ("B", 1))

    def test_tick_grace_until_stopped(self):
        self.register("cpu|true # gpus=0", pools=["A", "B"])
        self.priority()
        a, b = self.a, self.b
        self.peer(a, 48)
        b.tick(b.registry(), True)
        self.assertFalse(b.running)
        row, = json.loads(Path(b.p.status).read_text())["waiting"]
        self.assertIn("首选池", row["why"])
        self.assertNotIn(a.host, row["why"])
        self.hosts.advance(20)
        b.tick(b.registry(), False)
        again, = json.loads(Path(b.p.status).read_text())["waiting"]
        self.assertEqual(row["since"], again["since"])
        Path(a.p.stopped).touch()
        b.peers(self.hosts.now(), every=0)
        b.tick(b.registry(), False)
        self.assertEqual(wait_job_done(b, self.q, "cpu"), "0")
        b.finish(self.q["key"])
        self.assertEqual(len(Path(b.p.usage).read_text().splitlines()), 1)
