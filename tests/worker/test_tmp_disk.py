"""临时盘异常只挡新任务，状态仍能沿原链路上报。"""
import errno
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from labmon import collect, overview, pool, users
from tests import fixtures
from tests.sizes import MediumTest


class TmpDiskTest(MediumTest):
    def setUp(self):
        self.root = fixtures.isolated(self)
        self.hosts = fixtures.Hosts(self.root, LABMON_LOCAL=str(self.root / "scratch"))
        self.addCleanup(self.hosts.close)
        self.w = self.hosts.worker("node-a")
        self.vfs = SimpleNamespace(f_files=10000000, f_favail=500000)

    def test_keepalive_failure(self):
        for err in (FileNotFoundError("无临时目录"), OSError(errno.ENOSPC, "空间不足")):
            with self.subTest(err=err), mock.patch("tempfile.TemporaryFile", side_effect=err):
                result = self.w.ka("start")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("临时盘", result.stderr)
                self.assertTrue(self.w.disk_gate["on"])
                self.assertIn("临时盘", Path(self.w.p.log).read_text())

    def test_inode_and_overlay(self):
        w = self.w
        with mock.patch("os.statvfs", return_value=self.vfs), mock.patch("tempfile.NamedTemporaryFile") as probe:
            self.vfs.f_favail = 100
            w.disk_events({}, {})
            self.assertTrue(w.disk_gate["tmp"])
            self.assertIn("inode", w.disk_gate["why"])
            self.vfs.f_favail = 80000
            w.disk_events({}, {})
            self.assertTrue(w.disk_gate["on"])
            probe.assert_not_called()
            self.vfs.f_favail = 500000
            probe.side_effect = OSError(errno.ENOSPC, "空间不足")
            w.disk_events({}, {})
            self.assertTrue(w.disk_gate["on"])
            probe.assert_called_once_with(dir="/tmp")
            probe.side_effect = None
            w.disk_events({}, {})
            self.assertTrue(w.disk_gate["on"])
            w._tmp_checked -= 31
            w.disk_events({}, {})
            self.assertFalse(w.disk_gate["on"])
            w.disk_events({}, {})
            self.assertEqual(probe.call_count, 2)

    def test_place_blocks_private_pool_and_joint(self):
        w, m = self.w, self.hosts.m
        q, = self.hosts.queues({"demo": ["unit|echo ok # gpus=0 cpus=1 ram=1"]})
        w.info = {"nproc": 8, "mem": {"limit": 64, "anon": 1}, "gpus": []}
        w.queue_durs([q])
        req = w.prep(m.queue_req(q, m.next_jobs(q)[0]), self.hosts.now(), {})
        self.vfs.f_favail = 0
        with mock.patch("os.statvfs", return_value=self.vfs):
            w.disk_events({}, {})
        for fields in ({}, {"shared": "test"}, {"shared": "domain", "joint": {"id": "group"}}):
            with self.subTest(fields=fields):
                r = dict(req, q=dict(q, **fields))
                why, _ = w.place(r, w.snapshot({}), launch=lambda *_: self.fail("不应启动"))
                self.assertIn("临时盘", why)
                self.assertNotIn("/tmp", why)

    def test_recover_requires_both_disks(self):
        w, pol = self.w, {"disk_stop_gb": 10}
        with mock.patch("os.statvfs", return_value=self.vfs):
            w.disk_events({"disk": [{"free": 9}]}, pol)
            self.vfs.f_favail = 0
            w.disk_events({"disk": [{"free": 11}]}, pol)
            self.assertTrue(w.disk_gate["work"] and w.disk_gate["tmp"])
            self.vfs.f_favail = 500000
            w._tmp_checked -= 60
            w.disk_events({"disk": [{"free": 11}]}, pol)
            self.assertTrue(w.disk_gate["on"])
            self.assertNotIn("临时盘", w.disk_gate["why"])
            w.disk_events({"disk": [{"free": 12}]}, pol)
            self.assertFalse(w.disk_gate["on"])

    def test_scratch_failure_releases_claim(self):
        w, m = self.w, self.hosts.m
        q = self.hosts.share("pool:test", "demo", ["unit|echo ok # gpus=0 cpus=1 ram=1"])
        w.info = {"nproc": 8, "mem": {"limit": 64, "anon": 1}, "gpus": []}
        w.queue_durs([q])
        req = w.prep(m.queue_req(q, m.next_jobs(q)[0]), self.hosts.now(), {})
        # 用已有文件挡住 mkdir，模拟本地目录不可写。
        with tempfile.NamedTemporaryFile(dir="/tmp") as f, mock.patch.object(m.common, "LOCAL", f.name):
            why, _ = w.start(q, req, [])
        self.assertIn("临时盘", why)
        self.assertTrue(w.disk_gate["on"])
        self.assertFalse(w.running)
        self.assertFalse((Path(q["state"]) / "unit.failed").exists())
        self.assertFalse(m.read_current(q["state"]))
        self.assertTrue(m.claim(q, "unit", "node-b", self.hosts.now())[0])

    def test_slot_write_failure(self):
        w = self.w
        slot_dir = Path(self.hosts.m.SLOTS)
        slot_dir.touch()
        req = dict(kind="slot", key="slot:test", name="unit", id="test", project="demo", ngpu=0, est={"cpus": 1})
        why, _ = w.grant(req, [])
        self.assertIn("临时盘", why)
        self.assertFalse(w.running)
        waiting = dict(req, why=why)
        w.note_waits([waiting], [req], self.hosts.now())
        self.assertTrue(w.disk_gate["tmp"])
        lines = Path(w.p.log).read_text()
        w.note_waits([waiting], [req], self.hosts.now())
        self.assertEqual(lines, Path(w.p.log).read_text())

    def test_status_and_pool(self):
        w = self.w
        with mock.patch.object(w, "sample"), mock.patch("tempfile.NamedTemporaryFile", side_effect=OSError(errno.ENOSPC, "空间不足")):
            w.tick([], True)
        st = json.loads(Path(w.p.status).read_text())
        self.assertTrue(st["disk_gate"]["tmp"])
        h = {"id": w.host, "worker": "auto", "standalone": True}
        st.update(gpu_procs_ok=True, shared_scope={"test": None}, shared_pools=["test"])
        st["info"].update(gpus=[dict(uuid="G0", total=24576, i=0)], disk=[dict(free=100, total=200)])
        e = fixtures.host_entry(h, st, now=st["t"], pool_map={})
        overview._annotate(e, h, [], {}, {}, st["t"])
        self.assertTrue(e["work_disk"]["disk_gate"]["tmp"])
        entries = {w.host: e}
        hd = {"ok": True}
        collect._attach_worker_summary(h, hd, entries)
        self.assertTrue(hd["disk_gate"] and hd["disk_tmp"])
        view = users._clean_host(e, set())
        for src in (view["status"], view["work_disk"]):
            self.assertTrue(src["disk_gate"]["on"] and src["disk_gate"]["tmp"])
            self.assertNotIn("why", src["disk_gate"])
        self.assertIn("/tmp", st["disk_gate"]["why"])
        st["queues"] = [{"project": "demo"}]
        snap = {"alerts": []}
        collect._storage({"id": "demo"}, snap, {"hosts": [e]}, st["t"])
        dg = snap["storage"]["standalone"][w.host]["disk_gate"]
        self.assertEqual(dg, view["status"]["disk_gate"])
        self.assertIn("临时盘", str(snap["alerts"]))
        self._check_pool(entries, st)

    def _check_pool(self, entries, st):
        now = st["t"]
        for gated in (True, False):
            if not gated:
                entries["node-b"] = dict(worker_up=True, status=dict(st, disk_gate=None))
            views = [pool._host_view(h, {}, entries, now) for h in entries]
            index = pool._PoolQueueIndex("test", {"hosts": list(entries)}, [], entries)
            expected = "disk_gate" if gated else None
            self.assertEqual(pool.joint_capacity(entries, list(entries), 1, 1, now)[0], expected)
            self.assertEqual(pool._pool_gpu_classifier(index, entries, views, now)(1)[0], expected, views)
            self.assertEqual(pool.pool_gpu_stats(views)["sched_free_gpus"], int(not gated))
