"""清单挪行、未决启动、进程组和跨池等待的离线回归。"""
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from labmon import config, joint, queuectl as ctl, state
from tests.sizes import MediumTest
from tests.worker.helpers import gpu_info, running_entry
from tests.worker.test_joint_worker import JointWorkers


class LifecycleTest(JointWorkers, MediumTest):
    def test_fixed_move(self):
        for mode in ("成功", "拒绝", "丢剪行回包", "丢目标回包"):
            with self.subTest(mode=mode):
                self.check_move(mode)

    def check_move(self, mode):
        def reg(host):
            root = self.tmp / mode / host
            root.mkdir(parents=True)
            (root / "jobs.txt").write_text("")
            return dict(host=host, root=str(root), home=str(self.home), jobs="jobs.txt", is_pool=False)
        src, dst = reg("nodeA"), reg("nodeB")
        project = "proj_a"
        q = self.m.load_queue(dict(src, project=project, _slug="src"))
        Path(q["state"]).mkdir(parents=True, exist_ok=True)
        line = "job_x|true # gpus=2 vram=8"
        Path(q["jobs_path"]).write_text(line + "\njob_y|true\n")
        job = self.m.job_of(*self.m.list_jobs(q)[0])
        seen = []

        def remote(host, home, op, cfg, **kw):
            write = host == dst["host"] and op == "queue_add"
            if write:
                with ExitStack() as stack:
                    _, blocked = self.a._claim_for_start(q, job, q["state"], stack)
                    self.assertIsNotNone(blocked)
                seen.append(host)
                if mode == "拒绝":
                    raise ctl.QueueError(409, "拒绝")
            result = self.m.ops.run_op(op, cfg, allow_shared=False)
            if not result["ok"]:
                raise ctl.QueueError(result["code"], result["error"])
            if (write and mode == "丢目标回包") or (cfg.get("cut") and mode == "丢剪行回包"):
                raise ctl.QueueError(502, "回包丢失")
            return result

        move = ctl._QueueMove(None, project, src, dst, ["job_x"], None, None)
        with patch.object(ctl, "_run_remote", remote), patch.object(ctl, "job_limits", return_value={}), patch.object(ctl, "log_events"):
            if mode == "拒绝":
                with self.assertRaisesRegex(ctl.QueueError, "写回"):
                    move._run({})
            else:
                move._run({})
        self.assertTrue(seen)
        self.assertEqual([Path(r["root"], r["jobs"]).read_text().count(line) for r in (src, dst)],
                         [1, 0] if mode == "拒绝" else [0, 1])

    def check_pending(self, count, mode):
        spec = "gpus=%d vram=4" % count + (" exclusive=" + mode if mode else "")
        self.register("job_x|true # " + spec)
        w = self.a
        w.info = gpu_info(w.host, 2)
        _, (r,) = w.requests([self.q], False, pol=w.policy())
        w.queue_durs([self.q])
        w.prep(r, self.now, {})
        cards = w.info["gpus"][:count]
        with patch.object(w, "_alloc_master_port", return_value=None), patch.object(self.m.core.subprocess, "Popen") as launch, \
                patch.object(w, "_confirm_start", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            launch.return_value.pid = 99991
            w.start(self.q, r, cards)
        self.assertEqual(self.m.queue.joint_current(self.q).popitem()[0][1], 0)
        restarted = self.hosts.worker(w.host)
        restarted.info = w.info
        restarted.prev.clear()
        q, = restarted.registry()
        restarted.shared_round(q, self.m.list_jobs(q))
        self.assertFalse(restarted.running)
        snap = restarted.snapshot({})
        held, = snap["jobs"]
        self.assertEqual(held["excl"], None if mode == "none" else mode or "gpu")
        self.assertEqual(held["gpus"], [c["uuid"] for c in cards])
        other = self.m.new_req("queue", "other", "proj_a", "job_y", ngpu=int(bool(count)), vram=4)
        other.update(q=dict(key="other", gpus=None), est=r["est"], dur=10)
        x = restarted.as_job(other)
        x["allowed"] = list(range(count)) or None
        if mode == "none":
            self.assertIsNotNone(self.m.place(x, snap, self.now)[0])
            self.assertGreater(held["vram"][cards[0]["uuid"]], 0)
        else:
            self.assertIsNone(self.m.place(x, snap, self.now)[0])
        if count == 1:
            self.assertIsNotNone(self.m.place(dict(x, allowed=[1]), restarted.snapshot({}), self.now)[0])
        if mode == "gpu":
            self.assertTrue(self.m.confirm_claim(q, "job_x", w.host, 1, 99991))
            with patch.object(self.m.common, "alive", return_value=True):
                restarted.shared_round(q, self.m.list_jobs(q))
            self.assertEqual(len(restarted.running), 1)
            self.assertEqual(len(restarted.snapshot({})["jobs"]), 1)
        Path(self.m.rc_path(q["state"], "job_x", 1)).write_text("0")
        with patch.object(restarted, "alive_job", return_value=False), patch.object(restarted, "_pgrp_alive", return_value=False):
            restarted.settle([q])
            restarted.shared_round(q, self.m.list_jobs(q))
        self.assertFalse(restarted.snapshot({})["jobs"])
        self.assertIsNotNone(self.m.place(x, restarted.snapshot({}), self.now)[0])

    def test_cpu_host(self):
        self.check_pending(0, "host")

    def test_single_gpu(self):
        self.check_pending(1, "gpu")

    def test_shared_gpu(self):
        self.check_pending(1, "none")

    def test_multi_gpu(self):
        self.check_pending(2, None)

    def test_pending_drain(self):
        self.register("job_x|true # gpus=1 vram=4")
        w = self.a
        self.assertEqual(self.m.claim(self.q, "job_x", w.host, self.now)[0], 1)
        state.save_json(Path(w.p.sched), {"pool": "A", "joint": []})
        self.hosts.advance(3600)
        q, = w.registry()
        self.assertTrue(q["drain"])
        w.shared_round(q, self.m.list_jobs(q))
        self.assertEqual(w.snapshot({})["jobs"][0]["excl"], "host")
        self.assertTrue(self.m.settle(q, "job_x", 0, w.host, 1))
        q, = w.registry()
        w.shared_round(q, self.m.list_jobs(q))
        self.assertFalse(w.snapshot({})["jobs"])

    def check_orphan(self, reused):
        self.register("job_x|true # gpus=0 exclusive=host")
        w = self.a
        self.assertEqual(self.m.claim(self.q, "job_x", w.host, self.now)[0], 1)
        self.assertTrue(self.m.confirm_claim(self.q, "job_x", w.host, 1, 99991))
        cur, = self.m.queue.joint_current(self.q)
        Path(self.m.rc_path(self.q["state"], "job_x", 1)).write_text("0")
        w.prev[self.q["root"], self.q["jobs"], "job_x", cur[1]] = dict(attempt=1, pstart=1, gpus=[])
        done = self.st / "job_x.done"
        with patch.object(self.m.common, "alive", return_value=False), patch.object(w, "alive_job", return_value=False), \
                patch.object(self.m.common, "pstart", return_value=2 if reused else None), patch.object(w, "send_signal") as send, \
                patch.object(w, "_pgrp_alive", return_value=True) as group:
            w.adopt(self.q, cur)
            if not reused:
                self.assertFalse(done.exists())
                self.assertIn(cur, self.m.queue.joint_current(self.q))
                self.assertEqual(w.snapshot({})["jobs"][0]["excl"], "host")
                with patch.object(w, "begin_kill", return_value=False):
                    w.settle([self.q])
                self.assertFalse(done.exists())
                self.assertIn(cur, self.m.queue.joint_current(self.q))
                group.return_value = False
                w.settle([self.q])
            self.assertTrue(done.exists())
            self.assertFalse(self.m.queue.joint_current(self.q))
            self.assertFalse(w.running)
            if reused:
                send.assert_not_called()

    def test_restart_orphan(self):
        self.check_orphan(False)

    def test_reused_pid(self):
        self.check_orphan(True)

    def test_wait_interleaved(self):
        self.register("job_x|true # gpus=1 vram=4 est_min=60", "job_y|true # gpus=2 vram=4 est_min=10", par=2)
        path = config.hosts_file()
        path.write_text(path.read_text().replace("[pools.A]", "[pools.A]\nmax_job_min=20").replace("[pools.B]", "[pools.B]\nmax_job_min=100"))
        joint.refresh(state.snapshot())
        self.push()
        a, b = self.a, self.b
        qa, qb = a.registry()[0], b.registry()[0]
        a.info, b.info = gpu_info(a.host, 2), gpu_info(b.host)
        for w, q, wanted in ((a, qa, "job_y"), (b, qb, "job_x")):
            _, reqs = w.requests([q], False, pol=w.policy())
            w.queue_durs([q])
            ready = [r["name"] for r in reqs if not w.prep(r, self.now, {})["held"] and not r["stall"]]
            self.assertEqual(ready, [wanted])
        busy = running_entry("job_z", "proj_a", [b.info["gpus"][0]["uuid"]], t0=self.now, excl="gpu")
        pol = b._fair_policy = dict(b.policy(), own={qb["project"]: "x", "proj_a": "y"}, fair_exempt_projects=[])
        b._add_running(busy, new=True)
        req = dict(name="job_x", q=qb, project=qb["project"], wait_pool=pol["pool"])
        def elect(q, w, name):
            return self.m.queue.joint_wait(q, {name: ({w.host: (0, 0)}, w.host)}, w.host, self.hosts.now(), {})
        for i in range(2):
            elect(qb, b, "job_x")
            self.hosts.advance(5)
            rows = elect(qa, a, "job_y")
            self.assertEqual(set(rows), {"job_x", "job_y"})
            self.assertEqual(rows["job_x"]["since"], self.now)
            active, b._joint_since = b.competition(self.hosts.now(), pol, [req])
            self.assertTrue(active)
            b.update_cspans(self.hosts.now(), active)
            self.assertEqual(busy["use"]["c_gpu_s"], (i+1)*5)
        self.assertEqual(self.m.claim(qb, "job_x", b.host, self.hosts.now())[0], 1)
        self.assertEqual(set(elect(qb, b, "job_x")), {"job_y"})
        self.path.write_text("job_x|true # gpus=1 vram=4 est_min=60\n")
        self.assertFalse(elect(qa, a, "job_y"))
        self.path.write_text(self.path.read_text() + "job_y|true # gpus=2 vram=4 est_min=10\n")
        self.assertTrue(elect(qa, a, "job_y"))
        (self.st / "paused").touch()
        self.assertFalse(elect(qa, a, "job_y"))
