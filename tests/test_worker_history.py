"""独立机通过看板转送短时池的准入证据。"""
import json
import time
from pathlib import Path

from labmon import overview, records, store
from labmon.worker import pure, sched
from tests import fixtures
from tests.sizes import MediumTest


class RunHistoryTest(MediumTest):
    def test_overrun_transport(self):
        root = fixtures.isolated(self, primary=True)
        now = time.time()
        evidence = dict(kind="overrun", overrun_triggered=True, overrun_at=now-100, equiv_run_min=20, equiv_run_s=1200,
                        timeout_min=50, mono_elapsed=1800, pool_max_job_min=20, fair_owner="user_a",
                        pool="pool_short", cmd_sig=pure.command_sig(dict(cmd="python train.py")))
        row = dict(t0=now-100, t1=now-100, project="p", name="job_s0", rc="unknown", tag="batch", min=0,
                   attempt_id="overrun:demo", gpu_s=0, shared_hist=True, **evidence)
        self.assertFalse(store.usage_row_totals(row))
        for _ in range(2):
            overview._keep_usage(root, "srv-1", [row], now, {})
        wake, = records.told(now)
        self.assertEqual((wake["projects"], wake["severity"], wake["category"], wake["quiet"]),
                         (["p"], "info", "project_alert", True))
        host = dict(id="srv-2", standalone=True)
        payload = overview._hist_payload(host, [dict(id="p")], now, allowed={"p"})
        item, = payload["rows"]
        self.assertEqual({k: item[k] for k in evidence}, evidence)
        with fixtures.Hosts(root) as hosts:
            w = hosts.worker(host["id"])
            Path(w.p.dir, "hist_shared.json").write_text(json.dumps(payload))
            rows = hosts.m.load_hist({}, host=w.host, standalone=True)
            self.assertTrue(rows[0]["shared_hist"])
            index = sched.HistIndex(rows)
            self.assertFalse(index.ok_all or index.interrupts or index.completed)
            for req in (dict(name="job_s1"), dict(name="other", tag="batch")):
                self.assertGreater(pure.admit_minutes(index.admit, dict(req, project="p")), 20)

    def test_maintenance_transport(self):
        root = fixtures.isolated(self, primary=True)
        now = time.time()
        row = dict(project="proj_alpha", fair_owner="user_a", name="job_l07_s0", kind="maintenance",
                   cmd_sig=pure.command_sig(dict(cmd="python train.py")), pool="pool_short", pool_max_job_min=20,
                   min=0, t0=now-60, t1=now, gpu_s=0, rc="unknown", attempt_id="maintenance:job_l07_s0")
        overview._keep_usage(root, "node_a", [row], now, {})
        host = dict(id="node_b", standalone=True)
        def rows(allowed):
            return overview._hist_payload(host, [dict(id=row["project"])], now, allowed=allowed)
        self.assertFalse(rows(set()))
        item, = rows({row["project"]})["rows"]
        self.assertEqual(item["cmd_sig"], row["cmd_sig"])
        self.assertFalse(pure.usage_result(item))
        self.assertTrue(sched.HistIndex([item]).trials["pool_short"]["@user_a"])
        self.assertFalse(records.told(now))

    def test_recovery_transport(self):
        root = fixtures.isolated(self, primary=True)
        now = time.time()
        row = dict(project="proj_alpha", name="job_a", fair_owner="user_a", pool="pool_short",
                   kind="overrun", t0=now-600, t1=now-600, overrun_at=now-600, min=0, rc="unknown",
                   overrun_triggered=True, equiv_run_min=20, pool_max_job_min=20, attempt_id="overrun:demo")
        done = dict(row, t0=now-2000, t1=now-300, kind="queue", rc="0", min=25, attempt_id="demo")
        ok = dict(project=row["project"], name="job_b", fair_owner="user_a", fair_id="sample", pool="pool_long",
                  kind="queue", min=2, equiv_run_min=2, rc="0", t0=now-130, t1=now-10)
        overview._keep_usage(root, "srv-1", [row, done, ok], now, {})
        payload = overview._hist_payload(dict(id="srv-2", standalone=True), [dict(id=row["project"])],
                                         now, allowed={row["project"]})
        pol = dict(pool=row["pool"], own={row["project"]: "user_a"}, max_job_min=20)
        ix = sched.HistIndex(payload["rows"])
        self.assertEqual(ix.recoveries["@user_a"]["sample"], (ok["t1"], 2))
        self.assertEqual(list(ix.trial_ends.values()), [done["t1"]])
        self.assertTrue(ix.trials)
        sched.trial_policy(pol, ix, ())
        self.assertNotIn("trial_serial", pol)
