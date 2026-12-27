"""用合成采样验证逐卡守恒、竞争记账和接管。"""
import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fixtures import isolated, usage_row
from tests.sizes import SmallTest, MediumTest
from worker.helpers import UnitBase, gpu_info, running_entry
from labmon import store, collect, overview


class GpuSeconds(UnitBase, SmallTest):
    def setUp(self):
        super().setUp()
        self.t = self.hosts.now()
        self.cards(40960, 40960, total=40960)
        self.a, self.b = [running_entry(n, n, ["GPU-a"], t0=self.t, vram=0, root=str(self.d)) for n in ("aa", "bb")]
        self.w.running = {"a": self.a, "b": self.b}

    def test_per_card(self):
        def pair():
            return [self.w.job_cards(j) for j in self.w.running.values()]
        self.assertEqual(pair(), [0.5, 0.5])
        self.a["use"]["vram_by"] = {"GPU-a": 10240}
        self.assertEqual(pair(), [0.25, 0.5])
        self.a["est"]["vram"], self.b["est"]["vram"] = 40, 10
        self.assertEqual(pair(), [0.8, 0.2])
        self.w.info["gpus"][1]["total"] *= 2
        self.a["gpus"].append("GPU-b")
        self.assertEqual(pair(), [1.3, 0.2])
        self.b["name"] = "hold_wait"
        self.a["excl"] = "gpu"
        self.assertEqual(pair(), [2, 0])
        self.a.update(excl="host", gpus=[])
        self.assertEqual(pair(), [2, 0])

    def test_sample_full_before_accounting(self):
        w, j = self.w, self.a
        w.running = {"a": j}
        j.update(kind="slot", id="aa", pid=80001)
        j["est"].update(vram=4, util=40)
        procs = {j["pid"]: dict(comm="py", state="R", ppid=1, sid=j["pid"], ticks=0, hpid=j["pid"])}
        w.uwin["GPU-a"] = [(self.t - 10, 92), (self.t, 92)]
        with patch.object(self.m, "scan_procs", return_value=procs), patch.dict(os.environ, LABMON_GPU_APPS="80001:4096:GPU-a"):
            for util, full, seconds in ((92, True, 10), (76, True, 20), (60, False, 24)):
                os.environ["LABMON_GPUS"] = "GPU-a:36864:40960:%d" % util
                self.hosts.advance(10)
                w.sample([])
                self.assertEqual("GPU-a" in w.ufull, full)
                self.assertEqual(j["use"]["gpu_s"], seconds)
                self.assertEqual(w.job_cards(j), 1.0 if full else 0.4)
                w.local_cards()
                self.assertEqual("GPU-a" in w.ufull, full)

    def test_external_process_exempts_only_its_card(self):
        w = self.w
        self.a["est"].update(vram=4, util=30)
        self.b["est"]["vram"] = 4
        self.b.update(gpus=["GPU-a", "GPU-b"], ngpu=2)
        w.ufull = {"GPU-a", "GPU-b"}
        w.gp = [dict(uuid="GPU-a", owner="other", mb=0)]
        self.assertEqual(w.job_cards(self.a), 0.3)
        self.assertEqual(w.live_cards()[id(self.b)], 1.1)
        self.assertEqual(w.gpu_sample(self.t)[id(self.b)], 1.1)
        w.gp[0]["ka"] = True
        self.assertEqual(w.job_cards(self.b), 1.7)
        w.ext = {"old": dict(name="old", ext=True, gpus=["GPU-a"])}
        self.assertEqual(w.job_cards(self.b), 1.1)

    def test_snapshot_uses_window_and_excludes_shared_measurements(self):
        w = self.w
        self.a["est"].update(vram=4, util=60)
        self.b["est"]["vram"] = 4
        self.b["use"].update(util_mean=95, with_gpu=["aa"])
        w.uwin["GPU-a"] = [(self.t - dt, 90) for dt in (20, 10, 0)]
        w.local_cards()
        snap = w.snapshot({}, now=self.t)
        a, b = snap["jobs"]
        self.assertEqual(a["util"], 60)
        self.assertNotIn("util", b)
        self.assertAlmostEqual(a["cards"], 2 / 3)
        self.assertAlmostEqual(b["cards"], 1 / 3)
        room = self.m.shared_room(snap, snap["jobs"], self.t, nrun=2)
        self.assertAlmostEqual(self.m._RoomHost(room).own[0]["cards"], 2 / 3)
        room.pop("live_cards")
        self.assertEqual(self.m._RoomHost(room).own[0]["cards"], 0.6)

    def test_join_between_samples(self):
        w = self.w
        gpus = w.info["gpus"][:1]
        q = dict(self.b["q"], jobs_path=str(self.d / "bb.txt"), env=None)
        Path(self.m.SLOTS).mkdir(exist_ok=True, parents=True)
        for entry in ("grant", "slot_reqs", "adopt", "start"):
            with self.subTest(entry=entry):
                self.hosts.freeze(self.t)
                other = running_entry("cc", "cc", ["GPU-b"], t0=self.t, vram=0)
                w.running = {"a": dict(self.a, use={}), "c": other}
                w.gpu_sample(self.t)
                t0 = self.hosts.advance(9)
                if entry == "grant":
                    w.grant(dict(self.b, kind="slot", id="b", key="slot:b"), gpus)
                elif entry == "slot_reqs":
                    req = dict(pid=80002, project="bb", name="bb", gpus=1)
                    Path(self.m.SLOTS, "b.req").write_text(json.dumps(req), encoding="utf-8")
                    Path(self.m.SLOTS, "b.ok").write_text(json.dumps(dict(gpus=["GPU-a"])), encoding="utf-8")
                    w.prev[(None, None, "bb", 80002)] = self.b
                    with patch.object(self.m, "cmdline", return_value="job"), patch("os.path.getmtime", return_value=t0):
                        w.slot_reqs()
                elif entry == "adopt":
                    w.prev[(q["root"], q["jobs"], "bb", self.b["pid"])] = self.b
                    with patch.object(self.m, "alive", return_value=True):
                        w.adopt(q, ("bb", self.b["pid"], t0, "t"), state_gone=True)
                else:
                    with patch("subprocess.Popen") as spawn, patch.object(self.m, "pstart", return_value=1):
                        spawn.return_value.pid = self.b["pid"]
                        self.assertIsNone(w.start(q, dict(self.b, cmd="true"), gpus))
                self.assertEqual([j["use"]["gpu_t"] for j in w.running.values()], [t0, self.t, t0])
                other["use"]["vram_by"] = {"GPU-b": 10240}
                w.gpu_sample(self.hosts.advance(1))
                self.assertEqual([j["use"]["gpu_s"] for j in w.running.values()], [9.5, 2.5, 0.5])

    def test_sample_and_finish(self):
        self.a.update(kind="slot", id="aa", pid=80001)
        self.b.update(kind="slot", id="bb", pid=80002)
        procs = {p: dict(comm="py", state="R", ppid=1, sid=p, ticks=0, hpid=p) for p in (80001, 80002)}
        apps = [(80001, 10240, "GPU-a"), (80002, 30720, "GPU-a")]
        with patch.object(self.m, "scan_procs", return_value=procs), patch.object(self.m, "gpu_table", return_value=self.w.info["gpus"]), \
                patch.object(self.m, "gpu_procs", return_value=(apps, True)):
            self.hosts.advance(10)
            self.w.sample([])
            self.assertEqual([j["use"]["gpu_s"] for j in self.w.running.values()], [2.5, 7.5])
            procs[80001]["state"] = "T"
            self.hosts.advance(10)
            self.w.sample([])
            self.assertEqual([j["use"]["gpu_s"] for j in self.w.running.values()], [2.5, 15])
            procs[80001]["state"] = "R"
            apps.clear()
            self.hosts.advance(10)
            self.w.sample([])
        self.hosts.advance(2)
        self.w.finish("a")
        self.w.finish("b")
        rows = self.m.load_jsonl(self.w.p.usage)
        self.assertEqual([r["gpu_s"] for r in rows], [8.5, 21])

    def test_competition_tracks_only_shared_seconds(self):
        w = self.w
        for active in (False, True, False):
            self.b["use"]["sus_on"] = not active
            now = self.hosts.advance(10)
            w.gpu_sample(now)
            w.update_cspans(now, active)
        row = w.usage_rec(self.a, "0", None, False)
        self.assertEqual((row["gpu_s"], row["c_gpu_s"]), (25, 5))
        w.hist = [row]
        use, cuse = w.hist_share(now, 86400)
        self.assertAlmostEqual(use["aa"] * 3600, 25, delta=0.01)
        self.assertAlmostEqual(cuse["aa"] * 3600, 5, delta=0.01)
        self.assertAlmostEqual(self.m.usage_cuse(w.own_runs(now), now, 86400)["aa"], cuse["aa"], delta=0.000001)

    def test_integral_and_share(self):
        w = self.w
        t = self.hosts.advance(10)
        w.gpu_sample(t)
        w.update_cspans(t, True)
        self.assertEqual([j["use"]["gpu_s"] for j in w.running.values()], [5, 5])
        self.a["vrel"] = t
        self.b["use"]["sus_on"] = True
        t = self.hosts.advance(10)
        w.gpu_sample(t)
        w.update_cspans(t, True)
        runs = w.own_runs(t)
        self.assertEqual([r[1] for r in runs], [0, 0])
        self.assertEqual([r[5] for r in runs], [5, 5])
        hl = 86400
        for values in (self.m.usage(runs, t, hl), self.m.usage_cuse(runs, t, hl, contended=True)):
            self.assertAlmostEqual(sum(values.values()) * 3600, 10, delta=0.01)
        self.b["use"]["sus_s"] = 10
        w.hist = [w.usage_rec(j, "0", None, False) for j in w.running.values()]
        self.assertEqual([(r["cards"], r["gpu_s"]) for r in w.hist], [(0.25, 5), (0.5, 5)])
        for r in w.hist:
            r["cards"] = 9
        for values in w.hist_share(t, hl):
            self.assertAlmostEqual(sum(values.values()) * 3600, 10, delta=0.01)
        w.gp_ok = False
        w.vram_release(self.hosts.advance(3))
        self.assertIsNone(self.a["vrel"])
        self.assertEqual(self.a["use"]["gpu_s"], 5)
        w.gp_ok = True
        self.a["use"]["v_off"] = self.hosts.now()
        t = self.hosts.advance(10)
        with patch.object(self.m.common, "VRAM_REL_S", 10), patch.object(self.m.sched, "vram_tail_ok", return_value=True):
            w.vram_release(t)
        self.assertTrue(self.a["vrel"])
        w.update_cspans(t, True)
        self.assertEqual(self.a["use"]["gpu_s"], 15)
        self.assertEqual(self.a["use"]["c_gpu_s"], 15)

    def test_short_tail_and_peer(self):
        now = self.hosts.advance(2)
        self.assertEqual(self.w.usage_rec(self.a, "0", None, False)["gpu_s"], 1)
        self.w.gpu_sample(now)
        self.w.write_status([], [], {}, self.m.POLICY, {}, now)
        st = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
        self.assertEqual([(r["cards"], r["gpu_s"]) for r in st["running"]], [(0.5, 1)] * 2)
        peer = self.hosts.worker("peer")
        peer.peers(now)
        self.assertEqual(sum(r[1] for r in peer.peer), 1)
        self.assertEqual(sum(r[5] for r in peer.peer), 2)
        q = dict(self.a["q"], jobs_path=str(self.d / "aa.txt"))
        ext, _ = peer._forecast_ext_claims(q, [("aa", 1, self.t, "t")], now, self.m.POLICY)
        self.assertEqual(ext[0][3], 0.5)
        snap = self.w.snapshot({}, now=now)
        room = self.m.shared_room(snap, snap["jobs"], now, nrun=2)
        self.assertEqual([j["cards"] for j in self.m._RoomHost(room).own], [0.5, 0.5])
        self.assertEqual(self.m.peer_runs_plan_key(peer.peer), self.m.peer_runs_plan_key(self.w.own_runs(now + 10)))
        self.a["vrel"] = now
        self.b["use"]["sus_on"] = True
        snap = self.w.snapshot({}, now=now)
        room = self.m.shared_room(snap, snap["jobs"], now, nrun=2)
        self.assertEqual([j["cards"] for j in self.m._RoomHost(room).own], [0, 0])
        for old in (False, True):
            w = self.hosts.worker("t")
            w.info = self.w.info
            if old:
                prev = w.prev[(q["root"], q["jobs"], "aa", self.a["pid"])]
                prev.pop("gpu_s")
                prev["use"] = {"t": now}
            with patch.object(self.m, "alive", return_value=True):
                w.adopt(q, ("aa", self.a["pid"], self.t, "t"), state_gone=True)
            j = next(iter(w.running.values()))
            w.gpu_sample(now + 10)
            self.assertAlmostEqual(j["use"]["gpu_s"], 11, places=3)

    def test_clear_competition_keeps_project_usage(self):
        w = self.w
        now = self.hosts.advance(10)
        w.update_cspans(now, True)
        row = w.usage_rec(self.a, "0", None, False, now=now)
        self.assertEqual(row["c_gpu_s"], 5)
        w.hist = [dict(row, c_spans=[])]
        use, cuse = w.hist_share(now, 86400)
        self.assertAlmostEqual(use["aa"] * 3600, 5, delta=0.01)
        self.assertEqual(cuse.get("aa", 0), 0)
        self.a["c_spans"] = row["c_spans"]
        self.a["use"]["c_spans"] = []
        self.assertEqual(self.m.usage_cuse(w.own_runs(now), now, 86400).get("aa", 0), 0)

    def test_subsecond_competition_and_legacy_hold(self):
        w = self.w
        w._contended = True
        for j in w.running.values():
            j["t0"] = round(self.t)
            w._init_cspan(j)
        now = round(self.t) + 0.25
        w.hist = [w.usage_rec(j, "0", None, False, now=now) for j in w.running.values()]
        for row in w.hist:
            self.assertEqual(row["c_spans"], [[row["t1"] - 1, row["t1"]]])
        for ledger in w.hist_share(now, 86400):
            self.assertAlmostEqual(sum(ledger.values()) * 3600, 0.25, delta=0.001)
        old = dict(name="hold_wait", hold=True, cards=1, use={"t": now})
        self.assertEqual(self.m.measure.resume_use(old, round(self.t), now).get("gpu_s", 0), 0)

    def test_forecast_keeps_elapsed_seconds(self):
        w = self.w
        now = self.hosts.advance(10)
        w.gpu_sample(now)
        self.a["vrel"] = now
        self.b["use"]["sus_on"] = True
        now = self.hosts.advance(10)
        w.gpu_sample(now)
        snap = w.snapshot({}, now=now)
        sim = self.m.forecast._SimRunner(now, snap, [], set())
        pool = self.m.forecast._BacklogRunner(now, [], {}, peer_runs=w.own_runs(now))
        for usage in (sim._used(), pool.local._compute_share(now, [])[0]):
            self.assertAlmostEqual(sum(usage.values()) * 3600, 10, delta=0.01)

    def test_large_sample(self):
        self.w.info = gpu_info(ngpus=8)
        self.w.running = {i: running_entry("task%d" % i, "p%d" % i, ["GPU-h-%d" % (i % 8)], t0=self.t, vram=0) for i in range(256)}
        start = time.process_time()
        for step in range(1, 101):
            self.w.gpu_sample(self.t + step * 10)
        self.assertLess(time.process_time() - start, self.perf_limit(1))
        runs = self.w.own_runs(self.t + 1000)
        self.assertEqual(sum(r[1] for r in runs), 8)
        self.assertEqual(sum(r[5] for r in runs), 8000)

    def test_bad_holds(self):
        good = {"cards": ["*"], "until": self.t + 60}
        holds = {"valid": good, "unknown": dict(good, until=None), "missing": {"cards": ["*"]}, "bad_time": dict(good, until="later"), "inf": dict(good, until=float("inf")),
                 "empty": dict(good, cards=[""]), "nested": dict(good, cards=[{}])}
        st = dict(t=self.t, room={"holds": holds}, pool_holds=[["q", "x"]], waiting=[dict(name="x", since=self.t)])
        path = Path(self.w.p.status)
        path.write_text(json.dumps(st), encoding="utf-8")
        self.w.load_prev()
        self.assertEqual(self.w.excl_hold, {"valid": good, "unknown": dict(good, until=None)})
        self.assertTrue(self.w.prev_since and self.w.pool_holds)
        path.write_text(json.dumps(dict(st, info={"gpus": [{"i": "bad"}]})), encoding="utf-8")
        self.w.load_prev()
        self.assertEqual((self.w.prev_since, self.w.pool_holds, self.w.excl_hold), ({}, [], {}))


class PoolLedger(UnitBase, SmallTest):
    def setUp(self):
        super().setUp()
        self.hosts.freeze(round(self.hosts.now()))
        self.cards(40960, total=40960)
        Path(self.m.SLOTS).mkdir(parents=True, exist_ok=True)

    def policy(self, w, pool, *hosts):
        self.hosts.sched(w.host, {"pool": pool, "pool_hosts": list(hosts)} if pool else {})
        return w.policy()

    def grant(self, pool):
        self.policy(self.w, pool)
        self.w._contended = True
        self.w.grant(self.req(ngpu=1, vram=40), self.w.info["gpus"])
        return self.hosts.advance(10)

    def test_finished_before_move(self):
        now = self.grant("A")
        self.w.finish("r")
        self.w.reload_hist()
        a = self.hosts.worker("a")
        pol_a = self.policy(a, "A")
        for ledger in a.share_parts(now, pol_a)[1:]:
            self.assertAlmostEqual(ledger["p"] * 3600, 10, delta=0.01)
        for ledger in a.share_parts(now + pol_a["hl"], pol_a)[1:]:
            self.assertAlmostEqual(ledger["p"] * 3600, 5, delta=0.01)
        self.assertEqual(self.m.load_jsonl(self.w.p.usage)[0]["pool"], "A")
        for pool in ("B", None):
            self.assertEqual(self.w.share_pair(now, self.policy(self.w, pool)), ({}, {}))

    def test_outside_then_join(self):
        now = self.grant(None)
        pol = self.policy(self.w, "B")
        self.assertEqual(self.w.share_pair(now, pol, True), ({}, {}))
        self.w.finish("r")
        self.w.reload_hist()
        self.assertIsNone(self.w.hist[0]["pool"])
        self.assertEqual(self.w.share_pair(now, pol), ({}, {}))
        for ledger in self.w.share_pair(now, self.policy(self.w, None)):
            self.assertGreater(ledger["p"], 0)

    def test_old_and_explicit_rows_expire_separately(self):
        now = self.hosts.now()
        old = usage_row("j", "old", now - 60, now, cards=1)
        self.hosts.usage("t", [old, dict(old, project="empty", pool=""), dict(old, project="a", pool="A")])
        self.hosts.usage("other", [dict(old, project="far"), dict(old, project="b", pool="B")])
        self.w.reload_hist()
        for pool, expected in (("A", {"a", "old"}), ("B", {"b", "old"}), (None, {"empty", "old", "far"})):
            for ledger in self.w.share_pair(now, self.policy(self.w, pool)):
                self.assertEqual(set(ledger), expected)
        pol = self.policy(self.w, "A")
        self.w.share_parts(now, pol)
        acc = self.w.hacc
        self.hosts.usage("other", [dict(old, project="added", pool="A")])
        self.w.reload_hist()
        for ledger in self.w.share_parts(now + 7 * 86400, pol)[1:]:
            self.assertEqual(set(ledger), {"a", "added"})
        self.assertIs(self.w.hacc, acc)
        self.assertEqual(self.w.share_parts(now + 30 * 86400, pol)[1:], ({}, {}))

    def test_running_across_move_and_restart(self):
        now = self.grant("A")
        w = self.w
        w.update_cspans(now, True)
        pol = self.policy(w, "B", "other")
        self.assertFalse(w.is_contended(now, dict(pol, own={"p": "u", "q": "v"}), [{"project": "q", "ngpu": 1, "name": "next"}]))
        w.write_status([], [], {}, pol, {}, now)
        peer = self.hosts.worker("other")
        self.assertEqual(peer.share_pair(now, self.policy(peer, "B", "t"), True), ({}, {}))
        sim = self.m.forecast._SimRunner(now, w.snapshot({}, now=now), [], set(), pol=pol, cuse={})
        self.assertEqual((sim._used(), sim._cused(True)), ({}, {}))
        self.assertEqual(sim.S["jobs"][0]["gpus"], ["GPU-a"])
        Path(self.m.SLOTS, "1.req").write_text(json.dumps({"pid": 1, "name": "u", "project": "p"}))
        restarted = self.hosts.worker("t")
        restarted.info = w.info
        restarted.policy()
        with patch.object(self.m, "cmdline", return_value="job"):
            restarted.slot_reqs()
        restarted.update_cspans(self.hosts.advance(10), True)
        restarted.finish("slot:1")
        row = self.m.load_jsonl(w.p.usage)[0]
        self.assertEqual(row["pool"], "A")
        self.assertEqual(row["c_gpu_s"], 10)

    def test_peer_snapshot_from_previous_pool(self):
        now = self.hosts.now()
        self.hosts.status("other", share={"pool": "A", "wait": ["q"], "run": [["p", 1, now - 10, now + 10]]})
        for pool in ("B", None):
            pol = self.policy(self.w, pool, "other")
            self.assertEqual(self.w.share_pair(now, pol, True), ({}, {}))
            self.assertEqual(self.w.peer_wait_projs(pol), set())

    def test_adopt_before_first_status_uses_current(self):
        from labmon.worker import pure
        q, = self.hosts.queues({"q": ["job|true"]}, project="p")
        now = self.hosts.now()
        state = Path(q["state"])
        state.mkdir(parents=True, exist_ok=True)
        old = dict(pool="A", fair_epoch="1", fair_owner="x", fair_charge=False, fair_id="r")
        line = self.m.cur_line("job", 1, now - 10, self.w.host) + pure.fair_token(old)
        (state / "current").write_text(line + "\n")
        (state / "job.rc").write_text("0")
        self.hosts.sched(self.w.host, dict(pool="B", owner={"p": "y"}, fair_exempt_projects=[]))
        self.w.policy()
        cur, = self.m.read_current(q["state"])
        with patch.object(self.m, "alive", return_value=False), patch.object(self.m.measure, "gpu_table", return_value=[]):
            self.w.adopt(q, cur)
        self.w.reload_hist()
        self.assertEqual({k: self.w.hist[0][k] for k in old}, old)
        self.assertEqual(self.w.hist[0]["c_spans"], [])

    def test_queue_completion_on_adopt(self):
        pol = self.policy(self.w, "A")
        q, = self.hosts.queues({"q": ["job|true"]}, project="p")
        now = self.hosts.now()
        j = running_entry("job", "p", ["GPU-a"], t0=now - 10, vram=40, key=q["key"])
        j["q"] = q
        self.w._contended = True
        self.w._add_running(j, new=True)
        self.w.write_status([q], [], {}, pol, {}, now)
        Path(q["state"]).mkdir(parents=True, exist_ok=True)
        Path(q["state"], "job.rc").write_text("0")
        restarted = self.hosts.worker("t")
        restarted.info = self.w.info
        pol = self.policy(restarted, "B")
        with patch.object(self.m, "alive", return_value=False):
            restarted.adopt(q, ("job", j["pid"], j["t0"], "t"))
        restarted.reload_hist()
        self.assertEqual(restarted.hist[0]["pool"], "A")
        self.assertGreater(restarted.hist[0]["c_gpu_s"], 0)
        self.assertEqual(restarted.share_pair(now, pol), ({}, {}))

    def test_standalone_skips_foreign_and_forwarded_rows(self):
        now = self.hosts.now()
        row = usage_row("j", "p", now - 60, now, cards=1, pool=None)
        self.hosts.usage("other", [row])
        Path(self.w.p.hist_shared).write_text(json.dumps({"rows": [dict(row, host="other")]}))
        self.w.standalone = True
        self.w.reload_hist()
        self.assertEqual([r.get("shared_hist") for r in self.w.hist], [True])
        self.assertEqual(self.w.share_pair(now, self.w.policy()), ({}, {}))


class BoardSeconds(UnitBase, MediumTest):
    def test_board_roundtrip(self):
        state = isolated(self)
        now = self.hosts.now()
        self.cards(40960, total=40960)
        j = running_entry("task", "p", ["GPU-a"], t0=now - 3600, vram=10)
        j["use"]["util_mean"] = 40
        j["pool"] = "A"
        self.w.running = {"task": j}
        self.w.gpu_sample(now)
        self.assertEqual(store.running_job_totals(dict(j, cards=0), self.w.info, now)[0][2], 0.4)
        rec = self.w.usage_rec(j, "0", None, False)
        self.assertEqual(rec["pool"], "A")
        rec["cards"] = 1
        overview._keep_usage(state, "h", [rec], now, {"GPU-a": 0})
        row = store.query_usage(host="h")[0][1]
        self.assertEqual(store.usage_row_totals(row)[0][2], 0.4)
        self.assertEqual(collect.gpu_mine("p", ["h"], {}, now)["card_s"], 1440)
        live = dict(j, t0=now - 2 * collect.MINE_WIN_S, gpu_s=1800, cards=0)
        snap = {"hosts": [{"id": "other", "status": {"running": [live]}}]}
        self.assertEqual(collect.gpu_mine("p", ["other"], snap, now)["card_s"], 900)
        self.assertEqual(store.usage_row_totals(dict(row, min=0, gpu_s=1))[0][2], 1 / 3600)
        self.assertEqual(store.usage_row_totals(dict(row, gpu_s=0))[0][2], 0)
        row.pop("gpu_s")
        self.assertEqual(store.usage_row_totals(row)[0][2], 1)
        self.assertEqual(store.running_job_totals(dict(j, use={}, cards=1), {}, now)[0][2], 1)
