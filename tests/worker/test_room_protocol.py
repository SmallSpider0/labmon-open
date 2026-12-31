"""共享容量摘要混版回归。旧读法和字段顺序独立冻结，避免读写两端一起改错。"""
import json
from pathlib import Path
from unittest.mock import patch

from tests.sizes import SmallTest
from tests.worker.helpers import UnitBase, gpu_info, running_entry
from tests.worker.test_backlog import row, view as room_view

ROOM_JOB = ("t0", "t1", "name", "gpus", "vram", "ram", "cpu", "ngpu", "excl", "tag", "hold", "idle", "wait")


def _legacy_read(r):
    return dict(zip(ROOM_JOB, r))


class RoomProtocolTest(UnitBase, SmallTest):
    def setUp(self):
        super().setUp()
        self.now = self.hosts.freeze(1000000.0)
        w = self.hosts.worker("peer")
        w.info = gpu_info("peer", 2)
        w.running["r"] = dict(running_entry("r", "p", ["GPU-peer-1", "GPU-peer-0"], t0=self.now - 10,
                                            excl="gpu", key="r"), tag="hi")
        w.run_end = lambda j, t, **kw: self.now + 600
        self.peer = w
        self.snap = self.m.sim_snapshot(w.snapshot({}, now=self.now), None)
        self.view = self.m.shared_room(self.snap, self.snap["jobs"], self.now, nrun=1)
        self.raw = self.view["jobs"][0]

    def test_fair_metadata_keeps_fixed_room_columns(self):
        job = self.snap["jobs"][0]
        job.update(pool="a", fair_charge=False, fair_owner="x", fair_epoch="1")
        view = self.m.shared_room(self.snap, [job], self.now, nrun=1)
        self.assertEqual(view["jobs"][0], self.raw)
        restored = self.m._RoomHost(view).own[0]
        for k in ("pool", "fair_charge", "fair_owner", "fair_epoch"):
            self.assertEqual(restored[k], job[k])
        self.assertEqual(restored["gpus"], self.m._RoomHost(self.view).own[0]["gpus"])

    def test_old_reader_consumes_real_forecast(self):
        w = self.peer
        (self.d / "demo.txt").write_text("next|true # vram=10 est_min=2\n", encoding="utf-8")
        q = dict(self.m.load_queue({"_slug": "qs", "root": str(self.d), "jobs": "demo.txt", "project": "pb"}), shared="pool1")
        Path(q["state"]).mkdir(parents=True, exist_ok=True)
        w.queue_durs([q])
        w.shared_peers = lambda q: {"peer": {"take": True}}
        w.forecast([q], [], {}, self.now, self.m.POLICY)
        expected = dict(t0=self.now - 10, t1=self.now + 600, name="r", gpus=[1, 0], vram=[10240.0, 10240.0],
                        ram=4.0, cpu=2.0, ngpu=2, excl="gpu", tag="hi", hold=0, idle=0, wait=[])
        self.assertEqual(self.m.ROOM_JOB, ROOM_JOB)
        self.assertEqual(len(w.shv["jobs"]), 1)
        for r in w.shv["jobs"]:
            self.assertIs(type(r), list)
            self.assertEqual(len(r), len(ROOM_JOB))
            old = _legacy_read(r)
            self.assertEqual({k: type(v) for k, v in old.items()}, {k: type(v) for k, v in expected.items()})
            self.assertEqual(json.dumps(old), json.dumps(expected))
        self.assertEqual(w.shv["jobs"], self.view["jobs"])

    def test_short_full_long_and_named_rows_agree(self):
        ref = self.m._RoomHost(self.view).own
        key = self.m.room_key(self.view)
        named = _legacy_read(self.raw)
        for r in (self.raw, tuple(self.raw[:10]), self.raw + [{"future": 1}], dict(named, version=2, extra=[3])):
            with self.subTest(r=r):
                view = dict(self.view, jobs=[r])
                self.assertEqual(self.m.room_key(view), key)
                self.assertEqual(self.m._RoomHost(view).own, ref)
        tiny = self.m._RoomHost(dict(self.view, jobs=[[None, None, "a"], {"name": "a"}])).own
        self.assertEqual(len(tiny), 2)
        for y in tiny:
            self.assertEqual((y["t0"], y["t1"], y["gpus"], y["vram"], y["cpu"], y["ram"], y["ngpu"]),
                             (None, None, [], {}, 0.0, 0.0, 0))

    def test_bad_rows_keep_wire_indices_and_running_boundary(self):
        live = dict(name="r", t1=None, wait=[["p", "next"], None, ["bad"]])
        view = dict(self.view, jobs=[None, live, 3, "bad", {}, [], self.raw], nrun=2, nkeep=6,
                    proj={"1": "p", "6": "q"}, est_t1={"1": self.now + 60}, vrel=[1])
        before = json.dumps(view)
        host = self.m._RoomHost(view)
        self.assertEqual([y["project"] for y in host.own], ["p", "q"])
        self.assertEqual((host.nrun, host.own[0]["est_t1"], host.own[0]["vrel"]), (1, self.now + 60, True))
        self.assertEqual(host.skip({"project": "p", "name": "next"}), (0,))
        self.assertEqual(len(self.m._RoomHost(view, drop_book=True).own), 1)
        self.assertEqual(len(self.m.room_run_snap({"shared_room": view}, self.now)["jobs"]), 1)
        priv = self.m.forecast._pack_priv([dict(key="q", project="p", jobs=[row("a", 1)])], {"q": [0, 1]})
        lane, = self.m.forecast._unpack_priv("peer", priv, host, self.now)
        self.assertEqual([r[2] for r in lane["run"]], [self.now + 60])
        self.assertNotEqual(self.m.room_key(view), self.m.room_key(dict(view, jobs=[live, None] + view["jobs"][2:])))
        self.assertEqual(json.dumps(view), before)

    def test_dirty_fields_preserve_gpu_pairing_and_usable_peer(self):
        dirty = dict(name="x", t0="bad", t1=float("inf"), cpu=True, ram=10**500, ngpu=-1, tag={}, excl=[],
                     gpus=[None, "1", False, -1, 0], vram=[50, "32", 70, 90, float("nan")],
                     wait=[[], [[], "x"], ["p", "next"]], hold="0", idle="false", project="forged", _ps=[2])
        view = dict(self.view, jobs=[dirty, None, self.raw], nrun=3)
        job = self.m._RoomHost(view).own[0]
        self.assertEqual((job["gpus"], job["vram"], job["ngpu"]), (["c1", "c0"], {"c1": 32.0, "c0": 0.0}, 2))
        self.assertEqual((job["cpu"], job["ram"], job["t0"], job["t1"], job["excl"], job["tag"]), (0, 0, None, None, None, None))
        self.assertFalse(job["hold"] or job["idle"] or "_ps" in job)
        self.assertEqual(job["wait"], [["p", "next"]])
        self.assertEqual(job["project"], "p")
        self.assertTrue(self.m.room_key(view))
        q = dict(key="q", project="p", hosts=["peer"], par=1, since=self.now, run=[], jobs=[row("next", 1)])
        out, _ = self.m.backlog_sched(self.now, [q], {"peer": view})
        self.assertEqual(out[0]["t0"], self.now + 600)
        for jobs in (None, 1, {}, "bad"):
            v = dict(view, jobs=jobs)
            self.assertEqual(self.m._RoomHost(v, drop_book=True).own, [])
            self.assertTrue(self.m.room_key(v))

    def test_gpu_indices_are_exact_and_keep_peak_per_card(self):
        big = 2**53 + 1
        bad = [True, False, -1, 0.5, "1.0", "1e0", "-1e-400", "1.00000000000000001",
               float(2**53), float("nan"), float("inf"), "1_0"]
        decode = self.m.pure.decode_room_job
        self.assertEqual(decode(dict(name="r", gpus=bad))["gpus"], [])
        job = decode(dict(name="r", gpus=["2", 0, 2.0, "00", 2, str(big), big + 2, float(2**53 - 1)],
                          vram=[32, 64, 128, "bad", 0, 1, 2, 3]))
        self.assertEqual(job["gpus"], [2, 0, big, big + 2, 2**53 - 1])
        self.assertEqual(job["vram"], [128, 64, 1, 2, 3])
        self.assertEqual(job["ngpu"], 5)

    def test_backlog_waits_for_full_card_despite_dirty_duplicate(self):
        q = dict(key="q", project="p", hosts=["peer"], par=1, since=self.now, run=[], jobs=[row("next", 1)])
        view = room_view((2, 40))
        key = self.m.room_key(view)
        for other in ("0", "-1e-400"):
            with self.subTest(other=other):
                live = dict(_legacy_read(view["jobs"][0]), gpus=[0, other], vram=[40960, 0])
                del live["ngpu"]
                dirty = dict(view, jobs=[live])
                out, stuck = self.m.backlog_sched(self.now, [q], {"peer": dirty})
                self.assertEqual(stuck, {})
                self.assertEqual(out[0]["t0"], self.now + 120)
                self.assertEqual(self.m.room_key(dirty), key)

    def test_priv_window_counts_each_live_row_once(self):
        # 坏行使原行号 1 映射到下标 0。原行号 2 仅由 nkeep 保留，不能占在跑窗口。
        live = dict(name="live", t0=self.now - 60, t1=self.now + 120)
        future = dict(name="future", t0=self.now + 120, t1=self.now + 240)
        view = dict(room_view((0, 40)), jobs=[None, live, future], nrun=2, nkeep=3)
        for ri, par, clean, wait in (([1, 1], 2, [1], 0), ([1, 2], 2, [1], 0), (1, 1, [], 0),
                                     ([True, 1.0, "1", [], -1, 0, 3], 1, [], 0), ((1, 1), 1, [1], 120)):
            with self.subTest(ri=ri):
                q = dict(key="q", project="p", par=par, since=self.now, jobs=[row("next", 1)])
                lane, = self.m.forecast._pack_priv([q], {"q": clean})
                dirty = dict(view, priv=[dict(lane, ri=ri)])
                result = {}
                self.m.backlog_sched(self.now, [], {"peer": dirty}, priv_out=result, priv_host="peer")
                self.assertEqual(result[(0, 0)]["t0"], self.now + wait)
                self.assertEqual(self.m.room_key(dirty), self.m.room_key(dict(view, priv=[lane])))

    def test_priv_without_nrun_keeps_reference_order_within_nkeep(self):
        jobs = [dict(name=name, t1=self.now + 60) for name in ("a", "b", "c")]
        q = dict(key="q", project="p", jobs=[row("next", 1)])
        priv = self.m.forecast._pack_priv([q], {"q": [1, 0, 1, 2]})
        view = dict(room_view((0, 40)), jobs=jobs, nkeep=2, priv=priv)
        host = self.m._RoomHost(view, drop_book=True)
        lane, = self.m.forecast._unpack_priv("peer", priv, host, self.now)
        self.assertEqual([r[1] for r in lane["run"]], ["b", "a"])
        key = self.m.room_key(view)
        self.assertEqual(key, self.m.room_key(dict(view, priv=[dict(priv[0], ri=[1, 0])])))
        self.assertNotEqual(key, self.m.room_key(dict(view, priv=[dict(priv[0], ri=[0, 1])])))

    def test_fallback_and_claim_end_use_original_row(self):
        w = self.w
        live = dict(name="r", t0=str(self.now), t1=None)
        view = dict(self.view, jobs=[False, live, [None, None, "r"]], nrun=2, proj={"1": "p"})
        w.peer_st = {"peer": dict(shared_room=view, running=[dict(name="r", project="p", t0=self.now)])}
        filled = w._peer_room_fallback("peer", view, self.now, self.m.POLICY)
        self.assertNotIn("est_t1", view)
        self.assertEqual(set(filled["est_t1"]), {"1"})
        view["est_t1"] = {"1": self.now + 90, "2": self.now + 30}
        ends, _ = w._forecast_ext_claims({"project": "p"}, [("r", None, None, "peer")], self.now, self.m.POLICY)
        self.assertEqual(ends[0][2], self.now + 90)

    def test_decode_once_per_row_and_stop_at_limit(self):
        view = dict(self.view, jobs=[self.raw] * 500)
        pure = self.m.pure
        with patch.object(pure, "decode_room_job", wraps=pure.decode_room_job) as decode:
            self.m.room_key(view)
            self.assertEqual(decode.call_count, 500)
            self.m._RoomHost(view, drop_book=True)
            self.assertEqual(decode.call_count, 501)

    def test_plan_key_decodes_peer_once_across_lists_and_refreshes(self):
        w, m = self.w, self.m
        w.info = gpu_info("t")
        qs = [dict(key="q%d" % i, project="p", shared="pool", state=str(self.d), root=str(self.d),
                   jobs="%d.txt" % i) for i in range(20)]
        peer = {"take": True, "more": 1}
        w.shared_peers = lambda q: {"peer": peer}
        w.peer_st = {"peer": dict(shared_room=self.view)}
        pol = dict(m.POLICY, pool="pool", claim=[{"pool": "pool", "projects": None}])

        def plan_key():
            fc = m.forecast.build_forecast_input(w, qs, [], {}, self.now, pol)
            return fc.key

        with patch.object(m.pure, "decode_room_job", wraps=m.pure.decode_room_job) as decode:
            first = plan_key()
            self.assertEqual(decode.call_count, 1)
            self.view["jobs"] = [dict(_legacy_read(self.raw), version=2)]
            self.assertEqual(plan_key(), first)
            self.view["jobs"][0]["t1"] += 120
            self.assertEqual(m.forecast._plan_changes(first, plan_key()), ["peer_room.jobs"])
        before = plan_key()
        peer["more"] = 2
        after = plan_key()
        self.assertEqual(before, after)
        self.view["mem"] = [10, 20, 30]
        self.assertEqual(m.forecast._plan_changes(after, plan_key()), ["peer_room.mem"])

    def test_room_deadbands_across_bucket_edges(self):
        view = self.view
        view.update(mem=[100, 8, 128], cpu=16, job_util={"0": 52})
        view["cards"][0][2] = 32768
        self.raw[:2] = [999960, 1000560]
        anchors = {}
        key = self.m.room_key(view, anchors=anchors)
        view.update(mem=[99.99, 8, 128], cpu=15.99, job_util={"0": 53})
        view["cards"][0][2] -= 1
        self.raw[:2] = [999959, 1000559]
        self.assertEqual(self.m.room_key(view, anchors, {}), key)
        view["job_util"]["0"] = 62
        self.assertNotEqual(self.m.room_key(view, anchors, {}), key)

    def test_peer_room_and_take_are_frozen_before_solving(self):
        w, m = self.w, self.m
        w.info = gpu_info("host-a")
        q, = self.hosts.queues({"queue-a": ["job-a|true # vram=10 ram=8 cpus=2 est_min=10"]}, "proj-a")
        q["shared"] = "pool"
        Path(q["state"]).mkdir(parents=True, exist_ok=True)
        w.queue_durs([q])
        view = m.shared_room(self.snap, [], self.now, nrun=0)
        view.update(mem=[100, 8, 128], cpu=16, cards=[[0, 40960, 40960, ""]])
        peer = {"take": True}
        w.shared_peers = lambda lane: {"host-b": peer}
        w.peer_st = {"host-b": dict(shared_room=view)}
        pol = dict(m.POLICY, pool="pool", claim=[dict(pool="pool", projects=None)])
        for g in w.info["gpus"]:
            g["free"] = 0
        data = m.forecast.build_forecast_input(w, [q], [], {}, self.now, pol)
        peer["take"] = False
        view["cards"].clear()
        w.peer_st.clear()
        self.assertEqual(m.forecast._forecast_plan_key(data), (data.key, data.next_anchors))
        result = m.forecast.solve_forecast(data)
        self.assertEqual(result["plan"]["lanes"][0]["jobs"][0]["host"], "host-b")

    def test_peer_fit_uses_pending_queue_and_ignores_hints(self):
        w, m = self.w, self.m
        w.info = gpu_info("host-a")
        q, = self.hosts.queues({"queue-a": ["job-a|true # vram=10 ram=8 cpus=2 est_min=10"]}, "proj-a")
        q["shared"] = "pool"
        Path(q["state"]).mkdir(parents=True, exist_ok=True)
        w.queue_durs([q])
        peer = {"take": True, "more": 1}
        w.shared_peers = lambda lane: {"host-b": peer}
        pol = dict(m.POLICY, pool="pool", claim=[dict(pool="pool", projects=None)])
        need = m.need_mb(w.qest[q["key"]]["job-a"]["vram"])
        view = m.shared_room(self.snap, [], self.now, nrun=0)
        view.update(mem=[100, 8, 128], cpu=16)
        view["cards"] = [[0, 40960, need, ""]]
        w.peer_st = {"host-b": dict(shared_room=view)}

        def run(offset):
            w.forecast([q], [], {}, self.now + offset, pol)
            return w.forecast_diag

        run(0)
        peer["more"] = 2
        w.spare_cards = lambda cards, now: [123]
        view.update(mem=[99.99, 8, 128], cpu=15.99)
        self.assertEqual(run(1)["reason"], "hit")
        view["cards"][0][2] -= 1
        self.assertIn("fit", run(2)["changed"])
        view["cards"][0][2] += 1
        self.assertIn("fit", run(3)["changed"])
        # 未翻转试放时也区分小幅波动和容量骤降。
        view["mem"][0] = 96
        self.assertEqual(run(3.5)["reason"], "soft_throttled")
        view["mem"][0] = 16
        diag = run(4)
        self.assertEqual(diag["reason"], "changed")
        self.assertTrue(diag["hard_changed"])
        self.assertNotIn("fit", diag["changed"])
        view["mem"][0] -= 0.01
        self.assertIn("fit", run(5)["changed"])
        view["mem"][0] = 100
        self.assertIn("fit", run(6)["changed"])
        view["cpu"] = 1.99
        self.assertIn("fit", run(7)["changed"])
        view["cpu"] = 2
        self.assertIn("fit", run(8)["changed"])
        view["cut"] = [self.now + 3600, False]
        self.assertEqual(run(9)["reason"], "changed")
        view["cut"][0] -= 1
        self.assertEqual(run(10)["reason"], "changed")
        current = Path(q["state"]) / "current"
        for attempt in (1, 2):
            current.write_text("job-a 123 2025-01-01 00:00:00 host-b a%d\n" % attempt, encoding="utf-8")
            self.assertIn("shared.claims", run(10 + attempt)["changed"])
        q["drain"] = True
        self.assertIn("topology", run(13)["changed"])
