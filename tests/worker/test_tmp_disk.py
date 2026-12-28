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

    def _root(self, free, fs="overlay", separate=False, fallback=False, *,
              upper="/var/lib/docker/overlay2/unit/diff", base="/var/lib/docker/containers/unit",
              bind_fs="xfs", tmp=(1500, 1300), host_total=4096):
        proc = self.root / "proc" / "self"
        proc.mkdir(parents=True, exist_ok=True)
        opts = f"rw,upperdir={upper},workdir=/work" if upper else "rw"
        bind_opts = "rw,prjquota" if bind_fs == "xfs" else "rw"
        lines = [f"1 0 0:1 / / rw - {fs} root {opts}", f"2 1 8:1 {base}/hosts /etc/hosts rw - {bind_fs} disk {bind_opts}",
                 f"3 1 8:1 {base}/resolv.conf /etc/resolv.conf rw - {bind_fs} disk {bind_opts}"]
        if separate:
            lines.append("4 1 0:2 / /tmp rw - tmpfs tmpfs rw")
        (proc / "mountinfo").write_text("\n".join(lines))
        m = self.hosts.m
        m.PROC = str(proc.parent)

        def usage(path):
            if fallback and str(path).endswith("/etc/hosts"):
                raise OSError
            total, left = (host_total, free) if "/etc/" in str(path) else (1500, 1300)
            if str(path).endswith("/tmp"):
                total, left = tmp
            return SimpleNamespace(total=int(total * m.GIB), free=int(left * m.GIB), used=int((total - left) * m.GIB))

        with mock.patch.object(m.measure.shutil, "disk_usage", usage):
            return m.rootfs_info()

    def test_host_free_status_and_recovery(self):
        from labmon import health
        w = self.w
        w.info = {"rootfs": self._root(15)}
        with mock.patch.object(w, "sample"):
            w.tick([], True)
        st = json.loads(Path(w.p.status).read_text())
        root = st["info"]["rootfs"]
        self.assertTrue(root["ok"])
        self.assertEqual((root["host_total"], root["host_free"]), (4096, 15))
        self.assertEqual((root["tmp_free_gb"], root["tmp_effective_free_gb"]), (1300, 15))
        self.assertTrue(st["disk_gate"]["on"] and st["disk_gate"]["tmp"])
        detail = health._worker_detail("disk_gate", health.AlertEvent("first", 0), {"status": st}, {}, 600)
        for msg in (self.hosts.m.cli.format_status(st), str(detail)):
            self.assertIn("容器配额余 1300.0 GiB / 宿主机实余 15.0 GiB", msg)
        self.assertIn("actual host", detail.render("en"))
        w.disk_events({}, {})
        self.assertTrue(w.disk_gate["on"])
        for free, gated in ((20, True), (21, True), (22, False), (20, False)):
            w.disk_events({"rootfs": self._root(free)}, {})
            self.assertEqual(w.disk_gate["on"], gated)

    def test_mount_boundaries(self):
        for fs, separate, expected in (("overlay", False, 15), ("overlay", True, 1300), ("ext4", False, 1300)):
            root = self._root(15, fs, separate, fallback=True)
            self.assertEqual(root["tmp_effective_free_gb"], expected)
            self.assertEqual("host_free" in root, fs == "overlay")
            self.w.disk_events({"rootfs": root}, {})
            self.assertEqual(self.w.disk_gate["on"], expected == 15)

    def test_docker_data_root_partition(self):
        root = self._root(15, base="/containers/unit")
        self.assertTrue(root["ok"])
        self.assertEqual(root["host_free"], 15)
        self.assertEqual(root["tmp_effective_free_gb"], 15)
        self.w.disk_events({"rootfs": root}, {})
        self.assertTrue(self.w.disk_gate["on"] and self.w.disk_gate["tmp_space"])

    def test_unrelated_bind_mounts(self):
        # 隐藏 upperdir 时无法判断同卷，不能拿绑定文件的余量限流。
        for opts in ({"upper": ""}, {"base": "/etc"}, {"base": "/other"}, {"base": "/mnt/other"}, {"base": "/var/lib/containerd/unit"},
                     {"upper": "/data/layers/unit", "base": "/containers/unit"}, {"bind_fs": "tmpfs", "base": "/containers/unit"},
                     {"upper": "/mnt/a/diff", "base": "/mnt/b/unit"}, {"bind_fs": "tmpfs"}, {"bind_fs": "ramfs"}):
            with self.subTest(opts=opts):
                root = self._root(1, **opts)
                self.assertNotIn("host_free", root)
                self.assertNotIn("host_total", root)
                self.assertFalse(root["ok"])
                self.assertEqual(root["tmp_effective_free_gb"], 1300)
        root = self._root(1, upper="/data/store/layers/unit", base="/data/store/files")
        self.assertEqual(root["host_free"], 1)
        self.assertEqual(root["tmp_total_gb"], 1500)
        self.assertEqual(self._root(1, host_total=8)["tmp_total_gb"], 8)

    def test_small_tmp_volume(self):
        w = self.w
        pol = w.policy()
        for free, gated in ((8, False), (1, True), (2, True), (2.5, False)):
            root = self._root(1, separate=True, tmp=(8, free))
            self.assertEqual(root["tmp_total_gb"], 8)
            w.disk_events({"rootfs": root}, pol)
            self.assertEqual(w.disk_gate["on"], gated)
            if gated:
                self.assertIn("回升到 2.5 GiB", w.disk_gate["why"])
        w.disk_events({"rootfs": root}, {"tmp_stop_gb": 20})
        self.assertTrue(w.disk_gate["on"])
        w.disk_events({"rootfs": root}, {"tmp_stop_gb": 0})
        self.assertFalse(w.disk_gate["on"])

    def test_tmp_policy(self):
        from labmon import config
        w = self.w
        _, put = overview._to_worker([], self.hosts.now(), {}, pool_map={})
        default = put(config.host_defaults({"id": w.host}))["sched.json"]
        self.assertNotIn("tmp_stop_gb", default)
        for value in (25, 20, 0):
            h = config.host_defaults({"id": w.host, "tmp_stop_gb": value})
            Path(w.p.sched).write_text(json.dumps(put(h)["sched.json"]))
            pol = w.policy()
            self.assertEqual(pol["tmp_stop_gb"], value)
            w.disk_events({"rootfs": {"tmp_effective_free_gb": 8, "tmp_total_gb": 8}}, pol)
            self.assertEqual(w.disk_gate["on"], bool(value))
        Path(w.p.sched).write_text(json.dumps(default))
        self.assertNotIn("tmp_stop_gb", w.policy())
        with self.assertRaises(config.ConfigError):
            config.host_defaults({"id": w.host, "tmp_stop_gb": -1})

    def test_failure_only_clears_current_enospc(self):
        w, m = self.w, self.hosts.m
        q, = self.hosts.queues({"demo": ["unit|echo ok"]})
        for k in ("logs", "state"):
            Path(q[k]).mkdir(parents=True, exist_ok=True)
        log = Path(q["logs"], "unit.log")
        scratch = Path(m.queue.task_dirs(q, "unit", "").scratch_dir)
        for error, full in (("Errno 280", False), ("ENOSPC\n" + "已恢复\n" * 12 + "普通失败", False), ("[Errno 28]", True), ("No space left on device", True), ("ENOSPC", True)):
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / "sample").touch()
            text = "ENOSPC\n===== 本轮 开始（任务）=====\n" + error
            log.write_text(text)
            Path(q["state"], "unit.rc").write_text("1")
            w.running["k"] = dict(key="k", kind="queue", q=q, project=q["project"], name="unit",
                                  pid=5, gpus=[], t0=self.hosts.now(), est={}, use={})
            w._tmp_checked = m.common.time.monotonic()
            with mock.patch("tempfile.NamedTemporaryFile", side_effect=OSError(errno.ENOSPC, "空间不足")) as probe:
                w.finish("k")
            self.assertEqual(probe.call_count, int(full))
            self.assertEqual(w.disk_gate["on"], full)
            self.assertEqual(scratch.exists(), not full)
            self.assertEqual(log.read_text(), text)
        self.assertIn("已回收", Path(w.p.log).read_text())

    def test_bytes_recovery_keeps_failed_probe(self):
        w = self.w
        with mock.patch("tempfile.NamedTemporaryFile", side_effect=OSError(errno.ENOSPC, "空间不足")):
            w.disk_events({"rootfs": self._root(15)}, {})
        self.assertTrue(w.disk_gate["tmp_space"])
        w.disk_events({"rootfs": self._root(22)}, {})
        self.assertIn("inode", w.disk_gate["why"])
        w._tmp_checked -= 31
        w.disk_events({"rootfs": self._root(22)}, {})
        self.assertFalse(w.disk_gate["on"])

    def test_project_space_alert(self):
        w = self.w
        w.info = {"rootfs": self._root(15)}
        with mock.patch.object(w, "sample"):
            w.tick([], True)
        st = json.loads(Path(w.p.status).read_text())
        h = {"id": w.host, "worker": "auto", "standalone": True}
        st["info"]["disk"] = [dict(free=100, total=200)]
        st["queues"] = [{"project": "demo"}]
        e = fixtures.host_entry(h, st, now=st["t"], pool_map={})
        overview._annotate(e, h, [], {}, {}, st["t"])
        hd = {"ok": True}
        collect._attach_worker_summary(h, hd, {w.host: e})
        public = users._clean_host(e, set())["status"]
        self.assertNotIn("why", public["disk_gate"])
        self.assertIn("宿主机实余 15.0 GiB", self.hosts.m.cli.format_status(public, projects=set()))
        self.assertEqual(hd["tmp_space"], {"free": 15, "quota": 1300, "stop": 20})
        snap = {"alerts": []}
        collect._storage({"id": "demo"}, snap, {"hosts": [e]}, st["t"])
        self.assertIn("宿主机实余 15.0 GiB", str(snap["alerts"]))
