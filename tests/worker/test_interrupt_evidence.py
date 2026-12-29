"""用合成任务验证停止证据、接管和历史转送。"""
import json
import signal
from pathlib import Path
from unittest.mock import patch

from labmon import config, fleetops, overview, queuectl
from tests.fixtures import isolated, usage_row
from tests.sizes import MediumTest, SmallTest
from tests.worker.helpers import UnitBase, running_entry
from tests.worker.test_backlog import view


class InterruptEvidenceTest(UnitBase, MediumTest):
    def setUp(self):
        super().setUp()
        self.board = isolated(self, primary=True, reset_overview=True)
        (self.board / "hosts.toml").write_text('[[hosts]]\nid = "t"\nssh = ""\n')
        self.now = self.hosts.freeze(round(self.hosts.now()))
        self.cards(40000)
        self.q, = self.hosts.queues({"q": ["step|true # est_min=2"]}, "p")
        self.st = Path(self.q["state"])
        self.st.mkdir(parents=True, exist_ok=True)
        self.j = running_entry("step", "p", ["GPU-a"], t0=self.now - 7200, est_min=2, key=self.q["key"])
        self.j.update(q=self.q, stop="file:.stop", use={"sus_s": 600}, prog_min=300)
        self.w._add_running(self.j)
        self.w.alive_job = lambda job: True
        self.w.send_signal = lambda job, sig: None

    def request(self, **kw):
        j = self.j
        req = dict(project=j["project"], name=j["name"], pid=j["pid"], t0=j["t0"], **kw)
        self.m.run_op("queue_kill", dict(host=self.w.host, worker_home=self.m.HOME, req=req))
        return self.w.load_kills()

    def finish(self, rc=None):
        if rc is not None:
            Path(self.m.rc_path(self.q["state"], "step", self.j.get("attempt"))).write_text(rc)
        self.w.finish(self.j["key"])
        self.w.reload_hist()
        rec, = self.w.hist
        return rec

    def test_renew_to_worker_and_authorized_history(self):
        def local_op(hid, home, op, spec, **kw):
            self.assertEqual(home, self.m.HOME)
            return self.m.run_op(op, spec)

        self.w.write_status([self.q], [], {}, self.m.POLICY, {}, self.now)
        status = json.loads(Path(self.w.p.status).read_text())
        pending, _ = fleetops._pending_grace_jobs(status["running"], set())
        cfg = config.host_defaults(dict(id=self.w.host, ssh="", worker_home=self.m.HOME))
        entry = overview._host_entry(cfg, None, None, False, None, self.board, self.now)
        with patch.object(queuectl, "_run_remote", local_op):
            sent, _, _, errors = fleetops._send_grace_stops(
                pending, self.w.host, {}, entry, status["caps"], queuectl.graceful_stop_job)
        self.assertEqual((sent, errors), (["step"], []))
        self.assertTrue(self.w.load_kills())
        self.assertTrue(Path(self.q["root"], ".stop").exists())
        self.assertEqual(self.j["stop_reason"], "lease_stop")
        rec = self.finish("0")
        self.assertEqual((rec["stop_reason"], rec["requeued"], rec["min"], rec["sus"]), ("lease_stop", True, 110, 600))
        self.assertFalse(self.m.ran_ok(rec))
        rows = [rec, rec, dict(rec, project="x", name="hidden"), dict(rec, name="copy", proxy="other")]
        overview._keep_usage(self.board, self.w.host, rows, self.now, {})
        dest = config.host_defaults(dict(id="u", standalone=True, ssh=""))
        payload = overview._hist_payload(dest, [{"id": "p"}, {"id": "x"}], self.now, allowed={"p"})
        peer = self.hosts.worker("u")
        Path(peer.p.hist_shared).write_text(json.dumps(payload))
        row, = self.m.load_hist({}, host=peer.host, standalone=True)
        self.assertEqual((row["project"], row["stop_reason"], row["min"]), ("p", "lease_stop", 110))
        self.assertTrue(row["shared_hist"] and row["requeued"])
        self.assertFalse(self.m.ran_ok(row))

    def test_manual_overrides_grace(self):
        self.assertTrue(self.request(mode="grace_stop"))
        self.assertTrue(self.request(stop_reason="lease_stop"))
        rec = self.finish("0")
        self.assertEqual((rec["stop_reason"], rec["rc"], rec["requeued"]), ("kill", None, False))

    def test_already_exited_before_manual_kill(self):
        (self.st / "step.rc").write_text("0")
        with patch.object(self.w, "send_signal") as send:
            self.assertTrue(self.request())
            send.assert_called_once_with(self.j, signal.SIGTERM)
        self.assertIsNone(self.w.usage_rec(self.j, "0", None, False)["stop_reason"])
        rec = self.finish()
        self.assertIsNone(rec["stop_reason"])
        self.assertIsNone(rec["rc"])
        self.assertFalse(rec["requeued"])
        self.assertTrue((self.st / "step.failed").exists())

    def test_timeout_overrides_file_stop(self):
        self.assertTrue(self.request(mode="grace_stop"))
        self.j.update(timeout_min=1, mono_t0=0)
        self.w.check_timeouts(mono_now=120)
        rec = self.finish()
        self.assertEqual((rec["stop_reason"], rec["fail_reason"]), ("timeout", "timeout"))

    def test_no_evidence(self):
        self.w.send_stop = lambda *args: False
        self.assertFalse(self.request(mode="grace_stop"))
        for rc in ("0", "1", None):
            self.assertIsNone(self.w.usage_rec(self.j, rc, None, False).get("stop_reason"))
        self.assertIsNone(self.finish().get("stop_reason"))

    def test_normal_completion(self):
        self.assertFalse(self.request(mode="grace_stop", t=self.now - self.m.KILL_EXPIRE_S - 1))
        rec = self.finish("0")
        self.assertTrue(self.m.ran_ok(rec))
        self.assertIsNone(rec.get("stop_reason"))
        self.assertTrue((self.st / "step.done").exists())

    def test_code_failure(self):
        rec = self.finish("2")
        self.assertIsNone(rec.get("stop_reason"))
        self.assertFalse(self.m.ran_ok(rec))
        self.assertTrue((self.st / "step.failed").exists())

    def test_already_exited_before_request(self):
        (self.st / "step.rc").write_text("0")
        self.assertTrue(self.request(mode="grace_stop"))
        rec = self.finish()
        self.assertTrue(rec["requeued"])
        self.assertIsNone(rec.get("stop_reason"))

    def test_slot_grace_and_legacy_completion(self):
        self.j.update(kind="slot", id="slot", q=None, stop="term")
        self.assertTrue(self.m.ran_ok(self.w.usage_rec(self.j, None, None, False)))
        self.assertTrue(self.request(mode="grace_stop"))
        rec = self.finish()
        self.assertEqual(rec["stop_reason"], "lease_stop")
        self.assertFalse(self.m.ran_ok(rec))

    def test_slot_without_requeue_keeps_legacy_duration(self):
        self.j.update(kind="slot", id="slot", q=None)
        self.assertTrue(self.request())
        rec = self.finish()
        self.assertIsNone(rec.get("stop_reason"))
        self.assertEqual(self.m.duration([rec], rec, rec["gpu"])["admit_min"], 110)

    def test_duplicate_claim_and_request(self):
        q, w = self.q, self.w
        att, why = self.m.claim(q, "step", w.host, self.j["t0"])
        self.assertEqual(att, 1, why)
        self.j["attempt"] = att
        self.assertTrue(self.m.confirm_claim(q, "step", w.host, att, self.j["pid"]))
        self.assertIsNone(self.m.claim(q, "step", "u", self.now)[0])
        self.assertTrue(self.request(mode="grace_stop"))
        self.assertFalse(self.request(mode="grace_stop"))
        rec = self.finish()
        self.assertEqual((rec["attempt"], rec["stop_reason"]), (1, "lease_stop"))
        self.assertFalse(self.m.settle(q, "step", self.j["pid"], w.host, att))
        self.assertEqual(len(Path(w.p.usage).read_text().splitlines()), 1)

    def test_pause_and_manual_requeue(self):
        self.w.stop_job(self.j)
        self.assertIsNone(self.w.usage_rec(self.j, None, None, True).get("stop_reason"))
        self.assertTrue(self.request(requeue=True))
        rec = self.finish("0")
        self.assertEqual((rec["stop_reason"], rec["requeued"]), ("kill", True))
        self.assertFalse(self.m.ran_ok(rec))

    def test_oom(self):
        logs = Path(self.q["logs"])
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "step.log").write_text("CUDA out of memory\n")
        rec = self.finish("1")
        self.assertEqual((rec["oom"], rec["stop_reason"]), ("vram", "oom"))
        self.assertEqual(self.w.usage_rec(self.j, "137", "ram", False)["stop_reason"], "oom")

    def test_restart_matches_attempt(self):
        self.j.update(stop="term", attempt=1)
        self.assertTrue(self.request(mode="grace_stop"))
        self.w.write_status([self.q], [], {}, self.m.POLICY, {}, self.now)
        for att, reason in ((1, "lease_stop"), (2, None)):
            w = self.hosts.worker(self.w.host)
            with patch.object(self.m, "alive", return_value=True):
                w.adopt(self.q, ("step", self.j["pid"], self.j["t0"], w.host, att))
            j, = w.running.values()
            self.assertEqual(j.get("stop_reason"), reason)
            self.assertEqual(w.usage_rec(j, None, None, True).get("stop_reason"), reason)

    def test_file_stop_restart_does_not_create_signal_state(self):
        self.assertTrue(self.request(mode="grace_stop"))
        self.w.write_status([self.q], [], {}, self.m.POLICY, {}, self.now)
        w = self.hosts.worker(self.w.host)
        with patch.object(self.m, "alive", return_value=True):
            w.adopt(self.q, ("step", self.j["pid"], self.j["t0"], w.host))
        j, = w.running.values()
        self.assertFalse(j.get("stopping"))
        self.assertIsNone(j.get("stop_reason"))

    def test_fenced_while_waiting_for_lock(self):
        self.j["attempt"] = 1
        current = self.st / "current"
        current.write_text(self.m.cur_line("step", self.j["pid"], self.j["t0"], self.w.host, 1))
        self.assertTrue(self.request(mode="grace_stop"))
        self.assertIsNone(self.w.usage_rec(dict(self.j, void="作废"), "0", None, True).get("stop_reason"))
        with patch.object(self.m.queue, "settle", side_effect=OSError):
            self.w.finish(self.j["key"])
        self.assertFalse(Path(self.w.p.usage).exists())
        new = self.m.cur_line("step", 0, self.now, "u", 2)
        current.write_text(new)
        self.w.drain_unsettled()
        self.w.drain_unsettled()
        self.assertEqual(current.read_text(), new)
        self.w.reload_hist()
        rec, = self.w.hist
        self.assertTrue(rec["fenced"] and rec["requeued"])
        self.assertIsNone(rec.get("stop_reason"))
        self.assertGreater(rec["gpu_s"], 0)


class SchedulingParityTest(UnitBase, SmallTest):
    def outcome(self, rows, resets):
        m, w, now = self.m, self.w, self.hosts.now()
        w.hist = m.HistRows(rows)
        r = m.new_req("queue", "q", "p", "step", est_min=2, vram=2, ram=1)
        d = m.duration(w.hist, r, "A", resets=resets)
        est = m.estimate(w.hist, r, resets=resets)
        ix = m.hist_index(w.hist, resets, dur=True)
        r["admit_min"] = m.pure.admit_minutes(ix.admit, r)
        self.assertEqual((r["admit_min"], d["min"]), (2, 2) if resets else (10, 10))
        spec = w.job_spec(r["name"], r, est, d["min"], cut=d["cut"])
        lane = dict(key="q", kind="queue", project="p", since=now, jobs=[spec], par=1, run=[], hosts=["t", "u"], allowed=None)
        snap = w.snapshot({}, now=now)
        placed = m.place(dict(spec, key="q", project="p", allowed=None), snap, now)
        single = m.simulate(now, snap, [lane], set(), cut=(now + 18000, False))
        shared = m.backlog_sched(now, [lane], {h: view((0, 40), cut=(300, False)) for h in lane["hosts"]})
        self.assertTrue(placed[0] and single[0] and shared[0])
        share = w.share_pair(now, m.POLICY)
        self.assertGreater(share[0]["p"], 0)
        self.assertGreater(share[1]["p"], 0)
        self.assertEqual(m.cut_min(spec), 300 if rows[-1].get("stop_reason") else (3 if resets else 12))
        return est, {k: v for k, v in d.items() if not k.startswith("cut")}, placed, single, shared, share

    def test_long_interruption_only_changes_cut(self):
        now = self.hosts.freeze(1_000_000)
        self.cards(40000)
        ok = usage_row("step", "p", now - 20600, now - 20000, gpu="A", est_min=2)
        self.assertTrue(self.m.ran_ok(ok))
        for rc in ("0", None, "143"):
            old = usage_row("step", "p", now - 18000, now, rc=rc, requeued=True, gpu="A", est_min=2,
                            ram_peak=8, cores_peak=4, gpu_s=9000, c_spans=[[now - 9000, now]])
            row = dict(old, stop_reason="lease_stop")
            self.assertFalse(self.m.ran_ok(row))
            self.assertEqual(self.m.ran_ok(old), self.m.ran_ok(row))
            groups = {}
            self.m.pure.add_admit_sample(groups, row)
            self.assertEqual(groups, {})
            for resets in ([], [dict(project="p", all_tags=True, dur=True, t=now - 19000)]):
                self.assertEqual(self.outcome([ok, old], resets), self.outcome([ok, row], resets))
