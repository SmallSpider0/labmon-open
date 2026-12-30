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
                        timeout_min=50, mono_elapsed=1800, pool_max_job_min=20)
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
